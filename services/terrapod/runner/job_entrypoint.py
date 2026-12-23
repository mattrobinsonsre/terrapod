"""Entrypoint for runner K8s Jobs — pure Python orchestrator.

Owns the whole life of a single Terrapod run inside a Job pod:

  1. Parse env vars into RunnerConfig
  2. LogCapture wrap (combined log → uploaded on EVERY exit path)
  3. Download terraform/tofu binary (FATAL on miss)
  4. Download configuration tarball (FATAL on miss / extract failure)
  5. Download current state (best-effort)
  6. Apply-phase only: download plan-phase lock file
  7. Write terraform.rc (credentials + provider mirror + host redirect)
  8. Chdir into working subdirectory
  9. Setup script (if configured)
  10. Build var-file / target / replace argv pieces
  11. Run init (FATAL on non-zero)
  12. Backend backstop (FATAL if backend != local)
  13. Per-workspace cloud identity: discover the provider configurations
      this root module uses and mint one OIDC token each (FATAL if the
      workspace mints and a token cannot be had). After init because
      discovery asks the engine, and after any Terragrunt relocation
  14. Plan phase only: lock-file h1 injection + lock-file upload
  15. Plan: run plan; on success run show -json + OPA + plan-result
      + plan-file + plan-json upload
  16. Apply: download plan file (if exists); run apply; upload state
      (FATAL on state upload failure); apply-result

EXIT trap equivalent: a try/finally around the entire body uploads
the combined log + posts the resource profile no matter how we exit.

Successor to docker/runner-entrypoint.sh. Run as
`python -m terrapod.runner.job_entrypoint`. Returns the process exit
code; the K8s Job phase tracking maps any non-zero to "failed".
"""

from __future__ import annotations

import hashlib
import os
import signal
import stat
import sys
from collections.abc import Mapping
from pathlib import Path

import structlog

from terrapod.runner import debug_linger, lock_extender, plan_artifacts
from terrapod.runner.phases import (
    ansible_auth,
    ansible_collections,
    backend_backstop,
    cloud_identity,
    configure,
    configure_inventory,
    configure_known_hosts,
    cost,
    discovery,
    execution_hooks,
    failure_reason,
    git_auth,
    host_events,
    init_phase,
    log_capture,
    mirror_config,
    opa,
    plan_apply,
    provider_credentials,
    resource_profile,
    security_scan,
    terragrunt,
    tf_args,
    tfvars,
    uploads,
    working_dir,
)
from terrapod.runner.phases.binary import BinaryDownloadError, download_binary
from terrapod.runner.phases.configuration import (
    ConfigurationArchiveError,
    download_configuration,
)
from terrapod.runner.phases.state import (
    download_plan_artifacts,
    download_state,
    reuse_plan_lock_file,
)
from terrapod.runner.reserved_env import SENSITIVE_ENV_KEYS_VAR
from terrapod.runner.runner_config import RunnerConfig

#: Where the configuration is checked out.
#:
#: A SUBDIRECTORY of the volume rather than the volume's own mount point, and
#: the reason is a permission the runner cannot set for itself (#2473).
#:
#: `/workspace` is an `emptyDir`, and the kubelet creates one **world-writable**:
#: measured on k8s 1.35 with the runner's own `securityContext`, it is
#: `root:1000` mode **2777**. Ansible deliberately refuses to read `ansible.cfg`
#: from a world-writable working directory, so a committed `ansible.cfg` was
#: ignored with only a warning to say so -- taking `library`, `roles_path`,
#: `become`, `remote_user`, `strategy`, `forks` and `gathering` with it. A
#: missing `library` fails at parse time; the rest fail silently, and a play can
#: run as the wrong user or without privilege escalation.
#:
#: It cannot be fixed in place. The directory is owned by **root**, so the
#: runner's uid 1000 cannot chmod it -- measured, refused -- and a `subPath`
#: mount does not help either, because the kubelet applies the `fsGroup` chown
#: and chmod recursively and the subdirectory comes out 2777 as well. A root
#: init container could do it, at the cost of a root container in every runner
#: pod.
#:
#: A directory the runner CREATES inside the volume needs none of that: measured
#: 2755, owner 1000, setgid inherited so the shared group is preserved for the
#: execution environment. `work_dir.mkdir` already runs on both paths that use
#: it, so relocating the default is the whole fix.
#:
#: Runner-side only, deliberately. The Job spec does not set `WORK_DIR`, so
#: nothing about this couples the runner to the listener: an older runner image
#: keeps checking out at the mount point and keeps the old behaviour, rather
#: than being handed a path it would not create.
_DEFAULT_WORK_DIR = Path("/workspace/src")

#: The volume's mount point, which is what `_DEFAULT_WORK_DIR` must stay below.
#: Named rather than spelled twice, because the gate compares them and two
#: copies of a path is how the comparison comes to pass vacuously.
_WORKSPACE_MOUNT = Path("/workspace")
# Per-run vars Secret mount (terraform variable values). Keep in sync with
# runner/job_template.py (_TFVARS_MOUNT_DIR + _TFVARS_FILENAME).
_VARS_FILE = Path("/var/run/terrapod/vars/terraform.tfvars.json")

_COMBINED_LOG = Path("/tmp/combined.log")
_INIT_LOG = Path("/tmp/init.log")
_PLAN_LOG = Path("/tmp/plan.log")
_APPLY_LOG = Path("/tmp/apply.log")
_CONFIGURE_LOG = Path("/tmp/configure.log")
_COMPARE_LOG = Path("/tmp/compare.log")
_DEPLOY_LOG = Path("/tmp/deploy.log")
#: The resolved inventory as OPA sees it (#2435). The ORCHESTRATOR's own space,
#: not the shared volume: `opa eval` runs here and the EE has no business
#: reading the policy input.
_CONFIGURE_POLICY_INPUT = Path("/tmp/configure-policy-input.json")
_PLAN_JSON = Path("/tmp/plan.json")
_TF_RC = Path("/tmp/terraform.rc")
_OPA_WORK = Path("/tmp/opa")

_UPLOAD_BUDGET_SECONDS = 25  # reserved for artifact uploads at end of grace
_MIN_CHILD_GRACE_SECONDS = 30


def _json_string_leaves(node: object) -> list[str]:
    """Every string VALUE inside a decoded JSON document. Keys excluded.

    A key is a field name rather than a secret, and registering one would blank
    the word out of every line that mentions it -- `password` is the obvious
    example. So only values recurse.
    """
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [leaf for value in node.values() for leaf in _json_string_leaves(value)]
    if isinstance(node, list):
        return [leaf for item in node for leaf in _json_string_leaves(item)]
    return []


def _secret_forms(value: object, *, leaf_floor: int) -> list[str]:
    """What one sensitive variable could contribute to a provider's own output.

    `leaf_floor` is the length a leaf of a structured value must reach on its own.
    """
    if not isinstance(value, str) or not value:
        return []
    forms = [value]
    # A `structured` variable arrives as an HCL expression, and registering the
    # whole expression cannot match the leaf a provider logs: a value of
    # `{"user":"u","password":"p"}` reaches a request body as `password=p`, which
    # the expression as a whole does not appear in. Where the expression is also
    # valid JSON -- which the common complex-type case is -- its string leaves are
    # registered too. A non-JSON expression (`[for x in ...]`) keeps the
    # whole-value form alone, which is the honest best available for it.
    import json

    try:
        decoded = json.loads(value)
    except ValueError:
        return forms
    # A bare JSON string decodes to the value again, so it adds nothing.
    if isinstance(decoded, str):
        return forms
    # A leaf is INFERRED where the whole value was DECLARED: the operator marked
    # the object sensitive, not each string inside it. So a short leaf is far more
    # likely to be a field value than a credential -- `admin`, a region, a port --
    # and registering one would blank that word out of every line of the log,
    # including lines with nothing to do with this variable. A leaf therefore has
    # to clear the substring floor on its own merits, and the short-credential
    # tier is deliberately NOT extended to it. The declared value above is
    # registered either way, so nothing the operator actually marked is lost.
    forms.extend(leaf for leaf in _json_string_leaves(decoded) if len(leaf) >= leaf_floor)
    return forms


def _sensitive_env_keys(env: Mapping[str, str]) -> list[str]:
    """The env-category variable names the API flagged sensitive."""
    log = structlog.get_logger("runner.job_entrypoint")
    raw = env.get(SENSITIVE_ENV_KEYS_VAR, "")
    if not raw:
        return []
    import json

    try:
        decoded = json.loads(raw)
    except ValueError:
        # Not fatal. A run whose redaction list is unreadable should still run;
        # what it must not do is run as though the list were empty in silence.
        log.warning("could not parse the sensitive env key list", var=SENSITIVE_ENV_KEYS_VAR)
        return []
    if not isinstance(decoded, list):
        log.warning("sensitive env key list is not an array", var=SENSITIVE_ENV_KEYS_VAR)
        return []
    return [key for key in decoded if isinstance(key, str) and key]


