"""Tests for VCS poller — subdirectory filtering and VCS error tracking."""

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest  # noqa: F401  # used by tests appended later via @pytest.mark.asyncio

from terrapod.services.vcs_pr_decisions import repo_scope
from terrapod.services.vcs_provider import OpenPullRequests


def _listing(prs, *, complete=True):
    """What `_list_all_open_prs` returns (#2349).

    The repo-wide listing reports whether it got to the end, because the
    reconciler concludes from an absence and must decline to do so on a
    truncated list.
    """
    return OpenPullRequests(list(prs), complete=complete)


def _mock_workspace(**overrides):
    ws = MagicMock()
    ws.id = overrides.get("id", uuid.uuid4())
    ws.name = overrides.get("name", "test-ws")
    ws.vcs_connection_id = overrides.get("vcs_connection_id", uuid.uuid4())
    ws.vcs_repo_url = overrides.get("vcs_repo_url", "https://github.com/org/repo")
    ws.vcs_branch = overrides.get("vcs_branch", "main")
    ws.working_directory = overrides.get("working_directory", "")
    ws.trigger_prefixes = overrides.get("trigger_prefixes", [])
    ws.vcs_last_commit_sha = overrides.get("vcs_last_commit_sha", "aaa111")
    ws.vcs_last_polled_at = overrides.get("vcs_last_polled_at", None)
    ws.vcs_last_attempted_at = overrides.get("vcs_last_attempted_at", None)
    ws.vcs_last_error = overrides.get("vcs_last_error", None)
    ws.vcs_last_error_at = overrides.get("vcs_last_error_at", None)
    # Mirrors the column default. A MagicMock attribute would be truthy, which
    # is the opposite of the shipped behaviour and would hide the gate.
    ws.allow_fork_pr_plans = overrides.get("allow_fork_pr_plans", False)
    # The operation declarations and the trigger opt-ins (#1974), explicit for
    # the reason above: truthy MagicMock attributes would make every push on
    # every one of these fixtures fire a configure as well as a plan.
    ws.plan_apply_enabled = overrides.get("plan_apply_enabled", True)
    ws.configure_enabled = overrides.get("configure_enabled", False)
    ws.helm_enabled = False
    ws.auto_configure_enabled = overrides.get("auto_configure_enabled", False)
    ws.configure_after_apply = overrides.get("configure_after_apply", False)
    ws.config_directory = overrides.get("config_directory", "")
    ws.default_playbook = overrides.get("default_playbook", "")
    ws.default_limit = overrides.get("default_limit", "")
    ws.locked = False
    ws.auto_apply = False
    ws.execution_mode = "agent"
    ws.engine_version = "1.11"
    ws.resource_cpu = "1"
    ws.resource_memory = "2Gi"
    ws.ee_resource_cpu = ""
    ws.ee_resource_memory = ""
    ws.owner_email = "test@example.com"
    return ws


def _mock_connection(**overrides):
    conn = MagicMock()
    conn.provider = overrides.get("provider", "github")
    conn.status = "active"
    conn.token = "fake-token"
    conn.server_url = ""
    conn.github_app_id = 123
    conn.github_installation_id = 456
    return conn


