"""Authenticated artifact download/upload endpoints for runner Jobs.

Runners authenticate with a short-lived runner token (HMAC-signed, scoped
to a single run). The token's run_id must match the path run_id.

Downloads return 302 redirects to presigned storage URLs.
Uploads accept raw bytes and write to storage directly.

Endpoints:
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/config         — download config archive
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/state           — download current state
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/plan-file       — download plan file
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/lock-file       — download .terraform.lock.hcl from plan
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/resolved-inventory — download the configure's inventory
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/plan-artifacts  — download plan-phase workspace diff tarball
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/plan-log        — upload plan log
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/plan-file       — upload plan file
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/lock-file       — upload .terraform.lock.hcl from plan
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/plan-artifacts  — upload plan-phase workspace diff tarball (streamed)
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/plan-json-output — upload plan JSON
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/apply-log       — upload apply log
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/state           — upload new state
    GET  /api/terrapod/v1/runs/{run_id}/artifacts/pulumi-deployment — a Pulumi stack, secrets opened
    PUT  /api/terrapod/v1/runs/{run_id}/artifacts/pulumi-deployment — a Pulumi stack after an update
"""

import asyncio
import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser, get_current_user, require_runner_for_run
from terrapod.api.ids import parse_id
from terrapod.api.upload_stream import file_chunks, read_file_bytes, stream_to_tempfile
from terrapod.config import settings
from terrapod.db.models import Run, StateVersion, Workspace
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services import host_results_service, run_events
from terrapod.services.plan_resource_list import build_resource_list, strict_sensitive_literals
from terrapod.services.plan_summary import summarize_plan_json
from terrapod.storage import get_storage
from terrapod.storage.keys import (
    apply_log_key,
    config_version_key,
    configure_log_key,
    cost_estimate_key,
    host_events_key,
    host_events_large_key,
    lock_file_key,
    plan_artifacts_key,
    plan_json_output_key,
    plan_log_key,
    plan_output_key,
    resolved_inventory_key,
    state_key,
)

router = APIRouter(tags=["run-artifacts"])
#: The Pulumi hand-over routes (#1576), mounted only when the Pulumi engine is
#: on — absent, not present-and-404ing, like every other Pulumi surface (#1429).
pulumi_router = APIRouter(tags=["run-artifacts"])
logger = get_logger(__name__)


async def _get_run(run_id: str, db: AsyncSession) -> Run:
    """Get a run by id, in either spelling."""
    run = await db.get(Run, parse_id(run_id, "run-", detail="Run not found"))
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


def _read_state_metadata(path: str) -> tuple[int, str, str, str]:
    """Read (serial, lineage, md5, sha256) from a state file on disk.

    Runs in a worker thread (CLAUDE.md #13): the hashes are computed over
    the full state and `json.load` parses it, both of which would block the
    event loop on a multi-MB state if run inline. The file lives on the
    ephemeral PVC, never in the worker heap.

    md5 is kept for the TFE/go-tfe state-version contract; sha256 is the
    hash used for the divergence equality check (an md5 collision must not
    suppress a genuine divergence flag). Both are computed in one pass.
    """
    h_md5 = hashlib.md5()  # noqa: S324  # nosemgrep: insecure-hash-algorithm-md5
    h_sha = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h_md5.update(buf)
            h_sha.update(buf)
    with open(path, "rb") as fh:
        state_data = json.load(fh)
    serial = state_data.get("serial", 0)
    lineage = state_data.get("lineage", "")
    return serial, lineage, h_md5.hexdigest(), h_sha.hexdigest()


def _summarize_plan_file(path: str) -> dict | None:
    """Read a plan-JSON tempfile and summarise it (worker thread).

    `summarize_plan_json` parses the JSON, which would block the event loop
    on a multi-MB plan; the file lives on the ephemeral PVC, not the heap.
    """
    with open(path, "rb") as fh:
        return summarize_plan_json(fh.read())


def _resource_list_from_file(path: str, secrets: list[str]) -> dict | None:
    """Read a plan-JSON tempfile and build the bounded, redacted resource list.

    A worker-thread twin of `_summarize_plan_file`, for the same reason: the
    parse and the redaction walk the whole plan.
    """
    with open(path, "rb") as fh:
        return build_resource_list(fh.read(), secrets)


async def _plan_resources(run: Run, db: AsyncSession, tmp_path: str) -> dict | None:
    """The list of resources this plan changes, or None to record nothing.

    **Fails closed.** The list carries VALUES, which a pull request makes public,
    so it is only built when the workspace's own sensitive variable values can be
    resolved to scrub alongside the ones the plan marks. If they cannot, nothing
    is recorded: a comment without the list is the safe way to be wrong, and a
    list with the backstop missing is not. The counts, the upload and the plan
    are unaffected either way.

    Uses a STRICT resolver, not the summariser's. That one swallows its own
    failures and returns `[]`, which is right for a best-effort prompt redaction
    and would here mean "record the list with the backstop silently missing". It
    resolves phase-blind (#2189), as the summariser's does.
    """
    if run.vcs_pull_request_number is None and not run.vcs_commit_sha:
        return None  # Neither a PR number nor a commit, so no pull request can show it.
    try:
        # A savepoint, so a database error here rolls back only the lookup and
        # the session the upload commits on stays usable.
        async with db.begin_nested():
            secrets = await strict_sensitive_literals(db, run)
        return await asyncio.to_thread(_resource_list_from_file, tmp_path, secrets)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning(
            "plan_json_output.resource_list_skipped",
            run_id=str(run.id),
            error=str(exc),
        )
        return None


# A best-effort notification must not be able to outlive the request it rides
# on. `publish_event` awaits `redis.publish`, and the client is built with no
# `socket_timeout` (`redis/client.py`), so a blackholed Redis blocks forever --
# and both callers' `except Exception` cannot catch a hang, only a failure.
# Bounding it here keeps the stated contract: the browser misses one event and
# waits for the next, instead of the runner's artifact upload stalling. Chosen
# rather than a socket timeout on the shared client, which would change every
# Redis call in the process and is not a patch-release change.
# STRICTLY under the tightest client deadline on any route that publishes.
# `resource_profile.post_profile` uses `httpx.Timeout(5.0, connect=2.0)` with a
# single attempt and no retry, so a 5s bound here equalled the deadline it was
# meant to protect: the handler could not return before the runner gave up,
# which is a guaranteed spurious failure and a stall on the Job's exit path
# rather than a safeguard. The other publishing routes go through
# `uploads._client_for` at `upload_timeout_seconds` (60s default) with retries,
# so 2s is comfortably under all three. Pinned against the real minimum by
# `test_the_bound_is_under_the_tightest_client_deadline`.
_PUBLISH_TIMEOUT_SECONDS = 2.0


async def _publish_log_updated(workspace_id: str, run_id: str, phase: str) -> None:
    """Notify the UI that a fresh log artifact landed in storage.

    The runner's EXIT trap uploads the authoritative final log to storage
    AFTER it POSTs plan-result / apply-result and the run has already
    transitioned to a terminal state. Without this notification the UI
    sits on the last Redis-snapshot it fetched mid-flight: `_serve_log`
    correctly omits ETX on the Redis path so polling stays open, but the
    UI only triggers a re-fetch when a `log_updated` event arrives. The
    mid-flight listener `upload_log_stream` emits one per chunk; without
    a corresponding emit here, the trailing bytes from the EXIT trap are
    invisible until the user hits Refresh.
    """
    try:
        from terrapod.redis.client import RUN_EVENTS_PREFIX, publish_event

        # The shape comes from `services/run_events.py`, which the service layer
        # also publishes from -- deferred, because its callers commit much later.
        # Shared so the two cannot drift (#2720).
        payload = run_events.log_updated_payload(
            workspace_id=workspace_id, run_id=run_id, phase=phase
        )
        await asyncio.wait_for(
            publish_event(f"{RUN_EVENTS_PREFIX}{workspace_id}", payload),
            timeout=_PUBLISH_TIMEOUT_SECONDS,
        )
    except Exception:
        # Match upload_log_stream: SSE publishing failures must never break
        # an in-flight artifact upload. Worst case we fall back to the old
        # behaviour (UI waits until next event or manual refresh).
        logger.debug("Failed to publish log_updated after artifact upload")


