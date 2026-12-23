"""Tests for run reconciler — periodic task that drives run state transitions."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.services.run_reconciler import (
    DEFAULT_STALE_TIMEOUT_SECONDS,
    _check_stale,
    _check_unschedulable,
    _handle_failed,
    _handle_succeeded,
    _reconcile_one,
    _refresh_pool_queue_depth,
)


def _outcome_for(run, engine="terraform"):
    """The decision the reconciler would have obtained for this run.

    Tests that drive `_handle_succeeded` directly are exercising the *execution*
    of a decision, so they resolve it the same way production does rather than
    hand-constructing one — otherwise they could pin an outcome the engine would
    never actually produce.
    """
    from terrapod.engines import strategy_for

    return strategy_for(engine).resolve_terminal(
        run_status=run.status, run_source=run.source, job_status="succeeded"
    )


def _mock_run(**kwargs):
    run = MagicMock()
    run.id = kwargs.get("id", uuid.uuid4())
    run.status = kwargs.get("status", "planning")
    run.workspace_id = kwargs.get("workspace_id", uuid.uuid4())
    run.pool_id = kwargs.get("pool_id", uuid.uuid4())
    run.job_name = kwargs.get("job_name", "tprun-abc123-plan")
    run.job_namespace = kwargs.get("job_namespace", "terrapod-runners")
    run.plan_started_at = kwargs.get("plan_started_at", None)
    run.plan_finished_at = kwargs.get("plan_finished_at", None)
    run.plan_state_serial = kwargs.get("plan_state_serial", None)
    run.discard_reason = kwargs.get("discard_reason", None)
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
    run.auto_apply = kwargs.get("auto_apply", False)
    # `create_run` snapshots the boolean and the mode together, so the fixture
    # derives one from the other unless a test states a conditional mode. It
    # must be set EXPLICITLY: `resolve_auto_apply_mode` reads the mode alone
    # since #2503, and an unset MagicMock attribute resolves to `never` -- so a
    # fixture carrying only the boolean would silently never auto-apply.
    run.auto_apply_mode = kwargs.get("auto_apply_mode", "always" if run.auto_apply else "never")
    run.plan_only = kwargs.get("plan_only", False)
    run.error_message = kwargs.get("error_message", "")
    run.vcs_pull_request_number = kwargs.get("vcs_pull_request_number", None)
    run.vcs_commit_sha = kwargs.get("vcs_commit_sha", None)
    run.is_drift_detection = kwargs.get("is_drift_detection", False)
    # The configure half (#1974), explicit for the same reason as the
    # attributes above: an unset MagicMock attribute is truthy, so every run
    # would read as a COMPOSITE -- `complete_apply` would hand it over to a
    # configure instead of completing it, and the shipped default is that a run
    # carries no configure at all.
    run.is_configure = kwargs.get("is_configure", False)
    run.configure_after_apply = kwargs.get("configure_after_apply", False)
    run.configure_started_at = kwargs.get("configure_started_at", None)
    run.configure_finished_at = kwargs.get("configure_finished_at", None)
    # Default `has_changes=True` so existing tests keep matching the
    # "real plan with changes" path — only the no-op short-circuit cares.
    run.has_changes = kwargs.get("has_changes", True)
    return run


# ── _reconcile_one ────────────────────────────────────────────────────


class TestReconcileOne:
    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_publishes_check_job_status_and_stream_logs(self, mock_publish, mock_get_status):
        """Reconciler publishes check_job_status and stream_logs events with phase."""
        db = AsyncMock()
        run = _mock_run()
        mock_get_status.return_value = "running"

        await _reconcile_one(db, run, "terraform")

        assert mock_publish.call_count == 2
        events = [call.args[1]["event"] for call in mock_publish.call_args_list]
        assert "check_job_status" in events
        assert "stream_logs" in events
        # Verify phase is included in events
        for call in mock_publish.call_args_list:
            assert "phase" in call.args[1]
            assert call.args[1]["phase"] == "plan"

    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_publishes_apply_phase_for_applying_run(self, mock_publish, mock_get_status):
        """Reconciler passes phase=apply for runs in applying status."""
        db = AsyncMock()
        run = _mock_run(status="applying")
        mock_get_status.return_value = "running"

        await _reconcile_one(db, run, "terraform")

        for call in mock_publish.call_args_list:
            assert call.args[1]["phase"] == "apply"
        # Verify get_job_status_from_redis called with phase
        mock_get_status.assert_called_once_with(str(run.id), "apply")

    @patch("terrapod.services.run_reconciler._handle_succeeded", new_callable=AsyncMock)
    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_handles_succeeded_status(self, mock_publish, mock_get_status, mock_handle):
        db = AsyncMock()
        run = _mock_run()
        mock_get_status.return_value = "succeeded"

        await _reconcile_one(db, run, "terraform")

        # Now carries the engine's decision as well as the run: the reconciler
        # asks what a finished Job means before acting on it.
        mock_handle.assert_called_once()
        called_db, called_run, outcome = mock_handle.call_args.args
        assert (called_db, called_run) == (db, run)
        assert outcome.action == "complete_plan"

    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_handles_failed_status(self, mock_publish, mock_get_status, mock_handle):
        db = AsyncMock()
        run = _mock_run()
        mock_get_status.return_value = "failed"

        await _reconcile_one(db, run, "terraform")

        mock_handle.assert_called_once_with(db, run, "Job failed")

    @patch("terrapod.services.run_reconciler._check_stale", new_callable=AsyncMock)
    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_checks_stale_when_no_status(self, mock_publish, mock_get_status, mock_stale):
        db = AsyncMock()
        run = _mock_run()
        mock_get_status.return_value = None

        await _reconcile_one(db, run, "terraform")

        mock_stale.assert_called_once_with(db, run)

    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_running_status_is_noop(self, mock_publish, mock_get_status):
        """Running status means Job is still in progress — no transition."""
        db = AsyncMock()
        run = _mock_run()
        mock_get_status.return_value = "running"

        await _reconcile_one(db, run, "terraform")

        # No transition calls — just publish events and return
        assert mock_publish.call_count == 2


# ── _handle_succeeded ─────────────────────────────────────────────────


_PERSIST_PATCH = "terrapod.services.run_reconciler._persist_live_log_if_missing"


class TestHandleSucceeded:
    @pytest.fixture(autouse=True)
    def _stub_policy_gate(self):
        """complete_plan now runs a post-plan OPA policy gate (#343).
        These tests use a mock db, so stub the gate to a clean pass —
        the gate has its own dedicated tests in test_policy_set_service."""
        with patch(
            "terrapod.services.policy_set_service.evaluate_post_plan",
            new=AsyncMock(return_value="passed"),
        ):
            yield

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_plan_succeeded_transitions_to_planned(
        self, mock_transition, mock_stage, mock_persist
    ):
        db = AsyncMock()
        # A Terraform workspace, which the post-plan gates consult (#1567).
        db.get.return_value = MagicMock(engine="terraform", security_scan_enforcement="off")
        run = _mock_run(status="planning")
        mock_stage.return_value = None
        mock_transition.return_value = run

        await _handle_succeeded(db, run, _outcome_for(run))

        mock_transition.assert_called_once_with(db, run, "planned")
        mock_persist.assert_called_once_with(db, run, "plan")

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_plan_with_auto_apply_transitions_to_confirmed(
        self, mock_transition, mock_stage, mock_persist
    ):
        db = AsyncMock()
        # Auto-apply respects a manual lock — return an unlocked workspace so
        # the auto-confirm proceeds.
        db.get.return_value = MagicMock(locked=False, plan_expiry_seconds=None)
        run = _mock_run(status="planning", auto_apply=True)
        mock_stage.return_value = None
        # First call returns planned run, second returns confirmed
        planned_run = _mock_run(status="planned", auto_apply=True, plan_only=False)
        confirmed_run = _mock_run(status="confirmed", auto_apply=True)
        mock_transition.side_effect = [planned_run, confirmed_run]

        await _handle_succeeded(db, run, _outcome_for(run))

        assert mock_transition.call_count == 2
        assert mock_transition.call_args_list[0].args[2] == "planned"
        assert mock_transition.call_args_list[1].args[2] == "confirmed"

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_auto_apply_blocked_by_manual_lock_stays_planned(
        self, mock_transition, mock_stage, mock_persist
    ):
        """A manually locked workspace must not auto-apply: the run settles in
        `planned` (one transition) and is NOT auto-confirmed."""
        db = AsyncMock()
        db.get.return_value = MagicMock(
            locked=True, plan_expiry_seconds=None
        )  # workspace is locked
        db.scalar.return_value = None  # no newer run (isolate the lock behaviour)
        run = _mock_run(status="planning", auto_apply=True)
        mock_stage.return_value = None
        planned_run = _mock_run(status="planned", auto_apply=True, plan_only=False)
        mock_transition.side_effect = [planned_run]

        await _handle_succeeded(db, run, _outcome_for(run))

        # Only the planned transition fired — no auto-confirm past the lock.
        assert mock_transition.call_count == 1
        assert mock_transition.call_args_list[0].args[2] == "planned"

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_plan_with_no_changes_skips_apply(
        self, mock_transition, mock_stage, mock_persist
    ):
        """has_changes=False short-circuits planned → applied without an apply Job.

        Regression for the state-upload 500 cycle: tofu apply of a no-changes
        plan doesn't bump the state serial, so the runner's PUT
        /artifacts/state hits the unique constraint on (workspace_id, serial)
        and 500s. Skipping the apply Job entirely avoids the round-trip.
        """
        db = AsyncMock()
        run = _mock_run(status="planning", auto_apply=False, plan_only=False, has_changes=False)
        mock_stage.return_value = None
        planned_run = _mock_run(
            status="planned", auto_apply=False, plan_only=False, has_changes=False
        )
        applied_run = _mock_run(
            status="applied", auto_apply=False, plan_only=False, has_changes=False
        )
        mock_transition.side_effect = [planned_run, applied_run]
        ws = MagicMock()
        ws.locked = True
        ws.plan_expiry_seconds = None
        db.get.return_value = ws

        await _handle_succeeded(db, run, _outcome_for(run))

        # Two transitions: planning→planned, then planned→applied.
        # Critically, NO transition to "confirmed" — the apply Job is never queued.
        assert mock_transition.call_count == 2
        assert mock_transition.call_args_list[0].args[2] == "planned"
        assert mock_transition.call_args_list[1].args[2] == "applied"
        # Runs never take the manual lock, so finishing one leaves it held (#1705).
        assert ws.locked is True

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_plan_with_no_changes_overrides_auto_apply(
        self, mock_transition, mock_stage, mock_persist
    ):
        """auto_apply doesn't matter when has_changes=False — still skip to applied.

        Without this, an auto-apply workspace with a no-op plan would queue a
        confirm → applying transition and re-trigger the same 500 loop.
        """
        db = AsyncMock()
        run = _mock_run(status="planning", auto_apply=True, plan_only=False, has_changes=False)
        mock_stage.return_value = None
        planned_run = _mock_run(
            status="planned", auto_apply=True, plan_only=False, has_changes=False
        )
        applied_run = _mock_run(
            status="applied", auto_apply=True, plan_only=False, has_changes=False
        )
        mock_transition.side_effect = [planned_run, applied_run]
        db.get.return_value = MagicMock(locked=False, plan_expiry_seconds=None)

        await _handle_succeeded(db, run, _outcome_for(run))

        # Must be planned → applied, not planned → confirmed.
        assert mock_transition.call_args_list[1].args[2] == "applied"
        # No third transition — auto_apply path is bypassed.
        assert mock_transition.call_count == 2

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_task_service.create_task_stage", new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_plan_only_run_leaves_a_manual_lock_held(
        self, mock_transition, mock_stage, mock_persist
    ):
        """A plan-only run is exempt from the manual lock, so it may run while an
        operator holds one -- and must not release it on reaching `planned`.
        A scheduled drift check used to clear a maintenance lock this way (#1705).
        """
        db = AsyncMock()
        run = _mock_run(status="planning", plan_only=True)
        mock_stage.return_value = None
        planned_run = _mock_run(status="planned", plan_only=True, auto_apply=False)
        mock_transition.return_value = planned_run
        ws = MagicMock()
        ws.locked = True
        ws.plan_expiry_seconds = None
        ws.lock_id = "lock-123"
        db.get.return_value = ws

        await _handle_succeeded(db, run, _outcome_for(run))

        assert ws.locked is True
        assert ws.lock_id == "lock-123"

    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_apply_succeeded_transitions_to_applied(self, mock_transition, mock_persist):
        db = AsyncMock()
        run = _mock_run(status="applying")
        mock_transition.return_value = run
        ws = MagicMock()
        ws.locked = True
        ws.plan_expiry_seconds = None
        db.get.return_value = ws

        await _handle_succeeded(db, run, _outcome_for(run))

        mock_transition.assert_called_once_with(db, run, "applied")
        assert ws.locked is True  # not the run's lock to release (#1705)
        mock_persist.assert_called_once_with(db, run, "apply")

    async def _drive_a_failed_post_plan_stage(self, *, tfe: bool):
        """Drive the reconciler's success path into a failed post-plan stage.

        The vocabulary is selected explicitly rather than inherited from the
        default, because the vocabulary is what decides the outcome here:
        `tfe_post_plan_decisions` flipped to true in 2.0 (#2425), and a test
        pinned to one value passes again the next time a default moves while
        saying nothing about the operator who set it back.
        """
        db = AsyncMock()
        run = _mock_run(status="planning")
        stage = MagicMock(id=uuid.uuid4())
        with (
            patch("terrapod.config.settings.runs.tfe_post_plan_decisions", tfe),
            patch(_PERSIST_PATCH, new_callable=AsyncMock),
            patch(
                "terrapod.services.run_task_service.create_task_stage",
                AsyncMock(return_value=stage),
            ),
            patch(
                "terrapod.services.run_task_service.resolve_stage",
                AsyncMock(return_value="failed"),
            ),
            patch(
                "terrapod.services.run_service.transition_run",
                AsyncMock(return_value=run),
            ) as transition,
        ):
            await _handle_succeeded(db, run, _outcome_for(run))
        return db, run, transition

    async def test_post_plan_task_stage_failed_errors_run_in_the_1_x_vocabulary(self):
        """1.x has no decision to wait for, so a failed mandatory stage is fatal."""
        db, run, transition = await self._drive_a_failed_post_plan_stage(tfe=False)
        transition.assert_called_once_with(
            db, run, "errored", error_message="Post-plan task stage failed"
        )

    async def test_post_plan_task_stage_failed_holds_the_run_in_the_tfe_vocabulary(self):
        """2.0 holds such a run for an override or a discard instead, which is
        what the CLI expects -- so the reconciler must NOT error it. Asserted on
        the reconciler path specifically: `TestAFailedMandatoryRunTask` in
        test_post_plan_decisions.py pins the decision itself (both vocabularies
        and the plan-only case), and this pins that the reconciler reaches it.
        """
        _db, _run, transition = await self._drive_a_failed_post_plan_stage(tfe=True)
        transition.assert_not_called()


# ── _handle_failed ────────────────────────────────────────────────────


class TestHandleFailed:
    @patch(_PERSIST_PATCH, new_callable=AsyncMock)
    @patch("terrapod.services.run_service.transition_run", new_callable=AsyncMock)
    async def test_transitions_to_errored(self, mock_transition, mock_persist):
        db = AsyncMock()
        run = _mock_run(status="planning")
        mock_transition.return_value = run
        ws = MagicMock()
        ws.locked = True
        ws.plan_expiry_seconds = None
        db.get.return_value = ws

        await _handle_failed(db, run, "Job failed")

        mock_transition.assert_called_once_with(db, run, "errored", error_message="Job failed")
        assert ws.locked is True  # not the run's lock to release (#1705)
        mock_persist.assert_called_once_with(db, run, "plan")


# ── _build_failure_message (#430) ─────────────────────────────────────


class TestBuildFailureMessage:
    """The reconciler renders a typed error message from runner_exit_status.

    The signal flows: listener observes K8s container-terminated reason →
    report_job_status sets runner_exit_status to a stable bucket
    ("oom" / "killed" / "error" / "clean") → reconciler reads it here and
    renders the operator-facing message. This test pins the four buckets
    so a refactor of either side keeps the contract intact.

    For OOM the message MUST name the actionable knob (resource_memory)
    because #430's whole motivation is "OOMs were invisible / surfaced
    as generic 'Job failed'".
    """

    def test_oom_with_peak_names_resource_memory_and_peak(self):
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run()
        run.runner_exit_status = "oom"
        run.peak_memory_bytes = 2 * (1 << 30)  # 2 GiB
        run.resource_memory = "1Gi"

        msg = _build_failure_message(run, "failed")
        assert "OOM" in msg
        assert "2.00 Gi" in msg  # peak rendered binary
        assert "1Gi" in msg  # workspace's request, verbatim
        assert "Increase resource_memory" in msg

    def test_oom_without_peak_still_actionable(self):
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run()
        run.runner_exit_status = "oom"
        run.peak_memory_bytes = None
        run.resource_memory = "4Gi"

        msg = _build_failure_message(run, "failed")
        assert "OOM" in msg
        assert "4Gi" in msg
        assert "Increase resource_memory" in msg

    def test_killed_points_at_likely_oom(self):
        """exit 137 with no explicit K8s reason — pod was probably GCed
        before we could read terminated.reason. Still surface OOM as the
        most likely cause + the alternative (node eviction)."""
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run()
        run.runner_exit_status = "killed"
        run.runner_exit_code = 137
        run.resource_memory = "2Gi"

        msg = _build_failure_message(run, "failed")
        assert "137" in msg
        assert "OOM" in msg
        assert "eviction" in msg.lower()

    def test_error_includes_exit_code(self):
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run()
        run.runner_exit_status = "error"
        run.runner_exit_code = 2

        msg = _build_failure_message(run, "failed")
        assert "2" in msg
        assert "OOM" not in msg

    def test_unset_status_falls_back_to_generic(self):
        """Backwards-compat: runs that pre-date #430 have empty
        runner_exit_status and must still get the historical message
        shape (no NameError, no 'OOM' false alarm)."""
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run()
        run.runner_exit_status = ""

        msg = _build_failure_message(run, "failed")
        assert msg == "Job failed"

    def test_a_runner_reason_leads_and_the_exit_code_follows(self):
        """#1631: the runner said why it failed; keep that, then the exit code."""
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run(error_message="Error: Unsupported argument (on main.tf line 3)")
        run.runner_exit_status = "error"
        run.runner_exit_code = 1

        msg = _build_failure_message(run, "failed")
        assert msg == "Error: Unsupported argument (on main.tf line 3)\n\nRunner exited with code 1"

    def test_a_runner_reason_without_an_exit_status(self):
        """The listener's report may not have landed; the reason still shows."""
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run(error_message="pre_plan hook failed (hook=lint, rc=2)")
        run.runner_exit_status = ""

        assert _build_failure_message(run, "failed") == "pre_plan hook failed (hook=lint, rc=2)"

    def test_an_oom_keeps_its_own_message(self):
        """A killed runner cannot report; the typed OOM message still wins."""
        from terrapod.services.run_reconciler import _build_failure_message

        run = _mock_run(error_message="an earlier reason")
        run.runner_exit_status = "oom"
        run.peak_memory_bytes = None
        run.resource_memory = "1Gi"

        msg = _build_failure_message(run, "failed")
        assert "OOM" in msg
        assert "an earlier reason" not in msg


# ── _check_stale ──────────────────────────────────────────────────────


class TestCheckStale:
    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_stale_plan_gets_errored(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS, launch_timeout_seconds=300
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC)
            - timedelta(seconds=DEFAULT_STALE_TIMEOUT_SECONDS)
            - timedelta(minutes=5),
        )

        await _check_stale(db, run)

        mock_handle.assert_called_once()
        assert "stale" in mock_handle.call_args.args[2].lower()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_stale_apply_gets_errored(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS, launch_timeout_seconds=300
        )
        db = AsyncMock()
        run = _mock_run(
            status="applying",
            apply_started_at=datetime.now(UTC)
            - timedelta(seconds=DEFAULT_STALE_TIMEOUT_SECONDS)
            - timedelta(minutes=5),
        )

        await _check_stale(db, run)

        mock_handle.assert_called_once()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_not_stale_yet(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS, launch_timeout_seconds=300
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(minutes=30),
        )

        await _check_stale(db, run)

        mock_handle.assert_not_called()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_no_phase_start_skips_check(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS, launch_timeout_seconds=300
        )
        db = AsyncMock()
        run = _mock_run(status="planning", plan_started_at=None)

        await _check_stale(db, run)

        mock_handle.assert_not_called()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_custom_timeout_from_config(self, mock_handle, mock_config):
        """Stale timeout is read from RunnerConfig, not hardcoded."""
        custom_timeout = 300  # 5 minutes
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=custom_timeout, launch_timeout_seconds=300
        )
        db = AsyncMock()
        # 10 minutes ago — stale with 5m timeout, NOT stale with default 1h
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(minutes=10),
        )

        await _check_stale(db, run)

        mock_handle.assert_called_once()
        assert "stale" in mock_handle.call_args.args[2].lower()


