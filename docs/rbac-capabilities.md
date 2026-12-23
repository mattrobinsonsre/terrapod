# Capability-based RBAC (#585)

> **Status:** implemented. Enforcement across every workspace/pool/registry/
> catalog gate checks capabilities (not level thresholds); roles can be authored
> with an explicit `capabilities` set via the API, `terrapod` provider, and web
> UI. This document is the source of the gate → capability mapping that
> `services/terrapod/auth/capabilities.py` encodes, and the faithfulness contract
> for the migration that back-filled existing roles — existing (level-authored)
> roles are unaffected.
>
> **Authoring.** A role is either *level-authored* (pick a preset per axis:
> workspace `read`/`plan`/`write`/`admin`, pool/registry `read`/`write`/`admin`,
> catalog `none`/`read`/`use`/`admin`) or *capability-authored* (send an explicit
> `capabilities` list of `resource:verb` tokens; the level fields are then
> returned as a derived summary — a preset name, or `custom` when the set matches
> no preset). Capabilities are the stored, enforced truth; a role's response
> always includes its **effective** `capabilities`. Only the grantable tokens
> below are accepted (the `platform:*` tokens are informational, not grantable).

## Model

A **capability** is a `resource:verb` token — the unit of permission. It is
deliberately *not* an API endpoint: endpoints over-split multi-call capabilities
(`state:write` is three endpoints) and under-split payload-polymorphic ones
(apply vs. apply-destroy is one endpoint with a flag).

A **role** carries an explicit set of capabilities. The legacy hierarchical
levels (`workspace_permission`, `pool_permission`, `registry_permission`,
`catalog_permission`) become **presets** over that set:

- **Stored + enforced truth:** a role's `capabilities` list. There is exactly
  one authoritative grant per role.
- **Input sugar (write):** you may POST a preset level (`workspace-permission:
  "plan"`); the server expands it to capabilities once, at write time, and
  stores only the capabilities. Or you POST `capabilities` directly. Never both
  as competing truth.
- **Derived summary (read):** the API reports the closest preset name for a
  role's stored capabilities (or `"custom"`), purely informational.

Capabilities are strictly more expressive than the four cumulative levels
(arbitrary subset vs. prefix), so making them the stored truth **loses
nothing** — it only drops the guarantee that a role is one of four shapes,
which is the point of granular RBAC.

### What capabilities do and don't change

Capabilities replace **what verbs** a principal may perform. They do **not**
touch **which resources** a role applies to — that stays the existing
label/name allow-deny scoping (`allow_labels`/`allow_names`/`deny_labels`/
`deny_names`), resolved per resource. A role still says "on workspaces matching
these labels"; capabilities decide what you can do once matched.

The resolution **order** is unchanged (platform admin → audit → owner →
label-RBAC → everyone-floor → none) and the kind-aware attenuation is unchanged
(`interactive` = live roles as of the owner's last login; `service_bound` = `min(user, token)`;
`service_detached` = token only). Capability resolution = the **union** of
capabilities from every role that matches a resource, then (for tokens) the
**intersection** with the token's pinned-role capabilities.

## Scope of #585

Capability enforcement covers the **four label-scoped axes** that custom roles
carry: **workspace, pool, registry, catalog**. The platform-admin gates
(`require_admin` / `require_admin_or_audit`) stay role-name based; decomposing
the monolithic platform admin into the scoped `platform:*` capabilities is a
not planned. The `platform:*` tokens are listed below for honesty of the
built-in `admin` capability set, but are not independently grantable or
enforced.

Net-new capabilities that **no preset grants** (so no existing role gains them)
are also out of scope here and tracked separately: a finer state-read tier
(`state:read-outputs` / `state:read-sensitive`) and separable
`run:apply-destroy` *enforcement* (the token exists and sits in the `write`
preset for faithfulness; gating destroy on it independently is the granular
win, landed with enforcement).

---

## Workspace axis — gate → capability

Hierarchy today: `read < plan < write < admin`. Catalog-managed workspaces clamp
every non-platform-admin grant to `read` (unchanged; applies on top of
capabilities).

### `read` preset

