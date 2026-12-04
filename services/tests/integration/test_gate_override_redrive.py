"""Integration: overriding a held run's gates moves it on, once (real Postgres).

The services tests pin the function with mocks. This drives the real rows: a
pull-request run held by a mandatory policy set, the run-row lock that makes a
stale or concurrent override a no-op, and the PR's aggregate `policy` verdict,
which is recomputed from the same rows by the existing commit-status path.
"""

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from terrapod.auth import capabilities as cap
from terrapod.config import settings
from terrapod.db.models import (
    AIPolicyEvaluation,
    AuditLog,
    PolicyEvaluation,
    PolicySet,
    Run,
    SecurityScanResult,
    TaskStage,
    VCSConnection,
    Workspace,
)
from terrapod.db.session import get_db_session
from terrapod.services import (
    ai_policy_service,
    policy_set_service,
    run_task_service,
    security_scan_service,
)
from terrapod.services import gate_override_service as svc
from terrapod.services.vcs_aggregate_post import collect_head_rows
from terrapod.services.vcs_aggregate_status import PREvaluation, aggregate
from terrapod.services.vcs_pr_decisions import repo_scope
from tests.integration.conftest import AUTH, admin_user, set_auth

pytestmark = pytest.mark.integration

HEAD = "c" * 40
PR = 11
SCOPE = repo_scope(SimpleNamespace(provider="github", server_url=""), "acme/infra")
OVERRIDE = {cap.RUN_READ, cap.RUN_OVERRIDE}
EVERYTHING = OVERRIDE | {cap.RUN_TASK_MANAGE}
ALICE = admin_user("alice@example.com")
VCS = {"vcs_login": "alice", "vcs_user_id": "4242"}


async def _held(
    *, failed_task: bool = False, run_status: str = "planning", policy: bool = True
) -> tuple[uuid.UUID, str]:
    """A PR run on a workspace a mandatory policy set holds, as `complete_plan` leaves it."""
    tag = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)
    async with get_db_session() as db:
        conn = VCSConnection(
            provider="github",
            name=f"ovr-{tag}",
            server_url="",
            token="x",
            status="active",
            github_installation_id=int(tag[:7], 16),
        )
        db.add(conn)
        await db.flush()
        ws = Workspace(
            name=f"ovr-{tag}",
            vcs_connection_id=conn.id,
            vcs_repo_url="https://github.com/acme/infra",
            vcs_branch="main",
        )
        ps = PolicySet(name=f"deny-{tag}", enforcement_level="mandatory", global_scope=policy)
        db.add_all([ws, ps])
        await db.flush()
        run = Run(
            workspace_id=ws.id,
            created_by="tests",
            source="vcs",
            vcs_pull_request_number=PR,
            vcs_commit_sha=HEAD,
            status=run_status,
            plan_started_at=now,
            plan_finished_at=now,
            has_changes=True,
        )
        db.add(run)
        await db.flush()
        if policy:
            db.add(
                PolicyEvaluation(
                    run_id=run.id,
                    policy_set_id=ps.id,
                    policy_set_name=ps.name,
                    enforcement_level="mandatory",
                    outcome="failed",
                )
            )
        if failed_task:
            db.add(TaskStage(run_id=run.id, stage="post_plan", status="failed"))
        await db.commit()
        return run.id, ws.name


async def _override(rid: uuid.UUID, caps=None) -> svc.OverrideResult:
    """The verb's form; `caps` stands in for a role without every capability."""
    async with get_db_session() as db:
        run = await db.get(Run, rid)
        ws = await db.get(Workspace, run.workspace_id)
        with contextlib.ExitStack() as stack:
            if caps is not None:
                stack.enter_context(
                    patch.object(
                        svc, "resolve_workspace_capabilities_for", AsyncMock(return_value=caps)
                    )
                )
            return await svc.override(
                db, run, ws, ALICE, reason="reviewed", origin="pr_comment", **VCS
            )


