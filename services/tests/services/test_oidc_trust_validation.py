"""Write-boundary validation for OIDC trust policies (#2782).

Every refusal is enforced TWICE — here and again at the exchange — because
`allowed_repositories` was checked where input was accepted and unchecked where the
credential was used, which is the same shape of hole.

Each test DECLARES an issuer first. The issuer check fires before the others, so a case
that does not clear it is refused for the wrong reason and proves nothing about the clause
it was written for.
"""

import contextlib
from unittest.mock import patch

import pytest

from terrapod.auth.builtin_roles import BUILTIN_ROLES
from terrapod.config import TrustedIssuerConfig, settings
from terrapod.services.oidc_trust_service import (
    SELF_DISCRIMINATING_CLAIMS,
    GrantInvalid,
    known_issuer_names,
    validate_grant,
)

GH_URL = "https://token.actions.githubusercontent.com"
SELF_AUD = "https://tp.example/self"
# The roles a grant may name: the custom ones PLUS the built-ins, which is what the
# router's `_known_roles` now returns. It unions `BUILTIN_ROLES` because the built-ins
# have no row in the roles table, so a table-only query refused `admin` as "unknown"
# even after the explicit platform-role refusal was lifted -- both halves had to move.
ROLES = {"publisher", "deployer"} | set(BUILTIN_ROLES)


def _declared(**extra):
    """An `oidc_trust.issuers` map with `gh` declared."""
    issuers = {"gh": TrustedIssuerConfig(issuer_url=GH_URL, audience="https://tp.example")}
    issuers.update(extra)
    return patch.object(settings.oidc_trust, "issuers", issuers)


@contextlib.contextmanager
def _self_available():
    """Both halves self-trust needs, so a test about something ELSE does not have to know
    there are two. Neither implies the other: the issuer must be published (or there are
    no self tokens) AND an audience must be declared (or a token minted for a cloud could
    be replayed here)."""
    with (
        patch.object(settings.auth.oidc_issuer, "enabled", True),
        patch.object(settings.oidc_trust, "self_trust", True),
    ):
        yield


def _ok(**kw):
    kw.setdefault("issuer", "gh")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("roles", ["publisher"])
    kw.setdefault("known_roles", ROLES)
    return kw


class TestTheIssuerMustBeDeclared:
    def test_an_undeclared_issuer_is_refused(self):
        with _declared(), pytest.raises(GrantInvalid, match="not a declared issuer"):
            validate_grant(**_ok(issuer="gitlab"))

    def test_a_declared_issuer_is_accepted(self):
        with _declared():
            validate_grant(**_ok())

    def test_the_message_names_what_is_known(self):
        """An operator who mistypes an issuer should not have to go and read the chart."""
        with _declared():
            with pytest.raises(GrantInvalid, match="gh"):
                validate_grant(**_ok(issuer="ghh"))


