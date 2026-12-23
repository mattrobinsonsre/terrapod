"""Run CRUD and lifecycle endpoints (TFE V2 compatible).

UX CONTRACT: Run endpoints are consumed by the web frontend:
  - web/src/app/workspaces/[id]/page.tsx (runs tab: list, create)
  - web/src/app/workspaces/[id]/runs/[runId]/page.tsx (run detail, logs, confirm/discard/cancel)
  Changes to response shapes, attribute names, or status codes here MUST be
  matched by corresponding updates to those frontend pages.

Endpoints:
    POST   /api/v2/runs                              (create run)
    GET    /api/v2/runs/{run_id}                      (show run)
    GET    /api/v2/workspaces/{id}/runs               (list runs)
    POST   /api/v2/runs/{run_id}/actions/apply        (confirm plan for apply)
    POST   /api/v2/runs/{run_id}/actions/discard      (discard plan)
    POST   /api/v2/runs/{run_id}/actions/cancel       (cancel run)
    POST   /api/terrapod/v1/runs/{run_id}/actions/retry        (retry run — create new run from terminal run)
    GET    /api/terrapod/v1/runs/{run_id}/plan                 (plan details)
    GET    /api/v2/plans/{plan_id}                    (plan details by ID)
    GET    /api/v2/plans/{plan_id}/log                (plan log stream)
    GET    /api/v2/plans/{plan_id}/json-output        (structured JSON plan; 302 → presigned)
    GET    /api/terrapod/v1/runs/{run_id}/apply                (apply details)
    GET    /api/v2/applies/{apply_id}                 (apply details by ID)
    PATCH  /api/terrapod/v1/listeners/{id}/runs/{run_id}       (listener status update)
    GET    /api/terrapod/v1/listeners/{id}/runs/next            (poll for next run)
"""

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Literal

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from terrapod.api import serialization
from terrapod.api.capability_access import resolve_capability_or_authenticate
from terrapod.api.dependencies import (
    AuthenticatedUser,
    ListenerIdentity,
    get_current_user,
    get_listener_identity,
    require_runner_for_run,
)
from terrapod.api.engine_scope import load_workspace_scoped
from terrapod.api.errors import UPSTREAM_FAILURE_HEADER, vcs_unavailable
from terrapod.api.ids import parse_id
from terrapod.api.pagination import build_meta, paginate
from terrapod.api.prefixes import TFE_PREFIX, is_tfe_path
from terrapod.api.serialization import engine_version_attr
from terrapod.auth import capabilities as cap
from terrapod.auth import capability_urls
from terrapod.auth.capabilities import has_capability
from terrapod.config import settings
from terrapod.db.models import (
    ConfigurationVersion,
    CostSummary,
    CostSummaryMessage,
    PlanSummary,
    PlanSummaryMessage,
    Run,
    RunHostResult,
    StateVersion,
    VCSConnection,
    Workspace,
    now_utc,
)
from terrapod.db.session import get_db
from terrapod.engines import TERRAFORM
from terrapod.logging_config import get_logger
from terrapod.services import (
    agent_pool_service,
    ansible_auth,
    ansible_ee_service,
    configure_recovery,
    host_results_service,
    inventory_resolve,
    plan_graph_service,
    pool_set,
    run_events,
    run_service,
    variable_service,
    workspace_settings,
)
from terrapod.services.workspace_rbac_service import (
    resolve_workspace_capabilities_for,
)
from terrapod.storage import get_storage
from terrapod.storage.keys import (
    apply_log_key,
    configure_log_key,
    cost_estimate_key,
    host_events_host_key,
    host_events_key,
    host_events_large_key,
    plan_json_output_key,
    plan_log_key,
)
from terrapod.storage.protocol import ObjectNotFoundError

router = APIRouter(tags=["runs"])

# Terrapod-only run endpoints — listener protocol (claim/launch/status/log
# streaming), runner-driven completion (plan-result, apply-result), SSE
# event channels, and the retry action. Dual-mounted under
# /api/terrapod/v1 (canonical) and /api/v2 (deprecated, removed in v0.24.0
# — see #278).
extensions_router = APIRouter(tags=["run-extensions"])
logger = get_logger(__name__)

#: The service's own set, not a copy of it. This WAS a copy, and the two
#: disagreed the moment one moved: `configuring` was added to the service's set
#: so a configure in flight could be cancelled (#1974), and the copy here --
#: which is what `is-cancelable` and `can-cancel` are served from -- went on
#: telling every client a configure could not be. The API would have accepted
#: the cancel it had just advertised as impossible.
_CANCELABLE_STATES = run_service.CANCELABLE_STATES

#: The run states an apply-phase Job is launched from. A plan-only run never
#: reaches either, which is what makes this a usable check on the phase a
#: listener claims when it asks for a runner token -- see `create_runner_token`.
_APPLY_PHASE_STATES = frozenset({"confirmed", "applying"})

#: The `(current, target)` transitions a LISTENER may report.
#:
#: The listener PATCH took a free `status` from the body and handed anything but
#: an apply-capable `planned` to the generic `transition_run` -- where
#: `planned -> confirmed` is a perfectly valid transition. So whoever held a
#: listener certificate could confirm its pool's planned runs, which skips the
#: `run:apply` capability check, the human confirmation itself, the staleness and
#: plan-expiry guards, the cloud-identity staleness check, the
#: CLI-config-version-on-a-VCS-workspace block and the mergeability gate. The
#: post-plan gates still held, because a held run stays in `planning`.
#:
#: **Keyed on the PAIR, not on the target.** `confirmed` is the whole
#: vulnerability from `planned` and is the legitimate apply-phase UNCLAIM from
#: `applying` -- the twin of `planning -> queued`, undoing a claim the API could
#: not serve. A target-only rule either reopens the bypass or breaks the unclaim,
#: and the unclaim failing means a run the API could not serve is stuck rather
#: than returned to the pool.
#:
#: Everything here is a listener REPORTING an outcome it observed. A user act --
#: confirming, discarding, cancelling -- is deliberately absent, including
#: `planning -> discarded`, which exists for a human discarding a run held at a
#: post-plan gate rather than for anything a runner saw.
_LISTENER_REPORTABLE: frozenset[tuple[str, str]] = frozenset(
    {
        ("planning", "planned"),
        ("planning", "errored"),
        ("planning", "queued"),  # the plan-phase unclaim
        ("applying", "applied"),
        ("applying", "errored"),
        ("applying", "confirmed"),  # the apply-phase unclaim, NOT the bypass
        # The configure- and Helm-phase unclaims (#2939). Each pair is a
        # claim being UNDONE because the API could not serve it, which is why
        # they belong in a set whose rule is "a listener reporting an outcome it
        # observed" -- the listener asked for work and the API handed it back.
        # The configure pairs are a fix: its unclaim previously targeted
        # `confirmed`, which is not a valid edge from `configuring`.
        ("configuring", "applying"),
        ("configuring", "queued"),
        ("comparing", "queued"),
        ("comparing", "applying"),
        ("comparing", "configuring"),
        ("deploying", "deploy_confirmed"),
        # The ordinary Helm outcomes a listener reports.
        ("comparing", "compared"),
        ("comparing", "errored"),
        ("deploying", "applied"),
        ("deploying", "errored"),
        # The `canceling` outcomes. A user asked for the cancel; the listener
        # reports which terminal the Job actually reached.
        ("canceling", "canceled"),
        ("canceling", "applied"),
        ("canceling", "errored"),
        # A configure whose Job the listener could not create (#1974).
        # `_report_launch_failed` PATCHes `errored` from whatever status the run
        # is in, and a configure is in `configuring` -- so without this pair the
        # report is refused and the failure is only noticed minutes later, by
        # the reconciler's launch timeout, where a plan and an apply both have
        # it recorded at once.
        #
        # `("configuring", "applied")` is deliberately NOT here. A listener
        # never observes a configure succeeding -- the reconciler drives that
        # from the Job's own outcome -- and granting it would let whoever holds
        # a listener certificate declare a playbook complete, which is the same
        # widening this set's own docstring exists to prevent.
        ("configuring", "errored"),
    }
)


def _rfc3339(dt) -> str:
    # One producer for the FORMAT (#2715): `serialization.rfc3339_or_empty` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339_or_empty(dt)


def _plan_summary_attr(run: Run) -> dict[str, int] | None:
    """Compact plan summary used by the UI to render the badge row.

    Returns None when the runner hasn't uploaded a JSON plan yet, or the
    upload was unparseable — the UI uses None to mean "we don't know"
    and renders nothing, vs an all-zero dict which means "no changes".
    """
    if run.resource_additions is None:
        return None
    return {
        "add": run.resource_additions or 0,
        "change": run.resource_changes or 0,
        "destroy": run.resource_destructions or 0,
        "replace": run.resource_replacements or 0,
        "import": run.resource_imports or 0,
    }


async def _engine_of(run: Run, db: AsyncSession) -> str:
    """The engine a run executes with, which is always its workspace's (#1536).

    For handlers that have not loaded the workspace themselves. `db.get` is
    served from the session's identity map when an RBAC check already did, so
    this is usually no query at all.
    """
    ws = await db.get(Workspace, run.workspace_id)
    return ws.engine


#: Native run statuses that have no representation on the frozen TFE surface,
#: mapped to the status a `go-tfe` client built before they existed can read.
#:
#: `configuring` is the first entry (#1988). `/api/tfe/v2` is a frozen contract
#: and `go-tfe` switches on a fixed status set, so a client that does not know
#: the value would treat it as unrecognised -- and we cannot ship a new one into
#: a binary compiled before it. `applying` is the honest fold: from the CLI's
#: side the configure IS part of the apply, its log is concatenated onto the
#: apply log, and the composite result is what the CLI finally reads.
#:
#: This is the `native`/`terraform` arrangement from #1898 and the
#: `structured`/`hcl` one from #1435 -- the honest name internally, the
#: compatible name on the frozen surface, folded at ONE boundary -- so it needs
#: no new precedent and should gain entries rather than a second mechanism.
#:
#: `canceling` and `queued` joined it in #2378, and they had been going out
#: VERBATIM since the beginning -- neither is a `tfe.RunStatus`, so a `go-tfe`
#: client's `switch r.Status` fell through every case. Measured over the stored
#: vocabulary: of twelve statuses these were the only two the CLI could not
#: parse. `test_the_cli_is_only_shown_statuses_it_knows` exists to catch exactly
#: that and could not, because it asserted over the three post-plan hold
#: statuses rather than over the status a run actually reports; #2378 widened it.
#:
#: **`canceling` folds to `applying`, not to `canceled`.** The survey proposed
#: the terminal word, and it would be a lie in the dangerous direction: a client
#: that reads `canceled` concludes the run is finished while its Job is still
#: winding down and its state upload has not happened. `VALID_TRANSITIONS`
#: reaches `canceling` only from `confirmed`, `applying` and `configuring` --
#: never from `planning` -- so a canceling run is always apply-side, and
#: `applying` is both parseable and true until it reaches `canceled` for real.
#:
#: **`queued` folds by PHASE, which is why this is no longer a bare dict
#: lookup.** Terrapod's `queued` is "waiting for a runner to claim it", and the
#: dispatcher claims it as a plan for an ordinary run and as a configure for a
#: standalone one. `plan_queued` is the honest TFE word for the first;
#: `apply_queued` for the second, because a configure mutates hosts and is
#: queued for something apply-shaped, which is the same reading that already
#: folds `configuring` to `applying`.
#: The Helm pair folds the same way the configure does (#2939): the frozen TFE
#: surface has no vocabulary for a second gate or for a compare, so a run in one
#: of those states is reported as the nearest thing `go-tfe` can represent.
#:
#: `comparing` and `deploying` fold to `applying`, as `configuring` does -- work
#: is in flight and the CLI should keep waiting.
#:
#: **`compared` folds to `planned`, and that is the load-bearing one.**
#: `waitForRun` returns early for anything that is not `pending` or `confirmed`,
#: so `planned` is what tells an attached CLI to stop waiting -- which is
#: exactly right at a review gate, and is what `planned` already means at the
#: first one. Folding it to `applying` instead would leave `tofu apply` blocked
#: on a decision it cannot be shown and cannot make.
#:
#: `deploy_confirmed` folds to `confirmed` for the symmetric reason: it means
#: approved and awaiting a claim, which is what `confirmed` means, and
#: `waitForRun` keeps waiting through it.
_TFE_STATUS_FOLD: dict[str, str] = {
    "configuring": "applying",
    "comparing": "applying",
    "deploying": "applying",
    "compared": "planned",
    "deploy_confirmed": "confirmed",
    "canceling": "applying",
    "queued": "plan_queued",
}

#: The fold `queued` takes when the run is a configure and nothing else.
_TFE_STANDALONE_CONFIGURE_QUEUED = "apply_queued"


def _reported_run_status(run: Run, *, tfe: bool) -> str:
    """The run's status as the requesting surface can represent it.

    A separate function rather than an expression inside the serializer so the
    fold can be driven directly: the property is a relationship between the two
    surfaces, and a test that only ever builds one of them passes whichever way
    the fold is written.
    """
    if not tfe:
        return run.status
    if run.status == "queued" and run_service.is_standalone_configure(run):
        return _TFE_STANDALONE_CONFIGURE_QUEUED
    return _TFE_STATUS_FOLD.get(run.status, run.status)


def _run_variables(run: Run) -> list[dict[str, str]]:
    """This run's own `-var` values, from the encrypted snapshot (#2377).

    Returns `[]` rather than raising on anything unreadable. The column is
    only ever written by `run_service.create_run` through
    `validated_run_variables`, so a value that will not decode means the
    envelope itself is unreadable -- a wrong DEK, say -- and delivering no
    override is then the only safe answer: a run that plans against the
    workspace's own values is recoverable, one that plans against a
    half-decrypted key is not.
    """
    return variable_service.decoded_run_variables(run.run_variables)


def _run_variable_keys(run: Run) -> list[str]:
    """The keys this run overrode. Values are never serialised -- see `_run_json`."""
    return [e["key"] for e in _run_variables(run)]


#: The wire names for a phase profile's figures, keyed by the column-shaped names
#: `run_artifacts` stores. Named here rather than converted with a generic
#: snake-to-kebab rule, so the stored shape and the wire shape are each written
#: down once and neither follows the other by accident.
_PHASE_PROFILE_WIRE = {
    "peak_memory_bytes": "peak-memory-bytes",
    "peak_cpu_usec": "peak-cpu-usec",
    "exit_code": "exit-code",
}


def _phase_profiles_json(run) -> dict[str, dict[str, int | None]]:
    """`{phase: {wire-name: value}}` for the phases that reported (#2475).

    Only the keys this knows about are emitted, so a stored document carrying
    something a newer runner sent cannot leak an unnamed field onto the wire --
    the attribute contract pins what we serialise, and a passthrough would make
    that pin meaningless.
    """
    stored = run.phase_profiles or {}
    out: dict[str, dict[str, int | None]] = {}
    for phase, figures in stored.items():
        if not isinstance(figures, dict):
            continue
        out[phase] = {wire: figures.get(col) for col, wire in _PHASE_PROFILE_WIRE.items()}
    return out


def _run_json(
    run: Run,
    *,
    # Required, with no default (#1536): a run has no engine of its own, and a
    # default is how a Pulumi run came to be reported as a Terraform one (#1523).
    engine: str,
    # Whether the response goes out on the frozen TFE surface, which cannot
    # represent `configuring` (#1988). REQUIRED and with no default for exactly
    # the reason above: either default is wrong in a way nothing would catch --
    # False leaks a status `go-tfe` cannot switch on, True hides the real one
    # from the native API. Route handlers pass `is_tfe_path(request.url.path)`;
    # the runner-protocol endpoints pass False because they are native by
    # definition.
    tfe: bool,
    workspace_name: str = "",
    workspace_has_vcs: bool = False,
    pulumi_bind_plan: bool | None = None,
    state_version_id: str | None = None,
    blocked_by: str | None = None,
    reported_status: str | None = None,
    policy_check_ids: list[str] | None = None,
    task_stage_ids: list[str] | None = None,
) -> dict:
    """Serialize a Run to TFE V2 JSON:API format.

    ``pulumi_bind_plan`` says whether this run's update is bound to the
    operations its preview showed (#1553), which is a property of the decision
    a person is about to confirm rather than of the workspace they cannot see
    from here (#1560). None for a run of any other engine.

    ``blocked_by`` is the post-plan gate holding the run, from
    ``run_service.blocked_by`` -- computed by the caller because it needs the
    database. Callers serializing a run that cannot be held (just created,
    claimed, confirmed, discarded or canceled) leave it None.

    The last three describe a held run in the Terraform Enterprise vocabulary
    (#1704), and are set only when the response uses it -- see
    ``_post_plan_view``. ``reported_status`` replaces ``planning`` in
    ``status``; the id lists fill the ``policy-checks`` and ``task-stages``
    relationships, which is what makes the CLI read and act on them. Left None,
    the response is exactly the 1.x one.
    """
    run_id = f"run-{run.id}"
    acts = run_service.run_actions(run)

    return {
        "data": {
            "id": run_id,
            "type": "runs",
            "attributes": {
                "status": reported_status or _reported_run_status(run, tfe=tfe),
                # Whether the update is bound to the preview (#1553, #1560).
                # Null for an engine with no such distinction.
                "pulumi-bind-plan": pulumi_bind_plan,
                # Which gate holds the run (#1725): `run-task`, `policy`,
                # `security-scan`, `ai-policy`, or null. A POST-PLAN hold
                # reports status `planning` although its plan has finished;
                # this is how a client tells the two apart until 2.0 gives held
                # runs their own status. The two #1837 boundaries hold
                # elsewhere -- `pre_plan` in `queued`, `pre_apply` in `planned`
                # -- so this attribute being set does not imply `planning`, and
                # a client that assumes it will misread both.
                # statuses (#1704).
                "blocked-by": blocked_by,
                "message": run.message,
                # Why a run was discarded (state changed / plan expired /
                # superseded), null otherwise (#646/#647).
                "discard-reason": run.discard_reason,
                "is-destroy": run.is_destroy,
                "auto-apply": run.auto_apply,
                # Conditional auto-apply (#1274): the mode this run was
                # created under, and — when it declined — why, so the UI can
                # explain a run sitting in `planned` rather than leaving the
                # operator to infer it from the counts.
                "auto-apply-mode": run.auto_apply_mode,
                "auto-apply-declined-reason": run.auto_apply_declined_reason,
                "plan-only": run.plan_only,
                # `terraform plan -out=FILE` (#1903). Emitted so a CLI reading
                # the run back sees what it asked for, and `omitempty` on the
                # go-tfe side means false costs nothing on the wire.
                "save-plan": run.save_plan,
                "source": run.source,
                "execution-backend": run.execution_backend,
                # Which engine, not which binary (#1407). The UI resolves phase
                # vocabulary from this — a run is `planning` internally whatever
                # engine it is, but what a person is shown differs. Derived from
                # the workspace and passed in; runs store no copy (#1536).
                "engine": engine,
                # The one version under both its names (#1559); `terraform-version`
                # is permanent, because go-tfe reads it by that name.
                "engine-version": run.engine_version,
                "terraform-version": run.engine_version,
                "terragrunt-enabled": run.terragrunt_enabled,
                "terragrunt-version": run.terragrunt_version,
                "resource-cpu": run.resource_cpu,
                "parallelism": run.parallelism,
                # The configure phase's own (#2499). Always emitted, like its
                # sibling: the runner cannot know the workspace's setting
                # otherwise, and a default drifting between API and runner
                # across a version skew would be invisible.
                "configure-parallelism": run.configure_parallelism,
                "ssh-host-key-policy": run.ssh_host_key_policy,
                "resource-memory": run.resource_memory,
                # The Ansible execution environment this run uses, and how big
                # its sidecar is (#2154). Already RESOLVED on the run, so the
                # listener needs no fallback and the numbers stay recoverable
                # after the deployment default moves. Empty on every plan and
                # apply, which is what renders no sidecar at all.
                "ee-image": run.ee_image,
                "ee-resource-cpu": run.ee_resource_cpu,
                "ee-resource-memory": run.ee_resource_memory,
                # Which agent pool has this run (#1231). At creation this is
                # element 0 of the workspace's pool set; on claim it is
                # REWRITTEN to the pool that actually took it. So on a finished
                # run this answers "where did this execute?" — which with
                # multi-pool routing (#1085) is the first thing you want to know
                # and was previously only visible in the database.
                #
                # Note this differs from the same-named attribute on a
                # workspace, where it is always a projection of element 0. On a
                # run it is the claimant. Null on local-execution runs, and on
                # agent runs whose pool has since been deleted.
                "agent-pool-id": (f"apool-{run.pool_id}" if run.pool_id else None),
                # Every pool that COULD have claimed it, snapshotted at run
                # creation and preserved (only re-ordered) across the claim.
                # Deliberately named apart from the workspace's
                # `agent-pool-ids`, because that is the live configured set
                # and this is a point-in-time snapshot that does not move when
                # the workspace is later re-pointed. Together with the
                # attribute above: "these were the candidates, that one took
                # it."
                "candidate-agent-pool-ids": [f"apool-{p}" for p in pool_set.run_pool_ids(run)],
                # Runner resource profile + OOM detection (#430). All
                # nullable / empty-string for runs that pre-date the
                # feature (or where the runner died before capturing).
                "peak-memory-bytes": run.peak_memory_bytes,
                "peak-cpu-usec": run.peak_cpu_usec,
                "runner-exit-code": run.runner_exit_code,
                # The same figures PER PHASE (#2475). The three above are the
                # last phase to report, which on a composite run -- two runner
                # Jobs, one Run -- means the configure's figures overwrote the
                # apply's, so an operator sizing a runner read the wrong number.
                #
                # `{}` rather than null for a run that predates the column: the
                # honest answer is that no per-phase figures were recorded, and
                # they cannot be reconstructed from the scalars. An empty object
                # says that without a consumer needing a null branch.
                "phase-profiles": _phase_profiles_json(run),
                "runner-exit-reason": run.runner_exit_reason or "",
                "runner-exit-status": run.runner_exit_status or "",
                "error-message": run.error_message,
                "target-addrs": run.target_addrs or [],
                "replace-addrs": run.replace_addrs or [],
                # The Ansible configure half of the run (#1974). `is-configure`
                # is "this run carries a configure", `configure-after-apply`
                # distinguishes a composite from a standalone one, and the two
                # option attributes are what THIS run was asked to configure --
                # empty meaning the workspace's defaults, which is what a
                # git-driven configure runs.
                "is-configure": run.is_configure,
                "configure-after-apply": run.configure_after_apply,
                # What kind of run this IS, in one word (#2507, #2509):
                # `configure`, `full` (a composite) or `plan_apply`. Derived
                # from the two flags above rather than stored, so there is no
                # column and nothing to keep in step with them.
                #
                # Emitted because three surfaces were each deriving it, and the
                # run list derived it wrongly -- a configure-only run is
                # neither a destroy nor plan-only, so it fell through to the
                # default branch and was badged "plan + apply" AND "configure"
                # at once. The vocabulary is the workspace's own
                # `RUN_KIND_REQUIREMENTS`; `run_service.run_kind` says why
                # `plan` is not one of the values a run reports.
                "run-kind": run_service.run_kind(run),
                "playbook": run.playbook or "",
                "limit": run.ansible_limit or "",
                "refresh-only": run.refresh_only,
                "refresh": run.refresh,
                "allow-empty-apply": run.allow_empty_apply,
                "is-drift-detection": run.is_drift_detection,
                "has-changes": run.has_changes,
                # Whether a structured JSON plan exists — gates the Impact
                # graph tab in the UI (#761).
                "has-json-output": bool(run.has_json_output),
                # Cost estimation (#871): whether a cost estimate artifact
                # exists (gates the Cost tab + download URL) and the cached
                # monthly total range for cheap list display.
                "has-cost-estimate": bool(run.has_cost_estimate),
                "cost-currency": run.cost_currency,
                "cost-monthly-min": run.cost_monthly_min,
                "cost-monthly-max": run.cost_monthly_max,
                "plan-summary": _plan_summary_attr(run),
                "workspace-name": workspace_name,
                "workspace-has-vcs": workspace_has_vcs,
                "module-overrides": run.module_overrides,
                # Terrapod-native (#2377). The KEYS this run overrode, never
                # their values: `RunVariable` has no sensitive flag, so any
                # value may be a secret a practitioner typed on a command
                # line, which is why the column holding them is encrypted.
                # Deliberately NOT spelled `variables`, go-tfe's own field:
                # emitting that with the values omitted would read to a
                # go-tfe client as "this run set no variables", which is
                # worse than saying nothing at all.
                "run-variable-keys": _run_variable_keys(run),
                "vcs-commit-sha": run.vcs_commit_sha,
                "vcs-branch": run.vcs_branch,
                "vcs-pull-request-number": run.vcs_pull_request_number,
                "status-timestamps": {
                    k: v
                    for k, v in {
                        "plan-queued-at": _rfc3339(run.created_at),
                        "planning-at": _rfc3339(run.plan_started_at),
                        "planned-at": _rfc3339(run.plan_finished_at),
                        "applying-at": _rfc3339(run.apply_started_at),
                        # WHEN THE RUN ENTERED `applied`, which for a composite
                        # is not when the APPLY finished (#1988). Every key in
                        # go-tfe's `RunStatusTimestamps` is a per-STATUS time --
                        # `AppliedAt`, `ApplyingAt`, `PlannedAt` -- so a client
                        # reads this as the run's completion.
                        #
                        # `apply_finished_at` alone is wrong here and wrong
                        # UNBOUNDEDLY: the composite hand-over sets it when the
                        # apply yields to the configure, so a measured run
                        # reported completion 40.5s early and #1977 exists
                        # because a configure can run for hours. For a
                        # terraform-only run the two are the same instant --
                        # `transition_run` sets `apply_finished_at` on the
                        # transition INTO `applied` -- so nothing changes there.
                        #
                        # Extended one and two phases along for exactly the
                        # same reason (#2939). A Helm run's last phase is its
                        # DEPLOY, so reporting `configure_finished_at` would be
                        # the same lie: the configure hands over to the compare,
                        # which hands over to a review gate that may be open for
                        # hours. The fallback chain is the run's phase order
                        # reversed, so the newest finish that exists wins.
                        "applied-at": _rfc3339(
                            run.deploy_finished_at
                            or run.compare_finished_at
                            or run.configure_finished_at
                            or run.apply_finished_at
                        ),
                        # Native only. The frozen surface has no third phase to
                        # describe and `go-tfe` would ignore these, so they
                        # follow the `configuring`->`applying` fold: the honest
                        # detail on `/api/v1`, the compatible shape on TFE.
                        **(
                            {}
                            if tfe
                            else {
                                "configuring-at": _rfc3339(run.configure_started_at),
                                "configured-at": _rfc3339(run.configure_finished_at),
                                # The Helm pair's own four (#2939), native-only
                                # on the same reasoning: the frozen surface has
                                # no fourth or fifth phase to describe, and
                                # `go-tfe` would ignore them.
                                "comparing-at": _rfc3339(run.compare_started_at),
                                "compared-at": _rfc3339(run.compare_finished_at),
                                "deploying-at": _rfc3339(run.deploy_started_at),
                                "deployed-at": _rfc3339(run.deploy_finished_at),
                            }
                        ),
                    }.items()
                    if v
                },
                "created-at": _rfc3339(run.created_at),
                "updated-at": _rfc3339(run.updated_at),
                "created-by": run.created_by or "",
                "actions": {
                    "is-confirmable": acts.confirmable,
                    "is-discardable": acts.discardable,
                    "is-cancelable": acts.cancelable,
                    "is-retryable": acts.retryable,
                },
                "permissions": {
                    "can-apply": run.status == "planned"
                    and not run.plan_only
                    and run.has_changes is not False,
                    "can-cancel": acts.cancelable,
                    "can-discard": acts.discardable,
                    "can-retry": acts.retryable,
                    "can-force-execute": False,
                    "can-force-cancel": False,
                },
            },
            "relationships": {
                "workspace": {
                    "data": {"id": f"ws-{run.workspace_id}", "type": "workspaces"},
                },
                # The canonical link form for the pool that has the run; the
                # `agent-pool-id` attribute above is kept alongside it (#1063).
                "agent-pool": {
                    "data": (
                        {"id": f"apool-{run.pool_id}", "type": "agent-pools"}
                        if run.pool_id
                        else None
                    ),
                },
                "configuration-version": {
                    "data": (
                        {
                            "id": f"cv-{run.configuration_version_id}",
                            "type": "configuration-versions",
                        }
                        if run.configuration_version_id
                        else None
                    ),
                },
                "plan": {
                    "data": {"id": f"plan-{run.id}", "type": "plans"},
                },
                "apply": {
                    "data": {"id": f"apply-{run.id}", "type": "applies"},
                },
                "task-stages": {
                    "links": {"related": f"/api/v1/runs/{run_id}/task-stages"},
                    **(
                        {"data": [{"id": i, "type": "task-stages"} for i in task_stage_ids]}
                        if task_stage_ids is not None
                        else {}
                    ),
                },
                "policy-checks": {
                    "links": {"related": f"/api/v1/runs/{run_id}/policy-evaluations"},
                    **(
                        {"data": [{"id": i, "type": "policy-checks"} for i in policy_check_ids]}
                        if policy_check_ids is not None
                        else {}
                    ),
                },
                "created-state-version": {
                    "data": (
                        {"id": state_version_id, "type": "state-versions"}
                        if state_version_id
                        else None
                    ),
                },
            },
            "links": {
                "self": f"{TFE_PREFIX}/runs/{run_id}",
            },
        }
    }


