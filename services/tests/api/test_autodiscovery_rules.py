"""Tests for autodiscovery rule CRUD endpoints (terrapod #283, admin-only)."""

import textwrap
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, require_admin
from terrapod.config import S3Config, StorageBackend, StorageLocationConfig, settings
from terrapod.db.session import get_db

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}


def _admin():
    return AuthenticatedUser(
        email="admin@example.com",
        display_name="Admin",
        roles=["admin"],
        provider_name="local",
        auth_method="session",
    )


def _mock_rule(
    rule_id=None,
    name="monorepo",
    repo_url="https://github.com/example/repo",
    pattern="accounts/*/**/*.tf",
    ignore_patterns=None,
):
    r = MagicMock()
    r.id = rule_id or uuid.uuid4()
    r.name = name
    r.name_template = ""
    r.vcs_connection_id = uuid.uuid4()
    r.repo_url = repo_url
    r.branch = ""
    r.pattern = pattern
    r.ignore_patterns = ignore_patterns or ["modules/**"]
    r.enabled = True
    r.execution_mode = "agent"
    r.execution_backend = "tofu"
    r.agent_pool_id = None
    # Real values, not MagicMock attributes: both are serialized (#1570), and a
    # MagicMock is not JSON-serialisable, so every response assertion in this
    # file would fail for a reason unrelated to what it tests.
    r.engine = "terraform"
    r.pulumi_bind_plan = False
    r.engine_version = "1.11"
    r.ansible_version = "2.21.5"
    r.ansible_execution_environment = ""
    # #1929's six, which `_rule_json` serialises.
    r.plan_apply_enabled = True
    r.configure_enabled = False
    r.helm_enabled = False
    # Which of them the materialised workspaces put the prominent button on
    # (#2479). Set explicitly because a MagicMock is truthy, so `_rule_json`'s
    # `rule.default_run_kind or ""` would put the mock in the response document
    # and fail to serialise -- and on the PATCH path the stored value is what an
    # unmentioned attribute falls back to, so the mock reaches the validator and
    # answers 422 on a request that never named the field.
    r.default_run_kind = ""
    # #1974's pair, serialised beside them.
    r.auto_configure_enabled = False
    r.configure_after_apply = False
    r.configure_all_hosts = False
    # #2033's pair. Set EXPLICITLY rather than left to the MagicMock,
    # because an unset attribute here is a distinct auto-mock that reaches
    # `json.dumps` and fails with "Object of type MagicMock is not JSON
    # serializable" -- naming neither the attribute nor this fixture. Do not
    # delete these as noise.
    r.dynamic_inventory_enabled = False
    r.inventory_scripts_enabled = False
    # #2592's, same reason, and to its REAL default -- `strict`, because a rule
    # written before the column materialises a workspace that verifies.
    r.ssh_host_key_policy = "strict"
    r.config_directory = ""
    r.inventory_paths = []
    r.default_playbook = ""
    r.default_limit = ""
    # And the ceiling (#2451), same reason as the pair above.
    r.hard_limit = ""
    # Templated onto the workspaces the rule materialises (#2527); `[]` is
    # the real default and means no restriction. Explicit for the reason the
    # attributes above it are: an auto-MagicMock reaches `json.dumps`.
    r.playbooks = []
    r.resource_cpu = "1"
    r.parallelism = 10
    r.configure_parallelism = None
    r.storage_location = None
    r.resource_memory = "2Gi"
    r.ee_resource_cpu = ""
    r.ee_resource_memory = ""
    # One setting (#2503), set explicitly: an unset attribute on a MagicMock is
    # a truthy mock, so a fixture that omitted it would resolve by accident.
    r.auto_apply_mode = "never"
    r.on_directory_delete = "flag"
    r.labels = {"env": "monorepo"}
    r.owner_email = "admin@example.com"
    # Templated scan / AI-summary settings (#1763), at the column defaults a
    # real rule always carries. Left as MagicMocks they reach the serialised
    # response and fail JSON encoding.
    r.security_scan_enforcement = "advisory"
    r.security_scan_engine = "checkov"
    r.security_scan_severity_threshold = "high"
    r.security_scan_skip_rules = []
    r.debug_mode = False
    r.allow_fork_pr_plans = False
    r.ai_policy_mode = "default"
    r.ai_summary_mode = "default"
    r.ai_summary_context = ""
    r.terragrunt_enabled = False
    r.terragrunt_version = "1.0"
    r.vcs_workflow = "merge_then_apply"
    r.auto_merge = False
    r.auto_merge_strategy = "merge"
    r.drift_detection_enabled = True
    r.drift_detection_interval_seconds = 86400
    r.drift_ignore_rules = []
    r.scheduled_configure_enabled = False
    r.scheduled_configure_cron = ""
    r.scheduled_configure_timezone = "UTC"
    r.plan_expiry_seconds = None
    r.slack_channel = ""
    r.slack_triggers = None
    r.slack_enabled = True
    r.created_at = datetime(2026, 5, 9, tzinfo=UTC)
    r.updated_at = datetime(2026, 5, 9, tzinfo=UTC)
    r.first_scan_at = None
    return r


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[require_admin] = lambda: user
    if mock_db is None:
        mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


