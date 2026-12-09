"""Dispatcher for `terrapod ...` comments on PRs/MRs (#282 phase 4).

Receives parsed commands from the webhook receiver (or the poll-fallback
comment scanner) and routes them to the right action, recording the VCS actor
on whatever run/action it kicks off.

Being able to comment is NOT on its own authorization. Every command is
gated on the author having push access to the repository
(`vcs.require_push_permission_for_commands`, on by default), asked of the
provider at command time. Branch protection is still the gate on the apply
itself; this is the gate on who may ask for one — and on `terrapod unlock`,
which branch protection does not cover at all.

On top of push access, a commenter whose VCS account a Terrapod user has linked
(`vcs_identity_service.resolve_principal`, keyed on the provider's numeric id
only) acts as that user under the link's pin, and each verb is checked against
the capability its API twin checks. An unlinked commenter keeps push access
alone, unless `vcs.require_identity_mapping_for_commands` refuses them.

`terrapod override` is the exception both ways: it always needs a linked account
and never push access, since a security reviewer often has no write access.

Triggered task name: `vcs_comment_dispatch`.

Payload shape:
  {
    "connection_id": "<uuid>",        # VCSConnection.id
    "repo": "owner/name",
    "pr_number": 123,
    "comment_id": "987654321",        # provider-side, for dedup / audit
    "actor_login": "octocat",
    "actor_user_id": "12345",
    "sender_user_id": "12345",        # webhook only: who caused the event
    "edited": false,                  # webhook only: an `edited` event
    "body": "terrapod apply -W foo",
  }
"""

from __future__ import annotations

import html
import re
import unicodedata
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from terrapod.auth import capabilities as cap
from terrapod.db.models import PRSession, Run, VCSConnection, Workspace, now_utc
from terrapod.db.session import get_db_session
from terrapod.logging_config import get_logger
from terrapod.services import run_service, vcs_provider
from terrapod.services.audit_service import log_vcs_action
from terrapod.services.scheduler import enqueue_trigger
from terrapod.services.vcs_command_parser import Command, parse

if TYPE_CHECKING:
    from terrapod.api.dependencies import AuthenticatedUser

logger = get_logger(__name__)


# There is deliberately NO `_ROUTABLE_VERBS` here. It used to be a frozenset of
# the same five verbs as `vcs_command_parser._KNOWN_VERBS`, declared again in
# this module -- two producers of one rule, with nothing asserting they agreed.
# The parser's copy is the real one: it GATES on it, so a verb absent from it
# gets the usage table rather than being routed. This module's copy was read by
# nothing but its own tests, which is why CodeQL flagged it as unused four times
# over (#131, #459, #481, #686) and why four dismissals did not make it stop:
# each was bound to a line number the next edit moved, and the finding was
# correct every time.
#
# The gate that mattered now pins this module's `cmd.verb == "..."` chain
# against the PARSER's set, which is strictly stronger -- it closes the gap
# where a verb added to the parser alone was accepted and then silently
# dropped here, which no gate caught (#2751).
#
# `merge` is gone and must not return -- see `vcs_command_parser._KNOWN_VERBS`
# for why. Workspace-configured auto-merge is a different thing and is
# untouched: it fires from `vcs_auto_merge.handle_vcs_apply_completed` after a
# successful apply, only when a workspace sets `auto_merge`, and only when
# every affected workspace has met its gate.

#: Verbs the push-access gate does not apply to: `help` acts on nothing, and
#: `override` is authorized by the linked user's capabilities alone.
_PUSH_EXEMPT_VERBS = frozenset({"help", "override"})

# Kept in step with docs/vcs-workflows.md, which documents the same table.
_HELP_BODY = "\n".join(
    [
        "### Terrapod commands",
        "",
        "| Command | What it does |",
        "|---|---|",
        "| `terrapod plan` | Re-plan every workspace this PR affects |",
        "| `terrapod apply` | Apply the current planned run for every affected workspace |",
        "| `terrapod apply -W <workspace>` | Apply a single workspace |",
        "| `terrapod unlock` | Release the workspace lock if it is stuck |",
        "| `terrapod override [reason]` | Override the soft-failed gates holding every "
        + "affected workspace (a linked account only) |",
        "| `terrapod override -W <workspace> [reason]` | Override one workspace's |",
        "| `terrapod help` | This list |",
        "",
        # Explicit `+`, not adjacent string literals: inside a list the two
        # forms look identical, so a genuinely missing comma reads exactly
        # like a deliberate line-wrap. Saying which one this is costs a
        # character and removes the ambiguity for a reader and a scanner.
        "A command in a code-fenced block is ignored, so quoting one in a "
        + "discussion never triggers it.",
    ]
)


# Reasons a command is dropped. Each one answers the question the author is
# actually asking — "did you get it?" — and then says what to do about it.
# Silence cannot distinguish "not received" from "received and ignored", which
# is the complaint #1799 was opened about.
_NO_SESSION_BODY = (
    "**Terrapod** received this command, but it is not tracking this "
    "pull request, so there is nothing to run.\n\n"
    "That happens when no workspace in **apply-then-merge** mode plans "
    "against this repository and branch, or when the pull request was "
    "closed before the command arrived. Workspaces in the default "
    "merge-then-apply mode do not take commands — they plan on the pull "
    "request and apply after it merges.\n\n"
    "See [VCS workflows](https://github.com/mattrobinsonsre/terrapod/blob/main/docs/vcs-workflows.md)."
)

_NO_CANDIDATES_BODY = (
    "**Terrapod** received this command, but no **apply-then-merge** workspace "
    "is affected by this pull request, so there is nothing to run.\n\n"
    "Check that a workspace points at this repository and that its "
    "working directory matches a path this pull request changes."
)


_NO_PUSH_ACCESS_BODY = (
    "**Terrapod** received this command, but it only acts on commands from people "
    "who can push to this repository.\n\n"
    "`terrapod apply` applies real infrastructure changes and `terrapod unlock` "
    "releases a workspace lock, so being able to comment is not on its own "
    "enough. Ask someone with write access to run it, or have your access "
    "raised.\n\n"
    "See [VCS workflows](https://github.com/mattrobinsonsre/terrapod/blob/main/docs/vcs-workflows.md)."
)

_UNKNOWN_ACCESS_BODY = (
    "**Terrapod** received this command, but could not check whether you can push "
    "to this repository, so it did not run it.\n\n"
    "That is usually a transient provider error or a rate limit — comment "
    "again in a moment. If it persists, check the VCS connection on the "
    "Terrapod side."
)


def _no_workspace_body(name: str) -> str:
    return (
        f"**Terrapod** received this command, but no workspace named `{name}` is "
        "affected by this pull request.\n\n"
        "Check the spelling, and that the workspace is in **apply-then-merge** "
        "mode with a working directory this pull request touches. Omit "
        "`-W` to act on every affected workspace."
    )


def _usage_error_body(token: str) -> str:
    # `@` and format controls are dropped and every line separator becomes one
    # space, so the token can neither mention anyone nor reshape the reply.
    token = "".join(c for c in token if c != "@" and unicodedata.category(c) != "Cf")
    token = " ".join(token.split())
    shown = _inline_code(token[:60])
    return (
        f"This command was not run: Terrapod could not read `{shown}`.\n\n"
        "A workspace is selected with an ASCII `-W <workspace>` or "
        "`--workspace <workspace>`. A flag that cannot be read is refused "
        "rather than ignored, so a typo can never apply every workspace.\n\n"
        "Retype the command, for example `terrapod apply -W prod`."
    )


#: A flag, as every documented command's arguments are (`-W <workspace>`).
_FLAG = re.compile(r"^-{1,2}[A-Za-z]")


def _looks_like_a_command_attempt(raw: str) -> bool:
    """Whether an unrecognised line was plausibly aimed at Terrapod.

    The parser maps every unknown verb to `help`, so without this a comment
    that merely BEGINS with the word -- "terrapod is working well now" -- drew
    a twelve-line usage table onto someone's pull request, unprompted and with
    no way to switch it off (#1836).

    The test is: the verb stands alone, or is followed by a FLAG. That is what
    every documented command looks like (`terrapod apply -W web`), and it is
    the only signal that separates a typo from prose -- counting trailing
    tokens does not, because "working well now" is three perfectly
    workspace-shaped words.

    Deliberately biased toward silence. A missed typo hint costs the author one
    puzzled moment; an unsolicited table on every passing mention is noise
    every reviewer on that PR has to scroll past, and there is no opt-out.
    """
    parts = raw.split()
    if len(parts) < 2:
        return False
    rest = parts[2:]
    return not rest or bool(_FLAG.match(rest[0]))