class TestChangesAffectPrefixes:
    """Unit tests for _changes_affect_prefixes helper."""

    def test_single_prefix_matches(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["infra/main.tf", "README.md"], ["infra"]) is True

    def test_multiple_prefixes_any_match(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["modules/vpc/main.tf"], ["infra", "modules"]) is True

    def test_no_prefix_matches(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["app/main.py", "README.md"], ["infra"]) is False

    def test_empty_prefix_list(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["infra/main.tf"], []) is False

    def test_prefix_collision(self):
        """'infra-old/main.tf' should NOT match prefix 'infra'."""
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["infra-old/main.tf"], ["infra"]) is False

    def test_trailing_slash_stripped(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["infra/main.tf"], ["infra/"]) is True

    def test_empty_changed_files(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes([], ["infra"]) is False

    def test_nested_subdirectory_matches(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["infra/prod/main.tf"], ["infra"]) is True

    def test_root_file_does_not_match(self):
        from terrapod.services.vcs_poller import _changes_affect_prefixes

        assert _changes_affect_prefixes(["main.tf"], ["infra"]) is False


class TestPollWorkspaceBranchFiltering:
    """Integration tests for subdirectory filtering in _poll_workspace_branch."""

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_skips_run_when_no_changes_in_directory(
        self, mock_sha, mock_changed, mock_create
    ):
        """When changes are outside working_directory, skip run but update SHA."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="terraform/prod",
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = ["app/main.py", "docs/README.md"]

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_not_called()
        assert ws.vcs_last_commit_sha == "bbb222"
        mock_db.commit.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_creates_run_when_changes_in_directory(self, mock_sha, mock_changed, mock_create):
        """When changes are in working_directory, create a run."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="terraform/prod",
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = ["terraform/prod/main.tf", "docs/README.md"]
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_no_filtering_without_working_directory(
        self, mock_sha, mock_changed, mock_create
    ):
        """When no working_directory set, always create run (no file check)."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(working_directory="", vcs_last_commit_sha="aaa111")
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_changed.assert_not_called()
        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_no_filtering_on_first_poll(self, mock_sha, mock_changed, mock_create):
        """First poll (no previous SHA) always creates run."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="infra",
            vcs_last_commit_sha="",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_changed.assert_not_called()
        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_falls_through_on_api_error(self, mock_sha, mock_changed, mock_create):
        """If get_changed_files fails, create the run anyway."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="infra",
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.side_effect = Exception("API error")
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_creates_run_when_truncated(self, mock_sha, mock_changed, mock_create):
        """When get_changed_files returns None (truncated), create run anyway."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="infra",
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = None  # truncated response
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_uses_trigger_prefixes_over_working_dir(
        self, mock_sha, mock_changed, mock_create
    ):
        """When trigger_prefixes is set, it overrides working_directory for filtering."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="infra",
            trigger_prefixes=["modules"],
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = ["modules/vpc/main.tf"]
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        # Change is in modules/ which matches trigger_prefixes, even though
        # it's outside working_directory ("infra")
        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_trigger_prefix_matches_outside_working_dir(
        self, mock_sha, mock_changed, mock_create
    ):
        """Trigger prefixes can match directories outside the working directory."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="environments/dev",
            trigger_prefixes=["environments/dev", "modules"],
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = ["modules/vpc/main.tf"]
        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_create.return_value = mock_run

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_trigger_prefixes_skip_when_no_match(self, mock_sha, mock_changed, mock_create):
        """When trigger_prefixes is set but no files match, skip the run."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(
            working_directory="environments/dev",
            trigger_prefixes=["environments/dev", "modules"],
            vcs_last_commit_sha="aaa111",
        )
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = ["environments/staging/main.tf", "README.md"]

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_not_called()
        assert ws.vcs_last_commit_sha == "bbb222"
        mock_db.commit.assert_called_once()


class TestPollWorkspaceVCSErrorTracking:
    """Tests for VCS error state tracking in _poll_workspace."""

    @patch("terrapod.services.vcs_poller._poll_workspace_prs")
    @patch("terrapod.services.vcs_poller._poll_workspace_branch")
    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_sets_last_polled_on_success(
        self, mock_parse, mock_resolve, mock_branch, mock_prs
    ):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        conn = _mock_connection()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = "main"
        mock_branch.return_value = None
        mock_prs.return_value = None

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_polled_at is not None
        assert ws.vcs_last_error is None
        assert ws.vcs_last_error_at is None

    @patch("terrapod.services.vcs_poller._poll_workspace_prs")
    @patch("terrapod.services.vcs_poller._poll_workspace_branch")
    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_sets_error_on_failure(self, mock_parse, mock_resolve, mock_branch, mock_prs):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        conn = _mock_connection()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = "main"
        mock_branch.side_effect = Exception("403 Forbidden")

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_error == "403 Forbidden"
        assert ws.vcs_last_error_at is not None

    @patch("terrapod.services.vcs_poller._poll_workspace_prs")
    @patch("terrapod.services.vcs_poller._poll_workspace_branch")
    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_clears_error_on_recovery(self, mock_parse, mock_resolve, mock_branch, mock_prs):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace(
            vcs_last_error="previous error",
            vcs_last_error_at=datetime.now(UTC),
        )
        conn = _mock_connection()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = "main"
        mock_branch.return_value = None
        mock_prs.return_value = None

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_polled_at is not None
        assert ws.vcs_last_error is None
        assert ws.vcs_last_error_at is None

    async def test_inactive_connection_sets_error(self):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        conn = _mock_connection()
        conn.status = "inactive"

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_error == "VCS connection is not active"
        assert ws.vcs_last_error_at is not None

    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_unparseable_url_sets_error(self, mock_parse):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace(vcs_repo_url="not-a-valid-url")
        conn = _mock_connection()
        mock_parse.return_value = None

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert "Cannot parse VCS repo URL" in ws.vcs_last_error
        assert ws.vcs_last_error_at is not None

    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_unresolvable_branch_sets_error(self, mock_parse, mock_resolve):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        conn = _mock_connection()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = None

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_error == "Cannot determine tracked branch"
        assert ws.vcs_last_error_at is not None


class TestPollWorkspaceBranchRaceCondition:
    """Tests for the CAS + dedup protection against concurrent VCS polls (issue #217)."""

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_cas_success_proceeds_to_create_run(self, mock_sha, mock_create):
        """When the CAS affects a row (no concurrent poll won), we create a run."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(vcs_last_commit_sha="aaa111", working_directory="")
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"
        mock_create.return_value = MagicMock(id=uuid.uuid4())

        # Simulate CAS affecting 1 row: scalar_one_or_none returns a non-None id
        cas_result = MagicMock()
        cas_result.scalar_one_or_none = MagicMock(return_value=ws.id)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=cas_result)

        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_called_once()
        assert ws.vcs_last_commit_sha == "bbb222"

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_cas_miss_bails_without_creating_run(self, mock_sha, mock_create):
        """When the CAS affects zero rows (another poll won the race), bail silently."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(vcs_last_commit_sha="aaa111", working_directory="")
        conn = _mock_connection()
        mock_sha.return_value = "bbb222"

        # Simulate CAS affecting 0 rows: scalar_one_or_none returns None
        cas_result = MagicMock()
        cas_result.scalar_one_or_none = MagicMock(return_value=None)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=cas_result)

        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        mock_create.assert_not_called()
        # The losing poll must not mutate the in-memory ws state
        assert ws.vcs_last_commit_sha == "aaa111"

    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_sha_unchanged_early_returns(self, mock_sha):
        """If the branch SHA still matches vcs_last_commit_sha, no CAS attempted."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(vcs_last_commit_sha="aaa111")
        conn = _mock_connection()
        mock_sha.return_value = "aaa111"

        mock_db = AsyncMock()
        await _poll_workspace_branch(mock_db, ws, conn, "org", "repo", "main")

        # No DB writes at all — early return before CAS
        mock_db.execute.assert_not_called()
        mock_db.commit.assert_not_called()


class TestCreateVcsRunDedup:
    """Defensive dedup in _create_vcs_run prevents duplicate runs for the same commit."""

    async def test_returns_none_when_duplicate_exists(self):
        """If a run already exists for (workspace, sha, branch, pr_number), skip."""
        from terrapod.services.vcs_poller import _create_vcs_run

        ws = _mock_workspace()
        conn = _mock_connection()

        existing_run = MagicMock()
        existing_run.id = uuid.uuid4()

        # First mock_db.execute call is the dedup SELECT — return existing run
        dedup_result = MagicMock()
        dedup_result.scalar_one_or_none = MagicMock(return_value=existing_run)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=dedup_result)

        with patch(
            "terrapod.services.vcs_archive_cache.VCSArchiveCache.get_or_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch:
            run = await _create_vcs_run(
                mock_db, ws, conn, "org", "repo", "bbb222", "main", message="test"
            )

        assert run is None
        # We must bail before wasting bandwidth on the archive download
        mock_fetch.assert_not_called()

    async def test_dedup_distinguishes_pr_number(self):
        """A PR-scoped run must not dedup against a branch-push run with the same SHA."""
        from terrapod.services.vcs_poller import _create_vcs_run

        ws = _mock_workspace()
        conn = _mock_connection()

        # Dedup query returns nothing (no matching run exists)
        dedup_result = MagicMock()
        dedup_result.scalar_one_or_none = MagicMock(return_value=None)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=dedup_result)

        # Simulate the archive fetch failing so we don't need to mock the whole
        # create-run chain — the assertion is that dedup passed (cache was tried).
        with patch(
            "terrapod.services.vcs_archive_cache.VCSArchiveCache.get_or_fetch",
            new_callable=AsyncMock,
            side_effect=RuntimeError("stop here"),
        ) as mock_fetch:
            run = await _create_vcs_run(
                mock_db,
                ws,
                conn,
                "org",
                "repo",
                "bbb222",
                "main",
                pr_number=42,
                message="test",
            )

        assert run is None  # Fetch failed, returns None
        mock_fetch.assert_called_once()  # But dedup let us through — the key assertion


# ── poll_cycle parallelism + repo-scoped immediate polls ─────────────


class TestPollCycleParallel:
    @pytest.mark.asyncio
    async def test_poll_cycle_polls_workspaces_in_parallel(self):
        """poll_cycle must not serialise per-workspace polls — each workspace
        runs in its own session, all concurrently, bounded by a semaphore."""
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        from terrapod.services.vcs_poller import poll_cycle

        ws_ids = [uuid.uuid4() for _ in range(5)]

        # get_db_session() is a context manager yielding the db.
        mock_db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=[(wid,) for wid in ws_ids])
        mock_db.execute = AsyncMock(return_value=select_result)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        # Track concurrent entries rather than timing — robust on slow CI.
        in_flight: list[int] = [0]
        max_in_flight: list[int] = [0]
        entered = 0

        async def fake_owned_poll(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            import asyncio as _a

            nonlocal entered
            async with semaphore:
                entered += 1
                in_flight[0] += 1
                max_in_flight[0] = max(max_in_flight[0], in_flight[0])
                # Yield so other coroutines can enter before we release.
                await _a.sleep(0.01)
                in_flight[0] -= 1

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=mock_ctx),
            patch(
                "terrapod.services.vcs_poller._poll_workspace_owned",
                side_effect=fake_owned_poll,
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new_callable=AsyncMock,
                return_value={},
            ),
        ):
            await poll_cycle()

        # All 5 workspaces should execute, with at least 2 concurrently. If the
        # poller were serial, max_in_flight would be 1.
        assert entered == 5
        assert max_in_flight[0] >= 2, (
            f"workspaces never ran concurrently (max_in_flight={max_in_flight[0]}) — not parallel"
        )

    @pytest.mark.asyncio
    async def test_immediate_poll_filters_to_matching_repo(self):
        """handle_immediate_poll narrows the set to workspaces whose
        parsed (owner, repo) exactly matches the webhook's repo.

        Workspaces for a different repo — even one whose URL is a suffix
        of the target (wrapper/example-org/example-repo), or a
        different host — must NOT be polled.
        """
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        from terrapod.services.vcs_poller import handle_immediate_poll

        # 4 workspaces: 2 match, 2 do not. Rows are (id, url, provider)
        # — provider lets us avoid parsing a gitlab URL with github's
        # parser and vice-versa.
        matched_https = uuid.uuid4()
        matched_ssh = uuid.uuid4()
        other_repo = uuid.uuid4()
        suffix_collision = uuid.uuid4()

        rows = [
            (matched_https, "https://github.com/example-org/example-repo", "github"),
            (matched_ssh, "git@github.com:example-org/example-repo.git", "github"),
            (other_repo, "https://github.com/example-org/other-repo", "github"),
            (
                suffix_collision,
                "https://github.com/wrapper/example-org/example-repo",
                "github",
            ),
        ]

        mock_db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=rows)
        mock_db.execute = AsyncMock(return_value=select_result)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        polled: list[uuid.UUID] = []

        async def fake_owned_poll(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            polled.append(ws_id)

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=mock_ctx),
            patch(
                "terrapod.services.vcs_poller._poll_workspace_owned",
                side_effect=fake_owned_poll,
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new_callable=AsyncMock,
                return_value={},
            ),
        ):
            await handle_immediate_poll({"repo": "example-org/example-repo"})

        # Only the two exact-match workspaces were polled.
        assert sorted(polled) == sorted([matched_https, matched_ssh])

    @pytest.mark.asyncio
    async def test_immediate_poll_underscore_repo_is_exact(self):
        """A repo named `my_repo` must match only `my_repo`, not `myXrepo`.
        Exact (owner, repo) comparison makes this trivial — this test
        guards against regressing to a LIKE-based filter.
        """
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        from terrapod.services.vcs_poller import handle_immediate_poll

        matched = uuid.uuid4()
        collision = uuid.uuid4()

        rows = [
            (matched, "https://github.com/ns/my_repo_v2", "github"),
            (collision, "https://github.com/ns/myXrepoXv2", "github"),
        ]

        mock_db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=rows)
        mock_db.execute = AsyncMock(return_value=select_result)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        polled: list[uuid.UUID] = []

        async def fake_owned_poll(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            polled.append(ws_id)

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=mock_ctx),
            patch(
                "terrapod.services.vcs_poller._poll_workspace_owned",
                side_effect=fake_owned_poll,
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new_callable=AsyncMock,
                return_value={},
            ),
        ):
            await handle_immediate_poll({"repo": "ns/my_repo_v2"})

        assert polled == [matched]

    @pytest.mark.asyncio
    async def test_immediate_poll_does_not_cross_providers(self):
        """A GitHub webhook for `ns/repo` must not match a GitLab
        workspace that tracks a same-slugged `gitlab.com/ns/repo` —
        the two providers' URL parsers each accept the other's shape.
        Filter must scope to the webhook source's provider.
        """
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        from terrapod.services.vcs_poller import handle_immediate_poll

        github_match = uuid.uuid4()

        # DB would normally apply the VCSConnection.provider == "github"
        # filter in the query itself; we mock the DB so we simulate by
        # only returning github rows.
        rows = [(github_match, "https://github.com/ns/repo", "github")]

        mock_db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=rows)
        mock_db.execute = AsyncMock(return_value=select_result)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        polled: list[uuid.UUID] = []

        async def fake_owned_poll(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            polled.append(ws_id)

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=mock_ctx),
            patch(
                "terrapod.services.vcs_poller._poll_workspace_owned",
                side_effect=fake_owned_poll,
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new_callable=AsyncMock,
                return_value={},
            ),
        ):
            await handle_immediate_poll({"repo": "ns/repo", "provider": "github"})

        # Find the workspace-id select among the emitted statements (the
        # first `execute` is now the autodiscovery-rule fetch added by
        # #283; the workspace-id select comes after).
        provider_filtered = [
            str(call[0][0].compile(compile_kwargs={"literal_binds": True}))
            for call in mock_db.execute.await_args_list
            if "workspaces" in str(call[0][0])
            and "vcs_connections.provider"
            in str(call[0][0].compile(compile_kwargs={"literal_binds": True}))
        ]
        assert provider_filtered, (
            "expected at least one workspace SELECT with vcs_connections.provider filter"
        )
        assert "vcs_connections.provider = 'github'" in provider_filtered[0]
        assert polled == [github_match]

    @pytest.mark.asyncio
    async def test_immediate_poll_parses_workspace_url_with_its_own_provider(self):
        """Even if both workspaces' URLs look parseable by github's
        parser, only the github-connected one matches a github webhook.
        """
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        github_ws = uuid.uuid4()
        gitlab_ws = uuid.uuid4()

        # In prod the provider filter in SQL would exclude the gitlab row
        # entirely; include both here to prove the Python-side parser
        # dispatch would also behave correctly if a gitlab row leaked in.
        rows = [
            (github_ws, "https://github.com/ns/repo", "github"),
            (gitlab_ws, "https://gitlab.com/ns/repo", "gitlab"),
        ]

        mock_db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=rows)
        mock_db.execute = AsyncMock(return_value=select_result)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        # Call the inner helper directly (bypassing handle_immediate_poll's
        # SQL-side provider filter) so we can verify the Python-side
        # parser dispatch behaves correctly on a mixed row set.
        from terrapod.services.vcs_poller import _select_workspace_ids

        with patch("terrapod.services.vcs_poller.get_db_session", return_value=mock_ctx):
            async with mock_ctx as fake_db:
                result = await _select_workspace_ids(fake_db, repo="ns/repo")

        # Both rows parse via their own provider; both have slug ns/repo;
        # both match. This demonstrates the dispatch is by workspace
        # provider, not by a single hard-coded parser.
        assert sorted(result) == sorted([github_ws, gitlab_ws])

    @pytest.mark.asyncio
    async def test_unknown_provider_is_warned_and_skipped(self):
        """An unknown provider row must NOT silently fall through to the
        github parser. The defensive warn-and-skip is dead code today
        (the DB only holds github/gitlab), but it's the tripwire that
        catches a future provider addition without a dispatch update.
        """
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        from terrapod.services.vcs_poller import _select_workspace_ids

        bitbucket_ws = uuid.uuid4()
        rows = [(bitbucket_ws, "https://bitbucket.org/ns/repo", "bitbucket")]

        mock_db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=rows)
        mock_db.execute = AsyncMock(return_value=select_result)

        with patch("terrapod.services.vcs_poller.logger.warning") as mock_warn:
            result = await _select_workspace_ids(mock_db, repo="ns/repo")

        assert result == []
        mock_warn.assert_called_once()
        # The warning should identify the offending provider.
        call_kwargs = mock_warn.call_args.kwargs
        assert call_kwargs.get("provider") == "bitbucket"

    @pytest.mark.asyncio
    async def test_immediate_poll_no_matches_returns_quickly(self):
        """When no workspaces match the repo, nothing is polled."""
        import uuid
        from unittest.mock import AsyncMock, MagicMock, patch

        from terrapod.services.vcs_poller import handle_immediate_poll

        mock_db = AsyncMock()
        select_result = MagicMock()
        # A workspace exists for a different repo; it must not be polled.
        select_result.all = MagicMock(
            return_value=[(uuid.uuid4(), "https://github.com/someone/else", "github")]
        )
        mock_db.execute = AsyncMock(return_value=select_result)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=mock_ctx),
            patch("terrapod.services.vcs_poller._poll_workspace_owned") as mock_poll,
        ):
            await handle_immediate_poll({"repo": "nobody/has-this"})

        mock_poll.assert_not_called()


class TestDescribeVCSError:
    """#1089 — the error a workspace reports must name the actual cause.

    Both providers call `raise_for_status()`, so the status and rate-limit
    headers are already on the exception. They were being discarded, which is
    how a provider-wide rate limit came out as a flat per-workspace message.
    """

    def _status_error(self, status: int, headers: dict[str, str] | None = None):
        import httpx

        request = httpx.Request("GET", "https://api.github.com/repos/org/repo")
        response = httpx.Response(status, headers=headers or {}, request=request)
        return httpx.HTTPStatusError("err", request=request, response=response)

    def test_github_rate_limit_names_the_rate_limit(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        msg = describe_vcs_error(
            self._status_error(403, {"x-ratelimit-remaining": "0"}),
        )
        assert "rate limit" in msg.lower()
        assert "403" in msg

    def test_gitlab_spelling_of_the_rate_limit_headers(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        # GitLab spells them RateLimit-*; httpx headers are case-insensitive so
        # one lookup must cover both providers.
        msg = describe_vcs_error(self._status_error(429, {"ratelimit-remaining": "0"}))
        assert "rate limit" in msg.lower()

    def test_retry_after_is_surfaced(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        msg = describe_vcs_error(self._status_error(429, {"retry-after": "60"}))
        assert "60" in msg

    def test_reset_epoch_rendered_as_a_duration(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        # An absolute epoch is useless in a UI banner; the operator wants "how long".
        future = int(datetime.now(UTC).timestamp()) + 300
        msg = describe_vcs_error(
            self._status_error(
                403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(future)}
            )
        )
        assert "resets in" in msg

    def test_auth_failure_is_not_reported_as_a_rate_limit(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        # A 401 has no rate-limit headers — it must not be swept into that branch,
        # which would send triage in exactly the wrong direction.
        msg = describe_vcs_error(self._status_error(401))
        assert "rate limit" not in msg.lower()
        assert "401" in msg

    def test_403_without_rate_limit_headers_stays_a_403(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        # A plain permission denial also returns 403. Only the headers distinguish it.
        msg = describe_vcs_error(self._status_error(403))
        assert "rate limit" not in msg.lower()
        assert "403" in msg

    def test_timeout_says_so(self):
        import httpx

        from terrapod.services.vcs_poller import describe_vcs_error

        msg = describe_vcs_error(httpx.ConnectTimeout("timed out"))
        assert "timed out" in msg.lower()

    def test_transport_error_says_unreachable(self):
        import httpx

        from terrapod.services.vcs_poller import describe_vcs_error

        msg = describe_vcs_error(httpx.ConnectError("no route to host"))
        assert "cannot reach" in msg.lower()

    def test_plain_exception_keeps_its_own_message(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        assert describe_vcs_error(Exception("403 Forbidden")) == "403 Forbidden"

    def test_message_less_exception_falls_back_to_its_type(self):
        from terrapod.services.vcs_poller import describe_vcs_error

        assert describe_vcs_error(KeyError()) == "KeyError"


class TestPollAttemptedAt:
    """#1089 — a stalled workspace must be detectable from the API alone.

    `vcs_last_polled_at` only advances on success, so on its own it cannot
    distinguish "not due yet" from "failing every cycle".
    """

    @patch("terrapod.services.vcs_poller._poll_workspace_prs")
    @patch("terrapod.services.vcs_poller._poll_workspace_branch")
    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_stamped_on_success(self, mock_parse, mock_resolve, mock_branch, mock_prs):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = "main"
        mock_branch.return_value = None
        mock_prs.return_value = None
        mock_db = AsyncMock()
        mock_db.get.return_value = _mock_connection()

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_attempted_at is not None

    @patch("terrapod.services.vcs_poller._poll_workspace_prs")
    @patch("terrapod.services.vcs_poller._poll_workspace_branch")
    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_stamped_on_failure_too(self, mock_parse, mock_resolve, mock_branch, mock_prs):
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = "main"
        mock_branch.side_effect = Exception("boom")
        mock_db = AsyncMock()
        mock_db.get.return_value = _mock_connection()

        await _poll_workspace(mock_db, ws)

        # This is the point: the attempt is recorded even though the poll failed
        # and `vcs_last_polled_at` never moved.
        assert ws.vcs_last_attempted_at is not None
        assert ws.vcs_last_polled_at is None

    async def test_stamped_before_the_connection_lookup_can_fail(self):
        from terrapod.services.vcs_poller import _poll_workspace

        # An inactive connection returns early. The attempt must still be on record
        # — otherwise the earliest failures are exactly the invisible ones.
        ws = _mock_workspace()
        conn = _mock_connection()
        conn.status = "inactive"
        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        await _poll_workspace(mock_db, ws)

        assert ws.vcs_last_attempted_at is not None


class TestPollFailureSurvivesRollback:
    """#1089 — the rollback used to discard the very error it had just recorded.

    That is why a stalled workspace could report `vcs-last-error: null`: the
    poll set the error, something later in the transaction failed, and the
    rollback took the error record down with it.
    """

    @patch("terrapod.services.vcs_poller._record_poll_failure")
    @patch("terrapod.services.vcs_poller._poll_workspace")
    @patch("terrapod.services.vcs_poller.get_db_session")
    async def test_failure_is_re_recorded_after_rollback(
        self, mock_session, mock_poll, mock_record
    ):
        import contextlib

        from terrapod.services.vcs_poller import _poll_workspace_owned

        ws = _mock_workspace()
        db = AsyncMock()
        db.get.return_value = ws

        @contextlib.asynccontextmanager
        async def _session():
            yield db

        mock_session.side_effect = lambda: _session()
        mock_poll.side_effect = Exception("commit blew up")

        await _poll_workspace_owned(ws.id, asyncio.Semaphore(1), None, {})

        db.rollback.assert_awaited()
        mock_record.assert_awaited_once()
        # And it re-records the real cause, not a placeholder.
        assert "commit blew up" in mock_record.await_args.args[1]

    @patch("terrapod.services.vcs_poller.get_db_session")
    async def test_record_poll_failure_writes_in_its_own_transaction(self, mock_session):
        import contextlib

        from terrapod.services.vcs_poller import _record_poll_failure

        db = AsyncMock()

        @contextlib.asynccontextmanager
        async def _session():
            yield db

        mock_session.side_effect = lambda: _session()

        await _record_poll_failure(uuid.uuid4(), "rate limited")

        # A targeted UPDATE, committed — it must not depend on the session that
        # just failed, nor on any state that was rolled back.
        db.execute.assert_awaited_once()
        db.commit.assert_awaited_once()

    @patch("terrapod.services.vcs_poller.get_db_session")
    async def test_record_poll_failure_never_raises(self, mock_session):
        from terrapod.services.vcs_poller import _record_poll_failure

        # If the database is what is failing there is nowhere to record anything,
        # but that must not take the poll cycle down with it.
        mock_session.side_effect = Exception("database is down")

        await _record_poll_failure(uuid.uuid4(), "whatever")


class TestMetadataDeduplication:
    """#1096 — workspaces sharing a repo must not each re-ask the provider.

    The cache lives in `vcs_metadata_cache` and is unit-tested there. These
    assert the poller's thin provider wrappers are actually wired to it — a
    cache nothing routes through would save nothing.
    """

    async def test_branch_sha_deduped_across_workspaces(self):
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _get_branch_sha

        conn = _mock_connection()
        conn.id = uuid.uuid4()
        meta = VCSMetadataCache()

        with patch(
            "terrapod.services.vcs_poller._provider_get_branch_sha",
            new_callable=AsyncMock,
            return_value="deadbeef",
        ) as prov:
            # Eleven workspaces on one repo+branch, as in a real monorepo estate.
            for _ in range(11):
                assert await _get_branch_sha(conn, "org", "repo", "main", meta=meta) == "deadbeef"

        assert prov.await_count == 1

    async def test_open_prs_deduped_across_workspaces(self):
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _list_open_prs

        conn = _mock_connection()
        conn.id = uuid.uuid4()
        meta = VCSMetadataCache()

        with patch(
            "terrapod.services.github_service.list_open_pull_requests",
            new_callable=AsyncMock,
            return_value=[],
        ) as prov:
            for _ in range(11):
                assert await _list_open_prs(conn, "org", "repo", "main", meta=meta) == []

        assert prov.await_count == 1

    async def test_default_branch_deduped_across_workspaces(self):
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _get_default_branch

        conn = _mock_connection()
        conn.id = uuid.uuid4()
        meta = VCSMetadataCache()

        with patch(
            "terrapod.services.vcs_poller._provider_get_default_branch",
            new_callable=AsyncMock,
            return_value="main",
        ) as prov:
            for _ in range(5):
                assert await _get_default_branch(conn, "org", "repo", meta=meta) == "main"

        assert prov.await_count == 1

    async def test_without_a_cache_behaviour_is_unchanged(self):
        """One-shot callers (UI-queued runs, module-impact) pass no cache."""
        from terrapod.services.vcs_poller import _get_branch_sha

        conn = _mock_connection()
        conn.id = uuid.uuid4()

        with patch(
            "terrapod.services.vcs_poller._provider_get_branch_sha",
            new_callable=AsyncMock,
            return_value="deadbeef",
        ) as prov:
            for _ in range(3):
                await _get_branch_sha(conn, "org", "repo", "main", meta=None)

        assert prov.await_count == 3, "no cache passed -> no caching, exactly as before"

    async def test_different_branches_are_not_conflated(self):
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _get_branch_sha

        conn = _mock_connection()
        conn.id = uuid.uuid4()
        meta = VCSMetadataCache()

        async def by_branch(_c, _o, _r, branch):
            return f"sha-of-{branch}"

        with patch(
            "terrapod.services.vcs_poller._provider_get_branch_sha",
            new=AsyncMock(side_effect=by_branch),
        ) as prov:
            assert await _get_branch_sha(conn, "org", "repo", "main", meta=meta) == "sha-of-main"
            assert (
                await _get_branch_sha(conn, "org", "repo", "develop", meta=meta) == "sha-of-develop"
            )

        assert prov.await_count == 2


class TestPollCycleFailuresAreNotSilent:
    """#1096 — a poll cycle must never fail silently.

    `asyncio.gather(return_exceptions=True)` keeps one bad workspace from
    killing the cycle, which is right. But it also swallowed defects in the
    poller itself: while building the metadata cache, a stale call signature
    made every poll raise TypeError, ZERO workspaces were polled, and the cycle
    still reported success. For VCS change detection that is the worst possible
    failure — silence is indistinguishable from "nothing changed".
    """

    def test_partial_failure_is_logged(self):
        from terrapod.services.vcs_poller import _log_cycle_failures

        ids = [uuid.uuid4() for _ in range(3)]
        with patch("terrapod.services.vcs_poller.logger") as log:
            _log_cycle_failures([None, RuntimeError("boom"), None], ids)

        assert log.error.called, "a failed workspace poll must be logged, not dropped"
        # Partial failure is not the total-outage alarm.
        msgs = [c.args[0] for c in log.error.call_args_list]
        assert not any("change detection is down" in m for m in msgs)

    def test_total_failure_raises_the_louder_alarm(self):
        from terrapod.services.vcs_poller import _log_cycle_failures

        ids = [uuid.uuid4() for _ in range(3)]
        with patch("terrapod.services.vcs_poller.logger") as log:
            _log_cycle_failures([TypeError("bad signature")] * 3, ids)

        msgs = [c.args[0] for c in log.error.call_args_list]
        assert any("change detection is down" in m for m in msgs), (
            "every workspace failing is an outage and must say so explicitly"
        )

    def test_clean_cycle_logs_nothing(self):
        from terrapod.services.vcs_poller import _log_cycle_failures

        with patch("terrapod.services.vcs_poller.logger") as log:
            _log_cycle_failures([None, None], [uuid.uuid4(), uuid.uuid4()])

        assert not log.error.called

    def test_no_workspaces_is_not_an_outage(self):
        """An empty estate polls nothing; that is not a failure."""
        from terrapod.services.vcs_poller import _log_cycle_failures

        with patch("terrapod.services.vcs_poller.logger") as log:
            _log_cycle_failures([], [])

        assert not log.error.called


class TestCommitClaimReleasedOnFailure:
    """#1099 — the claim is committed before the run exists, so a failure that
    does not release it makes the poller skip that commit permanently."""

    @patch("terrapod.services.vcs_poller._release_commit_claim")
    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_release_on_run_creation_failure(self, mock_sha, mock_create, mock_release):
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(vcs_last_commit_sha="aaa111")
        mock_sha.return_value = "bbb222"
        mock_create.side_effect = RuntimeError("archive download failed")

        with pytest.raises(RuntimeError, match="archive download failed"):
            await _poll_workspace_branch(AsyncMock(), ws, _mock_connection(), "org", "repo", "main")

        # Rolled back to the sha we were on before the claim, not to the claim.
        mock_release.assert_awaited_once_with(ws.id, "bbb222", "aaa111")

    @patch("terrapod.services.vcs_poller._release_commit_claim")
    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_failure_still_propagates(self, mock_sha, mock_create, mock_release):
        """The caller records the poll failure (#1089) — releasing must not swallow it."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(vcs_last_commit_sha="aaa111")
        mock_sha.return_value = "bbb222"
        mock_create.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await _poll_workspace_branch(AsyncMock(), ws, _mock_connection(), "org", "repo", "main")

    @patch("terrapod.services.vcs_poller._release_commit_claim")
    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_no_release_on_success(self, mock_sha, mock_create, mock_release):
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(vcs_last_commit_sha="aaa111")
        mock_sha.return_value = "bbb222"
        mock_create.return_value = MagicMock(id=uuid.uuid4())

        await _poll_workspace_branch(AsyncMock(), ws, _mock_connection(), "org", "repo", "main")

        mock_release.assert_not_awaited()

    @patch("terrapod.services.vcs_poller._release_commit_claim")
    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._get_branch_sha")
    async def test_no_release_when_prefixes_deliberately_skip_the_run(
        self, mock_sha, mock_changed, mock_create, mock_release
    ):
        """Skipping because nothing matched the trigger prefixes is a decision,
        not a failure — the commit really has been handled."""
        from terrapod.services.vcs_poller import _poll_workspace_branch

        ws = _mock_workspace(working_directory="terraform/prod", vcs_last_commit_sha="aaa111")
        mock_sha.return_value = "bbb222"
        mock_changed.return_value = ["docs/README.md"]

        await _poll_workspace_branch(AsyncMock(), ws, _mock_connection(), "org", "repo", "main")

        mock_create.assert_not_called()
        mock_release.assert_not_awaited()


class TestPollWorkspacePassesMetadataCacheCorrectly:
    """Regression: the poll-cycle argument binding into the per-repo helpers.

    v1.3.0 shipped a total VCS outage — every VCS-connected workspace failed
    every cycle with `'list' object has no attribute 'get_or_fetch'`. The tail
    of `_poll_workspace_branch`/`_poll_workspace_prs` is
    `(cache, meta, fetch_paths)`, but `_poll_workspace` passed them positionally
    as `(cache, fetch_paths, meta)`, so the `fetch_paths` LIST landed in the
    `meta` slot and the metadata cache landed in `fetch_paths`.

    Nothing caught it because every other `_poll_workspace` test omits `meta`
    entirely (taking the `meta is None` short-circuit inside the helpers), and
    the tests that do build a `VCSMetadataCache` call the inner helpers
    directly. Production is the only caller that passes BOTH — which is exactly
    what these tests do, mocking only at the provider boundary so the real
    argument binding is exercised.
    """

    @patch("terrapod.services.vcs_poller.github_service.list_open_pull_requests_for_repo")
    @patch("terrapod.services.vcs_poller._provider_get_branch_sha")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_poll_with_meta_and_fetch_paths_does_not_error(
        self, mock_parse, mock_sha, mock_prs
    ):
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace(vcs_last_commit_sha="aaa111")
        conn = _mock_connection()
        mock_parse.return_value = ("org", "repo")
        # No new commit and no open PRs: the poll should be a clean no-op.
        #
        # Mocked at the REPO-WIDE provider boundary, which is what the PR half
        # of a poll calls since #2349. Mocking the branch-scoped lister instead
        # leaves the real one reachable, and it fails on the MagicMock
        # connection's key -- recorded on the workspace rather than raised,
        # which is precisely the shape this test exists to catch.
        mock_sha.return_value = "aaa111"
        mock_prs.return_value = _listing([])

        mock_db = AsyncMock()
        mock_db.get.return_value = conn
        # Closed-PR reconciliation queries the DB even on a no-op cycle, so the
        # execute() result needs the real shape; a bare AsyncMock returns a
        # coroutine from .scalars(). Empty result keeps this a clean no-op.
        empty = MagicMock()
        empty.scalars.return_value.all.return_value = []
        empty.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = empty

        meta = VCSMetadataCache()
        paths_unions = {(conn.id, "org", "repo"): ["environments/dev"]}

        await _poll_workspace(mock_db, ws, meta=meta, paths_unions=paths_unions)

        # The transposition surfaced as a caught exception recorded on the
        # workspace, not a raise — so asserting "no error" is the real check.
        assert ws.vcs_last_error is None, f"poll recorded an error: {ws.vcs_last_error}"
        assert ws.vcs_last_polled_at is not None

    @patch("terrapod.services.vcs_poller._poll_workspace_prs")
    @patch("terrapod.services.vcs_poller._poll_workspace_branch")
    @patch("terrapod.services.vcs_poller._resolve_branch")
    @patch("terrapod.services.vcs_poller._parse_repo_url")
    async def test_meta_and_fetch_paths_bind_to_their_own_parameters(
        self, mock_parse, mock_resolve, mock_branch, mock_prs
    ):
        """Pin the binding itself, so a future positional call fails loudly."""
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _poll_workspace

        ws = _mock_workspace()
        conn = _mock_connection()
        mock_parse.return_value = ("org", "repo")
        mock_resolve.return_value = "main"
        mock_branch.return_value = None
        mock_prs.return_value = None

        mock_db = AsyncMock()
        mock_db.get.return_value = conn

        meta = VCSMetadataCache()
        await _poll_workspace(
            mock_db,
            ws,
            meta=meta,
            paths_unions={(conn.id, "org", "repo"): ["environments/dev"]},
        )

        for mock in (mock_branch, mock_prs):
            kwargs = mock.call_args.kwargs
            assert kwargs["meta"] is meta, (
                f"{mock._mock_name or 'helper'} got meta={type(kwargs['meta']).__name__}"
            )
            assert kwargs["fetch_paths"] == ["environments/dev"]


class _FakeRedis:
    """Enough of the Redis surface for the skip marker, and nothing else.

    Deliberately a fake rather than a mock of `_pr_decision_is_remembered` /
    `_remember_pr_decision`: those two wrappers ARE the fix, so mocking them
    leaves their bodies — the key format, the TTL, the bool coercion, the
    swallowing `except` — unexecuted, and a regression in any of them would
    silently restore #1330 with a green suite. This mocks the boundary below
    them instead, per the AGENTS.md rule (#1332).
    """

    def __init__(self):
        self.store: dict[str, str] = {}
        self.set_calls: list[tuple[str, int | None]] = []

    async def exists(self, key):
        return 1 if key in self.store else 0

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.set_calls.append((key, ex))


class TestFilteredPRIsDecidedOnce:
    """A PR the trigger-prefix filter rejects must be decided once, not once
    per cycle (#1330) — and the decision must not outlive its inputs (#1332).

    The loop's "already handled" guard looks for a Run, so every path that
    creates one terminates. The filter is the only path that creates no run —
    which made a deliberate skip indistinguishable from "never processed", so
    it was re-evaluated against the provider every 60s forever. On one instance
    that was 11,439 redundant compare calls an hour against a 5,000/hr budget.
    """

    def _prs(self, number=7, head_sha="ccc333"):
        pr = MagicMock()
        pr.number = number
        pr.head_sha = head_sha
        pr.head_ref = "feature"
        pr.title = "some app change"
        # Same-repository PR. Stated rather than left to MagicMock truthiness:
        # a bare attribute reads as "from a fork", and these tests would then
        # pass only because the workspace mock's opt-in is truthy too.
        pr.from_fork = False
        # The branch the PR targets. Stated rather than left to MagicMock for
        # the same reason as `from_fork` above: `_poll_workspace_prs` filters
        # the repo-wide listing on `base_ref == branch` (#2349), and an
        # auto-mock attribute matches no branch, so the PR would simply vanish
        # from the planning loop and every assertion here would pass vacuously.
        pr.base_ref = "main"
        return [pr]

    def _db_with_no_existing_run(self):
        """No Run row for this PR+SHA — which is the state a filtered PR is
        permanently in, since the skip never creates one."""
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        result.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result)
        return db

    async def _cycle(self, ws, redis, prs):
        """One poll cycle against a real Redis-backed memo."""
        from terrapod.services.vcs_poller import _poll_workspace_prs

        with patch("terrapod.redis.client.get_redis_client", return_value=redis):
            await _poll_workspace_prs(
                self._db_with_no_existing_run(), ws, _mock_connection(), "org", "repo", "main"
            )
        return prs

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._list_all_open_prs")
    async def test_the_second_cycle_costs_no_provider_call(
        self, mock_prs, mock_changed, mock_create
    ):
        """The defect itself, driven end to end: two cycles, one compare call."""
        redis = _FakeRedis()
        ws = _mock_workspace(trigger_prefixes=["terraform/auth0"], vcs_last_commit_sha="aaa111")
        mock_prs.return_value = _listing(self._prs())
        mock_changed.return_value = ["frontend/app.tsx"]  # no prefix match

        await self._cycle(ws, redis, mock_prs)
        assert mock_changed.await_count == 1
        assert len(redis.store) == 1, "the skip was not recorded"

        # Nothing about the PR or the workspace has changed, so the second
        # cycle must reach its decision from the marker alone.
        await self._cycle(ws, redis, mock_prs)
        assert mock_changed.await_count == 1, "re-evaluated a PR already decided"
        mock_create.assert_not_called()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._list_all_open_prs")
    async def test_editing_the_prefixes_re_evaluates(self, mock_prs, mock_changed, mock_create):
        """#1332: widening a prefix is exactly what an operator does when a PR
        is not planning, so it must dislodge the skip rather than be swallowed
        by it for the TTL."""
        redis = _FakeRedis()
        ws = _mock_workspace(trigger_prefixes=["terraform/auth0"], vcs_last_commit_sha="aaa111")
        mock_prs.return_value = _listing(self._prs())
        mock_changed.return_value = ["frontend/app.tsx"]
        mock_create.return_value = MagicMock(id=uuid.uuid4())

        await self._cycle(ws, redis, mock_prs)
        assert mock_changed.await_count == 1
        mock_create.assert_not_called()

        # The operator notices the prefix was wrong and widens it.
        ws.trigger_prefixes = ["frontend"]

        await self._cycle(ws, redis, mock_prs)
        assert mock_changed.await_count == 2, "stale marker suppressed the re-evaluation"
        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._list_all_open_prs")
    async def test_a_new_head_sha_is_evaluated_afresh(self, mock_prs, mock_changed, mock_create):
        """A PR update is a new head SHA, so it must not inherit the old skip."""
        redis = _FakeRedis()
        ws = _mock_workspace(trigger_prefixes=["terraform/auth0"], vcs_last_commit_sha="aaa111")
        mock_prs.return_value = _listing(self._prs())
        mock_changed.return_value = ["frontend/app.tsx"]
        mock_create.return_value = MagicMock(id=uuid.uuid4())

        await self._cycle(ws, redis, mock_prs)
        assert mock_changed.await_count == 1

        # The author pushes a commit that does touch the watched subtree.
        mock_prs.return_value = _listing(self._prs(head_sha="ddd444"))
        mock_changed.return_value = ["terraform/auth0/main.tf"]

        await self._cycle(ws, redis, mock_prs)
        assert mock_changed.await_count == 2, "a new head SHA reused the old decision"
        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._list_all_open_prs")
    async def test_the_marker_carries_a_bounded_ttl(self, mock_prs, mock_changed, mock_create):
        """A marker that never expired would make a rewound tracked branch a
        permanent suppression rather than a temporary one."""
        from terrapod.services.vcs_poller import _PR_SKIP_TTL_SECONDS

        redis = _FakeRedis()
        ws = _mock_workspace(trigger_prefixes=["terraform/auth0"], vcs_last_commit_sha="aaa111")
        mock_prs.return_value = _listing(self._prs())
        mock_changed.return_value = ["frontend/app.tsx"]

        await self._cycle(ws, redis, mock_prs)

        assert len(redis.set_calls) == 1
        key, ttl = redis.set_calls[0]
        assert ttl == _PR_SKIP_TTL_SECONDS
        assert key.startswith("tp:pr_skip:")
        assert "ccc333" in key, "the head SHA must scope the marker"

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._list_all_open_prs")
    async def test_a_redis_outage_fails_open(self, mock_prs, mock_changed, mock_create):
        """Losing Redis must cost a repeated provider call, never a lost run —
        the pre-#1330 behaviour, which was wasteful but correct."""
        from terrapod.services.vcs_poller import _poll_workspace_prs

        ws = _mock_workspace(trigger_prefixes=["terraform/auth0"], vcs_last_commit_sha="aaa111")
        mock_prs.return_value = _listing(self._prs())
        mock_changed.return_value = ["terraform/auth0/main.tf"]  # matches: must run
        mock_create.return_value = MagicMock(id=uuid.uuid4())

        with patch(
            "terrapod.redis.client.get_redis_client", side_effect=RuntimeError("redis is down")
        ):
            await _poll_workspace_prs(
                self._db_with_no_existing_run(), ws, _mock_connection(), "org", "repo", "main"
            )

        mock_changed.assert_awaited_once()
        mock_create.assert_called_once()

    @patch("terrapod.services.vcs_poller._pr_decision_is_remembered")
    @patch("terrapod.services.vcs_poller._create_vcs_run")
    @patch("terrapod.services.vcs_poller._get_changed_files")
    @patch("terrapod.services.vcs_poller._list_all_open_prs")
    async def test_workspaces_without_prefixes_are_untouched(
        self, mock_prs, mock_changed, mock_create, mock_remembered
    ):
        """No prefixes means the filter block is never entered, so the new
        lookup must not run either — these workspaces were never the problem.
        (Patching the wrapper is legitimate here: the assertion is that it is
        never called, so its body is not under test.)"""
        from terrapod.services.vcs_poller import _poll_workspace_prs

        ws = _mock_workspace(trigger_prefixes=[], working_directory="")
        mock_prs.return_value = _listing(self._prs())
        mock_create.return_value = MagicMock(id=uuid.uuid4())

        await _poll_workspace_prs(
            self._db_with_no_existing_run(), ws, _mock_connection(), "org", "repo", "main"
        )

        mock_remembered.assert_not_called()
        mock_changed.assert_not_called()
        mock_create.assert_called_once()


class TestAutodiscoverySharesTheCycleCache:
    """The autodiscovery pass must reuse the cycle's metadata cache (#1329).

    Autodiscovery asks for the same default branch, branch SHA and open-PR
    list that the workspace poll asks for, on the same repos, in the same
    cycle. Before this it passed no cache and re-fetched all three from the
    provider every cycle — pure duplicate spend against the rate limit, on
    exactly the repos the workspace poll had just looked at.
    """

    async def test_a_second_lookup_in_the_cycle_does_not_hit_the_provider(self):
        """The cache is what makes the saving, so prove it end to end rather
        than asserting the argument was passed."""
        from terrapod.services.vcs_metadata_cache import VCSMetadataCache
        from terrapod.services.vcs_poller import _get_branch_sha, _get_default_branch

        meta = VCSMetadataCache()
        conn = _mock_connection()

        with patch(
            "terrapod.services.vcs_poller._provider_get_default_branch",
            new=AsyncMock(return_value="main"),
        ) as prov_default:
            # The workspace poll asks first...
            assert await _get_default_branch(conn, "org", "repo", meta=meta) == "main"
            # ...then the autodiscovery pass asks for the same thing.
            assert await _get_default_branch(conn, "org", "repo", meta=meta) == "main"
            assert prov_default.await_count == 1, "autodiscovery re-fetched the default branch"

        with patch(
            "terrapod.services.vcs_poller._provider_get_branch_sha",
            new=AsyncMock(return_value="aaa111"),
        ) as prov_sha:
            assert await _get_branch_sha(conn, "org", "repo", "main", meta=meta) == "aaa111"
            assert await _get_branch_sha(conn, "org", "repo", "main", meta=meta) == "aaa111"
            assert prov_sha.await_count == 1, "autodiscovery re-fetched the branch SHA"

    async def test_omitting_the_cache_is_a_typeerror_not_a_silent_slow_path(self):
        """The guard that stops #1329 recurring.

        `meta` was an optional trailing argument, which made the uncached path
        the default and a forgetful call site indistinguishable from a correct
        one — the same shape as #1244 and #1250. Keyword-only and required
        means a call site that omits it cannot even be called.
        """
        from terrapod.services.vcs_poller import (
            _get_branch_sha,
            _get_default_branch,
            _list_all_open_prs,
            _list_open_prs,
        )

        conn = _mock_connection()
        for call in (
            lambda: _get_default_branch(conn, "org", "repo"),
            lambda: _get_branch_sha(conn, "org", "repo", "main"),
            lambda: _list_open_prs(conn, "org", "repo", "main"),
            lambda: _list_all_open_prs(conn, "org", "repo"),
        ):
            with pytest.raises(TypeError, match="meta"):
                await call()

        # And positionally, which is how the old signature accepted it.
        with pytest.raises(TypeError):
            await _get_default_branch(conn, "org", "repo", None)  # type: ignore[misc]

    async def test_the_autodiscovery_pass_is_given_the_cycle_cache(self):
        """Wiring check: the cache reaches the autodiscovery pass at all."""
        from terrapod.services.vcs_poller import _poll_autodiscovery

        with patch("terrapod.services.vcs_poller.get_db_session"):
            with pytest.raises(TypeError, match="meta"):
                await _poll_autodiscovery()  # type: ignore[call-arg]


class TestClosedPRCancelIsScopedToItsRepository:
    """Closing a PR must not cancel same-numbered runs in other repositories.

    `_reconcile_closed_pr_sessions` matched active runs on
    `vcs_pull_request_number` alone, with no repository or workspace filter.
    PR numbers are small integers and restart per repository, so any Terrapod
    tracking two repositories would eventually close PR #7 in one and
    force-cancel PR #7's running plan in the other. `cancel_run(force=True)`
    leaves nothing that looks deliberate, so the symptom is a run that simply
    stops — indistinguishable from flakiness.
    """

    def _session(self, pr_number=7):
        sess = MagicMock()
        sess.pr_number = pr_number
        sess.state = "open"
        return sess

    def _db(self, sessions, active_runs):
        """First execute() answers the open-session query, the rest the runs."""
        db = AsyncMock()
        sess_result = MagicMock()
        sess_result.scalars.return_value.all.return_value = sessions
        run_result = MagicMock()
        run_result.scalars.return_value.all.return_value = active_runs
        db.execute = AsyncMock(side_effect=[sess_result] + [run_result] * 8)
        return db

    async def test_the_cancel_query_constrains_the_workspace(self):
        from terrapod.services.vcs_poller import _reconcile_closed_pr_sessions

        db = self._db([self._session()], [])
        # The sweep confirms a candidate closure with the provider before
        # acting (#2352); this scenario's premise is a pull request that
        # really did close.
        with patch(
            "terrapod.services.vcs_poller._confirm_pr_is_closed",
            new=AsyncMock(return_value=True),
        ):
            await _reconcile_closed_pr_sessions(db, _mock_connection(), "org/repo", set())

        # Assert on the WHERE clause, not the rendered statement: `select(Run)`
        # names workspace_id among its SELECT columns, so checking the whole
        # statement passes whether or not the filter is present.
        #
        # And FIND the query over runs rather than indexing the call list. The
        # repo scoping moved from a SQL suffix match to a Python predicate
        # (#2199), which put a workspace query ahead of this one -- so
        # `await_args_list[1]` silently started reading that instead, and this
        # assertion passed or failed for a reason unrelated to its subject.
        wheres = [
            str(call.args[0].whereclause)
            for call in db.execute.await_args_list
            if getattr(call.args[0], "whereclause", None) is not None
            and "runs." in str(call.args[0].whereclause)
        ]
        assert wheres, [
            str(getattr(c.args[0], "whereclause", None)) for c in db.execute.await_args_list
        ]
        assert any("workspace_id" in w for w in wheres), wheres

    async def test_a_closed_pr_still_closes_its_session(self):
        """The scoping must not stop the reconciliation doing its job."""
        from terrapod.services.vcs_poller import _reconcile_closed_pr_sessions

        sess = self._session()
        db = self._db([sess], [])
        # The sweep confirms a candidate closure with the provider before
        # acting (#2352); this scenario's premise is a pull request that
        # really did close.
        with patch(
            "terrapod.services.vcs_poller._confirm_pr_is_closed",
            new=AsyncMock(return_value=True),
        ):
            await _reconcile_closed_pr_sessions(db, _mock_connection(), "org/repo", set())
        assert sess.state == "closed"

    async def test_a_still_open_pr_is_left_alone(self):
        from terrapod.services.vcs_poller import _reconcile_closed_pr_sessions

        sess = self._session()
        db = self._db([sess], [])
        await _reconcile_closed_pr_sessions(db, _mock_connection(), "org/repo", {7})
        assert sess.state == "open"


class TestPRSessionIsCreatedInBothModes:
    """The PR status comment must reach merge_then_apply PRs too.

    The comment is driven off a PRSession: no session, no
    `vcs_status_comment_update` trigger, no comment. Creating the session only
    for apply_then_merge left the default mode with nothing but the
    per-workspace link comment, so the plan counts, the cost delta and the gate
    verdicts never reached the mode most workspaces use. The renderer has
    always handled both ("will apply on merge" is its merge_then_apply cell).
    """

    def _pr(self):
        pr = MagicMock()
        pr.number = 7
        pr.head_sha = "deadbeefcafe"
        pr.head_ref = "feature/x"
        pr.title = "add a thing"
        pr.from_fork = False
        pr.base_ref = "main"  # must match the polled branch -- see #2349
        return pr

    def _db(self):
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        result.scalars.return_value.all.return_value = []
        db.execute.return_value = result
        return db

    async def _run_poll(self, workflow):
        from terrapod.services.vcs_poller import _poll_workspace_prs

        ws = _mock_workspace(vcs_last_commit_sha="aaa111")
        ws.vcs_workflow = workflow
        run = MagicMock()
        run.id = uuid.uuid4()
        sess = MagicMock()
        sess.id = uuid.uuid4()

        with (
            patch(
                "terrapod.services.vcs_poller._list_all_open_prs",
                AsyncMock(return_value=_listing([self._pr()])),
            ),
            patch("terrapod.services.vcs_poller._create_vcs_run", AsyncMock(return_value=run)),
            patch(
                "terrapod.services.vcs_poller._upsert_pr_session",
                AsyncMock(return_value=sess),
            ) as upsert,
            patch("terrapod.services.vcs_poller._reconcile_closed_pr_sessions", AsyncMock()),
            patch("terrapod.services.vcs_poller._poll_pr_comments", AsyncMock()),
            patch("terrapod.services.vcs_poller.enqueue_trigger", AsyncMock()) as enqueue,
        ):
            await _poll_workspace_prs(self._db(), ws, _mock_connection(), "org", "repo", "main")
        return upsert, enqueue, sess

    async def test_merge_then_apply_creates_a_session_and_triggers_the_comment(self):
        upsert, enqueue, sess = await self._run_poll("merge_then_apply")
        upsert.assert_awaited_once()
        triggers = [c.args[0] for c in enqueue.await_args_list]
        assert "vcs_status_comment_update" in triggers

    async def test_apply_then_merge_still_creates_a_session(self):
        """The existing mode must keep working — this widens, it does not move."""
        upsert, enqueue, sess = await self._run_poll("apply_then_merge")
        upsert.assert_awaited_once()
        triggers = [c.args[0] for c in enqueue.await_args_list]
        assert "vcs_status_comment_update" in triggers


class TestClosedPRSessionsAreReconciledInBothModes:
    """A session created in either mode has to be closed in either mode.

    The PRSession is now upserted for merge_then_apply too (it is what the PR
    status comment hangs off). Reconciliation stayed apply_then_merge-only,
    which left those rows at `state='open'` forever.

    Widening it is only safe once the cancel query is scoped to the
    repository, which is a pre-existing defect fixed separately in #1760 —
    this change depends on that one landing first, or it turns a latent
    cross-repository collision into a likely one.
    """

    def _session(self, pr_number=7):
        sess = MagicMock()
        sess.pr_number = pr_number
        sess.state = "open"
        return sess

    def _db(self, sessions, active_runs):
        """First execute() returns the open sessions, the rest the active runs."""
        db = AsyncMock()
        sess_result = MagicMock()
        sess_result.scalars.return_value.all.return_value = sessions
        run_result = MagicMock()
        run_result.scalars.return_value.all.return_value = active_runs
        db.execute = AsyncMock(side_effect=[sess_result] + [run_result] * 8)
        return db

    async def test_a_closed_pr_closes_its_session(self):
        from terrapod.services.vcs_poller import _reconcile_closed_pr_sessions

        sess = self._session()
        db = self._db([sess], [])
        # The sweep confirms a candidate closure with the provider before
        # acting (#2352); this scenario's premise is a pull request that
        # really did close.
        with patch(
            "terrapod.services.vcs_poller._confirm_pr_is_closed",
            new=AsyncMock(return_value=True),
        ):
            await _reconcile_closed_pr_sessions(db, _mock_connection(), "org/repo", set())
        assert sess.state == "closed"

    async def test_a_still_open_pr_is_left_alone(self):
        from terrapod.services.vcs_poller import _reconcile_closed_pr_sessions

        sess = self._session()
        db = self._db([sess], [])
        await _reconcile_closed_pr_sessions(db, _mock_connection(), "org/repo", {7})
        assert sess.state == "open"

    async def test_merge_then_apply_reaches_reconciliation(self):
        """The mode gate no longer decides whether sessions get cleaned up."""
        from terrapod.services.vcs_poller import _poll_workspace_prs

        ws = _mock_workspace()
        ws.vcs_workflow = "merge_then_apply"
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        result.scalars.return_value.all.return_value = []
        db.execute.return_value = result

        with (
            patch(
                "terrapod.services.vcs_poller._list_all_open_prs",
                AsyncMock(return_value=_listing([])),
            ),
            patch(
                "terrapod.services.vcs_poller._reconcile_closed_pr_sessions", AsyncMock()
            ) as reconcile,
            patch("terrapod.services.vcs_poller._poll_pr_comments", AsyncMock()) as comments,
        ):
            await _poll_workspace_prs(db, ws, _mock_connection(), "org", "repo", "main")

        reconcile.assert_awaited_once()
        # Comment-command polling drives applies, so it stays apply-then-merge only.
        comments.assert_not_awaited()


class TestTheMergeCommitIsAttributedToItsPR:
    """#1878. A post-merge plan+apply is a BRANCH run and carries no PR number.

    That is deliberate rather than an oversight: three separate places in this
    poller read `vcs_pull_request_number` as "this is a speculative PR run", so
    writing the number onto these runs would make the commit look unhandled,
    break the branch-run dedup, and get the run force-cancelled the moment the
    PR left the open list. The merge commit is therefore the only honest join,
    and only the provider can make it.
    """

    def _conn(self):
        return SimpleNamespace(id=uuid.uuid4(), provider="github")

    def _session(self, pr_number=7):
        return SimpleNamespace(pr_number=pr_number, merge_commit_sha=None, state="open")

    def _db(self, sessions):
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = sessions
        db.execute.return_value = result
        return db

    async def _attribute(self, db, conn, sessions_returned, pulls):
        from terrapod.services import vcs_poller

        meta = MagicMock()

        async def _get_or_fetch(_key, fetch):
            return await fetch()

        meta.get_or_fetch = _get_or_fetch
        with patch.object(vcs_poller, "_provider_pulls_for_commit", AsyncMock(return_value=pulls)):
            await vcs_poller._attribute_merge_commit(
                db, conn, "acme", "infra", "cafe1234", meta=meta
            )

    async def test_the_session_learns_its_merge_commit(self):
        sess = self._session()
        db = self._db([sess])
        await self._attribute(db, self._conn(), [sess], [7])
        assert sess.merge_commit_sha == "cafe1234"

    async def test_it_is_recorded_as_merged_not_merely_closed(self):
        """`_reconcile_closed_pr_sessions` stamps `closed` by set difference
        against the open-PR list and never asks the provider WHY a PR left it,
        so a PR merged by a human has been indistinguishable from an abandoned
        one. The provider has now said which this was."""
        sess = self._session()
        db = self._db([sess])
        await self._attribute(db, self._conn(), [sess], [7])
        assert sess.state == "merged"

    async def test_a_commit_that_closed_no_pr_changes_nothing(self):
        """The ordinary case for a commit pushed straight at the branch."""
        sess = self._session()
        db = self._db([sess])
        await self._attribute(db, self._conn(), [sess], [])
        assert sess.merge_commit_sha is None
        assert sess.state == "open"

    async def test_another_repos_pr_number_is_not_claimed(self):
        """PR numbers are small and collide across repos, so a number with no
        session of ours behind it must not be attributed to anything."""
        sess = self._session(pr_number=7)
        db = self._db([sess])
        await self._attribute(db, self._conn(), [sess], [99])
        assert sess.merge_commit_sha is None

    async def test_the_provider_is_not_asked_when_no_session_could_match(self):
        """The bound that matters: this is a per-commit API call on the poll
        path, and most commits belong to repos with nothing to update."""
        from terrapod.services import vcs_poller

        db = self._db([])
        meta = MagicMock()
        called = False

        async def _get_or_fetch(_key, fetch):
            nonlocal called
            called = True
            return await fetch()

        meta.get_or_fetch = _get_or_fetch
        with patch.object(vcs_poller, "_provider_pulls_for_commit", AsyncMock(return_value=[7])):
            await vcs_poller._attribute_merge_commit(
                db, self._conn(), "acme", "infra", "cafe1234", meta=meta
            )
        assert called is False

    async def test_it_is_memoised_per_commit_so_a_monorepo_asks_once(self):
        """Every workspace on a monorepo sees the same new commit, and they are
        polled independently — without the cycle's cache that is one API call
        per workspace for one answer."""
        from terrapod.services import vcs_poller

        sess = self._session()
        db = self._db([sess])
        meta = MagicMock()
        keys: list = []

        async def _get_or_fetch(key, fetch):
            keys.append(key)
            return await fetch()

        meta.get_or_fetch = _get_or_fetch
        with patch.object(vcs_poller, "_provider_pulls_for_commit", AsyncMock(return_value=[7])):
            await vcs_poller._attribute_merge_commit(
                db, self._conn(), "acme", "infra", "cafe1234", meta=meta
            )
        assert keys and "cafe1234" in keys[0][3]


class TestForkPullRequestsDoNotPlanByDefault:
    """A fork PR executes its author's code during a speculative plan, with
    everything the run receives — env secrets, sensitive variables, Vault
    values, minted git credentials, the Job's cloud identity. A fork author has
    no write access and cannot merge, so that plan is the only path by which
    their code reaches those credentials.

    The negative case is the important one and is asserted first below: a
    SAME-REPOSITORY PR must still plan. Plan-on-PR is the safety property the
    product exists to provide, and its author can already get code applied by
    merging — gating them would ask a reviewer to merge blind while buying
    almost nothing.
    """

    def _pr(self, *, from_fork):
        pr = MagicMock()
        pr.number, pr.head_sha = 11, "fff999"
        pr.head_ref, pr.title = "contrib", "a contribution"
        pr.from_fork = from_fork
        pr.base_ref = "main"  # must match the polled branch -- see #2349
        return pr

    def _db(self):
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        result.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result)
        return db

    async def _cycle(self, ws, pr):
        from terrapod.services.vcs_poller import _poll_workspace_prs

        with patch(
            "terrapod.services.vcs_poller._list_all_open_prs",
            new=AsyncMock(return_value=_listing([pr])),
        ):
            await _poll_workspace_prs(self._db(), ws, _mock_connection(), "org", "repo", "main")

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    async def test_a_same_repository_pr_still_plans(self, mock_create):
        """The regression guard. If this ever fails, the gate has been widened
        past forks and the core workflow is broken."""
        mock_create.return_value = MagicMock(id=uuid.uuid4())
        await self._cycle(_mock_workspace(), self._pr(from_fork=False))
        mock_create.assert_called()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    async def test_a_fork_pr_does_not_plan_on_a_default_workspace(self, mock_create):
        await self._cycle(_mock_workspace(), self._pr(from_fork=True))
        mock_create.assert_not_called()

    @patch("terrapod.services.vcs_poller._create_vcs_run")
    async def test_a_fork_pr_plans_once_the_workspace_opts_in(self, mock_create):
        mock_create.return_value = MagicMock(id=uuid.uuid4())
        await self._cycle(_mock_workspace(allow_fork_pr_plans=True), self._pr(from_fork=True))
        mock_create.assert_called()

    @patch("terrapod.services.vcs_poller._upsert_pr_session")
    @patch("terrapod.services.vcs_poller._create_vcs_run")
    async def test_a_blocked_fork_pr_gets_no_pr_session(self, mock_create, mock_session):
        """No session means no comment-command surface, and that is load-bearing.

        `handle_vcs_comment_dispatch` works from a `PRSession`, which carries no
        notion of where the head branch lives — so it cannot re-apply this gate
        itself. What keeps `terrapod plan` from handing a fork author the plan
        the poller just withheld is that the session is only written after a run
        exists, below this gate in the same loop. Moving the upsert above it
        would reopen the hole without touching a line of gate code.
        """
        mock_create.return_value = MagicMock(id=uuid.uuid4())
        await self._cycle(_mock_workspace(), self._pr(from_fork=True))
        mock_session.assert_not_called()