async def _publish_run_updated(workspace_id: str, run_id: str, changed: str) -> None:
    """Notify the UI that a run's own columns changed outside a transition.

    The run detail page refetches the run on exactly one event after mount --
    `run_status_change`. But three uploads write columns the page renders and
    change no status, and on the Terraform path two of them arrive AFTER the
    `plan-result` POST that drove the transition:

        the plan-result POST            -> complete_plan -> run_status_change
        _enqueue_plan_json_followups    -> the five resource_* counts
        upload_cost_estimate            -> has_cost_estimate + the cached totals
        record_resource_profile         -> the peak-usage columns

    in that order on the Terraform path -- named rather than cited by line,
    because the numbers differ per release line and go stale on the first
    carry, while the ORDER is the claim. The cited lines were already wrong
    here: they pointed at a `) -> Response:`, a docstring line and a blank
    line, and named an `upload_plan_json` this line does not have.

    So `loadRun()` ran against a row whose numbers had not arrived, and nothing
    ran again: the Overview's Changes and Cost cards stayed empty until the
    operator reloaded the page (#2119). The cost one is measured at roughly 14
    seconds after plan-result -- see the comment on the PR status-comment
    refresh in `upload_cost_estimate`, which exists for this same lateness and
    updates the pull request while telling the browser nothing.

    A distinct event rather than reusing `run_status_change`: no status
    changed, and the page keys on that name to drive log followers and phase
    transitions. `changed` names what moved, so a consumer can be selective
    without parsing the run.

    Publishing failures are swallowed for the reason `_publish_log_updated`
    gives: an SSE hiccup must never fail an in-flight artifact upload. The
    fallback is the old behaviour -- the UI waits for the next event.
    """
    try:
        from terrapod.redis.client import RUN_EVENTS_PREFIX, publish_event

        payload = run_events.run_updated_payload(
            workspace_id=workspace_id, run_id=run_id, changed=changed
        )
        await asyncio.wait_for(
            publish_event(f"{RUN_EVENTS_PREFIX}{workspace_id}", payload),
            timeout=_PUBLISH_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug("Failed to publish run_updated after artifact upload")


# ── Downloads (302 redirect to presigned GET URL) ────────────────────────


@router.get("/runs/{run_id}/artifacts/config")
async def download_config(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Download the configuration archive for a run."""
    # No phase: both phases download the configuration tarball.
    require_runner_for_run(user, run_id)
    run = await _get_run(run_id, db)

    if not run.configuration_version_id:
        raise HTTPException(status_code=404, detail="No configuration version")

    storage = get_storage()
    key = config_version_key(str(run.workspace_id), str(run.configuration_version_id))
    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


@router.get("/runs/{run_id}/artifacts/state")
async def download_state(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the current state for the run's workspace."""
    # No phase: the plan reads state to refresh, the apply to apply onto.
    require_runner_for_run(user, run_id)
    run = await _get_run(run_id, db)

    result = await db.execute(
        select(StateVersion)
        .where(StateVersion.workspace_id == run.workspace_id)
        .order_by(StateVersion.serial.desc())
        .limit(1)
    )
    sv = result.scalar_one_or_none()
    if sv is None:
        raise HTTPException(status_code=404, detail="No state version")

    storage = get_storage()
    key = state_key(str(run.workspace_id), str(sv.id))

    # When app-layer state encryption is on (#635) the object is ciphertext, so a
    # presigned redirect would hand the runner an unreadable blob — proxy it
    # through the API and decrypt instead. When off keep the zero-copy presigned
    # redirect: no behaviour change for the common case.
    #
    # The branch is on `enabled`, NOT on `state_encryption_active()`, and that
    # difference is load-bearing. `state_enabled: false` (#2832) turns state
    # writes off while leaving the columns encrypted, and it is a supported
    # STEADY STATE rather than a migration — so a deployment that once wrote
    # state with encryption on still holds TPENC1 ciphertext for every earlier
    # state version. Gating on the write predicate would redirect the runner
    # straight at one of those, and `tofu` cannot parse it. Every other state
    # read in the tree calls `decrypt_state_bytes` unconditionally for the same
    # reason; this was the one exception. Proxying costs the zero-copy redirect
    # whenever encryption is configured at all, which is the trade the comment
    # above already makes — and `decrypt_state_bytes` branches on the blob's own
    # TPENC1 magic, so newly written plaintext passes through unchanged.
    from terrapod.crypto.service import get_encryption
    from terrapod.crypto.state import decrypt_state_bytes

    if get_encryption().enabled:
        data = await decrypt_state_bytes(await storage.get(key))
        return Response(content=data, media_type="application/octet-stream")

    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


@router.get("/runs/{run_id}/artifacts/plan-file")
async def download_plan_file(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Download the plan file from the plan phase."""
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = plan_output_key(str(run.workspace_id), str(run.id))
    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


@router.get("/runs/{run_id}/artifacts/resolved-inventory")
async def download_resolved_inventory(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Download the inventory this configure run targets (#2021).

    `phase="configure"` rather than `"apply"`: a plan-phase token has no use
    for it, and the phase binding is what stops a run's plan-phase credential
    reaching an artifact only its configure needs. `require_runner_for_run`
    carries the `run_id` scoping, so another run's token is refused here as it
    is on every neighbour.

    The object is written at run creation, so a 404 from the presigned URL means
    the resolution genuinely produced nothing to store -- which cannot happen
    for a configure run, because creation refuses rather than storing nothing.
    An empty inventory is a stored empty document, not an absent object.
    """
    require_runner_for_run(user, run_id, phase="configure")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = resolved_inventory_key(str(run.workspace_id), str(run.id))
    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


@router.get("/runs/{run_id}/artifacts/lock-file")
async def download_lock_file(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Download the `.terraform.lock.hcl` produced by the plan-phase init.

    Carried into the apply phase so apply's `terraform init` resolves to
    the same provider versions plan used, rather than re-evaluating the
    version constraint and potentially picking up a newer matching
    version published in the plan→apply window. See #306.

    The runner treats a 404/non-2xx here as a warning, not an error — the
    apply phase still works (with the today-behaviour drift risk) when
    the plan ran on an older runner that didn't upload a lock file.
    """
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = lock_file_key(str(run.workspace_id), str(run.id))
    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


# ── Uploads (receive body, write to storage) ─────────────────────────────


@router.put("/runs/{run_id}/artifacts/configure-log")
async def upload_configure_log(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the configure (Ansible) log (#1988).

    Phase-bound to `configure`, so a plan-phase or apply-phase token cannot
    write here -- the same rule the two sibling routes apply, and the reason a
    third route exists rather than a `{phase}` parameter: the phase is part of
    what the token authorises, not a value the caller chooses.

    **Every configure's log, composite or standalone.** This used to say a
    composite's output goes to `apply-log` instead; it never did (corrected
    2026-10-23, #2144). One Job runs one phase, so a composite has its own
    configure Job and `log_artifact_phase` is `configure` for it too. See
    `configure_log_key`, and `run_reconciler`, which relies on the two keys
    being distinct.
    """
    require_runner_for_run(user, run_id, phase="configure")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = configure_log_key(str(run.workspace_id), str(run.id))
    # Streamed for the same reason as the other two: a playbook over a large
    # inventory produces a lot of output, and buffering it is rule 14's hazard.
    await storage.put_stream(key, request.stream())
    await _publish_log_updated(str(run.workspace_id), str(run.id), "configure")
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/host-events")
async def upload_host_events(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload a configure's per-host event stream and ingest its rows (#1928).

    Phase-bound to `configure` for the same reason as the configure log: the
    phase is part of what the token authorises rather than a value the caller
    picks. A plan-phase token cannot write here.

    Streamed to storage first and parsed afterwards, never buffered: the body is
    megabytes at fleet scale (rule 14), and the ingest reads it back one line at
    a time rather than loading a document (rule 13).

    **An ingest failure does not fail the upload.** The object is already stored
    by then, so the events are not lost and a later re-upload or a read of the
    object still has them; answering non-2xx would make the runner retry a PUT
    that already succeeded. The failure is logged.
    """
    require_runner_for_run(user, run_id, phase="configure")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = host_events_key(str(run.workspace_id), str(run.id))
    await storage.put_stream(key, request.stream())

    try:
        hosts, events = await host_results_service.ingest(db, run)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        await db.rollback()
        logger.warning(
            "stored the host-event stream but could not ingest it",
            run_id=str(run.id),
            error=str(exc),
        )
        return Response(status_code=204)
    await db.commit()
    await _publish_run_updated(str(run.workspace_id), str(run.id), "host-results")
    logger.info("host events ingested", run_id=str(run.id), hosts=hosts, events=events)
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/host-events-large")
async def upload_host_events_large(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the oversized payloads the event stream references by id (#1928).

    Its own route rather than a second body on the one above, because it is a
    second object with its own retention key -- and because it is frequently
    absent: a run with no payload over the spill threshold writes nothing here,
    which is the normal case.
    """
    require_runner_for_run(user, run_id, phase="configure")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = host_events_large_key(str(run.workspace_id), str(run.id))
    await storage.put_stream(key, request.stream())
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/plan-log")
async def upload_plan_log(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the plan log."""
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = plan_log_key(str(run.workspace_id), str(run.id))
    # Stream straight to storage — plan logs can be large; never buffer the
    # whole body in the API's RAM (rule 14).
    await storage.put_stream(key, request.stream())
    await _publish_log_updated(str(run.workspace_id), str(run.id), "plan")
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/plan-file")
async def upload_plan_file(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the plan file."""
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = plan_output_key(str(run.workspace_id), str(run.id))
    # Stream the (potentially large) binary plan straight to storage (rule 14).
    await storage.put_stream(key, request.stream())
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/lock-file")
async def upload_lock_file(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the `.terraform.lock.hcl` produced by the plan-phase init.

    See `download_lock_file` for the rationale. The runner treats this
    upload as best-effort — a failure here just means the apply phase
    falls back to re-resolving providers (today's behaviour).
    """
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = lock_file_key(str(run.workspace_id), str(run.id))
    await storage.put_stream(key, request.stream())
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/plan-json-output")
async def upload_plan_json_output(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the structured JSON plan output (`tofu show -json tfplan`).

    Sets `runs.has_json_output = true` so plan responses can advertise
    the read URL with confidence (errored / older / failed-upload runs
    leave the flag at its default `false`).
    """
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    # Stream the plan JSON to a capped tempfile on the ephemeral PVC instead
    # of buffering it with `await request.body()` — plan JSON can be many MB
    # and would OOM the API pod on a large plan (CLAUDE.md #14). The summary
    # parse reads the tempfile back in a worker thread (#13).
    tmp_path, body_bytes = await stream_to_tempfile(request, suffix=".plan.json")
    try:
        storage = get_storage()
        key = plan_json_output_key(str(run.workspace_id), str(run.id))
        # Order matters: write storage first, then flip the flag. If the
        # commit fails after a successful upload, the artifact is reachable
        # only via retention sweep — annoying, but better than the reverse,
        # which would advertise a URL pointing at nothing.
        await storage.put_stream(key, file_chunks(tmp_path), content_type="application/json")
        run.has_json_output = True
        # Parse the plan in a thread (reading the tempfile, never the raw
        # request body) so a multi-MB JSON doesn't block the event loop. A
        # parse failure leaves the count columns null — the download URL is
        # still served, just no UI summary.
        summary = await asyncio.to_thread(_summarize_plan_file, tmp_path)
        # Which resources those counts are about, for the PR status comment.
        # Recorded here, once, already bounded and redacted, so the comment
        # never has to read the plan.
        run.plan_resources = await _plan_resources(run, db, tmp_path)
        if summary is not None:
            run.resource_additions = summary["additions"]
            run.resource_changes = summary["changes"]
            run.resource_destructions = summary["destructions"]
            run.resource_replacements = summary["replacements"]
            run.resource_imports = summary["imports"]
            conditional_auto_apply = True
        else:
            # Counts unknown, so the plan's shape is unknown: a conditional
            # auto-apply must not run. Leaving it `planned` is the point.
            conditional_auto_apply = False
            logger.warning(
                "plan_json_output.summary_unparseable",
                run_id=str(run.id),
                workspace_id=str(run.workspace_id),
                body_bytes=body_bytes,
            )
        await db.commit()
        # Conditional auto-apply (#1274) decides HERE, not in `complete_plan`:
        # this is the first point at which the plan's shape is known, because
        # the runner POSTs plan-result (which drives complete_plan) before it
        # uploads this JSON. A run whose counts didn't parse is left alone —
        # the helper treats unknown shape as "do not auto-apply".
        if conditional_auto_apply:
            from terrapod.services import run_service

            await run_service.evaluate_conditional_auto_apply(db, run)
        return await _enqueue_plan_json_followups(run, db)
    finally:
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass


async def _enqueue_plan_json_followups(run: Run, db: AsyncSession) -> Response:
    """Fire the AI-summary + drift-completion triggers after plan-JSON lands.

    Split out of `upload_plan_json_output` so the streamed-tempfile
    try/finally stays compact. Both triggers re-fire here (rather than from
    `run_service.transition_run`) to close the race where the runner POSTs
    plan-result before uploading plan-json-output.
    """
    # AI plan summariser (#401) — enqueue the `plan_summary` kind now
    # that the JSON is actually in storage. Previously this fired from
    # run_service.transition_run on the planned transition, which
    # raced the runner: transition_run runs on the plan-result POST,
    # which the runner sends BEFORE uploading plan-json-output. The
    # summariser would then hit "Object not found" half the time and
    # write status='errored'. Firing here closes the race — by the
    # time the trigger is enqueued the storage put + db commit have
    # both succeeded. Failure-analysis kind still fires from
    # transition_run on errored runs (no JSON involved).
    if settings.ai_summary.enabled:
        try:
            from terrapod.services.scheduler import enqueue_trigger
            from terrapod.services.summariser import mark_summary_queued

            await enqueue_trigger(
                "ai_plan_summary",
                {"run_id": str(run.id), "kind": "plan_summary"},
                dedup_key=f"aisum:{run.id}:plan_summary",
                dedup_ttl=300,
            )
            # Placeholder row so the summary endpoint stops 404ing the moment
            # the work exists, rather than only once a consumer picks it up
            # (#1295). Written after the enqueue so a failed enqueue leaves no
            # row: a summary stuck at `pending` forever would be a worse lie
            # than the 404 it replaces. Insert-if-absent, so if a consumer has
            # already finished — entirely possible now the AI lane runs several
            # at once — the real result stands.
            await mark_summary_queued(db, run_id=run.id, kind="plan_summary")
            await db.commit()
        except Exception as e:
            logger.debug("Failed to enqueue ai_plan_summary after upload", error=str(e))

    # Drift-ignore classifier (#482) — same race as the AI summariser.
    # `handle_drift_run_completed` fires from run_service.transition_run
    # on the `planned` transition, which the runner POSTs BEFORE
    # uploading plan-json-output. So when a workspace has
    # `drift_ignore_rules` configured, that first pass finds
    # `has_json_output == False`, can't fetch the plan to classify, and
    # conservatively leaves drift_status = "drifted". Re-enqueue the
    # completion handler now that the JSON is committed; it re-runs with
    # `has_json_output == True` and the classifier flips drift_status to
    # "no_drift" when every change matches a rule. Distinct dedup key so
    # this re-trigger isn't swallowed by the transition-time enqueue's
    # `drift:{run_id}` dedup window. Only drift runs need this; normal
    # runs don't touch drift_status.
    if run.is_drift_detection:
        try:
            from terrapod.services.scheduler import enqueue_trigger

            await enqueue_trigger(
                "drift_run_completed",
                {"run_id": str(run.id), "workspace_id": str(run.workspace_id)},
                dedup_key=f"drift_postjson:{run.id}",
                dedup_ttl=300,
            )
        except Exception as e:
            logger.debug("Failed to re-enqueue drift completion after upload", error=str(e))

    # PR status comment (#282) — the third case of the same race. The
    # comment's Plan column reports the add/change/destroy counts, and those
    # are written by THIS request, after the plan-result POST that drove
    # `complete_plan`. A comment rendered at plan-result time therefore reads
    # "changes" forever, whatever the counts turned out to be. Its own dedup
    # reason, for the same purpose as `drift_postjson` above.
    from terrapod.services import vcs_status_comment

    await vcs_status_comment.refresh_for_run(db, run, "counts")

    # And the fourth case of that same race, which had no handler at all: the
    # run page's Changes card reads these counts, and the page refetches only
    # on a status change -- which happened before this request (#2119).
    await _publish_run_updated(str(run.workspace_id), str(run.id), "plan-json")

    return Response(status_code=204)


@dataclass(frozen=True)
class _CostSummary:
    """The figures cached on the run from a `cost_estimate.json`.

    `monthly_*` is the projected spend of the planned state; `diff_*` is the
    delta this run introduces (positive adds, negative removes), which the
    engine already computes. Caching the delta means the PR status comment can
    read it rather than re-deriving a value that cannot change once the plan
    has finished.
    """

    currency: str | None
    monthly_min: float | None
    monthly_max: float | None
    diff_min: float | None
    diff_max: float | None


def _summarize_cost_file(path: str) -> _CostSummary | None:
    """Read the cached figures from a cost_estimate.json.

    Reads + parses on disk (never the raw request body) so it can run in a
    worker thread off the event loop. Returns None on any parse/shape error —
    the artifact is still stored and served; only the cached figures are
    skipped. A payload with no `diff` block (anything written before the delta
    was cached) still yields the totals, with the delta left None.
    """

    def _f(block: dict, key: str) -> float | None:
        value = block.get(key)
        return float(value) if value is not None else None

    try:
        with open(path) as fh:
            data = json.load(fh)
        total = data.get("total") or {}
        diff = data.get("diff") or {}
        currency = data.get("currency")
        return _CostSummary(
            currency=currency if isinstance(currency, str) else None,
            monthly_min=_f(total, "min"),
            monthly_max=_f(total, "max"),
            diff_min=_f(diff, "min"),
            diff_max=_f(diff, "max"),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


@router.put("/runs/{run_id}/artifacts/cost-estimate")
async def upload_cost_estimate(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the run's cost estimate (`cost_estimate.json`, #871).

    Produced by the runner from the plan JSON via the native cost engine. Sets
    `runs.has_cost_estimate = true` (gating the Cost tab + download URL) and
    caches the plan-total monthly range for cheap list display. Advisory: a
    parse failure still stores the artifact, just without the cached totals.
    """
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    # Small artifact (bounded by resource count) but streamed to a tempfile for
    # consistency with the other artifact uploads; parsed in a thread (#13).
    tmp_path, _body_bytes = await stream_to_tempfile(request, suffix=".cost.json")
    try:
        storage = get_storage()
        key = cost_estimate_key(str(run.workspace_id), str(run.id))
        # Storage first, then the flag (same order as plan-json): a commit
        # failure after upload leaves an orphan artifact, never an advertised
        # URL pointing at nothing.
        await storage.put_stream(key, file_chunks(tmp_path), content_type="application/json")
        run.has_cost_estimate = True
        totals = await asyncio.to_thread(_summarize_cost_file, tmp_path)
        if totals is not None:
            run.cost_currency = totals.currency
            run.cost_monthly_min = totals.monthly_min
            run.cost_monthly_max = totals.monthly_max
            run.cost_diff_min = totals.diff_min
            run.cost_diff_max = totals.diff_max
        else:
            logger.warning(
                "cost_estimate.summary_unparseable",
                run_id=str(run.id),
                workspace_id=str(run.workspace_id),
            )
        await db.commit()
        # AI cost narrative (#871) — enqueue the enhancement now that the
        # estimate is in storage and the flag is committed. Rides the same
        # switch as the plan summary; best-effort, deduped per run. The handler
        # re-checks the flag + workspace mode, so a disabled workspace no-ops.
        if settings.ai_summary.enabled:
            try:
                from terrapod.services.scheduler import enqueue_trigger

                await enqueue_trigger(
                    "ai_cost_summary",
                    {"run_id": str(run.id)},
                    dedup_key=f"aicost:{run.id}",
                    dedup_ttl=300,
                )
            except Exception as e:
                logger.debug("Failed to enqueue ai_cost_summary after upload", error=str(e))
        # PR status comment (#282) — the Cost column reads the delta cached
        # just above. This upload is the last of the three the runner sends
        # (measured: ~14s after the plan-result POST), so without a refresh
        # here the comment reports a cost of "—" on every run that has one.
        from terrapod.services import vcs_status_comment

        await vcs_status_comment.refresh_for_run(db, run, "cost")
        # The browser needs the same refresh the comment just got (#2119) --
        # the Cost card and the Cost tab both read what this request wrote.
        await _publish_run_updated(str(run.workspace_id), str(run.id), "cost-estimate")
        return Response(status_code=204)
    finally:
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass


@router.put("/runs/{run_id}/artifacts/apply-log")
async def upload_apply_log(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the apply log."""
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = apply_log_key(str(run.workspace_id), str(run.id))
    # Stream straight to storage — apply logs can be large (rule 14).
    await storage.put_stream(key, request.stream())
    await _publish_log_updated(str(run.workspace_id), str(run.id), "apply")
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/state")
async def upload_state(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload new state after apply.

    Parses the uploaded state JSON, creates a StateVersion record, and
    stores the state at the canonical key so that subsequent plans can
    find it via the standard state download path.
    """
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)

    # A plan-only run does not write state. `require_runner_for_run` proves the
    # caller holds THIS run's token and nothing more, so without this a
    # speculative pull-request plan could push a state version and have it
    # become the workspace's canonical state — the run's own token is all it
    # takes, and a speculative run is exactly the kind a stranger's pull
    # request creates.
    #
    # The Pulumi route in this file has carried the same guard since it was
    # written (`upload_pulumi_deployment`); the Terraform route never got it.
    if run.plan_only:
        raise HTTPException(
            status_code=409,
            detail="A plan-only run does not write state",
        )

    # Stream the state body to a capped tempfile on the ephemeral PVC rather
    # than buffering it in the worker heap — runner state uploads can be
    # multi-MB and `await request.body()` would accumulate the whole thing in
    # RAM, OOM-killing the API pod on a large state (CLAUDE.md #14). Metadata
    # (serial/lineage/md5) is then read back off the event loop (#13).
    tmp_path, state_size = await stream_to_tempfile(request, suffix=".state.json")
    try:
        try:
            serial, lineage, md5, sha256 = await asyncio.to_thread(_read_state_metadata, tmp_path)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid state JSON") from exc

        return await _persist_runner_state(
            db, run, run_id, tmp_path, state_size, serial, lineage, md5, sha256
        )
    finally:
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass


async def _latest_state_version(db: AsyncSession, workspace_id: uuid.UUID) -> StateVersion | None:
    """The workspace's head state version, by serial.

    Defined here rather than carried from the 2.x line, where the same helper
    exists but was introduced by Pulumi work this line does not have. The query
    is engine-agnostic and deliberately identical to it, so the two converge
    rather than drift.
    """
    return (
        await db.execute(
            select(StateVersion)
            .where(StateVersion.workspace_id == workspace_id)
            .order_by(StateVersion.serial.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _persist_runner_state(
    db: AsyncSession,
    run: Run,
    run_id: str,
    tmp_path: str,
    state_size: int,
    serial: int,
    lineage: str,
    md5: str,
    sha256: str,
) -> Response:
    """Divergence check + StateVersion insert + stream-to-storage for a state upload.

    Split out of `upload_state` so the streamed-tempfile lifecycle (the
    caller's try/finally) stays small and the parsing/divergence logic reads
    linearly. The tempfile at `tmp_path` is owned by the caller.
    """
    # Lineage identifies the state FILE; serial identifies a revision within it.
    # A state carrying a different lineage is not a later revision of this
    # workspace's state, it is somebody else's state — so serial ordering says
    # nothing useful about it and accepting it would replace the workspace's
    # history wholesale. The column has been stored since state versions existed
    # and was never once compared.
    #
    # Compared only when BOTH sides are non-empty: the column defaults to "" and
    # legacy rows predate it being populated, so a strict comparison would
    # refuse every upload on a workspace whose head was written before then.
    latest = await _latest_state_version(db, run.workspace_id)
    # `latest.lineage` is relaxed because the column defaults to "" and legacy rows
    # predate it being populated. The UPLOADED lineage is NOT relaxed: terraform and
    # tofu always write one, so an empty value is not a legacy artefact — it is the
    # one input an attacker controls, and treating it as "skip the check" turned the
    # guard off for exactly the caller it exists to stop.
    if latest is not None and latest.lineage and latest.lineage != lineage:
        raise HTTPException(
            status_code=409,
            detail=(
                "State lineage does not match the recorded state for this "
                "workspace. This state belongs to a different state file."
            ),
        )

    # tofu/terraform does NOT bump the state serial when an apply leaves the
    # persisted state byte-identical to the prior state. This happens whenever a
    # resource carries a *perpetual phantom diff* — write-only attributes that are
    # re-sent on every apply (e.g. auth0 client secrets), values the provider
    # normalises, etc. The plan reports "1 changed", the apply calls the provider's
    # Update, but the resulting state equals the prior state, so the serial is
    # unchanged. That is NOT a divergence: the API's state already matches the
    # state the runner holds. Treat an identical (same serial + same md5) upload as
    # an idempotent no-op success rather than flagging state-diverged.
    #
    # Only a *different* state body at an already-recorded serial is a genuine
    # conflict (two distinct states claiming the same serial → real divergence) →
    # 409. The IntegrityError catch on the INSERT below closes the race window
    # where a concurrent upload inserts between our SELECT and INSERT.
    _existing_serial_msg = (
        f"State serial {serial} already exists for this workspace with different "
        "content. The runner's post-apply state diverged from the recorded state "
        "at this serial."
    )
    existing = (
        await db.execute(
            select(StateVersion).where(
                StateVersion.workspace_id == run.workspace_id,
                StateVersion.serial == serial,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        # Prefer the collision-resistant sha256 for the equality check; an md5
        # collision must not be able to make two distinct states compare equal
        # and suppress a genuine divergence flag. Fall back to md5 only when the
        # existing row predates the sha256 column (legacy rows have sha256 == "").
        if existing.sha256:
            states_match = existing.sha256 == sha256
        else:
            states_match = existing.md5 == md5
        if states_match:
            # Serial-neutral no-op apply: state is provably identical. Clear any
            # stale divergence flag and return success so the runner does NOT
            # signal state-diverged and the run transitions to applied.
            ws = await db.get(Workspace, run.workspace_id)
            if ws and ws.state_diverged:
                ws.state_diverged = False
                await db.commit()
            logger.info(
                "state_upload_noop_serial_unchanged",
                run_id=run_id,
                workspace_id=str(run.workspace_id),
                serial=serial,
            )
            return Response(status_code=200)
        raise HTTPException(status_code=409, detail=_existing_serial_msg)

    # Serial must move forward. The block above owns the equal-serial cases (an
    # identical body is an idempotent no-op; a different one is divergence), so
    # what is left here is a serial that does not yet exist — and a state
    # claiming a serial BELOW the recorded head would quietly become the head,
    # because the download path serves the highest serial. A forward gap is
    # allowed: terraform normally increments by one, but a gap is not evidence
    # of anything wrong, where going backwards always is.
    if latest is not None and serial < latest.serial:
        raise HTTPException(
            status_code=409,
            detail=(
                f"State serial {serial} is behind the recorded serial "
                f"{latest.serial} for this workspace."
            ),
        )

    # Create StateVersion record
    sv = StateVersion(
        workspace_id=run.workspace_id,
        serial=serial,
        lineage=lineage,
        md5=md5,
        sha256=sha256,
        state_size=state_size,
        run_id=run.id,
        created_by=run.created_by or None,
    )
    db.add(sv)
    try:
        await db.flush()
    except IntegrityError:
        # Race: another upload inserted the same (workspace_id, serial)
        # between our SELECT and INSERT. Roll back so the session is
        # usable for any caller-side cleanup, then return 409.
        await db.rollback()
        raise HTTPException(status_code=409, detail=_existing_serial_msg) from None

    # Store at canonical key (same format used by download_state). With state
    # encryption off (default) stream the tempfile straight into storage —
    # constant memory, never re-buffered. With it on (#635) the blob must be
    # enveloped first; read + encrypt off the event loop, then store the
    # ciphertext (md5/sha256/state_size above are over the plaintext, which the
    # divergence checks compare).
    from terrapod.crypto.state import encrypt_state_bytes, state_encryption_active

    storage = get_storage()
    key = state_key(str(run.workspace_id), str(sv.id))
    if state_encryption_active():
        plaintext = await asyncio.to_thread(read_file_bytes, tmp_path)
        await storage.put(
            key, await encrypt_state_bytes(plaintext), content_type="application/octet-stream"
        )
    else:
        await storage.put_stream(
            key, file_chunks(tmp_path), content_type="application/octet-stream"
        )

    # Clear state_diverged flag on successful state upload
    ws = await db.get(Workspace, run.workspace_id)
    if ws and ws.state_diverged:
        ws.state_diverged = False

    # This apply advanced the workspace state → any OTHER apply-capable planned
    # run now has a stale plan; auto-discard them (#647). The applying run itself
    # is not `planned`, but exclude it explicitly for clarity.
    from terrapod.services import run_service

    await run_service.discard_stale_plans_for_state_change(
        db, run.workspace_id, serial, exclude_run_id=run.id
    )

    await db.commit()
    logger.info(
        "state_version_created_from_runner",
        run_id=run_id,
        workspace_id=str(run.workspace_id),
        state_version_id=str(sv.id),
        serial=serial,
    )

    from terrapod.redis.client import publish_workspace_event

    # Bounded for the same reason as the two helpers above: these sit after
    # `db.commit()` on a RUNNER endpoint, `publish_workspace_event` swallows a
    # failure but cannot swallow a hang, and a stall on the state upload can
    # run into the SIGTERM grace window where a killed upload loses state.
    try:
        await asyncio.wait_for(
            publish_workspace_event(str(run.workspace_id), "state_version_created"),
            timeout=_PUBLISH_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug("Failed to publish workspace event within the bound")

    # Keep the break-glass index current (#1581): an agent-run apply is how most
    # workspaces' state changes, and this path used to leave the index stale.
    from terrapod.services import state_index_service

    if ws is not None:
        await state_index_service.record_latest_state(
            workspace_name=ws.name,
            workspace_id=run.workspace_id,
            state_version_id=sv.id,
            serial=serial,
        )

    return Response(status_code=204)


# ── Pulumi deployments (#1576) ───────────────────────────────────────────
# The hand-over pair an agent-mode Pulumi run used to be built on: the stack
# lived in a file backend inside the Job, came in through the first endpoint
# below at the start of the run, and went back through the second, once, after
# an update.
#
# **No agent run calls either of them any more.** #1881 points the runner at
# Terrapod's own Pulumi service backend, so the CLI reads and writes the stack
# through that surface as it goes and there is no hand-over left to make. They
# are kept all the same: retiring a published API surface is its own decision,
# with its own deprecation window, and is not something reversing the runner's
# backend gets to make on the way past. They remain a working way to lift a
# deployment out of a run and put one back, gated on the runner token for that
# run as they always were.

#: The serial of the state version a deployment download was read from. Whoever
#: downloaded it quotes it back on upload, so a state that moved meanwhile is
#: refused rather than silently overwritten. The runner used to mirror the
#: literal in its own `phases/state.py`, which cannot import this module, and a
#: test pinned the two; since #1881 there is no second copy, and the test pins
#: the name alone — a rename would break exactly the pre-#1881 runner images the
#: N-2 skew guarantee keeps working.
PULUMI_STATE_SERIAL_HEADER = "X-Terrapod-State-Serial"

#: The deployment-schema version `pulumi stack import` expects alongside a body.
_PULUMI_DEPLOYMENT_VERSION = 3


async def _pulumi_workspace(run: Run, db: AsyncSession) -> Workspace:
    ws = await db.get(Workspace, run.workspace_id)
    if ws is None or ws.engine != "pulumi":
        raise HTTPException(status_code=404, detail="Not a Pulumi workspace")
    return ws


async def _latest_state_version(db: AsyncSession, workspace_id: uuid.UUID) -> StateVersion | None:
    return (
        await db.execute(
            select(StateVersion)
            .where(StateVersion.workspace_id == workspace_id)
            .order_by(StateVersion.serial.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _load_deployment(workspace_id: uuid.UUID, sv: StateVersion) -> dict | None:
    """The stored deployment behind a state version.

    Storage and parse errors propagate. The service surface's reader treats them
    as "no state", which is survivable for a CLI that will just report an empty
    stack; for a runner it would mean previewing against nothing and proposing to
    create every resource that already exists.
    """
    from terrapod.crypto.state import decrypt_state_bytes

    raw = await get_storage().get(state_key(str(workspace_id), str(sv.id)))
    raw = await decrypt_state_bytes(raw)
    deployment = await asyncio.to_thread(json.loads, raw)
    return deployment if isinstance(deployment, dict) else None


def _pulumi_service_url(request: Request) -> str:
    """The canonical address of this deployment's Pulumi service surface."""
    base = settings.external_url or str(request.base_url)
    return f"{base.rstrip('/')}/api/v1/pulumi"


def _seal_uploaded_deployment(
    path: str, encrypt, provider: dict, workspace_id
) -> tuple[bytes, str, str]:  # type: ignore[no-untyped-def]
    """Parse an uploaded export and seal it for storage (worker thread).

    Returns the stored payload with its md5 and sha256. Raises ValueError for a
    body that is not `pulumi stack export` output, and `SealedSecretInUploadError`
    for one exported without `--show-secrets`.
    """
    from terrapod.services.pulumi_state_service import seal_secrets

    with open(path, "rb") as fh:
        doc = json.load(fh)
    deployment = doc.get("deployment") if isinstance(doc, dict) else None
    if not isinstance(deployment, dict):
        raise ValueError(
            "expected the output of `pulumi stack export`: an object with a `deployment`"
        )
    payload = json.dumps(seal_secrets(deployment, encrypt, provider, workspace_id)).encode()
    md5 = hashlib.md5(payload).hexdigest()  # noqa: S324  # nosemgrep: insecure-hash-algorithm-md5
    return payload, md5, hashlib.sha256(payload).hexdigest()


@pulumi_router.get("/runs/{run_id}/artifacts/pulumi-deployment")
async def download_pulumi_deployment(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The run's stack, with its secrets opened, ready for `pulumi stack import`.

    The body is `{"version": 3, "deployment": ...}`, the shape
    `pulumi stack import` reads, with no `secrets_providers` block — whoever
    imports it seals the stack under their own. Always 200 — a stack with no
    state answers `deployment: null` — so "nothing yet" can never be confused
    with a failed download.

    **The runner no longer calls this** (#1881): an agent run reads the stack
    through Terrapod's Pulumi service backend, one value at a time, and is never
    handed the whole deployment with its secrets opened. The route is kept
    because retiring it is a separate decision; see the section comment above.
    """
    from terrapod.crypto.service import get_encryption
    from terrapod.services.pulumi_state_service import UnreadableSecretsError, reveal_secrets

    # No phase: the preview and the update both read the stack.
    require_runner_for_run(user, run_id)
    run = await _get_run(run_id, db)
    ws = await _pulumi_workspace(run, db)

    sv = await _latest_state_version(db, ws.id)
    deployment = None
    if sv is not None:
        stored = await _load_deployment(ws.id, sv)
        if stored:
            try:
                deployment = await asyncio.to_thread(
                    reveal_secrets, stored, get_encryption().decrypt, ws.id
                )
            except UnreadableSecretsError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"This stack's secrets are sealed by the '{exc.provider}' secrets "
                        "provider, which Terrapod holds no key for, so an agent run cannot "
                        "read them. Move the stack back to Terrapod's own provider with "
                        "`pulumi stack change-secrets-provider default`, or run it in "
                        "local mode."
                    ),
                ) from None

    body = await asyncio.to_thread(
        json.dumps, {"version": _PULUMI_DEPLOYMENT_VERSION, "deployment": deployment}
    )
    return Response(
        content=body,
        media_type="application/json",
        headers={PULUMI_STATE_SERIAL_HEADER: str(sv.serial if sv else 0)},
    )


@pulumi_router.put("/runs/{run_id}/artifacts/pulumi-deployment")
async def upload_pulumi_deployment(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Store the stack as an update left it — `pulumi stack export --show-secrets`.

    `base-serial` is the serial the run imported (the download's
    `X-Terrapod-State-Serial`). The upload becomes the next state version only if
    that is still the latest, and is refused with 409 if anything else wrote the
    stack meanwhile: the Terraform upload's divergence check, keyed on the serial
    Terrapod issued because a Pulumi deployment carries none of its own. A retry
    of an upload that already landed is answered 200.

    **The runner no longer calls this** (#1881): an agent update checkpoints to
    the Pulumi service backend as it goes, and completing the update is what
    publishes the state version. See the section comment above for why the route
    is kept.
    """
    from terrapod.crypto.service import get_encryption
    from terrapod.services import run_service
    from terrapod.services.pulumi_state_service import (
        SealedSecretInUploadError,
        provider_of,
        service_provider,
    )

    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)
    ws = await _pulumi_workspace(run, db)
    if run.plan_only:
        raise HTTPException(status_code=409, detail="A plan-only run does not write state")
    try:
        base_serial = int(request.query_params.get("base-serial", ""))
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="base-serial is required: the serial of the state the run imported",
        ) from None

    latest = await _latest_state_version(db, ws.id)
    latest_serial = latest.serial if latest else 0
    if latest_serial != base_serial:
        if latest is not None and latest.run_id == run.id and latest_serial == base_serial + 1:
            # This run's own upload already landed; the runner is retrying a
            # response it never saw.
            return Response(status_code=200)
        raise HTTPException(
            status_code=409,
            detail=(
                f"The stack's state moved while this run held it: the run imported serial "
                f"{base_serial}, and serial {latest_serial} is now current."
            ),
        )

    prior = await _load_deployment(ws.id, latest) if latest is not None else None
    project, _, stack = ws.name.partition("::")
    provider = service_provider(
        provider_of(prior), url=_pulumi_service_url(request), project=project, stack=stack
    )

    tmp_path, _size = await stream_to_tempfile(request, suffix=".pulumi.json")
    try:
        try:
            payload, md5, sha256 = await asyncio.to_thread(
                _seal_uploaded_deployment, tmp_path, get_encryption().encrypt, provider, ws.id
            )
        except SealedSecretInUploadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except (ValueError, UnicodeDecodeError) as exc:
            # json.JSONDecodeError is a ValueError.
            raise HTTPException(status_code=400, detail=f"Invalid deployment: {exc}") from None
    finally:
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass

    sv = StateVersion(
        workspace_id=ws.id,
        serial=latest_serial + 1,
        md5=md5,
        sha256=sha256,
        state_size=len(payload),
        run_id=run.id,
        created_by=run.created_by or None,
    )
    db.add(sv)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="The stack's state moved while this run held it"
        ) from None

    from terrapod.crypto.state import encrypt_state_bytes

    await get_storage().put(
        state_key(str(ws.id), str(sv.id)),
        await encrypt_state_bytes(payload),
        content_type="application/octet-stream",
    )

    if ws.state_diverged:
        ws.state_diverged = False
    # Every site that writes a state version owes this call (#647).
    await run_service.discard_stale_plans_for_state_change(
        db, ws.id, sv.serial, exclude_run_id=run.id
    )
    await db.commit()
    logger.info(
        "pulumi_state_version_created_from_runner",
        run_id=run_id,
        workspace_id=str(ws.id),
        state_version_id=str(sv.id),
        serial=sv.serial,
    )

    from terrapod.redis.client import publish_workspace_event

    # Bounded for the same reason as the two helpers above: these sit after
    # `db.commit()` on a RUNNER endpoint, `publish_workspace_event` swallows a
    # failure but cannot swallow a hang, and a stall on the state upload can
    # run into the SIGTERM grace window where a killed upload loses state.
    try:
        await asyncio.wait_for(
            publish_workspace_event(str(ws.id), "state_version_created"),
            timeout=_PUBLISH_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug("Failed to publish workspace event within the bound")

    from terrapod.services import state_index_service

    await state_index_service.record_latest_state(
        workspace_name=ws.name, workspace_id=ws.id, state_version_id=sv.id, serial=sv.serial
    )
    return Response(status_code=204)


_MAX_FAILURE_REASON_CHARS = 2000
# Which run status a failure reason from each phase's Job may land on (#1631).
# A plan Job still finishing its post-plan work after an auto-apply has
# started must not put its reason on the apply, and vice versa.
_REASON_STATUS_BY_PHASE = {
    "plan": ("planning",),
    "apply": ("applying",),
    # `configure` was MISSING, and the whole report was refused with a 400
    # because of it (#2475): the configure phase posts `phase: "configure"`, so
    # its peak memory, CPU, exit code and failure reason were never recorded and
    # a configure failure's reason was lost. The run carried only the earlier
    # phases' figures.
    #
    # `configuring` alone, by this map's own rule rather than by copying
    # `run_service.LIVE_STATES_FOR_PHASE`, which answers a different question
    # ("when may this phase's token act") and deliberately admits `confirmed`
    # for the apply where this one does not.
    #
    # `test_every_runner_phase_is_accepted` derives the key set from
    # `RUNNER_PHASES`, so a fourth phase cannot arrive and be refused the way
    # this one was.
    "configure": ("configuring",),
    # The Helm pair (#2939), by the same rule: the status that phase's Job runs
    # in, and only that one. The comment above says a fourth phase "cannot
    # arrive and be refused the way this one was" -- these are the fifth and
    # sixth, and the derived gate is what made that true rather than hopeful.
    "compare": ("comparing",),
    "deploy": ("deploying",),
}
_ANSI_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _clean_failure_reason(text: str) -> str:
    """A runner-sent failure reason, safe to store and show: whole ANSI
    escape sequences and any other control characters removed (newlines
    and tabs kept), bounded in length."""
    text = _CONTROL_CHARS.sub("", _ANSI_ESCAPES.sub("", text)).strip()
    if len(text) > _MAX_FAILURE_REASON_CHARS:
        text = text[: _MAX_FAILURE_REASON_CHARS - 1] + "…"
    return text


@router.post("/runs/{run_id}/resource-profile")
async def record_resource_profile(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Record the runner Job's resource-usage peak (#430).

    Called by the runner entrypoint at exit (via the EXIT trap, so it
    fires on every normal exit path — clean success, plan errored,
    OPA failed, SIGTERM during apply, etc.).

    Captures:
        peak_memory_bytes — /sys/fs/cgroup/memory.peak (cgroup v2)
        peak_cpu_usec     — cumulative usage_usec from /sys/fs/cgroup/cpu.stat
        exit_code         — the runner script's actual exit code (0 = clean)

    Body shape (JSON):
        { "peak_memory_bytes": <int>, "peak_cpu_usec": <int>, "exit_code": <int> }

    For OOMKill / external SIGKILL the runner's trap doesn't fire — those
    cases are filled in by the listener's job-status report (run_reconciler
    reads the K8s container terminated state and writes runner_exit_reason
    + runner_exit_status separately). Both paths converge on the same DB
    columns; whichever signal arrives wins. The runner_exit_status field
    is *only* set by the reconciler (never by the runner directly) so the
    typed bucketing stays in one place.

    Runner-token auth, scoped to this run_id.
    """
    # No phase: every phase posts its own exit profile on the way out.
    require_runner_for_run(user, run_id)
    run = await _get_run(run_id, db)

    try:
        body = await request.json()
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"invalid JSON body: {e}") from e
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")

    # All three fields optional — the runner sends what it could read.
    # Negative / non-int values are rejected to keep the DB schema sane.
    def _opt_nonneg_int(name: str) -> int | None:
        v = body.get(name)
        if v is None:
            return None
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise HTTPException(
                status_code=400,
                detail=f"{name} must be a non-negative integer, got {v!r}",
            )
        return v

    peak_memory_bytes = _opt_nonneg_int("peak_memory_bytes")
    peak_cpu_usec = _opt_nonneg_int("peak_cpu_usec")
    exit_code = _opt_nonneg_int("exit_code")
    failure_reason = body.get("failure_reason")
    if failure_reason is not None and not isinstance(failure_reason, str):
        raise HTTPException(status_code=400, detail="failure_reason must be a string")
    phase = body.get("phase")
    if phase is not None and phase not in _REASON_STATUS_BY_PHASE:
        known = ", ".join(f"'{p}'" for p in sorted(_REASON_STATUS_BY_PHASE))
        raise HTTPException(status_code=400, detail=f"phase must be one of {known}")

    if peak_memory_bytes is not None:
        run.peak_memory_bytes = peak_memory_bytes
    if peak_cpu_usec is not None:
        run.peak_cpu_usec = peak_cpu_usec
    if exit_code is not None:
        run.runner_exit_code = exit_code

    # And the same figures under this phase's own key, so a composite run's
    # apply is not overwritten by its configure (#2475). The scalars above are
    # still written, unchanged, and still mean "the last phase to report" --
    # every existing reader is untouched.
    #
    # Reassigned rather than mutated in place: SQLAlchemy does not track a
    # mutation inside a JSONB dict, so `run.phase_profiles[phase] = ...` would
    # commit nothing and the column would stay NULL for ever. That is the shape
    # of bug this would ship with and no test of the route's response could see.
    if phase is not None:
        reported = {
            "peak_memory_bytes": peak_memory_bytes,
            "peak_cpu_usec": peak_cpu_usec,
            "exit_code": exit_code,
        }
        if any(v is not None for v in reported.values()):
            profiles = dict(run.phase_profiles or {})
            profiles[phase] = reported
            run.phase_profiles = profiles

    # The runner's own account of why it failed (#1631), kept as the run's
    # error message so the reconciler reports it instead of the bare exit
    # code. Only with a non-zero exit, and only while the run is in the phase
    # that sent it: an errored run's message is final, and a plan Job still
    # finishing after an auto-apply started must not mark the apply. A runner
    # that sends no phase (older image) gets either phase.
    reason = _clean_failure_reason(failure_reason or "")
    # DERIVED from the table rather than restated, because restating it is how
    # this went wrong: `configure` was added to `_REASON_STATUS_BY_PHASE` (#2475)
    # and this fallback kept its hand-written `("planning", "applying")`, so a
    # runner image old enough to send no phase at all lost a CONFIGURE's failure
    # reason -- the same symptom #2475 set out to fix, in the one path the fix
    # did not touch. A phase-less report now gets every phase the table knows.
    allowed = _REASON_STATUS_BY_PHASE.get(
        phase or "", tuple(s for statuses in _REASON_STATUS_BY_PHASE.values() for s in statuses)
    )
    if reason and exit_code and run.status in allowed:
        run.error_message = reason

    await db.commit()

    logger.info(
        "runner_resource_profile_recorded",
        run_id=run_id,
        peak_memory_bytes=peak_memory_bytes,
        peak_cpu_usec=peak_cpu_usec,
        exit_code=exit_code,
    )

    # The Details tab reads the peaks and the exit code, and `error_message`
    # may have just been set to the runner's own account of the failure (#1631)
    # -- all written after the transition that the page last refetched on
    # (#2119).
    await _publish_run_updated(str(run.workspace_id), str(run.id), "resource-profile")

    return Response(status_code=204)


@router.post("/runs/{run_id}/state-diverged")
async def mark_state_diverged(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Mark a workspace as having diverged state.

    Called by the runner entrypoint when a state upload fails after a
    successful apply. The workspace is flagged so the UI can warn users.
    """
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)

    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws.state_diverged = True
    await db.commit()

    logger.warning(
        "workspace_state_diverged",
        run_id=run_id,
        workspace_id=str(run.workspace_id),
    )

    from terrapod.redis.client import publish_workspace_event

    # Bounded for the same reason as the two helpers above: these sit after
    # `db.commit()` on a RUNNER endpoint, `publish_workspace_event` swallows a
    # failure but cannot swallow a hang, and a stall on the state upload can
    # run into the SIGTERM grace window where a killed upload loses state.
    try:
        await asyncio.wait_for(
            publish_workspace_event(str(run.workspace_id), "state_diverged"),
            timeout=_PUBLISH_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug("Failed to publish workspace event within the bound")

    return Response(status_code=204)


# ── Plan-artifacts tarball (workspace diff between init and plan) ────────


def _resolve_ephemeral_tmpdir() -> str | None:
    """Resolve the API pod's ephemeral-storage PVC mount.

    Matches the pattern used by `cv_diff_service._resolve_tmpdir`,
    `vcs_archive_cache._resolve_tmpdir`,
    `provider_cache_service._resolve_ephemeral_tmpdir`. On the API pod
    `/tmp` is a RAM-backed `emptyDir{}`; tempfiles that can plausibly
    grow to tens of MB MUST land on the dedicated PVC at
    `settings.vcs.tmpdir` (default `/var/lib/terrapod/tmp`). Returning
    `None` falls back to the system default for local dev and tests.
    """
    configured = settings.vcs.tmpdir
    if configured and os.path.isdir(configured):
        return configured
    return None


@router.get("/runs/{run_id}/artifacts/plan-artifacts")
async def download_plan_artifacts(
    run_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Download the plan-phase workspace-diff tarball.

    Returned via 302 → presigned storage URL, matching the other
    artifact-download endpoints. The runner treats a 404 here as
    expected (older plans, plans that produced no new files); the
    apply phase proceeds without the restore.
    """
    require_runner_for_run(user, run_id, phase="apply")
    run = await _get_run(run_id, db)

    storage = get_storage()
    key = plan_artifacts_key(str(run.workspace_id), str(run.id))
    url = await storage.presigned_get_url(key)
    return RedirectResponse(url=url.url, status_code=302)


@router.put("/runs/{run_id}/artifacts/plan-artifacts")
async def upload_plan_artifacts(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Upload the plan-phase workspace-diff tarball.

    Streams the request body to a tempfile on the API pod's ephemeral
    PVC (`settings.vcs.tmpdir`) and then `put_stream`s the tempfile to
    object storage. Does NOT load the body into memory — required for
    the user-configurable 256 MiB default cap to be safe on small API
    pods.

    Cheap pre-check: if `Content-Length` exceeds the cap, refuse with
    HTTP 413 before opening the tempfile. Then enforce the cap again
    during streaming (HTTP clients may lie about Content-Length or omit
    it under chunked transfer encoding). The runner treats 413 as a
    skip-the-restore signal — apply proceeds without it.
    """
    require_runner_for_run(user, run_id, phase="plan")
    run = await _get_run(run_id, db)

    max_bytes = settings.runner_artifacts.plan_artifacts_max_bytes

    # Pre-check Content-Length when the client provides it (let the
    # runner give up faster than waiting on the full upload).
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=(f"plan-artifacts upload too large: {declared} bytes > {max_bytes} cap"),
                )
        except ValueError:
            pass  # Malformed Content-Length — fall through to streamed enforcement.

    tmpdir = _resolve_ephemeral_tmpdir()
    fd, tmp_path = await asyncio.to_thread(
        tempfile.mkstemp, suffix=".plan-artifacts.tar", dir=tmpdir
    )
    f = await asyncio.to_thread(os.fdopen, fd, "wb")
    received = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            received += len(chunk)
            if received > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"plan-artifacts upload exceeded the {max_bytes}-byte cap "
                        f"after streaming {received} bytes"
                    ),
                )
            await asyncio.to_thread(f.write, chunk)
        await asyncio.to_thread(f.flush)
        await asyncio.to_thread(f.close)

        # Stream the tempfile into storage (constant-memory put).
        async def _chunks():
            with open(tmp_path, "rb") as src:  # noqa: ASYNC230 -- bounded reads
                while True:
                    buf = await asyncio.to_thread(src.read, 1024 * 1024)
                    if not buf:
                        break
                    yield buf

        storage = get_storage()
        key = plan_artifacts_key(str(run.workspace_id), str(run.id))
        await storage.put_stream(key, _chunks(), content_type="application/x-tar")
    finally:
        if not f.closed:
            try:
                await asyncio.to_thread(f.close)
            except OSError:
                pass
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass

    return Response(status_code=204)


# ── Onboarding discovery artifacts (#824 P2 — D2/D3) ───────────────────
# The discovery Job uploads its generated artifacts here; each resolves the
# owning OnboardingSession via its ``discovery_run_id`` (== this run) and writes
# the column directly. The runner token is scoped to the discovery run id, so a
# Job can only ever write to its own session. Config/imports are .tf TEXT that
# lands in a DB row (small-file class — a handful of resources), capped to guard
# the pod (a very large estate that outgrows a row is a documented follow-up).

_ONBOARDING_MAX_BYTES = 10 * 1024 * 1024


async def _get_onboarding_session_for_run(run_id: str, db: AsyncSession):
    from terrapod.db.models import OnboardingSession

    result = await db.execute(
        select(OnboardingSession).where(
            OnboardingSession.discovery_run_id
            == parse_id(run_id, "run-", detail="No onboarding session for this run")
        )
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="No onboarding session for this run")
    return session


async def _read_capped_text(request: Request) -> str:
    body = await request.body()
    if len(body) > _ONBOARDING_MAX_BYTES:
        raise HTTPException(status_code=413, detail="onboarding artifact too large")
    return body.decode("utf-8", errors="replace")


@router.put("/runs/{run_id}/artifacts/onboarding-config")
async def upload_onboarding_config(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The cleaned, import-only generated `resource {}` config (D3 + clean)."""
    require_runner_for_run(user, run_id, phase="plan")
    session = await _get_onboarding_session_for_run(run_id, db)
    session.generated_config = await _read_capped_text(request)
    await db.commit()
    return Response(status_code=204)


@router.put("/runs/{run_id}/artifacts/onboarding-imports")
async def upload_onboarding_imports(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The candidate `import {}` blocks (D3)."""
    require_runner_for_run(user, run_id, phase="plan")
    session = await _get_onboarding_session_for_run(run_id, db)
    session.import_blocks = await _read_capped_text(request)
    await db.commit()
    return Response(status_code=204)


@router.post("/runs/{run_id}/artifacts/onboarding-query-results")
async def post_onboarding_query_results(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The raw D2 query results + the import-only verdict (JSON)."""
    require_runner_for_run(user, run_id, phase="plan")
    session = await _get_onboarding_session_for_run(run_id, db)
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=422, detail="body must be JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    session.query_results = payload
    await db.commit()
    return Response(status_code=204)
