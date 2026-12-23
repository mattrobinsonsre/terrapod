"""Service catalog API (#535): provider-template + catalog-item management and
the provision flow.

UX CONTRACT: consumed by the web frontend catalog pages (selection-first
provisioning). Changes to response shapes, attribute names, or status codes
MUST be matched there and in go-terrapod.

Endpoints (all under /api/terrapod/v1):
    GET    /provider-templates                 list        (admin/audit)
    POST   /provider-templates                 create      (admin)
    GET    /provider-templates/{id}            show        (admin/audit)
    PATCH  /provider-templates/{id}            update      (admin)
    DELETE /provider-templates/{id}            delete      (admin)

    GET    /catalog-items                       list        (catalog read+)
    POST   /catalog-items                       create      (admin)
    GET    /catalog-items/{id}                  show        (catalog read+)
    PATCH  /catalog-items/{id}                  update      (admin)
    DELETE /catalog-items/{id}                  delete      (admin)
    GET    /catalog-items/{id}/form             provision form (catalog read+)
    GET    /catalog-items/{id}/instances        list instances (catalog read+)
    POST   /catalog-items/{id}/provision        provision   (catalog use + pool write)

The whole router is gated on `catalog.enabled` — disabled returns 404.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import (
    AuthenticatedUser,
    effective_platform_roles,
    get_current_user,
    require_admin,
    require_admin_or_audit,
)
from terrapod.api.ids import parse_id
from terrapod.api.labels import validate_labels
from terrapod.api.pagination import paginate
from terrapod.auth import capabilities as cap
from terrapod.auth.capabilities import has_capability
from terrapod.config import settings
from terrapod.db.models import (
    AgentPool,
    CatalogItem,
    ProviderTemplate,
    RegistryModule,
    Run,
    Workspace,
)
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services import catalog_service, pool_set, run_service
from terrapod.services.catalog_rbac_service import (
    resolve_catalog_capabilities_for,
)
from terrapod.services.catalog_service import CatalogError
from terrapod.services.pool_rbac_service import (
    resolve_pool_capabilities_for,
)

router = APIRouter(tags=["catalog"])
logger = get_logger(__name__)


async def require_catalog_enabled() -> None:
    """Gate the whole router — 404 when the catalog feature is off."""
    if not settings.catalog.enabled:
        raise HTTPException(status_code=404, detail="Service catalog is not enabled")


def _rfc3339(dt) -> str:  # noqa: ANN001
    if dt is None:
        return ""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(UTC)


# ── Serializers ────────────────────────────────────────────────────────


def _template_json(t: ProviderTemplate) -> dict:
    return {
        "id": str(t.id),
        "type": "provider-templates",
        "attributes": {
            "name": t.name,
            "provider-type": t.provider_type,
            "body": t.body,
            "parameters": list(t.parameters or []),
            "labels": dict(t.labels or {}),
            "owner-email": t.owner_email or "",
            "created-at": _rfc3339(t.created_at),
            "updated-at": _rfc3339(t.updated_at),
        },
        "links": {"self": f"/api/terrapod/v1/provider-templates/{t.id}"},
    }


def _item_json(item: CatalogItem) -> dict:
    module = item.module
    return {
        "id": str(item.id),
        "type": "catalog-items",
        "attributes": {
            "name": item.name,
            "display-name": item.display_name or "",
            "description": item.description or "",
            "enabled": item.enabled,
            "module-id": str(item.module_id),
            "module-name": module.name if module else "",
            "module-provider": module.provider if module else "",
            "default-version-pin": item.default_version_pin,
            "provider-template-ids": [str(x) for x in (item.provider_template_ids or [])],
            "allowed-agent-pool-ids": (
                [f"apool-{x}" for x in item.allowed_agent_pool_ids]
                if item.allowed_agent_pool_ids is not None
                else None
            ),
            "variable-options": list(item.variable_options or []),
            "labels": dict(item.labels or {}),
            "owner-email": item.owner_email or "",
            "created-at": _rfc3339(item.created_at),
            "updated-at": _rfc3339(item.updated_at),
        },
        "links": {"self": f"/api/terrapod/v1/catalog-items/{item.id}"},
    }


def _instance_json(ws: Workspace) -> dict:
    return {
        "id": str(ws.id),
        "type": "catalog-instances",
        "attributes": {
            "name": ws.name,
            "catalog-item-id": str(ws.catalog_item_id) if ws.catalog_item_id else None,
            "catalog-version-pin": ws.catalog_version_pin,
            "agent-pool-id": (
                f"apool-{_ws_pools[0]}" if (_ws_pools := pool_set.workspace_pool_ids(ws)) else None
            ),
            "owner-email": ws.owner_email or "",
            "labels": dict(ws.labels or {}),
        },
        # JSON:API house style (#1063): links belong in `relationships`. The
        # `*-id` attributes above stay indefinitely for back-compat — this is
        # purely additive.
        "relationships": {
            **(
                {
                    "catalog-item": {
                        "data": {"id": str(ws.catalog_item_id), "type": "catalog-items"},
                    },
                }
                if ws.catalog_item_id
                else {}
            ),
            **(
                {
                    "agent-pool": {
                        "data": {
                            "id": f"apool-{pool_set.workspace_pool_ids(ws)[0]}",
                            "type": "agent-pools",
                        },
                    },
                }
                if pool_set.workspace_pool_ids(ws)
                else {}
            ),
            "workspace": {"data": {"id": f"ws-{ws.id}", "type": "workspaces"}},
        },
        "links": {"self": f"/api/terrapod/v1/workspaces/ws-{ws.id}"},
    }


# ── Provider templates ─────────────────────────────────────────────────


def _coerce_template(attrs: dict, *, on_create: bool) -> dict:
    out: dict = {}
    if on_create or "name" in attrs:
        name = str(attrs.get("name", "")).strip()
        if not name:
            raise HTTPException(status_code=422, detail="name is required")
        out["name"] = name
    if on_create or "provider-type" in attrs:
        pt = str(attrs.get("provider-type", "")).strip()
        if not pt:
            raise HTTPException(status_code=422, detail="provider-type is required")
        out["provider_type"] = pt
    if on_create or "body" in attrs:
        body = str(attrs.get("body", "")).strip()
        if not body:
            raise HTTPException(status_code=422, detail="body is required")
        out["body"] = body
    if "parameters" in attrs:
        params = attrs["parameters"]
        if not isinstance(params, list):
            raise HTTPException(status_code=422, detail="parameters must be a list")
        for p in params:
            if not isinstance(p, dict) or not str(p.get("name", "")).strip():
                raise HTTPException(
                    status_code=422, detail="each parameter must be an object with a name"
                )
        out["parameters"] = params
    if "labels" in attrs:
        out["labels"] = validate_labels(attrs["labels"] or {})
    return out


@router.get("/provider-templates")
async def list_provider_templates(
    request: Request = None,
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    templates = await catalog_service.list_provider_templates(db)
    items = [_template_json(t) for t in templates]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@router.post("/provider-templates", status_code=201)
async def create_provider_template(
    body: dict = Body(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    attrs = body.get("data", {}).get("attributes", {})
    fields = _coerce_template(attrs, on_create=True)
    t = ProviderTemplate(
        id=uuid.uuid4(),
        name=fields["name"],
        provider_type=fields["provider_type"],
        body=fields["body"],
        parameters=fields.get("parameters", []),
        labels=fields.get("labels", {}),
        owner_email=user.email,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(t)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail="provider template name already exists") from e
    await db.refresh(t)
    return JSONResponse(content={"data": _template_json(t)}, status_code=201)


@router.get("/provider-templates/{template_id}")
async def show_provider_template(
    template_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    t = await catalog_service.get_provider_template(
        db, parse_id(template_id, detail="provider template not found")
    )
    if t is None:
        raise HTTPException(status_code=404, detail="provider template not found")
    return JSONResponse(content={"data": _template_json(t)})


@router.patch("/provider-templates/{template_id}")
async def update_provider_template(
    template_id: str = Path(...),
    body: dict = Body(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    t = await catalog_service.get_provider_template(
        db, parse_id(template_id, detail="provider template not found")
    )
    if t is None:
        raise HTTPException(status_code=404, detail="provider template not found")
    attrs = body.get("data", {}).get("attributes", {})
    for k, v in _coerce_template(attrs, on_create=False).items():
        setattr(t, k, v)
    t.updated_at = _now()
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail="provider template name already exists") from e
    await db.refresh(t)
    return JSONResponse(content={"data": _template_json(t)})


@router.delete("/provider-templates/{template_id}", status_code=204)
async def delete_provider_template(
    template_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    t = await catalog_service.get_provider_template(
        db, parse_id(template_id, detail="provider template not found")
    )
    if t is None:
        raise HTTPException(status_code=404, detail="provider template not found")
    # Refuse to delete a template still referenced by a catalog item.
    result = await db.execute(select(CatalogItem))
    for item in result.scalars().all():
        if str(t.id) in [str(x) for x in (item.provider_template_ids or [])]:
            raise HTTPException(
                status_code=409,
                detail=f"provider template is referenced by catalog item '{item.name}'",
            )
    await db.delete(t)
    await db.commit()
    return Response(status_code=204)


# ── Catalog items ──────────────────────────────────────────────────────


async def _coerce_item(db: AsyncSession, attrs: dict, *, on_create: bool) -> dict:
    out: dict = {}
    if on_create or "name" in attrs:
        name = str(attrs.get("name", "")).strip()
        if not name:
            raise HTTPException(status_code=422, detail="name is required")
        out["name"] = name
    if on_create or "module-id" in attrs:
        raw = str(attrs.get("module-id", "")).strip()
        if not raw:
            raise HTTPException(status_code=422, detail="module-id is required")
        try:
            module_id = uuid.UUID(raw)
        except ValueError as e:
            raise HTTPException(status_code=422, detail="module-id is not a UUID") from e
        module = await db.get(RegistryModule, module_id)
        if module is None:
            raise HTTPException(status_code=422, detail="module-id not found")
        out["module_id"] = module_id
    if "display-name" in attrs:
        out["display_name"] = str(attrs["display-name"] or "")
    if "description" in attrs:
        out["description"] = str(attrs["description"] or "")
    if "enabled" in attrs:
        out["enabled"] = bool(attrs["enabled"])
    if "default-version-pin" in attrs:
        pin = attrs["default-version-pin"]
        out["default_version_pin"] = str(pin) if pin else None
    if "provider-template-ids" in attrs:
        ids = attrs["provider-template-ids"]
        if not isinstance(ids, list):
            raise HTTPException(status_code=422, detail="provider-template-ids must be a list")
        for tid in ids:
            try:
                t = await db.get(ProviderTemplate, uuid.UUID(str(tid)))
            except ValueError as e:
                raise HTTPException(
                    status_code=422, detail=f"provider-template-id '{tid}' is not a UUID"
                ) from e
            if t is None:
                raise HTTPException(status_code=422, detail=f"provider template '{tid}' not found")
        out["provider_template_ids"] = [str(x) for x in ids]
    if "allowed-agent-pool-ids" in attrs:
        ids = attrs["allowed-agent-pool-ids"]
        if ids is None:
            out["allowed_agent_pool_ids"] = None
        elif isinstance(ids, list):
            # The UI/API emit pool ids as "apool-{uuid}" — normalise to bare
            # UUID strings so the provision-time allow-list compare matches.
            normalised: list[str] = []
            for pid in ids:
                try:
                    pool_uuid = uuid.UUID(str(pid).removeprefix("apool-"))
                except ValueError as e:
                    raise HTTPException(
                        status_code=422, detail=f"agent-pool-id '{pid}' is not a UUID"
                    ) from e
                pool = await db.get(AgentPool, pool_uuid)
                if pool is None:
                    raise HTTPException(status_code=422, detail=f"agent pool '{pid}' not found")
                normalised.append(str(pool_uuid))
            out["allowed_agent_pool_ids"] = normalised
        else:
            raise HTTPException(
                status_code=422, detail="allowed-agent-pool-ids must be a list or null"
            )
    if "variable-options" in attrs:
        vo = attrs["variable-options"]
        if not isinstance(vo, list):
            raise HTTPException(status_code=422, detail="variable-options must be a list")
        for i, opt in enumerate(vo):
            if not isinstance(opt, dict) or not str(opt.get("name", "")).strip():
                raise HTTPException(
                    status_code=422,
                    detail=f"variable-options[{i}] must be an object with a non-empty name",
                )
            if "options" in opt and not isinstance(opt["options"], list):
                raise HTTPException(
                    status_code=422,
                    detail=f"variable-options[{i}].options must be a list",
                )
            if "hidden" in opt and not isinstance(opt["hidden"], bool):
                raise HTTPException(
                    status_code=422,
                    detail=f"variable-options[{i}].hidden must be a boolean",
                )
            # A hidden input is removed from the form, so it MUST carry a fixed
            # default — otherwise it can neither be supplied nor wired and a
            # required module input fails opaquely at plan time.
            if opt.get("hidden") and opt.get("default") is None:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"variable-options[{i}] ('{opt['name']}') is hidden but has no "
                        "default — a hidden input must supply a fixed default value"
                    ),
                )
        out["variable_options"] = vo
    if "labels" in attrs:
        out["labels"] = validate_labels(attrs["labels"] or {})
    return out


@router.get("/catalog-items")
async def list_catalog_items(
    request: Request = None,
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    items = await catalog_service.list_catalog_items(db)
    visible = []
    for item in items:
        caps = await resolve_catalog_capabilities_for(
            db, user, item.name, item.labels or {}, item.owner_email or ""
        )
        if has_capability(caps, cap.CATALOG_READ):
            visible.append(_item_json(item))
    page_items, meta = paginate(visible, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@router.post("/catalog-items", status_code=201)
async def create_catalog_item(
    body: dict = Body(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    attrs = body.get("data", {}).get("attributes", {})
    fields = await _coerce_item(db, attrs, on_create=True)
    item = CatalogItem(
        id=uuid.uuid4(),
        module_id=fields["module_id"],
        name=fields["name"],
        display_name=fields.get("display_name", ""),
        description=fields.get("description", ""),
        enabled=fields.get("enabled", True),
        default_version_pin=fields.get("default_version_pin"),
        provider_template_ids=fields.get("provider_template_ids", []),
        allowed_agent_pool_ids=fields.get("allowed_agent_pool_ids"),
        variable_options=fields.get("variable_options", []),
        labels=fields.get("labels", {}),
        owner_email=user.email,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(item)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail="catalog item name already exists") from e
    await db.refresh(item)
    return JSONResponse(content={"data": _item_json(item)}, status_code=201)


async def _load_item_for_read(
    db: AsyncSession, user: AuthenticatedUser, item_id: str
) -> CatalogItem:
    try:
        item = await catalog_service.get_catalog_item(
            db, parse_id(item_id, detail="catalog item not found")
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail="catalog item not found") from e
    if item is None:
        raise HTTPException(status_code=404, detail="catalog item not found")
    caps = await resolve_catalog_capabilities_for(
        db, user, item.name, item.labels or {}, item.owner_email or ""
    )
    if not has_capability(caps, cap.CATALOG_READ):
        raise HTTPException(status_code=403, detail="Requires catalog read on this item")
    return item


@router.get("/catalog-items/{item_id}")
async def show_catalog_item(
    item_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    item = await _load_item_for_read(db, user, item_id)
    return JSONResponse(content={"data": _item_json(item)})


@router.patch("/catalog-items/{item_id}")
async def update_catalog_item(
    item_id: str = Path(...),
    body: dict = Body(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    item = await catalog_service.get_catalog_item(
        db, parse_id(item_id, detail="catalog item not found")
    )
    if item is None:
        raise HTTPException(status_code=404, detail="catalog item not found")
    attrs = body.get("data", {}).get("attributes", {})
    for k, v in (await _coerce_item(db, attrs, on_create=False)).items():
        setattr(item, k, v)
    item.updated_at = _now()
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail="catalog item name already exists") from e
    await db.refresh(item)
    return JSONResponse(content={"data": _item_json(item)})


@router.delete("/catalog-items/{item_id}", status_code=204)
async def delete_catalog_item(
    item_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    item = await catalog_service.get_catalog_item(
        db, parse_id(item_id, detail="catalog item not found")
    )
    if item is None:
        raise HTTPException(status_code=404, detail="catalog item not found")
    instances = await catalog_service.list_instances(db, item.id, active_only=True)
    if instances:
        raise HTTPException(
            status_code=409,
            detail=(
                f"catalog item has {len(instances)} active instance(s); "
                "destroy them before deleting the item"
            ),
        )
    await db.delete(item)
    await db.commit()
    return Response(status_code=204)


@router.get("/catalog-items/{item_id}/form")
async def get_catalog_item_form(
    item_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Derive the provision form (fields the user fills) for a catalog item."""
    item = await _load_item_for_read(db, user, item_id)
    pin = item.default_version_pin
    mv = await catalog_service._resolve_module_version(db, item.module_id, pin)
    module_inputs = (mv.inputs if mv else None) or []
    templates = []
    for tid in item.provider_template_ids or []:
        t = await db.get(ProviderTemplate, uuid.UUID(str(tid)))
        if t is not None:
            templates.append(t)
    fields = catalog_service.derive_form(item, module_inputs, templates)
    return JSONResponse(
        content={
            "data": {
                "type": "catalog-item-forms",
                "id": str(item.id),
                "attributes": {
                    "resolved-version": mv.version if mv else None,
                    "fields": fields,
                },
            }
        }
    )


