# Ansible inventory

> **This page documents the 2.0 line.** Ansible support ships in **2.0**, which
> is in pre-release; it is **not** in the stable 1.11.x line, so
> `configure_enabled` and everything on this page is refused by a 1.11.x API as
> an unknown attribute. If you installed the stable line, nothing here applies
> yet. See the [Status note in the README](../README.md#terrapod) for which line
> is which.

A Terrapod workspace carries **one inventory**, made of the structures ansible's
inventory actually has: hosts, groups, the memberships between them, the
nestings between groups, and variables on a host, on a group or inventory-wide.
Each is its own addressable resource, so each can be created, read and changed
on its own — from the API, from the Go SDK, from OpenTofu or Terraform, from the
MCP tools, or in the web UI.

Terrapod stores those structures and renders them. **Ansible performs the
merge**, the precedence, the group DAG, the derivation of `all` and `ungrouped`,
and the expansion of `--limit`. There is no second implementation of any of it.

![The Inventory tab of a workspace: hosts listed with their groups and variable counts, and the groups they belong to](images/workspace-inventory.png)
*A workspace's inventory in the web UI — hosts, the groups they belong to, and
the variables set at each level.*

> ## What this page is, and where a configure fits
>
> **This page is the inventory** — its structures, its two sources, what they
> resolve to, and the surfaces that make all of it observable. The thing that
> *consumes* it is a **configure operation**, which runs playbooks: a workspace
> declares it with `configure_enabled`, names a default playbook, and the runner
> fetches the run's resolved inventory and executes against it in an
> execution-environment container. See
> [ansible-configure.md](ansible-configure.md).
>
> This box used to say configure operations did not exist, which was true when
> the inventory landed ahead of the executor and stopped being true in the same
> release line. If anything else still reads that way, it is stale.
>
> The useful thing to know about the ordering is why it was that way round: an
> operator has to be able to answer "what would a configure target" before
> anything targets it, which is why **build an inventory and see what it
> resolves to** — including which hosts a `--limit` would select — is a surface
> in its own right rather than a debugging aid.
>
> A workspace that declares nothing and binds no repository carries no inventory
> rows at all, so a terraform/tofu-only deployment pays nothing for any of this
> — by data rather than by a feature flag.

---

## The eight structures

| Structure | Id prefix | What it is in ansible's terms |
|---|---|---|
| Host | `invhost-` | One `inventory_hostname` |
| Group | `invgroup-` | One group. `all` and `ungrouped` are **refused** as declared names |
| Host membership | `invhg-` | One `[groupname]` line. Many-to-many |
| Group nesting | `invgc-` | One `[groupname:children]` entry. Many-to-many |
| Host variable | `invhvar-` | One entry in that host's `host_vars` |
| Group variable | `invgvar-` | One entry in that group's `group_vars` |
| Inventory variable | `invvar-` | One entry in `group_vars/all` |
| Approved host key | `invhkey-` | **Nothing in ansible's terms** — one `known_hosts` line. See below |

**A host carries nothing but its name.** There is no `address` field:
`ansible_host` is a variable like any other, because that is what it is to
ansible, and a promoted field would be a second home for one value with a
precedence rule to explain.

**An inventory variable is parented on the workspace, not on a group.** `all`
cannot be a declared group — the rendered inventory document is rooted at
`all:`, so a group of that name would collide with the document's own structure
— and `group_vars/all` is nevertheless an ordinary thing to want. These rows
land at that root's `vars:`, which is the consequence of the refusal rather than
a way round it.

### The eighth structure has no ansible equivalent

Seven of the eight are ansible's own concepts under Terrapod's names. The eighth
is not: an **approved host key** is one `known_hosts` line — a host, an algorithm,
a key, and an optional `cert-authority` or `revoked` marker — and ansible has no
inventory-level notion of one.

That is a deliberate departure rather than a gap we are filling in ansible's
shape. What ansible offers is a binary `host_key_checking` toggle, a set of
`ansible_ssh_host_key_<family>_public` **facts** describing what a host *reported*
rather than what anyone approves, and a `known_hosts` module that runs *during* a
play — after the connection it would have protected. None of those is a place to
say "this host is trusted to present these keys".

Where ansible is right is in deferring verification to OpenSSH, and Terrapod does
the same: these rows render into a `known_hosts` file, and OpenSSH does the
refusing. Terrapod owns the model; it does not reimplement the crypto.

**Every type the host exposes, not one of them.** A host answering on ed25519,
ecdsa and rsa has three approved keys and all three belong here. Two keys of the
same algorithm are allowed as well, which is what a rotation needs — the old key
and the new one are both approved while hosts are being re-keyed.

A key's identity is `(host, algorithm, key)`, so the **marker is the only mutable
part**. Changing the algorithm or the key means a different key, which is a delete
and a declare; editing them in place would let someone rewrite what a host is
trusted to present while keeping the row's id, and that id is the audit trail.

See [Running a Configure](ansible-configure.md) for how a configure uses them.

### Why a variable is a row and not a map

Each variable is a row with **one writer**. That is the whole reason the shape is
eight structures rather than a host object carrying its groups in a list and its
variables in a map.

With rows, a second concern can contribute a variable to a host or a group it
does not own, and can add its own hosts to a shared group without owning the
group. With a map, every writer owns the whole map, so two concerns cannot both
contribute without one of them reverting the other on its next apply.

**Approved host keys are the one deliberate exception, and the reason is worth
stating.** `terrapod_inventory_host_keys` is an aggregate: one resource per host,
carrying every approved key as a repeated `key` block. So two such resources
naming one host *would* each remove the other's keys on every apply — exactly the
failure the rows shape exists to avoid.

That is the property here rather than the cost. The other seven structures hold
independent facts, where a partial contribution is meaningful. A trust set is not
that: what matters is that the declared keys are **the** approved keys, so a key
appearing out of band is drift the next apply removes. Under a contributory
shape an unapproved key could quietly become trusted and nothing would notice,
which is the thing the whole structure exists to prevent. The API keeps the rows
per key, so a second concern can still *read* them and the UI can mark one
revoked without rewriting the set. The same
argument makes a membership its own row: a Terraform resource needs something it
can address, and a membership that is only a list on one side cannot be one.

### One inventory per workspace

There is no named inventory object, and no collection of them. Disjoint
targeting is what groups and `--limit` are for, which is ansible's own answer, so
nothing has to choose between several.

The inventory's roots and defaults are **columns on the workspace**, not a
structure of their own.

| Column | What it names |
|---|---|
| `config_directory` | The Ansible config root — `ansible.cfg`, playbooks, `roles/`, `group_vars/`, `host_vars/` |
| `inventory_paths` | The inventory sources, in order, each a file or a directory, relative to the config root |
| `default_playbook` | The playbook a configure runs when the run names none |
| `default_limit` | The default `--limit`; empty is the whole inventory |

**`config_directory` is an ordinary path**, the same shape as
`working_directory` beside it: `""` means the configuration version's root, and
it carries no meaning beyond where the files are.

**Whether a workspace has a configure operation is its own boolean.** A
workspace declares which operations it has with `plan_apply_enabled` (default
`true`) and `configure_enabled` (default `false`); a workspace with neither is
refused. So a configure operation is opt-in, and every workspace that predates
those columns keeps exactly the behaviour it had.

That separation was not the original shape. `config_directory` shipped nullable,
with unset standing for "no configure operation" — one column answering both
where the configure operation runs and whether there is one. A path's natural
default is the root of the tree it is relative to, so the capability moved to the
boolean that is actually about capability. The practical consequence is worth
knowing if you are reading the resolver: the inventory surfaces gate on
`configure_enabled`, never on `config_directory` being non-empty, because `""` is
the ordinary way to say "at the root" — an emptiness test would hide the
inventory of exactly the workspaces that keep their Ansible at the top of the
repository.

---

## The two sources

| Source | What it holds | Where it comes from |
|---|---|---|
| **platform** | The rows above | Whatever writes them — OpenTofu or Terraform, the API, the UI, the MCP tools |
| **VCS** | Inventory files in the workspace's repository | The workspace's own VCS binding, under `config_directory` |

Either may be absent: the declared rows alone, a repository alone, both, or
neither — and neither is a defined empty result rather than an error.

**The declared rows always take part, and there is no switch for it.** An
operator moving a committed inventory in before declaring anything of their own
simply declares nothing: with no rows, the rendered platform document is `all:`
and nothing else, which resolves cleanly and contributes no hosts, no groups and
no variables. Being empty already says everything a switch could have said, so
the switch said nothing — which is why it is gone rather than defaulted.

### There is one VCS binding, and it is the workspace's

Terraform and Ansible in different repositories is not supported, so the
inventory has no binding of its own — it uses the workspace's `vcs_connection_id`,
`vcs_repo_url` and `vcs_branch`. What differs between the two concerns is the
**root**, not the repository: `working_directory` for Terraform,
`config_directory` for Ansible.

### The config root is fetched whole, and is the working directory

`config_directory` is both what gets fetched and the directory ansible runs in,
and that is not a detail. Measured against ansible-core 2.18.3,
`group_vars` and `host_vars` are found in exactly two places: **inside** the
inventory directory, or **at the working directory** — never merely *beside* the
inventory directory, which is where a conventional repository puts them.

So narrowing the fetch to the inventory directory and pointing `-i` at it gives
the right hosts, the right groups, exit 0 and **every variable missing** — with
nothing unparsed, so `any_unparsed_is_failed` has nothing to catch. It also
leaves `roles/` empty where roles are submodules, because only submodules inside
the fetched subtree are initialised, so the first `include_role` fails.

A monorepo still does not ship its whole tree. `config_directory` *is* the
narrowing; it is just the smallest subtree that is correct rather than the
smallest one that parses. Relative paths in the operator's own `ansible.cfg`
also resolve against the working directory rather than against the config file,
which is the second reason it has to be the config root.

### Inventory sources are an ordered list, and may be files

`inventory_paths` is a list because `inventory` in `ansible.cfg` is
`type: pathlist` and **the order is precedence** — a later source wins a
conflicting variable. Reading one entry would resolve a partial inventory and
silently change the operator's own merge.

Each entry may name a **file** as well as a directory, because ansible's own
documented layout puts `production` and `staging` side by side. Pointing at the
containing directory instead *merges* them, which for a staging workspace means
holding production hosts.

Left empty, it falls through to the `inventory` pathlist in the operator's own
`ansible.cfg` at resolution time — so the common case needs no configuration,
and Terrapod's `-i` cannot disagree with what ansible itself would do.

### A VCS source is a directory, read as one source

The binding names a **directory**, not a file, and ansible reads a directory as
one source in lexical filename order. So a single binding already carries
arbitrarily many inventory files, and the order within it is the operator's
business through filenames — the convention of numeric prefixes
(`00-common.yml`, `10-prod.yml`, …) works exactly as it does outside Terrapod.

**The binding is the workspace's own, and the root is what differs** — see
[There is one VCS binding, and it is the workspace's](#there-is-one-vcs-binding-and-it-is-the-workspaces)
above. Even in one repository the directory is not the same one: `terraform/`
against `ansible/`. That is what `config_directory` is for, and why it is its own
column rather than a reference to `working_directory` — one repository, two
roots. A workspace with no infrastructure of its own still uses that one binding;
what it lacks is any Terraform for `working_directory` to point at, which costs
it nothing, because both roots default to the configuration version's root and
neither has to be set.

### Leaving a file out is `ignore_patterns`, in your own `ansible.cfg`

Ansible reads a directory as one source and takes every file in it, so a file
sitting in an inventory directory that is not an inventory needs excluding. That
control is `ignore_patterns`, and it lives in your own `ansible.cfg`: versioned
beside the inventory it describes, and in force both for a configure run and for
a practitioner running `ansible-inventory` by hand against the same tree.

Terrapod writes no `ansible.cfg` and sets `ANSIBLE_CONFIG` nowhere, and it
forces no ignore setting through the environment, so a committed `ignore_patterns`
is honoured exactly as it is outside Terrapod:

```ini
[defaults]
inventory = hosts.d

[inventory]
ignore_patterns = .*_decommissioned\.yml
```

The setting is `ignore_patterns` under `[inventory]` (equivalently
`inventory_ignore_patterns` under `[defaults]`), and the environment variable is
`ANSIBLE_INVENTORY_IGNORE_REGEX`.

**The values are regular expressions, not globs — and that is the one thing that
will bite you.** The environment variable's name is the clue. Each entry is a
Python regex matched unanchored against the **filename**, so a pattern that
worked as a glob has to be rewritten: `*.bak` becomes `.*\.bak`, and
`*_decommissioned.yml` becomes `.*_decommissioned\.yml` as above. Because
matching is unanchored, a bare `\.bak` works too; what does not work is a
leading `*`.

**An invalid regex is not handled gracefully.** Ansible does not warn and carry
on — it exits non-zero with a `re.PatternError` traceback. A literal `*.bak` left
over from a glob fails with `re.PatternError: nothing to repeat`, and it fails
for the resolution as a whole rather than for the one file.

Before writing a pattern at all, check whether you need one.
`INVENTORY_IGNORE_EXTS` already skips a long list of extensions by default —
`.pyc`, `.pyo`, `.swp`, `.bak`, `~`, `.rpm`, `.md`, `.txt`, `.rst`, `.orig`,
`.ini`, `.cfg` and `.retry` — so a README, a note, a stray editor backup or a
`.cfg` in an inventory directory is not a source in the first place.

It is a separate setting (`ignore_extensions` under `[inventory]`), and
**overriding it replaces that list rather than adding to it**. That matters more
here than it does on a laptop: Terrapod resolves with
`ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED` on, so a file that stops being
skipped and cannot be parsed fails the resolution rather than attracting a
warning nobody reads. If you override the extension list, restate the entries
you still want skipped.

### Merge order is fixed: the declared rows win

Terrapod runs `ansible-inventory` with the repository first and the rendered
platform document second, so **a conflicting variable goes to the declared
row**. The committed inventory is the baseline; what the platform declares
overrides it — the same relationship a Terraform variable has to a default coded
in the configuration.

Everything about how that merge behaves is ansible's own: hosts union, group
memberships union, and the merge is per variable rather than per host, so a
non-conflicting variable from the repository survives alongside a declared one.
An operator's existing mental model of `-i` ordering transfers exactly, because
that is literally what this is.

**A variable is replaced, never merged into.** Measured: a host variable
*replaces* the value the same variable carries on a group, including on `all`.
That is ordinary ansible and it is usually invisible, because most connection
variables hold one thing — but it bites on the ones that hold an argument
*string*. A host overriding `ansible_ssh_common_args` has to restate the whole
string, options it did not want to change included, or those options are simply
gone for that host. It is also what makes a per-host exception to a
workspace-wide setting possible at all; see [Host-key verification, and how to
satisfy it](ansible-configure.md#host-key-verification-and-how-to-satisfy-it),
where the workspace's relaxation arrives as exactly such a variable on `all`.

---

## Which ansible resolves it

**The one in the API's image, and there is nothing to configure.** `ansible-core`
is pinned in the API image at build time and `ansible-inventory` runs from there.
It is not a Helm value and not a per-workspace value, because parsing a static
inventory file is one stable operation done once, server-side — and whatever
Terrapod resolves is what every consumer of that inventory sees, including the
run, which is handed a finalised document rather than resolving for itself.

**A workspace's `ansible-version` is a different thing**, and the distinction is
worth holding on to: it names an ansible-core **line**, and that line selects the
**execution environment** — the image a configure's playbooks actually run in.
That is where the line matters, because it decides which Python versions a
*managed host* can have (the 2.16 line is the newest that reaches a Python 2.7
target). Setting it changes what runs your playbooks; it has never changed how
this inventory is read.

## A read is live, and writes nothing

**Every source is static.** Dynamic inventory — an external, AWX-style source
that executes a script or a plugin to discover hosts — was considered and
declined; the reasoning is recorded on
[#1970](https://github.com/mattrobinsonsre/terrapod/issues/1970), closed as
not-planned. A repository file at a resolved commit is static too: it is a file,
not a program that runs.

So resolving an inventory is a function of the rows and the commit, and a read is
**live**: Terrapod resolves to answer the request. There is no
cached-versus-fresh distinction, no timestamp beside the result, no freshness
field and no refresh action — because there is no other resolution the answer
could be.

A Redis entry does back it, and it is deliberately invisible. The key is
content-addressed — an equality token over the rows, plus the resolved commit —
so a write **supersedes** the entry rather than needing to invalidate it. There
is nothing for an operator to tune and nothing to flush. Invalidating on write
would instead mean a call site in every one of the seven structures' writers that
feed resolution (approved host keys do not), and
missing one is a silent stale read.

**It fails closed.** A resolution that cannot be performed is refused, never
degraded into an empty or partial host list: a silently short target set is the
failure mode this whole surface exists to prevent, and unlike a policy gate there
is no later evaluation to catch it.

### Two behaviours of ansible's output worth knowing precisely

Both were measured against ansible-core 2.21.5, and neither is documented
upstream.

**A group's host list is DIRECT membership only.** Ansible does not flatten
nesting into it, so a parent group whose members all arrive through a child
reports no hosts of its own. The nesting is carried separately, in
`group-children`, rather than resolved into the lists — taking the transitive
closure would be Terrapod computing the group DAG, which is ansible's job.

**So do not read an empty host list on a parent as "this group targets
nothing".** The authoritative answer to "what would this target" is
`?limit=<group>`, which ansible expands **through** the nesting — measured,
limiting to a parent whose members are all inherited returns exactly those hosts.
That is why the limit is a parameter on the resolved read rather than something a
consumer assembles.

### The `--limit` preview

```
GET /api/v1/workspaces/{id}/inventory/resolved?limit=<pattern>
```

The pattern is passed straight to `ansible-inventory --limit`, so the expansion
is ansible's own: host names, group names, `all` and `*`, globs, comma- or
colon-separated terms, `!` exclusion, `&` intersection — and **`~regex` works**,
because ansible applies the expression and Terrapod never has to decide what it
would have matched.

This is the safety surface rather than a convenience. Auto-configure is
deliberately broad — at scale the hazard is hosts left unconfigured, not hosts
configured — so visibility is the control, and "what would this target" has to be
answerable before anything runs.

**A pattern that matches nothing comes back as zero hosts, not as an error.**
`ansible-inventory` exits 0 with an empty host set and a `Could not match supplied
host pattern` warning on stderr, and Terrapod reads stderr only on a non-zero
exit — so there is nothing to distinguish "this group is empty" from "this group
does not exist". `host-count: 0` is the answer to read. A *configure* handed the
same pattern does fail, loudly, which is the asymmetry worth knowing before you
set a workspace's `default-limit`: see [a `default-limit` that matches
nothing](ansible-configure.md#a-default-limit-that-matches-nothing).

---

## Inventory plugins are refused

An operator onboarding an existing inventory directory will meet this, so it is
worth knowing before the refusal arrives rather than after.

A file whose top level carries a `plugin:` key is an inventory **plugin
configuration**, not a static inventory. Terrapod refuses it, naming the file and
the plugin it asks for, and says what to do instead. Three layers close it, and
they do different jobs:

1. **The plugin is not installed.** `ansible-core` ships no collections, so a
   cloud inventory plugin does not exist in the environment at all. Decisive, and
   completely silent.
2. **`ANSIBLE_INVENTORY_ENABLED=yaml,ini` in the environment** — no `auto`,
   which is the generic dispatcher that reads a file's `plugin:` key and runs
   whatever it names, and no `script`, which would execute a source.
3. **An explicit pre-scan**, which is **legibility rather than enforcement**.
   Measured against ansible-core 2.18.3: its own `yaml` plugin recognises a
   plugin configuration and refuses it — *"Plugin configuration YAML file, not
   YAML inventory"* — and `any_unparsed_is_failed` promotes that to a failed
   resolution with nothing partial returned. So ansible already fails closed.
   This layer exists because ansible names the file and not what to do about it.

The same pass **strips the executable bit** from everything fetched, which is the
whole decision for a `script`-shaped source.

And `any_unparsed_is_failed = True` is set, which is the property that matters
most: a source that cannot be read **fails the resolution** rather than silently
contributing nothing. Without it an unreadable file is a warning, and the answer
is a target set quietly missing whatever it held.

### Resolving them on the runner instead

Two per-workspace switches, **both off by default**, move each kind of source to
the runner rather than permitting it here:

| setting | what it covers |
|---|---|
| `dynamic-inventory-enabled` | a plugin configuration — a file with a top-level `plugin:` key |
| `inventory-scripts-enabled` | an **executable** inventory source |

**The API never runs either, whatever these say.** The objection was always about
*where* the code runs: an inventory plugin is arbitrary code, and the API pod's
environment holds the database URL, the token signing key and the key-encryption
key. A runner Job holds none of those, has an identity scoped to one run, and
already executes the operator's own playbook — which is strictly more powerful
than the plugin it is being trusted with. So the switch moves the work to the one
place where running it changes nothing about what an attacker could already do.

Three things follow, and the first is the one to understand before turning either
on:

**The API's answer becomes partial, and says so per source.** A skipped source is
excluded from the tree the API hands ansible — "skip" has to mean *exclude*,
because with the file present the resolution fails whether or not the plugin is
enabled — so the hosts it would have contributed are absent from the resolved
view, from `GET …/resolved`, and from the run's artifact. Each one is listed
under `skipped-sources` with its path, its kind and why, and the document carries
`partial: true`. An unlabelled skip would be a short host set presented as a
complete one, which is the failure this whole surface exists to prevent.

**A configure stops being narrowed.** Narrowing works by diffing the resolved
inventory against the last successful configure, and a diff cannot see a host the
API could not resolve — so a partial resolution goes **wide**, targeting every
host in scope. Too few is the unsafe direction: a `--limit` built from the
visible half would leave every discovered host unconfigured while the run
reported success.

**The runner reads the repository itself.** The artifact then carries the
repository's own inventory sources — all of them, in your order, because `-i`
order is precedence order and within a directory you choose it by filename — and
the declared rows travel alongside to be applied **last**, so a Terraform-declared
variable still wins. The runner passes them to `ansible-playbook` as they are,
with `script` and `auto` enabled for that run only.

#### A committed inventory script already failed, before either switch existed

Worth knowing because it makes `inventory-scripts-enabled` an improvement rather
than a relaxation. Measured, with an executable script beside a static
`hosts.yml` in one inventory directory:

| exec bit | `ANSIBLE_INVENTORY_ENABLED` | result |
|---|---|---|
| on | `script,yaml,ini` | resolves, both the static and the script's hosts |
| on | `yaml,ini` | fails |
| off | `yaml,ini` | fails — **the API's path** |
| off | `script,yaml,ini` | fails |

So a repository carrying one could never resolve here at all; it failed with
ansible's own parse error rather than with a refusal naming the file. With the
switch off it is now named and refused; with it on, the runner resolves it.

#### What is still outstanding, when the API's half is short

A configure's "outstanding hosts" is the inventory minus what reported, and for a
dynamic workspace the artifact alone is a short denominator. So the callback
inside the execution environment reports the inventory **as ansible resolved it**,
and that is unioned with the artifact — unioned rather than preferred, because
either side can be the smaller one. Nothing here can report which hosts a *play*
targeted: under `serial:` ansible restricts the inventory to the current batch,
so a host that was in scope and never reached appears in no callback and in no
`PLAY RECAP`. The inventory's host set is what it can report, and that is the
number the remainder is subtracted from.

### Migrating a cloud inventory plugin

A plugin source becomes a declared one, and the platform source **is** the
dynamic inventory — except versioned in git, reviewed in a pull request, and
visible in a plan before it takes effect.

```hcl
# Was: an inventory plugin configuration asking the cloud for instances.
# Now: a data source asks, and each machine becomes rows.

data "aws_instances" "app" {
  instance_tags        = { Role = "app" }
  instance_state_names = ["running"]
}

data "aws_instance" "app" {
  for_each    = toset(data.aws_instances.app.ids)
  instance_id = each.key
}

resource "terrapod_inventory_group" "app" {
  name = "app"
}

resource "terrapod_inventory_host" "app" {
  for_each = data.aws_instance.app

  # The inventory hostname is unique per workspace, and a fleet selected by a
  # shared tag shares its `Name` tag -- so the tag cannot be the identity.
  name = each.value.private_dns
}

resource "terrapod_inventory_host_var" "app_address" {
  for_each = terrapod_inventory_host.app
  host_id  = each.value.id
  key      = "ansible_host"
  value    = data.aws_instance.app[each.key].private_ip
}

resource "terrapod_inventory_host_group" "app" {
  for_each = terrapod_inventory_host.app
  host_id  = each.value.id
  group_id = terrapod_inventory_group.app.id
}
```

**Neither resource names a workspace**, and that is not an omission. Inside a run
Terrapod exports `TERRAPOD_WORKSPACE` from the run's own workspace — in both the
plan and the apply phase, because the provider reads inventory in one and writes
it in the other — so `provider "terrapod" {}` with nothing in it is enough and
`workspace_id` defaults to the workspace the configuration belongs to. Set it
explicitly only to point a resource at a *different* workspace, or when applying
locally, where there is no run to export it. The provider's `workspace`
attribute does the same job for a whole configuration.

That workspace creates nothing, changes nothing, and adopts nothing into the
configuration's management. It is ansible targeting over an existing fleet of
long-lived machines, with no infrastructure change and no migration — which is
the case that would otherwise have to wait for the whole estate to be brought
under IaC first.

Two things about the host name, because the obvious choice does not work. The
inventory hostname is unique per workspace, so it has to be unique **per
instance**: a `Name` tag is shared across every member of a fleet selected by
that tag, and the second row would be refused with a 409. `private_dns` is
unique and is what you would connect to anyway; where the VPC has DNS hostnames
disabled it is empty, and `each.key` — the instance id — is the unique fallback.
Keep the `Name` tag as a host variable or a group if you want it in the
inventory; it is a label, not an identity.

And `for_each` is keyed on instance id, so replacing an instance is a
destroy-and-create of its host row rather than an update. That is the model
working — the machine really did go away — but it means an autoscaling group
produces inventory churn on every rotation, which is worth knowing before you
read a plan that way.

---

## Declaring hosts alongside the infrastructure

The other pattern, and the one to reach for when the workspace owns the machines
rather than merely reading them. The host is created and declared together, so
the ordering is **implicit**: the host variable references the instance, so the
engine builds the instance first and the apply is what writes the inventory.

```hcl
resource "aws_instance" "web" {
  for_each = var.web_nodes
  # ...
}

resource "terrapod_inventory_host" "web" {
  for_each = aws_instance.web
  name     = each.key
}

resource "terrapod_inventory_host_var" "web_address" {
  for_each = terrapod_inventory_host.web
  host_id  = each.value.id
  key      = "ansible_host"
  value    = aws_instance.web[each.key].private_ip
}
```

No `depends_on` is needed or wanted. The reference to `private_ip` is the
dependency, and it is the reason the inventory cannot be written before the host
it describes exists.

A module shaped like this — inventory-declaring Terraform at its root, a playbook
in a subdirectory — is what a **catalog item** can hand a consuming team with no
HCL to write at all. See [Provisioning an Ansible-first
workspace](service-catalog.md#provisioning-an-ansible-first-workspace).

---

## Nothing here is read-only

Every structure is an ordinary resource on every surface: readable and writable
through the API, go-terrapod, the OpenTofu/Terraform provider, the MCP tools and
the web UI alike. There is no platform-imposed read-only tier.

What ownership means is **OpenTofu's (or Terraform's) own semantics**, which are
the ones an operator already knows:

- a row that a configuration manages and someone edits by hand is **reverted by
  the next apply**, because the configuration is the desired state;
- a create that collides with a row that already exists gets a **409**, and the
  practitioner **imports** it — exactly as for every other resource the
  configuration manages.

So a hand edit is not forbidden, it is simply not durable against a configuration
that owns the row. A row nothing declares — a group an operator added in the UI, a
variable set through the API — is as permanent as any other.

That is also why the inventory is the one write a **catalog-managed** workspace
does not clamp away: curating a row is legitimate, and the revert is the engine's
own semantics rather than a platform refusal. See [The inventory stays
writable](service-catalog.md#the-inventory-stays-writable--and-a-hand-edit-does-not-survive-the-next-apply).

---

## Variables: encryption, masking, and typed values

**`sensitive` is a display flag and nothing more.** It decides what a reader
sees: a sensitive value reads back from the API as a fixed mask rather than its
own length or shape, because either would leak something about it.

**That is orthogonal to encryption at rest**, and worth stating in both
directions, because the two are easy to conflate. All three variable surfaces are
registered for Terrapod's [app-layer encryption](encryption-at-rest.md) — a host
variable is an ordinary place for an `ansible_become_password`, and a column
cannot be conditionally encrypted, so the column is covered rather than the flag
deciding it. Where a deployment has that encryption enabled, every value is
enveloped whatever its flag says, and a key rotation re-keys all three. Where it
is not enabled — which is the default — the column is plaintext in the database
and the protection is the datastore's own at-rest encryption, exactly as for a
workspace variable's value.

**`structured` says the stored text is a typed expression** rather than a plain
string — a list, a number, a nested object. That is the same question
`structured` answers on a workspace variable, and the same thing ansible's own
`group_vars` carries natively. It is parsed as YAML rather than JSON, because
YAML is a superset and the value is going straight back out as YAML: both
`[80, 443]` and a block sequence work, so an operator writing either gets what
they meant.

---

## Names: what is accepted, and why the rest is refused

### Group names

`all` and `ungrouped` are **derived by ansible**, not declared — `all` holds
every host and `ungrouped` holds the hosts in no other group — so a source
declaring either would be asking for a group whose membership it does not
control. `all` is the sharper case, because the rendered document is rooted at
`all:`.

Otherwise a group name must start with a letter or underscore and contain only
letters, digits and underscores. Ansible tolerates more and warns, but a name it
warns about cannot be used reliably in a `--limit` pattern or as a `group_vars`
filename, so it is refused at the write — where the message names the value —
rather than stored and regretted.

A nesting that would close a **cycle** is refused too. The one-step case is a
database constraint; a longer one is checked before the write, because a
constraint cannot walk a graph. Terrapod does not resolve the graph itself —
ansible does — so this is refused for the operator's sake rather than to protect
anything here from looping on it.

### Host names

`--limit` has its own operators and separators, and a host named with one is not
merely ugly — it is unusable, or worse:

| Character | What `--limit` does with it |
|---|---|
| `,` `:` | Separate patterns |
| `!` | Exclude |
| `&` | Intersect |
| `~` | Introduce a regular expression |
| whitespace | Splits terms |

So a host called `!web` can never be selected **and silently excludes `web` from
any pattern that names it**. All of the above are refused at the write, with a
message naming the offending character and the reason.

Everything else is fine, which includes the shapes an operator actually wants:
letters, digits, dots, hyphens and underscores. Name hosts the way you would in
an inventory file — `web-01`, `db.internal`, `app_eu_west_1a` — and nothing here
applies.

### Variable names

Deliberately laxer: a variable name only has to be a non-empty string with no
leading or trailing whitespace. Ansible stores a variable whose name is not an
identifier and only warns that it is unreachable as a bare `{{ name }}` — it is
still readable through `hostvars`, which some roles do on purpose. Refusing more
would block working configurations to prevent a warning. The whitespace rule is
there because such a name is almost certainly a mistake and is invisible in every
surface that displays it.

---

## `provider "terrapod" {}` needs nothing in it

Inside an agent-mode run, that empty block is the whole provider configuration.
The runner exports what the provider reads before the engine starts:

| Variable | What the runner sets it to |
|---|---|
| `TERRAPOD_HOSTNAME` | The **internal** API URL the Job already holds |
| `TERRAPOD_TOKEN` | **The run's own token.** Nothing new is minted |
| `TERRAPOD_WORKSPACE` | **The run's own workspace.** What lets a resource omit `workspace_id` |

The internal URL rather than the public one on purpose: the public hostname may
not resolve from inside the cluster at all, and a provider pointed at it could
end up dialling the runner pod's own loopback. `TERRAPOD_HOSTNAME` is named for a
hostname and accepts a full URL, so a complete URL passes through untouched.

`TERRAPOD_WORKSPACE` is the reason the resources above carry no `workspace_id`, and it
is not an inventory-specific arrangement — every resource that takes a workspace id
defaults from it, so the same empty provider block serves a variable or a run task.
The provider's `workspace` attribute defaults from it, and each resource defaults
its own `workspace_id` from that — so inside a run the workspace is never written
down, which is the point. Setting it explicitly still works and still wins: that
is how a configuration declares into a *different* workspace, which is a thing you
may legitimately want and nothing here prevents.

What makes the run's own token sufficient is a single implicit grant: **a runner
token may manage the inventory of its own run's workspace**, and nothing else. It
is the same shape as the implicit registry read a runner token already carries,
and for the same reason — an apply cannot work without it. Reads are unphased,
because a plan reads the inventory to diff it; **writes are bound to the apply
phase**.

### Two exceptions, both deliberate

**Local execution mode is untouched.** There is no runner token and nothing in
the runner runs, so the provider needs a host and a token configured exactly as it
does today. The implicit grant is a property of running *inside* a run.

**If you set either half of the credential pair yourself, Terrapod exports
neither half.** A workspace `env` variable named `TERRAPOD_HOSTNAME` or
`TERRAPOD_TOKEN` is a legitimate thing to have, so Terrapod stands aside and logs
that it has done so. Those two decisions are taken **together**, never separately:
supplying one while deferring to a workspace variable for the other is the
arrangement that would send the run's real credential to a host the variable chose.
So it is all-or-nothing by design, not by omission.

**`TERRAPOD_WORKSPACE` is not part of that rule**, and is filled in on its own
whenever you have not set it. It is neither half of a credential nor a secret — it
is a request parameter the server authorises independently, so a wrong value is
refused with a 403 rather than writing somewhere it should not. Tying it to the
pair would mean a workspace that set only `TERRAPOD_WORKSPACE` received no exports
at all.

---

## Permissions

Two capabilities in the workspace axis:

| Capability | Tier | Grants |
|---|---|---|
| `inventory:read` | **read** | Read every structure, the settings, and the resolved view including a `--limit` |
| `inventory:write` | **write** | Create, change and remove every structure, and bind or clear the VCS source |

Both are granted by the existing presets, so no role became more or less powerful
when they were introduced.

**`inventory:write` is in the write tier, not admin, and that is deliberate.**
The Terraform that declares a host runs under an apply, and `run:apply` is a
write-tier capability — so an API gate stricter than the path every row actually
arrives by would be incoherent. Building an inventory is ordinary workspace write
work, not an administrative act.

A runner token is handled separately, as above: scoped to its own run's
workspace, and enforced per request rather than as a capability floor, because a
capability resolver has no way to know which workspace a run belongs to.

---

## Limits

Defensive ceilings, all **per workspace**, all answering `422` with the limit
named in the message:

| Limit | Value |
|---|---|
| Hosts | 5000 |
| Groups | 1000 |
| Variables per host, and per group | 500 |
| Inventory variables (`group_vars/all`) | 500 |
| Host memberships | 20000 |
| Group nestings | 2000 |

They are generous on purpose: a few hundred hosts is an ordinary fleet and
`for_each` over them is the documented shape. They exist so that a runaway
`for_each` fails with a message rather than filling a table one API call at a
time.

Beyond the ceilings: a **duplicate** — a second host of the same name in a
workspace, a second variable with the same key on the same parent, a membership
that already exists — answers **409**, which is what makes a Terraform import the
next step. A **parent that is absent, or in another workspace**, answers **422**:
the foreign keys are composite, so a cross-workspace link is structurally
impossible rather than merely checked for.

Deleting a host takes its memberships and its variables with it, and deleting a
group takes its memberships, its nestings and its variables. That is the
database's own cascade rather than an enumeration in code.

---

## Endpoints

The canonical native prefix is `/api/v1`; `/api/terrapod/v1` is the deprecated
alias and serves all of these too. None of it is on the TFE-compatible prefix —
no `terraform`, `tofu` or `tfci` invocation consumes it.

```
GET  POST                 /api/v1/workspaces/{id}/inventory/hosts
GET  PATCH  DELETE        /api/v1/inventory-hosts/{id}
GET  POST                 /api/v1/inventory-hosts/{id}/vars
GET  PATCH  DELETE        /api/v1/inventory-host-vars/{id}
GET  POST                 /api/v1/inventory-hosts/{id}/groups
GET  POST                 /api/v1/workspaces/{id}/inventory/groups
GET  PATCH  DELETE        /api/v1/inventory-groups/{id}
GET  POST                 /api/v1/inventory-groups/{id}/vars
GET  PATCH  DELETE        /api/v1/inventory-group-vars/{id}
GET  POST                 /api/v1/inventory-groups/{id}/hosts
GET  POST                 /api/v1/inventory-groups/{id}/children
GET  POST                 /api/v1/inventory-groups/{id}/parents
GET  DELETE               /api/v1/inventory-host-groups/{id}
GET  DELETE               /api/v1/inventory-group-children/{id}
GET  POST                 /api/v1/workspaces/{id}/inventory/vars
GET  PATCH  DELETE        /api/v1/inventory-global-vars/{id}
GET                       /api/v1/workspaces/{id}/inventory/resolved
```

A membership and a nesting are **symmetric**, so both sides can create one — a
loop over a group's intended members wants the group route, a loop over a host's
groups wants the host route, and forcing either to invert its loop buys nothing.
The row, the constraint and the response are identical.

Both are created with a **relationship**, not an `*-id` attribute, because they
are links and the house style says a link is a relationship:

```json
POST /api/v1/inventory-groups/invgroup-.../hosts

{"data": {"relationships": {
  "host": {"data": {"id": "invhost-...", "type": "inventory-hosts"}}}}}
```

Request and response shapes for every route are in
[API Reference → Ansible Inventory](api-reference.md#ansible-inventory).

---

## Managing it as code

Eight resources and two data sources, in
[the Terrapod provider](terraform-provider.md). The roots and defaults are
attributes on `terrapod_workspace` itself:

| Resource | What it declares |
|---|---|
| `terrapod_inventory_host` | One host |
| `terrapod_inventory_group` | One group |
| `terrapod_inventory_host_group` | A host's membership of a group |
| `terrapod_inventory_group_child` | One group nested inside another |
| `terrapod_inventory_host_var` | One `host_vars` entry |
| `terrapod_inventory_group_var` | One `group_vars` entry |
| `terrapod_inventory_global_var` | One `group_vars/all` entry |
| `terrapod_inventory_host_keys` | The SSH host keys one host is approved to present — one resource per host, with a `key` block per key |

The data source **`terrapod_inventory_resolved`** is the merged view. It is a
data source rather than an attribute on a resource because a data source has no
round-trip requirement, so a derived value belongs there — the same reasoning
that keeps a workspace's effective cloud-identity audiences off its resource.

**`terrapod_ssh_host_keys`** is the second data source: the keys a set of hosts
actually present, read by connecting to each one. Feed it into
`terrapod_inventory_host_keys` through a `dynamic "key"` block — a direct
assignment cannot type-check, because the scan cannot supply a `marker`:

```hcl
resource "terrapod_inventory_host_keys" "web1" {
  host_id = terrapod_inventory_host.web1.id

  dynamic "key" {
    for_each = data.terrapod_ssh_host_keys.fleet.entries["web-01.example.com"]
    content {
      key_type   = key.value.key_type
      public_key = key.value.public_key
    }
  }
}
```

`terrapod_inventory_host_keys` owns a host's WHOLE trust set, so a key that
appears out of band is drift the next apply removes — which is the point, because
the alternative is a key nobody approved quietly becoming trusted. Declare one
per host. Declare every key the host offers rather than one per algorithm family:
a client picks by its own `HostKeyAlgorithms` preference, so a trust set holding
one key per family refuses the host whenever the two disagree. Two keys of one
algorithm are allowed, which is what makes a rotation safe — declare the incoming
key and mark the outgoing one `revoked`, so a replay of it is refused rather than
merely unknown.

---

## See also

- [Ansible on Terrapod](ansible.md#one-worked-example-from-nothing-to-a-configure-that-runs) — the worked example that declares these rows alongside the workspace settings and the credential they reference
- [API Reference → Ansible Inventory](api-reference.md#ansible-inventory) — request and response shapes
- [Terraform provider](terraform-provider.md) — managing Terrapod's own objects as code
- [RBAC capabilities](rbac-capabilities.md) — the full gate → capability table
- [VCS integration](vcs-integration.md) — the connections a VCS source is bound through
- [Encryption at rest](encryption-at-rest.md) — what the variable columns are covered by
- [Language package proxies](package-cache.md#a-collections-own-python-dependencies) — how a collection's own Python dependencies reach a sealed deployment, which is what a dynamic inventory plugin needs
- [Runners](runners.md) — the Job a configure will run in
- [Service Catalog](service-catalog.md#provisioning-an-ansible-first-workspace) — provisioning a workspace whose inventory a blessed module declares
- Original feature requests:
  <https://github.com/mattrobinsonsre/terrapod/issues/1967> (the inventory),
  <https://github.com/mattrobinsonsre/terrapod/issues/1968> (declaring it as code)
  and <https://github.com/mattrobinsonsre/terrapod/issues/1969> (editing it in the UI)
