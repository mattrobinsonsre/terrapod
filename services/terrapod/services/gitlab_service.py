"""GitLab VCS provider implementation.

Authenticates via Project/Group Access Token (stored on the VCSConnection).
Supports GitLab.com and self-hosted GitLab instances.
"""

import asyncio
import hmac
from urllib.parse import quote as url_quote

import httpx

from terrapod.config import settings
from terrapod.db.models import VCSConnection
from terrapod.logging_config import get_logger
from terrapod.services import vcs_rate_limit
from terrapod.services.vcs_provider import (
    MergeabilityStatus,
    OpenPullRequests,
    PRComment,
    PRMergeResult,
    PullRequest,
    RepositoryListing,
    RepositoryRef,
    VCSAccount,
    parse_timestamp,
)

logger = get_logger(__name__)

DEFAULT_GITLAB_URL = "https://gitlab.com"


def validate_webhook_token(token_header: str, secret: str | None = None) -> bool:
    """Validate a GitLab webhook ``X-Gitlab-Token`` header.

    Unlike GitHub, GitLab does not HMAC-sign the request body — it sends the
    configured secret verbatim in the ``X-Gitlab-Token`` header. We compare it
    against the effective secret (the per-connection ``webhook_secret`` when the
    connection sets one, otherwise the global ``vcs.gitlab.webhook_secret``)
    with a timing-safe comparison. Returns False if no secret is available.
    """
    effective = secret if secret else settings.vcs.gitlab.webhook_secret
    if not effective:
        return False
    return hmac.compare_digest(token_header.encode(), effective.encode())


# Retry tuning — mirrors `github_service._github_request` so VCS-side
# resilience is symmetric across providers. Before #360 GitLab was a
# single-shot httpx.post().raise_for_status(): one transient 5xx, 429,
# or DNS blip silently dropped commit-status updates and PR-check
# completion in the UI never landed.
_MAX_RETRY_WAIT_SECONDS = 60.0
_DEFAULT_BACKOFF_SECONDS = 5.0
_MAX_RETRIES = 3
# POST/PUT/PATCH/DELETE are retried on 5xx only when the caller asserts
# idempotency (e.g. commit-status updates are last-write-wins on a
# (sha, name) tuple). All methods retry on 429 / Retry-After-bearing
# 5xx since those are pre-execution rejections with no server-side
# effect to dedupe.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _parse_retry_after(resp: httpx.Response) -> float:
    """Compute the delay GitLab is asking us to honour before retrying.

    GitLab sets `Retry-After` on 429 (rate-limit) responses; older
    self-hosted versions occasionally set it on 503 during maintenance.
    Accepts both delta-seconds and HTTP-date forms; falls back to a
    fixed backoff. Clamped to ``_MAX_RETRY_WAIT_SECONDS``.
    """
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), _MAX_RETRY_WAIT_SECONDS))
        except ValueError:
            # HTTP-date form — rare; fall through.
            pass
    return _DEFAULT_BACKOFF_SECONDS


def _should_retry(resp: httpx.Response, method: str, retry_5xx: bool) -> bool:
    """Same shape as `github_service._should_retry` for cross-provider parity."""
    if resp.status_code == 429:
        return True
    if 500 <= resp.status_code < 600:
        return retry_5xx or method.upper() in _IDEMPOTENT_METHODS
    return False