async def _override_by_route(rid: uuid.UUID, gate: str, email: str) -> svc.OverrideResult:
    """What a route does: its own caller-checked caps, the named gate, origin api."""
    async with get_db_session() as db:
        run = await db.get(Run, rid)
        ws = await db.get(Workspace, run.workspace_id)
        return await svc.override_gates(
            db,
            run,
            ws,
            admin_user(email),
            (gate,),
            caps=EVERYTHING,
            origin="api",
            reason="accepted for this test",
        )


async def _status(rid: uuid.UUID) -> str:
    async with get_db_session() as db:
        return (await db.execute(select(Run.status).where(Run.id == rid))).scalar_one()


async def _audit_rows(rid: uuid.UUID) -> list[AuditLog]:
    async with get_db_session() as db:
        q = select(AuditLog).where(
            AuditLog.action == "run.override", AuditLog.resource_id == f"run-{rid}"
        )
        return list((await db.execute(q)).scalars().all())


async def _policy_verdict(ws_name: str) -> str:
    complete = PREvaluation(
        complete=True,
        affected=(ws_name,),
        not_evaluated=(),
        undecided=(),
        fork_skipped=(),
        apply_then_merge_candidate=False,
    )
    async with get_db_session() as db:
        return aggregate(await collect_head_rows(db, SCOPE, PR, HEAD), complete).policy.state


def _planned_statuses(enqueue: AsyncMock, rid: uuid.UUID) -> list[dict]:
    return [
        c.args[1]
        for c in enqueue.await_args_list
        if len(c.args) == 2
        and c.args[0] == "vcs_commit_status"
        and c.args[1]["run_id"] == str(rid)
        and c.args[1]["target_status"] == "planned"
    ]


@pytest.fixture(autouse=True)
def _tfe_vocabulary():
    """A failed post-plan task holds the run (rather than erroring it) only here."""
    with patch.object(settings.runs, "tfe_post_plan_decisions", True):
        yield


@pytest.fixture
def enqueue():
    with patch("terrapod.services.scheduler.enqueue_trigger", AsyncMock(return_value=True)) as m:
        yield m


