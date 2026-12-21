"""An API token's roles are resolved in one place, not four.

`get_current_user`, the SSE authenticator, the package-cache authenticator and
the OCI authenticator each reconstructed the same thing from a token row -- the
bound address, the provider, the subject, and `[]` when there is no address.
Four copies of one rule is how the copies come to disagree, and #2911 was that
happening one layer down: two resolvers reading different sources, with a whole
class of grant reaching only one of them.

So the rule has one producer, `resolve_api_token_roles`, and this asserts it
stays that way. Both halves matter:

- **Nothing else derives a principal from a token row.** A fifth path written by
  copying a fourth is the shape that returns.
- **The producer still has every caller.** A path that stops going through it
  has gone back to its own copy, which is the same defect arriving by removal
  rather than by addition.
"""

from __future__ import annotations

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[2] / "terrapod"
PRODUCER = "resolve_api_token_roles"
RESOLVER = "_resolve_user_roles"

#: Equality, not a floor. A floor cannot see a fifth copy being ADDED, which is
#: the direction that reintroduces the defect; and it cannot see a path dropping
#: out, which is the direction that does it by removal. Both are deliberate acts
#: and both should land here first.
EXPECTED_CALLERS = 4


def _modules() -> list[pathlib.Path]:
    files = [p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts]
    # A lower bound is what is meant here, and the other direction needs no
    # guarding: this is a backstop against the WALK breaking, not a statement
    # about the tree. The gate's own assertions are equalities over whatever the
    # walk finds -- every offending call site, and exactly four callers -- so a
    # module being added is simply scanned, and the only failure a count can
    # catch is the walk returning almost nothing.
    assert len(files) >= 100, (
        f"only {len(files)} modules under {SRC} -- this walk has stopped matching, "
        "so the gate is scanning almost nothing"
    )
    return files


def _enclosing(tree: ast.AST, node: ast.AST) -> str | None:
    """The name of the function a node sits inside, if any."""
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef):
            if any(n is node for n in ast.walk(fn)):
                return fn.name
    return None


def test_nothing_but_the_producer_derives_a_principal_from_a_token_row():
    offenders: list[str] = []
    for path in _modules():
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id != RESOLVER:
                continue
            # Does this call feed the resolver a token row's own fields?
            args = ast.dump(node)
            if "api_token" not in args:
                continue
            if _enclosing(tree, node) != PRODUCER:
                offenders.append(f"{path.relative_to(SRC.parent)}:{node.lineno}")

    assert not offenders, (
        f"{RESOLVER} is called with an api_token's fields outside {PRODUCER}:\n  "
        + "\n  ".join(offenders)
        + f"\n\nThat is a second copy of the rule. Call {PRODUCER} instead -- it "
        "carries the no-provider warning too, which three of the original four "
        "paths did not."
    )


def test_the_producer_still_has_every_caller():
    callers: list[str] = []
    for path in _modules():
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == PRODUCER:
                    callers.append(f"{path.relative_to(SRC.parent)}:{node.lineno}")

    assert len(callers) == EXPECTED_CALLERS, (
        f"{PRODUCER} has {len(callers)} caller(s), expected {EXPECTED_CALLERS}:\n  "
        + "\n  ".join(sorted(callers))
        + "\n\nIf you ADDED an authenticating path, good -- it is going through the "
        "one producer. Raise the count.\nIf one DROPPED OUT, check it has not gone "
        "back to reconstructing the principal itself."
    )