def _unrecognised_verb(raw: str) -> str | None:
    """The verb from a line the parser could not route, or None.

    Read back off `raw` rather than taken from `Command.unrecognised`, which
    is set only when there is NO trailing text -- so `terrapod aply -W web`,
    the most command-shaped typo there is, arrived with it empty and got the
    generic table instead of its own name back.
    """
    parts = raw.split()
    if len(parts) < 2:
        return None
    verb = parts[1].strip(".,!?:;").lower()
    return None if verb == "help" else verb


def _inline_code(text: str) -> str:
    """Attacker-influenced text, safe inside a markdown code span.

    The verb comes straight off a PR comment, so a backtick in it breaks out
    of the span and the rest of Terrapod's own reply renders as the commenter
    wrote it. Backticks are stripped rather than escaped because a code span
    has no escape sequence for them, and newlines go with them so one token
    cannot become several lines.
    """
    return text.replace("`", "").replace("\n", " ").replace("\r", " ").strip() or "(empty)"


def _unknown_verb_body(verb: str) -> str:
    return f"**Terrapod** does not recognise `{_inline_code(verb)}`.\n\n{_HELP_BODY}"


_REASON_MAX_CHARS = 200


def _override_reason(text: str) -> str:
    """An override's free-text reason, safe for a reply, the status comment and the
    audit row: one line, no code-span breakout, no mention, bounded."""
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.replace("`", "").replace("@", "").split())
    if len(text) > _REASON_MAX_CHARS:
        text = text[: _REASON_MAX_CHARS - 1].rstrip() + "…"
    return text


_LINKING_DOCS = (
    "https://github.com/mattrobinsonsre/terrapod/blob/main/docs/vcs-workflows.md"
    "#linking-your-vcs-identity"
)

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def _redact_emails(text: str) -> str:
    """A PR may be public, so a Terrapod address never reaches a reply."""
    return _EMAIL.sub("(a Terrapod user)", text)


def _account(provider: str, login: str, user_id: str) -> str:
    """The VCS account a reply is about, by login and numeric id, never by email."""
    name = {"github": "GitHub", "gitlab": "GitLab"}.get(provider, "VCS")
    return f"the {name} account `@{_inline_code(login)}` (id `{_inline_code(user_id)}`)"


def _not_linked_body(provider: str, login: str, user_id: str) -> str:
    return (
        f"**Terrapod** received this command, but {_account(provider, login, user_id)} "
        "is not linked to a Terrapod user, and this deployment acts on pull-request "
        "commands only from linked accounts, so nothing was done.\n\n"
        f"See [Linking your VCS identity]({_LINKING_DOCS})."
    )


def _identity_unknown_body(provider: str, login: str, user_id: str) -> str:
    return (
        f"**Terrapod** received this command, but could not establish which Terrapod "
        f"user {_account(provider, login, user_id)} acts as, or what that user may do, "
        "so it did nothing.\n\nThat is usually transient: comment again in a moment."
    )


def _link_inactive_body(provider: str, login: str, user_id: str) -> str:
    return (
        f"**Terrapod** received this command, but {_account(provider, login, user_id)} "
        "is linked to a Terrapod user who is not active (deactivated, or not signed in "
        "within the idle window), so nothing was done.\n\n"
        "If your session idled out, sign in to Terrapod again. If your Terrapod account was "
        "deactivated, an administrator must reactivate it, or you can revoke the link. "
        f"See [Linking your VCS identity]({_LINKING_DOCS})."
    )


def _refused_body(provider: str, login: str, user_id: str, refusals: list[str]) -> str:
    lines = "\n".join(f"- {r}" for r in refusals)
    return (
        f"**Terrapod** did not act on these workspaces for {_account(provider, login, user_id)}, "
        "which acts as its linked Terrapod user within the link's pinned roles:\n\n"
        f"{lines}\n\nAny other affected workspace was handled as usual."
    )


def _one_line_reason(reason: str) -> str:
    """A system-generated refusal reason, safe for a reply and the audit row.

    Deliberately NOT `_override_reason`: that strips `@` outright because an
    override reason is a commenter's free text, where a mention is an injection
    vector. These reasons come from Terrapod itself, so an address in one is a
    lock holder's and `_redact_emails` turning it into a readable placeholder
    beats silently removing the `@`. The bound and the printable filter are the
    halves both jobs want (#2765).
    """
    # Backticks go first: stripping one inside an address would otherwise rebuild it.
    text = _redact_emails(_inline_code(reason))
    # After redaction, so a bound can never cut an address in half and leave a
    # fragment of it in the reply.
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    if len(text) > _REASON_MAX_CHARS:
        text = text[: _REASON_MAX_CHARS - 1].rstrip() + "…"
    return text


def _cannot_apply_body(workspace: str, reason: str) -> str:
    return f"Cannot apply `{_inline_code(workspace)}` yet — {_one_line_reason(reason)}"


def _apply_failed_body(workspace: str) -> str:
    """The reply for an apply stopped by an unexpected error.

    Interpolates NOTHING from the exception, and that is the whole point. Every
    other refusal reason on this path comes from a fixed vocabulary -- the
    mergeability check's verdicts, a named pre-apply gate -- but this one
    catches whatever went wrong, so `str(e)` could put a DSN, a filesystem path
    or a driver message on a pull request that is world-readable and may be
    from a fork. The reader needs to know the apply did not happen and where to
    look; the detail stays in the log (#2765).
    """
    return (
        f"Cannot apply `{_inline_code(workspace)}` — an unexpected error stopped the "
        "apply before it started, so nothing was applied. The reason is in the "
        "Terrapod server log."
    )


def _override_not_linked_body(provider: str, login: str, user_id: str) -> str:
    return (
        f"**Terrapod** did not override anything: {_account(provider, login, user_id)} "
        "is not linked to a Terrapod user. `terrapod override` acts only for a linked "
        "account, because it is checked against that user's Terrapod capabilities.\n\n"
        "Link your account in Terrapod's settings. "
        f"See [Linking your VCS identity]({_LINKING_DOCS})."
    )


def _override_author_body(provider: str, login: str, user_id: str) -> str:
    return (
        f"**Terrapod** did not override anything for {_account(provider, login, user_id)}: "
        "it, or another account linked to the same Terrapod user, opened this pull "
        "request, and an author may not override the gates on their own change. "
        "Ask a reviewer to override it."
    )


#: A reply listing more than this many workspaces is folded. #2752 -- the issue the
#: fold came from -- describes a pull request touching two workspaces, so collapsing
#: at two put that reply's actionable half behind a click, and in notification mail,
#: where most clients render <details> collapsed, behind nothing at all. The noise
#: #2752 reported was the SKIPPED workspaces, which are left out of the reply
#: entirely; the long list is what the fold is for (#2756).
_FOLD_ABOVE = 5


def _override_body(
    provider: str, login: str, user_id: str, lines: list[str], reason: str, summary: str = ""
) -> str:
    items = "\n".join(f"- {line}" for line in lines)
    if summary and len(lines) > _FOLD_ABOVE:
        # Escaped HERE rather than trusted to the caller. This is raw HTML: a
        # `</summary>` in the string closes the element early and what follows renders
        # as markup, so a name in the summary would be an <img> callout to a third
        # party from every reader's browser -- which is what `vcs_status_comment`
        # defends the same <details> structure against. The caller passes counts, so
        # this is a no-op on today's input; the guarantee belongs where the string is
        # used rather than where it happens to be produced (#2756).
        #
        # The blank line after <summary> is what makes GitHub render the markdown inside.
        items = f"<details><summary>{html.escape(summary)}</summary>\n\n{items}\n\n</details>"
    tail = f"\n\nReason: `{_inline_code(reason)}`" if reason else ""
    return (
        f"**Terrapod** override by {_account(provider, login, user_id)}, acting as its "
        f"linked Terrapod user within the link's pinned roles:\n\n{items}{tail}"
    )


