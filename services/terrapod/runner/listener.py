"""Runner listener — stateless fire-and-forget Job launcher with SSE + polling.

Entrypoint: python -m terrapod.runner.listener

The listener:
1. Establishes identity (join pool via token exchange)
2. Starts heartbeat loop (every 60s)
3. Connects to the API via SSE for event-driven work
4. Runs a polling fallback loop (every 30s) alongside SSE
5. On run_available: claims run, launches K8s Job, reports Job name — DONE
6. On check_job_status: queries K8s, POSTs result back
7. On stream_logs: reads pod logs, PUTs log bytes back
8. On cancel_job: deletes K8s Job
9. Serves /health and /ready HTTP endpoints for K8s probes

SSE provides sub-second responsiveness for run claiming. The polling
fallback ensures bounded worst-case latency (~30s) even if SSE is
disrupted by proxies, CDNs, or network interruptions.

The listener holds ZERO run state. If it dies, another listener in the
pool can answer Job status queries. The API reconciler owns all run
lifecycle state transitions.
"""

import asyncio
import base64
import json
import os
import secrets
import signal
import time

import httpx

from terrapod.api.prefixes import NATIVE_PREFIX
from terrapod.auth.listener_pop import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign_request,
)
from terrapod.config import load_runner_config, runner_token_ttl_for_job
from terrapod.http_retry import arequest_with_retry
from terrapod.logging_config import configure_logging, get_logger
from terrapod.runner.job_template import run_object_slug

logger = get_logger(__name__)

#: Deadline for one drain pass. Generous -- a pass may legitimately launch
#: `max_concurrent` Jobs, each several API and Kubernetes round trips -- because
#: its job is only to stop a HUNG call holding the admission lock for ever, not
#: to bound normal work.
_DRAIN_TIMEOUT_SECONDS = 600

# Shutdown flag
_shutdown = asyncio.Event()

#: Authoritative auth rejections before `_rejoin` fires. Not 1: a single 401
#: can be a flap, and a re-join consumes a join-token use.
_REJOIN_THRESHOLD = 3

#: Floor on the interval between re-join ATTEMPTS. The threshold above debounces
#: the first one; this bounds the rest, because the failure counter survives a
#: failed re-join on purpose and would otherwise let every later rejection spend
#: another join-token use.
_REJOIN_MIN_INTERVAL_SECONDS = 60.0

# SSE tuning lives on RunnerConfig (sse_read_timeout / sse_max_age), layered
# from runners.yaml + env. The listener reads them via self._sse_read_timeout /
# self._sse_max_age (set in __init__) rather than module-level env constants.
#
# - read watchdog (sse_read_timeout): the API sends a keepalive comment every
#   1s, so silence longer than this means the stream has gone quiet even though
#   the TCP socket is open (API-side Redis pubsub detached, proxy buffering).
# - mandatory reconnect (sse_max_age): even a healthy connection is rebuilt at
#   this interval so no stale subscription state survives forever.


