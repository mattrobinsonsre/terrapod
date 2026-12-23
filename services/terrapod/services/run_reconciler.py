"""Run reconciler — periodic task that drives run state transitions.

The API owns all run lifecycle state. The reconciler:
1. Finds runs in planning/applying with job_name set
2. Publishes check_job_status events to the pool's listener SSE channel
3. Reads Job status responses from Redis (posted by listeners)
4. Transitions runs based on Job outcomes
5. Publishes stream_logs events for live log streaming
6. Detects stale runs (>1h with no Job status) and errors them

Registered as a periodic task (2s interval) in app.py.
"""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.config import load_runner_config
from terrapod.db.models import Run, Workspace
from terrapod.db.session import get_db_session
from terrapod.engines import strategy_for
from terrapod.engines.terraform import TerminalOutcome
from terrapod.logging_config import get_logger
from terrapod.services import run_events

logger = get_logger(__name__)

# Default stale timeout (1 hour) — overridden by RunnerConfig.stale_timeout_seconds
DEFAULT_STALE_TIMEOUT_SECONDS = 3600


#: The runner phase a live run status belongs to (#1988).
#:
#: This was `"plan" if run.status == "planning" else "apply"`, written when
#: there were two phases and every non-planning status therefore had to be an
#: apply. With `configuring` live, that expression silently reports a configure
#: Job as an apply -- which is how its log would be fetched from the apply key
#: and its Vault leases revoked under the wrong record. It is DERIVED from the
#: state machine's own table rather than restated, so a fourth phase cannot be
#: added without this following.
def _phase_of(run: Run) -> str:
    """Which phase's Job this run's reconciler pass is about.

    **Takes the RUN rather than the status, and that is the fix rather than a
    convenience** (#2939). It used to take a status and end `return "apply"`,
    with a comment conceding that `canceling` and the terminals "belong to
    whichever phase was in flight, which this function cannot see from a status
    alone". That was true, and defaulting was survivable only while `apply` was
    the last mutating phase: a cancelled configure already read the apply's
    Redis key, and with a deploy in the sequence the default would fetch the
    wrong log and revoke Vault leases under the wrong record.

    A status alone genuinely cannot answer, so the status is no longer all it
    gets. For a status that maps to a live phase the mapping is authoritative;
    for `canceling` and the terminals the phase clocks say which phase was last
    STARTED, which is exactly what "was in flight" means. Nothing is guessed and
    an unanswerable case raises.
    """
    from terrapod.services.run_service import LIVE_STATES_FOR_PHASE, run_phase_sequence

    for phase, states in LIVE_STATES_FOR_PHASE.items():
        if run.status in states:
            return phase

    # `canceling` and the terminals: read the clocks, newest start wins. Walked
    # in sequence order rather than sorted by timestamp, so a phase that
    # stamped its start in the same transaction as its predecessor's finish
    # still resolves to the later one.
    started = [
        phase
        for phase in run_phase_sequence(run)
        if getattr(run, f"{phase}_started_at", None) is not None
    ]
    if started:
        return started[-1]

    raise ValueError(
        f"cannot tell which phase run {run.id} is in: status {run.status!r} maps to no "
        "live phase and no phase has stamped a start. Reconciling it would act on "
        "whichever phase this function guessed."
    )


def _phase_start_of(run: Run) -> datetime | None:
    """When the in-flight phase started, for the stale clock.

    One producer because this was written three times, identically, as
    `run.plan_started_at if run.status == "planning" else run.apply_started_at`
    -- and every copy was wrong for a configure in the same way. A STANDALONE
    configure has no apply, so `apply_started_at` is NULL and the `else` branch
    gave the stale check nothing to measure against: the run could never time
    out and would sit in `configuring` for ever. A COMPOSITE configure is worse
    than that rather than better, because `apply_started_at` IS set, so the
    clock would silently measure the configure's age from when its apply began
    and time out a healthy configure early.

    Returns None only for a status with no live phase, which the caller already
    handles -- a run with no recorded start is treated as not yet stale rather
    than as infinitely stale.
    """
    # A COMPOSITE between its two phases is in `applying` with its apply
    # already finished, waiting for a listener to claim the configure (#1974).
    # Measuring that wait from `apply_started_at` would judge it against the
    # apply's own age -- which is long past, so the launch-timeout cohort would
    # error it almost at once, reporting a stalled apply for an apply that
    # succeeded. The wait began when the apply ended.
    #
    # Reachable for a composite only: `transition_run` stamps
    # `apply_finished_at` on the way to `applied`/`errored`, so an ordinary run
    # in `applying` always has it NULL.
    if run.status == "applying" and run.apply_finished_at is not None:
        return run.apply_finished_at
    # A Helm workspace hands over the same way one step along: a run in
    # `configuring` with its configure finished is waiting for a listener to
    # claim the COMPARE, and measuring that wait from the configure's own start
    # would judge it against a phase that has already ended (#2939).
    if run.status == "configuring" and run.configure_finished_at is not None:
        return run.configure_finished_at
    # No `.get(..., run.apply_started_at)`. The default was survivable while
    # every unlisted status was an apply; with five phases it would measure a
    # deploy's stale clock from its apply's start -- which is long past, so the
    # launch-timeout cohort would error a healthy deploy almost at once and
    # report a stalled apply for an apply that succeeded.
    # `canceling` is in the supervising query, and a cancelled run whose Job was
    # never created reaches `_check_stale` -- so this must answer for it rather
    # than raise. It is the one status whose phase is not in its name, which is
    # exactly what `_phase_of` reads the clocks to work out; measuring a
    # cancelled compare from the apply's start, as the old `else` branch did,
    # reads as hours stale the moment the compare begins.
    if run.status == "canceling":
        return getattr(run, f"{_phase_of(run)}_started_at", None)

    starts: dict[str, datetime | None] = {
        "planning": run.plan_started_at,
        "confirmed": run.apply_started_at,
        "applying": run.apply_started_at,
        "configuring": run.configure_started_at,
        "comparing": run.compare_started_at,
        "deploy_confirmed": run.deploy_started_at,
        "deploying": run.deploy_started_at,
    }
    if run.status not in starts:
        # The caller treats None as "not yet stale", so returning it for an
        # unknown status would make a new phase silently un-timeout-able --
        # the quiet direction, and the one a default chose before.
        raise ValueError(
            f"no phase clock for status {run.status!r}: a run in it can never be "
            "judged stale, so a stuck phase would sit for ever"
        )
    return starts[run.status]


