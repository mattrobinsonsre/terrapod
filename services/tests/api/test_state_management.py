"""Tests for state management endpoints (delete, rollback, upload)."""

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.auth.capabilities import caps_for_level
from terrapod.db.models import StateVersion
from terrapod.db.session import get_db

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}


def _user(email="test@example.com", roles=None):
    return AuthenticatedUser(
        email=email,
        display_name="Test",
        roles=roles or ["everyone"],
        provider_name="local",
        auth_method="session",
    )


def _mock_workspace(ws_id=None, name="test-ws", owner_email=""):
    ws = MagicMock()
    ws.id = ws_id or uuid.uuid4()
    ws.name = name
    ws.owner_email = owner_email
    ws.labels = {}
    ws.vcs_connection_id = None
    ws.vcs_connection = None
    ws.vcs_repo_url = ""
    ws.vcs_last_polled_at = None
    ws.vcs_last_attempted_at = None
    ws.vcs_last_error = None
    ws.vcs_last_error_at = None
    return ws


def _mock_state_version(ws_id, serial=1, sv_id=None, run_id=None, created_by=None):
    sv = MagicMock(spec=StateVersion)
    sv.id = sv_id or uuid.uuid4()
    sv.workspace_id = ws_id
    sv.serial = serial
    sv.lineage = "test-lineage"
    sv.md5 = "abc123"
    sv.state_size = 100
    sv.run_id = run_id
    sv.created_by = created_by
    sv.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    return sv


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user
    if mock_db is None:
        mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


