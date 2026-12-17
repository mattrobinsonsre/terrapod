"""Matching an inbound OIDC token's claims against a trust policy (#2782).

**This is deliberately NOT `claims_mapper.map_claims_to_roles`, and the difference is
the whole point of a separate module.** That one is the LOGIN path and is
OR-of-rules-with-absent-claim-skips:

    for rule in rules:
        claim_value = claims.get(rule.claim)
        if claim_value is None:
            continue                     # <- an absent claim SKIPS the rule
        if _matches(...):
            matched_roles.update(...)    # <- any ONE rule matching grants

Right there: a human has already authenticated, the rules describe which groups map to
which roles, and a rule whose claim the IdP did not send simply does not apply.

A trust policy is the inverse on BOTH axes, because it is the authentication rather than
a mapping applied after one:

| | login mapping | trust policy |
|---|---|---|
| combining conditions | OR -- any rule may grant | **AND -- every condition must hold** |
| an absent claim | skipped | **refuses** |
| list-valued claim | membership is enough | **refused -- equality only** |

Reusing the login matcher would mean a policy naming three conditions matching a token
that satisfies one and omits the other two. That is not a weaker version of the control;
it is the absence of one.

`_matches`'s list-membership arm is also wrong here and is deliberately not carried. It
exists because a group claim is a list and membership is the question; for a trust
condition `repository_owner_id` must EQUAL the value, and a list-valued claim satisfying a
scalar condition is a widening nobody wrote down. The audience is not matched here at all
-- it belongs to the issuer and `verify_token` has already enforced it.
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)


class ClaimMismatch(Exception):
    """A token did not satisfy a policy's conditions.

    Carries the reason for the LOG, never for the response: telling a caller which
    condition failed turns the endpoint into an oracle for enumerating a policy.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def claims_satisfy(claims: dict[str, Any], conditions: dict[str, str]) -> bool:
    """True when EVERY condition holds exactly. Refuses on an absent claim.

    A condition-free policy is refused at the write boundary rather than here, so an
    empty `conditions` reaching this function is a bug rather than a wildcard -- and it
    is treated as a refusal, because "matches everything" is the one answer this must
    never give by accident.
    """
    if not conditions:
        logger.warning(
            "Trust policy reached matching with no conditions; refusing",
            condition_count=0,
        )
        return False

    for claim, expected in conditions.items():
        if claim not in claims:
            return False
        actual = claims[claim]
        # Equality on the STRING form only. A list-valued claim does not satisfy a
        # scalar condition -- see the module docstring. Integers are compared as their
        # string form because the config carries strings while `repository_id` arrives
        # as an int from some providers and a string from others.
        #
        # Booleans are refused rather than stringified, and the reason is NOT the
        # `True == 1` identity -- comparing string forms makes that unreachable, since
        # `str(True)` is "True". It is that a one-bit claim cannot be a trust condition:
        # `email_verified: "True"` would read as a constraint while excluding nothing an
        # attacker controls. Refusing says so at the matcher rather than leaving an
        # operator to discover their policy grants more than it appears to.
        if isinstance(actual, bool) or not isinstance(actual, (str, int)):
            return False
        if str(actual) != expected:
            return False
    return True