#: Where a configure's progress marker lives (#1977). Redis rather than a
#: module global, because every replica runs the reconciler loop and in-process
#: state is not multi-replica safe (architecture principle 11).
_PROGRESS_PREFIX = "tp:configure_progress:"


async def last_output_at(run_id: str, phase: str) -> datetime | None:
    """When this phase's output last CHANGED, or None if not known (#1977).

    The marker `_check_configure_progress` already maintains, read back. It is
    what distinguishes the two states #1977 asks an operator to be able to tell
    apart: "quiet for twenty minutes" from "stuck". Stuck is now an errored run
    carrying the silence in its message; quiet is a run still going whose last
    output was a while ago, and without this there was nothing to show for it.

    None rather than a guess when the marker is absent -- before the first
    observation, after it expires, or on a phase that is not a configure.
    """
    from terrapod.redis.client import get_redis_client

    try:
        raw = await get_redis_client().get(f"{_PROGRESS_PREFIX}{run_id}:{phase}")
    except Exception:  # noqa: BLE001 — a read-only nicety must never fail a run read
        return None
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    _, _, at = raw.partition(":")
    try:
        return datetime.fromtimestamp(float(at), UTC)
    except ValueError:
        return None


async def _check_configure_progress(db: AsyncSession, run: Run, phase: str) -> None:
    """Error a configure that has produced no NEW output for too long (#1977).

    **The signal is content CHANGE, not arrival, and that is the whole design.**
    The reconciler publishes a `stream_logs` event every cycle and the listener
    answers it whether or not ansible produced anything, so the live snapshot is
    rewritten roughly every ten seconds regardless. A detector keyed on "did an
    upload arrive recently" could therefore never fire -- it would report every
    run as healthy for ever, which is the absent-signal-reads-as-passing shape.

    **It lives here, at the `running` branch, and could not live in
    `_check_stale`.** That function is only reached when
    `get_job_status_from_redis` returns None, and a configure that is wedged is
    still reporting `running` -- so the stale path never sees it.

    **The generous default is not timidity.** Ansible's stdout callback emits
    nothing while a single task runs, so a legitimate `command` that takes forty
    minutes is indistinguishable from a wedge by this signal. So this bounds
    "nothing at all is happening" and nothing finer; the wall-clock bound is
    `configure_timeout_minutes` on the Job itself.

    **An absent snapshot is NOT no-progress.** It means the listener has stopped
    answering, which is `_check_stale`'s business, and reporting it here would
    name the wrong cause to whoever reads the error.

    **A DEPLOY has exactly this shape and deliberately has no equivalent yet**
    (#2939). A deploy waiting on a rollout keeps reporting `running`, so
    `_check_stale` cannot see it either -- but #2939's deploy phase is a stub
    that exits immediately, so there is nothing to protect and a detector would
    be a guard over code that cannot wedge. #2949, which adds the bounded
    rollout wait, is where the second instance of this belongs. Named here so
    the absence reads as a boundary rather than an oversight.
    """
    cfg = load_runner_config()
    window = cfg.configure_no_progress_seconds
    if window <= 0 or not run.is_configure or run.status != "configuring":
        return

    from terrapod.redis.client import LOG_STREAM_PREFIX, get_redis_client

    redis = get_redis_client()
    live = await redis.get(f"{LOG_STREAM_PREFIX}{run.id}:{phase}")
    if not live:
        return
    if isinstance(live, str):
        live = live.encode()
    # A 500-line tail, so well under the 10 MB the no-sync-work-in-async
    # checklist draws its line at.
    digest = hashlib.sha256(live).hexdigest()[:32]

    key = f"{_PROGRESS_PREFIX}{run.id}:{phase}"
    now = datetime.now(UTC)
    prior = await redis.get(key)
    if prior is not None:
        if isinstance(prior, bytes):
            prior = prior.decode()
        prior_digest, _, prior_at = prior.partition(":")
        if prior_digest == digest:
            # Unchanged. Deliberately does NOT rewrite the marker -- rewriting
            # it would reset the clock on every tick and the window could never
            # elapse.
            try:
                first_seen = datetime.fromtimestamp(float(prior_at), UTC)
            except ValueError:
                first_seen = now
            silent = now - first_seen
            if silent > timedelta(seconds=window):
                await _handle_failed(
                    db,
                    run,
                    f"Configure produced no output for {int(silent.total_seconds())}s "
                    f"(no-progress window {window}s)",
                )
                await _reap_abandoned_job(run)
                logger.warning(
                    "Configure errored: no progress",
                    run_id=str(run.id),
                    silent_seconds=int(silent.total_seconds()),
                    window_seconds=window,
                )
            return

    # New output (or the first observation): restart the clock. The TTL is
    # comfortably past the window so the marker cannot expire mid-measurement
    # and silently reset it.
    await redis.setex(key, max(window * 2, 600), f"{digest}:{now.timestamp()}")


#: What a promoted log says about itself (#2526).
#:
#: The Redis snapshot is a bounded TAIL -- the live stream holds the last ~500
#: lines -- so promoting it stores something that reads exactly like a complete
#: log and is not one. A measured case: 45 KB of a 109 KB configure log, with
#: the PLAY RECAP in it and the failing task's output above the cut.
#:
#: A line in the object rather than a new attribute on the run, deliberately.
#: It is self-describing, so it reaches every reader of the log -- the viewer,
#: the download, an operator curling the artifact -- without an attribute to
#: add to the API, the SDK, the provider, the MCP tools and the UI, each of
#: which would need to learn to render it.
LOG_TAIL_NOTICE = (
    b"[terrapod] The runner did not store this phase's log, so what follows is "
    b"the tail Terrapod streamed live -- the last few hundred lines, not the "
    b"whole run. The usual cause is the Job being killed before it could "
    b"upload; a runner token that expired mid-run is the other (see "
    b"runners.maxTokenTTLSeconds).\n"
)


