"""Run task CRUD, task stage viewing, callback, and override endpoints.

UX CONTRACT: Run task endpoints are consumed by the web frontend:
  - web/src/app/workspaces/[id]/page.tsx (run tasks tab)
  Changes to response shapes, attribute names, or status codes here MUST be
  matched by corresponding updates to that frontend page.

Endpoints:
    POST   /api/terrapod/v1/workspaces/{id}/run-tasks          (create)
    GET    /api/terrapod/v1/workspaces/{id}/run-tasks            (list)
    GET    /api/terrapod/v1/run-tasks/{id}                       (show)
    PATCH  /api/terrapod/v1/run-tasks/{id}                       (update)
    DELETE /api/terrapod/v1/run-tasks/{id}                       (delete)
    GET    /api/terrapod/v1/runs/{run_id}/task-stages             (list stages for a run)
    GET    /api/v2/task-stages/{id}                      (show stage with results)
    POST   /api/v2/task-stages/{id}/actions/override     (override failed stage)
    PATCH  /api/terrapod/v1/task-stage-results/{id}/callback      (external callback)
"""

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from terrapod.api import serialization
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.api.engine_scope import load_workspace_scoped
from terrapod.api.ids import parse_id
from terrapod.api.pagination import paginate
from terrapod.api.post_plan_decisions import reports_tfe_post_plan
from terrapod.auth import capabilities as cap
from terrapod.auth.capabilities import has_capability
from terrapod.db.models import Run, RunTask, TaskStage, TaskStageResult, Workspace
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.run_task_service import (
    VALID_ENFORCEMENT_LEVELS,
    VALID_STAGES,
    get_task_stage,
    get_task_stage_result,
    resolve_stage,
    verify_callback_token,
)
from terrapod.services.workspace_rbac_service import (
    resolve_workspace_capabilities_for,
)

router = APIRouter(tags=["run-tasks"])

# Terrapod-native run-task management — workspace-scoped task definitions
# and the callback receiver. The CLI never touches these (it only reads
# task-stages on the run via TaskStages.Read + Override at /api/v2/task-stages/...).
# Dual-mounted at /api/terrapod/v1 (canonical) and /api/v2 (deprecated,
# removed in v0.24.0 — see #278).
extensions_router = APIRouter(tags=["run-tasks-management"])
logger = get_logger(__name__)


def _rfc3339(dt) -> str:
    # One producer for the FORMAT (#2715): `serialization.rfc3339_or_empty` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339_or_empty(dt)


def _run_task_json(rt: RunTask) -> dict:
    """Serialize a RunTask to TFE V2 JSON:API format."""
    rt_id = f"task-{rt.id}"
    return {
        "id": rt_id,
        "type": "run-tasks",
        "attributes": {
            "name": rt.name,
            "url": rt.url,
            "enabled": rt.enabled,
            "stage": rt.stage,
            "enforcement-level": rt.enforcement_level,
            "has-hmac-key": rt.hmac_key is not None and rt.hmac_key != "",
            "created-at": _rfc3339(rt.created_at),
            "updated-at": _rfc3339(rt.updated_at),
        },
        "relationships": {
            "workspace": {
                "data": {"id": f"ws-{rt.workspace_id}", "type": "workspaces"},
            },
        },
        "links": {
            "self": f"/api/v1/run-tasks/{rt_id}",
        },
    }


def _task_stage_result_json(tsr: TaskStageResult) -> dict:
    """Serialize a TaskStageResult."""
    return {
        "id": f"tsr-{tsr.id}",
        "type": "task-stage-results",
        "attributes": {
            "status": tsr.status,
            "message": tsr.message,
            "started-at": _rfc3339(tsr.started_at),
            "finished-at": _rfc3339(tsr.finished_at),
            "created-at": _rfc3339(tsr.created_at),
        },
        "relationships": {
            "run-task": {
                "data": {"id": f"task-{tsr.run_task_id}", "type": "run-tasks"}
                if tsr.run_task_id
                else None,
            },
            "task-stage": {
                "data": {"id": f"ts-{tsr.task_stage_id}", "type": "task-stages"},
            },
        },
    }


