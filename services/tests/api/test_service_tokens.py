"""Services-API tests for the service-token endpoints (#495).

Covers create (kind gating), admin kind-filter, rotate, expiring, revoke-all,
re-tag, and the HARD INVARIANT that no token path is mounted under /api/v2.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser


def _make_app(user: AuthenticatedUser):
    app = create_app()
    from terrapod.api.dependencies import get_current_user
    from terrapod.db.session import get_db

    async def override_auth():
        return user

    async def override_db():
        return AsyncMock()

    app.dependency_overrides[get_current_user] = override_auth
    app.dependency_overrides[get_db] = override_db
    return app


def _user(email="dev@example.com", roles=None):
    return AuthenticatedUser(
        email=email,
        display_name="Dev",
        roles=roles or [],
        provider_name="local",
        auth_method="session",
    )


def _token_mock(**kw):
    t = MagicMock()
    t.id = kw.get("id", "at-svc")
    t.description = kw.get("description", "")
    t.kind = kw.get("kind", "service_bound")
    t.bound_to = kw.get("bound_to", "dev@example.com")
    t.created_by = kw.get("created_by", "dev@example.com")
    t.token_type = "user"
    t.pinned_roles = kw.get("pinned_roles")
    t.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    t.rotated_at = kw.get("rotated_at")
    t.last_used_at = None
    t.lifespan_hours = None
    # NOT noise: `token_expires_at` reads this, so an unset MagicMock attribute is
    # truthy and raises `'>' not supported between MagicMock and int` -- a TypeError
    # naming neither the column nor this fixture. Set beside `lifespan_hours` for the
    # same reason that one is set.
    t.lifespan_seconds = None
    return t


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


_APP_PATCHES = (
    patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
    patch("terrapod.api.app.init_redis"),
    patch("terrapod.api.app.init_db"),
)


def _app_patched(fn):
    for p in _APP_PATCHES:
        fn = p(fn)
    return fn


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_create_service_bound(mock_create, *_):
    mock_create.return_value = (
        _token_mock(kind="service_bound", pinned_roles=["plan-only"]),
        "raw.tpod.secret",
    )
    app = _make_app(_user())
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "service_bound", "pinned_roles": ["plan-only"]}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 201
    attrs = r.json()["data"]["attributes"]
    assert attrs["kind"] == "service_bound"
    assert attrs["token"] == "raw.tpod.secret"
    assert attrs["bound-to"] == "dev@example.com"
    # The pinned scope is surfaced so the tokens UI can display it (#495).
    assert attrs["pinned-roles"] == ["plan-only"]


@_app_patched
async def test_create_detached_non_admin_403(*_):
    # Detached tokens are admin-only and unbound; a non-admin is refused.
    app = _make_app(_user())  # no admin role
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "service_detached"}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_create_detached_admin_unbound(mock_create, *_):
    # An admin CAN create a detached token; it is unbound (bound-to null) and
    # carries the pinned scope the admin specified.
    mock_create.return_value = (
        _token_mock(kind="service_detached", bound_to=None, pinned_roles=["deployer"]),
        "raw.tpod.secret",
    )
    app = _make_app(_user(roles=["admin"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={
                "data": {"attributes": {"kind": "service_detached", "pinned_roles": ["deployer"]}}
            },
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 201
    attrs = r.json()["data"]["attributes"]
    assert attrs["kind"] == "service_detached"
    assert attrs["bound-to"] is None
    # The endpoint pins the token unbound, regardless of the path username.
    assert mock_create.call_args.kwargs["bound_to"] is None


@_app_patched
@patch("terrapod.api.routers.tokens.list_all_tokens")
async def test_admin_list_kind_filter(mock_list, *_):
    mock_list.return_value = [_token_mock(kind="service_bound")]
    app = _make_app(_user(roles=["admin"]))
    async with _client(app) as c:
        r = await c.get(
            "/api/terrapod/v1/admin/authentication-tokens?kind=service_bound",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 200
    # the kind filter is passed through to the query
    assert mock_list.call_args.kwargs.get("kind") == "service_bound"


@_app_patched
async def test_admin_list_detached_filter_is_valid_not_422(*_):
    # service_detached is a valid kind: filtering by it returns empty, not 422
    app = _make_app(_user(roles=["admin"]))
    with patch("terrapod.api.routers.tokens.list_all_tokens", return_value=[]):
        async with _client(app) as c:
            r = await c.get(
                "/api/terrapod/v1/admin/authentication-tokens?kind=service_detached",
                headers={"Authorization": "Bearer x"},
            )
    assert r.status_code == 200
    assert r.json()["data"] == []


@_app_patched
async def test_admin_list_non_admin_forbidden(*_):
    app = _make_app(_user())  # no admin role
    async with _client(app) as c:
        r = await c.get(
            "/api/terrapod/v1/admin/authentication-tokens",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403


@_app_patched
@patch("terrapod.api.routers.tokens.rotate_token")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_rotate_returns_new_value(mock_get, mock_rotate, *_):
    tok = _token_mock(bound_to="dev@example.com", rotated_at=datetime(2026, 6, 1, tzinfo=UTC))
    mock_get.return_value = tok
    mock_rotate.return_value = (tok, "rotated.tpod.secret")
    app = _make_app(_user())
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/authentication-tokens/at-svc/actions/rotate",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 200
    assert r.json()["data"]["attributes"]["token"] == "rotated.tpod.secret"


@_app_patched
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_rotate_non_owner_forbidden(mock_get, *_):
    mock_get.return_value = _token_mock(bound_to="someone-else@example.com")
    app = _make_app(_user())  # not owner, not admin
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/authentication-tokens/at-svc/actions/rotate",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403


@_app_patched
@patch("terrapod.api.routers.tokens.delete_all_for_email", new_callable=AsyncMock)
@patch("terrapod.api.routers.tokens.get_redis_client")
@patch("terrapod.api.routers.tokens.revoke_all_for_user")
async def test_revoke_all_admin(mock_revoke_all, mock_redis, mock_links, *_):
    mock_revoke_all.return_value = 4
    mock_redis.return_value = MagicMock(delete=AsyncMock())
    app = _make_app(_user(roles=["admin"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/admin/authentication-tokens/actions/revoke-all",
            json={"email": "leaver@example.com"},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 200
    assert r.json()["data"] == {"email": "leaver@example.com", "revoked": 4}
    mock_redis.return_value.delete.assert_awaited_once()
    # Offboarding also removes every VCS identity link the address declared.
    assert mock_links.await_args.args[1] == "leaver@example.com"


@_app_patched
async def test_revoke_all_non_admin_forbidden(*_):
    app = _make_app(_user())
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/admin/authentication-tokens/actions/revoke-all",
            json={"email": "x@example.com"},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403


@_app_patched
@patch("terrapod.api.routers.tokens.list_expiring_service_tokens")
async def test_expiring_caller_scoped(mock_expiring, *_):
    mock_expiring.return_value = [_token_mock(kind="service_bound")]
    app = _make_app(_user())
    async with _client(app) as c:
        r = await c.get(
            "/api/terrapod/v1/authentication-tokens/expiring",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 200
    assert len(r.json()["data"]) == 1
    # caller scoping is passed to the query
    assert mock_expiring.call_args.kwargs["caller_email"] == "dev@example.com"
    assert mock_expiring.call_args.kwargs["is_admin"] is False


@_app_patched
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_retag_to_detached_non_admin_403(mock_get, *_):
    # Converting a token TO detached is admin-only — even the token's own
    # owner can't self-promote it to an unbound detached token.
    mock_get.return_value = _token_mock(kind="interactive", bound_to="dev@example.com")
    app = _make_app(_user())  # owner of the token, but not admin
    async with _client(app) as c:
        r = await c.patch(
            "/api/terrapod/v1/authentication-tokens/at-svc",
            json={"data": {"attributes": {"kind": "service_detached"}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403


@_app_patched
@patch("terrapod.api.routers.tokens.get_redis_client")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_retag_to_detached_admin_unbinds(mock_get, mock_redis, *_):
    # An admin converting a bound token TO detached unbinds it, pins the
    # supplied scope, and busts the role cache for the (former) owner.
    mock_get.return_value = _token_mock(kind="service_bound", bound_to="dev@example.com")
    mock_redis.return_value = MagicMock(delete=AsyncMock())
    app = _make_app(_user(roles=["admin"]))
    async with _client(app) as c:
        r = await c.patch(
            "/api/terrapod/v1/authentication-tokens/at-svc",
            json={
                "data": {"attributes": {"kind": "service_detached", "pinned_roles": ["deployer"]}}
            },
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 200
    attrs = r.json()["data"]["attributes"]
    assert attrs["kind"] == "service_detached"
    assert attrs["bound-to"] is None
    # The former owner's cached role resolution is invalidated.
    mock_redis.return_value.delete.assert_any_await("tp:token_roles:dev@example.com")


def test_no_token_path_under_api_v2():
    """HARD INVARIANT (#495): token management is Terrapod-native only."""
    app = create_app()
    offenders = [
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/v2") and "authentication-token" in route.path
    ]
    assert offenders == [], f"token paths leaked under /api/v2: {offenders}"


# ── a scoped token cannot widen itself ───────────────────────────────
#
# `service_bound` carries the intersection of its pinned roles and its owner's
# live roles. Both token endpoints could step around that pin without needing a
# single role the caller did not already hold: minting an `interactive` token
# for the same owner yields that owner's FULL live roles, and re-tagging the
# scoped token itself to `interactive` nulls `pinned_roles` outright. The
# escalation is from the credential's scope back up to the person's, so no
# permission check sees it.


def _scoped_token_user(pinned, roles=None, kind="service_bound"):
    """A caller authenticating WITH a scoped service token, not a session."""
    return AuthenticatedUser(
        email="dev@example.com",
        display_name="Dev",
        roles=roles if roles is not None else ["plan-only", "deployer"],
        provider_name="local",
        auth_method="api_token",
        kind=kind,
        pinned_roles=pinned,
    )


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_a_scoped_token_cannot_mint_an_interactive_one(mock_create, *_):
    app = _make_app(_scoped_token_user(["plan-only"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "interactive"}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403, "a pinned token minted a credential with the owner's live roles"
    assert "escaping the pin" in r.json()["detail"]
    mock_create.assert_not_called()


@_app_patched
@patch("terrapod.api.routers.tokens.get_redis_client")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_a_scoped_token_cannot_retag_a_token_to_interactive(mock_get, mock_redis, *_):
    """The same escape in one step: `interactive` nulls `pinned_roles`."""
    mock_get.return_value = _token_mock(kind="service_bound", bound_to="dev@example.com")
    mock_redis.return_value = MagicMock(delete=AsyncMock())
    app = _make_app(_scoped_token_user(["plan-only"]))
    async with _client(app) as c:
        r = await c.patch(
            "/api/terrapod/v1/authentication-tokens/at-svc",
            json={"data": {"attributes": {"kind": "interactive"}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_a_scoped_token_cannot_pin_outside_its_own_scope(mock_create, *_):
    """`deployer` is one of the owner's live roles but NOT in this credential's
    pin, so a token pinned to it would be wider than the one minting it."""
    app = _make_app(_scoped_token_user(["plan-only"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "service_bound", "pinned_roles": ["deployer"]}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403
    assert "deployer" in r.json()["detail"]
    mock_create.assert_not_called()


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_a_scoped_token_can_still_mint_a_token_within_its_scope(mock_create, *_):
    """The negative path. Narrowing is the legitimate act this must not block."""
    mock_create.return_value = (
        _token_mock(kind="service_bound", pinned_roles=["plan-only"]),
        "raw.tpod.secret",
    )
    app = _make_app(_scoped_token_user(["plan-only", "deployer"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "service_bound", "pinned_roles": ["plan-only"]}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 201


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_a_session_is_unaffected(mock_create, *_):
    """A person acting as themselves is the thing a pin is measured against."""
    mock_create.return_value = (_token_mock(kind="interactive"), "raw.tpod.secret")
    app = _make_app(_user())
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "interactive"}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 201


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_an_interactive_token_is_unaffected(mock_create, *_):
    """It already carries its owner's live roles, so it widens nothing."""
    mock_create.return_value = (_token_mock(kind="interactive"), "raw.tpod.secret")
    app = _make_app(
        _scoped_token_user(None, kind="interactive"),
    )
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={"data": {"attributes": {"kind": "interactive"}}},
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 201


@_app_patched
@patch("terrapod.api.routers.tokens.create_api_token")
async def test_an_effectively_admin_service_token_can_pin_a_narrower_role(mock_create, *_):
    """Without the admin short-circuit a detached admin token could not pin a
    NARROWER scope — the ordinary administrative act this guard must not block."""
    mock_create.return_value = (
        _token_mock(kind="service_detached", pinned_roles=["plan-only"]),
        "raw.tpod.secret",
    )
    app = _make_app(_scoped_token_user(["admin"], roles=["admin"], kind="service_detached"))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/users/dev/authentication-tokens",
            json={
                "data": {"attributes": {"kind": "service_detached", "pinned_roles": ["plan-only"]}}
            },
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 201


def test_a_vcs_link_principal_is_held_to_its_pin():
    """A link resolves to a `service_bound` principal whose auth method is not
    `api_token`; the guard keys on the kind, so it is still held to its pin."""
    import pytest
    from fastapi import HTTPException

    from terrapod.api.routers.tokens import _reject_scope_escape

    principal = AuthenticatedUser(
        email="dev@example.com",
        display_name=None,
        roles=["developers", "everyone", "readers"],
        provider_name="vcs_link",
        auth_method="vcs_link",
        kind="service_bound",
        pinned_roles=["readers"],
        identity_provider="okta",
    )
    with pytest.raises(HTTPException) as interactive:
        _reject_scope_escape(principal, "interactive", None)
    assert interactive.value.status_code == 403
    with pytest.raises(HTTPException) as wider:
        _reject_scope_escape(principal, "service_bound", ["developers"])
    assert wider.value.status_code == 403
    _reject_scope_escape(principal, "service_bound", ["readers"])


# ── Rotate is the third way out of a pin (GHSA-xhg9-8w7v-86fq) ──────────────
#
# GHSA-f7rp-jm3g-3q6p closed create and retag and asked for rotate too, which
# never landed. Rotate returns the new secret in its response, so a scoped
# token that can rotate a WIDER token of the same owner reads out a credential
# carrying that owner's full live roles. Ownership alone cannot separate the
# two, because a scoped token authenticates AS its owner.


@_app_patched
@patch("terrapod.api.routers.tokens.rotate_token")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_a_scoped_token_cannot_rotate_its_owners_interactive_token(mock_get, mock_rotate, *_):
    """The attack: the new secret would carry the owner's whole scope."""
    mock_get.return_value = _token_mock(kind="interactive", bound_to="dev@example.com")
    app = _make_app(_scoped_token_user(["plan-only"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/authentication-tokens/at-interactive/actions/rotate",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403, "a pinned token rotated a credential wider than itself"
    assert "escaping the pin" in r.json()["detail"]
    mock_rotate.assert_not_called(), "refused after the secret was already reissued"


@_app_patched
@patch("terrapod.api.routers.tokens.rotate_token")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_a_scoped_token_may_rotate_itself(mock_get, mock_rotate, *_):
    """The legitimate path the guard must not take away.

    A CI job rotating its own credential widens nothing: rotate keeps the kind
    and the pin and changes only the secret. Asserted explicitly because the
    careless fix for the case above is to refuse every scoped rotate, which
    would break exactly this.
    """
    own = _token_mock(kind="service_bound", bound_to="dev@example.com", pinned_roles=["plan-only"])
    mock_get.return_value = own
    mock_rotate.return_value = (own, "at-svc.tpod.newsecret")
    app = _make_app(_scoped_token_user(["plan-only"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/authentication-tokens/at-svc/actions/rotate",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 200, r.text
    mock_rotate.assert_called_once()


@_app_patched
@patch("terrapod.api.routers.tokens.rotate_token")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_a_scoped_token_whose_pin_outran_its_live_roles_is_refused(mock_get, mock_rotate, *_):
    """The one refusal that is not an escalation, pinned so it is visible.

    `effective_platform_roles` makes a `service_bound` token's own scope
    `live ∩ pinned`, so a pin naming a role its owner has since lost sits
    ABOVE that scope and a self-rotate is refused. The token is already
    degraded, the direction is closed, and the remedy is to re-pin it -- but it
    is a behaviour change on an existing credential, so it is asserted rather
    than left to be met in production.
    """
    own = _token_mock(
        kind="service_bound", bound_to="dev@example.com", pinned_roles=["plan-only", "deployer"]
    )
    mock_get.return_value = own
    # The owner lost `deployer`, so the token's live roles no longer cover its pin.
    app = _make_app(_scoped_token_user(["plan-only", "deployer"], roles=["plan-only"]))
    async with _client(app) as c:
        r = await c.post(
            "/api/terrapod/v1/authentication-tokens/at-svc/actions/rotate",
            headers={"Authorization": "Bearer x"},
        )
    assert r.status_code == 403
    assert "outside its own scope" in r.json()["detail"]
    mock_rotate.assert_not_called()


async def _rotate_as_session(mock_get, mock_rotate, kind: str):
    """Drive a rotate as a SESSION caller against a stored token of `kind`.

    A helper rather than a `parametrize`, because `mock.patch` wraps the
    function and pytest then inspects the wrapper's signature -- a keyword-only
    parameter is absorbed by `*_` and collection fails with "function uses no
    argument".
    """
    t = _token_mock(kind=kind, bound_to="dev@example.com")
    mock_get.return_value = t
    mock_rotate.return_value = (t, "at-x.tpod.newsecret")
    app = _make_app(_user())  # a session, which `_reject_scope_escape` exempts
    async with _client(app) as c:
        return await c.post(
            "/api/terrapod/v1/authentication-tokens/at-x/actions/rotate",
            headers={"Authorization": "Bearer x"},
        )


@_app_patched
@patch("terrapod.api.routers.tokens.rotate_token")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_a_session_may_still_rotate_its_interactive_token(mock_get, mock_rotate, *_):
    """The guard is keyed on the CALLER's kind, so a person is unaffected.

    This is the over-binding direction, and it is the one that matters: the
    careless fix binds every caller, which would stop an ordinary operator
    rotating the interactive token `terraform login` created.
    """
    r = await _rotate_as_session(mock_get, mock_rotate, "interactive")
    assert r.status_code == 200, r.text
    mock_rotate.assert_called_once()


@_app_patched
@patch("terrapod.api.routers.tokens.rotate_token")
@patch("terrapod.api.routers.tokens.get_token_by_id")
async def test_a_session_may_still_rotate_a_scoped_token(mock_get, mock_rotate, *_):
    """And the same for a scoped token it owns -- the pin is unchanged by a rotate."""
    r = await _rotate_as_session(mock_get, mock_rotate, "service_bound")
    assert r.status_code == 200, r.text
    mock_rotate.assert_called_once()
