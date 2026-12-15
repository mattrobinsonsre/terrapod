# Terrapod

[![CI](https://github.com/mattrobinsonsre/terrapod/actions/workflows/ci.yml/badge.svg)](https://github.com/mattrobinsonsre/terrapod/actions/workflows/ci.yml)
[![License: MPL 2.0](https://img.shields.io/badge/License-MPL%202.0-brightgreen.svg)](LICENSE)
<!-- filter=v* is load-bearing: this repo also publishes Checkov builds as releases,
     tagged bare (3.4.14) rather than v-prefixed. sort=semver picks the highest
     NUMBER, so Checkov's 3.x outranked Terrapod's 1.x/2.x and the badge showed
     Checkov's version. Terrapod's releases are all v-prefixed and Checkov's are
     not, so the filter separates them exactly. The badge includes pre-releases, so
     while 2.0 is unreleased it may show a 2.0 tag rather than the stable line. -->
[![Latest release](https://img.shields.io/github/v/release/mattrobinsonsre/terrapod?sort=semver&include_prereleases&filter=v*&label=release)](https://github.com/mattrobinsonsre/terrapod/releases/latest)

**A free, open-source alternative to Terraform Enterprise — on your own Kubernetes,
and it works where your network doesn't.**

Terrapod adds what the bare `terraform` and `tofu` CLIs leave out: shared state with
locking, a review step before anything applies, and permissions that are enforced. A
private registry, OPA policy, cost estimates and an audit trail come with it. It
speaks the API the CLIs already use, so moving a workspace across is two lines in
your `cloud` block: the hostname, and `organization = "default"`. Nothing in your
configuration changes.

Runners dial *out*. Terrapod polls VCS; nothing has to reach in with a webhook. Every
dependency a run needs comes through a cache you can seal. An isolated VPC, another
region, on-prem, an air-gapped execution cluster — all ordinary deployments.

277 releases since March 2026, built by a small core team. There is no CLA, so
contributors keep their copyright and nobody can relicense this out from under you.

![A Terrapod run overview: six cards showing changes, monthly cost, AI risk, policy result, security scan and runner resources](docs/images/run-detail.png)

*Everything a reviewer needs before approving a change, on one screen. The AI cards
are optional and off by default. [See below](#about-that-ai-card).*

## Try it in one command

You'll need Docker, `kubectl`, `helm`, `make`, and either
[kind](https://kind.sigs.k8s.io/) or [k3d](https://k3d.io/). Then:

```sh
git clone https://github.com/mattrobinsonsre/terrapod && cd terrapod
make eval
```

A throwaway cluster comes up with the whole stack on it, seeded with a workspace and
a finished plan, so you land on a populated UI instead of an empty list. No cloud
account. Open <http://localhost:8080> and log in as `admin` / `terrapod`.

Budget 5–10 minutes and 4 GB of free memory. `make eval` holds a port-forward and
never returns; `make eval-down` from a second terminal cleans up.

One caveat worth reading before you blame the software. `make eval` installs the
chart *from your clone* against released images, and the two are versioned
independently. The images default to `latest`, which is currently the 2.0 release
candidate, so you get 2.0 images whichever branch you cloned. Set `TERRAPOD_VERSION`
to pin them to a release that matches.

![Signing in, the workspace list, and a completed run showing its changes, monthly cost, AI risk verdict, policy result and security scan](docs/images/eval-demo.gif)

## Why Terrapod

Most of this category assumes the control plane can reach the thing it manages.
Terrapod assumes the opposite. Runners connect outbound and create their own
Kubernetes Jobs, so nothing needs a route back in to the cluster doing the work.
Providers, engine binaries, container images and language packages all resolve
through a pull-through cache that can be sealed shut.

The control plane itself still needs an outbound path to fill those caches. An
internal mirror or a forward proxy both work, and
[network isolation](docs/deployment-network-isolation.md) is honest about exactly
where that line falls.

**Nothing long-lived to leak.** Runs reach AWS, Azure and GCP through Kubernetes
workload identity. There are no cloud keys to rotate, or to find in a backup two
years later. Static credentials in a workspace variable still work if you want them.

**One system, not five.** The private module and provider registry, an OCI container
registry, cost estimation, OPA policy and misconfiguration scanning are already here,
on the same auth and storage as everything else. Cost estimates come from a pricesheet
Terrapod generates itself, which is why there is no third-party service to sign up
for and no egress to a pricing API.

**Permissions that hold.** "May plan but never apply" is a capability on a role, not
a convention people respect. An admin creates and labels an agent pool or a VCS
connection once; after that a team creates its own workspaces against them, with no
admin in the loop per workspace.

**It works on a phone.** The whole UI, at phone width. Tables become cards and tabs
become a picker; destructive actions ask twice on touch. A CI job runs the suite at a
phone viewport on every pull request.

MPL-2.0, the same licence as OpenTofu. There is no paid tier.

![The workspace list](docs/images/workspaces.png)

## About that AI card

Terrapod can summarise a plan, assess its risk, explain a failure and answer
questions about a run. It is off by default, and it is the only part of Terrapod
that sends your plan content to somebody else's model. Terrapod is not zero-egress
without it — it polls VCS, fills its caches and talks to your IdP — but none of that
carries what your infrastructure looks like.

Switch it on and you choose the model. Bedrock, OpenAI, Anthropic, Gemini and Azure
OpenAI all work. So does a self-hosted vLLM, or any OpenAI-compatible gateway in your
own cluster, which keeps plan content inside your boundary.
[AI plan summary](docs/ai-plan-summary.md) has the configuration.

![An AI plan summary explaining why an ECS service must be replaced rather than updated, citing the immutable fields responsible](docs/images/run-ai-analysis.png)

*Reading the plan, not a template: it works out that `launch_type` and
`scheduling_strategy` are immutable, which is why the service is replaced.*

## Coming from Terraform Enterprise or HCP Terraform?

CLI runs and CI/CD pipelines usually move across untouched. Four things differ, and
they are structural: you host it; state and secrets never leave your boundary; policy
is OPA/Rego, not Sentinel; and there is one organization, by design.

On cost, the two are not the same kind of thing: Terraform Enterprise is proprietary
and HCP Terraform bills by resources under management, where Terrapod is MPL-2.0 and
free at any size. Confirm current HCP terms with HashiCorp before you build a business
case on them.

[`terrapod-migrate`](docs/migration.md) runs dry-first and is reversible. It previews
everything it would create — workspaces, variables and variable sets, VCS
connections, state files with serial and lineage preserved, run triggers,
notifications, agent pools, signing keys — and you apply only after reading that
preview. Verify parity, and roll back if it isn't right.

Leaving is cheap, which is worth knowing before you arrive. State is ordinary
Terraform state in your own object storage, recoverable
[without Terrapod running at all](docs/disaster-recovery.md). The `cloud` block that
points here points somewhere else just as easily.

## Installing it properly

`make eval` is for evaluating. A real deployment is one Helm release:

```sh
helm install terrapod oci://ghcr.io/mattrobinsonsre/terrapod \
  --namespace terrapod --create-namespace \
  --values your-values.yaml
```

Every release image is keyless-signed with cosign and carries an SBOM and SLSA build
provenance; the chart is signed too. Verify an image with `cosign verify` or
`gh attestation verify` before it reaches your cluster.

See [getting started](docs/getting-started.md) for the values you actually need,
[deployment](docs/deployment.md) for storage backends and scaling, and the
[production checklist](docs/production-checklist.md) before go-live.

## Is it for you?

Three things rule Terrapod out for some teams, and a fourth worth weighing:

- **Kubernetes is the only deployment target.** No VM or compose install, and there
  won't be one. One Helm release onto a single-node [k3s](https://k3s.io/) VM is
  enough to start.
- **One organization, by design.** The deployment is the tenant boundary. Run an
  instance per tenant, and use labels to segment inside one. There is a longer
  [explanation of the choice](docs/architecture.md#why-a-single-organization).
- **The TFE API compatibility covers the slice the CLI uses.** That is the `cloud`
  backend, `terraform login` and the registry protocols. Automation written against
  the full `go-tfe` surface will find gaps.
- **There is a more mature peer.** [Terrakube](https://terrakube.io/) has the longer
  track record, a larger community and a more permissive licence; on the core
  platform surface the two are at rough parity. If multi-org tenancy or project
  maturity decides it for you, evaluate Terrakube —
  [the head-to-head](docs/alternatives.md#terrapod-and-terrakube-head-to-head) is
  deliberately neutral.

See [known limitations](docs/known-limitations.md) for the full list, and the
[FAQ](docs/faq.md) for everything else.

## Which version

The stable line is **1.11.x**, which is what `helm install` gives you. **2.0 is in
pre-release**; it extends the same workspace, RBAC and audit model to Pulumi programs
and Ansible playbooks.

On the 1.x line, six surfaces carry a SemVer promise, each pinned by a committed
snapshot that fails CI on a breaking change: HTTP routes, response attributes, the
runner wire protocol, config keys, Helm values and the database schema. See
[versioning & support](docs/versioning-and-support.md).

## Running it in production

The control plane runs multi-replica with no leader election; any replica does any
job. A workspace routes to several agent pools, which absorbs the loss of a pool or a
whole region's execution capacity with no failover step to get wrong. The database is
a warm leader/follower pair that can span regions or clouds. Failover there is a
deliberate human act: you move DNS. Terrapod never votes, so it cannot split-brain
your state.

The API, web, listener and runner pods all run non-root with a read-only root
filesystem, every capability dropped and a seccomp profile. That includes the Job
that executes your plan.

- [Architecture](docs/architecture.md) — components, the runner model, storage, auth flows
- [High availability](docs/high-availability.md) — the mechanism, and what needs a human
- [Security hardening](docs/security-hardening.md) — the posture, and how to tighten it
- [API reference](docs/api-reference.md) — every endpoint, with examples
- [Authentication](docs/authentication.md) — OIDC, SAML, `terraform login`, API tokens
- [Upgrading to 2.0](docs/upgrading-to-2.0.md) — what needs an edit, and what doesn't break

See [docs/index.md](docs/index.md) for the full index, or [llms.txt](llms.txt) for the
machine-readable version.

## Contributing

Contributions are very welcome, AI-assisted ones included. The platform core is
Python, and there is no CLA to sign.

Start with an issue, branch from `main`, run the checks for whatever you touched, and
open a pull request referencing that issue. [CONTRIBUTING.md](CONTRIBUTING.md) has the
detail; [AGENTS.md](AGENTS.md) has the architecture and conventions, and is the file
to point an AI assistant at. [SECURITY.md](SECURITY.md) covers disclosure.

[`good first issue`](https://github.com/mattrobinsonsre/terrapod/labels/good%20first%20issue)
and [`help wanted`](https://github.com/mattrobinsonsre/terrapod/labels/help%20wanted)
are the places to start.

We're a small core team from site-reliability and platform engineering.
[@mattrobinsonsre](https://github.com/mattrobinsonsre) leads the project;
[@karl0r](https://github.com/karl0r) and [@mhempstock](https://github.com/mhempstock)
maintain it. We'd like more hands.

## Licence and trademarks

[MPL-2.0](LICENSE). The copyleft is file-level and attaches to modifications of
Terrapod's own files that you distribute. There is no network-use trigger, so you
don't have to disclose anything you've written.

Terrapod is not affiliated with, endorsed by, or a product of HashiCorp, Inc. or IBM.
Terraform and Vault are trademarks of HashiCorp, Inc. OpenTofu and OpenBao are
projects of the Linux Foundation.