def _task_stage_json(ts: TaskStage) -> dict:
    """Serialize a TaskStage with results."""
    return {
        "id": f"ts-{ts.id}",
        "type": "task-stages",
        "attributes": {
            "stage": ts.stage,
            "status": ts.status,
            "created-at": _rfc3339(ts.created_at),
            "updated-at": _rfc3339(ts.updated_at),
        },
        "relationships": {
            "run": {
                "data": {"id": f"run-{ts.run_id}", "type": "runs"},
            },
            "task-stage-results": {
                "data": [
                    {"id": f"tsr-{r.id}", "type": "task-stage-results"}
                    for r in (ts.results if hasattr(ts, "results") and ts.results else [])
                ],
            },
        },
        "included": [
            _task_stage_result_json(r)
            for r in (ts.results if hasattr(ts, "results") and ts.results else [])
        ],
    }


def tfe_task_stage_status(ts: TaskStage, run: Run | None) -> str:
    """A stage's status in the Terraform Enterprise vocabulary (#1704).

    TFE has no `overridden` stage: an overridden stage has passed as far as the
    run is concerned. A failed stage on a run held for a decision is
    `awaiting_override`, the status on which the CLI offers the override.
    """
    from terrapod.services import run_service

    if ts.status == "overridden":
        return "passed"
    if ts.status == "failed" and run is not None and run_service.is_held_at_gate(run):
        return "awaiting_override"
    return ts.status


def tfe_task_result_json(tsr: TaskStageResult) -> dict:
    """A task stage result as the CLI reads it: a TFE `task-results` resource.

    `workspace-task-enforcement-level` is never empty: the CLI capitalises its
    first letter when it prints a result that did not pass.
    """
    rt = tsr.run_task
    timestamps = {}
    if tsr.started_at:
        timestamps["running-at"] = _rfc3339(tsr.started_at)
    if tsr.finished_at and tsr.status in ("passed", "failed", "errored"):
        timestamps[f"{tsr.status}-at"] = _rfc3339(tsr.finished_at)
    return {
        "id": f"tsr-{tsr.id}",
        "type": "task-results",
        "attributes": {
            "status": tsr.status,
            "message": tsr.message or "",
            "url": "",
            "task-id": f"task-{tsr.run_task_id}" if tsr.run_task_id else "",
            "task-name": rt.name if rt else "deleted run task",
            "task-url": rt.url if rt else "",
            "workspace-task-id": f"task-{tsr.run_task_id}" if tsr.run_task_id else "",
            "workspace-task-enforcement-level": (rt.enforcement_level if rt else "advisory"),
            "status-timestamps": timestamps,
            "created-at": _rfc3339(tsr.created_at),
            "updated-at": _rfc3339(tsr.finished_at or tsr.started_at or tsr.created_at),
        },
        # No relationship back to the stage. go-tfe decodes `included` by
        # following relationships into it, so a result pointing at its stage,
        # which lists the result, recurses until the CLI dies of stack overflow.
    }


def tfe_task_stage_json(ts: TaskStage, run: Run | None, *, can_override: bool) -> dict:
    """A task stage as the CLI reads it (#1704). Its results go in `included`."""
    status = tfe_task_stage_status(ts, run)
    results = list(ts.results) if getattr(ts, "results", None) else []
    return {
        "id": f"ts-{ts.id}",
        "type": "task-stages",
        "attributes": {
            "stage": ts.stage,
            "status": status,
            "status-timestamps": {},
            "created-at": _rfc3339(ts.created_at),
            "updated-at": _rfc3339(ts.updated_at),
            "actions": {"is-overridable": status == "awaiting_override"},
            "permissions": {
                "can-override": can_override,
                "can-override-tasks": can_override,
                "can-override-policy": False,
            },
        },
        "relationships": {
            "run": {"data": {"id": f"run-{ts.run_id}", "type": "runs"}},
            "task-results": {
                "data": [{"id": f"tsr-{r.id}", "type": "task-results"} for r in results]
            },
            "policy-evaluations": {"data": []},
        },
    }


