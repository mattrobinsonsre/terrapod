"""Tests for run state machine and lifecycle management."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.services import run_events
from terrapod.services.run_service import (
    TERMINAL_STATES,
    VALID_TRANSITIONS,
    _enqueue_ai_plan_summary,
    _publish_run_available,
    can_transition,
    cancel_run,
    claim_next_run,
    complete_apply,
    complete_plan,
    confirm_run,
    create_run,
    discard_run,
    queue_run,
    transition_run,
)

# ── can_transition ─────────────────────────────────────────────────────


class TestCanTransition:
    def test_all_valid_transitions_accepted(self):
        """Every edge in VALID_TRANSITIONS is accepted."""
        for source, targets in VALID_TRANSITIONS.items():
            for target in targets:
                assert can_transition(source, target) is True, (
                    f"Expected {source} → {target} to be valid"
                )

    def test_terminal_states_reject_all(self):
        """No transitions from terminal states."""
        for terminal in TERMINAL_STATES:
            for target in [
                "pending",
                "queued",
                "planning",
                "planned",
                "confirmed",
                "applying",
                "applied",
            ]:
                assert can_transition(terminal, target) is False, (
                    f"Expected {terminal} → {target} to be rejected"
                )

    def test_invalid_forward_transitions(self):
        assert can_transition("pending", "planning") is False
        assert can_transition("pending", "applied") is False
        assert can_transition("queued", "confirmed") is False
        assert can_transition("planning", "applying") is False

    def test_backward_transitions_rejected(self):
        assert can_transition("planned", "queued") is False
        assert can_transition("applying", "planning") is False
        assert can_transition("confirmed", "planned") is False

    def test_pending_to_queued(self):
        assert can_transition("pending", "queued") is True

    def test_queued_to_planning(self):
        assert can_transition("queued", "planning") is True

    def test_planning_to_planned(self):
        assert can_transition("planning", "planned") is True

    def test_planned_to_confirmed(self):
        assert can_transition("planned", "confirmed") is True

    def test_planned_to_discarded(self):
        assert can_transition("planned", "discarded") is True

    def test_confirmed_to_applying(self):
        assert can_transition("confirmed", "applying") is True

    def test_applying_to_applied(self):
        assert can_transition("applying", "applied") is True

    def test_each_phase_can_undo_its_claim(self):
        # A claim the API cannot serve goes back to where the claim took it
        # from, and only there (#1646).
        assert can_transition("planning", "queued") is True
        assert can_transition("applying", "confirmed") is True
        assert can_transition("applying", "queued") is False

    def test_any_non_terminal_to_canceled(self):
        # `applying` is intentionally excluded: cancel-while-applying
        # routes through `canceling` and the reconciler picks the
        # terminal from observable Job outcome (state-version present
        # → applied; clean kill → canceled; otherwise → errored). The
        # direct `applying → canceled` path is closed because it would
        # silently mark a run "canceled" while real infra may have
        # changed.
        for state in ["pending", "queued", "planning", "planned", "confirmed"]:
            assert can_transition(state, "canceled") is True
        assert can_transition("applying", "canceling") is True
        assert can_transition("applying", "canceled") is False

    def test_any_non_terminal_to_errored(self):
        for state in ["pending", "queued", "planning", "planned", "confirmed", "applying"]:
            assert can_transition(state, "errored") is True


# ── transition_run ─────────────────────────────────────────────────────


def _mock_run(**kwargs):
    run = MagicMock()
    run.id = kwargs.get("id", uuid.uuid4())
    run.status = kwargs.get("status", "pending")
    run.workspace_id = kwargs.get("workspace_id", uuid.uuid4())
    run.plan_started_at = kwargs.get("plan_started_at", None)
    run.plan_finished_at = kwargs.get("plan_finished_at", None)
    run.apply_started_at = kwargs.get("apply_started_at", None)
    run.apply_finished_at = kwargs.get("apply_finished_at", None)
    run.compare_started_at = None
    run.compare_finished_at = None
    run.deploy_started_at = None
    run.deploy_finished_at = None
    # The shape the run was created under (#2939). A MagicMock
    # attribute is truthy and iterates EMPTY, so an unset one makes
    # every phase read as "not in its recorded sequence".
    run.phase_sequence = ["plan", "apply"]
    run.error_message = kwargs.get("error_message", "")
    run.auto_apply = kwargs.get("auto_apply", False)
    # `create_run` snapshots the boolean and the mode together, so the fixture
    # derives one from the other unless a test states a conditional mode. It
    # must be set EXPLICITLY: `resolve_auto_apply_mode` reads the mode alone
    # since #2503, and an unset MagicMock attribute resolves to `never` -- so a
    # fixture carrying only the boolean would silently never auto-apply.
    run.auto_apply_mode = kwargs.get("auto_apply_mode", "always" if run.auto_apply else "never")
    run.plan_only = kwargs.get("plan_only", False)
    # `terraform plan -out=FILE` (#1903), explicit for the same reason as
    # `configuration_version_id` below: an unset MagicMock attribute is truthy,
    # so confirm_run would take the deferred-saved-plan branch for every run
    # and look for an apply-slot holder in whatever `db.scalar` was stubbed
    # with -- which is a MagicMock, and therefore always "somebody else is
    # applying".
    run.save_plan = kwargs.get("save_plan", False)
    # The configure half (#1974), explicit for the same reason as the
    # attributes above: an unset MagicMock attribute is truthy, so every run
    # would read as a COMPOSITE -- `complete_apply` would hand it over to a
    # configure instead of completing it, and the shipped default is that a run
    # carries no configure at all.
    run.is_configure = kwargs.get("is_configure", False)
    run.configure_after_apply = kwargs.get("configure_after_apply", False)
    run.configure_started_at = kwargs.get("configure_started_at", None)
    run.configure_finished_at = kwargs.get("configure_finished_at", None)
    run.listener_id = kwargs.get("listener_id", None)
    run.locked = kwargs.get("locked", False)
    run.source = kwargs.get("source", "tfe-api")
    # Multi-pool candidate set (#1085) — real columns with real defaults; a
    # MagicMock here silently defeats the pool-set resolution.
    run.pool_id = kwargs.get("pool_id", None)
    run.pool_extra_ids = kwargs.get("pool_extra_ids", [])
    # Explicit, and None by default, for the same reason as pool_id above: an
    # unset MagicMock attribute is truthy, so confirm_run's speculative-CV check
    # (#1396) would look one up and find whatever `db.get` was stubbed with —
    # usually the workspace, whose `.speculative` is itself a truthy MagicMock.
    run.configuration_version_id = kwargs.get("configuration_version_id", None)
    return run


@pytest.fixture
def _stub_post_plan_stages():
    """`create_run` reserves the run's post-plan task stage and a terminal
    `transition_run` cancels it, both gated on `runs.tfe_post_plan_decisions`
    -- on by default from 2.0 (#2425). These tests drive the run lifecycle
    against a mocked session that does not model task-stage rows, so stub both
    helpers: the reservation and the cancellation have their own dedicated
    tests in `tests/integration/test_post_plan_decisions_integration.py`
    (`TestTheStageExistsFromTheStart`), which drive them through the real API
    against a real database.

    Stubbed rather than selecting the 1.x vocabulary with
    `tfe_post_plan_decisions=False`, which would leave the shipped 2.0 default
    -- what every operator now gets -- exercised by almost nothing. These
    tests are about apply transitions, cancellation and the configure half,
    where the post-plan vocabulary is irrelevant either way.

    Both mocks are yielded, so a test that wants to pin the wiring can assert
    on the calls; `TestTransitionRun` and `TestCreateRun` each do.
    """
    with (
        patch(
            "terrapod.services.run_task_service.reserve_task_stage",
            new_callable=AsyncMock,
        ) as reserve,
        patch(
            "terrapod.services.run_task_service.cancel_pending_stages",
            new_callable=AsyncMock,
        ) as cancel,
    ):
        yield SimpleNamespace(reserve=reserve, cancel=cancel)


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestTransitionRun:
    async def test_valid_transition_updates_status(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="pending")
        result = await transition_run(db, run, "queued")
        assert result.status == "queued"
        db.flush.assert_called_once()

    async def test_invalid_transition_raises(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="pending")
        with pytest.raises(ValueError, match="Invalid transition"):
            await transition_run(db, run, "applied")

    async def test_a_completed_phase_drops_a_stale_failure_reason(self):
        """#1631: a plan pod that reported a reason, was evicted and retried,
        then succeeded, must not leave a red error on a successful run."""
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning", error_message="Error: from the evicted pod")
        await transition_run(db, run, "planned")
        assert run.error_message == ""

    async def test_an_error_transition_keeps_its_message(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning", error_message="Error: the runner's reason")
        await transition_run(db, run, "errored", error_message="Error: final message")
        assert run.error_message == "Error: final message"

    async def test_the_apply_unclaim_clears_the_apply_start(self):
        """#1646: no apply ran, so a later error must not record one."""
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="applying", apply_started_at=datetime.now(UTC))
        await transition_run(db, run, "confirmed")
        assert run.status == "confirmed"
        assert run.apply_started_at is None

    async def test_planning_sets_plan_started_at(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued")
        result = await transition_run(db, run, "planning")
        assert result.plan_started_at is not None

    async def test_planned_sets_plan_finished_at(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC))
        result = await transition_run(db, run, "planned")
        assert result.plan_finished_at is not None

    async def test_applying_sets_apply_started_at(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="confirmed")
        result = await transition_run(db, run, "applying")
        assert result.apply_started_at is not None

    @patch("terrapod.redis.client.delete_job_status", new_callable=AsyncMock)
    async def test_applying_clears_plan_job_state(self, mock_delete_status):
        """Transitioning to 'applying' clears stale plan-phase Job state.

        Phase-keyed Redis status (tp:job_status:{run_id}:{phase}) prevents
        the race condition, but we still clean up the plan key as hygiene.
        """
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(
            status="confirmed",
            # Simulate leftover from plan phase
        )
        run.job_name = "tprun-abc12345-plan"
        run.job_namespace = "terrapod-runners"

        result = await transition_run(db, run, "applying")

        # job_name and job_namespace must be cleared
        assert result.job_name is None
        assert result.job_namespace is None
        # Redis plan-phase job status must be deleted
        mock_delete_status.assert_called_once_with(str(run.id), "plan")

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_sets_apply_finished_at(self, mock_fire):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(
            status="applying",
            apply_started_at=datetime.now(UTC),
        )
        result = await transition_run(db, run, "applied")
        assert result.apply_finished_at is not None

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_resets_drift_status_when_enabled(self, mock_fire):
        """A successful non-speculative apply means state == reality.
        Reset drift_status to "no_drift" and advance
        drift_last_checked_at so a previously errored / drifted
        workspace clears its Health Issues banner the moment the
        operator applies.

        This is the second half of the production-incident fix:
        even with the planned-doesn't-block-drift fix landed, a
        stale "errored" drift_status would persist until the next
        drift check fired and overwrote it — which on the affected
        deployment was 24h away. Resetting on apply makes the UX
        responsive.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.drift_detection_enabled = True
        ws.drift_status = "errored"
        ws.drift_last_checked_at = None
        db.get = AsyncMock(return_value=ws)

        run = _mock_run(
            status="applying",
            source="tfe-api",
            plan_only=False,
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "applied")

        assert ws.drift_status == "no_drift"
        assert ws.drift_last_checked_at is not None

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_does_not_touch_drift_for_drift_detection_run(self, mock_fire):
        """Drift detection runs have their own status writer
        (`handle_drift_run_completed`). Don't double-write here.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.drift_detection_enabled = True
        ws.drift_status = "drifted"
        db.get = AsyncMock(return_value=ws)

        run = _mock_run(
            status="applying",
            source="drift-detection",
            plan_only=False,
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "applied")

        assert ws.drift_status == "drifted"  # untouched

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_does_not_touch_drift_for_plan_only(self, mock_fire):
        """plan_only runs don't change infrastructure, so they
        don't imply state == reality. Don't reset drift_status.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.drift_detection_enabled = True
        ws.drift_status = "errored"
        db.get = AsyncMock(return_value=ws)

        run = _mock_run(
            status="applying",
            source="tfe-api",
            plan_only=True,
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "applied")

        assert ws.drift_status == "errored"  # untouched

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_skips_drift_reset_when_feature_disabled(self, mock_fire):
        """If the workspace doesn't use drift detection, don't
        write to the column at all — cheap branch.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.drift_detection_enabled = False
        ws.drift_status = ""
        ws.drift_last_checked_at = None
        db.get = AsyncMock(return_value=ws)

        run = _mock_run(
            status="applying",
            source="tfe-api",
            plan_only=False,
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "applied")

        assert ws.drift_status == ""
        assert ws.drift_last_checked_at is None

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_clears_state_diverged(self, mock_fire):
        """A successful non-speculative apply brings state into agreement with
        reality, so a stale state_diverged flag must clear. This is the ONLY
        thing that clears it for a workspace whose applies are serial-neutral
        no-ops (perpetual phantom diff): the runner skips the redundant state
        upload, so the upload-path clear never fires.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.drift_detection_enabled = False
        ws.state_diverged = True
        db.get = AsyncMock(return_value=ws)

        run = _mock_run(
            status="applying",
            source="tfe-api",
            plan_only=False,
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "applied")

        assert ws.state_diverged is False

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_applied_does_not_clear_state_diverged_for_plan_only(self, mock_fire):
        """plan_only runs don't mutate infrastructure, so they don't resolve a
        divergence. Leave the flag set.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.drift_detection_enabled = False
        ws.state_diverged = True
        db.get = AsyncMock(return_value=ws)

        run = _mock_run(
            status="applying",
            source="tfe-api",
            plan_only=True,
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "applied")

        assert ws.state_diverged is True  # untouched

    async def test_error_message_stored(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning")
        await transition_run(db, run, "errored", error_message="terraform crashed")
        assert run.error_message == "terraform crashed"

    async def test_errored_during_plan_sets_plan_finished(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC))
        await transition_run(db, run, "errored")
        assert run.plan_finished_at is not None

    async def test_errored_during_apply_sets_apply_finished(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(
            status="applying",
            apply_started_at=datetime.now(UTC),
        )
        await transition_run(db, run, "errored")
        assert run.apply_finished_at is not None

    async def test_a_terminal_transition_cancels_the_reserved_post_plan_stage(
        self, _stub_post_plan_stages
    ):
        """#2425: the stage is reserved at creation, so a run that ends before
        the stage ever starts has to cancel it -- left `pending`, the CLI
        polls it forever."""
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC))
        await transition_run(db, run, "errored")
        _stub_post_plan_stages.cancel.assert_awaited_once_with(db, run.id)

    async def test_a_non_terminal_transition_cancels_nothing(self, _stub_post_plan_stages):
        """The pair of the above, and the half that is easy to lose: a run
        still moving through the lifecycle has a stage that may yet start, so
        cancelling here would discard a live gate."""
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued")
        await transition_run(db, run, "planning")
        _stub_post_plan_stages.cancel.assert_not_awaited()


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestTerminalTransitionNudge:
    """#750 — a run reaching a terminal state frees runner capacity, so its
    pool is nudged with a fresh run_available to re-drive any backlog."""

    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    async def test_terminal_transition_nudges_pool(self, mock_pub):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning")
        run.pool_id = uuid.uuid4()
        await transition_run(db, run, "errored")
        mock_pub.assert_awaited_once_with(run)

    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    async def test_terminal_transition_without_pool_does_not_nudge(self, mock_pub):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planning")
        run.pool_id = None
        await transition_run(db, run, "errored")
        mock_pub.assert_not_awaited()

    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    async def test_non_terminal_transition_does_not_nudge(self, mock_pub):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued")
        run.pool_id = uuid.uuid4()
        # queued → planning is neither claimable (queued/confirmed) nor terminal
        await transition_run(db, run, "planning")
        mock_pub.assert_not_awaited()


