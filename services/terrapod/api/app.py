"""
FastAPI application factory for Terrapod API server.

Uses lifespan handler for startup/shutdown with async resource management.
"""

import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from terrapod.api.deprecation import mark_deprecated
from terrapod.api.prefixes import (
    DEPRECATED_PREFIX_SUNSETS,
    MIRROR_LEGACY_PREFIX,
    MIRROR_PREFIX,
    NATIVE_LEGACY_PREFIX,
    NATIVE_PREFIX,
    TFE_LEGACY_PREFIX,
    TFE_PREFIX,
)
from terrapod.auth.connectors import init_connectors
from terrapod.config import settings
from terrapod.db.session import close_db, get_db_session, init_db
from terrapod.logging_config import configure_logging, get_logger
from terrapod.redis.client import close_redis, init_redis
from terrapod.storage import close_storage, init_storage

from .errors import UPSTREAM_FAILURE_HEADER
from .health import router as health_router

logger = get_logger(__name__)

#: The audit trail's own logger, kept separate from everything else this module
#: logs. The name is a contract with whatever ships the logs: an operator routes
#: `terrapod.audit` to its own index, with its own retention, by matching the
#: logger name -- not by pattern-matching the text of a message (#2833).
audit_logger = get_logger("terrapod.audit")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Application lifespan handler for startup and shutdown."""
    # Startup
    configure_logging(json_logs=settings.json_logs, log_level=settings.log_level)
    logger.info("Starting Terrapod API server", version="0.1.0")

    await init_db()
    logger.info("Database initialized")

    # App ↔ schema skew guard (#544, #2500): warm the revision caches and warn
    # about whichever direction the skew runs in. A schema *behind* this app
    # means a migration did not run, and the pod boots so it can report NOT
    # READY via /ready rather than crash-looping. A schema *ahead* is the normal
    # state of a rolling upgrade and stays ready — it is logged as a warning
    # because it is worth seeing, not because it is a fault. Doesn't raise.
    from terrapod.db.schema_version import check_schema_at_startup

    await check_schema_at_startup()

    await init_redis()
    logger.info("Redis initialized")

    # Deferred side effects (#2720). Attached AFTER Redis, because everything it
    # defers publishes to it, and BEFORE anything can transition a run -- the
    # listeners are what turn a publish from "inside the transaction, which a
    # subscriber can read ahead of" into "after the commit it describes".
    # Unconditional, unlike replication's outbox hooks: run events are not an HA
    # feature.
    from terrapod.db import post_commit

    post_commit.install_hooks()
    logger.info("Post-commit hooks installed")

    init_connectors()
    logger.info("Auth connectors initialized")

    await init_storage()
    logger.info("Storage initialized")

    # A node that cannot keep each workspace's objects in its own location must not run.
    from terrapod.storage.location_resolver import check_locations_at_startup

    await check_locations_at_startup()

    # Replication outbox hooks (#960 phase 3, #1110). Installed before any DB
    # write so no change can slip past unrecorded — but ONLY when this node is
    # actually part of a pair (#1117).
    #
    # `ha.peer.url` is the signal because BOTH nodes set it: the leader needs it
    # for when the roles swap and it becomes the puller. A single-node install
    # leaves it empty and does no replication work at all.
    #
    # An earlier version recorded unconditionally, on the reasoning that a node
    # which gains a peer later should not have a hole in its outbox. That does
    # not hold since #1115: the new peer backfills each class from scratch, and
    # backfill reconciles — so the hole is irrelevant, and the cost was being
    # paid by the overwhelming majority of installs for nothing.
    if settings.ha.peer.url:
        from terrapod.services import replication

        replication.install_outbox_hooks()

    # Initialize app-layer encryption at rest (#553) BEFORE the CA and the token
    # signing key — both store material in EncryptedText columns, so the service
    # must be ready first. Fail CLOSED when encryption is enabled (a wrong/missing
    # key must crash); tolerate errors only when disabled (e.g. table missing
    # pre-migration).
    from terrapod.config import settings as _settings
    from terrapod.crypto.service import init_encryption

    try:
        async with get_db_session() as db:
            await init_encryption(db)
    except Exception as e:
        if _settings.encryption.enabled:
            raise
        logger.warning("Encryption init skipped (disabled; migration may be pending)", error=str(e))

    # Initialize Certificate Authority
    from terrapod.auth.ca import init_ca

    try:
        async with get_db_session() as db:
            await init_ca(db)
        logger.info("Certificate Authority initialized")
    except Exception as e:
        logger.warning("CA initialization skipped (migration may be pending)", error=str(e))

    # Resolve the token signing key (GHSA-hc47-q72v-4vcm). Four stateless token
    # families depend on it, and it is resolved HERE rather than lazily on the
    # first mint so that a weak key is reported before a run starts and
    # `require_strong_secrets` fails the pod immediately and visibly.
    #
    # **Deliberately fatal, unlike the CA above.** A pod that cannot sign tokens
    # can run nothing, so swallowing the error buys an API that serves the UI and
    # fails every run — and stays broken after the database recovers, because the
    # getter is synchronous and cannot retry. Crashing lets Kubernetes restart us
    # and self-heal. A deployment that supplies its own `token_signing_key` never
    # reaches the database here at all, so it cannot be affected by this.
    from terrapod.auth.token_signing import init_token_signing_key

    async with get_db_session() as db:
        await init_token_signing_key(db)

    # A configure Job allowed to outlive the token it is handed loses every
    # upload it makes at exit (#2526). A warning and not a refusal -- see the
    # helper's docstring -- and here rather than in `config.py`, which runs
    # before logging is configured.
    from terrapod.auth.runner_tokens import warn_about_phase_token_budget

    warn_about_phase_token_budget()

    # What is NOT enveloped, named rather than implied (#2832). Here with the
    # other startup notices, and after init_encryption above so it reports the
    # posture the service actually came up in rather than the one configured.
    # A warning and not a refusal -- see the helper's docstring.
    from terrapod.crypto.service import warn_about_encryption_posture

    warn_about_encryption_posture()

    # Resolve the OIDC issuer signing key (#1901), only when an issuer is
    # published. Tolerant like the CA above rather than fatal: a deployment that
    # has not opted in must not be prevented from starting, and one that has can
    # still serve everything except the two issuer routes, which fail loudly on
    # their own when nothing is loaded.
    if _settings.auth.oidc_issuer.enabled:
        from terrapod.auth.oidc_signing import (
            init_oidc_signing,
            validate_configured_signing_key,
            warn_about_issuer_url_cosmetics,
        )

        # Configurations that work but will not match on the cloud's side. A
        # warning, not a refusal -- see the helper's docstring.
        warn_about_issuer_url_cosmetics()

        # OUTSIDE the try, and that is the whole point: an operator-supplied key
        # that cannot be loaded is a permanent configuration error, so it should
        # stop the pod rather than join the transient cases the handler below
        # forgives. See the helper's docstring for why the two are separable.
        validate_configured_signing_key()

        try:
            async with get_db_session() as db:
                await init_oidc_signing(db)
            logger.info("OIDC issuer signing key initialized")
        except Exception as e:
            logger.warning(
                "OIDC issuer signing key initialization skipped "
                "(migration may be pending); the issuer routes will refuse until "
                "it succeeds",
                error=str(e),
            )

    # Register and start distributed scheduler (multi-replica safe)
    # A local Pulumi update holds the workspace lock while it runs (#1562); this
    # releases the lock of one whose CLI died and stopped renewing its lease.
    # Registered unconditionally (#1986): there is no engine switch to ask, and a
    # deployment that runs no Pulumi has no `pulumi-update:` locks for the sweep
    # to find, so it costs one idle scheduled task rather than a decision.
    from terrapod.services.pulumi_update_locks import (
        RUN_ENDED_TRIGGER,
        handle_run_ended,
        sweep_abandoned_updates,
    )

    # Inventorying an admitted artifact, not gating one. Deliberately not part
    # of admission: syft takes seconds, a cache miss is a fetch somebody is
    # waiting on, and doing it afterwards makes it retryable on a node where
    # syft was not yet available (#2589).
    from terrapod.services.sbom_sweep import sbom_cycle
    from terrapod.services.scheduler import (
        AI_LANE,
        register_periodic_task,
        register_trigger_handler,
        start_scheduler,
        stop_scheduler,
    )

    register_periodic_task(
        "sbom_sweep",
        interval_seconds=300,
        handler=sbom_cycle,
        description="Inventory admitted artifacts that have no SBOM yet",
    )

    # A separate task from the inventory, because the two go stale for
    # different reasons: an SBOM is a fact about the artifact and never
    # changes, while a finding expires when the vulnerability database moves.
    # Less frequent, since the database is published daily rather than
    # continuously.
    from terrapod.services.sbom_sweep import match_cycle

    register_periodic_task(
        "vulnerability_match",
        interval_seconds=1800,
        handler=match_cycle,
        description="Match inventoried artifacts against the vulnerability database",
    )

    register_periodic_task(
        "pulumi_update_sweep",
        interval_seconds=60,
        handler=sweep_abandoned_updates,
        description="Release the workspace lock of an abandoned local Pulumi update",
    )
    # The sweep above infers an update's death from a lapsed lease. For an
    # agent run Terrapod knows the Job is gone, so it ends that run's update
    # at once rather than a poll interval later (#1882). Registered inside
    # the same gate: with the engine off nothing enqueues these, and an
    # unregistered type would only log "no handler".
    register_trigger_handler(
        RUN_ENDED_TRIGGER,
        handler=handle_run_ended,
        description="End the Pulumi update an agent run left behind when it ended",
    )

    if settings.vcs.enabled:
        from terrapod.services.vcs_poller import handle_immediate_poll, poll_cycle

        register_periodic_task(
            "vcs_poll",
            interval_seconds=settings.vcs.poll_interval_seconds,
            handler=poll_cycle,
            description="Poll VCS providers for new commits and PRs",
        )
        register_trigger_handler(
            "vcs_immediate_poll",
            handler=handle_immediate_poll,
            description="Webhook-triggered immediate VCS poll",
        )

        # VCS commit status posting (commit statuses + PR comments)
        from terrapod.services.vcs_status_dispatcher import handle_vcs_commit_status

        register_trigger_handler(
            "vcs_commit_status",
            handler=handle_vcs_commit_status,
            description="Post commit status to VCS on run state change",
        )

        # Registry module VCS publishing (piggybacks on VCS being enabled)
        from terrapod.services.registry_vcs_poller import (
            handle_registry_vcs_immediate_poll,
            registry_vcs_poll_cycle,
        )

        # Module repos poll on their own, longer interval (#1149): they are far
        # more numerous than they are active. No webhook accelerator exists for
        # tag publishing, so this interval IS the auto-publish latency.
        register_periodic_task(
            "registry_vcs_poll",
            interval_seconds=settings.vcs.module_poll_interval_seconds,
            handler=registry_vcs_poll_cycle,
            description="Poll VCS providers for new module version tags",
        )
        # Tag publishing used to be the only VCS poller with no accelerator, so
        # its interval was the publish latency. The tag-push events were already
        # arriving; they just were not wired here (#1149).
        register_trigger_handler(
            "registry_vcs_immediate_poll",
            handler=handle_registry_vcs_immediate_poll,
            description="Webhook-triggered immediate module tag poll",
        )

        # Policy set VCS syncing
        from terrapod.services.policy_vcs_poller import (
            handle_policy_vcs_sync,
            policy_vcs_poll_cycle,
        )

        register_periodic_task(
            "policy_vcs_poll",
            interval_seconds=settings.vcs.poll_interval_seconds,
            handler=policy_vcs_poll_cycle,
            description="Sync VCS-connected policy sets from git repos",
        )
        register_trigger_handler(
            "policy_vcs_sync",
            handler=handle_policy_vcs_sync,
            description="Triggered immediate sync for a VCS policy set",
        )

        # Module impact analysis: speculative plans for module PRs
        from terrapod.services.module_impact_service import (
            handle_module_impact_immediate_poll,
            handle_module_test_completed,
            module_impact_poll_cycle,
        )

        # Also a module repo, so the module interval (#1149). Unlike tag
        # publishing this one HAS a webhook accelerator
        # (`module_impact_immediate_poll` below), so PR blast-radius feedback is
        # not gated on the interval where webhooks are configured.
        register_periodic_task(
            "module_impact_poll",
            interval_seconds=settings.vcs.module_poll_interval_seconds,
            handler=module_impact_poll_cycle,
            description="Poll VCS-connected modules for open PRs and create speculative runs",
        )

        register_trigger_handler(
            "module_impact_immediate_poll",
            handler=handle_module_impact_immediate_poll,
            description="Webhook-triggered immediate module impact poll",
        )

        register_trigger_handler(
            "module_test_completed",
            handler=handle_module_test_completed,
            description="Post VCS status when module-test run completes",
        )

    # VCS comment dispatcher (#282 apply-then-merge). Always registered —
    # it's a no-op for comments on PRs without an apply-then-merge workspace.
    from terrapod.services.vcs_command_dispatcher import handle_vcs_comment_dispatch
    from terrapod.services.vcs_status_comment import handle_vcs_status_comment_update

    register_trigger_handler(
        "vcs_comment_dispatch",
        handler=handle_vcs_comment_dispatch,
        description="Parse and dispatch `terrapod ...` PR/MR comments",
    )
    register_trigger_handler(
        "vcs_status_comment_update",
        handler=handle_vcs_status_comment_update,
        description="Edit-in-place PR status comment for apply-then-merge PRs",
    )

    from terrapod.services.vcs_auto_merge import handle_vcs_apply_completed

    register_trigger_handler(
        "vcs_apply_completed",
        handler=handle_vcs_apply_completed,
        description="Cross-workspace merge gate evaluation + auto-merge",
    )

    # Notification delivery handler (always registered)
    from terrapod.services.notification_dispatcher import handle_notification_delivery

    register_trigger_handler(
        "notification_deliver",
        handler=handle_notification_delivery,
        description="Deliver workspace notification on run state change",
    )

    # Onboarding D1 schema discovery (#824) — runs the credential-less
    # tofu init + terrapod-query schema off the request thread. Always
    # registered; a no-op unless a session enqueues it.
    from terrapod.services.onboarding_service import handle_schema_discover_trigger

    register_trigger_handler(
        "onboarding_schema_discover",
        handler=handle_schema_discover_trigger,
        description="Run credential-less onboarding D1 schema discovery for a session",
    )

    # AI onboarding config polish (#824 Phase A) — rename discovered resources
    # from their tags, group, and comment. Always registered; the handler
    # self-gates on settings.ai_onboarding.enabled and only fires once a session
    # reaches config_ready with generated config.
    from terrapod.services.onboarding_ai_service import handle_onboarding_polish

    register_trigger_handler(
        "onboarding_polish",
        handler=handle_onboarding_polish,
        description="AI-polish an onboarding session's generated config (naming/grouping/comments)",
    )

    # AI architecture critic (#1036 Part 2) — state-based whole-system critique.
    # Always registered; the handler self-gates on settings.ai_architecture.enabled.
    from terrapod.services.architecture_critic_service import handle_architecture_critique

    register_trigger_handler(
        "architecture_critique",
        handler=handle_architecture_critique,
        description="Generate the AI architecture critique for a workspace's current state",
    )

    # Slack app run notifications (#556) — approval / applied / errored / drift.
    # Registered only when the Slack app is enabled; the handler also no-ops
    # unless the target workspace opted in with its own channel.
    if settings.slack.enabled:
        from terrapod.services.slack_notify_service import (
            handle_slack_run_notify,
            slack_approval_backfill_cycle,
        )

        register_trigger_handler(
            "slack_run_notify",
            handler=handle_slack_run_notify,
            description="Post/update the Slack run message for a run event",
        )
        # Safety net (#687): post any needs-approval message that was deferred
        # to the AI summariser but never fired (e.g. the runner died before the
        # plan-JSON upload). No-ops unless AI is on (nothing is deferred then).
        register_periodic_task(
            "slack_approval_backfill",
            interval_seconds=60,
            handler=slack_approval_backfill_cycle,
            description="Backfill deferred Slack approval posts the summariser missed",
        )

    # A run task whose webhook returned 2xx and then never called back would
    # otherwise hold its run forever — the callback token expires after an
    # hour, so no report can ever arrive, but nothing aged the result out
    # (#1837). `resolve_stage` handles the boundaries something is already
    # polling; this covers the one that has nobody asking, an auto-applying
    # run sitting `planned` on a held pre-apply gate.
    from terrapod.services.run_task_service import unreachable_stage_sweep_cycle

    register_periodic_task(
        "run_task_stage_sweep",
        interval_seconds=300,
        handler=unreachable_stage_sweep_cycle,
        description="Resolve task stages whose callbacks can no longer arrive",
    )

    # Run task webhook delivery handler
    from terrapod.services.run_task_dispatcher import handle_run_task_call

    register_trigger_handler(
        "run_task_call",
        handler=handle_run_task_call,
        description="Deliver run task webhook to external service",
    )

    # Drift detection
    from terrapod.services.drift_detection_service import (
        handle_drift_run_completed,
    )

    # The completion handler must always be registered so manual "Check Now"
    # drift runs update workspace drift_status even when automatic polling
    # is disabled.
    register_trigger_handler(
        "drift_run_completed",
        handler=handle_drift_run_completed,
        description="Update workspace drift status on drift run completion",
    )

    # Vault lease revocation (#1649). Always registered, like the drift handler
    # above: the handler self-gates on `vault.instances[].revoke_leases`, and
    # registering it unconditionally means a queued item still drains after an
    # operator turns the option off.
    from terrapod.services.vault_lease_service import TRIGGER as VAULT_LEASE_TRIGGER
    from terrapod.services.vault_lease_service import handle_lease_revoke

    register_trigger_handler(
        VAULT_LEASE_TRIGGER,
        handler=handle_lease_revoke,
        description="Revoke a run phase's dynamic Vault leases once its Job has ended",
    )

    # Vault instance status (#1663): health, login and TLS trust per instance,
    # sampled into Redis so the admin page never logs in to Vault itself. Only
    # registered when the Vault value source is on — a deployment without Vault
    # runs no task for it.
    if settings.vault.enabled:
        from terrapod.services.vault_diagnostics import (
            SAMPLE_INTERVAL_SECONDS as VAULT_STATUS_INTERVAL,
        )
        from terrapod.services.vault_diagnostics import sample_cycle as vault_status_cycle

        register_periodic_task(
            "vault_status",
            interval_seconds=VAULT_STATUS_INTERVAL,
            handler=vault_status_cycle,
            description="Sample each Vault instance's health, login and TLS trust",
        )

    # Periodic polling is only active when explicitly enabled.
    if settings.drift_detection.enabled:
        from terrapod.services.drift_detection_service import drift_check_cycle

        register_periodic_task(
            "drift_check",
            interval_seconds=settings.drift_detection.poll_interval_seconds,
            handler=drift_check_cycle,
            description="Check workspaces for infrastructure drift",
        )

    # Auto-configure on an inventory change that did not arrive through git
    # (#2224). Always registered: the handler's own query filters on
    # `auto_configure_enabled`, which is off by default, so a deployment that
    # does not use Ansible does one indexed SELECT returning nothing per tick.
    # Gating the registration on a setting instead would be a config key whose
    # only job is to skip that SELECT.
    #
    # 60s is the debounce as well as the interval: a run is created only when the
    # token has been stable since the previous tick, so this is the longest a
    # burst of inventory writes can keep deferring its configure, and the
    # shortest gap between two of them.
    from terrapod.services.inventory_auto_configure import auto_configure_cycle

    register_periodic_task(
        "inventory_auto_configure",
        interval_seconds=60,
        handler=auto_configure_cycle,
        description="Queue a configure for workspaces whose declared inventory changed",
    )

    # Scheduled configure runs (#2538). Registered unconditionally for the same
    # reason as its neighbour above: the `scheduled_configure_enabled` filter is
    # one indexed SELECT, and a config key whose only job is to skip it is not
    # worth the three legs of the config-channel contract.
    #
    # The interval is cron's own resolution. Ticking slower would make
    # `0 2 * * *` fire at some point after 02:00 rather than at it; ticking
    # faster would buy nothing a cron expression can express.
    from terrapod.services.scheduled_configure_service import (
        CYCLE_INTERVAL_SECONDS,
        scheduled_configure_cycle,
    )

    register_periodic_task(
        "scheduled_configure",
        interval_seconds=CYCLE_INTERVAL_SECONDS,
        handler=scheduled_configure_cycle,
        description="Queue a configure for workspaces whose schedule has come round",
    )

    # AI plan summariser (#401). Always registered when feature is enabled
    # — runs that don't qualify (workspace disabled, budget exhausted) are
    # handled inside the handler so the trigger queue is uniform.
    if settings.ai_summary.enabled:
        from terrapod.services.summariser import handle_ai_plan_summary

        register_trigger_handler(
            "ai_plan_summary",
            handler=handle_ai_plan_summary,
            description="Summarise plan changes or analyse plan failures via LLM",
            # Its own lane: independent, I/O-bound model calls that a VCS poll
            # emits in bursts. Left in the default lane they were drained one
            # at a time behind (and in front of) sub-second status posts.
            lane=AI_LANE,
        )

        # AI cost narrative (#871) — the optional enhancement over the
        # deterministic cost estimate. Rides this same switch.
        from terrapod.services.cost_summariser import handle_ai_cost_summary

        register_trigger_handler(
            "ai_cost_summary",
            handler=handle_ai_cost_summary,
            description="Narrate a run's cost estimate + suggest savings via LLM",
            lane=AI_LANE,
        )

    # Run reconciler (drives run state transitions based on Job outcomes)
    from terrapod.services.run_reconciler import reconcile_runs

    register_periodic_task(
        "run_reconciler",
        interval_seconds=2,
        handler=reconcile_runs,
        description="Drive run state transitions based on Job outcomes",
    )

    # Bounded auto-retry for failed platform-initiated lifecycle destroys
    # (catalog + autodiscovery). Cheap no-op when there are none; the handler
    # self-gates to 0 retries / no eligible runs.
    from terrapod.services.lifecycle_destroy_retry import lifecycle_destroy_retry_cycle

    register_periodic_task(
        "lifecycle_destroy_retry",
        interval_seconds=30,
        handler=lifecycle_destroy_retry_cycle,
        description="Retry failed catalog/autodiscovery lifecycle destroy runs",
    )

    # Partial-configure recovery (#1973): re-run a failed configure against only
    # the hosts it did not configure. OFF by default -- `configure_retries`
    # defaults to 0 and the handler returns immediately -- so a deployment that
    # has not asked for it pays one config read per cycle and nothing else, and a
    # terraform/tofu-only deployment never has an eligible run either way.
    from terrapod.services.configure_recovery import configure_retry_cycle

    register_periodic_task(
        "configure_retry",
        interval_seconds=30,
        handler=configure_retry_cycle,
        description="Re-run a failed configure against its outstanding hosts",
    )

    # Plan expiry sweep (#646): discard apply-capable planned runs that have aged
    # past their workspace's plan_expiry_seconds TTL. No-op when no workspace sets
    # a TTL (the default). Cheap query gated on plan_expiry_seconds > 0.
    from terrapod.services.run_service import expire_stale_plans_cycle

    register_periodic_task(
        "plan_expiry_sweep",
        interval_seconds=60,
        handler=expire_stale_plans_cycle,
        description="Discard planned runs past their workspace plan-expiry TTL",
    )

    # Audit log retention (daily)
    async def _audit_retention() -> None:
        from terrapod.services.audit_service import purge_old_entries

        async with get_db_session() as db:
            await purge_old_entries(db, settings.audit.retention_days)

    register_periodic_task(
        "audit_retention",
        interval_seconds=86400,  # daily
        handler=_audit_retention,
        description="Purge audit log entries older than retention period",
    )

    # Artifact retention cleanup (disabled by default)
    if settings.artifact_retention.enabled:

        async def _artifact_retention() -> None:
            from terrapod.services.artifact_retention_service import artifact_retention_cycle

            await artifact_retention_cycle()

        register_periodic_task(
            "artifact_retention",
            interval_seconds=settings.artifact_retention.poll_interval_seconds,
            handler=_artifact_retention,
            description="Clean up old artifacts from object storage",
        )

    # Orphaned-object sweep (#2599). Unconditional, unlike artifact retention
    # above: this reclaims objects that NOTHING points at any more, which is a
    # pure leak rather than a retention policy an operator chooses. Gating it on
    # `artifact_retention.enabled` -- off by default -- would mean the common
    # deployment accumulates them for ever, and the table recording them is the
    # only evidence they exist.
    #
    # On the distributed scheduler like every other sweep, never
    # `asyncio.create_task` (principle 11): it deletes objects, so exactly one
    # replica may run a cycle.
    async def _orphaned_objects() -> None:
        from terrapod.db.session import get_db_session
        from terrapod.services import orphaned_objects
        from terrapod.storage import get_storage

        storage = get_storage()
        async with get_db_session() as db:
            await orphaned_objects.sweep(db, storage)
            await db.commit()

    register_periodic_task(
        "orphaned_objects",
        interval_seconds=3600,
        handler=_orphaned_objects,
        description="Delete storage objects no row points at any more",
    )

    # OCI garbage collection (#1419). Deletes data, so it runs on the
    # distributed scheduler like everything else — exactly one replica per cycle,
    # never `asyncio.create_task` (principle 11). Hourly: the grace period is
    # measured in hours, so collecting more often only re-examines blobs that are
    # still protected.
    if settings.registry.oci.gc.enabled:

        async def _oci_gc() -> None:
            from terrapod.services.oci.gc import collect

            await collect()

        register_periodic_task(
            "oci_gc",
            interval_seconds=3600,
            handler=_oci_gc,
            description="Collect unreferenced OCI blobs and expire mirrored images",
        )

    # Abandoned OCI upload reaper. Every started-then-forgotten `docker push`
    # leaves a session row and its chunks behind, and only push access is needed
    # to do that repeatedly — so this is a storage-exhaustion control, not just
    # tidying. Hourly is ample against a timeout measured in hours.
    # Warm-ahead (#1420, widened in #2486). Registered when ANYTHING is
    # warmable. The set is derived from `warm_ahead.ECOSYSTEMS` rather than
    # listed, because it used to name three: on a deployment serving only the
    # others, a submission was accepted, returned a job id, and nothing was
    # ever registered to run it -- a job stuck at "queued" for ever, which
    # reads as a stalled scheduler rather than a missing handler.

    async def _cache_warm(payload: dict) -> None:
        from terrapod.services.warm_ahead import WarmItem, run_job

        items = [WarmItem(**i) for i in payload.get("items", [])]
        await run_job(payload["job_id"], items)

    register_trigger_handler(
        "cache_warm",
        handler=_cache_warm,
        description="Warm the package and container caches ahead of a seal",
    )

    async def _oci_upload_reaper() -> None:
        from terrapod.services.oci.upload_service import reap_abandoned_sessions

        await reap_abandoned_sessions()

    register_periodic_task(
        "oci_upload_reaper",
        interval_seconds=3600,
        handler=_oci_upload_reaper,
        description="Reap abandoned OCI blob uploads and their chunks",
    )

    # Encryption DEK refresh — multi-replica DEK propagation (no leader election).
    # Lets a DEK rotated on one replica become usable on all replicas without a
    # restart. Cheap no-op when nothing changed. Only when encryption is enabled.
    if settings.encryption.enabled:

        async def _encryption_key_refresh() -> None:
            from terrapod.crypto.service import refresh_keys

            async with get_db_session() as db:
                await refresh_keys(db)

        register_periodic_task(
            "encryption_key_refresh",
            interval_seconds=30,
            handler=_encryption_key_refresh,
            description="Propagate rotated DEKs to all replicas (multi-replica safe)",
        )

    # OIDC issuer signing-key refresh (#1901). Without this a rotation reaches
    # only the replica that served it: `_keys` and `_signing_kid` are module
    # globals, `get_signing_key()` never touches the database, and
    # `reload_signing_keys` had exactly one caller -- `rotate_signing_key`
    # itself. Two things were broken by that, and both are invisible from the
    # Terrapod side because the failure lands at the cloud's token exchange:
    #
    #   * the published JWKS differed by pod behind a load balancer, so a cloud
    #     fetching it got the new `kid` or not depending on which replica
    #     answered;
    #   * `_signing_kid` is a point-in-time choice. At rotation it correctly
    #     picks the RETIRED key, because the new one does not activate until
    #     `key_propagation_seconds` has passed -- and nothing recomputed it, so
    #     the handover the whole design exists for never happened without a
    #     restart. The runbook told the operator to confirm a handover that
    #     could not occur.
    #
    # **The distributed scheduler is a mutex, so this converges rather than
    # fanning out.** `try_claim_periodic` is SET NX EX: exactly one replica runs
    # any given interval, so a single pass refreshes one pod, not all of them.
    # At 30s against a 600s default propagation window there are ~20 claim slots
    # before the handover is due, so every replica of a small deployment is
    # overwhelmingly likely to have reloaded by then -- and the design tolerates
    # the straggler, because both keys stay published across the propagation and
    # grace windows, so a pod that has not reloaded signs with a key its own
    # JWKS still advertises. This is the same primitive, and the same
    # probabilistic convergence, as `encryption_key_refresh` above; the
    # scheduler has no per-replica task type, and `asyncio.create_task` for
    # background work is forbidden.
    #
    # Best-effort by construction in the steady state: `reload_signing_keys`
    # raises before it assigns, so a transient database error leaves the working
    # cache intact. It is also the RECOVERY path -- the handler calls
    # `init_oidc_signing` when this process holds no set at all, because `reload`
    # can only re-read and would otherwise leave a pod that lost the startup race
    # serving 503 for ever while reporting Ready.
    if settings.auth.oidc_issuer.enabled:
        from terrapod.auth.oidc_signing import refresh_signing_keys_cycle

        register_periodic_task(
            "oidc_signing_refresh",
            interval_seconds=30,
            handler=refresh_signing_keys_cycle,
            description=(
                "Re-read the OIDC signing keys so a rotation reaches every replica, "
                "and initialise them when a startup attempt failed"
            ),
        )

    # Leadership probe (#960). Registered only under `ha.role=auto` — a static
    # role needs no probing at all, which is the overwhelmingly common case.
    #
    # This task must NOT be leadership-gated when the enforcement phase lands:
    # a follower has to keep probing or it can never discover that it has
    # become the leader.

    # A demotion by `helm upgrade --set api.config.ha.role=follower` — the step
    # the operations runbook prescribes — is only observable at startup, because
    # under a static role the probe below never runs. So the retirement
    # predicate has to be reached from here as well, or this node's in-flight
    # runs sit in `planning` for as long as it stays a follower (#1197). It is a
    # no-op on an ordinary restart that did not change the role.
    from terrapod.services.ha_role import reconcile_role_on_startup

    await reconcile_role_on_startup()

    if settings.ha.role == "auto":
        from terrapod.services.ha_role import probe_cycle

        register_periodic_task(
            "ha_probe",
            interval_seconds=settings.ha.probe_interval_seconds,
            handler=probe_cycle,
            description="Resolve this node's leader/follower role from DNS ownership",
        )

    # Settings replication (#960 phase 3, #1110). Both tasks are in the
    # scheduler's follower-safe set: the pull loop is the follower's entire
    # purpose, and the purge keeps the outbox bounded.
    from terrapod.services.replication_sync import purge_cycle, sync_cycle  # noqa: F401

    # Paired only (#1117) — a single-node install records no events, so there is
    # nothing to trim and no reason to run an hourly task. The purge is still
    # registered more broadly than the pull loop: BOTH nodes of a pair record
    # events (a follower tags its own with its origin so the two cannot echo),
    # so both need their outbox bounded, whereas only the follower pulls.
    if settings.ha.peer.url:
        register_periodic_task(
            "replication_purge",
            interval_seconds=3600,
            handler=purge_cycle,
            description="Trim replication outbox events beyond the retained window",
        )

    # In-cluster component readiness (#1122). Unlike replication this is useful
    # on ANY multi-replica deployment, pair or not — "am I serving from one
    # API pod" is an HA question a singleton operator also wants answered.
    if settings.ha.component_status.enabled:
        from terrapod.services.component_status import sample_cycle

        register_periodic_task(
            "component_status_sample",
            interval_seconds=settings.ha.component_status.interval_seconds,
            handler=sample_cycle,
            description="Sample in-cluster component readiness from Kubernetes",
        )

    if settings.ha.replication.enabled:
        register_periodic_task(
            "replication_sync",
            interval_seconds=settings.ha.replication.interval_seconds,
            handler=sync_cycle,
            description="Pull settings changes from the peer node",
        )

    # Object-store copying (#960 phase 4, #1159). Registered whenever any class
    # is set to `copy` — the default is `verify` everywhere, so on almost every
    # install this is not registered at all. Gated on the peer URL too: there is
    # nowhere to copy from without one, and registering a task that can only log
    # "no peer configured" every five minutes is noise.
    from terrapod.services import blob_classes

    if settings.ha.peer.url and any(
        blob_classes.effective_mode(c) == blob_classes.COPY for c in blob_classes.CLASSES
    ):
        from terrapod.services.blob_sync import sync_cycle as blob_sync_cycle

        register_periodic_task(
            "blob_sync",
            interval_seconds=settings.ha.blobs.interval_seconds,
            handler=blob_sync_cycle,
            description="Copy object-store classes marked `copy` from the peer node",
        )

    await start_scheduler()
    logger.info("Distributed scheduler started")

    # Slack integration (#556) — best-effort outbound Socket Mode connection.
    # Never fails startup: a misconfigured/disabled Slack just logs and skips.
    from terrapod.services.slack_service import start_slack

    await start_slack(settings)

    yield

    # Stop Slack connection
    from terrapod.services.slack_service import stop_slack

    await stop_slack()

    # Stop scheduler
    await stop_scheduler()
    logger.info("Distributed scheduler stopped")

    # Shutdown
    logger.info("Shutting down Terrapod API server")
    from terrapod.storage.location_resolver import stop_probing

    await stop_probing()
    await close_storage()
    await close_redis()
    await close_db()


_REDOC_HTML = """<!DOCTYPE html>
<html><head>
<title>Terrapod API</title>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet"/>
<style>body{margin:0;padding:0;}</style>
</head><body>
<!-- rightPanel and code below stay DARK while the rest of the page is light.
     That panel is the response sample: syntax highlighting is built for a dark
     ground and washes out to near-invisible on a light one. Same call as the
     console's log viewers, deliberately light-on-dark so they read as a
     terminal. -->
