"""GitHub App service for VCS integration.

Handles JWT generation, installation token management, and repository
operations via the GitHub REST API. All credentials (app_id, private key)
are stored on the VCSConnection.
"""

import asyncio
import dataclasses
import hashlib
import hmac
import json
import time
from urllib.parse import quote as url_quote

import httpx
import jwt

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

DEFAULT_GITHUB_API_URL = "https://api.github.com"

# Hard cap on how long we'll wait between retries. GitHub's X-RateLimit-Reset
# on the primary rate limit can be an hour out; we don't want to tie up a
# poll-cycle coroutine that long — a short wait is enough to ride out a burst,
# and another poll cycle will come along soon enough if we give up.
_MAX_RETRY_WAIT_SECONDS = 60.0
_DEFAULT_BACKOFF_SECONDS = 5.0
_MAX_RETRIES = 3
# Only these methods get retried on 5xx. POST/PATCH/PUT/DELETE may have
# already executed server-side when the 5xx was returned (e.g. the PR
# comment was written but the response was lost), so retrying them risks
# duplicate side effects. All methods still retry on 429 / rate-limit
# 403 — those are pre-execution rejections with no side effect.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Upper bound on how many bytes of a response body we'll decode to look
# for GitHub's "secondary rate limit" marker. Large-body responses (like
# archive downloads returning 403 because of lost access) should not be
# fully decoded just to substring-search.
_BODY_SCAN_LIMIT_BYTES = 4096


def _parse_retry_delay(resp: httpx.Response) -> float:
    """Compute how long to wait before retrying a rate-limited GitHub response.

    GitHub sets `Retry-After` on 429 responses and on some 403s (secondary
    rate limit). Primary rate-limit 403s don't set Retry-After but do set
    `X-RateLimit-Reset` (an epoch seconds value). We prefer Retry-After,
    fall back to X-RateLimit-Reset, and finally to a fixed backoff. All
    values are clamped to _MAX_RETRY_WAIT_SECONDS.
    """
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), _MAX_RETRY_WAIT_SECONDS))
        except ValueError:
            pass  # HTTP-date form — rare; fall through to next strategy
    reset = resp.headers.get("X-RateLimit-Reset")
    if reset:
        try:
            wait = float(reset) - time.time()
            return max(1.0, min(wait, _MAX_RETRY_WAIT_SECONDS))
        except ValueError:
            pass
    return _DEFAULT_BACKOFF_SECONDS


def _looks_like_secondary_rate_limit(resp: httpx.Response) -> bool:
    """Check a 403 body for the 'secondary rate limit' marker, safely.

    Only inspects the first few KiB and only when the content-type is
    JSON/text — anything else (e.g. a tarball 403'd for lost access)
    is returned as-is without decoding.
    """
    content_type = resp.headers.get("Content-Type", "").lower()
    if not ("json" in content_type or content_type.startswith("text/")):
        return False
    # resp.content is the raw bytes buffer; slicing avoids decoding
    # potentially huge bodies just to find an ASCII marker.
    body = resp.content[:_BODY_SCAN_LIMIT_BYTES]
    try:
        sample = body.decode("utf-8", errors="replace").lower()
    except Exception:
        return False
    return "secondary rate limit" in sample


def _should_retry(resp: httpx.Response, method: str, retry_5xx: bool) -> bool:
    """Return True if the response status deserves a retry.

    - 429 and rate-limit 403: always retry (pre-execution rejection, no
      side effect, so safe to replay on any method).
    - 5xx: retry only when ``retry_5xx`` is True. By default this is the
      "method is idempotent" check (GET/HEAD/OPTIONS) — a POST that
      returned 502 may have already been applied server-side and
      replaying it could duplicate the operation (e.g. an extra PR
      comment). Callers with endpoints that ARE safe to replay
      regardless of HTTP method (e.g. GitHub's installation-token
      acquisition — the server-side effect is only "issue a new token",
      which never conflicts) pass ``retry_5xx=True``.
    """
    if resp.status_code == 429:
        return True
    if resp.status_code == 403 and (
        resp.headers.get("X-RateLimit-Remaining") == "0" or _looks_like_secondary_rate_limit(resp)
    ):
        return True
    if 500 <= resp.status_code < 600:
        return retry_5xx or method.upper() in _IDEMPOTENT_METHODS
    return False


async def _github_request(
    method: str,
    url: str,
    token: str,
    *,
    conn: VCSConnection,
    follow_redirects: bool = False,
    retry_5xx: bool = False,
    **kwargs: object,
) -> httpx.Response:
    """Authenticated GitHub API request with retry on 429 / secondary-rate-limit / 5xx.

    Standard headers (Authorization, Accept, API version) are added automatically.
    The returned response is NOT raised-for-status — callers may still want to
    inspect specific statuses (e.g. 404).

    Retry scope:
    - 429 and rate-limit 403: every method, every attempt.
    - 5xx: only on idempotent methods (GET/HEAD/OPTIONS) by default.
      Pass ``retry_5xx=True`` for endpoints that are safe to replay
      regardless of method (e.g. token issuance).
    - Transport errors (connect / read / timeout): every method — they
      happen before the server has a chance to process the request, so
      replay is safe.
    """
    headers: dict[str, str] = dict(kwargs.pop("headers", {}) or {})  # type: ignore[arg-type]
    headers.setdefault("Authorization", f"Bearer {token}")
    headers.setdefault("Accept", "application/vnd.github+json")
    headers.setdefault("X-GitHub-Api-Version", "2022-11-28")

    async with httpx.AsyncClient(follow_redirects=follow_redirects) as client:
        resp: httpx.Response | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.request(method, url, headers=headers, **kwargs)  # type: ignore[arg-type]
            except httpx.TransportError as e:
                # Connect errors / read timeouts / protocol errors — the
                # request didn't land, so it's safe to retry any method.
                if attempt >= _MAX_RETRIES:
                    logger.warning(
                        "GitHub transport error, retries exhausted",
                        method=method,
                        url=url,
                        error=str(e),
                    )
                    raise
                logger.warning(
                    "GitHub transport error, retrying",
                    method=method,
                    url=url,
                    error=str(e),
                    attempt=attempt + 1,
                )
                await asyncio.sleep(_DEFAULT_BACKOFF_SECONDS)
                continue

            await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
            if not _should_retry(resp, method, retry_5xx):
                return resp
            if attempt >= _MAX_RETRIES:
                logger.warning(
                    "GitHub retries exhausted, returning last response",
                    method=method,
                    url=url,
                    status=resp.status_code,
                )
                return resp
            delay = _parse_retry_delay(resp)
            logger.warning(
                "GitHub request rate-limited or failed, retrying",
                method=method,
                url=url,
                status=resp.status_code,
                delay_seconds=delay,
                attempt=attempt + 1,
            )
            await asyncio.sleep(delay)
        # Unreachable: loop either returns or exhausts and returns.
        assert resp is not None
        return resp