async def _persist_live_log_if_missing(db: AsyncSession, run: Run, phase: str) -> None:
    """Promote live-streamed log from Redis to object storage if the runner
    didn't upload its own final log.  This prevents log loss when a Job fails
    before the entrypoint's log upload step (or when the upload itself fails).

    **The promoted copy says what it is.** The Redis key is written with a
    300-second TTL, so without this the run has no log at all five minutes
    after it ends -- but the snapshot is a tail, and storing it unannounced
    makes a truncated log indistinguishable from a complete one. See
    `LOG_TAIL_NOTICE`.
    """
    from terrapod.redis.client import LOG_STREAM_PREFIX, get_redis_client
    from terrapod.storage import get_storage
    from terrapod.storage.keys import (
        apply_log_key,
        compare_log_key,
        configure_log_key,
        deploy_log_key,
        plan_log_key,
    )
    from terrapod.storage.protocol import ObjectNotFoundError

    storage = get_storage()
    ws_id = str(run.workspace_id)
    run_id = str(run.id)
    # Keyed on the run-state phase vocabulary -- `plan`, `apply`, `configure`
    # -- which is also what the runner writes its Redis live-log key under. A
    # two-way choice sent a configure's promoted log to the APPLY key, and on a
    # composite that would have overwritten the apply's own log with it.
    # EXHAUSTIVE, with no `apply` fallback (#2939). The two-way version of this
    # sent a configure's promoted log to the apply key, which on a composite
    # overwrote the apply's own log with it; a five-phase default would do the
    # same to a compare and a deploy. A phase with no key raises rather than
    # borrowing a sibling's.
    log_key_for = {
        "plan": plan_log_key,
        "apply": apply_log_key,
        "configure": configure_log_key,
        "compare": compare_log_key,
        "deploy": deploy_log_key,
    }
    if phase not in log_key_for:
        raise ValueError(
            f"no log key for phase {phase!r}: promoting its live log would overwrite "
            "another phase's stored log"
        )
    log_key = log_key_for[phase](ws_id, run_id)

    # Check if runner already uploaded the final log
    try:
        await storage.get(log_key)
        return  # Already in storage — nothing to do
    except ObjectNotFoundError:
        pass

    # Promote Redis live log to storage
    try:
        redis = get_redis_client()
        live_data = await redis.get(f"{LOG_STREAM_PREFIX}{run.id}:{phase}")
        if live_data:
            if isinstance(live_data, str):
                live_data = live_data.encode()
            await storage.put(log_key, LOG_TAIL_NOTICE + live_data)
            # The upload ROUTE publishes `log_updated` for exactly this reason --
            # the UI re-fetches a log only when one arrives -- and this
            # reconciler-side promotion published nothing. It runs for every
            # terminal outcome including a configure's, so a run whose runner
            # died before uploading had its tail promoted into storage and left
            # invisible until a reload (#2720). Deferred, not inline: the
            # reconciler commits once outside its per-run loop, so an inline
            # publish here would be the same defect this closed.
            run_events.defer_log_updated(
                db,
                workspace_id=str(run.workspace_id),
                run_id=run_id,
                phase=phase,
            )
            logger.info(
                "Persisted live log from Redis to storage",
                run_id=run_id,
                phase=phase,
                # So an operator who finds a short log can tell from the API's
                # own logs that it is a promoted tail rather than all there was.
                promoted_tail_bytes=len(live_data),
            )
    except Exception as e:
        logger.warning("Failed to persist live log", run_id=run_id, error=str(e))


async def _refresh_ha_metrics() -> None:
    """Publish this node's role and probe freshness (#960).

    Cheap: a static role is answered from configuration, so the common case
    costs nothing. Both gauges are exported for every role value so a dashboard
    can alert on the two opposite failures — nobody reporting leader (the
    estate has silently stopped) and both nodes reporting it (a split).
    """
    from terrapod.api.metrics import HA_PROBE_AGE, HA_ROLE
    from terrapod.services import ha_role

    try:
        current = await ha_role.get_role()
        for role in (ha_role.LEADER, ha_role.FOLLOWER):
            HA_ROLE.labels(role=role).set(1 if role == current else 0)
        age = await ha_role.last_probe_age_seconds()
        if age is not None:
            HA_PROBE_AGE.set(age)
    except Exception:
        logger.debug("HA metrics refresh failed", exc_info=True)


async def _refresh_pool_queue_depth(db: AsyncSession) -> None:
    """Publish the per-pool `queued` backlog as a Prometheus gauge (#750).

    Every existing pool is given an explicit value (0 when idle) so the series
    is stable — a pool that drains to empty reads as 0, not absent. Queued runs
    on a since-deleted pool are still surfaced (they are a real backlog).
    Best-effort: never raises into the reconcile cycle.

    A run on a multi-pool workspace (#1085) is claimable by every pool in its
    candidate set, so it counts toward each of them. The gauge answers "what
    could this pool be asked to run", which is what capacity alerting needs;
    the sum across pools therefore exceeds the number of queued runs when
    workspaces name several pools.
    """
    from terrapod.api.metrics import POOL_QUEUED_RUNS
    from terrapod.db.models import AgentPool
    from terrapod.services import pool_set

    try:
        queued_result = await db.execute(
            select(Run.pool_id, Run.pool_extra_ids).where(
                Run.status == "queued", Run.pool_id.isnot(None)
            )
        )
        counts: dict[uuid.UUID, int] = {}
        for row in queued_result.all():
            for pid in pool_set.normalise([row[0], *(row[1] or [])]):
                counts[pid] = counts.get(pid, 0) + 1

        pool_ids_result = await db.execute(select(AgentPool.id))
        pool_ids = {row[0] for row in pool_ids_result.all()}

        # Clear + re-set so pools that drained to 0 (or were deleted) don't keep
        # a stale non-zero value from a prior cycle.
        POOL_QUEUED_RUNS.clear()
        for pid in pool_ids | set(counts):
            POOL_QUEUED_RUNS.labels(pool_id=str(pid)).set(counts.get(pid, 0))
    except Exception as e:
        logger.debug("Failed to refresh pool queue-depth gauge", error=str(e))


