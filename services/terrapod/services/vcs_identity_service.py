"""VCS identity links: a delegation for PR comments, keyed on the immutable VCS id,
resolved to a `service_bound` principal; "own" is (email, identity provider)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser, _resolve_user_roles
from terrapod.auth.api_tokens import _bound_token_owner_active
from terrapod.db.models import VCSConnection, VCSIdentityLink, generate_uuid7, now_utc
from terrapod.logging_config import get_logger
from terrapod.services.vcs_provider import VCSAccount, identity_host, lookup_account

logger = get_logger(__name__)

SUPPORTED_PROVIDERS = ("github", "gitlab")
LINKED_VIA_DECLARED = "declared"
AUTH_METHOD = "vcs_link"
# Each host's own username rules (GitLab: lib/gitlab/path_regex.rb); `..` is refused for both.
_LOGIN = {
    "github": re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]*[A-Za-z0-9_])?"),
    "gitlab": re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*[A-Za-z0-9_-]|[A-Za-z0-9_]"),
}
_MAX_LOGIN_LENGTH = {"github": 39, "gitlab": 255}


class LinkRefused(Exception):
    """A declaration, preview or revoke that was refused; `status_code` is the
    HTTP answer and the message is safe to show the caller."""

    status_code = 422


class NotInteractive(LinkRefused):
    status_code = 403


class NoIdentityProvider(LinkRefused):
    status_code = 403


class UnsupportedProvider(LinkRefused):
    pass


class InvalidLogin(LinkRefused):
    pass


class NoConnectionForHost(LinkRefused):
    pass


class LookupFailed(LinkRefused):
    status_code = 502


class AccountNotFound(LinkRefused):
    pass


class BotAccount(LinkRefused):
    pass


class InvalidPin(LinkRefused):
    pass


class AlreadyLinked(LinkRefused):
    """Carries what was attempted, for the audit row; never who holds the account."""

    status_code = 409

    def __init__(self, provider: str, host: str, vcs_user_id: str, vcs_login: str) -> None:
        super().__init__("That VCS account is already linked to a Terrapod identity")
        self.provider, self.host = provider, host
        self.vcs_user_id, self.vcs_login = vcs_user_id, vcs_login


def _require_interactive(user: AuthenticatedUser) -> None:
    # A scoped token could otherwise delegate wider than its own pin.
    if user.auth_method == "session":
        return
    if user.auth_method == "api_token" and user.kind == "interactive":
        return
    raise NotInteractive(
        "VCS identity links can only be managed from a session or an interactive "
        "token: a scoped token could otherwise delegate more than its own scope."
    )


def _validate_login(provider: str, login: object) -> str:
    if (
        not isinstance(login, str)
        or len(login) > _MAX_LOGIN_LENGTH[provider]
        or ".." in login
        or not _LOGIN[provider].fullmatch(login)
    ):
        raise InvalidLogin(
            "vcs-login must be a VCS username: ASCII letters, digits, '.', '_' and '-', never '..'"
        )
    return login


async def _validate_pin(
    db: AsyncSession, user: AuthenticatedUser, pinned_roles: object
) -> list[str]:
    if (
        not isinstance(pinned_roles, list)
        or not pinned_roles
        or not all(isinstance(r, str) and r for r in pinned_roles)
    ):
        raise InvalidPin("pinned-roles must be a non-empty list of role names")
    # The roles a link would resolve to: assignments only, not IdP-claim roles on a session.
    held = await _resolve_user_roles(db, user.email, user.identity_provider, user.identity_subject)
    extra = sorted(set(pinned_roles) - set(held))
    if extra:
        raise InvalidPin(
            "You can only pin roles assigned to you now (not ones your identity provider "
            "grants at sign-in): " + ", ".join(extra)
        )
    return sorted(set(pinned_roles))


async def _active_connections(db: AsyncSession) -> list[VCSConnection]:
    rows = await db.execute(
        select(VCSConnection)
        .where(VCSConnection.status == "active")
        .order_by(VCSConnection.created_at)
    )
    return [c for c in rows.scalars().all() if c.provider in SUPPORTED_PROVIDERS]


async def hosts(db: AsyncSession) -> list[tuple[str, str]]:
    """The distinct (provider, identity host) pairs of configured connections."""
    pairs = {(c.provider, identity_host(c)) for c in await _active_connections(db)}
    return sorted(p for p in pairs if p[1])


async def _resolve(db: AsyncSession, provider: str, host: str, login: object) -> VCSAccount:
    if provider not in SUPPORTED_PROVIDERS:
        raise UnsupportedProvider(f"provider must be one of: {', '.join(SUPPORTED_PROVIDERS)}")
    login = _validate_login(provider, login)
    conns = [
        c
        for c in await _active_connections(db)
        if c.provider == provider and identity_host(c) == host
    ]
    if not conns:
        raise NoConnectionForHost("No VCS connection is configured for that provider and host")
    failed = False
    for conn in conns:
        try:
            account = await lookup_account(conn, login)
        except (httpx.HTTPError, ValueError) as exc:
            failed = True
            logger.warning(
                "VCS login lookup failed on a connection; trying the next",
                connection_id=str(getattr(conn, "id", "")),
                error=type(exc).__name__,
            )
            continue
        # Another token on the host may see a user this one cannot.
        if account is None:
            continue
        if not account.is_person:
            raise BotAccount(
                "Only an account the VCS host confirms is a person can be linked, "
                "not a bot or an organization"
            )
        return account
    if failed:
        raise LookupFailed("The VCS host could not be asked about that login; try again later")
    raise AccountNotFound("No account with that login exists on that host")


async def preview(
    db: AsyncSession, user: AuthenticatedUser, provider: str, host: str, login: object
) -> VCSAccount:
    """The account a declaration would link, without writing anything."""
    _require_interactive(user)
    return await _resolve(db, provider, host, login)


async def declare(
    db: AsyncSession,
    user: AuthenticatedUser,
    provider: str,
    host: str,
    login: object,
    pinned_roles: object,
) -> VCSIdentityLink:
    """Stage a link of the account `login` names on `host` to the caller, capped by the
    pin; the caller commits it with its audit row."""
    _require_interactive(user)
    if not user.email or not user.identity_provider:
        raise NoIdentityProvider(
            "This principal has no recorded identity provider, so a link could not be "
            "resolved to its roles. Sign in again, or use a newly minted token."
        )
    pin = await _validate_pin(db, user, pinned_roles)
    account = await _resolve(db, provider, host, login)
    link = VCSIdentityLink(
        id=generate_uuid7(),
        provider=provider,
        host=host,
        vcs_user_id=account.id,
        vcs_login=account.login,
        terrapod_email=user.email,
        identity_provider=user.identity_provider,
        identity_subject=user.identity_subject,
        pinned_roles=pin,
        linked_via=LINKED_VIA_DECLARED,
        linked_at=now_utc(),
    )
    db.add(link)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if "uq_vcs_identity" in str(exc.orig):
            raise AlreadyLinked(provider, host, account.id, account.login) from exc
        raise
    return link


async def list_own(db: AsyncSession, user: AuthenticatedUser) -> list[VCSIdentityLink]:
    """The caller's own links: same email AND same identity provider."""
    if not user.email or not user.identity_provider:
        return []
    rows = await db.execute(
        select(VCSIdentityLink)
        .where(
            VCSIdentityLink.terrapod_email == user.email,
            VCSIdentityLink.identity_provider == user.identity_provider,
        )
        .order_by(VCSIdentityLink.linked_at, VCSIdentityLink.id)
    )
    return list(rows.scalars().all())


