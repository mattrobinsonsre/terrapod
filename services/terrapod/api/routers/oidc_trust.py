"""Inbound OIDC trust policy management (#2782).

UX CONTRACT: consumed by web/src/app/admin/oidc-trust/page.tsx. Changes to response
shapes, attribute names or status codes here MUST be matched there.

Native surface only. A trust policy is not a Terraform concept and no CLI consumes it, so
it does not belong on `/api/tfe/v2` (the rule in docs/tfe-cli-surface.md).

    GET    /api/v1/oidc-trust-policies            — list (admin or audit)
    POST   /api/v1/oidc-trust-policies            — create (admin)
    GET    /api/v1/oidc-trust-policies/issuers    — the issuers Helm has declared
    GET    /api/v1/oidc-trust-policies/{id}       — show (admin or audit)
    PATCH  /api/v1/oidc-trust-policies/{id}       — update (admin)
    DELETE /api/v1/oidc-trust-policies/{id}       — delete (admin)

**Admin, not a workspace capability.** A policy grants roles, so whoever can write one can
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
from terrapod.config import SELF_TRUSTED_ISSUER, settings
from terrapod.db.models import OIDCTrustPolicy, Role
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.oidc_trust_service import (
    TrustPolicyInvalid,
    known_issuer_names,
    validate_policy,
)

router = APIRouter(tags=["oidc-trust-policies"])
logger = get_logger(__name__)

_TYPE = "oidc-trust-policies"


def _policy_json(p: OIDCTrustPolicy) -> dict:
    return {
        "type": _TYPE,
        "id": f"otp-{p.id}",
        "attributes": {
            "name": p.name,
            "issuer": p.issuer,
            "conditions": dict(p.conditions or {}),
            "pinned-roles": list(p.pinned_roles or []),
            "description": p.description or "",
            "enabled": bool(p.enabled),
            # Whether the issuer this policy names is STILL declared. A policy whose
            # issuer has left the chart is kept and refused at the exchange -- removing an
            # issuer IS the withdrawal of trust -- so the operator needs to see which ones
            # are inert rather than having to diff the row against their values file.
            "issuer-declared": p.issuer in known_issuer_names(),
            "created-at": serialization.rfc3339_or_empty(p.created_at),
            "updated-at": serialization.rfc3339_or_empty(p.updated_at),
            "created-by": p.created_by or "",
            "last-used-at": serialization.rfc3339(p.last_used_at),
        },
    }


async def _known_roles(db: AsyncSession) -> set[str]:
    rows = (await db.execute(select(Role.name))).all()
    return {r[0] for r in rows}


async def _load(db: AsyncSession, policy_id: str) -> OIDCTrustPolicy:
    pid = parse_id_for(policy_id, _TYPE)
    p = await db.get(OIDCTrustPolicy, pid)
    if p is None:
        raise HTTPException(status_code=404, detail="OIDC trust policy not found")
    return p


@router.get("/oidc-trust-policies")
async def list_policies(
    request: Request,
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        (await db.execute(select(OIDCTrustPolicy).order_by(OIDCTrustPolicy.name))).scalars().all()
    )
    items = [_policy_json(p) for p in rows]
    page, meta = paginate(items, request)
    return {"data": page, "meta": meta}


@router.get("/oidc-trust-policies/issuers")
async def list_declared_issuers(
    user: AuthenticatedUser = Depends(require_admin_or_audit),
):
    """What Helm has declared, so the UI can offer a picker rather than a free-text box.

    A free-text box here is how a policy comes to name an issuer that does not exist: it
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
                "issuer-url": settings.auth.oidc_issuer.public_url or "",
                # The real audience, not "". A reader comparing this against what their
                # pipeline presents is the point of the field; an empty string reads as
                # "any audience", which is the one thing it must never mean here.
                "audience": settings.oidc_trust.self_audience,
                "is-self": True,
            }
        )
    return {"data": out, "meta": {"total-count": len(out)}}


@router.get("/oidc-trust-policies/{policy_id}")
async def show_policy(
    policy_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
):
    return {"data": _policy_json(await _load(db, policy_id))}


@router.post("/oidc-trust-policies", status_code=201)
async def create_policy(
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
    pinned = attrs.get("pinned-roles")
    try:
        validate_policy(
            issuer=issuer,
            conditions=conditions if conditions is not None else {},
            pinned_roles=pinned if pinned is not None else [],
            known_roles=await _known_roles(db),
        )
    except TrustPolicyInvalid as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    existing = await db.scalar(select(OIDCTrustPolicy).where(OIDCTrustPolicy.name == name))
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"name: {name!r} already exists")

    p = OIDCTrustPolicy(
        name=name,
        issuer=issuer,
        conditions=conditions,
        pinned_roles=pinned,
        description=attrs.get("description") or "",
        enabled=bool(attrs.get("enabled", True)),
        created_by=user.email or "",
    )
    db.add(p)
    await db.flush()
    await db.commit()
    logger.info(
        "OIDC trust policy created",
        policy=name,
        issuer=issuer,
        condition_count=len(conditions or {}),
        pinned_roles=list(pinned or []),
        actor=user.email,
    )
    return {"data": _policy_json(p)}


@router.patch("/oidc-trust-policies/{policy_id}")
async def update_policy(
    policy_id: str = Path(...),
    payload: dict = Body(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Validates what the CALLER SENT, never the merged row.

    Re-validating stored values is how a row becomes uneditable (#316): a policy whose
    issuer has since left the chart must still be editable -- not least so an operator can
    repoint or disable it -- while a policy that names a departed issuer still refuses at
    the exchange. Those are deliberately different answers to deliberately different
    questions.
    """
    p = await _load(db, policy_id)
    attrs = (payload.get("data") or {}).get("attributes") or {}

    supplied_issuer = "issuer" in attrs
    supplied_conditions = "conditions" in attrs
    supplied_roles = "pinned-roles" in attrs

    if supplied_issuer or supplied_conditions or supplied_roles:
        try:
            validate_policy(
                issuer=attrs.get("issuer") if supplied_issuer else p.issuer,
                conditions=attrs.get("conditions") if supplied_conditions else p.conditions,
                pinned_roles=attrs.get("pinned-roles") if supplied_roles else p.pinned_roles,
                known_roles=await _known_roles(db),
                # Only the dimensions the caller touched are held to the live config; an
                # untouched issuer that has left the chart is tolerated here.
                validate_issuer=supplied_issuer,
            )
        except TrustPolicyInvalid as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    if supplied_issuer:
        p.issuer = attrs["issuer"]
    if supplied_conditions:
        p.conditions = attrs["conditions"]
    if supplied_roles:
        p.pinned_roles = attrs["pinned-roles"]
    if "description" in attrs:
        p.description = attrs["description"] or ""
    if "enabled" in attrs:
        if not isinstance(attrs["enabled"], bool):
            raise HTTPException(status_code=422, detail="enabled: must be a boolean")
        p.enabled = attrs["enabled"]

    await db.commit()
    logger.info("OIDC trust policy updated", policy=p.name, actor=user.email)
    return {"data": _policy_json(p)}


@router.delete("/oidc-trust-policies/{policy_id}", status_code=204)
async def delete_policy(
    policy_id: str = Path(...),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    p = await _load(db, policy_id)
    name = p.name
    await db.delete(p)
    await db.commit()
    logger.info("OIDC trust policy deleted", policy=name, actor=user.email)
    return None
