# Upgrading to 2.0

This page lists every change in 2.0 that can require action on your side, with the
exact edit for each. It is the "read the migration notes before upgrading" that
[versioning-and-support.md](versioning-and-support.md) points at for a MAJOR
release.

2.0 is the first release permitted to break a stable surface since the
[1.0 stability promise](versioning-and-support.md), and the bar for using that
permission is high: a break earns its place only where carrying the old shape
forward would mean shipping a design we know to be wrong for the rest of the
major. Everything else stays additive, exactly as in a minor.

If a surface is not listed here, it did not change. Behaviour changes that need no
edit from you live in [deprecations.md](deprecations.md) instead, which that page's
own opening explains -- so if something behaves differently and is not here, look
there before concluding nothing moved.

## Overriding a failed gate needs a reason

Every override now records why, and refuses without one. That covers all four
API routes (`actions/override-policy`, `override-security-scan`,
`override-ai-policy` and the TFE `policy-checks/{id}/actions/override`), the run
page's buttons, and a `terrapod override` pull-request comment.

**If you drive an override from a script, add a reason to the body**, or the call
starts answering `422`:

```sh
curl -X POST ".../api/v1/runs/$RUN/actions/override-policy" \
  -H 'Content-Type: application/vnd.api+json' \
  -d '{"data": {"attributes": {"reason": "accepted for this release; ISSUE-123"}}}'
```

A flat `{"reason": "..."}` is accepted as well, since this is a one-field action
body.

**From a pull request the reason must be on the command's own line.** A comment
command is parsed as one logical line, so `terrapod override` with the reason
underneath it is refused with a reply showing the right form:

```
terrapod override accepted for this release; ISSUE-123
```

Why it changed: the reason had a home on the run but only the comment path filled
it, so the same act through the browser and through a pull request produced
different audit records -- and the better record came from the less obvious door.

## Overriding a failed gate needs `run:override`

`workspace:settings` no longer grants the override of a soft-failed policy set,
security scan or AI-policy gate. That is now its own capability, `run:override`, so it
can be granted to a security reviewer without handing them the workspace's settings.

**Nobody loses access on upgrade.** `run:override` is in the `admin` workspace level,
so every built-in and every level-authored role has it, and a migration grants it to
every stored custom role that already held `workspace:settings`.

**But if you manage roles as code and author `capabilities` explicitly, add it, or
your next apply takes it away again.** The provider sends an authored `capabilities`
list as a full replacement and the server treats it as the stored truth, so the
migration's grant shows up in your next plan as `run:override` being removed:

```hcl
resource "terrapod_role" "security" {
  name = "security"
  capabilities = [
    "workspace:settings",
    "run:override", # add this
  ]
}
```

A role authored by *level* rather than by capability needs no edit. With Pulumi the
same diff appears after a `pulumi refresh`.

During the rolling upgrade itself, a role edit that goes to a replica still running
the old code is refused `422 Unknown or non-grantable capabilities: ['run:override']`,
because that code does not know the token yet. It resolves as the last old replica
retires; retry the edit then.

## The built-in `audit` role now carries `inventory:read`

`audit`'s capability set is now derived from every resource kind's read floor rather
than hand-kept, which fixed a drift: it was missing the inventory kind. So every
`audit` principal gains read access to inventory hosts, groups and variables on
upgrade, with no action from you. It remains read-only, and `state:read` is still
deliberately excluded.

If that is wider than you want for an auditor, grant a custom role with the read
capabilities you do want instead of the built-in.

## Policy sets now evaluate on a configure

**If you use OPA policy sets and you have configure-enabled workspaces, read
this before upgrading.** Policy sets are selected by label, and there is no
configure opt-in: a set already enabled and in scope for a workspace now
evaluates on that workspace's **configures** as well as its plans. Before 2.0 a
configure was never gated, because it has no plan JSON for OPA to read.

What a configure hands a policy is the run's **resolved inventory document** --
`input.hosts`, `input.groups`, `input.children` -- not a Terraform plan. So:

| your policy | what happens on a configure |
|---|---|
| keyed on plan shapes (`input.resource_changes`, `input.planned_values`) | its rules do not match, `deny` is empty, the configure **passes**. No action needed |
| keyed on the ABSENCE of something (`deny[msg] { not input.terraform_version }`) | the rule **fires**, and on a `mandatory` set it **blocks the configure** |
| errors on an unexpected input shape | the set reports `errored`, which a `mandatory` set treats as a failure |

So the risk is confined to **mandatory** sets whose rules fire on absence or
error on shape. An advisory set can only produce a warning.

To check before upgrading, list your enabled sets and the configure-enabled
workspaces their labels reach, and read each policy for the two rows above. To
keep a set away from configures entirely, narrow its labels so it does not match
a configure-enabled workspace.

