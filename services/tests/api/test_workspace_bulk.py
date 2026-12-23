"""Tests for the bulk workspace operations router (#318, admin-only).

Covers `POST /api/terrapod/v1/workspaces/actions/search` and
`POST /api/terrapod/v1/workspaces/actions/bulk-update`, including the
zero-mutation validation contract, the dry-run/apply transaction
guarantee, run-task upsert, failure rollback, and pool RBAC.

Harness mirrors `test_vcs_connections.py` / `test_autodiscovery_rules.py`.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, require_admin
from terrapod.auth.capabilities import caps_for_level
from terrapod.db.session import get_db
from terrapod.services.workspace_search_service import ExclusionReport, WorkspaceFilterError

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


def _non_admin():
    """Passes the `require_admin` override (tests inject it) but carries
    no `admin` role, so the in-handler pool-write check actually runs."""
    return AuthenticatedUser(
        email="dev@example.com",
        display_name="Dev",
        roles=["everyone"],
        provider_name="local",
        auth_method="session",
    )


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[require_admin] = lambda: user
    if mock_db is None:
        mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


def _mock_ws(
    ws_id=None,
    name="prod-net",
    execution_mode="agent",
    execution_backend="tofu",
    engine_version="1.12",
    agent_pool_id=None,
    labels=None,
    auto_apply_mode="never",
    var_files=None,
    engine="terraform",
):
    w = MagicMock()
    w.id = ws_id or uuid.uuid4()
    w.name = name
    w.engine = engine
    w.execution_mode = execution_mode
    w.execution_backend = execution_backend
    w.engine_version = engine_version
    # The pool set is a relationship (#1087) — a MagicMock here would never
    # read back as a list of links.
    w.agent_pool_links = [
        SimpleNamespace(agent_pool_id=p, ordinal=i, agent_pool=None)
        for i, p in enumerate([agent_pool_id] if agent_pool_id else [])
    ]
    w.labels = labels if labels is not None else {}
    # One setting (#2503), set explicitly: an unset attribute on a MagicMock
    # is a truthy mock, so a fixture that omitted it would resolve by accident.
    w.auto_apply_mode = auto_apply_mode
    w.var_files = var_files if var_files is not None else []
    # Settings bulk update may write (#1763), at the column defaults a real
    # workspace always carries. Left as MagicMocks they reach the response's
    # `diff` as the "from" value and fail JSON serialisation — a fixture
    # artefact, but one that reads like a product bug when it fires.
    w.security_scan_enforcement = "advisory"
    w.security_scan_engine = "checkov"
    w.security_scan_severity_threshold = "high"
    w.security_scan_skip_rules = []
    w.debug_mode = False
    w.ai_policy_mode = "default"
    w.ai_summary_mode = "default"
    w.ai_summary_context = ""
    w.terragrunt_enabled = False
    w.terragrunt_version = "1.0"
    w.trigger_prefixes = []
    w.vcs_workflow = "merge_then_apply"
    w.vcs_connection_id = None
    w.auto_merge = False
    w.auto_merge_strategy = "merge"
    w.plan_expiry_seconds = None
    w.drift_detection_enabled = False
    w.drift_detection_interval_seconds = 86400
    w.drift_ignore_rules = []
    w.slack_channel = ""
    w.slack_triggers = None
    w.slack_enabled = True
    w.pulumi_bind_plan = False
    # Which operations the workspace has (#1966). Set explicitly, not left to
    # auto-MagicMock, because `_reject_leaving_a_workspace_with_no_operations`
    # reads BOTH off the row: a MagicMock is truthy, so every matched workspace
    # would look configure-capable and the guard could never fire. A fixture
    # that cannot make a guard fire is the shape that passes under the mutation
    # it exists to catch.
    w.plan_apply_enabled = True
    w.configure_enabled = False
    w.helm_enabled = False
    # Which of them gets the prominent button (#2479). Set for the same reason
    # as the pair above, and the failure mode is sharper: the sweep reads
    # `w.default_run_kind or ""` and then looks the result up in
    # RUN_KIND_REQUIREMENTS. A MagicMock is truthy AND absent from that dict, so
    # it resolves to "requires nothing" and no matched workspace could ever be
    # an offender -- a fixture that silently disarms the guard it is meant to
    # exercise.
    w.default_run_kind = ""
    return w


def _list_result(values):
    """A SQLAlchemy result-like whose scalars().all() returns `values`."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _scalar_result(value):
    """A SQLAlchemy result-like whose scalar_one_or_none() returns `value`."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


# ── search ───────────────────────────────────────────────────────────────


class TestSearch:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_matched_list_shape(self, *_mocks):
        wss = [_mock_ws(name="a"), _mock_ws(name="b")]
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result(wss))

        body = {"filter": {"execution-backend": "tofu"}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/search", json=body, headers=_AUTH
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["matched"] == 2
        assert {w["name"] for w in data["workspaces"]} == {"a", "b"}
        first = data["workspaces"][0]
        assert first["id"].startswith("ws-")
        assert "execution-backend" in first
        assert "labels" in first

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_empty_filter_422(self, *_mocks):
        app, _db = _make_app(_admin())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/search", json={}, headers=_AUTH
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_no_dimensions_422(self, *_mocks):
        app, _db = _make_app(_admin())
        body = {"filter": {}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/search", json=body, headers=_AUTH
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_all_true_returns_everything(self, *_mocks):
        wss = [_mock_ws(name="a")]
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result(wss))
        body = {"filter": {"all": True}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/search", json=body, headers=_AUTH
            )
        assert resp.status_code == 200
        assert resp.json()["matched"] == 1


# ── bulk-update: validation (zero mutation) ──────────────────────────────


class TestBulkUpdateValidation:
    async def _post(self, body, db_setup=None, user=None):
        app, db = _make_app(user or _admin())
        db.execute = AsyncMock(return_value=_list_result([]))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        if db_setup:
            db_setup(db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        return resp, db

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bad_execution_backend_422_no_commit(self, *_mocks):
        body = {
            "filter": {"all": True},
            "update": {"execution-backend": "puppet"},
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "execution-backend" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_ansible_version_prerelease_422_no_commit(self, *_mocks):
        """The same policy the single-workspace routes apply (#2010).

        Bulk update is the documented way to move a fleet's ansible version, so
        it is also the way to move a whole fleet onto a release candidate a
        GA-only deployment has refused everywhere else. It validates once up
        front and the transaction is all-or-nothing, so a refusal must leave
        nothing committed.
        """
        from terrapod.config import settings

        body = {"filter": {"all": True}, "update": {"ansible-version": "2.21.5rc1"}}
        with patch.object(settings.registry.binary_cache, "allow_prerelease", "none"):
            resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "allow_prerelease" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_ansible_version_non_string_422(self, *_mocks):
        """Unvalidated this reached a `String(20)` column raw and became a
        DataError at commit -- a 500 where the guard exists to give a 422."""
        body = {"filter": {"all": True}, "update": {"ansible-version": 2.21}}
        resp, db = await self._post(body)
        assert resp.status_code == 422
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bad_execution_mode_422(self, *_mocks):
        body = {"filter": {"all": True}, "update": {"execution-mode": "remote"}}
        resp, db = await self._post(body)
        assert resp.status_code == 422
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_reserved_label_key_422(self, *_mocks):
        """#316 chokepoint: a reserved label key in update.labels is
        rejected before any mutation."""
        body = {
            "filter": {"all": True},
            "update": {"labels": {"owner": "x", "team": "y"}},
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "owner" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_run_task_missing_url_422(self, *_mocks):
        body = {
            "filter": {"all": True},
            "update": {
                "run-tasks": [{"name": "scan", "stage": "pre_plan"}],
            },
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "url is required" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_run_task_bad_stage_422(self, *_mocks):
        body = {
            "filter": {"all": True},
            "update": {
                "run-tasks": [{"name": "scan", "url": "https://x", "stage": "post_apply"}],
            },
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "stage" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_run_task_bad_enforcement_422(self, *_mocks):
        body = {
            "filter": {"all": True},
            "update": {
                "run-tasks": [
                    {
                        "name": "scan",
                        "url": "https://x",
                        "stage": "pre_plan",
                        "enforcement-level": "blocking",
                    }
                ],
            },
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "enforcement-level" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_notification_bad_destination_type_422(self, *_mocks):
        body = {
            "filter": {"all": True},
            "update": {
                "notification-configurations": [
                    {"name": "n1", "destination-type": "carrier-pigeon"}
                ],
            },
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "destination-type" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_notification_bad_trigger_422(self, *_mocks):
        body = {
            "filter": {"all": True},
            "update": {
                "notification-configurations": [
                    {
                        "name": "n1",
                        "destination-type": "slack",
                        "triggers": ["run:exploded"],
                    }
                ],
            },
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "invalid triggers" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_two_term_hard_limit_422_no_commit(self, *_mocks):
        """The ceiling takes the SHARED rule here, not a restated one (#2451).

        Driven through the route and asserting no commit, because a bulk update
        is the surface where getting this wrong stamps the bad ceiling on a
        whole fleet rather than on one workspace.
        """
        body = {"filter": {"all": True}, "update": {"hard-limit": "canary:prod"}}
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "at most one" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_admissible_hard_limit_is_not_refused(self, *_mocks):
        """Paired with the refusal above: a rule that refused every pattern
        carrying a separator would pass that and break this."""
        body = {"filter": {"all": True}, "update": {"hard-limit": "all:!prod"}}
        resp, _db = await self._post(body)
        assert resp.status_code != 422, resp.text

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_empty_update_422(self, *_mocks):
        body = {"filter": {"all": True}, "update": {}}
        resp, db = await self._post(body)
        assert resp.status_code == 422
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_update_with_no_recognised_keys_422(self, *_mocks):
        body = {"filter": {"all": True}, "update": {"not-a-field": 1}}
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "no recognised keys" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_storage_location_is_never_written_in_bulk(self, *_mocks):
        from terrapod.api.routers.workspace_bulk import _validate_update_fields_for_test

        body = {"filter": {"all": True}, "update": {"storage-location": "eu-west"}}
        resp, db = await self._post(body)
        assert resp.status_code == 422
        assert "no recognised keys" in resp.json()["detail"]
        db.commit.assert_not_awaited()
        fields = _validate_update_fields_for_test(
            {"storage-location": "eu-west", "debug-mode": True}
        )
        assert "storage_location" not in fields

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_unknown_filter_422(self, *_mocks):
        body = {
            "filter": {"bogus-selector": "x"},
            "update": {"execution-backend": "tofu"},
        }
        resp, db = await self._post(body)
        assert resp.status_code == 422
        db.commit.assert_not_awaited()


# ── bulk-update: dry-run ─────────────────────────────────────────────────


class TestBulkUpdateDryRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_dry_run_default_rolls_back(self, _db, _redis, _storage):
        """`dry_run` defaults to true: the diff is computed, rollback is
        called, commit is NOT — the no-side-effect guarantee. Audit rows
        are added into the same transaction (no internal commit), so they
        roll back too; nothing persists."""
        ws = _mock_ws(name="w1", execution_backend="terraform")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        body = {"filter": {"all": True}, "update": {"execution-backend": "tofu"}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["dry_run"] is True
        assert data["matched"] == 1
        assert len(data["would_change"]) == 1
        diff = data["would_change"][0]["diff"]
        assert diff["execution_backend"] == {"from": "terraform", "to": "tofu"}
        db.rollback.assert_awaited()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_dry_run_true_explicit(self, _db, _redis, _storage):
        ws = _mock_ws(name="w1", engine_version="1.10")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"terraform-version": "1.12"},
            "dry_run": True,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert resp.json()["dry_run"] is True
        db.rollback.assert_awaited()
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_dry_run_no_change_lists_unchanged(self, *_mocks):
        """A workspace already at the target value lands in `unchanged`,
        with an empty `would_change`."""
        ws = _mock_ws(name="w1", execution_backend="tofu")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        body = {"filter": {"all": True}, "update": {"execution-backend": "tofu"}}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["would_change"] == []
        assert len(data["unchanged"]) == 1
        db.commit.assert_not_awaited()


# ── bulk-update: apply ───────────────────────────────────────────────────


class TestBulkUpdateApply:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_apply_commits_and_mutates(self, _db, _redis, _storage):
        ws = _mock_ws(name="w1", execution_backend="terraform")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"execution-backend": "tofu"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["dry_run"] is False
        assert data["applied"] == 1
        assert len(data["changes"]) == 1
        # The ORM object was actually mutated.
        assert ws.execution_backend == "tofu"
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()
        # The audit row is added into the same transaction (not via the
        # committing helper) — assert one was queued for this change.
        assert any(
            getattr(c.args[0], "action", None) == "workspace.bulk_update"
            for c in db.add.call_args_list
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_run_task_inserted_when_absent(self, _db, _redis, _storage):
        """Apply with a run-task spec and NO existing RunTask → db.add()
        is called with a freshly built RunTask."""
        ws = _mock_ws(name="w1")
        app, db = _make_app(_admin())
        # 1st execute: workspace selection; 2nd: RunTask upsert lookup → none.
        db.execute = AsyncMock(side_effect=[_list_result([ws]), _scalar_result(None)])
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"run-tasks": [{"name": "scan", "url": "https://x", "stage": "pre_plan"}]},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        # db.add is also called for the per-workspace AuditLog row — scope
        # the assertion to the RunTask that was inserted.
        added = [c.args[0] for c in db.add.call_args_list if type(c.args[0]).__name__ == "RunTask"]
        assert len(added) == 1
        assert added[0].name == "scan"
        assert added[0].workspace_id == ws.id
        db.commit.assert_awaited_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_run_task_mutated_when_present(self, _db, _redis, _storage):
        """Apply with a run-task spec and an EXISTING RunTask → the
        existing row's attributes are set in place; no *RunTask* is
        added (an AuditLog row still is)."""
        ws = _mock_ws(name="w1")
        existing_rt = MagicMock()
        existing_rt.name = "scan"
        existing_rt.url = "https://old"
        app, db = _make_app(_admin())
        db.execute = AsyncMock(side_effect=[_list_result([ws]), _scalar_result(existing_rt)])
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"run-tasks": [{"name": "scan", "url": "https://new", "stage": "pre_plan"}]},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert not any(type(c.args[0]).__name__ == "RunTask" for c in db.add.call_args_list)
        assert existing_rt.url == "https://new"
        assert existing_rt.stage == "pre_plan"
        db.commit.assert_awaited_once()


# ── bulk-update: failure rollback ────────────────────────────────────────


class TestBulkUpdateFailureRollback:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_apply_failure_rolls_back_409(self, _db, _redis, _storage):
        """If the apply transaction fails (here: the single commit raises)
        the endpoint returns 409 and rolls back — nothing is left
        partially applied."""
        ws = _mock_ws(name="w1", execution_backend="terraform")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.commit = AsyncMock(side_effect=RuntimeError("db down"))
        db.rollback = AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"execution-backend": "tofu"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 409, resp.text
        assert "rolled back" in resp.json()["detail"]
        db.rollback.assert_awaited()
        db.commit.assert_awaited()  # it was attempted, raised, then rolled back


# ── bulk-update: pool RBAC ───────────────────────────────────────────────


class TestBulkUpdatePoolRbac:
    @patch(
        "terrapod.api.routers.workspace_bulk.resolve_capabilities",
        new_callable=AsyncMock,
    )
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_non_admin_without_pool_write_403(self, _db, _redis, _storage, m_resolve):
        """A non-admin assigning an agent pool needs pool `write`; without
        it the update is rejected 403 with zero mutation."""
        pool = MagicMock()
        pool.id = uuid.uuid4()
        pool.name = "aws-prod"
        pool.labels = {}
        pool.owner_email = "someone-else@example.com"
        # `read` caps do NOT include pool:assign → the gate rejects.
        m_resolve.return_value = caps_for_level("read")

        app, db = _make_app(_non_admin())
        db.get = AsyncMock(return_value=pool)
        db.execute = AsyncMock(return_value=_list_result([]))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        body = {
            "filter": {"all": True},
            "update": {"agent-pool-id": f"apool-{pool.id}"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 403, resp.text
        assert "write permission on agent pool" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch(
        "terrapod.api.routers.workspace_bulk.resolve_capabilities",
        new_callable=AsyncMock,
    )
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_non_admin_with_pool_write_allowed(self, _db, _redis, _storage, m_resolve):
        pool = MagicMock()
        pool.id = uuid.uuid4()
        pool.name = "aws-prod"
        pool.labels = {}
        pool.owner_email = "someone-else@example.com"
        # `write` caps include pool:assign → the gate passes.
        m_resolve.return_value = caps_for_level("write")

        ws = _mock_ws(name="w1", agent_pool_id=None)
        app, db = _make_app(_non_admin())
        db.get = AsyncMock(return_value=pool)
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        body = {
            "filter": {"all": True},
            "update": {"agent-pool-id": f"apool-{pool.id}"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        assert resp.status_code == 200, resp.text
        assert [link.agent_pool_id for link in ws.agent_pool_links] == [pool.id]
        db.commit.assert_awaited_once()


# ── security scanning + AI plan summary (#1763) ──────────────────────────


class TestBulkUpdateScanAndAISettings:
    """The two feature sets that shipped without an apply-to-existing path.

    The engine-dependent one is the interesting case: `security-scan-enforcement`
    cannot be judged from the payload, because Checkov and Trivy read Terraform
    plan JSON and a Pulumi workspace has nothing to scan (#1567). A mixed-engine
    match set is the normal case here, so this is not an edge.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_all_six_settings_apply(self, _db, _redis, _storage):
        ws = _mock_ws(name="w1")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.add, db.commit, db.rollback = MagicMock(), AsyncMock(), AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {
                "security-scan-enforcement": "enforced",
                "security-scan-engine": "trivy",
                "security-scan-severity-threshold": "critical",
                "security-scan-skip-rules": ["CKV_AWS_24"],
                "ai-summary-mode": "enabled",
                "ai-summary-context": "payments estate",
            },
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update", json=body, headers=_AUTH
            )
        assert resp.status_code == 200, resp.text
        assert ws.security_scan_enforcement == "enforced"
        assert ws.security_scan_engine == "trivy"
        assert ws.security_scan_severity_threshold == "critical"
        assert ws.security_scan_skip_rules == ["CKV_AWS_24"]
        assert ws.ai_summary_mode == "enabled"
        assert ws.ai_summary_context == "payments estate"
        db.commit.assert_awaited_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_enforcement_is_refused_when_any_matched_engine_is_unscannable(
        self, _db, _redis, _storage
    ):
        """The defect this guard exists to stop reaching a whole fleet.

        Without it, `enforced` lands on the Pulumi workspace and every apply
        there is held forever waiting on a scan result that cannot arrive.
        All-or-nothing: the Terraform workspace is not mutated either.
        """
        tf = _mock_ws(name="tf-net", engine="terraform")
        pu = _mock_ws(name="pulumi-app", engine="pulumi")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([tf, pu]))
        db.add, db.commit, db.rollback = MagicMock(), AsyncMock(), AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"security-scan-enforcement": "enforced"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update", json=body, headers=_AUTH
            )
        assert resp.status_code == 422, resp.text
        assert "pulumi-app" in resp.text
        assert tf.security_scan_enforcement == "advisory"
        assert pu.security_scan_enforcement == "advisory"
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_off_is_allowed_on_an_unscannable_engine(self, _db, _redis, _storage):
        """`off` is the value such a workspace is meant to hold — never refused."""
        pu = _mock_ws(name="pulumi-app", engine="pulumi")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([pu]))
        db.add, db.commit, db.rollback = MagicMock(), AsyncMock(), AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"security-scan-enforcement": "off"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update", json=body, headers=_AUTH
            )
        assert resp.status_code == 200, resp.text
        assert pu.security_scan_enforcement == "off"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_bad_enum_is_refused_before_any_mutation(self, _db, _redis, _storage):
        ws = _mock_ws(name="w1")
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.commit, db.rollback = AsyncMock(), AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {"security-scan-engine": "semgrep"},
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update", json=body, headers=_AUTH
            )
        assert resp.status_code == 422, resp.text
        assert ws.security_scan_engine == "checkov"
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bulk_enforces_the_same_rule_as_the_workspace_patch(self, _db, _redis, _storage):
        """Both surfaces call `services.workspace_settings`, so both refuse this.

        The point of the shared module: a bulk update must not accept a value
        the single-workspace PATCH rejects. Restating the rule here is how the
        two come to disagree, so the cap is asserted through the endpoint.
        """
        from terrapod.services.workspace_settings import MAX_SCAN_SKIP_RULES

        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([_mock_ws(name="w1")]))
        db.commit, db.rollback = AsyncMock(), AsyncMock()
        body = {
            "filter": {"all": True},
            "update": {
                "security-scan-skip-rules": [f"CKV_{i}" for i in range(MAX_SCAN_SKIP_RULES + 1)]
            },
            "dry_run": False,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update", json=body, headers=_AUTH
            )
        assert resp.status_code == 422, resp.text
        assert str(MAX_SCAN_SKIP_RULES) in resp.text
        db.commit.assert_not_awaited()