def _register_workspace_secrets(env: Mapping[str, str]) -> int:
    """Register this workspace's own sensitive values with the log redactor.

    Returns how many were registered, for the log line.

    **Why this exists.** The runner's own credentials are protected by
    MECHANISM -- 0600 files read out-of-band, never an argv or a stdout -- and
    `exec_subprocess` says in as many words that this is a better guarantee than
    scrubbing. A workspace variable marked sensitive is the other case, the one
    the cloud identity token already documents: we hand it to third-party code ON
    PURPOSE, and a provider prints what it likes. terraform-provider-aws logs
    request bodies with only narrow redaction (measured, #2047), so a secret
    passed into an AWS API call is in the log at `TF_LOG=DEBUG` -- which an
    operator is documented to be able to turn on, and which `reserved_env`
    deliberately does not refuse.

    The engine itself is NOT the leak, and the distinction decides what this can
    promise: measured against OpenTofu, a sensitive variable appears nowhere in
    its output at DEBUG or at TRACE, and neither does an env variable's value or
    name. Only a provider's own logging exposes one, so this is about what we
    hand over rather than about verbosity.

    #1934 made redaction the platform's job for Ansible. This is the same
    principle for every other engine, and it is the whole of what was missing:
    `exec_subprocess.run` already wraps plan and apply output in a
    `StreamRedactor`, against a secret set that did not contain these values.

    **Engine- and phase-neutral on purpose.** `register_secret` writes to the
    module registry every `StreamRedactor` reads, so one call arms a plan, an
    apply, a Pulumi update and a configure alike. That is why it sits above the
    per-engine delivery rather than inside it -- the delivery is gated on the
    engine and this must not be.

    **What it does not promise, and the docs must not either.** Only literals
    Terrapod delivers can be registered. A value a data source reads from a
    secrets manager, or one generated during the run, is never ours to know, so
    this does not make debug logging safe -- it closes the gap where we held the
    secret all along and scrubbed everything except it.
    """
    log = structlog.get_logger("runner.job_entrypoint")

    from terrapod.runner import exec_subprocess

    # Bound once: the same floor decides which leaves are worth registering and
    # how each form is matched.
    floor = exec_subprocess.SUBSTITUTED_VALUE_MIN_LEN
    forms: list[str] = []

    # The vars blob is read here as well as at the delivery below, deliberately
    # rather than sharing one parse: the delivery is engine-gated and this is
    # not, so one parse serving both would either arm nothing on a Pulumi run or
    # write a tfvars file on one.
    if _VARS_FILE.exists():
        import json

        try:
            parsed = json.loads(_VARS_FILE.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            # Not fatal here. The delivery below reads the same file and fails the
            # run naming it, so failing here as well would report a redaction
            # problem for what is a delivery problem.
            log.warning("could not read variables for redaction", error=str(exc))
            parsed = []
        if isinstance(parsed, list):
            for var in parsed:
                if isinstance(var, dict) and var.get("sensitive"):
                    forms.extend(_secret_forms(var.get("value"), leaf_floor=floor))

    # Env-category variables. Their values are not on the wire -- they arrive
    # through `secretKeyRef` -- so the listener sends the NAMES and each value is
    # read from this process's own environment.
    for key in _sensitive_env_keys(env):
        forms.extend(_secret_forms(env.get(key), leaf_floor=floor))

    registered = 0
    for form in forms:
        # The substituted-value floor rather than the default: a variable is
        # interpolated into a provider's request body, so it appears with text
        # hard against it either side and needs substring matching. The default
        # floor is chosen for a JWT, which appears as its own token.
        if exec_subprocess.register_secret(form, min_length=floor):
            registered += 1
    return registered


def _configure_stdio() -> None:
    """Make stdout/stderr line-buffered so each log line lands in
    `kubectl logs` promptly. PYTHONUNBUFFERED=1 in the Dockerfile makes
    the OS-level buffer unbuffered, but if the entrypoint is launched
    with the default block buffering (e.g. in a test harness, or when a
    future image change drops the env var) we still want line-by-line
    output. reconfigure(line_buffering=True) was added in Python 3.7
    and is a no-op if the stream is already line-buffered.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            # Wrapped (e.g. pytest capture) — best-effort only.
            pass


def _flush_stdio() -> None:
    """Flush stdout and stderr. Safe to call from any phase boundary;
    swallows errors so a broken pipe doesn't propagate."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass


def _configure_logging() -> None:
    """Human-readable console renderer — runner output goes straight
    into `kubectl logs` and the combined-log artifact. JSON would force
    operators to pipe everything through `jq` to read a plan.

    **Coloured, for the same reason the configure phase forces colour on
    ansible (#2413 F18, #2510).** These lines are the phase boundaries -- "init
    starting", "installing the configuration's collections", "configure
    finished rc=..." -- and they sit in a scroll that is otherwise tool output,
    so the one thing that says WHERE you are in the run was the one thing with
    no emphasis. Measured on a configure log, the runner's own thirty lines
    carried no ANSI at all while ansible's did. The renderer dims the
    timestamp, colours the level, brightens the event and dims the `key=`
    of each field, which is exactly the separation that was missing.

    **Nothing downstream reads these lines as text**, which is what makes it
    safe rather than merely nice: `remember_errors` sits ABOVE the renderer and
    matches on the event dict, so a colour code can never reach it;
    `failure_reason.tofu_errors` scrapes the engines' phase logs and strips ANSI
    first, because those have carried colour all along; and the viewer's plan
    index strips it before matching too. The log viewer renders ANSI and offers
    a colour toggle, and the download keeps or strips the codes -- so the
    stored artifact keeps them and stripping happens at the point of use, the
    same way round as everywhere else.

    `lock_extender`, `exec_subprocess` and `phases.uploads` each configure
    structlog the same way without colour, and stay that way. They are the old
    bash entrypoint's `python -m` CLIs, which no run invokes any more -- the
    orchestrator imports those modules directly, so their lines come out of
    THIS configuration -- and colouring a stream nothing in a run produces
    would be a claim rather than a change.
    """
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            # Remembers the last error so a failed run can say why (#1631).
            failure_reason.remember_errors,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.dev.ConsoleRenderer(colors=True),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(20),  # INFO
        cache_logger_on_first_use=True,
    )


def _warn_if_world_writable(work_dir: Path, log) -> None:
    """Say so when the checkout sits in a world-writable directory (#2473).

    Only reachable now by an operator setting `WORK_DIR` to the volume's own
    mount point, since the default is a subdirectory the runner creates. It is
    worth a line anyway: ansible then ignores a committed `ansible.cfg` and says
    only that it is "being run in a world writable directory", which names the
    symptom and not one of the settings it has just dropped. That warning with
    no explanation is the whole of what the operator had to go on.

    `mkdir` is left to the callers that already do it. This only reports, so a
    directory that does not exist yet is not a finding.
    """
    try:
        mode = work_dir.stat().st_mode
    except OSError:
        return
    if mode & stat.S_IWOTH:
        log.warning(
            "the checkout directory is world-writable, so ansible will IGNORE a "
            "committed ansible.cfg there and every setting in it -- library, "
            "roles_path, become, remote_user, strategy, forks, gathering. Leave "
            "WORK_DIR unset so the runner checks out into a subdirectory it owns",
            work_dir=str(work_dir),
            mode=oct(mode & 0o7777),
        )


def _install_signal_logger() -> None:
    """Log SIGTERM/SIGQUIT receipt for visibility; the per-subprocess
    signal handler in exec_subprocess.run does the actual forwarding to
    the child. We DON'T re-raise — we want the Python orchestrator to
    keep running so the finally block uploads the log + resource
    profile."""

    def _handle(signum, frame):
        # Don't write to stdout from within a signal handler — the I/O
        # buffer might be mid-write from a subprocess tee. Just stash
        # that we saw it; the next user-space write will surface it.
        signal.signal(signum, signal.SIG_DFL)  # second signal → default
        log = structlog.get_logger("runner.job_entrypoint")
        log.info("received signal — graceful shutdown", signum=signum)

    for s in (signal.SIGTERM, signal.SIGQUIT):
        try:
            signal.signal(s, _handle)
        except (ValueError, OSError):
            pass


def _child_grace_seconds(cfg: RunnerConfig) -> float:
    grace = cfg.termination_grace_period_seconds - _UPLOAD_BUDGET_SECONDS
    if grace < _MIN_CHILD_GRACE_SECONDS:
        grace = _MIN_CHILD_GRACE_SECONDS
    return float(grace)


