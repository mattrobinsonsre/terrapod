"""Audit logging service.

Provides helpers for logging API requests and querying the audit log.
Path parsing extracts resource_type and resource_id from TFE V2 URL patterns.
"""

import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.auth import capability_urls
from terrapod.db.models import AuditLog, generate_uuid7
from terrapod.logging_config import get_logger

logger = get_logger(__name__)

# Paths to exclude from audit logging (high-frequency, low-value).
_EXCLUDED_PREFIXES = (
    "/health",
    "/ready",
    "/metrics",
    "/api/docs",
    "/api/redoc",
    "/api/openapi.json",
)

# Pattern: /api/{v2,terrapod/v1}/[organizations/default/]{resource_type}/{resource_id}/...
# Terrapod is single-org; the only valid org segment is the literal "default".
_RESOURCE_PATTERN = re.compile(
    r"^/api/(?:tfe/v2|v2|v1|terrapod/v1)/(?:organizations/default/)?([a-z_-]+?)(?:/([^/]+))?(?:/|$)"
)


#: A registry path names its repository across a variable number of segments
#: (`team/app/manifests/v1`), so the repository is everything before the verb
#: rather than a fixed position.
_OCI_PATTERN = re.compile(r"^/v2/(.+?)/(?:manifests|blobs|tags|referrers)(?:/|$)")


def should_audit(path: str) -> bool:
    """Return True if this path should be audited."""
    return not path.startswith(_EXCLUDED_PREFIXES)


def parse_resource(path: str) -> tuple[str, str]:
    """Extract (resource_type, resource_id) from a request path.

    Examples:
        /api/v2/workspaces/ws-abc123 → ("workspaces", "ws-abc123")
        /api/v2/organizations/default/workspaces → ("workspaces", "")
        /api/v1/admin/audit-log → ("admin", "audit-log")
        /api/terrapod/v1/users/admin@example.com → ("users", "admin@example.com")  (alias)
        /oauth/authorize → ("oauth", "")
        /v2/team/app/manifests/v1 → ("oci-repositories", "team/app")

    /api/tfe/v2 (the TFE V2 CLI surface) and its /api/v2 alias, /api/v1 (the
    canonical Terrapod-native
    surface) and /api/terrapod/v1 (its deprecated alias, #1529) are all
    recognised, so mutations are attributed however the caller reached us.
    Without the alias an audited request falls through to the first-segment
    fallback and every entry is recorded against "api" — a plausible-looking
    audit trail that identifies nothing.

    The container registry sits at /v2/ rather than under /api/, so without its
    own branch every registry request — including a delete — was audited with an
    empty resource. "Someone issued a DELETE" is not an audit trail; which
    repository is the part worth keeping (#1423).
    """
    oci = _OCI_PATTERN.match(path)
    if oci:
        return "oci-repositories", oci.group(1)
    m = _RESOURCE_PATTERN.match(path)
    if m:
        resource_id = m.group(2) or ""
        # Some paths carry a signed capability where an id would normally sit
        # (plan/apply logs, configuration and state uploads). Record what it
        # names, never the capability itself — this table is read by auditors,
        # and the capability grants the access it describes.
        described = capability_urls.describe_for_logging(resource_id)
        return m.group(1), described if described is not None else resource_id
    # Fallback: first path segment after leading slash
    parts = path.strip("/").split("/")
    return parts[0] if parts else "", ""


async def log_audit_event(
    db: AsyncSession,
    *,
    actor_email: str = "",
    actor_ip: str = "",
    action: str,
    resource_type: str = "",
    resource_id: str = "",
    status_code: int,
    request_id: str = "",
    duration_ms: int = 0,
    detail: str = "",
    actor_type: str = "terrapod_user",
    origin: str = "api",
    actor_login: str = "",
    actor_id: str = "",
) -> None:
    """Insert an audit log entry.

    Dual-actor model (#282): set `actor_type='vcs_user'` and pass the VCS
    login + provider user id for PR-comment-driven actions. `origin`
    distinguishes the surface that initiated the action (api /
    terrapod_ui / pr_comment / system).
    """
    entry = AuditLog(
        id=generate_uuid7(),
        actor_email=actor_email,
        actor_ip=actor_ip,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        status_code=status_code,
        request_id=request_id,
        duration_ms=duration_ms,
        detail=detail,
        actor_type=actor_type,
        origin=origin,
        actor_login=actor_login,
        actor_id=actor_id,
    )
    db.add(entry)
    await db.commit()


