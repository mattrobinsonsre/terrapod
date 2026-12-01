"""The stray-flag rule canonicalises first, then matches once (#2733).

A combinatorial sweep over wrappers, dashes, W forms, separators and positions
must never widen a command, and a fixed prose corpus must never be refused.
"""

import itertools

import pytest

from terrapod.services import vcs_command_dispatcher as disp
from terrapod.services.vcs_command_parser import (
    DASHES,
    WEAK_DASHES,
    _canonical,
    find_stray_flag,
    parse,
)

_VERBS = ("plan", "apply", "unlock")

_WRAPPERS = [
    ("", ""),
    ("`", "`"),
    ("**", "**"),
    ("(", ")"),
    ('"', '"'),
    ("_", "_"),
    ("[", "]"),
    ("~~", "~~"),
    ("\u201c", "\u201d"),
    ("> ", ""),
    ("* ", ""),
    ("+ ", ""),
    ("- ", ""),
    ("1. ", ""),
    ("# ", ""),
]
_W_FORMS = ["W", "w", "\uff37", "\u24cc", "workspace", "WORKSPACE"]
# (separator after the flag, invisible character inside the flag)
_SEPARATORS = [(" ", ""), ("\t", ""), ("\u00a0", ""), ("\u3000", ""), (" ", "\u200b")]
_POSITIONS = {
    "same line": "terrapod {verb} {x}",
    "next line": "terrapod {verb}\n{x}",
    "after a blank line": "terrapod {verb}\n\n{x}",
    "in a fence after the command": "terrapod {verb}\n```\n{x}\n```",
}


def _is_the_valid_ascii_form(position, opener, closer, dash, w, sep, zw):
    """`-W prod` itself on the command line, behind a list marker at most."""
    return (
        position == "same line"
        and dash == "-"
        and w == "W"
        and sep in (" ", "\t")
        and not zw
        and not closer
        and opener in ("", "> ", "* ", "+ ", "- ", "1. ", "# ")
    )


def test_no_variant_widens_the_command():
    dashes = sorted(set(DASHES) | set(WEAK_DASHES))
    checked = refused = scoped = 0
    widened = []
    for (position, template), (opener, closer), dash, w, (sep, zw), verb in itertools.product(
        _POSITIONS.items(), _WRAPPERS, dashes, _W_FORMS, _SEPARATORS, _VERBS
    ):
        x = f"{opener}{dash}{zw}{w}{sep}prod{closer}"
        c = parse(template.format(verb=verb, x=x))
        checked += 1
        if _is_the_valid_ascii_form(position, opener, closer, dash, w, sep, zw):
            assert (c.workspace, c.usage_error) == ("prod", None), x
            scoped += 1
        elif c.usage_error and c.workspace is None:
            refused += 1
        else:
            widened.append((position, ascii(x), verb))
    assert not widened, widened[:20]
    assert checked == refused + scoped
    # Equality, so a shrinking dash set or wrapper list fails here too.
    expected = len(_POSITIONS) * len(_WRAPPERS) * len(dashes) * 6 * 5 * 3
    assert checked == expected


# Everyday text that must never be refused, on the command line or below it.
_PROSE = [
    "pre-prod",
    "now\u2014thanks",
    "reviewed \u2014 ok",
    "- fine",
    "-- thanks",
    "-5%",
    ":-)",
    ";-p just kidding",
    "2026-12-01",
    "\u2014 workspace looks fine",
    "- workspace changes ok",
    "LGTM, ship it \U0001f680",
    "Re-ran the plan after the 2026-12-01 freeze.",
    "This is a follow-up to #123 \u2014 see the thread.",
    "Approved by the on-call team (see runbook).",
    "Looks good :-) thanks",
    "Deploying to pre-prod first, then prod.",
    "Please double-check the IAM policy diff.",
    "Cost is ~5% lower \u2014 nice.",
    "Ticket: https://example.com/browse/OPS-1234",
    "Docs: https://github.com/org/repo/blob/main/docs/vcs-workflows.md#pr-comment-vocabulary",
    "Merge window is 09:00\u201317:00 UTC.",
    "The read-only replica is unaffected.",
    "e.g. a one-off run; no state changes",
    "Rolled back the hot-fix \u2014 will retry tomorrow.",
    "x86-64 and arm64 images both built.",
    "Waiting on the change-advisory board.",
    "UTF-8 everywhere \u2705",
    "Score: 10-2 in favour.",
    "Off-by-one fixed in the module.",
    "Using the well-known OIDC endpoint.",
    "Cc the co-owners, please.",
    "It's a no-op for state.",
    "50-50 whether this needs a replan.",
    "Agree \u2014 merging after apply.",
    "Plan shows 3 to add, 0 to change, 0 to destroy.",
    "Moving workspace-level variables to a set.",
    "See the e-mail from security re: TLS.",
    "Will re-plan once CI is green \U0001f44d",
    "Ok -- one more look then apply",
    "-> moved to the next sprint",
    "<-- this line",
    "\u30b3\u30fc\u30d2\u30fc\u3092\u98f2\u307f\u307e\u3059",
    "\u4e00\u4e2a\u5de5\u4f5c\u533a",
    "\uc73c\ubbc0\ub85c \u3161 \uc88b\uc544\uc694",
    "https://gitlab.com/g/p/-/merge_requests/1",
    "https://x/-flag",
    "see https://example.com/a-b/-c/d?x=-y",
    "\u2014 W.",
]

