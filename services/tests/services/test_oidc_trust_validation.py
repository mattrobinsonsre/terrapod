"""Write-boundary validation for OIDC trust policies (#2782).

Every refusal is enforced TWICE — here and again at the exchange — because
`allowed_repositories` was checked where input was accepted and unchecked where the
credential was used, which is the same shape of hole.

Each test DECLARES an issuer first. The issuer check fires before the others, so a case
that does not clear it is refused for the wrong reason and proves nothing about the clause
it was written for.
"""

from unittest.mock import patch

import pytest

from terrapod.config import TrustedIssuerConfig, settings
from terrapod.services.oidc_trust_service import (
    SELF_DISCRIMINATING_CLAIMS,
    TrustPolicyInvalid,
    known_issuer_names,
    validate_policy,
)

GH_URL = "https://token.actions.githubusercontent.com"
ROLES = {"publisher", "planner", "admin", "audit"}


def _declared(**extra):
    """An `oidc_trust.issuers` map with `gh` declared."""
    issuers = {"gh": TrustedIssuerConfig(issuer_url=GH_URL, audience="https://tp.example")}
    issuers.update(extra)
    return patch.object(settings.oidc_trust, "issuers", issuers)


def _ok(**kw):
    kw.setdefault("issuer", "gh")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("pinned_roles", ["publisher"])
    kw.setdefault("known_roles", ROLES)
    return kw


class TestTheIssuerMustBeDeclared:
    def test_an_undeclared_issuer_is_refused(self):
        with _declared(), pytest.raises(TrustPolicyInvalid, match="not a declared issuer"):
            validate_policy(**_ok(issuer="gitlab"))

    def test_a_declared_issuer_is_accepted(self):
        with _declared():
            validate_policy(**_ok())

    def test_the_message_names_what_is_known(self):
        """An operator who mistypes an issuer should not have to go and read the chart."""
        with _declared():
            with pytest.raises(TrustPolicyInvalid, match="gh"):
                validate_policy(**_ok(issuer="ghh"))


class TestSelf:
    def test_self_is_refused_when_the_deployment_publishes_no_issuer(self):
        """A grant with no subject: with the issuer off there are no self-signed tokens
        for anything to present."""
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", False):
            with pytest.raises(TrustPolicyInvalid, match="auth.oidc_issuer.enabled"):
                validate_policy(**_ok(issuer="self", conditions={"workspace_id": "w"}))

    def test_self_is_available_once_the_issuer_is_published(self):
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", True):
            assert "self" in known_issuer_names()
            validate_policy(**_ok(issuer="self", conditions={"workspace_id": "w"}))

    def test_a_self_policy_must_discriminate_between_runs(self):
        """`terrapod_organization` is the literal constant `default` in a
        single-organization deployment, so conditioning only on it matches EVERY
        workspace while technically having a condition — the weak-policy shape."""
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", True):
            with pytest.raises(TrustPolicyInvalid, match="discriminates between runs"):
                validate_policy(
                    **_ok(issuer="self", conditions={"terrapod_organization": "default"})
                )

    def test_organization_is_not_in_the_discriminating_set(self):
        assert "terrapod_organization" not in SELF_DISCRIMINATING_CLAIMS

    @pytest.mark.parametrize("claim", ["workspace_id", "agent_pool_id", "sub"])
    def test_a_discriminating_claim_satisfies_it(self, claim):
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", True):
            validate_policy(**_ok(issuer="self", conditions={claim: "x"}))


class TestConditions:
    def test_no_conditions_is_refused(self):
        """'Trust every identity this issuer will mint', written as an empty map."""
        with _declared(), pytest.raises(TrustPolicyInvalid, match="at least one is required"):
            validate_policy(**_ok(conditions={}))

    def test_an_empty_value_is_refused(self):
        """Matching is exact equality, so there is no value meaning 'any' — and an empty
        string looks like one."""
        with _declared(), pytest.raises(TrustPolicyInvalid, match="non-empty string"):
            validate_policy(**_ok(conditions={"repository_id": ""}))

    def test_a_non_string_value_is_refused(self):
        with _declared(), pytest.raises(TrustPolicyInvalid, match="non-empty string"):
            validate_policy(**_ok(conditions={"repository_id": 123}))


class TestPinnedRoles:
    def test_no_roles_is_refused(self):
        with _declared(), pytest.raises(TrustPolicyInvalid, match="at least one is required"):
            validate_policy(**_ok(pinned_roles=[]))

    @pytest.mark.parametrize("role", ["admin", "audit"])
    def test_a_platform_role_cannot_be_granted_by_federation(self, role):
        """A pipeline that can administer the platform can rewrite the trust that granted
        it — a loop no condition can close."""
        with _declared(), pytest.raises(TrustPolicyInvalid, match="platform role"):
            validate_policy(**_ok(pinned_roles=[role]))

    def test_an_unknown_role_is_refused(self):
        with _declared(), pytest.raises(TrustPolicyInvalid, match="unknown role"):
            validate_policy(**_ok(pinned_roles=["nope"]))