async def _refresh_pool_liveness(db: AsyncSession) -> None:
    """Publish pool liveness and the "no live pool" workspace count (#1085).

    Multi-pool routing means losing one pool is survivable, so the signal that
    actually matters is "a workspace has no live pool left at all" — that is
    the alertable SLO, and it is fed from the same Redis heartbeats the UI
    health banner reads so the two can never disagree.

    Best-effort: never raises into the reconcile cycle.
    """
    from terrapod.api.metrics import POOL_LIVE, WORKSPACES_WITHOUT_LIVE_POOL
    from terrapod.db.models import AgentPool, WorkspaceAgentPool
    from terrapod.services import agent_pool_service

    try:
        pool_ids = [row[0] for row in (await db.execute(select(AgentPool.id))).all()]
        live = await agent_pool_service.live_pool_ids(pool_ids)
        if live is None:
            # Liveness unknown (Redis unreachable) — leave the previous cycle's
            # values in place rather than reporting the whole fleet as dead.
            return

        POOL_LIVE.clear()
        for pid in pool_ids:
            POOL_LIVE.labels(pool_id=str(pid)).set(1 if pid in live else 0)

        assignments = (
            await db.execute(
                select(WorkspaceAgentPool.workspace_id, WorkspaceAgentPool.agent_pool_id)
                .join(Workspace, Workspace.id == WorkspaceAgentPool.workspace_id)
                .where(Workspace.execution_mode == "agent")
            )
        ).all()
        by_workspace: dict[uuid.UUID, list[uuid.UUID]] = {}
        for ws_id, agent_pool_id in assignments:
            by_workspace.setdefault(ws_id, []).append(agent_pool_id)
        # A workspace with no assignment at all is "no pool assigned", which is
        # its own health condition — this gauge counts the ones that HAVE pools
        # and have lost every one of them.
        stranded = sum(1 for pools in by_workspace.values() if not any(p in live for p in pools))
        WORKSPACES_WITHOUT_LIVE_POOL.set(stranded)
    except Exception as e:
        logger.debug("Failed to refresh pool liveness gauges", error=str(e))


async def reconcile_runs() -> None:
    """Drive run state transitions based on Job outcomes.

    This is the main entry point, called every 2s by the scheduler.

    Picks up two cohorts, each over every in-flight status — planning,
    applying, configuring and canceling. The status list is the whole of what
    makes a run visible here: one missing from it is not reconciled slowly, it
    is never reconciled at all, and sits in that status for ever with no stale
    check and no Job-status round trip (#1972).

    1. in-flight with job_name set — drive on Job status reports
    2. in-flight with NO job_name set — the listener claimed the run but never
       reported job-launched (auth failure, K8s outage at create time, listener
       died mid-launch). Without picking these up they sit indefinitely.
       `_check_stale` applies a shorter `launch_timeout` to this cohort so
       failures surface in minutes, not hours. It reads the phase's own start
       timestamp via `_phase_start_of`, so a status in the query whose clock is
       unmapped reaches this cohort and then returns early — which is why the
       two belong together and are gated together.
    """
    async with get_db_session() as db:
        # Refresh the per-pool queued-backlog gauge first — queued runs exist
        # independently of in-flight ones, so this must run before the early
        # return below (#750).
        await _refresh_pool_queue_depth(db)
        await _refresh_pool_liveness(db)
        await _refresh_ha_metrics()

        # `canceling` joins planning/applying here: it's the intermediate
        # state entered when a user cancels an in-flight apply. The
        # reconciler waits for the listener's Job-status report (the
        # listener deletes the K8s Job on receiving cancel_job; the next
        # check_job_status reports "deleted") and then resolves the
        # canceling run to applied/canceled/errored based on whether a
        # state-version was actually uploaded.
        # The engine comes from the workspace (#1536) — runs store no copy.
        # One join per cycle, not a lookup per in-flight run.
        # Function-local, like every other `run_service` use in this module:
        # `run_service` imports the engines and this module is imported by them,
        # so a module-level import is a cycle.
        from terrapod.services import run_service

        result = await db.execute(
            select(Run, Workspace.engine)
            .join(Workspace, Workspace.id == Run.workspace_id)
            # DERIVED from `EXECUTING_STATES`, not a literal list (#2939). This
            # was `["planning", "applying", "configuring", "canceling"]`, and
            # its own comment already carried the argument for deriving it: a
            # configure is here "or nothing supervises a configure", because the
            # reconciler is what drives a run to terminal and times out a Job
            # that never reports. That is equally true of a compare and a
            # deploy, so a hardcoded list means the next phase is added to the
            # state machine and supervised by nothing -- a stuck Job sitting
            # live for ever, which is the silent direction.
            .where(Run.status.in_(sorted(run_service.EXECUTING_STATES)))
        )
        runs = list(result.all())

        if runs:
            for run, engine in runs:
                try:
                    await _reconcile_one(db, run, engine)
                except Exception as e:
                    logger.error(
                        "Failed to reconcile run",
                        run_id=str(run.id),
                        error=str(e),
                    )

            await db.commit()

        # After the commit, and outside the per-run loop: nothing in the lease
        # watch can delay, fail or roll back a run's transition. It also runs
        # when no run is in flight, because a phase can end after its run left
        # the phase (a plan whose runner already posted its result).
        await _watch_vault_leases(db)


async def _watch_vault_leases(db: AsyncSession) -> None:
    """Enqueue revocation of Vault leases whose phase Job has ended (#1649).

    Returns before any Redis call when no instance has ``revoke_leases`` on.
    Never raises: the revocation itself runs in a triggered task, so its
    bounded retry never holds up this loop, and a failure here only means the
    leases expire at their Vault TTL.
    """
    from terrapod.config import settings

    if not settings.vault.revocation_enabled:
        return
    try:
        from terrapod.services import vault_lease_service

        await vault_lease_service.watch_pending(db)
    except Exception as e:  # noqa: BLE001 - never let this reach the reconcile loop
        logger.warning("Vault lease watch failed", error=type(e).__name__)


