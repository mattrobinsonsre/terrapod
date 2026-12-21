"""API token management for terraform CLI and automation.

API tokens are long-lived Bearer tokens stored as SHA-256 hashes in PostgreSQL.
The raw token value is only available at creation time. Lookup is by hash
(indexed column) on every request.

Token format: {random_id}.tpod.{random_secret}

Three kinds (#495): interactive (terraform login / UI), service_bound
(user-bound automation; effective perms = min(pinned, owner live)),
service_detached (admin-managed M2M; absolute pinned perms). Expiry is
kind-aware (separate caps) and basis-aware (rotated_at or created_at);
user-bound tokens are subject to idle-login rejection.
"""

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.auth.recent_users import user_seen_within_window
from terrapod.config import settings
from terrapod.db.models import APIToken, User, now_utc
from terrapod.logging_config import get_logger

logger = get_logger(__name__)

# Minimum interval between last_used_at updates (seconds).
# Avoids a DB write on every single API request.
LAST_USED_UPDATE_INTERVAL = 60

# Service tokens ALWAYS expire — if the service cap is misconfigured to 0
# ("no limit"), fall back to this so a service token is never unbounded (#495).
_SERVICE_TTL_FALLBACK_HOURS = 8760

_USER_BOUND_KINDS = ("interactive", "service_bound")
_SERVICE_KINDS = ("service_bound", "service_detached")


#: The `at-` prefix is part of the stored primary key here, not something a
#: serializer adds -- so it appears both when minting an id and when looking
#: one up, and the two must not drift.
_ID_PREFIX = "at-"


def _generate_token_id() -> str:
    """Generate a token ID in the format 'at-{random}'."""
    return f"{_ID_PREFIX}{secrets.token_hex(8)}"


def _generate_raw_token() -> str:
    """Generate a raw token in the format '{random_id}.tpod.{random_secret}'."""
    random_id = secrets.token_urlsafe(12)
    random_secret = secrets.token_urlsafe(32)
    return f"{random_id}.tpod.{random_secret}"


def hash_token(raw_token: str) -> str:
    """SHA-256 hash a raw token for storage."""
    return hashlib.sha256(raw_token.encode()).hexdigest()


def effective_service_token_cap_hours() -> int:
    """The service-kind cap, with the non-positive fallback already applied.

    One producer, because two callers must agree about it: `_max_ttl_hours_for_kind`,
    which interprets a stored token, and the OIDC grant write boundary, which refuses a
    per-grant TTL above it. Two copies of `cap if cap > 0 else FALLBACK` is how they come
    to disagree about what "no limit" means for a kind that always expires (#495).
    """
    cap = settings.auth.service_token_max_ttl_hours
    return cap if cap > 0 else _SERVICE_TTL_FALLBACK_HOURS


def _max_ttl_hours_for_kind(kind: str) -> int:
    """Max-lifetime cap (hours) for a token kind.

    Service kinds use a separate (longer) cap and ALWAYS expire — a `0`
    ("no limit") is never honoured for them. Interactive keeps the historic
    `0 = no limit` behaviour.
    """
    if kind in _SERVICE_KINDS:
        return effective_service_token_cap_hours()
    return settings.auth.api_token_max_ttl_hours