# ── drift-detection max-duration cap ─────────────────────────────────


class TestDriftMaxDuration:
    """Independent cap for drift runs.

    Distinct from the generic stale_timeout (which only fires when a
    listener stops reporting): this cap fires on a drift run that's
    legitimately running too long for a background plan-only check.
    The motivating incident: a github-provider state refresh ran past
    50 min on a workspace managing a GitHub organisation, and silently
    blocked drift on it; the listener was still reporting and the pod was
    healthy, so neither stale_timeout nor launch_timeout caught it.
    """

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_drift_planning_over_cap_gets_errored(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS,
            launch_timeout_seconds=300,
            drift_max_duration_seconds=1800,
        )
        db = AsyncMock()
        # 35 min in — over the 30-min default drift cap
        run = _mock_run(
            status="planning",
            is_drift_detection=True,
            plan_started_at=datetime.now(UTC) - timedelta(minutes=35),
        )

        await _check_stale(db, run)

        mock_handle.assert_called_once()
        assert "drift" in mock_handle.call_args.args[2].lower()
        assert "max duration" in mock_handle.call_args.args[2].lower()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_drift_under_cap_is_not_errored(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS,
            launch_timeout_seconds=300,
            drift_max_duration_seconds=1800,
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            is_drift_detection=True,
            plan_started_at=datetime.now(UTC) - timedelta(minutes=10),
        )

        await _check_stale(db, run)

        mock_handle.assert_not_called()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_drift_cap_disabled_falls_through_to_stale(self, mock_handle, mock_config):
        """drift_max_duration_seconds=0 disables the cap.

        The run can still be errored by the generic stale_timeout, but
        not by the drift-specific cap. With a 1h stale timeout and a
        35-min-old run, neither fires.
        """
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS,
            launch_timeout_seconds=300,
            drift_max_duration_seconds=0,
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            is_drift_detection=True,
            plan_started_at=datetime.now(UTC) - timedelta(minutes=35),
        )

        await _check_stale(db, run)

        mock_handle.assert_not_called()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_non_drift_run_ignores_cap(self, mock_handle, mock_config):
        """Regular (non-drift) runs MUST NOT be subject to the drift cap.

        A real interactive plan/apply can legitimately exceed 30 min;
        only the drift cohort is constrained by it.
        """
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS,
            launch_timeout_seconds=300,
            drift_max_duration_seconds=1800,
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            is_drift_detection=False,
            plan_started_at=datetime.now(UTC) - timedelta(minutes=35),
        )

        await _check_stale(db, run)

        # Below the 1h stale timeout, drift cap doesn't apply → no error
        mock_handle.assert_not_called()


