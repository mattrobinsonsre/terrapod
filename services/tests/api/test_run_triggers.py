"""Tests for run trigger CRUD endpoints and trigger firing logic."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.auth.capabilities import caps_for_level
from terrapod.db.session import get_db
from tests.post_plan_stubs import stub_run_lifecycle_task_stages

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


def _mock_workspace(ws_id=None, name="test-ws", *, vcs=False):
    ws = MagicMock()
    ws.id = ws_id or uuid.uuid4()
    ws.name = name
    ws.auto_apply = False
    ws.execution_backend = "tofu"
    ws.vcs_last_polled_at = None
    ws.vcs_last_attempted_at = None
    ws.vcs_last_error = None
    ws.vcs_last_error_at = None
    # Set explicitly, and default to NOT VCS-connected. An unset MagicMock
    # attribute is a MagicMock, which is truthy — so every workspace built here
    # silently looked VCS-connected to any code that tested the field. That went
    # unnoticed while nothing branched on it; the moment run triggers did
    # (#1396), these tests took the VCS path by accident.
    ws.vcs_connection_id = uuid.uuid4() if vcs else None
    ws.vcs_repo_url = "https://github.com/example/repo" if vcs else ""
    ws.vcs_branch = "main" if vcs else ""
    return ws


def _mock_trigger(trigger_id=None, ws=None, source_ws=None):
    trigger = MagicMock()
    trigger.id = trigger_id or uuid.uuid4()
    ws = ws or _mock_workspace()
    source_ws = source_ws or _mock_workspace(name="source-ws")
    trigger.workspace_id = ws.id
    trigger.source_workspace_id = source_ws.id
    trigger.workspace = ws
    trigger.source_workspace = source_ws
    trigger.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    return trigger


def _make_app(user, mock_db=None):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user
    if mock_db is None:
        mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    return app, mock_db


# ── Create Run Trigger ─────────────────────────────────────────────────


class TestCreateRunTrigger:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_create_run_trigger(self, mock_publish, mock_resolve, *mocks):
        """Happy path: create a run trigger → 201."""
        mock_resolve.return_value = caps_for_level("admin")
        dest_ws = _mock_workspace(name="dest")
        source_ws = _mock_workspace(name="source")

        user = _user()
        app, mock_db = _make_app(user)

        # First call returns dest ws, second returns source ws
        mock_result_dest = MagicMock()
        mock_result_dest.scalar_one_or_none.return_value = dest_ws
        mock_result_source = MagicMock()
        mock_result_source.scalar_one_or_none.return_value = source_ws
        # Third call: check existing trigger (None), Fourth: count (0)
        mock_result_existing = MagicMock()
        mock_result_existing.scalar_one_or_none.return_value = None
        mock_result_count = MagicMock()
        mock_result_count.scalar_one.return_value = 0

        mock_db.execute.side_effect = [
            mock_result_dest,
            mock_result_source,
            mock_result_existing,
            mock_result_count,
        ]
        mock_db.refresh = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{dest_ws.id}/run-triggers",
                json={
                    "data": {
                        "relationships": {
                            "sourceable": {
                                "data": {"id": f"ws-{source_ws.id}", "type": "workspaces"}
                            }
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 201
        assert resp.json()["data"]["type"] == "run-triggers"
        # SSE: both the destination and source workspace channels get a
        # run_trigger_change event so inbound + outbound edges appear live.
        published = {c.args[1] for c in mock_publish.await_args_list}
        assert published == {"run_trigger_change"}
        published_ids = {c.args[0] for c in mock_publish.await_args_list}
        assert {str(dest_ws.id), str(source_ws.id)} == published_ids

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_create_self_referential_rejected(self, mock_resolve, *mocks):
        """Same source and destination workspace → 422."""
        mock_resolve.return_value = caps_for_level("admin")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.side_effect = [mock_result, mock_result]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/run-triggers",
                json={
                    "data": {
                        "relationships": {
                            "sourceable": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}}
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "cannot trigger itself" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_create_duplicate_rejected(self, mock_resolve, *mocks):
        """Same pair twice → 409."""
        mock_resolve.return_value = caps_for_level("admin")
        dest_ws = _mock_workspace(name="dest")
        source_ws = _mock_workspace(name="source")

        app, mock_db = _make_app(_user())
        mock_result_dest = MagicMock()
        mock_result_dest.scalar_one_or_none.return_value = dest_ws
        mock_result_source = MagicMock()
        mock_result_source.scalar_one_or_none.return_value = source_ws
        mock_result_existing = MagicMock()
        mock_result_existing.scalar_one_or_none.return_value = _mock_trigger()

        mock_db.execute.side_effect = [
            mock_result_dest,
            mock_result_source,
            mock_result_existing,
        ]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{dest_ws.id}/run-triggers",
                json={
                    "data": {
                        "relationships": {
                            "sourceable": {
                                "data": {"id": f"ws-{source_ws.id}", "type": "workspaces"}
                            }
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 409

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_create_max_20_sources(self, mock_resolve, *mocks):
        """21st source → 422."""
        mock_resolve.return_value = caps_for_level("admin")
        dest_ws = _mock_workspace(name="dest")
        source_ws = _mock_workspace(name="source")

        app, mock_db = _make_app(_user())
        mock_result_dest = MagicMock()
        mock_result_dest.scalar_one_or_none.return_value = dest_ws
        mock_result_source = MagicMock()
        mock_result_source.scalar_one_or_none.return_value = source_ws
        mock_result_existing = MagicMock()
        mock_result_existing.scalar_one_or_none.return_value = None
        mock_result_count = MagicMock()
        mock_result_count.scalar_one.return_value = 20  # Already at max

        mock_db.execute.side_effect = [
            mock_result_dest,
            mock_result_source,
            mock_result_existing,
            mock_result_count,
        ]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{dest_ws.id}/run-triggers",
                json={
                    "data": {
                        "relationships": {
                            "sourceable": {
                                "data": {"id": f"ws-{source_ws.id}", "type": "workspaces"}
                            }
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 422
        assert "Maximum" in resp.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_create_requires_admin(self, mock_resolve, *mocks):
        """Non-admin → 403."""
        mock_resolve.return_value = caps_for_level("write")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/run-triggers",
                json={
                    "data": {
                        "relationships": {
                            "sourceable": {
                                "data": {"id": f"ws-{uuid.uuid4()}", "type": "workspaces"}
                            }
                        },
                    }
                },
                headers=_AUTH,
            )
        assert resp.status_code == 403

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    @patch("terrapod.redis.client.publish_workspace_event", new_callable=AsyncMock)
    async def test_an_unreadable_source_is_refused_and_nothing_is_created(
        self, mock_publish, mock_resolve, *mocks
    ):
        """GHSA-mc7f-xmq4-jgvw: the destination gate bounded nothing about which
        workspace could be named as the SOURCE, so a user holding
        `run-trigger:manage` on one workspace of their own could post arbitrary
        ids and read the answer — an existence-and-name oracle over the fleet.

        The refusal is a 404 carrying the same detail as a nonexistent id, which
        is the whole point: a 403 would confirm the workspace is there. So this
        asserts the stronger property — the two answers are indistinguishable —
        plus that nothing was written and no event published.
        """
        dest_ws = _mock_workspace(name="dest")
        source_ws = _mock_workspace(name="someone-elses")
        # manage on the destination, nothing at all on the source.
        mock_resolve.side_effect = [caps_for_level("admin"), frozenset()]

        app, mock_db = _make_app(_user())
        mock_result_dest = MagicMock()
        mock_result_dest.scalar_one_or_none.return_value = dest_ws
        mock_result_source = MagicMock()
        mock_result_source.scalar_one_or_none.return_value = source_ws
        mock_db.execute.side_effect = [mock_result_dest, mock_result_source]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.post(
                f"/api/terrapod/v1/workspaces/ws-{dest_ws.id}/run-triggers",
                json={
                    "data": {
                        "relationships": {
                            "sourceable": {
                                "data": {"id": f"ws-{source_ws.id}", "type": "workspaces"}
                            }
                        },
                    }
                },
                headers=_AUTH,
            )

        assert resp.status_code == 404
        assert resp.json()["detail"] == "Workspace not found"
        assert "someone-elses" not in resp.text
        mock_db.add.assert_not_called()
        mock_db.commit.assert_not_called()
        mock_publish.assert_not_awaited()

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_the_unreadable_source_answer_matches_the_nonexistent_one(
        self, mock_resolve, *mocks
    ):
        """What makes the 404 a fix rather than a cosmetic status change: the
        caller must not be able to tell "it exists but is not yours" from "there
        is no such workspace". Both must be byte-identical."""
        dest_ws = _mock_workspace(name="dest")
        source_ws = _mock_workspace(name="someone-elses")

        async def _post(app, mock_db, source_id):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
                return await c.post(
                    f"/api/terrapod/v1/workspaces/ws-{dest_ws.id}/run-triggers",
                    json={
                        "data": {
                            "relationships": {
                                "sourceable": {"data": {"id": source_id, "type": "workspaces"}}
                            },
                        }
                    },
                    headers=_AUTH,
                )

        # (a) exists, but the caller holds nothing on it
        mock_resolve.side_effect = [caps_for_level("admin"), frozenset()]
        app, mock_db = _make_app(_user())
        r_dest = MagicMock()
        r_dest.scalar_one_or_none.return_value = dest_ws
        r_source = MagicMock()
        r_source.scalar_one_or_none.return_value = source_ws
        mock_db.execute.side_effect = [r_dest, r_source]
        unreadable = await _post(app, mock_db, f"ws-{source_ws.id}")

        # (b) no such workspace at all
        mock_resolve.side_effect = None
        mock_resolve.return_value = caps_for_level("admin")
        app2, mock_db2 = _make_app(_user())
        r_dest2 = MagicMock()
        r_dest2.scalar_one_or_none.return_value = dest_ws
        r_missing = MagicMock()
        r_missing.scalar_one_or_none.return_value = None
        mock_db2.execute.side_effect = [r_dest2, r_missing]
        nonexistent = await _post(app2, mock_db2, f"ws-{uuid.uuid4()}")

        assert unreadable.status_code == nonexistent.status_code == 404
        assert unreadable.json() == nonexistent.json()


