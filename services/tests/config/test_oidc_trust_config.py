"""`oidc_trust.issuers` — the inbound federation trust root (#2782).

Adding an issuer here is adding a ROOT OF TRUST, so every one of these refusals is a
security property rather than input tidiness. Copied from `storage.locations`'s shape
deliberately, including the collision refusal that precedent carries.
"""

import pytest
from pydantic import ValidationError

from terrapod.config import SELF_TRUSTED_ISSUER, OIDCTrustConfig

GH = "https://token.actions.githubusercontent.com"


def _cfg(**issuers):
    return OIDCTrustConfig(issuers=issuers)


class TestEmptyByDefault:
    def test_nothing_is_trusted_until_declared(self):
        """The security property, not a convenience: the feature is inert on upgrade and
        the exchange refuses flatly until an operator opts in."""
        assert OIDCTrustConfig().issuers == {}


class TestTheReservedSelfName:
    def test_self_cannot_be_declared(self):
        """Terrapod's own issuer is trusted implicitly and verified IN PROCESS. An
        operator entry would be a second producer of the same trust root — and a
        fetch-based one, which cannot work: a pod cannot reach its own issuer URL."""
        with pytest.raises(ValidationError, match="reserved"):
            _cfg(**{SELF_TRUSTED_ISSUER: {"issuer_url": GH, "audience": "a"}})

    def test_the_reserved_name_is_literally_self(self):
        assert SELF_TRUSTED_ISSUER == "self"


class TestNameGrammar:
    @pytest.mark.parametrize("name", ["UPPER", "has space", "under_score", "x" * 33, ""])
    def test_a_malformed_name_is_refused(self, name):
        with pytest.raises(ValidationError, match="invalid issuer name|issuer name"):
            _cfg(**{name: {"issuer_url": GH, "audience": "a"}})

    @pytest.mark.parametrize("name", ["gh", "github-actions", "a" * 32, "x1"])
    def test_a_well_formed_name_is_accepted(self, name):
        assert name in _cfg(**{name: {"issuer_url": GH, "audience": "a"}}).issuers


class TestIssuerUrl:
    def test_a_non_https_issuer_is_refused(self):
        """An `http://` issuer is one whose JWKS can be substituted in transit, which
        defeats the signature check entirely — so this is not a style rule."""
        with pytest.raises(ValidationError, match="non-https"):
            _cfg(gh={"issuer_url": "http://idp.example.com", "audience": "a"})

    def test_a_scheme_less_issuer_is_refused(self):
        with pytest.raises(ValidationError, match="non-https"):
            _cfg(gh={"issuer_url": "idp.example.com", "audience": "a"})


class TestAudience:
    def test_an_empty_audience_is_refused(self):
        """An absent audience accepts a token minted for any relying party — the issuer
        would vouch for the identity, and nothing would say the token was meant for us."""
        with pytest.raises(ValidationError, match="no audience"):
            _cfg(gh={"issuer_url": GH, "audience": ""})


class TestCollision:
    def test_two_names_for_one_issuer_are_refused(self):
        """Two names for one root of trust is an ambiguity: a policy referencing either
        works, so removing one looks like withdrawing trust while changing nothing."""
        with pytest.raises(ValidationError, match="same issuer"):
            _cfg(
                gh={"issuer_url": GH, "audience": "a"},
                gh2={"issuer_url": GH, "audience": "b"},
            )

    def test_a_trailing_slash_does_not_evade_the_collision_check(self):
        """The near-miss this project has already paid for once — see
        `warn_about_issuer_url_cosmetics`, which exists because a trailing slash bit
        someone. A collision check that compares raw strings is one slash from useless."""
        with pytest.raises(ValidationError, match="same issuer"):
            _cfg(
                gh={"issuer_url": GH, "audience": "a"},
                gh2={"issuer_url": GH + "/", "audience": "b"},
            )

    def test_distinct_issuers_are_accepted(self):
        cfg = _cfg(
            gh={"issuer_url": GH, "audience": "a"},
            gl={"issuer_url": "https://gitlab.example.com", "audience": "b"},
        )
        assert set(cfg.issuers) == {"gh", "gl"}