# ── create_run ─────────────────────────────────────────────────────────


def _mock_workspace(**kwargs):
    ws = MagicMock()
    ws.id = kwargs.get("id", uuid.uuid4())
    ws.name = kwargs.get("name", "test-ws")
    ws.auto_apply = kwargs.get("auto_apply", False)
    ws.engine_version = kwargs.get("engine_version", "1.11")
    ws.terragrunt_enabled = kwargs.get("terragrunt_enabled", False)
    ws.terragrunt_version = kwargs.get("terragrunt_version", "1.0")
    ws.resource_cpu = kwargs.get("resource_cpu", "1")
    ws.parallelism = 10
    ws.configure_parallelism = None
    ws.resource_memory = kwargs.get("resource_memory", "2Gi")
    ws.ee_resource_cpu = ""
    ws.ee_resource_memory = ""
    # Mirrors the column defaults (#1974). Left as MagicMock attributes these
    # are TRUTHY, so every run built here would resolve as a composite
    # configure -- `create_run` would then write an inventory artifact against
    # a mocked session, which is the opposite of the shipped default and
    # nothing to do with what these tests are about.
    ws.configure_after_apply = kwargs.get("configure_after_apply", False)
    ws.auto_configure_enabled = kwargs.get("auto_configure_enabled", False)
    ws.configure_enabled = kwargs.get("configure_enabled", False)
    ws.helm_enabled = False
    ws.plan_apply_enabled = kwargs.get("plan_apply_enabled", True)
    # Pool set is a relationship (#1087); a MagicMock here would not read back
    # as links, so it is always a real list.
    ws.agent_pool_links = kwargs.get("agent_pool_links", [])
    return ws


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestCreateRun:
    @pytest.mark.parametrize(
        ("is_configure", "configure_after_apply", "reserves"),
        [
            # A STANDALONE configure has no plan to follow, and the only caller
            # of `create_task_stage(..., "post_plan")` is `complete_plan`, which
            # it never reaches. A stage reserved for one would sit `pending`,
            # never start, and be cancelled when the run ended -- while showing
            # on the run document as a task-stages relationship, so an operator
            # with a MANDATORY post-plan task sees a gate on a configure and is
            # entitled to read it as one that ran. It never did (#2435).
            (True, False, False),
            # A COMPOSITE does plan, in its apply half, and does reach
            # `complete_plan` -- so it keeps its reservation. Instantiated
            # beside the case above on purpose: with only one of the two, the
            # guard reads the same whether it is written on `is_configure`
            # alone (which would wrongly strip the composite) or on the
            # standalone predicate.
            (True, True, True),
            # And the ordinary run, which is what the vocabulary is for.
            (False, False, True),
        ],
        ids=["standalone-configure", "composite-configure", "ordinary-run"],
    )
    @patch("terrapod.services.run_service.Run")
    async def test_only_a_run_that_can_reach_the_boundary_reserves_its_stage(
        self, MockRun, _stub_post_plan_stages, is_configure, configure_after_apply, reserves
    ):
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        ws = _mock_workspace()
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"
        # Set EXPLICITLY: left as MagicMock attributes both are truthy, so every
        # run here would read as a composite and the standalone case -- the one
        # this guard exists for -- would never be exercised.
        instance.is_configure = is_configure
        instance.configure_after_apply = configure_after_apply

        await create_run(db, ws)

        assert _stub_post_plan_stages.reserve.await_count == (1 if reserves else 0)

    @patch("terrapod.services.run_service.Run")
    async def test_creates_run_with_defaults(self, MockRun):
        db = AsyncMock(spec=AsyncSession)

        ws = _mock_workspace()
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws, message="initial run")
        MockRun.assert_called_once()
        call_kwargs = MockRun.call_args[1]
        assert call_kwargs["status"] == "pending"
        assert call_kwargs["message"] == "initial run"
        assert call_kwargs["auto_apply"] == ws.auto_apply
        db.add.assert_called_once_with(instance)
        db.flush.assert_called_once()

    @patch("terrapod.services.run_service.Run")
    async def test_auto_apply_override(self, MockRun):
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        ws = _mock_workspace(auto_apply=False)
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws, auto_apply=True)
        assert MockRun.call_args[1]["auto_apply"] is True

    @patch("terrapod.services.run_service.Run")
    async def test_resource_snapshot_from_workspace(self, MockRun):
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        ws = _mock_workspace(resource_cpu="2", resource_memory="4Gi")
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)
        assert MockRun.call_args[1]["resource_cpu"] == "2"
        assert MockRun.call_args[1]["resource_memory"] == "4Gi"

    @patch("terrapod.services.run_service.Run")
    async def test_parallelism_snapshot_from_workspace(self, MockRun):
        """Frozen at creation like the resources (#1431).

        Otherwise raising a workspace's parallelism would change the concurrency
        of a run already part-way through applying, which is the one moment a
        change to it is least welcome.
        """
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        ws = _mock_workspace()
        ws.parallelism = 3
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)
        assert MockRun.call_args[1]["parallelism"] == 3

    @patch("terrapod.services.run_service.Run")
    async def test_terragrunt_snapshot_from_workspace(self, MockRun):
        # Terragrunt enable+version are frozen onto the run at creation so a
        # later workspace edit can't change an in-flight run's execution tool.
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        ws = _mock_workspace(terragrunt_enabled=True, terragrunt_version="1.0")
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)
        assert MockRun.call_args[1]["terragrunt_enabled"] is True
        assert MockRun.call_args[1]["terragrunt_version"] == "1.0"

    @patch("terrapod.services.run_service.Run")
    async def test_terragrunt_disabled_by_default(self, MockRun):
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        ws = _mock_workspace()  # terragrunt_enabled defaults False
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)
        assert MockRun.call_args[1]["terragrunt_enabled"] is False

    @patch("terrapod.services.run_service.Run")
    async def test_pool_from_workspace(self, MockRun):
        db = AsyncMock(spec=AsyncSession)
        pool_id = uuid.uuid4()
        ws = _mock_workspace(
            agent_pool_links=[SimpleNamespace(agent_pool_id=pool_id, ordinal=0, agent_pool=None)]
        )
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)
        assert MockRun.call_args[1]["pool_id"] == pool_id

    @patch("terrapod.services.binary_cache_service.resolve_version", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.Run")
    async def test_partial_version_resolved_and_pinned_on_run(self, MockRun, m_resolve):
        """A workspace's partial version (e.g. '1.11') is resolved to an
        exact x.y.z and snapshotted onto the run, so the runner's
        upstream fallback gets a version that actually exists (#338)."""
        db = AsyncMock(spec=AsyncSession)
        ws = _mock_workspace(engine_version="1.11")
        ws.execution_backend = "tofu"
        m_resolve.return_value = "1.11.9"
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)

        m_resolve.assert_awaited_once_with("tofu", "1.11")
        assert MockRun.call_args[1]["engine_version"] == "1.11.9"

    @patch("terrapod.services.binary_cache_service.resolve_version", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.Run")
    async def test_version_resolution_failure_falls_back_to_requested(self, MockRun, m_resolve):
        """Resolution must never block run creation — on failure the run
        is still created, pinned to the requested version as-is."""
        db = AsyncMock(spec=AsyncSession)
        ws = _mock_workspace(engine_version="1.12")
        ws.execution_backend = "tofu"
        m_resolve.side_effect = RuntimeError("upstream index unreachable")
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws)

        MockRun.assert_called_once()
        assert MockRun.call_args[1]["engine_version"] == "1.12"
        db.add.assert_called_once_with(instance)

    @patch("terrapod.services.run_service.Run")
    async def test_the_post_plan_stage_is_reserved(self, MockRun, _stub_post_plan_stages):
        """#1704/#2425: in the Terraform Enterprise vocabulary the stage exists
        from the start, because the CLI reads a run's stages once right after
        creating it and never sees one added later."""
        db = AsyncMock(spec=AsyncSession)
        ws = _mock_workspace()
        instance = MockRun.return_value
        instance.id = uuid.uuid4()
        instance.status = "pending"

        await create_run(db, ws, message="initial run")
        _stub_post_plan_stages.reserve.assert_awaited_once_with(db, instance.id, ws.id, "post_plan")