def _query_result(value):
    """Wrap a value as a SQLAlchemy result-like object."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = value if isinstance(value, list) else []
    return result


# ── List ─────────────────────────────────────────────────────────────────


class TestListRules:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_returns_all_rules(self, *_mocks):
        rules = [_mock_rule(name="alpha"), _mock_rule(name="beta")]
        app, db = _make_app(_admin())
        db.execute.return_value = _query_result(rules)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get("/api/terrapod/v1/autodiscovery-rules", headers=_AUTH)
        assert resp.status_code == 200
        body = resp.json()
        assert {r["attributes"]["name"] for r in body["data"]} == {"alpha", "beta"}


# ── Create ───────────────────────────────────────────────────────────────


class TestCreateRule:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_201_with_valid_attrs(self, *_mocks):
        conn_id = uuid.uuid4()
        # validate_connection: connection exists
        # refresh after commit
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])  # _validate_connection
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "ignore-patterns": ["modules/**"],
                    "execution-mode": "agent",
                    "labels": {"env": "monorepo"},
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 201, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["name"] == "monorepo"
        assert attrs["pattern"] == "accounts/*/**/*.tf"
        assert attrs["ignore-patterns"] == ["modules/**"]
        assert attrs["execution-mode"] == "agent"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_201_with_execution_hook_templates(self, *_mocks):
        conn_id = uuid.uuid4()
        hook_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])  # _validate_connection
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "execution-hook-templates": [f"hook-{hook_id}", str(hook_id)],
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 201, resp.text
        # Both forms normalise to bare uuid stored, serialized back as hook-<uuid>.
        assert resp.json()["data"]["attributes"]["execution-hook-templates"] == [
            f"hook-{hook_id}",
            f"hook-{hook_id}",
        ]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_invalid_execution_hook_template_id(self, *_mocks):
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "execution-hook-templates": ["not-a-uuid"],
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_when_the_hard_limit_names_two_groups(self, *_mocks):
        """A rule's ceiling takes the SHARED rule, not the loose coercion (#2451).

        Its siblings go through `str(attrs[key] or "")`, which would accept a
        two-term ceiling and stamp it on every workspace the rule materialises.
        """
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "*",
                    "hard-limit": "canary:prod",
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422, resp.text
        assert "at most one" in resp.json()["detail"]

    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_when_pattern_missing(self, *_mocks):
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_reserved_label_key(self, *_mocks):
        """#316: a reserved label key on the rule is rejected at the
        source — otherwise every workspace it materialises carries the
        key and becomes uneditable via PATCH.
        """
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "labels": {"owner": "foundations", "team": "x"},
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        assert "owner" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_when_connection_does_not_exist(self, *_mocks):
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=None)  # connection missing
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_when_pattern_ends_in_slash(self, *_mocks):
        """A trailing-slash pattern can never match a file path — reject
        at create time with a clear hint instead of silently no-opping
        (issue #309)."""
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/",
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        body = resp.json()
        assert "ends in '/'" in body["detail"]
        # Hint mentions both alternatives so the user can pick.
        assert "accounts/*/*.tf" in body["detail"]
        assert "accounts/*/**" in body["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_when_ignore_pattern_ends_in_slash(self, *_mocks):
        """Same rule applies to entries in ignore-patterns."""
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "**/*.tf",
                    "ignore-patterns": ["modules/"],
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        assert "ignore-patterns" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_invalid_execution_mode(self, *_mocks):
        app, db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "**/*.tf",
                    "execution-mode": "local",  # autodiscovery is VCS-driven; only "agent" is allowed
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422


# ── Show ─────────────────────────────────────────────────────────────────


class TestShowRule:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_200_when_exists(self, *_mocks):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/autodiscovery-rules/{rule.id}", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["data"]["attributes"]["name"] == "monorepo"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_404_when_missing(self, *_mocks):
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=None)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{uuid.uuid4()}", headers=_AUTH
            )
        assert resp.status_code == 404


# ── Update ───────────────────────────────────────────────────────────────


