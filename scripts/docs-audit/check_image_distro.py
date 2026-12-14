#!/usr/bin/env python3
"""Every SHIPPED image is built on one Linux distro family (#2790).

Terrapod publishes five images. Four were Debian and `terrapod-web` was Alpine,
so a single advisory split into "affects four of the five" and a reader had to
know which one was the odd one out -- a distinction that is invisible from the
release notes and easy to state wrongly. #2790 moved web onto the same Debian
trixie base, and this gate is what stops a sixth image, or a changed base,
reintroducing the split silently.

WHAT IT ACTUALLY CHECKS, because the honest scope matters: it reads the
package-manager and user-creation IDIOM out of each shipped Dockerfile, as a
proxy for the distro. It does NOT pull an image and read /etc/os-release -- a
docs-audit gate has no network and no docker. The proxy is exact in the
direction that matters: a Dockerfile running `apk` is not Debian, whatever its
FROM line says.

It also catches the subtler half, which is the one that nearly shipped. Alpine's
`addgroup -S` / `adduser -S` are busybox; Debian has commands of the SAME NAMES
that take DIFFERENT options. So a base swap that leaves those calls behind does
not fail loudly the way a stray `apk` would -- it is the recorded "two
requirements that phrase alike" shape, in a Dockerfile. `groupadd`/`useradd` are
unambiguous, so the shipped images use those and this refuses the other pair.

The subject is DERIVED from docker/docker-bake.hcl -- the authoritative list of
what is published -- so a new target is in scope the day it is added, rather
than on the day somebody remembers to extend a list here.

TWO SCOPES, because the two properties are not the same property.

EVERY Dockerfile in docker/ is refused a foreign package manager and the busybox
user idiom. That covers the published images, the execution environments, the
test images and the ssh/git target fixtures -- all ten, with no carve-out, which
is why this is stated as one rule rather than a list with exceptions. It became
true when #2790 moved the two target fixtures off Alpine; before that the rule
had to name what it skipped, and a rule with exceptions is one somebody extends
by adding another exception.

THE SHIPPED FIVE additionally must each run apt-get, and must agree with the
release pipeline's own image list. `Dockerfile.test` legitimately installs no
packages at all -- it inherits everything from `Dockerfile.test-base` -- so an
apt-get requirement across all ten would be false, and a gate that is false about
a correct file is the kind people learn to silence.

The glob has no floor, deliberately: the shipped five are asserted to be a SUBSET
of what the glob found, so a glob that stops matching fails on the subset check
rather than passing on an empty set. That is derived rather than a lower bound,
which is what check_gate_floors asks for and is the stronger thing anyway.

COMMENTS ARE STRIPPED FIRST. Without that the gate fails on its own subject: the
Dockerfile.web comment explaining the move necessarily contains the words `apk`
and `addgroup`, and a naive grep reads an explanation as a violation.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BAKE = REPO / "docker" / "docker-bake.hcl"

# A Dockerfile running any of these is not Debian.
FOREIGN_PKG = ("apk", "yum", "dnf", "microdnf", "zypper", "apko")
# Debian has commands of these names too, taking different options -- so their
# presence after a base swap is silent rather than loud. See the docstring.
BUSYBOX_USER = ("addgroup", "adduser")

# No floors here, deliberately. A `>=` floor catches a matcher that stopped
# matching and is structurally blind to the set GROWING -- which is the exact
# defect class this gate exists to catch, so a sixth shipped image would pass a
# floor in silence. Both counts are therefore EQUALITIES against a set derived
# somewhere else:
#
#   - the shipped set is cross-checked against the release pipeline's own image
#     list in ci.yml, an INDEPENDENT producer of the same fact. That catches a
#     bake target with no release wiring, and a released image with no bake
#     target, neither of which a count of either side alone can see;
#   - every shipped Dockerfile must run apt-get, so the apt count is compared to
#     the number of targets rather than to a constant.
CI = REPO / ".github" / "workflows" / "ci.yml"
_SHIPPED_LOOP = re.compile(r"for i(?:mage)? in ((?:terrapod-[a-z]+ ?)+);")

_TARGET = re.compile(r'^target\s+"([A-Za-z0-9_-]+)"\s*\{', re.M)
_DOCKERFILE = re.compile(r'^\s*dockerfile\s*=\s*"([^"]+)"', re.M)


def _strip_comments(text: str) -> str:
    """Drop whole-line `#` comments. Dockerfile has no inline comment form."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _words(body: str, names: tuple[str, ...]) -> list[str]:
    return sorted({n for n in names if re.search(rf"\b{re.escape(n)}\b", body)})


def shipped_dockerfiles() -> dict[str, Path]:
    """The published images, derived from the bake file's own targets."""
    if not BAKE.is_file():
        sys.exit(f"{BAKE} is missing -- teach this gate where the targets live")
    text = BAKE.read_text()
    out: dict[str, Path] = {}
    bounds = [(m.group(1), m.start()) for m in _TARGET.finditer(text)]
    for i, (name, start) in enumerate(bounds):
        end = bounds[i + 1][1] if i + 1 < len(bounds) else len(text)
        m = _DOCKERFILE.search(text[start:end])
        if m:
            out[name] = REPO / m.group(1)
    return out


def all_dockerfiles() -> list[Path]:
    """Every Dockerfile in docker/, shipped or not.

    The broader of the two scopes. A fixture ships to nobody, so no advisory
    splits on it -- but Alpine and Debian have commands of the SAME NAMES taking
    different options, so a second distro in the tree is a trap for whoever edits
    one next, which is the half that survives the images themselves.
    """
    return sorted((REPO / "docker").glob("Dockerfile.*"))