@router.get("/catalog-items/{item_id}/interface")
async def get_catalog_item_interface(
    item_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The linked module version's inputs and outputs (#1585).

    Derived, not stored: the interface the module registry extracted for the
    version this item resolves to — its pin, or the latest uploaded version —
    in the same shape as the module interface endpoint. `/form` is the curated
    provision view of the inputs; this is the module's own surface, and the only
    place its outputs are readable. All three attributes are null while the
    module has no uploaded version.
    """
    item = await _load_item_for_read(db, user, item_id)
    mv = await catalog_service._resolve_module_version(db, item.module_id, item.default_version_pin)
    return JSONResponse(
        content={
            "data": {
                "type": "catalog-item-interfaces",
                "id": str(item.id),
                "attributes": {
                    "resolved-version": mv.version if mv else None,
                    "inputs": mv.inputs if mv else None,
                    "outputs": mv.outputs if mv else None,
                },
            }
        }
    )


@router.get("/catalog-items/{item_id}/instances")
async def list_catalog_item_instances(
    item_id: str = Path(...),
    request: Request = None,
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    item = await _load_item_for_read(db, user, item_id)
    instances = await catalog_service.list_instances(db, item.id)
    items = [_instance_json(w) for w in instances]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@router.post("/catalog-items/{item_id}/provision", status_code=201)
async def provision_catalog_item(
    item_id: str = Path(...),
    body: dict = Body(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Provision a workspace from a catalog item. Requires catalog 'use' on the
    item AND 'write' on the chosen agent pool (which must be in the item's
    allowed pools, when restricted)."""
    item = await catalog_service.get_catalog_item(
        db, parse_id(item_id, detail="catalog item not found")
    )
    if item is None:
        raise HTTPException(status_code=404, detail="catalog item not found")
    if not item.enabled:
        raise HTTPException(status_code=409, detail="catalog item is disabled")

    caps = await resolve_catalog_capabilities_for(
        db, user, item.name, item.labels or {}, item.owner_email or ""
    )
    if not has_capability(caps, cap.CATALOG_USE):
        raise HTTPException(status_code=403, detail="Requires catalog 'use' on this item")

    attrs = body.get("data", {}).get("attributes", {})
    name = str(attrs.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=422, detail="name is required")

    raw_pool = str(attrs.get("agent-pool-id", "")).strip()
    if not raw_pool:
        raise HTTPException(status_code=422, detail="agent-pool-id is required")
    try:
        # The API + UI emit pool ids as "apool-{uuid}" — strip the prefix
        # before parsing (matches tfe_v2 workspace pool assignment).
        pool_id = uuid.UUID(raw_pool.removeprefix("apool-"))
    except ValueError as e:
        raise HTTPException(status_code=422, detail="agent-pool-id is not a UUID") from e
    pool = await db.get(AgentPool, pool_id)
    if pool is None:
        raise HTTPException(status_code=422, detail="agent pool not found")

    # Pool must be in the item's allow-list (when the item restricts pools).
    if item.allowed_agent_pool_ids is not None:
        if str(pool_id) not in [str(x) for x in item.allowed_agent_pool_ids]:
            raise HTTPException(
                status_code=403,
                detail="agent pool is not allowed for this catalog item",
            )

    # User must have pool:assign to assign the pool (pool RBAC intersection).
    pool_caps = await resolve_pool_capabilities_for(
        db, user, pool.name, pool.labels or {}, pool.owner_email
    )
    if not has_capability(pool_caps, cap.POOL_ASSIGN):
        raise HTTPException(status_code=403, detail="Requires write permission on the agent pool")

    input_values = attrs.get("input-values", {})
    if not isinstance(input_values, dict):
        raise HTTPException(status_code=422, detail="input-values must be an object")
    version_pin = attrs.get("version-pin")
    version_pin = str(version_pin) if version_pin else None
    auto_apply = bool(attrs.get("auto-apply", False))
    labels = validate_labels(attrs.get("labels", {}) or {})

    try:
        ws = await catalog_service.provision_instance(
            db,
            user_email=user.email,
            item=item,
            name=name,
            agent_pool_id=pool_id,
            input_values=input_values,
            version_pin=version_pin,
            auto_apply=auto_apply,
            labels=labels,
        )
    except CatalogError as e:
        await db.rollback()
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e

    # GHSA-49q6-pm68-3xgw, through the catalog door. Provisioning takes
    # caller-supplied `labels` and needs only catalog `use` plus pool `write` —
    # nowhere near platform admin — so without this a non-admin could label a
    # provisioned workspace into another team's rule-assigned variable set and
    # receive its secrets in the run the provision queues. The ordinary create path
    # is gated in `tfe_v2`; this is the same check at the other entry point, which
    # constructs its Workspace directly and so does not pass through it.
    from terrapod.services.varset_self_join import refuse_varset_growth

    await db.flush()
    try:
        await refuse_varset_growth(
            db,
            workspace_id=ws.id,
            before=set(),
            is_platform_admin="admin" in effective_platform_roles(user),
            actor_email=user.email,
        )
    except Exception:
        await db.rollback()
        raise

    try:
        await db.commit()
    except IntegrityError as e:
        # A concurrent provision raced the name-uniqueness SELECT and lost the
        # workspace unique constraint — surface as 409, not an opaque 500.
        await db.rollback()
        raise HTTPException(
            status_code=409, detail=f"A workspace named '{name}' already exists"
        ) from e
    await db.refresh(ws)
    return JSONResponse(content={"data": _instance_json(ws)}, status_code=201)


# ── Catalog instance lifecycle (#535 P2) ───────────────────────────────


def _run_ref(run) -> dict:
    """Minimal run reference returned from lifecycle actions."""
    return {
        "id": f"run-{run.id}",
        "type": "runs",
        "attributes": {"status": run.status, "is-destroy": run.is_destroy},
        "links": {"self": f"/api/terrapod/v1/runs/run-{run.id}"},
    }


def _has_instance_claim(
    user: AuthenticatedUser, ws: Workspace, item: CatalogItem, caps: frozenset[str] | set[str]
) -> bool:
    """Whether this caller has a claim to THIS instance, not merely to its item.

    `catalog:use` is the self-service tier -- the grant an operator hands a
    consuming team so its members can provision for themselves. It says nothing
    about whose instance a given workspace is, and the item instance list
    discloses every instance id and owner email to any reader, so without a
    claim check the capability to provision your own instance is also the
    capability to destroy everybody else's (GHSA-4xq5-f68g-3fq4).

    The ordering is what settles it. `orphan` -- which leaves the infrastructure
    running and merely stops tracking it -- requires `catalog:admin`, while
    `destroy`, which irreversibly reclaims it, required only `catalog:use`. No
    reading of the product makes detaching more privileged than destroying, and
    every sibling surface authorizes against the child resource: the workspace
    routes resolve capabilities on the workspace, the Pulumi stack routes on the
    stack, inventory on its workspace. Catalog lifecycle was the one mutation
    path authorizing against the parent alone.

    A claim is any of:

    - **the instance is yours.** `_materialise` sets `owner_email=user.email` on
      the workspace it creates, so this is the provisioner.
    - **`catalog:admin` on the item**, which is the grant that already governs
      `orphan`, so cross-user lifecycle remains available to whoever operators
      intend to have it.
    - **you own the item**, so the person who published it can manage what came
      from it.
    - **platform admin**, which holds the maximum scope everywhere.

    Reads are deliberately unaffected and stay item-scoped, which is what the
    catalog documentation describes.
    """
    if has_capability(caps, cap.CATALOG_ADMIN):
        return True
    if "admin" in effective_platform_roles(user):
        return True
    # A `service_detached` token is UNBOUND -- `bound_to` is NULL by definition,
    # so `dependencies` gives it `email == ""` and the instance it provisions is
    # stamped `owner_email=""`. Ownership is not expressible for it at all, and
    # keying the claim on an email therefore refused the one credential kind
    # `docs/authentication.md` calls "the supported path for long-lived,
    # business-critical automation" -- from managing the instance it had itself
    # just created. Worse than a 403 on destroy: the catalog-managed clamp
    # leaves the provisioner read-only on the workspace, so both routes shut and
    # an instance queued with `auto-apply: false` had no path to apply or
    # discard it short of a platform admin.
    #
    # Keyed on the KIND, not on the absence of an email, so it is a decision
    # rather than something a future principal falls into by having no address.
    # Admissible because such a token is admin-minted with an absolute pinned
    # scope -- it is not the self-service tier GHSA-4xq5-f68g-3fq4 is about,
    # whose attacker holds `catalog:use` through a label-matched role and always
    # has an email.
    if user.kind == "service_detached":
        return True
    me = (user.email or "").strip().lower()
    if not me:
        return False
    return me in {
        (ws.owner_email or "").strip().lower(),
        (item.owner_email or "").strip().lower(),
    }


async def _load_instance(
    db: AsyncSession,
    user: AuthenticatedUser,
    ws_id: str,
    *,
    required_cap: str,
    active_only: bool = False,
) -> Workspace:
    """Load a catalog instance workspace and enforce the `required_cap` catalog
    capability on its originating item. The catalog surface is the control
    plane: lifecycle is gated by catalog capabilities rather than by workspace
    permission, because the clamp deliberately leaves the provisioner read only
    on their own instance.

    That is necessary and was not sufficient. A `catalog:use` grant is held by
    every member of a consuming team, so the item capability alone could not
    tell one team member's instance from another's and any of them could
    destroy, reconfigure, confirm or discard the rest (GHSA-4xq5-f68g-3fq4).
    Every MUTATING action therefore also requires a claim to the instance --
    see `_has_instance_claim`, which carries the reasoning. Derived from
    `required_cap` rather than passed per call site, so a lifecycle endpoint
    added later is covered without anyone remembering to opt it in; reads
    (`catalog:read`) and `orphan` (`catalog:admin`) are unaffected.

    ``active_only`` rejects (409) an instance that's already been torn down
    (``lifecycle_state == "archived"``), so reconfigure/destroy can't queue a
    run against a destroyed instance."""
    try:
        ws = await db.get(Workspace, uuid.UUID(ws_id.removeprefix("ws-")))
    except ValueError as e:
        raise HTTPException(status_code=404, detail="catalog instance not found") from e
    if ws is None or ws.catalog_item_id is None:
        raise HTTPException(status_code=404, detail="catalog instance not found")
    if active_only and ws.lifecycle_state == "archived":
        raise HTTPException(
            status_code=409, detail="catalog instance is archived (already destroyed)"
        )
    item = await db.get(CatalogItem, ws.catalog_item_id)
    if item is None:
        raise HTTPException(status_code=409, detail="catalog item no longer exists")
    caps = await resolve_catalog_capabilities_for(
        db, user, item.name, item.labels or {}, item.owner_email or ""
    )
    if not has_capability(caps, required_cap):
        raise HTTPException(status_code=403, detail=f"Requires '{required_cap}' on this item")
    # `catalog:use` is the self-service tier and is the one that needs narrowing
    # to this instance; `catalog:read` is a documented item-scoped read and
    # `catalog:admin` is already the cross-user grant.
    if required_cap == cap.CATALOG_USE and not _has_instance_claim(user, ws, item, caps):
        raise HTTPException(
            status_code=403,
            detail=(
                "This catalog instance belongs to another user. Managing it requires "
                "'catalog:admin' on the item, or ownership of the instance or the item."
            ),
        )
    return ws


@router.get("/catalog-instances/{ws_id}")
async def show_catalog_instance(
    ws_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    ws = await _load_instance(db, user, ws_id, required_cap=cap.CATALOG_READ)
    attrs = _instance_json(ws)["attributes"]
    attrs["input-values"] = dict(ws.catalog_input_values or {})
    return JSONResponse(
        content={
            "data": {
                "id": str(ws.id),
                "type": "catalog-instances",
                "attributes": attrs,
                "links": {"self": f"/api/terrapod/v1/catalog-instances/{ws.id}"},
            }
        }
    )


@router.patch("/catalog-instances/{ws_id}")
async def reconfigure_catalog_instance(
    ws_id: str = Path(...),
    body: dict = Body(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Update a catalog instance's inputs and/or version pin, then queue a run.
    Requires catalog 'use' on the originating item. A non-auto-apply run plans
    and waits for a platform-admin confirm (the clamp blocks 'use' holders from
    confirming via the workspace API); pass auto-apply to apply directly."""
    ws = await _load_instance(db, user, ws_id, required_cap=cap.CATALOG_USE, active_only=True)
    attrs = body.get("data", {}).get("attributes", {})
    input_values = attrs.get("input-values")
    if input_values is None:
        input_values = dict(ws.catalog_input_values or {})
    if not isinstance(input_values, dict):
        raise HTTPException(status_code=422, detail="input-values must be an object")
    # version-pin: absent → keep current; null → float; value → pin.
    if "version-pin" in attrs:
        vp = attrs["version-pin"]
        version_pin = str(vp) if vp else None
    else:
        version_pin = ws.catalog_version_pin
    auto_apply = bool(attrs.get("auto-apply", False))

    try:
        run = await catalog_service.reconfigure_instance(
            db,
            user_email=user.email,
            ws=ws,
            input_values=input_values,
            version_pin=version_pin,
            auto_apply=auto_apply,
        )
    except CatalogError as e:
        await db.rollback()
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e

    await db.commit()
    return JSONResponse(content={"data": _run_ref(run)})


@router.post("/catalog-instances/{ws_id}/destroy", status_code=201)
async def destroy_catalog_instance(
    ws_id: str = Path(...),
    body: dict = Body(default={}),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Queue a destroy run for a catalog instance. Requires catalog 'use' on the
    originating item. On a successful apply the workspace is archived. As with
    reconfigure, a non-auto-apply destroy plans and waits for an admin confirm;
    pass auto-apply to tear down directly."""
    ws = await _load_instance(db, user, ws_id, required_cap=cap.CATALOG_USE, active_only=True)
    attrs = body.get("data", {}).get("attributes", {}) if body else {}
    auto_apply = bool(attrs.get("auto-apply", False))
    try:
        run = await catalog_service.destroy_instance(
            db, user_email=user.email, ws=ws, auto_apply=auto_apply
        )
    except CatalogError as e:
        await db.rollback()
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    await db.commit()
    return JSONResponse(content={"data": _run_ref(run)}, status_code=201)


async def _latest_run(db: AsyncSession, workspace_id: uuid.UUID) -> Run | None:
    result = await db.execute(
        select(Run).where(Run.workspace_id == workspace_id).order_by(Run.created_at.desc()).limit(1)
    )
    return result.scalar_one_or_none()


# Sources of catalog-initiated apply-capable runs (provision/reconfigure →
# "catalog", destroy → "catalog-lifecycle"). The confirm/discard endpoints act
# ONLY on these, never on a speculative module-impact run. Catalog instances
# carry a ModuleWorkspaceLink, so module-impact analysis can queue a plan-only
# "module-test" (or full-apply "module-publish") run on them; without this guard
# a catalog `use` holder could promote a speculative module-test plan to a real
# apply via confirm.
_CATALOG_RUN_SOURCES = ("catalog", "catalog-lifecycle")


def _is_confirmable_catalog_run(run: Run | None) -> bool:
    return (
        run is not None
        and run.status == "planned"
        and not run.plan_only
        and run.source in _CATALOG_RUN_SOURCES
    )


@router.post("/catalog-instances/{ws_id}/confirm")
async def confirm_catalog_instance_run(
    ws_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Confirm the instance's pending **planned** run for apply. Requires catalog
    `use`. This is the catalog-surface confirm: the workspace clamp gives the
    provisioner only `read`, so a non-auto-apply provision/reconfigure/destroy
    is confirmed here rather than via the workspace run API (which would need a
    platform admin)."""
    ws = await _load_instance(db, user, ws_id, required_cap=cap.CATALOG_USE)
    run = await _latest_run(db, ws.id)
    if not _is_confirmable_catalog_run(run):
        raise HTTPException(status_code=409, detail="no planned run awaiting confirmation")
    try:
        run = await run_service.confirm_run(db, run)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(e)) from e
    await db.commit()
    return JSONResponse(content={"data": _run_ref(run)})


@router.post("/catalog-instances/{ws_id}/discard")
async def discard_catalog_instance_run(
    ws_id: str = Path(...),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Discard the instance's pending **planned** run. Requires catalog `use`.
    Catalog-surface counterpart of confirm (the clamp blocks the workspace run
    API for the provisioner)."""
    ws = await _load_instance(db, user, ws_id, required_cap=cap.CATALOG_USE)
    run = await _latest_run(db, ws.id)
    if not _is_confirmable_catalog_run(run):
        raise HTTPException(status_code=409, detail="no planned run to discard")
    try:
        run = await run_service.discard_run(db, run)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(e)) from e
    await db.commit()
    return JSONResponse(content={"data": _run_ref(run)})


@router.delete("/catalog-instances/{ws_id}", status_code=204)
async def delete_catalog_instance(
    ws_id: str = Path(...),
    orphan: bool = Query(False),
    _: None = Depends(require_catalog_enabled),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Remove a catalog instance.

    Catalog instances are **destroyed**, not deleted-and-orphaned like a plain
    workspace. The recommended teardown is ``POST .../destroy``, which runs
    `terraform destroy` and archives the workspace on a successful apply — the
    infrastructure is reclaimed.

    This endpoint is the explicit, **discouraged** escape hatch: with
    ``?orphan=true`` it deletes the workspace record and **abandons** the
    provisioned infrastructure (it keeps running, untracked). Requires catalog
    ``admin`` on the originating item. Without ``orphan=true`` it refuses (409)
    and points at destroy — there is no way to orphan a catalog instance by
    accident.
    """
    ws = await _load_instance(db, user, ws_id, required_cap=cap.CATALOG_ADMIN)
    if not orphan:
        raise HTTPException(
            status_code=409,
            detail=(
                "Refusing to delete a catalog instance without reclaiming its "
                "infrastructure. POST .../destroy to destroy and remove it, or pass "
                "?orphan=true to delete the workspace and abandon its infrastructure "
                "(discouraged — the infrastructure keeps running, untracked)."
            ),
        )
    ws_name = ws.name
    await db.delete(ws)
    await db.commit()
    logger.warning(
        "Catalog instance orphaned: workspace deleted, infrastructure abandoned",
        workspace=ws_name,
        user=user.email,
    )
    return Response(status_code=204)
