"""TFE V2 API compatibility endpoints.

These endpoints implement the minimum TFE V2 API surface needed for
terraform/tofu CLI and go-tfe client compatibility.

UX CONTRACT: Workspace endpoints are consumed by the web frontend:
  - web/src/app/workspaces/page.tsx (list, create)
  - web/src/app/workspaces/[id]/page.tsx (detail, update, delete, lock/unlock, state)
  Changes to response shapes, attribute names, or status codes here MUST be
  matched by corresponding updates to those frontend pages.

Endpoints (canonical prefix; `/api/v2` is a deprecated alias -- see
docs/deprecations.md -- so nothing in a RESPONSE BODY may hardcode it,
which `tests/api/test_tfe_link_prefixes.py` enforces):

    GET    /api/tfe/v2/ping
    GET    /api/tfe/v2/account/details
    GET    /api/tfe/v2/organizations/default
    GET    /api/tfe/v2/organizations/default/entitlement-set
    GET    /api/tfe/v2/organizations/default/projects
    POST   /api/tfe/v2/organizations/default/projects
    GET    /api/tfe/v2/organizations/default/workspaces
    GET    /api/tfe/v2/organizations/default/workspaces/{workspace_name}
    POST   /api/tfe/v2/organizations/default/workspaces
    GET    /api/tfe/v2/workspaces/{workspace_id}
    GET    /api/tfe/v2/workspaces/{workspace_id}/tag-bindings
    GET    /api/tfe/v2/workspaces/{workspace_id}/effective-tag-bindings
    POST   /api/tfe/v2/workspaces/{workspace_id}/relationships/tags
    DELETE /api/tfe/v2/workspaces/{workspace_id}/relationships/tags
    PATCH  /api/tfe/v2/workspaces/{workspace_id}
    GET    /api/tfe/v2/workspaces/{workspace_id}/state-versions  [also /api/v1]
    GET    /api/tfe/v2/workspaces/{workspace_id}/current-state-version  [also /api/v1]
    GET    /api/tfe/v2/state-versions/{state_version_id}/download  [also /api/v1]
    GET    /api/tfe/v2/state-versions/{state_version_id}  [also /api/v1]
    POST   /api/tfe/v2/workspaces/{workspace_id}/state-versions
    PUT    /api/tfe/v2/state-versions/{state_version_id}/content
    PUT    /api/tfe/v2/state-versions/{state_version_id}/json-content
    POST   /api/tfe/v2/workspaces/{workspace_id}/actions/lock  [also /api/v1]
    POST   /api/tfe/v2/workspaces/{workspace_id}/actions/unlock  [also /api/v1]
    POST   /api/tfe/v2/workspaces/{workspace_id}/actions/force-unlock  [also /api/v1]

`DELETE /workspaces/{id}` is deliberately NOT here: the by-id delete is
admin/UI-only and lives on the native API. The only DELETE on this surface
is the no-op tags relationship above.
"""

import asyncio
import hashlib
import os
import re
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api import serialization
from terrapod.api.capability_access import resolve_capability_or_authenticate
from terrapod.api.dependencies import (
    DEFAULT_ORG,
    AuthenticatedUser,
    effective_platform_roles,
    get_current_user,
    label_reach_roles,
    require_non_runner,
)
from terrapod.api.engine_scope import engine_filter, load_workspace_scoped
from terrapod.api.ids import parse_id, strip_id_prefix
from terrapod.api.labels import validate_labels
from terrapod.api.pagination import MAX_PAGE_SIZE, build_meta, paginate, parse_page_params
from terrapod.api.prefixes import TFE_PREFIX, is_tfe_path
from terrapod.api.serialization import default_engine_version, rfc3339
from terrapod.api.serialization import engine_version_attr as _engine_version_attr
from terrapod.auth import capabilities as cap
from terrapod.auth import capability_urls
from terrapod.auth.capabilities import has_capability
from terrapod.config import DEFAULT_STORAGE_LOCATION
from terrapod.db.models import (
    DEFAULT_ANSIBLE_LINE,
    DEFAULT_SSH_HOST_KEY_POLICY,
    AuditLog,
    Run,
    StateVersion,
    Workspace,
    generate_uuid7,
    now_utc,
)
from terrapod.db.session import get_db
from terrapod.engines import TERRAFORM
from terrapod.logging_config import get_logger
from terrapod.services import agent_pool_service as _agent_pool_service
from terrapod.services import (
    ha_role,  # noqa: F401
    pool_set,
    run_service,
    workspace_settings,
)
from terrapod.services.parallelism import (
    DEFAULT_PARALLELISM,
    validate_configure_parallelism,
    validate_parallelism,
)
from terrapod.services.pool_rbac_service import resolve_pool_capabilities_for
from terrapod.services.remote_state_access import consumer_grant_id
from terrapod.services.workspace_name import validate_workspace_name
from terrapod.services.workspace_rbac_service import (
    fetch_custom_roles,
    resolve_workspace_capabilities_for,
)
from terrapod.services.workspace_settings import (
    validate_ansible_collections,
    validate_ansible_version,
)
from terrapod.storage import get_storage
from terrapod.storage.keys import state_key

router = APIRouter(tags=["tfe-v2"])

# Workspace by-id DELETE is the one path on the workspaces resource that
# the terraform/tofu CLI doesn't call (the legacy remote backend deletes
# by name, the cloud backend never deletes at all). Treated as Terrapod-
# native management and dual-mounted at /api/terrapod/v1 + a deprecated
# /api/v2 alias (removed in v0.24.0 — see #278).
extensions_router = APIRouter(tags=["tfe-v2-management"])

#: The routes that must answer for EVERY engine, mounted on BOTH surfaces (#1911).
#:
#: Locking a workspace and reading its state history are not Terraform concepts —
#: every engine Terrapod runs has state and a lock protecting it. But these routes
#: existed only on the TFE surface, which serves Terraform alone, so on a Pulumi
#: workspace the UI's State tab errored and its padlock 404d. The capability was
#: there; it had no door.
#:
#: Mounted here rather than moved: `terraform`/`tofu` drive the same paths through
#: their cloud backend, so they cannot move, and serving both is purely additive.
#: The handlers scope themselves on the REQUEST's prefix — the TFE mount still
#: 404s a Pulumi workspace, exactly as before — which is why every one of them
#: threads `request` down to `load_workspace_scoped`.
#:
#: The state-version WRITE routes stay TFE-only. They are the `go-tfe` upload
#: protocol (create, then PUT content to a capability URL); a Pulumi workspace's
#: state is published by its own update-complete path (#1564), never pushed
#: through this one.
dual_router = APIRouter(tags=["tfe-v2"])
logger = get_logger(__name__)

TFP_API_VERSION = "2.6"
TFP_APP_NAME = "Terrapod"
X_TFE_VERSION = (
    "v202301-1"  # TFE monthly format; pre-202302 disables structured run output (unsupported)
)
TERRAPOD_VERSION = os.environ.get("TERRAPOD_VERSION", "dev")


def _engine_filter(model):
    """Restrict a query to Terraform rows (#1407 §2, #1487).

    The TFE-compatible surface never learns about other engines. This has to hold
    even while Terraform is the only one that exists, because the moment a second
    appears a missing filter hands a Pulumi workspace to a `terraform` CLI that
    cannot parse it — and that is a silent wrong answer, not an error.

    Kept separate from `_primary_run_filter` deliberately: that one is about
    auxiliary runs and folding two unrelated meanings into one helper is how a
    filter later gets removed for the wrong reason.

    Name-uniqueness guards must NOT use this. `workspaces.name` is unique
    globally, across engines, so a guard that filtered by engine would decide a
    name was free and then hit an IntegrityError — turning a clean 422 into a 500.
    The introspection test knows about that exception by name.

    Delegates to `api/engine_scope.engine_filter`, which is the one
    implementation (#1572). It used to live here, and living here is what let the
    rule hold in this file while eight other router mounts on the same surface
    served other engines' rows unfiltered.
    """
    return engine_filter(model)


def _primary_run_filter():
    """Filter out auxiliary runs that should not affect workspace health.

    Excludes module-test runs (module impact analysis) and speculative
    VCS PR/MR runs — these are informational and should not influence
    the workspace's displayed status.
    """
    return ~or_(
        Run.source == "module-test",
        and_(Run.plan_only.is_(True), Run.vcs_pull_request_number.isnot(None)),
    )


def _rfc3339(dt) -> str:
    # One producer for the FORMAT (#2715): `serialization.rfc3339_or_empty` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339_or_empty(dt)


def _tfe_headers() -> dict[str, str]:
    return {
        "TFP-API-Version": TFP_API_VERSION,
        "TFP-AppName": TFP_APP_NAME,
        "X-TFE-Version": X_TFE_VERSION,
    }


_VAR_FILE_PATTERN = re.compile(r"^[\w./ -]+$")


def _validate_var_files(raw: object) -> list[str]:
    """Validate and sanitize var-files input.

    Rejects non-list types, non-string elements, path traversal, absolute
    paths, empty strings, and shell-unsafe characters.
    """
    if not isinstance(raw, list):
        raise HTTPException(status_code=422, detail="var-files must be a list of strings")
    if len(raw) > 20:
        raise HTTPException(status_code=422, detail="var-files: maximum 20 entries")
    result: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise HTTPException(status_code=422, detail="var-files entries must be strings")
        v = entry.strip()
        if not v:
            raise HTTPException(status_code=422, detail="var-files entries must be non-empty")
        if ".." in v or v.startswith("/"):
            raise HTTPException(status_code=422, detail=f"var-files: invalid path '{v}'")
        if not _VAR_FILE_PATTERN.match(v):
            raise HTTPException(
                status_code=422,
                detail=f"var-files: path contains invalid characters '{v}'",
            )
        result.append(v)
    return result


def _sanitize_working_directory(raw: str) -> str:
    return _422(workspace_settings.sanitize_working_directory, raw)


def _validate_trigger_prefixes(raw: object) -> list[str]:
    return _422(workspace_settings.validate_trigger_prefixes, raw)


def _validate_config_directory(raw: object) -> str | None:
    return _422(workspace_settings.validate_config_directory, raw)


def _validate_inventory_paths(raw: object) -> list[str]:
    return _422(workspace_settings.validate_inventory_paths, raw)


def _validate_drift_ignore_rules(raw: object) -> list[str]:
    return _422(workspace_settings.validate_drift_ignore_rules, raw)