async def _reconcile_one(db: AsyncSession, run: Run, engine: str) -> None:
    """Reconcile a single run."""
    from terrapod.redis.client import get_job_status_from_redis, publish_listener_event

    # `canceling` was entered from whichever phase was in flight, and
    # `_phase_of` reads the run's phase clocks to say which (#2939) rather than
    # assuming the apply.
    phase = _phase_of(run)

    # A run HELD at a post-plan gate (#1725) has a finished plan; only its
    # decision is outstanding, so its Job is irrelevant. That Job is cleaned up
    # `ttlSecondsAfterFinished` after it completes, and the listener then
    # reports `deleted` -- which, for a Job still expected to be running, means
    # failure. So a held run is handled before any Job is asked about: asking
    # would also send every held run's pool a status query and a log-stream
    # request for a deleted Job on every tick, for as long as it waits.
    from terrapod.services import run_service

    if run_service.is_held_at_gate(run):
        await _reconcile_held(db, run)
        return

    # A run Terrapod records but does not execute has no Job and never will, so
    # every rule below is the wrong one to apply to it (#1563). `_check_stale`
    # in particular reads a missing Job as "stuck pre-launch" and errors the run
    # after `launch_timeout_seconds` — five minutes by default — which would
    # kill a perfectly healthy `pulumi up` from a laptop, mid-apply, for the
    # crime of taking longer than that. Its liveness is the Pulumi lease, and
    # `sweep_abandoned_updates` is what ends it when that lapses.
    if run_service.is_externally_executed(run):
        return

    # If no Job has been launched yet (listener never POSTed job-launched),
    # there's nothing for listeners to query — skip the SSE round-trip and
    # rely on the launch_timeout in _check_stale.
    if run.job_name is None:
        await _check_stale(db, run)
        return

    # Publish check_job_status event to the pool's listener channel
    if run.pool_id:
        await publish_listener_event(
            str(run.pool_id),
            {
                "event": "check_job_status",
                "request_id": str(uuid.uuid4()),
                "run_id": str(run.id),
                "job_name": run.job_name,
                "job_namespace": run.job_namespace or "",
                "phase": phase,
            },
        )

        # Also request log streaming for in-progress runs
        await publish_listener_event(
            str(run.pool_id),
            {
                "event": "stream_logs",
                "run_id": str(run.id),
                "job_name": run.job_name,
                "job_namespace": run.job_namespace or "",
                "tail_lines": 500,
                "phase": phase,
            },
        )

    # Check for recently reported status in Redis (phase-keyed to prevent
    # stale plan "succeeded" from causing premature apply transitions)
    status = await get_job_status_from_redis(str(run.id), phase)

    if status is None:
        # No status yet — check for stale runs
        await _check_stale(db, run)
        return

    if status == "running":
        # Reporting `running` is not the same as making progress (#1977). This
        # is the only branch a wedged configure reaches, because `_check_stale`
        # is only called when no status was reported at all.
        await _check_configure_progress(db, run, phase)
        return

    if status == "unschedulable":
        # The Job's pod can't be scheduled (insufficient cluster resources, or
        # an unsatisfiable nodeSelector/affinity/taint). Give a short grace in
        # case the scheduler catches up — a node is added, another Job frees
        # capacity — then fail fast with a clear reason, instead of hanging to
        # the 1h stale timeout and reporting a vague "stale" (#748).
        await _check_unschedulable(db, run)
        return

    if status in ("init-failed", "init-pending"):
        # The pod was scheduled and then stuck before the orchestrator ever
        # ran -- an execution environment that cannot be pulled, or whose
        # startup probe never passes (#2154). The Job's own counters call that
        # "active", so without this the run hangs to the 1h stale timeout and
        # reports nothing an operator can act on.
        await _check_init_stalled(db, run, terminal=status == "init-failed")
        return

    # `canceling` resolution is keyed on the Job-completion signal AND
    # whether a state-version was uploaded by this run; both branches
    # of the normal-path handlers (succeeded → applied, failed →
    # errored) would skip the StateVersion check and the
    # state_diverged signalling.
    if run.status == "canceling":
        from terrapod.services import run_service

        await _persist_live_log_if_missing(db, run, phase)
        await run_service.resolve_canceling_run(db, run, job_status=status)
        return

    # What a finished Job *means* is the engine's rule, not the reconciler's
    # (#1407 phase 3). The strategy decides from plain values; the database work
    # of acting on that decision stays here, which is what keeps the engine
    # package free of the DB layer the listener image does not ship.
    outcome = strategy_for(engine).resolve_terminal(
        run_status=run.status, run_source=run.source, job_status=status
    )
    logger.info(
        "Job terminal outcome resolved",
        run_id=str(run.id),
        action=outcome.action,
        # The engine's own word for the phase -- `preview`/`update` for Pulumi
        # (#1521) -- which is why it is here, where a human reads it, and not
        # used to build a storage key.
        engine_phase=outcome.phase,
        job_status=status,
    )
    if outcome.action in (
        "complete_plan",
        "complete_apply",
        "complete_configure",
        "discovery_succeeded",
    ):
        await _handle_succeeded(db, run, outcome)
    elif outcome.action == "error":
        # Typed OOM message when the listener captured the K8s
        # terminated reason (#430). runner_exit_status is set by
        # report_job_status; we just read it here.
        #
        # For a configure, what the HOSTS said first (#2525). Keyed on the
        # phase rather than on `run.is_configure`, which is true of a composite
        # run whose apply Job is the one that failed -- a host summary on an
        # apply failure would be last cycle's evidence attached to this one's
        # cause.
        await _handle_failed(
            db,
            run,
            _build_failure_message(
                run,
                status,
                host_summary=(
                    await _configure_host_summary(db, run) if phase == "configure" else None
                ),
            ),
        )


async def _configure_host_summary(db: AsyncSession, run: Run) -> str | None:
    """A failed configure's per-host summary, or None. Never raises (#2525).

    Best-effort for the same reason `_persist_live_log_if_missing` is: this runs
    on the path that records WHY a run failed, so a storage or query problem
    here must degrade to the bare exit code rather than leave the run with no
    terminal transition at all.
    """
    try:
        from terrapod.services import host_results_service

        return await host_results_service.failure_summary(db, run)
    except Exception as exc:  # noqa: BLE001 — see the docstring
        logger.warning(
            "could not summarise a failed configure's hosts",
            run_id=str(run.id),
            error=str(exc),
        )
        return None


