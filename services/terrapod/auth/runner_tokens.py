"""Runner token generation and verification (HMAC-SHA256, stateless).

Short-lived tokens for runner Jobs to authenticate API calls (binary cache,
provider mirror, artifact upload/download). Reuses the signing key derivation
pattern from run_task_service.py.

Two formats, and both are accepted for ever:

    runtok:{run_id}:{phase}:{ttl}:{timestamp}:{hmac_signature}   (current)
    runtok:{run_id}:{ttl}:{timestamp}:{hmac_signature}           (no phase claim)

The phase claim (GHSA-xmrf-hxq9-m59m) is what stops a plan-phase token driving an
apply-phase endpoint, and per-workspace cloud identity (#1901) depends on it: the
federation-token mint endpoint takes the phase from the presented token rather
than from a request field, so a plan-phase runner cannot ask for the apply
identity. It is **additive on the wire**: a listener that does not
send a phase when it mints a token gets the older five-field form, which verifies
exactly as before and carries no phase — so a listener image lagging the API
keeps working, and the endpoints that check a phase skip the check rather than
refusing. Absence means "this token makes no claim", never "this token claims the
wrong phase".

The phase travels INSIDE the signed message, so whoever holds the token cannot
edit it — which is the only reason it is worth anything. Field count is what
distinguishes the two forms: a phase is a word and a TTL is digits, but counting
fields does not depend on that staying true.

Run state is NOT checked here. This module stays pure signature arithmetic with
no I/O; whether the run is still live is
``terrapod.auth.runner_token_state.is_run_token_usable``, called from the auth
path beside the verify.
"""

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass

from terrapod.auth.token_signing import get_token_signing_key
from terrapod.logging_config import get_logger

logger = get_logger(__name__)

#: The phases a Job runs, and so the only values a token may claim. One Job runs
#: one phase (`TP_PHASE`, taken from the listener's own `phase`), which is what
#: makes a per-phase token meaningful.
# A configure is a third phase a runner token can be scoped to (#1988). Worth
# knowing what the closed pair used to mean: a token claiming anything else was
# treated as INVALID rather than refused, so a `configure` token did not fail
# with a clear reason -- it failed as though it were forged.
RUNNER_PHASES: frozenset[str] = frozenset({"plan", "apply", "configure", "compare", "deploy"})


@dataclass(frozen=True)
class RunnerTokenClaims:
    """What a verified runner token asserts.

    ``phase`` is None for a token minted without one — see the module docstring.
    Callers MUST read that as "no claim" and fall through, not as a mismatch.
    """

    run_id: str
    phase: str | None


def _get_signing_key() -> bytes:
    """Get the stable HMAC signing key (dedicated secret, or DB-URL fallback)."""
    return get_token_signing_key()


def _effective_max_ttl(configured: int) -> int:
    """The cap to clamp a requested TTL against. Never unbounded.

    A non-positive `max_token_ttl_seconds` used to mean NO CAP -- the clamp was
    `if max_ttl > 0 and ttl > max_ttl` -- so `0` minted a token of whatever
    lifetime the caller asked for. A runner token reads and writes the run's
    artifacts and state, and since per-workspace cloud identity it also converts
    into the workspace's federated cloud credentials, so an unbounded one is not
    a configuration an operator should be able to express by accident.

    `0` now means "use the shipped default", read off the model's own field so
    there is no second copy of the number to drift. An operator who genuinely
    wants a long cap sets a large value explicitly, which is a readable choice
    where a magic zero was not.
    """
    if configured > 0:
        return configured
    from terrapod.config import RunnerConfig

    default = RunnerConfig.model_fields["max_token_ttl_seconds"].default
    logger.warning(
        "max_token_ttl_seconds is not positive; using the default cap rather than "
        "minting an unbounded runner token",
        configured=configured,
        using=default,
    )
    return int(default)


def _sign(message: str) -> str:
    return hmac.new(_get_signing_key(), message.encode(), hashlib.sha256).hexdigest()