class TestSelf:
    def test_self_is_refused_when_the_deployment_publishes_no_issuer(self):
        """A grant with no subject: with the issuer off there are no self-signed tokens
        for anything to present."""
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", False):
            with pytest.raises(GrantInvalid, match="auth.oidc_issuer.enabled"):
                validate_grant(**_ok(issuer="self", conditions={"workspace_id": "w"}))

    def test_self_is_available_once_the_issuer_is_published(self):
        with _declared(), _self_available():
            assert "self" in known_issuer_names()
            validate_grant(**_ok(issuer="self", conditions={"workspace_id": "w"}))

    def test_self_also_requires_the_operator_to_switch_it_on(self):
        """Trusting tokens this deployment signs is a trust root, so it is the operator's
        to turn on. The audience is the fixed sentinel, so what is being decided here is
        whether self-trust happens at all -- the only question that was ever theirs."""
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", True):
            with patch.object(settings.oidc_trust, "self_trust", False):
                assert "self" not in known_issuer_names()
                with pytest.raises(GrantInvalid, match="self_trust"):
                    validate_grant(**_ok(issuer="self", conditions={"workspace_id": "w"}))

    def test_the_refusal_names_WHICH_half_is_missing(self):
        """Both are required and they fail for different reasons, so one message covering
        both leaves an operator changing the wrong setting."""
        with _declared():
            with (
                patch.object(settings.auth.oidc_issuer, "enabled", False),
                patch.object(settings.oidc_trust, "self_trust", True),
            ):
                with pytest.raises(GrantInvalid, match="oidc_issuer.enabled"):
                    validate_grant(**_ok(issuer="self", conditions={"workspace_id": "w"}))
            with (
                patch.object(settings.auth.oidc_issuer, "enabled", True),
                patch.object(settings.oidc_trust, "self_trust", False),
            ):
                with pytest.raises(GrantInvalid, match="self_trust"):
                    validate_grant(**_ok(issuer="self", conditions={"workspace_id": "w"}))

    def test_a_self_policy_must_discriminate_between_runs(self):
        """`terrapod_organization` is the literal constant `default` in a
        single-organization deployment, so conditioning only on it matches EVERY
        workspace while technically having a condition — the weak-policy shape."""
        with _declared(), _self_available():
            with pytest.raises(GrantInvalid, match="discriminates between runs"):
                validate_grant(
                    **_ok(issuer="self", conditions={"terrapod_organization": "default"})
                )

    def test_organization_is_not_in_the_discriminating_set(self):
        assert "terrapod_organization" not in SELF_DISCRIMINATING_CLAIMS

    @pytest.mark.parametrize("claim", ["workspace_id", "agent_pool_id", "sub"])
    def test_a_discriminating_claim_satisfies_it(self, claim):
        with _declared(), _self_available():
            validate_grant(**_ok(issuer="self", conditions={claim: "x"}))


class TestConditions:
    def test_no_conditions_is_refused(self):
        """'Trust every identity this issuer will mint', written as an empty map."""
        with _declared(), pytest.raises(GrantInvalid, match="at least one is required"):
            validate_grant(**_ok(conditions={}))

    def test_an_empty_value_is_refused(self):
        """Matching is exact equality, so there is no value meaning 'any' — and an empty
        string looks like one."""
        with _declared(), pytest.raises(GrantInvalid, match="non-empty string"):
            validate_grant(**_ok(conditions={"repository_id": ""}))

    def test_a_non_string_value_is_refused(self):
        with _declared(), pytest.raises(GrantInvalid, match="non-empty string"):
            validate_grant(**_ok(conditions={"repository_id": 123}))


class TestPinnedRoles:
    def test_no_roles_is_refused(self):
        with _declared(), pytest.raises(GrantInvalid, match="at least one is required"):
            validate_grant(**_ok(roles=[]))

    @pytest.mark.parametrize("role", ["admin", "audit", "everyone"])
    def test_a_BUILTIN_role_CAN_be_granted_by_federation(self, role):
        """Federating into an administrator role is the ordinary way a pipeline provisions
        the platform it runs on, and is what AWS and Vault both allow.

        This previously REFUSED `admin` and `audit`, reasoning that a pipeline able to
        administer the platform can rewrite the trust that granted it. The loop is real and
        the refusal was the wrong answer to it: an operator who needs an admin pipeline and
        cannot have one puts a static admin token in CI instead, which does not expire, is
        bound to no repository or branch, and leaves no issuer in the audit trail. What
        bounds the loop is the pair this feature already has — only a platform admin may
        write a grant, and the grant's conditions decide which workload may assume it.

        `everyone` was refused by a second mechanism rather than this one: the built-ins
        have no row in the roles table, so a table-only `known_roles` reported all three as
        "unknown". Both halves had to move for any of them to be nameable.
        """
        with _declared():
            validate_grant(**_ok(roles=[role]))

    def test_an_unknown_role_is_refused(self):
        with _declared(), pytest.raises(GrantInvalid, match="unknown role"):
            validate_grant(**_ok(roles=["nope"]))