def _build_failure_message(run: Run, status: str, *, host_summary: str | None = None) -> str:
    """Render a typed error message from runner_exit_status when set.

    When the listener captured a K8s container-terminated `reason`, the
    job-status endpoint sets `run.runner_exit_status` to one of:
        "oom"    — reason == "OOMKilled"
        "killed" — exit 137 with no explicit reason (could be OOM,
                   could be eviction; we can't tell after pod GC)
        "error"  — non-zero exit, not 137
        "clean"  — exit 0 (shouldn't reach here since status==failed)
    Returns a human-readable message naming the cause and pointing at
    the actionable knob (resource_memory bump for OOM).

    `host_summary` is a failed configure's per-host account (#2525), which
    takes the place of the runner's own reason when there is one -- see the
    comment where it is read. An OOM or an external SIGKILL still wins over
    both: a killed runner's hosts failed because it was killed.
    """
    if run.runner_exit_status == "oom":
        peak_h = _human_bytes(run.peak_memory_bytes) if run.peak_memory_bytes else None
        if peak_h:
            return (
                f"Runner OOM-killed (peak memory {peak_h}). "
                f"Workspace resource_memory is {run.resource_memory}; "
                f"limit is 2× that. Increase resource_memory + retry."
            )
        return (
            f"Runner OOM-killed (workspace resource_memory={run.resource_memory}, "
            f"limit is 2× that). Increase resource_memory + retry."
        )
    if run.runner_exit_status == "killed":
        return (
            "Runner killed (SIGKILL, exit 137) without an explicit K8s reason. "
            "Most likely OOM — check the workspace's resource_memory; could "
            "also be a node-level eviction."
        )
    # The runner's own account of the failure, when it sent one (#1631):
    # resource-profile stores it as error_message before the Job ends.
    #
    # A configure's host summary REPLACES it rather than joining it (#2525).
    # The two answer the same question and the summary answers it specifically:
    # the runner's reason for an ansible rc 2 is "the playbook failed on one or
    # more hosts", which the summary says while also naming which hosts, which
    # task and what the module reported. Keeping both would put the general form
    # under the specific one in every notification body.
    #
    # And it is the one of the two that survives the failure #2526 describes: a
    # configure longer than its token's lifetime loses the resource-profile POST
    # that carries the runner's reason, while the rows were ingested earlier --
    # so on exactly the long runs that most need a cause, this is all there is.
    reason = host_summary or run.error_message or ""
    if run.runner_exit_status == "error" and run.runner_exit_code is not None:
        exited = f"Runner exited with code {run.runner_exit_code}"
        return f"{reason}\n\n{exited}" if reason else exited
    if reason:
        return reason
    # Fall back to the generic message — matches pre-#430 behaviour.
    return f"Job {status}"


def _human_bytes(n: int) -> str:
    """Render a byte count as a short human string. Matches K8s convention
    (Gi/Mi/Ki for binary units; matches values shown in resource_memory)."""
    for unit, scale in (("Gi", 1 << 30), ("Mi", 1 << 20), ("Ki", 1 << 10)):
        if n >= scale:
            return f"{n / scale:.2f} {unit}"
    return f"{n} B"


async def _handle_succeeded(db: AsyncSession, run: Run, outcome: TerminalOutcome) -> None:
    """Carry out the engine's decision for a succeeded Job.

    The *choice* between completing a plan, an apply or a configure, and
    settling an onboarding-discovery run, is the engine's
    (`resolve_terminal`); this performs it. `run_service.complete_plan` /
    `complete_apply` / `complete_configure` are idempotent, so if the runner's
    direct POST (`/plan-result` / `/apply-result`) already drove the
    transition, this is a no-op. A configure has no such POST, so for one this
    is the only driver -- which is why its absence from the dispatch above
    meant a successful configure drove nothing and was eventually errored by
    the stale check.
    """
    from terrapod.services import run_service

    # `_phase_of(run)`, not `outcome.phase`, and `_handle_failed` has
    # always done it this way. `outcome.phase` is the ENGINE'S display
    # vocabulary -- Pulumi answers `preview`/`update` -- while both the Redis
    # live-log key and the storage key are written in the run-state vocabulary.
    # So for every Pulumi run this read a Redis key that is never written, found
    # nothing, and silently did nothing: the promote-if-the-runner-did-not-upload
    # safety net has never worked for Pulumi.
    await _persist_live_log_if_missing(db, run, _phase_of(run))

    # Onboarding discovery (#824 P2): the discovery Job uploaded its artifacts
    # directly to the session; there is no plan to complete. Settle the run
    # (planning → planned) and flip the session status, skipping the plan
    # machinery (supersede / auto-apply / notifications / plan artifacts).
    if outcome.action == "discovery_succeeded":
        from terrapod.services import onboarding_service

        if run.status == "planning":
            await run_service.transition_run(db, run, "planned")
        await onboarding_service.complete_discovery(db, run.id, success=True)
        return

    if outcome.action == "complete_plan":
        await run_service.complete_plan(db, run)
    elif outcome.action == "complete_apply":
        await run_service.complete_apply(db, run)
    elif outcome.action == "complete_configure":
        await run_service.complete_configure(db, run)


async def _handle_failed(db: AsyncSession, run: Run, error_message: str) -> None:
    """Handle a failed or deleted Job."""
    from terrapod.db.models import ONBOARDING_DISCOVERY_SOURCE
    from terrapod.services import run_service

    phase = _phase_of(run)
    await _persist_live_log_if_missing(db, run, phase)

    run = await run_service.transition_run(db, run, "errored", error_message=error_message)

    # Onboarding discovery (#824 P2): also mark the session errored.
    if run.source == ONBOARDING_DISCOVERY_SOURCE:
        from terrapod.services import onboarding_service

        await onboarding_service.complete_discovery(db, run.id, success=False, error=error_message)

    logger.info("Run errored", run_id=str(run.id), reason=error_message)


