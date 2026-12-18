# Terraform / OpenTofu provider (`terraform-provider-terrapod`)

Terrapod ships a **first-class Terraform / OpenTofu provider** —
`terraform-provider-terrapod` — for managing **Terrapod itself as code**. It is
one of the project's four consumer-side Go tools (alongside
[`go-terrapod`](../go-terrapod), [`terrapod-migrate`](migration.md), and
[`terrapod-publish`](registry-publishing.md)), lives in
[`provider/`](../provider), and is built on the Terraform Plugin Framework.

> This is the provider you use to **declare Terrapod's own objects** (workspaces,
> variables, roles, VCS connections, …) in HCL and `terraform apply` them. It is
> **not** the same thing as the [private provider *registry*](registry.md) (which
> distributes *other* providers) or the provider *cache* (a pull-through mirror)
> — "provider" is an overloaded word; this page is specifically about the
> Terrapod Terraform provider.

## What it manages

The provider covers the Terrapod-native management surface — everything you would
otherwise click through in the web UI or call over the API, expressed as HCL:

**Resources** (`terrapod_*`):

| Area | Resources |
|---|---|
| Workspaces | `terrapod_workspace`, `terrapod_autodiscovery_rule`, `terrapod_remote_state_consumer`, `terrapod_module_workspace_link` |
| Variables | `terrapod_variable`, `terrapod_variable_set`, `terrapod_variable_set_variable`, `terrapod_variable_set_workspace` |
| RBAC & identity | `terrapod_role`, `terrapod_role_assignment`, `terrapod_user` |
| Inbound OIDC federation | `terrapod_oidc_grant` — what a workload identity assumes to exchange its own provider's OIDC token for a short-lived Terrapod one, the roles that token then carries, and how long it lasts (`token_ttl_seconds` for the default, `token_max_ttl_seconds` for this grant's own ceiling; omit either to inherit, and a grant can only ever shorten what the deployment allows). The issuer LIST stays Helm configuration, deliberately: adding an issuer is adding a root of trust, where a grant under an already-trusted issuer is ordinary RBAC-governed data |
| VCS | `terrapod_vcs_connection` |
| Agent pools | `terrapod_agent_pool`, `terrapod_agent_pool_token` |
| Governance | `terrapod_policy_set`, `terrapod_policy`, `terrapod_run_task`, `terrapod_run_trigger`, `terrapod_notification_configuration`, `terrapod_execution_hook`, `terrapod_execution_hook_workspace` |
| Registry | `terrapod_registry_module`, `terrapod_module_autodiscovery_rule`, `terrapod_registry_provider`, `terrapod_gpg_key` |
| Service catalog | `terrapod_catalog_item`, `terrapod_catalog_instance`, `terrapod_provider_template` |
| [Ansible inventory](ansible-inventory.md) | `terrapod_inventory_host`, `terrapod_inventory_group`, `terrapod_inventory_host_group`, `terrapod_inventory_group_child`, `terrapod_inventory_host_var`, `terrapod_inventory_group_var`, `terrapod_inventory_global_var`, `terrapod_inventory_host_keys` (the inventory's roots and defaults are attributes on `terrapod_workspace` itself) |

**Data sources** (`terrapod_*`): `terrapod_workspace`, `terrapod_workspaces`
(each entry reports its `engine`, and an optional `engine` argument returns only
that engine's workspaces — narrow with it before feeding the list to anything
that assumes one engine),
`terrapod_workspace_cost`, `terrapod_architecture_critique`,
`terrapod_agent_pool`, `terrapod_role`, `terrapod_user`,
`terrapod_vcs_connection`, `terrapod_catalog_instances`
(each entry, and the `terrapod_catalog_instance` resource, exposes computed
`update_block_version` / `update_block_reason` when a floating self-contained
publish cannot safely queue a run; the resource also takes
`execution_backend` and `engine_version`, which a catalog item constrained to
one engine may require, because its range is validated against the
deployment's defaults as well as against a value you name — note the server
resolves a partial version to an exact offered binary, so the resource keeps
what you configured and reports the resolved one only when you configure
nothing, which means drift of a configured version is not detected. Its
`input_values` is likewise the set YOU manage: the server also materialises the
module's own variable defaults, so a refresh overlays new values onto the keys
your configuration holds and does not adopt the ones it does not -- without
that, every module with a defaulted variable would show a permanent in-place
update unless you restated each default. The matching cost is that an input
added out of band is not detected, the same way a removed one is not),
`terrapod_catalog_item_interface` (the inputs and outputs of the module version
a catalog item resolves to, with a computed `interface_error` that is non-null
when the module could not be parsed), `terrapod_module_autodiscovery_rule_repositories`
(the repositories a module autodiscovery rule looks at, each with its status,
origin and candidates; kept out of the rule resource so polls never change its
state), `terrapod_oidc_audience_defaults` (the deployment-wide cloud-identity
audience catalogue a workspace's `oidc_audiences` merges over — what a workspace
would INHERIT if it overrode nothing), `terrapod_oidc_issuer` and
`terrapod_oidc_issuers` (one declared OIDC issuer by name, and the whole set —
what a `terrapod_oidc_grant`'s `issuer` may name. Declaring one is adding a root
of trust and so is Helm configuration rather than a resource, which leaves the
grant referring to something no configuration in the same workspace can produce.
The singular is the ASSERTION: a name that is not declared fails the plan, so a
grant taking its `issuer` from it cannot be applied against a deployment that
does not trust it. Both carry each issuer's `audience`, the value a pipeline must
present and which otherwise lives only in the chart), `terrapod_inventory_resolved` (what a
workspace's [ansible inventory](ansible-inventory.md) resolves to — every host
with its merged variables, each group's **direct** membership, and the nesting
carried separately, with an optional `limit` that ansible itself expands through
that nesting; a data source rather than an attribute on a resource for the same
reason as `oidc_audiences` below, since a data source has no round-trip
requirement and a derived value belongs there), `terrapod_ssh_host_keys` (the
SSH host keys a set of hosts present, read by connecting to each one — the
provider's only data source that talks to something other than the Terrapod
API; see below), and
`terrapod_ansible_execution_environments` (which Ansible
[execution environments](runners.md#choosing-an-execution-environment) this
deployment can run — the built-in image per ansible-core line and any the
operator has added under a label, each with the image reference it resolves to).
Read `listing` before gating on `lines`: `unknown` means the set could not be
determined and the server will accept **any** line, so a configuration that
blocks on an empty list would refuse applies the server would have allowed.

`terrapod_storage_locations` is the discovery path for `storage_location` on a
workspace or an autodiscovery rule (#2547). The set is deployment
configuration — `api.config.storage.locations` in the chart — and the server
refuses a name it has not been configured with, so without this a configuration
has no way to learn the valid values. It returns `locations` (each with a `name`
and a `backend` of `s3`, `azure` or `gcs`) and `names` for a `contains()` check.

**An empty list is the ordinary answer**, not a failure: it means the deployment
has exactly one object store, which is the default configuration, and the right
thing then is to leave `storage_location` unset. The lists are empty rather than
null precisely so a `contains()` against them answers `false` instead of
erroring. The deployment's own store is the *absence* of a named location, so
`default` is reserved, refused as a value, and never listed.

**`terrapod_workspace.oidc_audiences` holds what you set, not the effective
map**, and that pairing is deliberate. The API returns the merged result, so the
resource reconciles only the keys your configuration declares and ignores the
rest — exactly as `aws_instance.tags` round-trips what you wrote while the
provider's `default_tags` are merged in beneath it. Without that, a plan would
disagree with its own apply the moment the deployment catalogue contained a key
the workspace did not override. Read the effective map off the
`terrapod_workspace` **data source**, which has no round-trip requirement and so
carries it, and the catalogue off `terrapod_oidc_audience_defaults`.

The one case neither can distinguish is an override whose value happens to equal
the catalogue's: it reads as inherited. Nothing changes if you drop it, because
it falls back to the identical default — the same fidelity loss `tags` and
`default_tags` have lived with for years.

A `terrapod_module_autodiscovery_rule`'s `repo_url` may name one repository,
an org or group, or a repository-name pattern such as
`https://github.com/myorg/terraform-*`; the server classifies it on apply and
reports the result in the computed `target_kind`. A glob outside the last path
segment is refused at plan time. `last_error` and `last_enumerated_at` are
computed too. See [Module autodiscovery](registry.md#module-autodiscovery).

`terrapod_workspace_cost` reports a workspace's current monthly managed-infra
cost (from its latest state, via the native cost engine) — useful
for budget guardrails and reporting. Example:

```hcl
data "terrapod_workspace_cost" "app" {
  workspace_id = terrapod_workspace.app.id
}

# e.g. gate something on the estimate, or surface it as an output
output "app_monthly_cost" {
  value = data.terrapod_workspace_cost.app.total_max
}
```

### Catalog item execution modes

`terrapod_catalog_item` defaults to a generated wrapper around its registry
module. Set `self_contained = true` to use the uploaded module archive as the
root configuration instead. Self-contained items require a non-empty
`execution_backend_constraints` map with `tofu` and/or `terraform` version
ranges and cannot use `provider_template_ids`:

```hcl
resource "terrapod_catalog_item" "network" {
  name           = "network"
  module_id      = terrapod_registry_module.network.id
  self_contained = true
  execution_backend_constraints = {
    tofu = ">=1.8,<2"
  }
}
```

For a wrapper item, omit both attributes. To switch an existing item back to
the wrapper mode, set `self_contained = false` and remove the constraints
attribute (the provider sends JSON `null` on update); an empty map is not valid.
The API refuses mode changes while active instances exist. Version ranges use
the API's version-specifier syntax, not Terraform's `~>` syntax.

`terrapod_catalog_item` and `terrapod_provider_template` require a **platform
admin** identity. Ordinary item list/show GETs omit **all authored defaults
and choices**, not just sensitive ones, since changing the module version pin
can change input sensitivity. Ordinary template GETs hide the HCL body and
sensitive parameter details. Their resource read/refresh paths explicitly
call the individual show GET with `?include-sensitive-values=true` to retain
authored variable options, parameter defaults and template HCL in state.
Neither catalog `admin` nor ownership grants this opt-in. The regular SDK
`GetCatalogItem` / `GetProviderTemplate` and list methods remain redacted; a
selected-version form and the interface data source can return non-sensitive
defaults, not sensitive ones. Treat provider state containing authoring values
as sensitive: use a protected state backend and keep embedded secrets out of
registry modules. A catalog item's `sensitive` option for a self-contained
root input also requires `sensitive = true` in that archive's HCL.

Under the hood the provider is a thin, typed wrapper over the canonical Go SDK
[`go-terrapod`](../go-terrapod): the SDK owns every API call shape, and the
provider holds only the Terraform schema, state translation, and lifecycle hooks.
That keeps the provider and the API in lock-step (see the API↔consumer contract
in [`AGENTS.md`](../AGENTS.md)).

## Getting started

### 1. Configure the provider

Each Terrapod instance serves *its own* copy of the provider through the standard
provider-registry protocol at `<your-terrapod-host>/default/terrapod`, so the
`source` is your instance hostname — no public registry account required:

```hcl
terraform {
  required_providers {
    terrapod = {
      source  = "terrapod.example.com/default/terrapod"
      version = "~> 0.3"
    }
  }
}

provider "terrapod" {
  hostname = "terrapod.example.com"
  # Auth token comes from `terraform login terrapod.example.com`
  # or the TERRAPOD_TOKEN environment variable.
}
```

Configuration attributes (all also settable via environment variables):

| Attribute | Env var | Purpose |
|---|---|---|
| `hostname` | `TERRAPOD_HOSTNAME` | The Terrapod instance hostname (e.g. `terrapod.example.com`). |
| `token` | `TERRAPOD_TOKEN` | API token. Prefer `terraform login <host>` (writes `~/.terraform.d/credentials.tfrc.json`) or the env var over hard-coding it. |
| `skip_tls_verify` | — | Skip TLS verification (local/dev only). |
| `workspace` | `TERRAPOD_WORKSPACE` | The workspace a resource uses when its own `workspace_id` is not set. **A Terrapod run exports this from its own workspace, in both the plan and the apply phase** — so inside a run `provider "terrapod" {}` needs nothing and no resource needs a workspace id. Supply it for a local apply, where there is no run to export it. |

Four further attributes authenticate by assuming a Terrapod **grant** with an
OIDC token the surrounding platform already mints for the job, so a CI pipeline
needs no long-lived Terrapod token at all:

```hcl
provider "terrapod" {
  hostname = "terrapod.example.com"

  oidc_grant      = "release-publisher"
  oidc_token_file = "/var/run/secrets/oidc/token"
}
```

| Attribute | Env var | Purpose |
|---|---|---|
| `oidc_grant` | `TERRAPOD_OIDC_GRANT` | The grant to assume, by name — as `role_arn` is to AWS's `assume_role_with_web_identity`. Naming it **selects** among the grants the presented token already satisfies; it can never widen what the token reaches. Setting this attribute is what chooses the exchange: the environment variable alone does not. |
| `oidc_token_file` | `TERRAPOD_OIDC_TOKEN_FILE` | Path to the OIDC token. **Preferred** — the value then never passes through Terraform configuration or state, and most CI platforms write a file precisely so it does not have to. |
| `oidc_token` | `TERRAPOD_OIDC_TOKEN` | The OIDC token inline. Exactly one of `oidc_token` or `oidc_token_file`. |
| `oidc_duration` | — | Requested lifetime in **seconds**. Omitting it takes the grant's own default; a value above the grant's maximum is clamped rather than refused, so read the expiry rather than assuming. |

`token` and `oidc_grant` are **mutually exclusive and setting both is refused** —
two ways to obtain one credential means one of them silently does nothing. An
exported `TERRAPOD_TOKEN` is not a conflict, because every Terrapod run exports
one and federating from inside a run is an ordinary thing to write. See
[inbound OIDC federation](oidc-federation.md).

These are flat attributes rather than a nested block, which is worth a word
because AWS groups the equivalent settings into one. A nested block becomes an
object-typed entry in the bridged Pulumi schema, and Pulumi's C# generator then
emits a reference to it that does not compile — so the .NET SDK could not be
built, and the only fix on our side would have been renaming the C# root
namespace, which breaks every C# consumer.

"Not set" means not set in the configuration. A `workspace_id` pointing at a
workspace created in the same configuration is set, even though its value is not
known until the apply, so the default does not apply to it and the reference
resolves as any other would:

```hcl
resource "terrapod_workspace" "example" {
  name = "example"
}

resource "terrapod_variable" "example" {
  workspace_id = terrapod_workspace.example.id   # the default is not substituted here
  key          = "foo"
  value        = "bar"
  category     = "terraform"
}
```

The default applies to **every** resource and data source that takes a workspace id —
`terrapod_variable`, `terrapod_run_task`, `terrapod_notification_configuration`,
`terrapod_run_trigger`, the three workspace joins, the three inventory resources that
carry a workspace id (`terrapod_inventory_host`, `_group`, `_global_var` — the
other four are parented on a host or a group, not a workspace)
and the workspace-scoped data sources. A value you set always wins, which is how a
configuration declares into a *different* workspace from the one its run belongs to.

Attributes that name a **role** in a relationship between two workspaces stay
required, because neither end is "this resource's workspace":
`terrapod_run_trigger.source_workspace_id` (defaulting it to the run's own would
declare a workspace that triggers itself), and `terrapod_remote_state_consumer`'s
`producer_workspace_id` / `consumer_workspace_id` — that resource *is* the grant, so
a guess would be wrong in a direction that matters: defaulting the producer when you
meant the consumer grants read of your state rather than requesting read of theirs.

With no workspace from any source — no attribute, no provider `workspace`, no env var
— a plan fails naming all three, rather than applying an empty id against the server.

### 2. Declare Terrapod objects

```hcl
resource "terrapod_workspace" "app" {
  name              = "app-prod"
  execution_mode    = "agent"
  execution_backend = "tofu"
  auto_apply_mode   = "never"

  labels = {
    environment = "prod"
    team        = "platform"
  }
}

resource "terrapod_variable" "region" {
  workspace_id = terrapod_workspace.app.id
  key          = "aws_region"
  value        = "eu-west-1"
  category     = "terraform"
}

# A different value per phase is TWO variables with the same `key`, one of them
# `apply_only` — the plan gets the read-only role, the apply gets the one that
# can write. See docs/cloud-identity.md, "Apply-only variables".
resource "terrapod_variable" "role_arn_plan" {
  workspace_id = terrapod_workspace.app.id
  key          = "AWS_ROLE_ARN"
  category     = "env"
  value        = "arn:aws:iam::123456789012:role/read-only"
}

resource "terrapod_variable" "role_arn_apply" {
  workspace_id = terrapod_workspace.app.id
  key          = "AWS_ROLE_ARN"
  category     = "env"
  value        = "arn:aws:iam::123456789012:role/deploy"
  apply_only   = true
}

# An OpenBao/Vault-sourced credential delivered as a file (see docs/vault.md). The
# secret never reaches Terrapod's database, the Job spec or the environment:
# the run sees GOOGLE_APPLICATION_CREDENTIALS=/var/run/terrapod/files/gcp/adc.json
# and the file holds the secret. `value` is the reference, not the secret, so
# it reads back unchanged and does not drift.
resource "terrapod_variable" "gcp_credentials" {
  workspace_id = terrapod_workspace.app.id
  key          = "GOOGLE_APPLICATION_CREDENTIALS"
  category     = "env"
  value_source = "vault"
  value = jsonencode({
    mount = "secret"
    path  = "apps/gcp"
    field = "sa_json"
    file  = { name = "gcp/adc.json" } # or "~/.config/gcloud/adc.json" for the runner's home
  })
}

# A file built from several fields of ONE OpenBao/Vault read (see docs/vault.md,
# "Templates, formats and encoding"): an AWS shared-credentials file from a
# single aws/creds lease, so the key id and secret always belong together.
# A template names no `field`. `{{ }}` is not Terraform interpolation, so it
# needs no escaping inside jsonencode.
resource "terrapod_variable" "aws_credentials_file" {
  workspace_id = terrapod_workspace.app.id
  key          = "AWS_SHARED_CREDENTIALS_FILE"
  category     = "env"
  value_source = "vault"
  value = jsonencode({
    engine = "dynamic"
    mount  = "aws"
    path   = "creds/deploy"
    file = {
      name     = "~/.aws/credentials"
      template = <<-EOT
        [default]
        aws_access_key_id     = {{ access_key }}
        aws_secret_access_key = {{ secret_key }}
      EOT
    }
  })
}

# Read an existing workspace by name.
data "terrapod_workspace" "shared" {
  name = "shared-network"
}
```

Then `terraform init && terraform plan && terraform apply` as usual — against
either `terraform` or `tofu`.

## Distribution & signing

- **Per-instance registry.** Every Terrapod instance serves the provider at
  `<host>/default/terrapod` (fetched from GitHub Releases on first request and
  cached in object storage), so `terraform init` resolves it directly from the
  instance you're managing.
- **GPG-signed.** The `SHA256SUMS` are signed with the project signing key and
  the public key is advertised in the download response, so `terraform`/`tofu`
  verify the provider on install.
- **Six platforms.** `linux/{amd64,arm64}`, `darwin/{amd64,arm64}`,
  `windows/{amd64,arm64}`, built and signed by GoReleaser on release.

## Removing a list attribute does not clear it

A handful of `terrapod_workspace` list attributes are `Optional + Computed`:

`agent_pool_ids`, `var_files`, `trigger_prefixes`, `drift_ignore_rules`,
`security_scan_skip_rules`.

For these, **omitting the attribute means "leave alone", not "clear"**. Deleting
the line from your configuration plans as *no changes* and the workspace keeps
its existing value. To clear one, set it to the empty list:

```hcl
resource "terrapod_workspace" "example" {
  # ...
  var_files = []   # clears it; deleting this line would not
}
```

This is deliberate. Terrapod lets these be set outside Terraform — through the
UI, or the bulk-update endpoint — and the provider cannot tell "removed from the
configuration" from "never in the configuration": both reach it as an absent
value over a state value read back from the server. Treating absence as "clear"
would wipe values that are legitimately managed elsewhere.

Because a silent no-op is still a poor experience, the provider **warns at plan
time** whenever a workspace holds a non-empty value for one of these attributes
that your configuration does not declare. If you meant to clear it, set `= []`;
if the value is managed outside Terraform, declare the attribute explicitly to
silence the warning.

## `exclude` on a `terrapod_variable_set` rule

The `assignment_rule` block does not model the API's `exclude` list. An exclusion
added to a rule through the API or UI is **carried across every update
unchanged** (the provider reads the set's current rule and sends its `exclude`
back with the rule from your configuration), so an apply no longer removes it, and it **does not appear in
plans**: Terraform neither shows it nor manages it. Removing the `assignment_rule`
block clears the whole rule, exclusion included. The read and the write are two
requests, so an exclusion someone else adds between them is overwritten.

## `apply_only` on the two variable resources

`terrapod_variable` and `terrapod_variable_set_variable` both carry an
**`apply_only`** boolean: set it and the variable is withheld from a plan and
delivered to the phases that change things — an apply **and a configure** — so a
credential a plan does not need is not in the environment of a plan, which
executes the configuration's code, including a pull request's.

They also carry a **`configure_only`** boolean, which withholds the variable from
a plan *and from an apply*, delivering it only to an Ansible configure. It is for
the fleet's own credential — an SSH private key to the estate, a become password
— which nothing in a plan or an apply has any business holding. It is a third
slot rather than a wider `apply_only`, because a configure already receives every
apply-only row, so `apply_only` cannot express "not in an apply either".
**Setting both on one resource is refused by the server with a `422`.**

Both are `Optional + Computed` with a default of `false`, so a configuration that
does not mention them plans clean and nothing drifts. Because a *different value
per phase* is several variables rather than one, declare each explicitly, as in
the example above; the server's uniqueness constraint is
`(workspace, key, category, apply_only, configure_only)` (and the same shape for
a variable set), so the resources coexist and a true duplicate is refused with
`409`.

Two things to know before reaching for them:

- **A plan is not a dry run**, so a plan still runs the configuration's code and
  still needs read. The flag narrows what a plan holds; it does not sandbox it.
  See [Security Hardening → Give the plan phase a narrower identity than the
  apply](security-hardening.md#give-the-plan-phase-a-narrower-identity-than-the-apply).
- **Shadowing is within a precedence tier, never across the chain**, and the
  narrowest slot wins inside one. An apply-only row beats a standard row of the
  same key in the *same* tier, and on a configure a configure-only row beats
  both; a priority variable set's standard row still beats a workspace flagged
  row. Full semantics: [Cloud Identity → Apply-only
  variables](cloud-identity.md#apply-only-variables) and [Configure-only
  variables](cloud-identity.md#configure-only-variables).

## `terrapod_ssh_host_keys`

The SSH host keys a set of hosts present, read by **connecting to each one** and
taking the key it offers during the key exchange — the same thing `ssh-keyscan`
does. It is the provider's only data source that opens a socket to something
other than the Terrapod API, and the reason is that the thing being read exists
nowhere else: a host key is held by the host, Terrapod has never seen it, and no
API can be asked for it.

```hcl
data "terrapod_ssh_host_keys" "fleet" {
  hosts = ["web1.example.com", "web2.example.com:2222", "[2001:db8::1]:22"]
}
```

| attribute | kind | |
|---|---|---|
| `hosts` | required, set of string | A hostname or address, optionally `:port`, which overrides `port` for that entry alone. An IPv6 literal with a port needs the bracket form. An entry keys `entries` and appears in `unreachable_hosts` **exactly as written**. |
| `port` | optional, default 22 | The port for entries that do not name one. |
| `key_types` | optional | Defaults to `["ssh-ed25519", "ecdsa-sha2-nistp256", "rsa-sha2-512"]`. |
| `scan_timeout_seconds` | optional, default 5 | Bounds **one** connection attempt, not the whole read. |
| `entries` | computed | Per host, a list of `{ key_type, public_key }`. |
| `unreachable_hosts` | computed | Every entry this read got no key out of. |

A data source attribute has no schema default in the plugin framework, so the
three optional inputs are applied on read and written back — `port` reads as
`22` rather than as null.

**Why it exists.** Verifying host keys is on by default and fails closed on
first contact, and the machine credential's `known_hosts` field is what makes
that default satisfiable. Satisfying it by hand means obtaining and pasting a
key per host, and an operator with a fleet reaches for the weakest setting instead
— historically `ansible_host_key_checking = false`, now `ssh_host_key_policy =
"off"`. So the baseline this is measured against is not out-of-band key
distribution; it is verification switched off, which checks nothing, ever.

(`ssh_host_key_policy = "accept-new"` is a better fallback than `off` and did not
exist when this was written: it trusts a host on first contact and refuses a
CHANGED key thereafter. It is still weaker than approving the keys, which is what
this data source is for.)

**It is trust-on-first-use.** What arrives is a key the responder demonstrably
holds the private half of — the signature over the exchange hash is verified
before the key is accepted — and that is all it is. It says nothing about
whether the responder is the host you meant. The value is in what happens next:
a key anchored through `terrapod_inventory_host_keys` is compared on every later
connection.

**Nothing is authenticated and no username is sent.** The handshake is version
exchange, key exchange, then authentication; this abandons the connection in the
host-key callback, which fires during the key exchange. The target's log records
a connection from `SSH-2.0-terrapod_hostkeyscan` and no attempted login.

**One connection per algorithm**, which is necessary rather than wasteful:
`HostKeyAlgorithms` is the set the *client* accepts and the server picks one, so
a single connection offering three returns one key of the server's choosing.
Two consequences worth knowing:

- `key_type` is the key's own **format**, not the algorithm asked for.
  `rsa-sha2-512` and `rsa-sha2-256` are signature algorithms over one `ssh-rsa`
  key, so either returns a `key_type` of `ssh-rsa`, and asking for both yields
  one entry.
- `ssh-rsa` is deliberately not in the default. It is RSA signed with SHA-1,
  which OpenSSH has disabled server-side since 8.8, so it would fail on most of
  a modern fleet while `rsa-sha2-512` reaches the same key.

### Where the scan runs

In **agent** mode the provider executes on the runner, which is the same network
position an Ansible configure will connect from — the right vantage point. In
**local** mode it runs wherever you ran `plan`, which may not reach the hosts at
all. The same configuration can therefore read a whole fleet from one place and
nothing from the other, and the symptom is a pile of warnings rather than an
error.

### An unreachable host warns; it does not fail the plan

A host this read got no key out of goes in `unreachable_hosts` and raises a
**warning** carrying the error per algorithm attempted. That tolerance is
load-bearing even when the host list has been narrowed to the instances a cloud
provider says are running, because "running" is not "reachable from here" — a
security group, an sshd that has not started, an instance still in cloud-init.
If it failed, one booting fleet member would block every other host's keys from
being read. Gate on `unreachable_hosts` yourself if a missing key should stop
something.

The warning's text is what distinguishes the two cases the attribute covers
together: a connection error means the host is unreachable from wherever the
provider ran, while an error naming a host-key algorithm means the host answered
and holds none of the types `key_types` asked for.

A host that answered with nothing is **absent from `entries`**, not present with
an empty list — deliberately unlike `terrapod_inventory_resolved`, which is
exhaustive. Absence is the signal: a consumer that looks a host up and gets null
can keep whatever it already had, where an empty list would tell it to store
none.

A value this data source cannot **interpret** is a different matter and fails
the plan: an unrecognised `key_types` entry, a port that is not a number or is
out of range, or two entries of `hosts` naming the same host and port — which a
Terraform set holds as two distinct members, so nothing upstream catches it.

### What to do with `entries`

This data source keeps nothing between reads: it scans and returns. Feed
`entries` into `terrapod_inventory_host_keys`, which owns state and is where a
host's keys persist — including across a read in which the host was briefly
unreachable. Scanning is a read, so it is a data source; keeping is a write, so
it is a resource. The algorithm and the key are carried separately rather than
as a rendered `known_hosts` line because that is the identity an
`inventory_host_keys` row has, and because a host legitimately holds two keys of
one type mid-rotation.

Draw `hosts` from the authoritative host list — `terrapod_inventory_resolved` —
narrowed by your own cloud provider's data source to the instances actually
running, since scanning one the cloud says is stopped can only ever produce a
warning.

## `terrapod_inventory_host_keys`

The SSH host keys a host is **approved** to present. One resource per host,
carrying every approved key as a repeated `key` block:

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

  key {
    key_type   = "ssh-rsa"
    public_key = "AAAAB3NzaC1yc2EAAAA…"
    marker     = "revoked"
  }
}
```

`host_id` is required and `RequiresReplace`; there is no provider-level default for
it, matching the four sibling inventory resources parented on a host or group id
rather than the three that carry a `workspace_id`.

### It is an aggregate, and that is the one deliberate break from the inventory's shape

Every other inventory resource is a **row**, so a second concern can contribute a
variable to a host it does not own. This one owns the whole set: **two
`terrapod_inventory_host_keys` resources naming the same host will each remove the
other's keys on every apply.** Do not do that.

The aggregate is the point rather than the price. A trust set's property is
completeness — the declared keys *are* the approved keys, so a key appearing out of
band is drift the next apply removes. Under a contributory shape an unapproved key
could quietly become trusted and nothing would notice, which is what the structure
exists to prevent.

There is deliberately **no singular `terrapod_inventory_host_key`**. It would
restore the contributory shape and lose the guarantee, and nothing could stop the
two kinds managing one host.

### Every type the host exposes

A host answering on ed25519, ecdsa and rsa has three approved keys and all three
belong in the resource. Two keys of the **same** algorithm are allowed as well,
which is what a rotation needs: the old key and the new one are both approved while
hosts are being re-keyed.

`marker` is optional — `cert-authority`, `revoked`, or absent. It is validated at
plan time against those two values, deliberately unlike `key_type`, which is left to
the server: the set of algorithms could legitimately grow, and the server's refusal
names the mistake better than a compiled-in list would. `marker` needs the plan-time
check because `""` would otherwise be accepted, stored as NULL, and then differ from
the configuration on every later plan.

### No computed attributes inside the block

A key's id, `created_at` and `updated_at` are **not** available through the
provider. That is a framework constraint rather than a choice: a set element's
identity is its whole value, so a Computed attribute leaves the planned element
unknown and Terraform cannot match configuration to state.

Reach for the API, `terrapod_inventory_detail` or the MCP tools when you need a
key's id — for example to mark one revoked without rewriting the set.

### Feeding it from the scanner

[`terrapod_ssh_host_keys`](#terrapod_ssh_host_keys) reads a host's live keys. The
two compose through a `dynamic` block rather than a direct assignment, because this
resource's block object carries `marker` and the scan cannot supply one — so the
object types differ and a direct `key = …` will not type-check:

```hcl
data "terrapod_ssh_host_keys" "scan" {
  hosts = ["web1.example.com"]
}

resource "terrapod_inventory_host_keys" "web1" {
  host_id = terrapod_inventory_host.web1.id

  dynamic "key" {
    for_each = data.terrapod_ssh_host_keys.scan.entries["web1.example.com"]
    content {
      key_type   = key.value.key_type
      public_key = key.value.public_key
    }
  }
}
```

Scan only hosts you have confirmed are the right ones — the scanner records what a
host presents, which is a different question from what it is approved to present.
A host absent from the scan's `entries` (unreachable, or answering nothing) is
absent rather than present with an empty list, so a `dynamic` block over it
contributes nothing instead of emptying the set.

## Reserved-name note

Terraform schema attribute names can't be `provider`, so the VCS-connection
resource/data source uses `vcs_provider` for the provider-kind attribute
(`github` / `gitlab`).

## See also

- [`provider/examples/`](../provider/examples) — runnable HCL for the provider
  block, resources, and data sources.
- [Onboarding existing resources](terrapod-query.md) — discover unmanaged cloud
  resources and import them (complements managing new ones with this provider).
- [Migration](migration.md) — `terrapod-migrate` moves existing TFE/HCP or
  Atlantis estates onto Terrapod.
- [API reference](api-reference.md) — the underlying `/api/v1` surface
  the provider drives via `go-terrapod`.


## Tool ↔ API version compatibility

From Terrapod v1.4.0 the provider compares its own build version against the
API's during `Configure` and raises a **warning diagnostic** on a mismatch. It
appears on every plan and apply against a skewed instance:

```
Warning: Terrapod API version mismatch
```

It is a warning, never an error — the plan and apply proceed. It exists so a
provider several minors adrift of the instance is visible before it produces a
confusing failure, rather than after. Align the two versions to silence it. A
provider built from source reports itself as `dev`, which the SDK treats as
"cannot compare" and skips, so local development is unaffected.

## `auto_apply_mode`

`terrapod_workspace` and `terrapod_autodiscovery_rule` carry one auto-apply
setting, `auto_apply_mode` (`never` / `always` / `create` / `create_update`).
The conditional values apply a successful plan only when its shape is within the
declared standard, and **never** auto-apply a plan containing a destroy or a
replace.

```hcl
resource "terrapod_workspace" "app" {
  name            = "app-prod"
  auto_apply_mode = "create_update"
}
```

It is `Optional + Computed` with no default, so a configuration that does not
manage it inherits whatever the workspace has and never drifts.

### The `auto_apply` boolean is gone

Before 2.0 the same setting was also exposed as an `auto_apply` boolean — the
mode's projection, on `terrapod_workspace`, `terrapod_autodiscovery_rule` and the
`terrapod_workspace` data source. Two attributes for one setting let a
configuration state a contradiction:

```hcl
auto_apply      = false
auto_apply_mode = "always"   # the old pair: accepted, then resolved to "always"
```

which was resolved towards **more** automation than the configuration asked for
and then failed the apply with "Provider produced inconsistent result after
apply" — after the workspace had already been changed. With one attribute that
cannot be written down.

To migrate, delete the boolean and state the mode: `auto_apply = true` becomes
`auto_apply_mode = "always"`, and `auto_apply = false` becomes
`auto_apply_mode = "never"`. A configuration that still names the boolean fails
at **plan** time, before any request is made, with Terraform's own *An argument
named "auto_apply" is not expected here*. Existing state needs nothing: the
framework ignores a prior-state field the current schema no longer defines.

`terrapod_catalog_instance.auto_apply` is a different setting and is unchanged —
it says whether the provision or reconfigure run that resource queues applies
without waiting for a human, rather than being a standing workspace setting.

## `plan_apply_enabled` and `configure_enabled`

`terrapod_workspace` and `terrapod_autodiscovery_rule` each declare which
operations the workspace has — or, for a rule, which operations the workspaces it
materialises will have — with two independent booleans:

| Attribute | Default | The workspace has |
|---|---|---|
| `plan_apply_enabled` | `true` | a plan/apply operation: the ordinary OpenTofu, Terraform or Pulumi run |
| `configure_enabled` | `false` | a configure operation: an Ansible run against the workspace's [inventory](ansible-inventory.md) |

Omit both and you get today's behaviour — a plan/apply workspace with no Ansible
— which is why adding these attributes drifts nothing on an existing
configuration. `terrapod_catalog_item` carries `configure_enabled` as well, with
a different companion attribute and a different pair rule; see
[On `terrapod_catalog_item`](#on-terrapod_catalog_item) below.

**Setting both to `false` is refused by the API with a 422**, so it fails at
apply rather than silently creating a workspace that can never produce a run.
These booleans are not the way to park a workspace: `locked` is read-only here
(the provider projects it, and locking is an action on the API or in the UI), so
if you want a workspace to stop running without giving up an operation, lock it
there rather than trying to express it in HCL.

```hcl
resource "terrapod_workspace" "fleet" {
  name              = "fleet-prod"
  configure_enabled = true    # Ansible as well as plan/apply
  config_directory  = "ansible"

  # The collections a configure installs, declared on the platform rather than
  # only in the repository's own requirements.yml. Installed after that file and
  # with --force, so a version here overrides a committed one and every other
  # committed collection stands.
  ansible_collection {
    name    = "community.general"
    version = "9.2.0"
  }
  ansible_collection {
    name = "acme.internal" # omit version for whatever resolves
  }
}
```

`ansible_collection` is collections only — a **role** is a different mechanism
and is declared in the configuration's own `requirements.yml` under `roles:`,
where a git source clones using the workspace's `git_http_auth` /
`git_ssh_auth` credentials. Collections are usually external so they come
through Terrapod's Galaxy proxy; roles are usually in-house so they come from
git. **Writing no `ansible_collection` block clears the list** — what the
configuration declares is what the workspace gets. It was a list attribute until
2.0, where omitting it left a stored value alone; see
[upgrading to 2.0](upgrading-to-2.0.md).

The refusal is evaluated against the row the write would produce, not against
what the configuration sends, so turning `plan_apply_enabled` off is accepted on
a workspace that has `configure_enabled` set and refused on one that does not.

### `playbooks`

The playbooks a configure on this workspace may name — an allow-list over the
`playbook` run option, each entry relative to `config_directory`:

```hcl
resource "terrapod_workspace" "example" {
  configure_enabled = true
  config_directory  = "ansible"

  default_playbook = "release.yml"
  playbooks        = ["release.yml", "restart.yml", "backup.yml"]
}
```

**An unset or empty list is no restriction.** That is the default and what
every workspace has until somebody narrows it, so adding this attribute is
opt-in and omitting it changes nothing.

**`default_playbook` must be one of `playbooks`, and the provider refuses the
pair at PLAN time** — `terraform plan` fails before anything changes, rather
than the apply failing against the API's 422. A list set with
`default_playbook` unset or empty is refused the same way, because a bare
Configure would then have no playbook to run. Both errors name the offending
value and list what is allowed.

If either value is **unknown** at plan time — an interpolation that has not
resolved — the check is skipped and the API's 422 enforces the same rule. An
unknown is not a null: a null is a decision the configuration made and is
checked.

Omitting the attribute leaves the stored list untouched; set `playbooks = []`
to clear it, which removes the restriction. It is also a template field on
`terrapod_autodiscovery_rule`, stamped onto every workspace the rule
materialises — the rule carries no cross-field check of its own, because the
workspaces it writes are checked when they are written.

See [`playbooks` bounds what a run may name](ansible-configure.md#playbooks-bounds-what-a-run-may-name)
for what the list does at run time.

### `default_run_kind`

A workspace with both operations can start four kinds of run, and the UI gives
one of them the prominent button. `default_run_kind` chooses which: `full`
(plan + apply + configure), `plan_apply`, `configure`, `plan`, or omitted for no
preference — in which case the most complete kind the workspace has is offered.

```hcl
resource "terrapod_workspace" "inventory_only" {
  name              = "fleet-inventory"
  configure_enabled = true
  config_directory  = "ansible"

  # This workspace's Terraform half only maintains the Ansible inventory. It
  # applies unattended and never configures after an apply, so the action
  # somebody actually reaches for is the configure.
  default_run_kind = "configure"
}
```

It is `Optional + Computed`, so a configuration that does not manage it will not
drift. Two things to know when you do manage it:

- **A kind the workspace does not have is refused by the API with a 422**, so
  declare the operation it needs in the same configuration. `configure` needs
  `configure_enabled`; `full` needs both booleans.
- **The reverse is refused too.** A plan that turns `configure_enabled` off
  while `default_run_kind` is still `configure` fails at apply — change both in
  the same plan, which Terraform does in one apply anyway.

Setting `default_run_kind = ""` explicitly is the same as omitting it, and it is
the way to **clear** a preference the workspace already holds: an unmanaged
attribute is left alone, so going back to no preference has to be said.

The server stores the string byte for byte — it validates and never normalises —
which is what makes the read-back exact and the apply consistent.

**`config_directory` is an ordinary path and does not declare anything.** `""`
is its default and means the configuration version's root, exactly as it does
for `working_directory`. It was briefly nullable, with `null` meaning "no
configure operation"; that meaning now lives in `configure_enabled`, and the API
refuses an explicit `null` rather than coercing it — which is what keeps a plan
agreeing with its result.

### On `terrapod_catalog_item`

A [service catalog](service-catalog.md) item carries `configure_enabled` too, so
it can provision a workspace that is primarily Ansible — one holding only as much
Terraform as it takes to declare the
[inventory](ansible-inventory.md). Three more attributes come with it, and all
four are templated onto every workspace provisioned from the item:

| Attribute | Default | What it gives the provisioned workspace |
|---|---|---|
| `configure_enabled` | `false` | a configure operation |
| `ansible_directory` | `""` | the subdirectory **of the module** whose contents are copied into the generated configuration version, and the workspace's `config_directory` |
| `default_playbook` | `""` | its `default_playbook`, relative to `ansible_directory` |
| `default_limit` | `""` | its `default_limit` |
| `hard_limit` | `""` | its `hard_limit` — the ceiling no run on the provisioned workspace can widen past |

**The pair rule here is a different rule, not the workspace's inverted.**
`configure_enabled = true` with an empty `ansible_directory` is refused — by the
provider at plan time where the configuration says so outright, and by the API at
apply time in every other case — because a configure rooted at the configuration
version's root would find only the generated wrapper there and fail at run time
for want of a playbook. There is no second boolean to turn off, so nothing here
refuses a pair of falses.

```hcl
resource "terrapod_catalog_item" "fleet" {
  name      = "ansible-fleet"
  module_id = terrapod_registry_module.fleet.id

  configure_enabled = true
  ansible_directory = "ansible"    # a subdirectory of the MODULE
  default_playbook  = "site.yml"   # relative to ansible_directory
  default_limit     = "web"       # where a configure goes by default
  hard_limit        = "!prod"     # where it can NEVER go
}
```

`ansible_directory` names a subtree that is **copied** out of the module rather
than referenced, and that is forced rather than preferred: a composite run is two
runner Jobs, so the configure Job re-fetches the configuration version and never
runs `init` — the module's own checkout does not exist in it. All four are stored
byte for byte, so a leading or trailing slash, a `..` or stray whitespace is
refused rather than quietly cleaned up; that is what keeps a plan agreeing with
its result.
