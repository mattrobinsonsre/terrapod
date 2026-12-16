"""Subprocess execution with signal forwarding + watchdog timer.

Port of the SIGINT-forwarding + SIGKILL-watchdog logic in
docker/runner-entrypoint.sh. Run as `python -m
terrapod.runner.exec_subprocess --log-file /tmp/plan.log -- <cmd...>`.

Behaviour (bash parity):

  * On SIGTERM (the kubelet's default termination signal) we forward
    a SIGINT to the child. Why SIGINT and not SIGTERM? HashiCorp's
    recommendation for terraform / tofu in containers is SIGINT: it
    triggers the graceful path that finishes the current API call,
    writes state, releases the workspace lock, and exits. SIGTERM is
    handled but the docs put SIGINT first.

  * Only ONE signal is sent to the child. terraform treats a second
    INT/TERM as ungraceful — it aborts immediately and may skip state
    writing. After the first SIGINT we start a watchdog timer; when
    `child_grace_seconds` elapses we send SIGKILL to the child.

  * Stdout + stderr are merged into the configured log file. The
    child's combined output is also tee'd to our own stdout so the
    listener picks it up via `kubectl logs` for the live UI stream.

  * Returns the child's exit code. If the watchdog had to escalate to
    SIGKILL the exit code is whatever the kernel reported — usually
    137 (128 + SIGKILL) on Linux, sometimes 143 on a clean SIGTERM
    that the child handled itself. Callers don't need to interpret;
    bash's `EXIT_CODE` just inherits.

Bash invokes us once per phase (plan, apply). The CHILD_GRACE budget
is `TP_TERMINATION_GRACE - TP_UPLOAD_TIMEOUT - SAFETY_MARGIN` so the
artifact upload phase still has time to run after a graceful child
exit — same formula bash uses.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

import structlog

from terrapod.runner.reserved_env import is_reserved_env_key

logger = structlog.get_logger("runner.exec_subprocess")


@dataclass
class ExecResult:
    exit_code: int
    signalled: bool
    killed_by_watchdog: bool


class _SignalState:
    """Mutable state shared between the main thread and the SIGTERM
    handler. Held in a class because Python's signal-handler runs on
    the main thread and can't take closures cleanly across threads."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.signalled: bool = False
        self.child_grace_seconds: float = 25.0


def _install_handler(state: _SignalState) -> None:
    """Forward SIGTERM/SIGQUIT to the child as SIGINT, exactly once,
    then start a watchdog to SIGKILL the child after the grace
    window."""

    def handler(signum: int, _frame) -> None:  # noqa: ARG001
        if state.proc is None:
            return
        if state.signalled:
            # Don't double-signal. Bash had the same guard via the trap
            # being a one-shot. A second forwarded INT to terraform =
            # ungraceful abort.
            return
        state.signalled = True
        logger.warning(
            "received signal — forwarding SIGINT to child",
            received=signum,
            child_pid=state.proc.pid,
            grace_seconds=state.child_grace_seconds,
        )
        try:
            state.proc.send_signal(signal.SIGINT)
        except ProcessLookupError:
            # Child already exited between signal arrival and our send.
            return

        # Watchdog: SIGKILL the child after grace_seconds. Daemon so a
        # natural child exit lets the process unwind without joining.
        def _watchdog() -> None:
            time.sleep(state.child_grace_seconds)
            if state.proc is None:
                return
            if state.proc.poll() is None:
                logger.error(
                    "grace expired — sending SIGKILL",
                    child_pid=state.proc.pid,
                    grace_seconds=state.child_grace_seconds,
                )
                try:
                    state.proc.send_signal(signal.SIGKILL)
                except ProcessLookupError:
                    pass

        t = threading.Thread(target=_watchdog, daemon=True, name="exec-watchdog")
        t.start()

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGQUIT, handler)