def _run_plan_phase(
    cfg: RunnerConfig,
    *,
    binary: str,
    var_file_argv: list[str],
    strip_dir: Path,
    child_grace: float,
) -> int:
    """Plan-phase body: optional lock-extender splice + lock-file upload,
    plan invocation, plan-json export, OPA gate, plan-result POST,
    plan-file + plan-json uploads.

    Returns the orchestrator's exit code (0 on success, non-zero on
    failure / OPA mandatory-set deny)."""
    log = structlog.get_logger("runner.job_entrypoint")

    # pre_plan execution hooks (#619) — after init, before plan. A failing
    # hook fails the run (no plan is produced).
    try:
        execution_hooks.run_point("pre_plan", env=os.environ.copy())
    except execution_hooks.HookError as exc:
        log.error("pre_plan hook failed", hook=exc.name, rc=exc.exit_code)
        return exc.exit_code

    # The plan binary lives at strip_dir, which for non-terragrunt runs is
    # the process CWD and for terragrunt is the resolved `.terragrunt-cache`
    # working dir where tofu actually runs (so `-out`/`show`/upload all target
    # the real file rather than the unit dir the process is chdir'd into).
    plan_file = strip_dir / "tfplan"

    # Lock-file h1 splice (best-effort) and lock-file upload. Done
    # BEFORE plan invocation so the apply phase's lock-file download
    # picks up the splice. The lock file lives at strip_dir.
    lock_path = strip_dir / ".terraform.lock.hcl"
    other_arch = lock_extender.detect_other_arch()
    if lock_path.exists() and other_arch and cfg.has_api:
        try:
            seen, extended = lock_extender.extend_lock_file(
                lock_path,
                api_url=cfg.api_url,
                auth_token=cfg.auth_token,
                other_arch=other_arch,
            )
            if seen - extended > 0:
                log.info(
                    "lock extender did not cover every provider — "
                    "falling back to `providers lock` for the rest",
                    seen=seen,
                    extended=extended,
                )
                # Best-effort fallback. We deliberately don't fail the
                # plan if this fails — apply may simply re-init on its
                # own arch.
                try:
                    import subprocess as _sp

                    _sp.run(  # noqa: S603
                        [binary, "providers", "lock", f"-platform={other_arch}"],
                        check=False,
                        timeout=300,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "providers lock fallback failed (non-fatal)",
                        err=str(exc),
                    )
        except Exception as exc:  # noqa: BLE001
            log.warning("lock extender raised (non-fatal)", err=str(exc))

    if lock_path.exists() and cfg.has_api:
        try:
            uploads.upload_lock_file(cfg, lock_path)
        except Exception as exc:  # noqa: BLE001
            log.warning("lock-file upload raised (non-fatal)", err=str(exc))

    # Snapshot the workspace file tree AFTER init + lock-extender +
    # lock upload, BEFORE plan. The diff between this and the
    # post-plan snapshot is exactly the set of files plan generated
    # (data.archive_file outputs etc.) — uploaded as `plan-artifacts`
    # so apply can restore them.
    try:
        post_init_paths = plan_artifacts.snapshot_paths(strip_dir)
    except Exception as exc:  # noqa: BLE001
        log.warning("plan-artifacts pre-plan snapshot failed (non-fatal)", err=str(exc))
        post_init_paths = None

    # Plan invocation.
    _PLAN_LOG.write_bytes(b"")
    _flush_stdio()
    plan_result = plan_apply.run_plan(
        cfg,
        binary=binary,
        var_file_args=var_file_argv,
        log_file=str(_PLAN_LOG),
        child_grace_seconds=child_grace,
        plan_file=str(plan_file),
    )
    _flush_stdio()
    if plan_result.exit_code != 0:
        log.warning("plan failed", rc=plan_result.exit_code)
        return plan_result.exit_code

    log.info("plan completed", has_changes=plan_result.has_changes)

    # Plan-artifacts: ALWAYS upload a tar, even when the diff is empty
    # (`tar_files` writes a 1024-byte EOF-only archive in that case).
    # An always-present upload lets apply treat a download 404 as a
    # real "something is wrong" signal rather than the ambiguous
    # "either no diff OR the runner that ran plan didn't have this
    # feature".
    if post_init_paths is not None and cfg.has_api:
        try:
            post_plan_paths = plan_artifacts.snapshot_paths(strip_dir)
            new_files = plan_artifacts.compute_diff(post_init_paths, post_plan_paths)
            import tempfile as _tempfile

            fd, tmp = _tempfile.mkstemp(suffix=".plan-artifacts.tar")
            os.close(fd)
            tmp_path = Path(tmp)
            try:
                size = plan_artifacts.tar_files(strip_dir, new_files, tmp_path)
                log.info(
                    "plan-artifacts tar built",
                    files=len(new_files),
                    bytes=size,
                    empty=not new_files,
                )
                uploads.upload_plan_artifacts(cfg, tmp_path)
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "plan-artifacts upload pipeline raised (non-fatal)",
                err=str(exc),
            )

    # Export show -json (for OPA + UI artifact). Best-effort.
    plan_show_ok = False
    if plan_file.exists():
        plan_show_ok = plan_apply.run_plan_show_json(
            binary=binary, plan_file=str(plan_file), json_out=str(_PLAN_JSON)
        )

    # OPA evaluation. Mandatory-set denials → non-zero exit.
    try:
        opa.evaluate_policies(
            cfg,
            plan_json=_PLAN_JSON if plan_show_ok else _PLAN_JSON,
            work_dir=_OPA_WORK,
            # The API holds the run between this Job and the apply Job, and
            # `evaluate_post_plan` is the decision. Failing here would lose the
            # plan artifact and the override path with it.
            enforce=False,
        )
    except opa.PolicyEvaluationError as exc:
        log.error("policy evaluation failed", err=str(exc))
        return 1

    # Security scan (#1036). Non-fatal throughout — the server's post-plan gate
    # enforces (a missing enforced result is failed-closed there). Ordering:
    # an ENFORCED scan on a non-plan-only run must post its result BEFORE the
    # plan-result POST, because plan-result drives complete_plan → the gate,
    # which must see the recorded result. Everything else (advisory, plan-only,
    # off) scans as add-on work AFTER plan-result so apply isn't made to wait —
    # "advisory = no wait, enforced = wait".
    scan_cfg = None
    try:
        scan_cfg = security_scan.fetch_scan_config(cfg)
    except Exception as exc:  # noqa: BLE001
        log.warning("scan config fetch raised (non-fatal)", err=str(exc))
    scan_before = bool(
        scan_cfg
        and scan_cfg.get("enabled")
        and scan_cfg.get("enforcement_level") == "enforced"
        and not cfg.plan_only
    )
    if scan_before:
        try:
            security_scan.run_and_post(cfg, scan_cfg, plan_json=_PLAN_JSON)
        except Exception as exc:  # noqa: BLE001
            log.warning("security scan raised (non-fatal, pre-result)", err=str(exc))

    # plan-result POST.
    try:
        uploads.post_plan_result(cfg, has_changes=plan_result.has_changes)
    except Exception as exc:  # noqa: BLE001
        log.warning("plan-result raised (non-fatal)", err=str(exc))

    # Advisory / plan-only scan runs AFTER plan-result (no-wait add-on work).
    if scan_cfg and scan_cfg.get("enabled") and not scan_before:
        try:
            security_scan.run_and_post(cfg, scan_cfg, plan_json=_PLAN_JSON)
        except Exception as exc:  # noqa: BLE001
            log.warning("security scan raised (non-fatal, post-result)", err=str(exc))

    # Plan binary upload (skip for plan-only).
    if plan_file.exists() and not cfg.plan_only:
        try:
            uploads.upload_plan_file(cfg, plan_file)
        except Exception as exc:  # noqa: BLE001
            log.warning("plan-file upload raised (non-fatal)", err=str(exc))

    # Plan JSON upload (best-effort).
    if _PLAN_JSON.exists() and _PLAN_JSON.stat().st_size > 0:
        try:
            uploads.upload_plan_json(cfg, _PLAN_JSON)
        except Exception as exc:  # noqa: BLE001
            log.warning("plan-json upload raised (non-fatal)", err=str(exc))

    # Cost estimate (#871, best-effort). Runs off the plan JSON — the API
    # instructs per-run whether to estimate (cfg.cost_estimation, default yes);
    # cost is advisory and never fails the run.
    if plan_show_ok and cfg.cost_estimation:
        try:
            cost_json = cost.estimate_cost(cfg, _PLAN_JSON)
            if cost_json is not None:
                uploads.upload_cost_estimate(cfg, cost_json)
        except Exception as exc:  # noqa: BLE001
            log.warning("cost estimate raised (non-fatal)", err=str(exc))

    # post_plan execution hooks (#619) — after a successful plan and after its
    # artifacts (plan file + show-json) are uploaded, so the hook can inspect
    # the plan and the plan is visible in the UI regardless of the gate result.
    # Runs last in the plan phase (mirroring post_apply): a failing hook returns
    # non-zero, which errors the run and — for a plan+apply run — prevents the
    # apply, the same way an OPA mandatory-set denial does.
    try:
        execution_hooks.run_point("post_plan", env=os.environ.copy())
    except execution_hooks.HookError as exc:
        log.error("post_plan hook failed", hook=exc.name, rc=exc.exit_code)
        return exc.exit_code

    return 0


def _state_digest(state_path: Path) -> str | None:
    """SHA-256 of the state file, or None if it doesn't exist. Used to
    detect a serial-neutral no-op apply: tofu/terraform does NOT rewrite
    the state with a bumped serial when the persisted state is unchanged
    (e.g. a resource with a perpetual phantom diff — write-only attributes
    re-sent every apply). In that case the post-apply state is byte-identical
    to the state we downloaded, so there is nothing to upload — and uploading
    it would collide with the existing serial and be mis-flagged as a state
    divergence."""
    try:
        if state_path.exists() and state_path.stat().st_size > 0:
            return hashlib.sha256(state_path.read_bytes()).hexdigest()
    except OSError:
        return None
    return None


