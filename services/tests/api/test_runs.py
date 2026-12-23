"""Tests for run CRUD and lifecycle endpoints with RBAC."""

import json
import textwrap
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.auth import capabilities as cap
from terrapod.auth.capabilities import caps_for_level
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


def _mock_run(
    run_id=None,
    status="pending",
    ws_id=None,
    auto_apply=False,
    plan_only=False,
    save_plan=False,
    message="",
    pool_id=None,
    pool_extra_ids=None,
):
    run = MagicMock()
    run.id = run_id or uuid.uuid4()
    run.workspace_id = ws_id or uuid.uuid4()
    run.status = status
    run.message = message
    run.is_destroy = False
    # The plan document reads this column rather than deriving the answer from
    # the run status (#2368), so an unset MagicMock reaches `json.dumps` and the
    # response 500s on a TypeError naming the attribute and nothing of the cause.
    run.has_changes = True
    run.auto_apply = auto_apply
    # #1274: the mode snapshotted at creation, and the reason a conditional
    # auto-apply declined. Defaults mirror the flat boolean so every existing
    # test keeps describing exactly the run it always did.
    run.auto_apply_mode = "always" if auto_apply else "never"
    run.auto_apply_declined_reason = None
    run.plan_only = plan_only
    # `terraform plan -out=FILE` (#1903). Explicit for the same reason `engine`
    # is: the serializer reports it, and a MagicMock attribute is not
    # JSON-serialisable.
    run.save_plan = save_plan
    run.source = "tfe-api"
    run.engine_version = "1.11"
    # The engine the run belongs to (#1521). Set explicitly because a
    # MagicMock attribute is not JSON-serialisable, and the serializer
    # now reports it.
    run.engine = "terraform"
    run.terragrunt_enabled = False
    run.terragrunt_version = ""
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
    # #647/#646: no state snapshot / discard reason by default (no baseline →
    # the staleness guard never fires; None serialises cleanly).
    run.plan_state_serial = None
    run.discard_reason = None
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
    # workspace at creation. Serialised, so it is the same trap the comment
    # above `is_configure` describes: left as an unset MagicMock attribute it
    # reaches `json.dumps` and every run route 500s with "Object of type
    # MagicMock is not JSON serializable" -- 54 tests in this file at once,
    # naming neither the attribute nor this fixture. `strict` is the real
    # default. Do not delete as noise.
    run.ssh_host_key_policy = "strict"
    run.resource_memory = "2Gi"
    run.ee_image = ""
    run.ee_resource_cpu = ""
    run.ee_resource_memory = ""
    run.configuration_version_id = None
    run.module_overrides = None
    run.created_by = "test@example.com"
    run.has_json_output = False
    run.resource_additions = None
    run.resource_changes = None
    run.resource_destructions = None
    run.resource_replacements = None
    run.resource_imports = None
    # Cost estimation (#871): null/false on every run until the runner uploads
    # cost_estimate.json — the JSON serializer must still render these.
    run.has_cost_estimate = False
    run.cost_currency = None
    run.cost_monthly_min = None
    run.cost_monthly_max = None
    # Runner resource profile + OOM detection (#430). None on every run
    # until the runner posts /resource-profile or the listener sees a
    # terminated container reason — the JSON serializer must still
    # render these as nulls / empty strings.
    run.peak_memory_bytes = None
    run.peak_cpu_usec = None
    run.runner_exit_code = None
    run.runner_exit_reason = ""
    run.runner_exit_status = ""
    # #1231/#960: the executing pool and the candidate set. Left unset these
    # serialise from a MagicMock, so `agent-pool-id` came out as a repr of a
    # mock rather than `apool-<uuid>` and nothing noticed — while the UI's
    # pool link is built from exactly that prefix (#1297). None is the honest
    # default: a run on a local-execution workspace has no pool.
    run.pool_id = pool_id
    run.pool_extra_ids = list(pool_extra_ids or [])
    return run


def _mock_workspace(ws_id=None, name="test-ws", catalog_item_id=None):
    ws = MagicMock()
    ws.id = ws_id or uuid.uuid4()
    ws.name = name
    ws.vcs_connection_id = None
    ws.engine = "terraform"
    ws.pulumi_bind_plan = False
    ws.vcs_connection = None
    ws.vcs_repo_url = ""
    ws.vcs_last_polled_at = None
    ws.vcs_last_error = None
    ws.vcs_last_error_at = None
    # Explicit None so MagicMock doesn't auto-return a truthy attribute and
    # trip the catalog config-managed guardrail (#535).
    ws.catalog_item_id = catalog_item_id
    # #646: plan expiry disabled by default (None) so the confirm-time TTL guard
    # doesn't mis-fire on a truthy MagicMock.
    ws.plan_expiry_seconds = None
    # #2116: explicit rather than relying on a truthy MagicMock, so that a test
    # setting it False is making a visible choice and not fighting the fixture.
    ws.plan_apply_enabled = True
    # #1975, same reasoning again: a truthy MagicMock here reads as a manually
    # LOCKED workspace, and `create_run` refuses a configure on one. Every
    # configure built on this fixture would be refused for a reason no test
    # asked for.
    ws.locked = False
    # #1974, and for the same reason plus a sharper one: truthy
    # `configure_after_apply` would make every run on this fixture a COMPOSITE,
    # so the route would gate it as a configure and `create_run` would resolve
    # an inventory -- a behaviour change invisible in any individual test.
    ws.configure_enabled = False
    ws.helm_enabled = False
    ws.configure_after_apply = False
    ws.auto_configure_enabled = False
    ws.default_playbook = ""
    ws.default_limit = ""
    # The playbook allow-list (#2527). `[]` is the real default and means NO
    # restriction, so every configure built on this fixture is unrestricted.
    # Explicit for the reason the attributes above it are: an auto-MagicMock is
    # TRUTHY, so `list(ws.playbooks or [])` would make every configure on this
    # fixture refused against a list containing one mock -- a refusal no test
    # asked for, reported as a 422 about a playbook.
    ws.playbooks = []
    return ws


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user
    if mock_db is None:
        mock_db = AsyncMock()
        # Answer "nothing found" to any query rather than handing back a
        # coroutine. `blocked_by` now looks for a pre_plan/pre_apply task
        # stage on `queued` and `planned` runs (#1837), and these are
        # serialization tests where no stage exists — which is also the
        # overwhelmingly common reality.
        empty = MagicMock()
        empty.scalars.return_value.first.return_value = None
        empty.scalars.return_value.all.return_value = []
        empty.scalar_one_or_none.return_value = None
        empty.all.return_value = []
        mock_db.execute = AsyncMock(return_value=empty)

        # `db.get(...)` must hand back a workspace with a REAL engine string.
        # `_require_run_ws_capability` now refuses a run whose workspace belongs
        # to another engine (#1904), and a bare MagicMock attribute compares
        # unequal to "terraform" — so every run handler would 404 for a reason
        # that exists only in the fixture.
        #
        # A plain `return_value`, NOT a `side_effect`: a side_effect wins over
        # `return_value`, so it would silently ignore the several tests that
        # configure their own workspace with `mock_db.get.return_value = ws`
        # and hand them this generic one instead.
        mock_db.get = AsyncMock(return_value=_mock_workspace())
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


# ── Create Run ─────────────────────────────────────────────────────────


class TestCreateRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_create_plan_only_with_plan_perm(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace()
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        user = _user()
        app, mock_db = _make_app(user)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        assert resp.json()["data"]["type"] == "runs"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_create_apply_needs_write_perm(self, mock_resolve, *mocks):
        """Plan-only=false (default) requires write permission."""
        mock_resolve.return_value = caps_for_level("plan")  # only plan, not write
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {},
                        "relationships": {"workspace": {"data": {"id": f"ws-{ws.id}"}}},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_create_missing_workspace_returns_422(self, *mocks):
        app, _ = _make_app(_user())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={"data": {"attributes": {}, "relationships": {}}},
                headers=_AUTH,
            )
        assert resp.status_code == 422

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.run_service.get_latest_uploaded_cv")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_non_vcs_no_cv_uses_latest_uploaded_cv(
        self, mock_resolve, mock_get_cv, mock_create_run, mock_queue, *mocks
    ):
        """#358: UI "Queue Plan" on a non-VCS workspace must default
        configuration-version to the last successful CLI upload so the
        runner has something to download. Without this the run is
        created with cv_id=NULL and the runner 404s on archive fetch."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace()  # vcs_connection_id is None by default
        cv = MagicMock(id=uuid.uuid4())
        mock_get_cv.return_value = cv
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        mock_get_cv.assert_awaited_once()
        # create_run was called with the fallback CV id
        assert mock_create_run.await_args.kwargs["configuration_version_id"] == cv.id

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.get_latest_uploaded_cv")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_non_vcs_no_cv_no_uploaded_cv_returns_422(
        self, mock_resolve, mock_get_cv, *mocks
    ):
        """#358 counterpart: when no CLI upload has ever succeeded for a
        non-VCS workspace, queueing a plan must fail loudly with an
        actionable 422 rather than create an unrunnable run."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace()
        mock_get_cv.return_value = None

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "uploaded configuration" in resp.json().get("detail", "").lower()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.run_service.get_latest_uploaded_cv")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_vcs_workspace_with_empty_repo_url_falls_back_to_uploaded_cv(
        self, mock_resolve, mock_get_cv, mock_create_run, mock_queue, *mocks
    ):
        """A misconfigured workspace — vcs_connection_id set but
        vcs_repo_url empty — used to fall through both branches and
        create a NULL-CV run. The fallback now covers this case so it
        behaves the same as a non-VCS workspace (use the latest uploaded
        CV or 422)."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace()
        ws.vcs_connection_id = uuid.uuid4()  # connection set
        ws.vcs_repo_url = ""  # but no repo — misconfigured
        cv = MagicMock(id=uuid.uuid4())
        mock_get_cv.return_value = cv
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        mock_get_cv.assert_awaited_once()
        assert mock_create_run.await_args.kwargs["configuration_version_id"] == cv.id


# ── CLI plan on a VCS-connected workspace (#661) ───────────────────────


class TestSavedPlanRunCreate:
    """`terraform plan -out=FILE` (#1903) on the create path.

    The behaviour that matters — that a saved plan does not hold the workspace —
    lives in the dispatcher's SQL and is proven in the integration tier. What
    is proven here is the create path's side: that the attribute is read at all,
    and that the three ways it can contradict its own request are refused rather
    than silently resolved. Silently resolving them is the exact failure the
    issue was raised about: the attribute was accepted and ignored, so the
    documented workflow appeared to work.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_save_plan_reaches_the_service(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        """It was read off the body and passed on — the whole of the bug."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        run = _mock_run(ws_id=ws.id, save_plan=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"save-plan": True},
                        "relationships": {"workspace": {"data": {"id": f"ws-{ws.id}"}}},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201, resp.text
        assert mock_create_run.await_args.kwargs["save_plan"] is True
        assert resp.json()["data"]["attributes"]["save-plan"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_save_plan_with_plan_only_is_refused(self, mock_resolve, *mocks):
        """A plan-only saved plan is a file that can never be applied. Refused
        rather than resolved either way, because whichever attribute lost would
        be reported back as though it had been honoured."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"save-plan": True, "plan-only": True},
                        "relationships": {"workspace": {"data": {"id": f"ws-{ws.id}"}}},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "mutually exclusive" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_save_plan_with_a_speculative_cv_is_refused(self, mock_resolve, *mocks):
        """The same contradiction arriving by the other door: a speculative CV
        forces plan-only, which would silently demote the saved plan."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        spec_cv = MagicMock()
        spec_cv.speculative = True
        # `workspace_id` set, because run creation now refuses a configuration
        # version belonging to another workspace (#2049). A MagicMock here is a
        # foreign id, which is exactly what the guard refuses -- so without this
        # the request 404s before it ever reaches the saved-plan contradiction
        # this test is about.
        spec_cv.workspace_id = ws.id
        mock_db.get = AsyncMock(return_value=spec_cv)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"save-plan": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{uuid.uuid4()}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        assert "speculative" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_refused_on_a_vcs_agent_workspace_by_name(self, mock_resolve, *mocks):
        """Refused for the same reason every CLI apply is refused there — but
        saying so in the vocabulary the operator used, and at the useful moment:
        before they hold a plan file whose apply would never be permitted."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()
        ws.vcs_repo_url = "https://example.com/org/repo"

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        real_cv = MagicMock()
        real_cv.speculative = False
        # Same reason as the speculative fixture above: a MagicMock
        # `workspace_id` is a foreign id, which run creation now refuses with a
        # 404 (#2049) -- before this test reaches the 422 it is about.
        real_cv.workspace_id = ws.id
        mock_db.get = AsyncMock(return_value=real_cv)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"save-plan": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{uuid.uuid4()}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "-out" in detail, (
            f"refused, but not in the words the operator used — they ran "
            f"`tofu plan -out=FILE` and got: {detail}"
        )


class TestVCSSpeculativePlan:
    """CLI `tofu plan` on a VCS-connected agent workspace uploads a
    *speculative* configuration version and creates a run without explicitly
    setting `plan-only`. Terrapod must infer plan-only from the CV's
    `speculative` flag (TFE parity) so the run isn't mis-read as an apply."""

    def _vcs_agent_ws(self):
        ws = _mock_workspace()
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()
        ws.vcs_repo_url = "https://example.com/org/repo"
        return ws

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_speculative_cv_allowed_as_plan_only(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        """Speculative CV + no explicit plan-only → allowed (201), created as
        plan-only — NOT the 422 'apply not allowed' the guard would raise."""
        mock_resolve.return_value = caps_for_level("write")
        ws = self._vcs_agent_ws()
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()
        spec_cv = MagicMock()
        spec_cv.speculative = True
        # `workspace_id` set, because run creation now refuses a configuration
        # version belonging to another workspace (#2049). A MagicMock here is a
        # foreign id, which is exactly what the guard refuses.
        spec_cv.workspace_id = ws.id
        mock_db.get = AsyncMock(return_value=spec_cv)

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        # NOTE: no "plan-only" attribute — the cloud backend
                        # relies on the speculative CV to signal plan-only.
                        "attributes": {},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        # Forced plan-only despite the request omitting the attribute.
        assert mock_create_run.await_args.kwargs["plan_only"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_nonspeculative_cv_apply_still_blocked(self, mock_resolve, *mocks):
        """Non-speculative CV + plan-only:false on a VCS workspace = an apply
        from the CLI — still rejected (422). The #661 fix must not weaken this."""
        mock_resolve.return_value = caps_for_level("write")
        ws = self._vcs_agent_ws()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        real_cv = MagicMock()
        real_cv.speculative = False
        real_cv.workspace_id = ws.id
        mock_db.get = AsyncMock(return_value=real_cv)

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": False},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "Apply is not allowed" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_malformed_cv_id_returns_422_not_500(self, mock_resolve, *mocks):
        """A non-UUID configuration-version id is a client error (422), not a
        500 from an unguarded uuid.UUID() parse."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": "cv-not-a-uuid"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "configuration-version id" in resp.json()["detail"]


# ── Catalog config-managed guardrail (#535) ────────────────────────────


class TestCatalogManagedRunGuard:
    """A catalog-managed workspace runs only the wrapper config the catalog
    generated for it — a run pinning a custom CV is rejected (409)."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_run_with_cv_on_catalog_ws_rejected(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(catalog_item_id=uuid.uuid4())

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 409
        assert "service catalog" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.run_service.get_latest_uploaded_cv")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_cvless_rerun_on_catalog_ws_allowed(
        self, mock_resolve, mock_get_cv, mock_create_run, mock_queue, *mocks
    ):
        """CV-less re-plan/re-apply of the generated config stays allowed."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace(catalog_item_id=uuid.uuid4())  # non-VCS by default
        cv = MagicMock(id=uuid.uuid4())
        mock_get_cv.return_value = cv
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201


# ── Show Run ───────────────────────────────────────────────────────────


class TestShowRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_show_with_read(self, mock_get_run, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run()
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["attributes"]["status"] == "pending"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_show_not_found(self, mock_get_run, *mocks):
        mock_get_run.return_value = None
        app, _ = _make_app(_user())

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{uuid.uuid4()}", headers=_AUTH)
        assert resp.status_code == 404


# ── Impact Graph (#761) ────────────────────────────────────────────────


class TestImpactGraph:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.plan_graph_service.get_impact_graph")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_impact_graph_with_read(self, mock_get_run, mock_resolve, mock_graph, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="applied")
        mock_get_run.return_value = run
        mock_graph.return_value = {
            "nodes": [{"id": "aws_s3_bucket.b", "type": "aws_s3_bucket", "action": "create"}],
            "edges": [],
            "meta": {"terraform_version": "1.12.3", "counts": {"create": 1}},
        }
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/runs/run-{run.id}/impact-graph", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["type"] == "impact-graphs"
        assert data["attributes"]["nodes"][0]["id"] == "aws_s3_bucket.b"
        assert data["relationships"]["run"]["data"]["id"] == f"run-{run.id}"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.plan_graph_service.get_impact_graph")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_impact_graph_404_when_no_plan_output(
        self, mock_get_run, mock_resolve, mock_graph, *mocks
    ):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run()
        mock_get_run.return_value = run
        mock_graph.return_value = None  # run produced no JSON plan output
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/runs/run-{run.id}/impact-graph", headers=_AUTH)
        assert resp.status_code == 404

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.plan_graph_service.get_impact_graph")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_impact_graph_forbidden_without_read(
        self, mock_get_run, mock_resolve, mock_graph, *mocks
    ):
        # No capabilities on the workspace → RUN_READ gate rejects.
        mock_resolve.return_value = set()
        run = _mock_run()
        mock_get_run.return_value = run
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/runs/run-{run.id}/impact-graph", headers=_AUTH)
        assert resp.status_code == 403
        mock_graph.assert_not_called()


class TestCostEstimate:
    """GET /runs/{id}/cost-estimate — #871 run-page Cost tab read endpoint."""

    _ESTIMATE = {
        "currency": "USD",
        "total": {"min": 219.0, "max": 219.0},
        "previous": {"min": 73.0, "max": 73.0},
        "diff": {"min": 146.0, "max": 146.0},
        "resources": [
            {
                "address": "aws_instance.eu",
                "type": "aws_instance",
                "name": "eu",
                "change": "add",
                "monthly": {"min": 146.0, "max": 146.0},
            }
        ],
        "unpriced": [{"address": "random_pet.name", "type": "random_pet", "change": "add"}],
    }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_cost_estimate_with_read(
        self, mock_get_run, mock_resolve, mock_get_storage, *mocks
    ):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="applied")
        run.has_cost_estimate = True
        mock_get_run.return_value = run
        storage = AsyncMock()
        storage.get.return_value = json.dumps(self._ESTIMATE).encode()
        mock_get_storage.return_value = storage
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/runs/run-{run.id}/cost-estimate", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["type"] == "cost-estimates"
        assert data["attributes"]["currency"] == "USD"
        assert data["attributes"]["total"]["min"] == 219.0
        assert data["attributes"]["resources"][0]["address"] == "aws_instance.eu"
        assert data["relationships"]["run"]["data"]["id"] == f"run-{run.id}"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_cost_estimate_404_when_none(
        self, mock_get_run, mock_resolve, mock_get_storage, *mocks
    ):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run()
        run.has_cost_estimate = False  # run produced no cost estimate
        mock_get_run.return_value = run
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/runs/run-{run.id}/cost-estimate", headers=_AUTH)
        assert resp.status_code == 404
        mock_get_storage.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_cost_estimate_forbidden_without_read(
        self, mock_get_run, mock_resolve, mock_get_storage, *mocks
    ):
        mock_resolve.return_value = set()  # no capabilities → RUN_READ gate rejects
        run = _mock_run()
        run.has_cost_estimate = True
        mock_get_run.return_value = run
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/runs/run-{run.id}/cost-estimate", headers=_AUTH)
        assert resp.status_code == 403
        mock_get_storage.assert_not_called()


# ── Confirm Run ────────────────────────────────────────────────────────


class TestConfirmRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.confirm_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_confirm_with_write_perm(self, mock_get_run, mock_resolve, mock_confirm, *mocks):
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned")
        mock_get_run.return_value = run
        confirmed = _mock_run(status="confirmed")
        mock_confirm.return_value = confirmed

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/apply",
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.confirm_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_confirm_wrong_state_returns_409(
        self, mock_get_run, mock_resolve, mock_confirm, *mocks
    ):
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="queued")
        mock_get_run.return_value = run
        mock_confirm.side_effect = ValueError("Can only confirm planned")

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/apply",
                headers=_AUTH,
            )
        assert resp.status_code == 409

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.confirm_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_confirm_no_changes_returns_422(
        self, mock_get_run, mock_resolve, mock_confirm, *mocks
    ):
        """Confirm on a no-op plan must 422 — there is nothing to apply.

        Reconciler short-circuits this case directly to `applied`, so under
        normal conditions the endpoint never sees `planned` + has_changes=False.
        Defensive check guards against legacy data and races, and pairs with
        `is-confirmable=false` in the response so UI and API agree.
        """
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned")
        run.has_changes = False
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/apply",
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "no changes" in resp.json()["detail"].lower()
        # confirm_run service was NOT invoked — endpoint rejected before transition.
        mock_confirm.assert_not_called()


# ── Discard Run ────────────────────────────────────────────────────────


class TestDiscardRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.discard_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_discard_with_plan_perm(self, mock_get_run, mock_resolve, mock_discard, *mocks):
        mock_resolve.return_value = caps_for_level("plan")
        run = _mock_run(status="planned")
        mock_get_run.return_value = run
        mock_discard.return_value = _mock_run(status="discarded")

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/discard",
                headers=_AUTH,
            )
        assert resp.status_code == 200


# ── Cancel Run ─────────────────────────────────────────────────────────


class TestCancelRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.cancel_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_cancel_with_plan_perm(self, mock_get_run, mock_resolve, mock_cancel, *mocks):
        mock_resolve.return_value = caps_for_level("plan")
        run = _mock_run(status="planning")
        mock_get_run.return_value = run
        mock_cancel.return_value = _mock_run(status="canceled")

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/cancel",
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.cancel_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_cancel_terminal_returns_409(
        self, mock_get_run, mock_resolve, mock_cancel, *mocks
    ):
        mock_resolve.return_value = caps_for_level("plan")
        run = _mock_run(status="applied")
        mock_get_run.return_value = run
        mock_cancel.side_effect = ValueError("terminal")

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/cancel",
                headers=_AUTH,
            )
        assert resp.status_code == 409


# ── JSON Serialization ────────────────────────────────────────────────


class TestRunJsonSerialization:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_actions_block(self, mock_get_run, mock_resolve, *mocks):
        """Verify actions reflect run state."""
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="planned", auto_apply=False)
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        actions = resp.json()["data"]["attributes"]["actions"]
        assert actions["is-confirmable"] is True
        assert actions["is-discardable"] is True
        # A `planned` run (awaiting confirm/discard) is intentionally NOT
        # cancelable — the right actions are confirm or discard. Cancel
        # only applies to in-progress states.
        assert actions["is-cancelable"] is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_no_changes_hides_confirm_and_discard(self, mock_get_run, mock_resolve, *mocks):
        """Planned run with has_changes=False must not advertise confirm/discard.

        Frontend gates the buttons on these flags. If the backend says
        is-confirmable=true on a no-op plan, the user can click and trigger
        the state-upload 500 cycle. Keep both flags false (and the matching
        permission booleans) so the API and the UI present the same answer.
        """
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="planned", auto_apply=False)
        run.has_changes = False
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        attrs = resp.json()["data"]["attributes"]
        assert attrs["actions"]["is-confirmable"] is False
        assert attrs["actions"]["is-discardable"] is False
        assert attrs["permissions"]["can-apply"] is False
        assert attrs["permissions"]["can-discard"] is False

    @pytest.mark.parametrize(
        "status,expected",
        [
            ("pending", True),
            ("queued", True),
            ("planning", True),
            ("confirmed", True),
            ("applying", True),
            ("planned", False),  # awaiting confirm/discard
            ("applied", False),  # terminal
            ("errored", False),  # terminal
            ("canceled", False),  # terminal
            ("discarded", False),  # terminal
        ],
    )
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_is_cancelable_by_status(
        self,
        mock_get_run,
        mock_resolve,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
        status: str,
        expected: bool,
    ):
        """Cancelable flips per run state — only in-progress states allow cancel."""
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status=status, auto_apply=False)
        mock_get_run.return_value = run
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        assert resp.json()["data"]["attributes"]["actions"]["is-cancelable"] is expected

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_timestamps_rfc3339(self, mock_get_run, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run()
        run.created_at = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        ts = resp.json()["data"]["attributes"]["created-at"]
        assert ts == "2026-03-01T12:00:00Z"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_auto_apply_not_confirmable(self, mock_get_run, mock_resolve, *mocks):
        """Auto-apply runs in planned state are NOT confirmable."""
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="planned", auto_apply=True)
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        assert resp.json()["data"]["attributes"]["actions"]["is-confirmable"] is False


# ── CLI Apply Guard (VCS vs non-VCS remote workspaces) ────────────────


class TestCLIApplyGuard:
    """Test that CLI apply is blocked on VCS-connected remote workspaces
    but allowed on non-VCS remote workspaces (#58)."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_create_apply_blocked_on_vcs_remote_workspace(self, mock_resolve, *mocks):
        """Remote + VCS + plan_only=false → 422."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()  # VCS-connected

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        # A real `tofu apply` uploads a NON-speculative CV (#661): the run stays
        # apply-capable, so the VCS apply guard must still fire.
        _apply_cv = MagicMock()
        _apply_cv.speculative = False
        _apply_cv.workspace_id = ws.id
        mock_db.get = AsyncMock(return_value=_apply_cv)

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": False},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "VCS-connected" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_create_apply_blocked_even_with_spoofed_vcs_source(self, mock_resolve, *mocks):
        """Remote + VCS + CLI CV + source='vcs' spoofed → still 422."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        _apply_cv = MagicMock()
        _apply_cv.speculative = False
        _apply_cv.workspace_id = ws.id
        mock_db.get = AsyncMock(return_value=_apply_cv)

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": False, "source": "vcs"},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "VCS-connected" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_create_apply_allowed_on_non_vcs_remote_workspace(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        """Remote + no VCS + plan_only=false → 201 (CLI-driven workflow)."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.execution_mode = "agent"
        ws.vcs_connection_id = None  # No VCS

        run = _mock_run(ws_id=ws.id, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()
        # `workspace_id=ws.id`: run creation refuses a configuration version
        # belonging to another workspace (#2049), and a bare MagicMock id is a
        # foreign one. Without it these tests 404 before reaching the guard
        # they are about.
        mock_db.get.return_value = MagicMock(status="uploaded", workspace_id=ws.id)

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": False},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_create_plan_forced_on_vcs_remote_workspace(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        """Remote + VCS + plan_only=true → 201 (plan is always allowed)."""
        mock_resolve.return_value = caps_for_level("plan")
        ws = _mock_workspace()
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()

        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()
        # `workspace_id=ws.id`: run creation refuses a configuration version
        # belonging to another workspace (#2049), and a bare MagicMock id is a
        # foreign one. Without it these tests 404 before reaching the guard
        # they are about.
        mock_db.get.return_value = MagicMock(status="uploaded", workspace_id=ws.id)

        cv_id = uuid.uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}"}},
                            "configuration-version": {"data": {"id": f"cv-{cv_id}"}},
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_confirm_blocked_on_vcs_remote_workspace(
        self, mock_get_run, mock_resolve, *mocks
    ):
        """Confirm CLI run on VCS-connected remote workspace → 422."""
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned")
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()

        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/apply",
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "VCS-connected" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.confirm_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_confirm_allowed_for_ui_queued_vcs_run(
        self, mock_get_run, mock_resolve, mock_confirm, *mocks
    ):
        """Confirm UI-queued run on VCS-connected workspace → 200 (code from VCS)."""
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned")
        run.vcs_commit_sha = "abc123"  # Code was fetched from VCS
        mock_get_run.return_value = run
        confirmed = _mock_run(status="confirmed")
        mock_confirm.return_value = confirmed

        ws = _mock_workspace(ws_id=run.workspace_id)
        ws.execution_mode = "agent"
        ws.vcs_connection_id = uuid.uuid4()

        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/apply",
                headers=_AUTH,
            )
        assert resp.status_code == 200

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.confirm_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_confirm_allowed_on_non_vcs_remote_workspace(
        self, mock_get_run, mock_resolve, mock_confirm, *mocks
    ):
        """Confirm CLI run on non-VCS remote workspace → 200."""
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned")
        mock_get_run.return_value = run
        confirmed = _mock_run(status="confirmed")
        mock_confirm.return_value = confirmed

        ws = _mock_workspace(ws_id=run.workspace_id)
        ws.execution_mode = "agent"
        ws.vcs_connection_id = None  # No VCS

        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/v2/runs/run-{run.id}/actions/apply",
                headers=_AUTH,
            )
        assert resp.status_code == 200


# ── /plans/{id}/json-output (#280) ─────────────────────────────────────


class TestPlanJsonOutput:
    """The plan JSON is the full resolved plan, secrets included. It used to
    treat the plan UUID as a capability; go-tfe authenticates this endpoint
    (`Plans.ReadJSONOutput` builds its request with `client.NewRequest`), so it
    now takes an ordinary credential — and, since GHSA-gwwq-5v7q-h3f4, the
    PLAN-tier `state:read` capability rather than the read-tier `run:read`."""

    @pytest.fixture(autouse=True)
    def _can_read_the_run(self):
        with patch(
            "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
            new=AsyncMock(return_value=caps_for_level("plan")),
        ):
            yield

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_redirects_to_presigned_url_when_present(
        self, mock_get_run, mock_get_storage, *_mocks
    ):
        run = _mock_run()
        run.has_json_output = True
        mock_get_run.return_value = run

        mock_storage = AsyncMock()
        mock_storage.exists = AsyncMock(return_value=True)
        presigned = MagicMock()
        presigned.url = "https://storage.example/plans/x.json-output?sig=abc"
        mock_storage.presigned_get_url = AsyncMock(return_value=presigned)
        mock_get_storage.return_value = mock_storage

        app, _db = _make_app(_user())
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=_BASE, follow_redirects=False
        ) as c:
            resp = await c.get(f"/api/v2/plans/plan-{run.id}/json-output", headers=_AUTH)

        assert resp.status_code == 302
        assert resp.headers["location"] == presigned.url
        mock_storage.exists.assert_awaited_once_with(
            f"plans/{run.workspace_id}/{run.id}.json-output"
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_404_when_object_missing(self, mock_get_run, mock_get_storage, *_mocks):
        """Belt-and-braces: flag is True but the object is gone (retention deleted
        the artifact between the upload and now). Endpoint must 404, not 302 to
        a signed URL pointing at nothing."""
        run = _mock_run()
        run.has_json_output = True  # flag set; storage missing
        mock_get_run.return_value = run

        mock_storage = AsyncMock()
        mock_storage.exists = AsyncMock(return_value=False)
        mock_get_storage.return_value = mock_storage

        app, _db = _make_app(_user())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/plans/plan-{run.id}/json-output", headers=_AUTH)

        assert resp.status_code == 404
        mock_storage.exists.assert_awaited_once()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_fast_path_404_skips_storage_when_flag_false(
        self, mock_get_run, mock_get_storage, *_mocks
    ):
        """When `has_json_output=False`, the endpoint must return 404 without
        touching storage at all — that's the optimization the flag exists for."""
        run = _mock_run()
        run.has_json_output = False
        mock_get_run.return_value = run

        mock_storage = AsyncMock()
        mock_storage.exists = AsyncMock(return_value=True)  # would lie if asked
        mock_get_storage.return_value = mock_storage

        app, _db = _make_app(_user())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/plans/plan-{run.id}/json-output", headers=_AUTH)

        assert resp.status_code == 404
        mock_storage.exists.assert_not_called()
        mock_storage.presigned_get_url.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_a_user_without_run_read_is_refused(
        self, mock_get_run, mock_get_storage, *_mocks
    ):
        """The reason this endpoint stopped being capability-authorised: the
        plan JSON carries every resolved value, so reaching it must cost a
        permission on the workspace, not merely knowledge of a run id."""
        run = _mock_run()
        run.has_json_output = True
        mock_get_run.return_value = run
        mock_storage = AsyncMock()
        mock_get_storage.return_value = mock_storage

        app, _db = _make_app(_user())
        with patch(
            "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.get(f"/api/v2/plans/plan-{run.id}/json-output", headers=_AUTH)

        assert resp.status_code == 403
        mock_storage.presigned_get_url.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_404_for_unknown_plan(self, mock_get_run, *_mocks):
        mock_get_run.return_value = None
        app, _db = _make_app(_user())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/plans/plan-{uuid.uuid4()}/json-output", headers=_AUTH)
        assert resp.status_code == 404

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_the_read_tier_is_refused_the_plan_json(
        self, mock_get_run, mock_get_storage, *_mocks
    ):
        """GHSA-gwwq-5v7q-h3f4: the plan JSON is state-grade and must cost the
        PLAN tier, not the read tier.

        `read` holds `run:read` and not `state:read`, and the document embeds
        `prior_state.values` (the whole state in cleartext) plus the root
        variables' values, sensitive included — so a read-tier caller reaching it
        obtained exactly what `state:read` and the sensitive-variable masking
        exist to withhold.

        403, not 404: the finding is about authorization, and a 404 would mean
        the handler had already decided it was allowed to look.
        """
        run = _mock_run()
        run.has_json_output = True
        mock_get_run.return_value = run
        mock_storage = AsyncMock()
        mock_storage.exists = AsyncMock(return_value=True)  # would serve if asked
        mock_get_storage.return_value = mock_storage

        app, _db = _make_app(_user())
        with patch(
            "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
            new=AsyncMock(return_value=caps_for_level("read")),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url=_BASE, follow_redirects=False
            ) as c:
                resp = await c.get(f"/api/v2/plans/plan-{run.id}/json-output", headers=_AUTH)

        assert resp.status_code == 403
        mock_storage.exists.assert_not_called()
        mock_storage.presigned_get_url.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.get_storage")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_the_plan_tier_still_gets_the_plan_json(
        self, mock_get_run, mock_get_storage, *_mocks
    ):
        """The other half of the narrowing: `plan` holds `state:read`, so the
        tier that may download raw state may still read the plan JSON. Without
        this the refusal above would also pass if the endpoint simply broke."""
        run = _mock_run()
        run.has_json_output = True
        mock_get_run.return_value = run
        mock_storage = AsyncMock()
        mock_storage.exists = AsyncMock(return_value=True)
        presigned = MagicMock()
        presigned.url = "https://storage.example/plans/x.json-output?sig=abc"
        mock_storage.presigned_get_url = AsyncMock(return_value=presigned)
        mock_get_storage.return_value = mock_storage

        app, _db = _make_app(_user())
        with patch(
            "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
            new=AsyncMock(return_value=caps_for_level("plan")),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url=_BASE, follow_redirects=False
            ) as c:
                resp = await c.get(f"/api/v2/plans/plan-{run.id}/json-output", headers=_AUTH)

        assert resp.status_code == 302


# ── _plan_json json-output attribute gating (#280) ─────────────────────


class TestPlanJsonAttribute:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_attribute_present_when_uploaded(self, mock_get_run, mock_resolve, *_mocks):
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="planned")
        run.has_json_output = True
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/plans/plan-{run.id}", headers=_AUTH)

        attrs = resp.json()["data"]["attributes"]
        assert "json-output" in attrs
        # Canonical prefix, though the request above used the deprecated alias:
        # a URL we hand a client has to outlive that alias (#2368).
        assert attrs["json-output"].endswith(f"/api/tfe/v2/plans/{run.id}/json-output")

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_attribute_absent_when_not_uploaded(self, mock_get_run, mock_resolve, *_mocks):
        """Don't advertise a URL we know would 404. Older / errored / failed-upload
        runs must not carry the `json-output` attribute."""
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="planned")
        run.has_json_output = False
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/plans/plan-{run.id}", headers=_AUTH)

        attrs = resp.json()["data"]["attributes"]
        assert "json-output" not in attrs