def _scalar_result(value):
    """Create a mock result object for select queries."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalar_one.return_value = value
    return result


# ── Delete State Version ─────────────────────────────────────────────


class TestDeleteStateVersion:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.routers.state_management.get_storage")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_delete_non_current_state_version(
        self,
        mock_resolve,
        mock_get_storage,
        mock_publish,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id, owner_email="test@example.com")
        sv = _mock_state_version(ws_id, serial=1)

        mock_resolve.return_value = caps_for_level("admin")

        mock_db = AsyncMock()
        # First execute: get state version
        # Second execute: get max serial
        mock_db.execute.side_effect = [
            _scalar_result(sv),
            _scalar_result(3),  # max serial is 3, sv.serial is 1 => not current
        ]
        mock_db.get.return_value = ws

        mock_storage = AsyncMock()
        mock_get_storage.return_value = mock_storage

        user = _user(email="test@example.com", roles=["admin"])
        app, _ = _make_app(user, mock_db)

        sv_id = f"sv-{sv.id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.delete(
                f"/api/terrapod/v1/state-versions/{sv_id}/manage", headers=_AUTH
            )

        assert resp.status_code == 204
        mock_db.delete.assert_called_once_with(sv)
        mock_db.commit.assert_called_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_delete_current_state_version_rejected(
        self,
        mock_resolve,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id, owner_email="test@example.com")
        sv = _mock_state_version(ws_id, serial=3)

        mock_resolve.return_value = caps_for_level("admin")

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [
            _scalar_result(sv),
            _scalar_result(3),  # max serial matches sv.serial => current
        ]
        mock_db.get.return_value = ws

        user = _user(email="test@example.com", roles=["admin"])
        app, _ = _make_app(user, mock_db)

        sv_id = f"sv-{sv.id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.delete(
                f"/api/terrapod/v1/state-versions/{sv_id}/manage", headers=_AUTH
            )

        assert resp.status_code == 409
        assert "current" in resp.json()["detail"].lower()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_delete_state_requires_admin(
        self,
        mock_resolve,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id)
        sv = _mock_state_version(ws_id, serial=1)

        mock_resolve.return_value = caps_for_level("write")  # not admin

        mock_db = AsyncMock()
        mock_db.execute.return_value = _scalar_result(sv)
        mock_db.get.return_value = ws

        user = _user(roles=["everyone"])
        app, _ = _make_app(user, mock_db)

        sv_id = f"sv-{sv.id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.delete(
                f"/api/terrapod/v1/state-versions/{sv_id}/manage", headers=_AUTH
            )

        assert resp.status_code == 403


# ── Rollback State Version ───────────────────────────────────────────


class TestRollbackStateVersion:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.metrics.STATE_VERSIONS_CREATED")
    @patch("terrapod.api.routers.tfe_v2._state_version_json")
    @patch("terrapod.api.routers.state_management.get_storage")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_rollback_creates_new_version(
        self,
        mock_resolve,
        mock_get_storage,
        mock_sv_json,
        mock_counter,
        mock_publish,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id, owner_email="test@example.com")
        sv = _mock_state_version(ws_id, serial=1)

        mock_resolve.return_value = caps_for_level("write")

        # Written the way the engine writes it: Go escapes <, > and &, and writes
        # UTF-8 as-is. Every byte but the serial must survive the rollback (#1702).
        state_bytes = (
            b'{\n  "version": 4,\n  "serial": 1,\n  "lineage": "test",\n'
            b'  "outputs": {"o": {"value": "\\u003cb\\u003e \\u0026 caf\xc3\xa9"}}\n}\n'
        )
        mock_storage = AsyncMock()
        mock_storage.get.return_value = state_bytes
        mock_get_storage.return_value = mock_storage

        mock_sv_json.return_value = {
            "data": {"id": "sv-new", "type": "state-versions", "attributes": {}}
        }

        mock_db = AsyncMock()
        # 3rd execute: the #647 discard-stale-plans hook (returns no planned runs).
        _no_runs = MagicMock()
        _no_runs.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [
            _scalar_result(sv),  # get state version
            _scalar_result(3),  # get max serial
            _no_runs,  # discard_stale_plans_for_state_change query
        ]
        mock_db.get.return_value = ws

        user = _user(email="test@example.com")
        app, _ = _make_app(user, mock_db)

        sv_id = f"sv-{sv.id}"
        with patch(
            "terrapod.services.state_index_service.record_latest_state", new_callable=AsyncMock
        ) as record:
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
                resp = await client.post(
                    f"/api/terrapod/v1/state-versions/{sv_id}/actions/rollback", headers=_AUTH
                )

        assert resp.status_code == 201
        # A rollback makes a new latest version; the break-glass index follows (#1581).
        record.assert_awaited_once()
        assert record.await_args.kwargs["serial"] == 4
        assert record.await_args.kwargs["workspace_name"] == ws.name
        mock_db.add.assert_called_once()
        mock_storage.put.assert_called_once()
        mock_counter.inc.assert_called_once()

        # #1702: the copy is stored under row serial 4 (max 3 + 1), so the file
        # inside must say 4 too -- not the 1 of the version it was copied from.
        # A mismatch makes the next apply compute a serial that already exists.
        new_sv = mock_db.add.call_args.args[0]
        stored = json.loads(mock_storage.put.call_args.args[1])
        assert new_sv.serial == 4
        assert stored["serial"] == new_sv.serial
        # Everything else about the state is carried over unchanged.
        assert stored["lineage"] == "test"
        assert stored["version"] == 4
        # The recorded md5/size describe the bytes actually stored.
        stored_bytes = mock_storage.put.call_args.args[1]
        assert new_sv.state_size == len(stored_bytes)
        import hashlib

        assert new_sv.md5 == hashlib.md5(stored_bytes).hexdigest()  # noqa: S324
        assert new_sv.sha256 == hashlib.sha256(stored_bytes).hexdigest()

        # Only the serial's digits changed. A later apply that changes nothing
        # re-uploads the engine's own bytes at this serial, and the runner treats
        # that as a no-op only if they are identical -- re-encoding the state
        # here turned it into a 409 and a diverged workspace.
        assert stored_bytes == state_bytes.replace(b'"serial": 1,', b'"serial": 4,')

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.state_management.get_storage")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_rollback_of_unparseable_state_is_a_client_error(
        self,
        mock_resolve,
        mock_get_storage,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        """The serial rewrite parses the state; garbage must not become a 500."""
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id, owner_email="test@example.com")
        sv = _mock_state_version(ws_id, serial=1)
        mock_resolve.return_value = caps_for_level("write")

        mock_storage = AsyncMock()
        mock_storage.get.return_value = b"not json"
        mock_get_storage.return_value = mock_storage

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [_scalar_result(sv), _scalar_result(3)]
        mock_db.get.return_value = ws

        app, _ = _make_app(_user(email="test@example.com"), mock_db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.post(
                f"/api/terrapod/v1/state-versions/sv-{sv.id}/actions/rollback", headers=_AUTH
            )

        assert resp.status_code == 422
        mock_db.add.assert_not_called()
        mock_storage.put.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.metrics.STATE_VERSIONS_CREATED")
    @patch("terrapod.api.routers.tfe_v2._state_version_json")
    @patch("terrapod.api.routers.state_management.get_storage")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_rollback_of_a_pulumi_deployment_is_copied_unchanged(
        self,
        mock_resolve,
        mock_get_storage,
        mock_sv_json,
        mock_counter,
        mock_publish,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        """The #1702 serial rewrite is for Terraform/OpenTofu state. A Pulumi
        deployment has no such serial, and gaining one would corrupt it."""
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id, owner_email="test@example.com")
        ws.engine = "pulumi"
        sv = _mock_state_version(ws_id, serial=1)
        mock_resolve.return_value = caps_for_level("write")

        deployment = b'{"manifest": {"version": "v3"}, "resources": []}'
        mock_storage = AsyncMock()
        mock_storage.get.return_value = deployment
        mock_get_storage.return_value = mock_storage
        mock_sv_json.return_value = {
            "data": {"id": "sv-new", "type": "state-versions", "attributes": {}}
        }

        mock_db = AsyncMock()
        _no_runs = MagicMock()
        _no_runs.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [_scalar_result(sv), _scalar_result(3), _no_runs]
        mock_db.get.return_value = ws

        app, _ = _make_app(_user(email="test@example.com"), mock_db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.post(
                f"/api/terrapod/v1/state-versions/sv-{sv.id}/actions/rollback", headers=_AUTH
            )

        assert resp.status_code == 201
        stored = json.loads(mock_storage.put.call_args.args[1])
        assert "serial" not in stored
        assert stored == json.loads(deployment)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.state_management.get_storage")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    async def test_rollback_missing_storage_returns_404(
        self,
        mock_resolve,
        mock_get_storage,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id, owner_email="test@example.com")
        sv = _mock_state_version(ws_id, serial=1)

        mock_resolve.return_value = caps_for_level("write")

        mock_storage = AsyncMock()
        mock_storage.get.side_effect = Exception("Not found")
        mock_get_storage.return_value = mock_storage

        mock_db = AsyncMock()
        mock_db.execute.return_value = _scalar_result(sv)
        mock_db.get.return_value = ws

        user = _user(email="test@example.com")
        app, _ = _make_app(user, mock_db)

        sv_id = f"sv-{sv.id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.post(
                f"/api/terrapod/v1/state-versions/{sv_id}/actions/rollback", headers=_AUTH
            )

        assert resp.status_code == 404


# ── Upload State ─────────────────────────────────────────────────────


class TestUploadState:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    @patch("terrapod.api.metrics.STATE_VERSIONS_CREATED")
    @patch("terrapod.api.routers.tfe_v2._state_version_json")
    @patch("terrapod.api.routers.state_management.get_storage")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.tfe_v2._get_workspace_by_id")
    async def test_upload_state_manual(
        self,
        mock_get_ws,
        mock_resolve,
        mock_get_storage,
        mock_sv_json,
        mock_counter,
        mock_publish,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws_id = uuid.uuid4()
        ws = _mock_workspace(ws_id=ws_id)
        mock_get_ws.return_value = ws
        mock_resolve.return_value = caps_for_level("write")

        mock_sv_json.return_value = {
            "data": {"id": "sv-new", "type": "state-versions", "attributes": {}}
        }

        mock_storage = AsyncMock()
        streamed: list[bytes] = []

        async def _consume(key, chunks, content_type=None):
            # Drain the stream while the tempfile still exists, so the test sees
            # the bytes that were actually stored.
            async for chunk in chunks:
                streamed.append(chunk)

        mock_storage.put_stream.side_effect = _consume
        mock_get_storage.return_value = mock_storage

        mock_db = AsyncMock()
        mock_db.execute.return_value = _scalar_result(5)  # max serial

        user = _user(email="test@example.com")
        app, _ = _make_app(user, mock_db)

        state_json = '{\n  "version": 4,\n  "serial": 1,\n  "lineage": "test-lineage",\n  "note": "\\u003c\\u0026"\n}\n'
        ws_id_str = f"ws-{ws_id}"
        with patch(
            "terrapod.services.state_index_service.record_latest_state", new_callable=AsyncMock
        ) as record:
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
                resp = await client.post(
                    f"/api/terrapod/v1/workspaces/{ws_id_str}/state-versions/actions/upload",
                    content=state_json,
                    headers={**_AUTH, "Content-Type": "application/json"},
                )

        assert resp.status_code == 201
        # The break-glass index names the uploaded version (#1581).
        record.assert_awaited_once()
        assert record.await_args.kwargs["serial"] == 6
        assert record.await_args.kwargs["workspace_id"] == ws.id
        mock_db.add.assert_called_once()
        # Manual state upload streams the body to a PVC tempfile, then
        # `put_stream`s it to storage — never buffers it in RAM (CLAUDE.md #14).
        mock_storage.put_stream.assert_called_once()
        mock_storage.put.assert_not_called()
        mock_counter.inc.assert_called_once()

        # #1702: the uploaded file said serial 1 but is stored under row serial 6
        # (max 5 + 1). The stored file must say 6, and the row's md5/size must
        # describe the rewritten bytes rather than the uploaded ones.
        new_sv = mock_db.add.call_args.args[0]
        stored_bytes = b"".join(streamed)
        assert new_sv.serial == 6
        assert json.loads(stored_bytes)["serial"] == 6
        assert json.loads(stored_bytes)["lineage"] == "test-lineage"
        assert new_sv.lineage == "test-lineage"
        assert new_sv.state_size == len(stored_bytes)
        import hashlib

        assert new_sv.md5 == hashlib.md5(stored_bytes).hexdigest()  # noqa: S324
        assert new_sv.sha256 == hashlib.sha256(stored_bytes).hexdigest()
        # Every byte but the serial is the operator's upload, unchanged.
        assert stored_bytes == state_json.encode().replace(b'"serial": 1,', b'"serial": 6,')

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.tfe_v2._get_workspace_by_id")
    async def test_upload_state_requires_write(
        self,
        mock_get_ws,
        mock_resolve,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws = _mock_workspace()
        mock_get_ws.return_value = ws
        mock_resolve.return_value = caps_for_level("read")  # not write

        mock_db = AsyncMock()
        user = _user(roles=["everyone"])
        app, _ = _make_app(user, mock_db)

        ws_id_str = f"ws-{ws.id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.post(
                f"/api/terrapod/v1/workspaces/{ws_id_str}/state-versions/actions/upload",
                content='{"version": 4}',
                headers={**_AUTH, "Content-Type": "application/json"},
            )

        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.state_management.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.tfe_v2._get_workspace_by_id")
    async def test_upload_invalid_json_returns_400(
        self,
        mock_get_ws,
        mock_resolve,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        ws = _mock_workspace()
        mock_get_ws.return_value = ws
        mock_resolve.return_value = caps_for_level("write")

        mock_db = AsyncMock()
        user = _user(email="test@example.com")
        app, _ = _make_app(user, mock_db)

        ws_id_str = f"ws-{ws.id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.post(
                f"/api/terrapod/v1/workspaces/{ws_id_str}/state-versions/actions/upload",
                content="not json {{{",
                headers={**_AUTH, "Content-Type": "application/json"},
            )

        assert resp.status_code == 400


# ── State Version Serializer ─────────────────────────────────────────


class TestStateVersionJson:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_state_version_includes_created_by(
        self,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        from terrapod.api.routers.tfe_v2 import _state_version_json

        sv = _mock_state_version(uuid.uuid4(), serial=1, created_by="user@example.com")
        with patch("terrapod.config.settings") as mock_settings:
            mock_settings.auth.callback_base_url = "https://test.local"
            result = _state_version_json(sv)

        assert result["data"]["attributes"]["created-by"] == "user@example.com"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_state_version_includes_run_relationship(
        self,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        from terrapod.api.routers.tfe_v2 import _state_version_json

        run_id = uuid.uuid4()
        sv = _mock_state_version(uuid.uuid4(), serial=1, run_id=run_id)
        with patch("terrapod.config.settings") as mock_settings:
            mock_settings.auth.callback_base_url = "https://test.local"
            result = _state_version_json(sv)

        assert result["data"]["relationships"]["run"]["data"]["id"] == f"run-{run_id}"
        assert result["data"]["relationships"]["run"]["data"]["type"] == "runs"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_state_version_null_run_relationship(
        self,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        from terrapod.api.routers.tfe_v2 import _state_version_json

        sv = _mock_state_version(uuid.uuid4(), serial=1, run_id=None)
        with patch("terrapod.config.settings") as mock_settings:
            mock_settings.auth.callback_base_url = "https://test.local"
            result = _state_version_json(sv)

        assert result["data"]["relationships"]["run"]["data"] is None


# ── Run Detail State Version Link ────────────────────────────────────


class TestRunDetailStateVersion:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_show_run_includes_state_version(
        self,
        mock_get_run,
        mock_resolve,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        from terrapod.api.routers.runs import _run_json

        run_id = uuid.uuid4()
        sv_id = uuid.uuid4()

        result = _run_json(
            _mock_run(run_id=run_id),
            engine="terraform",
            # Required since #1988; these assertions are about the
            # created-state-version relationship, not the status fold.
            tfe=False,
            workspace_has_vcs=False,
            state_version_id=f"sv-{sv_id}",
        )

        csv_rel = result["data"]["relationships"]["created-state-version"]
        assert csv_rel["data"]["id"] == f"sv-{sv_id}"
        assert csv_rel["data"]["type"] == "state-versions"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_run_json_null_state_version(
        self,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        from terrapod.api.routers.runs import _run_json

        result = _run_json(
            _mock_run(),
            engine="terraform",
            # Required since #1988; these assertions are about the
            # created-state-version relationship, not the status fold.
            tfe=False,
            workspace_has_vcs=False,
            state_version_id=None,
        )

        csv_rel = result["data"]["relationships"]["created-state-version"]
        assert csv_rel["data"] is None


def _mock_run(run_id=None, status="pending", ws_id=None):
    """Minimal mock run for serializer tests."""

    run = MagicMock()
    run.id = run_id or uuid.uuid4()
    run.workspace_id = ws_id or uuid.uuid4()
    run.status = status
    run.message = ""
    run.is_destroy = False
    run.auto_apply = False
    run.plan_only = False
    run.source = "tfe-api"
    run.engine_version = "1.11"
    run.error_message = ""
    run.is_drift_detection = False
    run.has_changes = None
    run.vcs_commit_sha = ""
    run.vcs_branch = ""
    run.execution_backend = "tofu"
    run.vcs_pull_request_number = None
    run.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    run.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    run.plan_started_at = None
    run.plan_finished_at = None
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
    run.resource_memory = "2Gi"
    run.ee_image = ""
    run.ee_resource_cpu = ""
    run.ee_resource_memory = ""
    run.configuration_version_id = None
    run.module_overrides = None
    return run


class TestUploadPulumiState:
    """`pulumi stack export` output uploads to a Pulumi workspace and reads back
    unchanged (#1564). Stored wrapped, every later read of the stack would find
    the wrapper where the deployment should be."""

    DEPLOYMENT = {
        "manifest": {"time": "2026-09-14T00:00:00Z", "version": "v3.262.0"},
        "resources": [{"urn": "urn:pulumi:dev::proj::pulumi:pulumi:Stack::proj-dev"}],
    }
    SIG = {"4dabf18193072939515e22adb298388d": "1b47061264138c4ac30d75fd1eb44270"}

    async def _upload(self, body: bytes):
        ws = _mock_workspace()
        ws.engine = "pulumi"
        storage = AsyncMock()
        db = AsyncMock()
        db.execute.return_value = _scalar_result(2)
        sv_json = {"data": {"id": "sv-new", "type": "state-versions", "attributes": {}}}
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock),
            patch("terrapod.api.metrics.STATE_VERSIONS_CREATED"),
            patch("terrapod.api.routers.tfe_v2._state_version_json", return_value=sv_json),
            patch("terrapod.api.routers.state_management.get_storage", return_value=storage),
            patch(
                "terrapod.api.routers.state_management.resolve_workspace_capabilities_for",
                AsyncMock(return_value=caps_for_level("write")),
            ),
            patch("terrapod.api.routers.tfe_v2._get_workspace_by_id", AsyncMock(return_value=ws)),
            patch(
                "terrapod.services.state_index_service.record_latest_state",
                new_callable=AsyncMock,
            ),
        ):
            app, _ = _make_app(_user(email="test@example.com"), db)
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
                resp = await client.post(
                    f"/api/terrapod/v1/workspaces/ws-{ws.id}/state-versions/actions/upload",
                    content=body,
                    headers={**_AUTH, "Content-Type": "application/json"},
                )
        return resp, storage, db

    async def test_an_export_is_stored_unwrapped(self):
        import hashlib

        export = json.dumps({"version": 3, "deployment": self.DEPLOYMENT}).encode()
        resp, storage, db = await self._upload(export)
        assert resp.status_code == 201, resp.text
        storage.put.assert_awaited_once()
        storage.put_stream.assert_not_called()
        stored = storage.put.await_args.args[1]
        assert json.loads(stored) == self.DEPLOYMENT
        sv = db.add.call_args.args[0]
        assert sv.serial == 3
        assert sv.state_size == len(stored) > 0
        assert sv.sha256 == hashlib.sha256(stored).hexdigest()
        assert sv.lineage == ""

    async def test_a_bare_deployment_is_accepted_too(self):
        resp, storage, _ = await self._upload(json.dumps(self.DEPLOYMENT).encode())
        assert resp.status_code == 201, resp.text
        assert json.loads(storage.put.await_args.args[1]) == self.DEPLOYMENT

    async def test_a_terraform_state_is_refused(self):
        tf = json.dumps({"version": 4, "serial": 1, "lineage": "l", "resources": []}).encode()
        resp, storage, _ = await self._upload(tf)
        assert resp.status_code == 400
        storage.put.assert_not_awaited()

    async def test_plaintext_secrets_are_refused(self):
        secret = {**self.SIG, "plaintext": '"hunter2"'}
        deployment = {**self.DEPLOYMENT, "resources": [{"outputs": {"password": secret}}]}
        export = json.dumps({"version": 3, "deployment": deployment}).encode()
        resp, storage, _ = await self._upload(export)
        assert resp.status_code == 400
        assert "plaintext secrets" in resp.json()["detail"]
        storage.put.assert_not_awaited()

    async def test_sealed_secrets_are_kept_as_they_are(self):
        secret = {**self.SIG, "ciphertext": "c2VhbGVk"}
        deployment = {**self.DEPLOYMENT, "resources": [{"outputs": {"password": secret}}]}
        resp, storage, _ = await self._upload(
            json.dumps({"version": 3, "deployment": deployment}).encode()
        )
        assert resp.status_code == 201, resp.text
        assert json.loads(storage.put.await_args.args[1]) == deployment