class TestBulkUpdateRemainingSettings1763:
    """The rest of the per-workspace settings (#1763).

    Two of them cannot be judged from the payload alone, for the same reason
    `security-scan-enforcement` cannot: one needs each workspace's VCS
    connection and auto-apply state, the other its engine.
    """

    def _app(self, workspaces):
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result(workspaces))
        db.add, db.commit, db.rollback = MagicMock(), AsyncMock(), AsyncMock()
        return app, db

    async def _post(self, app, update):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            return await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json={"filter": {"all": True}, "update": update, "dry_run": False},
                headers=_AUTH,
            )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_the_plain_settings_apply(self, _db, _redis, _storage):
        ws = _mock_ws(name="w1")
        app, db = self._app([ws])
        resp = await self._post(
            app,
            {
                "terragrunt-enabled": True,
                "terragrunt-version": "0.67.4",
                "trigger-prefixes": ["infra/net"],
                "auto-merge": True,
                "auto-merge-strategy": "squash",
                "plan-expiry-seconds": 3600,
                "drift-detection-enabled": True,
                "drift-ignore-rules": ['aws_instance.web.tags["LastSeen"]'],
                "slack-channel": "#platform",
            },
        )
        assert resp.status_code == 200, resp.text
        assert ws.terragrunt_enabled is True
        assert ws.terragrunt_version == "0.67.4"
        assert ws.trigger_prefixes == ["infra/net"]
        assert ws.auto_merge is True
        assert ws.auto_merge_strategy == "squash"
        assert ws.plan_expiry_seconds == 3600
        assert ws.drift_detection_enabled is True
        assert ws.slack_channel == "#platform"
        db.commit.assert_awaited_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_string_boolean_is_refused_not_coerced(self, _db, _redis, _storage):
        """`bool("false")` is True — coercing would do the opposite of the ask."""
        ws = _mock_ws(name="w1")
        app, db = self._app([ws])
        resp = await self._post(app, {"drift-detection-enabled": "false"})
        assert resp.status_code == 422, resp.text
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_apply_then_merge_is_refused_without_a_vcs_connection(
        self, _db, _redis, _storage
    ):
        ws = _mock_ws(name="no-vcs")
        app, db = self._app([ws])
        resp = await self._post(app, {"vcs-workflow": "apply_then_merge"})
        assert resp.status_code == 422, resp.text
        assert "no-vcs" in resp.text
        assert ws.vcs_workflow == "merge_then_apply"
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_apply_then_merge_is_refused_where_auto_apply_stays_on(
        self, _db, _redis, _storage
    ):
        """The governance point: applying from an unapproved branch."""
        ws = _mock_ws(name="auto-ws", auto_apply_mode="always")
        ws.vcs_connection_id = uuid.uuid4()
        app, db = self._app([ws])
        resp = await self._post(app, {"vcs-workflow": "apply_then_merge"})
        assert resp.status_code == 422, resp.text
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_apply_then_merge_is_allowed_when_the_same_request_clears_auto_apply(
        self, _db, _redis, _storage
    ):
        """Mirrors the PATCH path, which lets both flip in one request."""
        ws = _mock_ws(name="ok-ws", auto_apply_mode="always")
        ws.vcs_connection_id = uuid.uuid4()
        app, db = self._app([ws])
        resp = await self._post(app, {"vcs-workflow": "apply_then_merge", "auto-apply": False})
        assert resp.status_code == 200, resp.text
        assert ws.vcs_workflow == "apply_then_merge"
        assert ws.auto_apply_mode == "never"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bind_plan_is_refused_on_a_non_pulumi_engine(self, _db, _redis, _storage):
        tf = _mock_ws(name="tf-ws", engine="terraform")
        pu = _mock_ws(name="pu-ws", engine="pulumi")
        app, db = self._app([tf, pu])
        resp = await self._post(app, {"pulumi-bind-plan": True})
        assert resp.status_code == 422, resp.text
        assert "tf-ws" in resp.text
        assert tf.pulumi_bind_plan is False
        assert pu.pulumi_bind_plan is False
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_bind_plan_applies_to_an_all_pulumi_match_set(self, _db, _redis, _storage):
        pu = _mock_ws(name="pu-ws", engine="pulumi")
        app, db = self._app([pu])
        resp = await self._post(app, {"pulumi-bind-plan": True})
        assert resp.status_code == 200, resp.text
        assert pu.pulumi_bind_plan is True


