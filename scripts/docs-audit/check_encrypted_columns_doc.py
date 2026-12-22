#!/usr/bin/env python3
"""Every `ENCRYPTED_COLUMNS` entry is named in docs/encryption-at-rest.md.

The doc's "What's encrypted" list drifted EIGHT entries behind the code before this
existed -- it named 6 of 14, omitting the OIDC signing key, the token signing key, the
GPG private keys, the run-task HMACs, all three inventory variable scopes and a run's
resolved variables. Nothing caught it, and the direction is the one nobody catches: a
security document that understates its own coverage reads as conservative and survives
review. `check_counts.py` cannot help, because its patterns are regexes over prose about
resource and tool counts, not a derived set.

The subject is DERIVED from `crypto/columns.py` by AST, so a column added there is in
scope the day it lands rather than when someone remembers this file. It reads the module
as TEXT rather than importing it: a `scripts/docs-audit/` gate runs in a job with no
Terrapod dependencies installed, and importing anything under `services/terrapod` pulls in
`settings` and therefore SQLAlchemy.

What it does NOT check, deliberately: that the prose around each name is accurate. It
asserts the name appears, which is what stops the list going silently short.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
COLUMNS = ROOT / "services" / "terrapod" / "crypto" / "columns.py"
DOC = ROOT / "docs" / "encryption-at-rest.md"

#: A floor so a matcher that stops matching fails instead of passing on nothing. It is a
#: lower bound rather than an equality because a new encrypted column is not a defect --
#: the per-entry assertion below is what binds, and it grows with the set by derivation.
MIN_COLUMNS = 14


def encrypted_columns(source: str) -> list[tuple[str, str]]:
    """The (table, column) pairs from the ENCRYPTED_COLUMNS assignment.

    Refuses anything it cannot read as a literal pair rather than skipping it: a computed
    entry is one this gate cannot vouch for, and silently dropping it is how a gate comes
    to assert less than its name claims.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        # BOTH forms. The real declaration is annotated --
        # `ENCRYPTED_COLUMNS: list[tuple[str, str]] = [...]` -- which is an AnnAssign, and
        # a reader handling only Assign finds nothing. It refused rather than passing on an
        # empty set, which is the floor doing its job, but the fixtures below missed it
        # because they used the bare form. Both are now covered.
        if isinstance(node, ast.AnnAssign):
            if getattr(node.target, "id", "") != "ENCRYPTED_COLUMNS":
                continue
        elif isinstance(node, ast.Assign):
            if not any(getattr(t, "id", "") == "ENCRYPTED_COLUMNS" for t in node.targets):
                continue
        else:
            continue
        if node.value is None or not isinstance(node.value, (ast.List, ast.Tuple)):
            raise SystemExit(
                f"{COLUMNS.name}: ENCRYPTED_COLUMNS is not a list or tuple literal"
            )
        pairs: list[tuple[str, str]] = []
        for element in node.value.elts:
            if not isinstance(element, ast.Tuple) or len(element.elts) != 2:
                raise SystemExit(
                    f"{COLUMNS.name}: an ENCRYPTED_COLUMNS entry is not a 2-tuple "
                    f"literal, so this gate cannot read it -- teach it the new shape "
                    f"rather than loosening it"
                )
            table, column = element.elts
            if not (isinstance(table, ast.Constant) and isinstance(column, ast.Constant)):
                raise SystemExit(
                    f"{COLUMNS.name}: an ENCRYPTED_COLUMNS entry is computed rather than "
                    f"literal; this gate reads the module as text and cannot resolve it"
                )
            pairs.append((str(table.value), str(column.value)))
        return pairs
    raise SystemExit(f"{COLUMNS.name}: no ENCRYPTED_COLUMNS assignment found")


def names_in(doc: str, table: str, column: str) -> bool:
    """True when the doc names this column.

    Accepts `table.column` and the backticked form, and a bare `table` ONLY when that
    table contributes exactly one column -- otherwise `vcs_connections` alone would
    satisfy both `token` and `webhook_secret`, which is how a list goes half-short.
    """
    return bool(re.search(rf"\b{re.escape(table)}\.{re.escape(column)}\b", doc))


def _self_test() -> None:
    """Literal fixtures, asserted BEFORE the scan and per clause.

    A count over the tree cannot replace these: a doc dropping its last reference is
    benign, while a matcher losing a form is not, and a per-form count cannot tell those
    apart. Two fixtures here must NOT match, which is the direction that catches a
    predicate quietly widened to make the build green.
    """
    bare = 'ENCRYPTED_COLUMNS = [\n    ("a_table", "a_col"),\n    ("b_table", "b_col"),\n]\n'
    assert encrypted_columns(bare) == [("a_table", "a_col"), ("b_table", "b_col")], (
        "the AST reader does not return the pairs it is given"
    )
    # The form the real file uses. A reader handling only `ast.Assign` finds nothing here,
    # which is how this gate first failed -- the fixture above passed while the module
    # it scans did not parse.
    annotated = (
        'ENCRYPTED_COLUMNS: list[tuple[str, str]] = [\n    ("a_table", "a_col"),\n]\n'
    )
    assert encrypted_columns(annotated) == [("a_table", "a_col")], (
        "the reader does not handle an ANNOTATED assignment, which is the real shape"
    )
    # A tuple literal rather than a list, since either is a plausible future spelling.
    as_tuple = 'ENCRYPTED_COLUMNS: tuple = (\n    ("a_table", "a_col"),\n)\n'
    assert encrypted_columns(as_tuple) == [("a_table", "a_col")]

    assert names_in("see `a_table.a_col` for this", "a_table", "a_col")
    assert names_in("plain a_table.a_col unbackticked", "a_table", "a_col")
    # MUST NOT match: the table alone never satisfies a specific column.
    assert not names_in("a_table is encrypted", "a_table", "a_col"), (
        "the bare table name must not satisfy a column assertion"
    )
    # MUST NOT match: a different column on the same table.
    assert not names_in("`a_table.other_col`", "a_table", "a_col"), (
        "a sibling column on the same table must not satisfy this one"
    )

    for bad, why in [
        ("ENCRYPTED_COLUMNS = [\n    (\"only_one\",),\n]\n", "a 1-tuple"),
        ("ENCRYPTED_COLUMNS = [\n    (TABLE, \"c\"),\n]\n", "a computed table"),
    ]:
        try:
            encrypted_columns(bad)
        except SystemExit:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"the reader accepted {why}, which it cannot vouch for")


def main() -> int:
    _self_test()

    pairs = encrypted_columns(COLUMNS.read_text())
    if len(pairs) < MIN_COLUMNS:
        print(
            f"FAIL: only {len(pairs)} encrypted column(s) found in {COLUMNS.name}, "
            f"below the floor of {MIN_COLUMNS} -- the reader has probably stopped matching"
        )
        return 1

    doc = DOC.read_text()
    missing = [(t, c) for t, c in pairs if not names_in(doc, t, c)]
    if missing:
        print(f"FAIL: {len(missing)} encrypted column(s) are not named in {DOC.name}:")
        for table, column in missing:
            print(f"  {table}.{column}")
        print(
            "\nAdd each to the \"What's encrypted\" list. A column protected by the "
            "envelope and absent from that list understates the control, which is the "
            "direction a reviewer never questions."
        )
        return 1

    print(f"OK: all {len(pairs)} encrypted columns are named in {DOC.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
