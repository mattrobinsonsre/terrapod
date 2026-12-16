# VCS Workflows

Terrapod offers two workflow modes per workspace for how PR/MR changes drive runs and merges.

## Credit and positioning

[Atlantis](https://www.runatlantis.io/) pioneered the apply-then-merge workflow described below. Almost every concept on this page — comment-driven applies, per-project locks, mergeability gating, automerge — comes from Atlantis, and we are following their model deliberately because it is the right model and the community already understands it.

Terrapod offers apply-then-merge as one workflow inside a broader platform. **Atlantis remains the right tool for many users** — teams who want a focused GitOps-only workflow with no separate platform UI, teams who don't need state management / RBAC / a registry / audit logs, and teams whose mental model is *"my Terraform automation lives in my PR comments, full stop"*. If apply-then-merge from PR comments is *all* you need, Atlantis is likely the better fit and we recommend evaluating it first.

If you also want a UI, state management, label-based RBAC, a private registry, audit logs, and the option to mix this with a more traditional merge-then-apply workflow, that's where Terrapod earns its keep.

## The two modes

| Mode | Run on PR/MR push | Apply runs against | Merge happens | Authorization | Where it shines |
|---|---|---|---|---|---|
| **merge_then_apply** (default — TFE/HCP standard) | speculative plan-only | merged commit on the default branch | before apply | Terrapod RBAC | central control plane; protected default branch is the source of truth |
| **apply_then_merge** (opt-in — Atlantis standard) | full plan-and-apply with saved tfplan | the PR/MR head commit | after a successful apply | **VCS repo permissions + branch protection** | per-PR review of real diff and apply outcome before code lands |

The toggle lives on each workspace (`vcs_workflow`); flipping it is a deliberate operational decision and is rejected while PR runs are in flight on that workspace.

## What a pull-request run executes, and with whose credentials

Both modes above run the **pull request's own code**, and that is the point of
them — a plan is only useful if it is a plan of the proposed change. It is also
the exposure, and it is worth being explicit about where it sits, because the two
modes put it in different places.

In `merge_then_apply` the pull-request run is a **speculative plan**. "Plan" does
not mean "nothing happens": `init` fetches the module sources and provider
binaries the branch names, and the plan evaluates its `data` sources and
refreshes state. All of that is arbitrary code — a module source, a provider, an
`external` data source — executing in the runner Job with the workspace's
credentials, before any human has read the diff.

In `apply_then_merge` the pull-request run is apply-capable from the outset, so
the same code also reaches the apply path once someone comments `terrapod apply`.

Three controls bound it, and they answer different questions:

| Question | Control |
|---|---|
| **May this author's code run at all?** | [`allow-fork-pr-plans`](vcs-integration.md#pull-requests-from-forks), **off by default** — a fork author has neither write access nor the ability to merge, so a speculative plan would otherwise be their only route to the workspace's credentials. In `apply_then_merge` the stake is higher still, because the run is apply-capable. |
| **May this person ask Terrapod to act?** | VCS push permission on comment-driven commands, in the next section — plus branch protection on what may land. |
| **What can the code do once it runs?** | The plan phase's own identity. Put the plan Job on a read-only cloud role and keep write on the apply, and mark credentials only an apply needs as `apply-only` so they are not in a plan's environment. See [Security Hardening → Give the plan phase a narrower identity than the apply](security-hardening.md#give-the-plan-phase-a-narrower-identity-than-the-apply). |

The third is the one most often left at its default, and the only one that helps
once you have decided the code *should* run — which is every pull request raised
inside the repository. It narrows the blast radius rather than removing it: a
plan still runs the code, and still reads. There is no approval step in front of
a speculative plan; the run is dispatched when the pull request is pushed.

## Authorization model for apply-then-merge — read this carefully

> If you can merge the PR, you can apply it.

In `apply_then_merge` mode a comment command is authorised in two layers: by your VCS provider always, and by Terrapod's RBAC when the commenter's VCS account is [linked](#linking-your-vcs-identity) to a Terrapod user.

- **Issuing a `terrapod ...` command requires push access to the repository**, except `terrapod override`, which needs a linked account instead (see [Overriding a gate from the pull request](#overriding-a-gate-from-the-pull-request)). On GitHub that is the collaborator permission API; on GitLab, Developer (access level 30) or above, including access inherited from the parent group. Being able to comment is not on its own enough — on a public repository that would be everyone.
- **A linked commenter also needs the Terrapod capability for the verb**, on each workspace, checked at the time of the command against the linked user's roles within the link's pin (see [Who may run which command](#who-may-run-which-command)).
- The apply only proceeds when the PR's mergeability state is clean — branch protection (required reviews, status checks, code owner approval) becomes the gate.
- Audit log entries for comment-driven actions reference the **VCS user id and login**; for a linked commenter they also carry the linked user's email as `actor-email`, so `filter[actor]` finds them beside that user's other actions.

The two gates answer different questions and you want both. Branch protection governs *what may land*; the push check governs *who may ask Terrapod to act*. Branch protection says nothing at all about `terrapod unlock`, which releases a workspace lock and never touches the merge API — so without the push check that command had no gate whatsoever.

A command from someone without push access is refused with a reply on the pull request saying so, rather than silently ignored. The check **fails closed**: if the provider cannot be asked — a rate limit, an outage — the command is refused and the reply says to try again.

Set `api.config.vcs.require_push_permission_for_commands: false` to restore the older behaviour, where anyone who could comment could command. It is on by default, and there is no good reason to turn it off on a repository anyone outside your organisation can see.

### Who may run which command

| commenter | `plan` / `apply` / `unlock` | `override` |
|---|---|---|
| linked | push access, **and** the capability below on each workspace | the capability below on each workspace; push access is **not** needed |
| not linked, `vcs.require_identity_mapping_for_commands: false` (the default) | push access alone, as before | refused, with a reply naming the VCS account that was not recognised |
| not linked, `vcs.require_identity_mapping_for_commands: true` | refused, with a reply naming the VCS account that was not recognised | refused, the same |

| command | capability a linked commenter needs | the same check the API makes for |
|---|---|---|
| `terrapod apply` | `run:apply`, or `run:apply-destroy` for a destroy run | confirming the run |
| `terrapod plan` | `run:apply`, because the run it creates in this mode can be applied; plus `run:cancel` when it cancels a live run | creating that run |
| `terrapod unlock` | `workspace:lock` to release your own lock (lock id `lock-<your email>`); `workspace:force-unlock` as well for anyone else's, including a CLI state lock | `POST /workspaces/{id}/actions/unlock` |
| `terrapod override` | `run:override` for a policy set, the security scan or the AI policy gate; `run-task:manage` for failed post-plan run tasks | the matching `override` route |
| `terrapod help` | none | — |

A refusal is per workspace: the command acts where it may, and one reply lists each workspace it did not act on with the capabilities that were missing. A reply names the VCS account and never a Terrapod email, because the pull request may be public. The link is found by the account's numeric id alone; nothing falls back to matching a login or an email. If Terrapod cannot establish who a commenter acts as, or read that user's capabilities, the command does nothing, on any workspace, whatever the key says. A linked account whose Terrapod user is deactivated, or has not signed in within `auth.bound_token_idle_days`, is refused with a reply saying so, whatever the key says: it does not fall back to push access the way an unlinked account does. If your session idled out, signing in to Terrapod again restores it; if your Terrapod account was deactivated, an administrator must reactivate it, or you can revoke the link.

**Set `api.config.vcs.require_identity_mapping_for_commands: true` if Terrapod's RBAC is meant to bind on this surface.** It is off by default because commenting with push access is documented behaviour that existing deployments rely on. While it is off:

- an unlinked commenter with push access can still `terrapod unlock` any workspace the pull request affects, breaking a lock held by anyone;
- a linked user refused by RBAC can revoke their link and run the same command on push access alone.

So with the key off, a link narrows what its own account may do and no more. Turning it on requires every commenter to be linked, so link first.

**Do not edit a command; post a new comment.** Someone with write access can edit another person's comment, and the edit would then act as the author, so Terrapod refuses to act on an edited comment wherever it cannot tell who edited it:

- **Polling** (always on GitLab, and on GitHub whenever a webhook did not arrive first) sees only the comment's current text and its author. A comment whose update time differs from its creation time, or whose times cannot be read, is skipped **silently**: no reply and no reaction beyond a warning in the API log naming the comment id. That includes the author fixing their own typo, and on GitLab it includes **a reaction (any emoji, by anyone) on the comment before the poll reads it**, because GitLab bumps a note's update time when it is reacted to and sends no note webhook to run it first. If a command seems ignored, post a new comment.
- **The GitHub webhook** names who sent an `edited` event. Terrapod ignores it when that is not the comment's author, and acts on it when it is, **except `terrapod override`**, which is never acted on once edited, by anyone.

Three things here are the providers' behaviour, not Terrapod's. Not verified against every provider version: that GitHub's `sender` on an edit made by an App or through the API is the account that made it. Taken from GitLab's source rather than observed: that a reaction, an edit, and possibly resolving a thread each move a note's `updated_at`, so each skips the command (the safe direction). Not known: whether a reaction changes a GitHub comment's `updated_at`; we found no statement that it does, so on GitHub a reaction is assumed not to skip a command.

Delegating to the provider by default follows Atlantis: the repository's own permissions and branch-protection settings stay the source of truth for who can change infra, and a link adds Terrapod's RBAC on top for the accounts that have one.

**Recommended**: configure branch protection to **require a linear history** (rebase or squash before merge). Apply-then-merge applies against the PR head commit; if the PR is behind the default branch, the apply outcome may diverge from what eventually merges. With required-linear-history, the PR head is what gets merged, so the commit you applied is the commit that lands.

The workspace settings page surfaces this contract as a banner when you switch a workspace into `apply_then_merge`.

**Pull requests from forks sit outside that contract, so they do not run at
all unless the workspace opts in.** "If you can merge the PR, you can apply
it" rests on the PR author being inside the repository's write boundary; a
fork author is not — they cannot push to the base repository and cannot merge.
In this mode the stake is higher than elsewhere, because a PR push creates a
full plan-and-apply-capable run rather than a speculative one. Terrapod
therefore skips fork pull requests entirely unless the workspace sets
`allow-fork-pr-plans`, which **defaults false** (`GHSA-gp5w-76rw-c452`) — and in this mode the run a fork
pull request would get is apply-capable, not merely speculative. Pull requests raised from a branch in
the repository itself are unaffected. See [Pull requests from
forks](vcs-integration.md#pull-requests-from-forks).

## Linking your VCS identity

A VCS identity link records that one VCS account may act as you on the
pull-request comment surface. You declare it in Terrapod; the VCS claims nothing.

A linked commenter's commands are checked against your Terrapod capabilities as
well as push access; see [Who may run which command](#who-may-run-which-command).

What a link is:

- **Keyed on the account's numeric id**, looked up from the login you type
  through a VCS connection configured for that host. The login is stored for
  display only, so a renamed or re-registered login does not inherit a link. A
  login is ASCII letters, digits, `.`, `_` and `-` in the shapes the host allows
  (GitLab may start with `.` or end with `-`; GitHub may not), and never contains
  `..` on either host. If no connection on the host
  can see the account, or none can be asked, nothing is linked.
- **A person's account only.** A GitHub account whose type is not `User` is
  refused. On GitLab the account's own record must say `bot: false`: a project or
  group access-token bot is refused, and so is any account whose record does not
  carry the field, since that proves nothing. Otherwise any workflow able to
  comment would act as you.
- **One account, one Terrapod identity.** A second claim is refused without
  saying who holds it.
- **Bounded by a pin**: a non-empty list of roles **assigned to you** when you
  declare, meaning role assignments for your identity provider and address. A
  role your identity provider grants at sign-in through a claims rule is not one;
  a link cannot carry it, so it cannot be pinned. The pin is a ceiling, not a
  grant: what a link may do is your assigned roles **at the time of each command**
  intersected with the pin, so a role you lose stops counting at once and a role
  you gain later is not added. To change a pin, revoke and declare again.
- **As strong as what you pin.** Pinning `admin` delegates all of your platform
  authority to that VCS account, for as long as you hold it. Pin the narrowest
  role that does what you need from a pull request.
- **Owner admin does not pass through.** The admin you hold on a workspace
  because you are its `owner-email` comes from ownership, not from a role, so no
  pin carries it.
- **Ended with you.** A link resolves to nobody while you are deactivated, or idle
  past `auth.bound_token_idle_days`, exactly as a bound token does. Deactivating
  or deleting a user, or revoking all their tokens, deletes every link they
  declared.

What a link is not:

- **Not a credential.** Only the pull-request comment surface may read it; the
  API, the UI, the CLI and the provider never accept it.
- **Not something a service token can make.** Only a session or an
  `interactive` token can declare or revoke one, because a scoped token could
  otherwise delegate more than its own scope.
- **Not visible to anyone else.** You list and revoke your own links, where
  "your own" means the same email and the same identity provider. There is no
  administrator delete of one user's link, beyond the offboarding above.
- **Not verified by the VCS.** Terrapod checks that the login exists and is a
  person, not that it is yours. See below.
- **Not replicated to a high-availability follower.** After a failover, declare
  your links again on the new leader.

### Claiming someone else's login

Because a claim is not verified, someone can link a VCS account that is not
theirs. What they gain is limited to their own roles under their own pin, and
anything the link is used for is recorded against them. What it costs the real
owner is the account: their own declaration is refused with `409`. There is no
self-service fix in this release. Ask an operator: every accepted declaration,
and one refused because the account is already linked, is written to the audit
log as `vcs_identity.link.create`. The refused one's detail names the account
that was attempted, so an operator can find who holds it (status `201`) and
offboard or deal with them. Other refusals (an unknown login, a bot, a bad pin,
an unreachable host) leave only the generic request row. Linking verified
through the VCS's own sign-in is the planned fix.

Declaring and revoking are written to the audit log as `vcs_identity.link.create`
and `vcs_identity.link.revoke`.

**Manage your links at Account → VCS identities** (`/settings/vcs-identities`),
beside API tokens and Slack links. Pick a host from the VCS connections
configured on this deployment, type your login and look it up: the page shows
the avatar, display name and numeric id the login resolves to before anything is
written, and a typo names someone else. Then tick the roles to pin. Nothing is
ticked to begin with, and the page warns when you tick `admin`. It offers the
roles your sign-in carries, but only roles assigned to you in Terrapod can be
pinned: one your identity provider grants at sign-in is listed too and refused,
with its name. If the login names a different account by the time you link it,
the page says so and offers to revoke. Your links are listed with their host,
login, pin and when you linked them, and each has a **Revoke** button that asks
you to confirm. The page says which refusal you met (already linked, without
naming the holder; no such login; a bot or organization; the VCS host
unreachable; Terrapod itself unreachable; a scoped token) in plain words. An
avatar is shown only as PNG, JPEG, GIF or WebP up to 1 MB, fetched without
credentials or redirects; anything else shows the login's first letter. The [API](api-reference.md#vcs-identity-links) and go-terrapod do the same
things.

Preview and declare ask the VCS host through Terrapod's own connection, so they
spend that connection's provider rate limit, which polling and PR comments share;
Terrapod sets no per-user limit on them. On a GitLab instance that restricts who
may see user profiles, the connection's token may still see them, so any
signed-in Terrapod user with a session or an interactive token can learn a
login's name and avatar through preview.

## How apply-then-merge runs work

A PR push in `apply_then_merge` mode does **not** trigger a speculative plan-only run. It triggers a **full run that saves the plan file**, then sits in `planned` waiting on a user action. When the user comments `terrapod apply`, the apply phase consumes the exact saved tfplan — so the user reviews and approves the same plan that gets applied, with no re-plan in between.

```
PR opened / pushed
    ↓
full run created (NOT speculative), workspace lock acquired
    ↓
plan phase runs → tfplan saved to storage
    ↓
status comment posted on PR: summary + "Run `terrapod apply` to apply these changes"
    ↓
[run sits in `planned`, workspace remains locked]
    ↓
user comments `terrapod apply`
    ↓
mergeability check (branch protection, required reviews, …)
    ↓
apply phase runs against the saved tfplan
    ↓
if auto_merge: merge PR; if not: merge it yourself when you are ready
    ↓
workspace lock released
```

If a user pushes a new commit before apply, the existing run is canceled and a new full run is created — same workspace lock, new plan, new tfplan.

### What the status comment says

Terrapod posts a **PR-level status comment** and edits it in place, so the thread stays readable no matter how many times you push. It appears in **both** workflow modes, and it is refreshed as each piece of evidence lands — the resource counts, the gate verdicts and the cost estimate reach the API in three separate uploads, so the comment converges rather than appearing complete at once. It carries one row per affected workspace:

| Workspace | Plan | Cost Δ | Apply | Mergeable |
|---|---|---|---|---|
| [`prod-network`](#) | +3 ~1 -2 | +412 GBP/mo | not applied | yes |
| [`demo-network`](#) | +3 | +11 GBP/mo | will apply on merge | yes |

Each workspace name links to its run. The comment ends with an `*Updated <timestamp>*` line: refreshes are best-effort by design — a failed enqueue is logged rather than failing the run — so the timestamp is how you tell a current row from a stale one.

- **Plan** — the add / change / destroy counts from the plan. A run whose plan did not finish shows its status word (`queued`, `running`, `errored`) instead, and a run with no recorded counts falls back to `changes`.
- **Cost Δ** — the **monthly delta this run introduces**, not the workspace's projected total: what merging costs, positive or negative. A priced plan that changes no spend says `no change`; `—` means the run produced no cost estimate (cost estimation off, or the plan never finished). The same figures are in the run's `cost-estimate` artifact.
- **Apply** / **Mergeable** — where the run stands, and whether the VCS side will let it merge (see *Troubleshooting* for a blocked mergeability check).

**After the merge, the Apply column reports what actually happened.** Merging sets off a plan+apply on every affected workspace, and the comment picks those runs up and replaces the prediction with the outcome — `applied`, `errored`, `applying`, or `awaiting apply` when something is holding the apply back — each linked to the run that produced it. A five-workspace PR converges over a few refreshes, one per workspace, the same way the pre-merge rows do.

So a `merge_then_apply` row reads `will apply on merge` while the PR is open, and then reports whether it did. Before this, it said `will apply on merge` for ever, and whoever reviewed the change had to go and find the runs themselves to learn whether what they approved had landed.

Terrapod asks the provider which pull request a merge commit came from, so this works however the merge was performed — including a human clicking Merge in the web UI, which is the case Terrapod has no other record of. A commit pushed straight to the tracked branch belongs to no PR, gets no comment, and costs one cached lookup.

Below the table, each workspace with gates that can actually block gets a collapsed block naming every one of them and how it ruled:

```
▸ prod-network — blocked by policy
    🟢 post-plan tasks — run-task, mandatory
    🔴 prod-guardrails — policy, mandatory
    🟢 security scan — security-scan, enforced
    🟢 AI policy gate — ai-policy, mandatory
```

and, once a reviewer has overridden the policy set from the pull request:

```
▸ prod-network — gates passed, 1 overridden
    🟢 post-plan tasks — run-task, mandatory
    🟡 prod-guardrails — policy, mandatory, overridden by @octocat
    🟢 security scan — security-scan, enforced
    🟢 AI policy gate — ai-policy, mandatory

    Override reason from @octocat: false positive, see ticket 42
```

Gates appear in the order the run evaluates them — run tasks, then policy sets, then the security scan, then the [AI policy gate](ai-plan-summary.md#policy-gate) — so the first failing one is the same gate the run's `blocked-by` attribute names. Passing gates are listed too: the comment is an attestation of what was checked, not only an alarm. Advisory policy sets and advisory scans are left out, because they cannot hold a run; read their findings on the run page. A gate that was **overridden** shows as `overridden`, not as passed. When the override came from a [`terrapod override`](#overriding-a-gate-from-the-pull-request) comment, the line names the VCS account that made it, and the reason it gave is shown once below the workspace's gates (the first 80 characters; the reply and the audit row carry it whole). An override made in the UI or through the API names nobody there, because it records only the Terrapod user's email, which never appears on a pull request. The account and reason are recorded on the run itself, so they outlive [`audit.retention_days`](audit-logging.md) purging the `run.override` audit row: the gate goes on naming who overrode it and why for as long as the run exists. They were read back out of that audit row until v2.0.0-rc.1, which is why a long-lived pull request used to lose the attribution on its own comment after the retention window.

The AI policy gate is the one that can hold a run **without having ruled**: its verdict is produced after the plan, so a mandatory gate holds the run while the summariser is still ruling, and indefinitely if it never does. That shows as `AI policy gate (awaiting verdict)`, so a run waiting on a verdict that is not coming is visible rather than silent.

A workspace whose mandatory gate failed is **not** offered an apply — `terrapod apply` would be refused while the gate holds the run. While a gate that can be overridden holds an apply-then-merge workspace, the comment instead invites `terrapod override`. A pre-plan or pre-apply run task failure is final and never draws it. Of the gates still ruling, only the AI policy gate awaiting its verdict can be overridden, and only when no other gate has failed and the post-plan run tasks are not still running, which is the same rule the override itself applies; running run tasks cannot be overridden. Override the gate (or fix the finding and push), and the next comment update offers the apply.

**Which resources change.** Each workspace's block also lists the resources its plan changes, so a reviewer typing `terrapod apply` can see which three resources the `+3` is about without leaving the pull request:

````
▸ accounts-beta-compute — 4 resources change
    + aws_instance.web
    + aws_security_group.web
    ~ aws_db_instance.main
        instance_class: t3.medium → t3.large
    -/+ aws_eip.ip
````

`+` is a create, `~` an update, `-` a delete and `-/+` a replace, and an update lists the attributes that changed with their values before and after. This is **not the plan log**, and deliberately so: the log is stored unmasked on purpose, which is safe only while it stays inside the deployment, and a pull request is the second place a run's artifacts leave it. What the comment carries is a short structured list that can honour Terraform's own sensitive markers, and it is bounded when the run records it rather than when the comment renders:

- at most **25 resources** per run, **8 attributes** per updated resource, **120 characters** per value and **200 characters** per resource address or attribute path, with a count of what was left out and a link to the run, which holds the whole plan;
- a creation or deletion lists no attributes, since the resource is the unit of change, and a replace (`-/+`) lists none either, on purpose;
- a value Terraform marks sensitive shows as `(sensitive value)` wherever the marker points, if **either** side of the change marks it, including a block that was added or removed. A copy of a marked value in an attribute the provider did not mark is hidden too, and so is the value of any of the workspace's own sensitive variables and of this run's `-var` values, **at any length**: unlike the AI summary, this list has no minimum length, because a short secret on a public pull request is not acceptable. The value is hidden before it is shortened, so a secret cut by the length cap cannot leave a prefix behind. **If those variable values cannot be resolved, no list is recorded at all**: a comment without the list is the safe way to be wrong;
- the limits on hiding secrets hide more, never less. A sensitive value over 64 KiB that JSON would escape (a large bundle passed through `jsonencode`, say) makes every address, attribute path and value in the list read `(sensitive value)`, because an escaped copy of it could not be matched; a plain value of that size is matched as it is. The same happens when a plan has so many secrets, or their escaped forms are so many, that they exceed a fixed budget, or when the work to build the matcher for them (including those escaped forms) runs out. If the work runs out part-way through the list instead, the entries already built keep their real text, having been scanned for every secret; the entry being built when it runs out keeps whatever had already been scanned — which can mean its attributes but not its address, because the address is scrubbed last — and every entry after it is hidden. Nothing that is shown went unscanned, which is why a part-built entry is safe to keep. Terrapod logs one warning whenever one of these budgets is exceeded, naming which: the scan steps, the number of secrets and escaped forms, or the escaped forms of a single secret. While there is any secret to hide, a value, attribute path or address holding a run of 16 backslashes, which is what escaping as JSON more than four times leaves behind, is hidden on its own. These limits are constants, not settings;
- an attribute whose value is only known after apply reads `(known after apply)`;
- the list is a code block, so plan content cannot notify anyone, render an image or close the block.

The comment is shared by every workspace in the PR, so the lists share one budget as well. When a PR touches enough large plans to approach the provider's comment limit, a list over its fair share is replaced by a one-line pointer to the run, and where even the pointer does not fit, that workspace's list is left out altogether. The table, the gate verdicts and the AI summary are never dropped.

It covers Terraform and OpenTofu. A Pulumi preview has no resource addresses, so its block shows no list. A run that was planned before this was added shows none either, and its block is exactly what it was. A run that carries neither a pull request number nor a commit, for example one planned from a configuration uploaded by the CLI, can never appear in a PR comment, so it records no list and does not resolve the workspace's variables for one. After the merge, or after an apply, the list is still there beside the Apply column's outcome. The comment does not say *which* resource an apply failed on, because that would mean reading the apply log.

**How many comments a PR gets: one.** Every affected workspace is a row of this table, and each row's [AI plan summary](ai-plan-summary.md) and gate verdicts sit together in that workspace's own collapsed block beneath it. Terrapod writes no second comment, and it edits this one in place on every push rather than adding another — however many workspaces the PR touches and however many times you push, a PR carries exactly one Terrapod comment.

A **module** PR gets the same single comment, with a row for each workspace that consumes the module. A PR that touches no workspace gets no comment at all.

To keep Terrapod off PRs that change nothing it manages, set `trigger_prefixes` (or `working_directory`) on the workspace: a PR touching no matching path never creates a run at all, so it costs no plan and produces no comment.

### Lock semantics — this is the tradeoff

While a PR's run sits in `planned`, the **workspace is locked**. A second PR touching the same workspace can't plan until the first PR is merged, discarded, or its run is canceled. The PR comment thread explains the wait.

This matches Atlantis's per-project lock and is the price of "the user reviews the exact plan that gets applied". For workspaces with many concurrent PRs, consider whether `merge_then_apply` (with its speculative plans not holding the lock) is a better fit.

### When a PR closes or merges

Terrapod cancels the runs that pull request was still working on, and keeps the
ones that had already finished.

| the PR's run was | what happens |
|---|---|
| still `pending`, `queued` or `planning` | **cancelled** — nobody is waiting for it any more |
| a finished *speculative* plan (`planned`, plan-only) | **kept**, with its log, plan output and AI summary. It is a result you may still be reading, and a merged PR is exactly when you want to read it |
| a finished *apply-capable* plan (`planned`, apply-then-merge) | **cancelled** — nobody can apply it now the PR is gone, and leaving it would hold the workspace lock above against every other pull request |
| already `applied`, `errored`, `discarded` or `canceled` | untouched |

A run cancelled this way records **"Pull request #N is no longer open"** as its
reason, so it is distinguishable from one a person cancelled. Previously every
one of these was cancelled, including the finished speculative plans, and with
no reason recorded — so a plan that disappeared when its PR merged was
indistinguishable from a failure.

**A pull request is treated as closed only when the provider says it is.**
Being absent from the repository-wide list of open pull requests makes it a
candidate; Terrapod then asks the provider about that pull request directly and
acts only on a definite closed or merged. A pull request the provider still
reports open is left alone, and so is one whose state cannot be established at
all — an unreachable provider never reads as a closure.

That second step is not belt-and-braces. A listing is walked a page at a time
over a collection that shrinks: a pull request merged mid-walk shifts every
later one back a position, so one can be skipped while the walk still believes
it saw everything. Acting on that absence would close a live session — the very
fault this section describes — so absence alone is never enough.

Several workspaces may share one VCS connection and one repository while
tracking different base branches, and every one of them reconciles against the
same repository-wide list. So a workspace tracking `main` never closes a
session for a pull request into `develop`, and a workspace whose tracked branch
has no open pull requests — or does not exist — closes nothing that any other
workspace on that repository would not also close.

Where Terrapod cannot establish the full list it reconciles **nothing**, rather
than concluding anything from an absence, and logs `Skipping PR-session
reconciliation: the open-PR listing is incomplete` with the repository and the
number of pull requests it did see. Speculative planning is unaffected: it
falls back to a per-branch listing the provider filters server-side, which is
complete for the tracked branch however large the repository.

That happens if a provider call fails partway through the walk, or if the
repository carries more than **2,000** open pull requests, which is the walk's
bound. The second case does not clear by itself, and it has a consequence worth
knowing: an apply-capable `planned` run belonging to a pull request that has
since closed is never cancelled, so it keeps holding the workspace lock
described above against every other pull request. Cancel the run, or
`terrapod unlock` the workspace, and bring the repository's open pull requests
below the bound.

### Stale-plan handling

`tofu apply tfplan` refuses to apply if state drifted between plan and apply (e.g. a sibling PR applied and changed state). Terrapod surfaces that on the PR comment with a prompt to comment `terrapod plan` to refresh. No bespoke staleness logic — we lean on the tool.

## PR comment vocabulary

Commands must start with `terrapod` (or the configured mention prefix — e.g. `@terrapod-bot`) at the beginning of a line. Mid-sentence mentions are ignored.

| Command | Effect |
|---|---|
| `terrapod plan` | Cancel the current run + plan a fresh one against the PR head |
| `terrapod plan -W <workspace>` | Same, scoped to one workspace (monorepo) |
| `terrapod apply` | Apply the current `planned` run for all PR-affected workspaces |
| `terrapod apply -W <workspace>` | Apply a single workspace |
| `terrapod unlock` | Release the workspace lock if stuck — see below for whose lock it may break |
| `terrapod override <reason>` | Override every soft-failed gate holding each PR-affected workspace. **The reason is required, and must be on the same line** — see [Overriding a gate from the pull request](#overriding-a-gate-from-the-pull-request) |
| `terrapod override -W <workspace> <reason>` | Same, for one workspace |
| `terrapod help` | List commands |

`terrapod apply` replies when a workspace's apply is refused, one reply per workspace, as `Cannot apply <workspace> yet — <reason>`: the reason is the one the mergeability check gave (a blocked or conflicting pull request, a check still being computed, or the provider call itself failing so mergeability could not be verified) or the one the confirm refused with (a pre-apply gate, a workspace someone else holds the lock on, a stale plan, and the rest). It never contains a Terrapod email. A workspace with no planned run is skipped without a reply. A workspace the mergeability check blocked counts as refused, the way one refused for a missing capability does: the comment gets the thumbs-down only when every affected workspace was refused, and keeps the thumbs-up when the command applied some workspace or another affected workspace had no planned run. A refusal from a pre-apply gate does not count, so it keeps the thumbs-up. A blocked workspace also writes a refused (`403`) audit row carrying the reason. An apply stopped by an unexpected error replies as well and counts as refused, but with a fixed message naming no detail: that reason is the one that does not come from a fixed vocabulary, so it stays in the server log.

`terrapod unlock` releases the lock on every affected workspace. For a linked commenter that takes `workspace:lock`, and `workspace:force-unlock` to break a lock held by someone else, exactly as the API does. For an unlinked commenter, with `vcs.require_identity_mapping_for_commands` at its default of `false`, it is still the *force* variant on push access alone: it does not test whose lock it is. Keeping `vcs.require_push_permission_for_commands` at its default of `true` is what ensures a comment alone cannot do it, and setting `vcs.require_identity_mapping_for_commands: true` is what makes it need the capability.

Every one of them **except `help` and `override`** requires the commenter to have push access to the repository — `help` only prints the table above, so gating it would refuse to tell someone why they were refused, and `override` is authorized by the linked user's Terrapod capabilities instead — see [Authorization model](#authorization-model-for-apply-then-merge--read-this-carefully).

Code-fenced blocks don't match — discussing the bot in a code sample never accidentally triggers a command.

**A flag Terrapod cannot read is refused, never ignored.** For `plan`, `apply`, `unlock` and `override`, a command with no `-W` runs on every affected workspace, so a mistyped `-W` must not quietly become one. The only scope flag is the ASCII `-W <workspace>` / `-W=<workspace>` / `--workspace <workspace>` / `--workspace=<workspace>` on the command line, once, separated by spaces or tabs, with a name of ASCII letters, digits, `_`, `.` and `-` starting with a letter or digit, optionally followed by a comma and a space. Anything else that looks like a flag is refused with a reply naming it, and nothing runs and no lock changes. This is checked after push access, for the verbs that need it, and before the commenter's link or capabilities are read, so a linked commenter gets the same reply.

To decide what looks like a flag, Terrapod first reads the text the way it renders: compatibility forms are folded (`Ｗ`, `Ⓦ`, `🅦`, `𝐖` read as `W`), invisible characters (zero-width and bidi controls, combining marks, Hangul fillers) are dropped, every Unicode space or line separator reads as a space, and every dash reads as a dash. "Dash" means every Unicode dash (category Pd: hyphen, en and em dash, the fullwidth, small and vertical forms...) plus the soft hyphen, the minus signs (`−`, `⁻`, `₋`, `➖`, `˗`), horizontal bars and lines (`─`, `━`, `⎯`, `╴`, `¯`, `‾`, `ˉ`, `⁃`) and the Japanese prolonged-sound marks `ー` / `ｰ`. The CJK characters `一` and `ㅡ` count only when directly followed by `W` or `workspace`, because they are ordinary letters in Chinese and Korean text. Then:

- **on the command line**, a dash run directly before `W` or `workspace` (any case) followed by a space, `=`, `:` or the end is refused anywhere, even glued to a word (`please-W prod`); so is a dash run that starts a word (after any quotes, brackets or emphasis) and is followed by a letter (`-Wprod`, `-ish`, `--force`), a double dash before a letter that is not inside a word, and a dash that stands alone before `W`, `WORKSPACE` or `workspace=` (`— W prod`, `- W:prod`), or a double dash alone before `W` or `workspace`;
- **on every line below the command, to the end of the comment, fenced code blocks included**, the same "directly before `W` / `workspace`" and "standing alone" checks apply anywhere on the line, and at the start of a line (after list markers and quotes) a dash before `W` or `w` that is not followed by a lowercase letter, a lowercase `w` word, a double dash before a letter, or an ASCII `-W` glued to a name (`-Wprod`) is refused. A `—Alex` or `—Wendy` signature is not.

| Comment | Why it is refused |
|---|---|
| `terrapod apply —W prod` / `–W prod` / `－W prod` / `ーW prod` / `─W prod` / `—workspace prod` | typographic, fullwidth, IME or line-drawing dash (phones and word processors substitute them for `-` / `--`) |
| `terrapod apply -Ｗ prod` / `-Ⓦ prod` / `-W prod` with a zero-width space after the dash | look-alike letter or an invisible character inside the flag |
| `terrapod apply "-W prod"` / `(-W prod)` / `_-W prod_` / `---W prod` / `please-W prod` | quoted, bracketed, emphasised, over-long or glued flag |
| `terrapod apply — W prod` / `- W:prod` / `-- workspace prod` | a dash standing alone before `W` or `workspace` |
| `terrapod apply` then `-W prod`, `> -W prod` or `1. -W prod` on any later line, or inside a code block below it | the flag is not on the command line |
| `terrapod apply -w prod` | lowercase |
| `terrapod apply -Wprod` / `-W prod/x` / `-W prod,stage` / `-W prod!` | no space, or text glued to the name (only a comma then a space may follow it) |
| `terrapod apply -W _prod` / `-W` | missing or invalid name |
| `terrapod apply -W prod -W staging` | repeated |
| `terrapod apply --help` / `-h` / `https://example.com/-W` | not a flag Terrapod has |

A pasted code block below a command that contains a flag such as `grep -w` or `-W` is therefore refused as well; put the command in its own comment.

Prose is still fine on the command line and below it: `terrapod apply -W prod, please`, `terrapod apply now -- thanks`, `terrapod plan - looks good`, `when pre-prod is ready`, `reviewed — ok`, `— workspace looks fine`, `- workspace changes ok`, `:-)`, `;-p`, `-5%`, `2026-12-01`, `see https://github.com/a/b-c`, `https://example.com/-x`, and a `—Alex` or `-- ` signature below the command are not flags. Text above the command line is not read. `terrapod help` is unaffected.

**What is not recognised as a flag, and so runs on every affected workspace:** a scope with no dash at all (`terrapod apply workspace=prod`, `terrapod apply W=prod`, `terrapod apply /W prod`, `terrapod apply prod`), and a single dash standing alone before a lowercase `workspace` followed by a space (`terrapod apply — workspace prod`), which reads the same as the prose `— workspace looks fine`. Always use `-W`.

`terrapod help` replies with this table as a new comment, next to the one you
wrote rather than in the status comment further up the thread. An unrecognised
verb gets the same reply, so a typo tells you it was received and misread
rather than leaving you unsure it arrived at all.

Only comments written **after** Terrapod starts tracking a PR are acted on. A
command posted before then — while the App was still missing the Issues
permission, say, or before the workspace was `apply_then_merge` — is not
replayed when tracking begins.

### Overriding a gate from the pull request

`terrapod override` releases the soft-failed gates holding a pull request's runs,
so a reviewer can accept a finding without leaving the pull request. Typed alone it
acts on **every** apply-then-merge workspace the PR affects, the same scope as
`terrapod apply`; `-W <workspace>` scopes it to one. Everything after the command and
its flag is the reason, **and a reason is required**:

```
terrapod override false positive, see ticket 42
terrapod override -W prod-network accepted for this release
```

**The reason has to be on the command's own line.** A comment command is parsed
as one logical line, so the text after the verb is the reason and a following
line is not read — `terrapod override` with the reason underneath it is refused,
with a reply showing the form above. Releasing a failed gate is a deliberate act
and the reason is what the audit record is for, so it is required on every path
rather than only here: the API routes and the run page's buttons ask for one too,
and none of them will release a gate without it. It is recorded on the run and in
the audit log either way, so the record cannot depend on which door was used.

On each workspace it acts on the workspace's latest run for the pull request, and
only when that run is at the pull request's current head commit as the provider
reports it. It overrides every gate holding the run that the commenter may
override, through the same code as the run page's override buttons, and the run
moves on at once. The `policy` commit status turns green on the next status post
once no affected workspace is still held, so a partial override leaves it red:

- a mandatory **policy set**, an enforced **security scan** or a mandatory **AI
  policy gate** needs `run:override` on the workspace;
- failed **post-plan run tasks** need `run-task:manage`;
- a failed **pre-plan or pre-apply run task** is final and is never overridden; the
  reply says so.

Who may use it:

- **Only a [linked](#linking-your-vcs-identity) account, always.** It is checked
  against the linked Terrapod user's capabilities at the time of the command, within
  the link's pin, whatever `vcs.require_identity_mapping_for_commands` says. An
  unlinked account is refused with a reply naming the account.
- **Push access is not needed.** Whoever reviews a policy finding often has no write
  access to the repository, and the capability check is the authorization here. A
  link is a delegation its owner declared, so an account can only ever do what its
  Terrapod user may.
- **Not the pull request's author**, unless `api.config.vcs.allow_author_override`
  is `true` (default `false`). The author is the account that opened the pull
  request, by its numeric id, **or any other account linked to the same Terrapod
  user**, so a second linked account does not get round it. That is all it checks.
  It does not look at who pushed the commits, so someone who pushes to a colleague's
  pull request can override it; and an account nobody has linked cannot be tied to
  anyone, so a pull request opened from an unlinked second account can be overridden
  from a linked one. Required reviews in branch protection are the control for
  those. If the provider cannot say who opened the pull request, or at which commit
  it stands, nothing is overridden; with `allow_author_override: true` only the
  commit is needed, since the opener no longer matters. The rule covers this
  command only; an override in the UI or through the API is unchanged.
- **Anyone who can comment can try it.** `vcs.require_push_permission_for_commands`
  does not apply to this command, so on a public repository any account can draw
  the refusal reply and a 👎, as any refused command can. A refusal before the
  commenter is known to be a linked account writes nothing to the audit log.

What you get back: 👍 when at least one gate was overridden, 👎 otherwise, and one
reply naming, per workspace, what was overridden on which run and commit, and why
anything else was not (a capability that is missing, a final failure, a newer
commit, or nothing to override). If a gate was released but the run could not be
moved on, the reply says so ("released …, but the run did not move on") rather
than reporting that nothing happened. Only workspaces with a run for the pull
request are listed. If none has one, the reply is the single line "no workspace on
this pull request has a run to override"; with `-W <workspace>` the named workspace
is always answered, including "no run for this pull request, so nothing to
override".

A reply listing more than five workspaces is folded into a collapsed block under a
one-line count summary, so a pull request with many workspaces does not fill the
thread; click the summary to read the lines. Five or fewer are shown as they are.
The summary counts a workspace as **still held** rather than released when its
gates were released and something is still holding its run: another gate the
commenter cannot override, a final failure, or a release the run did not move on
from. Those are the lines worth opening the fold for, so the count says so from
outside it. The reason is shown on a line of its own, outside the fold too:

```
**Terrapod** override by the GitHub account `@octocat` (id `583231`), acting as its linked Terrapod user within the link's pinned roles:

<details><summary>6 workspaces: 3 released, 1 still held, 1 refused, 1 nothing to override</summary>

- `prod-network`: overrode `policy` on run `run-0192f3…` at `2c91f4e`; the run is now `planned`
- `prod-compute`: overrode `policy` on run `run-0192f4…` at `2c91f4e`; the run is now `planned`
- `prod-storage`: overrode `security-scan` on run `run-0192f5…` at `2c91f4e`; the run is now `planned`
- `prod-edge`: overrode `policy` on run `run-0192f6…` at `2c91f4e`; the run is now `planned`; a pre-plan or pre-apply run task failed, and that verdict is final: no override can release it
- `prod-data`: `policy` needs `run:override`
- `prod-cache`: nothing to override: no gate holds its run (already overridden, or none failed)

</details>

Reason: `false positive, see ticket 42`
```

The reason is cleaned before it is used: backticks, `@` (so it cannot mention
anyone), line breaks and control characters are removed, and it is cut at 200
characters. It is shown in the reply and in the [status comment](#status-comment),
and written to the `run.override` [audit row](audit-logging.md) with the gates, the
run, the commit, the pull request and the four actor fields (`actor-type`
`vcs_user`, `actor-login`, `actor-id`, and the linked user's `actor-email`). It is
also recorded on the run itself (`runs.gate_overrides`), which is what the status
comment reads -- so the attribution outlives [`audit.retention_days`](audit-logging.md)
purging that audit row. No Terrapod email is recorded there. The gate itself records
the linked user's email as
`overridden-by`, as an override from the run page does. The audit log gets an
`override` row for each workspace that was overridden or refused; a workspace with
nothing to override, or no run for the pull request, gets none.

The `-W` flag, the reason and every line below the command are read by the same
rule as `plan`, `apply` and `unlock` (see
[A flag Terrapod cannot read is refused](#pr-comment-vocabulary)): a `-W` Terrapod
cannot read is refused with a usage reply rather than read as "every workspace", and
so is any word in the reason that starts with a dash (`ok -ish`). A dash inside a word
(`pre-prod`) or with spaces around it (`reviewed — fine`, `- fine`) is just text. The
refusal writes no audit row.

**Give the command its own comment, with the reason on the same line.** The reason
is the rest of the command line only; lines below it are never part of the reason,
but they are read for flags to the end of the comment, fenced code blocks included.
So a reason continued on a second line is dropped, and a comment that also quotes a
Terrapod reply (which shows `-W <workspace>`), the status comment's hint, or a
`terrapod apply -W prod` line below the command is refused as a whole. An edited
`terrapod override` comment is never acted on; post a new one.

## Command acknowledgement

Every `terrapod ...` comment is reacted to as soon as it is received, so you can
tell a command Terrapod never saw from one it saw and had nothing to do with:

| Reaction | Meaning |
|---|---|
| 👀 | Received. Replaced by one of the below once routed — an 👀 that stays is a command whose outcome is unknown. |
| 👍 | Acted on. For `plan` and `apply` that means queued, not finished — watch the status comment for the outcome. |
| 👎 | Not acted on. A reply on the PR says why. |

A command that is dropped gets a short reply explaining which of the
reasons applies: Terrapod is not tracking this PR, no apply-then-merge
workspace is affected by it, the named workspace is not among them, or the
command carried a flag Terrapod could not read (see
[PR comment vocabulary](#pr-comment-vocabulary)). An
unrecognised verb is named back to you (`Terrapod does not recognise
\`plna\``) with the command list, so a typo reads as a typo.

Reactions are best-effort. If the App installation has not accepted the
permission, you get no emoji and everything else — the reply, the status
comment, the commit status — works exactly as before. On GitLab commands
arrive by polling rather than webhook, so the acknowledgement appears within
one poll interval rather than immediately.

## Status comment

**Exactly one Terrapod-authored comment per pull request, edited in place** for
the life of the PR. Not one per workspace, not one per commit, not one per
status change — one comment, however many workspaces the PR affects and however
many times you push:

```
### Terrapod — all affected workspaces

| Workspace | Plan | Cost Δ | Apply | Mergeable |
|---|---|---|---|---|
| [`accounts-alpha-net`](…) | + 3 ~ 1 | +12.40 USD/mo | applied | yes |
| [`accounts-beta-compute`](…) | + 0 ~ 2 | no change | not applied | yes |
| [`shared-network`](…) | + 0 ~ 0 | — | will apply on merge | yes |

**Gates at `2c91f4e`**

- ✅ `terrapod/plan`: success — Planned 3 of 3 workspaces
- ✅ `terrapod/policy`: success — Gates passed for 3 of 3 workspaces
- ⏳ `terrapod/apply`: pending — Applied 1 of 2 workspaces; accounts-beta-compute (awaiting apply)

Comment `terrapod apply` to apply `accounts-beta-compute`.

<details><summary><code>accounts-beta-compute</code> — policy: passed · scan: passed</summary>
… every gate that can block this workspace, and how each ruled …
</details>

*Updated 2026-01-01T00:00:00Z*
```

The table covers every workspace whose runs reference this PR, in both modes.
`merge_then_apply` workspaces read "will apply on merge" in the Apply column, so
the mode distinction stays visible without a column of its own. **Cost Δ is the
monthly delta this run introduces, not the projected total.** The `Updated`
timestamp is there because refreshes are best-effort.

Each workspace gets a collapsed block naming every gate that can block it —
mandatory policy sets, enforced security scans, post-plan run tasks — and how
each ruled, passes included, in the order the run evaluates them. So the first
failing gate matches the run's `blocked-by` attribute. A workspace whose gate
failed is not offered a `terrapod apply` that would be refused.

The **Gates** block lists the aggregate commit statuses Terrapod posted for the
head commit (`terrapod/plan`, `terrapod/policy` and, when a workspace applies
before merge, `terrapod/apply`), with the same state and description each check
shows, under the names you configured. It is computed by the same code that
decides the checks, from the database at each refresh, so it can lag a check by
one refresh. A line ends `(not posted yet, retrying)` or `(refused by the
provider)` when Terrapod knows that status could not be posted. It cannot tell
when no connection could post or Redis could not be read, so treat it as what
Terrapod computed, not a guarantee of what the provider shows. A pending state is shown as `pending` on
both providers. The block is **left out, not guessed**, while Terrapod has no
record of which workspaces the PR affects: before the first poll that evaluated
the PR, or while Redis is unavailable. See [Branch protection](#branch-protection).

A **module** pull request gets the same single comment, one row per consuming
workspace, rather than a comment each.

**Finding the comment does not depend on stored state.** The body carries a
hidden `<!-- terrapod:status-comment -->` marker, so Terrapod edits its own
comment even when the recorded id is lost — a rebuilt PR session, or a comment
posted before the id was tracked. That is what makes "exactly one" hold rather
than merely being the intent.

Comments posted by older versions are left where they are; the next status edits
the one it finds, or posts one if there is none.

## Branch protection

Terrapod posts three **aggregate commit statuses** on every open pull request
of a repository it polls, with fixed names, so a branch-protection rule can
require them whatever workspaces the change touches:

| Context (default) | Require it? |
|---|---|
| `terrapod/plan` | **Yes** |
| `terrapod/policy` | **Yes** |
| `terrapod/apply` | **Only with [`apply_is_required_check`](#requiring-terrapodapply)**, and GitHub only |

The names, the state mapping per provider and the configuration keys are in
[Aggregate statuses](vcs-integration.md#aggregate-statuses). Branch protection
needs no new permission: the statuses use the commit-status permission the
integration already has, and Terrapod does not read the repository's
protection rules. Everything described here is scoped to the repository.

### Requiring `terrapod/apply`

Requiring it is **opt-in**, needs one setting, and is GitHub-only. Without that
setting it deadlocks an `apply_then_merge` workspace, which is why it was
"never" before Terrapod had the switch.

**The deadlock.** Before the apply, `terrapod/apply` is `pending`, and GitHub
documents a required check as one that ["must have a `successful`, `skipped`, or
`neutral` status before collaborators can make
changes"](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches).
As far as we know that surfaces as the pull request's `mergeable_state` being
`blocked`, and Terrapod refuses `terrapod apply` while the
mergeability check reports `blocked` (`dirty`, `blocked` and `behind` all
refuse: `github_service.py`'s `_GITHUB_BLOCKING_STATES`, read by
`run_service._check_mergeability_or_block`). So the apply is refused until the
status is green, and the status cannot turn green until the apply has run.
Nothing clears it.

**The switch.** Set
`api.config.vcs.commit_statuses.apply_is_required_check: true` and the gate
stops refusing on `blocked` alone:

```yaml
api:
  config:
    vcs:
      commit_statuses:
        apply_is_required_check: true
```

It is a **statement about your branch protection**, not a feature flag.
Terrapod cannot read a branch's required checks — the endpoint that lists them
needs a repository-administration permission the App does not have, and which
every existing installation would have to re-approve — so you are telling it the
one thing only you know. Set it when `terrapod/apply` really is required, and
leave it alone otherwise: it is scoped to the deployment, so it applies to every
`apply_then_merge` workspace at once.

**What it does and does not relax.** Only GitHub's `blocked` is disregarded,
and only because a pending required status of ours is enough to produce it on
its own. Everything else refuses exactly as before — `dirty` (merge conflicts),
`behind` (out of date), a draft pull request, a closed one, and the transient
state GitHub returns while it is still computing mergeability. The disregard is
logged, naming the state and the status.

**Why that is sound rather than a hole.** The confirm-time check was never the
enforcement. The enforcement is GitHub's own merge call, which Terrapod makes
*after* the apply and which applies branch protection in full; the gate is an
advance warning that saves applying when the merge will obviously fail. So the
cost of setting this wrongly is bounded and already a handled outcome: if
something else really was blocking — a missing review, a code-owner approval,
another required check — Terrapod applies, GitHub refuses the merge, and the
pull request is left open with the change applied. That can already happen
whenever somebody pushes between the gate and the merge.

**It is ignored while the aggregates are off.** With
`commit_statuses.enabled: false` nothing posts `terrapod/apply`, so there is no
status of ours for protection to wait on and no block of ours to disregard.
Turning the aggregates off cannot leave a relaxed apply gate behind.

**GitLab does nothing with it.** See [the GitLab
paragraphs](#configuring-the-required-checks) below: there is no per-name
required check to set, and GitLab's merge states already tolerate a pipeline
that has not finished, so the gate does not refuse by this route there anyway.

If you would rather not think about any of this, require `plan` and `policy`
and leave `apply` out: both go green **before** the apply, and the switch stays
`false`.

### What each status means

| | `merge_then_apply` (default) | `apply_then_merge` |
|---|---|---|
| `terrapod/plan` | `success` once the speculative plan of every affected workspace has finished | `success` once the full run has planned, **even though the run then waits for `terrapod apply`** |
| `terrapod/policy` | `success` unless a **recorded** mandatory failure exists on the speculative plan (or it errored). Speculative plans are never held at a gate, and the AI policy gate does not rule on them: the gates are enforced on the apply after merge. It does **not** mean every gate passed | `success` once the post-plan gates of every affected workspace have ruled and passed |
| `terrapod/apply` | not posted, unless another workspace on the repository is `apply_then_merge` (then it only counts those workspaces) | `pending` until the apply lands, `success` once it has (a plan with no changes counts as applied), `failure` if the apply fails or the run is discarded or canceled |

A planned `apply_then_merge` run is therefore `plan` **success** and `apply`
**pending**. This differs from the per-workspace `terrapod/<workspace>` status
of the same run, which stays `pending` until the apply: that is the status that
would have held a required check unmet. `plan` reports plan completion only; the
gates are `policy`'s, so a run held at a gate is `plan` success and `policy`
`pending` or `failure`. **Require both**, or a PR can merge past a held gate.

`policy` is `failure`, not `pending`, for a gate that failed and is waiting for
an override: somebody has to act, and red says so. `pre_apply` run tasks are
created when you confirm the apply, so they count towards `apply`; if they were
in `policy` they would turn a required check pending in the middle of
`terrapod apply` and get the apply refused.

### A pull request that touches no workspace

A repository can have workspaces that a given PR never touches. Such a PR has
no run, no session and no trigger, so nothing else would ever post a status for
it, and a required check nobody posts sits at **Expected** for ever. Terrapod
posts `terrapod/plan` and `terrapod/policy` as `success`
(`No Terrapod workspaces affected`) from the poll cycle, once it has evaluated
**every** workspace of the repository against the PR's head commit, and
`terrapod/apply` as `success` (`Nothing to apply`) when a workspace on the
repository is `apply_then_merge`. A missing run never proves a PR touches
nothing: the evaluation has to complete first. That is why the cases below
read `pending`, not `success`.

The same holds for a PR into a **branch no workspace tracks** (a `release/*`
branch, say): the poll cycle posts `plan` and `policy` as `success` for it, so a
ruleset that requires them on every branch does not leave it at Expected. It
needs a complete listing of the repository's open PRs and every workspace's
tracked branch to be known. When a workspace's branch cannot be resolved (or
its connection is disabled) the PR is `pending`, naming that workspace. When the
listing is cut off by its bound, Terrapod posts nothing for that PR until the
listing is complete. Branch names are compared exactly and case-sensitively, as
the planning filter does.

### When a status is not green

| You see | Status | Why, and what to do |
|---|---|---|
| `Evaluating affected workspaces` | `pending` | Terrapod has no complete record of which workspaces this commit affects: the first poll has not run yet (up to one poll interval, 60 seconds by default), Redis was unavailable, or a failed candidate registration marked the records unverified (`terrapod_vcs_pr_records_unverified` is 1). It clears on the next successful poll. |
| `<workspace> (run not created)` | `pending` | The workspace is affected or may be, but its run could not be created: the archive fetch failed, or the run was refused (for example a configure-after-apply workspace with no configure operation declared, or one that is locked). A workspace that declares no plan/apply operation is not affected and does not show here. Check the workspace's `vcs-last-error` and the API log. |
| `<workspace> (not evaluated)` | `pending` | The workspace's poll failed before it looked at this PR, so Terrapod cannot say the PR does not touch it. This includes a workspace that tracks a **different branch**: one persistently failing workspace holds every PR on its repository `pending`, deliberately and visibly. Fix the workspace. |
| `<workspace> (connection disabled)` | `pending` | The workspace's VCS connection is disabled, so it can never plan its pull requests, and every PR on its repository stays pending on `plan` and `policy`. Re-enable the connection, or repoint or delete the workspace. Turning off the per-workspace statuses does not exclude it. The checks are posted by another active connection on the same repository, if there is one; with none, nothing is posted and a required check stays Expected. `terrapod_vcs_disabled_connection_candidates` counts these workspaces and the periodic cycle logs a warning. |
| `<workspace> (not planned: fork PR)` | `failure` | The PR comes from a fork and the workspace has not opted in (`allow-fork-pr-plans`, default off), so it was skipped without looking at the diff. Terrapod cannot tell whether the fork touches the workspace, so it fails closed. See [Pull requests from forks](vcs-integration.md#pull-requests-from-forks). |
| `<workspace> (queued)` | `running` (GitHub `pending`) | The run has not started. For an `apply_then_merge` workspace that is a manual lock or another apply-capable run in flight on the workspace (apply-capable runs do not start on a locked workspace); speculative plans of `merge_then_apply` workspaces are not held by the lock. Unlock, or wait for the other run. |
| `<workspace> (errored)`, `(discarded)`, `(canceled)` | `failure` | The plan did not finish, and Terrapod does not count an errored plan as planned. `policy` reads `(not checked)` for the same workspace. Re-plan with `terrapod plan` or push. |
| `<workspace> (<gate> failed, awaiting override)` | `policy` `failure` | A mandatory gate failed and an override or a discard is needed. `(…, final)` marks a pre-plan run task failure, which cannot be overridden (a pre-apply run task failure shows under `apply`). |
| `<workspace> (held)` | `policy` `pending` | The plan finished and something holds the run that the checks cannot name yet; it resolves when the gate result lands. |

### Configuring the required checks

Contexts are matched by **exact name**. As far as we know neither GitHub nor
GitLab matches a prefix or wildcard for required commit statuses, which is why
the aggregate names exist rather than asking you to require
`terrapod/<workspace>` for each workspace (and a workspace added later would
not be required until you added it).

**GitHub, branch protection rule:** Settings → Branches → edit the rule →
*Require status checks to pass before merging* → search for and add
`terrapod/plan` and `terrapod/policy`. **GitHub rulesets:** add *Require status
checks to pass* and add the same two names. As far as we know GitHub offers
only contexts it has seen on a recent commit in the search box, so open a pull
request first so the names appear; if you cannot select them, type the
name exactly.

**GitLab:** Terrapod posts the aggregates as commit statuses to the `/statuses`
API (`name=terrapod/plan`, states `pending`, `running`, `success`, `failed`).

> **Everything in this GitLab subsection is documentation-derived.** We have no
> GitLab instance to test against, so it is read off GitLab's published
> documentation rather than measured, and it is labelled that way deliberately:
> a doc-derived claim written as a measured one reads as settled and stops the
> next person checking. Try it on a test project before relying on it.

**There is no per-name required check on GitLab, and that is the thing to plan
around.** GitLab offers no equivalent of GitHub's "require these contexts": the
merge check is [*Pipelines must
succeed*](https://docs.gitlab.com/user/project/merge_requests/auto_merge/), and
it is all-or-nothing on the merge request's pipeline. So neither the per-context
advice in the table at the top of this section nor the
[`apply_is_required_check`](#requiring-terrapodapply) switch **can be expressed
on GitLab at all**: that table is a GitHub table.

**A Terrapod commit status is expected to count towards that check**, which
inverts an earlier reading of ours that it would not. GitLab's [commit status
API](https://docs.gitlab.com/api/commits/) documents the posted status as
becoming a pipeline job: *"Existing pipelines are searched first to append the
job to"*, and *"If no suitable pipeline exists, a new pipeline is created with
`CI_PIPELINE_SOURCE: external`"*. A status is therefore not outside the pipeline
model, and a pending or failed Terrapod status should leave the pipeline
unsuccessful and the merge request unmergeable while *Pipelines must succeed* is
on. The same page flags its own edge: *"When duplicate pipelines exist for the
same commit, it can be ambiguous which pipeline receives the external status."*

**For `apply_then_merge` the consequence is the mirror of GitHub's.** All three
aggregates land in one pipeline, so the pipeline cannot be successful until
`terrapod/apply` is — there is no way to exempt it. That does not deadlock,
because Terrapod's own apply gate accepts GitLab's `ci_must_pass` and
`ci_still_running` merge states as mergeable (`gitlab_service.py`'s
`_GITLAB_MERGEABLE_DETAILED`), so it applies, `apply` goes green, and the
pipeline is green by the time Terrapod merges. The GitHub-side
[`apply_is_required_check`](#requiring-terrapodapply) switch is therefore not
needed on GitLab and does nothing there. Whether GitLab reports those merge
states for an externally-posted status is itself unverified.

**GitLab's *external status checks* are a different mechanism and Terrapod does
not use them.** They are configured per project rather than by the integration,
GitLab badges [that
page](https://docs.gitlab.com/user/project/merge_requests/status_checks/) **Tier:
Ultimate**, and by default *"merge requests in projects can be merged even if
external status checks fail"* unless *Status checks must succeed* is selected.
Nothing here posts one.

#### Renaming a status

Changing `plan_name`, `policy_name` or `apply_name` only affects commits posted
afterwards: **old contexts stay on old commits**, and a rule that still requires
the old name waits for a status that will never be posted on new commits (it
shows as Expected). Change the names in Terrapod and in the branch-protection
rule together, and expect existing open pull requests to need a new push (or a
fresh poll) before they carry the new names.

### Turning the per-workspace statuses off

With `api.config.vcs.commit_statuses.per_workspace: false` a pull-request run no
longer posts `terrapod/<workspace>`, which keeps the commit's check list short
on a repository with many workspaces. The aggregates and the comment are
unaffected, and branch-push runs and module-impact checks keep their statuses.

A workspace named `plan`, `policy` or `apply` (or whatever your aggregate names
end in) never posts its own `terrapod/<workspace>` status, on any kind of run,
because it would overwrite the aggregate; Terrapod logs a warning each cycle
naming such workspaces.

## Monorepo behaviour

A PR can touch multiple workspaces. `terrapod apply` (no `-W`) operates on all apply-then-merge workspaces ready to apply, in the order their plans finish. `-W <name>` scopes to one; a `-W` Terrapod cannot read (an en dash, a lowercase `-w`, no space) is refused rather than widened to all.

**Auto-merge** fires only when every PR-affected workspace meets its per-mode required state at the pull request's current head:

- `apply_then_merge` → successful applied run for the head SHA (or `has_changes=false`, which auto-counts)
- `merge_then_apply` → speculative plan succeeded

Which workspaces count depends on the poller's record of what the head affects:

- **When the record for the head is settled** — present, complete, and with nothing the [aggregate statuses](#what-each-status-means) would list as undecided, not evaluated, fork-skipped or "no run yet" — the gate counts only the workspaces with a run at the head. A workspace that only an earlier commit touched, because a push or force-push dropped its change, no longer holds the merge shut, and opting it into `auto_merge` no longer arms the merge.
- **Otherwise** (no record, an unsettled one, a record or run read that fails, or `commit_statuses.enabled: false`) the gate behaves as it did before: every workspace with a run for the pull request, at any commit, must meet its state at the head.

The API logs `auto_merge gate path` with `path=head_scoped` or `path=fallback` and the reason, then `auto_merge gate not met` naming the workspace that holds it. On the head-scoped path, `auto_merge: no opted-in workspace at the head` means the only workspaces with `auto_merge` on were dropped from the pull request.

The merge is pinned to the head the gate evaluated: Terrapod sends that commit's SHA with the merge call, so a push that lands after the gate ran is refused by GitHub or GitLab with a `409` and read as not merged. The gate is evaluated again when an `apply_then_merge` run at the new head completes (a zero-change plan counts). If the new head has none, because it affects no workspace or only `merge_then_apply` ones, merge on the provider.

When auto-merge is held by an unmet workspace gate or refused by the VCS provider (for example a `403`/`405` merge-method restriction or an error calling the provider), Terrapod records the outcome on `PRSession` and adds an `auto-merge:` line to the PR status comment while the pull request is open (`auto-merge: waiting — ...` or `auto-merge: not merged — ...`, rendered inline as code and capped at 80 characters; exception details stay in the API server log). Pushing a new head commit or merging the pull request clears the line.

Three consequences are worth knowing:

- **A workspace applied at an earlier head and then dropped from the PR no longer blocks the merge.** Its applied change stays in the infrastructure while the pull request no longer contains it. That is what the aggregate statuses already report, and it is what a push that drops a change asks for, but nothing reverts the earlier apply.
- **The two sets are scoped differently.** The aggregate statuses read the repository's workspaces on any VCS connection; the gate reads the workspaces on the session's connection and repository.
- **A missing record does not refuse the merge.** The gate runs only when an apply lands, and nothing re-checks it after the record settles, so refusing there would stall merges the gate allows today.

If you want to merge despite incomplete applies, merge the pull request on the provider. There is no Terrapod command for it: a comment-driven force-merge would mean anyone able to type a comment could land a change whose applies had not finished, bypassing the gate above — so the decision stays with whoever the repository already trusts to press Merge. Unapplied workspaces get a banner on their detail page indicating known drift between code and infrastructure.

## A push may imply a configure as well as a plan

A workspace can have an Ansible [configure operation](ansible-configure.md)
beside its plan/apply one, and the two have different roots — so one push
decides **which operations it implies**, not just whether to run:

| A commit touching… | creates |
|---|---|
| `working-directory`, or a `trigger-prefixes` entry | a plan/apply run, as always |
| `config-directory`, with `auto-configure-enabled` on | a configure run |
| both roots in one push | both; the plan/apply first, with the configure queueing behind it on the workspace's own serialisation |
| neither | nothing |

The ordering is not cosmetic: an apply may write the very inventory rows a
configure reads, so a configure that ran first would target a stale host set.
Where the workspace has `configure-after-apply` on, the plan/apply run **is**
the configure — one composite run rather than two.

A configure fired by a push carries no run options, because a push cannot
express one: it runs the workspace's `default-playbook` against its
`default-limit`, and **an empty default limit means every host in the
inventory**. That is what bounds the trigger, and
[Running a Configure](ansible-configure.md) is where the trade is set out.

## Webhook + polling

Hook-and-poll: webhooks accelerate, polling is the source of truth. Every behaviour described here works without webhooks configured — Terrapod's poll cycle (default 60s) handles new commits, new comments, new reviews, and PR-closed events.

If you configure webhooks, the same events arrive in seconds instead of up to one poll interval. Either path produces the same outcome; a Redis dedup key ensures each command is processed exactly once even when webhook and poll race.

## GitHub App permissions

If you're moving an existing Terrapod installation onto apply-then-merge, the GitHub App needs two permission upgrades:

| Permission | Required for |
|---|---|
| **Issues: Read & Write** | Posting and reading PR comments (PR comments use GitHub's Issues API) |
| **Contents: Read & Write** | Performing the auto-merge. GitHub's `PUT /repos/{o}/{r}/pulls/{n}/merge` endpoint creates a commit on the target branch, which requires `contents: write` — verified via the `X-Accepted-GitHub-Permissions` response header. Note that this is *Contents*, not *Pull requests* (which `Read` is sufficient for, since the App reads PR state but doesn't modify it). |

Checking a commenter's push access needs nothing beyond the `metadata: read` every installation grants, so it costs no permission upgrade.

If you only need apply-then-merge without auto-merge, `Contents: Read` is sufficient — the apply phase doesn't touch the merge API.

Webhook event subscriptions:
- `issue_comment` — receive `terrapod ...` commands sub-second
- `pull_request_review` — refresh mergeability after approvals
- `pull_request` (events: `closed`) — release the workspace lock and reconcile PR-session state when a PR is merged or closed without an apply

Existing installations have to accept the permission upgrade once via the GitHub org-admin UI. Until accepted, default-mode workflows are completely unaffected; apply-then-merge is simply unavailable.

## GitLab token scope

Project / Group access tokens need `api` scope (the existing requirement covers the new endpoints). Webhook events: enable `Merge request events`. Enabling `Comments` achieves nothing: the GitLab receiver consumes push, tag-push and merge-request hooks only, so `terrapod ...` commands arrive through the comment poller rather than a webhook, within one poll interval as noted above.

## Troubleshooting

**"Apply blocked by mergeability"** — your branch protection rejected the apply. The reply to `terrapod apply` gives the reason (`Cannot apply <workspace> yet — <reason>`); the PR status comment shows it too, cut to 60 characters. Fix on the VCS side (resolve conflicts / get approval / rerun status checks), then comment `terrapod apply` again.

**"PR #X currently holds the lock"** — another PR is mid-flight on the same workspace. Wait for it to merge/discard, or merge/discard it yourself, then push your PR to retrigger the plan.

**Stale plan after a sibling apply** — `terrapod plan` to replan against the new state, then `terrapod apply`.

**A commit status that stays "Blocked by …"** — the plan finished and a post-plan gate is holding the run: a mandatory run task, a mandatory policy set, an enforced security scan, or the AI policy gate. The status names which. Override it from the run's matching tab, comment [`terrapod override`](#overriding-a-gate-from-the-pull-request) from a linked account, or discard the run. The check stays unmet meanwhile, so the PR cannot merge past it.

**`terrapod override` answers "… is not linked to a Terrapod user"** — the command acts only for a [linked](#linking-your-vcs-identity) account. Link the VCS account it names, then comment again.

**`terrapod override` answers "… needs `run:override`"** (or `run-task:manage`) — the linked user's roles, within the link's pin, do not include that capability on the named workspace. Ask for a role that does, or have someone who holds one comment.

**`terrapod override` answers "… opened this pull request"** — the commenter's account, or another account linked to the same Terrapod user, opened the pull request, and `api.config.vcs.allow_author_override` is `false`. Ask a reviewer.

**`terrapod override` answers "a newer commit is being evaluated"** — the workspace's latest run is for an older commit than the pull request's head. The new commit's run evaluates its gates afresh; override that one once it is held.

**`terrapod override` answers "released …, but the run did not move on"** — the gate was overridden and recorded, and moving the run on failed afterwards. Check the run; the reconciler normally picks a released run up on its next pass.

**`terrapod override` answers "This command was not run: Terrapod could not read …"** — the `-W` flag, or a word in the reason, is flag-shaped and could not be read (a typographic or fullwidth dash, quotes or brackets around it, text glued to the name, a reason word such as `-ish`, or a `-W` anywhere below the command, including a quoted Terrapod reply or a code block). Retype the flag with a plain `-`, write the reason on the command line without a dash starting a word, and post the command in a comment of its own. See [PR comment vocabulary](#pr-comment-vocabulary).

**The override summary says "still held"** — those workspaces had gates released
and something is still holding the run: a gate the commenter lacks the capability
to override, a final failure no override can release, or a release the run did not
move on from. They are counted apart from "released" because they are the ones
needing a look; open the fold and read their lines.

**`terrapod override` answers "nothing to override"** — no gate holds the run: it was already overridden, it never failed one, or it is still running. Read the workspace's block in the status comment.

**`terrapod override` answers "no workspace on this pull request has a run to override"** — none of the apply-then-merge workspaces on the repository has a run for this pull request yet: no plan has started, or the change touches none of them. Wait for the plan, or name a workspace with `-W <workspace>` to get a direct answer for it.

**"No changes — nothing to apply"** — the plan found nothing to do, so no apply was launched. The run still reaches `applied` because it is complete, not because anything was applied.

**Comment didn't trigger anything** — look at the reaction first. **No reaction at all** means the comment never reached the dispatcher: check that it starts with `terrapod` at the beginning of a line (a command inside a code fence is ignored by design), that the GitHub App has Issues permission accepted, and the API pod logs for `vcs_comment_dispatch` events. **👎 with a reply** means it arrived and the reply says why. **👀 that never changes** means dispatch started and did not finish — check the API pod logs. On **v1.11.2, v1.10.7 and earlier this was the normal outcome of a *successful* GitHub command** and not a fault at all: Terrapod sent GitHub the GitLab emoji names `thumbsup`/`thumbsdown`, GitHub's reactions API takes only `+1`/`-1`, and because an acknowledgement must never stop a command running the rejection was swallowed. The command itself always ran — read the status comment rather than the reaction. Fixed in v1.11.3 and v1.10.8; nothing to configure, and GitLab was never affected. If reactions are absent everywhere but replies still appear, the App has not accepted the permission that lets Terrapod react; that is cosmetic and nothing else is affected.

**A required `terrapod/plan` or `terrapod/policy` check sits at "Expected"** — GitHub never received that context for the head commit. Check, in order: the repository has at least one workspace with a VCS connection (a repository Terrapod does not poll gets nothing; a PR into a branch no workspace tracks does get its statuses, unless the open-PR listing was cut off, in which case nothing is posted until it is complete); the connection is active (with every connection on the repository disabled nothing is posted); the poll has run since the push (up to one poll interval); Redis is reachable (with Redis down Terrapod posts no aggregate statuses); and the required name in branch protection is exactly the configured `plan_name`/`policy_name`. After renaming a status, see [Renaming a status](#renaming-a-status).

**`terrapod/plan` stays `pending` with a workspace named in brackets** — read the bracket against [When a status is not green](#when-a-status-is-not-green): `(run not created)`, `(not evaluated)`, `(connection disabled)` and `(queued)` each have a different remedy.

**`terrapod apply` is refused as blocked and `terrapod/apply` is pending** — `terrapod/apply` is required in branch protection and Terrapod has not been told so, so the gate is refusing the apply that would clear it. Set `api.config.vcs.commit_statuses.apply_is_required_check: true`, or remove it from the required checks: see [Requiring `terrapod/apply`](#requiring-terrapodapply).

**Workflow flip rejected** — you can't change `vcs_workflow` while PR runs are in flight on the workspace. Cancel or merge those PR runs first.

**"Pull request #N is no longer open" on a PR that is open**, or `terrapod ...` answering that Terrapod is not tracking a live pull request — on v1.11.2, v1.10.7 and earlier this happened when another workspace shared the connection and repository but tracked a different base branch: that workspace's poll considered only its own branch's pull requests and closed the rest. It is fixed in v1.11.3 and v1.10.8, with nothing to configure. **A session already closed by it does not come back on its own**, and a `terrapod ...` command does not reopen one — the command is answered with "not tracking this pull request" and nothing writes the session back to open. Recover it by pushing a commit to the pull request, which creates a run against the new head and reopens the session; closing and reopening the pull request has the same effect.

## See also

- [Atlantis docs](https://www.runatlantis.io/docs/using-atlantis.html) — the prior art
- [`docs/vcs-integration.md`](vcs-integration.md) — VCS connection setup
- [`docs/rbac.md`](rbac.md) — Terrapod's RBAC (which does *not* gate comment-driven applies)
- [`docs/audit-logging.md`](audit-logging.md) — dual-actor audit model
- [`docs/security-hardening.md`](security-hardening.md#give-the-plan-phase-a-narrower-identity-than-the-apply) — giving the plan phase a narrower cloud identity than the apply, and what that does not buy you


## `apply_then_merge` and auto-apply are incompatible

A workspace using `apply_then_merge` cannot have auto-apply enabled, in any
mode. The API refuses the pair with a `422` — on workspace create, on PATCH, and
on bulk-update, which checks it against every matched workspace before touching
any of them.

The reason is the ordering the workflow is named for. Under `apply_then_merge`
the apply runs **before** the PR merges, so an auto-apply would apply
infrastructure changes from a branch nobody has approved — which is precisely
what the workflow exists to prevent. Under the default `merge_then_apply` the
review has already happened by the time the apply is queued, so auto-apply is
compatible there.

To move a workspace between them, change one setting at a time: turn auto-apply
off first, then switch the workflow.
