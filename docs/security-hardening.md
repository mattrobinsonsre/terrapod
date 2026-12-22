# Security Hardening Guide

This guide covers production security hardening for Terrapod deployments. It assumes you have a working Terrapod installation and want to tighten its security posture.

## TLS Configuration

> **Post-quantum key exchange.** Inbound TLS is terminated by your own proxy or Ingress,
> so hybrid key exchange (`X25519MLKEM768`) is enabled there rather than in Terrapod.
> Terrapod's own outbound connections pin no groups or curves, so they already offer
> whatever hybrid group the runtime supports. See
> [Post-quantum readiness](post-quantum.md) for the full inventory.

### Database (PostgreSQL)

Use `sslmode=verify-full` in the database connection URL to enforce TLS with certificate validation:

```yaml
postgresql:
  url: "postgresql+asyncpg://terrapod:password@db.example.com:5432/terrapod?ssl=verify-full"
```

For managed databases (RDS, Cloud SQL, Azure Database), enable SSL enforcement at the provider level and provide the CA certificate bundle.

### Redis

Use `rediss://` (note the double `s`) to enforce TLS on Redis connections:

```yaml
redis:
  url: "rediss://default:password@redis.example.com:6380"
```

For ElastiCache, MemoryDB, or Azure Cache for Redis, enable in-transit **and at-rest** encryption at the provider level. Redis holds live session tokens and short-lived decrypted cache values, so treat it as credential-bearing storage rather than a disposable cache — see [Encryption at Rest](encryption-at-rest.md).

### Ingress

Always terminate TLS at the ingress controller. Provide a valid certificate:

```yaml
ingress:
  enabled: true
  hostname: terrapod.example.com
  tls: true
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
```

### In-cluster transport, and running under a service mesh

Terrapod is Kubernetes-only by design, so **in-cluster confidentiality is the service
mesh's job**. That is not a preference: the API serves plain HTTP and has no TLS listener,
so there is nothing here to terminate mTLS on. Adding one would mean either self-signed
certificates, which enterprises reject, or asking you to supply and rotate certificates for
a hop inside one pod network. A mesh issues workload certificates from a CA you have already
accepted, and rotates them.

Where each hop stands today:

| hop | transport |
|---|---|
| client → ingress | TLS, terminated by your ingress |
| ingress → web | plaintext in-cluster |
| web (BFF) → API | plaintext by default; set `web.apiUrl` to point it elsewhere |
| listener / runner → API | whatever `listener.apiUrl` names; may be `https://` |
| API → PostgreSQL | TLS available — `sslmode=verify-full`, see above |
| API → Redis | TLS available — `rediss://`, see above |

**No hop uses mTLS.** Listeners authenticate with a certificate, but it travels in an HTTP
header with an application-layer proof-of-possession — that authenticates the caller without
conferring confidentiality, so it is not transport mTLS and the listener is not an exception
to the row above.

#### Running under a sidecar mesh

A sidecar keeps running after a pod's main container exits, which stops a Kubernetes **Job**
from ever completing. Terrapod creates Jobs for migrations, for bootstrap, and for every
run, so this matters:

- **The migrations Job is a Helm `pre-install` hook.** If it never completes, Helm blocks on
  the hook until it times out and **the install fails**. Exclude it from injection with
  `migrations.podAnnotations`.
- **The bootstrap Job** is the same shape, less fatally — exclude it with
  `bootstrap.podAnnotations`.
- **Runner Jobs** are created by the listener at run time, not by Helm. Annotate them with
  `runners.podAnnotations`, which reaches the Job's pod template.

```yaml
migrations:
  podAnnotations:
    sidecar.istio.io/inject: "false"
bootstrap:
  podAnnotations:
    sidecar.istio.io/inject: "false"
runners:
  podAnnotations:
    sidecar.istio.io/inject: "false"
```

The three Deployments — api, web and listener — take `podAnnotations` and `podLabels` too,
so you can opt them in or out individually. Service ports are named (`http`, `metrics`), so a
mesh gets its protocol detection without extra configuration.

Istio in **ambient** mode has no sidecar and needs none of the above. Recent Istio with
`holdApplicationUntilProxyStarts`, and Kubernetes 1.29+ native sidecars, also resolve the Job
case — but the exclusions above are the portable answer and cost nothing.

