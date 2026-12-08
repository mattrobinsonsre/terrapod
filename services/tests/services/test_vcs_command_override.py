"""`terrapod override` from a pull-request comment.

The real `gate_override_service.override` runs, with its row lock, gate reads and
per-gate writes mocked, so its capability filter is the one under test here. The
provider is faked at the dispatcher's `_pull_request` seam; the integration file
drives the real rows.
"""

import re
import uuid
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.auth import capabilities as cap
from terrapod.services import gate_override_service as gos
from terrapod.services import vcs_command_dispatcher as disp
from terrapod.services import vcs_command_parser
from terrapod.services.vcs_command_parser import parse
from terrapod.services.vcs_identity_service import Commenter
from tests.services.test_vcs_command_flag_refusal import (
    _GENERATED,
    _MALFORMED_TAILS,
    _MORE_MALFORMED,
)
from tests.services.test_vcs_command_stray_flag import (
    _ALLOWED_BODIES,
    _ALLOWED_TAILS,
    _NEXT_LINE_BODIES,
    _REFUSED_TAILS,
)
from tests.services.test_vcs_command_stray_flag_canonical import (
    _NO_DASH,
    _NOW_REFUSED,
    _POSITIONS,
    _PROSE,
    _PROSE_BELOW,
    _SEPARATORS,
    _W_FORMS,
    _WRAPPERS,
    _is_the_valid_ascii_form,
)

HEAD = "a" * 40
OLD = "b" * 40
CONN_ID = uuid.uuid4()
ALICE = SimpleNamespace(email="alice@example.com")
OVERRIDE = frozenset({cap.RUN_READ, cap.RUN_OVERRIDE})
POLICY_HELD = (("policy",), ())
_NO_RUN_ANYWHERE = "- no workspace on this pull request has a run to override\n"
_NO_RUN_LINE = "no run for this pull request, so nothing to override"
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _conn():
    return SimpleNamespace(id=CONN_ID, provider="github", server_url="")


def _sess():
    return SimpleNamespace(
        id=uuid.uuid4(),
        vcs_connection_id=CONN_ID,
        repo="org/repo",
        pr_number=7,
        state="open",
        head_sha=HEAD,
    )


def _ws(name="prod"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        vcs_repo_url="https://github.com/org/repo",
        vcs_workflow="apply_then_merge",
    )


def _run(sha=HEAD, status="planning"):
    return SimpleNamespace(
        id=uuid.uuid4(), vcs_commit_sha=sha, status=status, vcs_pull_request_number=7
    )


def _pr(author="9999", head=HEAD):
    return SimpleNamespace(author_user_id=author, head_sha=head, from_fork=False)


def _db():
    db = AsyncMock()
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=nested)
    nested.__aexit__ = AsyncMock(return_value=False)
    db.begin_nested = MagicMock(return_value=nested)
    return db


async def _override(
    body,
    names=("prod",),
    *,
    reason="accepted for this test",
    principal=ALICE,
    linked=None,
    caps=None,
    runs=None,
    holding=None,
    pr="default",
    author_email=None,
    allow_author=False,
    require_mapping=False,
    uid="4242",
):
    """`_route` for `body` over workspaces `names`; per-name `caps`, `runs`, `holding`.

    `reason` is APPENDED to the command line when the body carries none. A reason
    is required (#2749), and these tests are about authorization, stray flags and
    workspace scoping rather than about that requirement -- spelling one into all
    sixty-nine bodies would bury each test's own subject in boilerplate.

    It is appended only when the command line genuinely has none, decided by the
    real parser rather than by a string test, so a body that already carries one
    is untouched and a body whose reason the parser cannot see is treated as
    having none -- which is the behaviour under test.

    Pass `reason=""` to exercise the refusal itself; `TestAReasonIsRequired` does.
    """
    if reason:
        head, _, tail = body.partition("\n")
        parsed = parse(head)
        if parsed is not None and not (parsed.rest or "").strip():
            body = f"{head} {reason}" + (f"\n{tail}" if tail else "")
    candidates = [_ws(n) for n in names]
    caps = caps if caps is not None else dict.fromkeys(names, OVERRIDE)
    runs = runs if runs is not None else {n: _run() for n in names}
    holding = holding if holding is not None else dict.fromkeys(names, POLICY_HELD)
    by_id = {runs[n].id: n for n in runs if runs[n] is not None}

    async def _complete(db, run):
        run.status = "planned"
        return run

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(
            patch.object(
                disp,
                "_commenter_for",
                AsyncMock(
                    return_value=Commenter(
                        principal=principal,
                        linked=principal is not None if linked is None else linked,
                    )
                ),
            )
        )
        live = AsyncMock(side_effect=lambda db, p, ws: frozenset(caps[ws.name]))
        enter(
            patch(
                "terrapod.services.workspace_rbac_service.resolve_workspace_capabilities_for", live
            )
        )
        enter(patch.object(gos, "resolve_workspace_capabilities_for", live))
        enter(
            patch.object(
                disp,
                "_latest_pr_run",
                AsyncMock(side_effect=lambda db, ws, number: runs.get(ws.name)),
            )
        )
        pull = enter(
            patch.object(
                disp, "_pull_request", AsyncMock(return_value=_pr() if pr == "default" else pr)
            )
        )
        enter(patch.object(disp, "_linked_email", AsyncMock(return_value=author_email)))
        lock = enter(patch.object(gos, "_lock", AsyncMock(side_effect=lambda db, run: run)))
        enter(
            patch.object(
                gos, "_holding", AsyncMock(side_effect=lambda db, run: holding[by_id[run.id]])
            )
        )
        one = enter(patch.object(gos, "_override_one", AsyncMock(return_value=(object(), True))))
        enter(patch.object(gos.run_service, "complete_plan", AsyncMock(side_effect=_complete)))
        added = enter(patch.object(gos.audit_service, "add_audit_events", MagicMock()))
        reply = enter(patch.object(disp, "_post_reply", AsyncMock()))
        audit = enter(patch.object(disp, "log_vcs_action", AsyncMock()))
        enter(patch.object(disp, "enqueue_trigger", AsyncMock()))
        enter(patch("terrapod.config.settings.vcs.allow_author_override", allow_author))
        enter(
            patch(
                "terrapod.config.settings.vcs.require_identity_mapping_for_commands",
                require_mapping,
            )
        )
        accepted = await disp._route(
            _db(), parse(body), _conn(), _sess(), candidates, "octocat", uid
        )
    return SimpleNamespace(
        accepted=accepted,
        replies=[c.args[2] for c in reply.await_args_list],
        audit={c.kwargs["workspace_id"]: c.kwargs for c in audit.await_args_list},
        statuses=sorted(c.kwargs["status_code"] for c in audit.await_args_list),
        overridden=[(by_id[c.args[1].id], c.args[3]) for c in one.await_args_list],
        locked=lock.await_count,
        audit_rows=[e for c in added.call_args_list for e in c.args[1]],
        pull=pull,
        runs=runs,
    )


