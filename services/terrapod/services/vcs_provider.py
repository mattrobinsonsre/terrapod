"""VCS provider abstraction.

Defines the VCSProvider protocol that GitHub and GitLab implementations
conform to. The poller works against this interface, not specific providers.

Also provides dispatch helpers (parse_repo_url, get_branch_sha, etc.) that
route to the correct provider based on conn.provider. All pollers should
use these rather than duplicating if/elif chains.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import urlsplit

from terrapod.db.models import VCSConnection
from terrapod.logging_config import get_logger

_logger = get_logger(__name__)


@dataclass(frozen=True)
class RepositoryRef:
    """One repository as a provider's repository listing reports it (#1620).

    The common shape of a GitHub installation repository and a GitLab group
    project, so org-wide module autodiscovery works against either. `owner`
    is the namespace path (a GitHub account, or a GitLab group's full path)
    and `owner_id` its provider id. `change_marker` is the provider's "this
    repository changed" timestamp, as reported: GitHub's `pushed_at`, GitLab's
    `last_activity_at`.
    """

    id: str
    path: str
    url: str
    default_branch: str = ""
    owner: str = ""
    owner_id: str = ""
    archived: bool = False
    fork: bool = False
    disabled: bool = False
    empty: bool = False
    change_marker: str = ""
    created_at: datetime | None = None

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class RepositoryListing:
    """A namespace's repositories. `complete` is False when the listing
    stopped short — at the repository cap, or on an error partway — so that
    nothing may be concluded from a repository's absence."""

    repositories: list[RepositoryRef]
    complete: bool


def parse_timestamp(value: object) -> datetime | None:
    """A provider's ISO-8601 timestamp, or None when absent or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class PullRequest:
    """Minimal PR/MR representation shared across providers."""

    __slots__ = (
        "number",
        "head_sha",
        "head_ref",
        "title",
        "draft",
        "author_login",
        "author_user_id",
        "state",
        "merged",
        "from_fork",
        "base_ref",
    )

    def __init__(
        self,
        number: int,
        head_sha: str,
        head_ref: str,
        title: str,
        *,
        from_fork: bool,
        draft: bool = False,
        author_login: str = "",
        author_user_id: str = "",
        state: str = "",
        merged: bool = False,
        base_ref: str = "",
    ) -> None:
        self.number = number
        self.head_sha = head_sha
        self.head_ref = head_ref
        self.title = title
        self.draft = draft
        self.author_login = author_login
        # The provider's immutable numeric id; empty when the provider did not say.
        self.author_user_id = author_user_id
        # `state` is provider-native ("open"/"closed" for GitHub;
        # "opened"/"closed"/"merged"/"locked" for GitLab). `merged` is
        # the normalised "did this PR/MR actually merge?" — used by the
        # autodiscovery orphan reconciler to tell a merged origin PR
        # (workspace graduated) from a closed-unmerged one (orphan).
        self.state = state
        self.merged = merged
        # Whether the head came from a different repository than the base —
        # a fork on GitHub, a different source project on GitLab.
        #
        # Keyword-only and REQUIRED, with no default, deliberately. A fork
        # author has no write access to the base repository and cannot merge,
        # so a speculative plan is the only way their code ever executes with
        # the workspace's credentials. That makes this a trust boundary, and a
        # trust flag that defaults to "trusted" when a construction site forgets
        # it fails open silently. Requiring it means a new provider, or a new
        # path within an existing one, cannot omit it by accident — the same
        # reasoning as the optional-parameter trap recorded in AGENTS.md.
        self.from_fork = from_fork
        # The branch this PR/MR targets — GitHub's `base.ref`, GitLab's
        # `target_branch`. Populated on every construction site, not just the
        # one that needs it: a half-populated field reads as "this PR targets
        # no branch", and the caller that filters on it (#2349) would then
        # quietly consider nothing.
        self.base_ref = base_ref


@dataclass(frozen=True)
class OpenPullRequests:
    """Every open PR/MR on a repository, whatever branch it targets.

    `complete` is False when the walk stopped short at the page cap, so that
    **nothing may be concluded from a PR's absence**, in the spirit of
    `RepositoryListing` above.

    Unlike that type, the cap is the ONLY way to get `complete=False` here: a
    provider error mid-walk propagates and abandons the whole poll rather than
    yielding a partial listing. An earlier version of this docstring said "or
    on an error partway", which was not implemented — and the obvious reading
    of it is the dangerous one, since catching the error and returning
    `complete=True` would hand the reconciler a half-walked list to conclude
    from. If that path is ever wanted it must set `complete=False`.

    That caution is load-bearing rather than general here. The caller closes a
    `PRSession` on absence and cancels its runs (#2349), so reconciling
    against a truncated listing would close live sessions and cancel work
    somebody is waiting for — a quieter instance of the very defect this type
    was introduced to fix.
    """

    prs: list[PullRequest]
    complete: bool


@dataclass(frozen=True)
class MergeabilityStatus:
    """Result of a "can this PR be merged right now?" check.

    `mergeable` is the boolean we gate the apply on. `state` is the
    provider-native string surfaced verbatim on the PR comment so users
    see the same language their VCS uses (`dirty`, `blocked`, `behind`,
    `mergeable`, `unknown`, etc.). `reason` is a human-readable summary
    we synthesise from the provider response — used when the PR comment
    needs more than the bare state string (e.g. "blocked: review
    required by branch protection").

    `unknown=True` means the provider has not yet computed mergeability
    (GitHub returns `mergeable: null` briefly after a push). Callers
    should retry rather than treating this as "blocked".
    """

    mergeable: bool
    state: str
    reason: str
    unknown: bool = False


@dataclass(frozen=True)
class VCSAccount:
    """A VCS account as the provider reports it: `id` is the immutable numeric id; `kind`
    is `user`, `bot`, `organization` or `unknown` (not shown to be a person)."""

    id: str
    login: str
    name: str
    kind: str
    avatar_url: str

    @property
    def is_person(self) -> bool:
        return self.kind == "user"


_DEFAULT_IDENTITY_HOSTS = {"github": "github.com", "gitlab": "gitlab.com"}
# github.com's API host names the same accounts as github.com.
_IDENTITY_HOST_ALIASES = {"api.github.com": "github.com"}
_DEFAULT_PORTS = {"https": 443, "http": 80}


def identity_host(conn: VCSConnection) -> str:
    """The host a VCS account lives on: lowercased hostname[:port] of the
    connection's server URL, or the provider default. Empty when unknown."""
    raw = (conn.server_url or "").strip()
    if not raw:
        return _DEFAULT_IDENTITY_HOSTS.get(conn.provider, "")
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    try:
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme):
        host = f"{host}:{port}"
    return _IDENTITY_HOST_ALIASES.get(host, host)


@dataclass(frozen=True)
class PRComment:
    """A comment on a PR/MR (the conversational kind, not a code review)."""

    id: str  # provider-side comment id, as a string for cross-provider portability
    body: str
    author_login: str
    author_user_id: str
    created_at: str  # ISO 8601
    updated_at: str


@dataclass(frozen=True)
class PRMergeResult:
    """Outcome of a merge attempt. `merged=True` means the API confirmed merge.

    `message` is the provider-side response message (typically the
    commit message GitHub used). `error_reason` is set when `merged=False`
    and contains the provider's rejection reason, surfaced verbatim.
    """

    merged: bool
    sha: str = ""
    message: str = ""
    error_reason: str = ""


class VCSProvider(Protocol):
    """Interface for VCS provider operations.

    Each method receives the VCSConnection so it can resolve auth
    (GitHub installation token, GitLab PAT, etc.) without global state.
    """

    async def get_branch_sha(
        self, conn: VCSConnection, owner: str, repo: str, branch: str
    ) -> str | None:
        """Get HEAD commit SHA for a branch. Returns None if not found."""
        ...

    async def get_default_branch(self, conn: VCSConnection, owner: str, repo: str) -> str | None:
        """Get the repository's default branch name."""
        ...

    async def download_archive(self, conn: VCSConnection, owner: str, repo: str, ref: str) -> bytes:
        """Download repository tarball at a given ref."""
        ...

    async def list_open_prs(
        self, conn: VCSConnection, owner: str, repo: str, base_branch: str
    ) -> list[PullRequest]:
        """List open PRs/MRs targeting the given base branch."""
        ...

    async def get_changed_files(
        self, conn: VCSConnection, owner: str, repo: str, base_sha: str, head_sha: str
    ) -> list[str] | None:
        """Get list of file paths changed between two commits.

        Returns None if the response is truncated, signaling the caller
        should skip filtering and create the run unconditionally.
        """
        ...

    async def list_branches(
        self, conn: VCSConnection, owner: str, repo: str
    ) -> list[dict[str, str]]:
        """List repository branches. Returns [{"name": str, "sha": str}]."""
        ...

    async def list_tags(self, conn: VCSConnection, owner: str, repo: str) -> list[dict[str, str]]:
        """List repository tags. Returns [{"name": str, "sha": str}]."""
        ...

    def parse_repo_url(self, repo_url: str) -> tuple[str, str] | None:
        """Parse a repo URL into (owner/namespace, repo). Returns None if unparseable."""
        ...

    # ── Apply-then-merge surface (#282) ─────────────────────────────────

    async def get_pull_request(
        self, conn: VCSConnection, owner: str, repo: str, pr_number: int
    ) -> PullRequest | None:
        """Fetch a single PR/MR's current state (including draft flag).

        Used when we have a PR number from a webhook event and need its
        current state. Returns None if not found.
        """
        ...

    async def is_mergeable(
        self, conn: VCSConnection, owner: str, repo: str, pr_number: int
    ) -> MergeabilityStatus:
        """Check whether a PR/MR is currently mergeable per the VCS provider.

        This is the apply gate for apply-then-merge mode — branch
        protection, required reviews, status checks, draft state, etc.
        are all the VCS provider's domain. We surface its decision
        verbatim.
        """
        ...

    async def merge_pull_request(
        self,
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
        """Merge a PR/MR via the provider's merge API.

        `strategy` is one of `merge` / `squash` / `rebase`. Failure
        modes (conflicts, protection rules) come back as
        `merged=False` with `error_reason` populated. A non-empty `sha`
        pins the merge to that head; if the head has moved, the provider
        refuses it (409) and it comes back the same way.
        """
        ...

    async def list_pr_comments(
        self,
        conn: VCSConnection,
        owner: str,
        repo: str,
        pr_number: int,
        since: str | None = None,
    ) -> list[PRComment]:
        """List conversational comments on a PR/MR.

        `since` is an ISO 8601 timestamp; the provider filters server-
        side where supported (`?sort=asc&order_by=updated_at` for
        GitLab; `?since=` for GitHub). Caller is responsible for
        client-side de-duplication via `PRSession.last_processed_comment_id`.
        """
        ...

    async def post_pr_comment(
        self,
        conn: VCSConnection,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
    ) -> str:
        """Post a new conversational comment on a PR/MR.

        Returns the provider-side comment id (stringified for
        portability). Used for the announcement comment when a Terrapod
        UI user clicks "Confirm and Apply".
        """
        ...

    async def update_pr_comment(
        self,
        conn: VCSConnection,
        owner: str,
        repo: str,
        comment_id: str,
        body: str,
    ) -> None:
        """Update (edit-in-place) the body of an existing PR comment.

        Used by the status-comment surface so the same comment is
        re-rendered on every state transition rather than appending a
        new comment per update.
        """
        ...


# ── Provider dispatch helpers ──────────────────────────────────────────────
#
# Centralized dispatch so pollers don't duplicate if/elif chains.
# Adding a new provider requires extending these functions (and the
# Protocol above).


def parse_repo_url(conn: VCSConnection, repo_url: str) -> tuple[str, str] | None:
    """Parse a repo URL using the appropriate provider parser."""
    from terrapod.services import github_service, gitlab_service

    if conn.provider == "gitlab":
        return gitlab_service.parse_repo_url(repo_url)
    if conn.provider == "github":
        return github_service.parse_repo_url(repo_url)
    _logger.warning(
        "Unknown VCS provider, cannot parse repo URL",
        provider=conn.provider,
        connection_id=str(conn.id),
    )
    return None


def repo_path(conn: VCSConnection, repo_url: str) -> str | None:
    """`owner/name` for a repo URL, in the form `PRSession.repo` stores.

    One producer, because `PRSession.repo` is written as exactly this, from
    exactly this parser -- the poller passes `f"{owner}/{repo}"` from
    `parse_repo_url` into `_upsert_pr_session`. Two separate modules then
    resolved a session from a workspace and *both* omitted the column
    entirely (#2199), so the derivation lives here rather than being spelled
    out at each call site.

    Not a suffix match against the URL, which is the tempting shortcut
    because `_collect_rows` filters workspaces with
    `Workspace.vcs_repo_url.endswith(sess.repo)`. That direction is
    ambiguous for a GitLab nested group: a URL ending `/group/sub/proj`
    suffix-matches both `sub/proj` and `group/sub/proj`, so it can select the
    wrong row for the same reason the missing predicate did. Equality on the
    parsed pair is exact against `uq_pr_session`.

    `None` when the URL cannot be parsed -- the caller must then refuse to
    resolve rather than fall back to a broader predicate, since a broader
    predicate is the defect.
    """
    pair = parse_repo_url(conn, repo_url)
    if pair is None:
        return None
    owner, name = pair
    return f"{owner}/{name}"


def workspace_repo_is(ws, repo: str) -> bool:
    """Whether a workspace's VCS URL names exactly `repo` (`owner/name`).

    The predicate four queries needed and none of them had. They each filtered
    `Workspace.vcs_repo_url.endswith(sess.repo)` in SQL, and `repo_path` above
    strips `.git` before parsing -- so for a workspace configured with the clone
    URL GitHub hands out, `https://host/acme/infra.git`, the stored URL does not
    end with `acme/infra` and every one of those queries silently returned
    nothing. The symptoms were an auto-merge that never fired, a status comment
    with no workspace rows, and a closed PR whose runs were never cancelled --
    the last of which holds the workspace lock against every other PR.

    It is also unanchored in the other direction: a URL ending `/xacme/infra`
    suffix-matches `acme/infra`.

    This is a Python predicate rather than a SQL clause because the parser is
    Python; callers narrow in SQL by connection and then filter with this.

    `False` when the URL will not parse or the workspace has no connection --
    the caller must refuse rather than widen, since a broader predicate is the
    defect (#2199).
    """
    conn = getattr(ws, "vcs_connection", None)
    if conn is None:
        return False
    return repo_path(conn, ws.vcs_repo_url or "") == repo


async def get_branch_sha(conn: VCSConnection, owner: str, repo: str, branch: str) -> str | None:
    """Get branch HEAD SHA via the appropriate provider."""
    from terrapod.services import github_service, gitlab_service

    if conn.provider == "gitlab":
        return await gitlab_service.get_branch_sha(conn, owner, repo, branch)
    return await github_service.get_repo_branch_sha(conn, owner, repo, branch)


async def get_default_branch(conn: VCSConnection, owner: str, repo: str) -> str | None:
    """Get the repository's default branch name."""
    from terrapod.services import github_service, gitlab_service

    if conn.provider == "gitlab":
        return await gitlab_service.get_default_branch(conn, owner, repo)
    return await github_service.get_repo_default_branch(conn, owner, repo)


async def download_archive(conn: VCSConnection, owner: str, repo: str, ref: str) -> bytes:
    """Download repository tarball at a given ref.

    GHSA-v8g7-pqrj-8mcm. The allowlist is enforced HERE, at the point the credential
    is actually used, as well as at every path that accepts a repository URL. The
    accepting paths are where an operator gets a useful error; this is what makes the
    control true of the clone itself.

    It was not enough to check only the accepting paths. A URL set while a connection
    was wide keeps being cloned after the connection is narrowed, and the workspace
    poller clones *before* anything a run would check — so the credential had already
    read the out-of-scope repository by the time the config fetch refused the run. The
    documentation described a narrower residual gap than existed.
    """
    from terrapod.services import github_service, gitlab_service
    from terrapod.services.vcs_connection_rbac import (
        RepositoryNotAllowed,
        repository_pair_allowed,
    )

    if not repository_pair_allowed(conn, owner, repo):
        raise RepositoryNotAllowed(
            f"VCS connection vcs-{getattr(conn, 'id', None)} is restricted to specific repositories and "
            f"{owner}/{repo} is not one of them, so its credential will not be used to "
            "clone it. Widen `allowed-repositories` on the connection, or clear it to "
            "allow any repository the credential can reach."
        )

    if conn.provider == "gitlab":
        return await gitlab_service.download_archive(conn, owner, repo, ref)
    return await github_service.download_repo_archive(conn, owner, repo, ref)


async def pull_requests_for_commit(
    conn: VCSConnection, owner: str, repo: str, sha: str
) -> list[int]:
    """The PR/MR numbers a commit belongs to (#1878).

    Unknown providers answer an empty list rather than falling through to
    GitHub, unlike the four helpers above. Those answer a question every
    provider has (what is this branch's HEAD); this one exists to attribute a
    merge, and attributing it to the wrong PR is worse than not attributing it.
    """
    from terrapod.services import github_service, gitlab_service

    if conn.provider == "gitlab":
        return await gitlab_service.pull_requests_for_commit(conn, owner, repo, sha)
    if conn.provider == "github":
        return await github_service.pull_requests_for_commit(conn, owner, repo, sha)
    _logger.warning("pull_requests_for_commit: unknown provider", provider=conn.provider)
    return []


async def lookup_account(conn: VCSConnection, login: str) -> VCSAccount | None:
    """The account a login names on this host, or None. An unknown provider is None:
    an id resolved on the wrong provider would link the wrong account."""
    from terrapod.services import github_service, gitlab_service

    if conn.provider == "github":
        return await github_service.lookup_user(conn, login)
    if conn.provider == "gitlab":
        return await gitlab_service.get_user_by_username(conn, login)
    return None