# What a token is granted when the caller does not ask for anything wider:
# read access to repository contents, which is all a `git clone`, a submodule
# fetch or an archive download needs.
#
# This is the DEFAULT, rather than something a caller opts into, because the
# callers outside this module are the ones whose token LEAVES the API process.
# `git_auth_service` writes it into a runner Job's git credential helper and
# `git_fetch` hands it to `git` as a Basic header — in a Job that is also
# running user-supplied IaC. A mint with no `permissions` body gets every
# permission the App holds, across every repository in the installation, which
# is far more than a clone needs and is exactly what an attacker gets to keep.
#
# `repositories` is deliberately NOT narrowed alongside it. A workspace routinely
# clones module sources from repositories Terrapod never recorded, so there is no
# list to narrow to and restricting it would break fetches that work today.
# Permissions-only is lossless: strictly less than the App already holds, and
# `contents: read` is a permission every GitHub VCS connection must have for
# polling to work at all, so asking for it can never be refused.
CLONE_PERMISSIONS: dict[str, str] = {"contents": "read"}

#: Passed as `permissions` to ask for every permission the App holds on the
#: installation — GitHub's behaviour when the mint carries no `permissions`
#: body. Only ever for a token that stays inside the API process.
ALL_APP_PERMISSIONS: dict[str, str] = {}

# Installation token cache: {(installation_id, permissions): (token, expires_at)}
#
# The permission set is part of the key, and has to be. Tokens minted for
# different permission sets are not interchangeable, so a cache keyed on the
# installation alone would serve whichever one happened to warm it first — a
# clone handed a fully-permissioned token (the vulnerability, restored by the
# cache), or a PR-comment write handed the read-only clone token and 403ing
# depending on call order.
_token_cache: dict[tuple[int, tuple[tuple[str, str], ...]], tuple[str, float]] = {}


def _api_url(conn: VCSConnection) -> str:
    """Resolve the GitHub API URL from the connection."""
    return (conn.server_url or DEFAULT_GITHUB_API_URL).rstrip("/")


def _private_key(conn: VCSConnection) -> str:
    """Get the GitHub App private key from the connection."""
    if not conn.token:
        raise ValueError("GitHub connection has no private key configured")
    return conn.token


