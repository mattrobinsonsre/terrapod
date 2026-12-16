"""Service layer for terraform/tofu CLI binary caching.

Pull-through cache: on first request, downloads the binary from upstream
(releases.hashicorp.com for terraform, GitHub releases for tofu),
stores it in object storage, and returns a presigned download URL.
Subsequent requests serve from cache.
"""

import re
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.metrics import BINARY_CACHE_REQUESTS
from terrapod.config import settings
from terrapod.db.models import CachedBinary
from terrapod.http_retry import arequest_with_retry
from terrapod.logging_config import get_logger
from terrapod.services.artifact_verification import VerificationError, verify_binary
from terrapod.services.cache_errors import CacheOnlyError, UpstreamArtifactMissing
from terrapod.services.cache_object_keys import binary_storage_key
from terrapod.services.hashing_stream import HashingStream
from terrapod.services.platform_tools import (
    DESCRIBED_TOOLS,
    PLATFORM_TOOLS,
    configured_version,
    verify_platform_tool,
)
from terrapod.services.platform_tools import (
    SPECS as PLATFORM_TOOL_SPECS,
)
from terrapod.services.platform_tools import (
    download_url as _platform_download_url,
)
from terrapod.storage.keys import (
    binary_cache_key,
    binary_cache_sums_key,
    binary_cache_sums_sig_key,
)
from terrapod.storage.protocol import ObjectStore

logger = get_logger(__name__)

# The per-workspace CLI tools: partial-version resolution, prerelease tiering,
# and -- for the three whose publisher signs one -- GPG-signed manifests.
#
# `pulumi` joined them in #1559, when the Pulumi CLI version stopped being one
# operator-pinned value per deployment and became a property of the workspace,
# like the Terraform/OpenTofu version it sits beside in `engine_version`. It is
# a CLI tool in every sense this module cares about -- resolved from a partial,
# subject to `allow_prerelease`, listed per version -- and differs only in where
# its upstream facts live (services/platform_tools.py still owns its asset
# layout) and in having no signature to check. See CHECKSUM_ONLY_TOOLS.
CLI_TOOLS = {"terraform", "tofu", "terragrunt", "pulumi", "node", "go", "dotnet"}

#: Tools with no GPG-signed SHA256SUMS MANIFEST, so this cache checks the
#: artifact's SHA-256 against a checksum the publisher published rather than a
#: signed manifest. Verification is fail-closed either way.
#:
#: **That is not the same as "signs nothing", which this said until #2811.**
#: trivy, syft and checkov each publish signing material in another shape and
#: `platform_tool_signatures` verifies it ON TOP of the checksum below -- so a
#: change here that skips the `signature` step because "these sign nothing"
#: would silently drop signature verification for three of the eight while
#: `verify: signature` went on reporting as the default. Only opa, pulumi and
#: the language runtimes genuinely have nothing to check.
#:
#: Exactly the set whose upstream asset layout services/platform_tools.py
#: describes, which is why it is defined from DESCRIBED_TOOLS.
CHECKSUM_ONLY_TOOLS = DESCRIBED_TOOLS
# The platform-scoped tools (#1208): one operator-pinned version per deployment,
# no partial resolution, and no GPG-signed manifest -- but three of the four DO
# have a signature, checked by `platform_tool_signatures`. They share this cache's
# storage, route and warm path — see services/platform_tools.py for why they are
# fetched rather than baked into the images.
VALID_TOOLS = CLI_TOOLS | PLATFORM_TOOLS
VALID_OS = {"linux", "darwin", "windows", "freebsd", "openbsd", "solaris"}
VALID_ARCH = {"amd64", "arm64", "arm", "386"}

# Redis key prefix and TTL for version resolution cache
_VERSION_CACHE_PREFIX = "tp:version_resolve"
_VERSION_CACHE_TTL = 3600  # 1 hour

# Pre-release stability tiers, least → most stable.
# Both terraform and tofu use these suffixes (tofu does not emit "dev").
_PRERELEASE_TAGS = ("dev", "alpha", "beta", "rc")
_STABILITY_RANK = {"dev": 1, "alpha": 2, "beta": 3, "rc": 4, "stable": 5}
# Floor imposed by the allow_prerelease policy value — the lowest rank accepted.
_POLICY_FLOOR = {
    "none": _STABILITY_RANK["stable"],
    "rc": _STABILITY_RANK["rc"],
    "beta": _STABILITY_RANK["beta"],
    "alpha": _STABILITY_RANK["alpha"],
    "dev": _STABILITY_RANK["dev"],
}


def _parse_stability(version: str) -> str:
    """Return the stability tier of a version string.

    Returns 'stable' for GA versions (e.g. '1.15.0'), or the matching
    pre-release tier name (e.g. 'rc' for '1.15.0-rc2').
    """
    for tag in _PRERELEASE_TAGS:
        if f"-{tag}" in version:
            return tag
    return "stable"


def _is_version_allowed(version: str, policy: str) -> bool:
    """True if `version` satisfies the pre-release `policy`."""
    return _STABILITY_RANK[_parse_stability(version)] >= _POLICY_FLOOR.get(
        policy, _STABILITY_RANK["stable"]
    )