<redoc spec-url="/api/openapi.json" theme='{
  "colors":{"primary":{"main":"#193cb8"},"text":{"primary":"#0f172b","secondary":"#314158"},
  "responses":{"success":{"color":"#0d542b","backgroundColor":"rgba(13,84,43,0.08)"},
  "error":{"color":"#82181a","backgroundColor":"rgba(130,24,26,0.08)"}},
  "http":{"get":"#0d542b","post":"#193cb8","put":"#733e0a","delete":"#82181a","patch":"#4d179a"}},
  "typography":{"fontSize":"14px","fontFamily":"Inter, sans-serif",
  "headings":{"fontFamily":"Inter, sans-serif","fontWeight":"700"},
  "code":{"fontSize":"13px","fontFamily":"JetBrains Mono, monospace","backgroundColor":"#1d293d","color":"#e2e8f0"}},
  "sidebar":{"backgroundColor":"#f8fafc","textColor":"#0f172b","activeTextColor":"#193cb8",
  "groupItems":{"activeBackgroundColor":"#e2e8f0","activeTextColor":"#193cb8","textColor":"#314158"}},
  "rightPanel":{"backgroundColor":"#0f172b"},
  "schema":{"nestedBackground":"#f8fafc","typeNameColor":"#193cb8","labelsTextSize":"12px"}
}'></redoc>
<!-- PINNED, not `latest`. `latest` moved to a new major whose bundle is 2.3 MB
     against this one's 0.9 MB and which does not initialise the <redoc> element
     on its own, so this page rendered an empty frame -- script fetched 200, no
     console error, readyState complete, <redoc> present with zero children.
     Swagger below has always been pinned (swagger-ui-dist@5) and kept working;
     the asymmetry was the whole bug. Bump this deliberately, with a look at the
     page, rather than letting a CDN alias decide. -->
