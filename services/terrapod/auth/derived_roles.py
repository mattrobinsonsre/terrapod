"""The roles a login derived from its IdP, held where the token path can read them.

Role resolution has two halves that do not see the same thing. `process_login`
holds the identity, so it can read IdP groups and run the `claims_to_roles`
rules; `_resolve_user_roles` reconstructs a principal from a stored token row,
where no claim exists to evaluate. The assignment tables are the only source
both reach, so a `claims_to_roles` grant reached a session and not a token --
an admin console and a token that was not admin, silently.

So the login writes what it derived, and the token path reads it. Three
properties make that safe rather than a second authority on who is admin:

- **It is a cache of a decision, not the decision.** Only a successful login for
  that exact identity writes it, and it holds exactly what that login resolved
  from sources 1 and 2 -- which is already past the platform-role refusal in
  `sso_service`, so an IdP group named `admin` is no more grantable here than
  there.
- **A platform role is re-checked against live configuration on every read.**
  `admin` and `audit` can ONLY have come from a claims rule, because source 1
  refuses them (GHSA-22vg-4g2w-7w34) -- so for those two the current config is
  an exact statement of what is still grantable, and a rule deleted from config
  stops applying to tokens at once rather than at the owner's next login. A
  custom role may have come from an IdP group instead, which leaves no trace in
  configuration to check against, so those remain bounded by the window below.
  (Credit for this check to @wnaveed5, who built it into #2912's alternative.)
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

from terrapod.auth.builtin_roles import PLATFORM_ROLE_NAMES
from terrapod.auth.claims_mapper import claims_grantable_roles, claims_rules_for_provider
from terrapod.logging_config import get_logger

logger = get_logger(__name__)

#: Deliberately NOT `tp:token_roles:` -- that key is the 60s resolution cache and
#: five call sites invalidate it on an assignment change. These roles do not
#: change on an assignment change; they change at login.
DERIVED_ROLES_PREFIX = "tp:derived_roles:"


def _key(email: str, provider: str | None, subject: str | None) -> str:
    """One key per principal, not one per address holding a map of principals.

    This used to be `PREFIX + email` with a `(provider, subject)` map inside,
    mirroring `dependencies._cache_slot`. That shape is right THERE, because
    five call sites invalidate the role cache by the email key and adding the
    provider to it would mean finding every one of them. **Nothing invalidates
    these roles at all -- they only expire** -- so the shape bought nothing and
    cost two things: `SET ... EX` rewrote the expiry of every slot under one
    address, so a sibling subject logging in kept a demoted principal's roles
    alive indefinitely, and a write had to read-modify-write to avoid clobbering
    its siblings.

    A key written under the old shape is simply never read again -- the key
    differs -- so it expires on its own TTL and the principal falls back to its
    assignments in the meantime. That is the fail-closed direction.

    NUL-separated because neither a provider name nor a subject can contain it,
    so no pair of distinct principals can collide on one key.
    """
    return f"{DERIVED_ROLES_PREFIX}{email}\x00{provider}\x00{subject or ''}"


async def store_derived_roles(
    provider: str | None,
    email: str,
    subject: str | None,
    roles: set[str],
    ttl_seconds: int,
) -> None:
    """Record what a login derived from the IdP, for the token path to read.

    A non-positive TTL means idle rejection is disabled, and with it the bound on
    how stale this may get -- so nothing is written. Writing with no expiry would
    make a revoked claim grant roles until the key was noticed by hand.

    Note what that does NOT do: a principal that already HAS a key keeps it for
    the remainder of the window it was written under, because turning idle
    rejection off stops the write and not the read. Only a platform role is
    re-checked against live configuration, so switching `bound_token_idle_days`
    to `0` is not a way to revoke a custom derived role in a hurry -- removing
    the IdP group, or the provider, is.

    The set is written whole, never merged: this login is the current answer for
    this principal, so a role it no longer derives has to disappear here.
    """
    if ttl_seconds <= 0 or not email or not provider:
        return

    # Imported per call, as `_resolve_user_roles` does: binding the factory at
    # module import resolves it before anything has initialized the client, and
    # takes this module out of reach of the patch every caller's tests apply.
    from terrapod.redis.client import get_redis_client

    redis = get_redis_client()
    await redis.set(_key(email, provider, subject), json.dumps(sorted(roles)), ex=ttl_seconds)

    # The 60s resolution cache in front of this was computed without the new
    # answer, so without dropping it a login that REMOVED a role leaves it
    # granted on tokens for up to a minute. Imported here to keep this module
    # free of an import cycle through `api.dependencies`.
    from terrapod.services.role_change_propagation import invalidate_token_roles

    await invalidate_token_roles(email)


def _still_granted(provider: str, stored: set[str]) -> set[str]:
    """Drop what the live configuration no longer supports.

    Two checks, and they answer different questions:

    - **The provider has left configuration entirely** -- nothing it ever
      asserted still stands, so the whole set goes. `local` cannot reach this in
      practice: its connector sets `groups=[]` and it has no claims rules, so its
      derived set is empty by construction.
    - **A platform role is no longer claimable.** `admin` and `audit` are
      refused from an IdP group (GHSA-22vg-4g2w-7w34), so a stored one can only
      have come from a claims rule, and the rules in config are therefore an
      exact statement of whether it is still grantable. A custom role could have
      come from a group, which configuration says nothing about, so it is left to
      the idle window.
    """
    rules = claims_rules_for_provider(provider)
    if rules is None:
        if stored:
            logger.info(
                "Dropping derived roles for a provider no longer configured",
                identity_provider=provider,
                dropped=sorted(stored),
            )
        return set()

    claimable = claims_grantable_roles(rules)
    kept = {role for role in stored if role not in PLATFORM_ROLE_NAMES or role in claimable}
    if kept != stored:
        logger.info(
            "Dropping a derived platform role no claims rule still grants",
            identity_provider=provider,
            dropped=sorted(stored - kept),
        )
    return kept


async def load_derived_roles(
    provider: str | None,
    email: str,
    subject: str | None,
) -> set[str]:
    """What the principal's last login derived and the live config still supports.

    An unknown provider resolves to nothing, matching `_resolve_user_roles`: a
    token that cannot be attributed to an IdP gets no roles from one.
    """
    if not email or not provider:
        return set()

    from terrapod.redis.client import get_redis_client

    redis = get_redis_client()
    raw = await redis.get(_key(email, provider, subject))
    if raw is None:
        return set()
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if not isinstance(stored, list):
        return set()
    return _still_granted(provider, {r for r in stored if isinstance(r, str)})
