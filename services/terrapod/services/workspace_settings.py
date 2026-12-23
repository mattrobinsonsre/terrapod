"""Per-workspace security-scan and AI-summary settings, and their rules (#1763).

These settings shipped on the workspace API and the provider resource, but on
nothing else — so a rule covering hundreds of workspaces could not opt them in
at creation, and there was no apply-to-existing path either. Between those two
gaps there was no scalable way to set them at all.

The rules live here rather than in a router for the reason
`services.parallelism` already gives: four paths write a workspace setting —
workspace create, workspace update, the autodiscovery rule template, and bulk
update — and a validator only one caller uses is one the next caller forgets.
That is not a hypothetical here; it is the defect this module exists to close.

Everything raises `ValueError`. The HTTP surfaces wrap it into a 422; the
autodiscovery template and any future non-HTTP caller do not have to care.

`validate_scan_enforcement` is the one that takes an engine, and it is the
reason bulk-update cannot validate this setting from the payload alone — see
`routers/workspace_bulk._reject_scan_enforcement_on_unscannable_engines`.
"""

from __future__ import annotations

import re

# The function only, not the model: this module stays free of the ORM so a
# non-HTTP caller can use its rules without one.
from terrapod.db.models import now_utc
from terrapod.services.cloud_identity_resolver import unsafe_target_reason

# From the PURE renderer module, not the model, for the reason stated just
# above: this module stays free of the ORM. `known_hosts_render` imports
# nothing beyond the standard library, and its copies are pinned equal to the
# model's in `tests/services/test_known_hosts_render.py`.
from terrapod.services.known_hosts_render import SSH_HOST_KEY_POLICIES

SCAN_ENFORCEMENTS = frozenset({"off", "advisory", "enforced"})
SCAN_ENGINES = frozenset({"checkov", "trivy", "both"})
SCAN_SEVERITY_THRESHOLDS = frozenset({"critical", "high", "medium", "low"})
AI_SUMMARY_MODES = frozenset({"default", "enabled", "disabled"})
VCS_WORKFLOWS = frozenset({"merge_then_apply", "apply_then_merge"})
AUTO_MERGE_STRATEGIES = frozenset({"merge", "squash", "rebase"})


def validate_ansible_version(raw: object) -> str:
    """An ansible-core version for a workspace, or "" to inherit the default.

    **The only rule is the deployment's pre-release policy** -- the same
    `binary_cache.allow_prerelease` that decides whether a workspace may pin a
    terraform/tofu release candidate. No format rule beyond that, deliberately:
    `engine_version` has none either, and a version that does not exist fails at
    install time with pip's own message, which is a better error than a regex of
    ours guessing at what PyPI publishes.

    It needs its own check rather than the engine version's because **PEP 440
    spells a pre-release without a hyphen** -- `2.21.5rc1`, not `2.21.5-rc1` --
    and `binary_cache_service._parse_stability` looks for the hyphenated form.
    Handed a PyPI version it returns "stable" for every pre-release, so a
    GA-only deployment would silently accept an ansible-core release candidate.
    `is_pypi_version_allowed` shares the tiers, so the policy means one thing.
    """
    from terrapod.services.binary_cache_service import is_pypi_version_allowed

    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("ansible-version must be a string")
    value = raw.strip()
    if not value:
        return ""
    if not is_pypi_version_allowed(value):
        from terrapod.config import settings

        policy = settings.registry.binary_cache.allow_prerelease
        raise ValueError(
            f"ansible-version {value!r} is a pre-release, which this deployment's "
            f"binary_cache.allow_prerelease policy ({policy!r}) does not permit. Set the "
            f"policy to 'rc', 'beta', 'alpha' or 'dev' to allow it, or pin a GA version."
        )
    return value


def validate_storage_location(raw: object) -> str | None:
    """A configured location name, or None when the attribute is absent.

    **The literal `default` is REFUSED rather than collapsed to None (#2621).**
    Returning None for it would mean a client that sent `"default"` reads
    `null` back, and the Terraform provider writes the server's answer into
    state -- so `storage_location = "default"` in HCL would fail every apply
    with "Provider produced inconsistent result after apply", unfixable from
    the configuration. The project rule is to validate and refuse, never to
    transform a value a provider reads back; tolerance belongs on the read
    side, where it costs nothing.

    This said "harmless today because no provider surfaces this attribute yet"
    until #2811 swept for stale reasons. `terraform_provider`'s
    `terrapod_workspace` has carried `storage_location` since #2547, and the data
    source surfaces it too, so the refusal is now LOAD-BEARING rather than
    precautionary: relaxing it into a tolerance that collapses "default" to None
    would make the provider read back a value it did not set, which is the
    "Provider produced inconsistent result after apply" class and is unfixable
    from HCL.
    """
    from terrapod.config import DEFAULT_STORAGE_LOCATION, settings

    if raw is None:
        return None
    if raw == DEFAULT_STORAGE_LOCATION:
        raise ValueError(
            f"storage-location {DEFAULT_STORAGE_LOCATION!r} is the absence of a location, "
            f"not a location: omit the attribute or send null"
        )
    if not isinstance(raw, str) or raw not in settings.storage.locations:
        configured = ", ".join([DEFAULT_STORAGE_LOCATION, *sorted(settings.storage.locations)])
        raise ValueError(f"storage-location {raw!r} is not a configured location ({configured})")
    return raw


def stored_storage_location(raw: object) -> str | None:
    """A value read from a ROW, tolerating a legacy literal `default`.

    The write boundary refuses `default` (see above), but rows written before
    that can hold it -- and re-validating a stored value on a READ path is
    exactly how a row becomes uneditable (#316): materialisation, the rule
    preview and a restore would all raise on a workspace nobody can now fix
    except by direct SQL.

    So the read side FOLDS it instead of refusing. `default` in a row always
    meant "the default location", which is what None means, so nothing is lost
    and nothing is guessed. This is the asymmetry the write-side docstring
    promises: refuse at the boundary, tolerate on the way out.
    """
    from terrapod.config import DEFAULT_STORAGE_LOCATION

    if raw == DEFAULT_STORAGE_LOCATION:
        return None
    return validate_storage_location(raw)


#: A fleet standardising on a handful of internal collections, not a lockfile.
#: Past this the declaration has stopped being configuration and the
#: configuration's own `requirements.yml` is the right home.
MAX_ANSIBLE_COLLECTIONS = 50