#: Values this run holds that must never appear in its log stream.
#:
#: **This is the one place redaction is the right tool, and it is worth saying why,
#: because the house rule is the opposite.** `git_auth` states it: "the runner
#: streams stdout/stderr verbatim, so the guarantee is mechanism, not redaction" --
#: credentials live in 0600 files read out-of-band, never in an argv or on stdout.
#: That holds for every secret the runner controls, and it is a better guarantee
#: than scrubbing.
#:
#: A cloud identity token is the exception, because we hand it to third-party code
#: ON PURPOSE. The token is in a 0600 file and scrubbed from the engine's
#: environment, so nothing on our side prints it -- and then the provider reads the
#: file and puts it in its OWN output. Measured: terraform-provider-aws logs the
#: STS `AssumeRoleWithWebIdentity` request body, which carries
#: `WebIdentityToken=<the whole JWT>`, at `TF_LOG=DEBUG` and above. Its only body
#: redaction masks AWS access keys and a run of exactly 40 base64 characters, and a
#: base64url JWT matches neither. (azurerm, google and vault do not; see #2047.)
#:
#: No mechanism of ours can prevent that, so the token is live in the run log for
#: `token_ttl_seconds` and readable by anyone with workspace read.
#:
#: **Exact values, never a JWT-shaped pattern.** The runner knows the literal
#: strings -- it wrote them -- so this cannot false-positive on a plan that
#: legitimately contains a JWT (a Kubernetes Secret, an OIDC config resource), and
#: it cannot miss the token it was handed. A shape regex would be wrong in both
#: directions.
#:
#: A module global rather than a parameter threaded through `init_phase` and
#: `plan_apply`, which have no other interest in it: a runner Job is one
#: single-purpose process, and "the secrets this run holds" is genuinely
#: process-wide. Not the in-process state AGENTS.md rule 11 forbids -- that is
#: about coordination between API replicas, and there is nothing here to
#: coordinate.
_SECRETS: set[bytes] = set()


def _scan_ceiling(secrets: tuple[bytes, ...]) -> int:
    """The scan window, and with it the bound on the carry.

    `longest secret - 1`: nothing longer than that can be a *proper* prefix of a
    secret, so nothing longer ever needs holding. One function rather than an
    expression in the loop, because the tests need the same number and a second
    copy of the rule is how the two come to disagree.
    """
    return max((len(secret) for secret in secrets), default=1) - 1


def _partial_secret_suffix(buf: bytes, *, secrets: tuple[bytes, ...], ceiling: int) -> int:
    """How many trailing bytes of `buf` could still be the start of a secret.

    Zero for almost all real output, which is the whole point: the only bytes
    worth holding are the ones that might be a secret half-arrived.

    Scanned from the left of the window, so the FIRST position that matches
    gives the longest suffix and the search can stop there. `ceiling` bounds the
    window at `longest secret - 1`, since nothing longer than that can be a
    proper prefix.

    The first-byte test is what keeps this cheap: only an offset whose byte
    opens some secret can begin a partial match, and across a 5 MB log that was
    1.33% of bytes.
    """
    if not secrets:
        return 0
    window = buf[-ceiling:] if 0 < ceiling < len(buf) else buf
    base = len(buf) - len(window)
    first_bytes = {secret[:1] for secret in secrets}
    for i in range(len(window)):
        if window[i : i + 1] not in first_bytes:
            continue
        tail = buf[base + i :]
        for secret in secrets:
            # Strictly longer: an occurrence of the whole secret cannot be here,
            # because `_redact` ran over this buffer before we were called.
            if len(secret) > len(tail) and secret.startswith(tail):
                return len(tail)
    return 0