def _assert_usage(out):
    """The shared refusal: one usage reply, nothing locked or overridden, no audit row."""
    (body,) = out.replies
    assert body.startswith("This command was not run"), body
    assert out.locked == 0 and out.overridden == [] and out.statuses == []
    assert out.accepted is False


def _no_leak(replies):
    for body in replies:
        assert not _EMAIL.search(body), body
        assert parse(body) is None, body
        for line in body.splitlines():
            assert not line.lstrip().lower().startswith("terrapod"), line


class TestBareOverrideCoversEveryWorkspace:
    async def test_every_held_workspace_is_released_and_the_reply_says_what_was_done(self):
        out = await _override("terrapod override", ("net", "app"))

        assert out.overridden == [("net", "policy"), ("app", "policy")]
        assert out.accepted is True
        (body,) = out.replies
        assert "`@octocat`" in body and "`4242`" in body
        assert "`net`" in body and "`app`" in body and "`policy`" in body
        assert f"`{HEAD[:7]}`" in body
        assert f"run-{out.runs['net'].id}" in body
        # The reply carries the reason. It used to assert the opposite -- that a
        # BARE override produced no `Reason` line -- and that premise is gone with
        # #2749: there is no bare override to produce one, so the stronger
        # assertion is that the reason reaches the reply the commenter reads.
        assert "Reason: `accepted for this test`" in body
        assert out.statuses == [200, 200]
        _no_leak(out.replies)

    async def test_the_service_is_told_who_and_from_where(self):
        out = await _override("terrapod override -W prod looks fine")

        (row,) = out.audit_rows
        assert (row["actor_email"], row["actor_type"], row["origin"]) == (
            "alice@example.com",
            "vcs_user",
            "pr_comment",
        )
        assert (row["actor_login"], row["actor_id"]) == ("octocat", "4242")
        assert "looks fine" in row["detail"]
        assert "Reason: `looks fine`" in out.replies[0]

    async def test_a_workspace_flag_scopes_the_command_to_one(self):
        workspaces = [_ws("prod"), _ws("dev")]
        sess_res = MagicMock(scalar_one_or_none=MagicMock(return_value=_sess()))
        ws_res = MagicMock(scalars=MagicMock(return_value=MagicMock(all=lambda: workspaces)))
        db = AsyncMock()
        db.get = AsyncMock(return_value=_conn())
        db.execute = AsyncMock(side_effect=[sess_res, ws_res])

        @asynccontextmanager
        async def _cm():
            yield db

        with patch.multiple(
            disp,
            get_db_session=MagicMock(return_value=_cm()),
            _react=AsyncMock(return_value=1),
            _unreact=AsyncMock(),
            _route=AsyncMock(return_value=True),
            _actor_push_access=AsyncMock(return_value=False),
        ):
            await disp.handle_vcs_comment_dispatch(
                {
                    "connection_id": str(CONN_ID),
                    "repo": "org/repo",
                    "pr_number": 7,
                    "comment_id": "99",
                    "actor_login": "octocat",
                    "actor_user_id": "4242",
                    "body": "terrapod override -W prod",
                }
            )
            routed = disp._route.await_args
            push = disp._actor_push_access.await_count

        assert [ws.name for ws in routed.args[4]] == ["prod"]
        assert push == 0, "a linked reviewer does not also need push access to override"