class TestRetryRun:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_retry_attaches_latest_cv_when_source_has_none(
        self, mock_resolve, mock_get_run, mock_create_run, mock_queue, *mocks
    ):
        """#439: retrying a run whose CV is null falls back to the workspace's
        latest uploaded CV rather than faithfully copying the null forward."""
        mock_resolve.return_value = caps_for_level("plan")

        # Plan-only: this is about the CV fallback, and a plan-level role may
        # retry a plan-only run (#1599).
        original = _mock_run(status="errored", plan_only=True)
        original.configuration_version_id = None  # The bug
        mock_get_run.return_value = original

        ws = _mock_workspace(ws_id=original.workspace_id)
        new_run = _mock_run(status="pending", ws_id=ws.id)
        mock_create_run.return_value = new_run
        mock_queue.return_value = new_run

        latest_cv_id = uuid.uuid4()
        cv_result = MagicMock()
        cv_result.scalar_one_or_none.return_value = latest_cv_id

        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws
        mock_db.execute.return_value = cv_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/runs/run-{original.id}/actions/retry",
                headers=_AUTH,
            )

        assert resp.status_code == 201
        assert mock_create_run.await_args.kwargs["configuration_version_id"] == latest_cv_id

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_retry_rejects_when_workspace_has_no_cv(
        self, mock_resolve, mock_get_run, mock_create_run, *mocks
    ):
        """If the source run has no CV AND the workspace has never had one
        uploaded, the retry is rejected with 422 (nothing the runner could do)."""
        mock_resolve.return_value = caps_for_level("plan")

        # Plan-only: this is about the CV fallback, and a plan-level role may
        # retry a plan-only run (#1599).
        original = _mock_run(status="errored", plan_only=True)
        original.configuration_version_id = None
        mock_get_run.return_value = original

        ws = _mock_workspace(ws_id=original.workspace_id)
        cv_result = MagicMock()
        cv_result.scalar_one_or_none.return_value = None

        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws
        mock_db.execute.return_value = cv_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/runs/run-{original.id}/actions/retry",
                headers=_AUTH,
            )

        assert resp.status_code == 422
        mock_create_run.assert_not_called()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_retried_destroy_is_still_a_destroy(
        self, mock_resolve, mock_get_run, mock_create_run, mock_queue, *mocks
    ):
        """#1599: retry queued a failed destroy as an ordinary apply of the same
        configuration, because the destroy flag was never passed on. Both ways
        round: a destroy stays a destroy, and an ordinary run stays ordinary."""
        mock_resolve.return_value = caps_for_level("admin")

        original = _mock_run(status="errored")
        mock_get_run.return_value = original

        ws = _mock_workspace(ws_id=original.workspace_id)
        new_run = _mock_run(status="pending", ws_id=ws.id)
        mock_create_run.return_value = new_run
        mock_queue.return_value = new_run

        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws
        # Retry resolves the workspace's latest CV and 422s without one.
        # Previously satisfied by accident: a bare AsyncMock returned a
        # truthy coroutine here. Say it explicitly.
        cv_result = MagicMock()
        cv_result.scalar_one_or_none.return_value = uuid.uuid4()
        mock_db.execute.return_value = cv_result

        for is_destroy in (True, False):
            original.is_destroy = is_destroy
            mock_create_run.reset_mock()
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    f"/api/terrapod/v1/runs/run-{original.id}/actions/retry",
                    headers=_AUTH,
                )
            assert resp.status_code == 201, is_destroy
            assert mock_create_run.await_args.kwargs["is_destroy"] is is_destroy


class TestRetryResolvesACompositeFromTheWorkspace:
    """What a COMPOSITE retry asks for, which nothing drove before (#2621).

    The bulk menu requires `planApplyEnabled && configureEnabled` to offer Retry
    on a composite run, and `docs/getting-started.md` stated that as the SERVER's
    rule. It is not: the route deliberately does not carry the composite flag
    forward, so the shape is resolved from the workspace's CURRENT
    `configure_after_apply`, and `require_run_operations` then demands the flags
    for whatever shape that resolved to. The two rules therefore agree only while
    the workspace still declares the composite -- and they were asserted to agree
    in prose and nowhere else.

    The UI is the stricter of the two, so it fails closed and nobody is offered an
    action the server refuses. That is worth keeping AS a measurement rather than
    as a claim, which is what these are.
    """

    async def _retry(self, *, is_configure: bool, configure_after_apply: bool):
        original = _mock_run(status="errored")
        original.is_destroy = False
        original.is_configure = is_configure
        original.configure_after_apply = configure_after_apply
        original.ansible_limit = ""
        original.playbook = ""
        ws = _mock_workspace(ws_id=original.workspace_id)
        new_run = _mock_run(status="pending", ws_id=ws.id)
        create = AsyncMock(return_value=new_run)
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch(
                "terrapod.api.routers.runs.run_service.get_run", AsyncMock(return_value=original)
            ),
            patch("terrapod.api.routers.runs.run_service.create_run", create),
            patch(
                "terrapod.api.routers.runs.run_service.queue_run", AsyncMock(return_value=new_run)
            ),
            patch(
                "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
                AsyncMock(return_value=caps_for_level("admin")),
            ),
        ):
            app, mock_db = _make_app(_user())
            mock_db.get.return_value = ws
            cv_result = MagicMock()
            cv_result.scalar_one_or_none.return_value = uuid.uuid4()
            mock_db.execute.return_value = cv_result
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    f"/api/terrapod/v1/runs/run-{original.id}/actions/retry", headers=_AUTH
                )
        return resp, create

    async def test_a_composite_retry_does_not_carry_its_own_configure_flags(self):
        """So the workspace decides the shape, not the run being retried."""
        resp, create = await self._retry(is_configure=True, configure_after_apply=True)
        assert resp.status_code == 201
        kwargs = create.await_args.kwargs
        assert kwargs["is_configure"] is False, (
            "a composite carried its standalone flag forward, which pins the retry "
            "to a shape the workspace may no longer declare"
        )
        assert "configure_after_apply" not in kwargs, (
            "passing it would pin the retry to the setting at the time of the "
            "original run; the resolver reads the workspace instead"
        )

    async def test_a_standalone_configure_retry_does_carry_its_flag(self):
        """The asymmetry is the point, and only the pair pins it.

        A standalone configure that dropped the flag would come back as an
        ordinary apply -- refused on a configure-only workspace, and an apply
        nobody asked for on a workspace with both.
        """
        resp, create = await self._retry(is_configure=True, configure_after_apply=False)
        assert resp.status_code == 201
        assert create.await_args.kwargs["is_configure"] is True

    async def test_a_plain_run_retry_asks_for_no_configure_at_all(self):
        resp, create = await self._retry(is_configure=False, configure_after_apply=False)
        assert resp.status_code == 201
        assert create.await_args.kwargs["is_configure"] is False