def _split_tail(buf: bytes, *, secrets: tuple[bytes, ...], ceiling: int) -> tuple[bytes, bytes]:
    """Split already-redacted bytes into (emit now, hold back).

    A secret can STRADDLE two reads, so something must be held back or a
    per-chunk replace misses exactly that case -- silently, while looking as
    though it worked.

    **What is held back is only what could be a secret in the making** (#2145).
    An earlier version held `longest secret - 1` BYTES, which made the straddle
    impossible and was badly behaved in TIME: `bufsize=0` makes a read one
    syscall returning whatever is available, typically a single line, so a
    stream emitting one short line every ten seconds sat silent for minutes.
    That was fixed by cutting at the last newline -- but only when no registered
    secret contained one, so registering anything multi-line (an SSH machine
    credential, #1933) took the whole run back to the byte bound and, measured,
    emitted nothing at all for two minutes.

    Holding the longest suffix that is a proper prefix of a secret needs no
    assumption about newlines, so there is no condition left to fall off:
    ordinary output holds back nothing, and a secret arriving in pieces holds
    back exactly its arrived-so-far bytes until it is whole and redacted.

    `ceiling` still bounds the scan window, and with it the carry, so a single
    line far longer than any secret cannot grow it without limit.
    """
    hold = _partial_secret_suffix(buf, secrets=secrets, ceiling=ceiling)
    cut = len(buf) - hold
    if cut <= 0:
        return b"", buf
    return buf[:cut], buf[cut:]


#: Below this, a value is matched on TOKEN BOUNDARIES rather than as a substring.
#: It is NOT skipped (#2477).
#:
#: The floor used to skip, and the reasoning was sound about the matcher and
#: wrong about the conclusion: a short string replaced wherever it occurs would
#: black out ordinary output, which is a real cost. But that is an argument for
#: matching it more carefully, not for leaving it in the clear -- and the value
#: reaching this function is a credential whose exact bytes we hold, so the
#: careful match is available. Measured on 2.0.0-beta.2: a 15-character Ansible
#: Vault password was skipped and every line of the configure carried it, with
#: the only signal a warning in the runner's own log.
#:
#: The original note said "a value this short cannot be a JWT and so is not the
#: credential this exists to hide". That was true while the cloud identity token
#: was the only caller and stopped being true at #1933, which registers vault
#: passwords and machine credentials through the same door. A human-chosen
#: password is exactly the value most likely to be under 24 characters.
#:
#: Still a floor and not a refusal: raising would put the power to FAIL A RUN in
#: a log-hygiene mechanism, and a caller hands over whatever the API returned.
_MIN_SECRET_LEN = 24

#: The floor a caller passes when its secret is SUBSTITUTED INTO something
#: longer rather than appearing as its own token -- a password rendered into an
#: inventory file, a workspace variable interpolated into a provider's request
#: body. Those need substring matching, which the default floor reserves for 24
#: characters and up, because a boundary match cannot see a value with text
#: hard against it either side.
#:
#: `services.summary_redaction.MIN_LITERAL_LENGTH` is the same number for the
#: same reason, and `test_redaction_floors_agree` pins the two together. It is
#: not imported from there because `docker/Dockerfile.runner` ships three
#: `services/` modules and that is not one of them -- so one producer per image,
#: with a gate across the boundary, is the closest thing to one producer that
#: the minimal image allows.
SUBSTITUTED_VALUE_MIN_LEN = 8

#: Below THIS, nothing can be done: a one-to-three character token occurs in
#: ordinary output on its own (`ok`, `id`, `yes`, a single digit), so even a
#: boundary match would blank out enough of the log to hide the lines an operator
#: needs -- including a security-relevant one. Four is the shortest length at
#: which a boundary match is more likely to be the credential than a coincidence,
#: and a credential this short is already a far larger problem than its log.
#:
#: This band warns, because it is the one case where the redactor genuinely
#: cannot help and the operator has to know. `docs/ansible-credentials.md`
#: carries the same number.
_BOUNDED_MIN_LEN = 4

#: Credentials matched on token boundaries: too short to replace as substrings,
#: never too short to redact. Separate from `_SECRETS` because the two are
#: matched by different mechanisms, and one set carrying both would mean deciding
#: per value inside the matcher -- which is where the length rule would come back.
_BOUNDED_SECRETS: set[bytes] = set()

