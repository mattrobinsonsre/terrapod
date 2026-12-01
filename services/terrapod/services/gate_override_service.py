"""Override the gates holding one run and move it on: one path for the routes and the PR verb.

Each gate's own service claims its row under a lock; a reason is kept only in the audit row.
"""

import re
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.auth import capabilities as cap
from terrapod.db.models import AuditLog, Run, TaskStage, Workspace
from terrapod.services import (
    ai_policy_service,
    audit_service,
    policy_check_service,
    policy_set_service,
    run_service,
    run_task_service,
    security_scan_service,
)
from terrapod.services.workspace_rbac_service import resolve_workspace_capabilities_for

# The `blocked-by` vocabulary, in the order `complete_plan` evaluates the gates.
RUN_TASK = "run-task"
POLICY = "policy"
SECURITY_SCAN = "security-scan"
AI_POLICY = "ai-policy"

#: The capability each gate needs to be overridden.
GATE_CAPABILITY: dict[str, str] = {
    RUN_TASK: cap.RUN_TASK_MANAGE,
    POLICY: cap.RUN_OVERRIDE,
    SECURITY_SCAN: cap.RUN_OVERRIDE,
    AI_POLICY: cap.RUN_OVERRIDE,
}

#: The gate each TFE policy check covers.
CHECK_GATE: dict[str, str] = {
    policy_check_service.OPA: POLICY,
    policy_check_service.SCAN: SECURITY_SCAN,
}

#: The longest reason the audit row keeps.
MAX_REASON = 500

