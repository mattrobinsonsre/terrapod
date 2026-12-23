"""Autodiscovery rule CRUD (terrapod #283).

Connection-scoped rules that auto-create workspaces in monorepos when
a PR or default-branch push touches a path matching `pattern`. See
`docs/autodiscovery.md` for the rule schema and pattern semantics.

UX CONTRACT: consumed by the web frontend at
`web/src/app/admin/autodiscovery/page.tsx`. Changes to response shapes,
attribute names, or status codes MUST be matched there.

Endpoints:
    GET    /api/terrapod/v1/autodiscovery-rules                  (list)
    POST   /api/terrapod/v1/autodiscovery-rules                  (create)
    POST   /api/terrapod/v1/autodiscovery-rules/preview          (dry-run unsaved rule)
    GET    /api/terrapod/v1/autodiscovery-rules/{id}             (show)
    PATCH  /api/terrapod/v1/autodiscovery-rules/{id}             (update)
    DELETE /api/terrapod/v1/autodiscovery-rules/{id}             (delete)
    GET    /api/terrapod/v1/autodiscovery-rules/{id}/preview     (dry-run saved rule)
    POST   /api/terrapod/v1/autodiscovery-rules/{id}/scan        (on-demand scan)
"""

from __future__ import annotations

import uuid
from dataclasses import asdict
from typing import Any

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api import serialization
from terrapod.api.dependencies import AuthenticatedUser, require_admin
from terrapod.api.labels import validate_labels
from terrapod.api.pagination import paginate
from terrapod.api.routers.workspace_bulk import (
    validate_notification_specs,
    validate_run_task_specs,
)
from terrapod.api.serialization import engine_version_attr
from terrapod.db.models import (
    DEFAULT_ANSIBLE_LINE,
    DEFAULT_SSH_HOST_KEY_POLICY,
    AgentPool,
    AutodiscoveryRule,
    VCSConnection,
)
from terrapod.db.session import get_db
from terrapod.engines import known_engines
from terrapod.logging_config import get_logger
from terrapod.services import run_service, workspace_settings
from terrapod.services.parallelism import (
    DEFAULT_PARALLELISM,
    validate_configure_parallelism,
    validate_parallelism,
)
from terrapod.services.rule_propagation_service import (
    PROPAGATED_FIELDS,
    is_changed,
    propagate_rule_update,
)
from terrapod.services.workspace_settings import (
    validate_ansible_collections,
    validate_ansible_version,
)

router = APIRouter(tags=["autodiscovery-rules"])
logger = get_logger(__name__)

_VALID_EXEC_MODES = frozenset({"agent"})
_VALID_BACKENDS = frozenset({"tofu", "terraform"})
_NAME_CONFLICT = "An autodiscovery rule with that name already exists for this connection"


def _rfc3339(dt) -> str:
    # One producer for the FORMAT (#2715): `serialization.rfc3339_or_empty` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339_or_empty(dt)


def _rule_json(rule: AutodiscoveryRule) -> dict:
    """Serialize an AutodiscoveryRule to JSON:API."""
    return {
        "id": str(rule.id),
        "type": "autodiscovery-rules",
        "attributes": {
            "name": rule.name,
            "name-template": rule.name_template,
            "vcs-connection-id": str(rule.vcs_connection_id),
            "repo-url": rule.repo_url,
            "branch": rule.branch,
            "pattern": rule.pattern,
            "ignore-patterns": list(rule.ignore_patterns or []),
            "enabled": rule.enabled,
            "execution-mode": rule.execution_mode,
            "execution-backend": rule.execution_backend,
            # Which engine this rule discovers, and creates workspaces for
            # (#1570). A rule is pinned to one; discovering both means two
            # rules.
            "engine": getattr(rule, "engine", "") or "terraform",
            "pulumi-bind-plan": bool(getattr(rule, "pulumi_bind_plan", False)),
            "agent-pool-id": str(rule.agent_pool_id) if rule.agent_pool_id else None,
            "engine-version": rule.engine_version,
            "terraform-version": rule.engine_version,
            "resource-cpu": rule.resource_cpu,
            "parallelism": rule.parallelism,
            "configure-parallelism": rule.configure_parallelism,
            "storage-location": rule.storage_location,
            "ansible-version": rule.ansible_version,
            "ansible-execution-environment": rule.ansible_execution_environment,
            "ansible-collections": list(rule.ansible_collections or []),
            # Which operations a materialised workspace has (#1966), and the
            # roots each one uses (#1929). `configure-enabled` defaults false,
            # so a rule written before this goes on producing plan/apply
            # workspaces.
            "plan-apply-enabled": rule.plan_apply_enabled,
            "configure-enabled": rule.configure_enabled,
            # And the Helm pair (#2939), defaulting false for the same reason:
            # a rule written before this goes on producing exactly what it
            # produced.
            "helm-enabled": rule.helm_enabled,
            "default-run-kind": rule.default_run_kind or "",
            # And how a configure starts on them (#1974), both default false.
            "auto-configure-enabled": rule.auto_configure_enabled,
            "configure-all-hosts": rule.configure_all_hosts,
            "ssh-host-key-policy": rule.ssh_host_key_policy,
            "dynamic-inventory-enabled": rule.dynamic_inventory_enabled,
            "inventory-scripts-enabled": rule.inventory_scripts_enabled,
            "configure-after-apply": rule.configure_after_apply,
            "config-directory": rule.config_directory,
            "inventory-paths": list(rule.inventory_paths or []),
            "default-playbook": rule.default_playbook,
            # Templated onto every workspace this rule materialises (#2527).
            "playbooks": list(rule.playbooks or []),
            "default-limit": rule.default_limit,
            "hard-limit": rule.hard_limit,
            "resource-memory": rule.resource_memory,
            # The EE sidecar's pair, templated like the orchestrator's (#2154).
            "ee-resource-cpu": rule.ee_resource_cpu,
            "ee-resource-memory": rule.ee_resource_memory,
            "oidc-audiences": dict(rule.oidc_audiences or {}),
            # The boolean projection is gone from this native surface (#2503);
            # the mode is the setting. `/api/tfe/v2` has no rule routes at all,
            # so there is no compatibility wire to keep it on.
            "auto-apply-mode": run_service.resolve_auto_apply_mode(rule),
            "on-directory-delete": rule.on_directory_delete,
            "labels": dict(rule.labels or {}),
            "owner-email": rule.owner_email or "",
            "var-files": list(rule.var_files or []),
            "run-task-templates": list(rule.run_task_templates or []),
            "notification-templates": list(rule.notification_templates or []),
            "execution-hook-templates": [
                f"hook-{h}" for h in (rule.execution_hook_templates or [])
            ],
            # Templated onto every workspace this rule materialises (#1763).
            "security-scan-enforcement": rule.security_scan_enforcement,
            "security-scan-engine": rule.security_scan_engine,
            "security-scan-severity-threshold": rule.security_scan_severity_threshold,
            "security-scan-skip-rules": list(rule.security_scan_skip_rules or []),
            "ai-summary-mode": rule.ai_summary_mode,
            "ai-policy-mode": rule.ai_policy_mode,
            "ai-summary-context": rule.ai_summary_context or "",
            "terragrunt-enabled": rule.terragrunt_enabled,
            "terragrunt-version": rule.terragrunt_version,
            "vcs-workflow": rule.vcs_workflow,
            "auto-merge": rule.auto_merge,
            "auto-merge-strategy": rule.auto_merge_strategy,
            "drift-detection-enabled": rule.drift_detection_enabled,
            "drift-detection-interval-seconds": rule.drift_detection_interval_seconds,
            "drift-ignore-rules": list(rule.drift_ignore_rules or []),
            "scheduled-configure-enabled": rule.scheduled_configure_enabled,
            "scheduled-configure-cron": rule.scheduled_configure_cron,
            "scheduled-configure-timezone": rule.scheduled_configure_timezone,
            "plan-expiry-seconds": rule.plan_expiry_seconds,
            "slack-channel": rule.slack_channel or "",
            "slack-triggers": rule.slack_triggers,
            "slack-enabled": rule.slack_enabled,
            "debug-mode": rule.debug_mode,
            "allow-fork-pr-plans": rule.allow_fork_pr_plans,
            "created-at": _rfc3339(rule.created_at),
            "updated-at": _rfc3339(rule.updated_at),
        },
        # JSON:API house style (#1063): links belong in `relationships`. The
        # `*-id` attributes above stay indefinitely for back-compat — additive.
        "relationships": {
            "vcs-connection": {
                "data": {"id": f"vcs-{rule.vcs_connection_id}", "type": "vcs-connections"},
            },
            **(
                {
                    "agent-pool": {
                        "data": {"id": f"apool-{rule.agent_pool_id}", "type": "agent-pools"},
                    },
                }
                if rule.agent_pool_id
                else {}
            ),
        },
        "links": {"self": f"/api/v1/autodiscovery-rules/{rule.id}"},
    }