# ── launch_timeout (no job_name) cohort ──────────────────────────────


class TestCheckStaleLaunchTimeout:
    """Runs that were claimed but never had a Job launched.

    The listener can claim a run (transitioning it to planning/applying with
    listener_id set) but then fail to actually create the K8s Job — auth
    failure on /runner-token, K8s outage at create_job time, listener crash
    mid-launch. Without picking these up they sit indefinitely. The shorter
    launch_timeout (default 5 min) catches them quickly.
    """

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_pre_launch_run_errors_after_launch_timeout(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(stale_timeout_seconds=3600, launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            job_name=None,  # never launched
            plan_started_at=datetime.now(UTC) - timedelta(minutes=10),  # > 5 min
        )

        await _check_stale(db, run)

        mock_handle.assert_called_once()
        assert "pre-launch" in mock_handle.call_args.args[2].lower()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_pre_launch_timeout_increments_metric(self, mock_handle, mock_config):
        """Backstop counter for silent listener failures must fire on pre-launch timeout."""
        from terrapod.api.metrics import LISTENER_PRELAUNCH_TIMEOUTS

        mock_config.return_value = MagicMock(stale_timeout_seconds=3600, launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            job_name=None,
            plan_started_at=datetime.now(UTC) - timedelta(minutes=10),
        )

        before = LISTENER_PRELAUNCH_TIMEOUTS._value.get()
        await _check_stale(db, run)
        after = LISTENER_PRELAUNCH_TIMEOUTS._value.get()

        assert after == before + 1

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_pre_launch_run_within_window_not_errored(self, mock_handle, mock_config):
        """Same condition as above but only 2 min in — under the 5m launch_timeout."""
        mock_config.return_value = MagicMock(stale_timeout_seconds=3600, launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            job_name=None,
            plan_started_at=datetime.now(UTC) - timedelta(minutes=2),
        )

        await _check_stale(db, run)

        mock_handle.assert_not_called()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_running_job_uses_stale_timeout_not_launch_timeout(
        self, mock_handle, mock_config
    ):
        """A run with job_name set must use stale_timeout (1h), not launch_timeout (5m).

        Otherwise legitimate long plans would get killed at 5 min just because
        the Job hasn't reported intermediate status.
        """
        mock_config.return_value = MagicMock(stale_timeout_seconds=3600, launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            job_name="tprun-abc123-plan",  # Job exists
            plan_started_at=datetime.now(UTC) - timedelta(minutes=20),  # >5m, <1h
        )

        await _check_stale(db, run)

        mock_handle.assert_not_called()


class TestReconcileOneWithoutJobName:
    """Pre-launch runs (no job_name) skip the SSE round-trip and go straight to stale check."""

    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    @patch("terrapod.services.run_reconciler._check_stale", new_callable=AsyncMock)
    async def test_no_job_name_skips_publish(self, mock_check_stale, mock_publish, mock_status):
        """No SSE check_job_status published — there's no Job for listeners to query."""
        db = AsyncMock()
        run = _mock_run(job_name=None)

        await _reconcile_one(db, run, "terraform")

        mock_publish.assert_not_called()
        mock_status.assert_not_called()
        mock_check_stale.assert_called_once()


# ── unschedulable handling (#748) ─────────────────────────────────────


class TestUnschedulable:
    @patch("terrapod.services.run_reconciler._check_unschedulable", new_callable=AsyncMock)
    @patch("terrapod.redis.client.get_job_status_from_redis", new_callable=AsyncMock)
    @patch("terrapod.redis.client.publish_listener_event", new_callable=AsyncMock)
    async def test_reconcile_routes_unschedulable_to_grace_check(
        self, mock_publish, mock_get_status, mock_unsched
    ):
        db = AsyncMock()
        run = _mock_run()
        mock_get_status.return_value = "unschedulable"

        await _reconcile_one(db, run, "terraform")

        mock_unsched.assert_called_once_with(db, run)

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_unschedulable_past_grace_errors_with_clear_reason(
        self, mock_handle, mock_config
    ):
        mock_config.return_value = MagicMock(launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(minutes=10),
        )
        run.resource_cpu = "1"
        run.parallelism = 10
        run.configure_parallelism = 10
        run.resource_memory = "2Gi"

        await _check_unschedulable(db, run)

        mock_handle.assert_called_once()
        msg = mock_handle.call_args.args[2]
        assert "could not be scheduled" in msg
        assert "2Gi" in msg  # names the actionable resource request

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_unschedulable_within_grace_is_noop(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(seconds=30),
        )

        await _check_unschedulable(db, run)

        mock_handle.assert_not_called()  # scheduler may still place it

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_unschedulable_no_phase_start_skips(self, mock_handle, mock_config):
        mock_config.return_value = MagicMock(launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(status="planning", plan_started_at=None)

        await _check_unschedulable(db, run)

        mock_handle.assert_not_called()


class TestPoolQueueDepth:
    """#750 — per-pool queued-runs gauge refreshed each reconciler cycle."""

    async def test_sets_gauge_per_pool_with_explicit_zero(self):
        from terrapod.api.metrics import POOL_QUEUED_RUNS

        p1 = uuid.uuid4()  # 3 queued
        p2 = uuid.uuid4()  # idle → explicit 0, not absent

        # Rows are (pool_id, pool_extra_ids) — one row per queued run.
        queued_result = MagicMock()
        queued_result.all.return_value = [(p1, []), (p1, []), (p1, [])]
        pools_result = MagicMock()
        pools_result.all.return_value = [(p1,), (p2,)]

        db = AsyncMock()
        db.execute.side_effect = [queued_result, pools_result]

        await _refresh_pool_queue_depth(db)

        assert POOL_QUEUED_RUNS.labels(pool_id=str(p1))._value.get() == 3
        assert POOL_QUEUED_RUNS.labels(pool_id=str(p2))._value.get() == 0

    async def test_queued_on_deleted_pool_still_surfaced(self):
        from terrapod.api.metrics import POOL_QUEUED_RUNS

        p3 = uuid.uuid4()  # has queued runs but the pool row is gone
        queued_result = MagicMock()
        queued_result.all.return_value = [(p3, []), (p3, [])]
        pools_result = MagicMock()
        pools_result.all.return_value = []

        db = AsyncMock()
        db.execute.side_effect = [queued_result, pools_result]

        await _refresh_pool_queue_depth(db)

        assert POOL_QUEUED_RUNS.labels(pool_id=str(p3))._value.get() == 2

    async def test_multi_pool_run_counts_toward_every_candidate(self):
        """A run claimable by two pools is backlog for both (#1085).

        The gauge answers "what could this pool be asked to run", so the same
        run appears under each pool that could claim it.
        """
        from terrapod.api.metrics import POOL_QUEUED_RUNS

        primary = uuid.uuid4()
        fallback = uuid.uuid4()
        queued_result = MagicMock()
        queued_result.all.return_value = [(primary, [str(fallback)])]
        pools_result = MagicMock()
        pools_result.all.return_value = [(primary,), (fallback,)]

        db = AsyncMock()
        db.execute.side_effect = [queued_result, pools_result]

        await _refresh_pool_queue_depth(db)

        assert POOL_QUEUED_RUNS.labels(pool_id=str(primary))._value.get() == 1
        assert POOL_QUEUED_RUNS.labels(pool_id=str(fallback))._value.get() == 1

    async def test_db_error_fails_open(self):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")
        # Must not raise into the reconcile cycle.
        await _refresh_pool_queue_depth(db)


# ── Job reaping on abandonment (#1198) ────────────────────────────────


class TestAbandonedJobsAreReaped:
    """A Job whose run the reconciler gives up on must not keep its capacity.

    `list_occupying_runner_jobs` counts Jobs with a **Pending** or
    Running pod, and the listener admits work against that count. A Job left
    behind by an unschedulable or abandoned run therefore holds a slot for the
    life of the listener — nothing else reaps it, because
    `ttlSecondsAfterFinished` only applies to a Job that finished and one whose
    pod never scheduled never does. At the shipped `maxConcurrent: 3`, three of
    them and the pool stops claiming altogether, silently.
    """

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_service.publish_cancel_job", new_callable=AsyncMock)
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_unschedulable_reaps_the_job(self, mock_handle, mock_cancel, mock_config):
        mock_config.return_value = MagicMock(launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(seconds=400),
        )

        await _check_unschedulable(db, run)

        mock_handle.assert_awaited_once()
        mock_cancel.assert_awaited_once_with(run)

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_service.publish_cancel_job", new_callable=AsyncMock)
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_within_grace_reaps_nothing(self, mock_handle, mock_cancel, mock_config):
        """The scheduler may still place the pod — reaping here would destroy a
        run that was about to start."""
        mock_config.return_value = MagicMock(launch_timeout_seconds=300)
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(seconds=30),
        )

        await _check_unschedulable(db, run)

        mock_handle.assert_not_awaited()
        mock_cancel.assert_not_awaited()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_service.publish_cancel_job", new_callable=AsyncMock)
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_stale_with_a_job_reaps_it(self, mock_handle, mock_cancel, mock_config):
        """Also stops terraform running unattended against real infrastructure
        after we have stopped watching it."""
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS, launch_timeout_seconds=300
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            job_name="tprun-abc123-plan",
            plan_started_at=datetime.now(UTC)
            - timedelta(seconds=DEFAULT_STALE_TIMEOUT_SECONDS)
            - timedelta(minutes=5),
        )

        await _check_stale(db, run)

        mock_cancel.assert_awaited_once_with(run)

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_service.publish_cancel_job", new_callable=AsyncMock)
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_no_job_name_reaps_nothing(self, mock_handle, mock_cancel, mock_config):
        """Pre-launch timeout: the listener never reported a Job, so there is
        nothing to delete and nothing occupying a slot."""
        mock_config.return_value = MagicMock(
            stale_timeout_seconds=DEFAULT_STALE_TIMEOUT_SECONDS, launch_timeout_seconds=300
        )
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            job_name=None,
            plan_started_at=datetime.now(UTC) - timedelta(seconds=400),
        )

        await _check_stale(db, run)

        mock_handle.assert_awaited_once()
        mock_cancel.assert_not_awaited()

    @patch("terrapod.services.run_reconciler.load_runner_config")
    @patch("terrapod.services.run_service.publish_cancel_job", new_callable=AsyncMock)
    @patch("terrapod.services.run_reconciler._handle_failed", new_callable=AsyncMock)
    async def test_a_failing_reap_never_masks_the_failure(
        self, mock_handle, mock_cancel, mock_config
    ):
        """Cleanup is secondary. If it throws, the run must still be errored and
        the operator must still get the message that explains why."""
        mock_config.return_value = MagicMock(launch_timeout_seconds=300)
        mock_cancel.side_effect = RuntimeError("redis is down")
        db = AsyncMock()
        run = _mock_run(
            status="planning",
            plan_started_at=datetime.now(UTC) - timedelta(seconds=400),
        )

        await _check_unschedulable(db, run)

        mock_handle.assert_awaited_once()
        assert "insufficient cluster resources" in mock_handle.call_args.args[2]