def _generate_app_jwt(app_id: int, private_key: str) -> str:
    """Generate a short-lived JWT for GitHub App authentication.

    The JWT is signed with RS256 using the app's private key and has a
    10-minute lifetime (GitHub maximum).
    """
    now = int(time.time())
    payload = {
        "iat": now - 60,  # 60s clock skew allowance
        "exp": now + (10 * 60),  # 10 minutes
        "iss": str(app_id),
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


async def get_installation_token(
    conn: VCSConnection,
    *,
    permissions: dict[str, str] | None = None,
) -> str:
    """Get an installation access token, using a 50-minute cache.

    Installation tokens are valid for 1 hour. We cache for 50 minutes
    to ensure we never use an expired token.

    `permissions` is the set the minted token carries, and it defaults to
    :data:`CLONE_PERMISSIONS` — `contents: read` and nothing else. That default
    exists for the callers outside this module, which hand the token to a runner
    Job; it is the narrowest thing that can still clone. Pass
    `permissions=ALL_APP_PERMISSIONS` for a token Terrapod only uses from inside
    the API process, where it needs whatever the App holds to comment on a PR,
    set a commit status or merge — see :func:`_api_call_token`.
    """
    if permissions is None:
        permissions = CLONE_PERMISSIONS
    installation_id = conn.github_installation_id
    cache_key = (installation_id, tuple(sorted(permissions.items())))
    cached = _token_cache.get(cache_key)
    if cached:
        token, expires_at = cached
        if time.time() < expires_at:
            return token

    app_jwt = _generate_app_jwt(conn.github_app_id, _private_key(conn))
    api_url = _api_url(conn)

    # This call predates the caller having a token, so it uses the JWT
    # directly as the bearer. The token endpoint is semantically idempotent
    # (every call mints a fresh short-lived token; replaying after a 5xx
    # is safe), so opt in to 5xx retries via retry_5xx=True — otherwise a
    # single transient 5xx would propagate as an auth failure and stall
    # every subsequent VCS operation on this connection.
    #
    # An empty permission set means "whatever the App holds", and that is
    # expressed by omitting the body entirely: GitHub reads the ABSENCE of
    # `permissions` as the full installation grant, where an explicit `{}` would
    # mint a token with no permissions at all. `dict(permissions)` copies rather
    # than captures, so a caller's mapping can't be mutated from under the
    # request.
    extra: dict[str, object] = {}
    if permissions:
        extra["json"] = {"permissions": dict(permissions)}

    resp = await _github_request(
        "POST",
        f"{api_url}/app/installations/{installation_id}/access_tokens",
        app_jwt,
        retry_5xx=True,
        conn=conn,
        **extra,
    )
    resp.raise_for_status()
    data = resp.json()

    token = data["token"]
    # Cache for 50 minutes (tokens last 60 min)
    _token_cache[cache_key] = (token, time.time() + 50 * 60)

    logger.debug(
        "GitHub installation token obtained",
        installation_id=installation_id,
        permissions=",".join(sorted(permissions)) or "all-app-permissions",
    )
    return token


async def _api_call_token(conn: VCSConnection) -> str:
    """An installation token for Terrapod's OWN GitHub API calls.

    Separate from the default because the two have opposite requirements. This
    token never leaves the API process, and the operations below it include
    writes — PR comments, comment reactions, commit statuses, a squash merge —
    so narrowing it to a fixed set would mean naming each permission, and
    GitHub refuses the whole mint with a 422 when a requested permission is one
    the installation does not grant. An operator whose App grants `issues:
    write` but not `statuses: write` would lose every VCS operation rather than
    one. So it asks for what the App holds, exactly as before this split.
    """
    return await get_installation_token(conn, permissions=ALL_APP_PERMISSIONS)


def validate_webhook_signature(
    payload: bytes, signature_header: str, secret: str | None = None
) -> bool:
    """Validate a GitHub webhook HMAC-SHA256 signature.

    `secret` is the effective webhook secret to validate against — the
    per-connection secret when the connection sets one, otherwise the global
    `vcs.github.webhook_secret`. Falls back to the global secret when not
    passed (backward-compatible). Returns False if no secret is available.
    """
    effective = secret if secret else settings.vcs.github.webhook_secret
    if not effective:
        return False

    if not signature_header.startswith("sha256="):
        return False

    expected = hmac.new(effective.encode(), payload, hashlib.sha256).hexdigest()
    received = signature_header.removeprefix("sha256=")

    return hmac.compare_digest(expected, received)


async def get_repo_branch_sha(
    conn: VCSConnection, owner: str, repo: str, branch: str
) -> str | None:
    """Get the HEAD commit SHA for a branch.

    Returns None if the branch doesn't exist or isn't accessible.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET", f"{api_url}/repos/{owner}/{repo}/branches/{branch}", token, conn=conn
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()["commit"]["sha"]


async def pull_requests_for_commit(
    conn: VCSConnection, owner: str, repo: str, sha: str
) -> list[int]:
    """The PR numbers a commit belongs to, newest first (#1878).

    Used to tie the plan+apply that a merge sets off back to the PR that caused
    it. It answers for a merge performed by anyone, by any route — including a
    human clicking Merge in the web UI, which is the common case and the one
    Terrapod has no other record of.

    Two alternatives were considered and are not this. Remembering the SHA when
    Terrapod itself merges covers only auto-merge. Parsing `(#N)` off a squash
    commit message is conventional rather than guaranteed, and a rebase merge
    produces no such suffix at all.

    Returns an empty list when the commit belongs to no PR, which is the
    ordinary answer for a commit pushed straight to the branch.
    """
    token = await get_installation_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/commits/{sha}/pulls",
        token,
        conn=conn,
        params={"per_page": 100},
    )
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return [pr["number"] for pr in resp.json() if pr.get("number") is not None]


async def get_repo_default_branch(conn: VCSConnection, owner: str, repo: str) -> str | None:
    """Get the default branch name for a repository.

    Returns None if the repo doesn't exist or isn't accessible.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request("GET", f"{api_url}/repos/{owner}/{repo}", token, conn=conn)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()["default_branch"]


async def download_repo_archive(conn: VCSConnection, owner: str, repo: str, ref: str) -> bytes:
    """Download a repository tarball for a given ref (branch, tag, or SHA).

    Uses GitHub's tarball endpoint which returns a redirect to a CDN URL.

    Loads the full tarball into process memory. Safe for small registry
    archives but DANGEROUS for full monorepo poll-cycle archives — the api
    pod will OOM under enough concurrent workspace polls. Use
    `download_repo_archive_to_file` for the VCS-poll path.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/tarball/{ref}",
        token,
        follow_redirects=True,
        conn=conn,
    )
    resp.raise_for_status()
    return resp.content


async def download_repo_archive_to_file(
    conn: VCSConnection,
    owner: str,
    repo: str,
    ref: str,
    dest_path: str,
    *,
    chunk_size: int = 1 << 20,  # 1 MiB
    timeout: float = 300.0,
) -> int:
    """Stream a repository tarball directly to a local file path.

    Avoids buffering the full archive in process memory — chunks land on
    disk as they arrive over the wire, so a 500 MB tarball uses ~chunk_size
    of RAM regardless of repo size. Returns the total bytes written.

    Retry policy: none. Transport errors propagate to the caller. The VCS
    poller reruns every `vcs.poll_interval_seconds` (default 60s), so a
    transient network hiccup is naturally retried by the next cycle. We
    deliberately don't retry inline because mid-stream retries are unsafe
    (no resumable offset against the GitHub tarball endpoint) and pre-byte
    retries would just duplicate the cycle's own retry cadence.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    url = f"{api_url}/repos/{owner}/{repo}/tarball/{ref}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    bytes_written = 0
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        async with client.stream("GET", url, headers=headers) as resp:
            # Counted here rather than via `_github_request`, which returns a
            # whole response and cannot stream. Archive fetches are the largest
            # per-repo cost of a poll cycle, so leaving them out understated
            # exactly the repos that change most often — the ones the
            # breakdown exists to identify (#1345).
            await vcs_rate_limit.record(conn, resp.headers, outcome=str(resp.status_code))
            resp.raise_for_status()
            with open(dest_path, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    # Disk write is sync; offload to a thread so we don't
                    # block the event loop on every chunk.
                    await asyncio.to_thread(f.write, chunk)
                    bytes_written += len(chunk)
    return bytes_written


def _is_fork(pr: dict) -> bool:
    """Whether this PR's head lives in a different repository than its base.

    Fails closed: anything we cannot positively establish as same-repo counts
    as a fork, because the consequence of guessing "trusted" is a speculative
    plan running an outsider's code with the workspace's credentials.
    """
    head_repo = (pr.get("head") or {}).get("repo")
    base_repo = (pr.get("base") or {}).get("repo")
    if not head_repo or not base_repo:
        return True
    head_id, base_id = head_repo.get("id"), base_repo.get("id")
    if head_id is not None and base_id is not None:
        return head_id != base_id
    head_name, base_name = head_repo.get("full_name"), base_repo.get("full_name")
    if head_name and base_name:
        return head_name != base_name
    return True


async def list_open_pull_requests(
    conn: VCSConnection, owner: str, repo: str, base_branch: str
) -> list[dict]:
    """List open pull requests targeting a specific base branch.

    Returns a list of dicts with keys: number, head_sha, head_ref, title,
    from_fork, base_ref.

    `from_fork` compares the head repository to the base one rather than
    reading `head.repo.fork`: that flag says the head repo is *itself* a fork
    of something, which is true for a PR raised inside a fork against that same
    fork — trusted, same-repo, and not what we are asking. A deleted head repo
    (`head.repo` is null) counts as a fork, because we cannot establish it was
    the base.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/pulls",
        token,
        params={
            "state": "open",
            "base": base_branch,
            "sort": "updated",
            "direction": "desc",
            "per_page": 100,
        },
        conn=conn,
    )
    resp.raise_for_status()

    return [
        {
            "number": pr["number"],
            "head_sha": pr["head"]["sha"],
            "head_ref": pr["head"]["ref"],
            "title": pr["title"],
            "from_fork": _is_fork(pr),
            "base_ref": pr["base"]["ref"],
        }
        for pr in resp.json()
    ]


# 100 is the API maximum per page, so this caps the walk at 2,000 open PRs.
# A repository with more than that is not a shape we need to serve correctly,
# only safely: the cap sets `complete=False` and the caller then concludes
# nothing from an absence.
_OPEN_PR_PAGE_CAP = 20


async def list_open_pull_requests_for_repo(
    conn: VCSConnection, owner: str, repo: str
) -> OpenPullRequests:
    """Every open PR on the repository, whatever branch it targets.

    Distinct from `list_open_pull_requests`, which filters server-side to one
    base branch. The caller that closes PR sessions needs the whole repository
    (#2349): its own predicate is scoped to (connection, repo), so handing it a
    branch-scoped list made every PR targeting another branch look closed.

    Paginated, unlike the branch-scoped listing. That is not polish — one page
    holds 100 PRs, and a truncated list reaching the reconciler closes live
    sessions, so the walk is followed to the end and `complete` says whether it
    got there. Repositories well past one page are ordinary: a live check
    against a large public repository reported `rel="last"` at page 134 **at
    `per_page=10`**, i.e. about 1,340 open pull requests, or 14 pages at the
    100 this uses. Stating the page size matters — without it the figure reads
    as ten times larger and as evidence that the cap below is routinely hit.

    Ordered by `created` ASCENDING rather than by `updated` as the
    branch-scoped sibling is. That one takes a single page, so its ordering is
    a presentation choice; here it is correctness. `updated` is mutable, so an
    item can move between pages while the walk is in progress, and an item
    missed on an otherwise complete walk reads as a closed pull request --
    which is the defect this function exists to fix. `created` is immutable,
    and ascending means a PR opened mid-walk appends to the end, shifting
    nothing and carrying no session to close.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    url: str | None = f"{api_url}/repos/{owner}/{repo}/pulls"
    params: dict | None = {
        "state": "open",
        "sort": "created",
        "direction": "asc",
        "per_page": _LISTING_PAGE_SIZE,
    }

    prs: list[PullRequest] = []
    for _ in range(_OPEN_PR_PAGE_CAP):
        resp = await _github_request("GET", url, token, conn=conn, params=params)
        resp.raise_for_status()
        for pr in resp.json():
            prs.append(
                PullRequest(
                    number=pr["number"],
                    head_sha=pr["head"]["sha"],
                    head_ref=pr["head"]["ref"],
                    title=pr["title"],
                    from_fork=_is_fork(pr),
                    base_ref=pr["base"]["ref"],
                )
            )
        url = (resp.links.get("next") or {}).get("url")
        if not url:
            return OpenPullRequests(prs, complete=True)
        # The next link carries every query parameter itself.
        params = None

    return OpenPullRequests(prs, complete=False)


async def list_repo_branches(conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
    """List repository branches.

    Returns a list of dicts with keys: name, sha.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/branches",
        token,
        params={"per_page": 100},
        conn=conn,
    )
    resp.raise_for_status()

    return [{"name": b["name"], "sha": b["commit"]["sha"]} for b in resp.json()]


async def list_repo_tags(conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
    """List repository tags.

    Returns a list of dicts with keys: name, sha.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/tags",
        token,
        params={"per_page": 100},
        conn=conn,
    )
    resp.raise_for_status()

    return [{"name": tag["name"], "sha": tag["commit"]["sha"]} for tag in resp.json()]


async def get_changed_files(
    conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
) -> list[str] | None:
    """Get list of file paths changed between two commits.

    Uses the compare endpoint: GET /repos/{owner}/{repo}/compare/{base}...{head}
    Returns None if the response is truncated (GitHub caps at 300 files),
    signaling that the caller should not filter and should create the run.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}",
        token,
        conn=conn,
    )
    resp.raise_for_status()

    data = resp.json()
    files = data.get("files", [])
    if len(files) >= 300:
        logger.warning(
            "GitHub compare truncated (300+ files), skipping subdirectory filter",
            owner=owner,
            repo=repo,
        )
        return None
    return [f["filename"] for f in files]


async def get_pr_file_changes(
    conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
) -> list[dict[str, str | None]] | None:
    """Per-file change records for rename/delete detection (#314).

    Returns a list of ``{"status", "path", "old_path"}`` where status is
    one of added|removed|modified|renamed. ``old_path`` is the previous
    filename for renames, else None. Returns None on truncation — the
    caller MUST then skip lifecycle detection (acting on a partial diff
    could wrongly move/destroy a workspace).
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}",
        token,
        conn=conn,
    )
    resp.raise_for_status()
    files = resp.json().get("files", [])
    if len(files) >= 300:
        return None
    out: list[dict[str, str | None]] = []
    for f in files:
        status = {"added": "added", "removed": "removed", "renamed": "renamed"}.get(
            f.get("status", "modified"), "modified"
        )
        out.append(
            {
                "status": status,
                "path": f["filename"],
                "old_path": f.get("previous_filename") if status == "renamed" else None,
            }
        )
    return out


async def list_repo_tree(conn: VCSConnection, owner: str, repo: str, ref: str) -> list[str] | None:
    """List every file path in the repo at `ref`.

    Used by the autodiscovery initial-scan path (#309): when a rule is
    first created or re-enabled, the poll cycle does a one-time full-tree
    walk so existing matching directories get workspaces without waiting
    for someone to touch each one.

    Returns None when GitHub truncates the tree (>100k entries or
    >7 MB) — callers should treat that as "can't backfill this repo
    via tree API" and fall back to a manual scan when we have one.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    # `GET /repos/{owner}/{repo}/git/trees/{ref}?recursive=1` returns
    # every blob path in one call. GitHub caps at 100k entries / 7 MB and
    # sets `truncated: true` if it had to stop short.
    resp = await _github_request(
        "GET",
        # The ref is encoded whole: a branch name may hold `/`, `#` or `?`.
        f"{api_url}/repos/{owner}/{repo}/git/trees/{url_quote(ref, safe='')}?recursive=1",
        token,
        conn=conn,
    )
    resp.raise_for_status()

    data = resp.json()
    if data.get("truncated"):
        logger.warning(
            "GitHub tree response truncated — autodiscovery initial scan will be incomplete",
            owner=owner,
            repo=repo,
            ref=ref,
        )
        return None
    return [entry["path"] for entry in data.get("tree", []) if entry.get("type") == "blob"]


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
    """Post a commit status to GitHub.

    Args:
        state: One of pending, success, failure, error.
        description: Max 140 chars.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    body: dict[str, str] = {
        "state": state,
        "description": description[:140],
        "context": context,
    }
    if target_url:
        body["target_url"] = target_url

    # Commit status is idempotent in practice — GitHub keeps only the
    # latest status per (sha, context), so replaying the same body just
    # re-asserts what we meant. Opt in to 5xx retry so a transient 502
    # doesn't leave a PR check stuck on an older state.
    resp = await _github_request(
        "POST",
        f"{api_url}/repos/{owner}/{repo}/statuses/{sha}",
        token,
        json=body,
        retry_5xx=True,
        conn=conn,
    )
    resp.raise_for_status()

    logger.debug(
        "GitHub commit status posted",
        owner=owner,
        repo=repo,
        sha=sha[:8],
        state=state,
    )


async def create_pr_comment(
    conn: VCSConnection, owner: str, repo: str, pr_number: int, body: str
) -> int:
    """Create a comment on a PR. Returns the comment ID."""
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "POST",
        f"{api_url}/repos/{owner}/{repo}/issues/{pr_number}/comments",
        token,
        json={"body": body},
        conn=conn,
    )
    resp.raise_for_status()
    return resp.json()["id"]


async def update_pr_comment(
    conn: VCSConnection, owner: str, repo: str, comment_id: int, body: str
) -> None:
    """Update an existing PR comment."""
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "PATCH",
        f"{api_url}/repos/{owner}/{repo}/issues/comments/{comment_id}",
        token,
        json={"body": body},
        conn=conn,
    )
    resp.raise_for_status()


# GitHub's reactions API takes a CLOSED set of names, and it is not the set
# GitLab's award-emoji API takes. Documented at
# https://docs.github.com/en/rest/reactions/reactions, confirmed against the
# live docs: `+1`, `-1`, `laugh`, `confused`, `heart`, `hooray`, `rocket`,
# `eyes` — and nothing else.
GITHUB_REACTION_CONTENTS = frozenset(
    {"+1", "-1", "laugh", "confused", "heart", "hooray", "rocket", "eyes"}
)

# Terrapod's provider-neutral emoji vocabulary is GitLab's spelling, because
# GitLab's award-emoji API is the one that takes names for all of them. The two
# APIs agree on `eyes` and disagree on the thumbs, so only the thumbs need
# translating here (#2350).
#
# They were sent to GitHub unmapped for several releases. The failure was
# invisible from the outside and nearly invisible from the inside: GitHub 422s
# the name, `_react` swallows the exception by design (an acknowledgement must
# never be the thing that stops a command running), so the 👍/👎 on a finished
# command simply never appeared while 👀 did.
_GITHUB_REACTION_CONTENT = {
    "thumbsup": "+1",
    "thumbsdown": "-1",
}


def github_reaction_content(content: str) -> str:
    """Translate a provider-neutral emoji name into GitHub's own spelling.

    Refuses a name GitHub cannot take rather than posting it and relying on
    the 422 — the caller swallows errors, so an unmappable name would be
    silently dropped exactly as the thumbs were.
    """
    mapped = _GITHUB_REACTION_CONTENT.get(content, content)
    if mapped not in GITHUB_REACTION_CONTENTS:
        raise ValueError(
            f"GitHub does not accept the reaction {content!r}; "
            f"accepted contents are {sorted(GITHUB_REACTION_CONTENTS)}"
        )
    return mapped


async def add_comment_reaction(
    conn: VCSConnection, owner: str, repo: str, comment_id: int, content: str
) -> int:
    """React to a PR comment. Returns the reaction ID, for later removal.

    `content` is the provider-neutral name; it is translated to GitHub's
    spelling here, at the boundary that knows GitHub's dialect.

    PR comments are Issues-API objects on GitHub, so this needs the same
    permission the App already holds to post them — reacting adds no new
    permission requirement over answering.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "POST",
        f"{api_url}/repos/{owner}/{repo}/issues/comments/{comment_id}/reactions",
        token,
        json={"content": github_reaction_content(content)},
        conn=conn,
    )
    resp.raise_for_status()
    return resp.json()["id"]


async def remove_comment_reaction(
    conn: VCSConnection, owner: str, repo: str, comment_id: int, reaction_id: int
) -> None:
    """Remove one of our own reactions from a PR comment."""
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "DELETE",
        f"{api_url}/repos/{owner}/{repo}/issues/comments/{comment_id}/reactions/{reaction_id}",
        token,
        conn=conn,
    )
    resp.raise_for_status()


async def list_pr_comments(
    conn: VCSConnection, owner: str, repo: str, pr_number: int
) -> list[dict]:
    """List comments on a PR. Used for marker-based comment lookup."""
    token = await _api_call_token(conn)
    api_url = _api_url(conn)

    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/issues/{pr_number}/comments",
        token,
        params={"per_page": 100},
        conn=conn,
    )
    resp.raise_for_status()
    return resp.json()


# ── Apply-then-merge surface (#282) ─────────────────────────────────────


# GitHub `mergeable_state` values that we treat as "blocked". `clean` and
# `has_hooks` are the green-light states. `unstable` means non-blocking
# status checks are failing (e.g. CodeQL not required by protection) —
# we allow apply since branch protection doesn't reject.
# Documentation: https://docs.github.com/en/graphql/reference/enums#mergestatestatus
_GITHUB_BLOCKING_STATES = frozenset({"dirty", "blocked", "behind"})
_GITHUB_MERGEABLE_STATES = frozenset({"clean", "has_hooks", "unstable"})


async def get_pull_request(
    conn: VCSConnection, owner: str, repo: str, pr_number: int
) -> PullRequest | None:
    """Fetch a single PR's current state."""
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    resp = await _github_request(
        "GET", f"{api_url}/repos/{owner}/{repo}/pulls/{pr_number}", token, conn=conn
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    pr = resp.json()
    return PullRequest(
        number=pr["number"],
        head_sha=pr["head"]["sha"],
        head_ref=pr["head"]["ref"],
        title=pr["title"],
        from_fork=_is_fork(pr),
        draft=bool(pr.get("draft", False)),
        author_login=(pr.get("user") or {}).get("login", ""),
        author_user_id=str((pr.get("user") or {}).get("id") or ""),
        state=pr.get("state", ""),
        merged=bool(pr.get("merged", False) or pr.get("merged_at")),
        base_ref=(pr.get("base") or {}).get("ref", ""),
    )


async def get_pull_request_mergeability(
    conn: VCSConnection, owner: str, repo: str, pr_number: int
) -> MergeabilityStatus:
    """Apply-gate query.

    GitHub computes `mergeable` asynchronously after a push — it returns
    `null` until the check completes (typically <2s). We surface that as
    `unknown=True` so the caller can retry rather than treating it as a
    permanent block.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    resp = await _github_request(
        "GET", f"{api_url}/repos/{owner}/{repo}/pulls/{pr_number}", token, conn=conn
    )
    resp.raise_for_status()
    pr = resp.json()
    if pr.get("draft", False):
        return MergeabilityStatus(
            mergeable=False,
            state="draft",
            reason="Pull request is in draft state; convert to ready for review first.",
        )
    if pr.get("state") != "open":
        return MergeabilityStatus(
            mergeable=False,
            state=pr.get("state", "unknown"),
            reason=f"Pull request is {pr.get('state')}.",
        )
    mergeable = pr.get("mergeable")
    state = pr.get("mergeable_state", "unknown")
    if mergeable is None:
        return MergeabilityStatus(
            mergeable=False,
            state=state,
            reason="GitHub is still computing mergeability; retry shortly.",
            unknown=True,
        )
    if not mergeable or state in _GITHUB_BLOCKING_STATES:
        reasons = {
            "dirty": "Merge conflicts; resolve and push.",
            "blocked": "Branch protection requirements not met (review, status checks, or code owner approval).",
            "behind": "Branch is behind the base; rebase or merge the base in.",
        }
        return MergeabilityStatus(
            mergeable=False,
            state=state,
            reason=reasons.get(state, f"GitHub reports mergeable_state={state}."),
        )
    if state not in _GITHUB_MERGEABLE_STATES:
        # New / unknown state — be conservative and block, surface the raw state.
        return MergeabilityStatus(
            mergeable=False,
            state=state,
            reason=f"Unrecognised mergeable_state '{state}'.",
        )
    return MergeabilityStatus(mergeable=True, state=state, reason="")


async def merge_pull_request(
    conn: VCSConnection,
    owner: str,
    repo: str,
    pr_number: int,
    strategy: str,
    commit_title: str = "",
    commit_message: str = "",
    *,
    sha: str = "",
) -> PRMergeResult:
    """Merge a PR via GitHub's merge API.

    Strategy maps:
      - merge → `merge_method=merge`
      - squash → `merge_method=squash`
      - rebase → `merge_method=rebase`

    422 = "PR is not mergeable" per GitHub's own gate. 405 = "merge method
    not allowed by repo settings" (e.g. repo disables squash). Both come
    back as `merged=False` with the provider's error message in
    `error_reason`. A non-empty `sha` pins the merge to that head, and a
    head that has moved since comes back the same way as a 409.
    """
    if strategy not in ("merge", "squash", "rebase"):
        return PRMergeResult(merged=False, error_reason=f"invalid strategy {strategy!r}")
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    payload: dict = {"merge_method": strategy}
    if sha:
        payload["sha"] = sha
    if commit_title:
        payload["commit_title"] = commit_title
    if commit_message:
        payload["commit_message"] = commit_message
    resp = await _github_request(
        "PUT",
        f"{api_url}/repos/{owner}/{repo}/pulls/{pr_number}/merge",
        token,
        json=payload,
        conn=conn,
    )
    if resp.status_code == 200:
        body = resp.json()
        return PRMergeResult(
            merged=bool(body.get("merged")),
            sha=body.get("sha", ""),
            message=body.get("message", ""),
        )
    # GitHub returns the rejection reason in the body's `message`.
    try:
        msg = resp.json().get("message", resp.text)
    except Exception:
        msg = resp.text
    return PRMergeResult(merged=False, error_reason=f"{resp.status_code}: {msg}")


async def list_pr_comments_typed(
    conn: VCSConnection,
    owner: str,
    repo: str,
    pr_number: int,
    since: str | None = None,
) -> list[PRComment]:
    """List PR comments, typed for the comment-dispatch path.

    Distinct from the legacy `list_pr_comments` (returns raw dicts) which
    other callers — notification dispatcher, status-comment lookup —
    still use.
    """
    token = await _api_call_token(conn)
    api_url = _api_url(conn)
    params: dict = {"per_page": 100, "sort": "updated", "direction": "asc"}
    if since:
        params["since"] = since
    resp = await _github_request(
        "GET",
        f"{api_url}/repos/{owner}/{repo}/issues/{pr_number}/comments",
        token,
        params=params,
        conn=conn,
    )
    resp.raise_for_status()
    out: list[PRComment] = []
    for c in resp.json():
        user = c.get("user") or {}
        out.append(
            PRComment(
                id=str(c["id"]),
                body=c.get("body") or "",
                author_login=user.get("login", ""),
                author_user_id=str(user.get("id", "")),
                created_at=c.get("created_at", ""),
                updated_at=c.get("updated_at", ""),
            )
        )
    return out


# ── Repositories and the installation's listing (#1620) ──────────────────


def repository_ref(data: dict) -> RepositoryRef:
    """A repository from GitHub's JSON, in the provider-neutral shape."""
    owner = data.get("owner") or {}
    return RepositoryRef(
        id=str(data.get("id") or ""),
        path=data.get("full_name") or "",
        url=data.get("html_url") or "",
        default_branch=data.get("default_branch") or "",
        owner=owner.get("login") or "",
        owner_id=str(owner.get("id") or ""),
        archived=bool(data.get("archived")),
        fork=bool(data.get("fork")),
        disabled=bool(data.get("disabled")),
        # GitHub has no emptiness flag, and `size` is no substitute: it is
        # computed asynchronously and stays 0 for a while after a repository's
        # first push. Taking 0 as empty marked every freshly created repository
        # empty, and an empty row is retried only when `pushed_at` moves, so a
        # new repository pushed once never registered its modules. An empty
        # repository has no branch head instead, which the scan reports as
        # `no-branch` and retries on the next push.
        empty=False,
        change_marker=data.get("pushed_at") or "",
        created_at=parse_timestamp(data.get("created_at")),
    )


async def _get_or_none(conn: VCSConnection, path: str) -> dict | None:
    """GET an API path: the JSON, None on 404, raising on any other failure."""
    token = await _api_call_token(conn)
    resp = await _github_request("GET", f"{_api_url(conn)}{path}", token, conn=conn)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


async def get_repository(conn: VCSConnection, owner: str, repo: str) -> dict | None:
    """A repository by `owner/repo`; None when it does not exist or the
    installation cannot see it."""
    return await _get_or_none(
        conn, f"/repos/{url_quote(owner, safe='')}/{url_quote(repo, safe='')}"
    )


async def get_repository_by_id(conn: VCSConnection, repo_id: str) -> dict | None:
    """A repository by its id, which survives a rename or a transfer."""
    return await _get_or_none(conn, f"/repositories/{url_quote(str(repo_id), safe='')}")


async def get_account(conn: VCSConnection, login: str) -> dict | None:
    """A user or organization account by login."""
    return await _get_or_none(conn, f"/users/{url_quote(login, safe='')}")


_GITHUB_ACCOUNT_KINDS = {"User": "user", "Bot": "bot", "Organization": "organization"}


async def lookup_user(conn: VCSConnection, login: str) -> VCSAccount | None:
    """`get_account` as a `VCSAccount`; None when the login names nothing."""
    data = await get_account(conn, login)
    if not data or data.get("id") is None:
        return None
    kind = str(data.get("type") or "")
    return VCSAccount(
        id=str(data["id"]),
        login=str(data.get("login") or ""),
        name=str(data.get("name") or ""),
        kind=_GITHUB_ACCOUNT_KINDS.get(kind, kind.lower()),
        avatar_url=str(data.get("avatar_url") or ""),
    )


_LISTING_CACHE_TTL_SECONDS = 24 * 3600
_LISTING_PAGE_SIZE = 100


def _listing_cache_key(conn: VCSConnection, page: int) -> str:
    # Hash-tagged on the connection, like the rate-limit keys.
    return f"tp:gh_install_repos:{{{conn.id}}}:{page}"


async def _cached_listing_page(conn: VCSConnection, page: int) -> dict | None:
    try:
        from terrapod.redis.client import get_redis_client

        raw = await get_redis_client().get(_listing_cache_key(conn, page))
    except Exception:
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


async def _cache_listing_page(
    conn: VCSConnection, page: int, etag: str, refs: list[RepositoryRef], has_next: bool
) -> None:
    body = {
        "etag": etag,
        "next": has_next,
        "repositories": [
            {
                **dataclasses.asdict(r),
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in refs
        ],
    }
    try:
        from terrapod.redis.client import get_redis_client

        await get_redis_client().set(
            _listing_cache_key(conn, page), json.dumps(body), ex=_LISTING_CACHE_TTL_SECONDS
        )
    except Exception:
        logger.debug("Could not cache a GitHub repository listing page", exc_info=True)


def _refs_from_cache(cached: dict) -> list[RepositoryRef]:
    return [
        RepositoryRef(**{**r, "created_at": parse_timestamp(r.get("created_at"))})
        for r in cached.get("repositories") or []
    ]


async def list_installation_repositories(
    conn: VCSConnection, *, max_repositories: int
) -> RepositoryListing:
    """Every repository the connection's App installation can see.

    Respects the installation's "selected repositories". Paginated, stopping
    at `max_repositories` (the listing is then marked incomplete). Each page
    is fetched conditionally with the ETag of the last copy, cached in Redis:
    GitHub does not charge a 304 against the rate limit, so an unchanged
    listing costs nothing. The cache is best-effort; without it every page is
    fetched in full. Raises on a provider error.
    """
    token = await _api_call_token(conn)
    url = f"{_api_url(conn)}/installation/repositories"
    refs: list[RepositoryRef] = []
    page = 1
    while True:
        cached = await _cached_listing_page(conn, page)
        headers = {"If-None-Match": cached["etag"]} if cached and cached.get("etag") else {}
        resp = await _github_request(
            "GET",
            url,
            token,
            conn=conn,
            params={"per_page": _LISTING_PAGE_SIZE, "page": page},
            headers=headers,
        )
        if resp.status_code == 304 and cached:
            items = _refs_from_cache(cached)
            has_next = bool(cached.get("next"))
        else:
            resp.raise_for_status()
            items = [repository_ref(r) for r in resp.json().get("repositories") or []]
            has_next = "next" in resp.links
            etag = resp.headers.get("etag")
            if etag:
                await _cache_listing_page(conn, page, etag, items, has_next)
        for item in items:
            if len(refs) >= max_repositories:
                return RepositoryListing(refs, complete=False)
            refs.append(item)
        if not has_next:
            return RepositoryListing(refs, complete=True)
        page += 1


def parse_repo_url(repo_url: str) -> tuple[str, str] | None:
    """Parse a GitHub repo URL into (owner, repo).

    Supports:
      - https://github.com/owner/repo
      - https://github.com/owner/repo.git
      - git@github.com:owner/repo.git

    Returns None if the URL can't be parsed.
    """
    url = repo_url.strip()

    # SSH format: git@github.com:owner/repo.git
    if url.startswith("git@"):
        try:
            _, path = url.split(":", 1)
            path = path.removesuffix(".git")
            parts = path.split("/")
            if len(parts) == 2:
                return parts[0], parts[1]
        except ValueError:
            pass
        return None

    # HTTPS format: https://github.com/owner/repo[.git]
    url = url.removesuffix(".git")
    # Strip protocol and host
    for prefix in ("https://github.com/", "http://github.com/"):
        if url.startswith(prefix):
            path = url.removeprefix(prefix)
            parts = path.split("/")
            if len(parts) >= 2:
                return parts[0], parts[1]
            return None

    # GitHub Enterprise: strip host and take first two path segments
    if "://" in url:
        path = url.split("://", 1)[1]
        # Remove hostname
        parts = path.split("/", 1)
        if len(parts) == 2:
            remaining = parts[1].split("/")
            if len(remaining) >= 2:
                return remaining[0], remaining[1]

    return None


async def actor_has_push_access(
    conn: VCSConnection, owner: str, repo: str, login: str
) -> bool | None:
    """Whether `login` may push to `owner/repo`.

    True when they can, False when they definitively cannot, and **None when
    we could not establish it** — a transport error, a rate limit, a response
    shape we do not recognise. The caller decides what to do with None; the
    command dispatcher refuses, because an authorization check that cannot
    answer must not be read as a yes.

    `GET /repos/{o}/{r}/collaborators/{u}/permission` answers for the
    effective permission, so an organisation member who gets write through a
    team is covered without enumerating teams. It needs no permission beyond
    the `metadata: read` every installation grants, which matters: this runs
    on every comment command, and an App that could not call it would turn a
    new authorization check into a total outage of the comment surface.

    A 404 is a definitive no, not an error. GitHub answers 404 both for a user
    who is not a collaborator and for a repository the installation cannot
    see; neither is a person who may push to a repository Terrapod runs
    applies against.

    **An approver list naming TEAMS cannot be built on this, and the reason is
    the permission rather than the endpoint (#2707).** Resolving team
    membership needs the organization `members` permission, which the App does
    not request. That is not a question of whether a granted permission
    suffices: it is a new permission, and GitHub's own documentation on
    approving updated permissions says each installation must approve one
    before the App may use it -- until then *"the GitHub App will still retain
    its current permissions"*. Documentation-derived; nobody has run it against
    a real installation. So such a feature would not reach an existing
    installation on upgrade and would have to keep working, visibly degraded,
    until somebody with admin on that account acted. Explicit logins need none
    of this, which is why they are the part that works on any permission set
    and on GitLab.
    """
    if not login:
        return False
    try:
        token = await _api_call_token(conn)
        resp = await _github_request(
            "GET",
            f"{_api_url(conn)}/repos/{url_quote(owner, safe='')}/{url_quote(repo, safe='')}"
            f"/collaborators/{url_quote(login, safe='')}/permission",
            token,
            conn=conn,
        )
    except Exception as e:
        logger.warning(
            "could not establish push access",
            repo=f"{owner}/{repo}",
            login=login,
            error=repr(e),
        )
        return None
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        logger.warning(
            "could not establish push access",
            repo=f"{owner}/{repo}",
            login=login,
            status=resp.status_code,
        )
        return None
    try:
        body = resp.json()
    except Exception:
        return None
    # `user.permissions.push` is the authoritative boolean. The flat
    # `permission` string is read only as a fallback, and `maintain` is in the
    # list on purpose: it carries push and is absent from the three-value
    # vocabulary (`admin`/`write`/`read`) the string field was documented with,
    # so matching on the string alone would lock out a maintainer.
    perms = (body.get("user") or {}).get("permissions")
    if isinstance(perms, dict) and "push" in perms:
        return bool(perms["push"])
    named = body.get("permission")
    if isinstance(named, str):
        return named in ("admin", "maintain", "write")
    return None
