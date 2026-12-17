"""The inbound OIDC token exchange (#2782).

The one path where a caller authenticates with a credential this deployment did not issue,
so the properties tested here are the ones that make it safe to leave unauthenticated.
"""

import base64
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.config import TrustedIssuerConfig, settings
from terrapod.db.models import OIDCTrustPolicy
from terrapod.services.oidc_exchange_service import (
    ExchangeRefused,
    _declared_issuer_for,
    _unverified_issuer,
    exchange,
)

GH = "https://token.actions.githubusercontent.com"
AUD = "https://tp.example"


def _jwt(payload: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(payload)}.signature"


def _declared(**extra):
    issuers = {"gh": TrustedIssuerConfig(issuer_url=GH, audience=AUD)}
    issuers.update(extra)
    return patch.object(settings.oidc_trust, "issuers", issuers)


def _policy(**kw):
    kw.setdefault("id", uuid.uuid4())
    kw.setdefault("name", "gh-publish")
    kw.setdefault("issuer", "gh")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("pinned_roles", ["publisher"])
    kw.setdefault("enabled", True)
    return OIDCTrustPolicy(**kw)


def _db(policies=()):
    db = AsyncMock()
    res = MagicMock()
    res.scalars.return_value.all.return_value = list(policies)
    db.execute.return_value = res
    db.add = MagicMock()
    return db


def _verifier(claims=None, raises=None):
    """A stand-in for the real connector, so the whole DECISION is driven without a live
    issuer — which is the half reading cannot check."""
    v = MagicMock()
    if raises is not None:
        v.verify_token = AsyncMock(side_effect=raises)
    else:
        v.verify_token = AsyncMock(return_value=claims or {})
    return lambda name, cfg: v


class TestNothingTheCallerSendsSteersTheTrustDecision:
    def test_the_issuer_comes_from_the_token(self):
        assert _unverified_issuer(_jwt({"iss": GH})) == GH

    @pytest.mark.parametrize(
        "bad", ["", "nope", "a.b", "a.b.c.d", "a.!!.c", _jwt({}), _jwt({"iss": ""})]
    )
    def test_an_unreadable_token_is_refused(self, bad):
        with pytest.raises(ExchangeRefused):
            _unverified_issuer(bad)

    def test_a_payload_that_is_not_an_object_is_refused(self):
        enc = base64.urlsafe_b64encode(b"[1,2,3]").rstrip(b"=").decode()
        with pytest.raises(ExchangeRefused, match="not a JSON object"):
            _unverified_issuer(f"x.{enc}.y")

    def test_the_trailing_slash_is_normalised_on_both_sides(self):
        """`https://x/` and `https://x` are two issuers to a naive comparison and one to
        every provider that publishes either."""
        with _declared():
            assert _declared_issuer_for(GH + "/")[0] == "gh"
            assert _declared_issuer_for(GH)[0] == "gh"

    def test_an_undeclared_issuer_is_refused(self):
        with _declared(), pytest.raises(ExchangeRefused, match="no declared issuer"):
            _declared_issuer_for("https://evil.example")


class TestGarbageCostsNothing:
    """Selecting the trust root must be free, or an unauthenticated caller can make this
    deployment fetch a URL or query Postgres by sending nonsense."""

    async def test_a_malformed_token_touches_neither_the_db_nor_a_verifier(self):
        db = _db()
        called = []
        with _declared():
            with pytest.raises(ExchangeRefused):
                await exchange(db, "not-a-jwt", verifier_factory=lambda *a: called.append(a))
        db.execute.assert_not_awaited()
        assert called == []

    async def test_an_undeclared_issuer_touches_neither(self):
        db = _db()
        called = []
        with _declared():
            with pytest.raises(ExchangeRefused):
                await exchange(
                    db,
                    _jwt({"iss": "https://evil.example"}),
                    verifier_factory=lambda *a: called.append(a),
                )
        db.execute.assert_not_awaited()
        assert called == []


