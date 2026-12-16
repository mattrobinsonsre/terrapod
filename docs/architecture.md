# Architecture

This document describes the internal architecture of Terrapod, covering system components, data flow, storage abstractions, the runner execution layer, authentication flows, and VCS integration.

---

## Why a single organization

Terrapod is deliberately **single-organization**: there is exactly one implicit organization, always named `default`, and the concept is intentionally absent from the data model and API surface (there is no `org_name` column anywhere). This is a design choice, not a missing feature — the reasoning:

**Organizations are a SaaS multi-tenancy mechanism.** In Terraform Cloud — a hosted, multi-tenant SaaS — an *organization* is the boundary that keeps many unrelated customers apart on shared infrastructure; each customer signs up as its own org. That boundary exists because the control plane is shared by parties who must never see each other's state.

**Terrapod is self-hosted, so that boundary is already the deployment.** A Terrapod installation belongs to one team that runs it. The isolation an organization provides in SaaS is, here, provided by the install itself. When you genuinely need two *isolated tenants*, the answer is a **second Terrapod instance** — a second Helm release — which gives **stronger** isolation than org-scoping inside one database ever could: separate database, separate Redis, separate object storage, independent upgrade cadence, and independent blast radius. Org-scoping within a shared schema is a softer boundary (one bug, one bad query, one migration touches every tenant); separate installs are a hard one.

**This is the direction HashiCorp itself now recommends.** Multiple organizations were Terraform Enterprise's original design for segmenting discrete lines of business, but current HashiCorp guidance steers *away* from it. The validated pattern [*Migrate Terraform Enterprise organizations to projects*](https://developer.hashicorp.com/validated-patterns/terraform/migrate-terraform-orgs-projects) recommends "minimizing organizations and leveraging projects to isolate RBAC, assign policy sets and variable sets, isolate VCS integrations and other features," noting that proliferating organizations "creates a significant maintenance burden on the platform team and introduces negative performance impacts." The modern TFE / HCP Terraform shape is **one organization, segmented internally** — not many organizations.

**Terrapod takes the same shape, with labels instead of projects.** Where HashiCorp's guidance segments a single org with *projects* and *teams*, Terrapod segments with [label-based RBAC](rbac.md): roles match workspaces by label allow/deny rules (e.g. `team: payments` + `env: prod` → `write`), and the same labels drive filtering across the UI. A workspace can belong to any combination of dimensions rather than a single project, so labels cover the project/team segmentation use case — more flexibly — without the organization (or project, or team) hierarchy.

**What you give up, and why it's worth it.** You cannot present several *named* organizations through one endpoint. In exchange, the platform sheds an entire axis of complexity — no org column on every table, no org-scoped RBAC and membership, no org switcher — that a single-company, self-hosted deployment does not need. If your requirement is truly multi-tenant (separate, mutually-distrusting tenants), run an instance per tenant; if it is segmentation within one company, labels already do it.

**Running several instances in one cluster is supported.** Each install is a separate release in its own namespace, with its own database, object storage and Redis — nothing is shared, and the namespace is the boundary. Give each install its **own release name** as well; the chart namespace-qualifies the cluster-scoped objects it creates (a `ClusterRole` and binding for reading nodes), so identical release names in different namespaces no longer collide, but distinct release names keep every object name obviously attributable to one install.

---

## System Components

```
+-------------------------------------------------------------------+
|                        Kubernetes Cluster                          |
|                                                                    |
|  +---------------------+    +----------------------------------+  |
|  |   Ingress            |    |   terrapod namespace              |  |
|  |   (nginx / traefik)  |--->|                                  |  |
|  +---------------------+    |  +-------------+  +-----------+  |  |
|                              |  | Next.js Web |  | FastAPI   |  |  |
|                              |  | (BFF proxy) |->| API       |  |  |
|                              |  +-------------+  +-----+-----+  |  |
|                              |                         |         |  |
|                              |  +-------------+  +-----+-----+  |  |
|                              |  | Runner      |  | Migrations |  |  |
|                              |  | Listener    |  | (Alembic)  |  |  |
|                              |  +------+------+  +-----------+  |  |
|                              +---------|-------------------------+  |
|                                        |                           |
|  +-------------------------------------|-------------------------+ |
|  |   runner namespace                  |                         | |
|  |                           +---------v---------+               | |
|  |                           | K8s Job (runner)  |               | |
|  |                           | terraform / tofu  |               | |
|  |                           +-------------------+               | |
|  +---------------------------------------------------------------+ |
+-------------------------------------------------------------------+
         |              |              |
   +-----v----+  +-----v----+  +-----v---------+
   | PostgreSQL|  |  Redis   |  | Object Storage|
   | (external)|  | (external|  | (S3/Azure/GCS |
   +----------+   +----------+  |  /filesystem) |
                                +---------------+
```

### Component Responsibilities

| Component | Purpose | Implementation |
|---|---|---|
| **Next.js Web** | Single ingress entry point; serves UI pages and proxies API calls | Next.js 16, React 19, Tailwind CSS, Radix UI |
| **FastAPI API** | All business logic, the TFE V2 CLI-surface subset (`/api/tfe/v2/`) + the Terrapod-native API (`/api/v1/`), auth, registry, VCS polling | Python 3.14+, FastAPI, SQLAlchemy async, Pydantic |
| **Runner Listener** | Receives run events via SSE, creates K8s Jobs, reports status, streams logs | Same Python codebase as API, different entrypoint |
| **Runner Jobs** | Ephemeral containers that execute `terraform` or `tofu` | Slim Debian image (`python:3.14-slim`) with git/openssh-client/opa; pure-Python orchestrator |
| **PostgreSQL** | Relational data: users, workspaces, state metadata, runs, registry | PostgreSQL 14+ |
| **Redis** | Sessions, auth state, listener heartbeats, SSE event channels, Job status cache, API token role cache | Redis 7+ |
| **Object Storage** | State files, config tarballs, plan outputs, logs, registry artifacts, cache | S3, Azure Blob, GCS, or filesystem |