async def _get_run(run_id: str, db: AsyncSession) -> Run:
    # A plan, an apply and a configure are all views of a run, so every
    # spelling names the same row. Parsed through the shared helper so a
    # malformed id is a 404 rather than the 500 an uncaught ValueError used
    # to produce (#1699).
    run_uuid = parse_id(run_id, "run-", "plan-", "apply-", "configure-", detail="Run not found")
    run = await run_service.get_run(db, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


async def _get_workspace(
    workspace_id: str, db: AsyncSession, *, request: Request | None = None
) -> Workspace:
    """Load the workspace, scoped to the surface the request arrived on (#1572).

    This router is mounted on BOTH surfaces, so the scoping cannot be a property
    of the router: on `/api/tfe/v2` a workspace belonging to another engine does
    not exist, and on `/api/v1` it does. Before this, the lookup was unscoped
    either way, so `GET /api/tfe/v2/workspaces/{id}/runs` answered 200 for a
    Pulumi workspace whose own `GET .../workspaces/{id}` answered 404 — one
    object, two answers, on the surface whose whole purpose is `terraform` /
    `tofu` / `tfci` compatibility.
    """
    return await load_workspace_scoped(workspace_id, db, request=request)


async def _require_run_ws_capability(
    run: Run,
    required: str,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    request: Request,
) -> None:
    """Check that the user holds the required capability on the run's workspace,
    and that the run belongs to an engine this surface may serve (#1904).

    **The engine check lives here rather than in `_get_run`** because every run
    handler already calls this one, and a handler that skipped it would have a
    far louder problem than an engine leak. Putting it in the loader would have
    meant threading the request through twenty-six call sites; putting it here
    means one.

    What it fixes: `GET /api/tfe/v2/runs/{id}` returned a Pulumi run with 200,
    on the surface whose only purpose is `terraform` / `tofu` / `tfci`
    compatibility — while that run's own workspace answered 404 on the same
    surface. A CLI handed a run it cannot parse gets no error saying so.

    404, not 403: on the compatibility surface a run belonging to another engine
    does not exist as far as that client is concerned, and "forbidden" would
    confirm it exists to a client with no business knowing.

    `request` is **required, not defaulted**, because there is no safe default.
    Defaulting it to None and reading "no request" as "apply the check" makes a
    handler that forgets to pass it 404 every Pulumi run on the *native*
    surface, where they are perfectly legal — `confirm_run` did exactly that
    for the length of one commit. Defaulting the other way would silently
    reopen the leak this exists to close. Required means forgetting is a
    TypeError.
    """
    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if is_tfe_path(request.url.path) and ws.engine != TERRAFORM:
        raise HTTPException(status_code=404, detail="Run not found")
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, required):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires '{required}' capability on workspace",
        )


async def _fetch_vcs_config(
    db: AsyncSession, ws: Workspace, *, ref_override: str = ""
) -> tuple[uuid.UUID, str, str]:
    """HTTP wrapper over `vcs_config_service.fetch_config_version`.

    The fetch itself moved to a service (#1396) so the run-trigger path could
    share it; this keeps the HTTP mapping where it belongs. A workspace we
    cannot fetch for is a 422; a provider outage is somebody else's 5xx, not
    ours, and gets 502/504 with the marker header (#1358).

    **An UNCLASSIFIED git failure is a 422, not a 502.** `_classify`'s default is
    the base `GitError`, so a message nobody has listed lands on the last handler
    here and claims nothing about whose fault it is. It used to default to
    transient, which meant every unrecognised message -- a `vcs-ref` that does
    not exist being the commonest -- was reported as the provider's outage,
    carried the upstream marker, and was retried (#2493).

    That contract was stated here and INCOMPLETE, which is #2471. The two
    handlers below covered the provider's HTTP API; the git CLI raised a bare
    `RuntimeError`, which is neither, so a failed clone sailed past both into
    the catch-all and a run-creation request answered a bare 500 with the git
    error only in the API's own log. The typed `GitError` classes close it.

    **A failed fetch creates NO RUN, and must never fall back to an older
    configuration version.** That is not a consequence of raising here -- it is
    the property worth naming, because the tempting way to "handle" this error
    is to create the run against the last code that did fetch, and applying code
    nobody asked for is worse than not running. The trigger path says the same
    thing in the same words for the same reason (#1396), and
    `test_a_failed_fetch_never_falls_back_to_older_code` fails anyone who
    changes it.
    """
    from terrapod.services import git_fetch, vcs_config_service

    conn = await db.get(VCSConnection, ws.vcs_connection_id)
    repo = ws.vcs_repo_url or ""
    ref = ref_override or ws.vcs_branch
    try:
        return await vcs_config_service.fetch_config_version(db, ws, ref_override=ref_override)
    except vcs_config_service.VCSConfigError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except git_fetch.GitRefNotFound as e:
        # A property of the REQUEST, so it gets its own guidance rather than the
        # generic refusal below: before #2493 a `vcs-ref` naming a SHA the remote
        # does not have was reported as a provider outage, retried, and carried
        # nothing telling the practitioner to fix the ref. Both readings of git's
        # ambiguous wording are named, because we cannot tell them apart here.
        raise HTTPException(
            status_code=422,
            detail=(
                f"Could not fetch {repo}@{ref}: {e}. Check that the ref exists on "
                "the remote, and -- if it is a commit SHA -- that the server allows "
                "fetching unadvertised objects. Nothing was created."
            ),
        ) from e
    except (git_fetch.GitAccessDenied, git_fetch.GitUnsupported) as e:
        # A property of the connection, the repository or the server -- the
        # operator has something to change, and a retry would not help. The
        # message is git's own, already redacted of the credential by `_run_git`.
        raise HTTPException(
            status_code=422,
            detail=f"Could not fetch {repo}@{ref}: {e}. Nothing was created.",
        ) from e
    except git_fetch.GitTimeout as e:
        raise HTTPException(
            status_code=504,
            detail=f"Timed out fetching {repo}@{ref}: {e}. Nothing was created.",
            headers={UPSTREAM_FAILURE_HEADER: "vcs"},
        ) from e
    except git_fetch.GitTransient as e:
        raise HTTPException(
            status_code=502,
            detail=f"Could not fetch {repo}@{ref}: {e}. Nothing was created — try again.",
            headers={UPSTREAM_FAILURE_HEADER: "vcs"},
        ) from e
    except git_fetch.GitError as e:
        # LAST of the git handlers, because every class above subclasses this one.
        # It is what `_classify` returns for a message it does not recognise, and
        # the only honest thing to say about one is git's own words: 422 with no
        # upstream marker, because asserting the provider failed is a claim about
        # a third party we have not established, and 502 + "try again" is how a
        # permanent failure came to be retried and misattributed (#2493).
        raise HTTPException(
            status_code=422,
            detail=f"Could not fetch {repo}@{ref}: {e}. Nothing was created.",
        ) from e
    except httpx.HTTPError as e:
        raise vcs_unavailable(conn, repo, ref, e) from e


#: Run-create attributes that only some engines consume, and which engine each
#: needs. Refused rather than ignored on the others — a stored setting nothing
#: reads is a promise the platform does not keep, and the operator has no way to
#: find that out (#1911).
#:
#: Most run options are NOT here, because they are not Terraform-only: Pulumi
#: reads `target-addrs` and `replace-addrs` as `--target`/`--replace` URNs, and
#: `refresh-only`/`refresh` as `pulumi refresh` and `--refresh=false`.
#:
#: Only a TRUTHY value is refused. A client sending the attribute at its default
#: is not asking for anything, and 422ing that would break callers that serialize
#: every field. Same rule as `_validate_pulumi_bind_plan`.
_ENGINE_SPECIFIC_RUN_ATTRS: dict[str, tuple[str, str]] = {
    # `-allow-empty-apply` is an OpenTofu/Terraform apply flag. `pulumi up` has
    # no equivalent — it carries out whatever the preview produced, empty or not.
    "allow-empty-apply": (TERRAFORM, "the terraform/tofu apply flag of the same name"),
    # `-var` / `-var-file`, and the reason is the VALUE rather than the name:
    # a run variable carries an HCL EXPRESSION (`go-tfe`'s `RunVariable`
    # contract, measured -- see `_RunVariableRow`), and Pulumi has no HCL.
    # Its own equivalent is `pulumi config set`, which is the workspace's
    # variables, not a per-run CLI flag.
    #
    # The TFE surface already 404s a non-Terraform workspace, but `POST
    # /runs` is mounted natively too, so without this a native caller could
    # hand a Pulumi run an HCL string that `pulumi_config` would then treat
    # as a `--path` nested key.
    "variables": (TERRAFORM, "the terraform/tofu -var / -var-file flags"),
}


def _validate_engine_specific_run_attrs(attrs: dict, engine: str | None) -> None:
    """Refuse a run attribute asked for on an engine that has no such thing."""
    for name, (needs, why) in _ENGINE_SPECIFIC_RUN_ATTRS.items():
        if attrs.get(name) and (engine or TERRAFORM) != needs:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"'{name}' applies only to {needs} workspaces ({why}); "
                    f"this workspace runs {engine}."
                ),
            )