#: What counts as part of a longer token, for the boundary. `\w` in a bytes
#: pattern is this set, spelled out because the boundary is the whole point and a
#: reader should not have to remember whether `\w` includes the underscore.
_TOKEN_BYTE = re.compile(rb"[0-9A-Za-z_]")


@functools.lru_cache(maxsize=8)
def _compile_bounded(secrets: frozenset[bytes]) -> re.Pattern[bytes] | None:
    """One alternation over every boundary-matched secret, or None if there are none.

    Cached on its argument, because `_redact` runs per chunk and recompiling an
    alternation on every 4 KB read would be the one expensive thing in the path.
    Keyed on the SET rather than held in a module global: the global version was
    a `(key, pattern)` tuple reassigned under `global`, which is the same cache
    written by hand and which CodeQL reads as an unused global -- correctly
    enough that satisfying it by restructuring is shorter than arguing. The
    bound is small because the set only changes while credentials are being
    registered, a handful of times at phase start.

    Longest first, so a secret that is another's prefix cannot win the shorter
    match and leave the rest of the longer one in the log.

    The guards are per secret rather than a blanket `\b`, because a secret whose
    own first or last byte is NOT a token byte has no boundary to assert there:
    for `-----BEGIN ...` a leading `(?<![0-9A-Za-z_])` would refuse to match when
    the preceding byte happened to be a letter, which is a miss rather than the
    false positive the guard exists to prevent.
    """
    if not secrets:
        return None
    parts = []
    for secret in sorted(secrets, key=len, reverse=True):
        pre = rb"(?<![0-9A-Za-z_])" if _TOKEN_BYTE.match(secret[:1]) else b""
        post = rb"(?![0-9A-Za-z_])" if _TOKEN_BYTE.match(secret[-1:]) else b""
        parts.append(pre + re.escape(secret) + post)
    return re.compile(b"|".join(parts))


def _bounded_pattern() -> re.Pattern[bytes] | None:
    """The alternation for the secrets registered right now."""
    return _compile_bounded(frozenset(_BOUNDED_SECRETS))


#: What a stripped secret is replaced with. Deliberately NOT naming a kind of
#: secret: it said `cloud identity token` while that was the only caller, and
#: #1933 registers Ansible Vault passwords and SSH private keys through the same
#: door -- so the old text would have told an operator reading a configure's log
#: that their vault password was a cloud identity token. A placeholder that
#: misidentifies what it hid is worse than a generic one, because it sends
#: someone to the wrong feature.
#:
#: One value for every kind, rather than a per-secret label, because the
#: replacement happens inside `_redact`'s loop over a set of BYTES -- the set
#: carries no provenance, and giving it some would mean a registry keyed on the
#: secret itself, i.e. a second place a secret is stored.
_REDACTED = b"[redacted]"


#: How many times over a value is re-encoded when deriving the forms to match.
#:
#: **One level is the form that actually appears, and it is invisible until you
#: look at the bytes** (#1934). A secret inside a JSON string is escaped per
#: character, so an SSH private key reaches `host-events` as
#: `-----BEGIN ...-----\nb3Blb...` with LITERAL backslash-n, and a password
#: containing a quote as `p@ss\"word`. Measured: the raw value appears nowhere in
#: that file, so a pass over the raw form alone reports nothing to do and leaves
#: the secret in the clear -- the worst direction, because it looks like it
#: worked.
#:
#: **Two is for JSON arriving inside JSON**, which is a real shape rather than a
#: hypothetical: a `uri` task reading a key out of a secrets API gets a JSON body
#: whose own encoding escaped the newlines once, and the callback encodes that
#: string again. Beyond two the nesting has to be JSON in JSON in JSON, and the
#: residual is named in `docs/ansible-credentials.md` rather than paid for here.
#:
#: Each level is derived with `json.dumps`, i.e. the same encoder the callback
#: uses, so the forms are what is in the file rather than an escaping rule of
#: ours. A value with nothing to escape is its own encoded form -- true of a JWT
#: and of any ordinary password -- so the set is unchanged for a deployment that
#: runs only terraform or tofu, which is what makes this cost them nothing.
_ESCAPE_DEPTH = 2


