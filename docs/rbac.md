# Role-Based Access Control (RBAC)

Terrapod uses a label-based RBAC system instead of Terraform Enterprise's team model. Labels replace teams entirely -- a "team" is just a label. This document covers the permission model, role configuration, and common patterns.

**Enforcement is per capability, and there are 51 of them across 14 resource kinds.** A capability is a `resource:verb` pair -- `run:plan`, `run:apply`, `run:apply-destroy`, `state:read`, `workspace:lock`, `registry:write`, `var:write` and so on -- and every API call checks one. The hierarchical presets below are a convenience over that set, not the unit of enforcement: a role can instead be authored with an **explicit capability set**, which is how you express "may plan but never apply" or "may apply but never destroy". The complete list is in [RBAC capabilities](rbac-capabilities.md).

> Note: Workspaces configured for **[apply-then-merge](vcs-workflows.md)** authorize PR-comment-driven actions in **two layers**. The VCS provider's repo permissions are the first: `terrapod plan`, `terrapod apply` and `terrapod unlock` require the commenter to have **push access** (GitHub collaborator permission; GitLab Developer or above), so commenting alone is never authorization. **Terrapod's own RBAC is the second, and it does gate these actions**: a commenter whose VCS account is [linked](vcs-workflows.md#linking-your-vcs-identity) to a Terrapod user is additionally checked against that user's live capabilities, per verb and per workspace, refused per workspace. **`terrapod override` is authorized by Terrapod RBAC alone** — it always needs a linked account and `run:override` (or `run-task:manage` for a post-plan task), and needs no push access at all, because a security reviewer often has none. See [Who may run which command](vcs-workflows.md#who-may-run-which-command). RBAC applies to everything else as ever (UI navigation, CLI runs, state access, settings changes).

---

## Permission Model

### Workspace Permission Levels

Workspace permissions are strictly hierarchical -- each level includes all permissions from the levels below it:

| Level | Grants |
|---|---|
| **read** | View workspace, view runs and plan output, view state metadata, view non-sensitive variables |
| **plan** | read + queue plan-only runs, lock/unlock (own locks), download raw state |
| **write** | plan + confirm/discard applies, create apply runs, CRUD variables, upload state/config, rollback state versions |
| **admin** | write + update/delete workspace, change VCS/execution settings, change labels, delete state versions, override a held policy/scan/AI-policy gate (`run:override`). Cannot change owner (platform admin only) |

"CRUD variables" at the **write** level includes a variable's
[`apply-only`](api-reference.md#apply-only-variables-api) flag, which decides
whether a value reaches a plan as well as an apply. It is **not a new permission
axis**: anyone who can write a variable can set, clear, or add an apply-only twin
of it, because they could already change that variable's value outright. A
variable-set variable is platform `admin` as all variable-set writes are.

One consequence is worth knowing when you reason about who can influence an
apply. An apply-only row shadows a standard row **only inside its own precedence
tier**, so a workspace-level apply-only variable cannot override a value a
**priority** variable set supplies — which is what keeps a platform-mandated
value out of reach of workspace write. See
[Cloud Identity → How it interacts with
precedence](cloud-identity.md#how-it-interacts-with-precedence).

### Registry Permission Levels

Modules and providers use a similar three-level hierarchy (no "plan" concept):

| Level | Grants |
|---|---|
| **read** | View module/provider, download artifacts |
| **write** | read + create versions, upload artifacts |
| **admin** | write + update/delete module/provider, change labels |

Each custom role has its own `registry_permission` field (default: `read`), **independent of `workspace_permission`** — so a role can grant registry write (e.g. for provider-publish CI) without granting any workspace access. Modules and providers share this single field. Resolution order mirrors workspaces (platform admin → audit → owner → label RBAC → `access: everyone` floor → none).

> Earlier versions derived the registry level from `workspace_permission`. That mapping was removed in favour of the dedicated field; on upgrade, every existing role's `registry_permission` is backfilled from its `workspace_permission` (read/plan→read, write→write, admin→admin), so no role's effective access changes.

**Runner tokens** receive implicit `read` access to all registry modules and providers, regardless of any role's `registry_permission`. This is resolved from the runner's auth method (not its roles), so runner Jobs can download modules and providers during `terraform init` without explicit label-based permissions on each registry resource.

### Pool Permission Levels

Agent pools use a three-level hierarchy (separate from workspace permissions):

| Level | Grants |
|---|---|
| **read** | View pool, list listeners |
| **write** | read + assign pool to workspaces |
| **admin** | write + manage tokens, update/delete pool |

Each custom role has a `pool_permission` field (default: `read`) that is independent of `workspace_permission`. Assigning a pool to a workspace requires **both** `write` on the pool **and** `admin` on the workspace.

Pool permission resolution follows the same order as workspace permissions:

1. **Platform admin** → `admin` on all pools
2. **Platform audit** → `read` on all pools
3. **Pool owner** (`pool.owner_email == user.email`) → `admin`
4. **Label-based RBAC** — custom roles matched against pool labels using `pool_permission`
5. **`everyone` role** — pools with label `access: everyone` → `read`
6. **Default** → no access (pool is invisible)

<a id="vcs-connections-are-a-labelled-resource"></a>

### VCS Connections (labelled, but not a permission level)

A VCS connection carries `owner-email` and `labels`, so it is reachable by a role
the way a workspace or an agent pool is. It is the one labelled resource with **no
permission level of its own**, and the distinction matters:

- **CRUD on a connection is platform `admin` only.** Creating, listing, viewing,
  updating and deleting a connection all still require the `admin` role. No
  `*_permission` field on a custom role changes that, and there is nothing to set.
- **What labels and ownership grant is the right to _name_ the connection** — to
  point a workspace or a VCS-sourced registry module at it. A connection reaches
  every repository its credential can reach, so naming one is a grant; see
  [VCS integration → Naming a VCS connection is authorized](vcs-integration.md#naming-a-vcs-connection-is-authorized).

So a role grants "this team may build workspaces on this installation", never
"this team may edit the installation". The evaluation is the ordinary one:

1. **Platform admin** → may name any connection
2. **Connection owner** (`owner_email == user.email`) → may name it
3. **Label-based RBAC** — the caller's custom roles matched against the
   connection's `labels` **only**, with deny winning as always. The connection's
   **name is deliberately not matched**: `allow-names` is a flat namespace shared
   across every resource type, so a role written `allow-names: ["prod-net"]` for a
   workspace would otherwise also authorise the *connection* called `prod-net`
4. **Already owns a workspace using it** → may name it again, since the access is
   one they already hold
5. **Default** → **403**

There is **no `everyone` floor here, and the label is ignored rather than
honoured.** Everywhere else, `access: everyone` grants a read level to every
authenticated user. On a VCS connection it is dropped before the labels are
evaluated:

> **An `access` key on a VCS connection has no effect.** Honouring it would make
> the connection — and therefore every repository its credential can reach —
> nameable by every authenticated user, since all of them implicitly hold the
> `everyone` role. That is a one-label revert of the finding the owner and label
> columns exist to close, so the key is stripped. Labelling a connection
> `access: everyone` is not dangerous; it simply does nothing, and the connection
> stays reachable only by an admin, its owner, a role matching its *other* labels,
> or someone who already owns a workspace on it.

Two further asymmetries, both deliberate:

- **A label claim does not grant at run time.** When a `git_http_auth` credential
  with `source: vcs_connection` names a connection other than the workspace's own,
  the claim is checked against the **workspace owner** with no roles to evaluate,
  because there is no live caller. A workspace whose claim rests only on labels
  should name its own connection, or use a `static` credential.
- **Delegating a connection does not need a new role axis.** Point an existing
  role's `allow-labels` at the connection's labels; the role's
  `workspace_permission`, `registry_permission` and `pool_permission` are all
  irrelevant here.

**The role-reach preview does not cover VCS connections.** It reports the
workspace, pool, registry and catalog axes, so a connection's labels will not
appear in its output. Review a connection's delegation by reading the connection
itself (`GET /api/terrapod/v1/vcs-connections`, admin only) against the role's
`allow-labels` and `deny-labels` — **not** `allow-names`, which is not consulted for
a connection (see above). Because the same label rules are used, a
preview of what the role reaches on the **workspace** axis is still a good proxy
for which labels that role matches.

### Fine-grained capabilities

The permission *levels* above (read/plan/write/admin, etc.) are **presets** over
an explicit set of **capabilities** — `resource:verb` tokens such as `run:plan`,
`run:apply`, `run:apply-destroy`, `var:write`, `state:read`, `workspace:delete`.
Enforcement checks the specific capability a request needs, so a role can grant,
for example, *plan but not apply*, or *apply but not destroy*, or *manage
variables without confirming applies* — grants the four levels cannot express.

- A role is either **level-authored** (pick a preset per axis — the common case)
  or **capability-authored** (supply an explicit `capabilities` list). When you
  author capabilities, the level fields become a derived summary (a preset name,
  or `custom`).
- A role's API response always includes its **effective** `capabilities` (the
  explicit set, or the expansion of its levels), so the API/UI show exactly what
  is enforced.
- Existing roles were migrated faithfully — turning on capability enforcement
  changed nothing for them.

See **[Capability-based RBAC](rbac-capabilities.md)** for the full capability
catalogue and the gate → capability mapping. Author capabilities via the API
(`capabilities` attribute on create/update role), the `terrapod_role` provider
resource (`capabilities`), or the web roles page ("Advanced — capabilities").

### Platform Permissions

| Operation | Required Role |
|---|---|
| Manage roles and assignments | `admin` |
| Manage VCS connections | `admin` |
| Create agent pools | `admin` |
| Manage agent pool tokens, update/delete pool | Pool `admin` (owner, platform admin, or role-based) |
| Binary/module/provider cache admin | `admin` |
| View roles, VCS connections | `admin` or `audit` |
| View agent pools | Any authenticated user (filtered by pool RBAC) |
| Create workspaces | Any authenticated user (creator becomes owner) |
| Create registry modules/providers | Any authenticated user (creator becomes owner) |
| Variable sets (create/update/delete) | `admin` |

---

![Roles](images/admin-roles.png)

## Built-in Roles

Terrapod has three built-in roles that cannot be modified or deleted:

| Role | Behavior |
|---|---|
| **admin** | Bypasses all RBAC checks. Full access to every workspace, registry item, and platform operation. |
| **audit** | Read-only access to all workspaces and registry items. Can view (but not modify) roles, VCS connections, and agent pools. |
| **everyone** | Implicit role assigned to all authenticated users. Grants `read` access to workspaces that have the label `access: everyone`. |

---

## Permission Resolution Order

When a user accesses a workspace, permissions are resolved in this order. The first match wins (highest to lowest priority):

```
1. Platform admin?
   YES --> admin permission on ALL workspaces
   NO  --> continue

2. Platform audit?
   YES --> read permission on ALL workspaces
   NO  --> continue

3. Workspace owner? (ws.owner_email == user.email)
   AND api.config.rbac.owner_grants_admin (default true)
   YES --> admin permission on this workspace
   NO  --> continue

4. Label-based RBAC (custom roles):
   For each custom role the user holds:
     a. Check allow rules (labels + names)
     b. Check deny rules (labels + names)
     c. If workspace matches allow AND does NOT match deny:
        add that role's capabilities (scoped to this axis) to the set
   Union the capabilities collected across all matching roles
   |
   v (if any capability granted, use the union)

5. "everyone" role:
   If workspace has label "access: everyone" --> read-floor capabilities
   |
   v (otherwise)

6. Default: no access (403)
```

> **Capabilities, not a scalar max.** Since #585 the enforced grant is the
> **union of capabilities** across every matching role — not the single highest
> permission *level*. Two roles granting `run:plan` and `run:apply` respectively
> combine to plan+apply. The permission *levels* (read/plan/write/admin) are
> authoring shorthand and a derived read-only summary, not the stored/enforced
> grant. See [Capability-based RBAC](rbac-capabilities.md).

---

## Custom Roles

Custom roles define access using allow/deny rules on labels and workspace names.

### Creating a Custom Role

```zsh
curl -X POST https://terrapod.example.com/api/v1/roles \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "roles",
      "attributes": {
        "name": "developer",
        "description": "Can plan and write to development workspaces",
        "workspace-permission": "write",
        "allow-labels": {"env": "dev"},
        "allow-names": [],
        "deny-labels": {},
        "deny-names": []
      }
    }
  }'
```

### Role Attributes

| Attribute | Type | Description |
|---|---|---|
| `name` | string | Unique role name (lowercase, alphanumeric + hyphens) |
| `description` | string | Human-readable description |
| `capabilities` | array | The role's grant — a list of `resource:verb` tokens (e.g. `run:plan`, `run:apply`, `workspace:delete`). The single stored source of truth for enforcement (#585). On write it is what gets stored, and a level field sent alongside it must AGREE with what the set summarises to or the request is refused with a 422 — the levels used to be dropped silently, which hid a lost edit, fixed in #2502. An EMPTY level is not an authored one and is ignored rather than refused, so a client that sends the key with no value is unaffected. On read it is always returned. See [Capability-based RBAC](rbac-capabilities.md). |
| `workspace-permission` | string | Authoring shorthand + derived summary. One of: `read`, `plan`, `write`, `admin`, or `custom` (read-only, when the capabilities match no preset) |
| `pool-permission` | string | Authoring shorthand + derived summary. One of: `read`, `write`, `admin` (default: `read`), or `custom` |
| `allow-labels` | object | Labels that grant access. Each key maps to a **list** of accepted values — `{"env": ["dev", "stg"]}` reads as "env is dev or stg". A bare string is accepted and read back as a one-element list |
| `allow-names` | array | Explicit workspace names that grant access |
| `deny-labels` | object | Labels that deny access, same shape as `allow-labels` (overrides allow) |
| `deny-names` | array | Explicit workspace names that deny access (overrides allow) |

### Label Matching Rules

- **Allow labels**: A workspace matches if ANY specified label key-value pair matches — OR across keys, **and OR within a key's values**. So `{"env": ["dev", "stg"], "team": ["platform"]}` matches a workspace labelled `env=dev`, one labelled `env=stg`, and one labelled `team=platform`.
- **Allow names**: A workspace name must appear in the list to match
- **A workspace matches if it matches allow-labels OR allow-names**
- **Deny labels**: If a workspace has ANY specified deny label, access is denied regardless of allow rules
- **Deny names**: If a workspace name appears in the deny list, access is denied
- **Deny always wins over allow**

### Listing Roles

```zsh
curl https://terrapod.example.com/api/v1/roles \
  -H "Authorization: Bearer $TERRAPOD_TOKEN"
```

Returns both built-in and custom roles.

### Updating a Role

```zsh
curl -X PATCH https://terrapod.example.com/api/v1/roles/developer \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "roles",
      "attributes": {
        "workspace-permission": "plan",
        "allow-labels": {"env": "dev", "team": "platform"}
      }
    }
  }'
```

An edit that could take access away — removing a capability, turning `allow-all`
off, changing any of the label or name rules — **signs out everyone currently
holding the role**, because a web session carries the roles resolved at sign-in.
Adding a capability, or editing only the description, signs nobody out. See
[Authentication → A session's roles](authentication.md#a-sessions-roles-and-when-they-change-under-it).

### Deleting a Role

```zsh
curl -X DELETE https://terrapod.example.com/api/v1/roles/developer \
  -H "Authorization: Bearer $TERRAPOD_TOKEN"
```

Built-in roles (`admin`, `audit`, `everyone`) cannot be deleted.

Deleting a role signs out everyone who held it. The assignments go with the role,
but the role *name* stays in a live session — so without this, recreating a role
under the same name later would hand those sessions its new grant.

---

## Granting on Everything

Label and name rules are **exact-match** — there are no wildcards. So before
v1.6.0 the only way to give a role reach over the whole estate was to put a
shared label on every workspace and allow on that, which **fails in the
dangerous direction**: a workspace created without the label silently falls
outside the role, and nothing tells you. You believe you have coverage you do
not have.

Set `allow-all` instead:

```json
{"data": {"attributes": {"allow-all": true, "workspace-permission": "write"}}}
```

- It matches **every resource on every axis**, including ones created later.
- **Deny rules still win**, so `allow-all` plus `deny-labels` is how you say
  "everything except the sealed ones".
- It does **not** raise the role's permission level. A role granting read still
  grants read — just everywhere. `allow-all` widens *where* a role applies,
  never *what* it grants.

An explicit boolean was chosen over treating `"*"` as a wildcard value
deliberately: a resource can legitimately be *named* `*`, and a magic string in
an allow-list is how a deployment ends up with coverage nobody intended.

---

## Seeing What a Role Reaches

Label-based RBAC scales as a mechanism, but not as something you can verify by
eye. At a few hundred workspaces you can tell at a glance who `env:prod`
reaches; at ten thousand you cannot — which pushes people towards broad rules
they can reason about, and away from deny rules, whose interaction with allow
rules is exactly where mistakes hide.

Two endpoints answer the question directly:

```
POST /api/v1/roles/preview          # an UNSAVED role body
GET  /api/v1/roles/{name}/preview   # a saved role
```

Both are read-only and carry the same `admin`/`audit` gate as viewing roles.
The **unsaved** form is the one that matters while authoring: the role does not
have to exist yet, so the admin UI shows the match updating as you type, and you
see the outcome of a deny rule *before* saving it.

The response reports:

| Field | Meaning |
|---|---|
| `granted-count` | Resources the role grants on, **summed across every axis** (workspaces, agent pools, registry items, catalog items) and counted over the whole estate, not the returned page. Per-axis figures are under `axes` |
| `denied-count` | Resources an allow rule matched and a deny rule then removed, likewise summed across axes |
| `matched-count` | The two added together: everything the allow rules touched |
| `workspaces` | One page of the granted set |
| `denied` | A bounded sample of what the deny rules excluded |

The answer covers **every axis a role's rules govern** — workspaces, agent
pools, registry modules and providers, and catalog items — under `axes`,
because `_role_matches` compares a name and labels and so is axis-agnostic: the
same rule that selects workspaces selects all the rest. Capabilities in each
block are sliced to that axis, so a role granting `registry:admin` and
`workspace:read` reports admin against a module and read against a workspace.

Each resource carries a `reason` naming the rule responsible
(`allow-label:env=prod`, `deny-name`, …), the `capabilities` the role resolves
to *there*, and `notes`.

**Read the notes before concluding the role is the only thing granting access.**
Each names a path that exists independently of the role:

| Note | Meaning |
|---|---|
| `has-owner` | The workspace has an owner, and an owner holds `admin` regardless of this role |
| `everyone-floor` | Labelled `access: everyone`, so it is readable by anyone |
| `catalog-clamped` | Catalog-managed, so every non-platform-admin grant is capped at read — a role granting write here does **not** give write |

Denied workspaces are reported rather than silently omitted, because someone who
cannot see what a deny rule removed cannot tell an intended exclusion from a
typo.

Built-in roles are **refused** (422) rather than answered: `admin` and `audit`
grant through the platform path on every workspace, so a label-reach figure for
them would be true and deeply misleading.

The preview resolves through the same gate that authorises requests, so it
cannot drift from enforcement — a permissions view that disagrees with the
enforcement path would be worse than no view at all.

### The other direction: who can reach a resource

```
GET /api/v1/workspaces/{id}/access
GET /api/v1/agent-pools/{id}/access
GET /api/v1/registry-modules/{id}/access
GET /api/v1/registry-providers/{id}/access
GET /api/v1/catalog-items/{id}/access
```

Looking at one resource rather than one role: *who can touch this?* Returns
every role whose rules match, with the reason, the capabilities it resolves to
there, and **who actually holds it** — a role nobody holds reaches nothing in
practice, and that is frequently the finding. Roles are few, so it is unpaged.

**Read `platform-paths` before treating the role list as the whole answer**,
because it is not:

| Path | Meaning |
|---|---|
| `platform-admin` | Platform admins reach every resource, role or no role |
| `platform-audit` | Platform auditors can read every resource |
| `owner` | The owner holds `admin` here regardless of any role |
| `everyone-floor` | Labelled `access: everyone`, so readable by anyone |
| `catalog-clamped` | Catalog-managed, so every non-admin grant is capped at read |

In the UI this is the workspace's **Access** tab.

Both directions are offered only to platform `admin`/`audit`. That is not
incidental: the answer names every matching resource across the estate
regardless of what the caller can see, so it is safe precisely because those
principals can already see all of it. The service enforces that coupling
explicitly and fails closed — loosening the gate without first writing
per-viewer filtering raises rather than quietly disclosing the estate.

---

## Role Assignments

Role assignments bind a user (identified by provider + email) to a role.

**Changing someone's assignments takes effect on their open browser sessions.**
A session's roles are resolved at sign-in, so removing a role — or a PUT that
drops one — signs that user out of the sessions belonging to that provider, while
adding a role is applied in place without signing anyone out. The full table is in
[Authentication → A session's roles](authentication.md#a-sessions-roles-and-when-they-change-under-it).

### Setting Roles for a User

```zsh
curl -X PUT https://terrapod.example.com/api/v1/role-assignments \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "role-assignments",
      "attributes": {
        "provider-name": "local",
        "email": "alice@example.com",
        "roles": ["developer", "sre-reader"]
      }
    }
  }'
```

For platform roles (admin, audit):

```zsh
curl -X PUT https://terrapod.example.com/api/v1/role-assignments \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "role-assignments",
      "attributes": {
        "provider-name": "local",
        "email": "alice@example.com",
        "roles": ["admin"]
      }
    }
  }'
```

### Listing All Assignments

```zsh
curl https://terrapod.example.com/api/v1/role-assignments \
  -H "Authorization: Bearer $TERRAPOD_TOKEN"
```

### Removing a Single Assignment

```zsh
curl -X DELETE https://terrapod.example.com/api/v1/role-assignments/local/alice@example.com/developer \
  -H "Authorization: Bearer $TERRAPOD_TOKEN"
```

---

## Workspace Labels and Ownership

Labels are visible in the workspace overview and can be managed from the workspace settings.

![Workspace Overview with Labels](images/workspace-overview.png)

### Setting Labels on a Workspace

Labels are key-value pairs set on workspace creation or update:

```zsh
curl -X PATCH https://terrapod.example.com/api/tfe/v2/workspaces/ws-{id} \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "workspaces",
      "attributes": {
        "labels": {
          "env": "production",
          "team": "platform",
          "region": "eu-west-1"
        }
      }
    }
  }'
```

### Workspace Ownership

- The user who creates a workspace automatically becomes its owner
- Owners have `admin` permission on their workspace
- Only a platform admin can change workspace ownership

### Label Limits

Labels are validated at the API on workspace, agent pool, and registry module/provider create or update. The API returns **422 Unprocessable Entity** if any of the following limits are violated:

| Limit | Value |
|---|---|
| Maximum labels per resource | 50 |
| Maximum label key length | 63 characters |
| Maximum label value length | 255 characters |

Keys and values must be strings.

### Reserved Label Keys

A small set of label keys are reserved as **virtual filter fields** in the workspace-list filter UI. A filter term like `status:errored` resolves against a workspace's derived state, not against a literal label called `status`. To keep the filter unambiguous, those keys cannot be used as labels. A create or update that includes one is rejected with a `422`.

| Reserved key | Maps to | Why it is reserved |
|---|---|---|
| `status` | the latest run's own status (`errored`, `needs-confirm`, `applied`, …), at most one per workspace; a workspace with no run matches none | **Parsing** — a built-in filter term, so a literal `status` label would make `status:errored` ambiguous |
| `flag` | one health condition per value: `state-diverged`, `no-agent-pool`, `no-live-agent-pool`, `vcs-error`, `run-errored`, `drifted`, `drift-errored` | **Parsing** — a built-in filter term |
| `locked` | the manual state lock, `locked:true` or `locked:false` | **Parsing** — a built-in filter term |
| `owner` | `owner_email`, which grants workspace **admin** | **Authorization** — a label `owner: alice` grants alice nothing, and believing otherwise is a security-shaped mistake |

**How filter terms combine.** The two multi-select dropdowns, **Status** and **Flags**, union their own selections. Everything you type intersects.

| Filter | Matches |
|---|---|
| `status:planned status:applied` | planned **or** applied |
| `flag:drifted flag:no-agent-pool` | drifted **or** no agent pool |
| `status:errored env:prod` | errored **and** `env:prod` |
| `locked:true status:errored` | locked **and** errored |
| `env:prod env:staging` | label terms still AND, so this matches nothing: a workspace has one value per key |
| `eu1 data` | name terms still AND: the name contains both |

Ticking two rows of a dropdown means "either", and typing another term means "and also". A workspace can carry several health conditions at once, and `flag:a flag:b` is "either", so asking for two conditions *together* is not possible.

`status:` is only the latest run's own status, never what the status pill shows, so `status:errored` finds an errored run on a drifted workspace. `needs-confirm` is a run that has planned and is not plan-only. A `status:` or `flag:` value that is not one the dropdown offers matches nothing, so a typo gives an empty list rather than being ignored or dropping out of the either-set. It used to carry two further values, `status:locked` and `status:unhealthy`, which are now `locked:true` and the `flag:` terms; an old filter with these or the removed `status:drifted`, `status:state-diverged` and `status:vcs-error` is rewritten once when the page loads (the drift spellings read the server's condition, so they are not an exact match for what they did before). The **Health Issues** indicator on the workspace list inserts every `flag:` term, so the filter bar shows what "unhealthy" means. The `flag:` terms are matched against the server's `health-conditions` array, which is the same source the indicator counts, so the filter cannot drift from it. See [Upgrading to 2.0](upgrading-to-2.0.md#the-workspace-filter-has-flag-and-locked-and-status-is-only-the-runs-status).

**This set was narrowed from ten keys to two in v1.6.0, and `flag` and `locked` joined it in 2.0.** A key is now reserved only when using it as a label would **mislead about a decision Terrapod actually makes** — parsing (`status`, `flag`, `locked`) or authorization (`owner`). Descriptive overlap with a workspace field is not enough on its own.

The eight released keys — `pool`, `mode`, `backend`, `drift`, `version`, `vcs`, `locked`, `branch` — were reserved for that weaker reason. None was ever a built-in filter term, so each refused your label *and* gave the filter nothing in return, and they are common words: `version` legitimately means an application or module version, not only the workspace's `engine_version`.

**Those eight were usable as ordinary labels from 1.6.0**, and seven still are. The exception is `locked`: it was released on the grounds that `status:locked` answered it, and in 2.0 that spelling became the filter term `locked:true`, so the key is reserved again. A new facet used to ride `status:` as a *value* to avoid reserving a key, as `status:locked` and `status:unhealthy` did, but that stopped `status:` being one set of mutually exclusive values, so a new facet now takes its own key and its own reservation.

If you have an existing label with one of the reserved keys, reads and existing rows continue to work, but the next create or update of that resource that includes the reserved key in its `labels` field will be rejected with a 422 that names the offending key. Migrate by renaming — for example, swap `status: live` for `state: live`. (Earlier releases suggested renaming `version`; that key is no longer reserved, so it needs no change. A label named `flag` or `locked` needs renaming from 2.0.)

The list lives in `terrapod.services.label_validation.RESERVED_LABEL_KEYS`. Adding to it is a behaviour change for any deployment with existing labels using the new key — update both the constant and this table together.

### Labels are also Tags

Workspace labels do double duty: alongside their primary role in label-based RBAC, they also stand in for TFE's "workspace tags" concept on the CLI. The `cloud { workspaces { tags = ... } }` block in your `.tf` config is matched against the same `labels` map.

```hcl
terraform {
  cloud {
    hostname     = "terrapod.example.com"
    organization = "default"

    workspaces {
      tags = ["core"]                    # all workspaces with label key "core"
      # or
      tags = { repo = "aws-infra" }      # all workspaces with label repo=aws-infra
    }
  }
}
```

Both forms are accepted:

| Form | Example | Matches |
|---|---|---|
| List, bare key | `tags = ["core"]` | workspaces with label key `core` (any value) |
| List, key=value | `tags = ["env=prod"]` | workspaces with `env: prod` exactly |
| Map | `tags = { env = "prod" }` | workspaces with `env: prod` exactly |

Pick the workspace at run time with `terraform workspace select <name>` or the `TF_WORKSPACE` environment variable. This is how a single repo with multiple environments (e.g. `network-dev`, `network-staging`, `network-prod`) can use one `cloud {}` block and pick the env per CLI invocation.

The web UI displays this field as **"Labels (tags)"** to make the dual purpose explicit.

### Labels Browser

Labels are also queryable as a first-class navigation surface via the **Labels** page in the web UI (and the `GET /api/v1/labels[/{key}[/{value}]]` endpoints — see [API Reference](api-reference.md#labels)). It lists every key in use, drills into the values for a key, and from a value lists every entity carrying it — workspaces, modules, providers, and pools.

![Labels Browser](images/labels-browser.png)

The browser is **read-only**: editing happens on each entity's own page. It is **RBAC-filtered**: a label only appears if you can `read` at least one entity that carries it, and the per-key/value listings only count entities you can see. There is no admin escape hatch — `admin`/`audit` see everything because their underlying RBAC grants them read on every entity, not because the labels page treats them specially.

Use the labels browser when you want a project- or team-level view of resources that are otherwise scattered across the workspaces / modules / providers / pools sections. There is no separate "Projects" concept in Terrapod — labels with whatever key suits you (`project`, `team`, `cost-center`, `env`) cover the same need.

---

## Self-Lockout Protection on Label Changes

When a user updates labels on a workspace, module, or provider, the API checks whether the new labels would reduce or remove the user's own access. If they would, the API returns **409 Conflict** instead of applying the change, giving the user a chance to reconsider.

### How It Works

1. User submits label changes via `PATCH` on a workspace/module/provider
2. API simulates permission resolution with the proposed new labels
3. If the user's access would drop (e.g. from `write` to `read`, or from `read` to none): **409 Conflict**
4. User can re-submit with `"force": true` in the attributes to confirm the change

### Who Is Immune

- **Platform admins** — their access doesn't depend on labels (always `admin`)
- **Resource owners** — ownership check precedes label check (always `admin`)

The lockout check only fires for users whose access comes from label-based role matching.

### 409 Response Format

```json
{
  "errors": [{
    "status": "409",
    "title": "Label change would reduce your access",
    "detail": "This label change would remove capabilities you currently hold on this workspace (run:apply, var:write). Re-submit with \"force\": true to confirm."
  }]
}
```

### Force Override

To proceed despite the warning, include `"force": true` in the attributes:

```zsh
curl -X PATCH https://terrapod.example.com/api/tfe/v2/workspaces/ws-{id} \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "workspaces",
      "attributes": {
        "labels": {"team": "other-team"},
        "force": true
      }
    }
  }'
```

### UX Behavior

In the web UI, when a label change would trigger a lockout warning:
1. A warning banner appears explaining the access reduction
2. The user can choose **Revert Labels** (undo the change) or **Save Anyway** (submit with `force: true`)

---

## Permissions Block in API Responses

Workspace, module, and provider API responses include a `permissions` block that reflects the authenticated user's effective permissions on that resource. The web UI uses this to hide or disable actions the user cannot perform.

### Workspace Permissions

Included in workspace show/list responses:

```json
{
  "permissions": {
    "can-update": true,
    "can-destroy": true,
    "can-queue-run": true,
    "can-queue-apply": true,
    "can-queue-destroy": true,
    "can-read-state-versions": true,
    "can-create-state-versions": true,
    "can-read-variable": true,
    "can-update-variable": true,
    "can-lock": true,
    "can-unlock": true,
    "can-force-unlock": true,
    "can-read-settings": true
  }
}
```

### Registry Module Permissions

Included in module show/list responses:

```json
{
  "permissions": {
    "can-update": false,
    "can-destroy": false,
    "can-create-version": true
  }
}
```

### Registry Provider Permissions

Included in provider show/list responses (same shape as modules):

```json
{
  "permissions": {
    "can-update": false,
    "can-destroy": false,
    "can-create-version": true
  }
}
```

### Permission-to-Level Mapping

| Permission | Workspace Level | Registry Level |
|---|---|---|
| `can-update` | `admin` | `admin` |
| `can-destroy` | `admin` | `admin` |
| `can-queue-run` | `plan` | — |
| `can-queue-apply` | `write` | — |
| `can-queue-destroy` | `write` | — |
| `can-lock` / `can-unlock` | `plan` | — |
| `can-force-unlock` | `admin` | — |
| `can-update-variable` | `write` | — |
| `can-create-version` | — | `write` |
| `can-read-*` | `read` | `read` |

### UX Permission Gating

The web UI hides or disables controls based on these permission flags:

| UI Element | Permission | When False |
|---|---|---|
| Delete Workspace/Module/Provider | `can-destroy` | Hidden |
| Lock/Unlock button | `can-lock` | Hidden |
| Queue Plan button | `can-queue-run` | Hidden |
| Plan + apply button | `can-queue-apply` | Hidden |
| Queue destroy button | `can-queue-destroy` | Hidden |
| Retry Run (run page) | `can-queue-run` for a plan-only run, `can-queue-apply` for an apply run, `can-queue-destroy` for a destroy run | Hidden |
| Add/Edit/Delete Variable | `can-update-variable` | Hidden |
| Settings edit fields | `can-update` | Read-only |
| Add/Edit/Delete Notification | `can-update` | Hidden |
| Add/Delete Run Task | `can-update` | Hidden |
| Labels editor | `can-update` | Read-only |
| Drift detection toggle | `can-update` | Read-only badge |
| Check Drift Now | `can-queue-run` | Hidden |
| Upload Version / Add Platform | `can-create-version` | Hidden |
| Edit metadata | `can-update` | Hidden |

---

## Making ownership informational

`owner_email` grants the **full** capability set on a resource, and that grant is
the only one label RBAC cannot take back. The resolver accumulates — each step
unions capabilities in, and the single subtraction in the whole function is the
clamp applied to a catalog-managed workspace. So a deny label cannot remove what
ownership gave, and **revoking a principal's roles leaves their admin on
resources they own intact**.

Set `api.config.rbac.owner_grants_admin: false` to make ownership purely
informational, so a resource is governed by its labels alone:

```yaml
api:
  config:
    rbac:
      owner_grants_admin: false
```

It defaults to `true`, which is the behaviour of every release so far, so
upgrading changes nothing until you set it.

**When this matters.** It is not the answer to a departing employee —
deactivating the user already revokes everything. It is for a principal who
stays active and should lose access to specific resources: a team move, or a
contractor whose scope narrows. The case sharpened with per-workspace cloud
identity, because admin on a workspace now reaches a cloud role bound to *that
workspace* rather than the agent pool's shared identity, so ownership became a
path to a specific cloud role that labels could not revoke.

**What it does not change.** Platform admins, the `audit` role, the
`access: everyone` read floor, and label RBAC itself all behave exactly as
before. It also does not affect **who may reference a VCS connection**: that is
a claim to *name* a connection rather than a capability grant, it has its own
four-way claim model (see above), and the workspace-ownership path within it is
kept deliberately for deployments that upgraded on it.

**Before turning it off**, check who would lose access, because an owner with no
matching role loses it entirely:

```sql
SELECT name, owner_email, labels FROM workspaces WHERE owner_email <> '';
```

Give those owners a role whose labels reach their workspaces first, or the next
plan they queue is refused.

## API Token Role Resolution

When an API token is used for authentication, the user's roles are resolved from:

1. `role_assignments` table (custom roles mapped to provider + email)
2. `platform_role_assignments` table (platform roles: admin, audit)

Results are cached in Redis (`tp:token_roles:{email}`, 60-second TTL) to avoid repeated database queries.

---

## Example Configurations

### Environment-Based Access

Separate read/write access by environment:

```
Role: "dev-writer"
  workspace-permission: write
  allow-labels: { "env": "dev" }

Role: "staging-planner"
  workspace-permission: plan
  allow-labels: { "env": "staging" }

Role: "prod-reader"
  workspace-permission: read
  allow-labels: { "env": "production" }
```

Workspaces:
- `my-app-dev` with labels `{ "env": "dev" }`
- `my-app-staging` with labels `{ "env": "staging" }`
- `my-app-prod` with labels `{ "env": "production" }`

A user with roles `dev-writer` and `staging-planner` can:
- Read, plan, and write to `my-app-dev`
- Read and plan on `my-app-staging`
- No access to `my-app-prod`

Where the permission is the same across several environments, one role can name
them all rather than needing one role per value:

```
Role: "non-prod-writer"
  workspace-permission: write
  allow-labels: { "env": ["dev", "staging"] }
```

That grants write on `my-app-dev` and `my-app-staging`, and nothing on
`my-app-prod`. It is the same matcher — a key is satisfied by any one of its
values — so it composes with the rest of the rules unchanged: a `deny-labels`
entry still overrides it, and adding a second key still ORs with the first.

### Team-Based Access with Production Exclusion

```
Role: "platform-team"
  workspace-permission: write
  allow-labels: { "team": "platform" }
  deny-labels: { "env": "production" }

Role: "platform-prod"
  workspace-permission: write
  allow-labels: { "team": "platform", "env": "production" }
```

Assign `platform-team` to all platform engineers. Assign `platform-prod` only to senior engineers who need production write access.

### Named Workspace Access

Grant access to specific workspaces by name:

```
Role: "networking-admin"
  workspace-permission: admin
  allow-names: ["vpc-primary", "vpc-secondary", "dns-zones"]
  deny-names: []
```

### Read-Only Audit Access for Everyone

Use the built-in `everyone` role with the `access: everyone` label:

```zsh
# Set label on workspace
curl -X PATCH https://terrapod.example.com/api/tfe/v2/workspaces/ws-{id} \
  -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  -H "Content-Type: application/vnd.api+json" \
  -d '{
    "data": {
      "type": "workspaces",
      "attributes": {
        "labels": {
          "access": "everyone"
        }
      }
    }
  }'
```

Now all authenticated users can view this workspace.

### Role Assignment via OIDC Groups

Configure your OIDC provider to include group claims, then map them to Terrapod roles:

```yaml
oidc:
  - name: okta
    groups_claim: "groups"
    role_prefixes: ["terrapod:"]
    claims_to_roles:
      - claim: groups
        value: "TerrapodAdmins"
        roles: ["admin"]
      - claim: groups
        value: "PlatformEngineers"
        roles: ["platform-team"]
      - claim: groups
        value: "SRE"
        roles: ["platform-team", "platform-prod"]
```

With `role_prefixes: ["terrapod:"]`, an IDP group named `terrapod:developer` automatically maps to the Terrapod role `developer` without needing an explicit `claims_to_roles` entry. A group that carries none of the configured prefixes is **ignored** -- so `developer` on its own grants nothing while the prefix is set. With `role_prefixes` empty, every group is taken verbatim.

**`admin` and `audit` are never granted this way**, however the group is named or prefixed (`GHSA-22vg-4g2w-7w34`): a directory membership is not a Terrapod authorization. Use a `claims_to_roles` rule or a platform role assignment, which is a deliberate act by whoever administers Terrapod. **Labels are not a credential trust boundary and neither are group names.**