---

## BFF (Backend For Frontend) Pattern

All traffic enters through the Next.js frontend via a single Ingress rule. The browser never communicates directly with the FastAPI API server.

```
Browser                Next.js (port 3000)         FastAPI API (port 8000)
  |                         |                              |
  |--- GET /workspaces ---->|                              |
  |    (page render)        |                              |
  |<--- HTML + JS ----------|                              |
  |                         |                              |
  |--- GET /api/v1/... ---->|                              |
  |    (data fetch)         |--- proxy /api/* ------------>|
  |                         |<-- JSON response ------------|
  |<--- JSON response ------|                              |
```

**How it works:**

- `next.config.js` defines rewrites: `/api/*` and `/.well-known/*` are proxied to the API service via the `API_URL` environment variable (e.g., `http://terrapod-api:8000`)
- The Ingress has a single backend: the web service
- This eliminates CORS entirely -- all requests are same-origin from the browser's perspective
- In production, only the web service needs to be exposed; the API service is cluster-internal

**Source files:**
- `web/next.config.js` -- rewrite rules
- `helm/terrapod/templates/ingress.yaml` -- single-backend Ingress
- `helm/terrapod/templates/deployment-web.yaml` -- API_URL env var injection

---

## Real-Time Updates (SSE + Polling)

The frontend uses two strategies for keeping data fresh without manual page reloads:

### Server-Sent Events (SSE)

High-priority pages that users watch actively use SSE for instant updates. The API publishes events to Redis pub/sub channels; SSE endpoints subscribe and forward events to the browser through the BFF proxy.

**SSE channels:**

| Redis Channel | SSE Endpoint | Frontend Hook | Used By |
|---|---|---|---|
| `tp:run_events:{ws_id}` | `GET /api/v1/workspaces/{id}/runs/events` | `useRunEvents` | Workspace detail page |
| `tp:workspace_list_events` | `GET /api/v1/workspace-events` | `useWorkspaceListEvents` | Workspace list page |
| `tp:pool_events:{pool_id}` | `GET /api/v1/agent-pools/{id}/events` | `usePoolEvents` | Agent pool detail page |
| `tp:listener_events:{pool_id}` | `GET /api/v1/listeners/{id}/events` | (listener code) | Runner listeners |

**Shared SSE engine (`use-sse.ts`):**

All frontend SSE hooks are thin wrappers around a shared `useSSE` hook that provides:

- **Read timeout** (10s default) — if no data arrives (including keepalives sent every ~1s), the connection is assumed dead and reconnected. Catches NAT timeouts, load balancer idle disconnects, and hung backends.
- **Reconnect-triggered reload** — `onReconnect` callback fires after a successful reconnect (not initial connect), letting each page do a full data reload to catch events missed during the gap.
- **Exponential backoff** — 1s → 30s cap, resets on successful connection.
- **Visibility-aware** — pauses reconnection in background tabs, resumes on tab focus.
- **Connection status** — returns `connected` boolean for optional "Reconnecting..." UI indicator.

**BFF compression bypass:** SSE endpoints MUST have `Content-Encoding: none` headers configured in `web/next.config.js`. Without this, Next.js gzip compression buffers small SSE messages (keepalives, events) indefinitely because the encoder waits for enough data to fill a compression block.

**DB pool safety:** SSE endpoints MUST NOT use `Depends(get_current_user)` or `Depends(get_db)` — these hold database connections for the entire request lifetime, which for SSE means forever. Instead, SSE endpoints use `authenticate_request()` or `authenticate_listener()` which create short-lived sessions that are released before streaming begins.

### Polling

Medium-priority admin and registry pages use `usePollingInterval` for periodic data refresh:

| Page Category | Interval | Examples |
|---|---|---|
| Admin lists | 30s | Agent pools list, audit log |
| Admin/registry detail | 60s | Variable sets, users, roles, VCS, binary cache, modules, providers |

The polling hook is visibility-aware — it skips intervals when the tab is backgrounded.

---

## Storage Abstraction

Terrapod uses a protocol-based storage abstraction with four backends: AWS S3, Azure Blob and GCS through each provider's native SDK, plus a filesystem PVC for development. There is no S3 compatibility shim or MinIO dependency.

### ObjectStore Protocol

Defined in `services/terrapod/storage/protocol.py`:

```
ObjectStore Protocol
  |
  +-- put(key, data, content_type) -> None
  +-- get(key) -> bytes
  +-- delete(key) -> None
  +-- head(key) -> ObjectMeta
  +-- list(prefix) -> list[str]
  +-- presigned_get(key, expires) -> PresignedURL
  +-- presigned_put(key, content_type, expires) -> PresignedURL
```

### Backend Implementations

| Backend | Module | Auth | Use Case |
|---|---|---|---|
| **AWS S3** | `storage/s3.py` | IAM / IRSA | Production (AWS) |
| **Azure Blob** | `storage/azure.py` | Managed Identity / connection string | Production (Azure) |
| **GCS** | `storage/gcs.py` | Workload Identity / service account | Production (GCP) |
| **Filesystem** | `storage/filesystem.py` | HMAC-signed URLs | Local dev, CI |

### Storage Key Layout

All storage paths are constructed via `storage/keys.py`:

```
state/index.yaml                                        # State index (break-glass DR recovery)
state/{workspace_id}/{version_id}.tfstate               # State files (encrypted at rest by object store)
state/{workspace_id}/{version_id}.backup.tfstate         # State backups
config/{workspace_id}/{config_version_id}.tar.gz         # Configuration tarballs
plans/{workspace_id}/{run_id}.tfplan                     # Plan output
logs/{workspace_id}/plans/{run_id}.log                   # Plan logs
logs/{workspace_id}/applies/{run_id}.log                 # Apply logs
runs/{workspace_id}/{run_id}.auto.tfvars                 # Generated .tfvars files
registry/modules/{ns}/{name}/{prov}/{ver}.tar.gz         # Private modules
registry/providers/{ns}/{name}/{ver}/...                  # Private providers
cache/providers/{host}/{ns}/{type}/{ver}/{file}           # Cached providers
cache/binaries/{tool}/{ver}/{os}_{arch}                   # Cached CLI binaries
uploads/packages/{eco}/{name}/{file}                      # Operator-uploaded packages
uploads/providers/{host}/{ns}/{type}/{ver}/{file}         # Operator-uploaded providers
uploads/binaries/{tool}/{ver}/{os}_{arch}                 # Operator-uploaded binaries
cache/provider/terrapod/{ver}/...                         # Platform provider cache
module_overrides/{commit_sha}/{ns}/{name}/{prov}.tar.gz  # Module impact analysis overrides
policies/{policy_set_id}/{version_id}.tar.gz              # Policy set bundles
```

### Presigned URLs

File uploads and downloads for the **registry** (module tarballs, provider binaries, state version content) use presigned URLs. The API generates time-limited URLs; clients upload/download directly to/from storage. This keeps large files off the API server.

**Runner artifacts** (config archives, state files, plan files, logs) use a different pattern: authenticated API endpoints at `/api/v1/runs/{run_id}/artifacts/*` that require a runner token. Downloads return 302 redirects to presigned storage URLs; uploads are received directly by the API and written to storage. This eliminates the need for presigned URL env vars in runner Jobs.

For the filesystem backend, URLs are HMAC-signed and served by `storage/filesystem_routes.py` endpoints on the API server itself.

---

## Runner Architecture (ARC Pattern)

Terrapod's execution layer follows the Actions Runner Controller (ARC) pattern: a long-lived controller (the runner listener) receives events via SSE and creates ephemeral Kubernetes Jobs. The API owns all run lifecycle state via a periodic reconciler.

### Execution Flow

```
1. User/VCS creates a Run (status: pending → queued)
        |
2. API publishes "run_available" event to pool's SSE channel (Redis pub/sub)
        |
3. Listener receives SSE event → claims run: GET /api/v1/listeners/{id}/runs/next
        |
4. Listener requests a runner token, naming the Job's phase:
   POST /api/v1/listeners/{id}/runs/{run_id}/runner-token  {"phase": "plan"}
   - Returns a short-lived HMAC-signed token scoped to run_id AND that phase
   - A listener older than the phase claim sends none and gets an unphased
     token, which still works (the claim is additive on the wire)
        |
5. Listener creates K8s Job in runner namespace
   - Image: terrapod-runner (slim Debian + python + git + opa)
   - Resources: from workspace config (cpu/memory requests + 2x limits)
   - Terraform vars: mounted tfvars file from the vars Secret (not env)
   - Env vars: workspace env vars via secretKeyRef (values never in Job spec)
   - TP_AUTH_TOKEN via secretKeyRef (token never in Job spec)
   - Service account: per-pool SA > global runner config SA > K8s default
   - Azure Workload Identity pod label added when `runners.azureWorkloadIdentity: true`
        |
6. Listener creates K8s Secrets (tprun-{run_short}-{phase}-auth + -vars)
   - auth Secret: the runner token
   - vars Secret: terraform.tfvars.json blob (mounted) + env var keys (secretKeyRef)
   - ownerReference → Job (K8s GC deletes both Secrets when Job is cleaned up)
        |
7. Listener reports Job name/namespace back to API ← LISTENER IS DONE
        |
8. Runner Job starts (authenticates all API calls with TP_AUTH_TOKEN):
   a. Fetches terraform/tofu binary from binary cache (authenticated)
   b. Downloads config tarball via artifact endpoint (redirect-aware)
   c. Downloads current state via artifact endpoint (redirect-aware)
   d. Runs terraform init (providers via authenticated network mirror)
   e. Runs terraform plan (or apply)
   f. Uploads plan log + plan file via artifact endpoints (PUT)
   g. Reports has_changes to API (plan phase only)
        |
9. Run reconciler (2s periodic task) drives state transitions:
   a. Publishes "check_job_status" event via SSE → listener queries K8s
   b. Listener POSTs Job status to Redis
   c. Reconciler reads status from Redis → transitions run state
   d. On plan success + auto-apply: transitions to confirmed → apply phase
        |
10. Job completes, TTL controller cleans up after 10 minutes
    Secret is GC'd via ownerReference when Job is deleted
```

### Signal Forwarding and Graceful Termination

Runner Jobs use a configurable `terminationGracePeriodSeconds` (default 120, set via `runners.terminationGracePeriodSeconds` in Helm). The Python orchestrator (`services/terrapod/runner/job_entrypoint.py`) implements time-budgeted graceful shutdown with a SIGKILL watchdog:

```
T=0: K8s sends SIGTERM to PID 1 (python -m terrapod.runner.job_entrypoint)
    |
    v
exec_subprocess.run signal handler (registered per terraform/tofu invocation)
    |
    v
Forwards SIGINT to terraform/tofu child process
(SIGINT is HashiCorp's recommended signal for containers)
    |                                          |
    v                                          v
Terraform graceful shutdown            Background watchdog thread starts
(finishes API call, writes state,      (sleeps CHILD_GRACE seconds,
 releases lock, exits)                  then sends SIGKILL if still running)
    |
    v
T=0→T=95s: Wait for terraform to exit (or be killed by watchdog)
    |
    v
T=95s→T=115s: try/finally block in job_entrypoint.main runs the
              EXIT-trap equivalent:
    - Roll per-phase logs (init.log, plan.log, apply.log) into the
      combined log via LogCapture.append_file
    - upload_combined_log → /artifacts/{phase}-log
    - resource_profile.post_profile → /resource-profile (cgroup peak
      memory + cumulative CPU, plus the run's exit code)
    |
    v
T=120s: K8s SIGKILL deadline
```

