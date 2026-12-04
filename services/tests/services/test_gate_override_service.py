"""The function that overrides a run's gates and moves the run on.

Handler-tier mocks at the per-gate services; Postgres-only behaviour is in
`tests/integration/test_gate_override_redrive.py`.
"""

import inspect
import re
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.auth import capabilities as cap
from terrapod.services import (
    ai_policy_service,
    audit_service,
    policy_check_service,
    policy_set_service,
    run_service,
    run_task_service,
    security_scan_service,
)
from terrapod.services import (
    gate_override_service as svc,
)

OVERRIDE = {cap.RUN_READ, cap.RUN_OVERRIDE}
EVERYTHING = {cap.RUN_READ, cap.RUN_OVERRIDE, cap.RUN_TASK_MANAGE}


def _user(email="alice@example.com") -> AuthenticatedUser:
    return AuthenticatedUser(
        email=email,
        display_name=None,
        roles=["everyone"],
        provider_name="local",
        auth_method="session",
    )


def _run(status="planning", finished=True):
    return SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        status=status,
        plan_finished_at=object() if finished else None,
        plan_only=False,
        vcs_commit_sha="a" * 40,
        vcs_pull_request_number=7,
    )


def _db(run):
    """A session whose row-lock read answers with `run`, as Postgres would."""
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=run)
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    return db


class _Gates:
    """Patch what each gate reports, what overriding it does, and the actor's caps."""

    def __init__(
        self,
        *,
        stage=None,
        policy=False,
        scan=False,
        ai=False,
        ai_row=None,
        final_stage=None,
        complete_status="planned",
        caps=frozenset(OVERRIDE),
    ):
        self.stage, self.final_stage = stage, final_stage
        self.policy, self.scan, self.ai, self.ai_row = policy, scan, ai, ai_row
        self.complete_status = complete_status
        self.caps = caps

    async def _existing(self, _db, _run_id, name):
        return self.stage if name == "post_plan" else self.final_stage

    async def _complete(self, _db, run):
        run.status = self.complete_status
        return run

    def __enter__(self):
        self._stack = ExitStack()
        p = self._stack.enter_context
        p(patch.object(run_task_service, "_existing_stage", AsyncMock(side_effect=self._existing)))
        p(
            patch.object(
                policy_set_service, "run_is_policy_blocked", AsyncMock(return_value=self.policy)
            )
        )
        p(
            patch.object(
                security_scan_service, "run_is_scan_blocked", AsyncMock(return_value=self.scan)
            )
        )
        p(
            patch.object(
                ai_policy_service, "run_is_held_by_ai_policy", AsyncMock(return_value=self.ai)
            )
        )
        p(patch.object(ai_policy_service, "get_evaluation", AsyncMock(return_value=self.ai_row)))
        p(
            patch.object(
                ai_policy_service, "effective_enforcement", MagicMock(return_value="mandatory")
            )
        )
        self.resolve = p(
            patch.object(
                svc, "resolve_workspace_capabilities_for", AsyncMock(return_value=self.caps)
            )
        )
        self.check = p(
            patch.object(policy_check_service, "override_check", AsyncMock(return_value=1))
        )
        self.ai_override = p(
            patch.object(ai_policy_service, "override", AsyncMock(return_value=MagicMock()))
        )
        self.ai_claim = p(
            patch.object(
                ai_policy_service, "claim_override", AsyncMock(return_value=(MagicMock(), True))
            )
        )
        self.stage_override = p(
            patch.object(run_task_service, "override_stage", AsyncMock(return_value=MagicMock()))
        )
        self.complete = p(
            patch.object(run_service, "complete_plan", AsyncMock(side_effect=self._complete))
        )
        self.audit = p(patch.object(audit_service, "add_audit_events", MagicMock(return_value=1)))
        return self

    def __exit__(self, *exc):
        self._stack.close()


