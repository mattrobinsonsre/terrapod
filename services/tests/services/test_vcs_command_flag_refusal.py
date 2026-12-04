"""A flag the parser cannot read must not widen a PR command to every workspace."""

import pytest

from terrapod.services.vcs_command_parser import Command, parse

# An unread `-W` leaves `workspace=None` ("every workspace"), so a flag-shaped
# token the parser did not consume marks the Command malformed (`usage_error`).

_SCOPED_VERBS = ("plan", "apply", "unlock")

# (comment tail, the token the usage error must name)
_MALFORMED_TAILS = [
    ("\u2014W prod", "\u2014W"),  # em dash
    ("\u2013W prod", "\u2013W"),  # en dash
    ("\u2010W prod", "\u2010W"),  # hyphen
    ("\u2212W prod", "\u2212W"),  # minus sign
    ("\u2014workspace prod", "\u2014workspace"),
    ("\u2013\u2013workspace=prod", "\u2013\u2013workspace=prod"),
    ("-w prod", "-w"),
    ("-Wprod", "-Wprod"),
    ("-W _prod", "-W _prod"),
    ("-W prod/x", "-W prod/x"),
    ("--workspace=prod/x", "--workspace=prod/x"),
    ("--workspace _prod", "--workspace _prod"),
    ("-W", "-W"),
    ("--workspace", "--workspace"),
    ("-W=", "-W="),
    ("-W prod -W staging", "-W staging"),
    ("-W prod --workspace=staging", "--workspace=staging"),
    ("--workspace prod --workspace prod", "--workspace prod"),
    ("-W -h", "-W -h"),
    ("--help", "--help"),
    ("-h", "-h"),
    ("--all", "--all"),
    ("-W\u00a0prod", "-W"),  # non-ASCII space is not the ASCII form
    ("`-W prod`", "`-W"),
    ("(-W prod)", "(-W"),
    ('"-W prod"', '"-W'),
    ("'-W prod'", "'-W"),
    ("[-W prod]", "[-W"),
    ("**-W prod**", "**-W"),
    ("---W prod", "---W"),
    ("----workspace prod", "----workspace"),
    ("\uff0dW prod", "\uff0dW"),  # fullwidth hyphen-minus
    ("\ufe63W prod", "\ufe63W"),  # small hyphen-minus
    ("\ufe58W prod", "\ufe58W"),  # small em dash
    ("\u2015W prod", "\u2015W"),  # horizontal bar
    ("\u2e3aW prod", "\u2e3aW"),  # two-em dash
    ("\u2014\u2014workspace=prod", "\u2014\u2014workspace=prod"),
    ("-\u2014W prod", "-\u2014W"),
    ("-W prod,stage", "-W prod,stage"),
    ("-W prod;stage", "-W prod;stage"),
    ("--workspace=prod,stage", "--workspace=prod,stage"),
    ("--Workspace prod", "--Workspace"),
    ("\u2014W", "\u2014W"),
]