# ── confirm_run / discard_run / cancel_run ─────────────────────────────


class TestConfirmRun:
    async def test_confirms_planned_run(self):
        db = AsyncMock(spec=AsyncSession)
        # confirm_run checks the workspace lock — return an unlocked one.
        ws = MagicMock()
        ws.locked = False
        db.get.return_value = ws
        run = _mock_run(status="planned")
        # #1837: confirm now consults the pre-apply run task gate. This test is
        # about the happy path, so let it pass; the gate has its own tests.
        with patch(
            "terrapod.services.run_service.pre_apply_gate",
            AsyncMock(return_value=("passed", "")),
        ):
            result = await confirm_run(db, run)
        assert result.status == "confirmed"

    async def test_a_held_pre_apply_gate_refuses_the_confirm(self):
        """#1837. The run stays `planned` — the plan is still good, only the
        go/no-go said no — and the caller is told why rather than getting a
        confirm that silently did nothing."""
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = False
        db.get.return_value = ws
        run = _mock_run(status="planned")
        with patch(
            "terrapod.services.run_service.pre_apply_gate",
            AsyncMock(return_value=("failed", "a mandatory pre-apply run task failed (sec)")),
        ):
            with pytest.raises(ValueError, match="pre-apply run task failed"):
                await confirm_run(db, run)
        assert run.status == "planned", "a refused confirm must not move the run"

    async def test_rejects_a_speculative_configuration_version(self):
        """#1396. A speculative CV is the artifact of a plan-only run — an
        unmerged PR, or a `tofu plan` upload. Applying one puts unreviewed code
        into a real workspace, so confirm refuses even if such a run exists."""
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = False
        cv = MagicMock()
        cv.speculative = True
        # First lookup is the workspace, second is the configuration version.
        db.get.side_effect = [ws, cv]
        run = _mock_run(status="planned", configuration_version_id=uuid.uuid4())
        with pytest.raises(ValueError, match="speculative"):
            await confirm_run(db, run)

    async def test_rejects_a_plan_only_run(self):
        """A plan-only run is never applicable, and two gates rely on that.

        `policy_set_service` and `security_scan_service` both short-circuit to
        GATE_PASSED on `run.plan_only` because "there is no apply to block".
        Nothing enforced it, so a caller holding only `run:apply` could apply a
        configuration a MANDATORY policy set had rejected — with no override
        requested and none recorded.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = False
        db.get.return_value = ws
        run = _mock_run(status="planned", plan_only=True)
        with pytest.raises(ValueError, match="plan-only"):
            await confirm_run(db, run)

    async def test_rejects_a_plan_only_run_with_an_ordinary_configuration_version(self):
        """The speculative-CV check does not cover this, which is the whole bug.

        A speculative *configuration version* and a plan-only *run* are separate
        flags. The reported bypass used a plan-only run against an ordinary,
        non-speculative CV, so it passed the neighbouring guard untouched.
        """
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = False
        cv = MagicMock()
        cv.speculative = False
        db.get.side_effect = [ws, cv]
        run = _mock_run(status="planned", plan_only=True, configuration_version_id=uuid.uuid4())
        with pytest.raises(ValueError, match="plan-only"):
            await confirm_run(db, run)

    async def test_rejects_non_planned(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued")
        with pytest.raises(ValueError, match="planned"):
            await confirm_run(db, run)

    async def test_rejects_when_workspace_locked(self):
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = True
        ws.lock_id = "lock-ops@example.com"
        db.get.return_value = ws
        run = _mock_run(status="planned")
        with pytest.raises(ValueError, match="locked"):
            await confirm_run(db, run)


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestAPlanOnlyRunCannotReachAnApplyByAnyPath:
    """The guard has to live where every caller funnels through.

    It was originally added to `confirm_run` alone, with a comment claiming
    that covered every caller. It did not: the listener status endpoint
    (`PATCH .../listeners/{lid}/runs/{rid}`) passes a caller-chosen
    `target_status` straight to `transition_run`, and plan-only runs are
    deliberately routed down that branch — so a listener already owning the run
    could step it `planned -> confirmed -> applying` and apply a configuration
    a MANDATORY policy set had rejected.

    That path also skips the workspace manual lock, the staleness guards, the
    speculative-CV check and the mergeability gate, so pinning it here is worth
    more than the plan-only invariant alone.
    """

    async def test_confirmed_is_refused(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planned", plan_only=True)
        with pytest.raises(ValueError, match="plan-only"):
            await transition_run(db, run, "confirmed")

    async def test_applying_is_refused(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="confirmed", plan_only=True)
        with pytest.raises(ValueError, match="plan-only"):
            await transition_run(db, run, "applying")

    async def test_the_states_a_plan_only_run_legitimately_reaches_still_work(self):
        """The guard must not break speculative PR plans or drift runs."""
        for source, target in (
            ("queued", "planning"),
            ("planning", "planned"),
            ("planned", "discarded"),
            ("planning", "errored"),
            ("queued", "canceled"),
        ):
            db = AsyncMock(spec=AsyncSession)
            run = _mock_run(status=source, plan_only=True)
            result = await transition_run(db, run, target)
            assert result.status == target, f"{source} -> {target} was refused"

    async def test_an_apply_capable_run_is_unaffected(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="planned", plan_only=False)
        result = await transition_run(db, run, "confirmed")
        assert result.status == "confirmed"


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestDiscardRun:
    async def test_discards_planned_run(self):
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = True
        ws.lock_id = "lock-123"
        db.get.return_value = ws
        run = _mock_run(status="planned")
        result = await discard_run(db, run)
        assert result.status == "discarded"
        # Discarding a run leaves a manual lock held: runs never take it (#1705).
        assert ws.locked is True
        assert ws.lock_id == "lock-123"

    async def test_rejects_non_planned(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="applying")
        with pytest.raises(ValueError, match="planned"):
            await discard_run(db, run)


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestCancelRun:
    async def test_cancels_non_terminal_run(self):
        db = AsyncMock(spec=AsyncSession)
        ws = MagicMock()
        ws.locked = True
        db.get.return_value = ws
        run = _mock_run(status="planning")
        result = await cancel_run(db, run)
        assert result.status == "canceled"
        assert ws.locked is True  # not the run's lock to release (#1705)

    async def test_rejects_terminal_state(self):
        db = AsyncMock(spec=AsyncSession)
        for state in TERMINAL_STATES:
            run = _mock_run(status=state)
            with pytest.raises(ValueError, match="terminal"):
                await cancel_run(db, run)


# ── queue_run ──────────────────────────────────────────────────────────


class TestQueueRun:
    async def test_queues_pending_run(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="pending")
        result = await queue_run(db, run)
        assert result.status == "queued"


# ── claim_next_run ─────────────────────────────────────────────────────


class TestClaimNextRun:
    async def test_claims_queued_run_for_plan_phase(self):
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued")
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = run
        db.execute.return_value = mock_result

        listener_id = uuid.uuid4()
        pool_id = uuid.uuid4()

        result = await claim_next_run(db, listener_id, pool_id, "listener-1")
        assert result is not None
        claimed_run, phase = result
        assert phase == "plan"
        assert claimed_run.status == "planning"
        assert claimed_run.listener_id == listener_id

    async def test_claims_confirmed_run_for_apply_phase(self):
        db = AsyncMock(spec=AsyncSession)
        # First call (queued query) returns None, second (confirmed query) returns run
        confirmed_run = _mock_run(status="confirmed")
        mock_empty = MagicMock()
        mock_empty.scalar_one_or_none.return_value = None
        mock_confirmed = MagicMock()
        mock_confirmed.scalar_one_or_none.return_value = confirmed_run
        db.execute.side_effect = [mock_empty, mock_confirmed]

        listener_id = uuid.uuid4()
        pool_id = uuid.uuid4()

        # #1837: the pre-plan pre-pass issues its own query before the claim
        # loop, which would consume the first side_effect entry. It is about
        # opening gates, not claiming, and has its own tests.
        with patch(
            "terrapod.services.run_service._open_pre_plan_stages", AsyncMock(return_value=None)
        ):
            result = await claim_next_run(db, listener_id, pool_id, "listener-1")
        assert result is not None
        claimed_run, phase = result
        assert phase == "apply"
        assert claimed_run.status == "applying"
        assert claimed_run.listener_id == listener_id

    async def test_returns_none_when_queue_empty(self):
        db = AsyncMock(spec=AsyncSession)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        db.execute.return_value = mock_result

        pool_id = uuid.uuid4()

        result = await claim_next_run(db, uuid.uuid4(), pool_id)
        assert result is None

    async def test_claiming_pool_is_recorded_on_the_run(self):
        """A fallback pool that claims the run becomes the run's pool (#1085).

        Everything downstream — cancel_job, check_job_status, log streaming,
        the terminal queue re-drive — addresses `run.pool_id`, so it has to
        name the pool actually executing the run, not whichever pool happened
        to be element 0 of the workspace's set.
        """
        primary = uuid.uuid4()
        fallback = uuid.uuid4()
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued", pool_id=primary, pool_extra_ids=[str(fallback)])
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = run
        db.execute.return_value = mock_result

        result = await claim_next_run(db, uuid.uuid4(), fallback, "listener-b")
        assert result is not None
        claimed_run, _ = result
        assert claimed_run.pool_id == fallback
        # The candidate set survives the claim, only re-ordered around the
        # winner: the apply phase is claimed separately and must still be able
        # to fall through if this pool goes dark between plan and apply.
        assert claimed_run.pool_extra_ids == [str(primary)]

    async def test_single_pool_claim_leaves_the_set_untouched(self):
        """Back-compat: a single-pool workspace behaves exactly as before."""
        pool_id = uuid.uuid4()
        db = AsyncMock(spec=AsyncSession)
        run = _mock_run(status="queued", pool_id=pool_id)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = run
        db.execute.return_value = mock_result

        result = await claim_next_run(db, uuid.uuid4(), pool_id, "listener-1")
        assert result is not None
        claimed_run, _ = result
        assert claimed_run.pool_id == pool_id
        assert claimed_run.pool_extra_ids == []


# ── run_events.status_change_channels ─────────────────────────────────


class TestStatusChangeChannels:
    """A status change fans to per-workspace, admin and workspace-list.

    Asserted on the list itself rather than by patching Redis and counting
    awaits: the publish moved behind `post_commit` (#2720), so counting awaits
    inside the transition now measures nothing, and the list is the claim anyway.
    """

    def test_it_is_the_three_channels_in_order(self):
        channels = run_events.status_change_channels("ws-abc")
        assert channels == [
            "tp:run_events:ws-abc",
            "tp:admin_events",
            "tp:workspace_list_events",
        ]

    def test_the_per_workspace_channel_is_scoped_to_the_workspace(self):
        """The one channel the run detail page reads must carry the id."""
        a = run_events.status_change_channels("ws-a")[0]
        b = run_events.status_change_channels("ws-b")[0]
        assert a != b and a.endswith("ws-a") and b.endswith("ws-b")


# ── _publish_run_available ────────────────────────────────────────────


class TestPublishRunAvailable:
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_publishes_to_pool_channel(self, mock_publish):
        """run_available event is published to the pool's listener channel."""
        pool_id = uuid.uuid4()
        run = _mock_run(status="queued")
        run.pool_id = pool_id

        await _publish_run_available(run)

        mock_publish.assert_called_once()
        assert mock_publish.call_args.args[0] == str(pool_id)
        event = mock_publish.call_args.args[1]
        assert event["event"] == "run_available"

    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_handles_publish_failure_gracefully(self, mock_publish):
        """Publishing failure does not raise — the state machine must not break."""
        mock_publish.side_effect = Exception("Redis down")
        run = _mock_run(status="queued")
        run.pool_id = uuid.uuid4()

        # Should not raise
        await _publish_run_available(run)

    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_fans_out_to_every_candidate_pool(self, mock_publish):
        """Every pool in the run's set is notified (#1085).

        The pools are equally eligible, so all of them are told there is
        claimable work — the first listener to claim wins, and SKIP LOCKED
        guarantees only one does.
        """
        primary = uuid.uuid4()
        fallback = uuid.uuid4()
        run = _mock_run(status="queued", pool_id=primary, pool_extra_ids=[str(fallback)])

        await _publish_run_available(run)

        channels = [c.args[0] for c in mock_publish.call_args_list]
        assert channels == [str(primary), str(fallback)]
        # Each event names the pool it was addressed to — a listener uses it to
        # decide whether the notification is for a pool it serves.
        for call in mock_publish.call_args_list:
            assert call.args[1]["event"] == "run_available"
            assert call.args[1]["pool_id"] == call.args[0]

    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_unassigned_run_publishes_nothing(self, mock_publish):
        run = _mock_run(status="queued", pool_id=None)
        await _publish_run_available(run)
        mock_publish.assert_not_called()


# ── complete_plan / complete_apply ────────────────────────────────────


@pytest.fixture
def _mock_db():
    db = AsyncMock(spec=AsyncSession)
    db.flush = AsyncMock()
    db.get = AsyncMock(return_value=None)
    return db


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestCompletePlan:
    """`complete_plan` is the shared landing point for both the runner-driven
    `/plan-result` POST and the reconciler-driven listener Job-status path.
    Critical property: it is idempotent against re-entry from either path.
    """

    @pytest.fixture(autouse=True)
    def _stub_policy_gate(self):
        """complete_plan calls the post-plan OPA policy gate (#343). These
        tests use a MagicMock db, so stub the gate to a clean pass — the
        gate has its own dedicated tests in test_policy_set_service."""
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="passed"),
        ):
            yield

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_no_op_when_already_past_planning(self, _stage, _avail, _evt, _mock_db):
        """If the run is already `planned`, the call is a no-op — the racing
        path won. No transition_run, no flush, run returned unchanged."""
        run = _mock_run(status="planned")
        result = await complete_plan(_mock_db, run)
        assert result.status == "planned"
        # transition_run was never called → no flush
        _mock_db.flush.assert_not_called()

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_clean_plan_transitions_to_planned(self, _stage, _avail, _evt, _mock_db):
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)
        run.has_changes = True
        result = await complete_plan(_mock_db, run, has_changes=True)
        assert result.status == "planned"
        assert result.has_changes is True

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_zero_change_non_speculative_short_circuits_to_applied(
        self, _stage, _avail, _evt, _fire, _mock_db
    ):
        """A non-plan-only run that produced no changes goes straight to
        `applied` (no apply Job needed; otherwise we d burn an empty apply
        and trip the duplicate-serial 500 on state upload)."""
        run = _mock_run(
            status="planning", plan_started_at=datetime.now(UTC), plan_only=False, auto_apply=False
        )
        result = await complete_plan(_mock_db, run, has_changes=False)
        assert result.status == "applied"

    # ── #2775: the zero-change path still asks the auto-merge gate ──────────
    #
    # `_evaluate_merge_gate` is the ONE producer of `vcs_apply_completed`, which
    # has no periodic sweep and one other caller (a PR comment command). So a
    # run that does not enqueue it is a run the gate is never asked about, and a
    # pull request whose Terraform change is a no-op sat unmerged behind a green
    # `applied` run with nothing to explain why.
    #
    # Every assertion below filters the enqueue calls BY EVENT NAME rather than
    # counting them: `transition_run` enqueues notification and VCS-status
    # triggers through the same function, so `assert_awaited_once` would be
    # asserting something else entirely and would pass for the wrong reason.

    @staticmethod
    def _gate_calls(enqueue):
        return [c for c in enqueue.await_args_list if c.args and c.args[0] == "vcs_apply_completed"]

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_a_zero_change_run_asks_the_merge_gate_about_its_pull_request(
        self, _stage, _avail, _evt, _fire, _mock_db
    ):
        run = _mock_run(
            status="planning", plan_started_at=datetime.now(UTC), plan_only=False, auto_apply=False
        )
        # Explicit, not left to the fixture: an unset MagicMock attribute is
        # truthy, so the guard would pass for a reason that is not this test's.
        run.vcs_pull_request_number = 42
        # The shared `_mock_db` returns None from `db.get`, and both follow-ups
        # guard on the workspace still existing -- so without this the test
        # would pass or fail at a guard rather than at the thing under test.
        _mock_db.get = AsyncMock(return_value=_mock_workspace())

        with (
            patch("terrapod.services.scheduler.enqueue_trigger", new_callable=AsyncMock) as enqueue,
            patch(
                "terrapod.services.run_service._invalidate_sibling_pr_plans",
                new_callable=AsyncMock,
            ),
        ):
            result = await complete_plan(_mock_db, run, has_changes=False)

        assert result.status == "applied"
        gate = self._gate_calls(enqueue)
        assert len(gate) == 1, "the merge gate was not asked about a zero-change run"
        assert gate[0].args[1]["pr_number"] == 42
        assert gate[0].args[1]["run_id"] == str(run.id)
        assert gate[0].kwargs["dedup_key"] == f"vcs_apply_completed:{run.id}"

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_a_zero_change_run_does_not_invalidate_sibling_pr_plans(
        self, _stage, _avail, _evt, _fire, _mock_db
    ):
        """The half that must NOT fire, and the reason the pair had to be split.

        `_invalidate_sibling_pr_plans` is scoped by its own docstring to "after a
        successful state-mutating apply, sibling PR plans against pre-apply state
        are no longer valid". A zero-change apply moves no serial -- that is why
        the short-circuit exists -- so those plans are still valid and cancelling
        them would be a new defect wearing the shape of a fix.
        """
        run = _mock_run(
            status="planning", plan_started_at=datetime.now(UTC), plan_only=False, auto_apply=False
        )
        run.vcs_pull_request_number = 42
        _mock_db.get = AsyncMock(return_value=_mock_workspace())

        with (
            patch("terrapod.services.scheduler.enqueue_trigger", new_callable=AsyncMock),
            patch(
                "terrapod.services.run_service._invalidate_sibling_pr_plans",
                new_callable=AsyncMock,
            ) as invalidate,
        ):
            await complete_plan(_mock_db, run, has_changes=False)

        invalidate.assert_not_awaited()

    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_a_zero_change_run_with_no_pull_request_asks_nothing(
        self, _stage, _avail, _evt, _fire, _mock_db
    ):
        """A CLI plan or a drift sweep has no PR for a gate to be about."""
        run = _mock_run(
            status="planning", plan_started_at=datetime.now(UTC), plan_only=False, auto_apply=False
        )
        run.vcs_pull_request_number = None
        # A workspace IS reachable, so a pass here is the PR guard and not the
        # workspace one.
        _mock_db.get = AsyncMock(return_value=_mock_workspace())

        with (
            patch("terrapod.services.scheduler.enqueue_trigger", new_callable=AsyncMock) as enqueue,
            patch(
                "terrapod.services.run_service._invalidate_sibling_pr_plans",
                new_callable=AsyncMock,
            ),
        ):
            await complete_plan(_mock_db, run, has_changes=False)

        assert self._gate_calls(enqueue) == []

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    async def test_auto_apply_advances_to_confirmed(self, _stage, _avail, _evt, _mock_db):
        run = _mock_run(
            status="planning", plan_started_at=datetime.now(UTC), plan_only=False, auto_apply=True
        )
        result = await complete_plan(_mock_db, run, has_changes=True)
        assert result.status == "confirmed"

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.resolve_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    async def test_failed_post_plan_stage_errors_run(
        self, mock_create, mock_resolve, _avail, _evt, _mock_db
    ):
        """A failed post-plan task stage transitions the run to `errored`
        instead of `planned`."""
        ts = MagicMock()
        ts.id = uuid.uuid4()
        mock_create.return_value = ts
        mock_resolve.return_value = "failed"

        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)
        result = await complete_plan(_mock_db, run, has_changes=True)
        assert result.status == "errored"

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.resolve_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    async def test_pending_post_plan_stage_keeps_run_in_planning(
        self, mock_create, mock_resolve, _avail, _evt, _mock_db
    ):
        """A still-pending post-plan stage leaves the run in `planning` so
        the next reconciler tick re-checks. No transition fires."""
        ts = MagicMock()
        ts.id = uuid.uuid4()
        mock_create.return_value = ts
        mock_resolve.return_value = "running"

        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)
        result = await complete_plan(_mock_db, run, has_changes=True)
        assert result.status == "planning"


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestCompleteApply:
    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_service.fire_run_triggers",
        new_callable=AsyncMock,
    )
    async def test_no_op_when_not_applying(self, _fire, _avail, _evt, _mock_db):
        run = _mock_run(status="applied")
        result = await complete_apply(_mock_db, run)
        assert result.status == "applied"
        _mock_db.flush.assert_not_called()

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_service.fire_run_triggers",
        new_callable=AsyncMock,
    )
    async def test_applying_transitions_to_applied(self, _fire, _avail, _evt, _mock_db):
        run = _mock_run(status="applying", apply_started_at=datetime.now(UTC))
        result = await complete_apply(_mock_db, run)
        assert result.status == "applied"

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock)
    async def test_a_real_apply_still_earns_BOTH_follow_ups(self, _fire, _avail, _evt, _mock_db):
        """The contrast, and the direction splitting the pair could break (#2775).

        A state-mutating apply earns the sibling invalidation as well as the
        merge gate. Dropping it while moving the gate out would silently leave
        sibling PR plans against superseded state, which `tofu apply tfplan`
        then refuses with a state-lineage error -- the thing
        `_invalidate_sibling_pr_plans` exists to pre-empt.
        """
        run = _mock_run(status="applying", apply_started_at=datetime.now(UTC))
        run.vcs_pull_request_number = 42
        _mock_db.get = AsyncMock(return_value=_mock_workspace())

        with (
            patch("terrapod.services.scheduler.enqueue_trigger", new_callable=AsyncMock) as enqueue,
            patch(
                "terrapod.services.run_service._invalidate_sibling_pr_plans",
                new_callable=AsyncMock,
            ) as invalidate,
        ):
            result = await complete_apply(_mock_db, run)

        assert result.status == "applied"
        invalidate.assert_awaited_once()
        gate = [c for c in enqueue.await_args_list if c.args and c.args[0] == "vcs_apply_completed"]
        assert len(gate) == 1, "a real apply stopped asking the merge gate"


