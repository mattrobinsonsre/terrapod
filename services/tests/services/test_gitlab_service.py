"""Tests for GitLab service — pure-logic functions and mocked HTTP calls."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.config import settings
from terrapod.services.gitlab_service import (
    _api_url,
    _project_path,
    _token,
    parse_repo_url,
    validate_webhook_token,
)


def _mock_conn(**overrides):
    conn = MagicMock()
    conn.server_url = overrides.get("server_url", "")
    conn.token = overrides.get("token", "glpat-fake-token")
    return conn


# ── parse_repo_url ───────────────────────────────────────────────────


class TestParseRepoUrl:
    def test_https_standard(self):
        assert parse_repo_url("https://gitlab.com/group/project") == ("group", "project")

    def test_https_nested_groups(self):
        result = parse_repo_url("https://gitlab.com/group/subgroup/project")
        assert result == ("group/subgroup", "project")

    def test_https_with_git_suffix(self):
        assert parse_repo_url("https://gitlab.com/group/project.git") == ("group", "project")

    def test_ssh_format(self):
        assert parse_repo_url("git@gitlab.com:group/project.git") == ("group", "project")

    def test_ssh_nested_groups(self):
        result = parse_repo_url("git@gitlab.com:group/subgroup/project.git")
        assert result == ("group/subgroup", "project")

    def test_self_hosted(self):
        result = parse_repo_url("https://gitlab.acme.com/infra/terraform")
        assert result == ("infra", "terraform")

    def test_self_hosted_with_git_suffix(self):
        result = parse_repo_url("https://gitlab.acme.com/infra/terraform.git")
        assert result == ("infra", "terraform")

    def test_invalid_url_returns_none(self):
        assert parse_repo_url("not-a-url") is None

    def test_empty_string_returns_none(self):
        assert parse_repo_url("") is None

    def test_single_segment_returns_none(self):
        """A URL with only a hostname and one path segment is not a valid repo URL."""
        assert parse_repo_url("https://gitlab.com/group") is None


# ── _project_path ────────────────────────────────────────────────────


class TestProjectPath:
    def test_url_encodes_slash(self):
        assert _project_path("group", "repo") == "group%2Frepo"

    def test_nested_group(self):
        assert _project_path("group/subgroup", "repo") == "group%2Fsubgroup%2Frepo"


# ── _api_url ─────────────────────────────────────────────────────────


class TestApiUrl:
    def test_default_gitlab_com(self):
        conn = _mock_conn(server_url="")
        assert _api_url(conn) == "https://gitlab.com/api/v4"

    def test_custom_url(self):
        conn = _mock_conn(server_url="https://gitlab.acme.com/")
        assert _api_url(conn) == "https://gitlab.acme.com/api/v4"

    def test_trailing_slash_stripped(self):
        conn = _mock_conn(server_url="https://gitlab.com/")
        assert _api_url(conn) == "https://gitlab.com/api/v4"


# ── _token ───────────────────────────────────────────────────────────


class TestToken:
    def test_returns_token_value(self):
        conn = _mock_conn(token="glpat-abc123")
        assert _token(conn) == "glpat-abc123"

    def test_raises_when_no_token(self):
        conn = _mock_conn(token="")
        with pytest.raises(ValueError, match="no token"):
            _token(conn)


# ── get_changed_files (mocked HTTP) ──────────────────────────────────


class TestGetChangedFiles:
    @pytest.mark.asyncio
    async def test_collects_old_and_new_paths(self):
        """Both old_path and new_path are collected to catch renames."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "diffs": [
                {"old_path": "old/file.tf", "new_path": "new/file.tf"},
                {"old_path": "same.tf", "new_path": "same.tf"},
            ]
        }
        mock_response.raise_for_status = MagicMock()

        conn = _mock_conn()
        # Patched at the service's own request helper, not at httpx: the call
        # goes through `_gitlab_request` so it is counted against the rate
        # budget (#1345), and reaching past it would assert on plumbing this
        # function no longer owns.
        with patch(
            "terrapod.services.gitlab_service._gitlab_request",
            AsyncMock(return_value=mock_response),
        ):
            from terrapod.services.gitlab_service import get_changed_files

            result = await get_changed_files(conn, "group", "repo", "base", "head")

        assert result is not None
        assert set(result) == {"old/file.tf", "new/file.tf", "same.tf"}

    @pytest.mark.asyncio
    async def test_returns_none_when_500_plus_diffs(self):
        """When GitLab returns 500+ diffs (truncated), returns None."""
        diffs = [{"old_path": f"f{i}.tf", "new_path": f"f{i}.tf"} for i in range(500)]
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"diffs": diffs}
        mock_response.raise_for_status = MagicMock()

        conn = _mock_conn()
        # Patched at the service's own request helper, not at httpx: the call
        # goes through `_gitlab_request` so it is counted against the rate
        # budget (#1345), and reaching past it would assert on plumbing this
        # function no longer owns.
        with patch(
            "terrapod.services.gitlab_service._gitlab_request",
            AsyncMock(return_value=mock_response),
        ):
            from terrapod.services.gitlab_service import get_changed_files

            result = await get_changed_files(conn, "group", "repo", "base", "head")

        assert result is None


