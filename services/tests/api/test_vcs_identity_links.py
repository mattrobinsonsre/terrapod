"""The VCS identity link API, with the service running for real and the provider
faked at `vcs_provider.lookup_account` (HTTP boundary pinned in the service tests)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.db.session import get_db
from terrapod.services.vcs_provider import VCSAccount

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}
_ROOT = "/api/v1/vcs-identity-links"
_LOOKUP = "terrapod.services.vcs_identity_service.lookup_account"
_AUDIT = "terrapod.api.routers.vcs_identity_links.log_audit_event"
_STAGE = "terrapod.api.routers.vcs_identity_links.add_audit_events"


def _user(**over) -> AuthenticatedUser:
    fields = {
        "email": "alice@example.com",
        "display_name": "Alice",
        "roles": ["developers", "everyone"],
        "provider_name": "okta",
        "auth_method": "session",
        "identity_provider": "okta",
    }
    fields.update(over)
    return AuthenticatedUser(**fields)


def _bound_token() -> AuthenticatedUser:
    return _user(
        provider_name="api_token",
        auth_method="api_token",
        kind="service_bound",
        pinned_roles=["developers"],
    )


def _conn(provider="github", server_url=""):
    return SimpleNamespace(
        id=uuid.uuid4(), provider=provider, server_url=server_url, status="active", name="c"
    )


def _link(**over):
    fields = {
        "id": uuid.uuid4(),
        "provider": "github",
        "host": "github.com",
        "vcs_user_id": "583231",
        "vcs_login": "Alice",
        "terrapod_email": "alice@example.com",
        "identity_provider": "okta",
        "identity_subject": None,
        "pinned_roles": ["developers"],
        "linked_via": "declared",
        "linked_at": datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
    }
    fields.update(over)
    return SimpleNamespace(**fields)


def _account(kind="user") -> VCSAccount:
    return VCSAccount(
        id="583231",
        login="Alice",
        name="Alice Example",
        kind=kind,
        avatar_url="https://avatars.example/u/583231",
    )


def _db(rows=()) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    db.execute.return_value = result
    return db


def _body(**attrs) -> dict:
    return {"data": {"type": "vcs-identity-links", "attributes": attrs}}


_DECLARE = {
    "provider": "github",
    "host": "github.com",
    "vcs-login": "alice",
    "pinned-roles": ["developers"],
}


@pytest.fixture
def lifecycle():
    with (
        patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
        patch("terrapod.api.app.init_redis"),
        patch("terrapod.api.app.init_db"),
        patch(
            "terrapod.services.vcs_identity_service._resolve_user_roles",
            new=AsyncMock(return_value=["developers", "everyone"]),
        ),
    ):
        yield


def _staging(db):
    """`add_audit_events` that records each staged row and proves it ran before
    the one commit, so the link and its audit row land together or not at all."""
    staged: list[dict] = []

    def _stage(_db, entries):
        assert _db is db
        assert not db.commit.await_count, "the audit row was staged after a commit"
        staged.extend(entries)
        return len(staged)

    return staged, MagicMock(side_effect=_stage)


async def _call(user, db, method, path, **kw):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as c:
        return await c.request(method, path, headers=_AUTH, **kw)


@pytest.mark.usefixtures("lifecycle")
class TestHosts:
    async def test_lists_the_configured_identity_hosts(self):
        db = _db([_conn(), _conn(provider="gitlab", server_url="https://gitlab.example.com/")])
        r = await _call(_user(), db, "GET", f"{_ROOT}/hosts")
        assert r.status_code == 200
        data = r.json()["data"]
        assert [d["attributes"] for d in data] == [
            {"provider": "github", "host": "github.com"},
            {"provider": "gitlab", "host": "gitlab.example.com"},
        ]
        assert data[0]["type"] == "vcs-identity-hosts"
        assert r.json()["meta"]["pagination"]["total-count"] == 2


@pytest.mark.usefixtures("lifecycle")
class TestPreview:
    async def test_shows_the_account_before_anything_is_written(self):
        db = _db([_conn()])
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())):
            r = await _call(
                _user(),
                db,
                "POST",
                f"{_ROOT}/preview",
                json=_body(provider="github", host="github.com", **{"vcs-login": "alice"}),
            )
        assert r.status_code == 200
        attrs = r.json()["data"]["attributes"]
        assert attrs == {
            "provider": "github",
            "host": "github.com",
            "vcs-user-id": "583231",
            "vcs-login": "Alice",
            "name": "Alice Example",
            "avatar-url": "https://avatars.example/u/583231",
        }
        db.add.assert_not_called()

    @pytest.mark.parametrize(
        ("lookup", "conns", "status"),
        [
            (AsyncMock(return_value=_account(kind="bot")), [_conn()], 422),
            (AsyncMock(return_value=None), [_conn()], 422),
            (AsyncMock(), [], 422),
        ],
        ids=["bot", "unknown-login", "no-connection"],
    )
    async def test_refusals(self, lookup, conns, status):
        with patch(_LOOKUP, new=lookup):
            r = await _call(
                _user(),
                _db(conns),
                "POST",
                f"{_ROOT}/preview",
                json=_body(provider="github", host="github.com", **{"vcs-login": "x"}),
            )
        assert r.status_code == status
        assert r.json()["errors"][0]["detail"]

    async def test_a_provider_outage_is_a_502(self):
        import httpx

        with patch(_LOOKUP, new=AsyncMock(side_effect=httpx.ConnectError("down"))):
            r = await _call(
                _user(),
                _db([_conn()]),
                "POST",
                f"{_ROOT}/preview",
                json=_body(provider="github", host="github.com", **{"vcs-login": "x"}),
            )
        assert r.status_code == 502


@pytest.mark.usefixtures("lifecycle")
class TestDeclare:
    async def test_links_the_account_and_audits_it(self):
        db = _db([_conn()])
        staged, stage = _staging(db)
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            patch(_STAGE, new=stage),
            patch(_AUDIT, new_callable=AsyncMock) as committed_separately,
        ):
            r = await _call(_user(), db, "POST", _ROOT, json=_body(**_DECLARE))

        assert r.status_code == 201
        committed_separately.assert_not_awaited()
        db.commit.assert_awaited_once()
        data = r.json()["data"]
        assert data["type"] == "vcs-identity-links"
        assert data["id"].startswith("vcsid-")
        assert data["attributes"]["vcs-user-id"] == "583231"
        assert data["attributes"]["vcs-login"] == "Alice"
        assert data["attributes"]["pinned-roles"] == ["developers"]
        assert data["attributes"]["linked-via"] == "declared"
        assert data["attributes"]["linked-at"].endswith("Z")
        assert "email" not in data["attributes"]

        (kw,) = staged
        assert kw["action"] == "vcs_identity.link.create"
        assert kw["resource_type"] == "vcs_identity_link"
        assert kw["resource_id"] == data["id"]
        assert kw["actor_email"] == "alice@example.com"
        assert kw["status_code"] == 201
        for part in ("github", "github.com", "583231", "Alice", "developers"):
            assert part in kw["detail"]

    async def test_a_scoped_token_is_403_and_nothing_is_written(self):
        db = _db([_conn()])
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())) as lookup,
            patch(_AUDIT, new_callable=AsyncMock) as audit,
        ):
            r = await _call(_bound_token(), db, "POST", _ROOT, json=_body(**_DECLARE))
        assert r.status_code == 403
        lookup.assert_not_awaited()
        audit.assert_not_awaited()
        db.add.assert_not_called()

    async def test_pinning_a_role_you_do_not_hold_is_422_naming_it(self):
        body = _body(**{**_DECLARE, "pinned-roles": ["developers", "admin"]})
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())):
            r = await _call(_user(), _db([_conn()]), "POST", _ROOT, json=body)
        assert r.status_code == 422
        assert "admin" in r.json()["errors"][0]["detail"]

    @pytest.mark.parametrize(
        "attrs",
        [
            {**_DECLARE, "pinned-roles": []},
            {k: v for k, v in _DECLARE.items() if k != "pinned-roles"},
            {**_DECLARE, "vcs-login": ""},
            {**_DECLARE, "provider": "bitbucket"},
        ],
        ids=["empty-pin", "no-pin", "no-login", "bad-provider"],
    )
    async def test_malformed_requests_are_422(self, attrs):
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())):
            r = await _call(_user(), _db([_conn()]), "POST", _ROOT, json=_body(**attrs))
        assert r.status_code == 422

    async def test_a_body_that_is_not_json_api_is_422(self):
        r = await _call(_user(), _db([_conn()]), "POST", _ROOT, json=["not", "an", "object"])
        assert r.status_code == 422

    async def test_an_account_someone_else_linked_is_409_naming_nobody_and_audited(self):
        """The refusal is recorded with what was attempted, so an operator can find
        who is trying to claim an account; the holder is in neither answer."""
        db = _db([_conn()])
        db.flush.side_effect = IntegrityError(
            "INSERT", {}, Exception('violates unique constraint "uq_vcs_identity"')
        )
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            patch(_AUDIT, new_callable=AsyncMock) as audit,
        ):
            r = await _call(_user(), db, "POST", _ROOT, json=_body(**_DECLARE))
        assert r.status_code == 409
        assert "@" not in r.json()["errors"][0]["detail"]
        kw = audit.await_args.kwargs
        assert kw["action"] == "vcs_identity.link.create"
        assert kw["status_code"] == 409
        assert kw["actor_email"] == "alice@example.com"
        assert kw["resource_type"] == "vcs_identity_link"
        assert kw.get("resource_id", "") == ""
        for part in ("refused", "github", "github.com", "583231", "Alice"):
            assert part in kw["detail"]
        assert "@" not in kw["detail"].replace("@Alice", "")


@pytest.mark.usefixtures("lifecycle")
class TestList:
    async def test_lists_the_callers_links_without_an_email(self):
        link = _link()
        r = await _call(_user(), _db([link]), "GET", _ROOT)
        assert r.status_code == 200
        (row,) = r.json()["data"]
        assert row["id"] == f"vcsid-{link.id}"
        assert row["attributes"] == {
            "provider": "github",
            "host": "github.com",
            "vcs-user-id": "583231",
            "vcs-login": "Alice",
            "pinned-roles": ["developers"],
            "linked-via": "declared",
            "linked-at": "2026-11-30T12:00:00Z",
        }
        assert r.json()["meta"]["pagination"]["total-count"] == 1

    async def test_a_principal_with_no_identity_provider_sees_none(self):
        db = _db([_link()])
        r = await _call(_user(identity_provider=None), db, "GET", _ROOT)
        assert r.status_code == 200
        assert r.json()["data"] == []


@pytest.mark.usefixtures("lifecycle")
class TestRevoke:
    async def test_revokes_your_own_link_and_audits_it(self):
        link = _link()
        db = _db()
        db.get.return_value = link
        staged, stage = _staging(db)
        with patch(_STAGE, new=stage):
            r = await _call(_user(), db, "DELETE", f"{_ROOT}/vcsid-{link.id}")
        assert r.status_code == 204
        db.delete.assert_awaited_once_with(link)
        db.commit.assert_awaited_once()
        (kw,) = staged
        assert kw["action"] == "vcs_identity.link.revoke"
        assert kw["resource_id"] == f"vcsid-{link.id}"
        assert kw["status_code"] == 204
        for part in ("github", "github.com", "583231", "Alice"):
            assert part in kw["detail"]

    async def test_a_raw_id_is_accepted(self):
        link = _link()
        db = _db()
        db.get.return_value = link
        with patch(_STAGE, new=_staging(db)[1]):
            r = await _call(_user(), db, "DELETE", f"{_ROOT}/{link.id}")
        assert r.status_code == 204

    @pytest.mark.parametrize(
        "stored",
        [_link(terrapod_email="bob@example.com"), _link(identity_provider="other"), None],
        ids=["another-user", "same-email-other-idp", "missing"],
    )
    async def test_a_link_that_is_not_yours_is_404_like_a_missing_one(self, stored):
        db = _db()
        db.get.return_value = stored
        staged, stage = _staging(db)
        with patch(_STAGE, new=stage):
            r = await _call(_user(), db, "DELETE", f"{_ROOT}/vcsid-{uuid.uuid4()}")
        assert r.status_code == 404
        assert r.json()["errors"][0]["detail"] == "VCS identity link not found"
        db.delete.assert_not_awaited()
        assert staged == []

    async def test_a_malformed_id_is_404(self):
        r = await _call(_user(), _db(), "DELETE", f"{_ROOT}/vcsid-not-a-uuid")
        assert r.status_code == 404

    async def test_a_scoped_token_is_403(self):
        db = _db()
        db.get.return_value = _link()
        staged, stage = _staging(db)
        with patch(_STAGE, new=stage):
            r = await _call(_bound_token(), db, "DELETE", f"{_ROOT}/vcsid-{uuid.uuid4()}")
        assert r.status_code == 403
        db.delete.assert_not_awaited()
        assert staged == []


@pytest.mark.usefixtures("lifecycle")
class TestACommitThatFails:
    """The app-wide handler would answer an integrity error at commit with a 409
    that reads as "already linked"; these routes answer a fixed 500 instead."""

    _FIXED = "The link could not be recorded; nothing was changed"

    async def test_declare(self):
        db = _db([_conn()])
        db.commit.side_effect = IntegrityError("INSERT", {}, Exception("null in audit_log"))
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            patch(_STAGE, new=_staging(db)[1]),
        ):
            r = await _call(_user(), db, "POST", _ROOT, json=_body(**_DECLARE))
        assert r.status_code == 500
        assert r.json()["errors"][0]["detail"] == self._FIXED
        assert "null in audit_log" not in r.text
        db.rollback.assert_awaited()

    async def test_revoke(self):
        link = _link()
        db = _db()
        db.get.return_value = link
        db.commit.side_effect = IntegrityError("DELETE", {}, Exception("null in audit_log"))
        with patch(_STAGE, new=_staging(db)[1]):
            r = await _call(_user(), db, "DELETE", f"{_ROOT}/vcsid-{link.id}")
        assert r.status_code == 500
        assert r.json()["errors"][0]["detail"] == self._FIXED
        db.rollback.assert_awaited()


@pytest.mark.usefixtures("lifecycle")
async def test_the_deprecated_alias_serves_the_same_routes():
    r = await _call(_user(), _db([_link()]), "GET", "/api/terrapod/v1/vcs-identity-links")
    assert r.status_code == 200
