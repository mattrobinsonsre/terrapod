# AGENTS.md

Guidance for contributors and AI coding assistants working in the Terrapod
repository. If you are using an AI assistant (Claude Code, Cursor, Copilot,
Aider, etc.), point it at this file — it captures the architecture, the
contracts, the test tiers, and the conventions that keep changes consistent.
For a quick, machine-friendly map of the whole repo — entry points, the
codebase layout, the feature catalogue, and how to enable each feature — see
[`llms.txt`](llms.txt) at the repo root.

New here? Start with [`CONTRIBUTING.md`](CONTRIBUTING.md) for setup and the
contribution workflow, then come back here for the deeper architecture and
contract rules. **Contributions are very welcome — including AI-assisted
("vibe") contributions** — as long as they follow the contracts below and
ship with tests.

---

## What Terrapod is

Terrapod is a free, open-source **platform** replacement for Terraform
Enterprise. It is **not** a fork of Terraform or OpenTofu — it provides the
collaboration, governance (label-based RBAC **and OPA/Rego policy-as-code**),
state management, and UI layer that wraps around
`terraform` or `tofu` as pluggable execution backends.

**Terraform and OpenTofu come first, and the flow is theirs.** Terrapod is a
Terraform/OpenTofu orchestrator that also runs Pulumi and Ansible, not an
engine-neutral platform that happens to start with Terraform. Those two are
supported by coercing them into the same flow — one workspace per unit of state,
a run with a phase you review and a phase that executes what you reviewed,
against the same RBAC, policy, run tasks, notifications and audit trail — as far
as each engine allows.

Two things follow, and they decide arguments rather than start them:

- **A Terraform-shaped answer wins.** Where an engine offers a choice, take the
  one that lands in the existing flow: a per-workspace engine version resolved
  through the binary cache, because that is how `terraform_version` works, not a
  deployment-wide pin; the same execution hooks at the same five points; run
  options that mean what they mean on a Terraform run.
