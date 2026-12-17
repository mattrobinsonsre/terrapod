"""Trust-policy claim matching (#2782) — and how it must differ from login mapping."""

import pytest

from terrapod.auth.claims_mapper import map_claims_to_roles
from terrapod.auth.oidc_trust_matcher import claims_satisfy
from terrapod.config import ClaimsToRolesMapping

GH = {
    "repository_id": "123",
    "repository_owner_id": "456",
    "job_workflow_ref": "org/repo/.github/workflows/publish.yml@refs/heads/main",
    "ref": "refs/heads/main",
}


class TestEveryConditionMustHold:
    def test_all_conditions_matching_satisfies(self):
        assert claims_satisfy(GH, {"repository_id": "123", "ref": "refs/heads/main"})

    def test_one_wrong_value_refuses(self):
        assert not claims_satisfy(GH, {"repository_id": "123", "ref": "refs/heads/dev"})

    def test_an_absent_claim_REFUSES_rather_than_skipping(self):
        """The axis on which reusing the login matcher would be a hole: there, an absent
        claim `continue`s and the rule simply does not apply."""
        assert not claims_satisfy(GH, {"repository_id": "123", "environment": "prod"})


class TestItIsNotTheLoginMatcher:
    """The contrast is the test. A per-function test cannot see that two functions which
    both 'match claims' answer opposite questions."""

    def test_login_mapping_grants_on_a_partial_match_where_trust_refuses(self):
        claims = {"groups": ["eng"]}
        rules = [
            ClaimsToRolesMapping(claim="groups", value="eng", roles=["dev"]),
            ClaimsToRolesMapping(claim="department", value="platform", roles=["admin"]),
        ]
        # Login: the absent `department` rule is skipped, and `groups` still grants.
        assert map_claims_to_roles(claims, rules) == ["dev"]
        # Trust: the same shape must refuse outright.
        assert not claims_satisfy(claims, {"groups": "eng", "department": "platform"})

    def test_a_list_valued_claim_satisfies_login_membership_but_not_trust(self):
        claims = {"groups": ["eng", "sre"]}
        rules = [ClaimsToRolesMapping(claim="groups", value="sre", roles=["dev"])]
        assert map_claims_to_roles(claims, rules) == ["dev"]
        # Equality only: a list does not satisfy a scalar condition.
        assert not claims_satisfy(claims, {"groups": "sre"})


class TestNoConditionsIsNeverAWildcard:
    def test_an_empty_condition_set_refuses(self):
        """Refused at the write boundary, so reaching here is a bug — and the one answer
        this must never give by accident is 'matches everything'."""
        assert not claims_satisfy(GH, {})


class TestValueCoercion:
    def test_a_numeric_claim_matches_its_string_form(self):
        """`repository_id` arrives as an int from some providers and a string from
        others, while the stored condition is always a string."""
        assert claims_satisfy({"repository_id": 123}, {"repository_id": "123"})

    def test_a_bool_claim_is_refused_even_against_its_own_string_form(self):
        """Mutation-driven: an earlier version of this asserted `True` not matching "1",
        which passes with the bool exclusion REMOVED, because `str(True)` is "True".
        The condition that actually binds is one written the way an operator would."""
        assert not claims_satisfy({"email_verified": True}, {"email_verified": "True"})
        assert not claims_satisfy({"email_verified": False}, {"email_verified": "False"})

    def test_a_bool_claim_does_not_match_a_numeric_string(self):
        assert not claims_satisfy({"flag": True}, {"flag": "1"})

    @pytest.mark.parametrize("value", [None, {"a": 1}, ["x"], 1.5])
    def test_a_non_scalar_claim_refuses(self, value):
        assert not claims_satisfy({"c": value}, {"c": "x"})