| Capability | Gates (method path — what it does) |
|---|---|
| `workspace:read` | GET workspace by id/name; GET org workspaces list (per-row filter); GET tag-bindings / effective-tag-bindings; POST/DELETE relationships/tags (no-op, gated read); GET vcs-refs |
| `run:read` | GET run; GET workspace runs; GET run-events; GET plan/apply by id; GET plan log / apply log; GET run plan/apply (terrapod); GET+POST plan-summary, regenerate, chat messages (read-tier by design — no infra mutation); GET workspace runs SSE stream |
| `state:read-metadata` | GET workspace state-versions list; GET current-state-version; GET state-version metadata (mints upload URL) |
| `var:read` | GET workspace vars (sensitive values masked; catalog-managed static native inputs show non-sensitive values only when the item has not changed since workspace creation, while hidden defaults and unclassifiable inputs remain masked) |
| `config:read` | GET configuration-versions list **and individual CV metadata**; GET CV download; POST CV download-ticket; POST CV diff. Human byte access (download, mint and each diff side) also needs `registry:read` on the originating module for self-contained roots, or effective platform `admin` for wrappers with provider templates. Ordinary wrappers without templates need only `config:read`. Unknown old catalog/module-test provenance or a deleted originating module is denied; a known ordinary-source CV from an older replica on a non-catalog workspace remains directly downloadable and can mint a standard `cv` ticket, even when its stored provenance is unknown. A newly scoped ticket, once minted, is bearer until expiry (at most 30 minutes) even if grants change; an old ordinary CV ticket cannot open a protected or admin-only archive. |
| `run-task:read` | GET workspace run-tasks; GET run-task; GET task-stages; GET task-stage |
| `notification:read` | GET workspace notification-configurations; GET notification-configuration |
| `run-trigger:read` | GET workspace run-triggers; GET run-trigger |
| `inventory:read` | GET workspace inventory hosts / groups / vars; GET inventory host, group, membership, nesting and variable by id; GET group members, children, parents; GET resolved inventory (incl. `?limit=`) |

### `plan` preset (adds)

