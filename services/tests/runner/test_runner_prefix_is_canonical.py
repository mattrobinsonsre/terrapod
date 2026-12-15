"""No runner or listener module hardcodes an API prefix.

The runner and the listener each used to inline `/api/terrapod/v1` at every
call site -- 57 of them -- so the prefix had as many producers as there were
URLs, and moving off the deprecated alias meant editing every one (#2817).

This is the runner-side twin of `test_no_ha_module_hardcodes_a_prefix`, and it
exists for the same stated reason: so the NEXT move is one edit, not a hunt.
Terrapod's own consumers have to move before the aliases can be removed at all.

Two spellings are deliberately still allowed, and both are checked rather than
waved through:

* `download.py`'s `_STORAGE_PREFIXES` keeps BOTH, because a runner follows a
  presigned URL it was HANDED. A 2.x API from before this change still mints the
  alias, and a newer runner against an older API inside one major is a supported
  pairing -- so dropping the alias there would break a real skew rather than a
  hypothetical one.
* `prefixes.py` itself declares them.
"""

from __future__ import annotations

import pathlib

#: Modules whose job is to tolerate BOTH spellings, with the reason each one is
#: exempt. A bare path list would let a new exemption in unexplained; an entry
#: must say what it is for.
_TOLERATES_BOTH: dict[str, str] = {
    "download.py": (
        "follows a presigned URL it was handed, so it must accept a URL an "
        "older 2.x API minted on the alias"
    ),
}

_RUNNER = pathlib.Path(__file__).resolve().parents[2] / "terrapod/runner"


def _offenders() -> list[str]:
    out: list[str] = []
    for p in sorted(_RUNNER.rglob("*.py")):
        if p.name in _TOLERATES_BOTH:
            continue
        for i, line in enumerate(p.read_text().split("\n"), 1):
            st = line.strip()
            # Prose is not a call site. A docstring naming the alias to explain
            # that something moved OFF it is the opposite of the defect, and
            # flagging it would make the gate noisy enough to be regenerated
            # without reading -- which is worse than not having it.
            if st.startswith(("#", "*", '"""', "'''", "`")):
                continue
            if "/api/terrapod/v1" in line:
                out.append(f"{p.relative_to(_RUNNER)}:{i}")
    return out


class TestTheRunnerUsesOneProducerForThePrefix:
    def test_no_module_hardcodes_the_deprecated_alias(self) -> None:
        offenders = _offenders()
        assert not offenders, (
            "these inline the deprecated alias instead of using NATIVE_PREFIX "
            f"(or cfg.api_base): {offenders}. The whole point of #2817 is that "
            "the next prefix move is one edit."
        )

    def test_every_exemption_still_names_a_real_module(self) -> None:
        """A ledger needs its checkable half checked.

        An entry for a module that no longer exists silently widens the gate.
        """
        for name in _TOLERATES_BOTH:
            matches = list(_RUNNER.rglob(name))
            assert matches, f"{name} is exempt but no such module exists under runner/"

    def test_the_storage_tolerance_really_does_carry_both(self) -> None:
        """The exemption claims a reason; this asserts the reason is true.

        If `_STORAGE_PREFIXES` ever stopped carrying both spellings, the
        exemption above would be excusing something that is not happening --
        and a runner would stop resolving a URL an older API handed it.
        """
        from terrapod.runner.download import _STORAGE_PREFIXES

        assert "/api/v1/storage/" in _STORAGE_PREFIXES
        assert "/api/terrapod/v1/storage/" in _STORAGE_PREFIXES
