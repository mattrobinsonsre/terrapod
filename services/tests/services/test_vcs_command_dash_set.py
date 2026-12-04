"""`vcs_command_parser.DASHES` is pinned as a literal; this is its derivation.

The parser refuses a flag-shaped token whose dash is a look-alike (#2733), so the
set of characters it reads as a dash decides what it refuses. Deriving that set at
import cost ~100 ms -- 1.1M `unicodedata.category(chr(c))` calls over every code
point, to produce 49 characters that cannot change within a release -- paid in
whichever API process first handled a pull-request comment (#2744).

So the literal is pinned in the parser and the derivation lives here, where it is
free to be slow and runs once. That is not merely cheaper: it moves the failure
into the open. A future CPython whose Unicode data adds a category Pd character
would otherwise change what the parser refuses with nothing to say so, which is
the silent half of the class this file guards. Here it fails and names the
character.

This file is the single home for that assertion. It was previously made twice,
and in neither place as an equality: `test_vcs_command_stray_flag.py` spot-checked
ten of the extras and `test_vcs_command_flag_refusal.py` asserted `pd <= DASHES`
plus nine members, which together bound the set from each side without ever
pinning it.
"""

from __future__ import annotations

import sys
import unicodedata

from terrapod.services.vcs_command_parser import _EXTRA_DASHES, _PD_DASHES, DASHES

#: Unicode category Pd, derived the way the parser used to at import.
_PD = frozenset(chr(c) for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Pd")

#: What the parser's literal must be, exactly.
_DERIVED = "".join(sorted(_PD | set(_EXTRA_DASHES)))

#: Pinned so a change in EITHER direction fails with a number rather than a set
#: difference. 27 are category Pd, 22 more come from `_EXTRA_DASHES`, and three
#: of the extras are themselves Pd, which is why 27 + 25 is not 52 here.
_EXPECTED_COUNT = 49


def test_the_pinned_pd_literal_is_exactly_category_pd():
    """The assertion below compares UNIONS, so it cannot see a category Pd
    character missing from `_PD_DASHES` when `_EXTRA_DASHES` happens to carry it
    too -- and three characters are in both (U+FE58, U+FE63, U+FF0D), so that is
    not a hypothetical shape. Pin the pinned literal directly: this is the
    assertion a future CPython adding a Pd character has to fail.
    """
    assert set(_PD_DASHES) == _PD, {
        "pinned only": sorted(hex(ord(c)) for c in set(_PD_DASHES) - _PD),
        "category Pd only": sorted(hex(ord(c)) for c in _PD - set(_PD_DASHES)),
    }


def test_the_literal_equals_the_derivation():
    """The whole point of the file. A mismatch names the characters."""
    assert DASHES == _DERIVED, {
        "in the literal only": sorted(hex(ord(c)) for c in set(DASHES) - set(_DERIVED)),
        "in the derivation only": sorted(hex(ord(c)) for c in set(_DERIVED) - set(DASHES)),
    }


def test_the_count_is_pinned():
    assert len(DASHES) == _EXPECTED_COUNT


def test_every_member_is_one_character():
    """Catches a mis-escaped astral character in the literal.

    `\\u` takes exactly four hex digits, so `\\u10d6e` is U+10D6 followed by a
    literal `e` rather than U+10D6E -- which silently puts `e` in the dash set and
    makes the parser refuse any token containing one. The two astral members need
    `\\U00010d6e` / `\\U00010ead`.
    """
    for ch in DASHES:
        assert len(ch) == 1, repr(ch)
    assert "e" not in DASHES


def test_every_member_is_a_dash():
    """A member that is neither Pd nor a declared extra is a typo in the literal."""
    for ch in DASHES:
        assert unicodedata.category(ch) == "Pd" or ch in _EXTRA_DASHES, hex(ord(ch))


def test_it_holds_the_named_look_alikes():
    """The members both retired classes spot-checked, kept so a failure reads.

    The equality above subsumes these; it reports a set difference, where these
    name the character an operator would have typed.
    """
    for ch in (
        "-",  # ASCII hyphen-minus
        "‐",  # hyphen
        "–",  # en dash
        "—",  # em dash -- the substitution that caused #2733
        "―",  # horizontal bar
        "­",  # soft hyphen
        "˗",  # modifier letter minus sign
        "⁃",  # hyphen bullet
        "−",  # minus sign
        "➖",  # heavy minus sign
        "ー",  # katakana-hiragana prolonged sound mark
        "﹘",  # small em dash
        "﹣",  # small hyphen-minus
        "－",  # fullwidth hyphen-minus
        "ｰ",  # halfwidth katakana prolonged sound mark
    ):
        assert ch in DASHES, hex(ord(ch))


def test_every_declared_extra_reaches_the_set():
    """`_EXTRA_DASHES` is the parser's own declaration of what Pd misses."""
    assert set(_EXTRA_DASHES) <= set(DASHES)