class TestAHeldRunIsReleased:
    async def test_override_plans_the_run_and_the_policy_aggregate_turns_green(self, app, enqueue):
        rid, ws_name = await _held()
        assert await _policy_verdict(ws_name) == "failure"

        result = await _override(rid)

        assert result.overridden == ("policy",)
        assert result.run_status == "planned"
        assert await _status(rid) == "planned"
        # The commit-status trigger is what makes the existing aggregate path
        # recompute and post `policy` for the PR head.
        (payload,) = _planned_statuses(enqueue, rid)
        assert payload["workspace_id"]
        assert await _policy_verdict(ws_name) == "success"

    async def test_who_and_why_are_in_the_audit_row_and_overridden_by(self, app, enqueue):
        rid, _ = await _held()
        await _override(rid)

        (row,) = await _audit_rows(rid)
        assert (row.actor_type, row.origin, row.actor_login, row.actor_id, row.actor_email) == (
            "vcs_user",
            "pr_comment",
            "alice",
            "4242",
            "alice@example.com",
        )
        assert "reviewed" in row.detail and "policy" in row.detail
        async with get_db_session() as db:
            by = await db.scalar(
                select(PolicyEvaluation.overridden_by).where(PolicyEvaluation.run_id == rid)
            )
        assert by == "alice@example.com"

    async def test_the_route_moves_the_run_on_through_the_same_function(self, app, client, enqueue):
        set_auth(app, admin_user())
        rid, _ = await _held()

        resp = await client.post(
            f"/api/v1/runs/run-{rid}/actions/override-policy",
            headers=AUTH,
            json={"data": {"attributes": {"reason": "reviewed for this test"}}},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["meta"] == {"overridden": 1, "run-status": "planned"}
        assert len(_planned_statuses(enqueue, rid)) == 1
        # The request itself is audited by the middleware; no second row.
        assert await _audit_rows(rid) == []

    async def test_a_request_with_no_reason_is_refused_over_http(self, app, client, enqueue):
        """The requirement through the whole chain, not just the service (#2749).

        The handler is registered on the app rather than caught per route, so this
        is the only test that proves an override with no reason reaches a caller
        as a 422 rather than a 500 -- and that nothing was released on the way.
        """
        set_auth(app, admin_user())
        rid, _ = await _held()

        resp = await client.post(f"/api/v1/runs/run-{rid}/actions/override-policy", headers=AUTH)

        assert resp.status_code == 422, resp.text
        assert "reason" in resp.json()["detail"].lower()
        # Refused BEFORE anything was released: the run is still held.
        assert _planned_statuses(enqueue, rid) == []


class TestNothingHappensTwice:
    async def test_already_overridden_is_a_no_op(self, app, enqueue):
        rid, _ = await _held()
        await _override(rid)
        enqueue.reset_mock()

        again = await _override(rid)

        assert again == svc.OverrideResult((), (), (), "planned")
        assert enqueue.await_count == 0
        assert len(await _audit_rows(rid)) == 1

    async def test_two_overrides_at_once_release_and_audit_once(self, app, enqueue):
        rid, _ = await _held()
        real, arrived, both = svc._holding, [], asyncio.Event()

        async def _meet(db, run):
            # Without the row lock both callers get here and look before either writes.
            out = await real(db, run)
            arrived.append(1)
            if len(arrived) == 2:
                both.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(both.wait(), 2)
            return out

        with patch.object(svc, "_holding", _meet):
            first, second = await asyncio.gather(_override(rid), _override(rid))

        assert sorted([first.overridden, second.overridden]) == [(), ("policy",)]
        assert len(_planned_statuses(enqueue, rid)) == 1
        assert len(await _audit_rows(rid)) == 1
        assert await _status(rid) == "planned"

    async def test_a_stale_run_is_re_read_and_left_alone(self, app, enqueue):
        rid, _ = await _held()
        async with get_db_session() as db:
            stale = await db.get(Run, rid)
            ws = await db.get(Workspace, stale.workspace_id)
            async with get_db_session() as other:
                (await other.get(Run, rid)).status = "discarded"
                await other.commit()
            assert stale.status == "planning"

            result = await svc.override(
                db, stale, ws, ALICE, origin="pr_comment", reason="accepted for this test"
            )

        assert result == svc.OverrideResult((), (), (), "discarded")
        async with get_db_session() as db:
            by = await db.scalar(
                select(PolicyEvaluation.overridden_by).where(PolicyEvaluation.run_id == rid)
            )
        assert by is None
        assert await _audit_rows(rid) == []


class TestWhatCannotBeOverridden:
    async def test_a_final_pre_apply_failure_is_reported_not_overridden(self, app, enqueue):
        rid, _ = await _held(run_status="planned")
        async with get_db_session() as db:
            db.add(TaskStage(run_id=rid, stage="pre_apply", status="failed"))
            await db.commit()

        result = await _override(rid)

        assert result == svc.OverrideResult((), (), ("run-task",), "planned")
        async with get_db_session() as db:
            stage = await db.scalar(select(TaskStage.status).where(TaskStage.run_id == rid))
        assert stage == "failed"

    async def test_a_gate_without_the_capability_is_refused_and_still_holds(self, app, enqueue):
        rid, _ = await _held(failed_task=True)

        result = await _override(rid, caps=OVERRIDE)

        assert result.refused == (("run-task", cap.RUN_TASK_MANAGE),)
        assert result.overridden == ("policy",)
        assert result.run_status == "planning"
        assert await _status(rid) == "planning"
        async with get_db_session() as db:
            stage = await db.scalar(select(TaskStage.status).where(TaskStage.run_id == rid))
            held = await db.scalar(
                select(func.count())
                .select_from(PolicyEvaluation)
                .where(PolicyEvaluation.run_id == rid, PolicyEvaluation.overridden_by.is_(None))
            )
        assert (stage, held) == ("failed", 0)
        assert _planned_statuses(enqueue, rid) == []

    async def test_with_both_capabilities_both_gates_go_and_the_run_plans(self, app, enqueue):
        rid, _ = await _held(failed_task=True)

        result = await _override(rid)

        assert result.overridden == ("run-task", "policy")
        assert result.run_status == "planned"


@pytest.fixture
def ai_gate():
    """Turn the AI gate on deployment-wide; the test sets the enforcement level."""
    policy = settings.ai_summary.policy
    before = (policy.enabled, policy.enforcement_level, policy.risk_threshold)
    policy.enabled, policy.enforcement_level, policy.risk_threshold = True, "mandatory", "high"
    yield policy
    policy.enabled, policy.enforcement_level, policy.risk_threshold = before


async def _ai_verdict(rid: uuid.UUID, *, enforcement: str = "mandatory") -> None:
    async with get_db_session() as db:
        db.add(
            AIPolicyEvaluation(
                run_id=rid,
                enforcement_level=enforcement,
                outcome="failed",
                verdict={"decision": "deny"},
                risk_level="high",
            )
        )
        await db.commit()


async def _ai_row(rid: uuid.UUID) -> AIPolicyEvaluation | None:
    async with get_db_session() as db:
        q = select(AIPolicyEvaluation).where(AIPolicyEvaluation.run_id == rid)
        return (await db.execute(q)).scalar_one_or_none()


class TestTheAIGate:
    async def test_an_unruled_ai_gate_behind_policy_is_not_overridden(self, app, enqueue, ai_gate):
        rid, _ = await _held()

        result = await _override(rid)

        assert result.overridden == ("policy",)
        assert await _ai_row(rid) is None
        # The re-drive now waits on the AI verdict, exactly as before the override.
        assert await _status(rid) == "planning"

    async def test_an_unruled_ai_gate_that_alone_holds_is_released(self, app, enqueue, ai_gate):
        rid, _ = await _held(policy=False)

        result = await _override(rid)

        assert result.overridden == ("ai-policy",)
        assert (await _ai_row(rid)).overridden_by == "alice@example.com"
        assert result.run_status == "planned"

    async def test_a_mandatory_deny_is_overridden_with_policy(self, app, enqueue, ai_gate):
        rid, _ = await _held()
        await _ai_verdict(rid)

        result = await _override(rid)

        assert result.overridden == ("policy", "ai-policy")
        assert result.run_status == "planned"

    async def test_an_advisory_deny_holds_nothing_and_is_left_alone(self, app, enqueue, ai_gate):
        ai_gate.enforcement_level = "advisory"
        rid, _ = await _held()
        await _ai_verdict(rid, enforcement="advisory")

        result = await _override(rid)

        assert result.overridden == ("policy",)
        assert (await _ai_row(rid)).overridden_by is None

    async def test_a_second_ai_override_does_not_overwrite_the_first(self, app, enqueue, ai_gate):
        rid, _ = await _held(policy=False)
        await _ai_verdict(rid)
        await _override_by_route(rid, "ai-policy", "bob@example.com")

        await _override_by_route(rid, "ai-policy", "carol@example.com")

        assert (await _ai_row(rid)).overridden_by == "bob@example.com"


async def _race(rid: uuid.UUID, gate: str, module, name: str):
    """A route's named override and the verb's bare one, meeting after both have looked."""
    real, arrived, both = getattr(module, name), [], asyncio.Event()

    async def _meet(*a, **kw):
        arrived.append(1)
        if len(arrived) == 2:
            both.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 2)
        return await real(*a, **kw)

    with patch.object(module, name, _meet):
        return await asyncio.gather(
            _override_by_route(rid, gate, "bob@example.com"), _override(rid)
        )


