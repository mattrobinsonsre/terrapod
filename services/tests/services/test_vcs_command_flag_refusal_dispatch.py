"""A command carrying a flag the parser could not read touches nothing.

These drive `handle_vcs_comment_dispatch` with the real `_route`, on a PR that
affects several workspaces, and assert that nothing but the two read-only
lookups happened: no run, lock or status change, no audit row, no enqueue.
"""

import re
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.services import vcs_command_dispatcher as disp
from terrapod.services.vcs_identity_service import Commenter

CONN_ID = uuid.uuid4()


def _conn():
    return SimpleNamespace(id=CONN_ID, provider="github")


def _sess():
    return SimpleNamespace(
        id=uuid.uuid4(),
        vcs_connection_id=CONN_ID,
        repo="org/repo",
        pr_number=7,
        state="open",
        head_sha="deadbeef",
    )


def _ws(name):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        vcs_repo_url="https://github.com/org/repo",
        vcs_workflow="apply_then_merge",
    )


def _db(sess, workspaces):
    sess_res = MagicMock()
    sess_res.scalar_one_or_none = MagicMock(return_value=sess)
    ws_res = MagicMock()
    ws_res.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=workspaces)))
    db = AsyncMock()
    db.get = AsyncMock(return_value=_conn())
    db.execute = AsyncMock(side_effect=[sess_res, ws_res])
    # The identity check runs in a savepoint; an unlinked commenter keeps push access.
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=nested)
    nested.__aexit__ = AsyncMock(return_value=False)
    db.begin_nested = MagicMock(return_value=nested)
    return db


def _payload(body):
    return {
        "connection_id": str(CONN_ID),
        "repo": "org/repo",
        "pr_number": 7,
        "comment_id": "4242",
        "actor_login": "octocat",
        "actor_user_id": "1",
        "body": body,
    }


@asynccontextmanager
async def _session_cm(db):
    yield db


async def _dispatch(body, *, workspaces=("prod", "staging", "dev")):
    db = _db(_sess(), [_ws(n) for n in workspaces])
    with (
        patch.multiple(
            disp,
            get_db_session=MagicMock(return_value=_session_cm(db)),
            _actor_push_access=AsyncMock(return_value=True),
            _react=AsyncMock(return_value=99),
            _unreact=AsyncMock(),
            _post_comment=AsyncMock(),
            _commenter_for=AsyncMock(return_value=Commenter(principal=None, linked=False)),
            _capabilities=AsyncMock(return_value={}),
            enqueue_trigger=AsyncMock(),
            log_vcs_action=AsyncMock(),
        ),
        patch.object(disp.run_service, "confirm_run", new_callable=AsyncMock) as confirm,
        patch.object(disp.run_service, "cancel_run", new_callable=AsyncMock) as cancel,
    ):
        await disp.handle_vcs_comment_dispatch(_payload(body))
        return SimpleNamespace(
            db=db,
            confirm=confirm,
            cancel=cancel,
            enqueue=disp.enqueue_trigger,
            audit=disp.log_vcs_action,
            identity=disp._commenter_for,
            capabilities=disp._capabilities,
            posts=disp._post_comment.await_args_list,
            reacts=[c.args[4] for c in disp._react.await_args_list],
            unreacts=disp._unreact.await_count,
        )


_MALFORMED = [
    "terrapod apply \u2014W prod",
    "terrapod plan \u2013workspace prod",
    "terrapod unlock -w prod",
    "terrapod apply -Wprod",
    "terrapod plan -W _prod",
    "terrapod unlock -W prod/x",
    "terrapod apply -W",
    "terrapod apply -W prod -W staging",
    "Terrapod APPLY \u2014W prod",
    'terrapod apply "-W prod"',
    "terrapod plan (-W prod)",
    "terrapod unlock ---W prod",
    "terrapod apply \uff0dW prod",
    "terrapod plan \ufe63W prod",
    "terrapod unlock -W prod,stage",
    "terrapod apply\n-W prod",
    "terrapod plan\u2028-W prod",
    "terrapod unlock \u30fcW prod",
    "terrapod apply -\uff37 prod",
    "terrapod apply -\u200bW prod",
]


