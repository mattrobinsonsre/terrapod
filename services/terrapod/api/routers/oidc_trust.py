"""Inbound OIDC grant management (#2782).

UX CONTRACT: consumed by web/src/app/admin/oidc-grants/page.tsx. Changes to response
shapes, attribute names or status codes here MUST be matched there.

Native surface only. A grant is not a Terraform concept and no CLI consumes it, so
it does not belong on `/api/tfe/v2` (the rule in docs/tfe-cli-surface.md).

    GET    /api/v1/oidc-grants            — list (admin or audit)
    POST   /api/v1/oidc-grants            — create (admin)
    GET    /api/v1/oidc-grants/issuers    — the issuers Helm has declared
    GET    /api/v1/oidc-grants/{id}       — show (admin or audit)
    PATCH  /api/v1/oidc-grants/{id}       — update (admin)
    DELETE /api/v1/oidc-grants/{id}       — delete (admin)

**Admin, not a workspace capability.** A grant grants roles, so whoever can write one can
grant whatever those roles reach. That is platform-level by construction, and the same
reasoning that keeps role assignments on `require_admin`.

`/issuers` sits ABOVE `/{id}` on purpose: FastAPI matches in declaration order, so the
literal route must be declared first or `issuers` is parsed as an id.
"""

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api import serialization
from terrapod.api.dependencies import AuthenticatedUser, require_admin, require_admin_or_audit
from terrapod.api.ids import parse_id_for
from terrapod.api.pagination import paginate
from terrapod.auth.builtin_roles import BUILTIN_ROLES
from terrapod.config import SELF_IDENTITY_URI, SELF_TRUSTED_ISSUER, settings
from terrapod.db.models import OIDCGrant, Role
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.oidc_trust_service import (
    GrantInvalid,
    known_issuer_names,
    validate_grant,
)

router = APIRouter(tags=["oidc-grants"])
logger = get_logger(__name__)

_TYPE = "oidc-grants"


def _grant_json(p: OIDCGrant) -> dict:
    return {
        "type": _TYPE,
        "id": f"ogr-{p.id}",
        "attributes": {
            "name": p.name,
            "issuer": p.issuer,
            "conditions": dict(p.conditions or {}),
            "roles": list(p.roles or []),
            "description": p.description or "",
            "enabled": bool(p.enabled),
            # Whether the issuer this grant names is STILL declared. A grant whose
            # issuer has left the chart is kept and refused at the exchange -- removing an
            # issuer IS the withdrawal of trust -- so the operator needs to see which ones
            # are inert rather than having to diff the row against their values file.
            "issuer-declared": p.issuer in known_issuer_names(),
            # Null means "inherit the default", resolved at the exchange rather than
            # copied in here, so lowering the default moves every inheriting grant.
            "token-ttl-seconds": p.token_ttl_seconds,
            "token-max-ttl-seconds": p.token_max_ttl_seconds,
            "created-at": serialization.rfc3339_or_empty(p.created_at),
            "updated-at": serialization.rfc3339_or_empty(p.updated_at),
            "created-by": p.created_by or "",
            "last-used-at": serialization.rfc3339(p.last_used_at),
        },
    }


async def _known_roles(db: AsyncSession) -> set[str]:
    """Every role a grant may name: the custom roles, PLUS the built-ins.

    The built-ins have no row -- `capabilities_for_builtin` holds them in code and role
    create refuses their names -- so a table-only query silently refused `admin`, `audit`
    and `everyone` as "unknown". That is the wrong answer: federating into an
    administrator role is the ordinary way a pipeline provisions the platform it runs on,
    and it is what AWS and Vault both allow.

    `admin` is deliberately reachable, and the consequence is stated rather than refused:
    a pipeline holding it can rewrite the very grant that conferred it. What bounds that
    is the pair this feature already has -- only a platform admin may write a grant, and
    the grant's conditions decide which workload may assume it -- not withholding the role.
    An operator who needs an admin pipeline and cannot have one simply puts a static admin
    token in CI instead, which is worse in every respect: it does not expire, it is not
    bound to a repository or a branch, and it leaves no issuer in the audit trail.
    """
    rows = (await db.execute(select(Role.name))).all()
    return {r[0] for r in rows} | set(BUILTIN_ROLES)


async def _load(db: AsyncSession, grant_id: str) -> OIDCGrant:
    pid = parse_id_for(grant_id, _TYPE)
    p = await db.get(OIDCGrant, pid)
    if p is None:
        raise HTTPException(status_code=404, detail="OIDC grant not found")
    return p


@router.get("/oidc-grants")
async def list_grants(
    request: Request,
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(OIDCGrant).order_by(OIDCGrant.name))).scalars().all()
    items = [_grant_json(p) for p in rows]
    page, meta = paginate(items, request)
    return {"data": page, "meta": meta}


@router.get("/oidc-grants/issuers")
async def list_declared_issuers(
    user: AuthenticatedUser = Depends(require_admin_or_audit),
):
    """What Helm has declared, so the UI can offer a picker rather than a free-text box.

    A free-text box here is how a grant comes to name an issuer that does not exist: it
    passes validation when written, and then silently refuses at the exchange months later.
    `self` is reported only when it is actually AVAILABLE -- which is both halves,
    derived from `known_issuer_names()` rather than restated here.
    """
    out = [
        {
            "name": name,
            "issuer-url": cfg.issuer_url,
            "audience": cfg.audience,
            "is-self": False,
        }
        for name, cfg in sorted(settings.oidc_trust.issuers.items())
    ]
    # ONE PRODUCER. This asked `oidc_issuer.enabled` directly and drifted the moment
    # self-trust gained its second requirement (#2782 phase 6): the picker would have
    # OFFERED `self` with no audience configured, and the write would then have refused
    # it -- a control that can only fail, which is the defect this picker exists to
    # prevent on the issuer field in the first place.
    if SELF_TRUSTED_ISSUER in known_issuer_names():
        out.append(
            {
                "name": SELF_TRUSTED_ISSUER,
                "issuer-url": SELF_IDENTITY_URI,
                # The real audience, not "". A reader comparing this against what their
                # pipeline presents is the point of the field; an empty string reads as
                # "any audience", which is the one thing it must never mean here.
                "audience": SELF_IDENTITY_URI,
                "is-self": True,
            }
        )
    return {"data": out, "meta": {"total-count": len(out)}}