class TestVerification:
    async def test_a_failed_verification_is_refused(self):
        db = _db([_policy()])
        with _declared():
            with pytest.raises(ExchangeRefused, match="verification failed"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    verifier_factory=_verifier(raises=ValueError("bad signature")),
                )
        # and no policy was even consulted
        db.execute.assert_not_awaited()

    async def test_the_declared_audience_is_what_is_demanded(self):
        """Not the token's own `aud`, and not a client registration — the audience this
        deployment chose for that issuer."""
        db = _db([_policy()])
        v = MagicMock()
        v.verify_token = AsyncMock(return_value={"iss": GH, "sub": "s", "repository_id": "123"})
        with _declared():
            await exchange(db, _jwt({"iss": GH}), verifier_factory=lambda n, c: v)
        assert v.verify_token.await_args.kwargs["audience"] == AUD

    async def test_a_verified_token_with_no_subject_is_refused(self):
        db = _db([_policy()])
        with _declared():
            with pytest.raises(ExchangeRefused, match="no usable `sub`"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    verifier_factory=_verifier({"iss": GH, "repository_id": "123"}),
                )


class TestThePolicyMatch:
    async def test_a_matching_policy_mints_a_detached_token(self):
        db = _db([_policy()])
        with _declared():
            out = await exchange(
                db,
                _jwt({"iss": GH}),
                verifier_factory=_verifier({"iss": GH, "sub": "repo:o/n", "repository_id": "123"}),
            )
        tok = out["token"]
        assert tok.kind == "service_detached"
        assert tok.bound_to is None, "an exchanged token must own nothing, or it can rotate itself"
        assert tok.pinned_roles == ["publisher"]
        assert tok.identity_subject == "repo:o/n"
        assert tok.identity_provider == "oidc-trust:gh"
        assert out["raw"]

    async def test_a_non_matching_policy_is_refused(self):
        db = _db([_policy(conditions={"repository_id": "999"})])
        with _declared():
            with pytest.raises(ExchangeRefused, match="no enabled policy matches"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )

    async def test_every_condition_must_hold(self):
        """AND, not OR: a policy naming two conditions must not match a token satisfying
        one. This is the inversion from login claim mapping."""
        db = _db([_policy(conditions={"repository_id": "123", "ref": "refs/heads/main"})])
        with _declared():
            with pytest.raises(ExchangeRefused, match="no enabled policy matches"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )

    async def test_matching_policies_union_their_roles(self):
        """Each policy is an independent grant the operator wrote, so a subject
        satisfying two legitimately holds both — the way two role assignments union.
        First-match-wins would make the answer depend on row order."""
        db = _db(
            [
                _policy(name="a", pinned_roles=["publisher"]),
                _policy(name="b", pinned_roles=["planner", "publisher"]),
            ]
        )
        with _declared():
            out = await exchange(
                db,
                _jwt({"iss": GH}),
                verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
            )
        assert out["roles"] == ["planner", "publisher"]
        assert [p.name for p in out["policies"]] == ["a", "b"]

    async def test_a_policy_pinning_nothing_is_refused_rather_than_minting(self):
        """Unreachable through the API — the write boundary refuses an empty pin — so a
        row here was written around it. Refusing beats minting a token that can do
        nothing and looks like it should."""
        db = _db([_policy(pinned_roles=[])])
        with _declared():
            with pytest.raises(ExchangeRefused, match="pin no roles"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )

    async def test_the_query_is_scoped_to_the_issuer_and_to_enabled(self):
        """A policy under a DIFFERENT issuer must not be reachable with this issuer's
        token, and `enabled: false` is the reversible half of a revocation."""
        db = _db([_policy()])
        with _declared():
            await exchange(
                db,
                _jwt({"iss": GH}),
                verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
            )
        clause = str(db.execute.await_args.args[0].whereclause)
        assert "oidc_trust_policies.issuer" in clause
        assert "enabled" in clause