Writing a policy that is *meant* for a configure is covered in
[Policies -> The configure input](policies.md#the-configure-input).

## A zero-change plan now runs its chained configure

**If you have `configure-after-apply` workspaces, this changes what some of
their runs do.** Before 2.0, a run whose plan reported no changes went straight
to `applied` and its configure was skipped. It now hands over to the configure,
which is what `configure-after-apply` has always promised -- "every apply on
this workspace".

No apply Job is launched either way: there is nothing for one to do, and an
empty apply fails on the state upload. What changes is that the run continues to
its configure instead of ending.

| | before 2.0 | from 2.0 |
|---|---|---|
| plan has changes | apply, then configure | unchanged |
| plan has no changes | `applied`, **no configure** | `applied`, **after its configure** |
| `configure-after-apply` off, or the run sent `false` | `applied`, no configure | unchanged |
| a destroy | no configure -- a composite destroy is refused at creation | unchanged |

**What to check before upgrading.** A workspace whose Terraform is stable will
have had many such runs, each of which skipped its configure; from 2.0 they run
the playbook. If that is not what you want for a particular workspace, the
existing controls are unchanged -- turn `configure-after-apply` off, or send
`configure-after-apply: false` on the run. `default-limit` still bounds the
blast radius, and a platform-produced configure narrows within it.

The four other routes to a configure are unaffected: a push under
`config-directory`, a change to the declared inventory, the cron schedule, and
the manual button each raise their own run and always did.

## A zero-change plan now asks the auto-merge gate

**If you use `auto-merge`, a pull request that used to sit unmerged will now
merge.** The same short-circuit as the entry above skipped the apply follow-ups
as well, so the cross-workspace merge gate was never asked about a run whose
plan found no changes -- and a pull request whose Terraform change is a no-op (a
comment, a variable description, a refactor that changes nothing) stayed open
behind a green `applied` run with nothing to explain why.

The gate itself always accepted such a run: its per-mode check reads *"apply
succeeded, **or** plan reported no changes (state-equivalent)"*. It was simply
never asked, because asking is something the apply follow-ups do.

| | before 2.0 | from 2.0 |
|---|---|---|
| plan has changes | the gate is asked | unchanged |
| plan has no changes | **the gate is never asked** | the gate is asked |
| no pull request (a CLI plan, a drift sweep) | nothing asked | unchanged |

**Nothing merges that was not already ready.** Asking is not merging: the
handler still requires *every* pull-request-affected workspace to have met its
own bar, and at least one to have `auto-merge` on. A multi-workspace PR was
usually unaffected even before 2.0, because any one workspace with real changes
asked the gate on everybody's behalf. What changes is the PR where **no**
workspace had anything to apply.

**What to check before upgrading.** If you have `auto-merge` on and you have
been relying -- deliberately or not -- on a no-op PR staying open, that is the
behaviour that changes. The controls are unchanged: `auto-merge` is per
workspace, and the per-mode gate (`apply_then_merge` / `merge_then_apply`) still
decides what "ready" means.

**Sibling pull-request plans are deliberately left alone.** The follow-ups also
cancel other PRs' `planned` runs on the same workspace, because a real apply
moves the state out from under them. A zero-change apply moves no serial, so
those plans are still valid and are not cancelled -- the two follow-ups were one
call before 2.0 and are now separate for exactly this reason.

## Pre-flight: the entries with an order

**The rest of this page is a catalogue, not a procedure.** Most of it can be read
and acted on whenever suits you. A handful of entries cannot, because the window
in which they are doable closes at the upgrade — and the sequencing for each is
stated inside its own section, where you reach it after the point at which it
mattered. Read front to back and acting as you go, the IdP re-registration below
arrives *after* you have locked yourself out of the UI.

So this is the ordered subset and nothing else. It is not a summary: an entry
absent from here needs no particular timing, and every row sends you to the full
section rather than restating it. Work through the condition in the middle column
first — most rows do not apply to most deployments.

### Before you upgrade, or you lose access

| Do this | If | Why it cannot wait |
|---|---|---|
| [Register the `/api/v1` SSO callback and SAML ACS URLs with your IdP](#sso-callback-urls-move-to-apiv1--re-register-them-with-your-idp-first), keeping the old ones | you use OIDC or SAML | the IdP validates the `redirect_uri` against its own allow-list, so there is nothing Terrapod can serve that makes the switch safe. Local admin is your only way back in |
| [Set the five SAML assertion checks to `true` on your current release and confirm a login](#the-five-saml-assertion-checks-are-strict-by-default) | you use SAML | they default to `true` from 2.0; a provider that cannot satisfy one stops being able to log in, and doing it beforehand means the defaults and your config already agree |
| [Check your provider sends `email_verified`](#an-oidc-login-needs-an-email-the-provider-vouches-for), and set `require_email_verified: false` if it does not | you use OIDC | a login whose claims omit the field is refused from 2.0, and some providers verify the address without sending it |
| [Grant `admin` / `audit` deliberately](#an-idp-group-can-no-longer-grant-admin-or-audit) — the entry's `SELECT` runs on your current release | your administrators get their role from an IdP group name | a bare group name stops granting a built-in role at the upgrade, and the grant is what you would need in order to put it back |
| [Supply a CA bundle, or pin `ssl_mode: require`](#cloud-iam-database-auth-verifies-the-server-by-default) | `database.auth_mode` is one of the cloud-IAM modes **and** you have not set `database.ssl_mode` | the mode becomes `verify-full`, and verification needs CA material the system trust store may not carry — the API then cannot reach its database at all. **This is the one row whose own section does not frame it as a sequencing step**; it reads as a configuration note and has the blast radius of one |
| [Rotate your static encryption KEK to generated material](#a-weak-supplied-secret-now-fails-startup-and-the-kek-has-a-remedy-now) | `encryption.enabled: true`, `encryption.provider: static`, and the key is a passphrase somebody typed | `require_strong_secrets` defaults **on** from 2.0 and the refusal happens at provider construction, so the pod does not start. You cannot fix it forward by editing the key: the KEK derives from it, so a new value leaves every wrapped DEK unreadable. The rotation tool ships in 2.0, so **run it from the 2.0 image before you point the deployment at it**, or set the flag false to buy time |
| [Replace a supplied OIDC issuer signing key below 3072 bits](#the-oidc-issuer-signing-key-floor-rises-from-2048-to-3072-bits) | `auth.oidc_issuer.enabled: true` **and** you supply the key yourself through `api.oidcSigningKey.existingSecret` (or `nextExistingSecret`) | the floor rises from 2048 to 3072 and the refusal is at startup, so **the API does not start** — the same shape as the KEK row above. Terrapod GENERATES 4096 and that is the size to supply, but 3072 is accepted, so only a key below 3072 needs replacing. A key Terrapod generated for ITSELF needs nothing from you -- a stored one below the floor is excluded and replaced automatically on the next startup, which changes the `kid`. The staging path works on your current release: publish a 4096-bit key as `nextExistingSecret`, wait out `key_propagation_seconds` so the clouds refetch the JWKS, promote it to `existingSecret`, then upgrade |
| [Upgrade every listener in every pool first, or set `require_listener_proof_of_possession: false`](#listeners-must-prove-they-hold-their-certificates-private-key) | you run server-side execution and a pool may still hold a pre-2.0 listener image | a listener that does not sign gets `401` on every call including the event stream, so **the pool goes quiet rather than noisy**: nothing connects, nothing claims a run, and no error says why |

### Before you upgrade, or something breaks quietly

| Do this | If | Why it cannot wait |
|---|---|---|
| Remove the pre-release-only Helm keys — [`engines:`](#the-engine-onoff-switch-is-removed), [`default_ansible_version`](#apiconfigdefault_ansible_version-is-removed), [`registry.platform_tools.pulumi_version`](#registryplatform_toolspulumi_version-is-removed--the-version-is-per-workspace) | your `values.yaml` was written against a 2.0 pre-release build. **An upgrade from 1.x has nothing to do here** — none of the three ever shipped in a 1.x chart | `values.schema.json` refuses keys it does not declare, so `helm lint` and the `helm upgrade` itself fail rather than ignoring them. Loud, but it fails the upgrade |
| [Warm the Go checksum database, or set `sumdb_upstream` empty](#go-module-hashes-are-verified-against-the-checksum-database) | `registry.cache_only: true` **and** any workspace runs a Pulumi program written in Go | the runner verifies module hashes against the checksum database from 2.0, and Terrapod mirrors it — but **a sealed node cannot fill a miss**, so until it is warmed every Go dependency install fails rather than degrading. Warming it needs egress, which is what you no longer have once sealed |
| [Rename `ansible_host_key_checking` to `ssh_host_key_policy`](#ansible-host-key-checking-is-replaced-by-ssh-host-key-policy) and map the value | you set it in Terraform, Pulumi, the API or MCP | your stored value migrates either way, but the next apply sends a retired attribute and 422s |
| **Upgrade every runner image before declaring approved SSH host keys** — see [version skew](versioning-and-support.md#component-version-skew) | you intend to use approved host keys on an inventory | an older runner has no host-key phase, so the keys are enforced by **nothing** and every run looks verified. Nothing detects it — no error, no warning, no difference in the run record |
| [Write out the six provider inputs that became blocks](#six-provider-inputs-become-blocks-and-three-of-them-stop-meaning-leave-alone) — for every `terrapod_autodiscovery_rule` **and** every `terrapod_workspace` | you manage either with Terraform or Pulumi | three of them stop meaning “leave alone”, so the next apply REMOVES the value rather than keeping it |
| [Check and move `backup.prefix`](#backupprefix-is-normalised-and-refuses-a-prefix-terrapod-sweeps) | you set it to a prefix Terrapod itself sweeps, or to a bare root | the chart fails `helm lint` and the job exits 1 — and existing dumps under the old prefix are pruned by the first run after the upgrade, so check what is there first |
| [Pull the new web image, or unpin it](#the-web-pod-gains-a-storage-rewrite-init-container) | you pin `web.image.tag`, or mirror images into an internal registry | the chart's new init container runs `server-entry.mjs`, which **does not exist in a 1.x web image**. A 2.0 chart with an older web image gives `Init:CrashLoopBackOff` on every web replica — the whole UI, down, with nothing in this guide to search for unless you read this row |
| [Set `platform_tools.verify: checksum`, or allow egress to `tuf-repo-cdn.sigstore.dev`](#a-platform-tool-is-verified-against-its-publishers-signature-by-default) | you **pin** a platform tool version, or your network allowlists egress by host | the default moved from `checksum` to `signature`. Unreachable signing material degrades to the checksum and keeps working, so this is not an outage — but a signature that genuinely does not verify is a hard refusal, and a pinned version signed from a differently-named workflow is how you meet one |
| [Unseal, re-warm, re-seal](#if-you-run-a-sealed-deployment-registrycache_only-true-read-this-before-upgrading) | `registry.cache_only: true` | artifacts cached before 2.0 are re-fetched once to verify them, and **a miss cannot be filled while sealed** — so between the upgrade and a re-warm, runs needing a cached package fail. Nothing is deleted, so re-warming later recovers everything, but the window is a real outage for those runs |
| Move automation off the shapes that change: [a `status == "planning"` branch](#a-run-held-after-its-plan-reports-terraform-enterprises-statuses), [`ListRunPolicyEvaluations` and `IsBlocking()`](#policyevaluation-becomes-policycheck-in-the-go-sdk), and [a literal `queued` or `canceling` read from `/api/tfe/v2`](#a-runs-status-on-apitfev2-is-always-one-go-tfe-defines) | you have scripts or Go programs that read a run's status or its policy results | each is silent: a branch that no longer fires, a `switch` that falls through every case. The first two can be tried ahead of time on your current release |
| [Rename any label key `flag` or `locked`](#the-workspace-filter-has-flag-and-locked-and-status-is-only-the-runs-status) | a workspace, agent pool, registry module or provider, or autodiscovery rule carries a label named `flag` or `locked` | the next create or update of that resource that includes the key is refused with a `422`; existing rows keep working until then. Bookmarked and shared filters need nothing: the page [rewrites them when it loads](#old-filters-are-rewritten-when-the-page-loads) |
| [Check your own EE images can function as uid 1000](#an-execution-environment-must-run-as-uid-1000) | you set `api.config.ansible.execution_environments`. Terrapod's own published images need nothing | the sidecar's startup probe asserts it, so a non-conforming image fails at pod start — which is better than mid-playbook, but it is still every configure on that workspace |
| [Grant module `registry:read`](#downloading-a-protected-configuration-version-archive-needs-module-registryread-too) | anyone downloads configuration-version archives from workspaces provisioned by a **self-contained** catalog item | the grant exists on your current release, so doing it first means nobody meets the new `403` |
| [Point consumers at the catalog surface](#a-human-read-of-a-catalog-instances-variables-no-longer-returns-their-values) | a script or an agent reads `/variables` on a catalog-provisioned workspace and uses the values | the route, the attribute names and the status code are all unchanged — only the content becomes `null`, so nothing reports it |
| [Stop reading a catalog item's authored `default` and `options`](#reading-a-catalog-item-no-longer-returns-its-authored-defaults-and-choices) | a script, an agent or a pre-2.0 provider binary reads `/catalog-items` and uses `variable-options[].default`, its `options` list, or a provider template's `body` | the same shape as the row above and for the same reason — an ordinary read is projected to six keys, so a consumer that copied a default starts copying nothing. Provisioning and reconfiguring are unaffected, which is what makes it quiet |
| [Assign the set, make it global, or grant `audit`](#listing-variable-sets-is-filtered-by-workspace-reach) | a **non-admin** needs to see a variable set that is assigned to no workspace | a set that reaches no workspace becomes visible to `admin` and `audit` only, and a read by id answers `404` rather than `403` |
| [Move a configuration that branches on the run phase](#tf_var_terrapod_run_phase-is-no-longer-exported) onto the token's `phase` claim or an apply-only variable | a configuration declares `variable "terrapod_run_phase"` **and** the workspace uses per-workspace cloud identity | the export is gone the moment you upgrade, so from then on the variable takes its `default` — the branch still evaluates, and picks the same side in both phases. The trust-policy route is already the recommended one and works on your current release |
| [Look for a key held in more than one category](#a-variable-is-identified-by-its-category-and-key-together) across a workspace and the variable sets reaching it | you have variable sets | nothing breaks, but a variable set entry that a workspace variable of the same key used to make *absent from the run* will now be delivered. Knowing which runs change is only cheap beforehand |

### Decide before you start

| Decide | Why it is a decision rather than a step |
|---|---|
| [How many API replicas to run through the rollout](#two-columns-are-renamed-so-the-api-rollout-has-a-brief-window-of-errors) | two columns are renamed in place, so between the pre-upgrade migration hook and the last old pod being replaced there are replicas selecting a column that is gone. It is seconds to a couple of minutes and it self-heals — but the mitigation is to scale the API to **one** replica, and a single replica is replaced rather than overlapped, so there is no window at all. That has to be chosen before you begin, not after you notice |
| [Expect runs in flight to fail across the restart](#terrapod-owns-the-token-signing-key-and-a-derived-one-is-replaced-rather-than-adopted) | this deployment has ever executed a run | a signing key derived from the database URL is now **replaced** on startup rather than adopted, which is what lets `require_strong_secrets` default on. The four token families that share it are all short-lived, so what breaks is bounded — runs executing across the restart fail their API calls and need re-running, and a run task answered after the upgrade fails its callback. Nothing stored is affected. There is nothing to do beforehand except choose when to take the restart |
| [Whether you may need to roll back](#a-variable-is-identified-by-its-category-and-key-together) | the downgrade removes variables a 1.x schema cannot represent — the surplus when one key is held in two categories — keeping the oldest row per key and printing each removal. It is a rollback that costs something rather than one that refuses, which is the right trade and worth knowing in advance |

### Only possible after the upgrade

| Do this | Why not before |
|---|---|
| [Find the API tokens with no recorded provider and re-mint them](#an-api-tokens-roles-are-resolved-against-the-provider-it-was-minted-under) | that entry's `SELECT` reads `api_tokens.identity_provider`, and the column is **added by a 2.0 migration** — so the query cannot run until the migration has. Until they are re-minted, automation using one resolves to no roles and gets `403` |
| Confirm an SSO login works, then [remove the old callback URLs from your IdP](#sso-callback-urls-move-to-apiv1--re-register-them-with-your-idp-first) | with both values registered the upgrade is a no-op at the IdP, and the old ones are what a fallback to `legacy_callback_url: true` would need. Removing them is the last step, and it is optional |
| [Remove `require_listener_proof_of_possession: false`](#listeners-must-prove-they-hold-their-certificates-private-key) once every pool is on a 2.0 listener | it is a relaxation held open for the rollout, and it is the kind that stays set for a year if nobody writes it down |
| [Delete the old `<release>-token-signing` Secret](#terrapod-owns-the-token-signing-key-and-a-derived-one-is-replaced-rather-than-adopted) — **only after confirming you do not reference it** from `api.tokenSigningKey.existingSecret` | Helm leaves it behind on purpose (`helm.sh/resource-policy: keep`). It is inert once you are on 2.0 **unless it is the key you supply**, in which case it is live |

Two things to expect rather than do: [sessions open across the upgrade are capped
from their own sign-in
time](#a-web-session-ends-when-the-roles-behind-it-change-and-has-a-hard-ceiling),
so some will end shortly after you upgrade rather than at the 24-hour mark; and
[the UI opens in the light
theme](#the-uis-default-theme-is-light-and-dark-is-a-per-user-toggle), which no gate,
snapshot or test reports because nothing fails.

### Two orderings that are **not** tied to the upgrade

Worth saying, because both look like upgrade steps and are not:

- **The deprecated path aliases are not removed in 2.0**, so there is
  [nothing to do first](#the-deprecated-path-aliases-are-still-served--they-are-not-removed-in-20)
  and no deadline here. The one ordering that does apply is within your own
  migration: re-register a webhook against the canonical path **before** dropping
  the alias entries from `webhookIngress.paths`, or every webhook registered
  against the old path breaks.
- **The client-side type changes move when you move the client**, not when you
  move the server: [label rules becoming a list per
  key](#label-rules-take-a-list-of-values-per-key), [an explicit `= ""` clearing
  an optional string](#an-explicit---clears-an-optional-string-and-removing-the-line-no-longer-does),
  and [`GetVariableByKey` taking a
  category](#a-variable-is-identified-by-its-category-and-key-together). The
  first is a type in HCL over a shape the server always stored and still accepts
  either way; the second is settled inside the provider; the third is a filter
  the SDK applies to a list it already fetches. So none of the three obliges you
  to move the server and your clients together — see
  [versioning-and-support.md](versioning-and-support.md) for the skew Terrapod
  does promise.

## Breaking changes

### Go module hashes are verified against the checksum database

A run used to set `GOSUMDB=off`. From 2.0 it verifies every module hash against
the Go checksum database, which **Terrapod now mirrors** — the module-proxy
protocol carries it under `/sumdb/<host>/`, so it is served from your own cache
rather than being a second upstream a runner has to reach.

**Why it changed.** The reason for `off` was that the program's own `go.sum` is
enforced by the `go` command anyway. That is true of a module the program has
already *pinned* and false of one absent from the file: measured against go1.27.3
with a cold module cache, `go mod download` with `GOSUMDB=off` and no `go.sum`
entry exits 0 and **writes the hash of whatever the proxy served**. A run executes
exactly that command against exactly this cache, so an incomplete `go.sum`
recorded Terrapod's own bytes as authoritative.

**Most deployments have nothing to do.** An unsealed deployment fetches the
database through the cache on first use, like any other upstream content.

> **If you run sealed (`registry.cache_only: true`) and any workspace runs a
> Pulumi program written in Go, warm the checksum database before sealing.** A
> miss cannot be filled while sealed, so the dependency install fails rather than
> quietly skipping the check. This is the same shape as the re-warm entry above
> and is best done in the same window.

To run without it, set the database empty:

```yaml
api:
  config:
    registry:
      package_cache:
        go:
          sumdb_upstream: ""
```

That restores the pre-2.0 behaviour exactly, including the gap: a module missing
from `go.sum` is cached and used unverified. The chart renders the runner's
`GOSUMDB` from this value, so there is one place to set it rather than two that
can disagree.

### A weak supplied secret now fails startup, and the KEK has a remedy now

`require_strong_secrets` defaults to **`true`** from 2.0. It fires on a secret this
deployment was *given* and a strength estimate rejects: a configured
`api.tokenSigningKey`, or a static encryption KEK that is a passphrase somebody
typed rather than generated material (GHSA-hc47-q72v-4vcm).

**Most deployments have nothing to do.** It does not fire on a signing key you never
set — Terrapod generates and persists its own — and it does not fire on a KMS-backed
KEK (Vault Transit, AWS KMS), where the key material never came from you. It also no
longer fires on a signing key derived from the database URL, because such a key is
now *replaced* with a generated one on startup rather than adopted.

One case needs action before the upgrade, and it is the reason this default was off
until now:

> **If `encryption.provider` is `static` and the key is a typed passphrase, the pod
> will not start.** The refusal happens at provider construction, before anything
> serves. And you cannot fix it forward by editing the key — the KEK is derived from
> that secret, so a new value leaves every already-wrapped DEK unable to unwrap,
> which is unrecoverable rather than inconvenient.

What changed is that there is now a remedy. `terrapod-kek-rotate` re-wraps every DEK
from the old secret to a new one:

```sh
TERRAPOD_ENCRYPTION__STATIC_KEY="<your current key>" \
TERRAPOD_KEK_ROTATE_NEW_SECRET="$(openssl rand -base64 32)" \
  python -m terrapod.cli.kek_rotate
```

Then set `encryption.static_key` to the new secret and restart.

**This is bounded work, not a re-encryption.** `crypto_keys` holds one row per DEK
version — a handful — and the DEKs themselves do not change, so nothing encrypted
under them is touched. It is not `encryption_migrate`, which re-keys *columns* and
walks the estate.

Three things about the tool worth knowing before you run it:

- **It writes nothing until every new wrap has been read back.** Each DEK is
  unwrapped under the old secret, its canary checked, re-wrapped, and the re-wrap
  unwrapped again and compared — and only then, in one transaction, are the rows
  replaced. A partial rotation is the worst outcome available (some DEKs under each
  secret, with no single secret that reads them all), so it is all or nothing.
- **It refuses a weak *new* secret**, because rotating to one would leave you exactly
  where you started and then be refused at startup anyway.
- **Keep the old secret until the restart is confirmed.** Backups taken before the
  rotation are still wrapped under it, and it is the only thing that reads them.

**The sequencing matters and is easy to get wrong:** the tool ships *in* 2.0. Run it
from the 2.0 image (a one-off job or `kubectl run` against the same database) while
your deployment is still on 1.x, then upgrade. If you would rather not, setting
`api.config.require_strong_secrets: false` keeps 1.x behaviour and the upgrade
proceeds — at the cost of keeping a KEK an attacker holding a backup can guess at one
hash per attempt, which is the exposure this default exists to close.

### New wraps are salted and stretched

Independently of the flag: a static-KEK wrap written from 2.0 is `v2` — scrypt over
the passphrase with a per-wrap salt, instead of a bare unsalted SHA-256. **Wraps
written before 2.0 are still read**, so there is nothing to do and no migration;
every DEK moves to the new format the next time it is wrapped, which a rotation does.
Nothing about this changes what a DEK decrypts.



### Operator-uploaded artifacts replicate by default, and move to their own prefix

Two changes to the same thing, and only the first can cost you anything.

**`uploaded_artifacts` is a new object-store class, and it is the one class that
defaults to `copy` rather than to `ha.blobs.mode`.** If you run an HA pair and have
not configured `ha.blobs` at all, a follower will now pull uploaded artifacts across
where before it only verified them. **Nothing else changed mode** — every other class
still takes your `mode`, which defaults to `verify`.

It defaults that way because it is the only class a follower cannot recover any other
way. A cold provider cache on a promoted node costs a re-fetch; an operator-uploaded
wheel, provider archive or engine binary has no upstream at all, so "verified absent"
after a failover reports permanent loss, and the only recovery is uploading your whole
curated set again.

**To decline it**, set it explicitly — your entry always wins:

```yaml
api:
  config:
    ha:
      blobs:
        classes:
          uploaded_artifacts: verify   # or: off
```

Reasonable if your object store already replicates, or if you have no uploads. **Not
reasonable on a sealed deployment** (`registry.cache_only: true`), where the artifacts
cannot be re-fetched by anyone.

**Uploads are also stored under `uploads/` rather than beside the pull-through content
they stand in for**, and each row records its key. This is why the class can exist:
replication resolves exactly one class per key by longest prefix, so uploads and caches
cannot share `cache/binaries/`.

**No action is required and nothing moves.** Existing rows are backfilled with the key
their object is already at, and every read path uses the recorded key, so artifacts
uploaded before 2.0 stay exactly where they are and keep being served from there. Only
uploads made *after* the upgrade land under the new prefix. One consequence worth
knowing: replacing a *pulled* artifact with an upload leaves the old object behind, and
an hourly sweep now reclaims it — it re-checks that nothing points at it first.

### Artifacts cached before 2.0 are re-fetched once, to verify them

The pull-through package cache now checks every artifact against the digest its own
upstream publishes, before storing it (PyPI, npm, Galaxy and NuGet). Artifacts cached
*before* that existed were admitted without any such check, and a cache hit is served
without re-checking — so they would be served unverified for ever while everything fetched
afterwards was verified, with no way for you or us to tell the two populations apart.

So each row now records **how** it was admitted, and a row that records nothing is treated
as a miss: the artifact is re-fetched once, verified, and the row rewritten. This is lazy
and per artifact, on next use. **No action is required and nothing is deleted** — expect one
extra upstream fetch per artifact the first time it is used after the upgrade.

#### If you run a sealed deployment (`registry.cache_only: true`), read this before upgrading

A miss cannot be filled while sealed, and a pre-2.0 artifact is a miss until it has been
re-fetched. **A sealed deployment will therefore refuse to serve its existing cached
artifacts after this upgrade**, and the refusal names the package and says the node is
sealed.

Your upgrade becomes the warm flow you already use, run once more:

1. **Unseal** — set `registry.cache_only: false`.
2. **Re-warm** — submit the bulk warm with the set you need, exactly as you did before
   sealing. Each artifact is fetched once and verified, and its row is rewritten.
3. **Re-seal** — set `registry.cache_only: true` again.

Doing it in that order means nothing is ever unavailable. Upgrading while sealed is not
destructive — the rows are left in place, so re-warming later recovers everything — but
between the upgrade and the re-warm, runs that need a cached package will fail.

A deployment with ordinary outbound reach needs none of this; it re-verifies as it goes.

### `registry.provider_cache.verify: off` is removed

If your values set it, **change it before you upgrade** — the value is no longer in the
schema, so `helm lint` and `helm upgrade` reject it and the API refuses to start.

| you had | set instead |
|---|---|
| upstream signs and you turned verification off anyway | remove the key; `signature` is the default |
| your registry or mirror serves checksums but no signatures | `verify: checksum` |
| *some* providers you use carry no signature material | keep `signature` and set `allow_unsigned: true` — it degrades to a shasum check for those providers only, with a warning |

**Why it is gone rather than deprecated.** A `network_mirror` carries no signature
verification of its own: terraform and tofu attach only a hash check on that path, and the
hashes they check are the ones the mirror itself declares. Terrapod's admission-time
verification is therefore the **only** publisher-provenance check anywhere in the chain for
a third-party provider — so `verify: off` left a deployment strictly worse off than not
using the provider cache at all, while reading like an ordinary compatibility switch. No
configuration it enabled is unreachable through `checksum` or `allow_unsigned`.

`registry.platform_tools.verify: off` is **unchanged** and still available: Checkov
publishes no checksum file, so an internal mirror that cannot serve a GitHub-shaped release
API genuinely needs it.

### Every cache is always on, and the enabled flags are removed

**Affects:** every deployment, but only three of the keys below can be in a
1.x `values.yaml`. `api.config.registry.enabled`,
`api.config.registry.provider_cache.enabled` and
`api.config.registry.binary_cache.enabled` shipped in the 1.x chart, so **if you
set any of them, remove them before you upgrade.** The rest —
`registry.oci.enabled`, `registry.package_cache.enabled` and its six
per-ecosystem flags — existed only on `main` during 2.0 development; an upgrade
from 1.x has nothing to remove there.

Every cache and the private registry are now **unconditional**. Not "on by
default" — the fields are gone, so there is nothing to set.

```yaml
# remove every one of these lines
api:
  config:
    registry:
      enabled: true              # shipped in 1.x
      binary_cache:
        enabled: true            # shipped in 1.x
      provider_cache:
        enabled: true            # shipped in 1.x
      oci:
        enabled: true            # 2.0 pre-release only
      package_cache:
        enabled: true            # 2.0 pre-release only
        pypi:
          enabled: true          # 2.0 pre-release only -- and the same for
        npm:                     # npm, go, nuget, galaxy and pulumi
          enabled: true
```

**A leftover key fails loudly in the chart and silently in the API, so remove it
from your values rather than relying on either.** `values.schema.json` declares
`additionalProperties: false`, so a `values.yaml` that still sets one of these
**fails `helm lint` and `helm upgrade`** instead of ignoring it — which is the
outcome you want, because it tells you at upgrade time rather than leaving dead
configuration behind. The API is the opposite: these config models ignore keys
they do not declare (`extra="ignore"`), so the same setting delivered through a
`TERRAPOD_*` environment variable or a hand-written ConfigMap is **accepted and
silently discarded**. Nothing warns. If you configure Terrapod by either of those
routes, grep for these keys yourself — the chart cannot catch what it did not
render.

**Nothing is lost and nothing needs re-enabling.** Everything already cached or
pushed stays exactly where it is. If you had a cache switched off, the only change
is that its routes are now mounted and it will serve and fill again.

**Why they are gone rather than deprecated**, because each reason is a defect
that was reachable in configuration:

1. **A cache that is off is a surface half-present, not a smaller deployment.**
   The shared routes under `/admin/package-cache` are about the cache rather than
   about an ecosystem, so some stayed mounted while others did not: that admin
   namespace answered for four routes and was absent for a fifth. An upload route
   could store an operator-vetted artifact into a cache nothing would ever serve.
2. **A cache is part of what Terrapod is, not an optional feature.** The code
   already said so — the capability table stated that Terraform's own caches "are
   what Terrapod is, not an optional engine's supporting cast, and must never
   become gateable" — and then conceded, in the parenthesis immediately after,
   that they have their own `enabled` flags anyway.
3. **The container registry is load-bearing for Ansible.** Resolving which
   ansible-core lines a deployment can run is a tag listing through `/v2/`, so a
   deployment with `registry.oci.enabled: false` could not run an Ansible
   configure operation at all. Calling it an optional capability was wrong.
4. **Six independent switches were sixty-four configurations**, of which one was
   ever exercised. The other sixty-three were reachable by an operator and tested
   by nobody. `api.config.registry.enabled` was worse than untested: **nothing
   read it**, so an operator who set it to `false` got a private registry that
   served anyway.

**A cache you do not use already costs nothing**, which is why there was nothing
to buy by switching one off. A proxy does no background work per ecosystem and an
empty cache holds no storage; an engine's CLI is fetched only when a run of that
engine happens. A Terraform-and-OpenTofu deployment never sends a request to the
Pulumi or Galaxy proxies and never pushes an execution environment.

**Two `enabled` keys under `registry` survive, and neither is a cache**, so do not
remove them:

| key | what it is |
|---|---|
| `api.config.registry.oci.gc.enabled` | A blob-reclamation sweep, not the registry serving. Turning it off makes no surface half-present — the registry simply only ever grows. Still available, still `true` by default |
| `api.config.registry.module_interface.enabled` | Publish-time extraction of a module's inputs and outputs. A real feature with real readers, not a cache |

What bounds a cache now is where it may fetch from — `upstream` per ecosystem,
`provider_cache.upstream_registries`, the `binary_cache` mirror URLs — and whether
it may reach upstream at all, with `api.config.registry.cache_only`. What
reclaims its space is the scheduled retention sweep under
`api.config.artifact_retention`. None of those makes a route disappear. See
[Caches](caches.md), [package-cache.md](package-cache.md#a-proxy-cannot-be-turned-off)
and [oci-registry.md](oci-registry.md#the-registry-cannot-be-turned-off).

### `PackageCacheSource.Enabled` is removed from the Go SDK

**Affects:** a Go consumer of `go-terrapod` that reads the warm-ahead upstream
listing. This is a **compile break**, not a behaviour change — the field is gone
from the struct, so code referencing it no longer builds.

```go
// before
for _, s := range sources {
    if !s.Enabled {
        continue // never taken
    }
    warmFrom(s.Upstream)
}

// after
for _, s := range sources {
    warmFrom(s.Upstream)
}
```

`PackageCacheSources()` still returns one entry per ecosystem with `Ecosystem`,
`Upstream`, `Mirrors` and `ResolvesLatest`. Only `Enabled` is gone, and the
`enabled` attribute goes with it from the response.

**Delete the branch rather than replacing the field.** Once every cache is always
on (above), the field could only ever read `true`, so any `if !s.Enabled` arm was
already unreachable — the web panel's own `disabled={!s.enabled}` branch never
rendered. A field that cannot vary is not information; it is an invitation to
branch on something that will never happen. Nothing replaces it, and there is no
condition to test before warming an ecosystem.

If your code logged or displayed a "switched off" state from this field, that
state no longer exists.

### `registry.signing_key` is removed — the server never signed

**Affects:** nobody's behaviour, and that is the point. The key was read by one
function, that function had no callers, and the server has never signed a provider's
`SHA256SUMS`. Publishing is client-signed: `terrapod-publish` signs with the
publisher's own key, and Terrapod **verifies** the detached signature against the
registered `GPGKey` the registry names — that verification is the trust gate, and it
is untouched.

**Why it is worth an entry at all.** The setting's own description said it was *"used
to sign all provider SHA256SUMS"* and that *"a key is auto-generated on first provider
upload"*, and `values.yaml` repeated both and told operators to inject the key from a
Kubernetes Secret. All of that was false. An operator who followed it pasted a GPG
**private key** into a deployment that read it nowhere, and may have concluded their
providers were signed by it when the real trust root is the key they register.

**What to do:** delete `registry.signing_key` from your values if you set it, and
delete the Secret holding it. The field defaulted to `extra='ignore'`, so leaving it
set is harmless — it was ignored before this release too. If you believed it was
signing your providers, register your publisher key and sign with
`terrapod-publish`; see [registry-publishing.md](registry-publishing.md).

### The OIDC issuer signing key floor rises from 2048 to 3072 bits

`generate_private_key` produces a **4096-bit** key from 2.0, and `load_private_key` refuses
anything below **3072** — so the floor applies to **a key you supplied**, not just to the one
Terrapod generates (#2788).

**The two numbers are deliberately different.** We generate 4096 and recommend you supply
4096; the floor sits at 3072 because that is NIST's post-2030 minimum and every cloud accepts
it. Refusing a standards-compliant 3072-bit key would take the fleet down for a key that
works everywhere, and a startup refusal is only for what cannot work at all.

**Most deployments have nothing to do**, and the two cases are handled differently.

**A key you SUPPLY below 3072 bits fails startup**, by name, as below. That is the row in the
table above and the only one that needs action from you before upgrading.

**A key Terrapod GENERATED for itself is handled for you**, from 2.0.1. Terrapod generated
2048-bit keys until 2.0 raised the floor, and `docs/security-hardening.md` recommends letting
it generate its own -- so a stored key below the floor was the RECOMMENDED configuration among
deployments that had enabled the issuer, not an exotic one. On the first startup after the
upgrade such a key is excluded from the published set and a 4096-bit replacement is minted in
its place, logged as `Minted a replacement OIDC issuer signing key`. The old row is left in the
table rather than deleted.

The one consequence worth knowing: **the `kid` changes**. A federation target that cached the
JWKS re-fetches within its TTL (we publish a 300s `Cache-Control`), and a run identity token
already signed by the excluded key stops verifying. Run tokens live 900s, so the window is
short and self-healing -- and both are better than the alternative, which is what 2.0.0 did:
publish a trust root the issuer cannot sign with, so `/.well-known/jwks.json` answers 500 and
every federated run loses its credential, with the pod reporting Ready and nothing in the log
to say why.

> **If you supply a key below 3072 bits, the API does not start.** The refusal is by name, at
> startup, exactly as it already is for a non-RSA or odd-exponent key — a Secret is not
> transient, so no retry can fix it.

The remedy runs entirely on your current release, because 1.x already accepts a larger key and
already has the staging mechanism. 4096 below because that is the recommended size; 3072 would
also be accepted:

```zsh
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out oidc-next.pem
kubectl -n terrapod create secret generic terrapod-oidc-signing-next \
  --from-file=oidc_signing_key=oidc-next.pem
```

Point `api.oidcSigningKey.nextExistingSecret` at it, wait out `key_propagation_seconds` so
the clouds refetch the JWKS, then promote it to `existingSecret` and clear the `next`. Then
upgrade. Doing it in that order means no federated run ever presents a token signed by a key
the clouds have not fetched.

**Why generate 4096 when 3072 is the usual recommendation, and why accept 3072 anyway**: the
key signs tokens a cloud exchanges for real credentials and its public half is published for
anyone to fetch, so the margin is worth the ~1s of keygen it costs once per key — measured at
1178ms against 287ms for 3072. That is a reason to GENERATE 4096; it is not a reason to REFUSE
3072, which no standard considers weak. **It is classical margin only.** Shor factors 2048 and 4096 alike, and a post-quantum signature is not available
to this key at all — ML-DSA has registered JOSE algorithms, but AWS enumerates exactly
RS256/384/512 and ES256/384/512 for an OIDC provider, so the issuer is pinned to what the
relying party accepts. That is the opposite of the listener CA, where both ends are Terrapod's
and the choice is ours to make.

### Cloud-identity minting is strict by default: `require_phase` and `require_assigned_pool`

Both now default to **true**. Each refuses to mint a run identity in a case that was
previously allowed, so a trust policy that relied on the permissive behaviour needs checking
first.

**`auth.oidc_issuer.require_phase: true`** — an identity is refused for a run whose runner
token carries no `phase` claim, and such a token is no longer issued. An unphased token
exists only for a listener predating the phase claim, which means **v1.10 or earlier**. That
was a supported configuration when the switch was added and is not one in 2.0, so the
previous reason for defaulting off has expired. **Before upgrading:** confirm every listener
is on v1.10 or later. An unphased token yields an identity with no `phase` claim and an
unphased `sub` — a shape every trust policy has to remember to exclude, and a wildcard that
forgets to is how a plan-phase run reaches an apply-phase role.

**`auth.oidc_issuer.require_assigned_pool: true`** — an identity is refused for a run whose
executing agent pool has left the workspace's pool set. A run snapshots its candidate pools
at creation, so detaching a pool mid-flight previously left that run claimable by a pool the
workspace no longer has. The flip trades a narrow mis-issuance window for a narrow
run-failure window, which is the right way round for a credential. It does **not** constrain
multi-pool routing: every pool in a workspace's set is a legitimate executor and passes.

Set either back to `false` if you need the old behaviour while you adjust, but treat that as
temporary — the refusals exist because the permissive shapes are the ones a trust policy
silently accepts.

### `drift_status` and `locked` are removed from a variable-set assignment rule

**Affects:** a `terrapod_variable_set` (or the Pulumi equivalent) whose
`assignment_rule` block sets either attribute. If your rules match on labels,
names, pools, VCS connections, owner or `has_vcs`, nothing changes.

**They never worked.** The server refuses both — `RULE_DIMENSIONS_REFUSED` — in a
positive term as firmly as inside an `exclude` entry, with a 422 naming the
dimension. So a configuration setting one got an apply-time refusal against a
schema description that asserted it worked, and an operator filling the matching
selector in the UI got a failed save. Removing them turns an apply-time 422 into
a plan-time "Unsupported argument", which names the attribute and the line.

The reason the server refuses them is worth knowing, because it is not an
oversight to be lifted later: both are **momentary** properties of a workspace
rather than the stable facts a rule is evaluated against. Drift status is written
by the drift checker and cleared by `dismiss-drift` or by disabling drift
detection; lock state moves through the lock, unlock and force-unlock endpoints,
which need only `workspace:lock`. A workspace's own owner can move either, so a
rule naming one would both match a different set on every evaluation and let that
owner opt their workspace into or out of a variable set.

**To migrate:** delete the attribute from the block. There is no replacement,
because there was never any behaviour to replace — a rule carrying one matched
nothing.

```hcl
assignment_rule {
  labels = { env = "prod" }
  # drift_status = "drifted"   <- delete
  # locked       = false       <- delete
}
```

`autodiscovery_rule_id` is refused for the same reason and was never offered on
this block.

### `ansible-host-key-checking` is replaced by `ssh-host-key-policy`

**An upgrade from 1.x has nothing to do here** — `ansible-host-key-checking`
never shipped in a 1.x release. It first appeared in `v2.0.0-alpha.1`, so no 1.x
provider, SDK or API accepted it and no 1.x configuration can be setting it.
Verified against `release/v1.11`: absent from the provider model, go-terrapod and
the API attribute contract alike.

**Affects:** a deployment already on a 2.0 pre-release that SETS the attribute by
name — a `terrapod_workspace` or `terrapod_autodiscovery_rule` resource, a direct
API call, a go-terrapod caller, an MCP tool call. **Your stored values are
migrated for you**, so one that only ever set it through the UI has nothing to
do.

The boolean became a three-state policy, because the two states it could express
were not the two an operator wants. `strict` refuses a host whose key is not
pinned; `off` accepts anything; and the new middle value, `accept-new`, trusts a
host on first contact and refuses it if the key later changes — which is the
setting most fleets actually want and the old boolean could not say.

| old | new | what it does |
|---|---|---|
| `true` (the default) | `strict` | the approved-keys file is the anchor; an unpinned host fails |
| — | `accept-new` | accepted on first contact, refused on change |
| `false` | `off` | any host key accepted |

**The migration rewrites existing rows**, workspaces and autodiscovery rules
alike, with exactly that mapping — `CASE WHEN ansible_host_key_checking THEN
'strict' ELSE 'off' END`. Nothing is lost and nothing needs setting again.

**What breaks is the NAME.** The old attribute is gone from the API, the SDK, the
Terraform and Pulumi providers and MCP. A caller still sending it gets a 422, and
because sending `true` is exactly what a caller written against the old attribute
does, the refusal says so rather than only listing the three valid strings:

```
ssh-host-key-policy is not a boolean -- it replaced ansible-host-key-checking,
which was one. Use 'strict' (what true meant), 'accept-new' (trust on first
contact, refuse on change) or 'off' (what false meant)
```

So in Terraform, rename the attribute and map the value:

```hcl
# before
ansible_host_key_checking = false
# after
ssh_host_key_policy = "off"
```

**This is a column drop, so it records itself in `schema_contractions`** and an
API pod running 1.x code refuses readiness once the migration has run. That is
the ordinary rolling-upgrade protection rather than something to work around:
upgrade the pods, do not roll back across it.

### `TF_VAR_terrapod_run_phase` is no longer exported

**Affects:** a configuration that declares `variable "terrapod_run_phase"`, on a
workspace using per-workspace cloud identity. If you do not use that feature, or
do not declare that variable, nothing changes.

Until 2.0 the runner exported `TF_VAR_terrapod_run_phase` alongside
`TERRAPOD_RUN_PHASE` on any run that was delivered a token. It was the only
place Terrapod reached into an operator's own Terraform variable namespace —
every other variable it supplies arrives as a tfvars file, and every other
environment variable it sets is either `TERRAPOD_`-prefixed or belongs to the
tool it configures.

It was also a trap rather than a convenience. The runner applies the *saved*
plan, so an ordinary variable's recorded `plan` value conflicted with the
`apply` supplied at apply time and the engine refused the apply:

```
Error: Mismatch between input and plan variable value
```

That happened **whether or not the configuration used the variable**, so merely
declaring it broke every apply on a federated run unless it was also marked
`ephemeral = true` — and ephemeral variables may be used in provider
configuration only from OpenTofu 1.11 / Terraform 1.10, so on an older engine
the pattern could not be used at all.

**What to do instead**, in order of preference:

| you want | do this |
|---|---|
| one role, different permissions per phase | condition the role's trust policy on the **`phase` claim** the token already carries. The cloud does the switching; the configuration carries one role ARN and no conditional. This was already the recommended route |
| two genuinely distinct roles (two accounts, say) | hold the role ARN twice under one key as an **apply-only variable** — a standard row with the plan role, an `apply-only` row with the apply role. The apply-only row shadows the standard one within its tier, so the configuration is still just `var.role_arn` |
| the phase in a shell hook or an `external` program | `TERRAPOD_RUN_PHASE`, unchanged |

If you were already using the `ephemeral = true` pattern, delete the `variable`
block and the conditional and move the choice into the trust policy or into an
apply-only variable. Leaving the declaration in place is harmless once the
export is gone — nothing supplies it, so it takes its `default`.

### The deprecated path aliases are still served — they are not removed in 2.0

**Affects:** nobody at the upgrade. It is listed because "are the aliases gone in
2.0?" is the most consequential compatibility question about this release, and the
answer is no.

All three keep serving, exactly as they do on 1.x:

| still served | canonical path to move to |
|---|---|
| `/api/terrapod/v1/…` | `/api/v1/…` |
| `/api/v2/…` | `/api/tfe/v2/…` |
| `/v1/providers/…` | `/api/v1/provider-mirror/…` |

Each is, in the API's own words, "a deprecated alias, kept for the support window
because our own runner and listener images construct it directly and are expected
to lag the API by minors". Both prefixes are mounted from one helper and there is
no switch that turns the alias off, so a route cannot exist on one and not the
other.

**All three now say so in their response headers.** Until 2.0 only
`/api/terrapod/v1` emitted `Deprecation: true` and a `Sunset` date;
[docs/deprecations.md](deprecations.md) listed a floor for all three and told
automated clients to act on the headers, so a `go-tfe` client on `/api/v2` had no
notice whatsoever (#2817). If you have tooling that watches for the signal, expect
it to start reporting `/api/v2` and `/v1/providers` after this upgrade — that is
the signal arriving, not the removal, and nothing about those paths has changed.

**Move your own consumers during 2.0 rather than at the removal.** The aliases are
removed in a later major, not at the floor the table states. Terrapod's own
consumers have already moved: the runner and listener images call `/api/v1`, and so
does the HA peer link — both in 2.0. What is left is yours. The floor is a floor and
not a schedule — see [deprecations.md](deprecations.md) — and the practical
consequence for you is that there is more notice than the date suggests, not less.

**Nothing breaks when you upgrade, and there is no step to take first.** Move your
own scripts, `curl` calls and dashboards onto `/api/v1` and `/api/tfe/v2` at
whatever pace suits you; until you do, the old paths answer as before. `terraform`
and `tofu` need nothing either way — they take the path from service discovery,
and 2.0.0 is the release that starts advertising the canonical one: 1.x advertised
`/api/v2/`, so the CLI follows the move by itself the first time it talks to an
upgraded deployment.

**The sunset waits on Terrapod, not on the major version.** Terrapod's own
consumers still call the alias, by design: the runner and listener images, the HA
peer-replication calls, `go-terrapod`, the Terraform provider, `terrapod-migrate`
and the MCP server. Removing the alias while they do would break them, so they move
onto `/api/v1` in a later 1.x minor first, and the sunset follows that migration
rather than the version number.

**[`deprecations.md`](deprecations.md) is the schedule, and the only place it is
written down.** It records the alias as removed *no earlier than* the published
sunset — a floor rather than a date, precisely because the prerequisite above has
to land first. Read the schedule there rather than from a second copy here: a date
restated in two places is how this page came to describe a removal as done.

**Do not drop the alias entries from `webhookIngress.paths`.** The chart ships both
prefixes for `vcs-events` and `task-stage-results`, and the alias entries are what
keep already-registered webhooks working. Removing them breaks every webhook
registered before you re-register it against the canonical path.

**The Prometheus `path_template` label still reports the alias** for both prefixes,
so existing dashboards and alerts keep matching. It folds onto the legacy name on
purpose — an alert holding a path literal is the same kind of consumer as an IdP
allow-list, so renaming it mid-window would blank a panel nobody asked to change —
and it is scheduled to flip with the aliases rather than ahead of them. Panels
matching `/api/terrapod/v1/` or `/api/v2/` literally are the ones to revisit then.

**How to find what still uses it:** the alias returns `Deprecation: true` and a
`Sunset` date on every response, so a client hitting it is visible in your own
logs and proxies.

### SSO callback URLs move to `/api/v1` — re-register them with your IdP FIRST

**Affects:** every deployment using OIDC or SAML. **This one will lock you out of
the UI if you skip it**, so it is listed first deliberately.

`api.config.auth.legacy_callback_url` selects which prefix Terrapod builds its
IdP-facing URLs on, and **its default is now `false`** — it was `true` through
1.x, and 2.0.0 flipped it, so those URLs move to the canonical `/api/v1` the
moment you upgrade. **This is not a change to prepare for at your leisure: it
takes effect on the upgrade itself**, so do step 1 below before you roll the
new version, or SSO stops working until you do.

What moves:

```
before:  {callback_base_url}/api/terrapod/v1/auth/callback
after:   {callback_base_url}/api/v1/auth/callback

before:  {callback_base_url}/api/terrapod/v1/auth/saml/acs    (SAML only)
after:   {callback_base_url}/api/v1/auth/saml/acs
```

**Why serving both prefixes does not save you.** 2.0.0 serves `/api/v1` and
`/api/terrapod/v1` side by side, and for every other path that is the whole
story — a consumer still calling the alias is unaffected. These two are
different: they are **registered**
with your identity provider, which validates the `redirect_uri` Terrapod sends
against its own allow-list. An unrecognised value is refused **at the IdP**,
before any request reaches Terrapod — so there is nothing Terrapod can serve,
alias or not, that makes the switch safe on its own. Every SSO login fails with
an IdP-side error, and local admin login is your only way back in.

Note that `/api/v1` is **new in 2.0.0** — no 1.x release served it — so you cannot
verify the new callback URL against your current deployment before upgrading, and a
deployment with `auth.local_enabled: false` has no local account to fall back on.
Register the new URL anyway: an unused entry in an IdP allow-list is harmless, and
with both listed the upgrade is a no-op at the IdP.

**What to do — in this order:**

1. **Before upgrading**, add the new URLs to your IdP's allowed callback list
   (Auth0 "Allowed Callback URLs", Okta "Sign-in redirect URIs", Entra
   "Redirect URIs", and the ACS URL in your SAML SP config). Keep the old ones
   registered: with both listed, either value is accepted and the upgrade is a
   no-op at the IdP.
2. Upgrade to 2.0.0.
3. Confirm an SSO login works.
4. Optionally remove the old URLs from your IdP once you are satisfied.

**If you cannot do step 1 yet**, set `legacy_callback_url: true` explicitly in
your `values.yaml` before upgrading. That pins the old behaviour and 2.0.0 changes
nothing for you — the switch is not removed in 2.0.0, only its default changes.

**If you are already locked out:** log in with a local admin account, or set
`legacy_callback_url: true` and roll the API pods.

### Label rules take a list of values per key

**Affects:** `terraform-provider-terrapod` configurations, and Go programs that
import `go-terrapod` directly. It does **not** affect the HTTP API, the web UI, or
any existing role — see [What does not break](#what-does-not-break) below.

A role's `allow_labels` / `deny_labels` — and a policy set's, which deliberately
reuse the same matcher — bind each label key to the values that satisfy it. The
server has always stored and enforced a **set** of values per key, so
`{"env": ["dev", "stg"]}` means "env is dev or stg". Every client typed it as a
single string, so no client could express or even read back a rule with more than
one value per key.

That mismatch was not cosmetic. A rule authored through the API was invisible to
the provider and the SDK, and the roles form in the web UI silently kept whichever
value came last — so `env=prod, env=stg` produced a role granting only staging,
with nothing to say so. 1.6.0 stopped that from passing unseen by rejecting the
input outright; 2.0 fixes it properly by giving the clients the shape the server
always had.

**Provider** — a scalar value becomes a one-element list:

```diff
 resource "terrapod_role" "dev_writer" {
   name                 = "dev-writer"
   workspace_permission = "write"
-  allow_labels = { env = "dev" }
+  allow_labels = { env = ["dev"] }
 }
```

The same edit applies to `deny_labels`. **The provider upgrades your stored
state for you** — it declares schema version 1 and rewrites each `"dev"` as
`["dev"]` when it first reads a state written by a 1.x provider. There is
nothing to run and nothing to import.

> An earlier revision of this page said "there is no state migration to run:
> the values are unchanged, only their type in HCL". The values are indeed
> unchanged, but their type in **state** changed too, and until the upgrader
> existed a 1.x state could not be read at all: every plan failed with
> `Unable to Read Previously Saved State for UpgradeResourceState`, and it
> failed even once the configuration had been corrected. That was #2452, fixed
> for both `terrapod_role` and `terrapod_policy_set`.

Once you are on the new type, the
thing you could not say before becomes available — one role covering several
environments rather than one role per value:

```hcl
allow_labels = { env = ["dev", "stg"] }
```

**go-terrapod** — the field types widen, so callers that build a rule need the same
one-element-list edit:

```diff
-AllowLabels: map[string]string{"env": "dev"},
+AllowLabels: map[string][]string{"env": {"dev"}},
```

Reading is more forgiving than writing: the SDK normalises a scalar it receives into
a one-element list, so a rule stored by an older client decodes without error.

Policy sets carry the same two fields and the same widening, because policy-set
scoping deliberately reuses the label-RBAC matcher rather than resembling it. They
have no provider resource, so the only affected callers are Go programs.
`PolicySet` additionally *gains* `AllowLabels` / `DenyLabels` on the read side: they
were settable through create and update and never returned, so a caller could scope
a policy set and then be unable to read back the scoping it had just applied. That
is an addition, not a break.

### A pull request gets one Terrapod comment, not one per workspace per push

**Affects:** every VCS-connected deployment. Nothing to change before
upgrading; this is a behaviour change to read about rather than act on.

A pull request used to accumulate two kinds of Terrapod comment with opposite
update semantics. The status table was edited in place for ever. The
per-workspace comment — the one carrying the AI plan summary, the gate verdicts
and the run link — had the commit SHA in its hidden identity marker, so a push
could never match the previous comment and always posted another. The
per-workspace comments therefore multiplied as *workspaces x pushes*: four
workspaces and four pushes measured seventeen Terrapod comments on one pull
request.

There is one comment now, and everything is in it. Each affected workspace is a
row of the table, and that row's AI summary and gate verdicts share the
workspace's own collapsed block beneath it, with the risk level and the first
failing gate in the summary line so the whole pull request triages without
expanding anything. A push edits that comment.

**Module pull requests change most.** Their comment was keyed on the workspace
id, so a module with ten linked workspaces put ten comments on one pull
request, each reposted on every push for the same reason. Every consuming
workspace is a row of one comment now.

**What happens to comments already posted.** They carry the old marker and will
never be matched again, so an open pull request keeps whatever per-workspace
comments it has collected and they stop updating. No cleanup is attempted:
Terrapod posts its one comment and edits that from then on. The stale ones are
harmless and finite — delete them by hand if they bother you, or let the pull
request merge. New pull requests after the upgrade only ever see one comment.

**Per-push visibility is unchanged**, which is what the per-commit identity was
introduced for. The commit status is still posted per commit, and a `terrapod
...` command is still acknowledged with a reaction on receipt and a reply when
it is dropped — so "did Terrapod see my push" and "did Terrapod see my command"
are both still answered next to the thing you did, without a comment per push.

### What does not break

- **The HTTP API accepts both shapes.** A scalar value is read as a one-element
  list, so existing automation posting `{"env": "dev"}` keeps working and needs no
  change.
- **Existing roles and policy sets are untouched.** Nothing is rewritten in the
  database; both shapes have always been valid there.
- **The web UI needs nothing.** The roles form now accumulates a repeated key
  instead of refusing it, and the policy-set form already supported several values
  per key.

### The workspace filter has `flag:` and `locked:`, and `status:` is only the run's status

**Affects:** anyone who bookmarks or shares a Workspaces filter containing
`status:locked`, `status:unhealthy`, `status:drifted`, `status:state-diverged` or
`status:vcs-error` (the page carries these over, with a few differences below),
and any deployment that uses `flag` or `locked` as a **label key**. It does not
change the HTTP API, and it changes no stored data.

`status:` used to carry two values that were not statuses at all. `status:locked`
matched a workspace's manual lock, and `status:unhealthy` matched "has at least
one health condition". They rode `status:` because reserving a new label key takes
that word away from every operator already using it as a label. The cost was that
`status:` stopped being one set of mutually exclusive values, which is what made it
impossible to let two `status:` terms mean "either": `status:locked status:errored`
was "locked **and** errored".

They are gone from `status:`, which now means only the run's status (thirteen
values, at most one per workspace; a workspace with no run matches none of them).
`needs-confirm` is a run that has planned and is not plan-only, so it is waiting
for someone to confirm it, and `planned` is a plan-only run that has planned:

| Before | Now |
|---|---|
| `status:locked` | `locked:true` (and `locked:false` comes with it) |
| `status:unhealthy` | `flag:state-diverged flag:no-agent-pool flag:no-live-agent-pool flag:vcs-error flag:run-errored flag:drifted flag:drift-errored` (all **seven** health conditions) |
| `status:drifted` | `flag:drifted` |
| `status:state-diverged` | `flag:state-diverged` |
| `status:vcs-error` | `flag:vcs-error` |

The **Health Issues** and **Locked** indicators on the workspace list insert
exactly these, so clicking one shows what it means and lets you delete a condition
from it. The `flag:` terms union, so the result is the set `status:unhealthy`
matched.

#### Old filters are rewritten when the page loads

A filter opened from a bookmark, a shared link or the tab's stored filter is
rewritten once, on load, using the table above, and the address bar then shows the
new form. Every other term is kept as written, a replacement term the filter
already has is not added twice, and a filter with none of these spellings is not
changed by the rewrite. Only load rewrites: a `status:drifted` typed by hand
afterwards is not carried over, and matches nothing (see the last point below).
Four things are not the same as before:

- **The three drift spellings are not an exact identity.** `status:` used to match
  the status the pill shows, and `flag:` reads the server's health condition. So
  `status:drifted` missed a drifted workspace whose pill showed `needs-confirm`,
  `state-diverged` or `vcs-error`, and matched a stale `drift-status` with drift
  detection off. After the rewrite it finds the first and no longer matches the
  second, which is the correction the Flags dropdown already made.
- **Two rewritten terms now mean "either".** `status:` terms used to intersect, and
  a workspace has one pill, so `status:drifted status:vcs-error` matched nothing;
  it becomes `flag:drifted flag:vcs-error`, which is drifted **or** VCS error.
  `status:unhealthy status:drifted` was "unhealthy and showing drifted" and is now
  every health condition, which is the same set as `status:unhealthy` alone. A
  rewritten term next to a run status still intersects, so
  `status:drifted status:errored` is now a drifted workspace whose latest run
  errored, where it used to match nothing, and `status:locked status:errored` and
  `status:unhealthy status:errored` keep their meaning.
- **`status:` is the run's own status, whatever the pill shows.** `status:errored`
  used to miss an errored run on a workspace whose pill showed `drifted`,
  `state-diverged`, `vcs-error` or `needs-confirm`; it now finds it. The Status
  dropdown counts use the same rule, so the number beside a row is what ticking it
  matches.
- **A `status:` or `flag:` value its dropdown does not offer matches nothing.**
  That is a typo such as `status:erored`, and also a removed spelling typed by hand
  after the page has loaded. A `status:` typo used to be ignored whenever another
  `status:` term was present, which widened `status:erored status:applied` to every
  applied workspace; now the list is empty and the term is in the filter bar, and
  `flag:nope flag:drifted` is empty too rather than every drifted workspace. The
  Status and Flags badges count only the distinct values their own dropdown offers.

**Two label keys become reserved.** `flag` and `locked` can no longer be used as
label keys, for the same reason `status` and `owner` cannot. `locked` was released
in 1.6.0 on the grounds that `status:locked` answered it; that spelling is gone, so
the reason is gone with it. A resource that already carries one of these keys
keeps working, but the next create or update that includes the key is refused with
a `422`. Rename the label first:

```sh
# workspaces, agent pools, registry modules and providers, autodiscovery rules
# and VCS connections all take labels; list the ones carrying either key
curl -s -H "Authorization: Bearer $TOKEN" "$TERRAPOD_URL/api/v1/workspaces" \
  | jq -r '.data[] | select(.attributes.labels | has("flag") or has("locked")) | .attributes.name'
```

That example finds workspaces only; check the other resource types the same way.

**What else changes for the better.** The Status dropdown now lists the run
statuses only. `state-diverged`, `vcs-error` and `drifted` moved to the new
**Flags** dropdown, where they are matched against the server's `health-conditions`
array instead of a derived status. That array is authoritative, and it fixes two
disagreements: a workspace awaiting confirmation shows `needs-confirm` and used to
hide an underlying `state-diverged` from `status:state-diverged`, and a workspace
with drift detection turned off but a stale `drift-status` showed the Drifted pill
with no drifted condition. The status **pill** is unchanged and still shows all
sixteen with its existing precedence. Three conditions (`no-agent-pool`,
`no-live-agent-pool`, `drift-errored`) had no filter at all before; the Flags
dropdown is the first way to ask for them individually.

**What this cannot do.** Because `flag:a flag:b` means "either", asking for two
conditions *together* is not possible. It was not before either: the roll-up was
all-or-nothing.

### A run held after its plan reports Terraform Enterprise's statuses

**Affects:** anything that reads a run's `status` and treats `planning` as "not
finished yet", and anything that expects a failed mandatory run task to error a
run. The `tofu`/`terraform` CLI is not affected, except that it now does the
right thing.

`api.config.runs.tfe_post_plan_decisions` selects this reporting, and **its
default is now `true`** — it was `false` through 1.x, and 2.0.0 flipped it, so
the new statuses arrive on the upgrade rather than when you opt in. Nothing is
locked out by it; what changes is the `status` a script or dashboard reads back
for a held run. Set it to `false` explicitly to keep the 1.x vocabulary. A run
that a post-plan gate holds now reports:

| before | after |
|---|---|
| `planning` + `blocked-by: run-task` (tasks running) | `post_plan_running` |
| `errored` (a mandatory task failed) | `post_plan_awaiting_decision`, held for an override or a discard |
| `planning` + `blocked-by: policy` | `policy_override` |
| `planning` + `blocked-by: security-scan` | `policy_override` |

`blocked-by` is reported exactly as before, so code that keys on it needs
nothing. The run also lists its policy checks and task stages, which is how
`tofu apply` now shows a failed policy and asks whether to override it, and how
`-auto-approve` overrides one for a caller allowed to. A speculative `tofu plan`
that a policy fails now exits non-zero, as it does on Terraform Enterprise.

Nothing in the database changes: the new statuses are only reported, and the
run is still stored as `planning`.

**What you must do before upgrading:**

1. Find automation that branches on `status == "planning"` or waits for
   `errored` after a run-task failure, and key it on `blocked-by` (unchanged)
   or accept the new statuses.
2. Try it ahead of time: send `X-Terrapod-Post-Plan-Decisions: tfe` from a
   script to see the new answer, or set `runs.tfe_post_plan_decisions: true`
   on a 1.x release to move the whole deployment, CLI included.
3. To keep the old answer for a while after upgrading, set
   `runs.tfe_post_plan_decisions: false`, or send
   `X-Terrapod-Post-Plan-Decisions: legacy` from the client that needs it.

See [post-plan-decisions.md](post-plan-decisions.md).

### `PolicyEvaluation` becomes `PolicyCheck` in the Go SDK

**Affects:** Go code importing `go-terrapod` that reads a run's policy results.
Nothing else — no API route is removed, the HTTP surface gains rather than
loses, and neither the `tofu`/`terraform` CLI nor the Terraform provider is
affected.

The SDK reported one `PolicyEvaluation` per policy **set** evaluated. It now
reports one `PolicyCheck` per **gate** per run, in the Terraform Enterprise
shape the CLI reads — one for the OPA policy sets (`Scope` `organization`) and
one for the security scan (`Scope` `workspace`), each present only when that
gate recorded something. The per-set rows did not disappear; they moved to where
a caller wanting that level of detail now asks.

| removed | use instead |
|---|---|
| `ListRunPolicyEvaluations(ctx, runID)` | `ListRunPolicyChecks(ctx, runID)` |
| `type PolicyEvaluation` | `type PolicyCheck` — `Status`, `Scope`, `IsOverridable`, `CanOverride`, and the `Passed` / `SoftFailed` / `AdvisoryFailed` counts |
| `(*PolicyEvaluation) IsBlocking()` | `check.Status == terrapod.PolicyCheckSoftFailed` |
| `PolicySetID`, `PolicySetName`, `EnforcementLevel`, `Outcome`, `OverriddenBy`, `OverriddenAt` | the same six fields on `PolicyEvaluationDetail`, via `RunComplianceReport.PolicyEvaluations` |
| `Result map[string]any` (the raw OPA result) | **no typed equivalent.** `GetPolicyCheckOutput(ctx, checkID)` returns the same information as plain text, per policy set and per policy |

**The `IsBlocking` replacement is exact, not approximate.** The old method
returned true when an evaluation was `mandatory`, had outcome `failed` or
`errored`, and had not been overridden. The server now applies that identical
predicate across a run's evaluations and reports `soft_failed` when any of them
matches, so one status read replaces a loop. Once such a check is overridden the
status becomes `overridden`, which the old field combination expressed as
`OverriddenBy` being set.

Three methods are **new** rather than renamed: `GetPolicyCheck`,
`GetPolicyCheckOutput` and `OverridePolicyCheck` — the last being how a caller
clears a held run, which previously had no SDK route at all.

**What you must do before upgrading:**

1. Replace `ListRunPolicyEvaluations` with `ListRunPolicyChecks`, and any
   `IsBlocking()` loop with the single `Status` comparison above.
2. If you read `PolicySetName` or `EnforcementLevel` per set, move that read to
   `RunComplianceReport.PolicyEvaluations`; it is a batched call, so fetching a
   report is cheaper than the per-run listing it replaces.
3. If you parsed `Result` to find which policy denied, read
   `GetPolicyCheckOutput` instead and expect text rather than a map. There is no
   typed form of the raw OPA result, deliberately — its shape is OPA's and not
   ours to freeze in an SDK contract.

See [policies.md](policies.md).

### The `auto_apply` boolean is removed — one setting, not two

**Affects:** HCL or Pulumi programs that set `auto_apply` on `terrapod_workspace`
or `terrapod_autodiscovery_rule`, or read it off the `terrapod_workspace` data
source; anything reading `auto-apply` from a workspace or autodiscovery-rule
document on **`/api/v1`**; and Go code using go-terrapod's
`Workspace.AutoApply`, `CreateWorkspaceRequest.AutoApply` or
`UpdateWorkspaceRequest.AutoApply`, or the MCP `auto_apply` field on
`terrapod_workspace_create` / `terrapod_workspace_update`.

**Not affected:** the `tofu`/`terraform` CLI and anything else speaking
`/api/tfe/v2`, where `auto-apply` is still returned (see below); the run
document's own `auto-apply`, which is what a particular run decided rather than
a workspace setting; and `terrapod_catalog_instance.auto_apply`, which is a
different setting again (see below).

One setting was described by two attributes: `auto_apply_mode`
(`never` / `always` / `create` / `create_update`) and an `auto_apply` boolean
that was its projection. Two attributes for one setting let a configuration
state a contradiction:

```hcl
resource "terrapod_workspace" "app" {
  name            = "app-prod"
  auto_apply      = false
  auto_apply_mode = "always"   # accepted, then resolved to "always"
}
```

which was accepted without complaint, resolved towards **more** automation than
the configuration asked for, and then failed the apply with "Provider produced
inconsistent result after apply" — by which point the workspace had already been
changed to auto-apply. With one attribute the contradiction cannot be written
down.

**What you must do before upgrading the provider:**

1. Delete `auto_apply` from every `terrapod_workspace` and
   `terrapod_autodiscovery_rule` block and state the mode instead —
   `auto_apply = true` becomes `auto_apply_mode = "always"`, and
   `auto_apply = false` becomes `auto_apply_mode = "never"`.
2. Repoint anything reading `data.terrapod_workspace.<name>.auto_apply` at
   `.auto_apply_mode`, comparing against `"never"` rather than against `false`.
   Note that attribute previously reported a **blank** string — it was declared
   and never populated — so a program that read it and found nothing was reading
   the defect, not an unset workspace.
3. Repoint anything reading `auto-apply` off a **`/api/v1`** workspace or
   autodiscovery-rule document at `auto-apply-mode`, again comparing against
   `"never"`. The key is gone from that surface; it is still on `/api/tfe/v2`.
4. In Go, replace go-terrapod's `AutoApply` with `AutoApplyMode` — a
   `*string` on both request types, and a `string` on `Workspace`. In an MCP
   client, replace `auto_apply` with `auto_apply_mode`.

A configuration that still names the boolean fails at **plan** time, before any
request is made, with Terraform's own *An argument named "auto_apply" is not
expected here*. Existing state needs no migration: the plugin framework ignores
a prior-state field the current schema no longer defines, so the stale value is
dropped on the next read rather than erroring.

**Writing `auto-apply` to the API still works, on every write path.** Create,
PATCH, bulk update and the autodiscovery-rule routes all accept the boolean and
map it onto a mode (`true` → `always`, `false` → `never`), because a client
written against the compatibility surface should not be refused for a change
that is ours. Sending **both** spellings in one request is still a `422` rather
than a guess — which is the whole point of the removal, so do not send the pair
to be safe.

**`/api/tfe/v2` still returns `auto-apply`.** It is derived as
`auto-apply-mode != "never"` instead of being stored, which is what the boolean
has always meant. That surface is frozen for `go-tfe` and the cloud backend,
both of which read the key by name.

#### The database column goes with it, and the rollout is briefly unavailable

The migration drops `workspaces.auto_apply` and `autodiscovery_rules.auto_apply`
(`runs.auto_apply` stays). It is a **contraction**, so unlike every other
migration in this release it cannot be rolled through transparently:

* **Stop 1.x API replicas before migrating, or accept a window of errors.** A
  1.11 replica reads `workspaces.auto_apply` on every workspace query, and
  1.11's readiness check has no handling for a schema that is *ahead* of its
  code — so it stays in the load balancer and fails those queries until it is
  replaced. This is stated as an expectation rather than worked around: it is
  the one shape of change that cannot be made invisible to a pod that predates
  it.
* **After the upgrade, 2.0 pods protect themselves.** The migration records
  itself in `schema_contractions`, and a 2.0 pod that finds a contraction
  revision outside its own revision graph refuses readiness rather than serving
  against a schema it cannot read. That covers every later contraction
  automatically.
* **Rolling back is supported and lossless.** `auto_apply_mode` is not
  touched, and `downgrade()` recreates the boolean and derives it from the mode
  exactly as every write path did before the drop — so a workspace on `create`
  or `create_update` comes back on that mode, not flattened to `always`. 1.x
  reads the pair and resolves it as it always did.

**`terrapod_catalog_instance.auto_apply` is unchanged.** It is not this setting:
it says whether the provision or reconfigure run that resource queues applies
without waiting for a human, which is a property of that operation rather than a
standing workspace setting.

See [terraform-provider.md](terraform-provider.md#auto_apply_mode).

### Two columns are renamed, so the API rollout has a brief window of errors

**Affects:** every deployment, but only for the length of one rolling upgrade, and
only if you run more than one API replica. Nothing you configure changes, and no
API, wire, config or Helm surface is removed.

Two migrations rename a column in place rather than adding one and dropping the
old a release later:

| renamed | on | why |
|---|---|---|
| `terraform_version` → `engine_version` | `workspaces`, `runs`, `autodiscovery_rules` | it pins the version of whichever engine the workspace runs, and two of the three engines Terrapod now supports are not Terraform |
| `hcl` → `structured` | `variables`, `variable_set_variables` | the flag answers whether a value is a raw expression rather than a string, which is the same question for Pulumi's stack config and Ansible's extra vars as it is for Terraform |

**What that costs you.** Migrations run as a pre-upgrade hook, so the schema is
renamed before any 2.0 pod exists. A 1.x pod then finds a revision its own
migrations have never heard of and reports **not ready**, so it is pulled from
the load balancer rather than left serving requests against a column that is no
longer there. The API is therefore *unavailable* from the moment the hook
completes until the first 2.0 pod passes its readiness probe — seconds to a
couple of minutes. It self-heals, no data is at risk, and nothing needs
re-running.

Unavailable is the better of the two outcomes: no request is served a wrong
answer and no write lands half-applied against a renamed column. But it is a
gap, not a trickle of errors, and it is worth planning for if you front Terrapod
with something that alarms on a hard outage.

**Scaling the API down does not remove the gap**, which an earlier version of
this page said it would. The hook runs before any new pod is created, so a single
replica is just as unready as three; what decides the length of the gap is how
fast one 2.0 pod reaches readiness. If you need a genuinely silent upgrade, take
a deliberate window: stop traffic, upgrade, resume.

**This is the last upgrade that behaves this way.** From 2.0 onward an API pod
stays ready when the schema is merely *ahead* of its code, which is what makes a
rolling upgrade zero-downtime for an additive migration (#2500). The fix lives in
2.0's image, so it cannot help the upgrade *into* 2.0 — the pods being replaced
are 1.x pods running 1.x code. A later release that genuinely removes a column
records itself in `schema_contractions`, and pods that predate it go not-ready
deliberately, as these ones do.

Terrapod's normal rule is expand/contract — add the new column, dual-write, drop
the old one a release later — precisely so this window does not exist. It is
deliberately not followed here: each of the five tables would carry two columns,
every write path would have to set both, and the dual-write would have to stay
correct across a release boundary for a column nothing reads. Nothing outside the
API touches the database, and the API and the schema ship together, so the
exposure is that one rollout and nothing else.

**The API is not renamed.** `terraform-version` keeps being accepted and returned
alongside the canonical `engine-version`, permanently — go-tfe reads it by that
name. See [api-reference.md](api-reference.md#engine-version-and-its-older-name-terraform-version).

### `registry.platform_tools.pulumi_version` is removed — the version is per workspace

**Affects:** a `values.yaml` written against a pre-release build of 2.0. **Neither
key ever shipped in a 1.x release** — Pulumi arrived during 2.0 development, and no
1.x chart carried either key — so an upgrade from 1.x has nothing to remove here.
The rest of this section is recorded for anyone who set them on a pre-release
build. Terraform and OpenTofu are untouched either way.

The Pulumi CLI version used to be one value for the whole deployment, pinned in
Helm. It is the workspace's now, in the same `engine-version` attribute a
Terraform workspace uses — so two Pulumi workspaces can sit on different CLI
versions, which is what every other per-workspace setting already allowed.

**If you set either key on a pre-release build:** delete
`api.config.registry.platform_tools.pulumi_version` and
`api.config.registry.platform_tools.pulumi_mirror_url` from your values. The
chart's schema rejects unknown keys, so leaving them in place fails `helm lint`
and the upgrade rather than being ignored. If you were pinning a version, set
`api.config.default_pulumi_version` to it instead — that is what a workspace
gets when it pins none. The mirror moved rather than vanished: it is
`api.config.registry.binary_cache.pulumi_mirror_url` now, beside the other CLI
tools, with `pulumi_version_index_url` alongside it for partial-version
resolution.

**What happens to a pre-release deployment's Pulumi workspaces.** They carry a
Terraform version in that column — typically `1.12` — because the
workspace-creation path filled it in from `default_terraform_version` and nothing
read it. Read as a Pulumi version it is nonsense, and the first run would ask for
a Pulumi 1.12 that has never existed. A migration clears it, so those workspaces
take the deployment default: the same behaviour they have had all along. Pin a
version on any workspace that wants a specific one.

**Air-gapped deployments:** the default version is still warmed for you, but a
workspace pinned to anything else now needs an explicit entry in the warm
manifest — the same rule that has always applied to a Terraform workspace on a
non-default version.

### Cloud-IAM database auth verifies the server by default

If `database.auth_mode` is one of the cloud-IAM modes and you have not set
`database.ssl_mode`, the TLS mode changes from `require` (encrypt, do not
verify the server) to `verify-full` (verify the certificate chain and the
hostname).

**Why it changed.** `require` is a faithful implementation of libpq's mode of
that name, and as a Postgres connection mode it is correct. What made it the
wrong default here is specific to IAM auth: the short-lived cloud token is sent
**as the database password**, so the connection that was not verifying its peer
was the one carrying a cloud credential. Anyone able to answer for the database
host could harvest it, and nothing about that was visible to you. AWS's own
guidance for RDS IAM authentication is `verify-full`, for the same reason.

**What you may need to do.** Verification needs CA material. Some managed
databases chain to a root the system trust store already carries and will keep
working untouched; others do not — the AWS RDS bundle is the common case. If a
connection now fails to verify, point `database.ssl_root_cert` at your
provider's CA bundle:

```yaml
api:
  config:
    database:
      ssl_root_cert: /etc/ssl/rds/global-bundle.pem   # mounted via api.extraVolumes
```

The API logs a warning at startup whenever a verifying mode is in effect with no
`ssl_root_cert`, naming both keys, so you do not have to work backwards from a
TLS error.

**To keep the old behaviour**, set it explicitly:

```yaml
api:
  config:
    database:
      ssl_mode: require
```

That is a deliberate choice to encrypt without verifying, and it is available on
purpose — but on a connection that carries a cloud credential, prefer supplying
the CA bundle.

Deployments using `auth_mode: password` or a Kubernetes secret are unaffected;
this module is inert unless an IAM mode is selected.

### The Python floor moves to 3.14

**Affects:** anyone who builds Terrapod's images themselves, overrides `BASE_IMAGE`,
or derives an image from one of ours. It does **not** affect operators deploying the
published images or Helm chart — those carry their own interpreter, and nothing about
the API, wire protocol, config, Helm values, or database schema changes.

Every image moves from `python:3.13-slim` to `python:3.14-slim`. If you build with a
`BASE_IMAGE` override, move it to a 3.14 base; if you derive an image and install
Python packages into it, note that site-packages is now
`/usr/local/lib/python3.14/site-packages`.

The 3.13 floor was never a preference — it was one dependency. `litellm` declared
`requires_python = <3.14` from 1.83.11, which pinned the whole project. That cap is
gone as of 1.99.0, so the floor moved with it, and 3.14 brings
[PEP 649](https://peps.python.org/pep-0649/) deferred annotation evaluation to a
codebase that leans heavily on typed models.

### A variable is identified by its category and key together

A variable used to be identified by its **key alone**, enforced by a unique
constraint on `(workspace_id, key)` and again when variables were resolved for a
run. Category was an attribute hanging off the variable rather than part of its
name. Identity is now `(category, key)`.

**Nothing you have breaks, and you need change nothing to upgrade.** The database
constraint is widened, not narrowed, so every existing variable already satisfies
it; no values move and nothing is deleted. What changes is what becomes possible,
and one behaviour you may have been relying on without knowing.

**You can now hold the same key in two categories.** Previously a workspace could
have only one variable named `region` whatever its category, so an input variable
and an environment variable could not share a name — an ordinary thing to want,
and refused. You had to delete one first, on a live workspace, with no way to
stage the change. Both can now exist.

**A variable set variable is no longer silently dropped by a workspace variable
of the same key in a different category.** This is the part worth checking. When
a variable set supplied `env:region` and the workspace also had `terraform:region`,
the workspace one replaced the set's entry entirely — the environment variable was
*absent from the run*, not merely lower precedence. After the upgrade both are
delivered. If a run of yours depended on that disappearance, it will now see an
environment variable it did not see before.

To find out whether this affects you, look for a key that exists in more than one
category across a workspace and the variable sets reaching it. Precedence itself
is unchanged — priority sets beat workspace variables beat non-priority sets — it
simply now applies within a category rather than across all of them.

**If you roll back, variables that only the new identity could hold are
deleted.** A 1.x schema cannot represent two categories sharing a key, so the
downgrade removes the surplus rather than refusing — a rollback you cannot rely
on is worse than one that costs something. The rule is that the **oldest row per
key survives**: a collision can only exist because the second variable was added
after upgrading, so what remains is exactly what you had before. Each removal is
printed by the migration. If you have staged an engine migration this way and
then roll back, you will need to add those variables again.

**If you use `go-terrapod` directly**, `GetVariableByKey` takes a category:

```go
// before
v, err := client.GetVariableByKey(ctx, workspaceID, "region")
// after
v, err := client.GetVariableByKey(ctx, workspaceID, "terraform", "region")
```

A key-only lookup could not stay: under the new identity it would have to choose
between two real variables, and it chose by list order. The provider, the
migration tool and the MCP server are updated; only your own code needs this.

**`terrapod_variable_delete` in the MCP server** now refuses a key that names more
than one variable, listing the categories, rather than deleting whichever it found
first. Pass `category` to choose. `terrapod_variable_set` upserts on
`(category, key)`, which also fixes a quieter bug: setting a key with
`category=env` on a workspace that already had that key as `terraform` used to
re-categorise the existing variable instead of creating a new one.

### One variable category for every engine's parameters

**Nothing you have breaks, and you need change nothing to upgrade.** If you set
`category = "terraform"` — in the provider, through `tfci`, in an `/api/v2`
request, or in the UI — it keeps working and keeps reading back as `terraform`.
That is the overwhelming majority of configurations and it is unaffected.

**What changed.** Each engine has exactly one channel for "the parameters the
platform supplies to this run": Terraform's input variables, Pulumi's stack
config, Ansible's extra vars. They are the same role and only the delivery
differs, so they are now one category rather than one per engine. It is stored as
`native`, and the runner decides the delivery from the workspace's engine.

**The name you see depends on the surface you ask.** The TFE-compatible surface
(`/api/tfe/v2` and its `/api/v2` alias) returns `terraform` and always will —
`tofu`, `terraform` and `tfci` hold that as a constant, so changing it would be a
compatibility break. Terrapod's own `/api/v1` returns `native`. On input,
`terraform`, `native` and `pulumi_config` are all accepted on either surface.
This is exactly the arrangement `structured` already has with `hcl`.

**The variable routes are now served on `/api/v1` as well**, which is new and
purely additive. Nothing moved; `/api/v2` serves them as it always did.

**`pulumi_config` is gone as a stored category.** It existed only in
pre-release builds of 2.0 and never shipped. The migration folds every such
variable into `native`, and the name is still accepted on input, so a script or
`terrapod_variable` resource written against it keeps applying. The provider
treats `terraform`, `native` and `pulumi_config` as one value and keeps whichever
you wrote, so none of them drifts — you need change nothing, though `terraform`
is the clearest thing to settle on.

**If a workspace held both**, the migration keeps the **oldest** row per key and
deletes the rest, printing each removal — two rows that were `terraform:region`
and `pulumi_config:region` become one `native:region`. This can only affect a
deployment that ran a pre-release build.

**Two read-only signals are removed**, and their absence is the point rather than
a loss: a variable's `applies-to-engine` attribute, and the workspace's
`variables_not_consumed` health condition. Both reported that a variable sat in a
category its engine would never read. With one category that state cannot arise.
Neither was ever in a release. If you match on health-condition codes, drop
`variables_not_consumed` from the list.

**If you use `go-terrapod` directly**, `Variable.AppliesToEngine` is removed for
the same reason. Compare categories with the new `SameCategory` rather than `==`:
`GetVariableByKey` already does, so it finds the same row whichever name you pass,
but your own comparisons are right only until something reads from the other
prefix.

### The five SAML assertion checks are strict by default

**Affects:** every deployment using SAML. **A misconfigured provider stops being
able to log in**, so work through the table below before you upgrade.

Five per-provider SAML checks arrived with the 1.7.7 and 1.8.2 security releases
(`GHSA-hgx9-xwfp-5qcr`). On those lines all five default to `false`, because a
patch release must not change what a running deployment does — a destination check
that starts rejecting assertions mid-week is an outage, not a fix. **From 2.0 all
five default to `true`.** The implementation is unchanged; only the default moved,
so a provider that already sets these explicitly is unaffected.

| Setting | What it starts requiring | Check this first | If your IDP cannot do it |
|---|---|---|---|
| `validate_destination` | the assertion's `Destination` and `Recipient` name **this** deployment's ACS URL | the ACS URL Terrapod builds is the one you registered with the IDP — the provider's own `acs_url`, else `auth.callback_base_url`, else `external_url`, plus the SAML ACS path | `validate_destination: false` |
| `validate_in_response_to` | the assertion answers the `AuthnRequest` this login sent, and carries an `InResponseTo` at all | your IDP echoes `InResponseTo` on the `Response` element, and you do not rely on IDP-initiated sign-on | `validate_in_response_to: false` |
| `reject_replayed_assertions` | each assertion id is used once, remembered in Redis for the rest of its validity window | Redis is reachable from every API replica (it already must be — sessions live there) | `reject_replayed_assertions: false` |
| `want_assertions_signed` | the signature is on the assertion itself, not only on the enclosing message | your IDP signs the assertion; Azure AD, Okta and Auth0 all do by default | `want_assertions_signed: false` |
| `reject_deprecated_algorithm` | no SHA-1 signature or digest (`RSA-SHA1`, `DSA-SHA1`, `SHA1`) | your IDP signs with SHA-256 | `reject_deprecated_algorithm: false` |

**The ACS URL is the one to get right**, because `validate_destination` is the
check with a configuration prerequisite rather than an IDP prerequisite. Set
`auth.sso.saml[].acs_url` when a proxy rewrites the path between your IDP and
Terrapod; otherwise `auth.callback_base_url` has to be this deployment's
externally-reachable URL. A SAML provider with no absolute ACS URL is **refused**
rather than waved through, and the refusal names the keys to set.

The quickest way to upgrade without surprises is to set all five to `true` on your
current 1.x release, confirm a login still works, and then upgrade — at which point
the defaults and your config agree. Relax one at a time if a login fails; each
failure message names the check that refused it (see
[`docs/authentication.md`](authentication.md#assertion-validation)).

### A web session ends when the roles behind it change, and has a hard ceiling

**Affects:** anyone signing in to the web UI. **Nothing to configure**, but your
users will notice being signed out in cases where they previously were not.

A session carried the roles resolved at sign-in and nothing pushed a change to it,
so a demoted user kept their old roles — `admin` included — for the rest of the
session (`GHSA-pwrq-j4cv-w7qg`). Two things change.

**A role change now reaches live sessions.** A reduction signs the user out; a
widening adds the role in place and signs nobody out. The full table is in
[`docs/authentication.md`](authentication.md#a-sessions-roles-and-when-they-change-under-it);
the cases that will be new to your users are:

* removing a role assignment, or a PUT that drops one, signs that user out;
* narrowing a custom role's grant — removing a capability, turning `allow-all`
  off, editing its scope rules — signs out **everyone holding that role**;
* deleting a custom role signs out everyone who held it;
* an admin password reset signs that user out everywhere. Their API tokens are
  left alone, because a routine rotation that broke someone's automation would be
  a worse trap than the one being closed; *deactivate* is what revokes everything.

Editing only a role's description, or adding a capability to it, signs nobody out.

**And a session has an absolute ceiling.** `auth.session_absolute_ttl_hours`
defaults to **24**, measured from sign-in, and the 12-hour sliding window is
clamped to it — so a session a polling browser keeps warm now ends after a day
instead of living indefinitely. Raise it if that is too short for you, or set it
to `0` to restore the old unbounded behaviour (not recommended: it is what bounds
how long anything resolved at sign-in can outlive a change to it).

```yaml
api:
  config:
    auth:
      session_absolute_ttl_hours: 24   # or 0 for the pre-2.0 behaviour
```

Sessions open across the upgrade are capped from their own sign-in time, so some
of them will end shortly after you upgrade rather than at the 24-hour mark.

### An IdP group can no longer grant `admin` or `audit`

Role resolution took IdP group names verbatim, so a group called `admin` granted
platform admin (`GHSA-22vg-4g2w-7w34`). It no longer does, from either OIDC or
SAML, however the group is named or prefixed.

**Check this before upgrading if your admins get their role from a group.** Run

```sql
SELECT provider_name, email, role_name FROM platform_role_assignments;
```

and if that returns nothing while your administrators currently sign in through an
IdP group, they will lose `admin` at the upgrade. Grant it deliberately first,
either with a platform role assignment or with a `claims_to_roles` rule on the
provider entry you already have:

```yaml
api:
  config:
    auth:
      sso:
        oidc:
          - name: okta
            issuer_url: https://okta.example.com/
            client_id: "..."
            claims_to_roles:
              - claim: groups
                value: "platform-engineering"   # the group, named as the IdP names it
                roles: ["admin"]
```

A rule is written by whoever administers Terrapod; a group name is written by
whoever administers the directory. That difference is the whole point, and it is
why a rule naming the same group is accepted while the bare group is not.

The local admin account is unaffected, so a deployment is not lockable out of
itself — but recovering that way is worse than spending a minute on the query above.

**`role_prefixes` is also a filter now,** where it used to strip a matching prefix
and pass everything else through. If you set it, a group without one of those
prefixes is ignored rather than taken as a role name. That is what the setting
always read as, and it narrows rather than widens — but if you relied on the
pass-through, those roles stop arriving.

### Listeners identify by certificate fingerprint, not by sending the certificate

**Affects:** nobody, in the sense that there is nothing to do. Recorded because it
changes what is on the wire.

A listener used to send its whole certificate, base64-encoded, in
`X-Terrapod-Client-Cert` on **every** request. It now sends the certificate's SHA-256
fingerprint in `X-Terrapod-Client-Cert-Fingerprint` instead. The API issued that
certificate, so at issuance it records the public key and the expiry against the
fingerprint — which is everything the certificate was being used to carry.

**No configuration, and no upgrade order.** A listener learns which form to send from
the join and renew responses that already give it its identity. An older API does not
ask, so an older or newer listener talking to it keeps sending certificates; a newer API
still accepts certificates, so an older listener works unchanged. A mixed pool is fine
in either direction.

**Nothing is weakened.** Expiry is still checked against the recorded value by the same
clock rather than left to a cache TTL, and proof of possession is enforced identically —
a fingerprint is public material on every request, exactly as replayable as the
certificate it replaces. What goes away is X.509 parsing of attacker-supplied bytes in
the authentication path.

**Why it was worth doing**: it is what makes a post-quantum CA possible. An ML-DSA-65
certificate is ~10 KB base64-encoded, over nginx's default 8 KB per-header buffer, and
ML-DSA-87 with its signature header exceeds Node's 16 KiB total. With only the signature
header left, every ML-DSA size fits. See
[post-quantum readiness](post-quantum.md) and
[runners.md](runners.md#identifying-by-fingerprint-rather-than-by-certificate).

### Listeners must prove they hold their certificate's private key

**Affects:** any pool still running a listener image older than 2.0.

A listener authenticates with `X-Terrapod-Client-Cert`, the certificate the CA
issued it at join. A certificate is **public material** and it travels on every
request, so until 2.0 that header was effectively a bearer token: anyone who
observed one call could replay it until the certificate expired, and every check
the API made — CA signature, expiry, name lookup, fingerprint — was satisfied by
the copy just as well as by the holder.

From 2.0 each request is also signed with the private key the CA returns once at
join, binding it to one method, one path and a single-use nonce inside a 60-second
window. Both listener authentication paths enforce it, including the SSE event
stream.

**A listener image older than 2.0 does not sign, so it gets `401` on every
call — the SSE event stream included.** It therefore never connects, never
claims a run, and the pool dispatches nothing. That is the failure to expect:
the pool goes quiet, not noisy.

It also does not fail cleanly, and the reason is in the 1.x code rather than in
the API: a pre-2.0 listener could not tell a *rejected* certificate from a
*transient* error, because `_renew` returned the same `None` for both. So a
rejection retried for ever instead of surfacing. 2.0 splits them
(`_CertRejected` against `_JoinTransient`) and that is what makes
`on_cert_rejected` possible — but the listener holding the old code gets none of
it.

(This paragraph previously said `renew` "is not retried and falls back to the
join token", and that the listener "re-registers under a fresh name on every
renewal cycle and churns pool membership". Both halves were wrong, and wrong in
the direction that sends an operator hunting churn when the real symptom is
silence. `_CertRejected`'s own docstring records why: *"the documented fallback
never happened and a rejected cert retried for ever."*)

So either upgrade every listener in every pool before the API, or set:

```yaml
api:
  config:
    agent_pools:
      require_listener_proof_of_possession: false
```

and remove it once the fleet is upgraded. The setting honours an explicit
`false` — it is rendered with `hasKey`, not `| default`.

**Clock skew matters now.** The signature carries a timestamp and is rejected
more than 60 seconds either side of the API's clock, so a listener cluster whose
clock has drifted further than that fails to authenticate. That is a real failure
mode on long-running VMs and in nested virtualisation.

### An OIDC login needs an email the provider vouches for

The email claim is the principal everywhere in Terrapod: it selects role
assignments, owns workspaces and names token owners. Before 2.0 the OIDC connector
took it straight from the merged claims and checked nothing, so a provider that
lets a user set their own address could hand an attacker a victim's identity.

From 2.0 a login is refused when the claims carry no `sub`, carry no `email`, or
report `email_verified` as false. **A login whose claims simply omit
`email_verified` is also refused**, because an address nobody vouches for is one
the person logging in may have chosen.

That last case is the one that can stop a working deployment logging in: some
providers verify email without sending the claim. If yours is one of them, set it
per provider:

```yaml
api:
  config:
    auth:
      sso:
        oidc:
          - name: my-idp
            issuer_url: https://idp.example.com/
            client_id: "..."
            require_email_verified: false
```

An explicit `email_verified: false` is still refused with that set — the relaxation
covers a missing claim, not a provider telling us the address is unverified. The
key honours an explicit `false` (it is rendered with `hasKey`, not `| default`).

### An API token's roles are resolved against the provider it was minted under

Role assignments have always been keyed by provider *and* email. Token role
resolution only ever matched on email, so a token inherited every role assigned to
that address under **any** configured provider — up to platform admin. With more
than one login source, an account at the weakest one was enough.

From 2.0 a token records the provider of the identity it is bound to, and
resolution joins on it. The same applies to the container registry, the package
proxies and Slack-initiated actions, which resolved roles the same way.

**Tokens minted before the upgrade have no recorded provider, and resolve to no
roles at all.** They are not silently given every provider's roles, because
guessing is what the original defect did. The migration attributes what it can
prove — a token whose owner has a local account with a password is marked `local` —
and leaves the rest unattributed. Anything unattributed logs a warning naming the
token id when it is used, so:

```sql
SELECT id, bound_to, description FROM api_tokens WHERE identity_provider IS NULL;
```

Re-mint those, or expect 403s from automation that used them. A `terraform login`
token is re-minted by logging in again.

**`require_external_sso_for_roles` now applies to tokens too.** It was enforced
only at login, on the session's roles, so a token minted by a local account carried
the restricted roles regardless. A local-provider token now has them dropped from
its resolved set — the token keeps working for everything else rather than being
refused outright, since automation cannot be prompted to go and log in via SSO.

### A role assignment can be pinned to an IdP subject

Role assignments are keyed by provider and email. Email is the weaker half of an
identity: a provider that lets a user change their address, or an operator recycling
one, moves the grant to a different person.

An assignment may now carry a `subject` — the IdP's `sub` claim. Unpinned is the
default and behaves exactly as before, matching on provider and email; every existing
assignment is unpinned, so **nothing changes on upgrade**. Pinned, it matches only
that subject, and a credential that cannot prove its subject matches unpinned
assignments only.

Pin the grants that matter most, which in practice means `admin` and `audit`:

```hcl
resource "terrapod_role_assignment" "platform_admin" {
  provider_name = "okta"
  email         = "admin@example.com"
  role_name     = "admin"
  subject       = "00u1a2b3c4d5e6f7g8h9"  # the IdP's `sub` for this person
}
```

`subject` is Optional+Computed, and that matters when an identity has several
`terrapod_role_assignment` resources: the pin belongs to the identity, not to one
grant, so an instance that does not name it keeps whatever is already pinned rather
than clearing it. Set it on one of them, or on all of them to the same value.

The UI shows a pin read-only. A `sub` is an opaque provider-issued string, so it is
set as code or through the API rather than typed into a form.

### Terrapod owns the token signing key, and a derived one is replaced rather than adopted

**Affects:** every deployment. Most need to do nothing before upgrading.

One key signs runner tokens, run-task callback tokens, download tickets and
Slack link tokens. It used to come from the Helm chart, and failing that was
derived from `sha256(database_url)` — which hands token forgery to anyone
holding database credentials (GHSA-hc47-q72v-4vcm). Terrapod now generates it
and stores it in the database, read on every startup, the same way it has always
owned the listener certificate authority.

**What happens on upgrade, with nothing configured.** A deployment that has
executed runs **adopts** its existing `sha256(database_url)` key rather than
minting a new one, so tokens already in flight keep verifying — a key change
mid-apply means an apply that succeeds and then cannot upload its state, which
leaves the workspace flagged as diverged. The adopted key is still derivable
from the database URL, so **startup warns until you replace it**. A deployment
that has never executed a run has nothing in flight and generates a strong key
immediately.

**What to do before upgrading: nothing.** `api.config.require_strong_secrets` is
on by default from 2.0, and it is safe to be, because the case that used to make
it unsafe is gone. A key derived from the database URL is now **replaced with a
generated one on the first startup** rather than adopted, so no deployment is left
holding one for the switch to object to. An unset `api.tokenSigningKey` is the
normal, strong case and is not reported at all.

**What that restart costs**, so it is not a surprise: replacing the key
invalidates every token minted under the old one. Four short-lived families share
it — runner tokens, run-task callback tokens, download tickets and Slack link
tokens — so **runs executing across the restart fail their API calls and need
re-running**, and a run task dispatched before the upgrade and answered after it
fails its HMAC. Download tickets and Slack links are minutes-long and will simply
be re-issued. **Nothing stored is affected**: this key protects no data at rest.
The row holding it is itself an encrypted column, so it is protected *by* the
encryption key rather than the other way round, and no other encrypted column is
touched.

If you would rather control the key yourself, supplying `api.tokenSigningKey`
still wins on every startup and is never copied into Terrapod's own store — then
the replacement above never happens, because a configured key is read before the
table is.

**If you already supply `api.tokenSigningKey.existingSecret`, nothing changes.**
A supplied key still wins, on every startup, and Terrapod does not read its
stored key at all — so rotating your own Secret still takes effect. Your key is
deliberately not copied into Terrapod's table: that would make the first value
you ever supplied win for ever and silently ignore every later change.

**The generated Secret is gone.** The chart no longer renders
`<release>-token-signing`, because a random value in a rendered manifest is not
a pure function of its inputs — under `helm template`, which is what Argo CD and
Flux run, the generating branch minted a fresh key on every render. If you
deploy through a GitOps controller, the whole class of problem goes with it:
there is nothing to re-mint and nothing for a pruning controller to delete.
The existing Secret carries `helm.sh/resource-policy: keep`, so Helm leaves it
behind rather than deleting it. It is inert once you are on 2.0 — **but delete
it only after confirming you do not reference it** from
`api.tokenSigningKey.existingSecret`, because if you do, it is your key and
still live.

`api.tokenSigningKey.existingSecret` and `existingSecretKey` are unchanged, so
no values edit is required.

### The engine on/off switch is removed

**Affects:** a `values.yaml` written against a pre-release build of 2.0. **The
switch never shipped in a 1.x release** — no 1.x chart had an `engines:` block to
set — so an upgrade from 1.x has nothing to remove here. It is recorded because the
block existed on `main` through 2.0 development, and because the table below is
what changes if you were relying on it.

`api.config.engines.ansible.enabled` and `api.config.engines.pulumi.enabled` are
gone, along with the `engines:` block that held them. Because
`values.schema.json` refuses keys it does not declare, a `values.yaml` that still
sets them **fails `helm lint` and `helm upgrade`** rather than ignoring them —
which is the useful direction: it tells you at upgrade time instead of leaving
dead configuration behind.

```yaml
# remove this block entirely
api:
  config:
    engines:
      pulumi:
        enabled: true
      ansible:
        enabled: true
```

**There is nothing to replace it with, and nothing to decide.** The platform
offers every engine it can run; a deployment that uses only Terraform or OpenTofu
simply never names another one. Switching an engine off never deployed less — it
left routers unmounted and filtered a list — and an engine's CLI is still fetched
only when a run of that engine happens, so a Terraform-only deployment is
unaffected either way.

**What this does change,** if you were relying on the switch:

| was | now |
|---|---|
| `GET /api/v1/engines` omitted a disabled engine | lists every engine the build contains |
| creating a workspace with a disabled engine was refused | accepted; the engine must simply be one Terrapod can run |
| the Pulumi service surface was unmounted | always mounted (nothing there is reachable without a Pulumi workspace to name) |

**There are no per-capability switches either, so there is nothing to use
instead.** An earlier revision of this guide pointed here at
`api.config.registry.oci.enabled` and `api.config.registry.package_cache.enabled`
as the surviving way to stop a *surface* serving. Those are now removed too — see
[Every cache is always on](#every-cache-is-always-on-and-the-enabled-flags-are-removed).
If your reason for switching an engine off was to shrink the surface, the answer
is that there is nothing to shrink: a cache or proxy you never call does no
background work and holds no storage.

### `api.config.default_ansible_version` is removed

**Affects:** a `values.yaml` written against a pre-release build of 2.0. **The key
never shipped in a 1.x release** — no 1.x chart carried any ansible setting at
all — so an upgrade from 1.x has nothing to remove. It is recorded for anyone who
set it on a pre-release build, and because the two questions it used to answer now
have separate answers worth knowing.

```yaml
# remove this line entirely
api:
  config:
    default_ansible_version: "2.21.5"
```

Because `values.schema.json` refuses keys it does not declare, a `values.yaml`
that still sets it **fails `helm lint` and `helm upgrade`** rather than ignoring
it — which is the useful direction, since the setting no longer corresponds to
anything.

**Nothing replaces it, because it was answering two different questions at
once.** They now have separate, better answers:

| question | before | now |
|---|---|---|
| which ansible does the **API** use to read an inventory? | the workspace's pinned version, installed into a virtualenv on first use via `pip install ansible-core==…` through the PyPI pull-through cache, with this setting as the fallback | one `ansible-core` pinned in the API image at build time. Not configurable, because parsing a static inventory file is one stable operation done once, server-side |
| which ansible runs a workspace's **playbooks**? | the same value, conflated with the above | the workspace's `ansible-version`, naming an ansible-core **line**, which selects its execution-environment image — where the line genuinely matters, because it decides which target Pythons a playbook can reach |

**Your workspaces keep the versions they carry.** `ansible-version` is still a
per-workspace attribute, still settable on create, PATCH, bulk update and the
autodiscovery rule template, and nothing rewrites existing values. What changed
is what the value selects. New workspaces that name none take the platform's
current line rather than a value from your `values.yaml`.

**If you pinned a patch** (`2.21.5`), that is accepted and still means its line —
there is one execution environment per line, so the patch component names no
image of its own. The default for a new workspace is now written as a line
(`2.21`), which keeps a workspace on that line's newest patch as the image is
rebuilt for upstream fixes.

**The PyPI pull-through cache is unaffected** and still serves Pulumi's language
SDKs and a collection's own Python dependencies. What was removed is the
ansible-specific layer on top of it: the API no longer fetches an ansible at run
time, so an inventory read can no longer fail because an index was unreachable.

### An execution environment must run as uid 1000

**Who this affects: deployments that set `api.config.ansible.execution_environments`** — the
label→URI map naming your own EE images. Terrapod's own published EE images already run as
uid 1000 and need nothing.

1.x asked an EE for "a uid able to read the shared volume", and satisfied it with an
`fsGroup`: the sidecar's `runAsUser` was deliberately left unset so an image running as any
non-root user worked. 2.0 pins `runAsUser`/`runAsGroup` to **1000** on the EE container.

The reason is the per-host capture (#1928). The orchestrator and the EE now exchange two
files on the shared volume — the callback plugin one way, its event stream the other — and
with the uids guaranteed equal those are `0600` rather than group-readable. The shared
volume is a pod-scoped `emptyDir`, so group-readable was never reachable from outside the
pod; this narrows the grant to what the work needs rather than closing an exposure.

**What to check.** An image whose `USER` is a different uid is still *started* as 1000
(Kubernetes applies `runAsUser` regardless of the image's own `USER`), so the question is
whether it can *function* as 1000:

```sh
# As the uid Kubernetes will use, against your own image:
docker run --rm --user 1000:1000 <your-ee-image> sh -c '
  id -u && ansible --version >/dev/null && echo CONFORMS'
```

Two ways it can fail, both measured while building the EE images:

- **no passwd entry for 1000** — a task dies `KeyError: getpwuid(): uid not found`;
- **a HOME that uid cannot write** — `DEFAULT_LOCAL_TMP` resolves under `/` and ansible dies
  inside `import ansible.constants`.

Fix either by building the image with `USER 1000` and a passwd entry for it (what Terrapod's
own EE images do), or by adding one to the image you have.

**You will not meet this mid-run.** The EE agent asserts the uid at the sidecar's startup
probe, ahead of the binary checks, so a non-conforming image fails at pod start naming the
uid — rather than part way through a playbook on a file it cannot read, which is where the
older, looser contract would have sent you.

### A machine credential holds secrets only — four connection fields are gone

**Affects:** an `ansible_machine_auth` credential written against a pre-release
build of 2.0, and any inventory referring to one of the four fields below. **The
category never shipped in a 1.x release**, so an upgrade from 1.x has nothing to
do; this is for alpha and beta adopters, whose inventories may contain
`${terrapod:web-key.user}`.

`user`, `become`, `become_method` and `become_user` are no longer fields of the
category. What remains is `private_key`, `known_hosts`, `password` and
`become_password` — secrets, plus the one file that is not a secret because a
host's public key is public.

**The rule the four failed is that a credential holds what must not reach the
resolved inventory.** None of them is secret and none is a file, so substituting
one put a plain value into the resolved inventory — the opposite of what the
category is for. The placeholder is pull-based, so an inventory author was
already writing `${terrapod:web-key.user}` by hand; for a non-secret that is
strictly worse than writing `ansible_user: deploy` in the same file, which has
identical visibility, one less indirection and one home for the value instead of
two. Become settings also differ legitimately per host and per group, while a
credential is referenced by name from many hosts.

`become_password` stays, because it is a secret and ansible has no
`ansible_become_password_file` — so it can only ever be a variable, which is
exactly why it needs the log redactor.

**Move each value into the inventory**, where it is visible in a diff and
settable per host or per group:

| was, in the credential | now, as an inventory variable |
|---|---|
| `user` | `ansible_user` |
| `become` | `ansible_become` |
| `become_method` | `ansible_become_method` |
| `become_user` | `ansible_become_user` |

```yaml
# before -- the credential carried the connection settings, and the inventory
# pulled them back out one placeholder at a time
all:
  hosts:
    web1:
      ansible_user: "${terrapod:web-key.user}"
      ansible_become: "${terrapod:web-key.become}"
      ansible_ssh_private_key_file: "${terrapod:web-key.private_key}"

# after -- the non-secrets are written where they are read, and the credential
# is referenced only for the secret it holds
all:
  hosts:
    web1:
      ansible_user: deploy
      ansible_become: true
      ansible_ssh_private_key_file: "${terrapod:web-key.private_key}"
```

**Nothing stops working while you do this, and nothing is silently dropped.** The
two halves are deliberately asymmetric:

| | |
|---|---|
| a stored credential carrying a retired field | the retired names are stripped on read and the **secrets are still delivered**, so the credential goes on working. No migration, and no action needed until you edit it |
| editing that credential in the UI | the form writes the narrowed envelope back, so any edit at all cleans the row up. You do not have to find the retired fields — the inputs are already gone |
| writing one through the API with a retired field | `422`, naming the field and listing the ones the category carries |
| an inventory still referring to `${terrapod:web-key.user}` | the configure is **refused before anything runs**, naming every reference it could not resolve |

That last row is the one to plan around: it is a loud, actionable failure rather
than a silent one, but it is still a failure, so an inventory referring to a
retired field needs the edit above before its next configure.

There was a window in which this was not true. On `v2.0.0-alpha.1` a stored
credential carrying a retired field was refused on read and then **dropped
without an error or a log line** — the runner reported that no credentials had
been declared, and every host came back unreachable naming neither the credential
nor the field. If you are upgrading from alpha.1 and saw that, the credential
itself was never damaged: it delivers again on this release with nothing to
repair.

### An explicit `= ""` clears an optional string, and removing the line no longer does

**Affects:** Terraform configurations that clear an optional string attribute by
deleting its line, on five attributes; and any Go program importing
`go-terrapod` that builds an `UpdateWorkspaceRequest`.

Five attributes become `Optional + Computed`:

| resource | attribute |
|---|---|
| `terrapod_workspace` | `vcs_repo_url`, `vcs_branch`, `vcs_connection_id` |
| `terrapod_agent_pool_token` | `description` |
| `terrapod_gpg_key` | `source_url` |

**What changes is what *removing* the line means.** Before, deleting the
attribute from your configuration asked for a clear; now the diff is suppressed
and the stored value is kept, and you clear by setting it explicitly:

```hcl
resource "terrapod_workspace" "example" {
  name = "example"

  # Clears the binding. Deleting these lines no longer does.
  vcs_repo_url      = ""
  vcs_branch        = ""
  vcs_connection_id = ""
}
```

**It replaces a broken removal with a defined one rather than taking away a
working affordance** — which is the whole reason the trade is worth making.
Deleting those lines never cleared the binding: the SDK's update struct carried
them as plain `string` with `,omitempty`, so an empty value was dropped before
serialisation and the server's `PATCH` then merged, leaving the stored value
exactly as it was. The configuration said one thing, the deployment did another,
and the plan showed the difference again on every run. So the behaviour you had
was a perpetual diff, not a clear.

**And the explicit form did not work either, which is the defect this fixes.**
An `Optional + Computed` attribute plans an explicit `""` as `""`, so the
framework then requires `""` back from the apply — and both legs dropped it: the
write leg through `,omitempty`, and the read leg by mapping the server's `""` to
null. Either one alone produced

```
Error: Provider produced inconsistent result after apply
```

on the one configuration that asked for the value to be cleared. The two legs
are fixed together, because a fix to either on its own still fails.

#### The Go SDK change, for anyone importing `go-terrapod`

Four fields on `UpdateWorkspaceRequest` become `*string`:

```go
// before
req := terrapod.UpdateWorkspaceRequest{VCSBranch: "main"}

// now
branch := "main"
req := terrapod.UpdateWorkspaceRequest{VCSBranch: &branch}
```

They are `AnsibleExecutionEnvironment`, `VCSRepoURL`, `VCSBranch` and
`VCSConnectionID`. This is a **compile break**, deliberately: a pointer is the
only way the struct can distinguish "leave this alone" (`nil`) from "set it to
empty" (a pointer to `""`), and that distinction is what a partial update needs.
`CreateWorkspaceRequest` is untouched — a create has no stored value to leave
alone, so an absent field there takes the column default and a plain `string`
says everything it needs to.

`vcs-connection-id` now also travels as an attribute alongside its JSON:API
relationship, because a relationship cannot express a clear; the server reads
either, and an empty attribute is what removes the binding.

**What does not break.** `terrapod_workspace.ansible_execution_environment`
keeps its `Optional`-only schema, so removing *that* line still clears it — the
server has no value of its own to supply for an unset label, and making it
`Computed` would write `""` into state against a configuration that never set it
and diff for ever. Its explicit `= ""` round-trips too, decided from what the
configuration asked for as well as what the server answered. No other attribute
changes shape, no state migration is needed, and a stored value is never
rewritten by the upgrade itself.

### Downloading a protected configuration-version archive needs module `registry:read` too

**Affects:** anyone reading configuration-version archives through the API on a
workspace provisioned from a **self-contained** catalog item. If you have no
self-contained items, nothing changes.

Until 2.0 a configuration-version archive was governed by workspace
`config:read` alone. A self-contained catalog item publishes a registry
module's own archive as the root configuration, so that archive carries
registry bytes — and reading it through the workspace door was a way to obtain
module content the caller might have no registry grant for.

So a **protected** archive now requires both workspace `config:read` **and**
module `registry:read`, and that applies to the download, to a mint of a
download ticket, and to each side of a diff. A caller holding only one of the
two gets 403 where 2.0 previously returned bytes.

Two consequences worth planning for rather than meeting:

- **Historic archives are fail-closed.** A configuration version written before
  this release has no recorded provenance, and the server will not guess. Such
  a version is denied unless it is plainly an ordinary one — no module id, not
  a catalog workspace, and produced by one of the familiar sources (`tfe-api`,
  `cli`, `vcs`, `drift-detection`) — in which case it reads as unprotected and
  behaves as before. Anything else, including an archive whose module has since
  been deleted, is denied.
- **A download ticket authorised at mint stays valid for up to 30 minutes**
  even if the grant behind it is revoked in the meantime, and a ticket minted
  for an ordinary configuration version cannot open a protected archive.

**What to do:** give anyone who downloads archives from catalog-provisioned
workspaces `registry:read` on the modules behind those items. During a mixed
version rollout an older replica keeps serving the old behaviour, so the
tightening appears gradually rather than at one instant.

### Reading a catalog item no longer returns its authored defaults and choices

**Affects:** anything reading `/api/v1/catalog-items` or
`/api/v1/catalog-items/{id}` — a third-party script, an agent, or a provider
binary built before the change. Provisioning and reconfiguring are unaffected.

A catalog item's `variable-options` entries are **projected to six keys** on an
ordinary read — `name`, `hidden`, `sensitive`, `description`, `type`, `required`
— so an entry's authored `default` and its `options` list are no longer in the
document. A provider template's `body` comes back `null` by the same rule.

The reason is the same one that moved a catalog instance's variable values (the
entry above): an item exists to narrow a module, and part of narrowing it is
fixing inputs the provisioner must not choose or must not see. An authored
default and a choice list are that authoring, and returning them to every reader
made the `hidden` and `sensitive` overlays advisory. Unknown metadata is dropped
rather than filtered, because a nested default or choice list inside a key
nobody has enumerated is still the authoring.

**This is the kind of change least likely to be noticed before it bites**, and
the reason is worth stating plainly: the route, the attribute names and the
status code are all unchanged. Only the content moves, so **no contract snapshot
and no schema check reports it**. A consumer that reads `variable-options[].default`
and writes it somewhere will start writing nothing at all.

**To recover them**, ask explicitly and hold platform `admin`:

```
GET /api/v1/catalog-items/{id}?include-sensitive-values=true
```

A caller without platform `admin` asking for them gets **403**, not a quietly
reduced document — the refusal is the answer, because a silent projection is
what this entry is about.

**What to do.** If you are choosing a value for an input, the
**interface** surface is the one to read: `GET /api/v1/catalog-items/{id}/interface`
answers "what may I supply here" for a chosen version, which is the question a
default and a choice list were being used to answer indirectly. The Terraform
provider, the web UI, go-terrapod and the MCP tools were all moved to send or
document the opt-in, so an up-to-date consumer needs no change; a script of your
own that was reading the plain document does.

### A human read of a catalog instance's variables no longer returns their values

**Affects:** anything reading `/variables` on a workspace provisioned from a
catalog item — a person in the UI, a script, an agent. Runs are unaffected.

A catalog item exists to narrow a module, and part of narrowing it is fixing
inputs the provisioner must not choose, or must not see. Until 2.0 those
values were readable straight back off the workspace's variables, which made
the item's `hidden` and `sensitive` overlays advisory rather than real.

A static native (or `terraform`-category) variable on a catalog-managed
workspace is now returned with `value: null`, `sensitive: true` and
`version-id: null` when the item marked it sensitive, when the item hid it, or
when **the item's definition can no longer be tied to this instance** — the
last being deliberately fail-closed, because guessing which inputs were hidden
at provision time is exactly the guess that would leak one.

**This is the change least likely to be noticed before it bites**, and the
reason is worth stating: the route, the attribute names and the status code are
all unchanged. Only the content moves, so no contract snapshot and no schema
check reports it. A consumer that reads a value and writes it somewhere will
start writing `null`.

**What to do:** read catalog inputs from the catalog surface rather than the
workspace's variables — `terrapod_catalog_instance_get` and the catalog API
return the non-sensitive subset explicitly, which is an honest answer rather
than a masked one. A reconfigure that omits `input_values` keeps the stored
set, so a round trip through the catalog surface is lossless even for the
values it does not show you.

### Listing variable sets is filtered by workspace reach

**Affects:** any **non-admin** principal that lists variable sets, reads one by
id, or lists a set's variables -- a person in the UI, a script, an agent, or a
`terraform plan` refreshing a `terrapod_variable_set` resource under a non-admin
token. Platform `admin` and `audit` are unaffected and still see everything, and
every *write* was already platform `admin`, so nothing a non-admin could change
has moved.

Until 2.0 these three reads authenticated and then authorized nothing. Any
principal who could log in could enumerate every variable set in the deployment,
and through `GET varsets/{id}/relationships/vars` every variable `key` and
`sensitive` flag in each. Values were masked; the inventory was not -- and for a
set carrying a credential, the inventory is most of what you would want to know
before going looking for it.

A set is now visible when it **reaches at least one workspace you hold
`workspace:read` on**. Reach covers an explicit assignment and an
`assignment-rule` match, computed by the same function the injector uses, so the
filter cannot disagree with the matcher about who receives a credential. A
**global** set reaches the whole estate and stays visible to everyone.

Two consequences worth knowing before you upgrade:

- **A set assigned to nothing is visible only to `admin` and `audit`.** That is
  the honest reading of the rule rather than an oversight: it reaches no
  workspace, so no workspace grant can reach it.
- **`GET varsets/{id}` and `GET varsets/{id}/relationships/vars` answer `404`,
  not `403`,** on a set you cannot see. A distinguishable `403` would let ids be
  walked to learn which sets exist, which a filter on the collection alone cannot
  close.

`meta.pagination.total-count` on the list is now the count of what the caller can
see, because the filter runs before the page is sliced.

**What to do:** nothing, if your variable sets are assigned to workspaces or are
global — which is the normal arrangement, and those stay visible to everyone who
can read a workspace they feed. If you rely on a non-admin seeing a set that is
assigned to nothing, assign it, make it global, or give that principal `audit`.
The admin variable-sets page in the UI is already admin-gated, so it is
unaffected.

### A run's status on `/api/tfe/v2` is always one `go-tfe` defines

**Affects:** anything branching on `status` from the **TFE-compatible** surface —
`go-tfe`-based automation, `tfci`, a script reading `/api/tfe/v2/runs/{id}`. The
native `/api/v1` surface is **unchanged** and still reports Terrapod's own
vocabulary verbatim.

Two statuses had been going out on that surface since the beginning and are not
`tfe.RunStatus` values at all, so a client's `switch r.Status` fell through every
case:

| Terrapod status | reported on `/api/tfe/v2` before | and now |
|---|---|---|
| `queued` | `queued` (not a TFE status) | `plan_queued`, or `apply_queued` for a standalone configure |
| `canceling` | `canceling` (not a TFE status) | `applying` |

`canceling` folds to `applying` rather than to the terminal `canceled`
deliberately. A client that reads `canceled` concludes the run is finished while
its Job is still winding down and its state upload has not happened;
`VALID_TRANSITIONS` reaches `canceling` only from `confirmed`, `applying` and
`configuring` — never from `planning` — so a canceling run is always apply-side,
and `applying` is both parseable and true until it reaches `canceled` for real.

`queued` folds by phase because Terrapod's `queued` means "waiting for a runner
to claim it", and the dispatcher claims an ordinary run as a plan and a
standalone configure as a configure. That is the same reading that already folds
`configuring` to `applying`.

**It reaches go-terrapod, and through it the provider, MCP and
terrapod-migrate**, because `go-terrapod` reads a run from `/api/v2/runs/{id}` —
the TFE alias — rather than from the native surface. That is pre-existing and
not new with this change: it has always received the folded vocabulary, which is
why a `configuring` run has always arrived there as `applying`. `Run.Status` is
a bare `string` with no constant set, so nothing in the SDK needed changing, and
nothing in the provider or MCP compares the literal. A third party importing
go-terrapod and matching `"queued"` will need to match `"plan_queued"`.

**What to do:** nothing, if you read the native surface or use the `terraform` /
`tofu` CLI — the CLI could not interpret the old values either, so this can only
improve what it does. If you have automation that matches the literal strings
`queued` or `canceling` **against `/api/tfe/v2`**, point it at `/api/v1`, which
reports the stored status and always did, or match the new values. A fold is now
enforced in both directions by `test_run_status_contract.py`: every status the
TFE surface reports must be one `go-tfe` defines, and the native surface must
report the stored status verbatim.

### The UI's default theme is light, and dark is a per-user toggle

The web UI defaulted to dark through 1.x and **defaults to light from 2.0**
(#2337). The dark theme is kept, not removed: each user can switch to it with
**Account → Dark theme** (the account drawer on a phone). The choice is
stored in a `terrapod-theme` cookie in that browser and rendered on the server,
so it loads without a flash of the light theme.

There is still **no Helm value or config key that sets the default** for
everyone, and the UI does not follow the browser's `prefers-color-scheme`. A
deployment that wants dark for every user by default changes `DEFAULT_THEME` to
`'dark'` in `web/src/lib/theme.ts`; a user's own choice still wins over it.

Dark is restored exactly rather than approximately, which is a property of how
the themes are built rather than a promise: the dark values are Tailwind's own
plus the `brand` ramp and are declared nowhere, and light is a single
`:root:not(.dark)` override that wins on specificity. So `class="dark"` takes
the override out of play and leaves the stock values — dark has nothing to
drift from.

Listed here because no gate, snapshot or test will tell you about it: nothing
fails, the UI simply looks different until each user flips the toggle.

### A platform tool is verified against its publisher's signature by default

**Affects:** anyone who pins `opa_version`, `trivy_version`, `checkov_version` or
`syft_version`, and anyone whose network allowlists outbound hosts.

`registry.platform_tools.verify` moved from `checksum` to `signature`. This is
the one default in 2.0 that flipped on a key a **1.x chart shipped**, so unlike
most of this guide it affects an operator who has never edited that block.

What it adds is a second opinion about *who published* the binary, on top of the
checksum that already had to pass. Trivy and Syft publish Sigstore bundles
alongside their checksums; `opa` and `checkov` do not, so those two stay at
`checksum` in effect however this is set.

**It fails open where that is the honest answer.** If the trust root or the
signing material cannot be *fetched* — an air-gapped mirror, a transient 503, no
egress to `https://tuf-repo-cdn.sigstore.dev` — the checksum has already passed,
so the tool is admitted and the run records `signature-unavailable`. Nothing
breaks; you lose the second opinion.

**It fails closed where the signature genuinely does not verify**, which is
correct and is the case to know about before you meet it. The signer identity is
pinned per tool, and trivy's embeds both the release tag and a workflow
filename — so a version you have pinned, published from a differently-named
workflow, is refused rather than degraded.

```yaml
api:
  config:
    registry:
      platform_tools:
        # 1.x shipped `checksum`. Set it back if you pin a version whose release
        # is signed differently, or if `off` was what you needed (see above).
        verify: checksum
```

### The web pod gains a `storage-rewrite` init container

**Affects:** anyone who **pins `web.image.tag`** or mirrors images into an
internal registry, plus any deployment whose admission policy, `LimitRange` or
quota enumerates containers. Everything else needs no action.

A presigned URL from the **filesystem storage backend** is no longer served
through the BFF's `/api/*` route handler. From Next 16.4.5 a route handler cannot
emit a `Content-Length` at all — the header is in `FORBIDDEN_HEADERS` and the
body is always piped, so Node sends chunked — and some clients require a length.
Pulumi declines a plugin download outright (`expected -1 bytes but copied
18043696`) and docker's registry client needs one on a blob HEAD. Buffering does
not help: a buffered `Response`'s body is still a stream and takes the same pipe.

Next's own proxy, which an **external rewrite** uses, does preserve it. So that
one family of GETs is an external rewrite now. Traffic still enters through the
web pod, and these are GETs, so the request-body streaming the BFF rule protects
is not involved.

A rewrite destination is baked into `.next/routes-manifest.json` at build time,
so the entrypoint rewrites a placeholder from `API_URL` at pod start and
**refuses to start if it did not take** — a future Next release that changes that
format fails loudly rather than leaving those clients silently back on chunked
encoding. The web container runs `readOnlyRootFilesystem: true`, so it cannot
patch the file in place: the init container runs the same image with `--emit`,
writes the patched copy into an `emptyDir`, and the web container mounts it over
that one file with `subPath`.

**The one way this bites you: a pinned or mirrored web image.** `server-entry.mjs`
arrives with this change, so a 2.0 chart running a 1.x web image runs an init
container against a file that does not exist — non-zero exit,
`Init:CrashLoopBackOff` on every web replica, and the UI down. Pull the new image
with the chart, or unpin the tag so it tracks `appVersion`. Rollback is clean,
because the patch lives in an `emptyDir` and nothing else was touched.

```yaml
web:
  # Both default as shown; neither needs setting.
  storageRewrite:
    enabled: true
  initResources:   # a one-shot ~15 KiB JSON rewrite, not a server
    requests: { cpu: 50m, memory: 64Mi }
```

`initResources` declares limits, and Kubernetes takes a pod's effective request
as `max(sum of containers, max of init containers)` — so a namespace with a tight
`ResourceQuota` on `limits.cpu` or `limits.memory` can reject a web pod it
previously admitted.

**Do not set `storageRewrite.enabled: false` on a real deployment using the
filesystem backend.** It exists for the Tilt dev loop, which regenerates `.next`
at runtime; with it off the placeholder stays in the manifest and storage URLs
resolve to a host reserved never to resolve. Operators on S3, Azure Blob or GCS
are unaffected in substance — those presign against the provider — but the init
container is rendered regardless, which is why the admission note above applies
to everyone.

### `backup.prefix` is normalised, and refuses a prefix Terrapod sweeps

**Who is affected:** operators who set `api.config.backup.prefix` (or
`backup.prefix` in the chart) to something other than a plain prefix like
`backups/`. A default install sets `backups/` and is unaffected.

Three changes, all of them refusals or normalisations at startup:

| you set | 1.x did | 2.0 does |
|---|---|---|
| `./backups/` | stored it verbatim | normalises to `backups/` |
| `/backups/` | stored it verbatim | normalises to `backups/` |
| `""` (or `.`, or `/`) | the chart rewrote it to `backups/`; a hand-written config or env var made it `/` | **refused** — `helm lint` fails, and the job exits 1 naming the setting |
| `vcs_archives/` (or anything under it) | accepted | **refused** |

**If you set a `./`- or `/`-prefixed value on S3, Azure or GCS, move your existing
dumps.** Those backends store the key verbatim, so your dumps are at
`./backups/…`; after the upgrade the job writes to and lists `backups/…`, and the
old objects are still there but are no longer found by the DR drill or by
retention. Copy them to the normalised prefix, or set `prefix` to the literal
value you want without the leading `./`.

**On the filesystem backend the same setting was already broken**, which is why
this changed: `pathlib` drops the `.`, so a dump written under `./backups/` landed
at `root/backups/` while `list_prefix("./backups/")` matched nothing. Retention
never pruned and the drill reported "no backups found" on a store that held them.
After the upgrade those dumps are found, and retention applies to them — so if you
have been accumulating dumps there for longer than `retention.days`, expect the
first run after the upgrade to prune them. Check what is there first if that
matters.

**`vcs_archives/` is refused because Terrapod deletes everything under it by age**
— `vcs.archive_cache_retention_days`, 7 days by default, with no filter on what
the objects are. A backup written there was being destroyed after a week. If you
were using it, move the dumps to a prefix of their own before upgrading; nothing
is deleted by the upgrade itself, but the job will refuse to start until the
setting changes.

The other prefixes Terrapod writes to (`cache/`, `uploads/`, `registry/`, `oci/`,
`policies/`, `module_overrides/`) are **not** refused: nothing sweeps them by age,
so dumps there are not deleted. They are merely mixed in with unrelated objects.
See [Disaster recovery](disaster-recovery.md).
### `ListVarsetWorkspaces` returns the exclusion report alongside the rows

**Who is affected:** anyone importing `go-terrapod` and calling
`ListVarsetWorkspaces`. Nothing inside this repository called it, so the
provider, `terrapod-migrate`, `terrapod-publish` and the MCP server are
unaffected.

The signature gains a second return value:

```go
// 1.x
rows, err := client.ListVarsetWorkspaces(ctx, varsetID)

// 2.0
rows, exclusion, err := client.ListVarsetWorkspaces(ctx, varsetID)
```

Discard it with `_` if you do not want it; nothing else about the call changes,
and the rows are identical.

**Why it is not an addition.** The endpoint has always returned
`meta.exclusion` — what a rule's `exclude` removed, and which entries match
nothing — and the SDK parsed `data` and dropped `meta` on the floor. That mattered
more than an unread field usually does, because it was the server's stated reason
for *accepting* an exclusion that matches nothing: a standing rule may come to
match later, so refusing at save time would reject a rule that is merely
premature, and the report is what flags it instead. That reason only holds if the
report reaches somebody, and it reached a raw `curl` and nothing else.

A third return value is the shape the SDK already uses for a list with meta
(`PackageCacheTotals`, `VCSArchiveCacheTotals`), so this is the convention rather
than a new one.

**`VarsetExclusionMeta.Present` is the field to read first.** False means the set
has no usable exclusion at all — it is global, has no rule, the rule has no
`exclude`, or the rule names a refused dimension and so matches nothing. Without
it, `Excluded: 0` is ambiguous: "nothing was excluded" and "there is nothing to
exclude with" are different answers and an operator acts on them differently.

**And `Excluded` counts removals from the RULE MATCH**, which is not the same as
"workspaces that stopped receiving the set". A workspace that is also assigned
explicitly still receives it, and still appears in the rows beside this with
`AssignmentSource` `"explicit"`. The field comment says so, because the number is
literally accurate and easy to read as the stronger claim.

### Six provider inputs become blocks, and three of them stop meaning "leave alone"

Six inputs on the Terraform provider change shape. Two were opaque JSON strings
and four were nested attributes; all six are now blocks, which is the idiomatic
HCL and what `for_each` and dynamic blocks assume.

| 1.x | 2.0 |
|---|---|
| `terrapod_provider_template.parameters_json = jsonencode([...])` | repeated `parameter { ... }` blocks |
| `terrapod_catalog_item.variable_options_json = jsonencode([...])` | repeated `variable_option { ... }` blocks |
| `terrapod_variable_set.assignment_rule = { ... }` | one `assignment_rule { ... }` block |
| `terrapod_autodiscovery_rule.ansible_collections = [{...}]` | repeated `ansible_collection { ... }` blocks |
| `terrapod_autodiscovery_rule.run_task_templates = [{...}]` | repeated `run_task_template { ... }` blocks |
| `terrapod_workspace.ansible_collections = [{...}]` | repeated `ansible_collection { ... }` blocks |

**Read the rest of this entry before upgrading an autodiscovery rule or a
workspace.** Three of the six are a change of MEANING and not only of syntax.

#### What you gain

A parameter's `name`, `type` and `description` are readable in a plan again. The
JSON string carried a sensitive default, and a schema cannot mark sub-fields of a
string, so the whole attribute took `Sensitive` and a plan redacted the entire
list even when nothing in it was secret. Only the value leaf is masked now.

A misspelled field is refused instead of ignored. `requried = true` inside a JSON
string round-tripped, was stored, and was silently dropped by everything that read
it; the server keeps these in an unvalidated JSONB column, so the provider is the
only place you can be told.

And one changed description no longer re-diffs the whole blob.

#### `default` and `options` are still JSON, and only those two

```hcl
parameter {
  name         = "region"
  description  = "Which region to deploy into"
  required     = true
  default_json = jsonencode("eu-west-1")
  options_json = jsonencode(["eu-west-1", "us-east-1"])
}
```

They stay encoded because the server accepts any JSON type there and
terraform-plugin-framework does not permit a dynamic type inside a repeated block
— *"Dynamic types inside of collections are not currently supported"* — and a
block is a collection. Its own suggested alternative is to collapse the block back
into one opaque attribute, which is what this change removes. Every other field is
typed.

#### The behaviour change: omitting a list no longer leaves it alone

**This affects three inputs: `terrapod_autodiscovery_rule.ansible_collection`,
`.run_task_template`, and `terrapod_workspace.ansible_collection` — and note all
three are now SINGULAR**, because a repeated block is written one at a time. The
server's own wire keys are unchanged, so this renames what you write, not what is
stored.

As list attributes they had three states, and the provider sent a different
request for each:

| you wrote | 1.x sent | meaning |
|---|---|---|
| nothing | the key was **omitted** | leave whatever the rule holds |
| `= []` | `[]` | clear it |
| `= [{...}]` | the list | set it |

A block list has two states, so the first is gone. **Writing no block now clears
the value**, where it previously left it untouched.

So before upgrading, for every `terrapod_autodiscovery_rule` **and every
`terrapod_workspace`** in your configuration: if it does **not** declare
`ansible_collection` (or, on a rule, `run_task_template`) and the object holds
collections or run-task templates set elsewhere — through the UI, the API, or a
bulk update — write them out as blocks, or the next apply removes them.
`terraform plan` will show the removal, so a reviewed plan catches it; this entry
exists so it is not a surprise in the plan.

**On an upgrade FROM 1.x, only `run_task_template` is in scope here.** Measured
against `release/v1.11`'s provider schema: `run_task_templates`,
`parameters_json`, `variable_options_json` and `assignment_rule` all shipped in
1.x, and `ansible_collections` — on the workspace and on the rule alike — did
not. It first appeared in a 2.0 pre-release, so a 1.x configuration cannot be
setting it and the paragraph above applies to `run_task_template` only. The
paragraph below describes a protection a 1.x operator never had.

**The workspace one is the one to check most carefully** *if you are already on a
2.0 pre-release*, because it is the one that was deliberately protected. It was
`Optional + Computed` with
`UseStateForUnknown` and a plan-time *warning* when a configuration stopped
managing it, precisely so a value set outside Terraform survived an apply by a
configuration that did not mention it. A block cannot carry any of that, so that
protection is gone: the warning no longer fires and the value no longer survives.
Eight sibling workspace attributes — `agent_pool_ids`, `var_files`,
`trigger_prefixes`, `drift_ignore_rules`, `security_scan_skip_rules`,
`inventory_paths`, `playbooks`, `oidc_audiences` — keep that behaviour and are
unaffected.

`terrapod_variable_set.assignment_rule` is **not** affected: a single rule is
written or not written, with no third state to lose.

#### `terrapod_workspace` keeps its data source as an attribute

The `terrapod_workspace` **data source** still exposes `ansible_collections` as a
list attribute, and that is deliberate rather than an inconsistency: a data source
is read-only, so there is no configuration to declare blocks in and nothing for
the block form to buy.

#### Pulumi

The bridge pluralises a block name that is not already plural, so `parameter`
becomes `parameters` and `variable_option` becomes `variableOptions`. The
committed schema carries the new shape.

The same rule means the two renamed autodiscovery blocks cost a Pulumi program
nothing: `ansible_collection` pluralises straight back to `ansibleCollections`,
so that half of the schema is byte-identical across the rename.