# ── _gitlab_request retry on 429 / 5xx / transport (#360) ────────────


def _fake_resp(status_code: int, headers: dict[str, str] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    return resp


def _patched_client(sequence):
    """Patch httpx.AsyncClient to return responses/raise exceptions in order."""
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.request = AsyncMock(side_effect=list(sequence))
    return mock_client


class TestGitlabRequestRetry:
    """Cross-provider parity with `_github_request`. Before #360 GitLab had
    no retry at all — a single 429/5xx silently dropped commit-status
    posts, causing speculative-run "completed" checks to never land."""

    @pytest.mark.asyncio
    async def test_429_with_retry_after_retries_then_succeeds(self):
        from terrapod.services.gitlab_service import _gitlab_request

        first = _fake_resp(429, {"Retry-After": "1"})
        second = _fake_resp(200)

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()) as mock_sleep,
            patch("httpx.AsyncClient", return_value=_patched_client([first, second])),
        ):
            resp = await _gitlab_request("POST", "https://gitlab.example/x", _mock_conn())

        assert resp is second
        assert mock_sleep.await_count == 1
        assert mock_sleep.await_args[0][0] == 1.0

    @pytest.mark.asyncio
    async def test_5xx_on_get_retries(self):
        from terrapod.services.gitlab_service import _gitlab_request

        first = _fake_resp(502)
        second = _fake_resp(200)

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=_patched_client([first, second])),
        ):
            resp = await _gitlab_request("GET", "https://gitlab.example/x", _mock_conn())

        assert resp is second

    @pytest.mark.asyncio
    async def test_5xx_on_post_does_not_retry_by_default(self):
        """POST/PATCH/PUT/DELETE may have had a server-side effect — we don't
        replay them on 5xx unless the caller opts in with retry_5xx=True."""
        from terrapod.services.gitlab_service import _gitlab_request

        only = _fake_resp(503)

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=_patched_client([only])) as m_cls,
        ):
            resp = await _gitlab_request("POST", "https://gitlab.example/x", _mock_conn())

        assert resp is only
        assert m_cls.return_value.request.await_count == 1

    @pytest.mark.asyncio
    async def test_5xx_on_post_with_retry_5xx_true_retries(self):
        """create_commit_status opts in to retry_5xx because the status is
        last-write-wins on (sha, name) — replays are idempotent."""
        from terrapod.services.gitlab_service import _gitlab_request

        first = _fake_resp(503)
        second = _fake_resp(200)

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=_patched_client([first, second])),
        ):
            resp = await _gitlab_request(
                "POST", "https://gitlab.example/x", _mock_conn(), retry_5xx=True
            )

        assert resp is second

    @pytest.mark.asyncio
    async def test_transport_error_retries_then_succeeds(self):
        """Transport-level errors are pre-execution, safe to retry any method."""
        import httpx

        from terrapod.services.gitlab_service import _gitlab_request

        ok = _fake_resp(200)
        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch(
                "httpx.AsyncClient",
                return_value=_patched_client([httpx.ConnectError("boom"), ok]),
            ),
        ):
            resp = await _gitlab_request("POST", "https://gitlab.example/x", _mock_conn())

        assert resp is ok

    @pytest.mark.asyncio
    async def test_retries_exhausted_returns_last_response(self):
        """After _MAX_RETRIES retryable responses, the loop returns the
        last one rather than looping forever."""
        from terrapod.services.gitlab_service import _gitlab_request

        # 4 attempts max (1 initial + 3 retries), all 503 with retry_5xx=True
        responses = [_fake_resp(503) for _ in range(4)]

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()) as mock_sleep,
            patch("httpx.AsyncClient", return_value=_patched_client(responses)) as m_cls,
        ):
            resp = await _gitlab_request(
                "POST", "https://gitlab.example/x", _mock_conn(), retry_5xx=True
            )

        assert resp.status_code == 503
        assert m_cls.return_value.request.await_count == 4  # initial + 3 retries
        assert mock_sleep.await_count == 3  # sleep between each retry, not after last

    @pytest.mark.asyncio
    async def test_4xx_other_than_429_does_not_retry(self):
        """403 / 404 / 422 are caller bugs — no point retrying."""
        from terrapod.services.gitlab_service import _gitlab_request

        only = _fake_resp(404)

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=_patched_client([only])) as m_cls,
        ):
            resp = await _gitlab_request("GET", "https://gitlab.example/x", _mock_conn())

        assert resp is only
        assert m_cls.return_value.request.await_count == 1

    @pytest.mark.asyncio
    async def test_429_without_retry_after_falls_back_to_default_backoff(self):
        """A 429 with no Retry-After header still retries — using the
        default backoff so a misbehaving upstream can't tighten our loop."""
        from terrapod.services.gitlab_service import _DEFAULT_BACKOFF_SECONDS, _gitlab_request

        first = _fake_resp(429)  # no Retry-After header
        second = _fake_resp(200)

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()) as mock_sleep,
            patch("httpx.AsyncClient", return_value=_patched_client([first, second])),
        ):
            resp = await _gitlab_request("GET", "https://gitlab.example/x", _mock_conn())

        assert resp is second
        assert mock_sleep.await_count == 1
        assert mock_sleep.await_args[0][0] == _DEFAULT_BACKOFF_SECONDS

    @pytest.mark.asyncio
    async def test_create_commit_status_uses_retry_5xx(self):
        """End-to-end: create_commit_status now survives a transient 502."""
        from terrapod.services.gitlab_service import create_commit_status

        first = _fake_resp(502)
        second = _fake_resp(200)
        second.raise_for_status = MagicMock()

        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=_patched_client([first, second])),
        ):
            # Must not raise — the retry kicks in on the 502, second attempt
            # succeeds, and the 200's raise_for_status is a no-op MagicMock.
            await create_commit_status(
                _mock_conn(server_url="https://gitlab.example"),
                "group",
                "project",
                "deadbeef",
                state="success",
                description="ok",
            )


