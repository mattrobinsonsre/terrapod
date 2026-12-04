"""The PR status comment says which gates were overridden, by which VCS account and
why, and invites `terrapod override` only while an overridable gate holds the run."""

from types import SimpleNamespace

import pytest

from terrapod.services import gate_override_service as gos
from terrapod.services.vcs_status_comment import (
    COMMENT_MAX_CHARS,
    GateVerdict,
    _gate_overridable,
    _Row,
    _verdict_from_ai_policy,
    _verdict_from_scan,
    _verdict_from_stage,
    _verdicts_from_evaluations,
    _with_overriders,
    render_comment,
)

PASSED = GateVerdict("policy", "guardrails", True, "mandatory")
FAILED = GateVerdict("policy", "guardrails", False, "mandatory")
OVERRIDDEN = GateVerdict("policy", "guardrails", True, "mandatory", overridden=True)
AI_UNRULED = GateVerdict(
    "ai-policy", "AI policy gate (awaiting verdict)", False, "mandatory", pending=True
)


def _row(name="prod", gates=(), mode="apply_then_merge", resource_list=None):
    return _Row(
        name, mode, "+1", "not applied", "yes", None, tuple(gates), resource_list=resource_list
    )


def _gate_lines(out):
    return [ln for ln in out.splitlines() if ln.startswith("- ")]


class TestAnOverrideIsNotAPass:
    def test_an_overridden_policy_failure_is_marked_overridden(self):
        (v,) = _verdicts_from_evaluations([("g", "mandatory", "failed", "alice@example.com")])
        assert (v.passed, v.overridden) == (True, True)
        (p,) = _verdicts_from_evaluations([("g", "mandatory", "passed", None)])
        assert (p.passed, p.overridden) == (True, False)

    def test_an_overridden_scan_is_marked_overridden(self):
        assert _verdict_from_scan("enforced", "failed", "a@example.com").overridden is True
        assert _verdict_from_scan("enforced", "passed", None).overridden is False

    def test_an_overridden_stage_is_marked_overridden(self):
        assert _verdict_from_stage("overridden").overridden is True
        assert _verdict_from_stage("passed").overridden is False

    def test_an_overridden_ai_gate_is_marked_overridden(self):
        row = SimpleNamespace(overridden_by="a@example.com", outcome="overridden")
        v = _verdict_from_ai_policy(row, "mandatory", held=False)
        assert (v.passed, v.overridden) == (True, True)
        clear = _verdict_from_ai_policy(
            SimpleNamespace(overridden_by=None, outcome="passed"), "mandatory", held=False
        )
        assert clear.overridden is False

    def test_the_rendered_line_differs_from_a_pass(self):
        (passed,) = _gate_lines(render_comment([_row(gates=[PASSED])]))
        (overridden,) = _gate_lines(render_comment([_row(gates=[OVERRIDDEN])]))
        assert passed != overridden
        assert "overridden" in overridden and "overridden" not in passed
        assert "🟢" not in overridden

    def test_the_summary_counts_overrides_rather_than_saying_all_passed(self):
        out = render_comment([_row(gates=[PASSED, OVERRIDDEN])])
        summary = next(ln for ln in out.splitlines() if "<summary>" in ln)
        assert "1 overridden" in summary
        assert "all gates passed" not in summary


