"""Tests for the audit service."""

from unittest.mock import AsyncMock, MagicMock, patch

from terrapod.services.audit_service import (
    log_audit_event,
    parse_resource,
    purge_old_entries,
    query_audit_log,
    should_audit,
)


class TestShouldAudit:
    def test_health_excluded(self):
        assert should_audit("/health") is False

    def test_ready_excluded(self):
        assert should_audit("/ready") is False

    def test_docs_excluded(self):
        assert should_audit("/api/docs") is False

    def test_redoc_excluded(self):
        assert should_audit("/api/redoc") is False

    def test_openapi_excluded(self):
        assert should_audit("/api/openapi.json") is False

    def test_api_endpoint_included(self):
        assert should_audit("/api/terrapod/v1/workspaces") is True

    def test_oauth_endpoint_included(self):
        assert should_audit("/oauth/authorize") is True

    def test_root_included(self):
        assert should_audit("/") is True


class TestParseResource:
    def test_workspace_with_id(self):
        rtype, rid = parse_resource("/api/v2/workspaces/ws-abc123")
        assert rtype == "workspaces"
        assert rid == "ws-abc123"

    def test_workspace_list(self):
        rtype, rid = parse_resource("/api/v2/organizations/default/workspaces")
        assert rtype == "workspaces"
        assert rid == ""

    def test_runs_nested(self):
        rtype, rid = parse_resource("/api/v2/runs/run-xyz")
        assert rtype == "runs"
        assert rid == "run-xyz"

    def test_admin_audit_log(self):
        rtype, rid = parse_resource("/api/terrapod/v1/admin/audit-log")
        assert rtype == "admin"
        assert rid == "audit-log"

    def test_oauth_path(self):
        rtype, rid = parse_resource("/oauth/authorize")
        assert rtype == "oauth"
        assert rid == ""

    def test_empty_path(self):
        rtype, rid = parse_resource("/")
        assert rtype == ""
        assert rid == ""

    def test_state_versions(self):
        rtype, rid = parse_resource("/api/v2/state-versions/sv-123/content")
        assert rtype == "state-versions"
        assert rid == "sv-123"


class TestLogAuditEvent:
    async def test_creates_entry(self):
        """log_audit_event inserts an AuditLog and commits."""
        mock_db = AsyncMock()

        await log_audit_event(
            mock_db,
            actor_email="user@example.com",
            actor_ip="10.0.0.1",
            action="POST",
            resource_type="workspaces",
            resource_id="ws-abc",
            status_code=201,
            request_id="req-xyz",
            duration_ms=15,
        )

        mock_db.add.assert_called_once()
        entry = mock_db.add.call_args[0][0]
        assert entry.actor_email == "user@example.com"
        assert entry.action == "POST"
        assert entry.resource_type == "workspaces"
        assert entry.status_code == 201
        assert entry.duration_ms == 15
        mock_db.commit.assert_awaited_once()

    async def test_defaults_empty_strings(self):
        """Calling with minimal args uses empty defaults."""
        mock_db = AsyncMock()

        await log_audit_event(
            mock_db,
            action="GET",
            status_code=200,
        )

        entry = mock_db.add.call_args[0][0]
        assert entry.actor_email == ""
        assert entry.actor_ip == ""
        assert entry.resource_type == ""
        assert entry.resource_id == ""


class TestPurgeOldEntries:
    async def test_deletes_old_entries(self):
        """purge_old_entries executes delete and commits."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.rowcount = 5
        mock_db.execute.return_value = mock_result

        deleted = await purge_old_entries(mock_db, retention_days=30)

        assert deleted == 5
        mock_db.execute.assert_awaited_once()
        mock_db.commit.assert_awaited_once()

    async def test_zero_deleted(self):
        """No old entries → returns 0."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.rowcount = 0
        mock_db.execute.return_value = mock_result

        deleted = await purge_old_entries(mock_db, retention_days=90)
        assert deleted == 0


class TestQueryAuditLog:
    async def test_returns_entries_and_count(self):
        """query_audit_log returns list and total count."""
        entry = MagicMock()
        entry.id = "abc"

        mock_db = AsyncMock()
        # First execute: count query
        count_result = MagicMock()
        count_result.all.return_value = [("id1",), ("id2",), ("id3",)]
        # Second execute: data query
        data_result = MagicMock()
        data_result.scalars.return_value.all.return_value = [entry]

        mock_db.execute.side_effect = [count_result, data_result]

        entries, total = await query_audit_log(mock_db, page_number=1, page_size=10)

        assert total == 3
        assert entries == [entry]
        assert mock_db.execute.await_count == 2

    async def test_pagination_offset(self):
        """Page 3 with size 5 applies correct offset."""
        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.all.return_value = []
        data_result = MagicMock()
        data_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [count_result, data_result]

        entries, total = await query_audit_log(mock_db, page_number=3, page_size=5)

        assert total == 0
        assert entries == []


