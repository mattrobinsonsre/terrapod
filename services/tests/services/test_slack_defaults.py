"""Deployment-wide Slack defaults and the per-workspace event filter (#2885, #2865).

The cases here are the ones the obvious implementation gets wrong, rather than a
restatement of the resolver: a switch that a default could override, a sweep whose
SQL predicate excludes exactly the workspaces that now inherit, and a suppressed
terminal event that must still reach an approver who is waiting for it.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.config import SLACK_TRIGGERS, SlackConfig, settings
from terrapod.services import slack_notify_service as sn
from terrapod.services import workspace_settings as ws_settings


def _ws(channel="", *, triggers=None, enabled=True, name="prod"):
    return SimpleNamespace(
        id="ws-1", name=name, slack_channel=channel, slack_triggers=triggers, slack_enabled=enabled
    )


def _db_cm(run, ws):
    """Mirrors the helper in test_slack_notify_service.py: db.get yields run then ws."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = None  # no AI summary

    class CM:
        async def __aenter__(self):
            return SimpleNamespace(
                get=AsyncMock(side_effect=[run, ws]), execute=AsyncMock(return_value=result)
            )

        async def __aexit__(self, *a):
            return False

    return CM()


def _run(**kw):
    base = {
        "id": "run-1",
        "workspace_id": "ws-1",
        "resource_additions": 1,
        "resource_changes": 0,
        "resource_destructions": 0,
    }
    base.update(kw)
    return SimpleNamespace(**base)


class TestTheChannelResolves:
    def test_the_workspace_overrides_the_default(self):
        assert (
            ws_settings.effective_slack_channel(
                slack_channel="#own", slack_enabled=True, default_channel="#default"
            )
            == "#own"
        )

    def test_an_empty_channel_inherits_the_default(self):
        """The whole of #2885. Empty is INHERIT, not silence."""
        assert (
            ws_settings.effective_slack_channel(
                slack_channel="", slack_enabled=True, default_channel="#default"
            )
            == "#default"
        )

    def test_with_no_default_an_empty_channel_is_still_silent(self):
        """The pre-#2885 behaviour, which is what makes the migration a no-op."""
        assert (
            ws_settings.effective_slack_channel(
                slack_channel="", slack_enabled=True, default_channel=""
            )
            == ""
        )

    def test_the_switch_beats_a_channel_the_workspace_names_itself(self):
        assert (
            ws_settings.effective_slack_channel(
                slack_channel="#own", slack_enabled=False, default_channel=""
            )
            == ""
        )

    def test_the_switch_beats_the_deployment_default(self):
        """The ORDER, not merely the switch: silencing one workspace is more
        specific than a deployment default, so a default must not re-enable it.
        Swap the two checks in `effective_slack_channel` and only this fails."""
        assert (
            ws_settings.effective_slack_channel(
                slack_channel="", slack_enabled=False, default_channel="#default"
            )
            == ""
        )


class TestTheTriggersResolve:
    def test_the_workspace_overrides_the_default(self):
        assert ws_settings.effective_slack_triggers(
            slack_triggers=["run:errored"], default_triggers=["run:completed"]
        ) == frozenset({"run:errored"})

    def test_none_inherits_the_default(self):
        assert ws_settings.effective_slack_triggers(
            slack_triggers=None, default_triggers=["run:completed"]
        ) == frozenset({"run:completed"})

    def test_unset_at_both_levels_means_every_event(self):
        """What every workspace did before either setting existed."""
        assert (
            ws_settings.effective_slack_triggers(slack_triggers=None, default_triggers=None)
            == SLACK_TRIGGERS
        )

    def test_an_empty_list_is_an_explicit_nothing_not_an_inherit(self):
        """`[]` and `None` must not collapse: one is "post nothing", the other
        "ask the deployment". A truthiness test here would make them the same."""
        assert (
            ws_settings.effective_slack_triggers(
                slack_triggers=[], default_triggers=["run:completed"]
            )
            == frozenset()
        )


class TestTheChannelIsValidatedNotTransformed:
    """#2924. The attribute is read back by `terrapod_workspace`, so altering a
    configured value fails every apply, and truncating it stores a DIFFERENT
    channel."""

    def test_an_acceptable_channel_round_trips_byte_for_byte(self):
        assert ws_settings.validate_slack_channel("#ops") == "#ops"

    def test_surrounding_whitespace_is_refused_rather_than_stripped(self):
        with pytest.raises(ValueError, match="whitespace"):
            ws_settings.validate_slack_channel(" #ops ")

    def test_an_over_long_name_is_refused_rather_than_truncated(self):
        with pytest.raises(ValueError, match="at most"):
            ws_settings.validate_slack_channel("#" + "x" * ws_settings.MAX_SLACK_CHANNEL)

    def test_a_non_string_is_refused(self):
        with pytest.raises(ValueError, match="must be a string"):
            ws_settings.validate_slack_channel(17)

    def test_empty_is_accepted_because_it_now_means_inherit(self):
        assert ws_settings.validate_slack_channel("") == ""


class TestTheTriggerListIsValidated:
    def test_an_unknown_trigger_is_refused(self):
        with pytest.raises(ValueError, match="unknown trigger"):
            ws_settings.validate_slack_triggers(["run:nope"])

    def test_duplicates_are_collapsed(self):
        assert ws_settings.validate_slack_triggers(["run:errored", "run:errored"]) == [
            "run:errored"
        ]

    def test_none_and_empty_are_both_kept_distinct(self):
        assert ws_settings.validate_slack_triggers(None) is None
        assert ws_settings.validate_slack_triggers([]) == []


