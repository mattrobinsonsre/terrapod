"""Validation and resolution for inbound OIDC trust policies (#2782).

**Every refusal here is enforced TWICE — at this write boundary and again at the
exchange.** That is not belt-and-braces: `allowed_repositories` was checked where input
was accepted and unchecked where the credential was used, which is the same shape of
hole. A policy written before an issuer was removed, or copied straight into the database,
must not be honoured because it passed validation once.
"""

from __future__ import annotations

import structlog

from terrapod.auth.builtin_roles import is_platform_role
from terrapod.config import SELF_TRUSTED_ISSUER, settings

logger = structlog.get_logger(__name__)


class TrustPolicyInvalid(ValueError):
    """A policy a router answers 422 for, naming the field."""


#: Claims Terrapod's own issuer mints that actually DISCRIMINATE between runs.
#: `terrapod_organization` is deliberately absent: it is the literal constant `default`
#: in a single-organization deployment, so a self policy conditioned only on it matches
#: every workspace and every run while technically "having a condition". That is the
#: `sub: repo:org/name:*` weak-policy shape in local dress.
SELF_DISCRIMINATING_CLAIMS = frozenset(
    {"workspace_id", "agent_pool_id", "sub", "run_id", "workspace"}
)


def known_issuer_names() -> set[str]:
    """Issuer names a policy may reference right now.

    `self` needs BOTH halves and neither implies the other. With
    `auth.oidc_issuer.enabled` false there are no self-signed tokens for anything to
    present, so trusting one would be a grant with no subject. With
    `oidc_trust.self_audience` empty there is no audience to demand, and a self token
    carries its CLOUD TARGET's audience -- so accepting one unconditionally would let a
    credential minted for AWS be replayed here for a platform token.

    And it is withheld once a DECLARED entry names this deployment's own issuer URL,
    because the exchange resolves declared entries first: every self-minted token would
    route to that entry, so offering `self` here would let an operator write a policy
    against an issuer nothing can ever reach. The picker must not offer what the exchange
    cannot route to, which is the same contract as not offering what the write refuses.
    """
    names = set(settings.oidc_trust.issuers)
    if settings.auth.oidc_issuer.enabled and settings.oidc_trust.self_audience:
        if not _self_is_shadowed():
            names.add(SELF_TRUSTED_ISSUER)
    return names


def _self_is_shadowed() -> bool:
    """Does a declared entry claim this deployment's own issuer URL?

    Compared with the trailing slash stripped on both sides, the same normalisation
    `_declared_issuer_for` and the config's own collision check use -- a precedence that
    disagreed with the routing by one character would be worse than either answer.
    """
    from terrapod.api.routers.oidc_issuer import issuer_url as own_issuer_url

    own = (own_issuer_url() or "").rstrip("/")
    if not own:
        # Nothing to shadow: an issuer with no URL publishes no trust root, and every
        # declared entry carries an https URL, so none of them can collide with "".
        return False
    return any(cfg.issuer_url.rstrip("/") == own for cfg in settings.oidc_trust.issuers.values())


def validate_policy(
    *,
    issuer: str,
    conditions: dict,
    pinned_roles: list,
    known_roles: set[str],
    validate_issuer: bool = True,
) -> None:
    """Refuse anything that would be a wider grant than it appears to be.

    `validate_issuer=False` tolerates an issuer that has since left the chart, for the
    EDIT path only (#316: re-validating a stored value is how a row becomes uneditable --
    and an operator editing such a policy is most likely repointing or disabling it).
    The exchange never passes it: there, a departed issuer MUST refuse, because removing
    one IS the withdrawal of trust and folding it would make the removal cosmetic.
    """
    if not issuer:
        raise TrustPolicyInvalid("issuer: required")
    known = known_issuer_names()
    if validate_issuer and issuer not in known:
        if issuer == SELF_TRUSTED_ISSUER:
            # Name the half that is missing. Both are required and they fail for
            # different reasons, so one message covering both leaves an operator
            # changing the wrong setting.
            if not settings.auth.oidc_issuer.enabled:
                raise TrustPolicyInvalid(
                    "issuer: 'self' requires auth.oidc_issuer.enabled — this deployment "
                    "publishes no issuer, so there are no self-signed tokens to trust"
                )
            raise TrustPolicyInvalid(
                "issuer: 'self' requires oidc_trust.self_audience — without an audience "
                "to demand, a token minted for a cloud target could be exchanged here"
            )
        raise TrustPolicyInvalid(
            f"issuer: {issuer!r} is not a declared issuer. Declare it in Helm under "
            f"api.config.oidc_trust.issuers first; known: {sorted(known) or '(none)'}"
        )

    if not isinstance(conditions, dict) or not conditions:
        raise TrustPolicyInvalid(
            "conditions: at least one is required — a policy with none is 'trust every "
            "identity this issuer will mint', which is what an empty issuer list exists "
            "to prevent, one level down"
        )
    for claim, value in conditions.items():
        if not isinstance(claim, str) or not claim:
            raise TrustPolicyInvalid("conditions: every claim name must be a non-empty string")
        if not isinstance(value, str) or not value:
            raise TrustPolicyInvalid(
                f"conditions: {claim!r} must be a non-empty string — matching is exact "
                "equality, never a pattern, so there is no value that means 'any'"
            )

    if issuer == SELF_TRUSTED_ISSUER and not (set(conditions) & SELF_DISCRIMINATING_CLAIMS):
        raise TrustPolicyInvalid(
            "conditions: a 'self' policy must name at least one claim that "
            f"discriminates between runs ({', '.join(sorted(SELF_DISCRIMINATING_CLAIMS))}). "
            "terrapod_organization is the literal constant 'default' in a "
            "single-organization deployment, so a policy conditioned only on it matches "
            "every workspace"
        )

    if not isinstance(pinned_roles, list) or not pinned_roles:
        raise TrustPolicyInvalid(
            "pinned-roles: at least one is required — a token pinned to nothing can do "
            "nothing, so an empty list is a policy that cannot be the one intended"
        )
    for role in pinned_roles:
        if not isinstance(role, str) or not role:
            raise TrustPolicyInvalid("pinned-roles: every role must be a non-empty string")
        if is_platform_role(role):
            raise TrustPolicyInvalid(
                f"pinned-roles: {role!r} is a platform role and cannot be granted by "
                "federation. A pipeline that can administer the platform can rewrite the "
                "trust that granted it, which is a loop no condition can close"
            )
        if role not in known_roles:
            raise TrustPolicyInvalid(f"pinned-roles: unknown role {role!r}")