class TestARouteRacingTheVerb:
    """Every per-gate write is claimed under a row lock, so a race releases once."""

    async def _assert_once(self, rid, gate, route, bare, by):
        route_won = bool(route.overridden)
        assert route_won != bool(bare.overridden), (route, bare)
        winner = "bob@example.com" if route_won else "alice@example.com"
        assert by == winner
        assert len(await _audit_rows(rid)) == (0 if route_won else 1)

    async def test_policy(self, app, enqueue):
        rid, _ = await _held()

        route, bare = await _race(rid, "policy", policy_set_service, "override_run_policies")

        async with get_db_session() as db:
            q = select(PolicyEvaluation.overridden_by).where(PolicyEvaluation.run_id == rid)
            by = await db.scalar(q)
        await self._assert_once(rid, "policy", route, bare, by)

    async def test_security_scan(self, app, enqueue):
        rid, _ = await _held(policy=False)
        async with get_db_session() as db:
            run = await db.get(Run, rid)
            (await db.get(Workspace, run.workspace_id)).security_scan_enforcement = "enforced"
            await security_scan_service.record_scan_result(
                db,
                run_id=rid,
                engine="checkov",
                enforcement_level="enforced",
                severity_threshold="high",
                outcome="failed",
                findings=[{"check_id": "CKV_AWS_24", "severity": "high"}],
                summary={"high": 1},
            )
            await db.commit()

        route, bare = await _race(rid, "security-scan", security_scan_service, "override_run_scan")

        async with get_db_session() as db:
            q = select(SecurityScanResult.overridden_by).where(SecurityScanResult.run_id == rid)
            by = await db.scalar(q)
        await self._assert_once(rid, "security-scan", route, bare, by)

    async def test_ai_policy(self, app, enqueue, ai_gate):
        rid, _ = await _held(policy=False)
        await _ai_verdict(rid)

        route, bare = await _race(rid, "ai-policy", ai_policy_service, "claim_override")

        await self._assert_once(rid, "ai-policy", route, bare, (await _ai_row(rid)).overridden_by)

    async def test_the_task_stage(self, app, enqueue):
        rid, _ = await _held(failed_task=True, policy=False)

        route, bare = await _race(rid, "run-task", run_task_service, "override_stage")

        assert bool(route.overridden) != bool(bare.overridden), (route, bare)
        assert len(await _audit_rows(rid)) == (0 if route.overridden else 1)


