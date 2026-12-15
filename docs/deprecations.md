# Deprecations

This page is the authoritative list of **deprecated** Terrapod surfaces — parts of
the public API, wire protocol, configuration, or Helm chart that are scheduled for
removal in a future major release. It is the human-readable companion to the
machine-readable `Deprecation` / `Sunset` headers the API emits (see below), and it
is governed by the compatibility guarantees in
[versioning-and-support.md](versioning-and-support.md).

**It also records behaviour changes, per release, and those are the bulk of this
page.** A behaviour change is not a deprecation — nothing is being removed and
there is no sunset date — but what Terrapod does differs from the release before
it, so somebody upgrading needs to know. They live under the
`## Behaviour changes in …` headings.

That is the division of labour with
[upgrading-to-2.0.md](upgrading-to-2.0.md), which is scoped to **surfaces that
break**: a route, config key, flag, attribute or response shape that is removed,
renamed, or made stricter in the major. A behaviour change belongs here even when
it lands in 2.0 and even when it needs an operator edit — so do not expect to
find one in both pages, and do not move one there on the strength of this page's
title. The upgrade guide may still foreground a behaviour change whose impact is
broad and silent, as it does for policy sets evaluating on a configure, but that
is a deliberate exception rather than the default home.

## The promise

Terrapod does **not** remove or rename anything on a public surface without notice.
Every removal goes through a deprecation window:

1. The thing is **marked deprecated** — it keeps working exactly as before, but the
   API advertises a sunset date (and, for endpoints, emits deprecation headers).
2. The deprecation is **announced** here and in the release notes, with a
   replacement and a migration note.
3. It stays working until **both** two minor releases **and** eight weeks have
   passed, whichever is later (and it never disappears in a MINOR or PATCH). The
   wall-clock floor is there because minors can land quickly — a window measured
   only in releases shrinks whenever we ship faster.
4. It is **removed only in the next MAJOR**, on or after the published sunset date.

If you keep your consumers (runner/listener images, `go-terrapod`,
`terraform-provider-terrapod`, your `values.yaml`) reasonably current — within the
[supported skew window](versioning-and-support.md) — a deprecation will always reach
you as a warning before it can reach you as a break.

## How to read the API's deprecation signal