class TestAnApplyCapableRunHeldForAVerdictIsBounded:
    """`_check_stale` is plan-only, so an apply-capable run held at the AI gate
    had NO timeout: the only exits were an admin override or a newer run
    superseding it.

    That is fine while the verdict is merely slow and not fine when the trigger
    is lost — `_run_trigger_consumer` pops with BRPOP and no ack, so a pod
    evicted between pop and handler drops the item, and a follower that pops
    one discards it. The run then holds its workspace's apply serialization
    indefinitely, with a finished Job and nothing to look at.
    """

    @staticmethod
    def _run(*, held_for_seconds: int):
        from datetime import UTC, datetime, timedelta

        return SimpleNamespace(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            status="planning",
            plan_only=False,
            plan_started_at=datetime.now(UTC) - timedelta(seconds=held_for_seconds + 60),
            plan_finished_at=datetime.now(UTC) - timedelta(seconds=held_for_seconds),
        )

    async def _drive(self, run, *, evaluation=None):
        """Run the backstop with the gate mandatory and applying to this run."""
        from terrapod.services import ai_policy_service, run_reconciler

        db = AsyncMock()
        db.get = AsyncMock(return_value=SimpleNamespace(id=run.workspace_id))
        enqueued: list[tuple] = []

        async def _enqueue(name, payload, **kw):
            enqueued.append((name, payload))

        with (
            patch.object(ai_policy_service, "gate_applies_to", return_value=True),
            patch.object(ai_policy_service, "effective_enforcement", return_value="mandatory"),
            patch.object(
                ai_policy_service, "get_evaluation", new=AsyncMock(return_value=evaluation)
            ),
            patch.object(ai_policy_service, "record_evaluation", new=AsyncMock()) as rec,
            patch("terrapod.services.scheduler.enqueue_trigger", new=_enqueue),
        ):
            await run_reconciler._backstop_ai_policy_hold(db, run)
        return enqueued, rec

    async def test_a_recent_hold_is_left_alone(self):
        """A slow model call is normal. Re-enqueueing early would double the
        token spend for no reason."""
        enqueued, rec = await self._drive(self._run(held_for_seconds=60))
        assert enqueued == []
        rec.assert_not_awaited()

    async def test_a_long_hold_re_enqueues_the_summariser(self):
        """The self-heal: a dropped trigger is the common cause, and this
        recovers it with no operator action."""
        enqueued, rec = await self._drive(self._run(held_for_seconds=900))
        assert [n for n, _ in enqueued] == ["ai_plan_summary"]
        rec.assert_not_awaited(), "it must not give up while a retry may still land"

    async def test_giving_up_records_a_reason_rather_than_releasing(self):
        """A mandatory gate fails CLOSED. What changes is that the hold stops
        being silent — `blocked-by` names the gate and an operator can override
        it knowing why."""
        enqueued, rec = await self._drive(self._run(held_for_seconds=7200))
        rec.assert_awaited_once()
        kwargs = rec.await_args.kwargs
        assert kwargs["outcome"] == "errored", "inventing a pass would be worse than holding"
        assert "never ruled" in kwargs["error"] or "No AI policy verdict" in kwargs["error"]

    async def test_a_run_that_already_has_a_verdict_is_untouched(self):
        """A hold with a verdict is a DECISION, not a silence."""
        enqueued, rec = await self._drive(
            self._run(held_for_seconds=7200), evaluation=SimpleNamespace(outcome="failed")
        )
        assert enqueued == []
        rec.assert_not_awaited()

    async def test_an_advisory_gate_is_never_backstopped(self):
        """Advisory never held the run, so there is nothing to bound."""
        from terrapod.services import ai_policy_service, run_reconciler

        run = self._run(held_for_seconds=7200)
        db = AsyncMock()
        db.get = AsyncMock(return_value=SimpleNamespace(id=run.workspace_id))
        with (
            patch.object(ai_policy_service, "gate_applies_to", return_value=True),
            patch.object(ai_policy_service, "effective_enforcement", return_value="advisory"),
            patch.object(ai_policy_service, "record_evaluation", new=AsyncMock()) as rec,
        ):
            await run_reconciler._backstop_ai_policy_hold(db, run)
        rec.assert_not_awaited()

    async def test_the_backstop_is_actually_reached_from_reconcile_held(self):
        """Proves the WIRING, not just the helper.

        Every test above calls `_backstop_ai_policy_hold` directly, so all of
        them pass if the call site is deleted — which is the failure shape this
        repo has been bitten by before. Drive `_reconcile_held` instead.
        """
        from terrapod.services import run_reconciler, run_service

        run = self._run(held_for_seconds=7200)
        db = AsyncMock()

        with (
            patch.object(run_service, "_is_supersedeable_kind", return_value=False),
            patch.object(run_service, "complete_plan", new=AsyncMock()),
            patch.object(run_reconciler, "_backstop_ai_policy_hold", new=AsyncMock()) as backstop,
            patch.object(run_reconciler, "_check_stale", new=AsyncMock()) as stale,
        ):
            await run_reconciler._reconcile_held(db, run)

        backstop.assert_awaited_once()
        stale.assert_not_awaited(), "the plan-only path must not claim an apply-capable run"

    async def test_a_plan_only_run_still_takes_the_stale_path(self):
        """The backstop must not displace the existing plan-only timeout."""
        from terrapod.services import run_reconciler, run_service

        run = self._run(held_for_seconds=7200)
        run.plan_only = True
        db = AsyncMock()

        with (
            patch.object(run_service, "_is_supersedeable_kind", return_value=False),
            patch.object(run_service, "complete_plan", new=AsyncMock()),
            patch.object(run_reconciler, "_backstop_ai_policy_hold", new=AsyncMock()) as backstop,
            patch.object(run_reconciler, "_check_stale", new=AsyncMock()) as stale,
        ):
            await run_reconciler._reconcile_held(db, run)

        stale.assert_awaited_once()
        backstop.assert_not_awaited()