class TestTheRuleTheBulkMenuRestates:
    """`require_run_operations` per resolved shape, which is what the menu mirrors.

    Driven directly rather than through the route because the route patches
    `create_run`, and this is the rule INSIDE it. Together with the class above
    -- which pins what the route hands it -- the pair is what makes the menu's
    rule checkable instead of a sentence in a doc.
    """

    @staticmethod
    def _ws(*, plan_apply: bool, configure: bool, helm: bool = False):
        return SimpleNamespace(
            id=uuid.uuid4(),
            plan_apply_enabled=plan_apply,
            configure_enabled=configure,
            helm_enabled=False,
        )

    @pytest.mark.parametrize(
        ("shape", "plan_apply", "configure", "allowed"),
        [
            # (is_configure, configure_after_apply)
            ((False, False), True, False, True),  # plain run: configure is irrelevant
            ((False, False), False, True, False),
            ((True, False), False, True, True),  # standalone configure: plan/apply irrelevant
            ((True, False), True, False, False),
            ((True, True), True, True, True),  # composite: BOTH
            ((True, True), True, False, False),
            ((True, True), False, True, False),
        ],
    )
    def test_the_rule_per_shape(self, shape, plan_apply, configure, allowed):
        from terrapod.services import workspace_settings

        ws = self._ws(plan_apply=plan_apply, configure=configure)
        call = lambda: workspace_settings.require_run_operations(  # noqa: E731
            ws, is_configure=shape[0], configure_after_apply=shape[1]
        )
        if allowed:
            call()
        else:
            with pytest.raises(ValueError):
                call()

    def test_a_composite_needs_plan_apply_too_which_a_standalone_does_not(self):
        """The one asymmetry the menu's single rule flattens.

        A standalone configure on a workspace with plan/apply OFF is permitted;
        a composite on the same workspace is not. The menu requires both for a
        composite and configure-only for a standalone, which matches -- it is the
        case where the WORKSPACE has since dropped `configure_after_apply` that
        the two part company, and there the server is the more permissive.
        """
        from terrapod.services import workspace_settings

        ws = self._ws(plan_apply=False, configure=True)
        workspace_settings.require_run_operations(
            ws, is_configure=True, configure_after_apply=False
        )
        with pytest.raises(ValueError):
            workspace_settings.require_run_operations(
                ws, is_configure=True, configure_after_apply=True
            )


class TestRetryNeedsWhatCreatingTheRunNeeds:
    """#1599: retry checked `run:cancel`, a plan-tier capability, so a
    plan-level role could retry an apply-capable run and, on a workspace that
    auto-applies, apply it. A retry is a new run, so it now needs exactly what
    creating that run would."""

    async def _retry(
        self, caps: frozenset[str], *, plan_only: bool = False, is_destroy: bool = False
    ):
        original = _mock_run(status="errored", plan_only=plan_only)
        original.is_destroy = is_destroy
        ws = _mock_workspace(ws_id=original.workspace_id)
        new_run = _mock_run(status="pending", ws_id=ws.id)
        create = AsyncMock(return_value=new_run)
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch(
                "terrapod.api.routers.runs.run_service.get_run", AsyncMock(return_value=original)
            ),
            patch("terrapod.api.routers.runs.run_service.create_run", create),
            patch(
                "terrapod.api.routers.runs.run_service.queue_run", AsyncMock(return_value=new_run)
            ),
            patch(
                "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
                AsyncMock(return_value=caps),
            ),
        ):
            app, mock_db = _make_app(_user())
            mock_db.get.return_value = ws
            # Retry resolves the workspace's latest CV and 422s without one.
            # Previously satisfied by accident: a bare AsyncMock returned a
            # truthy coroutine from scalar_one_or_none(). Say it explicitly.
            cv_result = MagicMock()
            cv_result.scalar_one_or_none.return_value = uuid.uuid4()
            mock_db.execute.return_value = cv_result
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    f"/api/terrapod/v1/runs/run-{original.id}/actions/retry", headers=_AUTH
                )
        return resp, create

    async def test_a_plan_level_role_retries_a_plan_only_run(self):
        """The case #1599 is about: a one-off errored speculative plan."""
        resp, create = await self._retry(caps_for_level("plan"), plan_only=True)
        assert resp.status_code == 201
        create.assert_awaited_once()

    async def test_a_plan_level_role_cannot_retry_an_apply_capable_run(self):
        resp, create = await self._retry(caps_for_level("plan"))
        assert resp.status_code == 403
        assert "run:apply" in resp.text
        create.assert_not_called()

    async def test_a_plan_level_role_cannot_retry_a_destroy(self):
        resp, create = await self._retry(caps_for_level("plan"), is_destroy=True)
        assert resp.status_code == 403
        create.assert_not_called()

    async def test_a_write_level_role_retries_an_apply_capable_run(self):
        resp, create = await self._retry(caps_for_level("write"))
        assert resp.status_code == 201
        create.assert_awaited_once()

    async def test_apply_without_apply_destroy_cannot_retry_a_destroy(self):
        resp, create = await self._retry(
            frozenset({cap.RUN_APPLY, cap.RUN_READ, cap.WORKSPACE_READ}), is_destroy=True
        )
        assert resp.status_code == 403
        assert "run:apply-destroy" in resp.text
        create.assert_not_called()

    async def test_run_cancel_alone_no_longer_retries_anything(self):
        """The old gate: discard and cancel still need it, retry doesn't ride on it."""
        resp, create = await self._retry(
            frozenset({cap.RUN_CANCEL, cap.RUN_READ, cap.WORKSPACE_READ}), plan_only=True
        )
        assert resp.status_code == 403
        create.assert_not_called()


class TestGranularCapabilityEnforcement:
    """A capability set that matches NO preset is enforced per-gate — the
    granularity capability RBAC exists to enable (levels cannot express
    'plan but not apply and not cancel'). #585."""

    _GRANULAR = frozenset({cap.RUN_PLAN, cap.RUN_READ})  # no run:apply, no run:cancel

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_granular_role_can_plan(self, mock_resolve, mock_create_run, mock_queue, *mocks):
        mock_resolve.return_value = self._GRANULAR
        ws = _mock_workspace()
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = result
        mock_db.refresh = AsyncMock()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {"workspace": {"data": {"id": f"ws-{ws.id}"}}},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_granular_role_cannot_apply(self, mock_resolve, *mocks):
        # Same set that passed plan — but an apply run needs run:apply, which
        # this role lacks. A 'plan' LEVEL would also block apply; the point is
        # this set is NOT a level (it also lacks lock/state-read/cancel), yet
        # each gate is enforced on its own capability.
        mock_resolve.return_value = self._GRANULAR
        ws = _mock_workspace()
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = result
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {},
                        "relationships": {"workspace": {"data": {"id": f"ws-{ws.id}"}}},
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 403
        assert "run:apply" in resp.json()["detail"]


# ── List workspace runs: pagination meta (#862) ─────────────────────────


def _ws_lookup_db(ws):
    """Mock DB whose _get_workspace execute() returns ws."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = ws
    db = AsyncMock()
    db.execute.return_value = result
    return db


class TestListRunsPagination:
    """Runs are the deliberate exception to 'absent → full list': run history
    grows unbounded, so this endpoint keeps a bounded default page but now
    always emits meta.pagination so a client can page the full history.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.count_workspace_runs")
    @patch("terrapod.api.routers.runs.run_service.list_workspace_runs")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_list_emits_meta(self, mock_resolve, mock_list, mock_count, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        mock_list.return_value = [_mock_run(ws_id=ws.id) for _ in range(2)]
        mock_count.return_value = 45  # more than one page exists

        app, _ = _make_app(_user(), mock_db=_ws_lookup_db(ws))
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/v2/workspaces/ws-{ws.id}/runs?page[size]=2&page[number]=3",
                headers=_AUTH,
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["data"]) == 2
        assert body["meta"]["pagination"] == {
            "current-page": 3,
            "page-size": 2,
            "total-count": 45,
            "total-pages": 23,  # ceil(45/2)
        }
        # The service was asked for page 3 at size 2.
        assert mock_list.await_args.args[2:] == (3, 2)

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.count_workspace_runs")
    @patch("terrapod.api.routers.runs.run_service.list_workspace_runs")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_default_page_size_is_bounded(self, mock_resolve, mock_list, mock_count, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        mock_list.return_value = []
        mock_count.return_value = 0

        app, _ = _make_app(_user(), mock_db=_ws_lookup_db(ws))
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}/runs", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        # Absent params → bounded default of 20 (NOT the full history).
        assert mock_list.await_args.args[2:] == (1, 20)
        assert resp.json()["meta"]["pagination"]["page-size"] == 20

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.count_workspace_runs")
    @patch("terrapod.api.routers.runs.run_service.list_workspace_runs")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_page_size_zero_falls_back_to_default(
        self, mock_resolve, mock_list, mock_count, *mocks
    ):
        # Unlike the bounded-collection endpoints, page[size]=0 here must NOT
        # dump all history — it clamps to the default page.
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        mock_list.return_value = []
        mock_count.return_value = 0

        app, _ = _make_app(_user(), mock_db=_ws_lookup_db(ws))
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/workspaces/ws-{ws.id}/runs?page[size]=0", headers=_AUTH)

        assert resp.status_code == 200, resp.text
        assert mock_list.await_args.args[2:] == (1, 20)


