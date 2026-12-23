"""Tests for drift detection workspace attributes and health dashboard endpoint."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.auth.capabilities import caps_for_level
from terrapod.db.session import get_db
from tests.api.test_workspaces import _by_entity

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}


def _no_inert_vars():
    """The engine-mismatch resolver's result (#1565): no workspace here holds a
    variable its engine never reads.

    The detail route resolves this once per request, so a test that scripts
    `db.execute` in order has to account for it.
    """
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    return result


def _user(email="test@example.com", roles=None):
    return AuthenticatedUser(
        email=email,
        display_name="Test",
        roles=roles or ["everyone"],
        provider_name="local",
        auth_method="session",
    )


def _mock_workspace(ws_id=None, name="test-ws", **overrides):
    ws = MagicMock()
    # The engine this belongs to (#1521) — set explicitly because a MagicMock
    # attribute is not JSON-serialisable and the serializer now reports it.
    ws.engine = "terraform"
    ws.pulumi_bind_plan = False
    ws.id = ws_id or uuid.uuid4()
    ws.name = name
    ws.auto_apply = False
    ws.execution_mode = "agent"
    ws.engine_version = "1.11"
    ws.ansible_version = "2.21.5"
    ws.ansible_execution_environment = ""
    ws.terragrunt_enabled = False
    ws.terragrunt_version = "1.0"
    ws.working_directory = ""
    ws.locked = False
    ws.lock_id = None
    ws.resource_cpu = "1"
    ws.parallelism = 10
    ws.configure_parallelism = None
    ws.storage_location = None
    ws.resource_memory = "2Gi"
    ws.ee_resource_cpu = ""
    ws.ee_resource_memory = ""
    ws.vcs_repo_url = ""
    ws.vcs_branch = ""
    ws.vcs_connection_id = None
    ws.vcs_connection = None
    ws.labels = {}
    ws.owner_email = "test@example.com"
    ws.scheduled_configure_enabled = False
    ws.scheduled_configure_cron = ""
    ws.scheduled_configure_timezone = "UTC"
    ws.scheduled_configure_last_at = None
    ws.drift_detection_enabled = overrides.get("drift_detection_enabled", False)
    ws.drift_detection_interval_seconds = overrides.get("drift_detection_interval_seconds", 86400)
    ws.security_scan_enforcement = overrides.get("security_scan_enforcement", "advisory")
    ws.security_scan_engine = overrides.get("security_scan_engine", "checkov")
    ws.security_scan_severity_threshold = overrides.get("security_scan_severity_threshold", "high")
    ws.security_scan_skip_rules = overrides.get("security_scan_skip_rules", [])
    ws.plan_expiry_seconds = overrides.get("plan_expiry_seconds")
    ws.drift_last_checked_at = overrides.get("drift_last_checked_at", None)
    ws.drift_status = overrides.get("drift_status", "")
    ws.state_diverged = overrides.get("state_diverged", False)
    ws.vcs_workflow = overrides.get("vcs_workflow", "merge_then_apply")
    ws.allow_fork_pr_plans = overrides.get("allow_fork_pr_plans", False)
    ws.auto_merge = overrides.get("auto_merge", False)
    ws.auto_merge_strategy = overrides.get("auto_merge_strategy", "merge")
    ws.lifecycle_state = overrides.get("lifecycle_state", "active")
    ws.lifecycle_reason = overrides.get("lifecycle_reason", "")
    ws.autodiscovery_pr_number = overrides.get("autodiscovery_pr_number", None)
    ws.debug_mode = overrides.get("debug_mode", False)
    ws.ai_policy_mode = overrides.get("ai_policy_mode", "default")
    ws.ai_summary_mode = overrides.get("ai_summary_mode", "default")
    ws.ai_summary_context = overrides.get("ai_summary_context", "")
    ws.slack_channel = overrides.get("slack_channel", "")
    ws.slack_triggers = overrides.get("slack_triggers")
    ws.slack_enabled = overrides.get("slack_enabled", True)
    ws.execution_backend = overrides.get("execution_backend", "tofu")
    ws.agent_pool = None
    _pool = overrides.get("agent_pool_id", None)
    ws.agent_pool_links = (
        [SimpleNamespace(agent_pool_id=_pool, ordinal=0, agent_pool=None)] if _pool else []
    )
    ws.var_files = []
    ws.trigger_prefixes = []
    ws.drift_ignore_rules = []
    ws.vcs_last_polled_at = None
    ws.vcs_last_attempted_at = None
    ws.vcs_last_error = None
    ws.vcs_last_error_at = None
    ws.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    ws.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    return ws


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user
    if mock_db is None:
        mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


# ── Workspace Drift Attributes ────────────────────────────────────────


class TestWorkspaceDriftAttributes:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_workspace_includes_drift_attributes(self, mock_resolve, *mocks):
        """GET workspace includes drift fields in response."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(drift_detection_enabled=True, drift_status="no_drift")

        app, mock_db = _make_app(_user())
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)
        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        assert attrs["drift-detection-enabled"] is True
        assert attrs["drift-detection-interval-seconds"] == 86400
        assert attrs["drift-status"] == "no_drift"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_drift_settings(self, mock_resolve, *mocks):
        """PATCH workspace drift-detection-enabled updates model."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={
                    "data": {
                        "attributes": {
                            "drift-detection-enabled": True,
                            "drift-detection-interval-seconds": 7200,
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert ws.drift_detection_enabled is True
        assert ws.drift_detection_interval_seconds == 7200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_drift_interval_minimum_enforced(self, mock_resolve, *mocks):
        """Interval below minimum is clamped to configured floor."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={
                    "data": {
                        "attributes": {
                            "drift-detection-interval-seconds": 60,
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200
        # Should be clamped to min (default 3600)
        assert ws.drift_detection_interval_seconds >= 3600


# ── Run Drift Attributes ─────────────────────────────────────────────


class TestRunDriftAttributes:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_run_includes_drift_fields(self, mock_resolve, *mocks):
        """GET run includes is-drift-detection and has-changes."""
        mock_resolve.return_value = caps_for_level("read")
        run_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        run = MagicMock()
        run.id = run_id
        run.workspace_id = ws_id
        run.configuration_version_id = None
        run.status = "planned"
        run.message = "Drift detection check"
        run.is_destroy = False
        run.auto_apply = False
        # #1274: conditional auto-apply fields the run serializer emits.
        run.auto_apply_mode = "never"
        run.auto_apply_declined_reason = None
        run.plan_only = True
        # `terraform plan -out=FILE` (#1903) — same reason as `engine` below:
        # the serializer reports it and a MagicMock is not JSON-serialisable.
        run.save_plan = False
        run.source = "drift-detection"
        # The engine this run belongs to (#1521) — explicit because a MagicMock
        # attribute is not JSON-serialisable and the serializer now reports it.
        run.engine = "terraform"
        run.engine_version = "1.11"
        run.terragrunt_enabled = False
        run.terragrunt_version = ""
        run.error_message = ""
        run.is_drift_detection = True
        run.has_changes = True
        run.vcs_commit_sha = ""
        run.vcs_branch = ""
        run.vcs_pull_request_number = None
        run.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        run.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
        run.plan_started_at = datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC)
        run.plan_state_serial = None
        run.discard_reason = None
        run.plan_finished_at = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
        run.apply_started_at = None
        run.apply_finished_at = None
        run.compare_started_at = None
        run.compare_finished_at = None
        run.deploy_started_at = None
        run.deploy_finished_at = None
        # The shape the run was created under (#2939). A MagicMock
        # attribute is truthy and iterates EMPTY, so an unset one makes
        # every phase read as "not in its recorded sequence".
        run.phase_sequence = ["plan", "apply"]
        # #1988 serialises these, so an unset MagicMock reaches json.dumps
        # and every test in this file fails on a message naming neither.
        run.configure_started_at = None
        run.configure_finished_at = None
        run.execution_backend = "tofu"
        run.listener_id = None
        run.target_addrs = None
        run.replace_addrs = None
        # The configure half of a run (#1974). Serialised, so an unset MagicMock
        # attribute is not merely wrong -- `_run_json` hands it to `json.dumps` and
        # the request 500s with "Object of type MagicMock is not JSON
        # serializable", naming the attribute and nothing about the cause.
        run.is_configure = False
        run.configure_after_apply = False
        run.playbook = ""
        run.ansible_limit = ""
        run.refresh_only = False
        run.refresh = True
        run.allow_empty_apply = False
        run.resource_cpu = "1"
        run.parallelism = 10
        run.configure_parallelism = 10
        # The host-key policy this run enforces (#2592), snapshotted from the
        # workspace at creation. Explicit because `_run_json` SERIALISES it, so an
        # unset MagicMock attribute reaches `json.dumps` and the route 500s with
        # "Object of type MagicMock is not JSON serializable" -- naming neither the
        # attribute nor this fixture. `strict` is the real default.
        run.ssh_host_key_policy = "strict"
        run.resource_memory = "2Gi"
        run.ee_image = ""
        run.ee_resource_cpu = ""
        run.ee_resource_memory = ""
        run.module_overrides = None
        run.created_by = "test@example.com"
        run.resource_additions = None
        run.resource_changes = None
        run.resource_destructions = None
        run.resource_replacements = None
        run.resource_imports = None
        run.has_cost_estimate = False
        run.cost_currency = None
        run.cost_monthly_min = None
        run.cost_monthly_max = None
        run.peak_memory_bytes = None
        run.peak_cpu_usec = None
        run.runner_exit_code = None
        run.runner_exit_reason = ""
        run.runner_exit_status = ""

        ws = _mock_workspace(ws_id=ws_id)

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = run
        mock_db.execute.return_value = mock_result
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run_id}", headers=_AUTH)
        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        assert attrs["is-drift-detection"] is True
        assert attrs["has-changes"] is True


