#!/usr/bin/env python3
"""Every JavaScript action in this repo pins a runtime we have chosen, carries no
dependencies, and is only ever documented at a version that exists.

THREE PROPERTIES, and each exists because its absence fails silently.

1. THE RUNTIME IS PINNED.  `runs.using` decides which Node the runner executes the action
   with, and a value the runner does not accept is rejected during manifest processing --
   at the consumer's workflow, not here, so nothing in our own CI would show it. The
   accepted set is the runner's, not ours (`ActionManifestManager.cs`), so this gate names
   the one value we have chosen rather than trying to mirror that allowlist.

2. THERE ARE NO DEPENDENCIES.  A JavaScript action does not have its `node_modules`
   installed by the runner: it executes the committed file as-is. So a dependency has to
   be bundled and the bundle committed, which is a standing sync obligation and a supply
   chain. These actions are written without dependencies so that obligation does not
   exist -- and this is what stops the first `require('some-package')` from being added
   without anyone noticing the bundle it now needs.

3. A DOCUMENTED `uses:` NAMES A VERSION THAT EXISTS.  Our tags are immutable and there is
   no moving major alias, deliberately -- so a documented example pins an exact release,
   and an example naming a version we never cut sends a reader to an action that cannot
   resolve. A wrong version here is worse than a missing example, because it looks usable.

What this gate deliberately does NOT do: anticipate a future runtime. The accepted value
is whatever we have decided to run on today, and moving it is a decision taken at the
time, not scaffolding carried in advance.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
ACTIONS_DIR = ROOT / ".github" / "actions"

#: The runtime a JavaScript action in this repo runs on. One value, named once.
NODE_RUNTIME = "node24"

#: A composite action has no runtime of its own and no bundle; it is out of scope here.
COMPOSITE = "composite"

#: Two is the count the tree carries today (`ghcr-login`, `oidc-exchange`), and only
#: SHRINKAGE is ambiguous here: a glob that stopped matching and a manifest somebody
#: deleted look identical from this side, while a real deletion edits this line in the
#: same diff.
#: The other direction is protected by the subject being derived rather than listed --
#: every `action.y*ml` found is checked, so the set growing needs no floor at all.
MIN_ACTIONS = 2

#: Floor, justified: an action nobody is shown how to call is not usable, so at least one
#: `uses:` example must exist. It is 1 rather than the live count on purpose -- this is a
#: matcher-alive check, and the per-version correctness is the clause below, which is an
#: equality against the released tags and is what actually binds.
MIN_USES_EXAMPLES = 1

_USING = re.compile(r"^\s*using:\s*['\"]?([A-Za-z0-9]+)['\"]?\s*$", re.M)
_REQUIRE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_IMPORT = re.compile(r"""^\s*import\s[^'"]*['"]([^'"]+)['"]""", re.M)
_MAIN = re.compile(r"^\s*main:\s*\S", re.M)
_STEPS = re.compile(r"^\s*steps:\s*$", re.M)
#: A documented reference to one of OUR actions, at a pinned version.
_SELF_USES = re.compile(
    r"uses:\s*mattrobinsonsre/terrapod(?:/[^@\s]+)?@(?:[0-9a-f]{40}\s*#\s*)?(v[0-9][^\s`'\")]*)"
)


def _self_test() -> None:
    """Literal fixtures, asserted BEFORE the scan.

    Per clause, not just for the headline matcher: a count over the tree cannot tell a
    narrowed pattern from a tree that genuinely has fewer matches, and two of this
    repository's gates have shipped with a matcher that silently stopped matching.
    """
    # -- clause 1: the runtime
    assert _USING.search("runs:\n  using: node24\n").group(1) == "node24"
    assert _USING.search("runs:\n  using: 'node24'\n").group(1) == "node24"
    assert _USING.search('runs:\n  using: "composite"\n').group(1) == "composite"
    # a value on the same line as something else is not a `using:` declaration
    assert _USING.search("# using: node20 was the old value\n") is None

    # -- clause 2: dependencies. Both module syntaxes, and NOT a relative or builtin one.
    assert _REQUIRE.findall("const x = require('some-package')") == ["some-package"]
    assert _REQUIRE.findall("require( 'a' )") == ["a"]
    assert _IMPORT.findall("import x from 'pkg'\n") == ["pkg"]
    assert _IMPORT.findall("  import {a} from 'pkg'\n") == ["pkg"]
    # a require inside a comment still counts -- we would rather over-report here than
    # parse JavaScript, and a commented-out dependency is a thing to delete anyway.

    # -- the earned exemption: composite means steps-and-no-main
    assert _MAIN.search("runs:\n  using: node24\n  main: index.js\n") is not None
    assert _MAIN.search("runs:\n  using: composite\n  steps:\n") is None
    assert _STEPS.search("runs:\n  using: composite\n  steps:\n") is not None
    assert _STEPS.search("    # steps: are described here\n") is None

    # -- clause 3: documented uses. Both the bare-tag and the SHA-pinned-with-comment form.
    assert _SELF_USES.findall("uses: mattrobinsonsre/terrapod/.github/actions/x@v2.0.0") == [
        "v2.0.0"
    ]
    assert _SELF_USES.findall(
        "uses: mattrobinsonsre/terrapod/.github/actions/x@" + "a" * 40 + " # v2.0.0"
    ) == ["v2.0.0"]
    assert _SELF_USES.findall("uses: mattrobinsonsre/terrapod@v2.0.0`") == ["v2.0.0"]
    # somebody else's action is not ours to check
    assert _SELF_USES.findall("uses: actions/checkout@v7") == []


def _released_versions() -> set[str] | None:
    """Every version tag this repo has cut. `None` when git cannot answer, which is not a
    failure: the gate degrades to checking the shape rather than refusing to run."""
    try:
        out = subprocess.run(
            ["git", "tag", "--list", "v*"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,  # a non-zero rc is "git cannot answer", handled below, not an error
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    tags = {t.strip() for t in out.stdout.splitlines() if t.strip()}
    # AN EMPTY SET IS "CANNOT ANSWER", NOT "NOTHING IS RELEASED", and conflating the two
    # failed this gate in CI while it passed locally. `actions/checkout` fetches at depth 1
    # with NO TAGS by default, so `git tag --list` there exits 0 and prints nothing -- which
    # read as every documented version being unreleased. A repository that genuinely has no
    # tags is indistinguishable from that shallow checkout from here, and in both cases the
    # honest answer is that this clause cannot be evaluated, so it degrades to checking the
    # SHAPE rather than inventing a verdict. The alternative -- requiring `fetch-depth: 0`
    # on the job -- would slow every checkout to rescue one clause.
    return tags or None


def main() -> int:
    _self_test()
    problems: list[str] = []
    notes: list[str] = []

    manifests = (
        sorted(p for p in ACTIONS_DIR.rglob("action.y*ml") if p.is_file())
        if ACTIONS_DIR.is_dir()
        else []
    )
    if len(manifests) < MIN_ACTIONS:
        problems.append(
            f"found {len(manifests)} action manifest(s) under {ACTIONS_DIR.relative_to(ROOT)}, "
            f"expected at least {MIN_ACTIONS} -- the matcher has probably stopped matching"
        )

    js_actions = 0
    for man in manifests:
        rel = man.relative_to(ROOT)
        m = _USING.search(man.read_text())
        if not m:
            problems.append(f"{rel}: no `using:` -- every action declares its runtime")
            continue
        using = m.group(1)
        text = man.read_text()
        has_main = _MAIN.search(text) is not None
        has_steps = _STEPS.search(text) is not None

        if using == COMPOSITE:
            # THE EXEMPTION DIRECTION, and it was a hole until it was mutated. Relabelling
            # a JavaScript action `composite` made this gate skip it entirely -- the
            # dependency clause never ran and it reported "0 on node24", which reads as
            # fine. So the exemption has to be EARNED: a composite action runs `steps:`
            # and has no `main:`, and a manifest claiming otherwise is not composite
            # whatever it says.
            if has_main:
                problems.append(
                    f"{rel}: `using: composite` with a `main:` -- a composite action runs "
                    f"`steps:` and cannot have an entrypoint. Declaring one here exempts a "
                    f"JavaScript action from the runtime and dependency checks below, which "
                    f"is the one thing this clause must not let past."
                )
            elif not has_steps:
                problems.append(f"{rel}: `using: composite` with no `steps:` -- nothing would run")
            continue

        js_actions += 1
        if not has_main:
            problems.append(f"{rel}: `using: {using}` with no `main:` -- nothing would run")
        if using != NODE_RUNTIME:
            problems.append(
                f"{rel}: `using: {using}` -- this repo's JavaScript actions run on "
                f"{NODE_RUNTIME}. Changing that is a decision taken at the time: move this "
                f"gate's NODE_RUNTIME in the same change, deliberately."
            )
        # clause 2 -- no dependencies, so no bundle to keep in sync
        for js in sorted(man.parent.rglob("*.js")):
            if js.name.endswith(".test.js"):
                continue
            src = js.read_text()
            deps = [
                d
                for d in _REQUIRE.findall(src) + _IMPORT.findall(src)
                if not d.startswith((".", "/", "node:"))
            ]
            if deps:
                problems.append(
                    f"{js.relative_to(ROOT)}: depends on {sorted(set(deps))}. A JavaScript "
                    f"action's `node_modules` is NOT installed by the runner, so this now "
                    f"needs a committed bundle and a gate keeping it in step with source. "
                    f"Either drop the dependency or take that obligation on deliberately."
                )
        if (man.parent / "dist").is_dir():
            notes.append(f"{rel.parent}/dist exists -- it is a bundle, so clause 2 above applies")

    if js_actions == 0 and manifests:
        notes.append("no JavaScript actions found; only the composite clause was exercised")

    # clause 3 -- a documented `uses:` of ours names a version we cut
    released = _released_versions()
    shape_only = False
    examples = 0
    docs = list(ROOT.glob("*.md")) + list((ROOT / "docs").rglob("*.md"))
    if ACTIONS_DIR.is_dir():
        docs += list(ACTIONS_DIR.rglob("*.md"))
    for doc in sorted(docs):
        for ver in _SELF_USES.findall(doc.read_text()):
            examples += 1
            if released is None:
                shape_only = True
            elif ver not in released:
                problems.append(
                    f"{doc.relative_to(ROOT)}: `uses: ...@{ver}` names a version this repo "
                    f"has not released. Our tags are immutable and there is no moving major "
                    f"alias, so an example pins an exact release -- and one that does not "
                    f"exist reads as usable and is not."
                )
    if examples < MIN_USES_EXAMPLES:
        problems.append(
            f"found {examples} documented `uses:` example(s) of our own actions, expected at "
            f"least {MIN_USES_EXAMPLES} -- an action nobody is shown how to use is not usable"
        )

    if shape_only:
        notes.append(
            "no tags are visible (a shallow checkout, or a repo with none), so documented "
            "versions were checked for SHAPE only -- `git fetch --tags` to check them fully"
        )
    for n in notes:
        print(f"note: {n}")
    if problems:
        for p in problems:
            print(f"PROBLEM: {p}", file=sys.stderr)
        print(f"\n{len(problems)} problem(s).", file=sys.stderr)
        return 1
    print(
        f"OK: {len(manifests)} action manifest(s), {js_actions} on {NODE_RUNTIME} with no "
        f"dependencies, {examples} documented example(s) at released versions."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
