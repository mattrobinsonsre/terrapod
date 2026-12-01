"""Look-alike flags, flags on the next line, and the reusable `find_stray_flag`."""

import pytest

from terrapod.services import vcs_command_dispatcher as disp
from terrapod.services.vcs_command_parser import find_stray_flag, parse

_SCOPED_VERBS = ("plan", "apply", "unlock")

# Each must be refused (usage error, no scope) after `terrapod <verb>`.
_REFUSED_TAILS = [
    # dash look-alikes outside Pd
    "\u02d7W prod",
    "\u2043W prod",
    "\u2796W prod",
    "\u30fcW prod",
    "\uff70W prod",
    "\u30fc\u30fcworkspace prod",
    # look-alike letters after a dash
    "-\uff37 prod",
    "-\u051c prod",
    "-\U0001d416 prod",
    "-\u1d42 prod",
    "-\u0412 prod",
    "--\uff57orkspace prod",
    # invisible characters inside or before the flag
    "-\u200bW prod",
    "-\u00adW prod",
    "\u00adW prod",
    "-\u0301W prod",
    "\u200b-W prod",
    "-W\u200b prod",
    "-W\u2060 prod",
    "\u202e-W prod",
    # markdown and URLs
    "_-W prod_",
    "*-W prod*",
    "https://x/-W prod",
    # only a comma (then space or end) may follow the name
    "-W prod;",
    "-W prod!",
    "-W prod?",
    "-W prod:",
    "-W prod,,",
    "--workspace=prod!",
]

# A flag on the line after the command, or after a line break `splitlines` honours.
_NEXT_LINE_BODIES = [
    "terrapod {verb}\n-W prod",
    "terrapod {verb}\r\n-W prod",
    "terrapod {verb}\n\n  \n-W prod",
    "terrapod {verb}\n  -W prod",
    "terrapod {verb}\n\u2014W prod",
    "terrapod {verb}\n\u2014 W prod",
    "terrapod {verb}\n--workspace=prod",
    "terrapod {verb}\n\u2013workspace prod",
    "terrapod {verb}\n-w prod",
    "terrapod {verb}\n-\u200bW prod",
    "terrapod {verb} -W prod\n-W staging",
    "terrapod {verb} because of the outage\n-W prod",
    "terrapod {verb}\n```\nsome code\n```\n-W prod",
] + [
    "terrapod {verb}" + sep + "-W prod"
    for sep in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r")
]

# Prose that must still run as before (tail, expected workspace).
_ALLOWED_TAILS = [
    ("see https://github.com/a/b-c", None),
    ("-W prod,", "prod"),
    ("-W prod, thanks", "prod"),
    ("-W prod please", "prod"),
    ("when pre-prod is ready", None),
    ("reviewed \u2014 ok", None),
    ("now -- thanks", None),
    ("- looks good", None),
    ("\u30b3\u30fc\u30d2\u30fc please", None),
    ("caf\u0065\u0301 time", None),
    ("snake_case-name is fine", None),
]

_ALLOWED_BODIES = [
    "terrapod {verb}\n\u2014Alex",
    "terrapod {verb}\n-- \nAlex",
    "terrapod {verb}\n\u2014Walter",
    "terrapod {verb}\n- looks good",
    "terrapod {verb}\n-1 from me",
    "terrapod {verb} -W prod\nthanks!",
]


@pytest.mark.parametrize("verb", _SCOPED_VERBS)
@pytest.mark.parametrize("tail", _REFUSED_TAILS)
def test_a_look_alike_flag_is_refused(verb, tail):
    c = parse(f"terrapod {verb} {tail}")
    assert c is not None and c.verb == verb
    assert c.usage_error, tail
    assert c.workspace is None


@pytest.mark.parametrize("verb", _SCOPED_VERBS)
@pytest.mark.parametrize("body", _NEXT_LINE_BODIES)
def test_a_flag_on_the_next_line_is_refused(verb, body):
    c = parse(body.format(verb=verb))
    assert c is not None and c.verb == verb
    assert c.usage_error, repr(body)
    assert c.workspace is None


@pytest.mark.parametrize("verb", _SCOPED_VERBS)
@pytest.mark.parametrize(("tail", "workspace"), _ALLOWED_TAILS)
def test_prose_is_still_allowed(verb, tail, workspace):
    c = parse(f"terrapod {verb} {tail}")
    assert c.usage_error is None, tail
    assert c.workspace == workspace


@pytest.mark.parametrize("verb", _SCOPED_VERBS)
@pytest.mark.parametrize("body", _ALLOWED_BODIES)
def test_an_ordinary_next_line_is_still_allowed(verb, body):
    c = parse(body.format(verb=verb))
    assert c.verb == verb
    assert c.usage_error is None, repr(body)


def test_help_is_unaffected_by_the_next_line():
    assert parse("terrapod help\n-W prod").usage_error is None


def test_the_line_after_a_fenced_command_is_not_a_command():
    assert parse("```\nterrapod apply\n```\n-W prod") is None


class TestTheDashSet:
    def test_it_holds_the_look_alikes_outside_pd(self):
        from terrapod.services.vcs_command_parser import DASHES

        for ch in "\u00ad\u02d7\u2043\u2212\u2796\u30fc\ufe58\ufe63\uff0d\uff70":
            assert ch in DASHES, hex(ord(ch))


class TestFindStrayFlag:
    @pytest.mark.parametrize(
        ("text", "token"),
        [
            ("because of the outage \u2014W prod", "\u2014W"),
            ("ok (-W prod)", "(-W"),
            ("ok \u2014 W prod", "\u2014 W"),
            ("ok -\u200bW prod", "-W"),
            ("line one\n-W prod", "-W"),
            ("-\uff37 prod", "-\uff37"),
            ("https://x/-W", "https://x/-W"),
        ],
    )
    def test_it_names_the_offending_token(self, text, token):
        assert find_stray_flag(text) == token

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "because of the outage",
            "pre-prod is ready, reviewed \u2014 ok",
            "a - b -- c",
            "-5% and -1",
            "see https://github.com/a/b-c",
        ],
    )
    def test_prose_has_no_stray_flag(self, text):
        assert find_stray_flag(text) is None


class TestTheLeftoverText:
    def test_it_is_the_text_after_the_recognised_flags(self):
        c = parse("terrapod apply -W prod because of the outage")
        assert c.workspace == "prod"
        assert c.rest == "because of the outage"

    def test_flags_are_removed_from_it(self):
        assert parse("terrapod apply hotfix -W prod now").rest == "hotfix now"

    def test_it_is_none_when_empty(self):
        assert parse("terrapod plan").rest is None
        assert parse("terrapod apply -W prod").rest is None


def test_the_usage_reply_strips_bidi_and_invisible_controls():
    body = disp._usage_error_body("-W pro\u202ed\u200b\u2066x")
    for ch in "\u202e\u200b\u2066":
        assert ch not in body
    assert "`-W prodx`" in body