#: PEP 440 spells a pre-release WITHOUT the hyphen the CLI tools use -- `2.21.5rc1`,
#: not `2.21.5-rc1` -- and allows several spellings per tier. `_parse_stability`
#: above looks for `-rc`/`-beta`/`-alpha`/`-dev`, so handed a PyPI version it
#: returns "stable" for every one of them and the policy silently never fires.
#: That is why this exists rather than reusing it; the TIERS are shared, so a
#: deployment's `allow_prerelease` means the same thing for both.
#:
#: `.postN` is deliberately absent: a post-release is a packaging fix on top of a
#: release, so it is at least as stable as the release it follows.
_PEP440_STABILITY = (
    (re.compile(r"\.dev\d*$", re.I), "dev"),
    (re.compile(r"(a|alpha)\d*$", re.I), "alpha"),
    (re.compile(r"(b|beta)\d*$", re.I), "beta"),
    (re.compile(r"(rc|c|pre|preview)\d*$", re.I), "rc"),
)


def pep440_stability(version: str) -> str:
    """The stability tier of a PyPI version string, in `_STABILITY_RANK`'s terms."""
    v = (version or "").strip()
    for pattern, tier in _PEP440_STABILITY:
        if pattern.search(v):
            return tier
    return "stable"


def is_pypi_version_allowed(version: str, policy: str | None = None) -> bool:
    """Whether a PyPI version satisfies this deployment's pre-release policy.

    The same policy that gates a CLI tool's version (`allow_prerelease`), applied
    to a package version. A deployment set to GA only must not end up running an
    ansible-core release candidate just because PyPI spells "rc" differently from
    GitHub.
    """
    if policy is None:
        policy = settings.registry.binary_cache.allow_prerelease
    return _STABILITY_RANK[pep440_stability(version)] >= _POLICY_FLOOR.get(
        policy, _STABILITY_RANK["stable"]
    )


def _version_sort_key(v: str) -> tuple:
    """Sort key giving correct ordering across stable + pre-release versions.

    Orders: 1.15.0 > 1.15.0-rc2 > 1.15.0-rc1 > 1.15.0-beta1 > 1.15.0-alpha2.
    Base x.y.z components compare first; within the same base, stability rank
    then intra-tier number decide.
    """
    base = v
    tier_rank = _STABILITY_RANK["stable"]
    tier_num = 0
    for tag in _PRERELEASE_TAGS:
        marker = f"-{tag}"
        idx = v.find(marker)
        if idx != -1:
            base = v[:idx]
            suffix = v[idx + len(marker) :]
            tier_rank = _STABILITY_RANK[tag]
            # Publishers disagree about the separator: HashiCorp writes `-rc2`,
            # Pulumi `-rc.1`, and Pulumi's alphas carry a `+<sha>` build tag
            # after the number. Take the leading digits of whatever follows, so
            # every spelling orders within its tier instead of collapsing to 0
            # and making "newest" arbitrary (#1559).
            digits = ""
            for ch in suffix.lstrip("."):
                if not ch.isdigit():
                    break
                digits += ch
            tier_num = int(digits) if digits else 0
            break
    try:
        base_parts = tuple(int(x) for x in base.split("."))
    except ValueError:
        base_parts = (0,)
    return base_parts + (tier_rank, tier_num)


def _sealed() -> bool:
    """Sealed (cache-only) mode — never fetch upstream."""
    return settings.registry.cache_only


async def _cached_versions(db: AsyncSession, tool: str, os_: str | None = None) -> list[str]:
    """Distinct versions present in the binary cache for a tool, newest first
    (with major.minor shortcuts), shaped like ``list_available_versions``."""
    query = select(CachedBinary.version).where(CachedBinary.tool == tool)
    if os_ is not None:
        query = query.where(CachedBinary.os == os_)
    result = await db.execute(query.distinct())
    versions = sorted({row[0] for row in result.all()}, key=_version_sort_key, reverse=True)
    shortcuts: list[str] = []
    seen: set[str] = set()
    for v in versions:
        parts = v.split(".")
        if len(parts) >= 2:
            sc = f"{parts[0]}.{parts[1]}"
            if sc not in seen:
                seen.add(sc)
                shortcuts.append(sc)
    return shortcuts + versions


def _pick_cached_version(full: list[str], partial: str) -> str | None:
    """Pick the best match for a partial version from a NEWEST-FIRST list of
    full x.y.z versions. Empty/'latest' → newest; 'x.y' → newest 'x.y.*';
    exact 'x.y.z' → itself. Returns None when nothing matches. Pure (no I/O)."""
    want = (partial or "").strip()
    if want and want.lower() != "latest" and len(want.split(".")) >= 3:
        return want  # exact — honoured; cache lookup errors later if absent
    candidates = full
    if want and want.lower() != "latest":
        prefix = want + "."
        candidates = [v for v in full if v.startswith(prefix)]
    return candidates[0] if candidates else None


async def _sealed_resolve(tool: str, partial: str) -> str:
    """Resolve a partial version against ONLY cached entries (sealed mode).

    Picks the highest cached x.y.z matching the partial; an exact x.y.z is
    returned as-is (the subsequent cache lookup surfaces an actionable error if
    it isn't present). Raises CacheOnlyError when nothing cached matches.
    """
    from terrapod.db.session import get_db_session

    async with get_db_session() as db:
        full = [v for v in await _cached_versions(db, tool) if len(v.split(".")) >= 3]

    picked = _pick_cached_version(full, partial)
    if picked is not None:
        return picked

    raise CacheOnlyError(
        f"No cached {tool} version matches {partial or 'latest'!r} and sealed "
        f"(cache_only) mode is enabled. Pre-populate it via the bulk-warm admin "
        f"endpoint before sealing, or disable registry.cache_only."
    )


