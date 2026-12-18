# MCP server (`terrapod-mcp`) — drive Terrapod from an AI agent

Terrapod ships an official **MCP (Model Context Protocol) server** so an
MCP-capable agent — Claude Code / Desktop, Cursor, and others — can drive a
Terrapod instance through curated, RBAC-checked tools. The philosophy: Terrapod
is the **safe, governed hands your agent drives**, not itself an agent. You keep
the platform's guardrails (per-user RBAC, the gated run lifecycle, OPA policy);
the agent gets typed tools to observe and act.

`terrapod-mcp` is a **local stdio binary** the agent spawns on your workstation.
It is an ordinary API client — outbound HTTPS only, authenticated with the
**`tofu login` token you already hold**, holding no privileged access. There is
no in-cluster or shared/remote server to deploy.

## Install

`terrapod-mcp` ships as a signed release archive on every Terrapod release —
Linux/Windows (amd64 + arm64) and a universal macOS binary — attached to the
[GitHub Release](https://github.com/mattrobinsonsre/terrapod/releases) alongside
the provider and the other CLIs. Download the archive for your platform, verify
it against the `terrapod-mcp_<version>_SHA256SUMS` (signed with the project GPG
key), and drop the `terrapod-mcp` binary somewhere on your `PATH`.

Or build from source. **`go install` cannot work here** and this is structural rather
than a missing tag: `mcp/` is its own Go module and its `go.mod` carries `replace`
directives pointing at the sibling `go-terrapod` and `query` modules in this repository,
which `go install` refuses outright. Clone and build instead:

```sh
git clone https://github.com/mattrobinsonsre/terrapod
cd terrapod/mcp
go build -o terrapod-mcp ./cmd/terrapod-mcp
```

A source build reports its version as `dev`; the release archives carry the real one.
Prefer the published archive above unless you are building a change.

## Quick start

### 1. Log in (once per instance)

```sh
tofu login terrapod.example.com      # or: terraform login terrapod.example.com
```

This writes a host-keyed token to `~/.terraform.d/credentials.tfrc.json` — the
same file `terrapod-publish` and the `cloud` backend use. `terrapod-mcp` reads
the token for its `--host`.

### 2. Add the server to your agent

Register one server **per Terrapod instance** with a friendly name. Example for
Claude Code (`~/.claude.json` / project MCP config) or any client that speaks
the standard MCP server-config shape:

```jsonc
{
  "mcpServers": {
    "terrapod-prod": {
      "command": "terrapod-mcp",
      "args": ["--host", "terrapod.example.com", "--name", "terrapod-prod", "--env-hint", "prod"]
    },
    "terrapod-dev": {
      "command": "terrapod-mcp",
      "args": ["--host", "terrapod.dev.example.com", "--name", "terrapod-dev", "--env-hint", "dev"]
    }
  }
}
```

**One server per instance is the safe default.** MCP clients namespace tools per
server, so the agent gets two clearly-labelled tool sets, each reading only its
own host's token. A server bound to dev holds no prod token or host — the agent
**literally cannot touch prod from the dev server**. The `--env-hint prod` makes
destructive-action guidance louder on production.

### 3. Ask your agent

> "List my workspaces on terrapod-prod and show the latest run for `app-prod`."
> "Queue a plan on `app-prod`, then summarise what it will change."

## Auth resolution

In order: `--token` → `$TERRAPOD_TOKEN` (headless/CI) →
`~/.terraform.d/credentials.tfrc.json` for `--host`. Tokens are long-lived,
DB-backed API tokens with a fixed max TTL — **there is no silent refresh**. When
one expires, a tool returns an actionable error the agent relays: *"run
`tofu login <host>` and retry."* An RBAC denial is reported distinctly (re-login
won't help — an admin must grant the capability).

## Flags

| Flag | Purpose |
|---|---|
| `--host` | Terrapod instance hostname (required); also the credentials-file key. |
| `--name` | Friendly server name (e.g. `terrapod-prod`). |
| `--token` | Explicit token (else env / credentials file). |
| `--env-hint` | `prod` / `dev` — louder destructive-op guidance. |
| `--skip-tls-verify` | Skip TLS verification (local/dev only). |
| `--version` | Print version and exit. |

## Tools

Every tool is namespaced `terrapod_*` and carries a safety annotation
(read-only vs destructive) so your MCP host can confirm before mutations.

### Observe (read-only) — ground and diagnose

| Tool | What it does |
|---|---|
| `terrapod_workspace_list` | List workspaces with status, execution mode, lock, drift, labels, and each one's newest run — its status, kind, whether it is a destroy, and the actions offered on it — so an agent can see what is actionable without reading every workspace in turn. Takes an `engine` filter — narrow with it before anything that assumes one engine. |
| `terrapod_workspace_get` | One workspace by id or name — full config + status. |
| `terrapod_run_list` | Recent runs for a workspace (status, `run_kind`, plan-only/destroy, has-changes). `run_kind` says in one word what each run IS — `plan_apply`, `configure` (an ansible configure and nothing else) or `full` (an apply followed by a configure) — so a kind need not be derived from the configure flags. |
| `terrapod_run_queue` | Why a run has not started: the deployment queue oldest-first with each run's position, plus pending and running counts. Terraform/OpenTofu only. |
| `terrapod_run_get` | One run's full status incl. Terrapod-native detail (has-changes, drift, resource profile, permitted actions). |
| `terrapod_run_plan_json` | What a plan will do, from its structured JSON plan (`tofu show -json`). The default `view: changes` is compact, usually a few KB: tofu's add/change/destroy counts plus each resource the plan acts on, with only the attributes that change, sensitive values redacted. Narrow it with `address` (prefix or glob) and `actions`; page with `start`/`limit`. `view: full` returns the whole document, paged by `offset` once it is larger than `max_bytes` — often megabytes; sensitive values are redacted in both views (GHSA-3g53-5gw3-hh42). Needs `state:read` on the workspace (the `plan` tier, as raw state download does) since 2.0; a read-only principal is refused. |
| `terrapod_run_logs` | The plan or apply LOG — the terraform/tofu output, i.e. *why* a run failed rather than merely that it did. Returns the end of the log by default (a failure is reported last, and an apply log can be megabytes), ANSI stripped; `offset` pages further back. For a `configure` run, read `terrapod_run_host_results` first: the per-host table says *which* hosts failed far faster than reading an interleaved Ansible log, and the log then says why. |
| `terrapod_run_host_results` | A **configure** run's outcome per host, which is how an Ansible run reports: one row per host with ok/changed/failures/skipped/rescued/ignored counts and a derived status, plus every failed or unreachable task event. A plan or apply run has no hosts and returns empty. Two things are not what they look like. A host with status `not-reached` has **null** counts — the run targeted it and Ansible never reported on it, which happens under `serial:` with `any_errors_fatal:` because only the batch that ran is reported — so it is **not** a success, and the nulls are what distinguish it from a genuine zero. And `saw_unreachable` is the honest reachability signal rather than the `unreachable` count, because with `ignore_unreachable: true` Ansible reports `unreachable=0, ignored=1` on a host that was in fact unreachable. Reachability is not liveness either: a genuinely dead host still reports `ok` for a task needing no connection, such as a controller-side `debug`, so never present a host's status as a health check. Only failures and unreachables come back as events, so an empty `failure_events` means nothing failed rather than nothing happened — everything else Ansible reported is in the run's host-event stream, which is **not** returned here (it carries every module's whole return value and is gated a tier higher at `state:read`; read it at `GET /api/v1/runs/{id}/host-events/stream`). That stream is under [artifact retention](artifact-retention.md), so on an older run it may be gone while these summary rows remain: a `410` there means retention deleted it, not that the run did nothing. Takes `run_id`. |
| `terrapod_run_cost` | A run's monthly cost estimate — the plan's cost *delta* (projected total, this-run delta, previous, per-resource, unpriced). Data only, no AI. |
| `terrapod_workspace_cost` | A workspace's *current* monthly cost from its latest state — total, per-resource, unpriced, and which state version was priced. Data only, no AI. |
| `terrapod_deleted_workspace_list` | Deleted workspaces whose state is still recoverable — name, when and by whom, how many state versions survive, when the window closes, and whether it has already been restored. Platform admin only. |
| `terrapod_policy_set_list` | The OPA policy sets and how each is scoped — enforcement level, whether it is enabled, its allow/deny rules, and any VCS sync error. What answers "why was this run blocked" and "what governs this workspace". Platform admin only; read-only, because changing a gate that can hold every apply belongs in a plan a person reads. |
| `terrapod_run_policy_checks` | A run's policy checks as the `tofu`/`terraform` CLI sees them: one for its OPA policy sets and one for its security scan, each with status (`passed`, `soft_failed`, `overridden`), whether it can be overridden and whether the caller may, and its output. |
| `terrapod_run_compliance_report` | An audit-ready compliance report for a run, combining OPA policy set evaluations, security scanning (Checkov/Trivy) findings, post-plan decision verdicts, and overall compliance verdict (`COMPLIANT`, `NON_COMPLIANT`, `OVERRIDDEN`, `PENDING_REVIEW`). |
| `terrapod_run_security_scan` | A run's IaC security-scan result (Checkov/Trivy): engine, enforcement level, threshold, outcome, the normalised findings (rule, severity, resource, file:line), and any override. Null when the workspace does not scan. |
| `terrapod_run_ai_policy` | A run's AI policy gate verdict (#1766): the model's allow/deny ruling against the operator's natural-language deny criteria, the reasons it matched (criterion + Terraform address), the summary's risk level, the enforcement level, the outcome and any override. Note `errored` BLOCKS under a mandatory gate rather than passing — the gate fails closed, and `error` distinguishes a spent token budget from a model fault. Null when no verdict is recorded; the meta then says whether the gate is off, the engine is not ruled on (Pulumi), or the verdict has simply not landed yet. |
| `terrapod_workspace_architecture_critique` | The AI architecture critique of a workspace's *deployed* system, from its latest state (the optional `ai_architecture` feature) — unlike a plan summary, which reviews a change. Every finding is grounded in the scanner, the cost engine or the resource graph. |
| `terrapod_role_reach` | Which workspaces a custom RBAC role actually grants on, and why — each match with the label or name rule responsible. Use it before changing a role. |
| `terrapod_resource_access` | The inverse: which roles can reach one resource, with the rule responsible and the capabilities each resolves to. |
| `terrapod_vault_status` | Each configured OpenBao (or HashiCorp Vault) instance's sampled status: reachable, sealed, standby and version from `sys/health`; whether Terrapod can log in, and its token's TTL; which trust store TLS used; and the last resolution failure from any run. Unknown is `null`, never `false`. Never a secret value. Admin or audit. |
| `terrapod_vault_reference_check` | Check an OpenBao/Vault reference, or a stored variable's, without resolving it. It asks the server whether Terrapod may read the path, reading nothing there; for kv-v2 only, it lists key **names** and says which fields the reference needs but are missing. A dynamic engine is never read, because a read mints a credential. Needs `var:write` on the workspace, or admin for a variable set. |
| `terrapod_ha_status` | This deployment's HA posture: the leader/follower pair (in sync, seconds since the last sync, classes still backfilling — read these before a failover) and the in-cluster component health. |
| `terrapod_oidc_audience_defaults` | The deployment-wide [cloud identity](cloud-identity.md) audience **catalogue** that every workspace's `oidc-audiences` override merges over, plus `issuer-enabled`. Read it before writing a workspace's audiences and subtract it: a workspace reports its audiences as the **merged** map, so writing that value back would promote every inherited entry into a permanent override. An empty catalogue and a disabled issuer produce the same symptom and only one is fixed by adding audiences — hence the separate flag. Any authenticated user. |
| `terrapod_oidc_signing_keys` | The OIDC issuer's published signing keys for [per-workspace cloud identity](cloud-identity.md) — each key's `kid`, when it was created, when it starts signing and when it was retired, plus which one signs now. Public key metadata only; no private material. Admin. |
| `terrapod_oidc_grants` | The **inbound** OIDC grants — what a CI workload identity assumes to exchange its own provider's token for a short-lived Terrapod one, and for which roles. The inverse of `terrapod_oidc_signing_keys`: those publish an issuer for a cloud to federate *to*; these are issuers Terrapod accepts tokens *from*. The caller names **one** grant at the exchange and receives exactly its `roles`; nothing is merged across grants, so adding a grant cannot widen a pipeline that already satisfies it. `issuer-declared: false` means the chart no longer declares that issuer, so the grant is inert and every exchange under it is refused. Conditions are ANDed and matched by exact equality, and an absent claim refuses. Admin or audit. |
| `terrapod_oidc_trust_issuers` | The OIDC issuers the Helm chart declares as trust roots for inbound federation — what a grant's `issuer` may name. Read it beside the grants: a grant reporting `issuer-declared: false` is either naming a *withdrawn* issuer or a *mistyped* one, which look identical on the grant and need opposite fixes. The list is chart configuration (`api.config.oidc_trust.issuers`) and cannot be changed through the API. Admin or audit. |
| `terrapod_package_cache_list` | What Terrapod has cached from the six package ecosystems its runs pull through, with per-ecosystem and whole-cache totals. The tool for "why is the configure slow" and "what is filling the object store" — an artifact's **absence** is the finding, because a miss means the run goes to the upstream registry instead. Judge dead weight by `last_accessed_at`, not `cached_at`: that is the field age-based eviction uses, because an artifact every run pulls would otherwise be evicted merely for being old and re-fetched immediately. Totals are aggregated over the whole cache, so they stay correct when the page is short. Reads only; `terrapod_package_cache_delete` and `terrapod_package_cache_evict` below are how an agent acts on what it finds. Read `totals.sealed` first — on a sealed node an eviction is a permanent deletion. Platform admin. |
| `terrapod_vcs_archive_cache_list` | The repository tarballs cached from VCS, with per-repository totals largest-first. `sha` plus `paths_hash` identify one commit's archive for one path-narrowing set (`full` for a whole repository). **Two things behave unlike every other listing.** Paging is a **key cursor**, not a page number — there are no rows behind it, so a page is a walk of object storage and you resume by passing the previous `next_cursor` back as `after`; an empty `next_cursor` means the end. And `totals.truncated` true means the walk hit `totals.scan_limit`, so the counts are a **lower bound** rather than the size of the cache — say so rather than reporting the number. An archive's age is its `last_modified`: it is immutable once written, so there is no last-access time to prefer. Reads only; `terrapod_vcs_archive_delete` and `terrapod_vcs_archive_cache_evict` below are how an agent acts on what it finds. Platform admin. |
| `terrapod_artifact_ledger_get` | One artifact in the artifact ledger: the durable record of everything a runner has been served and who vouched for it. Written at **admission**, so it survives the artifact being evicted — an entry for bytes the cache no longer holds is the point, not an inconsistency. **Takes a digest, not a name**: resolve one with `terrapod_package_cache_list` first. That is the modelling — one set of bytes served under two names is *one* entry carrying both namings, and two artifacts published under one name are *two* entries, which a name cannot address. It answers two **independent** questions, and reading one for the other is the mistake: `attestation` + `verification` are provenance (who vouched, and whether the claim held — `failed` is a finding, `unverified` merely means nothing was checked), while `supply_chain` is contents. A verified artifact can carry a critical finding. Read `supply_chain.state` **before** its counts: all three are zero under `not-inventoried`, which looks exactly like a clean result and means nothing looked. `malicious` is counted apart from `findings` because the two warrant different responses. The CycloneDX document comes only with `include_sbom`; `sbom_omitted` distinguishes withheld from absent. A not-found is itself an answer. Platform admin. |
| `terrapod_autodiscovery_rule_list` | The **workspace** autodiscovery rules — each watches one repository and creates a workspace per directory matching its pattern, as those directories appear. The attribute bag carries every setting a rule stamps on the workspaces it creates, so this is how you find out why a workspace exists. The registry sibling is `terrapod_module_autodiscovery_rule_list`. |
| `terrapod_autodiscovery_rule_get` | One workspace autodiscovery rule in full, including everything it templates onto new workspaces. |
| `terrapod_autodiscovery_rule_preview` | Dry-run a rule: the workspace each matching directory would produce, whether its name is already taken by a hand-made workspace (which the rule will not take over) and whether this rule already created it. Takes a saved `rule_id`, or `attributes` to try a rule that does not exist yet. Creates nothing. |