class TestThePollRecordsWhichWorkspacesEachPRAffects:
    """Every path through the PR loop leaves a decision for the aggregate statuses.

    Driven with the real collector: an optional `decisions` parameter makes the
    bypass the default, so the paths below are exercised with it supplied.
    """

    def _pr(self, *, from_fork=False, number=21, sha="abc123"):
        pr = MagicMock()
        pr.number, pr.head_sha = number, sha
        pr.head_ref, pr.title = "feature", "a change"
        pr.from_fork = from_fork
        pr.base_ref = "main"
        return pr

    def _db(self, *, existing=None):
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = existing
        result.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result)
        return db

    async def _poll(self, ws, pr, *, db=None, create=None, remembered=False, changed=None):
        from terrapod.services.vcs_poller import _poll_workspace_prs
        from terrapod.services.vcs_pr_decisions import PRDecisions

        conn = _mock_connection()
        conn.id = uuid.uuid4()
        decisions = PRDecisions()
        with (
            patch(
                "terrapod.services.vcs_poller._list_all_open_prs",
                new=AsyncMock(return_value=_listing([pr])),
            ),
            patch(
                "terrapod.services.vcs_poller._pr_decision_is_remembered",
                new=AsyncMock(return_value=remembered),
            ),
            patch(
                "terrapod.services.vcs_poller._get_changed_files",
                new=AsyncMock(return_value=changed),
            ),
            patch("terrapod.services.vcs_poller._create_vcs_run", new=create or AsyncMock()),
            patch("terrapod.services.vcs_poller._remember_pr_decision", new=AsyncMock()),
            patch("terrapod.services.vcs_poller._upsert_pr_session", new=AsyncMock()),
            patch("terrapod.services.vcs_poller.enqueue_trigger", new=AsyncMock()),
        ):
            await _poll_workspace_prs(
                db or self._db(), ws, conn, "org", "repo", "main", decisions=decisions
            )
        got = decisions.records_for(repo_scope(conn, "org/repo"), pr.number, pr.head_sha)
        return decisions, conn, got.get(ws.id)

    async def test_a_fork_skip_is_recorded(self):
        ws = _mock_workspace()
        _, _, d = await self._poll(ws, self._pr(from_fork=True))
        assert d.outcome == "fork_skipped"

    async def test_an_existing_run_is_affected(self):
        ws = _mock_workspace()
        _, _, d = await self._poll(ws, self._pr(), db=self._db(existing=MagicMock()))
        assert d.outcome == "affected"

    async def test_a_remembered_prefix_skip_is_not_affected(self):
        ws = _mock_workspace(trigger_prefixes=["terraform/a"])
        _, _, d = await self._poll(ws, self._pr(), remembered=True)
        assert d.outcome == "not_affected"

    async def test_a_fresh_prefix_skip_is_not_affected(self):
        ws = _mock_workspace(trigger_prefixes=["terraform/a"])
        _, _, d = await self._poll(ws, self._pr(), changed=["frontend/app.tsx"])
        assert d.outcome == "not_affected"

    async def test_a_truncated_change_list_creates_a_run_so_it_is_affected(self):
        ws = _mock_workspace(trigger_prefixes=["terraform/a"])
        create = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
        _, _, d = await self._poll(ws, self._pr(), create=create, changed=None)
        assert d.outcome == "affected"
        create.assert_awaited_once()

    async def test_a_created_run_is_affected(self):
        ws = _mock_workspace()
        create = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
        _, _, d = await self._poll(ws, self._pr(), create=create)
        assert d.outcome == "affected"

    async def test_a_run_that_could_not_be_created_is_undecided(self):
        ws = _mock_workspace()
        _, _, d = await self._poll(ws, self._pr(), create=AsyncMock(return_value=None))
        assert d.outcome == "undecided"
        assert d.reason

    async def test_a_workspace_declaring_no_plan_apply_operation_is_not_affected(self):
        ws = _mock_workspace(plan_apply_enabled=False)
        _, _, d = await self._poll(ws, self._pr(), create=AsyncMock(return_value=None))
        assert d.outcome == "not_affected"

    async def test_a_missing_configure_declaration_stays_undecided(self):
        ws = _mock_workspace(
            configure_after_apply=True, configure_enabled=False, helm_enabled=False
        )
        ws.vcs_workflow = "apply_then_merge"
        _, _, d = await self._poll(ws, self._pr(), create=AsyncMock(return_value=None))
        assert d.outcome == "undecided"

    async def test_the_workflow_mode_is_carried_for_every_outcome(self):
        ws = _mock_workspace()
        ws.vcs_workflow = "apply_then_merge"
        _, _, d = await self._poll(ws, self._pr(from_fork=True))
        assert d.mode == "apply_then_merge"

    async def test_a_loop_that_finishes_is_marked_completed(self):
        ws = _mock_workspace()
        decisions, conn, _ = await self._poll(ws, self._pr(), create=AsyncMock(return_value=None))
        assert ws.id in decisions.completed_for(repo_scope(conn, "org/repo"))

    async def test_a_loop_that_raises_is_not_marked_completed(self):
        ws = _mock_workspace()
        boom = AsyncMock(side_effect=RuntimeError("archive exploded"))
        from terrapod.services.vcs_poller import _poll_workspace_prs
        from terrapod.services.vcs_pr_decisions import PRDecisions

        conn = _mock_connection()
        conn.id = uuid.uuid4()
        decisions = PRDecisions()
        with (
            patch(
                "terrapod.services.vcs_poller._list_all_open_prs",
                new=AsyncMock(return_value=_listing([self._pr()])),
            ),
            patch("terrapod.services.vcs_poller._create_vcs_run", new=boom),
        ):
            with pytest.raises(RuntimeError):
                await _poll_workspace_prs(
                    self._db(), ws, conn, "org", "repo", "main", decisions=decisions
                )
        scope = repo_scope(conn, "org/repo")
        assert ws.id not in decisions.completed_for(scope)
        assert decisions.records_for(scope, 21, "abc123") == {}

    async def test_omitting_the_collector_changes_nothing(self):
        from terrapod.services.vcs_poller import _poll_workspace_prs

        ws = _mock_workspace()
        create = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
        with (
            patch(
                "terrapod.services.vcs_poller._list_all_open_prs",
                new=AsyncMock(return_value=_listing([self._pr()])),
            ),
            patch("terrapod.services.vcs_poller._create_vcs_run", new=create),
            patch("terrapod.services.vcs_poller._upsert_pr_session", new=AsyncMock()),
            patch("terrapod.services.vcs_poller.enqueue_trigger", new=AsyncMock()),
        ):
            await _poll_workspace_prs(self._db(), ws, _mock_connection(), "org", "repo", "main")
        create.assert_awaited_once()


