"""Login service for role resolution.

Handles the business logic of processing any login (local or SSO):
1. For local: verify user exists and is active
2. Resolve roles from three sources (read-only — no writes to role_assignments)
3. Record recent user in Redis for admin UX

SSO users are NOT stored in the users table. The users table is exclusively
for locally-managed users. SSO identity comes from the IdP token; we cache
recent logins in Redis and look up role assignments by (provider, email).
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.metrics import AUTH_LOGIN
from terrapod.auth.builtin_roles import PLATFORM_ROLE_NAMES
from terrapod.auth.claims_mapper import map_claims_to_roles
from terrapod.auth.derived_roles import store_derived_roles
from terrapod.auth.recent_users import mark_user_seen, record_recent_user
from terrapod.auth.sso import AuthenticatedIdentity
from terrapod.config import ClaimsToRolesMapping, settings
from terrapod.db.models import (
    PlatformRoleAssignment,
    RoleAssignment,
    User,
)
from terrapod.db.models import (
    subject_matches as _subject_matches,
)
from terrapod.logging_config import get_logger

logger = get_logger(__name__)


@dataclass
class LoginResult:
    """Result of processing a login."""

    email: str
    display_name: str | None
    roles: list[str]
    provider_name: str
    # The IdP subject, carried so the caller can put it on the session and so a
    # subject-pinned role assignment can be matched (GHSA-3m8x-ff8g-7x8c).
    subject: str | None = None


async def process_login(
    db: AsyncSession,
    identity: AuthenticatedIdentity,
    claims_rules: list[ClaimsToRolesMapping],
) -> LoginResult:
    """Process a login and return email + role names.

    This function is read-only with respect to roles — it never writes to
    the role_assignments table. It does record what sources 1 and 2 derived,
    in Redis under the idle window, because the token path cannot re-derive
    them and resolved without them until it could read this. Role resolution
    merges three sources:
    1. IDP groups from connector (prefix-filtered there; platform roles refused
       here — see Source 1 below)
    2. claims_to_roles config mapping
    3. Internal role_assignments table query by (provider_name, email)

    For local logins, verifies the user exists in the users table and is
    active. For SSO logins, does NOT touch the users table — SSO users
    are not stored there.

    Args:
        db: Database session.
        identity: Authenticated identity from any connector.
        claims_rules: Claims-to-roles mapping rules for this provider.

    Returns:
        LoginResult with email, display_name, roles, and provider_name.
    """
    # For local logins, verify user exists and is active
    if identity.provider_name == "local":
        result = await db.execute(select(User).where(User.email == identity.email))
        user = result.scalar_one_or_none()
        if not user:
            AUTH_LOGIN.labels(provider=identity.provider_name, outcome="user_not_found").inc()
            raise ValueError("User not found")
        if not user.is_active:
            AUTH_LOGIN.labels(provider=identity.provider_name, outcome="disabled").inc()
            raise ValueError("User account is disabled")
        # Update last_login_at
        from terrapod.db.models import now_utc

        user.last_login_at = now_utc()
        if identity.display_name and not user.display_name:
            user.display_name = identity.display_name

    logger.info(
        "Login: resolving roles",
        provider=identity.provider_name,
        email=identity.email,
    )

    # Resolve roles from three sources (read-only — no writes)
    roles: set[str] = set()

    # Source 1: IDP groups from connector.
    #
    # Platform roles are refused from this source (GHSA-22vg-4g2w-7w34). An IdP
    # group is a name in someone else's directory: a group called `admin` may be
    # the cloud team's, or one anybody can self-join, and unioning it verbatim
    # turned that into Terrapod platform admin. `role_prefixes` narrows which
    # groups are considered, but it is empty by default — so in most deployments
    # filtering protects nobody and this floor is what actually closes it.
    #
    # Granting admin or audit stays possible and stays deliberate: a
    # claims-to-roles rule (source 2) or a platform role assignment (source 3).
    # Both are written by someone who administers Terrapod, which is the
    # distinction that matters — not whether a group name happens to match.
    idp_roles = {g for g in identity.groups if g not in PLATFORM_ROLE_NAMES}
    refused = sorted(set(identity.groups) - idp_roles)
    if refused:
        logger.warning(
            "Refused platform roles asserted by an IdP group",
            provider=identity.provider_name,
            email=identity.email,
            refused=refused,
            detail=(
                "grant these with a claims_to_roles rule or a platform role "
                "assignment instead; an IdP group name is not an authorization"
            ),
        )
    roles.update(idp_roles)

    # Source 2: claims_to_roles config mapping
    if claims_rules:
        mapped = map_claims_to_roles(identity.raw_claims, claims_rules)
        roles.update(mapped)

    # Sources 1 and 2 are everything the IDENTITY carried. The token path cannot
    # re-derive them -- it reconstructs a principal from a stored row, and no
    # claim survives into that request -- so a grant made this way reached a
    # session and not a token until this was recorded for it to read.
    derived = set(roles)

    # Source 3: Internal role assignments from DB
    internal = await _load_internal_assignments(
        db, identity.provider_name, identity.email, identity.subject
    )
    roles.update(internal)

    all_roles = sorted(roles)

    await db.commit()

    idle_window = settings.auth.bound_token_idle_days * 86400

    # Refresh the idle-login marker (#495). This is load-bearing for auth —
    # a user-bound token is rejected once this marker expires — so it is NOT
    # in the best-effort block below: a Redis failure here should surface
    # rather than silently let tokens die within the idle window later.
    await mark_user_seen(identity.email, idle_window)

    # Same reasoning, same window: these roles are what a token for this
    # principal resolves to, so a write that failed silently would be a
    # demotion nobody asked for. Assignments (source 3) are deliberately NOT
    # included -- the token path reads those from the tables itself, and
    # caching them here would outlive a revocation the tables already record.
    await store_derived_roles(
        identity.provider_name, identity.email, identity.subject, derived, idle_window
    )

    # Record recent user in Redis (fire-and-forget, don't block login)
    try:
        await record_recent_user(identity.provider_name, identity.email, identity.display_name)
    except Exception:
        logger.debug("Failed to record recent user", exc_info=True)

    AUTH_LOGIN.labels(provider=identity.provider_name, outcome="success").inc()

    return LoginResult(
        email=identity.email,
        display_name=identity.display_name,
        roles=all_roles,
        provider_name=identity.provider_name,
        subject=identity.subject,
    )


async def _load_internal_assignments(
    db: AsyncSession,
    provider_name: str,
    email: str,
    subject: str | None = None,
) -> list[str]:
    """Load internally-assigned role names from both role tables.

    This is the LOGIN-side twin of `dependencies._resolve_user_roles`, and the two
    must agree about what an assignment matches. They are separate functions because
    login already has the identity in hand while the token path has to reconstruct
    it -- but a rule applied in one and not the other is a hole: the fix for
    GHSA-3m8x-ff8g-7x8c would have been defeated by logging in rather than by using a
    token.

    `subject` pins an assignment to one IdP subject. Unpinned assignments (the normal
    case) match on provider and email as before; a pinned one matches only its own
    subject, so an unknown subject matches unpinned assignments only.
    """
    # Custom role assignments (FK to roles table)
    result = await db.execute(
        select(RoleAssignment.role_name).where(
            RoleAssignment.provider_name == provider_name,
            RoleAssignment.email == email,
            _subject_matches(RoleAssignment, subject),
        )
    )
    roles = list(result.scalars().all())

    # Platform role assignments (admin, audit)
    result = await db.execute(
        select(PlatformRoleAssignment.role_name).where(
            PlatformRoleAssignment.provider_name == provider_name,
            PlatformRoleAssignment.email == email,
            _subject_matches(PlatformRoleAssignment, subject),
        )
    )
    roles.extend(result.scalars().all())
    return roles