class TestWhoMayOverride:
    @pytest.mark.parametrize("key", [False, True])
    async def test_an_unlinked_commenter_is_refused_whatever_the_key(self, key):
        out = await _override("terrapod override", principal=None, require_mapping=key)

        assert out.locked == 0 and out.overridden == []
        assert out.accepted is False
        (body,) = out.replies
        assert "`@octocat`" in body and "`4242`" in body and "not linked" in body
        assert "settings" in body and "#linking-your-vcs-identity" in body
        assert "/settings/vcs-identities" not in body, "that page may not exist yet"
        # Anyone can comment and override needs no push access, so no audit rows.
        assert out.statuses == []
        _no_leak(out.replies)

    async def test_an_unlinked_commenter_writes_no_row_however_many_workspaces(self):
        out = await _override("terrapod override", ("a", "b", "c"), principal=None)

        assert out.statuses == [] and len(out.replies) == 1

    async def test_an_unattributable_commenter_writes_no_row_either(self):
        with patch.object(disp, "_commenter_for", AsyncMock(side_effect=RuntimeError("db"))):
            with (
                patch.object(disp, "_post_reply", AsyncMock()) as reply,
                patch.object(disp, "log_vcs_action", AsyncMock()) as audit,
                patch.object(disp, "enqueue_trigger", AsyncMock()),
            ):
                accepted = await disp._route(
                    _db(),
                    parse("terrapod override"),
                    _conn(),
                    _sess(),
                    [_ws(), _ws("b")],
                    "octocat",
                    "4242",
                )
        assert accepted is False
        assert "could not" in reply.await_args.args[2]
        audit.assert_not_awaited()

    async def test_a_link_whose_owner_is_inactive_is_refused(self):
        out = await _override("terrapod override", principal=None, linked=True)

        assert out.overridden == [] and out.accepted is False
        assert "not active" in out.replies[0]

    async def test_linked_without_run_override_is_refused_with_the_capability_named(self):
        out = await _override("terrapod override", caps={"prod": {cap.RUN_READ}})

        assert out.overridden == []
        assert out.accepted is False
        assert "`run:override`" in out.replies[0]
        assert out.statuses == [403]
        _no_leak(out.replies)

    async def test_a_post_plan_task_needs_run_task_manage(self):
        held = {"prod": (("run-task",), ())}
        refused = await _override("terrapod override", holding=held)
        allowed = await _override(
            "terrapod override",
            holding=held,
            caps={"prod": OVERRIDE | {cap.RUN_TASK_MANAGE}},
        )

        assert refused.overridden == [] and "`run-task:manage`" in refused.replies[0]
        assert allowed.overridden == [("prod", "run-task")]

    async def test_a_partial_refusal_releases_only_what_the_actor_may_release(self):
        out = await _override(
            "terrapod override",
            ("mine", "theirs"),
            caps={"mine": OVERRIDE, "theirs": {cap.RUN_READ}},
        )

        assert out.overridden == [("mine", "policy")]
        assert out.accepted is True
        (body,) = out.replies
        assert "`theirs`" in body and "`run:override`" in body
        assert out.statuses == [200, 403]

    async def test_a_gate_held_alongside_one_the_actor_lacks_is_overridden_and_the_rest_named(
        self,
    ):
        out = await _override("terrapod override", holding={"prod": (("run-task", "policy"), ())})

        assert out.overridden == [("prod", "policy")]
        assert "`run-task:manage`" in out.replies[0]


class TestWhichRunIsOverridden:
    async def test_a_run_at_an_older_commit_is_refused_as_stale(self):
        out = await _override("terrapod override", runs={"prod": _run(sha=OLD)})

        assert out.locked == 0 and out.overridden == []
        assert out.accepted is False
        assert "newer commit" in out.replies[0]
        assert out.statuses == [403]

    async def test_the_providers_head_decides_staleness_not_the_session(self):
        out = await _override("terrapod override", pr=_pr(head=OLD))

        assert out.overridden == []
        assert "newer commit" in out.replies[0]

    async def test_a_run_not_held_at_a_gate_has_nothing_to_override(self):
        out = await _override("terrapod override", holding={"prod": ((), ())})

        assert out.overridden == []
        assert out.accepted is False
        assert "nothing to override" in out.replies[0]
        assert out.statuses == [], "doing nothing is not audited as a 200"

    async def test_already_overridden_is_a_no_op(self):
        # `_lock` re-reads; an overridden run is no longer held, so `_holding` finds nothing.
        out = await _override(
            "terrapod override", runs={"prod": _run(status="planned")}, holding={"prod": ((), ())}
        )

        assert out.overridden == [] and out.audit_rows == []
        assert "nothing to override" in out.replies[0]

    async def test_when_the_only_workspace_has_no_run_the_reply_is_the_fallback_line(self):
        out = await _override("terrapod override", runs={"prod": None})

        assert out.locked == 0
        assert _NO_RUN_ANYWHERE in out.replies[0]
        assert out.statuses == []

    async def test_only_workspaces_acted_on_or_refused_are_audited(self):
        out = await _override(
            "terrapod override",
            ("held", "idle", "stale", "none"),
            runs={"held": _run(), "idle": _run(), "stale": _run(sha=OLD), "none": None},
            holding={"held": POLICY_HELD, "idle": ((), ()), "stale": POLICY_HELD},
        )

        assert out.statuses == [200, 403]

    async def test_a_provider_that_names_no_head_commit_refuses(self):
        out = await _override("terrapod override", pr=_pr(head=""))

        assert out.locked == 0 and out.overridden == []
        assert out.accepted is False
        assert "could not" in out.replies[0]

    async def test_a_final_failure_is_reported_and_never_overridden(self):
        out = await _override(
            "terrapod override",
            runs={"prod": _run(status="planned")},
            holding={"prod": ((), ("run-task",))},
            caps={"prod": OVERRIDE | {cap.RUN_TASK_MANAGE}},
        )

        assert out.overridden == []
        assert out.accepted is False
        assert "final" in out.replies[0]
        assert out.statuses == [403]