def _match_forms(value: str) -> list[bytes]:
    """Every encoding of `value` a log can carry, outermost last.

    Stops as soon as a level is its own encoding, so the common case yields one
    form and the set does not grow.
    """
    forms, current = [value], value
    for _ in range(_ESCAPE_DEPTH):
        encoded = json.dumps(current)[1:-1]
        if encoded == current:
            break
        forms.append(encoded)
        current = encoded
    return [form.encode() for form in forms]


def register_secret(value: str, *, min_length: int = _MIN_SECRET_LEN) -> bool:
    """Register a value to strip from this run's log streams. Idempotent.

    Registers the value AND its JSON-escaped forms, because the structured
    stream a configure writes is JSON and the human log is too whenever the
    operator's own `ansible.cfg` sets `result_format = json` -- both measured.
    One door for both, because two redaction paths over the same secret is the
    shape that goes silently out of step.

    Args:
        value: the secret itself, exactly as the runner holds it.
        min_length: the floor below which it is skipped. The default exists for
            the cloud identity token and says so (`_MIN_SECRET_LEN`); a caller
            whose secret has no mechanism protecting it passes its own. A
            connection password is substituted into the rendered inventory as a
            VALUE, so unlike a private key or a vault password -- which reach
            ansible as 0600 files and are protected by that -- the redactor is
            the only control over it, and the floor chosen for a JWT's shape has
            nothing to say about one. 8 is the floor `summary_redaction` already
            uses for matching a literal in free text.

    Returns whether it was registered by either mechanism. False means the value
    is too short to redact at all (`_BOUNDED_MIN_LEN`) and WILL appear in the log
    if anything prints it.
    """
    if not value:
        return False
    forms = _match_forms(value)
    if len(value) >= min_length:
        _SECRETS.update(forms)
        return True
    if len(value) >= _BOUNDED_MIN_LEN:
        # Registered, by the weaker matcher. `info` rather than `warning`: a
        # human-chosen password under 24 characters is ordinary, it IS redacted,
        # and warning on every configure teaches an operator to skip the line
        # that matters -- the one below.
        _BOUNDED_SECRETS.update(forms)
        logger.info(
            "redacting a short credential on token boundaries rather than as a "
            "substring; it will be stripped where it appears as its own token",
            length=len(value),
            substring_minimum=min_length,
        )
        return True
    logger.warning(
        "NOT redacting a credential: too short to match without blanking out "
        "ordinary log output. It will appear in this run's log if anything "
        "prints it. Use a longer credential.",
        length=len(value),
        minimum=_BOUNDED_MIN_LEN,
    )
    return False


def _reset_secrets_for_tests() -> None:
    _SECRETS.clear()
    _BOUNDED_SECRETS.clear()
    # The compiled alternation is cached on the set it was built from, so an
    # empty set already yields None and nothing stale can be returned. The cache
    # is cleared anyway, because its KEYS are the secrets themselves and a test
    # helper called "reset" should not leave them in a cache.
    _compile_bounded.cache_clear()


