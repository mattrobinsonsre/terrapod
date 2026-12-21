"""Claims-to-roles mapper for SSO providers.

Matches IDP claims against provider config rules. Claims can be strings
or lists. Returns deduplicated role names.
"""

from typing import Any

from terrapod.config import ClaimsToRolesMapping, settings
from terrapod.logging_config import get_logger

logger = get_logger(__name__)


def map_claims_to_roles(
    claims: dict[str, Any],
    rules: list[ClaimsToRolesMapping],
) -> list[str]:
    """Map IDP claims to Terrapod role names.

    For each rule, checks if the claim exists in the claims dict and
    if the rule's value matches. Supports both string and list claim values.

    Args:
        claims: Raw claims from the IDP (ID token or SAML attributes).
        rules: Claims-to-roles mapping rules from provider config.

    Returns:
        Deduplicated, sorted list of role names.
    """
    matched_roles: set[str] = set()

    for rule in rules:
        claim_value = claims.get(rule.claim)
        if claim_value is None:
            continue

        if _matches(claim_value, rule.value):
            matched_roles.update(rule.roles)
            logger.debug(
                "Claims rule matched",
                claim=rule.claim,
                value=rule.value,
                roles=rule.roles,
            )

    return sorted(matched_roles)


def _matches(claim_value: Any, rule_value: str) -> bool:
    """Check if a claim value matches a rule value.

    Supports:
    - String equality: claim_value == rule_value
    - List membership: rule_value in claim_value (when claim is a list)
    """
    if isinstance(claim_value, str):
        return claim_value == rule_value
    if isinstance(claim_value, list):
        return rule_value in claim_value
    return False


def claims_rules_for_provider(provider_name: str) -> list[ClaimsToRolesMapping] | None:
    """The claims rules a provider currently has configured, or None if it has none.

    **None and `[]` are different answers and a caller must not conflate them.**
    `[]` means a configured provider that maps no claims, so nothing could have
    come from a claims rule of it. `None` means there is no such provider any
    more -- so nothing it ever asserted still stands, which is a strictly
    stronger statement and the one a revocation check needs.

    This was `_get_claims_rules` in `api/routers/auth.py`, which collapsed both
    cases to `[]` because the login path only ever needed the rules themselves.
    It lives here now because a second caller needs the distinction, and two
    copies of a config lookup is how the two come to disagree.
    """
    for oidc in settings.auth.sso.oidc:
        if oidc.name == provider_name:
            return oidc.claims_to_roles
    for saml in settings.auth.sso.saml:
        if saml.name == provider_name:
            return saml.claims_to_roles
    return None


def claims_grantable_roles(rules: list[ClaimsToRolesMapping]) -> set[str]:
    """Every role some rule in `rules` can currently grant."""
    return {role for rule in rules for role in rule.roles}
