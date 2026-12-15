"""Listener identity — Secret-backed cert persistence with split-brain-safe rotation.

Identity model
--------------
One listener identity per Helm release / deployment. The listener-id, cert,
key, and CA cert all live in a single K8s Secret whose name is supplied via
`TERRAPOD_CREDENTIALS_SECRET_NAME` (Helm wires this to the listener
Deployment's fullname + `-credentials`) in the listener pod's own namespace.
Multiple pods of the same deployment share that identity — they all subscribe
to the same SSE channel, all heartbeat the same Redis key, and run-claim is
coordinated via the existing `SELECT … FOR UPDATE SKIP LOCKED` so duplicate
work doesn't happen.

Startup flow
------------
1. Try to read the Secret. If found, return that identity (the renewal loop
   will refresh the cert on the next cycle).
2. If absent, call `/agent-pools/join` with `TERRAPOD_JOIN_TOKEN` and write
   the response into a freshly-created Secret. If the create races (another
   pod beat us → 409 AlreadyExists) or the API rejects the join token
   because another pod already used it (`max_uses` exhausted), retry by
   re-reading the Secret with backoff — the winning pod is in the middle
   of writing it.

Renewal coordination
--------------------
At a per-pod splay-offset within the renewal window:
1. Re-read the Secret. If its cert is "recent enough" (would not itself need
   renewal yet from this pod's perspective), adopt it without calling
   `/renew`. This is what keeps cert renewal serial across the deployment in
   steady state.
2. Otherwise call `/renew`. On success, attempt to write the Secret with the
   `resourceVersion` we read at step 1 — optimistic CAS. On 409 conflict
   (another pod wrote first), drop our newly-issued cert and re-read the
   Secret to adopt theirs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from terrapod.api.prefixes import NATIVE_PREFIX

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from terrapod.config import RunnerConfig

from cryptography import x509

from terrapod.auth.listener_pop import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign_request,
)
from terrapod.logging_config import get_logger

logger = get_logger(__name__)


# Secret structure — keys inside data:
_K_TLS_CRT = "tls.crt"
_K_TLS_KEY = "tls.key"
_K_CA_CRT = "ca.crt"
_K_LISTENER_ID = "listener-id"
_K_POOL_ID = "pool-id"


@dataclass
class ListenerIdentity:
    """Active listener identity with the cert material currently in use."""

    listener_id: uuid.UUID
    name: str
    pool_id: uuid.UUID
    api_url: str
    certificate_pem: str
    private_key_pem: str
    ca_cert_pem: str
    secret_resource_version: str | None = None
    #: What the API asked us to send on subsequent requests (#2602). Empty means
    #: "send the certificate", which is what an API that does not advertise a mode
    #: wants and what every API accepts.
    #:
    #: Deliberately NOT persisted in the credentials Secret. That Secret's write
    #: path is split-brain-safe CAS over a fixed set of keys, and this value is
    #: cheap to re-learn: a restarted pod sends certificates until its next renewal
    #: -- at most half the certificate TTL -- which the API still accepts. Adding a
    #: key to that Secret to save thirty minutes of larger headers would be trading
    #: a real risk for a small one.
    cert_header_mode: str = ""


# ── Public entry point ──────────────────────────────────────────────


async def establish_identity(runner_config: RunnerConfig) -> ListenerIdentity:
    """Establish a listener identity for this pod. See module docstring.

    Non-sensitive identity inputs (name, API URL, namespace, credentials Secret
    name) come from the layered `RunnerConfig` (runners.yaml + env), not from
    os.environ. The join token itself stays an env secret (read in
    `_bootstrap_via_join_token`).
    """
    name = runner_config.listener_name
    api_url = runner_config.server_url or "http://localhost:8000"
    secret_name = _credentials_secret_name(name, runner_config.credentials_secret_name)
    namespace = _read_in_pod_namespace(runner_config.listener_namespace)

    secret = _read_secret(secret_name, namespace)
    if secret is not None:
        identity = _identity_from_secret(secret, name=name, api_url=api_url)
        logger.info(
            "Resumed identity from K8s Secret",
            listener_id=str(identity.listener_id),
            name=name,
            secret=f"{namespace}/{secret_name}",
        )
        return identity

    # No Secret yet — bootstrap via join token, possibly racing other pods.
    return await _bootstrap_via_join_token(name, api_url, secret_name, namespace)


async def rejoin_identity(
    runner_config: RunnerConfig, *, current: ListenerIdentity | None
) -> ListenerIdentity:
    """Re-join the pool, writing the credentials Secret only once a new identity exists.

    This replaces `clear_credentials_secret()` + `establish_identity()`, which
    destroyed the credential before obtaining its replacement. The invariant it
    now holds is the one the rest of this project already applies to a schema:
    **never contract before the replacement exists.**

    The old order was unsafe because `/join` can fail for a reason the listener
    cannot do anything about, and `_call_join` collapses *revoked*, *exhausted*
    and **expired** into one `_JoinTokenExhausted`. With
    `default_join_token_ttl_seconds: 3600` the bootstrap token is dead after an
    hour, so any listener alive longer than that holds one that cannot join --
    and the old order deleted a cert it still held in order to find that out.
    The consequences were asymmetric and both bad: the running pod kept its
    in-memory cert and merely went on being rejected, while **a pod restart then
    found no Secret, no usable token, and crash-looped** -- recoverable only by
    minting a fresh join token by hand. A Redis fingerprint flush made that the
    state of every pod in the fleet at once.

    Joining first costs nothing. The cert we hold is being rejected, so keeping
    it has no upside -- but it has no downside either, and on a failure the
    listener is left exactly where it was rather than somewhere worse.

    **A sibling's re-join is adopted rather than duplicated.** The Secret is
    read first, and a `resourceVersion` that has MOVED since the one we hold
    means another pod re-joined (or renewed) meanwhile, so we take its identity
    instead of spending a second join-token use -- which on a `max_uses: 1` pool
    is the difference between a recovered deployment and an unjoinable one. The
    comparison is against the version we hold, not merely "a Secret exists":
    without that we would adopt our own rejected cert and never join at all.

    On a lost CAS race the winner is adopted, exactly as the renewal loop does.
    """
    name = runner_config.listener_name
    api_url = runner_config.server_url or "http://localhost:8000"
    secret_name = _credentials_secret_name(name, runner_config.credentials_secret_name)
    namespace = _read_in_pod_namespace(runner_config.listener_namespace)

    held = current.secret_resource_version if current is not None else None
    secret = _read_secret(secret_name, namespace)
    if secret is not None and secret.metadata.resource_version != held:
        identity = _identity_from_secret(secret, name=name, api_url=api_url)
        logger.info(
            "Credentials Secret moved since ours was loaded; adopting it instead of re-joining",
            listener_id=str(identity.listener_id),
            name=name,
        )
        return identity

    join_token = os.environ.get("TERRAPOD_JOIN_TOKEN", "")
    if not join_token:
        raise RuntimeError(
            "TERRAPOD_JOIN_TOKEN is required to re-join after persistent auth failures. "
            "Create a join token via the API, store it in the listener's join-token "
            "Secret, and restart."
        )

    # Raises on every failure, and the Secret is still untouched when it does.
    data = await _call_join(api_url, join_token, name)

    try:
        if secret is None:
            written = _create_secret(
                secret_name,
                namespace,
                cert=data["certificate"],
                key=data["private_key"],
                ca=data["ca_certificate"],
                listener_id=uuid.UUID(data["listener_id"]),
                pool_id=uuid.UUID(data["pool_id"]),
            )
        else:
            written = _replace_secret(
                secret_name,
                namespace,
                cert=data["certificate"],
                key=data["private_key"],
                ca=data["ca_certificate"],
                listener_id=uuid.UUID(data["listener_id"]),
                pool_id=uuid.UUID(data["pool_id"]),
                resource_version=secret.metadata.resource_version,
            )
    except (_SecretConflict, _SecretAlreadyExists):
        winner = _read_secret(secret_name, namespace)
        if winner is None:
            raise RuntimeError(
                "Lost the CAS race on the credentials Secret and it then vanished; "
                "will retry on the next re-join."
            ) from None
        identity = _identity_from_secret(winner, name=name, api_url=api_url)
        logger.info(
            "Lost CAS race while re-joining; adopted the winner's identity",
            listener_id=str(identity.listener_id),
            name=name,
        )
        return identity

    identity = ListenerIdentity(
        listener_id=uuid.UUID(data["listener_id"]),
        name=name,
        pool_id=uuid.UUID(data["pool_id"]),
        api_url=api_url,
        certificate_pem=data["certificate"],
        private_key_pem=data["private_key"],
        ca_cert_pem=data["ca_certificate"],
        cert_header_mode=str(data.get("cert_header_mode", "")),
        secret_resource_version=written.metadata.resource_version,
    )
    logger.info(
        "Re-joined pool via token and wrote the credentials Secret",
        listener_id=str(identity.listener_id),
        name=name,
        pool_id=str(identity.pool_id),
    )
    return identity


# ── Secret I/O ──────────────────────────────────────────────────────


def _credentials_secret_name(listener_name: str, explicit: str = "") -> str:
    """Resolve the credentials Secret name.

    The chart sets `RunnerConfig.credentials_secret_name` (runners.yaml) to the
    Deployment fullname + `-credentials` so the Secret is tied to the Deployment
    lifecycle. Falls back to `{listener_name}-credentials` when unset
    (non-Helm deployments, local tests).
    """
    if explicit:
        return explicit
    return f"{listener_name}-credentials"


def _read_in_pod_namespace(fallback: str = "terrapod") -> str:
    """Read the pod's own namespace from the projected SA token mount.

    Falls back to `RunnerConfig.listener_namespace` (passed in) when the in-pod
    SA namespace file is unreadable (local dev / tests).
    """
    path = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return fallback


def _read_secret(name: str, namespace: str):
    """Return the V1Secret or None if it doesn't exist (404)."""
    from kubernetes.client.rest import ApiException

    api = _core_api()
    try:
        return api.read_namespaced_secret(name=name, namespace=namespace)
    except ApiException as e:
        if e.status == 404:
            return None
        raise