@router.post("/runs", status_code=201)
async def create_run(
    request: Request,
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Create a new run. Plan-only requires plan; apply requires write."""
    attrs = body.get("data", {}).get("attributes", {})
    relationships = body.get("data", {}).get("relationships", {})

    ws_data = relationships.get("workspace", {}).get("data", {})
    ws_id = ws_data.get("id", "")
    if not ws_id:
        raise HTTPException(status_code=422, detail="Workspace relationship is required")

    ws = await _get_workspace(ws_id, db, request=request)

    # CLI-initiated runs on VCS-connected agent workspaces: plan is allowed,
    # apply is not — VCS is the source of truth. Non-VCS ("CLI-driven") agent
    # workspaces allow both plan and apply from the CLI.
    # The guard fires when a configuration version is provided (CLI upload).
    # Runs without a CV (UI-queued) will fetch code from VCS downstream.
    plan_only = attrs.get("plan-only", False)
    # `terraform plan -out=FILE` (#1903). Apply-capable, but its apply is
    # deferred until the operator runs `terraform apply FILE`.
    save_plan = bool(attrs.get("save-plan", False))
    # `save-plan` needs no engine check of its own: no engine reads it. It is a
    # run-lifecycle setting — hold this apply-capable run until someone confirms —
    # so it means the same whatever runs the phase.
    _validate_engine_specific_run_attrs(attrs, ws.engine)
    if save_plan and plan_only:
        # Contradictory, so say so. Silently dropping one of them is precisely
        # the failure this attribute was added to fix: a plan-only saved plan
        # would return `save-plan: true` to a CLI that could then never apply
        # the file it was told it had.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'save-plan' and 'plan-only' are mutually exclusive: a saved plan "
            "exists to be applied later, and a plan-only run can never be applied.",
        )
    cv_data = relationships.get("configuration-version", {}).get("data", {})
    cv_id_raw = cv_data.get("id", "") if cv_data else ""
    has_cv = bool(cv_id_raw)
    # Parse the CV id ONCE, up front, with a guard: a malformed id is a client
    # error (422), not a 500. Reused below for the speculative check and the
    # run's configuration_version_id.
    cv_uuid: uuid.UUID | None = None
    if has_cv:
        try:
            cv_uuid = uuid.UUID(cv_id_raw.removeprefix("cv-"))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid configuration-version id",
            ) from exc
    # A run against a speculative configuration version is ALWAYS plan-only
    # (TFE/HCP parity). The cloud backend uploads a speculative CV for
    # `tofu plan` and relies on the server to infer plan-only rather than
    # always setting the run's `plan-only` attribute. Without honoring the CV
    # flag, a CLI `plan` on a VCS-connected workspace is mis-read as an apply
    # and rejected by the guard below (#661).
    # Config-managed guardrail (#535): a catalog-managed workspace runs only the
    # wrapper config the catalog generated for it. A run that pins a different
    # configuration version would diverge it from its catalog item — reject.
    # CV-less re-runs (re-plan/re-apply of the generated config) stay allowed.
    #
    # BEFORE the configuration-version lookup below, deliberately. Such a
    # workspace may pin NO configuration version, so whose it is cannot matter,
    # and this is the answer that tells the operator what to do -- where the
    # ownership 404 would not. It also means a 404 and a 409 cannot be compared
    # to learn whether a given id exists in this workspace, by a caller who may
    # not pin one anyway. And it refuses without a database read.
    if ws.catalog_item_id is not None and has_cv:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This workspace is managed by the service catalog; runs cannot pin a "
                "custom configuration version. Manage it through the catalog."
            ),
        )
    if cv_uuid is not None:
        from terrapod.db.models import ConfigurationVersion

        _cv = await db.get(ConfigurationVersion, cv_uuid)
        # The configuration version must belong to THIS workspace (#2049).
        #
        # Run creation took the relationship on trust, so a run could be created
        # pinning another workspace's configuration version -- or one that does
        # not exist at all, leaving `configuration_version_id` pointing at
        # nothing. Not exploitable today, because the archive key is built from
        # `run.workspace_id` rather than from the CV, so a foreign id simply does
        # not resolve. It is one refactor away from executing another workspace's
        # code under this workspace's identity, and since per-workspace cloud
        # identity that means under its cloud credentials.
        #
        # 404 for both cases rather than 422 for the mismatch: a caller who may
        # not read the other workspace should not learn from the status code that
        # the id exists.
        if _cv is None or _cv.workspace_id != ws.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Configuration version not found for this workspace",
            )
        if _cv.speculative:
            if save_plan:
                # The forcing below would silently turn the saved plan into a
                # plan-only run -- the same swallowed contradiction as the
                # explicit `save-plan` + `plan-only` pair above, arriving by a
                # different door (#1903).
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="A saved-plan run cannot use a speculative configuration "
                    "version: speculative configurations are plan-only, so the saved "
                    "plan could never be applied.",
                )
            plan_only = True
    if ws.execution_mode == "agent" and ws.vcs_connection_id is not None and has_cv:
        if save_plan:
            # Refused for the same reason every CLI apply is refused here —
            # VCS is the source of truth — but said in the vocabulary the
            # operator used. `-out` produces a plan file to apply later, and
            # that apply would never be permitted, so the useful moment to
            # refuse is now rather than after they have the file (#1903).
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Saved-plan runs ('tofu plan -out=FILE') are not allowed from the "
                "CLI on VCS-connected agent workspaces: applying the saved plan would be "
                "a CLI apply, which VCS-connected workspaces reserve for the VCS "
                "integration and the UI. Use 'tofu plan' for a speculative plan.",
            )
        if not plan_only:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Apply is not allowed from the CLI on VCS-connected agent workspaces. "
                "Use 'tofu plan' for speculative plans, or trigger applies via VCS integration and/or the UI.",
            )
        plan_only = True

    # What kind of run this is, resolved by the service's own producer so the
    # capability check and the refusals below cannot disagree with what
    # `create_run` will actually build (#1974). Pure, so calling it here and
    # again inside `create_run` gives the same answer.
    #
    # After every branch that can force `plan_only`, deliberately: a run forced
    # plan-only is not a configure, and asking before the forcing would gate it
    # as one.
    #
    # `configure-after-apply` is read as a TRISTATE (#2413 F12): absent means
    # the workspace's standing setting decides, `true` asks for a composite
    # for this run alone, and `false` asks for a plain apply on a workspace
    # that declares one -- which is the partial the review asked for by name.
    # `attrs.get(...)` cannot express that, so absence is distinguished here.
    requested_after_apply: bool | None = None
    if "configure-after-apply" in attrs:
        raw_after = attrs["configure-after-apply"]
        if not isinstance(raw_after, bool):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="'configure-after-apply' must be a boolean",
            )
        requested_after_apply = raw_after
        # Refused rather than resolved to something smaller. Both exclusions
        # are about there being no apply for a configure to follow, so a caller
        # asking for a composite here asked for an apply they are not going to
        # get -- and accepting the attribute and dropping it is the #2116 class.
        if requested_after_apply and (plan_only or bool(attrs.get("is-destroy", False))):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "'configure-after-apply' asks for a configure to follow an apply, and "
                    + (
                        "this run is plan-only, so there is no apply to follow. Set "
                        "'is-configure' for a configure on its own."
                        if plan_only
                        else "a destroy removes the hosts a configure would target, so there "
                        "is nothing to configure afterwards."
                    )
                ),
            )
        # A composite needs the workspace to declare a configure operation at
        # all, for the same reason `playbook` does below: without it the
        # configure half cannot run, and the caller would get a silent apply.
        if requested_after_apply and not bool(getattr(ws, "configure_enabled", False)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "'configure-after-apply' needs the workspace to declare a configure "
                    "operation (configure-enabled)."
                ),
            )

    is_configure, _configure_after_apply = run_service.resolve_configure_shape(
        ws,
        requested_configure=bool(attrs.get("is-configure", False)),
        requested_after_apply=requested_after_apply,
        plan_only=bool(plan_only),
        is_destroy=bool(attrs.get("is-destroy", False)),
    )
    # A configure option on a run that is not a configure is refused rather than
    # ignored (#2116's class). A workspace with no configure operation is the
    # likeliest way to get here, and silently dropping the playbook would run
    # the wrong thing -- or, on a plan, nothing at all -- with the attribute the
    # caller sent nowhere to be seen.
    if not is_configure:
        for name in ("playbook", "limit"):
            if attrs.get(name):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"'{name}' applies only to a configure run. Set 'is-configure' "
                        "to run the playbook now, or 'configure-after-apply' on the "
                        "workspace to run it after every apply -- and note that the "
                        "workspace must declare a configure operation "
                        "(configure-enabled)."
                    ),
                )

    # Check capability: plan-only needs run:plan; apply needs run:apply, or
    # run:apply-destroy when the run is a destroy (is-destroy=true). A
    # configure is apply-equivalent and needs run:apply -- see
    # `create_run_capability` for why it is not an axis of its own.
    required_cap = cap.create_run_capability(
        plan_only=bool(plan_only),
        is_destroy=bool(attrs.get("is-destroy", False)),
        is_configure=is_configure,
    )
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, required_cap):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires '{required_cap}' capability on workspace",
        )

    # Configuration version (optional) — cv_uuid was parsed + validated above
    # from the same relationship (422 on a malformed id).

    # VCS ref override: plan against an arbitrary branch/tag (always plan-only)
    vcs_ref = attrs.get("vcs-ref", "")
    if vcs_ref:
        if not ws.vcs_connection_id or not ws.vcs_repo_url:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="vcs-ref can only be used on VCS-connected workspaces",
            )
        plan_only = True  # Server-side enforcement — non-default refs are always plan-only

    # If no config version provided and workspace has VCS, fetch code from VCS
    vcs_sha = ""
    vcs_branch = ""
    if cv_uuid is None and ws.vcs_connection_id and ws.vcs_repo_url:
        cv_uuid, vcs_sha, vcs_branch = await _fetch_vcs_config(db, ws, ref_override=vcs_ref)

    # Non-VCS workspace, no CV in the request body (e.g. "Queue Plan" from
    # the UI) — fall back to the latest CLI-uploaded CV. Without this the
    # run is created with configuration_version_id=NULL and the runner
    # 404s trying to download the archive (#358). If no upload has ever
    # succeeded, fail loudly rather than create an unrunnable run.
    #
    # The `or not ws.vcs_repo_url` arm catches a misconfigured workspace
    # with a VCS connection but no repo URL: the VCS branch above
    # requires BOTH to be truthy so would have skipped it, leaving a
    # NULL CV. Treat it the same as a non-VCS workspace here — we can't
    # fetch code from a URL that doesn't exist either way.
    if cv_uuid is None and (not ws.vcs_connection_id or not ws.vcs_repo_url):
        latest_cv = await run_service.get_latest_uploaded_cv(db, ws.id)
        if latest_cv is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Workspace has no uploaded configuration. "
                "Upload one via 'tofu plan' / 'tofu apply' (CLI), or POST a "
                "configuration version + tarball before queueing a run.",
            )
        cv_uuid = latest_cv.id

    try:
        run = await run_service.create_run(
            db,
            workspace=ws,
            message=attrs.get("message", ""),
            is_destroy=attrs.get("is-destroy", False),
            auto_apply=attrs.get("auto-apply"),
            plan_only=plan_only,
            source="tfe-api",
            engine_version=engine_version_attr(attrs, ""),
            configuration_version_id=cv_uuid,
            created_by=user.email,
            is_drift_detection=attrs.get("is-drift-detection", False),
            target_addrs=attrs.get("target-addrs"),
            replace_addrs=attrs.get("replace-addrs"),
            refresh_only=attrs.get("refresh-only", False),
            refresh=attrs.get("refresh", True),
            allow_empty_apply=attrs.get("allow-empty-apply", False),
            save_plan=save_plan,
            is_configure=bool(attrs.get("is-configure", False)),
            configure_after_apply=requested_after_apply,
            playbook=attrs.get("playbook", "") or "",
            ansible_limit=attrs.get("limit", "") or "",
            run_variables=attrs.get("variables"),
        )
    except variable_service.RunVariableRejected as exc:
        # `-var` was accepted and dropped until #2377, so a plan ran against
        # the wrong value and the engine then told the practitioner to pass
        # the flag they had just passed. A 422 naming the key is the point:
        # the one thing worse than refusing a run variable is taking it and
        # ignoring it.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except ansible_ee_service.UnknownExecutionEnvironment as exc:
        # Its own docstring asks for exactly this -- "so a router can answer 422
        # naming the field" -- and no router did, so a workspace whose EE label
        # had since been dropped from the Helm map answered 500. The map is local
        # configuration, so "cannot tell" cannot arise here.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except inventory_resolve.InventoryResolutionFailed as exc:
        # `create_run` raises this deliberately rather than dispatch a Job that
        # would fail inside the phase, and its comment says "the refusal reaches
        # whoever asked for the run". It did not: nothing translated it, so an
        # unparseable inventory answered `Internal server error` with no reason,
        # while the READ route answered 503 naming the offending file. Same
        # status as that route on purpose -- two paths answering differently for
        # one condition is the drift this codebase keeps paying for. Whether a
        # cause that is plainly the operator's deserves a 4xx is one question for
        # BOTH paths, not something to answer differently here.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except workspace_settings.WorkspaceLocked as exc:
        # 409 rather than the 422 its siblings get, and the difference is the
        # point: the request is perfectly well formed and would succeed the
        # moment the padlock came off, so this is a conflict with the
        # workspace's current STATE rather than something unprocessable about
        # what was asked. It also matches what a lock conflict already answers
        # on the TFE surface, so one concept has one status code.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (
        run_service.PlanApplyNotEnabled,
        workspace_settings.ConfigureNotEnabled,
        workspace_settings.PlaybookNotAllowed,
        run_service.PlanOnlyConfigureConflict,
        run_service.ConfigureOptionConflict,
        run_service.SpeculativeConfigureRefused,
    ) as exc:
        # Everything the chokepoint refuses about a run somebody ASKED for:
        # an operation the workspace does not declare (#2116, #1974), and the
        # three incoherent configure requests. Translated rather than restated,
        # so the message an operator reads is the one the rule itself wrote --
        # a router that rephrased it would be a second copy to drift.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    # Attach VCS metadata if we fetched code from VCS
    if vcs_sha:
        run.vcs_commit_sha = vcs_sha
        run.vcs_branch = vcs_branch

    # Queue immediately if no config needed, or config already uploaded
    if cv_uuid is None:
        run = await run_service.queue_run(db, run)
    else:
        from terrapod.db.models import ConfigurationVersion

        cv = await db.get(ConfigurationVersion, cv_uuid)
        if cv and cv.status == "uploaded":
            run = await run_service.queue_run(db, run)

    await db.commit()
    await db.refresh(run)

    return JSONResponse(
        content=_run_json(
            run,
            engine=ws.engine,
            tfe=is_tfe_path(request.url.path),
            workspace_name=ws.name,
            workspace_has_vcs=ws.vcs_connection_id is not None,
            pulumi_bind_plan=_bind_plan_of(ws),
        ),
        status_code=201,
    )


def _bind_plan_of(ws) -> bool | None:
    """Whether this workspace binds an update to its preview, or None if the
    question does not apply to its engine (#1553)."""
    if ws is None or ws.engine != "pulumi":
        return None
    return bool(ws.pulumi_bind_plan)


async def _post_plan_view(
    db: AsyncSession, request: Request, run: Run, *, unresolved_gate: set | None = None
) -> dict:
    """The `_run_json` arguments that describe a run stopped after its plan.

    Always `blocked_by` (#1725). In the Terraform Enterprise vocabulary (#1704)
    also the TFE status of a held run and the ids of its policy checks and task
    stages -- lists that are present, possibly empty, for every run, as TFE's
    are, so a client can tell "none" from "not reported".
    """
    from terrapod.api.post_plan_decisions import reports_tfe_post_plan
    from terrapod.services import policy_check_service, run_task_service

    hold = await run_service.post_plan_hold(db, run)
    gate = hold.gate if hold else None
    if gate is None and run.status in ("queued", "planned"):
        # The #1837 boundaries are not post-plan holds, so `post_plan_hold`
        # never reports them — it pairs each gate with a TFE post-plan status
        # and a `queued`/`planned` run has none. Ask `blocked_by`, which does
        # know them, or a run held before its plan or before its apply reads
        # here as though nothing is holding it.
        gate = await run_service.blocked_by(db, run, unresolved_gate=unresolved_gate)
    view: dict = {"blocked_by": gate}
    if reports_tfe_post_plan(request):
        view["reported_status"] = hold.tfe_status if hold else None
        view["policy_check_ids"] = [c.id for c in await policy_check_service.list_checks(db, run)]
        view["task_stage_ids"] = [
            f"ts-{ts.id}" for ts in await run_task_service.list_run_task_stages(db, run.id)
        ]
    return view


async def _tfe_task_stages_included(
    db: AsyncSession, run: Run, user: AuthenticatedUser
) -> list[dict]:
    """A run's task stages and their results, for a TFE `included` block."""
    from terrapod.api.routers.run_tasks import tfe_task_result_json, tfe_task_stage_json
    from terrapod.services import run_task_service

    ws = await db.get(Workspace, run.workspace_id)
    caps = await resolve_workspace_capabilities_for(db, user, ws) if ws else set()
    if not has_capability(caps, cap.RUN_TASK_READ):
        return []
    can_override = has_capability(caps, cap.RUN_TASK_MANAGE)
    included: list[dict] = []
    for ts in await run_task_service.list_run_task_stages(db, run.id):
        included.append(tfe_task_stage_json(ts, run, can_override=can_override))
        included.extend(tfe_task_result_json(r) for r in ts.results)
    return included


# ── The run queue, natively (#2425 §4.4) ─────────────────────────────────────
#
# On `extensions_router`, which `app.py` mounts with `include_terrapod` ALONE.
# `router` is mounted on BOTH surfaces, so a queue route there would also answer
# at `/api/tfe/v2/runs/queue` -- a TFE path no CLI consumes, serving a document
# with native statuses in it. `test_the_two_native_callers_are_the_runner_protocol_ones`
# caught exactly that when this was first written on `router`, which is the gate
# #2425 §2.2 strengthened doing its job on the next change after it landed.
#
# `/run-queue`, NOT `/runs/queue`, and this is measured rather than stylistic.
# `app.py` includes `router` before `extensions_router`, FastAPI matches in
# declaration order, and `/runs/{run_id}` is on `router` -- so `/runs/queue`
# resolved to `show_run` with `run_id="queue"`. Proven by asking the mounted app
# which route it matches, after a comment I had written claiming the ordering
# held: it did not, and the only reason this is not a 404 in production is that
# the path changed.
#
# A sibling of `/run-capacity` rather than a child of `/runs/` also says the
# honest thing about both: neither is a run resource. One is a view OVER runs
# and the other is two integers about load, and nesting either under `/runs/`
# buys a path segment in exchange for an ordering dependency on an include
# order fifty lines away in another module.


@extensions_router.get("/run-queue")
async def native_run_queue(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The deployment's run queue, with each run's position.

    The same queue `/api/tfe/v2/organizations/default/runs/queue` serves, which
    until now was the ONLY door to it -- so the `terraform`/`tofu` cloud backend
    could tell a waiting practitioner how far down they were and nothing else
    could. An agent asked "why has my run not started" could list runs and not
    see the queue at all.

    The reason that surface was the only one is recorded as *"a native path would
    carry an `organizations/default` segment, which Terrapod does not have"* --
    true of the PATH and not of the data. The counts and positions carry no
    identity, as the TFE route's own docstring says, so the org segment was the
    whole obstacle and this route simply does not have one.

    **Same population, deliberately.** `visible_run_queue` is the one producer:
    which runs are LISTED is filtered by the caller's `run:read`, the POSITIONS
    are computed over the whole queue, and the queue is Terraform-only because
    the underlying query is. That last is worth knowing rather than fixing here:
    a native queue covering every engine would compute positions over a
    different population, so the same run would have two different positions
    depending on which route you asked. Equal populations is the property that
    makes these two routes consistent, and widening one of them is a decision
    rather than a tidy-up.

    Serialised for the surface that asked, which on this router is always the
    native one -- so the status is the real one: a native consumer wants
    `configuring` rather than the folded `applying`, which is the #1988 split.

    DERIVED from the request rather than hardcoded `tfe=False`, even though this
    route cannot be reached on the frozen surface. Hardcoding would be correct
    today and would make the handler assert its own mounting, which is a fact
    fifty lines away in `app.py`; `is_tfe_path` is right however it is mounted,
    and it keeps the one gate on this out of the business of maintaining a list
    of handlers allowed to know better.

    Oldest first -- a queue is served in the order it was joined, the opposite of
    every other run listing here.
    """
    from terrapod.api.routers.tfe_v2 import visible_run_queue

    tfe = is_tfe_path(request.url.path)
    items = []
    for run, position, engine in await visible_run_queue(db, user):
        document = _run_json(run, engine=engine, tfe=tfe)
        # Attached here rather than inside `_run_json`, for the reason that
        # function's TFE sibling gives: a run read through `GET /runs/{id}` has
        # no position to report, and emitting a hardcoded 0 there while this
        # list says 3 would be two answers to one question.
        document["data"]["attributes"]["position-in-queue"] = position
        items.append(document["data"])
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@extensions_router.get("/run-capacity")
async def native_run_capacity(
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """How many runs are waiting and running, deployment-wide.

    The native door to what `/api/tfe/v2/organizations/default/capacity` serves.
    Two integers about load, carrying no identity -- which is why neither route
    filters them by who is asking, and why the org segment was the only thing
    keeping this off the native surface.

    `pending` is `WAITING_STATES`, which includes a run whose configuration
    version is still uploading; `running` is `EXECUTING_STATES`. The same
    population as the queue above, so `position - running` is the number of runs
    ahead of yours, exactly as the cloud backend computes it.

    NOT under `/runs/`, because it is not a run resource and a `/runs/capacity`
    path would sit in front of `/runs/{run_id}` claiming a run id that reads
    like a word. The id is `default`, the organization name, matching what the
    TFE document's `primary` field means.
    """
    from terrapod.api.dependencies import DEFAULT_ORG

    pending, running = await run_service.organization_run_capacity(db)
    return JSONResponse(
        content={
            "data": {
                "id": DEFAULT_ORG,
                "type": "run-capacity",
                "attributes": {"pending": pending, "running": running},
            }
        }
    )


@router.get("/runs/{run_id}")
async def show_run(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show a run. Requires read on workspace."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    ws = await db.get(Workspace, run.workspace_id)

    # Look up state version created by this run (detail endpoint only)
    sv_result = await db.execute(
        select(StateVersion.id).where(StateVersion.run_id == run.id).limit(1)
    )
    sv_uuid = sv_result.scalar_one_or_none()
    sv_id = f"sv-{sv_uuid}" if sv_uuid else None

    view = await _post_plan_view(db, request, run)
    document = _run_json(
        run,
        engine=ws.engine,
        tfe=is_tfe_path(request.url.path),
        workspace_name=ws.name if ws else "",
        workspace_has_vcs=bool(ws and ws.vcs_connection_id),
        pulumi_bind_plan=_bind_plan_of(ws),
        state_version_id=sv_id,
        **view,
    )
    # How long a configure has been quiet (#1977). Present only while one is in
    # flight, which is runtime adaptation rather than an accidental asymmetry:
    # #1977's own standing requirement is to "surface what is relevant to what
    # the deployment actually contains", and a terraform-only deployment never
    # sees this key at all. Gating it on the status is also what keeps it to one
    # Redis GET for exactly the runs a run page is already polling, and zero for
    # every other run read -- `_run_json` is sync and could not do this without
    # a Redis call on every read of every run.
    if run.status == "configuring":
        from terrapod.services.run_reconciler import last_output_at

        quiet_since = await last_output_at(str(run.id), "configure")
        if quiet_since is not None:
            document["data"]["attributes"]["last-output-at"] = _rfc3339(quiet_since)

    # The CLI reads a run's task stages with `include=task_stages` and needs
    # each stage's `stage` attribute from `included` (#1704).
    includes = {i.strip() for i in request.query_params.get("include", "").split(",")}
    if "task_stages" in includes and view.get("task_stage_ids") is not None:
        document["included"] = await _tfe_task_stages_included(db, run, user)
    return JSONResponse(content=document)


@router.get("/workspaces/{workspace_id}/runs")
async def list_workspace_runs(
    request: Request,
    workspace_id: str = Path(...),
    page_number: int = Query(1, alias="page[number]"),
    page_size: int = Query(20, alias="page[size]"),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List runs for a workspace. Requires read."""
    ws = await _get_workspace(workspace_id, db, request=request)
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.RUN_READ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requires read permission on workspace",
        )
    # Runs are the one deliberate exception to the "absent → full list"
    # convention: run history grows without bound, so this endpoint keeps a
    # sensible bounded default page (20) rather than returning everything.
    # It honours page[size]/page[number] and always emits meta.pagination so
    # clients can page through the full history. (See pagination.py.)
    if page_size < 1:
        page_size = 20
    page_size = min(page_size, 100)
    if page_number < 1:
        page_number = 1

    runs = await run_service.list_workspace_runs(db, ws.id, page_number, page_size)
    total = await run_service.count_workspace_runs(db, ws.id)
    has_vcs = ws.vcs_connection_id is not None
    bind_plan = _bind_plan_of(ws)
    # One query for the page rather than one per run (#1837). See `blocked_by`.
    from terrapod.services.run_task_service import runs_with_unresolved_gate

    unresolved_gate = await runs_with_unresolved_gate(db, [r.id for r in runs])
    return JSONResponse(
        content={
            "data": [
                _run_json(
                    r,
                    engine=ws.engine,
                    tfe=is_tfe_path(request.url.path),
                    workspace_name=ws.name,
                    workspace_has_vcs=has_vcs,
                    pulumi_bind_plan=bind_plan,
                    **await _post_plan_view(db, request, r, unresolved_gate=unresolved_gate),
                )["data"]
                for r in runs
            ],
            "meta": build_meta(total, page_number, page_size),
        }
    )


@router.post("/runs/{run_id}/actions/apply")
async def confirm_run(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Confirm a planned run for apply. Requires write."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(
        run,
        cap.confirm_capability(run.is_destroy),
        user,
        db,
        request=request,
    )

    # No-op apply guard: a plan with has_changes=False has nothing to apply.
    # The reconciler short-circuits these directly to `applied`, so this
    # endpoint should only see them in narrow races (or for legacy data
    # predating that fix). Reject explicitly so the API and the UI surface
    # the same answer.
    if run.has_changes is False:
        raise HTTPException(
            status_code=422,
            detail="Plan reported no changes — there is nothing to apply.",
        )

    # Block apply of CLI-uploaded code on VCS-connected agent workspaces.
    #
    # The test is the CONFIGURATION VERSION's source, not the run's (#1307).
    # What this guard protects against is applying code that came in over the
    # API on a workspace whose code is supposed to come from VCS — that is a
    # property of the code, and the code is the CV. Keying it off the run's
    # source instead made it a proxy that was wrong in one direction: a run
    # trigger fired by an upstream apply created its run with `source="tfe-api"`
    # and pointed it at the destination's latest VCS-fetched CV, so it was
    # refused for not being VCS-managed while applying VCS-managed code. That
    # left the downstream half of run triggers non-functional on exactly the
    # workspaces most likely to use them.
    #
    # Exempt for the same reasons as before: destroys don't depend on uploaded
    # code at all, and a run already carrying a `vcs_commit_sha` was fetched
    # from VCS by the poller or a UI-queued ref.
    if not run.is_destroy and not run.vcs_commit_sha and run.source != "drift-detection":
        ws = await db.get(Workspace, run.workspace_id)
        if ws and ws.execution_mode == "agent" and ws.vcs_connection_id is not None:
            cv_source = ""
            if run.configuration_version_id:
                cv = await db.get(ConfigurationVersion, run.configuration_version_id)
                cv_source = (cv.source if cv else "") or ""
            if cv_source != "vcs":
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "This run's configuration version was uploaded over the API "
                        f"(source '{cv_source or 'unknown'}'), and this workspace is "
                        "VCS-connected — only VCS-managed code can be applied here. "
                        "Push the change and let the VCS poller create the run."
                    ),
                )

    try:
        run = await run_service.confirm_run(db, run)
        await db.commit()
    except run_service.ApplyBlocked as e:
        # Mergeability gate rejected (apply-then-merge mode). `vcs_apply_blocked_reason`
        # is already persisted on the run by the gate; the 422 surfaces the
        # provider's own language to the API caller (web UI, terraform CLI).
        await db.commit()
        raise HTTPException(status_code=422, detail=str(e.reason)) from e
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return JSONResponse(
        content=_run_json(
            run,
            engine=await _engine_of(run, db),
            tfe=is_tfe_path(request.url.path),
        )
    )