async def _reap_abandoned_job(run: Run) -> None:
    """Delete the Job of a run the reconciler is abandoning (#1198).

    Only for the paths where the Job is **not** terminal — a pod that never
    scheduled, or a Job we have stopped waiting on. Those keep counting toward
    `list_occupying_runner_jobs`, which is what the listener admits work against,
    so a Job left behind here holds a capacity slot for the rest of the
    listener's life: at the shipped `maxConcurrent: 3`, three of them and the
    pool never claims again. Nothing reaps them on its own either —
    `ttlSecondsAfterFinished` only applies to a Job that finished, and one whose
    pod never ran never does.

    Not called from the ordinary failed-Job path. That Job is terminal, so it
    occupies nothing, the TTL controller collects it on schedule, and leaving it
    lets an operator `kubectl describe` it while the failure is still fresh.

    Reuses the cancel path rather than adding machinery: the listener already
    deletes the Job on `cancel_job`, and doing it twice is harmless. (That is
    what made `publish_cancel_job` public — it has a second caller now, and it
    is a cleanup primitive rather than a detail of the user-cancel flow.)

    Reaping a Job that may still be mid-apply is deliberate, not an oversight.
    The run has already been errored and its workspace unlocked by this point,
    so the alternative is terraform continuing to mutate real infrastructure
    with nothing watching it and a later run free to race it. Deleting the Job
    is the same path a user-initiated cancel takes, which gives the runner its
    termination grace period to interrupt terraform and upload state.
    """
    if not run.job_name:
        return
    from terrapod.services.run_service import publish_cancel_job

    try:
        await publish_cancel_job(run)
    except Exception:  # never let cleanup mask the failure being reported
        logger.warning("Could not reap the abandoned Job", run_id=str(run.id), exc_info=True)


async def _check_unschedulable(db: AsyncSession, run: Run) -> None:
    """Fail a run whose pod has been Unschedulable past the launch grace, with
    an explicit "insufficient cluster resources" reason (#748).

    Uses `launch_timeout_seconds` (default 5 min) as the grace — long enough to
    ride out a transient scheduling gap (cluster-autoscaler adding a node, a
    peer Job finishing), short enough that an operator on a fixed-resource
    cluster gets a fast, actionable signal rather than a 1h "stale" hang.
    """
    phase_start = _phase_start_of(run)
    if phase_start is None:
        return

    cfg = load_runner_config()
    if datetime.now(UTC) - phase_start <= timedelta(seconds=cfg.launch_timeout_seconds):
        return  # within grace — the scheduler may still place the pod

    msg = (
        f"Runner pod could not be scheduled for >{cfg.launch_timeout_seconds}s — "
        f"insufficient cluster resources, or an unsatisfiable nodeSelector / "
        f"affinity / taint. The workspace requests {run.resource_cpu} CPU / "
        f"{run.resource_memory} memory (limits are 2× the request); no node had "
        f"room. Reduce the request, free capacity, or add a node."
    )
    await _handle_failed(db, run, msg)
    await _reap_abandoned_job(run)
    logger.warning(
        "Run errored: pod unschedulable past grace",
        run_id=str(run.id),
        status=run.status,
        resource_cpu=run.resource_cpu,
        parallelism=run.parallelism,
        resource_memory=run.resource_memory,
    )


async def _check_init_stalled(db: AsyncSession, run: Run, *, terminal: bool) -> None:
    """Fail a run whose pod never got past its init containers (#2154).

    Two different waits, because they are different events:

    * `terminal` -- the image cannot be pulled, or the container cannot be
      created. No amount of waiting changes that, so the run fails now. Waiting
      out a grace here would only delay a failure that is already decided.
    * otherwise -- a native sidecar is up and its `startupProbe` has not
      passed. That is legitimate for a while (a large execution environment
      landing on a cold node), so it gets `ee_startup_timeout_seconds`.

    The message names the execution environment, which is the whole point: the
    reference comes from a workspace setting or an operator's own registry, so
    "a pod is Pending" is not actionable and "this image did not become ready"
    is.
    """
    cfg = load_runner_config()
    if not terminal:
        phase_start = _phase_start_of(run)
        if phase_start is None:
            return
        if datetime.now(UTC) - phase_start <= timedelta(seconds=cfg.ee_startup_timeout_seconds):
            return  # still inside the window an EE has to become ready

    detail = ""
    if run.job_name:
        from terrapod.runner.job_manager import init_stall_detail

        try:
            detail = await init_stall_detail(run.job_name, namespace=cfg.runner_namespace)
        except Exception:  # never let the diagnosis mask the failure
            logger.warning("Could not read the init stall detail", run_id=str(run.id))

    named = run.ee_image or "the Ansible execution environment"
    if terminal:
        msg = (
            f"The runner pod could not start: {detail or 'an init container failed to start'}. "
            f"Check that {named} exists, that its reference is correct, and that the "
            "cluster can pull it (imagePullSecrets for a private registry)."
        )
    else:
        msg = (
            f"{named} did not become ready within "
            f"{cfg.ee_startup_timeout_seconds}s"
            + (f" -- {detail}" if detail else "")
            + ". Its startup probe asserts ansible-playbook, ansible-galaxy, ssh and git "
            "are on PATH; an image missing one never passes. Raise "
            "runners.eeStartupTimeoutSeconds if the image is simply slow to pull."
        )

    await _handle_failed(db, run, msg)
    await _reap_abandoned_job(run)
    logger.warning(
        "Run errored: pod stalled before the orchestrator started",
        run_id=str(run.id),
        status=run.status,
        terminal=terminal,
        ee_image=run.ee_image,
        detail=detail,
    )


async def _reconcile_held(db: AsyncSession, run: Run) -> None:
    """Move a run held at a post-plan gate on, if anything has changed (#1725).

    - A newer apply-capable run has been queued: the held run is superseded, as
      a `planned` one would be. The queue-time supersede cannot catch a run that
      was still planning when the newer run queued, and the dispatcher will not
      start the newer run while this one holds the workspace -- so without this
      the queue would wait on a person indefinitely.
    - Otherwise the gates are re-evaluated. `complete_plan` is idempotent, and
      this is how a passing run task, or an override, releases the run.
    - A plan-only run (a speculative plan, a drift check) has nothing to apply,
      so there is no decision to wait for: it keeps the drift cap and the stale
      timeout, which 1.7.1 enforced by erroring it once its Job was gone.
    """
    from terrapod.services import run_service

    if run_service._is_supersedeable_kind(run) and await run_service._has_newer_live_run(db, run):
        await run_service.discard_run(db, run, reason="Superseded by a newer run")
        logger.info("Held run superseded by a newer run — discarded", run_id=str(run.id))
        return

    await run_service.complete_plan(db, run)
    if run.status == "planning":
        if run.plan_only:
            await _check_stale(db, run)
        else:
            # An APPLY-CAPABLE run held for an AI verdict had no timeout at
            # all: `_check_stale` is plan-only, so the only exits were an
            # admin override or a newer run superseding it. That is fine while
            # the verdict is merely slow, and not fine when the trigger is
            # LOST -- `_run_trigger_consumer` pops with BRPOP and no ack, so a
            # pod evicted between pop and handler drops the item, and a
            # follower that pops one discards it outright. The run then sits
            # in `planning` forever, holding its workspace's apply
            # serialization, with a finished Job and no error to look at.
            await _backstop_ai_policy_hold(db, run)


