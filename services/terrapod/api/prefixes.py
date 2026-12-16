"""The API's path prefixes, in one place (#1529).

`/api/v1` is the canonical Terrapod-native surface. `/api/terrapod/v1` is a
deprecated alias, kept for the support window because our own runner and listener
images construct it directly and are expected to lag the API by minors.

**Why this module exists rather than a literal in each caller.** Serving the same
routes at two prefixes is easy; the hazard is the code that *matches* on a path
and makes a decision. Three places do, and each fails differently and silently if
it only knows one prefix:

* `rate_limit` gives login endpoints a much stricter limit — miss the second
  prefix and password guessing gets the general limit instead, which is a
  security regression that no test would notice;
* `follower_gate` decides what a follower node may serve — miss it and a request
  is refused, or worse allowed, on the wrong node;
* `audit_service` parses the path to derive the resource type (it matches all
  three prefixes in its own regex rather than calling this) — miss one and every
  entry falls through to the first path segment and is recorded against "api";
* the metrics `path_template` label — miss it and one endpoint becomes two series,
  so existing dashboards silently under-report.

So callers normalise first and then match the canonical form only, rather than
each maintaining its own pair of literals.

The SSO callback and SAML ACS URLs are NOT decided here. They are registered
with an operator's IdP, which validates what we send against its own allow-list,
so serving both prefixes does not make moving them safe — see
`routers/auth.py::_sso_url_prefix` and the `auth.legacy_callback_url` switch.
"""

from __future__ import annotations

from datetime import date

#: The canonical Terrapod-native API prefix.
NATIVE_PREFIX = "/api/v1"

#: The deprecated alias. See docs/deprecations.md.
NATIVE_LEGACY_PREFIX = "/api/terrapod/v1"

#: Sunset date advertised in the `Sunset` header on the alias, and published in
#: docs/deprecations.md. The 8-week floor of the support window; the real removal
#: is the later of that and two minor releases, so this is the earliest date the
#: alias could go, which is exactly what RFC 8594 asks for.
#:
#: Kept here rather than in the middleware so the header and the docs have one
#: source; a header promising a date the docs contradict is worse than none.
NATIVE_ALIAS_SUNSET = date(2027, 2, 2)


#: The TFE V2 compatibility surface — canonical (#1528).
#:
#: Named for what it is. `/api/v2` read as the API's main road when it is a
#: compatibility layer for another product's protocol, and it sat inside
#: Terrapod's own version namespace, which would have made `/api/v2` unusable
#: for a future Terrapod v2. Foreign protocols live outside that namespace.
TFE_PREFIX = "/api/tfe/v2"

#: The former location, still served. Advertised in service discovery until the
#: window closes, and the path every existing `terraform`/`tofu` client and every
#: runner image in the field already holds.
TFE_LEGACY_PREFIX = "/api/v2"

#: The provider network mirror — canonical (#1528).
#:
#: A pull-through CACHE we serve, not a registry, so it belongs with
#: `/api/v1/binary-cache` and `/api/v1/package-cache` rather than under the TFE
#: prefix; TFE does not serve a network mirror at all. Moving it off the bare
#: `/v1/` also ends the collision with `/api/v1`.
MIRROR_PREFIX = f"{NATIVE_PREFIX}/provider-mirror"

#: The former location, still served.
MIRROR_LEGACY_PREFIX = "/v1/providers"


