"""Parse `terrapod ...` commands from PR/MR comments (#282).

Strict prefix match: a comment line starting with `terrapod` (or the
configured mention prefix) is the only signal of intent. Mid-sentence
mentions never match. Unknown verbs match the parser but resolve to
`Command(verb="help", ...)` so the dispatcher can post help-back instead
of silently ignoring a deliberate-looking message.

Per the design in #282:
- The parser does not authorize anything; the dispatcher does.
- Code-fenced blocks (``` ... ```) MUST NOT match. Users discussing the
  bot in a code sample shouldn't get a reply.
- The command must start at the beginning of a non-blank line (after
  whitespace). Prose after the command on the same line is tolerated,
  but a flag-shaped token there or on any line below it (fenced or not)
  that is not a well-formed `-W <name>` refuses the command
  (`Command.usage_error`; see `find_stray_flag`).
"""

from __future__ import annotations

import functools
import re
import unicodedata
from dataclasses import dataclass

# Verbs we recognise. Anything else becomes "help" so the dispatcher can
# respond with usage rather than silently ignoring a `terrapod ...`
# comment that looks deliberate.
#
# `merge` is deliberately NOT here, and must not come back. It force-merged the
# pull request with the App's own credentials, skipping the cross-workspace
# gate, on nothing but the fact that someone could type a comment. Removing the
# verb rather than gating it means `terrapod merge` now reads as an
# unrecognised word and gets the usage table, which is the honest answer: the
# command does not exist. A merge that should happen still has every ordinary
# route to it -- the provider's own merge button, and the workspace's
# `auto_merge` setting, which merges after a SUCCESSFUL apply under
# configuration an operator wrote rather than under a comment anyone can post.
_KNOWN_VERBS = frozenset({"plan", "apply", "unlock", "override", "help"})


@dataclass(frozen=True)
class Command:
    """Parsed `terrapod ...` command from a PR/MR comment.

    `verb` is one of the known verbs, or "help" if it was unrecognised. A
    line carrying the prefix alone does not parse as a command at all, so
    there is no "missing verb" case to represent.

    `workspace` is the value of the `-W` / `--workspace` flag, if any.
    `raw` is the matched line for diagnostics + audit.

    `unrecognised` carries the token we could not match, so the reply can
    name it (#1799) rather than answering a typo with a bare usage table.
    It is set ONLY when the line is the prefix plus that one token: a line
    like `terrapod is broken` is prose that happens to open with the
    prefix, and quoting "is" back at its author would read as a parser
    talking nonsense. Both still get the usage table — that is #1797's
    deliberate trade, unchanged here.

    `usage_error` is set for plan/apply/unlock/override when the line carries a
    flag-shaped token the parser could not read, naming it. An unread `-W`
    leaves `workspace` None, which the dispatcher takes as "every affected
    workspace", so such a command must be refused rather than run.

    `rest` is the text after the verb with the recognised flags removed,
    or None when there is none; for `override` it is the free-text reason.
    """

    verb: str
    workspace: str | None
    raw: str
    unrecognised: str | None = None
    usage_error: str | None = None
    rest: str | None = None


# Match `terrapod <verb>` optionally with `-W <name>` / `--workspace=<name>`.
# Anchored to start-of-string (the caller passes one logical line at a
# time). Prose after the recognised tokens is kept in `Command.rest`.
_PREFIX_VERB_RE = re.compile(r"^[ \t]*(?P<prefix>\S+)[ \t]+(?P<verb>\S+)(?P<rest>.*)$")
_TOKEN_RE = re.compile(r"[^ \t]+")
_WORKSPACE_FLAG_RE = re.compile(r"(?:-W|--workspace)(?:=(?P<inline>.*))?", re.DOTALL)
# A trailing comma is prose (`-W prod, thanks`); anything else glued on is not.
_WORKSPACE_NAME_RE = re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*),?")

# Dash look-alikes Unicode category Pd does not cover on its own: soft hyphen,
# minus signs, horizontal bars, box-drawing lines, macrons and IME
# prolonged-sound marks. THREE of these are themselves Pd (U+FE58, U+FE63,
# U+FF0D), so this is "what Pd misses, plus three it does not miss" rather than
# a disjoint set -- which is why 27 + 25 is 49 and not 52.
_EXTRA_DASHES = (
    "\u00ad\u00af\u02c9\u02d7\u1428\u203e\u2043\u207b\u208b\u2212\u23af\u2500"
    "\u2501\u2574\u2796\u30fc\ufe49\ufe4a\ufe4b\ufe4c\ufe58\ufe63\uff0d\uff70\uffe3"
)
# PINNED, not derived. Deriving category Pd cost ~100 ms at import -- 1.1M
# `unicodedata.category(chr(c))` calls over every code point -- to produce 27
# characters that cannot change within a release (#2744). The derivation is the
# whole of `tests/services/test_vcs_command_dash_set.py`, which asserts this
# literal equals the real Pd set, so a future CPython adding a category Pd
# character fails there and names the character instead of changing what the
# parser refuses in silence.
_PD_DASHES = (
    "\u002d\u058a\u05be\u1400\u1806\u2010\u2011\u2012\u2013\u2014"
    "\u2015\u2e17\u2e1a\u2e3a\u2e3b\u2e40\u2e5d\u301c\u3030\u30a0"
    "\ufe31\ufe32\ufe58\ufe63\uff0d\U00010d6e\U00010ead"
)