# ── AI plan-summary trigger (#401) ─────────────────────────────────────


class TestEnqueueAIPlanSummary:
    async def test_no_op_when_globally_disabled(self):
        run = _mock_run()
        with (
            patch("terrapod.config.settings") as mock_settings,
            patch(
                "terrapod.services.scheduler.enqueue_trigger",
                new_callable=AsyncMock,
            ) as mock_enq,
        ):
            mock_settings.ai_summary.enabled = False
            await _enqueue_ai_plan_summary(run, "plan_summary")
            mock_enq.assert_not_called()

    async def test_enqueues_trigger_when_enabled(self):
        run = _mock_run()
        with (
            patch("terrapod.config.settings") as mock_settings,
            patch(
                "terrapod.services.scheduler.enqueue_trigger",
                new_callable=AsyncMock,
            ) as mock_enq,
        ):
            mock_settings.ai_summary.enabled = True
            await _enqueue_ai_plan_summary(run, "plan_summary")
            mock_enq.assert_awaited_once()
            args, kwargs = mock_enq.call_args
            assert args[0] == "ai_plan_summary"
            assert args[1] == {"run_id": str(run.id), "kind": "plan_summary"}
            assert kwargs.get("dedup_key") == f"aisum:{run.id}:plan_summary"

    async def test_handles_enqueue_failure_silently(self):
        run = _mock_run()
        with (
            patch("terrapod.config.settings") as mock_settings,
            patch(
                "terrapod.services.scheduler.enqueue_trigger",
                new_callable=AsyncMock,
                side_effect=RuntimeError("redis down"),
            ),
        ):
            mock_settings.ai_summary.enabled = True
            # Must not raise — feature is best-effort, never breaks runs
            await _enqueue_ai_plan_summary(run, "plan_summary")