def _create_secret(
    name: str,
    namespace: str,
    *,
    cert: str,
    key: str,
    ca: str,
    listener_id: uuid.UUID,
    pool_id: uuid.UUID,
):
    """Create the credentials Secret. Raises 409 ApiException if it already exists."""
    from kubernetes import client as k8s

    api = _core_api()
    body = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(name=name, namespace=namespace),
        type="Opaque",
        string_data={
            _K_TLS_CRT: cert,
            _K_TLS_KEY: key,
            _K_CA_CRT: ca,
            _K_LISTENER_ID: str(listener_id),
            _K_POOL_ID: str(pool_id),
        },
    )
    return api.create_namespaced_secret(namespace=namespace, body=body)


def _replace_secret(
    name: str,
    namespace: str,
    *,
    cert: str,
    key: str,
    ca: str,
    listener_id: uuid.UUID,
    pool_id: uuid.UUID,
    resource_version: str | None,
):
    """Replace the Secret with optimistic concurrency on resource_version.

    If `resource_version` is provided and stale, the K8s API returns 409
    Conflict — caller must re-read and adopt the winner's cert. If None,
    the replace is unconditional (used after a successful CAS conflict
    where we explicitly want last-writer-wins).
    """
    from kubernetes import client as k8s

    api = _core_api()
    body = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(
            name=name,
            namespace=namespace,
            resource_version=resource_version,
        ),
        type="Opaque",
        string_data={
            _K_TLS_CRT: cert,
            _K_TLS_KEY: key,
            _K_CA_CRT: ca,
            _K_LISTENER_ID: str(listener_id),
            _K_POOL_ID: str(pool_id),
        },
    )
    return api.replace_namespaced_secret(name=name, namespace=namespace, body=body)