class TestUpdateRule:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_patches_pattern_and_enabled(self, *_mocks):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {
            "data": {
                "attributes": {
                    "pattern": "envs/*/**/*.tf",
                    "enabled": False,
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert rule.pattern == "envs/*/**/*.tf"
        assert rule.enabled is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_re_enable_clears_first_scan_at(self, *_mocks):
        """Flipping enabled false → true clears first_scan_at so the next
        poll cycle re-walks the repo (handles the 'disabled for a while,
        repo grew, now re-enabling' case from issue #309).
        """
        from datetime import UTC, datetime

        rule = _mock_rule()
        rule.enabled = False
        rule.first_scan_at = datetime(2026, 1, 1, tzinfo=UTC)
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {"data": {"attributes": {"enabled": True}}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert rule.enabled is True
        assert rule.first_scan_at is None

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_no_op_enable_preserves_first_scan_at(self, *_mocks):
        """If `enabled` was already True and the PATCH sets it to True
        again, first_scan_at must NOT be reset — only the false → true
        transition triggers a re-scan."""
        from datetime import UTC, datetime

        rule = _mock_rule()
        rule.enabled = True
        scanned = datetime(2026, 1, 1, tzinfo=UTC)
        rule.first_scan_at = scanned
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {"data": {"attributes": {"enabled": True}}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert rule.first_scan_at == scanned


class TestUpdateRulePropagation:
    URL = "/api/terrapod/v1/autodiscovery-rules/{}"
    SERVICE = "terrapod.api.routers.autodiscovery_rules.propagate_rule_update"

    @staticmethod
    def _result(dry_run=False):
        from terrapod.services.rule_propagation_service import PropagationResult

        return PropagationResult(dry_run, 2, [{"id": "ws-1", "name": "a"}], [], [], 1)

    async def _patch(self, attributes, options=None, *, rule=None, result=None, headers=None):
        rule = rule or _mock_rule()
        admin = _admin()
        app, db = _make_app(admin)
        db.get = AsyncMock(return_value=rule)
        body = {"data": {"attributes": attributes}, **(options or {})}
        with patch(self.SERVICE, new_callable=AsyncMock) as service:
            service.return_value = result or self._result((options or {}).get("dry_run", False))
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(
                    self.URL.format(rule.id), json=body, headers={**_AUTH, **(headers or {})}
                )
        return resp, db, service, rule, admin

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_without_options_the_response_and_commit_are_unchanged(self, *_mocks):
        resp, db, service, _, _ = await self._patch({"pattern": "envs/*/**/*.tf"})

        assert resp.status_code == 200
        assert list(resp.json()) == ["data"]
        service.assert_not_awaited()
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_explicit_false_options_behave_like_none(self, *_mocks):
        resp, db, service, _, _ = await self._patch(
            {"pattern": "envs/*/**/*.tf"}, {"propagate": False, "dry_run": False}
        )

        assert resp.status_code == 200
        assert list(resp.json()) == ["data"]
        service.assert_not_awaited()
        db.commit.assert_awaited_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_dry_run_without_propagate_is_422_and_changes_nothing(self, *_mocks):
        rule = _mock_rule()
        resp, db, service, _, _ = await self._patch(
            {"pattern": "envs/*/**/*.tf"}, {"dry_run": True}, rule=rule
        )

        assert resp.status_code == 422
        assert "dry_run only applies with propagate" in resp.json()["detail"]
        assert rule.pattern == "accounts/*/**/*.tf"
        service.assert_not_awaited()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_non_admin_is_403_and_nothing_is_propagated_or_saved(self, *_mocks):
        from terrapod.api.dependencies import get_current_user

        rule, db = _mock_rule(), AsyncMock()
        app, _ = _make_app(_admin(), db)
        del app.dependency_overrides[require_admin]
        user = AuthenticatedUser(
            email="user@example.com",
            display_name="User",
            roles=["everyone"],
            provider_name="local",
            auth_method="session",
        )
        app.dependency_overrides[get_current_user] = lambda: user
        db.get = AsyncMock(return_value=rule)
        body = {"data": {"attributes": {"parallelism": 11}}, "propagate": True}
        with patch(self.SERVICE, new_callable=AsyncMock) as service:
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(self.URL.format(rule.id), json=body, headers=_AUTH)

        assert resp.status_code == 403
        service.assert_not_awaited()
        db.commit.assert_not_awaited()

    NON_BOOLEAN = [
        {"propagate": "true"},
        {"propagate": 1},
        {"propagate": None},
        {"propagate": True, "dry_run": "false"},
        {"propagate": True, "dry_run": 0},
    ]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_non_boolean_option_is_422(self, *_mocks):
        for options in self.NON_BOOLEAN:
            resp, db, service, _, _ = await self._patch({"pattern": "envs/*/**/*.tf"}, options)

            assert resp.status_code == 422, options
            assert "must be a boolean" in resp.json()["detail"], options
            service.assert_not_awaited()
            db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_propagate_passes_only_changed_propagated_fields_and_commits_once(self, *_mocks):
        attributes = {
            "terraform-version": "1.12",
            "parallelism": 11,
            "resource-cpu": "1",
            "pattern": "envs/*/**/*.tf",
            "enabled": False,
        }
        resp, db, service, rule, admin = await self._patch(
            attributes, {"propagate": True}, headers={"X-Request-ID": "req-abc"}
        )

        assert resp.status_code == 200
        service.assert_awaited_once_with(
            db,
            rule,
            {"engine-version": "1.11", "parallelism": 10},
            {"engine-version": "1.12", "parallelism": 11},
            admin,
            "req-abc",
            dry_run=False,
        )
        assert rule.pattern == "envs/*/**/*.tf"
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_the_auto_apply_boolean_is_passed_as_the_stored_mode(self, *_mocks):
        _, _, service, _, _ = await self._patch({"auto-apply": True}, {"propagate": True})

        args = service.await_args.args
        assert args[2] == {"auto-apply-mode": "never"}
        assert args[3] == {"auto-apply-mode": "always"}

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_the_response_carries_the_propagation_in_meta(self, *_mocks):
        resp, _, _, _, _ = await self._patch({"parallelism": 11}, {"propagate": True})

        body = resp.json()
        assert body["data"]["attributes"]["parallelism"] == 11
        assert body["meta"] == {
            "propagation": {
                "dry_run": False,
                "matched": 2,
                "would_change": [{"id": "ws-1", "name": "a"}],
                "customised": [],
                "unchanged": [],
                "skipped_lifecycle": 1,
            }
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_dry_run_rolls_back_and_never_commits(self, *_mocks):
        resp, db, service, rule, _ = await self._patch(
            {"parallelism": 11}, {"propagate": True, "dry_run": True}
        )

        assert resp.status_code == 200
        assert service.await_args.kwargs == {"dry_run": True}
        assert resp.json()["data"]["attributes"]["parallelism"] == 11
        assert resp.json()["meta"]["propagation"]["dry_run"] is True
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_refusal_rolls_back_and_never_commits(self, *_mocks):
        from fastapi import HTTPException

        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        body = {"data": {"attributes": {"parallelism": 11}}, "propagate": True}
        with patch(self.SERVICE, new_callable=AsyncMock) as service:
            service.side_effect = HTTPException(status_code=422, detail="refused: ws-b")
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(self.URL.format(rule.id), json=body, headers=_AUTH)

        assert resp.status_code == 422
        assert resp.json()["detail"] == "refused: ws-b"
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_unexpected_error_rolls_back_and_is_raised(self, *_mocks):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        body = {"data": {"attributes": {"parallelism": 11}}, "propagate": True}
        with patch(self.SERVICE, new_callable=AsyncMock) as service:
            service.side_effect = ValueError("programmer error")
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                with pytest.raises(ValueError, match="programmer error"):
                    await c.patch(self.URL.format(rule.id), json=body, headers=_AUTH)

        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_name_conflict_is_409_on_the_propagating_path(self, *_mocks):
        from sqlalchemy.exc import IntegrityError

        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.flush = AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("dup")))
        body = {"data": {"attributes": {"name": "taken"}}, "propagate": True}
        with patch(self.SERVICE, new_callable=AsyncMock) as service:
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(self.URL.format(rule.id), json=body, headers=_AUTH)

        assert resp.status_code == 409
        service.assert_not_awaited()
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_unset_spelling_change_is_not_passed_as_a_change(self, *_mocks):
        rule = _mock_rule()
        rule.ee_resource_cpu = None
        rule.var_files = None
        attributes = {"ee-resource-cpu": "", "var-files": [], "parallelism": 11}

        _, _, service, _, _ = await self._patch(attributes, {"propagate": True}, rule=rule)

        args = service.await_args.args
        assert args[2] == {"parallelism": 10}
        assert args[3] == {"parallelism": 11}

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_only_an_unset_spelling_change_passes_an_empty_change(self, *_mocks):
        rule = _mock_rule()
        rule.ee_resource_cpu = None

        _, _, service, _, _ = await self._patch(
            {"ee-resource-cpu": ""}, {"propagate": True}, rule=rule
        )

        assert service.await_args.args[2:4] == ({}, {})

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_real_change_from_unset_is_passed(self, *_mocks):
        rule = _mock_rule()
        rule.ee_resource_cpu = None

        _, _, service, _, _ = await self._patch(
            {"ee-resource-cpu": "500m"}, {"propagate": True}, rule=rule
        )

        assert service.await_args.args[2:4] == (
            {"ee-resource-cpu": None},
            {"ee-resource-cpu": "500m"},
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_request_changing_no_propagated_field_propagates_nothing(self, *_mocks):
        resp, db, service, _, _ = await self._patch(
            {"pattern": "envs/*/**/*.tf", "resource-cpu": "1"}, {"propagate": True}
        )

        assert resp.status_code == 200
        assert service.await_args.args[2:4] == ({}, {})
        db.commit.assert_awaited_once()


# ── on-directory-delete (#314) ───────────────────────────────────────────


class TestThePreviewShowsWhatTheRuleWillActuallyDo:
    """Every template default the preview invents must equal the model's.

    `POST /autodiscovery-rules/preview` builds a transient rule rather than
    persisting one, so the ORM's column defaults never run and
    `_build_transient_rule` supplies its own literals instead. Nothing made
    those agree with the model, and when they disagree the preview is a lie in
    the one direction that matters: it shows the operator workspaces that are
    not what saving the rule would produce. #2010's `ansible_version` shipped
    as `""` here against a model default of `2.21.5` -- the preview showed no
    ansible version and a real create gave every workspace one.

    Asserted over the whole kwargs list rather than for one column, because the
    next template field added will be written the same way.
    """

    def test_every_preview_default_matches_the_model(self):
        import ast
        import inspect

        from terrapod.api.routers import autodiscovery_rules as mod
        from terrapod.db.models import AutodiscoveryRule

        tree = ast.parse(textwrap.dedent(inspect.getsource(mod._build_transient_rule)))
        columns = AutodiscoveryRule.__table__.columns

        checked, mismatched = [], []
        for node in ast.walk(tree):
            # `name=fields.get("name", <default>)`
            if not (
                isinstance(node, ast.keyword)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "get"
                and isinstance(node.value.func.value, ast.Name)
                and node.value.func.value.id == "fields"
                and len(node.value.args) == 2
            ):
                continue
            key = node.value.args[0]
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                continue
            col = columns.get(key.value)
            if col is None or col.default is None or col.default.is_callable:
                continue

            # The literal is either inline or a module-level constant; both are
            # resolvable in the router's own namespace.
            supplied = eval(  # noqa: S307 - our own source, literals only
                compile(ast.Expression(node.value.args[1]), "<preview>", "eval"),
                vars(mod),
            )
            checked.append(key.value)
            if supplied != col.default.arg:
                mismatched.append(f"{key.value}: preview={supplied!r} model={col.default.arg!r}")

        # If this drops to nothing the gate has stopped reading the function
        # -- a renamed helper or a reshaped call -- and would pass silently.
        assert len(checked) >= 8, f"only inspected {checked}; is the gate still reading the source?"
        assert not mismatched, (
            "the preview would show workspaces the rule does not create: " + "; ".join(mismatched)
        )


class TestTheRuleValidatesItsAnsibleVersion:
    """A bad version is a 422 on the rule too, not a 500 (#2010).

    The template feeds every workspace the rule materialises, so a value the
    single-workspace PATCH would refuse must be refused here as well — or the
    rule becomes the way around the policy, and the workspaces it creates carry
    a version the deployment has said no to everywhere else.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_prerelease_is_422_under_a_ga_only_policy(self, *_mocks):
        from terrapod.config import settings

        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])  # _validate_connection
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        body = {
            "data": {
                "attributes": {
                    "name": "r",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://example.invalid/org/repo",
                    "pattern": "**",
                    "ansible-version": "2.21.5rc1",
                }
            }
        }
        with patch.object(settings.registry.binary_cache, "allow_prerelease", "none"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH
                )

        assert resp.status_code == 422
        assert "allow_prerelease" in resp.text
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_non_string_on_patch_is_422_not_500(self, *_mocks):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json={"data": {"attributes": {"ansible-version": 2.21}}},
                headers=_AUTH,
            )

        assert resp.status_code == 422
        db.commit.assert_not_awaited()


class TestOnDirectoryDelete:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_with_destroy_echoed_back(self, *_mocks):
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "on-directory-delete": "destroy",
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["attributes"]["on-directory-delete"] == "destroy"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_patch_to_destroy_echoed_back(self, *_mocks):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {"data": {"attributes": {"on-directory-delete": "destroy"}}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert rule.on_directory_delete == "destroy"
        assert resp.json()["data"]["attributes"]["on-directory-delete"] == "destroy"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_invalid_value_rejected_422(self, *_mocks):
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "on-directory-delete": "nuke",
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        assert "on-directory-delete" in resp.json()["detail"]


# ── Delete ───────────────────────────────────────────────────────────────


class TestDeleteRule:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_204_on_success(self, *_mocks):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.delete = AsyncMock()
        db.commit = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(f"/api/terrapod/v1/autodiscovery-rules/{rule.id}", headers=_AUTH)
        assert resp.status_code == 204
        db.delete.assert_awaited_once_with(rule)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_404_when_missing(self, *_mocks):
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=None)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(
                f"/api/terrapod/v1/autodiscovery-rules/{uuid.uuid4()}", headers=_AUTH
            )
        assert resp.status_code == 404


# ── Preview / on-demand scan (#311 / #312 / #313 / #316) ─────────────────


def _conn(provider="github"):
    """A minimal VCSConnection-shaped object for the walk helper."""
    c = MagicMock()
    c.id = uuid.uuid4()
    c.provider = provider
    c.server_url = ""
    c.token = "tok"
    return c


def _saved_rule_with_conn(provider="github"):
    rule = _mock_rule()
    rule.branch = ""  # force default-branch resolution
    rule.vcs_connection = _conn(provider)
    rule.vcs_connection_id = rule.vcs_connection.id
    return rule


class TestPreviewSavedRule:
    @patch("terrapod.services.github_service.get_repo_branch_sha", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.list_repo_tree", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.get_repo_default_branch", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.parse_repo_url")
    @patch(
        "terrapod.services.workspace_autodiscovery_service.preview_for_paths",
        new_callable=AsyncMock,
    )
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_200_returns_entries(
        self,
        _init_db,
        _init_redis,
        _init_storage,
        m_preview,
        m_parse,
        m_default_branch,
        m_tree,
        m_sha,
    ):
        rule = _saved_rule_with_conn()
        m_parse.return_value = ("example", "repo")
        m_default_branch.return_value = "main"
        m_tree.return_value = ["accounts/a/main.tf", "accounts/b/main.tf"]
        m_sha.return_value = "abc123"
        m_preview.return_value = [
            {"workspace_name": "a", "working_directory": "accounts/a", "collision": False},
            {"workspace_name": "b", "working_directory": "accounts/b", "collision": False},
        ]
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}/preview", headers=_AUTH
            )
        assert resp.status_code == 200, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["ref"] == "main"
        assert attrs["files-walked"] == 2
        assert len(attrs["entries"]) == 2

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_404_missing_rule(self, *_mocks):
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=None)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{uuid.uuid4()}/preview", headers=_AUTH
            )
        assert resp.status_code == 404


class TestPreviewUnsavedRule:
    @patch("terrapod.services.github_service.get_repo_branch_sha", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.list_repo_tree", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.get_repo_default_branch", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.parse_repo_url")
    @patch(
        "terrapod.services.workspace_autodiscovery_service.preview_for_paths",
        new_callable=AsyncMock,
    )
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_200_unsaved_body(
        self,
        _init_db,
        _init_redis,
        _init_storage,
        m_preview,
        m_parse,
        m_default_branch,
        m_tree,
        m_sha,
    ):
        m_parse.return_value = ("example", "repo")
        m_default_branch.return_value = "main"
        m_tree.return_value = ["accounts/a/main.tf"]
        m_sha.return_value = "deadbeef"
        m_preview.return_value = [
            {"workspace_name": "a", "working_directory": "accounts/a", "collision": False}
        ]
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        # _validate_connection uses db.get(VCSConnection, ...)
        db.get = AsyncMock(return_value=_conn())

        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "ignore-patterns": ["modules/**"],
                    "execution-mode": "agent",
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules/preview", json=body, headers=_AUTH
            )
        assert resp.status_code == 200, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["ref"] == "main"
        assert attrs["files-walked"] == 1
        assert len(attrs["entries"]) == 1

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_reserved_label_key(self, *_mocks):
        """#316: the unsaved-preview path must run the same reserved-key
        label guard the create path runs — fail before any repo walk."""
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "labels": {"owner": "foundations"},
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules/preview", json=body, headers=_AUTH
            )
        assert resp.status_code == 422
        assert "owner" in resp.json()["detail"]


class TestScanRule:
    @patch(
        "terrapod.services.workspace_autodiscovery_service.autodiscover_for_paths",
        new_callable=AsyncMock,
    )
    @patch("terrapod.services.github_service.get_repo_branch_sha", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.list_repo_tree", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.get_repo_default_branch", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.parse_repo_url")
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_scan_passes_head_sha_as_baseline(
        self,
        _init_db,
        _init_redis,
        _init_storage,
        m_parse,
        m_default_branch,
        m_tree,
        m_sha,
        m_autodiscover,
    ):
        """#313: /scan must seed new workspaces with the resolved HEAD
        sha so the branch poll doesn't fire a premature plan+apply."""
        rule = _saved_rule_with_conn()
        m_parse.return_value = ("example", "repo")
        m_default_branch.return_value = "main"
        m_tree.return_value = ["accounts/a/main.tf"]
        m_sha.return_value = "cafef00d"
        created_ws = MagicMock()
        created_ws.id = uuid.uuid4()
        m_autodiscover.return_value = [created_ws]
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}/scan", headers=_AUTH
            )
        assert resp.status_code == 200, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["ref"] == "main"
        assert attrs["files-walked"] == 1
        assert attrs["workspaces-created"] == 1
        assert attrs["workspace-ids"] == [f"ws-{created_ws.id}"]
        # The #313 wiring: baseline_sha == the head sha from _walk_repo_for_rule.
        m_autodiscover.assert_awaited_once()
        assert m_autodiscover.await_args.kwargs["baseline_sha"] == "cafef00d"


class TestWalkRepoErrorBranches:
    @patch("terrapod.services.github_service.list_repo_tree", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.get_repo_default_branch", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.parse_repo_url")
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_413_tree_truncated(
        self, _init_db, _init_redis, _init_storage, m_parse, m_default_branch, m_tree
    ):
        rule = _saved_rule_with_conn()
        m_parse.return_value = ("example", "repo")
        m_default_branch.return_value = "main"
        m_tree.return_value = None  # provider truncated the tree
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}/preview", headers=_AUTH
            )
        assert resp.status_code == 413
        assert "truncated" in resp.json()["detail"]

