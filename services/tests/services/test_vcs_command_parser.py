"""Tests for the VCS comment command parser (#282 phase 4)."""

from terrapod.services.vcs_command_parser import Command, is_command_comment, parse


class TestBasicVocabulary:
    def test_plan_matches(self):
        c = parse("terrapod plan")
        assert c == Command(verb="plan", workspace=None, raw="terrapod plan")

    def test_apply_matches(self):
        c = parse("terrapod apply")
        assert c is not None and c.verb == "apply"

    def test_unlock_matches(self):
        c = parse("terrapod unlock")
        assert c is not None and c.verb == "unlock"

    def test_merge_is_not_a_verb(self):
        """`terrapod merge` is gone, and must not be reinstated.

        It force-merged the pull request through the App's own credentials,
        skipping the cross-workspace gate, authorized by nothing but the
        ability to type a comment. It now reads as an unrecognised word, so
        anyone who types it gets the usage table and is told plainly that it
        is not a command -- which beats a silent no-op.

        Workspace-configured auto-merge is a different feature and is
        untouched: it merges after a SUCCESSFUL apply, under the workspace's
        own `auto_merge` setting.
        """
        c = parse("terrapod merge")
        assert c is not None
        assert c.verb == "help"
        assert c.unrecognised == "merge"

    def test_help_matches(self):
        c = parse("terrapod help")
        assert c is not None and c.verb == "help"


class TestWorkspaceFlag:
    def test_short_flag(self):
        c = parse("terrapod apply -W accounts-alpha-net")
        assert c is not None
        assert c.verb == "apply"
        assert c.workspace == "accounts-alpha-net"

    def test_long_flag_with_equals(self):
        c = parse("terrapod plan --workspace=billing-prod")
        assert c is not None
        assert c.workspace == "billing-prod"

    def test_long_flag_with_space(self):
        c = parse("terrapod plan --workspace billing-prod")
        assert c is not None
        assert c.workspace == "billing-prod"

    def test_no_flag_returns_none(self):
        c = parse("terrapod plan")
        assert c is not None and c.workspace is None


class TestPrefixMatching:
    def test_mid_sentence_does_not_match(self):
        """Mentions of `terrapod` mid-text are not commands."""
        assert parse("Earlier I was using terrapod apply but...") is None
        assert parse("see terrapod docs") is None

    def test_must_start_line(self):
        """Indented start is OK; suffix after `terrapod foo` on the same line is ignored."""
        c = parse("  terrapod apply  # please")
        assert c is not None and c.verb == "apply"

    def test_at_prefix_matches(self):
        """`@terrapod-bot apply` matches when the prefix is configured."""
        c = parse("@terrapod-bot apply", mention_prefix="terrapod-bot")
        assert c is not None and c.verb == "apply"

    def test_at_prefix_does_not_match_default(self):
        """With the default `terrapod` prefix, `@terrapod-bot ...` is silently ignored."""
        # The observed prefix stripped of `@` is `terrapod-bot`, which
        # doesn't equal the default `terrapod`. The comment is ignored.
        assert parse("@terrapod-bot apply") is None

    def test_wrong_prefix_ignored(self):
        assert parse("atlantis apply") is None


class TestCodeFences:
    def test_inside_code_block_ignored(self):
        body = """Here's how it would work:

```
terrapod apply
```

Thoughts?"""
        assert parse(body) is None

    def test_after_code_block_matches(self):
        body = """Example:

```
some code
```

terrapod apply
"""
        c = parse(body)
        assert c is not None and c.verb == "apply"

    def test_inline_backticks_not_a_fence(self):
        """Single backticks should not flip the fence state."""
        c = parse("note that `terrapod` is the name\nterrapod apply")
        assert c is not None and c.verb == "apply"


class TestMultilineBodies:
    def test_first_command_wins(self):
        body = "terrapod plan\nterrapod apply"
        c = parse(body)
        assert c is not None and c.verb == "plan"

    def test_finds_command_after_prose(self):
        body = "Looks good!\n\nterrapod apply"
        c = parse(body)
        assert c is not None and c.verb == "apply"