def redact_file(path: str | os.PathLike[str]) -> bool:
    """Redact a whole document in place; return whether it is now safe to send.

    **The return value answers the caller's question, not "did anything
    change".** True means the file holds no registered secret -- either none was
    there, which is the overwhelming case, or the rewrite succeeded. False means
    a secret IS there and could not be removed, which is the one case an
    uploader must refuse. Reporting "rewritten" instead would make a clean file
    and a failed rewrite the same answer, and the caller would have to guess
    which.

    For an artifact the runner uploads rather than streams -- today the per-host
    event stream and its payload sidecar (#1928), which the callback writes
    inside the execution environment where no secret of ours exists or should.
    So the redaction is the ORCHESTRATOR's, on the file, before anything sends
    it: #1934's first requirement, and the alternative is a secrets file on the
    volume the operator's own playbook can read.

    **Over the whole document at once**, so there is no boundary for a secret to
    straddle and no carry to reason about -- the thing `StreamRedactor` exists to
    handle for a stream, absent by construction here.

    **Byte-wise rather than parse-walk-reserialise**, which looks like the
    tidier answer and is worse in two ways. A configure killed mid-flush leaves
    a truncated last line, and that is the line carrying the failure someone is
    looking for: a parser skips it, and skipping means uploading it unredacted. A
    byte pass cannot fail on it. And the per-host partitions the API cuts from
    this file are a byte-exact subsequence of it, which re-serialising would
    quietly stop being true of.

    In place, not a redacted copy: the unredacted bytes are on a volume the
    execution environment also mounts, so rewriting them shortens that window
    too. Atomic via `os.replace`, with the mode set at creation, so a failure
    leaves the original rather than a half-written file -- and so the temporary
    file is never briefly wider than 0600.
    """
    target = os.fspath(path)
    try:
        with open(target, "rb") as handle:
            data = handle.read()
    except OSError:
        # A configure that produced no events, or one that could not start.
        # Nothing to clean and nothing to refuse: `_put_file` skips a missing
        # file anyway.
        return True
    cleaned = _redact(data)
    if cleaned == data:
        return True
    tmp = f"{target}.redacting"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(cleaned)
        os.replace(tmp, target)
    except OSError as exc:
        # Deliberately not fatal and deliberately loud. Failing the configure
        # because its evidence could not be cleaned would be the reporting path
        # breaking the thing it reports on -- but a secret this could not remove
        # must not be uploaded, which is what the False says.
        logger.warning(
            "could not redact a captured artifact; it will not be uploaded",
            path=target,
            err=str(exc),
        )
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    logger.info("redacted a captured artifact before upload", path=target)
    return True


def _redact(buf: bytes) -> bytes:
    """Strip every registered secret from `buf`, by both mechanisms.

    Substrings first: a value long enough for that is also long enough that a
    boundary-matched short secret inside it would be a coincidence, and doing it
    the other way round could cut a long secret in half and leave the halves.

    One edge is accepted deliberately. The boundary guards treat the END of
    `buf` as a boundary, so a short secret finishing exactly at a chunk edge is
    redacted without seeing what follows. If the next chunk continued the token,
    that is an over-redaction of a few bytes of ordinary output. The other
    direction -- holding it back to look -- would mean not redacting it on this
    pass, and `flush` emits the carry at end of stream, so a truncated stream
    would emit the secret. Over-redacting a coincidence beats that.
    """
    for secret in _SECRETS:
        buf = buf.replace(secret, _REDACTED)
    pattern = _bounded_pattern()
    if pattern is not None:
        # A lambda, not `_REDACTED`: `sub` reads backslashes in a replacement as
        # group references. `[redacted]` has none today, which is exactly how
        # that becomes a surprise when the placeholder next changes.
        buf = pattern.sub(lambda _: _REDACTED, buf)
    return buf


redact = _redact