    @patch("terrapod.services.github_service.parse_repo_url")
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_bad_repo_url(self, _init_db, _init_redis, _init_storage, m_parse):
        rule = _saved_rule_with_conn()
        m_parse.return_value = None  # unparseable repo URL
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}/preview", headers=_AUTH
            )
        assert resp.status_code == 422
        assert "cannot parse repo URL" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_unknown_provider(self, *_mocks):
        rule = _saved_rule_with_conn(provider="bitbucket")
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}/preview", headers=_AUTH
            )
        assert resp.status_code == 422
        assert "unknown VCS provider" in resp.json()["detail"]

    @patch("terrapod.services.github_service.get_repo_default_branch", new_callable=AsyncMock)
    @patch("terrapod.services.github_service.parse_repo_url")
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_502_default_branch_failure(
        self, _init_db, _init_redis, _init_storage, m_parse, m_default_branch
    ):
        rule = _saved_rule_with_conn()
        m_parse.return_value = ("example", "repo")
        m_default_branch.side_effect = RuntimeError("provider down")
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}/preview", headers=_AUTH
            )
        assert resp.status_code == 502
        assert "default branch" in resp.json()["detail"]


# ── #318: run-task / notification / var-file templates ───────────────────


class TestRuleTemplates318:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_201_with_templates_echoed_back(self, *_mocks):
        """#318: a rule can carry run-task / notification / var-file
        templates; `_rule_json` round-trips them in the create response."""
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "var-files": ["common.tfvars", "env/prod.tfvars"],
                    "run-task-templates": [
                        {
                            "name": "policy-scan",
                            "url": "https://scanner.example.com/hook",
                            "stage": "pre_plan",
                            "enforcement-level": "mandatory",
                        }
                    ],
                    "notification-templates": [
                        {
                            "name": "slack-alerts",
                            "destination-type": "slack",
                            "url": "https://hooks.slack.com/x",
                            "triggers": ["run:errored"],
                        }
                    ],
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 201, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["var-files"] == ["common.tfvars", "env/prod.tfvars"]
        assert len(attrs["run-task-templates"]) == 1
        rt = attrs["run-task-templates"][0]
        assert rt["name"] == "policy-scan"
        assert rt["url"] == "https://scanner.example.com/hook"
        assert rt["stage"] == "pre_plan"
        assert rt["enforcement_level"] == "mandatory"
        assert len(attrs["notification-templates"]) == 1
        nt = attrs["notification-templates"][0]
        assert nt["name"] == "slack-alerts"
        assert nt["destination_type"] == "slack"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_invalid_run_task_template_bad_stage(self, *_mocks):
        """A run-task template with an unknown stage is rejected at rule
        create time (same `validate_run_task_specs` chokepoint as bulk)."""
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "run-task-templates": [
                        {
                            "name": "scan",
                            "url": "https://x",
                            "stage": "post_apply",
                        }
                    ],
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        assert "stage" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_invalid_notification_template_bad_destination(self, *_mocks):
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "notification-templates": [{"name": "n1", "destination-type": "smoke-signal"}],
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        assert "destination-type" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_422_reserved_label_key_still_rejected_with_templates(self, *_mocks):
        """#316 guard is unaffected by the #318 template additions — a
        reserved label key is still a 422 even when templates are present.
        """
        app, _db = _make_app(_admin())
        body = {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{uuid.uuid4()}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    "labels": {"owner": "foundations"},
                    "var-files": ["common.tfvars"],
                    "run-task-templates": [
                        {"name": "scan", "url": "https://x", "stage": "pre_plan"}
                    ],
                }
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422
        assert "owner" in resp.json()["detail"]


