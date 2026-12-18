"""The inbound OIDC token exchange (#2782).

    POST /api/v1/auth/oidc-exchange    — UNAUTHENTICATED; the presented token is the
                                         credential

Unauthenticated by necessity: the whole point is that the caller has no Terrapod
credential yet. Three properties make that safe, and each is load-bearing.

**Nothing a caller sends steers the trust decision.** The issuer is read out of the token
itself, matched against what the chart declares, and then VERIFIED against that issuer's
own keys. There is no issuer field and no role field in the request.

The caller DOES name the grant it is assuming, as AWS takes a `RoleArn` and Vault takes
`role=`, and that is not an exception to the line above. The named grant must still be for
this token's issuer, still be enabled, and still have every condition hold -- so naming one
can only SELECT among what the token already satisfies, never widen it. What it replaced
was worse: every matching grant's roles were unioned, so a subject satisfying two held a
set nobody had written, which widened silently whenever a new grant was added that an
existing pipeline also happened to satisfy.

**Garbage costs nothing.** Selecting the trust root is free -- a base64 decode and a dict
lookup -- so a token that is malformed, or that names an issuer the chart has not
declared, is refused before any network fetch or database query happens. An attacker
cannot make this deployment fetch anything, or touch Postgres, without already holding a
token naming a declared issuer.

**Every refusal is the same message.** A caller learns the exchange failed and nothing
else; the reason goes to the log. Distinguishing "no such issuer" from "no such grant"
from "that grant is not yours" would be an enumeration oracle for the deployment's trust
configuration, reachable by anyone who can reach the API.

The one refusal that is NOT that message is a caller naming no grant at all, or no token:
that is a request-shape error, and saying so discloses nothing about this deployment.
Only decisions ABOUT a presented token collapse into the single message.

Rate limiting is the ordinary anonymous per-IP bucket, deliberately rather than a tighter
one: CI runners share egress addresses, so a tight per-IP limit throttles one
organization's legitimate pipelines long before it inconveniences an attacker who, by the
properties above, must already hold a validly signed token to reach anything expensive.

**THE WRITE HALF OF THIS IS ALREADY GATED, and this route is on its allow-list.**
`tests/api/test_unauthenticated_write_sweep.py` drives every write operation anonymously
and requires a 401 or a 403 unless the route is declared in `PUBLIC_WRITE_ROUTES` with the
reason it must be reachable and what stands in for authentication. A 404 does not count,
deliberately: the four findings it was built for all returned 404, because the handler had
begun running and only failed on a placeholder id.

**A GENERAL "every unauthenticated route is declared" gate -- covering READS too -- was
built and withdrawn, measured, so nobody rebuilds it.** (I also initially claimed no such
gate existed at all, which was wrong: I truncated my own grep with `head -6` and the write
sweep was past the cut. The write-scoped version above is exactly the tractable form, and
it is the one that matters -- an unauthenticated write is the consequential case.)
Extending it to reads does not work, because authentication here takes two forms: a `Depends` in the signature, and a call inside the handler, which is
what a route that must not hold a DB connection for its lifetime uses instead. Scanning the
dependency tree alone reports **83** of this surface's routes as unauthenticated; adding a
regex over the handler body brings it to **69**, and the great majority of those still
authenticate -- through helpers the regex does not name. Closing that gap means an
ever-growing list of helper names, which is a ledger of fiction, and a gate whose findings
are mostly false positives is one people learn to regenerate without reading. So the reads
are covered per route rather than as a class -- for this one, in
`tests/api/test_oidc_exchange_route.py`.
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
    # REQUIRED, as `RoleArn` is to AWS and `role=` is to Vault. Naming the grant selects
    # among what the token already satisfies and can never widen it, so the rule that
    # nothing the caller sends steers the trust decision is untouched.
    grant = attrs.get("grant")
    # Optional, in seconds. Absent takes the grant's default. A value above the grant's
    # maximum is CLAMPED rather than refused -- see `_lifespan_seconds_for`: refusing
    # would tell an unauthenticated caller what that maximum is.
    duration = attrs.get("duration-seconds")
    if duration is not None and (isinstance(duration, bool) or not isinstance(duration, int)):
        raise HTTPException(
            status_code=422, detail="duration-seconds: must be a whole number of seconds"
        )
    if not isinstance(raw, str) or not raw:
        # The one refusal that is NOT the generic message, because it describes the
        # request's shape rather than the deployment's trust configuration -- it leaks
        # nothing and a client that sent the wrong body otherwise cannot tell.
        raise HTTPException(status_code=422, detail="token: required")
    if not isinstance(grant, str) or not grant:
        # Also NOT the generic refusal: a caller that named no grant has made a request
        # shape error, which tells them nothing about this deployment's configuration.
        # Only decisions ABOUT a presented token collapse into the single message.
        raise HTTPException(status_code=422, detail="grant: required")

    try:
        result = await exchange(
            db, raw, grant=grant, duration=duration, verifier_factory=_verifier_factory
        )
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
                "roles": result["roles"],
                # The grant it was issued under, so a pipeline's own log records that
                # rather than leaving an operator to re-derive it.
                "grant": result["grant"].name,
            },
        }
    }
