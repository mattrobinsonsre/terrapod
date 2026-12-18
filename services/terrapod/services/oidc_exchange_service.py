"""Exchange a federated OIDC token for a Terrapod API token (#2782).

The one place a caller authenticates with a credential this deployment did not issue, so
everything here is deliberate:

**The issuer is derived from the token, then matched against the chart — never taken from
the request.** A caller says nothing about which issuer it claims to be; the `iss` claim is
read UNVERIFIED only to select which trust root to verify against, and verification then
either establishes that claim or refuses. There is no field a caller can set to steer the
selection.

**Every refusal is one message.** A caller learns that the exchange failed and nothing
about why: which issuers are declared, whether a policy exists, whether its conditions
nearly matched. The reason goes to the log, where an operator can read it. An exchange
endpoint that distinguishes "no such issuer" from "no matching policy" is an enumeration
oracle for the deployment's trust configuration, reachable unauthenticated.

**The minted token is `service_detached`.** Unbound, so it owns nothing and cannot rotate
itself -- the ownership gates compare `bound_to` against `user.email`, which for an unbound
token is `""`, so a token acting on itself is refused. Its pinned roles are its absolute
ceiling, and phase 3's write boundary already refuses a platform role in a policy, so it
can never hold the admin bypass.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.auth.api_tokens import create_api_token
from terrapod.auth.oidc_trust_matcher import claims_satisfy
from terrapod.config import SELF_TRUSTED_ISSUER, TrustedIssuerConfig, settings
from terrapod.db.models import OIDCTrustPolicy

logger = structlog.get_logger(__name__)

#: One hour. `create_api_token` clamps to the service-kind cap, so this is a floor on
#: brevity rather than the whole policy: an operator who wants shorter lowers
#: `auth.service_token_max_ttl_hours`. A CI job is the consumer, and the ones that run
#: longer than this re-exchange.
EXCHANGED_TOKEN_LIFESPAN_HOURS = 1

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

    # DECLARED FIRST. Self-trust is the FALLBACK for a round trip that cannot be made --
    # a pod usually cannot fetch its own discovery document, because egress permits
    # 5432/6379/443/53 only, API->API is not an admitted ingress peer, and the public host
    # commonly resolves to loopback in-cluster -- so it is not a claim on the URL. An
    # operator who declares this deployment's own issuer URL explicitly is asserting the
    # round trip CAN be made in their topology and asking for the full OIDC flow against
    # it; checking self first made that entry unreachable and its policies silently inert.
    for name, cfg in settings.oidc_trust.issuers.items():
        if cfg.issuer_url.rstrip("/") == wanted:
            return name, cfg

    from terrapod.api.routers.oidc_issuer import issuer_url as own_issuer_url

    if settings.auth.oidc_issuer.enabled and own_issuer_url().rstrip("/") == wanted:
        if not settings.oidc_trust.self_audience:
            # The audience-confusion refusal, enforced here as well as at the write
            # boundary: a policy written while an audience was configured must not keep
            # working after it is removed, the same way a departed issuer does not.
            raise ExchangeRefused("self-trust needs oidc_trust.self_audience", iss=issuer_url)
        return SELF_TRUSTED_ISSUER, TrustedIssuerConfig(
            issuer_url=own_issuer_url(), audience=settings.oidc_trust.self_audience
        )

    raise ExchangeRefused("no declared issuer matches the token's iss", iss=issuer_url)


async def _matching_policies(
    db: AsyncSession, issuer_name: str, claims: dict
) -> list[OIDCTrustPolicy]:
    """Every ENABLED policy for this issuer whose conditions hold.

    Matching policies are UNIONED rather than first-match-wins. Each is an independent
    grant the operator wrote, so a subject satisfying two legitimately holds both -- the
    same way two role assignments union. First-match would make the answer depend on row
    order, which nothing expresses.
    """
    rows = (
        (
            await db.execute(
                select(OIDCTrustPolicy).where(
                    OIDCTrustPolicy.issuer == issuer_name,
                    OIDCTrustPolicy.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return [p for p in rows if claims_satisfy(claims, dict(p.conditions or {}))]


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

        from terrapod.api.routers.oidc_issuer import issuer_url as own_issuer_url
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
                "iss": {"essential": True, "value": own_issuer_url()},
                "aud": {"essential": True, "value": audience},
            },
        )
        claims.validate(leeway=30)
        return dict(claims)


async def exchange(db: AsyncSession, raw_token: str, *, verifier_factory) -> dict:
    """Verify a federated token and mint a Terrapod token for the roles it is granted.

    `verifier_factory` builds the thing that verifies against a declared issuer. Injected
    rather than imported so a test can drive the whole decision -- the selection, the
    policy match, the union, the mint -- without a live issuer, which is the half that
    reading cannot check.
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

    policies = await _matching_policies(db, issuer_name, dict(claims))
    if not policies:
        raise ExchangeRefused("no enabled policy matches", issuer=issuer_name, sub=subject)

    roles = sorted({r for p in policies for r in (p.pinned_roles or [])})
    if not roles:
        # Unreachable through the API -- the write boundary refuses an empty pin -- so a
        # row that gets here was written around it. Refusing beats minting a token that
        # can do nothing and looks like it should.
        raise ExchangeRefused("matching policies pin no roles", policies=[p.name for p in policies])

    token, raw = await create_api_token(
        db,
        bound_to=None,
        created_by=f"oidc-trust:{issuer_name}",
        # Role resolution joins on (provider, email); an unbound token resolves no live
        # roles at all, so this is provenance for the audit trail rather than a grant.
        identity_provider=f"oidc-trust:{issuer_name}",
        identity_subject=subject,
        kind="service_detached",
        description=f"Exchanged under {', '.join(p.name for p in policies)}",
        lifespan_hours=EXCHANGED_TOKEN_LIFESPAN_HOURS,
        pinned_roles=roles,
    )
    logger.info(
        "OIDC token exchanged",
        issuer=issuer_name,
        sub=subject,
        policies=[p.name for p in policies],
        roles=roles,
        token_id=token.id,
    )
    return {"token": token, "raw": raw, "policies": policies, "roles": roles}