async def _gitlab_request(
    method: str,
    url: str,
    conn: VCSConnection,
    *,
    follow_redirects: bool = False,
    retry_5xx: bool = False,
    timeout: float | httpx.Timeout | None = None,
    **kwargs: object,
) -> httpx.Response:
    """Authenticated GitLab API request with retry on 429 / 5xx / transport.

    Mirrors `github_service._github_request`. Auth headers are added
    automatically; the response is NOT raise-for-statused so callers can
    inspect 404s (etc.) without exception handling.
    """
    headers: dict[str, str] = dict(kwargs.pop("headers", {}) or {})  # type: ignore[arg-type]
    headers.setdefault("PRIVATE-TOKEN", _token(conn))

    client_kwargs: dict[str, object] = {"follow_redirects": follow_redirects}
    if timeout is not None:
        client_kwargs["timeout"] = timeout

    async with httpx.AsyncClient(**client_kwargs) as client:  # type: ignore[arg-type]
        resp: httpx.Response | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.request(method, url, headers=headers, **kwargs)  # type: ignore[arg-type]
            except httpx.TransportError as e:
                # Transport error — the request never landed, safe to
                # replay on any method.
                if attempt >= _MAX_RETRIES:
                    logger.warning(
                        "GitLab transport error, retries exhausted",
                        method=method,
                        url=url,
                        error=str(e),
                    )
                    raise
                backoff = min(_DEFAULT_BACKOFF_SECONDS * (2**attempt), _MAX_RETRY_WAIT_SECONDS)
                logger.warning(
                    "GitLab transport error, retrying",
                    method=method,
                    url=url,
                    attempt=attempt + 1,
                    backoff_seconds=backoff,
                )
                await asyncio.sleep(backoff)
                continue

            # Before the retry decision, so a 429 from an exhausted budget is
            # itself an observation — that response carries the headers that
            # say so. GitLab meters per throttle (`RateLimit-Name`) over a
            # short window, unlike GitHub's hourly quota; `parse_headers`
            # reads the window off the headers rather than assuming one.
            await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))

            if not _should_retry(resp, method, retry_5xx) or attempt >= _MAX_RETRIES:
                return resp

            wait = (
                _parse_retry_after(resp)
                if resp.status_code == 429
                else (min(_DEFAULT_BACKOFF_SECONDS * (2**attempt), _MAX_RETRY_WAIT_SECONDS))
            )
            logger.warning(
                "GitLab response retryable, backing off",
                method=method,
                url=url,
                status=resp.status_code,
                attempt=attempt + 1,
                backoff_seconds=wait,
            )
            await asyncio.sleep(wait)

        # Unreachable. The early-return guard inside the loop fires on
        # the final attempt (`attempt >= _MAX_RETRIES`) and returns the
        # last response; transport errors on the final attempt re-raise.
        # Kept as a typing/static-analysis lifeline matching the
        # `_github_request` shape.
        assert resp is not None
        return resp


def _api_url(conn: VCSConnection) -> str:
    """Resolve the GitLab API base URL from the connection."""
    base = (conn.server_url or DEFAULT_GITLAB_URL).rstrip("/")
    return f"{base}/api/v4"


def _token(conn: VCSConnection) -> str:
    """Get the stored access token."""
    if not conn.token:
        raise ValueError("GitLab connection has no token configured")
    return conn.token


def _headers(conn: VCSConnection) -> dict[str, str]:
    return {"PRIVATE-TOKEN": _token(conn)}


def _project_path(owner: str, repo: str) -> str:
    """URL-encode the project path for GitLab API."""
    return url_quote(f"{owner}/{repo}", safe="")


async def get_branch_sha(conn: VCSConnection, owner: str, repo: str, branch: str) -> str | None:
    """Get HEAD commit SHA for a branch."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/branches/{url_quote(branch, safe='')}",
        conn,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()["commit"]["id"]


async def pull_requests_for_commit(
    conn: VCSConnection, owner: str, repo: str, sha: str
) -> list[int]:
    """The MR iids a commit belongs to (#1878). GitLab's half of the same idea.

    `iid` rather than `id`: the project-scoped number is what the UI shows, what
    `PRSession.pr_number` holds, and what every other MR call here addresses.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/commits/{url_quote(sha, safe='')}/merge_requests",
        conn,
        params={"per_page": 100},
    )
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return [mr["iid"] for mr in resp.json() if mr.get("iid") is not None]


async def get_default_branch(conn: VCSConnection, owner: str, repo: str) -> str | None:
    """Get the repository's default branch name."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request("GET", f"{api}/projects/{project}", conn)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json().get("default_branch")


async def download_archive(conn: VCSConnection, owner: str, repo: str, ref: str) -> bytes:
    """Download repository tarball at a given ref.

    Buffers the full tarball into process memory. See the github_service
    counterpart — use `download_archive_to_file` for the VCS-poll-cycle
    path to avoid OOMing the api pod on large monorepos.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/archive.tar.gz",
        conn,
        follow_redirects=True,
        params={"sha": ref},
    )
    resp.raise_for_status()
    return resp.content