def _strip_uuid_prefix(s: str, prefix: str) -> uuid.UUID:
    """Parse `<prefix>{uuid}` or a bare uuid; raises ValueError on invalid.

    Deliberately still raises `ValueError` rather than an HTTPException: both
    call sites wrap it in `except ValueError -> 422` with a field-specific
    message ("vcs-connection-id is not a UUID"). Converting it to raise 404
    here would silently turn those two body-field validations into 404s --
    a behaviour change, not the 500 fix this was part of (#1699).
    """
    raw = s.removeprefix(prefix)
    return uuid.UUID(raw)


async def _validate_connection(db: AsyncSession, connection_id: uuid.UUID) -> VCSConnection:
    conn = await db.get(VCSConnection, connection_id)
    if conn is None:
        raise HTTPException(status_code=422, detail="vcs-connection-id not found")
    return conn


async def _validate_pool(db: AsyncSession, pool_id: uuid.UUID | None) -> None:
    if pool_id is None:
        return
    pool = await db.get(AgentPool, pool_id)
    if pool is None:
        raise HTTPException(status_code=422, detail="agent-pool-id not found")


def _reject_directory_pattern(pattern: str, *, field: str) -> None:
    """Reject patterns that end in `/`.

    File-path matching only sees file paths (`foo/bar/main.tf`), which
    never end in `/`. A trailing-slash glob like `foo/*/` therefore
    matches zero files and silently no-ops — the user typically wants
    `foo/*/*.tf` (one-level subdir + tf file) or `foo/**` (any depth).
    Flagging at rule-create time turns the silent-no-op into a clear
    422 so the next user doesn't trip over the same gotcha. See #309.
    """
    if pattern.endswith("/"):
        raise HTTPException(
            status_code=422,
            detail=(
                f"{field} '{pattern}' ends in '/', which only matches "
                "directory paths — autodiscovery evaluates file paths, "
                "so this pattern would never match. Drop the trailing "
                "slash and either spell out a file glob (e.g. "
                f"'{pattern.rstrip('/')}/*.tf') or widen with '**' "
                f"(e.g. '{pattern.rstrip('/')}/**')."
            ),
        )


