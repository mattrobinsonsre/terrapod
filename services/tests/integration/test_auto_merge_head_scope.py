"""The auto-merge gate reads the workspaces a PR affects at its current head (#2759).

Real Postgres and Redis: the property is a relationship between runs at two
commits and the poller's record for one of them. The record is written by the
poller's own `store_all`, and the merge is faked at the provider call.

When that record is not settled, the gate must do exactly what it did before:
it runs only when an apply lands, so a refusal there is never re-checked.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

from terrapod.config import settings
from terrapod.db.models import PRSession, Run, VCSConnection, Workspace
from terrapod.db.session import get_db_session
from terrapod.redis.client import get_redis_client
from terrapod.services import (
    github_service,
    vcs_aggregate_post,
    vcs_auto_merge,
    vcs_pr_decisions,
    vcs_provider,
)
from terrapod.services.vcs_aggregate_status import PREvaluation
from terrapod.services.vcs_provider import PRMergeResult

PR = 42
URL = "https://github.com/acme/mono"
OLD = "1" * 40
NEW = "2" * 40
AFFECTED = vcs_pr_decisions.AFFECTED
NOT_AFFECTED = vcs_pr_decisions.NOT_AFFECTED
UNDECIDED = vcs_pr_decisions.UNDECIDED
FORK_SKIPPED = vcs_pr_decisions.FORK_SKIPPED

#: With only `kept` the old gate merges; with `earlier` (applied at OLD only) it holds,
#: so the outcome alone tells the fallback from the head-scoped path.
OLD_GATE = pytest.mark.parametrize(
    "earlier", [False, True], ids=["old-gate-merges", "old-gate-holds"]
)


async def _conn(db, *, server_url: str = "", status: str = "active") -> VCSConnection:
    conn = VCSConnection(
        provider="github",
        name=f"am-{uuid.uuid4().hex[:8]}",
        server_url=server_url,
        token="x",
        status=status,
        github_installation_id=int(uuid.uuid4().hex[:7], 16),
    )
    db.add(conn)
    await db.flush()
    return conn


async def _world(
    *names: str,
    auto_merge: dict[str, bool] | None = None,
    strategy: dict[str, str] | None = None,
    workflow: dict[str, str] | None = None,
    url: str = URL,
    server_url: str = "",
) -> dict:
    """One connection, one open PR at NEW, and an apply-then-merge workspace per name."""
    auto_merge = auto_merge or {}
    strategy = strategy or {}
    workflow = workflow or {}
    tag = uuid.uuid4().hex[:8]
    async with get_db_session() as db:
        conn = await _conn(db, server_url=server_url)
        out: dict = {"conn": conn, "slug": vcs_provider.repo_path(conn, url)}
        for n in names:
            ws = Workspace(
                name=f"am-{n}-{tag}",
                vcs_connection_id=conn.id,
                vcs_repo_url=url,
                vcs_branch="main",
                vcs_workflow=workflow.get(n, "apply_then_merge"),
                auto_merge=auto_merge.get(n, True),
                auto_merge_strategy=strategy.get(n, "merge"),
            )
            db.add(ws)
            await db.flush()
            out[n] = ws
        # The poller writes the session's repo from the parsed URL.
        db.add(
            PRSession(
                vcs_connection_id=conn.id,
                repo=out["slug"],
                pr_number=PR,
                head_sha=NEW,
                state="open",
            )
        )
        await db.commit()
        return out


async def _applied(ws: Workspace, sha: str) -> None:
    async with get_db_session() as db:
        db.add(
            Run(
                workspace_id=ws.id,
                created_by="tests",
                source="vcs",
                status="applied",
                vcs_pull_request_number=PR,
                vcs_commit_sha=sha,
            )
        )
        await db.commit()


async def _module_test(ws: Workspace, sha: str) -> None:
    """A module-impact run: `plan_only`, terminating at `planned` WITH changes.

    This is the shape that broke the gate both ways (#2765) -- unsatisfiable
    under `apply_then_merge`, and satisfying under `merge_then_apply`, whose
    gate is `status == "planned"` alone.
    """
    async with get_db_session() as db:
        db.add(
            Run(
                workspace_id=ws.id,
                created_by="tests",
                source="module-test",
                status="planned",
                plan_only=True,
                has_changes=True,
                vcs_pull_request_number=PR,
                vcs_commit_sha=sha,
            )
        )
        await db.commit()


async def _module_publish(ws: Workspace, sha: str) -> None:
    """A module-publish run: `plan_only=False`, a real apply, so NOT excluded."""
    async with get_db_session() as db:
        db.add(
            Run(
                workspace_id=ws.id,
                created_by="tests",
                source="module-publish",
                status="applied",
                vcs_pull_request_number=PR,
                vcs_commit_sha=sha,
            )
        )
        await db.commit()


async def _kept_world(*names: str, earlier: bool) -> dict:
    """`kept` applied at NEW, `earlier` (if asked) applied at OLD only, plus `names`."""
    w = await _world("kept", *names, *(("earlier",) if earlier else ()))
    await _applied(w["kept"], NEW)
    if earlier:
        await _applied(w["earlier"], OLD)
    return w


def _with_earlier(w: dict, outcomes: dict[str, str]) -> dict[str, str]:
    return outcomes | ({"earlier": NOT_AFFECTED} if "earlier" in w else {})


async def _record(w: dict, sha: str, outcomes: dict[str, str], conn=None, extra=()) -> None:
    """Store the poller's record at `sha`; `extra` workspaces are polled but never decided."""
    conn = conn or w["conn"]
    slug = w["slug"]
    decisions = vcs_pr_decisions.PRDecisions()
    pr = SimpleNamespace(number=PR, head_sha=sha)
    for name, outcome in outcomes.items():
        decisions.polled(w[name], conn, slug)
        decisions.record(w[name], conn, slug, pr, outcome)
        decisions.completed(w[name].id, conn, slug)
    for ws, other in extra:
        decisions.polled(ws, other, slug)
    stored = await vcs_pr_decisions.store_all(decisions)
    assert stored and all(s.evaluation is not None for s in stored.values())


async def _handle(monkeypatch, w: dict, name: str) -> tuple[AsyncMock, list[dict]]:
    """Run the handler; returns the provider merge mock and the gate-path log lines."""
    merge = AsyncMock(return_value=PRMergeResult(merged=True, sha="m" * 40))
    monkeypatch.setattr(github_service, "merge_pull_request", merge)
    monkeypatch.setattr(vcs_auto_merge, "enqueue_trigger", AsyncMock())
    spy = MagicMock(wraps=vcs_auto_merge.logger)
    monkeypatch.setattr(vcs_auto_merge, "logger", spy)
    await vcs_auto_merge.handle_vcs_apply_completed(
        {"pr_number": PR, "workspace_id": str(w[name].id)}
    )
    paths = [c.kwargs for c in spy.info.call_args_list if c.args == ("auto_merge gate path",)]
    return merge, paths


def _path(paths: list[dict]) -> str:
    assert len(paths) == 1, paths
    return paths[0]["path"]


def _merged_unless(merge: AsyncMock, earlier: bool) -> None:
    if earlier:
        merge.assert_not_awaited()
    else:
        merge.assert_awaited_once()


class TestASettledRecordScopesTheGateToTheHead:
    async def test_a_workspace_dropped_by_a_push_does_not_hold_the_merge_shut(
        self, app, monkeypatch
    ):
        w = await _world("dropped", "kept")
        await _applied(w["dropped"], OLD)
        await _applied(w["kept"], NEW)
        await _record(w, NEW, {"dropped": NOT_AFFECTED, "kept": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert merge.await_args.args[1:4] == ("acme", "mono", PR)
        assert _path(paths) == "head_scoped"

    async def test_nothing_dropped_still_merges(self, app, monkeypatch):
        w = await _world("a", "b")
        await _applied(w["a"], NEW)
        await _applied(w["b"], NEW)
        await _record(w, NEW, {"a": AFFECTED, "b": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "a")

        merge.assert_awaited_once()
        assert _path(paths) == "head_scoped"

    async def test_the_dropped_workspace_alone_opting_in_does_not_arm_it(self, app, monkeypatch):
        w = await _world("dropped", "kept", auto_merge={"dropped": True, "kept": False})
        await _applied(w["dropped"], OLD)
        await _applied(w["kept"], NEW)
        await _record(w, NEW, {"dropped": NOT_AFFECTED, "kept": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_not_awaited()
        assert _path(paths) == "head_scoped"

    async def test_the_dropped_workspace_does_not_choose_the_strategy(self, app, monkeypatch):
        w = await _world("dropped", "kept", strategy={"dropped": "squash", "kept": "rebase"})
        await _applied(w["dropped"], OLD)
        await _applied(w["kept"], NEW)
        await _record(w, NEW, {"dropped": NOT_AFFECTED, "kept": AFFECTED})
        real = vcs_auto_merge._affected_workspaces

        async def dropped_first(db, sess):
            # The set's order is unspecified; put the dropped one first so it would win.
            return sorted(await real(db, sess), key=lambda ws: ws.id != w["dropped"].id)

        monkeypatch.setattr(vcs_auto_merge, "_affected_workspaces", dropped_first)

        merge, _ = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert merge.await_args.args[4] == "rebase"

    async def test_a_head_workspace_that_has_not_applied_keeps_it_shut(self, app, monkeypatch):
        w = await _world("kept", "planned")
        await _applied(w["kept"], NEW)
        async with get_db_session() as db:
            db.add(
                Run(
                    workspace_id=w["planned"].id,
                    created_by="tests",
                    source="vcs",
                    status="planned",
                    has_changes=True,
                    vcs_pull_request_number=PR,
                    vcs_commit_sha=NEW,
                )
            )
            await db.commit()
        await _record(w, NEW, {"kept": AFFECTED, "planned": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_not_awaited()
        assert _path(paths) == "head_scoped"

    @OLD_GATE
    async def test_a_head_workspace_whose_run_errored_keeps_it_shut(
        self, app, monkeypatch, earlier
    ):
        """The narrowing drops a workspace with no run at the head, never a failing one.

        Parametrised because `earlier` puts a dropped workspace beside the failing one,
        so the narrowing is doing its job and it is the errored run that holds the gate.
        """
        w = await _kept_world("failed", earlier=earlier)
        async with get_db_session() as db:
            db.add(
                Run(
                    workspace_id=w["failed"].id,
                    created_by="tests",
                    source="vcs",
                    status="errored",
                    vcs_pull_request_number=PR,
                    vcs_commit_sha=NEW,
                )
            )
            await db.commit()
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED, "failed": AFFECTED}))

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_not_awaited()
        assert _path(paths) == "head_scoped"

    async def test_the_settled_check_reads_no_gate_data(self, app, monkeypatch):
        w = await _world("dropped", "kept")
        await _applied(w["dropped"], OLD)
        await _applied(w["kept"], NEW)
        await _record(w, NEW, {"dropped": NOT_AFFECTED, "kept": AFFECTED})
        gates = AsyncMock(side_effect=AssertionError("the gate check read gate data"))
        monkeypatch.setattr(vcs_aggregate_post, "_collect_gates", gates)

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        gates.assert_not_awaited()
        assert _path(paths) == "head_scoped"

    @pytest.mark.parametrize(
        ("url", "server_url", "record_server_url"),
        [
            ("https://github.com/Acme/Mono.git", "", "https://api.github.com"),
            (
                "https://GHE.example.com/Acme/Mono.git",
                "https://ghe.example.com",
                "https://GHE.Example.com/api/v3/",
            ),
        ],
        ids=["dotgit-and-case", "enterprise-host-spellings"],
    )
    async def test_url_and_host_spellings_still_find_the_record(
        self, app, monkeypatch, url, server_url, record_server_url
    ):
        w = await _world("dropped", "kept", url=url, server_url=server_url)
        await _applied(w["dropped"], OLD)
        await _applied(w["kept"], NEW)
        spelled = SimpleNamespace(
            id=w["conn"].id, provider="github", server_url=record_server_url, status="active"
        )
        await _record(w, NEW, {"dropped": NOT_AFFECTED, "kept": AFFECTED}, conn=spelled)

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert _path(paths) == "head_scoped"


class TestAnUnsettledRecordKeepsTheEveryCommitGate:
    """Whatever the old gate decided, the handler still decides."""

    @OLD_GATE
    async def test_no_record_keeps_the_old_gate(self, app, monkeypatch, earlier):
        w = await _kept_world(earlier=earlier)

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"

    @OLD_GATE
    async def test_a_record_for_an_earlier_head_only_counts_as_none(
        self, app, monkeypatch, earlier
    ):
        w = await _kept_world(earlier=earlier)
        await _record(w, OLD, _with_earlier(w, {"kept": AFFECTED}))

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"
        assert paths[0]["reason"] == "no evaluation recorded for this head"

    @OLD_GATE
    async def test_the_unverified_marker_keeps_the_old_gate_over_a_settled_record(
        self, app, monkeypatch, earlier
    ):
        w = await _kept_world(earlier=earlier)
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED}))
        await get_redis_client().set(vcs_pr_decisions.UNVERIFIED_KEY, "1")

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"

    @OLD_GATE
    async def test_a_sibling_on_a_disabled_connection_keeps_the_old_gate(
        self, app, monkeypatch, earlier
    ):
        w = await _kept_world(earlier=earlier)
        async with get_db_session() as db:
            off = await _conn(db, status="disabled")
            sibling = Workspace(
                name=f"am-off-{off.id.hex[:8]}",
                vcs_connection_id=off.id,
                vcs_repo_url=URL,
                vcs_workflow="apply_then_merge",
            )
            db.add(sibling)
            await db.commit()
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED}), extra=[(sibling, off)])

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"
        assert "connection disabled" in paths[0]["reason"]

    @OLD_GATE
    async def test_an_undecided_workspace_keeps_the_old_gate(self, app, monkeypatch, earlier):
        w = await _kept_world("unsure", earlier=earlier)
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED, "unsure": UNDECIDED}))

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"

    @OLD_GATE
    async def test_a_record_not_marked_complete_keeps_the_old_gate(self, app, monkeypatch, earlier):
        w = await _kept_world(earlier=earlier)
        ev = PREvaluation(False, (w["kept"].name,), (), (), (), True)
        monkeypatch.setattr(vcs_pr_decisions, "load", AsyncMock(return_value=ev))

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"

    @OLD_GATE
    async def test_an_affected_workspace_with_no_run_at_the_head_keeps_the_old_gate(
        self, app, monkeypatch, earlier
    ):
        w = await _kept_world("waiting", earlier=earlier)
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED, "waiting": AFFECTED}))

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"
        assert "no run yet" in paths[0]["reason"]

    @OLD_GATE
    async def test_a_fork_skipped_workspace_keeps_the_old_gate(self, app, monkeypatch, earlier):
        w = await _kept_world("fork", earlier=earlier)
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED, "fork": FORK_SKIPPED}))

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"

    @OLD_GATE
    async def test_a_failed_read_of_the_head_keeps_the_old_gate(self, app, monkeypatch, earlier):
        """A real SQL error inside the check; the old gate's queries must still run after it."""
        w = await _kept_world(earlier=earlier)
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED}))

        async def broken(db, *_a):
            await db.execute(text("SELECT * FROM no_such_table_for_this_test"))

        monkeypatch.setattr(vcs_aggregate_post, "head_workspace_names", broken)

        merge, paths = await _handle(monkeypatch, w, "kept")

        _merged_unless(merge, earlier)
        assert _path(paths) == "fallback"
        assert paths[0]["reason"] == "the head's record could not be read"