class TestThePullRequestsAuthor:
    async def test_the_author_may_not_override_their_own_pr(self):
        out = await _override("terrapod override", pr=_pr(author="4242"))

        assert out.locked == 0 and out.overridden == []
        assert out.accepted is False
        assert "opened this pull request" in out.replies[0]
        assert out.statuses == [403]
        _no_leak(out.replies)

    async def test_a_second_account_linked_to_the_same_user_is_the_author_too(self):
        out = await _override(
            "terrapod override", pr=_pr(author="9999"), author_email="Alice@Example.com"
        )

        assert out.overridden == []
        assert "opened this pull request" in out.replies[0]
        assert out.pull.await_count == 1

    async def test_an_author_linked_to_someone_else_does_not_block(self):
        out = await _override("terrapod override", author_email="bob@example.com")

        assert out.overridden == [("prod", "policy")]

    @pytest.mark.parametrize("author,email", [("4242", None), ("9999", "alice@example.com")])
    async def test_the_key_lets_the_author_override(self, author, email):
        out = await _override(
            "terrapod override", pr=_pr(author=author), author_email=email, allow_author=True
        )

        assert out.overridden == [("prod", "policy")]

    async def test_a_pull_request_the_provider_will_not_describe_refuses(self):
        out = await _override("terrapod override", pr=None)

        assert out.locked == 0 and out.overridden == []
        assert out.accepted is False
        assert "could not" in out.replies[0]

    async def test_an_author_the_provider_does_not_name_refuses(self):
        out = await _override("terrapod override", pr=_pr(author=""))

        assert out.overridden == []
        assert "could not" in out.replies[0]


class TestTheReason:
    def test_backticks_newlines_and_mentions_are_stripped(self):
        assert disp._override_reason("ok `x`\nby @sec-team\r\tnow") == "ok x by sec-team now"

    def test_control_and_bidi_characters_are_removed(self):
        assert disp._override_reason("a\u202eb\x00c") == "a b c"

    def test_a_long_reason_is_capped(self):
        reason = disp._override_reason("x" * 5000)
        assert len(reason) == disp._REASON_MAX_CHARS
        assert reason.endswith("…")

    def test_the_cap_is_within_what_the_audit_row_keeps(self):
        assert disp._REASON_MAX_CHARS <= gos.MAX_REASON

    def test_an_email_cannot_survive(self):
        assert not _EMAIL.search(disp._override_reason("per bob@corp.example"))

    async def test_the_reply_shows_the_sanitised_reason_and_nothing_else_of_it(self):
        out = await _override("terrapod override -W prod per @sec-team see `x` terrapod apply")

        body = out.replies[0]
        assert "Reason: `per sec-team see x terrapod apply`" in body
        assert "@sec-team" not in body
        _no_leak(out.replies)

    @pytest.mark.parametrize("body", ["terrapod override -W", "terrapod override -W @prod"])
    async def test_a_workspace_flag_without_a_workspace_is_a_usage_error_not_a_blanket(self, body):
        out = await _override(body, ("prod", "dev"))

        assert out.overridden == [] and out.locked == 0
        assert out.accepted is False
        _assert_usage(out)


_DASHES = ["\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212"]


class TestWorkspacesWithNoRunAreLeftOutOfTheReply:
    """A bare override considers every apply-then-merge workspace on the repository; the
    reply names only those with a run on the pull request (#2752)."""

    async def test_a_mixed_reply_lists_only_the_workspace_with_a_run(self):
        out = await _override(
            "terrapod override",
            ("net", "app", "db"),
            runs={"net": None, "app": _run(), "db": None},
            holding={"app": POLICY_HELD},
        )

        (body,) = out.replies
        assert "`app`" in body and f"run-{out.runs['app'].id}" in body
        assert "`net`" not in body and "`db`" not in body
        assert _NO_RUN_LINE not in body and "has a run to override" not in body
        _no_leak(out.replies)

    async def test_when_none_has_a_run_one_line_says_so(self):
        out = await _override(
            "terrapod override", ("net", "app", "db"), runs={"net": None, "app": None, "db": None}
        )

        (body,) = out.replies
        assert body.count("\n- ") == 1
        assert _NO_RUN_ANYWHERE in body
        for name in ("net", "app", "db"):
            assert f"`{name}`" not in body
        assert _NO_RUN_LINE not in body
        assert "Reason: `accepted for this test`" in body
        assert out.locked == 0 and out.overridden == [] and out.statuses == []
        _no_leak(out.replies)

    async def test_a_named_workspace_with_no_run_keeps_its_own_line(self):
        out = await _override("terrapod override -W prod looks fine", runs={"prod": None})

        (body,) = out.replies
        assert f"- `prod`: {_NO_RUN_LINE}\n" in body
        assert "has a run to override" not in body
        assert out.locked == 0 and out.overridden == [] and out.statuses == []

    async def test_what_is_released_and_refused_does_not_change_with_the_skipped_ones(self):
        out = await _override(
            "terrapod override",
            ("held", "idle", "stale", "none", "also-none"),
            runs={
                "held": _run(),
                "idle": _run(),
                "stale": _run(sha=OLD),
                "none": None,
                "also-none": None,
            },
            holding={"held": POLICY_HELD, "idle": ((), ()), "stale": POLICY_HELD},
        )

        assert out.overridden == [("held", "policy")]
        assert out.statuses == [200, 403]
        assert out.accepted is True
        (body,) = out.replies
        assert "`held`" in body and "`idle`" in body and "`stale`" in body
        assert "newer commit" in body
        assert "`none`" not in body and "`also-none`" not in body

    async def test_when_none_has_a_run_the_comment_still_draws_the_rejected_outcome(self):
        out = await _override("terrapod override", ("net", "app"), runs={"net": None, "app": None})

        assert out.accepted is False