- **Where an engine cannot be coerced, say so plainly.** Ansible has no
  separable plan; Pulumi's update plans are experimental upstream and its
  previews carry no Terraform plan JSON for OPA or the scanners to read. Those
  differences stay visible in the API and the UI (#1407 §3) and are stated
  honestly in the docs — never smoothed over into implied parity, and never
  hidden by pretending a gap is a design choice.

Terrapod targets **TFE V2 API compatibility for the surface that
`terraform`, `tofu`, and `tfci` consume** — service discovery, the
cloud-block run lifecycle, variable + variable-set management, and the module
+ provider registry CLI download protocols. That subset is mounted at
`/api/tfe/v2/` and is treated as a stable contract for those clients. Everything
else — workspace/role/registry management, agent pools, **policy sets
(OPA/Rego — the open-source equivalent of TFE's Sentinel)**, notifications,
run tasks, drift detection, the SSE streams, and the runner protocol — is
Terrapod-native and lives at `/api/v1/`.

The verified CLI-consumed endpoints are catalogued in
[`docs/tfe-cli-surface.md`](docs/tfe-cli-surface.md). When extending the API:
if a route is on that list it stays at `/api/tfe/v2/`; otherwise it goes under
`/api/v1/`.

**`/api/v1` is canonical for the native API and `/api/tfe/v2` for the TFE
compatibility surface; `/api/terrapod/v1` and `/api/v2` are deprecated aliases** kept for the
support window (#1529, sunset in [`docs/deprecations.md`](docs/deprecations.md)).
Both are mounted from one helper — `include_terrapod()` in `api/app.py` — so a new
endpoint appears at both automatically. **Never mount a router at the prefix
directly**; that serves the canonical path alone and silently drops the alias,
which is a removal for a lagging runner. A guard test enforces this.

Two consequences worth knowing before you write path-matching code:

- **Code that *decides* something from a path must handle both prefixes.** Rate
  limiting and the follower gate normalise with `canonical_path()` from
  `api/prefixes.py`; audit attribution matches all three prefixes in its own
  regex; the metrics `path_template` label normalises so one endpoint stays one
  series. Each fails *silently* if it knows only one prefix — a weakened login rate limit, a misrouted follower request, an audit
  entry attributed to nothing.
- **An alias only rescues *inbound* requests.** A URL we hand a client to follow is
  fine on either prefix. A URL a third party *validates against its own list* is
  not: the SSO callback is registered with the IdP, so it is governed by the
  explicit `auth.legacy_callback_url` switch rather than moving with the routes.
  Peer-to-peer HA calls are the same shape — they use `PEER_PREFIX`, pinned to the
  alias, because a peer mid-rolling-upgrade may not serve the canonical path yet.

## Repository layout

| Path | What it is | Language |
|---|---|---|
| `services/terrapod/` | API server (FastAPI) **and** the runner listener — one codebase, different entrypoints. Implicit namespace package (no `__init__.py`). | Python 3.14 |
| `web/` | Next.js frontend + BFF (the single ingress; proxies `/api/*` to the API). | TypeScript / React |
| `go-terrapod/` | Public, canonical Go SDK for the Terrapod API. Source of truth for the Go-side view of every endpoint. | Go |
| `provider/` | `terraform-provider-terrapod` — the first-class **Terraform / OpenTofu provider for managing Terrapod itself as code** (37 `terrapod_*` resources + 16 data sources); a thin, typed wrapper over go-terrapod. See [`docs/terraform-provider.md`](docs/terraform-provider.md). | Go |
| `pulumi-provider/` | The **Pulumi provider for Terrapod**, bridged from `provider/` with `pulumi-terraform-bridge` so the Terraform schema stays the single canonical surface — a resource added there appears in Pulumi with no edit here. Published as a plugin; the per-language SDK is generated on the practitioner's machine with `pulumi package add`. See [`docs/pulumi-provider.md`](docs/pulumi-provider.md). | Go |
| `migrate/` | `terrapod-migrate` — TFE/HCP + Atlantis migration CLI. | Go |
| `publish/` | `terrapod-publish` — registry publish CLI (client-signed provider/module uploads). | Go |
| `query/` | `terrapod-query` — tofu-native discovery engine for onboarding existing resources (schema → filtered data-source query → `import {}` blocks; MPL, no BUSL). Standalone CLI + baked into the api/runner images. | Go |
| `mcp/` | `terrapod-mcp` — official MCP server: a local stdio adapter letting an AI agent drive one Terrapod instance through curated, RBAC-checked `terrapod_*` tools (Observe + gated Act). Imports go-terrapod; own `go.mod`. See [`docs/mcp.md`](docs/mcp.md). | Go |
| `helm/terrapod/` | The Helm chart (the only supported deployment mechanism). | YAML |
| `alembic/` | Async Alembic migrations (hash-based revision IDs). | Python |
| `docs/` | User + operator documentation. | Markdown |

The Go modules at the repo root (`go-terrapod/`, `provider/`, `pulumi-provider/`, `migrate/`, `publish/`, `query/`, `mcp/`, `loadtest/`, `ee-agent/`) each have their own `go.mod` so
their dependency surfaces stay independent — `publish/` carries OpenPGP libraries
the SDK does not, and `pulumi-provider/` carries the bridge's large tree that the
deliberately thin Terraform provider should not. They are **named rather than
counted**: a number in prose has nothing enforcing it, and the two sentences this
replaced said "four" and "five" while there were eight.
`scripts/docs-audit/check_go_directives.py` asserts every module in the tree is
named here, and that they all declare the same `go` directive.

## Build, lint, and test

**Everything runs in Docker via `make` — there is no local Python
environment to set up.**

```sh
make test          # pytest in Docker (with a Postgres + Redis + S3-emulator stack)
make lint          # ruff check + format --check in Docker
make test-down     # tear down the test containers
make dev           # local Kubernetes dev stack (Tilt)
make dev-down      # stop the dev stack
```

**Do not run Prettier on this repository.** There is no Prettier config and no
`format` script; the TypeScript and React sources were not written with it and
nothing in CI applies it. Running it reformats whole files and buries the change
— one ~30-line edit came back as 771 insertions and 624 deletions. Python is
formatted by `ruff format` (run from `services/`, and from the repo root for
`scripts/`, which has its own config — both halves of the pair are in CI, so
`ruff check` passing says nothing about `ruff format`).

Per-surface verification before you push (lint alone is **not** enough):

- **Python** changes → `make test`
- **Frontend** changes → `npm run build` from `web/` (the Next.js prerender
  step catches things `tsc` and ESLint cannot)
- **Helm** changes → `helm template ./helm/terrapod -f helm/terrapod/values-local.yaml`
- **Go** changes → `go build ./...` + `go test ./...` in the relevant module

## Architecture principles

1. **API-first** — every UI action is backed by a public API endpoint; the
   V2 API is the contract.
2. **OpenTofu-friendly** — support both `terraform` and `tofu` as execution
   backends. Terrapod is the platform, not the engine. The same stance covers
   the secrets value source: OpenBao is recommended and HashiCorp Vault is
   supported as fully (see *Open-source engines come first in prose* under
   Conventions).
3. **Postgres + native object storage** — Postgres for relational data;
   native cloud object storage (S3, Azure Blob, GCS) with a filesystem
   fallback for dev.
4. **Kubernetes-native** — deployed exclusively via the Helm chart.
5. **ARC-pattern execution** — a runner *listener* is a stateless,
   event-driven thin launcher. It connects to the API over outbound SSE,
   receives run notifications, creates Kubernetes Jobs, and reports Job
   metadata back. The listener holds **zero run state**; the API owns the run
   lifecycle via a periodic reconciler.
6. **Bring your own auth** — local accounts, OIDC, SAML; no baked-in IdP.
7. **Modern UX** — the web UI is a first-class concern.
8. **BFF (Backend For Frontend) — ALL traffic goes through the BFF (hard
   requirement)** — the Next.js frontend is the single ingress entry point and
   proxies `/api/*` to the API. The browser never talks to the API directly.
   Every feature — including SSE and streaming — must work through the full
   proxy chain. New SSE endpoints must be added to the `headers()` config in
   `web/next.config.js` with `Content-Encoding: none`, or SSE silently fails
   through the BFF. **The `/api/*` proxy MUST stream request bodies — it is a
   Route Handler (`web/src/app/api/[...path]/route.ts`) that forwards
   `request.body` unbuffered via `fetch(..., { duplex: 'half' })`, NOT Next.js
   middleware.** Middleware buffers the whole request body and caps it at
   `middlewareClientMaxBodySize` (10 MB), which silently truncates large uploads
   (config-version tarballs, state blobs, provider binaries are tens–hundreds of
   MB) and kills the proxied request with a `socket hang up` — a 500 with no run
   ever created, and it defeats the API's careful direct-to-storage streaming
   (rule 14 / #884). The route handler reads `process.env.API_URL` per request,
   so it keeps runtime config too. Never raise the middleware body cap as a
   "fix" — that still buffers the whole body in the web pod (OOM risk) and
   doesn't stream. The other proxied prefixes (`/.well-known`, `/oauth`, `/v1`,
   and `/v2` for the container registry) reach the same handler through internal
   rewrites in `next.config.js`, so failure handling and streaming apply to all
   of them (#1381, #1408).
   **One family is deliberately NOT on the handler: the filesystem backend's
   presigned `storage/get` URLs, which take an EXTERNAL rewrite instead
   (#2639).** From Next 16.4.5 a route handler cannot emit a `Content-Length` at
   all — the header is in `FORBIDDEN_HEADERS` in `send-response.js` and the body
   is always piped, so Node sends chunked — and some clients require one.
   Pulumi refuses a plugin download outright (`expected -1 bytes but copied
   18043696`) and docker's registry client needs one on a blob HEAD. Buffering
   does not help: `new Response(arrayBuffer).body` is a `ReadableStream` like any
   other and takes the same pipe. Next's own proxy, which an external
   destination uses, does preserve it. This does not weaken the rule — traffic
   still enters through the web pod, and those are GETs, so the request-body
   streaming the rule exists to protect is not involved. **A rewrite
   destination is baked into the routes manifest at build time**, which is #47
   (an operator's web pod proxied to a baked `localhost:8001` while their own
   `API_URL` said otherwise), so `web/server-entry.mjs` rewrites a placeholder
   from `API_URL` at container start and **refuses to start if it did not
   take** — a Next release that changes the manifest format must fail loudly
   rather than leave those clients silently back on chunked encoding. Do not add
   a second such rewrite without the same assertion, and do not point one at the
   API for anything with a request body.
   **Test a new surface through the BFF, never against the API directly.** An
   API-only test is a tainted test: it skips the hop every client actually
   takes, and that hop has its own failure modes. The OCI registry hit three at
   once (#1408) — its `/v2/` prefix was not proxied at all, so `docker pull`
   against the deployment's hostname got an HTML 404; Next's trailing-slash
   normalisation turned the `GET /v2/` handshake into a 308 to a path the spec
   does not define; and the proxy stripped `Content-Length` from every response,
   which docker requires on a blob HEAD, so no image could be pulled. **Forward
   `Content-Length` when the upstream response is uncompressed** — it is
   stripped for compressed bodies because undici decompresses transparently, but
   for an identity body the count is exact and some clients refuse without it.
9. **Single organization (hard requirement)** — Terrapod does **not** support
   multiple organizations at any level. There is no `org_name` column
   anywhere. The literal organization name is always `default` — in code,
   tests, fixtures, docs, and comments. Never use `{org}`, `<org>`,
   `test-org`, or any placeholder where the organization is referenced. This
   is a **deliberate design choice, not a missing feature**: organizations
   are a SaaS multi-tenancy mechanism, a self-hosted install is already one
   tenant (the deployment is the tenant boundary — for separate tenants, run
   an instance per tenant), and it aligns with HashiCorp's own current
   guidance to minimize organizations and consolidate onto one. Segmentation
   within a deployment uses label-based RBAC. Full rationale:
   [`docs/architecture.md` → Why a single organization](docs/architecture.md#why-a-single-organization).
10. **RFC3339 timestamps** — all datetimes are timezone-aware UTC; the API
    always serialises them as RFC3339 with a trailing `Z` (e.g.
    `2025-01-01T00:00:00Z`), never `+00:00`. Required for `go-tfe`
    compatibility.
11. **Multi-replica safe, no leader election** — the API runs with multiple
    replicas behind a load balancer. All background work uses the distributed
    scheduler (`services/terrapod/services/scheduler.py`), which coordinates via Redis. Never use
    in-process state (module globals, `asyncio.Event`, in-memory queues) for
    cross-replica coordination, and never use raw `asyncio.create_task()` for
    background work.
12. **Original implementation only** — Terrapod targets API *compatibility*
    with the public TFE V2 specification, but all implementation code must be
    entirely original. Referencing the public API docs to understand the
    contract is expected; copying implementation logic from any HashiCorp
    proprietary source is not.
13. **No sync work in async handlers (hard requirement)** — FastAPI + uvicorn
    runs a single event loop per worker. Any synchronous CPU-heavy or blocking
    I/O call inside an `async def` handler starves the whole replica. Wrap such
    calls in `asyncio.to_thread(...)` / `run_in_executor(...)`, or use an
    async-native alternative (`httpx.AsyncClient`, `aiofiles`,
    `asyncio.subprocess`, `asyncpg`, `redis.asyncio`). When a plain `def`
    endpoint genuinely needs sync libraries, prefer `def` — FastAPI runs it in
    a threadpool for you; that rescue does **not** apply to `async def`.

## The API ↔ Consumer contract (hard)

Terrapod's API has several classes of consumer, each with its own contract.
**Every API change must update every consumer it affects — whether it consumes
the API *directly* (its own HTTP calls) or *transitively* (through go-terrapod).**
A change is not done when the server compiles; it is done when every consumer
that surfaces the changed thing has been carried along with it.

- **Web UI** (`web/`) — **direct** consumer: SSR fetches + client `fetch()` calls.
- **go-terrapod** (`go-terrapod/`) — the canonical Go SDK; the source of
  truth for the Go-side shape of every resource. Every other Go consumer below
  goes through it, so an API change lands in go-terrapod **first** and then
  fans out to all of them.
- **terraform-provider-terrapod** (`provider/`) — **transitive** (via
  go-terrapod); holds only Terraform-plugin-framework code.
- **terrapod-migrate** (`migrate/`) and **terrapod-publish** (`publish/`) —
  **transitive**; both import go-terrapod for every Terrapod-side write.
- **terrapod-mcp** (`mcp/`) — **transitive**; the MCP server exposes curated
  `terrapod_*` tools to AI agents, each backed by a go-terrapod call. It is a
  first-class consumer: **when you add or change an endpoint, a go-terrapod
  method, or a JSON:API attribute that an MCP tool surfaces (or should surface),
  update the MCP tool + its `tool_catalogue.json` golden in the same change.**
  A new capability an agent should be able to observe or drive is not complete
  until it has a tool. Its tools inherit the API's RBAC (they act as the user's
  `tofu login` identity), so no tool may widen access beyond what the API grants.
    And the converse, which is the half that gets missed: **the MCP server is not
    an authorization boundary, so completeness of the surface it wraps is the
    DEFAULT and a missing property is not a control.** It carries the user's own
    token and the API applies the same RBAC it applies to the UI, the provider and
    `curl`, so withholding an attribute from a tool protects nobody: whoever RBAC
    permits reaches it through another door, and whoever RBAC forbids is refused
    whichever door they use. What an omission *does* achieve is an asymmetry — an
    agent that can **read** a setting and not **set** it, which invites it to
    describe a change it cannot make. Risk is communicated by **annotation**
    (`destructive`, `mutating`, `readOnly`), never by absence. So a reason to leave
    something off a tool has to be a property of the CALLER; a reason that is a
    property of the SETTING ("this one is consequential") applies equally to every
    other client and is therefore an argument about the feature, not about MCP.

    **And know which half of a tool is frozen.** A **field** description lives
    inside `input_schema`, so it IS pinned by `tool_catalogue.json` and editing
    one fails the golden until it is regenerated. The **tool-level**
    `Description` is pinned by nothing — it can go false with every gate green,
    and it is the half an agent reads first. So when behaviour changes, re-read
    the tool description as deliberately as the code: an agent cannot
    sanity-check a confident false statement the way a person can, and a wrong
    description is worse than a missing tool because it is confidently
    actionable.

The workflow when extending the API:

1. Add the endpoint to the appropriate router (`/api/tfe/v2/` only if it's on the
   CLI-surface list; otherwise `/api/v1/`).
2. Add a typed method to **go-terrapod** + a test (the shape matches the
   JSON:API response).
3. Add the consumer code for **every** surface the change touches — directly or
   transitively: the provider resource, the frontend page, the
   migration/publish writer, **and the MCP tool** (with its catalogue golden).
   If a surface genuinely isn't affected, that's fine — but the default is that
   it is, and skipping one silently is the failure this contract exists to
   prevent.

When a JSON:API attribute name changes, update go-terrapod's struct
field/tag, the provider's matching attribute, every frontend `fetch` that
references it, the migration tool if it touches that field, and any MCP tool
that returns it. go-terrapod is the single source of truth for the Go-side
view; the provider, migration tools, and MCP do not carry their own JSON:API
marshaling — they read the changed shape off go-terrapod.

## Writing provider attributes (hard requirements)

The Terraform provider is the surface where a small mistake becomes
`Provider produced inconsistent result after apply` — an error that names the
provider and not the cause, and that an operator cannot work around. Five
separate fixes in one six-week window came from the rules below, so they are
stated rather than left to precedent.

- **Validate, never transform, a value the provider sends.** Refuse what is
  unacceptable with a 422 and store the rest byte for byte. A server that
  lower-cases, trims or truncates an attribute makes the plan disagree with the
  result, and every apply fails. Where tolerance is wanted, put it on the
  **read** side, where it costs nothing — and note that truncating a value
  stores something the caller did not ask for, which for anything
  security-relevant is worse than refusing it. Write-only attributes are exempt:
  the provider never reads them back, so no inconsistency is possible. The test
  is whether the value is returned, not whether it is sensitive.
- **An explicit empty string must round-trip.** `""` is a value, not an absence:
  for most attributes it means "clear this", and the only thing that means
  "inherit" is the key being absent from the request. So a write path keys on
  presence (`"x" in attrs`), never on truthiness — `if attrs.get("x")` silently
  turns an explicit clear into an inherit, and there is then no way to express
  either. The read side must not substitute a default for a stored empty value,
  or a client writing a read straight back pins every inheriting object to
  whatever the default was at read time. A test using an object with a *concrete*
  value cannot see this; the fixture has to store `""`.
- **`UseStateForUnknown` belongs only on a Computed-only attribute** whose value
  cannot change as a side effect of the apply. On an `Optional + Computed`
  attribute whose stored value the server *normalises*, reading the server's
  answer back over a configured value is the inconsistency above. Check what the
  precedent you are copying **depends on**, not what it looks like: two
  attributes can be deliberately asymmetrical because one is stored verbatim and
  the other is resolved, and that asymmetry is the design.
- **A repeated block is named in the singular** — `ansible_collection`, not
  `ansible_collections` — because a block is written one at a time and is named
  for what one of them is. The plural is the list-attribute spelling these
  inputs had before they became blocks, so it names something no practitioner
  can write.
- **Attribute → block is type-preserving and needs no state upgrader.** A single
  nested attribute and a single nested block are both `object(...)`, and a list
  of either is `list(object(...))`, so a prior state reads under the new schema.
  Confirm it from the schema golden, which records each attribute's resulting
  type, rather than reasoning about it.
- **Relaxing `Required` deletes a diagnostic, so replace it.** Making an
  attribute Optional silently removes the framework's own plan-time "argument is
  required" error; on a long-shipped resource that is a regression, and no test
  notices because no test asserts an error the framework used to raise for you.

## The Code ↔ Tests contract (hard)

Every code change ships with tests at the right tier(s). **No new endpoint,
service function, UI surface, SSE event, or hard invariant lands without its
accompanying tests.**

| Tier | Where | What it exercises | DB / Redis |
|---|---|---|---|
| **Unit** | `services/tests/{auth,runner,storage}/`, introspection tests | Pure functions, single-class behaviour, source-introspection invariants | Mocked / none |
| **Services-API** | `services/tests/{services,api}/` | Handler + service-layer logic with mocked DB/Redis (the bulk of tests) | `AsyncMock` |
| **Integration** | `services/tests/integration/` | Multi-row workflows needing a real engine (FKs, unique constraints, CASCADE, the run state machine) | Real Postgres |
| **E2E** | `e2e/tests/*.spec.ts` (Playwright) | Full user flows through the real BFF proxy chain, real DB/Redis, real SSE, real RBAC | Full stack |

Routing rules of thumb:

- A **router** endpoint → a services-API test in `services/tests/api/`
  (happy path + auth/RBAC + error responses).
- A **service function** with mockable deps → a services-API test in
  `services/tests/services/` (`AsyncMock`-driven). Reach for integration only
  when it depends on Postgres-row-level semantics.
- A **run state-machine transition** or multi-step lifecycle → an integration
  test (real DB).
- A **new SSE event** → (a) a services-API test asserting it's published from
  the right path, **and** (b) an E2E spec asserting the UI re-renders on
  receipt without a manual reload.
- A **new frontend page / RBAC gate / user-facing flow** → an E2E spec. For
  RBAC, include a **negative-path** spec with a non-admin session asserting the
  action is blocked. `tsc` + ESLint are necessary but **not** sufficient — the
  page must actually render in the E2E stack. It must **also** carry a
  responsive guard (see *Responsive / mobile-first UI* below) — a page that
  only works on desktop is an incomplete change, not a done one.
- **Extended an enumerable set** — a resource, a data source, a column, a
  consumer surface, a credential category, an engine, a module, a file location →
  **find every existing test whose subject is that set, and extend it too.** This
  is its own routing rule because the tiers above route a *new* test and say
  nothing about the *existing* ones a change widens, which is how a new column
  gets a new test while four registries keyed on columns keep passing. The
  mechanical form: grep for the set's name, and for the ledger constants that
  enumerate it. Three paths each have registries a change must reach, and each
  has shipped incomplete — **database** (the model, the migration, and every
  registry keyed on a column: encryption, replication, the restore path, the
  retention sweep — a column in no migration is invisible until a fresh install);
  **API** (the consumer contract above in full, including the snapshot that
  freezes each surface); **engine** (the per-engine vocabulary, the
  engine-specific run options, the phase names, and whatever refuses an option on
  an engine that has no such thing).
- A **new hard invariant** ("X must never happen") → a source-introspection
  test that reads the implementation and asserts the absence of the forbidden
  pattern, so the invariant fails CI loudly if a future change violates it.
- A **behaviour-changing fix for a reported bug** → a regression test named
  after the failure mode that fails on the pre-fix code and passes after.
- A **new optional parameter that gates a wrapper, cache, or alternate code
  path** → a test that exercises the path **with the parameter supplied**,
  driven through the real caller. This is its own routing rule because the
  default is the trap: an optional parameter makes the *bypass* the default, and
  tests take defaults. Adding one to an existing function therefore ships a code
  path that every pre-existing test skips, and a green suite says nothing about
  it. Mock at the boundary *below* the new wrapper, not at the wrapper itself —
  patching the wrapper is how the tests end up asserting on a function that
  never runs in production's configuration. This is exactly how a total VCS
  outage shipped in v1.3.0 (#1244): the per-cycle metadata cache was reached
  through an optional `meta`, every poll-cycle test omitted it, and the wrapper
  was never once executed through the caller that uses it.
- **Configuration an external tool consumes** — an environment variable, a
  config file, a URL an external binary is pointed at — → a test that **drives
  the tool**, or the nearest stand-in for it, and asserts the effect. Asserting
  the string's shape is not the same thing and repeatedly reads as if it were:
  the value can be perfectly well-formed, agree with every neighbouring setting,
  and still configure something that cannot work. Terrapod pointed Pulumi's
  plugin downloader at an authenticated cache the downloader never sends a
  credential to (#1906); the tests pinned the prefix, the catch-all pattern and
  that two helpers agreed on the token, and every provider download answered 401.
  Only a program using no provider at all worked, so nothing caught it. Where the
  tool genuinely cannot run in CI, drive the *boundary it talks to* — start the
  proxy, make a real request through it, assert what the upstream saw.
- A **new replicated entity class** (registered in
  `services/terrapod/services/replication_registry.py`) → the **full per-class test matrix**,
  claimed with `@pytest.mark.replication_matrix("<class>", "<row>")`. Registering
  a class is one line and the outbox picks it up automatically, so it is easy to
  ship one that never converges — and the symptom appears at a failover, not in
  CI. The required rows are **derived** from the class spec and its model (a
  class holding an encrypted column gains the matching row automatically), and
  `tests/services/test_replication_matrix_gate.py` fails the build until they
  exist. Backfill ships **with** each class, never behind it: adding a second
  node to a running install has no deltas at all, so a class that only handles
  deltas produces an empty peer on day one.

Two traps that are properties of this repository's test harness rather than of
anyone's machine, and both have reached CI green-locally:

- **The test image flattens `services/` into `/app`**, so the test tree sits one
  directory shallower there than it does in a checkout. A test that resolves a
  path *outside* `services/` — a provider file, a web page, the Dockerfile, the
  chart — therefore cannot use `Path(__file__).parents[N]`: the N that is right
  in one layout is wrong in the other. Use the helper that tries both and
  **refuses** rather than skipping. And the image copies named files, not trees,
  so a new file a test reads needs its own `COPY` line or the module is four
  collection errors in a shard that otherwise passes.
- **A `@pytest.mark.parametrize` list is built at collection time, so a random
  value in one breaks `pytest-xdist`.** Each worker builds a different test id,
  and the shard dies before running anything with
  `Different tests were collected between gw0 and gw3` — which reads as a broken
  shard rather than as a defect in one file. It is invisible to a serial run, so
  a new parametrized file gets one `-n 4` run before it is pushed. Note pytest
  only puts an argvalue into the id when it is a `str`/`int`/`bool`/`None`, so a
  bare `uuid.UUID` object is ided by position and is safe; settle it by
  collecting twice and diffing the ids, not by reading the rule.

E2E isolation invariants (higher worker/shard counts make violations flaky,
not deterministic): every test creates its own uniquely-named resources and
tears them down; never assert global counts or absolute list positions; never
depend on another spec having run; no fixed `setTimeout` waits — use
Playwright's auto-waiting.

## When you extend a set, extend the gate whose subject is that set (hard requirement)

**This is the single most common way a defect reaches `main` here**, and it is
worth stating as its own rule because the ordinary review reflex misses it: the
change is correct, the tests are green, and a gate that exists specifically to
catch the class keeps passing — because the gate's subject is the *old* set.

The shape is always the same. Something enumerable grows — a resource, a data
source, a column, a consumer surface, a credential category, an engine, a Go
module, a file location — and the test whose subject is that enumeration does not
grow with it. Real instances, each of which shipped:

| the set grew | the gate's subject did not |
|---|---|
| the provider gained data sources | the committed-schema gate walked `resources` only, leaving every data source and its attributes unchecked |
| two Go modules were added | the coverage floor stayed at 7, so two modules were audited by nothing |
| theme pairings moved into `*.ts` | the contrast gate globbed `*.tsx`, so it read half the app and the dark theme had no gate at all |
| MCP became a consumer of workspace settings | the parity gate read four surfaces and not that one — 21 of 46 attributes were unreachable from an agent for as long as the gate had existed |
| a second Kubernetes accessor appeared | the test fixture refused the first one by name, so the second was wide open |

Note what every row has in common: **nobody wrote a bug.** Each gate was correct
when written, and correct about everything it was looking at.

### Derive the subject; never enumerate it

A gate's subject must be **computed from the thing it guards** — walk the schema,
read the model's columns, glob the tree, parse the registry — so a new member is
in scope the day it lands. A hand-kept list is a second place to remember, and it
is the place that gets forgotten.

Where the subject genuinely cannot be derived, the enumeration is a **ledger**,
and a ledger needs the checkable half checked: every entry must still resolve to
something real, so a stale entry fails rather than silently narrowing the gate.
Prefer a ledger that **expires** — an entry naming the thing that justifies it,
so removing that thing fails the gate.

### A `>=` floor cannot see a set grow

A floor exists so a matcher that stops matching fails instead of passing on
nothing, and for that it is exactly right. It is also **structurally blind to the
case above**: `len(x) >= 7` is as true at nine as at seven.

So where a gate carries a count at all, prefer an **equality against a count
derived from the tree** over a lower bound. Where a lower bound is genuinely what
you mean, say so in a comment, and say what the other direction is protected by —
otherwise the next reader takes the floor for the whole of the gate's reach.

### A fan-out is a set, so the same rule governs the consumer contract

The API ↔ Consumer contract above lists the consumer classes. That list is itself
an enumeration that grows, so a gate asserting "every consumer carries this"
must derive its surfaces from the tree rather than naming them. The failure is
not hypothetical and not symmetrical: a feature that reaches the API, the SDK,
MCP and the UI but not the provider looks finished from every angle except the
one nobody checked — and when the *prose* has already been written as though the
fan-out completed, a reader is told to use a surface that does not exist.

Three propagation paths are worth calling out because each has registries a
change must reach, and each has shipped incomplete:

- **a database change** — the model, the migration, and every registry keyed on a
  column: encryption, replication, the restore path, the retention sweep. A
  column in no migration is invisible until a fresh install.
- **an API change** — the contract above, in full, including the snapshot that
  freezes each surface.
- **an engine change** — the per-engine vocabulary, the engine-specific run
  options, the phase names, and whatever refuses an option on an engine that has
  no such thing.

### A defect class that recurs after being written down earns a gate

When the same class of mistake appears again *after* this guide already covers
it, the words have been tested and have failed. Do not restate them more
firmly — build the gate. Bounded retry is the worked example: it is a hard
requirement several sections up, it was broken repeatedly, and every instance
was written next to code that already complied. That is the tell, and it is why
this repository has so many derived checks. **Compliance by neighbour is not
compliance**, because a new call site copies the shape of the work, not the
shape of the policy.

### A new gate ships with its mutation proof

A gate nobody has seen fail is a gate nobody knows binds. So when you add or
widen one, break the thing it guards, watch it fail **by the name of the test
that catches it**, and restore — then say in the PR which mutation you ran.

Three directions, because each catches what the others cannot:

- **remove the behaviour** — the gate must fail. If it does not, the gate is
  asserting something weaker than its name claims.
- **narrow the gate's own subject** — drop a surface from its list, lower its
  floor, restrict its glob. The gate must *also* fail, or it cannot defend
  against the very drift this section is about.
- **feed the gate's own exemption what it should refuse** — write the value a
  too-permissive predicate would wave through. The gate must fail. This is the
  direction nobody runs, and it is the one that catches a gate which is correct
  about everything it looks at and wrong about what it lets past.

That third direction was added after two gates shipped with holes **having been
mutation-proven in the first two** — correctly, both times. `check_gate_floors`
accepted any floor whose comment contained the word "floor", so
`assert len(x) >= 7  # sanity floor` was treated as justified *and* dropped from
the inventory, exempting 32 floors including ones inside sibling gates. And
`check_token_mints` tested `if "identity_provider" in call`, a substring, against
a parameter declared `str | None = None` — so `identity_provider=None` satisfied
the gate while being the exact failure it existed to catch. Removing the
behaviour fires in both cases. Narrowing the subject fires in both cases. Only
feeding the exemption its own forbidden value finds either.

So for any gate with a ledger, an allowlist, a `continue`, a justification
pattern or an `in` test, the question is not only "does it see everything" but
"what does it accept, and is that what it meant to accept".

A mutation that does not fire is not automatically a weak gate: the property may
have two defenders, or the mutation may not have applied. Isolate before
concluding, and check the mutation actually landed before reading anything into
the result. And restore from a copy you made yourself — never from git, because a
new gate file is untracked and `git checkout` on it fails silently or not at all,
leaving the mutation live.

## Responsive / mobile-first UI (hard requirement)

Mobile is a **first-class target**, not an afterthought — a UI change that is
not mobile-friendly is **not done** and must not merge. The full brief and the
staged plan live in issue **#719**; the rules a contributor must follow:

- **Two axes — width drives *layout*, pointer drives *touch-friendliness*.**
  These are independent signals; never infer one from the other (a wide
  tablet/foldable is touch; a narrow desktop window is not). **Viewport width**
  governs layout density — cards↔table, tab-bar↔`<select>` picker, hidden
  columns — and is expressed in **CSS** (`sm:`/`md:`/`lg:`, `@container`), or in
  JS via `useIsMobile()` only where *layout behaviour* must branch.
  **Pointer type** governs touch-friendliness — destructive-action `confirm()`
  guards, avoiding nested scroll traps, tap-target sizing — via the `touch:` /
  `fine:` CSS custom variants (in `globals.css`) or `useIsTouch()`
  (`= matchMedia('(pointer: coarse)')`, reflecting the *primary* pointer, in
  `web/src/lib/use-media-query.ts`). So the same page can be a roomy
  desktop-width layout **and** touch-safe at once. Still **never** branch on the
  user agent for either axis.
- **One DRY, viewport-driven implementation.** No forked `Mobile*`/`Desktop*`
  component trees, and **never** branch on the user agent
  (`navigator.userAgent`, device-detect libraries, server-side "is this a
  phone"). Adapt on **actual available width**: CSS first — Tailwind
  responsive utilities (`sm:`/`md:`/`lg:`) and CSS container queries
  (`@container`); reach for JS (`useMediaQuery`/`useIsMobile` in
  `web/src/lib/use-media-query.ts`) only where *behaviour* must branch (e.g.
  bottom-sheet vs inline panel), keyed to the same breakpoints, SSR-safe.
- **Desktop is never sacrificed.** Every change is breakpoint-scoped; at
  desktop widths the result is pixel-identical to before. A desktop window
  narrowed to phone width adapting is *expected*, not a regression.
- **Touch model** (touch is not a small mouse): no hover-only affordances (no
  hover-reveal actions, no info that only appears in a `:hover` tooltip); no
  reliance on double-tap or right-click; **no inner scrollbars nested inside a
  scrolling page** (the page is the scroll container on mobile); tap targets
  ≥44px; inputs ≥16px (no iOS zoom-on-focus); **no horizontal *page* scroll**
  at any width; **URL is the source of truth for tab/view state** (it must
  survive reload / back / deep-link — no `useState`-only tabs). Prefer
  drill-down to a route over cramming panels into one dense page.
- **Confirmation guards on mutating actions (hard).** Two tiers, and they are
  not the same: **(1) an irreversible destructive action — a delete or remove
  with no undo (delete variable / notification / run task, remove run trigger /
  remote-state consumer, delete state version, delete workspace) — MUST prompt a
  `confirm()` in BOTH modes** (touch *and* precise pointer). Losing data on a
  single stray click is a desktop hazard too, not just a touch one. **(2) Any
  other single-tap mutation that is reversible or lower-stakes (enable/disable
  toggles, lock/unlock, queue a destroy run, …) MUST prompt a `confirm()` on
  touch** (via `useIsTouch()`), where a mis-tap is easy; on a precise pointer it
  may proceed without one. Do NOT rely on a bespoke inline two-step
  (Delete→Confirm swap) as the guard — use the native `confirm()` so the tiers
  stay uniform. Form *submits* after deliberate data entry (create/edit save)
  are not "single-tap mutations" and don't need a guard.
- **Actions are real buttons, not clickable text (hard).** Any control that
  performs an action — a row action (Edit / Delete / Enable-Disable / Verify /
  Download / Rollback / Remove), a form Save/Cancel, a toggle — MUST render as a
  proper button with a background, padding, and rounded corners (e.g.
  `px-3 py-1.5 rounded-lg text-xs font-medium bg-slate-700 hover:bg-slate-600`;
  destructive variants use `bg-red-900/40 … text-red-300`), giving it a real
  tap target (~44px). Do NOT ship "little clickable chunks of text" — a bare
  coloured-text `<button>` (e.g. `text-xs text-brand-400` with no background) —
  as an action affordance: it reads as a link, is a poor tap target on touch,
  and is easy to miss on desktop. Genuine *navigation* (to another
  page/resource) may still be a text link; *actions* are buttons.
- **Enforcement (this is what blocks non-mobile-friendly changes):** the
  `responsive` Playwright project runs the suite at a **phone viewport**
  (`e2e/tests/responsive.spec.ts`) and is the **mobile guard**; the existing
  Desktop Chrome projects are the **desktop guard**. Both run in CI. A new
  frontend page or major component **must add a responsive assertion** to the
  mobile suite (at minimum `expectNoHorizontalPageScroll`, plus the
  touch-model checks relevant to it) **in the same PR** as its desktop spec,
  and **must not** break the mobile guard. Breaking the mobile guard fails CI
  — that is the gate.

## Internationalisation — every UX string is translated (hard requirement)

The web UI is fully internationalised with **next-intl** (#767). Locale is
resolved per-request from the `NEXT_LOCALE` cookie → `Accept-Language` → `en`
(no `/[locale]/` URL segment); the nav globe switcher writes the cookie. `en`
(US English) is the **source** catalog (`web/messages/en.json`); every other
locale deep-merges over it, so a partial catalog always renders (English
fallback, never a `MISSING_KEY`). The AI plan-summary/chat is translated at
**view time** by the model (locale-agnostic — works for every locale without a
catalog entry).

The rule a contributor must follow — **a UX change is not accepted unless its
multi-language implementation ships in the same PR**:

- **No hardcoded user-facing strings.** Every label, button, heading,
  placeholder, `<option>`, table header, empty state, toast/error/success
  message, `confirm()` text, tooltip, and badge word goes through
  `useTranslations(...)`/`getTranslations(...)` — never a raw English literal in
  JSX. **Do** leave code identifiers, terraform/HCL keywords, resource
  addresses, product names, env vars, and CLI flags untranslated (they're not
  UX copy). This is **enforced**: the `i18n:lint` gate (`npm run i18n:lint`, in
  CI) is an AST guard that fails on a new raw JSX literal not routed through
  next-intl, ratcheting against a committed baseline
  (`web/scripts/i18n-hardcoded-allowlist.json`). A genuine non-copy literal is
  suppressed with an `i18n-ignore` comment on the line.
- **A locale is complete or it is not offered — no partial locales ship.** Add
  the key to `web/messages/en.json` (the source), then to **every offered
  locale** (`web/messages/<code>.json` for each code in `locales` in
  `src/i18n/config.ts`). The `i18n:check` gate (`npm run i18n:check`, run in CI)
  fails the build if any offered locale is missing a key or has an extra one, so
  a half-translated language can never merge. English deep-merge stays only as a
  crash guard (never render `MISSING_KEY`), **not** as a licence to ship a
  partial language. If you can't translate a new string into every offered
  locale, either translate it (the catalogs are machine-translatable in bulk —
  see the fill pipeline) or drop that locale from `locales` until it is caught
  up. `de` is the maintained reference; **`en-GB` is the one exception** — a
  British dialect *override* that carries only the spelling deltas from the
  American source (the shared strings are genuinely identical, not a gap), so it
  is gated as a subset, not full parity.
- **Key parity is not translation — assert the property, not the presence.** The
  completeness gate compares each catalogue's key *set* against `en`. It has no
  opinion about values, so a locale holding a key with the English string copied
  into it passes every gate while being untranslated, and thirty-two locales
  doing so are indistinguishable from thirty-two that are correct. That is not a
  hypothetical: 26 of 33 locales described a Pulumi run in Terraform's words for
  a full release, because `phases.pulumi.status.applied` existed everywhere and
  held `Applied` (#1915). **Where a string's correctness is a relationship —
  two values inside one catalogue that must differ, a value that must not equal
  the source language's — that relationship needs its own guard**, because no
  key-parity gate can see it. The per-engine vocabulary is guarded in
  `web/tests/phase-vocabulary.test.ts`, which walks every catalogue and requires
  the two engines to read differently on every key, with an
  `IDENTICAL_BY_DESIGN` allowlist that must carry a reason per entry.
- **Preserve ICU + tags.** Placeholders (`{name}`, `{count, plural, one {…}
  other {…}}`, `#`, escaped `'{'`/`'}'`) and rich-text tag names (`<code>`,
  `<strong>`, `<link>`, …) are structural — translate only the human words
  between them. A lone `'` in a value starts an ICU quote; escape a literal
  apostrophe as `''`. Every catalog string must parse as valid ICU.
- **A new frontend page/component ships its i18n in the same PR** as the
  component itself — the same way it ships its responsive assertion and its E2E
  spec. A page with raw English literals is an incomplete change, not a done
  one.

## Conventions

- **Issue-first** — every change beyond a genuinely trivial tweak (a typo, a
  one-line comment, a formatting-only change) starts with a GitHub issue, and
  the PR references it (`closes #N`). The flow is **issue → branch → PR →
  merge**. See [`CONTRIBUTING.md`](CONTRIBUTING.md).
- **Conventional commits** — `feat:`, `fix:`, `docs:`, `chore:`, `refactor:`,
  etc.
- **Look for the existing tooling before you build any** — this repository
  solves a lot of its own recurring chores with committed scripts, and they are
  not always where you would guess. One command usually settles it, and the
  commit subject is written by whoever solved the problem, so it says so:

  ```sh
  git log --follow --format='%h %ad %s' --date=short -1 -- path/to/the/artifact
  ls scripts/
  ```

  The documentation screenshots are the cautionary example. They are
  regenerated by `scripts/demo/` — a seeder, a Playwright capture and a
  Terraform fixture that plans offline against a deliberately-stale checked-in
  state, so a real plan yields creates, an update, a replace and destroys. A
  reimplementation of it got as far as a pull request before anyone noticed,
  and it was *worse* on an axis nobody had considered: it framed each shot to
  its own content height, so the set came out at a dozen different sizes.
  Whatever the capture width, uniformity across the set is what makes a
  documentation page look composed rather than assembled, and
  `scripts/docs-audit/check_screenshot_dimensions.py` now enforces equality
  with `capture.mjs`'s own `VIEWPORT` rather than any number written here --
  deliberately, because an earlier version of this paragraph named a width,
  the width then changed, and the paragraph became a confident argument for
  re-capturing at the wrong one.

  Two pipelines for one job is worse than either alone: the next person picks
  one at random, and half the time it is the one that is wrong.
- **Open-source engines come first in prose (hard preference).** Wherever
  Terrapod names a tool that has an open-source fork or equivalent, the
  open-source one leads: **OpenTofu before Terraform** (`tofu`/`terraform`,
  "OpenTofu and Terraform"), and **OpenBao before Vault** — "OpenBao (or
  HashiCorp Vault)" on first mention, "OpenBao/Vault" after it. Apply it in
  docs, the UI (in every locale), error messages, Helm values comments,
  release notes and examples; a CLI example leads with `tofu` or `bao` and
  notes the `terraform` or `vault` equivalent. Where only one is named, it is
  the open-source one, with a short "(or Terraform)" / "(or HashiCorp Vault)".
  Both are supported equally, so this is about emphasis, not capability: no
  feature is gated on one or the other. Where the two genuinely differ — a
  Vault Enterprise or HCP-only feature, say — state it plainly rather than
  implying parity.
  **Identifiers keep their names.** The `vault` value source, the
  `api.config.vault.*` settings, the `vault-*` API routes and attributes, the
  `terrapod_vault_*` MCP tools, and any other code identifier, config key, API
  attribute or wire literal that already says `vault` or `terraform` stay as
  they are. They name the protocol both servers speak, the way
  `terraform.tfvars` and the `TF_*` variables keep their names under OpenTofu;
  they are not prose, and renaming them would break the contract gates.
- **Branches** — feature branches off `main`; never push directly to `main`;
  never stack a PR on another open feature branch (always base on `main`).
- **Draft until it is ready to merge** — open a pull request as a **draft** while
  it is still moving, and mark it ready for review when you consider it
  mergeable. "Ready for review" is read here as "this can land once it is
  green", so a non-draft PR is one a maintainer may merge. If you would rather
  not use drafts, leave it open and post a comment when it is ready; an open,
  non-draft PR with no such comment is treated as still in progress. The
  reciprocal rule binds maintainers: **do not merge while your own review
  findings on that PR are outstanding** — if something has to land before they
  are addressed, say so on the PR and open the follow-up yourself rather than
  leaving the author to reopen their own review points as fresh issues, which is
  what happened the first time this was got wrong.
- **Merging — this repo requires branches to be up to date with `main`.** The
  moment one PR merges, `main` advances and **every other open PR becomes
  out-of-date and un-mergeable** until it is updated (`gh pr update-branch`).
  So land PRs **strictly one at a time**: update → merge → *then* update the
  next. Do **not** arm auto-merge on two or more PRs at once — the second one
  silently stalls the instant the first lands, looking armed while nothing
  happens. Don't bypass a failing required check with an admin override; fix
  the check.
- **Namespace package (hard requirement)** — `services/terrapod/__init__.py`
  must **not** exist. Its absence enables PEP 420 implicit namespace packages
  so each Docker image can include only the sub-packages it needs.
- **Migrations — reversible + expand/contract (hard requirement, gated)** —
  Alembic with async SQLAlchemy and hash-based revision IDs (generate with
  `python3 -c "import secrets; print(secrets.token_hex(6))"`), not sequential
  numbers. Every migration has a real `upgrade()` **and** `downgrade()` (no
  stubs — enforced by `tests/db/test_migration_contract.py`). Because the API
  runs multiple replicas, a rolling upgrade runs **old and new code against the
  same database at once**, so a migration must never **contract** the schema
  (drop/rename/retype a column or table in `upgrade()`) in the same release the
  code stops using it — that breaks the old replica still serving traffic.
  Follow **expand → migrate → wait a release → contract**: add the new column
  and dual-write/backfill in release N, switch reads in N, and only drop the old
  column in N+1 (or later). Every `upgrade()`-side contraction is ledgered
  (`tests/db/migration_contractions.json`); a new one fails CI until you
  consciously acknowledge it followed this discipline (regenerate the ledger
  with `UPDATE_API_CONTRACT=1 pytest tests/db/test_migration_contract.py`).

  **A contraction that drops a column or table must also record itself at
  runtime**, because the ledger is a review gate and the old pod cannot read it.
  An API pod stays ready when the schema is *ahead* of its code — that is the
  normal state of a rolling upgrade, and reporting those pods not ready empties
  the load balancer for the length of the rollout (#2500) — so the only thing
  that tells such a pod the schema is no longer safe for it is a row in
  `schema_contractions`:

  ```python
  op.execute(
      "INSERT INTO schema_contractions (revision, note) "
      "VALUES ('<this revision>', '<what it drops and why it is safe>') "
      "ON CONFLICT (revision) DO NOTHING"
  )
  ```

  A pod refuses readiness on finding a revision there that its **own** revision
  graph does not contain, which needs no ordering between revisions: a
  contraction it has never heard of is newer than it, and one already in its
  graph is one it is at or after. `drop_constraint` and `alter_column` need no
  row — every column stays present and readable — which is why the gate asks
  only for the two ops that remove something old code may still be reading.
  `test_a_breaking_contraction_records_itself_in_the_marker_table` derives its
  subject from the revision graph (the migrations descending from the one that
  creates the table), so it needs no second ledger and no grandfather list.
- **A release line's migrations are a prefix of `main`'s (hard requirement,
  gated)** — a release branch (`release/vX.Y`) and `main` can both add
  migrations, and a deployment on the release line must later upgrade to a
  `main`-based release by running only the migrations it has not seen. So the
  revision graph stays **one straight line with no merge revisions**, and every
  release line's chain sits inside it:
  - write the release-line migration on the release branch, on top of that
    line's head, and keep it **expand-only** (new tables, nullable or defaulted
    columns). It also runs before `main`'s later migrations on any upgrade
    that skips the release, so it must be correct against the older schema,
    and `main`'s migrations must still apply on top of it;
  - carry it to `main` **in the same cycle**, with the same revision ID, placed
    at the point the line branched, and **re-parent** `main`'s first later
    migration onto it (#1452 did this for 1.6: `cddfa0bf6bfb_oci_registry`
    descends from 1.6's head `8c02c0a6b39b`). Never "tidy" such a
    `down_revision` back — that leaves the release head on a side branch;
  - record the line's new head in `services/tests/db/alembic_release_heads.json`
    on both branches. `tests/db/test_alembic_revision_graph.py` fails CI on two
    heads, a merge revision, a dangling parent, or a recorded release head that
    is not an ancestor of the head;
  - once `main`'s next release has shipped, that line can take no more
    migrations (a patch release carries none anyway).

  A database already migrated past the insertion point on `main` (a local dev
  database, never a released one) treats a newly inserted migration as applied
  without running it. Reset it after a carry.
- **Substantial API tempfiles go on the attached PVC, not `/tmp`** — on the
  API pod `/tmp` is RAM-backed. Anything that can hold tens of MB (provider
  archives, VCS tarballs, state snapshots, config tarballs) must be written to
  the configured ephemeral PVC dir, not `/tmp`, or it will OOM the pod.
- **The API route contract (heading to v1.0.0)** — every HTTP route is pinned
  in a committed snapshot (`services/tests/api/api_route_contract.json`), and
  `tests/api/test_route_contract.py` fails CI on any diff. Removing or renaming
  a route is a **breaking change** for a consumer that lags the server across
  version skew (the `terraform`/`tofu` `cloud` backend + `go-tfe` on `/api/tfe/v2/`,
  or a runner/listener on `/api/terrapod/v1/`, which is where our own images
  still call) — it requires a MAJOR bump or a
  documented deprecation, **not** a snapshot regen. **Adding** a route is
  additive: accept it by regenerating the snapshot in the same PR —
  `UPDATE_API_CONTRACT=1 pytest tests/api/test_route_contract.py` — a conscious,
  reviewed act so new surface never slips in silently. (More of the "no breaking
  changes" program lands under #550.)
- **List endpoints — optional pagination (convention)** — every list/collection
  endpoint supports **optional** paging and always returns a `meta.pagination`
  block. Use the shared helper `services/terrapod/api/pagination.py::paginate(
  items, request)`, which reads the params off the raw `Request` and slices the
  already-materialised list. Rules:
  - **`page[size]` >= 1** (with optional `page[number]`, 1-indexed) → return
    that page, size capped at `MAX_PAGE_SIZE` (100).
  - **`page[size]=0` OR no paging params** → return the **full list** as a single
    page. Both are the "non-paged" signal. This preserves the pre-pagination
    behaviour, so no caller that omits paging changes — which is what makes
    adding pagination **additive / MINOR-safe** rather than breaking.
  - **Always emit `meta.pagination`** with Terrapod's four keys —
    `current-page`, `page-size`, `total-count`, `total-pages`. This is
    **Terrapod's own shape, used uniformly on both `/api/tfe/v2` and
    `/api/v1`** — do not model non-TFE endpoints on TFE's key set
    (no `prev-page`/`next-page`). On `/api/tfe/v2` the shape still matches what a
    `go-tfe` client parses; that compatibility is incidental, not a constraint
    the native surface bends to.
  - **RBAC-filtered lists slice AFTER the permission filter** — pass the visible
    list to `paginate()` so pages are full and `total-count` is the visible
    count, never the pre-filter row count.
  - **Contract-safe:** because params are read off `Request` (no `Query()`
    declarations) and `meta` is a top-level sibling of `data`, the route,
    attribute, wire, config, and migration snapshots are all untouched — this
    change needs **no snapshot regen**. Adding declared `Query(alias="page[size]")`
    params instead would change the route signature and require a conscious route
    snapshot regen, so prefer the `Request`-based helper.
  - **The one exception is unbounded-history collections** (workspace **runs**):
    they keep a sensible bounded default page (20) instead of "absent → all",
    since returning the entire run history on every request is a perf hazard.
    They still honour `page[size]` and emit `meta.pagination` so a client can
    page the full history.
  - **Clients page + loop to fetch a whole collection** rather than relying on
    the "absent → all" default — it's more robust across version/skew. go-terrapod
    exposes single-page `List*` (returns `meta` on the typed list result) plus
    `ListAll*` loop helpers; the web UI, which deliberately shows whole lists and
    filters client-side (**no page-through UX**), fetches via `fetchAllPages()`
    in `web/src/lib/api.ts`.
- **The API house style is JSON:API (convention)** — the API has **one** house
  style, and both surfaces (`/api/tfe/v2` + `/api/v1`) follow it. A new or
  changed endpoint conforms to all of it:
  - **`data` envelope** — a resource is `{"data": {"type", "id", "attributes",
    "relationships"?}}`; a collection is `{"data": [...], "meta": {...}}`.
  - **kebab-case attribute names** (`created-at`, `agent-pool-id`), never
    snake_case, in both request and response bodies.
  - **typed-prefixed ids** (`ws-…`, `run-…`, `cv-…`, `apool-…`); accept the id
    both prefixed and raw on input where practical.
  - **links as `relationships`** — a link to another resource is a JSON:API
    relationship (`"relationships": {"workspace": {"data": {"id": "ws-…",
    "type": "workspaces"}}}`). A redundant `*-id` **attribute** may also be
    emitted for back-compat, but the relationship is the canonical form; new
    links add the relationship.
  - **dual-key error envelope** — errors carry **both** the JSON:API
    `{"errors": [{"detail": …, "status": "404"}]}` array **and** the legacy
    top-level `{"detail": …}`. This is automatic: `raise HTTPException(detail=…)`
    goes through the shared handler in `api/app.py` (helper: `api/errors.py`).
    Don't hand-build a bare `{"detail": …}` JSONResponse.
  - **shared pagination** — list endpoints emit `meta.pagination` via
    `api/pagination.py` (`paginate()` / `build_meta()`), never a hand-rolled
    block (see the pagination convention above).
  - **Deliberate flat-body exceptions (do NOT `data`-wrap):** the
    **runner/listener protocol** endpoints (their own wire contract) and the
    **OAuth token** endpoints (`grant_types`, `expires_in`, … — RFC 6749 shapes)
    return flat, non-`data` bodies on purpose. These are the only sanctioned
    deviations; everything else on the native surface is JSON:API.

  This is enforced additively: the route/attribute/wire contract snapshots keep
  every existing shape, so conforming an endpoint means *adding* the canonical
  form (a `relationships` block, an `errors` array) alongside what's already
  there — never removing a byte a lagging consumer reads.
- **The config-channel contract (hard requirement)** — a three-way contract
  binding the **config code**, the **Helm chart**, and the **chart tests**:
  the in-code config models (the API's Pydantic `Settings`, the listener's
  `RunnerConfig`) ↔ the chart that feeds them (`values.yaml` /
  `values.schema.json` / `configmap-api.yaml` / `configmap-runner.yaml` /
  the Deployment templates) ↔ the `helm-smoke` CI job that renders the chart
  and asserts the wiring. Change one leg, update all three in the same PR.
  `Settings` is rendered into `config.yaml` by `configmap-api.yaml`;
  `RunnerConfig` into `runners.yaml` by `configmap-runner.yaml` -- **and, for the
  fields the API process itself reads, into a second `runners.yaml` key by
  `configmap-api.yaml` as well** (#2520). The API and the listener can be
  separate deployments in separate clusters, so a `RunnerConfig` field the API
  reads -- a token TTL, a timeout, a retry count -- has to reach the API's own
  mount too, or it is silently inert there while working perfectly in the
  listener. The gate is `services/tests/helm/test_api_reads_runner_config.py`,
  which derives the field set from what the API actually reads. The rules:
  - **Non-sensitive settings flow through a ConfigMap, end to end.** Adding one
    has **three legs that must all land in the same PR**: (1) a `values.yaml`
    entry with a rationale comment, (2) a matching `values.schema.json`
    constraint (the schema uses `additionalProperties: false`, so `helm lint`
    fails if `values.yaml` carries an undeclared key — include template-only
    `| default` keys too; K8s pass-through objects like `podSecurityContext` /
    `nodeSelector` / `affinity` / `tolerations` use schema `type: object` with
    no property restrictions), and (3) a **render line in the ConfigMap
    template**
    (`configmap-api.yaml` for `Settings`; `configmap-runner.yaml` for
    `RunnerConfig`, plus `configmap-api.yaml` again when the API reads the
    field too -- see above). Miss leg 3 and the value is silently inert: the operator
    sets it in `values.yaml`, it never reaches the pod, and the code default
    wins. `helm template -f <profile>` must show the key in the rendered
    ConfigMap.
  - **Secrets** (tokens, private keys, passwords, connection strings) go via
    **`secretKeyRef`** / env on the Deployment, and are **never** rendered into
    a ConfigMap. Prefer a first-class `existingSecret`/key block in the
    Deployment template over relying on `extraEnv`.
  - **A Secret injected as env needs a `checksum/` pod-template annotation
    (hard requirement).** Env from a `secretKeyRef` is snapshotted at pod start
    and **never refreshes**, so changing the Secret under a running Deployment
    does nothing until each pod happens to restart. Where the value must be
    consistent across replicas -- a signing key, a shared HMAC secret -- that
    leaves older pods on the old value and newer ones on the new, and if the
    application caches it per process (a module global rather than Redis-backed
    state) nothing detects the split. Requests round-robin, so a fraction of
    them fail while the rest succeed: the signing key shipped exactly this way
    and roughly half of every run's API calls returned 401 until a human
    restarted the Deployment. Add
    `checksum/<thing>: {{ include (print $.Template.BasePath "/secret-x.yaml") . | sha256sum }}`
    to the consuming pod template, as `deployment-api.yaml` does for
    `configmap-api.yaml`, so a change rolls every pod together and the rotation
    is atomic. For an operator-supplied `existingSecret`, `lookup` it and hash
    its `data`.
  - **Never generate a credential with `randAlphaNum` unless `lookup` is
    proven to work (hard requirement).** A rendered manifest must be a pure
    function of its inputs, and a random generator is not one. Under
    `helm install`/`upgrade` a `lookup` for the existing Secret rescues that by
    reusing the stored value. Under **`helm template` -- which is what Argo CD
    and Flux run -- `lookup` returns nothing AND `.Release.IsInstall` is always
    true**, so an unguarded branch mints a fresh credential on *every render*
    and rotates it under the running deployment. Gate generation on a probe
    that must succeed (`lookup "v1" "Namespace" "" .Release.Namespace`) and emit
    nothing when it fails; with `helm.sh/resource-policy: keep` the existing
    Secret is left exactly as it is. The question the probe answers is the one
    that matters: can we see the cluster well enough to know whether a
    credential already exists?

    **Better still, do not generate it in the chart at all.** A credential the
    *application* generates on first startup and persists -- in the database,
    behind a transaction-scoped advisory lock so concurrent replicas cannot each
    create one -- cannot have this problem, because no manifest contains a random
    value for a renderer to re-mint or a pruning controller to delete. That is
    how the listener certificate authority has always worked (`auth/ca.py`) and
    where the token signing key ended up (`auth/token_signing.py`), after the
    guarded-generation approach above. Prefer it for anything Terrapod can
    generate for itself; the probe is for a credential that genuinely has to
    exist as a Kubernetes Secret before the application starts.

    An operator-supplied credential is a separate matter and must stay
    authoritative: let it win on every startup and do not copy it into the
    application's own store, or the first value supplied wins for ever and every
    later rotation is silently ignored.
  - **Render an API-only object only where the API is deployed.** A Secret or
    ConfigMap consumed by one component must carry that component's own gate
    (`{{- if ne .Values.api.enabled false }}`, matching
    `deployment-api.yaml`). A component-only release that renders another
    component's Secret creates material nothing reads -- and, in a namespace a
    second release also targets, two releases declare the same object and
    fight over owning it.
  - **Render a value that can legitimately be `0` or `false` with `dig`, never
    `| default`.** Go templates treat `0` and `false` as empty, so
    `{{ .Values.x | default 10 }}` renders `10` for an operator who set `0`,
    and `| default true` renders `true` for one who set `false`. Several
    settings document `0` as the way to switch them off and several are
    kill-switches, so for those the `default` form silently discards exactly
    the value the operator went out of their way to set. `dig` distinguishes
    absent from zero-valued and is what `configmap-api.yaml` uses for them.
  - **The chart never sets a non-sensitive setting via a `TERRAPOD_*` env var.**
    Deployment `env:` is reserved for secrets (`secretKeyRef`) and unavoidable
    runtime values (Downward API like `POD_NAME`, and the proxy/TLS env vars
    `HTTP(S)_PROXY`/`NO_PROXY`/`SSL_CERT_FILE` that libraries only read from
    env). Everything else is ConfigMap config. (Pydantic's env-var override
    still exists for an operator in a pinch, but the chart doesn't rely on it.)
  - **Verification leg — the `helm-smoke` CI job.** Chart behaviour is tested
    the house way: `helm template` then grep the **rendered** output (not the
    template text), the same pattern as the existing Ingress / embedded-Postgres
    smoke checks. A config-channel change must add/keep assertions there: the new
    key renders into the right ConfigMap (e.g. `grep -q "rate_limit:"` in the
    rendered `config.yaml`), and the rendered **Deployment** env carries no
    non-sensitive `TERRAPOD_*` (secrets via `secretKeyRef` and runtime values
    like `POD_NAME` are the only env). Grepping the rendered YAML — not Python
    source-introspection of the Go templates — is what catches a missing render
    line or a smuggled-in env var, and it's where chart invariants live.
- **The chart has three first-class value profiles — keep all three working.**
  `values.yaml` (production defaults), `values-local.yaml` (the Tilt dev loop),
  and `values-eval.yaml` (the `make eval` quickstart, which supports kind and
  k3d). Any chart value / default / schema change must keep **all three**
  rendering (`helm lint` + `helm template -f <profile>`) **and** the eval stack
  booting — the eval-boot CI job is what enforces the last part. **It gates on
  kind alone**: `make eval` still supports k3d, and the Tilt dev loop exercises
  that cluster type daily, so CI gates the one nothing else covers rather than
  both. `values-eval.yaml` must
  stay **batteries-included / zero-external-deps** (it deploys in-cluster
  Postgres/Redis via `postgresql.deploy`/`redis.deploy`, filesystem storage, a
  local admin): if a new feature defaults to *requiring* an external dependency,
  override it OFF in `values-eval.yaml`, or one-command eval breaks. The embedded
  `postgresql.deploy`/`redis.deploy` datastores are **eval/dev only** (single
  replica, no HA/backups) and must stay **off by default** so production is
  unaffected.
- **Keep [`llms.txt`](llms.txt) current (it's a first-class deliverable, not an
  afterthought)** — `llms.txt` is the machine-friendly map AI assistants land on
  to understand and operate Terrapod. It is only useful if it stays accurate, so
  treat it like the API↔consumer contract: **a change that adds, renames, or
  removes a user-visible feature, a doc page, a Helm enable-key, or a top-level
  entry point MUST update `llms.txt` in the same PR** (and the matching feature
  tables in `README.md` / `docs/index.md`). The hard rule that file lives by is
  *no hallucinated endpoints, Helm values, or config keys* — every entry must
  resolve to something real in the repo, so when the underlying thing moves, the
  map moves with it. A stale or inaccurate `llms.txt` is a defect: it actively
  misleads an agent (and the operator it's advising), which is worse than no map
  at all. If you add a feature and only the deep doc knows about it, an agent
  pointed at the repo can't discover it — so wire it into `llms.txt` too.
- **Client operations use bounded backoff/retry by default (hard requirement)**
  — every outbound HTTP call a Terrapod process makes (runner → API result
  POSTs and artifact/state uploads, listener → API status/log/heartbeat, API →
  upstream registries / VCS / binary cache, notification + run-task webhook
  deliveries) MUST use a bounded retry with backoff. A transient timeout or 5xx
  must never silently drop the operation — a single un-retried `plan-result`
  POST once left `has_changes` unknown and falsely flagged a workspace as
  drifted. Pair it with idempotency: retry is only safe when the server handler
  is idempotent, so the rule is **make the handler idempotent, then retry** —
  don't skip the retry because a write isn't idempotent; fix the idempotency.
  Retry transient failures (timeouts, connection errors, 5xx); a definitive
  **4xx is final and never retried**. Deliberately best-effort calls (e.g.
  telemetry) may skip retry but MUST say so in a comment. When in doubt, retry.

  **This rule has the worst compliance record of any hard requirement here, and
  the reason is that it is stated and not gated.** It has been broken by a whole
  package of pull-through proxies at once, by the one runner→API call out of
  dozens that lacked it (a single refused connection killed an entire configure
  run, where every sibling call survived the identical failure), and by nine
  downloads in one review round. In each case the surrounding code was already
  compliant — which is the tell: **compliance by neighbour is not compliance**,
  because a new call site is written by copying the shape of the work, not the
  shape of the policy. So treat "every sibling call retries" as a reason to check
  this one, never as evidence that it does.

  Two refinements paid for by the same history:

  - **A retry on a latency-sensitive read path needs its own budget**, not the
    default policy. A revalidation that sits inline before serving a cached
    answer must not make a servable read slow — adding the default retry there
    made every mirrored pull block on a slow upstream. Bound it to what the
    caller can afford and say what that is.
  - **An operation retried against a resource it has already partly consumed must
    release what it holds first.** A retry that re-enters holding handles from the
    failed attempt is a worse failure than the one it was recovering from.

- **`tfe_v2.py` is the CLI-contract router — don't put anything else in it.**
  `services/terrapod/api/routers/tfe_v2.py` implements *only* the TFE V2 subset
  that the `terraform` / `tofu` CLI actually consumes (catalogued in
  [`docs/tfe-cli-surface.md`](docs/tfe-cli-surface.md)). Two kinds of route are
  frequently added there by mistake and belong elsewhere: (a) Terrapod-native
  extensions, and (b) TFE-V2 endpoints that exist in `go-tfe` but that the CLI
  never calls (workspace CRUD by id, variables, variable sets, run tasks, run
  triggers, notifications, registry *management*, token admin, …). Both go in a
  dedicated router under `/api/v1/`. Response *attributes* may include
  Terrapod-specific fields (TFE clients ignore unknown attributes); it is the
  endpoint **paths** in this file that must be on the CLI-surface list. Before
  adding a route here, check it appears in that doc — if it doesn't, it's a
  native route.
- **Reserved label keys are validated at every write path (hard requirement).**
  `RESERVED_LABEL_KEYS` in `services/terrapod/services/label_validation.py`
  (`status` and `owner` — narrowed from ten in v1.6.0 (#1450): `status` is the
  only key implemented as a virtual filter term, and `owner` maps to
  `owner_email` which grants workspace admin, so a label of that name would
  read as a permission it is not) must never be persisted as real labels. **Every path that writes `labels` to a labelled entity**
  (workspace, autodiscovery rule, registry module/provider, agent pool) must run
  them through `validate_labels` and reject with HTTP 422 — on **create** as well
  as update. A create path that skips the guard lets a reserved key in, and the
  update path's re-validation then *traps* the entity: it can no longer be
  edited via PATCH. Non-interactive flows that must not abort (e.g. materialising
  a workspace from a legacy rule) use `sanitize_labels` (strip-and-log) instead
  of raising.
- **A refusal must be distinguishable from success (hard requirement).** When a
  function can decline to do the thing — a short-circuit, a cooldown, a cache
  hit, a guard that declines — its return value has to say which happened, and
  the caller has to act on that rather than on the absence of an exception.
  Returning `None` for both "did it, nothing to report" and "declined" is how a
  short-circuit added as a *fix* came to leave a reconnect loop running at
  network speed, which was strictly worse than the bug being fixed: the thing it
  removed had been the only thing throttling the loop. The same shape appears as
  an exception swallowed by a broad `except` that defeats the caller's own guard,
  and as a refusal reported to a user as the user's own mistake. So: add a
  short-circuit, and in the same change read every caller to see what it does
  with the value you now return.

  **This rule has the second-worst compliance record here, and for the same reason
  bounded retry has the worst: compliance by neighbour is not compliance.** It
  produced eight further instances in the three weeks after it was written down, and
  every one of them sat beside a handler doing it correctly — one path reported a
  refusal and the fifth did not, so a new path copied the shape of the work rather
  than the shape of the policy. Treat "every sibling here reports its refusal" as a
  reason to check this one, never as evidence that it does.

  The worst of those is worth stating, because it shows how quiet the failure is: a
  generic `except Exception` logged a warning and did nothing else, so the caller's
  `len(refused) < len(candidates)` read `0 < 1` and concluded some candidate had
  succeeded. On a follower replica every `terrapod apply` then drew a thumbs-up,
  posted nothing, and wrote a **200 audit row for an apply that never happened**.
  The exception subclassed `RuntimeError`, so it was reachable by the ordinary path
  rather than an exotic one.

  **A blanket gate for this is deliberately NOT built**, and the measurement is the
  reason: 466 of 1,625 `except` handlers in `services/terrapod` neither raise,
  return, `continue` nor `break`, so a detector over that shape is thousands of
  candidates and would be regenerated without being read. The tractable form is
  narrow and local — *every `except` in a command-routing function must either
  re-raise or append to the refusal ledger the caller reads* — which is a handful of
  sites, small enough to read.
- **A fast path must not skip the state later work hangs off (hard requirement).**
  The rule above is about a **return value**, and a state transition has no callers
  to read: its consumers are a transition table, a phase-claim tuple, a trigger
  handler, each a grep away and none of them a call site. So the same reasoning has
  to be applied by hand to the status a short-circuit steps over.
  `complete_planned_as_noop` moved a run `planned → applied` without entering
  `applying` — correct for the apply itself, and it stepped over two separate things
  keyed on that state: the chained configure phase, and the single producer of the
  event auto-merge waits for, so **a pull request whose only change was a no-op was
  never evaluated for auto-merge at all**. When a transition skips an intermediate
  status, grep the transition table, every phase-claim tuple, and every trigger
  whose sole producer sits on the skipped edge.
- **A predicate's scope and its input's scope can differ while both are correct
  (hard requirement).** Ask of every set: **what is this set the set OF?** A
  predicate that concludes something from an ABSENCE needs its input to be
  exhaustive over the predicate's own scope, and nothing in the type system says so
  — both halves are `set[int]`. A session reconciler scoped to one repository was
  handed a listing scoped to one *branch*, so two workspaces on one repository
  closed each other's sessions on every poll and force-cancelled live runs with a
  message saying the pull request was no longer open. Neither half was wrong, which
  is why review does not catch it: the fix is one source, two scopes, with the
  narrowing done locally and visibly. And widening a listing that concludes from an
  absence requires pagination, fail-closed — a short answer silently means "not
  present".
- **Fix the bug you just found, then carry on (hard requirement).** When you hit
  a bug, error, failing test, or broken endpoint while doing something else —
  **stop and fix it**, then resume. Don't work around it, don't leave a TODO,
  don't carry on as though it isn't there. This applies whether it is
  pre-existing or something you just introduced.
- **Never label a failure "unrelated" to get past it (hard requirement).** If a
  build, test, or check fails during your work, the default assumption is that
  **you** caused it — including when the message looks environmental ("missing
  binary", "flaky", "wrong arch", "unrelated dependency"). Investigate the real
  error and fix the root cause. If after investigating you are confident it is
  pre-existing, say so **with evidence** (the commit where it broke, or the same
  failure reproducing on `main`) rather than asserting it. The bar for "unrelated"
  is high; "unrelated" without evidence is a workaround. The same goes for a
  flaky test: prove it's flaky, then **fix the flake** — re-running until green
  just hides it for the next person.
- **A code-scanning alert is addressed in a way that sticks — never just
  dismissed (hard requirement).** A dismissal is bound to one alert number, so
  the next edit to that file raises a fresh one: `py/file-not-closed` on one
  module was dismissed twice and reported three times (alerts 550, 558 twelve
  lines later, then 566 once the file moved again), and each dismissal read as
  a disposition while being a deferral. So: if the finding is real, fix it. If
  the analyser is simply less capable than a reader — it does not model
  `NoReturn`, it cannot trace a file handle through a dict — **restructure so
  the property is checkable rather than argued**, which is usually clearer code
  anyway. Then **gate the class**: a duplicate `switch` case and a dead local
  are both ESLint errors for free, so a scan finding one means the linter was
  not asked. Reach for a dismissal only where nothing can be restructured, and
  say in it why not.

## CI capacity is finite — keep the merge chain short

This is a free, public project, so the CI runners are a limited and **contended**
resource, and the contention is wall-clock time rather than just budget. Measured
per-job queue delay (the gap between a run starting and its jobs actually starting)
across four consecutive runs on this repository:

| jobs in flight | median wait before a job starts | p90 |
|---|---|---|
| 80 | **788s** | 1312s |
| 50 | 40s | 126s |
| 40 | 16–32s | 17–111s |

Thirteen minutes of queueing when the queue is busy, against sixteen seconds when it
is quiet. That delay is paid by whichever run you are actually waiting on.

**The dominant cost is the merge chain, not any single run.** Because branch
protection requires branches to be up to date, the moment one PR merges every other
open PR is out of date and must be updated and re-run. So landing N pull requests
costs **N sequential CI cycles**, no matter how many are open at once. Opening them
all early does not shorten that chain; it just adds runs that compete with it.

**Do not reason about the cost from the check count.** The workflow is a DAG
(`prepare` → tests and builds → scans → manifest → `ci-pass`), so the demand at any
instant is the width of the layer currently executing, not the total number of
checks. The measurements above are plainly non-linear for that reason, and a
calculation of the form "N checks against M concurrent slots" will mislead you.

What follows from this, in rough order of how much it saves:

- **Reduce N — put related small changes in one pull request.** Collapsing a dozen
  small fixes into five PRs removes seven whole CI cycles, and it is the only lever
  that shortens the chain itself rather than trimming around it.
- **Bundle by risk, not by size.** A bundle fails as a unit, so one flaky E2E shard
  stalls everything in it. Group documentation and low-risk changes together freely;
  keep anything touching the run lifecycle, the policy or scanning gates, or a
  migration on its own.
- **Don't start a run whose verdict will be thrown away.** In particular, do not
  update a PR's branch until it is genuinely the next one you intend to merge:
  updating early starts a full run that is invalidated the moment anything else
  lands, while competing for the queue with the run you are waiting on.
- **Never leave a persistently failing PR open.** It is re-run on every rebase for
  every other merge and never progresses, which is strictly worse than any choice
  about how many PRs to have in flight.
- **A documentation-only change skips its own CI, but it is NOT free of the chain.**
  It still advances the base branch, so it still puts every other open pull request
  out of date and invalidates whatever they had in flight. Land one when nothing is
  waiting, or batch it with the other documentation you are about to land — not in
  the middle of driving a queue, which is how a "free" merge throws away two runs.

Stacked PRs are not the answer here, for the reasons already given: a stacked PR
shows a reviewer the wrong baseline and breaks when its base merges.

## `runs-on` tracks `ubuntu-latest` — fix forward, never pin back

Every job runs on `ubuntu-latest`, and GitHub moves what that resolves to. The
rollout is **gradual**, so during one the same commit takes a different image
from one run to the next: a job can pass on `main` and fail on a branch cut from
that exact commit, which reads as "my change broke it" and is not.

Diagnose it before anything else when a job fails for a reason your diff cannot
reach, and compare the images rather than guessing:

```sh
gh api "repos/$R/actions/jobs/$JOB_ID/logs" --allow-escape-sequences \
  | sed 's/\x1b\[[0-9;]*m//g' | grep -E 'Image: ubuntu|Image Release'
```

**Then fix forward. Do not pin to the older image.** The failures a new image
exposes are, in this repository's experience, our own latent defects rather than
incompatibilities — one migration surfaced three at once, and every one was
wrong on the old image too:

- a CA generated with `basicConstraints` and no `keyUsage`, which the newer
  OpenSSL correctly refuses to verify through;
- a Pulumi install that took one binary out of a tarball shipping twelve, so the
  language plugins the next step shells out to were on no search path;
- four registry writes that promised idempotency and implemented it as a
  `SELECT` above an `INSERT`, which a concurrent client raced.

Each fix is right on both images, which is the test to apply: if the change you
are about to make would be wrong on the older runner, it is a workaround rather
than a fix. Pinning defers that work and parks the repository on an image that
stops getting security updates, and the longer the pin lasts the larger the
eventual jump — so the one thing it reliably buys is a worse version of the same
afternoon, later.

Pinning is for buying time you will actually spend: a genuine upstream
regression, or a migration too large to absorb in the PR that happened to meet
it. Record why, and open the issue that removes it.

## Every minor release reviews the platform-tool versions

`opa`, `trivy` and `checkov` are not baked into Terrapod's images — they are
pulled through the binary cache, and their versions are Helm values in
`registry.platform_tools` (#1208). That makes an upstream fix a `helm upgrade`
for operators instead of a Terrapod release, which is the whole point; the
trade is that **nothing bumps them but us**.

So **every minor release checks and updates those defaults in `values.yaml`**.
It takes a minute:

```sh
gh api repos/open-policy-agent/opa/releases/latest --jq .tag_name
gh api repos/aquasecurity/trivy/releases/latest    --jq .tag_name
gh api repos/bridgecrewio/checkov/releases/latest  --jq .tag_name
# ...but Checkov is built and published by Terrapod, not taken from upstream, so
# the version you pin MUST be one we have built. Check before bumping it:
gh release list --repo mattrobinsonsre/terrapod | grep '^3\.'
# ansible-core is a PyPI package, not a GitHub release, so ask PyPI
curl -s https://pypi.org/pypi/ansible-core/json | jq -r .info.version
```

**`ansible-core` belongs to the same review and is in neither of the same
places — it is in TWO other places, and they are independent.**

The first is the **API image**, which carries one `ansible-core` pinned in
`services/pyproject.toml` (a line, `~2.21`) and installed from the committed
hash-pinned lock at build time. That is the whole of the API's relationship
with ansible: it runs `ansible-inventory` to resolve a workspace's inventory
once, server-side. It is **not** a Helm value and must not become one —
parsing a static inventory file is one stable operation, so there is nothing
for an operator or a workspace to choose. Review the pin at every minor like
the tools above; bumping it is an ordinary dependency bump.

The second is the **execution-environment images** Terrapod builds and
publishes, one per ansible-core line, which is where the line genuinely
matters: it decides which **target** Pythons a playbook can reach (2.16 is the
newest line reaching a Python 2.7 target, so EL7 support means carrying an EOL
line deliberately). A workspace picks its line in `ansible_version` and gets
that image; the default line is `DEFAULT_ANSIBLE_LINE` in `db/models.py`, one
producer for the column default and the create path. Those images are rebuilt
by their own scheduled job as upstream patches, so nothing here bumps them.

So `ansible-core` has no entry in `PLATFORM_TOOLS` and no `*_mirror_url`
sibling, and **nothing fetches ansible at run time.** An earlier design did —
the API created a virtualenv on first use and `pip install
ansible-core==<the workspace's version>`-ed into it through an in-process
PEP 503 shim over the PyPI pull-through cache. It is gone: what the API ran
depended on a workspace's pin and on reaching an index, and it layered
ansible-specific machinery on a cache that exists for Pulumi's language SDKs.
The PyPI proxy itself stays, for those SDKs and for a collection's own Python
dependencies.

This is now the mechanism that clears a whole class of finding. Before #1208
these tools' vendored modules were reported against Terrapod's own artifacts and
the only response was to argue reachability in the accepted-risk register; four
such entries existed at once and none could be fixed, because you cannot rebuild
someone else's release binary. Bumping the default is the fix that replaced that
argument — skip it for a few releases and the register starts refilling with
things a version bump would have cleared.

Patch releases may skip it unless the patch is *about* one of these tools.

## Patching an older release line

Ordinary releases are cut by tagging `main`. A **patch for a line that `main`
has already moved past** is different, and this is the procedure — introduced
alongside the scheduled release re-scan (#1212), which is what surfaces the need
for one.

[`SECURITY.md`](SECURITY.md) offers *"security fixes only"* for the previous
minor, so this path exists to discharge that promise. The re-scan reports which
supported releases have actionable findings; this is how you act on one.

**The release-branch run is the gate, and it must be green before you tag.**
A push to `release/**` builds `sha-<short>` images exactly as a push to `main`
does, so by tag time `images_exist` is true and the tag workflow **skips** the
tests and builds and goes straight to retagging and publishing. The
verification therefore happens at **merge** time, not at tag time: check it,
the same way `main` CI green on the release commit is already required for a
minor.

This is the same discipline as `main` and deliberately so — the feedback
arrives when the change lands rather than after a tag has been pushed and then
deleted. It was not always this way: a cherry-picked commit is a *new* commit,
so before release branches built on merge there were no `sha-` images for it
and the tag push itself ran the full set. If you are reading an older note that
says the tag push is the gate, this is what replaced it.

**Tagging a red commit falls back to the old behaviour rather than publishing
it.** `create-manifests` requires every lint, test and scan to be success or
skipped, so a failed release-branch run leaves no `sha-<short>` manifest at
all; `images_exist` is then false and the tag run rebuilds and re-tests from
scratch exactly as it used to. So the skip is earned by a green run, not
assumed — which is why this is a saving rather than a hole.

Two things that still hold. `build-query` and `build-ee-agent` run on a tag
even when images exist, deliberately, so the Release attaches the same binaries
the images were baked from. And if anything in the tag run does fail, the
`Cleanup Tag` job deletes the tag, no release is created and no version images
are retagged — so the version is back to "never released" and re-tagging the
same version after a fix is safe and expected.

```sh
git fetch origin --tags
git checkout -b release/v1.1 v1.1.1        # branch from the tag, not from main
# ...then whichever of the two mechanisms below fits...
git push -u origin release/v1.1              # THIS is the gate -- wait for it green
git tag v1.1.2 && git push origin v1.1.2    # retags what that run built
```

### Two mechanisms, and picking the right one

**Cherry-pick**, when the fix already exists on `main` as a discrete commit
that still applies:

```sh
git cherry-pick -x <sha> [<sha> ...]   # -x records where each came from
```

**A minimal fix or version bump made directly on the release branch**, when it
does not. This is not a fallback — for some fixes it is the only correct
mechanism.

The case that forces it: a vulnerable dependency, where the fix on `main` is a
lockfile regenerated a whole minor later. Cherry-picking that lockfile drags
`main`'s entire dependency tree onto the older line, which is exactly the
"fix without the features" rule being violated by the tool meant to uphold it.
Bump the specific packages on the release branch instead and regenerate only
what that requires:

```sh
npm install next@16.2.11 sharp@0.35.3     # on release/v1.1, not main
```

The same applies to a base-image CVE (no code change at all — see the trap
below), a one-line fix that has since been refactored beyond recognition on
`main`, or anything where the upstream commit carries unrelated changes.

**The test is not "did it come from `main`" but "is this the smallest change
that fixes it".** Prefer a cherry-pick when one exists and applies cleanly,
because `-x` records the provenance for free. Write the minimal change directly
when it doesn't, and say so in the commit message — a reviewer needs to know a
patch-branch commit has no counterpart on `main` and why.

Then watch the pipeline through, and verify the published artifacts the same way
as any release (`docker manifest inspect`, `helm pull`).

### The trap: a patch with nothing to cherry-pick

Some findings need **no code change at all** — a base-image CVE is cleared by
rebuilding against a refreshed base. It is tempting to tag the existing commit.

**Don't.** The pipeline skips building when `sha-<short>` images already exist
for that commit, so tagging the commit an existing release already points at
**retags the old images under a new version number**. The result is a release
that claims to fix something and ships the identical bytes. The daily
apt-refresh that would have picked up the fix only applies when a build actually
runs.

Give it a new commit so a real build happens — pushing it to the release branch
is what builds, and the tag then retags what that build produced:

```sh
git commit --allow-empty -m "chore: rebuild v1.1.x against a refreshed base image"
```

### Rules

- **Never merge `main`.** The point is the fix without the features; merging
  defeats it and turns a patch into an untested minor. Cherry-pick or write the
  minimal fix — see above — but never merge.
- **Never *merge* the release branch into `main`** — in either direction of
  travel. Keep the branch; it is where the next patch on that line starts.
  - When the fix came from `main`, its commits are already there and there is
    nothing to bring back.
  - When the fix **originated on the release branch** — because the operators
    who need it are on that line and the change is patch material — cherry-pick
    it *into* `main` with `-x`, so the newer line does not regress it at the next
    upgrade. Do this promptly: a fix that lives only on an older line is a
    regression waiting for whoever upgrades.
- **`-x` on every cherry-pick**, and an explicit note on every commit that is
  *not* one. When someone asks in six months whether a fix is in a line, the
  recorded origin is the answer — and where there is no origin to record, say
  so, or the absence reads as an oversight.
- **A carried comment is wrong on arrival if it states the receiving line's
  reasoning, and a cited line number is wrong by construction.** A comment saying
  "X does not exist here" was true where it was written and false where it lands,
  and left alone it reads as a deliberate choice — which is the shape of stale
  claim that survives review. Cite the **symbol**, never the line: a squash carry
  shifts every number. Grep a carry for sentences stating a default or a count,
  not only for code.
- **Match a carry by CONTENT, never by issue number.** A line that took a whole
  range as one squash contains none of the individual subjects or numbers it
  carried, so a number matcher reports everything as missing. `git show
  "${REF}:path" | grep` for the change's most distinctive identifier — and brace
  the ref, or the shell reads `:path` as a modifier, `git show` prints nothing,
  and `grep -c` answers a confident `0`, which reads as "the fix is absent from
  this line". Print a byte count beside every match count: `bytes=0 hits=0` is
  the trap, `bytes=19394 hits=3` is an answer.
- **When a carry is written as a minimal change rather than a cherry-pick, diff
  the source commit for the lines it CHANGED**, not only the ones it added. An
  addition-only carry cannot see a sibling revision in the same hunk, which is
  how two lines shipped a description asserting the opposite of what the change
  had just delivered.
- **Treat every doc conflict in a carry as a question about which side is
  correct**, not as a merge chore. A conflict is precisely where the two lines
  disagree about one sentence, so one of them is usually wrong — several defects
  have been found exactly that way.
- **A patch stays a patch.** A schema migration, a new API route or response
  attribute, a wire-protocol change, or anything that alters what an existing
  configuration does is not patch material — see
  [Versioning & support](docs/versioning-and-support.md). An **opt-in** Helm
  value or config key whose default leaves the deployment behaving exactly as
  before *is* allowed: the test is whether taking the release can change
  anything for an operator who does not touch their values, and an unset key
  cannot. Adding one still means regenerating the values/config contract
  snapshot on the release branch, which is the usual additive-only check.
- **Bring the accepted-risk register forward with the patch.**
  `pentest/trivy/.trivyignore` and the audit ignore files describe what we
  accept *now*, and both the release gate and the re-scan read them **from the
  branch they are running on**. The re-scan runs on `main`, so it always sees
  the current register. The release pipeline runs on the *release branch*, so
  an old line carries an old register and will block itself on risks we have
  already considered and accepted since. Copying the current register onto the
  release branch is not changing our position — it is applying the position we
  already hold, and it belongs in the same commit as the fixes.
- **Rebuilding an old tag runs today's advisory data against yesterday's tree.**
  Expect the first attempt to fail, and expect it to fail on something that had
  not been published when the tag was cut. That is the mechanism doing its job,
  not a broken pipeline. Read each failure on its merits: prefer the upstream
  fix (a targeted version bump on the branch), and reach for the register only
  where no fix exists. The first attempt is the **push to the release branch**,
  not the tag, which is the point of it being there: the scan fails where
  nothing has been published and there is no tag to clean up.
- **A security-driven patch is still a release.** Being prompted by a scanner
  earns it no shortcut: it goes through the same pre-release process as any
  other patch, including the independent third-party review. A patch cut in a
  hurry against a supported line that people are already running is, if
  anything, the one you least want to skip checks on.
- **Say what it fixes.** The release notes name the advisories the patch
  clears, so an operator can match them against their own scan output without
  guessing. That is the whole reason they are running a scanner.

### Where findings are published

The re-scan raises a **public issue** for dependency findings and sends code
findings to **code scanning**, and the split is deliberate.

Dependency findings are already public — published advisories against public
dependency versions of a public project, reproducible by anyone with
`trivy image ghcr.io/…/terrapod-api:vX.Y.Z`. Publishing them tells operators
what is in the version they are running, and withholding them would protect
nobody.

A static-analysis hit in **Terrapod's own source** is the opposite: a potential
undisclosed vulnerability, and [`SECURITY.md`](SECURITY.md) asks people not to
open a public issue for those. Auto-posting one would breach our own disclosure
process on a schedule. Code scanning alerts are visible only to write-access
users, which is the right audience. **On a public repository, Actions logs and
artifacts are world-readable too** — which is why the Semgrep step emits SARIF
and is never uploaded as an artifact.

Two consequences of that split are worth stating, because both read as gaps:

- **The execution-environment images are scanned, and their findings do not reach
  code scanning at all.** They go through the same normaliser into their own issue
  family, so the Trivy tool page is not a complete picture of what we scan. That is
  deliberate: an EE for an old ansible-core line is unpatchable by construction once
  its interpreter is end-of-life, so the accepted-risk register is the venue that can
  actually dispose of such a finding, and SARIF would add alerts nobody can action.
- **A code-scanning alert is per-ref, and a suppression is part of the tree.** The
  re-scan scans a release tag's own source with today's rules, so a `# nosemgrep`
  comment added to `main` after that tag was cut is not there to be honoured: the
  finding is reported, and stays open against that tag, until the suppression is
  carried to the release branch. Querying the alerts without a `ref` answers for the
  default branch instead and reads as zero, which is how a true per-tag count comes
  to look spurious. Pass `-f ref=refs/tags/vX.Y.Z` when asking what a release has.

## A security fix never costs a supported line its functionality (hard requirement)

A fix shipped to a supported release line closes the hole **without removing
anything an operator was legitimately doing with it**. The whole promise of a
patch is that taking it is safe, so a patch that silently withdraws a capability
is worse than useless: operators learn to delay security updates, which is the
opposite of what the release exists to achieve.

That does not mean preserving the bug. Sort each fix into one of three tiers and
the answer follows.

**Tier 1 — only an attacker can reach the behaviour.** Fix it outright, no
switch. A request that only a forged or replayed credential could make; a code
path reachable solely by skipping a check the surface already applies elsewhere;
an input no honest client would ever send. Nothing legitimate depends on any of
it, so a switch would exist only to re-enable a vulnerability. Do not add one.

**Tier 2 — the behaviour is real but implausibly relied upon.** Fix it *by
default*, and provide a switch for the rare operator who genuinely wants it
back. Judge plausibility honestly rather than defensively — "somebody might
conceivably" is not reliance. Where the capability remains available at a
different level, point at that instead of adding a new knob: a per-request value
that escapes an administrator's ceiling is a bypass, and the administrator's own
setting is where "unlimited" belongs.

**Tier 3 — the behaviour is plausibly relied upon.** The fix still ships, behind
a switch that **defaults to existing behaviour on the supported lines** and to
the secure value on the next major. Anything the product deliberately offers is
tier 3 by definition — if a surface was designed to allow something, withdrawing
it is a feature removal however good the reason.

### One implementation, two defaults

A tier 2 or tier 3 fix is written **once**. The release line and the development
line carry the same code and the same switch; only the default differs. Never
write two behaviours, and never leave a release line with no path to the fix at
all.

This matters for three reasons. The carry is a one-line default change rather
than a divergent reimplementation, so the lines cannot drift. The advisory gets
an honest answer for operators who cannot take a major upgrade today — *fixed by
default in the next major, available now by setting this* — instead of telling
them to wait. And the decision is recorded in a values file, where the operator
who relaxed it and the auditor who reads it later can both see it.

The switch is a config key or Helm value, which is explicitly patch material
when its default changes nothing. It still needs all three legs of the
config-channel contract and a documented default per line.

### A credential that cannot be narrowed has no safe default

Tiers 2 and 3 both assume a middle setting exists — that the fix can hand over
*less* rather than nothing. Where the exposure is a credential we mint, that
holds: ask the provider for a narrower one, scoped to the repositories and
permissions the caller actually needs, and nothing is withdrawn.

Where the credential is a **static secret an operator pasted in**, it does not.
There is no operation that produces a narrower copy of a stored access token.
The only choices are handing it over whole or not handing it over, so
"preserve existing behaviour" and "stop disclosing the credential" are flatly
incompatible and no default can satisfy both.

So this is its own tier, and the rule is about the **default**, not about
whether a switch exists: a non-attenuable credential disclosure is **off by
default on every line, including the supported ones**. A switch may keep the
capability available — an operator with a private runner fleet and a
single-project token may be entirely content with the trade — but it is an
informed opt-in, never the state someone inherits by upgrading.

That is what separates this from tier 3. There, the supported line keeps its
existing default because the behaviour is something operators legitimately
built on. Here the existing default *is* the disclosure, so preserving it would
be preserving the vulnerability; and unlike tier 3 there is no partial setting
to land on, because the credential has no narrower form.

The switch therefore carries the warning, not just the key: what is handed over,
to whom, and what cannot be narrowed about it. An operator turning this on is
accepting a specific disclosure and must be able to read what it is at the point
of turning it on.

Prefer removing the need for the judgement in the first place: where a surface
can take either a mintable credential or a stored one, make the mintable path
the supported one and put the stored path behind this kind of switch, rather
than offering both as equals and explaining the difference in a footnote.

### What a tier 3 default does not excuse

Shipping the insecure default is a mitigation, not a fix, and the release notes
and advisory must say exactly that — naming the key, its default on this line,
and what remains exposed until it is set. A reader must never have to infer from
a version number whether they are protected.

Where a default is merely generous rather than unsafe, leave it alone in the
patch and revisit it on the next major: a default change is the one thing a
patch cannot carry quietly.

## Content hygiene (hard requirements)

These protect the public repository. Git history, PRs, and source are
world-readable forever.

- **No internal references** — commit messages, PR text, **and source
  comments / docstrings** must never reference any company, internal
  hostname, internal repo/project name, internal cluster name, or specific
  customer/deployment. When describing an issue motivated by a real
  deployment, anonymise it ("a multi-workspace monorepo with large tarballs"),
  never name the source. If you catch a leak in your own draft, scrub it
  before pushing.
- **Respect peer open-source projects** — peer projects (such as Terrakube)
  are respected fellow projects, not competitors to disparage. Never denigrate
  them — not in commits, PRs, comments, docs, issues, release notes, or
  conversation — and never passive-aggressively. Honest, factual, neutral
  technical comparison is fine; comparison framed to rank or belittle is not.
  Position Terrapod on its own merits.

## Where to learn more

- [`CONTRIBUTING.md`](CONTRIBUTING.md) — setup + the contribution workflow.
- [`docs/`](docs/) — user and operator documentation
  ([`docs/index.md`](docs/index.md) is the entry point;
  [`docs/local-development.md`](docs/local-development.md),
  [`docs/architecture.md`](docs/architecture.md), and
  [`docs/api-reference.md`](docs/api-reference.md) are good next reads).