A deprecated HTTP endpoint returns its normal body and status, plus these response
headers (per the IETF Deprecation draft and [RFC 8594](https://www.rfc-editor.org/rfc/rfc8594)):

| Header | Example | Meaning |
|---|---|---|
| `Deprecation` | `true` | This endpoint is deprecated. |
| `Sunset` | `Wed, 30 Jun 2027 00:00:00 GMT` | The date on/after which it may stop working (removed in a MAJOR). |
| `Link` | `<https://…/docs/deprecations.md>; rel="deprecation"; type="text/html"` | Where to read what to use instead. |

Automated clients should surface a `Deprecation: true` response as a warning in
their logs and plan a migration before the `Sunset` date. Nothing breaks at the
moment the header appears — it is advance notice.

**All three deprecated prefixes emit the signal.** Until 2.0 only
`/api/terrapod/v1` did: `/api/v2` and `/v1/providers` were listed in the table
below with a floor, and this page told clients to act on headers that never
arrived for them, so a `go-tfe` client on `/api/v2` had no notice at all (#2817).
The middleware now derives its subject from the same map the tests read, so a
fourth deprecated prefix is signalled by being added to it rather than by someone
remembering to extend a list.

Check it against a running deployment rather than taking this page's word for it:

```sh
curl -sI https://terrapod.example.com/api/v2/ | grep -iE 'deprecation|sunset'
curl -sI https://terrapod.example.com/api/v1/ | grep -iE 'deprecation|sunset'  # none — canonical
```

## Removed without a deprecation window (v1.9.0)

One surface was removed outright rather than deprecated, under the security
exception in [Versioning & Support](versioning-and-support.md). It is listed here
because the policy otherwise says a surface never disappears in a MINOR, and a
reader checking whether that held needs to find the answer rather than infer it.

| Surface | Removed in | Why there was no window | What to use instead |
|---|---|---|---|
| The `terrapod merge` pull-request comment command | v1.9.0 | Commenting was not authorization: on earlier releases anyone who could comment on a pull request could merge it through Terrapod. A deprecation window means shipping that for two more minors. ([`GHSA-x4jp-5g4j-f8rr`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-x4jp-5g4j-f8rr), critical) | Merge on the provider. Terrapod's only self-initiated merge is workspace-configured auto-merge after a successful apply. The other comment commands (`plan`, `apply`, `unlock`, `help`) still exist and now require push access to the repository. |

This is a wider use of the exception than its own wording allows — it covers
tightening a permission, "never removing a route, an attribute, or a config key",
and a comment verb is a command surface. Named rather than quietly stretched.

## Behaviour changes in the next release

### Overriding a gate needs `run:override`, not `workspace:settings`

Releasing a run held by a failed policy set, enforced security scan or AI policy
gate (`POST /runs/{id}/actions/override-policy`, `override-security-scan`,
`override-ai-policy`, `POST /policy-checks/{id}/actions/override`, and the
`permissions.can-override` flag) now needs the new `run:override` capability.
It is in the `admin` preset, so built-in admin and workspace owners keep it.
Overriding a failed **run task** stage is unchanged and still needs
`run-task:manage`.

| if you | then |
|---|---|
| use built-in `admin`, or own workspaces | nothing to do |
| have custom roles holding `workspace:settings`, managed in the UI or API without a stored capability list you maintain | nothing to do: the upgrade migration adds `run:override` to each of them, so what they can do does not change |
| **manage a role as code with an explicit `capabilities` list** (`terrapod_role` in Terraform/OpenTofu, the Pulumi provider, or the API) that holds `workspace:settings` | **add `run:override` to that list before the first apply after upgrading.** The migration adds it to the stored role, so the next plan shows `run:override` being removed (with Pulumi, after a `pulumi refresh` or `pulumi up --refresh`), and applying that plan strips it and the role loses override. The authored list is the source of truth, so the provider cannot keep a token your configuration does not name. A role authored by level (`workspace_permission = "admin"`) needs nothing |
| create a custom role after the upgrade | `workspace:settings` alone no longer overrides, which is deliberate. Grant `run:override` where you want it, with or without `workspace:settings` |
| downgrade | the downgrade removes `run:override` from every role, since the previous release rejects a capability it does not know the next time a role is edited. **On the previous release `workspace:settings` alone overrides again**, so a role you tightened after the upgrade (holding `workspace:settings` but not `run:override`) regains override |

### A linked commenter's PR commands are checked against their Terrapod capabilities

A `terrapod plan`, `apply` or `unlock` comment from a VCS account a Terrapod user
has [linked](vcs-workflows.md#linking-your-vcs-identity) now needs, on each
workspace, the capability the API checks for the same action, on top of push
access: `run:apply` (or `run:apply-destroy` for a destroy) to apply, `run:apply` to
re-plan (plus `run:cancel` when a live run is cancelled), and `workspace:lock` to
unlock your own lock, with `workspace:force-unlock` for anyone else's. Nothing
changes for a commenter who has not linked an account, and links are new in this
release, so no existing deployment's commands change on upgrade.

The new switch `api.config.vcs.require_identity_mapping_for_commands` (default
`false`) refuses those three commands from an unlinked account. While it is off,
an unlinked commenter with push access can still break anyone's lock with
`terrapod unlock`, and a linked user refused by RBAC can revoke the link to fall
back to push access alone. Set it `true` when Terrapod's RBAC should bind on this
surface; link every commenter's account first. See
[Who may run which command](vcs-workflows.md#who-may-run-which-command).

Terrapod no longer acts on an **edited** comment command it cannot attribute, which
previously ran as the comment's author whoever edited it. A comment read by polling
(GitLab always; GitHub when the webhook did not arrive first) is skipped once edited,
by anyone, including its author; a GitHub webhook edit runs only when the author made
it. Post a new comment instead of editing one.

A linked account whose Terrapod user is deactivated or idle past
`auth.bound_token_idle_days` is refused, with a reply saying so, rather than treated
as unlinked. Links are new in this release, so no existing command changes.

One API change rides along: `POST /workspaces/{id}/actions/unlock` by a principal
with an **empty email** (a detached service token) no longer counts a lock id of
`lock-` as its own, so releasing such a lock now needs `workspace:force-unlock`.
Before, any empty-email principal holding `workspace:lock` could release a lock
another empty-email principal had taken.

### `terrapod override`, and overridden gates in the PR comment

A new comment command, `terrapod override [-W <workspace>] [reason]`, releases the
soft-failed gates holding a pull request's runs: every affected apply-then-merge
workspace, or the one `-W` names. It needs a [linked](vcs-workflows.md#linking-your-vcs-identity)
account whatever `vcs.require_identity_mapping_for_commands` says, and the linked
user's `run:override` (`run-task:manage` for post-plan run tasks) on each
workspace; it does **not** need push access. The pull request's author is refused
unless `api.config.vcs.allow_author_override` (default `false`) is set. See
[Overriding a gate from the pull request](vcs-workflows.md#overriding-a-gate-from-the-pull-request).

The PR status comment changes with it: a gate released by an override used to be
listed as passed and is now marked `overridden` (with the VCS account and reason
for a comment override), the workspace's summary counts the overrides instead of
saying "all gates passed", and a held workspace's comment invites
`terrapod override`. The GitHub webhook payload for a comment now records whether
the event was an edit, and an edited `terrapod override` is never acted on.

### Checkov is fetched from Terrapod's releases, not upstream's

**Act before upgrading if you run air-gapped or allowlist egress by host.**

Upstream stopped publishing `checkov_linux_arm64.zip` after 3.3.21, so every
security scan on an arm64 runner errored. Terrapod now builds the Linux Checkov
binaries from upstream's own tag, lockfile and PyInstaller spec and publishes
them itself, and `checkov_mirror_url` / `checkov_checksum_api_url` default to
Terrapod's own releases instead of `github.com/bridgecrewio/checkov`.

| if you | then |
|---|---|
| left both keys at their defaults | nothing to do. The chart's pinned `checkov_version` is a version Terrapod publishes, and arm64 now works |
| **mirror or allowlist by host** | **add `github.com/mattrobinsonsre` and `api.github.com` (or seed your mirror from Terrapod's releases) BEFORE upgrading** — otherwise the fetch fails and every scan errors |
| **pin a `checkov_version` explicitly** | check it is a version Terrapod has built: `gh release list --repo mattrobinsonsre/terrapod \| grep '^3\.'`. Pinning one we have not built returns a 404, which lands as an `errored` scan — and on an `enforced` workspace that blocks every run |
| **override `checkov_mirror_url`** | our digests differ from upstream's by construction, so the checksum source must match the mirror. A GitHub-shaped mirror (`https://github.com/OWNER/REPO/releases/download`) has its checksum API **derived automatically**; anything else is refused with a message naming both keys, so set `checkov_checksum_api_url` too |

A brand-new upstream Checkov release is not immediately pinnable — the builder
runs weekly over the newest upstream releases, so one published mid-week becomes
available on the next run.

### Every open pull request gains aggregate commit statuses

**Every open pull request on a repository Terrapod polls gets two or three new
commit statuses**: `terrapod/plan`, `terrapod/policy` and,
when a workspace on the repository is `apply_then_merge`, `terrapod/apply`. They
exist so a branch-protection rule can require a stable name, and a pull request
that touches no workspace now gets `plan` and `policy` as `success`. Terrapod
posts them from the next poll cycle after the upgrade, to the head commit of
each open PR. Nothing requires them until you add a branch-protection rule, but
three results are visible without any configuration:

- **A pull request from a fork now shows a failing `plan` and `policy`** (a red X)
  where it showed nothing before, if any workspace tracking the PR's base branch
  has not opted in to `allow-fork-pr-plans` (the default). Terrapod skipped that
  workspace without looking at the diff, so it cannot say the PR does not touch it.
- **A workspace on a disabled VCS connection holds every pull request on its
  repository `pending`** on `plan` and `policy` (`<workspace> (connection
  disabled)`), until the connection is re-enabled or the workspace is repointed
  or deleted.
- **On GitLab, nothing here is documented to block a merge, but we have not
  tested it.** GitLab's documentation describes *external status checks* as a
  different mechanism from a commit status posted to the `/statuses` API, and
  says a failing external status check does not by itself prevent merging.
  How a commit status interacts with *Pipelines must succeed* is not documented
  as far as we found, and **has not been tested by us**. Try it on a
  non-critical project.

| if you | then |
|---|---|
| do nothing | Terrapod requires nothing on your behalf: only a branch-protection rule you add makes a status block a merge (but see the three visible results above). The per-workspace `terrapod/<workspace>` statuses and the PR comment are unchanged (the comment gains a **Gates** block) |
| want to gate merges on Terrapod | require `terrapod/plan` and `terrapod/policy` freely. Requiring `terrapod/apply` needs `api.config.vcs.commit_statuses.apply_is_required_check: true` (GitHub only); without it, requiring that status deadlocks `apply_then_merge`. See [Branch protection](vcs-workflows.md#branch-protection) |
| want none of this | set `api.config.vcs.commit_statuses.enabled: false`. No aggregate status is posted and nothing that serves them runs (no recording, no Gates block); with `per_workspace` left `true` that is the behaviour before the aggregates existed. Statuses already posted stay on their commits |
| have a status check list that is long or noisy | set `api.config.vcs.commit_statuses.per_workspace: false` to stop the per-workspace statuses on pull-request runs. Branch-push and module-impact statuses are not affected |
| use different names | set `api.config.vcs.commit_statuses.plan_name`, `policy_name` and `apply_name`; renaming later leaves the old contexts on old commits |
| have a workspace named `plan`, `policy` or `apply` | its own per-workspace status (on any run: pull request, branch push or module impact) is skipped, with a warning, rather than overwriting the aggregate. Rename the workspace, or rename the aggregate |

New metrics are listed in [Monitoring](monitoring.md#vcs). The `apply_then_merge`
caveat, the cases where a status stays `pending`, and the GitLab limits are
in [Branch protection](vcs-workflows.md#branch-protection).

## Behaviour changes in v1.10.1 (carried to main)

### A run cannot pin another workspace's configuration version

`POST /runs` now answers **404 `Configuration version not found for this
workspace`** when the `configuration-version` relationship names a version
belonging to another workspace, or one that does not exist. Previously both were
accepted, leaving `configuration_version_id` pointing at something the run could
never resolve.

404 for both cases deliberately, rather than 422 for the mismatch: a caller who
may not read the other workspace should not learn from the status code that the
id exists.

This is not reachable from `terraform`/`tofu` or any Terrapod component — the
cloud backend creates its configuration version in the workspace it then runs
against, and every internal creation path constructs the version server-side.
A caller that previously succeeded with a foreign or stale id now fails, which
is the point.

### `runners.maxTokenTTLSeconds: 0` no longer means "no cap"

A non-positive value used to disable the clamp entirely, so a runner token was
minted with whatever lifetime was asked for. It now falls back to the shipped
default (14400, raised from 7200 for #2526) and logs a warning.
`values.schema.json` already constrains the
chart value to `minimum: 1`, so this is reachable only by a deployment setting
the environment variable directly. If you set it to `0` deliberately, set an
explicit large value instead — which is a readable choice where a magic zero
was not.

### The default OPA version moves to 1.21.2

`registry.platform_tools.opa_version` moves 1.21.1 -> 1.21.2, and the code
default — which an operator who blanks the key falls through to — moves 1.19.0
-> 1.21.2 with it.

Same publisher as before, so **no egress-allowlist change**. If you mirror the
binaries, seed yours with `opa_linux_amd64_static`, `opa_linux_arm64_static` and
their sibling `.sha256` files for the new version first; the checksum gate is
fail-closed, so an un-mirrored version errors rather than degrading.

Pinning `opa_version` explicitly is unaffected.

## Active deprecations

| Surface | Deprecated in | Sunset (removed no earlier than) | Replacement | Notes |
|---|---|---|---|---|
| `/api/terrapod/v1/…` (the whole Terrapod-native surface) | v1.7.0 | v2.1.0 / 2027-02-02 (8-week floor; if two minors have not shipped by then, the later date governs). **The previous floor was v2.0.0 / 2026-11-03 and has passed without removal — deliberately: 2.0 serves both prefixes, as [Upgrading to 2.0](upgrading-to-2.0.md) states. The column is a floor, never a deadline** | `/api/v1/…` | Same routes, same responses — only the prefix changed. Both are served; nothing to do until you upgrade your consumers. |
| `/api/v2/…` (TFE compatibility surface) | v1.7.0 | v2.1.0 / 2027-02-02 | `/api/tfe/v2/…` | Same routes, same responses. Service discovery advertises the new path and the CLI honours it, so `terraform`/`tofu` move by themselves. |
| `/v1/providers/…` (provider network mirror) | v1.7.0 | v2.1.0 / 2027-02-02 | `/api/v1/provider-mirror/…` | The mirror joins the other pull-through caches. Runner images write the old URL into the Job's CLI config themselves and move when they are upgraded. |

### `/api/v2/…` → `/api/tfe/v2/…` and `/v1/providers/…` → `/api/v1/provider-mirror/…`

`/api/v2` was both the TFE compatibility layer *and* a path inside Terrapod's own
version namespace, which would have made `/api/v2` unusable for a future Terrapod
v2. `/api/tfe/v2` says what it is. The mirror is a pull-through cache, so it sits
with `binary-cache` and `package-cache` rather than on a bare `/v1/`.

**Nothing to do for `terraform` or `tofu`.** They read the path from
`/.well-known/terraform.json`, and both honour it — verified with a real
`init` / `plan` / `apply` against a relocated surface. The old paths keep serving
for anything that caches discovery or bypasses it.

**What to update, in your own time:** your own scripts and `curl` calls; any
`go-terrapod`, provider or `terrapod-migrate` you pin directly; and Prometheus
queries **only when the label changes** — it does not yet. The metric
`path_template` deliberately keeps reporting the old path for both prefixes, so
existing dashboards keep working; it flips at the major, called out in the
upgrade notes.

**Runner images** still write the old paths into each Job's CLI config, on
purpose: those literals are compiled into the image and a runner lags the API by
design. They move in a later 1.x minor, before the sunset.

### `/api/terrapod/v1/…` → `/api/v1/…`

`/api/v1` is now the canonical Terrapod-native API. `/api/terrapod/v1` continues
to serve every route identically for the support window.

**Nothing breaks on upgrade** for a default install. Both prefixes are mounted
from the same routers, so they cannot diverge and the alias is not a partial copy.

Two exceptions, both only if you have overridden the relevant setting:
SSO (below), and a **pinned `webhookIngress.paths`** — that list is an allow-list,
and run-task callback URLs are now generated on `/api/v1`.

**What to update, in your own time:**

| Consumer | Action |
|---|---|
| Runner + listener images | **Done in 2.0.** They used to call the alias by design, because they are expected to lag the API; skew is bounded to minors inside one major, so every 2.x runner and listener addresses `/api/v1`. `download.py` still accepts a presigned URL on either spelling, because it follows a URL it was handed and an older 2.x API mints the alias. |
| `go-terrapod`, `terraform-provider-terrapod`, `terrapod-mcp`, `terrapod-migrate` | **Done** — these address `/api/v1` and no longer carry an alias literal (#2497), so nothing is waiting on you. The one consequence to know about: because they address the canonical prefix with no fallback, **their minimum Terrapod is 2.0.0** — see [Component version skew](versioning-and-support.md#component-version-skew). `go-terrapod`'s version probe reports a target below it by name rather than letting every call 404. |
| Your own scripts / `curl` / dashboards | Change `/api/terrapod/v1` to `/api/v1` |
| `values.yaml` | Nothing |

**If you use the optional split webhook Ingress** (`webhookIngress.enabled`),
its `paths` is an allow-list. The chart default now covers both prefixes, so a
default install needs nothing. If you have **pinned** that list in your own
`values.yaml`, add `/api/v1/vcs-events` and `/api/v1/task-stage-results` —
run-task callback URLs are generated on the canonical prefix, and an unlisted
path is not routed, which appears as a 404 at the sender rather than in
Terrapod's logs.

**One thing the alias does NOT cover — SSO.** The OIDC callback and SAML ACS URLs
are *registered with your identity provider*, which validates what Terrapod sends
against its own allow-list. Terrapod serving both prefixes does not help: an
unregistered `redirect_uri` is refused **at the IdP**, before the request reaches
us. So the callback URL is governed by an explicit switch,
`api.config.auth.legacy_callback_url`, which is **new in 2.0.0** and **defaults to
`false`**. 1.x has no such setting — it builds these URLs from `terrapod_prefix`,
whose default is the old prefix — so the effect through 1.x is the old URL, and
2.0.0 is where it moves.

To move it: add `{callback_base_url}/api/v1/auth/callback` — and
`/api/v1/auth/saml/acs` if you use SAML — to your IdP's allowed URLs **first**,
then set `legacy_callback_url: false` — or, from 2.0.0, simply take the new
default. Upgrading to 2.0.0 moves these URLs **for you**, so do the IdP
registration first or set the switch back to `true` explicitly; see
[upgrading-to-2.0.md](upgrading-to-2.0.md).

## Behaviour changes in v1.10.0

Nothing is removed or renamed in v1.10.0. Two defaults move, and both change what a
run does without anyone editing their values.

### The default engine version moves to OpenTofu 1.13

`api.config.default_terraform_version` and the runner's own default both move
**1.12 → 1.13** (OpenTofu 1.13 is GA). Migration `3214ad466305` moves the two
server-side column defaults.

**A workspace or autodiscovery rule that pins a version is untouched.** The migration
moves the *defaults*, not stored rows: a workspace explicitly on 1.12 stays on 1.12,
exactly as the 1.11 → 1.12 bump behaved. What moves is every workspace and rule that
never named a version and was therefore taking the server default — their next run
plans on 1.13.

One nuance worth checking before you upgrade, because it is not symmetrical with the
above: **the Terraform provider and the autodiscovery admin form were still defaulting
to 1.11**, so a rule created through `terraform-provider-terrapod` without an explicit
`terraform_version` got a different version from the same rule created through the API.
Both now track the server default. If you create autodiscovery rules through Terraform
and have not pinned a version, the version those rules carry changes on upgrade — pin
`terraform_version` explicitly if you need the old one.

### The pinned platform-tool versions moved again

`registry.platform_tools` now defaults to OPA **1.21.1**, Trivy **0.75.0** and Checkov
**3.3.26**. OPA and Trivy are unchanged since v1.9.0; **Checkov moves 3.3.23 → 3.3.26**
(and 3.3.21 → 3.3.26 if you are coming from v1.9.0). Reviewing these three defaults is
a checklist item on every minor release, because nothing but a Terrapod release moves
them.

These binaries are not in any image — they are fetched at run time, and a fetch failure
is **fatal to the run** rather than a silently skipped gate. So on an air-gapped or
egress-restricted deployment whose mirror holds only the older versions, every run with
a policy set applied and every run with scanning on will error after `helm upgrade`,
without the operator having changed anything. **Seed your mirror with the new versions
first**, or pin the old ones in your values. A routine bump on a connected deployment;
not routine behind a mirror.

## Behaviour changes in v1.9.0

Not deprecations — nothing was removed and nothing is scheduled to be — but each
changes what an existing deployment does, which is the other thing a reader comes
to this file to check.

### Fork pull requests do not plan by default

`allow_fork_pr_plans` defaults `false` for workspaces and autodiscovery rules
created from v1.9.0. **Existing rows are not rewritten**, so a workspace created on
1.8 keeps whatever it had — the upgrade closes the default and leaves the audit to
you: `SELECT name FROM workspaces WHERE allow_fork_pr_plans = true;`
([`GHSA-gp5w-76rw-c452`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-gp5w-76rw-c452),
critical.)

### A non-admin cannot make a workspace join a secret-bearing variable set

Creating or editing a workspace so that it newly matches the assignment rule of a
variable set **carrying a sensitive or broker-resolved variable** is refused for
anyone who is not a platform admin. Sets of plain configuration still join
automatically, and shrinking the set that reaches a workspace is always allowed.
`drift_status` and `locked` are no longer usable as rule selectors at all, because
a workspace's own owner can move both, in an `exclude` entry as much as at the top
level; a rule naming one is rejected with `422` and a stored rule naming one matches
nothing.
([`GHSA-49q6-pm68-3xgw`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-49q6-pm68-3xgw).)

### Using a VCS connection requires a claim to it, and may be scoped to repositories

A workspace, a registry module or a minted git credential may only name a VCS
connection its caller has a claim to — platform admin, the connection's owner, a
role reaching its labels, or an existing workspace on it. A connection may also
carry `allowed_repositories`, which is **empty by default and means any
repository**, so nothing changes until you narrow one.
([`GHSA-v8g7-pqrj-8mcm`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-v8g7-pqrj-8mcm).)

### An explicitly configured Helm `false` now takes effect

`| default true` discarded it, so an opt-out has been silently inert. Two existing
values are affected — `notifications.smtp.use_tls` and `database.pool_pre_ping` —
and in both cases honouring the setting changes behaviour on upgrade. Check both
before upgrading; the release notes have the table.

### A mandatory AI policy gate holds a run whose plan it saw only in part

A plan over `ai_summary.plan_json_max_bytes` is reduced before the model sees it,
and a **mandatory** gate now records an un-ruled evaluation and holds the run
rather than ruling on the part it was shown. If you run a mandatory gate and large
plans, runs that previously passed will hold and need an admin override; raise the
cap, or set the gate to `advisory`. Advisory gates are unchanged.
([`GHSA-v677-9r29-3xq8`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-v677-9r29-3xq8).)

### A listener cannot re-join into a different pool

Listener names live in one global namespace, so a join under a name already
registered to a **different** pool returns `409` instead of moving the listener.
Re-joining the same pool and renaming are unaffected. What this stops is moving a
listener between pools by swapping the join token while keeping `listener.name`:
delete the old registration first, or give the listener a new name. A listener
image older than v1.9.0 has never seen a `409` on join and will most likely retry
rather than surface it.
([`GHSA-vr88-c3hx-xr4h`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-vr88-c3hx-xr4h).)

### Resource onboarding runs the engine with an allowlisted environment

`tofu init` and schema introspection no longer inherit the API's own environment —
which matters because the second of those makes the engine launch a provider plugin
as a child. Process basics, the engine's `TF_*` settings, both cases of the proxy
variables, the CA-bundle variables and `TF_TOKEN_*` / `TF_CLI_ARGS*` survive;
anything else you set through `api.extraEnv` does not. **If discovery stops working
after upgrading, look here first** —
[`terrapod-query.md`](terrapod-query.md#the-schema-subprocesses-get-an-allowlisted-environment)
names what survives.
([`GHSA-658f-j48w-w8m9`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-658f-j48w-w8m9).)

### `terrapod-migrate` refuses an `http://` TFE address

The TFE API token it carries is as privileged as the Terrapod token beside it, and
one was protected while the other was not. Loopback is exempt; set
`TERRAPOD_ALLOW_INSECURE_TRANSPORT=1` if plaintext is deliberate — the same
variable the Terrapod side already honours.
([`GHSA-r98p-vq35-mcg2`](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-r98p-vq35-mcg2).)

### A PR-comment command requires push access to the repository

`vcs.require_push_permission_for_commands` defaults **true**, so a `terrapod plan`,
`apply` or `unlock` comment from someone without push access is now refused with a
reply saying so (`help` is exempt — it only prints the usage table). Previously
commenting was enough.

Who this stops that was previously succeeding: outside contributors on a public
module repository, organisation members with triage or read, bots and CI tokens that
are not collaborators, and GitLab Reporters (level 20) or anyone whose access
`members/all/` cannot resolve. The check **fails closed**, so a provider rate limit
or outage refuses commands rather than allowing them — which means a VCS rate-limit
incident now also silences the comment surface. Set
`api.config.vcs.require_push_permission_for_commands: false` to restore the previous
behaviour. (`GHSA-x4jp-5g4j-f8rr`, critical.)

### The pinned platform-tool versions moved

`registry.platform_tools` moved to OPA **1.21.1**, Trivy **0.75.0** and Checkov
**3.3.21** in v1.9.0 (from 1.21.0 / 0.74.0 / 3.3.19). These binaries are not in any
image — they are fetched at run time, and a fetch failure is **fatal to the run**
rather than a silently skipped gate.

So on an air-gapped or egress-restricted deployment whose mirror held only the older
versions, every run with a policy set applied and every run with scanning on errored
after that `helm upgrade`, without the operator having changed anything. The mirror
had to be seeded with the v1.9.0 versions first, or the old ones pinned in values.

**If you are upgrading past v1.9.0, read the v1.10.0 entry above instead** — Checkov
moved again, and seeding 3.3.21 now would leave you one bump behind.

### A variable-set assignment rule naming `drift_status` or `locked` stops matching

Both are self-assignable, so a rule selecting on either could be satisfied by the
workspace's own owner — which is the escalation `GHSA-49q6-pm68-3xgw` is about. A
new rule naming one is refused with `422`; a **rule stored before this release
silently matches nothing**, so the set stops reaching its workspaces. The only
signal is a warning in the API log, and if that set carried a required `TF_VAR` the
next plan fails with an opaque Terraform error.

Find them before upgrading:

```sql
SELECT id, name, assignment_rule
FROM   variable_sets
WHERE  assignment_rule ?| array['drift_status', 'locked'];
```

Re-express each rule on something an admin controls — a label is the usual answer —
or assign the set explicitly.

## Announced behaviour changes for 2.0

These are not deprecated surfaces. They are changes to what an existing field
reports, so there is no `Deprecation` header to watch. Each keeps its current
behaviour through every 1.x release.

### A run held at a post-plan gate stops reporting `planning` (v1.7.2)

**Today:** when a mandatory policy set, an enforced security scan, or a
mandatory post-plan run task stops a run, the run stays at `status: planning`
after its plan has finished. Since v1.7.2 it also reports what holds it, in the
read-only `blocked-by` attribute (`policy`, `security-scan` or `run-task`; null
otherwise).

**In 2.0:** the run reports the status Terraform Enterprise uses for the same
situation: `policy_override` when a mandatory policy set or an enforced security
scan holds it, and `post_plan_awaiting_decision` when a mandatory run task does.
The `tofu`/`terraform` CLI understands those statuses: it shows the failing
checks and asks whether to override, and `-auto-approve` overrides them for a
caller allowed to.

**What to do now:** if you have automation that treats "`planning` for a long
time" as a stuck run, key it on `blocked-by` instead. A run with a non-null
`blocked-by` is waiting for a decision, not stuck. Code that reads `blocked-by`
keeps working unchanged in 2.0.

**Choosing the vocabulary:** 2.0.0 reports the new statuses by default
(`api.config.runs.tfe_post_plan_decisions`, `false` through 1.x). On a 1.x
release you can opt in early, for the whole deployment (set it to `true`) or for
one client (send `X-Terrapod-Post-Plan-Decisions: tfe`); from 2.0.0 the same
switch takes you back (`false`, or `X-Terrapod-Post-Plan-Decisions: legacy`). The same setting
makes a failed mandatory run task hold the run instead of erroring it. See
[post-plan-decisions.md](post-plan-decisions.md) and
[upgrading-to-2.0.md](upgrading-to-2.0.md).

## For maintainers

Mark an endpoint deprecated by injecting the FastAPI `Response` into the handler and
calling the helper from `terrapod.api.deprecation`:

```python
from datetime import date
from fastapi import Response
from terrapod.api.deprecation import mark_deprecated

@router.get("/old-thing")
async def old_thing(response: Response, ...):
    mark_deprecated(response, sunset=date(2027, 6, 30))
    ...  # keep serving the normal response
```

Then add a row to the **Active deprecations** table above and a note to the release
notes. The `sunset` date must be at least two minor releases AND eight weeks out, whichever is later. Removal is a
separate change in a future MAJOR — and per the pre-release backward-compatibility
gate, dropping the route/attribute/key before its window completes will fail the
contract tests in CI.
