"""VCS identity links API: your own links, managed from a session or interactive token.
A link is honoured on PR comments only; nothing here resolves one into a principal."""

import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.api.pagination import paginate
from terrapod.api.serialization import rfc3339_or_empty
from terrapod.db.models import VCSIdentityLink
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services import vcs_identity_service
from terrapod.services.audit_service import add_audit_events, log_audit_event
from terrapod.services.vcs_identity_service import AlreadyLinked, LinkRefused
from terrapod.services.vcs_provider import VCSAccount

router = APIRouter(tags=["vcs-identity-links"])
logger = get_logger(__name__)

_TYPE = "vcs-identity-links"
_ID_PREFIX = "vcsid-"


def _link_json(link: VCSIdentityLink) -> dict:
    return {
        "type": _TYPE,
        "id": f"{_ID_PREFIX}{link.id}",
        "attributes": {
            "provider": link.provider,
            "host": link.host,
            "vcs-user-id": link.vcs_user_id,
            "vcs-login": link.vcs_login,
            "pinned-roles": list(link.pinned_roles),
            "linked-via": link.linked_via,
            "linked-at": rfc3339_or_empty(link.linked_at),
        },
    }


def _account_json(provider: str, host: str, account: VCSAccount) -> dict:
    return {
        "type": "vcs-accounts",
        "id": account.id,
        "attributes": {
            "provider": provider,
            "host": host,
            "vcs-user-id": account.id,
            "vcs-login": account.login,
            "name": account.name,
            "avatar-url": account.avatar_url,
        },
    }


def _attributes(body: object) -> dict:
    data = body.get("data") if isinstance(body, dict) else None
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(attrs, dict):
        raise HTTPException(status_code=422, detail="Expected a JSON:API body with data.attributes")
    return attrs


def _refused(exc: LinkRefused) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def _describe(provider: str, vcs_user_id: str, vcs_login: str, host: str) -> str:
    return f"{provider} account {vcs_user_id} (@{vcs_login}) on {host}"


def _describe_link(link: VCSIdentityLink) -> str:
    return _describe(link.provider, link.vcs_user_id, link.vcs_login, link.host)


async def _commit(db: AsyncSession) -> None:
    # The app-wide handler would turn an integrity error here (an audit row that
    # cannot be written) into a 409 that reads as "already linked".
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.warning("VCS identity link commit failed", error=type(exc).__name__)
        raise HTTPException(
            status_code=500, detail="The link could not be recorded; nothing was changed"
        ) from exc


def _stage_audit(
    db: AsyncSession, user: AuthenticatedUser, action: str, link, status: int, detail: str
) -> None:
    # Staged, not committed: the link change and its audit row commit together.
    add_audit_events(
        db,
        [
            {
                "actor_email": user.email,
                "action": action,
                "resource_type": "vcs_identity_link",
                "resource_id": f"{_ID_PREFIX}{link.id}",
                "status_code": status,
                "detail": detail,
            }
        ],
    )


@router.get("/vcs-identity-links/hosts")
async def list_hosts(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The (provider, host) pairs a link can be declared on."""
    rows = [
        {
            "type": "vcs-identity-hosts",
            "id": f"{provider}:{host}",
            "attributes": {"provider": provider, "host": host},
        }
        for provider, host in await vcs_identity_service.hosts(db)
    ]
    page, meta = paginate(rows, request)
    return JSONResponse(content={"data": page, "meta": meta})


@router.post("/vcs-identity-links/preview")
async def preview_link(
    body: Any = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The account a declaration would link (id, login, name, avatar), unwritten."""
    attrs = _attributes(body)
    provider, host = str(attrs.get("provider") or ""), str(attrs.get("host") or "")
    try:
        account = await vcs_identity_service.preview(
            db, user, provider, host, attrs.get("vcs-login")
        )
    except LinkRefused as exc:
        raise _refused(exc) from exc
    return JSONResponse(content={"data": _account_json(provider, host, account)})


@router.post("/vcs-identity-links", status_code=201)
async def declare_link(
    body: Any = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Declare that a VCS account may act as you on PR comments, capped by the pin."""
    attrs = _attributes(body)
    try:
        link = await vcs_identity_service.declare(
            db,
            user,
            str(attrs.get("provider") or ""),
            str(attrs.get("host") or ""),
            attrs.get("vcs-login"),
            attrs.get("pinned-roles"),
        )
    except AlreadyLinked as exc:
        # Lets an operator find a squatter; the holder is never named.
        await log_audit_event(
            db,
            actor_email=user.email,
            action="vcs_identity.link.create",
            resource_type="vcs_identity_link",
            status_code=409,
            detail="refused, already linked: "
            + _describe(exc.provider, exc.vcs_user_id, exc.vcs_login, exc.host),
        )
        raise _refused(exc) from exc
    except LinkRefused as exc:
        raise _refused(exc) from exc
    _stage_audit(
        db,
        user,
        "vcs_identity.link.create",
        link,
        201,
        f"linked {_describe_link(link)}, pinned to {', '.join(link.pinned_roles)}",
    )
    await _commit(db)
    return JSONResponse(status_code=201, content={"data": _link_json(link)})


@router.get("/vcs-identity-links")
async def list_links(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The caller's own links."""
    rows = [_link_json(link) for link in await vcs_identity_service.list_own(db, user)]
    page, meta = paginate(rows, request)
    return JSONResponse(content={"data": page, "meta": meta})


@router.delete("/vcs-identity-links/{link_id}", status_code=204)
async def revoke_link(
    link_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Revoke one of the caller's own links; anyone else's is a 404."""
    try:
        lid = uuid.UUID(link_id.removeprefix(_ID_PREFIX))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="VCS identity link not found") from exc
    try:
        link = await vcs_identity_service.revoke_own(db, user, lid)
    except LinkRefused as exc:
        raise _refused(exc) from exc
    if link is None:
        raise HTTPException(status_code=404, detail="VCS identity link not found")
    _stage_audit(db, user, "vcs_identity.link.revoke", link, 204, f"revoked {_describe_link(link)}")
    await _commit(db)
