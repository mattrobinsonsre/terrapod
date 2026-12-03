"""PR comment commands against real Postgres roles, real identity links and the real
audit table; the provider is faked at `github_service`. Run serially."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from terrapod.auth import capabilities as cap
from terrapod.auth.recent_users import mark_user_seen
from terrapod.db.models import (
    AuditLog,
    PRSession,
    Role,
    Run,
    User,
    VCSConnection,
    VCSIdentityLink,
    Workspace,
)
from terrapod.db.session import get_db_session
from terrapod.services import github_service, run_service, workspace_rbac_service
from terrapod.services.audit_service import query_audit_log
from terrapod.services.vcs_command_dispatcher import handle_vcs_comment_dispatch
from tests.integration.conftest import assign_role, insert_role

pytestmark = pytest.mark.integration

ALICE = "alice@example.com"
PR = 7


async def _seed(
    *, link_role: str | None, lock_holder: str | None = "bob@example.com", seen: bool = True
):
    """A GitHub connection, an apply-then-merge workspace on a tracked PR, and Alice
    linked as GitHub account 4242 with `link_role` both held and pinned."""
    tag = uuid.uuid4().hex[:8]
    repo = f"org-{tag}/repo"
    async with get_db_session() as db:
        conn = VCSConnection(
            name=f"gh-{tag}",
            provider="github",
            server_url="",
            github_installation_id=int(tag[:7], 16) + 1,
        )
        db.add(conn)
        await db.flush()
        ws = Workspace(
            name=f"ws-{tag}",
            vcs_connection_id=conn.id,
            vcs_repo_url=f"https://github.com/{repo}",
            vcs_workflow="apply_then_merge",
            labels={"env": "pr"},
            locked=lock_holder is not None,
            lock_id=f"lock-{lock_holder}" if lock_holder else None,
            locked_by=lock_holder,
            lock_reason="maintenance" if lock_holder else None,
        )
        db.add(ws)
        db.add(
            PRSession(
                vcs_connection_id=conn.id, repo=repo, pr_number=PR, head_sha="a" * 40, state="open"
            )
        )
        if link_role:
            db.add(
                VCSIdentityLink(
                    provider="github",
                    host="github.com",
                    vcs_user_id="4242",
                    vcs_login="octocat",
                    terrapod_email=ALICE,
                    identity_provider="local",
                    pinned_roles=[link_role],
                )
            )
        await db.commit()
        ids = {"conn": conn.id, "ws": ws.id, "repo": repo}
    if link_role:
        await _role(link_role, link_role.split("-")[-1])
        await assign_role(None, "local", ALICE, link_role)
        if seen:
            await mark_user_seen(ALICE, 3600)
    return ids


async def _role(name, level):
    """A custom role reaching the seeded workspaces, at a preset level."""
    await insert_role(None, name, workspace_permission=level, allow_labels={"env": "pr"})


async def _planned_run(ws_id, *, is_destroy=False):
    async with get_db_session() as db:
        run = Run(
            workspace_id=ws_id,
            created_by="tests",
            status="planned",
            is_destroy=is_destroy,
            vcs_pull_request_number=PR,
        )
        db.add(run)
        await db.commit()
        return run.id


async def _comment(ids, body, *, user_id="4242", login="octocat"):
    """Dispatch one comment with push access granted; returns the replies posted."""
    with (
        patch.object(github_service, "actor_has_push_access", AsyncMock(return_value=True)),
        patch.object(github_service, "add_comment_reaction", AsyncMock(return_value=1)),
        patch.object(github_service, "remove_comment_reaction", AsyncMock()),
        patch.object(github_service, "create_pr_comment", AsyncMock()) as post,
        patch.object(
            github_service,
            "get_pull_request",
            AsyncMock(return_value=SimpleNamespace(from_fork=False)),
        ),
    ):
        await handle_vcs_comment_dispatch(
            {
                "connection_id": str(ids["conn"]),
                "repo": ids["repo"],
                "pr_number": PR,
                "comment_id": "99",
                "actor_login": login,
                "actor_user_id": user_id,
                "body": body,
            }
        )
    return [c.args[4] for c in post.await_args_list]


async def _ws(ids):
    async with get_db_session() as db:
        return await db.get(Workspace, ids["ws"])


async def _rows(ids):
    async with get_db_session() as db:
        result = await db.execute(select(AuditLog).where(AuditLog.resource_id == str(ids["ws"])))
        return list(result.scalars().all())


def _no_email(replies):
    for body in replies:
        assert ALICE not in body and "bob@example.com" not in body, body


async def test_unlock_by_comment_no_longer_force_unlocks_for_a_mapped_plan_user(app):
    ids = await _seed(link_role="ws-plan")

    replies = await _comment(ids, "terrapod unlock")

    ws = await _ws(ids)
    assert (ws.locked, ws.lock_id, ws.locked_by) == (
        True,
        "lock-bob@example.com",
        "bob@example.com",
    )
    (body,) = replies
    assert "workspace:force-unlock" in body and "`@octocat`" in body
    _no_email(replies)
    (row,) = await _rows(ids)
    assert (row.status_code, row.actor_email, row.actor_login) == (403, ALICE, "octocat")


async def test_a_mapped_plan_user_releases_their_own_lock(app):
    ids = await _seed(link_role="ws-plan", lock_holder=ALICE)

    assert await _comment(ids, "terrapod unlock") == []

    assert (await _ws(ids)).locked is False
    (row,) = await _rows(ids)
    assert (row.status_code, row.actor_email) == (200, ALICE)


async def test_a_mapped_admin_may_break_someone_elses_lock(app):
    ids = await _seed(link_role="ws-admin")

    assert await _comment(ids, "terrapod unlock") == []

    assert (await _ws(ids)).locked is False


async def test_a_mapped_action_is_findable_by_the_actor_filter(app):
    ids = await _seed(link_role="ws-plan", lock_holder=ALICE)
    await _comment(ids, "terrapod unlock")

    async with get_db_session() as db:
        found, total = await query_audit_log(db, actor=ALICE)
    assert total == 1
    assert (found[0].origin, found[0].actor_type) == ("pr_comment", "vcs_user")


async def test_a_mapped_write_user_may_apply_and_a_plan_user_may_not(app):
    ids = await _seed(link_role="ws-write", lock_holder=None)
    await _planned_run(ids["ws"])
    with patch.object(run_service, "confirm_run", AsyncMock()) as confirm:
        await _comment(ids, "terrapod apply")
    confirm.assert_awaited_once()

    other = await _seed(link_role=None, lock_holder=None)
    async with get_db_session() as db:
        db.add(
            VCSIdentityLink(
                provider="github",
                host="github.com",
                vcs_user_id="5151",
                vcs_login="carol",
                terrapod_email="carol@example.com",
                identity_provider="local",
                pinned_roles=["ws-plan"],
            )
        )
        await db.commit()
    await _role("ws-plan", "plan")
    await assign_role(None, "local", "carol@example.com", "ws-plan")
    await mark_user_seen("carol@example.com", 3600)
    await _planned_run(other["ws"])
    with patch.object(run_service, "confirm_run", AsyncMock()) as confirm:
        replies = await _comment(other, "terrapod apply", user_id="5151", login="carol")
    confirm.assert_not_awaited()
    assert "`run:apply`" in replies[0]
    assert "carol@example.com" not in replies[0]


async def test_a_destroy_needs_apply_destroy_which_run_apply_alone_lacks(app):
    ids = await _seed(link_role="ws-write", lock_holder=None)
    async with get_db_session() as db:
        role = await db.get(Role, "ws-write")
        role.capabilities = [cap.WORKSPACE_READ, cap.RUN_READ, cap.RUN_APPLY]
        await db.commit()
    await _planned_run(ids["ws"], is_destroy=True)
    with patch.object(run_service, "confirm_run", AsyncMock()) as confirm:
        replies = await _comment(ids, "terrapod apply")

    confirm.assert_not_awaited()
    assert "`run:apply-destroy`" in replies[0]


async def test_a_mapped_plan_user_may_not_re_plan(app):
    ids = await _seed(link_role="ws-plan", lock_holder=None)
    await _planned_run(ids["ws"])
    with patch(
        "terrapod.services.vcs_poller._create_vcs_run", AsyncMock(return_value=None)
    ) as create:
        replies = await _comment(ids, "terrapod plan")

    create.assert_not_awaited()
    assert "`run:apply`" in replies[0]
    async with get_db_session() as db:
        runs = (await db.execute(select(Run).where(Run.workspace_id == ids["ws"]))).scalars()
        assert [r.status for r in runs] == ["planned"], "a refused plan cancelled the run"


async def test_the_pin_is_a_ceiling_over_live_roles(app):
    """Alice holds write, but the link pins only plan: the link may not apply."""
    ids = await _seed(link_role="ws-plan", lock_holder=None)
    await _role("ws-write", "write")
    await assign_role(None, "local", ALICE, "ws-write")
    await _planned_run(ids["ws"])
    with patch.object(run_service, "confirm_run", AsyncMock()) as confirm:
        await _comment(ids, "terrapod apply")

    confirm.assert_not_awaited()


async def test_with_the_key_on_an_unlinked_account_is_refused_with_no_email_fallback(app):
    """A Terrapod user whose address matches the login is not a link."""
    ids = await _seed(link_role=None)
    async with get_db_session() as db:
        db.add(User(email="octocat@example.com", display_name="octocat", is_active=True))
        await db.commit()

    with patch("terrapod.config.settings.vcs.require_identity_mapping_for_commands", True):
        replies = await _comment(ids, "terrapod unlock", user_id="9999")

    assert (await _ws(ids)).locked is True
    (body,) = replies
    assert "`@octocat`" in body and "`9999`" in body
    assert "octocat@example.com" not in body
    (row,) = await _rows(ids)
    assert (row.status_code, row.actor_email) == (401, "")


async def test_with_the_key_off_an_unlinked_account_keeps_push_access_behaviour(app):
    ids = await _seed(link_role=None)

    assert await _comment(ids, "terrapod unlock", user_id="9999") == []

    assert (await _ws(ids)).locked is False
    (row,) = await _rows(ids)
    assert (row.status_code, row.actor_email) == (200, "")


async def test_a_database_error_part_way_through_the_checks_changes_nothing_and_answers(app):
    """The second workspace's capability lookup aborts the statement on real Postgres."""
    ids = await _seed(link_role="ws-admin", lock_holder=ALICE)
    async with get_db_session() as db:
        first = await db.get(Workspace, ids["ws"])
        second = Workspace(
            name=f"{first.name}-b",
            vcs_connection_id=ids["conn"],
            vcs_repo_url=first.vcs_repo_url,
            vcs_workflow="apply_then_merge",
            labels={"env": "pr"},
            locked=True,
            lock_id=f"lock-{ALICE}",
            locked_by=ALICE,
        )
        db.add(second)
        await db.commit()
        second_id = second.id

    real = workspace_rbac_service.resolve_workspace_capabilities_for

    async def _fails_on_the_second(db, user, ws, **kw):
        if ws.id == second_id:
            await db.execute(text("SELECT 1/0"))
        return await real(db, user, ws, **kw)

    with patch.object(
        workspace_rbac_service, "resolve_workspace_capabilities_for", _fails_on_the_second
    ):
        replies = await _comment(ids, "terrapod unlock")

    async with get_db_session() as db:
        locks = [(await db.get(Workspace, i)).locked for i in (ids["ws"], second_id)]
        rows = (
            (await db.execute(select(AuditLog).where(AuditLog.origin == "pr_comment")))
            .scalars()
            .all()
        )
    assert locks == [True, True], "a workspace was unlocked before the failure"
    (body,) = replies
    assert "could not" in body
    _no_email(replies)
    assert sorted(r.status_code for r in rows) == [401, 401]