### Act (gated) — the normal run lifecycle

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_run_create` | destructive | Queue a run — **defaults to plan-only** (safe). Apply-capable runs stay gated (VCS/policy/RBAC). |
| `terrapod_run_apply` | destructive | Confirm a planned run so it applies — changes real infrastructure. Only after explicit user approval. |
| `terrapod_run_discard` | — | Discard a planned run without applying. |
| `terrapod_run_cancel` | — | Cancel a non-terminal run. |
| `terrapod_run_retry` | destructive | Queue a **new** run from a finished one, with the same configuration version and options, and return it. A plan-only run retries as plan-only; an apply-capable run follows the workspace's auto-apply setting, so treat it like an apply. Needs the same permission as queuing that kind of run. Refused on a run that hasn't finished. |
| `terrapod_module_autodiscovery_rule_scan` | — | Register the modules a module autodiscovery rule finds — every candidate, or a subset you pass (preview first): `subdirectories` for a single-repository rule, `selections` (repositories, each with optional subdirectories) for a rule over an org or group. Skips candidates already registered or whose name is taken, and reports them. Creates registry modules; touches no infrastructure. Platform admin only. |
| `terrapod_policy_check_override` | gated | Override a soft-failed policy check (from `terrapod_run_policy_checks`) so the run it holds can proceed: the OPA check overrides every failed policy set, the scan check overrides the scan. Requires the `run:override` capability on the workspace. This bypasses a governance gate — read the output first. |
| `terrapod_run_security_scan_override` | gated | Override a run's blocking IaC security scan so it can proceed despite failed or errored findings; a run held in planning by an enforced scan is re-driven at once. Requires the `run:override` capability on the workspace. This bypasses a security gate — prefer fixing the finding or adding a skip rule. |
| `terrapod_oidc_signing_key_rotate` | destructive | Add a new OIDC issuer signing key and retire the current one. A published trust root cannot be swapped atomically, so the new key is published immediately but only starts signing after `key_propagation_seconds`, and the retired key stays published for `retired_key_grace_seconds`. Rotating twice inside those windows, or with a cloud that caches longer than them, breaks token verification for every federated run — read [the runbook](runbooks.md#rotating-the-oidc-issuer-signing-key) first. Read `terrapod_oidc_signing_keys` before rotating: a rotation is only safe to judge against which key is signing now. Refused (409) when the key is operator-supplied. Platform admin only. |
| `terrapod_oidc_grant_create` | mutating | Create the grant a CI pipeline assumes to exchange its provider's OIDC token for a Terrapod token carrying exactly the roles the grant names. Read `terrapod_oidc_trust_issuers` first — an undeclared issuer is refused rather than created inert. The conditions *are* the control: they are ANDed and exact, so a grant is exactly as narrow as the claims it names, and naming only a claim every pipeline shares lets every one of them assume it. The pipeline passes this grant's `name` at the exchange, so the name is a contract with whoever owns that pipeline. `roles` may name any role, `admin` included -- a pipeline holding it can rewrite this grant, so condition such a grant tightly. `token_ttl_seconds` and `token_max_ttl_seconds` set the minted token's default lifetime and this grant's own ceiling on it, both in seconds; omit either to inherit (one hour, and the deployment maximum). A grant can only ever shorten what the deployment allows — a value above either ceiling is refused, naming the field. Platform admin only. |
| `terrapod_oidc_grant_update` | mutating | Change a grant. `conditions` and `roles` **replace** rather than merge, so sending one condition where the grant had three widens it. `name` is not among the fields this tool changes, and a pipeline names the grant it assumes. Narrowing applies to the next exchange; tokens already minted keep their roles until they expire. The two lifetime fields take a third value the others do not: omitting one leaves it alone, a number sets it, and **0 clears it** back to inheriting — the only way to undo a per-grant lifetime. Prefer `enabled: false` to deleting. Platform admin only. |
| `terrapod_oidc_grant_delete` | destructive | Delete a grant, withdrawing it. A pipeline assuming it right now gets refused on its next attempt, with a message that says only that the token was not accepted — the refusals are deliberately indistinguishable to a caller, so its owner cannot tell a grant was removed. Prefer `enabled: false`, which is reversible and leaves the record. The roles it referenced are untouched. Platform admin only. |
| `terrapod_run_ai_policy_override` | gated | Release a run held by the AI policy gate so it can proceed despite a deny or an unreachable verdict; a run still held in planning is re-driven at once. Requires the `run:override` capability on the workspace. This bypasses a governance gate — read the verdict's reasons first and prefer fixing what they name. Also releases a run held with NO verdict recorded — the summariser never ran, or failed before ruling — which is the case a mandatory gate cannot otherwise escape; that records an explicit no-verdict override rather than a pass. |

### Manage (gated) — shape the estate

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_workspace_create` | — | Create a workspace (name required; execution mode, VCS wiring, agent pool, labels, …). |
| `terrapod_workspace_update` | — | Update a workspace's settings (only the fields you pass change; applies on its next run). Covers **every** settable workspace attribute — see the note below on why that is deliberate rather than incidental, and on what the tool annotation does and does not buy. |
| `terrapod_workspace_delete` | destructive | Delete a workspace + its Terrapod records. Does **not** destroy the tracked infra — queue a destroy run first. Catalog-managed workspaces are refused. Its **state survives** and stays recoverable for the deployment's retention window (default 30 days) via `terrapod_deleted_workspace_restore`, but recovery yields a NEW workspace with a NEW id and is admin-only — so this is reversible-with-effort, not undoable. |
| `terrapod_deleted_workspace_restore` | destructive | Recover a deleted workspace's state into a **new** workspace. Platform admin only. A salvage operation, not an undo: new id, comes back inert (auto-apply and drift off, VCS not re-attached), variables and run history do not return. Refuses a second restore of the same deletion. |
| `terrapod_variable_list` | read-only | List a workspace's variables (sensitive values masked). |
| `terrapod_workspace_varsets` | read-only | The variable sets that apply to a workspace, and how each one came to apply: explicit assignment, `global`, or an assignment rule. |
| `terrapod_variable_set` | — | Upsert a variable by key (terraform or env; `hcl` for non-string values). `apply_only` withholds the variable from a plan, delivering it to an apply **and a configure**; `configure_only` withholds it from an apply as well, delivering it to a configure alone — see the note below. |
| `terrapod_variable_delete` | destructive | Delete a variable by key. |