class TestASettingRuleCannotValidateSomethingTheLoopNeverReaches:
    """`_SETTING_RULES` is consulted ONLY inside the `_FIELD_MAP` loop.

    So a rule keyed on something absent from `_FIELD_MAP` is dead code that
    reads as validation. That is not hypothetical: `allow-fork-pr-plans`
    shipped with a rule here and its name in `_FIELDS_HANDLED_SEPARATELY`
    instead of the map. The parity gate passed -- that dict is exactly how a
    setting declares "handled elsewhere" -- the admin form offered the
    control, the bulk update reported success, and the column was never
    written. Every mechanism in the chain said yes and nothing set the value.

    The lesson generalises past this one field: an entry in
    `_FIELDS_HANDLED_SEPARATELY` is an assertion that code exists, and the
    parity gate takes it on trust. This checks the half that is checkable.
    """

    def test_every_setting_rule_keys_on_a_field_the_loop_actually_walks(self):
        from terrapod.api.routers.workspace_bulk import _FIELD_MAP, _SETTING_RULES

        orphaned = sorted(set(_SETTING_RULES) - set(_FIELD_MAP))
        assert not orphaned, (
            f"_SETTING_RULES has rule(s) for {orphaned}, which are not in _FIELD_MAP. "
            "`_validate_scalar_fields` only consults a rule while iterating _FIELD_MAP, "
            "so these never run. Either add the key to _FIELD_MAP so it is applied and "
            "written, or delete the rule -- do not leave it looking like validation."
        )

    def test_nothing_is_in_both_the_field_map_and_the_handled_elsewhere_list(self):
        """The two are alternatives. A key in both is a contradiction, and the
        parity gate reads the union, so it would not notice."""
        from terrapod.api.routers.workspace_bulk import (
            _FIELD_MAP,
            _FIELDS_HANDLED_SEPARATELY,
        )

        both = sorted(set(_FIELD_MAP) & set(_FIELDS_HANDLED_SEPARATELY))
        assert not both, f"{both} claim to be both mapped and handled separately"