class TestTheTokenLifetime:
    """Three tiers, each clamped by the one above, and a grant may only ever narrow."""

    def test_omitting_both_is_accepted_and_means_inherit(self):
        with _declared():
            validate_grant(**_ok())
            validate_grant(**_ok(token_ttl_seconds=None, token_max_ttl_seconds=None))

    @pytest.mark.parametrize("field", ["token_ttl_seconds", "token_max_ttl_seconds"])
    @pytest.mark.parametrize("value", [1, 60, 900, 3600, 86400])
    def test_a_sane_value_is_accepted_on_either_field(self, field, value):
        with _declared():
            validate_grant(**_ok(**{field: value}))

    @pytest.mark.parametrize("field", ["token_ttl_seconds", "token_max_ttl_seconds"])
    def test_either_field_above_the_platform_maximum_is_refused(self, field):
        """Both are bounded by the operator's cap, not just the ceiling -- a default above
        it would be a grant promising more than the deployment allows."""
        with _declared(), patch.object(settings.auth, "service_token_max_ttl_hours", 1):
            validate_grant(**_ok(**{field: 3600}))
            with pytest.raises(GrantInvalid, match="deployment maximum of 3600"):
                validate_grant(**_ok(**{field: 3601}))

    def test_the_refusal_names_the_field_that_was_wrong(self):
        """Two numeric fields with one message between them would leave an operator
        guessing which of the pair to change."""
        with _declared(), patch.object(settings.auth, "service_token_max_ttl_hours", 1):
            with pytest.raises(GrantInvalid, match="^token-ttl-seconds:"):
                validate_grant(**_ok(token_ttl_seconds=99999))
            with pytest.raises(GrantInvalid, match="^token-max-ttl-seconds:"):
                validate_grant(**_ok(token_max_ttl_seconds=99999))

    def test_a_default_above_the_grants_own_ceiling_is_refused(self):
        """The grant would contradict itself: it promises an hour by default and refuses
        to mint more than ten minutes."""
        with _declared():
            with pytest.raises(GrantInvalid, match="above this grant's own maximum"):
                validate_grant(**_ok(token_ttl_seconds=3600, token_max_ttl_seconds=600))

    def test_a_default_at_the_ceiling_is_accepted(self):
        with _declared():
            validate_grant(**_ok(token_ttl_seconds=600, token_max_ttl_seconds=600))

    def test_the_pair_is_compared_as_SUPPLIED_rather_than_against_the_stored_row(self):
        """A caller raising both in one request must be held to what they sent. Comparing
        a new default against a stored ceiling would refuse a legitimate widening."""
        with _declared():
            validate_grant(**_ok(token_ttl_seconds=7200, token_max_ttl_seconds=7200))

    def test_the_cap_is_the_live_config_rather_than_a_constant(self):
        """Lowering `service_token_max_ttl_hours` must narrow what a grant may ask for. A
        hardcoded ceiling would pass every test above and ignore the operator."""
        with _declared(), patch.object(settings.auth, "service_token_max_ttl_hours", 12):
            validate_grant(**_ok(token_max_ttl_seconds=12 * 3600))
            with pytest.raises(GrantInvalid, match="maximum of 43200"):
                validate_grant(**_ok(token_max_ttl_seconds=12 * 3600 + 1))

    @pytest.mark.parametrize("field", ["token_ttl_seconds", "token_max_ttl_seconds"])
    def test_a_non_positive_value_is_refused_rather_than_read_as_unbounded(self, field):
        """`0` means "no limit" for every other token kind here, so it must not reach a
        column where it would be read that way."""
        with _declared():
            for bad in (0, -1):
                with pytest.raises(GrantInvalid, match="at least 1"):
                    validate_grant(**_ok(**{field: bad}))

    @pytest.mark.parametrize("field", ["token_ttl_seconds", "token_max_ttl_seconds"])
    def test_a_boolean_is_refused_although_it_is_an_int_in_python(self, field):
        """`true` is a plausible accident in a numeric field, and `True == 1`, so without
        an explicit check it would silently become a one-second lifetime."""
        with _declared():
            with pytest.raises(GrantInvalid, match="whole number"):
                validate_grant(**_ok(**{field: True}))

    @pytest.mark.parametrize("bad", ["3600", 1.5, [], {}])
    def test_a_non_integer_is_refused(self, bad):
        with _declared():
            with pytest.raises(GrantInvalid, match="whole number"):
                validate_grant(**_ok(token_ttl_seconds=bad))