async def revoke_own(
    db: AsyncSession, user: AuthenticatedUser, link_id: uuid.UUID
) -> VCSIdentityLink | None:
    """Stage the deletion of one of the caller's own links (the caller commits). None
    when it is not theirs, deliberately the same answer as one that does not exist."""
    _require_interactive(user)
    link = await db.get(VCSIdentityLink, link_id)
    if (
        link is None
        or link.terrapod_email != user.email
        or link.identity_provider != user.identity_provider
    ):
        return None
    await db.delete(link)
    await db.flush()
    return link


async def delete_all_for_email(db: AsyncSession, email: str) -> int:
    """Offboarding: stage the deletion of every link the address declared, at any
    identity provider (the caller commits). Row by row, like `revoke_all_for_user`."""
    rows = (
        (await db.execute(select(VCSIdentityLink).where(VCSIdentityLink.terrapod_email == email)))
        .scalars()
        .all()
    )
    for row in rows:
        await db.delete(row)
    await db.flush()
    return len(rows)


@dataclass(frozen=True)
class Commenter:
    """Who a commenter acts as: `principal` None with `linked` True is a link whose
    owner is deactivated or idle, which is not the same as no link at all."""

    principal: AuthenticatedUser | None
    linked: bool


async def resolve_principal(
    db: AsyncSession, conn: VCSConnection, vcs_user_id: str
) -> AuthenticatedUser | None:
    """The `service_bound` principal a commenter acts as, keyed on (provider, host, id)
    only; live roles capped by the pin. None when nobody linked that account."""
    return (await resolve_commenter(db, conn, vcs_user_id)).principal


async def _link_for(
    db: AsyncSession, conn: VCSConnection, vcs_user_id: str
) -> VCSIdentityLink | None:
    host = identity_host(conn)
    if not vcs_user_id or not host or conn.provider not in SUPPORTED_PROVIDERS:
        return None
    return (
        await db.execute(
            select(VCSIdentityLink).where(
                VCSIdentityLink.provider == conn.provider,
                VCSIdentityLink.host == host,
                VCSIdentityLink.vcs_user_id == str(vcs_user_id),
            )
        )
    ).scalar_one_or_none()


async def linked_email(db: AsyncSession, conn: VCSConnection, vcs_user_id: str) -> str | None:
    """The Terrapod email an account is linked to, active or not; None when unlinked."""
    link = await _link_for(db, conn, vcs_user_id)
    return link.terrapod_email if link is not None else None


async def resolve_commenter(db: AsyncSession, conn: VCSConnection, vcs_user_id: str) -> Commenter:
    """`resolve_principal`, saying whether a link exists when it yields nobody."""
    link = await _link_for(db, conn, vcs_user_id)
    if link is None:
        return Commenter(principal=None, linked=False)
    # Fails closed for a deactivated or idle owner, as every bound token does.
    if not await _bound_token_owner_active(db, link.terrapod_email):
        return Commenter(principal=None, linked=True)
    roles = await _resolve_user_roles(
        db, link.terrapod_email, link.identity_provider, link.identity_subject
    )
    principal = AuthenticatedUser(
        email=link.terrapod_email,
        display_name=None,
        roles=roles,
        provider_name=AUTH_METHOD,
        auth_method=AUTH_METHOD,
        kind="service_bound",
        pinned_roles=list(link.pinned_roles),
        identity_provider=link.identity_provider,
        identity_subject=link.identity_subject,
    )
    return Commenter(principal=principal, linked=True)