async def get_or_cache_binary(
    db: AsyncSession,
    storage: ObjectStore,
    tool: str,
    version: str,
    os_: str,
    arch: str,
) -> str:
    """Get a cached binary or fetch from upstream on cache miss.

    Returns a presigned download URL.
    """
    if tool not in VALID_TOOLS:
        raise ValueError(f"Invalid tool: {tool}. Must be one of {VALID_TOOLS}")
    if os_ not in VALID_OS:
        raise ValueError(f"Invalid OS: {os_}. Must be one of {VALID_OS}")
    if arch not in VALID_ARCH:
        raise ValueError(f"Invalid arch: {arch}. Must be one of {VALID_ARCH}")

    # The prerelease policy governs the *per-workspace* CLI tools, where a user
    # picks the version. Platform tools are pinned by the operator in Helm — if
    # they deliberately pin an OPA release candidate, second-guessing them with a
    # policy aimed at a different decision would just be confusing.
    policy = settings.registry.binary_cache.allow_prerelease
    if tool in CLI_TOOLS and not _is_version_allowed(version, policy):
        raise ValueError(
            f"Pre-release version {version!r} is not allowed by the current "
            f"binary_cache.allow_prerelease policy ({policy!r}). Set the "
            f"policy to 'rc', 'beta', 'alpha', or 'dev' to permit it."
        )

    # Check cache
    cached = await _get_cached(db, tool, version, os_, arch)
    if cached is not None:
        BINARY_CACHE_REQUESTS.labels(tool=tool, result="hit").inc()
        # Touch last_accessed_at for retention tracking
        cached.last_accessed_at = datetime.now(UTC)
        await db.flush()
        key = binary_storage_key(cached)
        presigned = await storage.presigned_get_url(key)
        return presigned.url

    # Cache miss
    BINARY_CACHE_REQUESTS.labels(tool=tool, result="miss").inc()

    # Sealed (cache-only) mode: never fetch upstream — surface an actionable error.
    if _sealed():
        raise CacheOnlyError(
            f"{tool} {version} ({os_}/{arch}) is not in the cache and sealed "
            f"(cache_only) mode is enabled. Pre-populate it via the bulk-warm admin "
            f"endpoint (POST /api/terrapod/v1/admin/binary-cache/warm-bulk) before "
            f"sealing, or disable registry.cache_only."
        )

    logger.info(
        "Binary cache miss, fetching from upstream",
        tool=tool,
        version=version,
        os=os_,
        arch=arch,
    )

    if tool in DESCRIBED_TOOLS:
        # Raises UnsupportedPlatformError for an os/arch the publisher does not
        # build — clearer than letting it 404 downstream.
        download_url = _platform_download_url(tool, version, os_, arch)
        content_type = PLATFORM_TOOL_SPECS[tool].content_type
    elif tool == "terraform":
        download_url = _terraform_download_url(version, os_, arch)
        content_type = "application/zip"
    elif tool == "terragrunt":
        # terragrunt ships a bare per-platform binary, not a zip.
        download_url = _terragrunt_download_url(version, os_, arch)
        content_type = "application/octet-stream"
    else:
        download_url = _tofu_download_url(version, os_, arch)
        content_type = "application/zip"

    # Stream directly to object storage — never buffer the artifact in memory
    # (the checkov bundle alone is ~60MB).
    key = binary_cache_key(tool, version, os_, arch)
    try:
        shasum, sha512, size_bytes = await _fetch_and_store_binary(
            storage, key, download_url, content_type=content_type
        )
    except httpx.HTTPStatusError as exc:
        # A 404 is the publisher saying this artifact does not exist, which is
        # final. Left as a generic exception it became a 502, and a 502 is what
        # the runner's download helper retries — so a deterministic absence was
        # retried twice and then reported as a gateway error naming nothing
        # (#2066). Distinguish it here, at the only place that knows both the
        # coordinates and the upstream status.
        if exc.response.status_code == 404:
            raise UpstreamArtifactMissing(
                f"{tool} {version} publishes no artifact for {os_}/{arch}: "
                f"{download_url} returned 404. Pin a version whose publisher ships "
                f"this platform, or point the mirror at one that does."
            ) from exc
        raise

    # Integrity gate (#607): verify the downloaded binary against the publisher's
    # signed SHA256SUMS before recording it. The DB row is what gates serving
    # (no row → cache miss → never returned), so verifying before the INSERT
    # below means a tampered binary is never served. On failure we also delete
    # the just-written object so it doesn't linger orphaned in storage. The
    # binary is *executed* on every run, so this is fail-closed by default.
    #
    # Platform tools (#1208) take the same gate with different material: none of
    # the four publishes a GPG-signed manifest, so this step is a checksum against
    # the publisher's own published sum. Same fail-closed behaviour. The signature
    # for trivy, syft and checkov is checked after this, not instead of it.
    manifest: bytes = b""
    sig: bytes | None = None
    if tool in CHECKSUM_ONLY_TOOLS:
        # No GPG-signed MANIFEST exists to check here -- which for trivy, syft and
        # checkov is not the same as no signature at all: those are verified by
        # `platform_tool_signatures` on top of this checksum, not instead of it.
        # A platform tool reads its own switch; a
        # CLI tool reads the binary cache's, where `signature` means "the
        # strongest available", which for these is the publisher's checksum.
        level = (
            settings.registry.platform_tools.verify
            if tool in PLATFORM_TOOLS
            else settings.registry.binary_cache.verify
        )
        try:
            async with httpx.AsyncClient(follow_redirects=True) as vclient:
                await verify_platform_tool(
                    vclient,
                    tool,
                    version,
                    os_,
                    arch,
                    {"sha256": shasum, "sha512": sha512},
                    level=level,
                )
        except VerificationError:
            await storage.delete(key)
            BINARY_CACHE_REQUESTS.labels(tool=tool, result="verify_failed").inc()
            raise
    elif (verify_level := settings.registry.binary_cache.verify) != "off":
        try:
            async with httpx.AsyncClient(follow_redirects=True) as vclient:
                manifest, sig = await verify_binary(
                    vclient, tool, version, os_, arch, shasum, level=verify_level
                )
        except VerificationError:
            await storage.delete(key)
            BINARY_CACHE_REQUESTS.labels(tool=tool, result="verify_failed").inc()
            raise
        # Persist the signed manifest + sig so the runner can independently
        # re-verify the executable against the publisher's signature with its
        # own pinned key — no upstream reach needed (#607). Only when we have
        # both (signature mode); checksum mode has no sig to serve.
        if sig is not None:
            await storage.put(
                binary_cache_sums_key(tool, version), manifest, content_type="text/plain"
            )
            await storage.put(
                binary_cache_sums_sig_key(tool, version),
                sig,
                content_type="application/pgp-signature",
            )

    # Record in database. Two concurrent cache misses for the same
    # (tool, version, os, arch) — typical when two runners spin up
    # within milliseconds of each other against an empty cache — both
    # successfully stream the binary into object storage (object writes
    # are idempotent: same content, same key) but only the first INSERT
    # wins on the `uq_cached_binaries` unique constraint. The loser
    # gets a `UniqueViolationError`; we treat that as "lost the race,
    # serve from the row the winner just inserted" rather than letting
    # it bubble out as a 5xx to the runner.
    entry = CachedBinary(
        tool=tool,
        version=version,
        os=os_,
        arch=arch,
        shasum=shasum,
        download_url=download_url,
    )
    db.add(entry)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        logger.info(
            "Binary cache race — another fetcher won; serving from existing row",
            tool=tool,
            version=version,
            os=os_,
            arch=arch,
        )
    else:
        logger.info(
            "Binary cached",
            tool=tool,
            version=version,
            os=os_,
            arch=arch,
            size_bytes=size_bytes,
        )

    presigned = await storage.presigned_get_url(key)
    return presigned.url