class TestHeldConditionalRunIsActionable:
    """A conditional run that was held must offer the action that resolves it.

    `create_run` sets `run.auto_apply = True` for *every* non-`never` mode, so
    keying `is-confirmable` off that boolean hid Confirm on exactly the runs
    that need it: a `create_update` run correctly held back because its plan
    contained a destroy rendered the "held" banner and then no button, in the
    UI, the SDK and MCP alike — while `confirm_run` (which only checks
    `status == "planned"`) would have accepted it. The flagship feature failed
    at the moment it exists for (#1294).
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_a_held_conditional_run_is_confirmable(self, mock_get_run, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned", auto_apply=True)
        run.auto_apply_mode = "create_update"
        run.auto_apply_declined_reason = "2 to destroy"
        run.has_changes = True
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        attrs = resp.json()["data"]["attributes"]
        assert attrs["actions"]["is-confirmable"] is True, (
            "a held run must offer the one action that resolves it"
        )
        assert attrs["permissions"]["can-apply"] is True

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_an_always_run_still_hides_confirm(self, mock_get_run, mock_resolve, *mocks):
        """The behaviour that must NOT change: an `always` run applies itself,
        so offering Confirm would be offering to do what is already happening."""
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned", auto_apply=True)
        run.auto_apply_mode = "always"
        run.has_changes = True
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        assert resp.json()["data"]["attributes"]["actions"]["is-confirmable"] is False

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_a_no_op_conditional_run_is_still_not_confirmable(
        self, mock_get_run, mock_resolve, *mocks
    ):
        """The has_changes guard is unaffected — a no-op plan stays
        unconfirmable regardless of mode, or we hand the user the
        state-upload 500 path."""
        mock_resolve.return_value = caps_for_level("write")
        run = _mock_run(status="planned", auto_apply=True)
        run.auto_apply_mode = "create"
        run.has_changes = False
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        assert resp.json()["data"]["attributes"]["actions"]["is-confirmable"] is False


class TestExecutingPoolSerialisation:
    """#1231 exposes the pool that ran a run, and the UI builds its pool link
    from the `apool-` prefix. `_mock_run` never set `pool_id`, so every test in
    this file serialised it from a MagicMock — a repr, not an id — and nothing
    noticed (#1297)."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_the_executing_pool_is_a_prefixed_id(self, mock_get_run, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        pool_id = uuid.uuid4()
        run = _mock_run(status="applied", pool_id=pool_id)
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        body = resp.json()["data"]
        assert body["attributes"]["agent-pool-id"] == f"apool-{pool_id}"
        assert body["attributes"]["candidate-agent-pool-ids"] == [f"apool-{pool_id}"]
        # The relationship is the canonical link form; the attribute above is
        # the back-compat projection of it (#1063).
        assert body["relationships"]["agent-pool"]["data"]["id"] == f"apool-{pool_id}"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_a_run_with_no_pool_serialises_null_not_a_repr(
        self, mock_get_run, mock_resolve, *mocks
    ):
        """A local-execution run genuinely has no pool. `null` says that;
        `apool-<MagicMock id=...>` says something the UI would try to link to."""
        mock_resolve.return_value = caps_for_level("read")
        run = _mock_run(status="applied")
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        body = resp.json()["data"]
        assert body["attributes"]["agent-pool-id"] is None
        assert body["attributes"]["candidate-agent-pool-ids"] == []
        assert body["relationships"]["agent-pool"]["data"] is None

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.api.routers.runs.run_service.get_run")
    async def test_the_candidate_set_carries_every_pool(self, mock_get_run, mock_resolve, *mocks):
        """A multi-pool run (#960) shows where it ran AND where it could have."""
        mock_resolve.return_value = caps_for_level("read")
        primary, fallback = uuid.uuid4(), uuid.uuid4()
        run = _mock_run(status="applied", pool_id=primary, pool_extra_ids=[str(fallback)])
        mock_get_run.return_value = run

        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/v2/runs/run-{run.id}", headers=_AUTH)

        attrs = resp.json()["data"]["attributes"]
        assert attrs["agent-pool-id"] == f"apool-{primary}"
        assert set(attrs["candidate-agent-pool-ids"]) == {f"apool-{primary}", f"apool-{fallback}"}


class TestAConfigurationVersionMustBelongToTheWorkspace:
    """Run creation took the relationship on trust (#2049).

    A run could be created pinning another workspace's configuration version, or
    one that does not exist at all -- leaving `configuration_version_id` pointing
    at nothing.

    Not exploitable today, because the archive key is built from
    `run.workspace_id` rather than from the CV, so a foreign id simply does not
    resolve. It is one refactor away from executing another workspace's code
    under this workspace's identity -- and since per-workspace cloud identity,
    under its cloud credentials.

    404 for both the missing and the foreign case rather than 422 for the
    mismatch: a caller who may not read the other workspace should not learn
    from the status code that the id exists.
    """

    def _ws(self):
        return _mock_workspace()

    async def _post(self, cv_row):
        """POST a run pinning a CV, with `db.get` answering `cv_row`."""
        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch(
                "terrapod.api.routers.runs.resolve_workspace_capabilities_for",
                return_value=caps_for_level("write"),
            ),
        ):
            ws = self._ws()
            app, mock_db = _make_app(_user())
            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = ws
            mock_db.execute.return_value = mock_result
            mock_db.refresh = AsyncMock()
            mock_db.get = AsyncMock(return_value=cv_row(ws))

            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                return await c.post(
                    "/api/v2/runs",
                    json={
                        "data": {
                            "attributes": {"plan-only": True},
                            "relationships": {
                                "workspace": {"data": {"id": f"ws-{ws.id}"}},
                                "configuration-version": {"data": {"id": f"cv-{uuid.uuid4()}"}},
                            },
                        }
                    },
                    headers=_AUTH,
                )

    async def test_a_configuration_version_from_another_workspace_is_refused(self):
        other = uuid.uuid4()
        resp = await self._post(
            lambda ws: MagicMock(speculative=True, workspace_id=other, status="uploaded")
        )
        assert resp.status_code == 404
        assert "not found for this workspace" in resp.json()["detail"]

    async def test_a_configuration_version_that_does_not_exist_is_refused(self):
        """It used to pass straight through, leaving the run's
        `configuration_version_id` pointing at nothing -- which the runner then
        404s on when it fetches the archive, one layer too late to say why."""
        resp = await self._post(lambda _ws: None)
        assert resp.status_code == 404

    async def test_the_two_cases_are_INDISTINGUISHABLE(self):
        """The reason it is 404 and not 422.

        A different status for "exists but is not yours" would let a caller
        enumerate configuration-version ids across workspaces one request at a
        time.
        """
        other = uuid.uuid4()
        foreign = await self._post(
            lambda ws: MagicMock(speculative=True, workspace_id=other, status="uploaded")
        )
        missing = await self._post(lambda _ws: None)
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json()["detail"] == missing.json()["detail"]

    async def test_the_workspaces_own_configuration_version_is_accepted(self):
        """The contrast, and the shape every CLI plan sends. A refusal that
        caught this would break `tofu plan` against every workspace."""
        with (
            patch(
                "terrapod.api.routers.runs.run_service.create_run", new_callable=AsyncMock
            ) as create,
            patch(
                "terrapod.api.routers.runs.run_service.queue_run", new_callable=AsyncMock
            ) as queue,
        ):
            ws_holder = {}

            def _row(ws):
                ws_holder["ws"] = ws
                return MagicMock(speculative=True, workspace_id=ws.id, status="uploaded")

            run = _mock_run(ws_id=uuid.uuid4(), plan_only=True, status="queued")
            create.return_value = run
            queue.return_value = run
            resp = await self._post(_row)
        assert resp.status_code == 201, resp.text


class TestPlanApplyDeclarationIsEnforcedOnTheRoute:
    """A workspace declaring no plan/apply operation refuses a run (#2116).

    Driven as a REQUEST with the real `create_run`, deliberately. Every other
    test in this file patches `run_service.create_run` out, so none of them can
    see the guard at all -- and the fix here is "the chokepoint refuses and the
    route translates", which only a request exercises.

    Note the assertion is on the DETAIL, not just the status. This route has
    another 422 (no uploaded configuration version), so a status-only
    assertion would pass for a reason unrelated to the change.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.run_service.ha_role.ensure_leader", new_callable=AsyncMock)
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_configure_only_workspace_is_refused_with_422(
        self, mock_resolve, _leader, *mocks
    ):
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.plan_apply_enabled = False

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 422
        detail = resp.json()["errors"][0]["detail"]
        assert "plan-apply-enabled" in detail, (
            f"422 for the wrong reason — got {detail!r}. The refusal has to name the "
            "column an operator would change."
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_plan_apply_workspace_is_unaffected(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        """The contrast, and the thing Terraform/OpenTofu users are owed: a
        workspace that declares plan/apply is untouched by any of this."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        run = _mock_run(ws_id=ws.id, plan_only=True, status="queued")
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201


# ── Retry only the outstanding hosts (#1973) ───────────────────────────────


@patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
@patch("terrapod.api.app.init_redis")
@patch("terrapod.api.app.init_db")
@pytest.mark.asyncio
class TestRetryOnlyOutstandingHosts:
    """`{"only-outstanding-hosts": true}` on `actions/retry` (#1973).

    An option on the existing action rather than a route of its own: the route,
    its RBAC (`_retry_capability`, which already routes a configure through the
    shared producer), its terminal-state check, the SDK method and the MCP tool
    all already exist and already carry a configure's fields forward. What was
    missing is only narrowing the limit to the hosts that still need it.
    """

    def _configure_run(self, **kw):
        kw.setdefault("status", "errored")
        run = _mock_run(**kw)
        run.is_configure = True
        run.ansible_limit = "web1:web2:web3"
        run.playbook = "site.yml"
        return run

    def _app_for(self, run):
        ws = _mock_workspace(ws_id=run.workspace_id)
        app, mock_db = _make_app(_user())
        mock_db.get.return_value = ws
        # `_mock_run` leaves the CV null, so the route's #439 fallback looks up
        # the workspace's latest uploaded one. Without an answer here every
        # retry 422s on "nothing to retry against" -- a refusal about the
        # fixture rather than about anything this class is testing.
        cv = MagicMock()
        cv.scalar_one_or_none.return_value = uuid.uuid4()
        mock_db.execute = AsyncMock(return_value=cv)
        return app, mock_db

    async def _retry(self, app, run, body=None):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            return await c.post(
                f"/api/terrapod/v1/runs/run-{run.id}/actions/retry",
                headers=_AUTH,
                json=body,
            )

    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs._get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.services.configure_recovery.outstanding_hosts")
    async def test_the_limit_becomes_the_remainder(
        self, mock_outstanding, mock_resolve, mock_get_run, mock_create, mock_queue, *_
    ):
        """The new run carries ONLY the outstanding hosts as its limit."""
        mock_resolve.return_value = caps_for_level("admin")
        run = self._configure_run()
        mock_get_run.return_value = run
        mock_outstanding.return_value = ["web1", "web3"]
        app, _db = self._app_for(run)
        new = _mock_run(status="pending", ws_id=run.workspace_id)
        mock_create.return_value = new
        mock_queue.return_value = new

        resp = await self._retry(app, run, {"only-outstanding-hosts": True})

        assert resp.status_code == 201
        kwargs = mock_create.await_args.kwargs
        assert kwargs["ansible_limit"] == "web1:web3"
        assert kwargs["playbook"] == "site.yml"
        assert "2 outstanding host(s)" in kwargs["message"]

    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs._get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.services.configure_recovery.outstanding_hosts")
    async def test_an_empty_remainder_is_refused(
        self, mock_outstanding, mock_resolve, mock_get_run, mock_create, *_
    ):
        """**The mutation target of this whole feature.**

        An empty `ansible_limit` means the workspace's own default, so falling
        through here would silently re-run the WHOLE inventory -- the opposite
        of what was asked, and the one outcome a remainder retry exists to
        prevent. It also covers the unreadable-artifact case, where the
        remainder is empty by design rather than because the work is done.
        """
        mock_resolve.return_value = caps_for_level("admin")
        run = self._configure_run()
        mock_get_run.return_value = run
        mock_outstanding.return_value = []
        app, _db = self._app_for(run)

        resp = await self._retry(app, run, {"only-outstanding-hosts": True})

        assert resp.status_code == 422
        assert "no outstanding hosts" in resp.json()["detail"]
        mock_create.assert_not_called()

    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs._get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_non_configure_run_is_refused(
        self, mock_resolve, mock_get_run, mock_create, *_
    ):
        """There are no hosts to narrow to, so this is a 422 naming the field
        rather than a retry that quietly ignores the option."""
        mock_resolve.return_value = caps_for_level("admin")
        run = _mock_run(status="errored")  # is_configure stays False
        mock_get_run.return_value = run
        app, _db = self._app_for(run)

        resp = await self._retry(app, run, {"only-outstanding-hosts": True})

        assert resp.status_code == 422
        # The DISTINGUISHING clause, not just the field name. Both refusals
        # mention `only-outstanding-hosts` -- the empty-remainder one says
        # "retry without it" -- so asserting the name alone passed even with
        # this refusal deleted, because the request then fell through to the
        # other one and 422'd for a different reason. A mutation check is what
        # found that; reading the test did not.
        assert "configured no hosts" in resp.json()["detail"]
        mock_create.assert_not_called()

    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs._get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.services.configure_recovery.outstanding_hosts")
    async def test_a_composite_retries_as_a_standalone_configure(
        self, mock_outstanding, mock_resolve, mock_get_run, mock_create, mock_queue, *_
    ):
        """A composite's apply already landed, so the hosts are all that is left.

        Without this the ordinary retry path would compute
        `is_configure and not configure_after_apply` -> False and queue an
        ordinary APPLY of the same configuration -- an infrastructure change
        nobody asked for, in answer to "configure the hosts you missed".
        """
        mock_resolve.return_value = caps_for_level("admin")
        run = self._configure_run()
        run.configure_after_apply = True
        mock_get_run.return_value = run
        mock_outstanding.return_value = ["db1"]
        app, _db = self._app_for(run)
        new = _mock_run(status="pending", ws_id=run.workspace_id)
        mock_create.return_value = new
        mock_queue.return_value = new

        resp = await self._retry(app, run, {"only-outstanding-hosts": True})

        assert resp.status_code == 201
        assert mock_create.await_args.kwargs["is_configure"] is True
        assert mock_create.await_args.kwargs["ansible_limit"] == "db1"

    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs._get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.services.configure_recovery.outstanding_hosts")
    async def test_a_canceled_configure_retries_to_its_remainder(
        self, mock_outstanding, mock_resolve, mock_get_run, mock_create, mock_queue, *_
    ):
        """A cancelled configure IS a partial configure, so the same
        subtraction resumes it (the 2026-10-07 decision on #1973). The
        scheduler deliberately does not -- that would override whoever
        cancelled it -- but a person asking for it by hand is different."""
        mock_resolve.return_value = caps_for_level("admin")
        run = self._configure_run(status="canceled")
        mock_get_run.return_value = run
        mock_outstanding.return_value = ["web2"]
        app, _db = self._app_for(run)
        new = _mock_run(status="pending", ws_id=run.workspace_id)
        mock_create.return_value = new
        mock_queue.return_value = new

        resp = await self._retry(app, run, {"only-outstanding-hosts": True})

        assert resp.status_code == 201
        assert mock_create.await_args.kwargs["ansible_limit"] == "web2"

    @pytest.mark.parametrize(
        "body",
        [None, {}, {"only-outstanding-hosts": False}, {"only-outstanding-hosts": "yes"}, []],
        ids=["no-body", "empty", "false", "a-string", "not-an-object"],
    )
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs._get_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    @patch("terrapod.services.configure_recovery.outstanding_hosts")
    async def test_only_a_literal_true_opts_in(
        self,
        mock_outstanding,
        mock_resolve,
        mock_get_run,
        mock_create,
        mock_queue,
        _db_i,
        _redis,
        _storage,
        body,
    ):
        """Anything but `true` keeps the pre-#1973 behaviour: a FULL retry.

        Both directions matter. A caller who sends the key as a string must not
        silently get a full retry when they asked for a narrow one -- but they
        must not get a NARROWED one off a truthy string either, because the
        remainder is computed from an artifact and a wrong reading of intent
        here changes which hosts a playbook touches.
        """
        mock_resolve.return_value = caps_for_level("admin")
        run = self._configure_run()
        mock_get_run.return_value = run
        app, _db = self._app_for(run)
        new = _mock_run(status="pending", ws_id=run.workspace_id)
        mock_create.return_value = new
        mock_queue.return_value = new

        resp = await self._retry(app, run, body)

        assert resp.status_code == 201
        assert mock_create.await_args.kwargs["ansible_limit"] == "web1:web2:web3"
        mock_outstanding.assert_not_called()


class TestThePlaybookAllowListRefusesAConfigureOnTheRoute:
    """A configure outside the workspace's allow-list is refused (#2527).

    Driven as a REQUEST with the real `create_run`, for the reason the locked
    class below gives: the fix is "the chokepoint refuses and the route
    translates", and only a request exercises both halves. A test that calls
    `require_allowed_playbook` passes with the `create_run` call deleted AND
    with the exception left out of the route's translation tuple -- which would
    turn a 422 into a 500.

    The DETAIL is asserted, not just the status: a status-only assertion passes
    for an unrelated 422, of which this route has many.
    """

    @staticmethod
    def _app_for(ws):
        app, mock_db = _make_app(_user())
        result = MagicMock()
        result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = result
        # `create_run` reads the configuration version with `db.get`, and on an
        # AsyncMock that returns a mock whose `speculative` is TRUTHY -- so the
        # configure would be refused as speculative before the allow-list is
        # reached, which reads as this test failing for its own reason.
        cv = MagicMock()
        cv.speculative = False
        mock_db.get.return_value = cv
        # And the EE selection, for the same class of reason: the workspace
        # fixture leaves `ansible_execution_environment` a truthy auto-mock, so
        # `create_run` refuses it as an EE this deployment does not publish --
        # a 422 about the wrong thing entirely, which reads as the allow-list
        # test failing for its own reason.
        ws.ansible_execution_environment = ""
        return app

    @staticmethod
    def _body(attrs, ws):
        return {
            "data": {
                "attributes": attrs,
                "relationships": {
                    "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                },
            }
        }

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.run_service.ha_role.ensure_leader", new_callable=AsyncMock)
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_playbook_outside_the_list_is_422_naming_the_allowed_values(
        self, mock_resolve, _leader, *mocks
    ):
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.configure_enabled = True
        ws.helm_enabled = False
        ws.playbooks = ["release.yml"]
        ws.default_playbook = "release.yml"
        app = self._app_for(ws)

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v1/runs",
                json=self._body({"is-configure": True, "playbook": "ops/drain-node.yml"}, ws),
                headers=_AUTH,
            )

        assert resp.status_code == 422, (
            f"expected 422, got {resp.status_code} ({resp.text}). A 500 here means the "
            "refusal is not in the route's translation tuple."
        )
        detail = resp.json()["errors"][0]["detail"]
        assert "'ops/drain-node.yml'" in detail, detail
        assert "'release.yml'" in detail, (
            f"the refusal does not say what IS allowed -- got {detail!r}. Without the "
            "allowed values the caller cannot act on it, which is the whole reason the "
            "list beats a typo'd free-text box."
        )

    # The ACCEPT direction is deliberately not here, and that is worth stating
    # rather than leaving as a gap. It needs the whole happy-path mock stack
    # (pool set, EE resolution, version pinning, the inventory artifact) for a
    # property that is already pinned twice over: at the service tier by
    # `tests/services/test_playbooks_allowlist.py`
    # (`test_an_allowed_playbook_passes`, `test_an_empty_list_is_a_no_op`,
    # `test_the_bare_configure_path_is_checked_through_the_default`), and at the
    # route tier by `test_configure_trigger_route.py::test_write_tier_may`,
    # which creates a configure through this route and gets a 201. So a guard
    # that refused EVERY configure -- the thing a lone refusal test cannot see
    # -- fails three named tests already.