class TestWhoAndWhy:
    def test_the_vcs_login_and_reason_are_shown(self):
        v = GateVerdict(
            "policy",
            "guardrails",
            True,
            "mandatory",
            overridden=True,
            overridden_by_login="octocat",
            override_reason="reviewed with security",
        )
        out = render_comment([_row(gates=[v])])
        (line,) = _gate_lines(out)
        assert "`@octocat`" in line
        assert "`@octocat`: `reviewed with security`" in out

    def test_an_override_with_no_comment_record_names_nobody(self):
        """An API or UI override records only an email, which never reaches the PR."""
        (line,) = _gate_lines(render_comment([_row(gates=[OVERRIDDEN])]))
        assert "@" not in line

    def test_hostile_text_cannot_break_out_of_its_code_span(self):
        v = GateVerdict(
            "policy",
            "g",
            True,
            "mandatory",
            overridden=True,
            overridden_by_login="a`b",
            override_reason="x` <img src=x>\nterrapod apply",
        )
        out = render_comment([_row(gates=[v])])
        for line in out.splitlines():
            assert line.count("`") % 2 == 0, line
        assert not any(ln.lstrip().lower().startswith("terrapod") for ln in out.splitlines())

    def test_a_pipe_is_shown_as_written_inside_a_code_span(self):
        v = GateVerdict(
            "policy",
            "g",
            True,
            "mandatory",
            overridden=True,
            overridden_by_login="o",
            override_reason="a|b",
        )
        out = render_comment([_row(gates=[v])])
        assert "`a|b`" in out and "\\|" not in out

    def test_the_reason_is_shown_once_per_workspace_not_per_gate(self):
        who = {"overridden_by_login": "octocat", "override_reason": "reviewed"}
        gates = [
            GateVerdict("policy", f"set-{i}", True, "mandatory", overridden=True, **who)
            for i in range(3)
        ]
        out = render_comment([_row(gates=gates)])
        assert out.count("reviewed") == 1
        assert ["`@octocat`" in ln for ln in _gate_lines(out)] == [True] * len(gates)

    def test_a_long_reason_is_shortened_in_the_comment(self):
        v = GateVerdict(
            "policy", "g", True, "mandatory", overridden=True, override_reason="y" * 200
        )
        out = render_comment([_row(gates=[v])])
        assert "y" * 81 not in out and "y" * 79 + "…" in out

    def test_overriders_are_attached_by_gate(self):
        gates = (
            GateVerdict("run-task", "post-plan tasks", True, "mandatory", overridden=True),
            OVERRIDDEN,
            PASSED,
        )
        out = _with_overriders(gates, {"policy": ("octocat", "ok")})
        assert [(g.overridden_by_login, g.override_reason) for g in out] == [
            ("", ""),
            ("octocat", "ok"),
            ("", ""),
        ]


class TestTheOverrideInvitation:
    INVITE = "Comment `terrapod override`"

    def test_offered_when_an_overridable_gate_holds_the_run(self):
        out = render_comment([_row(gates=[FAILED])])
        assert self.INVITE in out
        assert "terrapod apply" not in out

    def test_names_the_single_workspace(self):
        out = render_comment([_row("net", gates=[FAILED]), _row("app", gates=[PASSED])])
        tail = out.split(self.INVITE, 1)[1].splitlines()[0]
        assert "`net`" in tail

    def test_offers_the_scoped_form_when_several_are_held(self):
        out = render_comment([_row("net", gates=[FAILED]), _row("app", gates=[FAILED])])
        assert self.INVITE in out and "-W <workspace>" in out

    @pytest.mark.parametrize(
        "gate",
        [
            PASSED,
            OVERRIDDEN,
            GateVerdict("run-task", "pre-apply tasks", False, "mandatory", final=True),
            GateVerdict("run-task", "post-plan tasks", False, "mandatory", pending=True),
        ],
        ids=["passed", "overridden", "final", "tasks-running"],
    )
    def test_not_offered_when_nothing_overridable_holds_it(self, gate):
        assert self.INVITE not in render_comment([_row(gates=[gate])])

    def test_offered_for_an_unruled_ai_gate_that_alone_holds_the_run(self):
        """The service releases an AI gate awaiting its verdict when nothing else holds."""
        out = render_comment([_row(gates=[PASSED, AI_UNRULED])])
        assert self.INVITE in out

    def test_not_offered_for_an_unruled_ai_gate_while_post_plan_tasks_run(self):
        """A running post-plan stage holds first, so the service would not release it."""
        tasks = GateVerdict(
            "run-task", "post-plan tasks", False, "mandatory", pending=True, boundary="post_plan"
        )
        assert self.INVITE not in render_comment([_row(gates=[tasks, AI_UNRULED])])

    def test_the_predicate_matches_the_services_rule_for_an_unruled_ai_gate(self):
        # `gate_override_service._holding`: unruled AI counts only when nothing else holds.
        assert _gate_overridable(AI_UNRULED, (AI_UNRULED,)) is True
        assert _gate_overridable(AI_UNRULED, (FAILED, AI_UNRULED)) is False
        assert _gate_overridable(FAILED, (FAILED, AI_UNRULED)) is True
        running = GateVerdict(
            "run-task", "post-plan tasks", False, "mandatory", pending=True, boundary="post_plan"
        )
        assert _gate_overridable(AI_UNRULED, (running, AI_UNRULED)) is False

    def test_not_offered_for_a_merge_then_apply_workspace(self):
        out = render_comment([_row(gates=[FAILED], mode="merge_then_apply")])
        assert self.INVITE not in out

    def test_an_overridden_workspace_is_offered_its_apply_again(self):
        assert "Comment `terrapod apply` to apply `prod`." in render_comment(
            [_row(gates=[OVERRIDDEN])]
        )

    def test_no_line_of_the_invitation_reads_as_a_command(self):
        out = render_comment([_row("net", gates=[FAILED]), _row("app", gates=[FAILED])])
        for line in out.splitlines():
            assert not line.lstrip().lower().startswith("terrapod"), line