async def get_or_cache_sums(storage: ObjectStore, tool: str, version: str) -> tuple[bytes, bytes]:
    """Return the (SHA256SUMS, detached-sig) bytes for a tool/version (#607).

    Serves the runner's cache-path executable verification: the runner fetches
    these and re-verifies the downloaded binary against the publisher signature
    with its own pinned key. Lazily fetches from upstream + verifies + persists
    if not already cached (e.g. a binary cached before this feature shipped).
    Raises on unverifiable/unavailable material — fail closed.
    """
    if tool not in VALID_TOOLS:
        raise ValueError(f"Invalid tool: {tool}. Must be one of {VALID_TOOLS}")
    if tool in CHECKSUM_ONLY_TOOLS:
        # No signed manifest exists for any of these publishers, so there is
        # nothing to serve and nothing for a runner to re-verify against. Say so
        # rather than 404-ing as if the cache were merely cold.
        raise ValueError(
            f"{tool} publishes no GPG-signed SHA256SUMS — it is verified by "
            f"checksum at fetch time, not by a served signature."
        )

    sums_key = binary_cache_sums_key(tool, version)
    sig_key = binary_cache_sums_sig_key(tool, version)
    if await storage.exists(sums_key) and await storage.exists(sig_key):
        return await storage.get(sums_key), await storage.get(sig_key)

    # Sealed (cache-only) mode: never fetch the manifest/sig from upstream.
    if _sealed():
        raise CacheOnlyError(
            f"SHA256SUMS for {tool} {version} are not cached and sealed (cache_only) "
            f"mode is enabled. They are persisted when the binary is warmed under "
            f"verify=signature — re-warm it before sealing, or disable registry.cache_only."
        )

    # Not persisted yet — fetch from upstream, verify the signature against the
    # pinned publisher key, persist, and return. Import locally to avoid a
    # module-load cycle (artifact_verification imports config, not this module).
    from terrapod.services.artifact_verification import fetch_sums_and_sig

    async with httpx.AsyncClient(follow_redirects=True) as client:
        manifest, sig = await fetch_sums_and_sig(client, tool, version, level="signature")
    if sig is None:  # pragma: no cover - signature level always returns a sig
        raise ValueError("no signature available for SHA256SUMS")
    await storage.put(sums_key, manifest, content_type="text/plain")
    await storage.put(sig_key, sig, content_type="application/pgp-signature")
    return manifest, sig


