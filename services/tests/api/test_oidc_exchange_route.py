"""The exchange route (#2782) — the properties that make it safe unauthenticated.

The service-level tests cover the decision. These cover what a CALLER can observe, which
is a different question: an exchange endpoint that distinguishes "no such issuer" from "no
matching policy" is an enumeration oracle for the deployment's trust configuration,
reachable by anyone who can reach the API.
"""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.config import TrustedIssuerConfig, settings
from terrapod.db.models import OIDCGrant
from terrapod.db.session import get_db

_BASE = "http://test"
_EX = "/api/v1/auth/oidc-exchange"
GH = "https://token.actions.githubusercontent.com"
AUD = "https://tp.example"


def _jwt(payload: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(payload)}.signature"


def _declared():
    return patch.object(
        settings.oidc_trust,
        "issuers",
        {"gh": TrustedIssuerConfig(issuer_url=GH, audience=AUD)},
    )


def _grant(**kw):
    kw.setdefault("id", uuid.uuid4())
    kw.setdefault("name", "gh-publish")
    kw.setdefault("issuer", "gh")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("roles", ["publisher"])
    kw.setdefault("enabled", True)
    return OIDCGrant(**kw)


def _db(policies=()):
    db = AsyncMock()
    res = MagicMock()
    rows = list(policies)
    # `_assumed_grant` asks for ONE row, so the fake answers that shape; the
    # name/issuer/enabled filtering is SQL and the conditions check is Python.
    res.scalar_one_or_none.return_value = rows[0] if rows else None
    res.scalars.return_value.all.return_value = rows
    db.execute.return_value = res
    db.add = MagicMock()

    # `created_at` is a column DEFAULT, so it is populated by the flush rather than by the
    # constructor -- and `token_expires_at` reads it as the expiry basis. Production is
    # fine (`create_api_token` flushes); a mock that does not simulate it hands the route a
    # None basis and fails with a TypeError about `NoneType + timedelta`, which reads as a
    # defect in the route rather than an absence in the fixture.
    async def _flush(*_a, **_k):
        for call in db.add.call_args_list:
            obj = call.args[0]
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(UTC)

    db.flush = _flush
    return db


async def _client(db):
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app), base_url=_BASE)


def _patched_verifier(claims=None, raises=None):
    v = MagicMock()
    v.verify_token = (
        AsyncMock(side_effect=raises)
        if raises is not None
        else AsyncMock(return_value=claims or {})
    )
    return patch("terrapod.api.routers.oidc_exchange._verifier_factory", lambda name, cfg: v)


class TestItNeedsNoCredential:
    async def test_no_authorization_header_is_required(self):
        """The whole point: the caller has no Terrapod credential yet. A 401 naming the
        presented token is the refusal — never a 401 asking for authentication."""
        c = await _client(_db([_grant()]))
        with _declared(), _patched_verifier({"iss": GH, "sub": "repo:o/n", "repository_id": "123"}):
            async with c:
                r = await c.post(
                    _EX,
                    json={
                        "data": {"attributes": {"token": _jwt({"iss": GH}), "grant": "gh-publish"}}
                    },
                )
        assert r.status_code == 200
        attrs = r.json()["data"]["attributes"]
        assert attrs["token"], "the raw token is returned once"
        assert attrs["roles"] == ["publisher"]
        assert attrs["grant"] == "gh-publish"


class TestEveryRefusalIsTheSameMessage:
    """If these differ, the endpoint enumerates the deployment's trust configuration."""

    @pytest.mark.parametrize(
        "token,claims,raises,label",
        [
            ("not-a-jwt", None, None, "malformed"),
            (None, None, None, "undeclared issuer"),
            (None, None, ValueError("bad signature"), "verification failed"),
            (None, {"iss": GH, "sub": "s", "repository_id": "999"}, None, "no matching policy"),
            (None, {"iss": GH, "repository_id": "123"}, None, "no subject"),
        ],
    )
    async def test_the_body_is_identical(self, token, claims, raises, label):
        tok = token or _jwt({"iss": "https://evil.example" if label == "undeclared issuer" else GH})
        c = await _client(_db([_grant()]))
        with _declared(), _patched_verifier(claims, raises):
            async with c:
                r = await c.post(
                    _EX, json={"data": {"attributes": {"token": tok, "grant": "gh-publish"}}}
                )
        assert r.status_code == 401, label
        assert r.json()["detail"] == "The presented token was not accepted", label

    async def test_a_missing_token_field_is_the_one_distinguishable_refusal(self):
        """It describes the REQUEST's shape, not the deployment's trust configuration, so
        it leaks nothing — and a client that sent the wrong body otherwise cannot tell."""
        c = await _client(_db())
        with _declared():
            async with c:
                r = await c.post(_EX, json={"data": {"attributes": {}}})
        assert r.status_code == 422
        assert "token" in r.json()["detail"]