# The acknowledgement emoji, in Terrapod's provider-neutral vocabulary, which
# is GitLab's spelling because GitLab's award-emoji API is the one that takes
# names for all three.
#
# This comment used to assert the spelling was "what both GitHub's reactions
# API and GitLab's award-emoji API expect". It is not: GitHub takes a closed
# set that spells the thumbs `+1`/`-1`, so for several releases a finished
# command got its 👀 and never its 👍 or 👎 (#2350). The translation lives in
# `github_service.github_reaction_content`, at the boundary that knows GitHub's
# dialect — do not spell GitHub's names here, or GitLab breaks instead.
ACK_RECEIVED = "eyes"
ACK_DONE = "thumbsup"
ACK_REJECTED = "thumbsdown"


async def _post_comment(conn: VCSConnection, repo: str, pr_number: int, body: str) -> None:
    """Post a standalone comment on the PR/MR, addressed by (repo, number).

    Deliberately a NEW comment rather than an edit of the status comment: a
    reply to something you just typed belongs next to it, and the status
    comment is edited in place, often far up the thread.

    Takes the coordinates rather than a `PRSession` because the cases that
    most need an answer are the ones with no session to read them from
    (#1799) — a command on a PR Terrapod is not tracking is exactly the
    silence the issue is about.

    Best-effort. A reply that cannot be posted must never fail the dispatch —
    the command it accompanies has already run.
    """
    from terrapod.services import github_service, gitlab_service

    try:
        # `repo` is "owner/name" throughout this path — `PRSession.repo` is
        # stored that way and the webhook passes GitHub's `full_name`.
        owner, _, repo_name = repo.partition("/")
        if not repo_name:
            logger.warning("vcs_comment_dispatch: malformed repo", repo=repo)
            return
        if conn.provider == "gitlab":
            await gitlab_service.create_mr_comment(conn, owner, repo_name, pr_number, body)
        else:
            await github_service.create_pr_comment(conn, owner, repo_name, pr_number, body)
    except Exception as e:
        logger.warning(
            "vcs_comment_dispatch: could not post reply",
            repo=repo,
            pr_number=pr_number,
            error=str(e),
        )


async def _post_reply(db, sess: PRSession, body: str) -> None:
    """Post a standalone comment on the PR/MR this session tracks."""
    conn = await db.get(VCSConnection, sess.vcs_connection_id)
    if conn is None:
        return
    await _post_comment(conn, sess.repo, sess.pr_number, body)


async def _react(
    conn: VCSConnection, repo: str, pr_number: int, comment_id: str, content: str
) -> int | None:
    """React to the command comment. Returns the reaction id, or None.

    Best-effort for the same reason the reply is, and for one more: an
    acknowledgement that fails must never be the thing that stops a command
    from running. A deployment whose App predates the permission simply
    gets no emoji, and every other signal — the reply, the status comment,
    the commit status — is unaffected.
    """
    from terrapod.services import github_service, gitlab_service

    try:
        owner, _, repo_name = repo.partition("/")
        if not repo_name:
            return None
        if conn.provider == "gitlab":
            return await gitlab_service.add_comment_reaction(
                conn, owner, repo_name, pr_number, int(comment_id), content
            )
        return await github_service.add_comment_reaction(
            conn, owner, repo_name, int(comment_id), content
        )
    except Exception as e:
        logger.info(
            "vcs_comment_dispatch: could not react to comment",
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
            content=content,
            error=str(e),
        )
        return None


async def _unreact(
    conn: VCSConnection, repo: str, pr_number: int, comment_id: str, reaction_id: int
) -> None:
    """Remove a reaction we added. Best-effort, as above."""
    from terrapod.services import github_service, gitlab_service

    try:
        owner, _, repo_name = repo.partition("/")
        if not repo_name:
            return
        if conn.provider == "gitlab":
            await gitlab_service.remove_comment_reaction(
                conn, owner, repo_name, pr_number, int(comment_id), reaction_id
            )
        else:
            await github_service.remove_comment_reaction(
                conn, owner, repo_name, int(comment_id), reaction_id
            )
    except Exception as e:
        logger.info(
            "vcs_comment_dispatch: could not remove reaction",
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
            error=str(e),
        )


async def _actor_push_access(
    conn: VCSConnection, repo: str, actor_login: str, actor_user_id: str
) -> bool | None:
    """Whether the comment's author may push to `repo`.

    True / False / None, where None means the provider could not be asked.
    Returns True unconditionally when the gate is switched off, so the single
    call site has one branch rather than two.

    Deliberately NOT cached. The lookup is one GET per *command* — the
    dispatcher reaches here only after the body parsed as a command, after the
    prose guard, and after an open session was found, and the enqueue is
    deduplicated on the provider's comment id — so it adds nothing to a poll
    cycle and nothing to an ordinary PR conversation. A cache would buy a
    rounding error of API budget in exchange for a window in which revoked
    write access still applies infrastructure, which is the wrong trade for an
    authorization decision.
    """
    from terrapod.config import settings
    from terrapod.services import github_service, gitlab_service

    if not settings.vcs.require_push_permission_for_commands:
        return True
    owner, _, repo_name = repo.partition("/")
    if not repo_name:
        logger.warning("vcs_comment_dispatch: malformed repo", repo=repo)
        return None
    if conn.provider == "gitlab":
        return await gitlab_service.actor_has_push_access(conn, owner, repo_name, actor_user_id)
    if conn.provider == "github":
        return await github_service.actor_has_push_access(conn, owner, repo_name, actor_login)
    # An unrecognised provider has no permission model we know how to read.
    # Refusing is the only safe reading of "we cannot tell".
    logger.warning("vcs_comment_dispatch: unknown provider", provider=conn.provider)
    return None