async def list_cached_binaries(
    db: AsyncSession,
    tool: str | None = None,
) -> list[CachedBinary]:
    """List cached binaries, optionally filtered by tool."""
    stmt = select(CachedBinary).order_by(CachedBinary.cached_at.desc())
    if tool is not None:
        stmt = stmt.where(CachedBinary.tool == tool)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def purge_binary(
    db: AsyncSession,
    storage: ObjectStore,
    tool: str,
    version: str,
) -> int:
    """Purge all cached binaries for a tool+version. Returns count deleted."""
    result = await db.execute(
        select(CachedBinary).where(
            CachedBinary.tool == tool,
            CachedBinary.version == version,
        )
    )
    entries = list(result.scalars().all())
    for entry in entries:
        key = binary_storage_key(entry)
        await storage.delete(key)
        await db.delete(entry)

    await db.flush()
    return len(entries)


async def warm_binary(
    db: AsyncSession,
    storage: ObjectStore,
    tool: str,
    version: str,
    os_: str,
    arch: str,
) -> str:
    """Pre-warm a binary into the cache. Returns presigned URL.

    Resolves a partial version (e.g. "1.12" → "1.12.3") first, so warm
    manifests / bulk-warm entries can use major.minor like the CLI does.
    """
    resolved = await resolve_version(tool, version)
    return await get_or_cache_binary(db, storage, tool, resolved, os_, arch)


# --- Available Versions ---


async def list_available_versions(tool: str) -> list[str]:
    """List available stable versions for a tool, newest first.

    Fetches from upstream and caches in Redis for 1 hour.
    Returns both exact versions and major.minor shortcuts.
    """
    if tool not in VALID_TOOLS:
        raise ValueError(f"Invalid tool: {tool}. Must be one of {VALID_TOOLS}")

    # A platform tool has exactly one version: the one this deployment pins
    # (#1208). There is no menu to offer and no upstream index to consult.
    if tool in PLATFORM_TOOLS:
        return [configured_version(tool)]

    # Sealed mode: list ONLY cached versions, never the upstream index.
    if _sealed():
        from terrapod.db.session import get_db_session

        async with get_db_session() as db:
            return await _cached_versions(db, tool)

    # Check Redis cache
    cache_key = f"tp:versions:{tool}"
    try:
        from terrapod.redis.client import get_redis_client

        redis = get_redis_client()
        cached = await redis.get(cache_key)
        if cached:
            import json

            raw = cached.decode() if isinstance(cached, bytes) else cached
            return json.loads(raw)
    except Exception:
        pass

    if tool == "terraform":
        versions = await _fetch_terraform_versions()
    elif tool == "pulumi":
        versions = await _fetch_pulumi_versions()
    elif tool == "node":
        versions = await _fetch_node_versions()
    elif tool == "go":
        versions = await _fetch_go_versions()
    elif tool == "dotnet":
        versions = await _fetch_dotnet_versions()
    elif tool == "terragrunt":
        versions = await _fetch_terragrunt_versions()
    else:
        versions = await _fetch_tofu_versions()

    # Sort descending (stability-aware so pre-release versions sort correctly)
    versions.sort(key=_version_sort_key, reverse=True)

    # Add major.minor shortcuts (deduplicated, in order)
    shortcuts: list[str] = []
    seen: set[str] = set()
    for v in versions:
        parts = v.split(".")
        if len(parts) >= 2:
            shortcut = f"{parts[0]}.{parts[1]}"
            if shortcut not in seen:
                seen.add(shortcut)
                shortcuts.append(shortcut)

    result = shortcuts + versions

    # Cache in Redis
    try:
        import json

        from terrapod.redis.client import get_redis_client

        redis = get_redis_client()
        await redis.setex(cache_key, 3600, json.dumps(result))
    except Exception:
        pass

    return result


async def _fetch_terraform_versions() -> list[str]:
    """Fetch terraform versions from the configured terraform version index
    (default releases.hashicorp.com; overridable via
    `binary_cache.terraform_version_index_url` for internal mirrors).

    Filters by the configured allow_prerelease policy: stable-only by default,
    or includes rc/beta/alpha/dev tiers down to the configured floor.
    """
    url = settings.registry.binary_cache.terraform_version_index_url
    async with httpx.AsyncClient(timeout=30.0) as client:
        # Upstream GET — idempotent by method; retried on flaky-upstream
        # transient failures (connection errors, read-timeouts, 5xx).
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url)
        resp.raise_for_status()
        data = resp.json()

    policy = settings.registry.binary_cache.allow_prerelease
    versions = []
    for v in data.get("versions", {}):
        if not _is_version_allowed(v, policy):
            continue
        parts = v.split("-")[0].split(".")
        if len(parts) >= 3:
            versions.append(v)
    return versions


# Official OpenTofu version index (the default for tofu_version_index_url) — the
# same one OpenTofu's own installer uses. We resolve tofu versions from here
# instead of the GitHub releases API, which is rate-limited (60 req/hr
# unauthenticated) and routinely 504s from CI/cloud IPs. When that listing
# failed, the binary cache could not resolve a partial version (e.g. "1.12") and
# 502'd the runner, which then dead-ended because it had no fully-qualified
# version to fall back on (#338). This CDN-backed static JSON is not
# rate-limited. Version ids carry NO leading "v" and include pre-releases as
# "x.y.z-suffix", so the allow_prerelease policy still applies on the string.
# Operators can override the source via `binary_cache.tofu_version_index_url`
# (an internal mirror must serve the same `{"versions": [{"id": ...}]}` shape).


