"""Delete markers for workspace undelete (#1253).

Deleting a workspace removes its rows — `StateVersion` goes by CASCADE — but
**nothing removes the state blobs**. They stay at `state/{workspace_id}/…`
indefinitely. So the data survives a delete; what is destroyed is the index
saying which id had which name.

That has two consequences this module addresses together, because they are the
same fact seen from two sides:

  * a workspace deleted by mistake is recoverable in principle and unfindable
    in practice; and
  * `artifact_retention_service` reaps state by walking `StateVersion` **rows**,
    so once CASCADE removes them the blobs are permanently unreachable by the
    reaper — every workspace ever deleted still occupies storage, forever.

A marker written at delete time fixes both: it names the workspace, dates the
deletion, and gives the reaper something to age.

**The marker body is the contract, not its object metadata and not its
mtime.** `blob_sync._copy_one` streams a replicated object in with no
`metadata=` and the destination stamps a fresh `last_modified`, so anything
carried outside the body is lost or falsified on a standby — a marker dated by
mtime would read as "deleted just now" after every replication cycle and never
age out. The body is the one thing replication copies faithfully and
size-verifies.

**No secrets, ever.** This object lands in the bucket, replicates to a peer, and
is readable by anyone with storage access. Variable *values* never go in — only
their names, which is what an operator needs to know what to recreate. The VCS
connection is referenced by id; its credential is never copied here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid as uuid_mod
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.crypto.state import decrypt_state_bytes, encrypt_state_bytes
from terrapod.db.models import (
    DEFAULT_SSH_HOST_KEY_POLICY,
    StateVersion,
    Variable,
    Workspace,
)
from terrapod.logging_config import get_logger
from terrapod.services import workspace_settings
from terrapod.services.label_validation import sanitize_labels
from terrapod.services.parallelism import DEFAULT_PARALLELISM
from terrapod.services.workspace_name import validate_workspace_name
from terrapod.storage import get_storage
from terrapod.storage.keys import (
    DELETED_MARKER_PREFIX,
    deleted_workspace_marker_key,
    state_key,
)
from terrapod.storage.protocol import ObjectNotFoundError, ObjectStore

logger = get_logger(__name__)

#: Bumped only on a breaking change to the body shape. A reader that does not
#: recognise the version still gets `deleted_at` and `workspace_name`, which
#: are the two fields the undelete list cannot work without — so keep those at
#: the top level of every future version.
MARKER_VERSION = 1

#: Written by the delete path, with a true deletion timestamp.
REASON_DELETED = "deleted"
#: Written by the reaper on first sight of an orphan it has no marker for —
#: a workspace deleted before this shipped, or one whose marker write failed.
#: `deleted_at` is then the discovery time, not the real deletion time, which
#: is why the two reasons are distinguishable.
REASON_DISCOVERED = "discovered-orphaned"


def _settings_snapshot(ws: Workspace) -> dict[str, Any]:
    """The workspace's own configuration, as it was at delete time.

    Restoring these is what makes an undelete useful rather than merely a state
    recovery — labels and ownership especially, since those are what a
    workspace is found by afterwards.

    Every field here is non-secret by construction. Nothing that holds or
    references a credential value belongs in this dict; `vcs_connection_id` is
    a pointer to a connection whose token stays in the database.
    """
    return {
        "labels": dict(ws.labels or {}),
        "owner_email": ws.owner_email,
        "execution_mode": ws.execution_mode,
        # Which engine, not which binary — restoring without it would bring a
        # workspace back as Terraform regardless of what it was (#1407).
        "engine": ws.engine,
        # How a Pulumi update is executed, not something that can start one (#1553).
        "pulumi_bind_plan": ws.pulumi_bind_plan,
        "execution_backend": ws.execution_backend,
        "engine_version": ws.engine_version,
        "terragrunt_enabled": ws.terragrunt_enabled,
        "terragrunt_version": ws.terragrunt_version,
        "working_directory": ws.working_directory,
        # Identity, not decoration (#1570): a restored Pulumi workspace without
        # its stack addresses different state, and would collide with its own
        # siblings in the same directory on the (directory, stack) lookup.
        "stack": ws.stack,
        "var_files": list(ws.var_files or []),
        "oidc_audiences": dict(ws.oidc_audiences or {}),
        "resource_cpu": ws.resource_cpu,
        # The Ansible execution environment's own pair (#2154).
        "ee_resource_cpu": ws.ee_resource_cpu,
        "ee_resource_memory": ws.ee_resource_memory,
        "parallelism": ws.parallelism,
        "configure_parallelism": ws.configure_parallelism,
        "storage_location": ws.storage_location,
        "ansible_version": ws.ansible_version,
        "ansible_execution_environment": ws.ansible_execution_environment,
        "ansible_collections": list(ws.ansible_collections or []),
        "ssh_host_key_policy": ws.ssh_host_key_policy,
        # Which operations the workspace had (#1966). Snapshotted because the
        # restore path is one of the sites a new declaration is easiest to miss:
        # omit them and restoring a configure-only workspace brings it back as
        # an ordinary plan/apply one -- the column defaults, silently, with its
        # declared inventory still attached and nothing to run it.
        "plan_apply_enabled": ws.plan_apply_enabled,
        "configure_enabled": ws.configure_enabled,
        # And the third, for the identical reason (#2939): omit it and a
        # restored Helm workspace comes back with its declared releases attached
        # and no compare or deploy phase to act on them.
        "helm_enabled": ws.helm_enabled,
        # Which of them got the prominent button (#2479). Snapshotted for the
        # same reason as the pair above, and it is the half this project has
        # recorded being missed twice: a default flip or a new declaration
        # touches more sites than the obvious ones, AND THE RESTORE PATH IS ONE
        # OF THEM. A restored workspace that came back offering the most
        # complete run again would quietly undo a deliberate choice, on exactly
        # the workspace whose everyday action is not the biggest one.
        "default_run_kind": ws.default_run_kind,
        # How a configure STARTS (#1974). Snapshotted for the same reason as
        # the declaration above: a restored workspace that came back with its
        # triggers off would stop configuring on push with nothing to say why,
        # and an operator would look at the playbook rather than at the
        # restore.
        "auto_configure_enabled": ws.auto_configure_enabled,
        "configure_all_hosts": ws.configure_all_hosts,
        "dynamic_inventory_enabled": ws.dynamic_inventory_enabled,
        "inventory_scripts_enabled": ws.inventory_scripts_enabled,
        "configure_after_apply": ws.configure_after_apply,
        # The Ansible roots and run defaults (#1929). An ordinary path now, so
        # it snapshots and restores like `working_directory` beside it.
        "config_directory": ws.config_directory,
        "inventory_paths": list(ws.inventory_paths or []),
        "default_playbook": ws.default_playbook,
        "playbooks": list(ws.playbooks or []),
        "default_limit": ws.default_limit,
        "hard_limit": ws.hard_limit,
        "resource_memory": ws.resource_memory,
        # The whole setting, which is what makes a guardrail recoverable: an
        # operator restoring a `create_update` workspace can see it was
        # deliberately held back from changes and destroys, rather than being
        # told only that auto-apply was on and reaching for `always` (#1313).
        # A boolean projection used to sit beside it; #2503 removed it, and the
        # `settings` dict is keyed by column name, so it went with the column.
        "auto_apply_mode": ws.auto_apply_mode,
        "auto_merge": ws.auto_merge,
        "auto_merge_strategy": ws.auto_merge_strategy,
        "plan_expiry_seconds": ws.plan_expiry_seconds,
        "security_scan_enforcement": ws.security_scan_enforcement,
        "security_scan_engine": ws.security_scan_engine,
        "security_scan_severity_threshold": ws.security_scan_severity_threshold,
        "security_scan_skip_rules": list(ws.security_scan_skip_rules or []),
        "debug_mode": ws.debug_mode,
        "allow_fork_pr_plans": ws.allow_fork_pr_plans,
        "ai_summary_mode": ws.ai_summary_mode,
        "ai_policy_mode": ws.ai_policy_mode,
        "ai_summary_context": ws.ai_summary_context,
        "slack_channel": ws.slack_channel,
        "slack_triggers": list(ws.slack_triggers) if ws.slack_triggers is not None else None,
        "slack_enabled": ws.slack_enabled,
        "trigger_prefixes": list(ws.trigger_prefixes or []),
        "vcs_connection_id": str(ws.vcs_connection_id) if ws.vcs_connection_id else None,
        "vcs_repo_url": ws.vcs_repo_url,
        "vcs_branch": ws.vcs_branch,
        "vcs_workflow": ws.vcs_workflow,
        "drift_detection_enabled": ws.drift_detection_enabled,
        "drift_detection_interval_seconds": ws.drift_detection_interval_seconds,
        "drift_ignore_rules": list(ws.drift_ignore_rules or []),
        # The schedule's CONFIGURATION (#2538). `scheduled_configure_last_at` is
        # deliberately absent: it is when the schedule fired, which is runtime
        # state, and the restore turns the schedule off anyway.
        "scheduled_configure_enabled": ws.scheduled_configure_enabled,
        "scheduled_configure_cron": ws.scheduled_configure_cron,
        "scheduled_configure_timezone": ws.scheduled_configure_timezone,
    }


async def build_marker(db: AsyncSession, ws: Workspace, deleted_by: str) -> dict[str, Any]:
    """Assemble the marker body for a workspace about to be deleted."""
    latest = (
        await db.execute(
            select(StateVersion)
            .where(StateVersion.workspace_id == ws.id)
            .order_by(StateVersion.serial.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    count = len(
        (await db.execute(select(StateVersion.id).where(StateVersion.workspace_id == ws.id)))
        .scalars()
        .all()
    )

    # Names only — never values. A sensitive variable's value is encrypted at
    # rest and must not be decrypted into a plaintext object in the bucket.
    variables = (
        (await db.execute(select(Variable).where(Variable.workspace_id == ws.id))).scalars().all()
    )

    return {
        "marker_version": MARKER_VERSION,
        "marker_reason": REASON_DELETED,
        "workspace_id": str(ws.id),
        "workspace_name": ws.name,
        "deleted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "deleted_by": deleted_by,
        "last_serial": latest.serial if latest else None,
        "lineage": latest.lineage if latest else None,
        "state_version_count": count,
        "settings": _settings_snapshot(ws),
        "variable_names": [
            {"key": v.key, "category": v.category, "sensitive": v.sensitive} for v in variables
        ],
    }


def build_discovery_marker(
    workspace_id: str, observed_at: datetime | None = None
) -> dict[str, Any]:
    """Marker for an orphan the reaper found with no marker of its own.

    The retention clock has to start somewhere, and the only defensible choice
    is when we first saw it: the newest blob's mtime is the last *state write*,
    which for a workspace last applied months before it was deleted would make
    it instantly reapable and give no undelete window at all.

    Starting at discovery means a pre-existing orphan gets the full window from
    the moment this feature ships, rather than being retroactively expired.
    """
    ts = observed_at or datetime.now(UTC)
    return {
        "marker_version": MARKER_VERSION,
        "marker_reason": REASON_DISCOVERED,
        "workspace_id": workspace_id,
        "workspace_name": None,
        "deleted_at": ts.isoformat().replace("+00:00", "Z"),
        "deleted_by": None,
        "last_serial": None,
        "lineage": None,
        "settings": {},
        "variable_names": [],
    }


async def write_marker_best_effort(workspace_id: str, body: dict[str, Any]) -> None:
    """Write a marker without letting any failure reach the caller.

    The delete has already committed by the time this runs, so raising here
    would return a 500 for a workspace that *is* gone — the operator retries,
    gets a 404, and is left believing the delete failed. Resolving the store is
    inside the guard too: an unconfigured or unavailable store must degrade to
    "no marker" (the reaper stamps it on a later cycle), never to a failed
    delete.
    """
    try:
        await write_marker(get_storage(), workspace_id, body)
    except Exception as e:  # noqa: BLE001 — a half-failed delete is worse
        logger.warning(
            "Could not write workspace delete marker",
            workspace_id=workspace_id,
            error=str(e),
        )


async def write_marker(storage: ObjectStore, workspace_id: str, body: dict[str, Any]) -> None:
    """Persist a marker. Best-effort: a failure must not fail the delete."""
    try:
        await storage.put(
            deleted_workspace_marker_key(workspace_id),
            json.dumps(body, indent=2).encode(),
            content_type="application/json",
        )
    except Exception as e:  # noqa: BLE001 — a delete that half-fails is worse
        logger.warning(
            "Failed to write workspace delete marker — the workspace is deleted but "
            "will show as an undated orphan until the reaper stamps it",
            workspace_id=workspace_id,
            error=str(e),
        )


def marker_storage_location(marker: dict[str, Any]) -> tuple[bool, str | None]:
    """``(known, location)`` -- where a deleted workspace's objects live.

    One producer, because the same question is asked by the follower copying a
    deleted workspace's objects and by the reaper deleting them, and both read it
    off `marker["settings"]` -- NOT the top level, where `storage_location` has
    never been (#2621). The restore path has always read it correctly; two new
    readers took `marker.get("storage_location")`, which is None for every marker
    ever written, and their fixtures carried the same invented shape, so the pair
    agreed with each other and not with the writer.

    ``known`` is False when the marker never recorded it -- a discovery marker,
    whose `settings` is `{}` because the row was already gone when the reaper
    stamped it. Distinguishing that from a RECORDED None is the whole point:
    a recorded None means the DEFAULT location, which is a real answer, while an
    absent key means we do not know. `DbLocationResolver.remember` coerces None to
    `default`, so teaching it an unknown pins every one of that workspace's objects
    to the wrong store -- fast and wrong, where an untaught resolver misses and
    fans out, which is slow and right.
    """
    snapshot = marker.get("settings")
    if not isinstance(snapshot, dict) or "storage_location" not in snapshot:
        return False, None
    raw = snapshot["storage_location"]
    # Deliberately NOT `workspace_settings.stored_storage_location`, which RAISES on
    # a location that has left the config. That is right for a restore -- refusing
    # beats restoring a workspace whose objects are unreachable -- and wrong here:
    # re-validating a stored value on a read path is the #316 trap, and these two
    # callers have a correct fallback (defer, or fan out) that a raise takes away.
    # The legacy literal `default` is folded the same way it is there.
    from terrapod.config import DEFAULT_STORAGE_LOCATION

    if raw is None or raw == DEFAULT_STORAGE_LOCATION:
        return True, None
    if not isinstance(raw, str) or not raw:
        return False, None
    return True, raw


async def read_marker(storage: ObjectStore, workspace_id: str) -> dict[str, Any] | None:
    """Read a marker, or None if there isn't one (or it is unreadable)."""
    try:
        raw = await storage.get(deleted_workspace_marker_key(workspace_id))
    except ObjectNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("Delete marker unreadable", workspace_id=workspace_id, error=str(e))
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as e:
        # A corrupt marker must not make an orphan immortal, but it must not
        # make it instantly reapable either — the caller treats None as
        # "unstamped" and writes a fresh discovery marker, restarting the clock.
        logger.warning("Delete marker is not valid JSON", workspace_id=workspace_id, error=str(e))
        return None
    return parsed if isinstance(parsed, dict) else None


def marker_age_days(body: dict[str, Any], now: datetime | None = None) -> float | None:
    """Age of a marker in days, or None if it carries no usable timestamp."""
    raw = body.get("deleted_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - ts).total_seconds() / 86400.0


# ---------------------------------------------------------------------------
# Restore (#1253 slice 2)
# ---------------------------------------------------------------------------
#
# Restore deliberately creates a **new workspace with a new id** and copies the
# state across, rather than re-attaching the original id to a fresh row.
#
# Re-attaching would be cheaper — the old prefix is already in the right place,
# so it would need no copy at all. It is not done, on purpose. Deleting a
# workspace should stay a consequential act; a one-keystroke undo that puts
# everything back exactly as it was invites casual deletion. Recovery here is a
# distinct, explicit, admin-only operation that produces a *new* workspace and
# says so — recoverable, but never free.
#
# The copy also leaves the original prefix and its marker untouched, so the
# retention window still governs the original and a restore can be repeated or
# reversed by deleting the restored copy.


def _state_object_keys(objects: list[Any], workspace_id: str) -> list[str]:
    """State-version blobs for a workspace, excluding backups.

    `state_backup_key` writes `{id}.backup.tfstate` into the same prefix; those
    are backups of a version, not versions, and restoring them would fabricate
    extra history.
    """
    prefix = f"state/{workspace_id}/"
    return sorted(
        o.key
        for o in objects
        if o.key.startswith(prefix)
        and o.key.endswith(".tfstate")
        and not o.key.endswith(".backup.tfstate")
    )


def _state_facts(plaintext: bytes) -> dict[str, Any]:
    """Recover a state version's metadata from the state document itself.

    This is the whole reason restore is not simply a row insert: deleting the
    workspace CASCADEd its `StateVersion` rows away, so serial and lineage no
    longer exist anywhere except inside the blobs. Reading them back is what
    makes the restored workspace continue the original state rather than start
    a new one — a fresh lineage would make the next apply fail on mismatch, or
    worse, treat live infrastructure as unmanaged.

    Runs in a worker thread (rule 13): both the parse and the digests are
    synchronous CPU over what can be a very large document.
    """
    doc = json.loads(plaintext)
    if not isinstance(doc, dict):
        raise ValueError("state document is not an object")
    serial = doc.get("serial")
    if not isinstance(serial, int):
        raise ValueError(f"state document has no usable serial: {serial!r}")
    return {
        "serial": serial,
        "lineage": str(doc.get("lineage") or ""),
        "md5": hashlib.md5(plaintext).hexdigest(),  # noqa: S324 — TFE protocol field
        "sha256": hashlib.sha256(plaintext).hexdigest(),
        "size": len(plaintext),
    }


def _pulumi_facts(plaintext: bytes, serial: int) -> dict[str, Any]:
    """`_state_facts` for a Pulumi deployment, which carries no serial or lineage.

    Terrapod issued the serials of a Pulumi stack; the document never held
    them. So a restored stack is numbered afresh, oldest version first, and the
    caller passes the number. Nothing outside Terrapod ever saw the old ones: an
    agent run reads the serial back from Terrapod, and the CLI never reads it.
    """
    doc = json.loads(plaintext)
    if doc is not None and not isinstance(doc, dict):
        raise ValueError("deployment is not an object")
    return {
        "serial": serial,
        "lineage": "",
        "md5": hashlib.md5(plaintext).hexdigest(),  # noqa: S324 — TFE protocol field
        "sha256": hashlib.sha256(plaintext).hexdigest(),
        "size": len(plaintext),
    }


def _is_uuid7_key(key: str) -> bool:
    stem = key.rsplit("/", 1)[-1].removesuffix(".tfstate")
    try:
        return uuid_mod.UUID(stem).version == 7
    except ValueError:
        return False


def _oldest_first(objects: list[Any], keys: list[str]) -> list[str]:
    """State keys in the order they were written.

    A Pulumi deployment has no serial, so the order is all a restore has to
    number its versions by. Keys are already in that order when every id is a
    time-ordered uuid7. The service surface named its versions with random
    uuid4 ids before #1564, so when any key is one of those, the object's
    write time decides and the key only breaks ties.
    """
    if all(_is_uuid7_key(k) for k in keys):
        return keys
    written = {o.key: o.last_modified for o in objects}
    return sorted(keys, key=lambda k: (written[k], k))


async def _unique_name(db: AsyncSession, wanted: str, engine: str = "terraform") -> str:
    """A free, VALID workspace name, suffixed if `wanted` is taken.

    The original name is very often free — TFE semantics release it the moment
    the workspace is deleted, which is exactly why the row is not soft-deleted.
    But it may have been reused since, and a restore must never fail for a
    reason the operator cannot fix from the UI.

    `wanted` has two sources and only one is a request body: it also arrives
    from `marker["workspace_name"]`, read out of a JSON object in the bucket
    rather than from the database. Both used to be trusted unchecked, so a
    restore could mint a workspace whose name violates the format contract —
    and the name is load-bearing (the key `cloud {}` matches on, the `/app`
    redirect, the DR state index, VCS status contexts) (#1299).

    This end SANITIZES rather than raises, following the same split as
    labels: `validate_labels` rejects interactive input, `sanitize_labels`
    strips-and-logs for a flow that must not abort. A hand-edited or corrupt
    marker should not make an otherwise-recoverable workspace permanently
    un-restorable — the operator can rename afterwards. The router validates
    the *supplied* name strictly, because that one a human can just retype.
    """
    try:
        base = validate_workspace_name(wanted, engine)[:80]
    except ValueError as e:
        logger.warning(
            "Restore name unusable — falling back",
            wanted=wanted,
            engine=engine,
            reason=str(e),
        )
        # The fallback has to satisfy the same rule it just failed, and for
        # Pulumi that means two parts: a bare name would be rejected by the very
        # validator above the next time anything checked it.
        base = "restored::workspace" if engine == "pulumi" else "restored-workspace"
    taken = await db.execute(select(Workspace.id).where(Workspace.name == base).limit(1))
    if taken.scalar_one_or_none() is None:
        return base
    for n in range(2, 100):
        candidate = f"{base}-restored-{n}"[:90]
        exists = await db.execute(select(Workspace.id).where(Workspace.name == candidate).limit(1))
        if exists.scalar_one_or_none() is None:
            return candidate
    raise ValueError(f"could not find a free name based on {base!r}")


async def delete_workspace(db: AsyncSession, ws: Workspace, *, deleted_by: str) -> None:
    """Delete a workspace so that it can be restored — the one delete path.

    The native `DELETE /workspaces/{id}` and `pulumi stack rm` both come through
    here. `stack rm` used to delete the row itself, which skipped the marker and
    the index cleanup, so a removed stack could not be found in deleted
    workspaces or restored (#1564).

    The marker is built BEFORE the delete, while the row and its variables and
    state versions are still readable (#1253). It is written after the commit:
    a marker for a workspace that then failed to delete would be a lie, and the
    delete must not fail because storage is briefly unavailable.
    """
    ws_name = ws.name
    ws_id = str(ws.id)
    marker = await build_marker(db, ws, deleted_by=deleted_by)

    await db.delete(ws)
    await db.commit()
    logger.info("Workspace deleted", workspace=ws_name, deleted_by=deleted_by)

    await write_marker_best_effort(ws_id, marker)

    # Best-effort: the break-glass index should not name a deleted workspace.
    from terrapod.services import state_index_service

    await state_index_service.remove_workspace(ws_name)


#: Upper bound on how many state versions one restore will copy when the
#: deployment's own `state_versions_keep` is disabled (0 = keep everything).
#: Without a bound, one request walks every version ever written through the
#: pod's heap — decrypt, re-encrypt, put, per document — inside a single open
#: transaction, and a workspace with a large state will exhaust the ingress
#: timeout long before it finishes (#1299). The client then sees a failure
#: while the server keeps copying.
DEFAULT_MAX_RESTORE_VERSIONS = 20


def _restored_plan_apply(settings: dict) -> bool:
    """`is not False` rather than `or True`: False is a real choice, and a
    truthiness fallback would silently re-enable plan/apply on a configure-only
    workspace. An absent key means the marker predates these columns, so the
    workspace was plan/apply."""
    return settings.get("plan_apply_enabled") is not False


def _restored_configure(settings: dict) -> bool:
    """`is True` so an absent key stays OFF rather than reading as opted in."""
    return settings.get("configure_enabled") is True


def _restored_helm(settings: dict) -> bool:
    """The same reading as `_restored_configure`, one capability along (#2939).

    `is True` rather than truthiness: an absent key means the marker predates
    the column, and every such workspace had no Helm phases. Reading it as
    opted in would restore a workspace whose runs suddenly carry a compare and
    a deploy nobody declared.
    """
    return settings.get("helm_enabled") is True


def _restored_host_key_policy(settings: dict) -> str:
    """The stored policy, or the default when the marker predates the column.

    The DIRECTION is what matters, and it is the same argument the boolean version
    of this made (#2318) with one more state to get wrong. An absent key means a
    marker written before the policy existed, and every such workspace verified
    strictly, so `strict` is the faithful reading.

    What must NOT happen is defaulting a STORED value away. A workspace whose
    operator had set `off` or `accept-new` for a reason would be restored as
    `strict`, which refuses every host it has no approved key for -- and that
    arrives as `Host key verification failed` on a workspace nobody changed, which
    points at the hosts rather than at the restore. So an unrecognised value is
    kept rather than silently corrected: it came from a release that knew something
    this one does not, and refusing to restore is worse than carrying it.
    """
    stored = settings.get("ssh_host_key_policy")
    if isinstance(stored, str) and stored:
        return stored
    return DEFAULT_SSH_HOST_KEY_POLICY


async def restore_workspace(
    db: AsyncSession,
    storage: ObjectStore,
    workspace_id: str,
    *,
    restored_by: str,
    name: str | None = None,
    max_versions: int | None = None,
) -> tuple[Workspace, dict[str, Any]]:
    """Recover a deleted workspace as a NEW workspace holding its state history.

    Returns the new workspace and a report of everything that was deliberately
    *not* carried over, so the caller can show the operator what to re-enable.

    Three constraints shape this, in order of how much damage getting them
    wrong would do:

    1. **Lineage and serial are preserved exactly.** They come from the state
       documents (see `_state_facts`). This is the one hard correctness
       requirement; everything else is recoverable by editing the workspace.
    2. **It comes back inert.** Auto-apply off, drift detection off, VCS not
       connected — regardless of what the snapshot says. A restored workspace
       that immediately applies against infrastructure which has drifted, or
       been partly torn down since the delete, is the worst thing this feature
       could do. Re-enabling is a deliberate act.
    3. **Dangling references are dropped, never re-attached.** The VCS
       connection recorded in the marker may since have been deleted and its
       id reused. Silently binding the restored workspace to whatever now holds
       that id could point it at an entirely different repository.
    """
    marker = await read_marker(storage, workspace_id)
    if marker is None:
        raise LookupError(f"no delete marker for workspace {workspace_id}")

    # Read ahead of the other settings because it decides how the versions
    # are ordered and numbered.
    engine = (marker.get("settings") or {}).get("engine") or "terraform"

    objects = await storage.list_prefix(f"state/{workspace_id}/")
    keys = _state_object_keys(objects, workspace_id)
    if engine == "pulumi":
        keys = _oldest_first(objects, keys)

    # Keys sort by the time-ordered uuid7 state-version id, so the newest
    # versions are at the end. When the cap bites, keep those: a restore is
    # about resuming from where the workspace left off, and the current serial
    # is the one the next plan reads.
    cap = max_versions if max_versions and max_versions > 0 else DEFAULT_MAX_RESTORE_VERSIONS
    beyond_cap: list[str] = []
    if len(keys) > cap:
        beyond_cap = keys[:-cap]
        keys = keys[-cap:]

    settings = marker.get("settings") or {}
    # A restored workspace must still declare an operation (#1966). Called
    # directly rather than through a helper, because the gate that found this
    # construction looks for `validate_operations` by name -- and it is right
    # to: a wrapper could do anything, so one that satisfied the gate without
    # validating is exactly what a name match must not accept.
    #
    # In practice the write boundary refuses both-false, so a marker should
    # never hold it, and one predating these columns falls back to plan/apply.
    # This is for what is left -- a marker edited by hand, or written by a
    # version without the invariant -- where restoring an inert workspace
    # silently is worse than refusing with a message naming the fields.
    workspace_settings.validate_operations(
        plan_apply=_restored_plan_apply(settings),
        configure=_restored_configure(settings),
        helm=_restored_helm(settings),
    )
    # A marker is a file in a bucket: its location may have left the config since.
    storage_location = workspace_settings.stored_storage_location(settings.get("storage_location"))
    report: dict[str, Any] = {
        "source_workspace_id": workspace_id,
        "source_workspace_name": marker.get("workspace_name"),
        "state_versions_restored": 0,
        "state_versions_skipped": [
            {"key": k, "reason": f"beyond the {cap}-version restore cap"} for k in beyond_cap
        ],
        "suppressed": [],
        "dropped_references": [],
    }

    # Labels went through validation on the way in, but a marker is a file in a
    # bucket: it may predate a key becoming reserved, or have been edited. Strip
    # rather than reject — refusing to restore because of a label would be a
    # poor trade.
    labels, stripped = sanitize_labels(settings.get("labels"))
    if stripped:
        report["dropped_references"].append({"field": "labels", "keys": stripped})

    # Captured at delete time since #1407, but never applied here until #1535 —
    # so every restore rebuilt the workspace as Terraform regardless of what it
    # was, exactly as the comment at the capture site warns. It also decides
    # what a valid name looks like: a Pulumi workspace is named `project::stack`.

    ws = Workspace(
        id=uuid_mod.uuid4(),
        name=await _unique_name(db, name or marker.get("workspace_name") or "", engine),
        engine=engine,
        # Only a Pulumi workspace may carry it; an older marker has no key.
        pulumi_bind_plan=engine == "pulumi" and bool(settings.get("pulumi_bind_plan")),
        labels=labels,
        owner_email=settings.get("owner_email") or restored_by,
        execution_mode=settings.get("execution_mode") or "local",
        execution_backend=settings.get("execution_backend") or "tofu",
        # A marker written before the column was renamed (#1559) carries the
        # old key, and a restore must not silently reset such a workspace to
        # the default version.
        engine_version=settings.get("engine_version")
        or settings.get("terraform_version")
        or "1.13",
        terragrunt_enabled=bool(settings.get("terragrunt_enabled")),
        terragrunt_version=settings.get("terragrunt_version") or "1.0",
        working_directory=settings.get("working_directory") or "",
        # Which operations the restored workspace has (#1966). Each falls back
        # to its COLUMN DEFAULT for a snapshot predating these keys, which is
        # the direction that preserves what such a workspace actually was: it
        # was taken before configure existed, so it was plan/apply.
        #
        # `is not False` rather than `or True` on the first, for the reason the
        # sibling below records -- False is a real choice and a truthiness
        # fallback would silently re-enable plan/apply on a configure-only
        # workspace. And `is True` on the second, so an absent key stays OFF
        # rather than being read as opted in.
        plan_apply_enabled=_restored_plan_apply(settings),
        configure_enabled=_restored_configure(settings),
        helm_enabled=_restored_helm(settings),
        # A STRING rather than a boolean, so the `is True` reading its
        # neighbours use does not apply: `""` is the real value meaning "no
        # preference", which is also what a marker written before this column
        # should restore to. `or ""` therefore covers both an absent key and a
        # null, and the column is NOT NULL so neither may reach it.
        default_run_kind=settings.get("default_run_kind") or "",
        # `is True` for both, like `configure_enabled`: an absent key means a
        # marker written before these columns, and a trigger is opt-in, so the
        # safe reading of "the marker does not say" is OFF. Restoring a
        # workspace that then starts configuring on every push because of a
        # truthiness fallback is the failure to avoid.
        auto_configure_enabled=settings.get("auto_configure_enabled") is True,
        configure_all_hosts=settings.get("configure_all_hosts") is True,
        # `is True` rather than truthy, matching the neighbours: a snapshot
        # taken before #2033 has no key, and the absence must restore as the
        # column default rather than as anything a loose test would accept.
        dynamic_inventory_enabled=settings.get("dynamic_inventory_enabled") is True,
        inventory_scripts_enabled=settings.get("inventory_scripts_enabled") is True,
        configure_after_apply=settings.get("configure_after_apply") is True,
        # An ordinary path (#1966): `or ""` is right now that "" and absent both
        # mean the configuration version's root. It used to be `.get()` with no
        # fallback because NULL meant "no configure operation" -- that question
        # is `configure_enabled` above, so the special case is gone with it.
        config_directory=settings.get("config_directory") or "",
        inventory_paths=list(settings.get("inventory_paths") or []),
        default_playbook=settings.get("default_playbook") or "",
        playbooks=list(settings.get("playbooks") or []),
        default_limit=settings.get("default_limit") or "",
        # `""` for a snapshot predating the column, which is the right
        # answer and worth stating: an absent ceiling restores as NO
        # ceiling, matching what that workspace had when it was deleted.
        # A restore must never INVENT one, and must never silently drop
        # one it was given -- the second is what the snapshot gate caught.
        hard_limit=settings.get("hard_limit") or "",
        stack=settings.get("stack"),
        var_files=list(settings.get("var_files") or []),
        # Empty for a snapshot taken before this column existed, which is the
        # opted-OUT direction on purpose. Restoring a workspace must never hand
        # it a cloud identity nobody granted it — the mirror of the fork-PR flag
        # whose restore path defaulted the permissive way.
        oidc_audiences=settings.get("oidc_audiences") or {},
        resource_cpu=settings.get("resource_cpu") or "1",
        # `""` is the correct fallback, not the deployment default: a snapshot
        # predating these columns means the workspace never sized the EE, which
        # is what empty means. Substituting a concrete size here would pin a
        # restored workspace to whatever the default was on the day it came
        # back -- the same trap the ansible version below avoids.
        ee_resource_cpu=settings.get("ee_resource_cpu") or "",
        ee_resource_memory=settings.get("ee_resource_memory") or "",
        parallelism=settings.get("parallelism") or DEFAULT_PARALLELISM,
        # No `or` fallback: `None` is the correct restored value, meaning the
        # workspace inherited. A snapshot predating this column has no key, and
        # `.get` gives the same `None` -- which is right for both (#2499).
        configure_parallelism=settings.get("configure_parallelism"),
        # Kept, not reset: the state objects stay where they were written.
        storage_location=storage_location,
        # "" is the correct fallback, not the deployment default: a snapshot
        # predating this column means the workspace never pinned one.
        ansible_version=settings.get("ansible_version") or "",
        # "" again, and for the same reason: a snapshot predating the column
        # means that workspace named no operator environment, so it should come
        # back on the built-in image for its line. Substituting a configured
        # label would silently move a restored workspace onto an environment it
        # never asked for -- and unlike a wrong size, that changes which ansible
        # runs its playbooks.
        ansible_execution_environment=settings.get("ansible_execution_environment") or "",
        ssh_host_key_policy=_restored_host_key_policy(settings),
        # `[]` for a snapshot predating the column, which is also the
        # correct meaning: that workspace declared none.
        ansible_collections=list(settings.get("ansible_collections") or []),
        resource_memory=settings.get("resource_memory") or "2Gi",
        drift_ignore_rules=list(settings.get("drift_ignore_rules") or []),
        # Settings that only describe how a run is evaluated, and cannot start
        # one, come back as they were. Restoring a workspace with its security
        # scanning silently back at the defaults would be its own quiet
        # downgrade (#1313).
        plan_expiry_seconds=settings.get("plan_expiry_seconds"),
        security_scan_enforcement=settings.get("security_scan_enforcement") or "advisory",
        security_scan_engine=settings.get("security_scan_engine") or "checkov",
        security_scan_severity_threshold=(
            settings.get("security_scan_severity_threshold") or "high"
        ),
        security_scan_skip_rules=list(settings.get("security_scan_skip_rules") or []),
        debug_mode=bool(settings.get("debug_mode", False)),
        allow_fork_pr_plans=bool(
            # A snapshot taken before this column existed has no key, and the
            # fallback has to match the column default or a restored workspace
            # silently differs from its never-deleted neighbours. It moved with the
            # default in this release: a snapshot from 1.8 that predates the column
            # restores CLOSED, which is the safe direction — a restore that re-opened
            # fork plans would undo the upgrade one workspace at a time.
            settings.get("allow_fork_pr_plans", False)
        ),
        ai_summary_mode=settings.get("ai_summary_mode") or "default",
        ai_policy_mode=settings.get("ai_policy_mode") or "default",
        ai_summary_context=settings.get("ai_summary_context") or "",
        slack_channel=settings.get("slack_channel") or "",
        # `.get(...)` with no `or`: NULL means inherit and a stored `[]` means
        # "post nothing", so collapsing falsy to one value would turn an
        # explicit silence into an inherit on the way back (#2885).
        slack_triggers=settings.get("slack_triggers"),
        # A snapshot predating the column has no key; default TRUE, matching the
        # column, so a restored workspace behaves as it did before it was deleted.
        slack_enabled=bool(settings.get("slack_enabled", True)),
        trigger_prefixes=list(settings.get("trigger_prefixes") or []),
        auto_merge_strategy=settings.get("auto_merge_strategy") or "merge",
        # Constraint 2 — inert on return. Anything that can act on its own is
        # off, whatever it was: auto-apply, drift detection, and auto-merge,
        # which writes to a VCS provider.
        auto_apply_mode="never",
        drift_detection_enabled=False,
        auto_merge=False,
        # Constraint 2 again (#2538): a cron schedule acts entirely on its own,
        # and a workspace restored months later would otherwise configure a
        # fleet at its next occurrence with nobody expecting it.
        scheduled_configure_enabled=False,
    )
    # BOTH spellings, because a marker is a stored snapshot and outlives the
    # schema that wrote it: one from before #1274 carries only the boolean, one
    # from before #2503 carries both, and one written now carries only the mode.
    # Reading a single key would report "nothing was suppressed" for a marker
    # whose workspace was auto-applying, which is the direction that matters.
    if settings.get("auto_apply_mode", "never") != "never" or settings.get("auto_apply"):
        # Plain field names, so the list stays machine-readable. WHICH mode it
        # was — which matters, because the name alone would send an operator
        # restoring a `create_update` workspace to `always` — is on the
        # marker's `settings`, which the undelete surface returns (#1313).
        report["suppressed"].append("auto_apply_mode")
    if settings.get("drift_detection_enabled"):
        report["suppressed"].append("drift_detection_enabled")
    if settings.get("scheduled_configure_enabled"):
        report["suppressed"].append("scheduled_configure_enabled")
    if settings.get("auto_merge"):
        report["suppressed"].append("auto_merge")
    # Constraint 3 — VCS is described, never re-attached.
    if settings.get("vcs_connection_id") or settings.get("vcs_repo_url"):
        report["dropped_references"].append(
            {
                "field": "vcs",
                "connection_id": settings.get("vcs_connection_id"),
                "repo_url": settings.get("vcs_repo_url"),
                "branch": settings.get("vcs_branch"),
            }
        )
        report["suppressed"].append("vcs_connection")

    db.add(ws)
    await db.flush()

    new_id = str(ws.id)
    seen_serials: set[int] = set()
    latest_sv: StateVersion | None = None
    for key in keys:
        raw = await storage.get(key)
        try:
            plaintext = await decrypt_state_bytes(raw)
            if engine == "pulumi":
                facts = await asyncio.to_thread(_pulumi_facts, plaintext, len(seen_serials) + 1)
            else:
                facts = await asyncio.to_thread(_state_facts, plaintext)
        except Exception as e:  # noqa: BLE001 — one bad blob must not sink the restore
            logger.warning("Skipping unreadable state blob during restore", key=key, error=str(e))
            report["state_versions_skipped"].append({"key": key, "reason": str(e)})
            continue

        # `(workspace_id, serial)` is unique. Two blobs claiming one serial can
        # only be a duplicate write; keeping the first (keys sort by the
        # time-ordered uuid7 id) is arbitrary but stable, and inserting both
        # would abort the whole transaction.
        if facts["serial"] in seen_serials:
            report["state_versions_skipped"].append(
                {"key": key, "reason": f"duplicate serial {facts['serial']}"}
            )
            continue
        seen_serials.add(facts["serial"])

        sv = StateVersion(
            workspace_id=ws.id,
            serial=facts["serial"],
            lineage=facts["lineage"],
            md5=facts["md5"],
            sha256=facts["sha256"],
            state_size=facts["size"],
        )
        db.add(sv)
        await db.flush()

        # Re-encrypt rather than copying the source bytes: the source may have
        # been written under a DEK version that has since been rotated away,
        # and a restore is the right moment to bring it onto the active key.
        await storage.put(
            state_key(new_id, str(sv.id)),
            await encrypt_state_bytes(plaintext),
            content_type="application/json",
        )
        report["state_versions_restored"] += 1
        if latest_sv is None or sv.serial > latest_sv.serial:
            latest_sv = sv

    # The restored workspace is a new id under (usually) the old name, so the
    # break-glass index must point at it rather than at the deleted one (#1581).
    # Recorded before the caller commits: the objects are already written, and
    # an index naming stored state is still useful if the commit then fails.
    if latest_sv is not None:
        from terrapod.services import state_index_service

        await state_index_service.record_latest_state(
            workspace_name=ws.name,
            workspace_id=ws.id,
            state_version_id=latest_sv.id,
            serial=latest_sv.serial,
        )

    return ws, report


async def record_restore(
    storage: ObjectStore, workspace_id: str, *, new_workspace_id: str, restored_by: str
) -> None:
    """Stamp the marker with where this deletion was restored to.

    Nothing about restore is exclusive: the marker is not consumed, the source
    prefix is untouched, and `_unique_name` suffixes rather than conflicting —
    so a second restore quietly succeeds and yields a second live workspace
    with the SAME lineage and serial over the same real infrastructure. An
    apply in either then makes the other's next plan read as wholesale drift,
    and nothing in the API said it had happened (#1299).

    Stamping is what lets the restore endpoint refuse a repeat, and lets the
    list surface show one has already occurred. Best-effort by design — the
    restore itself has committed, and failing the request over a marker write
    would report a failure for a workspace that exists.
    """
    marker = await read_marker(storage, workspace_id)
    if marker is None:
        return
    history = marker.get("restored_to")
    marker["restored_to"] = (
        [*history, new_workspace_id] if isinstance(history, list) else [new_workspace_id]
    )
    marker["restored_at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    marker["restored_by"] = restored_by
    await write_marker(storage, workspace_id, marker)


def prior_restores(marker: dict[str, Any]) -> list[str]:
    """Workspace ids this deletion has already been restored into."""
    history = marker.get("restored_to")
    return [str(i) for i in history] if isinstance(history, list) else []


def _restorable_until(marker: dict[str, Any], retention_days: int) -> str | None:
    """When this deletion stops being recoverable. `0 = disabled` (no expiry),
    matching the retention service."""
    if retention_days <= 0 or not isinstance(marker.get("deleted_at"), str):
        return None
    try:
        ts = datetime.fromisoformat(marker["deleted_at"].replace("Z", "+00:00"))
    except ValueError:
        return None
    return (ts + timedelta(days=retention_days)).isoformat().replace("+00:00", "Z")


def _decorate(marker: dict[str, Any], retention_days: int) -> dict[str, Any]:
    """Marker plus the derived fields the undelete surface needs.

    Deliberately excludes `state_versions_available`, which costs a storage
    listing per marker — see `attach_state_counts`.
    """
    age = marker_age_days(marker)
    return {
        **marker,
        "age_days": round(age, 2) if age is not None else None,
        "restorable_until": _restorable_until(marker, retention_days),
        "restored_to": prior_restores(marker),
    }


async def attach_state_counts(
    storage: ObjectStore, markers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fill in `state_versions_available` for the markers given.

    Counted from storage rather than trusted from the marker: the marker's
    count was true at delete time, but a later reap or a partial replication is
    exactly what an operator needs to see before deciding whether a restore is
    worth attempting.

    Separated from `list_deleted` because it costs one full prefix listing per
    marker, and the list endpoint used to pay that for **every** deleted
    workspace ever, before pagination had a chance to narrow it (#1299). The
    caller pages first and decorates only what it is about to return.
    """
    for m in markers:
        ws_id = m.get("workspace_id") or ""
        objects = await storage.list_prefix(f"state/{ws_id}/")
        m["state_versions_available"] = len(_state_object_keys(objects, ws_id))
    return markers


async def get_deleted(
    db: AsyncSession, storage: ObjectStore, workspace_id: str, retention_days: int
) -> dict[str, Any] | None:
    """One deleted workspace, read directly by id.

    Reads the single marker rather than building the whole list and scanning it
    for a match — which is what this did, making a request for one workspace
    cost a listing of every marker plus a state listing for each (#1299).
    """
    try:
        uuid_mod.UUID(workspace_id)
    except ValueError:
        return None
    marker = await read_marker(storage, workspace_id)
    if marker is None:
        return None
    # A live id is not a deleted workspace, however stale the marker is.
    live = await db.execute(select(Workspace.id).where(Workspace.id == workspace_id).limit(1))
    if live.scalar_one_or_none() is not None:
        return None
    marker["workspace_id"] = workspace_id
    decorated = _decorate(marker, retention_days)
    await attach_state_counts(storage, [decorated])
    return decorated


async def list_deleted(
    db: AsyncSession, storage: ObjectStore, retention_days: int
) -> list[dict[str, Any]]:
    """Every deleted workspace still recoverable, newest deletion first.

    Driven by the markers, not by a scan of state prefixes: a marker is the
    thing that says a workspace *was* deleted, and the reaper writes one for
    any orphan it finds without. A prefix with no marker yet is not omitted
    from the world, it is simply not yet stamped — it will appear after the
    next retention cycle.

    A workspace whose id is live again is filtered out rather than shown as
    deleted. That happens when a marker write raced a recreate, or when a
    restore reused the name; either way the operator should not be offered a
    recovery for something that exists.
    """
    markers: list[dict[str, Any]] = []
    for obj in await storage.list_prefix(DELETED_MARKER_PREFIX):
        if not obj.key.endswith(".json"):
            continue
        ws_id = obj.key[len(DELETED_MARKER_PREFIX) : -len(".json")]
        try:
            uuid_mod.UUID(ws_id)
        except ValueError:
            logger.warning("Ignoring non-UUID delete marker", key=obj.key)
            continue
        body = await read_marker(storage, ws_id)
        if body is None:
            continue
        # The KEY is the authority for the id, not the body. The key was just
        # UUID-validated; the body is a hand-editable JSON file, and a
        # non-UUID `workspace_id` in one used to reach the `Workspace.id.in_()`
        # below and 500 the whole endpoint for every admin — one bad object
        # taking out the entire undelete surface (#1299).
        body["workspace_id"] = ws_id
        markers.append(body)

    if not markers:
        return []

    ids = [m["workspace_id"] for m in markers if m.get("workspace_id")]
    live = {
        str(w)
        for w in (await db.execute(select(Workspace.id).where(Workspace.id.in_(ids)))).scalars()
    }

    out = [
        _decorate(m, retention_days) for m in markers if (m.get("workspace_id") or "") not in live
    ]
    out.sort(key=lambda m: m.get("deleted_at") or "", reverse=True)
    return out
