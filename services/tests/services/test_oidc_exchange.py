"""The inbound OIDC token exchange (#2782).

The one path where a caller authenticates with a credential this deployment did not issue,
so the properties tested here are the ones that make it safe to leave unauthenticated.
"""

import base64
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.auth.api_tokens import effective_service_token_cap_hours
from terrapod.config import TrustedIssuerConfig, settings
from terrapod.db.models import OIDCGrant
from terrapod.services.oidc_exchange_service import (
    DEFAULT_TOKEN_TTL_SECONDS,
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


def _grant(**kw):
    kw.setdefault("id", uuid.uuid4())
    kw.setdefault("name", "gh-publish")
    kw.setdefault("issuer", "gh")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("roles", ["publisher"])
    kw.setdefault("enabled", True)
    return OIDCGrant(**kw)


#: The grant every fixture writes and every exchange names. A constant rather than a
#: literal per call, so a test that means "name the wrong grant" has to say so.
GRANT = "gh-publish"


def _db(grants=()):
    """A fake whose query answers ONE row, as `_assumed_grant`'s does.

    The name/issuer/enabled filtering is SQL, so the fake models only whether the query
    found a row: `_db([_grant()])` is "that grant exists and is yours", `_db([])` is "no
    such enabled grant for this issuer". The conditions check is Python and is genuinely
    exercised either way.
    """
    db = AsyncMock()
    res = MagicMock()
    rows = list(grants)
    res.scalar_one_or_none.return_value = rows[0] if rows else None
    res.scalars.return_value.all.return_value = rows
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
                await exchange(
                    db, "not-a-jwt", grant=GRANT, verifier_factory=lambda *a: called.append(a)
                )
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
                    grant=GRANT,
                    verifier_factory=lambda *a: called.append(a),
                )
        db.execute.assert_not_awaited()
        assert called == []


class TestVerification:
    async def test_a_failed_verification_is_refused(self):
        db = _db([_grant()])
        with _declared():
            with pytest.raises(ExchangeRefused, match="verification failed"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    grant=GRANT,
                    verifier_factory=_verifier(raises=ValueError("bad signature")),
                )
        # and no policy was even consulted
        db.execute.assert_not_awaited()

    async def test_the_declared_audience_is_what_is_demanded(self):
        """Not the token's own `aud`, and not a client registration — the audience this
        deployment chose for that issuer."""
        db = _db([_grant()])
        v = MagicMock()
        v.verify_token = AsyncMock(return_value={"iss": GH, "sub": "s", "repository_id": "123"})
        with _declared():
            await exchange(db, _jwt({"iss": GH}), grant=GRANT, verifier_factory=lambda n, c: v)
        assert v.verify_token.await_args.kwargs["audience"] == AUD

    async def test_a_verified_token_with_no_subject_is_refused(self):
        db = _db([_grant()])
        with _declared():
            with pytest.raises(ExchangeRefused, match="no usable `sub`"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    grant=GRANT,
                    verifier_factory=_verifier({"iss": GH, "repository_id": "123"}),
                )


class TestTheAssumedGrant:
    async def test_the_named_grant_mints_a_detached_token(self):
        db = _db([_grant()])
        with _declared():
            out = await exchange(
                db,
                _jwt({"iss": GH}),
                grant=GRANT,
                verifier_factory=_verifier({"iss": GH, "sub": "repo:o/n", "repository_id": "123"}),
            )
        tok = out["token"]
        assert tok.kind == "service_detached"
        assert tok.bound_to is None, "an exchanged token must own nothing, or it can rotate itself"
        # `pinned_roles`, not `roles`: the GRANT confers `roles`, and the minted token
        # stores them in `api_tokens.pinned_roles` -- a different column, shipped since
        # #495, whose own rename is a separate expand/contract arc. The two names
        # differing here is deliberate until that lands.
        assert tok.pinned_roles == ["publisher"]
        assert tok.identity_subject == "repo:o/n"
        assert tok.identity_provider == "oidc-trust:gh"
        assert out["grant"].name == GRANT
        assert out["raw"]

    async def test_a_grant_whose_conditions_do_not_hold_is_refused(self):
        db = _db([_grant(conditions={"repository_id": "999"})])
        with _declared():
            with pytest.raises(ExchangeRefused, match="does not satisfy the grant"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    grant=GRANT,
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )

    async def test_every_condition_must_hold(self):
        """AND, not OR: a grant naming two conditions must not match a token satisfying
        one. This is the inversion from login claim mapping."""
        db = _db([_grant(conditions={"repository_id": "123", "ref": "refs/heads/main"})])
        with _declared():
            with pytest.raises(ExchangeRefused, match="does not satisfy the grant"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    grant=GRANT,
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )

    async def test_no_grant_of_that_name_is_refused(self):
        """The query found nothing: no such grant, not for this issuer, or disabled. One
        message for all three -- distinguishing them would enumerate the deployment's
        trust configuration for an unauthenticated caller."""
        db = _db([])
        with _declared():
            with pytest.raises(ExchangeRefused, match="no enabled grant of that name"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    grant="not-a-grant",
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )

    async def test_the_token_carries_ONLY_the_named_grants_roles(self):
        """The regression guard for the union that used to be here.

        Every matching grant's roles were merged, so a subject satisfying two held the
        union -- a set nobody wrote, which widened silently whenever a new grant was
        added that an existing pipeline also happened to satisfy. The caller now names
        one and gets exactly its roles.
        """
        db = _db([_grant(name=GRANT, roles=["publisher"]), _grant(name="b", roles=["admin-ish"])])
        with _declared():
            out = await exchange(
                db,
                _jwt({"iss": GH}),
                grant=GRANT,
                verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
            )
        assert out["roles"] == ["publisher"]
        assert "admin-ish" not in out["roles"]

    async def test_the_query_filters_on_the_grants_NAME(self):
        """Read off the WHERE clause, not the statement.

        `str(select(Model))` renders every column of the table, so asserting the name
        appears in the statement passes with the name filter deleted. The clause renders
        the predicate alone and discriminates exactly.
        """
        db = _db([_grant()])
        with _declared():
            await exchange(
                db,
                _jwt({"iss": GH}),
                grant=GRANT,
                verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
            )
        clause = str(db.execute.await_args.args[0].whereclause)
        assert "oidc_grants.name" in clause, clause
        assert "oidc_grants.issuer" in clause, clause
        assert "oidc_grants.enabled" in clause, clause

    async def test_a_grant_conferring_nothing_is_refused_rather_than_minting(self):
        """Unreachable through the API -- the write boundary refuses an empty role list --
        so a row here was written around it. Refusing beats minting a token that can do
        nothing and looks like it should."""
        db = _db([_grant(roles=[])])
        with _declared():
            with pytest.raises(ExchangeRefused, match="confers no roles"):
                await exchange(
                    db,
                    _jwt({"iss": GH}),
                    grant=GRANT,
                    verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
                )


