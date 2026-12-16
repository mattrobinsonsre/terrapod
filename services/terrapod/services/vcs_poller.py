"""VCS poller — background task that detects new commits and triggers runs.

Polling-first design: Terrapod polls VCS providers for changes (outbound
HTTPS only). When webhooks are configured, they enqueue a triggered task
via the distributed scheduler for cross-replica immediate polling.

Each workspace tracks a branch (e.g. main). Pushes to that branch create
real plan/apply runs. Open PRs/MRs targeting that branch create speculative
(plan-only) runs.

Provider-agnostic: dispatches to GitHub or GitLab based on the VCS connection's
provider field.

Scheduling: The poll cycle is registered as a periodic task with the
distributed scheduler. In a multi-replica deployment, exactly one replica
runs each poll cycle per interval. Webhook-triggered immediate polls use
the scheduler's trigger queue with deduplication.
"""

import asyncio
import hashlib
import time as time_mod
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import not_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.metrics import (
    VCS_CANDIDATE_REGISTRATION_FAILURES,
    VCS_COMMITS_DETECTED,
    VCS_POLL_DURATION,
    VCS_PRS_DETECTED,
    VCS_RUNS_CREATED,
)
from terrapod.config import aggregate_statuses_enabled
from terrapod.db.models import (
    AutodiscoveryRule,
    PRSession,
    Run,
    VCSConnection,
    Workspace,
    now_utc,
)
from terrapod.db.session import get_db_session
from terrapod.logging_config import get_logger
from terrapod.services import (
    autodiscovery_lifecycle_service,
    git_fetch,
    github_service,
    gitlab_service,
    run_service,
    vcs_aggregate_post,
    vcs_rate_limit,
    vcs_status_names,
    workspace_settings,
)
from terrapod.services.scheduler import enqueue_trigger
from terrapod.services.vcs_archive_cache import VCSArchiveCache, materialize_archive
from terrapod.services.vcs_metadata_cache import VCSMetadataCache
from terrapod.services.vcs_pr_decisions import (
    PRDecisions,
    clear_unverified,
    mark_unverified,
    normalise_repo,
    record_disabled_count,
    repo_scope,
)
from terrapod.services.vcs_pr_decisions import store_all as store_pr_evaluations
from terrapod.services.vcs_provider import (
    OpenPullRequests,
    PRComment,
    PullRequest,
)
from terrapod.services.vcs_provider import (
    get_branch_sha as _provider_get_branch_sha,
)
from terrapod.services.vcs_provider import (
    get_default_branch as _provider_get_default_branch,
)
from terrapod.services.vcs_provider import (
    parse_repo_url as _provider_parse_repo_url,
)
from terrapod.services.vcs_provider import (
    pull_requests_for_commit as _provider_pulls_for_commit,
)
from terrapod.services.vcs_provider import (
    workspace_repo_is as _provider_workspace_repo_is,
)
from terrapod.services.workspace_autodiscovery_service import autodiscover_for_paths
from terrapod.storage import get_storage
from terrapod.storage.keys import config_version_key

logger = get_logger(__name__)

# Providers this module knows how to dispatch to. Keep in sync with
# `_parse_repo_url` below and with `_select_workspace_ids`'s Python-side
# filter — a new provider needs parser dispatch in both places.
_KNOWN_VCS_PROVIDERS = frozenset({"github", "gitlab"})


# --- Provider dispatch (delegates to vcs_provider module) ---


def _parse_repo_url(conn: VCSConnection, repo_url: str) -> tuple[str, str] | None:
    return _provider_parse_repo_url(conn, repo_url)


async def _get_branch_sha(
    conn: VCSConnection,
    owner: str,
    repo: str,
    branch: str,
    *,
    meta: VCSMetadataCache | None,
) -> str | None:
    """Head SHA of `branch`, deduplicated across workspaces in this cycle (#1096).

    Many workspaces share a repo+branch, and the answer is identical for all of
    them.

    `meta` is keyword-only and has no default on purpose (#1329). As an optional
    trailing argument it made the *uncached* path the default, so a call site
    that forgot it looked correct, read correctly in review, and silently spent
    provider quota — which is how the autodiscovery pass ended up re-fetching
    metadata the workspace poll had already cached in the same cycle. Omitting
    it is now a TypeError, so every caller has to say which it wants; one-shot
    callers with no cycle to share pass `meta=None` explicitly.
    """
    if meta is None:
        return await _provider_get_branch_sha(conn, owner, repo, branch)
    return await meta.get_or_fetch(
        (str(conn.id), owner, repo, branch),
        lambda: _provider_get_branch_sha(conn, owner, repo, branch),
    )


async def _get_default_branch(
    conn: VCSConnection, owner: str, repo: str, *, meta: VCSMetadataCache | None
) -> str | None:
    """Default branch, deduplicated across workspaces in this cycle (#1096).

    `meta` is keyword-only and required — see `_get_branch_sha` (#1329).
    """
    if meta is None:
        return await _provider_get_default_branch(conn, owner, repo)
    # "" in the branch slot — this lookup has no branch of its own.
    return await meta.get_or_fetch(
        (str(conn.id), owner, repo, ""),
        lambda: _provider_get_default_branch(conn, owner, repo),
    )


# A PR head the trigger-prefix filter rejected. Remembered so the decision is
# made once per PR head rather than once per poll cycle (#1330).
#
# The key carries every input the decision depends on: the PR head SHA and the
# resolved prefixes. Changing the filter is therefore a cache miss, so an
# operator who widens a prefix sees the PR re-evaluated on the next cycle rather
# than staying silently suppressed (#1332). The tracked-branch SHA is
# deliberately NOT in the key — it advances constantly, and including it would
# invalidate the memo on every push to the branch, which is the cost this exists
# to avoid.
#
# Leaving it out is sound in the ordinary case: the filter compares
# `ws.vcs_last_commit_sha ... pr.head_sha` (three-dot), and as the tracked branch
# advances the merge base advances with it, so the diff normally only shrinks and
# a skip stays a skip. Two residual cases can make it grow again — a force-push
# that rewinds the tracked branch, and a merge base that advances past a commit
# on the PR branch (a stacked or partially-merged PR) so a change-then-revert
# pair stops cancelling out. Both are rare, both resolve as soon as the PR is
# pushed to, and the TTL bounds them; `DEL tp:pr_skip:*` clears one by hand.
_PR_SKIP_TTL_SECONDS = 30 * 24 * 60 * 60


def _pr_skip_key(
    workspace_id: uuid.UUID, pr_number: int, head_sha: str, prefixes: list[str]
) -> str:
    # Order-insensitive: reordering the prefixes does not change the decision.
    digest = hashlib.sha256("\x00".join(sorted(prefixes)).encode()).hexdigest()[:12]
    return f"tp:pr_skip:{workspace_id}:{pr_number}:{head_sha}:{digest}"


async def _pr_decision_is_remembered(
    workspace_id: uuid.UUID, pr_number: int, head_sha: str, prefixes: list[str]
) -> bool:
    """True if this PR head was already evaluated and skipped under these prefixes.

    Fails open: if Redis is unavailable we return False and re-evaluate, which
    costs one provider call and behaves exactly as before. The opposite default
    would silently suppress runs, which is far worse than a wasted call.
    """
    try:
        from terrapod.redis.client import get_redis_client

        key = _pr_skip_key(workspace_id, pr_number, head_sha, prefixes)
        return bool(await get_redis_client().exists(key))
    except Exception:
        return False


async def _remember_pr_decision(
    workspace_id: uuid.UUID, pr_number: int, head_sha: str, prefixes: list[str]
) -> None:
    """Record that this PR head was evaluated and did not warrant a run."""
    try:
        from terrapod.redis.client import get_redis_client

        key = _pr_skip_key(workspace_id, pr_number, head_sha, prefixes)
        await get_redis_client().set(key, "1", ex=_PR_SKIP_TTL_SECONDS)
    except Exception as e:
        # Best effort. Losing the marker costs a repeated provider call, never
        # correctness. Logged without a traceback: a sustained Redis outage
        # reaches this line once per filtered PR per cycle, and stack traces at
        # that rate bury everything else.
        logger.warning(
            "Could not record skipped-PR decision; it will be re-evaluated",
            workspace_id=str(workspace_id),
            pr_number=pr_number,
            error=repr(e),
        )


async def _get_changed_files(
    conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
) -> list[str] | None:
    """Get changed files between two commits via the appropriate provider.

    Returns None if the response is truncated (too many files), signaling
    the caller should skip filtering and create the run unconditionally.
    """
    if conn.provider == "gitlab":
        return await gitlab_service.get_changed_files(conn, owner, repo, base_sha, head_sha)
    return await github_service.get_changed_files(conn, owner, repo, base_sha, head_sha)


async def _get_pr_file_changes(
    conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
) -> list[dict] | None:
    """Enriched per-file change records (status/old_path) for the #314
    lifecycle reconciler. None on truncation → caller must skip.
    """
    if conn.provider == "gitlab":
        return await gitlab_service.get_pr_file_changes(conn, owner, repo, base_sha, head_sha)
    return await github_service.get_pr_file_changes(conn, owner, repo, base_sha, head_sha)


async def _list_repo_tree(conn: VCSConnection, owner: str, repo: str, ref: str) -> list[str] | None:
    """List every file path in the repo at `ref` via the appropriate provider.

    Used by the autodiscovery initial-scan path (#309). Returns None when
    the provider truncates / fails, signalling that the scan was
    incomplete; callers should NOT stamp `first_scan_at` in that case
    so the next poll cycle tries again.
    """
    if conn.provider == "gitlab":
        return await gitlab_service.list_repo_tree(conn, owner, repo, ref)
    return await github_service.list_repo_tree(conn, owner, repo, ref)


def _changes_affect_prefixes(changed_files: list[str], prefixes: list[str]) -> bool:
    """Check if any changed files fall within any of the given directory prefixes.

    Uses strict prefix matching: only files starting with "{prefix}/" are
    considered relevant. Root-level files don't trigger subdirectory workspaces.
    """
    if not prefixes:
        return False
    normalized = [p.rstrip("/") + "/" for p in prefixes]
    return any(f.startswith(n) for f in changed_files for n in normalized)


def plan_apply_trigger_scope(ws: Workspace) -> list[str]:
    """The repo paths whose change triggers a plan/apply on this workspace.

    An EMPTY list means the whole repository, which is the long-standing
    behaviour for a workspace that narrows nothing -- see
    `_changes_affect_scope`.
    """
    if ws.trigger_prefixes:
        return list(ws.trigger_prefixes)
    return [ws.working_directory] if ws.working_directory else []


def configure_trigger_scope(ws: Workspace) -> list[str]:
    """The repo paths whose change triggers a configure on this workspace.

    The Ansible config root, and only it. #1974's own note said "both Ansible
    roots", `config_directory` and `inventory_paths` -- which was true when
    written and is not now: an `inventory_paths` entry resolves against the
    config root (`inventory_resolve._inventory_sources` builds `root / entry`)
    and `..` is refused by `validate_inventory_paths`, so every entry is inside
    `config_directory` by construction and a second term could only ever
    narrow the scope, never widen it.

    `config_directory == ""` means the Ansible root IS the top of the tree, so
    the scope is the whole repository -- the same asymmetry
    `git_fetch.workspace_fetch_paths` documents for the fetch, and for the same
    reason.
    """
    return [ws.config_directory] if ws.config_directory else []


def _changes_affect_scope(changed_files: list[str] | None, prefixes: list[str]) -> bool:
    """Whether a change set affects a trigger scope.

    Two sentinels, both long-standing and both meaning "everything":

    * `changed_files is None` -- the provider truncated the comparison, so we
      cannot tell and must not skip;
    * an EMPTY scope -- the workspace narrows nothing, so every path is in it.

    `_changes_affect_prefixes` answers False for an empty prefix list, which is
    the opposite of what an empty SCOPE means, and that is why this wrapper
    exists rather than the matcher being called directly.
    """
    if changed_files is None or not prefixes:
        return True
    return _changes_affect_prefixes(changed_files, prefixes)


def needs_change_list(ws: Workspace) -> bool:
    """Whether deciding this push needs the provider's changed-file list.

    An extra provider call per push per workspace is not free -- VCS rate
    limits are a real constraint here -- and a workspace whose every trigger
    scope is the whole repository cannot be narrowed by the answer: both
    operations fire or neither does, whatever changed. So the call is made only
    when some scope could actually exclude something.

    This is the long-standing behaviour for the plan/apply scope ("no
    `working_directory` and no `trigger_prefixes` means never ask"), extended
    to take the configure scope into account rather than replaced by it: a
    workspace narrowed only by its Ansible root still needs the list, because
    that root is what decides whether the configure fires.
    """
    if bool(ws.plan_apply_enabled) and plan_apply_trigger_scope(ws):
        return True
    return (
        bool(ws.configure_enabled)
        and bool(ws.auto_configure_enabled)
        and bool(configure_trigger_scope(ws))
    )