# Lines below the command that read as signatures or ordinary markdown.
_PROSE_BELOW = [
    "\u2014Alex",
    "-- \nAlex",
    "\u2014 Will",
    "\u2014Will",
    "\u2014Wendy",
    "- item one",
    "-  looks good",
    "> quoted reply",
    "1. first step",
    "* bullet - with a dash",
]


@pytest.mark.parametrize("verb", _VERBS)
def test_the_prose_corpus_is_never_refused(verb):
    refused = []
    for text in _PROSE:
        for body in (f"terrapod {verb} {text}", f"terrapod {verb}\n{text}"):
            c = parse(body)
            if c.usage_error is not None:
                refused.append((ascii(body), c.usage_error))
    for text in _PROSE_BELOW:
        c = parse(f"terrapod {verb}\n{text}")
        if c.usage_error is not None:
            refused.append((ascii(text), c.usage_error))
    assert not refused, refused


# The review's widening inputs, each now refused.
_NOW_REFUSED = [
    " \u207bW prod",
    " \u208bW prod",
    " \u23afW prod",
    " \u2500W prod",
    " \u2501W prod",
    " \u00afW prod",
    " \u02c9W prod",
    " \u4e00W prod",
    " \u3161W prod",
    " \u1428W prod",
    " \u2574W prod",
    " \u203eW prod",
    " -\u24cc prod",
    " -\U0001f146 prod",
    " -\U0001f166 prod",
    " -\u20ddW prod",
    " -\u0903W prod",
    " -\u2800W prod",
    " \u3164-W prod",
    " -\u115fW prod",
    " - W:prod",
    " - \uff37 prod",
    " - WORKSPACE prod",
    " \u2014 workspace=prod",
    " please-W prod",
    " now\u2014W prod",
    " ok\u200b-W prod",
    " /-W prod",
    "\n-Wprod",
    "\n-wprod",
    "\n-W_prod",
    "\n-\uff37 prod",
    "\n-W\u200bprod",
    "\n> -W prod",
    "\n* -W prod",
    "\n- -W prod",
    "\n1. -W prod",
    "\n`-W prod`",
    "\n**-W prod**",
    "\n(-W prod)",
    '\n"-W prod"',
    "\n--ws prod",
    "\n~~~\n-W prod\n~~~",
    "\n```\n-W prod\n```",
    "\nthanks\n\n-W prod",
    "\nthanks, ship it\nps: I ran it with -W prod",
]


@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize("tail", _NOW_REFUSED)
def test_a_review_widening_input_is_refused(verb, tail):
    c = parse(f"terrapod {verb}{tail}")
    assert c is not None and c.verb == verb
    assert c.usage_error, ascii(tail)
    assert c.workspace is None


# No dash at all: read as prose, so the command runs on every workspace (documented).
_NO_DASH = [" workspace=prod", " W=prod", " /W prod", " prod", " \u2014 workspace prod"]


@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize("tail", _NO_DASH)
def test_the_documented_unrecognised_family_is_prose(verb, tail):
    c = parse(f"terrapod {verb}{tail}")
    assert (c.workspace, c.usage_error) == (None, None)


class TestTheCanonicalForm:
    @pytest.mark.parametrize(
        ("raw", "canonical"),
        [
            ("\uff37\u24cc\U0001f166", "WWW"),
            ("-\u200b\u00adW", "-\u2010W"),
            ("\u2014\u2013\u2212\u00af\u207b", "\u2010" * 5),
            ("\uff0d\ufe63-", "---"),
            ("a\u00a0b\u3000c\u2028d\u2800e", "a b c d e"),
            ("e\u0301\u20dd\u0903x", "ex"),
            ("\u3164\u115f\u1160\uffa0x", "x"),
            ("\u3161\u4e00\u2f00", "\u4e00\u4e00\u4e00"),
        ],
    )
    def test_it_folds_look_alikes(self, raw, canonical):
        assert _canonical(raw) == canonical

    def test_the_strict_reader_never_accepts_a_canonical_only_scope(self):
        for tail in ("-\uff37 prod", "-W\u00a0prod", "-W\u200b prod", "\uff0dW prod"):
            assert parse(f"terrapod apply {tail}").workspace is None, ascii(tail)


class TestTheNamedToken:
    @pytest.mark.parametrize(
        ("text", "token"),
        [
            ("please-W prod", "please-W"),
            ("ok \u2014 W prod", "\u2014 W"),
            ("x\n> -W prod", "-W"),
            ("x\n-\u200bWprod", "-Wprod"),
            ("-\uff37 prod", "-\uff37"),
        ],
    )
    def test_it_is_the_raw_token_without_invisible_characters(self, text, token):
        assert find_stray_flag(text) == token


def test_the_usage_reply_collapses_every_line_separator():
    body = disp._usage_error_body("-W\u2028x\u2029y\x85z\x0bq\u3000r")
    assert "`-W x y z q r`" in body
    for ch in "\u2028\u2029\x85\x0b\u3000":
        assert ch not in body