# ── validate_webhook_token (GitLab X-Gitlab-Token, #590) ─────────────


class TestValidateWebhookToken:
    def test_matches_explicit_secret(self):
        assert validate_webhook_token("s3cret", "s3cret") is True

    def test_mismatch_rejected(self):
        assert validate_webhook_token("wrong", "s3cret") is False

    def test_no_secret_anywhere_is_false(self):
        original = settings.vcs.gitlab.webhook_secret
        settings.vcs.gitlab.webhook_secret = ""
        try:
            assert validate_webhook_token("anything", None) is False
        finally:
            settings.vcs.gitlab.webhook_secret = original

    def test_falls_back_to_global_secret(self):
        original = settings.vcs.gitlab.webhook_secret
        settings.vcs.gitlab.webhook_secret = "global-gl"
        try:
            assert validate_webhook_token("global-gl", None) is True
            assert validate_webhook_token("nope", None) is False
        finally:
            settings.vcs.gitlab.webhook_secret = original


class TestPullRequestsForCommit:
    """#1878, GitLab's half. `iid`, not `id`.

    The project-scoped number is what the UI shows, what `PRSession.pr_number`
    holds, and what every other MR call in this module addresses; the global
    `id` would match no session.
    """

    @pytest.mark.asyncio
    async def test_it_returns_the_mr_iids(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = [{"iid": 7, "id": 91823}, {"iid": 9, "id": 91824}]
        resp.raise_for_status = MagicMock()

        with patch(
            "terrapod.services.gitlab_service._gitlab_request", AsyncMock(return_value=resp)
        ):
            from terrapod.services.gitlab_service import pull_requests_for_commit

            assert await pull_requests_for_commit(_mock_conn(), "grp", "proj", "deadbeef") == [7, 9]

    @pytest.mark.asyncio
    async def test_a_commit_belonging_to_no_mr_is_empty(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = []
        resp.raise_for_status = MagicMock()

        with patch(
            "terrapod.services.gitlab_service._gitlab_request", AsyncMock(return_value=resp)
        ):
            from terrapod.services.gitlab_service import pull_requests_for_commit

            assert await pull_requests_for_commit(_mock_conn(), "grp", "proj", "deadbeef") == []


class TestActorHasPushAccess:
    """Who may drive a `terrapod ...` comment command on GitLab.

    Three-valued, matching the GitHub twin: True, False, and None for "could
    not establish", which the dispatcher refuses on.
    """

    @staticmethod
    def _resp(status, body=None):
        r = MagicMock()
        r.status_code = status
        r.json = MagicMock(return_value=body if body is not None else {})
        return r

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_developer_can_push(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        req.return_value = self._resp(200, {"access_level": 30})
        assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is True

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_maintainer_and_owner_can_push(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        for level in (40, 50):
            req.return_value = self._resp(200, {"access_level": level})
            assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is True, level

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_reporter_and_guest_cannot(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        for level in (10, 20):
            req.return_value = self._resp(200, {"access_level": level})
            assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is False, level

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_not_a_member_is_a_definitive_no(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        req.return_value = self._resp(404)
        assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is False

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_membership_inherited_from_the_group_is_resolved(self, req):
        """`members/all/` rather than `members/`. Most GitLab installations
        grant repository access at the group, and the direct-members endpoint
        answers "not a member" for a group Maintainer -- which would refuse
        every command the people who actually run the project issued."""
        from terrapod.services.gitlab_service import actor_has_push_access

        req.return_value = self._resp(200, {"access_level": 40})
        await actor_has_push_access(_mock_conn(), "grp", "proj", "77")
        assert "/members/all/77" in req.call_args.args[1]

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_a_server_error_is_not_an_answer(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        req.return_value = self._resp(500)
        assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is None

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_a_transport_error_is_not_an_answer(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        req.side_effect = RuntimeError("connection reset")
        assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is None

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_a_missing_access_level_is_not_an_answer(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        req.return_value = self._resp(200, {"username": "octocat"})
        assert await actor_has_push_access(_mock_conn(), "grp", "proj", "77") is None

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_an_empty_user_id_needs_no_call(self, req):
        from terrapod.services.gitlab_service import actor_has_push_access

        assert await actor_has_push_access(_mock_conn(), "grp", "proj", "") is False
        req.assert_not_called()


class TestAggregateStatusRequestBody:
    """The request a `terrapod/plan` aggregate status puts on the wire."""

    @pytest.mark.asyncio
    async def test_the_params_carry_name_and_failed_not_failure(self):
        from terrapod.services.gitlab_service import create_commit_status
        from terrapod.services.vcs_aggregate_status import Verdict, gitlab_state

        v = Verdict("failure", "Planned 0 of 1 workspaces; a (errored)", "https://tp/run")
        ok = _fake_resp(201)
        ok.raise_for_status = MagicMock()
        client = _patched_client([ok])
        with patch("httpx.AsyncClient", return_value=client):
            await create_commit_status(
                _mock_conn(server_url="https://gitlab.example"),
                "group",
                "project",
                "deadbeef",
                state=gitlab_state(v),
                description=v.description + "x" * 200,
                target_url=v.target_url or "",
                context="terrapod/plan",
            )

        (call,) = client.request.await_args_list
        assert call.args[:2] == (
            "POST",
            "https://gitlab.example/api/v4/projects/group%2Fproject/statuses/deadbeef",
        )
        body = call.kwargs["json"]
        assert body["name"] == "terrapod/plan"
        assert body["state"] == "failed"
        assert "context" not in body
        assert len(body["description"]) <= 140
        assert body["target_url"] == "https://tp/run"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("state", "wire"),
        [
            ("pending", "pending"),
            ("running", "running"),
            ("success", "success"),
            ("failure", "failed"),
        ],
    )
    async def test_every_verdict_state_maps_to_a_gitlab_state(self, state, wire):
        from terrapod.services.vcs_aggregate_status import Verdict, gitlab_state

        assert gitlab_state(Verdict(state, "d", None)) == wire
        assert wire in {"pending", "running", "success", "failed", "canceled"}


# ── get_user_by_username: login -> immutable id ──────────────────────


def _http_resp(status: int, url: str, body: object = None):
    import httpx

    return httpx.Response(status, json=body, request=httpx.Request("GET", url))


def _list_user(id_: int, username: str) -> dict:
    """A `GET /users?username=` entry as a non-admin token sees it: no `bot` field."""
    return {
        "id": id_,
        "username": username,
        "name": username.title(),
        "state": "active",
        "locked": False,
        "avatar_url": f"https://gitlab.example.com/{username}.png",
        "web_url": f"https://gitlab.example.com/{username}",
    }


def _detail_user(id_: int, username: str, **over) -> dict:
    """A `GET /users/:id` body as a regular user sees it, `bot` included."""
    body = {**_list_user(id_, username), "bot": False, "public_email": ""}
    body.update(over)
    return body


class TestGetUserByUsername:
    """At the HTTP boundary: `GET /users?username=` then `GET /users/:id`, whose
    `bot` field is the only place a non-admin token can see whether it is a bot."""

    @pytest.mark.asyncio
    async def test_a_user_resolves_to_its_numeric_id_on_the_connection_token(self):
        from terrapod.services.gitlab_service import get_user_by_username

        base = "https://gitlab.example.com/api/v4"
        client = _patched_client(
            [
                _http_resp(200, f"{base}/users", [_list_user(4242, "Alice")]),
                _http_resp(200, f"{base}/users/4242", _detail_user(4242, "Alice")),
            ]
        )
        conn = _mock_conn(server_url="https://gitlab.example.com/")
        with patch("httpx.AsyncClient", return_value=client):
            account = await get_user_by_username(conn, "alice")

        assert account is not None
        assert (account.id, account.login, account.name, account.kind) == (
            "4242",
            "Alice",
            "Alice",
            "user",
        )
        listing, detail = client.request.await_args_list
        assert listing.args == ("GET", f"{base}/users")
        assert listing.kwargs["params"] == {
            "username": "alice",
            "humans": "true",
            "without_project_bots": "true",
        }
        assert listing.kwargs["headers"]["PRIVATE-TOKEN"] == "glpat-fake-token"
        assert detail.args == ("GET", f"{base}/users/4242")
        assert detail.kwargs["headers"]["PRIVATE-TOKEN"] == "glpat-fake-token"

    @pytest.mark.asyncio
    async def test_only_an_exact_case_insensitive_match_counts(self):
        from terrapod.services.gitlab_service import get_user_by_username

        client = _patched_client(
            [_http_resp(200, "https://gitlab.com/x", [_list_user(1, "alice-other")])]
        )
        with patch("httpx.AsyncClient", return_value=client):
            assert await get_user_by_username(_mock_conn(), "alice") is None
        assert client.request.await_count == 1

    @pytest.mark.asyncio
    async def test_no_match_is_none(self):
        from terrapod.services.gitlab_service import get_user_by_username

        client = _patched_client([_http_resp(200, "https://gitlab.com/x", [])])
        with patch("httpx.AsyncClient", return_value=client):
            assert await get_user_by_username(_mock_conn(), "nobody") is None

    @pytest.mark.parametrize(
        ("detail", "kind"),
        [({"bot": True}, "bot"), ({"bot": None}, "unknown"), ({}, "unknown")],
        ids=["bot", "null", "absent"],
    )
    @pytest.mark.asyncio
    async def test_only_an_explicit_bot_false_is_a_person(self, detail, kind):
        """A bot slips past the list filters on an instance that ignores them, and a
        detail without `bot` proves nothing, so both are refused as not a person."""
        from terrapod.services.gitlab_service import get_user_by_username

        body = _detail_user(9, "project_7_bot_ab12")
        body.pop("bot")
        body.update(detail)
        client = _patched_client(
            [
                _http_resp(200, "https://gitlab.com/x", [_list_user(9, "project_7_bot_ab12")]),
                _http_resp(200, "https://gitlab.com/x", body),
            ]
        )
        with patch("httpx.AsyncClient", return_value=client):
            account = await get_user_by_username(_mock_conn(), "project_7_bot_ab12")

        assert account is not None and account.kind == kind and not account.is_person

    @pytest.mark.asyncio
    async def test_a_user_that_vanished_between_the_two_calls_is_none(self):
        from terrapod.services.gitlab_service import get_user_by_username

        client = _patched_client(
            [
                _http_resp(200, "https://gitlab.com/x", [_list_user(5, "alice")]),
                _http_resp(404, "https://gitlab.com/x"),
            ]
        )
        with patch("httpx.AsyncClient", return_value=client):
            assert await get_user_by_username(_mock_conn(), "alice") is None

    @pytest.mark.asyncio
    async def test_a_5xx_is_retried(self):
        from terrapod.services.gitlab_service import get_user_by_username

        client = _patched_client(
            [
                _http_resp(503, "https://gitlab.com/x"),
                _http_resp(200, "https://gitlab.com/x", [_list_user(5, "alice")]),
                _http_resp(200, "https://gitlab.com/x", _detail_user(5, "alice")),
            ]
        )
        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=client),
        ):
            account = await get_user_by_username(_mock_conn(), "alice")

        assert account is not None and account.id == "5" and account.is_person
        assert client.request.await_count == 3

    @pytest.mark.asyncio
    async def test_a_4xx_is_final_and_raises(self):
        """An instance restricting user visibility answers 403; nothing is guessed."""
        import httpx

        from terrapod.services.gitlab_service import get_user_by_username

        client = _patched_client([_http_resp(403, "https://gitlab.com/x")])
        with (
            patch("terrapod.services.gitlab_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient", return_value=client),
            pytest.raises(httpx.HTTPStatusError),
        ):
            await get_user_by_username(_mock_conn(), "alice")

        assert client.request.await_count == 1


class TestMergeRequestAuthor:
    """The author's immutable numeric id, which the override path compares."""

    @staticmethod
    def _mr(author):
        r = MagicMock()
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.json = MagicMock(
            return_value={
                "iid": 7,
                "sha": "a" * 40,
                "source_branch": "feat",
                "target_branch": "main",
                "title": "t",
                "source_project_id": 1,
                "target_project_id": 1,
                "author": author,
            }
        )
        return r

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_the_author_id_is_read_as_a_string(self, req):
        from terrapod.services.gitlab_service import get_pull_request

        req.return_value = self._mr({"username": "octocat", "id": 77})

        mr = await get_pull_request(_mock_conn(), "grp", "proj", 7)

        assert (mr.author_login, mr.author_user_id) == ("octocat", "77")
        assert req.await_args.args[1].endswith("/merge_requests/7")

    @pytest.mark.asyncio
    @patch("terrapod.services.gitlab_service._gitlab_request")
    async def test_a_missing_author_is_empty_not_invented(self, req):
        from terrapod.services.gitlab_service import get_pull_request

        req.return_value = self._mr(None)

        assert (await get_pull_request(_mock_conn(), "grp", "proj", 7)).author_user_id == ""


class TestMergeIsPinnedToTheHead:
    """#2805: the merge names the head the gate evaluated, so a later push is refused."""

    @staticmethod
    def _client(status, body):
        resp = MagicMock()
        resp.status_code = status
        resp.headers = {}
        resp.json = MagicMock(return_value=body)
        resp.text = str(body)
        client = AsyncMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.put = AsyncMock(return_value=resp)
        return client

    async def _merge(self, client, strategy="merge", **kw):
        from terrapod.services.gitlab_service import merge_pull_request

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("terrapod.services.gitlab_service.vcs_rate_limit.record", new=AsyncMock()),
        ):
            return await merge_pull_request(
                _mock_conn(server_url="https://gitlab.example"), "grp", "proj", 7, strategy, **kw
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("strategy", "extra"),
        [("merge", {}), ("squash", {"squash": True}), ("rebase", {})],
        ids=["merge", "squash", "rebase"],
    )
    async def test_the_payload_carries_the_given_sha(self, strategy, extra):
        client = self._client(200, {"state": "merged", "merge_commit_sha": "m" * 40})

        await self._merge(client, strategy, sha="a" * 40)

        assert client.put.await_args.args[0] == (
            "https://gitlab.example/api/v4/projects/grp%2Fproj/merge_requests/7/merge"
        )
        assert client.put.await_args.kwargs["json"] == {**extra, "sha": "a" * 40}

    @pytest.mark.asyncio
    async def test_an_empty_sha_is_not_sent(self):
        client = self._client(200, {"state": "merged", "merge_commit_sha": "m" * 40})

        await self._merge(client, sha="")

        assert "sha" not in client.put.await_args.kwargs["json"]

    @pytest.mark.asyncio
    async def test_a_moved_head_reads_as_not_merged_with_the_reason(self):
        msg = "SHA does not match HEAD of source branch: " + "b" * 40
        client = self._client(409, {"message": msg})

        result = await self._merge(client, sha="a" * 40)

        assert result.merged is False
        assert result.error_reason == f"409: {msg}"