# ── Helpers ───────────────────────────────────────────────────────────


async def _get_workspace(
    workspace_id: str, db: AsyncSession, *, request: Request | None = None
) -> Workspace:
    """Load the workspace, scoped to the surface the request arrived on (#1572)."""
    return await load_workspace_scoped(workspace_id, db, request=request)


async def _require_ws_capability(
    ws: Workspace, required: str, user: AuthenticatedUser, db: AsyncSession
) -> None:
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, required):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires {required} capability on workspace",
        )


async def _get_run_task(rt_id: str, db: AsyncSession) -> RunTask:
    rt_uuid = parse_id(rt_id, "task-", detail="Run task not found")
    result = await db.execute(
        select(RunTask).options(selectinload(RunTask.workspace)).where(RunTask.id == rt_uuid)
    )
    rt = result.scalar_one_or_none()
    if rt is None:
        raise HTTPException(status_code=404, detail="Run task not found")
    return rt


# ── Run Task CRUD ─────────────────────────────────────────────────────


@extensions_router.post("/workspaces/{workspace_id}/run-tasks", status_code=201)
async def create_run_task(
    request: Request,
    workspace_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Create a run task. Requires admin on the workspace."""
    ws = await _get_workspace(workspace_id, db, request=request)
    await _require_ws_capability(ws, cap.RUN_TASK_MANAGE, user, db)

    attrs = body.get("data", {}).get("attributes", {})
    name = attrs.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="name is required")

    url = attrs.get("url", "").strip()
    if not url:
        raise HTTPException(status_code=422, detail="url is required")

    stage = attrs.get("stage", "")
    if stage not in VALID_STAGES:
        raise HTTPException(
            status_code=422,
            detail=f"stage must be one of: {', '.join(sorted(VALID_STAGES))}",
        )

    enforcement = attrs.get("enforcement-level", "mandatory")
    if enforcement not in VALID_ENFORCEMENT_LEVELS:
        raise HTTPException(
            status_code=422,
            detail=f"enforcement-level must be one of: {', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}",
        )

    hmac_key = attrs.get("hmac-key", "") or None

    rt = RunTask(
        workspace_id=ws.id,
        name=name,
        url=url,
        hmac_key=hmac_key,
        enabled=attrs.get("enabled", True),
        stage=stage,
        enforcement_level=enforcement,
    )
    db.add(rt)
    await db.flush()
    await db.refresh(rt, attribute_names=["workspace"])
    await db.commit()

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(ws.id), "workspace_run_task_change")

    logger.info("Run task created", task_id=str(rt.id), workspace=ws.name, stage=stage)

    return JSONResponse(content={"data": _run_task_json(rt)}, status_code=201)


@extensions_router.get("/workspaces/{workspace_id}/run-tasks")
async def list_run_tasks(
    workspace_id: str = Path(...),
    request: Request = None,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List run tasks for a workspace. Requires read."""
    ws = await _get_workspace(workspace_id, db, request=request)
    await _require_ws_capability(ws, cap.RUN_TASK_READ, user, db)

    result = await db.execute(
        select(RunTask)
        .options(selectinload(RunTask.workspace))
        .where(RunTask.workspace_id == ws.id)
        .order_by(RunTask.created_at.asc())
    )
    tasks = list(result.scalars().all())

    items = [_run_task_json(rt) for rt in tasks]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@extensions_router.get("/run-tasks/{rt_id}")
async def show_run_task(
    rt_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show a run task. Requires read on the workspace."""
    rt = await _get_run_task(rt_id, db)
    await _require_ws_capability(rt.workspace, cap.RUN_TASK_READ, user, db)
    return JSONResponse(content={"data": _run_task_json(rt)})


@extensions_router.patch("/run-tasks/{rt_id}")
async def update_run_task(
    rt_id: str = Path(...),
    body: dict = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Update a run task. Requires admin on the workspace."""
    rt = await _get_run_task(rt_id, db)
    await _require_ws_capability(rt.workspace, cap.RUN_TASK_MANAGE, user, db)

    attrs = body.get("data", {}).get("attributes", {})

    if "name" in attrs:
        name = attrs["name"].strip()
        if not name:
            raise HTTPException(status_code=422, detail="name cannot be empty")
        rt.name = name

    if "url" in attrs:
        url = attrs["url"].strip()
        if not url:
            raise HTTPException(status_code=422, detail="url cannot be empty")
        rt.url = url

    if "enabled" in attrs:
        rt.enabled = bool(attrs["enabled"])

    if "stage" in attrs:
        if attrs["stage"] not in VALID_STAGES:
            raise HTTPException(
                status_code=422,
                detail=f"stage must be one of: {', '.join(sorted(VALID_STAGES))}",
            )
        rt.stage = attrs["stage"]

    if "enforcement-level" in attrs:
        if attrs["enforcement-level"] not in VALID_ENFORCEMENT_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=f"enforcement-level must be one of: {', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}",
            )
        rt.enforcement_level = attrs["enforcement-level"]

    if "hmac-key" in attrs:
        hmac_key = attrs["hmac-key"]
        rt.hmac_key = hmac_key if hmac_key else None

    await db.flush()
    await db.commit()
    await db.refresh(rt, attribute_names=["workspace"])

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(str(rt.workspace_id), "workspace_run_task_change")

    logger.info("Run task updated", task_id=str(rt.id))

    return JSONResponse(content={"data": _run_task_json(rt)})


@extensions_router.delete("/run-tasks/{rt_id}", status_code=204)
async def delete_run_task(
    rt_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a run task. Requires admin on the workspace."""
    rt = await _get_run_task(rt_id, db)
    await _require_ws_capability(rt.workspace, cap.RUN_TASK_MANAGE, user, db)

    rt_ws_id = str(rt.workspace_id)

    await db.delete(rt)
    await db.commit()

    from terrapod.redis.client import publish_workspace_event

    await publish_workspace_event(rt_ws_id, "workspace_run_task_change")

    logger.info("Run task deleted", task_id=rt_id)


# ── Task Stages ───────────────────────────────────────────────────────


def _tfe_stage_document(ts: TaskStage, run: Run, caps) -> dict:
    """A TFE task-stage document: the stage, with its results in `included`."""
    can_override = has_capability(caps, cap.RUN_TASK_MANAGE)
    results = list(ts.results) if getattr(ts, "results", None) else []
    return {
        "data": tfe_task_stage_json(ts, run, can_override=can_override),
        "included": [tfe_task_result_json(r) for r in results],
    }


@extensions_router.get("/runs/{run_id}/task-stages")
async def list_task_stages(
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List task stages for a run. Requires read on the workspace."""
    from terrapod.services import run_service

    run_uuid = parse_id(run_id, "run-", detail="Run not found")
    run = await run_service.get_run(db, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.RUN_TASK_READ):
        raise HTTPException(
            status_code=403, detail="Requires run-task:read capability on workspace"
        )

    from terrapod.services.run_task_service import list_run_task_stages

    stages = await list_run_task_stages(db, run_uuid)

    return JSONResponse(content={"data": [_task_stage_json(ts) for ts in stages]})


@router.get("/task-stages/{ts_id}")
async def show_task_stage(
    request: Request,
    ts_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show a task stage with results. Requires read on the workspace."""
    ts_uuid = parse_id(ts_id, "ts-", detail="Task stage not found")
    ts = await get_task_stage(db, ts_uuid)
    if ts is None:
        raise HTTPException(status_code=404, detail="Task stage not found")

    run = await db.get(Run, ts.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.RUN_TASK_READ):
        raise HTTPException(
            status_code=403, detail="Requires run-task:read capability on workspace"
        )

    if reports_tfe_post_plan(request):
        return JSONResponse(content=_tfe_stage_document(ts, run, caps))
    return JSONResponse(content={"data": _task_stage_json(ts)})


@router.post("/task-stages/{ts_id}/actions/override")
async def override_task_stage(
    request: Request,
    ts_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Override a failed task stage. Requires `run-task:manage` on the workspace."""
    from terrapod.services.run_task_service import override_stage

    ts_uuid = parse_id(ts_id, "ts-", detail="Task stage not found")
    ts = await get_task_stage(db, ts_uuid)
    if ts is None:
        raise HTTPException(status_code=404, detail="Task stage not found")

    run = await db.get(Run, ts.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.RUN_TASK_MANAGE):
        raise HTTPException(
            status_code=403, detail="Requires run-task:manage capability on workspace"
        )

    try:
        ts = await override_stage(db, ts_uuid)
        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    # Move a run the stage was holding on at once, as the policy and scan
    # overrides do, rather than at the next reconciler tick: straight after
    # overriding, the CLI reads the run and applies only if it is confirmable.
    if run.status == "planning":
        from terrapod.services import run_service

        run = await run_service.complete_plan(db, run)
        await db.commit()

    # Re-fetch with results (intentional re-assignment after mutation)
    ts = await get_task_stage(db, ts_uuid)
    if reports_tfe_post_plan(request):
        return JSONResponse(content=_tfe_stage_document(ts, run, caps))
    return JSONResponse(content={"data": _task_stage_json(ts)})


# ── Callback (Unauthenticated, Token-Verified) ──────────────────────


def _callback_token(body: dict, request: Request) -> str:
    """The callback's bearer token, from either place it can arrive (#2366).

    Terrapod has always read `access_token` from the body. HashiCorp's run task
    integration spec says to present the payload's `access_token` as an
    `Authorization: Bearer` header instead, which is what a spec-built
    integration does.

    Both are accepted, body first so an existing integration is untouched. This
    does not widen anything: it is the same token, verified the same way, and
    the header is simply a second envelope for it.
    """
    from_body = body.get("access_token", "")
    if from_body:
        return str(from_body)
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return ""


def _callback_result(body: dict) -> tuple[str, str]:
    """`(status, message)` from either body shape the callback accepts (#2366).

    Terrapod's own shape is flat -- `{"status": ..., "message": ...}`. The spec's
    is JSON:API: `{"data": {"type": "task-results", "attributes": {...}}}`.

    The flat form is read FIRST so an existing integration cannot be changed by
    this, and the JSON:API form is only consulted when the flat `status` is
    absent. `data.type` is NOT enforced: a body carrying attributes we can read
    is one we should act on, and refusing over a type string would turn a
    working integration into a 422 over a label.

    `relationships.outcomes` is deliberately ignored. We declare
    `capabilities.outcomes: false` in the outbound payload precisely so nobody
    sends them, and silently dropping a field an integration believed we stored
    would be worse than not advertising it.
    """
    flat = body.get("status", "")
    if flat:
        return str(flat), str(body.get("message", "") or "")
    attrs = ((body.get("data") or {}).get("attributes") or {}) if isinstance(body, dict) else {}
    if not isinstance(attrs, dict):
        return "", ""
    return str(attrs.get("status", "") or ""), str(attrs.get("message", "") or "")


@extensions_router.patch("/task-stage-results/{tsr_id}/callback")
async def task_stage_result_callback(
    request: Request,
    tsr_id: str = Path(...),
    body: dict = Body(...),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """External service reports its result for a task stage result.

    Unauthenticated — verified via the callback token, which may arrive in the
    body as `access_token` or as an `Authorization: Bearer` header (#2366).
    """
    from terrapod.db.models import now_utc

    access_token = _callback_token(body, request)
    if not access_token:
        raise HTTPException(
            status_code=401,
            detail="access_token is required, in the body or as an Authorization: Bearer header",
        )

    # Verify the token
    verified_id = verify_callback_token(access_token)
    if verified_id is None:
        raise HTTPException(status_code=401, detail="Invalid or expired callback token")

    # Ensure the token matches the result ID in the path
    tsr_uuid = parse_id(tsr_id, "tsr-", detail="Task stage result not found")
    if verified_id != tsr_uuid:
        raise HTTPException(status_code=401, detail="Token does not match result ID")

    tsr = await get_task_stage_result(db, tsr_uuid)
    if tsr is None:
        raise HTTPException(status_code=404, detail="Task stage result not found")

    # Only accept callbacks for running results
    if tsr.status not in ("pending", "running"):
        raise HTTPException(
            status_code=409, detail=f"Result already in terminal state: {tsr.status}"
        )

    result_status, result_message = _callback_result(body)
    if result_status not in ("passed", "failed", "running"):
        raise HTTPException(
            status_code=422, detail="status must be 'passed', 'failed' or 'running'"
        )

    tsr.status = result_status
    tsr.message = result_message

    # `running` is a PARTIAL update (#2366): the spec has an integration report
    # progress before it has an answer, so the result stays open and no
    # `finished_at` is stamped. The guard above already admits a callback only
    # while the result is `pending` or `running`, so this cannot reopen a
    # settled one -- and the stage must NOT be resolved, because resolving it is
    # what releases the run.
    #
    # It cannot hang a run, and the reason is sharper than a timeout:
    # `sweep_unreachable_stages` already treats a `running` result exactly as it
    # treats a `pending` one, and it measures from the result's `created_at`
    # rather than from the last report. So progress reports cannot extend the
    # deadline however many arrive -- the result still errors an hour after it
    # was created, when `verify_callback_token` would refuse the callback
    # anyway. `running` was already a stored status that the sweep and the
    # terminal-state guard above both understood; the only thing that refused
    # to set it was this handler.
    if result_status == "running":
        await db.commit()
        logger.info(
            "Run task reported progress",
            tsr_id=str(tsr.id),
            status=result_status,
        )
        return JSONResponse(content={"data": _task_stage_result_json(tsr)})

    tsr.finished_at = now_utc()
    await db.flush()

    # Resolve the parent stage
    stage_status = await resolve_stage(db, tsr.task_stage_id)

    # A `pre_apply` stage that has just settled needs someone to act on it
    # (#1837). Nothing else will: the reconciler only drives runs in
    # `planning`/`applying`, and the run is sitting in `planned`. Without this
    # an auto-applying run whose gate passed would wait for a human who has no
    # reason to know they are needed.
    #
    # `pre_plan` deliberately gets nothing here — the listener's next poll is
    # its re-drive — and `post_plan` already has the reconciler.
    # `db.get`, not `get_task_stage`: this only needs the boundary and the run
    # id, so the eager-loaded results that function fetches would be waste.
    stage = await db.get(TaskStage, tsr.task_stage_id)
    if stage is not None and stage.stage == "pre_apply":
        from terrapod.services import run_service

        gated_run = await db.get(Run, stage.run_id)
        if gated_run is not None:
            try:
                await run_service.redrive_auto_apply(db, gated_run)
            except Exception:
                # The callback itself succeeded; the result is recorded and the
                # stage is resolved. Failing the external service's request
                # because our follow-on decision errored would have it retry
                # and hit the "already in terminal state" 409.
                logger.exception(
                    "failed to re-drive auto-apply after pre-apply gate",
                    run_id=str(stage.run_id),
                )

    await db.commit()

    logger.info(
        "Task stage result callback received",
        tsr_id=str(tsr.id),
        status=result_status,
        stage_status=stage_status,
    )

    return JSONResponse(content={"data": {"status": result_status, "stage-status": stage_status}})