async def _fetch_tofu_version_ids() -> list[str]:
    """Return every OpenTofu release version id from the configured index."""
    url = settings.registry.binary_cache.tofu_version_index_url
    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url)
        resp.raise_for_status()
        data = resp.json()
    return [v["id"] for v in data.get("versions", []) if v.get("id")]


async def _fetch_tofu_versions() -> list[str]:
    """Fetch the list of installable tofu versions (allow_prerelease applied)."""
    policy = settings.registry.binary_cache.allow_prerelease
    versions = []
    for version in await _fetch_tofu_version_ids():
        if not _is_version_allowed(version, policy):
            continue
        parts = version.split("-")[0].split(".")
        if len(parts) >= 3:
            versions.append(version)
    return versions


async def _fetch_terragrunt_versions() -> list[str]:
    """Fetch terragrunt versions from GitHub releases (gruntwork-io/terragrunt).

    Same shape as `_fetch_tofu_versions`: GitHub's `prerelease` flag plus the
    configured allow_prerelease policy gate which versions are offered.
    """
    url = settings.registry.binary_cache.terragrunt_version_index_url
    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url, params={"per_page": 100})
        resp.raise_for_status()
        releases = resp.json()

    policy = settings.registry.binary_cache.allow_prerelease
    versions = []
    for release in releases:
        tag = release.get("tag_name", "")
        version = tag.lstrip("v")
        if not _is_version_allowed(version, policy):
            continue
        parts = version.split("-")[0].split(".")
        if len(parts) >= 3:
            versions.append(version)
    return versions


# --- Version Resolution ---


async def resolve_version(tool: str, partial_version: str) -> str:
    """Resolve a partial version (e.g. '1.9') to the latest exact version (e.g. '1.9.8').

    Handles:
    - Empty/None/"latest" → latest stable version
    - Two-component (x.y) → latest x.y.z patch
    - Three-component (x.y.z) → returned as-is

    Results are cached in Redis for 1 hour.
    """
    # Platform tools are pinned exactly in Helm (#1208) — there is nothing to
    # resolve. An empty/"latest" request means "whatever this deployment pins",
    # which is the same answer sealed or not, so this precedes the sealed branch.
    if tool in PLATFORM_TOOLS:
        want = (partial_version or "").strip()
        return configured_version(tool) if not want or want.lower() == "latest" else want

    # Sealed mode: resolve ONLY against cached entries, never the upstream index.
    if _sealed():
        return await _sealed_resolve(tool, partial_version)

    # Normalize empty, None, or "latest" to the latest stable release
    if not partial_version or partial_version.strip().lower() == "latest":
        versions = await list_available_versions(tool)
        # list_available_versions returns shortcuts first, then full versions
        # Find the first full x.y.z version
        for v in versions:
            if len(v.split(".")) >= 3:
                return v
        raise ValueError(f"No stable versions found for {tool}")

    parts = partial_version.split(".")
    if len(parts) >= 3:
        return partial_version  # Already exact

    # Check Redis cache
    try:
        from terrapod.redis.client import get_redis_client

        redis = get_redis_client()
        cache_key = f"{_VERSION_CACHE_PREFIX}:{tool}:{partial_version}"
        cached = await redis.get(cache_key)
        if cached:
            return cached.decode() if isinstance(cached, bytes) else cached
    except Exception:
        pass  # Redis unavailable — resolve without cache

    if tool == "terraform":
        resolved = await _resolve_terraform_version(partial_version)
    elif tool == "tofu":
        resolved = await _resolve_tofu_version(partial_version)
    elif tool == "terragrunt":
        resolved = await _resolve_terragrunt_version(partial_version)
    elif tool == "pulumi":
        resolved = await _resolve_pulumi_version(partial_version)
    elif tool == "node":
        resolved = await _resolve_node_version(partial_version)
    elif tool == "go":
        resolved = await _resolve_go_version(partial_version)
    elif tool == "dotnet":
        resolved = await _resolve_dotnet_version(partial_version)
    else:
        return partial_version

    # Cache the result
    try:
        from terrapod.redis.client import get_redis_client

        redis = get_redis_client()
        await redis.setex(cache_key, _VERSION_CACHE_TTL, resolved)
    except Exception:
        pass

    logger.info(
        "Resolved partial version",
        tool=tool,
        partial=partial_version,
        resolved=resolved,
    )
    return resolved


async def _resolve_terraform_version(partial: str) -> str:
    """Resolve partial terraform version via the configured terraform version
    index (default releases.hashicorp.com; see terraform_version_index_url).

    Honors the allow_prerelease policy: pre-release versions are only
    considered when explicitly permitted.
    """
    url = settings.registry.binary_cache.terraform_version_index_url
    prefix = f"{partial}."
    policy = settings.registry.binary_cache.allow_prerelease

    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url)
        resp.raise_for_status()
        data = resp.json()

    versions = data.get("versions", {})
    matching = []
    for v in versions:
        if not v.startswith(prefix):
            continue
        if not _is_version_allowed(v, policy):
            continue
        matching.append(v)

    if not matching:
        logger.warning("No matching terraform version found", partial=partial, policy=policy)
        return partial

    matching.sort(key=_version_sort_key)
    return matching[-1]