async def download_archive_to_file(
    conn: VCSConnection,
    owner: str,
    repo: str,
    ref: str,
    dest_path: str,
    *,
    chunk_size: int = 1 << 20,  # 1 MiB
    timeout: float = 300.0,
) -> int:
    """Stream a project tarball directly to a local file path.

    Avoids buffering the full archive in process memory — chunks land on
    disk as they arrive. Returns total bytes written.

    Retry policy: none. Same rationale as the github counterpart — the VCS
    poller reruns every `vcs.poll_interval_seconds`, so transport errors
    here are naturally retried by the next cycle. Mid-stream retries
    against the GitLab archive endpoint aren't resumable.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)
    url = f"{api}/projects/{project}/repository/archive.tar.gz"

    bytes_written = 0
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        async with client.stream(
            "GET",
            url,
            params={"sha": ref},
            headers=_headers(conn),
        ) as resp:
            # Counted here, not via `_gitlab_request`: that returns a whole
            # response and cannot stream. Archives are the largest per-repo
            # cost of a cycle, so omitting them understated exactly the repos
            # that change most often (#1345).
            await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
            resp.raise_for_status()
            with open(dest_path, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    await asyncio.to_thread(f.write, chunk)
                    bytes_written += len(chunk)
    return bytes_written


def _is_fork(mr: dict) -> bool:
    """Whether this MR's source project differs from its target project.

    GitLab's equivalent of a fork PR. Fails closed: if either id is missing we
    treat it as a fork, because the consequence of guessing "trusted" is a
    speculative plan running an outsider's code with the workspace's
    credentials.
    """
    source = mr.get("source_project_id")
    target = mr.get("target_project_id")
    if source is None or target is None:
        return True
    return source != target


async def list_open_prs(
    conn: VCSConnection, owner: str, repo: str, base_branch: str
) -> list[PullRequest]:
    """List open merge requests targeting the given base branch."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/merge_requests",
        conn,
        params={
            "state": "opened",
            "target_branch": base_branch,
            "order_by": "updated_at",
            "sort": "desc",
            "per_page": 100,
        },
    )
    resp.raise_for_status()

    return [
        PullRequest(
            number=mr["iid"],
            head_sha=mr["sha"],
            head_ref=mr["source_branch"],
            title=mr["title"],
            from_fork=_is_fork(mr),
            base_ref=mr["target_branch"],
        )
        for mr in resp.json()
    ]


# 100 per page, so the walk is capped at 2,000 open MRs — see the GitHub
# sibling for why the cap reports incompleteness rather than raising.
_OPEN_MR_PAGE_CAP = 20


async def list_open_merge_requests_for_repo(
    conn: VCSConnection, owner: str, repo: str
) -> OpenPullRequests:
    """Every open MR on the project, whatever branch it targets.

    The repo-wide counterpart of `list_open_prs` (#2349). Paginated, because a
    truncated list reaching the PR-session reconciler closes live sessions;
    `complete` is what lets the caller decline to conclude anything from an
    absence.

    Ordered by `created_at` ASCENDING, following the `Link: rel="next"` the
    server returns — which an instance that ignores the keyset request also
    returns for offset pagination, so either way the walk is the same. That is
    the same shape `list_group_projects` uses, with one difference that is not
    cosmetic:

    **`order_by=id` is what that sibling passes and it is INVALID here.**
    Measured against gitlab.com: the merge-requests endpoint answers
    `400 {"error": "order_by does not have a valid value"}`, where the projects
    endpoint accepts it. Shipped that way this function would have failed on
    every GitLab deployment, and the mocked tests could not see it because they
    mock the request — the recorded rule about driving the tool rather than
    describing its arguments.

    `created_at` is also the ordering this needs rather than merely one that is
    accepted. It is immutable, so an item cannot move between pages while the
    walk is in progress; `updated_at` can, and a missed item on an otherwise
    complete walk reads as a closed pull request, which is the whole defect.
    Ascending for the same reason: a merge request opened mid-walk appends to
    the end and shifts nothing, and it has no session to close yet.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)
    url: str | None = f"{api}/projects/{project}/merge_requests"
    params: dict | None = {
        "state": "opened",
        "order_by": "created_at",
        "sort": "asc",
        "pagination": "keyset",
        "per_page": 100,
    }

    prs: list[PullRequest] = []
    for _ in range(_OPEN_MR_PAGE_CAP):
        resp = await _gitlab_request("GET", url, conn, params=params)
        resp.raise_for_status()
        for mr in resp.json() or []:
            prs.append(
                PullRequest(
                    number=mr["iid"],
                    head_sha=mr["sha"],
                    head_ref=mr["source_branch"],
                    title=mr["title"],
                    from_fork=_is_fork(mr),
                    base_ref=mr["target_branch"],
                )
            )
        url = (resp.links.get("next") or {}).get("url")
        if not url:
            return OpenPullRequests(prs, complete=True)
        # The next link carries every query parameter itself.
        params = None

    return OpenPullRequests(prs, complete=False)


async def list_branches(conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
    """List repository branches.

    Returns a list of dicts with keys: name, sha.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/branches",
        conn,
        params={"per_page": 100},
    )
    resp.raise_for_status()

    return [{"name": b["name"], "sha": b["commit"]["id"]} for b in resp.json()]