class TestWithTheAggregateStatusesOff:
    @pytest.fixture(autouse=True)
    def _statuses_off(self, monkeypatch):
        monkeypatch.setattr(settings.vcs.commit_statuses, "enabled", False)

    async def test_auto_merge_still_fires_without_a_record(self, app, monkeypatch):
        w = await _kept_world(earlier=False)

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert _path(paths) == "fallback"
        assert paths[0]["reason"] == "aggregate statuses off"

    async def test_a_workspace_with_only_an_earlier_run_still_holds_it_shut(self, app, monkeypatch):
        w = await _kept_world(earlier=True)
        await _record(w, NEW, _with_earlier(w, {"kept": AFFECTED}))

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_not_awaited()
        assert _path(paths) == "fallback"


class TestTheGatesDomainIsTheConnectionScopedSet:
    """#2765's set-valued producer is shared with the aggregate status post, which
    scopes connection-AGNOSTICALLY by design (`repo_scope`: two connections to one
    repository share a record). The gate must not inherit that.

    **This pins a property rather than catching the scoping, and the difference is
    worth stating.** Measured: swapping the gate's `in_scope` for a
    connection-agnostic one leaves this test passing, because the gate's domain is
    `affected` and the producer is only ever consulted as a LOOKUP keyed by a
    workspace already in it -- so a wider key set is never read. The hazard is
    therefore LATENT: it becomes live the moment a caller uses the producer's key
    set as its own domain, and this test is what would catch that. The gate that
    binds today is `test_the_scope_is_required_with_no_default`.
    """

    async def test_a_same_repo_workspace_on_another_connection_does_not_hold_the_gate(
        self, app, monkeypatch
    ):
        w = await _world("kept")
        await _applied(w["kept"], NEW)
        # A second connection to the SAME repository, with a workspace whose run
        # would fail the gate. `_affected_workspaces` scopes by connection, so it
        # is none of this pull request's business.
        async with get_db_session() as db:
            other = await _conn(db)
            stranger = Workspace(
                name=f"am-stranger-{uuid.uuid4().hex[:8]}",
                vcs_connection_id=other.id,
                vcs_repo_url=URL,
                vcs_branch="main",
                vcs_workflow="apply_then_merge",
                auto_merge=True,
                auto_merge_strategy="merge",
            )
            db.add(stranger)
            await db.flush()
            db.add(
                Run(
                    workspace_id=stranger.id,
                    status="planned",
                    plan_only=False,
                    has_changes=True,
                    vcs_pull_request_number=PR,
                    vcs_commit_sha=NEW,
                )
            )
            await db.commit()

        merge, _paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()


