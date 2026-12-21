"""The roles a login derived from its IdP, held where the token path can read them.

Role resolution has two halves that do not see the same thing. `process_login`
holds the identity, so it can read IdP groups and run the `claims_to_roles`
rules; `_resolve_user_roles` reconstructs a principal from a stored token row,
where no claim exists to evaluate. The assignment tables are the only source
both reach, so a `claims_to_roles` grant reached a session and not a token --
an admin console and a token that was not admin, silently.

So the login writes what it derived, and the token path reads it. Two properties
make that safe rather than a second authority on who is admin:

- **It is a cache of a decision, not the decision.** Only a successful login for
  that exact identity writes it, and it holds exactly what that login resolved
  from sources 1 and 2 -- which is already past the platform-role refusal in
  `sso_service`, so an IdP group named `admin` is no more grantable here than
  there.
- **Staleness is bounded by a window that already exists.** The TTL is the idle
  window, the same one `mark_user_seen` refreshes on every login and
  `api_tokens` enforces: a user-bound token whose owner has not logged in within
  it is rejected outright. A derived role therefore cannot outlive the token it
  would apply to, and a demotion takes effect at the next login or at expiry,
  whichever comes first.

Keyed per (provider, subject) like the role cache beside it, because that pair is
the identity -- GHSA-3m8x-ff8g-7x8c was the same data keyed on email alone.
Eviction or a cold Redis yields no derived roles, which is the fail-closed
direction: the principal falls back to its assignments.
"""

from __future__ import annotations

import json

from terrapod.logging_config import get_logger

logger = get_logger(__name__)

#: Deliberately NOT `tp:token_roles:` -- that key is the 60s resolution cache and
#: five call sites invalidate it on an assignment change. These roles do not
#: change on an assignment change; they change at login.
DERIVED_ROLES_PREFIX = "tp:derived_roles:"


def _slot(provider: str | None, subject: str | None) -> str:
    """The per-principal slot, NUL-separated as in `dependencies._cache_slot`."""
    return f"{provider}\x00{subject or ''}"


async def store_derived_roles(
    provider: str | None,
    email: str,
    subject: str | None,
    roles: set[str],
    ttl_seconds: int,
) -> None:
    """Record what a login derived from the IdP, for the token path to read.

    A non-positive TTL means idle rejection is disabled, and with it the bound on
    how stale this may get -- so nothing is written and tokens keep resolving from
    assignments alone. Writing with no expiry would make a revoked claim grant
    roles until the key was noticed by hand.
    """
    if ttl_seconds <= 0 or not email or not provider:
        return

    # Imported per call, as `_resolve_user_roles` does: binding the factory at
    # module import resolves it before anything has initialized the client, and
    # takes this module out of reach of the patch every caller's tests apply.
    from terrapod.redis.client import get_redis_client

    redis = get_redis_client()
    key = DERIVED_ROLES_PREFIX + email
    slot = _slot(provider, subject)

    by_slot: dict[str, list[str]] = {}
    existing = await redis.get(key)
    if existing is not None:
        try:
            loaded = json.loads(existing)
            if isinstance(loaded, dict):
                by_slot = loaded
        except (TypeError, ValueError):
            by_slot = {}

    # Replaced, never merged: this login is the current answer for this
    # principal, so a role it no longer derives has to disappear here.
    by_slot[slot] = sorted(roles)
    await redis.set(key, json.dumps(by_slot), ex=ttl_seconds)

    # The 60s resolution cache in front of this was computed without the new
    # answer, so without dropping it a login that REMOVED a role leaves it
    # granted on tokens for up to a minute. Imported here to keep this module
    # free of an import cycle through `api.dependencies`.
    from terrapod.services.role_change_propagation import invalidate_token_roles

    await invalidate_token_roles(email)


async def load_derived_roles(
    provider: str | None,
    email: str,
    subject: str | None,
) -> set[str]:
    """What the principal's last login derived, or an empty set.

    An unknown provider resolves to nothing, matching `_resolve_user_roles`: a
    token that cannot be attributed to an IdP gets no roles from one.
    """
    if not email or not provider:
        return set()

    from terrapod.redis.client import get_redis_client

    redis = get_redis_client()
    raw = await redis.get(DERIVED_ROLES_PREFIX + email)
    if raw is None:
        return set()
    try:
        by_slot = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if not isinstance(by_slot, dict):
        return set()
    return set(by_slot.get(_slot(provider, subject), []))