async def list_tags(conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
    """List repository tags.

    Returns a list of dicts with keys: name, sha.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/tags",
        conn,
        params={"per_page": 100},
    )
    resp.raise_for_status()

    return [{"name": tag["name"], "sha": tag["commit"]["id"]} for tag in resp.json()]


async def get_changed_files(
    conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
) -> list[str] | None:
    """Get list of file paths changed between two commits.

    Uses the compare endpoint: GET /projects/{id}/repository/compare
    Collects both old_path and new_path from diffs to catch renames.
    Returns None if the response may be truncated (GitLab defaults vary),
    signaling that the caller should not filter and should create the run.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/compare",
        conn,
        params={"from": base_sha, "to": head_sha, "per_page": 500},
    )
    resp.raise_for_status()

    data = resp.json()
    diffs = data.get("diffs", [])
    if len(diffs) >= 500:
        logger.warning(
            "GitLab compare may be truncated (500+ diffs), skipping subdirectory filter",
            project=f"{owner}/{repo}",
        )
        return None

    files: set[str] = set()
    for diff in diffs:
        files.add(diff["new_path"])
        files.add(diff["old_path"])
    return list(files)


async def get_pr_file_changes(
    conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
) -> list[dict[str, str | None]] | None:
    """Per-file change records for rename/delete detection (#314).

    Returns ``{"status", "path", "old_path"}`` records (status one of
    added|removed|modified|renamed). None on truncation — the caller
    MUST then skip lifecycle detection (a partial diff could wrongly
    move/destroy a workspace).
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)
    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/repository/compare",
        conn,
        params={"from": base_sha, "to": head_sha, "per_page": 500},
    )
    resp.raise_for_status()
    diffs = resp.json().get("diffs", [])
    if len(diffs) >= 500:
        return None
    out: list[dict[str, str | None]] = []
    for d in diffs:
        if d.get("deleted_file"):
            out.append({"status": "removed", "path": d["old_path"], "old_path": None})
        elif d.get("new_file"):
            out.append({"status": "added", "path": d["new_path"], "old_path": None})
        elif d.get("renamed_file"):
            out.append({"status": "renamed", "path": d["new_path"], "old_path": d["old_path"]})
        else:
            out.append({"status": "modified", "path": d["new_path"], "old_path": None})
    return out


async def list_repo_tree(
    conn: VCSConnection, owner: str, repo: str, ref: str, *, raise_on_error: bool = False
) -> list[str] | None:
    """List every file path in the repo at `ref`.

    Used by the autodiscovery initial-scan path (#309). Paginates over
    `/projects/:id/repository/tree?recursive=true` until the server
    stops returning pages (or we hit a safety cap), collecting every
    `type=blob` entry.

    Returns None when the listing hits the page cap, like GitHub's
    `truncated` flag. By default a transport or HTTP error also returns
    None (best-effort, no scan today); with `raise_on_error` it raises
    instead, so a caller that reports "truncated" can tell the two apart.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)
    files: list[str] = []
    page = 1
    # Hard cap so a misconfigured huge repo doesn't fan us out forever.
    # 200 pages × 100 per page = 20k files, plenty for realistic monorepos.
    MAX_PAGES = 200
    PER_PAGE = 100

    while page <= MAX_PAGES:
        try:
            resp = await _gitlab_request(
                "GET",
                f"{api}/projects/{project}/repository/tree",
                conn,
                params={
                    "ref": ref,
                    "recursive": "true",
                    "per_page": PER_PAGE,
                    "page": page,
                },
            )
            resp.raise_for_status()
        except httpx.HTTPError:
            if raise_on_error:
                raise
            logger.warning(
                "GitLab tree listing failed — autodiscovery initial scan will be incomplete",
                project=f"{owner}/{repo}",
                ref=ref,
                page=page,
                exc_info=True,
            )
            return None
        batch = resp.json()
        if not batch:
            return files
        for entry in batch:
            if entry.get("type") == "blob":
                files.append(entry["path"])
        if len(batch) < PER_PAGE:
            return files
        page += 1

    logger.warning(
        "GitLab tree listing hit page cap — autodiscovery initial scan truncated",
        project=f"{owner}/{repo}",
        ref=ref,
    )
    return None