class TestAModuleImpactRunDoesNotDecideThisPullRequestsGate:
    """`module-test` runs are impact analysis for a MODULE change (#2765).

    They are `plan_only` and never applied, and they were deciding the gate in
    both directions. The reachable shape is one repository holding both a module
    and the workspaces that consume it, where a single pull request is both --
    `_affected_workspaces`' repo filter already excludes the ordinary
    cross-repository case.
    """

    async def test_a_lone_impact_run_does_not_hold_an_apply_then_merge_gate_shut(
        self, app, monkeypatch
    ):
        """It can never satisfy `apply_then_merge`, so including it blocked for ever."""
        w = await _world("consumer", "kept")
        await _module_test(w["consumer"], NEW)
        await _applied(w["kept"], NEW)
        await _record(w, NEW, {"consumer": NOT_AFFECTED, "kept": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert _path(paths) == "head_scoped"

    async def test_a_lone_impact_run_does_not_satisfy_a_merge_then_apply_gate(
        self, app, monkeypatch
    ):
        """The dangerous direction. `merge_then_apply`'s gate is `status ==
        "planned"` alone, which an impact run meets -- so before #2765 this
        merged on the strength of a module's blast-radius plan rather than on
        this pull request's own."""
        w = await _world("consumer", workflow={"consumer": "merge_then_apply"})
        await _module_test(w["consumer"], NEW)
        await _record(w, NEW, {"consumer": AFFECTED})

        merge, _ = await _handle(monkeypatch, w, "consumer")

        merge.assert_not_awaited()

    async def test_a_newer_impact_run_does_not_displace_the_real_one(self, app, monkeypatch):
        """The `_latest_run_for_pr` half: both sites need the exclusion, because a
        workspace holding a real run is admitted through it and the gate would
        then be handed the newer impact run to judge."""
        w = await _world("kept")
        await _applied(w["kept"], NEW)
        await _module_test(w["kept"], NEW)  # created later, so `latest` by created_at
        await _record(w, NEW, {"kept": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert _path(paths) == "head_scoped"

    async def test_a_lone_impact_run_does_not_block_the_fallback_gate_either(
        self, app, monkeypatch
    ):
        """The fallback path does NOT narrow `affected`, so this is the only place
        `_affected_workspaces`' own exclusion is load-bearing: without it the
        consumer is evaluated, `_latest_run_for_pr` answers None, and
        `_meets_required_state` blocks. No record, so no evaluation for the head."""
        w = await _world("consumer", "kept")
        await _module_test(w["consumer"], NEW)
        await _applied(w["kept"], NEW)

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert _path(paths) == "fallback"
        assert paths[0]["reason"] == "no evaluation recorded for this head"

    async def test_a_module_publish_run_is_not_excluded(self, app, monkeypatch):
        """The boundary. `module-publish` is `plan_only=False` -- a real apply --
        so it must still count. Excluding it would merge on an unapplied
        workspace, which is the failure the gate exists to prevent."""
        w = await _world("kept")
        await _module_publish(w["kept"], NEW)
        await _record(w, NEW, {"kept": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert _path(paths) == "head_scoped"


class TestTheMergeIsPinnedToTheHeadTheGateEvaluated:
    """#2805: a push after the gate is refused by the provider, not merged unplanned."""

    @pytest.mark.parametrize("recorded", [True, False], ids=["head_scoped", "fallback"])
    async def test_the_provider_is_given_the_session_head(self, app, monkeypatch, recorded):
        w = await _world("kept")
        await _applied(w["kept"], NEW)
        if recorded:
            await _record(w, NEW, {"kept": AFFECTED})

        merge, paths = await _handle(monkeypatch, w, "kept")

        merge.assert_awaited_once()
        assert merge.await_args.kwargs["sha"] == NEW
        assert _path(paths) == ("head_scoped" if recorded else "fallback")