def token_expires_at(token: APIToken) -> datetime | None:
    """When the token expires, or None if it never does.

    Expiry basis is ``rotated_at or created_at`` so rotation resets the clock.
    ``lifespan_seconds`` wins where it is set, then ``lifespan_hours`` -- and
    **either is CLAMPED to the kind's cap** (#2890), so a per-token lifespan can
    only ever shorten, never reach past the operator's maximum. That is what AWS
    (``DurationSeconds`` against the role's ``MaxSessionDuration``) and Vault
    (``token_ttl`` against the mount maximum) both do.

    Clamped HERE, at interpretation, not only at the write. Every writer already
    clamps -- ``create_api_token`` has since per-token lifespans existed -- so this
    changes nothing for a row written through any path that exists. What it
    reaches is the two a write-time check cannot: a row stored before the
    operator LOWERED the cap, and a row written around the API by a migration or
    by hand. The first is the one an operator meets: tightening
    ``api_token_max_ttl_hours`` now binds tokens that were minted under the old
    one, which is what a maximum is for and is what the setting's own description
    promises.

    A cap of 0 is the documented "no limit" and clamps nothing. None is only
    returned for interactive tokens when the cap is 0 and no per-token lifespan
    is set.
    """
    cap = _max_ttl_hours_for_kind(token.kind)
    # Seconds first, and ONLY when set: every row written before `lifespan_seconds`
    # existed has it NULL and takes exactly the path it took before, so no token's expiry
    # moves. A non-positive value falls through to the hours path and then to the `ttl <= 0`
    # rescue below, the same way a non-positive `lifespan_hours` does (GHSA-4frx).
    if token.lifespan_seconds is not None and token.lifespan_seconds > 0:
        basis = token.rotated_at or token.created_at
        seconds = token.lifespan_seconds
        if cap > 0:
            seconds = min(seconds, cap * 3600)
        return basis + timedelta(seconds=seconds)
    ttl = token.lifespan_hours if token.lifespan_hours is not None else cap
    if cap > 0:
        ttl = min(ttl, cap)
    # GHSA-4frx-7xrc-c96g. A non-positive per-token lifespan falls back to the
    # kind's cap for EVERY kind, not just service kinds. It used to be rescued
    # only for service tokens, so `lifespan_hours = 0` on an interactive token
    # reached the `ttl <= 0` branch below and minted one that never expires --
    # defeating the maximum-TTL cap through the field meant to be bounded by it.
    #
    # Applied here, at interpretation, rather than only at the write: that bounds
    # rows already stored with a non-positive value, which a create-time check
    # alone cannot reach.
    if ttl <= 0:
        ttl = cap
    if ttl <= 0:
        # Only an operator's own `auth.api_token_max_ttl_hours = 0` -- the
        # documented "no limit" -- gets here now.
        return None
    basis = token.rotated_at or token.created_at
    return basis + timedelta(hours=ttl)


async def create_api_token(
    db: AsyncSession,
    *,
    bound_to: str | None,
    created_by: str,
    identity_provider: str | None = None,
    identity_subject: str | None = None,
    kind: str = "interactive",
    description: str = "",
    lifespan_hours: int | None = None,
    lifespan_seconds: int | None = None,
    pinned_roles: list[str] | None = None,
) -> tuple[APIToken, str]:
    """Create an API token. Returns (model, raw_token_value).

    The raw token value is only available at creation time. ``bound_to`` is
    the owning identity (None for detached); ``created_by`` is the minter
    (audit). ``lifespan_seconds`` takes precedence over ``lifespan_hours`` where both are
    supplied; see `token_expires_at`, and note #2890 -- the kind's cap is a DEFAULT there
    rather than a maximum, so a caller supplying either must clamp for itself.

    ``identity_provider`` is the IdP of the OWNING identity, and role resolution
    joins on it (GHSA-3m8x-ff8g-7x8c): assignments are keyed (provider, email), so
    without it a token inherited every role assigned to that address under any
    provider. Leaving it None is safe but inert -- such a token resolves to no
    roles at all -- so pass it whenever the owner's provider is actually known.
    """
    raw_token = _generate_raw_token()
    token_id = _generate_token_id()

    cap = _max_ttl_hours_for_kind(kind)
    if lifespan_hours is not None and lifespan_hours <= 0:
        # Stored as "unset" so the kind's cap applies, rather than persisting a
        # value whose only possible readings are "never expires" or "already
        # expired". The router should refuse it outright; this is the floor that
        # does not depend on which caller reached us.
        lifespan_hours = None
    if lifespan_hours is not None and cap > 0:
        lifespan_hours = min(lifespan_hours, cap)

    api_token = APIToken(
        id=token_id,
        token_hash=hash_token(raw_token),
        description=description,
        kind=kind,
        bound_to=bound_to,
        created_by=created_by,
        identity_provider=identity_provider,
        identity_subject=identity_subject,
        pinned_roles=pinned_roles,
        lifespan_hours=lifespan_hours,
        # Seconds wins over hours where both are set; `token_expires_at` prefers it.
        # Threaded explicitly rather than derived from hours, because the two mean
        # different things to a caller: hours is the historical field every existing
        # caller sets, and seconds exists so a caller can express a sub-hour lifetime
        # at all -- which no token this platform mints could do before.
        lifespan_seconds=lifespan_seconds,
    )

    db.add(api_token)
    await db.flush()

    logger.info(
        "API token created",
        token_id=token_id,
        kind=kind,
        bound_to=bound_to,
        created_by=created_by,
        lifespan_hours=lifespan_hours,
        lifespan_seconds=lifespan_seconds,
    )

    return api_token, raw_token