async def create_commit_status(
    conn: VCSConnection,
    owner: str,
    repo: str,
    sha: str,
    state: str,
    description: str,
    target_url: str = "",
    context: str = "terrapod",
) -> None:
    """Post a commit status to GitLab.

    Args:
        state: One of pending, running, success, failed, canceled.
        description: Status description text.

    Routed through `_gitlab_request` with ``retry_5xx=True`` because
    commit-status posts are last-write-wins on the (sha, name) tuple —
    replaying after a transient 5xx just re-asserts the same status. A
    one-shot post here used to silently drop the "completed" check
    update on any blip (#360); the retry closes that hole.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    params: dict[str, str] = {
        "state": state,
        "description": description[:140],
        "name": context,
    }
    if target_url:
        params["target_url"] = target_url

    resp = await _gitlab_request(
        "POST",
        f"{api}/projects/{project}/statuses/{sha}",
        conn,
        json=params,
        retry_5xx=True,
    )
    resp.raise_for_status()

    logger.debug(
        "GitLab commit status posted",
        project=f"{owner}/{repo}",
        sha=sha[:8],
        state=state,
    )


async def create_mr_comment(
    conn: VCSConnection, owner: str, repo: str, mr_number: int, body: str
) -> int:
    """Create a note on a merge request. Returns the note ID."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{api}/projects/{project}/merge_requests/{mr_number}/notes",
            json={"body": body},
            headers=_headers(conn),
        )
        # Writes keep their own client rather than `_gitlab_request`, which
        # replays on 5xx and transport errors — a retry loop must never sit in
        # front of a merge. Counting needs the record, not the retry (#1345).
        await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
        resp.raise_for_status()
        return resp.json()["id"]


async def update_mr_comment(
    conn: VCSConnection, owner: str, repo: str, mr_number: int, note_id: int, body: str
) -> None:
    """Update an existing merge request note."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    async with httpx.AsyncClient() as client:
        resp = await client.put(
            f"{api}/projects/{project}/merge_requests/{mr_number}/notes/{note_id}",
            json={"body": body},
            headers=_headers(conn),
        )
        await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
        resp.raise_for_status()


async def add_comment_reaction(
    conn: VCSConnection, owner: str, repo: str, mr_number: int, note_id: int, content: str
) -> int:
    """Award an emoji to an MR note. Returns the award ID, for later removal.

    GitLab names its emoji without colons (`eyes`, `thumbsup`), and Terrapod's
    provider-neutral vocabulary is this spelling, so the name arrives here
    ready to use and nothing is translated.

    This docstring used to add "the same spelling GitHub's reactions API uses,
    so callers pass one name for both". That was false, and being a stated
    reason rather than a bare value it read as considered: GitHub's API takes a
    closed set that spells the thumbs `+1`/`-1`, so every 👍 and 👎 Terrapod
    tried to leave on a GitHub comment was rejected for several releases
    (#2350). GitHub's side translates; see `github_reaction_content`.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{api}/projects/{project}/merge_requests/{mr_number}/notes/{note_id}/award_emoji",
            json={"name": content},
            headers=_headers(conn),
        )
        await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
        resp.raise_for_status()
        return resp.json()["id"]


async def remove_comment_reaction(
    conn: VCSConnection, owner: str, repo: str, mr_number: int, note_id: int, award_id: int
) -> None:
    """Remove one of our own awarded emoji from an MR note."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    async with httpx.AsyncClient() as client:
        resp = await client.delete(
            f"{api}/projects/{project}/merge_requests/{mr_number}"
            f"/notes/{note_id}/award_emoji/{award_id}",
            headers=_headers(conn),
        )
        await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
        resp.raise_for_status()


async def list_mr_comments(
    conn: VCSConnection, owner: str, repo: str, mr_number: int
) -> list[dict]:
    """List notes on a merge request. Used for marker-based comment lookup."""
    api = _api_url(conn)
    project = _project_path(owner, repo)

    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/merge_requests/{mr_number}/notes",
        conn,
        params={"per_page": 100, "sort": "desc"},
    )
    resp.raise_for_status()
    return resp.json()


# ── Apply-then-merge surface (#282) ─────────────────────────────────────


# GitLab's `detailed_merge_status` values that mean "can merge". See
# https://docs.gitlab.com/api/merge_requests/#merge-status — values
# evolve across GitLab versions; we whitelist the safe ones and treat
# anything else as a block to surface verbatim.
_GITLAB_MERGEABLE_DETAILED = frozenset({"mergeable", "ci_must_pass", "ci_still_running"})


async def get_pull_request(
    conn: VCSConnection, owner: str, repo: str, mr_number: int
) -> PullRequest | None:
    """Fetch a single MR's current state."""
    api = _api_url(conn)
    project = _project_path(owner, repo)
    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/merge_requests/{mr_number}",
        conn,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    mr = resp.json()
    mr_state = mr.get("state") or ""
    return PullRequest(
        number=mr["iid"],
        head_sha=mr.get("sha") or "",
        head_ref=mr.get("source_branch") or "",
        title=mr.get("title") or "",
        from_fork=_is_fork(mr),
        draft=bool(mr.get("draft", False)),
        author_login=(mr.get("author") or {}).get("username", ""),
        author_user_id=str((mr.get("author") or {}).get("id") or ""),
        state=mr_state,
        merged=mr_state == "merged" or bool(mr.get("merged_at")),
        base_ref=mr.get("target_branch") or "",
    )


