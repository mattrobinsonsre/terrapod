"""The inbound OIDC token exchange (#2782).

    POST /api/v1/auth/oidc-exchange    — UNAUTHENTICATED; the presented token is the
                                         credential

Unauthenticated by necessity: the whole point is that the caller has no Terrapod
credential yet. Three properties make that safe, and each is load-bearing.

**Nothing a caller sends steers the trust decision.** The issuer is read out of the token
itself, matched against what the chart declares, and then VERIFIED against that issuer's
own keys. There is no issuer field, no policy field, no role field in the request.

**Garbage costs nothing.** Selecting the trust root is free -- a base64 decode and a dict
lookup -- so a token that is malformed, or that names an issuer the chart has not
declared, is refused before any network fetch or database query happens. An attacker
cannot make this deployment fetch anything, or touch Postgres, without already holding a
token naming a declared issuer.

**Every refusal is the same message.** A caller learns the exchange failed and nothing
else; the reason goes to the log. Distinguishing "no such issuer" from "no matching
policy" would be an enumeration oracle for the deployment's trust configuration, reachable
by anyone who can reach the API.

Rate limiting is the ordinary anonymous per-IP bucket, deliberately rather than a tighter
one: CI runners share egress addresses, so a tight per-IP limit throttles one
organization's legitimate pipelines long before it inconveniences an attacker who, by the
properties above, must already hold a validly signed token to reach anything expensive.

**A GENERAL "every unauthenticated route is declared" GATE WAS BUILT AND WITHDRAWN —
measured, so nobody rebuilds it.** The route contract snapshot records that a route exists
and nothing records whether it is authenticated, so the gap is real. But authentication
here takes two forms: a `Depends` in the signature, and a call inside the handler, which is
what a route that must not hold a DB connection for its lifetime uses instead. Scanning the
dependency tree alone reports **83** of this surface's routes as unauthenticated; adding a
regex over the handler body brings it to **69**, and the great majority of those still
authenticate -- through helpers the regex does not name. Closing that gap means an
ever-growing list of helper names, which is a ledger of fiction, and a gate whose findings
are mostly false positives is one people learn to regenerate without reading. The property
is therefore asserted for THIS route specifically, in
`tests/api/test_oidc_exchange_route.py`, rather than for the class.
"""

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api import serialization
from terrapod.auth.api_tokens import token_expires_at
from terrapod.config import TrustedIssuerConfig
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.oidc_exchange_service import REFUSAL, ExchangeRefused, exchange

router = APIRouter(tags=["oidc-exchange"])
logger = get_logger(__name__)


def _verifier_factory(issuer_name: str, cfg: TrustedIssuerConfig):
    """Build the verifier for a declared issuer.

    Reuses the login connector's `verify_token` (#2782 phase 1) rather than a second
    implementation of "check this JWT against that issuer", because two copies of a
    verification rule is how one of them comes to be weaker. The OAuth fields are unused
    on this path -- `audience` is passed explicitly, and nothing here performs a
    code exchange -- so they carry values that would fail loudly if anything tried.
    """
    from terrapod.auth.connectors.oidc import OIDCConnector
    from terrapod.config import OIDCProviderConfig

    return OIDCConnector(
        OIDCProviderConfig(
            name=f"oidc-trust:{issuer_name}",
            issuer_url=cfg.issuer_url,
            # Never used: `verify_token` is called with an explicit audience, and no
            # authorization-code flow runs here. A value that cannot be mistaken for a
            # real registration is better than an empty string that silently becomes the
            # expected audience if someone later drops the explicit argument.
            client_id="__unused_by_token_exchange__",
        )
    )


@router.post("/auth/oidc-exchange")
async def exchange_oidc_token(
    request: Request,
    payload: dict = Body(...),
    db: AsyncSession = Depends(get_db),
):
    attrs = (payload.get("data") or {}).get("attributes") or {}
    raw = attrs.get("token")
    if not isinstance(raw, str) or not raw:
        # The one refusal that is NOT the generic message, because it describes the
        # request's shape rather than the deployment's trust configuration -- it leaks
        # nothing and a client that sent the wrong body otherwise cannot tell.
        raise HTTPException(status_code=422, detail="token: required")

    try:
        result = await exchange(db, raw, verifier_factory=_verifier_factory)
    except ExchangeRefused as exc:
        logger.warning(
            "OIDC exchange refused",
            reason=exc.reason,
            client=request.client.host if request.client else None,
            **exc.context,
        )
        raise HTTPException(status_code=401, detail=REFUSAL) from exc

    await db.commit()
    token = result["token"]
    return {
        "data": {
            "type": "authentication-tokens",
            "id": token.id,
            "attributes": {
                # Returned ONCE, as every minted token is.
                "token": result["raw"],
                # Expiry is DERIVED (`rotated_at or created_at` + `lifespan_hours`), not a
                # column -- so this goes through the one producer rather than recomputing
                # it, which is what keeps it in step with the kind-aware cap.
                "expires-at": serialization.rfc3339(token_expires_at(token)),
                "pinned-roles": result["roles"],
                # Which policies granted it, so a pipeline's own log records what it was
                # issued under rather than leaving an operator to re-derive it.
                "policies": [p.name for p in result["policies"]],
            },
        }
    }