async def _bound_token_owner_active(db: AsyncSession, email: str | None) -> bool:
    """Whether a user-bound token's owner is still valid (#495).

    Rejected when: no owner; a local ``users`` row exists and is inactive;
    or the idle-login window has lapsed (no ``tp:user_seen`` marker). SSO
    identities have no ``users`` row, so an absent row is NOT a rejection —
    the idle window is what offboards them.
    """
    if not email:
        return False

    # Local-account deactivation (only local users have a row + is_active).
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is not None and not user.is_active:
        return False

    # Idle-login window (disabled when bound_token_idle_days == 0).
    if settings.auth.bound_token_idle_days > 0:
        if not await user_seen_within_window(email):
            return False

    return True


async def validate_api_token(db: AsyncSession, raw_token: str) -> APIToken | None:
    """Validate a Bearer token against the database.

    SHA-256 hash the token, look up by hash. Check kind-aware expiry, then
    idle-login rejection for user-bound tokens (detached are exempt). Update
    last_used_at (rate-limited to once per minute).
    """
    token_hash = hash_token(raw_token)

    result = await db.execute(select(APIToken).where(APIToken.token_hash == token_hash))
    api_token = result.scalar_one_or_none()

    if api_token is None:
        return None

    now = now_utc()
    expiry = token_expires_at(api_token)
    if expiry is not None and now > expiry:
        logger.debug("API token expired", token_id=api_token.id)
        return None

    # Idle-login rejection — user-bound tokens only; detached are exempt.
    if api_token.kind in _USER_BOUND_KINDS:
        if not await _bound_token_owner_active(db, api_token.bound_to):
            logger.debug("API token rejected: owner idle or inactive", token_id=api_token.id)
            return None

    # Update last_used_at (rate-limited). Driven off last_used_at, never rotated_at.
    should_update = (
        api_token.last_used_at is None
        or (now - api_token.last_used_at).total_seconds() > LAST_USED_UPDATE_INTERVAL
    )
    if should_update:
        await db.execute(
            update(APIToken).where(APIToken.id == api_token.id).values(last_used_at=now)
        )

    return api_token


async def list_user_tokens(db: AsyncSession, email: str) -> list[APIToken]:
    """List a user's own tokens.

    Filters on ``bound_to == email``, so detached tokens (bound_to NULL) are
    naturally excluded from any per-user view.
    """
    result = await db.execute(
        select(APIToken).where(APIToken.bound_to == email).order_by(APIToken.created_at.desc())
    )
    return list(result.scalars().all())