@router.post("/runs/{run_id}/actions/discard")
async def discard_run(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Discard a planned run. Requires plan."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_CANCEL, user, db, request=request)
    try:
        run = await run_service.discard_run(db, run)
        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return JSONResponse(
        content=_run_json(
            run,
            engine=await _engine_of(run, db),
            tfe=is_tfe_path(request.url.path),
        )
    )


@router.post("/runs/{run_id}/actions/cancel")
async def cancel_run(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Cancel a run. Requires plan."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_CANCEL, user, db, request=request)
    try:
        run = await run_service.cancel_run(db, run)
        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return JSONResponse(
        content=_run_json(
            run,
            engine=await _engine_of(run, db),
            tfe=is_tfe_path(request.url.path),
        )
    )


def _retry_capability(run: Run) -> str:
    """What retrying `run` requires: exactly what creating that run would.

    A retry is a new run, so it must not let anyone queue what they could not
    queue directly. It used to check `run:cancel`, which a plan-level role
    holds, so such a role could retry an apply-capable run and, on a workspace
    that auto-applies, apply it (#1599).

    It does not mirror `create_run`'s gate -- it IS that gate, through the same
    producer, which is what stops the two drifting when a third kind of run
    arrives (#1976).
    """
    return cap.create_run_capability(
        plan_only=bool(run.plan_only),
        is_destroy=bool(run.is_destroy),
        is_configure=bool(run.is_configure),
    )


#: The one body field `actions/retry` accepts. A BOOLEAN rather than a
#: `scope=outstanding` enum, for the reason recorded on #1966: a value that has
#: to be spelled correctly across the API, the SDK, MCP and the UI will be
#: mistyped into a third meaning eventually, and a boolean cannot be.
_ONLY_OUTSTANDING = "only-outstanding-hosts"


async def _wants_only_outstanding(request: Request) -> bool:
    """Whether this retry was asked to cover only the outstanding hosts.

    Read off the raw `Request` rather than declared as a body model, the same
    way `api/pagination.py` reads its params: the field is optional on a route
    that has never taken a body, and declaring one would change the route's
    signature for every existing caller to add one boolean.

    A missing, empty or unparseable body means False -- the pre-#1973
    behaviour, which is a full retry. Only the literal `true` opts in, so a
    caller that sends the key with a string or a number gets the safe answer
    rather than a surprising one.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - absent or malformed body is simply "no"
        return False
    if not isinstance(body, dict):
        return False
    return body.get(_ONLY_OUTSTANDING) is True


@extensions_router.post("/runs/{run_id}/actions/retry")
async def retry_run(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Retry a terminal run by creating a new run with the same parameters.

    Creates a new run for the same workspace using the same configuration
    version, VCS metadata, and settings as the original run. Only terminal
    runs (errored, canceled, discarded, applied, planned plan-only) can be retried.
    Requires what creating that run would: `run:plan` for a plan-only run,
    `run:apply` for an apply-capable one, `run:apply-destroy` for a destroy.

    **With `{"only-outstanding-hosts": true}` on a configure run, the new run
    covers only the hosts this one did not configure** (#1973) -- the partial
    recovery this issue exists for. The remainder is subtracted from the run's
    own resolved-inventory artifact rather than read off the failures, because
    under `serial:` + `any_errors_fatal` the hosts a play never reached appear
    in no callback event and no PLAY RECAP, so a retry built from failures fixes
    the failures and silently leaves the rest unconfigured.

    A **canceled** configure is a partial configure, so it retries this way too:
    `canceled` is already terminal, and resuming it is the same subtraction.

    The new run is always a STANDALONE configure, whatever the source was. For a
    composite the hosts are the only thing left to do -- the apply landed, and
    re-running it to reach them would be an infrastructure change nobody asked
    for.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, _retry_capability(run), user, db, request=request)

    is_terminal = run.status in run_service.TERMINAL_STATES or (
        run.plan_only and run.status == "planned"
    )
    if not is_terminal:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot retry run in non-terminal state '{run.status}'",
        )

    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    only_outstanding = await _wants_only_outstanding(request)
    retry_limit = run.ansible_limit or ""
    # A composite's `is_configure` is deliberately NOT carried forward below; a
    # remainder retry overrides that, because the hosts are the only thing left.
    retry_is_configure = bool(run.is_configure) and not bool(run.configure_after_apply)
    outstanding: list[str] = []

    if only_outstanding:
        if not run.is_configure:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"'{_ONLY_OUTSTANDING}' applies to a configure run; "
                    f"run-{run.id} configured no hosts."
                ),
            )
        outstanding = await configure_recovery.outstanding_hosts(db, run)
        if not outstanding:
            # MUST refuse rather than fall through. An empty `ansible_limit`
            # means the workspace's own default, so queueing this would silently
            # retry the WHOLE inventory -- the opposite of what was asked, and
            # the one outcome a remainder retry exists to prevent. The same
            # refusal covers the unreadable-artifact case, where the remainder
            # is empty by design.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"run-{run.id} has no outstanding hosts, so there is nothing "
                    f"to retry. Retry without '{_ONLY_OUTSTANDING}' to re-run the "
                    "whole limit."
                ),
            )
        retry_limit = configure_recovery.remainder_limit(outstanding)
        retry_is_configure = True

    # Defensive: if the source run has no CV (e.g. it was queued by an
    # older fire_run_triggers before #439, or by some other path that
    # forgot to attach one), pick the workspace's latest uploaded CV
    # rather than faithfully copying the null forward. A retry with no
    # CV would just re-hit the runner's "no configuration archive (HTTP
    # 404)" exit — preserving the bug instead of clearing it. Existing
    # null-CV runs already in the DB become retry-able after this.
    cv_id_for_retry = run.configuration_version_id
    if cv_id_for_retry is None:
        from terrapod.db.models import ConfigurationVersion

        cv_result = await db.execute(
            select(ConfigurationVersion.id)
            .where(
                ConfigurationVersion.workspace_id == ws.id,
                ConfigurationVersion.status == "uploaded",
            )
            .order_by(ConfigurationVersion.created_at.desc())
            .limit(1)
        )
        cv_id_for_retry = cv_result.scalar_one_or_none()
        if cv_id_for_retry is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Source run has no configuration version and the workspace has "
                    "never had one uploaded; nothing to retry against."
                ),
            )

    try:
        new_run = await run_service.create_run(
            db,
            workspace=ws,
            message=(
                f"Retry of run-{run.id} for {len(outstanding)} outstanding host(s)"
                if only_outstanding
                else f"Retry of run-{run.id}"
            ),
            source=run.source,
            plan_only=run.plan_only,
            # Without this a retried destroy came back as an ordinary apply of the
            # same configuration — the opposite of what was asked for.
            is_destroy=run.is_destroy,
            # And the same class for a configure (#1974): a retried configure
            # that dropped these came back as an ordinary apply, which on a
            # configure-only workspace is refused and on a workspace with both
            # is an apply nobody asked for. Only the STANDALONE request is
            # copied -- a composite is resolved from the workspace, so passing
            # its flag would pin it to a setting that may since have changed.
            is_configure=retry_is_configure,
            playbook=run.playbook or "",
            ansible_limit=retry_limit,
            configuration_version_id=cv_id_for_retry,
            created_by=user.email,
            target_addrs=run.target_addrs,
            replace_addrs=run.replace_addrs,
            refresh_only=run.refresh_only,
            refresh=run.refresh,
            allow_empty_apply=run.allow_empty_apply,
        )

        # Copy VCS metadata and module overrides from the original run
        new_run.vcs_commit_sha = run.vcs_commit_sha
        new_run.vcs_branch = run.vcs_branch
        new_run.vcs_pull_request_number = run.vcs_pull_request_number
        new_run.module_overrides = run.module_overrides
        new_run.module_impact_module_id = run.module_impact_module_id
    except ansible_ee_service.UnknownExecutionEnvironment as exc:
        # Its own docstring asks for exactly this -- "so a router can answer 422
        # naming the field" -- and no router did, so a workspace whose EE label
        # had since been dropped from the Helm map answered 500. The map is local
        # configuration, so "cannot tell" cannot arise here.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except inventory_resolve.InventoryResolutionFailed as exc:
        # `create_run` raises this deliberately rather than dispatch a Job that
        # would fail inside the phase, and its comment says "the refusal reaches
        # whoever asked for the run". It did not: nothing translated it, so an
        # unparseable inventory answered `Internal server error` with no reason,
        # while the READ route answered 503 naming the offending file. Same
        # status as that route on purpose -- two paths answering differently for
        # one condition is the drift this codebase keeps paying for. Whether a
        # cause that is plainly the operator's deserves a 4xx is one question for
        # BOTH paths, not something to answer differently here.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except workspace_settings.WorkspaceLocked as exc:
        # 409 rather than the 422 its siblings get, and the difference is the
        # point: the request is perfectly well formed and would succeed the
        # moment the padlock came off, so this is a conflict with the
        # workspace's current STATE rather than something unprocessable about
        # what was asked. It also matches what a lock conflict already answers
        # on the TFE surface, so one concept has one status code.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (
        run_service.PlanApplyNotEnabled,
        workspace_settings.ConfigureNotEnabled,
        workspace_settings.PlaybookNotAllowed,
        run_service.PlanOnlyConfigureConflict,
        run_service.ConfigureOptionConflict,
        run_service.SpeculativeConfigureRefused,
    ) as exc:
        # The same set the create route translates: a retry is a new run, so a
        # workspace whose declaration has changed since the original can refuse
        # it, and the refusal is as useful here as there.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    new_run = await run_service.queue_run(db, new_run)
    await db.commit()

    return JSONResponse(
        content=_run_json(new_run, engine=ws.engine, tfe=is_tfe_path(request.url.path)),
        status_code=201,
    )


# ── Phase Status Mapping ─────────────────────────────────────────────────


def _plan_status(run: Run) -> str:
    """Map run status to go-tfe plan phase status."""
    s = run.status
    if s in ("pending", "queued"):
        return "pending"
    if s == "planning":
        # A run held at a post-plan gate has a finished plan (#1725). Reporting
        # it `running` kept go-tfe's plan log reader polling, so `tofu apply`
        # hung on a held run until something else ended it.
        return "finished" if run_service.is_held_at_gate(run) else "running"
    if s in (
        "planned",
        "confirmed",
        "applying",
        "canceling",
        "configuring",
        # The Helm pair and its gate (#2939). All four are post-apply, so the
        # plan is as finished for them as it is for `configuring` -- and the
        # reason they must be listed is the one two comments down: an unlisted
        # status is handed to `go-tfe` verbatim.
        "comparing",
        "compared",
        "deploy_confirmed",
        "deploying",
        "applied",
    ):
        # `canceling` only arises from `applying`, by which point the
        # plan phase is finished — report it accordingly.
        #
        # `configuring` likewise — it is the post-apply phase, so the plan is
        # long finished. It is listed for the reason `_apply_status` records
        # below: this function ends in `return s`, so an unlisted status is
        # handed to `go-tfe` verbatim, and `configuring` is not a value it can
        # switch on.
        return "finished"
    if s == "errored":
        # Errored during plan phase (plan never finished)
        if run.plan_finished_at is None:
            return "errored"
        return "finished"
    if s in ("canceled", "discarded"):
        return "canceled"
    return s


def _apply_status(run: Run) -> str:
    """Map run status to go-tfe apply phase status."""
    s = run.status
    if s in ("pending", "queued", "planning", "planned"):
        return "unreachable"
    if s == "confirmed":
        return "pending"
    if s in (
        "applying",
        "canceling",
        "configuring",
        # The Helm pair and its gate (#2939), on the same reasoning
        # `configuring` is here: from the CLI's side every phase of the run it
        # is attached to IS part of the apply, so the apply sub-resource stays
        # `running` until the whole run is terminal. And it MUST be listed --
        # this function ends `return s`, so an unlisted status is handed to
        # `go-tfe` verbatim, and none of these is a value it can switch on.
        "comparing",
        "compared",
        "deploy_confirmed",
        "deploying",
    ):
        # `canceling` is "apply is in flight and being killed". From the
        # phase-status view it's still running until the reconciler
        # resolves it to a terminal.
        #
        # `configuring` reads `running` too, and that is the concatenation
        # design rather than an approximation (#1988): from the CLI's side the
        # configure IS part of the apply, so the apply stays `running` until
        # the whole run is terminal and the composite result is what the client
        # finally reads. Leaving it out mattered more than it looks -- this
        # function ends in `return s`, so an unlisted status is handed to
        # `go-tfe` verbatim, and `configuring` is not a value it can switch on.
        return "running"
    if s == "applied":
        return "finished"
    if s == "errored":
        # `apply_started_at` is the discriminator, and `apply_finished_at` is
        # emphatically NOT one (#1988).
        #
        # This read `apply_started_at and not apply_finished_at`, which cannot
        # be true for any run the state machine produces: `transition_run` sets
        # `apply_finished_at` on the very transition to `errored`
        #
        #     target_status in ("applied", "errored")
        #     and run.apply_started_at
        #     and not run.apply_finished_at   ->  run.apply_finished_at = now
        #
        # so by the time this function reads the run the timestamp is always
        # set, the branch fell through, and EVERY failed apply reported
        # `unreachable` -- which means "the apply never ran". The CLI was told
        # the apply had not happened on the one surface an operator reads to
        # decide whether to re-run it, while the apply had in fact run and
        # failed. The `errored` return was effectively dead code.
        #
        # Whether the apply STARTED is the honest question, and it is answered
        # correctly for the two cases that leave the timestamp None: a
        # plan-phase failure never sets it, and the apply-phase unclaim (#1646)
        # deliberately clears it so a later error cannot record an apply that
        # never happened.
        #
        # It is NOT the same question as "did the engine run", and there is one
        # reachable case where the two diverge. `apply_started_at` is stamped
        # when the apply is DISPATCHED (`transition_run`, on the hop into
        # `applying`), not when the engine starts, so a run whose Job never
        # produced a running pod has it set: `_check_unschedulable` and
        # `_check_stale` in the reconciler both read it as `phase_start` and
        # then `_handle_failed`, which errors the run. An `ImagePullBackOff`, a
        # cluster with no room, or a listener that died mid-launch therefore
        # reports `errored` -- "the apply ran and failed" -- for an apply that
        # provably mutated nothing.
        #
        # Reported deliberately rather than guessed at. Telling those apart
        # needs a signal for "the engine executed", which this function does
        # not have and which no existing timestamp approximates: `job_name` is
        # None for one of the two paths and set for the other. Inventing one is
        # a new column, so it is not patch material, and guessing from these
        # timestamps is exactly what produced the bug above. `errored` is at
        # least not the lie `unreachable` was for every genuinely failed apply,
        # which is the defect this branch exists to fix -- but a consumer that
        # branches on `errored` to mean "state may be partially applied" will
        # be over-cautious here, and the release notes say so.
        #
        # Apply succeeded, configure failed (#1988). The apply genuinely
        # happened and a state version is committed, so reporting `errored`
        # here would tell the CLI the infrastructure change failed when it
        # landed -- and an operator reading that would re-run an apply that
        # does not need re-running. `configure_started_at` is the signal, and
        # it is set on ENTERING `configuring`, which is after the apply has
        # finished successfully: the state machine has no edge from a failed
        # apply to a configure (#1407 point 1a), so its presence means the
        # apply succeeded.
        # The same discrimination one and two phases along (#2939). A run
        # whose apply succeeded and whose COMPARE or DEPLOY then failed is
        # `errored` with both apply timestamps set and a state version
        # committed -- indistinguishable, from the apply's own columns, from a
        # run whose apply failed. Each later phase's `*_started_at` is the
        # signal, and each is set only on entering a status the state machine
        # cannot reach from a failed apply, so its presence means the apply
        # landed.
        #
        # Checked before `apply_started_at`, in sequence order, because the
        # question is "did any LATER phase begin" and the first match answers
        # it.
        if run.configure_started_at or run.compare_started_at or run.deploy_started_at:
            return "finished"
        if run.apply_started_at:
            return "errored"
        return "unreachable"
    if s in ("canceled", "discarded"):
        return "canceled"
    return s


# ── Run Events (go-tfe compatibility) ────────────────────────────────────


@router.get("/runs/{run_id}/run-events")
async def list_run_events(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List run events (status transitions) for go-tfe compatibility.

    go-tfe uses this endpoint to track run progress during cloud runs.
    We synthesize events from the run's status timestamps.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    events = []
    event_pairs = [
        ("queued", run.created_at),
        ("planning", run.plan_started_at),
        ("planned", run.plan_finished_at),
        ("applying", run.apply_started_at),
        ("applied", run.apply_finished_at),
    ]

    for i, (action, ts) in enumerate(event_pairs):
        if ts is None:
            continue
        events.append(
            {
                "id": f"re-{run.id}-{i}",
                "type": "run-events",
                "attributes": {
                    "action": action,
                    "created-at": _rfc3339(ts),
                },
                "relationships": {
                    "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
                },
            }
        )

    return JSONResponse(content={"data": events})


# ── Per-host results (#1928) ─────────────────────────────────────────────
#
# On `extensions_router`, which is mounted NATIVE-ONLY, rather than on `router`,
# which is dual-mounted onto the TFE surface. No CLI consumes a configure's
# per-host results -- they are not on `docs/tfe-cli-surface.md` -- so putting
# them on `router` would grow the frozen compatibility surface by four routes
# for no consumer, and would put them behind the engine filter every
# TFE-mounted router carries (#1905), which an Ansible workspace is exactly the
# wrong side of.


def _host_result_json(row: RunHostResult, run: Run) -> dict:
    """One host's summary.

    `status` is DERIVED rather than stored, so one reader cannot disagree with
    another about what the counters mean. It used to be derived inline here,
    which made that claim true of this route alone -- #1973 needs the same
    judgement to decide which hosts a retry must cover, and a second copy of the
    rule is a second answer to "did this host configure". So the rule lives in
    `configure_recovery.host_status` and both callers read it from there.
    """
    status = configure_recovery.host_status(row)
    return {
        "id": f"rhr-{row.id}",
        "type": "run-host-results",
        "attributes": {
            "host": row.host,
            "status": status,
            "ok": row.ok,
            "changed": row.changed,
            "failures": row.failures,
            "unreachable": row.unreachable,
            "skipped": row.skipped,
            "rescued": row.rescued,
            "ignored": row.ignored,
            "saw-unreachable": row.saw_unreachable,
            "reached": True,
            "created-at": _rfc3339(row.created_at),
            "updated-at": _rfc3339(row.updated_at),
        },
        "relationships": {
            "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
        },
    }


def _not_reached_json(host: str, run: Run) -> dict:
    """A host the run targeted that ansible never reported on.

    Not a cosmetic row. Measured on ansible-core 2.18.3: with `serial: 1` and
    `any_errors_fatal: true` over four hosts failing in the first batch, the PLAY
    RECAP, the callback stream and therefore this table all hold ONE host while
    three were in scope. Rendering only what ansible reported would show that
    run as a clean one-host success.

    `null` counters rather than zeros, because zero is a measurement and this is
    the absence of one.
    """
    return {
        "id": f"rhr-{run.id}-{host}",
        "type": "run-host-results",
        "attributes": {
            "host": host,
            "status": "not-reached",
            "ok": None,
            "changed": None,
            "failures": None,
            "unreachable": None,
            "skipped": None,
            "rescued": None,
            "ignored": None,
            "saw-unreachable": False,
            "reached": False,
            "created-at": None,
            "updated-at": None,
        },
        "relationships": {
            "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
        },
    }


@extensions_router.get("/runs/{run_id}/host-results")
async def list_run_host_results(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Every host this run reported on, plus the ones it never reached (#1928).

    Requires read on the workspace, like every other run sub-resource: a
    configure's per-host outcome is no more sensitive than its log.

    The host set is the UNION of what ansible reported and what the run's
    resolved-inventory artifact names, because neither alone is the answer --
    see `_not_reached_json`.

    **`meta.outstanding` is what a retry would cover** (#1973): the hosts this
    configure has not configured, which an operator needs to see rather than
    infer by filtering the rows themselves. It is `count` plus the sorted
    `hosts`, and it is empty when the artifact could not be read -- the safe
    direction, because the alternative reads as "every host needs configuring".

    **`meta.detail` tells a reader whether the per-task stream is still there,
    so it does not have to download it to find out.** #1928's acceptance asks
    that "where retention has expired the detail, the UI SAYS SO rather than
    rendering an empty panel", and a client cannot say so from this response
    alone: the summary rows outlive the artifact, so the panel looks complete
    while the detail behind it is gone.

    The alternative was for the client to probe `host-events/stream`, which is
    worse in two ways -- it is a download of unbounded size to answer a
    yes/no question, and it is gated on `state:read`, so a run-tier reader
    would get a 403 and could not tell "reaped" from "not allowed to look".
    One `exists()` here costs a single stat and answers it for everyone.

    `unknown` is deliberate rather than a fallback to `none`: a storage backend
    that cannot answer must not be reported as "there is no detail", which is
    the one reading that would make the UI say the opposite of the truth.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    rows = await host_results_service.list_results(db, run)
    reported = {row.host for row in rows}
    targeted = await configure_recovery.targeted_hosts(run)
    entries = [_host_result_json(row, run) for row in rows]
    entries += [_not_reached_json(host, run) for host in sorted(targeted - reported)]
    entries.sort(key=lambda e: e["attributes"]["host"])

    # From the two things already fetched, through the predicate a retry uses
    # (#1973). Deriving it here from the same inputs rather than re-reading them
    # is what makes the number an operator reads and the `--limit` a retry
    # carries one computation rather than two that agree today.
    outstanding = configure_recovery.outstanding_from(targeted, rows)

    meta = build_meta(len(entries), 1, len(entries) or 1)
    meta["detail"] = {"state": await _detail_state(run, bool(rows))}
    meta["outstanding"] = {"count": len(outstanding), "hosts": outstanding}
    return JSONResponse(content={"data": entries, "meta": meta})


async def _detail_state(run: Run, reported: bool) -> str:
    """`available` | `reaped` | `none` | `unknown` for the per-task stream.

    Derived from the same two facts the artifact route's three-way uses -- the
    object's presence and whether any host was reported -- so the summary read
    and the artifact read cannot disagree about which case this run is in.
    Two producers of that judgement is how they come to.
    """
    if not reported:
        return "none"
    try:
        exists = await get_storage().exists(host_events_key(str(run.workspace_id), str(run.id)))
    except Exception:
        # Never downgrade to "none": a backend that cannot answer must not be
        # rendered as "this run has no detail", which reads as a fact.
        logger.warning("host event detail state unknown", run_id=str(run.id), exc_info=True)
        return "unknown"
    return "available" if exists else "reaped"


@extensions_router.get("/runs/{run_id}/host-events")
async def list_run_host_events(
    request: Request,
    run_id: str = Path(...),
    host: str = Query("", description="Only this host's events."),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """A run's failure and unreachable events, optionally for one host (#1928).

    Only those two kinds are rows; everything ansible reported is in the run's
    event-stream artifact. So an empty list means "nothing failed", not "nothing
    happened", and a reader showing it must say which.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    rows = await host_results_service.list_events(db, run, host=host or None)
    entries = [
        {
            "id": f"rhe-{row.id}",
            "type": "run-host-events",
            "attributes": {
                "host": row.host,
                "kind": row.kind,
                "task-name": row.task_name,
                "task-action": row.task_action,
                "task-uuid": row.task_uuid,
                "play-name": row.play_name,
                "ignored": row.ignored,
                "message": row.msg,
                "payload-ref": row.payload_ref,
                "sequence": row.seq,
                "created-at": _rfc3339(row.created_at),
            },
            "relationships": {
                "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
            },
        }
        for row in rows
    ]
    return JSONResponse(
        content={"data": entries, "meta": build_meta(len(entries), 1, len(entries) or 1)}
    )


async def _host_event_artifact(
    key: str, *, ever_existed: Callable[[], Awaitable[bool]], absent: str
) -> RedirectResponse:
    """302 to a host-event object, distinguishing REAPED from NEVER WRITTEN.

    #1928's acceptance requires that "where retention has expired the detail,
    the UI SAYS SO rather than rendering an empty panel" -- so those two cases
    must not arrive as the same status. They do under the obvious
    implementation, because both present as a missing object.

    `410 Gone` is the reaped case and is semantically exact: it was here and was
    deliberately removed, which is the one thing a 404 cannot tell a reader.
    `plan_json_output` collapses both into 404 and can afford to, because a plan
    JSON's absence needs no explanation; a host-event stream's does, since the
    run's own summary is still sitting beside it saying tasks ran.

    `ever_existed` is DERIVED by each caller rather than flagged on the run. A
    flag is a second thing to keep true, and the belt-and-braces comment on
    `plan_json_output` records exactly what that costs: retention deleting the
    artifact while leaving the flag intact, so the flag says yes and the object
    is gone.

    It is passed as a CALLABLE and awaited only when the object is MISSING. The
    happy path is every ordinary read and has no use for the answer -- the object
    being there settles it -- so probing eagerly would spend a query per read to
    choose between two statuses neither of which is being returned.
    """
    storage = get_storage()
    if await storage.exists(key):
        url = await storage.presigned_get_url(key)
        return RedirectResponse(url=url.url, status_code=302)
    if await ever_existed():
        raise HTTPException(
            status_code=410,
            detail=(
                "The per-task event detail for this run has been removed by artifact "
                "retention. The per-host summary and any failures are kept in the "
                "database and are still available."
            ),
        )
    raise HTTPException(status_code=404, detail=absent)


@extensions_router.get("/runs/{run_id}/host-events/stream")
async def download_run_host_event_stream(
    request: Request,
    run_id: str = Path(...),
    host: str = Query("", description="Only this host's slice of the stream."),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Everything ansible reported, as JSONL (#1928).

    **Gated on `state:read`, NOT `run:read`, and the difference is the
    content.** The two sibling routes serve the recap counters and the failure
    rows, whose `message` is ansible's own failure text truncated at 2000
    characters -- the configure equivalent of a plan log, which is served at
    `run:read` for the same reason. This object is not that: the callback writes
    `result._result` VERBATIM for every event including `ok`, so it carries each
    module's complete return value -- a `command`'s full stdout, a `uri` task's
    response body, whatever a lookup resolved.

    That is state-grade, and GHSA-gwwq-5v7q-h3f4 is the precedent for exactly
    this mistake: serving a full resolved document one tier below raw state
    handed a read-tier user what the `state:read` gate exists to withhold.

    Not served lower by producing a second, redacted copy, for the reason
    recorded there: a parallel artifact is another thing to keep correct for
    ever.

    **What IS redacted is every credential Terrapod itself resolved for this
    run** (#1934) -- vault passwords, machine credentials, the cloud identity
    token -- stripped by the orchestrator from the one object before it is
    uploaded, in the forms a JSON document actually carries them in. That is not
    the tiering decision above and does not soften it: a module's return value is
    state-grade whether or not a credential of ours is in it, so the gate is
    unchanged. Ansible censors a `no_log` task's result at source, which is the
    operator's own control over the rest and the one a playbook author expects to
    work; a secret the playbook derived itself is theirs, and the stream says so.

    **`?host=` serves that host's own object rather than filtering this one**,
    which is the point of the partition #1928 asks for: a drill-down is one
    object fetch instead of a scan of a stream that is tens of MB at fleet
    scale. The partition is a byte-exact subsequence, so a reader parses either
    the same way.

    One route rather than a second, because the three-way below is the whole
    subtlety and is identical for both: duplicating it is how the two come to
    disagree about what a 410 means.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.STATE_READ, user, db, request=request)

    # A recap row per host is written when the stream is ingested, so rows
    # present means a stream was stored -- which is what separates "reaped" from
    # "this run reported no hosts". With `?host=`, the question narrows to that
    # one host: a row for it means it HAD a partition, so a missing object is a
    # retention event, while no row means the run never reported on it and
    # nothing was lost.
    async def _reported() -> bool:
        rows = await host_results_service.list_results(db, run)
        if not host:
            return bool(rows)
        return any(row.host == host for row in rows)

    if host:
        return await _host_event_artifact(
            host_events_host_key(str(run.workspace_id), str(run.id), host),
            ever_existed=_reported,
            absent=f"This run reported nothing for host {host!r}.",
        )
    return await _host_event_artifact(
        host_events_key(str(run.workspace_id), str(run.id)),
        ever_existed=_reported,
        absent="This run reported no hosts.",
    )


@extensions_router.get("/runs/{run_id}/host-events/payloads")
async def download_run_host_event_payloads(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """The spill sidecar an oversized payload is referenced into (#1928).

    Same `state:read` gate and for the same reason -- more so, since a payload
    reaches this file precisely by being too large to inline, so it is the
    biggest module output the run produced.

    `ever_existed` derives from a row carrying a `payload_ref`: the sidecar is
    written only when something spilled, so a run where nothing did has no
    object and that is not a retention event. Reading it off the rows rather
    than off the stream's presence matters because the two are reaped together
    but written independently.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.STATE_READ, user, db, request=request)

    async def _spilled() -> bool:
        rows = await host_results_service.list_events(db, run)
        return any(row.payload_ref is not None for row in rows)

    return await _host_event_artifact(
        host_events_large_key(str(run.workspace_id), str(run.id)),
        ever_existed=_spilled,
        absent="No payload from this run was large enough to be stored separately.",
    )


# ── Plan & Apply Details ─────────────────────────────────────────────────


def _plan_json(run: Run, request: Request | None = None) -> dict:
    """Build plan JSON:API response for a run.

    The URLs are absolute, so they are built from the host the caller used
    rather than from `auth.callback_base_url` -- an SSO setting whose localhost
    default made `log-read-url` unreachable on an install without SSO (#1703).

    `log-read-url` carries a signed capability in place of the run id, because
    the client that follows it sends no credential -- see
    `api/capability_access.py`.
    """
    from terrapod.api.routers.tfe_v2 import _request_base_url

    base = _request_base_url(request)
    log_cap = capability_urls.mint(capability_urls.KIND_PLAN_LOG, str(run.id))
    attrs: dict = {
        "status": _plan_status(run),
        "log-read-url": f"{base}{TFE_PREFIX}/plans/{log_cap}/log",
        # The run carries the real answer. Deriving it from the status made a
        # no-change run report `true`, because such a run short-circuits
        # `planned -> applied` and every one of those statuses is in the list.
        # `Run.has-changes` was always correct -- only the Plan resource lied,
        # and `backend_show.go` reads this one to tag a shown plan `NoChanges`.
        # The status fallback stays for a row written before the column existed.
        "has-changes": (
            run.has_changes
            if run.has_changes is not None
            else run.status in ("planned", "confirmed", "applying", "applied")
        ),
    }
    if run.has_json_output:
        attrs["json-output"] = f"{base}{TFE_PREFIX}/plans/{run.id}/json-output"
    # TFE-named counts on the Plan resource (additions / changes /
    # destructions / imports). Replacements have no TFE-equivalent so
    # the UI gets that from the Run resource instead. Surfaced only
    # when the runner has uploaded and we parsed successfully.
    if run.resource_additions is not None:
        attrs["resource-additions"] = run.resource_additions
        attrs["resource-changes"] = run.resource_changes
        attrs["resource-destructions"] = run.resource_destructions
        attrs["resource-imports"] = run.resource_imports
    # AI plan summary URL — surfaced as a Terrapod-native link on every
    # plan response so the UI knows where to fetch the structured
    # summary. 404s gracefully when no summary exists yet. Omitted
    # entirely when the feature is globally disabled so the UI
    # doesn't make a doomed fetch for every page load (#463 phase 7).
    if settings.ai_summary.enabled:
        attrs["ai-summary-url"] = f"{base}/api/v1/runs/{run.id}/plan-summary"
    return {
        "data": {
            "id": f"plan-{run.id}",
            "type": "plans",
            "attributes": attrs,
            "links": {
                "self": f"{TFE_PREFIX}/plans/plan-{run.id}",
            },
        }
    }


@router.get("/plans/{plan_id}")
async def show_plan_by_id(
    request: Request,
    plan_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show plan details by plan ID (go-tfe compatibility).

    go-tfe fetches plans via GET /api/v2/plans/{plan_id} during cloud runs.
    Plan IDs use the same UUID as the run with a 'plan-' prefix.
    """
    run = await _get_run(plan_id.replace("plan-", "run-"), db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    return JSONResponse(content=_plan_json(run, request))


@extensions_router.get("/runs/{run_id}/plan-summary")
async def show_plan_summary(
    request: Request,
    run_id: str = Path(...),
    locale: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """AI-generated plan summary or failure analysis (#401).

    Terrapod-native — not part of the TFE CLI surface. Lives under
    ``/api/terrapod/v1/`` alongside the other run extensions.

    Returns 404 when no summary exists yet — the UI uses this as the
    "not summarised" signal (vs a `pending` row which means "in flight").
    The response shape is the same for both ``kind`` values; the UI
    branches on the ``kind`` attribute.

    The stored text is authoritative and in the deployment's
    ``ai_summary.summary_language`` (#767). When the caller passes a
    ``?locale=`` for a different real language, the description and risk
    factors are translated on view (Redis-cached, 7-day sliding TTL) and
    ``translated``/``language`` attributes reflect that. Translation is
    best-effort: on failure or budget exhaustion the canonical text is
    served with ``translated=false``.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    summary = (
        await db.execute(select(PlanSummary).where(PlanSummary.run_id == run.id))
    ).scalar_one_or_none()
    if summary is None:
        raise HTTPException(status_code=404, detail="no summary for this plan")

    canonical_language = settings.ai_summary.summary_language
    description = summary.description
    risk_factors = summary.risk_factors
    translated = False
    if summary.status == "ready" and locale:
        from terrapod.services import summary_translation

        result = await summary_translation.translate_summary(
            summary_id=str(summary.id),
            description=summary.description,
            risk_factors=summary.risk_factors,
            reader_locale=locale,
        )
        if result is not None:
            description = result["description"]
            risk_factors = result["risk_factors"]
            translated = True

    return JSONResponse(
        content={
            "data": {
                "id": f"plan-summary-{summary.id}",
                "type": "plan-summaries",
                "attributes": {
                    "kind": summary.kind,
                    "status": summary.status,
                    "description": description,
                    "risk-level": summary.risk_level,
                    "risk-factors": risk_factors,
                    "language": canonical_language,
                    "translated": translated,
                    "model": summary.model,
                    "input-tokens": summary.input_tokens,
                    "output-tokens": summary.output_tokens,
                    "error-message": summary.error_message,
                    "created-at": _rfc3339(summary.created_at),
                    "updated-at": _rfc3339(summary.updated_at),
                },
                "relationships": {
                    "plan": {"data": {"id": f"plan-{run.id}", "type": "plans"}},
                    "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
                },
            }
        }
    )


@extensions_router.get("/runs/{run_id}/impact-graph")
async def show_impact_graph(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Compact plan dependency graph for the run-page Impact graph (#761).

    Terrapod-native. Derives ``{nodes, edges, meta}`` server-side from the
    run's stored plan JSON (see ``plan_graph_service``) and returns it inline —
    small payload, browser-reachable through the BFF in every storage backend
    (unlike ``/plans/{id}/json-output``, which 302s to a presigned URL that the
    browser can't reach with the filesystem backend). 404 when the run produced
    no JSON plan output.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    graph = await plan_graph_service.get_impact_graph(run)
    if graph is None:
        raise HTTPException(status_code=404, detail="no plan graph for this run")

    return JSONResponse(
        content={
            "data": {
                "id": f"impact-graph-{run.id}",
                "type": "impact-graphs",
                "attributes": graph,
                "relationships": {
                    "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
                },
            }
        }
    )


@extensions_router.get("/runs/{run_id}/cost-estimate")
async def show_cost_estimate(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Cost estimate for the run-page Cost tab (#871).

    Terrapod-native. Returns the runner-produced ``cost_estimate.json`` (the
    native cost estimate of the plan's monthly cost delta)
    inline — small payload, browser-reachable through the BFF in every storage
    backend (unlike a presigned 302). 404 when the run produced no estimate
    (errored before plan, cost estimation disabled, or the artifact aged out).
    Every figure here is **data** (engine-derived); no AI is involved.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    if not run.has_cost_estimate:
        raise HTTPException(status_code=404, detail="no cost estimate for this run")

    storage = get_storage()
    key = cost_estimate_key(str(run.workspace_id), str(run.id))
    try:
        raw = await storage.get(key)
    except ObjectNotFoundError:
        raise HTTPException(status_code=404, detail="no cost estimate for this run") from None
    # Small artifact (bounded by resource count) — inline parse is fine here.
    estimate = json.loads(raw)

    # Advertise the AI cost-narrative URL only when the feature is globally
    # enabled (#871) — this omission is the UI's "is the cost AI on?" signal,
    # mirroring how `ai-summary-url` gates the plan summary. AI is polish only;
    # the figures above stay authoritative regardless.
    if settings.ai_summary.enabled:
        estimate = {**estimate, "ai-summary-url": f"/api/v1/runs/{run.id}/cost-summary"}

    return JSONResponse(
        content={
            "data": {
                "id": f"cost-estimate-{run.id}",
                "type": "cost-estimates",
                "attributes": estimate,
                "relationships": {
                    "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
                },
            }
        }
    )


def _cost_summary_json(
    run_id,
    summary: CostSummary,
    *,
    estimated_resources: list | None = None,
    narrative: str | None = None,
    advisories: list | None = None,
    translated: bool = False,
    language: str = "",
) -> dict:
    """JSON:API body for a cost-summary row.

    The natural-language fields default to the stored (canonical-language)
    values; pass translated overrides (with ``translated=True`` + the canonical
    ``language``) to serve a reader-locale view (#871).
    """
    return {
        "data": {
            "id": f"cost-summary-{summary.id}",
            "type": "cost-summaries",
            "attributes": {
                "status": summary.status,
                # PRIMARY (#871): the model's estimates for what the engine couldn't
                # price. Each carries source="ai-estimate" (stamped server-side);
                # the UI renders these as a separate overlay, never summed into
                # the authoritative deterministic total.
                "estimated-resources": estimated_resources
                if estimated_resources is not None
                else summary.estimated_resources,
                "narrative": narrative if narrative is not None else summary.narrative,
                # Advisories also carry source="ai-estimate".
                "advisories": advisories if advisories is not None else summary.advisories,
                "model": summary.model,
                "input-tokens": summary.input_tokens,
                "output-tokens": summary.output_tokens,
                "error-message": summary.error_message,
                # Canonical language the summary is stored in; `translated` is
                # true when the served prose was translated on view (#871/#767).
                "language": language,
                "translated": translated,
                "created-at": _rfc3339(summary.created_at),
                "updated-at": _rfc3339(summary.updated_at),
            },
            "relationships": {
                "run": {"data": {"id": f"run-{run_id}", "type": "runs"}},
            },
        }
    }


@extensions_router.get("/runs/{run_id}/cost-summary")
async def show_cost_summary(
    request: Request,
    run_id: str = Path(...),
    locale: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """AI cost estimate + savings advisories for a run (#871).

    Terrapod-native; the optional AI *enhancement* over the data-only cost
    estimate, riding the plan-analysis AI switch. Its estimates price what the engine
    couldn't; the authoritative deterministic figures live on the data-only
    `/runs/{id}/cost-estimate` endpoint and are never restated here. Every AI
    dollar amount is tagged `source: "ai-estimate"`.

    404 when no cost estimate exists yet — the UI uses this as the "not
    generated" signal (vs a `pending` row, which means "in flight"). The prose
    is stored in the deployment's `ai_summary.summary_language`; when the caller
    passes a `?locale=` for a different real language, the narrative + each
    estimate's `basis` + each advisory's `title`/`detail` are translated on view
    (Redis-cached, 7-day sliding TTL, best-effort) and `translated`/`language`
    reflect that. On failure or budget exhaustion the canonical text is served
    with `translated=false`.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    summary = (
        await db.execute(select(CostSummary).where(CostSummary.run_id == run.id))
    ).scalar_one_or_none()
    if summary is None:
        raise HTTPException(status_code=404, detail="no cost estimate for this run")

    canonical_language = settings.ai_summary.summary_language
    if summary.status == "ready" and locale:
        from terrapod.services import summary_translation

        result = await summary_translation.translate_cost_summary(
            summary_id=str(summary.id),
            narrative=summary.narrative,
            estimated_resources=summary.estimated_resources,
            advisories=summary.advisories,
            reader_locale=locale,
        )
        if result is not None:
            return JSONResponse(
                content=_cost_summary_json(
                    run.id,
                    summary,
                    estimated_resources=result["estimated_resources"],
                    narrative=result["narrative"],
                    advisories=result["advisories"],
                    translated=True,
                    language=canonical_language,
                )
            )

    return JSONResponse(content=_cost_summary_json(run.id, summary, language=canonical_language))


@extensions_router.post("/runs/{run_id}/cost-summary/regenerate")
async def regenerate_cost_summary(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Re-fire the AI cost narrative for a run (#871).

    Anyone with workspace `read` can regenerate; it mutates no infrastructure
    and is centrally cost-gated by `ai_summary.daily_token_budget`. Upserts the
    row to `pending`, enqueues the `ai_cost_summary` trigger BYPASSING the
    per-run dedup (an explicit operator click always goes through), returns 202.

    409 when the run has no cost estimate to narrate. 503 when AI is globally
    disabled.
    """
    from terrapod.services.scheduler import enqueue_trigger

    if not settings.ai_summary.enabled:
        raise HTTPException(status_code=503, detail="AI summary is disabled globally")

    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    if not run.has_cost_estimate:
        raise HTTPException(status_code=409, detail="run has no cost estimate to narrate")

    pending_values = {
        "run_id": run.id,
        "status": "pending",
        "model": settings.ai_summary.model,
        "estimated_resources": [],
        "narrative": "",
        "advisories": [],
        "input_tokens": 0,
        "output_tokens": 0,
        "error_message": "",
    }
    stmt = pg_insert(CostSummary).values(**pending_values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["run_id"],
        set_={
            "status": stmt.excluded.status,
            "model": stmt.excluded.model,
            "estimated_resources": stmt.excluded.estimated_resources,
            "narrative": stmt.excluded.narrative,
            "advisories": stmt.excluded.advisories,
            "input_tokens": stmt.excluded.input_tokens,
            "output_tokens": stmt.excluded.output_tokens,
            "error_message": stmt.excluded.error_message,
            "updated_at": now_utc(),
        },
    )
    await db.execute(stmt)
    await db.commit()

    summary = (
        await db.execute(select(CostSummary).where(CostSummary.run_id == run.id))
    ).scalar_one_or_none()

    # No dedup_key → bypass the per-run dedup; an explicit click always fires.
    await enqueue_trigger("ai_cost_summary", {"run_id": str(run.id)})

    return JSONResponse(status_code=202, content=_cost_summary_json(run.id, summary))


# ── Cost-summary chat (#871) ─────────────────────────────────────────────


def _cost_summary_message_attr(msg: CostSummaryMessage) -> dict:
    """JSON:API attributes block for a single cost-chat turn."""
    return {
        "role": msg.role,
        "content": msg.content,
        "model": msg.model,
        "input-tokens": msg.input_tokens,
        "output-tokens": msg.output_tokens,
        "error-message": msg.error_message,
        "created-at": _rfc3339(msg.created_at),
    }


async def _resolve_cost_summary_for_chat(
    run_id: str,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    request: Request,
) -> tuple[Run, CostSummary, Workspace]:
    """Shared header for both cost-chat endpoints — run exists, user has
    workspace `read`, a ready cost summary exists (404/409 otherwise)."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    summary = (
        await db.execute(select(CostSummary).where(CostSummary.run_id == run.id))
    ).scalar_one_or_none()
    if summary is None:
        raise HTTPException(status_code=404, detail="no cost estimate for this run")
    if summary.status != "ready":
        raise HTTPException(
            status_code=409,
            detail=f"cost estimate is '{summary.status}', not 'ready' — cannot start chat",
        )
    workspace = (
        await db.execute(select(Workspace).where(Workspace.id == run.workspace_id))
    ).scalar_one_or_none()
    if workspace is None:
        raise HTTPException(status_code=404, detail="workspace not found")
    return run, summary, workspace


@extensions_router.get("/runs/{run_id}/cost-summary/messages")
async def list_cost_summary_messages(
    request: Request,
    run_id: str = Path(...),
    locale: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Full transcript of the AI cost-estimate chat thread (#871).

    Chronological order; empty list when no follow-ups posted yet. The initial
    estimate/advisories live on the parent ``CostSummary`` row — this returns
    ONLY the conversational follow-ups. With ``?locale=`` set to a different real
    language, each message is translated on view (best-effort; ``translated``
    per row).
    """
    _run, summary, _ws = await _resolve_cost_summary_for_chat(run_id, user, db, request=request)
    rows = (
        (
            await db.execute(
                select(CostSummaryMessage)
                .where(CostSummaryMessage.cost_summary_id == summary.id)
                .order_by(CostSummaryMessage.created_at, CostSummaryMessage.id)
            )
        )
        .scalars()
        .all()
    )

    translations: list[str | None] = [None] * len(rows)
    if locale and rows:
        from terrapod.services import summary_translation

        translations = await asyncio.gather(
            *(
                summary_translation.translate_message(
                    message_id=str(row.id), content=row.content, reader_locale=locale
                )
                for row in rows
            )
        )

    data = []
    for row, translated_content in zip(rows, translations, strict=True):
        attrs = _cost_summary_message_attr(row)
        attrs["translated"] = translated_content is not None
        if translated_content is not None:
            attrs["content"] = translated_content
        data.append(
            {
                "id": f"cost-summary-message-{row.id}",
                "type": "cost-summary-messages",
                "attributes": attrs,
            }
        )
    return JSONResponse(
        content={
            "data": data,
            "meta": {"count": len(rows), "language": settings.ai_summary.summary_language},
        }
    )


@extensions_router.post("/runs/{run_id}/cost-summary/messages")
async def post_cost_summary_message(
    request: Request,
    run_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Post an operator follow-up + get the synchronous assistant reply (#871).

    Body: ``{"data": {"attributes": {"content": "...", "locale": "de"}}}``.
    ``locale`` (optional) is the reader's UI language: the incoming prompt is
    normalised into the system language so the stored thread stays monolingual,
    and the reply is translated back to the reader's locale for the response.
    Read-on-workspace auth (anyone who can see the run can chat). Returns 201.
    """
    from terrapod.services import summary_translation
    from terrapod.services.cost_summariser import post_cost_followup
    from terrapod.services.summariser import (
        FollowupBudgetExhausted,
        FollowupCapReached,
        FollowupDisabled,
        FollowupError,
    )

    content = ""
    locale = None
    try:
        attrs = body.get("data", {}).get("attributes", {}) or {}
        content = str(attrs.get("content", "") or "")
        raw_locale = attrs.get("locale")
        locale = str(raw_locale) if raw_locale else None
    except AttributeError:
        raise HTTPException(status_code=400, detail="malformed body") from None

    run, summary, workspace = await _resolve_cost_summary_for_chat(
        run_id, user, db, request=request
    )

    if locale:
        content = await summary_translation.normalize_to_system_language(content, locale)

    try:
        assistant_row = await post_cost_followup(
            db=db,
            cost_summary=summary,
            run=run,
            workspace=workspace,
            user_message_text=content,
        )
    except FollowupDisabled as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except FollowupCapReached as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except FollowupBudgetExhausted as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except FollowupError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (RuntimeError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"model call failed: {e}") from e

    attrs = _cost_summary_message_attr(assistant_row)
    attrs["translated"] = False
    if locale:
        reply_tr = await summary_translation.translate_message(
            message_id=str(assistant_row.id), content=assistant_row.content, reader_locale=locale
        )
        if reply_tr is not None:
            attrs["content"] = reply_tr
            attrs["translated"] = True

    return JSONResponse(
        status_code=201,
        content={
            "data": {
                "id": f"cost-summary-message-{assistant_row.id}",
                "type": "cost-summary-messages",
                "attributes": attrs,
            }
        },
    )


def _summary_kind_for_run(run: Run) -> str | None:
    """Pick the right summariser kind for a run's current state.

    Returns "plan_summary" for runs that produced a plan (any state past
    `planning` except errored), "failure_analysis" for runs that
    errored during EITHER plan or apply (#419), and None when no
    summary kind applies (still in `pending`/`queued`/`planning`).
    """
    if run.status == "errored" and run.plan_started_at:
        return "failure_analysis"
    if run.status in {"planned", "confirmed", "applying", "applied", "discarded"}:
        return "plan_summary"
    return None


@extensions_router.post("/runs/{run_id}/plan-summary/regenerate")
async def regenerate_plan_summary(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Re-fire the AI summary for an existing run (#401 follow-up).

    Anyone with workspace `read` can regenerate; the call doesn't mutate
    infrastructure. Cost is centrally gated by `ai_summary.daily_token_budget`.

    The endpoint:
      • picks `kind` from current run state (plan_summary vs failure_analysis)
      • upserts the PlanSummary row to status='pending' synchronously
        so the UI immediately reflects the regenerate
      • enqueues the same `ai_plan_summary` trigger as the auto-fire path,
        BYPASSING the 5-min dedup (the user explicitly asked)
      • returns 202 with the now-pending row

    Returns 409 if the run has no summarisable state (still planning, or
    apply-phase errored). Returns 503 if AI summary is globally disabled.
    """
    from terrapod.config import settings as _settings
    from terrapod.services.scheduler import enqueue_trigger

    if not _settings.ai_summary.enabled:
        raise HTTPException(status_code=503, detail="AI summary is disabled globally")

    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    kind = _summary_kind_for_run(run)
    if kind is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"run is in state '{run.status}' — no summary kind applies "
                "(plan_summary needs a post-plan state; failure_analysis "
                "needs plan-phase errored)"
            ),
        )

    # Upsert to pending so the UI shows feedback immediately. Reuses the
    # same model field so the operator sees which model is being called.
    pending_values = {
        "run_id": run.id,
        "kind": kind,
        "status": "pending",
        "model": _settings.ai_summary.model,
        "description": "",
        "risk_level": "",
        "risk_factors": [],
        "input_tokens": 0,
        "output_tokens": 0,
        "error_message": "",
    }
    stmt = pg_insert(PlanSummary).values(**pending_values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["run_id"],
        set_={
            "kind": stmt.excluded.kind,
            "status": stmt.excluded.status,
            "model": stmt.excluded.model,
            "description": stmt.excluded.description,
            "risk_level": stmt.excluded.risk_level,
            "risk_factors": stmt.excluded.risk_factors,
            "input_tokens": stmt.excluded.input_tokens,
            "output_tokens": stmt.excluded.output_tokens,
            "error_message": stmt.excluded.error_message,
            "updated_at": now_utc(),
        },
    )
    await db.execute(stmt)
    await db.commit()

    # Re-read so we return the fresh row (gives us the id + timestamps).
    summary = (
        await db.execute(select(PlanSummary).where(PlanSummary.run_id == run.id))
    ).scalar_one_or_none()

    # No dedup_key → bypass the 5-min auto-dedup. Operator clicks should
    # always go through, even when an automatic enqueue happened seconds
    # ago. Budget gating still applies on the handler side.
    await enqueue_trigger(
        "ai_plan_summary",
        {"run_id": str(run.id), "kind": kind},
    )

    # SSE so the run-detail page reverts to the pending placeholder
    # immediately on regenerate, without waiting for the handler to
    # fire its own pending event (#463 phase 4).
    try:
        from terrapod.services.summariser import _emit_summary_event

        await _emit_summary_event("plan_summary_pending", run.workspace_id, run.id)
    except Exception as e:  # SSE is best-effort
        logger.debug("Failed to publish pending event on regenerate", error=str(e))

    return JSONResponse(
        status_code=202,
        content={
            "data": {
                "id": f"plan-summary-{summary.id}",
                "type": "plan-summaries",
                "attributes": {
                    "kind": summary.kind,
                    "status": summary.status,
                    "description": summary.description,
                    "risk-level": summary.risk_level,
                    "risk-factors": summary.risk_factors,
                    "model": summary.model,
                    "input-tokens": summary.input_tokens,
                    "output-tokens": summary.output_tokens,
                    "error-message": summary.error_message,
                    "created-at": _rfc3339(summary.created_at),
                    "updated-at": _rfc3339(summary.updated_at),
                },
                "relationships": {
                    "plan": {"data": {"id": f"plan-{run.id}", "type": "plans"}},
                    "run": {"data": {"id": f"run-{run.id}", "type": "runs"}},
                },
            }
        },
    )


# ── Plan summary follow-up chat (#463) ─────────────────────────────────


def _plan_summary_message_attr(msg: PlanSummaryMessage) -> dict:
    """JSON:API attributes block for a single chat turn."""
    return {
        "role": msg.role,
        "content": msg.content,
        "model": msg.model,
        "input-tokens": msg.input_tokens,
        "output-tokens": msg.output_tokens,
        "error-message": msg.error_message,
        "created-at": _rfc3339(msg.created_at),
    }


async def _resolve_plan_summary_for_chat(
    run_id: str,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    request: Request,
) -> tuple[Run, PlanSummary, Workspace]:
    """Shared header for both chat endpoints.

    Verifies the run exists, the user has workspace `read`, an
    initial summary has landed (404 otherwise — can't chat against a
    plan that hasn't been summarised), and returns the joined rows.
    """
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    summary = (
        await db.execute(select(PlanSummary).where(PlanSummary.run_id == run.id))
    ).scalar_one_or_none()
    if summary is None:
        raise HTTPException(status_code=404, detail="no summary for this plan")
    if summary.status != "ready":
        raise HTTPException(
            status_code=409,
            detail=f"initial summary is '{summary.status}', not 'ready' — cannot start chat",
        )
    workspace = (
        await db.execute(select(Workspace).where(Workspace.id == run.workspace_id))
    ).scalar_one_or_none()
    if workspace is None:
        raise HTTPException(status_code=404, detail="workspace not found")
    return run, summary, workspace


@extensions_router.get("/runs/{run_id}/plan-summary/messages")
async def list_plan_summary_messages(
    request: Request,
    run_id: str = Path(...),
    locale: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Full transcript of the AI plan-summary chat thread (#463).

    Returns the messages in chronological order. The initial
    structured summary lives on the parent `PlanSummary` row
    (`description` + `risk_factors`); this endpoint returns ONLY the
    conversational follow-ups. The UI renders message[0] from the
    parent summary and appends these.

    Empty list when no follow-ups have been posted yet.

    The stored thread is authoritative + monolingual in the deployment's
    ``ai_summary.summary_language`` (#767). With ``?locale=`` set to a
    different real language, each message's content is translated on view
    (Redis-cached, best-effort — canonical on failure); the per-message
    ``translated`` flag reflects whether that turn was translated.
    """
    _run, summary, _ws = await _resolve_plan_summary_for_chat(run_id, user, db, request=request)
    rows = (
        (
            await db.execute(
                select(PlanSummaryMessage)
                .where(PlanSummaryMessage.plan_summary_id == summary.id)
                .order_by(PlanSummaryMessage.created_at, PlanSummaryMessage.id)
            )
        )
        .scalars()
        .all()
    )

    # View-time translation of the transcript into the reader's locale.
    translations: list[str | None] = [None] * len(rows)
    if locale and rows:
        from terrapod.services import summary_translation

        translations = await asyncio.gather(
            *(
                summary_translation.translate_message(
                    message_id=str(row.id), content=row.content, reader_locale=locale
                )
                for row in rows
            )
        )

    data = []
    for row, translated_content in zip(rows, translations, strict=True):
        attrs = _plan_summary_message_attr(row)
        attrs["translated"] = translated_content is not None
        if translated_content is not None:
            attrs["content"] = translated_content
        data.append(
            {
                "id": f"plan-summary-message-{row.id}",
                "type": "plan-summary-messages",
                "attributes": attrs,
            }
        )
    return JSONResponse(
        content={
            "data": data,
            "meta": {
                "count": len(rows),
                "language": settings.ai_summary.summary_language,
            },
        }
    )


@extensions_router.post("/runs/{run_id}/plan-summary/messages")
async def post_plan_summary_message(
    request: Request,
    run_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Post a user follow-up + get the synchronous assistant reply (#463).

    Body: ``{"data": {"attributes": {"content": "...", "locale": "de"}}}``
    (JSON:API shape). ``locale`` is optional and carries the reader's UI
    language (in the body, not a query string — it's request payload).

    The service path persists the user row first (so a failed model
    call still records what was asked), then calls the model with
    the cacheable prefix the initial summary used (Anthropic /
    Bedrock-Anthropic / Bedrock-Nova get the prompt-cache hit), then
    persists the assistant turn + telemetry.

    Language handling (#767): the stored thread is authoritative and
    monolingual in ``ai_summary.summary_language``. When ``locale`` is a
    different real language, the incoming prompt is NORMALISED into the
    system language before it joins the thread (keeps the thread + the
    prompt-cache prefix single-language); the model answers in the system
    language, and the reply is translated back to the reader's locale for
    the response only. Returns 201 with the assistant message attributes.
    Authorisation is read-on-workspace — anyone who can see the run can
    chat in its thread (matches PR conversation semantics).
    """
    from terrapod.services import summary_translation
    from terrapod.services.summariser import (
        FollowupBudgetExhausted,
        FollowupCapReached,
        FollowupDisabled,
        FollowupError,
        post_followup,
    )

    content = ""
    locale = None
    try:
        attrs = body.get("data", {}).get("attributes", {}) or {}
        content = str(attrs.get("content", "") or "")
        raw_locale = attrs.get("locale")
        locale = str(raw_locale) if raw_locale else None
    except AttributeError:
        raise HTTPException(status_code=400, detail="malformed body") from None

    run, summary, workspace = await _resolve_plan_summary_for_chat(
        run_id, user, db, request=request
    )

    # Normalise the prompt into the system language so the stored thread
    # stays monolingual/authoritative (no-op when reader == system language).
    if locale:
        content = await summary_translation.normalize_to_system_language(content, locale)

    try:
        assistant_row = await post_followup(
            db=db,
            plan_summary=summary,
            run=run,
            workspace=workspace,
            user_message_text=content,
        )
    except FollowupDisabled as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except FollowupCapReached as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except FollowupBudgetExhausted as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except FollowupError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (RuntimeError, ValueError) as e:
        # Model HTTP / parse failure. The service has persisted both
        # the user turn AND an errored assistant turn, so the
        # transcript reflects the failure.
        raise HTTPException(status_code=502, detail=f"model call failed: {e}") from e

    # The stored reply is in the system language; translate it back to the
    # reader's locale for immediate display (the transcript GET does the same).
    attrs = _plan_summary_message_attr(assistant_row)
    attrs["translated"] = False
    if locale:
        reply_tr = await summary_translation.translate_message(
            message_id=str(assistant_row.id), content=assistant_row.content, reader_locale=locale
        )
        if reply_tr is not None:
            attrs["content"] = reply_tr
            attrs["translated"] = True

    return JSONResponse(
        status_code=201,
        content={
            "data": {
                "id": f"plan-summary-message-{assistant_row.id}",
                "type": "plan-summary-messages",
                "attributes": attrs,
            }
        },
    )


@extensions_router.get("/runs/{run_id}/compliance-report")
async def show_run_compliance_report(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show audit-ready compliance report for a single run."""
    from terrapod.services import compliance_report_service

    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    report = await compliance_report_service.generate_run_compliance_report(db, run)
    return JSONResponse(
        content={
            "data": {
                "id": f"cmpl-{run.id}",
                "type": "compliance-reports",
                "attributes": report,
                "relationships": {"run": {"data": {"id": f"run-{run.id}", "type": "runs"}}},
            }
        }
    )


@extensions_router.get("/workspaces/{workspace_id}/compliance-report")
async def show_workspace_compliance_report(
    request: Request,
    workspace_id: str = Path(...),
    limit: int = Query(50, ge=1, le=500),
    format: Literal["json", "csv"] = Query("json"),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Show aggregate compliance report or CSV export across recent runs for a workspace."""
    from terrapod.services import compliance_report_service

    ws = await _get_workspace(workspace_id, db, request=request)
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.RUN_READ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requires 'run:read' capability on workspace",
        )

    report = await compliance_report_service.generate_workspace_compliance_report(
        db, ws.id, limit=limit
    )

    if format == "csv":
        csv_content = compliance_report_service.format_workspace_compliance_csv(report)
        return Response(
            content=csv_content,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=compliance-{ws.id}.csv"},
        )

    return JSONResponse(
        content={
            "data": {
                "id": f"ws-cmpl-{ws.id}",
                "type": "workspace-compliance-reports",
                "attributes": report,
                "relationships": {
                    "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                },
            }
        }
    )


@extensions_router.get("/runs/{run_id}/plan")
async def show_plan(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show plan details including log URL."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    return JSONResponse(content=_plan_json(run, request))


def _apply_json(run: Run, request: Request | None = None) -> dict:
    """Build apply JSON:API response for a run (URL base: see `_plan_json`)."""
    from terrapod.api.routers.tfe_v2 import _request_base_url

    base = _request_base_url(request)
    log_cap = capability_urls.mint(capability_urls.KIND_APPLY_LOG, str(run.id))
    return {
        "data": {
            "id": f"apply-{run.id}",
            "type": "applies",
            "attributes": {
                "status": _apply_status(run),
                "log-read-url": f"{base}{TFE_PREFIX}/applies/{log_cap}/log",
            },
            "links": {
                "self": f"{TFE_PREFIX}/applies/apply-{run.id}",
            },
        }
    }


@router.get("/applies/{apply_id}")
async def show_apply_by_id(
    request: Request,
    apply_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show apply details by apply ID (go-tfe compatibility).

    go-tfe fetches applies via GET /api/v2/applies/{apply_id} during cloud runs.
    Apply IDs use the same UUID as the run with an 'apply-' prefix.
    """
    run = await _get_run(apply_id.replace("apply-", "run-"), db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    return JSONResponse(content=_apply_json(run, request))


@extensions_router.get("/runs/{run_id}/apply")
async def show_apply(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show apply details including log URL."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    return JSONResponse(content=_apply_json(run, request))


# ── Configure Details (#2144) ────────────────────────────────────────────


def _configure_status(run: Run) -> str:
    """The configure phase's own status, in the vocabulary the siblings use.

    A third phase resource rather than folding into the apply, because the two
    are genuinely separate objects: a composite runs a SEPARATE configure Job
    whose output lands in `configure_log_key`, which the reconciler relies on --
    sending it to the apply key "would have overwritten the apply's own log".
    """
    s = run.status
    if not run.is_configure:
        # Not a configure at all. Honest rather than 404: a client gates the
        # surface on the run's own `is-configure`, so this says "there is no
        # such phase here" without making absence the signal.
        return "unreachable"
    if s in ("pending", "queued", "planning", "planned", "confirmed", "applying"):
        return "pending"
    if s in ("configuring", "canceling"):
        return "running"
    if s == "applied":
        return "finished"
    return s


def _configure_json(run: Run, request: Request | None = None) -> dict:
    """Build the configure JSON:API response (URL base: see `_plan_json`).

    **Native, so `/api/v1` and never `/api/tfe/v2`.** No CLI consumes a
    configure -- `go-tfe` has no concept of one -- and putting it on the
    compatibility surface would be the #1905 mistake in reverse.
    """
    from terrapod.api.routers.tfe_v2 import _request_base_url

    base = _request_base_url(request)
    log_cap = capability_urls.mint(capability_urls.KIND_CONFIGURE_LOG, str(run.id))
    return {
        "data": {
            "id": f"configure-{run.id}",
            "type": "configures",
            "attributes": {
                "status": _configure_status(run),
                "log-read-url": f"{base}/api/v1/configures/{log_cap}/log",
            },
            "links": {
                "self": f"/api/v1/configures/configure-{run.id}",
            },
        }
    }


@extensions_router.get("/runs/{run_id}/configure")
async def show_configure(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show configure details including the log URL (#2144)."""
    run = await _get_run(run_id, db)
    await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)
    return JSONResponse(content=_configure_json(run, request))


@extensions_router.get("/configures/{configure_id}/log")
async def configure_log(
    request: Request,
    configure_id: str = Path(...),
    offset: int = Query(0),
    limit: int = Query(0),
    format: Literal["raw", "plain"] = Query("raw"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Stream the configure log (#2144).

    `run:read`, like the plan and apply logs and for the same reason: a
    configure's output is no more sensitive than theirs. The per-task EVENT
    stream is the one gated on `state:read`, because it carries every module's
    complete return value.

    The phase is complete exactly when the RUN is terminal -- a configure is the
    last thing a run does, whether it followed an apply or stood alone -- so
    there is no narrower set to pass than `TERMINAL_STATES`.
    """
    segment, user = await resolve_capability_or_authenticate(
        configure_id,
        expect_kind=capability_urls.KIND_CONFIGURE_LOG,
        request=request,
        not_found="Configure not found",
    )
    run_uuid = parse_id(segment, "configure-", "run-", detail="Configure not found")
    run = await run_service.get_run(db, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Configure not found")
    if user is not None:
        await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    return await _serve_log(
        run=run,
        log_key=configure_log_key(str(run.workspace_id), str(run.id)),
        phase_complete_states=frozenset(run_service.TERMINAL_STATES),
        offset=offset,
        limit=limit,
        strip_ansi=format == "plain",
        untag=format == "plain",
        phase="configure",
    )


# ── SSE (Server-Sent Events) ─────────────────────────────────────────────


@extensions_router.get("/workspaces/{workspace_id}/runs/events")
async def run_events_stream(
    request: Request,
    workspace_id: str = Path(...),
) -> EventSourceResponse:
    """Stream run status change events via SSE for real-time UI updates.

    Uses short-lived DB session for auth/RBAC check, then releases it
    before entering the long-lived SSE streaming loop. This prevents
    holding a DB pool connection for the entire SSE connection lifetime.
    """
    from terrapod.api.dependencies import authenticate_request
    from terrapod.db.session import get_db_session
    from terrapod.redis.client import RUN_EVENTS_PREFIX, subscribe_channel

    user = await authenticate_request(request)

    async with get_db_session() as db:
        ws = await _get_workspace(workspace_id, db, request=request)
        caps = await resolve_workspace_capabilities_for(db, user, ws)
        if not has_capability(caps, cap.RUN_READ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requires read permission on workspace",
            )
        ws_id = str(ws.id)

    channel = f"{RUN_EVENTS_PREFIX}{ws_id}"
    pubsub = await subscribe_channel(channel)

    async def event_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message and message["type"] == "message":
                    data = message["data"]
                    if isinstance(data, bytes):
                        data = data.decode()
                    payload = json.loads(data)
                    yield {
                        "event": payload.get("event", "run_status_change"),
                        "data": json.dumps(payload),
                    }
                else:
                    # Send keepalive comment every cycle when no messages
                    yield {"comment": "keepalive"}
                    await asyncio.sleep(1)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return EventSourceResponse(event_generator())


# ── Listener Run Queue ───────────────────────────────────────────────────


@extensions_router.get("/listeners/{listener_id}/runs/next")
async def next_run(
    listener_id: str = Path(...),
    identity: ListenerIdentity = Depends(get_listener_identity),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Poll for the next queued run assigned to this listener.

    Auth: must present a valid client cert whose listener-id matches the
    path. Without this, anyone with a listener-id could claim runs out from
    under the real listener and gather their resolved variables (which
    include sensitive workspace vars).

    Returns 204 No Content if no run is available.
    """
    l_uuid = parse_id(listener_id, "listener-", detail="Listener not found")
    if identity.listener_id != l_uuid:
        raise HTTPException(
            status_code=403,
            detail="Certificate does not match the listener id in the path",
        )
    listener = await agent_pool_service.get_listener(l_uuid)
    if listener is None:
        raise HTTPException(status_code=404, detail="Listener not found")

    claim = await run_service.claim_next_run(
        db,
        listener_id=l_uuid,
        pool_id=uuid.UUID(listener["pool_id"]),
        listener_name=listener.get("name", ""),
    )
    if claim is None:
        return Response(status_code=204)

    run, phase = claim

    # Fetch workspace once for variables + var_files
    ws = await db.get(Workspace, run.workspace_id)

    # Resolve workspace variables for injection into the runner Job
    from terrapod.services.variable_service import resolve_variables

    # `claim_next_run` returned the phase, so the narrowing costs nothing: an
    # apply-only variable (#2189) reaches an apply and never a plan, which
    # executes the configuration's code and so runs a pull request's code.
    resolved = await resolve_variables(
        db, run.workspace_id, phase=phase, run_variables=_run_variables(run)
    )

    # Vault value source (#1439): a variable whose `value_source` is "vault"
    # holds a reference, not a literal. Resolve it here — before delivery — so
    # the runner receives an ordinary variable and never learns where it came
    # from, exactly as git-auth does above.
    #
    # Unlike git-auth, a failure here is FATAL rather than dropped. A silently
    # absent credential leaves terraform to fail somewhere confusing, or to fall
    # back to another identity and act with credentials nobody chose. The run is
    # errored with the cause so the operator sees what to fix, instead of the
    # listener getting a 500 and the run hanging claimed.
    #
    # A file-mode reference (#1619) resolves to the file's PATH as the variable's
    # value; the content travels only in `vault-files`, into the per-run Secret.
    # An older listener that ignores `vault-files` therefore delivers the path to
    # a file that does not exist — the run fails, and the secret goes nowhere.
    from terrapod.services import audit_service
    from terrapod.services.vault_source_service import (
        VaultSourceError,
        VaultTransient,
        resolve_vault_delivery,
        vault_read_audit_entries,
    )

    # Audit (#1651): one row per Vault read this claim makes — ok, denied,
    # missing or transient — naming the variables, never a value. The rows are
    # staged in this claim's transaction and commit with it, whichever way the
    # claim ends, so a claim is still one commit however many reads it makes.
    vault_reads: list = []
    # Lease revocation (#1649): leases of instances with `revoke_leases` on.
    # Recorded below only if the claim succeeds — a failed claim's leases were
    # never delivered and expire at their Vault TTL, as they always have.
    vault_leases: list = []

    def _stage_vault_audit() -> None:
        audit_service.add_audit_events(
            db, vault_read_audit_entries(run_id=run.id, phase=phase, reads=vault_reads)
        )

    try:
        vault = await resolve_vault_delivery(
            resolved, settings, reads=vault_reads, leases=vault_leases
        )
    except VaultTransient:
        # Vault is down, not misconfigured. Put the run back so the next claim
        # picks it up, rather than erroring every queued run in the estate over
        # a restart and leaving an operator to re-queue each by hand (#1646).
        #
        # Undo the claim THIS phase made, derived from the run's own sequence
        # (#2939). The two-way form this replaces -- `"queued" if phase ==
        # "plan" else "confirmed"` -- was already wrong for a configure, which
        # has no `configuring -> confirmed` edge, so the recovery path itself
        # raised. Deriving it also means a new phase cannot silently inherit the
        # apply's answer.
        unclaimed = run_service.claim_predecessor_for(run, phase)
        await run_service.transition_run(db, run, unclaimed)
        _stage_vault_audit()
        await db.commit()
        return Response(status_code=204)
    except VaultSourceError as e:
        await run_service.transition_run(db, run, "errored", error_message=str(e))
        _stage_vault_audit()
        await db.commit()
        return Response(status_code=204)
    except Exception as e:  # noqa: BLE001 - backstop, see below
        # The resolver converts everything it can, but the run is already
        # claimed by the time we get here: an escape means a 500 to the listener
        # and a run wedged in `planning`. Failing the run is always better than
        # stranding it, so this catches what the resolver did not.
        logger.exception("unexpected failure resolving vault variables")
        await run_service.transition_run(
            db, run, "errored", error_message=f"OpenBao/Vault variable resolution failed: {e}"
        )
        _stage_vault_audit()
        await db.commit()
        return Response(status_code=204)
    # Committed below with the rest of the claim.
    _stage_vault_audit()

    # Record the leases so they can be revoked once this phase's Job has ended
    # (#1649). Best-effort: record_leases never raises, and a lost record only
    # means the leases expire at their Vault TTL — so the claim proceeds
    # whatever happens here. Empty (and so skipped) with the option off.
    if vault_leases:
        from terrapod.services import vault_lease_service

        await vault_lease_service.record_leases(run.id, phase, vault_leases)

    if vault.values:
        for v in resolved:
            if v.key in vault.values:
                v.value = vault.values[v.key]

    # `sensitive` rides along so the listener can tell the runner WHICH of these
    # to register with the log redactor (#2722). The runner is sent the names and
    # reads the values from its own environment, so nothing here puts a value
    # anywhere it was not already.
    env_vars = [
        {"key": v.key, "value": v.value, "sensitive": bool(v.sensitive)}
        for v in resolved
        if v.category == "env"
    ]
    # `hcl` is forwarded so the runner renders the value correctly into the
    # generated terrapod.auto.tfvars (raw HCL expression vs quoted string). All
    # terraform vars — sensitive and not — are delivered uniformly via the
    # per-run vars Secret (mounted as the tfvars file), never as plaintext env;
    # there is no sensitivity split. See runner/phases/tfvars.py + the listener
    # vars Secret.
    # The engine's own parameter channel (#1898). One list for every engine,
    # because they are one role with three deliveries -- a tfvars file, `pulumi
    # config set`, `-e @file.json` -- and the runner dispatches on the
    # workspace's engine.
    #
    # `sensitive` rides along because Pulumi needs it (`--secret` makes the
    # engine itself render the value as `[secret]` in previews and state) while
    # Terraform does not: there the file is the mechanism and every value is
    # delivered the same way. A delivery uses what it can honour and ignores the
    # rest, which is why one list serves all three.
    #
    # The wire name stays `terraform-vars` and both flag spellings stay on each
    # entry: a runner up to N-2 minors behind reads them, and identifiers keep
    # their names the way `terraform.tfvars` does under OpenTofu.
    native_vars = [
        {
            "key": v.key,
            "value": v.value,
            "structured": v.structured,
            "hcl": v.structured,
            "sensitive": bool(v.sensitive),
        }
        for v in resolved
        # Folded rather than compared, so a row in either spelling is delivered.
        # During a rolling upgrade an older API replica can still WRITE
        # `terraform` while this one reads it, and a bare equality check would
        # drop that variable from the run in silence -- the exact failure mode
        # #1898 exists to remove, reintroduced by the fix for it.
        if variable_service.canonical_category(v.category) == variable_service.NATIVE_CATEGORY
    ]

    # Private-git-module auth (#1028): git_http_auth / git_ssh_auth vars are
    # resolved into concrete credentials here (a `vcs_connection` source mints a
    # short-lived git-HTTPS token from the referenced VCS connection), then
    # delivered — like the vars/hooks — via the per-run Secret and materialized by
    # the runner's git_auth phase before `init` fetches modules. Never plaintext
    # in the Job spec; never in logs (the phase is log-safe by construction).
    #
    # A credential that fails to resolve is dropped inside the resolver, as it
    # always has been. A REFUSAL is different and is fatal here, for the same
    # reason the Vault block above is: the operator made a deliberate policy
    # choice, and a silently absent credential would spend it on an `init`
    # failure that names neither the credential nor the cause.
    from terrapod.services.git_auth_service import GitAuthRefused, resolve_git_auth

    try:
        git_auth = await resolve_git_auth(db, resolved, workspace=ws)
    except GitAuthRefused as e:
        await run_service.transition_run(db, run, "errored", error_message=str(e))
        await db.commit()
        return Response(status_code=204)

    # Resolve execution hooks associated with this workspace (#619). Delivered
    # alongside the vars via the per-run Secret; the runner runs each hook_point
    # at its boundary. Enforced-empty for local execution never reaches here
    # (next_run is the agent-mode listener endpoint).
    #
    # Kill-switch (#678): enforce `runners.hooksEnabled` HERE, server-side and
    # authoritatively — when disabled the API serves NO hooks, so a custom
    # listener that ignores the flag still never receives any hook script. The
    # bundled listener also drops hooks when building the Job (defense in depth).
    from terrapod.config import load_runner_config
    from terrapod.services.execution_hook_service import resolve_hooks_for_workspace

    if load_runner_config().hooks_enabled:
        execution_hooks = await resolve_hooks_for_workspace(db, run.workspace_id)
    else:
        execution_hooks = []

    await db.commit()

    # The runner protocol is native by definition -- a listener is not a
    # `go-tfe` client and needs the real phase, not the folded one (#1988).
    run_data = _run_json(run, engine=ws.engine, tfe=False)
    # Which engine this run belongs to (#1407 phase 1). Sent on the runner wire
    # only, not on the public run serializer: nothing outside the listener has a
    # use for it yet, and adding it here keeps the attribute contract still.
    # A listener too old to read it is unaffected — it ignores unknown keys, and
    # its absence resolves to terraform on the far side.
    run_data["data"]["attributes"]["engine"] = ws.engine
    # The workspace the run belongs to, so the runner can export
    # TERRAPOD_WORKSPACE and the Terrapod provider defaults to its own
    # workspace (#2036). Prefixed, as the house style has it; the provider is
    # strip-tolerant either way. A listener too old to read it simply does not
    # pass it on, and the provider then needs the id configured as before --
    # which is the pre-#2036 behaviour rather than a failure.
    run_data["data"]["attributes"]["workspace-id"] = f"ws-{ws.id}"
    run_data["data"]["attributes"]["env-vars"] = env_vars
    run_data["data"]["attributes"]["terraform-vars"] = native_vars
    run_data["data"]["attributes"]["execution-hooks"] = execution_hooks
    run_data["data"]["attributes"]["git-auth"] = git_auth
    # Ansible credentials (#1933): the machine credential ansible connects with
    # and the Ansible Vault password(s) it decrypts with, as
    # [{category, key, value}] -- the same envelope shape as git-auth above,
    # because the transport is the same: resolved here, delivered through the
    # per-run Secret, materialised by a runner phase before the tool runs.
    #
    # Its own attribute and its own Secret key rather than sharing git-auth's,
    # for the reason the next line enforces: these are mounted only into a
    # CONFIGURE's Job. Folded into git-auth they would ride into every plan's
    # Job too, and a plan executes a pull request's code -- which is the whole
    # reason apply-only exists. A lagging listener that ignores the attribute
    # delivers no ansible credentials, and the runner then raises rather than
    # running a playbook that cannot authenticate (#1442).
    run_data["data"]["attributes"]["ansible-auth"] = (
        ansible_auth.delivery_entries(resolved) if phase == "configure" else []
    )
    # Vault file delivery (#1619): [{key, name, value}]. The listener writes
    # each value as a key of the per-run vars Secret and the Job mounts it
    # read-only; the variable itself already carries the path (above).
    run_data["data"]["attributes"]["vault-files"] = vault.files
    # Cost estimation (#871): the API instructs the runner (via the listener)
    # whether to estimate cost — the runner never self-configures. Global API
    # setting today (per-workspace override is a future refinement); the runner
    # falls back to enabled if a lagging listener drops the field.
    #
    # Gated on the ENGINE as well as the setting (#1569), and on the strategy
    # rather than on a raw flag: whether a plan can be priced at all is the
    # engine's own property. Terraform and Pulumi both answer yes, so this
    # changes nothing for either; an engine that describes no resources answers
    # no and its runner is not sent to fetch a pricesheet to produce an empty
    # estimate, which reads as "this change costs nothing".
    from terrapod.engines import estimates_cost

    run_data["data"]["attributes"]["cost-estimation"] = settings.cost_estimation.enabled and (
        estimates_cost(ws.engine)
    )
    run_data["data"]["attributes"]["cost-default-region"] = settings.cost_estimation.default_region
    # Debug mode (#1764). The API sends only the workspace's INTENT; the
    # window comes from `runners.yaml` on the listener side, because that is
    # where `RunnerConfig` lives — the API's own settings never see it (the
    # config-channel split). So a workspace admin asks for a debug pod and the
    # operator decides how long one may survive, which matters because the pod
    # holds the run's auth token and its decrypted tfvars for that window.
    run_data["data"]["attributes"]["debug-mode"] = bool(ws and ws.debug_mode)
    run_data["data"]["attributes"]["var-files"] = ws.var_files if ws and ws.var_files else []
    run_data["data"]["attributes"]["working-directory"] = ws.working_directory if ws else ""
    # The collections a configure installs (#1931), flattened to ansible's own
    # `name[:version]` argument form. Always emitted, like `var-files` above, so
    # a workspace that declares none sends `[]` rather than leaving the runner to
    # infer anything from the key's absence.
    from terrapod.services.workspace_settings import ansible_collection_arguments

    run_data["data"]["attributes"]["ansible-collections"] = (
        ansible_collection_arguments(ws.ansible_collections) if ws else []
    )
    # #2033's pair, from the RUN rather than the workspace -- the one place on
    # this wire where that distinction is load-bearing. The run carries what it
    # was dispatched with, so a workspace setting flipped after dispatch cannot
    # change what an in-flight Job is permitted to execute. Always emitted, like
    # `var-files` above, so the runner never has to read anything into an absent
    # key -- though its own floor is `yaml,ini`, so an older runner that ignores
    # these behaves exactly as it does today.
    run_data["data"]["attributes"]["dynamic-inventory-enabled"] = bool(
        run.dynamic_inventory_enabled
    )
    run_data["data"]["attributes"]["inventory-scripts-enabled"] = bool(
        run.inventory_scripts_enabled
    )
    # What a configure needs to run (#1972), from the workspace's own columns
    # (#1929). Emitted ONLY for the configure phase, and `config-directory` is
    # what the runner keys on, so sending it on a plan or an apply would offer a
    # configure to a run that has none -- and the runner's dispatch branches on
    # the phase, so it would be inert noise in a Job spec the golden matrix pins.
    #
    # `None` and `""` differ on `config_directory`: NULL means the workspace has
    # no configure operation at all, `""` means its Ansible root is the
    # repository root. `or ""` would collapse them, so a workspace with no
    # configure would claim the repository root -- hence the explicit test.
    if phase == "configure" and ws is not None and ws.config_directory is not None:
        attributes = run_data["data"]["attributes"]
        attributes["config-directory"] = ws.config_directory
        # The workspace's defaults and, when this run named one, its own
        # choice (#1974). Both are sent and the precedence is expressed in ONE
        # place -- `options_from_attrs`, which reads
        # `playbook or default-playbook` -- rather than being resolved here as
        # well. Sending only the resolved value would lose the distinction the
        # run page needs to show ("the workspace's default" against "this run
        # asked for X"), and resolving it in both places is how two copies of a
        # precedence rule come to disagree.
        # The configure ceiling (#1977). Sent ONLY here, in the configure
        # branch, which is what keeps every plan, apply, preview and up on the
        # Job builder's own 60-minute default -- so this adds a bound for the
        # one phase that needs a different one and changes nothing for the
        # engines that do not.
        #
        # `timeout-minutes` already existed as a wire key read by nobody:
        # `engines/pulumi.py` read it into an options field that was
        # deliberately not forwarded, and the API never sent it. So this makes
        # a declared-but-dead key real rather than inventing plumbing.
        from terrapod.config import load_runner_config as _lrc

        attributes["timeout-minutes"] = _lrc().configure_timeout_minutes
        attributes["default-playbook"] = ws.default_playbook or ""
        attributes["default-limit"] = ws.default_limit or ""
        # The ceiling, sent alongside rather than folded in: the engine
        # intersects them, and sending the product would lose which part a
        # reader of the Job spec is looking at (#2451).
        attributes["hard-limit"] = ws.hard_limit or ""
        if run.playbook:
            attributes["playbook"] = run.playbook
        if run.ansible_limit:
            attributes["ansible-limit"] = run.ansible_limit
    run_data["data"]["attributes"]["phase"] = phase
    # Which stack a Pulumi run operates on (#1523). The engine reads this into
    # `--stack`; without it the CLI has nothing selected and every run fails with
    # "no stack selected", after fetching its binary and its configuration.
    #
    # Derived from the workspace name rather than stored: a Pulumi workspace is
    # named `{project}::{stack}` precisely so the two halves of Pulumi's
    # `{org}/{project}/{stack}` can be recovered without Terrapod growing a
    # `project` concept it deliberately does not have (see
    # `pulumi_service._stack_workspace_name`). Emitted only for Pulumi runs, so
    # the Terraform wire is byte-identical.
    from terrapod.api.routers.pulumi_service import DEFAULT_ORG, PULUMI_ENGINE

    if ws is not None and ws.engine == PULUMI_ENGINE and "::" in ws.name:
        project, _, stack = ws.name.partition("::")
        run_data["data"]["attributes"]["pulumi-stack"] = f"{DEFAULT_ORG}/{project}/{stack}"
    if ws is not None and ws.engine == PULUMI_ENGINE:
        # Whether this run saves its preview's plan and binds the update to it
        # (#1553). Pulumi runs only, like the stack above, so the Terraform wire
        # is unchanged; a listener that predates it reads its absence as unbound.
        run_data["data"]["attributes"]["pulumi-bind-plan"] = bool(ws.pulumi_bind_plan)

    # Onboarding discovery (#824 P2): surface the session's provider + selected
    # types so the Job can run terrapod-query. The run stays plan-phase; the
    # runner branches on the presence of a session id. Resolved via the discovery
    # run id (== this run).
    from terrapod.db.models import ONBOARDING_DISCOVERY_SOURCE, OnboardingSession

    if run.source == ONBOARDING_DISCOVERY_SOURCE:
        sess = (
            await db.execute(
                select(OnboardingSession).where(OnboardingSession.discovery_run_id == run.id)
            )
        ).scalar_one_or_none()
        if sess is not None:
            attrs = run_data["data"]["attributes"]
            attrs["onboard-session-id"] = str(sess.id)
            attrs["onboard-provider"] = sess.provider
            attrs["onboard-provider-version"] = sess.provider_version or ""
            attrs["onboard-types"] = sess.selected_types or []

    return JSONResponse(content=run_data)


@extensions_router.patch("/listeners/{listener_id}/runs/{run_id}")
async def update_run_status(
    listener_id: str = Path(...),
    run_id: str = Path(...),
    body: dict = Body(...),
    identity: ListenerIdentity = Depends(get_listener_identity),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Listener reports run status update."""
    run = await _get_run(run_id, db)

    # Verify this listener owns the run AND its cert matches the path
    l_uuid = parse_id(listener_id, "listener-", detail="Listener not found")
    if identity.listener_id != l_uuid:
        raise HTTPException(
            status_code=403,
            detail="Certificate does not match the listener id in the path",
        )
    if run.listener_id != l_uuid:
        raise HTTPException(status_code=403, detail="Run not assigned to this listener")

    target_status = body.get("status", "")
    error_message = body.get("error_message", "")
    has_changes = body.get("has_changes")

    if not target_status:
        raise HTTPException(status_code=422, detail="status is required")

    # A listener reports outcomes; it does not decide them. Checked on the
    # `(current, target)` pair -- see `_LISTENER_REPORTABLE` for why a
    # target-only rule cannot express this.
    #
    # Gated on the status actually CHANGING, so a retry is untouched: the
    # listener retries with bounded backoff, `_complete_plan` is idempotent and
    # returns early once the run has left `planning`, and a same-status report
    # must keep answering as it does today rather than becoming a 403 the
    # listener reads as a failure of work that succeeded.
    if target_status != run.status and (run.status, target_status) not in _LISTENER_REPORTABLE:
        logger.warning(
            "listener attempted a transition it may not report",
            run_id=str(run.id),
            listener_id=listener_id,
            current=run.status,
            requested=target_status,
        )
        raise HTTPException(
            status_code=403,
            detail=(
                f"A listener may not move a run from {run.status!r} to "
                f"{target_status!r}. A listener reports what its Job did; "
                f"confirming, discarding and cancelling a run are not outcomes it "
                f"can observe."
            ),
        )

    # Listener is reporting a pre-launch failure if it's transitioning a run
    # from planning/applying → errored while job_name is still NULL (no Job
    # was ever created). Surface that in metrics so we can alert on bursts of
    # listener failures (auth / K8s outage / secret-create) without grepping
    # logs across replicas.
    if (
        target_status == "errored"
        and run.job_name is None
        and run.status in ("planning", "applying")
    ):
        from terrapod.api.metrics import LISTENER_LAUNCH_FAILURES

        LISTENER_LAUNCH_FAILURES.inc()

    # Set has_changes before transition (so it's visible in drift handler)
    if has_changes is not None:
        run.has_changes = has_changes

    try:
        if target_status == "planned" and not run.plan_only:
            # Route a plan completion through the shared, guarded path — the
            # SAME one the plan-result endpoint (report_plan_result) and the
            # reconciler use — so it applies the post-plan gates, the no-op
            # short-circuit, AND the #646/#647 auto-apply staleness +
            # manual-lock guards. A bare transition_run(..., "confirmed") here
            # bypassed those guards and could auto-apply a plan against state
            # that moved since it was computed (#665). complete_plan is
            # idempotent (no-ops unless the run is still `planning`).
            run = await run_service.complete_plan(db, run, has_changes=has_changes)
        else:
            run = await run_service.transition_run(
                db, run, target_status, error_message=error_message
            )

        # No workspace unlock here. The lock is the manual/CLI state lock only;
        # runs never acquire it, so neither reaching `planned` nor a terminal
        # state releases it. Doing so cleared an operator's maintenance lock the
        # moment any run finished -- including a scheduled drift check (#1705).

        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    return JSONResponse(
        content=_run_json(
            run,
            engine=await _engine_of(run, db),
            # Runner protocol: a listener is not a `go-tfe` client and needs
            # the real phase, not the folded one (#1988).
            tfe=False,
            blocked_by=await run_service.blocked_by(db, run),
        )
    )


# ── Runner Token ──────────────────────────────────────────────────────


@extensions_router.post("/listeners/{listener_id}/runs/{run_id}/runner-token")
async def create_runner_token(
    listener_id: str = Path(...),
    run_id: str = Path(...),
    body: dict = Body(default={}),
    # `identity: ListenerIdentity`, matching every sibling listener endpoint.
    # It was `listener: object`, and the weak type is why the missing check was
    # invisible: typed as `object` the parameter reads as an opaque handle with
    # nothing to read off it, so nobody noticed `.listener_id` was never
    # compared to the path. Typed properly, this endpoint is now
    # indistinguishable from its siblings -- which matters because the next
    # listener endpoint will be written by copying one of them.
    identity: ListenerIdentity = Depends(get_listener_identity),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Generate a short-lived runner token for a run.

    Called by the listener after claiming a run. The token authenticates
    runner Job API calls (binary cache, provider mirror, artifact upload/download).

    The listener names the Job's `phase` in the body, which is bound into the
    token so a plan-phase Job cannot drive the apply-phase routes
    (GHSA-xmrf-hxq9-m59m) -- but it is CHECKED against `run.status` first,
    because `apply` is what resolves to the extra apply cloud identity and the
    listener is only echoing back a value the API gave it on the claim. An
    `apply` claim on a run that is not applying is downgraded to `plan` and
    logged. The federation-token mint for per-workspace cloud identity (#1901)
    reads the phase from the presented token rather than from its own request
    body, so a plan-phase Job cannot ask for the apply identity either.
    **Optional, and it has to stay optional**: a listener image older than the
    claim sends no phase, and must still get a working token -- so an absent or
    unrecognised phase mints the older unphased form rather than failing or
    guessing one.

    The `ttl` is the listener's too, and for the same reason: it owns the Job's
    `activeDeadlineSeconds`, so it is the only party that knows how long the
    token has to live (#2526). A listener that sends none gets this phase's
    budget derived from `runners.yaml` rather than the bare default, because for
    a configure the bare default is shorter than the Job by construction.
    Whatever arrives is still clamped by `max_token_ttl_seconds`.
    """
    from terrapod.auth.runner_tokens import (
        RUNNER_PHASES,
        _effective_max_ttl,
        generate_runner_token,
    )
    from terrapod.config import load_runner_config, runner_token_ttl_for_job

    run = await _get_run(run_id, db)

    l_uuid = parse_id(listener_id, "listener-", detail="Listener not found")

    # The caller's CERTIFICATE must name the listener in the path. Every sibling
    # listener endpoint carries this -- `/runs/next`, the status PATCH,
    # job-launched, job-status, log-stream and the agent-pool listener routes --
    # and this one resolved the certificate through `get_listener_identity` and
    # then let it go unread, checking only `run.listener_id` against a path
    # segment the caller chooses.
    #
    # So any holder of a valid listener certificate from ANY pool could name
    # another pool's listener and one of its runs and be handed a runner token
    # for it. That already broke the pool tenancy boundary -- a runner token
    # reads and writes the run's artifacts and state -- and since per-workspace
    # cloud identity it is a route to the target workspace's federated identity
    # with the real `workspace`, `workspace_id` and `phase` claims, which no
    # cloud-side trust policy can tell from a legitimate one. Compromise of a
    # low-trust pool therefore reached the apply-phase cloud identity of
    # workspaces on a high-trust pool.
    if identity.listener_id != l_uuid:
        raise HTTPException(
            status_code=403,
            detail="Certificate does not match the listener id in the path",
        )
    if run.listener_id != l_uuid:
        raise HTTPException(status_code=403, detail="Run not assigned to this listener")

    config = load_runner_config()
    # The phase's own budget when the listener named no TTL (#2526).
    #
    # A listener current enough to ask sends the TTL its Job spec needs, which
    # is the authoritative number because it owns `activeDeadlineSeconds`. One
    # that does not is an older image, and for a CONFIGURE the default alone is
    # wrong by construction: `token_ttl_seconds` is 3600 and a configure Job is
    # allowed `configure_timeout_minutes` (180), so the token died an hour in
    # and the uploads at exit all answered 401. The API reads the same
    # `runners.yaml` the listener does and already sends
    # `configure_timeout_minutes` to it as `timeout-minutes`, so this is the
    # same number rather than a second copy of a guess.
    #
    # Only for a configure. A plan or an apply takes the Job builder's own
    # 60-minute default, which this module does not hold -- the listener does --
    # so sizing one here would be restating a number that lives elsewhere. A
    # current listener asks for both, which is the fix for them.
    phase_default_ttl = config.token_ttl_seconds
    if body.get("phase") == "configure":
        phase_default_ttl = max(
            phase_default_ttl,
            runner_token_ttl_for_job(
                config.configure_timeout_minutes,
                config.termination_grace_period_seconds,
            ),
        )
    requested_ttl = body.get("ttl", phase_default_ttl)
    # Validated here because this is the request boundary and 422 is the answer.
    #
    # Unvalidated, a non-integer reached `ttl > max_ttl` inside
    # `generate_runner_token` and answered 500 on a TypeError, and a negative
    # value sailed past that same comparison to mint an already-expired token --
    # which fails the run with an authentication error rather than a cause.
    #
    # `bool` is excluded explicitly: it is a subclass of `int`, so `ttl: true`
    # would otherwise pass an isinstance check and mint a one-second token.
    if isinstance(requested_ttl, bool) or not isinstance(requested_ttl, int):
        raise HTTPException(
            status_code=422,
            detail=f"ttl must be an integer number of seconds, got {type(requested_ttl).__name__}",
        )
    if requested_ttl < 1:
        raise HTTPException(
            status_code=422,
            detail=f"ttl must be at least 1 second, got {requested_ttl}",
        )
    requested_phase = body.get("phase")
    phase = requested_phase if requested_phase in RUNNER_PHASES else None

    # The listener echoes back the phase the API gave it on the claim, so the
    # value is ours already -- but it arrives as an unverified request field, and
    # the `apply` phase is what resolves to the extra apply cloud identity
    # (#1901). Accepting it on trust means the claim is only as good as the
    # listener's honesty about a field it chooses, while the server holds the
    # authoritative answer in `run.status`.
    #
    # Downgraded rather than refused: a listener that asks wrongly is a bug in
    # the listener, and failing the token would fail the run instead of
    # correcting it. Logged at warning, because silently downgrading is how such
    # a bug stays invisible.
    if phase == "apply" and run.status not in _APPLY_PHASE_STATES:
        logger.warning(
            "listener asked for an apply-phase runner token on a run that is not "
            "applying; issuing a plan-phase token",
            run_id=str(run.id),
            listener_id=listener_id,
            run_status=run.status,
        )
        phase = "plan"

    # `require_phase` closes the unphased form off entirely (#2041). Refused HERE
    # as well as at the mint, and this is the better of the two places: the
    # listener sees the error and the run fails with a cause, where a refusal at
    # the mint surfaces as the credential phase failing for a reason the listener
    # never saw. Off by default -- a lagging listener must keep working across an
    # upgrade -- and the default in 2.0.
    from terrapod.config import settings as _settings

    if phase is None and _settings.auth.oidc_issuer.require_phase:
        raise HTTPException(
            status_code=400,
            detail=(
                "auth.oidc_issuer.require_phase is set, so a runner token must name "
                "a phase. This listener sent none, which means it predates the phase "
                "claim -- upgrade the listener image, or unset require_phase until "
                "every listener is on v1.10 or later."
            ),
        )
    # The run must be EXECUTING the phase this token names.
    #
    # The mint endpoint refused only `TERMINAL_STATES`, and a plan-only run never
    # reaches one: it finishes in `planned` and stays there. Speculative PR plans,
    # module-impact plans and drift runs are all plan-only -- and are exactly the
    # runs executing the least-trusted code, an unmerged branch. So for them the
    # liveness check never engaged and fresh tokens could be issued, and fresh
    # cloud identity minted, for the rest of a token's lifetime and from anywhere
    # that can reach the API.
    #
    # Keyed on the executing state rather than on "not terminal", and the
    # legitimate path is unaffected because `claim_next_run` moves
    # `queued -> planning` and `confirmed -> applying` ATOMICALLY as part of the
    # claim, and the listener asks for the token only after the claim returns.
    #
    # `_APPLY_PHASE_STATES` is deliberately not reused: it answers "may this run
    # have an apply-phase token at all", which is the downgrade decision above
    # and legitimately includes `confirmed`. This answers "is that phase running
    # now". Two questions, two predicates.
    from terrapod.services.run_service import LIVE_STATES_FOR_PHASE

    live = LIVE_STATES_FOR_PHASE.get(phase or "")
    if live is None:
        # An unphased token -- a listener predating the phase claim. We cannot
        # tell which phase it is for, so any live state is accepted.
        # `auth.oidc_issuer.require_phase` is how an operator closes this off.
        live = frozenset().union(*LIVE_STATES_FOR_PHASE.values())
    if run.status not in live:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This run is {run.status!r}, so it is not executing a "
                f"{phase or 'runner'} phase and cannot be issued a runner token. A "
                f"token is issued for a phase in flight; a finished run -- including "
                f"a plan-only run, which stays `planned` -- has none."
            ),
        )

    token = generate_runner_token(run.id, ttl=requested_ttl, phase=phase)

    # Compute actual TTL (may have been clamped), through the SAME cap the mint
    # applied. This restated the clamp as `if max_ttl > 0 else requested_ttl`,
    # which is the rule `_effective_max_ttl` stopped using: a non-positive cap
    # falls back to the shipped default there, so a deployment with
    # `maxTokenTTLSeconds: 0` minted a 14400s token and reported `expires_in`
    # as whatever was asked for.
    actual_ttl = min(requested_ttl, _effective_max_ttl(config.max_token_ttl_seconds))

    # `phase` echoed back so a listener can tell whether the server bound one —
    # additive, and absent from an older server's response, which reads as None.
    return JSONResponse(content={"token": token, "expires_in": actual_ttl, "phase": phase})


# ── Job Lifecycle Callbacks ───────────────────────────────────────────────


@extensions_router.post("/listeners/{listener_id}/runs/{run_id}/job-launched")
async def report_job_launched(
    listener_id: str = Path(...),
    run_id: str = Path(...),
    body: dict = Body(...),
    identity: ListenerIdentity = Depends(get_listener_identity),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Listener reports Job creation for a run.

    After the listener creates a K8s Job + auth Secret, it calls this endpoint
    to register the Job name and namespace. The API uses this to track the Job
    and query its status via the reconciler.
    """
    run = await _get_run(run_id, db)

    l_uuid = parse_id(listener_id, "listener-", detail="Listener not found")
    if identity.listener_id != l_uuid:
        raise HTTPException(
            status_code=403,
            detail="Certificate does not match the listener id in the path",
        )
    if run.listener_id != l_uuid:
        raise HTTPException(status_code=403, detail="Run not assigned to this listener")

    job_name = body.get("job_name", "")
    job_namespace = body.get("job_namespace", "")
    if not job_name:
        raise HTTPException(status_code=422, detail="job_name is required")

    run.job_name = job_name
    run.job_namespace = job_namespace
    await db.commit()

    # Lease revocation (#1649) needs to know which Job ends this phase, and
    # `job_name` on the run is overwritten when the apply Job launches. A no-op
    # unless the phase has leases recorded; never raises.
    from terrapod.services import vault_lease_service

    await vault_lease_service.record_job(run, job_name, job_namespace)

    return JSONResponse(content={"status": "ok"})


@extensions_router.post("/listeners/{listener_id}/runs/{run_id}/job-status")
async def report_job_status(
    listener_id: str = Path(...),
    run_id: str = Path(...),
    body: dict = Body(...),
    identity: ListenerIdentity = Depends(get_listener_identity),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Listener reports Job status in response to a check_job_status event.

    The reconciler publishes check_job_status events via SSE. The listener
    queries K8s for the Job status and POSTs the result here. The reconciler
    picks up the status from Redis on its next cycle.
    """
    l_uuid = parse_id(listener_id, "listener-", detail="Listener not found")
    if identity.listener_id != l_uuid:
        raise HTTPException(
            status_code=403,
            detail="Certificate does not match the listener id in the path",
        )
    run = await _get_run(run_id, db)

    # The cross-pool boundary (GHSA-g4j5, one endpoint over). Keyed on the
    # POOL and deliberately NOT on `run.listener_id` the way the sibling
    # listener endpoints are: the reconciler publishes `check_job_status` and
    # `stream_logs` to `listener:events:{run.pool_id}` -- the POOL's channel --
    # so any listener in the owning pool is entitled to answer, and a
    # listener-identity check here would refuse a sibling listener doing
    # exactly what it was asked to do. A run with no pool was never published
    # to any channel, so a report for one is unsolicited and refused too.
    if run.pool_id is None or identity.pool_id != run.pool_id:
        raise HTTPException(
            status_code=403,
            detail="Listener does not belong to the agent pool this run is assigned to",
        )

    job_status = body.get("status", "")
    if not job_status:
        raise HTTPException(status_code=422, detail="status is required")

    phase = body.get("phase", "plan")

    from terrapod.redis.client import set_job_status

    # `terminal` (#1649): the Job's own Complete/Failed condition as the
    # listener read it, so a pod being retried within the Job is not taken for
    # the end of the phase. Absent from a lagging listener.
    terminal = body.get("terminal")
    await set_job_status(
        str(run.id),
        phase,
        job_status,
        terminal=terminal if isinstance(terminal, bool) else None,
    )

    # When the listener reports a failed Job, it MAY also send the container
    # exit code + K8s termination reason from the terminated pod (#430). Map
    # K8s reasons to the typed `runner_exit_status` bucket here — single
    # mapping point so the reconciler + UI + AI gate all agree.
    exit_code = body.get("exit_code")
    reason = body.get("reason", "")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        run.runner_exit_code = exit_code
    if isinstance(reason, str) and reason:
        run.runner_exit_reason = reason[:50]  # column is VARCHAR(50)

    # Compute the typed status from whatever signals we have.
    # - K8s `OOMKilled` reason is the authoritative OOM signal.
    # - Exit 137 without an explicit reason (pod GC'd before we observed)
    #   is "killed" — could be OOM, could be eviction, can't be sure.
    # - Other non-zero exits are "error".
    # - Exit 0 is "clean" (runner script exited cleanly, plan flow finished).
    # Only set runner_exit_status when we have a definitive signal — leaving
    # it "" means "pre-feature run / status unknown" and the UI shows no
    # banner.
    if reason == "OOMKilled":
        run.runner_exit_status = "oom"
    elif isinstance(exit_code, int) and not isinstance(exit_code, bool):
        if exit_code == 137:
            run.runner_exit_status = "killed"
        elif exit_code != 0:
            run.runner_exit_status = "error"
        else:
            run.runner_exit_status = "clean"

    await db.commit()

    return JSONResponse(content={"status": "ok"})


@extensions_router.put("/listeners/{listener_id}/runs/{run_id}/log-stream")
async def upload_log_stream(
    listener_id: str = Path(...),
    run_id: str = Path(...),
    phase: str = Query("plan"),
    request: Request = ...,
    identity: ListenerIdentity = Depends(get_listener_identity),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Listener uploads live pod log data for an in-progress run.

    The reconciler publishes stream_logs events via SSE. The listener reads
    pod logs from K8s and PUTs them here. The API stores the data in Redis
    and serves it from the log endpoints until the final log is uploaded to
    object storage by the runner Job.

    Phase is passed explicitly via query param to prevent late-arriving plan
    log data from being stored under the apply phase key when the run has
    already transitioned.
    """
    l_uuid = parse_id(listener_id, "listener-", detail="Listener not found")
    if identity.listener_id != l_uuid:
        raise HTTPException(
            status_code=403,
            detail="Certificate does not match the listener id in the path",
        )
    run = await _get_run(run_id, db)
    # The cross-pool boundary (GHSA-g4j5, one endpoint over). Keyed on the
    # POOL and deliberately NOT on `run.listener_id` the way the sibling
    # listener endpoints are: the reconciler publishes `check_job_status` and
    # `stream_logs` to `listener:events:{run.pool_id}` -- the POOL's channel --
    # so any listener in the owning pool is entitled to answer, and a
    # listener-identity check here would refuse a sibling listener doing
    # exactly what it was asked to do. A run with no pool was never published
    # to any channel, so a report for one is unsolicited and refused too.
    if run.pool_id is None or identity.pool_id != run.pool_id:
        raise HTTPException(
            status_code=403,
            detail="Listener does not belong to the agent pool this run is assigned to",
        )
    # REFUSE an unknown phase rather than guessing one (#1988).
    #
    # This used to coerce: `phase = "plan" if run.status == "planning" else
    # "apply"`. The coercion existed to tolerate a value that carried no
    # meaning, and it was safe only while `plan` and `apply` were the only
    # phases there were. With `configure` meaningful, a configure log posted
    # here would have been RELABELLED as a plan log and written over the plan's
    # own Redis key -- last-write-wins, 300s TTL -- so the operator would watch
    # the configure's output appear in the plan tab, with nothing anywhere
    # reporting an error. A mislabelled tab is the kind of defect nobody files.
    if phase not in run_service.LIVE_STATES_FOR_PHASE:
        raise HTTPException(
            status_code=422,
            detail=(
                f"unknown run phase {phase!r}: expected one of "
                f"{', '.join(sorted(run_service.LIVE_STATES_FOR_PHASE))}"
            ),
        )
    body_bytes = await request.body()

    from terrapod.redis.client import (
        LOG_STREAM_PREFIX,
        RUN_EVENTS_PREFIX,
        get_redis_client,
        publish_event,
    )

    redis = get_redis_client()
    # decode_responses=True on the Redis client means a bytes value
    # going through SETEX gets stringified via str(bytes) — yielding
    # the literal `b'…\\n…'` text. Decode to UTF-8 str so the value
    # round-trips cleanly. errors=replace covers any stray non-UTF-8
    # bytes (e.g. from a stack-trace's escape sequence).
    body_text = body_bytes.decode("utf-8", errors="replace")
    await redis.setex(f"{LOG_STREAM_PREFIX}{run.id}:{phase}", 300, body_text)

    # Notify frontend that fresh log data is available
    try:
        # The shape comes from `services/run_events.py`, the one producer. This
        # one stays INLINE: it is the listener's mid-flight chunk upload, whose
        # whole value is immediacy, and it describes a Redis write that has
        # already happened rather than a row in this transaction (#2720).
        payload = run_events.log_updated_payload(
            workspace_id=str(run.workspace_id), run_id=str(run.id), phase=phase
        )
        await publish_event(f"{RUN_EVENTS_PREFIX}{run.workspace_id}", payload)
    except Exception:
        pass  # Never let SSE publishing break the log upload

    return Response(status_code=204)


@extensions_router.post("/runs/{run_id}/plan-result")
async def report_plan_result(
    run_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Runner Job reports plan completion.

    Authoritative state-transition trigger: the runner has the exit code
    and the diff in hand, so its successful POST here is sufficient
    evidence that the plan finished. We update `has_changes` and drive the
    `planning → planned` (or `applied` for zero-change non-speculative)
    transition directly via `run_service.complete_plan`.

    The reconciler's listener-driven path remains as a fallback for cases
    where the runner can't post (OOM-killed before the entrypoint runs,
    network partition, etc.). Both paths land in the same idempotent helper
    so whichever wins, the second is a no-op.
    """
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    has_changes = body.get("has_changes")
    await run_service.complete_plan(db, run, has_changes=has_changes)
    await db.commit()

    return JSONResponse(content={"status": "ok"})


@extensions_router.post("/runs/{run_id}/apply-result")
async def report_apply_result(
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Runner Job reports apply completion.

    Mirror of `plan-result`: authoritative transition trigger driven by the
    runner's exit. Drives `applying → applied` via `run_service.complete_apply`,
    which is idempotent against the listener-driven fallback.
    """
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)
    await run_service.complete_apply(db, run)
    await db.commit()

    return JSONResponse(content={"status": "ok"})


# ── Log Streaming Endpoints ──────────────────────────────────────────────

# These endpoints serve raw log content compatible with the go-tfe LogReader
# protocol.  No auth — the URL is a capability token (matches presigned URL
# pattern; go-tfe's LogReader does not send Authorization headers).

_STX = b"\x02"
_ETX = b"\x03"

_POST_PLAN_STATES = frozenset(
    {
        "planned",
        "confirmed",
        "applying",
        "applied",
        "errored",
        "discarded",
        "canceled",
    }
)


@router.get("/plans/{plan_id}/log")
async def plan_log(
    request: Request,
    plan_id: str = Path(...),
    offset: int = Query(0),
    limit: int = Query(0),
    format: Literal["raw", "plain"] = Query("raw"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Stream plan log content (go-tfe LogReader compatible).

    The segment is a signed capability for the credential-less CLI, or a bare
    id for an authenticated caller. See `api/capability_access.py`.
    """
    segment, user = await resolve_capability_or_authenticate(
        plan_id,
        expect_kind=capability_urls.KIND_PLAN_LOG,
        request=request,
        not_found="Plan not found",
    )
    run_uuid = parse_id(segment, "plan-", "run-", detail="Plan not found")
    run = await run_service.get_run(db, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    if user is not None:
        await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    return await _serve_log(
        run=run,
        log_key=plan_log_key(str(run.workspace_id), str(run.id)),
        phase_complete_states=_POST_PLAN_STATES,
        offset=offset,
        limit=limit,
        strip_ansi=format == "plain",
    )


@router.get("/plans/{plan_id}/json-output")
async def plan_json_output(
    request: Request,
    plan_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Serve the structured JSON plan output (`tofu show -json`).

    go-tfe's `Plans.ReadJSONOutput` consumes this endpoint via
    `tofu show -json` against a remote run. Response is raw JSON bytes.
    A 302 to a presigned storage URL is fine — `req.Do` follows redirects.

    **This one takes an ordinary credential, unlike the log endpoints beside
    it.** `ReadJSONOutput` builds its request with `s.client.NewRequest`, which
    sets `Authorization`, and constructs the path itself rather than following
    the `json-output` attribute — so it needs no capability, and it used to
    treat the plan UUID as one. A plan JSON is the full resolved plan, secrets
    included, so a guessable id was a worse exposure here than in the logs.

    **It is gated on `state:read`, NOT `run:read` (GHSA-gwwq-5v7q-h3f4).** The
    document embeds `prior_state.values` — the whole state in cleartext,
    resource secrets included — and the root `variables` with their values,
    sensitive ones among them. So it is state-grade data, and serving it a tier
    below raw state download handed a read-tier user exactly what the
    `state:read` gate and the sensitive-variable masking exist to withhold.
    TFE does not grant structured plan output at its read tier either.

    Not redacted for the read tier instead: a redacted plan is a second,
    weaker-but-plausible artifact to keep correct for ever, and the AI channel
    already redacts (there, because a third party receives the document — a
    different reason that does not generalise to serving it to a human who may
    not read the state).
    """
    run_uuid = parse_id(plan_id, "plan-", "run-", detail="Plan not found")
    run = await run_service.get_run(db, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    await _require_run_ws_capability(run, cap.STATE_READ, user, db, request=request)

    # Fast path: the flag is the source of truth. Avoid a storage call
    # for runs that never produced JSON (errored, older, upload failed).
    if not run.has_json_output:
        raise HTTPException(status_code=404, detail="JSON plan output not available")

    storage = get_storage()
    key = plan_json_output_key(str(run.workspace_id), str(run.id))
    # Belt-and-braces: retention may have deleted the artifact while
    # leaving the flag intact, in which case we must not redirect to a
    # signed URL pointing at a missing object.
    if not await storage.exists(key):
        raise HTTPException(status_code=404, detail="JSON plan output not available")
    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


@router.get("/applies/{apply_id}/log")
async def apply_log(
    request: Request,
    apply_id: str = Path(...),
    offset: int = Query(0),
    limit: int = Query(0),
    format: Literal["raw", "plain"] = Query("raw"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Stream apply log content (go-tfe LogReader compatible).

    Capability or authenticated bare id — see `plan_log`.
    """
    segment, user = await resolve_capability_or_authenticate(
        apply_id,
        expect_kind=capability_urls.KIND_APPLY_LOG,
        request=request,
        not_found="Apply not found",
    )
    run_uuid = parse_id(segment, "apply-", "run-", detail="Apply not found")
    run = await run_service.get_run(db, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Apply not found")
    if user is not None:
        await _require_run_ws_capability(run, cap.RUN_READ, user, db, request=request)

    return await _serve_log(
        run=run,
        log_key=apply_log_key(str(run.workspace_id), str(run.id)),
        phase_complete_states=frozenset({"applied", "errored", "discarded", "canceled"}),
        offset=offset,
        limit=limit,
        strip_ansi=format == "plain",
        phase="apply",
        # #1988: a run carrying a configure concatenates it onto the apply, so
        # the CLI -- which has no third phase to show -- sees both. Only when
        # the run HAS a configure; a terraform-only run passes None and is
        # byte-identical to before.
        tail=(
            (configure_log_key(str(run.workspace_id), str(run.id)), "configure")
            if run.is_configure
            else None
        ),
    )


_ANSI_RE = re.compile(rb"\x1b\[[0-9;]*[a-zA-Z]")

#: #2144's framing, RESTATED rather than imported: the plugin that writes it
#: imports `ansible`, which this process does not have, so it cannot be a shared
#: constant. Restating a contract is how two sides drift, which is why
#: `test_the_api_literals_match_the_plugins` reads the plugin's own source
#: and fails if either literal moves.
_HOST_LOG_HEADER = b"#terrapod-host-log v2"

#: The superseded per-line-prefix format (#2144), still read because a stored
#: log outlives the runner image that wrote it. Nothing produces it any more,
#: so these two are frozen by definition rather than gated against the plugin.
_HOST_LOG_HEADER_V1 = b"#terrapod-host-log v1"
_HOST_LOG_DELIMITER = b" | "

#: A host field is escaped, so it holds no delimiter and no newline -- which is
#: what lets this match the FIRST delimiter and be certain it is the right one.
#:
#: DERIVED from the delimiter above rather than spelling the pipe again. Written
#: out, the constant was declared and read by nothing but a test -- the
#: flag-nothing-reads defect this codebase has recorded four times, reintroduced
#: in the commit that restated the format. Deriving it makes the constant
#: load-bearing, so the two cannot disagree and a mutation of it is visible.
_HOST_LOG_PIPE = _HOST_LOG_DELIMITER.strip()
_HOST_LOG_LINE = re.compile(
    rb"^[^" + re.escape(_HOST_LOG_PIPE) + rb"\n]*?\s*" + re.escape(_HOST_LOG_PIPE) + rb" ?",
    re.M,
)


def _untag_host_log(data: bytes) -> bytes:
    """Remove the log's own framing, leaving the output a reader wants.

    For **v2** (#2513) that is the header line and nothing else: the blocks ARE
    the log, the format Terrapod owns end to end, and there is no second
    rendering to fall back to. For **v1** it is the header and one host prefix
    per line, leaving ansible's own words.

    Only from the header onward, in both. The same artifact legitimately
    carries untagged bytes BEFORE it -- `ansible_collections.install` writes
    galaxy output to the file first and the orchestrator's structlog lines are
    rolled in around it -- and a v1 prefix matcher let loose on those would eat
    the first pipe out of an ordinary line of text.

    An absent header means an untagged log (a runner image predating all of
    this, or a configure that ran without the plugin), and then there is
    nothing to do.
    """
    at = data.find(_HOST_LOG_HEADER)
    if at >= 0:
        head, tail = data[:at], data[at + len(_HOST_LOG_HEADER) :]
        return head + (tail[1:] if tail[:1] == b"\n" else tail)
    at = data.find(_HOST_LOG_HEADER_V1)
    if at < 0:
        return data
    head, tail = data[:at], data[at + len(_HOST_LOG_HEADER_V1) :]
    # Drop the header's own trailing newline so removing it leaves no blank line.
    tail = tail[1:] if tail[:1] == b"\n" else tail
    return head + _HOST_LOG_LINE.sub(b"", tail)


async def _phase_bytes(run: Run, log_key: str, phase: str) -> bytes | None:
    """One phase's log bytes, from storage if it has them and Redis if not.

    Extracted so the APPLY log can carry a composite's configure bytes without
    restating the source-priority chain. `None` means neither source has
    anything, which is distinct from `b""`.
    """
    storage = get_storage()
    try:
        return await storage.get(log_key)
    except ObjectNotFoundError:
        pass
    except Exception:
        return None
    try:
        from terrapod.redis.client import LOG_STREAM_PREFIX, get_redis_client

        live = await get_redis_client().get(f"{LOG_STREAM_PREFIX}{run.id}:{phase}")
    except Exception:
        return None
    if live is None:
        return None
    return live.encode() if isinstance(live, str) else live


async def _serve_log(
    run: Run,
    log_key: str,
    phase_complete_states: frozenset[str],
    offset: int,
    limit: int,
    strip_ansi: bool = False,
    untag: bool = False,
    phase: str = "plan",
    tail: tuple[str, str] | None = None,
) -> Response:
    """Shared log serving logic with STX/ETX framing.

    `untag` removes #2144's per-line host prefix. It travels with `format=plain`
    rather than having a flag of its own, because that parameter already means
    "text for something that is not a terminal" -- it strips ANSI for the same
    reason -- and the two consumers that pass it, the Go SDK and the MCP log
    tool, want ansible's own words rather than our framing. The UI asks for
    `raw` and parses the prefix, which is the whole point of its being there.

    Data source priority:
    1. Object storage (authoritative — final log uploaded by Job on completion)
    2. Redis live stream (live-streamed data from listener during execution)
    3. Empty response (no data available yet — client retries)

    ETX (end-of-log sentinel that tells the UI to stop polling) is appended
    ONLY when the data came from object storage. The Redis live-stream
    snapshot is inherently incomplete — the runner uploads the
    authoritative log to storage from its EXIT trap, which fires AFTER it
    POSTs plan-result and the run transitions to terminal. If we appended
    ETX on the Redis path the moment `phase_done` flipped true, the UI
    would stop polling before the EXIT trap landed the trailing bytes
    (typically the entrypoint's `PLAN_HAS_CHANGES=...` line and post-plan
    OPA output). The user then has to refresh to see the tail.
    """
    storage = get_storage()
    phase_done = run.status in phase_complete_states
    from_storage = False

    # `tail` is a (log_key, phase) pair whose bytes are APPENDED to this log --
    # the composite's configure onto the apply (#1988). The platform has three
    # phases and the CLI sees two, so the configure's output has to arrive on
    # the apply's stream or `tofu apply` goes silent for the configure's whole
    # duration and reports success with no sign one ran.
    #
    # Appending is safe for a polling client precisely because the apply's own
    # bytes are COMPLETE before the configure starts: the hand-over sets
    # `apply_finished_at` and the apply Job is gone, so the prefix this client
    # has already consumed can never change length under it. A tail whose
    # length grows is just more log, which is what the client is polling for.

    try:
        data = await storage.get(log_key)
        from_storage = True
    except ObjectNotFoundError:
        # Try live-streamed data from Redis (available for both in-progress
        # and recently-completed runs where the Job didn't upload final logs)
        try:
            from terrapod.redis.client import LOG_STREAM_PREFIX, get_redis_client

            redis = get_redis_client()
            live_data = await redis.get(f"{LOG_STREAM_PREFIX}{run.id}:{phase}")
            if live_data is not None:
                if isinstance(live_data, str):
                    live_data = live_data.encode()
                data = live_data
            elif phase_done:
                # Phase finished and neither storage nor Redis has anything —
                # nothing more is ever coming. Send ETX so the UI gives up.
                return Response(content=_STX + _ETX, media_type="text/plain")
            else:
                # Still running, no log yet — return empty (client retries)
                return Response(content=b"", media_type="text/plain")
        except Exception:
            if phase_done:
                return Response(content=_STX + _ETX, media_type="text/plain")
            return Response(content=b"", media_type="text/plain")

    if tail is not None:
        extra = await _phase_bytes(run, tail[0], tail[1])
        if extra:
            # UNTAGGED unconditionally, not when the caller asks for `plain`.
            # #2144's `host | ` prefix exists for the configure tab's per-host
            # picker; the APPLY stream has no picker to serve, and the consumer
            # here is `tofu apply` on somebody's terminal. Measured before this
            # line existed: the operator saw `~          | TASK [...]`, our
            # framing in their output, because the cloud backend never asks for
            # `format=plain` and so the format-keyed strip never fired.
            data = data + _untag_host_log(extra)
        else:
            # The tail is expected and has not landed, so this log is NOT
            # finished however complete the primary phase looks -- and that is
            # true above all once the RUN is terminal, which is exactly when
            # the ETX below would otherwise fire. A first version guarded only
            # `not phase_done`, which left the terminal case closing on the
            # apply's own bytes; the test for it failed and the mutation that
            # deletes the guard killed nothing, which is how that was caught.
            #
            # The runner uploads from its EXIT trap, AFTER the transition to
            # terminal, so this window is the ordinary case rather than an edge
            # one. Not closing is the same trade the primary phase already
            # makes on its Redis path: a client that polls a little longer
            # beats one that truncates the log it was asked to show.
            from_storage = False

    if strip_ansi:
        data = _ANSI_RE.sub(b"", data)
    if untag:
        data = _untag_host_log(data)

    if limit > 0:
        chunk = data[offset : offset + limit]
    else:
        chunk = data[offset:]
    result = b""
    if offset == 0:
        result += _STX
    result += chunk
    # Append ETX only when serving from storage (authoritative final log)
    # AND the client has consumed everything. Redis-served data can be a
    # mid-flight snapshot even when phase_done is true; closing the stream
    # there truncates the visible log.
    if from_storage and phase_done and (limit == 0 or offset + limit >= len(data)):
        result += _ETX
    return Response(content=result, media_type="text/plain")