async def _resolve_tofu_version(partial: str) -> str:
    """Resolve a partial tofu version (e.g. "1.12") to the highest matching
    exact release via the official OpenTofu version index (#338).

    Honors the allow_prerelease policy: pre-release versions are only
    considered when explicitly permitted.
    """
    prefix = f"{partial}."  # index ids carry no leading "v"
    policy = settings.registry.binary_cache.allow_prerelease

    matching = []
    for version in await _fetch_tofu_version_ids():
        if not version.startswith(prefix):
            continue
        if not _is_version_allowed(version, policy):
            continue
        matching.append(version)

    if not matching:
        logger.warning("No matching tofu version found", partial=partial, policy=policy)
        return partial

    matching.sort(key=_version_sort_key)
    return matching[-1]


async def _resolve_terragrunt_version(partial: str) -> str:
    """Resolve partial terragrunt version via GitHub releases (gruntwork-io/terragrunt).

    Mirrors `_resolve_tofu_version`; honors the allow_prerelease policy.
    """
    url = settings.registry.binary_cache.terragrunt_version_index_url
    prefix = f"v{partial}."
    policy = settings.registry.binary_cache.allow_prerelease

    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url, params={"per_page": 100})
        resp.raise_for_status()
        releases = resp.json()

    matching = []
    for release in releases:
        tag = release.get("tag_name", "")
        if not tag.startswith(prefix):
            continue
        version = tag.lstrip("v")
        if not _is_version_allowed(version, policy):
            continue
        matching.append(version)

    if not matching:
        logger.warning("No matching terragrunt version found", partial=partial, policy=policy)
        return partial

    matching.sort(key=_version_sort_key)
    return matching[-1]


async def _fetch_pulumi_versions() -> list[str]:
    """Fetch Pulumi CLI versions from GitHub releases (pulumi/pulumi).

    The same shape and the same caveat as terragrunt's: Pulumi publishes no
    static version index of its own -- only a plain-text "latest version"
    endpoint, which cannot answer "what is the newest 3.208.x" -- so this reads
    the GitHub releases API and inherits its rate limit. One page covers well
    over a year of releases; an operator who needs to resolve a partial older
    than that, or who is being rate-limited, points
    `binary_cache.pulumi_version_index_url` at a mirror serving the same shape.
    """
    url = settings.registry.binary_cache.pulumi_version_index_url
    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url, params={"per_page": 100})
        resp.raise_for_status()
        releases = resp.json()

    policy = settings.registry.binary_cache.allow_prerelease
    versions = []
    for release in releases:
        tag = release.get("tag_name", "")
        version = tag.lstrip("v")
        if not _is_version_allowed(version, policy):
            continue
        parts = version.split("-")[0].split(".")
        if len(parts) >= 3:
            versions.append(version)
    return versions


async def _node_index() -> list[str]:
    """Every Node release version from the configured index, newest first.

    Node publishes a static, CDN-backed `index.json` -- no rate limit and the
    whole history, which is better material than the GitHub releases API pulumi
    and terragrunt have to use. Entries carry a leading "v".
    """
    url = settings.registry.binary_cache.node_version_index_url
    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url)
        resp.raise_for_status()
        return [str(r.get("version", "")).lstrip("v") for r in resp.json()]


async def _fetch_node_versions() -> list[str]:
    """Node versions this deployment will offer."""
    policy = settings.registry.binary_cache.allow_prerelease
    versions = []
    for version in await _node_index():
        if not version or not _is_version_allowed(version, policy):
            continue
        if len(version.split("-")[0].split(".")) >= 3:
            versions.append(version)
    return versions


async def _fetch_dotnet_versions() -> list[str]:
    """The latest SDK of every .NET channel this deployment will offer.

    Channels, not every patch: .NET publishes its per-release detail in a
    separate document per channel, and listing every SDK ever shipped would mean
    fetching all of them to answer one question nobody asks.
    """
    from terrapod.services.platform_tools import _dotnet_channel_index

    policy = settings.registry.binary_cache.allow_prerelease
    out = []
    for entry in await _dotnet_channel_index():
        sdk = str(entry.get("latest-sdk", ""))
        if sdk and _is_version_allowed(sdk, policy):
            out.append(sdk)
    return out


async def _resolve_dotnet_version(partial: str) -> str:
    """Resolve a .NET version. A channel (`9.0`) becomes that channel's latest SDK.

    Unlike the others this is not "the newest with that prefix": .NET's channel
    metadata states which SDK is current, and that is the answer it intends.
    """
    from terrapod.services.platform_tools import _dotnet_channel_index

    for entry in await _dotnet_channel_index():
        if str(entry.get("channel-version")) == partial:
            sdk = str(entry.get("latest-sdk", ""))
            if sdk:
                return sdk
    return partial


async def _go_versions() -> list[str]:
    """Every Go release version from the index, newest first, without the `go`."""
    from terrapod.services.platform_tools import _go_index

    return [str(r.get("version", "")).removeprefix("go") for r in await _go_index()]


async def _fetch_go_versions() -> list[str]:
    """Go versions this deployment will offer."""
    policy = settings.registry.binary_cache.allow_prerelease
    out = []
    for v in await _go_versions():
        if not v or not _is_version_allowed(v, policy):
            continue
        # Go ships `1.25` as a real release, not only `1.25.0`, so the
        # three-component filter the other tools use would hide every `.0`.
        if len(v.split("-")[0].split(".")) >= 2:
            out.append(v)
    return out