class StreamRedactor:
    """Redact a byte stream chunk by chunk, holding back a possible partial secret.

    One producer for the straddle logic, because the bytes now arrive from two
    places: a child this module starts, and the execution-environment agent's
    streamed HTTP body (#1972, #2154). A second copy of the carry/ceiling
    reasoning is a second thing to get wrong, and it fails silently -- a secret
    split across two chunks passes through unredacted and the log looks fine.

    How much of the tail to hold back between reads: a secret can STRADDLE a
    chunk boundary, and a per-chunk replace would miss exactly that case. So the
    tail holds back only the longest suffix that could be the START of a secret
    (#2145), which for ordinary output is nothing at all.

    Bytes are the wrong unit for this. With `bufsize=0` a `read()` is one syscall
    returning whatever is available, typically a single line, so holding a fixed
    `longest - 1` bytes meant a `tofu apply` emitting one ~50-byte "Still
    creating..." line every ten seconds went quiet for nearly three minutes --
    the log someone watches to find where a slow apply is stuck. An earlier fix
    cut at the last newline instead, but only while no registered secret
    contained one, so registering a multi-line secret (an SSH machine credential,
    #1933) reverted the whole run to the byte bound: measured, nothing emitted at
    all for two minutes. Matching on prefixes needs no newline assumption, so
    that condition is gone rather than widened.

    `ceiling` remains as the scan window and the bound on the carry, so one line
    far longer than any secret cannot grow it without limit. With no secrets
    registered -- every run on a deployment not using per-workspace cloud
    identity -- `feed` returns its chunk unexamined.
    """

    def __init__(self) -> None:
        self._carry = b""

    def feed(self, chunk: bytes) -> bytes:
        """The bytes safe to emit now, holding back a possible secret prefix."""
        if not _SECRETS and not _BOUNDED_SECRETS:
            return chunk
        buf = _redact(self._carry + chunk)
        # Read live, per chunk, rather than snapshotted once: `_redact` above
        # reads both sets live, so a snapshot here could redact a secret whose
        # PREFIX the split does not know to hold -- a straddle hole for exactly
        # that secret. Two reads of the same state or neither; a tuple and a max
        # over at most a handful of values is nothing against a 4 KB read.
        #
        # BOTH sets, because the straddle is a property of the bytes arriving in
        # pieces and has nothing to do with which matcher will claim them. A
        # carry computed over the substring set alone would hold nothing for a
        # short credential split across two reads, and the boundary matcher would
        # then never see it whole (#2477).
        secrets = tuple(_SECRETS | _BOUNDED_SECRETS)
        send, self._carry = _split_tail(buf, secrets=secrets, ceiling=_scan_ceiling(secrets))
        return send

    def flush(self) -> bytes:
        """The held-back tail.

        Emitted as-is and NOT re-redacted: the carry is only ever a slice of
        `_redact(carry + chunk)`, so every byte in it has already been through
        the redactor.
        """
        tail, self._carry = self._carry, b""
        return tail