def add_audit_events(db: AsyncSession, entries: Iterable[dict]) -> int:
    """Stage several audit rows in the caller's transaction, without committing.

    For a batch that belongs to a larger unit of work — the Vault reads of one
    run claim (#1651) — so the rows commit with the work they describe, in the
    caller's one commit, rather than one commit per row the way
    :func:`log_audit_event` does. Each entry holds ``AuditLog`` column values.
    Returns how many rows were staged.
    """
    rows = [AuditLog(id=generate_uuid7(), **e) for e in entries]
    if rows:
        db.add_all(rows)
    return len(rows)


async def log_vcs_action(
    db: AsyncSession,
    *,
    verb: str,
    workspace_id: str,
    actor_login: str,
    actor_user_id: str,
    pr_number: int,
    repo: str,
    detail: str = "",
    status_code: int = 200,
    actor_email: str = "",
) -> None:
    """Audit a PR-comment-driven action (#282 phase 7).

    The actor is the VCS user (login + provider id); `actor_email` is the Terrapod
    user a linked account acts as, so `filter[actor]` finds the action too.
    """
    await log_audit_event(
        db,
        actor_type="vcs_user",
        origin="pr_comment",
        actor_email=actor_email,
        actor_login=actor_login,
        actor_id=actor_user_id,
        action=verb,
        resource_type="workspace",
        resource_id=workspace_id,
        status_code=status_code,
        detail=f"PR {repo}#{pr_number}: {detail}" if detail else f"PR {repo}#{pr_number}",
    )


async def purge_old_entries(db: AsyncSession, retention_days: int) -> int:
    """Delete audit log entries older than retention_days. Returns count deleted."""
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    result = await db.execute(delete(AuditLog).where(AuditLog.timestamp < cutoff))
    await db.commit()
    deleted = result.rowcount  # type: ignore[union-attr]
    if deleted:
        logger.info("Purged old audit log entries", count=deleted, retention_days=retention_days)
    return deleted


async def query_audit_log(
    db: AsyncSession,
    *,
    actor: str | None = None,
    actor_login: str | None = None,
    resource_type: str | None = None,
    action: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    page_number: int = 1,
    page_size: int = 20,
) -> tuple[list[AuditLog], int]:
    """Query audit logs with optional filters. Returns (entries, total_count)."""
    stmt = select(AuditLog)
    count_stmt = select(func.count()).select_from(AuditLog)

    if actor:
        stmt = stmt.where(AuditLog.actor_email == actor)
        count_stmt = count_stmt.where(AuditLog.actor_email == actor)
    # Separate from `actor` (the email): an unlinked account's PR-comment row has an
    # empty actor_email (`log_vcs_action`), so only this filter reaches it (#2669).
    if actor_login:
        stmt = stmt.where(AuditLog.actor_login == actor_login)
        count_stmt = count_stmt.where(AuditLog.actor_login == actor_login)
    if resource_type:
        stmt = stmt.where(AuditLog.resource_type == resource_type)
        count_stmt = count_stmt.where(AuditLog.resource_type == resource_type)
    if action:
        stmt = stmt.where(AuditLog.action == action)
        count_stmt = count_stmt.where(AuditLog.action == action)
    if since:
        stmt = stmt.where(AuditLog.timestamp >= since)
        count_stmt = count_stmt.where(AuditLog.timestamp >= since)
    if until:
        stmt = stmt.where(AuditLog.timestamp <= until)
        count_stmt = count_stmt.where(AuditLog.timestamp <= until)

    # Count in the database, never in Python. The earlier form selected
    # every matching id and took len() of the result, so a long retention
    # window loaded the whole matching set into the event loop to produce
    # one integer (#2834) -- the same O(N) shape already fixed for the
    # workspace list. The filters above are applied to both statements, so
    # the count still describes exactly the page's own result set.
    total = (await db.execute(count_stmt)).scalar() or 0

    # Page
    offset = (page_number - 1) * page_size
    stmt = stmt.order_by(AuditLog.timestamp.desc()).offset(offset).limit(page_size)

    result = await db.execute(stmt)
    entries = list(result.scalars().all())

    return entries, total