def _core_api():
    """Get the K8s CoreV1Api, lazily initializing the client if needed."""
    from terrapod.runner.job_manager import _get_core_api

    return _get_core_api()


# ── Secret → identity ───────────────────────────────────────────────


def _decode_data_field(secret, key: str) -> str:
    """Read a field from a V1Secret's data, base64-decoded."""
    raw = (secret.data or {}).get(key, "")
    if not raw:
        raise KeyError(f"Secret missing required field: {key}")
    return base64.b64decode(raw).decode()


def _identity_from_secret(secret, *, name: str, api_url: str) -> ListenerIdentity:
    """Convert a V1Secret to a ListenerIdentity."""
    return ListenerIdentity(
        listener_id=uuid.UUID(_decode_data_field(secret, _K_LISTENER_ID)),
        name=name,
        pool_id=uuid.UUID(_decode_data_field(secret, _K_POOL_ID)),
        api_url=api_url,
        certificate_pem=_decode_data_field(secret, _K_TLS_CRT),
        private_key_pem=_decode_data_field(secret, _K_TLS_KEY),
        ca_cert_pem=_decode_data_field(secret, _K_CA_CRT),
        secret_resource_version=secret.metadata.resource_version,
    )


# ── Bootstrap (join token) ──────────────────────────────────────────


