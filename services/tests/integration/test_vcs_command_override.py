"""`terrapod override` end to end on real Postgres: real roles, links, gate rows, the
run state machine and the audit table; the provider is faked at `github_service`.
Run serially."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from terrapod.auth.recent_users import mark_user_seen
from terrapod.config import settings
from terrapod.db.models import (
    AuditLog,
    PolicyEvaluation,
    PolicySet,
    PRSession,
    Run,
    VCSConnection,
    VCSIdentityLink,
    Workspace,
)
from terrapod.db.session import get_db_session
from terrapod.services import github_service
from terrapod.services import vcs_command_dispatcher as disp
from terrapod.services.vcs_aggregate_post import collect_head_rows
from terrapod.services.vcs_aggregate_status import PREvaluation, aggregate
from terrapod.services.vcs_pr_decisions import repo_scope
from terrapod.services.vcs_provider import PullRequest
from tests.integration.conftest import assign_role, insert_role

pytestmark = pytest.mark.integration

ALICE = "alice@example.com"
HEAD = "d" * 40
PR = 21


async def _seed(names=("net",), allowed=("net",), *, author_link: str | None = None):
    """A tracked PR whose runs a mandatory policy set holds on each of `names`, and
    Alice linked as GitHub 4242, pinned to a role that is admin on `allowed` only."""
    tag = uuid.uuid4().hex[:8]
    repo = f"org-{tag}/infra"
    now = datetime.now(UTC)
    ws_names = {n: f"{n}-{tag}" for n in names}
    role = f"ovr-{tag}"
    async with get_db_session() as db:
        conn = VCSConnection(
            name=f"gh-{tag}",
            provider="github",
            server_url="",
            github_installation_id=int(tag[:7], 16) + 3,
        )
        ps = PolicySet(name=f"deny-{tag}", enforcement_level="mandatory", global_scope=True)
        db.add_all([conn, ps])
        await db.flush()
        db.add(
            PRSession(
                vcs_connection_id=conn.id, repo=repo, pr_number=PR, head_sha=HEAD, state="open"
            )
        )
        runs = {}
        for n, name in ws_names.items():
            ws = Workspace(
                name=name,
                vcs_connection_id=conn.id,
                vcs_repo_url=f"https://github.com/{repo}",
                vcs_branch="main",
                vcs_workflow="apply_then_merge",
            )
            db.add(ws)
            await db.flush()
            run = Run(
                workspace_id=ws.id,
                created_by="tests",
                source="vcs",
                vcs_pull_request_number=PR,
                vcs_commit_sha=HEAD,
                vcs_branch="feat",
                status="planning",
                plan_started_at=now,
                plan_finished_at=now,
                has_changes=True,
            )
            db.add(run)
            await db.flush()
            db.add(
                PolicyEvaluation(
                    run_id=run.id,
                    policy_set_id=ps.id,
                    policy_set_name=ps.name,
                    enforcement_level="mandatory",
                    outcome="failed",
                )
            )
            runs[n] = run.id
        db.add(_link("4242", "octocat", role))
        if author_link:
            db.add(_link(author_link, "octo-alt", role))
        await db.commit()
        conn_id = conn.id
    await insert_role(
        None, role, workspace_permission="admin", allow_names=[ws_names[n] for n in allowed]
    )
    await assign_role(None, "local", ALICE, role)
    await mark_user_seen(ALICE, 3600)
    return SimpleNamespace(conn=conn_id, repo=repo, runs=runs, names=ws_names)


def _link(vcs_user_id, login, role):
    return VCSIdentityLink(
        provider="github",
        host="github.com",
        vcs_user_id=vcs_user_id,
        vcs_login=login,
        terrapod_email=ALICE,
        identity_provider="local",
        pinned_roles=[role],
    )


def _pr(author="9999"):
    return PullRequest(PR, HEAD, "feat", "t", from_fork=False, author_user_id=author)


async def _comment(ids, body, *, user_id="4242", login="octocat", author="9999"):
    """Dispatch one comment; returns (replies, reactions, enqueued triggers)."""
    enqueue = AsyncMock(return_value=True)
    with (
        patch.object(github_service, "actor_has_push_access", AsyncMock(return_value=False)),
        patch.object(github_service, "add_comment_reaction", AsyncMock(return_value=1)) as react,
        patch.object(github_service, "remove_comment_reaction", AsyncMock()),
        patch.object(github_service, "create_pr_comment", AsyncMock()) as post,
        patch.object(github_service, "get_pull_request", AsyncMock(return_value=_pr(author))),
        patch("terrapod.services.scheduler.enqueue_trigger", enqueue),
        patch.object(disp, "enqueue_trigger", enqueue),
    ):
        await disp.handle_vcs_comment_dispatch(
            {
                "connection_id": str(ids.conn),
                "repo": ids.repo,
                "pr_number": PR,
                "comment_id": "99",
                "actor_login": login,
                "actor_user_id": user_id,
                "body": body,
            }
        )
    return (
        [c.args[4] for c in post.await_args_list],
        [c.args[4] for c in react.await_args_list],
        enqueue,
    )


async def _run(rid) -> Run:
    async with get_db_session() as db:
        return await db.get(Run, rid)


async def _overridden_by(rid):
    async with get_db_session() as db:
        return await db.scalar(
            select(PolicyEvaluation.overridden_by).where(PolicyEvaluation.run_id == rid)
        )


async def _override_rows(rid):
    async with get_db_session() as db:
        q = select(AuditLog).where(
            AuditLog.action == "run.override", AuditLog.resource_id == f"run-{rid}"
        )
        return list((await db.execute(q)).scalars().all())


async def _policy(ids, n) -> str:
    scope = repo_scope(SimpleNamespace(provider="github", server_url=""), ids.repo)
    complete = PREvaluation(
        complete=True,
        affected=(ids.names[n],),
        not_evaluated=(),
        undecided=(),
        fork_skipped=(),
        apply_then_merge_candidate=False,
    )
    async with get_db_session() as db:
        rows = [r for r in await collect_head_rows(db, scope, PR, HEAD) if r.name == ids.names[n]]
        return aggregate(rows, complete).policy.state


def _no_email(replies):
    for body in replies:
        assert "@example.com" not in body, body


@pytest.fixture(autouse=True)
def _defaults():
    with (
        patch.object(settings.vcs, "allow_author_override", False),
        patch.object(settings.vcs, "require_identity_mapping_for_commands", False),
    ):
        yield


async def test_a_bare_override_releases_the_held_run_and_turns_policy_green(app):
    ids = await _seed()
    rid = ids.runs["net"]
    assert await _policy(ids, "net") == "failure"

    replies, reactions, enqueue = await _comment(ids, "terrapod override reviewed with security")

    assert (await _run(rid)).status == "planned"
    assert await _overridden_by(rid) == ALICE
    (row,) = await _override_rows(rid)
    assert (row.actor_type, row.origin, row.actor_login, row.actor_id, row.actor_email) == (
        "vcs_user",
        "pr_comment",
        "octocat",
        "4242",
        ALICE,
    )
    assert "reviewed with security" in row.detail
    statuses = [
        c.args[1]
        for c in enqueue.await_args_list
        if c.args[0] == "vcs_commit_status" and c.args[1]["run_id"] == str(rid)
    ]
    assert [s["target_status"] for s in statuses] == ["planned"]
    assert await _policy(ids, "net") == "success"
    (body,) = replies
    assert "`@octocat`" in body and "`policy`" in body and "reviewed with security" in body
    _no_email(replies)
    assert reactions[-1] == "thumbsup"


async def test_a_two_workspace_pr_releases_only_where_the_user_may_override(app):
    ids = await _seed(("net", "app"), allowed=("net",))

    replies, reactions, _ = await _comment(ids, "terrapod override reviewed for this test")

    assert (await _run(ids.runs["net"])).status == "planned"
    assert (await _run(ids.runs["app"])).status == "planning"
    assert await _overridden_by(ids.runs["app"]) is None
    assert await _override_rows(ids.runs["app"]) == []
    assert (await _policy(ids, "net"), await _policy(ids, "app")) == ("success", "failure")
    (body,) = replies
    assert f"`{ids.names['app']}`" in body and "`run:override`" in body
    _no_email(replies)
    assert reactions[-1] == "thumbsup"


async def test_a_workspace_flag_overrides_only_that_workspace(app):
    ids = await _seed(("net", "app"), allowed=("net", "app"))

    await _comment(ids, f"terrapod override -W {ids.names['app']} reviewed for this test")

    assert (await _run(ids.runs["app"])).status == "planned"
    assert (await _run(ids.runs["net"])).status == "planning"


@pytest.mark.parametrize("author,second", [("4242", None), ("5555", "5555")])
async def test_the_author_cannot_override_their_own_pr_even_from_a_second_account(
    app, author, second
):
    ids = await _seed(author_link=second)

    replies, reactions, _ = await _comment(
        ids, "terrapod override reviewed for this test", author=author
    )

    assert (await _run(ids.runs["net"])).status == "planning"
    assert await _overridden_by(ids.runs["net"]) is None
    assert "opened this pull request" in replies[0]
    _no_email(replies)
    assert reactions[-1] == "thumbsdown"


async def test_an_unlinked_commenter_is_refused_and_nothing_changes(app):
    ids = await _seed()

    replies, reactions, _ = await _comment(
        ids, "terrapod override reviewed for this test", user_id="31337", login="mallory"
    )

    assert (await _run(ids.runs["net"])).status == "planning"
    (body,) = replies
    assert "`@mallory`" in body and "not linked" in body
    async with get_db_session() as db:
        rows = (
            (await db.execute(select(AuditLog).where(AuditLog.actor_login == "mallory")))
            .scalars()
            .all()
        )
    assert rows == [], "anyone can comment an override, so a refusal writes no row"
    assert reactions[-1] == "thumbsdown"


async def test_a_release_whose_re_drive_fails_is_reported_as_released(app):
    """The service commits the release before it moves the run on; a failure after that
    must not be told, or audited, as nothing having happened."""
    from terrapod.services import gate_override_service as gos

    ids = await _seed()
    rid = ids.runs["net"]
    with patch.object(gos.run_service, "complete_plan", AsyncMock(side_effect=RuntimeError("x"))):
        replies, reactions, _ = await _comment(ids, "terrapod override reviewed for this test")

    assert await _overridden_by(rid) == ALICE
    assert len(await _override_rows(rid)) == 1
    (body,) = replies
    assert "released" in body and "did not move on" in body
    assert "could not be completed" not in body
    async with get_db_session() as db:
        rows = (
            (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "override", AuditLog.actor_login == "octocat"
                    )
                )
            )
            .scalars()
            .all()
        )
    mine = [r for r in rows if f"#{PR}" in r.detail and ids.repo in r.detail]
    assert [r.status_code for r in mine] == [200]
    assert reactions[-1] == "thumbsup"


async def test_a_database_error_on_one_workspace_does_not_stop_the_next(app):
    from sqlalchemy import text

    from terrapod.services import gate_override_service as gos

    ids = await _seed(("net", "app"), allowed=("net", "app"))
    real, calls = gos.override, []

    async def _flaky(db, run, ws, actor, **kw):
        calls.append(ws.name)
        if len(calls) == 1:
            await db.execute(text("SELECT 1/0"))
        return await real(db, run, ws, actor, **kw)

    with patch.object(gos, "override", _flaky):
        replies, reactions, _ = await _comment(ids, "terrapod override reviewed for this test")

    first, second = calls
    by_name = {v: k for k, v in ids.names.items()}
    assert (await _run(ids.runs[by_name[first]])).status == "planning"
    assert (await _run(ids.runs[by_name[second]])).status == "planned"
    (body,) = replies
    assert f"`{first}`" in body and "could not be completed" in body
    async with get_db_session() as db:
        rows = (
            (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "override", AuditLog.actor_login == "octocat"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sorted(r.status_code for r in rows if r.detail) == [200, 403]
    assert reactions[-1] == "thumbsup"


async def test_the_status_comment_shows_who_overrode_and_why_never_an_email(app):
    from terrapod.services.vcs_status_comment import _read_gates

    ids = await _seed()
    await _comment(ids, "terrapod override false positive")

    async with get_db_session() as db:
        (gate,) = await _read_gates(db, await db.get(Run, ids.runs["net"]))
    assert (gate.passed, gate.overridden) == (True, True)
    assert (gate.overridden_by_login, gate.override_reason) == ("octocat", "false positive")


async def test_the_override_is_recorded_on_the_run_not_only_in_the_audit_prose(app):
    """`runs.gate_overrides` carries the attribution, so nothing parses `detail` (#2744)."""
    ids = await _seed()
    await _comment(ids, "terrapod override false positive")

    run = await _run(ids.runs["net"])
    assert set(run.gate_overrides) == {"policy"}
    rec = run.gate_overrides["policy"]
    assert (rec["login"], rec["user_id"], rec["reason"]) == ("octocat", "4242", "false positive")
    assert rec["origin"] == "pr_comment"
    datetime.fromisoformat(rec["at"])  # a parseable stamp, which `_released_since` needs
    assert "example.com" not in str(run.gate_overrides), "a Terrapod email reached the column"


async def test_the_attribution_outlives_the_audit_rows(app):
    """The point of the change: retention purges the audit trail, not the attribution.

    Before this, the status comment's `by @login` and the reason were parsed out of
    the `run.override` audit row, so `audit.retention_days` (90 by default) silently
    took them off a long-lived pull request's own comment.
    """
    from sqlalchemy import delete

    from terrapod.services.vcs_status_comment import _read_gates

    ids = await _seed()
    await _comment(ids, "terrapod override still needed")

    async with get_db_session() as db:
        await db.execute(delete(AuditLog))
        await db.commit()
        remaining = (await db.execute(select(AuditLog))).scalars().all()
        assert remaining == [], "the audit table was not actually emptied"
        (gate,) = await _read_gates(db, await db.get(Run, ids.runs["net"]))

    assert gate.overridden is True
    assert (gate.overridden_by_login, gate.override_reason) == ("octocat", "still needed")


class TestReleasedSince:
    """The rollback-recovery read, which used to query the audit log."""

    async def test_it_sees_this_commenter_s_release(self, app):
        ids = await _seed()
        before = datetime.now(UTC)
        await _comment(ids, "terrapod override ok")
        rid = ids.runs["net"]
        async with get_db_session() as db:
            assert await disp._released_since(db, rid, "4242", before) is True

    async def test_an_earlier_release_does_not_count(self, app):
        """Without the `since` bound, a prior override would read as this one landing."""
        ids = await _seed()
        await _comment(ids, "terrapod override ok")
        after = datetime.now(UTC)
        rid = ids.runs["net"]
        async with get_db_session() as db:
            assert await disp._released_since(db, rid, "4242", after) is False

    async def test_another_account_s_release_does_not_count(self, app):
        ids = await _seed()
        before = datetime.now(UTC)
        await _comment(ids, "terrapod override ok")
        rid = ids.runs["net"]
        async with get_db_session() as db:
            assert await disp._released_since(db, rid, "9999", before) is False

    async def test_a_run_never_overridden_is_false(self, app):
        ids = await _seed()
        async with get_db_session() as db:
            assert (
                await disp._released_since(db, ids.runs["net"], "4242", datetime.now(UTC)) is False
            )


async def test_two_overrides_of_different_gates_both_survive(app):
    """The column is merged with jsonb `||`, so neither writer loses the other.

    `override_gates` -- the four HTTP routes -- does not hold the run under
    `FOR UPDATE`, so a read-modify-write here would drop one of two concurrent
    overrides of different gates. Keying on the gate makes `||` a merge.
    """
    from terrapod.services import gate_override_service as gos

    ids = await _seed()
    rid = ids.runs["net"]
    actor = ("alice@example.com", "octocat", "4242")
    async with get_db_session() as db:
        run = await db.get(Run, rid)
        await gos._record_overrides(db, run, ("policy",), actor, "pr_comment", "first")
        await gos._record_overrides(db, run, ("security-scan",), actor, "api", "second")
        await db.commit()

    run = await _run(rid)
    assert set(run.gate_overrides) == {"policy", "security-scan"}
    assert run.gate_overrides["policy"]["reason"] == "first"
    assert run.gate_overrides["security-scan"]["origin"] == "api"

    # a repeat override of one gate replaces its entry and leaves the other alone
    async with get_db_session() as db:
        await gos._record_overrides(db, await db.get(Run, rid), ("policy",), actor, "api", "third")
        await db.commit()
    run = await _run(rid)
    assert set(run.gate_overrides) == {"policy", "security-scan"}
    assert run.gate_overrides["policy"]["reason"] == "third"
    assert run.gate_overrides["security-scan"]["reason"] == "second"