<script src="https://cdn.redoc.ly/redoc/v2.5.0/bundles/redoc.standalone.js"></script>
</body></html>"""

_SWAGGER_HTML = """<!DOCTYPE html>
<html><head>
<title>Terrapod API</title>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"/>
<style>
/* Swagger UI ships a LIGHT stylesheet. What used to live here was 35 rules
   forcing it dark to match the old console, and they survived the light
   theme (#2339) unchanged -- so this page rendered as a dark slab inside a
   light app. Deleting them restores the vendor's own light theme, which is
   maintained upstream and cannot drift out of step with it.

   What stays is only what is genuinely ours: the vendor topbar (a URL bar for
   loading someone else's spec, which this page has no use for) and the accent,
   so the one coloured control matches the console's. */
body{margin:0;}
.swagger-ui .topbar{display:none;}
.swagger-ui .info a{color:#193cb8;}
.swagger-ui .btn.authorize{color:#193cb8;border-color:#193cb8;}
.swagger-ui .btn.authorize svg{fill:#193cb8;}
</style>
</head><body>
<div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>SwaggerUIBundle({url:"/api/openapi.json",dom_id:"#swagger-ui",
deepLinking:true,presets:[SwaggerUIBundle.presets.apis,SwaggerUIBundle.SwaggerUIStandalonePreset],
layout:"BaseLayout"});</script>
</body></html>"""


def create_application() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="Terrapod API",
        # The first orientation an agent or a tooling client reading
        # /api/openapi.json gets, so it says what Terrapod runs rather than only
        # what it replaces (#1911). An OpenTofu/Terraform orchestrator first, and
        # a workspace's `engine` says which engine it belongs to — a client that
        # assumes one engine is the failure this line exists to head off. Ansible
        # is deliberately not claimed here: it is planned, not shipped.
        description=(
            "Terrapod - open-source Terraform Enterprise replacement. Orchestrates "
            "OpenTofu/Terraform, and Pulumi where it is enabled; a workspace's "
            "`engine` attribute says which. The /api/tfe/v2 compatibility surface "
            "serves OpenTofu/Terraform workspaces only — /api/v1 serves every engine."
        ),
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    # Custom themed API docs endpoints
    @app.get("/api/docs", include_in_schema=False)
    async def custom_swagger_ui() -> HTMLResponse:
        return HTMLResponse(_SWAGGER_HTML)

    @app.get("/api/redoc", include_in_schema=False)
    async def custom_redoc() -> HTMLResponse:
        return HTMLResponse(_REDOC_HTML)

    # Follower write gate (#1130). Registered FIRST, which makes it the
    # innermost user middleware: a refusal still passes back out through the
    # audit log, the security headers and the metrics counter on its way to the
    # client. Under the shipped `role: leader` default it is a config read that
    # always passes.
    from terrapod.api.follower_gate import follower_write_gate

    app.middleware("http")(follower_write_gate)

    # Rate limiting middleware (before metrics so 429 responses are counted)
    if settings.rate_limit.enabled:
        from terrapod.api.rate_limit import RateLimitMiddleware

        app.add_middleware(
            RateLimitMiddleware,
            requests_per_minute=settings.rate_limit.requests_per_minute,
            authenticated_requests_per_minute=settings.rate_limit.authenticated_requests_per_minute,
            runner_requests_per_minute=settings.rate_limit.runner_requests_per_minute,
            auth_requests_per_minute=settings.rate_limit.auth_requests_per_minute,
            distinct_credentials_per_minute=settings.rate_limit.distinct_credentials_per_minute,
            trusted_proxy_cidrs=settings.rate_limit.trusted_proxy_cidrs,
        )

    # Prometheus metrics middleware + endpoint
    if settings.metrics.enabled:
        from terrapod.api.metrics import metrics_endpoint, metrics_middleware

        app.middleware("http")(metrics_middleware)
        app.add_api_route("/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False)

    # CORS middleware
    if settings.cors.allow_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors.allow_origins,
            allow_credentials=settings.cors.allow_credentials,
            allow_methods=settings.cors.allow_methods,
            allow_headers=settings.cors.allow_headers,
        )

    # Request ID middleware
    @app.middleware("http")
    async def add_request_id(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Ensure every request has a request ID for logging correlation."""
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        structlog.contextvars.bind_contextvars(request_id=request_id)

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        structlog.contextvars.unbind_contextvars("request_id")

        return response

    # Security headers middleware
    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Add security headers to every response."""
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Allow same-origin framing for built-in API docs (ReDoc, Swagger UI)
        if request.url.path in ("/api/docs", "/api/redoc"):
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        else:
            response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

        # Propagate refreshed session expiry to frontend
        if hasattr(request.state, "session_expires_at"):
            response.headers["X-Session-Expires"] = request.state.session_expires_at

        return response

    # Audit logging middleware
    @app.middleware("http")
    async def audit_logging(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Log API requests to the audit log."""
        from terrapod.services.audit_service import (
            parse_resource,
            should_audit,
        )

        if not should_audit(request.url.path):
            return await call_next(request)

        start = time.monotonic()
        response = await call_next(request)
        duration_ms = int((time.monotonic() - start) * 1000)

        # Extract actor from request state (set by auth dependency) or response
        actor_email = ""
        if hasattr(request.state, "user_email"):
            actor_email = request.state.user_email

        actor_ip = request.client.host if request.client else ""
        request_id = response.headers.get("X-Request-ID", "")
        resource_type, resource_id = parse_resource(request.url.path)

        # One producer for both copies of the event, so the log line and the row
        # cannot come to describe different things. `actor_type` and `origin` are
        # stated here rather than left to log_audit_event's defaults for the same
        # reason. `actor_login` and `actor_id` are the VCS actor's (#282) and are
        # empty on every row this middleware writes, so they are left out instead
        # of emitted blank on every request.
        event = {
            "actor_email": actor_email,
            "actor_ip": actor_ip,
            "action": request.method,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "status_code": response.status_code,
            "request_id": request_id,
            "duration_ms": duration_ms,
            "actor_type": "terrapod_user",
            "origin": "api",
        }

        # The trail has to be able to leave the box (#2833): a log shipper sees
        # this line, where it can see nothing of the database row.
        #
        # FIRST, and deliberately outside the database attempt below.
        # get_db_session() raises when the database is unreachable or not yet
        # initialised, so an emit placed inside that try would be skipped in
        # precisely the case an independent copy exists for. Its own try/except
        # keeps a broken log pipeline from failing the request, and keeps an emit
        # failure from being reported as a failure to write the row.
        try:
            audit_logger.info("audit_event", **event)
        except Exception:
            logger.warning("Failed to emit the audit event log line", exc_info=True)

        # Written on the response path, not in the background: log_audit_event is
        # awaited and commits before this middleware returns, so every audited
        # request pays a database round-trip and a commit before the client sees
        # its response. A failure here is swallowed so the request still
        # completes -- which is what the emit above is for.
        try:
            from terrapod.services.audit_service import log_audit_event

            async with get_db_session() as db:
                await log_audit_event(db, **event)
        except Exception:
            logger.warning("Failed to write audit log entry", exc_info=True)

        return response

    # Uncaught unique/constraint violations are a CONFLICT, not a server error.
    # Many create endpoints pre-check then INSERT, which races under multiple
    # replicas (the SELECT can't see a concurrent uncommitted INSERT); the loser
    # hits the unique constraint. get_db has already rolled the session back by
    # the time we get here. Hot paths still catch IntegrityError in-handler for a
    # specific message (e.g. catalog "name already exists"); this is the net so
    # the generic case is 409, not 500. Registered before the Exception handler
    # so the more specific type wins.
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import Response
    from fastapi.utils import is_body_allowed_for_status_code
    from sqlalchemy.exc import DataError, IntegrityError
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from terrapod.api.errors import jsonapi_error_response
    from terrapod.services.gate_override_service import OverrideReasonRequired
    from terrapod.services.ha_role import NotLeaderError
    from terrapod.services.package_cache.substrate import UploadedArtifactUnavailable
    from terrapod.services.role_reach_service import ViewerNotPermitted

    # JSON:API house style (#1063): every error body carries a JSON:API
    # `errors` array AND the legacy top-level `detail`. Purely additive — old
    # clients keep reading `detail`; go-terrapod / JSON:API clients read
    # `errors`. Covers the ~740 `raise HTTPException(detail=…)` sites uniformly.
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
        headers = getattr(exc, "headers", None)
        # Match FastAPI's default handler exactly for statuses that forbid a
        # body (1xx / 204 / 304): emit NO body. Without this the dual-key
        # envelope would put JSON on a 204/304, which is invalid HTTP and
        # differs from pre-#1063 behaviour. Nothing raises those today, but the
        # guard keeps this handler a strict superset of FastAPI's.
        if not is_body_allowed_for_status_code(exc.status_code):
            return Response(status_code=exc.status_code, headers=headers)
        # The Pulumi CLI reads `message` and prints it verbatim; the house
        # envelope surfaces to a user as `error: [0] ` with nothing after it,
        # which is what a real `pulumi stack init` produced before this branch
        # existed. It matters most for the 409 that refuses a concurrent update,
        # where the message is the entire explanation the operator gets (#1522).
        if "/pulumi/api/" in request.scope.get("path", ""):
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": exc.status_code, "message": exc.detail},
                headers=headers,
            )
        return jsonapi_error_response(exc.detail, exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Keep FastAPI's 422 `detail` list verbatim; add the `errors` array.
        # `exc.errors()` can carry non-JSON-serialisable `ctx` values (Pydantic
        # v2), so run it through jsonable_encoder exactly as FastAPI's default
        # handler does before it reaches the response.
        from fastapi.encoders import jsonable_encoder

        return jsonapi_error_response(jsonable_encoder(exc.errors()), 422)

    @app.exception_handler(NotLeaderError)
    async def not_leader_handler(request: Request, exc: NotLeaderError) -> Response:
        """A write reached a node that does not currently hold the shared name.

        503 rather than 4xx: the request is well-formed and the caller is
        authorised — this node simply is not the one serving writes. Retry
        against whoever holds the name.
        """
        logger.info("Write refused: not the leader", action=exc.action, path=request.url.path)
        return jsonapi_error_response(str(exc), 503)

    @app.exception_handler(OverrideReasonRequired)
    async def override_reason_required_handler(
        request: Request, exc: OverrideReasonRequired
    ) -> JSONResponse:
        """An override with no reason is a bad request, not a fault (#2749).

        Registered here rather than caught in each of the four override routes,
        so the rule has one producer and a fifth route cannot forget it. 422
        rather than 400 because it is a missing field in a well-formed request,
        which is what every other field-level refusal on this surface answers.
        """
        return jsonapi_error_response(str(exc), 422)

    @app.exception_handler(ViewerNotPermitted)
    async def viewer_not_permitted_handler(
        request: Request, exc: ViewerNotPermitted
    ) -> JSONResponse:
        """The estate-disclosure backstop refuses — that is an authorization
        outcome, so it must read as one. Without this it fell through to the
        generic handler and became a 500 "Internal server error", which tells
        the caller nothing and looks like a fault rather than a refusal."""
        return jsonapi_error_response(str(exc), 403)

    @app.exception_handler(UploadedArtifactUnavailable)
    async def uploaded_artifact_unavailable_handler(
        request: Request, exc: UploadedArtifactUnavailable
    ) -> JSONResponse:
        """An operator-uploaded cached artifact's object is gone, or is not what
        was recorded for it (#2599).

        **503 with the artifact named**, and here rather than in an `except` on
        each serve route: `substrate.lookup_present` is called from several of
        them, in some cases above any `try`, so a per-route translation is a
        predicate written six times with one of them eventually missed. Without
        a handler at all it falls through to the generic net and becomes a 500
        "Internal server error", which tells an installing client nothing and
        reads as a fault in Terrapod rather than as missing bytes somebody has
        to put back.

        503 rather than 404 for the same reason sealing answers 503: the
        artifact is not absent, it is unservable, and telling a developer the
        package does not exist sends them to look in the wrong place entirely.
        The message names what to do, because nothing automatic can -- an
        uploaded artifact has no upstream to re-fetch it from.
        """
        logger.warning(
            "Refusing to serve an uploaded artifact that does not match its record",
            path=request.url.path,
            reason=str(exc),
        )
        return jsonapi_error_response(str(exc), 503)

    def _registry_surface(request: Request) -> bool:
        """True for the OCI registry's own paths.

        Every handler below answers in the house JSON:API envelope, which is
        correct everywhere except here: `/v2/` is one of the three surfaces
        deliberately exempt from it (with the runner protocol and the OAuth
        token endpoints), because an unchangeable client dictates the shape.
        A container client that gets `{"errors": [{"detail": ...}]}` where it
        expects `{"errors": [{"code": ...}]}` cannot read it, and `docker push`
        prints a bare `unknown error` -- which `services/oci/errors.py` predicts
        in its own module docstring and is exactly what #2562 produced.

        `OCIError` already renders correctly through the router's own handler.
        This is for the app-wide nets BELOW it, which no route raises on purpose
        and which therefore nobody noticed were leaking the wrong envelope.
        """
        path = request.url.path
        return path == "/v2" or path.startswith("/v2/")

    def _registry_error(error, message: str) -> JSONResponse:
        from terrapod.api.routers.oci import API_VERSION_HEADER
        from terrapod.services.oci.errors import oci_error_response

        return oci_error_response(error, message=message, headers=dict(API_VERSION_HEADER))

    @app.exception_handler(IntegrityError)
    async def integrity_error_handler(request: Request, exc: IntegrityError) -> JSONResponse:
        logger.warning(
            "Integrity constraint violation",
            path=str(request.url.path),
            error=str(getattr(exc, "orig", exc)),
        )
        if _registry_surface(request):
            # A 500, not the 409 served elsewhere, and deliberately: every write
            # on the registry surface is conflict-tolerant at the DATABASE (#2562
            # replaced four check-then-act guards with `ON CONFLICT`), so an
            # integrity violation reaching here is our bug rather than the
            # client's request. A 409 would tell the client its push was wrong.
            from terrapod.services.oci.errors import UNKNOWN

            return _registry_error(UNKNOWN, "the registry could not complete the write")
        return jsonapi_error_response("Resource already exists or violates a constraint", 409)

    @app.exception_handler(DataError)
    async def data_error_handler(request: Request, exc: DataError) -> JSONResponse:
        """A value the database refused on its own terms — longer than its
        column, or the wrong type for it. That is the caller's input being
        wrong, so it reads as 422.

        It arrived as a bare 500 because `DataError` is a *sibling* of
        `IntegrityError` under `DatabaseError`, not a subclass, so neither the
        in-handler `except IntegrityError` blocks nor the 409 net above ever saw
        it: a 300-character rule name reached the commit and came back as
        "Internal server error". The driver echoes the offending value in
        `orig`, so only its type is logged and the response names no value.
        """
        logger.warning(
            "Value rejected by the database",
            path=str(request.url.path),
            error=type(getattr(exc, "orig", exc)).__name__,
        )
        return jsonapi_error_response("A value is too long or not of the expected type", 422)

    @app.exception_handler(httpx.HTTPError)
    async def upstream_error_handler(request: Request, exc: httpx.HTTPError) -> JSONResponse:
        """An upstream provider failed, so say which one and how.

        Reaching the catch-all below turned every VCS outage into a bare
        "Internal server error" — during a GitHub incident, queueing a run
        returned 500 with nothing to distinguish "GitHub is broken" from "you
        misconfigured this workspace" or "Terrapod has a bug". 502 rather than
        500 is the honest answer: the request was fine and we are the gateway.

        This is the backstop, not the explanation. A handler that knows what it
        was doing should catch the failure itself and say so in the caller's
        terms; this exists so that the ones which don't cannot present someone
        else's outage as ours.
        """
        status = 502
        upstream = ""
        request_url = getattr(exc, "request", None)
        if request_url is not None:
            # Host and path only. A redirected archive download can carry a
            # credential in the query string, and this string is returned to
            # the caller and written to the log.
            url = request_url.url
            upstream = f"{url.host}{url.path}"
        if isinstance(exc, httpx.TimeoutException):
            status = 504
            detail = f"Upstream service timed out ({upstream or 'unknown host'})"
        elif isinstance(exc, httpx.HTTPStatusError):
            detail = (
                f"Upstream service returned HTTP {exc.response.status_code} "
                f"({upstream or 'unknown host'})"
            )
        else:
            detail = f"Could not reach upstream service ({upstream or 'unknown host'})"

        logger.warning(
            "Upstream provider error",
            path=str(request.url.path),
            upstream=upstream,
            status=status,
            error=str(exc),
        )
        return jsonapi_error_response(detail, status, headers={UPSTREAM_FAILURE_HEADER: "upstream"})

    # Global exception handler
    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        """Global exception handler for unhandled errors."""
        logger.error("Unhandled exception", exc_info=exc, path=str(request.url.path))
        if _registry_surface(request):
            from terrapod.services.oci.errors import UNKNOWN

            return _registry_error(UNKNOWN, "internal server error")
        return jsonapi_error_response("Internal server error", 500)

    # ── API prefix conventions ──────────────────────────────────────
    #
    # Terrapod has two distinct API namespaces:
    #
    # * `/api/v2/` — TFE V2 compatibility surface only. Paths must match
    #   the official HCP Terraform / TFE V2 spec so go-tfe / terraform CLI
    #   work unchanged. Permanent home; never deprecated wholesale.
    #
    # * `/api/terrapod/v1/` — Terrapod-specific extensions (admin,
    #   labels, roles, audit, listener protocol, runner artifacts, auth
    #   sessions, etc.). All Terrapod-only endpoints live here from
    #   v0.23.0 onward.
    #
    # The legacy `/api/v2/` aliases for Terrapod-only routes (the
    # transitional dual-mount #269 introduced and the v0.23.x release
    # window kept) were removed in v0.24.0 — see #278. Terrapod-native
    # endpoints are served at `/api/v1/` (canonical) and `/api/terrapod/v1/` (alias). `/api/v2/`
    # remains the permanent home for the TFE V2 CLI surface that
    # `terraform` / `tofu` / `tfci` consume (see docs/tfe-cli-surface.md);
    # that is not deprecated and is unaffected by #278.
    # `/api/v1` is the canonical Terrapod-native API (#1529). `/api/terrapod/v1`
    # is a deprecated alias kept for the support window, because our own runner
    # and listener images construct it directly and are expected to lag the API
    # by minors — see docs/deprecations.md for the sunset date.
    # Imported, not re-declared. These were local literals, so the prefix string
    # had two producers -- in a module whose own comment says it exists "so the
    # header and the docs have one source" (#2817).
    TERRAPOD_PREFIX = NATIVE_PREFIX
    TERRAPOD_LEGACY_PREFIX = NATIVE_LEGACY_PREFIX

    def include_terrapod(router) -> None:
        """Mount a Terrapod-native router at `/api/v1/` and, for the support
        window, at the deprecated `/api/terrapod/v1/` alias.

        Any prefix on the router itself stacks (e.g. audit's own
        `prefix="/admin"` becomes `/api/v1/admin/...`).

        Both mounts come from this one helper so they cannot drift: a new
        endpoint appears at both prefixes automatically, and there is no way to
        add one to the canonical path and forget the alias. The alias is
        excluded from the OpenAPI schema so `/api/docs` documents the canonical
        path only — it is still a real route, and the route contract walks
        `app.routes`, so both remain pinned.
        """
        app.include_router(router, prefix=TERRAPOD_PREFIX)
        app.include_router(router, prefix=TERRAPOD_LEGACY_PREFIX, include_in_schema=False)

    def include_tfe(router) -> None:
        """Mount a TFE-compatibility router at `/api/tfe/v2/` and, for the
        support window, at the deprecated `/api/v2/` alias (#1528).

        Same shape as `include_terrapod` and for the same reason: both mounts
        come from one place, so a route cannot appear on one prefix and not the
        other. `/api/v2` is what every `terraform`/`tofu` client and every runner
        image in the field already holds, so it keeps serving; the canonical path
        is advertised in service discovery, which the CLI honours.
        """
        app.include_router(router, prefix=TFE_PREFIX)
        app.include_router(router, prefix=TFE_LEGACY_PREFIX, include_in_schema=False)

    # The machine-readable half of the deprecation (#1529). docs/deprecations.md
    # tells automated clients to watch for these headers, and until now nothing
    # emitted them — the first real deprecation would have shipped with the
    # signal its own policy promises. Applied by middleware rather than
    # per-handler because the aliases are 554 routes; marking them by hand would
    # miss some, and the ones missed would be invisible.
    #
    # It DERIVES its subject from `DEPRECATED_PREFIX_SUNSETS` rather than naming a
    # prefix. It used to name exactly one — the native alias — so `/api/v2` and
    # `/v1/providers` emitted no `Deprecation` and no `Sunset` at all, for the
    # whole window, while the page documented a floor for all three and told
    # clients to act on the headers (#2817). Nobody wrote that bug: two prefixes
    # arrived after a hand-written list, which is the failure mode a derived
    # subject exists to remove.
    #
    # Longest prefix first, so `/api/v1` cannot shadow a longer alias that starts
    # with it. No such pair exists today — this is ordering that cannot go wrong
    # rather than a fix for a case in the tree.
    _deprecated_prefixes = sorted(DEPRECATED_PREFIX_SUNSETS, key=len, reverse=True)

    @app.middleware("http")
    async def _signal_legacy_prefix_deprecation(request, call_next):
        response = await call_next(request)
        path = request.scope.get("path", "")
        for prefix in _deprecated_prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                mark_deprecated(response, sunset=DEPRECATED_PREFIX_SUNSETS[prefix])
                break
        return response

    # Health endpoints (no prefix)
    app.include_router(health_router)

    # Filesystem storage routes (presigned URL handlers) — Terrapod-only
    # dev backend. filesystem.py emits presigned URLs under the canonical
    # /api/v1 prefix; the deprecated alias serves them too.
    from terrapod.storage.filesystem_routes import router as fs_router

    include_terrapod(fs_router)

    # Auth routes — Terrapod-specific session/SSO management.
    from terrapod.api.routers.auth import router as auth_router

    include_terrapod(auth_router)

    # OAuth2 routes (terraform login flow). The OAuth + service-discovery
    # paths stay at their canonical locations (/.well-known/terraform.json,
    # /oauth/*) — those are external standards, not Terrapod-versioned.
    # The Terrapod-only cli-login-status check moves to /api/terrapod/v1.
    from terrapod.api.routers.oauth import (
        extensions_router as oauth_extensions_router,
    )
    from terrapod.api.routers.oauth import (
        router as oauth_router,
    )

    app.include_router(oauth_router)
    include_terrapod(oauth_extensions_router)

    # Workspace extension routes (SSE, vcs-refs) — Terrapod-specific.
    # MUST come before tfe_v2 so /workspace-events isn't matched as a
    # workspace_id parameter on either prefix.
    from terrapod.api.routers.workspace_extensions import router as workspace_extensions_router

    include_terrapod(workspace_extensions_router)

    # Inbound OIDC federation trust policies (#2782) — Terrapod-native management.
    from terrapod.api.routers.oidc_trust import router as oidc_trust_router

    include_terrapod(oidc_trust_router)

    # The inbound OIDC token exchange (#2782). UNAUTHENTICATED by necessity — the
    # presented token is the credential.
    from terrapod.api.routers.oidc_exchange import router as oidc_exchange_router

    include_terrapod(oidc_exchange_router)

    # TFE V2 CLI-contract routes — the verified subset of the TFE V2 spec
    # that terraform/tofu/tfci consume (see docs/tfe-cli-surface.md).
    # The one workspace-management path the CLI doesn't call (DELETE by
    # id) lives in extensions_router, mounted only under /api/terrapod/v1.
    from terrapod.api.routers.tfe_v2 import (
        dual_router as tfe_v2_dual_router,
    )
    from terrapod.api.routers.tfe_v2 import (
        extensions_router as tfe_v2_extensions_router,
    )
    from terrapod.api.routers.tfe_v2 import (
        router as tfe_v2_router,
    )

    include_tfe(tfe_v2_router)
    include_terrapod(tfe_v2_extensions_router)
    # Locking and state-version reads are not Terraform concepts, so they answer
    # on both surfaces (#1911). The handlers scope themselves on the request's
    # prefix — see the `dual_router` comment in routers/tfe_v2.py. Purely
    # additive: no route moves, and the TFE mount behaves exactly as before.
    include_tfe(tfe_v2_dual_router)
    include_terrapod(tfe_v2_dual_router)

    # State management routes — Terrapod-specific (delete, rollback, upload).
    from terrapod.api.routers.state_management import router as state_management_router

    include_terrapod(state_management_router)

    # Token CRUD routes — Terrapod-native management surface (the CLI
    # creates tokens via the /oauth flow, never via these endpoints).
    from terrapod.api.routers.tokens import router as tokens_router

    include_terrapod(tokens_router)

    # Registry routes — module CLI download protocol stays at /api/v2 (the
    # CLI hits this on `terraform init`). Module management (private-module
    # CRUD + version + /vcs) and workspace-links are Terrapod-native and
    # mounted only under /api/terrapod/v1.
    from terrapod.api.routers.registry_modules import (
        management_router as registry_modules_management_router,
    )
    from terrapod.api.routers.registry_modules import (
        router as registry_modules_router,
    )
    from terrapod.api.routers.registry_modules import (
        workspace_links_router as module_workspace_links_router,
    )

    include_tfe(registry_modules_router)
    include_terrapod(registry_modules_management_router)
    include_terrapod(module_workspace_links_router)

    # Provider registry — CLI download protocol stays at /api/v2; provider
    # management is Terrapod-native under /api/terrapod/v1.
    from terrapod.api.routers.registry_providers import (
        management_router as registry_providers_management_router,
    )
    from terrapod.api.routers.registry_providers import (
        router as registry_providers_router,
    )

    include_tfe(registry_providers_router)
    include_terrapod(registry_providers_management_router)

    # GPG keys — Terrapod-native (the CLI reads provider GPG keys from the
    # provider download response, not via this admin endpoint). Canonical
    # under /api/terrapod/v1; the historical TFE path
    # /api/registry/private/v2/gpg-keys was removed in v0.24.0 (#278).
    from terrapod.api.routers.gpg_keys import router as gpg_keys_router

    include_terrapod(gpg_keys_router)

    # Ansible execution environments (#2154) — Terrapod-native: no CLI consumes
    # it. `include_terrapod`, never a bare mount, so the deprecated alias is
    # served too; mounting the prefix directly serves only the canonical path,
    # which is a removal for anything that lags.
    from terrapod.api.routers.ansible import router as ansible_router

    include_terrapod(ansible_router)

    # `include_terrapod`, never the prefix directly: the alias mount is what a
    # lagging consumer still reaches, and mounting one prefix silently drops it.
    from terrapod.api.routers.storage import router as storage_router

    include_terrapod(storage_router)

    # Caching routes (provider mirror, binary cache)
    from terrapod.api.routers.provider_mirror import router as provider_mirror_router

    # The provider network mirror (#1528). Canonical under the native API with
    # the other pull-through caches; `/v1/providers` stays for the window because
    # runner images write that URL into the Job's CLI config themselves and are
    # expected to lag the API.
    app.include_router(provider_mirror_router, prefix=MIRROR_PREFIX)
    app.include_router(provider_mirror_router, prefix=MIRROR_LEGACY_PREFIX, include_in_schema=False)

    # OCI Distribution registry (#1408). Root-mounted at /v2/ because the spec
    # mandates that prefix; its exception handler is registered on the app so no
    # route can accidentally answer a container client in the house error shape.
    # Not mounted at all when the engine that needs it is switched off (#1429):
    # the routes do not exist rather than existing and refusing, so a
    # terraform-only deployment carries no registry, in its schema or anywhere
    # else. `GET /v2/` then 404s as an ordinary unrouted path, which is precisely
    # the "not a v2 registry" answer a container client probes for.
    from terrapod.api.routers.oci import oci_error_handler
    from terrapod.api.routers.oci import router as oci_router
    from terrapod.services.oci.errors import OCIError

    app.include_router(oci_router)
    app.add_exception_handler(OCIError, oci_error_handler)

    # The operator surface — repository deletion, untagged listing, collect
    # now (#1423). Native rather than /v2/, and mounted under the same gate:
    # it exists only for the registry, so it goes when the registry does.
    from terrapod.api.routers.oci_admin import router as oci_admin_router

    include_terrapod(oci_admin_router)

    from terrapod.api.routers.binary_cache import router as binary_cache_router

    include_terrapod(binary_cache_router)

    # Warm-ahead submission + status (#1420). One router for every cache so a
    # job's status stays reachable regardless of which of them is enabled.
    from terrapod.api.routers.cache_warm import router as cache_warm_router

    include_terrapod(cache_warm_router)

    # Admin list, totals and eviction for the package cache and the VCS archive
    # cache (#2474), and the operator-upload routes with them.
    #
    # All unconditional. These were once gated per capability, and the gating is
    # what produced the defects: a namespace half-present, four routes answering
    # and a fifth gone, and an upload route that could store an artifact into a
    # cache nothing would serve. A cache is part of what Terrapod is -- as the
    # provider mirror and the module registry always were -- so there is nothing
    # left to switch off and nothing to keep consistent.
    from terrapod.api.routers.cache_admin import build_upload_router
    from terrapod.api.routers.cache_admin import package_router as cache_admin_package_router
    from terrapod.api.routers.cache_admin import router as cache_admin_router

    include_terrapod(cache_admin_package_router)
    include_terrapod(build_upload_router())
    include_terrapod(cache_admin_router)

    # Language package proxies — PyPI and npm (#1417). Native surface rather than
    # a root mount: both clients take their registry URL as configuration, so
    # unlike /v2/ there is no mandated prefix to honour, and the BFF's existing
    # /api/* route proxies them with no further wiring.
    # All six ecosystems, always: `build_router` no longer returns None and no
    # longer mounts per ecosystem. Which engines a deployment happens to run is
    # not a reason for the proxy to be absent, and six switches were sixty-four
    # configurations of which one was ever exercised.
    from terrapod.api.routers.package_cache import build_router as build_package_cache_router

    include_terrapod(build_package_cache_router())

    # Cost-estimation pricesheet cache (#871) — runner-facing download + admin.
    from terrapod.api.routers.cost_estimation import router as cost_estimation_router

    include_terrapod(cost_estimation_router)

    # Variable endpoints
    from terrapod.api.routers.variables import dual_router as variables_dual_router
    from terrapod.api.routers.variables import native_router as variables_native_router
    from terrapod.api.routers.variables import router as variables_router

    include_tfe(variables_router)
    include_terrapod(variables_native_router)
    # The only router mounted on BOTH surfaces, and deliberately: its routes are
    # the ones whose representation differs between them (#1898). See the
    # `dual_router` comment in routers/variables.py. Purely additive — no route
    # moves, and every existing caller is on the prefix it always was.
    include_tfe(variables_dual_router)
    include_terrapod(variables_dual_router)

    # Vault diagnostics (#1663): admin instance status + reference checks.
    # Mounted unconditionally so the route surface never depends on config;
    # with Vault off the handlers answer "disabled".
    from terrapod.api.routers.vault_diagnostics import router as vault_diagnostics_router

    include_terrapod(vault_diagnostics_router)

    # Agent pool endpoints — Terrapod-native management (pool CRUD,
    # token CRUD, listener-protocol). The CLI never manages pools, so
    # canonical paths drop the /organizations/default/ segment (Terrapod
    # is single-org — see CLAUDE.md rule #9).
    from terrapod.api.routers.agent_pools import (
        listener_router as listener_protocol_router,
    )
    from terrapod.api.routers.agent_pools import (
        router as agent_pools_router,
    )

    include_terrapod(agent_pools_router)
    include_terrapod(listener_protocol_router)

    # Read-only labels browser (cross-entity: workspaces, pools, modules, providers).
    from terrapod.api.routers.labels import router as labels_router

    include_terrapod(labels_router)

    # Run endpoints — TFE-spec stays at /api/v2; Terrapod-only extensions
    # (listener protocol, runner-driven completion, SSE streams, retry)
    # are Terrapod-native under /api/terrapod/v1.
    from terrapod.api.routers.runs import (
        extensions_router as runs_extensions_router,
    )
    from terrapod.api.routers.runs import (
        router as runs_router,
    )

    # Mounted on BOTH surfaces (#1572), like the variables router (#1898).
    # `tfci` and the `cloud` block drive these routes, so they cannot move off
    # the compatibility surface — but Terrapod's own UI has to reach them for a
    # workspace of ANY engine, and on the compatibility surface a non-Terraform
    # workspace correctly does not exist. One handler, two answers, decided by
    # `load_workspace_scoped` from the request's own prefix.
    include_tfe(runs_router)
    include_terrapod(runs_router)
    include_terrapod(runs_extensions_router)

    # Run artifact endpoints (runner token auth) — Terrapod runner protocol.
    from terrapod.api.routers.run_artifacts import router as run_artifacts_router

    include_terrapod(run_artifacts_router)

    # Configuration version endpoints — TFE-spec stays at /api/v2; the
    # Terrapod download/diff/ticket extensions are Terrapod-native under
    # /api/terrapod/v1.
    from terrapod.api.routers.config_versions import (
        extensions_router as config_version_extensions_router,
    )
    from terrapod.api.routers.config_versions import (
        router as config_versions_router,
    )

    include_tfe(config_versions_router)
    include_terrapod(config_versions_router)
    include_terrapod(config_version_extensions_router)

    # VCS connection endpoints — Terrapod-native. Canonical paths at
    # /api/terrapod/v1/vcs-connections{,/{id}}.
    from terrapod.api.routers.vcs_connections import (
        router as vcs_connections_router,
    )

    include_terrapod(vcs_connections_router)

    # Autodiscovery rules — Terrapod-native, introduced in v0.24 (#283).
    # No legacy alias: this surface didn't exist in v0.22, so /api/v2 has
    # nothing to preserve.
    from terrapod.api.routers.autodiscovery_rules import (
        router as autodiscovery_rules_router,
    )

    include_terrapod(autodiscovery_rules_router)

    # Module autodiscovery rules (#1584).
    from terrapod.api.routers.module_autodiscovery_rules import (
        router as module_autodiscovery_rules_router,
    )

    include_terrapod(module_autodiscovery_rules_router)

    # Bulk workspace operations — Terrapod-native admin (#318): search +
    # all-or-nothing bulk-update of fields/run-tasks/notifications.
    from terrapod.api.routers.workspace_bulk import router as workspace_bulk_router

    include_terrapod(workspace_bulk_router)

    # Service catalog (#535): provider-template + catalog-item management +
    # provision flow. The router self-gates on settings.catalog.enabled (404
    # when disabled), so it is always mounted.
    from terrapod.api.routers.catalog import router as catalog_router

    include_terrapod(catalog_router)

    # AI onboarding (#824) — discover existing resources → copy-pasteable
    # resource + import blocks. Self-gates on settings.ai_onboarding.enabled
    # (404 when disabled), so it is always mounted.
    from terrapod.api.routers.onboarding import router as onboarding_router

    include_terrapod(onboarding_router)

    # VCS webhook event receiver — Terrapod-specific.
    from terrapod.api.routers.vcs_events import router as vcs_events_router

    include_terrapod(vcs_events_router)

    # Role CRUD — Terrapod-specific RBAC.
    from terrapod.api.routers.roles import router as roles_router

    include_terrapod(roles_router)

    # Role assignment management — Terrapod-specific RBAC.
    from terrapod.api.routers.role_assignments import router as role_assignments_router

    include_terrapod(role_assignments_router)

    # Run trigger endpoints — Terrapod-native management (CLI doesn't use).
    from terrapod.api.routers.run_triggers import router as run_triggers_router

    include_terrapod(run_triggers_router)

    # Execution hooks — Terrapod-native library of custom-shell steps run in the
    # runner Job at fixed points (#619). Admin-managed; associated to workspaces.
    from terrapod.api.routers.execution_hooks import (
        router as execution_hooks_router,
    )

    include_terrapod(execution_hooks_router)

    # Slack account-linking — bind a Slack identity to a Terrapod identity (#556).
    from terrapod.api.routers.slack import router as slack_router

    include_terrapod(slack_router)

    # VCS identity links — a VCS account that may act as a Terrapod user on PR comments.
    from terrapod.api.routers.vcs_identity_links import router as vcs_identity_links_router

    include_terrapod(vcs_identity_links_router)

    # Remote-state consumer allowlist — Terrapod-native management of the
    # producer-controlled cross-workspace `terraform_remote_state` grants
    # (#344). The CLI never manages these; the read-path authorization
    # consuming the allowlist lives in tfe_v2.py on the existing
    # CLI-contract endpoints.
    from terrapod.api.routers.remote_state_consumers import (
        router as remote_state_consumers_router,
    )

    include_terrapod(remote_state_consumers_router)

    # Ansible inventory: the hosts a workspace declares through its own
    # Terraform (#1968) and the inventory object those hosts resolve into
    # (#1967). The resolved read writes nothing -- dynamic inventory was
    # declined (#1970), so every source is static and resolving is a query.
    # Native only -- no CLI consumes it. Nothing is created for a workspace that never
    # declares a host, so a terraform/tofu-only deployment carries no rows and
    # sees no surface (#1986 withdrew the engine on/off switch, so this is keyed
    # on data rather than on a flag).
    from terrapod.api.routers.inventory import router as inventory_router

    include_terrapod(inventory_router)

    # OPA policy-as-code enforcement — Terrapod-native management of
    # policy sets + policies, plus per-run policy evaluations and the
    # admin override action (#343).
    from terrapod.api.routers.policy_sets import router as policy_sets_router

    include_terrapod(policy_sets_router)

    # Security scanning (#1036): deterministic Checkov/Trivy IaC-misconfig scan
    # stage — runner config/results + run-read + admin override.
    from terrapod.api.routers.ai_policy import router as ai_policy_router
    from terrapod.api.routers.security_scanning import router as security_scanning_router

    include_terrapod(security_scanning_router)
    include_terrapod(ai_policy_router)

    # The Pulumi service surface (#1522) — `pulumi login` and a stack's state,
    # secrets and update lifecycle.
    #
    # Mounted unconditionally (#1986). It has no `enabled` flag of its own and
    # there is no longer an engine switch above it: the surface exists because
    # Terrapod can run Pulumi, and a deployment that does not simply never calls
    # it. Nothing here is reachable without a Pulumi workspace to name.
    from terrapod.api.routers.pulumi_service import router as pulumi_router
    from terrapod.api.routers.run_artifacts import (
        pulumi_router as pulumi_run_artifacts_router,
    )

    include_terrapod(pulumi_router)
    # The stack-handover artifact routes, mounted beside the surface above and
    # on the same reasoning. An agent run no longer uses them: since #1881 it drives
    # the service surface directly and its state is checkpointed there, so
    # nothing fetches or uploads a deployment through these. They are kept
    # because retiring an API surface is its own decision, not a side effect
    # of changing where the runner puts its state.
    include_terrapod(pulumi_run_artifacts_router)

    # Per-workspace cloud identity (#1901). The mint and the key admin ride the
    # native surface; the two issuer GETs are mounted at the ROOT, beside
    # `/.well-known/terraform.json`, because a cloud fetches them at a fixed
    # well-known path and cannot be told to look under an API prefix.
    #
    # Mounted only when an issuer is published, and that is the opt-in: a
    # deployment that has not enabled it serves no discovery document and no
    # JWKS at all, which says "there is no trust root here" far more clearly
    # than a 404 on a path that exists.
    from terrapod.api.routers.cloud_identity import router as cloud_identity_router

    include_terrapod(cloud_identity_router)

    from terrapod.config import settings as _issuer_settings

    if _issuer_settings.auth.oidc_issuer.enabled:
        from terrapod.api.routers.oidc_issuer import router as oidc_issuer_router

        app.include_router(oidc_issuer_router)

    # Audit log query endpoint — Terrapod-specific.
    from terrapod.api.routers.audit import router as audit_router

    include_terrapod(audit_router)

    # Encryption-at-rest status (admin only) — Terrapod-specific (#553).
    from terrapod.api.routers.encryption import router as encryption_router

    include_terrapod(encryption_router)

    # Undelete surface for deleted workspaces (admin only) — Terrapod-specific
    # (#1253). Not a TFE concept; there is no CLI client for it.
    from terrapod.api.routers.deleted_workspaces import router as deleted_workspaces_router

    include_terrapod(deleted_workspaces_router)

    # Node identity + current role, for leader/follower resolution (#960).
    # Unauthenticated by necessity: the probe runs before trust exists between
    # nodes and discloses only an operator-chosen name and a role.
    from terrapod.api.routers.ha import router as ha_router

    include_terrapod(ha_router)

    # Peer replication reads (#960 phase 3, #1110). Gated on `get_peer_identity`,
    # which accepts a `peer` token and which nothing else accepts.
    from terrapod.api.routers.replication import router as replication_router

    include_terrapod(replication_router)

    # User management endpoints — Terrapod-native. Canonical paths at
    # /api/terrapod/v1/users{,/{email}}.
    from terrapod.api.routers.users import (
        router as users_router,
    )

    include_terrapod(users_router)

    # Notification configuration endpoints — Terrapod-native management.
    from terrapod.api.routers.notification_configurations import (
        router as notification_configurations_router,
    )

    include_terrapod(notification_configurations_router)

    # Run task endpoints — task-stages (read + override) stay at /api/v2
    # because the CLI's cloud backend reads them on every run; everything
    # else (workspace-scoped task definition CRUD + callback receiver) is
    # Terrapod-native under /api/terrapod/v1.
    from terrapod.api.routers.run_tasks import (
        extensions_router as run_tasks_extensions_router,
    )
    from terrapod.api.routers.run_tasks import (
        router as run_tasks_router,
    )

    include_tfe(run_tasks_router)

    # Policy checks (#1704): the TFE shape of the OPA and security-scan gates,
    # which the CLI reads after a plan and can override.
    from terrapod.api.routers.policy_checks import router as policy_checks_router

    include_tfe(policy_checks_router)
    include_terrapod(run_tasks_extensions_router)

    return app


# Application instance
app = create_application()
