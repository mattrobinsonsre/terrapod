"""Override the gates holding one run and move it on: one path for the routes and the PR verb.

Each gate's own service claims its row under a lock. Who released each gate, and why, is
recorded on `runs.gate_overrides`; the audit row carries the same reason as prose (#2744).
"""

import json
import re
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import cast, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.auth import capabilities as cap
from terrapod.db.models import Run, TaskStage, Workspace, now_utc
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

#: The longest reason that is STORED, by both writers: `_stored_reason` applies it
#: to the audit row's prose and to `runs.gate_overrides` alike (#2744). The pull
#: request surface truncates further for display, which is its own concern.
MAX_REASON = 500


class OverrideReasonRequired(ValueError):
    """No reason was given for releasing a gate (#2749).

    A dedicated type rather than a bare `ValueError`, so a router can answer 422
    naming the field and the comment path can reply in its own words, while
    neither restates the rule.

    Raised from `_apply`, which every path goes through, rather than at the five
    call sites -- and `reason` is a REQUIRED keyword on both public entry points
    with no default, because a default makes the bypass the default and every
    test takes it.

    Why required at all: an override is the deliberate release of a failed
    policy, scan or AI-policy gate, so "why" is the most audit-relevant fact
    about it. It used to be optional, and the asymmetry that followed was the
    defect: the comment path passed one and the four routes could not, so the
    same act through the browser and through a pull-request comment produced
    different records -- and the better record came from the less obvious door.
    """


_REQUEST_ORIGIN = "api"
_COMMENT_ORIGIN = "pr_comment"
_FINAL_BOUNDARY = {"queued": "pre_plan", "planned": "pre_apply"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _stored_reason(reason: str) -> str:
    """The reason as it is STORED, by both writers, so they cannot disagree.

    The pull request surface sanitises further before showing it (backticks and
    mentions removed, 80 characters); that is a display concern and stays there.
    """
    return _CONTROL.sub(" ", reason).strip()[:MAX_REASON]


@dataclass(frozen=True)
class OverrideResult:
    """`refused` pairs a gate with the capability lacking; `final` gates no override can change."""

    overridden: tuple[str, ...]
    refused: tuple[tuple[str, str], ...]
    final: tuple[str, ...]
    run_status: str
    records: Mapping[str, Any] = field(default_factory=dict, compare=False)


def _require_reason(reason: str) -> None:
    """Refuse an override with no reason, before any work (#2749).

    Called at the top of BOTH public entry points rather than only in `_apply`,
    which is where it started: `override` takes the run lock and runs `_holding`
    -- a query per gate service -- before it reaches `_apply`, so a reason-less
    comment paid for all of that before being refused. `_apply` keeps the check
    as a backstop so a future third entry point cannot miss it.
    """
    if not _stored_reason(reason):
        raise OverrideReasonRequired(
            "An override needs a reason: it is the deliberate release of a failed "
            "gate, and the reason is what the audit record is for."
        )


async def override(
    db: AsyncSession,
    run: Run,
    ws: Workspace,
    principal: AuthenticatedUser,
    *,
    origin: str,
    reason: str,
    vcs_login: str = "",
    vcs_user_id: str = "",
) -> OverrideResult:
    """Override every gate holding the run that `principal`'s live capabilities on `ws` allow."""
    _require_reason(reason)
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
    reason: str,
) -> OverrideResult:
    """A route's form: the named `gates`, whose capability the route has already enforced."""
    _require_reason(reason)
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
    # The backstop. Both public entry points check first, so this fires only for a
    # caller that reached `_apply` another way -- which is what makes it worth
    # keeping rather than trusting the two above.
    _require_reason(reason)
    # Take the run row BEFORE any gate row, on BOTH paths. `override` already holds
    # it; `override_gates` -- the four HTTP routes -- did not, and recording the
    # release writes to `runs` at the end. Without this the two paths acquire `runs`
    # and the gate rows in OPPOSITE orders, which deadlocks: the verb holds the run
    # and waits for the AI policy row while the route holds that row and waits for
    # the run. `TestAnUnruledAIGateRacedByTheRoute` is that race, and it caught this.
    #
    # Re-locking inside `override`'s transaction is a no-op, so the cost falls only
    # on the routes, which now serialise against a concurrent override of the same
    # run -- the behaviour the verb already had.
    # The result is deliberately DISCARDED: this lock exists for acquisition order,
    # not to decide anything. Returning an empty `OverrideResult` here instead would
    # hand the four HTTP routes a `records` dict with no entry for the gate they
    # named -- and each indexes it unguarded (`records[POLICY]`, `records[AI_POLICY]`
    # ...), so a run deleted between the route's own load and this lock became a
    # KeyError and an HTTP 500. `_apply` had no early return before this lock, so
    # that shape would have been introduced by it rather than found. A vanished run
    # now behaves exactly as it did before, which is the pre-existing question and
    # not this change's to answer.
    await db.execute(_lock_statement(run.id))
    records: dict[str, Any] = {}
    released: list[str] = []
    for gate in allowed:
        records[gate], won = await _override_one(db, run, ws, gate, actor[0], named)
        if won:
            released.append(gate)
    overridden = tuple(released)

    if overridden:
        # Same commit as the release, so a failure to move the run on afterwards
        # cannot leave a released gate with no record of who released it.
        await _record_overrides(db, run, overridden, actor, origin, reason)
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
    parts.append(f"reason: {_stored_reason(reason)}")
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