async def get_pull_request_mergeability(
    conn: VCSConnection, owner: str, repo: str, mr_number: int
) -> MergeabilityStatus:
    """Apply-gate query.

    GitLab returns `merge_status` ("can_be_merged" / "cannot_be_merged" /
    "checking" / "unchecked") plus a `detailed_merge_status` (newer,
    finer-grained). We prefer the detailed status when present.
    `checking` / `unchecked` map to `unknown=True` so the caller retries.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)
    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/merge_requests/{mr_number}",
        conn,
    )
    resp.raise_for_status()
    mr = resp.json()
    if mr.get("draft", False):
        return MergeabilityStatus(
            mergeable=False,
            state="draft",
            reason="Merge request is in draft state; mark as ready first.",
        )
    if mr.get("state") != "opened":
        return MergeabilityStatus(
            mergeable=False,
            state=mr.get("state", "unknown"),
            reason=f"Merge request is {mr.get('state')}.",
        )
    detailed = mr.get("detailed_merge_status") or ""
    legacy = mr.get("merge_status") or ""
    state = detailed or legacy
    if legacy in ("checking", "unchecked"):
        return MergeabilityStatus(
            mergeable=False,
            state=state,
            reason="GitLab is still computing mergeability; retry shortly.",
            unknown=True,
        )
    if detailed and detailed in _GITLAB_MERGEABLE_DETAILED:
        return MergeabilityStatus(mergeable=True, state=state, reason="")
    if legacy == "can_be_merged" and not detailed:
        return MergeabilityStatus(mergeable=True, state=state, reason="")
    # Anything else is a block — surface verbatim so the user sees
    # GitLab's own language (e.g. `discussions_not_resolved`,
    # `not_approved`, `conflict`).
    return MergeabilityStatus(
        mergeable=False,
        state=state,
        reason=f"GitLab reports merge status '{state}'.",
    )


async def merge_pull_request(
    conn: VCSConnection,
    owner: str,
    repo: str,
    mr_number: int,
    strategy: str,
    commit_title: str = "",
    commit_message: str = "",
    *,
    sha: str = "",
) -> PRMergeResult:
    """Merge an MR via GitLab's merge API.

    Strategy mapping:
      - merge → default GitLab behaviour (merge commit, unless project
        is configured for fast-forward)
      - squash → `squash=true` (still produces a merge commit on top of
        the squashed commit unless project requires fast-forward)
      - rebase → fast-forward merge attempt. If project doesn't allow
        fast-forward, this falls back to the default and the caller
        sees the GitLab error verbatim.

    A non-empty `sha` must match the source branch's HEAD; a head that has
    moved since comes back as a 409 with `merged=False`.
    """
    if strategy not in ("merge", "squash", "rebase"):
        return PRMergeResult(merged=False, error_reason=f"invalid strategy {strategy!r}")
    api = _api_url(conn)
    project = _project_path(owner, repo)
    payload: dict = {}
    if sha:
        payload["sha"] = sha
    if strategy == "squash":
        payload["squash"] = True
        if commit_message:
            payload["squash_commit_message"] = commit_message
    if commit_title:
        payload["merge_commit_message"] = commit_title
    async with httpx.AsyncClient() as client:
        resp = await client.put(
            f"{api}/projects/{project}/merge_requests/{mr_number}/merge",
            json=payload,
            headers=_headers(conn),
        )
    await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
    if resp.status_code == 200:
        body = resp.json()
        return PRMergeResult(
            merged=body.get("state") == "merged",
            sha=body.get("merge_commit_sha") or body.get("squash_commit_sha") or "",
            message=body.get("merge_commit_message", ""),
        )
    try:
        msg = resp.json().get("message", resp.text)
    except Exception:
        msg = resp.text
    return PRMergeResult(merged=False, error_reason=f"{resp.status_code}: {msg}")


async def list_pr_comments_typed(
    conn: VCSConnection,
    owner: str,
    repo: str,
    mr_number: int,
    since: str | None = None,
) -> list[PRComment]:
    """List MR notes, typed and filtered for the comment-dispatch path.

    GitLab's notes API has no `since` parameter — we fetch with
    `sort=asc&order_by=updated_at` and filter client-side. System notes
    (state changes, assignment events) are filtered out — we only want
    human comments.
    """
    api = _api_url(conn)
    project = _project_path(owner, repo)
    resp = await _gitlab_request(
        "GET",
        f"{api}/projects/{project}/merge_requests/{mr_number}/notes",
        conn,
        params={"per_page": 100, "sort": "asc", "order_by": "updated_at"},
    )
    resp.raise_for_status()
    out: list[PRComment] = []
    for n in resp.json():
        if n.get("system"):
            continue
        if since and (n.get("updated_at") or "") <= since:
            continue
        author = n.get("author") or {}
        out.append(
            PRComment(
                id=str(n["id"]),
                body=n.get("body") or "",
                author_login=author.get("username", ""),
                author_user_id=str(author.get("id", "")),
                created_at=n.get("created_at", ""),
                updated_at=n.get("updated_at", ""),
            )
        )
    return out


# ── Projects, groups and a group's listing (#1620) ───────────────────────


def project_ref(data: dict) -> RepositoryRef:
    """A project from GitLab's JSON, in the provider-neutral shape."""
    path = data.get("path_with_namespace") or ""
    namespace = data.get("namespace") or {}
    return RepositoryRef(
        id=str(data.get("id") or ""),
        path=path,
        url=data.get("web_url") or "",
        default_branch=data.get("default_branch") or "",
        owner=namespace.get("full_path") or path.rpartition("/")[0],
        owner_id=str(namespace.get("id") or ""),
        archived=bool(data.get("archived")),
        # Present, and not null, only on a fork.
        fork=bool(data.get("forked_from_project")),
        empty=bool(data.get("empty_repo")),
        change_marker=data.get("last_activity_at") or "",
        created_at=parse_timestamp(data.get("created_at")),
    )


