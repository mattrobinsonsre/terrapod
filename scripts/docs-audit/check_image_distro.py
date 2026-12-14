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

WHAT IS DELIBERATELY OUT OF SCOPE, said here so it does not read as an
oversight: the execution-environment images. They are published, but they are
built by ee-build.yml rather than being bake targets, and their interpreter
floats per ansible-core line by design -- a line reaching a Python 2.7 TARGET is
the whole point of carrying an old one. Measured 2026-12-14, they are all
python:3.X-slim and so already in the same family, so excluding them hides no
inconsistency. The test and fixture images (Dockerfile.test, .test-base,
.git-target, .ssh-target) ship to nobody and are out of scope for the same
reason the CI lint container is.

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

# Floors. Both must bind: see the mutation notes at the bottom.
MIN_TARGETS = 5
MIN_APT = 5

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
    if len(targets) < MIN_TARGETS:
        sys.exit(
            f"only {len(targets)} shipped target(s) found in {BAKE.name}; "
            f"expected at least {MIN_TARGETS} -- the target matcher has "
            f"probably stopped matching, so this gate would pass on nothing"
        )

    problems: list[str] = []
    apt_count = 0
    for name in sorted(targets):
        path = targets[name]
        if not path.is_file():
            problems.append(f"{name}: {path.relative_to(REPO)} does not exist")
            continue
        foreign, busybox, has_apt = inspect(path)
        rel = path.relative_to(REPO)
        if foreign:
            problems.append(
                f"{rel} runs {', '.join(foreign)} -- the shipped images are one "
                f"Debian family (#2790). A non-Debian package manager means a "
                f"second distro, which splits every advisory."
            )
        if busybox:
            problems.append(
                f"{rel} calls {', '.join(busybox)} -- Debian has commands of "
                f"those names taking DIFFERENT options, so this is silent "
                f"rather than a build failure. Use groupadd/useradd."
            )
        if has_apt:
            apt_count += 1

    if apt_count < MIN_APT:
        problems.append(
            f"only {apt_count} shipped Dockerfile(s) run apt-get; expected at "
            f"least {MIN_APT}. Either an image left the Debian family or the "
            f"apt-get matcher has stopped matching."
        )

    if problems:
        print(f"check_image_distro: {len(problems)} problem(s)")
        for p in problems:
            print(f"  - {p}")
        return 1

    print(
        f"OK — {len(targets)} shipped image(s) on one Debian family; "
        f"{apt_count} run apt-get, none runs a foreign package manager or the "
        f"busybox user idiom; {7} fixture(s) hold"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