**Key design decisions:**
- **SIGINT, not SIGTERM**: HashiCorp recommends SIGINT for container graceful shutdown. A second signal (INT or TERM) causes ungraceful abort that may skip state writing entirely
- **SIGKILL watchdog**: Only one signal is ever sent. If terraform hangs, the watchdog escalates to SIGKILL after `CHILD_GRACE` seconds
- **State upload is fatal**: If state upload fails after a successful apply, the apply phase calls `POST /api/v1/runs/{run_id}/state-diverged` to flag the workspace and the orchestrator exits non-zero
- **Time budget**: `TP_TERMINATION_GRACE` env var (from Helm `runners.terminationGracePeriodSeconds`) partitions the K8s grace period between terraform shutdown and artifact uploads (25s reserved for uploads)

The orchestrator is `services/terrapod/runner/job_entrypoint.py`; each phase is its own module under `services/terrapod/runner/phases/`.

### Agent Pools and Listeners

![Agent Pools](images/admin-agent-pools.png)

All listeners follow the same flow — there is no distinction between pool types:

1. An admin creates an **agent pool** via the API (e.g. "production", "dev")
2. An admin generates a **join token** for the pool (default: 2 uses, 1h expiry)
3. The listener Deployment is configured with `TERRAPOD_JOIN_TOKEN` and `TERRAPOD_API_URL`
4. On startup, each listener pod looks for a Kubernetes Secret named after the Deployment (`{release-fullname}-listener-credentials`, supplied via `TERRAPOD_CREDENTIALS_SECRET_NAME`) in its own namespace. If present and valid, it adopts the existing identity (cert, key, CA, listener-id) and skips the join entirely
5. If no Secret exists, the pod calls `POST /api/v1/agent-pools/join` with the token. The API validates it (SHA-256 hash, expiry, `max_uses`), issues a short-lived X.509 certificate (Ed25519, 1h validity by default), and returns the listener ID, cert, and pool ID
6. The pod writes the credentials to the Secret. If the create returns `409 AlreadyExists` (another pod won the race), the loser re-reads the Secret and adopts the winner's identity
7. The listener authenticates subsequent API calls with `X-Terrapod-Client-Cert-Fingerprint` (the certificate's SHA-256 fingerprint), or `X-Terrapod-Client-Cert` (base64-encoded PEM) if it predates that — see [runners.md](runners.md#identifying-by-fingerprint-rather-than-by-certificate)
8. The listener connects to the SSE endpoint (`GET /api/v1/listeners/{id}/events`) — a persistent outbound HTTP stream for receiving events from the API
9. Heartbeats every 60s (300s TTL in Redis), SSE event loop handles run claims, Job status queries, log streaming, and cancellation

The Secret-backed identity model means a listener Deployment has **one shared identity across all pods**, surviving pod replacement and rolling updates without re-joining. See [Runners → Listener identity](runners.md#listener-identity) for the full bootstrap, renewal, and rotation lifecycle.

A listener can be deployed in the same cluster as the API or in a completely separate cluster — the join flow is identical. The SSE connection is outbound from the listener to the API, which works through firewalls without requiring inbound access. The Helm chart deploys a listener as a Deployment using a dedicated lightweight Docker image (`terrapod-listener`, ~225MB) that includes only the listener's dependencies (httpx, kubernetes, pydantic, structlog). The entrypoint is `python -m terrapod.runner.listener`. The listener has RBAC to create/watch/delete Jobs and Pods in the runner namespace, plus scoped `get/list/watch/patch/update/delete` on its own credentials Secret.

**Multiple listener replicas** are supported for high availability. Set `listener.replicas > 1` — all pods share one identity (the credentials Secret) but each derives a unique heartbeat name by appending its Kubernetes pod name to the configured base name (`{base_name}-{pod_name}`). All replicas in a pool compete for queued runs via atomic Postgres locking (`SELECT ... FOR UPDATE SKIP LOCKED`). No leader election is required — Redis heartbeats track each pod independently, and stale records from terminated pods auto-expire after the 300s heartbeat TTL.

![Agent Pool Detail](images/admin-agent-pool-detail.png)

Pools are never auto-created. For initial deployment, the bootstrap job can optionally create a pool and join token when `TERRAPOD_BOOTSTRAP_POOL_NAME` is configured. For local development, Tilt automates this via a `setup-dev-pool` resource.

### Per-Workspace Resources

Each workspace has `resource_cpu`, `resource_memory` and `parallelism` columns:

| Setting | Default | Description |
|---|---|---|
| `resource_cpu` | `1` | CPU request for runner Jobs |
| `resource_memory` | `2Gi` | Memory request for runner Jobs |
| `parallelism` | `10` | How many operations the engine performs at once, in the **plan/apply** phase |
| `configure_parallelism` | unset | How many **hosts** a configure drives at once (ansible's `forks`). Unset inherits `parallelism` |

Limits are computed as 2x the requests automatically. All three are snapshotted to the `runs` table at run creation time so they remain stable even if the workspace is later modified.

**Parallelism is the setting that turns the other two into load.** The CPU and memory above
decide what a run is given; parallelism decides how hard it leans on it. A large state at high
concurrency on a small runner is where runs go slow or get OOM-killed, and it is also the lever
to reach for when a provider or upstream API rate-limits under concurrent calls — lowering it
throttles the caller rather than resizing the machine.

It is one setting per **phase**, not per engine. Across engines the question really is the
same one: `-parallelism` for terraform/tofu and `--parallel` for Pulumi run in the same
container, in the same phase, against a provider API, so `parallelism` serves both.

Across phases it is not. A configure runs in the execution-environment sidecar, which
`ee_resource_cpu`/`ee_resource_memory` size independently of the orchestrator — by default at
half of it — and it counts **hosts** rather than resource operations, bounded by that
container's own CPU and memory. So the configure phase has `configure_parallelism`, and the
two can be tuned without each other: lowering `parallelism` for a rate-limited provider no
longer throttles the configure with it, and raising the configure's concurrency for a large
inventory no longer asks terraform for the same.

Unset means it inherits `parallelism`, which is what every workspace did before the setting
existed. `0` is not the inherit marker and is refused: terraform reads `-parallelism=0` as
"no limit", so reusing it would make one setting's marker another's unbounded.

The default of 10 is terraform's own, chosen so that introducing the setting changed no existing
workspace's behaviour. It is held explicitly rather than left to each engine because Pulumi
derives its default from the CPU count: with CPU itself a per-workspace setting, resizing a
runner would otherwise silently change concurrency with nothing in the configuration saying so.

---

## Certificate Authority

Terrapod includes a built-in Certificate Authority for authenticating runner listeners.

```
CA Initialization (first startup)
    |
    v
Generate Ed25519 keypair
CN = "Terrapod Certificate Authority"
Store in certificate_authority DB table (single row)
    |
    v
Listener Join Flow:
    1. Admin creates agent pool + join token (default: 2 uses, 1h expiry)
    2. Listener pod reads K8s Secret {fullname}-listener-credentials
       - If valid cert present: adopt and skip join
       - Otherwise: continue to step 3
    3. Listener calls POST /api/v1/agent-pools/join with the token
    4. API validates join token (SHA-256 hash, expiry, max_uses)
    5. API issues short-lived X.509 certificate (1h default) with SAN URIs:
       - terrapod://listener/{name}
       - terrapod://pool/{pool_name}
    6. Returns: listener ID, pool ID, certificate, private key, CA cert
    7. Listener writes Secret. On 409 AlreadyExists: re-read and adopt winner's identity
    |
    v
Ongoing Authentication:
    - Listener sends X-Terrapod-Client-Cert-Fingerprint (SHA-256 hex), or X-Terrapod-Client-Cert (base64 PEM) if older
    - API verifies: CA signature, expiry, CN->DB lookup, fingerprint match
    |
    v
Certificate Renewal (multi-pod safe):
    - Each pod sleeps until cert reaches its renewal threshold
      (validity/2 + per-pod splay 0..30s, hash of POD_NAME)
    - Re-read the Secret first: if another pod already renewed, adopt and skip /renew
    - Otherwise: POST /api/v1/listeners/{id}/renew (3 attempts with backoff)
    - Write Secret with resourceVersion CAS — on conflict, re-read and adopt
    - On /renew 401/403: clear Secret, fall back to join-token bootstrap
```

**Source files:**
- `services/terrapod/auth/ca.py` -- CA keypair generation, certificate issuance
- `services/terrapod/api/routers/agent_pools.py` -- join and renew endpoints
- `services/terrapod/runner/identity.py` -- join token identity establishment

---

## Authentication Flows

### Web UI Login (Session-Based)

```
Browser                  Next.js              API               IDP (OIDC/SAML)
  |                         |                   |                     |
  |-- GET /login ---------->|                   |                     |
  |<-- Login page ----------|                   |                     |
  |                         |                   |                     |
  |-- Click SSO button ---->|                   |                     |
  |                         |-- GET /api/v1/auth/authorize ----------> |
  |                         |<-- redirect URL --|                     |
  |<-- 302 redirect --------|                   |                     |
  |                         |                   |                     |
  |-- Follow redirect ------------------------------------------------>|
  |<-- IDP login page ------------------------------------------------|
  |-- Authenticate -------------------------------------------------->|
  |<-- 302 to /api/v1/auth/callback?code=xxx&state=yyy -------        |
  |                         |                   |                     |
  |-- GET /api/v1/auth/callback?...    |                              |
  |                         |-- validate state -->                    |
  |                         |-- exchange code --->                    |
  |                         |<-- session token --|                    |
  |<-- Set session, redirect to / --------------|                     |
```

### Terraform CLI Login (OAuth2 PKCE)

```
terraform login terrapod.local
  |
  |-- GET /.well-known/terraform.json
  |   Returns: { "login.v1": { "client": "terraform-cli", "grant_types": ["authz_code"],
  |              "authz": "/oauth/authorize", "token": "/oauth/token", ... } }
  |
  |-- Opens browser to /oauth/authorize?
  |   response_type=code&client_id=terraform-cli&
  |   code_challenge=xxx&code_challenge_method=S256&
  |   redirect_uri=urn:ietf:wg:oauth:2.0:oob:auto&state=yyy
  |
  |-- API stores auth state in Redis (5min TTL), redirects to IDP
  |-- User authenticates with IDP
  |-- IDP callback generates one-time auth code (60s TTL in Redis)
  |-- Browser receives auth code, terraform CLI extracts it
  |
  |-- POST /oauth/token
  |   grant_type=authorization_code&code=xxx&code_verifier=yyy
  |
  |-- API validates PKCE, creates API token in PostgreSQL
  |-- Returns: { "access_token": "{id}.tpod.{secret}", "token_type": "bearer" }
  |
  |-- terraform stores token in ~/.terraform.d/credentials.tfrc.json
```

### Unified Auth Dependency

The API uses a single auth dependency (`api/dependencies.py:get_current_user`) for all endpoints. Three authentication methods are evaluated in priority order:

```
Incoming request
  |
  v
1. If Authorization: Bearer <token> header present:
   a. Try runner token:
      - Token starts with "runtok:" prefix?
      - Verify HMAC-SHA256 signature + check expiry
      - Check the run is still live: a revocation marker in Redis, else one
        indexed read of the run's status (terminal or missing => 401)
      - Return AuthenticatedUser with auth_method="runner_token",
        run_id={scoped_run_id}, run_phase={plan|apply|None}
   b. Try API token lookup:
      - SHA-256 hash the token
      - Query api_tokens table by hash
      - Check max TTL (created_at + config TTL)
      - Resolve roles from role_assignments + platform_role_assignments
   c. Try session lookup:
      - Query Redis: tp:session:{token}
      - Slide TTL on hit (12h)
      - Return cached user + roles
  |
  v (no Bearer, or Bearer didn't match)
2. Return 401 Unauthorized
```

Runner tokens are checked first because the HMAC comparison is purely computational and rejects a forged token before any lookup. A token that verifies is then checked for revocation — a Redis marker, falling back to one indexed read of the run's status on a miss (GHSA-xmrf-hxq9-m59m) — so a valid runner token costs one cached lookup rather than none. The diagram above shows that step.

---

## VCS Integration

Terrapod uses a polling-first design for VCS integration. No inbound connections are required -- only outbound HTTPS to VCS provider APIs.

```
+-------------------+                    +------------------+
|  API Server       |                    |  VCS Providers   |
|                   |                    |                  |
|  +-------------+  |   HTTPS (outbound) |  +------------+ |
|  | VCS Poller  |--+-------------------->  | GitHub API | |
|  | (async task)|  |    every 60s       |  +------------+ |
|  +------+------+  |                    |  +------------+ |
|         |         |   HTTPS (outbound) |  | GitLab API | |
|         |         +-------------------->  +------------+ |
|         |         |                    +------------------+
|         v         |
|  For each workspace with VCS:          +------------------+
|  1. Check branch HEAD SHA              | Optional:        |
|  2. Check open PRs/MRs                 | GitHub webhook   |
|  3. If new SHA detected:               | POST /api/v1/    |
|     - Download tarball                 | vcs-events/github|
|     - Create ConfigurationVersion      +--------+---------+
|     - Queue Run                                 |
|                                    triggers immediate poll
|
|  Then: autodiscovery pass — for every connection with enabled
|  AutodiscoveryRule rows, scan open PRs and auto-create
|  workspaces for changed paths matching `pattern` (and not
|  matching `ignore_patterns`). Created workspaces are picked up
|  by the next workspace-poll iteration via the normal flow.
|  Webhooks call the same autodiscovery pass scoped to the
|  webhook's repo.
```

### Provider Dispatch

The `VCSProvider` protocol (`services/terrapod/services/vcs_provider.py`) defines the interface. The poller dispatches to the correct provider based on the VCS connection's `provider` field:

| Operation | GitHub | GitLab |
|---|---|---|
| Get branch SHA | GitHub API (installation token) | GitLab API (access token) |
| Get default branch | GitHub API | GitLab API |
| Download archive | GitHub API (tarball) | GitLab API (tarball) |
| List open PRs/MRs | GitHub API (pulls) | GitLab API (merge requests) |
| List open PRs/MRs across the repository | GitHub API (pulls, paginated) | GitLab API (merge requests, paginated) |
| Parse repo URL | github.com/org/repo | gitlab.com/group/project |

For detailed setup instructions, see [vcs-integration.md](vcs-integration.md).

---

## Distributed Task Scheduler

The API server is designed to run with **multiple replicas** behind a load balancer. All background tasks -- periodic and event-triggered -- are coordinated via a distributed scheduler (`services/terrapod/services/scheduler.py`) using Redis. There is no leader election. Any replica can execute any task; Redis provides mutual exclusion.

### Periodic Tasks

Registered at startup with a name, interval, and async handler. Each replica runs a scheduler loop that tries `SET NX EX` on a Redis claim key every interval. Exactly one replica wins per interval. A separate "running" key (TTL = 3x interval) prevents overlap if a task execution exceeds its interval.

```
Replica A                Redis                    Replica B
    |                       |                         |
    |-- SET NX claim key -->|                         |
    |<-- OK (won) ---------|                         |
    |                       |<-- SET NX claim key ----|
    |                       |-- nil (lost) ---------->|
    |                       |                         |
    |-- execute task ------>|                         |
    |-- SET running key --->|                         |
    |   (TTL = 3x interval) |                         |
    |                       |                         |
    |-- task complete ----->|                         |
    |-- DEL running key --->|                         |
```

Currently registered periodic tasks:

| Task | Interval | Handler | Description |
|---|---|---|---|
| `vcs_poll` | 60s (configurable) | `vcs_poller.poll_cycle` | Poll VCS providers for new commits and PRs, record which workspaces each PR head affects, and post the aggregate PR statuses |
| `registry_vcs_poll` | 300s (`vcs.module_poll_interval_seconds`) | `registry_vcs_poller.poll_cycle` | Poll VCS for new module version tags |
| `audit_retention` | 86400s (daily) | `audit_service.purge_old_entries` | Purge audit log entries older than retention period |
| `drift_check` | 300s (configurable) | `drift_detection_service.drift_check_cycle` | Check workspaces for infrastructure drift |
| `run_reconciler` | 2s | `run_reconciler.reconcile_runs` | Drive run state transitions based on Job outcomes |
| `module_impact_poll` | 300s (`vcs.module_poll_interval_seconds`) | `module_impact_service.module_impact_poll_cycle` | Poll module PRs and create speculative runs on linked workspaces |

### Triggered Tasks

Event-driven work items pushed to a Redis LIST queue. Any replica's consumer loop dequeues and executes. Deduplication via `SET NX` with TTL prevents duplicate items (e.g. rapid-fire webhooks for the same repo).

Currently registered trigger handlers:

| Handler | Description | Dedup |
|---|---|---|
| `vcs_immediate_poll` | Webhook-triggered immediate VCS poll for a specific repo | Per repo (5 min) |
| `vcs_commit_status` | Post commit status to VCS provider on run state change; for a pull-request run also recompute and post the aggregate `plan`/`policy`/`apply` statuses ([details](vcs-integration.md#aggregate-statuses)) | Per run+status (60s) |
| `notification_deliver` | Deliver workspace notification on run state change | Per run+trigger (60s) |
| `run_task_call` | Deliver run task webhook to external service | Per result (5 min) |
| `drift_run_completed` | Update workspace drift status when drift run completes | Per run (5 min) |
| `module_test_completed` | Post VCS commit status and PR comment for module-test runs | Per run (5 min) |
| `module_impact_immediate_poll` | Webhook-triggered immediate module impact poll | Per repo (5 min) |
| `registry_vcs_immediate_poll` | Webhook-triggered immediate module **tag** poll, so a new version publishes without waiting for the module interval (#1149) | Per repo (5 min) |

### Key Redis Patterns

| Key | Purpose | TTL |
|---|---|---|
| `tp:sched:{name}:claim` | Periodic task distributed mutex | interval |
| `tp:sched:{name}:running` | Task currently executing flag | 3x interval |
| `tp:sched:{name}:last` | Last completed execution timestamp | -- |
| `tp:sched:triggers` | Triggered task queue (Redis LIST) | -- |
| `tp:sched:trigger:{dedup}` | Trigger deduplication key | 5 min |
| `tp:pr_skip:{workspace}:{pr}:{head-sha}:{prefix-digest}` | A pull request the trigger-prefix filter rejected, so the decision is made once per PR head rather than once per poll cycle. The digest covers the resolved prefixes, so editing them re-evaluates. Safe to delete by hand. | 30 days |

### Adding New Scheduled Tasks

To add a new background task:

1. Write an async handler function (no arguments for periodic, `dict` argument for triggered)
2. In `app.py` lifespan, call `register_periodic_task()` or `register_trigger_handler()`
3. The scheduler starts all registered tasks automatically via `start_scheduler()`

**Never** use `asyncio.create_task()` directly for background work in the API server. Always use the scheduler to ensure multi-replica correctness.

**Source:** `services/terrapod/services/scheduler.py`

---

## Run State Machine

```
pending -----> queued -----> planning -----> planned -----> confirmed -----> applying -----> applied
                                |               |                               |
                                v               v                               v
                             errored         discarded                       errored

Any non-terminal state -----> canceled (user action)
```

![Run Detail](images/run-detail.png)

**Terminal states:** `applied`, `errored`, `discarded`, `canceled`

**Key behaviors:**
- `auto_apply_mode = "always"`: planned transitions automatically to confirmed, then applying
- `auto_apply_mode = "never"`: planned waits for user confirmation
- `auto_apply_mode = "create"` / `"create_update"`: the run is held for a human
  unless the plan's shape is within the declared comfort zone, and
  `auto_apply_declined_reason` says why when it is held
- One setting, not two. A boolean `auto_apply` column used to sit beside the
  mode on `workspaces` and `autodiscovery_rules` and was removed in 2.0
  (#2503); `runs.auto_apply` stays, because that is what a particular run
  decided rather than a standing setting. `/api/tfe/v2` still serves an
  `auto-apply` attribute, derived from the mode, for `go-tfe`
- The `workspace.locked` flag is the CLI/manual state lock only (set by the `cloud`/`remote` backend's state lock and the UI padlock) — runs do **not** auto-set it. Per-workspace run serialization is enforced in the dispatcher instead: only one apply-capable run executes per workspace at a time; a manually locked workspace blocks apply-capable runs (plan-only/speculative runs are exempt)
- Queue dispatch uses `SELECT ... FOR UPDATE SKIP LOCKED` (PostgreSQL job queue pattern)
- Plan-only (speculative) runs skip the apply phase entirely
- A plan with no changes goes straight to `applied` without launching an apply, and its status stays `applied` in the API. The run page header and the workspace Runs tab read **No changes** (a neutral chip) for it, and **Applied** for every other applied run, including one whose `has-changes` is still `null`
- **Run options** — runs can carry optional CLI flags: `-target` (resource targeting), `-replace` (force resource replacement), `-refresh-only`, `-refresh=false`, `-allow-empty-apply`. These are stored on the run, passed through the listener to the runner Job as env vars (`TP_TARGET_ADDRS`, `TP_REPLACE_ADDRS`, `TP_REFRESH_ONLY`, `TP_REFRESH`, `TP_ALLOW_EMPTY_APPLY`), and applied as CLI arguments by the entrypoint. Most map onto every engine — Pulumi reads `-target`/`-replace` as URNs and `-refresh-only`/`-refresh=false` as `pulumi refresh` and `--refresh=false` — but `-allow-empty-apply` has no Pulumi equivalent and is refused there rather than stored unread
- **Drift detection** runs are plan-only runs created by the `drift_check` scheduler task. They detect out-of-band infrastructure changes without applying anything. See [Drift Detection](drift-detection.md)
- **Run tasks** can gate transitions at `pre_plan`, `post_plan`, and `pre_apply` boundaries. A mandatory task failure blocks the run; at `post_plan` an admin can override it, while `pre_plan` and `pre_apply` verdicts are final (the escape is to fix the cause and plan again). See [Run Tasks](run-tasks.md)
- **Run triggers** fire when a non-speculative run reaches `applied` — downstream workspaces automatically get new runs queued. See [Run Triggers](run-triggers.md)
- **Notifications** are dispatched asynchronously on state transitions. See [Notifications](notifications.md)

---

## Database Schema

The database schema is managed by Alembic migrations in `alembic/versions/`. Key models (defined in `services/terrapod/db/models.py`):

| Model | Purpose |
|---|---|
| `User` | User accounts (email, provider, hashed password) |
| `Role` | Custom roles with allow/deny labels and three independent permission fields: `workspace_permission` (read/plan/write/admin), `registry_permission` (derived: plan→read), and `pool_permission` (read/write/admin) |
| `RoleAssignment` | Maps (provider, email) to custom roles |
| `PlatformRoleAssignment` | Maps (provider, email) to platform roles (admin, audit) |
| `APIToken` | Long-lived API tokens (SHA-256 hashed) |
| `Workspace` | Workspace config, VCS settings (incl. `vcs_workflow`, `auto_merge`, `auto_merge_strategy`), labels, owner, `state_diverged` flag |
| `StateVersion` | State version metadata (serial, lineage, MD5) |
| `Variable` | Per-workspace variables (sensitive values protected by database encryption-at-rest) |
| `VariableSet` | Org-scoped variable sets with workspace assignments |
| `ConfigurationVersion` | Uploaded configuration tarballs |
| `Run` | Run lifecycle (status, timestamps, VCS metadata, resources) |
| `AgentPool` | Named runner pool with service account, labels (JSONB for RBAC), and owner_email |
| `AgentPoolToken` | Join tokens for listener registration |
| `CertificateAuthorityModel` | CA keypair for listener certificates |
| `VCSConnection` | VCS provider auth config (GitHub App or GitLab token) |
| `RegistryModule` / `RegistryModuleVersion` | Private module registry |
| `RegistryProvider` / `RegistryProviderVersion` / `RegistryProviderPlatform` | Private provider registry |
| `GPGKey` | GPG keys for provider signing |
| `CachedProviderPackage` | Pull-through provider cache entries |
| `CachedBinary` | Pull-through CLI binary cache entries |
| `RunTrigger` | Cross-workspace dependency chains |
| `AuditLog` | Immutable API request log entries. Includes dual-actor fields (`actor_type`, `actor_login`, `actor_id`, `origin`) so PR-comment-driven actions in apply-then-merge mode record the VCS user, plus `actor_email` when that VCS account is linked to a Terrapod user |
| `PRSession` | Per-PR conversation state for apply-then-merge: status-comment id, the last processed comment cursor, current PR state, the commit the PR merged as, and the last auto-merge outcome/reason surfaced on the status comment while the PR is open. There is no review cursor: approval is read as a snapshot at confirm time rather than processed as an event, so there is nothing to advance past |
| `NotificationConfiguration` | Workspace notification configs (webhook/Slack/email) |
| `RunTask` / `TaskStage` / `TaskStageResult` | Run task webhooks and callback tracking |
| `ModuleWorkspaceLink` | Module-to-workspace links for impact analysis |

**Note:** Runner listeners are stored entirely in Redis (not PostgreSQL) with auto-expiring TTL (300s, refreshed by heartbeat). See [Agent Pools and Listeners](#agent-pools-and-listeners) for the Redis key layout.

---

## Observability

The API server, runner listener, and web frontend all expose Prometheus metrics. Metrics are feature-gated via `settings.metrics.enabled` (default: `true`).

### API Server Metrics

Exposed at `GET /metrics` on port 8000 (same FastAPI app). A middleware records request-level metrics for every HTTP request:

| Metric | Type | Labels | Description |
|---|---|---|---|
| `terrapod_http_requests_total` | Counter | method, path_template, status | Total HTTP requests |
| `terrapod_http_request_duration_seconds` | Histogram | method, path_template, status | Request latency |

Path templates use FastAPI route patterns (`/api/tfe/v2/workspaces/{workspace_id}`) to avoid high-cardinality raw paths. The `/metrics` endpoint itself is excluded from instrumentation. Built-in process metrics (CPU, memory, file descriptors, threads) are included automatically by `prometheus-client`.

When `metrics.enabled` is `false`, no middleware is registered and `/metrics` returns 404.

### Listener Metrics

Exposed at `GET /metrics` on port 8081 (same health HTTP server). Uses a separate `CollectorRegistry` to avoid conflicting with the API server's default registry:

| Metric | Type | Description |
|---|---|---|
| `terrapod_listener_active_runs` | Gauge | Runner Jobs occupying the pool's namespace — existing and not yet finished, so Pending and unschedulable Jobs are included |
| `terrapod_listener_identity_ready` | Gauge | 1 if identity established, 0 otherwise |
| `terrapod_listener_heartbeat_age_seconds` | Gauge | Seconds since last successful heartbeat (-1 if never) |

### Web Frontend Metrics

When `metrics.enabled` is `true`, the Next.js frontend starts a separate metrics server on port 9091 via an `instrumentation.ts` hook. Metrics include page request counts and Node.js runtime metrics (GC, event loop, memory) via `prom-client`.

### Prometheus Operator Integration

The Helm chart includes ServiceMonitor (API) and PodMonitor (listener) resources for Prometheus Operator. Both are disabled by default and independently gated:

- **ServiceMonitor** requires `metrics.enabled` AND `metrics.serviceMonitor.enabled`
- **PodMonitor** requires `metrics.enabled` AND `metrics.podMonitor.enabled` AND `listener.enabled`

See [Deployment -- Metrics](deployment.md#metrics) for Helm values.

**Source files:**
- `services/terrapod/api/metrics.py` -- API metrics middleware and endpoint
- `services/terrapod/runner/listener.py` -- listener metrics (CollectorRegistry)
- `helm/terrapod/templates/servicemonitor-api.yaml` -- API ServiceMonitor
- `helm/terrapod/templates/servicemonitor-web.yaml` -- Web ServiceMonitor
- `helm/terrapod/templates/podmonitor-listener.yaml` -- Listener PodMonitor

---

## Configuration

Terrapod uses a layered configuration system:

1. **YAML config** -- mounted at `/etc/terrapod/config.yaml` (from Helm ConfigMap)
2. **Environment variables** -- prefix `TERRAPOD_`, nested with `__` delimiter
3. Environment variables override YAML values

Example: `TERRAPOD_STORAGE__BACKEND=s3` overrides `storage.backend` from YAML.

Runner configuration is separate, loaded from `/etc/terrapod/runners.yaml`.

**Source:** `services/terrapod/config.py`