class TestALockedWorkspaceRefusesAConfigureOnTheRoute:
    """The manual padlock refuses a configure at the chokepoint (#1975).

    Driven as a REQUEST with the real `create_run`, for the reason the sibling
    class above gives: the fix is "the chokepoint refuses and the route
    translates", and only a request exercises both halves.

    The assertion is on the DETAIL as well as the status, because a status-only
    assertion would pass for an unrelated conflict.
    """

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.services.run_service.ha_role.ensure_leader", new_callable=AsyncMock)
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_configure_on_a_locked_workspace_is_refused_with_409(
        self, mock_resolve, _leader, *mocks
    ):
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.configure_enabled = True
        ws.helm_enabled = False
        ws.locked = True
        # `create_run` reads the configuration version with `db.get`, and on an
        # AsyncMock that returns a mock whose `speculative` is TRUTHY -- so the
        # configure is refused as speculative (422) before the lock is reached,
        # which would read as this test failing for its own reason.
        cv = MagicMock()
        cv.speculative = False

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result
        mock_db.get.return_value = cv

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"is-configure": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 409, (
            f"expected 409 for a locked workspace, got {resp.status_code} "
            f"({resp.text}). A lock is a conflict with the workspace's current "
            "state, not an unprocessable request."
        )
        detail = resp.json()["errors"][0]["detail"]
        assert "locked" in detail.lower(), (
            f"409 for the wrong reason — got {detail!r}. The refusal has to say the "
            "workspace is locked, because unlocking is the operator's way out."
        )

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.runs.run_service.queue_run")
    @patch("terrapod.api.routers.runs.run_service.create_run")
    @patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for")
    async def test_a_PLAN_on_a_locked_workspace_is_NOT_refused_here(
        self, mock_resolve, mock_create_run, mock_queue, *mocks
    ):
        """The contrast, and the half that would be a regression if it broke.

        A plan or apply on a locked workspace is held at DISPATCH, queued until
        the lock comes off -- the right shape for work an operator can wait out.
        Refusing it here instead would be a behaviour change for every Terraform
        workspace, which #1975 did not ask for.
        """
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()
        ws.locked = True

        run = _mock_run()
        run.workspace_id = ws.id
        mock_create_run.return_value = run
        mock_queue.return_value = run

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                "/api/v2/runs",
                json={
                    "data": {
                        "attributes": {"plan-only": True},
                        "relationships": {
                            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code != 409, (
            "a plan on a locked workspace must not be refused at create -- it is "
            "held at dispatch instead, and refusing here would change behaviour for "
            "every Terraform workspace."
        )


class TestThePhaseProfilesAreSerialisedByName:
    """`phase-profiles` on the run document (#2475).

    The stored document names its figures after the COLUMNS and the wire names
    them in kebab-case, so there is a conversion, and the conversion is the one
    place the two shapes could drift into each other. These drive the serialiser
    directly because the property is the mapping rather than the route.
    """

    @staticmethod
    def _json(stored):
        from terrapod.api.routers.runs import _phase_profiles_json

        run = MagicMock()
        run.phase_profiles = stored
        return _phase_profiles_json(run)

    def test_the_column_names_become_the_wire_names(self):
        out = self._json({"apply": {"peak_memory_bytes": 5, "peak_cpu_usec": 6, "exit_code": 0}})
        assert out == {"apply": {"peak-memory-bytes": 5, "peak-cpu-usec": 6, "exit-code": 0}}

    def test_a_run_from_before_the_column_is_an_empty_object(self):
        """`{}` rather than null, so no consumer needs a null branch -- and not
        back-filled from the flat scalars, because those were never recorded per
        phase and attributing them to one would be a guess."""
        assert self._json(None) == {}
        assert self._json({}) == {}

    def test_a_figure_the_runner_could_not_read_is_null_not_absent(self):
        """A phase that reported some figures and not others keeps the shape, so
        a consumer reads three keys for every phase it is given."""
        out = self._json({"plan": {"peak_memory_bytes": 7}})
        assert out == {"plan": {"peak-memory-bytes": 7, "peak-cpu-usec": None, "exit-code": None}}

    def test_a_stored_key_this_build_does_not_know_is_NOT_passed_through(self):
        """A newer runner could store a figure this build has no name for.

        The attribute contract pins what we serialise, so a passthrough would
        make that pin meaningless -- the wire would carry a field no snapshot
        has ever seen. Only the named keys are emitted.
        """
        out = self._json({"apply": {"peak_memory_bytes": 1, "peak_swap_bytes": 999}})
        assert out == {"apply": {"peak-memory-bytes": 1, "peak-cpu-usec": None, "exit-code": None}}
        assert "peak_swap_bytes" not in json.dumps(out)
        assert "999" not in json.dumps(out)

    def test_a_malformed_stored_entry_is_skipped_rather_than_crashing(self):
        """The column is JSONB and nothing but this code writes it, so a
        non-object entry should be impossible -- which is exactly why it must not
        take the whole run document down if it happens."""
        out = self._json({"apply": "not-an-object", "plan": {"peak_memory_bytes": 2}})
        assert "apply" not in out
        assert out["plan"]["peak-memory-bytes"] == 2


class TestAFailedVCSFetchDuringRunCreation:
    """A failed fetch is a handled error, and creates NO RUN (#2471).

    Starting a run on a commit with no configuration version fetches the VCS
    archive inside the request. When the git CLI failed, it raised a bare
    `RuntimeError` — which is neither of the two exception types
    `_fetch_vcs_config` catches, so it sailed past both into the catch-all and
    the client got a bare 500 with the git error only in the API's own log.

    The second property here matters more than the status codes, and it is why
    these are one class: **a failed fetch must never fall back to an older
    configuration version.** That is the tempting way to "handle" this error —
    create the run against the last code that did fetch — and it means applying
    code nobody asked for. The trigger path refuses for the same reason and says
    so in the same words (#1396, where reusing the newest configuration version
    applied unmerged code from an open pull request).
    """

    @staticmethod
    def _vcs_workspace():
        ws = _mock_workspace()
        ws.vcs_connection_id = uuid.uuid4()
        ws.vcs_repo_url = "https://github.com/o/r"
        ws.vcs_branch = "main"
        return ws

    async def _post(self, ws, raising):
        """POST a run against `ws`, with the config fetch raising `raising`."""
        from terrapod.services import git_fetch  # noqa: F401  (imported for the caller's sake)

        with (
            patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
            patch("terrapod.api.app.init_redis"),
            patch("terrapod.api.app.init_db"),
            patch("terrapod.api.routers.runs.resolve_workspace_capabilities_for") as caps,
            patch(
                "terrapod.services.vcs_config_service.fetch_config_version",
                side_effect=raising,
            ),
            patch("terrapod.api.routers.runs.run_service.create_run") as create,
            patch("terrapod.api.routers.runs.run_service.get_latest_uploaded_cv") as latest,
        ):
            caps.return_value = caps_for_level("write")
            app, mock_db = _make_app(_user())
            result = MagicMock()
            result.scalar_one_or_none.return_value = ws
            mock_db.execute.return_value = result
            mock_db.refresh = AsyncMock()
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                resp = await c.post(
                    "/api/v2/runs",
                    json={
                        "data": {
                            "attributes": {"plan-only": True},
                            "relationships": {
                                "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                            },
                        }
                    },
                    headers=_AUTH,
                )
            return resp, create, latest

    #: `(class, status, does it carry the upstream-failure marker)`.
    #:
    #: The marker is the half that matters and the half that was wrong (#2493):
    #: it is a positive assertion that the PROVIDER failed, read by whatever
    #: watches that header. `GitError` -- what `_classify` returns for a message
    #: it does not recognise -- must not carry it, because an unlisted message
    #: is no evidence at all about a third party. Asserted in both directions,
    #: or "nothing carries the marker" would pass just as well as the contract.
    GIT_FAILURE_MAPPING = [
        ("GitRefNotFound", 422, False),
        ("GitAccessDenied", 422, False),
        ("GitUnsupported", 422, False),
        ("GitError", 422, False),
        ("GitTimeout", 504, True),
        ("GitTransient", 502, True),
    ]

    @pytest.mark.parametrize(
        ("exc_name", "status", "marked"),
        [pytest.param(*row, id=row[0]) for row in GIT_FAILURE_MAPPING],
    )
    async def test_each_failure_class_gets_its_own_status_never_a_500(
        self, exc_name, status, marked
    ):
        from terrapod.api.errors import UPSTREAM_FAILURE_HEADER
        from terrapod.services import git_fetch

        kind = getattr(git_fetch, exc_name)
        resp, _create, _latest = await self._post(
            self._vcs_workspace(), kind("git checkout failed (exit 128): remote: boom")
        )
        assert resp.status_code == status, resp.text
        assert resp.status_code != 500
        assert (UPSTREAM_FAILURE_HEADER in resp.headers) is marked, (
            f"{exc_name} {'lost' if marked else 'gained'} the upstream-failure marker"
        )

    def test_the_mapping_covers_every_class_the_classifier_can_RETURN(self):
        """Derived from `_classify`, so a class added there cannot land on the
        catch-all and answer 500 -- which is the whole of #2471 -- or on the
        transient handler and be reported as somebody else's outage, which is
        the whole of #2493.

        A list written here instead would have been satisfied by the four
        classes that already existed.
        """
        import ast
        import inspect

        from terrapod.services import git_fetch

        fn = ast.parse(inspect.getsource(git_fetch._classify).lstrip()).body[0]
        returned = {
            sub.id
            for node in ast.walk(fn)
            if isinstance(node, ast.Return)
            for sub in ast.walk(node.value)
            if isinstance(sub, ast.Name) and sub.id.startswith("Git")
        }
        assert returned, "read nothing out of _classify -- teach this walker its new shape"
        assert returned <= {n for n, _s, _m in self.GIT_FAILURE_MAPPING}, (
            f"_classify can return {sorted(returned - {n for n, _s, _m in self.GIT_FAILURE_MAPPING})}"
            ", which this mapping does not pin"
        )

    async def test_a_bad_ref_tells_the_caller_to_fix_the_REF(self):
        """The reported shape: a `vcs-ref` naming a SHA the remote does not have
        answered 502 "try again" with nothing pointing at the ref (#2493). Both
        readings of git's ambiguous wording are named, because the server cannot
        tell them apart -- the same message means an absent object and a server
        with `uploadpack.allowAnySHA1InWant` off.
        """
        from terrapod.services import git_fetch

        resp, _c, _l = await self._post(
            self._vcs_workspace(),
            git_fetch.GitRefNotFound(
                "git fetch origin deadbeef failed (exit 128): error: Server does not "
                "allow request for unadvertised object deadbeef"
            ),
        )
        assert resp.status_code == 422, resp.text
        body = resp.text.lower()
        assert "ref exists on the remote" in body
        assert "unadvertised objects" in body
        assert "try again" not in body, "a permanent refusal must not advise a retry"

    async def test_the_git_error_reaches_the_caller_rather_than_only_the_log(self):
        """The whole complaint: the client got "Internal Server Error" and the
        git error was in the API's log, where the person who clicked cannot see
        it."""
        from terrapod.services import git_fetch

        resp, _c, _l = await self._post(
            self._vcs_workspace(),
            git_fetch.GitTransient("git checkout failed (exit 128): remote: Repository not found."),
        )
        assert "Repository not found" in resp.text
        assert "Nothing was created" in resp.text

    @pytest.mark.parametrize(
        "exc_name",
        [
            "GitAccessDenied",
            "GitUnsupported",
            "GitRefNotFound",
            "GitError",
            "GitTimeout",
            "GitTransient",
        ],
    )
    async def test_a_failed_fetch_never_falls_back_to_older_code(self, exc_name):
        """The invariant. No run, and the older-configuration-version lookup is
        never even reached.

        Asserted on BOTH, because either alone would pass the wrong fix: a run
        created against stale code still answers 201 with no run-creation error,
        and a lookup that happens but is discarded is one edit away from being
        used.
        """
        from terrapod.services import git_fetch

        kind = getattr(git_fetch, exc_name)
        resp, create, latest = await self._post(
            self._vcs_workspace(), kind("git fetch failed (exit 128): remote: boom")
        )
        assert resp.status_code >= 400, "a run was created despite the fetch failing"
        create.assert_not_called()
        latest.assert_not_called()

    def test_the_older_CV_fallback_still_REQUIRES_a_non_VCS_workspace(self):
        """A structural pin on the guard, because the behavioural tests above
        cannot reach it.

        They cannot because the exception propagates, so the fallback is never
        evaluated — which means relaxing its condition is invisible to them
        (checked: that mutation passes every test above). The condition is what
        keeps a VCS workspace off the stale-code path if some future change ever
        leaves `cv_uuid` unset WITHOUT raising, and it is one edit from being
        dropped as redundant.
        """
        import ast
        import inspect

        from terrapod.api.routers import runs as runs_router

        src = inspect.getsource(runs_router.create_run)
        tree = ast.parse(textwrap.dedent(src))
        guards = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.If)
            and any(
                isinstance(c, ast.Call)
                and isinstance(c.func, ast.Attribute)
                and c.func.attr == "get_latest_uploaded_cv"
                for c in ast.walk(n)
            )
        ]
        assert guards, "create_run no longer reaches get_latest_uploaded_cv; re-point this gate"
        # The innermost `if` containing the call is the guard itself.
        guard = min(guards, key=lambda n: (n.end_lineno or 0) - n.lineno)
        cond = ast.dump(guard.test)
        assert "vcs_connection_id" in cond and "vcs_repo_url" in cond, (
            "the older-configuration-version fallback no longer requires the workspace to "
            "have no VCS connection, so a VCS workspace could be run against whatever code "
            "last fetched successfully"
        )
