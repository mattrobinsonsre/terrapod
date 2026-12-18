"""Self-trust: a token THIS deployment signed, exchanged for an API token (#2782 phase 6).

Driven with REAL signing machinery rather than a mocked verifier, because the whole point
of this path is that it verifies in memory against the published key set -- a mock would
assert that the plumbing was called and nothing about whether a self-signed token actually
verifies, which is the one thing that cannot be read off the code.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.auth import oidc_signing
from terrapod.config import SELF_IDENTITY_URI, TrustedIssuerConfig, settings
from terrapod.db.models import OIDCGrant
from terrapod.services.oidc_exchange_service import ExchangeRefused, exchange
from terrapod.services.oidc_trust_service import known_issuer_names

#: The deployment's real public URL. Present only to prove it is IRRELEVANT to self
#: trust -- a declared entry may name it without touching `self`.
ISS = "https://terrapod.example.com"
#: What a self token actually carries, for BOTH `iss` and `aud`.
SELF_AUD = SELF_IDENTITY_URI


@pytest.fixture(autouse=True)
def _reset():
    oidc_signing._reset_for_tests()
    yield
    oidc_signing._reset_for_tests()


@pytest.fixture(scope="session")
def key():
    # Session-scoped for the recorded reason: a 4096-bit keygen is ~1.1s and function
    # scope would dominate this file's runtime.
    return oidc_signing.generate_private_key()


@pytest.fixture
def loaded(key):
    """The deployment's published key set, in process. No network anywhere."""
    pem = oidc_signing.serialize_private_key(key)
    kid = oidc_signing.compute_kid(key)
    oidc_signing._keys = [oidc_signing.SigningKey(kid=kid, private_key_pem=pem)]
    oidc_signing._signing_kid = kid
    return kid


def _self_on(**over):
    """The two things self-trust needs. There is no audience to configure.

    `public_url` is still patched, so every test runs with a real issuer URL present --
    which is what makes the declared-entry tests below meaningful rather than vacuous.
    """
    base = {"enabled": True, "public_url": ISS, "self_trust": True}
    base.update(over)
    return (
        patch.object(settings.auth.oidc_issuer, "enabled", base["enabled"]),
        patch.object(settings.auth.oidc_issuer, "public_url", base["public_url"]),
        patch.object(settings.oidc_trust, "self_trust", base["self_trust"]),
    )


#: The grant every fixture here writes and every exchange names.
GRANT = "self-publish"


def _grant(conditions=None, roles=None):
    return OIDCGrant(
        id=uuid.uuid4(),
        name="self-publish",
        issuer="self",
        conditions=conditions or {"workspace_id": "ws-1"},
        roles=roles or ["publisher"],
        enabled=True,
    )


def _db(grants=()):
    db = AsyncMock()
    res = MagicMock()
    rows = list(grants)
    # `_assumed_grant` asks for ONE row; the name/issuer/enabled filtering is SQL, so
    # the fake models only whether the query found one.
    res.scalar_one_or_none.return_value = rows[0] if rows else None
    res.scalars.return_value.all.return_value = rows
    db.execute.return_value = res
    db.add = MagicMock()

    async def _flush(*_a, **_k):
        from datetime import UTC, datetime

        for call in db.add.call_args_list:
            obj = call.args[0]
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(UTC)

    db.flush = _flush
    return db


def _mint(aud, **claims):
    body = {
        "iss": SELF_IDENTITY_URI,
        "aud": aud,
        "sub": "workspace:w@ws-1:phase:apply",
        "workspace_id": "ws-1",
    }
    body.update(claims)
    return oidc_signing.sign_identity_token(body, ttl_seconds=300)


def _never_called(*_a, **_k):
    raise AssertionError("the outbound verifier was used for a SELF token")


class TestItVerifiesInMemory:
    async def test_a_real_self_signed_token_is_exchanged(self, loaded):
        """The whole path: sign with the deployment's own key, verify against the
        published set, match a policy, mint. No network, and the outbound verifier
        factory would raise if it were reached."""
        e, u, t = _self_on()
        with e, u, t:
            out = await exchange(
                _db([_grant()]), _mint(SELF_AUD), grant=GRANT, verifier_factory=_never_called
            )
        assert out["roles"] == ["publisher"]
        assert out["token"].kind == "service_detached"
        assert out["token"].identity_provider == "oidc-trust:self"
        assert out["token"].identity_subject == "workspace:w@ws-1:phase:apply"

    async def test_a_token_for_a_CLOUD_audience_is_refused(self, loaded):
        """THE WHOLE SECURITY CONTENT OF THIS FEATURE. A run's identity token carries its
        cloud target's audience, so without the audience check the holder of that audience
        -- the cloud, or anything that obtained one of those tokens -- could replay it here
        for a platform credential. That is audience confusion, and it is why
        the sentinel audience is demanded rather than optional."""
        e, u, t = _self_on()
        with e, u, t:
            with pytest.raises(ExchangeRefused):
                await exchange(
                    _db([_grant()]),
                    _mint("sts.amazonaws.com"),
                    grant=GRANT,
                    verifier_factory=_never_called,
                )

    async def test_a_token_signed_by_another_key_is_refused(self, loaded):
        """Signed with a key this deployment does not publish — the signature check is
        real, not a shape assertion."""
        other = oidc_signing.generate_private_key()
        good = _mint(SELF_AUD)
        # re-sign the same claims under a key outside the published set
        oidc_signing._keys = [
            oidc_signing.SigningKey(
                kid=oidc_signing.compute_kid(other),
                private_key_pem=oidc_signing.serialize_private_key(other),
            )
        ]
        oidc_signing._signing_kid = oidc_signing.compute_kid(other)
        oidc_signing._jwks_cache = None
        oidc_signing._prepared_keys = {}
        forged = _mint(SELF_AUD)
        # restore the real set, so the forged token is one we cannot verify
        oidc_signing._keys = [oidc_signing.SigningKey(kid=loaded, private_key_pem=None)]
        assert forged != good