async def list_all_tokens(db: AsyncSession, kind: str | None = None) -> list[APIToken]:
    """List all API tokens (admin use), optionally filtered by kind."""
    stmt = select(APIToken).order_by(APIToken.created_at.desc())
    if kind:
        stmt = stmt.where(APIToken.kind == kind)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_expiring_service_tokens(
    db: AsyncSession,
    caller_email: str,
    is_admin: bool,
    within_days: int,
) -> list[APIToken]:
    """Service tokens nearing expiry, scoped to the caller (#495).

    Every caller sees their own ``service_bound`` tokens; admins additionally
    see all ``service_detached`` tokens. Single query for the in-scope
    candidates, then the kind-aware expiry filter is applied in Python (no
    per-token query).
    """
    conds = [(APIToken.bound_to == caller_email) & (APIToken.kind == "service_bound")]
    if is_admin:
        conds.append(APIToken.kind == "service_detached")

    result = await db.execute(select(APIToken).where(or_(*conds)))
    candidates = result.scalars().all()

    threshold = now_utc() + timedelta(days=within_days)
    expiring = []
    for token in candidates:
        expiry = token_expires_at(token)
        if expiry is not None and expiry <= threshold:
            expiring.append(token)
    expiring.sort(key=lambda t: token_expires_at(t) or now_utc())
    return expiring


async def get_token_by_id(db: AsyncSession, token_id: str) -> APIToken | None:
    """Get a token by its public ID, prefixed or bare.

    The `at-` prefix is part of the stored primary key here rather than added
    at serialization, so tolerance means normalising *up* -- adding the prefix
    when it is missing, not stripping it. A bare uuid previously matched no
    row and read as "no such token" (#1699).
    """
    if not token_id.startswith(_ID_PREFIX):
        token_id = f"{_ID_PREFIX}{token_id}"
    result = await db.execute(select(APIToken).where(APIToken.id == token_id))
    return result.scalar_one_or_none()


async def rotate_token(db: AsyncSession, token_id: str) -> tuple[APIToken, str] | None:
    """Roll a token's secret and reset its expiry clock (#495).

    Single-row UPDATE: new hash + ``rotated_at = now`` (the expiry basis),
    keeping the same kind/binding/scope/description. Returns (model,
    raw_token) or None if the token doesn't exist. The old secret is invalid
    immediately. Authorization is enforced by the caller.
    """
    token = await get_token_by_id(db, token_id)
    if token is None:
        return None

    raw_token = _generate_raw_token()
    token.token_hash = hash_token(raw_token)
    token.rotated_at = now_utc()
    await db.flush()

    logger.info("API token rotated", token_id=token_id, kind=token.kind)
    return token, raw_token


async def revoke_token(db: AsyncSession, token_id: str) -> bool:
    """Revoke (delete) an API token by ID.

    Returns True if the token existed, False if not found.
    """
    result = await db.execute(select(APIToken).where(APIToken.id == token_id))
    api_token = result.scalar_one_or_none()

    if api_token is None:
        return False

    await db.delete(api_token)
    await db.flush()

    logger.info("API token revoked", token_id=token_id)
    return True


async def revoke_all_for_user(db: AsyncSession, email: str) -> int:
    """Revoke (delete) every token bound to an identity (urgent offboarding, #495).

    Detached tokens (``bound_to`` NULL) are untouched. Returns the number of
    tokens removed. The caller is responsible for invalidating the cached roles
    for the email after commit.

    Deleted through the ORM, one row at a time, NOT as a bulk Core DELETE. The
    replication outbox hook reads ``session.deleted``, which a bulk statement
    never populates — so a bulk delete revoked the tokens locally and emitted
    no event, leaving them live on the standby indefinitely. `api_tokens` is a
    replicated class precisely so an offboarded person's token cannot come back
    at a failover; a silent revocation is the failure that rule exists to stop.
    Offboarding is rare and a person holds few tokens, so the per-row cost is
    irrelevant next to that.
    """
    rows = (await db.execute(select(APIToken).where(APIToken.bound_to == email))).scalars().all()
    for row in rows:
        await db.delete(row)
    await db.flush()
    count = len(rows)
    logger.info("Revoked all tokens for user", email=email, count=count)
    return count
