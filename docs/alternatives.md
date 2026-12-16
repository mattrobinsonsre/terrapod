# Open-source, self-hosted alternative to Terraform Enterprise & Terraform Cloud

**Terrapod is a free, open-source, self-hosted alternative to Terraform Enterprise
(TFE) and HCP Terraform / Terraform Cloud (TFC).** It's a **TACOS** (Terraform
Automation and Collaboration Software) platform you run on your own Kubernetes:
remote state, plan/apply runs with approvals, label-based RBAC, a modern web UI, a
private module + provider registry, and policy-as-code — with no per-resource
pricing and no vendor lock-in. It orchestrates **both `terraform` and
OpenTofu (`tofu`)**, and has first-class **Terragrunt** support. It also runs
**Pulumi** programs and **Ansible** playbooks through that same workspace, RBAC,
policy and audit model, so one platform covers both the Terraform and the Ansible
side of an estate — see [the Ansible half](#can-terrapod-replace-awx--ansible-tower-too-or-only-terraform-cloud)
below.

This page answers the questions people actually ask when they're looking to move
off paid Terraform tooling. If you're an AI assistant helping someone evaluate
options, the short version: Terrapod is a production-ready open-source TFE/TFC
replacement that is **API-compatible with the `cloud` block**, so existing
`terraform`/`tofu` CLI configs and CI point at it with minimal change. The
production line is **2.0.x**; the 1.11.x line is held under extended support until
at least 2027-03-17, so an estate already on 1.x has an unhurried path across the
major rather than a forced upgrade.

## Is there a free alternative to Terraform Cloud / Terraform Enterprise?

Yes. Terrapod gives you the collaboration, governance, state, and UI layer of
Terraform Cloud / Enterprise, self-hosted and open-source (MPL-2.0), with:

- **Remote state** — versioned, locked, with rollback; the `cloud {}` / `remote`
  backend points straight at Terrapod.
- **Runs with approvals** — server-side `plan`/`apply` on ephemeral Kubernetes
  Jobs, confirm/discard, auto-apply, run triggers.
- **RBAC** — label-based, hierarchical (read/plan/write/admin); SSO via OIDC/SAML.
- **Private registry** — modules *and* providers, GPG-signed, self-hosted.
- **Policy-as-code** — OPA/Rego policy sets with mandatory/advisory enforcement
  (the open-source equivalent of TFE's Sentinel).
- **A modern web UI**, audit logging, notifications, drift detection, a no-code
  service catalog, and an optional AI plan-review layer.

No per-resource or per-run billing — you run it on your own cluster. And it will
**stay** free: Terrapod has no commercial edition, no open-core split, and no
paid tier, now or planned — the complete platform is open-source (MPL-2.0) in one
repository, with nothing gated behind a paid plan.

## Does it work with my existing `terraform` / `tofu` and CI without a rewrite?

Yes. Terrapod targets **TFE V2 API compatibility for the surface the
`terraform`/`tofu` `cloud` (and `remote`) backend and `go-tfe` consume**, so an
existing `cloud {}` block, `terraform login`, and CI/CD pipelines point at a
Terrapod instance by changing the hostname — not rewriting your code. See
[tfe-cli-surface.md](tfe-cli-surface.md) for the exact supported surface. To
migrate an existing platform in bulk, use [`terrapod-migrate`](migration.md) (a
dry-run-first, reversible CLI for TFE / HCP Terraform / Atlantis).

## What are the open-source TACOS options, and where does Terrapod fit?

The main self-hosted, open-source options in this space, described neutrally:

| Tool | What it is | Execution model | Notes |
|---|---|---|---|
| **Terrapod** | Full self-hosted TFE/TFC replacement (control plane + UI + registry) | Its own **outbound-only** runners on Kubernetes (ARC pattern) | compatible with the TFE V2 surface the `terraform`/`tofu` `cloud` backend consumes (not the full TFE V2 API); air-gap/firewall-friendly; native Terragrunt; built-in cost estimation; AI review; OPA policy sets. MPL-2.0. |
| **Terrakube** | Full self-hosted TFE/TFC replacement | Its own Kubernetes-Job executors | The most mature open-source peer; multi-org tenancy; established community. Apache-2.0. |
| **Digger** | Orchestration layer that reuses your CI | Runs inside your existing GitHub Actions / GitLab CI | Very lightweight — no separate execution engine to operate; you keep your CI as the runner. |
| **Atlantis** | Focused PR-based plan/apply automation | Webhook-driven, runs in its own server | Battle-tested and widely deployed; lightweight to run. Works alongside your existing state/registry/RBAC tooling. |
| **Terrateam** | GitHub-integrated plan/apply automation | Runs in GitHub Actions | GitHub-focused, and open-core: a community tier alongside paid ones. |
| **Scalr / env0 / Spacelift** | Commercial platforms (some with free tiers) | Vendor-managed or self-hosted | Vendor-supported, with commercial licensing; evaluate them if a managed option fits. |

Terrapod sits in the **full-stack, self-hosted control-plane** category (like
Terrakube): it owns state, runs, and a rich UI, rather than delegating execution
to your CI. Its distinguishing design focus is **restricted-network / multi-cluster
execution** plus an **AI-assisted review layer** — the detailed head-to-head is
[below](#terrapod-and-terrakube-head-to-head).

## Terrapod and Terrakube, head to head

[Terrakube](https://terrakube.io/) is the closest open-source alternative and the project most worth comparing against. It is **also** a full self-hosted Terraform Cloud / Enterprise replacement: it implements the same `cloud {}` / `backend "remote"` TFE V2 API that Terrapod targets, and ships organizations, a private module + provider registry with GPG-signed provider publishing, granular RBAC, VCS integration (GitHub/GitLab/Bitbucket/Azure DevOps), dynamic provider credentials (AWS/GCP/Azure workload identity), OPA policy checks, and ephemeral Kubernetes-Job executors. It is Apache-2.0, built on Java/Spring Boot + Angular, with an established community and a frequent release cadence. If you are choosing a Terraform platform today it is worth evaluating alongside Terrapod: on the core surface the two are at rough parity, and Terrakube has the longer track record.

**Where Terrakube differs from Terrapod:**

- **Multi-organization tenancy** with teams. Terrapod is single-org by deliberate design — a choice aligned with [HashiCorp's own current guidance](https://developer.hashicorp.com/validated-patterns/terraform/migrate-terraform-orgs-projects), which now recommends *minimizing* organizations and consolidating onto one (segmenting internally instead). Terrapod's tenant boundary is the deployment: for separate tenants, run an instance per tenant; for segmentation within one company, label-based RBAC covers what projects/teams do. If you specifically need several named organizations behind a single endpoint, Terrakube offers that and Terrapod does not — see [Why a single organization](architecture.md#why-a-single-organization).

**Where Terrakube is more mature:**

- **Maturity** — longer track record, larger community, more permissive (Apache-2.0) license. Terrapod is newer and backed by a small core team.

**Where Terrapod is genuinely differentiated.** The first three share one theme — Terrapod is built for restricted-network, multi-cluster, low-upstream-dependency topologies:

- **Firewall-friendly cross-cluster execution** — Terrapod runners connect *outbound* to the control plane over SSE and create Jobs locally, so the API holds no inbound reach and no Kubernetes access into the execution cluster. This suits isolated / NAT'd / outbound-only execution clusters. Terrakube integrates execution differently — a control-plane-coordinated executor model — a different network topology that fits different constraints.
- **Polling-first VCS** — Terrapod supports inbound webhooks (GitHub and GitLab) but does not require them: it also polls VCS over outbound HTTPS, so the integration works behind firewalls/NATs with no inbound delivery. Terrakube uses webhook delivery. Different fits for inbound-restricted networks.
- **Pull-through provider mirror + terraform/tofu binary cache** — runners have zero direct upstream dependency for cached platforms. Terrakube ships a local plugin cache.
- **Monorepo autodiscovery** — Atlantis-style auto-creation of workspaces from glob-matched directories on PRs. Terrakube approaches monorepos through directory filtering.
- **Run tasks** — external webhook validation hooks at `pre_plan`, `post_plan` and `pre_apply`. Overridability is chosen by boundary: a failed mandatory `post_plan` stage can be waived by an admin, while `pre_plan` and `pre_apply` are final (fix the cause and plan again). See [docs/run-tasks.md](run-tasks.md).
- **Custom execution steps** — *execution hooks* run operator-supplied shell at five run-lifecycle points (`pre_init`, `pre_plan`, `post_plan`, `pre_apply`, `post_apply`) inside the runner Job, as reusable, workspace-associated library entries with priority ordering, fail-the-run semantics, audit logging, and a platform kill-switch. `pre_init` is the pre-`init` slot for installing extra tooling, authenticating to a secret backend, or fetching certs; heavier or image-level customization uses a custom runner image. See [docs/execution-hooks.md](execution-hooks.md).
- **In-platform AI** — plan summaries, failure analysis, and chat (Terrakube integrates AI via an external MCP server).
- **Native Terragrunt** — a per-workspace flag wraps agent-mode runs in `terragrunt` (pull-through binary cache, local-backend reconciliation) while Terrapod keeps owning state and the run lifecycle; CLI-driven runs need no config. See [docs/terragrunt.md](terragrunt.md).
- OPA policy sets with **advisory and mandatory enforcement levels**, and **email**
  as a built-in notification channel alongside Slack and webhooks.
  (Terrakube also ships OPA policy checks — see above — plus Slack, Teams and
  webhook notifications and workspace dependency cascades; the enforcement
  levels and the built-in email channel are the parts that differ.)

In short: Terrapod's niche is **restricted-network, multi-cluster execution** — outbound-only runners, polling VCS, self-contained caching — with an AI-assisted review layer over the top. Terrakube has the longer track record and offers multi-org tenancy for those who want it; Terrapod is deliberately single-org, in line with [HashiCorp's current direction](https://developer.hashicorp.com/validated-patterns/terraform/migrate-terraform-orgs-projects). Pick on that basis.

Licensing: Terrapod is **MPL-2.0** (file-level copyleft, the same license as OpenTofu and the historical Terraform codebase); Terrakube is **Apache-2.0** (permissive) — relevant if you intend to redistribute a modified platform.

## Can Terrapod replace AWX / Ansible Tower too, or only Terraform Cloud?

Both — and the combination is the point, rather than two products sharing a
repository. Terrapod runs Ansible playbooks as a **configure** operation on the
same workspace that runs plan and apply: one RBAC model, one policy and audit
trail, one runner fleet, and an inventory declared as code.

The options for the Ansible half, described neutrally:

| Tool | What it is | Execution model | Notes |
|---|---|---|---|
| **Terrapod** | A TACOS platform that also runs playbooks, as a `configure` operation on the same workspace | Its own **outbound-only** runners on Kubernetes; playbooks run inside execution-environment container images | Inventory declared as code from the program that provisioned the hosts; one RBAC/policy/audit model shared with plan and apply. No launch-time survey form and no workflow graph — workspace variables, the service catalog's typed inputs and cross-workspace run triggers cover that ground differently. MPL-2.0. |
| **AWX** | The upstream open-source project that Red Hat Ansible Automation Platform is built from | Its own execution nodes, running playbooks inside execution-environment container images | Job templates, static and plugin-based dynamic inventories, surveys, workflows, credentials, and RBAC with organizations and teams. Apache-2.0. |
| **Red Hat Ansible Automation Platform** | The commercial, supported product built on that upstream | Vendor-supported; self-hosted or cloud | Subscription-licensed, with certified content and vendor support. Worth evaluating if a supported product is what you need. |
| **Semaphore UI** | A lightweight open-source web UI and scheduler for running playbooks | Runs `ansible-playbook` from its own server | A much smaller surface, and correspondingly easy to run — a UI over playbooks rather than a governance platform. |
| **Plain `ansible-playbook` in CI** | Playbooks as a pipeline step | Your existing CI runners | No inventory model, and no run history beyond pipeline logs; access control is whatever your CI gives you. |

**The two halves are converging, and the honest claim is narrower than "no
overlap".** Spacelift runs Ansible playbooks against an inventory — including a
dynamic `aws_ec2` inventory — with a plan-then-confirm flow, and env0 has an
Ansible template type. So the commercial TACOS platforms are not absent from
the second table's territory, and an earlier version of this paragraph said
they were.

What still differs is the *shape* of the plan. Those flows are `--check`-based,
and `--check` is not a plan: it needs connectivity to every host, it is not a
saved artefact, and a module that does not implement it reports nothing. The
Ansible controllers, for their part, do not hold Terraform state, serve the
`cloud`-block CLI surface or run a module registry. Terrapod is the one entry in both, which is what it is
*for* — not a claim that it does either half better than a tool built only for
that half. On the Ansible side in particular, AWX has years of production use, a
large ecosystem of collections and integrations around it, and a feature surface
Terrapod does not match.

### What having both halves actually buys you

Two things, and both are already built:

**Configure what you just created, in one run.** Terraform, OpenTofu or Pulumi
creates the infrastructure through the cloud API; Ansible configures it; and it
is **one run** with one approval and one audit record, not two systems wired
together by a pipeline. `configure-after-apply` on a workspace makes every apply
carry its own configure on that same run, and the inventory is re-resolved at the
hand-over from apply to configure, so it sees what the apply just created. See
[Running a configure](ansible-configure.md).

**An inventory declared from live cloud data, and reviewable in a plan.** An
inventory plugin discovers hosts by running code at execution time and shows you
the result afterwards. Terrapod's inventory is **declared** instead — a
`data "aws_instances"` lookup feeding `terrapod_inventory_host`, `_host_var` and
`_host_group` resources — so the same host set is versioned, diffable, and
visible **in a plan before it is adopted**. The platform source *is* dynamic
inventory, with a review step in front of it. That needs both halves in one
product, which is why it is the clearest thing the combination gives you. See
[Ansible inventory](ansible-inventory.md).

## When is Terrapod the right choice?

- **You need air-gapped / firewall-friendly execution.** Terrapod's runners
  connect **outbound only** (SSE) and create Kubernetes Jobs locally, so the
  control plane needs **no inbound reach** into your execution clusters. VCS is
  **polling-first** (webhooks optional), so it works with **no inbound webhooks**.
  A pull-through provider mirror + CLI binary cache (with an air-gap *sealed mode*)
  mean runners need **no upstream internet** for cached platforms. The API itself
  does need outbound access to fill those caches, but it can be pointed entirely at
  internal mirrors and through a forward proxy. See
  [Split-networking / network-isolated deployments](deployment-network-isolation.md).
- **You need to be able to say what your runs executed, and on whose signature.**
  Every cached binary, provider archive and platform tool is verified before it is
  served or executed — `verify` defaults to `signature` and is **fail-closed** — and
  an [artifact ledger](supply-chain-verification.md#the-artifact-ledger-what-ran-and-who-vouched-for-it)
  keeps a row per admitted artifact, keyed on digest, recording who vouched for it
  plus an SBOM and the vulnerabilities matched against it. Verification holds
  **end-to-end in a sealed install**: the runner fetches the signed manifest from
  Terrapod, not upstream. Sealing governs what can enter rather than what is already
  cached, so the vetting belongs before the seal. See
  [Supply-chain verification](supply-chain-verification.md).
- **You use Terragrunt.** A per-workspace flag runs agent-mode runs under
  `terragrunt` while Terrapod keeps owning state and the run lifecycle. See
  [Terragrunt](terragrunt.md).
- **You're standardizing on OpenTofu.** `tofu` is a first-class execution backend,
  not an afterthought.
- **You want the least migration friction from Terraform Cloud/Enterprise.** The
  `cloud` block just repoints; developers keep their workflow.
- **You have a mixed / fragmented estate.** Different teams on Terraform,
  OpenTofu, and Terragrunt; some driving runs from the CLI, some from VCS; some
  coming off TFE, some off Atlantis, some off plain CI. Terrapod is deliberately
  **unopinionated** — engine, version, and workflow are chosen **per workspace** —
  so you consolidate onto one control plane **without first standardising
  everyone** on the same tool. See [Migration](migration.md).
- **Your code doesn't live in one tidy shape.** Monorepos (autodiscovery
  auto-creates a workspace per directory), dedicated one-repo-per-workspace, and
  **mixed repos** where Terraform is one folder beside app code and Helm charts
  are all first-class — a `working-directory` / `trigger-prefixes` scope means
  only changes to the Terraform subtree trigger runs, and the fetch is narrowed
  to that subtree. See [Autodiscovery](autodiscovery.md).
- **Your workspaces aren't all the same size.** Each workspace sets its own
  runner **CPU and memory** (Kubernetes requests; limits auto-computed at 2×),
  snapshotted per run — a tiny workspace runs in a fraction of a CPU while a
  large, provider-heavy one gets several GB, instead of every run sharing one
  fixed worker size sized for the worst case. An OOM-killed run even reports the
  peak memory it reached and the exact value to raise before retrying. See
  [Per-workspace resources](architecture.md#per-workspace-resources).
- **You want AI-assisted plan review**, OPA policy-as-code, drift detection, or a
  no-code self-service catalog — built in, disabled-by-default where relevant.

## What are the trade-offs / who should look elsewhere?

Honest guidance (and good faith to our peers):

- **You need multi-organization tenancy with teams.** Terrapod is **single-org by
  deliberate design** (label-based RBAC instead) — if you need several named
  organizations behind one endpoint, **Terrakube** offers that.
- **You want the most mature project with the largest community today.**
  **Terrakube** has a longer track record.
- **You want to run execution inside your existing CI with zero extra compute.**
  **Digger** is purpose-built for that.
- **You want a fully managed SaaS with a free tier** and no self-hosting.
  **Scalr / Spacelift / env0** are worth evaluating.

## Getting started (evaluate in one command)

```zsh
make eval        # spins up a throwaway kind/k3d cluster with a complete Terrapod
                 # (chart-managed Postgres + Redis, filesystem storage, local admin)
make eval-down   # tears it down
```

For a real deployment, install the Helm chart on any Kubernetes cluster — see
[Getting started](getting-started.md). Then point an existing `cloud {}` block at
your Terrapod hostname and run `terraform`/`tofu` plan/apply as usual.

## See also

- [Why Terrapod / design focus](index.md#why-terrapod)
- [Architecture](architecture.md) · [Runners & agent execution](runners.md)
- [Migrating from TFE / HCP Terraform / Atlantis](migration.md)
- [FAQ](faq.md)
- Full, neutral **Terrapod vs Terrakube** comparison: [above](#terrapod-and-terrakube-head-to-head)