def _run_apply_phase(
    cfg: RunnerConfig,
    *,
    binary: str,
    var_file_argv: list[str],
    strip_dir: Path,
    child_grace: float,
) -> int:
    """Apply-phase body: download plan binary, run apply, upload state
    (FATAL on failure), apply-result POST."""
    log = structlog.get_logger("runner.job_entrypoint")

    # Snapshot the pre-apply state so we can tell whether apply actually
    # changed it. tofu overwrites terraform.tfstate in place, so a digest
    # taken now (the state we downloaded) versus after apply tells us if
    # the serial was bumped. See _state_digest for why this matters.
    pre_apply_state_digest = _state_digest(strip_dir / "terraform.tfstate")

    # Download plan file from plan phase. Best-effort — when missing,
    # apply re-plans inline. Routed through `download_to_file` so the
    # redirect-hostname-rewrite logic kicks in: filesystem-backend
    # storage emits presigned URLs at the deployment's public hostname
    # (e.g. terrapod.local in dev), which the runner pod can't reach
    # from inside the cluster. `download_to_file` rewrites those back
    # to TP_API_URL for the storage path prefix, either spelling.
    # Cloud-backend redirects (S3 / GCS / Azure) are passed through
    # untouched. Using raw `httpx.get(follow_redirects=True)` here used
    # to silently 502 in Tilt because the filesystem URL is
    # unreachable from inside the cluster.
    plan_file = strip_dir / "tfplan"
    has_plan_file = False
    if cfg.has_api:
        from terrapod.runner.download import download_to_file as _download_to_file

        headers = {"Authorization": f"Bearer {cfg.auth_token}"} if cfg.auth_token else {}
        result = _download_to_file(
            f"{cfg.api_base}/runs/{cfg.run_id}/artifacts/plan-file",
            plan_file,
            headers=headers,
            api_url=cfg.api_url,
            retries=cfg.download_retries,
            retry_delay_seconds=cfg.download_retry_delay_seconds,
        )
        if result.ok and plan_file.exists() and plan_file.stat().st_size > 0:
            has_plan_file = True
        else:
            plan_file.unlink(missing_ok=True)
            log.info("plan-file not available", status=result.status)

    # Download + extract the plan-phase workspace-diff tarball over the
    # initialised workspace. This restores files plan generated but
    # apply's fresh-pod init doesn't reproduce (`data.archive_file`
    # outputs, `null_resource` local-exec scratch, etc.).
    #
    # Transition contract: plan phase always uploads (even an empty
    # tar) starting at the version that introduced this feature, so a
    # download 404 is a real "where's the plan?" signal in steady
    # state. But during the rollout window an apply may run against a
    # plan that ran on a pre-feature runner image and never uploaded.
    # Log loudly but DO NOT abort — let tofu apply hit the original
    # "no such file or directory" error on whichever resource needs
    # the missing file. That gives operators a clear, in-context
    # diagnostic instead of a generic pre-flight refusal, and once
    # the upgrade window closes the 404 becomes vanishingly rare.
    if cfg.has_api and has_plan_file:
        import tempfile as _tempfile

        fd, tmp = _tempfile.mkstemp(suffix=".plan-artifacts.tar")
        os.close(fd)
        tar_path = Path(tmp)
        try:
            ok = download_plan_artifacts(cfg, dest=tar_path)
            if not ok:
                log.error(
                    "plan-artifacts tarball not available — apply will "
                    "proceed but any resource that depends on a plan-time "
                    "generated file (data.archive_file output, "
                    "null_resource local-exec scratch, etc.) will fail "
                    "at tofu time with a 'no such file or directory' "
                    "error. This is expected during the rollout window "
                    "for plans that ran on a pre-feature runner image."
                )
            else:
                try:
                    extracted = plan_artifacts.extract_over(tar_path, strip_dir)
                    log.info("plan-artifacts extracted", files=extracted)
                except Exception as exc:  # noqa: BLE001
                    log.error(
                        "plan-artifacts extract failed; apply will "
                        "proceed without restore (see above for "
                        "the resource-level error this will produce)",
                        err=str(exc),
                    )
        finally:
            try:
                tar_path.unlink(missing_ok=True)
            except OSError:
                pass

    # pre_apply execution hooks (#619) — after confirm/plan-file restore,
    # before apply. A failing hook fails the run with nothing applied yet.
    try:
        execution_hooks.run_point("pre_apply", env=os.environ.copy())
    except execution_hooks.HookError as exc:
        log.error("pre_apply hook failed", hook=exc.name, rc=exc.exit_code)
        return exc.exit_code

    _APPLY_LOG.write_bytes(b"")
    _flush_stdio()
    rc = plan_apply.run_apply(
        cfg,
        binary=binary,
        var_file_args=var_file_argv,
        log_file=str(_APPLY_LOG),
        has_plan_file=has_plan_file,
        child_grace_seconds=child_grace,
        plan_file=str(plan_file),
    )
    _flush_stdio()
    if rc != 0:
        log.warning("apply failed", rc=rc)

    # State upload — FATAL if non-empty state file exists and upload
    # fails. Apply may have written state even on a failed apply (partial
    # apply). Always try to upload if the file exists.
    #
    # ...UNLESS the apply was serial-neutral: if the post-apply state is
    # byte-identical to the state we downloaded, tofu did not bump the
    # serial (a no-op apply driven by a perpetual phantom diff). Re-uploading
    # it would collide with the already-recorded serial and be mis-flagged as
    # a state divergence. There is nothing to persist — the API already holds
    # this exact state — so skip the upload cleanly. Only skip on a successful
    # apply (rc == 0); a failed/partial apply must still try to upload whatever
    # state was written.
    state_path = strip_dir / "terraform.tfstate"
    if (
        rc == 0
        and pre_apply_state_digest is not None
        and _state_digest(state_path) == pre_apply_state_digest
    ):
        log.info("state unchanged after apply — skipping upload (serial-neutral no-op)")
    elif state_path.exists() and state_path.stat().st_size > 0:
        try:
            ok = uploads.upload_state(cfg, state_path)
            if not ok:
                # signal_state_diverged and force a non-zero exit.
                try:
                    uploads.signal_state_diverged(cfg)
                except Exception as exc:  # noqa: BLE001
                    log.warning("state-diverged signal raised", err=str(exc))
                if rc == 0:
                    rc = 1
        except Exception as exc:  # noqa: BLE001
            log.error("state upload raised — flagging diverged", err=str(exc))
            try:
                uploads.signal_state_diverged(cfg)
            except Exception:  # noqa: BLE001, S110
                pass
            if rc == 0:
                rc = 1

    # post_apply execution hooks (#619) — run ONLY after a successful apply AND
    # a successful state upload (rc still 0), so state is already persisted. A
    # failing post_apply hook fails the run WITHOUT losing state: the run
    # surfaces as errored ("apply succeeded; post-apply hook failed") rather
    # than silently passing. Runs before the apply-result POST so a failed hook
    # doesn't report the apply as clean.
    if rc == 0:
        try:
            execution_hooks.run_point("post_apply", env=os.environ.copy())
        except execution_hooks.HookError as exc:
            log.error(
                "post_apply hook failed — apply and state upload succeeded; "
                "failing the run to surface the hook error (state is safe)",
                hook=exc.name,
                rc=exc.exit_code,
            )
            return exc.exit_code

    if rc == 0:
        try:
            uploads.post_apply_result(cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("apply-result raised (non-fatal)", err=str(exc))

    return rc


def _run_body(cfg: RunnerConfig, work_dir: Path) -> int:
    """Drive every phase. Caller wraps this in try/finally for log +
    profile upload."""
    log = structlog.get_logger("runner.job_entrypoint")

    # A configure runs ansible and no engine at all, so every Terraform step
    # below is skipped rather than merely unused (#2508). Two of them are grants
    # this phase has no business holding: the workspace's STATE, which can hold
    # secrets, and a Terrapod provider TOKEN -- both landing in the same pod as
    # the operator's playbook and whatever collections it installs. A third
    # writes the workspace's variable values, sensitive ones included, into a
    # directory the playbook can read. That is the same argument step 4b already
    # makes for Pulumi, which has another delivery mechanism; a configure has
    # none, so for it the file is pure disclosure.
    #
    # It is asked once, here, because the answer decides six steps -- the same
    # shape as `is_pulumi` below.
    #
    # It is the PHASE, not the run shape: a composite (an apply followed by a
    # configure) is two runner Jobs driven by one Run, so the configure Job of a
    # composite is as free of Terraform as a standalone one. Its apply Job is a
    # separate Job and is untouched.
    is_configure = cfg.phase == "configure"

    # 1. Binary cache download. (download_binary itself logs "binary
    # ready" on success — no need to repeat it here.)
    #
    # `_run_configure_phase` documents the binary as deliberately unread, so a
    # configure fetches and SHA-verifies nothing: the empty string below is what
    # it is handed, and the plan path's requirement is unchanged.
    binary = ""
    if not is_configure:
        binary_path = download_binary(cfg)
        binary = str(binary_path)

    # 1b. Terragrunt (#534): wrap the cached tofu/terraform with terragrunt so
    # every phase that invokes `binary` actually runs terragrunt. The tg-wrapper
    # execs terragrunt with TG_TF_PATH pinned to the tf-wrapper, which drops the
    # local-backend override into the tofu working dir (so Terrapod still owns
    # state). Terragrunt copies the unit into a `.terragrunt-cache` subdir and
    # runs tofu there; after init (step 9b) the orchestrator follows tofu into
    # that dir for state + plan-file capture.
    if cfg.terragrunt_enabled and not is_configure:
        tg_bin = terragrunt.download_terragrunt(cfg)
        binary = str(terragrunt.write_wrappers(terragrunt_bin=tg_bin, real_tf_bin=binary_path))
        log.info("terragrunt enabled", tg_wrapper=binary)

    # Onboarding discovery (#824 P2): a session-scoped run with NO configuration
    # version and NO state — it writes its own providers.tf and drives
    # terrapod-query + native tofu. Keyed on the session id (the run is
    # plan-phase for all infra). It still needs the provider-mirror env so
    # `tofu init` can install the provider on the runner, but none of the config
    # tarball / state / chdir / backstop machinery below. Branch here and return.
    if cfg.is_discovery:
        mirror_config.write_terraform_rc(
            api_url=cfg.api_url,
            auth_token=cfg.auth_token,
            public_api_url=cfg.public_api_url,
            config_path=_TF_RC,
        )
        for k, v in mirror_config.export_env(config_path=_TF_RC, env={}).items():
            os.environ[k] = v
        work_dir.mkdir(parents=True, exist_ok=True)
        return discovery.run_discovery(cfg, binary=binary, work_dir=work_dir)

    # 2. Configuration tarball.
    work_dir.mkdir(parents=True, exist_ok=True)
    config_result = download_configuration(
        cfg, work_dir=work_dir, write_backend_override=not is_configure
    )
    strip_dir = config_result.strip_dir

    # 3. Mirror config + TF_CLI_CONFIG_FILE. Sets env vars on os.environ
    # so subsequent subprocess invocations inherit them.
    #
    # Skipped on a configure: every name it exports is a `TF_*` one that only
    # terraform/tofu reads, and the credential it writes into the RC file is the
    # run's own token. A configure's own upstreams -- Galaxy and PyPI through
    # the pull-through -- are configured by `configure._forced_env` instead.
    if not is_configure:
        mirror_config.write_terraform_rc(
            api_url=cfg.api_url,
            auth_token=cfg.auth_token,
            public_api_url=cfg.public_api_url,
            config_path=_TF_RC,
        )
        for k, v in mirror_config.export_env(config_path=_TF_RC, env={}).items():
            os.environ[k] = v

    # 4. Chdir into working subdirectory.
    cwd = working_dir.resolve_and_chdir(strip_dir, cfg.working_dir)
    log.info("chdir", cwd=str(cwd))

    # The PROCESS working directory, captured before anything can move `cwd`:
    # step 9b reassigns `cwd` to the `.terragrunt-cache` copy on a Terragrunt
    # run, and `exec_subprocess.run` takes no `cwd`, so plan and apply exec
    # from HERE.
    #
    # It is NOT, however, the directory the ENGINE resolves a relative
    # `-var-file` against on a Terragrunt run, and an earlier version of this
    # comment claimed it was. Measured against terragrunt 1.1.3 + tofu 1.12.6:
    # terragrunt execs tofu inside the cache copy, so `-var-file=../x.tfvars`
    # passed from the unit dir fails for the PLAN as well -- "Given variables
    # file ../x.tfvars does not exist". An absolute path plans fine.
    #
    # So this base is not closing a divergence; discovery and the plan already
    # agreed, by both resolving in the same place (identical directory with
    # terragrunt off, the cache dir with it on). What it buys is narrower and
    # still worth having: a relative entry that the plan cannot read no longer
    # ALSO fails discovery, so such a workspace fails on the plan's own
    # variables-file error instead of a cloud-identity 409 that names nothing
    # about the real cause. Absolute entries -- the only form that works under
    # Terragrunt -- are passed through untouched, so for them nothing changes.
    plan_cwd = cwd

    # The engine decides four things below -- this file, the state download, the
    # plan-lock reuse and the provider-credential export -- so it is read once,
    # here, rather than at each.
    engine = os.environ.get("TP_ENGINE", "")
    is_pulumi = engine == "pulumi"

    # Arm the log redactor with this workspace's own sensitive values (#2722),
    # before anything can exec. Engine-neutral by position: see
    # `_register_workspace_secrets` for why it is above the delivery below and
    # not inside it.
    armed = _register_workspace_secrets(os.environ)
    if armed:
        log.info("armed log redaction for workspace secrets", count=armed)

    # 4a. Let the Terrapod provider authenticate from inside the run, so a
    # workspace can declare its inventory with the `terrapod_inventory_*`
    # resources and an empty `provider "terrapod" {}` block (#1968) -- on a
    # Pulumi run too, through the bridged provider (#1987). Exported here rather than in
    # the Job spec because only `TP_`-prefixed names are reserved, so a
    # workspace variable could otherwise redirect the provider's host while the
    # spec still supplied the real token -- see the module docstring.
    #
    # It sits after the engine is known rather than beside the mirror config,
    # because the export is engine-gated: `exec_subprocess` scrubs the `TP_`
    # prefix and not these names, so the token does reach every provider plugin
    # the configuration loads, and an engine that cannot use it should not be
    # handed it. Both engines that exist can, so the gate admits both; it stays
    # because adding a third has to be a decision rather than a default.
    # Not on a configure (#2508): the token reaches every provider plugin the
    # configuration loads, and a configure loads none -- it runs a playbook. So
    # exporting it only puts a credential that can write this run's state into
    # the environment of the operator's own ansible content.
    cred_env = (
        {} if is_configure else provider_credentials.export_env(cfg, env=os.environ, engine=engine)
    )
    for k, v in cred_env.items():
        os.environ[k] = v

    # 4b. Render terrapod.auto.tfvars from the mounted vars Secret (if any),
    # BEFORE init so it's part of the post-init baseline (the plan-artifacts
    # snapshot won't re-upload it). For terragrunt, cwd is the unit dir whose
    # contents terragrunt copies into its cache. The file is absent when the
    # workspace has no terraform variables.
    #
    # THIS is where the one delivered list becomes an engine's own delivery
    # (#1898). The blob holds the workspace's native variables for every engine
    # -- one role, one list -- and each engine takes it the way its own users
    # deliver parameters: Terraform renders a tfvars file here, and Pulumi runs
    # `pulumi config set` further down. So the dispatch is on the run's engine,
    # in one place, rather than on a category the API filtered by.
    #
    # Rendering the file on a Pulumi run would be worse than useless (#1869):
    # nothing reads it, so it only drops the workspace's values -- sensitive
    # ones included -- into the directory the user's program runs in. The
    # delivery is deliberately uniform, sensitive and not, because for Terraform
    # the file IS the mechanism; that is exactly why it must not be written for
    # an engine that has another one.
    if not is_pulumi and not is_configure and _VARS_FILE.exists():
        try:
            import json as _json

            parsed = _json.loads(_VARS_FILE.read_text(encoding="utf-8"))
            tfvars.write_auto_tfvars(cwd, parsed)
        except (ValueError, OSError) as exc:
            log.error("failed to render terraform variables", error=str(exc))
            return 1

    # 4b. Private-git-module auth (#1028): materialize git credentials from the
    # per-run Secret into git config BEFORE init fetches modules — and before the
    # pre_init hooks, so operator hooks see them too. Log-safe by construction;
    # the returned env (GIT_CONFIG_GLOBAL, sshCommand) flows into init's environment
    # since init_phase inherits os.environ. A single malformed credential is still
    # skipped, but credentials that cannot be applied at all fail the run (#1442).
    # On a CONFIGURE the material goes on the SHARED volume instead of this
    # container's HOME, because the container that clones a git-sourced role is
    # the execution environment and it cannot see our HOME (#2320). One copy
    # serves both: the volume is mounted at the same path in each container, so
    # the absolute paths inside the generated gitconfig resolve in both, and the
    # EE already carries `GIT_CONFIG_GLOBAL` pointing at it.
    #
    # Keyed on the directory EXISTING rather than on the phase, because that is
    # the same question asked directly: the init container creates it, and it
    # creates it exactly when an execution environment is attached. A plan or
    # apply run has no such volume and falls back to HOME, unchanged.
    # `TP_EE_GIT_DIR` is set by the Job beside the other `TP_EE_*` paths, and
    # only when an execution environment is attached -- so its presence IS the
    # question "is there a second container that needs to see this", asked
    # directly rather than inferred from the phase. Absent on a plan or apply,
    # where the fallback to HOME is correct and unchanged.
    _git_base = Path(_ee_git_dir) if (_ee_git_dir := os.environ.get("TP_EE_GIT_DIR")) else None
    try:
        for _k, _v in git_auth.run(base_dir=_git_base).items():
            os.environ[_k] = _v
    except git_auth.GitAuthUnavailable:
        # Not advisory. Credentials were declared for this workspace and could
        # not be applied, so init would fail later against a private module
        # source with an error naming neither the credential nor the cause
        # (#1442). Fail here, where the message is about the actual problem.
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("git module auth setup skipped", error=str(exc))

    # 5. State download — AFTER chdir so terraform.tfstate lands beside
    # the user's .tf files. Terraform's alone, like step 6: a Pulumi run never
    # holds its state as a file at all (#1881). The CLI reads and writes the
    # stack through Terrapod's Pulumi service backend, so there is nothing to
    # fetch here; a state file dropped into the working directory would be the
    # stored deployment, secrets still sealed, for nothing to read.
    if not is_pulumi and not is_configure:
        state_present = download_state(cfg, strip_dir=cwd)
        if state_present:
            log.info("state file present after download")

    # 6. Apply-phase: try to reuse plan-phase lock file.
    if cfg.phase == "apply" and not is_pulumi:
        reuse_plan_lock_file(cfg, strip_dir=cwd)

    # 7. pre_init execution hooks (#619) — operator-supplied setup steps
    # (cloud/secret auth, /etc/hosts entries, extra tooling) run for BOTH
    # phases, before init. This supersedes the removed setup_script /
    # TP_SETUP_SCRIPT slot (which was never wired to a delivery path). A
    # failing hook fails the run.
    try:
        execution_hooks.run_point("pre_init", env=os.environ.copy())
    except execution_hooks.HookError as exc:
        log.error("pre_init hook failed", hook=exc.name, rc=exc.exit_code)
        return exc.exit_code

    # 7b. Pulumi runs here, above every Terraform-specific step that follows
    # (#1523).
    #
    # It used to branch at step 11 with a comment saying the steps between "do
    # not apply". They did not merely fail to apply — they ran, and step 10 ended
    # the run: the backend backstop reads `.terraform/terraform.tfstate` and
    # raises when it is MISSING, which is exactly what `tofu init` leaves behind
    # in a directory holding a `Pulumi.yaml` and no `.tf` files. A Pulumi run died
    # there, before reaching Pulumi, with a message about removing a committed
    # `override.tf` — advice with nothing to act on.
    #
    # What it keeps by branching HERE rather than earlier: the configuration
    # tarball, the chdir into the working directory, private-git-module auth, and
    # the operator's `pre_init` hooks — all engine-neutral. What it skips is
    # Terraform's alone: var-file argv, `init`, terragrunt relocation and the
    # backstop. Pulumi's state is handled inside its own phase, which points the
    # CLI at Terrapod's Pulumi service backend (#1881) — so there is no
    # terraform.tfstate to place and no backend block to neutralise.
    if os.environ.get("TP_ENGINE", "") == "pulumi":
        return _run_pulumi_phase(cfg, child_grace=_child_grace_seconds(cfg))

    # 7c. A configure runs here, for the same reason and with the same boundary
    # (#1972). It keeps what 7b keeps -- the configuration tarball, the chdir,
    # private-git-module auth for a git-sourced role, and the operator's hooks --
    # and skips what is Terraform's alone. The steps below would not merely fail
    # to apply: step 10's backend backstop raises when `.terraform/terraform.tfstate`
    # is MISSING, which is exactly what a directory of playbooks leaves behind,
    # so a configure branching at step 11 would die before reaching ansible with
    # advice about a committed `override.tf`.
    #
    # It is a THIRD branch rather than a phase of the apply because a configure is
    # an independent operation: the composite case (an apply that is followed by a
    # configure) is two runner Jobs driven by one Run, not one Job doing both.
    if cfg.phase == "configure":
        return _run_configure_phase(cfg, binary=binary, work_dir=work_dir)

    # 7d. The Helm compare and deploy branch at exactly the same point and for
    # exactly the same reason (#2939). Neither reads Terraform state, runs
    # `init`, or needs a var-file argv, and step 10's backend backstop raises
    # when `.terraform/terraform.tfstate` is missing -- which is what a chart
    # directory leaves behind, so branching later would die with advice about a
    # committed `override.tf`.
    #
    # Each is its own Job for the reason a configure is: a run carrying plan,
    # apply, configure, compare and deploy is FIVE runner Jobs driven by one
    # Run, not one Job doing all of it.
    if cfg.phase in ("compare", "deploy"):
        return _run_helm_phase(cfg, work_dir=work_dir)

    # 8. Build var-file / target / replace argv pieces.
    var_file_argv = tf_args.var_file_args(cfg.var_files)
    # The same var-files, resolved against the process directory, for a
    # consumer that execs the engine somewhere else. Init, plan and apply take
    # `var_file_argv` verbatim -- they exec from `plan_cwd` and normalising
    # their paths would change command lines that work today. See the
    # `plan_cwd` comment above for what this does and does not buy.
    discovery_var_file_argv = tf_args.var_file_args(cfg.var_files, base_dir=plan_cwd)

    # 9. Init. Apply-phase init runs with -lockfile=readonly so it
    # doesn't drop the other-arch hashes the plan phase's lock_extender
    # spliced in (tofu's network_mirror code path only records hashes
    # for the target platform — see init_phase.run_init docstring).
    # Plan phase runs init normally so the splice has a complete
    # base lock to extend.
    child_grace = _child_grace_seconds(cfg)
    _flush_stdio()
    try:
        init_phase.run_init(
            binary=binary,
            var_file_args=var_file_argv,
            log_file=str(_INIT_LOG),
            child_grace_seconds=child_grace,
            lockfile_readonly=(cfg.phase == "apply"),
        )
    except init_phase.InitError as exc:
        log.error("init failed", rc=exc.exit_code)
        _flush_stdio()
        return exc.exit_code
    _flush_stdio()

    # 9b. Terragrunt: after init, tofu's real working dir is the
    # `.terragrunt-cache/<hash>/<hash>/` copy terragrunt makes of the unit —
    # this happens for EVERY unit, not just `terraform { source = … }` ones.
    # tofu reads/writes state and the plan file THERE, while the process stays
    # chdir'd to the unit dir (where terragrunt.hcl lives, so terragrunt finds
    # it). Relocate the state we downloaded into that cache dir and switch the
    # orchestrator's working dir (`cwd`) to it, so the backend backstop, plan,
    # apply, and state capture all target the directory tofu actually uses. If
    # terragrunt ran tofu in place (no cache dir resolved), `cwd` is unchanged.
    if cfg.terragrunt_enabled:
        tg_work = terragrunt.resolve_working_dir(cwd)
        if tg_work != cwd:
            moved = terragrunt.relocate_state(src=cwd, dst=tg_work)
            log.info("terragrunt working dir", work_dir=str(tg_work), state_moved=moved)
            cwd = tg_work

    # 10. Backend backstop.
    try:
        backend_backstop.verify_local_backend(cwd)
    except backend_backstop.BackendBackstopError as exc:
        log.error("backend backstop failed", err=str(exc))
        return 1

    # 10b. Per-workspace cloud identity (#1901): mint this run's OIDC tokens and
    # write one per provider configuration where the operator's provider blocks
    # expect them.
    #
    # AFTER init, unlike the git auth at 4b, and the position is load-bearing
    # twice over. Discovering which provider configurations this root module
    # actually uses means asking the engine, which cannot answer before the
    # providers are installed; and with Terragrunt step 9b moves the working
    # directory after init, so `cwd` here is the only one that holds the
    # configuration the run will execute. It is also after the backend backstop
    # deliberately: a run that is about to be failed for a remote backend should
    # not mint credentials first.
    #
    # The cost of the position is that a pre_init hook can no longer see the
    # tokens. A hook that talks to a cloud belongs at pre_plan or pre_apply,
    # both of which run after this point.
    #
    # `{}` when this workspace mints nothing, which is most of them: the run then
    # authenticates with the agent pool's own identity exactly as before. Note
    # discovery still runs -- it happens BEFORE the API is asked, by design, so
    # every run pays one engine `graph` walk and one round trip even when the
    # answer is "nothing". Anything else propagates
    # — there is deliberately no warn-and-continue here, because falling through
    # does not mean no credentials, it means the POOL's, broader than the ones
    # this workspace was moved off, so the run would succeed against real
    # infrastructure under permissions nobody chose.
    # `discovery_var_file_argv` is the step-8 list resolved against `plan_cwd`,
    # so a relative entry resolves to a real file here rather than failing
    # discovery for a reason the operator cannot act on. It does not make
    # discovery and the plan agree -- they already did (see `plan_cwd`).
    for _k, _v in cloud_identity.run(
        cfg, binary=binary, cwd=cwd, var_file_args=discovery_var_file_argv
    ).items():
        os.environ[_k] = _v

    # 11. Phase-specific execution. Terraform only — Pulumi returned at 7b.
    if cfg.phase == "plan":
        return _run_plan_phase(
            cfg,
            binary=binary,
            var_file_argv=var_file_argv,
            strip_dir=cwd,
            child_grace=child_grace,
        )
    if cfg.phase == "apply":
        return _run_apply_phase(
            cfg,
            binary=binary,
            var_file_argv=var_file_argv,
            strip_dir=cwd,
            child_grace=child_grace,
        )
    log.error("unknown phase", phase=cfg.phase)
    return 1


def _run_helm_phase(cfg: RunnerConfig, *, work_dir: Path) -> int:
    """The compare and deploy phases -- A DELIBERATE STUB in #2939.

    **This runs and succeeds, and it does not compare or deploy anything.** The
    spine piece exists to prove that a run walks plan -> apply -> configure ->
    compare -> deploy: five Jobs claimed for the right phase, five log keys,
    the reconciler deriving each phase, the gate holding between the compare
    and the deploy. What each Job DOES arrives later -- #2945 renders the
    charts, #2947 is the server-side dry run and the seven classes, #2949 is
    server-side apply with waves and the rollout wait.

    It is a stub rather than a refusal because a refusal cannot demonstrate the
    spine: a compare that errored would never reach `compared`, so the second
    gate, the deploy claim and the terminal would all be unreachable and
    untested. The log line says plainly what it is, so an operator who somehow
    reaches it on a real deployment is not misled -- and `helm_enabled` is off
    by default, so nobody reaches it by accident.
    """
    log = structlog.get_logger("runner.job_entrypoint")
    log.warning(
        "Helm phase stub: this Job does nothing (#2939 is the run spine; the compare "
        "and deploy implementations are #2947 and #2949)",
        phase=cfg.phase,
        run_id=cfg.run_id,
        work_dir=str(work_dir),
    )
    return 0


def _run_configure_phase(cfg: RunnerConfig, *, binary: str, work_dir: Path) -> int:
    """Install the content the playbook needs, then run it (#1972).

    Both steps go through the SAME execution environment, which is a correctness
    requirement: `requires_ansible` is not enforced at install time, so
    installing with one ansible-core and running with another produces a set
    that fails mid-play, after the configure has begun changing hosts.

    The install runs FIRST and its failure stops the configure -- a playbook
    whose collections are missing fails per-task, part way through a fleet,
    which is the worst time to discover it.

    Failures to reach or drive the execution environment are deliberately NOT
    caught: every caller above reads a returned integer as ansible's verdict, so
    a configure that never ran must raise rather than return one. The same holds
    for the inventory: `InventoryUnavailable` is a refusal, not an exit code.

    The inventory is materialised BEFORE the collection install, which is the
    cheaper order to fail in. The install reaches Galaxy and can take minutes;
    an unreadable inventory is knowable in one request, and a configure that
    cannot know its target set is not going to run whatever the install does.

    Credentials (#1933) come FIRST, ahead of both, for the same reason in a
    stronger form: they are a local file read, they can refuse without reaching
    the network at all, and a configure with an unusable credential is not going
    to run whatever the other two produce. Their `AnsibleAuthUnavailable` is a
    refusal rather than an exit code, like `InventoryUnavailable`.

    The machine credential reaches ansible THROUGH the inventory -- the
    inventory names it with a `${terrapod:...}` placeholder and the render
    substitutes -- and the vault password through the environment. Which is why
    the returns of the first step are the ARGUMENTS of the other two rather than
    process state: `configure._forced_env` strips every inherited `ANSIBLE_*`,
    so an exported vault identity list would be stripped on the way out.

    Cloud identity (#2259) comes second, for the same reason in a weaker form:
    it is one API request, so it is cheap to fail in, and a playbook driving a
    cloud API with no usable identity is not going to run whatever the install
    produces. It is NOT first, because #1933's credentials are a local file read
    and can refuse without reaching the network at all.

    Three things about it are specific to a configure rather than inherited:

    * **It discovers nothing.** `discover_providers=False`, which is the Pulumi
      path's mode (#2006), because a playbook has no static provider graph to
      walk -- which clouds it touches is a property of the tasks, not of a
      configuration's provider blocks. So the API mints the whole resolved
      mapping rather than an intersection.
    * **The tokens go on the SHARED volume**, not at the documented
      `cloud_identity.TOKEN_DIR`. That directory is mounted into this container
      alone; ansible runs in the execution environment, which mounts only the
      shared volume and the workspace. Writing to the documented path would
      mint a token, log it as delivered, and deliver it to nobody.
    * **Its env reaches ansible as `extra_env`**, like the credentials above
      and for the same reason: `configure._forced_env` strips inherited
      `ANSIBLE_*` on the way out, and in any case ansible is a child of the
      agent in another container, so this process's `os.environ` is not its
      environment. The plan path merges into `os.environ` because there the
      engine is a child of this process.

    Registering the token with the redactor is not phase-specific and needs no
    help: `register_secret` writes to the module registry `StreamRedactor`
    reads, and the EE agent's streamed body goes through one -- so a token a
    cloud module prints is scrubbed from a configure's log exactly as from a
    plan's. It happens inside the phase, before the stream exists.
    """
    cwd = (work_dir / cfg.config_directory).resolve() if cfg.config_directory else work_dir
    credential_env, credential_refs = ansible_auth.run()
    # `binary` is passed and deliberately unread, because `discover_providers`
    # is False -- the same shape as the Pulumi path, which also hands over the
    # engine binary it is not going to walk a graph with. Keeping the argument
    # rather than making it optional leaves the plan path's requirement intact.
    identity_env = cloud_identity.run(
        cfg,
        binary=binary,
        cwd=cwd,
        discover_providers=False,
        token_dir=cloud_identity.ee_token_dir(),
    )
    inventory = configure_inventory.materialise(
        cfg, work_dir=work_dir, resolved=credential_refs, policy_input=_CONFIGURE_POLICY_INPUT
    )
    # The host-key anchor (#2592), straight after the inventory and before the
    # policy gate. After, because it reads each host's connect address out of
    # the rendered inventory -- that file is what ansible will read, so it is
    # the faithful source for the names OpenSSH will be asked to match. Before
    # the gate and the collection install, because it is one API request and a
    # local write: a configure whose declared trust anchor cannot be raised is
    # not going to run whatever those produce, and refusing before the install
    # reaches Galaxy is the cheaper order to fail in.
    #
    # Its `HostKeyAnchorUnavailable` is a refusal rather than an exit code, like
    # `InventoryUnavailable` and `AnsibleAuthUnavailable` above: every caller
    # over this reads a returned integer as ansible's verdict, and a configure
    # that never ran must not produce one.
    ssh_anchor = configure_known_hosts.materialise(cfg, inventory=inventory)

    # The policy gate, BEFORE anything runs (#2435). A configure is a single
    # Job -- it IS the action -- so there is no between-Jobs moment for the API
    # to hold it at, the way it holds a plan before an apply. The gate is
    # therefore here, and it is placed before the collection install so a denied
    # configure does no work at all beyond resolving its own inventory.
    #
    # `plan_json` is just the file piped to `opa eval --stdin-input`; the name
    # is Terraform-flavoured and the mechanism is not.
    gate_log = structlog.get_logger("runner.job_entrypoint")
    try:
        opa.evaluate_policies(
            cfg,
            plan_json=_CONFIGURE_POLICY_INPUT,
            work_dir=_OPA_WORK,
            # A configure is ONE Job. Nothing downstream can hold it, so this
            # gate is the only thing that can refuse.
            enforce=True,
        )
    except opa.PolicyGateBlocked as exc:
        # The gate doing its job. A configure is a single Job, so there is no
        # between-Jobs moment for the API to hold the run -- refusing here is
        # the whole mechanism, and the results are already POSTed, so the UI
        # shows WHICH set denied beside the failed run.
        gate_log.error("configure blocked by policy", err=str(exc))
        return 1
    except opa.PolicyEvaluationError as exc:
        # Could not evaluate, which is a different thing and also fatal: a
        # policy set that applies and was not evaluated is a gate that did not
        # run, and passing the run would be the fail-open this gate exists to
        # prevent.
        gate_log.error("configure policy evaluation failed", err=str(exc))
        return 1

    ansible_collections.install(cfg, cwd, log_file=str(_CONFIGURE_LOG))
    # Capture is best-effort and says so: `deliver` returns None when the plugin
    # asset is missing from this image, which is our packaging defect rather
    # than the operator's problem, so the configure still runs.
    plugin_dir = host_events.deliver()
    capture_env = (
        host_events.callback_env(cfg, cwd=str(cwd), plugin_dir=plugin_dir) if plugin_dir else {}
    )
    try:
        return configure.run(
            cfg,
            work_dir=work_dir,
            inventory=inventory,
            log_file=str(_CONFIGURE_LOG),
            extra_env={**credential_env, **identity_env, **capture_env},
            # NOT merged into `extra_env`: the anchor is forced rather than
            # contributed, so it has to outrank everything in that dict. See
            # `configure._forced_env`.
            ssh_args=ssh_anchor.get("ANSIBLE_SSH_ARGS"),
        )
    finally:
        # In a `finally` deliberately: the per-host results of a configure that
        # FAILED are the ones somebody needs, and a playbook that failed half way
        # through a fleet has already changed the hosts it reached. Uploading only
        # on success would discard exactly the evidence the feature exists for.
        if plugin_dir:
            uploads.upload_host_events(cfg)


def _run_pulumi_phase(cfg, *, child_grace: int) -> int:  # type: ignore[no-untyped-def]
    """Run the phase with a loopback plugin proxy alive for the whole of it.

    The proxy is started here rather than beside the env var it serves because
    plugins download during `preview` and `up` themselves, not in a dependency
    step — and because this function returns from a dozen places, so only a
    `finally` around all of them can promise the thread is stopped.

    One per Job, which is one per phase: preview and update run in different
    pods and neither can see the other's.
    """
    from terrapod.runner.phases import pulumi_exec

    proxy = None
    if cfg.api_url:
        proxy = pulumi_exec.CacheProxy(cfg.api_url, cfg.auth_token, "pulumi")
        proxy.start()
    try:
        return _run_pulumi_phase_inner(
            cfg, child_grace=child_grace, plugin_proxy_port=proxy.port if proxy else 0
        )
    finally:
        if proxy is not None:
            proxy.stop()


def _run_pulumi_phase_inner(  # type: ignore[no-untyped-def]
    cfg, *, child_grace: int, plugin_proxy_port: int
) -> int:
    """Run one Pulumi phase.

    `preview` then `up`, against Terrapod's own Pulumi service backend (#1881).
    The Job holds no backend of its own: the CLI is pointed at the API and drives
    the ordinary update lifecycle against it — begin, checkpoint, complete — so
    nothing here imports a deployment at the start or hands one back at the end.

    That does not publish an apply's state before the apply has finished
    producing it. A checkpoint is held against its update and becomes a state
    version only when the update completes (#1564), and a preview's lease cannot
    checkpoint at all (#1550) — state written continuously and published once,
    which is the property a Terraform run gets from holding `terraform.tfstate`
    in the Job and uploading it after apply.

    With the workspace's opt-in (#1553), `preview --save-plan` then `up --plan`
    makes an approved preview and its update the same decision, exactly as
    Terraform gets from `plan -out` / `apply <file>`.

    Writes to the same per-phase log files the Terraform path uses, so the
    upload/rollup at the end of the run needs no engine-specific handling.
    """
    from terrapod.runner import exec_subprocess
    from terrapod.runner.phases import platform_tool, pulumi_config, pulumi_deps, pulumi_exec

    log = structlog.get_logger("runner.job_entrypoint")
    plan_file = os.environ.get("TP_PULUMI_PLAN_FILE", "/workspace/plan.json")
    phase = os.environ.get("TP_PULUMI_PHASE", cfg.phase)
    # Saving the preview's plan and binding the update to it is an opt-in
    # (#1553): Pulumi's update plans are still experimental upstream. Unbound —
    # the default — the preview saves nothing, nothing is uploaded or fetched,
    # and the update is a plain `pulumi up`.
    bind_plan = pulumi_exec.bind_plan_enabled()
    if not bind_plan:
        plan_file = ""

    # The CLI reads both its backend and its plugin-download override from the
    # environment, and `exec_subprocess.run` inherits this process's, so they are
    # set here rather than passed.
    #
    # AFTER the workspace's own variables, deliberately: those are already in
    # this environment, and agent mode owns the backend (#1881). A variable named
    # `PULUMI_BACKEND_URL` must not be able to send a run's state somewhere
    # Terrapod does not know about — the same line the Terraform path holds with
    # its backend override file. The one thing set later is the preview branch's
    # `PULUMI_DEBUG_COMMANDS`, which the CLI reads for nothing but whether
    # `--event-log` is a flag it recognises.
    os.environ.update(
        pulumi_exec.plugin_override_env(cfg.api_url, cfg.auth_token, plugin_proxy_port)
    )
    os.environ.update(pulumi_exec.service_backend_env(cfg.api_url, cfg.auth_token))

    # Decide what to run before fetching what runs it, so an unrecognised phase
    # costs nothing.
    if phase in ("preview", "plan"):
        is_update = False
        # Read back below into the run's plan result and plan artifact (#1560).
        event_log = os.environ.get("TP_PULUMI_EVENT_LOG", "/workspace/preview-events.json")
        argv = pulumi_exec.preview_argv(plan_file, cfg, event_log=event_log)
        # The flag only exists with this set; without it the preview does not
        # run at all (#1560).
        os.environ.update(pulumi_exec.event_log_env(event_log))
        log_file = str(_PLAN_LOG)
    elif phase in ("update", "apply"):
        is_update = True
        # No event log here: it belongs to the preview, which is the only phase
        # that reports a digest, and the only reader below is guarded on
        # `not is_update`. Binding it to "" merely to have the name on both
        # paths was a value nothing could ever read.
        # The preview ran in a *different pod*, so its `--save-plan` file is not
        # on this filesystem. Fetch it back the way the Terraform apply fetches
        # `tfplan`, or `up` fails outright with "open /workspace/plan.json: no
        # such file or directory" — which is what happened before this, on a run
        # whose preview had succeeded moments earlier.
        if bind_plan and not _fetch_pulumi_plan(cfg, plan_file):
            log.warning(
                "pulumi plan file not available; update will compute its own. "
                "The applied configuration is the same, but the update is no "
                "longer constrained to the operations the approved preview showed",
            )
            plan_file = ""
        # No key travels with the plan any more (#1881). It used to, because the
        # preview's stack lived in its own Pod under its own passphrase and the
        # update's fresh key could not open what it had sealed. Both phases now
        # speak to one backend with one secrets provider, so a saved plan opens
        # where it is read.
        argv = pulumi_exec.update_argv(plan_file, cfg)
        log_file = str(_APPLY_LOG)
    else:
        log.error("unknown pulumi phase", phase=phase)
        return 1

    # The binary is pulled through the same cache that serves tofu/terraform,
    # not baked into the image. Since #1559 the version comes from the run --
    # the workspace's `engine-version`, carried as TP_PULUMI_VERSION -- rather
    # than from one Helm value for the whole deployment, so two workspaces can
    # sit on different Pulumi versions exactly as two Terraform workspaces can.
    # Empty falls back to asking the API what it would pick.
    #
    # Unlike opa and trivy there is no path past here that does not execute it,
    # so it is fetched eagerly once the phase is known to be real. Fails closed:
    # without the binary there is nothing to run, and a bare "pulumi" to fall
    # back on would either miss entirely or silently pick up some other install
    # in a future image.
    versions = {"pulumi": cfg.pulumi_version} if cfg.pulumi_version else None
    try:
        binary = str(platform_tool.ensure_tool(cfg, "pulumi", versions=versions))
    except Exception as exc:
        log.error("could not obtain the pulumi binary", error=str(exc))
        return 1

    # The program's own dependencies, before anything asks Pulumi to understand
    # it (#1566). A TypeScript program is `@pulumi/pulumi` and whatever else its
    # package.json names, and `pulumi-language-nodejs` -- which ships inside the
    # CLI tarball -- is a shim that shells out to a `node` the image does not
    # carry. Both are fetched here.
    #
    # Before `select_stack`, not after: that runs the CLI against the program,
    # and a stack command on a program whose language host cannot start fails
    # with something far less legible than "npm install failed".
    #
    # This runs in BOTH phases because preview and update are different pods, so
    # `node_modules/` does not survive between them.
    try:
        pulumi_deps.install(cfg, Path.cwd(), child_grace=float(child_grace), log_file=log_file)
    except pulumi_deps.DependencyError as exc:
        log.error("could not install the program's dependencies", error=str(exc))
        return exc.exit_code

    try:
        stack_ref = pulumi_exec.select_stack(binary, child_grace=float(child_grace))
    except pulumi_exec.StackError as exc:
        log.error("could not select the run's stack", error=str(exc))
        return 1

    # The workspace's Pulumi config, set on the stack before anything reads it
    # (#1565). After select, because it writes to the selected stack; before the
    # hooks, so a pre_plan hook inspecting `pulumi config` sees what the run will
    # actually use rather than only what the repository committed.
    try:
        pulumi_config.apply(binary, stack=stack_ref)
    except pulumi_config.ConfigError as exc:
        # Fatal, deliberately: a program running without config the operator set
        # is doing something nobody asked for, and `config.get` with a default
        # would take the default without a word. See the phase's docstring.
        log.error("could not set the workspace's Pulumi config", error=str(exc))
        return 1

    # Per-workspace cloud identity (#2006), in the same relative slot a Terraform
    # run uses: after the engine can understand the program (deps, stack, config)
    # and BEFORE the hooks, so a pre_plan or pre_apply hook that talks to a cloud
    # sees the tokens exactly as it does on a Terraform run.
    #
    # `discover_providers=False`: a Pulumi program is arbitrary code whose
    # provider instances are built at runtime, so there is nothing to enumerate
    # before `preview` -- and `preview` is what needs the credentials. The API
    # reads the engine off the workspace row and mints the workspace's whole
    # resolved mapping.
    #
    # Fatal when it raises, like the Terraform path: falling through would not
    # mean "no cloud credentials", it would mean the agent POOL's, which are
    # broader than the ones this workspace was deliberately moved off (#1442).
    # Propagates, exactly as on the Terraform path: `main` names this failure
    # rather than letting it read as a crash.
    for _k, _v in cloud_identity.run(
        cfg, binary=binary, cwd=Path.cwd(), discover_providers=False
    ).items():
        os.environ[_k] = _v

    # The same execution hooks a Terraform run gets, at the same points (#1559).
    # A workspace's hooks are a property of the workspace, not of the engine it
    # happens to use: before this, a Pulumi run silently ran none of them.
    before, after = ("pre_plan", "post_plan") if not is_update else ("pre_apply", "post_apply")
    rc = _run_pulumi_hook(before)
    if rc:
        return rc

    log.info("running pulumi", phase=phase, argv=argv)
    result = exec_subprocess.run(
        [binary, *argv],
        log_file=log_file,
        child_grace_seconds=float(child_grace),
        tee_to_stdout=True,
    )

    if not is_update and result.exit_code == 0:
        rc = _finish_pulumi_preview(cfg, Path(event_log))
        if rc:
            # The evaluation could not be COMPLETED -- the policy bundle could
            # not be fetched, the OPA binary could not be obtained, or the
            # results could not be POSTed. Not a denial: a denied policy is an
            # ordinary outcome the runner records and posts, and the server's
            # post-plan gate is what holds the run. Fatal for the same reason
            # it is on the Terraform path: without results the gate has nothing
            # to read, and proceeding would hand the update phase a plan no
            # policy ever saw.
            return rc
        # After the preview is reported, so its result is visible whatever the
        # hook does — the same order the Terraform path uses.
        rc = _run_pulumi_hook("post_plan")
        if rc:
            return rc

    # Hand the saved plan to the update phase, which runs in another pod. Skipped
    # for plan-only runs (nothing will consume it) and when the preview failed
    # (there is no plan worth keeping). Best-effort, like Terraform's: a failure
    # here costs the plan-constraint, not the run.
    if (
        result.exit_code == 0
        and not is_update
        and not cfg.plan_only
        and cfg.has_api
        and plan_file
        and Path(plan_file).exists()
    ):
        try:
            from terrapod.runner.phases import uploads

            # Uploaded as it stands. It used to be wrapped with the key it was
            # sealed under, because the update Pod's stack had a different one;
            # one backend, one secrets provider, nothing to carry (#1881).
            uploads.upload_plan_file(cfg, Path(plan_file))
        except Exception as exc:  # noqa: BLE001
            log.warning("pulumi plan-file upload raised (non-fatal)", err=str(exc))

    if is_update and result.exit_code == 0:
        # There is no state to hand back (#1881). The CLI checkpointed to Terrapod
        # as it went and completed the update, which is what turns the last
        # checkpoint into the workspace's one new state version (#1564) — so by
        # the time this line runs, the state is already recorded.
        #
        # Only after a successful update, as before: a hook that runs after a
        # failed one would be reporting on something that did not happen.
        return _run_pulumi_hook("post_apply")
    return result.exit_code


def _run_pulumi_hook(point: str) -> int:
    """Run a hook point, returning its exit code (0 when it passes or has none).

    A failing hook fails the run, exactly as it does on the Terraform path: the
    point of a `pre_apply` hook that exits non-zero is that nothing is applied.
    """
    from terrapod.runner.phases import execution_hooks

    log = structlog.get_logger("runner.job_entrypoint")
    try:
        execution_hooks.run_point(point, env=os.environ.copy())
    except execution_hooks.HookError as exc:
        log.error(f"{point} hook failed", hook=exc.name, rc=exc.exit_code)
        return exc.exit_code
    return 0


def _finish_pulumi_preview(cfg, event_log: Path) -> int:  # type: ignore[no-untyped-def]
    """Report what the preview found, and gate it. Non-zero means stop.

    The same two things the Terraform path posts after a plan, which is what
    the no-op short-circuit, the change badges, drift and conditional auto-apply
    all read (#1560). Reporting is best-effort in the same way: a run whose
    report does not arrive is resolved by the reconciler from its Job's
    outcome, with `has_changes` left unknown, exactly as before this existed.

    **OPA is not best-effort**, and the ordering here is load-bearing (#1567):

      1. the digest is uploaded, because a conditional auto-apply decides on
         the counts it carries;
      2. policies are evaluated and their results POSTed;
      3. only then is the plan-result posted.

    Step 3 is what drives the run out of `planning` and into `complete_plan`,
    where the post-plan gate reads the evaluations. Posting it before step 2
    would have the gate decide against evaluations that have not arrived --
    which, failing closed, holds every apply. That is the shape of the bug
    this issue exists to fix, so it must not be reintroduced by reordering.

    The cost estimate (#1569) comes last, after the plan-result, which is where
    the Terraform path puts it too: nothing gates on a price, and it downloads a
    pricesheet, so ahead of step 3 it would delay every apply for no one.
    """
    from terrapod.runner.phases import opa, pulumi_preview, uploads

    log = structlog.get_logger("runner.job_entrypoint")
    if not cfg.has_api:
        return 0
    try:
        digest = pulumi_preview.parse_event_log(event_log)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not read the preview's event log (non-fatal)", err=str(exc))
        return 0
    if digest is None:
        # No summary event: the preview did not finish one. Saying nothing is
        # right — `has_changes` stays unknown rather than being guessed at.
        log.warning("preview reported no summary; has_changes stays unknown")
        return 0

    try:
        digest_path = pulumi_preview.write_digest(digest, event_log.with_name("preview.json"))
        uploads.upload_plan_json(cfg, digest_path)
    except Exception as exc:  # noqa: BLE001
        log.warning("preview digest upload raised (non-fatal)", err=str(exc))

    # Policy evaluation, against the richer document rather than the digest —
    # the digest is capped at MAX_STEPS and a gate must not decide on a
    # truncated list of resources.
    #
    # Passed as a factory, not a path: this document exists ONLY for OPA (it is
    # never uploaded), so on the common run with no policy set in scope
    # building it would be pure waste that scales with the size of the change.
    # `evaluate_policies` calls this only once the bundle proves non-empty.
    def _policy_input_path() -> Path | None:
        try:
            policy_input = pulumi_preview.build_policy_input(event_log)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not build the policy input", err=str(exc))
            return None
        if policy_input is None:
            return None
        return pulumi_preview.write_policy_input(
            policy_input, event_log.with_name("policy-input.json")
        )

    try:
        opa.evaluate_policies(
            cfg,
            plan_json=_policy_input_path,
            work_dir=_OPA_WORK,
            # Pulumi's preview half, the same shape as Terraform's plan: the
            # API holds the run before the update.
            enforce=False,
        )
    except opa.PolicyEvaluationError as exc:
        log.error("policy evaluation failed", err=str(exc))
        return 1

    try:
        uploads.post_plan_result(cfg, has_changes=bool(digest["has_changes"]))
    except Exception as exc:  # noqa: BLE001
        log.warning("plan-result raised (non-fatal)", err=str(exc))

    # Cost estimate (#1569). AFTER plan-result, exactly where the Terraform path
    # puts it: it is advisory add-on work, and it downloads a pricesheet, so
    # running it earlier would hold the post-plan gate behind a network fetch for
    # a number nothing gates on. Best-effort throughout — a run is never failed
    # by a price.
    _pulumi_cost(cfg, event_log)

    log.info(
        "preview reported",
        has_changes=digest["has_changes"],
        changes=digest["change_summary"],
    )
    return 0


def _pulumi_cost(cfg, event_log: Path) -> None:  # type: ignore[no-untyped-def]
    """Price the preview and upload the estimate. Never raises.

    The whole path is wrapped rather than each step: cost is advisory, so the
    only correct response to any failure here — a log that will not translate,
    an unreachable pricesheet, an engine that raised — is to say nothing and let
    the run finish. `estimate_from_doc` already returns None rather than raising
    for its own failures; this catches the translation's.
    """
    from terrapod.runner.phases import cost, pulumi_preview, uploads

    log = structlog.get_logger("runner.job_entrypoint")
    try:
        tf_json = pulumi_preview.build_cost_input(event_log)
        if tf_json is None:
            return
        estimate = cost.estimate_from_doc(cfg, tf_json)
        if estimate is not None:
            uploads.upload_cost_estimate(cfg, estimate)
    except Exception as exc:  # noqa: BLE001
        log.warning("cost estimate raised (non-fatal)", err=str(exc))


def _fetch_pulumi_plan(cfg, plan_file: str) -> bool:  # type: ignore[no-untyped-def]
    """Download the preview's saved plan into `plan_file`.

    Returns False when there is nothing to fetch — no API, or the artifact is
    absent because the preview predates this being uploaded — so the caller can
    fall back to an unconstrained `up` rather than failing the run.
    """
    if not cfg.has_api or not plan_file:
        return False

    from terrapod.runner.download import download_to_file as _download_to_file

    dest = Path(plan_file)
    headers = {"Authorization": f"Bearer {cfg.auth_token}"} if cfg.auth_token else {}
    result = _download_to_file(
        f"{cfg.api_base}/runs/{cfg.run_id}/artifacts/plan-file",
        dest,
        headers=headers,
        api_url=cfg.api_url,
        retries=cfg.download_retries,
        retry_delay_seconds=cfg.download_retry_delay_seconds,
    )
    if result.ok and dest.exists() and dest.stat().st_size > 0:
        return True
    # A zero-byte or partial file would be worse than none: `up --plan` would
    # read it and fail on malformed content instead of computing its own.
    dest.unlink(missing_ok=True)
    return False


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    _configure_logging()
    _install_signal_logger()
    log = structlog.get_logger("runner.job_entrypoint")

    work_dir_env = os.environ.get("WORK_DIR")
    work_dir = Path(work_dir_env) if work_dir_env else _DEFAULT_WORK_DIR
    _warn_if_world_writable(work_dir, log)

    cfg = RunnerConfig.from_env()
    # Phase-aware artifact name: combined log uploads to {phase}-log.
    log_artifact_phase = cfg.phase

    exit_code = 1
    with log_capture.LogCapture(_COMBINED_LOG) as combined:
        try:
            exit_code = _run_body(cfg, work_dir)
        except BinaryDownloadError as exc:
            log.error("binary download failed", err=str(exc))
            exit_code = 1
        except ConfigurationArchiveError as exc:
            # A known failure that explains itself (#1600): log it as one, not
            # as a crash whose traceback buries the cause.
            log.error("configuration archive unusable", err=str(exc))
            exit_code = 1
        except cloud_identity.CloudIdentityUnavailable as exc:
            # Same reason as above. This one carries the operator's whole
            # explanation in its message -- which identity could not be had and
            # why continuing would have run under the agent pool's broader one --
            # and `log.exception` would bury it under a traceback of our own call
            # stack, which tells the operator nothing they can act on.
            log.error("cloud identity unavailable", err=str(exc))
            exit_code = 1
        except SystemExit as exc:
            exit_code = int(exc.code) if isinstance(exc.code, int) else 1
        except Exception as exc:  # noqa: BLE001
            log.exception("orchestrator crashed", err=str(exc))
            exit_code = 1
        finally:
            # Roll per-phase logs into combined before uploading.
            #
            # `_CONFIGURE_LOG` belongs here and was missing: the configure phase
            # writes ansible's ENTIRE output to it -- every task, the PLAY RECAP,
            # and on a failure the only diagnostic there is -- and without this
            # line none of it reached the uploaded artifact. The stored log held
            # the orchestrator's own structlog lines and nothing else, so a
            # configure that failed looked like a configure that did nothing.
            # Found by running one; `test_every_phase_log_is_rolled_in` derives
            # this tuple from the constants so the next phase cannot repeat it.
            for f in (
                _INIT_LOG,
                _PLAN_LOG,
                _APPLY_LOG,
                _CONFIGURE_LOG,
                _COMPARE_LOG,
                _DEPLOY_LOG,
            ):
                combined.append_file(f)
            # Flush stdout/stderr so anything buffered before the
            # LogCapture handle closes is visible in `kubectl logs`.
            _flush_stdio()

    # Best-effort: combined log and resource profile uploads. These
    # happen AFTER LogCapture exits so its file handle is flushed.
    try:
        log_capture.upload_combined_log(cfg, _COMBINED_LOG, phase=log_artifact_phase)
    except Exception as exc:  # noqa: BLE001
        log.warning("combined log upload raised", err=str(exc))

    # Why it failed, for the run's error message (#1631): tofu's Error:
    # summaries from the latest phase that has them, else the last error the
    # runner logged. Latest phase first, so a plan that failed after a clean
    # init reports the plan.
    # `_CONFIGURE_LOG` belongs here and was missing (#1977): the roll-in loop
    # twenty lines above already lists all four, so a failed configure's reason
    # was scraped from the apply, plan and init logs and never from its own.
    # The same fix applied to one of two sibling lists and not the other.
    reason = failure_reason.failure_reason(
        exit_code,
        [_DEPLOY_LOG, _COMPARE_LOG, _CONFIGURE_LOG, _APPLY_LOG, _PLAN_LOG, _INIT_LOG],
    )
    # An ansible exit code says more than a log scrape can (#1977), and only on
    # a configure -- a tofu run exiting 99 means nothing in particular.
    if cfg.phase == "configure":
        named = failure_reason.ansible_exit_reason(exit_code)
        if named:
            reason = named if not reason else f"{named}: {reason}"

    try:
        resource_profile.post_profile(cfg, exit_code=exit_code, failure_reason=reason)
    except Exception as exc:  # noqa: BLE001
        log.warning("resource profile post raised", err=str(exc))

    log.info("phase complete", phase=cfg.phase, exit_code=exit_code)
    _flush_stdio()

    # Debug mode (#1764). Deliberately the LAST thing, after every upload and
    # after the resource profile and failure reason have been posted, so the
    # run page already carries why it failed. A no-op unless the workspace has
    # debug mode on.
    #
    # Note what this does NOT do: a failed phase returns its exit code above
    # without posting a phase result, so the run is not transitioned to
    # `errored` until the Job goes terminal -- which the hold below postpones.
    # The run stays in `planning`/`applying` for the window, which also holds
    # the workspace's apply queue. See `debug_linger`'s module docstring.
    debug_linger.hold_for_inspection(exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