async def _bare(run, db=None, ws=None, user=None, **kw):
    """`svc.override` with the arguments these tests have no opinion about.

    `reason` is defaulted for the same reason `origin` is: it is required (#2749)
    and these tests are about which gates are held, who may release them and what
    is recorded -- not about the requirement itself, which
    `TestAReasonIsRequired` owns. A test that cares passes `reason=""`.
    """
    kw.setdefault("origin", "pr_comment")
    kw.setdefault("reason", "accepted for this test")
    return await svc.override(db or _db(run), run, ws or MagicMock(), user or _user(), **kw)


def test_each_gate_needs_its_own_capability():
    assert svc.GATE_CAPABILITY == {
        "run-task": cap.RUN_TASK_MANAGE,
        "policy": cap.RUN_OVERRIDE,
        "security-scan": cap.RUN_OVERRIDE,
        "ai-policy": cap.RUN_OVERRIDE,
    }


def test_the_table_agrees_with_the_shared_override_predicate():
    for gate, needed in svc.GATE_CAPABILITY.items():
        if gate != svc.RUN_TASK:
            assert cap.can_override({needed}), gate


def test_origin_is_required_in_both_forms():
    for fn in (svc.override, svc.override_gates):
        param = inspect.signature(fn).parameters["origin"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty, fn.__name__


def test_the_bare_form_takes_no_caps_from_its_caller():
    assert "caps" not in inspect.signature(svc.override).parameters


class TestNamedGates:
    """The routes' form: the gate is in the URL, and the route checked the capability."""

    async def test_policy_overrides_through_the_check_service_and_re_drives(self):
        run = _run()
        db = _db(run)
        with _Gates() as g:
            result = await svc.override_gates(
                db,
                run,
                None,
                _user(),
                ("policy",),
                caps=OVERRIDE,
                origin="api",
                reason="accepted for this test",
            )
        g.check.assert_awaited_once_with(db, run, policy_check_service.OPA, "alice@example.com")
        g.complete.assert_awaited_once_with(db, run)
        # Two queries of its own, IN THIS ORDER, and the order is the point: the run
        # row is locked BEFORE any gate row, then the release is recorded. Reversed,
        # this path and the PR verb take `runs` and the gate rows in opposite orders
        # and deadlock -- see `TestAnUnruledAIGateRacedByTheRoute` (#2744).
        #
        # It also shows the record is written on the API path, not only for a PR
        # comment. It must still look NOTHING up: `override_gates` trusts the route's
        # capability check, which is what `g.resolve.assert_not_awaited()` pins.
        assert db.execute.await_count == 2
        first, second = (str(c.args[0]) for c in db.execute.await_args_list)
        # `key_share=True` renders as `FOR NO KEY UPDATE` only under the postgres
        # dialect; `str()` compiles generically, so match both.
        assert re.search(r"FOR (NO KEY )?UPDATE\s*$", first), first
        # `startswith`, because the lock's SELECT names `gate_overrides` among its
        # columns too -- a bare substring test would pass on the wrong statement.
        assert second.startswith("UPDATE runs"), second
        assert "gate_overrides" in second, second
        g.resolve.assert_not_awaited()
        assert result.overridden == ("policy",)
        assert result.records["policy"] == 1
        assert result.run_status == "planned"

    async def test_the_scan_is_the_scan_check(self):
        run = _run()
        with _Gates() as g:
            await svc.override_gates(
                _db(run),
                run,
                None,
                _user(),
                ("security-scan",),
                caps=OVERRIDE,
                origin="api",
                reason="accepted for this test",
            )
        assert g.check.await_args.args[2] == policy_check_service.SCAN

    async def test_ai_policy_is_told_who_and_at_which_level(self):
        run = _run()
        with _Gates() as g:
            result = await svc.override_gates(
                _db(run),
                run,
                MagicMock(),
                _user(),
                ("ai-policy",),
                caps=OVERRIDE,
                origin="api",
                reason="accepted for this test",
            )
        kw = g.ai_override.await_args.kwargs
        assert (kw["actor"], kw["enforcement_level"], kw["run_id"]) == (
            "alice@example.com",
            "mandatory",
            run.id,
        )
        assert result.records["ai-policy"] is g.ai_override.return_value

    async def test_a_run_that_left_planning_is_not_re_driven(self):
        run = _run(status="discarded")
        with _Gates() as g:
            result = await svc.override_gates(
                _db(run),
                run,
                None,
                _user(),
                ("policy",),
                caps=OVERRIDE,
                origin="api",
                reason="accepted for this test",
            )
        g.complete.assert_not_awaited()
        assert result.run_status == "discarded"

    async def test_an_unknown_gate_is_refused_before_anything_changes(self):
        run = _run()
        with _Gates() as g, pytest.raises(ValueError):
            await svc.override_gates(
                _db(run),
                run,
                None,
                _user(),
                ("sentinel",),
                caps=OVERRIDE,
                origin="api",
                reason="accepted for this test",
            )
        g.check.assert_not_awaited()

    async def test_a_gate_the_caller_did_not_permit_is_an_error_not_a_skip(self):
        run = _run()
        with _Gates() as g, pytest.raises(RuntimeError, match="run:override"):
            await svc.override_gates(
                _db(run),
                run,
                None,
                _user(),
                ("policy",),
                caps={cap.RUN_READ},
                origin="api",
                reason="accepted for this test",
            )
        g.check.assert_not_awaited()


class TestWhateverHoldsTheRun:
    """The verb's form: every gate holding the run, once, with the actor's live caps."""

    async def test_every_holding_gate_is_overridden_and_the_run_moves_on(self):
        run = _run()
        stage = SimpleNamespace(id=uuid.uuid4(), status="failed", stage="post_plan")
        with _Gates(
            stage=stage, policy=True, scan=True, ai=True, ai_row=MagicMock(), caps=EVERYTHING
        ) as g:
            result = await _bare(run)
        assert result.overridden == ("run-task", "policy", "security-scan", "ai-policy")
        assert (result.refused, result.final, result.run_status) == ((), (), "planned")
        assert g.stage_override.await_args.args[1] == stage.id
        g.ai_claim.assert_awaited_once()
        g.complete.assert_awaited_once()

    async def test_the_actors_live_capabilities_are_resolved_here(self):
        run, ws, user = _run(), MagicMock(), _user()
        db = _db(run)
        with _Gates(policy=True) as g:
            await _bare(run, db=db, ws=ws, user=user)
        g.resolve.assert_awaited_once_with(db, user, ws)

    async def test_the_run_is_re_read_under_a_lock_first(self):
        stale = _run()
        fresh = _run(status="discarded")
        fresh.id = stale.id
        db = _db(fresh)
        with _Gates(policy=True) as g:
            result = await _bare(stale, db=db)
        assert "FOR UPDATE" in str(db.execute.await_args.args[0])
        assert result == svc.OverrideResult((), (), (), "discarded")
        g.check.assert_not_awaited()

    async def test_a_run_not_held_has_nothing_overridden_and_keeps_its_status(self):
        run = _run(status="applied")
        with _Gates(policy=True) as g:
            result = await _bare(run)
        assert result == svc.OverrideResult((), (), (), "applied")
        g.check.assert_not_awaited()
        g.complete.assert_not_awaited()

    async def test_already_overridden_is_a_no_op(self):
        run = _run()
        with _Gates() as g:
            result = await _bare(run)
        assert result == svc.OverrideResult((), (), (), "planning")
        g.complete.assert_not_awaited()
        g.audit.assert_not_called()

    async def test_a_final_stage_is_reported_and_not_overridden(self):
        run = _run(status="planned")
        final = SimpleNamespace(id=uuid.uuid4(), status="failed", stage="pre_apply")
        with _Gates(final_stage=final, caps=EVERYTHING) as g:
            result = await _bare(run)
        assert result == svc.OverrideResult((), (), ("run-task",), "planned")
        g.stage_override.assert_not_awaited()

    async def test_a_stage_still_running_is_not_overridable_yet(self):
        run = _run()
        stage = SimpleNamespace(id=uuid.uuid4(), status="running", stage="post_plan")
        with _Gates(stage=stage, caps=EVERYTHING) as g:
            result = await _bare(run)
        assert result.overridden == ()
        g.stage_override.assert_not_awaited()

    async def test_a_stage_another_caller_just_overrode_counts_as_not_overridden(self):
        run = _run()
        stage = SimpleNamespace(id=uuid.uuid4(), status="failed", stage="post_plan")
        with _Gates(stage=stage, caps=EVERYTHING, complete_status="planning") as g:
            g.stage_override.side_effect = ValueError("Can only override stages in 'failed'")
            result = await _bare(run)
        assert result.overridden == ()
        g.audit.assert_not_called()

    async def test_a_gate_the_actor_cannot_override_is_refused_and_left_holding(self):
        run = _run()
        stage = SimpleNamespace(id=uuid.uuid4(), status="failed", stage="post_plan")
        with _Gates(stage=stage, policy=True, complete_status="planning") as g:
            result = await _bare(run)
        assert result.refused == (("run-task", cap.RUN_TASK_MANAGE),)
        assert result.overridden == ("policy",)
        assert result.run_status == "planning"
        g.stage_override.assert_not_awaited()

    async def test_nothing_permitted_releases_nothing(self):
        run = _run()
        with _Gates(policy=True, caps={cap.RUN_READ}) as g:
            result = await _bare(run)
        assert result.refused == (("policy", cap.RUN_OVERRIDE),)
        assert result.overridden == ()
        g.check.assert_not_awaited()
        g.complete.assert_not_awaited()


class TestTheAIGate:
    """Overridable when it ruled against the run, or when it is what holds it unruled."""

    async def test_an_unruled_ai_gate_behind_a_holding_policy_is_left_alone(self):
        run = _run()
        with _Gates(policy=True, ai=True, ai_row=None, complete_status="planning") as g:
            result = await _bare(run)
        assert result.overridden == ("policy",)
        g.ai_claim.assert_not_awaited()

    async def test_an_unruled_ai_gate_behind_a_running_task_stage_is_left_alone(self):
        run = _run()
        stage = SimpleNamespace(id=uuid.uuid4(), status="running", stage="post_plan")
        with _Gates(stage=stage, ai=True, ai_row=None, caps=EVERYTHING) as g:
            result = await _bare(run)
        assert result.overridden == ()
        g.ai_claim.assert_not_awaited()

    def test_the_run_lock_does_not_block_foreign_key_checks(self):
        """A route inserting a gate row checks its key against the run; FOR UPDATE would block it."""
        sql = str(svc._lock_statement(uuid.uuid4()).compile(dialect=postgresql.dialect()))
        assert "FOR NO KEY UPDATE" in sql

    async def test_an_unruled_ai_gate_that_alone_holds_the_run_is_released(self):
        run = _run()
        with _Gates(ai=True, ai_row=None) as g:
            result = await _bare(run)
        assert result.overridden == ("ai-policy",)
        g.ai_claim.assert_awaited_once()

    async def test_a_denying_verdict_is_overridden_alongside_policy(self):
        run = _run()
        with _Gates(policy=True, ai=True, ai_row=MagicMock()) as g:
            result = await _bare(run)
        assert result.overridden == ("policy", "ai-policy")
        g.ai_claim.assert_awaited_once()

    async def test_an_ai_gate_that_does_not_hold_is_never_overridden(self):
        run = _run()
        with _Gates(policy=True, ai=False, ai_row=MagicMock()) as g:
            await _bare(run)
        g.ai_claim.assert_not_awaited()

    async def test_losing_the_claim_to_another_caller_is_not_an_override(self):
        run = _run()
        with _Gates(ai=True, ai_row=MagicMock(), complete_status="planning") as g:
            g.ai_claim.return_value = (MagicMock(), False)
            result = await _bare(run)
        assert result.overridden == ()
        g.complete.assert_not_awaited()


class TestWhoAndWhy:
    async def test_a_comment_override_is_audited_with_its_reason(self):
        run = _run()
        with _Gates(policy=True) as g:
            await _bare(
                run,
                reason="reviewed with the owner",
                vcs_login="alice",
                vcs_user_id="42",
            )
        ((entry,),) = g.audit.call_args.args[1:]
        assert entry["action"] == "run.override"
        assert (entry["resource_type"], entry["resource_id"]) == ("run", f"run-{run.id}")
        assert (entry["actor_type"], entry["origin"]) == ("vcs_user", "pr_comment")
        assert (entry["actor_email"], entry["actor_login"], entry["actor_id"]) == (
            "alice@example.com",
            "alice",
            "42",
        )
        for part in ("policy", "aaaaaaa", "#7", "reviewed with the owner"):
            assert part in entry["detail"], part

    async def test_the_reason_is_stripped_of_control_characters_and_capped(self):
        run = _run()
        with _Gates(policy=True) as g:
            await _bare(run, reason="ok\nforged: line\x1b[31m" + "x" * 2000)
        ((entry,),) = g.audit.call_args.args[1:]
        detail = entry["detail"]
        assert "\n" not in detail and "\x1b" not in detail
        reason = detail.split("reason: ", 1)[1]
        assert len(reason) <= svc.MAX_REASON
        assert reason.startswith("ok forged: line")

    async def test_the_audit_row_is_staged_before_the_release_commits(self):
        run = _run()
        order = []
        db = _db(run)
        db.commit = AsyncMock(side_effect=lambda: order.append("commit"))
        with _Gates(policy=True) as g:
            g.audit.side_effect = lambda *_a: order.append("audit")
            await _bare(run, db=db)
        assert order[:2] == ["audit", "commit"]

    async def test_an_api_override_is_left_to_the_request_audit(self):
        run = _run()
        with _Gates() as g:
            await svc.override_gates(
                _db(run),
                run,
                None,
                _user(),
                ("policy",),
                caps=OVERRIDE,
                origin="api",
                reason="accepted for this test",
            )
        g.audit.assert_not_called()

    async def test_the_principals_email_is_what_each_gate_records(self):
        run = _run()
        with _Gates(policy=True) as g:
            await _bare(run, user=_user("bob@example.com"))
        assert g.check.await_args.args[3] == "bob@example.com"


class TestAReasonIsRequired:
    """The requirement every other test in this file defaults away (#2749).

    `_bare` and the route helpers supply a reason so each test keeps its own
    subject, which means nothing else here would notice if the requirement were
    removed. These are the tests that would.
    """

    @pytest.mark.parametrize("reason", ["", "   ", "\n", "\x00\x01"])
    async def test_an_empty_reason_is_refused(self, reason):
        """Empty, whitespace-only, and control characters only -- which
        `_stored_reason` collapses to nothing, so they are the same case."""
        run = _run()
        with pytest.raises(svc.OverrideReasonRequired):
            await _bare(run, reason=reason)

    async def test_the_route_form_is_refused_too(self):
        """Both public entry points, because they are separate functions and a
        requirement on one is not a requirement on the other."""
        run = _run()
        with pytest.raises(svc.OverrideReasonRequired):
            await svc.override_gates(
                _db(run), run, None, _user(), ("policy",), caps=OVERRIDE, origin="api", reason=""
            )

    async def test_nothing_is_released_when_it_is_refused(self):
        """The refusal is before the lock and before any gate is touched, so a
        caller cannot end up with a released gate and no reason recorded."""
        run = _run()
        db = _db(run)
        with pytest.raises(svc.OverrideReasonRequired):
            await _bare(run, db=db, reason="")
        db.commit.assert_not_awaited()

    async def test_a_real_reason_is_accepted_and_stored_normalised(self):
        """The control: the refusal must not be refusing everything. Also pins
        that the stored form is `_stored_reason`'s, not the raw text."""
        # It strips and removes control characters; it does NOT collapse internal
        # whitespace -- that is the dispatcher's `_override_reason`, which also
        # has a reply and a status comment to keep on one line.
        assert svc._stored_reason("  keep   this\x07 ") == "keep   this"
        assert svc._stored_reason("x" * (svc.MAX_REASON + 50)) == "x" * svc.MAX_REASON