**`terrapod_variable_set` is an upsert keyed on `key` alone, which bounds what it
can do with the two phase flags.** The flags themselves work:

- `apply_only: true` withholds the variable from a plan and delivers it to an
  apply **and a configure** ([Cloud Identity → Apply-only
  variables](cloud-identity.md#apply-only-variables)). A configure runs the
  repository's playbooks against real hosts, so it is a write with
  apply-equivalent blast radius rather than a speculative read.
- `configure_only: true` withholds it from a plan **and from an apply**,
  delivering it to a configure alone ([Configure-only
  variables](cloud-identity.md#configure-only-variables)) — the fleet's own
  credential, such as an SSH private key to the estate.
- Setting **both** is refused with a `422`, because apply-only already reaches a
  configure.

What the tool cannot express is the **set** — the same key held in more than one
slot, so each phase gets a different value. It looks the key up, finds whichever
row matches first, and updates that one, so a second call with the same key flips
the existing row rather than adding its twin. Declare several slots through the
API, the
[Terraform provider](terraform-provider.md#apply_only-on-the-two-variable-resources)
or the UI; use the tool for the single-row case, where a value is simply not
wanted on plans, or not on applies either.

**Every settable workspace attribute is reachable from `terrapod_workspace_update`**,
and that is deliberate rather than incidental. Four of them — `debug-mode`,
`auto-merge`, `auto-merge-strategy` and `security-scan-enforcement` — were once
withheld on the grounds that an agent flipping them has consequences beyond the
workspace's own configuration. That reasoning does not survive the architecture:
this server is **not an authorization boundary**. It carries your own token and
the API applies RBAC identically whatever the client is, so anything your role
permits you reach through `curl`, the Terraform provider or the UI regardless, and
anything it forbids is refused at every door alike. Withholding a property
protected nobody — it only let an agent read a setting it could not set, which is
an invitation to describe a change it cannot make.

Risk is therefore signalled by **annotation** — `readOnly`, `mutating`,
`destructive` — never by absence. If a setting should not be flipped by anyone,
that is a question about the setting, and the answer belongs in RBAC or in the
feature rather than in which clients can see it.

**Be precise about what the annotation buys here, because an earlier version of
this page was not.** `terrapod_workspace_update` is annotated `mutating`, not
`destructive`, and that is accurate: it writes a workspace record and does not
itself change or destroy infrastructure. But it means a host configured to
confirm only `destructive` calls **will not prompt** before an agent sets
`auto-merge`, `debug-mode` or `security-scan-enforcement` — and those three do
have consequences past the record. `auto-merge` arms Terrapod to merge through
the provider's own API after a successful apply; `debug-mode` keeps a run's
token and decrypted variables alive for inspection; relaxing
`security-scan-enforcement` lowers a gate on later runs. Each tool field says so
in its own description, which is where per-attribute risk can live at all, since
an annotation applies to the whole tool.

So if you want a human in front of those, **configure your MCP host to confirm
`terrapod_workspace_update`** rather than relying on the annotation to single
them out. Annotating the whole tool `destructive` instead would be the blunt
alternative: accurate for nothing it does, and a confirmation prompt on every
workspace rename.

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_autodiscovery_rule_create` | mutating | Create a workspace autodiscovery rule. A standing instruction to create workspaces rather than a one-off, so dry-run it with `terrapod_autodiscovery_rule_preview` first. |
| `terrapod_autodiscovery_rule_update` | mutating | Change a rule. By default the change reaches only workspaces it creates from now on; `propagate` also pushes the settings **this call changes** onto the ones it already created — but only where the workspace still holds the rule's *previous* value. A field someone has since changed by hand is reported under `customised` and **left alone**, so propagation cannot clobber a deliberate local change. `dry_run` gives the same report without persisting anything. |
| `terrapod_autodiscovery_rule_scan` | mutating | Scan the repository now and **create** the workspaces it finds. Reports newly created ones only, so zero on an already-materialised rule is success. Runs even on a disabled rule, deliberately. |
| `terrapod_autodiscovery_rule_delete` | destructive | Delete a rule. The workspaces it created are **left in place** — this stops it making more, it does not remove what it has made. |

### Ground (read-only) — write correct config against *your* estate

| Tool | What it does |
|---|---|
| `terrapod_registry_module_list` | List the private registry modules published here (name, provider, VCS, status). |
| `terrapod_registry_module_get` | One module by name + provider — source, status, owner, labels. |
| `terrapod_registry_module_interface` | A module version's **inputs + outputs** — the exact surface to author a correct `module` block against it, instead of guessing variable names. `interface-error` is present when the module could not be parsed, so empty inputs are not "no variables". |
| `terrapod_module_autodiscovery_rule_list` | The module autodiscovery rules — each names a repository, an org or group, or a repository-name pattern (`target-kind`), which directories count as modules (a glob pattern and ignore paths) and how they are named, and any `last-error`. Platform admin only. |
| `terrapod_module_autodiscovery_rule_preview` | What a rule finds now: each module directory (root and submodules) with its repository, the name and provider it would get, the module already registered from it, and whether its name is taken. A rule over an org or group is served from what the last poll found, a page of repositories at a time (`page_number`, `page_size`), or reads one `repository` live. Registers nothing. Platform admin only. |
| `terrapod_module_autodiscovery_rule_repositories` | The repositories a rule looks at, each with its status (active, archived, empty, no-branch, out-of-scope, covered, error), origin (baseline or new), candidates, last skips, previous paths and last error; filter by `status`, paged (default 50). Use it to see why a repository registered nothing. Platform admin only. |
| `terrapod_catalog_item_interface` | A service-catalog item's module interface — the **inputs + outputs** of the module version the item resolves to (its pin, or the latest uploaded version). Needs catalog read on the item. Its pair is `terrapod_catalog_item_form` below: this is the module's whole surface, the form is the curated subset a provisioner fills in. Sensitive/hidden input defaults, choices and descriptions are redacted, while non-sensitive defaults for the resolved version may be returned. Ordinary catalog item list/show omit **all authored** defaults and choices because a version pin can change sensitivity. This tool does not request the platform-admin authoring opt-in, and catalog read is not permission to fetch the raw registry module archive or protected workspace configuration archives. |
| `terrapod_registry_provider_list` | List the private registry providers published here. |
| `terrapod_registry_provider_get` | One provider by name — namespace, owner, labels. |
| `terrapod_storage_locations` | The named [storage locations](api-reference.md#get-apiv1storagelocations) this deployment has, so a workspace can be pointed at one — read it **before** setting `storage_location` with `terrapod_workspace_create`, because the server refuses a name it has not been configured with and the set is deployment configuration an agent cannot otherwise discover. Three things that otherwise cost a 422. **`storage_location` is set at create and cannot be changed afterwards** — the update path refuses any value differing from the stored one, so offer the choice when creating and treat it as read-only on an existing workspace; moving a workspace's data between locations is not something this API does. **`default` is not a location** and must never be sent: it is the *absence* of one, the server refuses the literal string, and it does not appear in the list — to use the deployment's main store, omit the attribute or send null. **An empty list is a real and ordinary answer**, meaning a single object store, which is the default configuration: there is no choice to offer and `storage_location` should be left unset, so do not report it as a failure or a missing feature. Each entry carries only `name` and `backend` (s3, azure or gcs); a location's bucket, region, endpoint and credentials are deployment configuration and are deliberately not exposed. A location governs where that workspace's **own** objects live — state, plans, logs, configuration versions, inventory — while registry artifacts, caches and backups stay on the default store, being keyed by repository or digest rather than by workspace. Any authenticated user. |
| `terrapod_ansible_execution_environments` | The [Ansible execution environments](runners.md#choosing-an-execution-environment) this deployment can run — read it **before** setting `ansible_version` or `ansible_execution_environment` with `terrapod_workspace_create`/`terrapod_workspace_update`, because the server refuses a value it cannot run and the acceptable set is not static. Two kinds come back together and the precedence between them is **not** symmetric: a `built-in` entry is one ansible-core **line** (`2.21`) whose image Terrapod builds and republishes, selected by `ansible-version`; an `operator` entry is an image the operator added under a `label`, selected by `ansible_execution_environment`, and it **overrides `ansible_version` entirely** — so a workspace carrying a label ignores its line, and setting a line on such a workspace changes nothing about what runs. Each entry carries the `image` reference a run would execute in, resolved by the server's own resolver, so it cannot drift from what actually runs. **Read `listing` before drawing any conclusion from an empty list:** the built-in set is read from a container registry, so `complete` means the registry answered and an absent line genuinely does not exist, while `unknown` means the set could not be determined — and in that state the server **accepts** any line rather than refusing one it cannot confirm, because refusing would make an ordinary workspace edit depend on registry reachability. So an empty list with `complete` is a real answer (every line will be refused); an empty list with `unknown` means nothing at all. Operator entries are authoritative either way: they come from the deployment's own configuration, not from a registry. Any authenticated user. Not to be confused with the identically-named `terrapod_ansible_execution_environments` **data source** in the [Terraform provider](terraform-provider.md), which answers the same question in HCL. |

### Inventory (gated) — build and read an ansible inventory

A workspace's [ansible inventory](ansible-inventory.md) as the structures ansible
has: hosts, groups, the memberships and nestings between them, and variables on a
host, a group or the inventory. Each row is addressable by its typed id, and
these tools **write** as well as read — a row an agent creates that a
configuration later claims collides with a `409`, and the practitioner imports
it, which is how every other Terraform-managed thing behaves.

The inventory's **roots and defaults** — where the Ansible configuration lives,
which inventory sources to read, the default playbook and limit, and whether the
declared rows take part at all — are **workspace attributes**, so they are read
and written through the workspace tools rather than through an inventory tool of
their own. Whether a workspace has a configure operation at all is a boolean of
its own, `configure-enabled`, which defaults to `false` — so a workspace with no
Ansible is the ordinary default rather than a problem, and
`config-directory` is just a path (`""` being the configuration version's root).

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_inventory_list` | read-only | A workspace's hosts, groups and the variables under `all`, each carrying counts rather than the rows themselves. |
| `terrapod_inventory_detail` | read-only | One host or group with its variables and links, and for a host its approved SSH host keys **with their ids**. Dispatches on the typed id prefix, so there is no `kind` argument to get wrong. |
| `terrapod_inventory_resolved` | read-only | The merged resolution — every host with its variables, each group's **direct** membership, and the nesting. An optional `limit` is expanded by ansible itself, **through** the nesting, which is the authoritative "what would this target". |
| `terrapod_inventory_host_declare` | — | Declare a host. |
| `terrapod_inventory_group_declare` | — | Declare a group. `all` and `ungrouped` are refused: ansible derives both. |
| `terrapod_inventory_link` | — | A membership (host in group) or a nesting (group in group). |
| `terrapod_inventory_var_set` | — | Set a variable on a host, on a group, or on the inventory (`group_vars/all`). |
| `terrapod_inventory_host_keys` | read-only | Every approved SSH host key in a workspace, keyed by host **name** — the same key `terrapod_inventory_resolved` uses, so the two read side by side: what a configure would target, and what each of those hosts is trusted to present. Carries no ids; `terrapod_inventory_detail` does. |
| `terrapod_inventory_host_key_declare` | — | Declare one key a host is approved to present. Idempotent: declaring a key the host already has sets its marker, so "this key, revoked" is sayable without knowing what is there. |
| `terrapod_inventory_host_key_mark` | — | Set or clear one key's marker by id — the only mutable thing about a key, since the algorithm and the blob are its identity. Omitting the marker **clears** it. |
| `terrapod_inventory_remove` | destructive | Remove any row by its typed id. A host takes its memberships, its variables **and its approved host keys** with it; a group takes its memberships, nestings and variables. To retire a host key, prefer marking it `revoked` — the entry stays declared and the key is refused, where removing it leaves the key merely unknown. |

### Service catalog (gated) — publish items and provision from them

The [service catalog](service-catalog.md) has its three objects: **provider
templates** (the parameterised `provider` blocks an administrator writes once),
**catalog items** (a blessed designation over a registry module, narrowing it to
a pinned version, permitted agent pools and a curated input form), and
**instances** (the catalog-managed workspaces a user provisions from an item
without writing any Terraform).

The permission axis is its own — catalog `read`, `use` and `admin`, plus platform
admin for publishing — so a workspace grant answers none of it, and each tool
says which it needs. The whole surface answers `404` when the deployment has the
catalog feature off, which is not the same as "there are no items".

**Confirm an instance's run with `terrapod_catalog_instance_confirm`, not
`terrapod_run_apply`.** An instance's workspace is clamped: every
non-platform-admin grant on it is capped at read, including for the person who
provisioned it, so the workspace run API refuses them and the catalog surface is
the instance's control plane. The one capability exempt from the clamp is
`inventory:write`, so a provisioner may edit the instance's ansible inventory
rows — though the module declares them, so an apply reverts a hand-edited row.

An item may also declare the **Ansible half** of what it provisions, as two
independent fields: `configure_enabled` says *whether* the provisioned workspace
has a configure operation (default `false`), and `ansible_directory` says *which
subdirectory of the module* holds it. The path does not carry "off" in its
emptiness — `configure_enabled` true with no directory is refused `422` — which
is the same correction the workspace's own `config-directory` needed. At
provision that subtree is **copied** into the generated configuration version at
the same relative path (not referenced from it: a composite run's configure Job
re-fetches the configuration version and never runs `init`), and becomes the
workspace's `config-directory` alongside the item's `default_playbook`,
`default_limit` and `hard_limit`.

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_catalog_item_list` | read-only | The catalog items published here, each with its module, version pin, permitted pools, form overrides and Ansible half. Only the items you have catalog read on. |
| `terrapod_catalog_item_get` | read-only | One item by id. `default-version-pin` empty means it **floats** to the module's latest uploaded version; `allowed-agent-pool-ids` null means any pool you can assign while an empty list permits none; `enabled: false` is published-but-refusing-to-provision. |
| `terrapod_catalog_item_form` | read-only | The provision **form** — the fields a provisioner fills in, which is the curated subset of the module's inputs plus every provider-template parameter, each with its type, whether it is required, its default and any closed list of permitted values. Build `input_values` from this: provisioning refuses an input that is not on it. Hidden inputs are absent by design, their fixed value wired for you. |
| `terrapod_catalog_item_create` | — | Publish an item over a registry module, including a **self-contained** one (`self_contained`, which requires `execution_backend_constraints` and refuses provider templates). Platform admin only. |
| `terrapod_catalog_item_update` | — | Change an item. Lists and maps **replace** rather than merge, and an empty value is a meaning on four fields (float the pin, widen the limit to every host, permit no pool, clear the labels). Engine constraints are the fifth, and take the `allow_any_agent_pool` shape instead: `unconstrain_execution_backends` lifts them, because an empty map is refused. Applies to future provisions and to each instance at its next reconfigure. Platform admin only. |
| `terrapod_catalog_item_delete` | destructive | Delete the designation (no infrastructure, no module). Refused `409` while any instance is active. Prefer `enabled: false` to retire one reversibly. Platform admin only. |
| `terrapod_provider_template_list` | read-only | The provider templates, and the UUIDs to reference them by. Admin or audit. |
| `terrapod_provider_template_get` | read-only | One template — provider type and the parameters its body interpolates. **Not the body**: that is authoring data behind a platform-admin `?include-sensitive-values=true` read, so an ordinary read returns null for it. Admin or audit. |
| `terrapod_provider_template_create` | — | Create a template. Its body is rendered into every instance of every item referencing it, so it is where those instances' provider credentials are decided. Platform admin only. |
| `terrapod_provider_template_update` | — | Change a template. Wider blast radius than the record: every referencing instance renders the new body and parameters at its next reconfigure, so a removed parameter turns a stored input value into an unknown input. Platform admin only. |
| `terrapod_provider_template_delete` | destructive | Delete a template. Refused `409` while an item still references it. Platform admin only. |
| `terrapod_catalog_provision` | destructive | Provision an instance from an item and queue its first run — **this creates real cloud infrastructure**. The run is never plan-only; with `auto_apply` false (the default) it plans and waits for `terrapod_catalog_instance_confirm`. `execution_backend` and `engine_version` choose the engine, which a constrained item may require because its range is validated against the deployment defaults too. Needs catalog `use` on the item **and** write on the chosen pool, which must be one the item permits. |
| `terrapod_catalog_instance_list` | read-only | An item's instances, every page. An instance's id **is** its workspace UUID, so it is also `ws-<id>` to the workspace tools. |
| `terrapod_catalog_instance_get` | read-only | One instance, with the **non-sensitive subset** of the `input-values` it was last provisioned or reconfigured with — an input the item marked `sensitive` is omitted, not masked. Omitting `input_values` on a reconfigure keeps the stored set, so that is lossless; a payload rebuilt from this output is not. Needs catalog read on the **originating item**, a different permission from read on the workspace. |
| `terrapod_catalog_instance_reconfigure` | destructive | New inputs, a new version pin and/or a new engine (`execution_backend` / `engine_version` — changing the backend without naming a version resolves to latest), then a run — a changed input can force a replacement, so treat it as an apply. `input_values` **replaces** the stored set; omitting it keeps them. It also re-renders whatever the item now says, including turning a withdrawn Ansible half off rather than leaving a stale directory. Refused `409` on an archived instance. |
| `terrapod_catalog_instance_destroy` | destructive | Tear the infrastructure down and archive the workspace on a successful apply. The **recommended** teardown. With `auto_apply` false it plans and waits, so what it would remove can be read first. |
| `terrapod_catalog_instance_confirm` | destructive | Confirm the instance's pending planned run so it applies. Acts only on a catalog run awaiting confirmation — a speculative module-impact plan on the same workspace is deliberately not confirmable, or module write access would become apply access to every consuming instance. |
| `terrapod_catalog_instance_discard` | — | Discard the pending planned run without applying it. |
| `terrapod_catalog_instance_orphan` | destructive | **Abandon** an instance: delete its workspace record and leave its infrastructure running, untracked. The discouraged escape hatch, not a teardown — nothing is reclaimed and nothing records what created the resources. Needs catalog `admin`. |

### Discover (gated) — onboard existing resources

Tofu-native resource discovery: bring existing cloud resources under management.
These tools only **discover and generate** — they produce reviewable `import {}`
blocks + config for the human to adopt; **they never apply an import themselves**.

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_onboard_availability` | read-only | Is the AI-assisted onboarding path available (its own switch + model)? |
| `terrapod_onboard_start` | — | Start a discovery session for a workspace + provider; kicks off credential-less schema discovery. |
| `terrapod_onboard_list` | read-only | A workspace's discovery sessions. |
| `terrapod_onboard_get` | read-only | One session — status, discovery surface (importable data sources), and the generated config + `import {}` blocks. |
| `terrapod_onboard_discover` | — | Run discovery over chosen data-source types → generated config + import blocks (imports nothing). |

Nothing bypasses the platform: applies obey the workspace's VCS/auto-apply/lock
rules and OPA policy, config changes apply on the next run, and every action is
bounded by your Terrapod RBAC — a read-only token cannot mutate.

### Caches (gated) — reclaim what the listings found

The eviction half of the two cache listings in **Observe** above. Nothing here
loses data: every artifact and archive is fetched again on the next run that
wants it, which is what makes these caches evictable at all. What an eviction
costs is a slower run **later**, for somebody who did not ask — so report what
you found and propose, rather than purging on your own initiative, and read
`totals.sealed` from the listing first: on a sealed node (`registry.cache_only`)
nothing can be re-fetched and an eviction is a permanent deletion.

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_package_cache_delete` | destructive | Evict **one** cached package artifact by the `id` the listing reports. For a single bad artifact — a tampered or truncated download, a version withdrawn upstream — rather than for space. A row already gone is a `404`. |
| `terrapod_package_cache_evict` | destructive | Evict package artifacts **in bulk** by ecosystem and/or last access. Omitting both filters evicts the whole cache, deliberately; `older_than_days: 0` means everything, not "disabled". **Bounded per call** — `truncated` true means more matched than it took, and repeating the same request continues, because the artifacts that matched are the ones that went. |
| `terrapod_vcs_archive_delete` | destructive | Evict **one** cached repository tarball by its storage key, which is also its identity. Idempotent: a well-formed key already gone reports the same success, since there is no row for a `404` to be about. A key outside `vcs_archives/` is refused `422`. |
| `terrapod_vcs_archive_cache_evict` | destructive | Evict archives **in bulk** by connection and/or write time. **Bounded per call, and the one that needs its cursor**: `truncated` true means the window was full, and you resume by passing `next_cursor` back as `after` with every other field unchanged. Repeating it *without* the cursor re-examines the same window and purges nothing new. |

> These four were deliberately absent at first, on the grounds that an
> eviction's only result is a slower run later for somebody who did not ask.
> That cost is real and the descriptions carry it; treating it as a reason to
> withhold the tools was the mistake. It is a property of the **operation**, not
> of the caller, so it applies equally to the admin page and to `curl` — and
> this server is not an authorization boundary, since it carries your own token
> and the API applies the same RBAC whichever door a call arrives through. The
> omission protected nobody and left an agent able to read that a cache had
> grown and unable to act on it. Risk is signalled by the annotation.

### Caches (gated) — fill them before a node is cut off

The other direction. Where the evictions above reclaim space, these pre-populate
a cache so a later run does not spend minutes filling a cold one — and so a
deployment about to be disconnected from the internet already holds what it
needs. Warming **adds**: nothing is removed and nothing a run depends on is
changed, so the submissions are annotated `mutating` rather than `destructive`
and a host need not interrupt for them.

The shape to get right is that a submission is **accepted, not done**. A real
dependency closure outlives one request, so the POST returns a job id and
`terrapod_cache_warm_status` is the other half; reporting success off the
submission alone says only that the server took the list.

| Tool | Safety | What it does |
|---|---|---|
| `terrapod_cache_warm_sources` | read-only | Where a warm would pull from, and whether warming is possible at all. **Call this first.** `sealed` true means the node is forbidden from reaching upstream, so every submission can only fail — a deliberate configuration for an air-gapped deployment, not a fault to retry. `resolves_latest` false (which is `pulumi`) means a version is required. `mirrors` lists the labels `source` may name. |
| `terrapod_cache_warm_packages` | mutating | Cache artifacts from any of the six ecosystems. **Give explicit versions** — ideally the exact set a lockfile pins, because that is what makes the warm checkable afterwards, and on a node about to be sealed an unverifiable warm is what gets discovered too late. `source` takes a mirror **label**, never a URL. Idempotent: already-held items are skipped, so re-running is the normal way to close the last gaps. |
| `terrapod_cache_warm_images` | mutating | Pull container images through the mirror, manifest and every blob. A manifest-only warm would look cached and fail on the first layer a sealed node tried to serve. |
| `terrapod_cache_warm_status` | read-only | A job's progress and its **per-item** outcomes. Poll until `finished`. Read the outcomes, not the counts: `fetched` 0 against a non-zero `files` means the item was **already cached** rather than newly pulled, which is how a converged re-run is told from a first one; `detail` on a *successful* item names a part that did not land, such as one architecture of a Pulumi plugin; `source` is where the bytes came from. |

## Safety model, in short

- **Per-user RBAC** — the token *is* your identity; tools succeed only where your
  role permits.
- **Gated runs** — creating a run goes through the normal lifecycle; plan-only is
  the default and apply is a separate, confirmed step.
- **Destructive tools are annotated** so the agent/host prompts before mutating.
- **Per-instance isolation** — bind one server per Terrapod; a server can only
  reach the instance it was configured for.

## Contract & versioning

The tool catalogue (names + input schemas) is a committed contract, gated in CI:
adding tools is additive, but removing/renaming/retyping one is a breaking change
for agents that depend on it (per Terrapod's [no-breaking-changes
policy](versioning-and-support.md)). On an incompatible API version the server
warns you through the agent.

## Roadmap (additive)

Observe + gated Act + workspace/variable **Manage** + registry **Ground** +
ansible **Inventory** + the **service catalog** + resource **Discover** have
landed. Continuing additively (no breaking changes):
the rest of management **CRUD** (VCS connections, roles, agent pools, run tasks,
notifications, execution hooks, …), and — once the gated import-only apply lands
— an `onboard_apply` tool to adopt the generated import blocks.

## See also

- [Terraform/OpenTofu provider](terraform-provider.md) — manage Terrapod as code (the declarative counterpart).
- [terrapod-query](terrapod-query.md) — the standalone discovery engine the `discover` tool builds on.
- [Authentication](authentication.md) — API tokens and `tofu login`.
