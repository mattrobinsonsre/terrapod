"""Tests for role and role assignment CRUD endpoints (admin-only)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import (
    AuthenticatedUser,
    get_current_user,
    require_admin,
    require_admin_or_audit,
)
from terrapod.auth.capabilities import expand_preset
from terrapod.db.session import get_db

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}


def _user(email="admin@example.com", roles=None):
    return AuthenticatedUser(
        email=email,
        display_name="Admin",
        roles=roles or ["admin", "everyone"],
        provider_name="local",
        auth_method="session",
    )


def _session_store_mock():
    """A Redis mock the session-revocation path can walk without blowing up.

    `smembers` has to return a real empty set: a bare `AsyncMock` hands back a
    truthy `MagicMock`, which passes the "any sessions?" guard and then fails on
    iteration — a crash that says nothing about the route. These tests are about
    the route's status code, not about session handling; the sessions themselves
    are covered in tests/api/test_role_change_propagation.py against a Redis fake
    that actually stores things.
    """
    redis = AsyncMock()
    redis.smembers.return_value = set()
    return redis


def _mock_role(name="dev-team", ws_perm="read", reg_perm="read", catalog_perm="none"):
    role = MagicMock()
    role.name = name
    role.description = "A custom role"
    role.allow_labels = {"env": ["dev"]}
    role.allow_names = []
    role.deny_labels = {}
    role.deny_names = []
    # Real bool, not an unset MagicMock attr, or the response fails to
    # serialise — the same reason `capabilities` is set below.
    role.allow_all = False
    role.workspace_permission = ws_perm
    role.pool_permission = "read"
    role.registry_permission = reg_perm
    role.catalog_permission = catalog_perm
    # Capabilities are expanded from the levels (#585); set a real list so the
    # mock serialises (an unset MagicMock attr isn't JSON-serialisable).
    role.capabilities = expand_preset(
        workspace_permission=ws_perm,
        pool_permission="read",
        registry_permission=reg_perm,
        catalog_permission=catalog_perm,
    )
    role.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    role.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    return role


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    # Override admin/audit dependencies based on user's roles
    if "admin" in (user.roles or []):
        app.dependency_overrides[require_admin] = lambda: user
        app.dependency_overrides[require_admin_or_audit] = lambda: user
    elif "audit" in (user.roles or []):
        app.dependency_overrides[require_admin_or_audit] = lambda: user

    if mock_db is None:
        mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


# ── List Roles ─────────────────────────────────────────────────────────


class TestListRoles:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_list_includes_builtins_and_custom(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        custom_role = _mock_role("custom-role")
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [custom_role]
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        names = [r["name"] for r in data]
        # Built-in roles
        assert "admin" in names
        assert "audit" in names
        assert "everyone" in names
        # Custom role
        assert "custom-role" in names
        # Built-ins are marked
        admin_entry = next(r for r in data if r["name"] == "admin")
        assert admin_entry["attributes"]["built-in"] is True
        custom_entry = next(r for r in data if r["name"] == "custom-role")
        assert custom_entry["attributes"]["built-in"] is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_list_emits_pagination_meta(self, *mocks):
        # #862 Stage 2: /roles now emits meta.pagination. The list is the 3
        # built-ins concatenated with the DB rows, and paginate() slices the
        # COMBINED list — so total-count is builtins + custom.
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [
            _mock_role("c1"),
            _mock_role("c2"),
        ]
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles", headers=_AUTH)
        assert resp.status_code == 200
        body = resp.json()
        # 3 built-ins (admin/audit/everyone) + 2 custom = 5
        assert body["meta"]["pagination"]["total-count"] == 5
        assert len(body["data"]) == 5  # absent params → full list

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_list_honours_page_size(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [
            _mock_role("c1"),
            _mock_role("c2"),
        ]
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles?page[size]=2", headers=_AUTH)
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["data"]) == 2  # one page of the combined list
        assert body["meta"]["pagination"] == {
            "current-page": 1,
            "page-size": 2,
            "total-count": 5,
            "total-pages": 3,
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_list_includes_pool_permission(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        role = _mock_role("pool-role")
        # The pool level is derived from the stored capabilities (#585): build a
        # role whose capabilities include the pool-write preset.
        role.capabilities = expand_preset(
            workspace_permission="read",
            pool_permission="write",
            registry_permission="read",
            catalog_permission="none",
        )
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [role]
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        custom_entry = next(r for r in data if r["name"] == "pool-role")
        assert custom_entry["attributes"]["pool-permission"] == "write"
        # Built-in admin should have pool-permission: admin
        admin_entry = next(r for r in data if r["name"] == "admin")
        assert admin_entry["attributes"]["pool-permission"] == "admin"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_audit_can_list(self, *mocks):
        user = _user(roles=["audit"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles", headers=_AUTH)
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_non_admin_non_audit_returns_403(self, *mocks):
        user = _user(roles=["everyone"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles", headers=_AUTH)
        assert resp.status_code == 403


# ── Create Role ────────────────────────────────────────────────────────


class TestCreateRole:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_custom_role(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        # No existing role
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "new-role",
                        "attributes": {
                            "description": "A new role",
                            "workspace-permission": "write",
                            "allow-labels": {"env": ["dev"]},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_concurrent_duplicate_returns_409_not_500(self, *mocks):
        """The pre-check then INSERT races under multiple replicas; the loser
        hits the unique constraint. The global IntegrityError handler maps that
        to 409, not a 500."""
        from sqlalchemy.exc import IntegrityError

        user = _user(roles=["admin"])
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None  # pre-check sees no row
        mock_db.execute.return_value = mock_result
        mock_db.commit = AsyncMock(side_effect=IntegrityError("dup", {}, Exception()))
        app, _ = _make_app(user, mock_db=mock_db)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={"data": {"name": "racy", "attributes": {"workspace-permission": "read"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 409

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_builtin_name_rejected(self, *mocks):
        user = _user(roles=["admin"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "admin",
                        "attributes": {"workspace-permission": "admin"},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "built-in" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_duplicate_rejected(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = _mock_role("existing")
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "existing",
                        "attributes": {"workspace-permission": "read"},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "already exists" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_invalid_permission_rejected(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "bad-role",
                        "attributes": {"workspace-permission": "superadmin"},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_with_pool_permission(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "pool-admin-role",
                        "attributes": {
                            "workspace-permission": "read",
                            "pool-permission": "admin",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_invalid_pool_permission_rejected(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "bad-pool",
                        "attributes": {
                            "workspace-permission": "read",
                            "pool-permission": "superadmin",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_with_registry_permission(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "registry-publish-role",
                        "attributes": {
                            "workspace-permission": "read",
                            "registry-permission": "write",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        assert resp.json()["data"]["attributes"]["registry-permission"] == "write"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_invalid_registry_permission_rejected(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "bad-registry",
                        "attributes": {
                            "workspace-permission": "read",
                            "registry-permission": "superadmin",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_with_catalog_permission(self, *mocks):
        """A custom role can carry catalog-permission so non-admins can be
        granted catalog use (the v0.42.0 axis was ungrantable via any consumer)."""
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "catalog-user-role",
                        "attributes": {
                            "workspace-permission": "read",
                            "catalog-permission": "use",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        assert resp.json()["data"]["attributes"]["catalog-permission"] == "use"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_invalid_catalog_permission_rejected(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "bad-catalog",
                        "attributes": {
                            "workspace-permission": "read",
                            "catalog-permission": "superuse",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_defaults_catalog_permission_to_none(self, *mocks):
        """Omitting catalog-permission defaults to 'none' (opt-in, no floor)."""
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "no-catalog-role",
                        "attributes": {"workspace-permission": "read"},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        assert resp.json()["data"]["attributes"]["catalog-permission"] == "none"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_list_includes_registry_permission(self, *mocks):
        user = _user(roles=["admin"])
        app, mock_db = _make_app(user)
        role = _mock_role("reg-role", reg_perm="write")
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [role]
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        custom_entry = next(r for r in data if r["name"] == "reg-role")
        assert custom_entry["attributes"]["registry-permission"] == "write"
        # Built-in admin should have registry-permission: admin
        admin_entry = next(r for r in data if r["name"] == "admin")
        assert admin_entry["attributes"]["registry-permission"] == "admin"
        # Built-in audit/everyone get registry read
        audit_entry = next(r for r in data if r["name"] == "audit")
        assert audit_entry["attributes"]["registry-permission"] == "read"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_requires_admin(self, *mocks):
        user = _user(roles=["audit"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "x",
                        "attributes": {"workspace-permission": "read"},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 403


# ── Show Role ──────────────────────────────────────────────────────────


class TestShowRole:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_builtin_role(self, *mocks):
        app, _ = _make_app(_user(roles=["admin"]))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/admin", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["built-in"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_custom_role(self, *mocks):
        role = _mock_role("my-role", ws_perm="write")
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/my-role", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["workspace-permission"] == "write"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_role_includes_pool_permission(self, *mocks):
        role = _mock_role("pool-role")
        # The pool level is derived from the stored capabilities (#585): build a
        # role whose capabilities include the pool-write preset.
        role.capabilities = expand_preset(
            workspace_permission="read",
            pool_permission="write",
            registry_permission="read",
            catalog_permission="none",
        )
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/pool-role", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["pool-permission"] == "write"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_builtin_admin_has_pool_permission_admin(self, *mocks):
        app, _ = _make_app(_user(roles=["admin"]))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/admin", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["pool-permission"] == "admin"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_builtin_everyone_has_pool_permission_read(self, *mocks):
        app, _ = _make_app(_user(roles=["admin"]))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/everyone", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["pool-permission"] == "read"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_not_found(self, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/nope", headers=_AUTH)
        assert resp.status_code == 404


# ── Update Role ────────────────────────────────────────────────────────


class TestUpdateRole:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_builtin_rejected(self, *mocks):
        app, _ = _make_app(_user(roles=["admin"]))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/terrapod/v1/roles/admin",
                json={"data": {"attributes": {"description": "hacked"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "built-in" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_custom_role(self, *mocks):
        role = _mock_role("my-role")
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/terrapod/v1/roles/my-role",
                json={"data": {"attributes": {"workspace-permission": "write"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200


# ── Delete Role ────────────────────────────────────────────────────────


class TestDeleteRole:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_delete_builtin_rejected(self, *mocks):
        app, _ = _make_app(_user(roles=["admin"]))

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete("/api/terrapod/v1/roles/everyone", headers=_AUTH)
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_delete_custom_role(self, *mocks):
        role = _mock_role("temp-role")
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete("/api/terrapod/v1/roles/temp-role", headers=_AUTH)
        assert resp.status_code == 204

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_delete_not_found(self, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete("/api/terrapod/v1/roles/nope", headers=_AUTH)
        assert resp.status_code == 404


# ── Role Assignments ──────────────────────────────────────────────────


class TestRoleAssignments:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_list_assignments(self, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        # Return empty for both queries (platform + custom)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/role-assignments", headers=_AUTH)
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    # Both modules the route reaches Redis through, because each binds
    # `get_redis_client` at import. Patching `terrapod.redis.client` alone stopped
    # working when the route started carrying role changes to live sessions
    # (GHSA-pwrq-j4cv-w7qg) — the lookup no longer goes through that name.
    @patch("terrapod.services.role_change_propagation.get_redis_client")
    @patch("terrapod.auth.sessions.get_redis_client")
    async def test_set_assignments_admin(self, mock_sessions_redis, mock_prop_redis, *mocks):
        mock_redis = _session_store_mock()
        mock_sessions_redis.return_value = mock_redis
        mock_prop_redis.return_value = mock_redis

        app, mock_db = _make_app(_user(roles=["admin"]))
        # Mock: existing assignments empty, role validation pass
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_result.scalar_one_or_none.return_value = None  # will be called multiple times
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.put(
                "/api/terrapod/v1/role-assignments",
                json={
                    "data": {
                        "attributes": {
                            "provider-name": "local",
                            "email": "user@test.com",
                            "roles": ["admin"],
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.role_change_propagation.get_redis_client")
    @patch("terrapod.auth.sessions.get_redis_client")
    async def test_a_put_that_omits_subject_keeps_the_existing_pin(
        self, mock_sessions_redis, mock_prop_redis, *mocks
    ):
        """An update that does not mention `subject` must not un-pin the grant.

        The write deletes and recreates every row for `(provider, email)`, so reading an
        absent `subject` as None silently removed the pin and collapsed `subject_matches`
        to `subject IS NULL` -- anyone who could authenticate as the address at that
        provider then inherited the role, which is exactly what the pin prevents
        (GHSA-3m8x-ff8g-7x8c). The admin UI sends no `subject`, because it shows the pin
        read-only, so every routine role edit through it removed the pin.

        Driven through the real route rather than the handler, deliberately: asserting on
        a helper passes with the fix reverted, because the defect is in what the route
        reads off the request body.
        """
        mock_redis = _session_store_mock()
        mock_sessions_redis.return_value = mock_redis
        mock_prop_redis.return_value = mock_redis

        app, mock_db = _make_app(_user(roles=["admin"]))

        pinned = MagicMock()
        pinned.role_name = "deployer"
        pinned.subject = "idp-subject-abc"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [pinned]
        mock_result.scalar_one_or_none.return_value = MagicMock(name="deployer")
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.put(
                "/api/terrapod/v1/role-assignments",
                json={
                    "data": {
                        "attributes": {
                            "provider-name": "github",
                            "email": "ci@test.com",
                            "roles": ["deployer"],
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200

        recreated = [c.args[0] for c in mock_db.add.call_args_list]
        assert recreated, "the route recreated no assignment rows"
        subjects = {getattr(r, "subject", None) for r in recreated}
        assert subjects == {"idp-subject-abc"}, (
            f"the pin was not preserved across the delete-and-recreate: {subjects}"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.role_change_propagation.get_redis_client")
    @patch("terrapod.auth.sessions.get_redis_client")
    async def test_an_explicit_null_subject_clears_the_pin(
        self, mock_sessions_redis, mock_prop_redis, *mocks
    ):
        """Supplied wins, so clearing stays possible -- absent-means-keep is not a trap.

        The other direction of the same rule: if absent meant keep and nothing cleared,
        a pin would be unremovable through the API, which is the #316 shape (a stored
        value that makes its own row uneditable).
        """
        mock_redis = _session_store_mock()
        mock_sessions_redis.return_value = mock_redis
        mock_prop_redis.return_value = mock_redis

        app, mock_db = _make_app(_user(roles=["admin"]))

        pinned = MagicMock()
        pinned.role_name = "deployer"
        pinned.subject = "idp-subject-abc"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [pinned]
        mock_result.scalar_one_or_none.return_value = MagicMock(name="deployer")
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.put(
                "/api/terrapod/v1/role-assignments",
                json={
                    "data": {
                        "attributes": {
                            "provider-name": "github",
                            "email": "ci@test.com",
                            "roles": ["deployer"],
                            "subject": None,
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200

        recreated = [c.args[0] for c in mock_db.add.call_args_list]
        assert recreated, "the route recreated no assignment rows"
        assert {getattr(r, "subject", "sentinel") for r in recreated} == {None}

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.role_change_propagation.get_redis_client")
    @patch("terrapod.auth.sessions.get_redis_client")
    async def test_the_pin_is_kept_on_a_PLATFORM_role_too(
        self, mock_sessions_redis, mock_prop_redis, *mocks
    ):
        """The same property, on the OTHER of the route's two write paths.

        `is_platform_role` is `admin`/`audit` only, so a test using a custom role
        never enters the `PlatformRoleAssignment` branch at all. Measured: with the
        platform loop's `existing_subject = pra.subject` replaced by `pass`, all 52
        tests in this file still passed -- so the half of the GHSA-3m8x-ff8g-7x8c
        fix that protects `admin` was covered by nothing.

        That is the half most worth covering. An identity holding only `admin` or
        `audit` has rows in `platform_role_assignments` and NONE in
        `role_assignments`, so for that identity the custom loop never runs and the
        platform capture is the only thing preserving the pin. `admin` bypasses RBAC
        entirely, which makes it the role an operator is likeliest to pin and the
        worst one to silently un-pin.

        The two queries are answered SEPARATELY here, via `side_effect`. The sibling
        tests set one `return_value`, so both the platform and the custom query
        return the same pinned row and the assertion cannot tell which loop captured
        it -- one fixture answering two different questions identically.
        """
        mock_redis = _session_store_mock()
        mock_sessions_redis.return_value = mock_redis
        mock_prop_redis.return_value = mock_redis

        app, mock_db = _make_app(_user(roles=["admin"]))

        platform_pinned = MagicMock()
        platform_pinned.role_name = "admin"
        platform_pinned.subject = "idp-subject-platform"

        platform_result = MagicMock()
        platform_result.scalars.return_value.all.return_value = [platform_pinned]
        platform_result.scalar_one_or_none.return_value = None

        # The custom query finds nothing: this identity has no custom roles, which
        # is the shape that makes the platform loop the only capture path.
        empty = MagicMock()
        empty.scalars.return_value.all.return_value = []
        empty.scalar_one_or_none.return_value = None

        mock_db.execute.side_effect = [platform_result, empty, empty, empty, empty, empty]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.put(
                "/api/terrapod/v1/role-assignments",
                json={
                    "data": {
                        "attributes": {
                            "provider-name": "github",
                            "email": "ci@test.com",
                            "roles": ["admin"],
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text

        recreated = [c.args[0] for c in mock_db.add.call_args_list]
        assert recreated, "the route recreated no assignment rows"
        subjects = {getattr(r, "subject", None) for r in recreated}
        assert subjects == {"idp-subject-platform"}, (
            f"the platform-role pin was not preserved across the recreate: {subjects}"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.role_change_propagation.get_redis_client")
    @patch("terrapod.auth.sessions.get_redis_client")
    async def test_an_empty_string_subject_clears_the_pin(
        self, mock_sessions_redis, mock_prop_redis, *mocks
    ):
        """`""` is the documented escape hatch for a client that cannot send JSON
        `null` -- an HTML form posting an empty field, which is exactly the
        admin-UI-shaped caller this fix concerns.

        Untested until now: with the `isinstance(subject, str) and not subject`
        branch disabled, all 52 tests passed. It matters because `subject_matches`
        special-cases `IS NULL` only, so a stored `""` is a pin to the empty string
        that no real `sub` claim ever equals -- the grant stops working rather than
        becoming unpinned. Fail-closed, and still wrong.
        """
        mock_redis = _session_store_mock()
        mock_sessions_redis.return_value = mock_redis
        mock_prop_redis.return_value = mock_redis

        app, mock_db = _make_app(_user(roles=["admin"]))

        pinned = MagicMock()
        pinned.role_name = "deployer"
        pinned.subject = "idp-subject-abc"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [pinned]
        mock_result.scalar_one_or_none.return_value = MagicMock(name="deployer")
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.put(
                "/api/terrapod/v1/role-assignments",
                json={
                    "data": {
                        "attributes": {
                            "provider-name": "github",
                            "email": "ci@test.com",
                            "roles": ["deployer"],
                            "subject": "",
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text

        recreated = [c.args[0] for c in mock_db.add.call_args_list]
        assert recreated, "the route recreated no assignment rows"
        subjects = {getattr(r, "subject", "sentinel") for r in recreated}
        assert subjects == {None}, (
            f'an empty-string subject must clear the pin, not store "": {subjects}'
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_set_assignments_non_admin_returns_403(self, *mocks):
        user = _user(roles=["everyone"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.put(
                "/api/terrapod/v1/role-assignments",
                json={
                    "data": {
                        "attributes": {
                            "email": "user@test.com",
                            "roles": ["admin"],
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.role_change_propagation.get_redis_client")
    @patch("terrapod.auth.sessions.get_redis_client")
    async def test_delete_assignment(self, mock_sessions_redis, mock_prop_redis, *mocks):
        mock_redis = _session_store_mock()
        mock_sessions_redis.return_value = mock_redis
        mock_prop_redis.return_value = mock_redis

        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_pra = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_pra
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(
                "/api/terrapod/v1/role-assignments/local/user@test.com/admin",
                headers=_AUTH,
            )
        assert resp.status_code == 204

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_delete_assignment_not_found(self, *mocks):
        app, mock_db = _make_app(_user(roles=["admin"]))
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(
                "/api/terrapod/v1/role-assignments/local/nobody@test.com/admin",
                headers=_AUTH,
            )
        assert resp.status_code == 404


class TestCapabilityAuthoring:
    """Direct capability authoring on roles (#585)."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_with_granular_capabilities(self, *mocks):
        from terrapod.auth import capabilities as cap

        granular = [cap.RUN_READ, cap.RUN_PLAN, cap.VAR_READ, cap.VAR_WRITE]
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={"data": {"name": "granular", "attributes": {"capabilities": granular}}},
                headers=_AUTH,
            )
        assert resp.status_code == 201
        attrs = resp.json()["data"]["attributes"]
        # Round-trips as the stored truth; the level field is the derived summary
        # ("custom" — this set matches no preset).
        assert set(attrs["capabilities"]) == set(granular)
        assert attrs["workspace-permission"] == "custom"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_rejects_ungrantable_capability(self, *mocks):
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = result
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles",
                json={
                    "data": {
                        "name": "bad",
                        # platform:* is not grantable — informational only, by decision.
                        "attributes": {"capabilities": ["workspace:read", "platform:role-admin"]},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "platform:role-admin" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_with_capabilities_replaces(self, *mocks):
        from terrapod.auth import capabilities as cap

        role = _mock_role(name="dev-team", ws_perm="read")
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        new_caps = [cap.RUN_READ, cap.VAR_READ, cap.VAR_WRITE]
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/terrapod/v1/roles/dev-team",
                json={"data": {"attributes": {"capabilities": new_caps}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert set(resp.json()["data"]["attributes"]["capabilities"]) == set(new_caps)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_level_edit_reexpands_stored_caps(self, *mocks):
        from terrapod.auth import capabilities as cap

        # A migrated/cap-authored role whose stored caps are for "read"; editing
        # the level to "admin" must take effect (the levels re-expand into the
        # persisted capability set).
        role = _mock_role(name="dev-team", ws_perm="read")
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/terrapod/v1/roles/dev-team",
                json={"data": {"attributes": {"workspace-permission": "admin"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        assert attrs["workspace-permission"] == "admin"
        # The effective caps now reflect admin (a delete cap the old "read" lacked).
        assert cap.WORKSPACE_DELETE in attrs["capabilities"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_partial_level_edit_preserves_granular_caps_on_other_axes(self, *mocks):
        from terrapod.auth import capabilities as cap

        # The headline authoring behaviour: a role holding a GRANULAR workspace
        # set (plan-but-not-apply — matches no preset) gets a level edit on a
        # DIFFERENT axis (pool → admin). The pool axis must be replaced while the
        # granular workspace capabilities survive untouched.
        role = _mock_role(name="dev-team")
        role.capabilities = [cap.WORKSPACE_READ, cap.RUN_READ, cap.RUN_PLAN, cap.VAR_READ]
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/terrapod/v1/roles/dev-team",
                json={"data": {"attributes": {"pool-permission": "admin"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        caps = set(attrs["capabilities"])
        # Pool axis was replaced with the admin set.
        assert cap.POOL_MANAGE in caps
        assert attrs["pool-permission"] == "admin"
        # The granular workspace capabilities are preserved: plan yes, apply no.
        assert cap.RUN_PLAN in caps
        assert cap.RUN_APPLY not in caps
        assert cap.WORKSPACE_DELETE not in caps
        # Workspace axis stays non-preset → derived summary is "custom".
        assert attrs["workspace-permission"] == "custom"


# ── Role reach preview (#1456) ─────────────────────────────────────────


class TestRoleReachPreviewGate:
    """The router-tier contract for the preview endpoints: who may call them,
    and what a bad request gets. The reach calculation itself is exercised
    against a real database in tests/integration/test_role_reach.py — it turns
    on JSONB containment, which a mocked session cannot prove anything about.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_unsaved_preview_refuses_a_non_admin_non_audit(self, *mocks):
        user = _user(roles=["everyone"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles/preview",
                json={"data": {"attributes": {"name": "x", "allow-labels": {"env": ["prod"]}}}},
                headers=_AUTH,
            )
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_saved_preview_refuses_a_non_admin_non_audit(self, *mocks):
        user = _user(roles=["everyone"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/anything/preview", headers=_AUTH)
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_builtin_role_is_refused_before_any_query(self, *mocks):
        """422 rather than an answer: `admin` grants through the platform path
        on every workspace, so a label-reach figure for it would be true and
        misleading. Refused ahead of the DB lookup, so it holds even though
        built-ins have no row."""
        user = _user(roles=["admin"])
        app, _ = _make_app(user)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/roles/admin/preview", headers=_AUTH)
        assert resp.status_code == 422
        assert "built-in" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_audit_may_preview(self, *mocks):
        """Read-only: the result reveals nothing a role listing plus a workspace
        listing would not, so it carries the same gate as viewing roles."""
        user = _user(roles=["audit"])
        app, mock_db = _make_app(user)
        mock_db.scalar = AsyncMock(return_value=0)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/roles/preview",
                json={"data": {"attributes": {"name": "x", "allow-labels": {"env": ["prod"]}}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["granted-count"] == 0


class TestLevelsBesideAnExplicitCapabilitySet:
    """A level sent alongside `capabilities` is refused when the two disagree,
    rather than silently dropped (#2502).

    The silent drop is what the provider defect was made of: it sent the prior
    derived set back on every update, the server read that as authoring and
    stored it verbatim, and the level the practitioner had edited went nowhere --
    visible only as a plan that never converged. Refusing is what stops the same
    trap catching a hand-written call or a future SDK.

    The accepting half matters just as much and is the reason this is a
    disagreement check rather than the workspace surface's flat "not both": a
    client that reads a role back sees the derived levels in the response, so
    sending them again is the ordinary shape of a round-trip and contradicts
    nothing.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_refuses_a_level_that_disagrees(self, *mocks):
        role = _mock_role(name="dev-team", ws_perm="read")
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        read_caps = expand_preset(
            workspace_permission="read",
            pool_permission="read",
            registry_permission="read",
            catalog_permission="none",
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/v1/roles/dev-team",
                json={
                    "data": {
                        "attributes": {
                            "capabilities": read_caps,
                            "workspace-permission": "write",
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        # Both halves are named, so the caller can see WHICH of the two they
        # have to drop. An error naming only the field would leave them
        # guessing which value the server believed.
        assert "workspace-permission" in detail
        assert "write" in detail
        assert "read" in detail

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_accepts_a_level_that_agrees(self, *mocks):
        """The round-trip the provider actually performs for an authored set.

        Refusing the mere presence of a level -- the shape the workspace surface
        uses for `auto-apply` -- would 422 every capability-authored role the
        provider manages, because it sends the derived summary back with the set.
        """
        role = _mock_role(name="dev-team", ws_perm="read")
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        write_caps = expand_preset(
            workspace_permission="write",
            pool_permission="read",
            registry_permission="read",
            catalog_permission="none",
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/v1/roles/dev-team",
                json={
                    "data": {
                        "attributes": {
                            "capabilities": write_caps,
                            "workspace-permission": "write",
                            "pool-permission": "read",
                            "registry-permission": "read",
                            "catalog-permission": "none",
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert set(resp.json()["data"]["attributes"]["capabilities"]) == set(write_caps)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_accepts_custom_against_a_non_preset_set(self, *mocks):
        """`custom` is not a level the server can expand, so it is not a valid
        level INPUT -- but it is exactly what a non-preset set summarises to, so
        a client round-tripping one sends it back.

        This is why the comparison is against the derived summary rather than
        through `_level`: routing it through the valid-level check would refuse a
        request whose two halves agree perfectly.
        """
        from terrapod.auth import capabilities as cap

        role = _mock_role(name="dev-team", ws_perm="read")
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = role
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        granular = [cap.WORKSPACE_READ, cap.RUN_READ, cap.RUN_PLAN, cap.VAR_READ]
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                "/api/v1/roles/dev-team",
                json={
                    "data": {
                        "attributes": {
                            "capabilities": granular,
                            "workspace-permission": "custom",
                        }
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 200
        attrs = resp.json()["data"]["attributes"]
        assert attrs["workspace-permission"] == "custom"
        assert set(attrs["capabilities"]) == set(granular)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_refuses_a_level_that_disagrees(self, *mocks):
        """Create drops the levels the same way update did, so it is refused the
        same way -- one producer, so the two cannot disagree about it."""
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        read_caps = expand_preset(
            workspace_permission="read",
            pool_permission="read",
            registry_permission="read",
            catalog_permission="none",
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/roles",
                json={
                    "data": {
                        "name": "mismatch",
                        "attributes": {
                            "capabilities": read_caps,
                            "registry-permission": "admin",
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "registry-permission" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_accepts_an_EMPTY_level_beside_capabilities(self, *mocks):
        """An empty level is not an authored one, so there is nothing to disagree with.

        This is the case the refusal above could not tell apart, and it is the
        only value a PROVIDER create produces. `workspace_permission` is
        Optional+Computed with no default, so on a create the planned value is
        unknown and the framework renders an unknown as `""`; go-terrapod then
        sent `workspace-permission` unconditionally -- the one level of four
        with no guard. So the wire body was `{"capabilities": [...],
        "workspace-permission": ""}`, `""` disagreed with every derived summary,
        and every capability-authored create answered 422 -- including the shape
        `provider/examples/resources/terrapod_role/main.tf` ships and
        `docs/rbac.md` documents.

        The SDK no longer sends it. This pins the server half, which is what
        makes any OTHER client's empty level mean what it says.

        `None` is covered too: a JSON `null` is the same statement.
        """
        read_caps = expand_preset(
            workspace_permission="read",
            pool_permission="read",
            registry_permission="read",
            catalog_permission="none",
        )
        for unauthored in ("", None):
            app, mock_db = _make_app(_user())
            result = MagicMock()
            result.scalar_one_or_none.return_value = None
            mock_db.execute.return_value = result
            mock_db.refresh = AsyncMock()
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/v1/roles",
                    json={
                        "data": {
                            "name": f"unauthored-{unauthored!r}",
                            "attributes": {
                                "capabilities": read_caps,
                                "workspace-permission": unauthored,
                            },
                        }
                    },
                    headers=_AUTH,
                )
            assert resp.status_code != 422, (
                f"an unauthored level ({unauthored!r}) was refused: {resp.json().get('detail')}"
            )