def _422(validate: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call a `services.workspace_settings` rule, surfacing its ValueError as a 422.

    The rules themselves live in the service because four paths write these
    settings (#1763) — this is only the HTTP skin over them.

    Keyword arguments are forwarded too, because a rule over several fields
    wants them keyword-only: `validate_operations(False, True)` reads as either
    order at the call site, and getting it backwards would refuse exactly the
    workspaces it should accept.
    """
    try:
        return validate(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _validate_scan_skip_rules(raw: object) -> list[str]:
    return _422(workspace_settings.validate_scan_skip_rules, raw)


def _validate_workspace_name(name: str, engine: str = TERRAFORM) -> str:
    """HTTP wrapper over the canonical rule in `services.workspace_name`.

    The rule itself moved out of this router (#1299) because more than one
    path creates a workspace and the newest of them — undelete/restore —
    was checking only "non-empty string". A validator only one caller uses
    is one the next caller forgets.

    The engine is passed through because a Pulumi workspace is named
    `project::stack`, which the plain rule rejects (#1535).
    """
    try:
        return validate_workspace_name(name, engine)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _scan_enforcement_for(raw: object, engine: str, default: str) -> str:
    return _422(workspace_settings.validate_scan_enforcement, raw, engine, default)


def _validate_pulumi_bind_plan(raw: object, engine: str) -> bool:
    """`pulumi-bind-plan` (#1553): a boolean, meaningful only on a Pulumi workspace.

    Refused rather than ignored on any other engine. Terraform always applies
    its own saved plan, so accepting `true` there would record a setting that
    does nothing while saying it did something.
    """
    if not isinstance(raw, bool):
        raise HTTPException(status_code=422, detail="pulumi-bind-plan must be a boolean")
    if raw and engine != "pulumi":
        raise HTTPException(
            status_code=422, detail="pulumi-bind-plan applies only to Pulumi workspaces"
        )
    return raw


def _validate_ansible_version(raw: object) -> str:
    """HTTP wrapper over the canonical rule in `services.workspace_settings`."""
    try:
        return validate_ansible_version(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _refuse_unrunnable_selection(
    db: AsyncSession, *, ansible_version: str, ee_label: str
) -> None:
    """422 when this deployment has no execution environment for the selection.

    Two different refusals behind one call, and the difference matters:

    * an **unconfigured operator label** is always refused -- the map is local
      configuration, so there is no "cannot tell".
    * an **ansible-core line** is refused only when the available set is known.
      The set is read from a registry, so refusing on an unknown set would make
      an ordinary workspace edit depend on registry reachability (#2154 D7). The
      run-time path already names the image when an EE cannot be pulled, so this
      is an earlier, better error rather than the only guard.
    """
    from terrapod.services import ansible_ee_service

    try:
        await ansible_ee_service.validate_selection(
            db, ansible_version=ansible_version, ee_label=ee_label
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_ansible_collections(raw: object) -> list[dict[str, str]]:
    """HTTP wrapper over the canonical rule in `services.workspace_settings`."""
    try:
        return validate_ansible_collections(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_parallelism(raw: object) -> int:
    """HTTP wrapper over the canonical rule in `services.parallelism`."""
    try:
        return validate_parallelism(raw)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _validate_configure_parallelism(raw: object) -> int | None:
    """HTTP wrapper over the configure phase's rule (#2499)."""
    try:
        return validate_configure_parallelism(raw)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _validate_storage_location(raw: object) -> str | None:
    """HTTP wrapper over the storage-location rule."""
    try:
        return workspace_settings.validate_storage_location(raw)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _labels_to_tag_names(labels: dict | None) -> list[str]:
    """Render a workspace's labels as the legacy `tag-names` array.

    OpenTofu/Terraform's cloud backend reads `tag-names` to decide whether
    a workspace already carries the tags declared in its cloud block. We
    expose each label in both bare-key and `key=value` form so a cloud
    block written either way matches without an extra round-trip.

    Empty values are skipped on the `key=value` rendering only — a label
    with key `foo` and value `""` still appears as `"foo"` (matches
    `tags = ["foo"]`) but not `"foo="` (which no one would write).
    """
    if not labels:
        return []
    names: list[str] = []
    for k, v in labels.items():
        names.append(str(k))
        if v not in (None, ""):
            names.append(f"{k}={v}")
    return names


def _clamp_drift_interval(value: int) -> int:
    return _422(workspace_settings.clamp_drift_interval, value)


def _parse_plan_expiry(value) -> int | None:
    return _422(workspace_settings.validate_plan_expiry_seconds, value)


@router.get("/ping")
async def ping() -> JSONResponse:
    """TFE V2 API ping endpoint.

    Returns 200 OK with TFE-compatible headers. No auth required.
    Used by go-tfe client for initialization and version detection.
    """
    return JSONResponse(
        content={"app_name": TFP_APP_NAME, "version": TERRAPOD_VERSION},
        headers=_tfe_headers(),
    )


@router.get("/account/details")
async def account_details(
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Return current user in JSON:API format matching TFE schema.

    Used by `terraform login` to verify the token works after creation.
    Also used by go-tfe client to determine the authenticated user.
    """
    # Use email prefix as username (TFE convention)
    username = user.email.split("@")[0] if user.email else ""

    return JSONResponse(
        content={
            "data": {
                "id": username,
                "type": "users",
                "attributes": {
                    "username": username,
                    "email": user.email,
                    "is-service-account": user.kind in ("service_bound", "service_detached"),
                    "avatar-url": "",
                    "v2-only": False,
                    "permissions": {
                        "can-create-organizations": "admin" in effective_platform_roles(user),
                        "can-change-email": False,
                        "can-change-username": False,
                    },
                },
            }
        },
        headers=_tfe_headers(),
    )


# ── Organizations ────────────────────────────────────────────────────────────


@router.get("/organizations/default")
async def show_organization(
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Return organization details in JSON:API format.

    Only the hardcoded "default" organization exists.
    """

    return JSONResponse(
        content={
            "data": {
                "id": DEFAULT_ORG,
                "type": "organizations",
                "attributes": {
                    "name": DEFAULT_ORG,
                    "external-id": DEFAULT_ORG,
                    "created-at": "2025-01-01T00:00:00.000Z",
                    "email": "",
                    "permissions": {
                        "can-update": "admin" in effective_platform_roles(user),
                        "can-destroy": False,
                        "can-access-via-teams": False,
                        "can-create-module": True,
                        "can-create-team": False,
                        "can-create-workspace": True,
                        "can-manage-users": "admin" in effective_platform_roles(user),
                        "can-manage-subscription": False,
                        "can-manage-sso": False,
                        "can-update-oauth": False,
                        "can-update-sentinel": False,
                        "can-update-ssh-keys": False,
                        "can-update-api-token": True,
                        "can-traverse": True,
                        "can-start-trial": False,
                        "can-update-agent-pools": "admin" in effective_platform_roles(user),
                        "can-manage-tags": True,
                        "can-manage-varsets": True,
                        "can-read-varsets": True,
                        "can-manage-public-providers": False,
                        "can-create-provider": True,
                        "can-manage-public-modules": False,
                        "can-manage-custom-providers": True,
                        "can-manage-run-tasks": True,
                        "can-read-run-tasks": True,
                    },
                },
            }
        },
        headers=_tfe_headers(),
    )


@router.get("/organizations/default/entitlement-set")
async def organization_entitlements(
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Return feature entitlements for an organization.

    Enables all features — Terrapod is open source with no feature gating.
    """

    return JSONResponse(
        content={
            "data": {
                "id": DEFAULT_ORG,
                "type": "entitlement-sets",
                "attributes": {
                    "agents": True,
                    "audit-logging": True,
                    "configuration-designer": True,
                    "cost-estimation": True,
                    "global-run-tasks": True,
                    "operations": True,
                    "policy-enforcement": True,
                    "policy-limit": 0,
                    "policy-mandatory-enforcement-limit": 0,
                    "policy-set-limit": 0,
                    "private-module-registry": True,
                    "private-policy-agents": True,
                    "private-vcs": True,
                    "run-task-limit": 0,
                    "run-task-mandatory-enforcement-limit": 0,
                    "run-task-workspace-limit": 0,
                    "run-tasks": True,
                    "self-serve-billing": False,
                    "sentinel": False,
                    "sso": True,
                    "state-storage": True,
                    "teams": True,
                    "user-limit": 0,
                    "vcs-integrations": True,
                },
            }
        },
        headers=_tfe_headers(),
    )


# ── Organization run queue + capacity (#2378) ────────────────────────────────
#
# `docs/tfe-cli-surface.md` catalogued both of these as in-scope and neither was
# served. A 404 from either is FATAL upstream, not cosmetic: `waitForRun` does
# `return r, generalError("Failed to retrieve queue", err)`, so the plan or
# apply aborts rather than losing a "position in queue" message.
#
# **And it was reachable, which the issue first said it was not.** `confirmed`
# is a real `tfe.RunStatus`, so Terrapod reports it verbatim, and `waitForRun`
# returns early only on a status that is neither `pending` NOR `confirmed`. So
# right after `Runs.Apply` the CLI waits `backoffMin` = 1.000s, reads the run,
# and if it is still `confirmed` walks into the queue-position block. Measured
# on a single-node dev stack: confirm -> `applying` took 0.305s and 0.555s, so
# `tofu apply` worked by a ~450ms margin; with the listener scaled to zero the
# run held in `confirmed` for the whole 20s observation window, and there the
# apply aborts. A loaded deployment, a reconnecting listener or a cold pool is
# all it takes.


def _queue_item_json(run: Run, position: int, *, engine: str) -> dict:
    """One `runs` resource in the queue document, carrying its position.

    `position-in-queue` is the whole point of the route: `waitForRun` reads it
    off ITS OWN run in this list and then subtracts capacity's `running` from
    it. Omit the attribute and `position` stays 0, `ReadCapacity` is never
    called, and the CLI prints "waiting for the operation to start" instead of
    the queue position -- so the route would be served and do nothing.

    Deliberately NOT added to `_run_json` for every run. `tfe.Run` defines the
    attribute, but a run read through `GET /runs/{id}` has no position to
    report, and emitting a hardcoded 0 there while this list says 3 would be
    two answers to one question.
    """
    from terrapod.api.routers.runs import _run_json

    document = _run_json(run, engine=engine, tfe=True)
    document["data"]["attributes"]["position-in-queue"] = position
    return document["data"]


@router.get("/organizations/default/runs/queue")
async def organization_run_queue(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The deployment's run queue, as `Organizations.ReadRunQueue` reads it.

    **Which runs are LISTED is filtered by reach; the POSITIONS are not.** A run
    appears only if the caller holds `run:read` on its workspace, matching
    `GET /workspaces/{id}/runs` -- a cross-workspace run list is otherwise an
    inventory of what every team is running. But `position-in-queue` is computed
    over the whole queue, because it is the number the feature exists to produce
    and a position counted over the caller's visible slice understates the wait
    it is reporting. The disclosure that buys is an integer, not an identity, and
    the only run whose position the CLI reads is the caller's own -- which they
    can always see, having created it.

    Oldest first: a queue is served in the order it was joined, which is the
    opposite of every other run listing here.
    """
    visible = await visible_run_queue(db, user)
    items = [_queue_item_json(run, position, engine=engine) for run, position, engine in visible]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta}, headers=_tfe_headers())


async def visible_run_queue(
    db: AsyncSession, user: AuthenticatedUser
) -> list[tuple[Run, int, str]]:
    """The queue as this caller may see it: `(run, position, engine)`, oldest first.

    One producer, because the native route serves the same queue (#2425 §4.4) and
    the two halves that matter here are easy to get subtly different: WHICH runs
    are listed is filtered by reach, and the POSITIONS are not. A second copy of
    this loop would eventually count positions over the caller's visible slice,
    which understates the wait it is reporting.

    The engine comes back with each row because `_run_json` requires it with no
    default (#1536), and resolving it here is what keeps the workspace loaded
    once per DISTINCT workspace: a queue of fifty runs on one workspace must not
    be fifty lookups, and resolving capabilities per run is the O(fleet) shape
    #1056 forbids.
    """
    preloaded = await fetch_custom_roles(db, user.roles)
    token_preloaded = await fetch_custom_roles(db, user.pinned_roles or [])
    seen: dict[uuid.UUID, tuple[bool, str]] = {}
    out: list[tuple[Run, int, str]] = []
    for run, position in await run_service.organization_run_queue(db):
        if run.workspace_id not in seen:
            ws = await db.get(Workspace, run.workspace_id)
            caps = (
                await resolve_workspace_capabilities_for(
                    db,
                    user,
                    ws,
                    preloaded_roles=preloaded,
                    token_preloaded_roles=token_preloaded,
                )
                if ws is not None
                else frozenset()
            )
            seen[run.workspace_id] = (
                has_capability(caps, cap.RUN_READ),
                (getattr(ws, "engine", None) or TERRAFORM) if ws is not None else TERRAFORM,
            )
        may_read, engine = seen[run.workspace_id]
        if not may_read:
            continue
        out.append((run, position, engine))
    return out


@router.get("/organizations/default/capacity")
async def organization_capacity(
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """How many Terraform runs are waiting and running, deployment-wide.

    `Organizations.ReadCapacity`. The cloud backend reaches it only once it has
    found the caller's own run in the queue with a positive position, and then
    displays `position - running` -- so this has to describe the same population
    the positions were computed over: the same engine filter, and not filtered
    by who is asking. Two integers about load, carrying no identity.

    `pending` is `WAITING_STATES`, which includes a run whose configuration
    version is still uploading; `running` is `EXECUTING_STATES`. The id is the
    organization name, which is what `Capacity.Organization` -- the jsonapi
    `primary` field -- means.
    """
    pending, running = await run_service.organization_run_capacity(db)
    return JSONResponse(
        content={
            "data": {
                "id": DEFAULT_ORG,
                "type": "organization-capacity",
                "attributes": {"pending": pending, "running": running},
            }
        },
        headers=_tfe_headers(),
    )


# ── Projects (unsupported — see #279) ────────────────────────────────────────

# Terrapod is single-organization and has no project concept. The cloud
# backend calls these endpoints when the user sets `project = "..."` in
# their cloud block (see `cloud/backend.go:588, 676, 715` in OpenTofu).
# Returning 404 from a missing route would surface as "endpoint not
# found" with no actionable hint. Instead, return a 422 JSON:API error
# that points at the actual fix: omit the `project` argument.

_PROJECTS_NOT_SUPPORTED_BODY = {
    "errors": [
        {
            "status": "422",
            "title": "Projects are not supported",
            "detail": (
                "Terrapod is single-organization and has no project concept. "
                "Remove the `project` argument from your cloud block — the "
                "workspace lives directly under the organization."
            ),
        }
    ]
}


@router.get("/organizations/default/projects")
async def list_projects_unsupported(
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Reject project listings with a clear, actionable error."""
    return JSONResponse(
        status_code=422, content=_PROJECTS_NOT_SUPPORTED_BODY, headers=_tfe_headers()
    )


@router.post("/organizations/default/projects")
async def create_project_unsupported(
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Reject project creation with a clear, actionable error."""
    return JSONResponse(
        status_code=422, content=_PROJECTS_NOT_SUPPORTED_BODY, headers=_tfe_headers()
    )


# ── Workspaces ───────────────────────────────────────────────────────────────


def _compute_health_conditions(
    ws: Workspace,
    live_pool_ids: frozenset[uuid.UUID] | None = None,
    latest_run: Run | None = None,
) -> list[dict]:
    """Compute all active health conditions for a workspace.

    Columns plus ``latest_run``: it stopped being a pure function of workspace
    fields when ``run_errored`` was added (#2563), which is why every caller
    has to supply the run.

    ``live_pool_ids`` is the set of agent pools that currently have a live
    listener, resolved **once per request** by the caller (see
    ``_resolve_live_pools``). When it is None the caller had no liveness
    information available, and the liveness condition is skipped rather than
    guessed — a false "no runner" banner is worse than a missing one.

    ``latest_run`` is the workspace's newest PRIMARY run — the same one the
    status pill resolves from. The list and read paths already hold it, so it
    costs them nothing; the PATCH and the three lock endpoints load it through
    ``_latest_run_for``, one query each, because omitting it made this response
    disagree with the GET that followed about the same workspace. Until it was passed, every condition here came from a persistent
    workspace column and none of them read a run, so a workspace whose last
    plan or apply FAILED reported no condition at all: the status column said
    `errored` while the Health count said the estate was fine, and the Health
    filter could not find it.

    That was incoherent rather than merely incomplete, because `drift_errored`
    below is itself a failed run — drift detection is just a kind of run — so
    "a run failed" already counted, for exactly one kind of run. And
    `_primary_run_filter`, which decides what `latest_run` is, says in its own
    docstring that it exists to exclude runs "that should not affect workspace
    health": something was always meant to read runs here.
    """
    conditions: list[dict] = []

    if ws.state_diverged:
        conditions.append(
            {
                "code": "state_diverged",
                "severity": "error",
                "title": "State may be diverged",
                "detail": "The last apply completed but the state upload failed. "
                "The actual infrastructure may not match the stored state.",
            }
        )

    ws_pools = pool_set.workspace_pool_ids(ws)

    if ws.execution_mode == "agent" and not ws_pools:
        conditions.append(
            {
                "code": "no_agent_pool",
                "severity": "warning",
                "title": "No agent pool assigned",
                "detail": "This workspace is in agent execution mode but has no agent pool. "
                "Runs will be queued indefinitely because no runner can claim them.",
            }
        )
    elif (
        ws.execution_mode == "agent"
        and live_pool_ids is not None
        and not any(p in live_pool_ids for p in ws_pools)
    ):
        # Multi-pool routing (#1085) means a workspace survives losing one of
        # its pools — but not all of them. This is the "cut over now and
        # nothing runs" condition, so it is worth its own banner rather than
        # being inferred from a silent queue.
        plural = len(ws_pools) > 1
        conditions.append(
            {
                "code": "no_live_agent_pool",
                "severity": "error",
                "title": "No agent pool has a live runner",
                # The negation lives in the subject on BOTH branches. It used to
                # be carried by a "None of the" prefix that only existed on the
                # plural branch, so the singular form read "The agent pool ...
                # currently has a listener sending heartbeats" — the exact
                # opposite of the title, telling an operator the pool was fine.
                "detail": (
                    f"{'No agent pool' if plural else 'The agent pool'} assigned to "
                    f"this workspace {'has' if plural else 'has no'} "
                    f"{'a listener' if plural else 'listener'} sending heartbeats. "
                    "Runs will queue until one comes back or another pool is assigned."
                ),
            }
        )

    if ws.vcs_last_error:
        conditions.append(
            {
                "code": "vcs_error",
                "severity": "error",
                "title": "VCS polling failed",
                "detail": ws.vcs_last_error,
            }
        )

    if ws.drift_detection_enabled and ws.drift_status == "drifted":
        conditions.append(
            {
                "code": "drifted",
                "severity": "warning",
                "title": "Infrastructure drift detected",
                "detail": "A drift detection run found changes between the stored state "
                "and the actual infrastructure.",
            }
        )

    if latest_run is not None and latest_run.status == "errored":
        # Deliberately not narrowed to plan/apply. A drift run erroring is
        # ALREADY meant to be caught by `drift_errored` above, and that reads
        # `drift_status` — a column written by a separate triggered handler, so
        # when that handler does not run the workspace reports nothing while its
        # newest run sits errored. Deriving this from the run itself needs no
        # second write to have happened, which is the point: a failed run is a
        # fact about the run, and the condition should not depend on anything
        # else having recorded it. A workspace where both are true reports both,
        # which is accurate rather than noisy.
        conditions.append(
            {
                "code": "run_errored",
                "severity": "error",
                "title": "Last run errored",
                # The run's own message, following `vcs_error` above rather than
                # a generic sentence: an operator opening the expansion wants to
                # know WHAT failed, and "check the run output" sends them to a
                # page to read the thing we already have.
                "detail": (
                    latest_run.error_message
                    or "The most recent run failed. Check the run output for details."
                ),
            }
        )

    if ws.drift_detection_enabled and ws.drift_status == "errored":
        conditions.append(
            {
                "code": "drift_errored",
                "severity": "warning",
                "title": "Drift detection errored",
                "detail": "The last drift detection run failed. Check the run output for details.",
            }
        )

    return conditions


async def _resolve_live_pools(workspaces: list[Workspace]) -> frozenset[uuid.UUID] | None:
    """Resolve, in one Redis round-trip, which of these workspaces' pools are live.

    Called **once per request** and threaded into every ``_workspace_json`` on
    the page. Doing it per workspace would put a Redis round-trip on every row
    of the workspace list and undo the paged fast path (#1056).

    Returns None when liveness is unknown (Redis unreachable) so the caller
    stays quiet rather than claiming every pool is dead.
    """
    distinct: list[uuid.UUID] = []
    for ws in workspaces:
        for pid in pool_set.workspace_pool_ids(ws):
            if pid not in distinct:
                distinct.append(pid)
    live = await _agent_pool_service.live_pool_ids(distinct)
    return None if live is None else frozenset(live)


def _merged_oidc_audiences(ws: Workspace) -> dict[str, list[str]]:
    """This workspace's effective audience map (#1901).

    Its own override merged over the deployment catalogue, per key, which is
    the shape every read consumer is promised. Kept as a named helper rather
    than inlined because the merge is also what `run_service` snapshots at run
    creation, and the two must not drift.
    """
    from terrapod.config import settings
    from terrapod.services import cloud_identity_resolver

    return cloud_identity_resolver.resolve_for_workspace(ws, settings=settings)


def _effective_slack(ws) -> tuple[str, list[str] | None, str]:
    """`(channel, triggers, source)` for the read surface (#2885).

    `source` is why the channel is what it is -- `workspace`, `default`,
    `disabled` or `unset` -- because "my runs went quiet" is otherwise
    unanswerable from the API: an empty effective channel could be any of a
    cleared workspace value, a switch turned off, or a default nobody set.

    `triggers` is ALWAYS the concrete resolved set, so a consumer can use it
    without knowing the two-level rule. Whether anything narrowed it is a
    different question, and `slack-triggers` being null already answers it.
    """
    from terrapod.services import workspace_settings

    channel, triggers = workspace_settings.resolve_slack(ws)
    if not ws.slack_enabled:
        source = "disabled"
    elif (ws.slack_channel or "").strip():
        source = "workspace"
    elif channel:
        source = "default"
    else:
        source = "unset"
    # ALWAYS concrete, never None. An earlier version returned None for
    # "everything, because nothing narrowed it", to distinguish it from a
    # workspace that names all four on purpose -- but that provenance is already
    # what `slack-triggers` being null says, and encoding it HERE costs every
    # consumer a branch that re-derives "null means all four". Four surfaces each
    # re-implementing the resolver is the duplication this change exists to
    # remove, and on an attribute called "effective" a null reads as "nothing",
    # which is the wrong direction to be ambiguous in.
    return channel, sorted(triggers), source


def _workspace_json(
    ws: Workspace,
    caps: frozenset[str] | None = None,
    latest_run: Run | None = None,
    live_pool_ids: frozenset[uuid.UUID] | None = None,
    *,
    tfe: bool,
) -> dict:
    """Serialize a Workspace to TFE V2 JSON:API format.

    When ``caps`` (the caller's resolved capability set on this workspace)
    is provided, the permissions block reflects the user's actual
    capabilities. Otherwise defaults to no access (empty set).

    ``live_pool_ids`` feeds the pool-liveness health condition — see
    ``_resolve_live_pools``, resolved once per request.
    """
    caps = caps or frozenset()
    ws_pools = pool_set.workspace_pool_ids(ws)
    ws_pool_names = pool_set.workspace_pool_names(ws)

    latest_run_attr = None
    if latest_run is not None:
        acts = run_service.run_actions(latest_run)
        latest_run_attr = {
            "id": f"run-{latest_run.id}",
            "status": latest_run.status,
            "plan-only": latest_run.plan_only,
            "created-at": _rfc3339(latest_run.created_at),
            "run-kind": run_service.run_kind(latest_run),
            # `run-kind` and `plan-only` cannot say it: a destroy is `plan_apply`.
            "is-destroy": latest_run.is_destroy,
            # The run document's own `actions`, so a client need not re-derive it.
            "actions": {
                "is-confirmable": acts.confirmable,
                "is-discardable": acts.discardable,
                "is-cancelable": acts.cancelable,
                "is-retryable": acts.retryable,
            },
            # The three PHASE-START times, so a status badge can link to the
            # view that explains the status it is showing (#2413 F16).
            #
            # `status` alone cannot do it: `errored` does not say WHICH phase
            # errored, and the obvious end-timestamp rule identifies nothing on
            # an errored run, because the phase that failed never recorded a
            # finish. The last phase to have STARTED is the one that explains
            # the outcome.
            #
            # Deliberately NOT called `status-timestamps`, though those are the
            # key names the run document uses: that attribute carries queue and
            # finish times too, and a subset under the same name would read as
            # the whole of it. Same key names so one rule reads both --
            # `web/src/lib/run-phases.ts::explainingPhase` is the only producer
            # of "which phase explains this", and it takes any dict carrying
            # these keys.
            # Filtered on the DATETIME, not on the formatted string.
            # `_rfc3339(None)` returns `""`, so an `if v is not None` over
            # formatted values would drop nothing and emit `"planning-at": ""`
            # for a phase that never ran -- which reads as a value.
            #
            # This comment used to add that the run document's own
            # `status-timestamps` "has that exact dead filter and does emit the
            # empty strings". **That was false**, and it is recorded here rather
            # than deleted because it is re-derivable from a glance at this file
            # and the next reader might "fix" a filter that is already correct.
            # Measured: `routers/runs.py` filters that dict on `if v`, which is
            # truthy and so drops `""`; `git log --all -S "if v is not None"`
            # over that file returns nothing, with a working control, so the
            # string has never been in it. The run document has never emitted an
            # empty timestamp.
            "phase-started-at": {
                key: _rfc3339(started)
                for key, started in (
                    ("planning-at", latest_run.plan_started_at),
                    ("applying-at", latest_run.apply_started_at),
                    ("configuring-at", latest_run.configure_started_at),
                )
                if started is not None
            },
        }

    payload = {
        "data": {
            "id": f"ws-{ws.id}",
            "type": "workspaces",
            "attributes": {
                "name": ws.name,
                # COMPATIBILITY-SURFACE ONLY, and no longer stored (#2503).
                # `go-tfe` and the `terraform`/`tofu` cloud backend read this
                # key by name, so it stays on `/api/tfe/v2` — derived from the
                # one setting, which is what it has always meant. The native
                # pop below takes it off `/api/v1`, where the mode is the only
                # thing Terrapod's own consumers read.
                #
                # In the literal rather than conditional, for the reason the
                # `pulumi-bind-plan` pop records: the attribute-contract gate
                # AST-reads this dict and cannot see through a `**spread`, so
                # building it conditionally would un-freeze the key entirely.
                "auto-apply": run_service.resolve_auto_apply_mode(ws) != "never",
                # Auto-apply (#1274, #2503): `never`, `always`, `create` or
                # `create_update`. The setting itself, and the only form the
                # native surface carries.
                "auto-apply-mode": run_service.resolve_auto_apply_mode(ws),
                "execution-mode": ws.execution_mode,
                "operations": ws.execution_mode == "agent",
                "execution-backend": ws.execution_backend,
                # Which engine, not which binary (#1407). Always "terraform" on
                # this surface — it is filtered to Terraform (#1487) — but the UI
                # reads workspaces from here and resolves phase vocabulary from
                # it, so serialising it beats the UI assuming.
                "engine": ws.engine,
                # Pulumi only (#1553); always false elsewhere.
                # Pulumi-only. Dropped from the compatibility surface below,
                # after this literal rather than inside it — see the `tfe` pop at
                # the end of this function.
                "pulumi-bind-plan": ws.pulumi_bind_plan,
                # The Ansible roots and run defaults (#1929). Native-only, and
                # dropped from the compatibility surface by the same `tfe` pop
                # below for the same reason: `/api/tfe/v2` is engine-filtered to
                # Terraform and `go-tfe` switches on a fixed attribute set.
                #
                # Which operations the workspace has (#1966), beside the roots
                # each one uses. Native-only for the same reason as the roots,
                # and additionally because `operations` was never available on
                # the compatibility surface: it is TFE's own boolean there for
                # whether the workspace uses remote operations.
                "plan-apply-enabled": ws.plan_apply_enabled,
                "configure-enabled": ws.configure_enabled,
                "helm-enabled": ws.helm_enabled,
                # `""` is "use the ordering", which is the default and almost
                # always right (#2479).
                "default-run-kind": ws.default_run_kind or "",
                # How a configure starts (#1974). Both default false, so a
                # workspace that predates them reads as having no trigger --
                # which is exactly what it has.
                "auto-configure-enabled": ws.auto_configure_enabled,
                "configure-all-hosts": ws.configure_all_hosts,
                "ssh-host-key-policy": ws.ssh_host_key_policy,
                "dynamic-inventory-enabled": ws.dynamic_inventory_enabled,
                "inventory-scripts-enabled": ws.inventory_scripts_enabled,
                "configure-after-apply": ws.configure_after_apply,
                # An ordinary path, `""` meaning the configuration version's
                # root -- `working-directory`'s shape exactly. It has no null
                # state any more: whether there is a configure operation is
                # `configure-enabled` above (#1966).
                "config-directory": ws.config_directory,
                "inventory-paths": list(ws.inventory_paths or []),
                "default-playbook": ws.default_playbook,
                # The playbooks a configure on this workspace may choose from,
                # `[]` meaning any (#2527). The UI turns the `playbook` run
                # option into a select over it; the API refuses a run outside
                # it. An allow-list, so empty is open -- see the column.
                "playbooks": list(ws.playbooks or []),
                "default-limit": ws.default_limit,
                "hard-limit": ws.hard_limit,
                # One version, two spellings (#1559). `engine-version` is the
                # canonical one now that the column pins whichever engine the
                # workspace runs. `terraform-version` is not deprecated and is
                # not going away: go-tfe reads it by that name, so this surface
                # keeps both for good -- the same arrangement as
                # `structured`/`hcl` on variables.
                "engine-version": ws.engine_version or "",
                "terraform-version": ws.engine_version or "",
                # Empty means "the deployment default", which is what most
                # workspaces carry -- the resolved value is not substituted in,
                # because a client writing a read straight back would then pin
                # every workspace to whatever the default was at read time.
                "ansible-version": ws.ansible_version or "",
                "ansible-execution-environment": ws.ansible_execution_environment,
                # Returned as stored, never normalised: a provider writes this
                # back into state, so a reshaped value fails every apply.
                "ansible-collections": list(ws.ansible_collections or []),
                "terragrunt-enabled": ws.terragrunt_enabled,
                "terragrunt-version": ws.terragrunt_version or "",
                "working-directory": ws.working_directory,
                "locked": ws.locked,
                # Why the workspace is locked and who locked it (#1705). Only
                # reported while the lock is held, so a lock released by a path
                # that does not clear the columns never shows a stale reason.
                "lock-reason": ws.lock_reason if ws.locked else None,
                "locked-by": ws.locked_by if ws.locked else None,
                "resource-cpu": ws.resource_cpu,
                "parallelism": ws.parallelism,
                "configure-parallelism": ws.configure_parallelism,
                "storage-location": ws.storage_location,
                "resource-memory": ws.resource_memory,
                # The EE sidecar's own pair (#2154). Returned UNRESOLVED -- `""`
                # means "the deployment default" and must not be substituted
                # here, or a client writing a read straight back would pin every
                # inheriting workspace to whatever the default was at read time.
                "ee-resource-cpu": ws.ee_resource_cpu,
                "ee-resource-memory": ws.ee_resource_memory,
                # The MERGED view, not the stored override: the workspace's own
                # map resolved over the deployment catalogue, per key. Clients
                # see what this workspace would actually mint for, because the
                # override alone is unreadable on its own — a key's absence
                # means "inherit", and without the merge a reader cannot tell
                # that from "nothing here".
                #
                # No DB access: the resolver is a dict merge over
                # `settings.auth.oidc_issuer.audiences`, so this adds no query
                # and cannot desynchronise a test that scripts `db.execute` in
                # order (the #1565 trap).
                #
                # The consequence is the provider's, and it is handled there:
                # a read is a SUPERSET of what was written, so a consumer must
                # reconcile only the keys it owns rather than storing this
                # wholesale. See the `oidc_audiences` attribute.
                "oidc-audiences": _merged_oidc_audiences(ws),
                "vcs-repo-url": ws.vcs_repo_url,
                "vcs-branch": ws.vcs_branch,
                "vcs-connection-id": f"vcs-{ws.vcs_connection_id}"
                if ws.vcs_connection_id
                else None,
                "var-files": ws.var_files or [],
                "trigger-prefixes": ws.trigger_prefixes or [],
                "drift-ignore-rules": ws.drift_ignore_rules or [],
                "debug-mode": ws.debug_mode,
                "ai-summary-mode": ws.ai_summary_mode,
                "ai-policy-mode": ws.ai_policy_mode,
                "ai-summary-context": ws.ai_summary_context,
                # Slack app (#556). `slack-channel` is the workspace's OWN value --
                # empty means it inherits `slack.default_channel` (#2885), not that
                # it posts nothing. The `effective-*` pair below is what actually
                # applies; both are read-only, so a client writing a read straight
                # back cannot pin a workspace to today's default.
                "slack-channel": ws.slack_channel,
                "slack-triggers": ws.slack_triggers,
                "slack-enabled": ws.slack_enabled,
                "effective-slack-channel": _effective_slack(ws)[0],
                "effective-slack-triggers": _effective_slack(ws)[1],
                "slack-channel-source": _effective_slack(ws)[2],
                "drift-detection-enabled": ws.drift_detection_enabled,
                "drift-detection-interval-seconds": ws.drift_detection_interval_seconds,
                # Scheduled configure runs (#2538). `last-at` is read-only: it is
                # when the schedule fired, not something a client sets.
                "scheduled-configure-enabled": ws.scheduled_configure_enabled,
                "scheduled-configure-cron": ws.scheduled_configure_cron,
                "scheduled-configure-timezone": ws.scheduled_configure_timezone,
                "scheduled-configure-last-at": rfc3339(ws.scheduled_configure_last_at),
                # Security scanning (#1036): deterministic Checkov/Trivy scan stage.
                "security-scan-enforcement": ws.security_scan_enforcement,
                "security-scan-engine": ws.security_scan_engine,
                "security-scan-severity-threshold": ws.security_scan_severity_threshold,
                "security-scan-skip-rules": ws.security_scan_skip_rules or [],
                # Per-workspace plan expiry TTL (#646); null = disabled (default).
                "plan-expiry-seconds": ws.plan_expiry_seconds,
                "drift-last-checked-at": _rfc3339(ws.drift_last_checked_at),
                "drift-status": ws.drift_status,
                "drift-latest-run-id": (
                    f"run-{ws.drift_latest_run_id}" if ws.drift_latest_run_id else None
                ),
                "state-diverged": ws.state_diverged,
                "lifecycle-state": ws.lifecycle_state,
                "lifecycle-reason": ws.lifecycle_reason,
                "health-conditions": _compute_health_conditions(ws, live_pool_ids, latest_run),
                "vcs-last-polled-at": _rfc3339(ws.vcs_last_polled_at),
                # Advances on every poll ATTEMPT, where `vcs-last-polled-at`
                # advances only on success. The gap between the two is what
                # makes a stalled workspace detectable from the API without
                # having to trust that an error was recorded (#1089).
                "vcs-last-attempted-at": _rfc3339(ws.vcs_last_attempted_at),
                "vcs-last-error": ws.vcs_last_error,
                "vcs-last-error-at": _rfc3339(ws.vcs_last_error_at),
                "vcs-workflow": ws.vcs_workflow,
                "allow-fork-pr-plans": ws.allow_fork_pr_plans,
                "auto-merge": ws.auto_merge,
                "auto-merge-strategy": ws.auto_merge_strategy,
                "latest-run": latest_run_attr,
                # Multi-pool routing (#1085). `agent-pool-ids` is the full set;
                # every pool in it is equally eligible to claim a run. The
                # singular `agent-pool-id`/`agent-pool-name` are kept
                # indefinitely for un-upgraded clients and resolve to element 0
                # — a projection, NOT a preference.
                "agent-pool-id": f"apool-{ws_pools[0]}" if ws_pools else None,
                "agent-pool-ids": [f"apool-{p}" for p in ws_pools],
                "agent-pool-name": (ws_pool_names[0] if ws_pool_names else None),
                # Names for the WHOLE set, positionally matching
                # `agent-pool-ids`. `agent-pool-name` above is the singular
                # back-compat projection and only ever describes element 0.
                #
                # Emitted because the alternative is every consumer fetching
                # the entire pool list purely to turn ids into labels — which
                # the web UI did only when entering edit mode, so the read-only
                # view rendered raw `apool-<uuid>` and nothing else. The names
                # are already resolved here; withholding them made a UUID the
                # default thing an operator sees.
                "agent-pool-names": list(ws_pool_names),
                "vcs-connection-name": ws.vcs_connection.name if ws.vcs_connection else None,
                "labels": ws.labels or {},
                # `tag-names` is what OpenTofu/Terraform's cloud backend
                # reads to decide whether the workspace already has the
                # cloud-block tags. Without it, `workspaceTagsRequireUpdate`
                # always returns true → fires `AddTags` (POST
                # /relationships/tags) → 404 → init fails. We mirror each
                # label as both bare-key and key=value form so cloud blocks
                # written either way (`tags = ["foo"]` vs
                # `tags = ["foo=bar"]`) match.
                "tag-names": _labels_to_tag_names(ws.labels),
                "owner-email": ws.owner_email,
                "created-at": _rfc3339(ws.created_at),
                "updated-at": _rfc3339(ws.updated_at),
                "permissions": {
                    "can-update": has_capability(caps, cap.WORKSPACE_SETTINGS),
                    "can-destroy": has_capability(caps, cap.WORKSPACE_DELETE),
                    "can-queue-run": has_capability(caps, cap.RUN_PLAN),
                    # Distinct from can-queue-run, which is plan-only. Without
                    # it a UI cannot tell whether to offer an apply, so it either
                    # hides the capability from people who have it or shows a
                    # control that 403s on press (#1340).
                    "can-queue-apply": has_capability(caps, cap.RUN_APPLY),
                    # A destroy run is its own grant (run:apply-destroy), which a
                    # custom role can hold without run:apply or lack alongside it.
                    # Without this flag a UI offers Queue destroy / Retry on a
                    # destroy run to people the API refuses (#1634).
                    "can-queue-destroy": has_capability(caps, cap.RUN_APPLY_DESTROY),
                    "can-read-state-versions": has_capability(caps, cap.STATE_READ_METADATA),
                    "can-create-state-versions": has_capability(caps, cap.STATE_WRITE),
                    "can-read-variable": has_capability(caps, cap.VAR_READ),
                    "can-update-variable": has_capability(caps, cap.VAR_WRITE),
                    "can-lock": has_capability(caps, cap.WORKSPACE_LOCK),
                    "can-unlock": has_capability(caps, cap.WORKSPACE_LOCK),
                    "can-force-unlock": has_capability(caps, cap.WORKSPACE_FORCE_UNLOCK),
                    "can-read-settings": has_capability(caps, cap.WORKSPACE_READ),
                },
                "actions": {
                    "is-destroyable": has_capability(caps, cap.WORKSPACE_DELETE),
                },
            },
            # JSON:API house style (#1063): links live in `relationships`. The
            # matching `*-id` attributes above are kept indefinitely for
            # back-compat — the relationship is the canonical form, additive.
            "relationships": {
                "organization": {
                    "data": {"id": DEFAULT_ORG, "type": "organizations"},
                },
                **(
                    {
                        "vcs-connection": {
                            "data": {
                                "id": f"vcs-{ws.vcs_connection_id}",
                                "type": "vcs-connections",
                            },
                        },
                    }
                    if ws.vcs_connection_id
                    else {}
                ),
                **(
                    {
                        # Singular: element 0, for clients that predate the set.
                        "agent-pool": {
                            "data": {
                                "id": f"apool-{ws_pools[0]}",
                                "type": "agent-pools",
                            },
                        },
                        # Plural: the canonical form of the link (#1085).
                        "agent-pools": {
                            "data": [{"id": f"apool-{p}", "type": "agent-pools"} for p in ws_pools],
                        },
                    }
                    if ws_pools
                    else {}
                ),
            },
        }
    }
    if tfe:
        # `pulumi-bind-plan` is a Pulumi concept, and this surface serves
        # Terraform alone — it could only ever be `false` here (#1911). "Harmless"
        # was a property of today's value, not of the attribute, and it was the
        # one Pulumi concept reaching a wire pinned to Terraform.
        #
        # Removed here rather than made conditional inside the literal, because
        # the attribute-contract gate AST-reads that literal and cannot see
        # through a `**spread` — building it that way made the key vanish from
        # the snapshot entirely, un-freezing it for the native consumers that DO
        # read it. A pop keeps it frozen and still takes it off this wire.
        #
        # Gated on the door and not on `ws.engine`, so the native representation
        # is unchanged for every engine: a consumer already reading this key on a
        # Terraform workspace keeps getting it.
        payload["data"]["attributes"].pop("pulumi-bind-plan", None)
        for _native_only in (
            "plan-apply-enabled",
            "configure-enabled",
            "helm-enabled",
            "auto-configure-enabled",
            "configure-all-hosts",
            # Renamed with the column it serves (#2592). The pop is
            # `pop(key, None)`, so a stale entry here is a SILENT no-op -- which
            # is how the renamed attribute came to leak onto this wire until
            # `test_a_terraform_workspace_reads_the_same_on_both_surfaces`
            # caught it. The contract snapshot cannot: it AST-reads the literal
            # above and has no view of this list.
            "ssh-host-key-policy",
            "dynamic-inventory-enabled",
            "inventory-scripts-enabled",
            "configure-after-apply",
            "config-directory",
            "inventory-paths",
            "default-playbook",
            "playbooks",
            "default-limit",
            "hard-limit",
            # Which run button is primary is a Terrapod UI concept (#2479):
            # `terraform` and `tofu` have no run button, so it could only ever
            # be noise on this wire.
            "default-run-kind",
            # Where objects are stored is a Terrapod deployment concept that no
            # `terraform`/`tofu`/`tfci` invocation reads.
            "storage-location",
        ):
            payload["data"]["attributes"].pop(_native_only, None)
    else:
        # The opposite direction to every pop above, and the only attribute
        # that goes this way: `auto-apply` is a COMPATIBILITY projection of
        # `auto-apply-mode` rather than a setting of its own (#2503). It is
        # kept on `/api/tfe/v2` because `go-tfe` reads it by name, and taken
        # off the native wire because offering both spellings of one setting
        # is what let a caller contradict itself in the first place.
        payload["data"]["attributes"].pop("auto-apply", None)
    return payload


def _parse_tag_filters(request: Request) -> list[tuple[str, str | None]]:
    """Extract cloud-block tag filters from a workspace-list request.

    The terraform/tofu CLI's `cloud { workspaces { tags = ... } }` block emits two
    query-parameter shapes depending on whether `tags` is a list or a map:

      - list form  `tags = ["core", "env:prod"]`
            -> `?search[tags]=core,env:prod`
            (each comma-separated token is a bare key, `key:value`, or
            `key=value`; OpenTofu emits the colon form for set-of-string
            tags since `=` isn't a legal tag character)

      - map form   `tags = { env = "prod" }`
            -> `?filter[tagged][0][key]=env&filter[tagged][0][value]=prod`
            (Terraform 1.10+ only; OpenTofu rejects map tags, so the colon
            list form above is the portable way to select by key+value)

    Terrapod doesn't have a separate "tags" concept on workspaces; instead each
    tag is matched against `Workspace.labels` (which is also the source of
    label-based RBAC). A bare key matches any workspace that has that label key
    set; `key=value` matches an exact label entry.

    Returns a list of `(key, value)` tuples where `value` is `None` for
    key-only matches.
    """
    filters: list[tuple[str, str | None]] = []

    # List form: search[tags]=a,b,c=d,e:f
    # A token is a bare `key`, or `key=value` / `key:value`. tofu's cloud
    # block emits the COLON form for set-of-string tags
    # (`tags = ["repo:web-app"]`) because `=` is not a legal tofu/TFC
    # tag character and the map form isn't supported in OpenTofu; the `=`
    # form comes from go-tfe / direct API callers. Split on whichever
    # separator appears first so both map to an exact key=value label.
    raw_tags = request.query_params.get("search[tags]", "")
    if raw_tags:
        for token in raw_tags.split(","):
            token = token.strip()
            if not token:
                continue
            sep_positions = [token.find(c) for c in (":", "=") if c in token]
            if sep_positions:
                i = min(sep_positions)
                k, v = token[:i].strip(), token[i + 1 :].strip()
                if k:
                    filters.append((k, v))
            else:
                filters.append((token, None))

    # Map form: filter[tagged][N][key|value]=...
    indexed: dict[int, dict[str, str]] = {}
    for qk, qv in request.query_params.multi_items():
        m = re.match(r"^filter\[tagged\]\[(\d+)\]\[(key|value)\]$", qk)
        if not m:
            continue
        idx = int(m.group(1))
        indexed.setdefault(idx, {})[m.group(2)] = qv
    for idx in sorted(indexed):
        entry = indexed[idx]
        key = entry.get("key", "").strip()
        if not key:
            continue
        value = entry.get("value")
        filters.append((key, value.strip() if value is not None else None))

    return filters


async def _latest_runs_for(ws_ids: list, db: AsyncSession) -> dict:
    """Map ``workspace_id -> latest primary Run`` for the given workspaces in a
    single ``DISTINCT ON`` query (empty dict for no ids). Shared by the see-all
    fast path and the general path in ``list_workspaces``."""
    latest_runs: dict = {}
    if ws_ids:
        latest_run_q = (
            select(Run)
            .where(Run.workspace_id.in_(ws_ids), _primary_run_filter(), _engine_filter(Run))
            .order_by(Run.workspace_id, Run.created_at.desc())
            .distinct(Run.workspace_id)
        )
        run_result = await db.execute(latest_run_q)
        for run in run_result.scalars().all():
            latest_runs[run.workspace_id] = run
    return latest_runs


async def _latest_run_for(ws, db: AsyncSession, *, scoped: bool):
    """The workspace's newest primary run, or None.

    The single-workspace counterpart of `_latest_runs_for`. It exists because
    `health-conditions` stopped being a pure function of workspace columns when
    `run_errored` was added (#2563): a caller that does not supply `latest_run`
    silently drops that one condition, so the same workspace reported a
    different health on the mutation responses than on the GET that followed.
    Saving the settings form made the banner disappear until the next read.

    `scoped` matches the caller's surface for the reason the primary GET gives:
    the engine filter is redundant on the TFE side and wrong on the native one.
    """
    result = await db.execute(
        select(Run)
        .where(
            Run.workspace_id == ws.id,
            _primary_run_filter(),
            _engine_filter(Run) if scoped else True,
        )
        .order_by(Run.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


@router.get("/organizations/default/workspaces")
async def list_workspaces(
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> JSONResponse:
    """List Terraform workspaces (filtered by user permissions).

    Terraform only, by design (#1487): a `terraform` CLI must never be handed
    another engine's row. The native `GET /api/v1/workspaces` lists every engine
    this deployment enables (#1554), through the same body below.
    """
    query = select(Workspace).where(_engine_filter(Workspace)).order_by(Workspace.name)
    return await _list_workspaces_impl(query, user, db, request, _latest_runs_for)


async def _list_workspaces_impl(query, user, db, request, latest_runs_for) -> JSONResponse:
    """The list body both surfaces share.

    The caller's base query decides which engines are in scope, and
    ``latest_runs_for`` which runs count as a workspace's latest; this adds the
    search and tag filters, RBAC and paging, so the two lists cannot drift.
    """

    # Support ?search[name]= filter
    search_name = request.query_params.get("search[name]", "") if request else ""
    if search_name:
        query = query.where(Workspace.name.ilike(f"%{search_name}%"))

    # Cloud-block tag filtering. Tags are matched against Workspace.labels —
    # see _parse_tag_filters for the dual-form parsing.
    if request is not None:
        for k, v in _parse_tag_filters(request):
            if v is None:
                query = query.where(Workspace.labels.has_key(k))  # noqa: W601
            else:
                query = query.where(Workspace.labels.contains({k: v}))

    # Fast path for see-all principals at scale (#1056). A platform admin or
    # auditor is visible on EVERY workspace, so the RBAC filter is a no-op — and
    # loading + serialising the whole table on every paged request is O(N) work
    # thrown away (it dominated list latency once the estate grew to thousands
    # of workspaces). When such a principal asks for a specific page, count +
    # slice in SQL (LIMIT/OFFSET) so the cost is O(page), not O(estate). The
    # ordering, filters, and wire shape are identical to the general path below.
    page_number, page_size = parse_page_params(request)
    platform_roles = effective_platform_roles(user)
    sees_all = "admin" in platform_roles or "audit" in platform_roles
    if sees_all and page_size is not None:
        total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
        capped = min(page_size, MAX_PAGE_SIZE)
        page_ws = (
            (await db.execute(query.limit(capped).offset((page_number - 1) * capped)))
            .scalars()
            .all()
        )
        latest_runs = await latest_runs_for([ws.id for ws in page_ws], db)
        live_pools = await _resolve_live_pools(list(page_ws))
        data = []
        for ws in page_ws:
            caps = await resolve_workspace_capabilities_for(db, user, ws)
            data.append(
                _workspace_json(
                    ws,
                    caps,
                    latest_run=latest_runs.get(ws.id),
                    live_pool_ids=live_pools,
                    tfe=is_tfe_path(request.url.path),
                )["data"]
            )
        return JSONResponse(
            content={"data": data, "meta": build_meta(total, page_number, page_size)},
            headers=_tfe_headers(),
        )

    result = await db.execute(query)
    workspaces = result.scalars().all()

    # Batch-load latest run per workspace using DISTINCT ON
    latest_runs = await latest_runs_for([ws.id for ws in workspaces], db)

    # Filter to workspaces user has at least read access to
    live_pools = await _resolve_live_pools(list(workspaces))
    visible = []
    for ws in workspaces:
        caps = await resolve_workspace_capabilities_for(db, user, ws)
        if caps:
            visible.append(
                _workspace_json(
                    ws,
                    caps,
                    latest_run=latest_runs.get(ws.id),
                    live_pool_ids=live_pools,
                    tfe=is_tfe_path(request.url.path),
                )["data"]
            )

    # Optional JSON:API pagination (TFE wire shape). page[size]>=1 returns that
    # page; page[size]=0 or absent params return the full RBAC-filtered list as a
    # single page. meta is always emitted so paginating clients (go-terrapod,
    # the provider, go-tfe) can loop, while bulk-fetch callers stay unaffected.
    page_items, meta = paginate(visible, request)

    return JSONResponse(
        content={"data": page_items, "meta": meta},
        headers=_tfe_headers(),
    )


@router.get("/organizations/default/workspaces/{workspace_name}")
async def show_workspace(
    request: Request,
    workspace_name: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show a workspace by organization and name (TFE surface: Terraform only)."""
    return await _show_workspace_by_name(workspace_name, user, db, request=request)


async def _show_workspace_by_name(
    workspace_name: str,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    request: Request,
) -> JSONResponse:
    """The by-name lookup, scoped on the surface that asked.

    No native route is mounted here, and that is the point: the native surface
    already resolves a name, because `GET /api/v1/workspaces/{ref}` takes an id
    OR a name (`workspace_extensions._native_workspace`) — a Pulumi workspace is
    addressed by its `project::stack` name everywhere a person meets it. A second
    native path for the same lookup would be surface for nothing. The gap #1911
    names is in the *consumer*: the UI's deep-link resolver reached for the TFE
    route, which serves Terraform alone.
    """
    scoped = is_tfe_path(request.url.path)
    result = await db.execute(
        select(Workspace).where(
            Workspace.name == workspace_name,
            # One statement so the source-introspection guard can see the filter.
            _engine_filter(Workspace) if scoped else True,
        )
    )
    ws = result.scalar_one_or_none()
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not caps:
        # Runner-token consumers can resolve the producer workspace by name
        # so the OpenTofu `remote` backend's first hop (workspace lookup) in
        # `data "terraform_remote_state"` finds it instead of falling through
        # to its create-if-not-found code path (which then 403s on the
        # runner's missing org-write permission). Allowlist check mirrors
        # the state-read endpoints below.
        if await _runner_state_read_allowed(db, user, ws):
            caps = cap.caps_for_level("read")
        else:
            raise HTTPException(status_code=404, detail="Workspace not found")

    # Load latest primary run for this workspace (excludes module-test / speculative PR runs)
    run_result = await db.execute(
        select(Run)
        .where(
            Run.workspace_id == ws.id,
            _primary_run_filter(),
            # Runs of a workspace this surface has already been allowed to see,
            # so the filter is redundant on the TFE side and wrong on the native
            # one — a Pulumi workspace's own runs are what a native caller asked
            # for.
            _engine_filter(Run) if scoped else True,
        )
        .order_by(Run.created_at.desc())
        .limit(1)
    )
    latest_run = run_result.scalar_one_or_none()

    return JSONResponse(
        content=_workspace_json(
            ws,
            caps,
            latest_run=latest_run,
            live_pool_ids=await _resolve_live_pools([ws]),
            tfe=scoped,
        ),
        headers=_tfe_headers(),
    )


_POOL_SET_UNSET = object()


async def _resolve_pool_set_attrs(
    attrs: dict,
    db: AsyncSession,
    user: AuthenticatedUser,
) -> object | list[uuid.UUID]:
    """Resolve the requested agent-pool set from workspace write attributes.

    Accepts either form (#1085):

    * ``agent-pool-ids`` — the full set. Every pool in it is equally eligible
      to claim a run.
    * ``agent-pool-id`` — the pre-multi-pool singular attribute, still sent by
      un-upgraded clients. It means "this workspace has exactly this one pool",
      so it *replaces* the whole set.

    Sending both is rejected rather than silently picking one: the two would
    disagree the moment a client set them inconsistently, and guessing which
    the caller meant is exactly the kind of ambiguity that loses a pool.

    Returns ``_POOL_SET_UNSET`` when neither attribute is present (so a PATCH
    that doesn't mention pools leaves the set alone), otherwise the resolved
    pool ids in declared order. ``pool:assign`` is required on **every** pool
    in the set — a caller may not attach a workspace to a pool they could not
    attach it to individually.
    """
    has_singular = "agent-pool-id" in attrs
    has_plural = "agent-pool-ids" in attrs
    if has_singular and has_plural:
        raise HTTPException(
            status_code=422,
            detail=(
                "Set either agent-pool-id or agent-pool-ids, not both. "
                "agent-pool-id assigns a single pool; agent-pool-ids assigns the full set."
            ),
        )
    if not has_singular and not has_plural:
        return _POOL_SET_UNSET

    if has_plural:
        raw = attrs.get("agent-pool-ids") or []
        if not isinstance(raw, list):
            raise HTTPException(status_code=422, detail="agent-pool-ids must be a list")
    else:
        singular = attrs.get("agent-pool-id")
        raw = [singular] if singular else []

    try:
        requested = pool_set.normalise(raw)
    except Exception:  # pragma: no cover - normalise is total, belt and braces
        requested = []
    if len(requested) != len([r for r in raw if r]):
        raise HTTPException(status_code=422, detail="agent pool ids must be unique and valid")

    for pool_id in requested:
        target_pool = await _agent_pool_service.get_pool(db, pool_id)
        if target_pool is None:
            raise HTTPException(status_code=404, detail="Agent pool not found")
        pool_caps = await resolve_pool_capabilities_for(
            db,
            user,
            pool_name=target_pool.name,
            pool_labels=target_pool.labels or {},
            owner_email=target_pool.owner_email or "",
        )
        if not has_capability(pool_caps, cap.POOL_READ):
            raise HTTPException(status_code=404, detail="Agent pool not found")
        if not has_capability(pool_caps, cap.POOL_ASSIGN):
            raise HTTPException(
                status_code=403,
                detail="Requires write permission on agent pool",
            )

    return requested


async def _enforce_repository_allowlist(db, *, conn_id, repo_url: str) -> None:
    """403 if this connection may not be pointed at this repository.

    GHSA-v8g7-pqrj-8mcm's second half. Separate from the connection gate because
    the two have different remedies: "you may not use this connection" is a claim
    problem and "this connection may not go there" is a scoping one, and collapsing
    them sends the operator to ask for the wrong thing.
    """
    from terrapod.db.models import VCSConnection as _VCSConnection
    from terrapod.services.vcs_connection_rbac import (
        repository_allowed,
        repository_refusal_detail,
    )

    conn = await db.get(_VCSConnection, conn_id)
    if conn is None:
        return  # the caller's own existence check reports this
    if not repository_allowed(conn, repo_url):
        raise HTTPException(
            status_code=403,
            detail=repository_refusal_detail(
                conn_id, repo_url, list(conn.allowed_repositories or [])
            ),
        )


@router.post("/organizations/default/workspaces")
async def create_workspace(
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(require_non_runner),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Create a workspace. Any authenticated user can create.

    Always Terraform. This is the CLI compatibility surface, which never learns
    about other engines (`_engine_filter` above); a workspace for another engine
    is created on the native surface, which is where the `engine` attribute
    lives. Pinning it here rather than reading it from the body is what keeps a
    TFE client unable to express an engine it could not then see.
    """
    return await _create_workspace_impl(body, user, db, engine=TERRAFORM, tfe=True)


async def _create_workspace_impl(
    body: dict,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    engine: str,
    tfe: bool,
) -> JSONResponse:
    """The shared create, parameterised by engine (#1535).

    Kept in this module because every validator it calls is private to it —
    moving the body to a service would relocate a dozen helpers off the surface
    they belong to, for no gain. The engine is a keyword argument with no
    default so each caller states its intent: the route above pins Terraform,
    and the native route validates against the engines this deployment enables.
    """
    attrs = body.get("data", {}).get("attributes", {})
    name = _validate_workspace_name(attrs.get("name", ""), engine)

    # Check for existing
    result = await db.execute(select(Workspace).where(Workspace.name == name))
    if result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=422, detail=f"Workspace '{name}' already exists")

    # Resolve the VCS connection, from either form.
    #
    # The read side emits `vcs-connection-id` as an attribute, so a
    # read-modify-write round-trip naturally sends it back as one — and until
    # now both create and update accepted only the relationship and dropped the
    # attribute silently, with a 2xx. Accept both; the relationship stays
    # canonical and wins when both are present.
    import uuid as _uuid

    def _parse_conn_id(raw: object) -> _uuid.UUID | None:
        if raw in (None, ""):
            return None
        try:
            return _uuid.UUID(str(raw).removeprefix("vcs-"))
        except ValueError:
            raise HTTPException(
                status_code=422, detail=f"Invalid vcs-connection-id: {raw}"
            ) from None

    vcs_connection_id = _parse_conn_id(attrs.get("vcs-connection-id"))
    relationships = body.get("data", {}).get("relationships", {})
    vcs_conn_data = relationships.get("vcs-connection", {}).get("data", {})
    if vcs_conn_data:
        vcs_conn_id_str = vcs_conn_data.get("id", "")
        if vcs_conn_id_str:
            vcs_connection_id = _parse_conn_id(vcs_conn_id_str)

    # GHSA-v8g7-pqrj-8mcm: a connection id is discoverable — it is serialised to
    # anyone with read on a workspace using it — and naming one grants everything
    # that credential reaches, so the reference needs authorising like any other
    # grant. Checked here, after BOTH the attribute and the relationship have been
    # resolved, so neither spelling slips past.
    if vcs_connection_id is not None:
        from terrapod.services.vcs_connection_rbac import (
            may_reference_connection,
            refusal_detail,
        )

        if not await may_reference_connection(
            db,
            conn_id=vcs_connection_id,
            actor_email=user.email,
            is_platform_admin="admin" in effective_platform_roles(user),
            actor_roles=sorted(label_reach_roles(user)),
        ):
            raise HTTPException(status_code=403, detail=refusal_detail(vcs_connection_id))

        # The residual half of the same finding: being entitled to the connection
        # says nothing about WHICH repository it may be pointed at, and the URL is
        # just a string on the workspace. An empty allowlist means any, so this is
        # inert until an operator narrows a connection.
        await _enforce_repository_allowlist(
            db, conn_id=vcs_connection_id, repo_url=attrs.get("vcs-repo-url", "")
        )

    from terrapod.config import settings

    resolved_pools = await _resolve_pool_set_attrs(attrs, db, user)
    requested_pool_ids: list = [] if resolved_pools is _POOL_SET_UNSET else resolved_pools

    execution_mode = attrs.get("execution-mode", "local")
    if execution_mode not in ("local", "agent"):
        raise HTTPException(
            status_code=422,
            detail="execution-mode must be 'local' or 'agent'",
        )

    # Auto-apply (#1274, #2503) — same either/or rule as PATCH. One column
    # now, so the boolean is an INPUT spelling that maps onto a mode rather
    # than a second thing to keep in step.
    if "auto-apply" in attrs and "auto-apply-mode" in attrs:
        raise HTTPException(
            status_code=422,
            detail=(
                "Set either auto-apply or auto-apply-mode, not both — "
                "auto-apply-mode supersedes the boolean"
            ),
        )
    # `validate_bool` rather than a truthiness test: `bool("false")` is True,
    # so a stringified boolean meant `always` -- the opposite of what the
    # caller asked for, with a 201 and no complaint (#1301, #2503).
    auto_apply_mode = attrs.get(
        "auto-apply-mode",
        "always"
        if (
            "auto-apply" in attrs
            and _422(workspace_settings.validate_bool, attrs["auto-apply"], "auto-apply")
        )
        else "never",
    )
    if auto_apply_mode not in run_service.AUTO_APPLY_MODES:
        raise HTTPException(
            status_code=422,
            detail="auto-apply-mode must be one of: " + ", ".join(run_service.AUTO_APPLY_MODES),
        )

    # `vcs-workflow` / `auto-merge` / `auto-merge-strategy` were dropped on
    # create (#1763) while `CreateWorkspaceRequest` in go-terrapod sends all
    # three -- so a configuration asking for `apply_then_merge` silently got
    # `merge_then_apply`, which is the governance control the workflow exists
    # to provide, absent and unreported. The workflow's own invariants are
    # enforced here too, through the same rule the PATCH path uses: create had
    # no equivalent check because it never read the field.
    vcs_workflow = (
        _422(workspace_settings.validate_vcs_workflow, attrs["vcs-workflow"])
        if "vcs-workflow" in attrs
        else "merge_then_apply"
    )
    _422(
        lambda: workspace_settings.check_apply_then_merge_allowed(
            vcs_workflow,
            has_vcs_connection=vcs_connection_id is not None,
            auto_apply=auto_apply_mode != "never",
        )
    )
    auto_merge_strategy = (
        _422(workspace_settings.validate_auto_merge_strategy, attrs["auto-merge-strategy"])
        if "auto-merge-strategy" in attrs
        else "merge"
    )

    ws = Workspace(
        name=name,
        engine=engine,
        execution_mode=execution_mode,
        vcs_workflow=vcs_workflow,
        # `bool()` COERCES, it does not check: bool("false") is True, so a
        # client that stringifies booleans enabled auto-merge against the
        # operator's explicit intent, 201 and no complaint. `validate_bool`
        # exists for this and is used forty lines below on `debug-mode`.
        auto_merge=_422(
            workspace_settings.validate_bool, attrs.get("auto-merge", False), "auto-merge"
        ),
        # Defaults OFF — see the fallback on the next line, which is what sets it
        # (GHSA-gp5w-76rw-c452). A fork PR's speculative plan executes its author's code
        # with the workspace's full credential set, and that author has no write
        # access and cannot merge — so this is the only path by which their code
        # reaches those credentials. Same-repository PRs are unaffected.
        allow_fork_pr_plans=_422(
            workspace_settings.validate_bool,
            attrs.get("allow-fork-pr-plans", False),
            "allow-fork-pr-plans",
        ),
        auto_merge_strategy=auto_merge_strategy,
        auto_apply_mode=auto_apply_mode,
        execution_backend=attrs.get("execution-backend", settings.default_execution_backend),
        engine_version=_engine_version_attr(attrs, default_engine_version(engine)),
        # The ansible-core LINE, which selects this workspace's
        # execution-environment image (#2154). Only what the CLIENT supplied is
        # policy-checked; the fallback is Terrapod's own constant rather than an
        # operator setting, so there is no pre-release default to screen -- and
        # nothing here is a version to install, because the API's own ansible is
        # baked into its image.
        ansible_version=(
            _validate_ansible_version(attrs["ansible-version"])
            if "ansible-version" in attrs
            else DEFAULT_ANSIBLE_LINE
        ),
        # An operator EE label overrides the line above when set (#2154). `""`
        # is the default and means "use the built-in image for the line", so an
        # absent key and an explicit empty string agree.
        # No field-name argument: the rule names the field in its own message,
        # and `_422` forwards every extra positional straight to the rule.
        ansible_execution_environment=_422(
            workspace_settings.validate_ansible_execution_environment,
            attrs.get("ansible-execution-environment", ""),
        ),
        # `in attrs`, not truthiness: an explicit `[]` means "declare none here"
        # and must not fall through to anything else.
        ansible_collections=(
            _validate_ansible_collections(attrs["ansible-collections"])
            if "ansible-collections" in attrs
            else []
        ),
        terragrunt_enabled=_422(
            workspace_settings.validate_bool,
            attrs.get("terragrunt-enabled", False),
            "terragrunt-enabled",
        ),
        # Unvalidated, this reached a String(50) column raw: an over-long or
        # non-string value became a DataError at commit, i.e. a 500 where the
        # rule exists to give a 422. Both other write paths already route
        # through the shared validator.
        terragrunt_version=_422(
            workspace_settings.validate_terragrunt_version,
            attrs.get("terragrunt-version") or "1.0",
        ),
        working_directory=_sanitize_working_directory(attrs.get("working-directory", "")),
        # Which operations this workspace has (#1966). Membership-tested, so
        # an explicit `false` is honoured and an absent key takes the column
        # default -- plan/apply on, configure off, which is what every existing
        # caller means by not mentioning them.
        plan_apply_enabled=(
            _422(
                workspace_settings.validate_bool, attrs["plan-apply-enabled"], "plan-apply-enabled"
            )
            if "plan-apply-enabled" in attrs
            else True
        ),
        configure_enabled=(
            _422(workspace_settings.validate_bool, attrs["configure-enabled"], "configure-enabled")
            if "configure-enabled" in attrs
            else False
        ),
        # The Helm compare/deploy pair (#2939), membership-tested and defaulting
        # off for the reason the configure above is: a new workspace deploys a
        # chart only when somebody asks it to.
        helm_enabled=(
            _422(workspace_settings.validate_bool, attrs["helm-enabled"], "helm-enabled")
            if "helm-enabled" in attrs
            else False
        ),
        # How a configure starts (#1974), membership-tested for the same reason
        # and defaulting off: a new workspace runs a playbook only when
        # somebody asks it to.
        configure_all_hosts=(
            _422(
                lambda: workspace_settings.validate_bool(
                    attrs["configure-all-hosts"],
                    "configure-all-hosts",
                )
            )
            if "configure-all-hosts" in attrs
            else False
        ),
        # Whether a configure verifies the SSH host key of the hosts it targets
        # (#2318). Defaulting TRUE, which is the existing behaviour rather than a
        # new restriction -- ansible's own default is on and the configure phase
        # forces nothing -- so a new workspace verifies and an operator opts out
        # per workspace or, more narrowly, per host.
        ssh_host_key_policy=(
            _422(
                lambda: workspace_settings.validate_ssh_host_key_policy(
                    attrs["ssh-host-key-policy"]
                )
            )
            if "ssh-host-key-policy" in attrs
            else DEFAULT_SSH_HOST_KEY_POLICY
        ),
        dynamic_inventory_enabled=(
            _422(
                lambda: workspace_settings.validate_bool(
                    attrs["dynamic-inventory-enabled"],
                    "dynamic-inventory-enabled",
                )
            )
            if "dynamic-inventory-enabled" in attrs
            else False
        ),
        inventory_scripts_enabled=(
            _422(
                lambda: workspace_settings.validate_bool(
                    attrs["inventory-scripts-enabled"],
                    "inventory-scripts-enabled",
                )
            )
            if "inventory-scripts-enabled" in attrs
            else False
        ),
        auto_configure_enabled=(
            _422(
                workspace_settings.validate_bool,
                attrs["auto-configure-enabled"],
                "auto-configure-enabled",
            )
            if "auto-configure-enabled" in attrs
            else False
        ),
        configure_after_apply=(
            _422(
                workspace_settings.validate_bool,
                attrs["configure-after-apply"],
                "configure-after-apply",
            )
            if "configure-after-apply" in attrs
            else False
        ),
        # The Ansible roots and run defaults (#1929). `config-directory` is an
        # ordinary path now, so `.get(..., "")` is right: an absent key and `""`
        # both mean the configuration version's root, which is also the column
        # default.
        config_directory=_validate_config_directory(attrs.get("config-directory", "")),
        inventory_paths=_validate_inventory_paths(attrs.get("inventory-paths")),
        default_playbook=_422(
            workspace_settings.validate_ansible_run_default,
            attrs.get("default-playbook"),
            "default-playbook",
        ),
        # The pair is reconciled rather than validated field by field (#2527):
        # a non-empty allow-list has to contain the default, and neither field
        # can answer that on its own. On create there is no stored row, so the
        # "sent" halves are the whole of the write.
        playbooks=_422(
            workspace_settings.reconcile_playbooks,
            sent_playbooks=attrs.get("playbooks"),
            stored_playbooks=[],
            sent_default=attrs.get("default-playbook"),
        ),
        hard_limit=_422(workspace_settings.validate_hard_limit, attrs.get("hard-limit")),
        default_limit=_422(
            workspace_settings.validate_ansible_run_default,
            attrs.get("default-limit"),
            "default-limit",
        ),
        # All four resource requests go through one rule (#2154). The
        # orchestrator's two were accepted unvalidated, so "half a cpu" stored
        # fine and surfaced only as the Kubernetes API server refusing the Job.
        resource_cpu=_422(
            workspace_settings.validate_resource_quantity,
            attrs.get("resource-cpu", "1"),
            "resource-cpu",
        ),
        parallelism=_validate_parallelism(attrs.get("parallelism", DEFAULT_PARALLELISM)),
        # No DEFAULT here, deliberately: absent means `None`, which means
        # "inherit `parallelism`" (#2499). Defaulting it to a number would make
        # every new workspace pin a configure concurrency nobody chose, and
        # would make the inherit unreachable.
        configure_parallelism=_validate_configure_parallelism(attrs.get("configure-parallelism")),
        # `default` and absent both store NULL, so the column has one spelling of it.
        storage_location=_validate_storage_location(attrs.get("storage-location")),
        pulumi_bind_plan=_validate_pulumi_bind_plan(attrs.get("pulumi-bind-plan", False), engine),
        resource_memory=_422(
            workspace_settings.validate_resource_quantity,
            attrs.get("resource-memory", "2Gi"),
            "resource-memory",
        ),
        # `""` is the default and means "inherit the deployment's", so an
        # absent key and an explicit empty string agree here -- unlike the
        # orchestrator's pair above, which carry a concrete literal.
        ee_resource_cpu=_422(
            workspace_settings.validate_resource_quantity,
            attrs.get("ee-resource-cpu", ""),
            "ee-resource-cpu",
        ),
        ee_resource_memory=_422(
            workspace_settings.validate_resource_quantity,
            attrs.get("ee-resource-memory", ""),
            "ee-resource-memory",
        ),
        oidc_audiences=_422(
            workspace_settings.validate_oidc_audiences, attrs.get("oidc-audiences")
        ),
        labels=validate_labels(attrs.get("labels", {})),
        owner_email=user.email,
        vcs_connection_id=vcs_connection_id,
        vcs_repo_url=attrs.get("vcs-repo-url", ""),
        vcs_branch=attrs.get("vcs-branch", ""),
        var_files=_validate_var_files(attrs.get("var-files", [])),
        trigger_prefixes=_validate_trigger_prefixes(attrs.get("trigger-prefixes", [])),
        drift_ignore_rules=_validate_drift_ignore_rules(attrs.get("drift-ignore-rules", [])),
        security_scan_enforcement=_scan_enforcement_for(
            attrs.get("security-scan-enforcement"), engine, "advisory"
        ),
        security_scan_engine=_422(
            workspace_settings.validate_scan_engine, attrs.get("security-scan-engine")
        ),
        security_scan_severity_threshold=_422(
            workspace_settings.validate_scan_severity_threshold,
            attrs.get("security-scan-severity-threshold"),
        ),
        security_scan_skip_rules=_validate_scan_skip_rules(
            attrs.get("security-scan-skip-rules", [])
        ),
        drift_detection_enabled=attrs.get(
            "drift-detection-enabled",
            True if vcs_connection_id else False,
        ),
        drift_detection_interval_seconds=_clamp_drift_interval(
            attrs.get("drift-detection-interval-seconds", 86400)
        ),
        scheduled_configure_enabled=attrs.get("scheduled-configure-enabled", False),
        # Through `_422`, or the rule's ValueError leaves the route answering
        # 500 on a typo. A validator reached only from its own unit test is the
        # gap `test_scheduled_configure_write_paths` exists to catch.
        scheduled_configure_timezone=_422(
            workspace_settings.validate_schedule_timezone,
            attrs.get("scheduled-configure-timezone"),
        ),
        scheduled_configure_cron=_422(
            workspace_settings.validate_schedule_cron,
            attrs.get("scheduled-configure-cron"),
            timezone=_422(
                workspace_settings.validate_schedule_timezone,
                attrs.get("scheduled-configure-timezone"),
            ),
        ),
        # Stamped at creation when the schedule is already on, so the first run
        # is the next OCCURRENCE rather than one fired the moment the workspace
        # exists. `is_due` measures from here.
        scheduled_configure_last_at=(
            now_utc() if attrs.get("scheduled-configure-enabled") else None
        ),
        plan_expiry_seconds=_parse_plan_expiry(attrs.get("plan-expiry-seconds")),
        # The AI plan-summary opt-in (#401) was readable, serialised, and
        # settable by PATCH — but create silently dropped it (#1763). Both
        # `CreateWorkspaceRequest` in go-terrapod and the provider's Create
        # send `ai-summary-mode`, so a configuration asking for `enabled` got a
        # workspace on `default` and no indication anything had been ignored.
        debug_mode=_422(
            workspace_settings.validate_bool, attrs.get("debug-mode", False), "debug-mode"
        ),
        ai_summary_mode=_422(
            workspace_settings.validate_ai_summary_mode, attrs.get("ai-summary-mode", "default")
        ),
        ai_policy_mode=_422(
            workspace_settings.validate_ai_policy_mode, attrs.get("ai-policy-mode", "default")
        ),
        ai_summary_context=_422(
            workspace_settings.validate_ai_summary_context, attrs.get("ai-summary-context")
        ),
        # Slack (#556). Through the validator rather than `.strip()[:128]` inline:
        # a transform here made every apply of a configured value fail, and
        # truncation stored a DIFFERENT channel (#2924). Empty inherits (#2885).
        slack_channel=_422(workspace_settings.validate_slack_channel, attrs.get("slack-channel")),
        slack_triggers=_422(
            workspace_settings.validate_slack_triggers, attrs.get("slack-triggers")
        ),
    )
    # A workspace must have at least one operation (#1966). Checked on the
    # CONSTRUCTED row rather than on `attrs`, so the defaults are included and
    # the only way to reach it is to send `false` for both deliberately.
    _422(
        workspace_settings.validate_operations,
        plan_apply=ws.plan_apply_enabled,
        configure=ws.configure_enabled,
        helm=ws.helm_enabled,
    )
    # Which run kind is the primary button (#2479). Cross-field, so it is
    # checked against the CONSTRUCTED row for the same reason as the line above:
    # the kind has to name an operation the workspace ends up declaring.
    ws.default_run_kind = _422(
        workspace_settings.validate_default_run_kind,
        attrs.get("default-run-kind", ""),
        plan_apply=ws.plan_apply_enabled,
        configure=ws.configure_enabled,
    )
    pool_set.set_workspace_pools(ws, requested_pool_ids)
    if "ansible-version" in attrs or "ansible-execution-environment" in attrs:
        # Only when the caller actually chose, and `ws.ansible_version` is NOT
        # the thing to pass: create resolves an absent key to the default line,
        # so passing it would make every ordinary workspace create -- the vast
        # majority, which name no line at all -- wait on a registry listing to
        # confirm a line Terrapod itself chose. `""` means "inheriting", which
        # is never refused.
        await _refuse_unrunnable_selection(
            db,
            ansible_version=ws.ansible_version if "ansible-version" in attrs else "",
            ee_label=ws.ansible_execution_environment,
        )
    db.add(ws)

    # GHSA-49q6-pm68-3xgw. An assignment rule selects on attributes this caller
    # just chose, so a new workspace can be shaped to match another team's
    # rule-assigned variable set and receive its secrets. Flush — not commit — so
    # the real selector can be asked about the pending row, then refuse any
    # rule-assigned set it pulls in. A new workspace starts from nothing, so every
    # match is growth.
    from terrapod.services.varset_self_join import refuse_varset_growth

    try:
        # Inside the try, not above it. A flush is where the database first sees the
        # row, so it is where a duplicate name or an unknown `vcs-connection-id`
        # surfaces — and an uncaught `IntegrityError` here is a 500 for two things the
        # caller got wrong and can fix. The commit below raised the same way before
        # this flush existed, so the 500 is not new; it is simply now in a place with
        # somewhere to catch it.
        await db.flush()
        await refuse_varset_growth(
            db,
            workspace_id=ws.id,
            before=set(),
            is_platform_admin="admin" in effective_platform_roles(user),
            actor_email=user.email,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _workspace_integrity_error(exc, name) from exc
    except Exception:
        await db.rollback()
        raise

    await db.refresh(ws)

    logger.info("Workspace created", workspace=name, owner=user.email)

    # Broadcast to the workspace-list SSE channel so any open list page
    # re-fetches and shows the new workspace without a manual reload.
    # Best-effort (the publisher swallows its own errors) — never blocks
    # or fails the create.
    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "workspace_created")

    return JSONResponse(
        content=_workspace_json(ws, cap.caps_for_level("admin"), tfe=tfe),
        status_code=201,
        headers=_tfe_headers(),
    )


#: Postgres SQLSTATEs, read off the driver exception rather than matched in the
#: message text — a constraint name in a message is not a contract and differs
#: between backends, while these codes are in the SQL standard.
_UNIQUE_VIOLATION = "23505"
_FOREIGN_KEY_VIOLATION = "23503"


def _workspace_integrity_error(exc: IntegrityError, name: str) -> HTTPException:
    """Translate a workspace write's `IntegrityError` into the status it deserves.

    Both of these are the caller's input, not a server fault, and both answered 500
    before: a duplicate name (two creates racing, or simply a name already taken) and
    an `vcs-connection-id` naming a connection that does not exist. The constraint
    name is deliberately not echoed back — it is an internal detail, and the caller
    does not need it to fix either case.
    """
    sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if sqlstate == _UNIQUE_VIOLATION:
        return HTTPException(status_code=409, detail=f"A workspace named {name!r} already exists")
    if sqlstate == _FOREIGN_KEY_VIOLATION:
        return HTTPException(
            status_code=422,
            detail=(
                "A referenced resource does not exist. Check `vcs-connection-id` and "
                "`agent-pool-id` name resources that are present."
            ),
        )
    # An integrity error that is neither is a genuine surprise, and guessing a 4xx for
    # it would hide a server-side bug behind a message blaming the caller.
    return HTTPException(status_code=500, detail="Could not save the workspace")


async def _get_workspace_by_id(
    workspace_id: str, db: AsyncSession, *, request: Request | None = None
) -> Workspace:
    """Look up a workspace by its ws-{uuid} ID, scoped to the surface that asked.

    `request` of None reads as the TFE surface, matching `load_workspace_scoped`.
    Every TFE-only handler in this module therefore keeps omitting it and keeps
    its existing behaviour; the `dual_router` handlers MUST pass it. A handler
    that forgets 404s its own native route — visibly wrong, never a leak.

    The uuid parse stays here rather than moving into the shared loader: a
    malformed id is a client error worth a clean 404, and without it the
    comparison reaches the driver as a cast failure.
    """
    import uuid as _uuid

    ws_uuid = workspace_id.removeprefix("ws-")
    try:
        _uuid.UUID(ws_uuid)
    except ValueError:
        raise HTTPException(status_code=404, detail="Workspace not found") from None
    return await load_workspace_scoped(workspace_id, db, request=request)


async def _require_ws_capability(
    workspace_id: str,
    required: str,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    request: Request | None = None,
) -> tuple[Workspace, frozenset[str]]:
    """Load workspace and check capability. Returns (workspace, capability set).

    `request` carries the surface through to `_get_workspace_by_id`; see there.
    """
    ws = await _get_workspace_by_id(workspace_id, db, request=request)
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, required):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires '{required}' capability on workspace",
        )
    return ws, caps


async def _load_state_version_scoped(
    state_version_id: str,
    db: AsyncSession,
    *,
    request: Request | None,
) -> StateVersion:
    """Load a state version by id, 404ing on the TFE surface if it belongs to
    another engine's workspace (#1911).

    This was the gap the workspace filter did not cover. `select(StateVersion)`
    names a model the engine guard did not watch, and the owning workspace was
    then loaded by primary key *from the row that query had already returned* —
    which reads as derived-and-therefore-already-scoped, and is not. So
    `GET /api/tfe/v2/workspaces/{id}` 404d a Pulumi workspace while
    `GET /api/tfe/v2/state-versions/{sv}` handed a `terraform` CLI its state.

    `request` of None reads as the TFE surface, the conservative direction, for
    the same reason as `_get_workspace_by_id`.
    """
    sv_uuid = parse_id(state_version_id, "sv-", detail="State version not found")
    scoped = request is None or is_tfe_path(request.url.path)
    result = await db.execute(
        select(StateVersion).where(
            StateVersion.id == sv_uuid,
            # One statement, so the source-introspection guard can see the
            # filter — it reads the statement a `select()` sits in.
            engine_filter(StateVersion) if scoped else True,
        )
    )
    sv = result.scalar_one_or_none()
    if sv is None:
        raise HTTPException(status_code=404, detail="State version not found")
    return sv


async def _runner_state_read_allowed(
    db: AsyncSession, user: AuthenticatedUser, producer: Workspace
) -> bool:
    """Producer-controlled allowlist check for cross-workspace state
    reads (#344).

    Only applies to runner-token principals (agent-mode runs hitting
    these CLI-contract endpoints via ``terraform_remote_state``). Grants
    iff:
    - the runner's own workspace IS the producer (self-read; harmless,
      since a workspace's own run already holds its state via the
      runner-artifact path), OR
    - the runner's workspace appears in the producer's explicit consumer
      allowlist (``workspace_remote_state_consumers``).

    Returns False for any non-runner principal (those continue to the
    existing user/API-token RBAC path, unchanged). Returns False on
    any data issue (missing run, bad uuid) — fail safe.
    """
    if user.auth_method != "runner_token" or not user.run_id:
        return False
    try:
        run_uuid = uuid.UUID(user.run_id)
    except (ValueError, TypeError):
        return False
    row = (await db.execute(select(Run.workspace_id).where(Run.id == run_uuid))).first()
    if row is None:
        return False
    consumer_ws_id = row[0]
    if consumer_ws_id == producer.id:
        return True  # self-read; runners already own their own state
    # The allowlist lookup itself lives in `services/remote_state_access.py`,
    # because Pulumi's `StackReference` now asks the same question by a different
    # route (#1880) and the two answers must not drift.
    grant_id = await consumer_grant_id(
        db, producer_workspace_id=producer.id, consumer_workspace_id=consumer_ws_id
    )
    if grant_id is None:
        return False
    logger.info(
        "Cross-workspace state read authorized via consumer allowlist",
        producer_workspace_id=str(producer.id),
        consumer_workspace_id=str(consumer_ws_id),
        run_id=user.run_id,
    )
    # Audit the cross-workspace state consumption explicitly (#344 Phase 2).
    # The request-level middleware records the HTTP call but cannot
    # express the producer↔consumer↔grant context that compliance /
    # forensics need; do it here where the resolved pair is in hand.
    # Read endpoint has no other in-flight writes, so the explicit
    # commit is safe and the audit row persists regardless of the
    # endpoint's outcome below.
    db.add(
        AuditLog(
            id=generate_uuid7(),
            actor_email=user.email or "",
            actor_type="system",
            origin="system",
            action="workspace.remote_state_read",
            resource_type="workspace",
            resource_id=f"ws-{producer.id}",
            status_code=200,
            detail=(
                f"consumer ws-{consumer_ws_id} read producer state "
                f"via grant rsc-{grant_id}; run {user.run_id}"
            ),
        )
    )
    await db.commit()
    return True


@router.get("/workspaces/{workspace_id}")
async def show_workspace_by_id(
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show a workspace by its ID.

    Mirrors the name-keyed handler's allowlist treatment so runner-token
    consumers (cross-workspace ``terraform_remote_state``) can resolve
    the producer workspace through this endpoint as well as the
    state-read endpoints further down.
    """
    ws = await _get_workspace_by_id(workspace_id, db)
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.WORKSPACE_READ):
        if await _runner_state_read_allowed(db, user, ws):
            caps = cap.caps_for_level("read")
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requires read permission on workspace",
            )

    # Load latest primary run for this workspace (excludes module-test / speculative PR runs)
    run_result = await db.execute(
        select(Run)
        .where(Run.workspace_id == ws.id, _primary_run_filter(), _engine_filter(Run))
        .order_by(Run.created_at.desc())
        .limit(1)
    )
    latest_run = run_result.scalar_one_or_none()

    return JSONResponse(
        content=_workspace_json(
            ws,
            caps,
            latest_run=latest_run,
            live_pool_ids=await _resolve_live_pools([ws]),
            tfe=True,
        ),
        headers=_tfe_headers(),
    )


@router.get("/workspaces/{workspace_id}/tag-bindings")
async def list_workspace_tag_bindings(
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List a workspace's tag bindings.

    Terraform's cloud backend probes this endpoint to decide whether the TFE
    server supports key-value workspace tags. If it 404s, terraform falls back
    to assuming only key-only tags are supported and refuses to use map-form
    `tags = { key = "value" }` cloud blocks for state operations.

    Terrapod doesn't have a separate `tag_bindings` concept — workspace labels
    (also used for label-based RBAC) double as TFE tag bindings. Each label
    key/value pair is returned as one tag-binding entry.
    """
    ws, _ = await _require_ws_capability(workspace_id, cap.WORKSPACE_READ, user, db)

    # `id` is required by JSON:API and go-tfe's jsonapi parser silently
    # drops entries that are missing it. Without an id, ListTagBindings
    # returns an empty list, terraform-cli concludes the workspace has no
    # tags, and tries to PATCH them in — which we don't support and
    # don't want to. Synthesised from {workspace-id}:{key} so the id is
    # stable per binding without requiring a separate row to track it.
    bindings = [
        {
            "id": f"{ws.id}:{k}",
            "type": "tag-bindings",
            "attributes": {
                "key": str(k),
                "value": str(v) if v is not None else "",
            },
        }
        for k, v in (ws.labels or {}).items()
    ]
    return JSONResponse(
        content={"data": bindings},
        headers=_tfe_headers(),
    )


@router.get("/workspaces/{workspace_id}/effective-tag-bindings")
async def list_workspace_effective_tag_bindings(
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List a workspace's effective tag bindings.

    On HCP Terraform / TFE this includes tags inherited from a parent project.
    Terrapod has no project hierarchy, so this is identical to the
    workspace-level bindings.
    """
    ws, _ = await _require_ws_capability(workspace_id, cap.WORKSPACE_READ, user, db)

    # See note on `id` in `list_workspace_tag_bindings` above — required by
    # JSON:API or go-tfe drops the entry on parse.
    bindings = [
        {
            "id": f"{ws.id}:{k}",
            "type": "effective-tag-bindings",
            "attributes": {
                "key": str(k),
                "value": str(v) if v is not None else "",
            },
        }
        for k, v in (ws.labels or {}).items()
    ]
    return JSONResponse(
        content={"data": bindings},
        headers=_tfe_headers(),
    )


# ── Tag-binding writes — accept-and-ignore ──────────────────────────────
#
# In the common case `workspace.tag-names` (above) covers OpenTofu's
# `workspaceTagsRequireUpdate`: if the workspace's labels already include
# the cloud-block tags, the CLI skips writing entirely. These endpoints
# only fire when the cloud-block declares a tag that the workspace
# doesn't have — and in that case Terrapod's design is operator-controlled
# labels (set through the API or the Terraform provider). Clients can't
# mutate them.
#
# So accept the request, ignore the body, return TFE-shaped success. The
# init proceeds, no mutation happens, the operator stays in charge of
# what tags exist. Subsequent runs from a misconfigured cloud block fail
# at workspace-by-tag discovery (which IS tag-filtered) when the tags
# genuinely don't exist anywhere.


@router.post("/workspaces/{workspace_id}/relationships/tags", status_code=204)
async def add_workspace_tag_names(
    workspace_id: str = Path(...),
    body: dict = Body(default={}),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Legacy POST tag-add — no-op."""
    await _require_ws_capability(workspace_id, cap.WORKSPACE_READ, user, db)
    return Response(status_code=204, headers=_tfe_headers())


@router.delete("/workspaces/{workspace_id}/relationships/tags", status_code=204)
async def remove_workspace_tag_names(
    workspace_id: str = Path(...),
    body: dict = Body(default={}),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Legacy DELETE tag-remove — no-op."""
    await _require_ws_capability(workspace_id, cap.WORKSPACE_READ, user, db)
    return Response(status_code=204, headers=_tfe_headers())


@router.patch("/workspaces/{workspace_id}")
async def patch_workspace(
    workspace_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Update a Terraform workspace's settings. Requires admin on workspace.

    The native `PATCH /api/v1/workspaces/{id}` does the same for every enabled
    engine (#1554); both go through `update_workspace`.
    """
    ws, old_caps = await _require_ws_capability(workspace_id, cap.WORKSPACE_SETTINGS, user, db)
    return await update_workspace(ws, old_caps, body, user, db, tfe=True)


async def update_workspace(
    ws: Workspace,
    old_caps: frozenset[str],
    body: dict,
    user: AuthenticatedUser,
    db: AsyncSession,
    *,
    tfe: bool,
) -> JSONResponse:
    """Apply a settings update to a workspace the caller already looked up.

    Shared by both surfaces. The lookup and the settings check stay with each
    route, so which engines a surface can reach is decided there and nowhere here.
    """
    # GHSA-49q6-pm68-3xgw. Snapshotted BEFORE any attribute moves, because an
    # assignment rule selects on the very attributes this PATCH may change, so the
    # comparison has to straddle the whole edit rather than one field of it.
    #
    # Skipped entirely when the body cannot move the answer — a description edit, a
    # notification toggle — because this costs three queries and a workspace PATCH
    # should not pay them to learn nothing. `touches_rule_selectable` fails OPEN, so
    # an attribute nobody has classified counts as touching.
    from terrapod.services.varset_self_join import (
        rule_assigned_varset_ids,
        touches_rule_selectable,
    )

    _patch_attrs = body.get("data", {}).get("attributes", {}) or {}
    _patch_rels = body.get("data", {}).get("relationships", {}) or {}
    _varsets_checked = touches_rule_selectable(_patch_attrs, _patch_rels)
    _varsets_before_patch = await rule_assigned_varset_ids(db, ws.id) if _varsets_checked else set()

    attrs = body.get("data", {}).get("attributes", {})

    # Handle workspace rename
    old_name = None
    if "name" in attrs:
        new_name = _validate_workspace_name(attrs["name"], ws.engine)
        if new_name != ws.name:
            existing = await db.execute(
                select(Workspace).where(Workspace.name == new_name, Workspace.id != ws.id)
            )
            if existing.scalar_one_or_none() is not None:
                raise HTTPException(
                    status_code=422, detail=f"Workspace '{new_name}' already exists"
                )
            old_name = ws.name
            ws.name = new_name

    # owner-email can only be changed by platform admin
    if "owner-email" in attrs:
        if "admin" not in effective_platform_roles(user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only platform admins can change workspace owner",
            )
        ws.owner_email = attrs["owner-email"]

    if "execution-mode" in attrs:
        if attrs["execution-mode"] not in ("local", "agent"):
            raise HTTPException(
                status_code=422,
                detail="execution-mode must be 'local' or 'agent'",
            )
        if attrs["execution-mode"] == "local" and ws.execution_mode != "local":
            # Vault references resolve only on the agent claim path, so a local
            # workspace would silently deliver nothing. Shared with the bulk
            # switch (workspace_bulk) so the two paths cannot diverge.
            # Counts variables arriving through a variable SET as well as the
            # workspace's own (#1463) — a set delivers them just the same, and
            # guarding only the workspace's own left the hole open.
            from terrapod.services.variable_service import count_vault_variables_reaching

            n = await count_vault_variables_reaching(db, ws.id)
            if n:
                raise HTTPException(
                    status_code=422,
                    detail=f"This workspace receives {n} OpenBao/Vault-sourced variable(s), from "
                    "its own variables or a variable set, which only resolve under agent "
                    "execution. Switching to local would leave them delivering nothing. "
                    "Remove or convert them first, or unassign the variable set.",
                )
        ws.execution_mode = attrs["execution-mode"]
    if "auto-apply" in attrs and "auto-apply-mode" in attrs:
        raise HTTPException(
            status_code=422,
            detail=(
                "Set either auto-apply or auto-apply-mode, not both — "
                "auto-apply-mode supersedes the boolean"
            ),
        )
    if "auto-apply" in attrs:
        # Still ACCEPTED, and no longer stored (#2503). `go-tfe` and anything
        # written against the compatibility surface send the boolean, and it
        # has only ever meant one of two modes — so it maps onto one here
        # rather than being refused, which would break those clients for a
        # change that is ours and not theirs.
        #
        # Type-checked rather than coerced, because `bool("false")` is True.
        # This path used to write the raw value into a Boolean column too, so a
        # stringified boolean failed loudly; with the column gone it would
        # SILENTLY mean `always`, which is the opposite of what was asked.
        ws.auto_apply_mode = (
            "always"
            if _422(workspace_settings.validate_bool, attrs["auto-apply"], "auto-apply")
            else "never"
        )
    if "auto-apply-mode" in attrs:
        mode = attrs["auto-apply-mode"]
        if mode not in run_service.AUTO_APPLY_MODES:
            raise HTTPException(
                status_code=422,
                detail=(
                    "auto-apply-mode must be one of: " + ", ".join(run_service.AUTO_APPLY_MODES)
                ),
            )
        ws.auto_apply_mode = mode

    # VCS workflow + auto-merge (#282). We only validate when the relevant
    # fields are actually being touched in this PATCH — unrelated updates
    # (drift, pool assignment, labels) must not pay the cross-validation
    # tax or fail it.
    if "vcs-workflow" in attrs:
        new_workflow = _422(workspace_settings.validate_vcs_workflow, attrs["vcs-workflow"])
        # Flipping vcs_workflow while PR runs are in-flight is rejected
        # (Q4 in #282): the operator must explicitly cancel/discard them
        # first.
        if new_workflow != ws.vcs_workflow:
            active = await db.execute(
                select(Run.id).where(
                    Run.workspace_id == ws.id,
                    Run.vcs_pull_request_number.isnot(None),
                    Run.status.in_(("pending", "queued", "planning", "planned", "applying")),
                )
            )
            active_ids = [str(r[0]) for r in active.all()]
            if active_ids:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Cannot change vcs-workflow while {len(active_ids)} PR run(s) "
                        "are in flight. Cancel or discard them first."
                    ),
                )
        ws.vcs_workflow = new_workflow

    # Cross-field invariants for apply_then_merge mode — checked against
    # the post-update state so the user can flip vcs_workflow and
    # auto-apply in one PATCH.
    pending_workflow = ws.vcs_workflow
    # Read the post-update value: a PATCH may have set it via either
    # attribute, and both paths have already landed on `ws` above.
    #
    # The trigger set below must therefore name BOTH attributes too.
    # `auto-apply` and `auto-apply-mode` both write `ws.auto_apply_mode` (see
    # the pair of writes above), so omitting the mode from the trigger let a
    # mode-only PATCH turn auto-apply on for an apply_then_merge workspace
    # while skipping this block entirely — reaching by curl exactly the
    # state the boolean attribute is refused for. Any future attribute
    # that writes `auto_apply_mode` belongs in this list.
    pending_auto_apply = run_service.resolve_auto_apply_mode(ws) != "never"
    if pending_workflow == "apply_then_merge" and (
        "vcs-workflow" in attrs or "auto-apply" in attrs or "auto-apply-mode" in attrs
    ):
        _422(
            lambda: workspace_settings.check_apply_then_merge_allowed(
                pending_workflow,
                has_vcs_connection=ws.vcs_connection_id is not None,
                auto_apply=pending_auto_apply,
            )
        )

    if "allow-fork-pr-plans" in attrs:
        ws.allow_fork_pr_plans = _422(
            workspace_settings.validate_bool,
            attrs["allow-fork-pr-plans"],
            "allow-fork-pr-plans",
        )
    if "auto-merge" in attrs:
        ws.auto_merge = _422(workspace_settings.validate_bool, attrs["auto-merge"], "auto-merge")
    if "auto-merge-strategy" in attrs:
        ws.auto_merge_strategy = _422(
            workspace_settings.validate_auto_merge_strategy, attrs["auto-merge-strategy"]
        )

    if "execution-backend" in attrs:
        backend = attrs["execution-backend"]
        if backend not in ("terraform", "tofu"):
            raise HTTPException(
                status_code=422,
                detail="execution-backend must be 'terraform' or 'tofu'",
            )
        ws.execution_backend = backend
    if "engine-version" in attrs or "terraform-version" in attrs:
        ws.engine_version = _engine_version_attr(attrs, ws.engine_version)
    if "ansible-version" in attrs:
        ws.ansible_version = _validate_ansible_version(attrs["ansible-version"])
    if "ansible-execution-environment" in attrs:
        ws.ansible_execution_environment = _422(
            workspace_settings.validate_ansible_execution_environment,
            attrs["ansible-execution-environment"],
        )
    if "ansible-collections" in attrs:
        ws.ansible_collections = _validate_ansible_collections(attrs["ansible-collections"])
    if "slack-channel" in attrs:
        # Empty does NOT silence the workspace any more -- it opts into
        # `slack.default_channel` (#2885). `slack-enabled` is silence.
        ws.slack_channel = _422(workspace_settings.validate_slack_channel, attrs["slack-channel"])
    if "slack-triggers" in attrs:
        ws.slack_triggers = _422(
            workspace_settings.validate_slack_triggers, attrs["slack-triggers"]
        )
    if "slack-enabled" in attrs:
        ws.slack_enabled = _422(
            workspace_settings.validate_bool, attrs["slack-enabled"], "slack-enabled"
        )
    if "terragrunt-enabled" in attrs:
        ws.terragrunt_enabled = _422(
            workspace_settings.validate_bool, attrs["terragrunt-enabled"], "terragrunt-enabled"
        )
    if "terragrunt-version" in attrs:
        # Partial version (e.g. "1.0"), resolved via the binary cache like
        # terraform-version. Empty falls back to the "1.0" default.
        ws.terragrunt_version = _422(
            workspace_settings.validate_terragrunt_version,
            attrs["terragrunt-version"] or "1.0",
        )
    if "working-directory" in attrs:
        ws.working_directory = _sanitize_working_directory(attrs["working-directory"])
    # Which operations this workspace has (#1966). The both-false invariant is
    # checked against the RESULT of the merge, further down, not here -- a
    # caller may legitimately send only one of the two.
    if "plan-apply-enabled" in attrs:
        ws.plan_apply_enabled = _422(
            workspace_settings.validate_bool, attrs["plan-apply-enabled"], "plan-apply-enabled"
        )
    if "configure-enabled" in attrs:
        ws.configure_enabled = _422(
            workspace_settings.validate_bool, attrs["configure-enabled"], "configure-enabled"
        )
    if "helm-enabled" in attrs:
        ws.helm_enabled = _422(
            workspace_settings.validate_bool, attrs["helm-enabled"], "helm-enabled"
        )
    # How a configure starts (#1974). No cross-field invariant of their own: a
    # trigger set on a workspace with no configure operation is inert rather
    # than incoherent, and `create_run` refuses the run it would imply -- so
    # refusing the combination here would stop an operator declaring the
    # trigger and the operation in either order.
    if "configure-all-hosts" in attrs:
        ws.configure_all_hosts = _422(
            lambda: workspace_settings.validate_bool(
                attrs["configure-all-hosts"],
                "configure-all-hosts",
            )
        )
    # Whether a configure verifies the SSH host key of the hosts it targets
    # (#2318). No cross-field invariant: relaxing it on a workspace with no
    # configure operation is inert rather than incoherent.
    if "ssh-host-key-policy" in attrs:
        ws.ssh_host_key_policy = _422(
            lambda: workspace_settings.validate_ssh_host_key_policy(attrs["ssh-host-key-policy"])
        )
    if "dynamic-inventory-enabled" in attrs:
        ws.dynamic_inventory_enabled = _422(
            lambda: workspace_settings.validate_bool(
                attrs["dynamic-inventory-enabled"],
                "dynamic-inventory-enabled",
            )
        )
    if "inventory-scripts-enabled" in attrs:
        ws.inventory_scripts_enabled = _422(
            lambda: workspace_settings.validate_bool(
                attrs["inventory-scripts-enabled"],
                "inventory-scripts-enabled",
            )
        )
    if "auto-configure-enabled" in attrs:
        # Through the producer, never a bare assignment: turning the trigger off
        # must also forget the baseline, or a later re-enable fires a fleet-wide
        # configure instead of adopting. See set_auto_configure_enabled.
        workspace_settings.set_auto_configure_enabled(
            ws,
            _422(
                workspace_settings.validate_bool,
                attrs["auto-configure-enabled"],
                "auto-configure-enabled",
            ),
        )
    if "configure-after-apply" in attrs:
        ws.configure_after_apply = _422(
            workspace_settings.validate_bool,
            attrs["configure-after-apply"],
            "configure-after-apply",
        )
    # On the MERGED row, which is why it sits here rather than inside either
    # branch above: turning plan/apply off is legitimate on a workspace that
    # already has configure on, and the only state to refuse is the one where
    # neither survives the write (#1966).
    _422(
        workspace_settings.validate_operations,
        plan_apply=ws.plan_apply_enabled,
        configure=ws.configure_enabled,
        helm=ws.helm_enabled,
    )
    # And on the merged row too (#2479), which is the half a per-field check
    # cannot do: turning an operation OFF can invalidate a preference set
    # earlier, and the caller may be sending only the flag. So it is
    # re-validated whenever either side of the pair moves, and the stored
    # preference is the input when the caller sent none.
    if "default-run-kind" in attrs or "plan-apply-enabled" in attrs or "configure-enabled" in attrs:
        # `reconcile_` rather than `validate_`: a caller that NAMED a conflicting
        # value is still refused, while one that only moved a flag has its
        # orphaned preference dropped. A client two minors behind has no
        # `default-run-kind` field to clear, so refusing it wedged every later
        # apply -- and that skew direction is supported.
        ws.default_run_kind = _422(
            workspace_settings.reconcile_default_run_kind,
            sent=attrs["default-run-kind"] if "default-run-kind" in attrs else None,
            stored=ws.default_run_kind,
            plan_apply=ws.plan_apply_enabled,
            configure=ws.configure_enabled,
        )
    # The Ansible roots and run defaults (#1929). `config-directory` is an
    # ordinary repo-relative path, `""` meaning the configuration version's
    # root; it no longer has a null state to clear (#1966).
    if "config-directory" in attrs:
        ws.config_directory = _validate_config_directory(attrs["config-directory"])
    if "inventory-paths" in attrs:
        ws.inventory_paths = _validate_inventory_paths(attrs["inventory-paths"])
    if "default-playbook" in attrs:
        ws.default_playbook = _422(
            workspace_settings.validate_ansible_run_default,
            attrs["default-playbook"],
            "default-playbook",
        )
    # AFTER `default-playbook`, deliberately: the pair is reconciled against the
    # value this write RESULTS in, so a caller setting both in one payload is
    # judged on what they asked for rather than on what was there before
    # (#2527). A caller that touched neither is not re-validated at all -- the
    # `reconcile_default_run_kind` lesson, where re-checking a stored value
    # wedged a client whose schema predated the field.
    if "playbooks" in attrs or "default-playbook" in attrs:
        ws.playbooks = _422(
            workspace_settings.reconcile_playbooks,
            sent_playbooks=attrs["playbooks"] if "playbooks" in attrs else None,
            stored_playbooks=ws.playbooks,
            sent_default=ws.default_playbook,
        )
    if "hard-limit" in attrs:
        ws.hard_limit = _422(workspace_settings.validate_hard_limit, attrs["hard-limit"])
    if "default-limit" in attrs:
        ws.default_limit = _422(
            workspace_settings.validate_ansible_run_default,
            attrs["default-limit"],
            "default-limit",
        )
    if "parallelism" in attrs:
        ws.parallelism = _validate_parallelism(attrs["parallelism"])
    # `in attrs`, not truthiness: an explicit `null` is how a caller RESETS this
    # to inheriting, and `if attrs.get(...)` would silently ignore it -- the
    # #2010 shape, where an empty value is a value rather than an absence.
    if "configure-parallelism" in attrs:
        ws.configure_parallelism = _validate_configure_parallelism(attrs["configure-parallelism"])
    # Compared before it is validated, so a workspace whose location has since
    # left the config can still be re-sent unchanged.
    if "storage-location" in attrs:
        sent = attrs["storage-location"]
        if sent in (None, DEFAULT_STORAGE_LOCATION):
            sent = None
        if sent != ws.storage_location:
            raise HTTPException(
                status_code=422,
                detail="storage-location cannot be changed after the workspace is created",
            )
    if "pulumi-bind-plan" in attrs:
        ws.pulumi_bind_plan = _validate_pulumi_bind_plan(attrs["pulumi-bind-plan"], ws.engine)
    for key, column in (
        ("resource-cpu", "resource_cpu"),
        ("resource-memory", "resource_memory"),
        ("ee-resource-cpu", "ee_resource_cpu"),
        ("ee-resource-memory", "ee_resource_memory"),
    ):
        if key in attrs:
            setattr(
                ws,
                column,
                _422(workspace_settings.validate_resource_quantity, attrs[key], key),
            )
    if "ansible-version" in attrs or "ansible-execution-environment" in attrs:
        # Only what the caller sent, per #316: re-validating a stored line would
        # trap a row written before its EE was published -- editable only by the
        # route that refuses it. So an unsupplied line passes `""`, which means
        # "inheriting" and is never refused.
        #
        # The LABEL is taken from the merged state either way, because the label
        # decides whether the line selects anything at all: with one set, an
        # unpublished line alongside it is irrelevant and must not be refused.
        await _refuse_unrunnable_selection(
            db,
            ansible_version=ws.ansible_version if "ansible-version" in attrs else "",
            ee_label=ws.ansible_execution_environment,
        )
    if "oidc-audiences" in attrs:
        ws.oidc_audiences = _422(
            workspace_settings.validate_oidc_audiences, attrs["oidc-audiences"]
        )
    if "labels" in attrs:
        # Validate up-front (size limits + reserved-key check). Raises 422
        # before any self-lockout logic so the error path stays simple and
        # the user gets a clear message naming the offending key.
        new_labels = validate_labels(attrs["labels"])
        # Self-lockout check: warn if label change would reduce user's access
        # Platform admins and owners are immune (their access doesn't depend on labels)
        if (
            new_labels != (ws.labels or {})
            and not attrs.get("force")
            and "admin" not in effective_platform_roles(user)
            and ws.owner_email != user.email
        ):
            old_labels = ws.labels
            ws.labels = new_labels
            new_caps = await resolve_workspace_capabilities_for(db, user, ws)
            ws.labels = old_labels  # revert before deciding
            # Capability sets are a partial order — a "reduction" is any
            # capability the caller currently holds that the edit would
            # remove (set difference), not a drop in a total-order level.
            removed = old_caps - new_caps
            if removed:
                return JSONResponse(
                    status_code=409,
                    content={
                        "errors": [
                            {
                                "status": "409",
                                "title": "Label change would reduce your access",
                                "detail": (
                                    "This label change would remove capabilities you "
                                    "currently hold on this workspace "
                                    f"({', '.join(sorted(removed))}). "
                                    'Re-submit with "force": true to confirm.'
                                ),
                            }
                        ]
                    },
                )
        ws.labels = new_labels
    if "vcs-repo-url" in attrs:
        ws.vcs_repo_url = attrs["vcs-repo-url"]
    if "vcs-branch" in attrs:
        ws.vcs_branch = attrs["vcs-branch"]
    if "var-files" in attrs:
        ws.var_files = _validate_var_files(attrs["var-files"])
    if "trigger-prefixes" in attrs:
        ws.trigger_prefixes = _validate_trigger_prefixes(attrs["trigger-prefixes"])
    if "drift-ignore-rules" in attrs:
        ws.drift_ignore_rules = _validate_drift_ignore_rules(attrs["drift-ignore-rules"])
    # Agent pool set (#1085). Either attribute replaces the whole set; a PATCH
    # that mentions neither leaves it untouched. `pool:assign` is enforced on
    # every pool by the shared resolver.
    resolved_pools = await _resolve_pool_set_attrs(attrs, db, user)
    if resolved_pools is not _POOL_SET_UNSET:
        previous = pool_set.workspace_pool_ids(ws)
        pool_set.set_workspace_pools(ws, resolved_pools)  # type: ignore[arg-type]
        dropped = [p for p in previous if p not in pool_set.workspace_pool_ids(ws)]
        if dropped and "agent-pool-ids" not in attrs:
            # A singular write replaced a multi-pool set. That is the documented
            # semantic, but it is also how an un-upgraded client silently drops
            # a pool it cannot see — so leave a trail.
            logger.info(
                "Workspace pool set replaced by a singular agent-pool-id write",
                workspace_id=str(ws.id),
                dropped_pool_ids=[str(p) for p in dropped],
                actor=user.email,
            )
    # Scheduled configure (#2538). The zone is resolved FIRST, because the cron
    # rule's minimum-interval probe is anchored in it -- and `in attrs` rather
    # than truthiness throughout, so sending "" clears a schedule and omitting
    # the key leaves it alone (#316).
    if "scheduled-configure-timezone" in attrs:
        ws.scheduled_configure_timezone = _422(
            workspace_settings.validate_schedule_timezone,
            attrs["scheduled-configure-timezone"],
        )
    if "scheduled-configure-cron" in attrs:
        ws.scheduled_configure_cron = _422(
            workspace_settings.validate_schedule_cron,
            attrs["scheduled-configure-cron"],
            timezone=ws.scheduled_configure_timezone,
        )
    if "scheduled-configure-enabled" in attrs:
        # Not a plain assignment: turning it ON stamps the baseline, or the next
        # occurrence is computed from `created_at` and the workspace is due on
        # the spot. See workspace_settings.set_scheduled_configure_enabled --
        # shared with the bulk update, which reaches a hundred workspaces at a
        # time and had the plain assignment.
        workspace_settings.set_scheduled_configure_enabled(ws, attrs["scheduled-configure-enabled"])
    if "drift-detection-enabled" in attrs:
        ws.drift_detection_enabled = attrs["drift-detection-enabled"]
        # Reset drift status when disabling drift detection
        if not ws.drift_detection_enabled:
            ws.drift_status = ""
            ws.drift_last_checked_at = None
    if "drift-detection-interval-seconds" in attrs:
        ws.drift_detection_interval_seconds = _clamp_drift_interval(
            attrs["drift-detection-interval-seconds"]
        )
    # Security scanning (#1036)
    if "security-scan-enforcement" in attrs:
        ws.security_scan_enforcement = _scan_enforcement_for(
            attrs["security-scan-enforcement"], ws.engine, "advisory"
        )
    if "security-scan-engine" in attrs:
        ws.security_scan_engine = _422(
            workspace_settings.validate_scan_engine, attrs["security-scan-engine"]
        )
    if "security-scan-severity-threshold" in attrs:
        ws.security_scan_severity_threshold = _422(
            workspace_settings.validate_scan_severity_threshold,
            attrs["security-scan-severity-threshold"],
        )
    if "security-scan-skip-rules" in attrs:
        ws.security_scan_skip_rules = _validate_scan_skip_rules(attrs["security-scan-skip-rules"])
    if "plan-expiry-seconds" in attrs:
        ws.plan_expiry_seconds = _parse_plan_expiry(attrs["plan-expiry-seconds"])

    # AI plan summary opt-in (#401).
    if "debug-mode" in attrs:
        ws.debug_mode = _422(workspace_settings.validate_bool, attrs["debug-mode"], "debug-mode")
    if "ai-summary-mode" in attrs:
        ws.ai_summary_mode = _422(
            workspace_settings.validate_ai_summary_mode, attrs["ai-summary-mode"]
        )
    if "ai-policy-mode" in attrs:
        ws.ai_policy_mode = _422(
            workspace_settings.validate_ai_policy_mode, attrs["ai-policy-mode"]
        )
    if "ai-summary-context" in attrs:
        ws.ai_summary_context = _422(
            workspace_settings.validate_ai_summary_context, attrs["ai-summary-context"]
        )

    # VCS connection. Accepted as an attribute as well as a relationship,
    # because create takes the attribute (`vcs-connection-id`) and update took
    # only the relationship — so the obvious PATCH, mirroring the create body
    # that worked, was accepted with a 200 and silently ignored. Silently
    # dropping a recognised field is worse than rejecting it: the caller has no
    # Captured before either spelling is applied, so the gate below fires only on a
    # CHANGE. A PATCH that leaves the connection alone must not start failing for
    # someone who legitimately administers the workspace today.
    _conn_before_patch = ws.vcs_connection_id

    # way to tell it did nothing. The relationship stays canonical and wins
    # when both are present.
    if "vcs-connection-id" in attrs:
        import uuid as _uuid

        raw_conn_id = attrs["vcs-connection-id"]
        if raw_conn_id in (None, ""):
            ws.vcs_connection_id = None
        else:
            try:
                ws.vcs_connection_id = _uuid.UUID(str(raw_conn_id).removeprefix("vcs-"))
            except ValueError:
                raise HTTPException(
                    status_code=422, detail=f"Invalid vcs-connection-id: {raw_conn_id}"
                ) from None
            if "drift-detection-enabled" not in attrs:
                ws.drift_detection_enabled = True

    # VCS connection relationship
    relationships = body.get("data", {}).get("relationships", {})
    if "vcs-connection" in relationships:
        vcs_conn_data = relationships["vcs-connection"].get("data")
        if vcs_conn_data is None:
            # Explicit null = disconnect VCS
            ws.vcs_connection_id = None
        else:
            import uuid as _uuid

            vcs_id = vcs_conn_data.get("id", "")
            ws.vcs_connection_id = (
                parse_id(vcs_id, "vcs-", detail="VCS connection not found") if vcs_id else None
            )
            # Auto-enable drift detection when VCS is connected (unless explicitly set in this request)
            if "drift-detection-enabled" not in attrs and ws.vcs_connection_id:
                ws.drift_detection_enabled = True

    # The same gate as create (GHSA-v8g7-pqrj-8mcm), after both spellings have been
    # applied — PATCH accepts the attribute and the relationship, and the
    # relationship wins, so checking one would leave the other open.
    if ws.vcs_connection_id is not None and ws.vcs_connection_id != _conn_before_patch:
        from terrapod.services.vcs_connection_rbac import (
            may_reference_connection,
            refusal_detail,
        )

        if not await may_reference_connection(
            db,
            conn_id=ws.vcs_connection_id,
            actor_email=user.email,
            is_platform_admin="admin" in effective_platform_roles(user),
            actor_roles=sorted(label_reach_roles(user)),
        ):
            raise HTTPException(status_code=403, detail=refusal_detail(ws.vcs_connection_id))

    # Re-checked on every PATCH that leaves a connection attached, not only when the
    # connection itself changes: the repo URL is separately settable, so an entitled
    # owner could otherwise repoint an allowlisted connection at anything its
    # credential can read without the connection gate ever firing.
    if ws.vcs_connection_id is not None:
        await _enforce_repository_allowlist(
            db, conn_id=ws.vcs_connection_id, repo_url=ws.vcs_repo_url or ""
        )

    # GHSA-49q6-pm68-3xgw, the edit path. `_varsets_before_patch` was taken before
    # any attribute moved; growing the set of rule-assigned variable sets reaching
    # this workspace is the escalation, shrinking it is a de-escalation and allowed.
    from terrapod.services.varset_self_join import refuse_varset_growth

    if _varsets_checked:
        try:
            # Inside the try for the same reason as the create path: a rename can
            # collide and an `IntegrityError` escaping here is a 500 for a 409.
            await db.flush()
            await refuse_varset_growth(
                db,
                workspace_id=ws.id,
                before=_varsets_before_patch,
                is_platform_admin="admin" in effective_platform_roles(user),
                actor_email=user.email,
            )
        except IntegrityError as exc:
            await db.rollback()
            raise _workspace_integrity_error(exc, ws.name) from exc
        except Exception:
            await db.rollback()
            raise

    await db.commit()
    await db.refresh(ws)

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "workspace_updated")

    # Update state index on rename
    if old_name is not None:
        from terrapod.services import state_index_service

        await state_index_service.remove_workspace(old_name)
        latest_sv_result = await db.execute(
            select(StateVersion)
            .where(StateVersion.workspace_id == ws.id)
            .order_by(StateVersion.serial.desc())
            .limit(1)
        )
        sv = latest_sv_result.scalar_one_or_none()
        if sv:
            await state_index_service.record_latest_state(
                workspace_name=ws.name,
                workspace_id=ws.id,
                state_version_id=sv.id,
                serial=sv.serial,
            )
        logger.info("Workspace renamed", old_name=old_name, new_name=ws.name)

    return JSONResponse(
        content=_workspace_json(
            ws,
            old_caps,
            latest_run=await _latest_run_for(ws, db, scoped=tfe),
            live_pool_ids=await _resolve_live_pools([ws]),
            tfe=tfe,
        ),
        headers=_tfe_headers(),
    )


async def delete_workspace(
    ws: Workspace,
    user: AuthenticatedUser,
    db: AsyncSession,
) -> Response:
    """Delete a workspace and all associated resources.

    The caller resolves the workspace and checks the capability; this is the
    shared half. The route is the native `DELETE /api/v1/workspaces/{id}` in
    `workspace_extensions`, which serves every enabled engine (#1574) -- there
    is deliberately no TFE-surface delete, because a `terraform` CLI never
    deletes a workspace.

    Catalog-managed workspaces are exempt: deleting one here would silently
    orphan its provisioned infrastructure. Tear a catalog instance down via the
    catalog surface instead -- ``POST /catalog-instances/{id}/destroy`` to reclaim
    the infrastructure (the recommended path), or the explicit, discouraged
    ``DELETE /catalog-instances/{id}?orphan=true`` to abandon it.
    """
    if ws.catalog_item_id is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "This is a catalog-managed workspace; deleting it here would orphan its "
                "infrastructure. Use the catalog: destroy the instance to reclaim its "
                "infrastructure, or explicitly orphan it (discouraged)."
            ),
        )
    # Marker, delete and index cleanup, shared with `pulumi stack rm` (#1564).
    from terrapod.services import deleted_workspace_service as dws

    await dws.delete_workspace(db, ws, deleted_by=user.email)
    return Response(status_code=204)


# ── State Versions ───────────────────────────────────────────────────────────


@dual_router.get("/workspaces/{workspace_id}/state-versions")
async def list_state_versions(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List all state versions for a workspace, ordered by serial DESC."""
    ws, _ = await _require_ws_capability(
        workspace_id, cap.STATE_READ_METADATA, user, db, request=request
    )

    result = await db.execute(
        select(StateVersion)
        .where(StateVersion.workspace_id == ws.id)
        .order_by(StateVersion.serial.desc())
    )
    state_versions = result.scalars().all()

    # Optional JSON:API pagination (see pagination.paginate): page[size]>=1 →
    # that page; page[size]=0 or absent → full list. go-tfe paginates this
    # endpoint, so meta is always emitted.
    items = [_state_version_json(sv, request)["data"] for sv in state_versions]
    page_items, meta = paginate(items, request)

    return JSONResponse(
        content={"data": page_items, "meta": meta},
        headers=_tfe_headers(),
    )


@dual_router.get("/workspaces/{workspace_id}/current-state-version")
async def current_state_version(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Get the current (latest) state version for a workspace.

    Runner-token principals (agent-mode runs reading another workspace
    via ``terraform_remote_state``) are authorized by the producer's
    explicit consumer allowlist (#344) when they are not the workspace
    owner. All other principals continue through the standard
    workspace RBAC path.
    """
    ws = await _get_workspace_by_id(workspace_id, db, request=request)
    if not await _runner_state_read_allowed(db, user, ws):
        caps = await resolve_workspace_capabilities_for(db, user, ws)
        if not has_capability(caps, cap.STATE_READ_METADATA):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requires read permission on workspace",
            )

    result = await db.execute(
        select(StateVersion)
        .where(StateVersion.workspace_id == ws.id)
        .order_by(StateVersion.serial.desc())
        .limit(1)
    )
    sv = result.scalar_one_or_none()
    if sv is None:
        raise HTTPException(status_code=404, detail="No state versions found")

    return JSONResponse(content=_state_version_json(sv, request), headers=_tfe_headers())


#: A state-version output's id is SYNTHESISED, because no row exists -- outputs
#: are re-derived from the state blob on every read. `list_workspace_tag_bindings`
#: is the precedent for synthesising one at all (go-tfe's parser silently DROPS
#: an entry with no id, which here would make `tofu output` conclude a workspace
#: has none), and this is a genuine extension of it: a tag-binding id is only
#: ever emitted, while this one has to round-trip through the read below. So it
#: carries both halves of what identifies an output.
_OUTPUT_ID_SEPARATOR = ":"

#: go-tfe refuses an id containing a slash or whitespace client-side
#: (`validStringID`), so a name that would break there must not be emitted as
#: part of one. Terraform identifiers never do; a hand-crafted request might.
_VALID_OUTPUT_NAME = re.compile(r"^[^/\s]+$")


def _output_id(state_version_id: uuid.UUID, name: str) -> str:
    return f"wsout-{state_version_id}{_OUTPUT_ID_SEPARATOR}{name}"


def _parse_output_id(output_id: str) -> tuple[str, str]:
    """Split a synthesised output id back into its state version and name.

    404 on anything malformed rather than 422: the id is a path segment, and a
    caller holding a bad one is asking for something that does not exist.
    """
    detail = "State version output not found"
    raw = strip_id_prefix(output_id, "wsout-")
    sv_part, sep, name = raw.partition(_OUTPUT_ID_SEPARATOR)
    if not sep or not name or not _VALID_OUTPUT_NAME.match(name):
        raise HTTPException(status_code=404, detail=detail)
    # Through `parse_id` rather than `uuid.UUID` directly: a bare call on
    # request input is what `test_id_prefix_tolerance` forbids, because it
    # raises ValueError and answers 500.
    parse_id(sv_part, detail=detail)
    return sv_part, name


def _output_json(sv_id: uuid.UUID, out, *, reveal: bool) -> dict:
    """One `state-version-outputs` resource.

    `value` is OMITTED for a sensitive output on the collection rather than
    replaced with a mask string: go-tfe types it `any`, so a placeholder would
    be indistinguishable from the real value to a client, and the CLI reads a
    sensitive value through the per-output route anyway.
    """
    attrs: dict = {
        "name": out.name,
        "sensitive": out.sensitive,
        "type": out.type,
        "detailed-type": out.detailed_type,
    }
    if reveal or not out.sensitive:
        attrs["value"] = out.value
    return {"id": _output_id(sv_id, out.name), "type": "state-version-outputs", "attributes": attrs}


async def _typed_outputs_of(sv) -> list:
    from terrapod.services.state_graph_service import (
        load_state_document,
        typed_terraform_outputs,
    )

    document = await load_state_document(sv)
    return typed_terraform_outputs(document) if document else []


@router.get("/workspaces/{workspace_id}/current-state-version-outputs")
async def current_state_version_outputs(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The current state version's root outputs (#2376).

    `tofu output` / `terraform output` reads this first and cannot work without
    it: `GetRootOutputValues` has no fallback on error, so until this existed
    the command failed outright with `could not read state version outputs`.

    Gated on `state:read-metadata`, the READ tier, NOT on `state:read` -- and
    that is the difference between a working command and a 403 for every
    read-tier user, because `state:read` sits in the plan tier. A sensitive
    value is withheld here and served by the per-output route on `state:read`,
    which is TFE's own split and is also what the CLI does: it fetches a
    sensitive value only through that route. So a read-tier user gets their
    outputs, and meets a refusal only on one that is actually secret.

    The runner path mirrors `current_state_version` (#344): a run already
    permitted to read a producer's whole state may certainly read its outputs,
    and refusing here while the adjacent route allows it would be inconsistent
    in the strict direction with nothing to explain it.

    TFE-only, not dual-mounted: this document carries a cty `detailed-type`, and
    a Pulumi stack's outputs have no type to put in one. The native
    `/api/v1/workspaces/{id}/state-outputs` already serves every engine, so no
    door is missing -- the same reasoning that keeps the state-version WRITES
    on this surface alone.
    """
    ws = await _get_workspace_by_id(workspace_id, db, request=request)
    if not await _runner_state_read_allowed(db, user, ws):
        caps = await resolve_workspace_capabilities_for(db, user, ws)
        if not has_capability(caps, cap.STATE_READ_METADATA):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requires read permission on workspace",
            )

    result = await db.execute(
        select(StateVersion)
        .where(StateVersion.workspace_id == ws.id)
        .order_by(StateVersion.serial.desc())
        .limit(1)
    )
    sv = result.scalar_one_or_none()
    if sv is None:
        raise HTTPException(status_code=404, detail="No state versions found")

    items = [_output_json(sv.id, o, reveal=False) for o in await _typed_outputs_of(sv)]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta}, headers=_tfe_headers())


@router.get("/state-version-outputs/{output_id}")
async def show_state_version_output(
    request: Request,
    output_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """One root output, WITH its value, sensitive ones included (#2376).

    Gated on `state:read` -- the plan tier -- because this is the one route
    that reveals a sensitive output, and that is state-grade data. The
    reasoning is `plan_json_output`'s (GHSA-gwwq-5v7q-h3f4): serving it a tier
    below raw state download would hand a read-tier user exactly what the
    `state:read` gate exists to withhold. Masking here instead was the
    alternative and it breaks the command: the CLI fetches a sensitive value
    only through this route, so a mask is simply a wrong answer.

    No runner path, deliberately, unlike the collection: `terraform_remote_state`
    reads whole state through its own route and has no reason to come here, so
    there is no case to widen for.
    """
    sv_part, name = _parse_output_id(output_id)
    sv = await _load_state_version_scoped(sv_part, db, request=request)

    ws = await db.get(Workspace, sv.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="State version output not found")
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.STATE_READ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires '{cap.STATE_READ}' capability on workspace",
        )

    for out in await _typed_outputs_of(sv):
        if out.name == name:
            return JSONResponse(
                content={"data": _output_json(sv.id, out, reveal=True)}, headers=_tfe_headers()
            )
    raise HTTPException(status_code=404, detail="State version output not found")


@dual_router.get("/state-versions/{state_version_id}/download")
async def download_state(
    request: Request,
    state_version_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the raw state JSON for a state version. Requires plan permission."""
    sv = await _load_state_version_scoped(state_version_id, db, request=request)

    # Raw state may contain secrets. Authorization paths:
    # * Runner-token principals (agent-mode runs hitting this endpoint
    #   via `terraform_remote_state`) — producer-controlled consumer
    #   allowlist (#344); a self-read or an explicit allowlist entry
    #   grants. No fallback to user RBAC for runner tokens (they hold
    #   only `everyone` and would 403 anyway).
    # * Everything else — existing per-user `plan` permission.
    ws = await db.get(Workspace, sv.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if not await _runner_state_read_allowed(db, user, ws):
        caps = await resolve_workspace_capabilities_for(db, user, ws)
        if not has_capability(caps, cap.STATE_READ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requires plan permission on workspace",
            )

    storage = get_storage()
    key = state_key(str(sv.workspace_id), str(sv.id))
    try:
        data = await storage.get(key)
    except Exception:
        raise HTTPException(status_code=404, detail="State data not yet uploaded") from None

    # Decrypt if app-layer state encryption was on when this version was written
    # (#635). Legacy/plaintext blobs pass straight through.
    from terrapod.crypto.state import decrypt_state_bytes

    data = await decrypt_state_bytes(data)

    return Response(content=data, media_type="application/json")


def _request_base_url(request: Request | None) -> str:
    """Reconstruct the URL the *client* used to reach the API, so the
    hosted-state-{download,upload}-url values we emit round-trip back
    to the same hostname.

    Why this matters: internal-ingress deployments expose the API on
    two hostnames — a public one (browsers, terraform login, external
    CLI) and an internal cluster-only one (in-cluster runners hitting
    their cloud-block backend). A single global `callback_base_url`
    can't serve both audiences: the URL we put in
    `hosted-state-download-url` has to come back through a hostname
    the caller can actually reach. Mirroring the request's host on
    each response solves that — external requests get the public URL
    back, internal requests get the internal URL back.

    Lookup order:
      1. X-Forwarded-Host + X-Forwarded-Proto (set by every standard
         ingress / reverse proxy: Traefik, ingress-nginx, the Next.js
         BFF, etc.). Preserved across the BFF chain.
      2. The bare Host header — only used if it looks like a real
         hostname (contains a `.`). Service-DNS names like
         `terrapod-api:8000` are skipped because emitting them would
         publish a URL only the API pod itself can resolve.
      3. settings.auth.callback_base_url — last-resort fallback for
         direct calls that bypass any proxy.

    request may be None (legacy callers, tests) — fall straight to
    callback_base_url in that case.
    """
    from terrapod.config import settings

    fallback = settings.auth.callback_base_url.rstrip("/")
    if request is None:
        return fallback
    xfh = request.headers.get("x-forwarded-host")
    if xfh:
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        candidate = xfh.split(",", 1)[0].strip()
        if _is_safe_host(candidate) and _is_safe_scheme(proto):
            return f"{proto}://{candidate}"  # both parts validated above
        return fallback
    host = request.headers.get("host")
    if host and "." in host and _is_safe_host(host):
        # Plain Host header that looks like an external hostname.
        # Use request.url.scheme — we may not have x-forwarded-proto
        # so the scheme reflects what FastAPI saw on the wire.
        scheme = request.url.scheme
        if _is_safe_scheme(scheme):
            return f"{scheme}://{host}"  # both parts validated above
    return fallback


# RFC 1123 hostname + optional port. Strict whitelist — letters, digits,
# dot, hyphen, plus an optional `:NNNN` suffix. Length capped at 253
# (DNS label limit) + 6 for the port. Defense in depth against a
# malicious upstream proxy injecting CRLF or other separators into
# X-Forwarded-Host / Host: the resulting string is concatenated into
# URLs we emit in JSON:API bodies; without validation a header carrying
# `evil.com\r\nLocation: ...` could end up in a downstream redirect or
# response header.
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}(:\d{1,5})?$")


def _is_safe_host(value: str) -> bool:
    return bool(value) and bool(_HOST_RE.match(value))


def _is_safe_scheme(value: str) -> bool:
    return value in ("http", "https")


def _state_version_json(
    sv: StateVersion,
    request: Request | None = None,
    *,
    with_upload_capability: bool = False,
) -> dict:
    """Serialize a StateVersion to TFE V2 JSON:API format.

    go-tfe requires absolute URLs for hosted-state-{download,upload}-url.
    Pass `request` so the URLs use the same hostname the caller used —
    see `_request_base_url`.
    """
    base = _request_base_url(request)
    sv_id = f"sv-{sv.id}"
    # **Only the create response carries an upload capability**, because the
    # capability is what authorises the upload. Minting it in the shared
    # serializer would hand one to every reader: a user with nothing but
    # state-read-metadata could list state versions, lift the capability out of
    # the listing, and overwrite the workspace's state with it -- read
    # escalating to write through a field meant to be informational.
    #
    # Reads keep the plain id, which is not a weakening: following one costs a
    # credential and state-write, so a reader gains nothing they did not have.
    upload_seg = (
        capability_urls.mint(capability_urls.KIND_SV_UPLOAD, str(sv.id))
        if with_upload_capability
        else sv_id
    )
    return {
        "data": {
            "id": sv_id,
            "type": "state-versions",
            "attributes": {
                "serial": sv.serial,
                "lineage": sv.lineage,
                "md5": sv.md5,
                "size": sv.state_size,
                "created-at": _rfc3339(sv.created_at),
                "created-by": sv.created_by,
                # A CONSTANT, and the honest one: TFE indexes a state version's
                # resources asynchronously and reports false until that finishes.
                # Terrapod has no such phase -- a state version is complete the
                # moment its content PUT succeeds -- so there is no state in
                # which false would be true here.
                #
                # Not sourced from `resource_count`, which is NULL for every
                # Terraform version by design. Without this attribute
                # `tfci workspace output list` polls its whole five-minute
                # budget waiting for a true that never arrives, then fails.
                "resources-processed": True,
                # Absolute URLs the client follows VERBATIM — service discovery
                # does not govern them (proven in the #1528 spike: the client
                # went straight past the advertised base to whatever these say).
                # So they must move with the routes, or state upload silently
                # keeps using the old path — and that is the endpoint that
                # deliberately requires no auth, so it is the last one to leave
                # drifting.
                "hosted-state-download-url": f"{base}{TFE_PREFIX}/state-versions/{sv_id}/download",
                # The two upload URLs carry a signed capability in place of
                # the id: go-tfe PUTs them with no Authorization header, so a
                # bare id let anyone who learned it overwrite the workspace's
                # state. The download URL keeps the plain id -- it is fetched
                # with a credential and is already permission-checked.
                "hosted-state-upload-url": (
                    f"{base}{TFE_PREFIX}/state-versions/{upload_seg}/content"
                ),
                "hosted-json-state-upload-url": (
                    f"{base}{TFE_PREFIX}/state-versions/{upload_seg}/json-content"
                ),
            },
            "relationships": {
                "run": {
                    "data": ({"id": f"run-{sv.run_id}", "type": "runs"} if sv.run_id else None),
                },
            },
            "links": {
                "self": f"{TFE_PREFIX}/state-versions/{sv_id}",
                "download": f"{TFE_PREFIX}/state-versions/{sv_id}/download",
            },
        }
    }


@dual_router.get("/state-versions/{state_version_id}")
async def show_state_version(
    request: Request,
    state_version_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show a state version by ID.

    go-tfe reads this to get hosted-state-upload-url before uploading.
    """
    sv = await _load_state_version_scoped(state_version_id, db, request=request)

    # Check read permission on workspace
    ws = await db.get(Workspace, sv.workspace_id)
    if ws is not None:
        caps = await resolve_workspace_capabilities_for(db, user, ws)
        if not has_capability(caps, cap.STATE_READ_METADATA):
            raise HTTPException(status_code=404, detail="State version not found")

    return JSONResponse(content=_state_version_json(sv, request), headers=_tfe_headers())


@router.post("/workspaces/{workspace_id}/state-versions")
async def create_state_version(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Create a new state version. Requires write permission."""
    await ha_role.ensure_leader("accept state versions")
    ws, _ = await _require_ws_capability(workspace_id, cap.STATE_WRITE, user, db)

    body = await request.json()
    attrs = body.get("data", {}).get("attributes", {})

    serial = attrs.get("serial", 0)
    lineage = attrs.get("lineage", "")
    md5_from_client = attrs.get("md5", "")
    force = attrs.get("force", False)

    # Extract run relationship if provided (go-tfe sends this when state
    # is created as part of a run)
    run_id_raw = (
        body.get("data", {}).get("relationships", {}).get("run", {}).get("data", {}).get("id", "")
    )
    run_uuid = None
    if run_id_raw:
        import uuid as _uuid

        try:
            run_uuid = _uuid.UUID(run_id_raw.removeprefix("run-"))
        except ValueError:
            pass  # ignore malformed run IDs

    # Check for serial conflict (unless force is set)
    if not force:
        existing = await db.execute(
            select(StateVersion).where(
                StateVersion.workspace_id == ws.id,
                StateVersion.serial == serial,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(status_code=409, detail="State version serial already exists")

    sv = StateVersion(
        workspace_id=ws.id,
        serial=serial,
        lineage=lineage,
        md5=md5_from_client,
        state_size=0,
        created_by=user.email,
        run_id=run_uuid,
    )
    db.add(sv)

    # A new state version landed → any other apply-capable planned run on this
    # workspace now has a stale plan; auto-discard them (#647).
    from terrapod.services import run_service

    try:
        # The serial check above is check-then-act, so two concurrent uploads for the
        # same serial both pass it and the second violates the unique constraint. That
        # is a 409 — the same 409 the check itself raises — and it answered 500. The
        # race is not theoretical here: this is the CLI's state-upload path, and two
        # applies finishing together is how it is reached.
        await db.flush()
        await run_service.discard_stale_plans_for_state_change(
            db, ws.id, serial, exclude_run_id=run_uuid
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
        if sqlstate == _UNIQUE_VIOLATION:
            raise HTTPException(
                status_code=409, detail="State version serial already exists"
            ) from exc
        raise HTTPException(status_code=500, detail="Could not save the state version") from exc
    await db.refresh(sv)

    from terrapod.api.metrics import STATE_VERSIONS_CREATED

    STATE_VERSIONS_CREATED.inc()

    logger.info("State version created", workspace=ws.name, serial=serial, sv_id=str(sv.id))

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "state_version_created")

    return JSONResponse(
        content=_state_version_json(sv, request, with_upload_capability=True),
        status_code=201,
        headers=_tfe_headers(),
    )


async def _require_state_write(db: AsyncSession, user: AuthenticatedUser, sv: StateVersion) -> None:
    """State-write on the state version's workspace, for the bare-id path."""
    ws = await db.get(Workspace, sv.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.STATE_WRITE):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requires write permission on workspace",
        )


@router.put("/state-versions/{state_version_id}/content")
async def upload_state_content(
    request: Request,
    state_version_id: str = Path(...),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload raw state JSON for a state version.

    Called by go-tfe after creating the state version record, with no
    Authorization header — so the segment is a signed capability minted into
    `hosted-state-upload-url`. An authenticated caller (go-terrapod's
    `UploadStateContent`, terrapod-migrate) may still address it by plain id,
    and then needs state-write on the workspace.
    See `api/capability_access.py`.
    """
    segment, user = await resolve_capability_or_authenticate(
        state_version_id,
        expect_kind=capability_urls.KIND_SV_UPLOAD,
        request=request,
        not_found="State version not found",
    )
    sv_uuid = parse_id(segment, "sv-", detail="State version not found")

    # TFE-only route, so the filter is unconditional: this is the `go-tfe` upload
    # protocol, and another engine's state is never pushed through it however the
    # capability was obtained (#1911).
    result = await db.execute(
        select(StateVersion).where(StateVersion.id == sv_uuid, engine_filter(StateVersion))
    )
    sv = result.scalar_one_or_none()
    if sv is None:
        raise HTTPException(status_code=404, detail="State version not found")
    if user is not None:
        await _require_state_write(db, user, sv)

    # Cap state body size to prevent OOM. Real-world terraform states
    # rarely exceed ~50 MB; 256 MB is a generous upper bound that
    # still leaves headroom for the rest of the worker. Bigger states
    # should be split — terraform itself struggles with multi-GB
    # state files.
    #
    # Streaming the body (rather than `await request.body()`) is
    # required for two reasons:
    #   1. Chunked-encoded clients omit Content-Length, so the pre-
    #      check can't catch them; without streaming we'd allocate
    #      multi-GB before the post-check fires.
    #   2. The md5 must be hashed in a worker thread (CLAUDE.md hard
    #      requirement #13: hashlib.md5 on buffers > 10 MB blocks the
    #      event loop and trips liveness probes — issue #231).
    state_max_bytes = 256 * 1024 * 1024
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            if int(cl_raw) > state_max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"State exceeds {state_max_bytes} bytes; split the workspace or contact your operator",
                )
        except ValueError:
            pass  # malformed header — let streaming enforce the cap
    chunks: list[bytes] = []
    running = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        running += len(chunk)
        if running > state_max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"State exceeds {state_max_bytes} bytes; split the workspace or contact your operator",
            )
        chunks.append(chunk)
    state_data = b"".join(chunks)
    if not state_data:
        raise HTTPException(status_code=422, detail="State data is required")

    # Verify the client-supplied md5 (set at create-state-version time)
    # against what we actually received. Mismatch means the bytes were
    # mangled in transit — a proxy rewrote the body, a buggy SDK lied,
    # or there was TCP-level corruption. Reject loudly rather than
    # writing the wrong bytes under a "valid" hash; terraform would
    # then plan against garbage. md5 is not a security primitive here
    # (TLS covers integrity-on-the-wire) but it's a cheap end-to-end
    # consistency check the TFE V2 protocol already requires.
    #
    # MUST run in a worker thread — CLAUDE.md hard requirement #13.
    # Hashing 256 MB synchronously inside an async handler blocks
    # the event loop for hundreds of ms, starving health probes and
    # other concurrent requests.
    def _md5(data: bytes) -> str:
        return hashlib.md5(data).hexdigest()  # nosemgrep: insecure-hash-algorithm-md5

    computed_md5 = await asyncio.to_thread(_md5, state_data)
    if sv.md5 and sv.md5 != computed_md5:
        raise HTTPException(
            status_code=422,
            detail=f"md5 mismatch: client declared {sv.md5} but received bytes hash to {computed_md5}",
        )

    # Store in object storage. Storage-backend (CSP) at-rest encryption is the
    # baseline; when optional app-layer state encryption is on (#635) we envelope
    # the blob here first (md5/state_size above are over the plaintext, which is
    # what the TFE protocol + divergence checks compare). Passthrough when off.
    from terrapod.crypto.state import encrypt_state_bytes

    storage = get_storage()
    key = state_key(str(sv.workspace_id), str(sv.id))
    stored_bytes = await encrypt_state_bytes(state_data)
    await storage.put(key, stored_bytes, content_type="application/octet-stream")

    # Update metadata. md5 already verified above; record the trusted value.
    sv.state_size = len(state_data)
    sv.md5 = computed_md5

    # Clear state_diverged flag on successful state upload
    ws = await db.get(Workspace, sv.workspace_id)
    if ws and ws.state_diverged:
        ws.state_diverged = False

    await db.commit()

    logger.info("State content uploaded", sv_id=str(sv.id), size=len(state_data))

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(sv.workspace_id), "state_version_created")

    # Best-effort update the DR state index (#1581)
    if ws:
        from terrapod.services import state_index_service

        await state_index_service.record_latest_state(
            workspace_name=ws.name, workspace_id=ws.id, state_version_id=sv.id, serial=sv.serial
        )

    # Best-effort: enqueue an AI architecture critique for the new state (#1036
    # Part 2). The critic infers the architecture from this state version and
    # critiques resilience/security/cost/well-architected, grounded in the scan
    # + cost data. force=False so it only generates when a critique doesn't yet
    # exist for this exact state version (idempotent per serial). Gated on the
    # dedicated ai_architecture workload being enabled; must never break state
    # upload, so any failure here is swallowed.
    from terrapod.config import settings as _settings

    if _settings.ai_architecture.enabled:
        try:
            from terrapod.services.scheduler import enqueue_trigger

            await enqueue_trigger(
                "architecture_critique",
                {"workspace_id": str(sv.workspace_id), "force": False},
                dedup_key=f"arch-state:{sv.workspace_id}:{sv.serial}",
            )
        except Exception:
            logger.warning(
                "failed to enqueue architecture critique after state upload",
                sv_id=str(sv.id),
                exc_info=True,
            )

    return Response(status_code=200)


@router.put("/state-versions/{state_version_id}/json-content")
async def upload_json_state_content(
    request: Request,
    state_version_id: str = Path(...),
) -> Response:
    """Upload JSON state representation for a state version.

    go-tfe uploads this alongside the raw state, unauthenticated, so it takes
    the same capability as `/content`. The body is accepted and discarded, but
    the segment is still checked: an endpoint that answers 200 to any id is a
    probe that confirms ids, and it would be the obvious place to forget when
    this does start storing the JSON state.
    """
    segment, user = await resolve_capability_or_authenticate(
        state_version_id,
        expect_kind=capability_urls.KIND_SV_UPLOAD,
        request=request,
        not_found="State version not found",
    )
    del segment, user
    # Drain the body via the stream without buffering it. The JSON state
    # representation is as large as the raw state (tens of MB for big
    # workspaces); `await request.body()` would allocate the whole thing in
    # the worker heap just to throw it away (CLAUDE.md #14). We must still
    # consume the body so the connection isn't left half-read.
    async for _chunk in request.stream():
        pass
    return Response(status_code=200)


# Longest lock reason stored (#1705). A reason is a short note for an operator;
# the terraform/tofu CLI's lock-info `Info` is free text a caller controls, so it
# is bounded rather than stored whole.
LOCK_REASON_MAX_LENGTH = 1000


def _lock_reason_from_body(lock_info: dict) -> str | None:
    """The human reason for a lock, from either lock request body shape (#1705).

    Two clients call the lock endpoint with different bodies:

    * go-tfe's ``WorkspaceLockOptions`` sends ``{"reason": "..."}`` — the UI,
      the API, and `tfe`-style automation.
    * the terraform/tofu ``cloud``/``remote`` backend sends its state lock-info
      object (``ID``, ``Operation``, ``Info``, ``Who``, ...). ``Info`` is the
      caller's free-text note when there is one; otherwise ``Operation``
      (e.g. ``OperationTypePlan``) says what took the lock.

    Non-string or blank values are ignored. The result is capped at
    ``LOCK_REASON_MAX_LENGTH`` characters; ``None`` when there is no reason.
    """
    for key in ("reason", "Info", "Operation"):
        value = lock_info.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:LOCK_REASON_MAX_LENGTH]
    return None


@dual_router.post("/workspaces/{workspace_id}/actions/lock")
async def lock_workspace(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Lock a workspace. Requires plan permission."""
    await ha_role.ensure_leader("lock workspaces")
    ws, caps = await _require_ws_capability(
        workspace_id, cap.WORKSPACE_LOCK, user, db, request=request
    )

    # Parse lock info from request body
    import json as json_mod

    try:
        raw = await request.body()
        lock_info = json_mod.loads(raw) if raw else {}
    except (json_mod.JSONDecodeError, ValueError):
        lock_info = {}

    if not isinstance(lock_info, dict):
        lock_info = {}

    lock_id = lock_info.get("ID", f"lock-{user.email}")

    if ws.locked:
        from terrapod.api.metrics import STATE_LOCK_CONFLICTS

        STATE_LOCK_CONFLICTS.inc()
        raise HTTPException(
            status_code=409, detail=f'workspace already locked (lock ID: "{ws.lock_id}")'
        )

    ws.locked = True
    ws.lock_id = lock_id
    ws.lock_reason = _lock_reason_from_body(lock_info)
    ws.locked_by = user.email
    await db.commit()
    await db.refresh(ws)

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "workspace_lock_change", {"locked": True})

    return JSONResponse(
        content=_workspace_json(
            ws,
            caps,
            latest_run=await _latest_run_for(ws, db, scoped=is_tfe_path(request.url.path)),
            tfe=is_tfe_path(request.url.path),
        ),
        headers=_tfe_headers(),
    )


@dual_router.post("/workspaces/{workspace_id}/actions/unlock")
async def unlock_workspace(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Unlock a workspace. Plan for own lock, admin for force-unlock."""
    await ha_role.ensure_leader("unlock workspaces")
    ws = await _get_workspace_by_id(workspace_id, db, request=request)
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    needed = cap.unlock_capability(ws, user.email)

    # Check: at minimum the lock capability is required
    if not has_capability(caps, cap.WORKSPACE_LOCK):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requires plan permission on workspace",
        )

    # If locked by someone else, require the force-unlock capability
    if cap.WORKSPACE_FORCE_UNLOCK in needed and not has_capability(
        caps, cap.WORKSPACE_FORCE_UNLOCK
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requires admin permission to force-unlock workspace locked by another user",
        )

    ws.locked = False
    ws.lock_id = None
    ws.lock_reason = None
    ws.locked_by = None
    await db.commit()
    await db.refresh(ws)

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "workspace_lock_change", {"locked": False})

    return JSONResponse(
        content=_workspace_json(
            ws,
            caps,
            latest_run=await _latest_run_for(ws, db, scoped=is_tfe_path(request.url.path)),
            tfe=is_tfe_path(request.url.path),
        ),
        headers=_tfe_headers(),
    )


@dual_router.post("/workspaces/{workspace_id}/actions/force-unlock")
async def force_unlock_workspace(
    request: Request,
    workspace_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Force-unlock a workspace, clearing the state lock regardless of lock ID.

    TFE parity: `terraform force-unlock` (the cloud/remote backend) calls this
    endpoint. Unlike `unlock` — which the lock owner uses to release their own
    lock — force-unlock clears a lock held by anyone (e.g. a lock stranded when
    a CLI operation crashed mid-run), so it does NOT require the client's lock
    ID to match and is gated on the workspace:force-unlock capability (#662).
    """
    await ha_role.ensure_leader("unlock workspaces")
    ws = await _get_workspace_by_id(workspace_id, db, request=request)
    caps = await resolve_workspace_capabilities_for(db, user, ws)

    if not has_capability(caps, cap.WORKSPACE_FORCE_UNLOCK):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requires admin permission to force-unlock a workspace",
        )

    # Idempotent: force-unlocking an already-unlocked workspace is a no-op 200.
    ws.locked = False
    ws.lock_id = None
    ws.lock_reason = None
    ws.locked_by = None
    await db.commit()
    await db.refresh(ws)

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "workspace_lock_change", {"locked": False})

    return JSONResponse(
        content=_workspace_json(
            ws,
            caps,
            latest_run=await _latest_run_for(ws, db, scoped=is_tfe_path(request.url.path)),
            tfe=is_tfe_path(request.url.path),
        ),
        headers=_tfe_headers(),
    )
