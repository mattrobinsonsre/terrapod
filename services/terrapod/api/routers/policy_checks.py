"""Policy checks — the TFE V2 surface the `tofu`/`terraform` CLI reads (#1704).

The CLI's cloud backend reads a run's policy checks after the plan, prints each
one's output, and on a `soft_failed` check asks whether to override it; with
`-auto-approve` it overrides the check itself when `permissions.can-override`
allows. See `services/policy_check_service.py` for how Terrapod's OPA and
security-scan gates map onto checks.

Endpoints (under /api/tfe/v2, and the /api/v2 alias):
    GET  /runs/{run_id}/policy-checks              list a run's checks
    GET  /policy-checks/{id}                       read one check
    GET  /policy-checks/{id}/output                the check's output, as text
    POST /policy-checks/{id}/actions/override      override a soft-failed check

The run advertises its checks in the `policy-checks` relationship only when the
response uses the Terraform Enterprise vocabulary (see `post_plan_decisions`),
because that is what makes the CLI act on them. These endpoints are served
either way.
"""

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api import serialization
from terrapod.api.dependencies import AuthenticatedUser, get_current_user, require_override
from terrapod.api.ids import parse_id
from terrapod.api.pagination import paginate
from terrapod.api.prefixes import is_tfe_path
from terrapod.api.serialization import override_reason
from terrapod.auth import capabilities as cap
from terrapod.auth.capabilities import has_capability
from terrapod.db.models import Run, Workspace
from terrapod.db.session import get_db
from terrapod.engines import TERRAFORM
from terrapod.logging_config import get_logger
from terrapod.services import (
    gate_override_service,
    policy_check_service,
    run_service,
)
from terrapod.services.policy_check_service import PolicyCheck
from terrapod.services.workspace_rbac_service import resolve_workspace_capabilities_for

router = APIRouter(tags=["policy-checks"])
# `run_service` is exported because the route tests patch the re-drive through it.
__all__ = ["router", "run_service"]
logger = get_logger(__name__)


def _rfc3339(dt) -> str | None:
    # One producer for the FORMAT (#2715): `serialization.rfc3339` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339(dt)


def _check_json(check: PolicyCheck, *, can_override: bool) -> dict:
    timestamps = {"queued-at": _rfc3339(check.queued_at)}
    if check.status == policy_check_service.PASSED:
        timestamps["passed-at"] = _rfc3339(check.queued_at)
    elif check.status == policy_check_service.SOFT_FAILED:
        timestamps["soft-failed-at"] = _rfc3339(check.queued_at)
    elif check.decided_at is not None:
        timestamps["overridden-at"] = _rfc3339(check.decided_at)
    return {
        "id": check.id,
        "type": "policy-checks",
        "attributes": {
            "status": check.status,
            "scope": check.scope,
            "result": {
                "result": check.status != policy_check_service.SOFT_FAILED,
                "passed": check.passed,
                "total-failed": check.advisory_failed + check.soft_failed,
                "hard-failed": 0,
                "soft-failed": check.soft_failed,
                "advisory-failed": check.advisory_failed,
                "duration": 0,
            },
            "actions": {"is-overridable": check.is_overridable},
            "permissions": {"can-override": can_override},
            "status-timestamps": {k: v for k, v in timestamps.items() if v is not None},
        },
        "relationships": {
            "run": {"data": {"id": f"run-{check.run_id}", "type": "runs"}},
        },
        "links": {"output": f"/api/tfe/v2/policy-checks/{check.id}/output"},
    }


async def _run_and_caps(
    db: AsyncSession,
    user: AuthenticatedUser,
    run_uuid,
    *,
    request: Request,
) -> tuple[Run, set]:
    """Resolve a run and the caller's capabilities on its workspace.

    Engine-scoped for the same reason `runs._require_run_ws_capability` is
    (#1904): the run id comes from the client, and on the TFE surface a run
    belonging to another engine does not exist. Without this a `terraform`
    client could read the policy checks of a Pulumi run.

    `request` is required rather than defaulted for the reason spelled out on
    `runs._require_run_ws_capability`: neither default is safe, so the language
    should make forgetting it a TypeError.
    """
    run = await db.get(Run, run_uuid)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Run not found")
    if is_tfe_path(request.url.path) and ws.engine != TERRAFORM:
        raise HTTPException(status_code=404, detail="Run not found")
    caps = await resolve_workspace_capabilities_for(db, user, ws)
    if not has_capability(caps, cap.RUN_READ):
        # Same answer as a run that does not exist: a caller who cannot read
        # the workspace learns nothing about its runs.
        raise HTTPException(status_code=404, detail="Run not found")
    return run, caps


async def _check_for(
    db: AsyncSession,
    user: AuthenticatedUser,
    value: str,
    *,
    request: Request,
) -> tuple[Run, set, PolicyCheck]:
    parsed = policy_check_service.parse_check_id(value)
    if parsed is None:
        raise HTTPException(status_code=404, detail="Policy check not found")
    kind, run_uuid = parsed
    try:
        run, caps = await _run_and_caps(db, user, run_uuid, request=request)
    except HTTPException as exc:
        raise HTTPException(status_code=404, detail="Policy check not found") from exc
    check = await policy_check_service.get_check(db, run, kind)
    if check is None:
        raise HTTPException(status_code=404, detail="Policy check not found")
    return run, caps, check


def _can_override(caps: set) -> bool:
    return cap.can_override(caps)


@router.get("/runs/{run_id}/policy-checks")
async def list_policy_checks(
    request: Request,
    run_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """A run's policy checks: OPA first, then the security scan."""
    run_uuid = parse_id(run_id, "run-", detail="Run not found")
    run, caps = await _run_and_caps(db, user, run_uuid, request=request)
    checks = await policy_check_service.list_checks(db, run)
    can_override = _can_override(caps)
    data = [_check_json(c, can_override=can_override) for c in checks]
    page, meta = paginate(data, request)
    return JSONResponse(content={"data": page, "meta": meta})


@router.get("/policy-checks/{check_id}")
async def show_policy_check(
    request: Request,
    check_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    _, caps, check = await _check_for(db, user, check_id, request=request)
    return JSONResponse(content={"data": _check_json(check, can_override=_can_override(caps))})


@router.get("/policy-checks/{check_id}/output")
async def policy_check_output(
    request: Request,
    check_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    """What the check found, as the CLI prints it."""
    _, _, check = await _check_for(db, user, check_id, request=request)
    return PlainTextResponse(check.output + "\n")


@router.post("/policy-checks/{check_id}/actions/override")
async def override_policy_check(
    request: Request,
    check_id: str = Path(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Override a soft-failed check, then move the run on at once.

    Re-driving here rather than at the next reconciler tick matters to the CLI:
    straight after overriding it reads the run and applies only if the run is
    confirmable by then.
    """
    run, caps, check = await _check_for(db, user, check_id, request=request)
    require_override(caps)
    if not check.is_overridable:
        raise HTTPException(
            status_code=409,
            detail=f"Policy check is {check.status}; only a soft_failed check can be overridden",
        )

    gate = gate_override_service.CHECK_GATE[check.kind]
    result = await gate_override_service.override_gates(
        db,
        run,
        None,
        user,
        (gate,),
        caps=caps,
        origin="api",
        reason=await override_reason(request),
    )

    logger.info(
        "Policy check overridden",
        run_id=str(run.id),
        check=check.kind,
        overridden=result.records[gate],
        by=user.email,
    )
    check = await policy_check_service.get_check(db, run, check.kind)
    return JSONResponse(content={"data": _check_json(check, can_override=True)})