async def handle_vcs_comment_dispatch(payload: dict[str, Any]) -> None:
    """Scheduler trigger handler.

    Parses the comment, validates against the PRSession + workspace
    state, and enqueues the appropriate action. Idempotent — the
    dedup key (set by the webhook receiver) prevents duplicate
    dispatches from a webhook/poll race.
    """
    body = payload.get("body") or ""
    cmd = parse(body)
    if cmd is None:
        return  # not a command

    # Prose that merely BEGINS with the product name is not a command, and
    # must not draw a reaction or a reply. The parser maps every unknown verb
    # to `help`, so "terrapod is working well now" arrives here looking exactly
    # like a typo.
    #
    # #1836 added this check, but inside `_route` -- i.e. AFTER the session
    # lookup, so it never covered the no-session branch that #1799 had added
    # just before it. With the GitHub App installed org-wide (the common
    # deployment) that branch fires on every repo with no Terrapod workspace at
    # all: a developer's passing mention on an unrelated PR drew an eyes
    # reaction, a six-line explanation about apply-then-merge workspaces, and a
    # thumbs-down. Three API calls and a comment, on a repo that has nothing to
    # do with Terrapod -- precisely the noise #1836 was raised about, one
    # commit earlier. Checking here covers every downstream path at once.
    if cmd.verb == "help" and not _looks_like_a_command_attempt(cmd.raw):
        logger.debug(
            "vcs_comment_dispatch: prose, not a command attempt",
            repo=payload.get("repo"),
            pr_number=payload.get("pr_number"),
        )
        return

    connection_id = payload.get("connection_id")
    repo = payload.get("repo")
    pr_number = payload.get("pr_number")
    if not (connection_id and repo and pr_number):
        logger.warning("vcs_comment_dispatch missing required fields", payload_keys=list(payload))
        return

    actor_login = payload.get("actor_login") or ""
    actor_user_id = str(payload.get("actor_user_id") or "")
    comment_id = str(payload.get("comment_id") or "")

    # An account with write access can edit someone else's comment, which would then
    # act as its author; only the webhook names the sender, so only it can be checked.
    if "sender_user_id" in payload and str(payload["sender_user_id"] or "") != actor_user_id:
        logger.info(
            "vcs_comment_dispatch: ignored, the event's sender is not the comment's author",
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
        )
        return
    # An override is acted on only as first written, as the poll path already does.
    if cmd.verb == "override" and payload.get("edited"):
        logger.info(
            "vcs_comment_dispatch: ignored an edited override",
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
        )
        return

    async with get_db_session() as db:
        conn = await db.get(VCSConnection, uuid.UUID(connection_id))
        if conn is None:
            logger.warning("vcs_comment_dispatch: unknown connection", connection_id=connection_id)
            return

        # Acknowledge receipt BEFORE any validation, because the cases that
        # most need acknowledging are the ones that go on to drop the
        # command. An eye that is never replaced says "received, outcome
        # unknown", which is the honest state if this process dies here.
        ack = await _react(conn, repo, pr_number, comment_id, ACK_RECEIVED) if comment_id else None

        async def settle(accepted: bool) -> None:
            """Replace the eyes with the outcome."""
            if not comment_id:
                return
            await _react(conn, repo, pr_number, comment_id, ACK_DONE if accepted else ACK_REJECTED)
            if ack is not None:
                await _unreact(conn, repo, pr_number, comment_id, ack)

        sess_result = await db.execute(
            select(PRSession).where(
                PRSession.vcs_connection_id == conn.id,
                PRSession.repo == repo,
                PRSession.pr_number == pr_number,
            )
        )
        sess = sess_result.scalar_one_or_none()
        # No active session means either (a) no apply-then-merge
        # workspace plans against this PR, or (b) the PR closed before
        # the dispatcher ran. There is nothing to act on — but saying so
        # is the difference between "not received" and "received and
        # ignored", which is the whole of #1799.
        if sess is None or sess.state != "open":
            logger.info(
                "vcs_comment_dispatch: no open session for PR",
                connection_id=connection_id,
                repo=repo,
                pr_number=pr_number,
                verb=cmd.verb,
            )
            await _post_comment(conn, repo, pr_number, _NO_SESSION_BODY)
            await settle(False)
            return

        # Commenting is not authorization. Asked here rather than earlier so
        # the refusal can only ever land on a pull request Terrapod already
        # tracks: with the App installed org-wide, checking before the session
        # lookup would answer a passing `terrapod ...` on an unrelated repo
        # with a permissions lecture, which is the noise #1836 and #1799 were
        # raised about.
        #
        # `help` is exempt, and deliberately. The reason this gate exists is that
        # commenting is a low bar to take an ACTION; help takes none. It lists
        # the same commands the public documentation lists, so gating it
        # discloses nothing — while costing the thing that matters most: an
        # unrecognised verb resolves to `help`, so a contributor who mistypes
        # would get a permissions lecture instead of the usage table, which is
        # being unhelpful to precisely the person asking for help.
        #
        # It buys no protection against comment spam either: a refusal is itself
        # a posted comment, so a gated `help` costs the same provider calls as an
        # ungated one.
        if cmd.verb not in _PUSH_EXEMPT_VERBS:
            access = await _actor_push_access(conn, repo, actor_login, actor_user_id)
        else:
            access = True
        if access is not True:
            logger.info(
                "vcs_comment_dispatch: refused — author cannot push",
                repo=repo,
                pr_number=pr_number,
                verb=cmd.verb,
                actor_login=actor_login,
                established=access is not None,
            )
            await _post_comment(
                conn,
                repo,
                pr_number,
                _NO_PUSH_ACCESS_BODY if access is False else _UNKNOWN_ACCESS_BODY,
            )
            await settle(False)
            return

        # Find PR-affected apply-then-merge workspaces (the ones the
        # commands actually operate on). Other workspaces (different
        # mode, different repo) are ignored.
        ws_result = await db.execute(
            select(Workspace).where(
                Workspace.vcs_connection_id == conn.id,
                Workspace.vcs_workflow == "apply_then_merge",
            )
        )
        # `repo_path` equality, not a suffix match. The `endswith` form this
        # replaces is the defect that helper was written for (#2199), and its
        # own docstring names both halves: a URL ending `/group/sub/proj`
        # suffix-matches `sub/proj` AND `group/sub/proj`, so it can select a
        # workspace in a DIFFERENT repository -- `evilorg/repo` ends with
        # `org/repo` -- and a workspace configured with the clone URL a
        # provider hands out, `https://host/acme/infra.git`, does not end with
        # `acme/infra` at all, so it matched NOTHING and a `terrapod` comment
        # silently did nothing on it. Four queries were fixed when the helper
        # landed; this was a fifth, and the one that decides which workspaces a
        # comment command acts on.
        #
        # `repo_path(conn, ...)` rather than `workspace_repo_is(ws, ...)`, which is
        # the same comparison but reads the connection off `ws.vcs_connection` -- a
        # relationship this query does not eager-load, so it would answer False for
        # every candidate and match nothing. The query already constrains to
        # `conn.id`, so every candidate's connection IS `conn` and there is nothing
        # to load.
        candidates = [
            ws
            for ws in ws_result.scalars().all()
            if vcs_provider.repo_path(conn, ws.vcs_repo_url or "") == repo
        ]
        if cmd.workspace:
            candidates = [ws for ws in candidates if ws.name == cmd.workspace]

        accepted = await _route(db, cmd, conn, sess, candidates, actor_login, actor_user_id)
        await settle(accepted)