async def _get_or_none(conn: VCSConnection, path: str) -> dict | None:
    """GET an API path: the JSON, None on 404, raising on any other failure."""
    resp = await _gitlab_request("GET", f"{_api_url(conn)}{path}", conn)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


async def get_project(conn: VCSConnection, ident: str | int) -> dict | None:
    """A project by full path or id; None when it does not exist or is not
    visible to the connection's token."""
    return await _get_or_none(conn, f"/projects/{url_quote(str(ident), safe='')}")


async def get_group(conn: VCSConnection, ident: str | int) -> dict | None:
    """A group (or subgroup) by full path or id."""
    return await _get_or_none(conn, f"/groups/{url_quote(str(ident), safe='')}")


async def get_namespace(conn: VCSConnection, path: str) -> dict | None:
    """A namespace by path — a group or a user; `kind` says which."""
    return await _get_or_none(conn, f"/namespaces/{url_quote(path, safe='')}")


async def get_user_by_username(conn: VCSConnection, username: str) -> VCSAccount | None:
    """The user a username names (exact, case-insensitive), or None; raises on a provider
    error. Only the user's own record carries `bot`, and only `bot: false` is a person."""
    resp = await _gitlab_request(
        "GET",
        f"{_api_url(conn)}/users",
        conn,
        params={"username": username, "humans": "true", "without_project_bots": "true"},
    )
    resp.raise_for_status()
    users = resp.json()
    wanted = username.casefold()
    match = next(
        (
            u
            for u in (users if isinstance(users, list) else [])
            if str(u.get("username") or "").casefold() == wanted and u.get("id") is not None
        ),
        None,
    )
    if match is None:
        return None
    user = await _get_or_none(conn, f"/users/{url_quote(str(match['id']), safe='')}")
    if not user or str(user.get("id")) != str(match["id"]):
        return None
    bot = user.get("bot")
    return VCSAccount(
        id=str(user["id"]),
        login=str(user.get("username") or match["username"]),
        name=str(user.get("name") or ""),
        kind="user" if bot is False else "bot" if bot is True else "unknown",
        avatar_url=str(user.get("avatar_url") or ""),
    )