class TestACapabilityIsNeverRecordedVerbatim:
    """`audit_logs` is a table auditors read; a capability grants the access it
    describes, so storing one there hands out a live credential."""

    def _cap(self, kind, resource_id):
        from unittest.mock import patch

        from cryptography.hazmat.primitives.asymmetric import ed25519

        from terrapod.auth import capability_urls as cu
        from terrapod.auth.ca import CertificateAuthority

        key = ed25519.Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
        real = CertificateAuthority.generate()
        ca = CertificateAuthority(ca_cert=real.ca_cert, ca_key=key)
        with patch("terrapod.auth.ca.get_ca", return_value=ca):
            return cu.mint(kind, resource_id)

    def test_a_plan_log_capability_is_replaced_by_what_it_names(self):
        cap = self._cap("plan-log", "run-abc")
        rtype, rid = parse_resource(f"/api/v2/plans/{cap}/log")
        assert rtype == "plans"
        # The whole point: the secret is not in the row.
        assert cap not in rid
        assert cap.split(".")[1] not in rid
        # And the row still answers the question the table exists for.
        assert rid == "plan-log:run-abc"

    def test_a_state_upload_capability_is_replaced_too(self):
        cap = self._cap("sv-upload", "sv-123")
        _, rid = parse_resource(f"/api/v2/state-versions/{cap}/content")
        assert cap not in rid
        assert rid == "sv-upload:sv-123"

    def test_a_plain_id_is_still_recorded_as_itself(self):
        # The redaction must not swallow ordinary ids — that would gut the
        # audit trail to fix a leak.
        rtype, rid = parse_resource("/api/v2/workspaces/ws-abc123")
        assert (rtype, rid) == ("workspaces", "ws-abc123")


class TestTheActorFilters:
    """`filter[actor]` is the email; `filter[actor-login]` is the VCS login (#2669).

    `log_vcs_action` records a login and an id and leaves `actor_email` empty, by
    design, so an email filter could never reach a PR-comment entry and that class
    of action was unfindable by actor at all. These assert the predicate rather
    than the rendered statement: `str(select(AuditLog))` contains every column of
    the table, so an assertion over it passes whatever the WHERE says.
    """

    @staticmethod
    async def _whereclause(**kwargs):
        from terrapod.services.audit_service import query_audit_log

        mock_db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        result.all.return_value = []
        mock_db.execute.return_value = result
        await query_audit_log(mock_db, **kwargs)
        stmt = mock_db.execute.await_args_list[0].args[0]
        return str(stmt.whereclause) if stmt.whereclause is not None else ""

    async def test_the_login_filter_matches_the_login_column(self):
        where = await self._whereclause(actor_login="octocat")
        assert "audit_logs.actor_login" in where
        assert "audit_logs.actor_email" not in where

    async def test_the_actor_filter_still_matches_the_email_column(self):
        """Unchanged: a separate filter rather than a widening of this one."""
        where = await self._whereclause(actor="alice@example.com")
        assert "audit_logs.actor_email" in where
        assert "audit_logs.actor_login" not in where

    async def test_both_filters_compose(self):
        where = await self._whereclause(actor="alice@example.com", actor_login="octocat")
        assert "audit_logs.actor_email" in where
        assert "audit_logs.actor_login" in where

    async def test_neither_filter_constrains_nothing(self):
        """The pair for the three above: no filter must not silently add a clause."""
        where = await self._whereclause()
        assert "actor_login" not in where
        assert "actor_email" not in where


class TestAMappedCommentActionNamesItsTerrapodUser:
    """A PR-comment action by a linked account carries the linked user's email, so
    `filter[actor]` finds it beside that user's API and UI actions."""

    async def test_the_email_reaches_the_row(self):
        from terrapod.services import audit_service

        with patch.object(audit_service, "log_audit_event", new_callable=AsyncMock) as log:
            await audit_service.log_vcs_action(
                AsyncMock(),
                verb="unlock",
                workspace_id="ws-1",
                actor_login="octocat",
                actor_user_id="4242",
                pr_number=7,
                repo="org/repo",
                actor_email="alice@example.com",
            )

        kw = log.await_args.kwargs
        assert kw["actor_email"] == "alice@example.com"
        assert (kw["actor_type"], kw["actor_login"], kw["actor_id"]) == (
            "vcs_user",
            "octocat",
            "4242",
        )

    async def test_an_unlinked_account_leaves_it_empty(self):
        from terrapod.services import audit_service

        with patch.object(audit_service, "log_audit_event", new_callable=AsyncMock) as log:
            await audit_service.log_vcs_action(
                AsyncMock(),
                verb="unlock",
                workspace_id="ws-1",
                actor_login="octocat",
                actor_user_id="4242",
                pr_number=7,
                repo="org/repo",
            )

        assert log.await_args.kwargs["actor_email"] == ""
