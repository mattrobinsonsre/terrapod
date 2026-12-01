"""The `terrapod unlock` PR comment releases the whole lock, including its
reason and holder (#1705)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from terrapod.auth import capabilities as cap
from terrapod.services import vcs_command_dispatcher


def _ws(**kw):
    base = {
        "name": "prod-network",
        "locked": True,
        "lock_id": "lock-ops@example.com",
        "lock_reason": "maintenance window",
        "locked_by": "ops@example.com",
    }
    base.update(kw)
    return SimpleNamespace(**base)


async def test_unlock_clears_the_reason_and_holder():
    ws = _ws()
    db = AsyncMock()

    await vcs_command_dispatcher._route_unlock(db, [ws], "octocat", "12345")

    assert ws.locked is False
    assert ws.lock_id is None
    assert ws.lock_reason is None
    assert ws.locked_by is None
    db.commit.assert_awaited_once()


async def test_an_unlocked_workspace_is_left_untouched():
    ws = _ws(locked=False, lock_id=None, lock_reason=None, locked_by=None)
    db = AsyncMock()

    await vcs_command_dispatcher._route_unlock(db, [ws], "octocat", "12345")

    assert ws.locked is False
    assert ws.lock_reason is None


# ── A linked commenter unlocks only what their Terrapod capabilities allow ──

_ALICE = SimpleNamespace(email="alice@example.com")
_PLAN_TIER = frozenset(
    cap.expand_preset(
        workspace_permission="plan",
        pool_permission=None,
        registry_permission=None,
        catalog_permission=None,
    )
)


# Capabilities are resolved once per command in `_route`; these take them as given.


async def test_a_linked_commenter_releases_their_own_lock_with_workspace_lock_alone():
    ws = _ws(lock_id="lock-alice@example.com", locked_by="alice@example.com")
    refused = await vcs_command_dispatcher._route_unlock(
        AsyncMock(),
        [ws],
        "octocat",
        "12345",
        principal=_ALICE,
        caps={ws.name: frozenset({cap.WORKSPACE_LOCK})},
    )

    assert ws.locked is False
    assert not refused


async def test_someone_elses_lock_needs_force_unlock_and_is_left_alone_without_it():
    ws = _ws()
    refused = await vcs_command_dispatcher._route_unlock(
        AsyncMock(),
        [ws],
        "octocat",
        "12345",
        principal=_ALICE,
        caps={ws.name: frozenset({cap.WORKSPACE_LOCK})},
    )

    assert ws.locked is True
    assert ws.lock_id == "lock-ops@example.com"
    assert "workspace:force-unlock" in refused[ws.name]
    assert "@example.com" not in refused[ws.name]


async def test_force_unlock_releases_someone_elses_lock():
    ws = _ws()
    refused = await vcs_command_dispatcher._route_unlock(
        AsyncMock(),
        [ws],
        "octocat",
        "12345",
        principal=_ALICE,
        caps={ws.name: frozenset({cap.WORKSPACE_LOCK, cap.WORKSPACE_FORCE_UNLOCK})},
    )

    assert ws.locked is False
    assert not refused


async def test_unlock_by_comment_no_longer_force_unlocks_for_a_mapped_plan_user():
    """The bug: `terrapod unlock` blanked anyone's lock on push access alone. A
    plan-tier user holds `workspace:lock` but not `workspace:force-unlock`."""
    ws = _ws()
    refused = await vcs_command_dispatcher._route_unlock(
        AsyncMock(),
        [ws],
        "octocat",
        "12345",
        principal=_ALICE,
        caps={ws.name: frozenset(_PLAN_TIER)},
    )

    assert (ws.locked, ws.lock_id, ws.locked_by) == (
        True,
        "lock-ops@example.com",
        "ops@example.com",
    )
    assert ws.lock_reason == "maintenance window"
    assert ws.name in refused