# ── Cancel-while-applying: canceling intermediate + reality-wins resolution ──


class TestCancelWhileApplying:
    """`applying` → `canceling` (not direct → `canceled`).

    The cancel route sends `cancel_job` to the listener so the K8s Job
    is deleted, but the run's terminal status is decided by what the
    apply actually did — never by the cancel intent alone. Otherwise
    we risk marking a run "canceled" while real infrastructure
    changed (the worst possible outcome for an IaC platform).
    """

    @pytest.mark.asyncio
    async def test_applying_cancel_transitions_to_canceling_not_canceled(self):
        from terrapod.services import run_service

        run = MagicMock()
        run.id = uuid.uuid4()
        run.workspace_id = uuid.uuid4()
        run.pool_id = uuid.uuid4()
        run.job_name = "tpjob-abc"
        run.status = "applying"

        db = AsyncMock()
        ws = MagicMock()
        ws.locked = True
        db.get.return_value = ws

        async def _transition(_db, _run, target, **_):
            _run.status = target
            return _run

        with (
            patch.object(run_service, "transition_run", new=AsyncMock(side_effect=_transition)),
            patch.object(run_service, "publish_cancel_job", new=AsyncMock()) as mock_publish,
        ):
            result = await run_service.cancel_run(db, run)

        # Reality check: status went to canceling, NOT canceled. Workspace
        # stays locked (the apply Job is still alive until reconciler
        # confirms otherwise).
        assert result.status == "canceling"
        assert ws.locked is True
        # The cancel_job event MUST have been published — without it the
        # listener doesn't know to delete the Job and we have a true
        # zombie apply.
        mock_publish.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_confirmed_cancel_goes_direct_to_canceled(self):
        """confirmed has no Job yet (claim is atomic with confirmed→applying)
        so the canceling intermediate isn't needed — straight to canceled
        and unlock the workspace."""
        from terrapod.services import run_service

        run = MagicMock()
        run.id = uuid.uuid4()
        run.workspace_id = uuid.uuid4()
        run.pool_id = None
        run.job_name = None
        run.status = "confirmed"

        db = AsyncMock()
        ws = MagicMock()
        ws.locked = True
        ws.lock_id = "lock-1"
        db.get.return_value = ws

        async def _transition(_db, _run, target, **_):
            _run.status = target
            return _run

        with (
            patch.object(run_service, "transition_run", new=AsyncMock(side_effect=_transition)),
            patch.object(run_service, "publish_cancel_job", new=AsyncMock()),
        ):
            result = await run_service.cancel_run(db, run)

        assert result.status == "canceled"
        assert ws.locked is True  # not the run's lock to release (#1705)
        assert ws.lock_id == "lock-1"