| Capability | Gates |
|---|---|
| `run:plan` | POST runs (plan-only branch: `plan_only=true`); POST runs/{id}/actions/retry of a plan-only run |
| `run:cancel` | POST runs/{id}/actions/discard; .../cancel |
| `workspace:lock` | POST workspaces/{id}/actions/lock; .../unlock (own lock) |
| `state:read` | GET state-versions/{id}/download (**raw** state JSON — contains secrets); GET plans/{id}/json-output (**structured plan** — embeds `prior_state.values` and root variable values, sensitive included) |
| `drift:dismiss` | POST workspaces/{id}/actions/dismiss-drift |
| `workspace:onboard` | Onboard existing resources (#824): discover with the workspace's pool identity → import blocks / config (endpoints land with the discovery run type). Plan tier because it's read-only discovery run with the same pool creds a plan already uses; a dedicated token, so it's independently revocable. |

> **Changed in 2.0 (GHSA-gwwq-5v7q-h3f4).** `GET plans/{id}/json-output` used to
> need only `run:read`, so it sat in the `read` preset. It is state-grade data —
> the document embeds `prior_state.values` (the whole state in cleartext,
> resource secrets included) and the root `variables` with their values,
> sensitive ones among them — so serving it a tier below raw state download gave
> a `read`-tier role exactly what `state:read` and the sensitive-variable masking
> exist to withhold. It now needs `state:read`, matching raw state download.
> A `read`-tier role gets a 403; grant `state:read` (or use a `plan`-tier role).
> This is also what TFE does: it does not grant structured plan output to its
> read tier.

> **Changed in v1.7.0.** Retrying a run used to need `run:cancel`, which is in
> the `plan` preset. It now needs what *creating* that run needs — `run:plan`
> for a plan-only run, `run:apply` (and `run:apply-destroy` for a destroy) for
> an apply-capable one. On an auto-applying workspace a retry is an apply, so
> the old gate let a `plan`-tier role cause one. A role holding `run:cancel`
> without `run:apply` now gets a 403 retrying an apply-capable run; grant the
> capability the run's kind requires, or retry from a `write`-tier role.

### `write` preset (adds)

| Capability | Gates |
|---|---|
| `run:apply` | POST runs (apply branch: not plan-only); POST runs/{id}/actions/apply (confirm); POST runs/{id}/actions/retry of an apply-capable run |
| `run:apply-destroy` | the same three gates **when `is_destroy=true`** (separable enforcement lands with the enforcement slice; in the `write` preset so migrated write roles keep destroy) |
| `var:write` | POST/PATCH/DELETE workspace vars |
| `state:write` | POST workspaces/{id}/state-versions; POST state-versions actions/upload; POST state-versions/{id}/actions/rollback |
| `config:upload` | POST workspaces/{id}/configuration-versions |
| `inventory:write` | POST/PATCH/DELETE inventory hosts, groups, memberships, nestings and variables. The inventory's roots and defaults — and the two booleans declaring which operations the workspace has — are workspace attributes, so they are governed by `workspace:settings` on the workspace surface rather than here. Write tier rather than admin because the Terraform that declares a host runs under an apply, so a stricter API gate than the path every row arrives by would be incoherent. A **runner token** is handled separately — scoped to its own run's workspace, writes bound to the apply phase |

### `admin` preset (adds)

| Capability | Gates |
|---|---|
| `workspace:settings` | PATCH workspace (settings, VCS, labels, execution mode, pool — pool reassign additionally needs `pool:assign` on the target pool). It no longer covers overriding a gate: that is `run:override` |
| `workspace:force-unlock` | POST workspaces/{id}/actions/unlock when the lock is held by another user |
| `run:override` | POST runs/{id}/actions/override-policy, override-security-scan and override-ai-policy; POST policy-checks/{id}/actions/override; and `permissions.can-override` on a policy check. One predicate (`can_override`) decides all four. Overriding a **run task** stage is a different gate — `run-task:manage` below |
| `workspace:delete` | DELETE workspace |
| `state:delete` | DELETE state-versions/{id}/manage (delete a non-current state version) |
| `notification:manage` | POST/PATCH/DELETE notification-configurations; POST .../actions/verify |
| `run-task:manage` | POST/PATCH/DELETE run-tasks; POST task-stages/{id}/actions/override (unchanged: it is not `run:override`) |
| `run-trigger:manage` | POST workspaces/{id}/run-triggers; DELETE run-triggers/{id} |

> **Changed in the next release.** Overriding a failed policy, scan or AI-policy
> gate used to need `workspace:settings`; it now needs its own `run:override`,
> which sits in the `admin` preset. Nobody loses it on upgrade: built-in `admin`
> and workspace owners get it through the tier, and a migration adds it to every
> stored role that already holds `workspace:settings`. It is a deliberate
> tightening for roles created **after** the upgrade: `workspace:settings` alone
> no longer overrides, and `run:override` can be granted without it. A role
> managed as code with an explicit `capabilities` list must add `run:override`
> to it, or the first apply after upgrading removes the token the migration
> added (see [deprecations](deprecations.md#overriding-a-gate-needs-runoverride-not-workspacesettings)).

> **Correction vs. first draft:** variable-**set** management is *not* here — varset
> CRUD is `require_admin` (platform), so it is a `platform:varset-admin`
> capability, not a workspace-admin one. Putting it in the workspace-admin preset
> would have falsely granted it to workspace-admin roles.

> **Reading a variable set is a different question from managing one**, and it is
> not a capability either. Writes are platform `admin`; the three reads
> (`GET organizations/default/varsets`, `GET varsets/{id}`, and
> `GET varsets/{id}/relationships/vars`) are filtered by **reach** — a set is
> visible when it reaches at least one workspace you hold `workspace:read` on, a
> global set is visible to everyone, and `admin`/`audit` see all of them. There is
> no `varset:read` capability to grant: the answer is derived from the workspace
> grants you already hold, so narrowing a role's labels narrows which sets it can
> see, with nothing extra to keep in step. The by-id routes answer `404`, not
> `403`, so ids cannot be walked to enumerate what exists.
>
> The blast-radius view (`GET varsets/{id}/relationships/workspaces`) stays
> platform `admin`, deliberately: it lists *every* workspace a set reaches, so the
> reach rule would make it visible because you can read one of them and then name
> the ones you cannot.

---

## Pool axis — gate → capability

Hierarchy `read < write < admin`.

| Preset | Capability | Gates |
|---|---|---|
| read | `pool:read` | GET agent-pools (filter); GET pool; GET pool listeners; GET pool events SSE |
| write | `pool:assign` | assign a pool to a workspace — checked in POST workspace create + PATCH workspace + catalog provision (in addition to workspace admin / catalog use) |
| admin | `pool:manage` | PATCH pool; DELETE pool; GET/POST/DELETE pool tokens; DELETE listener |

Pool **creation** (POST agent-pools) is `require_admin` → `platform:pool-admin`,
not a pool-RBAC level. Orphan-listener cleanup also falls back to platform admin.

---

## Registry axis — gate → capability

Hierarchy `read < write < admin`. (Runner tokens get an implicit `read` floor —
unchanged, lives in `registry_rbac_service`.)

| Preset | Capability | Gates |
|---|---|---|
| read | `registry:read` | CLI list/download (modules + providers); GET module/provider show, interface, versions, platforms, workspace-links |
| write | `registry:write` | POST module versions; PUT module upload; PUT provider shasums / shasums.sig / platform binary |
| admin | `registry:admin` | DELETE module/provider/version/platform; PATCH module/provider (labels) — **owner reassignment additionally requires platform admin**; PATCH module vcs; POST/DELETE workspace-links |

Raw registry module downloads and module-interface reads follow **registry** permissions, not catalog permissions, even when a catalog item uses that module. They do not scrub source archives: authors must keep secrets out of module source.

`platform:registry-admin` (not registry-RBAC) covers: binary-cache + provider-cache
admin endpoints, and registry resource **owner** reassignment.

**GPG signing keys** are the provider registry's trust anchor, so registering,
revoking or deleting one requires `registry:admin`. Reads stay open to any
authenticated caller — a public key is not secret, and `terraform init` needs to
see it. Note this resolves against an empty resource (a `GPGKey` carries no owner
and no labels — it is one platform-wide list, not a per-resource thing), so only
unscoped grants apply.

---

## Catalog axis — gate → capability

Hierarchy `read < use < admin`. No `everyone` floor; `none` grants nothing
(opt-in). Unchanged here.

| Preset | Capability | Gates |
|---|---|---|
| read | `catalog:read` | GET catalog-items (filter); GET item; GET item form/interface; GET item instances; GET instance. Ordinary item list/show redact **all authored** defaults and choices, regardless of current sensitivity or platform role; the selected-version form still shows non-sensitive defaults and choices. |
| use | `catalog:use` | POST item provision (also needs `pool:assign`); PATCH instance reconfigure; POST instance destroy/confirm/discard — each **on an instance you have a claim to**: you provisioned it, you hold `catalog:admin` on the item, you own the item, or you are a platform admin. Reads stay item-scoped. |
| admin | `catalog:admin` | DELETE catalog-instance (orphan-delete) |

Catalog **item** authoring (POST/PATCH/DELETE catalog-items) and
**provider-templates** are `require_admin` → `platform:catalog-admin`, not
catalog-RBAC.

The **only** authoring read of sensitive item options or a template's HCL body
and parameter details is the corresponding **show GET** with
`?include-sensitive-values=true`, checked against the platform `admin` role.
Catalog `admin`, item ownership and platform `audit` are not substitutes.
Provider-template list/show is otherwise redacted even for admins; there is
no list opt-in. Catalog form/interface stay redacted, and instance input-values
hide sensitive/hidden inputs even if older rows stored them without flags.

---

## Platform capabilities (informational; enforced via role-name)

`platform:role-admin`, `platform:vcs-admin`, `platform:pool-admin`,
`platform:registry-admin`, `platform:varset-admin`, `platform:user-admin`,
`platform:audit-admin`, `platform:policy-admin`,
`platform:autodiscovery-admin`, `platform:catalog-admin`,
`platform:bulk-admin`, `platform:settings-admin`, `platform:hook-admin`.

These enumerate every `require_admin` / `require_admin_or_audit` surface in the
API (roles, role-assignments, vcs-connections, pool create, binary/provider
cache, GPG/owner reassign, variable sets, users, audit log, policy sets,
autodiscovery rules, catalog items + provider templates, workspace bulk ops,
encryption settings) — so that the built-in `admin` role can be described
honestly, rather than as a staging area for a future split.

**Splitting them is not planned.** Two of these powers are already covered
without it: agent pools and the registry each have their own label-scoped
read/write/admin RBAC, so running pools without full admin works today. The
rest — roles, VCS connections, variable sets, users — are admin-shaped:
someone trusted to rotate a VCS credential or reset a password is someone
you would trust with admin. A middle tier there would add an axis to reason
about for very little gain.

---

## Built-in roles (code, not DB rows)

| Role | Capabilities |
|---|---|
| `admin` | every grantable capability ∪ every `platform:*` (admin bypasses RBAC; this is the honest description) |
| `audit` | every `*:read` / `*:read-metadata` capability across the four axes + `platform:audit-admin` (read the audit log) |
| `everyone` | the `read` workspace preset, granted only on resources labelled `access: everyone` |

---

## Enforcement contract (obligations for the resolution-switch slice)

The data layer (this slice) records capabilities and exposes them read-only;
levels are still enforced, so behaviour is byte-identical. When the enforcement
slice flips resolution from a scalar level to a capability set, it MUST honour
the following — these are the holes an independent review flagged that a naive
"level → preset set" translation would silently re-introduce:

1. **Per-gate capability, never "set ⊇ preset".** Each route gate maps to
   exactly ONE capability (the verb it performs) and checks
   `has_capability(caps, THAT_CAP)`. Translating `has_permission(perm, "write")`
   on `POST /runs` to "holds the whole write preset" would deny a future
   granular role that legitimately holds only the relevant verb, and re-couple
   the levels the feature exists to decouple. The faithfulness test asserts
   **per gate**, not per level.
2. **`has_permission(effective, required)` → `has_capability(caps, CAP)`.** Keep
   a single membership primitive (`capabilities.has_capability`); the ~40 gate
   sites become a mechanical swap of the level string for the gate's capability
   constant.
3. **Resolution = union, attenuation = intersection.** A principal's caps on a
   resource = the union of capabilities from every role that matches it. Token
   attenuation: `service_bound` = `user_caps ∩ token_caps`; `service_detached` =
   `token_caps` only; the everyone-floor contributes exactly the workspace
   `read` preset to the **user** side only (mirroring `apply_everyone_floor`).
   For migrated (preset-only) roles this is provably identical to today's
   scalar-max / `min(level)` because the per-axis presets are cumulative.
4. **Catalog-managed clamp = intersect with the read preset.** Replace
   `if PERMISSION_HIERARCHY[best] > 0: best = "read"` with
   `resolved_caps &= _WORKSPACE_LEVELS["read"]`, applied at the same point
   (after union + everyone-floor, before return). Do **not** reimplement it as a
   string-suffix heuristic (`endswith(":read")`).
5. **Self-lockout guard = set difference, not total-order `<`.** Capability sets
   are a partial order. Replace "would my level drop?"
   (`PERMISSION_HIERARCHY[new] < PERMISSION_HIERARCHY[old]`) with "would the edit
   remove any capability I hold?" (`if old_caps - new_caps: 409`). The four 409
   sites (tfe_v2 workspace label edit, agent_pools, registry module/provider
   owner-change) also interpolate the old/new level strings into the message —
   switch those to the derived summary name or the removed-capability list.
6. **Serialized `can-*` flags become capability-membership.** The 12 workspace
   `can-*` flags (`tfe_v2.py`), and registry `can-*`, map each to its capability.
   Note `can-force-unlock` shifts meaning from "is admin" to "has
   `workspace:force-unlock`" — permissive, acceptable in beta, but documented.
   Org/account entitlements stay platform-role based (unchanged).
7. **Levels are not persisted.** Capabilities are the *only* stored permission
   on a role (there are no level columns). A level is an authoring shorthand —
   expanded into `capabilities` on write — and a display summary computed from
   `summarize_capabilities(caps)` on read (a preset name per axis, or `custom`).
   So the level fields consumers read are derived, never a second stored source
   of truth that could drift from the enforced capabilities.
8. **Forward-compat.** Load and write-validate stored sets through
   `normalize_capabilities` (alias-upgrade legacy tokens) so a capability
   rename/split never silently drops a grant or traps a role uneditable.

## Faithfulness invariant (the test that proves the migration)

For **every** combination of legacy levels a role can hold,
`expand_preset(...)` must equal *exactly* the set of capabilities for the gates
that level combination grants today — no capability lost, none gained. The
enforcement slice ships an **effective-permission before/after** test anchored
to the real route-gate sites: for each existing role shape, the set of gates it
passes under level-based resolution must be identical to the set it passes under
capability resolution. That, plus the no-retroactive-tightening rule (we are in
beta), is the guarantee that turning capabilities on changes nothing for
existing roles while making finer grants newly possible.