async def _bootstrap_via_join_token(
    name: str, api_url: str, secret_name: str, namespace: str
) -> ListenerIdentity:
    """Initial join: try `/agent-pools/join`, write the Secret, retry-read on race.

    Possible failure modes when N pods bootstrap simultaneously with a
    `max_uses=2` token: the first 2 pods succeed at /join, the 3rd+ get
    "max uses exceeded". Either way, the Secret should appear shortly —
    the winner writes it as part of their bootstrap. Losers keep
    re-reading the Secret with backoff until it appears.
    """
    join_token = os.environ.get("TERRAPOD_JOIN_TOKEN", "")
    if not join_token:
        raise RuntimeError(
            "TERRAPOD_JOIN_TOKEN is required for initial bootstrap (no Secret found). "
            "Create a join token via the API, store it in the listener's join-token "
            "Secret, and restart."
        )

    # Bound the time we'll wait for either a successful /join or for
    # another pod's Secret to appear.
    max_attempts = 12  # ~ 1 + 2 + 4 + 8 ... capped at 30 → ~3 min total
    backoff = 1.0

    for attempt in range(max_attempts):
        # Always re-check the Secret first — another pod may have raced ahead
        # since our last attempt.
        secret = _read_secret(secret_name, namespace)
        if secret is not None:
            identity = _identity_from_secret(secret, name=name, api_url=api_url)
            logger.info(
                "Adopted credentials Secret written by another pod",
                listener_id=str(identity.listener_id),
                name=name,
            )
            return identity

        # No Secret yet. Try /join.
        try:
            data = await _call_join(api_url, join_token, name)
        except _JoinTokenExhausted:
            # Another pod consumed the token's last use. The winner is
            # writing the Secret — keep polling.
            wait = min(backoff * (2**attempt), 30)
            logger.info(
                "Join token exhausted; another pod is winning. Re-reading Secret.",
                attempt=attempt + 1,
                wait_seconds=wait,
            )
            await asyncio.sleep(wait)
            continue
        except _JoinTransient as e:
            # API not yet available, network blip, etc. Plain retry.
            wait = min(backoff * (2**attempt), 30)
            logger.warning(
                "Transient /join failure, retrying",
                attempt=attempt + 1,
                wait_seconds=wait,
                error=str(e),
            )
            await asyncio.sleep(wait)
            continue

        # /join succeeded — write the Secret. If another pod beat us to
        # writing it (their /join also succeeded; max_uses>=2 makes this
        # possible), adopt theirs and discard our cert. The losing cert
        # remains valid until expiry but is unused.
        try:
            secret = _create_secret(
                secret_name,
                namespace,
                cert=data["certificate"],
                key=data["private_key"],
                ca=data["ca_certificate"],
                listener_id=uuid.UUID(data["listener_id"]),
                pool_id=uuid.UUID(data["pool_id"]),
            )
        except _SecretAlreadyExists:
            secret = _read_secret(secret_name, namespace)
            if secret is None:
                # Should be impossible — we just hit AlreadyExists.
                continue
            identity = _identity_from_secret(secret, name=name, api_url=api_url)
            logger.info(
                "Lost CAS race on Secret create; adopted winner's identity",
                listener_id=str(identity.listener_id),
                name=name,
            )
            return identity

        identity = ListenerIdentity(
            listener_id=uuid.UUID(data["listener_id"]),
            name=name,
            pool_id=uuid.UUID(data["pool_id"]),
            api_url=api_url,
            certificate_pem=data["certificate"],
            private_key_pem=data["private_key"],
            cert_header_mode=str(data.get("cert_header_mode", "")),
            ca_cert_pem=data["ca_certificate"],
            secret_resource_version=secret.metadata.resource_version,
        )
        logger.info(
            "Joined pool via token, wrote credentials Secret",
            listener_id=str(identity.listener_id),
            name=name,
            pool_id=str(identity.pool_id),
        )
        return identity

    raise RuntimeError(
        f"Failed to establish listener identity after {max_attempts} attempts. "
        "Either the API is unreachable or the join token is invalid."
    )