class TestResolveCancelingRun:
    """The reconciler resolves a `canceling` run to a terminal status
    based on observable Job outcome and whether a state-version was
    actually uploaded. State-version presence is the ground truth: if
    state landed, real infra changed, and the run is `applied`
    regardless of the cancel intent.
    """

    @pytest.mark.asyncio
    async def test_state_uploaded_resolves_to_applied(self):
        """Apply landed before the kill (or completed naturally) — state
        is recorded, so the terminal MUST be applied. We never claim
        "canceled" while a state-version exists for this run."""
        from terrapod.services import run_service

        run = MagicMock()
        run.id = uuid.uuid4()
        run.workspace_id = uuid.uuid4()
        run.status = "canceling"

        db = AsyncMock()
        # One StateVersion row → state was uploaded.
        sv_result = MagicMock()
        sv_result.scalar_one_or_none = MagicMock(return_value=MagicMock())
        db.execute.return_value = sv_result

        ws = MagicMock()
        ws.locked = True
        ws.state_diverged = False
        db.get.return_value = ws

        async def _transition(_db, _run, target, **_):
            _run.status = target
            return _run

        with patch.object(run_service, "transition_run", new=AsyncMock(side_effect=_transition)):
            result = await run_service.resolve_canceling_run(db, run, job_status="deleted")

        assert result.status == "applied"
        # A manual lock stays held (#1705); state_diverged NOT set (state is fine).
        assert ws.locked is True
        assert ws.state_diverged is False

    @pytest.mark.asyncio
    async def test_clean_kill_no_state_resolves_to_canceled_with_drift_flag(self):
        """Job was killed before state was uploaded — best case the cancel
        arrived before any mutation, worst case it killed mid-mutation.
        Without a runner-side "nothing applied" report we can't tell,
        so we set state_diverged as the operator-visible drift signal.
        """
        from terrapod.services import run_service

        run = MagicMock()
        run.id = uuid.uuid4()
        run.workspace_id = uuid.uuid4()
        run.status = "canceling"

        db = AsyncMock()
        sv_result = MagicMock()
        sv_result.scalar_one_or_none = MagicMock(return_value=None)
        db.execute.return_value = sv_result

        ws = MagicMock()
        ws.locked = True
        ws.state_diverged = False
        db.get.return_value = ws

        async def _transition(_db, _run, target, **_):
            _run.status = target
            return _run

        with patch.object(run_service, "transition_run", new=AsyncMock(side_effect=_transition)):
            result = await run_service.resolve_canceling_run(db, run, job_status="deleted")

        assert result.status == "canceled"
        assert ws.locked is True  # not the run's lock to release (#1705)
        # The whole point: signal the operator that real infra may have
        # moved without a state record. Without this flag the
        # "canceled" outcome would silently hide possible drift.
        assert ws.state_diverged is True

    @pytest.mark.asyncio
    async def test_failed_no_state_resolves_to_errored_with_drift_flag(self):
        from terrapod.services import run_service

        run = MagicMock()
        run.id = uuid.uuid4()
        run.workspace_id = uuid.uuid4()
        run.status = "canceling"

        db = AsyncMock()
        sv_result = MagicMock()
        sv_result.scalar_one_or_none = MagicMock(return_value=None)
        db.execute.return_value = sv_result

        ws = MagicMock()
        ws.locked = True
        ws.state_diverged = False
        db.get.return_value = ws

        async def _transition(_db, _run, target, error_message=""):
            _run.status = target
            _run.error_message = error_message
            return _run

        with patch.object(run_service, "transition_run", new=AsyncMock(side_effect=_transition)):
            result = await run_service.resolve_canceling_run(db, run, job_status="failed")

        assert result.status == "errored"
        assert "no state-version" in result.error_message
        assert ws.state_diverged is True