class TestTheDeploymentDefaultIsValidated:
    def test_an_unknown_default_trigger_is_refused_at_startup(self):
        """A mistyped trigger silently drops the event it was meant to announce,
        which is the failure #2885 exists to remove, wearing the costume of a
        working integration."""
        with pytest.raises(ValueError, match="unknown trigger"):
            SlackConfig(default_triggers=["run:erroredd"])

    def test_an_empty_default_list_is_kept_as_an_explicit_nothing(self):
        assert SlackConfig(default_triggers=[]).default_triggers == []

    def test_the_default_channel_is_tidied_rather_than_refused(self):
        """A stray space in a Helm value must not CrashLoopBackOff the API, and
        unlike the workspace attribute nothing reads this value back."""
        assert SlackConfig(default_channel="  #ops  ").default_channel == "#ops"


class TestTheSweepReachesWorkspacesThatInherit:
    """The approval backfill is a SQL predicate, not a Python read -- the one
    consultation site `effective_slack_channel` cannot cover."""

    def _clauses(self, default_channel):
        cfg = SimpleNamespace(slack=SimpleNamespace(default_channel=default_channel))
        with patch("terrapod.config.settings", cfg):
            return [str(c) for c in sn._sweep_reachable_clauses()]

    def test_without_a_default_only_a_workspace_naming_a_channel_is_swept(self):
        rendered = " ".join(self._clauses(""))
        assert "workspaces.slack_channel !=" in rendered
        assert "workspaces.slack_enabled" in rendered

    def test_with_a_default_a_workspace_with_no_channel_is_swept_too(self):
        """Left as `slack_channel != ''` and the backfill would skip precisely
        the workspaces the feature serves -- silently, because a sweep selecting
        nothing looks like a sweep with nothing to do."""
        rendered = " ".join(self._clauses("#default"))
        assert "workspaces.slack_channel !=" not in rendered
        assert "workspaces.slack_enabled" in rendered

    def test_a_disabled_workspace_is_never_swept(self):
        for default in ("", "#default"):
            assert any("slack_enabled" in c for c in self._clauses(default))


class TestTheHandlerHonoursBothLevels:
    """Patched the way `test_slack_notify_service.py` does it: at the SOURCE
    modules, because the handler imports them lazily inside the function, and
    `patch.object(settings.slack, ...)` rather than replacing settings wholesale."""

    def _bot(self):
        bot = MagicMock()
        bot.chat_postMessage = AsyncMock(return_value={"ok": True, "channel": "C1", "ts": "1.0"})
        return bot

    async def _drive(self, ws, trigger, *, default_channel="", existing_parent=False):
        bot = self._bot()
        redis = SimpleNamespace(
            hset=AsyncMock(),
            expire=AsyncMock(),
            hgetall=AsyncMock(
                return_value={"channel": "C1", "ts": "9.9"} if existing_parent else {}
            ),
        )
        with (
            patch.object(settings.slack, "enabled", True),
            patch.object(settings.slack, "bot_token", "xoxb-x"),
            patch.object(settings.slack, "default_channel", default_channel),
            patch.object(settings.slack, "default_triggers", None),
            patch("terrapod.db.session.get_db_session", return_value=_db_cm(_run(), ws)),
            patch("terrapod.redis.client.get_redis_client", return_value=redis),
            patch("terrapod.services.slack_notify_service._bot_client", return_value=bot),
            patch("terrapod.services.slack_notify_service._upload_plan_file", AsyncMock()),
        ):
            await sn.handle_slack_run_notify(
                {"run_id": "run-1", "workspace_id": "ws-1", "trigger": trigger}
            )
        return bot

    @pytest.mark.asyncio
    async def test_a_workspace_with_no_channel_posts_to_the_deployment_default(self):
        bot = await self._drive(_ws(""), "run:needs_attention", default_channel="#default")
        assert bot.chat_postMessage.await_count == 1
        assert bot.chat_postMessage.await_args.kwargs["channel"] == "#default"

    @pytest.mark.asyncio
    async def test_a_disabled_workspace_posts_nothing_even_with_a_default(self):
        bot = await self._drive(
            _ws("#own", enabled=False), "run:needs_attention", default_channel="#default"
        )
        assert bot.chat_postMessage.await_count == 0

    @pytest.mark.asyncio
    async def test_an_excluded_approval_event_posts_no_parent(self):
        bot = await self._drive(_ws("#own", triggers=["run:errored"]), "run:needs_attention")
        assert bot.chat_postMessage.await_count == 0

    @pytest.mark.asyncio
    async def test_an_excluded_terminal_event_still_threads_under_an_approval_parent(self):
        """zfarrell's own preference, settled on #2865: suppressing the applied
        message must not orphan an approver from the result they are waiting on.
        The list suppresses the STANDALONE post, not the threaded reply."""
        bot = await self._drive(
            _ws("#own", triggers=["run:needs_attention"]), "run:completed", existing_parent=True
        )
        assert bot.chat_postMessage.await_count == 1
        kwargs = bot.chat_postMessage.await_args.kwargs
        assert kwargs["thread_ts"] == "9.9"
        assert kwargs["channel"] == "C1"

    @pytest.mark.asyncio
    async def test_an_excluded_terminal_event_with_no_parent_stays_quiet(self):
        """The other half: nobody is waiting, so nothing is posted."""
        bot = await self._drive(
            _ws("#own", triggers=["run:needs_attention"]), "run:completed", existing_parent=False
        )
        assert bot.chat_postMessage.await_count == 0