@pytest.mark.parametrize("body", _MALFORMED)
async def test_a_malformed_command_touches_nothing(body):
    r = await _dispatch(body)

    # Only the session and workspace lookups ran: no run query, no commit.
    assert r.db.execute.await_count == 2
    r.db.commit.assert_not_awaited()
    r.db.add.assert_not_called()
    r.db.flush.assert_not_awaited()
    r.confirm.assert_not_awaited()
    r.cancel.assert_not_awaited()
    r.enqueue.assert_not_awaited()
    r.audit.assert_not_awaited()


@pytest.mark.parametrize("body", _MALFORMED)
async def test_a_malformed_command_is_refused_before_the_identity_and_capability_checks(body):
    r = await _dispatch(body)

    r.identity.assert_not_awaited()
    r.capabilities.assert_not_awaited()
    assert "could not read" in r.posts[0].args[3]


@pytest.mark.parametrize("body", _MALFORMED)
async def test_a_malformed_command_gets_a_thumbs_down_and_one_reply(body):
    r = await _dispatch(body)

    assert r.reacts == [disp.ACK_RECEIVED, disp.ACK_REJECTED]
    assert r.unreacts == 1
    assert len(r.posts) == 1


async def test_the_reply_names_the_token_in_a_code_span_and_says_how_to_fix_it():
    r = await _dispatch("terrapod apply \u2014W prod")
    body = r.posts[0].args[3]

    assert "`\u2014W`" in body
    assert "`-W <workspace>`" in body
    assert "not run" in body


async def test_the_reply_cannot_be_read_as_a_command_or_ping_anyone():
    r = await _dispatch("terrapod apply -x@octocat.example `@someone")
    body = r.posts[0].args[3]

    assert not any(line.lstrip().lower().startswith("terrapod") for line in body.splitlines())
    assert not re.search(r"[\w.]+@[\w.]+", body)
    assert "@" not in body
    # The one backtick the token carried cannot break out of its span.
    assert body.count("`") % 2 == 0


async def test_a_long_token_is_truncated():
    r = await _dispatch("terrapod apply --" + "a" * 500)
    assert "a" * 100 not in r.posts[0].args[3]


async def test_a_well_formed_scoped_command_still_runs_on_the_one_workspace():
    db = _db(_sess(), [_ws("prod"), _ws("staging")])
    with (
        patch.multiple(
            disp,
            get_db_session=MagicMock(return_value=_session_cm(db)),
            _actor_push_access=AsyncMock(return_value=True),
            _react=AsyncMock(return_value=99),
            _unreact=AsyncMock(),
            _post_comment=AsyncMock(),
            _route_apply=AsyncMock(return_value=({}, {})),
            _commenter_for=AsyncMock(return_value=Commenter(principal=None, linked=False)),
            enqueue_trigger=AsyncMock(),
            log_vcs_action=AsyncMock(),
        ),
    ):
        await disp.handle_vcs_comment_dispatch(_payload("terrapod apply -W prod please"))
        candidates = disp._route_apply.await_args.args[2]
        audited = disp.log_vcs_action.await_count

    assert [w.name for w in candidates] == ["prod"]
    assert audited == 1


async def test_an_unauthorised_author_gets_the_permission_refusal_not_the_usage():
    db = _db(_sess(), [_ws("prod")])
    with patch.multiple(
        disp,
        get_db_session=MagicMock(return_value=_session_cm(db)),
        _actor_push_access=AsyncMock(return_value=False),
        _react=AsyncMock(return_value=99),
        _unreact=AsyncMock(),
        _post_comment=AsyncMock(),
    ):
        await disp.handle_vcs_comment_dispatch(_payload("terrapod apply \u2014W prod"))
        body = disp._post_comment.await_args.args[3]

    assert body == disp._NO_PUSH_ACCESS_BODY