class RunnerListener:
    """Stateless Job launcher — ARC-pattern controller."""

    def __init__(self):
        self.identity = None
        # Single layered config object (defaults → runners.yaml → env) — the
        # listener reads ALL its non-sensitive settings from here, never from
        # os.environ. Only secrets (join token) + runtime values (POD_NAME)
        # remain as Deployment env (read at their point of use).
        self.runner_config = load_runner_config()
        self._heartbeat_interval = self.runner_config.heartbeat_interval
        self._max_concurrent = self.runner_config.max_concurrent
        self._health_port = self.runner_config.health_port
        self._sse_retry_interval = self.runner_config.sse_retry_interval
        self._poll_interval = self.runner_config.poll_interval
        self._sse_read_timeout = self.runner_config.sse_read_timeout
        self._sse_max_age = self.runner_config.sse_max_age
        self._identity_ready = False
        # Authoritative auth rejections since the last successful connection or
        # re-join. Shared by the SSE loop and the renewal loop because both
        # learn the same fact -- the API no longer accepts this cert -- and
        # there must be exactly one re-join trigger between them.
        self._auth_failures = 0
        # `_rejoin` WRITES OVER the credentials Secret -- it does not delete it,
        # and this comment said "deletes" until #2425 §5.1. The order reversed in
        # the same range (`rejoin_identity` joins BEFORE touching the Secret, so
        # a failed join leaves the listener where it was), and both this comment
        # and the one at the counter below were added two days before that.
        #
        # It has two reporters, so it is serialised. The generation counter lets
        # a caller that waited on the lock see that someone else already
        # re-joined and skip, rather than burning a second join-token use for
        # nothing.
        self._rejoin_lock = asyncio.Lock()
        self._rejoin_generation = 0
        #: Monotonic clock of the last re-join ATTEMPT, successful or not, so the
        #: rate is bounded even though the failure counter deliberately survives a
        #: failed one. 0.0 means never attempted.
        self._last_rejoin_attempt = 0.0
        self._last_heartbeat_at: float | None = None
        self._active_launches = 0  # count of concurrent launch operations
        #: Serialises the drain loop. Every SSE event is dispatched as its own
        #: task and the API publishes one `run_available` per queued run, so a
        #: burst starts one drain pass per run; each used to read occupancy and
        #: admit against it independently, walking straight through
        #: `max_concurrent` (#2399). Concurrent passes buy nothing — one pass
        #: already drains the whole backlog (#750).
        self._drain_lock = asyncio.Lock()
        #: Set by every `run_available`; a wakeup arriving mid-drain makes the
        #: holder loop once more rather than being lost.
        self._drain_requested = False
        # Real occupancy from K8s, refreshed each heartbeat (#749) — Jobs that
        # occupy it: one with a pod (Pending or running), plus one just
        # created whose pod does not exist yet (#2399).
        # `_active_launches` only covers the create window; this is the honest
        # occupancy operators see in the pool/listener status and metrics.
        self._active_runs_observed = 0

        # Track background tasks to prevent GC accumulation (Finding 1: memory leak)
        self._background_tasks: set[asyncio.Task] = set()

        # Reusable HTTP clients — created once in start(), closed on shutdown.
        # Eliminates memory fragmentation from repeated create/destroy cycles.
        self._http_client: httpx.AsyncClient | None = None
        self._sse_client: httpx.AsyncClient | None = None

        # Prometheus metrics — separate registry to avoid colliding with API metrics
        from prometheus_client import CollectorRegistry, Gauge

        self._metrics_registry = CollectorRegistry()
        self._metric_active_runs = Gauge(
            "terrapod_listener_active_runs",
            "Runner Jobs occupying this pool's namespace: existing and not yet "
            "finished, so Pending and unschedulable Jobs are included",
            registry=self._metrics_registry,
        )
        self._metric_identity_ready = Gauge(
            "terrapod_listener_identity_ready",
            "Whether listener identity is established (1=yes, 0=no)",
            registry=self._metrics_registry,
        )
        self._metric_heartbeat_age = Gauge(
            "terrapod_listener_heartbeat_age_seconds",
            "Seconds since last successful heartbeat",
            registry=self._metrics_registry,
        )

    def _sign_headers(self, method: str, url: str) -> dict[str, str]:
        """Adapter for `arequest_with_retry`'s per-attempt `headers_factory`.

        Takes the url the helper is about to send and signs its path, so the
        signature is always for the request actually being made — and is minted
        fresh on every retry, because the nonce is single-use.
        """
        import httpx as _httpx

        return self._auth_headers(method, _httpx.URL(url).path)

    def _auth_headers(self, method: str = "GET", path: str = "") -> dict[str, str]:
        """Build authentication headers for one API call.

        The certificate is public material, so on its own it is a bearer token
        anyone who sees a request can replay. Each call is therefore also signed
        with the private key the CA issued at join, binding it to this method,
        this path, and a single-use nonce inside a narrow time window.

        Only the certificate encoding is cached — keyed on the PEM, which
        `renew_loop` replaces in place on rotation. The signature cannot be
        cached: caching it is the same thing as not signing.
        """
        cert_pem = self.identity.certificate_pem if self.identity else ""
        mode = getattr(self.identity, "cert_header_mode", "") if self.identity else ""
        cached = getattr(self, "_cached_auth_headers_for_cert", None)
        if cached is not None and cached[0] is cert_pem and cached[2] == mode:
            headers = dict(cached[1])
        else:
            headers = {}
            if cert_pem:
                if mode == "fingerprint":
                    # The API issued this certificate and recorded its key, so it
                    # needs the fingerprint rather than the whole thing (#2602). For
                    # an Ed25519 certificate this trades a 584-byte header for a
                    # 64-character one; for a post-quantum CA it is the difference
                    # between ~10 KB and 64 bytes, and nginx's default per-header
                    # buffer is 8 KB.
                    #
                    # Computed here rather than taken from the response: it is a hash
                    # of material we already hold, so deriving it cannot disagree with
                    # the certificate we are actually signing with -- where a value
                    # carried separately could, after a renewal race.
                    from terrapod.runner.identity import certificate_fingerprint

                    fp = certificate_fingerprint(cert_pem)
                    if fp:
                        headers["X-Terrapod-Client-Cert-Fingerprint"] = fp
                    else:
                        # Unparseable certificate. Fall back rather than send nothing:
                        # the API accepts the certificate form, so a listener that
                        # cannot hash its own PEM still authenticates.
                        headers["X-Terrapod-Client-Cert"] = base64.b64encode(
                            cert_pem.encode()
                        ).decode()
                else:
                    headers["X-Terrapod-Client-Cert"] = base64.b64encode(cert_pem.encode()).decode()
            self._cached_auth_headers_for_cert = (cert_pem, dict(headers), mode)

        key_pem = getattr(self.identity, "private_key_pem", "") if self.identity else ""
        # isinstance, not truthiness: anything that is not actually a PEM string
        # cannot be signed with, and attempting it raises from inside the request
        # path. The listener's loops are long-lived, so a raise here takes the whole
        # listener down; an unsigned request merely gets 401 from an API that
        # requires the proof, which is visible and recoverable.
        if isinstance(key_pem, str) and key_pem and path:
            import secrets as _secrets
            import time as _time

            try:
                ts = str(int(_time.time()))
                nonce = _secrets.token_urlsafe(24)
                headers[TIMESTAMP_HEADER] = ts
                headers[NONCE_HEADER] = nonce
                headers[SIGNATURE_HEADER] = sign_request(key_pem, method, path, ts, nonce)
            except Exception as exc:
                logger.warning(
                    "Could not sign the request; sending unsigned, which the API will "
                    "refuse if it requires proof of possession",
                    error=str(exc),
                )
                for h in (TIMESTAMP_HEADER, NONCE_HEADER, SIGNATURE_HEADER):
                    headers.pop(h, None)
        return headers

    async def _establish_identity(self) -> None:
        """Establish or re-establish listener identity."""
        from terrapod.runner.identity import establish_identity

        self.identity = await establish_identity(self.runner_config)
        self._identity_ready = True
        # Drop any cached headers so the next call re-encodes against the new cert.
        self._cached_auth_headers_for_cert = None

    async def start(self) -> None:
        """Main entry point — initialize and start loops."""
        from terrapod.runner.job_manager import init_k8s

        init_k8s()

        # Establish identity via join token
        await self._establish_identity()
        logger.info(
            "Listener started",
            listener_id=str(self.identity.listener_id),
            name=self.identity.name,
            pod_name=os.environ.get("POD_NAME", ""),
        )

        # Create reusable HTTP clients — one for API calls, one for SSE (no timeout)
        self._http_client = httpx.AsyncClient(
            base_url=self.identity.api_url,
            timeout=httpx.Timeout(30, connect=10),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )
        self._sse_client = httpx.AsyncClient(
            timeout=None,
            limits=httpx.Limits(max_connections=5, max_keepalive_connections=2),
        )

        try:
            # Start concurrent loops — SSE for sub-second responsiveness,
            # poll loop as reliability fallback (~30s worst-case latency),
            # cert-renewal loop to refresh the X.509 cert before it expires.
            await asyncio.gather(
                self._health_server(),
                self._heartbeat_loop(),
                self._sse_loop(),
                self._poll_loop(),
                self._cert_renewal_loop(),
                self._shutdown_waiter(),
            )
        finally:
            await self._http_client.aclose()
            await self._sse_client.aclose()

    async def _cert_renewal_loop(self) -> None:
        """Keep the listener's X.509 cert fresh.

        Coordinates with other pods of the same listener deployment via the
        shared K8s Secret: read first, only call /renew if no other pod has
        rotated yet, write with resourceVersion CAS to absorb genuine ties.
        See `terrapod.runner.identity.renew_loop` for the full algorithm.
        """
        from terrapod.runner.identity import (
            _credentials_secret_name,
            _read_in_pod_namespace,
            pod_splay_seconds,
            renew_loop,
        )

        cert_validity_seconds = self.runner_config.listener_cert_ttl_seconds
        secret_name = _credentials_secret_name(
            self.identity.name, self.runner_config.credentials_secret_name
        )
        namespace = _read_in_pod_namespace(self.runner_config.listener_namespace)

        await renew_loop(
            self,
            secret_name=secret_name,
            namespace=namespace,
            cert_validity_seconds=cert_validity_seconds,
            splay_seconds=pod_splay_seconds(),
            # The renewal loop holds the authoritative signal: a 401 from
            # /renew is a non-retried API decision, where an SSE failure may
            # be transport. Three docstrings already said the caller re-joins
            # on a refused renewal; this is the caller that does it.
            on_cert_rejected=lambda: self._note_auth_failure(source="renew"),
        )

    async def _note_auth_failure(self, *, source: str) -> bool:
        """Record one authoritative auth rejection; re-join at the threshold.

        Returns True when a re-join actually happened, so the caller can retry
        immediately against the new identity.

        The count is cleared only by a successful connection or a successful
        re-join. It deliberately survives transport failures: the SSE loop's
        counter used to mean "uninterrupted by any error at all", so a single
        refused connection reset it and a listener whose cert had expired never
        reached the threshold while its connections were also failing. That is
        measured, not hypothetical -- it took a listener out of service with 2
        auth failures recorded against 22 transport failures, no re-join
        attempted, and no run dispatchable until its Secret was deleted by hand.
        """
        self._auth_failures += 1
        if self._auth_failures < _REJOIN_THRESHOLD:
            logger.error(
                "Auth rejected by API",
                source=source,
                auth_failures=self._auth_failures,
                threshold=_REJOIN_THRESHOLD,
            )
            return False
        try:
            rejoined = await self._rejoin()
        except Exception as rejoin_err:
            logger.error("Re-join failed", error=str(rejoin_err), source=source)
            return False
        # False here means the cooldown refused the attempt, so the caller must
        # back off rather than retry against an identity that did not change.
        return rejoined

    async def _rejoin(self) -> bool:
        """Serialise re-joins so two reporters cannot each consume a token use.

        Returns True when the identity was re-established, or when another loop
        had already done it -- both mean a caller may retry immediately against
        a new identity. Returns **False** when this call was refused by the
        cooldown below, which means nothing happened and an immediate retry
        would be a hot loop.

        That distinction is load-bearing and its absence was a defect: the skip
        used to return `None`, indistinguishable from success, so
        `_note_auth_failure` reported True and `_sse_loop`'s two `continue`s
        jumped past their backoff. A listener in the cooldown window therefore
        reconnected at full network speed -- one HTTPS request and one warning
        per iteration -- for up to the whole interval. Before the cooldown
        existed those `continue`s were self-throttling, because each was
        preceded by a real re-join doing network and Secret work; adding the
        cooldown removed the work and left the `continue`.

        The mechanism is in `_rejoin_unlocked`; this is the gate. A caller that
        waited on the lock checks the generation it saw on entry: if another
        loop re-joined meanwhile, there is nothing left to recover and joining
        again would spend a second join-token use. On a pool whose token has
        `max_uses: 1` that is the difference between a recovered listener and
        one that can never join again.
        """
        gen = self._rejoin_generation
        async with self._rejoin_lock:
            if self._rejoin_generation != gen:
                logger.info("Re-join already completed by another loop; skipping")
                # A re-join DID happen, just not ours, so the caller's immediate
                # retry is against a fresh identity and is correct.
                return True
            # Rate-limit the ATTEMPT rather than clearing the counter.
            #
            # The counter deliberately survives a failed re-join
            # (`test_a_failed_re_join_reports_false_and_does_not_clear_the_count`),
            # and the REASON changed under it (#2425 §5.1). It used to be that
            # `_rejoin_unlocked` cleared the Secret first, so a failed re-join
            # left the listener with no identity at all. It no longer does: the
            # join happens BEFORE the Secret is touched, precisely so a failed
            # join is not destructive.
            #
            # The behaviour is still right and the premise is now the weaker one:
            # the listener keeps its old credential and the API is still
            # REJECTING it, so it cannot work either way. Making it wait for
            # another full threshold of rejections prolongs an outage it cannot
            # otherwise leave.
            #
            # The cost of that, left unbounded, is that EVERY later rejection
            # re-entered this path -- one every 30-90s -- each time spending
            # another join-token use. On a pool whose token has `max_uses: 1`
            # the first failed re-join then made the listener permanently
            # unjoinable.
            #
            # A floor on the interval keeps both properties: recovery is still
            # attempted promptly rather than after another three rejections, and
            # the attempt rate is bounded however fast rejections arrive.
            now = time.monotonic()
            since = now - self._last_rejoin_attempt
            if self._last_rejoin_attempt and since < _REJOIN_MIN_INTERVAL_SECONDS:
                logger.warning(
                    "Skipping re-join; one was attempted too recently",
                    seconds_since_last=round(since, 1),
                    min_interval=_REJOIN_MIN_INTERVAL_SECONDS,
                )
                # Nothing happened -- say so, or the caller retries immediately
                # and spins for the rest of the interval.
                return False
            self._last_rejoin_attempt = now
            await self._rejoin_unlocked()
            self._rejoin_generation += 1
            self._auth_failures = 0
            return True

    async def _rejoin_unlocked(self) -> None:
        """Obtain a fresh identity, then write it over the credentials Secret.

        Called when the listener receives persistent 401s, indicating its Redis
        registration has expired (300s TTL) and the API no longer recognises the
        cert in our credentials Secret.

        The order is load-bearing and `rejoin_identity` owns it: the join happens
        BEFORE the Secret is touched, so a join that fails leaves the listener
        where it was rather than holding no credential at all. It used to delete
        the Secret first, on the reasoning that siblings would see it vanish and
        bootstrap themselves -- which made a failed join destructive and turned a
        fleet-wide fingerprint expiry into every pod racing for one token use. A
        sibling now sees the Secret CHANGE instead, which its renewal loop already
        adopts at step 1.
        """
        from terrapod.runner.identity import rejoin_identity

        # Error-level: this is an operator-actionable signal. Persistent auth
        # failures usually mean the cert in our Secret no longer matches what
        # the API has registered (Redis fingerprint key expired, listener
        # registration aged out, or — pre-fix — a renewal race wrote the
        # wrong fingerprint). The rejoin path consumes a join-token use, so
        # repeated rejoins eventually exhaust max_uses and we'll start
        # failing closed. Worth a SEV level in your log alerts.
        logger.error(
            "Forcing re-join due to persistent auth failures",
            listener_id=str(self.identity.listener_id) if self.identity else "<unknown>",
            name=self.identity.name if self.identity else "<unknown>",
        )
        # `current=` is what distinguishes "a sibling has re-joined, adopt it"
        # from "the Secret still holds the cert that is being rejected": the
        # resourceVersion we hold is the only way to tell those apart, and
        # passing None would make the first read adopt our own rejected cert.
        self.identity = await rejoin_identity(self.runner_config, current=self.identity)
        self._identity_ready = True
        # Drop any cached headers so the next call re-encodes against the new cert.
        self._cached_auth_headers_for_cert = None

        # Recreate HTTP clients with the new identity base URL
        if self._http_client:
            await self._http_client.aclose()
        self._http_client = httpx.AsyncClient(
            base_url=self.identity.api_url,
            timeout=httpx.Timeout(30, connect=10),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

        logger.info(
            "Re-joined successfully",
            listener_id=str(self.identity.listener_id),
            name=self.identity.name,
        )

    # ── Health server ────────────────────────────────────────────────

    async def _health_server(self) -> None:
        """Lightweight HTTP health server for K8s probes (stdlib only)."""
        server = await asyncio.start_server(
            self._handle_health_request,
            "0.0.0.0",
            self._health_port,
        )
        logger.info("Health server listening", port=self._health_port)

        try:
            await _shutdown.wait()
        finally:
            server.close()
            await server.wait_closed()

    async def _handle_health_request(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle a single HTTP request on the health port."""
        try:
            data = await asyncio.wait_for(reader.read(1024), timeout=5)
            request_line = data.decode("utf-8", errors="replace").split("\r\n")[0]
            parts = request_line.split(" ")
            path = parts[1] if len(parts) > 1 else "/"

            if path == "/health":
                body = json.dumps({"status": "ok"})
                http_status = "200 OK"
                content_type = "application/json"
            elif path == "/ready":
                ready, reason = self._check_readiness()
                if ready:
                    body = json.dumps({"status": "ready"})
                    http_status = "200 OK"
                else:
                    body = json.dumps({"status": "not_ready", "reason": reason})
                    http_status = "503 Service Unavailable"
                content_type = "application/json"
            elif path == "/metrics":
                body, content_type = self._generate_metrics()
                http_status = "200 OK"
            else:
                body = json.dumps({"error": "not found"})
                http_status = "404 Not Found"
                content_type = "application/json"

            response = (
                f"HTTP/1.1 {http_status}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n"
                f"\r\n"
                f"{body}"
            )
            writer.write(response.encode())
            await writer.drain()
        except Exception:
            pass  # Don't crash on malformed probe requests
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _check_readiness(self) -> tuple[bool, str]:
        """Check if the listener is ready to accept work."""
        if not self._identity_ready:
            return False, "identity not established"

        if self._last_heartbeat_at is None:
            return False, "no heartbeat sent yet"

        heartbeat_age = time.monotonic() - self._last_heartbeat_at
        max_age = self._heartbeat_interval * 3
        if heartbeat_age > max_age:
            return False, f"heartbeat stale ({heartbeat_age:.0f}s > {max_age}s)"

        return True, ""

    def _generate_metrics(self) -> tuple[str, str]:
        """Generate Prometheus metrics for the listener."""
        from prometheus_client import generate_latest

        self._metric_active_runs.set(self._active_runs_observed)
        self._metric_identity_ready.set(1 if self._identity_ready else 0)

        if self._last_heartbeat_at is not None:
            self._metric_heartbeat_age.set(time.monotonic() - self._last_heartbeat_at)
        else:
            self._metric_heartbeat_age.set(-1)

        body = generate_latest(self._metrics_registry).decode("utf-8")
        return body, "text/plain; version=0.0.4; charset=utf-8"

    async def _shutdown_waiter(self) -> None:
        """Wait for shutdown signal."""
        await _shutdown.wait()
        logger.info("Shutdown signal received")

    async def _heartbeat_loop(self) -> None:
        """Send heartbeat to API every 60 seconds."""
        while not _shutdown.is_set():
            try:
                await self._send_heartbeat()
            except Exception as e:
                logger.error("Heartbeat failed", error=str(e))

            try:
                await asyncio.wait_for(_shutdown.wait(), timeout=self._heartbeat_interval)
                return  # Shutdown signaled
            except TimeoutError:
                pass

    async def _send_heartbeat(self) -> None:
        """Send heartbeat via API.

        Includes POD_NAME so the API can track replica count for this
        listener identity (multiple pods of one Deployment share one
        listener_id; per-pod presence keys give the API the fleet size).

        POD_NAME is set explicitly via the Downward API by Helm. We fall
        back to HOSTNAME, which on standard K8s runtimes equals the pod
        name — but is not guaranteed by every CRI, so non-Helm operators
        running this listener should set POD_NAME explicitly.
        """
        # Report real occupancy from K8s, not the launch counter,
        # so the pool/listener status operators see reflects actual occupancy
        # (#749). On a transient K8s blip the count is unknown (None) — keep the
        # last observed value rather than zeroing it; it self-heals on the next
        # heartbeat.
        from terrapod.runner.job_manager import count_active_runner_jobs

        # retries=1: the heartbeat occupancy figure is best-effort status only
        # (it self-heals on the next heartbeat), so it must not spend admission-
        # style retry latency on a K8s blip. None → keep the last value.
        observed = await count_active_runner_jobs(self.runner_config.runner_namespace, retries=1)
        if observed is not None:
            self._active_runs_observed = observed

        await arequest_with_retry(
            self._http_client,
            "POST",
            f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}/heartbeat",
            idempotent=True,  # idempotent presence upsert — safe to retry on timeout/5xx
            json={
                "capacity": self._max_concurrent,
                "active_runs": self._active_runs_observed,
                "pod_name": os.environ.get("POD_NAME") or os.environ.get("HOSTNAME") or "",
            },
            headers_factory=self._sign_headers,
        )
        self._last_heartbeat_at = time.monotonic()

    # ── SSE Event Loop ───────────────────────────────────────────────

    async def _sse_loop(self) -> None:
        """Connect to the API SSE endpoint and handle events.

        Reconnects automatically on disconnect with exponential backoff.
        Detects persistent 401s (stale cert / expired Redis registration)
        and triggers a re-join to recover without pod restart.
        """

        while not _shutdown.is_set():
            try:
                await self._sse_connect()
                # A successful connection clears the count, and sharing one
                # counter with the renewal loop is sound rather than merely
                # convenient. A review suggested it was not -- that SSE
                # authenticating says nothing about `/renew`, so a renew-only
                # rejection might never reach the threshold. Measured, the two
                # apply the SAME predicate: `authenticate_listener` (SSE) and
                # `get_listener_identity` (renew) each verify the CA signature,
                # the expiry, the CN's Redis registration and the fingerprint,
                # both call `_enforce_listener_pop`, and the listener signs both
                # through `_sign_headers`. So they cannot disagree on a 401, and
                # a successful connect genuinely is evidence that renew would
                # authenticate too. The one asymmetry the review named -- a 403
                # on a `listener_id` mismatch -- is no longer a rejection at all:
                # it is retried, because no reachable API path emits one there.
                self._auth_failures = 0
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    # API doesn't recognise our listener-id: Redis TTL expired
                    # (e.g. during an API outage). Immediate re-join — 404 is
                    # unambiguous, unlike a single 401 flap.
                    logger.warning(
                        "Listener ID unknown to API (stale registration) — re-joining",
                        listener_id=str(self.identity.listener_id),
                    )
                    try:
                        # `_rejoin` clears the auth-failure count itself, and
                        # reports False when its cooldown refused the attempt --
                        # in which case fall through to the backoff below rather
                        # than reconnecting straight into the same 404.
                        if await self._rejoin():
                            continue
                    except Exception as rejoin_err:
                        logger.error("Re-join failed", error=str(rejoin_err))
                elif e.response.status_code == 401:
                    # One authoritative rejection. `_note_auth_failure` owns the
                    # threshold and the re-join, so the renewal loop's rejections
                    # count towards the same recovery rather than a second one.
                    if await self._note_auth_failure(source="sse"):
                        continue  # retry SSE immediately with the new identity
                else:
                    logger.error("SSE connection failed", error=str(e))
            except Exception as e:
                logger.error("SSE connection failed", error=str(e))

            if _shutdown.is_set():
                return

            logger.info("SSE reconnecting", delay=self._sse_retry_interval)
            try:
                await asyncio.wait_for(_shutdown.wait(), timeout=self._sse_retry_interval)
                return
            except TimeoutError:
                pass

    async def _sse_connect(self) -> None:
        """Maintain a single SSE connection and dispatch events.

        Two recovery mechanisms guard against the silent-stall failure mode
        observed in production where the TCP connection stays alive but
        events stop reaching us (Redis pubsub on the API side detaches, the
        proxy chain buffers, etc.):

        1. **Read watchdog.** Every read of `aiter_lines()` is wrapped in a
           timeout. The API yields a keepalive comment every second, so any
           silence longer than `_SSE_READ_TIMEOUT` means the stream has
           stalled even though the socket is still nominally open. Closing
           the response triggers the outer reconnect loop in `_sse_loop`.
        2. **Mandatory periodic reconnect.** Even a healthy-looking stream
           is torn down and rebuilt every `_SSE_MAX_AGE` seconds. Cheap (one
           HTTP roundtrip + Redis subscribe) and guarantees no stale
           subscription survives indefinitely.
        """
        url = f"{self.identity.api_url}{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}/events"
        logger.info("SSE connecting", url=url)

        async with self._sse_client.stream(
            "GET", url, headers=self._sign_headers("GET", url)
        ) as response:
            response.raise_for_status()
            logger.info("SSE connected")
            connected_at = time.monotonic()

            event_type = ""
            event_data = ""

            line_iter = response.aiter_lines()
            while True:
                if _shutdown.is_set():
                    return

                # Mandatory periodic reconnect — return cleanly so the outer
                # loop reopens a fresh connection (and a fresh Redis pubsub
                # subscription on the API side).
                if time.monotonic() - connected_at > self._sse_max_age:
                    logger.info("SSE max-age reached, reconnecting", age=self._sse_max_age)
                    return

                try:
                    line = await asyncio.wait_for(
                        line_iter.__anext__(), timeout=self._sse_read_timeout
                    )
                except StopAsyncIteration:
                    return  # Stream closed by server — outer loop reconnects
                except TimeoutError:
                    # Silent stall — kill the connection, outer loop reconnects.
                    logger.warning(
                        "SSE read timeout — stream stalled", timeout=self._sse_read_timeout
                    )
                    return

                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    event_data = line[5:].strip()
                elif line == "":
                    # Empty line = end of event
                    if event_type and event_data:
                        logger.info("SSE event received", event_type=event_type)
                        task = asyncio.create_task(self._dispatch_event(event_type, event_data))
                        self._background_tasks.add(task)
                        task.add_done_callback(self._background_tasks.discard)
                    event_type = ""
                    event_data = ""
                # Comment lines (keepalives start with ":") are ignored but
                # still reset the read-watchdog by virtue of having yielded.

    # ── Poll Fallback Loop ─────────────────────────────────────────

    async def _poll_loop(self) -> None:
        """Poll for claimable runs as a fallback alongside SSE.

        SSE delivers run_available events with sub-second latency, but any
        layer in the proxy chain (Cloudflare, CDN, ingress, BFF) can silently
        drop or buffer the connection. This loop ensures bounded worst-case
        latency (~30s) by periodically checking for available work regardless
        of SSE state.

        A 404 from a listener-scoped endpoint means the API no longer has our
        registration (Redis TTL expired during an outage) — triggers re-join
        to recover a fresh identity without requiring a pod restart.
        """
        while not _shutdown.is_set():
            try:
                await asyncio.wait_for(_shutdown.wait(), timeout=self._poll_interval)
                return  # Shutdown signaled
            except TimeoutError:
                pass

            try:
                await self._handle_run_available()
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    logger.warning(
                        "Listener ID unknown to API (stale registration) — re-joining",
                        listener_id=str(self.identity.listener_id),
                    )
                    try:
                        await self._rejoin()
                    except Exception as rejoin_err:
                        logger.error("Re-join failed", error=str(rejoin_err))
                else:
                    logger.warning("Poll fallback failed", error=str(e))
            except Exception as e:
                logger.warning("Poll fallback failed", error=str(e))

    # ── SSE Event Dispatch ────────────────────────────────────────

    async def _dispatch_event(self, event_type: str, raw_data: str) -> None:
        """Dispatch an SSE event to the appropriate handler."""
        try:
            data = json.loads(raw_data)
        except json.JSONDecodeError:
            logger.warning("Invalid SSE event data", event_type=event_type)
            return

        if event_type == "run_available":
            await self._handle_run_available()
        elif event_type == "check_job_status":
            await self._handle_check_job_status(data)
        elif event_type == "stream_logs":
            await self._handle_stream_logs(data)
        elif event_type == "cancel_job":
            await self._handle_cancel_job(data)
        else:
            logger.debug("Unknown SSE event", event_type=event_type)

    # ── Event Handlers ───────────────────────────────────────────────

    async def _handle_run_available(self) -> None:
        """Drain the pool's queued runs up to capacity.

        **Serialised.** Every SSE event is dispatched as its own task
        (`_sse_loop`), and the API publishes one `run_available` per run
        entering `queued`, so queueing N runs starts N of these at once. Each
        pass used to read occupancy and admit against it independently, which
        is how a burst of 146 runs walked through a cap of 50 (#2399).

        Concurrent passes buy nothing to begin with: one pass already drains
        the whole backlog until capacity or an empty queue (#750). So a second
        one is pure duplication, and the flag below means a wakeup that arrives
        mid-drain is honoured by one more loop rather than lost.
        """
        self._drain_requested = True
        if self._drain_lock.locked():
            return  # the holder will see the flag and go round again
        async with self._drain_lock:
            while self._drain_requested:
                self._drain_requested = False
                try:
                    # Bounded, because this lock is the pool's admission path
                    # for this pod. Anything that hangs under it -- a half-open
                    # apiserver connection, a stuck Secret create -- would
                    # otherwise hold it for ever, and every later event returns
                    # at the `locked()` check above to a holder that never
                    # looks again. The listener would claim nothing for the
                    # life of the pod while `/health` stayed 200 and the
                    # heartbeat stayed green. Timing out releases the lock and
                    # the next event or poll re-drives the drain.
                    async with asyncio.timeout(_DRAIN_TIMEOUT_SECONDS):
                        drained_queue = await self._drain_once()
                except TimeoutError:
                    logger.error(
                        "Drain pass exceeded its deadline — releasing the admission "
                        "lock so the next event can re-drive it",
                        timeout=_DRAIN_TIMEOUT_SECONDS,
                    )
                    return
                if not drained_queue:
                    # The pass stopped for capacity (or an unknown count),
                    # not for an empty queue. A fresh pass starts with no
                    # memory of the Jobs it just created, which is how the
                    # second half of #2399's over-admission happened, so do
                    # not loop straight back in.
                    #
                    # The cost, stated honestly rather than waved away: a
                    # `run_available` published because a Job FINISHED while
                    # this pass was running has already set the flag, and
                    # returning here leaves it set but unconsumed. The freed
                    # slot is then taken by the next event or by the 30s poll,
                    # whichever comes first -- so draining a backlog as slots
                    # free can lag by up to one poll interval in that race.
                    # Tracked on #2399.
                    return

    async def _drain_once(self) -> bool:
        """Claim and launch queued runs until capacity or an empty queue.

        Returns **True** when it stopped because the pool had no more queued
        runs, and **False** when it stopped at capacity or could not read
        occupancy. The caller re-drains only on True — see
        `_handle_run_available`.

        Runs under `_drain_lock`, so there is exactly one of these in flight
        per listener. Each iteration re-reads real occupancy from Kubernetes
        (#749), so a slot freed mid-drain is used and a cluster that is already
        full is never over-admitted onto.
        """
        from terrapod.runner.job_manager import list_occupying_runner_jobs
        from terrapod.runner.job_template import runner_job_name

        # Jobs this pass created. The list below is a consistent read (see
        # list_occupying_runner_jobs), so a Job is normally already in it; the
        # union keeps THIS pass exact if that is ever weakened, and a union
        # cannot double-count the way adding an integer would.
        launched_names: set[str] = set()

        while True:
            # Fast local guard — never exceed max_concurrent from launch ops
            # alone (also bounds this loop even if K8s counting fails open).
            if self._active_launches >= self._max_concurrent:
                return False

            # Capacity-aware admission (#749): gate on the real set of
            # occupying Jobs from K8s (authoritative — keeps the listener
            # stateless), plus the in-flight claim→create window, plus what
            # this pass has already created.
            occupying = await list_occupying_runner_jobs(self.runner_config.runner_namespace)
            if occupying is None:
                # Fail CLOSED: K8s (the source of truth for occupancy) was
                # unreachable after retries. Defer this drain pass rather than
                # launch blind — the runs stay queued and the next
                # `run_available`/poll re-drives them. This is what stops a
                # transient apiserver blip from snowballing into an over-launch
                # storm (see list_occupying_runner_jobs).
                logger.warning(
                    "Deferring run claim — occupancy unknown from K8s (fail-closed)",
                    active_launches=self._active_launches,
                    launched=len(launched_names),
                )
                return False

            occupancy = len(occupying | launched_names)
            if self._active_launches + occupancy >= self._max_concurrent:
                if not launched_names:
                    logger.debug(
                        "At capacity — deferring run claim",
                        occupancy=occupancy,
                        active_launches=self._active_launches,
                        max_concurrent=self._max_concurrent,
                    )
                return False

            response = await arequest_with_retry(
                self._http_client,
                "GET",
                f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}/runs/next",
                headers_factory=self._sign_headers,
            )

            if response.status_code == 204:
                return True  # No more queued runs for this pool
            response.raise_for_status()

            data = response.json()["data"]
            run_id = data["id"].removeprefix("run-")
            attrs = data.get("attributes", {})

            # Reserve the slot BEFORE launching, and keep it reserved even if
            # the launch fails: a launch that fails *after* creating the Job
            # leaves the Job occupying a node, and one that fails before it
            # costs this pass a single slot that the next list corrects.
            # Over-admitting is the expensive direction.
            launched_names.add(runner_job_name(run_id, attrs.get("phase", "plan")))

            self._active_launches += 1
            try:
                await self._launch_run(run_id, attrs)
            finally:
                self._active_launches -= 1

    async def _launch_run(self, run_id: str, attrs: dict) -> None:
        """Build and launch a K8s Job for a claimed run, then report back.

        Any pre-Job failure (token request, Job create, auth Secret create)
        must transition the run to `errored` via the API — otherwise the run
        sits forever in `planning`/`applying` because the reconciler skips
        runs without a `job_name`. The reconciler's `launch_timeout` is the
        backstop, but surfacing the actual error here gives operators an
        immediate signal at the API instead of a generic timeout 5 min later.
        """
        from terrapod.engines import strategy_for
        from terrapod.runner.job_manager import create_job, get_job_uid

        phase = attrs.get("phase", "plan")

        # The Job spec is built through the engine strategy rather than by calling
        # the template directly (#1407 phase 1). Terraform is the only engine, and
        # its strategy forwards to exactly the same builder, so nothing about the
        # produced spec changes — the point is that the seam exists on the real
        # path. An API too old to send `engine` yields None, which resolves to
        # terraform, so a listener ahead of its API behaves identically.
        engine = strategy_for(attrs.get("engine"))

        # The Job's own deadline (#1977), read HERE rather than at the Job build
        # below because the runner token has to be sized from it (#2526): a
        # token shorter than its Job means every upload the Job makes at exit
        # answers 401, which is how a long configure lost its log, its per-host
        # events and its resource profile. One read, two uses.
        timeout_minutes = int(attrs.get("timeout-minutes") or 60)

        try:
            runner_token = await self._get_runner_token(
                run_id,
                phase=phase,
                # This listener owns `activeDeadlineSeconds`, so it is the only
                # party that knows how long the token must live. The API clamps
                # it to `max_token_ttl_seconds` as it always has.
                ttl=runner_token_ttl_for_job(
                    timeout_minutes, self.runner_config.termination_grace_period_seconds
                ),
            )
        except Exception as e:
            logger.error("Failed to fetch runner token", run_id=run_id, error=str(e))
            await self._report_launch_failed(run_id, f"Could not obtain runner token: {e}")
            return

        env_vars = [{"key": v["key"], "value": v["value"]} for v in attrs.get("env-vars", [])]
        native_vars = [
            # Either name, from either side of a version skew (#1435).
            #
            # `sensitive` rides along for the engines that can honour it (#1898):
            # Pulumi turns it into `pulumi config set --secret`. An API too old
            # to send it resolves to false, which is what every pre-#1898 run
            # did, so a lagging pair degrades to exactly its old behaviour.
            {
                "key": v["key"],
                "value": v["value"],
                "structured": bool(v.get("structured", v.get("hcl"))),
                "hcl": bool(v.get("structured", v.get("hcl"))),
                "sensitive": bool(v.get("sensitive")),
            }
            for v in attrs.get("terraform-vars", [])
        ]
        # Execution hooks (#619). The kill-switch (runners.hooks.enabled) is
        # enforced HERE at the Job-build boundary: when disabled, drop all hooks
        # so no hooks file is written and the runner has nothing to run.
        execution_hooks = (
            [
                {
                    "hook_point": h.get("hook_point", ""),
                    "name": h.get("name", ""),
                    "script": h.get("script", ""),
                }
                for h in attrs.get("execution-hooks", [])
            ]
            if self.runner_config.hooks_enabled
            else []
        )
        # Private-git-module auth (#1028). Concrete credentials already resolved
        # server-side (vcs_connection sources minted to tokens); the listener just
        # ferries them into the per-run Secret as a mounted file — never the Job
        # spec. Materialized by the runner's git_auth phase before init.
        git_auth = [
            {
                "category": g.get("category", ""),
                "key": g.get("key", ""),
                "value": g.get("value", ""),
            }
            for g in attrs.get("git-auth", [])
        ]
        # Ansible credentials (#1933), the same ferrying job as git-auth above:
        # the machine credential and the Ansible Vault password(s), already
        # resolved server-side. The API sends these ONLY for a configure, so an
        # empty list here is the ordinary state of every plan and apply rather
        # than a workspace with nothing configured.
        ansible_auth = [
            {
                "category": a.get("category", ""),
                "key": a.get("key", ""),
                "value": a.get("value", ""),
            }
            for a in attrs.get("ansible-auth", [])
        ]
        # Vault file delivery (#1619). Each file's content becomes a key of the
        # per-run vars Secret; the Job mounts it read-only. Only names reach the
        # Job builder and the logs — the values go to the Secret and nowhere else.
        try:
            vault_file_mounts, vault_file_values = self._plan_vault_files(
                attrs.get("vault-files", []), env_vars
            )
        except ValueError as e:
            logger.error("Refusing vault files", run_id=run_id, reason=str(e))
            await self._report_launch_failed(run_id, f"OpenBao/Vault file delivery refused: {e}")
            return

        # The SAME slug the Job gets, from the one producer: these Secrets
        # carry the run's credentials and variables, so a slug that disagreed
        # with the Job's would mount another run's secrets (#2209).
        run_short = run_object_slug(run_id)
        # Phase is part of the Secret name to avoid a 409 AlreadyExists when
        # apply runs immediately after plan: the plan Job's auth Secret has
        # an ownerReference back to the plan Job, but K8s GC doesn't always
        # finalise the cascade before the apply phase tries to create its
        # own. Per-phase names mean plan and apply have independent Secrets
        # that GC at their own pace and never collide.
        auth_secret_name = f"tprun-{run_short}-{phase}-auth"
        # Per-run vars Secret holds ALL workspace variable values (terraform +
        # env, sensitive and non — handled uniformly). The Job mounts the
        # terraform vars as a tfvars file and sources env vars via secretKeyRef,
        # so no variable value is ever plaintext in the Job spec. Per-phase name
        # mirrors the auth Secret; ownerReference GCs it with the Job.
        vars_secret_name = (
            f"tprun-{run_short}-{phase}-vars"
            if (
                env_vars
                or native_vars
                or execution_hooks
                or git_auth
                or ansible_auth
                or vault_file_mounts
            )
            else ""
        )
        # Per-run CA Secret (#592): ships the custom outbound CA into the runner
        # namespace so the Job's init container can merge it with the runner
        # image's system roots. Only when a CA bundle is configured AND the
        # listener can actually read its own mounted copy.
        ca_pem = self._read_ca_bundle_pem()
        ca_secret_name = f"tprun-{run_short}-{phase}-ca" if ca_pem else ""

        # The engine's run options as one typed object (#1407 phase 2), instead of
        # twenty keyword arguments threaded through a general-purpose builder. The
        # wire keys are unchanged — this is how they are carried, not what is sent.
        # Each engine reads the payload itself (#1523). The listener used to
        # build TerraformRunOptions here whatever the engine was, so a Pulumi run
        # got Terraform's options object and raised AttributeError on
        # `options.phase` — inside a fire-and-forget task, so the exception went
        # to asyncio rather than to the run, no Job was created, and the run sat
        # until the reconciler called it "stuck pre-launch" five minutes later.
        # Guarded for the same reason create_job below is. These two calls run
        # inside a fire-and-forget task, so anything they raise goes to asyncio
        # and nowhere else: no log line, no run error, and the run sits in
        # `planning` until the reconciler calls it "stuck pre-launch" five
        # minutes later. That is how the original engine-options bug presented,
        # and leaving the replacement unguarded reproduces the same blindness
        # for the next fault. An engine that cannot build its own options or
        # Job spec should fail the run, saying so.
        try:
            options = engine.options_from_attrs(attrs, phase)

            spec = engine.build_job_spec(
                options=options,
                run_id=run_id,
                phase=phase,
                runner_config=self.runner_config,
                auth_secret_name=auth_secret_name,
                vars_secret_name=vars_secret_name,
                env_vars=env_vars,
                terraform_vars=native_vars,
                execution_hooks=execution_hooks,
                git_auth=git_auth,
                ansible_auth=ansible_auth,
                vault_files=vault_file_mounts,
                workspace_id=attrs.get("workspace-id", ""),
                resource_cpu=attrs.get("resource-cpu", "1"),
                resource_memory=attrs.get("resource-memory", "2Gi"),
                # The run's own Job deadline (#1977). The API sends this only
                # for a configure, so the builder's 60-minute default still
                # applies to every plan, apply, preview and up -- the spec this
                # listener has always built. Read above, where the runner token
                # is sized from the same value (#2526).
                timeout_minutes=timeout_minutes,
                # The Ansible execution environment (#2154). Absent from an API
                # that predates it, and absent on every plan and apply, so the
                # default renders exactly the spec this listener always built:
                # no sidecar, no shared volume, no fsGroup.
                ee_image=attrs.get("ee-image", ""),
                ee_resource_cpu=attrs.get("ee-resource-cpu", ""),
                ee_resource_memory=attrs.get("ee-resource-memory", ""),
                ca_secret_name=ca_secret_name,
                # Debug mode (#1764). The API sends intent only -- it cannot
                # read `runners.*`, which is the listener's own config -- so the
                # window is resolved here. A workspace admin asks for a debug
                # pod; the deployment operator decides how long one may live,
                # and `debugLingerSeconds: 0` refuses outright.
                #
                # Passed to the engine's builder, which forwards **kwargs to the
                # neutral one, so this reaches every engine rather than only
                # Terraform: a failed Pulumi update is as worth getting inside.
                debug_linger_seconds=(
                    self.runner_config.debug_linger_seconds if attrs.get("debug-mode") else 0
                ),
            )
        except Exception as e:
            logger.error(
                "Failed to build Job spec",
                run_id=run_id,
                engine=getattr(engine, "name", "?"),
                phase=phase,
                error=str(e),
                exc_info=True,
            )
            await self._report_launch_failed(run_id, f"Failed to build {phase} Job spec: {e}")
            return

        namespace = self.runner_config.runner_namespace

        try:
            job_name = await create_job(spec, namespace=namespace)
        except Exception as e:
            logger.error("Failed to create Job", run_id=run_id, error=str(e))
            await self._report_launch_failed(run_id, f"Failed to create K8s Job: {e}")
            return

        # Create auth Secret with ownerReference to the Job. Pass the namespace
        # explicitly (from runner_config) — never rely on job_manager's fallback,
        # which is decoupled from the configured runner namespace.
        try:
            job_uid = await get_job_uid(job_name, namespace=namespace)
            await self._create_auth_secret(
                auth_secret_name,
                run_id,
                runner_token,
                job_name,
                job_uid,
                # The orchestrator and the EE agent share this to authenticate
                # over loopback (#2154). Minted here rather than by the API
                # because nothing outside the pod ever needs it: the Job spec
                # names only the Secret KEY, so the value is free to be
                # generated at Secret-creation time. Empty when no execution
                # environment runs, which is every plan and apply.
                ee_token=(secrets.token_urlsafe(32) if attrs.get("ee-image", "") else ""),
            )
        except Exception as e:
            logger.error("Failed to create auth secret", run_id=run_id, error=str(e))
            await self._report_launch_failed(run_id, f"Failed to create runner auth Secret: {e}")
            return

        # Create the vars Secret (same ownerReference GC as the auth Secret).
        if vars_secret_name:
            try:
                await self._create_vars_secret(
                    vars_secret_name,
                    run_id,
                    native_vars,
                    env_vars,
                    job_name,
                    job_uid,
                    execution_hooks=execution_hooks,
                    git_auth=git_auth,
                    ansible_auth=ansible_auth,
                    vault_file_values=vault_file_values,
                )
            except Exception as e:
                logger.error("Failed to create vars secret", run_id=run_id, error=str(e))
                await self._report_launch_failed(run_id, f"Failed to create variables Secret: {e}")
                return

        # Create the per-run CA Secret (#592) — same ownerReference GC as the
        # auth/vars Secrets. Holds the custom outbound CA the runner's init
        # container merges with its image roots.
        if ca_secret_name:
            try:
                await self._create_ca_secret(ca_secret_name, run_id, ca_pem, job_name, job_uid)
            except Exception as e:
                logger.error("Failed to create CA secret", run_id=run_id, error=str(e))
                await self._report_launch_failed(run_id, f"Failed to create CA Secret: {e}")
                return

        # Report Job launched to the API
        try:
            await arequest_with_retry(
                self._http_client,
                "POST",
                f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}"
                f"/runs/run-{run_id}/job-launched",
                idempotent=True,  # idempotent upsert of the run's job_name — safe to retry
                json={"job_name": job_name, "job_namespace": namespace},
                headers_factory=self._sign_headers,
            )
        except Exception as e:
            logger.error("Failed to report job-launched", run_id=run_id, error=str(e))
            # Don't error the run here — the Job is genuinely running. The
            # reconciler will time it out via stale_timeout if status reports
            # never arrive, but a transient HTTP blip here shouldn't kill an
            # otherwise-healthy plan/apply.
            return

        logger.info(
            "Job launched",
            run_id=run_id,
            phase=phase,
            job=job_name,
        )

    @staticmethod
    def _plan_vault_files(raw: list, env_vars: list[dict]) -> tuple[list[dict], dict[str, str]]:
        """Split ``vault-files`` into mounts (names only) and Secret values.

        Returns ``(mounts, values)``: ``mounts`` is ``[{name, secret_key}]`` for
        the Job builder, which never sees a value; ``values`` is
        ``{secret_key: content}`` for the vars Secret. Re-validates every name
        and refuses collisions (the API already did, but this is the process
        that builds the mounts), and refuses a derived key that an env variable
        already uses. Raises ValueError with a message naming variables and file
        names only.
        """
        from terrapod.runner import vault_files as vf

        mounts: list[dict] = []
        values: dict[str, str] = {}
        entries: list[tuple[str, str]] = []
        env_keys = {v["key"] for v in env_vars}
        for i, f in enumerate(raw or []):
            var_key = f.get("key", "") or f"#{i}"
            name = f.get("name", "")
            try:
                vf.validate_name(name)
            except vf.FilePathError as e:
                raise ValueError(f"variable {var_key!r}: file name {name!r} is invalid: {e}") from e
            secret_key = vf.secret_key(i)
            if secret_key in env_keys:
                raise ValueError(
                    f"env variable {secret_key!r} clashes with the Secret key Terrapod uses "
                    f"for the OpenBao/Vault file of variable {var_key!r}; rename the env variable"
                )
            entries.append((var_key, name))
            mounts.append({"name": name, "secret_key": secret_key})
            values[secret_key] = f.get("value", "")
        try:
            vf.check_collisions(entries)
        except vf.FilePathError as e:
            raise ValueError(str(e)) from e
        return mounts, values

    async def _report_launch_failed(self, run_id: str, error_message: str) -> None:
        """Mark a run errored when the listener can't launch its Job.

        Best-effort: if this PATCH itself fails (e.g. our cert is being
        rejected — the very condition that caused the launch failure), the
        reconciler's launch_timeout is the safety net. Don't let a failed
        report-failure call cascade and break the listener's event loop.
        """
        try:
            await arequest_with_retry(
                self._http_client,
                "PATCH",
                f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}/runs/run-{run_id}",
                idempotent=True,  # idempotent status set (errored) — safe to retry on timeout/5xx
                json={"status": "errored", "error_message": error_message},
                headers_factory=self._sign_headers,
            )
            logger.info(
                "Reported launch failure to API",
                run_id=run_id,
                error_message=error_message,
            )
        except Exception as e:
            logger.error(
                "Failed to report launch failure (reconciler will time out)",
                run_id=run_id,
                error=str(e),
                original_error=error_message,
            )

    async def _handle_check_job_status(self, data: dict) -> None:
        """Query K8s for Job status and POST the result back to the API."""
        from terrapod.runner.job_manager import (
            get_job_failure_info,
            get_job_status,
            get_pod_terminated_info,
        )

        job_name = data.get("job_name", "")
        job_namespace = data.get("job_namespace", "")
        run_id = data.get("run_id", "")
        phase = data.get("phase", "plan")

        if not job_name or not run_id:
            return

        try:
            status = await get_job_status(job_name, namespace=job_namespace)
            if status is None:
                status = "deleted"
        except Exception as e:
            logger.warning("Failed to get Job status", job=job_name, error=str(e))
            return

        # For Failed Jobs, also collect the container terminated info — exit
        # code + K8s termination reason (OOMKilled / Error / Completed).
        # The API maps `reason` to the typed runner_exit_status bucket (#430).
        #
        # Two-tier lookup:
        #   1. Pod-side: list the Job's pods and read the runner container's
        #      terminated state. This is the authoritative source — both
        #      exit_code AND reason (which carries "OOMKilled" when relevant).
        #   2. Job-side fallback: when the pod has been GC'd before we
        #      observed it (taint-eviction, TTL controller, manual cleanup),
        #      the Job itself carries the failure cause in
        #      status.conditions[?].reason="PodFailurePolicy". Parse the
        #      exit code out so we can still typify the run as `killed`
        #      or `error` instead of an empty status. Reason stays empty
        #      because the Job-controller event doesn't carry the K8s
        #      container terminated.reason — the API's typed-bucket
        #      mapping handles `reason=""` + `exit_code=137` correctly.
        body: dict = {"status": status, "phase": phase}
        # `terminal` (#1649): whether the Job itself has finished — its
        # Complete or Failed condition — as opposed to having had a pod fail
        # that Kubernetes is about to retry. The API waits for it before
        # revoking a phase's Vault leases. Omitted when it cannot be read, and
        # the API then falls back to the status alone.
        if status == "deleted":
            body["terminal"] = True
        elif status in ("succeeded", "failed"):
            from terrapod.runner.job_manager import job_is_finished

            try:
                finished = await job_is_finished(job_name, namespace=job_namespace)
            except Exception as e:
                finished = None
                logger.debug("Failed to read Job conditions", job=job_name, error=str(e))
            if finished is not None:
                body["terminal"] = finished
        if status == "failed":
            try:
                info = await get_pod_terminated_info(job_name, namespace=job_namespace)
                if info is None:
                    info = await get_job_failure_info(job_name, namespace=job_namespace)
                if info is not None:
                    body["exit_code"] = info["exit_code"]
                    body["reason"] = info["reason"]
            except Exception as e:
                logger.debug(
                    "Failed to get pod/job terminated info",
                    job=job_name,
                    run_id=run_id,
                    error=str(e),
                )

        try:
            await arequest_with_retry(
                self._http_client,
                "POST",
                f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}"
                f"/runs/run-{run_id}/job-status",
                idempotent=True,  # idempotent status report — safe to retry on timeout/5xx
                json=body,
                headers_factory=self._sign_headers,
            )
        except Exception as e:
            logger.warning("Failed to report Job status", run_id=run_id, error=str(e))

    async def _handle_stream_logs(self, data: dict) -> None:
        """Read pod logs from K8s and PUT them back to the API."""
        from terrapod.runner.job_manager import get_pod_logs

        job_name = data.get("job_name", "")
        job_namespace = data.get("job_namespace", "")
        run_id = data.get("run_id", "")
        tail_lines = data.get("tail_lines", 500)
        phase = data.get("phase", "plan")

        if not job_name or not run_id:
            return

        try:
            logs = await get_pod_logs(
                job_name,
                namespace=job_namespace,
                tail_lines=tail_lines,
                limit_bytes=256 * 1024,  # Cap at 256KB to bound memory per call
            )
            if not logs:
                return
        except Exception as e:
            # Pod may not have logs yet (container still starting) — this is
            # expected for the first few events after Job launch. But we MUST
            # log so that repeated failures are diagnosable; previously this
            # was a bare `except: return` which silenced permanent failures
            # (auth, RBAC, wrong namespace, etc.) indistinguishably from the
            # benign "logs not ready" case.
            logger.debug(
                "Failed to read pod logs (may be starting up)",
                run_id=run_id,
                job=job_name,
                error=str(e),
            )
            return

        # Encode once — avoid holding both str and bytes simultaneously
        log_bytes = logs.encode() if isinstance(logs, str) else logs
        del logs  # Release the string copy immediately

        try:
            await arequest_with_retry(
                self._http_client,
                "PUT",  # PUT is idempotent by spec — retries on all transient failures
                f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}"
                f"/runs/run-{run_id}/log-stream",
                params={"phase": phase},
                content=log_bytes,
                headers_factory=lambda m, u: {
                    **self._sign_headers(m, u),
                    "Content-Type": "application/octet-stream",
                },
            )
        except Exception as e:
            # Best-effort log streaming — runner-entrypoint uploads the full
            # combined log via the on_exit trap, so live-stream failure isn't
            # fatal. But log it at warning: if this happens every cycle we
            # want it surfaced, not silently swallowed.
            logger.warning(
                "Failed to PUT log stream",
                run_id=run_id,
                job=job_name,
                error=str(e),
            )

    async def _handle_cancel_job(self, data: dict) -> None:
        """Delete a K8s Job for a canceled run."""
        from terrapod.runner.job_manager import delete_job

        job_name = data.get("job_name", "")
        job_namespace = data.get("job_namespace", "")

        if not job_name:
            return

        try:
            await delete_job(job_name, namespace=job_namespace)
            logger.info("Job deleted (canceled)", job=job_name)
        except Exception as e:
            logger.warning("Failed to delete Job", job=job_name, error=str(e))

    # ── Shared Helpers ───────────────────────────────────────────────

    async def _get_runner_token(
        self, run_id: str, *, phase: str | None = None, ttl: int | None = None
    ) -> str:
        """Request a short-lived runner token from the API.

        The Job's phase is sent so the API can bind it into the token
        (GHSA-xmrf-hxq9-m59m) — a plan-phase token then cannot drive the
        apply-phase routes, nor ask for the apply cloud identity (#1901). An API older than the claim ignores the field and
        returns an unphased token, which works exactly as it always did; the
        field is additive in both directions.

        `ttl` is the lifetime this Job needs, which only this listener knows
        because it owns the Job's `activeDeadlineSeconds` (#2526). Additive in
        both directions too: an API that predates the sizing already accepted
        `ttl` and clamps it to `max_token_ttl_seconds`, and a listener that
        sends none gets that API's own default.
        """
        body: dict = {}
        if phase:
            body["phase"] = phase
        if ttl is not None:
            body["ttl"] = int(ttl)
        response = await arequest_with_retry(
            self._http_client,
            "POST",
            f"{NATIVE_PREFIX}/listeners/listener-{self.identity.listener_id}"
            f"/runs/run-{run_id}/runner-token",
            idempotent=True,  # per-run token mint is safe/repeatable — retry on timeout/5xx
            json=body,
            headers_factory=self._sign_headers,
        )
        response.raise_for_status()
        return response.json()["token"]

    async def _create_auth_secret(
        self,
        secret_name: str,
        run_id: str,
        token: str,
        job_name: str,
        job_uid: str,
        ee_token: str = "",
    ) -> str:
        """Create a K8s Secret containing the runner token with ownerReference.

        `secret_name` is computed by the caller (which knows the phase) so
        plan and apply Secrets have distinct names and don't 409 each other
        when both Jobs of the same run live briefly in the cluster.
        """
        from kubernetes import client as k8s_client

        from terrapod.runner.job_manager import _get_core_api

        namespace = self.runner_config.runner_namespace

        secret = k8s_client.V1Secret(
            metadata=k8s_client.V1ObjectMeta(
                name=secret_name,
                namespace=namespace,
                labels={
                    "app.kubernetes.io/name": "terrapod-runner",
                    "terrapod.io/run-id": run_id,
                },
                owner_references=[
                    k8s_client.V1OwnerReference(
                        api_version="batch/v1",
                        kind="Job",
                        name=job_name,
                        uid=job_uid,
                        block_owner_deletion=True,
                    )
                ],
            ),
            type="Opaque",
            # The EE key is present only when an execution environment runs.
            # A key nothing mounts is harmless, but minting a shared secret on
            # every plan and apply is a credential with no purpose.
            string_data=({"token": token, "ee-token": ee_token} if ee_token else {"token": token}),
        )

        core_api = _get_core_api()
        core_api.create_namespaced_secret(namespace=namespace, body=secret)
        logger.info("Created auth secret", secret=secret_name, job=job_name)

    async def _create_vars_secret(
        self,
        secret_name: str,
        run_id: str,
        terraform_vars: list[dict],
        env_vars: list[dict],
        job_name: str,
        job_uid: str,
        execution_hooks: list[dict] | None = None,
        git_auth: list[dict] | None = None,
        ansible_auth: list[dict] | None = None,
        vault_file_values: dict[str, str] | None = None,
    ) -> None:
        """Create a K8s Secret holding all workspace variable values, with an
        ownerReference to the Job (cascade-GC'd with it, like the auth Secret).

        ``vault_file_values`` maps a derived key (``vault-file-N``) to a Vault
        file's content (#1619); the Job mounts each key read-only at its path.

        Data keys:
          - `terraform.tfvars.json`: JSON blob [{key, value, structured,
            sensitive}] — mounted as a file. It carries the engine's own
            parameter channel for every engine (#1898); the entrypoint
            dispatches on the run's engine, rendering terrapod.auto.tfvars for
            Terraform or running `pulumi config set` for Pulumi. The key keeps
            its Terraform name because a runner up to N-2 minors behind reads
            it, the way `terraform.tfvars` keeps its name under OpenTofu.
          - `execution-hooks.json`: JSON blob [{hook_point, name, script}] (#619)
            — mounted as a file; the entrypoint runs each hook at its boundary.
          - `git-auth.json`: JSON blob [{category, key, value}] (#1028) — mounted
            as a file; the git_auth phase materializes git credentials before init.
          - `ansible-auth.json`: JSON blob [{category, key, value}] (#1933) —
            mounted as a file; the ansible_auth phase writes each credential to a
            `0600` file on the execution environment's shared volume and injects
            the paths into the resolved inventory. Present only on a configure,
            because the API sends the attribute only for that phase.
          - one key per env-category var — sourced via secretKeyRef in the Job.

        Values never appear in the Job spec, so they aren't readable via
        `kubectl describe job` / etcd.
        """
        from kubernetes import client as k8s_client

        from terrapod.runner.job_manager import _get_core_api

        namespace = self.runner_config.runner_namespace

        string_data: dict[str, str] = {}
        if terraform_vars:
            string_data["terraform.tfvars.json"] = json.dumps(
                [
                    # Either name, from either side of a version skew (#1435).
                    {
                        "key": v["key"],
                        "value": v["value"],
                        "structured": bool(v.get("structured", v.get("hcl"))),
                        "hcl": bool(v.get("structured", v.get("hcl"))),
                        "sensitive": bool(v.get("sensitive")),
                    }
                    for v in terraform_vars
                ]
            )
        if execution_hooks:
            string_data["execution-hooks.json"] = json.dumps(
                [
                    {
                        "hook_point": h.get("hook_point", ""),
                        "name": h.get("name", ""),
                        "script": h.get("script", ""),
                    }
                    for h in execution_hooks
                ]
            )
        if git_auth:
            string_data["git-auth.json"] = json.dumps(
                [
                    {
                        "category": g.get("category", ""),
                        "key": g.get("key", ""),
                        "value": g.get("value", ""),
                    }
                    for g in git_auth
                ]
            )
        if ansible_auth:
            string_data["ansible-auth.json"] = json.dumps(
                [
                    {
                        "category": a.get("category", ""),
                        "key": a.get("key", ""),
                        "value": a.get("value", ""),
                    }
                    for a in ansible_auth
                ]
            )
        for var in env_vars:
            string_data[var["key"]] = var["value"]
        # _plan_vault_files already refused a clash with an env key, so this
        # never overwrites one.
        for secret_key, content in (vault_file_values or {}).items():
            string_data[secret_key] = content

        # Kubernetes caps a Secret at 1 MiB across everything in it, not across
        # the Vault files alone (#1691). Sizing only the files let a run pass
        # their 768 KiB cap and then fail here with a Kubernetes message, rather
        # than one naming what was actually too big. Sizes only, never a value.
        limit = 1024 * 1024
        component_sizes = {
            "terraform vars": len(string_data.get("terraform.tfvars.json", "").encode()),
            "execution hooks": len(string_data.get("execution-hooks.json", "").encode()),
            "git auth": len(string_data.get("git-auth.json", "").encode()),
            "ansible auth": len(string_data.get("ansible-auth.json", "").encode()),
            "env vars": sum(
                len(str(v["key"]).encode()) + len(str(v["value"]).encode()) for v in env_vars
            ),
            "OpenBao/Vault files": sum(
                len(k.encode()) + len(c.encode()) for k, c in (vault_file_values or {}).items()
            ),
        }
        total_bytes = sum(len(k.encode()) + len(v.encode()) for k, v in string_data.items())
        if total_bytes > limit:
            largest = max(component_sizes, key=lambda name: component_sizes[name])
            raise ValueError(
                f"the run's variables come to {total_bytes} bytes, over the "
                f"{limit // 1024} KiB Kubernetes Secret limit; the largest part is "
                f"{largest} at {component_sizes[largest]} bytes"
            )

        secret = k8s_client.V1Secret(
            metadata=k8s_client.V1ObjectMeta(
                name=secret_name,
                namespace=namespace,
                labels={
                    "app.kubernetes.io/name": "terrapod-runner",
                    "terrapod.io/run-id": run_id,
                },
                owner_references=[
                    k8s_client.V1OwnerReference(
                        api_version="batch/v1",
                        kind="Job",
                        name=job_name,
                        uid=job_uid,
                        block_owner_deletion=True,
                    )
                ],
            ),
            type="Opaque",
            string_data=string_data,
        )

        core_api = _get_core_api()
        core_api.create_namespaced_secret(namespace=namespace, body=secret)
        logger.info("Created vars secret", secret=secret_name, job=job_name)
        return secret_name

    def _read_ca_bundle_pem(self) -> str:
        """Read the listener's own mounted custom CA source file (#592).

        Returns the raw PEM, cached after first read (the mounted file is
        stable for the pod's lifetime). Empty string when no CA bundle is
        configured or the file is missing/unreadable — the caller then skips
        per-run CA delivery rather than failing the run. We ship the raw
        SOURCE (not the listener's merged bundle) so the runner trusts the
        RUNNER image's roots + the custom CA, not the listener image's roots.
        """
        if not self.runner_config.ca_bundle_enabled:
            return ""
        cached = getattr(self, "_ca_bundle_pem_cache", None)
        if cached is not None:
            return cached
        path = self.runner_config.ca_bundle_source_path
        pem = ""
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    pem = f.read().strip()
            except OSError as e:
                logger.warning("Could not read CA bundle source", path=path, error=str(e))
        else:
            logger.warning("CA bundle enabled but source file missing", path=path)
        self._ca_bundle_pem_cache = pem
        return pem

    async def _create_ca_secret(
        self, secret_name: str, run_id: str, ca_pem: str, job_name: str, job_uid: str
    ) -> None:
        """Create a K8s Secret holding the custom outbound CA (#592), with an
        ownerReference to the Job (cascade-GC'd with it, like the auth Secret).

        The CA is public material, but a Secret avoids needing `configmaps:
        create` RBAC the listener doesn't have. The runner Job mounts it and
        merges it with the image's system roots in an init container.
        """
        from kubernetes import client as k8s_client

        from terrapod.runner.job_manager import _get_core_api

        namespace = self.runner_config.runner_namespace

        secret = k8s_client.V1Secret(
            metadata=k8s_client.V1ObjectMeta(
                name=secret_name,
                namespace=namespace,
                labels={
                    "app.kubernetes.io/name": "terrapod-runner",
                    "terrapod.io/run-id": run_id,
                },
                owner_references=[
                    k8s_client.V1OwnerReference(
                        api_version="batch/v1",
                        kind="Job",
                        name=job_name,
                        uid=job_uid,
                        block_owner_deletion=True,
                    )
                ],
            ),
            type="Opaque",
            string_data={"ca-extra.pem": ca_pem},
        )

        core_api = _get_core_api()
        core_api.create_namespaced_secret(namespace=namespace, body=secret)
        logger.info("Created CA secret", secret=secret_name, job=job_name)


def _handle_signals() -> None:
    """Register signal handlers for graceful shutdown."""
    loop = asyncio.get_event_loop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: _shutdown.set())


def main() -> None:
    """Main entry point for the listener."""
    configure_logging(json_logs=True, log_level=os.environ.get("LOG_LEVEL", "INFO"))
    logger.info("Starting Terrapod runner listener")

    listener = RunnerListener()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    _handle_signals()

    try:
        loop.run_until_complete(listener.start())
    except KeyboardInterrupt:
        _shutdown.set()
    finally:
        loop.close()
        logger.info("Listener stopped")


if __name__ == "__main__":
    main()