def run(
    argv: list[str],
    *,
    log_file: str | None = None,
    child_grace_seconds: float = 25.0,
    tee_to_stdout: bool = True,
    env: dict[str, str] | None = None,
) -> ExecResult:
    """Run `argv` as a child process with signal forwarding.

    Args:
        argv: program + arguments. argv[0] should be an absolute path
            or already on PATH.
        log_file: if set, child's combined stdout/stderr is written
            here. Created if missing, truncated if present.
        child_grace_seconds: how long to wait after forwarding SIGINT
            before escalating to SIGKILL. Defaults to 25s — long
            enough for terraform's normal state-write cycle.
        tee_to_stdout: also write child output to our stdout so the
            kubelet log stream sees it.
        env: the child's environment *instead of* this process's, for a
            caller that must REMOVE a variable rather than only add one
            (`os.environ.update` cannot). The reserved-key filter below
            still applies to it, so this cannot be used to smuggle a
            `TP_*` value into a child.

    Returns ExecResult with the child's exit code.
    """
    state = _SignalState()
    state.child_grace_seconds = child_grace_seconds
    _install_handler(state)

    log_fh = None
    if log_file:
        log_fh = open(log_file, "wb", buffering=0)  # noqa: SIM115 — closed below

    # Scrub the platform's own plumbing out of the child's environment. The
    # orchestrator holds `TP_AUTH_TOKEN` — the run's runner token, which can
    # upload artifacts and state for this run — and without `env=` the engine
    # and every provider plugin it loads inherits it. A provider is third-party
    # code running against the operator's credentials by design; it has no
    # business also holding the token that writes this run's state.
    #
    # A SCRUB rather than an allowlist, deliberately: the engine legitimately
    # needs `PATH`, `HOME`, `TMPDIR`, every `TF_*`/`PULUMI_*`, the cloud
    # credential variables, and the proxy and CA-bundle variables that libraries
    # read from nowhere else. An allowlist would have to enumerate all of that
    # correctly and would break a deployment behind an egress proxy the first
    # time it missed one.
    source_env = os.environ if env is None else env
    child_env = {k: v for k, v in source_env.items() if not is_reserved_env_key(k)}

    proc = subprocess.Popen(  # noqa: S603 — argv is operator-supplied
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        env=child_env,
    )
    state.proc = proc

    try:
        assert proc.stdout is not None

        def _emit(data: bytes) -> None:
            if log_fh is not None:
                log_fh.write(data)
            if tee_to_stdout:
                try:
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                except (BrokenPipeError, OSError):
                    pass

        # Straddle handling lives in `StreamRedactor` -- one producer, because the
        # execution-environment agent's streamed body goes through the same logic
        # (#1972). Its docstring carries the reasoning and the two measurements
        # that shaped it.
        redactor = StreamRedactor()

        # Read child output a chunk at a time. Larger chunks reduce
        # syscall overhead vs. readline().
        while True:
            # Larger chunks reduce syscall overhead against readline().
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            send = redactor.feed(chunk)
            if send:
                _emit(send)
        if tail := redactor.flush():
            # The flush is load-bearing: without it the held-back tail is
            # dropped and the end of the log disappears. It is deliberately not
            # re-redacted -- see `StreamRedactor.flush`.
            _emit(tail)
    finally:
        if log_fh is not None:
            log_fh.close()

    rc = proc.wait()
    killed_by_watchdog = rc == -signal.SIGKILL or rc == 128 + signal.SIGKILL

    return ExecResult(
        exit_code=rc if rc >= 0 else 128 - rc,  # convert negative-rc to shell convention
        signalled=state.signalled,
        killed_by_watchdog=killed_by_watchdog,
    )


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        prog="python -m terrapod.runner.exec_subprocess",
        description="Run a child with SIGTERM-to-SIGINT forwarding + SIGKILL watchdog.",
    )
    parser.add_argument(
        "--log-file",
        help="Write combined stdout+stderr to this file in addition to teeing.",
    )
    parser.add_argument(
        "--child-grace-seconds",
        type=float,
        default=25.0,
        help="Seconds between forwarded SIGINT and escalation SIGKILL.",
    )
    parser.add_argument(
        "--no-tee",
        action="store_true",
        help="Don't tee child output to our stdout (useful for tests).",
    )
    # Everything after `--` is the child argv.
    if "--" in argv:
        ix = argv.index("--")
        own_args = argv[:ix]
        child_argv = argv[ix + 1 :]
    else:
        own_args = argv
        child_argv = []
    ns = parser.parse_args(own_args)
    return ns, child_argv


def main(argv: list[str] | None = None) -> int:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.dev.ConsoleRenderer(colors=False),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(20),
        cache_logger_on_first_use=True,
    )
    if argv is None:
        argv = sys.argv[1:]
    ns, child_argv = _parse_args(argv)
    if not child_argv:
        print(
            "exec_subprocess: missing child command (expected `... -- CMD [ARGS...]`)",
            file=sys.stderr,
        )
        return 2

    try:
        result = run(
            child_argv,
            log_file=ns.log_file,
            child_grace_seconds=ns.child_grace_seconds,
            tee_to_stdout=not ns.no_tee,
        )
    except FileNotFoundError as exc:
        # Surface a clearer message than the bare OSError.
        print(f"exec_subprocess: failed to launch {child_argv[0]}: {exc}", file=sys.stderr)
        return 127
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