class TestTheMintedTokensLifetime:
    """Three tiers: the platform's maximum, the grant's, and what the caller asks for."""

    async def _mint(self, grant, duration=None):
        db = _db([grant])
        with _declared():
            return await exchange(
                db,
                _jwt({"iss": GH}),
                grant=GRANT,
                duration=duration,
                verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
            )

    async def test_a_grant_naming_nothing_gets_the_default(self):
        out = await self._mint(_grant())
        assert out["token"].lifespan_seconds == DEFAULT_TOKEN_TTL_SECONDS

    async def test_a_grants_own_default_is_what_the_token_carries(self):
        out = await self._mint(_grant(token_ttl_seconds=900))
        assert out["token"].lifespan_seconds == 900

    async def test_a_caller_may_ask_for_LESS_than_the_grants_default(self):
        """Least privilege in the time dimension: a job that needs five minutes says so."""
        out = await self._mint(_grant(token_ttl_seconds=900), duration=300)
        assert out["token"].lifespan_seconds == 300

    async def test_a_caller_may_ask_for_MORE_than_the_default_but_not_past_the_maximum(self):
        """A default is not a ceiling -- Vault's `token_ttl` vs `token_max_ttl`. Asserted as
        a pair, because testing only the clamped case cannot tell "the maximum bounds it"
        from "the default bounds it", and those differ for every caller asking for more.
        """
        out = await self._mint(_grant(token_ttl_seconds=900), duration=7200)
        assert out["token"].lifespan_seconds == 7200

        out = await self._mint(
            _grant(token_ttl_seconds=900, token_max_ttl_seconds=1800), duration=7200
        )
        assert out["token"].lifespan_seconds == 1800

    async def test_a_grants_maximum_also_bounds_its_own_default(self):
        """A grant whose default exceeds its ceiling is refused at the write boundary, so a
        row like this was written around the API. It resolves to the ceiling rather than
        honouring a default the grant itself forbids.
        """
        out = await self._mint(_grant(token_max_ttl_seconds=1800))
        assert out["token"].lifespan_seconds == 1800

    async def test_a_row_written_around_the_API_is_CLAMPED_rather_than_honoured(self):
        """`token_expires_at` does NOT bound a per-token lifespan by the kind's cap (#2890),
        so this clamp is the only thing between such a row and a token outliving the
        operator's maximum.
        """
        out = await self._mint(_grant(token_max_ttl_seconds=10**9))
        cap = effective_service_token_cap_hours() * 3600
        assert out["token"].lifespan_seconds <= cap

    async def test_the_clamp_follows_the_live_cap_rather_than_a_constant(self):
        db = _db([_grant(token_ttl_seconds=86400)])
        with _declared(), patch.object(settings.auth, "service_token_max_ttl_hours", 1):
            out = await exchange(
                db,
                _jwt({"iss": GH}),
                grant=GRANT,
                verifier_factory=_verifier({"iss": GH, "sub": "s", "repository_id": "123"}),
            )
        assert out["token"].lifespan_seconds == 3600

    async def test_a_requested_duration_above_the_maximum_is_CLAMPED_not_REFUSED(self):
        """A deliberate divergence from AWS, which raises a ValidationError when
        `DurationSeconds` exceeds the role's `MaxSessionDuration`. Every refusal from this
        endpoint is one indistinguishable message, so refusing here would tell an
        unauthenticated caller exactly where the ceiling sits. The caller learns what it
        actually got from the token's expiry instead.
        """
        out = await self._mint(_grant(token_max_ttl_seconds=600), duration=10**6)
        assert out["token"].lifespan_seconds == 600
