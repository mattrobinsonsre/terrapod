# Security properties

What Terrapod persists, what it encrypts, what it logs, what leaves your cluster, and what
it trusts. Written for someone assessing the platform against a questionnaire.

**This page links rather than restates.** Every fact below is maintained in the page that
owns it. That is deliberate: `SECURITY.md` and `docs/encryption-at-rest.md` have both gone
stale on the same facts in the past, because those facts lived in more than one place. A
third copy would rot the same way.

## What is persisted, and where

| | where | covered by |
|---|---|---|
| Workspaces, variables, runs, RBAC, audit | PostgreSQL | [Architecture](architecture.md) |
| State versions, configuration tarballs, plan output, logs | Object storage | [Architecture: storage layout](architecture.md), [Artifact retention](artifact-retention.md) |
| Sessions, short-lived caches, scheduler claims | Redis | [Authentication](authentication.md) |
| Listener identity, signing keys | PostgreSQL, and a Kubernetes Secret for an operator-supplied key | [Runners](runners.md), [Encryption at Rest](encryption-at-rest.md) |

Nothing is persisted outside those three stores and the Kubernetes Secrets the chart
declares.

## What is encrypted

The baseline is your provider's own at-rest encryption, on all three stores — that is the
recommended posture and it is what [Deployment](deployment.md) tells you to enable.

On top of that, fourteen credential columns and, optionally, state objects can be
envelope-encrypted by Terrapod before they reach Postgres or the bucket. It is **off by
default**, and it covers the one thing provider encryption does not: a logical `pg_dump`.
The complete column list, the threat it addresses, the key-management and rotation
procedures, and the recovery path are in
[Encryption at Rest](encryption-at-rest.md).

API tokens are **SHA-256 hashed, not encrypted** — a distinction that matters to a reviewer,
because it means they cannot be recovered from the database at all, only verified. Local
passwords are PBKDF2-HMAC-SHA256. The full primitive inventory, per file, is in
[Post-quantum readiness](post-quantum.md).

## What is logged, and what is redacted

Run logs are streamed and stored, and are **redacted on a documented boundary** — what is
and is not removed, with the reasoning for each, is tabulated in
[Security hardening: run log redaction](security-hardening.md). Variable values registered
as secrets are redacted from logs; the plan JSON retained for drift detection deliberately
is not, because equal placeholders would make drift undetectable.

Every API request is recorded in the audit log. No API route can modify those rows. That
makes the record trustworthy **where the database is well protected**, and it is **not a
replacement for a log indexer configured to handle audit logs** — tamper evidence,
independent retention and estate-wide correlation live there. Terrapod emits the trail on a
dedicated `terrapod.audit` logger so it can be routed to one: see
[Shipping the audit trail](security-hardening.md#shipping-the-audit-trail-to-your-log-indexer)
and [Audit logging](audit-logging.md).

## What leaves your cluster

Terrapod makes a bounded set of outbound calls, each with a stated purpose, and the complete
list is in
[Network isolation](deployment-network-isolation.md) — including which can be disabled, and
which a restricted-network deployment must mirror internally. An air-gapped installation is
a supported topology.

Nothing is sent to the Terrapod project. There is no telemetry, no licence check and no
phone-home.

## Transport

In-cluster confidentiality is your service mesh's responsibility, because the API has no TLS
listener. The per-hop position, what each hop does today, and how to run under a sidecar
mesh — including the Jobs that must be excluded from injection — are in
[Security hardening: in-cluster transport](security-hardening.md#in-cluster-transport-and-running-under-a-service-mesh).

Datastore connections support TLS (`sslmode=verify-full` for PostgreSQL, `rediss://` for
Redis) and you should enable it.

## What Terrapod trusts

- **Your identity provider**, for authentication and MFA. Terrapod implements neither.
  [Authentication](authentication.md).
- **Your VCS**, for code review and change provenance. Terrapod is the orchestrator, not the
  VCS: it enforces that reviewed code is what gets applied, and does not reimplement review.
  [Separation of duties](security-hardening.md#separation-of-duties-who-may-apply).
- **The operator's own configuration**, which is the code a run applies. A run executes what
  your repository contains, with the credentials you have given it.
- **Execution-environment images you supply**, if you supply any — a custom Ansible EE is
  trusted code, on the same footing as a custom runner image.

## Validation and certification

Terrapod makes **no FIPS 140 validation claim**. The primitives and the runtimes they come
from are inventoried in [Post-quantum readiness](post-quantum.md), which is the page to read
when completing a cryptographic-posture questionnaire.

For vulnerability handling, supported versions and how to report a finding, see
[`SECURITY.md`](../SECURITY.md). For the CVE policy and the accepted-risk register, see
[CVE policy](cve-policy.md).