#: Enough workspaces to fold, derived from the threshold rather than written as a
#: number, so raising `_FOLD_ABOVE` cannot leave these tests asserting the unfolded
#: path while their names still claim to test the fold (#2756).
_MANY = tuple(f"ws{i}" for i in range(disp._FOLD_ABOVE + 1))


def _summary_of(body: str) -> str:
    """The text inside the fold's `<summary>` element, for an exact comparison.

    Asserting on the element rather than on a substring of the whole body also keeps
    a literal `<summary>6` out of an assert line, where `check_gate_floors` reads the
    `>` and the digit after it as a numeric floor. Its matcher is broad on purpose,
    and that breadth is what lets it catch a lower-bound assertion on a plain local
    count, so the assertion moves rather than the gate.
    """
    return body.partition("<summary>")[2].partition("</summary>")[0]


class TestALongReplyFoldsItsList:
    """A reply listing more than `_FOLD_ABOVE` workspaces goes inside a collapsed
    `<details>` block under a count summary; the header and the reason stay outside it
    (#2752). The threshold sits above the two-workspace reply #2752 was reported
    about, so that one still reads in the thread (#2756)."""

    async def test_the_list_is_folded_under_a_summary_and_the_reason_stays_outside(self):
        out = await _override("terrapod override", _MANY)

        (body,) = out.replies
        head, _, rest = body.partition("<details>")
        assert head.endswith("pinned roles:\n\n"), head
        want = f"{len(_MANY)} workspaces: {len(_MANY)} released"
        assert rest.startswith(f"<summary>{want}</summary>\n\n- `ws0`: ")
        inner, _, after = rest.partition("</details>")
        for name in _MANY:
            assert f"- `{name}`: " in inner
        assert inner.endswith("\n\n")
        assert after == "\n\nReason: `accepted for this test`"
        assert "<details open" not in body and "<details>" in body
        assert body.count("<details>") == body.count("</details>") == 1
        _no_leak(out.replies)

    async def test_the_threshold_is_above_the_two_workspace_reply_the_issue_reported(self):
        """#2752 describes "a PR that touches two of them", so that reply must not be the
        one that gets collapsed: its actionable half would be behind a click."""
        (body,) = (await _override("terrapod override", ("net", "app"))).replies

        assert "<details>" not in body and "workspaces:" not in body
        assert "- `net`: " in body and "- `app`: " in body

    async def test_the_fold_starts_one_line_above_the_threshold(self):
        at = tuple(f"ws{i}" for i in range(disp._FOLD_ABOVE))
        above = tuple(f"ws{i}" for i in range(disp._FOLD_ABOVE + 1))

        (body_at,) = (await _override("terrapod override", at)).replies
        (body_above,) = (await _override("terrapod override", above)).replies

        assert "<details>" not in body_at and "workspaces:" not in body_at
        assert f"- `ws{disp._FOLD_ABOVE - 1}`: " in body_at
        assert "<details>" in body_above

    async def test_the_summary_counts_match_what_the_loop_did(self):
        names = ("held-a", "held-b", "held-c", "partly", "idle", "stale", "none")
        out = await _override(
            "terrapod override",
            names,
            runs={
                "held-a": _run(),
                "held-b": _run(),
                "held-c": _run(),
                "partly": _run(),
                "idle": _run(),
                "stale": _run(sha=OLD),
                "none": None,
            },
            holding={
                "held-a": POLICY_HELD,
                "held-b": POLICY_HELD,
                "held-c": POLICY_HELD,
                # Released AND still held: the soft gate goes, the hard-failed one stays.
                "partly": ((gos.POLICY,), (gos.SECURITY_SCAN,)),
                "idle": ((), ()),
                "stale": POLICY_HELD,
            },
        )

        (body,) = out.replies
        want = "6 workspaces: 3 released, 1 still held, 1 refused, 1 nothing to override"
        assert _summary_of(body) == want
        assert "`none`" not in body
        # `released` itself is unchanged: `partly` is in it, and drives the reaction.
        assert out.accepted is True

    async def test_a_released_workspace_whose_run_is_still_held_is_counted_apart(self):
        """Overridden AND final. `elif not result.overridden` keeps such a workspace out
        of `refused`, so before #2756 the summary counted it as a plain release."""
        out = await _override(
            "terrapod override",
            ("partly", *_MANY[:5]),
            holding={
                "partly": ((gos.POLICY,), (gos.SECURITY_SCAN,)),
                **dict.fromkeys(_MANY[:5], POLICY_HELD),
            },
        )

        (body,) = out.replies
        assert _summary_of(body) == "6 workspaces: 5 released, 1 still held"
        assert "that verdict is final" in body

    async def test_a_gate_refused_for_capability_also_counts_as_still_held(self):
        """One gate released, another refused because the actor lacks its capability:
        the run is still held, and the workspace is not in `refused` either."""
        out = await _override(
            "terrapod override",
            ("partly", *_MANY[:5]),
            holding={
                "partly": ((gos.POLICY, gos.RUN_TASK), ()),
                **dict.fromkeys(_MANY[:5], POLICY_HELD),
            },
        )

        (body,) = out.replies
        assert _summary_of(body) == "6 workspaces: 5 released, 1 still held"
        assert f"`{gos.RUN_TASK}` needs `{cap.RUN_TASK_MANAGE}`" in body

    async def test_a_release_whose_run_did_not_move_on_is_counted_apart(self):
        """The rollback path: the service committed the release and then failed, so the
        gates are open and the run is going nowhere. This is the shape that read as
        "6 released" before #2756 -- the summary now says every one needs a look."""
        with (
            patch.object(gos, "override", AsyncMock(side_effect=RuntimeError("boom"))),
            patch.object(disp, "_released_since", AsyncMock(return_value=True)),
        ):
            out = await _override("terrapod override", _MANY)

        (body,) = out.replies
        assert f"<summary>{len(_MANY)} workspaces: {len(_MANY)} still held</summary>" in body
        assert "released" not in body.partition("</summary>")[0]
        assert "did not move on" in body

    async def test_a_zero_part_is_left_out_of_the_summary(self):
        out = await _override(
            "terrapod override",
            (*_MANY[:5], "idle"),
            holding={**dict.fromkeys(_MANY[:5], POLICY_HELD), "idle": ((), ())},
        )

        (body,) = out.replies
        want = "6 workspaces: 5 released, 1 nothing to override"
        assert _summary_of(body) == want

    async def test_a_single_line_reply_has_no_details_block(self):
        out = await _override("terrapod override", ("prod",))

        (body,) = out.replies
        assert "<details>" not in body and "</details>" not in body
        assert "workspaces:" not in body
        assert "\n\n- `prod`: overrode `policy`" in body

    @pytest.mark.parametrize("name", ["</details><img src=x>", "a`b</details>", "`</details>`"])
    async def test_a_hostile_workspace_name_cannot_close_the_block(self, name):
        out = await _override("terrapod override", (name, *_MANY[:5]))

        (body,) = out.replies
        outside = re.sub(r"`[^`]*`", "", body)
        assert outside.count("</details>") == 1
        assert outside.count("<details>") == 1
        assert "<img" not in outside
        assert "- `" + disp._inline_code(name) + "`: " in body

    def test_the_builder_escapes_its_summary(self):
        """The builder interpolates into raw HTML, so it carries the guarantee itself
        rather than trusting the caller to pass counts (#2756)."""
        args = ("github", "octocat", "4242")
        many = [f"`ws{i}`: one" for i in range(disp._FOLD_ABOVE + 1)]
        hostile = "</summary><img src=https://attacker.example/pixel.png>"

        body = disp._override_body(*args, many, "why", hostile)

        assert hostile not in body
        assert "&lt;/summary&gt;&lt;img" in body
        assert body.count("<summary>") == body.count("</summary>") == 1
        assert "<img" not in body

    def test_a_counts_only_summary_is_unchanged_by_the_escaping(self):
        args = ("github", "octocat", "4242")
        many = [f"`ws{i}`: one" for i in range(disp._FOLD_ABOVE + 1)]
        want = "6 workspaces: 4 released, 1 still held, 1 refused"

        assert _summary_of(disp._override_body(*args, many, "why", want)) == want

    def test_the_builder_folds_only_above_the_threshold_and_with_a_summary(self):
        args = ("github", "octocat", "4242")
        many = [f"`ws{i}`: one" for i in range(disp._FOLD_ABOVE + 1)]
        want = f"{len(many)} workspaces: {len(many)} released"

        folded = disp._override_body(*args, many, "why", want)
        assert folded.endswith(
            f"<details><summary>{want}</summary>\n\n"
            + "\n".join(f"- {line}" for line in many)
            + "\n\n</details>\n\nReason: `why`"
        )
        # No summary: never folded, however long the list.
        assert disp._override_body(*args, many, "why") == disp._override_body(
            *args, many, "why", ""
        )
        assert "<details>" not in disp._override_body(*args, many, "why")
        # At the threshold, not above it.
        assert "<details>" not in disp._override_body(*args, many[:-1], "why", want)
        assert disp._override_body(*args, many[:1], "why", "x").endswith(
            "pinned roles:\n\n- `ws0`: one\n\nReason: `why`"
        )

    async def test_the_refusal_reply_is_unchanged(self):
        out = await _override("terrapod override", _MANY, pr=None)

        (body,) = out.replies
        assert "<details>" not in body
        assert "\n\n- Terrapod could not ask the provider" in body