class TestItIsServedOnBothPrefixes:
    async def test_the_deprecated_alias_serves_it_too(self):
        """Mounted through `include_terrapod`; mounting at the prefix directly would
        silently drop the alias, which is a removal for a lagging client."""
        c = await _client(_db([_grant()]))
        with _declared(), _patched_verifier({"iss": GH, "sub": "s", "repository_id": "123"}):
            async with c:
                r = await c.post(
                    "/api/terrapod/v1/auth/oidc-exchange",
                    json={
                        "data": {"attributes": {"token": _jwt({"iss": GH}), "grant": "gh-publish"}}
                    },
                )
        assert r.status_code == 200


class TestTheRequestedDuration:
    """`duration-seconds` is optional, and the route's job is to refuse a non-integer
    before the service sees it. The CLAMPING is the service's and is tested there; what is
    asserted here is that the parameter reaches it at all, which is the half a service-level
    test cannot see -- an optional parameter makes the bypass the default, so a route that
    silently drops it passes every existing test.
    """

    async def _post(self, attrs):
        c = await _client(_db([_grant()]))
        with _declared(), _patched_verifier({"iss": GH, "sub": "repo:o/n", "repository_id": "123"}):
            async with c:
                return await c.post(_EX, json={"data": {"attributes": attrs}})

    async def test_omitting_it_is_accepted(self):
        r = await self._post({"token": _jwt({"iss": GH}), "grant": "gh-publish"})
        assert r.status_code == 200, r.text

    async def test_a_duration_REACHES_the_service_rather_than_being_dropped(self):
        """Read off the REPORTED EXPIRY, not merely that one exists.

        The first version of this asserted `expires-at` was truthy, which is true whether
        or not the duration is passed on -- so it survived a mutation replacing
        `duration=duration` with `duration=None`, which is the entire defect it exists to
        catch. An optional parameter makes the bypass the default, so only a value read
        back out distinguishes "threaded" from "parsed and discarded".
        """
        short = await self._post(
            {"token": _jwt({"iss": GH}), "grant": "gh-publish", "duration-seconds": 300}
        )
        default = await self._post({"token": _jwt({"iss": GH}), "grant": "gh-publish"})
        assert short.status_code == 200, short.text
        assert default.status_code == 200, default.text

        def _ttl(resp):
            attrs = resp.json()["data"]["attributes"]
            return datetime.fromisoformat(attrs["expires-at"].replace("Z", "+00:00"))

        # 300s against the one-hour default: the gap is what proves it was honoured.
        assert _ttl(short) < _ttl(default), (
            f"a 300s request expired at {_ttl(short)} and the default at {_ttl(default)} -- "
            "the requested duration is being parsed and then discarded"
        )
        assert (_ttl(default) - _ttl(short)) > timedelta(minutes=45)

    @pytest.mark.parametrize("bad", ["300", 1.5, True, [], {}])
    async def test_a_non_integer_is_refused_by_the_ROUTE(self, bad):
        """A bool is refused explicitly although it is an int in Python: `true` is a
        plausible accident in a numeric field, and `True == 1` would make it a one-second
        lifetime rather than an error.
        """
        r = await self._post(
            {"token": _jwt({"iss": GH}), "grant": "gh-publish", "duration-seconds": bad}
        )
        assert r.status_code == 422, r.text
        assert "duration-seconds" in r.text

    async def test_an_explicit_null_is_treated_as_absent(self):
        """A client that always sends the key, with null when it has no preference, must
        not be refused -- the same tolerance the grant attributes have."""
        r = await self._post(
            {"token": _jwt({"iss": GH}), "grant": "gh-publish", "duration-seconds": None}
        )
        assert r.status_code == 200, r.text