async def _route(
    db,
    cmd: Command,
    conn: VCSConnection,
    sess: PRSession,
    candidates: list[Workspace],
    actor_login: str,
    actor_user_id: str,
) -> bool:
    """Dispatch a parsed command to the right action.

    Returns whether the command was acted on, which decides the outcome
    reaction the caller leaves on the comment (#1799). "Acted on" means
    routed, not finished: an apply that is queued has been accepted even
    though its run has not started.
    """
    audit_ctx = {
        "verb": cmd.verb,
        "repo": sess.repo,
        "pr_number": sess.pr_number,
        "actor_login": actor_login,
        "actor_user_id": actor_user_id,
        "candidate_count": len(candidates),
    }

    # Before the identity check: for `override`, which has no push gate, this costs no
    # more than the unlinked refusal (one reply, no audit row) and echoes only the token.
    if cmd.usage_error is not None:
        logger.info(
            "vcs_comment_dispatch: refused — unreadable flag",
            token=cmd.usage_error[:60],
            **audit_ctx,
        )
        await _post_reply(db, sess, _usage_error_body(cmd.usage_error))
        return False

    if cmd.verb == "help":
        # This used to audit-log and return, pending a "phase 6" that never
        # arrived (#1797) — so `terrapod help` did nothing visible, and because
        # the parser maps every UNKNOWN verb to `help`, a typo was silent too.
        # That is the worst case: the author cannot tell a mistyped command
        # from one Terrapod never received.
        logger.info(
            "vcs_comment_dispatch: help requested",
            unrecognised=cmd.unrecognised,
            **audit_ctx,
        )
        unrecognised = cmd.unrecognised or _unrecognised_verb(cmd.raw)
        if unrecognised:
            # Only when the line was plausibly aimed at us. A passing mention
            # in prose is not a command, and answering it puts a usage table
            # on someone's PR for nothing (#1836).
            if not _looks_like_a_command_attempt(cmd.raw):
                logger.info(
                    "vcs_comment_dispatch: prose mention, not replying",
                    raw=cmd.raw[:120],
                    **audit_ctx,
                )
                return False
            # Name the token, so a typo reads as a typo rather than as
            # Terrapod volunteering a usage table for no reason (#1799).
            await _post_reply(db, sess, _unknown_verb_body(unrecognised))
            return False
        await _post_reply(db, sess, _HELP_BODY)
        return True

    if not candidates:
        if cmd.workspace:
            logger.info(
                "vcs_comment_dispatch: workspace not affected by PR",
                workspace_filter=cmd.workspace,
                **audit_ctx,
            )
            await _post_reply(db, sess, _no_workspace_body(cmd.workspace))
        else:
            logger.info("vcs_comment_dispatch: no apply-then-merge workspaces on PR", **audit_ctx)
            await _post_reply(db, sess, _NO_CANDIDATES_BODY)
        return False

    from terrapod.config import settings

    try:
        # A savepoint: a failed read leaves the transaction, and the rows the reply
        # and audit need, usable. Every check runs before anything changes.
        async with db.begin_nested():
            who = await _commenter_for(db, conn, actor_user_id)
            caps = await _capabilities(db, who.principal, candidates) if who.principal else None
    except Exception as e:
        # Fails closed: an unknown link, or unread capabilities, may have refused this.
        logger.warning("vcs_comment_dispatch: could not check the commenter", error=repr(e))
        await _post_reply(
            db, sess, _identity_unknown_body(conn.provider, actor_login, actor_user_id)
        )
        # Override has no push check in front, so a row here would be anyone's to write.
        if cmd.verb != "override":
            await _audit(db, cmd, sess, candidates, actor_login, actor_user_id, status_code=401)
        return False
    principal = who.principal
    if who.linked and principal is None:
        logger.info("vcs_comment_dispatch: refused, the linked user is inactive", **audit_ctx)
        await _post_reply(db, sess, _link_inactive_body(conn.provider, actor_login, actor_user_id))
        await _audit(db, cmd, sess, candidates, actor_login, actor_user_id, status_code=403)
        return False
    if principal is None and cmd.verb == "override":
        logger.info(
            "vcs_comment_dispatch: override refused, the commenter is not linked", **audit_ctx
        )
        # No row: as with a refused push check, anyone can comment this.
        await _post_reply(
            db, sess, _override_not_linked_body(conn.provider, actor_login, actor_user_id)
        )
        return False
    if principal is None and settings.vcs.require_identity_mapping_for_commands:
        logger.info("vcs_comment_dispatch: refused, the commenter is not linked", **audit_ctx)
        await _post_reply(db, sess, _not_linked_body(conn.provider, actor_login, actor_user_id))
        await _audit(db, cmd, sess, candidates, actor_login, actor_user_id, status_code=401)
        return False

    refused: dict[str, str] = {}
    acted: bool | None = None
    audited = candidates
    blocked: dict[str, str] = {}
    if cmd.verb == "apply":
        refused, blocked = await _route_apply(
            db, sess, candidates, actor_login, actor_user_id, principal=principal, caps=caps
        )
    elif cmd.verb == "plan":
        refused = await _route_plan(
            db, sess, candidates, actor_login, actor_user_id, principal=principal, caps=caps
        )
    elif cmd.verb == "unlock":
        refused = await _route_unlock(
            db, candidates, actor_login, actor_user_id, principal=principal, caps=caps
        )
    elif cmd.verb == "override":
        refused, acted, touched = await _route_override(
            db,
            conn,
            sess,
            candidates,
            actor_login,
            actor_user_id,
            cmd.rest or "",
            principal,
            named=bool(cmd.workspace),
        )
        audited = [ws for ws in candidates if ws.name in touched]
    if refused and cmd.verb != "override":
        await _post_reply(
            db,
            sess,
            _refused_body(conn.provider, actor_login, actor_user_id, list(refused.values())),
        )
    # A blocked apply already has its own reply; it counts as refused for the audit and reaction.
    refused = {**refused, **blocked}

    # Audit: one entry per affected workspace. Dual-actor model — see
    # log_vcs_action / #282.
    await _audit(
        db,
        cmd,
        sess,
        audited,
        actor_login,
        actor_user_id,
        actor_email=principal.email if principal else "",
        refused=refused,
    )

    # Every command-driven mutation refreshes the status comment so the
    # PR thread reflects the latest state in seconds.
    await enqueue_trigger(
        "vcs_status_comment_update",
        {"session_id": str(sess.id)},
        dedup_key=f"vcs_status:{sess.id}",
    )
    return acted if acted is not None else len(refused) < len(candidates)


async def _audit(
    db,
    cmd: Command,
    sess: PRSession,
    candidates: list[Workspace],
    actor_login: str,
    actor_user_id: str,
    *,
    actor_email: str = "",
    status_code: int = 200,
    refused: dict[str, str] | None = None,
) -> None:
    """One row per candidate; a refused workspace is a 403. Errors are swallowed so
    an audit failure never breaks the dispatch path."""
    refused = refused or {}
    for ws in candidates:
        reason = refused.get(ws.name)
        try:
            await log_vcs_action(
                db,
                verb=cmd.verb,
                workspace_id=str(ws.id),
                actor_login=actor_login,
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                pr_number=sess.pr_number,
                repo=sess.repo,
                detail=f"{cmd.raw} (refused: {reason})" if reason else cmd.raw,
                status_code=403 if reason else status_code,
            )
        except Exception as e:
            logger.warning("audit log failed", verb=cmd.verb, error=str(e))


async def _commenter_for(db, conn: VCSConnection, actor_user_id: str):
    """Who a commenter acts as, keyed on the provider's numeric id alone: no login or
    email fallback."""
    from terrapod.services import vcs_identity_service

    return await vcs_identity_service.resolve_commenter(db, conn, actor_user_id)


async def _capabilities(
    db, principal: AuthenticatedUser, candidates: list[Workspace]
) -> dict[str, frozenset[str]]:
    """The principal's live capabilities on every candidate, read before any change."""
    from terrapod.services import workspace_rbac_service

    return {
        ws.name: await workspace_rbac_service.resolve_workspace_capabilities_for(db, principal, ws)
        for ws in candidates
    }


def _require(caps: frozenset[str], needed, ws: Workspace) -> str | None:
    """The refusal line for `ws` when `caps` lacks any of `needed`, else None."""
    missing = sorted(c for c in needed if not cap.has_capability(caps, c))
    if not missing:
        return None
    return f"`{_inline_code(ws.name)}` needs " + ", ".join(f"`{c}`" for c in missing)