class TestALookAlikeFlagNeverWidensTheScope:
    """Phones and smart punctuation turn `-W` into an en or em dash; that must not read
    as "no workspace", which would override every one."""

    @pytest.mark.parametrize("dash", _DASHES)
    @pytest.mark.parametrize("flag", ["{d}W prod ok", "{d}{d}workspace prod", "{d}workspace=prod"])
    async def test_each_unicode_dash_is_a_usage_error(self, dash, flag):
        out = await _override(f"terrapod override {flag.format(d=dash)}", ("prod", "dev"))

        assert out.locked == 0 and out.overridden == []
        _assert_usage(out)
        assert out.statuses == []

    @pytest.mark.parametrize(
        "body",
        [
            "terrapod override \u2014workspace prod ok",
            "terrapod override \u2013W prod",
            "terrapod override -W\u00a0prod",
            "terrapod override -W\u2003prod",
            "terrapod override \u2014 W prod",
            "terrapod override -- workspace prod",
            "terrapod override -W prod/x why",
            "terrapod override -W prod;rm why",
            'terrapod override "-W prod"',
            "terrapod override (-W prod)",
            "terrapod override ---W prod",
            "terrapod override \uff0dW prod",
            "terrapod override \ufe63W prod",
            "terrapod override \ufe58W prod",
            "terrapod override \u2e3aW prod",
            "terrapod override \u2e3bW prod",
            "terrapod override \uff0d\uff0dworkspace prod",
            "terrapod override \ufe63-workspace=prod",
            "terrapod override ok (\u2014W prod)",
            "terrapod override -W prod,stage",
            "terrapod override ok -ish",
        ],
    )
    async def test_named_look_alikes_are_usage_errors(self, body):
        out = await _override(body, ("prod", "dev"))

        assert out.locked == 0 and out.overridden == []
        _assert_usage(out)

    async def test_a_dash_in_prose_is_still_a_reason(self):
        out = await _override("terrapod override reviewed \u2014 looks fine")

        assert out.overridden == [("prod", "policy")]
        assert "Reason: `reviewed \u2014 looks fine`" in out.replies[0]

    @pytest.mark.parametrize(
        "reason", ["pre-prod is ready", "- fine", "reviewed \u2014 ok", "re-run, ok", "a - b"]
    )
    async def test_ordinary_prose_with_dashes_is_allowed(self, reason):
        out = await _override(f"terrapod override {reason}")

        assert out.overridden == [("prod", "policy")], reason

    def test_override_uses_the_shared_rule_and_its_dash_set(self):
        """One rule for every verb: the parser's, not a copy in the dispatcher."""
        for ch in ("-", "\u2010", "\u2014", "\u2212", "\ufe58", "\ufe63", "\uff0d", "\u2e3a"):
            assert ch in vcs_command_parser.DASHES, hex(ord(ch))
        assert vcs_command_parser.find_stray_flag("pre-prod is ready") is None
        assert vcs_command_parser.find_stray_flag('"-W prod"') == '"-W'
        for name in ("_has_stray_flag", "_STRAY_FLAG", "_dash_chars", "_OVERRIDE_USAGE_BODY"):
            assert not hasattr(disp, name), name

    async def test_a_trailing_comma_at_the_end_is_allowed(self):
        out = await _override("terrapod override -W prod,")

        assert out.overridden == [("prod", "policy")]

    async def test_a_comma_may_follow_the_workspace(self):
        out = await _override("terrapod override -W prod, reviewed")

        assert out.overridden == [("prod", "policy")]
        assert "Reason: `reviewed`" in out.replies[0]