#: Every deprecated prefix, mapped to the date its `Sunset` header advertises.
#:
#: DERIVED FROM, rather than restated beside, the middleware that emits the
#: signal. Before this map the middleware named ONE prefix by hand -- the native
#: alias -- so `/api/v2` and `/v1/providers` emitted no `Deprecation` and no
#: `Sunset` at all, while docs/deprecations.md documented a floor for all three
#: and told automated clients to act on those headers (#2817). The gap was not a
#: bug anyone wrote; it was two prefixes arriving after a hand-written list.
#:
#: So a fourth deprecated prefix is signalled by adding it here, and
#: `test_every_deprecated_prefix_is_signalled` reads this map rather than a list
#: of its own -- a list would reproduce exactly the failure above.
#:
#: All three share a date because docs/deprecations.md gives them one floor. They
#: are separate entries rather than one constant because a floor is per-prefix:
#: moving one must not silently move the others.
DEPRECATED_PREFIX_SUNSETS: dict[str, date] = {
    NATIVE_LEGACY_PREFIX: NATIVE_ALIAS_SUNSET,
    TFE_LEGACY_PREFIX: NATIVE_ALIAS_SUNSET,
    MIRROR_LEGACY_PREFIX: NATIVE_ALIAS_SUNSET,
}


def metric_path(path: str) -> str:
    """Fold a path onto ONE stable label for the Prometheus `path_template`.

    Two prefixes serve each endpoint, so without this every route reports as two
    series: a dashboard filtering one sees a fraction of the traffic and says
    nothing about it, and cardinality doubles.

    It folds onto the **legacy** name, not the canonical one, and that is
    deliberate. A dashboard or alert is a consumer holding a literal — the same
    class as an IdP allow-list or a runner's compiled-in matcher — so renaming
    the label mid-window would blank an operator's panels on an upgrade they did
    not ask for. The canonical path is what clients should call; the metric label
    is what someone's alerting already matches. They flip together at the major,
    with the rename called out in the upgrade notes.
    """
    # Longest canonical first. `MIRROR_PREFIX` (`/api/v1/provider-mirror`) sits
    # UNDER `NATIVE_PREFIX` (`/api/v1`), so checking the shorter one first would
    # fold a mirror request onto the native label and quietly file it under the
    # wrong series — which is exactly the confusion this function exists to
    # prevent.
    for canonical, legacy in sorted(
        (
            (NATIVE_PREFIX, NATIVE_LEGACY_PREFIX),
            (TFE_PREFIX, TFE_LEGACY_PREFIX),
            (MIRROR_PREFIX, MIRROR_LEGACY_PREFIX),
        ),
        key=lambda pair: len(pair[0]),
        reverse=True,
    ):
        if path == canonical:
            return legacy
        if path.startswith(canonical + "/"):
            return legacy + path[len(canonical) :]
    return path


#: Both, longest first — order matters when stripping, so that the longer prefix
#: is tried before any prefix that is a prefix of it.
NATIVE_PREFIXES: tuple[str, ...] = tuple(
    sorted((NATIVE_PREFIX, NATIVE_LEGACY_PREFIX), key=len, reverse=True)
)


def canonical_path(path: str) -> str:
    """Rewrite a request path onto the canonical native prefix.

    Returns the path unchanged when it is not on the native surface, so this is
    safe to apply to every request — `/api/v2/...`, `/oauth/...` and `/v2/...`
    pass straight through.
    """
    # The boundary check matters: without it `/api/terrapod/v1xyz` would rewrite
    # to `/api/v1xyz`. Nothing routes there today, but this function feeds two
    # security decisions and a normaliser that mangles adjacent strings is a
    # poor foundation for one.
    if path == NATIVE_LEGACY_PREFIX:
        return NATIVE_PREFIX
    if path.startswith(NATIVE_LEGACY_PREFIX + "/"):
        return NATIVE_PREFIX + path[len(NATIVE_LEGACY_PREFIX) :]
    return path


def on_native_surface(path: str) -> bool:
    """Whether a path is served by the Terrapod-native API, at either prefix."""
    return any(path.startswith(p + "/") or path == p for p in NATIVE_PREFIXES)


#: The TFE compatibility surface's prefixes, longest first.
TFE_PREFIXES: tuple[str, ...] = tuple(
    sorted((TFE_PREFIX, TFE_LEGACY_PREFIX), key=len, reverse=True)
)