def released_images() -> set[str]:
    """The shipped set as the RELEASE pipeline names it -- a second producer.

    Every `for i in terrapod-a terrapod-b ...` loop in ci.yml must name the same
    set, and that set must match the bake targets. Returns bare names (`api`,
    `web`, ...) so each is comparable with a bake target name.
    """
    if not CI.is_file():
        sys.exit(f"{CI} is missing -- teach this gate where the release list lives")
    found = [
        frozenset(n.removeprefix("terrapod-") for n in m.group(1).split())
        for m in _SHIPPED_LOOP.finditer(CI.read_text())
    ]
    if not found:
        sys.exit(
            "no `for i in terrapod-...` loop found in ci.yml -- the release list "
            "matcher has stopped matching, so the cross-check would compare "
            "against nothing"
        )
    # The UNION, not an insistence that every loop agree. Measured: six loops
    # legitimately name a three-image subset (api, web, migrations) because that
    # is what the eval/e2e stack pulls -- it runs no runner and no listener. So
    # "all loops agree" would fail on correct workflow, which is the shape that
    # teaches people to regenerate a gate without reading it. The union still
    # catches both real asymmetries: an image named in ci.yml with no bake
    # target, and a bake target no loop ever names.
    return set().union(*found)


def inspect(path: Path) -> tuple[list[str], list[str], bool]:
    body = _strip_comments(path.read_text())
    return (
        _words(body, FOREIGN_PKG),
        _words(body, BUSYBOX_USER),
        bool(re.search(r"\bapt-get\b", body)),
    )


def _self_test() -> None:
    """Literal fixtures, asserted BEFORE the scan, one per clause.

    A count over the tree cannot replace these: a Dockerfile that stops
    installing packages is benign, a matcher that stops matching `apk` is not,
    and nothing about the tree distinguishes those two.
    """
    cases = [
        ("RUN apk add --no-cache curl", ["apk"], [], False),
        ("RUN apt-get update && apt-get upgrade -y", [], [], True),
        ("# apt-get, not apk, since #2790\nRUN apt-get update", [], [], True),
        ("# groupadd rather than addgroup\nRUN groupadd -g 1001 x", [], [], False),
        ("RUN addgroup -g 1001 -S nodejs", [], ["addgroup"], False),
        ("RUN adduser -S x -u 1001", [], ["adduser"], False),
        ("RUN useradd -u 1001 -g x y", [], [], False),
    ]
    for src, want_pkg, want_user, want_apt in cases:
        body = _strip_comments(src)
        got = (
            _words(body, FOREIGN_PKG),
            _words(body, BUSYBOX_USER),
            bool(re.search(r"\bapt-get\b", body)),
        )
        if got != (want_pkg, want_user, want_apt):
            sys.exit(f"SELF-TEST FAILED for {src!r}: {got} != {(want_pkg, want_user, want_apt)}")


def main() -> int:
    _self_test()

    targets = shipped_dockerfiles()
    released = released_images()
    if set(targets) != released:
        only_bake = sorted(set(targets) - released)
        only_ci = sorted(released - set(targets))
        sys.exit(
            "the bake targets and the release pipeline's image list disagree"
            + (f"; only in {BAKE.name}: {', '.join(only_bake)}" if only_bake else "")
            + (f"; only in ci.yml: {', '.join(only_ci)}" if only_ci else "")
            + ". One has gained an image the other has not, so neither is a "
            "trustworthy list of what ships."
        )

    every = all_dockerfiles()
    missing = sorted(set(targets.values()) - set(every))
    if missing:
        sys.exit(
            "the docker/ glob did not find "
            + ", ".join(m.name for m in missing)
            + ", which docker-bake.hcl says ships -- so the glob has stopped "
            "matching and the tree-wide scope below would examine nothing."
        )

    problems: list[str] = []
    for path in every:
        foreign, busybox, _ = inspect(path)
        rel = path.relative_to(REPO)
        if foreign:
            problems.append(
                f"{rel} runs {', '.join(foreign)} -- every Dockerfile here is one "
                f"Debian family (#2790), shipped or not. A non-Debian package "
                f"manager means a second distro in the tree."
            )
        if busybox:
            problems.append(
                f"{rel} calls {', '.join(busybox)} -- Debian has commands of those "
                f"names taking DIFFERENT options, so this is silent rather than a "
                f"build failure. Use groupadd/useradd."
            )

    apt_count = 0
    for name in sorted(targets):
        path = targets[name]
        if not path.is_file():
            problems.append(f"{name}: {path.relative_to(REPO)} does not exist")
            continue
        _, _, has_apt = inspect(path)
        if has_apt:
            apt_count += 1

    if apt_count != len(targets):
        problems.append(
            f"{apt_count} of {len(targets)} shipped Dockerfile(s) run apt-get; "
            f"every one must. Either an image left the Debian family or the "
            f"apt-get matcher has stopped matching."
        )

    if problems:
        print(f"check_image_distro: {len(problems)} problem(s)")
        for p in problems:
            print(f"  - {p}")
        return 1

    print(
        f"OK — all {len(every)} Dockerfile(s) in docker/ on one Debian family, "
        f"none running a foreign package manager or the busybox user idiom; the "
        f"{len(targets)} shipped one(s) agree with ci.yml's release list and all "
        f"run apt-get; 7 fixture(s) hold"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