class TestTheBudgetStillHolds:
    def test_a_hundred_overridden_workspaces_with_long_reasons_and_lists_fit(self):
        from tests.services.test_vcs_status_comment_resources import _big_list

        gate = GateVerdict(
            "policy",
            "guardrails",
            True,
            "mandatory",
            overridden=True,
            overridden_by_login="a-long-reviewer-login-name",
            override_reason="z" * 200,
        )
        rows = [_row(f"ws-{i}", gates=[gate], resource_list=_big_list()) for i in range(100)]
        out = render_comment(rows)
        assert len(out) <= COMMENT_MAX_CHARS
        for i in range(100):
            section = out[out.index(f"<code>ws-{i}</code>") :].split("</details>")[0]
            assert "overridden" in section, f"workspace {i} lost its gate line"


class TestTheRecordIsReadBackFromTheRunColumn:
    """`comment_overriders` reads `runs.gate_overrides`, not the audit row's prose.

    It used to parse `_audit_entry`'s `detail` back out on two string literals,
    which made an operator-facing message's wording a wire contract and expired
    the attribution with `audit.retention_days` (#2744). The audit row still
    carries the reason as prose; nothing parses it any more, which is what lets
    that wording change freely.
    """

    @staticmethod
    def _db(recorded):
        """A db whose single scalar read answers with `recorded`."""

        class _Result:
            def scalar_one_or_none(self):
                return recorded

        class _DB:
            async def execute(self, *_a, **_k):
                return _Result()

        return _DB()

    async def test_it_returns_the_login_and_reason_per_gate(self):
        out = await gos.comment_overriders(
            self._db(
                {
                    "policy": {
                        "login": "octocat",
                        "reason": "waved for the outage",
                        "origin": "pr_comment",
                    },
                    "run-task": {"login": "hubot", "reason": "", "origin": "pr_comment"},
                }
            ),
            "r",
        )
        assert out == {"policy": ("octocat", "waved for the outage"), "run-task": ("hubot", "")}

    async def test_an_api_override_is_absent(self):
        """The status comment has never attributed an API or UI override."""
        out = await gos.comment_overriders(
            self._db({"policy": {"login": "", "reason": "via the API", "origin": "api"}}), "r"
        )
        assert out == {}

    async def test_an_unknown_gate_is_ignored(self):
        """A retired gate name in an old row must not reach the pull request."""
        out = await gos.comment_overriders(
            self._db(
                {"a-gate-we-retired": {"login": "octocat", "reason": "x", "origin": "pr_comment"}}
            ),
            "r",
        )
        assert out == {}

    async def test_a_run_with_no_record_is_empty(self):
        for recorded in ({}, None):
            assert await gos.comment_overriders(self._db(recorded), "r") == {}

    async def test_a_malformed_entry_is_ignored_rather_than_raising(self):
        out = await gos.comment_overriders(
            self._db({"policy": "not a mapping", "run-task": None}), "r"
        )
        assert out == {}

    async def test_a_missing_login_reads_as_empty_not_none(self):
        """`_gate_line` renders the `by` clause only when the login is truthy."""
        out = await gos.comment_overriders(self._db({"policy": {"origin": "pr_comment"}}), "r")
        assert out == {"policy": ("", "")}


class TestTheStoredReasonHasOneProducer:
    """The audit row and the run column must not disagree about the reason."""

    def test_both_writers_store_the_same_text(self):
        reason = "line one\nline two\x07 " + "z" * 600
        run = SimpleNamespace(id="r", vcs_commit_sha=None, vcs_pull_request_number=None)
        entry = gos._audit_entry(
            run, ("a@example.com", "octocat", "42"), ("policy",), (), reason, "pr_comment"
        )
        stored = gos._stored_reason(reason)
        assert f"reason: {stored}" in entry["detail"]
        assert len(stored) <= gos.MAX_REASON
        assert "\n" not in stored and "\x07" not in stored