If you enable NetworkPolicies as well, remember they must permit your mesh's control-plane
traffic; see [Network Policies](#network-policies) below.

## Authentication Hardening

### Disable Local Authentication

When an SSO provider (OIDC/SAML) is configured, disable local password authentication to enforce centralized identity management:

```yaml
api:
  config:
    auth:
      local_enabled: false
      sso:
        default_provider: "your-idp"
```

Terrapod has no MFA of its own, deliberately: SSO delegates the second factor to
your identity provider, which is where it belongs and where it is already
enforced. The local password path is the hole in that. PBKDF2-SHA256 with
strength validation is a good implementation of the weaker thing, and an attacker
does not attack the hardware key — they attack the account that does not need
one. Closing this path is what makes the IdP's enforcement the only way in.

Both login routes refuse once it is off, because the local connector is not
registered at startup: `POST /api/v1/auth/local/authorize` and
`POST /api/v1/auth/local/login` each answer
`400 Local authentication is not enabled`. Terrapod also logs a **warning at
startup** whenever local authentication is enabled alongside a configured SSO
provider, so an open single-factor path is visible in the log rather than only in
a values file nobody re-reads.

#### Break-glass: getting back in when SSO is broken

Local accounts exist for the day SSO does not work, so closing that path trades
one outage for another unless you know the way back. **Read this before setting
`local_enabled: false`, not after.**

What has to be in place first:

- **A local account that still exists, with a password you hold.** The
  [production checklist](production-checklist.md) says to change the bootstrap
  admin's password or disable the bootstrap Job. Do the first, or keep a separate
  local account for this purpose — *deleting* the admin removes your way back in.
- **The ability to run `helm upgrade`** against the release. That is the whole
  mechanism, and there is no in-product override by design: a bypass reachable
  over HTTP would be the single-factor path under another name.

To re-open it:

```sh
helm upgrade terrapod <chart> -n <namespace> -f <your-values.yaml> \
  --set api.config.auth.local_enabled=true
```

The API Deployment carries a `checksum/config` annotation over its ConfigMap, so
changing this value rolls the API pods for you. That restart is required rather
than incidental — connectors are registered once at startup, so a running pod
does not pick the change up on its own.

Then sign in locally, repair the identity provider, and close the path again by
setting the value back to `false`. The window in between is a single-factor path
open again, so keep it short; the startup warning above will appear in the log
for as long as it lasts, which is a useful reminder that it is still open.

### API Token Lifetime

Reduce the maximum API token lifetime. The default is 8760 hours (1 year); `0` means no limit. For stricter environments:

```yaml
api:
  config:
    auth:
      api_token_max_ttl_hours: 24  # Tokens expire after 24 hours
```

### Require SSO for Privileged Roles

Force specific roles to authenticate via external SSO (not local passwords):

```yaml
api:
  config:
    auth:
      require_external_sso_for_roles:
        - admin
        - audit
```

### Validate SAML Assertions Strictly

If you use a SAML provider, confirm all five assertion checks are on. They are
per provider, and on the 1.x release lines they default to **off** so that a
patch release could not lock anyone out — which means a deployment carried
forward from 1.x keeps the permissive setting until you say otherwise:

```yaml
api:
  config:
    auth:
      sso:
        saml:
          - name: azure-ad
            metadata_url: "https://login.microsoftonline.com/…/federationmetadata.xml"
            validate_destination: true          # the assertion is addressed to us
            validate_in_response_to: true       # it answers a request we sent
            reject_replayed_assertions: true    # it is used once
            want_assertions_signed: true        # the claims are covered by a signature
            reject_deprecated_algorithm: true   # no SHA-1
```

`validate_destination` is the one to turn on first: without it an assertion the
IDP issued for a different service provider is accepted here, so anyone who can
obtain one for a host they control can replay it at Terrapod and log in as that
user. See [Authentication](authentication.md#assertion-validation) for what each
check refuses and how to read a failure.

### Deprovisioning and offboarding (why there is no SCIM)

Terrapod implements no SCIM and holds no copy of your directory — no user record
for an SSO identity, no stored group membership, no upstream IdP state to
reconcile. Roles are resolved from the claims asserted at sign-in, so
deprovisioning is a property of the idle-login guard rather than of a
provisioning protocol.

The numbers, so a compensating control can be written against them:

| what | how long after the IdP account is disabled | the dial |
|---|---|---|
| `interactive` and `service_bound` tokens | `auth.bound_token_idle_days`, default **7 days** | set it to 1 for a one-day window; `0` disables the guard entirely |
| a live web session | up to the **12-hour** sliding TTL, clamped by `auth.session_absolute_ttl_hours` (default 24) | shorten either |
| `service_detached` tokens | **not covered** — exempt by design | bounded only by `auth.service_token_max_ttl_hours`, default **8760 hours (1 year)** |

For an immediate cut-off rather than a lapse, the offboarding runbook carries a
`revoke-all` step.

**Offboarding an admin needs one manual step.** A `service_detached` token is
admin-only to create and is unbound, so no owner going idle can retire it. That
is deliberate: outliving any individual is what a detached automation credential
is for. When an admin leaves, list the tokens they minted and **rotate** each —
rotating keeps the automation working where revoking would break it, which is why
the [offboarding runbook](runbooks.md#offboarding-a-user--revoking-their-tokens)
says rotate rather than revoke. Every token records `created_by`, and the admin
listing returns it:

```sh
curl -sH "Authorization: Bearer $TOKEN" \
  "https://<terrapod>/api/v1/admin/authentication-tokens?kind=service_detached" \
| jq -r '.data[]
         | select(.attributes["created-by"] == "leaver@example.com")
         | [.id, .attributes.description] | @tsv'
```

`created_by` on the row is the durable record of who minted a token, not the
audit log: a detached token may live a year while `audit.retention_days` defaults
to 90, so the creation event is purged well before the token expires.

## Secrets Management

### Use Kubernetes Secrets

Never put credentials directly in `values.yaml`. Use `existingSecret` references:

```yaml
postgresql:
  existingSecret: "terrapod-db-credentials"
  existingSecretKey: "url"

redis:
  existingSecret: "terrapod-redis-credentials"
  existingSecretKey: "url"
```

The same applies to the listener's join token (`listener.existingSecret`), the
bootstrap admin password (`bootstrap.existingSecret`) and each bootstrapped
pool's join token (`bootstrap.pools[].existingSecret`).

**What the chart does when you supply one in values anyway.** It puts it in a
chart-managed Secret and references that, rather than rendering it into the
manifest — so the database URL, the listener join token and the bootstrap admin
password and pool token never appear in a Deployment or Job spec, where anyone
with `get` on those objects could read them. That is a floor, not a substitute
for `existingSecret`: a value given in `values.yaml` still passes through the
release's own stored values, which `helm get values` returns and which a GitOps
repository, CI log or Terraform state file may hold. Only an `existingSecret`
keeps it out of that path.

### Bootstrap join tokens expire

A bootstrap join token is created with **one use and a 24-hour lifetime** by
default. A listener holding a valid join token can register itself in the pool,
and a listener in the pool claims runs and receives every variable those runs
resolve — so a permanent, unlimited one is a standing credential for reading
every workspace's secrets.

One use is enough for what the token is for. A listener keeps its issued
certificate in a Secret in its own namespace, so restarts, rolling updates and
scale-out all adopt the existing identity and never touch the join token; and
when several replicas start together the one that wins writes the Secret while
the others adopt it.

```yaml
bootstrap:
  poolTokenMaxUses: 1        # 0 = unlimited
  poolTokenTTLSeconds: 86400 # 24h. 0 = never expires
```

Raise the use limit if you want tolerance for one particular race: the first
listener pod consumes the single use, and if it dies between joining and writing
its credentials Secret, nothing else can take over. The API's own default for
tokens created through it is 2, for exactly that reason.

An expired or spent token is **not** re-armed by a later `helm upgrade` — doing
so would be the same permanent credential by another route. Issue a replacement
through the API (`POST /api/v1/agent-pools/{pool_id}/tokens`) if a listener needs
to join after that.

For SSO provider client secrets, create a K8s Secret and reference it:

```bash
kubectl create secret generic terrapod-oidc \
  --from-literal=client_secret=<your-secret>
```

```yaml
api:
  config:
    auth:
      sso:
        oidc:
          - name: "your-idp"
            existingSecret: "terrapod-oidc"
            existingSecretKey: "client_secret"
```

### External Secrets Operator

For production, use [External Secrets Operator](https://external-secrets.io/) to sync secrets from AWS Secrets Manager, Azure Key Vault, or GCP Secret Manager into Kubernetes Secrets automatically.

### Token signing key

One key signs four families of stateless token — runner tokens, run-task
callback tokens, download tickets and Slack link tokens.

**Terrapod generates it and stores it in the database, and there is nothing to
configure.** It is created on first startup, read on every startup, and the
check-then-create is serialized across replicas with a Postgres advisory lock —
the same mechanism, for the same reasons, as the listener certificate authority.
Replicas cannot disagree about a key they all load from one row.

Two earlier mechanisms are gone, and it is worth knowing why if you are
upgrading:

* It was **derived from `sha256(database_url)`** when nothing else was
  configured, which is the wrong material for the job: a database URL is a
  credential for another system, handed to every client of that database, to
  backup and migration jobs, and to a DBA who has no business forging platform
  tokens.
* It was then **generated by the chart**, which put a random value in a rendered
  manifest. That worked under `helm install` and was actively dangerous under a
  renderer — see the note on upgrading below.

#### If you upgraded from before the key was stored

A deployment that arrives with no configured key and has executed runs
**adopts** its previous `sha256(database_url)` value rather than minting a new
one. That is deliberate: a different key invalidates every token already in
flight, and those tokens are what running plans and applies authenticate with.
An apply that succeeds and then cannot upload its state leaves the workspace
flagged as diverged, so this is not a cosmetic failure.

The adopted key is still derivable by anyone holding the database URL, so
**startup warns until you replace it**. Replace it by supplying your own
(below); doing so invalidates tokens minted under the old key, so do it when
nothing is mid-apply. Set `api.config.require_strong_secrets` to make that
warning fatal instead of advisory.

A deployment that has never executed a run has nothing in flight, so it
generates a strong key immediately and warns about nothing.

#### Supplying your own key

Optional. Do it when your own secret management is the system of record for key
material — otherwise Terrapod's own key is strong and needs no attention.

```zsh
kubectl -n terrapod create secret generic terrapod-token-signing \
  --from-literal=token_signing_key="$(openssl rand -hex 32)"
```

```yaml
api:
  tokenSigningKey:
    existingSecret: "terrapod-token-signing"
    existingSecretKey: "token_signing_key"
```

It is injected as `TERRAPOD_TOKEN_SIGNING_KEY` from a Secret, never a ConfigMap.
**A supplied key wins on every startup and Terrapod does not read its stored key
at all**, so rotating your Secret takes effect on the next restart. Terrapod
deliberately does not copy your key into its own table: doing so would make the
first value you ever supplied win for ever and silently ignore every later
change.

Rotating a supplied key has to roll every API pod at once. Environment from a
`secretKeyRef` is captured when a pod starts and never refreshes, so a fleet that
disagrees about the key is not a clean failure — it serves `401` on whatever
share of requests lands on a pod holding the other one, which for a run means
roughly half its API calls fail while the rest succeed. Under `helm
install`/`helm upgrade` the chart handles it: the pod template carries a checksum
over the Secret, so a change rolls the Deployment.

#### Under a GitOps controller

**Nothing special is required any more.** The chart no longer creates a Secret
for this key, so there is nothing for a renderer to re-mint and nothing for a
pruning controller to delete. Terrapod's key lives in the database, which
reconciliation does not touch.

This is the problem that removing the generation solved. A rendered manifest has
to be a pure function of its inputs, and a random value is not. Under `helm
install` a cluster `lookup` for the existing Secret covered that; under `helm
template` — what Argo CD and Flux run — `lookup` returns nothing and
`.Release.IsInstall` is always true, so the generating branch minted a fresh key
on every render: a rotation machine pointed at a running deployment. It was
guarded against that, and the guard was the kind of thing that should not need
to exist.

If you do supply your own key, the Secret is yours to own under a GitOps
controller: create it out of band (an External Secrets Operator `ExternalSecret`
from your cloud secret manager, a sealed secret, or whatever your tooling uses)
and keep it outside anything that prunes. The `checksum/token-signing`
annotation that rolls the Deployment is computed by reading the Secret from the
cluster, which a renderer cannot do, so after changing the key **restart the API
yourself**:

```zsh
kubectl -n terrapod rollout restart deploy/<release>-api
```

If a supplied Secret is pruned, the deployment does not fail cleanly, and it is
worth knowing exactly what it falls back to. Pods already running keep the key in
their environment; any pod started afterwards finds nothing configured, and
because supplying a key means Terrapod never stored one of its own, it has no
strong key to fall back on — so on a deployment that has executed runs it
**adopts `sha256(database_url)`** and warns. Requests then return `401` wherever
they land on the wrong half, and once the last pod holding your key retires the
fleet agrees again, on the weaker derived key. Recreate the Secret and roll the
API.

### OIDC issuer signing key

A different key, a different decision, and only relevant when
[per-workspace cloud identity](cloud-identity.md) is enabled. This one signs the short-lived
RS256 JWT each run presents to your clouds, and **its public half is published** at
`/.well-known/jwks.json` as the trust root those clouds federate to. It is therefore the
highest-consequence secret the feature adds: whoever holds the private half can mint a token
claiming any workspace and any phase, and every federated cloud will accept it.

**By default Terrapod generates and manages its own**, stores it encrypted in the database,
and rotates it through
`POST /api/terrapod/v1/oidc/signing-keys/actions/rotate` — publishing the new key first and
only signing with it after `key_propagation_seconds`, because a cloud cannot verify a token
signed by a key it has not fetched yet. That is the path to prefer unless you have a reason
not to; there is no weak derived fallback here, so leaving it unset costs you nothing.

To supply your own — an RSA private key in PKCS8 PEM form, **4096 bits recommended, 3072 the
minimum, with public exponent 65537**. Terrapod generates 4096 for itself and that is the size
to supply; the floor sits at 3072 because that is NIST's post-2030 recommendation and every
cloud accepts it, so a key at that size is not refused. The floor was 2048 before 2.0 and was
raised there (#2788), so only a key below 3072 needs replacing — see
`docs/upgrading-to-2.0.md`. Anything else is refused by name and **the API does not start**: an Ed25519 or
EC key because workload identity federation does not accept EdDSA at every cloud, and an
undersized or odd-exponent RSA key because it would produce a JWKS every cloud verifies happily
while the weakness stayed invisible. A failed start is deliberate here — the key comes from a
Secret, so no retry can fix it, and the alternative is a pod that reports Ready for ever while
both issuer routes answer 503:

```zsh
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out oidc.pem
kubectl -n terrapod create secret generic terrapod-oidc-signing \
  --from-file=oidc_signing_key=oidc.pem
```

```yaml
api:
  oidcSigningKey:
    existingSecret: "terrapod-oidc-signing"
    existingSecretKey: "oidc_signing_key"
```

Three properties follow from supplying it, and they are the whole trade:

- **It wins on every startup**, so replacing the Secret really replaces the key rather than
  being ignored in favour of a stored one.
- **It is never persisted.** Terrapod does not copy it into the database, which is what makes
  the first property true — and means a backup of the database does not contain it. Back the
  Secret up yourself.
- **The rotate endpoint returns `409`.** The key is yours, so rotation is yours -- but you
  can stage it the same way a generated rotation does, using a second Secret that is
  **published and never signed with**:

  ```yaml
  api:
    oidcSigningKey:
      existingSecret: "terrapod-oidc-signing"        # signs
      nextExistingSecret: "terrapod-oidc-signing-next"  # published only
  ```

  Three steps, in this order, each one a roll of the API:

  1. set `nextExistingSecret` to the incoming key. Both public keys are now in the JWKS,
     and the outgoing key is still the only one signing;
  2. wait for every cloud to refetch -- their own cache schedule, which is why this is a
     step and not an instant;
  3. promote: move the incoming key to `existingSecret` and clear `nextExistingSecret`.

  **Without step 1 there is no staging to be had.** One supplied key means one published
  key, so there is never a moment when both the outgoing and incoming public keys are
  published, and federated runs fail from the cutover until each cloud refetches. If you
  would rather not stage, plan a maintenance window, or pin a trust configuration that
  names the key directly (Azure federated credentials, an AWS IAM provider with an
  explicit thumbprint) so you control when it changes.

  The two must be different keys: a `kid` is a thumbprint of the key material, so the same
  key in both would publish one JWK twice and stage nothing -- refused at startup rather
  than quietly de-duplicated, because you would otherwise discover it at the cutover.

It is injected as `TERRAPOD_AUTH__OIDC_ISSUER__SIGNING_KEY_PEM` from the Secret, never a
ConfigMap. The same GitOps caveats as the token signing key above apply, for the same reasons.

## Network Policies

Terrapod ships with NetworkPolicy templates that restrict pod-to-pod and pod-to-external traffic.
**They are off by default** (`networkPolicies.enabled: false`), so nothing below applies to a
deployment that has not set this. Enable them:

```yaml
networkPolicies:
  enabled: true
```

This creates four NetworkPolicies:

| Policy | Ingress | Egress |
|--------|---------|--------|
| **api** | Web, listener, runner on port 8000 | Postgres (5432), Redis (6379), HTTPS (443), DNS |
| **web** | Ingress controller on port 3000 | API (8000), DNS |
| **listener** | None | API (8000), K8s API (443), DNS |
| **runner** | None | API (8000), HTTPS (443), DNS |

**When enabled**, runners are denied access to Postgres and Redis. Note also what the
runner egress list does not contain: port 80. Cloud instance-metadata services listen
there, so a runner cannot reach one — denied by omission rather than by an explicit
rule, which is worth knowing if you audit these policies expecting to find one.

**Enable these together with a separate runner namespace** — see
[Separate the runner namespace](#separate-the-runner-namespace). The two are the
same control from different directions: the namespace bounds what the listener's
Kubernetes grants reach, the policies bound what runner code can connect to.
Either on its own leaves half of it open.

The API policy's runner peer adapts to where the runners are: a bare
`podSelector` when they share the release namespace, and a `namespaceSelector`
scoped to `listener.runnerNamespace` when they do not. That matters because a
bare `podSelector` matches only pods in the policy's own namespace — a detail
that makes a policy look correct while denying every run.

**Prerequisite:** Your cluster must have a CNI plugin that supports NetworkPolicy (Calico, Cilium, Weave Net, etc.).
On a cluster whose CNI does not enforce NetworkPolicy these objects are accepted and
silently ignored, which is why they are not on by default: a policy that is present
but unenforced reads as a control where there is none. Confirm enforcement before
relying on them.

## Separation of duties: who may apply

Also searched for as four-eyes, maker-checker, or change control.

**Terrapod does not enforce that the person who approves a run differs from the one who
planned it.** Creating an apply-capable run and confirming it require the same capability,
and the run records no approver identity. HCP Terraform does not enforce this either --
"Plan runs" and "Apply runs" are separate grants there, the Write role carries both, and
nothing prevents a user approving a run they queued -- so this is the market position
rather than a gap peculiar to Terrapod.

**The second principal is the pull-request reviewer, and the apply boundary enforces it.**
On a VCS-connected workspace in `agent` mode, confirming a run whose configuration version
was *uploaded* rather than ingested from the repository is refused, naming the reason and
telling the caller to push instead. It checks the **configuration version's** provenance,
not the run's, and that distinction is the useful part: *who triggers* a run and *what code
it applies* are separate questions. Orchestrating an apply from the CLI, the API or a
pipeline is permitted; uploading arbitrary HCL to the same workspace is not. You decide
when, the repository decides what.

Two cases the guard does not reach, stated plainly:

- **`execution_mode: local`** -- the engine runs on the operator's machine and pushes
  state, so there is no server-side apply to gate. Inherent to local execution.
- **A workspace with no VCS connection** -- no repository, so no upstream review to
  require.

### Getting a second decision without a VCS

Two controls already provide one, and both are VCS-agnostic:

- **A `mandatory` `pre_apply` run task.** It fires before a run can enter `confirmed`, on
  both the manual and the auto-apply paths, and it is **unoverridable** -- no capability
  releases it. That makes it a genuine external decider: point it at your change-advisory
  system or ticket workflow and an apply cannot proceed until that system says so. See
  [Run tasks](run-tasks.md).
- **A `mandatory` policy set released only by `run:override`.** `run:override` is an
  **admin**-tier capability while `run:apply` is **write**-tier, and the two are
  independently grantable -- so whoever applies and whoever releases a held run are
  necessarily different people. This is the arrangement [RBAC](rbac.md) already
  contemplates when it notes that a security reviewer often has no push access at all.

An override writes an audit row describing an override. If you use the second pattern as an
approval control rather than a bypass, record that in your own change process, or an auditor
reading the trail sees a control being circumvented rather than satisfied.

### What is on by default

`auto_apply_mode` defaults to `never`, so every plan waits for a human before it applies.
The four post-plan gates -- run tasks, policy sets, security scanning and the AI policy
check -- all hold a run *before* it reaches `planned`, and therefore before auto-apply is
considered, so a mandatory gate holds a run even where auto-apply is on.

## Pod Security Standards

Use Kubernetes Pod Security Standards to enforce security contexts at the namespace level:

```yaml
namespace:
  create: true
  labels:
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
```

Terrapod's default pod and container security contexts are already compatible with the `restricted` profile:
- `runAsNonRoot: true`
- `readOnlyRootFilesystem: true`
- `allowPrivilegeEscalation: false`
- `capabilities.drop: [ALL]`
- `seccompProfile.type: RuntimeDefault`

## Rate Limiting

API rate limiting is enabled by default to protect against brute-force and denial-of-service attacks. The default configuration:

```yaml
api:
  config:
    rate_limit:
      enabled: true
      requests_per_minute: 100
      auth_requests_per_minute: 10
```

Auth endpoints (`/api/v1/auth/*`, `/oauth/*`) have a separate, lower limit to protect against credential stuffing. Health, readiness, and metrics endpoints are exempt.

Rate limiting uses Redis for distributed counting across replicas and fails open if Redis is unavailable.

## Audit Logging

### Retention

Configure audit log retention based on your compliance requirements:

```yaml
api:
  config:
    audit:
      retention_days: 365  # 1 year for SOC2/ISO27001
```

### Shipping the audit trail to your log indexer

**Terrapod's own audit layer is valid for the case where the database is well protected. It
is not a replacement for a full-fledged log indexer configured to handle audit logs.** What
it gives you is that nothing reaches those rows through Terrapod: the API has no write
surface, only reads. What it does not give you is tamper evidence, independent retention,
WORM, or correlation with the rest of your estate. Those live in the indexer, where you have
already assured them.

So for anything beyond a well-controlled database, **ship the trail out**. Every audited
request is emitted as a structured log line on a dedicated logger, so it is separable from
application logs without pattern-matching message text:

| | |
|---|---|
| logger | `terrapod.audit` |
| event | `audit_event` |
| fields | actor email, actor IP, action (HTTP method), resource type, resource id, status code, request id, duration |

Route on the logger name. In Grafana Alloy, Fluent Bit, Datadog's agent or Vector that is a
filter on the logger field followed by a separate sink — your own index, your own retention,
your own immutability. It is emitted **even when the database write fails**, which is
precisely when the independent copy matters.

**Best practice for an environment that has to satisfy a reviewer:**

- send it to a **WORM or Object-Lock** destination, so the retention is enforced by storage
  rather than by policy;
- retain to **your** compliance horizon, not Terrapod's — see
  [Retention](audit-logging.md#retention), and note that the local copy is purged;
- treat **the sink** as the system of record. Terrapod's table is the queryable convenience
  copy behind the API and the UI.

Two things to know before you route it. The fields carry **actor email and actor IP**, which
are personal data, and a log index is a wider blast radius than an admin-only API — if you
have a GDPR obligation, decide that before you enable the route, not after. And a log line
is **not guaranteed delivery**: a pod killed mid-write or an agent that is down loses the
event from the pipeline while it survives in Postgres. The two are complementary, not
alternatives.

The read API remains available for ad-hoc queries and for the UI
(`GET /api/v1/admin/audit-log`), but it is a paginated read capped at 100 rows a page — it
is not an export mechanism, and a poller that misses a window loses those events permanently
once the purge has run.

## Database Hardening

- **Encryption at rest**: Enable at the provider level (RDS encryption, Cloud SQL encryption, Azure Database encryption)
- **Network isolation**: Place the database in a private subnet with no public access
- **Credential rotation**: Use IAM database authentication (RDS) or workload identity (Cloud SQL, Azure) instead of static passwords
- **Connection pooling**: Use PgBouncer or a managed connection pool to limit concurrent connections and prevent connection exhaustion

## Runner Isolation

Runner Jobs execute untrusted Terraform/Tofu code. Harden them:

### Separate the runner namespace

**Run runner Jobs in a namespace of their own, and turn NetworkPolicies on. This
is the single most valuable change on this page, and neither is the default.**

```yaml
listener:
  runnerNamespace: terrapod-runners   # anything other than the release namespace

namespace:
  createRunner: true                  # let the chart create it
  runnerLabels:                       # untrusted code runs here
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted

networkPolicies:
  enabled: true
  web:
    ingressFrom:                      # required when policies are on
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: ingress-nginx
```

`listener.runnerNamespace` defaults to the release namespace, so out of the box
runner Jobs run beside the API, the listener and the web pod. Where a workload
runs is your decision and the chart does not move it for you — a default that
relocated runner Jobs out from under an existing deployment's quotas, policies
and node selectors would be a surprise on upgrade. So this is a recommendation
rather than a default, and what follows is what the default costs.

**What you are exposed to while they share a namespace.** Two things, neither
bounded by anything else in the chart:

- **The listener can read every Secret in the namespace.** It holds
  `jobs: create` and `secrets: create` there, which is what it needs to launch
  runs. A compromised listener can use `jobs: create` to start a Job that mounts
  any Secret in the namespace and print it to the pod's own logs — the token
  signing key, the database URL, the OIDC, Slack, Vault and webhook secrets, and
  every per-run variables Secret. Separating the namespace leaves the same grant
  in place but points it at a namespace that holds only per-run Secrets; the
  listener's access to its *own* namespace is already narrowed by
  `resourceNames` to just its credentials Secret.
- **With NetworkPolicies off, runner code can reach the datastores directly.**
  Nothing stops a plan from opening a connection to Postgres (5432), Redis
  (6379), or the API (8000) without going through the BFF. Turning policies on
  denies all three; the runner policy permits only the API on 8000, HTTPS on
  443, and DNS.

Taken together: with both left at their defaults, treat "can queue a plan" as
close to "can read the control plane's Secrets".

**What the chart does for you once you choose it.** Every namespaced object the
separated topology needs is already rendered into the runner namespace — the
listener's `Role` and `RoleBinding` for Jobs, Pods, pod logs and Secrets, the
runner `ServiceAccount` (including its cloud workload-identity annotations), and
the runner `NetworkPolicy`. Two things are *about* the boundary and are handled
for you:

- The in-cluster API URL the runner receives is a FQDN
  (`<release>-api.<release-namespace>.svc.cluster.local:8000`), not a bare
  Service name, which would resolve only from the release namespace.
- The API's NetworkPolicy admits runners with a `namespaceSelector` scoped to the
  runner namespace. A bare `podSelector` matches only pods in the policy's own
  namespace, so without it the policy would deny every run's API call.

**What you must do yourself.** If `namespace.createRunner` is left false —
because your RBAC does not allow cluster-scoped writes, or you manage namespaces
outside Helm — create the namespace before installing, with the PSS labels above:

```sh
kubectl create namespace terrapod-runners
kubectl label namespace terrapod-runners \
  pod-security.kubernetes.io/enforce=restricted \
  pod-security.kubernetes.io/audit=restricted \
  pod-security.kubernetes.io/warn=restricted
```

Otherwise `helm install` fails on the first object the chart places there, with
a message about a missing namespace rather than about the setting that asked for
it. A `ResourceQuota` on that namespace is also worth setting — see
[Deployment: sizing runner concurrency](deployment.md#sizing-runner-concurrency-on-a-fixed-resource-cluster).

Note that a chart-created namespace is **deleted by `helm uninstall`**, taking
any in-flight runner Job with it.

**Cross-cluster is stronger still.** A listener can run in a different cluster
entirely — the join flow is identical and the SSE connection is outbound — in
which case runner Jobs never share an API server with the control plane. See
[Architecture: agent pools](architecture.md).

### Other runner hardening


- **Short-lived runner tokens**: Each runner Job receives an HMAC-signed token scoped to its specific `run_id`, to that Job's **phase**, and to the time its run is **live** — with a configurable TTL (default 1h, max 2h) as the outer bound. The token is stored in a K8s Secret with `ownerReference` to the Job — automatically garbage-collected when the Job is cleaned up. The raw token never appears in the Job spec (injected via `secretKeyRef`)
- **Principle of least privilege**: Runner tokens carry only the `everyone` role. They can access binary cache downloads, provider mirror, and artifact endpoints for their own run — nothing else. Admin, write, and CRUD endpoints are inaccessible. Since 2.0 (GHSA-xmrf-hxq9-m59m) a plan-phase token also cannot reach the apply-phase endpoints (write state, post an apply result, upload an apply log) or vice versa, and the run's tokens stop working when it reaches a terminal state rather than at the end of their TTL — with one narrow exception, because the runner writes its phase log and resource profile at exit, after the result that makes the run terminal: for two minutes afterwards a token still scoped to that run and phase may write to those four routes and nothing else. Reads are refused, every other route is refused, and a run whose end time is not recorded gets no window at all. See [Runners → Per-phase auth Secret](runners.md#per-phase-auth-secret)
- **Authenticated API access**: All runner-facing endpoints (binary cache, provider mirror, artifact upload/download) require authentication. There are no unauthenticated endpoints that serve cached binaries or provider packages
- **Read-only root filesystem**: Enabled by default. Writable directories (`/workspace`, `/tmp`) use emptyDir volumes
- **No service account token**: `automountServiceAccountToken: false` by default (unless CSP identity is needed)
- **Non-root execution**: Runs as UID 1000
- **Dropped capabilities**: All Linux capabilities dropped
- **Seccomp profile**: RuntimeDefault
- **Resource limits**: CPU and memory limits prevent noisy-neighbor issues
- **Network isolation**: NetworkPolicies deny access to Postgres and Redis

### Dynamic inventory stays off unless you mean it

Two per-workspace settings, **both off by default**, let a repository's own
inventory sources be resolved by ansible on the runner:

| setting | what it permits |
|---|---|
| `dynamic-inventory-enabled` | a declared inventory **plugin configuration** — a YAML file with a top-level `plugin:` key |
| `inventory-scripts-enabled` | an **executable** inventory source |

**Neither ever runs in the API.** That is not a default but a property of the
process: the API forces `ANSIBLE_INVENTORY_ENABLED=yaml,ini` in the environment,
which beats the repository's own `ansible.cfg`, and the collections a cloud
plugin lives in are not installed there at all.

What a switch permits is execution **in a runner Job**, and the reason that is a
different question is the environment each one holds. The API pod's holds the
database URL, the token signing key and the key-encryption key; a runner Job's
holds none of them, carries an identity scoped to one run and one phase, and
already executes the operator's own playbook — which is strictly more powerful
than the inventory plugin it is being trusted with. So turning a switch on does
not widen what somebody who can write to the repository could already do.

Two things to weigh before you do:

- **`inventory-scripts-enabled` permits an arbitrary executable** from the
  repository to run inside the Job, with that Job's cloud identity, before the
  playbook does. `dynamic-inventory-enabled` is narrower: a plugin
  configuration names a collection and can be read before it runs. They are
  separate settings for exactly that reason — allow the one you need.
- **The API's own view of the inventory becomes partial**, per source, and a
  derived configure stops being narrowed to the hosts that changed. Both are
  deliberate and visible rather than silent: see
  [Resolving them on the runner instead](ansible-inventory.md#resolving-them-on-the-runner-instead).

Prefer declaring the hosts. A `data` source, `for_each` and
`terrapod_inventory_host` rows give the same discovery, versioned in git,
reviewed in a pull request and visible in a plan before it takes effect — and
with neither switch on.

### Plans on pull requests from forks

The isolation above bounds what a run can reach; it does not decide **whose**
code gets to run. A speculative plan executes the configuration on a pull
request branch with the workspace's own credentials — `env`-category
variables, sensitive values, OpenBao/Vault-resolved values, minted git
credentials and the Job's cloud workload identity.

For a pull request raised inside the repository that is the intended
behaviour: its author already has write access and can get code applied by
merging. A **fork** author has neither, so the speculative plan is the only
path by which their code reaches those credentials. Terrapod therefore does
not plan fork pull requests unless the workspace opts in:

```json
{ "data": { "type": "workspaces",
            "attributes": { "allow-fork-pr-plans": false } } }
```

`false` is the default from this release, so a new workspace is closed without
anyone doing anything. What a hardened deployment still has to check is the
workspaces that already exist: a **1.8 deployment defaulted it true**, and the
upgrade does not rewrite stored rows, so every workspace created before the
upgrade keeps whatever it had. Audit rather than assume:

```sql
SELECT name FROM workspaces WHERE allow_fork_pr_plans = true;
```

**To close them in one call** rather than one at a time — which is what the
migration note points here for:

```sh
curl -X POST "$TERRAPOD_URL/api/terrapod/v1/workspaces/actions/bulk-update" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"filter":{"all":true},
       "update":{"allow-fork-pr-plans":false},
       "dry_run":true}'
```

Note the shape: `filter`, `update` and `dry_run` sit at the **top level of the
body**, not inside a `data`/`attributes` envelope, and `dry_run` is spelled with
an underscore while the keys inside `update` are the kebab-case workspace
attribute names. This endpoint is admin-only.

`dry_run` defaults to true and reports what would change without changing it —
the identical code path, rolled back — so the preview is exactly what an apply
would do; send `"dry_run":false` to apply. The whole update is a single
transaction, all or nothing, and it never queues a run: the change lands on each
workspace's next normal run. `{"all":true}` has to be asked for explicitly; an
empty `filter` is a 422 rather than an implicit match-all. Narrow `filter` if you
want to keep a specific workspace open rather than re-opening it afterwards.

Every workspace in the audit result accepts code from people outside the
repository's write boundary. Keep the list to workspaces that hold nothing
worth taking — a public module repository taking community contributions is
the case it exists for — and check the autodiscovery rules too, since a rule
that sets it hands it to every workspace it creates from now on. See
[vcs-integration.md → Pull requests from
forks](vcs-integration.md#pull-requests-from-forks).

### Give the plan phase a narrower identity than the apply

The gate above decides *whose* code runs. This is about what that code can reach
once it does.

A speculative plan is not a dry run. It executes the configuration on the pull
request branch — `init` fetches its module sources and provider binaries, and the
plan evaluates its `data` sources and refreshes state — with the Job's own
credentials. If the identity a plan runs under can **write** to your cloud, then
an unreviewed pull request is a path to changing or destroying infrastructure,
and no amount of reviewing the plan output afterwards helps, because the code ran
first.

Terrapod runs `plan`, `apply` and `configure` as separate Kubernetes Jobs, so
each phase can hold a different identity. Independent controls get you there and
they compose — none is a prerequisite for another — splitting either the Job's
own cloud identity or the values it receives:

| Control | What it separates | Needs the OIDC issuer? |
|---|---|---|
| [`runners.applyServiceAccount`](runners.md#separate-serviceaccounts-per-phase) | the Job's **Kubernetes ServiceAccount**, and therefore its IRSA / Workload Identity cloud role | no |
| [the `phase` claim](cloud-identity.md#the-phase-claim-and-why-write-permissions-belong-behind-it) | the **role a federated token may assume**, decided by your cloud's trust policy | yes |
| [apply-only variables](cloud-identity.md#apply-only-variables) | which **variable values** each phase receives | no |
| [`runners.configureServiceAccount`](runners.md#separate-serviceaccounts-per-phase) | the **configure** Job's ServiceAccount, and therefore its cloud role. Unset, a configure takes the *plan's* account, never the apply's | no |
| [configure-only variables](cloud-identity.md#configure-only-variables) | values a **configure alone** receives — the fleet's own credential, withheld from an apply as well as from a plan | no |

**The recommended posture**, for a deployment where pull requests drive plans:

1. Annotate `runners.serviceAccount` onto a cloud role with **read** and no
   write, and `runners.applyServiceAccount` onto the role that can write. Both
   accounts are ordinary ServiceAccounts, so this is two IAM roles and two
   annotations — see [Cloud Credentials → Apply-phase
   ServiceAccount](cloud-credentials.md#apply-phase-serviceaccount).
2. Mark any credential **only an apply needs** — a deploy token, a write-capable
   API key — as `apply-only`, so it is not in a plan's environment at all. Where
   the same key needs a weaker value for plans, declare it twice: once ordinary
   with the read-only value, once `apply-only` with the write one. Note an
   apply-only value is also delivered to a **configure**, which is a write with
   apply-equivalent blast radius; a credential that should reach *only* a
   configure — an SSH key to the fleet, a become password — is
   [`configure-only`](cloud-identity.md#configure-only-variables) instead, which
   withholds it from the apply too.
3. If the issuer is enabled, condition write permissions on `phase: apply` in the
   cloud's trust policy as well. It is the same separation enforced in a second
   place, by the cloud rather than by Kubernetes.
4. Keep [`allow-fork-pr-plans`](vcs-integration.md#pull-requests-from-forks) off
   except where the repository is meant to take outside contributions. None of
   the above is a substitute for it: a narrower identity bounds what the code can
   do, and that gate decides whether it runs.

#### What this does not buy you

Being precise here matters, because an operator who believes a plan is harmless
stops auditing it.

- **A plan still runs arbitrary code.** The isolation at the top of this section
  — read-only root filesystem, dropped capabilities, no Postgres/Redis reach, a
  run-scoped token — is what bounds it. A narrower cloud role adds to that; it
  does not sandbox the code.
- **A plan still needs read, and read is not nothing.** A plan role wide enough
  to refresh every resource in state can enumerate your infrastructure. Treat
  "the plan role" as a role that can read production, and scope it to the
  services the configuration actually touches rather than reaching for a
  blanket read-only policy and stopping there.
- **A plan still receives every variable not marked `apply-only`** — `env`
  values, sensitive values, OpenBao/Vault-resolved values, and minted git
  credentials, because `init` and `plan` need them. The flag is opt-in per
  variable; nothing is withheld until you mark it.
- **Terrapod does not verify that the plan role is read-only, and cannot.** The
  cloud role is yours; Terrapod only decides which ServiceAccount the Job runs
  as. Two accounts annotated onto two roles that can both write is a valid
  configuration that buys nothing, and nothing in Terrapod will warn you. Audit
  the roles themselves.
- **There is no approval step before a speculative plan.** A plan is dispatched
  when the pull request is pushed. This control narrows what that run can do; it
  does not add a human gate in front of it.

### Scope every VCS connection to an owner and a repository set

A VCS connection holds a GitHub App installation or a GitLab access token and
reaches **every repository that credential can reach**. Its id is returned to
anyone with `read` on a workspace using it, so the id is not a secret. Naming one
is therefore a grant, and Terrapod authorizes it: a caller must be a platform
admin, the connection's `owner-email`, reached by a role matching its `labels`, or
already own a workspace on it. Anything else is a **403**. (GHSA-v8g7-pqrj-8mcm)

That gate is on by default and needs no configuration. What a hardened deployment
should go on to do is the **two things it cannot decide for you**:

**1. Give each connection an owner or labels.** Without either, the only non-admin
claim left is "already owns a workspace on it", which means an admin has to create
each team's first workspace. Delegate instead:

```zsh
curl -X PATCH "$TERRAPOD/api/terrapod/v1/vcs-connections/vcs-<id>" \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{"data": {"type": "vcs-connections", "attributes": {
        "owner-email": "platform-lead@example.com",
        "labels": {"team": "platform"}}}}'
```

> **An `access` key is ignored on a connection** — deliberately, and unlike every
> other labelled resource. Honouring `access: everyone` would make the connection,
> and every repository its credential can reach, nameable by every authenticated
> user. So it is stripped before the labels are evaluated: harmless, but it will
> not delegate anything either. Use a role's `allow-labels` against the
> connection's other labels, or set `owner-email`.

**2. Narrow `allowed-repositories`.** This is **empty by default, and empty means
any repository the credential can reach**, so an upgrade changes nothing until you
set it. It is the control that stops an *entitled* caller pointing an entitled
connection at an unrelated repository in the same organization:

```zsh
curl -X PATCH "$TERRAPOD/api/terrapod/v1/vcs-connections/vcs-<id>" \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{"data": {"type": "vcs-connections", "attributes": {
        "allowed-repositories": ["platform-team/*"]}}}'
```

Audit which connections are still wide open, and who may name each:

```sql
SELECT name,
       provider,
       owner_email,
       labels,
       allowed_repositories
FROM   vcs_connections
WHERE  status = 'active'
ORDER  BY (allowed_repositories = '[]'::jsonb) DESC, name;
```

Rows at the top accept any repository the credential can reach. A row with an
empty `owner_email` **and** empty `labels` is one only an admin (or an existing
workspace owner) can build on.

**The allowlist is enforced at the clone, so there is no path that escapes it.**
It is checked at every path that *accepts* a repository URL — workspace create and
update, the refs endpoint, the config fetch, registry-module create, update and
VCS-update, and every minted git credential — and again inside the two functions
that actually use the credential, so a URL stored before a narrowing stops being
cloned rather than carrying on.

That second layer is not belt and braces. Checking only the accepting paths left
two holes. A URL set while a connection was wide kept being cloned afterwards, on
every path. And the VCS poller clones to detect a change *before* anything a run
would check, so a narrowed connection's credential had already read the
out-of-scope repository by the time the config fetch refused the run — which is the
thing the allowlist exists to prevent. Drift detection reached the archive cache the
same way. Earlier releases described the residual gap as the registry pollers'
clones alone; it was wider than that, and it is now closed.

Two consequences worth planning for. A narrowing takes effect on the **next clone**,
not at the moment you save it, so an in-flight run finishes against the old scope. And
because the refusal happens where the credential is used, it surfaces in a poll cycle
or a drift check — somewhere with no caller to receive a 403 — as a logged refusal
rather than an HTTP error. `docs/runbooks.md` has the symptoms.

**Scope the credential itself as well** for a bound that does not depend on Terrapod
at all: install the GitHub App on only the repositories it needs, or use a project- or
group-scoped GitLab token rather than one covering the whole instance. The allowlist is
then defence in depth over an already-narrow credential, which is where it is worth
the most.

Before narrowing a connection, list the
workspaces that would fall outside the new patterns — they keep their
configuration and start failing their next run:

```sql
SELECT w.name, w.vcs_repo_url
FROM   workspaces w
JOIN   vcs_connections c ON c.id = w.vcs_connection_id
WHERE  c.name = '<connection-name>'
ORDER  BY w.vcs_repo_url;
```

Refusals are visible in the audit log. It has no `status-code` filter, so select
on it client-side:

```zsh
curl -sH "Authorization: Bearer $TERRAPOD_TOKEN" \
  "$TERRAPOD/api/terrapod/v1/admin/audit-log?filter[resource-type]=workspaces&page[size]=100" \
  | jq '[.data[] | select(.attributes["status-code"] == 403)]'
```

Run-time refusals (a `git_http_auth` credential naming a connection the workspace
may not use) fail the run with the reason rather than running without the
credential, so they surface on the run itself, not as a 403.

Full semantics, including every point the allowlist is enforced at, are in
[vcs-integration.md → Naming a VCS
connection](vcs-integration.md#naming-a-vcs-connection-is-authorized).

### Do not treat workspace labels as a variable-set trust boundary

A variable set with an **assignment rule** selects workspaces by labels, name,
execution mode, agent pool, engine version, VCS connection and similar — and all
of those are settable by whoever has `admin` on the workspace. Workspace creation
is open and the creator becomes owner, so a rule describes a fleet; it is **not**
an authorization check, and a variable set has no per-set permissions for one to
appeal to. (GHSA-49q6-pm68-3xgw)

Terrapod enforces the one invariant available without an entitlement to consult:
a caller who is **not** a platform admin may not make a workspace **match** a
rule-assigned variable set it does not already match. Shrinking is allowed, as is
any edit to a workspace that already matches, and global or explicitly-assigned
sets never count. It is a **403** on workspace create and workspace `PATCH`.

The same holds for `exclude`: an exclusion on a label the workspace's owner can edit
lets that owner opt out of the set, which is allowed because shrinking is. Do not
use `exclude` to withhold a set from a workspace as a control. Opting back **in**
(removing the label an exclusion selects on) is growth and is refused only for sets
holding a secret, like any other join; a set of plain configuration rejoins freely.
So the opt-out matters for **priority** sets, whose variables override the
workspace's own, and for any set that carries policy-like values rather than secrets.

This is a **behaviour change**: a non-admin who previously created workspaces that
joined a rule-scoped set now needs an admin to make the change, or an explicit
assignment. Expect it on first upgrade from self-service workflows and from a
non-admin running the OpenTofu/Terraform provider — see
[the runbook](runbooks.md#a-workspace-write-is-refused-with-a-403-about-a-variable-set).

For a hardened deployment the gate is a backstop, not the design. Audit the rules
whose sets carry credentials:

```sql
SELECT vs.name,
       vs.assignment_rule,
       count(vsv.id) FILTER (WHERE vsv.sensitive)       AS sensitive_vars,
       count(vsv.id) FILTER (WHERE vsv.value_source = 'vault') AS vault_vars
FROM   variable_sets vs
LEFT   JOIN variable_set_variables vsv ON vsv.variable_set_id = vs.id
WHERE  vs.assignment_rule IS NOT NULL
GROUP  BY vs.id, vs.name, vs.assignment_rule
HAVING count(vsv.id) FILTER (WHERE vsv.sensitive OR vsv.value_source = 'vault') > 0
ORDER  BY vs.name;
```

Any set in that result delivers a secret to **every workspace that can be made to
match**, which is a larger set than the one matching today. Assign those
explicitly, or move the value into the owning workspaces' own variables. Ask a set
who it currently reaches with
`GET /api/terrapod/v1/varsets/{id}/relationships/workspaces`, which reports
`explicit`, `global` or `rule` per workspace.

Refused workspace writes appear in the audit log the same way as above, on
`filter[resource-type]=workspaces` with `status-code` 403; the API server also
logs each one as `refused a workspace change that would pull in a rule-assigned
variable set`, with the actor and the variable-set names.

### Runner Token TTL

Tune token lifetimes based on your typical run duration:

```yaml
runners:
  tokenTTLSeconds: 3600       # Fallback for a listener that doesn't size its own
  maxTokenTTLSeconds: 14400   # Ceiling — a longer request is CLAMPED to this
```

A listener asks for the lifetime its Job needs, so the ceiling is the setting that matters: **it has to clear the longest Job the deployment permits** (`runners.configureTimeoutMinutes`, 180 by default). Capped shorter, a Job that runs past the cap finishes with an expired token and loses its log, its per-host events and its resource profile — every one of those uploads is best-effort, so the loss is quiet. The API warns at startup when the pair is inconsistent.

Reducing `tokenTTLSeconds` no longer shortens a run's credential window on its own, because the listener sizes from the Job; lower `maxTokenTTLSeconds` to narrow it, and `configureTimeoutMinutes` with it.

For additional isolation, use:

```yaml
runners:
  nodeSelector:
    node-role.kubernetes.io/runner: "true"
  tolerations:
    - key: "runner"
      operator: "Exists"
      effect: "NoSchedule"
```

This schedules runner Jobs on dedicated nodes, isolating them from the control plane.

### Debug logging, and what the redactor can and cannot cover

`TF_LOG` is **not** a reserved variable name, deliberately: HCP Terraform and
Terraform Enterprise document setting `TF_LOG=TRACE` as a workspace variable as the
supported way to debug a run, and refusing it would break a migrating user
following HashiCorp's own runbook to enforce a policy the incumbent does not have.

**The engine is not what leaks.** Measured against OpenTofu, a variable marked
`sensitive` appears nowhere in its output at `DEBUG` or at `TRACE`, and neither does
an environment variable's value or even its name. What exposes a secret is a
**provider** logging its own traffic: `terraform-provider-aws` logs request bodies
with only narrow redaction, so a secret passed into an AWS API call lands in the
log. `azurerm`, `google` and `vault` do not (vault will with
`TERRAFORM_VAULT_LOG_BODY`).

That matters because the run log is readable with **`run:read`**, while **`var:read`**
masks a sensitive value — so an unredacted leak would be visible one capability
further out than the value itself.

**What Terrapod redacts from a run log.** Exact values, never a shape, so a plan
that legitimately contains a JWT or a key-shaped string is never mangled:

| | covered |
|---|---|
| a cloud identity token Terrapod minted | yes |
| a workspace variable marked `sensitive` (`terraform`/`native` or `env`) | yes |
| a leaf of a sensitive **structured** variable, 8 characters or longer | yes |
| an Ansible vault password, SSH key material, machine credential | yes |
| a value a data source reads from a secrets manager | **no** |
| a value generated during the run | **no** |
| a secret shorter than 4 characters | **no** |

The last three are not oversights — they are the boundary of the mechanism. Only a
literal Terrapod delivered can be matched, because matching anything else means
guessing at shapes, which blanks out legitimate output. A short leaf of a structured
variable is skipped for the same reason: the operator marked the *object* sensitive,
not every string in it, so registering a 5-character leaf would strip a word like a
username from every line of the log.

**So debug logging is still a deliberate choice, not a safe default.** Redaction
narrows the exposure to secrets Terrapod never saw; it does not remove it. Two
further switches sit outside it entirely: `TF_LOG_SDK_PROTO_DATA_DIR` writes whole
RPC payloads to disk rather than to the log stream the redactor filters, and a
provider's own schema decides whether Terraform treats a field as sensitive at all
(`google`'s `identity_token` and `vault`'s `auth_login_jwt.jwt` are not marked).

If a workspace needs debug output routinely, treat its run logs as credential
material: restrict `run:read` on it, and prefer a cloud identity (which Terrapod
mints per run and can therefore always redact) over a static key in a variable.

## Object Storage

- **Encryption at rest**: Enable SSE-S3/SSE-KMS (AWS), Azure Storage encryption, or GCS default encryption
- **Access logging**: Enable S3 access logging, Azure Storage analytics, or GCS audit logging
- **Bucket policy**: Restrict access to the Terrapod service account only
- **Versioning**: Enable object versioning for state file recovery

## Backup Strategy

- **PostgreSQL**: Daily automated backups with point-in-time recovery (PITR). Managed databases (RDS, Cloud SQL) handle this automatically
- **Object storage**: Enable versioning. Cross-region replication for disaster recovery
- **Redis**: Ephemeral by design (sessions, cache). No backup needed — data is reconstructed on restart
- **Secrets**: Back up Kubernetes Secrets to your secrets manager. They are the most critical non-reconstructable data