#: `namespace.name`, which is all a Galaxy coordinate ever is. Both halves are
#: lowercase alphanumeric-plus-underscore by ansible's own rule, and a name that
#: does not match cannot resolve against any Galaxy server -- so this refuses it
#: here with the field named rather than at install time inside a Job.
_COLLECTION_NAME = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def validate_ansible_collections(raw: object) -> list[dict[str, str]]:
    """The collections a workspace declares, as given.

    Entries are `{"name": "ns.coll"}` with an optional `"version"` -- ansible's
    own `requirements.yml` shape minus the parts that do not belong in platform
    configuration: no `source` (the source is Terrapod, and letting a workspace
    name another would be a hole in the proxy this exists to route through) and
    no `type` (a git or tarball requirement bypasses the registry and its RBAC
    entirely).

    **Validated, never normalised.** No lowercasing, no trimming of a version,
    no de-duplicating into a canonical order -- a provider writes the server's
    response back into state, so a stored value that differs from the declared
    one fails every apply with "Provider produced inconsistent result after
    apply". Whitespace is refused rather than stripped for the same reason.

    No format rule on `version`, deliberately, following `ansible-version` and
    `engine_version`: ansible accepts a range (`>=1.0.0,<2.0.0`) as readily as a
    pin, so a regex of ours would refuse valid input. A version that cannot
    resolve fails at install with ansible's own message, which names the
    versions that do exist.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("ansible-collections must be a list")
    if len(raw) > MAX_ANSIBLE_COLLECTIONS:
        raise ValueError(
            f"ansible-collections: maximum {MAX_ANSIBLE_COLLECTIONS} entries. Past that "
            f"the list has stopped being platform configuration; declare them in the "
            f"configuration's own requirements.yml."
        )

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(
                "ansible-collections entries must be objects like "
                '{"name": "community.general", "version": "1.2.3"}'
            )
        unknown = set(entry) - {"name", "version"}
        if unknown:
            # Named rather than ignored: `source` and `type` are the two a reader
            # would reach for from ansible's own documentation, and silently
            # dropping either would route a collection around the registry while
            # reporting success.
            raise ValueError(
                f"ansible-collections entries accept only 'name' and 'version'; got "
                f"{sorted(unknown)}. A collection is always fetched from this "
                f"deployment's own Galaxy surface, so 'source' and 'type' are not "
                f"configurable here."
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("ansible-collections entries need a non-empty string 'name'")
        if not _COLLECTION_NAME.match(name):
            raise ValueError(
                f"ansible-collections: {name!r} is not a collection name. Galaxy "
                f"coordinates are 'namespace.name', lowercase, letters, digits and "
                f"underscores."
            )
        if name in seen:
            # Two entries for one collection is a conflict ansible's resolver
            # would refuse with a message about requirements it cannot satisfy;
            # refusing it here names the field instead.
            raise ValueError(f"ansible-collections: {name!r} is declared more than once")
        seen.add(name)

        item: dict[str, str] = {"name": name}
        version = entry.get("version")
        if version is not None:
            if not isinstance(version, str):
                raise ValueError(f"ansible-collections: the version for {name!r} must be a string")
            if not version or version != version.strip():
                raise ValueError(
                    f"ansible-collections: the version for {name!r} must not be empty or "
                    f"carry surrounding whitespace"
                )
            item["version"] = version
        out.append(item)
    return out


#: The quantities a resource request may be written in -- and it is deliberately
#: NARROWER than Kubernetes accepts, because it is exactly what
#: `runner.job_template._double_resource` can double. That function logs a
#: warning and returns the value unchanged when it cannot parse one, so a
#: perfectly valid Kubernetes quantity it does not recognise ("0.5", "1G",
#: "512M") yields a limit EQUAL to the request rather than twice it -- a silent
#: halving of the headroom every other workspace gets. Refusing it at the write
#: boundary is the only place that asymmetry is visible.
_RESOURCE_QUANTITY = re.compile(r"^\d+(m|Ki|Mi|Gi|Ti)?$")


def validate_ansible_execution_environment(raw: object) -> str:
    """An operator-supplied execution-environment **label**, or `""` for none.

    Shape only. Whether the label is actually configured on this deployment is
    `ansible_ee_service.validate_selection`'s job, because answering it needs
    the deployment's own map and, for the sibling line check, a database
    session -- and a rule here that quietly accepted an unconfigured label would
    be the worse half of the pair to get wrong.

    Stored byte for byte once accepted. A Terraform provider writes the server's
    response back into state, so trimming or case-folding a value a practitioner
    wrote would fail their apply with "Provider produced inconsistent result
    after apply" -- the v1.9.0 advisory batch was largely this.
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(
            f"ansible-execution-environment: must be a string, not {type(raw).__name__}"
        )
    if raw.strip() != raw:
        raise ValueError("ansible-execution-environment: must not carry surrounding whitespace")
    if len(raw) > 100:
        raise ValueError("ansible-execution-environment: must be at most 100 characters")
    return raw