# COMPOSED rather than pinned a third time. The 49-character set used to be its
# own literal beside the two above, which meant three literals that had to agree
# and a test assertion as the only thing making them: a character added to
# `_EXTRA_DASHES` and not to the full set changed nothing about what the parser
# refused. Composing costs 5 us at import -- a set union over 52 characters, not
# a walk of every code point -- and makes that drift impossible to write rather
# than merely caught. It also means `_EXTRA_DASHES` is read by the module that
# declares it, which is what it had always claimed to be (#2751).
DASHES = "".join(sorted(set(_PD_DASHES) | set(_EXTRA_DASHES)))
# Ordinary letters in CJK text (一, ㅡ), so they count only directly before W/workspace.
WEAK_DASHES = "\u1173\u2f00\u3161\u4e00\uffda"
_HYPHEN_MINUS = "-\ufe63\uff0d"
_FILLERS = "\u115f\u1160\u3164\uffa0"
_LETTER_NAME_RE = re.compile(
    r"(?:LATIN (CAPITAL|SMALL) LETTER|LATIN LETTER SMALL CAPITAL|SYMBOL LETTER) ([A-Z])$"
)


@functools.cache
def _canonical_char(c: str) -> str:
    """What one character reads as: `-` (hyphen-minus), `\u2010` (any other
    dash), `一` (a weak dash), a space, a folded letter, or nothing."""
    if c in _HYPHEN_MINUS:
        return "-"
    if c in DASHES:
        return "\u2010"
    out = []
    for ch in unicodedata.normalize("NFKD", c):
        cat = unicodedata.category(ch)
        if ch in _HYPHEN_MINUS:
            out.append("-")
        elif ch in DASHES:
            out.append("\u2010")
        elif ch in WEAK_DASHES:
            out.append("\u4e00")
        elif cat in ("Cf", "Cn", "Mn", "Mc", "Me") or ch in _FILLERS:
            continue
        elif ch == "\u2800" or ch.isspace() or cat in ("Zs", "Zl", "Zp"):
            out.append(" ")
        elif ch.isascii():
            out.append(ch)
        else:
            m = _LETTER_NAME_RE.search(unicodedata.name(ch, ""))
            out.append(ch if m is None else (m[2].lower() if m[1] == "SMALL" else m[2]))
    return "".join(out)


def _canonical(text: str) -> str:
    """`text` as it reads: look-alikes folded, invisible characters removed."""
    return "".join(map(_canonical_char, text))


_D = "[-\u2010]"
_DW = "[-\u2010\u4e00]"
_WRAP = (
    "[`*_~\"'<(\\[{\u00ab\u2018\u201a\u201b\u201c\u201e\u201f\u2039\u3008\u300a\u300c\u300e\u3010]"
)
_END = r"(?=[\s=:]|$)"
# Anywhere, also after a word (`please-W prod`): a dash run directly before W or workspace.
_ANYWHERE = [
    re.compile(rf"(?P<f>{_DW}+[Ww]){_END}"),
    re.compile(rf"(?P<f>{_DW}+(?i:workspace)){_END}"),
    # `- W prod`, `-- workspace prod`; a lone dash before lowercase `workspace` is prose.
    re.compile(
        rf"(?:^|(?<=\s)){_WRAP}*(?P<f>{_D}\s+(?:(?:W|WORKSPACE){_END}|(?i:workspace)(?=[=:]))"
        rf"|{_D}{{2,}}\s+(?:[Ww]|(?i:workspace)){_END})"
    ),
]
# On the command line: a dash run starting a token, or a double dash, before a letter.
_SAME_LINE = _ANYWHERE + [
    re.compile(rf"(?:^|(?<=\s)){_WRAP}*(?P<f>{_D}+[^\W\d_])"),
    re.compile(rf"(?<![^\W_])(?<!{_D})(?P<f>{_D}{{2,}}[^\W\d_])"),
]
# Below it, only at the start of a line (after list markers), so `—Alex` and
# `—Wendy` signatures pass while an ASCII `-Wprod` does not.
_LATER_LINE = _ANYWHERE + [
    re.compile(
        rf"^\s*(?:(?:[>*+#]+|{_D}(?=\s)|\d+[.)])\s+)*{_WRAP}*"
        rf"(?P<f>{_D}+(?:[Ww](?![a-z])|w[a-z])|-+W[a-z]|{_D}{{2,}}[^\W\d_])"
    ),
]