def is_tfe_path(path: str) -> bool:
    """Whether a request arrived on the TFE compatibility surface.

    Both surfaces serve some of the same routes, and a field can legitimately
    differ between them: a variable's `category` goes out as `terraform` here
    and `native` on Terrapod's own surface (#1898), because `tfci` and `go-tfe`
    hold `terraform` as a constant.

    A decision, so it matches rather than mirrors — and it cannot be expressed
    as `prefix_of(...) in (TFE_PREFIX, TFE_LEGACY_PREFIX)`, which is the mistake
    worth naming: `prefix_of` answers "which *native* prefix" and falls back to
    the canonical native one, so it never returns a TFE prefix and that test is
    false for every request. Silently, and in the direction that breaks a CLI.
    """
    return any(path == p or path.startswith(p + "/") for p in TFE_PREFIXES)


def prefix_of(path: str) -> str:
    """The native prefix a request arrived on — canonical if it is neither.

    The mirror image of `canonical_path`, and needed for a different job. Some
    responses embed absolute URLs that a CLIENT then matches against its OWN
    path-scoped configuration: npm resolves `_authToken` by walking the request
    path upward, and NuGet matches credentials by source-URI prefix. For those,
    a URL must come back on the prefix the caller actually used — rewrite it to
    canonical and the client stops recognising its own credential and retries
    the follow-up request unauthenticated.

    So this is not a normalisation. Normalising is right when we are making a
    decision; mirroring is right when the client is.
    """
    for candidate in NATIVE_PREFIXES:
        if path.startswith(candidate + "/") or path == candidate:
            return candidate
    return NATIVE_PREFIX


#: The prefix for URLs handed to Terrapod's OWN software, which may be older
#: than the API that generated them: HA peers, and runner Jobs.
#:
#: Two distinct consumers, one reason. A peer mid-rolling-upgrade does not serve
#: `/api/v1` yet. A runner Job image lags the API by design (the N-2 skew
#: guarantee) and cannot be taught a new prefix retroactively — a runner already
#: deployed has the matcher it shipped with. Handing either a canonical URL is a
#: 404 they cannot recover from, and in both cases the failure is quiet: silent
#: divergence between nodes, or a runner that cannot fetch its config.
#:
#: FLIPPED to the canonical prefix in 2.0 (#2817), on the condition this comment
#: set itself: "only once every supported release serves the canonical prefix".
#: That condition is met, and it is met for BOTH consumers above rather than for
#: one of them:
#:
#: * **HA peers.** Skew between a pair is bounded to MINOR versions inside one
#:   major — `versionsCompatible` refuses a major mismatch outright, before any
#:   window applies, and docs/ha-operations.md defers to "the same skew rules that
#:   govern runners and listeners against the API". Every 2.x node serves
#:   `/api/v1`, so a 2.x peer cannot be handed a prefix it does not serve.
#: * **Runner Jobs.** The worry was that "a runner already deployed has the matcher
#:   it shipped with", which is true and is why `download.py` keeps BOTH storage
#:   spellings — asserted by `test_runner_prefix_is_canonical`, not assumed. Every
#:   2.x runner therefore resolves a canonical presigned URL.
#:
#: A 1.x peer or runner is a different MAJOR, which no skew guarantee here ever
#: promised — on the 1.x line `/api/terrapod/v1` is the canonical prefix, not an
#: alias, so that pairing was never within the window this condition was about.
#:
#: The half of the old reason that still holds, and why this stays ONE constant:
#: the two sides must agree on one prefix, and a mismatch is QUIET — silent
#: divergence between nodes, or a runner that cannot fetch its config. #2817 also
#: makes a peer 404 loud, so the one window where this could still bite (a
#: cross-major rolling upgrade, which is not a supported pairing) reports itself
#: instead of looking like an unreachable peer.
LAGGING_CONSUMER_PREFIX = NATIVE_PREFIX

#: Kept as the name the HA modules read; same value, same reason.
PEER_PREFIX = LAGGING_CONSUMER_PREFIX