_REQUEST_ORIGIN = "api"
_COMMENT_ORIGIN = "pr_comment"
# What `_read_detail` parses out of `_audit_entry`'s detail; a round-trip test pins both.
_GATES_PREFIX = "gates: "
_REASON_PART = "; reason: "
_FINAL_BOUNDARY = {"queued": "pre_plan", "planned": "pre_apply"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


@dataclass(frozen=True)
class OverrideResult:
    """`refused` pairs a gate with the capability lacking; `final` gates no override can change."""

    overridden: tuple[str, ...]
    refused: tuple[tuple[str, str], ...]
    final: tuple[str, ...]
    run_status: str
    records: Mapping[str, Any] = field(default_factory=dict, compare=False)


async def override(
    db: AsyncSession,
    run: Run,
    ws: Workspace,
    principal: AuthenticatedUser,
    *,
    origin: str,
    reason: str = "",
    vcs_login: str = "",
    vcs_user_id: str = "",
) -> OverrideResult:
    """Override every gate holding the run that `principal`'s live capabilities on `ws` allow."""
    locked = await _lock(db, run)
    if locked is None:
        await db.rollback()
        return OverrideResult((), (), (), run.status)
    candidates, final = await _holding(db, locked)
    caps = set(await resolve_workspace_capabilities_for(db, principal, ws))
    refused = tuple((g, GATE_CAPABILITY[g]) for g in candidates if GATE_CAPABILITY[g] not in caps)
    allowed = [g for g in candidates if GATE_CAPABILITY[g] in caps]
    actor = (principal.email, vcs_login, vcs_user_id)
    return await _apply(
        db, locked, ws, actor, allowed, origin=origin, reason=reason, refused=refused, final=final
    )


async def override_gates(
    db: AsyncSession,
    run: Run,
    ws: Workspace | None,
    user: AuthenticatedUser,
    gates: Collection[str],
    *,
    caps: Collection[str],
    origin: str,
    reason: str = "",
) -> OverrideResult:
    """A route's form: the named `gates`, whose capability the route has already enforced."""
    unknown = set(gates) - GATE_CAPABILITY.keys()
    if unknown:
        raise ValueError(f"unknown gate(s): {', '.join(sorted(unknown))}")
    missing = [f"{g} needs {GATE_CAPABILITY[g]}" for g in gates if GATE_CAPABILITY[g] not in caps]
    if missing:
        raise RuntimeError(f"caller did not check the capability: {'; '.join(missing)}")
    actor = (user.email, "", "")
    return await _apply(db, run, ws, actor, list(gates), origin=origin, reason=reason, named=True)


async def _apply(
    db: AsyncSession,
    run: Run,
    ws: Workspace | None,
    actor: tuple[str, str, str],
    allowed: list[str],
    *,
    origin: str,
    reason: str,
    refused: tuple[tuple[str, str], ...] = (),
    final: tuple[str, ...] = (),
    named: bool = False,
) -> OverrideResult:
    records: dict[str, Any] = {}
    released: list[str] = []
    for gate in allowed:
        records[gate], won = await _override_one(db, run, ws, gate, actor[0], named)
        if won:
            released.append(gate)
    overridden = tuple(released)

    if overridden and origin != _REQUEST_ORIGIN:
        audit_service.add_audit_events(
            db, [_audit_entry(run, actor, overridden, refused, reason, origin)]
        )
    await db.commit()

    if run.status == "planning" and (overridden or named):
        run = await run_service.complete_plan(db, run)
        await db.commit()

    return OverrideResult(overridden, refused, final, run.status, records)


def _lock_statement(run_id: uuid.UUID):
    # NO KEY UPDATE: excludes other overrides and status writes, not a gate insert's FK check.
    return (
        select(Run)
        .where(Run.id == run_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


async def _lock(db: AsyncSession, run: Run) -> Run | None:
    # populate_existing: the caller's instance may be stale (expire_on_commit=False).
    return (await db.execute(_lock_statement(run.id))).scalar_one_or_none()


async def _holding(db: AsyncSession, run: Run) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(overridable gates holding the run, final gates holding it)`."""
    if not run_service.is_held_at_gate(run):
        boundary = _FINAL_BOUNDARY.get(run.status)
        if boundary is None or boundary in run_task_service.OVERRIDABLE_STAGES:
            return (), ()
        stage = await run_task_service._existing_stage(db, run.id, boundary)
        return (), ((RUN_TASK,) if stage is not None and stage.status == "failed" else ())

    holding: list[str] = []
    stage = await run_task_service._existing_stage(db, run.id, "post_plan")
    if stage is not None and stage.status == "failed":
        holding.append(RUN_TASK)
    stage_holds = stage is not None and stage.status not in ("passed", "overridden")
    if await policy_set_service.run_is_policy_blocked(db, run.id):
        holding.append(POLICY)
    if await security_scan_service.run_is_scan_blocked(db, run.id):
        holding.append(SECURITY_SCAN)
    if await ai_policy_service.run_is_held_by_ai_policy(db, run):
        # Unruled counts only when it is what holds the run, as the AI route releases it.
        if (
            not (holding or stage_holds)
            or await ai_policy_service.get_evaluation(db, run.id) is not None
        ):
            holding.append(AI_POLICY)
    return tuple(holding), ()


async def _failed_post_plan_stage(db: AsyncSession, run: Run) -> TaskStage | None:
    stage = await run_task_service._existing_stage(db, run.id, "post_plan")
    return stage if stage is not None and stage.status == "failed" else None


async def _override_one(
    db: AsyncSession, run: Run, ws: Workspace | None, gate: str, email: str, named: bool
) -> tuple[Any, bool]:
    """`(what the gate's service returned, whether this call released the gate)`."""
    if gate == RUN_TASK:
        stage = await _failed_post_plan_stage(db, run)
        try:
            ts = None if stage is None else await run_task_service.override_stage(db, stage.id)
        except ValueError:
            ts = None  # another caller overrode it first
        return ts, ts is not None
    if gate == AI_POLICY:
        ws = ws or await db.get(Workspace, run.workspace_id)
        kw = {"run_id": run.id, "actor": email}
        kw["enforcement_level"] = ai_policy_service.effective_enforcement(ws)
        if named:
            # The routes' entry point; its row lock means a lost race keeps the winner's name.
            row = await ai_policy_service.override(db, **kw)
            return row, getattr(row, "overridden_by", None) == email
        return await ai_policy_service.claim_override(db, **kw)
    kind = policy_check_service.OPA if gate == POLICY else policy_check_service.SCAN
    count = await policy_check_service.override_check(db, run, kind, email)
    return count, bool(count)


def _audit_entry(
    run: Run,
    actor: tuple[str, str, str],
    overridden: tuple[str, ...],
    refused: tuple[tuple[str, str], ...],
    reason: str,
    origin: str,
) -> dict:
    email, login, user_id = actor
    parts = [f"gates: {', '.join(overridden)}"]
    if refused:
        parts.append(f"refused: {', '.join(f'{g} (needs {c})' for g, c in refused)}")
    if run.vcs_commit_sha:
        parts.append(f"sha {run.vcs_commit_sha[:7]}")
    if run.vcs_pull_request_number:
        parts.append(f"PR #{run.vcs_pull_request_number}")
    parts.append(f"reason: {_CONTROL.sub(' ', reason).strip()[:MAX_REASON]}")
    return {
        "actor_email": email,
        "action": "run.override",
        "resource_type": "run",
        "resource_id": f"run-{run.id}",
        "status_code": 200,
        "actor_type": "vcs_user" if user_id else "terrapod_user",
        "origin": origin,
        "actor_login": login,
        "actor_id": user_id,
        "detail": "; ".join(parts),
    }


def _read_detail(detail: str) -> tuple[tuple[str, ...], str]:
    """`(gates, reason)` back out of `_audit_entry`'s detail; the reason is last."""
    head, _, reason = detail.partition(_REASON_PART)
    first = head.split("; ", 1)[0]
    if not first.startswith(_GATES_PREFIX):
        return (), ""
    gates = tuple(g for g in first[len(_GATES_PREFIX) :].split(", ") if g in GATE_CAPABILITY)
    return gates, reason.strip()


async def comment_overriders(db: AsyncSession, run_id) -> dict[str, tuple[str, str]]:
    """Gate -> `(VCS login, reason)` of the PR-comment override that released it.

    Read from the audit rows this module writes, so nothing else stores a reason;
    an API or UI override has none and is absent.
    """
    rows = await db.execute(
        select(AuditLog.actor_login, AuditLog.detail)
        .where(
            AuditLog.resource_type == "run",
            AuditLog.resource_id == f"run-{run_id}",
            AuditLog.action == "run.override",
            AuditLog.origin == _COMMENT_ORIGIN,
        )
        .order_by(AuditLog.timestamp.asc(), AuditLog.id.asc())
    )
    out: dict[str, tuple[str, str]] = {}
    for login, detail in rows.all():
        gates, reason = _read_detail(detail or "")
        for gate in gates:
            out[gate] = (login or "", reason)
    return out