class TestScanAndAISummaryTemplate1763:
    """The rule templates security scanning and the AI plan summary (#1763).

    Without these, a rule covering hundreds of directories could not opt its
    workspaces into either at creation -- and with no apply-to-existing path
    either, there was no scalable way to set them at all.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_201_with_the_settings_echoed_back(self, *_mocks):
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "security-scan-enforcement": "enforced",
                    "security-scan-engine": "both",
                    "security-scan-severity-threshold": "medium",
                    "security-scan-skip-rules": ["CKV_AWS_24"],
                    "ai-summary-mode": "enabled",
                    "ai-summary-context": "payments estate",
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 201, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["security-scan-enforcement"] == "enforced"
        assert attrs["security-scan-engine"] == "both"
        assert attrs["security-scan-severity-threshold"] == "medium"
        assert attrs["security-scan-skip-rules"] == ["CKV_AWS_24"]
        assert attrs["ai-summary-mode"] == "enabled"
        assert attrs["ai-summary-context"] == "payments estate"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_bad_value_is_refused(self, *_mocks):
        """The rule shares the workspace's own rules, so it cannot template a
        value the workspace endpoint would reject."""
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "**/*.tf",
                    "ai-summary-mode": "sometimes",
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)
        assert resp.status_code == 422, resp.text
        db.commit.assert_not_awaited()


class TestApplyThenMergeCannotBeTemplatedWithAutoApply:
    """A rule TEMPLATES workspaces, so it is a fourth path that sets
    `vcs_workflow` — one the shared guard's docstring still calls "three
    paths", because #1763 added this one after it was written.

    Under `apply_then_merge` the apply runs BEFORE the PR merges; with
    auto-apply nobody confirms it either. Create, PATCH and bulk update all
    refuse that pairing on a workspace. The rule path did not, so it could
    materialise the refused state into every directory it discovered.
    """

    BASE = {
        "name": "r",
        "repo-url": "https://github.com/o/r",
        "pattern": "envs/*",
    }

    def _coerce(self, extra, *, existing=None, on_create=True):
        import uuid as _uuid

        from terrapod.api.routers import autodiscovery_rules as ar

        attrs = {**self.BASE, "vcs-connection-id": f"vcs-{_uuid.uuid4()}", **extra}
        return ar._coerce_attrs(attrs, on_create=on_create, existing=existing)

    def test_the_pairing_is_refused_at_create(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            self._coerce({"vcs-workflow": "apply_then_merge", "auto-apply": True})
        assert exc.value.status_code == 422
        assert "apply_then_merge" in str(exc.value.detail)

    @pytest.mark.parametrize(
        "extra",
        [
            {"vcs-workflow": "apply_then_merge"},
            {"auto-apply": True},
            {"vcs-workflow": "merge_then_apply", "auto-apply": True},
            {},
        ],
    )
    def test_every_legal_combination_is_still_accepted(self, extra):
        """The guard must not reject halves that are fine on their own — and
        setting both legally in ONE request has to resolve, not be rejected on
        the pre-update state."""
        assert self._coerce(extra) is not None

    def test_a_patch_is_judged_on_the_merged_state_not_the_request(self):
        """Either half can arrive alone and still complete the refused pair.

        Judging only the request body would let `auto-apply: true` slip past a
        rule whose STORED workflow is already `apply_then_merge`.
        """
        from types import SimpleNamespace

        from fastapi import HTTPException

        stored = SimpleNamespace(vcs_workflow="apply_then_merge", auto_apply_mode="never")
        with pytest.raises(HTTPException) as exc:
            self._coerce({"auto-apply": True}, existing=stored, on_create=False)
        assert exc.value.status_code == 422

        stored_other = SimpleNamespace(vcs_workflow="merge_then_apply", auto_apply_mode="always")
        with pytest.raises(HTTPException):
            self._coerce(
                {"vcs-workflow": "apply_then_merge"}, existing=stored_other, on_create=False
            )

    def test_an_unrelated_patch_on_a_clean_rule_is_untouched(self):
        from types import SimpleNamespace

        stored = SimpleNamespace(vcs_workflow="merge_then_apply", auto_apply_mode="never")
        assert self._coerce({"name": "x"}, existing=stored, on_create=False) is not None


# ── engine on a rule (#1570) ─────────────────────────────────────────────


class TestRuleEngine:
    """A rule is pinned to one engine, and engine-specific settings are refused
    rather than stored inert.

    The refusal matters more than it looks. A setting that is accepted and can
    never apply is the exact defect #1813's ledger exists to catch -- it reads
    as configured, and nothing ever happens.
    """

    async def _create(self, attrs: dict):
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        body = {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    "execution-mode": "agent",
                    **attrs,
                },
            }
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            return await c.post("/api/terrapod/v1/autodiscovery-rules", json=body, headers=_AUTH)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_rule_defaults_to_terraform(self, *_mocks):
        resp = await self._create({})
        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["attributes"]["engine"] == "terraform"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_pulumi_rule_is_accepted(self, *_mocks):
        resp = await self._create({"engine": "pulumi", "pattern": "stacks/**/Pulumi.*.yaml"})
        assert resp.status_code == 201, resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_unknown_engine_is_refused(self, *_mocks):
        resp = await self._create({"engine": "cloudformation"})
        assert resp.status_code == 422
        assert "engine must be one of" in resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bind_plan_is_refused_on_a_terraform_rule(self, *_mocks):
        """#1813's last two entries only clear because this is enforced: the
        setting becomes templatable, and meaningless combinations are refused
        rather than silently stored."""
        resp = await self._create({"pulumi-bind-plan": True})
        assert resp.status_code == 422
        assert "pulumi-bind-plan applies only to a Pulumi rule" in resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bind_plan_is_accepted_on_a_pulumi_rule(self, *_mocks):
        resp = await self._create(
            {"engine": "pulumi", "pattern": "stacks/**/Pulumi.*.yaml", "pulumi-bind-plan": True}
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["attributes"]["pulumi-bind-plan"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_scan_setting_is_refused_on_a_pulumi_rule(self, *_mocks):
        """A Pulumi run is not security-scanned at all, so templating a scan
        would record a gate that never runs."""
        resp = await self._create(
            {
                "engine": "pulumi",
                "pattern": "stacks/**/Pulumi.*.yaml",
                "security-scan-enforcement": "enforced",
            }
        )
        assert resp.status_code == 422
        assert "not security-scanned" in resp.text


class TestARuleCannotDeclareNeitherOperation:
    """The write boundary the invariant was missing (#1966).

    `validate_operations` landed at the workspace create and PATCH routes,
    which read as enforced. It was not: `find_or_autocreate_workspace` builds
    its `Workspace` directly from the rule's fields rather than through the
    create route, so a rule declaring neither operation materialised an inert
    workspace on EVERY scan -- one per matched directory, with nothing
    refusing it anywhere.

    Refusing the rule is the right boundary rather than refusing at
    materialisation: it is one 422 the operator sees while writing the rule,
    where the other would be a poller error per directory with nothing
    actionable in it.
    """

    @staticmethod
    def _body(attrs):
        return {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "pattern": "accounts/*/**/*.tf",
                    **attrs,
                },
            }
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_refuses_both_false(self, *_mocks):
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        added: list = []
        db.add = added.append

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules",
                json=self._body(
                    {
                        "vcs-connection-id": f"vcs-{conn_id}",
                        "repo-url": "https://github.com/example/repo",
                        "plan-apply-enabled": False,
                        "configure-enabled": False,
                    }
                ),
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "plan-apply-enabled" in detail and "configure-enabled" in detail, detail
        assert not added, "a refused rule was still added"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_accepts_a_configure_only_rule(self, *_mocks):
        """A rule that materialises configure-only workspaces is the point.

        Without this the feature's whole fleet story is missing: turning
        configure on across a discovered estate is the operation, and doing it
        workspace by workspace afterwards is what a rule exists to avoid.
        """
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules",
                json=self._body(
                    {
                        "vcs-connection-id": f"vcs-{conn_id}",
                        "repo-url": "https://github.com/example/repo",
                        "plan-apply-enabled": False,
                        "configure-enabled": True,
                        "config-directory": "ansible",
                    }
                ),
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        attrs = resp.json()["data"]["attributes"]
        assert attrs["plan-apply-enabled"] is False
        assert attrs["configure-enabled"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_patch_judges_the_merge_not_the_payload(self, *_mocks):
        """One boolean in the payload, the other read off the stored rule.

        The same single-field PATCH is legitimate on a rule that has configure
        on and fatal on one that does not, so a check over the request body
        would have to accept both.
        """
        # (a) configure already on -> turning plan/apply off is fine.
        rule = _mock_rule()
        rule.plan_apply_enabled = True
        rule.configure_enabled = True
        rule.helm_enabled = False
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json={"data": {"attributes": {"plan-apply-enabled": False}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text

        # (b) the identical payload on a plan/apply-only rule -> 422.
        rule2 = _mock_rule()
        rule2.plan_apply_enabled = True
        rule2.configure_enabled = False
        rule2.helm_enabled = False
        app2, db2 = _make_app(_admin())
        db2.get = AsyncMock(return_value=rule2)
        db2.commit = AsyncMock()
        db2.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app2), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule2.id}",
                json={"data": {"attributes": {"plan-apply-enabled": False}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, (
            "the same payload that is fine on a configure-capable rule must be "
            "refused on one it would leave declaring nothing"
        )

        # (c) THE MIRROR, and it is not symmetry for its own sake. The merge
        # reads a fallback per field, so a test that only ever supplies
        # `plan-apply-enabled` exercises the CONFIGURE fallback and never the
        # plan/apply one -- mutating the untested half then changes nothing any
        # test can see. Found by exactly that mutation.
        rule3 = _mock_rule()
        rule3.plan_apply_enabled = False
        rule3.configure_enabled = True
        rule3.helm_enabled = False
        app3, db3 = _make_app(_admin())
        db3.get = AsyncMock(return_value=rule3)
        db3.commit = AsyncMock()
        db3.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app3), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule3.id}",
                json={"data": {"attributes": {"configure-enabled": False}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, (
            "turning configure off on a rule whose plan/apply is already off must "
            "be refused -- this is the half that reads the stored plan/apply value"
        )


class TestARuleCannotPreferARunKindItsWorkspacesWouldNotHave:
    """`default-run-kind` on a rule, judged against the operations the same rule
    declares (#2479).

    The boundary is the rule rather than materialisation, for the reason the
    operations guard above gives: one 422 while the operator is writing the rule,
    against a poller error per matched directory with nothing actionable in it.
    And the cost of getting it wrong is multiplied here -- a rule carrying an
    unhonourable preference materialises a workspace holding it on every scan,
    one per matched directory, for as long as the rule exists.

    Driven through the ROUTE. The mutation this class exists for is deleting the
    `workspace_settings.validate_default_run_kind` call from the rule builder:
    the validator's own tests all pass without it, and it went UNCAUGHT by every
    other test in this file and in the suite.
    """

    @staticmethod
    def _body(attrs):
        return {
            "data": {
                "type": "autodiscovery-rules",
                "attributes": {
                    "name": "monorepo",
                    "pattern": "accounts/*/**/*.tf",
                    **attrs,
                },
            }
        }

    def _app(self, conn_id, added=None):
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        if added is not None:
            db.add = added.append
        return app

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_refuses_a_kind_the_rule_does_not_grant(self, *_mocks):
        conn_id = uuid.uuid4()
        added: list = []
        app = self._app(conn_id, added)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules",
                json=self._body(
                    {
                        "vcs-connection-id": f"vcs-{conn_id}",
                        "repo-url": "https://github.com/example/repo",
                        "default-run-kind": "configure",
                    }
                ),
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "configure-enabled" in detail, (
            f"the refusal must name the flag the rule has to grant: {detail}"
        )
        assert not added, "a refused rule was still added"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_accepts_it_when_the_same_rule_grants_the_operation(self, *_mocks):
        conn_id = uuid.uuid4()
        app = self._app(conn_id)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules",
                json=self._body(
                    {
                        "vcs-connection-id": f"vcs-{conn_id}",
                        "repo-url": "https://github.com/example/repo",
                        "configure-enabled": True,
                        "config-directory": "ansible",
                        "default-run-kind": "configure",
                    }
                ),
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["attributes"]["default-run-kind"] == "configure"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_refuses_a_word_outside_the_vocabulary(self, *_mocks):
        conn_id = uuid.uuid4()
        added: list = []
        app = self._app(conn_id, added)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules",
                json=self._body(
                    {
                        "vcs-connection-id": f"vcs-{conn_id}",
                        "repo-url": "https://github.com/example/repo",
                        "default-run-kind": "deploy",
                    }
                ),
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        assert "must be empty or one of" in resp.json()["detail"]
        assert not added

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_defaults_to_no_preference(self, *_mocks):
        """A rule written before this attribute existed goes on materialising
        workspaces that offer the most complete kind they have."""
        conn_id = uuid.uuid4()
        app = self._app(conn_id)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/autodiscovery-rules",
                json=self._body(
                    {
                        "vcs-connection-id": f"vcs-{conn_id}",
                        "repo-url": "https://github.com/example/repo",
                    }
                ),
                headers=_AUTH,
            )

        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["attributes"]["default-run-kind"] == ""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_patch_judges_the_merge_not_the_payload(self, *_mocks):
        """Both directions, with the payload carrying only one side each time.

        (a) the preference alone, against the operations the stored rule already
        declares; (b) the operation alone, against the preference the stored rule
        already holds -- which is the half a per-field check cannot do, and the
        one that would otherwise leave a rule materialising workspaces with a
        preference nothing can honour.
        """
        # (a) the rule already grants configure -> setting the preference is fine.
        rule = _mock_rule()
        rule.configure_enabled = True
        rule.helm_enabled = False
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[rule])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                json={"data": {"attributes": {"default-run-kind": "configure"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert rule.default_run_kind == "configure"

        # (b) the identical rule, now asked to drop the operation the stored
        # preference names, with the payload never mentioning the preference.
        #
        # SUPERSEDED: this asserted a 422. The reason still holds -- a rule must
        # not be left preferring a kind its workspaces would not have -- and the
        # ANSWER changed, because refusing wedged a caller that cannot comply: a
        # client two minors behind has no `default-run-kind` field, so a refusal
        # telling it to clear one named something it could not send. That is the
        # supported skew direction (`api >= sdk`), so the orphaned preference is
        # dropped instead. A caller that NAMES a conflicting kind is still
        # refused -- case (d) below.
        rule2 = _mock_rule()
        rule2.configure_enabled = True
        rule2.helm_enabled = False
        rule2.default_run_kind = "configure"
        app2, db2 = _make_app(_admin())
        db2.get = AsyncMock(side_effect=[rule2])
        db2.commit = AsyncMock()
        db2.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app2), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule2.id}",
                json={"data": {"attributes": {"configure-enabled": False}}},
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["attributes"]["default-run-kind"] == "", (
            "the orphaned preference survived a write that removed the operation it names"
        )

        # (d) a NAMED contradiction in one payload is still refused, because the
        # caller can see both halves and fix it. Without this the change above
        # would read as "the refusal was deleted".
        rule4 = _mock_rule()
        rule4.configure_enabled = False
        rule4.helm_enabled = False
        app4, db4 = _make_app(_admin())
        db4.get = AsyncMock(side_effect=[rule4])
        db4.commit = AsyncMock()
        db4.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app4), base_url=_BASE) as c:
            resp = await c.patch(
                f"/api/terrapod/v1/autodiscovery-rules/{rule4.id}",
                json={"data": {"attributes": {"default-run-kind": "configure"}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "configure-enabled" in resp.json()["detail"]


_EU = {"eu-west": StorageLocationConfig(backend=StorageBackend.S3, s3=S3Config(bucket="eu-bucket"))}


class TestTheRuleCarriesAStorageLocation:
    """`storage-location` on a rule templates future workspaces, so PATCH may change it."""

    @pytest.fixture(autouse=True)
    def _wiring(self):
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
        ):
            yield

    def _body(self, conn_id, **attrs):
        return {
            "data": {
                "attributes": {
                    "name": "monorepo",
                    "vcs-connection-id": f"vcs-{conn_id}",
                    "repo-url": "https://github.com/example/repo",
                    "pattern": "accounts/*/**/*.tf",
                    **attrs,
                }
            }
        }

    async def _create(self, **attrs):
        conn_id = uuid.uuid4()
        app, db = _make_app(_admin())
        db.get = AsyncMock(side_effect=[MagicMock(id=conn_id)])
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        added: list = []
        db.add = added.append
        with patch.object(settings.storage, "locations", _EU):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/terrapod/v1/autodiscovery-rules",
                    json=self._body(conn_id, **attrs),
                    headers=_AUTH,
                )
        return resp, added

    async def test_create_stores_a_configured_location(self):
        resp, added = await self._create(**{"storage-location": "eu-west"})
        assert resp.status_code == 201, resp.text
        assert added[0].storage_location == "eu-west"
        assert resp.json()["data"]["attributes"]["storage-location"] == "eu-west"

    @pytest.mark.parametrize("attrs", [{}, {"storage-location": None}])
    async def test_create_without_one_stores_null(self, attrs):
        resp, added = await self._create(**attrs)
        assert resp.status_code == 201, resp.text
        assert added[0].storage_location is None
        assert resp.json()["data"]["attributes"]["storage-location"] is None

    async def test_create_with_the_literal_default_is_422(self):
        """Same rule as the workspace routes: `default` is the absence of a
        location, not a name, and collapsing it silently is the trap (#2621)."""
        resp, added = await self._create(**{"storage-location": "default"})
        assert resp.status_code == 422, resp.text
        assert "omit the attribute or send null" in resp.json()["detail"]
        assert not added

    async def test_create_with_an_unconfigured_name_is_422(self):
        resp, added = await self._create(**{"storage-location": "nowhere"})
        assert resp.status_code == 422, resp.text
        assert "storage-location" in resp.json()["detail"]
        assert not added

    async def test_patch_may_change_it(self):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        with patch.object(settings.storage, "locations", _EU):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(
                    f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                    json={"data": {"attributes": {"storage-location": "eu-west"}}},
                    headers=_AUTH,
                )
                assert resp.status_code == 200, resp.text
                assert rule.storage_location == "eu-west"

                resp = await c.patch(
                    f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                    json={"data": {"attributes": {"storage-location": None}}},
                    headers=_AUTH,
                )
        assert resp.status_code == 200, resp.text
        assert rule.storage_location is None

    async def test_patch_with_an_unconfigured_name_is_422(self):
        rule = _mock_rule()
        app, db = _make_app(_admin())
        db.get = AsyncMock(return_value=rule)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        with patch.object(settings.storage, "locations", _EU):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.patch(
                    f"/api/terrapod/v1/autodiscovery-rules/{rule.id}",
                    json={"data": {"attributes": {"storage-location": "nowhere"}}},
                    headers=_AUTH,
                )
        assert resp.status_code == 422, resp.text
        assert rule.storage_location is None
        db.commit.assert_not_awaited()


class TestTheHostKeyPolicyIsValidatedAsAPolicyNotABoolean:
    """The rename left `ssh-host-key-policy` in the boolean loop (#2592).

    `_coerce_attrs` validates most of the configure switches by iterating a
    table of `(kebab-key, column)` pairs through `validate_bool`. When
    `ansible-host-key-checking` became `ssh-host-key-policy` its row stayed in
    that table, so on an autodiscovery rule -- and only there, since both
    workspace surfaces reach for `validate_ssh_host_key_policy` -- the attribute
    was UNSETTABLE: every one of the three values was refused with a message
    about booleans, and the one shape that passed wrote a Python `bool` into a
    `String(16)` NOT NULL column.

    Measured both ways before the fix. The parity gate could not see it: it
    derives the settable set from this function and reads both of its forms, so
    the attribute was "settable" on its terms either way. Which validator a key
    reaches is a different question from whether a surface offers it.

    Both directions are asserted, because the careless fix is to drop the
    membership test along with the row and leave the attribute reaching nothing
    at all -- which refuses no boolean and is indistinguishable from working.
    """

    BASE = {
        "name": "r",
        "repo-url": "https://github.com/o/r",
        "pattern": "envs/*",
    }

    def _coerce(self, extra, *, on_create=True):
        import uuid as _uuid

        from terrapod.api.routers import autodiscovery_rules as ar

        attrs = {**self.BASE, "vcs-connection-id": f"vcs-{_uuid.uuid4()}", **extra}
        return ar._coerce_attrs(attrs, on_create=on_create, existing=None)

    @pytest.mark.parametrize("policy", ["strict", "accept-new", "off"])
    def test_every_policy_the_server_defines_is_accepted(self, policy):
        out = self._coerce({"ssh-host-key-policy": policy})
        assert out["ssh_host_key_policy"] == policy
        # The type as well as the value: a bool reaching a String(16) column is
        # the other half of what the boolean loop did.
        assert isinstance(out["ssh_host_key_policy"], str)

    @pytest.mark.parametrize("bad", [True, False])
    def test_a_boolean_is_refused_and_the_message_names_the_retired_attribute(self, bad):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            self._coerce({"ssh-host-key-policy": bad})
        assert exc.value.status_code == 422
        # The caller most likely to send a boolean is one written against the
        # attribute this replaced, so the message has to name it rather than
        # list three strings at somebody who does not know theirs is stale.
        assert "ansible-host-key-checking" in str(exc.value.detail)

    @pytest.mark.parametrize("bad", ["", "paranoid", "yes", 1])
    def test_a_non_policy_is_refused(self, bad):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            self._coerce({"ssh-host-key-policy": bad})
        assert exc.value.status_code == 422

    def test_omitting_it_writes_nothing_so_the_column_default_stands(self):
        out = self._coerce({})
        assert "ssh_host_key_policy" not in out

    def test_the_retired_attribute_is_accepted_nowhere(self):
        """A rename is only done when the old spelling stops working.

        Silently ignored, a configuration written against the boolean would
        report success and leave the policy at whatever it was -- which on a
        caller trying to RELAX verification is the safe direction, and on one
        trying to tighten it is not.
        """
        out = self._coerce({"ansible-host-key-checking": True})
        assert "ansible_host_key_checking" not in out
        assert "ssh_host_key_policy" not in out


class TestTheHostKeyPolicyIsPropagatable:
    """`PROPAGATED_FIELDS` still named the retired attribute (#2592).

    That map is maintained by the propagation service independently of the
    router, so the rename missed it: `classify` raises on any changed field the
    map does not know, which made a PROPAGATING rule update that moved the
    host-key policy fail outright -- while the key the map did carry could never
    arrive, the server having stopped accepting that spelling anywhere.
    """

    def test_a_changed_policy_classifies_rather_than_raising(self):
        from terrapod.services import rule_propagation_service as rp

        class _WS:
            id = "ws-1"
            name = "a"
            ssh_host_key_policy = "strict"

        verdicts = rp.classify(
            _WS(),
            {"ssh-host-key-policy": "strict"},
            {"ssh-host-key-policy": "accept-new"},
        )
        assert [(v.field, v.verdict) for v in verdicts] == [("ssh-host-key-policy", "apply")]

    def test_the_retired_name_is_gone_from_the_map(self):
        from terrapod.services import rule_propagation_service as rp

        assert "ansible-host-key-checking" not in rp.PROPAGATED_FIELDS
        assert rp.PROPAGATED_FIELDS["ssh-host-key-policy"] == "ssh-host-key-policy"
