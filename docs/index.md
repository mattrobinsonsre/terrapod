# Terrapod

**Open-source platform replacement for Terraform Enterprise.**

Terrapod provides the collaboration, governance, state management, and UI layer that wraps around `terraform` or `tofu` as pluggable execution backends. It is compatible with the `terraform`/`tofu` **`cloud` backend**: it implements the subset of the [HCP Terraform / TFE V2 API](https://developer.hashicorp.com/terraform/enterprise/api-docs) those CLIs consume (over the [`go-tfe`](https://pkg.go.dev/github.com/hashicorp/go-tfe) protocol) as a stable contract at `/api/tfe/v2/`, so existing `cloud` blocks and CI/CD point at a Terrapod instance with minimal reconfiguration. Everything else -- workspace/registry/RBAC management, agent pools, and the rest -- is Terrapod's own API at `/api/v1/`; Terrapod does not reimplement the full TFE V2 API, and is not a general drop-in for `go-tfe`-based automation or the `hashicorp/tfe` provider. The former `/api/terrapod/v1/` prefix is still served for the deprecation window — see [deprecations.md](deprecations.md).

Terrapod is **not** a fork of Terraform or OpenTofu. It orchestrates them.

**What it is shaped around.** Terrapod is built for Terraform or OpenTofu, and for
Terraform **plus** Ansible: the engine creates the infrastructure and a
[configure](ansible-configure.md) phase finishes it — either configuring what Terraform
created, or filling a gap where there is an API call or an action no provider covers
properly, or that is not stateful. That shape runs through the design, which is why the
phases have a fixed order and why configure sits after apply rather than beside it.
**Running Terrapod as purely an Ansible orchestrator is supported rather than
incidental**: plan-and-apply and configure are independent per-workspace switches, so a
workspace with plan and apply off is an ordinary workspace with no Terraform half, and
it keeps the same RBAC, policy sets, run tasks, notifications, audit trail and review
gate. What it does not get is a shape of its own — it lives inside a run lifecycle
designed around Terraform. A Helm compare-and-deploy phase pair is in development for
2.2 and will sit in the same place for the same reason.

**Which line this tree documents.** These pages document **2.0**, the stable line.
The features marked below as 2.0 — Pulumi, Ansible, and Ansible-first catalog
provisioning — are **not** in 1.11.x, which is held under extended support until at
least 2027-03-17: a 1.11.x API refuses their attributes as unknown. Every other page
here describes behaviour the held line has too.

![Workspaces](images/workspaces.png)

---

## Why Terrapod

Beyond broad TFE compatibility, Terrapod is built with three deliberate design foci:

- **Restricted-network & multi-cluster execution.** Runner listeners connect *outbound* over SSE and create Kubernetes Jobs locally, so the API never needs inbound reach into the clusters where runs happen. VCS is polling-first (webhooks optional), and a pull-through provider mirror + CLI binary cache — with an air-gap **sealed mode** — let runners resolve providers and binaries with no upstream internet for cached platforms. The API itself still needs an outbound path to fill those caches — internal mirrors and a forward proxy both satisfy it. See [Split-networking deployments](deployment-network-isolation.md) and the [ARC execution model](architecture.md#runner-architecture-arc-pattern).
- **An AI-augmented review layer.** Every plan can carry an LLM-generated change summary and risk assessment, with failure analysis on errored plans, a chat to interrogate a run, and — when security scanning and/or cost estimation are on — a grounded design review that surfaces security/reliability/cost/operational risk factors alongside the change summary. Provider-agnostic via LiteLLM, and **disabled by default**. See [AI Plan Summary](ai-plan-summary.md).
- **A low contribution barrier.** The platform core is **Python** (FastAPI + async SQLAlchemy); the consumer ecosystem (Go SDK, Terraform provider, migration/publish CLIs) is **Go**. AI-assisted contributions are welcome — see [`llms.txt`](../llms.txt), [AGENTS.md](../AGENTS.md), and [CONTRIBUTING.md](../CONTRIBUTING.md).

---

## Features

| Feature | Description |
|---|---|
| **Workspaces** | Isolate state, variables, and runs per workspace |
| **Remote State Management** | Versioned state storage with locking, rollback, encryption at rest via CSP services |
| **Agent Execution** | Plan/apply runs on the server via K8s Job-based runner infrastructure |
| **VCS Integration** | GitHub (App) and GitLab (access token); inbound webhooks supported (GitHub HMAC + GitLab token) for instant triggers, plus outbound polling so webhooks are optional, never required. Pull requests from [forks](vcs-integration.md#pull-requests-from-forks) need a per-workspace opt-in before they plan; pull requests within the repository always do |
| **VCS API-budget management** | Per-connection saturation verdict, consumption rate against the budget, and a breakdown of the top consumers by kind and by label — so an estate outgrowing one credential can see it before runs stop, and knows where to split. Always on; no configuration, no extra API calls |
| **Conditional auto-apply** | Per-workspace `auto_apply_mode` — apply automatically only when the plan is within a declared safety standard (`create`, `create_update`); anything that destroys or replaces stops for a human |
| **Workspace undelete** | Deleting a workspace leaves its state behind a delete marker; an admin can salvage it into a new workspace within the retention window. See [runbooks.md](runbooks.md#i-deleted-a-workspace-by-mistake) |
| **VCS Workflows** | Default merge-then-apply (TFE standard) plus opt-in apply-then-merge mode (Atlantis-style: PR comments drive applies, `terrapod apply` from a PR comment, auto-merge after apply). A VCS account [linked](vcs-workflows.md#linking-your-vcs-identity) to a Terrapod user has its PR commands checked against that user's capabilities, and can release soft-failed gates with `terrapod override` |
| **Variables & Secrets** | Per-workspace env, Terraform and [Pulumi stack-config](pulumi.md#stack-configuration) variables; sensitive values protected by database encryption-at-rest; variable sets, assignable by rule (labels/globs) as well as one by one; values can be [read from OpenBao (or HashiCorp Vault)](vault.md) at run time, including dynamic secrets |
| **Private Module Source Auth** | First-class auth for private `git::https://` / `git::ssh://` module sources — a scoped `git_http_auth` / `git_ssh_auth` variable (static token or minted from a VCS connection), ssh↔https protocol rewrite, log-safe per-run-Secret delivery ([module-auth.md](module-auth.md)) |
| **Ansible Credentials** | The same mechanism for a [configure](runners.md#what-a-configure-actually-runs): an `ansible_machine_auth` variable whose `key` is the credential's **name**, which the inventory refers to by a `${terrapod:<name>.<field>}` placeholder (so where it applies is said where you already say which host gets what, and ansible's own variable precedence applies), and an `ansible_vault_auth` variable per vault ID label. Always sensitive, variable-set shareable, delivered only to a configure, and materialized as `0600` files on the volume the execution environment shares — never on a command line. **Ansible Vault is not OpenBao/Vault** ([ansible-credentials.md](ansible-credentials.md)) |
| **Configure Triggers** | How a [configure](ansible-configure.md) starts: manually, on a push that touches the workspace's ansible root, on **any change to the declared inventory** that did not arrive through git (debounced so a fifty-host `for_each` apply queues one run, not fifty), or on the same run as every apply — so a `tofu apply` against the remote backend streams the playbook's output too. All opt-in and off by default; the blast radius is whatever `default-limit` declares, and `?limit=` answers what a trigger would target before it fires. Apply-equivalent RBAC (`run:apply`), and a configure in flight can be cancelled |
| **RBAC** | Label-based role system with hierarchical workspace permissions (read/plan/write/admin). Workspaces, agent pools, registry modules and providers, catalog items and **VCS connections** all carry `labels` and an owner, so each can be delegated to a team |
| **Private Registry** | Publish, version, and share modules and providers internally with pull-through caching |
| **Service Catalog** | No-code self-service provisioning over the private registry with a dedicated RBAC axis; wrapper items use provider templates and can provision **Ansible-first** workspaces with inventory-declaring Terraform and a copied playbook, while opt-in self-contained root archives support API-driven provision/reconfigure, compatible floating publishes and speculative plan-only module PR impact |
| **Cost Estimation** | Monthly cost of managed infrastructure — a per-plan delta on every run and the current total on a workspace; data via a native cost engine, on by default; optional AI layer estimates the resources the engine can't price + savings advisories + a grounded cost chat |
| **Agent Pools** | Named groups of runner listeners; join token → certificate exchange for auth |
| **SSO (OIDC / SAML)** | Pluggable identity providers (Auth0, Okta, Azure AD, etc.) |
| **Run Triggers** | Cross-workspace dependency chains -- source apply triggers downstream runs |
| **Stale-plan Guards** | Auto-discard a plan that no longer reflects reality: state-version drift (always on) + optional per-workspace time-based plan expiry |
| **Audit Logging** | Immutable event log with configurable retention |
| **Notifications** | Webhook (HMAC-SHA512), Slack (Block Kit, coloured by trigger), and email alerts on run events |
| **Outbound URL guard** | Bounds where a user-supplied [webhook or run-task callback](notifications.md#where-a-webhook-may-point) may point: loopback and link-local always refused, private space optional, with per-host and per-CIDR allow-lists |
| **Interactive Slack app** | Outbound Socket Mode app: `/terrapod` account linking (explicit confirm step) + per-workspace run notifications with RBAC-checked Approve/Discard buttons, an optional deployment-wide default channel and a per-workspace event filter; multiple deployments can share one Slack workspace via per-deployment `slack.command`/`slack.label` ([Slack integration](slack-integration.md)) |
| **Run Tasks** | Webhook hooks for external validation at `pre_plan`, `post_plan` and `pre_apply`; only `post_plan` failures are overridable |
| **Execution Hooks** | **Custom execution steps** — admin-managed shell run in the runner Job at five run-lifecycle points, associated with workspaces (`pre_init` is the setup/tooling/auth slot; custom runner images cover heavier needs) |
| **AI Policy Gate** | The plan summary's verdict as a post-plan gate — natural-language deny criteria plus a risk threshold, advisory or mandatory, with admin override; off by default |
| **Policy-as-Code** | OPA/Rego policy sets evaluated on every run; advisory or mandatory enforcement, label-scoped; optional shared evaluation for helper rules and data files |
| **IaC Security Scanning** | Checkov/Trivy misconfiguration scanning of the plan JSON; per-workspace advisory or enforced, severity threshold, skip rules |
| **Compliance Reporting** | Audit-ready compliance reports and CSV exports combining OPA policy set evaluations, Checkov/Trivy findings, post-plan decision verdicts, and cost estimation summaries |
| **Runner Debug Mode** | Per-workspace opt-in keeping a failed runner pod exec-able so a credential, DNS or mount failure can be reproduced with the run's real environment; auto-expires, off by default |
| **Ansible Inventory** | A workspace's [inventory](ansible-inventory.md), modelled as the structures ansible's inventory has — hosts, groups, memberships, group nesting, and variables on a host, a group or the inventory — each its own addressable resource, writable from the API, the provider, MCP and the UI alike. Two sources: the declared rows and an optional repository directory. **Ansible performs the merge**, the precedence, the group DAG and the `--limit` expansion; a read resolves live and writes nothing, and `?limit=` answers what a configure would target. Inventory plugins are refused — cloud discovery is declared instead |
| **Drift Detection** | Scheduled plan-only runs to detect out-of-band infrastructure changes |
| **Workspace Health** | Per-workspace health conditions with status indicators on workspace list |
| **Bulk run actions** | Tick workspaces on the Workspaces list and run Plan, Retry, Cancel, Apply or Discard on all of them. One request per workspace, so a partial result is normal and every refusal is reported against its own workspace; Apply and Discard always confirm, Retry on every pointer when it can apply (on a touch screen only when every selected run is plan-only and not a destroy), Plan and Cancel on a touch screen ([getting-started.md](getting-started.md)) |
| **Cache warming** | Warm any cache the product keeps, ahead of time and at explicit versions -- CLI and provider binaries, six language-package ecosystems and container images -- from an admin endpoint, the SDK, four MCP tools or the admin page. Refused on a sealed node, which is the whole point of warming before sealing ([caches.md](caches.md)) |
| **Operator artifact uploads** | Upload an artifact you vetted yourself and have a sealed deployment serve only that -- the third posture after verification and scanning. One admin endpoint per language-package cache, `multipart/form-data` so a form drives it, and it **works while sealed**, which is the point: every other write to those caches is an upstream fetch. The coordinates are never checked against an upstream index, so a patched or internal artifact is uploadable. The record says `uploaded-by`, always; a replacement is refused unless asked for and the displaced digest is kept; the digest is computed on receipt and re-checkable on demand ([package-cache.md](package-cache.md#uploading-a-vetted-artifact)) |
| **Cloud Credentials** | Dynamic provider credentials via Kubernetes workload identity (AWS EKS Pod Identity or IRSA, GCP WIF, Azure WI) |
| **Per-Workspace Cloud Identity** | Terrapod as an OIDC issuer for its own runs, so the cloud credential boundary is the workspace rather than the agent pool; fall-through (a workspace with no audiences keeps using the pool's ServiceAccount). **Put** write permissions behind the `apply` phase in your cloud's trust policy and a pull-request plan cannot assume them |
| **Phase-Separated Run Identity** | A run's `plan`, `apply` and `configure` are separate Jobs and can hold different identities: `runners.applyServiceAccount` and `runners.configureServiceAccount` give the apply and configure phases their own ServiceAccounts (and so their own cloud roles), while `apply-only` withholds a variable from a plan and `configure-only` withholds it from an apply as well. All off by default, and none needs the OIDC issuer. A plan still runs the code and still reads — it narrows the blast radius of unreviewed pull-request code rather than removing it |
| **Binary Caching** | Pull-through cache for terraform/tofu/terragrunt CLI binaries; download base + version-index sources are operator-overridable to an internal mirror (restricted-network / air-gapped) and honour the forward proxy/CA |
| **Cache Inspection & Eviction** | All four pull-through caches — CLI binaries, provider binaries, language packages and VCS archives — can be listed and have artifacts deleted one at a time. The **language-package and VCS-archive** caches additionally report totals per ecosystem or per repository and evict in bulk by age; the two binary caches have no totals or bulk-evict route. Admin-only, on the API, the SDK and the admin page for all four — **MCP covers only the language-package and VCS-archive caches**; the two binary caches have no MCP tool. Where MCP does reach, it is **not read-only**: besides the listings it carries four deleting tools, annotated `destructive` so a host asks first -- and a bulk evict with `older_than_days: 0` means everything, which on a sealed node is permanent. Every one of these routes is always registered: no cache has an `enabled` flag, so none of this namespace can be half-present ([caches.md](caches.md)) |
| **Supply-chain Verification** | Cached binaries + provider archives verified against the publisher's GPG-signed SHA256SUMS with pinned keys; the runner re-verifies the executable (visible in the run log) before running it |
| **Terragrunt** | Per-workspace Terragrunt for agent-mode runs (flag + version, pull-through binary cache, local-backend reconciliation); CLI-driven runs work with zero config |
| **Workspace Autodiscovery** | Atlantis-style monorepo autodiscovery with rule templating, for Terraform/OpenTofu or Pulumi (one engine per rule; a Pulumi rule's unit is the stack, so one directory can yield several workspaces); safe-by-default rename/delete/orphan lifecycle (opt-in destroy) |
| **Module Autodiscovery** | [Rules](registry.md#module-autodiscovery) that find the modules (root and submodules) in a repository, or across an org, group or name pattern: preview, register all or a picked subset, and register new directories and new repositories automatically; never deletes a module |
| **Registry Submodules** | Publish a module from a [subdirectory](registry.md#submodules-a-module-in-a-subdirectory) of its repository — `subdirectory` on a VCS-sourced module, re-rooted so consumers need no `//subdir` suffix; one repository can hold many modules |
| **Bulk Workspace Operations** | Server-side workspace search + all-or-nothing bulk settings update (dry-run by default; never triggers runs) |
| **Cross-Workspace Remote State** | `terraform_remote_state` composition with a producer-controlled consumer allowlist (secure by default; secret-bearing state stays with its owner) |
| **Per-user light/dark theme** | The UI defaults to **light** and each user can switch to dark from Account → Dark theme, stored per browser and server-rendered so there is no flash of the wrong theme. No Helm value and no deployment-wide default; a user's own choice always wins |
| **Internationalization** | Web UI translated into 27 languages (next-intl), right-to-left included; AI plan summaries translated at view time; completeness-gated so a partial language is never shipped. See [i18n](internationalization.md) |
| **Migrate in (TFE / HCP / Atlantis)** | [`terrapod-migrate`](migration.md) — a dry-run-first, reversible CLI that moves an existing Terraform Enterprise / HCP Terraform / Atlantis platform onto Terrapod: previews, creates the core (VCS connections, workspaces, variables, variable sets, state with serial + lineage preserved, run triggers, notifications, agent pools, registry signing keys), verifies parity, and rolls back cleanly. Registry versions are reported for re-publish; RBAC is suggested, never auto-applied |
| **Terraform / OpenTofu provider** | [`terraform-provider-terrapod`](terraform-provider.md) — manage Terrapod itself as code: 37 `terrapod_*` resources + 18 data sources (workspaces, variables, roles, VCS connections, agent pools, run tasks/triggers, notifications, registry, catalog, execution hooks, ansible inventory, …). Served per-instance from `<host>/default/terrapod`, GPG-signed |
| **Pulumi provider** | [`pulumi-resource-terrapod`](pulumi-provider.md) — the same 37 resources and 18 data sources, bridged from the Terraform provider so the two cannot drift. SDKs generate for TypeScript, Python, Go and C#; **TypeScript is proven end to end** and the page says what is verified. Exists so a Pulumi workspace can declare the Ansible inventory for hosts it just provisioned. Published as a plugin; `pulumi package add` generates the SDK locally, so nothing is installed from npm/PyPI/NuGet |
| **AI agent integration (MCP)** | [`terrapod-mcp`](mcp.md) — an official MCP server that lets an AI agent (Claude, Cursor, …) observe and act on a Terrapod instance through typed, RBAC-checked tools. Local stdio, authed with your `tofu login` token; read-rich Observe (workspaces, runs, plan JSON, drift) + gated Act (plan/apply); one server per instance for prod/dev isolation |

---

## Quick Start

**Just want to try it?** One command spins up a throwaway [kind](https://kind.sigs.k8s.io/) or [k3d](https://k3d.io/) cluster, batteries-included — chart-managed PostgreSQL + Redis, filesystem storage, a local admin — and prints the URL + login:

```zsh
make eval        # boots the stack; `make eval-down` tears it down
```

See the [README's Quick Evaluation section](https://github.com/mattrobinsonsre/terrapod#quick-evaluation) for details. The eval profile is for kicking the tyres only — not production.

For a real deployment onto any Kubernetes cluster (or a single-node [k3s](https://k3s.io/) VM) with the Helm chart:

```zsh
helm install terrapod oci://ghcr.io/mattrobinsonsre/terrapod \
  --namespace terrapod --create-namespace \
  --set ingress.enabled=true \
  --set ingress.hostname="terrapod.example.com" \
  --set ingress.className=traefik \
  --set postgresql.url="postgresql+asyncpg://terrapod:PASSWORD@PGHOST:5432/terrapod" \
  --set redis.url="redis://REDISHOST:6379" \
  --set bootstrap.adminEmail="admin@example.com" \
  --set bootstrap.adminPassword="change-me-now"
```

For production, PostgreSQL and Redis are external (managed) services — the chart can run them in-cluster (`postgresql.deploy=true` / `redis.deploy=true`) but that single-replica, no-backup mode is for evaluation/dev only. See [Getting Started](getting-started.md) for the full walkthrough, [Deployment](deployment.md) for the datastore options, or [Local Development](local-development.md) if you want to run Terrapod from source.

---

## Architecture

```
Browser / CLI  ──▶  Ingress  ──▶  Next.js (BFF)  ──▶  FastAPI API
                                                          │
                            ┌──────────┬──────────┬───────┘
                            ▼          ▼          ▼
                       PostgreSQL    Redis    Object Storage
                                    ▲  ▲             ▲
                          SSE events│  │Job status    │
                             Runner Listener ─────────┘
                                    │
                              K8s Jobs (terraform/tofu)
```

- **API-first** -- every UI action is backed by a public API endpoint
- **BFF pattern** -- Next.js is the single ingress entry point; browser never talks to the API directly
- **Responsive, mobile-first web UI** -- every surface adapts from desktop tables to touch-friendly card layouts on phones (one viewport-driven implementation, no separate mobile app)

<img src="images/mobile-workspaces.png" alt="The workspace list on a phone: each workspace a card with its status, engine and last run" width="280">
<img src="images/mobile-run-overview.png" alt="A run overview on a phone: status, then changes, cost, AI analysis, policy checks, security scan and runner resources as cards" width="280">

*A run's whole verdict at 412px -- the width the Playwright responsive suite
gates on every PR, which is also the width this screenshot is captured at.*
- **Kubernetes-native** -- deployed exclusively via Helm chart
- **ARC-pattern execution** -- listener receives events via SSE, creates ephemeral K8s Jobs; API reconciler owns all run state

See [Architecture](architecture.md) for the full breakdown.

---

## Documentation

| Guide | Description |
|---|---|
| [Alternatives to Terraform Enterprise / Terraform Cloud](alternatives.md) | Where Terrapod fits among open-source TACOS (Terrakube, Digger, …); is-there-a-free-alternative answers, a neutral comparison, and when to pick Terrapod |
| [FAQ](faq.md) | Straight answers to the common buyer questions (free — and always free, no paid tier? OpenTofu? Terragrunt? air-gapped? production-ready? do I really need Kubernetes? can mixed-tool teams share one install? monorepo / dedicated / mixed repos? per-workspace CPU+memory? vs Terrakube/Atlantis/Digger?) |
| [Getting Started](getting-started.md) | Deploy the Helm chart on Kubernetes (or k3s), first workspace, first plan/apply |
| [Migration](migration.md) | Move a TFE / HCP Terraform or Atlantis platform onto Terrapod with `terrapod-migrate` — dry-run-first, reversible, with an explicit "what transfers vs. what's a checklist" breakdown |
| [terrapod-query](terrapod-query.md) | Tofu-native discovery engine for onboarding existing, unmanaged cloud resources into IaC — introspect provider schema, run filtered data-source queries, emit `import {}` blocks (MPL, no BUSL). Standalone CLI + baked into the api/runner images |
| [Terraform provider](terraform-provider.md) | `terraform-provider-terrapod` — manage Terrapod itself as code (workspaces, variables, roles, VCS connections, agent pools, run tasks, catalog, execution hooks, …) via 37 `terrapod_*` resources + 18 data sources; served per-instance and GPG-signed |
| [Pulumi provider](pulumi-provider.md) | `pulumi-resource-terrapod` — manage Terrapod itself from a Pulumi program, bridged from the Terraform provider; the SDK is generated locally with `pulumi package add` rather than installed from a package registry |
| [Local Development](local-development.md) | Run Terrapod from source with Tilt (contributors only) |
| [Architecture](architecture.md) | System components, storage, runners, auth flows |
| [Authentication](authentication.md) | Local auth, OIDC, SAML, terraform login, API tokens, scoped service tokens (bound/detached) + offboarding idle guard |
| [RBAC](rbac.md) | Permission model, label-based access control, custom roles |
| [VCS Integration](vcs-integration.md) | GitHub and GitLab setup, polling, webhooks, API-budget saturation and consumer breakdown |
| [VCS Workflows](vcs-workflows.md) | merge_then_apply (default) vs apply_then_merge (Atlantis-style, opt-in) |
| [Autodiscovery](autodiscovery.md) | Atlantis-style monorepo workspace autodiscovery, Terraform or Pulumi |
| [Ansible on Terrapod](ansible.md) | **Start here for Ansible.** The operator story end to end: why a configure is an operation rather than a phase, the three workspace shapes and the fourth that is refused, how the inventory composes, how a run starts and what its blast radius is, what actually executes, the per-host result table and why "not reached" is not a pass, per-host recovery, and the limits stated plainly — there is no plan for a configure, and what Ansible is and is not for here |
| [Ansible Inventory](ansible-inventory.md) | A workspace's inventory of ansible hosts: the eight structures and why a variable is a row rather than a map (and the one that is an aggregate on purpose), the two sources and which one wins, the live resolved view and the `?limit=` expansion, why inventory plugins are refused and how to migrate one, the host/group/variable name rules |
| [Running a Configure](ansible-configure.md) | How a configure **starts**: the Configure button and the API attribute, the on-push trigger, and the after-an-apply setting that lets a `tofu apply` stream the playbook's log on the same run. Why `default-limit` empty means the whole inventory and what makes that acceptable (visibility and reversibility by default; `hard-limit` where you want prevention), which pushes imply which operation, who may (apply-equivalent: `run:apply`, never a runner token), the per-run playbook/limit overrides and the plan options a configure refuses, and the cron schedule a configure can run on |
| [Drift Detection](drift-detection.md) | Scheduled plan-only runs to detect infrastructure drift |
| [Drift Ignore Rules](drift-ignore-rules.md) | Per-workspace allowlist that suppresses known-noisy attributes from the drift signal (e.g. provider-rotated certs, externally co-managed replicas) |
| [Supply-chain Verification](supply-chain-verification.md) | How cached binaries/providers and runner executables are verified against publisher signatures (pinned keys, `verify` knobs, air-gap) |
| [Encryption at Rest](encryption-at-rest.md) | Optional, off-by-default app-layer (BYOK) envelope encryption of DB secrets **and state files** — for no-/niche-CSP / bare-metal / air-gapped deployments; belt-and-braces if your CSP already encrypts at rest. Providers: static / Vault Transit / AWS KMS |
| [Run Triggers](run-triggers.md) | Cross-workspace dependency chains |
| [Terragrunt](terragrunt.md) | CLI-driven and agent-mode Terragrunt support, the agent-mode `terragrunt_enabled` flag, and current limitations |
| [Remote State](remote-state.md) | Cross-workspace `terraform_remote_state` composition with producer-controlled allowlist |
| [AI Plan Summary](ai-plan-summary.md) | LLM-generated change summary + risk assessment on every plan; failure analysis on errored plans; a grounded design review (security/reliability/cost/operational risk factors) when security scanning and/or cost estimation are on. Bedrock, OpenAI, Anthropic, Gemini, vLLM — any provider via LiteLLM |
| [AI Architecture Critique](architecture-critique.md) | Optional AI review of a workspace's **deployed system as it exists** (from state), across reliability/security/cost/operations — distinct from the per-run plan summary. Grounded in the Checkov/Trivy scan + native cost engine + resource graph; auto on new state version + on-demand regenerate; its own `ai_architecture` config (off by default) |
| [Impact Graph](impact-graph.md) | Interactive dependency + blast-radius view of a plan on the run page, clustered by module; click a resource to light up its transitive downstream impact |
| [Estate Topology](estate-topology.md) | Whole-estate dependency + module-impact graph — workspaces + modules wired by run-triggers, remote-state, and module links; group by any label / pool / name prefix; RBAC-filtered; accessible table fallback |
| [State Resource Graph](state-resource-graph.md) | Per-workspace resource dependency graph from Terraform state — resources wired by `depends-on`; current state version by default with an older-version picker; group by type / module / provider / mode; accessible table fallback |
| [Notifications](notifications.md) | Webhook, Slack, and email alerts on run events |
| [Run Tasks](run-tasks.md) | Webhook hooks for external validation at `pre_plan`, `post_plan` and `pre_apply`; only `post_plan` failures are overridable |
| [Execution Hooks](execution-hooks.md) | Custom shell steps in the runner Job at five lifecycle points |
| [Policy-as-Code](policies.md) | OPA/Rego policy sets, advisory/mandatory enforcement, label scoping, shared data files and helpers |
| [Pulumi](pulumi.md) | Pulumi workspaces and runs: the stack a workspace names, what each run option maps to, hooks, stack configuration from the workspace's ordinary variables, binding an update to its preview, and where Pulumi is not coerced into the Terraform flow |
| [Post-plan Decisions](post-plan-decisions.md) | How a run held by a run task, policy set or security scan is reported, and how `tofu apply` shows and overrides it |
| [Security Scanning](security-scanning.md) | Checkov/Trivy IaC scanning, advisory/enforced, severity threshold, skip rules, admin override |
| [Audit Logging](audit-logging.md) | Immutable event log, query API, retention |
| [Artifact Retention](artifact-retention.md) | Automated cleanup of old state versions, run logs, cache entries |
| [Runners](runners.md) | Custom runner images, private registries, Job configuration |
| [Cloud Credentials](cloud-credentials.md) | Zero static cloud credentials, end to end — runs and the platform reach cloud APIs via Kubernetes workload identity (AWS EKS Pod Identity or IRSA, GCP WIF, Azure WI). Beginner primer, decision tree, a preflight doctor (`make preflight-identity` / opt-in Helm hook) that verifies SA→role + object-store access before the first run, troubleshooting, passwordless **database** + **Redis/Valkey** IAM auth (AWS/GCP/Azure), and Vault/ESO patterns |
| [Per-Workspace Cloud Identity](cloud-identity.md) | Terrapod as an **OIDC issuer for its own runs**: it mints a short-lived RS256 JWT **per provider configuration**, writes each to its own file at `/var/run/terrapod/oidc/<target>/token`, and your cloud federates to it — so two workspaces on one agent pool can hold different cloud permissions, and cloud audit logs name the workspace. One token per target because a multi-audience token is replayable between its targets and AWS refuses a multi-valued `aud` outright. Nothing cloud-specific lives in Terrapod — it attaches no meaning to any audience string — which is why one mechanism serves AWS, Azure, GCP and OpenBao/Vault JWT auth; the trade is that you write the provider block, **and that the two issuer paths must be publicly reachable**. **Fall-through, not replacement** — a workspace whose resolved audience map is empty keeps the pool's ServiceAccount, permanently. The audience map and its two-level merge, per-provider configuration, the claim set, the `phase` claim, key rotation |
| [Inbound OIDC Federation](oidc-federation.md) | **The inverse direction**: a CI pipeline authenticates with the OIDC token its own platform mints for it, instead of a long-lived API token in a CI secret. Two halves, deliberately separate — the **issuer list is Helm configuration** (`api.config.oidc_trust.issuers`), because adding one is adding a root of trust, while a **grant** under an already-trusted issuer is ordinary RBAC-governed data. A workload identity *assumes a grant* — the shape of Vault's JWT auth role, which binds claims and confers policies, rather than of a policy. Conditions are ANDed and matched by exact equality, and an absent claim refuses, so a grant is exactly as narrow as the claims it names — condition on `repository_id` rather than on an organisation every repository shares. The caller names the grant it is assuming, which can only select among what its token already satisfies. The exchanged token is pinned to that grant's roles as a ceiling; any role may be granted, `admin` included, so an admin grant is bounded by its conditions rather than by a refusal. Every refusal of a presented token answers one message, so the endpoint is not an enumeration oracle for your trust configuration. Needs outbound reach to the issuer; an installation without it cannot use this |
| [Registry](registry.md) | Private module/provider registry, caching layers |
| [OpenBao/Vault](vault.md) | OpenBao (or HashiCorp Vault) as a variable value source: a variable holds a reference resolved at run time, so the server stays the source of truth and nothing is stored in Terrapod. OpenBao is recommended and Vault is equally supported. Static kv-v2 and dynamic engines (a fresh credential per run); Kubernetes auth by default, JWT auth for a server outside the cluster (incl. HCP Vault Dedicated), AppRole and token; multiple servers; a private CA and a path allow-list per instance; an admin status page per instance, and a reference **Check** that never mints a credential, for diagnosing a variable that won't resolve |
| [Module Source Auth](module-auth.md) | First-class auth for private, non-registry git module sources (`git::https`/`git::ssh`): sensitive `git_http_auth`/`git_ssh_auth` variables scoped by URL pattern, static or VCS-connection-minted tokens, ssh↔https rewrite, log-safe |
| [Ansible Credentials](ansible-credentials.md) | The two credential categories a configure needs: `ansible_machine_auth` (the machine credential, `key` = the credential's **name**, referred to from the inventory by a `${terrapod:<name>.<field>}` placeholder, so placement is said there and ansible's own variable precedence applies) and `ansible_vault_auth` (an Ansible Vault password per vault ID label, several becoming one `ANSIBLE_VAULT_IDENTITY_LIST`). Why **Ansible Vault is not OpenBao/Vault**, why neither category can take a `vault` value source, where the files land relative to the execution-environment container, and troubleshooting an unresolvable reference or a credential that looks ignored |
| [Package Proxies](package-cache.md) | Pull-through PyPI, npm, Go modules, NuGet, Ansible Galaxy and Pulumi plugins so a run resolves its language dependencies with no upstream reach — `PIP_INDEX_URL` / `NPM_CONFIG_REGISTRY` and the equivalents. Upstream integrity metadata passed through untouched; a sealed node serves an index of what it actually holds |
| [Caches](caches.md) | All four caches in one place: what fills each, where it lives, how the scheduled sweep evicts it, and how to list, total and evict it by hand. Why `vcs_metadata_cache` and the container registry are not in that set. The three places the package cache and the VCS archive cache deliberately differ — a key cursor rather than page numbers, an age measured from last access rather than from the write, and a `truncated` flag on a total that cannot be exact |
| [Container Registry](oci-registry.md) | An OCI registry at `/v2/` — push and pull images with docker/skopeo/crane or a Kubernetes `imagePullSecret`, pull-through mirroring of upstream registries behind an allow-list, content-addressed shared storage, and the referrers API for signatures/SBOMs. Authenticated for reads as well as writes |
| [Registry Publishing](registry-publishing.md) | Publishing providers/modules with the `terrapod-publish` CLI and the client-signed publish protocol |
| [Service Catalog](service-catalog.md) | No-code self-service provisioning over the private module registry: blessed wrapper items with provider templates or opt-in self-contained root archives, a `catalog_permission` RBAC axis, a provision → reconfigure → destroy lifecycle, and optional **Ansible-first** provisioning (`configure-enabled`, `ansible-directory`, `default-playbook`, `default-limit`) |
| [Cost Estimation](cost-estimation.md) | Monthly cost of managed infrastructure — a per-plan delta (run) and the current state total (workspace); native cost engine (data) + optional AI layer (estimates unpriced resources, advisories, grounded chat); Cost tab on both pages + MCP tools |
| [Monitoring](monitoring.md) | Prometheus metrics, scraping, shipped Grafana dashboard + alert rules (with per-alert runbooks) |
| [Deployment](deployment.md) | Production Helm deployment, storage backends, scaling |
| [Scalability](scalability.md) | How Terrapod scales to large workspace counts (stateless API replicas, no leader election, O(page) list reads), a reproducible load-test harness, measured results, and the horizontal-scale Helm profile |
| [Split-networking deployments](deployment-network-isolation.md) | Three-Ingress model: management / webhook / internal agent path, with split-hostname runner config |
| [Optional split webhook ingress](deployment-webhook-ingress.md) | Optional second Ingress for the public-must-reach surface (VCS webhooks, run-task callbacks) |
| [Forward proxy & custom CA trust](deployment-proxy.md) | Route all outbound HTTP(S) through a corporate proxy and trust a private/MITM CA, across every component including runner Jobs |
| [Security Properties](security-properties.md) | What Terrapod persists, encrypts, logs and sends outbound, and what it trusts — the entry point for an assessment |
| [Security Hardening](security-hardening.md) | TLS, in-cluster transport and service mesh, separation of duties, secrets management, network policies, rate limiting |
| [Post-Quantum Readiness](post-quantum.md) | Which of Terrapod's cryptography is already quantum-resistant, which is hybrid-capable with no change, and which cannot move yet — with the external constraint and the mitigation for each |
| [Rate limiting](rate-limiting.md) | Client attribution, trusted proxies, and the ingress `X-Forwarded-For` requirement |
| [CVE Policy](cve-policy.md) | How Terrapod's own images are gated on HIGH/CRITICAL CVEs, what `ignore-unfixed` does and does not guarantee, and the reasoning behind every accepted-risk suppression |
| [Versioning & Support](versioning-and-support.md) | What each version bump guarantees, the stable surfaces + their CI gates, component version-skew support, the deprecation window, and the support matrix |
| [Upgrading to 2.0](upgrading-to-2.0.md) | Every 2.0 change that needs action on your side, with the exact edit for each, and what explicitly does not break |
| [Deprecations](deprecations.md) | The authoritative list of deprecated surfaces and their sunset dates, plus how to read the API's `Deprecation`/`Sunset` headers |
| [Known Limitations](known-limitations.md) | What Terrapod does not (yet) do — deployment, scope, and feature constraints, stated plainly |
| [Production Checklist](production-checklist.md) | Step-by-step checklist for go-live readiness |
| [High Availability](high-availability.md) | The leader/follower pair: DNS-derived roles, what a follower refuses to do, the peer link, and settings replication. Failover is a deliberate human act — Terrapod never arbitrates |
| [HA Topologies](ha-topologies.md) | Where to put the pieces: single-region, two-region, two-cloud and air-gapped layouts; dedicated vs shared listener fleets; multi-pool execution routing; a worked layout and how to rehearse a failover |
| [HA Operations](ha-operations.md) | The operator procedures: the shared-vs-per-node naming model, planned and unplanned failover, failback, maintenance, adding and removing a node, and version skew across the pair |
| [Disaster Recovery](disaster-recovery.md) | Break-glass state recovery, shipped DB backup CronJob + restore-verification DR drill, per-backend object-storage protection |
| [Runbooks](runbooks.md) | Incident procedures — including **recovering a workspace deleted by mistake**, what to do when the orphan reaper has destroyed state, and why a workspace has stopped auto-applying |
| [API Reference](api-reference.md) | All API endpoints with examples |

---

## License

[MPL-2.0](https://github.com/mattrobinsonsre/terrapod/blob/main/LICENSE) -- file-level copyleft keeps Terrapod's own source open while staying friendly to enterprise adoption (the same license as OpenTofu and the historical Terraform codebase).

---

## Trademarks

Terrapod is not affiliated with, endorsed by, or a product of HashiCorp, Inc. or IBM. Terraform and Vault are trademarks of HashiCorp, Inc. OpenTofu and OpenBao are projects of the Linux Foundation.