async def _resolve_go_version(partial: str) -> str:
    """Resolve a partial Go version (`1.25` -> the newest 1.25.x).

    An exact `1.25` is also a real Go release, so a partial that matches nothing
    more specific falls back to itself rather than failing.
    """
    policy = settings.registry.binary_cache.allow_prerelease
    prefix = f"{partial}."
    matching = [
        v for v in await _go_versions() if v.startswith(prefix) and _is_version_allowed(v, policy)
    ]
    if not matching:
        logger.warning("No matching go version found", partial=partial, policy=policy)
        return partial
    matching.sort(key=_version_sort_key)
    return matching[-1]


async def _resolve_node_version(partial: str) -> str:
    """Resolve a partial Node version (`22` -> the newest 22.x)."""
    policy = settings.registry.binary_cache.allow_prerelease
    prefix = f"{partial}."
    matching = [
        v for v in await _node_index() if v.startswith(prefix) and _is_version_allowed(v, policy)
    ]
    if not matching:
        logger.warning("No matching node version found", partial=partial, policy=policy)
        return partial
    matching.sort(key=_version_sort_key)
    return matching[-1]


async def _resolve_pulumi_version(partial: str) -> str:
    """Resolve a partial Pulumi version via GitHub releases (pulumi/pulumi).

    Mirrors `_resolve_terragrunt_version`; honours the allow_prerelease policy.
    """
    url = settings.registry.binary_cache.pulumi_version_index_url
    prefix = f"v{partial}."
    policy = settings.registry.binary_cache.allow_prerelease

    async with httpx.AsyncClient(timeout=30.0) as client:
        # trust_env (httpx default) routes via the configured proxy/CA (#592).
        resp = await arequest_with_retry(client, "GET", url, params={"per_page": 100})
        resp.raise_for_status()
        releases = resp.json()

    matching = []
    for release in releases:
        tag = release.get("tag_name", "")
        if not tag.startswith(prefix):
            continue
        version = tag.lstrip("v")
        if not _is_version_allowed(version, policy):
            continue
        matching.append(version)

    if not matching:
        logger.warning("No matching pulumi version found", partial=partial, policy=policy)
        return partial

    matching.sort(key=_version_sort_key)
    return matching[-1]


# --- Internal helpers ---


async def cached_binary_key(
    db: AsyncSession,
    tool: str,
    version: str,
    os_: str,
    arch: str,
) -> str | None:
    """Where a cached binary's object is, read from its row.

    For a caller that needs the KEY rather than a presigned URL, so it does not
    derive one. Deriving is wrong for an operator-uploaded tool: the object is
    under `uploads/` and the derived `cache/` key holds nothing, so the caller
    reports the tool unavailable on precisely the sealed deployment that
    uploaded it because it could not fetch it (#2599).

    None when nothing is cached, which the caller must distinguish from a key:
    an absent row and a present one are different answers.
    """
    cached = await _get_cached(db, tool, version, os_, arch)
    return None if cached is None else binary_storage_key(cached)


async def _get_cached(
    db: AsyncSession,
    tool: str,
    version: str,
    os_: str,
    arch: str,
) -> CachedBinary | None:
    result = await db.execute(
        select(CachedBinary).where(
            CachedBinary.tool == tool,
            CachedBinary.version == version,
            CachedBinary.os == os_,
            CachedBinary.arch == arch,
        )
    )
    return result.scalars().first()


def _terraform_download_url(version: str, os_: str, arch: str) -> str:
    """Build the upstream download URL for a terraform binary."""
    cfg = settings.registry.binary_cache
    filename = f"terraform_{version}_{os_}_{arch}.zip"
    return f"{cfg.terraform_mirror_url}/{version}/{filename}"


def _tofu_download_url(version: str, os_: str, arch: str) -> str:
    """Build the upstream download URL for a tofu binary."""
    cfg = settings.registry.binary_cache
    filename = f"tofu_{version}_{os_}_{arch}.zip"
    return f"{cfg.tofu_mirror_url}/v{version}/{filename}"


def _terragrunt_download_url(version: str, os_: str, arch: str) -> str:
    """Build the upstream download URL for a terragrunt binary.

    Terragrunt releases a bare per-platform binary (not a zip/tarball):
    `terragrunt_<os>_<arch>` under the GitHub release `v<version>` tag. The
    os/arch tokens match Terrapod's (linux/darwin/windows × amd64/arm64).
    """
    cfg = settings.registry.binary_cache
    filename = f"terragrunt_{os_}_{arch}"
    return f"{cfg.terragrunt_mirror_url}/v{version}/{filename}"


async def _fetch_and_store_binary(
    storage: ObjectStore,
    key: str,
    url: str,
    content_type: str = "application/zip",
) -> tuple[str, str, int]:
    """Stream a binary from upstream directly into object storage.

    Returns (sha256_hex, size_bytes).
    """
    async with httpx.AsyncClient(follow_redirects=True) as client:
        async with client.stream("GET", url, timeout=300.0) as resp:
            resp.raise_for_status()
            stream = HashingStream(resp)
            await storage.put_stream(key, stream, content_type=content_type)
            return stream.sha256_hex, stream.sha512_hex, stream.size
