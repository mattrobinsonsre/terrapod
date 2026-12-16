#!/usr/bin/env python3
"""The SDK's MinimumAPIVersion and the prose that states it must agree.

`go-terrapod`'s `MinimumAPIVersion` gates three consumers, and
`terrapod-migrate`'s gate REFUSES rather than warning -- so a floor that drifts
from what the documentation promises is acted on by an operator who read the
page. It drifted once already: the constant and
`docs/versioning-and-support.md` both said 1.7.0 on the stated grounds that
"Terrapod began mounting /api/v1 in v1.7.0", and no 1.x release serves that
prefix at all (#2819). The wrong value was in two places and agreed with
itself, which is why nobody looked.

What is mechanically checkable is the agreement, so that is what this gates:
the constant, and the version the page names as the floor. It cannot check that
the floor is RIGHT -- that needs reading the release branches, which a docs gate
has no business doing -- so the docstring says so rather than implying more
reach than it has.

Stdlib only, and the Go source is read as TEXT: importing anything from
services/ pulls in SQLAlchemy, which this job does not install.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "go-terrapod" / "version.go"
DOC = ROOT / "docs" / "versioning-and-support.md"

#: Every OTHER way the docs state the floor in prose.
#:
#: This gate read `versioning-and-support.md` alone, and the floor is stated in
#: more than one page: `deprecations.md` said "their minimum Terrapod is 1.7.0"
#: for two hours after #2819 corrected the constant and the other page, because
#: nothing was looking there. That is the gate's own subject being narrower than
#: its name -- so the subject is now DERIVED from a phrase rather than a path
#: list, and a third page using the same wording is covered the day it is written.
_PROSE_FLOOR = re.compile(r"minimum Terrapod is ([0-9]+\.[0-9]+\.[0-9]+)")

#: The constant's declaration. Anchored on `const` so a mention of the name in
#: a comment cannot be mistaken for the value.
_CONST = re.compile(r'^const\s+MinimumAPIVersion\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', re.M)

#: The page's own statement of the floor. The phrase is load-bearing prose, so
#: a rewording that drops it fails here rather than going unchecked.
_DOC_FLOOR = re.compile(
    r"FLOOR,\s+independent\s+of\s+the\s+pair:\s+Terrapod\s+([0-9]+\.[0-9]+\.[0-9]+)"
)


def _floor_from_source(text: str) -> str:
    m = _CONST.search(text)
    if m is None:
        raise SystemExit(
            'FAIL — no `const MinimumAPIVersion = "x.y.z"` in go-terrapod/version.go. '
            "If it moved or became computed, teach this gate the new shape; do NOT "
            "loosen the pattern, or the gate stops reading the value it exists to check."
        )
    return m.group(1)


def _floor_from_doc(text: str) -> str:
    m = _DOC_FLOOR.search(text)
    if m is None:
        raise SystemExit(
            "FAIL — docs/versioning-and-support.md no longer states the floor as "
            '"FLOOR, independent of the pair: Terrapod x.y.z". That sentence is what '
            "ties the page to the SDK constant; restore it or teach this gate the new "
            "wording."
        )
    return m.group(1)


def _self_test() -> None:
    """Literal fixtures, asserted BEFORE the scan.

    A count over the tree cannot distinguish "the prose changed" from "the
    matcher stopped matching", and the second is the failure that matters --
    so each clause is pinned against text written here.
    """
    assert _floor_from_source('const MinimumAPIVersion = "2.0.0"') == "2.0.0"
    assert (
        _floor_from_source(
            '// MinimumAPIVersion used to be "1.7.0"\nconst MinimumAPIVersion = "2.0.0"'
        )
        == "2.0.0"
    ), "a commented mention of an older value must not be read as the constant"
    assert (
        _floor_from_doc(
            "**These consumers also have a FLOOR, independent of the pair: Terrapod 2.0.0.**"
        )
        == "2.0.0"
    )
    assert (
        _floor_from_doc(
            "This paragraph used to put the floor at 1.7.0.\n"
            "**These consumers also have a FLOOR, independent of the pair: Terrapod 2.0.0.**"
        )
        == "2.0.0"
    ), "a corrective note naming the OLD value must not be read as the floor"
    assert _PROSE_FLOOR.findall("their minimum Terrapod is 2.0.0 — see") == ["2.0.0"]
    assert _PROSE_FLOOR.findall("the minimum Terrapod is 1.7.0.") == ["1.7.0"], (
        "the prose clause must still FIND a wrong value -- that is the case it exists for"
    )
    assert _PROSE_FLOOR.findall("minimum Terrapod is unknown") == []
    for bad in ("const MinimumAPIVersion = Floor", 'const Minimum = "2.0.0"'):
        assert _CONST.search(bad) is None, f"matcher is too loose: {bad!r}"


def main() -> int:
    _self_test()

    for p in (SOURCE, DOC):
        if not p.is_file():
            print(f"FAIL — {p.relative_to(ROOT)} is missing")
            return 1

    src = _floor_from_source(SOURCE.read_text())
    doc = _floor_from_doc(DOC.read_text())

    if src != doc:
        print(
            f"FAIL — the SDK floor and the documented floor disagree.\n"
            f"  go-terrapod/version.go         MinimumAPIVersion = {src}\n"
            f"  docs/versioning-and-support.md states the floor as {doc}\n"
            "One of the two is stale. The constant is what `VersionCheck` enforces and "
            "what `terrapod-migrate` REFUSES on, so an operator acting on the page is "
            "acting on the other one."
        )
        return 1

    # Every other prose statement of the floor, found by phrase rather than by a
    # path somebody has to remember to add.
    wrong: list[str] = []
    seen = 0
    for p in sorted((ROOT / "docs").glob("*.md")):
        for stated in _PROSE_FLOOR.findall(p.read_text()):
            seen += 1
            if stated != src:
                wrong.append(f"{p.relative_to(ROOT)} says {stated}")
    if wrong:
        print(
            "FAIL — a doc states a floor the SDK does not have:\n  "
            + "\n  ".join(wrong)
            + f"\nThe constant is {src}. `terrapod-migrate` REFUSES on it, so a "
            "reader acting on the page is acting on the wrong number."
        )
        return 1

    print(
        f"PASS — the SDK floor, docs/versioning-and-support.md and {seen} other "
        f"prose statement(s) all say {src}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