async def _route_apply(
    db,
    sess: PRSession,
    candidates: list[Workspace],
    actor_login: str,
    actor_user_id: str,
    *,
    principal: AuthenticatedUser | None = None,
    caps: dict[str, frozenset[str]] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """For each candidate workspace, confirm the current planned run.

    The mergeability gate is enforced inside `run_service.confirm_run`
    (phase 5) — if the PR isn't mergeable, confirm raises, the reason is replied
    here and later shown on the status comment. A linked `principal`, holding
    `caps` by workspace name, needs what the API's confirm needs. Returns the
    capability refusals and, apart, the workspaces the gate blocked, already answered.
    """
    refused: dict[str, str] = {}
    blocked: dict[str, str] = {}
    for ws in candidates:
        # Find the most recent planned run for this PR on this workspace.
        result = await db.execute(
            select(Run)
            .where(
                Run.workspace_id == ws.id,
                Run.vcs_pull_request_number == sess.pr_number,
                Run.status == "planned",
            )
            .order_by(Run.created_at.desc())
            .limit(1)
        )
        run = result.scalar_one_or_none()
        if run is None:
            logger.info(
                "apply: no planned run for workspace",
                workspace=ws.name,
                pr_number=sess.pr_number,
            )
            continue
        if principal is not None:
            refusal = _require(
                (caps or {}).get(ws.name, frozenset()), {cap.confirm_capability(run.is_destroy)}, ws
            )
            if refusal:
                refused[ws.name] = refusal
                continue
        # Stamp the actor before triggering confirm so the audit trail
        # captures who applied the run from the comment side.
        run.vcs_actor_login = actor_login
        run.vcs_actor_user_id = actor_user_id
        try:
            await run_service.confirm_run(db, run)
            logger.info(
                "apply: confirmed",
                workspace=ws.name,
                run_id=str(run.id),
                pr_number=sess.pr_number,
                actor_login=actor_login,
            )
        except run_service.ApplyBlocked as e:
            # Mergeability gate rejected. `vcs_apply_blocked_reason` is
            # already persisted on the run by the gate — that's what the
            # status comment (phase 6) reads to render the block message.
            logger.info(
                "apply: blocked by mergeability gate",
                workspace=ws.name,
                run_id=str(run.id),
                pr_number=sess.pr_number,
                reason=e.reason,
            )
            await _post_reply(db, sess, _cannot_apply_body(ws.name, e.reason))
            blocked[ws.name] = _one_line_reason(e.reason)
        except ValueError as e:
            # A gate refused the confirm — `pre_apply_gate` raises a bare
            # ValueError carrying its reason (#1837). Only logging it left the
            # reviewer in a silent loop: they commented, got a success
            # reaction, nothing happened, and the comment re-rendered the same
            # "Comment `terrapod apply`" invitation. Say why instead. The run
            # stays `planned` — the plan is still good, only the go/no-go said
            # no — so the invitation is honest once the gate clears.
            logger.info(
                "apply: refused by a gate",
                workspace=ws.name,
                run_id=str(run.id),
                pr_number=sess.pr_number,
                reason=str(e),
            )
            await _post_reply(db, sess, _cannot_apply_body(ws.name, str(e)))
        except Exception as e:
            logger.warning(
                "apply: confirm_run failed",
                workspace=ws.name,
                run_id=str(run.id),
                error=str(e),
            )
            # Count it as refused and say so (#2765). Logging alone left the
            # comment with the SUCCESS reaction and a `200` audit row for an
            # apply that never happened -- the defect #2760 reported, surviving
            # in the one path its fix did not reach. Reachable in ordinary
            # operation rather than only in theory: `confirm_run` opens with
            # `ensure_leader`, and `NotLeaderError` subclasses `RuntimeError`,
            # so on a follower replica EVERY `terrapod apply` arrived here.
            # Recorded before the reply, not after, so the refusal cannot
            # depend on the post having been reached.
            blocked[ws.name] = "an unexpected error stopped the apply"
            await _post_reply(db, sess, _apply_failed_body(ws.name))
    await db.commit()
    return refused, blocked


async def _pr_is_from_fork(db, sess: PRSession) -> bool:
    """Whether this session's PR has its head in another repository.

    Asked of the provider at command time rather than read off the session,
    because the session has no such column and adding one would answer with
    whatever was true when the row was written. Fails CLOSED: a provider error
    or a PR the provider will not describe counts as a fork, matching
    `_is_fork` in both provider modules.
    """
    from terrapod.services import github_service, gitlab_service

    conn = await db.get(VCSConnection, sess.vcs_connection_id)
    if conn is None or "/" not in (sess.repo or ""):
        return True
    owner, repo = sess.repo.split("/", 1)
    svc = gitlab_service if conn.provider == "gitlab" else github_service
    try:
        pr = await svc.get_pull_request(conn, owner, repo, sess.pr_number)
    except Exception as e:
        logger.warning(
            "plan: could not establish whether the PR is from a fork",
            repo=sess.repo,
            pr_number=sess.pr_number,
            error=repr(e),
        )
        return True
    if pr is None:
        return True
    return bool(pr.from_fork)


async def _route_plan(
    db,
    sess: PRSession,
    candidates: list[Workspace],
    actor_login: str,
    actor_user_id: str,
    *,
    principal: AuthenticatedUser | None = None,
    caps: dict[str, frozenset[str]] | None = None,
) -> dict[str, str]:
    """Cancel the current run on each candidate and create a fresh one
    against the same head SHA.

    This used to cancel and leave it to the poller, on the reasoning that
    the poller's "new PR head SHA" detection would notice the PR had no
    current run and make one. It never did (#1795): the poller's dedup
    matches ANY run for the (workspace, sha, pr) triple, terminal ones
    included, so the run this command had just cancelled was itself the
    thing that blocked the replacement. `terrapod plan` cancelled the PR's
    only run and left nothing behind — and because the dedup is keyed on
    the SHA, every later `terrapod plan` on that commit did nothing at
    all. Pushing a commit was the only way out.

    Creating it here is not the duplication the old docstring feared: we
    call the poller's own `_create_vcs_run`, so the archive-fetch and
    config-version-upload path is the same one. What changes is that the
    intent is explicit rather than an inferred side effect.

    The SHA and branch come off the run we just cancelled rather than from
    the provider. The session records the head SHA but not the head REF,
    and a run carries both — so the row we are replacing already knows
    everything needed to replace it, with no extra API call and no schema
    change.

    A linked `principal` needs what creating that run through the API needs, plus
    `run:cancel` when a live run is cancelled; returns the refusals by workspace name.
    """
    refused: dict[str, str] = {}
    # Local import: the dispatcher is reached from the scheduler, and the
    # poller pulls in the archive/storage stack. Importing it at module
    # scope would drag that into every dispatch.
    from terrapod.services.vcs_poller import (
        _compute_paths_unions,
        _create_vcs_run,
        _provider_parse_repo_url,
    )

    # The same path narrowing the poller applies (#1835). Without it a
    # `terrapod plan` pulled the ENTIRE repo where the poll cycle pulls a
    # few directories -- on a monorepo that is a real PVC-fill and
    # bandwidth hazard, and it wrote a second archive-cache entry for the
    # same SHA, because the cache is keyed on sha+paths. It also meant the
    # replacement config version was not byte-identical to the one the
    # poller would have produced, so `terrapod plan` was not the
    # like-for-like re-plan it is documented to be.
    try:
        paths_unions = await _compute_paths_unions(db, [ws.id for ws in candidates])
    except Exception as e:
        # Narrowing is an optimisation; failing to compute it must not
        # stop the re-plan. Falling back to None fetches the whole repo,
        # which is correct, just slower.
        logger.warning("plan: could not compute path narrowing", error=repr(e))
        paths_unions = None

    # `terrapod plan` reaches `_create_vcs_run` directly, so the poller's fork
    # gate does not cover it (GHSA-gp5w-76rw-c452). A session exists only for a
    # PR that was planned once, so the reachable case is a workspace opted IN,
    # planned, then opted OUT -- after which this command would go on handing a
    # fork author plans with the workspace's credentials, from a setting that
    # says it has stopped.
    #
    # Filtered BEFORE the loop, not inside it: the loop cancels each
    # workspace's current run before replacing it, so refusing further down
    # would cancel a run and decline to replace it, leaving the PR with no plan
    # at all and no way to get one back.
    blocked = [ws for ws in candidates if not ws.allow_fork_pr_plans]
    if blocked and await _pr_is_from_fork(db, sess):
        for ws in blocked:
            logger.info(
                "plan: refused — PR is from a fork and the workspace has not opted in",
                workspace=ws.name,
                pr_number=sess.pr_number,
            )
        candidates = [ws for ws in candidates if ws.allow_fork_pr_plans]
        if not candidates:
            await _post_reply(
                db,
                sess,
                "This pull request comes from a fork, and no workspace it "
                "affects allows plans for fork pull requests. A plan would run "
                "this branch's code with the workspace's credentials, so it is "
                "off by default. A maintainer can turn it on per workspace.",
            )
            return refused

    for ws in candidates:
        active = await db.execute(
            select(Run).where(
                Run.workspace_id == ws.id,
                Run.vcs_pull_request_number == sess.pr_number,
                Run.status.notin_(run_service.TERMINAL_STATES),
            )
        )
        live = list(active.scalars().all())
        if principal is not None:
            # The run `_replan_pr` creates: apply-capable in apply-then-merge mode.
            needed = {
                cap.create_run_capability(
                    plan_only=ws.vcs_workflow != "apply_then_merge",
                    is_destroy=False,
                    is_configure=False,
                )
            }
            if live:
                needed.add(cap.RUN_CANCEL)
            refusal = _require((caps or {}).get(ws.name, frozenset()), needed, ws)
            if refusal:
                refused[ws.name] = refusal
                continue
        # A savepoint per workspace: a failed create discards this workspace's cancels
        # and partial rows without expiring the rows the rest of the command reads.
        savepoint = await db.begin_nested()
        canceled_any = False
        for run in live:
            run.vcs_actor_login = actor_login
            run.vcs_actor_user_id = actor_user_id
            try:
                await run_service.cancel_run(db, run, force=True)
                canceled_any = True
                logger.info(
                    "plan: cancelled existing run",
                    workspace=ws.name,
                    run_id=str(run.id),
                    pr_number=sess.pr_number,
                )
            except Exception as e:
                logger.warning(
                    "plan: cancel_run failed",
                    workspace=ws.name,
                    run_id=str(run.id),
                    error=str(e),
                )
        replanned = await _replan_pr(
            db,
            ws,
            sess,
            actor_login,
            actor_user_id,
            create=_create_vcs_run,
            parse_repo_url=_provider_parse_repo_url,
            canceled_any=canceled_any,
            paths_unions=paths_unions,
        )
        if replanned is False:
            await savepoint.rollback()
        else:
            await savepoint.commit()
        # Per workspace, matching the poller (#1835). A single commit after
        # the loop meant a failure on workspace 3 of 5 discarded the cancels
        # already performed on 1 and 2 -- the `_replan_pr` docstring's promise
        # that "a failure here cannot stop the remaining candidates being
        # re-planned" held for a provider error and not for a DB one.
        try:
            await db.commit()
        except Exception as e:
            logger.warning(
                "plan: commit failed for this workspace",
                workspace=ws.name,
                pr_number=sess.pr_number,
                error=repr(e),
            )
            await db.rollback()
    return refused


async def _replan_pr(
    db,
    ws: Workspace,
    sess: PRSession,
    actor_login: str,
    actor_user_id: str,
    *,
    create,
    parse_repo_url,
    canceled_any: bool,
    paths_unions: dict | None = None,
) -> bool:
    """Create the replacement plan for `terrapod plan` on one workspace.

    Returns True where the caller should commit its savepoint -- a run was
    created, or there was nothing to create -- and False only where a partial
    create must be rolled back. Every path says which rather than falling off
    the end: `None` meant both "created it" and "declined", for four separate
    reasons, which is a refusal that cannot be told from success.

    Separate from `_route_plan` so the cancel loop stays readable and so a
    failure here cannot stop the remaining candidates being re-planned: a
    command naming several workspaces should not lose the rest because one
    could not be fetched.
    """
    # The newest run for this PR, whatever its state, is where the head ref
    # lives. Without one there is nothing to infer the branch from and
    # nothing that was cancelled either, so there is no re-plan to do —
    # the poller creates the PR's first run.
    prior = await db.execute(
        select(Run)
        .where(Run.workspace_id == ws.id, Run.vcs_pull_request_number == sess.pr_number)
        .order_by(Run.created_at.desc())
        .limit(1)
    )
    previous = prior.scalar_one_or_none()
    if previous is None or not previous.vcs_branch:
        logger.info(
            "plan: no prior run to re-plan from; leaving it to the poller",
            workspace=ws.name,
            pr_number=sess.pr_number,
            canceled_any=canceled_any,
        )
        return True

    conn = await db.get(VCSConnection, ws.vcs_connection_id)
    if conn is None:
        logger.warning("plan: workspace has no VCS connection", workspace=ws.name)
        return True
    parsed = parse_repo_url(conn, ws.vcs_repo_url)
    if parsed is None:
        logger.warning(
            "plan: unparseable repo url",
            workspace=ws.name,
            repo_url=ws.vcs_repo_url,
        )
        return True
    owner, repo_name = parsed

    sha = sess.head_sha or previous.vcs_commit_sha
    try:
        run = await create(
            db,
            ws,
            conn,
            owner,
            repo_name,
            sha,
            previous.vcs_branch,
            speculative=ws.vcs_workflow != "apply_then_merge",
            pr_number=sess.pr_number,
            message=f"Re-plan for PR #{sess.pr_number} requested by {actor_login}",
            replaces_canceled=True,
            fetch_paths=(paths_unions.get((conn.id, owner, repo_name)) if paths_unions else None),
        )
    except Exception as e:
        logger.warning(
            "plan: re-plan failed",
            workspace=ws.name,
            pr_number=sess.pr_number,
            error=repr(e),
        )
        # A DB-level failure (IntegrityError, DBAPIError) leaves the session
        # needing a rollback, and `_create_vcs_run` flushes before it creates
        # the run. Without one the NEXT candidate's first query raises
        # PendingRollbackError, which escapes the handler entirely and the
        # scheduler drops the whole command with no retry -- one bad workspace
        # silently killing the rest. The caller rolls back its savepoint, which
        # also discards the orphaned configuration_version row a partial create
        # leaves behind; a full rollback would expire every row it still reads.
        return False

    if run is None:
        # A live run already covers this SHA — the command is a no-op rather
        # than a failure (two `terrapod plan`s in quick succession).
        logger.info(
            "plan: a run already covers this head; nothing to re-plan",
            workspace=ws.name,
            pr_number=sess.pr_number,
        )
        return True

    run.vcs_actor_login = actor_login
    run.vcs_actor_user_id = actor_user_id
    logger.info(
        "plan: created replacement run",
        workspace=ws.name,
        run_id=str(run.id),
        pr_number=sess.pr_number,
    )
    return True


async def _route_unlock(
    db,
    candidates: list[Workspace],
    actor_login: str,
    actor_user_id: str,
    *,
    principal: AuthenticatedUser | None = None,
    caps: dict[str, frozenset[str]] | None = None,
) -> dict[str, str]:
    """Release the workspace lock if stuck; returns the refusals by workspace name.

    Unlock is a manual escape hatch (Atlantis ships the same). A linked
    `principal` needs what the API's unlock needs (`unlock_capability`):
    `workspace:lock`, plus `workspace:force-unlock` to break someone else's lock.

    An unlinked commenter, with `vcs.require_identity_mapping_for_commands` off,
    still gets the FORCE variant on push access alone: every locked candidate is
    released with no capability check and no test of whose lock it is. Releasing
    a state lock is not inert, because the lock exists to stop concurrent state
    writes, which is why the switch exists.
    """
    refused: dict[str, str] = {}
    for ws in candidates:
        if not ws.locked:
            continue
        if principal is not None:
            refusal = _require(
                (caps or {}).get(ws.name, frozenset()),
                cap.unlock_capability(ws, principal.email),
                ws,
            )
            if refusal:
                refused[ws.name] = refusal
                continue
        ws.locked = False
        ws.lock_id = None
        ws.lock_reason = None
        ws.locked_by = None
        logger.info(
            "unlock: released workspace lock",
            workspace=ws.name,
            actor_login=actor_login,
        )
    await db.commit()
    return refused


async def _pull_request(conn: VCSConnection, sess: PRSession):
    """The PR as the provider describes it now, or None when it cannot be asked."""
    from terrapod.services import github_service, gitlab_service

    owner, _, repo = (sess.repo or "").partition("/")
    if not repo:
        return None
    svc = gitlab_service if conn.provider == "gitlab" else github_service
    try:
        return await svc.get_pull_request(conn, owner, repo, sess.pr_number)
    except Exception as e:
        logger.warning(
            "override: could not read the pull request",
            repo=sess.repo,
            pr_number=sess.pr_number,
            error=repr(e),
        )
        return None


async def _linked_email(db, conn: VCSConnection, vcs_user_id: str) -> str | None:
    from terrapod.services import vcs_identity_service

    return await vcs_identity_service.linked_email(db, conn, vcs_user_id)


async def _is_author(
    db, conn, principal: AuthenticatedUser, actor_user_id: str, author: str
) -> bool:
    """Whether the commenter opened the PR: the same account, or the author's account
    linked to the same Terrapod user (any identity provider)."""
    if author == actor_user_id:
        return True
    email = await _linked_email(db, conn, author)
    return email is not None and email.lower() == principal.email.lower()


async def _latest_pr_run(db, ws: Workspace, pr_number: int) -> Run | None:
    result = await db.execute(
        select(Run)
        .where(Run.workspace_id == ws.id, Run.vcs_pull_request_number == pr_number)
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _override_refusal(
    db, conn, pr, principal, actor_login: str, actor_user_id: str
) -> tuple[str, str | None] | None:
    """Why the whole override is refused, as `(reason, reply or None)`; None to go on.

    Fails closed: a PR that cannot be read, or an author that cannot be established,
    refuses, since both the current head and the self-override rule depend on it.
    """
    from terrapod.config import settings

    if (
        pr is None
        or not pr.head_sha
        or (not settings.vcs.allow_author_override and not pr.author_user_id)
    ):
        return (
            "Terrapod could not ask the provider who opened this pull request, or at "
            "which commit it stands, so nothing was overridden. Comment again in a moment.",
            None,
        )
    if settings.vcs.allow_author_override:
        return None
    try:
        async with db.begin_nested():
            own = await _is_author(db, conn, principal, actor_user_id, str(pr.author_user_id))
    except Exception as e:
        logger.warning("override: could not check the PR author's link", error=repr(e))
        return (
            "the author's link could not be read",
            _identity_unknown_body(conn.provider, actor_login, actor_user_id),
        )
    if own:
        return (
            "the commenter opened this pull request",
            _override_author_body(conn.provider, actor_login, actor_user_id),
        )
    return None


def _override_no_reason_body(provider: str, login: str, user_id: str) -> str:
    """The reply to `terrapod override` with nothing after it (#2749).

    An instruction rather than an error: the commenter did the right thing and
    left out the one part the audit record needs, so the reply shows the form
    rather than telling them the request was bad.
    """
    return (
        "**A reason is required.** Releasing a failed gate is a deliberate act, and the "
        "reason is what the audit record is for — so `terrapod override` on its own is "
        "not enough.\n\n"
        # The example is INLINE rather than fenced on its own line: a reply whose
        # line begins `terrapod` parses as a command, and `_no_leak` refuses one
        # for that reason -- a reply that can be read back as an instruction is
        # how a comment loop starts.
        "Put the reason on the same line as the command, for example "
        "`terrapod override accepted for this release; tracked in ISSUE-123`. "
        "It has to be on that line: everything after the verb is the reason, and "
        "a following line is not read.\n\n"
        "It is recorded against the run and in the audit log, alongside who released "
        "which gate."
    )


_FINAL_LABELS = {"run-task": "a pre-plan or pre-apply run task"}


async def _route_override(
    db,
    conn: VCSConnection,
    sess: PRSession,
    candidates: list[Workspace],
    actor_login: str,
    actor_user_id: str,
    raw_reason: str,
    principal: AuthenticatedUser,
    *,
    named: bool = False,
) -> tuple[dict[str, str], bool, set[str]]:
    """Override the soft-failed gates holding each candidate's current PR run.

    Returns `(refusals by workspace, whether any gate was overridden, the workspaces
    acted on or refused)` and posts one reply. Binds to the latest run of each
    workspace at the PR's current head, as the provider reports it. A candidate with
    no run is left out of the reply unless the commenter `named` it with `-W`.
    """
    from terrapod.services import gate_override_service as gos

    provider = conn.provider
    reason = _override_reason(raw_reason)
    every = [ws.name for ws in candidates]

    # A reason is REQUIRED on every override path (#2749). Checked here, before the
    # pull request is fetched and before any per-workspace work, so a comment with
    # no reason costs one reply rather than a provider round trip.
    #
    # The same rule the four HTTP routes get from `gate_override_service`, stated
    # once per path rather than once per gate: without it this path would be the
    # way to release a gate without saying why, which is the asymmetry #2749 is
    # about, inverted. The service would refuse it anyway -- this exists so the
    # refusal reads as an instruction rather than as an error.
    if not reason:
        await _post_reply(
            db,
            sess,
            _override_no_reason_body(provider, actor_login, actor_user_id),
        )
        return dict.fromkeys(every, "no reason was given"), False, set(every)

    pr = await _pull_request(conn, sess)
    refusal = await _override_refusal(db, conn, pr, principal, actor_login, actor_user_id)
    if refusal is not None:
        body = refusal[1] or _override_body(
            provider, actor_login, actor_user_id, [refusal[0]], reason
        )
        await _post_reply(db, sess, body)
        return dict.fromkeys(every, refusal[0]), False, set(every)

    head = pr.head_sha
    refused: dict[str, str] = {}
    released: set[str] = set()
    # A SUBSET of `released`: its gates were released and something still holds its
    # run, so the reply tells the commenter to go and look. Counted apart in the
    # summary only -- `released` itself drives the outcome reaction and the audit set,
    # and neither moves. Without the split the summary read "3 released" while all
    # three needed attention, and the fold hid the line that said so (#2756).
    attention: set[str] = set()
    lines: list[str] = []
    for ws in candidates:
        name = f"`{_inline_code(ws.name)}`"
        run = await _latest_pr_run(db, ws, sess.pr_number)
        if run is None:
            if named:
                lines.append(f"{name}: no run for this pull request, so nothing to override")
            continue
        if run.vcs_commit_sha != head:
            refused[ws.name] = "a newer commit is being evaluated"
            lines.append(
                f"{name}: a newer commit is being evaluated (run `run-{run.id}` is at "
                f"`{(run.vcs_commit_sha or '')[:7] or '?'}`, the pull request at "
                f"`{head[:7] or '?'}`); its gates run afresh, so nothing was overridden"
            )
            continue
        run_id, started = run.id, now_utc()
        try:
            result = await gos.override(
                db,
                run,
                ws,
                principal,
                origin="pr_comment",
                reason=reason,
                vcs_login=actor_login,
                vcs_user_id=actor_user_id,
            )
        except Exception as e:
            logger.warning("override: failed", workspace=ws.name, run_id=str(run_id), error=repr(e))
            await db.rollback()
            # A rollback expires every loaded row; re-read what the loop and audit use.
            for row in (sess, conn, *candidates):
                await db.refresh(row)
            # The service commits the release before it moves the run on.
            if await _released_since(db, run_id, actor_user_id, started):
                released.add(ws.name)
                attention.add(ws.name)
                lines.append(
                    f"{name}: released on run `run-{run_id}` at `{head[:7]}`, but the run "
                    "did not move on; check the run"
                )
                continue
            refused[ws.name] = "the override could not be completed"
            lines.append(
                f"{name}: the override could not be completed; check the run, and comment "
                "again if it is still held"
            )
            continue
        parts: list[str] = []
        if result.overridden:
            released.add(ws.name)
            if result.refused or result.final:
                # Something was released and something else still holds the run.
                # `elif not result.overridden` below keeps this out of `refused`, so
                # without this the summary would count it as a plain release.
                attention.add(ws.name)
            gates = ", ".join(f"`{g}`" for g in result.overridden)
            parts.append(
                f"overrode {gates} on run `run-{run.id}` at `{head[:7]}`; "
                f"the run is now `{result.run_status}`"
            )
        parts += [f"`{g}` needs `{c}`" for g, c in result.refused]
        parts += [
            f"{_FINAL_LABELS.get(g, g)} failed, and that verdict is final: no override "
            "can release it"
            for g in result.final
        ]
        if not parts:
            parts.append(
                "nothing to override: no gate holds its run (already overridden, or none failed)"
            )
        elif not result.overridden:
            refused[ws.name] = "; ".join(parts)
        lines.append(f"{name}: " + "; ".join(parts))
    if not lines:
        lines.append("no workspace on this pull request has a run to override")
    # Every line lands in at most one of `released` and `refused`, which are disjoint,
    # so the remainder is the count with nothing to override and cannot go negative.
    # `attention` is a subset of `released`, so splitting it out leaves that sum alone.
    nothing = len(lines) - len(released) - len(refused)
    counts = (
        (len(released) - len(attention), "released"),
        (len(attention), "still held"),
        (len(refused), "refused"),
        (nothing, "nothing to override"),
    )
    summary = f"{len(lines)} workspaces: " + ", ".join(f"{n} {what}" for n, what in counts if n)
    await _post_reply(
        db, sess, _override_body(provider, actor_login, actor_user_id, lines, reason, summary)
    )
    return refused, bool(released), released | set(refused)


async def _released_since(db, run_id, actor_user_id: str, since) -> bool:
    """Whether this commenter's override of `run_id` committed at or after `since`.

    Reads `runs.gate_overrides`, which the override service writes in the SAME
    commit as the release -- so after a rollback this is the release's own
    recorded state rather than an inference from the audit trail, and it does not
    expire with `audit.retention_days` (#2744).

    `since` bounds it because the same commenter may have overridden an earlier
    gate on this run: without it, any prior override would read as this one
    having landed.
    """
    recorded = (
        await db.execute(select(Run.gate_overrides).where(Run.id == run_id))
    ).scalar_one_or_none() or {}
    for rec in recorded.values():
        if not isinstance(rec, dict) or rec.get("user_id") != actor_user_id:
            continue
        try:
            at = datetime.fromisoformat(rec.get("at") or "")
        except ValueError:
            continue  # an unreadable stamp is not evidence that the release landed
        if at >= since:
            return True
    return False