# ── List Run Triggers ──────────────────────────────────────────────────


class TestListRunTriggers:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_list_inbound(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        trigger = _mock_trigger(ws=ws)

        app, mock_db = _make_app(_user())
        mock_result_ws = MagicMock()
        mock_result_ws.scalar_one_or_none.return_value = ws
        mock_result_triggers = MagicMock()
        mock_result_triggers.scalars.return_value.all.return_value = [trigger]

        mock_db.execute.side_effect = [mock_result_ws, mock_result_triggers]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/run-triggers",
                params={"filter[run-trigger][type]": "inbound"},
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert len(resp.json()["data"]) == 1

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_list_outbound(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()
        trigger = _mock_trigger(source_ws=ws)

        app, mock_db = _make_app(_user())
        mock_result_ws = MagicMock()
        mock_result_ws.scalar_one_or_none.return_value = ws
        mock_result_triggers = MagicMock()
        mock_result_triggers.scalars.return_value.all.return_value = [trigger]

        mock_db.execute.side_effect = [mock_result_ws, mock_result_triggers]

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/run-triggers",
                params={"filter[run-trigger][type]": "outbound"},
                headers=_AUTH,
            )
        assert resp.status_code == 200
        assert len(resp.json()["data"]) == 1

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_list_requires_filter(self, mock_resolve, *mocks):
        """Missing filter → 422."""
        mock_resolve.return_value = caps_for_level("read")
        ws = _mock_workspace()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = ws
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(
                f"/api/terrapod/v1/workspaces/ws-{ws.id}/run-triggers",
                headers=_AUTH,
            )
        assert resp.status_code == 422


# ── Show Run Trigger ───────────────────────────────────────────────────


class TestShowRunTrigger:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_show_run_trigger(self, mock_resolve, *mocks):
        mock_resolve.return_value = caps_for_level("read")
        trigger = _mock_trigger()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = trigger
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/run-triggers/rt-{trigger.id}", headers=_AUTH)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["type"] == "run-triggers"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_show_not_found(self, *mocks):
        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.get(f"/api/terrapod/v1/run-triggers/rt-{uuid.uuid4()}", headers=_AUTH)
        assert resp.status_code == 404


# ── Delete Run Trigger ─────────────────────────────────────────────────


class TestDeleteRunTrigger:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.run_triggers.resolve_workspace_capabilities_for")
    async def test_delete_run_trigger(self, mock_resolve, *mocks):
        """Happy path → 204."""
        mock_resolve.return_value = caps_for_level("admin")
        trigger = _mock_trigger()

        app, mock_db = _make_app(_user())
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = trigger
        mock_db.execute.return_value = mock_result
        mock_db.delete = AsyncMock()

        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
            resp = await c.delete(f"/api/terrapod/v1/run-triggers/rt-{trigger.id}", headers=_AUTH)
        assert resp.status_code == 204


# ── Trigger Firing ─────────────────────────────────────────────────────


class TestFireRunTriggers:
    @pytest.fixture(autouse=True)
    def _stub_post_plan_task_stages(self):
        """`create_run` and `transition_run` reserve and cancel a post-plan task
        stage now that `runs.tfe_post_plan_decisions` defaults on (#2425). These
        tests drive the run lifecycle against a narrow mocked DB and have no
        opinion about stages, so the side effect is stubbed rather than modelled
        -- see `tests/post_plan_stubs.py` for why, and for where it IS covered."""
        with stub_run_lifecycle_task_stages():
            yield

    @patch("terrapod.services.run_service.queue_run")
    @patch("terrapod.services.run_service.create_run")
    async def test_fire_triggers_on_apply(self, mock_create, mock_queue):
        """Apply completes → downstream run created."""
        from terrapod.services.run_service import fire_run_triggers

        source_ws_id = uuid.uuid4()
        dest_ws = _mock_workspace(name="downstream")

        trigger = MagicMock()
        trigger.workspace = dest_ws

        source_ws = _mock_workspace(ws_id=source_ws_id, name="upstream")

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [trigger]
        mock_db.execute.return_value = mock_result
        mock_db.get.return_value = source_ws

        downstream_run = MagicMock()
        mock_create.return_value = downstream_run
        mock_queue.return_value = downstream_run

        await fire_run_triggers(mock_db, source_ws_id)

        mock_create.assert_called_once()
        call_kwargs = mock_create.call_args
        assert call_kwargs[1]["workspace"] == dest_ws
        assert "upstream" in call_kwargs[1]["message"]
        mock_queue.assert_called_once_with(mock_db, downstream_run)

    @patch("terrapod.services.run_service.fire_run_triggers")
    async def test_plan_only_does_not_fire(self, mock_fire):
        """Speculative run → no downstream run."""
        from terrapod.services.run_service import transition_run

        run = MagicMock()
        run.status = "applying"
        run.plan_only = True
        run.plan_started_at = None
        run.plan_finished_at = None
        run.apply_started_at = datetime(2026, 1, 1, tzinfo=UTC)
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

        mock_db = AsyncMock()

        await transition_run(mock_db, run, "applied")

        mock_fire.assert_not_called()

    @patch("terrapod.services.run_service.fire_run_triggers")
    async def test_non_plan_only_fires(self, mock_fire):
        """Non-speculative apply → fires triggers."""
        from terrapod.services.run_service import transition_run

        run = MagicMock()
        run.status = "applying"
        run.plan_only = False
        run.plan_started_at = None
        run.plan_finished_at = None
        run.apply_started_at = datetime(2026, 1, 1, tzinfo=UTC)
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

        mock_db = AsyncMock()

        await transition_run(mock_db, run, "applied")

        mock_fire.assert_called_once_with(mock_db, run.workspace_id)

    @patch("terrapod.services.run_service.queue_run")
    @patch("terrapod.services.run_service.create_run")
    async def test_fire_triggers_attaches_latest_cv(self, mock_create, mock_queue):
        """#439: triggered runs must carry the destination's latest uploaded CV.

        Non-VCS destination — the CLI is the only producer of code there, so the
        last upload is the desired state. A VCS-connected destination fetches
        instead; see the tests below.
        """
        from terrapod.services.run_service import fire_run_triggers

        source_ws_id = uuid.uuid4()
        dest_ws = _mock_workspace(name="downstream")
        trigger = MagicMock()
        trigger.workspace = dest_ws

        source_ws = _mock_workspace(ws_id=source_ws_id, name="upstream")
        latest_cv_id = uuid.uuid4()

        triggers_result = MagicMock()
        triggers_result.scalars.return_value.all.return_value = [trigger]
        # get_latest_uploaded_cv returns the CV row, not its id — and it filters
        # out speculative CVs, which the open-coded query it replaced did not.
        latest_cv = MagicMock()
        latest_cv.id = latest_cv_id
        cv_result = MagicMock()
        cv_result.scalar_one_or_none.return_value = latest_cv

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [triggers_result, cv_result]
        mock_db.get.return_value = source_ws

        downstream_run = MagicMock()
        mock_create.return_value = downstream_run

        await fire_run_triggers(mock_db, source_ws_id)

        mock_create.assert_called_once()
        assert mock_create.call_args.kwargs["configuration_version_id"] == latest_cv_id
        mock_queue.assert_called_once_with(mock_db, downstream_run)

    @patch("terrapod.services.run_service.queue_run")
    @patch("terrapod.services.run_service.create_run")
    async def test_a_non_vcs_destination_skips_a_speculative_only_history(
        self, mock_create, mock_queue
    ):
        """A non-VCS destination whose only uploaded CVs are speculative has
        nothing apply-able, so the trigger does not fire (#1396).

        This is a deliberate behaviour change. Previously the newest uploaded CV
        was taken whatever it was, so a `tofu plan` upload sitting on top of the
        real one meant the trigger ran against a scratch plan rather than the
        workspace's desired state. Now it selects the newest NON-speculative CV,
        and where none exists it skips rather than run against a plan.

        Non-VCS is otherwise untouched: a CLI upload is non-speculative by
        default (`speculative` defaults to False on CV create), so the ordinary
        CLI-driven workflow selects exactly what it always did.
        """
        from terrapod.services.run_service import fire_run_triggers

        source_ws_id = uuid.uuid4()
        dest_ws = _mock_workspace(name="downstream")  # non-VCS
        trigger = MagicMock()
        trigger.workspace = dest_ws

        triggers_result = MagicMock()
        triggers_result.scalars.return_value.all.return_value = [trigger]
        # get_latest_uploaded_cv filters speculative out, so it finds nothing.
        cv_result = MagicMock()
        cv_result.scalar_one_or_none.return_value = None

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [triggers_result, cv_result]
        mock_db.get.return_value = _mock_workspace(ws_id=source_ws_id, name="upstream")

        await fire_run_triggers(mock_db, source_ws_id)

        mock_create.assert_not_called()
        mock_queue.assert_not_called()

    @patch("terrapod.services.run_service.queue_run")
    @patch("terrapod.services.run_service.create_run")
    async def test_a_vcs_destination_fetches_code_rather_than_reusing_a_cv(
        self, mock_create, mock_queue
    ):
        """#1396. A trigger means "reconcile against your desired state", and for
        a VCS-connected workspace that is the tracked branch — not whichever
        configuration version happens to be newest.

        Reusing the newest CV was wrong three ways: it could be days stale (a
        drift check uploads one daily); it could be a drift CV, which the apply
        guard then refuses outright; and it could be a SPECULATIVE CV from an
        open pull request, whose source is "vcs" so the guard allowed it — an
        apply of unmerged code.
        """
        from terrapod.services.run_service import fire_run_triggers

        source_ws_id = uuid.uuid4()
        dest_ws = _mock_workspace(name="downstream", vcs=True)
        trigger = MagicMock()
        trigger.workspace = dest_ws

        triggers_result = MagicMock()
        triggers_result.scalars.return_value.all.return_value = [trigger]
        mock_db = AsyncMock()
        mock_db.execute.return_value = triggers_result
        mock_db.get.return_value = _mock_workspace(ws_id=source_ws_id, name="upstream")

        downstream_run = MagicMock()
        mock_create.return_value = downstream_run

        fetched_cv_id = uuid.uuid4()
        with patch(
            "terrapod.services.vcs_config_service.fetch_config_version",
            new=AsyncMock(return_value=(fetched_cv_id, "abc1234", "main")),
        ) as mock_fetch:
            await fire_run_triggers(mock_db, source_ws_id)

        mock_fetch.assert_awaited_once()
        assert mock_create.call_args.kwargs["configuration_version_id"] == fetched_cv_id
        # The sha is what marks the run as carrying VCS code — the same signal a
        # poller-created run has, and what the apply guard reads.
        assert downstream_run.vcs_commit_sha == "abc1234"
        assert downstream_run.vcs_branch == "main"

    @patch("terrapod.services.run_service.queue_run")
    @patch("terrapod.services.run_service.create_run")
    async def test_a_failed_fetch_fires_no_run_at_all(self, mock_create, mock_queue):
        """#1396. No fallback. Every available fallback is "apply some other
        code instead", and applying code nobody asked for is worse than not
        running — so a provider outage means the trigger does not fire."""
        from terrapod.services.run_service import fire_run_triggers

        source_ws_id = uuid.uuid4()
        dest_ws = _mock_workspace(name="downstream", vcs=True)
        trigger = MagicMock()
        trigger.workspace = dest_ws

        triggers_result = MagicMock()
        triggers_result.scalars.return_value.all.return_value = [trigger]
        mock_db = AsyncMock()
        mock_db.execute.return_value = triggers_result
        mock_db.get.return_value = _mock_workspace(ws_id=source_ws_id, name="upstream")

        with patch(
            "terrapod.services.vcs_config_service.fetch_config_version",
            new=AsyncMock(side_effect=RuntimeError("github is having a bad afternoon")),
        ):
            await fire_run_triggers(mock_db, source_ws_id)

        mock_create.assert_not_called()
        mock_queue.assert_not_called()

    @patch("terrapod.services.run_service.queue_run")
    @patch("terrapod.services.run_service.create_run")
    async def test_fire_triggers_skips_destination_with_no_cv(self, mock_create, mock_queue):
        """#439: destination with no uploaded CV is skipped (no doomed run)."""
        from terrapod.services.run_service import fire_run_triggers

        source_ws_id = uuid.uuid4()
        dest_ws = _mock_workspace(name="downstream")
        trigger = MagicMock()
        trigger.workspace = dest_ws

        source_ws = _mock_workspace(ws_id=source_ws_id, name="upstream")

        triggers_result = MagicMock()
        triggers_result.scalars.return_value.all.return_value = [trigger]
        cv_result = MagicMock()
        cv_result.scalar_one_or_none.return_value = None

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [triggers_result, cv_result]
        mock_db.get.return_value = source_ws

        await fire_run_triggers(mock_db, source_ws_id)

        mock_create.assert_not_called()
        mock_queue.assert_not_called()
