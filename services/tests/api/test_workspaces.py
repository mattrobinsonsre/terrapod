"""Tests for workspace CRUD and lock/unlock endpoints with RBAC."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.auth.capabilities import caps_for_level
from terrapod.config import S3Config, StorageBackend, StorageLocationConfig, settings
from terrapod.db.session import get_db

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}


def _no_inert_vars():
    """The engine-mismatch resolver's result (#1565): no workspace on this page
    holds a variable its engine never reads.

    The detail and list routes resolve this once per request, so a test that
    scripts `db.execute` in order has to account for it. Empty is the answer for
    every fixture here — none of them sets up a mismatched variable.
    """
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    return result


def _user(email="test@example.com", roles=None, auth_method="session"):
    return AuthenticatedUser(
        email=email,
        display_name="Test",
        roles=roles or ["everyone"],
        provider_name="local",
        auth_method=auth_method,
    )


def _mock_workspace(
    name="my-ws",
    ws_id=None,
    owner_email="",
    labels=None,
    locked=False,
    lock_id=None,
    lock_reason=None,
    locked_by=None,
    auto_apply_mode="never",
    execution_mode="local",
    engine_version="1.11",
    ansible_version="2.21.5",
    ansible_execution_environment="",
    resource_cpu="1",
    parallelism=10,
    configure_parallelism=None,
    resource_memory="2Gi",
    storage_location=None,
):
    ws = MagicMock()
    # The engine this belongs to (#1521) — set explicitly because a MagicMock
    # attribute is not JSON-serialisable and the serializer now reports it.
    ws.engine = "terraform"
    ws.pulumi_bind_plan = False
    ws.id = ws_id or uuid.uuid4()
    ws.name = name
    # One setting (#2503). Set explicitly: an unset attribute on a MagicMock is
    # a truthy mock, so a fixture that omitted it would resolve by accident.
    ws.auto_apply_mode = auto_apply_mode
    ws.execution_mode = execution_mode
    ws.engine_version = engine_version
    ws.ansible_version = ansible_version
    ws.ansible_execution_environment = ansible_execution_environment
    ws.terragrunt_enabled = False
    ws.terragrunt_version = "1.0"
    ws.working_directory = ""
    # The Ansible roots and run defaults (#1929). Set explicitly because
    # `_workspace_json` serialises them, and an auto-MagicMock attribute reaches
    # `json.dumps` and dies with a message that names neither the attribute nor
    # this fixture. `config_directory` is `""`, the real default: the
    # configuration version's root. Whether there IS a configure operation is
    # `configure_enabled` (#1966), which defaults False.
    ws.plan_apply_enabled = True
    ws.configure_enabled = False
    ws.helm_enabled = False
    # Which of them gets the prominent button (#2479). Set explicitly, and the
    # reason is worth keeping: a MagicMock here is TRUTHY, so the serialiser's
    # `ws.default_run_kind or ""` puts the mock itself in the response dict and
    # the whole document fails to serialise -- while on the PATCH path the
    # stored value is what an unmentioned attribute falls back to, so the mock
    # reaches the validator and answers 422 "must be a string" on a request
    # that never mentioned the field. '' is the real default: no preference.
    ws.default_run_kind = ""
    # #1974's pair, serialised beside them.
    ws.auto_configure_enabled = False
    ws.configure_after_apply = False
    ws.configure_all_hosts = False
    # #2033's pair. Set EXPLICITLY rather than left to the MagicMock,
    # because an unset attribute here is a distinct auto-mock that reaches
    # `json.dumps` and fails with "Object of type MagicMock is not JSON
    # serializable" -- naming neither the attribute nor this fixture. Do not
    # delete these as noise.
    ws.dynamic_inventory_enabled = False
    ws.inventory_scripts_enabled = False
    ws.config_directory = ""
    ws.inventory_paths = []
    ws.default_playbook = ""
    ws.default_limit = ""
    # The ceiling (#2451). Set explicitly for the same reason as the roots
    # above: an unset attribute here is a distinct auto-mock that reaches
    # `json.dumps` and fails with "Object of type MagicMock is not JSON
    # serializable", naming neither this helper nor the test that broke.
    ws.hard_limit = ""
    # The playbook allow-list (#2527). Set explicitly for the same reason as
    # every attribute above it: an unset MagicMock attribute is TRUTHY, so
    # `list(ws.playbooks or [])` puts the mock itself in the response dict and
    # the whole document fails to serialise -- and on the PATCH path the stored
    # value is what the pair is reconciled against, so the mock reaches the
    # validator and answers 422 on a request that never mentioned the field.
    # `[]` is the real default, and it means NO restriction.
    ws.playbooks = []
    # #2592's, set explicitly for the same reason as #2033's pair above -- and
    # to its REAL default, `strict`, so a test that reads it off this fixture
    # reads what a workspace actually has. An unset MagicMock attribute is not
    # merely truthy here: it reaches `json.dumps` as a mock and fails the whole
    # document, which is how the rename from the boolean announced itself.
    ws.ssh_host_key_policy = "strict"
    ws.locked = locked
    ws.lock_id = lock_id
    ws.lock_reason = lock_reason
    ws.locked_by = locked_by
    ws.resource_cpu = resource_cpu
    ws.parallelism = 10
    ws.configure_parallelism = None
    ws.storage_location = storage_location
    ws.execution_backend = "tofu"
    ws.resource_memory = resource_memory
    ws.ee_resource_cpu = ""
    ws.ee_resource_memory = ""
    ws.agent_pool = None
    ws.catalog_item_id = None
    ws.labels = labels or {}
    ws.owner_email = owner_email
    ws.vcs_connection_id = None
    ws.vcs_connection = None
    ws.vcs_repo_url = ""
    ws.vcs_branch = ""
    ws.vcs_last_polled_at = None
    ws.vcs_last_attempted_at = None
    ws.vcs_last_error = None
    ws.vcs_last_error_at = None
    ws.var_files = []
    ws.trigger_prefixes = []
    ws.drift_ignore_rules = []
    ws.scheduled_configure_enabled = False
    ws.scheduled_configure_cron = ""
    ws.scheduled_configure_timezone = "UTC"
    ws.scheduled_configure_last_at = None
    ws.drift_detection_enabled = False
    ws.drift_detection_interval_seconds = 86400
    ws.security_scan_enforcement = "advisory"
    ws.security_scan_engine = "checkov"
    ws.security_scan_severity_threshold = "high"
    ws.security_scan_skip_rules = []
    ws.plan_expiry_seconds = None
    ws.drift_last_checked_at = None
    ws.drift_status = ""
    ws.state_diverged = False
    ws.vcs_workflow = "merge_then_apply"
    ws.allow_fork_pr_plans = False
    ws.auto_merge = False
    ws.auto_merge_strategy = "merge"
    ws.lifecycle_state = "active"
    ws.lifecycle_reason = ""
    ws.autodiscovery_pr_number = None
    ws.debug_mode = False
    ws.ai_policy_mode = "default"
    ws.ai_summary_mode = "default"
    ws.ai_summary_context = ""
    ws.slack_channel = ""
    # Set explicitly, like every other serialized attribute here: an unset
    # MagicMock attribute reaches `json.dumps` as a MagicMock and fails every
    # test that reads the workspace document, naming neither the attribute
    # nor this fixture. Not noise -- delete these and 98 tests break.
    ws.slack_triggers = None
    ws.slack_enabled = True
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


# ── Create Workspace ────────────────────────────────────────────────────


def _by_entity(db, ws):
    """Answer workspace queries with ``ws`` and run queries with ``None``.

    The mutation call sites of ``_workspace_json`` -- the PATCH and the three
    lock endpoints -- load the workspace's latest run, because
    ``health-conditions`` stopped being a pure function of workspace columns
    when ``run_errored`` was added (#2563). A mock answering EVERY query with
    the workspace therefore hands the serialiser a workspace where a ``Run``
    belongs, and the response dies on ``TypeError: Object of type MagicMock is
    not JSON serializable`` -- a message naming neither the query nor the
    handler that gained it.

    Keyed on the compiled statement rather than on call ORDER, so it does not
    break again the next time a handler gains or loses a query. Shared with
    ``_mock_workspace`` by the other api tests that drive these routes.
    """

    def _answer(stmt, *_a, **_k):
        result = MagicMock()
        result.scalar_one_or_none.return_value = None if "FROM runs" in str(stmt) else ws
        return result

    db.execute = AsyncMock(side_effect=_answer)


class TestCreateWorkspace:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch(
        "terrapod.redis.client.publish_workspace_event",
        new_callable=AsyncMock,
    )
    async def test_create_returns_201(self, mock_publish, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        # No existing workspace
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": {"name": "new-ws"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 201
        data = resp.json()["data"]
        assert data["type"] == "workspaces"
        assert data["attributes"]["name"] == "new-ws"
        assert data["attributes"]["owner-email"] == user.email
        # The create path broadcasts a workspace_created event so any open
        # workspace-list page live-updates via SSE (services-tier half of the
        # SSE contract; the browser half is e2e/tests/sse-live-update.spec.ts).
        mock_publish.assert_awaited_once()
        assert mock_publish.await_args.args[1] == "workspace_created"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_duplicate_returns_422(self, *mocks):
        user = _user()
        app, mock_db = _make_app(user)
        # Existing workspace found
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = MagicMock()
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"attributes": {"name": "existing"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_missing_name_returns_422(self, *mocks):
        app, _ = _make_app(_user())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"attributes": {}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422


# ── Show Workspace ─────────────────────────────────────────────────────


class TestShowWorkspace:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_show_by_name(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="test-ws")
        user = _user()
        app, mock_db = _make_app(user)
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces/test-ws",
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["name"] == "test-ws"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_show_no_permission_returns_404(self, mock_resolve, *mocks):
        """TFE behavior: workspace invisible (404) when no permission, not 403."""
        mock_resolve.return_value = caps_for_level(None)
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces/my-ws",
                headers=_AUTH,
            )
        assert resp.status_code == 404

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_not_found_returns_404(self, *mocks):
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, None)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces/nope",
                headers=_AUTH,
            )
        assert resp.status_code == 404


# ── Show Workspace by ID ──────────────────────────────────────────────


class TestShowWorkspaceById:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_show_by_id_with_read(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/v2/workspaces/ws-{ws.id}",
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_show_by_id_no_permission_returns_403(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level(None)
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)
        assert resp.status_code == 403


# ── Update Workspace ──────────────────────────────────────────────────


class TestUpdateWorkspace:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_requires_admin(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("write")  # not admin
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-apply": True}}},
                headers=_AUTH,
            )
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_owner_requires_platform_admin(self, mock_resolve, *mocks):
        """owner-email change requires platform admin, not just workspace admin."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(owner_email="old@test.com")
        # User is workspace admin via ownership but NOT platform admin
        user = _user(email="old@test.com", roles=["everyone"])
        app, mock_db = _make_app(user)
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"owner-email": "new@test.com"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 403


class TestVCSConnectionAcceptedAsAttribute:
    """`vcs-connection-id` must be honoured as an attribute, not just a relationship.

    The read side emits it as an attribute, so a read-modify-write round-trip
    naturally sends it back as one. Both create and update used to accept only
    the JSON:API relationship and drop the attribute silently, returning 2xx —
    the caller had no way to tell the write did nothing. That is worse than a
    rejection, and it is invisible to any test that only exercises the
    relationship form, which is why these assert the attribute path explicitly.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_sets_the_connection_from_the_attribute(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        ws.vcs_connection_id = None
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        conn_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-connection-id": f"vcs-{conn_id}"}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.vcs_connection_id == conn_id, (
            "the attribute was accepted with a 2xx but changed nothing"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_accepts_the_raw_uuid_too(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        ws.vcs_connection_id = None
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        conn_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-connection-id": str(conn_id)}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.vcs_connection_id == conn_id

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_clears_the_connection_on_empty(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-connection-id": None}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.vcs_connection_id is None

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_rejects_a_malformed_id(self, mock_resolve, *mocks):
        """Rejected, not silently dropped — the whole point of the fix."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-connection-id": "not-a-uuid"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422


# ── Delete Workspace ──────────────────────────────────────────────────


class TestDeleteWorkspace:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_delete_with_admin_returns_204(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(f"/api/terrapod/v1/workspaces/ws-{ws.id}", headers=_AUTH)
        assert resp.status_code == 204

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    # The native delete resolves in workspace_extensions since #1574, so that it
    # finds a workspace of any enabled engine rather than Terraform's only.
    @patch("terrapod.api.routers.workspace_extensions.resolve_workspace_capabilities_for")
    async def test_delete_without_admin_returns_403(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(f"/api/terrapod/v1/workspaces/ws-{ws.id}", headers=_AUTH)
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_delete_catalog_workspace_blocked_409(self, mock_resolve, *mocks):
        """A catalog-managed workspace can't be deleted via the workspace API —
        that would silently orphan its infra. 409 → use the catalog teardown."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        ws.catalog_item_id = uuid.uuid4()  # catalog-managed
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(f"/api/terrapod/v1/workspaces/ws-{ws.id}", headers=_AUTH)
        assert resp.status_code == 409
        assert "catalog" in resp.json()["detail"].lower()
        mock_db.delete.assert_not_called()


# ── Lock / Unlock ─────────────────────────────────────────────────────


class TestLockWorkspace:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_lock_with_plan_permission(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(locked=False)
        user = _user()
        app, mock_db = _make_app(user)
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/lock",
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_lock_already_locked_returns_409(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(locked=True, lock_id="lock-other@test.com")
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/lock",
                headers=_AUTH,
            )
        assert resp.status_code == 409

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_lock_read_only_returns_403(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/lock",
                headers=_AUTH,
            )
        assert resp.status_code == 403


class TestUnlockWorkspace:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_unlock_own_lock(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(locked=True, lock_id="lock-test@example.com")
        user = _user(email="test@example.com")
        app, mock_db = _make_app(user)
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/unlock",
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_force_unlock_requires_admin(self, mock_resolve, *mocks):
        """Non-admin with plan perm can't force-unlock another user's lock."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(locked=True, lock_id="lock-other@test.com")
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/unlock",
                headers=_AUTH,
            )
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_admin_can_force_unlock(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(locked=True, lock_id="lock-other@test.com")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/unlock",
                headers=_AUTH,
            )
        assert resp.status_code == 200


# ── Force-unlock (TFE `terraform force-unlock`, #662) ──────────────────


class TestForceUnlockWorkspace:
    """The dedicated `actions/force-unlock` endpoint the cloud/remote backend
    calls. Clears the lock regardless of lock ID; gated on force-unlock."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_force_unlock_clears_lock_regardless_of_id(self, mock_resolve, *mocks):
        """Admin force-unlocks a lock held under a server-generated lock ID
        (e.g. the cloud backend's `default/<ws>`), without matching it."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(locked=True, lock_id="default/some-workspace")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/force-unlock",
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert ws.locked is False
        assert ws.lock_id is None

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_force_unlock_requires_force_unlock_capability(self, mock_resolve, *mocks):
        """A plan-level (non-admin) user cannot force-unlock — 403."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace(locked=True, lock_id="default/some-workspace")
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/workspaces/ws-{ws.id}/actions/force-unlock",
                headers=_AUTH,
            )
        assert resp.status_code == 403


# ── Lock reason + holder (#1705) ───────────────────────────────────────


_APP_PATCHES = (
    patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
    patch("terrapod.api.app.init_redis"),
    patch("terrapod.api.app.init_db"),
)


async def _post_action(ws, action, caps_level, *, body=None, user=None):
    """POST a workspace lock action against a mocked workspace row."""
    with (
        _APP_PATCHES[0],
        _APP_PATCHES[1],
        _APP_PATCHES[2],
        patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for") as mock_resolve,
    ):
        mock_resolve.return_value = caps_for_level(caps_level)
        app, mock_db = _make_app(user or _user(email="ops@example.com"))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            kwargs = {"headers": _AUTH}
            if body is not None:
                kwargs["json"] = body
            return await c.post(f"/api/v2/workspaces/ws-{ws.id}/actions/{action}", **kwargs)


class TestLockReasonAndHolder:
    """An operator must be able to see why a workspace is locked and who holds
    the lock — the reason was previously accepted and discarded (#1705)."""

    async def test_go_tfe_reason_is_stored_with_the_holder(self):
        ws = _mock_workspace(locked=False)
        resp = await _post_action(ws, "lock", "plan", body={"reason": "maintenance window"})

        assert resp.status_code == 200
        assert ws.lock_reason == "maintenance window"
        assert ws.locked_by == "ops@example.com"
        attrs = resp.json()["data"]["attributes"]
        assert attrs["lock-reason"] == "maintenance window"
        assert attrs["locked-by"] == "ops@example.com"
        # lock_id behaviour is unchanged: no ID in the body → per-user lock ID.
        assert ws.lock_id == "lock-ops@example.com"

    async def test_cli_lock_info_uses_info_when_present(self):
        ws = _mock_workspace(locked=False)
        body = {
            "ID": "3f0c6a2e-0000-0000-0000-000000000000",
            "Operation": "OperationTypeApply",
            "Info": "rotating certificates",
            "Who": "ops@laptop",
        }
        resp = await _post_action(ws, "lock", "plan", body=body)

        assert resp.status_code == 200
        assert ws.lock_reason == "rotating certificates"
        assert ws.locked_by == "ops@example.com"
        assert ws.lock_id == "3f0c6a2e-0000-0000-0000-000000000000"

    async def test_cli_lock_info_falls_back_to_operation(self):
        ws = _mock_workspace(locked=False)
        body = {"ID": "abc", "Operation": "OperationTypePlan", "Info": "", "Who": "ops@laptop"}
        resp = await _post_action(ws, "lock", "plan", body=body)

        assert resp.status_code == 200
        assert ws.lock_reason == "OperationTypePlan"

    async def test_no_body_stores_no_reason_but_records_the_holder(self):
        ws = _mock_workspace(locked=False)
        resp = await _post_action(ws, "lock", "plan")

        assert resp.status_code == 200
        assert ws.lock_reason is None
        assert ws.locked_by == "ops@example.com"
        assert resp.json()["data"]["attributes"]["lock-reason"] is None

    async def test_non_string_reason_is_ignored(self):
        ws = _mock_workspace(locked=False)
        resp = await _post_action(ws, "lock", "plan", body={"reason": {"nested": True}})

        assert resp.status_code == 200
        assert ws.lock_reason is None

    async def test_reason_is_bounded(self):
        from terrapod.api.routers.tfe_v2 import LOCK_REASON_MAX_LENGTH

        ws = _mock_workspace(locked=False)
        resp = await _post_action(
            ws, "lock", "plan", body={"reason": "x" * (LOCK_REASON_MAX_LENGTH + 500)}
        )

        assert resp.status_code == 200
        assert len(ws.lock_reason) == LOCK_REASON_MAX_LENGTH

    async def test_second_lock_409s_without_overwriting_the_first_reason(self):
        ws = _mock_workspace(
            locked=True,
            lock_id="lock-first@example.com",
            lock_reason="first holder's window",
            locked_by="first@example.com",
        )
        resp = await _post_action(ws, "lock", "plan", body={"reason": "second attempt"})

        assert resp.status_code == 409
        assert ws.lock_id == "lock-first@example.com"
        assert ws.lock_reason == "first holder's window"
        assert ws.locked_by == "first@example.com"

    async def test_unlock_clears_reason_and_holder(self):
        ws = _mock_workspace(
            locked=True,
            lock_id="lock-ops@example.com",
            lock_reason="maintenance window",
            locked_by="ops@example.com",
        )
        resp = await _post_action(ws, "unlock", "plan")

        assert resp.status_code == 200
        assert ws.lock_reason is None
        assert ws.locked_by is None
        attrs = resp.json()["data"]["attributes"]
        assert attrs["lock-reason"] is None
        assert attrs["locked-by"] is None

    async def test_force_unlock_clears_reason_and_holder(self):
        ws = _mock_workspace(
            locked=True,
            lock_id="default/some-workspace",
            lock_reason="OperationTypeApply",
            locked_by="someone@example.com",
        )
        resp = await _post_action(ws, "force-unlock", "admin", user=_user(roles=["admin"]))

        assert resp.status_code == 200
        assert ws.lock_reason is None
        assert ws.locked_by is None

    def test_serializer_hides_a_stale_reason_on_an_unlocked_workspace(self):
        """A lock released by a path that does not clear the columns (e.g. a
        run reaching a terminal state) must not report the old reason."""
        from terrapod.api.routers.tfe_v2 import _workspace_json

        ws = _mock_workspace(locked=False, lock_reason="stale", locked_by="old@example.com")
        attrs = _workspace_json(ws, tfe=False)["data"]["attributes"]

        assert attrs["lock-reason"] is None
        assert attrs["locked-by"] is None


# ── Permissions block ─────────────────────────────────────────────────


class TestPermissionsBlock:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_read_user_permissions(self, mock_resolve, *mocks):
        """Read permission: can read, but not update/destroy/queue."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)

        perms = resp.json()["data"]["attributes"]["permissions"]
        assert perms["can-read-state-versions"] is True
        assert perms["can-read-variable"] is True
        assert perms["can-update"] is False
        assert perms["can-destroy"] is False
        assert perms["can-queue-run"] is False
        assert perms["can-lock"] is False
        # Plan and apply are separate grants (#1340). A read-only caller must
        # not be told it may apply — the UI decides whether to offer the button
        # from this, so a wrong value here becomes a control that 403s.
        assert perms["can-queue-apply"] is False
        assert perms["can-queue-destroy"] is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_admin_user_permissions(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)

        perms = resp.json()["data"]["attributes"]["permissions"]
        assert perms["can-update"] is True
        assert perms["can-destroy"] is True
        assert perms["can-queue-run"] is True
        assert perms["can-lock"] is True
        assert perms["can-force-unlock"] is True
        assert perms["can-queue-apply"] is True
        assert perms["can-queue-destroy"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_plan_without_apply_is_expressible(self, mock_resolve, *mocks):
        """The case the two flags exist for: may plan, may not apply.

        `plan` grants run:plan but not run:apply. Before they were separate the
        UI saw one "can queue a run" flag and had to either hide the apply from
        everyone or offer it to people the API would refuse.
        """
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)

        perms = resp.json()["data"]["attributes"]["permissions"]
        assert perms["can-queue-run"] is True, "plan level must be able to queue a plan"
        assert perms["can-queue-apply"] is False, "plan level must NOT be offered an apply"
        assert perms["can-queue-destroy"] is False, "plan level must NOT be offered a destroy"

    async def _perms_for_caps(self, mock_resolve, caps):
        mock_resolve.return_value = caps
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)
        return resp.json()["data"]["attributes"]["permissions"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_apply_without_destroy_is_expressible(self, mock_resolve, *mocks):
        """A custom role with run:apply but not run:apply-destroy (#1634).

        Retrying or queuing a destroy needs run:apply-destroy. With only
        can-queue-apply to go on, the run page offered Retry on a destroy run to
        this role and the API answered 403.
        """
        from terrapod.auth import capabilities as cap

        perms = await self._perms_for_caps(mock_resolve, caps_for_level("plan") | {cap.RUN_APPLY})
        assert perms["can-queue-apply"] is True
        assert perms["can-queue-destroy"] is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_destroy_is_granted_by_its_own_capability(self, mock_resolve, *mocks):
        """can-queue-destroy follows run:apply-destroy alone, not run:apply."""
        from terrapod.auth import capabilities as cap

        perms = await self._perms_for_caps(
            mock_resolve, caps_for_level("plan") | {cap.RUN_APPLY_DESTROY}
        )
        assert perms["can-queue-destroy"] is True
        assert perms["can-queue-apply"] is False

        perms = await self._perms_for_caps(mock_resolve, caps_for_level("write"))
        assert perms["can-queue-destroy"] is True, "write level holds run:apply-destroy"


# ── Tag bindings (terraform key-value tag support probe) ───────────────


class TestLabelsToTagNames:
    """`tag-names` is the legacy attribute that OpenTofu/Terraform's cloud
    backend reads on workspace lookup. Without it, the CLI thinks the
    workspace has no tags, fires AddTags (POST /relationships/tags), 404s,
    init fails. We render labels in both bare-key and key=value form so
    cloud blocks written either way match."""

    def test_empty_labels(self):
        from terrapod.api.routers.tfe_v2 import _labels_to_tag_names

        assert _labels_to_tag_names({}) == []
        assert _labels_to_tag_names(None) == []

    def test_renders_both_bare_and_kv_form(self):
        from terrapod.api.routers.tfe_v2 import _labels_to_tag_names

        names = _labels_to_tag_names({"env": "dev", "team": "platform"})
        assert "env" in names
        assert "env=dev" in names
        assert "team" in names
        assert "team=platform" in names

    def test_empty_value_skips_kv_form(self):
        """An empty-value label only appears in bare-key form."""
        from terrapod.api.routers.tfe_v2 import _labels_to_tag_names

        names = _labels_to_tag_names({"flag": ""})
        assert "flag" in names
        assert "flag=" not in names


class TestWorkspaceTagBindings:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_returns_labels_as_bindings(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(labels={"repo": "infra-core", "env": "dev"})
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}/tag-bindings", headers=_AUTH)
        assert resp.status_code == 200
        items = resp.json()["data"]
        # Same key/value pairs, regardless of ordering
        assert {(i["attributes"]["key"], i["attributes"]["value"]) for i in items} == {
            ("repo", "infra-core"),
            ("env", "dev"),
        }
        assert all(i["type"] == "tag-bindings" for i in items)
        # JSON:API requires `id` on every resource. go-tfe's jsonapi parser
        # silently drops entries that are missing it — leaving the CLI to
        # think the workspace has no tags and try to PATCH them in.
        assert all(i["id"] for i in items)
        # IDs must be unique within the response (JSON:API requirement).
        assert len({i["id"] for i in items}) == len(items)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_empty_labels_returns_empty_array(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(labels={})
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}/tag-bindings", headers=_AUTH)
        # Returning 200 with [] (rather than 404) is what tells terraform's
        # cloud backend that this server supports key-value tags.
        assert resp.status_code == 200
        assert resp.json() == {"data": []}

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_no_permission_blocks_access(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level(None)
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}/tag-bindings", headers=_AUTH)
        # 403 is fine for terraform's KV-tag-support probe — only a 404 would
        # cause it to conclude the endpoint doesn't exist.
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_effective_tag_bindings_mirrors_workspace_bindings(self, mock_resolve, *mocks):
        # Terrapod has no project hierarchy, so effective bindings == workspace bindings
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(labels={"repo": "infra-core"})
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/v2/workspaces/ws-{ws.id}/effective-tag-bindings", headers=_AUTH
            )
        assert resp.status_code == 200
        items = resp.json()["data"]
        assert items == [
            {
                "id": f"{ws.id}:repo",
                "type": "effective-tag-bindings",
                "attributes": {"key": "repo", "value": "infra-core"},
            }
        ]


# ── Cloud-block tag → label filtering ──────────────────────────────────


class TestParseTagFilters:
    """Unit tests for the cloud-block `tags` query parameter parser."""

    def _req(self, query: str):
        from urllib.parse import urlencode

        from starlette.requests import Request

        if isinstance(query, dict):
            query = urlencode(query, doseq=True)
        scope = {"type": "http", "query_string": query.encode("ascii"), "headers": []}
        return Request(scope)

    def test_no_tag_params_returns_empty(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        assert _parse_tag_filters(self._req("")) == []
        assert _parse_tag_filters(self._req("search%5Bname%5D=foo")) == []

    def test_list_form_bare_keys(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # search[tags]=core,internal -> two key-only entries
        out = _parse_tag_filters(self._req("search%5Btags%5D=core,internal"))
        assert out == [("core", None), ("internal", None)]

    def test_list_form_key_value(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # search[tags]=env=prod,team=platform
        out = _parse_tag_filters(self._req("search%5Btags%5D=env=prod,team=platform"))
        assert out == [("env", "prod"), ("team", "platform")]

    def test_list_form_colon_key_value(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # OpenTofu's cloud block emits `key:value` for set-of-string tags
        # (`tags = ["repo:web-app"]`) — map tags aren't supported there.
        out = _parse_tag_filters(self._req("search%5Btags%5D=repo:web-app"))
        assert out == [("repo", "web-app")]

    def test_list_form_colon_value_with_hyphens(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # Only the FIRST separator splits — values keep their hyphens/etc.
        out = _parse_tag_filters(self._req("search%5Btags%5D=env:us-east-1,team:platform"))
        assert out == [("env", "us-east-1"), ("team", "platform")]

    def test_list_form_mixed_colon_equals_and_bare(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # Colon, equals, and bare tokens coexist; earliest separator wins.
        out = _parse_tag_filters(self._req("search%5Btags%5D=core,repo:web-app,env=prod"))
        assert out == [("core", None), ("repo", "web-app"), ("env", "prod")]

    def test_list_form_colon_empty_key_skipped(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        out = _parse_tag_filters(self._req("search%5Btags%5D=:orphanvalue,core"))
        assert out == [("core", None)]

    def test_list_form_mixed(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        out = _parse_tag_filters(self._req("search%5Btags%5D=core,env=prod"))
        assert out == [("core", None), ("env", "prod")]

    def test_list_form_strips_whitespace(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        out = _parse_tag_filters(self._req("search%5Btags%5D=%20core%20,%20env=prod%20"))
        assert out == [("core", None), ("env", "prod")]

    def test_list_form_skips_empty_tokens(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        out = _parse_tag_filters(self._req("search%5Btags%5D=,core,,internal,"))
        assert out == [("core", None), ("internal", None)]

    def test_map_form_single(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # filter[tagged][0][key]=env&filter[tagged][0][value]=prod
        q = "filter%5Btagged%5D%5B0%5D%5Bkey%5D=env&filter%5Btagged%5D%5B0%5D%5Bvalue%5D=prod"
        out = _parse_tag_filters(self._req(q))
        assert out == [("env", "prod")]

    def test_map_form_multiple_indexed(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # Two indexed entries; ensure they're returned in numeric (not insertion) order
        q = (
            "filter%5Btagged%5D%5B1%5D%5Bkey%5D=team"
            "&filter%5Btagged%5D%5B1%5D%5Bvalue%5D=platform"
            "&filter%5Btagged%5D%5B0%5D%5Bkey%5D=env"
            "&filter%5Btagged%5D%5B0%5D%5Bvalue%5D=prod"
        )
        out = _parse_tag_filters(self._req(q))
        assert out == [("env", "prod"), ("team", "platform")]

    def test_map_form_missing_value_treated_as_key_only(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        # value omitted -> key-only filter (matches any value)
        q = "filter%5Btagged%5D%5B0%5D%5Bkey%5D=core"
        out = _parse_tag_filters(self._req(q))
        assert out == [("core", None)]

    def test_map_form_empty_key_skipped(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        q = "filter%5Btagged%5D%5B0%5D%5Bkey%5D=&filter%5Btagged%5D%5B0%5D%5Bvalue%5D=prod"
        out = _parse_tag_filters(self._req(q))
        assert out == []

    def test_combined_list_and_map_forms(self):
        from terrapod.api.routers.tfe_v2 import _parse_tag_filters

        q = (
            "search%5Btags%5D=core"
            "&filter%5Btagged%5D%5B0%5D%5Bkey%5D=env"
            "&filter%5Btagged%5D%5B0%5D%5Bvalue%5D=prod"
        )
        out = _parse_tag_filters(self._req(q))
        assert out == [("core", None), ("env", "prod")]


# ── VCS workflow + auto-merge (#282 phase 1) ───────────────────────────


class TestVcsWorkflowAttributes:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_default_workspace_serializes_default_workflow(self, mock_resolve, *_mocks):
        """Default-mode regression: an existing workspace serializes with the
        new attributes at default values. Frontend / providers must see the
        new fields, but their values are inert."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run = MagicMock()
        no_run.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)

        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        assert attrs["vcs-workflow"] == "merge_then_apply"
        assert attrs["auto-merge"] is False
        assert attrs["auto-merge-strategy"] == "merge"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_invalid_workflow_value_rejected(self, mock_resolve, *_mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-workflow": "nonsense"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "vcs-workflow" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_apply_then_merge_requires_vcs_connection(self, mock_resolve, *_mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()  # no VCS connection
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-workflow": "apply_then_merge"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "VCS connection" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_apply_then_merge_incompatible_with_auto_apply(self, mock_resolve, *_mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(auto_apply_mode="always")
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-workflow": "apply_then_merge"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "auto-apply" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_apply_then_merge_guard_also_fires_for_auto_apply_mode(
        self, mock_resolve, *_mocks
    ):
        """The same invariant, reached via the newer attribute (#1294).

        `auto-apply` and `auto-apply-mode` write the same column (#2503), but
        the guard's trigger set originally named only `vcs-workflow` and
        `auto-apply`. A mode-only PATCH therefore enabled auto-apply on an
        apply_then_merge workspace and skipped the check entirely — reaching
        by curl the precise state the test above proves is refused. The UI
        now sends only the new attribute, so the invariant was unenforceable
        through the primary consumer.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(auto_apply_mode="never")
        ws.vcs_workflow = "apply_then_merge"
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-apply-mode": "always"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, "a mode-only PATCH must not bypass the invariant"
        assert "auto-apply" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_conditional_mode_is_refused_on_apply_then_merge_too(
        self, mock_resolve, *_mocks
    ):
        """`create` is still auto-apply — it resolves to a mode other than `never`
        from any non-`never` mode, so the incompatibility is not limited to
        the unconditional case."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(auto_apply_mode="never")
        ws.vcs_workflow = "apply_then_merge"
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-apply-mode": "create_update"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_never_is_still_allowed_on_apply_then_merge(self, mock_resolve, *_mocks):
        """The negative case — the guard must not have become a blanket ban.
        `never` means no auto-apply, which is the whole point of the mode."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(auto_apply_mode="always")
        ws.vcs_workflow = "apply_then_merge"
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-apply-mode": "never"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_combined_flip_off_auto_apply_and_into_apply_then_merge_succeeds(
        self, mock_resolve, *_mocks
    ):
        """User may set vcs-workflow=apply_then_merge AND auto-apply=false in
        one request — the validation evaluates the post-update state."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(auto_apply_mode="always")
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        # No active PR runs.
        active_result = MagicMock()
        active_result.all.return_value = []
        # Measured rather than guessed: the PATCH issues the workspace lookup,
        # the active-PR-runs check, then the latest run its response loads for
        # `health-conditions` (#2563). The inert-vars entry is slack this path
        # never reaches.
        no_run = MagicMock()
        no_run.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [mock_result, active_result, no_run, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={
                    "data": {
                        "attributes": {
                            "vcs-workflow": "apply_then_merge",
                            "auto-apply": False,
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert ws.vcs_workflow == "apply_then_merge"
        assert ws.auto_apply_mode == "never"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_workflow_flip_blocked_by_active_pr_runs(self, mock_resolve, *_mocks):
        """Q4 of the design: cannot flip vcs-workflow with PR runs in flight.
        Operator must cancel/discard them first."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        ws.vcs_workflow = "apply_then_merge"
        ws.vcs_connection_id = uuid.uuid4()
        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        # Two PR runs in flight.
        active_result = MagicMock()
        active_result.all.return_value = [(uuid.uuid4(),), (uuid.uuid4(),)]
        mock_db.execute.side_effect = [mock_result, active_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"vcs-workflow": "merge_then_apply"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422
        body = resp.json()["detail"]
        assert "2 PR run(s)" in body
        assert "Cancel" in body

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_invalid_auto_merge_strategy_rejected(self, mock_resolve, *_mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-merge-strategy": "ff"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "merge" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_auto_merge_toggle_persists(self, mock_resolve, *_mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={
                    "data": {
                        "attributes": {
                            "auto-merge": True,
                            "auto-merge-strategy": "squash",
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert ws.auto_merge is True
        assert ws.auto_merge_strategy == "squash"


# ── List Workspaces: pagination wiring ──────────────────────────────────


def _list_db(workspaces):
    """A mock DB whose three execute() calls return workspaces, no runs, then no
    engine-mismatched workspaces (#1565)."""
    ws_result = MagicMock()
    ws_result.scalars.return_value.all.return_value = workspaces
    runs_result = MagicMock()
    runs_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.side_effect = [ws_result, runs_result, _no_inert_vars()]
    return db


def _list_db_seeall(total, page_ws):
    """Mock DB for the admin/audit see-all fast path (#1056): the four calls are
    COUNT (scalar) -> page rows (LIMIT/OFFSET) -> latest runs -> the
    engine-mismatch resolver (#1565)."""
    count_result = MagicMock()
    count_result.scalar_one.return_value = total
    page_result = MagicMock()
    page_result.scalars.return_value.all.return_value = page_ws
    runs_result = MagicMock()
    runs_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.side_effect = [count_result, page_result, runs_result, _no_inert_vars()]
    return db


class TestListWorkspacesPagination:
    """The #862 bug fix: /api/v2 workspace list honours page[size] and always
    emits meta.pagination, while absent params / page[size]=0 return the full
    list (so the whole-list-fetch web UI and go-tfe bulk clients are unchanged).
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_absent_params_returns_full_list_with_meta(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        wss = [_mock_workspace(name=f"ws-{i}") for i in range(3)]
        app, _ = _make_app(_user(), mock_db=_list_db(wss))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/v2/organizations/default/workspaces", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 3  # full list, no truncation
        assert body["meta"]["pagination"] == {
            "current-page": 1,
            "page-size": 3,
            "total-count": 3,
            "total-pages": 1,
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_page_size_zero_returns_full_list(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        wss = [_mock_workspace(name=f"ws-{i}") for i in range(3)]
        app, _ = _make_app(_user(), mock_db=_list_db(wss))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces?page[size]=0", headers=_AUTH
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 3
        assert body["meta"]["pagination"]["total-pages"] == 1

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_first_page_honours_page_size(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        wss = [_mock_workspace(name=f"ws-{i}") for i in range(5)]
        app, _ = _make_app(_user(), mock_db=_list_db(wss))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces?page[size]=2", headers=_AUTH
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 2  # only the first page
        assert body["meta"]["pagination"] == {
            "current-page": 1,
            "page-size": 2,
            "total-count": 5,
            "total-pages": 3,
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_second_page(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        wss = [_mock_workspace(name=f"ws-{i}") for i in range(5)]
        app, _ = _make_app(_user(), mock_db=_list_db(wss))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces?page[size]=2&page[number]=3",
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 1  # last, partial page (5 items, size 2)
        assert body["meta"]["pagination"]["current-page"] == 3

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_page_slices_after_rbac_filter(self, mock_resolve, *mocks):
        # Two of four workspaces are invisible (no caps). total-count must be 2
        # (the visible set), and a page[size]=1 returns exactly one visible ws —
        # proving the slice happens AFTER the permission filter, not before.
        wss = [_mock_workspace(name=f"ws-{i}") for i in range(4)]
        visible_names = {wss[0].name, wss[2].name}

        async def _caps(_db, _user, ws):
            return caps_for_level("read") if ws.name in visible_names else set()

        mock_resolve.side_effect = _caps
        app, _ = _make_app(_user(), mock_db=_list_db(wss))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces?page[size]=1", headers=_AUTH
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 1
        assert body["meta"]["pagination"]["total-count"] == 2  # visible only
        assert body["meta"]["pagination"]["total-pages"] == 2


class TestListWorkspacesSeeAllFastPath:
    """#1056: a platform admin/auditor is visible on every workspace, so a paged
    list slices in SQL (COUNT + LIMIT/OFFSET) — O(page), not O(estate). The
    ``total-count`` comes from the SQL COUNT and so exceeds the returned page,
    which is impossible on the load-all path and thus proves the fast path ran.
    Absent paging params still return the full list (backward compat), and a
    non-see-all principal always takes the RBAC-filtered general path.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_admin_paged_counts_and_slices_in_sql(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        page_ws = [_mock_workspace(name=f"ws-{i}") for i in range(20)]
        app, _ = _make_app(_user(roles=["admin"]), mock_db=_list_db_seeall(1000, page_ws))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces?page[size]=20", headers=_AUTH
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 20  # only the page, not all 1000
        assert body["meta"]["pagination"] == {
            "current-page": 1,
            "page-size": 20,
            "total-count": 1000,  # from SQL COUNT — the fast-path signature
            "total-pages": 50,
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_audit_paged_counts_and_slices_in_sql(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        page_ws = [_mock_workspace(name=f"ws-{i}") for i in range(5)]
        app, _ = _make_app(_user(roles=["audit"]), mock_db=_list_db_seeall(300, page_ws))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                "/api/v2/organizations/default/workspaces?page[size]=5&page[number]=2",
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 5
        assert body["meta"]["pagination"] == {
            "current-page": 2,
            "page-size": 5,
            "total-count": 300,
            "total-pages": 60,
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_admin_absent_params_uses_general_path(self, mock_resolve, *mocks):
        # No paging params → full list even for an admin (backward compat). The
        # 2-call general mock (not the 3-call see-all mock) is what serves this,
        # proving the fast path did NOT run without an explicit page[size].
        mock_resolve.return_value = caps_for_level("admin")
        wss = [_mock_workspace(name=f"ws-{i}") for i in range(3)]
        app, _ = _make_app(_user(roles=["admin"]), mock_db=_list_db(wss))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/v2/organizations/default/workspaces", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 3
        assert body["meta"]["pagination"]["total-count"] == 3


class TestAutoApplyModeOnTheWorkspaceEndpoints:
    """The single-workspace create/update paths for `auto-apply-mode` (#1274).

    `test_auto_apply_mode_admin.py` opens by saying the two admin write paths
    get their own tests "rather than riding on the single-workspace ones" —
    and the single-workspace ones did not exist. That absence concealed a live
    guard bypass, fixed under #1294 (#1297).

    One column is the thing under test (#2503). `auto_apply_mode` carries the
    whole setting; the boolean projection beside it is gone, because two
    columns for one setting let a caller state a contradiction and left the
    server to resolve it. The boolean is still an accepted INPUT, mapping onto
    a mode, so a client written against the compatibility surface keeps
    working — and sending both spellings is still a 422.
    """

    @staticmethod
    def _created(mock_db):
        """The Workspace handed to db.add() by the create path."""
        assert mock_db.add.call_count == 1
        return mock_db.add.call_args.args[0]

    async def _create(self, attrs):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": {"name": "m", **attrs}}},
                headers=_AUTH,
            )
        return resp, mock_db

    async def _patch(self, attrs, ws=None):
        ws = ws or _mock_workspace()
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": attrs}},
                headers=_AUTH,
            )
        return resp, ws

    # ── create ────────────────────────────────────────────────────────

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_with_a_mode_stores_it_verbatim(self, *mocks):
        resp, mock_db = await self._create({"auto-apply-mode": "create"})
        assert resp.status_code == 201, resp.text
        ws = self._created(mock_db)
        assert ws.auto_apply_mode == "create"
        # And writes no second column: the ORM would accept a stray attribute
        # silently, so the absence is asserted rather than assumed (#2503).
        assert not hasattr(ws, "auto_apply")

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_with_never_stores_never(self, *mocks):
        resp, mock_db = await self._create({"auto-apply-mode": "never"})
        assert resp.status_code == 201, resp.text
        ws = self._created(mock_db)
        assert ws.auto_apply_mode == "never"
        assert not hasattr(ws, "auto_apply")

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_with_only_the_superseded_boolean_still_works(self, *mocks):
        """A client written against the compatibility surface sends the boolean
        alone and must be unaffected: it maps onto a mode (#2503)."""
        resp, mock_db = await self._create({"auto-apply": True})
        assert resp.status_code == 201, resp.text
        ws = self._created(mock_db)
        assert ws.auto_apply_mode == "always"
        assert not hasattr(ws, "auto_apply")

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_rejects_both_at_once(self, *mocks):
        """Two sources of truth in one request is ambiguous, not resolvable —
        so it is refused rather than silently ranked."""
        resp, _ = await self._create({"auto-apply": True, "auto-apply-mode": "create"})
        assert resp.status_code == 422
        assert "not both" in resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_rejects_an_unknown_mode(self, *mocks):
        resp, _ = await self._create({"auto-apply-mode": "whenever-you-like"})
        assert resp.status_code == 422
        # The message enumerates the real set, so the caller can fix it.
        assert "create_update" in resp.text

    # ── update ────────────────────────────────────────────────────────

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patching_a_mode_stores_it_verbatim(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        resp, ws = await self._patch({"auto-apply-mode": "create_update"})
        assert resp.status_code == 200, resp.text
        assert ws.auto_apply_mode == "create_update"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patching_the_boolean_off_clears_a_conditional_mode(self, mock_resolve, *mocks):
        """The superseded boolean must still be able to turn it OFF.

        `false` means "do not auto-apply", so it has to land on `never` rather
        than on anything that still applies. A workspace on `create` patched
        with `auto-apply: false` by an old client is the case that matters: it
        is the only way such a client can disable a mode it cannot name.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(auto_apply_mode="create")
        resp, ws = await self._patch({"auto-apply": False}, ws=ws)
        assert resp.status_code == 200, resp.text
        assert ws.auto_apply_mode == "never"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_rejects_both_at_once(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        resp, _ = await self._patch({"auto-apply": True, "auto-apply-mode": "never"})
        assert resp.status_code == 422
        assert "not both" in resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_rejects_a_stringified_boolean(self, *mocks):
        """`bool("false")` is True, so a string meant `always` (#1301).

        This path never type-checked the boolean, and before #2503 the PATCH
        path's write of the raw value into a Boolean column made the same
        input fail loudly instead. With the column gone the coercion would be
        silent and in the dangerous direction, so both paths refuse it.
        """
        for bad in ("false", "true", 0, 1, "", []):
            resp, _ = await self._create({"auto-apply": bad})
            assert resp.status_code == 422, f"{bad!r} was accepted: {resp.text}"
            assert "true or false" in resp.text, bad

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_rejects_a_stringified_boolean(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        for bad in ("false", "true", 0, 1, "", []):
            ws = _mock_workspace(auto_apply_mode="create")
            resp, ws = await self._patch({"auto-apply": bad}, ws=ws)
            assert resp.status_code == 422, f"{bad!r} was accepted: {resp.text}"
            assert "true or false" in resp.text, bad
            # ...and leaves the workspace exactly as it was, which is the half
            # that matters: a refused write must not have half-landed.
            assert ws.auto_apply_mode == "create", bad

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_rejects_an_unknown_mode(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        resp, ws = await self._patch({"auto-apply-mode": "sometimes"})
        assert resp.status_code == 422
        # ...and leaves the workspace exactly as it was.
        assert ws.auto_apply_mode != "sometimes"


class TestCreateHonoursTheAISummaryOptIn1763:
    """Create silently dropped `ai-summary-mode` and `ai-summary-context` (#1763).

    Both were serialised on read and settable by `PATCH`, but the create path
    never looked at them — while `CreateWorkspaceRequest` in go-terrapod and the
    provider's Create both send them. A configuration asking for `enabled` got a
    workspace on `default`, with nothing to indicate the value was ignored.
    """

    def _created_workspace(self, mock_db):
        return next(
            call.args[0]
            for call in mock_db.add.call_args_list
            if getattr(call.args[0], "__tablename__", "") == "workspaces"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_the_requested_mode_and_context_are_stored(self, _pub, *_mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.add = MagicMock()
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={
                    "data": {
                        "type": "workspaces",
                        "attributes": {
                            "name": "ai-opt-in",
                            "ai-summary-mode": "enabled",
                            "ai-summary-context": "payments estate",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201, resp.text
        ws = self._created_workspace(mock_db)
        assert ws.ai_summary_mode == "enabled"
        assert ws.ai_summary_context == "payments estate"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_an_unset_mode_still_defaults(self, _pub, *_mocks):
        """The fix must not change what a create that says nothing produces."""
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.add = MagicMock()
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": {"name": "plain-ws"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 201, resp.text
        ws = self._created_workspace(mock_db)
        assert ws.ai_summary_mode == "default"
        assert ws.ai_summary_context == ""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_a_bad_mode_is_refused_rather_than_ignored(self, _pub, *_mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.commit = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={
                    "data": {
                        "type": "workspaces",
                        "attributes": {"name": "ai-bad", "ai-summary-mode": "sometimes"},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        mock_db.commit.assert_not_awaited()


class TestCreateHonoursTheVCSWorkflowSettings1763:
    """Create dropped `vcs-workflow`, `auto-merge` and `auto-merge-strategy` (#1763).

    All three are sent by `CreateWorkspaceRequest` in go-terrapod and none was
    read. `vcs-workflow` is the one that matters: under `apply_then_merge` the
    apply runs BEFORE the PR merges, and that is a governance control. Asking
    for it at create silently produced `merge_then_apply` instead — the control
    absent, and nothing saying so.
    """

    def _created_workspace(self, mock_db):
        return next(
            call.args[0]
            for call in mock_db.add.call_args_list
            if getattr(call.args[0], "__tablename__", "") == "workspaces"
        )

    def _app(self):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.add = MagicMock()
        mock_db.refresh = AsyncMock()
        mock_db.commit = AsyncMock()
        return app, mock_db

    async def _post(self, app, attributes):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            return await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": attributes}},
                headers=_AUTH,
            )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_auto_merge_settings_are_stored(self, _pub, *_mocks):
        app, mock_db = self._app()
        resp = await self._post(
            app, {"name": "am-ws", "auto-merge": True, "auto-merge-strategy": "squash"}
        )
        assert resp.status_code == 201, resp.text
        ws = self._created_workspace(mock_db)
        assert ws.auto_merge is True
        assert ws.auto_merge_strategy == "squash"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_unset_values_keep_the_column_defaults(self, _pub, *_mocks):
        """The fix must not change what a create that says nothing produces."""
        app, mock_db = self._app()
        resp = await self._post(app, {"name": "plain-vcs-ws"})
        assert resp.status_code == 201, resp.text
        ws = self._created_workspace(mock_db)
        assert ws.vcs_workflow == "merge_then_apply"
        assert ws.auto_merge is False
        assert ws.auto_merge_strategy == "merge"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_apply_then_merge_without_a_vcs_connection_is_refused(self, _pub, *_mocks):
        """The invariant the PATCH path has always enforced, now enforced here.

        Previously this create was accepted and quietly produced a
        `merge_then_apply` workspace, because the attribute was never read.
        """
        app, mock_db = self._app()
        resp = await self._post(app, {"name": "atm-ws", "vcs-workflow": "apply_then_merge"})
        assert resp.status_code == 422, resp.text
        assert "requires a VCS connection" in resp.text
        mock_db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_a_bad_workflow_is_refused_rather_than_ignored(self, _pub, *_mocks):
        app, mock_db = self._app()
        resp = await self._post(app, {"name": "bad-wf", "vcs-workflow": "merge_whenever"})
        assert resp.status_code == 422, resp.text
        mock_db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_a_bad_merge_strategy_is_refused(self, _pub, *_mocks):
        app, mock_db = self._app()
        resp = await self._post(app, {"name": "bad-strat", "auto-merge-strategy": "fast-forward"})
        assert resp.status_code == 422, resp.text
        mock_db.commit.assert_not_awaited()


# ── The route-level gate (GHSA-v8g7-pqrj-8mcm) ──────────────────────────
#
# The predicate has its own unit tests; these pin that the ROUTES consult it.
# Without them the gate can be deleted from the router and every other workspace
# test still passes — which is how it was nearly shipped unguarded.


class TestNamingAVcsConnectionIsAuthorized:
    _CONN = "vcs-11111111-2222-3333-4444-555555555555"

    def _app(self):
        user = _user(roles=["everyone"])
        app, db = _make_app(user)
        _by_entity(db, None)
        db.refresh = AsyncMock()
        return app, db

    async def _post(self, body):
        """POST a create with the authorization predicate refusing."""
        app, db = self._app()
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock),
            patch(
                "terrapod.services.vcs_connection_rbac.may_reference_connection",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post("/api/v2/organizations/default/workspaces", json=body)
        return resp, db

    async def test_create_refuses_an_unauthorized_connection_attribute(self):
        resp, db = await self._post(
            {
                "data": {
                    "type": "workspaces",
                    "attributes": {"name": "w", "vcs-connection-id": self._CONN},
                }
            }
        )
        assert resp.status_code == 403, resp.text
        assert "every repository" in resp.text
        db.commit.assert_not_awaited()

    async def test_create_refuses_it_through_the_RELATIONSHIP_too(self):
        """Both spellings reach the same column; gating one leaves the other open."""
        resp, db = await self._post(
            {
                "data": {
                    "type": "workspaces",
                    "attributes": {"name": "w"},
                    "relationships": {
                        "vcs-connection": {"data": {"type": "vcs-connections", "id": self._CONN}}
                    },
                }
            }
        )
        assert resp.status_code == 403, resp.text
        db.commit.assert_not_awaited()

    async def test_create_with_no_connection_is_untouched(self):
        """The gate must not fire where no connection was named at all."""
        resp, _ = await self._post({"data": {"type": "workspaces", "attributes": {"name": "w"}}})
        assert resp.status_code != 403, resp.text


class TestAWorkspaceWriteThatViolatesAConstraintIsNotA500:
    """Two things the caller gets wrong answered "Internal server error": a name
    already taken (or two creates racing for it) and a `vcs-connection-id` naming a
    connection that does not exist.

    Neither is new — `db.commit()` raised the same `IntegrityError` before the varset
    self-join check added a `flush()` — but the flush sat OUTSIDE the `try`, so the
    one place with somewhere to catch it did not.
    """

    @staticmethod
    def _integrity(sqlstate):
        from sqlalchemy.exc import IntegrityError

        orig = Exception("constraint violated")
        orig.sqlstate = sqlstate
        return IntegrityError("INSERT ...", {}, orig)

    def test_a_duplicate_name_is_a_409(self):
        from terrapod.api.routers.tfe_v2 import _workspace_integrity_error

        exc = _workspace_integrity_error(self._integrity("23505"), "prod-net")
        assert exc.status_code == 409
        assert "prod-net" in exc.detail

    def test_an_unknown_referenced_id_is_a_422(self):
        from terrapod.api.routers.tfe_v2 import _workspace_integrity_error

        exc = _workspace_integrity_error(self._integrity("23503"), "prod-net")
        assert exc.status_code == 422
        assert "vcs-connection-id" in exc.detail

    def test_an_unexpected_integrity_error_stays_a_500(self):
        """Guessing a 4xx would hide a server-side bug behind a message blaming the
        caller."""
        from terrapod.api.routers.tfe_v2 import _workspace_integrity_error

        exc = _workspace_integrity_error(self._integrity("23502"), "prod-net")
        assert exc.status_code == 500

    def test_a_driver_without_sqlstate_stays_a_500(self):
        from sqlalchemy.exc import IntegrityError

        from terrapod.api.routers.tfe_v2 import _workspace_integrity_error

        exc = _workspace_integrity_error(
            IntegrityError("INSERT ...", {}, Exception("no sqlstate")), "prod-net"
        )
        assert exc.status_code == 500

    def test_the_constraint_name_is_not_echoed_back(self):
        from terrapod.api.routers.tfe_v2 import _workspace_integrity_error

        for state in ("23505", "23503", "23502"):
            exc = _workspace_integrity_error(self._integrity(state), "prod-net")
            assert "constraint violated" not in str(exc.detail)

    def test_the_flush_is_inside_the_try_on_both_write_paths(self):
        """The defect was positional, so the guard has to be too: a `flush()` sitting
        above its `try` cannot be caught however good the handler is."""
        import inspect
        import re

        from terrapod.api.routers import tfe_v2

        src = inspect.getsource(tfe_v2)
        # Every `await db.flush()` that is followed by `refuse_varset_growth` must be
        # preceded by a `try:` at a lower-or-equal indent with nothing but comments
        # between them.
        offenders = []
        for m in re.finditer(r"\n([ \t]*)await db\.flush\(\)", src):
            indent, start = m.group(1), m.start()
            before = src[:start].rstrip().splitlines()
            # walk back over comments to the first real statement
            j = len(before) - 1
            while j >= 0 and before[j].strip().startswith("#"):
                j -= 1
            if j >= 0 and before[j].strip() != "try:":
                offenders.append(before[j].strip()[:60] + f"  (indent {len(indent)})")
        assert not offenders, (
            "a db.flush() is not the first statement in a try:, so an IntegrityError "
            "from it escapes as a 500:\n  " + "\n  ".join(offenders)
        )


class TestTheRoutesTranslateAConstraintViolationNotJustTheHelper:
    """`TestAWorkspaceWriteThatViolatesAConstraintIsNotA500` above calls
    `_workspace_integrity_error` directly with a hand-built exception, so it pins the
    helper's mapping and nothing about whether any route reaches it. Deleting the
    `except IntegrityError` block from either workspace path, or neutering the unique
    branch in the state-version path, left every one of those tests green.

    The positional gate covers the other half of the defect — that the `flush()` is
    inside the `try` — and cannot see whether an `except IntegrityError` exists at all.
    These drive the routes.
    """

    @staticmethod
    def _integrity(sqlstate):
        from sqlalchemy.exc import IntegrityError

        orig = Exception("duplicate key value violates unique constraint")
        orig.sqlstate = sqlstate
        return IntegrityError("INSERT ...", {}, orig)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_racing_duplicate_name_on_create_is_409(self, *_mocks):
        """The pre-insert SELECT finds nothing — two creates racing — and the flush is
        where the database first disagrees."""
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.flush = AsyncMock(side_effect=self._integrity("23505"))
        mock_db.rollback = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": {"name": "raced"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 409, resp.text
        assert "raced" in resp.text
        mock_db.rollback.assert_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_unknown_referenced_id_on_create_is_422(self, *_mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.flush = AsyncMock(side_effect=self._integrity("23503"))
        mock_db.rollback = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": {"name": "bad-fk"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_unexpected_integrity_error_on_create_stays_500(self, *_mocks):
        """Guessing a 4xx for an unexpected SQLSTATE would hide a server-side bug
        behind a message blaming the caller."""
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.flush = AsyncMock(side_effect=self._integrity("23502"))
        mock_db.rollback = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/organizations/default/workspaces",
                json={"data": {"type": "workspaces", "attributes": {"name": "odd"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 500, resp.text
        # And the driver's own text is not echoed to the caller.
        assert "unique constraint" not in resp.text


# ── ansible-version (#2010) ─────────────────────────────────────────────


class TestSlackDefaultsOnTheWorkspaceRoutes:
    """The two-level resolution as the API presents it (#2885, #2865).

    Driven through the ROUTE rather than the validator, deliberately: a test that
    calls `validate_slack_channel` by hand passes with the route still inlining
    its own `.strip()[:128]`, which is exactly how #2924 survived.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_read_reports_the_own_value_and_the_inherited_one_separately(
        self, mock_resolve, *mocks
    ):
        """`slack-channel` stays the workspace's OWN value -- empty reads back
        empty, never filled in -- so a client writing a read straight back cannot
        pin an inheriting workspace to today's default. The resolved channel is a
        separate, read-only attribute."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="slack-ws")
        ws.slack_channel = ""
        ws.slack_triggers = None
        ws.slack_enabled = True
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run = MagicMock()
        no_run.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run, _no_inert_vars()]

        with patch.object(settings.slack, "default_channel", "#fleet"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.get(
                    "/api/v2/organizations/default/workspaces/slack-ws", headers=_AUTH
                )

        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        assert attrs["slack-channel"] == ""
        assert attrs["effective-slack-channel"] == "#fleet"
        assert attrs["slack-channel-source"] == "default"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_the_source_tells_a_silenced_workspace_from_one_with_no_default(
        self, mock_resolve, *mocks
    ):
        """The reason the attribute exists: an empty effective channel is three
        situations needing three different fixes."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="slack-ws")
        ws.slack_channel = "#own"
        ws.slack_triggers = None
        ws.slack_enabled = False
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run = MagicMock()
        no_run.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run, _no_inert_vars()]

        with patch.object(settings.slack, "default_channel", "#fleet"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.get(
                    "/api/v2/organizations/default/workspaces/slack-ws", headers=_AUTH
                )

        attrs = resp.json()["data"]["attributes"]
        assert attrs["slack-channel-source"] == "disabled"
        assert attrs["effective-slack-channel"] == ""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_refuses_a_channel_with_whitespace_through_the_route(
        self, mock_resolve, _mock_publish, *mocks
    ):
        """#2924 at the CALL SITE, not at the validator. A test that calls
        `validate_slack_channel` by hand passes with the route still inlining its
        own `.strip()[:128]` -- which is how this survived: a configured " #ops "
        planned as itself, applied, read back "#ops", and failed every apply with
        a provider-inconsistency error naming no cause an operator could act on."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="slack-ws")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"slack-channel": " #ops "}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "whitespace" in resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_refuses_an_unknown_trigger_through_the_route(
        self, mock_resolve, _mock_publish, *mocks
    ):
        """A trigger outside the vocabulary could never fire, so accepting it
        would silently drop the event it was meant to announce."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="slack-ws")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"slack-triggers": ["run:nope"]}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "unknown trigger" in resp.text


class TestAnsibleVersionOnTheWorkspaceRoutes:
    """The attribute's contract on create, read and update.

    It follows `engine-version` throughout: an omitted attribute takes the
    deployment default, an explicit empty string is the "inherit at run time"
    value, and a pre-release answers to `binary_cache.allow_prerelease`.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_read_returns_the_workspaces_own_value(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="ansible-ws", ansible_version="2.19.3")
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/v2/organizations/default/workspaces/ansible-ws", headers=_AUTH)

        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["ansible-version"] == "2.19.3"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_read_does_not_substitute_the_default_for_an_empty_one(
        self, mock_resolve, *mocks
    ):
        """An empty value reads back empty, not filled in.

        A client that wrote a read straight back would otherwise pin every
        inheriting workspace to whatever the default happened to be at read
        time -- the same reason `oidc_audiences` reconciles only the keys a
        practitioner declared. This is the case that catches it: with a concrete
        version stored, substitution and no substitution look identical.
        """

        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="inherit-ws", ansible_version="")
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        with patch("terrapod.api.routers.tfe_v2.DEFAULT_ANSIBLE_LINE", "2.20"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.get(
                    "/api/v2/organizations/default/workspaces/inherit-ws", headers=_AUTH
                )

        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["ansible-version"] == ""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_without_the_attribute_takes_the_deployment_default(
        self, _mock_publish, *mocks
    ):

        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()

        with patch("terrapod.api.routers.tfe_v2.DEFAULT_ANSIBLE_LINE", "2.20"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/v2/organizations/default/workspaces",
                    json={"data": {"attributes": {"name": "ws-a"}}},
                    headers=_AUTH,
                )

        assert resp.status_code == 201
        assert resp.json()["data"]["attributes"]["ansible-version"] == "2.20"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_with_a_prerelease_is_422_under_a_ga_only_policy(
        self, _mock_publish, *mocks
    ):
        from terrapod.config import settings

        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()

        with patch.object(settings.registry.binary_cache, "allow_prerelease", "none"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/v2/organizations/default/workspaces",
                    json={"data": {"attributes": {"name": "ws-b", "ansible-version": "2.21.5rc1"}}},
                    headers=_AUTH,
                )

        assert resp.status_code == 422
        assert "allow_prerelease" in resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_with_an_explicit_empty_string_means_inherit(self, _mock_publish, *mocks):
        """Empty is a value, not an absence -- it must NOT be replaced by the
        default, or there would be no way to say "follow the deployment"."""

        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()

        with patch("terrapod.api.routers.tfe_v2.DEFAULT_ANSIBLE_LINE", "2.20"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/v2/organizations/default/workspaces",
                    json={"data": {"attributes": {"name": "ws-d", "ansible-version": ""}}},
                    headers=_AUTH,
                )

        assert resp.status_code == 201
        assert resp.json()["data"]["attributes"]["ansible-version"] == ""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_sets_it(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(ansible_version="2.19.3")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"ansible-version": "2.21.5"}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.ansible_version == "2.21.5", (
            "the attribute was accepted with a 2xx but changed nothing"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_without_the_attribute_leaves_it_alone(self, mock_resolve, *mocks):
        """A PATCH is partial: touching another field must not reset this one."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(ansible_version="2.19.3")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v2/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-apply": True}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200
        assert ws.ansible_version == "2.19.3"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_update_to_a_prerelease_is_422_under_a_ga_only_policy(self, mock_resolve, *mocks):
        from terrapod.config import settings

        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(ansible_version="2.19.3")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)

        with patch.object(settings.registry.binary_cache, "allow_prerelease", "none"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(
                    f"/api/v2/workspaces/ws-{ws.id}",
                    json={"data": {"attributes": {"ansible-version": "2.21.5rc1"}}},
                    headers=_AUTH,
                )

        assert resp.status_code == 422
        assert ws.ansible_version == "2.19.3", "the refused value was written anyway"


class TestTheConfigureAttributesOnTheWorkspaceRoutes:
    """The six Ansible roots and run defaults, as REQUESTS (#1929).

    Driven through the routes rather than by calling the parsers, because the
    defect these exist to catch is a route that does not read the attribute at
    all: the six were in `workspace_bulk._FIELD_MAP` and absent from create and
    PATCH, so a client could send `config-directory` and have it silently
    ignored. A test that hands a value to the validator cannot see that.

    Reads use the native prefix. The six are popped from the TFE surface, which
    is deliberate and follows `pulumi-bind-plan`: the write path is shared, the
    representation is gated on the door.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_stores_all_six(self, _mock_publish, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()

        added: list = []
        mock_db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={
                    "data": {
                        "attributes": {
                            "name": "cfg-ws",
                            "config-directory": "ansible",
                            "inventory-paths": ["inventory/production", "inventory/extra"],
                            "default-playbook": "site.yml",
                            "default-limit": "web:!web-09",
                        }
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        ws = next(w for w in added if getattr(w, "name", None) == "cfg-ws")
        assert ws.config_directory == "ansible"
        assert ws.inventory_paths == ["inventory/production", "inventory/extra"]
        assert ws.default_playbook == "site.yml"
        # Stored byte for byte: `--limit` is ansible's own syntax and `!` is
        # meaningful in it, so nothing here may rewrite the pattern.
        assert ws.default_limit == "web:!web-09"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_without_them_leaves_no_configure_operation(self, _mock_publish, *mocks):
        """Absent means NULL, not `""`.

        The two are different: NULL is "this workspace has no configure
        operation", `""` is "the configure root is the top of the repository".
        A create that defaulted to `""` would give every workspace in the
        deployment an Ansible root it never asked for.
        """
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        added: list = []
        mock_db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={"data": {"attributes": {"name": "plain-ws"}}},
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        ws = next(w for w in added if getattr(w, "name", None) == "plain-ws")
        assert ws.config_directory == ""
        # The declaration's defaults are the compatibility story (#1966).
        assert ws.plan_apply_enabled is True
        assert ws.configure_enabled is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_accepts_an_explicit_empty_config_directory(self, _mock_publish, *mocks):
        """`""` is the repository root, and must survive as itself."""
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        added: list = []
        mock_db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={"data": {"attributes": {"name": "root-ws", "config-directory": ""}}},
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        ws = next(w for w in added if getattr(w, "name", None) == "root-ws")
        assert ws.config_directory == "", "an explicit empty root was not stored"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_native_read_returns_all_six(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="cfg-ws")
        ws.config_directory = "ansible"
        ws.inventory_paths = ["inventory/production"]
        ws.default_playbook = "site.yml"
        ws.default_limit = "web"
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v1/workspaces/ws-{ws.id}", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        a = resp.json()["data"]["attributes"]
        assert a["config-directory"] == "ansible"
        assert a["inventory-paths"] == ["inventory/production"]
        assert a["default-playbook"] == "site.yml"
        assert a["default-limit"] == "web"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_config_directory_has_no_null_state_on_the_wire(self, mock_resolve, *mocks):
        """`config-directory` is a path, and a path is never null (#1966).

        It used to serialise `None` to mean "no configure operation". That made
        one field answer two questions; the question is now
        `configure-enabled`, and a workspace that has not declared a configure
        operation still has an ordinary `config-directory` of `""` — the
        configuration version's root, which is where it would run if it were
        enabled. A client writing a read straight back therefore cannot change
        anything, which is the property the three-state shape was protecting
        and gets more cheaply this way.
        """
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="plain-ws")
        ws.config_directory = ""
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v1/workspaces/ws-{ws.id}", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["config-directory"] == ""
        assert attrs["configure-enabled"] is False
        assert attrs["plan-apply-enabled"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_the_tfe_surface_does_not_carry_them(self, mock_resolve, *mocks):
        """Native-only, popped on the frozen surface — like `pulumi-bind-plan`."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="cfg-ws")
        ws.config_directory = "ansible"
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        a = resp.json()["data"]["attributes"]
        for key in (
            "config-directory",
            "inventory-paths",
            "default-playbook",
            "default-limit",
            "hard-limit",
            # Which run button is primary (#2479). `terraform` and `tofu` have
            # no run button, so it could only ever be noise on this wire -- and
            # a provider reading a workspace back from here would see a value
            # it had just written come back absent.
            "default-run-kind",
        ):
            assert key not in a, f"{key} reached the TFE-compatible wire"


class TestAutoApplyIsCompatibilityOnlyOnTheWire:
    """`auto-apply` goes the OPPOSITE way to every other surface split (#2503).

    It is the only attribute kept on `/api/tfe/v2` and popped from the NATIVE
    wire, because it is not a setting: it is a boolean projection of
    `auto-apply-mode`, and `go-tfe` plus the `terraform`/`tofu` cloud backend
    read it by name. Offering both spellings natively is what let a caller
    contradict itself in the first place.

    Nothing else can see this. The attribute-contract gate AST-reads the
    serialiser's dict literal, which still carries the key -- deliberately, so
    the compatibility surface stays frozen -- so the pop is invisible to it.
    Both directions are asserted, because the careless fix for either is to
    pop it on neither door or on both.
    """

    @staticmethod
    def _app_for(ws):
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run_result = MagicMock()
        no_run_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [ws_result, no_run_result, _no_inert_vars()]
        return app

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_the_tfe_surface_derives_it_from_the_mode(self, mock_resolve, *mocks):
        """All four modes in one test rather than parametrized: the patch stack
        above takes the positional slots, so a parametrized argument cannot be
        named without enumerating every mock."""
        mock_resolve.return_value = caps_for_level("read")
        for mode, expected in (
            ("never", False),
            ("always", True),
            # A conditional mode still auto-applies, so the projection is true
            # for it -- which is what the boolean has always meant.
            ("create", True),
            ("create_update", True),
        ):
            ws = _mock_workspace(name="aa-ws", auto_apply_mode=mode)
            async with AsyncClient(
                transport=ASGITransport(app=self._app_for(ws)), base_url=_BASE
            ) as c:
                resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)
            assert resp.status_code == 200, resp.text
            a = resp.json()["data"]["attributes"]
            assert a["auto-apply"] is expected, mode
            assert a["auto-apply-mode"] == mode

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_the_native_surface_carries_the_mode_alone(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="aa-native", auto_apply_mode="create")
        async with AsyncClient(transport=ASGITransport(app=self._app_for(ws)), base_url=_BASE) as c:
            resp = await c.get(f"/api/v1/workspaces/ws-{ws.id}", headers=_AUTH)
        assert resp.status_code == 200, resp.text
        a = resp.json()["data"]["attributes"]
        assert a["auto-apply-mode"] == "create"
        assert "auto-apply" not in a, "the superseded projection reached the native wire"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_two_term_hard_limit_is_refused(self, mock_resolve, _pub, *mocks):
        """The ceiling's one constraint, through the ROUTE (#2451).

        Driven as a request rather than by calling the validator, because the
        defect this guards is the route not consulting it -- a test that calls
        `validate_hard_limit` directly passes with the PATCH branch deleted.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="cfg-ws")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"hard-limit": "canary:prod"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "at most one" in detail
        assert "'canary'" in detail and "'prod'" in detail

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_an_exclusion_shaped_hard_limit_is_accepted(self, mock_resolve, _pub, *mocks):
        """ "No run may touch production" is the most valuable ceiling there is.

        Paired with the refusal above deliberately: a route that refused every
        pattern carrying a separator would pass that test and break this one,
        and `!prod` is exactly the shape a too-strict rule would lose.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="cfg-ws")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"hard-limit": "all:!prod"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert ws.hard_limit == "all:!prod"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_sets_one_root_and_leaves_the_others_alone(
        self, mock_resolve, _mock_publish, *mocks
    ):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="cfg-ws")
        ws.config_directory = "ansible"
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"default-playbook": "deploy.yml"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert ws.default_playbook == "deploy.yml"
        assert ws.config_directory == "ansible", "an untouched attribute was rewritten"

        # A null is now a type error rather than a clear (#1966): the field is
        # a path and there is nothing to clear it to. Refused with a 422 naming
        # the field, not silently coerced to `""` — a server that rewrote a
        # submitted value would make a provider's plan disagree with its result.
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"config-directory": None}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "config-directory" in resp.json()["detail"]
        assert ws.config_directory == "ansible", "a refused PATCH still mutated the row"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @pytest.mark.parametrize(
        "attrs,because",
        [
            ({"config-directory": "/ansible"}, "a leading slash is refused, not stripped"),
            ({"config-directory": "ansible/"}, "a trailing slash is refused, not stripped"),
            ({"config-directory": "../etc"}, "traversal"),
            ({"config-directory": 7}, "a non-string answers 422, not 500"),
            ({"inventory-paths": "inventory"}, "a bare string is not a list"),
            ({"inventory-paths": [1]}, "entries must be strings"),
            ({"inventory-paths": ["../x"]}, "traversal in an entry"),
            ({"default-playbook": 7}, "a non-string answers 422, not 500"),
        ],
    )
    async def test_a_bad_value_is_422_not_500(
        self,
        _mock_publish,
        _mock_init_db,
        _mock_init_redis,
        _mock_init_storage,
        attrs,
        because,
    ):
        """A 500 here would be a DataError at commit, which is the shape these
        validators exist to replace.

        The slash cases are the interesting ones: the value is **refused**
        rather than normalised, because a server that silently rewrites what a
        provider sent makes the plan disagree with the result.
        """
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={"data": {"attributes": {"name": "bad-ws", **attrs}}},
                headers=_AUTH,
            )

        assert resp.status_code == 422, f"{because}: got {resp.status_code} {resp.text[:200]}"


class TestThePlaybookAllowListOnTheWorkspaceRoutes:
    """`playbooks` as REQUESTS, not as validator calls (#2527).

    Driven through the routes for the reason the class above gives: the defect
    this guards is a route that does not read the attribute at all, and a test
    that hands a value to `reconcile_playbooks` passes with the create or PATCH
    branch deleted. Both branches are exercised, because they are separate code
    and the PATCH one has the harder job -- it judges the MERGE of what was
    sent with what is stored.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_stores_a_consistent_pair(self, _pub, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        added: list = []
        mock_db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={
                    "data": {
                        "attributes": {
                            "name": "pb-ws",
                            "configure-enabled": True,
                            "config-directory": "ansible",
                            "default-playbook": "release.yml",
                            "playbooks": ["release.yml", "ops/drain-node.yml"],
                        }
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        ws = added[0]
        # Byte for byte and in the order sent: nothing trimmed, nothing sorted.
        assert ws.playbooks == ["release.yml", "ops/drain-node.yml"]
        assert resp.json()["data"]["attributes"]["playbooks"] == [
            "release.yml",
            "ops/drain-node.yml",
        ]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_refuses_a_default_outside_the_list(self, _pub, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        mock_db.add = MagicMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={
                    "data": {
                        "attributes": {
                            "name": "pb-ws",
                            "default-playbook": "other.yml",
                            "playbooks": ["release.yml"],
                        }
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "'other.yml'" in detail and "'release.yml'" in detail
        mock_db.add.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_judges_the_merge_not_the_payload(self, mock_resolve, _pub, *mocks):
        """The half a payload-only check cannot do.

        A caller sending ONLY `playbooks` has not said what the default is, so
        the rule is about the row the write produces. A route that validated
        the payload alone would accept a list the stored default is outside of
        and leave the workspace unable to run its own Configure button.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="pb-ws")
        ws.default_playbook = "release.yml"
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"playbooks": ["other.yml"]}}},
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        assert "'release.yml'" in resp.json()["detail"]
        assert ws.playbooks == [], "the refused list was written anyway"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_takes_both_halves_in_one_payload(self, mock_resolve, _pub, *mocks):
        """Moving the default INTO the new list, in one request.

        The ordering matters and is easy to get wrong: reconciling before
        `default-playbook` has been applied would judge the pair against the
        OLD default and refuse a payload that is internally consistent.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="pb-ws")
        ws.default_playbook = "release.yml"
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={
                    "data": {
                        "attributes": {
                            "default-playbook": "other.yml",
                            "playbooks": ["other.yml"],
                        }
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        assert ws.playbooks == ["other.yml"]
        assert ws.default_playbook == "other.yml"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_patch_that_mentions_neither_is_not_refused(self, mock_resolve, _pub, *mocks):
        """The lagging-client half (`reconcile_default_run_kind`'s lesson).

        A workspace whose stored pair would be REFUSED if re-validated must
        still accept a PATCH of something else: a client whose schema predates
        `playbooks` cannot clear a field it has never heard of, and a permanent
        422 on every write is how one came to be wedged before.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="pb-ws")
        ws.playbooks = ["release.yml"]
        ws.default_playbook = ""  # the pair a re-validation would reject
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"default-limit": "canary"}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        assert ws.playbooks == ["release.yml"], "an untouched list was rewritten"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_an_empty_list_clears_the_restriction(self, mock_resolve, _pub, *mocks):
        """Opening a workspace back up, with no default to point at.

        The direction a rule written as "a list needs a default" gets wrong:
        clearing the list must not be refused for the absence it creates.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="pb-ws")
        ws.playbooks = ["release.yml"]
        ws.default_playbook = "release.yml"
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"playbooks": []}}},
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        assert ws.playbooks == []

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_it_is_popped_from_the_compatibility_surface(self, mock_resolve, *mocks):
        """Native-only, like the six roots beside it.

        `terraform` and `tofu` have no configure operation, so the list could
        only ever be noise on that wire -- and a provider reading a workspace
        back through the compatibility route would see a value it had just
        written come back absent.

        Both doors in one test, deliberately: the property is the DIFFERENCE
        between them, and a test that only ever opens one passes whichever way
        the pop is written.
        """
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace(name="pb-ws")
        ws.playbooks = ["release.yml"]
        app, mock_db = _make_app(_user(roles=["admin"]))
        ws_result = MagicMock()
        ws_result.scalar_one_or_none.return_value = ws
        no_run = MagicMock()
        no_run.scalar_one_or_none.return_value = None

        # Re-armed between the two requests rather than given six results: the
        # read path issues the same three queries each time, and a single
        # `return_value` would hand the latest-run query the workspace row.
        def arm():
            mock_db.execute.side_effect = [ws_result, no_run, _no_inert_vars()]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            arm()
            native = await c.get(f"/api/v1/workspaces/ws-{ws.id}", headers=_AUTH)
            arm()
            tfe = await c.get(f"/api/v2/workspaces/ws-{ws.id}", headers=_AUTH)

        assert native.status_code == 200, native.text
        assert tfe.status_code == 200, tfe.text
        assert native.json()["data"]["attributes"]["playbooks"] == ["release.yml"]
        assert "playbooks" not in tfe.json()["data"]["attributes"]


class TestAWorkspaceMustHaveAtLeastOneOperation:
    """The one state two independent booleans permit and nobody wants (#1966).

    An enum could not express it, which is the trade that came with choosing
    booleans -- so the refusal is the price of the shape, not an afterthought.
    It is refused rather than stored because a workspace that can do nothing
    would push a "nothing to do" branch into the dispatcher, the reconciler,
    autodiscovery materialisation and every UI surface, to represent a state
    whose only honest meaning is "I did not mean to do that". `locked` already
    expresses "park this workspace", reversibly.

    Driven through the ROUTE in every case, never by calling the validator.
    That is the distinction that matters here: `validate_operations` has its own
    unit tests, and they all pass with the call site deleted -- which is exactly
    how a 422 guard ships as a 500. The mutation to run against this class is
    removing the `_422(workspace_settings.validate_operations, ...)` call from
    `create_workspace` or from the PATCH handler.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_refuses_both_false(self, _mock_publish, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        added: list = []
        mock_db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={
                    "data": {
                        "attributes": {
                            "name": "inert-ws",
                            "plan-apply-enabled": False,
                            "configure-enabled": False,
                        }
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "plan-apply-enabled" in detail and "configure-enabled" in detail, (
            f"the refusal must name both fields so the caller knows which to set: {detail}"
        )
        assert not added, "a refused create still added a row"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_accepts_configure_only(self, _mock_publish, *mocks):
        """Configure-only is a first-class workspace, not a degenerate one.

        The whole point of two booleans rather than "configure is a thing you
        add to a plan/apply workspace": the work Ansible owns -- day-2
        patching, cert rotation, ordered restarts -- often has no apply at all.
        """
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, None)
        mock_db.refresh = AsyncMock()
        added: list = []
        mock_db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/workspaces",
                json={
                    "data": {
                        "attributes": {
                            "name": "configure-only",
                            "plan-apply-enabled": False,
                            "configure-enabled": True,
                            "config-directory": "ansible",
                        }
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        ws = next(w for w in added if getattr(w, "name", None) == "configure-only")
        assert ws.plan_apply_enabled is False
        assert ws.configure_enabled is True
        assert ws.config_directory == "ansible"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_patch_judges_the_merge_not_the_payload(
        self, mock_resolve, _mock_publish, *mocks
    ):
        """The property that cannot be checked from the request body alone.

        Sending `plan-apply-enabled: false` ALONE is legitimate on a workspace
        that already has configure on, and fatal on one that does not. Both
        requests are byte-identical, so a check over `attrs` would have to
        accept both -- which is the shape of the #316 trap seen from the other
        side.
        """
        mock_resolve.return_value = caps_for_level("admin")

        # (a) the workspace already has configure on -> turning plan/apply off is fine.
        ws = _mock_workspace(name="has-configure")
        ws.plan_apply_enabled = True
        ws.configure_enabled = True
        ws.helm_enabled = False
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"plan-apply-enabled": False}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert ws.plan_apply_enabled is False

        # (b) the identical request on a plan/apply-only workspace -> 422.
        ws2 = _mock_workspace(name="plan-only")
        ws2.plan_apply_enabled = True
        ws2.configure_enabled = False
        ws2.helm_enabled = False
        app2, mock_db2 = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db2, ws2)
        mock_db2.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app2), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws2.id}",
                json={"data": {"attributes": {"plan-apply-enabled": False}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, (
            "the same payload that is legitimate on a configure-capable workspace "
            "must be refused on one that would be left inert"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for")
    async def test_a_stringified_boolean_is_refused_not_coerced(
        self, mock_resolve, _mock_publish, *mocks
    ):
        """`bool("false")` is True (#1301), so a JSON string must not sail through.

        Worth its own test on these two specifically: a caller who typed
        `"false"` for `plan-apply-enabled` and got the opposite would have
        plan/apply left ON while believing they had turned it off.
        """
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(name="cfg-ws")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"configure-enabled": "false"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "configure-enabled" in resp.json()["detail"]


_EU = {"eu-west": StorageLocationConfig(backend=StorageBackend.S3, s3=S3Config(bucket="eu-bucket"))}


def _stored(added):
    return next(w for w in added if getattr(w, "name", None) == "loc-ws")


class TestStorageLocationOnTheWorkspaceRoutes:
    """`storage-location`: null means `default`, and it is fixed at creation."""

    @pytest.fixture(autouse=True)
    def _wiring(self):
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock),
            patch("terrapod.api.routers.tfe_v2.resolve_workspace_capabilities_for") as resolve,
        ):
            resolve.return_value = caps_for_level("admin")
            yield resolve

    def _app(self):
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()
        added: list = []
        mock_db.add = added.append
        return app, added

    async def _create(self, app, attributes):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            return await c.post(
                "/api/v1/workspaces",
                json={"data": {"attributes": {"name": "loc-ws", **attributes}}},
                headers=_AUTH,
            )

    async def _patch(self, ws, value, prefix="/api/v1"):
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            return await c.patch(
                f"{prefix}/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"storage-location": value}}},
                headers=_AUTH,
            )

    @pytest.mark.parametrize("prefix", ["/api/tfe/v2", "/api/v2", "/api/terrapod/v1"])
    async def test_every_surface_refuses_a_change(self, prefix):
        ws = _mock_workspace(storage_location="eu-west")
        with patch.object(settings.storage, "locations", _EU):
            resp = await self._patch(ws, None, prefix)
        assert resp.status_code == 422, resp.text
        assert ws.storage_location == "eu-west"

    async def test_create_without_it_stores_null_and_reads_null(self):
        app, added = self._app()
        resp = await self._create(app, {})
        assert resp.status_code == 201, resp.text
        assert _stored(added).storage_location is None
        assert resp.json()["data"]["attributes"]["storage-location"] is None

    async def test_create_with_null_stores_null(self):
        app, added = self._app()
        resp = await self._create(app, {"storage-location": None})
        assert resp.status_code == 201, resp.text
        assert _stored(added).storage_location is None
        assert resp.json()["data"]["attributes"]["storage-location"] is None

    async def test_create_with_the_literal_default_is_422(self):
        """It used to store NULL, so the response read `null` for a value the
        client sent -- the provider-inconsistency trap (#2621). Refused at the
        boundary instead, with a message saying what to send."""
        app, added = self._app()
        resp = await self._create(app, {"storage-location": "default"})
        assert resp.status_code == 422, resp.text
        assert "omit the attribute or send null" in resp.json()["detail"]
        assert not added

    async def test_create_with_a_configured_location_stores_it(self):
        app, added = self._app()
        with patch.object(settings.storage, "locations", _EU):
            resp = await self._create(app, {"storage-location": "eu-west"})
        assert resp.status_code == 201, resp.text
        assert _stored(added).storage_location == "eu-west"
        assert resp.json()["data"]["attributes"]["storage-location"] == "eu-west"

    @pytest.mark.parametrize("raw", ["nowhere", "", "EU-WEST", 7, ["eu-west"]])
    async def test_create_with_an_unconfigured_name_is_422(self, raw):
        app, added = self._app()
        with patch.object(settings.storage, "locations", _EU):
            resp = await self._create(app, {"storage-location": raw})
        assert resp.status_code == 422, resp.text
        assert "storage-location" in resp.json()["detail"]
        assert not [w for w in added if getattr(w, "name", None) == "loc-ws"]

    async def test_patch_to_a_different_value_is_422_and_changes_nothing(self):
        ws = _mock_workspace(storage_location=None)
        with patch.object(settings.storage, "locations", _EU):
            resp = await self._patch(ws, "eu-west")
        assert resp.status_code == 422, resp.text
        assert (
            resp.json()["detail"]
            == "storage-location cannot be changed after the workspace is created"
        )
        assert ws.storage_location is None

    async def test_patch_that_clears_a_location_is_422(self):
        ws = _mock_workspace(storage_location="eu-west")
        with patch.object(settings.storage, "locations", _EU):
            resp = await self._patch(ws, None)
        assert resp.status_code == 422, resp.text
        assert ws.storage_location == "eu-west"

    @pytest.mark.parametrize(
        ("current", "sent"),
        [(None, None), (None, "default"), ("eu-west", "eu-west")],
    )
    async def test_patch_with_the_same_value_is_accepted(self, current, sent):
        ws = _mock_workspace(storage_location=current)
        with patch.object(settings.storage, "locations", _EU):
            resp = await self._patch(ws, sent)
        assert resp.status_code == 200, resp.text
        assert ws.storage_location == current

    async def test_patch_that_does_not_mention_it_leaves_it_alone(self):
        ws = _mock_workspace(storage_location="eu-west")
        app, mock_db = _make_app(_user(roles=["admin"]))
        _by_entity(mock_db, ws)
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/v1/workspaces/ws-{ws.id}",
                json={"data": {"attributes": {"auto-apply": True}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert ws.storage_location == "eu-west"

    async def test_native_reads_it_and_the_tfe_surface_does_not(self, _wiring):
        _wiring.return_value = caps_for_level("read")
        ws = _mock_workspace(name="loc-read", storage_location="eu-west")
        app, mock_db = _make_app(_user(roles=["admin"]))

        async def _get(path):
            ws_result = MagicMock()
            ws_result.scalar_one_or_none.return_value = ws
            no_run = MagicMock()
            no_run.scalar_one_or_none.return_value = None
            mock_db.execute.side_effect = [ws_result, no_run, _no_inert_vars()]
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                return await c.get(path, headers=_AUTH)

        native = await _get(f"/api/v1/workspaces/ws-{ws.id}")
        tfe = await _get(f"/api/tfe/v2/workspaces/ws-{ws.id}")
        assert native.status_code == tfe.status_code == 200
        assert native.json()["data"]["attributes"]["storage-location"] == "eu-west"
        assert "storage-location" not in tfe.json()["data"]["attributes"]