def _coerce_attrs(attrs: dict, *, on_create: bool, existing: Any = None) -> dict[str, Any]:
    """Normalise + validate request attributes. Returns a dict suitable
    for `setattr` onto a model.
    """
    out: dict[str, Any] = {}

    # Required on create
    required = ("name", "vcs-connection-id", "repo-url", "pattern") if on_create else ()
    for k in required:
        if (
            not (attrs.get(k) or "").strip()
            if isinstance(attrs.get(k), str)
            else attrs.get(k) is None
        ):
            raise HTTPException(status_code=422, detail=f"{k} is required")

    if "name" in attrs:
        out["name"] = str(attrs["name"]).strip()
        if not out["name"]:
            raise HTTPException(status_code=422, detail="name must be non-empty")
    if "name-template" in attrs:
        out["name_template"] = str(attrs["name-template"] or "")
    if "vcs-connection-id" in attrs:
        try:
            out["vcs_connection_id"] = _strip_uuid_prefix(str(attrs["vcs-connection-id"]), "vcs-")
        except ValueError as e:
            raise HTTPException(status_code=422, detail="vcs-connection-id is not a UUID") from e
    if "repo-url" in attrs:
        out["repo_url"] = str(attrs["repo-url"]).strip()
        if not out["repo_url"]:
            raise HTTPException(status_code=422, detail="repo-url must be non-empty")
    if "branch" in attrs:
        out["branch"] = str(attrs["branch"] or "")
    if "pattern" in attrs:
        out["pattern"] = str(attrs["pattern"]).strip()
        if not out["pattern"]:
            raise HTTPException(status_code=422, detail="pattern must be non-empty")
        _reject_directory_pattern(out["pattern"], field="pattern")
    if "ignore-patterns" in attrs:
        ip = attrs["ignore-patterns"]
        if not isinstance(ip, list) or not all(isinstance(p, str) for p in ip):
            raise HTTPException(status_code=422, detail="ignore-patterns must be a list of strings")
        for p in ip:
            _reject_directory_pattern(p, field="ignore-patterns")
        out["ignore_patterns"] = ip
    if "enabled" in attrs:
        out["enabled"] = bool(attrs["enabled"])
    if "execution-mode" in attrs:
        em = str(attrs["execution-mode"])
        if em not in _VALID_EXEC_MODES:
            # Autodiscovery is inherently VCS-driven; "local" execution
            # mode would create zombie workspaces with queued runs and
            # no executor.
            raise HTTPException(
                status_code=422,
                detail="execution-mode must be 'agent' (autodiscovery is VCS-driven; local-mode workspaces have no executor for queued runs)",
            )
        out["execution_mode"] = em
    if "execution-backend" in attrs:
        eb = str(attrs["execution-backend"])
        if eb not in _VALID_BACKENDS:
            raise HTTPException(
                status_code=422,
                detail=f"execution-backend must be one of {sorted(_VALID_BACKENDS)}",
            )
        out["execution_backend"] = eb
    if "agent-pool-id" in attrs:
        v = attrs["agent-pool-id"]
        if v in (None, ""):
            out["agent_pool_id"] = None
        else:
            try:
                out["agent_pool_id"] = _strip_uuid_prefix(str(v), "apool-")
            except ValueError as e:
                raise HTTPException(status_code=422, detail="agent-pool-id is not a UUID") from e
    if "engine" in attrs:
        eng = str(attrs["engine"] or "").strip().lower()
        if eng not in known_engines():
            raise HTTPException(
                status_code=422,
                detail="engine must be one of: " + ", ".join(sorted(known_engines())),
            )
        out["engine"] = eng
    if "engine-version" in attrs or "terraform-version" in attrs:
        out["engine_version"] = engine_version_attr(attrs, "")
    if "ansible-version" in attrs:
        # Wrapped like `parallelism` below: bare, the rule's ValueError escaped
        # as a 500 where the guard exists to give a 422.
        try:
            out["ansible_version"] = validate_ansible_version(attrs["ansible-version"])
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    if "ansible-execution-environment" in attrs:
        try:
            out["ansible_execution_environment"] = (
                workspace_settings.validate_ansible_execution_environment(
                    attrs["ansible-execution-environment"]
                )
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    # The host-key policy (#2592). Its own rule rather than a row in the boolean
    # loop below, which is where the rename left it: `validate_bool` refuses
    # every one of the three values with a message about booleans, so the
    # attribute was unsettable, and the one shape it DID accept wrote a Python
    # bool into a String(16) column. The workspace surfaces both reach for
    # `validate_ssh_host_key_policy`, and so does this one -- a second opinion
    # about what the three values are is how two surfaces come to disagree.
    if "ssh-host-key-policy" in attrs:
        try:
            out["ssh_host_key_policy"] = workspace_settings.validate_ssh_host_key_policy(
                attrs["ssh-host-key-policy"]
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    if "ansible-collections" in attrs:
        try:
            out["ansible_collections"] = validate_ansible_collections(attrs["ansible-collections"])
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    # Which operations a materialised workspace has (#1966). Membership-tested
    # like everything else here, so an explicit `false` is honoured rather than
    # read as "not supplied".
    for _key, _col in (
        ("plan-apply-enabled", "plan_apply_enabled"),
        ("configure-enabled", "configure_enabled"),
        ("helm-enabled", "helm_enabled"),
        # The configure triggers (#1974). No pair invariant of their own: a
        # trigger on a rule that declares no configure operation is inert, not
        # incoherent, and refusing the combination would stop an operator
        # declaring the two in either order.
        ("auto-configure-enabled", "auto_configure_enabled"),
        ("configure-all-hosts", "configure_all_hosts"),
        ("dynamic-inventory-enabled", "dynamic_inventory_enabled"),
        ("inventory-scripts-enabled", "inventory_scripts_enabled"),
        ("configure-after-apply", "configure_after_apply"),
    ):
        if _key in attrs:
            try:
                out[_col] = workspace_settings.validate_bool(attrs[_key], _key)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
    # And the PAIR, on the result of the merge (#1966). A rule that declares
    # neither operation can only ever materialise inert workspaces -- and it
    # does so on EVERY scan, one per matched directory, because
    # `find_or_autocreate_workspace` constructs the Workspace directly from
    # these fields rather than through the create route that validates them. So
    # this is the boundary where it has to be caught: refusing the rule is one
    # 422 an operator sees immediately, where refusing at materialisation would
    # be a poller error per directory with nothing to act on.
    #
    # Merged, not read off `attrs`: a PATCH may legitimately send one boolean,
    # and whether that leaves the rule inert depends on the stored value of the
    # other. On create the fallbacks are the column defaults, which is what an
    # absent key means there.
    try:
        workspace_settings.validate_operations(
            plan_apply=out.get(
                "plan_apply_enabled",
                True if on_create else getattr(existing, "plan_apply_enabled", True),
            ),
            configure=out.get(
                "configure_enabled",
                False if on_create else getattr(existing, "configure_enabled", False),
            ),
            helm=out.get(
                "helm_enabled",
                False if on_create else getattr(existing, "helm_enabled", False),
            ),
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # Which run kind the materialised workspaces make primary (#2479). Merged
    # for exactly the reason above: the preference must name an operation the
    # RULE ends up declaring, and a PATCH may send either side of that pair
    # alone.
    if "default-run-kind" in attrs or "plan-apply-enabled" in attrs or "configure-enabled" in attrs:
        _stored = "" if on_create else getattr(existing, "default_run_kind", "")
        try:
            # See the PATCH path in `tfe_v2.py`: a named conflict is refused, a
            # preference orphaned by a flag the caller moved alone is dropped.
            out["default_run_kind"] = workspace_settings.reconcile_default_run_kind(
                sent=attrs["default-run-kind"] if "default-run-kind" in attrs else None,
                stored=_stored,
                plan_apply=out.get(
                    "plan_apply_enabled",
                    True if on_create else getattr(existing, "plan_apply_enabled", True),
                ),
                configure=out.get(
                    "configure_enabled",
                    False if on_create else getattr(existing, "configure_enabled", False),
                ),
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    # `in attrs` rather than truthiness, deliberately (#2010's rule): `""` is a
    # value meaning the configuration version's root, so a truthiness test would
    # read it as "not supplied" and leave no way to say "the root".
    if "config-directory" in attrs:
        # Validated, never normalised: a server that rewrites a submitted value
        # makes a provider's plan disagree with the result. A leading or
        # trailing slash is REFUSED with a message saying so, rather than
        # stripped.
        try:
            out["config_directory"] = workspace_settings.validate_config_directory(
                attrs["config-directory"]
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    for _key, _col in (("inventory-paths", "inventory_paths"),):
        if _key in attrs:
            value = attrs[_key]
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise HTTPException(status_code=422, detail=f"{_key} must be a list of strings")
            out[_col] = [v.strip() for v in value if v.strip()]
    for _key, _col in (
        ("default-playbook", "default_playbook"),
        ("default-limit", "default_limit"),
    ):
        if _key in attrs:
            out[_col] = str(attrs[_key] or "")
    # The allow-list takes the SHARED rule for the same reason as the ceiling
    # below (#2527): the loose list coercion above would strip and drop entries,
    # and a template that silently stores something other than what was written
    # stamps it on every workspace the rule materialises. Only the FORMAT is
    # judged here -- the cross-field half is "the default must be in the list",
    # which `_reject_a_playbook_list_without_its_default` does for a fleet and
    # the workspace write does for one, and a RULE is neither: it is a template
    # whose workspaces are checked when they are written.
    if "playbooks" in attrs:
        try:
            out["playbooks"] = workspace_settings.validate_playbooks(attrs["playbooks"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    # The ceiling takes the SHARED rule, not the loose coercion above (#2451):
    # it is a single pattern term, and `str(... or "")` would accept a
    # multi-term one and stamp it on every workspace the rule materialises.
    if "hard-limit" in attrs:
        try:
            out["hard_limit"] = workspace_settings.validate_hard_limit(attrs["hard-limit"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if "parallelism" in attrs:
        try:
            out["parallelism"] = validate_parallelism(attrs["parallelism"])
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    if "configure-parallelism" in attrs:
        try:
            out["configure_parallelism"] = validate_configure_parallelism(
                attrs["configure-parallelism"]
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    if "storage-location" in attrs:
        try:
            out["storage_location"] = workspace_settings.validate_storage_location(
                attrs["storage-location"]
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    # One rule for all four (#2154), shared with the workspace routes rather
    # than restated, and it refuses what a Job spec cannot carry instead of
    # coercing with `str()` -- which turned a wrong type into a stored value
    # the Kubernetes API server would later reject.
    for key, column in (
        ("resource-cpu", "resource_cpu"),
        ("resource-memory", "resource_memory"),
        ("ee-resource-cpu", "ee_resource_cpu"),
        ("ee-resource-memory", "ee_resource_memory"),
    ):
        if key in attrs:
            out[column] = workspace_settings.validate_resource_quantity(attrs[key], key)
    if "auto-apply" in attrs and "auto-apply-mode" in attrs:
        raise HTTPException(
            status_code=422,
            detail=(
                "Set either auto-apply or auto-apply-mode, not both — "
                "auto-apply-mode supersedes the boolean"
            ),
        )
    if "auto-apply" in attrs:
        # Accepted as an INPUT spelling and no longer stored (#2503): it has
        # only ever meant one of two modes, so it maps onto one. Type-checked
        # rather than coerced -- `bool("false")` is True, and this path used to
        # write `bool(...)` of the raw value into a Boolean column, so the
        # string meant `always` here too (#1301).
        try:
            raw = workspace_settings.validate_bool(attrs["auto-apply"], "auto-apply")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        out["auto_apply_mode"] = "always" if raw else "never"
    if "auto-apply-mode" in attrs:
        mode = attrs["auto-apply-mode"]
        if mode not in run_service.AUTO_APPLY_MODES:
            raise HTTPException(
                status_code=422,
                detail="auto-apply-mode must be one of: " + ", ".join(run_service.AUTO_APPLY_MODES),
            )
        out["auto_apply_mode"] = mode
    if "on-directory-delete" in attrs:
        odd = str(attrs["on-directory-delete"])
        if odd not in ("flag", "destroy"):
            raise HTTPException(
                status_code=422,
                detail="on-directory-delete must be 'flag' or 'destroy'",
            )
        out["on_directory_delete"] = odd
    if "labels" in attrs:
        # Reserved-key guard at the source: a rule's labels are copied
        # verbatim onto every workspace it materialises, and workspace
        # PATCH re-validates labels — so a reserved key here (e.g.
        # "owner") would create workspaces that are uneditable in the UI
        # (#316). Reject it when the rule is defined instead.
        out["labels"] = validate_labels(attrs["labels"])
    if "owner-email" in attrs:
        out["owner_email"] = (str(attrs["owner-email"]) or "").strip() or None
    if "var-files" in attrs:
        vf = attrs["var-files"]
        if not isinstance(vf, list):
            raise HTTPException(status_code=422, detail="var-files must be a list")
        out["var_files"] = [str(x) for x in vf]
    # Run-task / notification templates use the SAME spec shape the
    # bulk-update endpoint accepts (#318) — define the hook once, drive
    # both "apply to existing" (bulk) and "auto-apply to future" (here).
    if "run-task-templates" in attrs:
        out["run_task_templates"] = validate_run_task_specs(attrs["run-task-templates"])
    if "notification-templates" in attrs:
        out["notification_templates"] = validate_notification_specs(attrs["notification-templates"])
    # #672: execution-hook ids to associate with every materialised workspace.
    # Stored as bare UUIDs; accepts hook-<uuid> or bare uuid. Existence is
    # checked at materialisation (skip-if-missing), not here.
    if "execution-hook-templates" in attrs:
        eht = attrs["execution-hook-templates"]
        if not isinstance(eht, list):
            raise HTTPException(status_code=422, detail="execution-hook-templates must be a list")
        ids: list[str] = []
        for item in eht:
            try:
                ids.append(str(uuid.UUID(str(item).removeprefix("hook-"))))
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid execution hook id: {item}",
                ) from exc
        out["execution_hook_templates"] = ids

    # Security scanning and the AI plan summary (#1763). The rules are the
    # workspace's own, from `services.workspace_settings`, so a rule cannot
    # template a value the workspace endpoint would reject. No engine argument
    # HERE, which is a different claim from the one this comment used to make: a
    # rule DOES carry an engine, and a Pulumi rule refuses a scan setting
    # outright with a 422 further down. This loop validates the SHAPE of each
    # value; whether the engine admits it at all is that later check's job.
    for key, attr, rule_fn in (
        ("security-scan-engine", "security_scan_engine", workspace_settings.validate_scan_engine),
        (
            "security-scan-severity-threshold",
            "security_scan_severity_threshold",
            workspace_settings.validate_scan_severity_threshold,
        ),
        (
            "security-scan-skip-rules",
            "security_scan_skip_rules",
            workspace_settings.validate_scan_skip_rules,
        ),
        ("ai-summary-mode", "ai_summary_mode", workspace_settings.validate_ai_summary_mode),
        ("ai-policy-mode", "ai_policy_mode", workspace_settings.validate_ai_policy_mode),
        (
            "ai-summary-context",
            "ai_summary_context",
            workspace_settings.validate_ai_summary_context,
        ),
    ):
        if key in attrs:
            try:
                out[attr] = rule_fn(attrs[key])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    for key, attr, rule_fn in (
        (
            "terragrunt-version",
            "terragrunt_version",
            workspace_settings.validate_terragrunt_version,
        ),
        ("vcs-workflow", "vcs_workflow", workspace_settings.validate_vcs_workflow),
        (
            "auto-merge-strategy",
            "auto_merge_strategy",
            workspace_settings.validate_auto_merge_strategy,
        ),
        (
            "drift-detection-interval-seconds",
            "drift_detection_interval_seconds",
            workspace_settings.clamp_drift_interval,
        ),
        (
            "drift-ignore-rules",
            "drift_ignore_rules",
            workspace_settings.validate_drift_ignore_rules,
        ),
        (
            "plan-expiry-seconds",
            "plan_expiry_seconds",
            workspace_settings.validate_plan_expiry_seconds,
        ),
        ("slack-channel", "slack_channel", workspace_settings.validate_slack_channel),
        ("slack-triggers", "slack_triggers", workspace_settings.validate_slack_triggers),
        (
            "slack-enabled",
            "slack_enabled",
            lambda v: workspace_settings.validate_bool(v, "slack-enabled"),
        ),
        ("oidc-audiences", "oidc_audiences", workspace_settings.validate_oidc_audiences),
        # Scheduled configure (#2538). The zone is listed FIRST so it is
        # validated before the cron rule, whose minimum-interval probe is
        # anchored in a zone -- though the gap between two firings is the same
        # in any zone, so the order is tidiness rather than correctness here.
        (
            "scheduled-configure-timezone",
            "scheduled_configure_timezone",
            workspace_settings.validate_schedule_timezone,
        ),
        (
            "scheduled-configure-cron",
            "scheduled_configure_cron",
            workspace_settings.validate_schedule_cron,
        ),
    ):
        if key in attrs:
            try:
                out[attr] = rule_fn(attrs[key])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    for key, attr in (
        ("terragrunt-enabled", "terragrunt_enabled"),
        ("auto-merge", "auto_merge"),
        ("drift-detection-enabled", "drift_detection_enabled"),
        ("debug-mode", "debug_mode"),
        ("allow-fork-pr-plans", "allow_fork_pr_plans"),
        ("scheduled-configure-enabled", "scheduled_configure_enabled"),
    ):
        if key in attrs:
            try:
                out[attr] = workspace_settings.validate_bool(attrs[key], key)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    # A rule TEMPLATES workspaces, so it is a fourth path that sets
    # `vcs_workflow` -- one `check_apply_then_merge_allowed`'s docstring still
    # calls "three paths", because #1763 added this one after it was written.
    # Without the cross-check a rule could carry `apply_then_merge` together
    # with auto-apply, a pairing create, PATCH and bulk update all refuse, and
    # materialise it into every directory it discovers: the apply runs before
    # the PR merges AND nobody confirms it, which is precisely what the
    # workflow exists to prevent. Judged on the POST-update pair, the way bulk
    # update does it, so setting both in one request is allowed to resolve.
    # `existing` is what makes this correct on a PATCH. Judging `out` alone
    # would let a request that sets only `auto-apply: true` slip past a rule
    # whose STORED workflow is already `apply_then_merge` -- each half legal on
    # its own, the pair not. Create passes None and falls back to the defaults.
    resolved_workflow = out.get(
        "vcs_workflow", getattr(existing, "vcs_workflow", None) or "merge_then_apply"
    )
    resolved_mode = out.get(
        "auto_apply_mode", run_service.resolve_auto_apply_mode(existing) if existing else "never"
    )
    try:
        workspace_settings.check_apply_then_merge_allowed(
            resolved_workflow or "merge_then_apply",
            # A rule always materialises a VCS-connected workspace.
            has_vcs_connection=True,
            auto_apply=resolved_mode != "never",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if "security-scan-enforcement" in attrs:
        raw = attrs["security-scan-enforcement"]
        if raw not in workspace_settings.SCAN_ENFORCEMENTS:
            raise HTTPException(
                status_code=422,
                detail=(
                    "security-scan-enforcement must be one of "
                    f"{sorted(workspace_settings.SCAN_ENFORCEMENTS)}"
                ),
            )
        out["security_scan_enforcement"] = raw

    # Engine-specific settings, refused rather than stored inert (#1570/#1813).
    #
    # The effective engine is the one being set, or the rule's existing one on a
    # partial update -- reading only `attrs` would let a PATCH that supplies
    # `pulumi-bind-plan` alone sail past on a Terraform rule.
    effective_engine = out.get(
        "engine", (getattr(existing, "engine", "") or "terraform") if existing else "terraform"
    )
    if "pulumi-bind-plan" in attrs:
        if effective_engine != "pulumi":
            raise HTTPException(
                status_code=422,
                detail=(
                    "pulumi-bind-plan applies only to a Pulumi rule; this rule's "
                    f"engine is '{effective_engine}'"
                ),
            )
        out["pulumi_bind_plan"] = workspace_settings.validate_bool(
            attrs["pulumi-bind-plan"], "pulumi-bind-plan"
        )
    if effective_engine == "pulumi":
        # A Pulumi run is not security-scanned at all (`evaluates_security_scans`
        # is False), so templating an enforced scan would record a gate that
        # never runs -- the same reason the bulk path refuses it.
        scan_attr = next(
            (k for k in ("security-scan-enforcement", "security-scan-engine") if k in attrs),
            None,
        )
        if scan_attr is not None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{scan_attr} applies only to a Terraform rule: a Pulumi run is "
                    "not security-scanned, so a scan setting here would never apply"
                ),
            )
        out.setdefault("security_scan_enforcement", "off")

    return out


# ── List ─────────────────────────────────────────────────────────────────


@router.get("/autodiscovery-rules")
async def list_rules(
    request: Request = None,
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List all autodiscovery rules. Admin only."""
    result = await db.execute(
        select(AutodiscoveryRule).order_by(AutodiscoveryRule.created_at.desc())
    )
    rules = result.scalars().all()
    items = [_rule_json(r) for r in rules]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


# ── Create ───────────────────────────────────────────────────────────────


@router.post("/autodiscovery-rules", status_code=201)
async def create_rule(
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Create an autodiscovery rule. Admin only."""
    attrs = body.get("data", {}).get("attributes", {})
    fields = _coerce_attrs(attrs, on_create=True)

    await _validate_connection(db, fields["vcs_connection_id"])
    await _validate_pool(db, fields.get("agent_pool_id"))

    rule = AutodiscoveryRule(**fields)
    db.add(rule)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="An autodiscovery rule with that name already exists for this connection",
        ) from exc
    await db.refresh(rule)
    logger.info(
        "Autodiscovery rule created",
        rule_id=str(rule.id),
        rule_name=rule.name,
        connection_id=str(rule.vcs_connection_id),
        repo_url=rule.repo_url,
        actor=user.email,
    )
    return JSONResponse(status_code=201, content={"data": _rule_json(rule)})


# ── Show ─────────────────────────────────────────────────────────────────


@router.get("/autodiscovery-rules/{rule_id}")
async def show_rule(
    rule_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show one autodiscovery rule. Admin only."""
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found") from None
    rule = await db.get(AutodiscoveryRule, rid)
    if rule is None:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found")
    return JSONResponse(content={"data": _rule_json(rule)})


# ── Update ───────────────────────────────────────────────────────────────


def _bool_option(body: dict, key: str) -> bool:
    value = body.get(key, False)
    if not isinstance(value, bool):
        raise HTTPException(status_code=422, detail=f"{key} must be a boolean")
    return value


def _propagated_changes(
    fields: dict[str, Any], previous: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Previous and new values of the changed propagated fields, by rule attribute name."""
    names = {column: column.replace("_", "-") for column in fields}
    changed = [
        c
        for c in fields
        if names[c] in PROPAGATED_FIELDS and is_changed(names[c], previous[c], fields[c])
    ]
    return {names[c]: previous[c] for c in changed}, {names[c]: fields[c] for c in changed}


async def _save_and_propagate(
    db: AsyncSession,
    rule: AutodiscoveryRule,
    user: AuthenticatedUser,
    fields: dict[str, Any],
    previous: dict[str, Any],
    *,
    dry_run: bool,
) -> dict:
    """Save the rule and propagate it in one transaction; a dry run rolls both back."""
    request_id = structlog.contextvars.get_contextvars().get("request_id", "")
    before, changed = _propagated_changes(fields, previous)
    try:
        await db.flush()
        result = await propagate_rule_update(
            db, rule, before, changed, user, request_id, dry_run=dry_run
        )
        if dry_run:
            await db.refresh(rule)
            body = {"data": _rule_json(rule), "meta": {"propagation": asdict(result)}}
            await db.rollback()
            return jsonable_encoder(body)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=_NAME_CONFLICT) from exc
    except Exception:
        await db.rollback()
        raise
    await db.refresh(rule)
    return jsonable_encoder({"data": _rule_json(rule), "meta": {"propagation": asdict(result)}})


@router.patch("/autodiscovery-rules/{rule_id}")
async def update_rule(
    rule_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Update an autodiscovery rule; `propagate` also applies it to its workspaces. Admin only."""
    propagate = _bool_option(body, "propagate")
    dry_run = _bool_option(body, "dry_run")
    if dry_run and not propagate:
        raise HTTPException(status_code=422, detail="dry_run only applies with propagate")
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found") from None
    rule = await db.get(AutodiscoveryRule, rid)
    if rule is None:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found")

    attrs = body.get("data", {}).get("attributes", {})
    fields = _coerce_attrs(attrs, on_create=False, existing=rule)
    if "vcs_connection_id" in fields:
        await _validate_connection(db, fields["vcs_connection_id"])
    if "agent_pool_id" in fields:
        await _validate_pool(db, fields["agent_pool_id"])
    # A disable → enable transition should re-scan the repo: the rule
    # may have missed changes during the disabled window, so treat the
    # re-enable like a fresh rule. NULL `first_scan_at` is the trigger
    # the poll cycle uses for a full-tree walk (#309).
    if "enabled" in fields and fields["enabled"] and not rule.enabled:
        fields["first_scan_at"] = None
    previous = {k: getattr(rule, k) for k in fields} if propagate else {}
    for k, v in fields.items():
        setattr(rule, k, v)
    if propagate:
        content = await _save_and_propagate(db, rule, user, fields, previous, dry_run=dry_run)
        if not dry_run:
            logger.info(
                "Autodiscovery rule updated and propagated",
                rule_id=content["data"]["id"],
                actor=user.email,
                changed=sorted(fields.keys()),
            )
        return JSONResponse(content=content)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=_NAME_CONFLICT) from exc
    await db.refresh(rule)
    logger.info(
        "Autodiscovery rule updated",
        rule_id=str(rule.id),
        actor=user.email,
        changed=sorted(fields.keys()),
    )
    return JSONResponse(content={"data": _rule_json(rule)})


# ── Delete ───────────────────────────────────────────────────────────────


@router.delete("/autodiscovery-rules/{rule_id}", status_code=204)
async def delete_rule(
    rule_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete an autodiscovery rule. Admin only.

    Workspaces auto-created by this rule keep working — their
    `autodiscovery_rule_id` foreign key is set to NULL on cascade. Future
    poll cycles won't create more workspaces under this rule.
    """
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found") from None
    rule = await db.get(AutodiscoveryRule, rid)
    if rule is None:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found")
    await db.delete(rule)
    await db.commit()
    logger.info(
        "Autodiscovery rule deleted",
        rule_id=rule_id,
        rule_name=rule.name,
        actor=user.email,
    )
    return Response(status_code=204)


# ── Preview / on-demand scan (#311) ──────────────────────────────────────


def _build_transient_rule(fields: dict[str, Any], conn: VCSConnection) -> AutodiscoveryRule:
    """Build an AutodiscoveryRule with the supplied attributes and the
    resolved connection, but never `db.add()` it. The transient rule is
    fed to `_walk_repo_for_rule` + `preview_for_paths` the same way a
    persisted rule would be; nothing is committed.

    Used by `POST /autodiscovery-rules/preview` so operators can iterate
    on pattern + name_template + ignore_patterns against a real repo
    walk *before* saving (otherwise the bug-fix initial-scan path from
    v0.23.4 starts materialising workspaces immediately on save, defeating
    the purpose of a dry-run).
    """
    # The preview object is built from a dict rather than from a stored row, so
    # it validates the operations pair itself (#1966) rather than trusting its
    # caller to have done it. Today `_coerce_attrs` already has, so this is a
    # second check on the same values -- which is the point: a future caller
    # handing this function unvalidated fields would otherwise render a preview
    # of workspaces the API would refuse to create.
    workspace_settings.validate_operations(
        plan_apply=fields.get("plan_apply_enabled", True),
        configure=fields.get("configure_enabled", False),
        helm=fields.get("helm_enabled", False),
    )
    rule = AutodiscoveryRule(
        # The transient rule still needs an id so `preview_for_paths`
        # can flag the `existing_autodiscovered` case meaningfully when
        # the operator already has a saved rule against the same repo.
        id=uuid.uuid4(),
        name=fields.get("name", "preview"),
        vcs_connection_id=conn.id,
        repo_url=fields["repo_url"],
        branch=fields.get("branch", ""),
        pattern=fields["pattern"],
        ignore_patterns=fields.get("ignore_patterns", []),
        name_template=fields.get("name_template", ""),
        enabled=True,
        # Template fields don't affect the preview itself but the model
        # has NOT NULL constraints on some, so populate with reasonable
        # defaults to satisfy the in-memory construction.
        execution_mode=fields.get("execution_mode", "agent"),
        execution_backend=fields.get("execution_backend", "tofu"),
        engine_version=fields.get("engine_version", "1.13"),
        resource_cpu=fields.get("resource_cpu", "1"),
        ee_resource_cpu=fields.get("ee_resource_cpu", ""),
        ee_resource_memory=fields.get("ee_resource_memory", ""),
        parallelism=fields.get("parallelism", DEFAULT_PARALLELISM),
        # No default: absent means the materialised workspace inherits (#2499).
        configure_parallelism=fields.get("configure_parallelism"),
        storage_location=fields.get("storage_location"),
        ansible_version=fields.get("ansible_version", DEFAULT_ANSIBLE_LINE),
        ansible_execution_environment=fields.get("ansible_execution_environment", ""),
        ansible_collections=fields.get("ansible_collections", []),
        # These literals are checked against the model's own column defaults by
        # a gate: a preview that invents its own would show workspaces that are
        # not what saving the rule produces.
        plan_apply_enabled=fields.get("plan_apply_enabled", True),
        configure_enabled=fields.get("configure_enabled", False),
        auto_configure_enabled=fields.get("auto_configure_enabled", False),
        configure_all_hosts=fields.get("configure_all_hosts", False),
        ssh_host_key_policy=fields.get("ssh_host_key_policy", DEFAULT_SSH_HOST_KEY_POLICY),
        dynamic_inventory_enabled=fields.get("dynamic_inventory_enabled", False),
        inventory_scripts_enabled=fields.get("inventory_scripts_enabled", False),
        configure_after_apply=fields.get("configure_after_apply", False),
        config_directory=fields.get("config_directory", ""),
        inventory_paths=fields.get("inventory_paths", []),
        default_playbook=fields.get("default_playbook", ""),
        playbooks=fields.get("playbooks", []),
        default_limit=fields.get("default_limit", ""),
        hard_limit=fields.get("hard_limit", ""),
        resource_memory=fields.get("resource_memory", "2Gi"),
        oidc_audiences=fields.get("oidc_audiences", {}),
        auto_apply_mode=fields.get("auto_apply_mode", "never"),
        labels=fields.get("labels", {}),
        owner_email=fields.get("owner_email"),
        agent_pool_id=fields.get("agent_pool_id"),
    )
    # `_walk_repo_for_rule` reads `rule.vcs_connection`; set it directly
    # since the rule was never loaded through the ORM relationship.
    rule.vcs_connection = conn
    return rule


@router.post("/autodiscovery-rules/preview")
async def preview_unsaved_rule(
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Dry-run for a *prospective* rule — no persistence.

    Body is the same JSON:API attribute shape as `POST /autodiscovery-rules`.
    Validates with the same `_coerce_attrs` path so any validation error
    (trailing-slash pattern, unknown agent pool, etc.) shows up at preview
    time, before the operator commits to creating the rule.

    Admin only.
    """
    from terrapod.services import workspace_autodiscovery_service

    attrs = body.get("data", {}).get("attributes", {})
    fields = _coerce_attrs(attrs, on_create=True)

    # Same connection / pool validation the create path runs.
    conn = await _validate_connection(db, fields["vcs_connection_id"])
    await _validate_pool(db, fields.get("agent_pool_id"))

    rule = _build_transient_rule(fields, conn)
    file_paths, target_branch, _head_sha = await _walk_repo_for_rule(rule)
    preview = await workspace_autodiscovery_service.preview_for_paths(db, rule, file_paths)
    return JSONResponse(
        content={
            "data": {
                "type": "autodiscovery-rule-previews",
                "attributes": {
                    "ref": target_branch,
                    "files-walked": len(file_paths),
                    "entries": preview,
                },
            }
        }
    )


async def _walk_repo_for_rule(rule: AutodiscoveryRule) -> tuple[list[str], str, str | None]:
    """Resolve the rule's target branch and return every file path in the
    repo at that branch.

    Lifted out so /preview and /scan share one provider-touching call.
    Raises HTTPException on any user-facing failure (bad repo URL, can't
    reach the provider, provider truncated the tree). Returns
    (file_paths, resolved_branch, head_sha) on success; head_sha is None
    when the branch head could not be resolved.
    """
    # Imports local to keep the router's import surface narrow.
    from terrapod.services import github_service, gitlab_service

    conn = rule.vcs_connection
    if conn is None:
        raise HTTPException(
            status_code=422,
            detail="rule has no VCS connection — cannot scan",
        )

    if conn.provider == "gitlab":
        owner_repo = gitlab_service.parse_repo_url(rule.repo_url)
    elif conn.provider == "github":
        owner_repo = github_service.parse_repo_url(rule.repo_url)
    else:
        raise HTTPException(
            status_code=422,
            detail=f"unknown VCS provider: {conn.provider!r}",
        )
    if owner_repo is None:
        raise HTTPException(
            status_code=422,
            detail=f"cannot parse repo URL: {rule.repo_url!r}",
        )
    owner, repo = owner_repo

    # Resolve the rule's target branch — default-branch lookup if unset.
    target_branch = rule.branch
    if not target_branch:
        try:
            if conn.provider == "gitlab":
                target_branch = await gitlab_service.get_default_branch(conn, owner, repo) or ""
            else:
                target_branch = (
                    await github_service.get_repo_default_branch(conn, owner, repo) or ""
                )
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"failed to resolve default branch from VCS provider: {exc}",
            ) from exc
        if not target_branch:
            raise HTTPException(
                status_code=502,
                detail="VCS provider returned no default branch",
            )

    try:
        if conn.provider == "gitlab":
            file_paths = await gitlab_service.list_repo_tree(conn, owner, repo, target_branch)
        else:
            file_paths = await github_service.list_repo_tree(conn, owner, repo, target_branch)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"failed to list repository tree: {exc}",
        ) from exc

    if file_paths is None:
        # Provider truncated (GitHub > 100k entries, GitLab > 20k).
        # Distinct from a regular error so the UI can render a specific
        # "too large to scan" hint.
        raise HTTPException(
            status_code=413,
            detail=(
                "repository tree was truncated by the VCS provider — "
                "the repo is too large to scan in one pass. "
                "Autodiscovery will continue to pick up changes as they "
                "land on the tracked branch."
            ),
        )

    # Resolve the tracked-branch HEAD so /scan can baseline new
    # workspaces (#313) — same rationale as the poller. None on
    # failure: callers fall back to the prior NULL-seed behaviour.
    try:
        if conn.provider == "gitlab":
            head_sha = await gitlab_service.get_branch_sha(conn, owner, repo, target_branch)
        else:
            head_sha = await github_service.get_repo_branch_sha(conn, owner, repo, target_branch)
    except Exception:
        head_sha = None

    return file_paths, target_branch, head_sha


@router.get("/autodiscovery-rules/{rule_id}/preview")
async def preview_rule(
    rule_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Dry-run: walk the repo and return what *would* be created.

    No side effects. Admin only. Used by the UI's "Preview" action to
    let operators see which workspaces a rule would materialise before
    letting it loose on a monorepo.
    """
    from terrapod.services import workspace_autodiscovery_service

    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found") from None
    rule = await db.get(AutodiscoveryRule, rid)
    if rule is None:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found")

    file_paths, target_branch, _head_sha = await _walk_repo_for_rule(rule)
    preview = await workspace_autodiscovery_service.preview_for_paths(db, rule, file_paths)
    return JSONResponse(
        content={
            "data": {
                "type": "autodiscovery-rule-previews",
                "attributes": {
                    "ref": target_branch,
                    "files-walked": len(file_paths),
                    "entries": preview,
                },
            }
        }
    )


@router.post("/autodiscovery-rules/{rule_id}/scan")
async def scan_rule(
    rule_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """On-demand full-repo scan + materialise.

    Same walk as `/preview` but actually creates workspaces via the
    existing `autodiscover_for_paths` machinery (idempotent, collision-
    safe). Returns counts so the UI can show a clean confirmation.

    Works regardless of the rule's `enabled` flag — this is an explicit
    operator action, not a polling consequence. Admin only.
    """
    from terrapod.services import workspace_autodiscovery_service

    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found") from None
    rule = await db.get(AutodiscoveryRule, rid)
    if rule is None:
        raise HTTPException(status_code=404, detail="autodiscovery rule not found")

    file_paths, target_branch, head_sha = await _walk_repo_for_rule(rule)
    # autodiscover_for_paths skips rules with enabled=False; force-enable
    # locally for the duration of this call so the explicit /scan action
    # doesn't silently no-op on a disabled rule. The returned list is
    # *newly-created* workspaces only — existing rows that the rule
    # would map to are bound silently and excluded from the result.
    original_enabled = rule.enabled
    rule.enabled = True
    try:
        created = await workspace_autodiscovery_service.autodiscover_for_paths(
            db, [rule], file_paths, baseline_sha=head_sha
        )
    finally:
        rule.enabled = original_enabled
    await db.commit()
    logger.info(
        "Autodiscovery on-demand scan complete",
        rule_id=rule_id,
        rule_name=rule.name,
        ref=target_branch,
        files_walked=len(file_paths),
        workspaces_created=len(created),
        actor=user.email,
    )
    return JSONResponse(
        content={
            "data": {
                "type": "autodiscovery-rule-scans",
                "attributes": {
                    "ref": target_branch,
                    "files-walked": len(file_paths),
                    "workspaces-created": len(created),
                    "workspace-ids": [f"ws-{ws.id}" for ws in created],
                },
            }
        }
    )
