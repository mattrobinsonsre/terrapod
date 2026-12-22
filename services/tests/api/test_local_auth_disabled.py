"""`auth.local_enabled=false` must close the local password path at the ROUTES.

#2836 asks for an SSO-only mode. The setting already existed and was already
enforced -- `init_connectors` does not register `LocalConnector`, so both login
routes find no connector and refuse. What did NOT exist was any test driving
those routes, and that gap is how the two refusals came to disagree:
`/local/authorize` answered 400 while `/local/login` answered **500**, reporting
a deliberate operator choice as a server error.

So these drive the real chain -- setting, registration, route -- rather than
asserting on `init_connectors` alone, which `tests/auth/test_sso.py` already
covers. The DETAIL is asserted and not only the status, because each route
rejects other things with a 400 of its own (an invalid auth state; a
non-S256 challenge method), and a status-only assertion would pass on the
wrong refusal.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application
from terrapod.auth.connectors import _connectors, init_connectors
from terrapod.db.session import get_db

_NOT_ENABLED = "Local authentication is not enabled"

#: `/local/authorize` is the PKCE flow, so `code_challenge` is required. Without
#: it the request 422s on validation and never reaches the connector check --
#: which is how the first version of this test failed for the wrong reason.
_AUTHORIZE_BODY = {
    "email": "a@example.com",
    "password": "x",
    "code_challenge": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
    "code_challenge_method": "S256",
    "state": "s",
}

_LOGIN_FORM = {"state": "s", "email": "a@example.com", "password": "x"}


@pytest.fixture
def app():
    with (
        patch("terrapod.api.app.init_storage", new_callable=AsyncMock),
        patch("terrapod.api.app.init_redis"),
        patch("terrapod.api.app.init_db"),
    ):
        application = create_application()
    application.dependency_overrides[get_db] = lambda: AsyncMock()
    return application


@pytest.fixture
def local_disabled():
    """Register connectors with local auth off, through the real code path."""
    saved = dict(_connectors)
    with patch("terrapod.auth.connectors.settings") as s:
        s.auth.local_enabled = False
        s.auth.sso.oidc = []
        s.auth.sso.saml = []
        init_connectors()
    yield
    _connectors.clear()
    _connectors.update(saved)


def _local_state():
    """An auth state the login route will accept, so it reaches the connector."""
    state = MagicMock()
    state.provider_name = "local"
    return state


@pytest.mark.asyncio
class TestLocalRoutesRefuseWhenDisabled:
    async def test_authorize_refuses(self, app, local_disabled):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/v1/auth/local/authorize", json=_AUTHORIZE_BODY)
        assert r.status_code == 400
        assert _NOT_ENABLED in r.text

    async def test_login_refuses_with_400_not_500(self, app, local_disabled):
        """The regression: this answered 500 for a configured state (#2836)."""
        with patch(
            "terrapod.api.routers.auth.consume_auth_state",
            new_callable=AsyncMock,
            return_value=_local_state(),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await c.post("/api/v1/auth/local/login", data=_LOGIN_FORM)
        assert r.status_code != 500, "a deliberate operator choice is not a server error"
        assert r.status_code == 400
        assert _NOT_ENABLED in r.text


@pytest.mark.asyncio
async def test_both_routes_refuse_identically(app, local_disabled):
    """One condition, one answer. The two disagreeing is the defect above."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await c.post("/api/v1/auth/local/authorize", json=_AUTHORIZE_BODY)
        with patch(
            "terrapod.api.routers.auth.consume_auth_state",
            new_callable=AsyncMock,
            return_value=_local_state(),
        ):
            b = await c.post("/api/v1/auth/local/login", data=_LOGIN_FORM)
    assert a.status_code == b.status_code
    assert _NOT_ENABLED in a.text
    assert _NOT_ENABLED in b.text