# ── Renewal ─────────────────────────────────────────────────────────


def cert_not_after(cert_pem: str) -> datetime:
    """Return the not-after timestamp on a PEM-encoded cert."""
    return x509.load_pem_x509_certificate(cert_pem.encode()).not_valid_after_utc


def pod_splay_seconds(pod_name: str = "", max_splay: int = 30) -> int:
    """Deterministic 0..max_splay-1 splay value derived from pod name.

    The splay offsets each pod's renewal trigger so simultaneous pod
    starts don't all hit `/renew` at the same instant; combined with
    the optimistic CAS on the Secret, this means only one renewal
    actually goes through per cycle in steady state.
    """
    src = pod_name or os.environ.get("POD_NAME", "") or os.environ.get("HOSTNAME", "")
    if not src:
        return 0
    digest = hashlib.sha256(src.encode()).digest()
    return int.from_bytes(digest[:2], "big") % max_splay


async def renew_loop(
    identity_holder,
    *,
    secret_name: str,
    namespace: str,
    cert_validity_seconds: int,
    splay_seconds: int,
    on_cert_rejected: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    """Keep `identity_holder.identity` fresh.

    `identity_holder` exposes a mutable `identity: ListenerIdentity` that
    other listener loops read. We update it in place (well, replace it)
    when we adopt a fresher cert from the Secret or successfully renew.

    Step 1 of each cycle: re-read the Secret. If its cert has more remaining
    life than our renewal threshold, adopt it without calling `/renew`. This
    serializes renewal across pods — first pod to renew wins; the others
    pick it up here.

    Step 2: if the Secret cert is stale (or matches ours), we are the
    renewer. Call `/renew`, then write the new cert with `resourceVersion`
    CAS. On 409, drop the cert we just got and adopt the Secret's instead.
    """
    threshold = cert_validity_seconds // 2 + splay_seconds
    skew = 30  # seconds

    while True:
        cert = identity_holder.identity
        try:
            expires = cert_not_after(cert.certificate_pem)
        except Exception as e:
            logger.error("Cannot parse current cert; sleeping 60s", error=str(e))
            await asyncio.sleep(60)
            continue

        remaining = (expires - datetime.now(UTC)).total_seconds()
        time_until_renewal = remaining - threshold

        if time_until_renewal > 0:
            await asyncio.sleep(time_until_renewal)
            continue

        # ── Step 1: maybe another pod already renewed
        secret = _read_secret(secret_name, namespace)
        if secret is not None:
            try:
                secret_cert_pem = _decode_data_field(secret, _K_TLS_CRT)
                secret_remaining = (
                    cert_not_after(secret_cert_pem) - datetime.now(UTC)
                ).total_seconds()
            except Exception:
                secret_remaining = -1
            if secret_remaining > threshold + skew:
                # Adopt the freshly-renewed cert and skip /renew.
                identity_holder.identity = _identity_from_secret(
                    secret, name=cert.name, api_url=cert.api_url
                )
                logger.debug(
                    "Adopted fresher cert from Secret; skipping /renew",
                    secret_remaining_seconds=int(secret_remaining),
                )
                continue
            current_resource_version = secret.metadata.resource_version
        else:
            current_resource_version = None

        # ── Step 2: we're the renewer
        try:
            new_cert = await _call_renew_with_retries(cert)
        except _CertRejected as e:
            # The API has refused this cert outright, so there is nothing to
            # retry. `on_cert_rejected` is the listener, which owns the re-join
            # because it must also rebuild its HTTP clients against the new
            # identity; it applies the same threshold the SSE path does. With
            # no reporter wired, fall through to the bounded sleep so this
            # function stays usable on its own.
            rejoined = False
            if on_cert_rejected is not None:
                rejoined = await on_cert_rejected()
            if rejoined:
                continue  # identity_holder.identity is new -- re-read it
            sleep_for = min(max(remaining, 0), 60) + 30
            logger.warning(
                "Renewal rejected; will retry",
                error=str(e),
                sleep_seconds=int(sleep_for),
            )
            await asyncio.sleep(sleep_for)
            continue
        if new_cert is None:
            # Genuinely transient (rate limit, 5xx, network). The Secret may
            # still hold a valid-ish cert; keep using it and try again on the
            # next cycle. Sleep a bounded interval — never go negative when
            # we're already past expiry, and never burn-loop on rate limits.
            sleep_for = min(max(remaining, 0), 60) + 30
            logger.warning(
                "Renewal failed after retries; will retry",
                sleep_seconds=int(sleep_for),
            )
            await asyncio.sleep(sleep_for)
            continue

        try:
            secret = _replace_secret(
                secret_name,
                namespace,
                cert=new_cert["certificate"],
                key=new_cert["private_key"],
                ca=new_cert["ca_certificate"],
                listener_id=cert.listener_id,
                pool_id=cert.pool_id,
                resource_version=current_resource_version,
            )
            identity_holder.identity = ListenerIdentity(
                listener_id=cert.listener_id,
                name=cert.name,
                pool_id=cert.pool_id,
                api_url=cert.api_url,
                certificate_pem=new_cert["certificate"],
                private_key_pem=new_cert["private_key"],
                ca_cert_pem=new_cert["ca_certificate"],
                secret_resource_version=secret.metadata.resource_version,
            )
            logger.info("Renewed listener cert; wrote Secret")
        except _SecretConflict:
            # Lost CAS race — another pod wrote first. Drop our cert,
            # adopt theirs.
            secret = _read_secret(secret_name, namespace)
            if secret is not None:
                identity_holder.identity = _identity_from_secret(
                    secret, name=cert.name, api_url=cert.api_url
                )
                logger.info("Lost renewal CAS race; adopted other pod's cert")
            else:
                # Secret vanished — extremely unusual. Sleep and retry next loop.
                logger.warning("Secret disappeared mid-renewal; will retry shortly")
                await asyncio.sleep(5)


# ── HTTP helpers ────────────────────────────────────────────────────


class _CertRejected(Exception):
    """Raised when /renew answers 401/403 — the API will not accept this cert.

    Distinct from a transient failure on purpose. Both outcomes used to be the
    same `None`, while this module's own docstring said the caller could
    "decide whether to fall back to join token" — a decision the caller could
    not make, because it could not tell the two apart. So the documented
    fallback never happened and a rejected cert retried for ever.
    """


class _JoinTokenExhausted(Exception):
    """Raised when /join returns 401/403 because max_uses is exhausted."""


class _JoinTransient(Exception):
    """Raised on transient /join failures (5xx, network)."""


class _SecretAlreadyExists(Exception):
    """Raised on Secret create returning 409 AlreadyExists."""


class _SecretConflict(Exception):
    """Raised on Secret replace returning 409 Conflict (stale resourceVersion)."""


async def _call_join(api_url: str, join_token: str, name: str) -> dict:
    import httpx

    from terrapod.http_retry import arequest_with_retry

    async with httpx.AsyncClient(base_url=api_url, timeout=30) as client:
        # Pool join creates a listener row — leave non-idempotent (default) so a
        # delivered-but-timed-out join isn't retried into a duplicate registration.
        # Only a connect-class error (request provably never reached the API) is
        # retried by the helper.
        r = await arequest_with_retry(
            client,
            "POST",
            f"{NATIVE_PREFIX}/agent-pools/join",
            json={"join_token": join_token, "name": name},
        )
    if r.status_code in (401, 403):
        # Token revoked / expired / max_uses exhausted
        raise _JoinTokenExhausted(r.text)
    if r.status_code >= 500 or r.status_code == 0:
        raise _JoinTransient(f"{r.status_code}: {r.text}")
    if r.status_code >= 400:
        raise RuntimeError(f"/join failed: {r.status_code}: {r.text}")
    return r.json()["data"]


def certificate_fingerprint(cert_pem: str) -> str:
    """SHA-256 of the certificate's DER, hex — the server's own fingerprint form.

    Must agree exactly with `auth.ca.get_certificate_fingerprint`, which is
    `cert.fingerprint(hashes.SHA256()).hex()`. Returns "" on an unparseable PEM so a
    caller can fall back to sending the certificate, which every API accepts; raising
    here would take down a long-lived loop over a header choice.
    """
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        return x509.load_pem_x509_certificate(cert_pem.encode()).fingerprint(hashes.SHA256()).hex()
    except Exception:
        return ""


def auth_identity_header(identity: ListenerIdentity) -> dict[str, str]:
    """The one header that says who we are: a fingerprint if the API asked, else the cert.

    Shared by the renew call here and by the listener's own request signing, because
    two copies of "which identity header do we send" is how the renewal path comes to
    disagree with every other request — and renewal is the one call that must work, or
    the listener falls back to a join token and re-registers under a fresh name.
    """
    if not identity.certificate_pem:
        return {}
    if getattr(identity, "cert_header_mode", "") == "fingerprint":
        fp = certificate_fingerprint(identity.certificate_pem)
        if fp:
            return {"X-Terrapod-Client-Cert-Fingerprint": fp}
    return {"X-Terrapod-Client-Cert": base64.b64encode(identity.certificate_pem.encode()).decode()}


async def _call_renew_with_retries(identity: ListenerIdentity) -> dict | None:
    """Try `/listeners/{id}/renew` up to 3 times with backoff.

    Returns the new cert dict on success, or None if every attempt failed for
    a transient reason (rate limit, 5xx, network).

    A 401 is *not* retried and raises `_CertRejected`: the API has refused this
    cert outright, so retrying it is futile — an expired cert in particular can
    never renew itself — and the caller must re-join instead. Returning None
    for both is what made that distinction unexpressible.

    A **403 is retried**, not treated as a rejection: no reachable API path
    emits one here, so it can only come from an intermediary. See the branch
    below for the measurement.
    """
    import httpx

    identity_header = auth_identity_header(identity)
    renew_path = f"{NATIVE_PREFIX}/listeners/listener-{identity.listener_id}/renew"
    backoff = 1.0
    for attempt in range(3):
        # Signed INSIDE the loop: the nonce is single-use, so headers built once
        # and reused would have attempts 2 and 3 rejected as replays. That would
        # be quiet and bad — a 401 here is deliberately not retried and returns
        # None, so the caller falls back to the join token and the listener
        # re-registers under a fresh name on every renewal cycle.
        headers = dict(identity_header)
        key_pem = getattr(identity, "private_key_pem", "")
        if key_pem:
            import secrets as _secrets
            import time as _time

            try:
                _ts = str(int(_time.time()))
                _nonce = _secrets.token_urlsafe(24)
                headers[TIMESTAMP_HEADER] = _ts
                headers[NONCE_HEADER] = _nonce
                headers[SIGNATURE_HEADER] = sign_request(key_pem, "POST", renew_path, _ts, _nonce)
            except Exception as exc:
                # An unusable stored key must not raise out of here. This function's
                # contract is "the new cert, or None if every attempt failed", and the
                # caller answers None by falling back to the join token — which is
                # exactly the right recovery for a corrupt key, because re-joining
                # issues a fresh one. Raising instead would turn a self-healing case
                # into a crash loop.
                logger.warning(
                    "Could not sign the renewal; sending unsigned, which the API will "
                    "refuse if it requires proof of possession",
                    error=str(exc),
                )
                for h in (TIMESTAMP_HEADER, NONCE_HEADER, SIGNATURE_HEADER):
                    headers.pop(h, None)
        try:
            async with httpx.AsyncClient(base_url=identity.api_url, timeout=30) as client:
                # This function already owns a bounded retry loop (3 attempts with
                # backoff + renew-specific dispatch: 429 Retry-After, 401 → give
                # up, 200 → adopt new cert). Don't wrap the call in the shared retry
                # helper too — that would nest retries (3×3). The outer loop here is
                # this client call's retry.
                r = await client.post(renew_path, headers=headers)
            if r.status_code == 200:
                return r.json()["data"]
            if r.status_code == 401:
                logger.warning(
                    "Renew rejected by API — cert may be revoked or listener gone",
                    status=r.status_code,
                    body=r.text[:200],
                )
                raise _CertRejected(f"renew returned {r.status_code}")
            # A 403 is deliberately NOT a certificate rejection, and this used
            # to be `in (401, 403)`.
            #
            # Measured against the route: `get_listener_identity` answers 401
            # for every authentication failure and never 403, and the renew
            # handler's only 403 is "Certificate does not match the listener id
            # in the path" — which the listener cannot provoke, because it
            # builds that path from its own `identity.listener_id`. So every
            # 403 a listener can actually observe on this endpoint originates
            # OUTSIDE the API: an ingress, a WAF, a service mesh, an auth
            # sidecar.
            #
            # Treating one as a rejection deleted the credentials Secret and
            # spent a join-token use on what is an infrastructure error against
            # a cert that is still perfectly valid — on a `max_uses: 1` pool,
            # unrecoverably. Falling through retries it instead, which is what
            # a transient proxy failure deserves.
            if r.status_code == 403:
                logger.warning(
                    "Renew returned 403; treating as transient rather than a "
                    "certificate rejection (no API path emits 403 here)",
                    status=r.status_code,
                    body=r.text[:200],
                    attempt=attempt + 1,
                )
            # 429 deserves a longer wait — rate limits are per-minute so 1s
            # backoff just hot-loops. Honor Retry-After if present.
            if r.status_code == 429:
                retry_after = r.headers.get("Retry-After")
                wait = float(retry_after) if retry_after and retry_after.isdigit() else 30.0
                logger.warning("Renew rate-limited", attempt=attempt + 1, wait_seconds=wait)
                await asyncio.sleep(wait)
                continue
            # 5xx / other — fall through to retry
            logger.warning("Renew transient failure", status=r.status_code, attempt=attempt + 1)
        except httpx.HTTPError as e:
            logger.warning("Renew network error", error=str(e), attempt=attempt + 1)
        await asyncio.sleep(backoff)
        backoff *= 2
    return None


# Bridge K8s ApiException → our typed exceptions so callers don't import kubernetes
def _wrap_k8s_errors(fn):
    def wrapper(*args, **kwargs):
        from kubernetes.client.rest import ApiException

        try:
            return fn(*args, **kwargs)
        except ApiException as e:
            if e.status == 409:
                if "AlreadyExists" in str(e.body or ""):
                    raise _SecretAlreadyExists(str(e)) from e
                raise _SecretConflict(str(e)) from e
            raise

    return wrapper


_create_secret = _wrap_k8s_errors(_create_secret)
_replace_secret = _wrap_k8s_errors(_replace_secret)
