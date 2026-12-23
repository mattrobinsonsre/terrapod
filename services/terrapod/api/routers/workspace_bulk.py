"""Bulk workspace operations (#318) — Terrapod-native admin surface.

Two endpoints:
  POST /api/terrapod/v1/workspaces/actions/search
       — server-side workspace selection (the canonical structured filter).
  POST /api/terrapod/v1/workspaces/actions/bulk-update
       — apply a settings/run-task/notification change across every
         matched workspace in a single all-or-nothing transaction.

Hard guarantees:
  * Validation happens ONCE up front — an invalid `update` returns 422
    with zero mutation.
  * All-or-nothing: the whole batch commits, or nothing does. `dry_run`
    runs the exact same code path and `rollback()`s instead of
    `commit()`, so the preview is provably what apply would do.
  * Bulk-update triggers NO runs — it is a pure config write; the change
    lands on each workspace's next normal run.
  * Reversible by construction (it only writes settings rows); operators
    are trusted to choose the match set (explicit `all: true` allowed).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser, effective_platform_roles, require_admin
from terrapod.api.labels import validate_labels
from terrapod.auth import capabilities as cap
from terrapod.auth.capabilities import has_capability
from terrapod.db.models import (
    AgentPool,
    AuditLog,
    NotificationConfiguration,
    RunTask,
    Workspace,
    generate_uuid7,
)
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services import pool_set, run_service, workspace_settings
from terrapod.services.capability_resolver import resolve_capabilities
from terrapod.services.notification_service import VALID_TRIGGERS
from terrapod.services.parallelism import validate_configure_parallelism, validate_parallelism
from terrapod.services.run_task_service import VALID_ENFORCEMENT_LEVELS, VALID_STAGES
from terrapod.services.workspace_search_service import (
    ExclusionReport,
    WorkspaceFilter,
    WorkspaceFilterError,
    build_workspace_query,
    exclusion_report,
    parse_filter,
)

router = APIRouter(tags=["workspace-bulk"])
logger = get_logger(__name__)

_VALID_BACKENDS = frozenset({"terraform", "tofu"})
_VALID_MODES = frozenset({"local", "agent"})
_VALID_DEST_TYPES = frozenset({"generic", "slack", "email"})

# Workspace column fields the bulk update may set, mapped to their ORM attr.
_FIELD_MAP: dict[str, str] = {
    "engine-version": "engine_version",
    "execution-backend": "execution_backend",
    "execution-mode": "execution_mode",
    # NOTE: neither the agent-pool attributes nor the auto-apply pair are here.
    # The pool attributes write two columns from one input key, and `auto-apply`
    # and `auto-apply-mode` are two spellings of ONE column (#2503) — each is
    # validated separately (_validate_pool_set / _validate_auto_apply below).
    "parallelism": "parallelism",
    "configure-parallelism": "configure_parallelism",
    "ansible-version": "ansible_version",
    "ansible-execution-environment": "ansible_execution_environment",
    "ansible-collections": "ansible_collections",
    # Which operations a workspace has (#1966). Fleet-settable on purpose:
    # turning configure on across a matched set is the operation an operator
    # adopting Ansible actually performs, and doing it one workspace at a time
    # is what bulk update exists to avoid.
    "plan-apply-enabled": "plan_apply_enabled",
    "configure-enabled": "configure_enabled",
    "helm-enabled": "helm_enabled",
    # Which run kind is the primary button (#2479). Bulk-settable because the
    # case it exists for IS a fleet: workspaces whose Terraform half only
    # maintains an Ansible inventory want Configure as their everyday action,
    # and there is rarely one of them.
    "default-run-kind": "default_run_kind",
    # How a configure STARTS (#1974). Bulk-settable for the same reason the
    # pair above is: adopting Ansible across a fleet means turning the trigger
    # on for the workspaces that should have it, and doing that one at a time
    # is what this surface exists to avoid.
    "auto-configure-enabled": "auto_configure_enabled",
    "configure-all-hosts": "configure_all_hosts",
    "ssh-host-key-policy": "ssh_host_key_policy",
    "dynamic-inventory-enabled": "dynamic_inventory_enabled",
    "inventory-scripts-enabled": "inventory_scripts_enabled",
    "configure-after-apply": "configure_after_apply",
    # The Ansible roots and run defaults (#1929). `config-directory` is an
    # ordinary path, `""` meaning the configuration version's root.
    "config-directory": "config_directory",
    "inventory-paths": "inventory_paths",
    "default-playbook": "default_playbook",
    # The allow-list over the `playbook` run option (#2527). The FORMAT rule is
    # below; the cross-field half -- a non-empty list must contain the
    # workspace's default -- is over the merge with each matched row, so it is
    # in `_reject_a_playbook_list_without_its_default`.
    "playbooks": "playbooks",
    "default-limit": "default_limit",
    "hard-limit": "hard_limit",
    "resource-cpu": "resource_cpu",
    "resource-memory": "resource_memory",
    # The Ansible execution environment's own pair (#2154). Separate from the
    # orchestrator's above because the two containers do different work, so one
    # pair cannot size both.
    "ee-resource-cpu": "ee_resource_cpu",
    "ee-resource-memory": "ee_resource_memory",
    # Per-workspace cloud identity (#1901). An ordinary mapped field: one input
    # key, one column, and the same validator the single-workspace API uses.
    "oidc-audiences": "oidc_audiences",
    "var-files": "var_files",
    "labels": "labels",
    # Security scanning (#1036) and the AI plan summary (#401), added here by
    # #1763. Both shipped settable on the workspace API and the provider and
    # nowhere else, so there was no apply-to-existing path for either — which
    # for a fleet is the same as not having the setting.
    #
    # `security-scan-enforcement` is deliberately NOT in this map: its rule
    # depends on the workspace's engine, which a homogeneous payload does not
    # know. It is validated against the matched set instead, by
    # `_reject_scan_enforcement_on_unscannable_engines` below.
    "security-scan-engine": "security_scan_engine",
    "security-scan-severity-threshold": "security_scan_severity_threshold",
    "security-scan-skip-rules": "security_scan_skip_rules",
    "ai-summary-mode": "ai_summary_mode",
    "ai-policy-mode": "ai_policy_mode",
    "ai-summary-context": "ai_summary_context",
    # The remaining per-workspace settings (#1763). These were settable on the
    # workspace API and nowhere else either; they are listed separately only
    # because they arrived in a second pass.
    "terragrunt-enabled": "terragrunt_enabled",
    "terragrunt-version": "terragrunt_version",
    "trigger-prefixes": "trigger_prefixes",
    "auto-merge": "auto_merge",
    "auto-merge-strategy": "auto_merge_strategy",
    "plan-expiry-seconds": "plan_expiry_seconds",
    "drift-detection-enabled": "drift_detection_enabled",
    "drift-detection-interval-seconds": "drift_detection_interval_seconds",
    "drift-ignore-rules": "drift_ignore_rules",
    # Scheduled configure (#2538). `scheduled_configure_last_at` is deliberately
    # absent -- it is when the schedule last fired, which is a result rather than
    # a setting, and is listed in the parity gate's NEVER_BULK_SETTABLE.
    "scheduled-configure-enabled": "scheduled_configure_enabled",
    "scheduled-configure-cron": "scheduled_configure_cron",
    "scheduled-configure-timezone": "scheduled_configure_timezone",
    "slack-channel": "slack_channel",
    "slack-triggers": "slack_triggers",
    "slack-enabled": "slack_enabled",
    "debug-mode": "debug_mode",
    "allow-fork-pr-plans": "allow_fork_pr_plans",
}

#: Payload keys that write a workspace column but cannot live in `_FIELD_MAP`,
#: because each needs something the homogeneous payload does not carry (a
#: second column, or the workspace's own engine). Named so the parity gate can
#: tell "handled elsewhere" from "forgotten".
_FIELDS_HANDLED_SEPARATELY: dict[str, str] = {
    "agent-pool-id": "agent_pool_id",
    "agent-pool-ids": "agent_pool_ids",
    "auto-apply-mode": "auto_apply_mode",
    # The superseded spelling of the line above, kept as an INPUT so a caller
    # written against the compatibility surface is not refused here while being
    # accepted on the single-workspace PATCH (#2503). It writes the same column.
    "auto-apply": "auto_apply_mode",
    # Each of these three needs something the homogeneous payload does not
    # carry -- the workspace's engine, its VCS connection, or its auto-apply
    # state -- so each is judged against the matched set instead.
    "security-scan-enforcement": "security_scan_enforcement",
    "vcs-workflow": "vcs_workflow",
    "pulumi-bind-plan": "pulumi_bind_plan",
}


def _normalise_version_key(update: dict[str, Any]) -> dict[str, Any]:
    """Accept `terraform-version` as a synonym for `engine-version` (#1559).

    Normalising once, up front, rather than putting both spellings in
    `_FIELD_MAP`: the map is iterated in insertion order and each key assigns
    the same column, so two entries would make "which one wins" a property of
    how the dict happens to be written. The canonical spelling wins here
    explicitly, and a caller sending only the older one is unaffected.
    """
    if "terraform-version" not in update:
        return update
    normalised = {k: v for k, v in update.items() if k != "terraform-version"}
    normalised.setdefault("engine-version", update["terraform-version"])
    return normalised


def _ws_summary(ws: Workspace) -> dict[str, Any]:
    return {
        "id": f"ws-{ws.id}",
        "name": ws.name,
        "execution-mode": ws.execution_mode,
        "execution-backend": ws.execution_backend,
        "engine-version": ws.engine_version,
        "terraform-version": ws.engine_version,
        "agent-pool-id": (
            f"apool-{_pools[0]}" if (_pools := pool_set.workspace_pool_ids(ws)) else None
        ),
        "agent-pool-ids": [f"apool-{p}" for p in pool_set.workspace_pool_ids(ws)],
        "labels": ws.labels or {},
    }


def validate_run_task_specs(items: Any) -> list[dict]:
    if not isinstance(items, list):
        raise HTTPException(status_code=422, detail="run-tasks must be a list")
    out: list[dict] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise HTTPException(status_code=422, detail=f"run-tasks[{i}] must be an object")
        name = str(it.get("name", "")).strip()
        url = str(it.get("url", "")).strip()
        if not name:
            raise HTTPException(status_code=422, detail=f"run-tasks[{i}].name is required")
        if not url:
            raise HTTPException(status_code=422, detail=f"run-tasks[{i}].url is required")
        stage = it.get("stage", "")
        if stage not in VALID_STAGES:
            raise HTTPException(
                status_code=422,
                detail=f"run-tasks[{i}].stage must be one of: {', '.join(sorted(VALID_STAGES))}",
            )
        enf = it.get("enforcement-level", "mandatory")
        if enf not in VALID_ENFORCEMENT_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"run-tasks[{i}].enforcement-level must be one of: "
                    f"{', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}"
                ),
            )
        out.append(
            {
                "name": name,
                "url": url,
                "hmac_key": (it.get("hmac-key") or None),
                "stage": stage,
                "enforcement_level": enf,
                "enabled": bool(it.get("enabled", True)),
            }
        )
    return out


def validate_notification_specs(items: Any) -> list[dict]:
    if not isinstance(items, list):
        raise HTTPException(status_code=422, detail="notification-configurations must be a list")
    out: list[dict] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise HTTPException(
                status_code=422,
                detail=f"notification-configurations[{i}] must be an object",
            )
        name = str(it.get("name", "")).strip()
        if not name:
            raise HTTPException(
                status_code=422,
                detail=f"notification-configurations[{i}].name is required",
            )
        dest = it.get("destination-type", "")
        if dest not in _VALID_DEST_TYPES:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"notification-configurations[{i}].destination-type must be one of: "
                    f"{', '.join(sorted(_VALID_DEST_TYPES))}"
                ),
            )
        triggers = it.get("triggers", [])
        if not isinstance(triggers, list):
            raise HTTPException(
                status_code=422,
                detail=f"notification-configurations[{i}].triggers must be a list",
            )
        bad = set(triggers) - VALID_TRIGGERS
        if bad:
            raise HTTPException(
                status_code=422,
                detail=f"notification-configurations[{i}] invalid triggers: {', '.join(sorted(bad))}",
            )
        out.append(
            {
                "name": name,
                "destination_type": dest,
                "url": str(it.get("url", "")),
                "token": (it.get("token") or None),
                "triggers": triggers,
                "email_addresses": it.get("email-addresses", []),
                "enabled": bool(it.get("enabled", True)),
            }
        )
    return out


# Sentinel key in the validated plan's `fields` map. The pool set is a
# relationship, not a column, so `_apply` routes it through
# `pool_set.set_workspace_pools` instead of setattr.
_POOL_SET_FIELD = "__agent_pool_set__"


async def _validate_pool_set(
    update: dict, db: AsyncSession, user: AuthenticatedUser
) -> dict[str, Any]:
    """Validate the requested agent-pool set, returning the columns to write.

    Mirrors the single-workspace rules (#1085): either `agent-pool-id` (one
    pool, replacing the whole set) or `agent-pool-ids` (the set), never both,
    and `pool:assign` on *every* pool named.
    """
    has_singular = "agent-pool-id" in update
    has_plural = "agent-pool-ids" in update
    if has_singular and has_plural:
        raise HTTPException(
            status_code=422,
            detail="Set either agent-pool-id or agent-pool-ids, not both",
        )
    if not has_singular and not has_plural:
        return {}

    if has_plural:
        raw = update.get("agent-pool-ids") or []
        if not isinstance(raw, list):
            raise HTTPException(status_code=422, detail="agent-pool-ids must be a list")
    else:
        singular = update.get("agent-pool-id")
        raw = [] if singular in (None, "") else [singular]

    requested = pool_set.normalise(raw)
    if len(requested) != len([r for r in raw if r]):
        raise HTTPException(status_code=422, detail="agent pool ids must be unique and valid")

    for pid in requested:
        pool = await db.get(AgentPool, pid)
        if pool is None:
            raise HTTPException(status_code=422, detail="agent-pool-id not found")
        # Assigning a pool requires the pool:assign capability (platform
        # admin bypass) — mirrors the single-workspace rule (#585).
        if "admin" not in effective_platform_roles(user):
            pool_caps = await resolve_capabilities(
                db,
                user.email,
                user.roles,
                pool.name,
                pool.labels or {},
                pool.owner_email,
                axis="pool",
            )
            if not has_capability(pool_caps, cap.POOL_ASSIGN):
                raise HTTPException(
                    status_code=403,
                    detail=f"write permission on agent pool '{pool.name}' is required",
                )

    # Not an ORM column — the caller applies it via pool_set.set_workspace_pools.
    return {_POOL_SET_FIELD: requested}


def _validate_auto_apply(update: dict[str, Any]) -> dict[str, Any]:
    """Resolve the auto-apply pair for a bulk update (#1274, #2503).

    Two input spellings, one column: `auto-apply-mode` is the setting and
    `auto-apply` is the boolean the compatibility surface still sends. Neither
    can go through `_FIELD_MAP`, which maps one key to one column verbatim.

    Mirrors the single-workspace API exactly: either key alone is fine, both
    together is a 422 rather than a guess.

    Reads `update` alone, like `_validate_scan_enforcement` and
    `_validate_context_dependent` beside it. It used to take the validated
    field map too, to read back the boolean `_FIELD_MAP` had written -- there
    is no such column now (#2503), and the value is read here from the request.
    """
    has_bool = "auto-apply" in update
    has_mode = "auto-apply-mode" in update
    if has_bool and has_mode:
        raise HTTPException(
            status_code=422,
            detail=(
                "Set either auto-apply or auto-apply-mode, not both — "
                "auto-apply-mode supersedes the boolean"
            ),
        )
    if has_mode:
        mode = update["auto-apply-mode"]
        if mode not in run_service.AUTO_APPLY_MODES:
            raise HTTPException(
                status_code=422,
                detail="auto-apply-mode must be one of: " + ", ".join(run_service.AUTO_APPLY_MODES),
            )
        return {"auto_apply_mode": mode}
    if has_bool:
        raw = update["auto-apply"]
        # Type-check rather than coerce (#1301). `bool("false")` is True, so a
        # JSON string sailed through as an ENABLE -- the caller got the opposite
        # of what they asked for, silently. This check used to sit in the
        # `_FIELD_MAP` loop, which stopped seeing the key when the column went
        # (#2503); it belongs with the code that now reads the value.
        if not isinstance(raw, bool):
            raise HTTPException(
                status_code=422,
                detail="auto-apply must be true or false, not a string or number",
            )
        # The boolean maps onto the flat modes, same as everywhere else. Read
        # from `update` rather than from the validated fields: the key is not in
        # `_FIELD_MAP`, so nothing has put it there (#2503).
        return {"auto_apply_mode": "always" if raw else "never"}
    return {}


#: Payload key -> a `services.workspace_settings` rule taking the raw value.
#: These are the settings whose rule is shared with the single-workspace PATCH
#: rather than restated here (#1763) — restating one is how the two surfaces
#: come to disagree about what is valid.
_SETTING_RULES: dict[str, Any] = {
    "security-scan-engine": workspace_settings.validate_scan_engine,
    "security-scan-severity-threshold": workspace_settings.validate_scan_severity_threshold,
    "security-scan-skip-rules": workspace_settings.validate_scan_skip_rules,
    "ai-summary-mode": workspace_settings.validate_ai_summary_mode,
    "ai-policy-mode": workspace_settings.validate_ai_policy_mode,
    "ai-summary-context": workspace_settings.validate_ai_summary_context,
    "terragrunt-version": workspace_settings.validate_terragrunt_version,
    "trigger-prefixes": workspace_settings.validate_trigger_prefixes,
    "auto-merge-strategy": workspace_settings.validate_auto_merge_strategy,
    "oidc-audiences": workspace_settings.validate_oidc_audiences,
    "ansible-version": workspace_settings.validate_ansible_version,
    # Through the shared dict rather than a bespoke `if key == ...` branch like
    # the sibling `parallelism` above: a branch both restates the rule and skips
    # this dict's 422 wrapper, and a key in `_FIELD_MAP` absent from here is
    # written UNVALIDATED (#2499).
    "configure-parallelism": validate_configure_parallelism,
    # Shape only. Whether the label is CONFIGURED needs the deployment map and
    # a session, so it is refused in `_reject_unrunnable_ee_selection` below --
    # a rule here is still required, because a key in `_FIELD_MAP` and absent
    # from this dict is written unvalidated.
    "ansible-execution-environment": (workspace_settings.validate_ansible_execution_environment),
    # All four resource requests share one rule (#2154), so the orchestrator's
    # pair and the EE's cannot come to disagree about what is writable. The
    # orchestrator's two were in `_FIELD_MAP` and absent from here, which means
    # they were written UNVALIDATED: "half a cpu" stored fine and surfaced only
    # as the Kubernetes API server refusing the Job, naming neither the
    # workspace nor the field.
    "resource-cpu": lambda v: workspace_settings.validate_resource_quantity(v, "resource-cpu"),
    "resource-memory": lambda v: workspace_settings.validate_resource_quantity(
        v, "resource-memory"
    ),
    "ee-resource-cpu": lambda v: workspace_settings.validate_resource_quantity(
        v, "ee-resource-cpu"
    ),
    "ee-resource-memory": lambda v: workspace_settings.validate_resource_quantity(
        v, "ee-resource-memory"
    ),
    "ansible-collections": workspace_settings.validate_ansible_collections,
    # The Ansible roots and run defaults (#1929). Shared with the
    # single-workspace PATCH rather than restated here -- restating one is how
    # the two surfaces come to disagree about what is valid (#1763).
    "plan-apply-enabled": lambda v: workspace_settings.validate_bool(v, "plan-apply-enabled"),
    "configure-enabled": lambda v: workspace_settings.validate_bool(v, "configure-enabled"),
    "helm-enabled": lambda v: workspace_settings.validate_bool(v, "helm-enabled"),
    # The FORMAT half only. The rest of this rule is cross-field -- the kind has
    # to name an operation each matched workspace still has after the merge --
    # so it lives in `_reject_a_run_kind_a_workspace_cannot_offer`, next to the
    # other invariants over the matched set rather than over the payload.
    "default-run-kind": workspace_settings.validate_run_kind_format,
    "configure-all-hosts": lambda v: workspace_settings.validate_bool(v, "configure-all-hosts"),
    "ssh-host-key-policy": workspace_settings.validate_ssh_host_key_policy,
    "dynamic-inventory-enabled": lambda v: workspace_settings.validate_bool(
        v, "dynamic-inventory-enabled"
    ),
    "inventory-scripts-enabled": lambda v: workspace_settings.validate_bool(
        v, "inventory-scripts-enabled"
    ),
    "auto-configure-enabled": lambda v: workspace_settings.validate_bool(
        v, "auto-configure-enabled"
    ),
    "configure-after-apply": lambda v: workspace_settings.validate_bool(v, "configure-after-apply"),
    "config-directory": workspace_settings.validate_config_directory,
    "inventory-paths": workspace_settings.validate_inventory_paths,
    "default-playbook": lambda v: workspace_settings.validate_ansible_run_default(
        v, "default-playbook"
    ),
    "default-limit": lambda v: workspace_settings.validate_ansible_run_default(v, "default-limit"),
    "playbooks": workspace_settings.validate_playbooks,
    "hard-limit": workspace_settings.validate_hard_limit,
    "plan-expiry-seconds": workspace_settings.validate_plan_expiry_seconds,
    "drift-detection-interval-seconds": workspace_settings.clamp_drift_interval,
    "drift-ignore-rules": workspace_settings.validate_drift_ignore_rules,
    # The cron rule takes the zone only to anchor its minimum-interval probe, and
    # bulk update has no per-workspace zone to hand it -- the gap between two
    # firings is the same in any zone, so UTC is the right base here.
    "scheduled-configure-cron": workspace_settings.validate_schedule_cron,
    "scheduled-configure-timezone": workspace_settings.validate_schedule_timezone,
    "slack-channel": workspace_settings.validate_slack_channel,
    "slack-triggers": workspace_settings.validate_slack_triggers,
    "slack-enabled": lambda v: workspace_settings.validate_bool(v, "slack-enabled"),
    # Type-checked, never coerced -- see `validate_bool`.
    "terragrunt-enabled": lambda v: workspace_settings.validate_bool(v, "terragrunt-enabled"),
    "auto-merge": lambda v: workspace_settings.validate_bool(v, "auto-merge"),
    "drift-detection-enabled": lambda v: workspace_settings.validate_bool(
        v, "drift-detection-enabled"
    ),
    "debug-mode": lambda v: workspace_settings.validate_bool(v, "debug-mode"),
    "scheduled-configure-enabled": lambda v: workspace_settings.validate_bool(
        v, "scheduled-configure-enabled"
    ),
    "allow-fork-pr-plans": lambda v: workspace_settings.validate_bool(v, "allow-fork-pr-plans"),
}


def _validate_scalar_fields(update: dict) -> dict[str, Any]:
    """Every field validatable from the payload alone — no DB, no matched set.

    ONE implementation, because `_validate_update` (async, resolves agent pools)
    and the test-facing entry point below both need it. They used to be separate
    loops that had already drifted: the test-facing one checked two of the rules
    and silently skipped the rest, so a test could assert a payload was accepted
    while the real endpoint rejected it.
    """
    update = _normalise_version_key(update)
    fields: dict[str, Any] = {}
    for key, attr in _FIELD_MAP.items():
        if key not in update:
            continue
        val = update[key]
        if key == "execution-backend" and val not in _VALID_BACKENDS:
            raise HTTPException(
                status_code=422, detail="execution-backend must be 'terraform' or 'tofu'"
            )
        if key == "execution-mode" and val not in _VALID_MODES:
            raise HTTPException(status_code=422, detail="execution-mode must be 'local' or 'agent'")
        if key == "engine-version" and not str(val).strip():
            raise HTTPException(status_code=422, detail="engine-version cannot be empty")
        if key == "labels":
            val = validate_labels(val)  # reserved-key chokepoint (#316) -> 422
        if key == "var-files":
            if not isinstance(val, list):
                raise HTTPException(status_code=422, detail="var-files must be a list")
        if key == "parallelism":
            try:
                val = validate_parallelism(val)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
        if key in _SETTING_RULES:
            try:
                val = _SETTING_RULES[key](val)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
        fields[attr] = val
    fields.update(_validate_auto_apply(update))
    fields.update(_validate_scan_enforcement(update))
    fields.update(_validate_context_dependent(update))
    return fields


def _validate_scan_enforcement(update: dict[str, Any]) -> dict[str, Any]:
    """`security-scan-enforcement`: the half a homogeneous payload can judge.

    Only the enum shape is checked here. Whether a given value is *allowed*
    depends on each workspace's engine — a Pulumi run has nothing for Checkov
    or Trivy to read — so the rest runs against the matched set in
    `_reject_scan_enforcement_on_unscannable_engines`, before any mutation.
    """
    if "security-scan-enforcement" not in update:
        return {}
    raw = update["security-scan-enforcement"]
    if raw not in workspace_settings.SCAN_ENFORCEMENTS:
        raise HTTPException(
            status_code=422,
            detail=(
                "security-scan-enforcement must be one of "
                f"{sorted(workspace_settings.SCAN_ENFORCEMENTS)}"
            ),
        )
    return {"security_scan_enforcement": raw}


def _validate_context_dependent(update: dict[str, Any]) -> dict[str, Any]:
    """`vcs-workflow` and `pulumi-bind-plan`: the half the payload can judge.

    Both are otherwise ordinary settings, but each needs something only the
    matched workspaces carry -- a VCS connection and auto-apply state for the
    first, the engine for the second -- so only their shape is checked here.
    """
    out: dict[str, Any] = {}
    if "vcs-workflow" in update:
        try:
            out["vcs_workflow"] = workspace_settings.validate_vcs_workflow(update["vcs-workflow"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if "pulumi-bind-plan" in update:
        try:
            out["pulumi_bind_plan"] = workspace_settings.validate_bool(
                update["pulumi-bind-plan"], "pulumi-bind-plan"
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return out


def _reject_apply_then_merge_where_it_cannot_hold(fields: dict[str, Any], workspaces: list) -> None:
    """`apply_then_merge` across a match set, checked per workspace.

    The workflow applies BEFORE the PR merges, so it needs a VCS connection to
    have a PR at all, and auto-apply would apply from a branch nobody approved.
    The single-workspace PATCH has always refused both; bulk update reaches a
    hundred workspaces at once, and a match set is rarely uniform in either
    respect. The post-update auto-apply state is what matters, so a request
    that turns auto-apply off in the same call is allowed -- exactly as the
    PATCH path allows flipping both together.
    """
    workflow = fields.get("vcs_workflow")
    if workflow != "apply_then_merge":
        return
    pending_mode = fields.get("auto_apply_mode")
    offenders: list[str] = []
    for w in workspaces:
        mode = run_service.resolve_auto_apply_mode(w) if pending_mode is None else pending_mode
        try:
            workspace_settings.check_apply_then_merge_allowed(
                workflow,
                has_vcs_connection=getattr(w, "vcs_connection_id", None) is not None,
                auto_apply=mode != "never",
            )
        except ValueError:
            offenders.append(w.name)
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"vcs-workflow 'apply_then_merge' cannot be set on {len(offenders)} matched "
            f"workspace(s): {shown}{more}. Each needs a VCS connection and auto-apply "
            "off — set auto-apply false in the same request, or narrow the filter."
        ),
    )


def _reject_bind_plan_on_non_pulumi_engines(fields: dict[str, Any], workspaces: list) -> None:
    """`pulumi-bind-plan` means nothing where the engine is not Pulumi.

    Setting it true on a Terraform workspace would record a setting that does
    nothing while reporting that it does something — the same failure the scan
    guard above exists to prevent.
    """
    if not fields.get("pulumi_bind_plan"):
        return
    offenders = [w.name for w in workspaces if getattr(w, "engine", "") != "pulumi"]
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"pulumi-bind-plan applies only to Pulumi workspaces, and {len(offenders)} "
            f"matched workspace(s) use another engine: {shown}{more}. "
            "Narrow the filter to exclude them."
        ),
    )


def _reject_leaving_a_workspace_with_no_operations(
    fields: dict[str, Any], workspaces: list
) -> None:
    """Refuse a bulk update that would leave a matched workspace inert (#1966).

    The invariant is over the MERGE of the payload with each workspace's own
    row, so it cannot be judged from the payload alone -- which is why it runs
    here against the matched set rather than in `_validate_fields`. Turning
    `plan-apply-enabled` off across a fleet is a legitimate operation for
    workspaces that have configure on, and a silent no-op-forever for every
    workspace that does not; without this the one path that reaches a hundred
    workspaces at once is the one that can quietly do it to all of them.

    All-or-nothing and naming the offenders, matching
    `_reject_scan_enforcement_on_unscannable_engines` below and the endpoint's
    own contract.
    """
    if "plan_apply_enabled" not in fields and "configure_enabled" not in fields:
        return
    offenders = [
        w.name
        for w in workspaces
        if not fields.get("plan_apply_enabled", w.plan_apply_enabled)
        and not fields.get("configure_enabled", w.configure_enabled)
    ]
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"this update would leave {len(offenders)} matched workspace(s) with no "
            f"operation at all: {shown}{more}. A workspace must keep plan-apply-enabled "
            "or configure-enabled. Set the other one in the same update, or narrow the "
            "filter to the workspaces that already have it."
        ),
    )


def _reject_a_run_kind_a_workspace_cannot_offer(fields: dict[str, Any], workspaces: list) -> None:
    """Refuse a `default-run-kind` a matched workspace could not offer (#2479).

    Over the MERGE, like the operations guard above, and for the same reason: a
    preference naming `configure` is right for the workspaces that have it and
    unhonourable for the ones that do not, and an update reaching a hundred
    workspaces is exactly where that difference disappears.

    It also fires when the OPERATIONS move and the preference does not — turning
    `configure-enabled` off across a fleet would otherwise leave the workspaces
    that preferred Configure holding a preference nothing can honour. Stored and
    ignored is the state this refuses; the operator clears the preference in the
    same update, or narrows the filter.
    """
    kinds = workspace_settings.RUN_KIND_REQUIREMENTS
    if "default_run_kind" not in fields:
        # The caller moved an operation flag and said nothing about the
        # preference. Refusing here wedged a client that has no such field to
        # send -- see `workspace_settings.reconcile_default_run_kind`. The
        # applier clears the orphaned preference per workspace instead, which
        # keeps the invariant without a 422 the caller cannot answer.
        return
    offenders: list[str] = []
    for w in workspaces:
        kind = fields["default_run_kind"]
        if not kind:
            continue
        have = {
            "plan_apply": fields.get("plan_apply_enabled", w.plan_apply_enabled),
            "configure": fields.get("configure_enabled", w.configure_enabled),
        }
        if any(not have[op] for op in kinds.get(kind, ())):
            offenders.append(w.name)
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"this update would leave {len(offenders)} matched workspace(s) with a "
            f"default-run-kind they cannot offer: {shown}{more}. Set the operation it "
            "needs in the same update, clear default-run-kind, or narrow the filter."
        ),
    )


def _reject_a_playbook_list_without_its_default(fields: dict[str, Any], workspaces: list) -> None:
    """Refuse a `playbooks` allow-list a matched workspace's default is outside (#2527).

    Over the MERGE, like the two guards around it and for the same reason: one
    list written across a hundred workspaces is right for the ones whose
    `default-playbook` is in it and leaves the rest with a Configure button
    their own API would refuse. `_SETTING_RULES` can judge the list's FORMAT
    from the payload alone and cannot judge this, because the other half of the
    pair is on each row.

    It fires when EITHER field is in the update, which is the same rule the
    single-workspace PATCH applies -- and deliberately not when neither is, so
    a caller who touched something else entirely is never refused over a pair
    they did not mention.
    """
    if "playbooks" not in fields and "default_playbook" not in fields:
        return
    offenders: list[str] = []
    for w in workspaces:
        playbooks = list(fields.get("playbooks", w.playbooks) or [])
        if not playbooks:
            continue
        default = fields.get("default_playbook", w.default_playbook) or ""
        if default not in playbooks:
            offenders.append(w.name)
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"this update would leave {len(offenders)} matched workspace(s) with a "
            f"default-playbook outside their playbooks allow-list: {shown}{more}. A bare "
            "Configure runs the default, so it has to be one of the allowed playbooks. "
            "Set default-playbook in the same update, clear playbooks, or narrow the filter."
        ),
    )


async def _reject_unrunnable_ee_selection(fields: dict[str, Any], workspaces: list, db) -> None:
    """Refuse a fleet-wide Ansible selection this deployment cannot run (#2154).

    The single-workspace PATCH refuses this, so without it here the one path
    that can touch a hundred workspaces at once would be the path that bypasses
    the check -- the same reasoning as
    `_reject_scan_enforcement_on_unscannable_engines` above, and the same
    all-or-nothing contract.

    The two halves are refused on different grounds:

    * an **unconfigured label** is always refused; the map is local
      configuration, so there is no "cannot tell".
    * a **line** is refused only when the available set is known (#2154 D7),
      and only when some matched workspace would actually end up selecting by
      line. A workspace carrying a label ignores the line entirely, so refusing
      a fleet update because of a line none of them will use would be wrong.
    """
    from terrapod.services import ansible_ee_service

    label = fields.get("ansible_execution_environment")
    line = fields.get("ansible_version")

    if label:
        try:
            ansible_ee_service.effective_ee_image(ansible_version=None, ee_label=label)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Every matched workspace will select by label, so the line is inert.
        return

    if not line:
        return
    # `label` is unset in the payload, so each workspace keeps its stored one.
    # Only those with none will select by line.
    if label is None and all(w.ansible_execution_environment for w in workspaces):
        return
    try:
        await ansible_ee_service.validate_selection(db, ansible_version=line, ee_label=None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _reject_scan_enforcement_on_unscannable_engines(
    fields: dict[str, Any], workspaces: list
) -> None:
    """Refuse to turn scanning on for a workspace whose engine is never scanned.

    The single-workspace PATCH has refused this since #1567: Checkov and Trivy
    read Terraform plan JSON, so on a Pulumi workspace `enforced` held every
    apply waiting for a result that never came, and `advisory` recorded a
    setting that does nothing while reporting that it does something. Bulk
    update had no such check — so the one path that can hit a hundred
    workspaces at once was the path that could reintroduce that defect across a
    whole fleet, and a mixed-engine match set is the normal case here, not an
    exotic one.

    All-or-nothing and naming the offenders, matching both the endpoint's own
    contract and `_reject_auto_apply_on_apply_then_merge` above.
    """
    from terrapod.engines import evaluates_security_scans

    value = fields.get("security_scan_enforcement")
    if not value or value == "off":
        return
    offenders = [w.name for w in workspaces if not evaluates_security_scans(w.engine)]
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            f"security-scan-enforcement must be off for {len(offenders)} matched "
            f"workspace(s) whose engine is never scanned: {shown}{more}. "
            "Security scanning reads Terraform plan JSON. Narrow the filter to "
            "exclude them."
        ),
    )


def _validate_update_fields_for_test(update: dict) -> dict[str, Any]:
    """Tests drive the scalar rules here rather than re-implementing the loop."""
    return _validate_scalar_fields(update)


def _reject_auto_apply_on_apply_then_merge(fields: dict[str, Any], workspaces: list) -> None:
    """Refuse to switch auto-apply on for an `apply_then_merge` workspace.

    The single-workspace PATCH has always refused this pair: under
    `apply_then_merge` the apply runs BEFORE the PR merges, so auto-applying
    would apply infrastructure changes from a branch nobody has approved —
    which is the whole thing that workflow exists to prevent. Bulk-update had
    no such check at all, so the one path that can hit a hundred workspaces at
    once was the one that could set it (#1301).

    It cannot be checked in `_validate_update`, which validates the homogeneous
    payload once with no workspace in hand — so it runs against the matched set
    instead, before any mutation, and names the offenders. All-or-nothing,
    matching the endpoint's own contract: a partial application here would be
    worse than a refusal.
    """
    if fields.get("auto_apply_mode", "never") == "never":
        return
    offenders = [w.name for w in workspaces if getattr(w, "vcs_workflow", "") == "apply_then_merge"]
    if not offenders:
        return
    shown = ", ".join(sorted(offenders)[:10])
    more = f" (and {len(offenders) - 10} more)" if len(offenders) > 10 else ""
    raise HTTPException(
        status_code=422,
        detail=(
            "auto-apply is incompatible with the 'apply_then_merge' VCS workflow, and "
            f"{len(offenders)} matched workspace(s) use it: {shown}{more}. "
            "Narrow the filter, or change those workspaces' workflow first."
        ),
    )


async def _validate_update(
    update: dict, db: AsyncSession, user: AuthenticatedUser
) -> dict[str, Any]:
    """Validate the homogeneous `update` payload ONCE (it is applied
    identically to every matched workspace). Raises HTTP 422 with zero
    mutation on any problem. Returns a normalised plan.
    """
    if not isinstance(update, dict) or not update:
        raise HTTPException(status_code=422, detail="'update' must be a non-empty object")

    update = _normalise_version_key(update)
    fields = _validate_scalar_fields(update)
    fields.update(await _validate_pool_set(update, db, user))

    run_tasks = validate_run_task_specs(update["run-tasks"]) if "run-tasks" in update else None
    notifications = (
        validate_notification_specs(update["notification-configurations"])
        if "notification-configurations" in update
        else None
    )

    if not fields and run_tasks is None and notifications is None:
        raise HTTPException(
            status_code=422,
            detail="'update' had no recognised keys to apply",
        )
    return {"fields": fields, "run_tasks": run_tasks, "notifications": notifications}


def _exclusion_fields(report: ExclusionReport) -> dict[str, Any]:
    return {"excluded": report.excluded, "exclude_empty": report.empty}


def _refusal_detail(report: ExclusionReport) -> str:
    """The 422 text naming every exclude entry that protects nothing."""
    plain = [i for i in report.empty if i not in report.missing_ids]
    parts = []
    if plain:
        names = ", ".join(f"exclude[{i}]" for i in plain)
        parts.append(f"{names} {'matches' if len(plain) == 1 else 'match'} no workspace")
    parts += [
        f"exclude[{i}] names workspace ids that do not exist: {', '.join(ids)}"
        for i, ids in sorted(report.missing_ids.items())
    ]
    return "; ".join(parts) + "; an exclusion that matches nothing protects nothing"


async def _report_exclusions(db: AsyncSession, wf: WorkspaceFilter) -> ExclusionReport | None:
    """The exclusion report, with a filter error translated to a 422 (#2582).

    `exclusion_report` re-runs filter logic over the exclude entries, so it can
    raise `WorkspaceFilterError` in its own right. Both callers reach this
    AFTER their own `parse_filter` try/except has closed, so without the
    translation here a bad exclude entry is a **500**.

    It is unreachable today only because `parse_filter` has already validated
    the same entries a few lines above -- a coincidence of ordering, not a
    guarantee. Translating inside the one producer means neither caller has to
    remember, and reordering either one cannot reintroduce it. A handler cannot
    catch what runs after it, which is why this is not left to the callers.
    """
    if not wf.exclude:
        return None
    try:
        return await exclusion_report(db, wf)
    except WorkspaceFilterError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@router.post("/workspaces/actions/search")
async def search_workspaces(
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Resolve a structured filter to the matching workspaces. Admin only.
    No side effects — this is the discovery half of the bulk workflow.
    """
    try:
        wf = parse_filter(body.get("filter"))
        query = build_workspace_query(wf)
    except WorkspaceFilterError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    rows = (await db.execute(query)).scalars().all()
    content: dict[str, Any] = {"matched": len(rows), "workspaces": [_ws_summary(w) for w in rows]}
    if report := await _report_exclusions(db, wf):
        content.update(_exclusion_fields(report))
    return JSONResponse(content=content)


def _diff_for(ws: Workspace, plan: dict[str, Any]) -> dict[str, Any]:
    """Compute the per-workspace change set without mutating."""
    diff: dict[str, Any] = {}
    for attr, new in plan["fields"].items():
        if attr == _POOL_SET_FIELD:
            # The pool set is a relationship, so the "before" is read through
            # the same helper every other caller uses, not off a column.
            old = pool_set.workspace_pool_ids(ws)
            if old != new:
                diff["agent-pool-ids"] = {
                    "from": [f"apool-{p}" for p in old],
                    "to": [f"apool-{p}" for p in new],
                }
            continue
        old = getattr(ws, attr)
        if old != new:
            diff[attr] = {"from": _jsonable(old), "to": _jsonable(new)}
    if plan["run_tasks"]:
        diff["run-tasks"] = [rt["name"] for rt in plan["run_tasks"]]
    if plan["notifications"]:
        diff["notification-configurations"] = [n["name"] for n in plan["notifications"]]
    return diff


def _jsonable(v: Any) -> Any:
    return f"apool-{v}" if isinstance(v, uuid.UUID) else v


async def _apply(
    db: AsyncSession,
    workspaces: list[Workspace],
    plan: dict[str, Any],
    actor: str,
    *,
    write_audit: bool = True,
) -> tuple[list[dict], list[dict]]:
    """Apply the plan to every workspace. Caller owns the transaction
    (commit for apply, rollback for dry-run). Run-tasks/notifications
    upsert by (workspace_id, name).
    """
    changed: list[dict] = []
    unchanged: list[dict] = []
    # Switching to local strands Vault-sourced variables (they resolve only on
    # the agent claim path). The single-workspace PATCH refuses this; the bulk
    # path was the way round it (#B1). Checked up front so the all-or-nothing
    # batch fails cleanly, naming every affected workspace, before any mutation.
    if plan["fields"].get("execution_mode") == "local":
        from terrapod.services.variable_service import count_vault_variables_reaching

        blocked = [
            ws.name
            for ws in workspaces
            if ws.execution_mode != "local" and await count_vault_variables_reaching(db, ws.id)
        ]
        if blocked:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Refusing to switch these workspaces to local execution — they "
                    "receive OpenBao/Vault-sourced variables, from their own variables or a "
                    "variable set, that only resolve under agent execution and would "
                    f"silently deliver nothing: {', '.join(sorted(blocked))}. "
                    "Remove or convert those variables first, or unassign the set."
                ),
            )

    for ws in workspaces:
        diff = _diff_for(ws, plan)

        for attr, new in plan["fields"].items():
            if attr == _POOL_SET_FIELD:
                pool_set.set_workspace_pools(ws, new)
            elif attr == "default_run_kind":
                # Named explicitly, so the guard above already refused any
                # workspace that could not offer it.
                setattr(ws, attr, new)
            elif attr == "scheduled_configure_enabled":
                # Not a plain setattr: turning the cron trigger ON must stamp
                # the baseline, or `is_due` falls back to `created_at` and every
                # workspace in the match set is due within the reconciler's next
                # 60 seconds -- a fleet-wide configure from one request. Same
                # shape and same surface as its sibling below.
                workspace_settings.set_scheduled_configure_enabled(ws, new)
            elif attr == "auto_configure_enabled":
                # Not a plain setattr: turning the trigger off must forget the
                # auto-configure baseline too, or a later re-enable fires across
                # the fleet this surface just touched. See
                # workspace_settings.set_auto_configure_enabled.
                workspace_settings.set_auto_configure_enabled(ws, new)
            else:
                setattr(ws, attr, new)

        # A flag change can orphan a preference the caller never mentioned, and
        # the single-workspace PATCH drops it rather than refusing (see
        # `reconcile_default_run_kind`). Same answer here, or the two surfaces
        # disagree about one question.
        if "default_run_kind" not in plan["fields"]:
            ws.default_run_kind = workspace_settings.reconcile_default_run_kind(
                sent=None,
                stored=ws.default_run_kind,
                plan_apply=ws.plan_apply_enabled,
                configure=ws.configure_enabled,
            )

        for spec in plan["run_tasks"] or []:
            existing = (
                await db.execute(
                    select(RunTask).where(
                        RunTask.workspace_id == ws.id, RunTask.name == spec["name"]
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                db.add(RunTask(workspace_id=ws.id, **spec))
            else:
                for k, v in spec.items():
                    setattr(existing, k, v)

        for spec in plan["notifications"] or []:
            existing = (
                await db.execute(
                    select(NotificationConfiguration).where(
                        NotificationConfiguration.workspace_id == ws.id,
                        NotificationConfiguration.name == spec["name"],
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                db.add(NotificationConfiguration(workspace_id=ws.id, **spec))
            else:
                for k, v in spec.items():
                    setattr(existing, k, v)

        if diff:
            changed.append({"id": f"ws-{ws.id}", "name": ws.name, "diff": diff})
            if not write_audit:
                continue
            # Audit row is added INTO the same transaction (no commit) —
            # NOT via audit_service.log_audit_event, which commits
            # internally and would break both the all-or-nothing apply
            # and the dry-run "rollback, zero side-effects" guarantee.
            db.add(
                AuditLog(
                    id=generate_uuid7(),
                    actor_email=actor,
                    action="workspace.bulk_update",
                    resource_type="workspace",
                    resource_id=f"ws-{ws.id}",
                    status_code=200,
                    detail=f"bulk-update: {sorted(diff.keys())}",
                )
            )
        else:
            unchanged.append({"id": f"ws-{ws.id}", "name": ws.name})
    return changed, unchanged


async def _reject_for_matched_set(fields: dict[str, Any], workspaces: list, db) -> None:
    """Every guard that judges a validated update against the matched workspaces' own rows."""
    _reject_auto_apply_on_apply_then_merge(fields, workspaces)
    _reject_leaving_a_workspace_with_no_operations(fields, workspaces)
    _reject_a_run_kind_a_workspace_cannot_offer(fields, workspaces)
    _reject_a_playbook_list_without_its_default(fields, workspaces)
    _reject_scan_enforcement_on_unscannable_engines(fields, workspaces)
    await _reject_unrunnable_ee_selection(fields, workspaces, db)
    _reject_apply_then_merge_where_it_cannot_hold(fields, workspaces)
    _reject_bind_plan_on_non_pulumi_engines(fields, workspaces)


async def apply_update_to_workspaces(
    db: AsyncSession,
    workspaces: list[Workspace],
    update: dict[str, Any],
    user: AuthenticatedUser,
    *,
    write_audit: bool = True,
) -> tuple[list[dict], list[dict]]:
    """Validate `update`, run the matched-set guards, then apply it; never commits."""
    plan = await _validate_update(update, db, user)
    await _reject_for_matched_set(plan["fields"], workspaces, db)
    return await _apply(db, workspaces, plan, user.email, write_audit=write_audit)


@router.post("/workspaces/actions/bulk-update")
async def bulk_update_workspaces(
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Apply `update` to every workspace matching `filter`, atomically.

    `dry_run` (default true) runs the identical code path and rolls back,
    so the preview is exactly what an apply would change. Admin only.
    """
    dry_run = bool(body.get("dry_run", True))
    try:
        wf = parse_filter(body.get("filter"))
        query = build_workspace_query(wf)
    except WorkspaceFilterError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    # Up-front validation — 422 here means zero mutation.
    plan = await _validate_update(body.get("update", {}), db, user)

    report = await _report_exclusions(db, wf)
    if report and report.empty and not dry_run:
        raise HTTPException(status_code=422, detail=_refusal_detail(report))

    workspaces = list((await db.execute(query)).scalars().all())
    await _reject_for_matched_set(plan["fields"], workspaces, db)

    try:
        changed, unchanged = await _apply(db, workspaces, plan, user.email)
        if dry_run:
            await db.rollback()
            preview: dict[str, Any] = {
                "dry_run": True,
                "matched": len(workspaces),
                "would_change": changed,
                "unchanged": unchanged,
            }
            if report:
                preview.update(_exclusion_fields(report))
            return JSONResponse(content=preview)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.warning("bulk-update failed; rolled back", error=repr(e))
        raise HTTPException(
            status_code=409,
            detail=f"bulk-update failed and was rolled back (nothing changed): {e}",
        ) from e

    logger.info(
        "bulk-update applied",
        matched=len(workspaces),
        changed=len(changed),
        excluded=report.excluded if report else 0,
        actor=user.email,
    )
    result: dict[str, Any] = {
        "dry_run": False,
        "matched": len(workspaces),
        "applied": len(changed),
        "changes": changed,
        "unchanged": unchanged,
        "errors": [],
    }
    if report:
        result.update(_exclusion_fields(report))
    return JSONResponse(content=result)