# ── Dismiss drift action ─────────────────────────────────────────────────


class TestDismissDriftAction:
    """POST /workspaces/{id}/actions/dismiss-drift clears transient drift state."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.workspace_extensions.resolve_workspace_capabilities_for")
    async def test_dismiss_drift_clears_state_and_keeps_detection_enabled(
        self, mock_resolve, *mocks
    ):
        """drift_status and drift_last_checked_at reset; drift_detection_enabled unchanged."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(
            drift_detection_enabled=True,
            drift_status="drifted",
            drift_last_checked_at=datetime(2026, 4, 20, 12, 0, tzinfo=UTC),
        )

        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/actions/dismiss-drift",
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.drift_status == ""
        assert ws.drift_last_checked_at is None
        # Detection itself must NOT be touched — scheduled checks continue
        assert ws.drift_detection_enabled is True
        body = resp.json()["data"]["attributes"]
        assert body["drift-status"] == ""
        assert body["drift-last-checked-at"] is None
        assert body["drift-detection-enabled"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.workspace_extensions.resolve_workspace_capabilities_for")
    async def test_dismiss_drift_requires_plan_permission(self, mock_resolve, *mocks):
        """Read-only users cannot dismiss drift."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(drift_status="drifted")

        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/actions/dismiss-drift",
                headers=_AUTH,
            )

        assert resp.status_code == 403
        # State must not have changed
        assert ws.drift_status == "drifted"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.workspace_extensions.resolve_workspace_capabilities_for")
    async def test_dismiss_drift_is_idempotent(self, mock_resolve, *mocks):
        """Dismissing a workspace with no drift reported is a no-op (still 200)."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(
            drift_detection_enabled=True,
            drift_status="",
            drift_last_checked_at=None,
        )

        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/actions/dismiss-drift",
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.drift_status == ""