class TestCompletePlanSurvivesADuplicatePost:
    """A retried `/plan-result` must not wedge a run.

    A3C7 observed a run stuck in `planning` after a second plan-result reached
    it (GHSA-63m3-56rj-qqfh). Authentication stops the forged case, but it does
    not stop the ordinary one: the runner retries this POST by design, so a
    duplicate arriving while a gate holds the run in `planning` is a normal
    event, not an attack. The existing idempotency guard does not cover it —
    that guard returns early only once the run has LEFT `planning`, and a gated
    run has not.
    """

    @pytest.fixture
    def _stage_none(self):
        with patch(
            "terrapod.services.run_task_service.create_task_stage",
            new_callable=AsyncMock,
            return_value=None,
        ):
            yield

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    async def test_a_gated_run_still_completes_after_a_duplicate(
        self, _avail, _evt, _mock_db, _stage_none
    ):
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)

        # Two posts arrive while a mandatory policy holds the run.
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="blocked"),
        ):
            await complete_plan(_mock_db, run, has_changes=True)
            await complete_plan(_mock_db, run, has_changes=True)
        assert run.status == "planning", "a blocked policy gate must hold the run"

        # The gate clears (an override, or the policy passing on re-evaluation).
        # The run must still be able to finish — if the duplicate had wedged it,
        # this is where it would fail to move.
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="passed"),
        ):
            result = await complete_plan(_mock_db, run, has_changes=True)
        assert result.status == "planned"

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    async def test_the_plan_finished_timestamp_is_not_moved_by_a_retry(
        self, _avail, _evt, _mock_db, _stage_none
    ):
        # It is stamped before the gates, so a retry re-enters that code. The
        # timestamp means "when the plan finished", not "when we last heard
        # about it" — a retry must not slide it forward.
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="blocked"),
        ):
            await complete_plan(_mock_db, run, has_changes=True)
            first = run.plan_finished_at
            assert first is not None
            await complete_plan(_mock_db, run, has_changes=True)
        assert run.plan_finished_at == first