class TestAnEditedOverrideIsNotActedOn:
    async def test_an_edited_webhook_event_is_dropped_before_anything_happens(self):
        with patch.multiple(
            disp,
            get_db_session=MagicMock(),
            _react=AsyncMock(),
            _route=AsyncMock(),
        ):
            await disp.handle_vcs_comment_dispatch(
                {
                    "connection_id": str(CONN_ID),
                    "repo": "org/repo",
                    "pr_number": 7,
                    "comment_id": "99",
                    "actor_login": "octocat",
                    "actor_user_id": "4242",
                    "sender_user_id": "4242",
                    "edited": True,
                    "body": "terrapod override",
                }
            )
            assert disp._route.await_count == 0
            assert disp._react.await_count == 0
            assert disp.get_db_session.call_count == 0


#: The shared rule's allowed prose (its flag-refusal test), with the workspace it scopes to.
_PROSE_ALLOWED = [
    ("-W prod please", "prod"),
    ("-W prod, thanks", "prod"),
    ("now -- thanks", None),
    ("- looks good", None),
    ("when pre-prod is ready", None),
    ("after the non-breaking change lands", None),
    ("it costs -5% and -1 point", None),
    ("(-) (--) ---", None),
    ("# please", None),
    ("e-mail me: a-b@example.com", None),
    ("--workspace=prod then wait", "prod"),
    ("because reasons --workspace prod", "prod"),
    ("-W prod.v2_x-1", "prod.v2_x-1"),
    ("-W prod, then wait", "prod"),
    ("-W prod,", "prod"),
    ("reviewed \u2014 ok", None),
    ("reviewed \u2013 ok -W prod", "prod"),
    ("it works now\u2014thanks", None),
    ("\u2014 thanks", None),
    ("-- thanks -W prod", "prod"),
    ("(see the pre-prod notes)", None),
    ('"pre-prod" is ready', None),
    ("-- \u2014 -", None),
    ("reviewed \u2014 looks fine", None),
    ("re-run, ok", None),
    ("a - b", None),
    ("- fine", None),
    ("-W prod, reviewed", "prod"),
    ("-1 or -5% or (-)", None),
]

_SHARED_REFUSED = sorted(
    {f"terrapod override {t}" for t in _REFUSED_TAILS + _GENERATED + _MORE_MALFORMED}
    | {f"terrapod override {t}" for t, _ in _MALFORMED_TAILS}
    | {b.format(verb="override") for b in _NEXT_LINE_BODIES}
    | {f"terrapod override{t}" for t in _NOW_REFUSED}
)
_SHARED_ALLOWED = sorted(
    {(f"terrapod override {t}", ws) for t, ws in _ALLOWED_TAILS + _PROSE_ALLOWED}
    | {
        (b.format(verb="override"), "prod" if b.startswith("terrapod {verb} -W prod") else None)
        for b in _ALLOWED_BODIES
    }
    | {(f"terrapod override {t}", None) for t in _PROSE}
    | {(f"terrapod override\n{t}", None) for t in _PROSE + _PROSE_BELOW}
    # No dash at all is prose (documented): it overrides every workspace.
    | {(f"terrapod override{t}", None) for t in _NO_DASH}
)


