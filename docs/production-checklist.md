# Production Readiness Checklist

A step-by-step checklist for preparing a Terrapod instance for production use. Each item links to the relevant guide for detailed instructions.

> **This checklist assumes a working Terrapod installation.** If you haven't deployed yet, start with the [Deployment Guide](deployment.md).

---

## Infrastructure

- [ ] **PostgreSQL is externally managed** -- RDS, Cloud SQL, Azure Database, or equivalent with automated backups and point-in-time recovery (PITR). Do not run PostgreSQL inside the Kubernetes cluster for production workloads. See [Deployment: Database](deployment.md#database).
- [ ] **Redis is externally managed** -- ElastiCache, MemoryDB, Azure Cache, or equivalent. Redis holds ephemeral data (sessions, scheduler state, listener heartbeats) so durability is not required, but availability is. See [Deployment: Redis](deployment.md#redis).
- [ ] **Object storage is configured** -- S3, Azure Blob, or GCS with encryption at rest enabled. Filesystem storage (PVC) is acceptable for single-replica deployments but does not support multi-replica or cross-AZ redundancy. See [Deployment: Storage Backends](deployment.md#storage-backend-setup).
- [ ] **API pod ephemeral storage is provisioned** -- `api.ephemeralStorage.enabled: true` (default) gives each api pod replica its own PVC for streaming VCS tarballs. The configured `storageClass` MUST have `Delete` reclaim policy, otherwise PVs accumulate as orphans on every pod restart. See [Deployment: VCS archive streaming and ephemeral storage](deployment.md#vcs-archive-streaming-and-ephemeral-storage-required-for-monorepo-workspaces).
  - **AWS EKS**: use `xfs` or `gp3` (NOT `xfs-retain` / `gp3-retain`).
  - **k3s (single-node)**: built-in `local-path` works out of the box.
  - **k3s (multi-node)**: install a CSI provisioner (`longhorn`, `openebs-hostpath`) and set the storage class explicitly.
- [ ] **TLS is enforced end-to-end** -- Ingress terminates TLS with a valid certificate, database uses `sslmode=verify-full`, Redis uses `rediss://`. See [Security Hardening: TLS](security-hardening.md#tls-configuration).
- [ ] **DNS record points to the ingress** -- The public hostname resolves to the ingress load balancer.

---

## Authentication & Access Control

- [ ] **SSO provider is configured** -- At least one OIDC or SAML provider for production identity management. See [Authentication](authentication.md).
- [ ] **Local auth is disabled** (if SSO is the sole provider) -- Set `auth.local_enabled: false` to prevent password-based login. See [Security Hardening: Authentication](security-hardening.md#authentication-hardening).
- [ ] **API token TTL is appropriate** -- Review `auth.api_token_max_ttl_hours` (default: 8760 = 1 year). Shorter TTLs reduce blast radius of leaked tokens. See [Security Hardening: Authentication](security-hardening.md#authentication-hardening).
- [ ] **RBAC roles are defined** -- Custom roles with label-based allow/deny rules for workspace access. Review the built-in roles (`admin`, `audit`, `everyone`) and create project-specific roles. See [RBAC](rbac.md).
- [ ] **No role sets `allow-all` unintentionally** — it grants on every resource on every axis, including ones created later. Verify each role's real reach with `GET /api/v1/roles/{name}/preview`, which reports it across all axes and names the rule responsible for each match.
- [ ] **Admin accounts are minimised** -- Only operators who need full platform access should hold the `admin` role. Use `audit` for read-only compliance access.

---

## Secrets Management

- [ ] **No secrets in `values.yaml`** -- Database URLs, Redis URLs, SSO client secrets, and bootstrap passwords are all referenced via `existingSecret` / `secretKeyRef`. See [Security Hardening: Secrets](security-hardening.md#secrets-management).
- [ ] **External Secrets Operator** (recommended) -- Sync secrets from AWS Secrets Manager, Azure Key Vault, or GCP Secret Manager into Kubernetes Secrets automatically. See [Security Hardening: Secrets](security-hardening.md#secrets-management).
- [ ] **Bootstrap password is changed or bootstrap is disabled** -- After initial setup, either change the admin password or set `bootstrap.enabled: false` to prevent the bootstrap Job from running on upgrades.
- [ ] **The OIDC issuer signing key is owned deliberately** (only if [per-workspace cloud identity](cloud-identity.md) is enabled) -- It is an RSA private key backing a trust root your clouds federate to. Either leave `api.oidcSigningKey` unset and let Terrapod generate and rotate its own, or supply yours via `api.oidcSigningKey.existingSecret` / `existingSecretKey` (default key `oidc_signing_key`) and own rotation too -- a supplied key wins on every startup, is never persisted, and makes the rotate endpoint return `409`. See [Security Hardening: OIDC issuer signing key](security-hardening.md#oidc-issuer-signing-key).

---

## Networking & Isolation

- [ ] **Network policies are enabled** -- Terrapod ships four NetworkPolicies (API, web, listener, runner) that restrict traffic between components. Runners are explicitly denied access to PostgreSQL and Redis. Requires a CNI plugin (Calico, Cilium, Weave Net). See [Security Hardening: Network Policies](security-hardening.md#network-policies).
- [ ] **Rate limiting is enabled** -- Enabled by default (`rate_limit.enabled: true`). Review **all five** thresholds, because the defaults are not one number: `requests_per_minute: 100` is **unauthenticated only**, `authenticated_requests_per_minute: 1000`, `auth_requests_per_minute: 10`, `distinct_credentials_per_minute: 200`, and **`runner_requests_per_minute: 0`, which means runner traffic is UNCAPPED by default** — deliberate, since a runner is first-party and a throttled one stalls a run, but it is the tier to think about if your runners are not on a trusted network. See [Security Hardening: Rate Limiting](security-hardening.md#rate-limiting).
- [ ] **Ingress routes only to the web frontend** -- The BFF pattern means the API is never directly exposed. Verify no additional ingress rules expose port 8000.

---

## Backups & Recovery

- [ ] **Database backups are automated** -- Managed databases (RDS, Cloud SQL) provide automated daily backups with PITR. Verify backup retention meets your compliance requirements. See [Security Hardening: Backup Strategy](security-hardening.md#backup-strategy).
- [ ] **Object storage versioning is enabled** -- S3 versioning, Azure Blob soft delete, or GCS versioning protects against accidental state file deletion. See [Security Hardening: Object Storage](security-hardening.md#object-storage).
- [ ] **Break-glass recovery procedure is tested** -- Follow the [Disaster Recovery](disaster-recovery.md) guide in a non-production environment to verify you can recover Terraform state directly from object storage if Terrapod is unavailable.
- [ ] **Kubernetes Secrets are backed up** -- OIDC client secrets, bootstrap credentials, listener join tokens, and an operator-supplied OIDC issuer signing key stored in K8s Secrets are not recoverable from the database. Back them up or ensure they can be regenerated from your secrets manager. (A Terrapod-generated issuer signing key *is* in the database, encrypted, and comes back with it.)

---

## Monitoring & Observability

- [ ] **Prometheus metrics are enabled** -- Set `metrics.enabled: true` and configure ServiceMonitor/PodMonitor scraping. See [Monitoring](monitoring.md).
- [ ] **Alerts are configured** -- At minimum, set up alerts for:
  - High API error rate (>5% 5xx over 5 minutes)
  - Stuck runs (no terminal transitions in 30 minutes)
  - Scheduler stalls (`run_reconciler` not executing in 5 minutes)
  - Storage errors (any in 5 minutes)
  - Database/Redis connection errors
  - See [Monitoring: Alerting](monitoring.md#alerting-shipped-prometheusrule)
- [ ] **Structured logging is collected** -- Terrapod emits JSON-formatted logs to stdout. Configure your log aggregator (Loki, CloudWatch, Datadog) to ingest from all pods in the Terrapod namespace.
- [ ] **Health checks are verified** -- `GET /ready` returns 200 when database, Redis, and storage are all reachable. Configure your load balancer or ingress to use this endpoint.

---

## Scaling & Availability

- [ ] **API runs at least 2 replicas** -- PodDisruptionBudget (`maxUnavailable: 1`) is enabled by default. A single replica means downtime during rolling updates.
- [ ] **HPA is configured for the API** -- Recommended: min 2, max 10 replicas targeting 70% CPU. See [Deployment: Scaling](deployment.md#scaling-considerations).
- [ ] **Database connection pool is sized correctly** -- Total max connections = `(pool_size + max_overflow) x replicas`. Verify this does not exceed the database's `max_connections`. See [Deployment: Connection Pooling](deployment.md#connection-pool-tuning).
- [ ] **Pod anti-affinity spreads replicas across nodes** -- Prevent all API replicas from landing on the same node. The Helm chart supports `affinity` configuration for API, web, and listener Deployments.
- [ ] **Control-plane PriorityClasses are enabled on fixed-size node pools** -- Set `priorityClasses.create=true` to create a higher-priority class for the control plane (api/listener/web) and a lower one for runner Jobs, so under node pressure the kubelet reaps runners before the control plane. This is **off by default** (it creates cluster-scoped objects). PodDisruptionBudgets do **not** protect against node-pressure eviction -- only pod priority does. Strongly recommended when Terrapod runs on a fixed node pool it shares with runner Jobs. See [Deployment](deployment.md).

---

## Runner Infrastructure

- [ ] **Agent pool is created** -- At least one agent pool exists for scheduling runs. See [Architecture: Agent Pools](architecture.md).
- [ ] **Listener is deployed and connected** -- The listener registers via join token, maintains heartbeat, and appears as "online" in the admin UI.
- [ ] **Runner resource limits are appropriate** -- Default: 1 CPU / 2Gi memory (requests), 2 CPU / 4Gi (limits). Adjust per-workspace via `resource_cpu` and `resource_memory` for workspaces managing large state files. See [Deployment: Runner Jobs](deployment.md#runner-jobs).
- [ ] **Runner concurrency fits the cluster** -- `listener.maxConcurrent` (default 3) × per-workspace requests must fit node allocatable on a **fixed-size** pool, or extra runner Jobs sit Pending/unschedulable. Size it, and cap it with a `ResourceQuota` on the runner namespace. See [Deployment: Sizing runner concurrency on a fixed-resource cluster](deployment.md#sizing-runner-concurrency-on-a-fixed-resource-cluster).
- [ ] **Cloud workload identity is configured** (if applicable) -- AWS IRSA, GCP WIF, or Azure WI annotations on the runner ServiceAccount. See [Cloud Credentials](cloud-credentials.md).
- [ ] **The plan phase does not hold write on your cloud** (if pull requests drive plans) -- a speculative plan executes the pull request's code before anyone reviews it, with the runner Job's own identity. Annotate `runners.serviceAccount` onto a read-only cloud role and `runners.applyServiceAccount` onto the one that can write (off by default: `runners.applyServiceAccount.create` is `false`), and mark credentials only an apply needs as `apply-only` on the variable. Audit the roles themselves -- Terrapod cannot verify that the plan role is read-only, and a plan still needs read. See [Security Hardening: Give the plan phase a narrower identity than the apply](security-hardening.md#give-the-plan-phase-a-narrower-identity-than-the-apply).
- [ ] **Graceful termination period is sufficient** -- Default 120 seconds. Increase for workspaces with large provider downloads or slow applies. See [Deployment: Graceful Termination](deployment.md#runner-jobs).

---

## Ansible (if you run configure operations)

Only relevant where a workspace sets `configure-enabled`. A configure is
**apply-equivalent** — it needs `run:apply`, changes real hosts, and reaches
machines outside the cluster — so it deserves its own pass.

- [ ] **You know which governance gates do NOT apply** — none of OPA policy sets,
      IaC security scanning, the AI policy gate or post-plan run tasks fires on a
      standalone configure, and a composite apply-then-configure gates only the
      Terraform half. See
      [Ansible: where it is not coerced](ansible.md#where-ansible-is-not-coerced-and-why).
      What governs a configure is RBAC at creation, the `--limit` blast radius,
      and the playbook being reviewed repository code.
- [ ] **Every configure-enabled workspace has a `default-limit`** — an empty one
      means **every host in the inventory**. The Runs tab states the reach before
      the button is pressed, but the setting is where you decide it.
- [ ] **Host-key verification is left strict** — `ssh-host-key-policy` defaults to
      `strict`, which is ansible's own behaviour. `off` accepts any key a host
      presents, so the connection can be intercepted. Prefer **approving the host's
      keys on the inventory** (`terrapod_inventory_host_keys`), which Terrapod
      renders into a `known_hosts` file and points ssh at; where a fleet is still
      being pinned, `accept-new` is the middle setting — it trusts a host on first
      contact and refuses it if its key later changes, which `off` does not. See
      [Running a Configure](ansible-configure.md#choose-the-posture-ssh-host-key-policy-on-the-workspace).
- [ ] **Dynamic inventory stays off unless you need it** — both switches permit
      repository code to resolve the inventory on the runner, and
      `inventory-scripts-enabled` permits an **arbitrary executable** with the
      Job's cloud identity, before the playbook runs. The narrower option reads a
      declared plugin configuration that can be inspected first.
- [ ] **Credentials carry secrets only** — the machine credential holds exactly
      `private_key`, `known_hosts`, `password`, `become_password`. Connection
      settings (`ansible_user`, `ansible_become`, …) belong in the inventory,
      where they are visible in a diff and settable per host.
- [ ] **The execution environment is one you trust** — an operator-supplied EE is
      trusted code, the same posture as a custom runner image, and is not covered
      by Terrapod's own vulnerability re-scan.

## Audit & Compliance

- [ ] **Audit log retention is set** -- Default: 90 days. Set `audit.retention_days` to meet your compliance requirements (SOC2/ISO27001 typically require 365 days). See [Audit Logging](audit-logging.md).
- [ ] **The audit trail is shipped off the box** -- Terrapod's table is trustworthy where the database is well protected, and is not a replacement for a log indexer configured to handle audit logs. Route the `terrapod.audit` logger to your own index, with your own retention and a WORM or Object-Lock destination. See [Shipping the audit trail](security-hardening.md#shipping-the-audit-trail-to-your-log-indexer).
- [ ] **Audit log is queryable** -- Verify the `/admin/audit-log` page shows recent API activity and that filters work correctly.
- [ ] **State-diverged workspaces are monitored** -- A workspace flagged as `state_diverged` means a runner applied changes but failed to upload the resulting state. This requires immediate operator intervention. Monitor via the health dashboard or the `terrapod_runs_terminal_total{status="errored"}` metric.

---

## Change Control

- [ ] **Encryption-at-rest posture is decided** -- the provider's own encryption is the baseline and covers most threat models. If a logical `pg_dump` is in yours, enable the application-layer envelope as well; note it has a key you must not lose, and back it up out of band. See [Encryption at Rest](encryption-at-rest.md).
- [ ] **Every production workspace has a second decision upstream of an apply** -- on a VCS-connected workspace that is the pull-request reviewer, and the apply boundary refuses uploaded code. **A workspace with no VCS connection has no upstream review at all**: decide what supplies the second decision there -- a `mandatory` `pre_apply` run task, or a `mandatory` policy set released only by an admin-tier `run:override` holder. See [Separation of duties](security-hardening.md#separation-of-duties-who-may-apply).

---

## VCS Integration (if applicable)

- [ ] **VCS connection is configured** -- GitHub App or GitLab access token. See [VCS Integration](vcs-integration.md).
- [ ] **Webhook secret is set** (GitHub only) -- If using webhook-accelerated polling, set `vcs.github.webhook_secret` and configure the webhook in your GitHub App settings.
- [ ] **Poll intervals are appropriate** -- Workspace repos default to 60 seconds; module repos to 300 (`vcs.module_poll_interval_seconds`), since they are far more numerous than they are active. Lower values detect changes faster but multiply VCS API calls across every connected repo. Prefer a webhook over a shorter interval — every VCS poller has an immediate-poll accelerator, including module tag publishing, so with webhooks configured the interval is a fallback floor rather than the latency anyone experiences.

---

## Pre-Go-Live Validation

- [ ] **Create a test workspace** -- Verify the full lifecycle: create workspace, connect VCS (if applicable), queue a plan, review output, confirm apply, verify state is stored.
- [ ] **Verify `terraform login`** -- Run `terraform login <hostname>` from a developer machine and confirm the PKCE flow completes successfully.
- [ ] **Verify `terraform plan` / `terraform apply`** -- Run a plan/apply cycle against a non-production workspace using the `cloud` block.
- [ ] **Verify state locking** -- Run two concurrent plans against the same workspace and confirm the second is rejected with a lock conflict (409).
- [ ] **Simulate a failover** -- Kill an API pod and verify that requests continue to be served by remaining replicas without data loss.
- [ ] **Review the security hardening guide** -- Walk through the full [Security Hardening Guide](security-hardening.md) and verify each recommendation is addressed or explicitly accepted as a risk.