class TestBothEntryPointsThreadTheCollector:
    """`poll_cycle` and `handle_immediate_poll` each hand every workspace poll
    a real collector, and persist what it gathered afterwards."""

    def _mock_db_ctx(self, rows=None):
        db = AsyncMock()
        select_result = MagicMock()
        select_result.all = MagicMock(return_value=rows or [])
        db.execute = AsyncMock(return_value=select_result)
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    async def _run(self, entry, *args):
        from terrapod.services.vcs_pr_decisions import PRDecisions

        seen: list = []
        stored: list = []

        async def fake_owned(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            seen.append(decisions)

        async def fake_store(decisions, member_check=None):
            stored.append(decisions)
            return {}

        ws_id = uuid.uuid4()
        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=self._mock_db_ctx()),
            patch(
                "terrapod.services.vcs_poller._select_workspace_ids",
                new=AsyncMock(return_value=[ws_id]),
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new=AsyncMock(return_value={}),
            ),
            patch("terrapod.services.vcs_poller._poll_autodiscovery", new=AsyncMock()),
            patch("terrapod.services.vcs_poller._poll_workspace_owned", new=fake_owned),
            patch("terrapod.services.vcs_poller.store_pr_evaluations", new=fake_store),
        ):
            await entry(*args)
        assert len(seen) == 1 and isinstance(seen[0], PRDecisions)
        assert stored == [seen[0]]

    async def test_poll_cycle(self):
        from terrapod.services.vcs_poller import poll_cycle

        await self._run(poll_cycle)

    async def test_handle_immediate_poll(self):
        from terrapod.services.vcs_poller import handle_immediate_poll

        await self._run(handle_immediate_poll, {"repo": "org/repo", "provider": "github"})

    @pytest.mark.parametrize("entry", ["poll_cycle", "handle_immediate_poll"])
    async def test_switched_off_nothing_is_recorded_registered_or_marked(self, entry):
        from terrapod.config import settings
        from terrapod.services import vcs_poller

        seen: list = []

        async def fake_owned(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            seen.append(decisions)

        guarded = {
            name: AsyncMock()
            for name in (
                "_register_candidates",
                "_report_disabled_candidates",
                "_warn_name_collisions",
                "_store_pr_decisions",
                "mark_unverified",
                "clear_unverified",
            )
        }
        args = (
            ({"repo": "org/repo", "provider": "github"},)
            if entry == "handle_immediate_poll"
            else ()
        )
        cfg = settings.vcs.commit_statuses
        cfg.enabled = False
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    patch(
                        "terrapod.services.vcs_poller.get_db_session",
                        return_value=self._mock_db_ctx(),
                    )
                )
                stack.enter_context(
                    patch(
                        "terrapod.services.vcs_poller._select_workspace_ids",
                        new=AsyncMock(return_value=[uuid.uuid4()]),
                    )
                )
                stack.enter_context(
                    patch(
                        "terrapod.services.vcs_poller._compute_paths_unions",
                        new=AsyncMock(return_value={}),
                    )
                )
                stack.enter_context(
                    patch("terrapod.services.vcs_poller._poll_autodiscovery", new=AsyncMock())
                )
                stack.enter_context(
                    patch("terrapod.services.vcs_poller._poll_workspace_owned", new=fake_owned)
                )
                for name, mock in guarded.items():
                    stack.enter_context(patch(f"terrapod.services.vcs_poller.{name}", new=mock))
                await getattr(vcs_poller, entry)(*args)
        finally:
            cfg.enabled = True
        assert seen == [None]
        for mock in guarded.values():
            mock.assert_not_called()

    async def test_a_failure_persisting_does_not_fail_the_cycle(self):
        from terrapod.services.vcs_poller import poll_cycle

        async def fake_owned(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            return None

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=self._mock_db_ctx()),
            patch(
                "terrapod.services.vcs_poller._select_workspace_ids",
                new=AsyncMock(return_value=[uuid.uuid4()]),
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new=AsyncMock(return_value={}),
            ),
            patch("terrapod.services.vcs_poller._poll_autodiscovery", new=AsyncMock()),
            patch("terrapod.services.vcs_poller._poll_workspace_owned", new=fake_owned),
            patch(
                "terrapod.services.vcs_poller.store_pr_evaluations",
                new=AsyncMock(side_effect=RuntimeError("redis on fire")),
            ),
        ):
            await poll_cycle()