def validate_resource_quantity(value: object, field: str) -> str:
    """A CPU or memory request, or `""` to inherit the deployment default.

    Shared by all four resource settings -- the orchestrator's pair and the
    Ansible execution environment's (#2154) -- so the two cannot come to
    disagree about what is writable.

    The orchestrator's pair was unvalidated until #2154: a workspace could
    store "half a cpu" and the only symptom was the Job being refused at
    admission, with the run failing on an opaque message from the Kubernetes
    API server naming neither the workspace nor the field. The value reaches a
    cluster, so it is refused here.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field}: must be a string, not {type(value).__name__}")
    text = value.strip()
    if text != value:
        raise ValueError(f"{field}: must not carry surrounding whitespace")
    if text == "":
        return ""
    if not _RESOURCE_QUANTITY.match(text):
        raise ValueError(
            f"{field}: {value!r} is not a resource quantity this deployment can size. "
            "Use a whole number of CPUs ('1', '4'), millicores ('500m'), or binary "
            "bytes ('256Mi', '2Gi') -- decimals ('0.5') and decimal SI suffixes "
            "('1G', '512M') are refused because the limit is computed as 2x the "
            "request and those forms cannot be doubled, which would silently leave "
            "the limit equal to the request. Empty inherits the deployment default."
        )
    return text


def effective_ee_resources(
    workspace_cpu: str | None, workspace_memory: str | None
) -> tuple[str, str]:
    """The EE sidecar's CPU and memory request for a workspace (#2154).

    The single resolver, and single for a reason: two sites deciding what to
    request is how a run's recorded size comes to differ from the size its Job
    actually asked for. Resolved once at run creation and snapshotted onto the
    run, so the concrete numbers survive the deployment default moving.

    `""` and `None` both mean inherit --
    `validate_resource_quantity` is what normalises a request to `""`, and this
    is what turns `""` into something a Job spec can carry.
    """
    from terrapod.config import settings

    return (
        (workspace_cpu or "") or settings.default_ee_resource_cpu,
        (workspace_memory or "") or settings.default_ee_resource_memory,
    )


def effective_configure_parallelism(configure_parallelism: int | None, parallelism: int) -> int:
    """How many hosts a configure drives at once, for a workspace (#2499).

    The single resolver, for the reason `effective_ee_resources` above is single:
    two sites deciding the number is how a run's recorded concurrency comes to
    differ from the concurrency its Job was actually given. Resolved once at run
    creation and snapshotted onto the run, so the figure survives the workspace
    being edited mid-flight.

    `None` means inherit `parallelism`, which is what every workspace did before
    this setting existed -- so adding it changed nothing. Deliberately NOT `0` as
    the inherit marker: `validate_parallelism` rejects `0` because terraform
    reads `-parallelism=0` as "no limit", and reusing it here would make one
    setting's inherit marker another's unbounded.
    """
    return configure_parallelism if configure_parallelism is not None else parallelism


#: A guard against a value that is certainly a mistake, not a limit the
#: scanners impose.
MAX_SCAN_SKIP_RULES = 200
MAX_SCAN_SKIP_RULE_LENGTH = 100

#: Workspace context is a hint, not a repo. Anything bigger belongs in
#: `fleet_context` or a doc the operator pastes into their `prompt_suffix`.
MAX_AI_SUMMARY_CONTEXT = 4000


def ansible_collection_arguments(declared: object) -> list[str]:
    """A workspace's stored collections as `ansible-galaxy` arguments.

    `[{"name": "ns.coll", "version": "1.2.3"}]` becomes `["ns.coll:1.2.3"]`,
    which is ansible's own argument form. Flattened here, in the API, so the
    runner carries no opinion about the stored shape and needs no YAML parser
    to read a list it is only going to pass through.

    Tolerant of a malformed row rather than raising: this runs on the dispatch
    path, where the alternative to skipping a bad entry is a run that cannot
    start. Writes are validated by `validate_ansible_collections`, so the only
    way one gets here is a row written before that existed.
    """
    if not isinstance(declared, list):
        return []
    out: list[str] = []
    for entry in declared:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        version = entry.get("version")
        out.append(f"{name}:{version}" if isinstance(version, str) and version else name)
    return out


def _enum(value: object, valid: frozenset[str], field: str, default: str) -> str:
    s = str(value if value is not None else default)
    if s not in valid:
        raise ValueError(f"{field} must be one of {sorted(valid)}")
    return s


def validate_scan_enforcement(raw: object, engine: str, default: str = "advisory") -> str:
    """`security-scan-enforcement`, refused where the engine is never scanned (#1567).

    Checkov and Trivy read Terraform plan JSON, so a Pulumi run has nothing to
    scan. `enforced` there held every apply for a result that never came, and
    `advisory` would record a setting that does nothing while saying it did
    something. Such a workspace defaults to, and accepts only, `off`.
    """
    from terrapod.engines import evaluates_security_scans

    scannable = evaluates_security_scans(engine)
    if not scannable:
        default = "off"
    value = _enum(raw, SCAN_ENFORCEMENTS, "security-scan-enforcement", default)
    if value != "off" and not scannable:
        raise ValueError(
            f"security-scan-enforcement must be off for a {engine} workspace: "
            "security scanning reads Terraform plan JSON and is not available "
            f"for {engine} runs yet"
        )
    return value


def validate_scan_engine(raw: object, default: str = "checkov") -> str:
    return _enum(raw, SCAN_ENGINES, "security-scan-engine", default)


def validate_scan_severity_threshold(raw: object, default: str = "high") -> str:
    return _enum(raw, SCAN_SEVERITY_THRESHOLDS, "security-scan-severity-threshold", default)


def validate_scan_skip_rules(raw: object) -> list[str]:
    """A list of non-empty rule-id strings (Checkov `CKV_*` / Trivy `AVD-*`)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("security-scan-skip-rules must be a list")
    if len(raw) > MAX_SCAN_SKIP_RULES:
        raise ValueError(f"security-scan-skip-rules: maximum {MAX_SCAN_SKIP_RULES} entries")
    out: list[str] = []
    for v in raw:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("security-scan-skip-rules entries must be non-empty strings")
        if len(v) > MAX_SCAN_SKIP_RULE_LENGTH:
            raise ValueError(
                f"security-scan-skip-rules entries must be ≤ {MAX_SCAN_SKIP_RULE_LENGTH} characters"
            )
        out.append(v.strip())
    return out


def validate_ssh_host_key_policy(raw: object) -> str:
    """How a configure verifies host keys: `strict`, `accept-new` or `off` (#2592).

    Refused here rather than at the column so the caller gets the three values
    back instead of a 500 from a length or check violation -- the same reasoning
    as `validate_ai_summary_mode` below, and the same shape.

    **A boolean is refused explicitly**, because this replaced one and `true` is
    what a caller written against the old attribute sends. Coercing it would be the
    worse failure: `bool` is not in the set, so a bare membership test refuses it
    anyway, but with a message naming three strings and no hint that the caller is
    using a retired spelling. Saying so is the difference between an operator
    fixing their call and an operator guessing.
    """
    if isinstance(raw, bool):
        raise ValueError(
            "ssh-host-key-policy is not a boolean -- it replaced "
            "ansible-host-key-checking, which was one. Use 'strict' (what true "
            "meant), 'accept-new' (trust on first contact, refuse on change) or "
            "'off' (what false meant)"
        )
    if raw not in SSH_HOST_KEY_POLICIES:
        raise ValueError("ssh-host-key-policy must be 'strict', 'accept-new', or 'off'")
    return str(raw)


def validate_ai_summary_mode(raw: object) -> str:
    """A three-state enum, also constrained by a DB CHECK.

    Rejected here rather than at the constraint so the caller gets something
    actionable instead of a 500 from the integrity error.
    """
    if raw not in AI_SUMMARY_MODES:
        raise ValueError("ai-summary-mode must be 'default', 'enabled', or 'disabled'")
    return str(raw)


def validate_ai_policy_mode(raw: object) -> str:
    """The AI policy gate's per-workspace override (#1766).

    Same three states as `ai-summary-mode`, and validated the same way -- but
    accepting a value here is not the same as honouring it, in BOTH directions.

    "disabled": a MANDATORY gate ignores it by design
    (`ai_policy_service.effective_enforcement`), because a fleet-wide blocking
    control any workspace admin could switch off is not a control. Rejecting
    the value instead would be worse: it would stop an operator recording an
    advisory opt-out that is perfectly legitimate, and imply the gate is
    weaker than it is.

    "enabled": accepted, and a **synonym for "default"** -- it cannot opt a
    workspace into a gate the deployment has not turned on. See
    `effective_enforcement` for why there is nothing to opt into.
    """
    if raw not in AI_SUMMARY_MODES:
        raise ValueError("ai-policy-mode must be 'default', 'enabled', or 'disabled'")
    return str(raw)


def validate_ai_summary_context(raw: object) -> str:
    ctx = "" if raw is None else raw
    if not isinstance(ctx, str):
        raise ValueError("ai-summary-context must be a string")
    if len(ctx) > MAX_AI_SUMMARY_CONTEXT:
        raise ValueError(f"ai-summary-context max length is {MAX_AI_SUMMARY_CONTEXT} characters")
    return ctx


def validate_vcs_workflow(raw: object) -> str:
    if raw not in VCS_WORKFLOWS:
        raise ValueError("vcs-workflow must be 'merge_then_apply' or 'apply_then_merge'")
    return str(raw)


def validate_auto_merge_strategy(raw: object) -> str:
    if raw not in AUTO_MERGE_STRATEGIES:
        raise ValueError("auto-merge-strategy must be 'merge', 'squash', or 'rebase'")
    return str(raw)


def check_apply_then_merge_allowed(
    workflow: str, *, has_vcs_connection: bool, auto_apply: bool
) -> None:
    """The two invariants `apply_then_merge` carries, in one place.

    Under `apply_then_merge` the apply runs BEFORE the PR merges, so it needs a
    VCS connection to have a PR at all, and auto-applying would apply changes
    from a branch nobody has approved — which is the whole thing the workflow
    exists to prevent.

    Shared because three paths set the workflow — create, the workspace PATCH,
    and bulk update — and only the PATCH used to enforce this. Create ignored
    `vcs-workflow` entirely (#1763), so a configuration asking for
    `apply_then_merge` silently got the default and no one was told.
    """
    if workflow != "apply_then_merge":
        return
    if not has_vcs_connection:
        raise ValueError(
            "vcs-workflow 'apply_then_merge' requires a VCS connection — "
            "configure the workspace's VCS settings first"
        )
    if auto_apply:
        raise ValueError(
            "vcs-workflow 'apply_then_merge' is incompatible with auto-apply — "
            "set auto-apply to false in the same request"
        )


# ── Settings that three or more paths write (#1763) ──────────────────────
#
# These moved out of `routers/tfe_v2` when bulk update gained them. They were
# private helpers on the one router that happened to need them first, which is
# the shape `services.parallelism` warns about: the next caller re-implements
# the rule, or skips it.

MAX_TRIGGER_PREFIXES = 20
MAX_DRIFT_IGNORE_RULES = 50
MAX_DRIFT_IGNORE_RULE_LENGTH = 500
MAX_SLACK_CHANNEL = 128

_DRIFT_IGNORE_RULE_RE = re.compile(r"^[A-Za-z0-9_*.\-\[\]\"]+$")


def sanitize_working_directory(raw: str) -> str:
    """Strip leading/trailing slashes, reject traversal."""
    v = raw.strip().strip("/")
    if ".." in v:
        raise ValueError("working-directory: path traversal not allowed")
    return v


#: The Ansible roots and run defaults (#1929). `inventory_paths` is the same
#: shape as a trigger prefix -- a short ordered list of repo-relative paths --
#: so it takes the same bound.
MAX_INVENTORY_PATHS = 20
MAX_ANSIBLE_PATH_LEN = 500

#: How many playbooks one workspace may ALLOW-LIST (#2527). A repository holds
#: dozens; the list is the subset this workspace may run, so it is bounded like
#: `inventory_paths` rather than like a lockfile. Past this the operator is
#: describing the repository rather than narrowing it, and the honest answer is
#: an empty list -- which is "no restriction", not "none allowed".
MAX_PLAYBOOKS = 50


def _check_relative_path(value: str, field: str) -> str:
    """Refuse what a repo-relative path may not be. Returns it UNCHANGED.

    Deliberately not `sanitize_working_directory`, which strips slashes: see
    this module's note on why these refuse instead of normalising.
    """
    if len(value) > MAX_ANSIBLE_PATH_LEN:
        raise ValueError(f"{field}: maximum {MAX_ANSIBLE_PATH_LEN} characters")
    if ".." in value:
        raise ValueError(f"{field}: path traversal not allowed")
    if value.startswith("/") or value.endswith("/"):
        raise ValueError(
            f"{field}: write the path without a leading or trailing slash "
            f"(it is relative to the repository root)"
        )
    if value != value.strip():
        raise ValueError(f"{field}: leading or trailing whitespace is not allowed")
    return value


def validate_config_directory(raw: object) -> str:
    """The Ansible config root -- an ordinary repo-relative path.

    `""` means the configuration version's root, exactly as it does for
    `working-directory`. There is no third state: whether the workspace HAS a
    configure operation is `configure-enabled` (#1966), not the absence of a
    path. #1929 shipped this nullable with `None` carrying that meaning, which
    made one field answer two questions and left `""` and `null` distinguishable
    for a path whose natural default is the root it is relative to.
    """
    if not isinstance(raw, str):
        raise ValueError("config-directory must be a string")
    return _check_relative_path(raw, "config-directory")


#: A configure can run for an hour and is not safely restartable, so a schedule
#: firing more often than this is a mistake rather than a preference. Drift
#: detection has the same idea in `min_workspace_interval_seconds`; this one is
#: a constant because, unlike drift's, it is not a cost control an operator
#: tunes -- it is a floor below which the feature cannot work at all.
MIN_SCHEDULE_INTERVAL_SECONDS = 300

#: How many occurrences the floor check looks at. Enough to cross an hour and a
#: day boundary from any base, so a schedule whose shortest gap is not its first
#: one is still measured. 25 covers hourly-with-minute-lists and daily alike.
_SCHEDULE_PROBE_POINTS = 25


def validate_schedule_timezone(raw: object) -> str:
    """The IANA zone a scheduled configure's cron expression is read in.

    `zoneinfo` resolves from the base image's own tzdata -- 486 zones in the
    API image, measured, with no `tzdata` package installed. That is why there
    is no dependency here; `test_a_real_zone_resolves_in_this_image` is what
    turns a base image that stopped shipping it into a failing test rather than
    an operator's schedule quietly running in the wrong hour.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    # ABSENT and EXPLICITLY EMPTY are different acts, and collapsing them is a
    # TRANSFORM of a value a Terraform provider sent. `""` planned and `"UTC"`
    # read back is "Provider produced inconsistent result after apply" -- the
    # v1.9.0 advisory class, and the reason the house rule is validate-never-
    # normalise. So an omitted attribute takes the default and an explicit `""`
    # round-trips; `""` resolves to UTC at USE time, where it costs nothing.
    if raw is None:
        return "UTC"
    if not isinstance(raw, str):
        raise ValueError("scheduled-configure-timezone must be a string")
    value = raw.strip()
    if not value:
        return ""
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"scheduled-configure-timezone {value!r} is not an IANA time zone "
            f"(for example 'UTC', 'Europe/London', 'America/New_York')"
        ) from exc
    return value


def validate_schedule_cron(raw: object, *, timezone: str = "UTC") -> str:
    """A cron expression for a scheduled configure, or "" for none.

    Stored EXACTLY as supplied beyond an outer strip. A cron expression has
    several spellings of the same schedule and an operator reads this field
    back in the UI and in `terraform plan`; normalising it would make the plan
    disagree with the configuration and fail the apply, which is the v1.9.0
    advisory class.

    Two things are refused beyond "croniter can parse it":

    * **a six-field expression**, which croniter reads as seconds-resolution. A
      configure takes minutes to hours, and the scheduler ticks far slower than
      a second, so such a schedule cannot mean what it says.
    * **anything firing more often than `MIN_SCHEDULE_INTERVAL_SECONDS`**,
      checked by SAMPLING occurrences and taking the SMALLEST gap, rather than
      by parsing the fields -- `*/2 * * * *` and `0,2,4,... * * * *` are the
      same schedule and only one of them looks fast. Two points would measure
      the base rather than the schedule, which an earlier version of this check
      did and which was caught by driving it; see `_SCHEDULE_PROBE_POINTS`.
    """
    from croniter import croniter

    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("scheduled-configure-cron must be a string")
    value = raw.strip()
    if not value:
        return ""

    if len(value.split()) >= 6:
        raise ValueError(
            f"scheduled-configure-cron {value!r} has {len(value.split())} fields. Use the "
            f"five-field form (minute hour day-of-month month day-of-week); a "
            f"seconds-resolution schedule cannot be honoured, because a configure takes "
            f"minutes to hours and the scheduler does not tick that fast."
        )
    if not croniter.is_valid(value):
        raise ValueError(
            f"scheduled-configure-cron {value!r} is not a valid cron expression. Use the "
            f"five-field form, for example '0 2 * * *' for 02:00 daily or '0 2 * * 2' for "
            f"02:00 every Tuesday."
        )

    # The floor, measured from the schedule itself rather than from its text.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        base = datetime(2024, 1, 1, tzinfo=ZoneInfo(timezone))
    except Exception:  # noqa: BLE001 - the zone is validated separately
        base = datetime(2024, 1, 1, tzinfo=ZoneInfo("UTC"))
    # The MINIMUM gap across a window, not the gap between the first two.
    # `0,1 * * * *` fires at :00 and :01 -- sixty seconds apart -- and from a
    # base that lands on :00 the first two occurrences are :01 and the next
    # hour's :00, which looks like 59 minutes. Sampling two points measures the
    # base, not the schedule; this was accepted by an earlier version of this
    # check and caught by driving it.
    try:
        itr = croniter(value, base)
        points = [itr.get_next(datetime) for _ in range(_SCHEDULE_PROBE_POINTS)]
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"scheduled-configure-cron {value!r} could not be evaluated: {exc}"
        ) from exc
    gap = min((b - a).total_seconds() for a, b in zip(points, points[1:], strict=False))
    if gap < MIN_SCHEDULE_INTERVAL_SECONDS:
        raise ValueError(
            f"scheduled-configure-cron {value!r} fires every {int(gap)}s. A configure can "
            f"run for an hour and is not safely restartable, so the minimum interval is "
            f"{MIN_SCHEDULE_INTERVAL_SECONDS}s."
        )
    return value


def validate_operations(*, plan_apply: bool, configure: bool, helm: bool) -> None:
    """Refuse a workspace that declares no operations at all (#1966, #2939).

    The one combination independent booleans permit and nobody wants. A
    workspace with neither operation can never produce a run, so accepting it
    would push a "nothing to do" branch into the dispatcher, the reconciler,
    autodiscovery materialisation and every UI surface -- to represent a state
    whose only honest meaning is "I did not mean to do that". `locked` already
    expresses "park this workspace", reversibly.

    **`helm` is required rather than defaulted.** A default of `False` would
    make every call site that forgot it refuse a legitimate Helm-only
    workspace -- failing closed in the direction nobody would look, since the
    message would name two fields the caller never touched. Required turns a
    forgotten site into a TypeError at import time instead.

    **Takes the RESULTING values, not the submitted ones**, so it must be
    called with the merge of what the caller sent over what is stored. That is
    deliberately unlike the format validators either side of it: those check
    only what the caller supplied, because re-validating a stored value is how
    a row written by a migration becomes uneditable (#316). A cross-field
    invariant is the exception that proves the rule -- it is about the state the
    write produces, so it cannot be answered from the submitted fields alone.
    """
    if not plan_apply and not configure and not helm:
        raise ValueError(
            "a workspace must have at least one operation: set plan-apply-enabled, "
            "configure-enabled or helm-enabled (or any combination)"
        )


#: Which operations each run kind needs, in the API's own vocabulary.
#:
#: The source of truth for the vocabulary, and derived from by the parity gate:
#: a new run kind added to the frontend without a matching entry here cannot be
#: stored, which is the right way round -- the API refuses what it cannot honour
#: rather than storing a word nothing reads.
RUN_KIND_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "full": ("plan_apply", "configure"),
    "plan_apply": ("plan_apply",),
    "configure": ("configure",),
    "plan": ("plan_apply",),
}


def validate_run_kind_format(raw: object) -> str:
    """The TYPE and VOCABULARY half of a `default-run-kind`, with no cross-field
    check. Returns `""` for "no preference".

    Split out because bulk update can judge this half from the payload alone,
    while the cross-field half is over the MERGE of the payload with each
    matched workspace's own row and so belongs with the matched set. One
    producer for the vocabulary either way: a second list of the valid kinds is
    how the two surfaces come to disagree about what is valid.
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("default-run-kind must be a string")
    # NOT stripped, deliberately. A Terraform provider writes the server's
    # response back into state, so normalising a value here would make the plan
    # disagree with the result and fail the apply as an inconsistent result --
    # the v1.9.0 advisory class. `""` is the empty value; `"  "` is refused with
    # a 422 naming the field, which tells the caller what to send instead of
    # quietly storing something they did not write.
    value = raw
    if not value:
        return ""
    if value not in RUN_KIND_REQUIREMENTS:
        known = ", ".join(f"'{k}'" for k in RUN_KIND_REQUIREMENTS)
        raise ValueError(f"default-run-kind must be empty or one of {known}, got '{value}'")
    return value


def validate_default_run_kind(raw: object, *, plan_apply: bool, configure: bool) -> str:
    """Which run kind is the primary button, or `""` for today's ordering (#2479).

    **Takes the RESULTING operation flags**, like `validate_operations` above
    and for the same reason: this is a cross-field invariant, so it is about the
    state the write produces and cannot be answered from the submitted fields
    alone. A caller setting only `default-run-kind` is checked against what the
    workspace already declares.

    Refused rather than stored-and-ignored when it names an operation the
    workspace does not have. A stored setting nothing can honour is a promise
    the platform does not keep, and the operator has no way to find that out --
    which is the same argument `_ENGINE_SPECIFIC_RUN_ATTRS` makes for refusing a
    run option on an engine that has no such thing.

    An EMPTY STRING is a value, not an absence: it means "no preference, use the
    ordering". There is no second spelling for that, so `None` folds to it too
    -- a client clearing the field sends either and means the same thing. Note
    this is deliberately NOT the `engine_version_attr` rule, where `""` means
    "the deployment default" and only an absent key falls through: there is no
    deployment-wide default run kind to inherit, so the two cases coincide.
    """
    value = validate_run_kind_format(raw)
    if not value:
        return ""
    have = {"plan_apply": plan_apply, "configure": configure}
    missing = [op for op in RUN_KIND_REQUIREMENTS[value] if not have[op]]
    if missing:
        names = " and ".join(f"{op.replace('_', '-')}-enabled" for op in missing)
        raise ValueError(
            f"default-run-kind '{value}' needs {names} on this workspace. Set it, or "
            f"leave default-run-kind empty to take the usual ordering"
        )
    return value


def reconcile_default_run_kind(
    *, sent: object | None, stored: object, plan_apply: bool, configure: bool
) -> str:
    """The preference after a write, refusing a contradiction and dropping a
    preference the write has orphaned (#2479).

    `validate_default_run_kind` answers "is this value honourable", which is the
    right question when a caller NAMES a value. It is the wrong question when the
    caller names only an operation flag, and getting that wrong wedged a lagging
    client:

    * the preference is re-checked whenever either flag moves, because turning an
      operation off can orphan a preference set earlier;
    * the refusal tells the caller to "leave default-run-kind empty";
    * **a client two minors behind has no such field to send.** Its schema
      predates the attribute, so a `PATCH` that merely sets
      `configure-enabled: false` on a workspace somebody preferred Configure on
      got a permanent 422 naming a field it could not clear, and
      `terraform apply` stayed wedged until a human reached the server another
      way. That is the OLD-client-against-NEW-server direction, which
      `docs/versioning-and-support.md` supports (`api >= sdk`), so it is a
      defect rather than an unsupported combination.

    So the two cases are separated by WHO SAID IT:

    * `sent is not None` -- the caller named a value. A conflict is a
      contradiction inside one payload, the caller can see both halves, and it is
      **refused** exactly as before.
    * `sent is None` -- the caller moved a flag and said nothing about the
      preference. A preference the result cannot honour is **dropped to `""`**,
      which is "no preference, use the ordering".

    Dropping it is safe in a way refusing is not, and the reason is what the
    setting is: `default-run-kind` is ORDERING ONLY. Every kind the workspace
    offers stays available whatever it says, so clearing it costs a button's
    position and never a capability. The invariant the refusal protects -- that a
    workspace never names a run kind it cannot perform -- holds either way.
    """
    if sent is not None:
        return validate_default_run_kind(sent, plan_apply=plan_apply, configure=configure)
    if not stored:
        return ""
    try:
        return validate_default_run_kind(stored, plan_apply=plan_apply, configure=configure)
    except ValueError:
        # Orphaned by this write, and the caller never mentioned it.
        return ""


class PlanApplyNotEnabled(ValueError):
    """Raised when a plan or apply is asked for on a workspace that declares no
    such operation (#2116).

    A `ValueError` subclass for the reason `LabelValidationError` gives: a
    caller using a bare `except ValueError` still catches it, while the explicit
    type lets a router translate to 422 without catching unrelated
    `ValueError`s -- and, which matters more here, lets the platform's own
    run creators tell this refusal apart from a genuine failure and **skip
    quietly** instead of logging an error every cycle.
    """


def require_plan_apply_operation(workspace) -> None:
    """Refuse a plan/apply run on a workspace that does not declare one (#2116).

    The enforcement twin of `validate_operations` above: that one refuses a
    workspace declaring *no* operations at the write boundary, this one refuses
    a *run* the declaration excludes. #1966 shipped the declaration and nothing
    read it on the run path, so `plan-apply-enabled: false` was accepted by
    every write surface and ignored by all fifteen run creators -- the
    flag-nothing-reads defect, on a column an operator had deliberately set.

    **Called from `run_service.create_run` and nowhere else**, deliberately.
    That is the only `Run` constructor on the live path, so one call there
    cannot be bypassed, and no caller has to remember the rule. What a caller
    chooses is only how to *react*:

    * a run somebody **asked for** -- the API routes, the service catalog,
      onboarding, a Pulumi CLI update -- translates it into a 4xx naming the
      column, because a request for something the workspace declares it does
      not do is a mistake worth reporting;
    * a run the **platform decided on its own** -- a VCS push, drift detection,
      a run trigger, module impact, autodiscovery lifecycle, a destroy retry --
      catches it and skips, because there is nobody to tell and erroring once
      per poll cycle would be noise about a workspace behaving exactly as
      declared.

    `configure_enabled` is not checked here, because this guard answers one
    question. `require_run_operations` below is what dispatches on the run's
    kind, and that is the function `create_run` calls -- the note above about
    one call site now belongs to it.
    """
    if not workspace.plan_apply_enabled:
        raise PlanApplyNotEnabled(
            "this workspace declares no plan/apply operation "
            "(plan-apply-enabled is false), so it cannot plan or apply; "
            "set plan-apply-enabled on the workspace to allow it"
        )


class ConfigureNotEnabled(ValueError):
    """Raised when a configure is asked for on a workspace that declares none.

    `PlanApplyNotEnabled`'s twin, for the same reasons: a `ValueError` so a
    bare `except ValueError` still catches it, and a distinct type so a router
    can answer 422 while a platform-decided trigger skips quietly.
    """


class WorkspaceLocked(ValueError):
    """Raised when a configure is asked for on a manually locked workspace (#1975).

    The third refusal in this module and a `ValueError` for its siblings'
    reasons: a bare `except ValueError` still catches it, while the explicit
    type lets a router answer 4xx and lets the platform's own run creators
    skip quietly instead of logging an error every cycle.
    """


def refuse_configure_on_locked_workspace(workspace, *, is_configure: bool) -> None:
    """Refuse a configure asked for on a manually locked workspace (#1975).

    The padlock's operator-facing meaning is "nothing touches this workspace",
    and a configure changes real hosts -- at least as consequential as the
    state write the lock already stops. The costs are asymmetric, which is what
    settled it: over-refusing means an operator unlocks, configures and
    re-locks, while under-refusing means a fleet changes while somebody
    believed the workspace frozen, which would discredit the padlock for every
    other use of it.

    **This is not the only thing standing between a lock and a running
    playbook, and saying otherwise would overstate it.** `claim_next_run`'s
    gate already refuses to START a `queued` run -- a plan or a standalone
    configure alike -- whose workspace is locked, so a configure created here
    would park rather than execute. What this adds is that the caller is told
    NOW, at the point of asking, instead of being handed a run that silently
    never starts; and because `create_run` is the one `Run` constructor on the
    live path, no caller has to restate the rule to get it.

    A force flag was considered and declined (2026-10-27): it would have to
    reach the API, the SDK, the provider, MCP and the UI, and a force that
    exists gets used routinely, which is how it stops being deliberate.

    Only a configure is refused. A plan or apply stays queued behind the lock
    rather than being rejected, which is the right shape for work an operator
    can simply wait out -- and changing that would be a behaviour change for
    every Terraform workspace, which this issue did not ask for.
    """
    if is_configure and workspace.locked:
        raise WorkspaceLocked(
            "this workspace is locked, so it will not be configured — a configure "
            "changes real hosts, and the lock means nothing touches this workspace. "
            "Unlock it to configure."
        )


def require_configure_operation(workspace) -> None:
    """Refuse a configure on a workspace that does not declare one (#1974)."""
    if not workspace.configure_enabled:
        raise ConfigureNotEnabled(
            "this workspace declares no configure operation "
            "(configure-enabled is false), so it cannot run a playbook; "
            "set configure-enabled on the workspace to allow it"
        )


def require_run_operations(workspace, *, is_configure: bool, configure_after_apply: bool) -> None:
    """Refuse a run the workspace's declaration excludes -- whatever kind it is.

    **The one place the declaration is enforced, and the only caller is
    `run_service.create_run`** (#2116, #1974). That is the only `Run`
    constructor on the live path, so one call there cannot be bypassed and no
    caller has to remember the rule. What a caller chooses is only how to
    react: a run somebody asked for becomes a 4xx naming the column, and a run
    the platform decided on its own catches and skips -- see
    `require_plan_apply_operation` for why those are the two reactions.

    It dispatches on the kind because a workspace may declare either operation
    or both, and the check has to be the one that matches:

    * a plan/apply run needs `plan_apply_enabled`;
    * a STANDALONE configure needs `configure_enabled` **and nothing else** --
      which is the whole point of a configure-only workspace, and what a single
      unconditional `require_plan_apply_operation` got wrong: it refused every
      configure on exactly the workspaces that exist to run them;
    * a COMPOSITE needs **both**, because it is an apply and a configure on one
      run, and either declaration missing means half of it cannot happen.

    The plan/apply half is checked first on a composite, so a workspace with
    neither operation reports the plan/apply refusal rather than the configure
    one. Both are true and the order only decides which is said; the
    plan/apply half is the one an operator is likelier to have meant.
    """
    if is_configure and not configure_after_apply:
        require_configure_operation(workspace)
        return
    if is_configure:
        # A composite: an apply AND a configure on one run, so both halves have
        # to be declared.
        require_plan_apply_operation(workspace)
        require_configure_operation(workspace)
        return
    # An ordinary run, which now has two ways to have something to do (#2939):
    # plan/apply, or the Helm compare/deploy pair. A workspace declaring only
    # `helm_enabled` would otherwise be refused every run it exists to make --
    # the same defect `require_plan_apply_operation` on its own once had for
    # configure-only workspaces, one capability along.
    #
    # The plan/apply refusal is still what SPEAKS when neither is declared,
    # because it names the column an operator is likelier to have meant.
    if not getattr(workspace, "helm_enabled", False):
        require_plan_apply_operation(workspace)


def _validate_path_list(raw: object, field: str, cap: int) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(f"{field} must be a list of strings")
    if len(raw) > cap:
        raise ValueError(f"{field}: maximum {cap} entries")
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError(f"{field} entries must be strings")
        if not entry:
            raise ValueError(f"{field} entries must be non-empty")
        out.append(_check_relative_path(entry, field))
    return out


def validate_inventory_paths(raw: object) -> list[str]:
    """Inventory sources, in order. **The order is precedence.**

    Each entry may name a file as well as a directory, so nothing here checks
    for one or the other: ansible's own documented layout puts `production` and
    `staging` side by side as files, and pointing at the containing directory
    instead merges them.
    """
    if raw is None:
        return []
    return _validate_path_list(raw, "inventory-paths", MAX_INVENTORY_PATHS)


def validate_playbooks(raw: object) -> list[str]:
    """The playbooks this workspace may run, or `[]` for no restriction (#2527).

    An ALLOW-LIST, and the empty list is the open state rather than the closed
    one. That direction is forced: every workspace that exists today has no
    list, and reading absence as "no playbook may run" would stop every
    configure on the deployment at the moment of upgrade. So the field is
    opt-in, and `[]` keeps today's free-text behaviour exactly.

    Each entry is a repo-relative path under `config_directory`, validated the
    same way `inventory_paths` entries are -- `inventory_paths` is itself
    resolved under the config directory, measured, so the two agree about what
    a path in this workspace means.

    **Stored byte for byte, with duplicates refused rather than collapsed.**
    The whole module refuses instead of normalising, for the reason its own
    header gives: a Terraform provider writes the server's response back into
    state, so a list that comes back shorter or re-ordered fails the apply as
    an inconsistent result. A duplicate is therefore a 422 naming the entry --
    which also tells the operator what they wrote twice, where silently
    de-duplicating would leave them reading a list that does not match their
    configuration.
    """
    if raw is None:
        return []
    paths = _validate_path_list(raw, "playbooks", MAX_PLAYBOOKS)
    seen: set[str] = set()
    for entry in paths:
        if entry in seen:
            raise ValueError(f"playbooks: {entry!r} appears more than once")
        seen.add(entry)
    return paths


def reconcile_playbooks(
    *, sent_playbooks: object | None, stored_playbooks: object, sent_default: object | None
) -> list[str]:
    """Validate `playbooks` and its relationship with `default_playbook` (#2527).

    Returns the list the write should store. The caller has already resolved
    `default_playbook` for this write (sent, or the stored value if the caller
    said nothing about it) and passes it as `sent_default`.

    Two rules, and both are about the pair rather than either field:

    * a non-empty list must CONTAIN the default, because a bare Configure runs
      the default and a default outside the list would be refused at run
      creation -- a workspace whose own button cannot be pressed;
    * a non-empty list needs a default at all, for the same reason.

    **Checked only when the caller touched one of the two.** A PATCH that sets
    something unrelated must not be refused over a pair it never mentioned:
    that is the `reconcile_default_run_kind` lesson, where re-validating a
    stored value wedged a lagging client against a field its schema did not
    have. There is no orphan case to drop here -- the only writes that can set
    either field are checked -- so a contradiction is always one the caller
    just created, and refusing names both halves.
    """
    if sent_playbooks is None and sent_default is None:
        # Neither touched. Return what is stored, unvalidated: see above.
        return list(stored_playbooks or [])
    playbooks = (
        validate_playbooks(sent_playbooks)
        if sent_playbooks is not None
        else list(stored_playbooks or [])
    )
    if not playbooks:
        return playbooks
    default = sent_default if isinstance(sent_default, str) else ""
    if not default:
        raise ValueError(
            "playbooks: a workspace that allow-lists playbooks needs a "
            "default-playbook, because a configure with no playbook option runs "
            "the default. Set default-playbook to one of "
            + ", ".join(repr(p) for p in playbooks)
            + ", or clear playbooks to allow any playbook"
        )
    if default not in playbooks:
        raise ValueError(
            f"default-playbook {default!r} is not in playbooks. Allowed: "
            + ", ".join(repr(p) for p in playbooks)
        )
    return playbooks


class PlaybookNotAllowed(ValueError):
    """A configure named a playbook the workspace does not allow-list (#2527).

    A `ValueError` subclass for the reason `PlanApplyNotEnabled` gives: a bare
    `except ValueError` still catches it, and a router can answer 422 without
    swallowing unrelated failures.
    """


def require_allowed_playbook(workspace, *, is_configure: bool, playbook: str) -> None:
    """Refuse a configure whose playbook is outside the workspace's list (#2527).

    The enforcement twin of `reconcile_playbooks`, in the same relationship as
    `require_plan_apply_operation` is to `validate_operations`: one refuses the
    workspace write, this refuses the RUN. Called from `run_service.create_run`
    and nowhere else -- the only `Run` constructor on the live path, so no
    caller has to remember the rule and none can route around it.

    The EFFECTIVE playbook is what is checked -- the run's own, falling back to
    the workspace default -- rather than the run's attribute alone. A bare
    Configure sends nothing and runs the default, so checking the attribute
    would leave the one path everybody takes unchecked. In practice the default
    always passes, because `reconcile_playbooks` refuses a write that would
    leave it outside the list; checking it anyway costs nothing and means this
    function states the rule rather than relying on the other one.

    An empty list is no restriction, so this is a no-op on every workspace that
    has not opted in -- which is all of them until somebody writes a list.
    """
    if not is_configure:
        return
    allowed = list(getattr(workspace, "playbooks", None) or [])
    if not allowed:
        return
    effective = playbook or (getattr(workspace, "default_playbook", "") or "")
    if effective in allowed:
        return
    raise PlaybookNotAllowed(
        f"playbook {effective!r} is not allowed on this workspace. Allowed: "
        + ", ".join(repr(p) for p in allowed)
    )


def validate_ansible_run_default(raw: object, field: str) -> str:
    """`default_playbook` / `default_limit`: a plain string, length-capped.

    Stored byte for byte. A `--limit` pattern is ansible's own syntax -- `:`,
    `!`, `&`, `~` and wildcards are all meaningful in it -- so there is no
    format rule to impose here beyond the column's width, and guessing at one
    would refuse patterns ansible accepts.
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{field} must be a string")
    if len(raw) > MAX_ANSIBLE_PATH_LEN:
        raise ValueError(f"{field}: maximum {MAX_ANSIBLE_PATH_LEN} characters")
    return raw


def validate_hard_limit(raw: object) -> str:
    """`hard_limit`: a plain string like the pair above, and AT MOST ONE bare term.

    That is the only part of #2451 that constrains what an operator may write,
    so it is worth the measurement that produced it. Against ansible-core
    2.18.3 a `--limit` pattern resolves as

        (union of the bare terms) INTERSECT (every `&` term)
                                  MINUS (union of the `!` terms)

    -- a partition by operator, order-independent. So appending the ceiling's
    terms to a run's pattern, each keeping its operator and a bare one becoming
    `&`, is EXACT for a run limit of any shape: bare, unioning, excluding,
    already intersecting, or wildcarded. Verified across all of those; none
    admitted a host outside the ceiling.

    **Two bare terms cannot be expressed, which is the whole of the rule.** A
    ceiling of `canary:prod` means "in canary OR in prod", and `&` ANDs:
    `:&canary:&prod` resolves to no hosts at all (measured). Writing it as
    `:&canary:prod` instead makes `prod` a bare term, i.e. an INCLUDE -- and
    measured, a run asking for `h4` under that ceiling configures `h2`, a host
    the run never named. It never escapes the ceiling, which is why this is a
    422 rather than an advisory, but a run touching a host nobody asked for is
    not a behaviour to ship. An operator wanting a ceiling over two groups
    makes a parent group of them in their own inventory, which is ansible's own
    answer to the same question.

    Everything else is admitted, and deliberately so -- the shapes that compose
    exactly are more than the obvious one:

    * `canary` -- one group or host pattern. The common case.
    * `web*`, `~web\\..*` -- wildcards and regex are single terms.
    * `!prod` -- "no run may touch production", which is the most valuable
      ceiling there is and has no bare term at all. Measured: a pattern whose
      includes are empty reads as `all`, so the ceiling alone still means
      every host but prod.
    * `all:!prod` -- the same thing written out, one bare term plus an
      exclusion.
    * `canary:!h1` -- a group with a hole in it.
    """
    value = validate_ansible_run_default(raw, "hard-limit")
    if not value:
        return value
    if value != value.strip():
        raise ValueError("hard-limit: leading or trailing whitespace is not allowed")
    if any(c.isspace() for c in value):
        raise ValueError("hard-limit: whitespace is not allowed inside a pattern")

    from terrapod.engines.terraform import ceiling_terms

    terms = ceiling_terms(value)
    if not terms:
        # Separators only (`:`, `,,`). Not empty -- it got past the guard above
        # -- so refusing beats storing a pattern that resolves to nothing.
        raise ValueError("hard-limit: a pattern of separators alone is not a limit")
    bare = [t for t in terms if t[0] not in "&!"]
    if len(bare) > 1:
        raise ValueError(
            "hard-limit may name at most one group or host pattern, so "
            + " and ".join(repr(t) for t in bare)
            + " cannot both appear -- ansible has no way to say "
            '"either of these" in a limit, so make a parent group of them in '
            "your inventory and name that instead"
        )
    if any(len(t) == 1 for t in terms):
        raise ValueError("hard-limit: '&' and '!' need a pattern after them")
    return value


def validate_trigger_prefixes(raw: object) -> list[str]:
    """Each entry is normalised like a working directory; at most 20."""
    if not isinstance(raw, list):
        raise ValueError("trigger-prefixes must be a list of strings")
    if len(raw) > MAX_TRIGGER_PREFIXES:
        raise ValueError(f"trigger-prefixes: maximum {MAX_TRIGGER_PREFIXES} entries")
    result: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError("trigger-prefixes entries must be strings")
        v = sanitize_working_directory(entry)
        if not v:
            raise ValueError("trigger-prefixes entries must be non-empty")
        result.append(v)
    return result


def validate_drift_ignore_rules(raw: object) -> list[str]:
    """Glob-aware address-plus-attribute-path strings (#482).

    The character set is deliberately narrow, and the length cap is what keeps
    a legitimate deep path expressible without allowing unbounded growth.
    """
    if not isinstance(raw, list):
        raise ValueError("drift-ignore-rules must be a list of strings")
    if len(raw) > MAX_DRIFT_IGNORE_RULES:
        raise ValueError(f"drift-ignore-rules: maximum {MAX_DRIFT_IGNORE_RULES} entries")
    result: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError("drift-ignore-rules entries must be strings")
        v = entry.strip()
        if not v:
            raise ValueError("drift-ignore-rules entries must be non-empty")
        if len(v) > MAX_DRIFT_IGNORE_RULE_LENGTH:
            raise ValueError(
                f"drift-ignore-rules entries must be ≤ {MAX_DRIFT_IGNORE_RULE_LENGTH} characters"
            )
        if not _DRIFT_IGNORE_RULE_RE.match(v):
            raise ValueError(
                "drift-ignore-rules entries may only contain letters, digits, "
                "underscores, hyphens, dots, brackets, asterisks, and double quotes"
            )
        result.append(v)
    return result


def validate_plan_expiry_seconds(raw: object) -> int | None:
    """A plan-expiry TTL (#646). None / 0 disables it and stores NULL."""
    if raw is None:
        return None
    try:
        seconds = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("plan-expiry-seconds must be an integer") from None
    if seconds < 0:
        raise ValueError("plan-expiry-seconds must not be negative")
    return seconds or None


def clamp_drift_interval(raw: object) -> int:
    """Clamp to the deployment's configured minimum."""
    from terrapod.config import settings

    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("drift-detection-interval-seconds must be an integer") from None
    return max(value, settings.drift_detection.min_workspace_interval_seconds)


def validate_terragrunt_version(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("terragrunt-version must be a non-empty string")
    cleaned = raw.strip()
    # The column is String(50). Without this the over-long case is a DataError
    # at commit -- a 500 -- rather than the 422 this validator exists to give.
    if len(cleaned) > 50:
        raise ValueError("terragrunt-version must be 50 characters or fewer")
    return cleaned


def validate_slack_channel(raw: object) -> str:
    """The channel this workspace posts to. **Empty means INHERIT** the
    deployment default (#2885), not silence -- `slack-enabled=false` is silence.

    Refuses rather than normalises (#2924). It used to `.strip()[:128]`, and the
    attribute is read back by `terrapod_workspace`, so a configured
    `" #ops "` planned as itself, applied, read back `"#ops"` and failed every
    apply with "Provider produced inconsistent result after apply". The
    truncation was worse: a name over the cap was silently stored as a DIFFERENT
    channel, so the workspace posted somewhere nobody asked for -- or nowhere --
    and the API reported success. An altered notification target is worse than a
    refused one.
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("slack-channel must be a string")
    if raw != raw.strip():
        raise ValueError(
            "slack-channel must not have leading or trailing whitespace "
            f"(got {raw!r}). A Slack channel name contains no spaces."
        )
    if len(raw) > MAX_SLACK_CHANNEL:
        raise ValueError(
            f"slack-channel must be at most {MAX_SLACK_CHANNEL} characters "
            f"(got {len(raw)}). Storing a truncated name would point this "
            "workspace at a different channel."
        )
    return raw


def validate_slack_triggers(raw: object) -> list[str] | None:
    """Which run events reach the channel (#2865).

    `None` inherits `slack.default_triggers`; `[]` is an explicit "post
    nothing". Both are meaningful, which is why this column is nullable where
    `slack_channel` carries its inherit marker in-band -- `[]` is a real thing to
    say about a list and so cannot double as "unset" (the
    `effective_configure_parallelism` reasoning).
    """
    from terrapod.config import SLACK_TRIGGERS

    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        raise ValueError("slack-triggers must be a list of strings")
    unknown = sorted(set(raw) - SLACK_TRIGGERS)
    if unknown:
        raise ValueError(
            f"slack-triggers: unknown trigger(s) {unknown}. Valid: {sorted(SLACK_TRIGGERS)}"
        )
    deduped: list[str] = []
    for t in raw:
        if t not in deduped:
            deduped.append(t)
    return deduped


def effective_slack_channel(
    *, slack_channel: str | None, slack_enabled: bool, default_channel: str
) -> str:
    """The channel a workspace actually posts to; empty means it posts nothing.

    The ONE producer -- the handler and the approval-backfill sweep both decide
    this, and two sites deciding it is how a workspace comes to be swept for a
    channel it will not post to.

    Order matters: the switch is checked FIRST, so turning a workspace off is not
    something a deployment default can override. An operator who silences one
    workspace has said something more specific than the default, and a default
    that could re-enable it would make the switch advisory.
    """
    if not slack_enabled:
        return ""
    return (slack_channel or "").strip() or (default_channel or "").strip()


def effective_slack_triggers(
    *, slack_triggers: list[str] | None, default_triggers: list[str] | None
) -> frozenset[str]:
    """The run events a workspace posts. Resolved against the same two-level
    fallback as the channel, with "unset at both levels" meaning ALL of them --
    which is what every workspace did before either setting existed, so adding
    them changed nothing.
    """
    from terrapod.config import SLACK_TRIGGERS

    if slack_triggers is not None:
        return frozenset(slack_triggers)
    if default_triggers is not None:
        return frozenset(default_triggers)
    return SLACK_TRIGGERS


def resolve_slack(entity) -> tuple[str, frozenset[str]]:
    """`(channel, triggers)` for a workspace or an autodiscovery rule.

    Resolved together because every caller needs both and they read the same
    config block; resolving them apart is two chances to consult a stale one.
    """
    from terrapod.config import settings

    slack = settings.slack
    return (
        effective_slack_channel(
            slack_channel=getattr(entity, "slack_channel", ""),
            slack_enabled=getattr(entity, "slack_enabled", True),
            default_channel=slack.default_channel,
        ),
        effective_slack_triggers(
            slack_triggers=getattr(entity, "slack_triggers", None),
            default_triggers=slack.default_triggers,
        ),
    )


def validate_bool(raw: object, field: str) -> bool:
    """Type-check rather than coerce.

    `bool("false")` is True, so a JSON string sails through as an enable AND
    writes the string itself into a Boolean column. A caller who typed the
    value wrong gets told, instead of getting the opposite of what they asked
    for (#1301).
    """
    if not isinstance(raw, bool):
        raise ValueError(f"{field} must be true or false, not a string or number")
    return raw


#: Two dimensions now that one token is minted per target, and both want a
#: bound. The target cap limits how many tokens a single run mints — each is an
#: HTTP round trip and a file on disk — and the per-target cap is where the
#: original reasoning lands: a token carrying several audiences is replayable
#: between those targets, so a deployment that allowed unlimited audiences on
#: one target would allow exactly the thing per-target minting exists to stop.
MAX_OIDC_TARGETS = 10
MAX_OIDC_AUDIENCES_PER_TARGET = 10
MAX_OIDC_AUDIENCE_LEN = 255
MAX_OIDC_TARGET_LEN = 128


def validate_oidc_audiences(raw: object) -> dict[str, list[str]]:
    """The workspace's cloud-identity audience OVERRIDE (#1901).

    A map of provider name to that provider's audiences — `aws`, `vault`, or
    `provider.alias` for one aliased configuration (`vault.eu`). One token is
    minted per key, carrying only that key's audiences, because a token
    audienced for two targets is replayable between them and AWS refuses a
    multi-valued `aud` outright.

    **An empty map is valid and is the common case.** It does not mean "mints
    nothing": this is an override *over* the deployment catalogue in
    `api.config.auth.oidc_issuer.audiences`, so an empty map means "take the
    catalogue as it stands". A workspace mints nothing only when the resolved
    merge is empty, and then its runs authenticate with the agent pool's own
    identity exactly as before.

    **An explicitly empty list for a key is REFUSED**, because it has no
    meaning. Removing a key falls back to the catalogue — that is the defined
    way to stop overriding — so an empty list is neither an override nor a
    removal, and accepting it would let an operator believe they had suppressed
    a target when they had not.

    **Stored byte-for-byte after rejecting the unacceptable, never normalised.**
    The Terraform provider writes the server's response back into state, so
    lower-casing or trimming here would make every plan disagree with its own
    apply ("Provider produced inconsistent result after apply") — the defect
    that bit `terrapod_vcs_connection` in v1.9.0. An audience is an opaque
    string the federation target chose; there is nothing to canonicalise even
    if it were safe to.

    Deliberately NOT validated: whether an audience suits the provider it is
    keyed under. Any provider may be mapped to any audience — the cloud-side
    trust policy is the gate, and Terrapod holds no per-cloud knowledge. Nor is
    the same audience under two keys refused: it may be two Vault instances that
    genuinely share a `bound_audiences`, and we cannot tell that from a replay.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            "oidc-audiences must be an object mapping a provider name to its audiences, "
            'e.g. {"aws": ["sts.amazonaws.com"]}'
        )
    if len(raw) > MAX_OIDC_TARGETS:
        raise ValueError(f"oidc-audiences accepts at most {MAX_OIDC_TARGETS} providers")

    out: dict[str, list[str]] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError("every oidc-audiences key must be a provider name")
        if not key.strip():
            raise ValueError("oidc-audiences provider names cannot be blank")
        if len(key) > MAX_OIDC_TARGET_LEN:
            raise ValueError(
                f"oidc-audiences provider names must be {MAX_OIDC_TARGET_LEN} characters or fewer"
            )
        # Conservative rather than a grammar: a provider name is whatever the
        # configuration calls it, so inventing a pattern risks refusing a
        # legitimate key. These three catch the mistakes without guessing —
        # whitespace is never part of a provider name, and `provider.alias` has
        # exactly one dot, so a second is a typo rather than a deeper namespace.
        if any(c.isspace() for c in key):
            raise ValueError(f"oidc-audiences provider name {key!r} cannot contain whitespace")
        if key.count(".") > 1:
            raise ValueError(
                f"oidc-audiences provider name {key!r} has more than one '.' — the form is "
                "'provider' or 'provider.alias'"
            )
        if key.startswith(".") or key.endswith("."):
            raise ValueError(f"oidc-audiences provider name {key!r} cannot start or end with '.'")
        # The one place the conservative-not-a-grammar stance above does not
        # hold: this key becomes a DIRECTORY NAME under the runner's token dir.
        unsafe = unsafe_target_reason(key)
        if unsafe:
            raise ValueError(f"oidc-audiences provider name {key!r} {unsafe}")

        if not isinstance(value, list):
            raise ValueError(f"oidc-audiences[{key!r}] must be a list of audience strings")
        if not value:
            raise ValueError(
                f"oidc-audiences[{key!r}] cannot be an empty list — remove the key instead, "
                "which falls back to the deployment's configured audiences for that provider"
            )
        if len(value) > MAX_OIDC_AUDIENCES_PER_TARGET:
            raise ValueError(
                f"oidc-audiences[{key!r}] accepts at most {MAX_OIDC_AUDIENCES_PER_TARGET} audiences"
            )

        entries: list[str] = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError(f"every oidc-audiences[{key!r}] entry must be a string")
            if not entry.strip():
                # Refused rather than dropped. A blank entry is a mistake, and a
                # silently-dropped one means an operator who believes they
                # granted an audience did not.
                raise ValueError(f"oidc-audiences[{key!r}] entries cannot be blank")
            if len(entry) > MAX_OIDC_AUDIENCE_LEN:
                raise ValueError(
                    f"oidc-audiences[{key!r}] entries must be "
                    f"{MAX_OIDC_AUDIENCE_LEN} characters or fewer"
                )
            if entry in entries:
                raise ValueError(f"oidc-audiences[{key!r}] contains {entry!r} twice")
            entries.append(entry)
        out[key] = entries
    return out


def set_auto_configure_enabled(ws, value: bool) -> None:  # type: ignore[no-untyped-def]
    """Set the auto-configure trigger and, when it goes OFF, forget the baseline.

    `inventory_auto_configure`'s adopt-don't-fire guard keys on a NULL stamp
    meaning "never observed", so that turning the trigger on for a fleet that
    already has hosts adopts the current inventory instead of configuring
    everything. Nothing cleared the stamp when the trigger was turned off, so

        on -> off -> the inventory moves while off -> on again

    left a stale non-NULL baseline, and the next cycle read the difference as a
    change nobody had acted on and queued a run. Its blast radius is the
    workspace's `default-limit`, which `docs/ansible-configure.md` titles "empty
    means everything", and `auto-configure-enabled` is settable across a fleet in
    one bulk call -- so the whole estate was reachable from one request.

    `docs/ansible-configure.md` promises that switching the flag on for a fleet
    that already has hosts is safe. That was true only for a FIRST-EVER enable;
    this is what makes it true for a re-enable too, which is what the sentence an
    operator acts on actually says.

    One producer, because the flag has two update paths (the single-workspace
    PATCH and the bulk update) and a rule written twice is a rule that drifts.
    Create and restore need nothing: both build a new row whose stamp is already
    NULL, so they adopt.
    """
    ws.auto_configure_enabled = value
    if not value:
        ws.auto_configure_inventory_stamp = None


def set_scheduled_configure_enabled(ws, value: bool) -> None:  # type: ignore[no-untyped-def]
    """Set the cron trigger and, when it goes ON, stamp the baseline.

    `is_due` falls back to `created_at` when `scheduled_configure_last_at` is
    NULL, so without the stamp, enabling "02:00 daily" at 14:00 computes the
    next occurrence from a date long past and the workspace is due immediately.
    The reconciler runs every 60 seconds, so "immediately" is not a figure of
    speech.

    One producer, because the flag has three update paths -- the
    single-workspace PATCH, the bulk update, and the autodiscovery materialiser
    -- and the bulk one is how a hundred workspaces are reached in a single
    request. It had the plain `setattr` and therefore fired a configure across
    the whole match set, which is the same shape, the same surface and the same
    blast radius as `set_auto_configure_enabled` above; that one was already
    special-cased in the bulk apply loop and this one was not.

    Create and the materialiser need nothing from the ON branch -- they build a
    row whose flag was never off, and the materialiser stamps its own baseline
    at the point it decides the schedule -- but they may call this safely.
    """
    was_on = ws.scheduled_configure_enabled
    ws.scheduled_configure_enabled = value
    if value and not was_on:
        ws.scheduled_configure_last_at = now_utc()