def operations_implied_by_push(ws: Workspace, changed_files: list[str] | None) -> tuple[bool, bool]:
    """What a push to this workspace's branch should create (#1974).

    Returns `(plan_apply, standalone_configure)`. Three roots, two operations,
    and both can fire from one push -- a change under `working_directory` is a
    plan/apply and one under `config_directory` is a configure, independently.

    The second element is a STANDALONE configure deliberately, and it is False
    when the plan/apply run will already carry one: on a workspace with
    `configure_after_apply` that run is a composite, so firing a separate
    configure as well would run the playbook twice for one push -- once before
    the apply had written the inventory it reads.

    A workspace that declares no configure operation, or has not opted into the
    git trigger, never gets one. Both are checked here rather than left to
    `create_run`'s refusal, because this is a decision about whether to do the
    work at all: the alternative is fetching an archive and writing a
    configuration version on every push in order to throw the run away, which
    is what a configure-only workspace did before this (#1974's own note on
    #2116).
    """
    plan_apply = bool(ws.plan_apply_enabled) and _changes_affect_scope(
        changed_files, plan_apply_trigger_scope(ws)
    )
    wants_configure = (
        bool(ws.configure_enabled)
        and bool(ws.auto_configure_enabled)
        and _changes_affect_scope(changed_files, configure_trigger_scope(ws))
    )
    if plan_apply and bool(ws.configure_after_apply):
        return True, False
    return plan_apply, wants_configure