class TestAnUnruledAIGateRacedByTheRoute:
    """The route inserts the AI row while the verb holds the run: neither may deadlock."""

    async def _overlap(self, rid: uuid.UUID, route_inserts_first: bool):
        real = ai_policy_service.claim_override
        verb_in, route_in = asyncio.Event(), asyncio.Event()

        async def _wait(event, seconds):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), seconds)

        async def _ordered(db, *, actor, **kw):
            if actor == ALICE.email:  # the verb, already holding the run row
                verb_in.set()
                if route_inserts_first:
                    await _wait(route_in, 3)
                    return await real(db, actor=actor, **kw)
                out = await real(db, actor=actor, **kw)
                await _wait(route_in, 3)  # keep the verb's insert uncommitted
                return out
            await _wait(verb_in, 3)
            asyncio.get_running_loop().call_later(0.5, route_in.set)
            return await real(db, actor=actor, **kw)

        with patch.object(ai_policy_service, "claim_override", _ordered):
            return await asyncio.gather(
                _override_by_route(rid, "ai-policy", "bob@example.com"), _override(rid)
            )

    @pytest.mark.parametrize(
        "route_inserts_first", [True, False], ids=["route-first", "verb-first"]
    )
    async def test_one_release_and_no_deadlock(self, app, enqueue, ai_gate, route_inserts_first):
        rid, _ = await _held(policy=False)

        route, bare = await self._overlap(rid, route_inserts_first)

        route_won = bool(route.overridden)
        assert route_won != bool(bare.overridden), (route, bare)
        winner = "bob@example.com" if route_won else "alice@example.com"
        assert (await _ai_row(rid)).overridden_by == winner
        assert len(await _audit_rows(rid)) == (0 if route_won else 1)