async def _check_stale(db: AsyncSession, run: Run) -> None:
    """Check if a run is stale (stuck without Job status / Job launch for too long).

    Two timeouts apply, depending on what stage the run is stuck at:
    - **launch_timeout** (default 5 min) — run has no `job_name` yet. Listener
      claimed it but never POSTed `job-launched`. Catches /runner-token auth
      failures, K8s outages at create time, listener crashes mid-launch.
    - **stale_timeout** (default 1 h) — Job exists but reports no status.
      Catches dead listeners that stopped reporting, lost SSE channels,
      pods that never produced output. Looser default because a long
      `terraform plan` legitimately produces no extra status.
    """
    phase_start = _phase_start_of(run)
    if phase_start is None:
        return

    cfg = load_runner_config()
    now = datetime.now(UTC)

    # Drift-detection runs get a separate, tighter cap regardless of whether
    # they're actively reporting status. Background-priority + plan-only +
    # auto-scheduled = an upper bound that says "if drift hasn't decided in
    # 30 min, we want the slot back". Without it, a single workspace with
    # a multi-hour github-provider refresh (a GitHub organisation's worth of
    # rate-limited API reads) blocks drift on it indefinitely and the operator
    # never sees a clear "this drift run timed out" signal. Set to 0 to
    # disable. Checked BEFORE the generic stale/launch timeouts so a
    # drift run that's stale AND over-cap is reported as "drift cap exceeded"
    # (the more actionable failure mode).
    if run.is_drift_detection and run.status == "planning" and cfg.drift_max_duration_seconds > 0:
        cap = timedelta(seconds=cfg.drift_max_duration_seconds)
        if now - phase_start > cap:
            await _handle_failed(
                db, run, f"Drift run exceeded max duration ({cfg.drift_max_duration_seconds}s)"
            )
            await _reap_abandoned_job(run)
            logger.warning(
                "Drift run errored: max duration exceeded",
                run_id=str(run.id),
                duration_seconds=int((now - phase_start).total_seconds()),
                cap_seconds=cfg.drift_max_duration_seconds,
            )
            return

    if run.job_name is None:
        timeout = timedelta(seconds=cfg.launch_timeout_seconds)
        message_prefix = "Run stuck pre-launch"
    else:
        timeout = timedelta(seconds=cfg.stale_timeout_seconds)
        message_prefix = "Run stale"

    if now - phase_start > timeout:
        await _handle_failed(db, run, f"{message_prefix} — no progress for >{timeout}")
        await _reap_abandoned_job(run)
        if run.job_name is None:
            from terrapod.api.metrics import LISTENER_PRELAUNCH_TIMEOUTS

            LISTENER_PRELAUNCH_TIMEOUTS.inc()
        logger.warning(
            "Stale run errored",
            run_id=str(run.id),
            status=run.status,
            had_job=run.job_name is not None,
        )


#: How long an apply-capable run may sit held for an AI verdict before the
#: reconciler intervenes. Generous, because a slow model call is normal and
#: re-enqueueing early would double the token spend for no reason; the point is
#: to bound a LOST trigger, not to race a working one.
_AI_VERDICT_RETRY_SECONDS = 600
#: And how long before the hold stops being silent. At this point the verdict is
#: not coming: the summariser has had the retry and still produced nothing.
_AI_VERDICT_GIVE_UP_SECONDS = 3600


async def _backstop_ai_policy_hold(db: AsyncSession, run: Run) -> None:
    """Bound the wait for an AI policy verdict that may never arrive (#1855).

    Two stages, deliberately:

    1. **Re-enqueue** the summariser once the wait is unreasonable. A dropped
       trigger is the common cause and this heals it with no operator action.
       `enqueue_trigger`'s dedup key is per run, so a verdict already in flight
       is not duplicated.
    2. **Record an `errored` verdict** if it still has not landed much later.
       This does NOT release the run -- a mandatory gate fails closed, and
       inventing a pass would be the one thing worse than holding. What it
       changes is that the hold acquires a REASON: the run page, the PR comment
       and `blocked-by` all name the gate, and an operator can override it
       knowing why. Before this the run was indistinguishable from one whose
       plan was merely slow.
    """
    from terrapod.services import ai_policy_service

    ws = await db.get(Workspace, run.workspace_id)
    if not ai_policy_service.gate_applies_to(run, ws):
        return
    if ai_policy_service.effective_enforcement(ws) != "mandatory":
        return
    if await ai_policy_service.get_evaluation(db, run.id) is not None:
        return  # a verdict exists; the hold is a decision, not a silence

    waited_from = run.plan_finished_at or run.plan_started_at
    if waited_from is None:
        return
    waited = (datetime.now(UTC) - waited_from).total_seconds()

    if waited >= _AI_VERDICT_GIVE_UP_SECONDS:
        await ai_policy_service.record_evaluation(
            db,
            run_id=run.id,
            enforcement_level="mandatory",
            outcome="errored",
            error=(
                "No AI policy verdict arrived within "
                f"{_AI_VERDICT_GIVE_UP_SECONDS // 60} minutes. The summariser "
                "never ruled on this run — most often because its queued work "
                "was lost to a restart. The gate is mandatory, so the run is "
                "held rather than allowed through unchecked. Regenerate the "
                "plan summary, or override this run."
            ),
        )
        await db.commit()
        logger.warning(
            "AI policy gate gave up waiting for a verdict",
            run_id=str(run.id),
            waited_seconds=int(waited),
        )
        return

    if waited >= _AI_VERDICT_RETRY_SECONDS:
        from terrapod.services.scheduler import enqueue_trigger

        await enqueue_trigger(
            "ai_plan_summary",
            {"run_id": str(run.id), "kind": "plan_summary"},
            dedup_key=f"aisum:{run.id}:plan_summary",
            dedup_ttl=300,
        )
        logger.info(
            "Re-enqueued the plan summary for a run held without a verdict",
            run_id=str(run.id),
            waited_seconds=int(waited),
        )