async def _record_overrides(
    db: AsyncSession,
    run: Run,
    gates: tuple[str, ...],
    actor: tuple[str, str, str],
    origin: str,
    reason: str,
) -> None:
    """Record who released each of `gates` on `run.gate_overrides`, and why.

    One statement, merging with jsonb `||` rather than reading the column and
    writing it back. `override` holds the run `FOR UPDATE`, but `override_gates`
    -- the four HTTP routes -- does not, so two concurrent overrides of DIFFERENT
    gates would lose one under a read-modify-write. Keying on the gate makes `||`
    a merge, so the atomicity is the statement's own.

    Written for every origin. No Terrapod email reaches the column -- see its own
    comment on the model for why that is structural rather than a convention.

    `run.gate_overrides` on the caller's instance is deliberately left stale:
    nothing reads it there, and assigning to it would make the attribute dirty
    and race this statement at the next flush.
    """
    _, login, user_id = actor
    at = now_utc().isoformat()
    stored = _stored_reason(reason)
    payload = {
        gate: {
            "login": login,
            "user_id": user_id,
            "reason": stored,
            "origin": origin,
            "at": at,
        }
        for gate in gates
    }
    await db.execute(
        update(Run)
        .where(Run.id == run.id)
        .values(
            gate_overrides=Run.gate_overrides.op("||", return_type=JSONB)(
                cast(literal(json.dumps(payload)), JSONB)
            )
        )
    )


async def comment_overriders(db: AsyncSession, run_id) -> dict[str, tuple[str, str]]:
    """Gate -> `(VCS login, reason)` of the PR-comment override that released it.

    Read from `runs.gate_overrides`. This used to parse the `run.override` audit
    row's human-readable `detail` back out, which made an operator-facing
    message's wording a wire contract and expired the attribution with
    `audit.retention_days` (#2744).

    Every origin is recorded on the column, so this filters to the comment path:
    an API or UI override carries no VCS login, and the status comment has never
    claimed to attribute those. A gate this module does not know is ignored, so a
    retired gate name in an old row cannot reach the pull request.
    """
    recorded = (
        await db.execute(select(Run.gate_overrides).where(Run.id == run_id))
    ).scalar_one_or_none() or {}
    out: dict[str, tuple[str, str]] = {}
    for gate, rec in recorded.items():
        if (
            gate in GATE_CAPABILITY
            and isinstance(rec, dict)
            and rec.get("origin") == _COMMENT_ORIGIN
        ):
            out[gate] = (rec.get("login") or "", rec.get("reason") or "")
    return out