@router.get("/oidc-grants/{grant_id}")
async def show_grant(
    grant_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
):
    return {"data": _grant_json(await _load(db, grant_id))}


@router.post("/oidc-grants", status_code=201)
async def create_grant(
    payload: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    attrs = (payload.get("data") or {}).get("attributes") or {}
    name = attrs.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=422, detail="name: required")
    name = name.strip()

    issuer = attrs.get("issuer") or ""
    conditions = attrs.get("conditions")
    pinned = attrs.get("roles")
    # `in attrs` rather than truthiness: an explicit null means "inherit", and the
    # validator only sees what the caller actually sent.
    ttl = attrs.get("token-ttl-seconds") if "token-ttl-seconds" in attrs else None
    max_ttl = attrs.get("token-max-ttl-seconds") if "token-max-ttl-seconds" in attrs else None
    try:
        validate_grant(
            issuer=issuer,
            conditions=conditions if conditions is not None else {},
            roles=pinned if pinned is not None else [],
            known_roles=await _known_roles(db),
            token_ttl_seconds=ttl,
            token_max_ttl_seconds=max_ttl,
        )
    except GrantInvalid as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    existing = await db.scalar(select(OIDCGrant).where(OIDCGrant.name == name))
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"name: {name!r} already exists")

    p = OIDCGrant(
        name=name,
        issuer=issuer,
        conditions=conditions,
        roles=pinned,
        description=attrs.get("description") or "",
        enabled=bool(attrs.get("enabled", True)),
        token_ttl_seconds=ttl,
        token_max_ttl_seconds=max_ttl,
        created_by=user.email or "",
    )
    db.add(p)
    await db.flush()
    await db.commit()
    logger.info(
        "OIDC grant created",
        grant=name,
        issuer=issuer,
        condition_count=len(conditions or {}),
        roles=list(pinned or []),
        actor=user.email,
    )
    return {"data": _grant_json(p)}


@router.patch("/oidc-grants/{grant_id}")
async def update_grant(
    grant_id: str = Path(...),
    payload: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Validates what the CALLER SENT, never the merged row.

    Re-validating stored values is how a row becomes uneditable (#316): a grant whose
    issuer has since left the chart must still be editable -- not least so an operator can
    repoint or disable it -- while a grant that names a departed issuer still refuses at
    the exchange. Those are deliberately different answers to deliberately different
    questions.
    """
    p = await _load(db, grant_id)
    attrs = (payload.get("data") or {}).get("attributes") or {}

    supplied_issuer = "issuer" in attrs
    supplied_conditions = "conditions" in attrs
    supplied_roles = "roles" in attrs
    supplied_ttl = "token-ttl-seconds" in attrs
    supplied_max_ttl = "token-max-ttl-seconds" in attrs

    if supplied_issuer or supplied_conditions or supplied_roles or supplied_ttl or supplied_max_ttl:
        try:
            validate_grant(
                issuer=attrs.get("issuer") if supplied_issuer else p.issuer,
                conditions=attrs.get("conditions") if supplied_conditions else p.conditions,
                roles=attrs.get("roles") if supplied_roles else p.roles,
                known_roles=await _known_roles(db),
                # The stored sibling is passed where the caller did not send it, so
                # setting only one of the pair is still held to the other.
                token_ttl_seconds=attrs.get("token-ttl-seconds")
                if supplied_ttl
                else p.token_ttl_seconds,
                token_max_ttl_seconds=(
                    attrs.get("token-max-ttl-seconds")
                    if supplied_max_ttl
                    else p.token_max_ttl_seconds
                ),
                # Only the dimensions the caller touched are held to the live config; an
                # untouched issuer that has left the chart is tolerated here.
                validate_issuer=supplied_issuer,
            )
        except GrantInvalid as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    if supplied_issuer:
        p.issuer = attrs["issuer"]
    if supplied_conditions:
        p.conditions = attrs["conditions"]
    if supplied_roles:
        p.roles = attrs["roles"]
    # An explicit null clears either back to inheriting -- the only way to undo one --
    # where omitting the key leaves it alone.
    if supplied_ttl:
        p.token_ttl_seconds = attrs["token-ttl-seconds"]
    if supplied_max_ttl:
        p.token_max_ttl_seconds = attrs["token-max-ttl-seconds"]
    if "description" in attrs:
        p.description = attrs["description"] or ""
    if "enabled" in attrs:
        if not isinstance(attrs["enabled"], bool):
            raise HTTPException(status_code=422, detail="enabled: must be a boolean")
        p.enabled = attrs["enabled"]

    await db.commit()
    logger.info("OIDC grant updated", grant=p.name, actor=user.email)
    return {"data": _grant_json(p)}


@router.delete("/oidc-grants/{grant_id}", status_code=204)
async def delete_grant(
    grant_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    p = await _load(db, grant_id)
    name = p.name
    await db.delete(p)
    await db.commit()
    logger.info("OIDC grant deleted", grant=name, actor=user.email)
    return None
