# Running a Configure

**This page documents the 2.0 line.** Ansible support ships in **2.0**. It is
**not** in the 1.11.x line, which is held under extended support until at least
2027-03-17, so `configure_enabled` and everything on this page is refused by a
1.11.x API as an unknown attribute. If you run 1.11.x, nothing here applies until
you upgrade — see [Upgrading to 2.0](upgrading-to-2.0.md).

A [configure operation](runners.md#what-a-configure-actually-runs) runs the
workspace's playbook against the hosts in its
[inventory](ansible-inventory.md). This page is about how one **starts**.

A configure is an ordinary **run** carrying a flag, not a second kind of
object — so it has a run id, a log, a status, notifications, an audit trail and
a cancel button, exactly as a plan or an apply does. `applied` means applied
**and** configured.

Five routes start one. The manual route needs only the operation declared; every
automatic one is off until you turn it on:

| Route | What triggers it | What it runs |
|---|---|---|
| **Manual** | the Configure button on the workspace's Runs tab, `POST /api/v1/runs` with `is-configure: true`, or the `terrapod_run_create` MCP tool | the workspace's `default-playbook` against its `default-limit`, or whatever the invocation overrides |
| **On push** (`auto-configure-enabled`) | a commit that changes a file under the workspace's `config-directory` | the declared defaults — a push carries no run options |
| **After an apply** (`configure-after-apply`) | every apply on this workspace, on the **same run** — or one apply, when a run asks for it (below) | the declared defaults |
| **On an inventory change** (the same `auto-configure-enabled`) | any change to the declared inventory that did **not** arrive through git — a host, group, membership or variable written through the API, the MCP tools, the UI, or by a Terraform apply declaring `terrapod_inventory_*` rows | the declared defaults |
| **On a cron schedule** (`scheduled-configure-enabled`) | the workspace's own `scheduled-configure-cron` in its `scheduled-configure-timezone`, firing once per occurrence and never catching up | the declared defaults |

### What apply-then-configure is for

Two uses, and they are worth separating because only the first is obvious.

**Configuring what Terraform just created.** The apply provisions the EC2
instances, the VMs, the managed hosts; the configure in the same run installs
and configures what runs on them. The apply may create the very inventory rows
the configure reads, which is why the ordering is forced rather than chosen.

**Filling the gaps Terraform leaves.** Plenty of real work has no decent
provider resource behind it, or is not stateful enough to model as one — an API
call that has to happen after the infrastructure exists, a one-shot
registration, a vendor endpoint nobody has written a provider for, a step whose
result is not a resource. Reaching for a `null_resource` and a
`local-exec`/`remote-exec` provisioner is the usual answer, and it is a poor
one: a provisioner is invisible to the plan, so nobody reviews it before it
runs, and when it fails it fails outside the engine's model of what happened. A
configure phase is the better home for exactly that work -- a reviewed phase of
the same run, with its own log, its own per-host result rows and its own place
in the audit trail.

The second use is also why **`compare` and `deploy` follow `configure`** rather
than the other way round on a workspace that declares both — a gap-filling
configure can be a *prerequisite* of a Helm deploy, not merely a neighbour of
it.

### Asking for one apply-then-configure, or declining one

`configure-after-apply` on the **workspace** is a standing setting: every apply
there is a composite. A single run can override it, in either direction, by
sending the attribute of the same name on `POST /api/v1/runs`:

| `configure-after-apply` on the run | What runs |
|---|---|
| **omitted** | whatever the workspace says. This is what the `terraform`/`tofu` CLI and a git push do — neither can pass a flag |
| **`true`** | plan, apply **and** configure, on a workspace that does not normally chain them |
| **`false`** | plan and apply, **skipping** the configure on a workspace that normally runs it |

Three states rather than two, because omitting it and declining it are
different requests: a client that sent `false` for "nothing asked" would stop
every `configure-after-apply` workspace producing a composite. The SDK models
it as `*bool` and the MCP tool's `configure_after_apply` is optional for the
same reason.

`true` is **refused with a 422** rather than ignored on a plan-only run or a
destroy — there is no apply for a configure to follow — and on a workspace that
declares no configure operation. The caller asked for an apply they would not
get, so the refusal names which of the three it was.

The workspace setting is still the only route for the CLI, which is why it
stays.

### A plan that found no changes still configures

"Every apply" means every apply, including one with nothing to apply. When a
plan reports no changes, **no apply Job is launched** -- there is nothing for it
to do, and an empty apply would fail on the state upload -- but the run hands
over to its configure exactly as a real apply does.

That is deliberate rather than incidental. A configure does not depend on the
apply having moved anything: the playbook is the operator's, it is expected to
be idempotent, and the inventory it targets may have been declared by an earlier
run. A plan finding nothing to do is not a reason to withdraw a configure the
workspace asked for.

The run reports an `applied-at` timestamp either way, so there is nothing in it
to tell the two apart -- which is why this is written down. Before 2.0 such a
run went terminal at `applied` and the configure was silently skipped; see
[Upgrading to 2.0](upgrading-to-2.0.md#a-zero-change-plan-now-runs-its-chained-configure).

### On a schedule

A workspace can run a configure on a **cron schedule**:

| attribute | meaning |
|---|---|
| `scheduled-configure-enabled` | off by default |
| `scheduled-configure-cron` | a five-field expression, e.g. `0 2 * * 2` for 02:00 every Tuesday |
| `scheduled-configure-timezone` | the IANA zone the expression is read in; `UTC` by default |
| `scheduled-configure-last-at` | read-only — when it last fired |

The zone is what makes it a schedule rather than an interval: `0 2 * * *` in
`Europe/London` is 02:00 there in January **and** in July, which is 02:00 UTC
in one and 01:00 UTC in the other.

A scheduled run carries no run options, so it runs `default-playbook` against
`default-limit`, exactly as a push-triggered one does — `default-limit` is what
stops it going estate-wide.

**Refused at the write, with a 422 naming the field:** an expression that does
not parse; a six-field (seconds) expression, because a configure takes minutes
to hours and the scheduler does not tick that fast; a schedule firing more often
than every 300 seconds, measured from the schedule itself rather than its text,
so `*/1 * * * *` and `0,1 * * * *` are both caught; and a zone that is not an
IANA name. The expression is stored **exactly as you wrote it** — never
reformatted — so what you read back is what you set.

**It fires once, never catching up.** The next occurrence is computed from when
the schedule last fired, so a deployment that was down across an occurrence runs
one configure when it returns rather than one per missed window. Turning the
schedule on stamps that moment too, so enabling "02:00 daily" at 14:00 waits for
02:00 instead of configuring the fleet on the spot.

**It skips rather than queues** when the workspace is locked or a configure is
already on its way, and skipping does not advance the stamp — so a schedule that
collided with a long configure fires at its next occurrence rather than being
treated as having fired.

This reverses a 2026-10-22 decision that there would deliberately be no
scheduled configure. The objection then was to a second scheduling vocabulary
beside drift detection's; what changed it is that AWX schedules job templates as
a first-class feature, so a team migrating arrives with schedules they depend
on. Drift detection keeps its interval, because the two answer different
questions — drift asks how stale a view may be, a schedule asks when something
should happen.

## Turning it on

```hcl
resource "terrapod_workspace" "fleet" {
  name              = "fleet"
  configure_enabled = true          # the workspace HAS a configure operation
  config_directory  = "ansible"     # where its ansible.cfg and playbooks live
  default_playbook  = "site.yml"
  default_limit     = "canary"      # ← the blast radius, and see below

  auto_configure_enabled = true     # a push to ansible/ configures
  configure_after_apply  = false    # an apply does not

  # ...and on a calendar. The zone is what keeps an overnight run overnight
  # across a daylight-saving change; omit the cron for no schedule.
  scheduled_configure_enabled  = true
  scheduled_configure_cron     = "0 2 * * 2"   # 02:00 every Tuesday
  scheduled_configure_timezone = "Europe/London"
}
```

`configure_enabled` is the declaration; the other three are triggers and mean
nothing without it. All four default to **false** for an existing workspace,
so upgrading changes nothing about what runs.
`scheduled_configure_last_at` is read-only — it is when the schedule last fired.

This block is the workspace half on its own. For the whole of it in one piece —
these settings plus the inventory rows, the credential and the placeholder that
joins them — see [one worked example, from nothing to a configure that
runs](ansible.md#one-worked-example-from-nothing-to-a-configure-that-runs).

### Or let the service catalog turn it on for you

A [catalog item](service-catalog.md#provisioning-an-ansible-first-workspace) can
declare the Ansible half it provisions, so a consuming team gets a workspace with
`configure-enabled`, `config-directory`, `default-playbook` and `default-limit`
already set, an inventory its first apply wrote, and the playbook copied out of
the blessed module. Nothing is written by hand and the playbook is versioned with
the module.

The triggers are **not** templated: a provisioned instance has the operation and
no trigger, and because the catalog clamp withholds `run:apply` from everyone but
a platform admin, a configure on a catalog instance is started by an admin — or
by an admin turning `configure-after-apply` on for that instance once.

## An inventory change configures, and the debounce is a settle

The on-push trigger watches `config-directory`, so it sees a playbook or an
inventory **file** change. An inventory change written any other way — the API,
the MCP tools, the UI, or a Terraform apply declaring `terrapod_inventory_*`
rows — fires the same trigger, under the same `auto-configure-enabled` flag.
There is no second switch.

**Any change counts, including a deletion.** The signal is an equality token over
the declared rows: a count *and* a latest-modification time per table. The count
is what makes a removal visible, so taking a host out of a group fires a
configure — which matters, because every pattern naming that group now resolves
to a different set.

**A burst becomes one run.** A single `for_each` over fifty instances writes
fifty hosts, fifty host variables and fifty memberships. A configure is queued
only once the inventory has been **unchanged for a full cycle**, so that apply
produces one run rather than one per cycle while it is still writing. The cycle
is 60 seconds, which is therefore both the longest a change waits and the
shortest gap between two consecutive auto-configures.

**Enabling it does not configure anything.** The first cycle after you turn it on
records the inventory as it stands and queues nothing; a configure follows the
first change *after* that. So switching the flag on for a fleet that already has
hosts is safe — it is not a licence for an immediate estate-wide run.

**It runs the declared defaults, like every other automatic route** — the
workspace's `default-playbook`. The *limit*, though, is narrowed: a configure
the platform produced for you targets only the hosts whose resolved
configuration actually moved, unless the Ansible code changed since the last
one. `default-limit` stays the outer bound, so this can only ever reach less of
it. Set `configure-all-hosts` to sweep the whole inventory regardless — see
[`default-limit` is the blast radius](#default-limit-is-the-blast-radius-and-empty-means-everything).

A **locked** workspace is skipped, and a configure is never
queued behind one that is already on its way — the change is simply picked up by
a later cycle rather than dropped.

### With `configure-after-apply` on the same workspace, one apply configures twice

If a workspace has **both** triggers and an apply writes inventory rows — a
`for_each` over `terrapod_inventory_host`, say — it gets two configures: the one
chained to that apply, and another when the next cycle notices the inventory
moved.

**The second run is now redundant rather than load-bearing.** It used not to be:
a composite resolved its inventory when the run was created, before its own
plan, so the configure chained to an apply could not see the hosts that apply
had just created, and the cycle's run was what actually configured them. A
composite now re-resolves at the hand-over from its apply to its configure, so
the chained configure targets its own apply's hosts and the second run repeats
work rather than completing it.

Suppressing it needs this trigger to know *what* changed rather than merely
that something did, which its signal — a count and a timestamp per table —
cannot say. So a workspace with both triggers still configures twice for one
apply. The narrowing does limit the second run to the hosts that moved, and
ansible is idempotent either way, so the cost is time rather than correctness;
picking one trigger avoids it.

## `default-limit` is the blast radius, and empty means everything

Ansible's `--limit` is what narrows a configure, the way `-target` narrows a
plan. A triggered configure has no invocation to carry one, so it uses the
workspace's `default-limit` — and **an empty `default-limit` means every host
in the inventory**.

That is deliberate rather than an oversight: at scale the hazard is hosts left
*unconfigured* because somebody has to remember to run a playbook, not hosts
getting configured. So the default posture is **visibility** and
**reversibility**, with prevention available where you want it
([`hard-limit`](#hard-limit-is-a-ceiling-no-run-can-widen-past), below) rather
than imposed on every workspace:

- **See what it would target before it runs.** `GET
  /workspaces/{id}/inventory/resolved?limit=<pattern>` is ansible's own
  expansion of the pattern, nesting and `~regex` included — not Terrapod's
  guess at it. The Inventory tab's Resolved view is the same answer.
- **Stop one in flight.** A configure can be cancelled from `configuring` like
  an apply from `applying`: the Job is deleted and the run's terminal status
  comes from what the Job actually did, because a playbook that was part-way
  through a fleet has already changed the hosts it reached.

A workspace whose `default-limit` names a canary group **cannot be made to fire
wider by a git push**, because a push carries no run options. If you want an
estate-wide auto-configure, leave the limit empty on purpose.

But a `default-limit` is only a *default*: a run that supplies its own `--limit`
**replaces** it outright and can target any host in the resolved inventory. That
is right for a default and useless as a control, which is what `hard-limit` is
for.

## `hard-limit` is a ceiling no run can widen past

`hard-limit` is the second limit on a workspace, and the difference from
`default-limit` is the only thing worth remembering about it:

| | a run supplies no limit | a run supplies its own |
|---|---|---|
| `default-limit` | the default applies | the default is **replaced** |
| `hard-limit` | the ceiling applies | the ceiling is **intersected** with it |

So a run may narrow within the ceiling and no run may widen past it. Empty means
no ceiling, which is why adding the column changed nothing for an existing
workspace.

```hcl
resource "terrapod_workspace" "fleet" {
  name              = "fleet"
  configure_enabled = true
  config_directory  = "ansible"
  default_playbook  = "site.yml"

  default_limit = "canary"   # where a configure goes when nobody says
  hard_limit    = "!prod"    # where a configure can NEVER go
}
```

It bounds **every** path uniformly — a manual run, a push-triggered configure, a
derived one, a composite after an apply — and it bounds what the API *shows* as
well as what a run *does*: the resolved read, the `?limit=` preview, the stored
run artifact and the Inventory tab all come back already intersected with it. A
ceiling that held for runs and not for reads would be worse than none, because
the view would show hosts the workspace can never touch.

### It names at most one group or host pattern

This is the ceiling's one constraint, and it is ansible's rather than ours.

A `--limit` pattern resolves as *(union of the bare terms) ∩ (every `&` term) −
(union of the `!` terms)* — a partition by operator, so term order does not
matter. That is what makes the ceiling exact: appending it as an `&` term bounds
a run limit of **any** shape, including one that already unions, excludes,
intersects or wildcards.

What it cannot express is "either of these". `&` means AND: a ceiling of
`canary:prod` written as `:&canary:&prod` resolves to *no hosts*, and written as
`:&canary:prod` turns `prod` into an include — so a run asking for a host in
`prod` would configure a host in `canary` that it never named. Rather than ship
either, Terrapod refuses the ceiling at the write with a 422 naming both terms.

These are all accepted, and the list is wider than the obvious case:

| ceiling | means |
|---|---|
| `canary` | one group. The common case |
| `web*`, `~web\..*` | a wildcard or a regex — still one term |
| `!prod` | **no run may touch production.** No bare term at all, which ansible reads as "every host, minus prod" |
| `all:!prod` | the same thing written out |
| `canary:!h1` | a group with a hole in it |

For a ceiling over two groups, make a parent group of them in your own inventory
and name that — which is ansible's own answer to the same question.

### It is a ceiling, not a validator

Nothing checks the ceiling against the inventory, for the same reason nothing
checks `default-limit` against it. An intersection that matches nothing is a
legitimate answer meaning "no hosts", so a run whose own limit falls entirely
outside the ceiling behaves exactly as [a limit that matches
nothing](#a-default-limit-that-matches-nothing) does: the preview returns
`host-count: 0`, and the run errors from ansible itself naming the pattern.

### Where to set it

The same four places as every other workspace setting, so a fleet does not have
to be edited one workspace at a time: the workspace itself, a bulk update, an
autodiscovery rule (which stamps it on every workspace the rule materialises),
and a service-catalog item (where it matters most — the provisioner picks an item
and never sees the settings it carries).

### A `default-limit` that matches nothing

Nothing checks the limit against the inventory, and that is not an oversight
either: `--limit` is ansible's own pattern syntax — `:`, `!`, `&`, `~` and
wildcards are all meaningful in it — so a format rule imposed here would refuse
patterns ansible accepts, and a *membership* check would have to reimplement the
expansion ansible is doing. The value is stored byte for byte, and the group it
names is resolved at run time by ansible.

So the state in the heading is reachable, and it is the ordinary state when you
set `default-limit` while writing the workspace and declare the inventory
afterwards. What you see depends on which of the two you ask:

| You ask | What happens |
|---|---|
| the resolved read, [`?limit=<pattern>`](ansible-inventory.md#the---limit-preview) | **zero hosts, and no error.** `ansible-inventory` exits 0 with an empty host set and a `Could not match supplied host pattern` warning on stderr, which Terrapod reads only on a non-zero exit — so the warning is not surfaced. `host-count: 0` is the signal, and it is the whole reason to look before running |
| a configure run | **the run errors**, from ansible itself: `ERROR! Specified inventory, host pattern and/or --limit leaves us with no hosts to target.` — exit 1, with the `Could not match supplied host pattern, ignoring: <your limit>` warning above it naming the pattern. Nothing is configured, and the log says why |

The exception is a workspace with **no hosts at all**. Ansible distinguishes
"your limit excluded everything" from "there was nothing to exclude": with an
empty inventory the limit is not treated as a mistake, the play reports
`skipping: no hosts matched`, and the run **succeeds** having done nothing. So a
brand-new configure-only workspace is green before its inventory exists, and goes
red the moment it has hosts the limit does not reach.

Both rows and the exception were measured on `ansible-core` **2.16.19 and
2.18.3**, which answer identically — same text, same exit codes. If you are
scripting against this, match the `Could not match supplied host pattern`
warning rather than the error: it names your own pattern, so it tells you *which*
limit missed.

**A configure the platform derived cannot land here**, which is why this is about
`default-limit` rather than about limits in general — a derived limit is computed
from a resolution Terrapod already performed, so it can only ever name hosts that
resolution contained. See the next section.

## A configure the platform derived targets only the hosts that changed

A configure **you** queue runs against the limit you gave it, or the workspace's
`default-limit`. A configure **the platform derived** — one an inventory change
produced, or one chained onto an apply — is narrowed to the hosts whose resolved
configuration actually moved.

The condition is the thing that justifies breadth. New playbook or role code has
to reach every host; a changed *host* is no reason at all to touch the others.
So a derived configure narrows when the Ansible code under `config-directory` is
unchanged since the last successful configure, and goes wide when it moved.

**`default-limit` is still the outer bound.** The narrowed set is intersected
with it, so a workspace whose limit names a canary group can never be made to
reach beyond that group by this — only to reach less of it.

### What counts as changed, and why the diff is over the resolved inventory

The comparison is between the **resolved** inventory this run targets and the
one the last successful configure targeted — ansible's own output, not the rows
Terrapod stores. That matters because the resolved form has already attributed
every value to every host: a host variable, a group variable and a
`group_vars/all` variable all come out as "these hosts differ", with no group
DAG for Terrapod to walk and no second implementation of ansible's precedence.
A change under `all` therefore returns every host and the run is not narrowed at
all, which is correct and needs no special case.

A host counts as changed when its effective variables moved, when its group
membership moved, or when it is new. Group membership is included because moving
a host into a group that carries no variables is an ordinary way to bring it into
scope — what reaches it is `hosts: webservers`, not a variable.

### When it goes wide anyway

| reason | why |
|---|---|
| the resolution is *partial* | the workspace resolves dynamic inventory sources on the runner, so a diff cannot see every host — checked **before** the override below, because an operator reading the log needs to be told about the resolution they cannot trust rather than about their own setting |
| `configure-all-hosts` is set | the operator's override |
| there is no baseline | the first configure, or the last one failed — hosts may be unconfigured for reasons no diff can see |
| the Ansible code under `config-directory` changed | new code has to reach every host |
| the group *nesting* changed | a `children` edit changes what a pattern resolves to without necessarily changing any host's own membership |
| nothing changed | a `--limit` matching nothing exits 1, so a run with nothing to do runs the workspace's default rather than failing |

Every one of those falls back to the workspace's `default-limit`, so the failure
direction is always "configure more", never less.

### The override

`configure-all-hosts` on the workspace makes every derived configure sweep the
whole inventory. It is settable on the workspace, in bulk, and on an
autodiscovery rule, so a fleet can declare it once.

It **widens**, deliberately: a flag someone forgets leaves them configuring
more, not less.

## One mutating run at a time, per workspace

A workspace runs **one** mutating run at a time, and a configure counts. A
configure waits for an in-flight plan or apply on the same workspace, and an
apply waits for an in-flight configure. The second half matters more than it
sounds: a configure changes real hosts for as long as the playbook runs, so an
apply starting underneath one would be working on infrastructure a playbook is
part-way through reconfiguring — and against the inventory it is reading.

This is the same single-slot rule Terraform runs have always followed, extended
to cover configures rather than a second mechanism. Plan-only runs — a
speculative pull-request plan, a drift check, a CLI `plan` — never mutate
anything, so they are exempt and keep running concurrently.

**The cost is real and accepted: a configure can run for hours, so it blocks
applies for hours.** The release valve is cancellation — a configure can be
cancelled while queued or while running — and the escape hatch for genuine
concurrency is separate workspaces, exactly as it is for two Terraform
workspaces over one cloud account.

A configure held this way sits `queued` until the workspace frees up. It shows
no "blocked by" reason, and that is deliberate rather than missing: that field
names the **gate** that decided to hold a run — a run task, a policy set, a
security scan, an AI policy verdict — and waiting for your turn is a queue
position rather than a gate's decision. A queued plan behaves the same way.

### A locked workspace refuses a configure outright

Locking a workspace means nothing touches it, and a configure changes real hosts
— at least as consequential as the state write the lock already stops. So a
configure asked for on a locked workspace is **refused** (`409`) rather than
queued, and the refusal says the workspace is locked, because unlocking is the
way out.

A plan or apply is **not** refused this way: it queues behind the lock and runs
when the lock comes off, which is right for work you can simply wait out.

There is no force flag, deliberately. One would have to reach the API, the SDK,
the provider, the MCP server and the UI — and a force that exists gets used
routinely, which is how it stops being a deliberate act. Unlock the workspace,
configure it, lock it again.

## Policy sets apply to a configure, if you use them

If you have no policy sets, nothing in this section affects you and a configure
behaves exactly as it did before — the run asks the API what applies, is told
nothing does, and proceeds. It does not even download OPA.

If you do use them, a policy set scoped to the workspace is evaluated **before
the playbook runs**, and a `mandatory` set that denies stops the configure
having changed nothing. What a policy reads is the run's resolved inventory
rather than a plan — a configure has no plan — and that document is described
in [Policies](policies.md#the-configure-input).

Two differences from a plan/apply gate are worth knowing, because they follow
from a configure being a single operation rather than two:

* **There is no held run to release.** A denied plan waits so you can review and
  override it, then applies the plan it already computed. A denied configure has
  executed nothing, so there is nothing to resume: override the policy check and
  queue a new configure. That is cheap — the only work done was resolving the
  inventory.
* **A composite is gated at its configure half separately.** An apply followed
  by a configure is gated twice: the apply on its own Terraform plan, and the
  configure on the inventory that apply produced. The second gate necessarily
  happens after the apply has landed, because the hosts a configure acts on may
  not exist until it has.

## A destroy never configures

An apply that is tearing infrastructure down is never followed by a configure,
whatever `configure-after-apply` says: the hosts a configure would reach are
the ones the destroy has just removed.

## Why "after an apply" is a workspace setting and not a run option

Because the `terraform`/`tofu` CLI has no way to ask for one. An operator
running `tofu apply` against Terrapod as their backend gets the configure's log
**streamed on the same connection**, which only works while the configure
belongs to the run the CLI is attached to — so the workspace is the only place
that answer can live.

This is not apply-*derived* targeting. The host set still comes from the
inventory and the limit from `default-limit`; what the apply decides is only
*when*. And that ordering is forced by the data flow rather than chosen: an
apply may create the very inventory rows a configure reads, so a configure
before it would target a stale host set.

A composite run moves `pending → queued → planning → planned → confirmed →
applying → configuring → applied`. It does **not** go terminal between the two
halves — that is the whole mechanism, because a terminal run closes the log
stream the CLI is reading.

## Which pushes imply which operation

Three roots, two operations, and they are independent:

| A commit touching… | creates |
|---|---|
| `working-directory` (or a `trigger-prefixes` entry) | a plan/apply run |
| `config-directory` | a configure run, if `auto-configure-enabled` |
| both, in one push | both — the plan/apply first, and the configure queues behind it |
| neither | nothing |

`inventory-paths` needs no entry of its own: its entries are relative to
`config-directory` and may not escape it, so they are inside that scope
already.

Where `configure-after-apply` is on and the push implies a plan/apply, that run
*is* the configure — you get one composite run rather than two, because
otherwise the playbook would run twice for one commit, once before the apply had
written the inventory it reads.

A workspace that declares no plan/apply operation creates no plan run, and one
whose trigger you have not turned on does no work at all on a push: the decision
is made before the repository is fetched.

## Who may

A configure runs a playbook against real hosts — it can restart services,
rotate credentials and reboot machines — so it is **apply-equivalent**:

| Capability | May start a configure |
|---|---|
| `run:plan` (plan tier) | no |
| `run:apply` (write tier) | **yes** |

There is no separate `run:configure` axis. The control over what a given person
can configure is **which workspaces they hold write on** — and where different
people should be allowed to run different playbooks, those are different
workspaces with different label RBAC, exactly as two Terraform workspaces over
one repository already are. A **runner token** cannot start one at all.

A triggered configure has no human principal, and none is resolved: turning the
trigger on requires write on the workspace, and that write **is** the
authorisation — the same arrangement `auto-apply` has always had.

## Per-run overrides

A manual invocation may name a different playbook or a different limit for that
run only:

```sh
curl -X POST "$TERRAPOD/api/v1/runs" \
  -H 'Content-Type: application/vnd.api+json' \
  -d '{"data":{"attributes":{"is-configure":true,"playbook":"patch.yml","limit":"web"},
       "relationships":{"workspace":{"data":{"type":"workspaces","id":"ws-…"}}}}}'
```

Both are recorded on the run, so "what did this configure actually target" is
answerable afterwards even once the workspace's defaults have moved. Empty
means the workspace's default.

The plan/apply run options are **refused** on a standalone configure rather
than ignored — `target-addrs`, `replace-addrs`, `refresh-only`, `save-plan`,
`allow-empty-apply` and `is-destroy` all narrow or alter a plan, and a
configure has neither. `plan-only` is refused too: ansible's dry run is
`--check`, which is its own option, not this one.

## `playbooks` bounds what a run may name

A repository often holds dozens of playbooks — `release.yml`,
`drain-node.yml`, `upgrade-postgres-step01.yml`. Typing one from memory is
error-prone, and a mistyped name fails only once the run has started. Worse,
some playbooks must never run against some workspaces: a node drain or a
database upgrade on production.

`playbooks` on the workspace is the set a configure may choose from. It is the
same relationship `hard-limit` has to `--limit`: the playbook stays a run
option and keeps its default, and this bounds what it may name.

```sh
curl -X PATCH "$TERRAPOD/api/v1/workspaces/ws-…" \
  -H 'Content-Type: application/vnd.api+json' \
  -d '{"data":{"attributes":{
        "default-playbook":"release.yml",
        "playbooks":["release.yml","restart.yml","backup.yml"]}}}'
```

**An empty list is no restriction, not "none allowed".** `[]` is the default,
and it is what every workspace has until somebody narrows it — so turning this
on is opt-in and leaving it alone changes nothing. Reading an empty list the
other way round would stop every configure on a deployment the moment it
upgraded.

Each entry is a path relative to `config-directory`, the same root
`inventory-paths` resolves against. The list is stored byte for byte: nothing
is trimmed, sorted or de-duplicated, and a duplicate is refused with a 422
naming the entry.

**The default has to be one of them.** A bare Configure runs
`default-playbook`, so a default outside the list would leave the workspace
unable to press its own button — the pair is refused on write, with the
allowed values in the message. Setting both in one request is how you move a
workspace onto a new list.

With a list set, the UI turns the `playbook` run option from a text box into a
**select** over it, with `default-playbook` pre-selected. Pressing Configure
still runs immediately — there is no dialog and nothing to answer — and a bare
press runs the default exactly as it did before. With no list, the text box
stays.

A run naming anything outside the list is refused at creation:

```json
{"errors": [{"status": "422", "detail": "playbook 'ops/drain-node.yml' is not allowed on this workspace. Allowed: 'release.yml', 'restart.yml', 'backup.yml'"}]}
```

The *effective* playbook is what is judged — the run's own, falling back to the
workspace default — so a bare Configure is checked too, not only a run that
names a file.

**This is not a definition model.** There is nothing per playbook here: no
limit, no credentials, no variables of its own. It gives an existing run option
a set of valid values, the way the workspace already gives it a default.

**Where to set it.** Workspace create and update, bulk update, an autodiscovery
rule's template, and `terrapod_workspace`'s `playbooks` attribute. On an
autodiscovery rule it is stamped onto every workspace the rule materialises,
which is where a list is worth writing once; the rule itself carries no
cross-field check, because the workspaces it writes are checked when they are
written. On **bulk update** the check is over the merge with each matched
workspace's own default, so a list that is right for half a match set is
refused for the rest, naming the offenders.

The Terraform provider checks the pair at **plan time** rather than leaving it
to the API: a typo in either attribute fails before anything changes. See
[`playbooks`](terraform-provider.md#playbooks).

## What a configure reports: one row per host

Ansible's unit of outcome is the **host**, not the resource, so a configure's
result is a table rather than a single status. The run page grows a **Hosts** tab
whenever a run has host results — there is no setting to turn on, and a
Terraform, OpenTofu or Pulumi run has no hosts, so the tab simply is not there.

Each row carries the host's `ok` / `changed` / `failed` / `skipped` counts, a
derived status, and a drill-down to that host's failures. Two things about the
table are easy to misread, and both are deliberate.

### A host shown as "not reached" is not a host that passed

Ansible reports only the hosts it got to. Under `serial:` with
`any_errors_fatal:`, a failure in the first batch ends the play — and the hosts
in the later batches appear in no event and in no `PLAY RECAP` at all. Measured
on a four-host inventory failing in the first batch of one: the recap named
**one** host.

So the table is the union of what ansible reported and what the run's own
resolved inventory named. A host in the second set and not the first is shown as
**not reached**, with empty counters rather than zeros — zero is a measurement,
and this is the absence of one. Without that, a run that aborted after one host
of fifty would read as a clean one-host success.

## How long a configure may run, and how a stuck one is noticed

A configure is bounded by two settings, and they answer different questions.

**`runners.configureTimeoutMinutes`** (default 180) is the wall-clock ceiling on
the Job. It exists because every other bound in the run infrastructure was sized
for a `terraform plan`: a plan that has not finished in an hour is almost
certainly stuck, while a playbook across a few hundred hosts legitimately runs
for hours. It is sent **only** for a configure, so plan, apply, preview and up
keep the builder's own 60 minutes and nothing changes for a deployment that runs
no playbooks.

**`runners.maxTokenTTLSeconds`** (default 14400) has to clear the first of
these, and this is the pair most likely to be wrong in a deployment that has
tuned either. A runner token has to outlive the Job it belongs to: everything a
configure uploads — its log, its per-host events, the oversized-payload
sidecar, and the resource profile that also carries *why* it failed — is
uploaded at exit, so a token that expired mid-play turns all of them into
`401`s. The run is still marked errored correctly, by the listener, so nothing
about that loss is loud. The API warns at startup when
`configureTimeoutMinutes` exceeds what the cap permits; raise the cap, or lower
the ceiling.

**`configure_parallelism`** is the workspace's own setting for how many hosts a
configure touches at once -- it becomes ansible's `ANSIBLE_FORKS`, and it falls
back to the workspace's `parallelism` when no configure value is pinned. It is
separate from `parallelism` deliberately: that one is the engine's
`-parallelism` for terraform resource graph concurrency, and a fleet size has
nothing to do with a resource count. Tuning a slow configure starts here, and
**not** by raising `parallelism`, which would also retune every plan and apply.

**`runners.configureNoProgressSeconds`** (default 1800, `0` disables) is the one
that actually catches a stuck configure. A play wedged on a single unreachable
host would otherwise burn the whole ceiling before anything noticed, so the
reconciler errors a configure that has produced **no new output** for this long.

Two things about it are worth knowing, because both are counter-intuitive:

- **It measures new output, not activity.** Terrapod refreshes the live log every
  few seconds whether or not ansible produced anything, so "has something
  arrived" would always be true. The signal is that the output has *changed*.
- **It is deliberately generous, and cannot safely be tight.** Ansible prints
  nothing while a single task runs, so a legitimate `command` that takes forty
  minutes is indistinguishable from a wedge by this signal alone. Setting it
  near your longest single task will kill working runs. It bounds "nothing at
  all is happening" and nothing finer.

While a configure is running, `GET /api/v1/runs/{id}` carries
**`last-output-at`** — when its output last changed. That is the field that
answers "is this advancing?", and it is absent on anything that is not a live
configure. A configure silent for longer than the setting above is errored, so a
genuinely stuck one becomes a failed run naming the silence rather than a
timestamp drifting further into the past.

A configure that is **cancelled** — from the run page, or by a newer run — is
interrupted rather than killed: ansible is signalled once, stops at the task it
is on, and the run reports that it was interrupted rather than that the playbook
failed. Hosts it had not reached are reported as not reached, which is what
[Retrying only the hosts that are left](#retrying-only-the-hosts-that-are-left)
acts on.

Both settings are **deployment-wide, and deliberately not per workspace.** Nobody
can pick a sensible per-workspace number before real configures have run on their
own estate, and a workspace column would have to be carried through the API, the
SDK, the provider, the MCP tools and the UI to be worth having. The ceiling is
therefore sized for your longest legitimate playbook rather than tuned per
workspace; if you reach a point where one workspace genuinely needs its own
bound, that is worth asking for rather than working around.

### Retrying only the hosts that are left

A configure that fails partway has configured some hosts and not others, and the
run reports which. **Retry these hosts** on the Hosts tab queues a new configure
whose limit is exactly the ones that still need it. Over the API that is the
ordinary retry action with one field:

```bash
curl -X POST "$TERRAPOD/api/v1/runs/run-abc123/actions/retry" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"only-outstanding-hosts": true}'
```

It is a new configure run like any other — its own id, log, notifications and
audit trail — so nothing about reading it is special.

**The remainder is worked out by subtraction, not by collecting the failures**,
and that is the whole reason this is a feature rather than a one-line script.
Under `serial:` with `any_errors_fatal:` the hosts a play never reached appear
in no event and in no `PLAY RECAP`, so a retry built from "what failed" fixes
the failures, reports success, and leaves the rest unconfigured — which is worse
than failing, because it looks finished. What it subtracts from is the run's own
resolved inventory, pinned when the run was created, so a retry cannot widen to
hosts the original never targeted even if the inventory has moved since.

Three things follow, and each is deliberate:

- **A host whose failure the playbook tolerated is not retried.**
  `ignore_errors: true` is you saying that failure is acceptable, so re-running
  the play would be re-running something you already accepted — and under the
  automatic retry below it would re-run to the attempt cap on every single run,
  for ever. A rescued host is not retried either, because a `block`/`rescue`
  that recovered is a success and ansible counts it as one.
- **A run with nothing outstanding is refused, not quietly retried.** An empty
  limit means the workspace's own default, so falling through would re-run the
  whole inventory. Retry without the field if that is what you want.
- **The new run is always a standalone configure**, even when the one you are
  retrying was an apply-then-configure. That apply landed; the hosts are all
  that is left, and re-applying to reach them would be an infrastructure change
  you did not ask for.

A **cancelled** configure is a partial configure, so it retries this way too.

#### Letting the platform do it

`runners.configureRetries` is **0 by default, which disables it**. Set it above
zero and Terrapod re-runs a failed configure against its outstanding hosts by
itself, up to that many attempts, waiting `runners.configureRetryBackoffSeconds`
(45 by default) after each failure so a transient SSH or DNS problem has time to
clear.

```yaml
runners:
  configureRetries: 2                  # 0 disables; 2 = up to two automatic attempts
  configureRetryBackoffSeconds: 45
```

Off by default on purpose, and **deliberately unlike
`runners.lifecycleDestroyRetries`, which defaults to 2**. A destroy is
declarative and incremental, so re-running one is safe by construction. A
playbook is whatever you wrote, and it may not be idempotent — so the platform
will re-run it unattended only when you have said it may.

Two bounds worth knowing. A **cancelled** configure is never retried
automatically: somebody stopped it, and resuming it would override them. And a
retry you ask for by hand does not count against the cap, which exists to bound
what happens without you.

### A host's status is not a health check

A host that is genuinely down still reports `ok` for any task that does not need
the connection — a `debug`, or anything else that runs on the controller. So
reachability is a property of *the first task that touched the host*, not of the
host, and the table says so above it.

Where it matters, the **Unreachable** status is taken from ansible's unreachable
event rather than from the recap's counter, because the two disagree: with
`ignore_unreachable: true` the summary reads `unreachable=0 ignored=1` while the
host was in fact unreachable.

### Where the detail lives

Postgres holds the per-host summary and the **failed and unreachable events
only** — normally none — which is what makes "has this task ever failed, on any
host, in this workspace" a query. Everything else ansible reported is a JSONL
object in storage alongside the run's other artifacts, under
`run_artifacts_retention_days` like the plan log.

That split is sized rather than guessed. Measured on a four-host play with one
25-iteration loop: **107 events, 79 KB**, of which 75 were loop items, and a
single `gather_facts` result is **16.5 KB per host**. A row per event at that
rate is a known scaling constraint for any event-per-row design.

Nothing is discarded at capture. A single result above 64 KiB is moved to a
sidecar object and referenced by id, so the file a host filter has to read stays
small — on one probe that kept the main stream at 62 KB instead of 483 KB —
while the full output is still retrievable.

Both reads are available through the API, the Go SDK and the
`terrapod_run_host_results` MCP tool:

```sh
curl -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/v1/runs/run-.../host-results"
curl -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/v1/runs/run-.../host-events?host=web1"
```

Read on the workspace is what it takes — the same as the run's log.

### The run's error message is built from them

A failed configure's error message names the hosts rather than the exit code.
The rows above are what it is built from, so it reaches everything that renders
a run's error: the run page, a notification body, the runs list.

```
1 host failed: web1.example.com at "platform : Wait for the service to start"
  Failed to gather information about Pod(s) even after waiting for 3603 seconds

Runner exited with code 2
```

Four things about it are worth knowing:

- **The first failure on each host is the one named.** Ansible's own event order
  is preserved, and the failures after the first on a host are usually
  consequences of it.
- **At most three hosts, then `+N more`.** This lands in a notification body and
  a list tooltip; a playbook that failed on four hundred hosts must not produce
  a four-hundred-line error. The whole set is on the Hosts tab.
- **An `ignore_errors` failure is not counted.** The playbook carried on, so it
  did not fail the run — it is in the rows, and on the Hosts tab, but not here.
- **Unreachable hosts are summarised the same way**, which is what gives the
  older "one or more hosts were unreachable" message the hosts it never named.

Where there are no rows — nothing failed per-host, or the Job died before it
could upload them — the message falls back to what the runner itself reported
and then to the bare exit code.

## Reading the log: one host at a time, or all of them

Ansible interleaves its output by construction — one line for this host, one
for that — and at any real fleet size that is the difference between a log you
can read and one you scroll past. So the **Configure** tab offers two views
over the same log, and the switch works mid-run in both directions:

- the **combined stream**, which is ansible's own output exactly as it renders
  it, and is the default;
- **one host alone**, chosen from a picker listing every host the run
  **targeted** — not merely those that have produced output yet. Task headings
  and the `PLAY RECAP` stay visible, because they are what tells you which task
  a line belongs to.

A host that has produced nothing is the one you are most likely hunting, so it
is listed rather than hidden, and selecting it shows the task headings and the
recap rather than a blank pane. The log alone cannot name such a host — it has
no line to be found in — so the picker takes the targeted set from the run's
own per-host results, which are complete from the moment the run is created.
Each entry carries that host's status once ansible has reported one; until then
it carries none, because a status comes from the `PLAY RECAP` and so is not
known for any host until the phase ends.

**`not reached` is not a health check.** It means the run did not get to the
host — which happens under `serial:` with `any_errors_fatal:`, where only the
batch that ran is reported — and it is neither a pass nor a failure. A
genuinely dead host reports `ok` for any task that needs no connection, so a
status describes the tasks that touched the host, never the host itself.

Neither view is more delayed than the other, and neither is more delayed than
the combined log was before: the switch is a filter over text the page already
has, so selecting a host costs no request.

### Why the runner frames the log rather than the viewer parsing it

Ansible's combined output cannot be attributed after the fact. Measured over a
three-host play, only **12 of 41** non-blank lines carry `[host]` at all — six
of twenty-four under `strategy: free` — and the three classes that carry none
are the ones you read when something breaks:

- the `[ERROR]:` block, its `Origin:` path and the quoted YAML excerpt are
  printed **before** the `fatal: [host]` line that names the host;
- `[WARNING]` lines name the host in prose, in quotes, out of order;
- `...ignoring`, after an ignored failure, names no host.

So Terrapod sets its own ansible **stdout callback**, which is handed the host
structurally. All three of those land inside the block for the host they belong
to, as do the continuation lines of a multi-line result, which nothing reading
the text afterwards could attribute.

**This replaces a `stdout_callback` you have configured yourself.** Ansible
permits exactly one, and Terrapod takes it because the platform is responsible
for making the output readable in the UI and through the API. Your
`ansible.cfg` is not replaced — Terrapod never writes that file — and your
`callbacks_enabled` list is untouched, so every notification callback you run
still runs, with its output in the stream exactly as it wrote it.

### The format, if you are reading the log with something else

The stored log carries a header, and then one **block per task per host**:

```
#terrapod-host-log v2
[2026-11-11 10:28:27]  ~                 play     PLAY [configure]
[10:28:30 +2.9s]       web1.example.com  changed  platform : Deploy the app
[10:28:40 +10.0s]      web2.example.com  running  platform : Wait for the service
[10:31:42 +3m12s]      web1.example.com  ok       platform : Wait for the service
[10:31:42 +0.0s]       web2.example.com  FAILED   platform : Check the endpoint
                       [ERROR]: Task failed: Module failed: ...
                       {"msg": "connection refused", "rc": 7, "stderr": "..."}
                       ...ignoring
[2026-11-11 10:31:45]  ~                 recap    PLAY RECAP
                       web1.example.com : ok=2 changed=1 unreachable=0 failed=0
```

A **block header** is a bracketed time, then the host, the result and the task
(`role : task` when the task is in a role). Every line **indented** under it
belongs to that block, and so to that host — the module's `msg`, its `stdout`
and `stderr`, any `[ERROR]` block with its `Origin:`, and the `...ignoring`
after an ignored failure. The whole block is coloured by its result, using
ansible's own `COLOR_OK`, `COLOR_CHANGED`, `COLOR_ERROR`, `COLOR_UNREACHABLE`
and `COLOR_SKIP`.

**The columns line up, but nothing parses by them.** The grammar is a bracketed
time and then whitespace-separated fields, so a reader splits on whitespace and
a value wider than its column simply widens that line. The widths exist for
reading down a column: the time column fits both stamp forms (the dated one on
`play`, `start` and `included` lines, and the time-plus-duration on results and
`running` lines), and **the host column is sized per play to the longest name
the play can reach** — so an FQDN fleet lines up without a short-name run
paying for the width. It is bounded above, so one pathological name overflows
its own column rather than pushing the task off every line, and it is never
narrowed by a later play.

A loop reports **one block per item**, with the item in the block's label
(`platform : Install (item=nginx)`).

The duration is the callback's own measurement of this host on this task, so it
is right under `strategy: free` where several tasks are in flight at once. You
do not need `ansible.posix.profile_tasks` to get it — and if you run it anyway,
its lines are passed through untouched.

`~` marks a block belonging to no single host: the `PLAY` banner, the
`PLAY RECAP`, and the progress notices below. A host name containing
whitespace, `|`, `~` or `%` is percent-escaped in its field, so the host is
always one whitespace-delimited token — an ordinary name is untouched.

### Progress notices

A task says that it has begun, says so again while it is still going, and ends
in its result block — the same three signals terraform gives a resource with
`Creating... / Still creating... / Creation complete`:

```
[2026-11-13 10:28:30]  web1.example.com  start    platform : Wait for the service
[10:28:40 +10.0s]      web1.example.com  running  platform : Wait for the service
[10:28:52 +22.4s]      web1.example.com  ok       platform : Wait for the service
```

**One notice per host**, which is what makes the line say *which* host a run is
waiting on. That is the one question the notices exist to answer, and on a
fleet a count without names cannot: it tells you two hosts are slow and not
which two.

A notice only appears once a task has been running for
`terrapod_progress_seconds` **on that host**, so the volume is bounded by how
many hosts are genuinely slow rather than by the size of the inventory — and
that count is itself worth seeing.

If you would rather have the single line, set `terrapod_progress_mode` to
`aggregated` below. It emits one notice per task, host-less, counting the
hosts still on it:

```
[10:28:40 +10.0s]      ~                 running  platform : Wait for the service  (2 hosts)
```

The `start` notice carries no elapsed time and no host count either way. At the
moment a task starts nobody has finished, so a count there would only repeat
the size of the play, which the `PLAY` banner has already given you.

Two options tune it, and both are read from **your own `ansible.cfg`** — Terrapod
never replaces that file:

```ini
[defaults]
terrapod_progress_seconds = 30     ; 0 disables every notice, start included
terrapod_progress_mode = per_host  ; or aggregated
```

`terrapod_progress_seconds = 0` silences the whole set, the `start` notice as
well as the still-running ones — one switch, because a start line you could not
turn off would be a notice by another name. Otherwise it is both how long a task
may run before the first still-running notice and the interval it repeats at. One ticker serves every task, so it is
phase-anchored to its own start rather than to each task's: a notice appears
within one further interval of the threshold rather than exactly on it, and the
elapsed figure it carries is the true time either way.

The equivalent `ANSIBLE_TERRAPOD_PROGRESS_*` environment variables exist, but
the runner strips every inherited `ANSIBLE_*` before it starts ansible, so they
do not reach a configure — the `ansible.cfg` entries are the ones that work.

`running` and `start` are block statuses like any other, so a tool reading the
log can filter them out and see exactly what it saw before.

`TASK [...]` banners are not emitted. Their whole content is the task name,
which every block carries in its label — and the `start` notice is what
announces a task now, in this log's own vocabulary rather than ansible's.

### Everything ansible prints is a block

Nothing is left unformatted. Where ansible's own output puts something in a part
of the line this log reshapes, it is carried rather than dropped:

| ansible prints | here |
|---|---|
| `included: <file> for host-a, host-b` | one `included` block **per host**, so an include can be read in a per-host view like any other event |
| `RUNNING HANDLER [restart nginx]` | the label is prefixed `handler: `, on the `start` notice and on every result |
| `changed: [dev-2 -> localhost]` | the host column keeps `dev-2` and the label gains ` -> localhost` |
| `skipping: no hosts matched` | a host-less `skipped` block |
| `NOTIFIED HANDLER x for y` (`-vv`) | a `notified` block for that host |
| async progress (`poll:`) | a `polling` block for that host |
| ` [CHECK MODE]` on a play or task banner | the same suffix on the label, on the `start` notice and on every result |
| `DRY RUN` before the first play and after the recap | a host-less `dry-run` block at each end — see the note below on when ansible prints it |

**Delegation is on the label and not in the host column, deliberately.** That
column is the key the per-host view filters on and the escaping keeps it one
whitespace-delimited token, so two names in it would break both. The inventory
host stays there and the target the task actually ran on goes on the label —
which matters for anything using `delegate_to`: a cloud API call, a monitoring
silence, work on the runner itself.

**The check-mode marks follow your own `check_mode_markers`, which ansible
defaults to off.** Turn it on and every task running in check mode has its label
suffixed ` [CHECK MODE]`; leave it off and nothing is marked, exactly as with
ansible's own output.

**Terrapod never passes `--check`, so the `DRY RUN` bracket does not appear on a
configure run.** That is not a gap in this log — ansible gates those two banners
on the CLI flag rather than on the play, so `ansible-playbook` itself prints
neither for a play-level `check_mode: true`, and the block is rendered here only
to stay faithful to what ansible would print if it were invoked that way.
Terrapod has no `--check` dry run by design: check
mode is unreliable per module, is not a diff, and misleads on anything gated by
`when: changed`.

**What you can reach is the per-task suffix**, by writing `check_mode: true` on
a play or a task in your own playbook. The suffix is
decided per task rather than once for the run, so a task that forces
`check_mode: true` inside a play that is not a check run is marked, and one that
forces it off inside a run that is stays unmarked — which is the distinction
worth having, since that task really did change something.

A task that produces no output at all still appears, because the `start` notice
is emitted per task rather than per result. Setting `terrapod_progress_seconds`
to `0` silences the notices, and with them that trace.

**`format=plain` gives you the same blocks with the header and the colour
removed**, which is what the Go SDK's `Plain` option and the `terrapod_run_logs`
MCP tool send:

```sh
curl -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/v1/runs/run-.../configure"      # -> log-read-url
curl "<log-read-url>?format=plain"
```

The header is deliberately **not** the first line of the stored log: a
collection install writes its own output to the same artifact first. Anything
before the header is shown in every view.

A log headed `#terrapod-host-log v1` is from an older runner image, which
prefixed every line with its host (`web1 | ok: [web1]`) instead. It still
renders, and the per-host picker still works on it. A log with **no** header
predates both; it renders in full, and the picker is simply not offered.

## Variables a configure receives, and the ones only it receives

A configure resolves the workspace's variables exactly as a plan and an apply do,
through the same precedence chain. Two per-variable flags decide which phases see
a value, and a configure sits on an unusual side of each:

| Slot | plan | apply | configure |
|---|---|---|---|
| ordinary | yes | yes | yes |
| [`apply-only`](cloud-identity.md#apply-only-variables) | — | yes | **yes** |
| [`configure-only`](cloud-identity.md#configure-only-variables) | — | — | yes |

**An apply-only variable reaches a configure.** That is deliberate rather than an
accident of naming: a configure runs the repository's playbooks against real
hosts, so it is a write with apply-equivalent blast radius rather than a
speculative read of unreviewed pull-request code. A credential an apply needs is
usually one a configure needs too.

**A configure-only variable reaches nothing else.** It is for the fleet's own
credential — an SSH private key to the estate, a become password, a bastion
passphrase — which nothing in a plan or an apply has any business holding. Both
flags set on one row is refused with a `422`, because apply-only already reaches
a configure and so configure-only alone is what withholds a value from an apply
as well as from a plan.

A key may be held **once per slot**, so the same name can carry a different value
per phase. The [two Ansible credential
categories](ansible-credentials.md#apply-only-and-the-phase-a-credential-reaches)
are delivered to a configure regardless of either flag.

## Cloud credentials: a configure gets its own federated identity

A configure presents the workspace's own cloud identity rather than the agent
pool's, exactly as a plan and an apply do — see
[Per-workspace cloud identity](cloud-identity.md). Three things are specific to
a configure and all three are in
[Ansible configure](cloud-identity.md#ansible-configure):

* **The tokens are at `/tp/oidc`**, not the engine's `/var/run/terrapod/oidc`,
  because ansible runs in the execution environment and that is the directory
  both containers share. Read it from `TERRAPOD_OIDC_TOKEN_DIR` rather than
  hard-coding either path.
* **The claim is `phase: configure`**, so a trust policy conditioning on the
  phase has to name it. A role an apply may assume is not thereby assumable by
  a configure.
* **Every identity the workspace resolves is minted**, because a playbook has
  no provider graph to narrow by.

**The configuration that turns a token into credentials goes in your
playbook.** Terrapod writes the file and exports the directory; it sets no
cloud credential environment and has no per-collection handling. The worked
example on that page configures `amazon.aws`, `azure.azcollection`,
`google.cloud` and `community.hashi_vault` from one `environment:` block.

### Or give the configure phase its own ServiceAccount

Federation is not the only way, and it is not a prerequisite. A configure Job can
be run under a Kubernetes ServiceAccount of its own, annotated at its own cloud
role:

```yaml
runners:
  configureServiceAccount:   # OPTIONAL -- configure Jobs only
    create: true
    name: "terrapod-runner-configure"
    annotations:
      eks.amazonaws.com/role-arn: "arn:aws:iam::123456789012:role/terrapod-configure"
```

It is **off by default** (`create: false`, `name: ""`), and unset it renders
nothing at all — no account, and no key in the runner ConfigMap.

**Unset, a configure takes the `plan` phase's account, never the apply's.** A
configure is not a Terraform apply and holds no cloud-mutating role by nature, so
defaulting it to `runners.applyServiceAccount` would quietly hand every configure
the cloud write principal. The annotations are the whole point: an account
without them has no cloud identity at all, so creating one and forgetting to
annotate it breaks the configure rather than narrowing anything.

Note this is the **opposite direction from apply-only variables**, which *are*
delivered to a configure. Both are right for their own axis — an apply-only
variable is often the machine credential a configure needs, while a
ServiceAccount is a cloud principal a configure has no reason to hold. See
[Cloud Identity → Which phase gets which
account](cloud-identity.md#which-phase-gets-which-account).

## Host-key verification, and how to satisfy it

A configure reaches its hosts over SSH, so every one of them has to present a
host key ssh is willing to trust. **Verification is on, and always has been.**
Ansible's own `HOST_KEY_CHECKING` defaults to true, the configure phase
[forces nothing about it](runners.md#what-a-configure-actually-runs), and the
execution environment ships no `known_hosts`. Measured against the published
image, first contact with a host nobody has vouched for ends like this:

```
fatal: [web1.example.com]: UNREACHABLE! => {"changed": false,
  "msg": "Failed to connect to the host via ssh: Host key verification failed.",
  "unreachable": true}
```

`rc=4`, the host recorded as **unreachable**, and the run says so. Two things it
does *not* do are worth stating, because both are what an operator fears here:
it does not hang waiting for someone to type `yes` — a configure has no terminal
to be prompted at — and it does not quietly accept the key and carry on. The
default fails closed.

What was missing was any way to say "this host is fine". There are two, and the
first is the one to reach for.

### Approve the key: host keys on the inventory

> **Upgrade your runner images before you declare approved host keys.** An
> **older runner** under a newer listener has no host-key phase at all, so a
> workspace's approved keys are declared and enforced by **nothing** — and every
> run looks exactly like a verified one. Nothing can detect it: there is no error,
> no warning and no difference in the run record, because the phase that would
> have raised the anchor is simply not in that image. The other direction fails
> closed and is therefore safe: a newer runner under an older listener finds no
> shared directory and refuses with the anchor unraised rather than running
> unverified. See
> [version skew](versioning-and-support.md#component-version-skew).

A host in Terrapod's inventory carries the SSH host keys it is **approved** to
present. One entry per key, each naming the algorithm and the key itself, with an
optional marker:

| | |
|---|---|
| resource | `terrapod_inventory_host_keys` |
| routes | `GET`/`POST /api/v1/inventory-hosts/{host_id}/keys`, `GET`/`PATCH`/`DELETE /api/v1/inventory-host-keys/{key_id}` |
| the whole workspace at once | `GET /api/v1/workspaces/{workspace_id}/inventory/host-keys` |
| algorithms | `ssh-ed25519`, `ecdsa-sha2-nistp256`, `ecdsa-sha2-nistp384`, `ecdsa-sha2-nistp521`, `ssh-rsa`, `rsa-sha2-256`, `rsa-sha2-512` |
| markers | `cert-authority`, `revoked`, or none |

```hcl
resource "terrapod_inventory_host_keys" "web1" {
  host_id = terrapod_inventory_host.web1.id

  key {
    key_type   = "ssh-ed25519"
    public_key = "AAAAC3NzaC1lZDI1NTE5AAAA…"
  }

  key {
    key_type   = "ecdsa-sha2-nistp256"
    public_key = "AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY…"
  }
}
```

**Every type the host exposes, not one of them.** A host answering on ed25519,
ecdsa and rsa has three approved keys and all three belong here; picking one would
be choosing a trust anchor arbitrarily. Two keys of the *same* algorithm are
allowed too, which is what a rotation needs — the old key and the new one are both
approved while hosts are being re-keyed.

`revoked` is the marker to reach for when a key is withdrawn. It is kept rather
than deleted deliberately: a deleted key is merely unknown, where a revoked one is
refused by name, which is the difference between "I have not seen this host" and
"this host is presenting something it must not".

Terrapod renders these into a `known_hosts` file and points `ssh` at it. The
operator writes no inventory variable and no placeholder — the platform owns the
trust anchor, which is the whole reason this is a first-class part of the inventory
rather than a credential field.

**From the first approved key the file is the ALLOW-LIST for every host that
configure targets**, and `StrictHostKeyChecking=yes` is set. So a host whose
presented key is in the file connects, a host presenting anything else is refused
— which is the point — and **a host the workspace has not pinned is refused too,
not merely unverified.** Pin every host a configure reaches, or it cannot reach
them. The run log names the unpinned hosts for exactly this reason.

**The file is keyed on the address `ssh` is given**, which is `ansible_host` when
the host sets one, plus its inventory name and the `[host]:port` form when
`ansible_port` is not 22. One gap is worth knowing: a port set where Terrapod
cannot see it — `remote_port` in your own `ansible.cfg`, or a `-o Port=` inside
your own ssh arguments — makes `ssh` look up `[host]:port` against a line carrying
only `host`, and the host is refused. Set the port as `ansible_port` and it is
handled.

**Your inventory must not also state a host-key policy.** Once there are approved
keys, a run whose inventory sets `ansible_ssh_args`, names `UserKnownHostsFile` or
`StrictHostKeyChecking` in `ansible_ssh_common_args`/`ansible_ssh_extra_args`, or
sets `ansible_host_key_checking: false`, is **refused** — naming the host and the
variable. The two statements contradict, and a setting that silently does nothing
is worse than one that refuses. That includes the workspace-level relaxation
below: if you have it off, turn it back on, because approved keys are what it was
a substitute for. Anything in those variables that is *not* about host keys — a
`ProxyCommand`, an `IdentityFile`, a `ServerAliveInterval` — keeps working and is
not what this refuses.

> **One limit, stated because it is the only place the anchor can be displaced
> without anything noticing.** A workspace that resolves dynamic inventory
> sources on the runner hands its repository's own inventory files to ansible
> inside the execution environment, so Terrapod never reads them — which makes a
> host that exists only in one of those files invisible here twice over. Its
> `ansible_host` cannot be pinned (so it is refused, which is the safe
> direction), and an `ansible_ssh_args` set in one of those files escapes the
> refusal above and replaces the anchor for that host (which is not). Terrapod
> cannot see those files before the run, so nothing closes this: if you declare
> approved keys for a workspace with dynamic sources, keep `ansible_ssh_args` out
> of the repository's inventory.

> **Ansible is deliberately not the model here.** It has no inventory-level notion
> of an approved host key: `host_key_checking` is a binary toggle, its
> `ansible_ssh_host_key_*` facts describe what a host *reported* rather than what
> anyone approves, and its `known_hosts` module runs *during* a play — after the
> connection it would have protected. What ansible does get right is deferring
> verification to OpenSSH, and so does Terrapod: the file is the interface, and
> OpenSSH does the refusing.

> **Retired:** the machine credential's `known_hosts` field did this job per
> *credential* before this model existed. It was one opaque blob that could not say
> which host a key belonged to, could not carry a marker, and required the operator
> to assemble the file and paste a placeholder into an inventory variable. A
> credential still carrying the field keeps working — the field is ignored on read
> rather than refused, so the credential's private key is unaffected — but writing
> it is refused, and the keys belong on the inventory host instead.

### Choose the posture: `ssh-host-key-policy` on the workspace

OpenSSH has three host-key behaviours and the workspace picks one. Ansible can
express two of them, which is why this is not a boolean.

| | |
|---|---|
| wire attribute | `ssh-host-key-policy` |
| provider / MCP / database spelling | `ssh_host_key_policy` |
| SDK field | `SSHHostKeyPolicy` |
| type | one of `strict`, `accept-new`, `off` |
| default | **`strict`** — verification on, which is the behaviour every existing workspace already had |

| value | what a configure does |
|---|---|
| `strict` | refuse an unknown host, and refuse a host whose key has changed |
| `accept-new` | trust a host on **first contact**, refuse it if its key later changes |
| `off` | verify nothing |

It is settable on workspace create, on workspace `PATCH`, through the bulk settings
update, and on an [autodiscovery rule](autodiscovery.md), which templates it onto
the workspaces it materialises like every other configure setting. A rule that says
nothing creates workspaces that verify strictly.

#### `accept-new` is the one ansible cannot express, and it exists for a reason

The `known_hosts` file Terrapod renders is an **allow-list**, and ssh's arguments
are per-process rather than per-host. So under `strict`, approving a key for one
host makes every **address** in that inventory you have not pinned unreachable —
correct, and a surprise if you were pinning one host at a time.

`accept-new` is the mixed-fleet answer: a host the file pins is verified strictly
against its approved keys, and a host nobody has pinned is reachable on first
contact. That is strictly stronger than `off`, which would also accept a **changed**
key on a host you had already seen.

> Note the unit. The cliff is per **address** — what `ansible_host` resolves to —
> not per inventory name, because that is what ssh asks about. Two inventory names
> pointing at one address share the pin.

#### The policy rides the run's own ssh arguments

It is delivered as part of the anchor described under [Approve the
key](#approve-the-key-host-keys-on-the-inventory), so nothing in the inventory can
override it. **That is a deliberate change.** The boolean this replaced was emitted
as an `ansible_ssh_common_args` variable on the `all` group *specifically* so that a
host variable could beat it — a host re-enabling verification over a
workspace-level relaxation was the only per-host exception available when the
choice was all-or-nothing.

`accept-new` is what makes that override unnecessary: the mixed case is now
expressible at the workspace instead of needing an escape from a blunt setting. And
a trust anchor a host variable can override is not an anchor, which is the same
reason the approved keys are delivered the way they are.

The one thing you lose is a per-host re-tightening over a relaxed workspace. If you
need that, the shape is a second workspace: the policy is per workspace because it
is per **run**, and a run has one set of ssh arguments.

#### What is still refused

A **run** whose inventory sets `ansible_ssh_args`, `ansible_ssh_common_args`,
`ansible_ssh_extra_args` or `ansible_host_key_checking` is refused when the
workspace has approved host keys — see [Approve the
key](#approve-the-key-host-keys-on-the-inventory). That is about ansible's own
inventory variables, not about this setting: the workspace policy and the approved
keys are two halves of one mechanism and never conflict with each other.

`off` points ssh at `/dev/null` as well as setting `StrictHostKeyChecking=no`,
which is not cosmetic: without it ssh writes each accepted key into a `known_hosts`
under the execution environment's home — a per-run volume, so it is discarded
anyway — and warns on every connection, putting a line in your log for something
you asked for.


## A play that targets the execution environment itself

`connection: local`, `hosts: localhost`, or anything driving a cloud API from the
controller — **these work with no host variable of their own.** If you are
reading this because an older release told you to set `ansible_remote_tmp`, you
no longer need to; a value you have set is still honoured and does no harm.

The mechanism is worth knowing, because the failure it used to cause pointed
nowhere near its cause. Ansible resolves `remote_tmp`'s leading `~` against the
**target user's passwd entry**, never `$HOME` — and for these plays the "target"
is the execution environment itself, where that is `/home/ansible` on a read-only
root filesystem. So every task failed as UNREACHABLE with a message about
permissions:

```
Failed to create temporary directory ... Failed command was:
( umask 77 && mkdir -p "` echo /home/ansible/.ansible/tmp `" ...
```

The Job now mounts a writable volume over the execution environment's `/home`,
so that path is creatable and ansible's own `mkdir -p` does the rest. It is
mounted over `/home` rather than over one image's particular home, so it holds
for any execution environment whose user came from `useradd`'s default — which
includes your own, if you supply one.

What Terrapod still does **not** do is set `ANSIBLE_REMOTE_TEMP` to a shared
volume path: that variable names a path on the *target*, and `/tp` does not exist
on a managed node, so a global value would break every SSH-targeted play to fix
the local case. That is why the fix is a volume rather than a variable.

> **This part of the Job is built by the listener**, so the writable home arrives
> when your listeners are upgraded, not when the API is. A newer runner launched
> by a listener from an older release renders the pod without it, and such a play
> fails as it did before — the host variable above is the stop-gap until the
> listeners move.

## Troubleshooting

| What you see | Why |
|---|---|
| `ModuleNotFoundError` at the first task, naming an SDK | the collection declares it in a `requirements.txt` and this execution environment has no pip, so the install was skipped — the run log carries the warning and names the files. See [a collection's own Python dependencies](package-cache.md#a-collections-own-python-dependencies) |
| 422 naming `configure-enabled` | the workspace declares no configure operation |
| 422 about a speculative configuration version | a configure cannot run an unmerged branch's playbook against real hosts |
| 403 naming `run:apply` | plan tier is not enough for a configure |
| A push to the playbook does nothing | `auto-configure-enabled` is off, or the changed file is outside `config-directory` |
| A configure ran against more hosts than expected | `default-limit` is empty, which means the whole inventory — check the Resolved view with the limit you intended |
| An apply did not configure | `configure-after-apply` is off on the workspace and the run did not ask for it, the run sent `configure-after-apply: false`, or the apply was a destroy |
| 422 about `configure-after-apply` | the run asked for a composite on a plan-only run or a destroy, or on a workspace that declares no configure operation — the message says which |
| A cloud module says it has no credentials | the playbook sets no cloud credential environment, or it points at the engine's `/var/run/terrapod/oidc` rather than a configure's `/tp/oidc` — read `TERRAPOD_OIDC_TOKEN_DIR` |
| A cloud rejects the token with a signature error | the value was read with surrounding whitespace — `| trim` the file for the forms that take the token rather than a path |
| `The specified OIDC token file does not exist` | Azure's `oidc_token_file_path` names a path that is not there, usually the engine's directory rather than a configure's |
| The cloud refuses an otherwise valid token | the trust policy conditions on `phase` and does not name `configure` |
| A long configure ends with a short log, no Hosts tab and a null `peak-memory-bytes`, and the log begins `[terrapod] The runner did not store this phase's log` | its runner token expired before the playbook finished, so every upload it made at exit answered `401`. Raise `runners.maxTokenTTLSeconds` above `runners.configureTimeoutMinutes`, or lower the ceiling — the API warns at startup when the pair is inconsistent |
| A catalog instance has a configure operation but nothing ever runs it | provisioning declares the operation and sets no trigger, and the catalog clamp withholds `run:apply` — see [Starting the configure](service-catalog.md#starting-the-configure) |
| 422 naming `ansible-directory` when you provision a catalog item | the module version does not ship that subdirectory, or the path names the module root — the message says which, and names what the module version's top level does hold |