async def test_a_link_whose_owner_is_idle_is_refused_with_the_key_off(app):
    """Not an unlinked commenter: an offboarded or idle user's account must not fall
    back to push access."""
    ids = await _seed(link_role="ws-admin", seen=False)

    replies = await _comment(ids, "terrapod unlock")

    assert (await _ws(ids)).locked is True
    (body,) = replies
    assert "not active" in body and "`@octocat`" in body
    _no_email(replies)
    (row,) = await _rows(ids)
    assert row.status_code == 403


async def test_a_replan_that_fails_on_one_workspace_still_replans_the_rest_and_answers(app):
    """`_replan_pr` rolls the session back after a failed create; the next workspace,
    the refusal reply and the audit rows must not read rows that rollback expired."""
    ids = await _seed(link_role="ws-write", lock_holder=None)
    async with get_db_session() as db:
        first = await db.get(Workspace, ids["ws"])
        others = [
            Workspace(
                name=f"{first.name}-{n}",
                vcs_connection_id=ids["conn"],
                vcs_repo_url=first.vcs_repo_url,
                vcs_workflow="apply_then_merge",
                labels={"env": "pr"} if n == "b" else {},
            )
            for n in ("b", "c")
        ]
        db.add_all(others)
        await db.flush()
        for ws_id in (first.id, *(w.id for w in others)):
            db.add(
                Run(
                    workspace_id=ws_id,
                    created_by="tests",
                    status="errored",
                    vcs_pull_request_number=PR,
                    vcs_branch="feature",
                    vcs_commit_sha="a" * 40,
                )
            )
        await db.commit()
        names = [first.name, *(w.name for w in others)]

    created: list[str] = []

    async def _create(db, ws, *_a, **_kw):
        created.append(ws.name)
        if len(created) == 1:  # whichever comes first, so the rest follow a rollback
            await db.execute(text("SELECT 1/0"))
        return None

    with patch("terrapod.services.vcs_poller._create_vcs_run", _create):
        replies = await _comment(ids, "terrapod plan")

    assert sorted(created) == sorted(names[:2]), "a workspace after the failed create was skipped"
    (body,) = replies
    assert f"`{names[2]}`" in body and "`run:apply`" in body, "the refusal for the third is lost"
    _no_email(replies)
    async with get_db_session() as db:
        rows = (
            (await db.execute(select(AuditLog).where(AuditLog.origin == "pr_comment")))
            .scalars()
            .all()
        )
    assert sorted(r.status_code for r in rows) == [200, 200, 403]
    assert {r.actor_email for r in rows} == {ALICE}