class TestTheDashSet:
    def test_it_holds_every_category_pd_character_and_the_extras(self):
        import sys
        import unicodedata

        from terrapod.services.vcs_command_parser import DASHES as _DASHES

        pd = {chr(c) for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Pd"}
        assert pd <= set(_DASHES)
        for ch in (
            "-",
            "\u2010",
            "\u2013",
            "\u2014",
            "\u2015",
            "\u2212",
            "\ufe58",
            "\ufe63",
            "\uff0d",
        ):
            assert ch in _DASHES, hex(ord(ch))

    def test_every_member_is_a_dash(self):
        import unicodedata

        from terrapod.services.vcs_command_parser import _EXTRA_DASHES
        from terrapod.services.vcs_command_parser import DASHES as _DASHES

        for ch in _DASHES:
            assert unicodedata.category(ch) == "Pd" or ch in _EXTRA_DASHES, hex(ord(ch))


_DASH_FORMS = ("\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212")
_GENERATED = [
    form.format(d=d)
    for d in _DASH_FORMS
    for form in ("{d}W prod ok", "{d}{d}workspace prod", "{d}workspace=prod")
]
_MORE_MALFORMED = [
    "-W @prod",
    "\u2014workspace prod ok",
    "-W\u2003prod",
    "\u2014 W prod",
    "-- workspace prod",
    "- W prod",
    "\u2014 workspace=prod",
    "-W prod;rm why",
    "ok (\u2014W prod)",
    "\u2e3aW prod",
    "\u2e3bW prod",
    "\uff0d\uff0dworkspace prod",
    "\ufe63-workspace=prod",
    "ok -ish",
]


class TestEveryDashAndShapeIsRefused:
    @pytest.mark.parametrize("verb", _SCOPED_VERBS)
    @pytest.mark.parametrize("tail", _GENERATED + _MORE_MALFORMED)
    def test_it_is_marked_malformed(self, verb, tail):
        c = parse(f"terrapod {verb} {tail}")
        assert c is not None
        assert c.verb == verb
        assert c.usage_error, tail
        assert c.workspace is None


class TestAMalformedFlagIsRefused:
    @pytest.mark.parametrize("verb", _SCOPED_VERBS)
    @pytest.mark.parametrize(("tail", "token"), _MALFORMED_TAILS)
    def test_it_is_marked_malformed_and_names_the_token(self, verb, tail, token):
        c = parse(f"terrapod {verb} {tail}")
        assert c is not None
        assert c.verb == verb
        assert c.usage_error == token
        assert c.workspace is None

    @pytest.mark.parametrize("verb", _SCOPED_VERBS)
    def test_a_well_formed_command_is_not_malformed(self, verb):
        for tail in ("", "-W prod", "-W=prod", "--workspace prod", "--workspace=prod"):
            c = parse(f"terrapod {verb} {tail}".strip())
            assert c.usage_error is None, tail

    def test_the_verb_is_case_insensitive_and_so_is_the_refusal(self):
        c = parse("Terrapod APPLY \u2014W prod")
        assert c.verb == "apply"
        assert c.usage_error == "\u2014W"

    def test_a_malformed_flag_after_reason_text_is_still_refused(self):
        c = parse("terrapod apply for the hotfix \u2014W prod")
        assert c.usage_error == "\u2014W"

    def test_a_valid_flag_after_reason_text_still_scopes(self):
        c = parse("terrapod apply for the hotfix -W prod")
        assert c.usage_error is None
        assert c.workspace == "prod"

    def test_a_valid_flag_is_still_refused_next_to_a_bad_one(self):
        c = parse("terrapod apply -W prod \u2014W staging")
        assert c.usage_error == "\u2014W"
        assert c.workspace is None

    def test_help_is_unaffected(self):
        for line in ("terrapod help --all", "terrapod help \u2014W x", "terrapod help -h"):
            c = parse(line)
            assert c.verb == "help"
            assert c.usage_error is None

    def test_an_unknown_verb_is_unaffected(self):
        c = parse("terrapod aply -W")
        assert c.verb == "help"
        assert c.usage_error is None

    def test_a_malformed_flag_inside_a_code_fence_is_still_ignored(self):
        assert parse("```\nterrapod apply \u2014W prod\n```") is None

    def test_default_is_none_so_existing_constructions_are_unchanged(self):
        assert Command(verb="plan", workspace=None, raw="x").usage_error is None


class TestProseAfterTheCommandIsStillAllowed:
    @pytest.mark.parametrize("verb", _SCOPED_VERBS)
    @pytest.mark.parametrize(
        ("tail", "workspace"),
        [
            ("", None),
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
        ],
    )
    def test_prose_does_not_refuse_the_command(self, verb, tail, workspace):
        c = parse(f"terrapod {verb} {tail}".strip())
        assert c is not None
        assert c.verb == verb
        assert c.usage_error is None, tail
        assert c.workspace == workspace