def generate_runner_token(
    run_id: str | uuid.UUID,
    ttl: int = 3600,
    *,
    phase: str | None = None,
) -> str:
    """Generate an HMAC-SHA256 runner token.

    Args:
        run_id: The run UUID this token is scoped to.
        ttl: Requested TTL in seconds. Clamped to max_token_ttl_seconds.
        phase: The Job phase the token may act in (``plan`` or ``apply``).
            Omitted — or anything not in ``RUNNER_PHASES`` — mints the older
            form with no phase claim, which every endpoint still accepts.

    Returns:
        ``runtok:{run_id}:{phase}:{ttl}:{ts}:{sig}``, or the five-field form
        without a phase.
    """
    from terrapod.config import load_runner_config

    config = load_runner_config()
    max_ttl = _effective_max_ttl(config.max_token_ttl_seconds)
    if ttl > max_ttl:
        ttl = max_ttl

    rid = str(run_id)
    ts = str(int(time.time()))
    if phase in RUNNER_PHASES:
        msg = f"runtok:{rid}:{phase}:{ttl}:{ts}"
        return f"{msg}:{_sign(msg)}"
    msg = f"runtok:{rid}:{ttl}:{ts}"
    return f"{msg}:{_sign(msg)}"


def verify_runner_token_claims(token: str) -> RunnerTokenClaims | None:
    """Verify a runner token and return its claims, or None.

    None for an invalid, expired or tampered token. Both wire forms are accepted;
    the five-field one yields ``phase=None``.
    """
    if not token.startswith("runtok:"):
        return None

    parts = token.split(":")
    phase: str | None
    if len(parts) == 6:
        _, run_id, phase, ttl_str, ts_str, sig = parts
        if phase not in RUNNER_PHASES:
            # Claiming a phase no Job runs. Refuse rather than drop the claim:
            # dropping it would turn an unknown phase into "no claim", and so
            # into a token every phase-checked endpoint accepts.
            return None
        signed = f"runtok:{run_id}:{phase}:{ttl_str}:{ts_str}"
    elif len(parts) == 5:
        _, run_id, ttl_str, ts_str, sig = parts
        phase = None
        signed = f"runtok:{run_id}:{ttl_str}:{ts_str}"
    else:
        return None

    try:
        ts = int(ts_str)
        ttl = int(ttl_str)
    except (ValueError, TypeError):
        return None

    # Check expiry
    if time.time() > ts + ttl:
        return None

    # Verify HMAC
    if not hmac.compare_digest(sig, _sign(signed)):
        return None

    return RunnerTokenClaims(run_id=run_id, phase=phase)


def verify_runner_token(token: str) -> str | None:
    """Verify a runner token and return the run_id if valid.

    Returns None if the token is invalid, expired, or tampered with. Kept beside
    ``verify_runner_token_claims`` for the callers that only need to know whether
    a credential is a runner token at all (rate-limit bucketing).
    """
    claims = verify_runner_token_claims(token)
    return claims.run_id if claims is not None else None


def warn_about_phase_token_budget() -> None:
    """Warn when a Job may outlive the token it is given (#2526).

    A configure Job is allowed `configure_timeout_minutes`; its token is capped
    by `max_token_ttl_seconds`. Where the cap is the smaller of the two, a
    configure that runs past it finishes with a dead token and every upload it
    makes at exit answers 401 -- the log, the per-host event stream, the
    oversized-payload sidecar, and the resource profile that also carries why
    the run failed. The run is still marked errored correctly, by the listener,
    so nothing about the failure is loud.

    **A warning rather than a refusal**, and that is deliberate: the
    combination WORKS. Short configures are unaffected and long ones still run
    and still change their hosts -- what they lose is their evidence. A refusal
    here would be a refusal at import of `terrapod.config`, i.e. every API
    replica in CrashLoopBackOff, which is a far worse answer to a
    configuration that is merely lossy.

    Called from the lifespan rather than from `config.py`, which imports
    nothing from Terrapod and runs before logging is configured.
    """
    from terrapod.config import load_runner_config, runner_token_ttl_for_job

    try:
        config = load_runner_config()
        needed = runner_token_ttl_for_job(
            config.configure_timeout_minutes, config.termination_grace_period_seconds
        )
        cap = _effective_max_ttl(config.max_token_ttl_seconds)
    except Exception as exc:  # noqa: BLE001 — see below
        # The only new way this could refuse a startup, so it does not. A
        # `runners.yaml` the model cannot build is a real problem and every
        # other reader of it reports that on its own path; a warning about a
        # budget is not the place to turn it into a CrashLoopBackOff.
        logger.warning(
            "could not check whether a configure may outlive its runner token",
            error=str(exc),
        )
        return
    if needed <= cap:
        return
    logger.warning(
        "runners.maxTokenTTLSeconds is below the longest configure this "
        "deployment permits, so a configure that runs past the cap will lose "
        "its log, its per-host events and its resource profile when its token "
        "expires mid-run. Raise maxTokenTTLSeconds to at least the needed "
        "value, or lower configureTimeoutMinutes.",
        max_token_ttl_seconds=cap,
        configure_timeout_minutes=config.configure_timeout_minutes,
        needed_seconds=needed,
    )