async def _list_branches(conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
    """List branches via the appropriate provider."""
    if conn.provider == "gitlab":
        return await gitlab_service.list_branches(conn, owner, repo)
    return await github_service.list_repo_branches(conn, owner, repo)


async def _list_tags(conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
    """List tags via the appropriate provider."""
    if conn.provider == "gitlab":
        return await gitlab_service.list_tags(conn, owner, repo)
    return await github_service.list_repo_tags(conn, owner, repo)


async def _list_open_prs(
    conn: VCSConnection,
    owner: str,
    repo: str,
    base_branch: str,
    *,
    meta: VCSMetadataCache | None,
) -> list[PullRequest]:
    """Open PRs/MRs targeting `base_branch`, deduplicated per cycle (#1096).

    `meta` is keyword-only and required — see `_get_branch_sha` (#1329).
    """
    if meta is not None:
        # Distinct key space from the branch-SHA lookup, which shares the same
        # (conn, owner, repo, branch) tuple.
        return await meta.get_or_fetch(
            (str(conn.id), owner, repo, f"prs:{base_branch}"),
            lambda: _list_open_prs(conn, owner, repo, base_branch, meta=None),
        )
    if conn.provider == "gitlab":
        return await gitlab_service.list_open_prs(conn, owner, repo, base_branch)
    prs = await github_service.list_open_pull_requests(conn, owner, repo, base_branch)
    return [
        PullRequest(
            number=pr["number"],
            head_sha=pr["head_sha"],
            head_ref=pr["head_ref"],
            title=pr["title"],
            from_fork=bool(pr["from_fork"]),
            # Indexed, not `.get(..., "")`. The provider always emits this key
            # now, and a silent "" is the one value that matches no branch --
            # so a missing key should fail here rather than quietly remove the
            # pull request from whatever filters on it.
            base_ref=pr["base_ref"],
        )
        for pr in prs
    ]


async def _list_all_open_prs(
    conn: VCSConnection,
    owner: str,
    repo: str,
    *,
    meta: VCSMetadataCache | None,
) -> OpenPullRequests:
    """Every open PR/MR on the repository, whatever branch it targets (#2349).

    `_list_open_prs` above asks the provider to filter to one base branch,
    which is right for deciding what THIS workspace should plan and wrong for
    deciding which PRs are still open: the session table is keyed on
    (connection, repo, pr_number), so a branch-scoped answer made every PR
    targeting another branch indistinguishable from a closed one.

    `meta` is keyword-only and required, as for `_list_open_prs`. Its key space
    is distinct from the branch-scoped one — these are different questions with
    different answers, and one cycle may well ask both.
    """
    if meta is not None:
        return await meta.get_or_fetch(
            # NOT "prs:*" -- the branch-scoped key is `f"prs:{base_branch}"`,
            # so a workspace tracking a branch literally named `*` would
            # collide with this one, and the two keys hold different TYPES
            # (`list[PullRequest]` against `OpenPullRequests`). Any key that
            # cannot be produced by that f-string is safe; this one has no
            # colon at all.
            (str(conn.id), owner, repo, "prs-repo-wide"),
            lambda: _list_all_open_prs(conn, owner, repo, meta=None),
        )
    if conn.provider == "gitlab":
        return await gitlab_service.list_open_merge_requests_for_repo(conn, owner, repo)
    return await github_service.list_open_pull_requests_for_repo(conn, owner, repo)


async def _confirm_pr_is_closed(
    conn: VCSConnection,
    owner: str,
    repo: str,
    pr_number: int,
    *,
    meta: VCSMetadataCache | None = None,
) -> bool | None:
    """Ask the provider directly whether one pull request has closed.

    True closed or merged, False still open, **None when we could not tell** --
    and the caller must treat None as "leave it alone".

    This exists because absence from a listing is not the same question as
    closure, and the gap between them is a race the listing cannot close.
    Page-based pagination walks a collection that is *shrinking*: `state=open`
    loses a pull request the moment someone merges it, which shifts every later
    item back one position, so the first item of the next page is never
    returned. Ordering by creation keeps the ORDER stable -- that is what the
    listers do, and it is why an opened pull request is harmless -- but nothing
    stabilises MEMBERSHIP. The walk then reports `complete=True` having silently
    skipped a pull request that is still open, and reconciling on that absence
    closes its session and cancels its runs. That is the reported symptom
    (#2349) reintroduced by its own fix, as a narrow race rather than every
    cycle.

    GitHub offers no keyset pagination on `/pulls`, so the gap cannot be closed
    in the listing; it is closed here instead, at the only point where absence
    is about to become a decision. One call per candidate closure, and a pull
    request closes once, so the steady-state cost is nil.

    It deliberately does NOT distinguish merged from closed: both answer the
    only question the caller asks, and the caller writes `closed` either way.
    An earlier version of this docstring claimed the opposite -- that it made
    the merged/closed answer "truthful rather than inferred" -- which the code
    does not do. That distinction is supplied elsewhere, by the merge-commit
    attribution that writes `state = "merged"`.
    """
    from terrapod.services import github_service, gitlab_service

    # Memoised per cycle for the same reason the listing is: this runs once per
    # WORKSPACE, and workspaces on one repository are polled concurrently, so
    # without it the cost is (workspaces x candidate sessions) rather than
    # (candidate sessions). A session the provider cannot answer for is
    # re-queried on every cycle, so the unmemoised form leaks calls for as long
    # as that lasts rather than once.
    if meta is not None:
        return await meta.get_or_fetch(
            (str(conn.id), owner, repo, f"pr-closed:{pr_number}"),
            lambda: _confirm_pr_is_closed(conn, owner, repo, pr_number, meta=None),
        )

    try:
        if conn.provider == "gitlab":
            pr = await gitlab_service.get_pull_request(conn, owner, repo, pr_number)
        else:
            pr = await github_service.get_pull_request(conn, owner, repo, pr_number)
    except Exception as e:
        # Fail closed: an unreachable provider must not be read as "closed".
        logger.warning(
            "Could not confirm whether a pull request closed; leaving its session",
            repo=f"{owner}/{repo}",
            pr_number=pr_number,
            error=str(e),
        )
        return None

    if pr is None:
        # 404 — the pull request is gone entirely, which is as closed as it gets.
        return True
    if pr.merged:
        return True
    # Provider-native states: GitHub says open/closed, GitLab adds
    # opened/merged/locked. Anything unrecognised is an answer we do not
    # understand, and `None` is how that is said.
    if pr.state in ("closed", "merged"):
        return True
    if pr.state in ("open", "opened", "locked"):
        # `locked` is GitLab's transient state while a merge is in flight. It is
        # an answer -- the merge request has not closed yet -- not an unknown, so
        # it must not reach the warning below: that would log "unrecognised"
        # every cycle for an ordinary merge and spend a call each time.
        return False
    logger.warning(
        "Unrecognised pull request state from the provider; leaving its session",
        repo=f"{owner}/{repo}",
        pr_number=pr_number,
        state=pr.state,
    )
    return None


# --- Shared logic ---


def describe_vcs_error(e: BaseException) -> str:
    """Render a provider failure into a message an operator can act on (#1089).

    A VCS-wide stall — provider rate limiting, an outage, an expired
    credential — hits every workspace at once. Reporting it as a generic
    per-workspace failure sends triage in exactly the wrong direction, so the
    message names the HTTP status and, for a rate-limit response, how long
    until the window resets.

    Both providers call `raise_for_status()`, so the status and headers are
    already on the exception — they were simply being discarded.
    """
    import httpx

    if isinstance(e, httpx.HTTPStatusError):
        resp = e.response
        status = resp.status_code
        # GitHub uses x-ratelimit-*; GitLab uses RateLimit-*. httpx headers are
        # case-insensitive, so one lookup covers both spellings.
        remaining = resp.headers.get("x-ratelimit-remaining") or resp.headers.get(
            "ratelimit-remaining"
        )
        reset = resp.headers.get("x-ratelimit-reset") or resp.headers.get("ratelimit-reset")
        retry_after = resp.headers.get("retry-after")

        if status in (403, 429) and (remaining == "0" or retry_after or status == 429):
            detail = f"VCS provider rate limit hit (HTTP {status})"
            if remaining is not None:
                detail += f", {remaining} requests remaining"
            if retry_after:
                detail += f", retry after {retry_after}s"
            elif reset:
                try:
                    secs = int(reset) - int(datetime.now(UTC).timestamp())
                    if secs > 0:
                        detail += f", resets in {secs}s"
                except ValueError:
                    detail += f", resets at {reset}"
            return detail

        reason = (resp.reason_phrase or "").strip()
        return f"VCS provider returned HTTP {status}{f' {reason}' if reason else ''}"

    if isinstance(e, httpx.TimeoutException):
        return f"VCS provider request timed out: {type(e).__name__}"
    if isinstance(e, httpx.TransportError):
        return f"Cannot reach VCS provider: {type(e).__name__}: {e}"
    # Anything else keeps its own message — it is usually already the clearest
    # thing available. The type name is only worth adding when the exception
    # carries no message at all (a bare `KeyError()` would otherwise read as "").
    text = str(e).strip()
    return text or type(e).__name__


async def _resolve_branch(
    conn: VCSConnection,
    ws: Workspace,
    owner: str,
    repo: str,
    meta: VCSMetadataCache | None = None,
) -> str | None:
    """Resolve the tracked branch for a workspace.

    Returns None ONLY when the provider answered successfully but no branch
    could be determined. A transport or HTTP failure **propagates** (#1089):
    swallowing it here is what turned a provider 403/429 into the misleading
    "Cannot determine tracked branch", which reads like per-workspace
    misconfiguration rather than a shared upstream condition.
    """
    if ws.vcs_branch:
        return ws.vcs_branch

    default_branch = await _get_default_branch(conn, owner, repo, meta=meta)
    if default_branch:
        return default_branch
    logger.warning(
        "Cannot determine default branch",
        workspace=ws.name,
        repo=f"{owner}/{repo}",
    )
    return None


async def _stream_cv_upload_from_cache(
    cache_storage_key: str, workspace_id: uuid.UUID, cv_id: uuid.UUID
) -> None:
    """Materialise a cached VCS archive and stream-upload it to the workspace CV key.

    Uses temp files end-to-end — never holds the tarball in process memory.

    The archive is checked before it is copied (#1600). A damaged one is
    removed from the cache and the error raised, so this config version is
    never marked uploaded and the next attempt builds the archive afresh —
    rather than every run and retry for the commit downloading the same
    broken bytes.
    """
    storage = get_storage()
    cv_key = config_version_key(str(workspace_id), str(cv_id))

    async with materialize_archive(cache_storage_key) as path:
        from terrapod.services.vcs_archive_cache import (
            CorruptArchiveError,
            _file_chunks,
            verify_archive,
        )

        try:
            await asyncio.to_thread(verify_archive, path)
        except CorruptArchiveError as exc:
            logger.error(
                "Cached VCS archive is damaged; removing it so it is rebuilt",
                cache_key=cache_storage_key,
                error=str(exc),
            )
            try:
                await storage.delete(cache_storage_key)
            except Exception:
                logger.warning("Could not remove the damaged archive", exc_info=True)
            raise

        await storage.put_stream(
            cv_key,
            _file_chunks(path),
            content_type="application/x-tar",
        )


async def _create_vcs_run(
    db: AsyncSession,
    ws: Workspace,
    conn: VCSConnection,
    owner: str,
    repo: str,
    sha: str,
    branch: str,
    *,
    speculative: bool = False,
    pr_number: int | None = None,
    message: str = "",
    cache: VCSArchiveCache | None = None,
    meta: VCSMetadataCache | None = None,
    fetch_paths: list[str] | None = None,
    replaces_canceled: bool = False,
    is_configure: bool = False,
    reuse_cv_id: uuid.UUID | None = None,
) -> Run | None:
    """Download archive (via cache + streaming), create ConfigurationVersion and Run.

    The `cache` argument coalesces concurrent downloads of the same (conn, sha)
    across workspace polls in the same cycle. Pass None when this path is
    invoked one-shot (e.g. UI-queued runs); a fresh cache instance is built
    internally so the streaming pipeline still applies.

    Defensive dedup: if a run already exists for this (workspace, sha, branch,
    pr_number), return None rather than creating a duplicate. This catches
    races from any path that might create VCS-sourced runs — including the
    vcs_poll ↔ vcs_immediate_poll race fixed by the CAS in _poll_workspace_branch.

    `is_configure` asks for a STANDALONE configure instead of a plan/apply
    (#1974). `reuse_cv_id` names a configuration version already built for this
    commit, for the one push that creates both: the two runs must execute the
    same code, and building a second configuration version would upload the same
    tarball twice to say so.

    `replaces_canceled` drops CANCELED runs from that dedup, for the one caller
    that has just cancelled a run and means to replace it (`terrapod plan`,
    #1795). It is deliberately NOT the default: the poller must keep treating a
    cancelled run as "this SHA has been dealt with", or cancelling a PR run
    from the UI would simply bring it back on the next cycle — and on an
    apply_then_merge workspace that is the only way to release the lock the run
    holds. Whether a cancel means "stop" or "do it again" is the caller's
    knowledge, not something to infer from the row.
    """
    # Belt-and-braces against any path creating a duplicate run for the same
    # commit — the CAS in _poll_workspace_branch is the primary race closer.
    dedup_q = select(Run).where(
        Run.workspace_id == ws.id,
        Run.vcs_commit_sha == sha,
        Run.vcs_branch == branch,
        # One push can create a plan/apply AND a standalone configure (#1974),
        # and they are different runs for the same commit -- so without this
        # clause whichever was created first would make the other look like a
        # duplicate and it would never exist. Keyed on standalone-ness rather
        # than on `is_configure`, because a COMPOSITE is the plan/apply run.
        run_service.is_standalone_configure_sql(Run)
        if is_configure
        else not_(run_service.is_standalone_configure_sql(Run)),
    )
    if pr_number is None:
        dedup_q = dedup_q.where(Run.vcs_pull_request_number.is_(None))
    else:
        dedup_q = dedup_q.where(Run.vcs_pull_request_number == pr_number)
    if replaces_canceled:
        # An explicit re-plan is blocked only by a run that is still LIVE.
        #
        # This excluded `canceled` alone, which made `terrapod plan` a
        # permanent no-op in its most likely case (#1831). `_route_plan`
        # cancels runs `notin_(TERMINAL_STATES)`, so after a plan ERRORED
        # there is nothing to cancel -- and the errored run then matched this
        # dedup, `_create_vcs_run` returned None, and the author was told
        # nothing. The only escape was a new commit, which is the very
        # symptom #1795 set out to fix. Same for a run discarded in the UI.
        #
        # A terminal run is history, not coverage: none of applied, errored,
        # discarded or canceled means "a plan for this SHA is on its way".
        dedup_q = dedup_q.where(Run.status.notin_(run_service.TERMINAL_STATES))
    existing = await db.execute(dedup_q.limit(1))
    if existing.scalar_one_or_none() is not None:
        logger.info(
            "Skipping run creation — duplicate run already exists for this commit",
            workspace=ws.name,
            sha=sha[:8],
            branch=branch,
            pr_number=pr_number,
        )
        return None

    cv_id_for_run = reuse_cv_id

    if cache is None:
        cache = VCSArchiveCache()

    # Skipped entirely when a configuration version was already built for this
    # commit: the archive is in it, and fetching again to upload identical
    # bytes is the only thing a second fetch would achieve.
    #
    # Written as a statement inside the `try` rather than as a conditional
    # expression, because the refusal-containment gate
    # (`test_the_poller_wraps_both_fetch_call_sites`) reads this call's POSITION
    # -- it must be the first statement in a `try` so a repository refused by
    # the allowlist costs one workspace rather than the whole cycle -- and a
    # conditional expression made the call invisible to it. The gate said so
    # ("the matcher has rotted") rather than passing on nothing.
    cache_storage_key: str | None = None
    if cv_id_for_run is None:
        try:
            cache_storage_key = await cache.get_or_fetch(conn, owner, repo, sha, paths=fetch_paths)
        except Exception as e:
            logger.error(
                "Failed to fetch repo archive into cache",
                workspace=ws.name,
                ref=sha[:8],
                error=str(e),
            )
            return None

    if cv_id_for_run is None:
        cv = await run_service.create_configuration_version(
            db,
            workspace_id=ws.id,
            source="vcs",
            auto_queue_runs=False,
            speculative=speculative,
            archive_provenance="unprotected",
        )
        await db.flush()

        try:
            await _stream_cv_upload_from_cache(cache_storage_key, ws.id, cv.id)
        except Exception as e:
            logger.error(
                "Failed to materialise cached archive into config version",
                workspace=ws.name,
                ref=sha[:8],
                cache_key=cache_storage_key,
                error=str(e),
            )
            return None

        cv = await run_service.mark_configuration_uploaded(db, cv)
        cv_id_for_run = cv.id

    try:
        run = await run_service.create_run(
            db,
            workspace=ws,
            message=message,
            source="vcs",
            plan_only=speculative,
            configuration_version_id=cv_id_for_run,
            created_by="vcs-poller",
            # A git-driven configure carries no run options: a push cannot
            # express one, so it runs the workspace's declared default playbook
            # against its declared default limit -- which is what BOUNDS it
            # (#1974). A workspace whose `default_limit` names a canary group
            # cannot be made to fire wider by a push.
            is_configure=is_configure,
        )

        run.vcs_commit_sha = sha
        run.vcs_branch = branch
    except (
        run_service.PlanApplyNotEnabled,
        workspace_settings.ConfigureNotEnabled,
        # Reachable here and not merely defensive (#2527): a recovery or a
        # push-driven configure can carry a playbook an operator has narrowed
        # the allow-list past since. Skipped for the same reason as its
        # siblings -- the platform decided on this run, so there is nobody to
        # tell, and a workspace behaving exactly as declared is not an error.
        workspace_settings.PlaybookNotAllowed,
        workspace_settings.WorkspaceLocked,
    ) as exc:
        # The platform decided on this run, so there is nobody to tell: skip
        # quietly rather than logging an error once per poll cycle about a
        # workspace behaving exactly as declared. Both refusals are reachable --
        # `operations_implied_by_push` already checks both declarations, so
        # arriving here means one was turned off between that decision and this
        # call, which a long cycle makes perfectly possible.
        logger.info(
            "VCS run skipped: workspace declares no such operation",
            workspace=ws.name,
            is_configure=is_configure,
            reason=str(exc),
        )
        return None
    if pr_number is not None:
        run.vcs_pull_request_number = pr_number

    run = await run_service.queue_run(db, run)
    return run


async def _poll_workspace_branch(
    db: AsyncSession,
    ws: Workspace,
    conn: VCSConnection,
    owner: str,
    repo: str,
    branch: str,
    cache: VCSArchiveCache | None = None,
    meta: VCSMetadataCache | None = None,
    fetch_paths: list[str] | None = None,
) -> None:
    """Check the tracked branch for new commits and create a run."""
    sha = await _get_branch_sha(conn, owner, repo, branch, meta=meta)

    if sha is None:
        logger.warning(
            "Branch not found",
            workspace=ws.name,
            repo=f"{owner}/{repo}",
            branch=branch,
        )
        return

    if sha == ws.vcs_last_commit_sha:
        return

    # Atomic compare-and-set: advance vcs_last_commit_sha to the new sha ONLY
    # if no concurrent poll cycle has already done so. Closes the race between
    # periodic vcs_poll and webhook-triggered vcs_immediate_poll (issue #217).
    # If the CAS affects zero rows, another poll already handled this commit —
    # we bail without creating a run.
    old_sha = ws.vcs_last_commit_sha
    cas = (
        update(Workspace)
        .where(Workspace.id == ws.id)
        .where(Workspace.vcs_last_commit_sha.is_not_distinct_from(old_sha))
        .values(vcs_last_commit_sha=sha)
        .returning(Workspace.id)
    )
    cas_result = await db.execute(cas)
    if cas_result.scalar_one_or_none() is None:
        logger.debug(
            "Concurrent VCS poll already advanced this workspace, bailing",
            workspace=ws.name,
            sha=sha[:8],
        )
        return
    # Keep the in-memory ORM state consistent with the DB — and note that this
    # line is LOAD-BEARING for replication, not just tidiness. The CAS above
    # must stay a Core statement (the compare-and-swap with RETURNING is the
    # concurrency control), and a Core statement emits no outbox event; it is
    # this ORM assignment that puts the workspace in `session.dirty` so the
    # poller cursor reaches the standby. Delete it and the follower silently
    # stops tracking VCS progress.
    ws.vcs_last_commit_sha = sha
    await db.commit()

    # #314 lifecycle on branch-advance: if this is an autodiscovered
    # workspace and the tracked branch moved, apply rename-in-place /
    # delete-policy for its rule. Re-verifies dir absence against the
    # tree before any flag/destroy. Best-effort — never break the poll.
    if ws.autodiscovery_rule_id and old_sha:
        try:
            rule = await db.get(AutodiscoveryRule, ws.autodiscovery_rule_id)
            if rule is not None:
                fc = await _get_pr_file_changes(conn, owner, repo, old_sha, sha)
                await autodiscovery_lifecycle_service.reconcile_branch_advance(
                    db, rule, conn, owner, repo, branch, fc
                )
                await db.commit()
        except Exception:
            await db.rollback()
            logger.warning(
                "Autodiscovery lifecycle: branch-advance reconcile failed",
                workspace=ws.name,
                exc_info=True,
            )

    VCS_COMMITS_DETECTED.labels(provider=conn.provider).inc()

    logger.info(
        "New commit detected",
        workspace=ws.name,
        repo=f"{owner}/{repo}",
        branch=branch,
        old_sha=old_sha[:8] if old_sha else "(none)",
        new_sha=sha[:8],
    )

    # Which operations this push implies. `None` means we could not tell what
    # changed -- the provider truncated the comparison, or the first poll of a
    # workspace has no previous commit to compare against -- and both are
    # treated as "everything changed", which is the long-standing behaviour.
    changed: list[str] | None = None
    if old_sha and needs_change_list(ws):
        try:
            changed = await _get_changed_files(conn, owner, repo, old_sha, sha)
        except Exception as e:
            logger.warning(
                "Failed to get changed files, creating run anyway",
                workspace=ws.name,
                error=repr(e),
            )

    wants_plan_apply, wants_configure = operations_implied_by_push(ws, changed)
    if not wants_plan_apply and not wants_configure:
        logger.info(
            "Skipping run — no changes match this workspace's trigger scopes",
            workspace=ws.name,
            plan_apply_scope=plan_apply_trigger_scope(ws),
            configure_scope=configure_trigger_scope(ws) if ws.auto_configure_enabled else None,
            changed_files=(changed or [])[:20],
            changed_files_count=len(changed or []),
        )
        return

    created: list[tuple[Run, bool]] = []
    try:
        # Plan/apply first when both are wanted, and that ordering is not
        # cosmetic: an apply may write the inventory rows a configure reads, so
        # a configure that ran first would target a stale host set (#1974). The
        # claim loop's per-workspace serialisation then holds the configure in
        # `queued` until the apply-capable run ahead of it is done, because a
        # standalone configure is not plan-only and so meets that gate.
        if wants_plan_apply:
            run = await _create_vcs_run(
                db,
                ws,
                conn,
                owner,
                repo,
                sha,
                branch,
                message=f"Triggered by commit {sha[:8]} on {branch}",
                cache=cache,
                meta=meta,
                fetch_paths=fetch_paths,
            )
            if run:
                created.append((run, False))
        if wants_configure:
            # The same configuration version where one was just built: both runs
            # must execute the same commit's code, and a second one would upload
            # the identical tarball to say so.
            reuse = created[0][0].configuration_version_id if created else None
            configure_run = await _create_vcs_run(
                db,
                ws,
                conn,
                owner,
                repo,
                sha,
                branch,
                message=f"Configure triggered by commit {sha[:8]} on {branch}",
                cache=cache,
                meta=meta,
                fetch_paths=fetch_paths,
                is_configure=True,
                reuse_cv_id=reuse,
            )
            if configure_run:
                created.append((configure_run, True))
    except Exception:
        # The claim above is already committed, so a rollback cannot undo it.
        # Release it explicitly or this commit is skipped forever (#1099).
        await _release_commit_claim(ws.id, sha, old_sha)
        raise

    for run, is_configure in created:
        VCS_RUNS_CREATED.labels(
            provider=conn.provider, type="configure" if is_configure else "push"
        ).inc()

        logger.info(
            "VCS run created",
            workspace=ws.name,
            run_id=str(run.id),
            commit_sha=sha[:8],
            branch=branch,
            is_configure=is_configure,
        )
    # Tie this commit's runs back to the PR whose merge produced it (#1878).
    # Once for the commit rather than once per run: it is a property of the
    # commit, and it writes to whichever runs it finds for it.
    #
    # Best-effort: the runs are already made, and failing to attribute them must
    # not fail the poll cycle that made them.
    if created:
        try:
            await _attribute_merge_commit(db, conn, owner, repo, sha, meta=meta)
        except Exception as e:  # noqa: BLE001 — attribution is not worth a cycle
            logger.debug(
                "Could not attribute commit to a PR",
                repo=f"{owner}/{repo}",
                commit_sha=sha[:8],
                error=str(e),
            )


async def _attribute_merge_commit(
    db: AsyncSession,
    conn: VCSConnection,
    owner: str,
    repo: str,
    sha: str,
    *,
    meta: VCSMetadataCache,
) -> None:
    """Record that `sha` is the merge commit of one of this repo's PRs (#1878).

    The post-merge plan+apply is a branch run, so it carries no PR number —
    deliberately, since three separate places in this poller read that field as
    "this is a speculative PR run" and would queue the run again, dedupe it
    wrongly, or force-cancel it. The commit is therefore the only honest join
    back to the PR, and the provider is the only thing that can make it.

    **Bounded three ways**, because this is a per-commit API call on the poll
    path. It is memoised per repo per commit through the cycle's metadata cache,
    so a monorepo's many workspaces share one call; it is skipped entirely
    unless a session for this repo could plausibly match; and the answer is
    immutable once written, so it is asked once and never again.
    """
    repo_path = f"{owner}/{repo}"
    open_sessions = (
        (
            await db.execute(
                select(PRSession).where(
                    PRSession.vcs_connection_id == conn.id,
                    PRSession.repo == repo_path,
                    PRSession.merge_commit_sha.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not open_sessions:
        return
    by_number = {sess.pr_number: sess for sess in open_sessions}

    numbers = await meta.get_or_fetch(
        (str(conn.id), owner, repo, f"pulls-for:{sha}"),
        lambda: _provider_pulls_for_commit(conn, owner, repo, sha),
    )
    for number in numbers:
        sess = by_number.get(number)
        if sess is None:
            continue
        sess.merge_commit_sha = sha
        # `merged` at last, and truthfully. `_reconcile_closed_pr_sessions`
        # stamps `closed` by set difference against the open-PR list and never
        # asks the provider why a PR left it, so a PR merged by a human in the
        # web UI has been indistinguishable from an abandoned one. The provider
        # has now told us which this was.
        sess.state = "merged"
        await db.commit()
        logger.info(
            "Attributed merge commit to PR",
            repo=repo_path,
            pr_number=number,
            commit_sha=sha[:8],
        )
        return


async def _upsert_pr_session(
    db: AsyncSession,
    conn: VCSConnection,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> PRSession:
    """Find or create the PRSession row for this (connection, repo, PR).

    Updates `head_sha` if the PR has new commits. Idempotent — designed
    to be called every poll cycle that sees an open PR. Returns the
    persisted row (flushed but not committed; caller drives the commit).
    """
    existing = await db.execute(
        select(PRSession).where(
            PRSession.vcs_connection_id == conn.id,
            PRSession.repo == repo,
            PRSession.pr_number == pr_number,
        )
    )
    sess = existing.scalar_one_or_none()
    if sess is None:
        sess = PRSession(
            vcs_connection_id=conn.id,
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
            state="open",
        )
        db.add(sess)
        await db.flush()
        return sess
    if sess.head_sha != head_sha:
        sess.head_sha = head_sha
        sess.auto_merge_outcome = None
        sess.auto_merge_reason = None
    if sess.state != "open":
        sess.state = "open"
    return sess


def _comment_is_after_session_start(c: PRComment, sess: PRSession) -> bool:
    """Whether a comment was written after Terrapod began tracking the PR.

    Only used for a session with no cursor yet — see `_poll_pr_comments`.

    Fails CLOSED on a timestamp we cannot read: an unparseable date means we
    cannot tell whether the comment predates the session, and dispatching a
    command that might be days old is the failure this guard exists to stop.
    Skipping it costs the author a re-comment; running it cancelled their run.
    """
    created = getattr(c, "created_at", "") or ""
    try:
        # `fromisoformat` handles the `Z` suffix from 3.11 on; both providers
        # send RFC3339.
        when = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        logger.warning(
            "comment poll: unreadable comment timestamp, skipping",
            repo=sess.repo,
            pr_number=sess.pr_number,
            comment_id=c.id,
            created_at=created,
        )
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    started = sess.created_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return when >= started


def _comment_is_unedited(c: PRComment) -> bool:
    """Whether the comment's update time is its creation time; unreadable is edited."""
    try:
        created = datetime.fromisoformat((c.created_at or "").replace("Z", "+00:00"))
        updated = datetime.fromisoformat((c.updated_at or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if created.tzinfo is None or updated.tzinfo is None:
        return False
    return created == updated


async def _poll_pr_comments(
    db: AsyncSession,
    conn: VCSConnection,
    repo: str,
) -> None:
    """Poll-fallback for `issue_comment` / `note` webhooks (#282).

    For each open PRSession on this (connection, repo), fetch comments
    since the last processed comment id and dispatch any `terrapod ...`
    commands via the scheduler. The scheduler's per-comment-id dedup
    key ensures webhook+poll racing doesn't double-dispatch.

    Required for deployments where the GitHub App doesn't have
    `issue_comment` webhook delivery (firewalled installs, local dev
    stacks, App permission upgrade not yet accepted) — webhooks
    accelerate, polling is the source of truth.
    """
    sessions = await db.execute(
        select(PRSession).where(
            PRSession.vcs_connection_id == conn.id,
            PRSession.repo == repo,
            PRSession.state == "open",
        )
    )
    open_sessions = list(sessions.scalars().all())
    if not open_sessions:
        return

    owner, repo_name = repo.split("/", 1)
    for sess in open_sessions:
        try:
            if conn.provider == "github":
                comments = await github_service.list_pr_comments_typed(
                    conn, owner, repo_name, sess.pr_number, since=None
                )
            elif conn.provider == "gitlab":
                comments = await gitlab_service.list_pr_comments_typed(
                    conn, owner, repo_name, sess.pr_number, since=None
                )
            else:
                continue
        except Exception as e:
            logger.warning(
                "comment poll: provider call failed",
                repo=repo,
                pr_number=sess.pr_number,
                error=str(e),
            )
            continue

        # Filter to comments newer than the last processed id (string
        # compare is fine — GitHub + GitLab comment ids are
        # monotonically increasing integers as strings).
        #
        # A session that has never processed a comment has no cursor, and
        # treating that as "everything is new" replayed the PR's entire
        # history the moment Terrapod started tracking it (#1796). A
        # `terrapod plan` written days earlier — before the App had the
        # permission, or before the workspace was apply_then_merge — then
        # ran against the session's first run and cancelled it. So the
        # session's own creation time is the cursor until a real one
        # exists: a command predates Terrapod's knowledge of the PR or it
        # does not, and only the latter was addressed to us.
        #
        # Timestamps rather than a stamped id deliberately: stamping would
        # need a provider call at session creation, and would swallow a
        # command posted in the window between creating the session and
        # first polling it — up to a poll interval, because sessions are
        # created after this function runs in the same cycle.
        new_comments = [
            c
            for c in comments
            if (
                _comment_is_after_session_start(c, sess)
                if sess.last_processed_comment_id is None
                else int(c.id) > int(sess.last_processed_comment_id)
            )
        ]
        for c in new_comments:
            # Local import to avoid pulling the parser into the global
            # import graph for this single use.
            from terrapod.services.vcs_command_parser import is_command_comment

            if not is_command_comment(c.body):
                continue
            # A poll sees the CURRENT text under the AUTHOR's id, and anyone with write
            # access can edit someone else's comment, so an edited one never runs.
            if not _comment_is_unedited(c):
                logger.warning(
                    "comment poll: skipped an edited comment",
                    repo=repo,
                    pr_number=sess.pr_number,
                    comment_id=c.id,
                )
                continue
            await enqueue_trigger(
                "vcs_comment_dispatch",
                {
                    "connection_id": str(conn.id),
                    "repo": repo,
                    "pr_number": sess.pr_number,
                    "comment_id": c.id,
                    "actor_login": c.author_login,
                    "actor_user_id": c.author_user_id,
                    "body": c.body,
                },
                dedup_key=f"vcs_cmd:{conn.id}:{repo}:{sess.pr_number}:{c.id}",
            )
            logger.info(
                "comment poll: dispatched terrapod command",
                repo=repo,
                pr_number=sess.pr_number,
                comment_id=c.id,
                author=c.author_login,
            )
        if new_comments:
            # Advance the cursor regardless of whether any comments
            # matched the parser — saves us re-scanning prose comments.
            sess.last_processed_comment_id = max((c.id for c in new_comments), key=lambda x: int(x))


async def _reconcile_closed_pr_sessions(
    db: AsyncSession,
    conn: VCSConnection,
    repo: str,
    open_pr_numbers: set[int],
    *,
    meta: VCSMetadataCache | None = None,
) -> None:
    """Detect PRs that have been closed since the last poll and clean up.

    For each open PRSession on this (connection, repo) that's no longer
    in the VCS provider's open-PR list, cancel any active runs to release
    the workspace lock and mark the session as `closed`. This is the
    poll-cycle fallback for the `pull_request:closed` webhook (which
    phase 4 wires up). Hook-and-poll per #282: webhooks accelerate, polling
    is the source of truth.
    """
    sessions = await db.execute(
        select(PRSession).where(
            PRSession.vcs_connection_id == conn.id,
            PRSession.repo == repo,
            PRSession.state == "open",
        )
    )
    # The workspaces on this (connection, repo), resolved once rather than per
    # session. Matched on the PARSED repo (#2199): the suffix match this
    # replaced missed every workspace whose URL ends `.git`, so a closed PR's
    # runs were never cancelled and an apply-capable `planned` run went on
    # holding the workspace lock -- exactly what the comment below says must
    # not happen.
    #
    # Not `_select_workspace_ids(repo=..., provider=...)`, which does the same
    # exact-match but scopes by PROVIDER: with two GitHub connections holding
    # the same `owner/repo`, that would widen this from one connection to both,
    # and a broader predicate is the defect being fixed.
    scoped = await db.execute(select(Workspace).where(Workspace.vcs_connection_id == conn.id))
    scoped_ws_ids = [
        ws.id for ws in scoped.scalars().all() if _provider_workspace_repo_is(ws, repo)
    ]

    owner, _, repo_name = repo.partition("/")

    for sess in sessions.scalars().all():
        if sess.pr_number in open_pr_numbers:
            continue
        # Absent from the listing is a CANDIDATE for closure, not a verdict.
        # Confirm it with the provider before acting, because the listing's
        # absence and the pull request's closure are different questions and
        # the gap between them is a race -- see `_confirm_pr_is_closed`. The
        # reported requirement was exactly this: "a session should only close
        # when the provider reports the PR closed or merged".
        if not repo_name:
            # Fail CLOSED. This was `if repo_name:`, which skipped the
            # confirmation altogether on a malformed "owner/" and closed the
            # session with no provider answer at all -- the exact inverse of
            # the invariant. Not reachable today (an empty repo segment makes
            # the listing 404 and abandon the poll first), but the guard must
            # not be the one written in the unsafe direction.
            logger.warning(
                "Cannot confirm a pull request's state without a repository name; "
                "leaving its session",
                repo=repo,
                pr_number=sess.pr_number,
            )
            continue
        confirmed = await _confirm_pr_is_closed(conn, owner, repo_name, sess.pr_number, meta=meta)
        if confirmed is not True:
            logger.info(
                "Leaving an open PR session alone; the provider does not "
                "report its pull request closed",
                repo=repo,
                pr_number=sess.pr_number,
                provider_says_closed=confirmed,
            )
            continue
        # PR no longer in the open list — cancel the runs still in flight,
        # close the session.
        #
        # Scoped to the workspaces on this connection and repo. Matching the
        # PR number alone force-cancelled every active run carrying that
        # number in EVERY repository Terrapod tracks: PR numbers are small
        # integers, so two repositories sharing one is the ordinary case, not
        # an edge.
        #
        # One predicate, shared with the module-impact sweep (#2173), because
        # this one asked "is it not terminal" and `planned` is not terminal — so
        # it cancelled every FINISHED speculative plan, which is a result
        # somebody is reading rather than work in flight. An apply-capable
        # `planned` run is still cancelled, and must be: it holds the workspace
        # against every other PR until something clears it, and nothing else
        # would.
        active = await db.execute(
            select(Run).where(
                Run.vcs_pull_request_number == sess.pr_number,
                run_service.pr_closure_cancels_sql(Run),
                Run.workspace_id.in_(scoped_ws_ids),
            )
        )
        for run in active.scalars().all():
            try:
                # `force=True` stays, and the predicate above is what makes it
                # safe: `cancel_run` refuses `planned` without it, and an
                # apply-capable `planned` run is one we must still cancel. The
                # reason is new — without one the row is byte-identical to a
                # user-initiated cancel, which is why the symptom read as
                # flakiness rather than as a decision.
                await run_service.cancel_run(
                    db,
                    run,
                    force=True,
                    reason=run_service.pr_closed_cancel_reason(sess.pr_number),
                )
                logger.info(
                    "Canceled run for closed PR",
                    run_id=str(run.id),
                    pr_number=sess.pr_number,
                    repo=repo,
                )
            except ValueError as e:
                # It left a cancelable state while we were deciding — almost
                # always a plan that finished. Not a failure: the point of the
                # fix is that a finished plan survives its PR closing.
                logger.info(
                    "Left run alone for closed PR; it is no longer cancelable",
                    run_id=str(run.id),
                    status=run.status,
                    pr_number=sess.pr_number,
                    reason=str(e),
                )
            except Exception as e:
                logger.warning(
                    "Failed to cancel run for closed PR",
                    run_id=str(run.id),
                    pr_number=sess.pr_number,
                    error=str(e),
                )
        sess.state = "closed"


def _note_decision(
    decisions: PRDecisions | None,
    ws: Workspace,
    conn: VCSConnection,
    slug: str,
    pr: PullRequest,
    outcome: str,
    reason: str = "",
) -> None:
    if decisions is not None:
        decisions.record(ws, conn, slug, pr, outcome, reason)


def _refusal_outcome(ws: Workspace, speculative: bool) -> tuple[str, str]:
    """Why no run came back: `create_run`'s own refusal, with the shape it resolves.

    Only `PlanApplyNotEnabled` proves nothing is planned; anything else is undecided.
    """
    is_configure, after_apply = run_service.resolve_configure_shape(
        ws,
        requested_configure=False,
        plan_only=speculative,
        is_destroy=False,
    )
    try:
        workspace_settings.require_run_operations(
            ws, is_configure=is_configure, configure_after_apply=after_apply
        )
    except workspace_settings.PlanApplyNotEnabled:
        return "not_affected", "declares no plan/apply operation"
    except ValueError:
        pass
    return "undecided", "run not created"


async def _poll_workspace_prs(
    db: AsyncSession,
    ws: Workspace,
    conn: VCSConnection,
    owner: str,
    repo: str,
    branch: str,
    cache: VCSArchiveCache | None = None,
    meta: VCSMetadataCache | None = None,
    fetch_paths: list[str] | None = None,
    *,
    decisions: PRDecisions | None = None,
) -> None:
    """Reconcile PR sessions across the repository, then plan the PRs/MRs
    targeting the tracked branch.

    Two halves at two different scopes, which is the whole of #2349 — see the
    comment below.
    """
    # One repo-wide listing serves both halves of this function, and they need
    # DIFFERENT scopes (#2349):
    #
    #   - reconciliation asks "which PRs are still open on this repository",
    #     because that is the scope of the session rows it closes;
    #   - the planning loop asks "which open PRs target the branch THIS
    #     workspace tracks", which is this listing filtered locally on
    #     `base_ref`.
    #
    # It used to ask the provider for the branch-scoped list and hand that to
    # both. Two workspaces on one repository tracking different branches then
    # closed each other's sessions every cycle — cancelling the planned run and
    # leaving `terrapod ...` commands answering "not tracking this pull
    # request" on a PR that was still open.
    #
    # The call cost moves in BOTH directions, and an earlier version of this
    # comment claimed only the favourable one ("fewer provider calls than it
    # replaces, not more"). That was wrong: `_list_open_prs` has been memoised
    # per `(conn, owner, repo, "prs:<branch>")` since #1096, so the old cost
    # was one call per distinct tracked BRANCH, not per workspace.
    #
    # Against that, this listing is one call per distinct REPOSITORY — so it is
    # cheaper for an estate whose workspaces track several branches of one
    # repository — but it is paginated, so it costs `ceil(open_prs / 100)`
    # where the branch-scoped call always cost exactly one. A single-branch
    # repository with 350 open pull requests therefore goes from 1 call per
    # cycle to 4. `docs/vcs-integration.md` carries the corrected arithmetic,
    # because that is the page an operator sizes an estate from.
    listing = await _list_all_open_prs(conn, owner, repo, meta=meta)

    # Hook-and-poll fallbacks (#282).
    #
    # PR-closed reconciliation runs in BOTH modes, because both now create the
    # PRSession it closes (the PR status comment hangs off that row). Leaving
    # it apply-then-merge-only stranded every merge-then-apply session at
    # `state='open'` for good. It also cancels the closed PR's speculative
    # runs, which is work nobody is waiting for any more.
    #
    # Depends on #1760, which scopes the cancel inside that function to the
    # repository whose PR closed. Without it, reaching this code from every
    # workspace rather than only apply-then-merge ones turns a latent
    # cross-repository collision into a likely one.
    #
    # Gated on a COMPLETE listing. Reconciliation concludes from an absence, so
    # a truncated list is not a smaller answer to the same question — it is a
    # wrong one, in the direction that closes live sessions and cancels work
    # somebody is waiting for.
    if listing.complete:
        if decisions is not None:
            decisions.listing(conn, f"{owner}/{repo}", listing.prs)
        open_pr_numbers = {pr.number for pr in listing.prs}
        await _reconcile_closed_pr_sessions(db, conn, f"{owner}/{repo}", open_pr_numbers, meta=meta)
        # The planning half, scoped back to this workspace's own branch.
        # Without this filter the widened listing would have every workspace
        # plan every PR on the repository — a worse fault than the one being
        # fixed.
        prs = [pr for pr in listing.prs if pr.base_ref == branch]
    else:
        logger.warning(
            "Skipping PR-session reconciliation: the open-PR listing is incomplete",
            repo=f"{owner}/{repo}",
            listed=len(listing.prs),
        )
        # And plan from the BRANCH-SCOPED listing instead, which the provider
        # filters server-side and which is therefore complete for this branch
        # however many open pull requests the repository has.
        #
        # Filtering the truncated repo-wide list would have been the quiet
        # fault here. The walk is ordered by creation ASCENDING — correct for
        # the absence question, because nothing shifts when a pull request is
        # opened mid-walk — so a truncated listing holds the OLDEST pull
        # requests and drops the newest. A developer opening a pull request on
        # a repository past the walk's bound would have got no speculative
        # plan at all, on any cycle, which is the core loop this product
        # exists to serve. The branch-scoped call is what v1.11.2 used for
        # planning, so this path is exactly its behaviour.
        prs = await _list_open_prs(conn, owner, repo, branch, meta=meta)

    if ws.vcs_workflow == "apply_then_merge":
        # Comment polling stays apply-then-merge only: it dispatches
        # `terrapod ...` commands, and those drive applies, which default-mode
        # PR runs do not do. Covers a webhook the provider didn't deliver (no
        # subscription, firewall) or one that raced this poll cycle (the
        # dispatcher's dedup key handles the race).
        await _poll_pr_comments(db, conn, f"{owner}/{repo}")

    slug = f"{owner}/{repo}"
    for pr in prs:
        # A fork PR does not plan unless the workspace opted in.
        #
        # First in the loop, before the dedup query, because the decision needs
        # nothing but the PR itself and the answer is "do nothing at all" — no
        # run row, no archive fetch, no provider call. Re-evaluating it each
        # cycle is free for the same reason.
        #
        # Deliberately NOT extended to same-repository PRs. Their author has
        # write access and can already get code applied by merging, so gating
        # them buys almost nothing and costs the product its core loop: a
        # developer who opens a PR and gets no plan is being asked to merge
        # blind, which is the failure this tool exists to prevent.
        if pr.from_fork and not ws.allow_fork_pr_plans:
            logger.info(
                "vcs.pr.fork_plan_skipped",
                workspace_id=str(ws.id),
                pr_number=pr.number,
                head_sha=pr.head_sha,
                repo=f"{owner}/{repo}",
            )
            _note_decision(decisions, ws, conn, slug, pr, "fork_skipped")
            continue

        # Check if we already have any run for this PR + SHA (avoid duplicates)
        existing = await db.execute(
            select(Run)
            .where(
                Run.workspace_id == ws.id,
                Run.vcs_pull_request_number == pr.number,
                Run.vcs_commit_sha == pr.head_sha,
            )
            .limit(1)
        )
        if existing.scalar_one_or_none() is not None:
            _note_decision(decisions, ws, conn, slug, pr, "affected")
            continue

        # VCS subdirectory filtering for PRs: compare PR head against tracked branch.
        # Resolved before anything else in the loop does work, because a PR we have
        # already decided not to run is done, exactly as a PR we have run is done —
        # but only a run leaves a row for the guard above to find. Without the memo
        # the skip is indistinguishable from "never processed" and is recomputed, at
        # the cost of one provider call, every cycle forever (#1330). Checking it here
        # rather than further down also keeps a permanently-filtered PR from
        # incrementing VCS_PRS_DETECTED and logging "New PR commit detected" on every
        # cycle, which would leave the counter useless for alerting (#1332).
        pr_prefixes = (
            ws.trigger_prefixes
            if ws.trigger_prefixes
            else ([ws.working_directory] if ws.working_directory else [])
        )
        prefix_filtered = bool(pr_prefixes and ws.vcs_last_commit_sha)
        if prefix_filtered and await _pr_decision_is_remembered(
            ws.id, pr.number, pr.head_sha, pr_prefixes
        ):
            _note_decision(decisions, ws, conn, slug, pr, "not_affected")
            continue

        # Cancel any existing non-terminal runs for this PR (superseded by new commit)
        stale_result = await db.execute(
            select(Run).where(
                Run.workspace_id == ws.id,
                Run.vcs_pull_request_number == pr.number,
                Run.status.notin_(run_service.TERMINAL_STATES),
            )
        )
        for stale_run in stale_result.scalars().all():
            try:
                await run_service.cancel_run(db, stale_run, force=True)
                logger.info(
                    "Canceled stale PR run",
                    run_id=str(stale_run.id),
                    pr_number=pr.number,
                    workspace=ws.name,
                )
            except Exception as e:
                logger.warning(
                    "Failed to cancel stale PR run",
                    run_id=str(stale_run.id),
                    error=str(e),
                )

        VCS_PRS_DETECTED.labels(provider=conn.provider).inc()

        logger.info(
            "New PR commit detected",
            workspace=ws.name,
            pr_number=pr.number,
            head_ref=pr.head_ref,
            head_sha=pr.head_sha[:8],
            title=pr.title,
        )

        if prefix_filtered:
            try:
                changed = await _get_changed_files(
                    conn, owner, repo, ws.vcs_last_commit_sha, pr.head_sha
                )
                # None means truncated — create run unconditionally
                if changed is not None and not _changes_affect_prefixes(changed, pr_prefixes):
                    logger.info(
                        "Skipping PR run — no changes match trigger prefixes",
                        workspace=ws.name,
                        pr_number=pr.number,
                        trigger_prefixes=pr_prefixes,
                        changed_files=changed[:20],
                        changed_files_count=len(changed),
                    )
                    await _remember_pr_decision(ws.id, pr.number, pr.head_sha, pr_prefixes)
                    _note_decision(decisions, ws, conn, slug, pr, "not_affected")
                    continue
            except Exception as e:
                logger.warning(
                    "Failed to get changed files for PR, creating run anyway",
                    workspace=ws.name,
                    pr_number=pr.number,
                    error=repr(e),
                )

        # Branch on workspace mode (#282).
        # - merge_then_apply (default): PR run is speculative plan-only.
        # - apply_then_merge: PR run is a full plan-and-apply that saves
        #   the tfplan and sits in `planned` waiting on a user comment.
        #   The non-speculative run holds the workspace lock through
        #   `planned` (confirmed via Q8 in #282 — non-plan-only runs
        #   only release the lock at terminal/applied/cancelled).
        is_apply_then_merge = ws.vcs_workflow == "apply_then_merge"
        speculative = not is_apply_then_merge
        if is_apply_then_merge:
            message = f"Plan for PR #{pr.number}: {pr.title}"
        else:
            message = f"Speculative plan for PR #{pr.number}: {pr.title}"

        run = await _create_vcs_run(
            db,
            ws,
            conn,
            owner,
            repo,
            pr.head_sha,
            pr.head_ref,
            speculative=speculative,
            pr_number=pr.number,
            message=message,
            cache=cache,
            meta=meta,
            fetch_paths=fetch_paths,
        )

        if run:
            VCS_RUNS_CREATED.labels(provider=conn.provider, type="pr").inc()
            # Upsert the conversation-state row so later phases (status
            # comment, dispatcher) can hang state off a stable PRSession id
            # without re-querying the VCS.
            #
            # Both modes, not just apply-then-merge: the PR status comment is
            # driven off a PRSession, so restricting the row to one mode left
            # merge-then-apply PRs with only the per-workspace link comment —
            # no plan counts, no cost delta, no gate verdicts — although the
            # renderer has always had a merge-then-apply cell ("will apply on
            # merge"). The mode-specific fallbacks above (closed-PR
            # reconciliation, comment-command polling) stay apply-then-merge
            # only, because those drive applies rather than reporting.
            sess = await _upsert_pr_session(db, conn, f"{owner}/{repo}", pr.number, pr.head_sha)
            # Fire the status-comment refresh asynchronously so the
            # poll cycle isn't blocked on the VCS API write.
            #
            # Deliberately best-effort (no retry): the enqueue needs Redis, and
            # the run is created but NOT yet committed at this point, so a
            # raising enqueue would roll the run back and leave the PR unplanned
            # for as long as Redis is down. A missing comment is worth less than
            # a missing plan. The plan-completion refresh in
            # `run_service.complete_plan` re-posts the comment with the real
            # counts anyway, so a dropped enqueue here costs the "queued"
            # snapshot, not the comment.
            try:
                await enqueue_trigger(
                    "vcs_status_comment_update",
                    {"session_id": str(sess.id)},
                    dedup_key=f"vcs_status:{sess.id}",
                )
            except Exception as e:
                logger.warning(
                    "Failed to enqueue PR status-comment refresh",
                    pr_number=pr.number,
                    workspace=ws.name,
                    error=repr(e),
                )
            await db.commit()
            logger.info(
                "Speculative run created for PR",
                workspace=ws.name,
                run_id=str(run.id),
                pr_number=pr.number,
                head_sha=pr.head_sha[:8],
            )
            _note_decision(decisions, ws, conn, slug, pr, "affected")
        else:
            outcome, reason = _refusal_outcome(ws, speculative)
            _note_decision(decisions, ws, conn, slug, pr, outcome, reason)

    if decisions is not None:
        decisions.completed(ws.id, conn, slug)


async def _poll_workspace(
    db: AsyncSession,
    ws: Workspace,
    cache: VCSArchiveCache | None = None,
    meta: VCSMetadataCache | None = None,
    paths_unions: "PathsUnionMap | None" = None,
    *,
    decisions: PRDecisions | None = None,
) -> None:
    """Poll a single workspace: check branch for pushes and PRs for speculative plans.

    `cache` coalesces concurrent (conn, sha, paths) fetches across workspaces
    in the same poll cycle. Pass None for one-shot calls; a fresh cache is
    built inside `_create_vcs_run` so streaming + per-call disk-temp
    behaviour still applies.

    `paths_unions` is the per-`(conn, owner, repo)` union map; we look up
    this workspace's group and pass the resolved path list to
    `_create_vcs_run` so the partial-clone fetch is narrowed.
    """
    if not ws.vcs_repo_url or not ws.vcs_connection_id:
        return

    # Stamp the attempt BEFORE anything that can fail (#1089). `vcs_last_polled_at`
    # only advances on success, so a workspace failing every cycle has a frozen
    # timestamp indistinguishable from "not due yet". This one always moves, which
    # is what lets a monitor alert on `attempted_at - polled_at > threshold`
    # regardless of whether an error was recorded.
    ws.vcs_last_attempted_at = now_utc()

    conn = await db.get(VCSConnection, ws.vcs_connection_id)
    if not conn or conn.status != "active":
        ws.vcs_last_error = "VCS connection is not active"
        ws.vcs_last_error_at = now_utc()
        logger.warning(
            "VCS connection not active",
            workspace=ws.name,
            connection_id=str(ws.vcs_connection_id),
        )
        return

    parsed = _parse_repo_url(conn, ws.vcs_repo_url)
    if not parsed:
        ws.vcs_last_error = f"Cannot parse VCS repo URL: {ws.vcs_repo_url}"
        ws.vcs_last_error_at = now_utc()
        logger.warning(
            "Cannot parse VCS repo URL",
            workspace=ws.name,
            url=ws.vcs_repo_url,
            provider=conn.provider,
        )
        return

    owner, repo = parsed

    # Name what this poll is working on, so the spend lands against a repo and
    # workspace rather than only against "workspace-poll" (#1339). During an
    # incident the useful question is which repo to fix, and one misconfigured
    # workspace is invisible in a per-subsystem total.
    with vcs_rate_limit.vcs_target(
        repo=f"{owner}/{repo}", consumer=ws.name, kind="workspace", labels=ws.labels
    ):
        await _poll_workspace_repo(
            db, ws, conn, owner, repo, cache, meta, paths_unions, decisions=decisions
        )


async def _poll_workspace_repo(
    db, ws, conn, owner, repo, cache, meta, paths_unions, *, decisions: PRDecisions | None = None
) -> None:
    try:
        branch = await _resolve_branch(conn, ws, owner, repo, meta)
    except Exception as e:
        # The provider call itself failed — report THAT, not a derived symptom.
        ws.vcs_last_error = describe_vcs_error(e)[:500]
        ws.vcs_last_error_at = now_utc()
        logger.error(
            "Failed to resolve tracked branch",
            workspace=ws.name,
            repo=f"{owner}/{repo}",
            error=str(e),
        )
        return
    if not branch:
        # Genuinely unresolvable from a SUCCESSFUL response — the only case this
        # message is now used for.
        ws.vcs_last_error = "Cannot determine tracked branch"
        ws.vcs_last_error_at = now_utc()
        return

    if decisions is not None:
        decisions.branch(ws.id, conn, f"{owner}/{repo}", branch)

    fetch_paths: list[str] | None = None
    if paths_unions is not None:
        fetch_paths = paths_unions.get((conn.id, owner, repo))

    try:
        # 1. Check tracked branch for new commits → real runs
        # Keyword-only past `branch`: the tail of both signatures is
        # (cache, meta, fetch_paths), and passing them positionally silently
        # transposed `fetch_paths` into `meta` — every poll then died on
        # `'list' object has no attribute 'get_or_fetch'`. Keep these named.
        await _poll_workspace_branch(
            db, ws, conn, owner, repo, branch, cache=cache, meta=meta, fetch_paths=fetch_paths
        )

        # 2. Check open PRs/MRs targeting the tracked branch → speculative plans
        await _poll_workspace_prs(
            db,
            ws,
            conn,
            owner,
            repo,
            branch,
            cache=cache,
            meta=meta,
            fetch_paths=fetch_paths,
            decisions=decisions,
        )

        # Success: update last-polled timestamp and clear any previous error
        ws.vcs_last_polled_at = now_utc()
        ws.vcs_last_error = None
        ws.vcs_last_error_at = None
    except Exception as e:
        logger.error(
            "Error polling workspace VCS",
            workspace=ws.name,
            error=str(e),
            exc_info=e,
        )
        ws.vcs_last_error = describe_vcs_error(e)[:500]
        ws.vcs_last_error_at = now_utc()


# Bound the number of workspaces polled in parallel per cycle. Each workspace
# makes a handful of GitHub/GitLab API calls (branch SHA, list PRs, changed-files
# per PR); we cap concurrency so one cycle can't exhaust the provider's API
# rate limit or saturate the event loop with outstanding HTTP connections.
# Most deployments have <10 VCS workspaces per repo, so 10 covers the common
# case without bursting.
_MAX_PARALLEL_WORKSPACE_POLLS = 10


@vcs_rate_limit.attributed("workspace-poll")
async def _poll_workspace_owned(
    ws_id: uuid.UUID,
    semaphore: asyncio.Semaphore,
    cache: VCSArchiveCache | None = None,
    meta: VCSMetadataCache | None = None,
    paths_unions: "PathsUnionMap | None" = None,
    *,
    decisions: PRDecisions | None = None,
) -> None:
    """Poll a single workspace in its own DB session, bounded by a semaphore.

    Each parallel poll needs its own session — AsyncSession is not safe to
    share across concurrent coroutines. Errors are caught and logged here
    so one workspace's failure doesn't sink the whole cycle.

    `cache` is shared across all workspaces in this cycle so concurrent polls
    of the same (conn, sha, paths) coalesce on a single fetch.

    `paths_unions` is the per-`(conn, owner, repo)` union of every
    workspace's `working_directory ∪ trigger_prefixes` for this cycle.
    Used to narrow the partial-clone fetch.
    """
    async with semaphore, get_db_session() as db:
        ws = await db.get(Workspace, ws_id)
        if ws is None:
            return
        try:
            await _poll_workspace(
                db, ws, cache=cache, paths_unions=paths_unions, meta=meta, decisions=decisions
            )
            await db.commit()
        except Exception as e:
            logger.error(
                "Error polling workspace",
                workspace=ws.name,
                error=str(e),
                exc_info=e,
            )
            try:
                await db.rollback()
            except Exception:
                pass
            # The rollback just discarded whatever `_poll_workspace` recorded
            # about this failure — including the error it may already have set
            # on the workspace. That is why a stalled workspace could report
            # `vcs-last-error: null` (#1089). Re-record it in its own
            # transaction so the failure is never invisible.
            await _record_poll_failure(ws_id, describe_vcs_error(e))


async def _release_commit_claim(ws_id: uuid.UUID, claimed_sha: str, previous_sha: str) -> None:
    """Roll the poll cursor back after failing to create a commit's run (#1099).

    `_poll_workspace_branch` advances `vcs_last_commit_sha` *before* fetching the
    archive and creating the run, so that a concurrent poll cycle cannot produce a
    duplicate run for the same commit (#217). That ordering is deliberate, but it
    leaves a window: once the claim is committed, a failure before the run exists
    would leave the cursor reading "handled" with nothing to show for it, and the
    next cycle — seeing HEAD unchanged — would skip the commit *permanently*
    rather than retrying it. The window contains a network archive download, which
    is the first thing to fail when an installation exhausts its rate limit.

    Releasing the claim re-arms the next cycle. Two guards make it incapable of
    doing harm:

    * a compare-and-set on the claimed sha, so a newer poll that has already moved
      the cursor on is never rewound;
    * a check that no run exists for this commit, so a failure *after* the run was
      created cannot produce a duplicate on the next cycle.

    Best-effort, and in a fresh session: the session that failed is unusable, and
    if the database itself is the problem there is nothing to be done. A hard
    process death between the claim and this handler remains uncovered — nothing
    in-process can compensate for that; it needs a separate claim column with
    timeout-based re-drive, which #1099 records as the follow-up.
    """
    try:
        async with get_db_session() as db:
            existing = await db.execute(
                select(Run.id)
                .where(
                    Run.workspace_id == ws_id,
                    Run.vcs_commit_sha == claimed_sha,
                    # A speculative PR run can share the sha; only a branch run
                    # means this commit was genuinely handled.
                    Run.vcs_pull_request_number.is_(None),
                )
                .limit(1)
            )
            if existing.scalar_one_or_none() is not None:
                return

            # Load the row FIRST so the session holds it at `claimed_sha`, then
            # compare-and-swap, then assign on the ORM object. Exactly the shape
            # the forward claim uses, and for the same two reasons:
            #
            #  - the CAS has to be a Core statement, because that is the
            #    concurrency control (it must not revert a claim another replica
            #    has since re-advanced);
            #  - the ORM assignment after it is what puts the workspace in
            #    `session.dirty`, and that is the ONLY thing that makes the
            #    replication outbox emit an event. A bulk statement on its own
            #    reverted the SHA here and told the standby nothing, so a
            #    promoted node kept the advanced SHA and skipped the commit for
            #    good. Do not remove the assignment as redundant — it is not.
            #
            # A row lock would be the obvious alternative and does not work:
            # Workspace eager-loads relationships, and Postgres rejects
            # FOR UPDATE against the nullable side of an outer join.
            ws_row = (
                await db.execute(select(Workspace).where(Workspace.id == ws_id))
            ).scalar_one_or_none()
            if ws_row is None or ws_row.vcs_last_commit_sha != claimed_sha:
                return
            reverted = await db.execute(
                update(Workspace)
                .where(Workspace.id == ws_id)
                .where(Workspace.vcs_last_commit_sha == claimed_sha)
                .values(vcs_last_commit_sha=previous_sha)
                .returning(Workspace.id)
            )
            if reverted.scalar_one_or_none() is None:
                return
            ws_row.vcs_last_commit_sha = previous_sha
            await db.commit()
            logger.info(
                "Released VCS commit claim after run creation failed",
                workspace_id=str(ws_id),
                sha=claimed_sha[:8],
            )
    except Exception:
        logger.warning(
            "Failed to release VCS commit claim; this commit may be skipped",
            workspace_id=str(ws_id),
            sha=claimed_sha[:8],
            exc_info=True,
        )


async def _record_poll_failure(ws_id: uuid.UUID, message: str) -> None:
    """Persist a poll failure in a fresh transaction (#1089).

    Deliberately a targeted UPDATE rather than a re-read + ORM write: the
    session that failed is unusable, and this must not depend on any of the
    state that was just rolled back. Best-effort by necessity — if the database
    itself is what is failing there is nowhere to record anything — but it
    closes the common case where the poll failed for a VCS reason and the
    commit or a later statement took the error record down with it.
    """
    try:
        async with get_db_session() as db:
            await db.execute(
                update(Workspace)
                .where(Workspace.id == ws_id)
                .values(
                    vcs_last_error=message[:500],
                    vcs_last_error_at=now_utc(),
                    vcs_last_attempted_at=now_utc(),
                )
            )
            await db.commit()
    except Exception:
        logger.warning("Could not persist VCS poll failure", workspace_id=str(ws_id))


def _log_cycle_failures(results: list, workspace_ids: list) -> None:
    """Surface anything `asyncio.gather(return_exceptions=True)` swallowed.

    `_poll_workspace_owned` already records per-workspace VCS failures on the
    workspace itself, so anything escaping it is a defect in the poller — a
    wiring or signature error, not a provider problem. Dropping those means VCS
    change detection can stop dead while the cycle still reports success and
    nothing anywhere says so. That is the worst failure mode this component has:
    silence indistinguishable from "no changes".

    Caught for real while building #1096, where a stale call signature made
    every poll raise TypeError and zero workspaces were polled, with no error
    surfaced anywhere.
    """
    failures = [r for r in results if isinstance(r, BaseException)]
    if not failures:
        return
    logger.error(
        "VCS poll cycle had workspace polls fail outright",
        failed=len(failures),
        total=len(workspace_ids),
        # One representative — they are usually all the same defect.
        error=f"{type(failures[0]).__name__}: {failures[0]}",
    )
    if len(failures) == len(workspace_ids) and workspace_ids:
        logger.error(
            "VCS poll cycle polled NO workspaces successfully — change detection is down",
            total=len(workspace_ids),
        )


async def _select_workspace_ids(
    db: AsyncSession,
    repo: str | None = None,
    provider: str | None = None,
) -> list[uuid.UUID]:
    """Fetch IDs of VCS-enabled workspaces, optionally filtered to one repo.

    The ``repo`` + ``provider`` filter is used by webhook-triggered
    immediate polls to avoid re-polling every workspace when only one
    repo on one provider had a push. ``repo`` is the ``owner/repo``
    form emitted by GitHub's ``repository.full_name`` (or GitLab's
    ``project.path_with_namespace``). ``provider`` narrows to
    ``"github"`` / ``"gitlab"`` — a GitHub webhook must not match a
    GitLab workspace whose URL happens to contain the same owner/repo
    slug (and vice-versa), because the two providers' parsers accept
    each other's URL shapes.

    We avoid fuzzy SQL matching on ``vcs_repo_url`` (which would risk
    wildcard-escape hazards and cross-org suffix collisions). Instead
    we load the VCS-enabled workspaces joined with their connection
    provider, parse each URL with its OWN provider's parser, and exact-
    match. Workspaces with VCS enabled typically number in the dozens
    to low hundreds — Python-side filtering is negligible and exact
    by construction.
    """
    stmt = (
        select(Workspace.id, Workspace.vcs_repo_url, VCSConnection.provider)
        .join(VCSConnection, Workspace.vcs_connection_id == VCSConnection.id)
        .where(
            Workspace.vcs_repo_url != "",
            Workspace.vcs_connection_id.isnot(None),
        )
    )
    if provider:
        stmt = stmt.where(VCSConnection.provider == provider)
    result = await db.execute(stmt)
    rows = list(result.all())
    if not repo:
        return [row[0] for row in rows]

    # Parse each workspace's URL with its OWN provider's parser. This is
    # the correctness guard: github's parser will happily tokenise a
    # gitlab.com URL as (owner, repo) — but we only want to consider
    # workspaces whose connection provider matches the webhook source.
    matched: list[uuid.UUID] = []
    target = repo  # already in "owner/repo" form
    for ws_id, url, ws_provider in rows:
        if ws_provider not in _KNOWN_VCS_PROVIDERS:
            # A provider column we don't know how to parse. Skip rather
            # than silently misparse with the github parser — whoever
            # adds a new provider needs to extend this dispatch.
            logger.warning(
                "Unknown VCS provider on workspace, skipping immediate-poll filter",
                workspace_id=str(ws_id),
                provider=ws_provider,
            )
            continue
        parse = (
            gitlab_service.parse_repo_url
            if ws_provider == "gitlab"
            else github_service.parse_repo_url
        )
        parsed = parse(url)
        if parsed is None:
            continue
        owner, repo_name = parsed
        if normalise_repo(f"{owner}/{repo_name}") == normalise_repo(target):
            matched.append(ws_id)
    return matched


PathsUnionMap = dict[tuple[uuid.UUID, str, str], list[str]]


async def _compute_paths_unions(db: AsyncSession, workspace_ids: list[uuid.UUID]) -> PathsUnionMap:
    """Union each workspace's own fetch scope per (connection_id, owner, repo).

    Returned map is keyed by (connection_id, owner, repo); the value is
    the sorted, deduplicated, prefix-collapsed path list. An empty list
    means "fetch the whole repo" (some workspace under that key has no
    narrowing configured).

    **What one workspace needs is `git_fetch.workspace_fetch_paths`, not this
    function.** This only unions, and deliberately holds no opinion about which
    columns make up a scope -- that lived here and in `vcs_config_service`
    independently until #2117, when both turned out to be missing the Ansible
    config root and a configure-capable workspace in a monorepo built a
    configuration tarball with no playbook in it.

    This drives the partial-clone fetch in `git_fetch.py`. Path narrowing
    only applies when EVERY workspace under the same (conn, owner, repo)
    is itself narrowed. If any one workspace wants the whole repo, we fetch
    the whole repo for that cache entry — otherwise that workspace's
    plan/apply would miss files outside its declared paths.
    """
    if not workspace_ids:
        return {}
    stmt = (
        select(
            Workspace.id,
            Workspace.vcs_connection_id,
            Workspace.vcs_repo_url,
            Workspace.working_directory,
            Workspace.trigger_prefixes,
            # The Ansible config root is part of the fetch scope when the
            # workspace has a configure operation (#2117). Selected here so the
            # shared rule can be asked; this function does not interpret them.
            Workspace.configure_enabled,
            Workspace.config_directory,
            VCSConnection.provider,
        )
        .join(VCSConnection, Workspace.vcs_connection_id == VCSConnection.id)
        .where(Workspace.id.in_(workspace_ids))
    )
    rows = (await db.execute(stmt)).all()

    # Per-key accumulator. None as the value means "whole repo wanted by
    # at least one workspace under this key" — we collapse to [] at the end.
    accum: dict[tuple[uuid.UUID, str, str], set[str] | None] = {}
    for _ws_id, conn_id, repo_url, wd, tp, cfg_enabled, cfg_dir, provider in rows:
        if conn_id is None or not repo_url:
            continue
        if provider not in _KNOWN_VCS_PROVIDERS:
            continue
        parse = (
            gitlab_service.parse_repo_url if provider == "gitlab" else github_service.parse_repo_url
        )
        parsed = parse(repo_url)
        if parsed is None:
            continue
        owner, repo_name = parsed
        key = (conn_id, owner, repo_name)

        ws_paths = git_fetch.workspace_fetch_paths(
            working_directory=wd,
            trigger_prefixes=tp,
            configure_enabled=cfg_enabled,
            config_directory=cfg_dir,
        )

        if not ws_paths:
            # Workspace wants the whole repo → poison the union for this key.
            # Trade-off: any other workspace under the same (conn, owner, repo)
            # could in principle have narrowed independently, but they'd then
            # need their own cache entry — losing the cross-workspace fetch
            # coalescing this map exists to provide. Correctness wins: we
            # fetch the union (= whole repo) once and serve all of them.
            accum[key] = None
            continue
        existing = accum.get(key, set())
        if existing is None:
            continue  # already poisoned
        existing.update(ws_paths)
        accum[key] = existing

    out: PathsUnionMap = {}
    for key, val in accum.items():
        if val is None:
            out[key] = []  # whole-repo sentinel
        else:
            # `normalize_paths` rather than a local copy of it: this used to
            # re-implement the collapse "so the map values are already canonical
            # for logging", which is a true reason for canonicalising and no
            # reason at all for a second implementation of how.
            out[key] = git_fetch.normalize_paths(val)
    return out


async def _poll_autodiscovery_for_connection(
    db: AsyncSession,
    conn: VCSConnection,
    rules: list[AutodiscoveryRule],
    *,
    meta: VCSMetadataCache | None,
) -> int:
    """Scan open PRs for one connection's rules and auto-create workspaces.

    Returns the number of workspaces created. Per-connection scoping
    means a single bad connection (auth issue, GitHub rate limit) does
    not block other connections in the same cycle.
    """
    # Group rules by (repo_url, branch) so we don't re-fetch the same
    # PR list once per rule.
    by_repo_branch: dict[tuple[str, str], list[AutodiscoveryRule]] = {}
    for rule in rules:
        by_repo_branch.setdefault((rule.repo_url, rule.branch or ""), []).append(rule)

    created_count = 0
    for (repo_url, branch), group in by_repo_branch.items():
        owner_repo = _parse_repo_url(conn, repo_url)
        if owner_repo is None:
            logger.warning(
                "Autodiscovery: cannot parse repo URL",
                connection_id=str(conn.id),
                repo_url=repo_url,
            )
            continue
        owner, repo = owner_repo

        # Resolve the default branch if the rule didn't pin one.
        target_branch = branch
        if not target_branch:
            try:
                target_branch = await _get_default_branch(conn, owner, repo, meta=meta) or "main"
            except Exception:
                logger.warning(
                    "Autodiscovery: failed to resolve default branch — skipping",
                    connection_id=str(conn.id),
                    repo_url=repo_url,
                    exc_info=True,
                )
                continue

        # Resolve the tracked-branch HEAD once. New workspaces are
        # seeded with this so their first branch poll baselines instead
        # of firing a premature plan+apply for a directory that only
        # exists on the (still-open) PR branch (#313). None on failure —
        # falls back to the prior NULL-seed behaviour.
        baseline_sha = await _get_branch_sha(conn, owner, repo, target_branch, meta=meta)

        # Pull open PRs and the default-branch tip — both are sources of
        # discoverable changed files.
        try:
            prs = await _list_open_prs(conn, owner, repo, target_branch, meta=meta)
        except Exception:
            logger.warning(
                "Autodiscovery: failed to list PRs — skipping",
                connection_id=str(conn.id),
                repo_url=repo_url,
                branch=target_branch,
                exc_info=True,
            )
            continue

        for pr in prs:
            try:
                changed = await _get_changed_files(conn, owner, repo, target_branch, pr.head_sha)
            except Exception:
                logger.warning(
                    "Autodiscovery: failed to get changed files for PR — skipping",
                    connection_id=str(conn.id),
                    repo_url=repo_url,
                    pr_number=pr.number,
                    exc_info=True,
                )
                continue
            # #314: status-bearing diff drives both rename suppression
            # (don't speculatively create a workspace for a rename
            # target) and the visibility reconcile below. Best-effort —
            # None (truncated/failed) just means no suppression.
            try:
                fc = await _get_pr_file_changes(conn, owner, repo, target_branch, pr.head_sha)
            except Exception:
                fc = None
            try:
                suppress = await autodiscovery_lifecycle_service.rename_target_dirs_to_suppress(
                    db, group, fc
                )
            except Exception:
                suppress = set()

            new_workspaces = await autodiscover_for_paths(
                db,
                group,
                changed,
                baseline_sha=baseline_sha,
                pr_number=pr.number,
                skip_roots=suppress,
            )
            created_count += len(new_workspaces)

            # #314 lifecycle (visibility only on open PRs — speculative
            # destroy plan + comment for deletes/renames). Best-effort:
            # never break the poll cycle.
            try:
                for rule in group:
                    await autodiscovery_lifecycle_service.reconcile_open_pr(
                        db, rule, conn, owner, repo, pr.number, pr.head_sha, fc
                    )
            except Exception:
                logger.warning(
                    "Autodiscovery lifecycle: open-PR reconcile failed",
                    connection_id=str(conn.id),
                    pr_number=pr.number,
                    exc_info=True,
                )

        # #314 orphan reconcile: autodiscovered workspaces whose origin
        # PR is no longer open AND whose directory is gone from the
        # tracked branch (zero-state → archived; has-state → flagged).
        # Best-effort; never break the poll cycle.
        try:
            open_pr_numbers = {pr.number for pr in prs}
            for rule in group:
                await autodiscovery_lifecycle_service.reconcile_orphans(
                    db, rule, conn, owner, repo, target_branch, open_pr_numbers
                )
        except Exception:
            logger.warning(
                "Autodiscovery lifecycle: orphan reconcile failed",
                connection_id=str(conn.id),
                repo_url=repo_url,
                exc_info=True,
            )

        # Initial-scan path (#309): rules with `first_scan_at IS NULL`
        # have never been backfilled, so this poll cycle does a one-time
        # full-tree walk of the target branch and feeds every file path
        # to the matcher. After a successful walk, stamp `first_scan_at`
        # so we don't repeat the walk every cycle.
        #
        # Failures (`None` return) leave `first_scan_at` untouched so
        # the next cycle retries. The change-driven walk above keeps
        # working in the meantime — initial-scan failure doesn't block
        # ongoing autodiscovery, it just delays the backfill.
        unscanned = [r for r in group if r.first_scan_at is None]
        if unscanned:
            try:
                all_files = await _list_repo_tree(conn, owner, repo, target_branch)
            except Exception:
                logger.warning(
                    "Autodiscovery: initial-scan tree fetch failed — will retry next cycle",
                    connection_id=str(conn.id),
                    repo_url=repo_url,
                    ref=target_branch,
                    exc_info=True,
                )
                all_files = None
            if all_files is not None:
                new_workspaces = await autodiscover_for_paths(
                    db, unscanned, all_files, baseline_sha=baseline_sha
                )
                created_count += len(new_workspaces)
                scanned_at = now_utc()
                for rule in unscanned:
                    rule.first_scan_at = scanned_at
                await db.commit()
                logger.info(
                    "Autodiscovery: initial scan complete",
                    connection_id=str(conn.id),
                    repo_url=repo_url,
                    ref=target_branch,
                    rules_scanned=len(unscanned),
                    workspaces_created=len(new_workspaces),
                    files_walked=len(all_files),
                )

    return created_count


async def _poll_autodiscovery(
    *,
    meta: VCSMetadataCache | None,
    owner_repo: tuple[str, str] | None = None,
    provider: str | None = None,
) -> int:
    """Run autodiscovery across every VCS connection that has at least
    one enabled rule.

    Auto-created workspaces are picked up by the *next* poll cycle's
    workspace scan, which queues their first speculative run via the
    existing PR/branch logic. We don't queue runs from here directly —
    keeps the autodiscovery pass narrow (just creates workspaces) and
    leaves run-creation to the existing well-tested code path.

    `owner_repo` + `provider` filter rules to a single repo — used by
    the webhook-triggered immediate poll so we don't fan out to every
    connection on every webhook.
    """
    async with get_db_session() as db:
        # Eager-load the connection so the per-rule code path doesn't
        # need a second round-trip per connection.
        result = await db.execute(
            select(AutodiscoveryRule)
            .where(AutodiscoveryRule.enabled.is_(True))
            .order_by(AutodiscoveryRule.vcs_connection_id, AutodiscoveryRule.id)
        )
        rules = list(result.scalars().all())

        # Webhook fast-path: keep only rules whose repo matches the
        # webhook source. We do the filter Python-side because the
        # repo URL form (https vs git@) and trailing-slash semantics
        # differ across providers.
        if owner_repo is not None:
            owner, repo = owner_repo
            match_pairs: set[tuple[str, str]] = {(owner, repo), (owner.lower(), repo.lower())}
            filtered: list[AutodiscoveryRule] = []
            for rule in rules:
                conn = rule.vcs_connection
                if provider is not None and conn is not None and conn.provider != provider:
                    continue
                if conn is None:
                    continue
                parsed = _parse_repo_url(conn, rule.repo_url)
                if parsed is None:
                    continue
                if parsed in match_pairs or (parsed[0].lower(), parsed[1].lower()) in match_pairs:
                    filtered.append(rule)
            rules = filtered
        if not rules:
            return 0

        # Group rules by connection so we open one VCSConnection load per
        # connection rather than per rule.
        by_conn: dict[uuid.UUID, list[AutodiscoveryRule]] = {}
        for rule in rules:
            by_conn.setdefault(rule.vcs_connection_id, []).append(rule)

        total_created = 0
        for conn_id, conn_rules in by_conn.items():
            conn = await db.get(VCSConnection, conn_id)
            if conn is None or conn.status != "active":
                continue
            try:
                created = await _poll_autodiscovery_for_connection(db, conn, conn_rules, meta=meta)
                total_created += created
            except Exception:
                # Per-connection isolation: log and continue.
                logger.warning(
                    "Autodiscovery: connection scan failed",
                    connection_id=str(conn_id),
                    exc_info=True,
                )

        if total_created:
            logger.info(
                "Autodiscovery created workspaces this cycle",
                count=total_created,
            )
        return total_created


async def _register_candidates(
    db: AsyncSession,
    workspace_ids: list[uuid.UUID],
    decisions: PRDecisions,
    entry: str = "cycle",
) -> bool:
    """Register every selected workspace as a candidate before any is polled.

    A workspace that fails before its own poll starts (pool timeout, a failed
    load) must still be counted, or a PR touching only it reads as touching
    nothing. A workspace on an inactive connection stays a candidate, so a PR
    waits for it until the connection is back; one with an unparseable URL
    belongs to no repository and cannot be. False means registration failed.
    """
    try:
        rows = (
            await db.execute(
                select(
                    Workspace.id,
                    Workspace.name,
                    Workspace.vcs_workflow,
                    Workspace.vcs_repo_url,
                    VCSConnection,
                )
                .join(VCSConnection, Workspace.vcs_connection_id == VCSConnection.id)
                .where(Workspace.id.in_(workspace_ids))
            )
        ).all()
        for ws_id, name, workflow, url, conn in rows:
            parsed = _parse_repo_url(conn, url or "")
            if parsed is None:
                continue
            ws = SimpleNamespace(id=ws_id, name=name, vcs_workflow=workflow)
            decisions.polled(ws, conn, f"{parsed[0]}/{parsed[1]}")
    except Exception as e:
        VCS_CANDIDATE_REGISTRATION_FAILURES.labels(entry=entry).inc()
        logger.warning(
            "Could not register PR candidates; stored PR records read pending until a cycle succeeds",
            entry=entry,
            error=repr(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        return False
    return True


async def _warn_name_collisions(db: AsyncSession) -> None:
    """Once per periodic cycle: workspaces named like an aggregate status (their own is skipped)."""
    try:
        names = vcs_status_names.colliding_workspace_names()
        if not names:
            return
        found = (
            (await db.execute(select(Workspace.name).where(Workspace.name.in_(names))))
            .scalars()
            .all()
        )
        if found:
            logger.warning(
                "Workspaces are named like an aggregate commit status, so their own "
                "terrapod/<workspace> status is never posted: rename them or the aggregate",
                workspaces=sorted(found),
            )
    except Exception as e:
        logger.debug("Could not check workspace names against the aggregate names", error=repr(e))


async def _report_disabled_candidates(decisions: PRDecisions, registered: bool) -> None:
    """Once per periodic cycle: how many workspaces hold their repository's checks pending."""
    if not registered:
        return
    count = len(decisions.disabled_candidates())
    await record_disabled_count(count)
    if count:
        logger.warning(
            "Workspaces on a disabled VCS connection are holding their repositories' PR checks "
            "pending: re-enable the connection, or repoint or remove the workspaces",
            workspaces=count,
        )


async def _still_in_scope(ids: set[uuid.UUID], scope: str) -> set[uuid.UUID]:
    """Which of these workspaces still exist and still belong to `scope`."""
    async with get_db_session() as db:
        rows = (
            await db.execute(
                select(Workspace.id, Workspace.vcs_repo_url, VCSConnection)
                .join(VCSConnection, Workspace.vcs_connection_id == VCSConnection.id)
                .where(Workspace.id.in_(ids))
            )
        ).all()
    found: set[uuid.UUID] = set()
    for ws_id, url, conn in rows:
        parsed = _parse_repo_url(conn, url or "")
        if parsed is not None and repo_scope(conn, f"{parsed[0]}/{parsed[1]}") == scope:
            found.add(ws_id)
    return found


async def _store_pr_decisions(decisions: PRDecisions) -> None:
    try:
        stored = await store_pr_evaluations(decisions, member_check=_still_in_scope)
        await vcs_aggregate_post.publish_pass(decisions, stored)
    except Exception:
        logger.warning("Could not store or post the PR evaluations", exc_info=True)


async def poll_cycle() -> None:
    """Execute one poll cycle: check all VCS-enabled workspaces in parallel.

    Called by the distributed scheduler as a periodic task. Only one
    replica runs this per interval across the entire deployment.
    """
    start = time_mod.monotonic()

    # One metadata cache for the whole cycle (#1096, #1329). Branch-SHA and
    # open-PR lookups are identical for every workspace on the same repo+branch,
    # and the autodiscovery pass below asks for the same metadata again; without
    # this, each caller re-asked and a modest estate exhausted the provider's
    # hourly quota. Built here, before autodiscovery, so both passes share one
    # set of answers. Per-cycle by design — holding results across cycles would
    # stop the poller noticing new commits.
    meta = VCSMetadataCache()

    # Autodiscovery first — any newly-created workspaces will be
    # picked up by the workspace scan below (or, if their query
    # snapshot already ran, by the next cycle).
    try:
        with vcs_rate_limit.vcs_source("autodiscovery"):
            await _poll_autodiscovery(meta=meta)
    except Exception:
        logger.warning("Autodiscovery pass failed", exc_info=True)

    async with get_db_session() as db:
        workspace_ids = await _select_workspace_ids(db)
        paths_unions = await _compute_paths_unions(db, workspace_ids)
        enabled = aggregate_statuses_enabled()
        decisions = PRDecisions() if enabled else None
        registered = False
        if decisions is not None:
            registered = await _register_candidates(db, workspace_ids, decisions, "cycle")
            await _report_disabled_candidates(decisions, registered)
            if registered:
                await _warn_name_collisions(db)

    if not workspace_ids:
        VCS_POLL_DURATION.labels(provider="all").observe(time_mod.monotonic() - start)
        return

    logger.debug(
        "VCS poll cycle",
        workspace_count=len(workspace_ids),
        union_groups=len(paths_unions),
    )

    # One cache instance per cycle — coalesces concurrent (conn, sha, paths)
    # fetches across all workspace polls in this cycle.
    cache = VCSArchiveCache()
    semaphore = asyncio.Semaphore(_MAX_PARALLEL_WORKSPACE_POLLS)
    results = await asyncio.gather(
        *[
            _poll_workspace_owned(
                wid,
                semaphore,
                cache=cache,
                meta=meta,
                paths_unions=paths_unions,
                decisions=decisions,
            )
            for wid in workspace_ids
        ],
        return_exceptions=True,
    )
    _log_cycle_failures(results, workspace_ids)
    if decisions is None:
        pass
    elif registered:
        await _store_pr_decisions(decisions)
        await clear_unverified()
    else:
        await mark_unverified()

    VCS_POLL_DURATION.labels(provider="all").observe(time_mod.monotonic() - start)


async def handle_immediate_poll(payload: dict) -> None:
    """Handle a webhook-triggered immediate poll for a specific repo.

    Called by the distributed scheduler's trigger consumer. The payload
    contains ``{"repo": "owner/repo", "provider": "github"}`` from the
    webhook handler (older payloads without ``provider`` are treated as
    GitHub for back-compat, since that's the only webhook shipped before
    this field was added). We poll only the workspaces whose connection
    matches the webhook source.
    """
    start = time_mod.monotonic()
    repo = payload.get("repo", "")
    # Back-compat: pre-PR enqueues didn't carry "provider". At the time,
    # github was the only webhook receiver, so defaulting there matches
    # historical behaviour for any in-flight triggers.
    provider = payload.get("provider", "github")
    logger.info("Immediate poll triggered by webhook", repo=repo, provider=provider)

    # Run autodiscovery scoped to this repo first so any newly-created
    # workspaces get picked up by the workspace scan that follows. The
    # repo string in the webhook payload is "owner/repo" — split for
    # the autodiscovery filter.
    # One metadata cache for the whole cycle (#1096, #1329). Branch-SHA and
    # open-PR lookups are identical for every workspace on the same repo+branch,
    # and the autodiscovery pass below asks for the same metadata again; without
    # this, each caller re-asked and a modest estate exhausted the provider's
    # hourly quota. Built here, before autodiscovery, so both passes share one
    # set of answers. Per-cycle by design — holding results across cycles would
    # stop the poller noticing new commits.
    meta = VCSMetadataCache()

    if repo and "/" in repo:
        owner, repo_name = repo.split("/", 1)
        try:
            with vcs_rate_limit.vcs_source("autodiscovery"):
                await _poll_autodiscovery(
                    meta=meta, owner_repo=(owner, repo_name), provider=provider
                )
        except Exception:
            logger.warning(
                "Autodiscovery: webhook-triggered scan failed",
                repo=repo,
                exc_info=True,
            )

    async with get_db_session() as db:
        workspace_ids = await _select_workspace_ids(
            db,
            repo=repo or None,
            provider=provider,
        )
        paths_unions = await _compute_paths_unions(db, workspace_ids)
        decisions = PRDecisions() if aggregate_statuses_enabled() else None
        registered = False
        if decisions is not None:
            registered = await _register_candidates(db, workspace_ids, decisions, "webhook")

    if not workspace_ids:
        logger.info("Immediate poll: no workspaces match repo", repo=repo)
        VCS_POLL_DURATION.labels(provider="all").observe(time_mod.monotonic() - start)
        return

    logger.info(
        "Immediate poll: polling matching workspaces",
        repo=repo,
        workspace_count=len(workspace_ids),
    )

    # Webhook-triggered polls also share one cache instance — same coalescing
    # benefit when multiple workspaces map to the same repo.
    cache = VCSArchiveCache()
    semaphore = asyncio.Semaphore(_MAX_PARALLEL_WORKSPACE_POLLS)
    results = await asyncio.gather(
        *[
            _poll_workspace_owned(
                wid,
                semaphore,
                cache=cache,
                meta=meta,
                paths_unions=paths_unions,
                decisions=decisions,
            )
            for wid in workspace_ids
        ],
        return_exceptions=True,
    )
    _log_cycle_failures(results, workspace_ids)
    if decisions is None:
        pass
    elif registered:
        await _store_pr_decisions(decisions)
    else:
        await mark_unverified()

    VCS_POLL_DURATION.labels(provider="all").observe(time_mod.monotonic() - start)