class TestCandidatesAreRegisteredBeforeAnyWorkspaceIsPolled:
    """A workspace that fails before its own poll starts must still be counted."""

    def _rows(self, *specs):
        rows = []
        for name, status, url in specs:
            conn = _mock_connection()
            conn.id, conn.status = uuid.uuid4(), status
            rows.append((uuid.uuid4(), name, "apply_then_merge", url, conn))
        return rows

    def _db(self, rows):
        db = AsyncMock()
        result = MagicMock()
        result.all = MagicMock(return_value=rows)
        db.execute = AsyncMock(return_value=result)
        return db

    async def test_an_active_parseable_workspace_is_a_candidate_with_its_mode(self):
        from terrapod.services.vcs_poller import _register_candidates
        from terrapod.services.vcs_pr_decisions import PRDecisions

        rows = self._rows(("a", "active", "https://github.com/Org/Repo"))
        dec = PRDecisions()
        assert await _register_candidates(self._db(rows), [rows[0][0]], dec) is True
        (scope,) = dec.scopes()
        assert scope == repo_scope(rows[0][4], "org/repo")
        assert dec.polled_for(scope)[rows[0][0]] == ("a", "apply_then_merge", str(rows[0][4].id))

    async def test_an_inactive_connection_still_counts_but_an_unparseable_url_cannot(self):
        from terrapod.services.vcs_poller import _register_candidates
        from terrapod.services.vcs_pr_decisions import PRDecisions

        rows = self._rows(
            ("off", "disabled", "https://github.com/org/repo"),
            ("junk", "active", "not a url"),
            ("none", "active", ""),
        )
        dec = PRDecisions()
        assert await _register_candidates(self._db(rows), [r[0] for r in rows], dec) is True
        (scope,) = dec.scopes()
        assert list(dec.polled_for(scope)) == [rows[0][0]]

    async def test_a_failure_reports_false(self):
        from terrapod.services.vcs_poller import _register_candidates
        from terrapod.services.vcs_pr_decisions import PRDecisions

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        assert await _register_candidates(db, [uuid.uuid4()], PRDecisions()) is False

    async def test_nothing_is_stored_when_registration_failed(self):
        from terrapod.services.vcs_poller import poll_cycle

        db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)
        store = AsyncMock()

        async def fake_owned(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            return None

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=ctx),
            patch(
                "terrapod.services.vcs_poller._select_workspace_ids",
                new=AsyncMock(return_value=[uuid.uuid4()]),
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "terrapod.services.vcs_poller._register_candidates",
                new=AsyncMock(return_value=False),
            ),
            patch("terrapod.services.vcs_poller._poll_autodiscovery", new=AsyncMock()),
            patch("terrapod.services.vcs_poller._poll_workspace_owned", new=fake_owned),
            patch("terrapod.services.vcs_poller.store_pr_evaluations", new=store),
        ):
            await poll_cycle()
        store.assert_not_awaited()


