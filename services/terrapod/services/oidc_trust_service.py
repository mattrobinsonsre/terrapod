"""Validation and resolution for inbound OIDC grants (#2782).

**Every refusal here is enforced TWICE — at this write boundary and again at the
exchange.** That is not belt-and-braces: `allowed_repositories` was checked where input
was accepted and unchecked where the credential was used, which is the same shape of
hole. A grant written before an issuer was removed, or copied straight into the database,
must not be honoured because it passed validation once.
"""

from __future__ import annotations

import structlog

from terrapod.auth.api_tokens import effective_service_token_cap_hours
from terrapod.config import SELF_TRUSTED_ISSUER, settings

logger = structlog.get_logger(__name__)


class GrantInvalid(ValueError):
    """A grant a router answers 422 for, naming the field."""


#: Claims Terrapod's own issuer mints that actually DISCRIMINATE between runs.
#: `terrapod_organization` is deliberately absent: it is the literal constant `default`
#: in a single-organization deployment, so a self grant conditioned only on it matches
#: every workspace and every run while technically "having a condition". That is the
#: `sub: repo:org/name:*` weak-grant shape in local dress.
SELF_DISCRIMINATING_CLAIMS = frozenset(
    {"workspace_id", "agent_pool_id", "sub", "run_id", "workspace"}
)


def known_issuer_names() -> set[str]:
    """Issuer names a grant may reference right now.

    `self` needs BOTH halves and neither implies the other. With
    `auth.oidc_issuer.enabled` false there are no self-signed tokens for anything to
    present, so trusting one would be a grant with no subject. With
    `oidc_trust.self_trust` false the operator has not turned the trust root on -- and
    that stays a chart decision rather than being implied by a grant existing, because
    writing a grant is RBAC-governed while enabling a trust root is the operator's.

    There is deliberately no third condition about shadowing. `self` is identified by
    `SELF_IDENTITY_URI`, which no declared entry can hold, so an operator who declares
    this deployment's own URL has declared a different issuer and `self` is unaffected.
    """
    names = set(settings.oidc_trust.issuers)
    if settings.auth.oidc_issuer.enabled and settings.oidc_trust.self_trust:
        names.add(SELF_TRUSTED_ISSUER)
    return names


def validate_grant(
    *,
    issuer: str,
    conditions: dict,
    roles: list,
    known_roles: set[str],
    token_ttl_seconds: int | None = None,
    token_max_ttl_seconds: int | None = None,
    validate_issuer: bool = True,
) -> None:
    """Refuse anything that would be a wider grant than it appears to be.

    `validate_issuer=False` tolerates an issuer that has since left the chart, for the
    EDIT path only (#316: re-validating a stored value is how a row becomes uneditable --
    and an operator editing such a grant is most likely repointing or disabling it).
    The exchange never passes it: there, a departed issuer MUST refuse, because removing
    one IS the withdrawal of trust and folding it would make the removal cosmetic.
    """
    if not issuer:
        raise GrantInvalid("issuer: required")
    known = known_issuer_names()
    if validate_issuer and issuer not in known:
        if issuer == SELF_TRUSTED_ISSUER:
            # Name the half that is missing. Both are required and they fail for
            # different reasons, so one message covering both leaves an operator
            # changing the wrong setting.
            if not settings.auth.oidc_issuer.enabled:
                raise GrantInvalid(
                    "issuer: 'self' requires auth.oidc_issuer.enabled — this deployment "
                    "publishes no issuer, so there are no self-signed tokens to trust"
                )
            raise GrantInvalid(
                "issuer: 'self' requires oidc_trust.self_trust — trusting tokens this "
                "deployment signed is a trust root, so it is off until an operator "
                "turns it on"
            )
        raise GrantInvalid(
            f"issuer: {issuer!r} is not a declared issuer. Declare it in Helm under "
            f"api.config.oidc_trust.issuers first; known: {sorted(known) or '(none)'}"
        )

    if not isinstance(conditions, dict) or not conditions:
        raise GrantInvalid(
            "conditions: at least one is required — a grant with none is 'trust every "
            "identity this issuer will mint', which is what an empty issuer list exists "
            "to prevent, one level down"
        )
    for claim, value in conditions.items():
        if not isinstance(claim, str) or not claim:
            raise GrantInvalid("conditions: every claim name must be a non-empty string")
        if not isinstance(value, str) or not value:
            raise GrantInvalid(
                f"conditions: {claim!r} must be a non-empty string — matching is exact "
                "equality, never a pattern, so there is no value that means 'any'"
            )

    if issuer == SELF_TRUSTED_ISSUER and not (set(conditions) & SELF_DISCRIMINATING_CLAIMS):
        raise GrantInvalid(
            "conditions: a 'self' grant must name at least one claim that "
            f"discriminates between runs ({', '.join(sorted(SELF_DISCRIMINATING_CLAIMS))}). "
            "terrapod_organization is the literal constant 'default' in a "
            "single-organization deployment, so a grant conditioned only on it matches "
            "every workspace"
        )

    if not isinstance(roles, list) or not roles:
        raise GrantInvalid(
            "roles: at least one is required — a token pinned to nothing can do "
            "nothing, so an empty list is a grant that cannot be the one intended"
        )
    for role in roles:
        if not isinstance(role, str) or not role:
            raise GrantInvalid("roles: every role must be a non-empty string")
        if role not in known_roles:
            raise GrantInvalid(f"roles: unknown role {role!r}")

    # NULL inherits; anything supplied is validated. Only what the CALLER sent reaches
    # here -- the router passes None for an omitted key -- so a stored value is never
    # re-validated into making its own row uneditable (#316).
    platform_max = effective_service_token_cap_hours() * 3600
    for field, value in (
        ("token-ttl-seconds", token_ttl_seconds),
        ("token-max-ttl-seconds", token_max_ttl_seconds),
    ):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            # bool is an int in Python, and `true` is a plausible thing for a client to
            # send into a numeric field by accident.
            raise GrantInvalid(f"{field}: must be a whole number of seconds")
        if value < 1:
            raise GrantInvalid(
                f"{field}: must be at least 1 — 0 would read as 'no limit', which is how "
                "every other token kind here treats it"
            )
        if value > platform_max:
            raise GrantInvalid(
                f"{field}: {value} is above the deployment maximum of {platform_max} "
                "seconds. A grant may narrow the lifetime of the token it mints, never "
                "extend it past auth.service_token_max_ttl_hours"
            )

    # The default must sit inside this grant's own ceiling, or the grant contradicts
    # itself. Compared against the SUPPLIED maximum where there is one, so a caller
    # setting both in one request is held to what they sent rather than to the stored row.
    if token_ttl_seconds is not None and token_max_ttl_seconds is not None:
        if token_ttl_seconds > token_max_ttl_seconds:
            raise GrantInvalid(
                f"token-ttl-seconds: {token_ttl_seconds} is above this grant's own maximum "
                f"of {token_max_ttl_seconds}"
            )