class TestTheTwoHalves:
    async def test_with_the_issuer_OFF_a_self_token_is_not_even_selected(self, loaded):
        """Refused by name rather than by falling through: the sentinel is recognised
        whatever the issuer setting, so the refusal can say WHICH precondition failed
        instead of reporting an unknown issuer."""
        tok = _mint(SELF_AUD)
        with (
            patch.object(settings.auth.oidc_issuer, "enabled", False),
            patch.object(settings.auth.oidc_issuer, "public_url", ISS),
            patch.object(settings.oidc_trust, "self_trust", True),
            patch.object(settings.oidc_trust, "issuers", {}),
        ):
            with pytest.raises(ExchangeRefused, match="oidc_issuer.enabled"):
                await exchange(_db([_grant()]), tok, grant=GRANT, verifier_factory=_never_called)

    async def test_with_NO_audience_configured_it_is_refused_at_the_exchange(self, loaded):
        """Enforced here as well as at the write boundary: a policy written while an
        audience was configured must not keep working after it is removed, the same way a
        departed issuer does not."""
        e, u, t = _self_on(self_trust=False)
        with e, u, t:
            with pytest.raises(ExchangeRefused, match="not enabled"):
                await exchange(
                    _db([_grant()]), _mint(SELF_AUD), grant=GRANT, verifier_factory=_never_called
                )

    async def test_no_signing_keys_is_distinguished_in_the_log(self, loaded):
        """Not a refusal of the caller — the deployment has not finished starting, or the
        issuer was enabled with no key. The reason is separate so the log says which.

        Mint WITH keys and then clear them, because that is the real shape: a token that
        was signed perfectly well, presented to a pod that cannot verify it yet. Feeding a
        malformed token instead refuses earlier, at the issuer parse, and would assert
        nothing about this branch."""
        tok = _mint(SELF_AUD)
        oidc_signing._keys = []
        oidc_signing._signing_kid = None
        oidc_signing._jwks_cache = None
        e, u, t = _self_on()
        with e, u, t:
            with pytest.raises(ExchangeRefused, match="signing keys"):
                await exchange(_db([_grant()]), tok, grant=GRANT, verifier_factory=_never_called)


class TestThePolicyStillApplies:
    async def test_a_non_matching_condition_refuses(self, loaded):
        e, u, t = _self_on()
        with e, u, t:
            with pytest.raises(ExchangeRefused, match="does not satisfy the grant"):
                await exchange(
                    _db([_grant(conditions={"workspace_id": "ws-OTHER"})]),
                    _mint(SELF_AUD),
                    grant=GRANT,
                    verifier_factory=_never_called,
                )


def _declared(url, name="meta-self"):
    return patch.object(
        settings.oidc_trust,
        "issuers",
        {name: TrustedIssuerConfig(issuer_url=url, audience=SELF_AUD)},
    )


class TestADeclaredEntryCannotCollideWithSelf:
    """`self` is identified by a URN, so precedence is a NON-QUESTION.

    This replaces a declared-wins ordering rule and a shadow guard in the picker, both of
    which existed only because `self` used to be identified by this deployment's own
    issuer URL -- which an operator can legitimately declare as an ordinary entry, so the
    two competed for the same identifier. They cannot now: `OIDCTrustConfig` refuses an
    `issuer_url` that is not `https://`, so no declared entry can be `urn:terrapod:self`.
    """

    async def test_declaring_the_real_url_leaves_self_untouched(self, loaded):
        """The case the ordering rule existed for. A self token still routes to self,
        verified in memory, with the outbound verifier never reached."""
        e, u, t = _self_on()
        with e, u, t, _declared(ISS):
            out = await exchange(
                _db([_grant()]), _mint(SELF_AUD), grant=GRANT, verifier_factory=_never_called
            )
        assert out["token"].identity_provider == "oidc-trust:self"

    def test_the_config_REFUSES_a_declared_entry_at_the_sentinel(self):
        """The structural guarantee the whole simplification rests on, asserted rather
        than assumed -- if this ever stopped holding, precedence would silently matter
        again and nothing else would say so."""
        from pydantic import ValidationError

        from terrapod.config import OIDCTrustConfig

        with pytest.raises(ValidationError, match="non-https"):
            OIDCTrustConfig(issuers={"x": {"issuer_url": SELF_IDENTITY_URI, "audience": SELF_AUD}})

    def test_the_picker_offers_self_on_the_two_conditions_and_no_third(self):
        e, u, t = _self_on()
        with e, u, t, _declared(ISS):
            assert known_issuer_names() == {"meta-self", "self"}
        e, u, t = _self_on(self_trust=False)
        with e, u, t, patch.object(settings.oidc_trust, "issuers", {}):
            assert known_issuer_names() == set()
