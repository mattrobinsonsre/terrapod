"""Exchange a federated OIDC token for a Terrapod API token (#2782).

The one place a caller authenticates with a credential this deployment did not issue, so
everything here is deliberate:

**The issuer is derived from the token, then matched against the chart — never taken from
the request.** A caller says nothing about which issuer it claims to be; the `iss` claim is
read UNVERIFIED only to select which trust root to verify against, and verification then
either establishes that claim or refuses. There is no field a caller can set to steer the
selection.

**Every refusal is one message.** A caller learns that the exchange failed and nothing
about why: which issuers are declared, whether a grant exists, whether its conditions
nearly matched. The reason goes to the log, where an operator can read it. An exchange
endpoint that distinguishes "no such issuer" from "no such grant" is an enumeration
oracle for the deployment's trust configuration, reachable unauthenticated.

**The minted token is `service_detached`.** Unbound, so it owns nothing and cannot rotate
itself -- the ownership gates compare `bound_to` against `user.email`, which for an unbound
token is `""`, so a token acting on itself is refused.

Its `roles` are the WHOLE of its authority rather than a ceiling on something larger, and
that distinction is why the column is no longer called `pinned_roles`. A pin narrows a
BOUND service token to a subset of its owner's live roles (#495); a detached token has no
owner and no subset, so there is nothing above the set to be capped by it. The write
boundary refuses a platform role in a grant, so it can never hold the admin bypass.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.auth.api_tokens import create_api_token, effective_service_token_cap_hours
from terrapod.auth.oidc_trust_matcher import claims_satisfy
from terrapod.config import (
    SELF_IDENTITY_URI,
    SELF_TRUSTED_ISSUER,
    TrustedIssuerConfig,
    settings,
)
from terrapod.db.models import OIDCGrant

logger = structlog.get_logger(__name__)


def _lifespan_seconds_for(grant: OIDCGrant, requested: int | None) -> int:
    """How long the minted token lasts, in seconds. Three tiers, each clamped by the one above.

        platform maximum   auth.service_token_max_ttl_hours
        grant maximum      token_max_ttl_seconds, else the platform's
        grant default      token_ttl_seconds, else one hour
        requested          duration-seconds on the request, else the grant's default

    The clamps are not belt-and-braces. `token_expires_at` does NOT bound a per-token
    lifespan by the kind's cap (#2890) -- there the cap is a default, not a maximum -- so
    without a `min()` here a grant row written around the write boundary would mint a token
    outliving the maximum the operator set.

    A requested duration above the grant's maximum is CLAMPED, not refused, which is a
    deliberate divergence from AWS (`DurationSeconds` above `MaxSessionDuration` is a
    ValidationError there). This endpoint's refusals are one indistinguishable message by
    design, and refusing a long request would tell an unauthenticated caller exactly what
    the ceiling is. The caller reads what they actually got from `expires-at`.
    """
    platform_max = effective_service_token_cap_hours() * 3600
    grant_max = min(grant.token_max_ttl_seconds or platform_max, platform_max)
    default = min(grant.token_ttl_seconds or DEFAULT_TOKEN_TTL_SECONDS, grant_max)
    wanted = requested if requested and requested > 0 else default
    return min(wanted, grant_max)


#: The default lifetime, in SECONDS, when a grant names none of its own. One hour, which is
#: what it has always been, so a grant written before the column existed is unaffected.
#:
#: This constant used to be in hours and used to claim that `create_api_token` clamps it to
#: the service-kind cap, so an operator wanting shorter lowers
#: `auth.service_token_max_ttl_hours`. That was false in the direction that matters:
#: `token_expires_at` takes a per-token lifespan in PREFERENCE to the kind's cap, with no
#: `min()`, so the cap never reached an exchanged token and an operator following that
#: instruction would lower the setting and believe they had shortened something (#2890).
#: The clamp now lives in `_lifespan_seconds_for`, where it is real.
DEFAULT_TOKEN_TTL_SECONDS = 3600

#: What a caller is told, always, whatever actually went wrong.
REFUSAL = "The presented token was not accepted"


class ExchangeRefused(Exception):
    """Refused. `reason` is for the LOG, never the response."""

    def __init__(self, reason: str, **context: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.context = context


def _unverified_issuer(raw_token: str) -> str:
    """Read `iss` WITHOUT verifying anything.

    Used only to choose which trust root to verify against. Nothing is trusted on the
    strength of it: a token naming an issuer it was not signed by fails verification a
    moment later, and a token naming an undeclared one is refused before any fetch.
    """
    parts = raw_token.split(".")
    if len(parts) != 3:
        raise ExchangeRefused("token is not a three-part JWT", parts=len(parts))
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
    except Exception as exc:  # noqa: BLE001 -- any malformed payload is one refusal
        raise ExchangeRefused(f"token payload is not readable JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExchangeRefused("token payload is not a JSON object")
    issuer = payload.get("iss")
    if not isinstance(issuer, str) or not issuer:
        raise ExchangeRefused("token carries no usable `iss` claim")
    return issuer


def _declared_issuer_for(issuer_url: str) -> tuple[str, TrustedIssuerConfig]:
    """The declared entry whose URL this token's `iss` names.

    Compared with the trailing slash stripped on BOTH sides, the same normalisation the
    config's own collision check uses -- otherwise `https://x/` and `https://x` would be
    two issuers to the chart and one to every provider that publishes either.
    """
    wanted = issuer_url.rstrip("/")

    # The sentinel is matched OUTRIGHT, with no ordering question, because a declared
    # entry cannot hold it: `OIDCTrustConfig` refuses an `issuer_url` that is not
    # `https://`. That is what makes precedence a non-question -- an operator who
    # declares this deployment's own real URL as an ordinary issuer has simply declared
    # a different issuer, and `self` is untouched by it.
    if wanted == SELF_IDENTITY_URI:
        if not settings.auth.oidc_issuer.enabled:
            # Enforced here as well as at the write boundary, so a policy written while
            # the issuer was published stops working when it is withdrawn.
            raise ExchangeRefused("self-trust needs auth.oidc_issuer.enabled")
        if not settings.oidc_trust.self_trust:
            raise ExchangeRefused("self-trust is not enabled")
        return SELF_TRUSTED_ISSUER, TrustedIssuerConfig(
            issuer_url=SELF_IDENTITY_URI, audience=SELF_IDENTITY_URI
        )

    for name, cfg in settings.oidc_trust.issuers.items():
        if cfg.issuer_url.rstrip("/") == wanted:
            return name, cfg

    raise ExchangeRefused("no declared issuer matches the token's iss", iss=issuer_url)


async def _assumed_grant(
    db: AsyncSession, issuer_name: str, claims: dict, wanted: str
) -> OIDCGrant:
    """The ONE grant the caller asked for, if it is theirs to assume.

    **The caller names the grant.** Both prior arts do: AWS takes a `RoleArn` and Vault
    takes `role=` at login, and neither returns a union of everything that happens to
    match. This used to union every matching row, which granted whatever set of grants
    happened to overlap -- a set nobody wrote, widening silently whenever a new grant was
    added that an existing pipeline also satisfied.

    Naming one does NOT weaken the rule that nothing the caller sends steers the trust
    decision. The named grant must still be for this token's issuer, still be enabled, and
    still have every condition hold; naming it can only SELECT among what the token
    already satisfies, never widen it. That is exactly Vault's and AWS's position too.

    Every refusal is one message, so "no such grant", "not yours" and "disabled" are
    indistinguishable -- distinguishing them would be an enumeration oracle for the
    deployment's trust configuration. The REASON is logged, for the deployment side.
    """
    row = (
        await db.execute(
            select(OIDCGrant).where(
                OIDCGrant.name == wanted,
                OIDCGrant.issuer == issuer_name,
                OIDCGrant.enabled.is_(True),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ExchangeRefused(
            "no enabled grant of that name for this issuer", issuer=issuer_name, grant=wanted
        )
    if not claims_satisfy(claims, dict(row.conditions or {})):
        raise ExchangeRefused(
            "the token does not satisfy the grant's conditions",
            issuer=issuer_name,
            grant=wanted,
        )
    return row


class _SelfVerifier:
    """Verifies a token THIS deployment signed, from memory.

    Deliberately not the connector: there is nothing to fetch. `get_jwks()` is the key set
    this deployment publishes, held in process, so a self exchange makes no network call at
    all -- which is what makes it work in a deployment whose issuer is not publicly
    reachable, the one case the outbound path cannot serve.

    The audience is still DEMANDED, and that is the whole security content of this class. A
    run's identity token carries its cloud target's audience, so without this check the
    holder of that audience could replay it here for a platform credential.
    """

    async def verify_token(self, raw_token: str, *, audience: str | None = None) -> dict:
        from authlib.jose import JsonWebKey
        from authlib.jose import jwt as authlib_jwt

        from terrapod.auth.oidc_signing import get_jwks, signing_keys_loaded

        if not signing_keys_loaded():
            # Not a refusal of the caller: the deployment has not finished starting, or
            # the issuer was enabled without a key. Distinguished so the log says which.
            raise ExchangeRefused("self-trust: no signing keys are loaded")
        if not audience:
            raise ExchangeRefused("self-trust: no audience to demand")

        claims = authlib_jwt.decode(
            raw_token,
            JsonWebKey.import_key_set(get_jwks()),
            claims_options={
                # Both are the sentinel, so the token says exactly one thing: this
                # deployment, for itself. Nothing a cloud holds can satisfy either.
                "iss": {"essential": True, "value": SELF_IDENTITY_URI},
                "aud": {"essential": True, "value": SELF_IDENTITY_URI},
            },
        )
        claims.validate(leeway=30)
        return dict(claims)


async def exchange(
    db: AsyncSession,
    raw_token: str,
    *,
    grant: str,
    duration: int | None = None,
    verifier_factory,
) -> dict:
    """Verify a federated token and mint a Terrapod token carrying the grant's roles.

    `duration` is the lifetime the caller asks for, in seconds, and is optional: absent
    takes the grant's default. It is CLAMPED to the grant's maximum rather than refused,
    because refusing would tell an unauthenticated caller what that maximum is.

    `grant` is the one the caller is assuming, by name -- required, as `RoleArn` is to AWS
    and `role=` is to Vault. It selects among what the token already satisfies and can
    never widen it.

    `verifier_factory` builds the thing that verifies against a declared issuer. Injected
    rather than imported so a test can drive the whole decision -- the selection, the
    grant lookup, the conditions, the mint -- without a live issuer, which is the half
    that reading cannot check.
    """
    issuer_url = _unverified_issuer(raw_token)
    issuer_name, cfg = _declared_issuer_for(issuer_url)

    verifier = (
        _SelfVerifier()
        if issuer_name == SELF_TRUSTED_ISSUER
        else verifier_factory(issuer_name, cfg)
    )
    try:
        claims = await verifier.verify_token(raw_token, audience=cfg.audience)
    except ExchangeRefused:
        raise
    except Exception as exc:  # noqa: BLE001 -- signature, issuer, audience, expiry, fetch
        raise ExchangeRefused(f"verification failed: {type(exc).__name__}: {exc}") from exc

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        # Every claim a policy can condition on is optional except this one: without a
        # subject there is nothing to record on the minted token, so an operator reading
        # the audit trail could not say which pipeline it was issued to.
        raise ExchangeRefused("verified token carries no usable `sub` claim")

    assumed = await _assumed_grant(db, issuer_name, dict(claims), grant)

    roles = sorted(set(assumed.roles or []))
    if not roles:
        # Unreachable through the API -- the write boundary refuses an empty role list --
        # so a row that gets here was written around it. Refusing beats minting a token
        # that can do nothing and looks like it should.
        raise ExchangeRefused("the grant confers no roles", grant=assumed.name)

    token, raw = await create_api_token(
        db,
        bound_to=None,
        created_by=f"oidc-trust:{issuer_name}",
        # Role resolution joins on (provider, email); an unbound token resolves no live
        # roles at all, so this is provenance for the audit trail rather than a grant.
        identity_provider=f"oidc-trust:{issuer_name}",
        identity_subject=subject,
        kind="service_detached",
        description=f"Assumed the {assumed.name} grant",
        lifespan_seconds=_lifespan_seconds_for(assumed, duration),
        pinned_roles=roles,
    )
    logger.info(
        "OIDC token exchanged",
        issuer=issuer_name,
        sub=subject,
        grant=assumed.name,
        roles=roles,
        token_id=token.id,
    )
    return {"token": token, "raw": raw, "grant": assumed, "roles": roles}