class TestCompletePlanRefreshesThePRComment:
    """The PR status comment is refreshed when the plan lands.

    The poller enqueues the comment when it *creates* the run, before the plan
    has run: no resource counts, no cost estimate, no gate verdicts exist at
    that moment. `complete_plan` is where all three become true — including on
    the paths that stop early because a gate is holding the run, which is the
    state the comment most needs to report.

    Reuses this module's `_mock_run` and `_mock_db` rather than standing up a
    second complete_plan harness.
    """

    @pytest.fixture(autouse=True)
    def _stub_policy_gate(self):
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="passed"),
        ):
            yield

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    @patch("terrapod.services.vcs_status_comment.refresh_for_run", new_callable=AsyncMock)
    async def test_a_finished_plan_refreshes_the_comment(
        self, refresh, _stage, _avail, _evt, _mock_db
    ):
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)
        run.has_changes = True
        await complete_plan(_mock_db, run, has_changes=True)
        refresh.assert_awaited_once()

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    @patch("terrapod.services.vcs_status_comment.refresh_for_run", new_callable=AsyncMock)
    async def test_a_run_held_at_the_policy_gate_still_refreshes(
        self, refresh, _stage, _avail, _evt, _mock_db
    ):
        """The blocked case is the one the comment exists to explain."""
        run = _mock_run(status="planning", plan_started_at=datetime.now(UTC), plan_only=True)
        run.has_changes = True
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="policy_failed"),
        ):
            await complete_plan(_mock_db, run, has_changes=True)
        refresh.assert_awaited_once()

    @patch("terrapod.services.run_events.defer_status_change")
    @patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock)
    @patch(
        "terrapod.services.run_task_service.create_task_stage",
        new_callable=AsyncMock,
        return_value=None,
    )
    @patch("terrapod.services.vcs_status_comment.refresh_for_run", new_callable=AsyncMock)
    async def test_the_losing_racer_does_not_refresh(self, refresh, _stage, _avail, _evt, _mock_db):
        """Both completion paths can race; only the winner reports."""
        run = _mock_run(status="planned")
        await complete_plan(_mock_db, run)
        refresh.assert_not_awaited()


# ── Runner-token revocation on a terminal transition (GHSA-xmrf-hxq9-m59m) ──


class TestATerminalTransitionRevokesTheRunsRunnerTokens:
    """A runner token is a stateless HMAC good for its whole TTL — up to two
    hours — so a token from a finished run kept authenticating long after there
    was anything legitimate left for it to do. The terminal transition is what
    makes the revocation prompt; the auth path's own run-status check is what
    makes it correct when the marker was never written.

    Asserted on the observable effect — the marker in Redis — rather than on
    "the function was called", so moving the call does not break the test and
    deleting it does.
    """

    @staticmethod
    def _redis():
        redis = MagicMock()
        redis.set = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        redis.publish = AsyncMock()
        return redis

    @staticmethod
    def _db():
        """An `applied` transition fires run triggers, which does its own select —
        so the session needs a result it can walk, not a bare AsyncMock."""
        db = AsyncMock(spec=AsyncSession)
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result)
        return db

    @pytest.mark.parametrize(
        ("start", "terminal"),
        [
            ("applying", "applied"),
            ("planning", "errored"),
            ("planned", "discarded"),
            ("queued", "canceled"),
        ],
    )
    async def test_every_terminal_status_writes_the_marker(self, start, terminal):
        db = self._db()
        run = _mock_run(status=start)
        redis = self._redis()

        with patch("terrapod.redis.client.get_redis_client", return_value=redis):
            await transition_run(db, run, terminal)

        keys = [c.args[0] for c in redis.set.await_args_list if c.args]
        assert f"tp:runtok_state:{run.id}" in keys, (
            f"no revocation marker after {start} -> {terminal}; a runner token for "
            "this run stays usable for the rest of its TTL"
        )
        marker = next(c for c in redis.set.await_args_list if c.args[0].endswith(str(run.id)))
        # `revoked:<unix seconds>` since #2564 -- the stamp bounds the two-minute
        # window in which the runner may finish uploading this phase's own log.
        # What matters here is the head, which is what every reader keys on.
        assert marker.args[1].split(":", 1)[0] == "revoked"

    async def test_a_non_terminal_transition_writes_no_marker(self):
        """The other direction: revoking on `planning` would kill the Job that is
        about to use the token."""
        db = self._db()
        run = _mock_run(status="queued")
        redis = self._redis()

        with patch("terrapod.redis.client.get_redis_client", return_value=redis):
            await transition_run(db, run, "planning")

        keys = [c.args[0] for c in redis.set.await_args_list if c.args]
        assert f"tp:runtok_state:{run.id}" not in keys

    async def test_the_transition_survives_an_unreachable_redis(self):
        """It is inside the state machine. A run must reach its terminal state
        whether or not the marker can be written — the auth path's status check
        is what makes the outcome correct anyway."""
        db = self._db()
        run = _mock_run(status="applying")

        with patch(
            "terrapod.redis.client.get_redis_client",
            side_effect=RuntimeError("redis is away"),
        ):
            result = await transition_run(db, run, "applied")

        assert result.status == "applied"


@pytest.mark.usefixtures("_stub_post_plan_stages")
class TestAStandaloneConfigureIsNotAStateChange:
    """`applied` is a configure's terminal too, and three side effects on that
    transition are about tofu/terraform state having moved (#1974).

    All three are wrong for a playbook run, and two of them are wrong in the
    dangerous direction: they would record a reconciliation that did not happen,
    hiding a real divergence behind a configure. A COMPOSITE is deliberately
    held to the opposite rule -- its apply genuinely moved state -- which is why
    the predicate cannot be `is_configure` alone.
    """

    def _ws(self):
        ws = MagicMock()
        ws.state_diverged = True
        ws.drift_detection_enabled = True
        ws.drift_status = "drifted"
        ws.drift_last_checked_at = None
        ws.drift_latest_run_id = uuid.uuid4()
        ws.locked = False
        ws.lock_id = None
        return ws

    async def _apply(self, run, ws):
        db = AsyncMock()
        db.get = AsyncMock(return_value=ws)
        with (
            patch(
                "terrapod.services.run_service.fire_run_triggers", new_callable=AsyncMock
            ) as fire,
            patch("terrapod.services.run_service._enqueue_notification", new_callable=AsyncMock),
            patch("terrapod.services.run_service._publish_run_available", new_callable=AsyncMock),
            patch(
                "terrapod.services.run_service._enqueue_pulumi_run_ended", new_callable=AsyncMock
            ),
            patch("terrapod.auth.runner_token_state.revoke_run_tokens", new_callable=AsyncMock),
        ):
            await transition_run(db, run, "applied")
        return fire

    async def test_a_standalone_configure_fires_no_run_triggers(self):
        """A run trigger means "this workspace's state changed, re-plan what
        depends on it". A playbook changed no state."""
        run = _mock_run(status="configuring", is_configure=True, configure_after_apply=False)
        fire = await self._apply(run, self._ws())
        fire.assert_not_awaited()

    async def test_a_standalone_configure_does_not_clear_state_divergence(self):
        run = _mock_run(status="configuring", is_configure=True, configure_after_apply=False)
        ws = self._ws()
        await self._apply(run, ws)
        assert ws.state_diverged is True, "a playbook run cleared a real state divergence"

    async def test_a_standalone_configure_does_not_reset_the_drift_status(self):
        """Resetting it would suppress the next real drift check on the strength
        of work that never looked at state."""
        run = _mock_run(status="configuring", is_configure=True, configure_after_apply=False)
        ws = self._ws()
        await self._apply(run, ws)
        assert ws.drift_status == "drifted"
        assert ws.drift_last_checked_at is None

    async def test_a_composite_still_gets_all_three(self):
        """The contrast, and the reason this is a relationship rather than a
        per-run property: a composite's apply did move state, so suppressing
        these for it would be the opposite defect."""
        run = _mock_run(
            status="configuring",
            is_configure=True,
            configure_after_apply=True,
            apply_started_at=datetime.now(UTC),
        )
        ws = self._ws()
        fire = await self._apply(run, ws)
        fire.assert_awaited_once()
        assert ws.state_diverged is False
        assert ws.drift_status == "no_drift"

    async def test_an_ordinary_apply_is_unchanged(self):
        run = _mock_run(status="applying", apply_started_at=datetime.now(UTC))
        ws = self._ws()
        fire = await self._apply(run, ws)
        fire.assert_awaited_once()
        assert ws.state_diverged is False
        assert ws.drift_status == "no_drift"