async def list_group_projects(
    conn: VCSConnection,
    group_id: str | int,
    *,
    include_subgroups: bool,
    max_repositories: int,
) -> RepositoryListing | None:
    """A group's projects, by group id, subgroups included when asked.

    Keyset-paginated (ordered by id), following the `Link: rel="next"` the
    server returns — which an instance that ignores the keyset request also
    returns for offset pagination, so either way the walk is the same. Stops
    at `max_repositories`, marking the listing incomplete. Projects shared
    into the group from elsewhere are left out. Returns None when the group no
    longer exists; raises on any other provider error.
    """
    url: str | None = f"{_api_url(conn)}/groups/{url_quote(str(group_id), safe='')}/projects"
    params: dict | None = {
        "include_subgroups": "true" if include_subgroups else "false",
        "with_shared": "false",
        "per_page": 100,
        "order_by": "id",
        "sort": "asc",
        "pagination": "keyset",
    }
    refs: list[RepositoryRef] = []
    first = True
    while url:
        resp = await _gitlab_request("GET", url, conn, params=params)
        if first and resp.status_code == 404:
            return None
        first = False
        resp.raise_for_status()
        for item in resp.json() or []:
            if len(refs) >= max_repositories:
                return RepositoryListing(refs, complete=False)
            refs.append(project_ref(item))
        url = (resp.links.get("next") or {}).get("url")
        # The next link carries every query parameter itself.
        params = None
    return RepositoryListing(refs, complete=True)


def parse_repo_url(repo_url: str) -> tuple[str, str] | None:
    """Parse a GitLab repo URL into (namespace, project).

    Supports:
      - https://gitlab.com/group/project
      - https://gitlab.com/group/subgroup/project
      - https://gitlab.example.com/group/project.git
      - git@gitlab.com:group/project.git

    For nested groups (group/subgroup/project), returns
    ("group/subgroup", "project").
    """
    url = repo_url.strip()

    # SSH format: git@gitlab.com:group/project.git
    if url.startswith("git@"):
        try:
            _, path = url.split(":", 1)
            path = path.removesuffix(".git")
            parts = path.rsplit("/", 1)
            if len(parts) == 2:
                return parts[0], parts[1]
        except ValueError:
            pass
        return None

    # HTTPS format
    url = url.removesuffix(".git")
    if "://" in url:
        path = url.split("://", 1)[1]
        # Remove hostname
        _, _, remainder = path.partition("/")
        if remainder:
            parts = remainder.rsplit("/", 1)
            if len(parts) == 2 and parts[0] and parts[1]:
                return parts[0], parts[1]

    return None


#: GitLab's Developer role. The lowest access level that can push to a
#: protected-branch-free branch and open a merge request from one; Reporter
#: (20) and Guest (10) cannot push at all. Matches the GitHub side's "push",
#: which is also the lowest level that can write to the repository.
DEVELOPER_ACCESS_LEVEL = 30


async def actor_has_push_access(
    conn: VCSConnection, owner: str, repo: str, user_id: str
) -> bool | None:
    """Whether the GitLab user `user_id` may push to `owner/repo`.

    True / False / **None when we could not establish it** — see the GitHub
    twin for why None is not False at the call site.

    Keyed on the numeric user id rather than the username because that is what
    `members` takes, and it is what both the webhook payload and the comment
    poller already carry. A username would need a second lookup and would
    follow a rename to whoever took the handle.

    `members/all/` rather than `members/`: the `/all/` variant resolves
    membership **inherited from the parent group**, which is how most GitLab
    installations grant repository access. The direct-members endpoint would
    answer "not a member" for a group Maintainer and refuse every command they
    issued.
    """
    if not user_id:
        return False
    try:
        resp = await _gitlab_request(
            "GET",
            f"{_api_url(conn)}/projects/{_project_path(owner, repo)}"
            f"/members/all/{url_quote(str(user_id), safe='')}",
            conn,
        )
    except Exception as e:
        logger.warning(
            "could not establish push access",
            repo=f"{owner}/{repo}",
            user_id=user_id,
            error=repr(e),
        )
        return None
    if resp.status_code == 404:
        # Not a member, directly or by inheritance. Definitive.
        return False
    if resp.status_code != 200:
        logger.warning(
            "could not establish push access",
            repo=f"{owner}/{repo}",
            user_id=user_id,
            status=resp.status_code,
        )
        return None
    try:
        level = (resp.json() or {}).get("access_level")
    except Exception:
        return None
    if not isinstance(level, int):
        return None
    return level >= DEVELOPER_ACCESS_LEVEL