class TestAFailedRegistrationIsVisible:
    async def test_the_failure_is_named_counted_and_gauged(self):
        from terrapod.services.vcs_poller import _register_candidates
        from terrapod.services.vcs_pr_decisions import PRDecisions

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db pool exhausted"))
        with (
            patch("terrapod.services.vcs_poller.VCS_CANDIDATE_REGISTRATION_FAILURES") as counter,
            patch("terrapod.services.vcs_poller.logger") as log,
        ):
            assert (
                await _register_candidates(db, [uuid.uuid4()], PRDecisions(), entry="cycle")
                is False
            )
        counter.labels.assert_called_once_with(entry="cycle")
        counter.labels.return_value.inc.assert_called_once()
        message = str(log.warning.call_args)
        assert "db pool exhausted" in message and "RuntimeError" in message

    async def test_the_unverified_gauge_follows_the_marker(self):
        from terrapod.services import vcs_pr_decisions as d

        class _R:
            def __init__(self):
                self.v = {}

            async def set(self, key, value, ex=None):
                self.v[key] = value

            async def delete(self, key):
                self.v.pop(key, None)

        with (
            patch("terrapod.redis.client.get_redis_client", return_value=_R()),
            patch.object(d, "VCS_PR_RECORDS_UNVERIFIED") as gauge,
        ):
            await d.mark_unverified()
            gauge.set.assert_called_with(1)
            await d.clear_unverified()
            gauge.set.assert_called_with(0)

    async def test_the_cycle_reports_the_workspaces_on_disabled_connections_once(self):
        from terrapod.services.vcs_poller import poll_cycle

        db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)

        async def register(db_, ids, decisions, entry="cycle"):
            decisions.polled(
                SimpleNamespace(id=uuid.uuid4(), name="w", vcs_workflow=""),
                SimpleNamespace(
                    id=uuid.uuid4(), provider="github", server_url="", status="disabled"
                ),
                "org/repo",
            )
            return True

        async def fake_owned(
            ws_id, semaphore, cache=None, meta=None, paths_unions=None, *, decisions=None
        ):
            return None

        with (
            patch("terrapod.services.vcs_poller.get_db_session", return_value=ctx),
            patch(
                "terrapod.services.vcs_poller._select_workspace_ids",
                new=AsyncMock(return_value=[uuid.uuid4()]),
            ),
            patch(
                "terrapod.services.vcs_poller._compute_paths_unions", new=AsyncMock(return_value={})
            ),
            patch("terrapod.services.vcs_poller._register_candidates", new=register),
            patch("terrapod.services.vcs_poller._poll_autodiscovery", new=AsyncMock()),
            patch("terrapod.services.vcs_poller._poll_workspace_owned", new=fake_owned),
            patch(
                "terrapod.services.vcs_poller.store_pr_evaluations", new=AsyncMock(return_value={})
            ),
            patch("terrapod.services.vcs_poller.clear_unverified", new=AsyncMock()),
            patch("terrapod.services.vcs_poller.record_disabled_count", new=AsyncMock()) as gauge,
            patch(
                "terrapod.services.vcs_poller._warn_name_collisions", new=AsyncMock()
            ) as collisions,
            patch("terrapod.services.vcs_poller.logger") as log,
        ):
            await poll_cycle()
        gauge.assert_awaited_once_with(1)
        collisions.assert_awaited_once()
        assert any("disabled" in str(c) for c in log.warning.call_args_list)


class TestAWorkspaceNamedLikeAnAggregateIsReported:
    async def test_the_cycle_warns_naming_the_workspaces(self):
        from terrapod.services.vcs_poller import _warn_name_collisions

        result = MagicMock()
        result.scalars.return_value.all.return_value = ["plan", "apply"]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=result)
        with patch("terrapod.services.vcs_poller.logger") as log:
            await _warn_name_collisions(db)
        text = str(log.warning.call_args)
        assert "plan" in text and "apply" in text

    async def test_no_collision_is_silent(self):
        from terrapod.services.vcs_poller import _warn_name_collisions

        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db = AsyncMock()
        db.execute = AsyncMock(return_value=result)
        with patch("terrapod.services.vcs_poller.logger") as log:
            await _warn_name_collisions(db)
        log.warning.assert_not_called()

    async def test_a_failing_query_never_fails_the_cycle(self):
        from terrapod.services.vcs_poller import _warn_name_collisions

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        await _warn_name_collisions(db)