def _raw_token(line: str, start: int, end: int) -> str:
    """The raw whitespace-delimited text around `line[start:end]`, minus invisibles."""
    while start > 0 and _canonical_char(line[start - 1]) != " ":
        start -= 1
    while end < len(line) and _canonical_char(line[end]) != " ":
        end += 1
    return "".join(c for c in line[start:end] if _canonical_char(c))


def find_stray_flag(text: str) -> str | None:
    """The first flag-shaped token in `text`, or None.

    `text` is what follows the verb: its first line is read as the command
    line, the rest as the lines below it. Matching runs on `_canonical` text,
    and the token is returned as typed. Callers remove the flags they accept.
    """
    for number, line in enumerate(text.split("\n")):
        line = line.removesuffix("\r")
        canonical, origin = [], []
        for i, c in enumerate(line):
            mapped = _canonical_char(c)
            canonical.append(mapped)
            origin.extend([i] * len(mapped))
        flat = "".join(canonical)
        hits = [m for rule in (_LATER_LINE if number else _SAME_LINE) if (m := rule.search(flat))]
        if hits:
            m = min(hits, key=lambda m: m.start("f"))
            return _raw_token(line, origin[m.start("f")], origin[m.end("f") - 1] + 1)
    return None


def _read_flags(rest: str) -> tuple[str | None, str | None, str]:
    """Read the `-W` scope from the text after the verb, on the RAW text.

    Returns `(workspace, usage_error, leftover)`. Only an exact ASCII
    `-W`/`--workspace` with a valid name is accepted; a malformed or repeated
    one is reported. `leftover` is the rest, for `find_stray_flag`.
    """
    workspace: str | None = None
    leftover: list[str] = []
    tokens = _TOKEN_RE.findall(rest)
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        m = _WORKSPACE_FLAG_RE.fullmatch(token)
        if m is None:
            leftover.append(token)
            continue
        if m.group("inline") is not None:
            shown, value = token, m.group("inline")
        elif i < len(tokens):
            value = tokens[i]
            shown = f"{token} {value}"
            i += 1
        else:
            return None, token, rest
        name = _WORKSPACE_NAME_RE.fullmatch(value)
        if name is None or workspace is not None:
            return None, shown, rest
        workspace = name.group("name")
    return workspace, None, " ".join(leftover)


def parse(body: str, *, mention_prefix: str = "terrapod") -> Command | None:
    """Parse a comment body looking for a `terrapod ...` command.

    Returns the first matching command (one per comment), or None if no
    line in the body starts with the prefix.

    `mention_prefix` is configurable per deployment (e.g. `@terrapod-bot`
    if the App has a distinct name in the repo).
    """
    target_prefix = mention_prefix.lower()
    in_code_block = False
    # `\n` only: `splitlines` also breaks on U+2028, NEL, \x0b and so on, which
    # would hide a flag after them from the command line.
    lines = [line.removesuffix("\r") for line in body.split("\n")]
    for index, raw_line in enumerate(lines):
        # Track fenced code blocks (```) and skip everything inside them
        # so a discussion of the bot in a code sample never matches.
        stripped = raw_line.lstrip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        m = _PREFIX_VERB_RE.match(raw_line)
        if m is None:
            continue
        # Strip optional `@` so `@terrapod-bot` and `terrapod-bot` both match
        # when the deployment sets mention_prefix accordingly.
        observed = m.group("prefix").lstrip("@").lower()
        if observed != target_prefix:
            continue
        verb = m.group("verb").strip(".,!?:;").lower()
        rest = m.group("rest") or ""
        if verb not in _KNOWN_VERBS:
            return Command(
                verb="help",
                workspace=None,
                raw=raw_line.strip(),
                unrecognised=verb if not rest.strip() else None,
            )
        workspace, usage_error, leftover = _read_flags(rest)
        if usage_error is None:
            # Everything below the command counts too, fenced or not.
            usage_error = find_stray_flag("\n".join([leftover, *lines[index + 1 :]]))
        if verb == "help":
            usage_error = None
        if usage_error is not None:
            workspace = None
        return Command(
            verb=verb,
            workspace=workspace,
            raw=raw_line.strip(),
            usage_error=usage_error,
            rest=leftover.strip() or None,
        )
    return None


def is_command_comment(body: str, *, mention_prefix: str = "terrapod") -> bool:
    """Cheap pre-filter for the dispatcher: does this comment look like
    a command at all? Returns True iff parse() would return a Command.

    Used by the dispatcher to avoid loading PRSession / VCSConnection for
    comments that obviously aren't directed at the bot.
    """
    return parse(body, mention_prefix=mention_prefix) is not None
