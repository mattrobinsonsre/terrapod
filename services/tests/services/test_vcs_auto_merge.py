"""Unit tests for auto-merge outcome persistence and PR status comment rendering (#2760)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.services import vcs_auto_merge, vcs_poller, vcs_status_comment
from terrapod.services.vcs_provider import PRMergeResult


def _make_session(**overrides):
    defaults = {
        "id": uuid.uuid4(),
        "vcs_connection_id": uuid.uuid4(),
        "repo": "acme/infra",
        "pr_number": 42,
        "head_sha": "a" * 40,
        "state": "open",
        "status_comment_id": "99",
        "auto_merge_outcome": None,
        "auto_merge_reason": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_conn(provider: str = "github"):
    return SimpleNamespace(id=uuid.uuid4(), provider=provider)


def _make_row(name: str = "prod"):
    return vcs_status_comment._Row(
        workspace_name=name,
        mode="apply_then_merge",
        plan_summary="+1 ~0 -0",
        apply_summary="applied",
        mergeable_summary="ready",
    )


class TestExecuteMergeOutcomes:
    @pytest.mark.asyncio
    async def test_provider_rejection_records_not_merged_and_reason(self):
        sess = _make_session()
        conn = _make_conn("github")
        rejected = PRMergeResult(
            merged=False,
            error_reason="the repository does not allow merge commits",
        )
        with patch.object(
            vcs_auto_merge.github_service,
            "merge_pull_request",
            new=AsyncMock(return_value=rejected),
        ):
            outcome = await vcs_auto_merge._execute_merge(conn, sess, "merge")

        assert outcome.merged is False
        assert outcome.outcome == "not_merged"
        assert outcome.reason == "the repository does not allow merge commits"

    @pytest.mark.asyncio
    async def test_provider_rejection_strips_nul_surrogates_and_caps_length(self):
        sess = _make_session()
        conn = _make_conn("github")
        huge_bad_html = "<html>\x00\ud800proxy\nerror " + ("x" * 1000) + "</html>"
        rejected = PRMergeResult(merged=False, error_reason=huge_bad_html)
        with patch.object(
            vcs_auto_merge.github_service,
            "merge_pull_request",
            new=AsyncMock(return_value=rejected),
        ):
            outcome = await vcs_auto_merge._execute_merge(conn, sess, "merge")

        assert outcome.outcome == "not_merged"
        assert outcome.reason is not None
        assert "\x00" not in outcome.reason
        assert "\ud800" not in outcome.reason
        assert "\n" not in outcome.reason
        assert len(outcome.reason) <= vcs_auto_merge._AUTO_MERGE_REASON_MAX_CHARS
        assert outcome.reason.endswith("…")

    @pytest.mark.asyncio
    async def test_provider_exception_stores_fixed_reason_and_does_not_leak_error(self):
        sess = _make_session()
        conn = _make_conn("github")
        secret_err = (
            "Client error '401 Unauthorized' for url "
            "'https://github.internal/api/v3/app/installations/12345/access_tokens'"
        )
        with (
            patch.object(
                vcs_auto_merge.github_service,
                "merge_pull_request",
                new=AsyncMock(side_effect=RuntimeError(secret_err)),
            ),
            patch.object(vcs_auto_merge.logger, "warning") as warn_mock,
        ):
            outcome = await vcs_auto_merge._execute_merge(conn, sess, "squash")

        assert outcome.merged is False
        assert outcome.outcome == "not_merged"
        assert outcome.reason == vcs_auto_merge._PROVIDER_ERROR_REASON
        assert "installations" not in (outcome.reason or "")
        assert "401" not in (outcome.reason or "")
        warn_mock.assert_called_once()
        assert warn_mock.call_args.kwargs["error"] == secret_err

    @pytest.mark.asyncio
    async def test_successful_merge_clears_previous_reason(self):
        sess = _make_session(
            auto_merge_outcome="not_merged",
            auto_merge_reason="previous failure",
        )
        conn = _make_conn("github")
        ok = PRMergeResult(merged=True, sha="b" * 40)
        with patch.object(
            vcs_auto_merge.github_service, "merge_pull_request", new=AsyncMock(return_value=ok)
        ):
            outcome = await vcs_auto_merge._execute_merge(conn, sess, "merge")

        assert outcome.merged is True
        assert outcome.outcome == "merged"
        assert outcome.reason is None

    @pytest.mark.asyncio
    async def test_unknown_provider_records_not_merged(self):
        sess = _make_session()
        conn = _make_conn("bitbucket")
        outcome = await vcs_auto_merge._execute_merge(conn, sess, "merge")
        assert outcome.merged is False
        assert outcome.outcome == "not_merged"
        assert "bitbucket" in (outcome.reason or "")


def _compile_update(stmt) -> tuple[str, dict]:
    compiled = stmt.compile()
    return str(compiled), dict(compiled.params)


class TestHandleApplyCompletedStatusRefresh:
    @pytest.mark.asyncio
    async def test_unmet_gate_records_reason_via_guarded_update_and_enqueues_refresh(self):
        conn = _make_conn("github")
        ws_a = SimpleNamespace(
            id=uuid.uuid4(),
            name="ws-a",
            vcs_connection_id=conn.id,
            vcs_connection=conn,
            vcs_repo_url="https://github.com/acme/infra",
            vcs_workflow="apply_then_merge",
            auto_merge=True,
            auto_merge_strategy="merge",
        )
        ws_b = SimpleNamespace(
            id=uuid.uuid4(),
            name="ws-b",
            vcs_connection_id=conn.id,
            vcs_connection=conn,
            vcs_repo_url="https://github.com/acme/infra",
            vcs_workflow="apply_then_merge",
            auto_merge=True,
            auto_merge_strategy="merge",
        )
        run_a = SimpleNamespace(status="applied", has_changes=True)
        run_b = SimpleNamespace(status="planned", has_changes=True)
        sess = _make_session(vcs_connection_id=conn.id)

        db = AsyncMock()
        db.get = AsyncMock(
            side_effect=lambda model, _id: ws_a if model.__name__ == "Workspace" else None
        )
        sess_res = MagicMock()
        sess_res.scalar_one_or_none.return_value = sess
        upd_res = MagicMock()
        upd_res.rowcount = 1
        db.execute = AsyncMock(side_effect=[sess_res, upd_res])

        @asynccontextmanager
        async def _fake_session():
            yield db

        enqueue = AsyncMock()
        with (
            patch.object(vcs_auto_merge, "get_db_session", _fake_session),
            patch.object(
                vcs_auto_merge, "_affected_workspaces", new=AsyncMock(return_value=[ws_a, ws_b])
            ),
            patch.object(
                vcs_auto_merge, "_fallback_reason", new=AsyncMock(return_value="fallback")
            ),
            patch.object(
                vcs_auto_merge.vcs_aggregate_post,
                "latest_head_runs",
                new=AsyncMock(return_value={ws_a.id: (ws_a, run_a), ws_b.id: (ws_b, run_b)}),
            ),
            patch.object(vcs_auto_merge, "enqueue_trigger", enqueue),
        ):
            await vcs_auto_merge.handle_vcs_apply_completed(
                {"workspace_id": str(ws_a.id), "pr_number": 42}
            )

        # Guarded UPDATE rather than direct ORM attribute mutation
        assert sess.auto_merge_outcome is None
        update_stmt = db.execute.call_args_list[1].args[0]
        sql, params = _compile_update(update_stmt)
        assert "UPDATE pr_sessions" in sql
        assert "pr_sessions.state =" in sql
        assert "pr_sessions.head_sha =" in sql
        assert params["auto_merge_outcome"] == "gate_not_met"
        assert params["auto_merge_reason"] == "waiting on ws-b (planned)"
        assert params["state_1"] == "open"
        assert params["head_sha_1"] == sess.head_sha
        db.commit.assert_awaited_once()
        assert enqueue.await_count == 2
        assert enqueue.call_args_list[-1].args[0] == "vcs_status_comment_update"
        assert enqueue.call_args_list[-1].args[1] == {"session_id": str(sess.id)}
        assert "auto_merge" in enqueue.call_args_list[-1].kwargs["dedup_key"]

    @pytest.mark.asyncio
    async def test_rejected_merge_writes_via_guarded_update_and_enqueues_comment_refresh(self):
        conn = _make_conn("github")
        ws_a = SimpleNamespace(
            id=uuid.uuid4(),
            name="ws-a",
            vcs_connection_id=conn.id,
            vcs_connection=conn,
            vcs_repo_url="https://github.com/acme/infra",
            vcs_workflow="apply_then_merge",
            auto_merge=True,
            auto_merge_strategy="merge",
        )
        run_a = SimpleNamespace(status="applied", has_changes=True)
        sess = _make_session(vcs_connection_id=conn.id)

        db = AsyncMock()

        async def _get(model, _id):
            if model.__name__ == "Workspace":
                return ws_a
            if model.__name__ == "VCSConnection":
                return conn
            return None

        db.get = AsyncMock(side_effect=_get)
        sess_res = MagicMock()
        sess_res.scalar_one_or_none.return_value = sess
        upd_res = MagicMock()
        upd_res.rowcount = 1
        db.execute = AsyncMock(side_effect=[sess_res, upd_res])

        @asynccontextmanager
        async def _fake_session():
            yield db

        enqueue = AsyncMock()
        rejected = PRMergeResult(
            merged=False, error_reason="the repository does not allow merge commits"
        )
        with (
            patch.object(vcs_auto_merge, "get_db_session", _fake_session),
            patch.object(
                vcs_auto_merge, "_affected_workspaces", new=AsyncMock(return_value=[ws_a])
            ),
            patch.object(
                vcs_auto_merge, "_fallback_reason", new=AsyncMock(return_value="fallback")
            ),
            patch.object(
                vcs_auto_merge.vcs_aggregate_post,
                "latest_head_runs",
                new=AsyncMock(return_value={ws_a.id: (ws_a, run_a)}),
            ),
            patch.object(
                vcs_auto_merge.github_service,
                "merge_pull_request",
                new=AsyncMock(return_value=rejected),
            ),
            patch.object(vcs_auto_merge, "enqueue_trigger", enqueue),
        ):
            await vcs_auto_merge.handle_vcs_apply_completed(
                {"workspace_id": str(ws_a.id), "pr_number": 42}
            )

        update_stmt = db.execute.call_args_list[1].args[0]
        sql, params = _compile_update(update_stmt)
        assert "UPDATE pr_sessions" in sql
        assert "pr_sessions.state =" in sql
        assert "pr_sessions.head_sha =" in sql
        assert params["auto_merge_outcome"] == "not_merged"
        assert params["auto_merge_reason"] == "the repository does not allow merge commits"
        assert params["state_1"] == "open"
        assert params["head_sha_1"] == sess.head_sha
        db.commit.assert_awaited_once()
        assert enqueue.await_count == 2
        assert enqueue.call_args_list[-1].args[0] == "vcs_status_comment_update"
        assert "auto_merge" in enqueue.call_args_list[-1].kwargs["dedup_key"]

    @pytest.mark.asyncio
    async def test_stale_head_guarded_update_zero_rows_skips_auto_merge_refresh(self):
        conn = _make_conn("github")
        ws_a = SimpleNamespace(
            id=uuid.uuid4(),
            name="ws-a",
            vcs_connection_id=conn.id,
            vcs_connection=conn,
            vcs_repo_url="https://github.com/acme/infra",
            vcs_workflow="apply_then_merge",
            auto_merge=True,
            auto_merge_strategy="merge",
        )
        run_a = SimpleNamespace(status="applied", has_changes=True)
        sess = _make_session(vcs_connection_id=conn.id, head_sha="1" * 40)

        db = AsyncMock()

        async def _get(model, _id):
            if model.__name__ == "Workspace":
                return ws_a
            if model.__name__ == "VCSConnection":
                return conn
            return None

        db.get = AsyncMock(side_effect=_get)
        sess_res = MagicMock()
        sess_res.scalar_one_or_none.return_value = sess
        upd_res = MagicMock()
        upd_res.rowcount = 0  # head_sha advanced or PR already closed/merged
        db.execute = AsyncMock(side_effect=[sess_res, upd_res])

        @asynccontextmanager
        async def _fake_session():
            yield db

        enqueue = AsyncMock()
        rejected = PRMergeResult(merged=False, error_reason="409: Head branch was modified.")
        with (
            patch.object(vcs_auto_merge, "get_db_session", _fake_session),
            patch.object(
                vcs_auto_merge, "_affected_workspaces", new=AsyncMock(return_value=[ws_a])
            ),
            patch.object(
                vcs_auto_merge, "_fallback_reason", new=AsyncMock(return_value="fallback")
            ),
            patch.object(
                vcs_auto_merge.vcs_aggregate_post,
                "latest_head_runs",
                new=AsyncMock(return_value={ws_a.id: (ws_a, run_a)}),
            ),
            patch.object(
                vcs_auto_merge.github_service,
                "merge_pull_request",
                new=AsyncMock(return_value=rejected),
            ),
            patch.object(vcs_auto_merge, "enqueue_trigger", enqueue),
        ):
            await vcs_auto_merge.handle_vcs_apply_completed(
                {"workspace_id": str(ws_a.id), "pr_number": 42}
            )

        db.commit.assert_awaited_once()
        # Only the unconditional pre-gate refresh fired; the stale refusal did not re-enqueue.
        assert enqueue.await_count == 1


class TestStatusCommentAutoMergeRendering:
    def test_not_merged_line_renders_as_inline_code_in_comment(self):
        sess = _make_session(
            auto_merge_outcome="not_merged",
            auto_merge_reason="the repository does not allow merge commits",
        )
        line = vcs_status_comment._auto_merge_line(sess)
        assert line == "auto-merge: not merged — `the repository does not allow merge commits`"

        body = vcs_status_comment.render_comment([_make_row()], auto_merge_status=line)
        assert "auto-merge: not merged — `the repository does not allow merge commits`" in body

    def test_gate_not_met_line_renders_as_inline_code_in_comment(self):
        sess = _make_session(
            auto_merge_outcome="gate_not_met",
            auto_merge_reason="waiting on ws-b (planned)",
        )
        line = vcs_status_comment._auto_merge_line(sess)
        assert line == "auto-merge: waiting — `waiting on ws-b (planned)`"

        body = vcs_status_comment.render_comment([_make_row()], auto_merge_status=line)
        assert "auto-merge: waiting — `waiting on ws-b (planned)`" in body

    def test_reason_is_capped_and_backticks_stripped_inside_code_span(self):
        raw = "see [link](https://evil.example) `@team` <b>html</b> " + ("a" * 120)
        sess = _make_session(auto_merge_outcome="not_merged", auto_merge_reason=raw)
        line = vcs_status_comment._auto_merge_line(sess)
        assert line is not None
        prefix = "auto-merge: not merged — `"
        assert line.startswith(prefix) and line.endswith("`")
        inner = line[len(prefix) : -1]
        assert "`" not in inner
        assert len(inner) == vcs_status_comment._COMMENT_REASON_CHARS
        assert inner.endswith("…")

    def test_non_open_session_renders_no_auto_merge_line(self):
        for state in ("merged", "closed"):
            sess = _make_session(
                state=state,
                auto_merge_outcome="gate_not_met",
                auto_merge_reason="waiting on ws-b (applying)",
            )
            assert vcs_status_comment._auto_merge_line(sess) is None

    def test_merged_or_unset_renders_no_auto_merge_line(self):
        assert (
            vcs_status_comment._auto_merge_line(_make_session(auto_merge_outcome="merged")) is None
        )
        assert vcs_status_comment._auto_merge_line(_make_session()) is None


class TestPollerClearsStaleAutoMergeOutcome:
    @pytest.mark.asyncio
    async def test_new_head_sha_clears_auto_merge_status(self):
        conn = _make_conn("github")
        sess = _make_session(
            vcs_connection_id=conn.id,
            head_sha="1" * 40,
            auto_merge_outcome="not_merged",
            auto_merge_reason="the repository does not allow merge commits",
        )
        db = AsyncMock()
        res = MagicMock()
        res.scalar_one_or_none.return_value = sess
        db.execute = AsyncMock(return_value=res)

        got = await vcs_poller._upsert_pr_session(db, conn, "acme/infra", 42, "2" * 40)
        assert got is sess
        assert sess.head_sha == "2" * 40
        assert sess.auto_merge_outcome is None
        assert sess.auto_merge_reason is None
