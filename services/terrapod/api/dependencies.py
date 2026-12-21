"""FastAPI dependencies for authentication and authorization.

Two credential types, one Bearer header:
- API tokens (PostgreSQL) — long-lived, for terraform CLI and automation
- Sessions (Redis) — short-lived (sliding 12h), for web UI

The auth dependency tries API token lookup first (fast SHA-256 hash + DB query),
then Redis session lookup. Both return the same AuthenticatedUser shape.

Additionally, runner listeners authenticate via X-Terrapod-Client-Cert header
with Ed25519 certificates signed by the Terrapod CA.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.ids import strip_id_prefix
from terrapod.api.metrics import AUTH_FAILURES
from terrapod.auth.api_tokens import validate_api_token
from terrapod.auth.capabilities import RUN_OVERRIDE, can_override
from terrapod.auth.sessions import (
    Session,
    _should_refresh_session,
    get_session,
    refresh_session,
)
from terrapod.config import settings
from terrapod.db.models import subject_matches as _subject_matches
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger

logger = get_logger(__name__)
security = HTTPBearer(auto_error=False)

# ── Organization ─────────────────────────────────────────────────────────
# Single org, always "default". Organization paths use literal "default"
# in route patterns — no dynamic path parameter.

DEFAULT_ORG = "default"


# Redis cache TTL for API token role resolution (seconds)
_TOKEN_ROLES_CACHE_TTL = 60
_TOKEN_ROLES_PREFIX = "tp:token_roles:"

#: Token kind minted for the HA peer link (#960 phase 2, #1108). Its own class
#: precisely so peer visibility can never be inherited by a user or a runner.
PEER_KIND = "peer"


@dataclass
class AuthenticatedUser:
    """Unified user identity from either sessions or API tokens."""

    email: str
    display_name: str | None
    roles: list[str]  # the principal's UN-attenuated live roles (user_effective input)
    provider_name: str
    auth_method: str  # "session", "api_token", or "runner_token"
    run_id: str | None = None  # Set only for runner_token auth
    #: The Job phase a runner token claims (GHSA-xmrf-hxq9-m59m). `plan` or
    #: `apply` for a token minted with one; **None means the token makes no
    #: claim**, which is what a listener older than the claim produces — read it
    #: as "skip the phase check", never as a mismatch. Only ever set alongside
    #: `run_id`, for runner_token auth.
    run_phase: str | None = None
    # Token kind (#495). For service tokens, `roles` stays the owner's live
    # roles and `pinned_roles` carries the token's own scope; the per-resource
    # min()/detached resolution happens in the resolve_*_for() wrappers, and
    # the kind-attenuated platform-role view is computed by effective_platform_roles().
    kind: str = "interactive"
    pinned_roles: list[str] | None = None
    # The IdP this principal authenticated with, matching
    # `RoleAssignment.provider_name`. NOT the same as `provider_name`, which for a
    # token is the literal "api_token" (the auth METHOD) -- reading that as an IdP
    # is how role resolution ended up provider-blind (GHSA-3m8x-ff8g-7x8c). None
    # for a runner token, and for a credential minted before the provider was
    # recorded; either way it resolves to no roles rather than to all of them.
    identity_provider: str | None = None
    # The IdP subject, where known. Lets a subject-pinned role assignment be matched
    # for this principal; None matches unpinned assignments only.
    identity_subject: str | None = None


def effective_platform_roles(user: AuthenticatedUser) -> set[str]:
    """Kind-attenuated platform-role set for name-based admin/audit gates (#495).

    interactive -> the principal's live roles; service_bound -> live ∩ pinned;
    service_detached -> pinned only. This is a DERIVED view used only by
    platform gates (require_admin etc. + the inline "admin"/"audit" checks);
    it is NEVER substituted for `user.roles`, which the per-resource min()
    needs un-attenuated.
    """
    roles = set(user.roles)
    if user.kind == "service_detached":
        return set(user.pinned_roles or [])
    if user.kind == "service_bound":
        return roles & set(user.pinned_roles or [])
    return roles


def label_reach_roles(user: AuthenticatedUser) -> set[str]:
    """The narrowest defensible role set for a per-resource LABEL grant.

    Neither `user.roles` nor `effective_platform_roles(user)` is right on its own,
    and each is wrong in the opposite direction:

    - `user.roles` is the LIVE set, so for a `service_bound` token it includes roles
      the token was deliberately not pinned to — the pin is defeated.
    - `effective_platform_roles` returns PINNED-only for a `service_detached` token,
      so it includes roles the principal no longer holds.

    The intersection is narrower than both and escapes in neither direction, which is
    what a grant wants. For an interactive principal it is simply the live set.

    `admin` is dropped because a caller that needs the admin bypass asks for it
    explicitly, with the attenuated `effective_platform_roles` view. Leaving it in
    means `rbac_service.check_access` short-circuits to True on it, re-granting
    through the label path exactly the admin a pin had just removed. The other
    built-in names contribute nothing to `check_access`'s allow/deny sets — it
    subtracts them before loading roles — so they are harmless either way.
    """
    roles = set(user.roles)
    if user.kind in ("service_bound", "service_detached"):
        roles &= set(user.pinned_roles or [])
    roles.discard("admin")
    return roles


def _cache_slot(identity_provider: str | None, identity_subject: str | None) -> str:
    """The per-principal slot inside the email-keyed role cache.

    The cache key is the email (five call sites already invalidate by it), so the
    value is a map and this is its key. It must include the subject as well as the
    provider: two principals can share an address at one provider -- which is the
    entire reason subject pinning exists -- so a provider-only slot would serve one
    of them the other's pinned roles.

    NUL-separated because neither a provider name nor a subject can contain it, so
    no pair of distinct principals can collide on one slot.
    """
    return f"{identity_provider}\x00{identity_subject or ''}"


async def _resolve_user_roles(
    db: AsyncSession,
    email: str,
    identity_provider: str | None,
    identity_subject: str | None = None,
) -> list[str]:
    """Resolve a principal's roles: the assignment tables plus what login derived.

    **Both assignment tables are keyed (provider, email), and this must join on
    both.** It used to query on email alone, so a token minted after a login at
    one provider inherited every role assigned to that address under *any*
    provider -- up to platform admin -- which is the whole of
    GHSA-3m8x-ff8g-7x8c. An attacker needed only an account at the weakest
    configured provider, using a victim's address.

    ``identity_provider`` is the IdP the principal authenticated with.
    **None resolves to no roles beyond ``everyone``**: a token minted before the
    column existed cannot be attributed, and picking a provider for it would
    reinstate the hole. Such tokens must be re-minted.

    ``identity_subject`` narrows it further. An assignment may pin itself to one IdP
    subject, which is the stable half of an identity -- it survives the user changing
    their email, and an attacker who acquires the address does not acquire it. A pinned
    assignment matches only that subject; an unpinned one (the normal case, since a
    ``sub`` is opaque and an operator types an address) matches on provider and email as
    before. **An unknown subject therefore matches unpinned assignments only**, which is
    the fail-closed direction.

    Cached in Redis for 60s. The cache key stays ``tp:token_roles:{email}`` and
    the *value* holds a per-provider map, deliberately: five call sites already
    invalidate by that exact key, and adding the provider to the key would mean
    finding and fixing every one of them -- missing one leaves a stale role set
    serving after a demotion, which is the failure this function exists to avoid.
    """
    from terrapod.auth.derived_roles import load_derived_roles
    from terrapod.db.models import PlatformRoleAssignment, RoleAssignment
    from terrapod.redis.client import get_redis_client

    if not email or not identity_provider:
        return ["everyone"] if email else []

    redis = get_redis_client()
    cache_key = _TOKEN_ROLES_PREFIX + email
    cache_slot = _cache_slot(identity_provider, identity_subject)

    cached = await redis.get(cache_key)
    by_provider: dict[str, list[str]] = {}
    if cached is not None:
        try:
            loaded = json.loads(cached)
            # A list is the pre-provider-scoping shape. Discard it rather than
            # reading it: it is the union across providers, which is the bug.
            if isinstance(loaded, dict):
                by_provider = loaded
        except (TypeError, ValueError):
            by_provider = {}
        # Keyed by provider AND subject: two principals can share an address at one
        # provider (that is the whole reason pinning exists), so a provider-only key
        # would serve one of them the other's pinned roles.
        if cache_slot in by_provider:
            return by_provider[cache_slot]

    # Platform roles (admin, audit)
    result = await db.execute(
        select(PlatformRoleAssignment.role_name).where(
            PlatformRoleAssignment.email == email,
            PlatformRoleAssignment.provider_name == identity_provider,
            _subject_matches(PlatformRoleAssignment, identity_subject),
        )
    )
    roles: set[str] = {row[0] for row in result.all()}

    # Custom role assignments
    result = await db.execute(
        select(RoleAssignment.role_name).where(
            RoleAssignment.email == email,
            RoleAssignment.provider_name == identity_provider,
            _subject_matches(RoleAssignment, identity_subject),
        )
    )
    roles.update(row[0] for row in result.all())

    # What the principal's last login derived from its IdP -- groups and
    # `claims_to_roles`. Neither can be re-derived here (a token carries no
    # claims), so without this a claims grant reached the session and not the
    # token: an admin console and a token that was not admin, silently. Written
    # only by a successful login for this exact (provider, subject), already past
    # the platform-role refusal in `sso_service`, and expiring with the idle
    # window that already rejects a bound token whose owner stopped logging in.
    roles.update(await load_derived_roles(identity_provider, email, identity_subject))

    roles.add("everyone")
    role_list = _drop_roles_requiring_external_sso(sorted(roles), identity_provider, email)

    by_provider[cache_slot] = role_list
    await redis.set(cache_key, json.dumps(by_provider), ex=_TOKEN_ROLES_CACHE_TTL)

    return role_list


async def resolve_api_token_roles(db: AsyncSession, api_token) -> list[str]:
    """The live roles an API token's principal holds. ONE producer for four paths.

    `get_current_user`, the SSE authenticator, the package-cache authenticator and
    the OCI authenticator each reconstructed this identically: the bound address,
    the provider, the subject, and `[]` when there is no address. Four copies of
    one rule is how the copies come to disagree -- and #2911 was exactly that one
    layer down, two resolvers reading different sources, so this is not a
    hypothetical tidiness argument here.

    **The unattributable-token warning was on one of the four and is now on all of
    them.** That is a deliberate widening rather than a side effect: the actual
    complaint in #2911 was that an affected operator sees 403s with no way to tell
    what dropped the roles, and three of these paths said nothing at all.
    """
    email = api_token.bound_to or ""
    if not email:
        return []

    if api_token.identity_provider is None:
        # Fails closed to no roles, which is right but undiagnosable from the
        # outside: the caller just starts getting 403s. Name the token so an
        # operator can find and re-mint it. Only reachable for a token minted
        # before the provider was recorded.
        logger.warning(
            "API token has no recorded identity provider; it resolves to no roles",
            token_id=api_token.id,
            bound_to=email,
        )

    return await _resolve_user_roles(
        db, email, api_token.identity_provider, api_token.identity_subject
    )


def _drop_roles_requiring_external_sso(
    roles: list[str], identity_provider: str, email: str
) -> list[str]:
    """Apply ``require_external_sso_for_roles`` to a non-login principal.

    The login path refuses outright (``_enforce_external_sso_requirement`` in
    routers/auth.py), but it only ever saw the session's role set -- so a token
    minted by a local account carried the restricted roles anyway and the policy
    was advisory in practice (GHSA-3m8x-ff8g-7x8c).

    Here the roles are ATTENUATED rather than the request refused. A token is used
    by automation that cannot be prompted to go and log in via SSO, so a blanket
    403 on every call would convert a policy violation into an outage; dropping
    the restricted roles leaves the token doing exactly what it is still entitled
    to. Acting with fewer roles than minted is survivable, acting with more is the
    vulnerability.
    """
    restricted = settings.auth.require_external_sso_for_roles
    if not restricted or identity_provider != "local":
        return roles

    kept = [r for r in roles if r not in restricted]
    if len(kept) != len(roles):
        logger.warning(
            "Dropped roles requiring external SSO from a local principal",
            email=email,
            dropped=sorted(set(roles) - set(kept)),
        )
    return kept


async def _end_of_phase_upload_allowed(request, run_id: str) -> bool:
    """The narrow reprieve a runner needs to finish its own uploads (#2564).

    Three conditions, all of them: the method writes, the path is one of the
    four the runner uses at exit, and the run went terminal within the grace.
    Anything else -- a read, another route, an older run -- is refused exactly
    as before, so what this widens is "may finish writing its own log", not
    "may act".

    Consulted only AFTER `is_run_token_usable` has refused, so the ordinary
    path is unchanged and costs nothing: a live run never reaches here.
    """
    from terrapod.auth.runner_token_state import (
        path_is_grace_eligible,
        terminal_upload_grace_active,
    )

    if request.method not in ("PUT", "POST"):
        return False
    if not path_is_grace_eligible(request.url.path):
        return False
    return await terminal_upload_grace_active(run_id)


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> AuthenticatedUser:
    """Unified auth dependency — checks API tokens, then sessions.

    Priority order:
    1. Bearer token → API token (SHA-256 hash + DB lookup)
    2. Bearer token → Redis session
    3. 401

    Returns AuthenticatedUser with email, roles, auth_method.
    """
    if credentials is not None:
        token = credentials.credentials

        # Try runner token first (HMAC check, then one Redis read — and a single
        # indexed column read only when that misses, see runner_token_state).
        if token.startswith("runtok:"):
            from terrapod.auth.runner_token_state import is_run_token_usable
            from terrapod.auth.runner_tokens import verify_runner_token_claims

            claims = verify_runner_token_claims(token)
            if claims is not None:
                # A signature-valid token for a run that has ended is not a
                # credential (GHSA-xmrf-hxq9-m59m). Checked here rather than per
                # endpoint so it covers everything a runner reaches — the binary
                # cache and provider mirror as much as the artifact routes.
                if not await is_run_token_usable(claims.run_id, db) and not (
                    await _end_of_phase_upload_allowed(request, claims.run_id)
                ):
                    AUTH_FAILURES.labels(method="runner_token", reason="run_not_active").inc()
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Invalid or expired token",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                request.state.user_email = "runner"  # for audit middleware
                return AuthenticatedUser(
                    email="runner",
                    display_name="Runner Job",
                    roles=["everyone"],
                    provider_name="runner_token",
                    auth_method="runner_token",
                    run_id=claims.run_id,
                    run_phase=claims.phase,
                )

        # Try API token (fast hash + indexed DB lookup)
        api_token = await validate_api_token(db, token)
        if api_token is not None:
            # A peer token is NOT a user (#960 phase 3, #1110). It is unbound,
            # so it resolves to no roles and fails every RBAC check — but a
            # handful of endpoints require only "some authenticated principal"
            # (creating a workspace, for one), and a peer would satisfy those.
            # Peer credentials are accepted by `get_peer_identity` and nowhere
            # else; refusing here is what makes that true.
            if api_token.kind == PEER_KIND:
                raise HTTPException(status_code=401, detail="Not authenticated")

            # Resolve roles from DB (cached in Redis for 60s)
            email = api_token.bound_to or ""
            roles = await resolve_api_token_roles(db, api_token)

            request.state.user_email = email  # for audit middleware
            return AuthenticatedUser(
                email=email,
                display_name=None,
                roles=roles,
                provider_name="api_token",
                auth_method="api_token",
                identity_provider=api_token.identity_provider,
                identity_subject=api_token.identity_subject,
                kind=api_token.kind,
                pinned_roles=api_token.pinned_roles,
            )

        # Try session (Redis lookup)
        session = await get_session(token)
        if session is not None:
            # Sliding window: refresh TTL on activity (rate-limited to every 5 min)
            if _should_refresh_session(session):
                new_expires = await refresh_session(token, session)
                request.state.session_expires_at = new_expires

            request.state.user_email = session.email  # for audit middleware
            return AuthenticatedUser(
                email=session.email,
                display_name=session.display_name,
                roles=session.roles,
                provider_name=session.provider_name,
                auth_method="session",
                identity_provider=session.provider_name,
                identity_subject=session.subject,
            )

    if credentials is not None:
        _tok = credentials.credentials
        if _tok.startswith("runtok:"):
            AUTH_FAILURES.labels(method="runner_token", reason="invalid_or_expired").inc()
        else:
            AUTH_FAILURES.labels(method="bearer", reason="invalid_or_expired").inc()
    else:
        AUTH_FAILURES.labels(method="none", reason="missing").inc()

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def authenticate_request(request: Request) -> AuthenticatedUser:
    """Authenticate a request using a short-lived DB session.

    Unlike get_current_user (which uses Depends(get_db) and holds the session
    for the request lifetime), this function creates and closes its own session.
    Use this in SSE endpoints to avoid holding DB connections for the entire
    stream duration.
    """
    from terrapod.db.session import get_db_session

    # Extract bearer token from Authorization header
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = auth_header[7:]  # strip "Bearer "

    # Try runner token first. Its own short-lived session for the run-state
    # check, so nothing is held across an SSE stream.
    if token.startswith("runtok:"):
        from terrapod.auth.runner_token_state import is_run_token_usable_on_its_own_session
        from terrapod.auth.runner_tokens import verify_runner_token_claims

        claims = verify_runner_token_claims(token)
        if claims is not None:
            if not await is_run_token_usable_on_its_own_session(claims.run_id):
                AUTH_FAILURES.labels(method="runner_token", reason="run_not_active").inc()
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            request.state.user_email = "runner"
            return AuthenticatedUser(
                email="runner",
                display_name="Runner Job",
                roles=["everyone"],
                provider_name="runner_token",
                auth_method="runner_token",
                run_id=claims.run_id,
                run_phase=claims.phase,
            )

    # Try API token and session with a short-lived DB session
    async with get_db_session() as db:
        api_token = await validate_api_token(db, token)
        if api_token is not None:
            # A peer is not a user — see the note in get_current_user.
            if api_token.kind == PEER_KIND:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            email = api_token.bound_to or ""
            roles = await resolve_api_token_roles(db, api_token)
            request.state.user_email = email
            return AuthenticatedUser(
                email=email,
                display_name=None,
                roles=roles,
                provider_name="api_token",
                auth_method="api_token",
                identity_provider=api_token.identity_provider,
                identity_subject=api_token.identity_subject,
                kind=api_token.kind,
                pinned_roles=api_token.pinned_roles,
            )

    # Try session (Redis only — no DB needed)
    session = await get_session(token)
    if session is not None:
        if _should_refresh_session(session):
            new_expires = await refresh_session(token, session)
            request.state.session_expires_at = new_expires
        request.state.user_email = session.email
        return AuthenticatedUser(
            email=session.email,
            display_name=session.display_name,
            roles=session.roles,
            provider_name=session.provider_name,
            auth_method="session",
            identity_provider=session.provider_name,
            identity_subject=session.subject,
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _require_signed_by_a_trusted_ca(cert) -> None:
    """Refuse a certificate no CA this node trusts signed (#2602).

    ONE function called from both auth paths, for the reason `_enforce_listener_pop`
    gives: a check that lives in one entry point and not its sibling is enforced only
    where someone happens to be looking. These two blocks were already identical
    copies, which is how they would have come to disagree about a trust SET.

    Tries each trusted CA in turn and accepts the first that verifies. Outside a
    rotation window there is exactly one, so the common path is a single verify.

    **A failure for any reason means "not this CA", not "stop."** The breadth is
    belt-and-braces rather than load-bearing, and the measurement is worth recording
    because the obvious guess is wrong: a cross-algorithm mismatch raises
    `InvalidSignature` in BOTH directions -- an ML-DSA CA against an Ed25519
    certificate and the reverse -- so narrowing this to `InvalidSignature` would work
    for a rotation between algorithms. What the breadth covers is the unmeasured
    rest: a malformed certificate, a key type a future build does not expect. Those
    mean "this CA did not sign it", which is the same answer, and letting one
    propagate would turn a 401 into a 500 on an authentication path.
    """
    from terrapod.auth.ca import trusted_cas

    for candidate in trusted_cas():
        try:
            candidate.ca_cert.public_key().verify(cert.signature, cert.tbs_certificate_bytes)
            return
        except Exception:  # noqa: S112 - see the docstring: this means "not this CA"
            continue
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Certificate not signed by this CA",
    )


async def _enforce_listener_pop(request: "Request", cert=None, *, public_key=None) -> None:
    """Require the caller to hold the private key behind `cert` or `public_key`.

    Called from BOTH listener auth paths — `authenticate_listener` (the SSE one,
    which cannot use yield-dependencies) and `get_listener_identity` (everything
    else) — and from `_identity_from_fingerprint`, which both of those delegate to.
    It is one function on purpose: every check those paths perform before this point
    is satisfied by material that is PUBLIC and travels on the request, so a path
    that skipped this would accept a replayed header indefinitely while looking
    fully authenticated. A guard that lives in one entry point and not its sibling
    is enforced only where someone happens to be looking.

    It takes either form rather than being split in two **for that same reason**.
    A request authenticating on a fingerprint (#2602) carries no certificate, so it
    has only the key the API recorded at issuance; giving that path its own gate
    would be the drift this function exists to prevent, one name later.
    """
    from terrapod.auth.listener_pop import (
        NONCE_HEADER,
        SIGNATURE_HEADER,
        TIMESTAMP_HEADER,
        ProofOfPossessionError,
        verify_request_with_key,
    )
    from terrapod.config import settings

    if (cert is None) == (public_key is None):
        # Not reachable from either caller, and a programming error rather than a
        # request problem -- so it raises rather than refusing a caller who did
        # nothing wrong. Both-or-neither would otherwise silently verify against
        # whichever happened to be set.
        raise ValueError("_enforce_listener_pop takes exactly one of cert, public_key")
    if not settings.agent_pools.require_listener_proof_of_possession:
        return
    h = request.headers
    try:
        await verify_request_with_key(
            cert.public_key() if cert is not None else public_key,
            method=request.method,
            path=request.url.path,
            timestamp=h.get(TIMESTAMP_HEADER.lower(), ""),
            nonce=h.get(NONCE_HEADER.lower(), ""),
            signature=h.get(SIGNATURE_HEADER.lower(), ""),
            subject="this certificate" if cert is not None else "the registered key",
        )
    except ProofOfPossessionError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Listener proof of possession failed: {exc}",
        ) from None


#: The header a listener may send INSTEAD of its whole certificate (#2602).
#:
#: The certificate was doing three jobs at once: naming the principal through its
#: Subject CN, being the credential by having a registered fingerprint, and carrying
#: the public key proof-of-possession verifies against. The API issued it and can
#: record all three, so none of them needs the certificate itself on the wire — and
#: at ~10 KB for an ML-DSA-65 certificate, sending it on every request is what stands
#: between Terrapod and a post-quantum CA (nginx's default per-header buffer is 8 KB).
FINGERPRINT_HEADER = "X-Terrapod-Client-Cert-Fingerprint"


async def _identity_from_fingerprint(request: "Request", fingerprint: str) -> "ListenerIdentity":
    """Authenticate on a fingerprint alone, against what we recorded at issuance.

    Shared by both auth paths rather than written in each, for the reason given on
    `_enforce_listener_pop`.

    What this does NOT do, and why it is not a weakening: it never verifies a CA
    signature, because there is no certificate in the request to verify and the
    record exists only because THIS API issued one. Checking our own signature over
    material we are holding would be checking our own arithmetic. It also never
    parses X.509 from the request at all, which removes attacker-supplied ASN.1 from
    the authentication path — a narrowing, not a widening.

    What it keeps: expiry is checked against the recorded `not_after` by the same
    clock the certificate path uses, rather than being left to the Redis TTL. The TTL
    carries 60s of deliberate slack for clock skew, so leaning on it would make the
    auth boundary a property of the cache instead of the certificate.
    """
    import base64 as _b64
    import datetime as dt

    from cryptography.hazmat.primitives.serialization import load_der_public_key

    from terrapod.services import agent_pool_service

    record = await agent_pool_service.lookup_certificate(fingerprint)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate fingerprint not registered",
        )

    try:
        not_after = dt.datetime.fromisoformat(record["not_after"])
    except (KeyError, ValueError):
        # A record we wrote is unreadable, so we cannot say when it stops being
        # valid. Refusing is the only safe reading of that.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate record is unreadable",
        ) from None
    if dt.datetime.now(dt.UTC) > not_after:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate expired or not yet valid",
        )

    listener = await agent_pool_service.get_listener(uuid.UUID(record["listener_id"]))
    if listener is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No listener registered for this certificate",
        )

    try:
        public_key = load_der_public_key(_b64.b64decode(record["public_key"]))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate record is unreadable",
        ) from None

    await _enforce_listener_pop(request, public_key=public_key)

    return ListenerIdentity(
        listener_id=uuid.UUID(record["listener_id"]),
        name=listener.get("name", ""),
        pool_id=uuid.UUID(listener["pool_id"]),
        certificate_fingerprint=fingerprint,
        certificate_expires_at=None,  # not needed for auth
    )


async def authenticate_listener(request: Request) -> "ListenerIdentity":
    """Authenticate a listener via certificate, looking up identity in Redis.

    Like authenticate_request but for certificate-based listener auth.
    Used in SSE endpoints to avoid holding DB connections.
    """
    import base64
    import datetime as dt

    from cryptography import x509

    from terrapod.auth.ca import get_certificate_fingerprint
    from terrapod.services import agent_pool_service

    fingerprint_header = request.headers.get(FINGERPRINT_HEADER.lower())
    if fingerprint_header:
        return await _identity_from_fingerprint(request, fingerprint_header.strip())

    cert_header = request.headers.get("x-terrapod-client-cert")
    if not cert_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"{FINGERPRINT_HEADER} or X-Terrapod-Client-Cert header required",
        )

    try:
        cert_pem = base64.b64decode(cert_header)
        cert = x509.load_pem_x509_certificate(cert_pem)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid certificate encoding",
        ) from None

    # Verify the signature against every CA this node trusts -- one outside a
    # rotation window, two while a rotation is in flight.
    _require_signed_by_a_trusted_ca(cert)

    # Check expiry
    now = dt.datetime.now(dt.UTC)
    if now > cert.not_valid_after_utc or now < cert.not_valid_before_utc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate expired or not yet valid",
        )

    # Extract CN
    cn = cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
    if not cn:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate has no Common Name",
        )
    listener_name = cn[0].value

    # Redis lookup (no DB session needed)
    listener = await agent_pool_service.get_listener_by_name(listener_name)
    if listener is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"No listener registered with name '{listener_name}'",
        )

    fingerprint = get_certificate_fingerprint(cert)
    if not await agent_pool_service.is_fingerprint_valid(
        listener["id"], fingerprint, listener=listener
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate fingerprint not registered",
        )

    await _enforce_listener_pop(request, cert)

    return ListenerIdentity(
        listener_id=uuid.UUID(listener["id"]),
        name=listener.get("name", listener_name),
        pool_id=uuid.UUID(listener["pool_id"]),
        certificate_fingerprint=fingerprint,
        certificate_expires_at=None,  # not needed for auth
    )


def require_non_runner(
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """Reject runner tokens — use on endpoints runners must not access.

    Runner tokens are scoped to artifact/cache operations only. This
    dependency blocks them from resource creation and management endpoints.
    """
    if user.auth_method == "runner_token":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Runner tokens cannot access this endpoint",
        )
    return user


async def get_current_session(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Session:
    """Dependency to get the current authenticated session (sessions only).

    Does NOT check API tokens — use get_current_user for unified auth.
    """
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials
    session = await get_session(token)

    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Sliding window: refresh TTL on activity (rate-limited to every 5 min)
    if _should_refresh_session(session):
        await refresh_session(token, session)

    return session


async def require_admin(
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """Dependency to require admin role (kind-attenuated for service tokens)."""
    if "admin" not in effective_platform_roles(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return user


async def require_admin_or_audit(
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """Dependency to require admin or audit role (kind-attenuated for service tokens)."""
    if not ({"admin", "audit"} & effective_platform_roles(user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin or audit access required",
        )
    return user


def require_override(caps: frozenset[str] | set[str]) -> None:
    """Refuse a gate override unless `caps` holds `run:override`."""
    if not can_override(caps):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires '{RUN_OVERRIDE}' capability on workspace",
        )


def require_runner_for_run(
    user: AuthenticatedUser, run_id: str, *, phase: str | tuple[str, ...] | None = None
) -> None:
    """Reject the request unless the caller is a runner-token authenticated
    for this exact run — and, where ``phase`` is given, for that phase.

    Used by runner-protocol endpoints (artifact upload/download, OPA
    policy bundle/results) so a leaked token from one run can't drive
    actions on another. Not a FastAPI dependency — call it inside the
    handler with the path's ``run_id`` after resolving the user.

    ``phase`` is the Job phase this endpoint belongs to — ``plan``, ``apply`` or
    ``configure`` — and is passed only where the endpoint genuinely belongs to
    one. A run has a Job per phase and each gets its own token, so without it a
    plan-phase token drove the apply-phase routes and vice versa
    (GHSA-xmrf-hxq9-m59m): a speculative pull-request plan's own token could
    post an apply result or an apply log.

    **A TUPLE means "any of these", for an endpoint that genuinely serves more
    than one phase.** The OPA policy bundle and results are the case: the same
    two endpoints are driven by the plan-phase Job and, since #2435, by the
    configure-phase Job as well. Before the tuple they asked for ``"plan"``
    alone, so every configure 403'd — and the fix must not be `phase=None`,
    which would hand the apply phase a route it has no business on and give
    back the GHSA this parameter exists for. Name the phases that genuinely
    drive the endpoint and no others.

    **A token carrying no phase claim passes any phase.** That is a listener
    older than the claim, and refusing it would break every run on a lagging
    listener image for a defence in depth — the run-scoping above still holds,
    and `upload_state` keeps its own plan-only guard. Absence is "no claim", not
    "wrong claim".
    """
    if user.auth_method != "runner_token":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Runner token required",
        )
    # Compare the two ids in the same spelling. The token carries a bare uuid
    # (`runner_tokens.generate_runner_token` stores `str(run_id)`), while the
    # path may carry `run-{uuid}` -- every other run endpoint accepts both, so
    # a prefixed id reaching here used to be rejected as "not scoped to this
    # run", which reads as a security failure rather than a spelling one
    # (#1699). Normalising both sides only widens what is accepted: the token
    # must still name the same run.
    if strip_id_prefix(user.run_id or "", "run-") != strip_id_prefix(run_id, "run-"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token not scoped to this run",
        )
    if phase is not None and user.run_phase is not None:
        allowed = (phase,) if isinstance(phase, str) else tuple(phase)
        if user.run_phase not in allowed:
            named = " or ".join(allowed)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Token not scoped to the {named} phase of this run",
            )


# ── Listener Certificate Auth ────────────────────────────────────────────


@dataclass
class ListenerIdentity:
    """Authenticated listener identity from certificate auth."""

    listener_id: uuid.UUID
    name: str
    pool_id: uuid.UUID
    certificate_fingerprint: str
    certificate_expires_at: datetime | None


async def get_listener_identity(
    request: Request,
    x_terrapod_client_cert: str = Header(None),
    x_terrapod_client_cert_fingerprint: str = Header(None),
) -> ListenerIdentity:
    """Authenticate a runner listener, by fingerprint or by certificate.

    **Preferred: `X-Terrapod-Client-Cert-Fingerprint`** (#2602). The API issued the
    certificate and recorded its public key and expiry, so a fingerprint is enough to
    resolve the principal and verify proof of possession — see
    `_identity_from_fingerprint`.

    **Still accepted: `X-Terrapod-Client-Cert`**, the base64 PEM certificate, which is
    what a listener older than the fingerprint support sends. We then:
    1. Decode and parse the certificate
    2. Verify it was signed by our CA
    3. Check it hasn't expired
    4. Extract the CN and look up the listener in Redis
    5. Verify the certificate fingerprint matches

    Both are accepted for as long as the support window requires, because there is no
    capability negotiation in the listener protocol to switch on. A listener learns
    which form to send from the join and renew responses, so the choice travels with
    the identity rather than needing an upgrade order.
    """
    # isinstance, not truthiness: called through FastAPI the default is None, but
    # called DIRECTLY -- which the tests and any internal caller do -- an unsupplied
    # `Header(None)` parameter is the `Header` SENTINEL OBJECT, which is truthy and
    # has no `.strip`. Truthiness here turns every such call into an AttributeError
    # raised from inside the authentication path.
    fp_header = x_terrapod_client_cert_fingerprint
    if isinstance(fp_header, str) and fp_header.strip():
        return await _identity_from_fingerprint(request, fp_header.strip())

    if not x_terrapod_client_cert:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"{FINGERPRINT_HEADER} or X-Terrapod-Client-Cert header required",
        )

    import base64

    from cryptography import x509

    from terrapod.auth.ca import get_certificate_fingerprint
    from terrapod.services import agent_pool_service

    try:
        cert_pem = base64.b64decode(x_terrapod_client_cert)
        cert = x509.load_pem_x509_certificate(cert_pem)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid certificate encoding",
        ) from None

    # See the sibling path: one shared check, against the whole trust set.
    _require_signed_by_a_trusted_ca(cert)

    # Check expiry
    import datetime as dt

    now = dt.datetime.now(dt.UTC)
    if now > cert.not_valid_after_utc or now < cert.not_valid_before_utc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate expired or not yet valid",
        )

    # Extract CN
    cn = cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
    if not cn:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate has no Common Name",
        )
    listener_name = cn[0].value

    # Redis lookup (no DB session needed)
    listener = await agent_pool_service.get_listener_by_name(listener_name)
    if listener is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"No listener registered with name '{listener_name}'",
        )

    # Verify fingerprint match
    fingerprint = get_certificate_fingerprint(cert)
    if not await agent_pool_service.is_fingerprint_valid(
        listener["id"], fingerprint, listener=listener
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Certificate fingerprint not registered",
        )

    await _enforce_listener_pop(request, cert)

    return ListenerIdentity(
        listener_id=uuid.UUID(listener["id"]),
        name=listener.get("name", listener_name),
        pool_id=uuid.UUID(listener["pool_id"]),
        certificate_fingerprint=fingerprint,
        certificate_expires_at=None,  # not needed for auth
    )


@dataclass
class PeerIdentity:
    """The other node in an HA pair, authenticated over the peer link."""

    client_id: str
    token_id: str


async def get_peer_identity(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> PeerIdentity:
    """Authenticate the peer node, and only the peer node (#960 phase 3, #1110).

    The replication endpoints are the one place a ``peer`` token is accepted.
    Everything else refuses it outright — a peer may read entities an ordinary
    user could not (resolved sensitive variables among them), so the identity is
    deliberately not expressible in terms of roles that could be granted to a
    person by accident.
    """
    # A deployment that has not declared peering accepts no peer identity, even
    # if a credential row survives from one that was torn down (#1169). Config
    # expresses intent; withdrawing it withdraws the capability, rather than
    # leaving a forgotten credential with full read of decrypted variables.
    if not settings.ha.peering_configured:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    api_token = await validate_api_token(db, auth_header[7:])
    if api_token is None or api_token.kind != PEER_KIND:
        # Deliberately the same response either way: an unknown token and a
        # valid-but-non-peer token are indistinguishable to the caller.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    request.state.user_email = "peer"  # for audit middleware
    # `created_by` is "oauth-client:<client_id>", set by the client_credentials
    # grant — the only thing that mints a peer token.
    created_by = api_token.created_by or ""
    client_id = created_by.removeprefix("oauth-client:")
    return PeerIdentity(client_id=client_id, token_id=str(api_token.id))