class TestUnknownVerb:
    def test_typo_becomes_help(self):
        """A deliberate-looking `terrapod ploon` resolves to help so the
        dispatcher can reply with usage instead of silent-ignoring."""
        c = parse("terrapod ploon")
        assert c is not None and c.verb == "help"

    def test_bare_terrapod_is_not_a_command(self):
        """`terrapod` with no verb has no second token to match."""
        assert parse("terrapod") is None

    def test_trailing_punctuation_stripped(self):
        c = parse("terrapod apply!")
        assert c is not None and c.verb == "apply"


class TestIsCommandComment:
    def test_true_for_command(self):
        assert is_command_comment("terrapod plan") is True

    def test_false_for_prose(self):
        assert is_command_comment("looks good to me!") is False

    def test_false_for_code_block(self):
        body = "```\nterrapod apply\n```"
        assert is_command_comment(body) is False


# ── naming the token we did not understand (#1799) ────────────────────
#
# Every unknown verb becomes `help`, which is what lets a typo get an answer
# at all. But answering a typo with a bare usage table reads as a non-sequitur
# — the author wants to know that `plna` was the problem.


class TestAnUnrecognisedVerbIsCarried:
    def test_a_lone_mistyped_verb_is_named(self):
        cmd = parse("terrapod plna")
        assert cmd.verb == "help"
        assert cmd.unrecognised == "plna"

    def test_a_known_verb_carries_nothing(self):
        assert parse("terrapod plan").unrecognised is None
        assert parse("terrapod help").unrecognised is None

    def test_prose_that_merely_opens_with_the_prefix_is_not_named(self):
        """`terrapod is broken` is a sentence, not a typo. Quoting "is" back
        would read as the parser talking nonsense, so the reply falls back to
        the plain usage table."""
        cmd = parse("terrapod is broken")
        assert cmd.verb == "help"
        assert cmd.unrecognised is None

    def test_trailing_punctuation_does_not_hide_a_typo(self):
        assert parse("terrapod aply.").unrecognised == "aply"


class TestOverride:
    def test_bare_override_scopes_every_workspace_with_no_reason(self):
        assert parse("terrapod override") == Command(
            verb="override", workspace=None, raw="terrapod override"
        )

    def test_a_workspace_flag_scopes_it_to_one(self):
        c = parse("terrapod override -W prod")
        assert (c.verb, c.workspace, c.rest, c.usage_error) == ("override", "prod", None, None)

    def test_the_rest_of_the_line_is_the_reason(self):
        c = parse("terrapod override -W prod reviewed with the security team")
        assert (c.workspace, c.rest) == ("prod", "reviewed with the security team")

    def test_a_reason_without_a_workspace(self):
        c = parse("terrapod override false positive, see the run")
        assert (c.workspace, c.rest) == (None, "false positive, see the run")

    def test_the_flag_may_follow_the_reason(self):
        c = parse("terrapod override accepted risk --workspace=prod")
        assert (c.workspace, c.rest) == ("prod", "accepted risk")

    def test_mixed_case_verb_keeps_the_reason_as_written(self):
        c = parse("Terrapod OVERRIDE -W prod Looks Fine")
        assert (c.verb, c.workspace, c.rest) == ("override", "prod", "Looks Fine")

    def test_a_reason_is_only_read_for_override(self):
        """Every verb keeps its prose in `rest`; only the override route reads it."""
        import inspect

        from terrapod.services import vcs_command_dispatcher as disp

        assert parse("terrapod apply -W prod now please").rest == "now please"
        src = inspect.getsource(disp)
        assert src.count("cmd.rest") == 1
        assert "_route_override(" in src[: src.index("cmd.rest")].rsplit("elif", 1)[1]

    def test_code_fenced_override_is_ignored(self):
        assert parse("```\nterrapod override -W prod\n```") is None

    def test_mid_sentence_override_is_not_a_command(self):
        assert parse("please run terrapod override") is None

    def test_a_comma_glued_to_another_name_is_not_consumed(self):
        c = parse("terrapod override -W prod,stage")
        assert (c.workspace, c.usage_error) == (None, "-W prod,stage")

    def test_a_comma_then_a_space_ends_the_workspace(self):
        c = parse("terrapod override -W prod, reviewed")
        assert (c.workspace, c.rest) == ("prod", "reviewed")