class TestTheSharedStrayFlagRuleCoversOverride:
    """Every input the shared rule refuses for plan/apply/unlock is refused for override
    too, through the real parser and dispatcher, and nothing is released or audited."""

    @pytest.mark.parametrize("body", _SHARED_REFUSED)
    async def test_refused_with_the_usage_reply(self, body):
        assert parse(body).usage_error is not None, body
        _assert_usage(await _override(body, ("prod", "staging")))

    @pytest.mark.parametrize(("body", "workspace"), _SHARED_ALLOWED)
    async def test_allowed_prose_still_overrides(self, body, workspace):
        cmd = parse(body)
        assert (cmd.usage_error, cmd.workspace) == (None, workspace), body
        out = await _override(body, (workspace or "prod",))
        assert out.overridden == [(workspace or "prod", "policy")], body

    @pytest.mark.parametrize(
        "body",
        [
            "terrapod override reviewed\n-W prod",
            "terrapod override\n-W prod",
            "terrapod override ok -ish",
        ],
    )
    async def test_a_flag_on_the_next_line_never_widens_an_override(self, body):
        _assert_usage(await _override(body, ("prod", "staging")))

    async def test_a_reason_is_the_command_line_only(self):
        """Lines below are read for flags, never as reason, so a reason must fit on the line."""
        out = await _override("terrapod override reviewed\nwith the security team")

        assert out.overridden == [("prod", "policy")]
        assert "Reason: `reviewed`" in out.replies[0]
        assert "security team" not in out.replies[0]

    @pytest.mark.parametrize(
        "below",
        [
            (
                "> This command was not run: Terrapod could not read `\u2014W`.\n"
                "> Retype the command, for example `terrapod apply -W prod`."
            ),
            "terrapod apply -W prod",
            "```\nterraform plan -var x=1\n-W prod\n```",
            "> - `prod`: `policy` needs `run:override`\n> Comment `terrapod override -W prod`",
        ],
        ids=["quoted-usage-reply", "later-command", "fenced-flag", "quoted-status-hint"],
    )
    async def test_anything_flag_like_below_the_command_refuses_it(self, below):
        _assert_usage(await _override(f"terrapod override looks fine\n{below}", ("prod", "dev")))


def test_no_combinatorial_variant_widens_an_override():
    """The shared rule's sweep (positions x wrappers x dashes x W forms x separators),
    for `override`, at the parser: only the ASCII `-W prod` on the command line scopes."""
    import itertools

    from terrapod.services.vcs_command_parser import DASHES, WEAK_DASHES

    dashes = sorted(set(DASHES) | set(WEAK_DASHES))
    checked, widened = 0, []
    for (position, template), (opener, closer), dash, w, (sep, zw) in itertools.product(
        _POSITIONS.items(), _WRAPPERS, dashes, _W_FORMS, _SEPARATORS
    ):
        x = f"{opener}{dash}{zw}{w}{sep}prod{closer}"
        c = parse(template.format(verb="override", x=x))
        checked += 1
        if _is_the_valid_ascii_form(position, opener, closer, dash, w, sep, zw):
            assert (c.workspace, c.usage_error) == ("prod", None), ascii(x)
        elif not (c.usage_error and c.workspace is None):
            widened.append((position, ascii(x)))
    assert not widened, widened[:20]
    assert checked == len(_POSITIONS) * len(_WRAPPERS) * len(dashes) * len(_W_FORMS) * 5


class TestAReasonIsRequired:
    """A bare `terrapod override` is refused, with an instruction (#2749).

    Every other test here gets a reason appended by `_override`, so nothing else
    would notice the requirement going away. `reason=""` is how a test opts out
    of that and exercises the real thing.
    """

    async def test_a_bare_override_is_refused(self):
        out = await _override("terrapod override", ("prod",), reason="")

        assert out.overridden == []
        assert out.accepted is False

    async def test_the_reply_shows_the_form_rather_than_scolding(self):
        """An instruction, not an error: the commenter did the right thing and
        left out the one part the audit record needs."""
        out = await _override("terrapod override", ("prod",), reason="")

        (body,) = out.replies
        assert "reason is required" in body.lower()
        # The same-line form, which is the only one the parser can read: `rest`
        # is the text after the verb on ONE logical line, so a reason on the
        # next line is not a reason at all and the reply must not imply it is.
        assert "terrapod override accepted" in body
        _no_leak(out.replies)

    async def test_it_is_refused_before_the_provider_is_asked(self):
        """Cheap refusal: no pull request is fetched for a comment that cannot
        proceed, so a malformed command costs one reply rather than a round trip."""
        out = await _override("terrapod override", ("prod",), reason="", pr=None)

        assert out.overridden == []
        assert out.accepted is False

    async def test_a_reason_on_the_next_line_does_not_count(self):
        """The consequence of the parser's one-logical-line contract, pinned so
        it is a decision rather than a surprise: this is refused, and the reply
        is what teaches the same-line form."""
        out = await _override("terrapod override\naccepted for this release", ("prod",), reason="")

        assert out.overridden == []
        assert out.accepted is False