class TestABulkUpdateCannotLeaveAWorkspaceInert:
    """The fleet-wide form of #1966's invariant.

    Bulk update is the one path that reaches a hundred workspaces at once, so
    it is the one that can quietly turn every one of them off. And the check
    cannot be made from the payload: `plan-apply-enabled: false` is a
    legitimate fleet operation for workspaces that have configure on, and a
    silent no-op-forever for every workspace that does not. The same bytes mean
    both things depending on rows the request never mentions.

    Which is why the guard runs against the MATCHED SET, beside
    `_reject_scan_enforcement_on_unscannable_engines`, rather than in
    `_validate_fields` where the per-key rules live.
    """

    @staticmethod
    def _app_with(ws):
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([ws]))
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        return app, db

    @staticmethod
    def _body(update):
        return {"filter": {"all": True}, "update": update, "dry_run": False}

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_turning_plan_apply_off_is_refused_when_configure_is_off(
        self, _db, _redis, _storage
    ):
        ws = _mock_ws(name="plan-only")
        ws.plan_apply_enabled = True
        ws.configure_enabled = False
        ws.helm_enabled = False
        app, db = self._app_with(ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=self._body({"plan-apply-enabled": False}),
                headers=_AUTH,
            )

        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "plan-only" in detail, f"the refusal must name the offender: {detail}"
        assert ws.plan_apply_enabled is True, "a refused update still mutated the row"
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_the_same_payload_is_allowed_when_configure_is_already_on(
        self, _db, _redis, _storage
    ):
        """The contrast is the test. One fixture could not tell these apart."""
        ws = _mock_ws(name="has-configure")
        ws.plan_apply_enabled = True
        ws.configure_enabled = True
        ws.helm_enabled = False
        app, db = self._app_with(ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=self._body({"plan-apply-enabled": False}),
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        assert ws.plan_apply_enabled is False
        db.commit.assert_awaited_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_setting_both_in_one_update_is_judged_on_the_result(self, _db, _redis, _storage):
        """Turning plan/apply off and configure on in one request is fine.

        The merge, not either field alone, is what the invariant is about -- so
        a caller migrating a fleet from plan/apply to configure does it in one
        request rather than being forced through a refused intermediate state.
        """
        ws = _mock_ws(name="migrating")
        ws.plan_apply_enabled = True
        ws.configure_enabled = False
        ws.helm_enabled = False
        app, db = self._app_with(ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=self._body({"plan-apply-enabled": False, "configure-enabled": True}),
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        assert ws.plan_apply_enabled is False
        assert ws.configure_enabled is True


class TestBulkUpdateRefusesAPlaybookListWithoutItsDefault:
    """`playbooks` across a matched set (#2527).

    The same two-half shape as the class below, and the same reason the second
    half needs a matched set: one allow-list written across a hundred
    workspaces is right for the ones whose `default-playbook` is in it and
    leaves the rest with a Configure button their own API would refuse.
    `_SETTING_RULES` can judge the list's FORMAT from the payload alone and
    cannot judge that.

    Driven through the ROUTE throughout. The mutation to run against this class
    is deleting the `_reject_a_playbook_list_without_its_default(...)` call from
    the handler -- `reconcile_playbooks`' own unit tests pass without it.
    """

    async def _post(self, body, workspaces, user=None):
        body = {"dry_run": False, **body}
        app, db = _make_app(user or _admin())
        db.execute = AsyncMock(return_value=_list_result(workspaces))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        return resp, db

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_malformed_list_is_refused_from_the_payload_alone(self, *_mocks):
        """No matched workspace is needed for the format half, and the refusal
        must not depend on one -- a set that happens to be empty would otherwise
        accept a list with a traversal in it."""
        resp, db = await self._post(
            {"filter": {"all": True}, "update": {"playbooks": ["../escape.yml"]}}, []
        )
        assert resp.status_code == 422, resp.text
        assert "traversal" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_list_a_matched_workspace_s_default_is_outside_is_refused(self, *_mocks):
        """The merge check, with the offender NAMED.

        Half the matched set can take it. The refusal has to name the half that
        cannot, or the operator is told the update failed and left to find out
        which workspaces caused it by hand -- which on a fleet-wide update is
        the whole difficulty.
        """
        ok = _mock_ws(name="ships-release")
        ok.default_playbook = "release.yml"
        ok.playbooks = []
        bad = _mock_ws(name="ships-something-else")
        bad.default_playbook = "legacy.yml"
        bad.playbooks = []

        resp, db = await self._post(
            {"filter": {"all": True}, "update": {"playbooks": ["release.yml"]}},
            [ok, bad],
        )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "ships-something-else" in detail, f"the refusal does not name the offender: {detail}"
        assert "ships-release" not in detail, (
            "a workspace that CAN take the list is named as an offender, which sends "
            f"the operator after the wrong one: {detail}"
        )
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_moving_the_default_in_the_same_update_is_accepted(self, *_mocks):
        """The way out the refusal recommends, so the advice is true.

        An error message naming a remedy that does not work is worse than one
        naming none.
        """
        ws = _mock_ws(name="ships-something-else")
        ws.default_playbook = "legacy.yml"
        ws.playbooks = []

        resp, db = await self._post(
            {
                "filter": {"all": True},
                "update": {"playbooks": ["release.yml"], "default-playbook": "release.yml"},
            },
            [ws],
        )
        assert resp.status_code == 200, resp.text
        assert ws.playbooks == ["release.yml"]
        assert ws.default_playbook == "release.yml"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_clearing_the_list_is_never_refused(self, *_mocks):
        """Opening a fleet back up. The direction a rule written as "a list
        needs a default" gets wrong: an EMPTY list is the OPEN state, so it
        cannot be refused for the default it does not need."""
        ws = _mock_ws(name="restricted")
        ws.default_playbook = ""
        ws.playbooks = ["release.yml"]

        resp, _db = await self._post({"filter": {"all": True}, "update": {"playbooks": []}}, [ws])
        assert resp.status_code == 200, resp.text
        assert ws.playbooks == []

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_update_mentioning_neither_is_not_refused(self, *_mocks):
        """A caller who touched something else entirely must not be refused
        over a pair they never mentioned -- the lagging-client half, the same
        rule the single-workspace PATCH applies."""
        ws = _mock_ws(name="already-inconsistent")
        ws.default_playbook = ""
        ws.playbooks = ["release.yml"]
        # The attribute this update WRITES, set explicitly: the diff the
        # response carries serialises the `from` value, and an auto-MagicMock
        # there dies in `json.dumps` naming neither the attribute nor this test.
        ws.default_limit = ""

        resp, _db = await self._post(
            {"filter": {"all": True}, "update": {"default-limit": "canary"}}, [ws]
        )
        assert resp.status_code == 200, resp.text
        assert ws.playbooks == ["release.yml"], "an untouched list was rewritten"


class TestBulkUpdateRefusesAnUnofferableRunKind:
    """`default-run-kind` across a matched set (#2479).

    Two halves, and only the second needs a matched set. The FORMAT half --
    type and vocabulary -- is judged from the payload alone, because bulk update
    has no single workspace to merge against until it has matched one. The
    CROSS-FIELD half is over the merge of the payload with each matched
    workspace's own row, which is the half an update reaching a hundred
    workspaces is exactly where you lose: a preference naming `configure` is
    right for the workspaces that have it and unhonourable for the ones that do
    not.

    Driven through the ROUTE throughout. The mutation to run against this class
    is deleting the `_reject_a_run_kind_a_workspace_cannot_offer(...)` call from
    the handler -- the helper's own unit tests pass without it.
    """

    async def _post(self, body, workspaces, user=None):
        """`dry_run` defaults to TRUE on this endpoint, and a dry run rolls
        back rather than committing -- so a test asserting the commit has to ask
        for a real apply. The refusals are reached either way, before the
        transaction is decided."""
        body = {"dry_run": False, **body}
        app, db = _make_app(user or _admin())
        db.execute = AsyncMock(return_value=_list_result(workspaces))
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/terrapod/v1/workspaces/actions/bulk-update",
                json=body,
                headers=_AUTH,
            )
        return resp, db

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_word_outside_the_vocabulary_is_refused_from_the_payload_alone(self, *_mocks):
        """No matched workspace is needed for this half, and the refusal must
        not depend on one -- a set that happens to be empty would otherwise
        accept nonsense."""
        resp, db = await self._post(
            {"filter": {"all": True}, "update": {"default-run-kind": "deploy"}}, []
        )
        assert resp.status_code == 422, resp.text
        assert "must be empty or one of" in resp.json()["detail"]
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_a_kind_a_matched_workspace_cannot_offer_is_refused(self, *_mocks):
        """The merge check, with the offender NAMED.

        Half the matched set can honour it. The refusal has to name the half
        that cannot, or the operator is told the update failed and left to find
        out which workspaces caused it by hand -- which on a fleet-wide update
        is the whole difficulty.
        """
        ok = _mock_ws(name="has-configure")
        ok.configure_enabled = True
        ok.helm_enabled = False
        bad = _mock_ws(name="plan-only")
        bad.configure_enabled = False
        bad.helm_enabled = False

        resp, db = await self._post(
            {"filter": {"all": True}, "update": {"default-run-kind": "configure"}},
            [ok, bad],
        )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "plan-only" in detail, f"the refusal does not name the offender: {detail}"
        assert "has-configure" not in detail, (
            f"the refusal names a workspace that CAN offer the kind: {detail}"
        )
        db.commit.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_the_same_update_is_accepted_when_it_grants_the_operation_too(self, *_mocks):
        """The remedy the refusal names has to work, or the refusal is a dead
        end: the guard reads the MERGE, so turning the operation on in the same
        submission makes the preference honourable everywhere."""
        a = _mock_ws(name="plan-only-a")
        b = _mock_ws(name="plan-only-b")

        resp, db = await self._post(
            {
                "filter": {"all": True},
                "update": {"configure-enabled": True, "default-run-kind": "configure"},
            },
            [a, b],
        )
        assert resp.status_code == 200, resp.text
        assert a.default_run_kind == "configure"
        assert b.default_run_kind == "configure"
        db.commit.assert_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_turning_an_operation_off_is_refused_while_a_matched_workspace_prefers_it(
        self, *_mocks
    ):
        """SUPERSEDED, and which half of its reason still holds.

        This asserted a 422. The reason it gave remains exactly right -- a
        preference nothing can honour must not be left stored and ignored across
        a fleet with nothing to say so -- and the ANSWER changed, because
        refusing wedged a caller that cannot comply: a client two minors behind
        has no `default-run-kind` field, so "clear default-run-kind, or narrow
        the filter" named a field it could not send and every later apply
        failed. That is the supported skew direction (`api >= sdk`).

        So the orphaned preference is DROPPED instead. The invariant is kept --
        no workspace is left naming a kind it cannot offer -- without a refusal
        the caller cannot answer, and the cost is a button's position, because
        `default-run-kind` is ordering only. A caller that NAMES a conflicting
        kind is still refused; that is the test below.
        """
        prefers = _mock_ws(name="prefers-configure")
        prefers.configure_enabled = True
        prefers.helm_enabled = False
        prefers.default_run_kind = "configure"
        plain = _mock_ws(name="plain")
        plain.configure_enabled = True
        plain.helm_enabled = False

        resp, db = await self._post(
            {"filter": {"all": True}, "update": {"configure-enabled": False}},
            [prefers, plain],
        )
        assert resp.status_code == 200, resp.text
        assert prefers.default_run_kind == "", (
            "the orphaned preference survived a write that removed the operation "
            f"it names: {prefers.default_run_kind!r}"
        )
        # The workspace that never had a preference is untouched, so this cannot
        # be satisfied by blanking the column for everybody.
        assert plain.default_run_kind == ""
        # The update is COMMITTED now, where the refusal rolled it back. That is
        # the behaviour change in one line.
        db.commit.assert_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_clearing_the_preference_in_the_same_update_lets_the_flag_go_off(self, *_mocks):
        prefers = _mock_ws(name="prefers-configure")
        prefers.configure_enabled = True
        prefers.helm_enabled = False
        prefers.default_run_kind = "configure"

        resp, db = await self._post(
            {
                "filter": {"all": True},
                "update": {"configure-enabled": False, "default-run-kind": ""},
            },
            [prefers],
        )
        assert resp.status_code == 200, resp.text
        assert prefers.default_run_kind == ""
        assert prefers.configure_enabled is False
        db.commit.assert_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_an_update_about_something_else_does_not_consult_the_rule(self, *_mocks):
        """The sweep is gated on one of the three fields being submitted, so an
        unrelated fleet update must not be refused by a preference it never
        touches. A workspace already holding an unofferable preference -- one
        written before the guard existed -- must not become uneditable, which is
        the #316 trap this shape is otherwise prone to.
        """
        stuck = _mock_ws(name="legacy-stuck")
        stuck.configure_enabled = False
        stuck.helm_enabled = False
        stuck.default_run_kind = "configure"

        resp, db = await self._post(
            {"filter": {"all": True}, "update": {"slack-channel": "#ops"}}, [stuck]
        )
        assert resp.status_code == 200, resp.text
        db.commit.assert_awaited()


# ── exclude ──────────────────────────────────────────────────────────────

_REPORT = "terrapod.api.routers.workspace_bulk.exclusion_report"
_SEARCH = "/api/terrapod/v1/workspaces/actions/search"
_BULK = "/api/terrapod/v1/workspaces/actions/bulk-update"
_EXCLUDE_FILTER = {"all": True, "exclude": [{"labels": {"env": "dev"}}]}


class TestExcludeReporting:
    async def _post(self, path, body, report=None, workspaces=None):
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result(workspaces or [_mock_ws(name="w1")]))
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch(_REPORT, new_callable=AsyncMock, return_value=report) as rep,
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(path, json=body, headers=_AUTH)
        return resp, db, rep

    async def test_search_with_exclude_reports_the_carve_out(self):
        resp, _db, _rep = await self._post(
            _SEARCH, {"filter": _EXCLUDE_FILTER}, ExclusionReport(excluded=3, empty=[1])
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["excluded"] == 3
        assert data["exclude_empty"] == [1]

    async def test_search_without_exclude_has_no_new_keys(self):
        resp, _db, rep = await self._post(_SEARCH, {"filter": {"all": True}})
        assert resp.status_code == 200, resp.text
        assert set(resp.json()) == {"matched", "workspaces"}
        rep.assert_not_awaited()

    async def test_dry_run_with_exclude_reports_the_carve_out(self):
        resp, db, _rep = await self._post(
            _BULK,
            {"filter": _EXCLUDE_FILTER, "update": {"execution-backend": "tofu"}},
            ExclusionReport(excluded=2, empty=[0]),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["dry_run"] is True
        assert data["excluded"] == 2
        assert data["exclude_empty"] == [0]
        db.commit.assert_not_awaited()

    async def test_dry_run_without_exclude_has_no_new_keys(self):
        resp, _db, rep = await self._post(
            _BULK, {"filter": {"all": True}, "update": {"execution-backend": "tofu"}}
        )
        assert resp.status_code == 200, resp.text
        assert set(resp.json()) == {"dry_run", "matched", "would_change", "unchanged"}
        rep.assert_not_awaited()

    async def test_apply_with_an_empty_entry_is_refused_and_writes_nothing(self):
        ws = _mock_ws(name="w1", execution_backend="terraform")
        resp, db, _rep = await self._post(
            _BULK,
            {
                "filter": {
                    "all": True,
                    "exclude": [{"labels": {"a": "b"}}, {"labels": {"x": "y"}}],
                },
                "update": {"execution-backend": "tofu"},
                "dry_run": False,
            },
            ExclusionReport(excluded=0, empty=[1]),
            [ws],
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == (
            "exclude[1] matches no workspace; an exclusion that matches nothing protects nothing"
        )
        assert ws.execution_backend == "terraform"
        db.commit.assert_not_awaited()
        db.add.assert_not_called()

    async def test_apply_with_matching_exclude_commits_and_adds_no_new_keys(self):
        ws = _mock_ws(name="w1", execution_backend="terraform")
        resp, db, _rep = await self._post(
            _BULK,
            {
                "filter": _EXCLUDE_FILTER,
                "update": {"execution-backend": "tofu"},
                "dry_run": False,
            },
            ExclusionReport(excluded=1, empty=[]),
            [ws],
        )
        assert resp.status_code == 200, resp.text
        assert set(resp.json()) == {
            "dry_run",
            "matched",
            "applied",
            "changes",
            "unchanged",
            "errors",
            "excluded",
            "exclude_empty",
        }
        assert resp.json()["excluded"] == 1
        assert resp.json()["exclude_empty"] == []
        assert ws.execution_backend == "tofu"
        db.commit.assert_awaited_once()

    async def test_apply_without_exclude_has_no_new_keys(self):
        resp, _db, rep = await self._post(
            _BULK,
            {
                "filter": {"all": True},
                "update": {"execution-backend": "tofu"},
                "dry_run": False,
            },
        )
        assert resp.status_code == 200, resp.text
        assert set(resp.json()) == {
            "dry_run",
            "matched",
            "applied",
            "changes",
            "unchanged",
            "errors",
        }
        rep.assert_not_awaited()

    async def test_apply_names_every_empty_entry(self):
        resp, db, _rep = await self._post(
            _BULK,
            {
                "filter": _EXCLUDE_FILTER,
                "update": {"execution-backend": "tofu"},
                "dry_run": False,
            },
            ExclusionReport(excluded=0, empty=[0, 2]),
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == (
            "exclude[0], exclude[2] match no workspace; "
            "an exclusion that matches nothing protects nothing"
        )
        db.commit.assert_not_awaited()

    async def test_apply_names_the_missing_workspace_ids(self):
        resp, db, _rep = await self._post(
            _BULK,
            {
                "filter": _EXCLUDE_FILTER,
                "update": {"execution-backend": "tofu"},
                "dry_run": False,
            },
            ExclusionReport(excluded=1, empty=[1], missing_ids={1: ["ws-x", "ws-y"]}),
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == (
            "exclude[1] names workspace ids that do not exist: ws-x, ws-y; "
            "an exclusion that matches nothing protects nothing"
        )
        db.commit.assert_not_awaited()


class TestAFilterErrorFromTheReportIsA422:
    """#2582 -- the report runs AFTER each route's `parse_filter` try/except.

    `exclusion_report` re-runs filter logic over the exclude entries, so it can
    raise `WorkspaceFilterError` in its own right, and a handler cannot catch
    what runs after it. It is unreachable today only because `parse_filter`
    validated the same entries a few lines above -- a coincidence of ordering,
    which is exactly what a test should not rely on. Without the translation
    inside `_report_exclusions` both of these are a 500.
    """

    async def _post_raising(self, path, body):
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([_mock_ws(name="w1")]))
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        boom = WorkspaceFilterError("exclude[0] is not a thing")
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch(_REPORT, new_callable=AsyncMock, side_effect=boom),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(path, json=body, headers=_AUTH)
        return resp, db

    async def test_search_answers_422_naming_the_entry(self):
        resp, _db = await self._post_raising(_SEARCH, {"filter": _EXCLUDE_FILTER})
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == "exclude[0] is not a thing"

    async def test_bulk_update_answers_422_and_commits_nothing(self):
        resp, db = await self._post_raising(
            _BULK, {"filter": _EXCLUDE_FILTER, "update": {"slack-channel": "#ops"}}
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == "exclude[0] is not a thing"
        db.commit.assert_not_awaited()

    async def test_a_filter_with_no_exclude_never_reaches_the_report(self):
        # The early return is what keeps the cost at zero for the common case,
        # and a translation that ran unconditionally would hide that.
        app, db = _make_app(_admin())
        db.execute = AsyncMock(return_value=_list_result([_mock_ws(name="w1")]))
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch(_REPORT, new_callable=AsyncMock, side_effect=AssertionError("called")) as rep,
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(_SEARCH, json={"filter": {"all": True}}, headers=_AUTH)
        assert resp.status_code == 200, resp.text
        rep.assert_not_awaited()
