// A workspace declares its operations with TWO BOOLEANS, and `config-directory`
// is just a path (#1966).
//
// This file replaces the tri-state guards #1929 shipped. Those existed because
// `config-directory` was nullable and its NULL carried a meaning — "this
// workspace has no configure operation" — so every falsy-collapsing idiom the
// rest of the page uses legitimately for `working-directory` was a defect on it.
// The column is now non-nullable with `''` meaning the configuration version's
// root, exactly `working-directory`'s shape, and the declaration moved to
// `configure-enabled`. So the collapse those guards prevented is no longer
// possible, and three NEW mistakes are:
//
//   1. Sending `config-directory: null`. It used to be the clear; it is now a
//      422 naming the field, so any UI that still sends it is broken.
//   2. Keying the Inventory tab's gate on `config-directory`. That column is
//      now present on EVERY workspace, so the old `dir != null` test became
//      true for all of them — an Inventory tab on every terraform-only
//      workspace in the deployment. An emptiness test is wrong the other way:
//      `''` is the ordinary way to say "at the root". The gate is the boolean,
//      which is what the server's own `has_anything` keys on.
//   3. Seeding either boolean with `||`. A stored `false` is a value, and `||`
//      reads it as absent and substitutes the column default — so the editor
//      would offer to turn back on exactly the operation the operator turned
//      off.
//
// Source-introspection, because every one of the three is invisible to a
// behavioural test driven by the fixtures that exist: a workspace with
// `plan-apply-enabled: true` and a concrete config directory renders and
// round-trips identically whether or not any of these is right.
//
// `assert.ok(!re.test(...))` rather than `assert.doesNotMatch`, because the
// latter prints the whole 280 KB source as `actual` on failure.
//
// Run with: npm run test:unit   (node:test, no test framework dependency)

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

const here = path.dirname(fileURLToPath(import.meta.url))
const read = (...parts: string[]) => readFileSync(path.join(here, '..', ...parts), 'utf8')

const page = read('src', 'app', 'workspaces', '[id]', 'page.tsx')
const panel = read('src', 'components', 'inventory-panel.tsx')
const bulk = read('src', 'app', 'admin', 'bulk-update', 'page.tsx')
const autodiscovery = read('src', 'app', 'admin', 'autodiscovery', 'page.tsx')
/** The shared field table both workspace forms render from (#2253). */
const fields = read('src', 'lib', 'workspace-fields.ts')

/** Every surface that writes a workspace or the rule that materialises one. */
const WRITERS = [
  ['workspaces/[id]/page.tsx', page],
  ['admin/bulk-update/page.tsx', bulk],
  ['admin/autodiscovery/page.tsx', autodiscovery],
] as const

test('no surface sends config-directory: null — the server answers 422', () => {
  // The whole point of #1966: an explicit null is REFUSED and naming the field,
  // never coerced to ''. A server that rewrote a submitted value would make a
  // provider's plan disagree with its own result, so the UI must not rely on it.
  for (const [name, src] of WRITERS) {
    assert.ok(
      !/'config-directory':[^,\n]*\bnull\b/.test(src),
      `${name} still sends a null config-directory, which is now a 422`,
    )
  }
})

test('the "no configure operation" affordance is gone from every surface', () => {
  // It named a state the column no longer has. Leaving the option in place
  // would offer an operator a value the server refuses, and leaving the message
  // key in place would have the same words describe nothing.
  for (const [name, src] of WRITERS) {
    assert.ok(
      !/configDirectoryModeNone|configDirectoryModeSet/.test(src),
      `${name} still offers the retired config-directory mode`,
    )
    assert.ok(
      !/[Cc]onfigDirectoryMode\b/.test(src),
      `${name} still carries the retired mode state`,
    )
  }
})

test('both booleans reach the two fleet surfaces the parity gate checks', () => {
  // `test_workspace_setting_parity.py` greps these two files for the attribute
  // names, so this is the same property asserted on the side that can run in
  // the web test tier — and, unlike that gate, it also requires a control
  // rather than merely the string.
  for (const [name, src] of [
    ['admin/bulk-update/page.tsx', bulk],
    ['admin/autodiscovery/page.tsx', autodiscovery],
  ] as const) {
    for (const attr of ['plan-apply-enabled', 'configure-enabled']) {
      assert.ok(src.includes(`'${attr}'`), `${name} does not write ${attr}`)
      // A control, not just a payload key. TWO accepted spellings, because the
      // admin forms no longer build their controls the same way: one writes the
      // id by hand, and a form that has adopted the shared field sections
      // (#2413 F4) renders a `Field`, which takes the id from `FIELD_BY_ATTR`
      // and leaves the page naming only the attribute. The workspace editor's
      // own assertion further down made exactly this move, for exactly this
      // reason.
      //
      // Accepting both is not a weakening: `attr="…"` is only a control if the
      // table declares that attribute, and the last test in this file asserts
      // the table's side -- the id AND the label key -- by name. Neither half
      // alone can see a page that names an attribute the table does not carry.
      const byHand = new RegExp(`id="(bu|ad)-${attr}"`)
      const fromTable = new RegExp(`attr="${attr}"`)
      assert.ok(
        byHand.test(src) || fromTable.test(src),
        `${name} has no ${attr} control: neither id="(bu|ad)-${attr}" nor attr="${attr}"`,
      )
    }
  }
})

test('the workspace editor seeds both booleans with ?? so a stored false survives', () => {
  // `||` would read a stored `false` as absent and substitute the column
  // default — which for plan-apply-enabled means offering to turn back on the
  // operation the operator just turned off.
  assert.match(
    page,
    /setEditPlanApplyEnabled\(workspace\.attributes\['plan-apply-enabled'\] \?\? true\)/,
  )
  assert.match(
    page,
    /setEditConfigureEnabled\(workspace\.attributes\['configure-enabled'\] \?\? false\)/,
  )
  for (const attr of ['plan-apply-enabled', 'configure-enabled']) {
    assert.ok(
      !new RegExp(`\\['${attr}'\\]\\s*\\|\\|`).test(page),
      `${attr} must not be seeded with ||, which loses a stored false`,
    )
  }
  // The rule form has the same hazard for the same reason.
  assert.match(autodiscovery, /a\['plan-apply-enabled'\] \?\? true/)
  assert.match(autodiscovery, /a\['configure-enabled'\] \?\? false/)
})

test('the config directory is sent as typed, so the server can refuse it', () => {
  // The server REFUSES a path carrying leading or trailing whitespace, a
  // leading or trailing slash, or `..` rather than normalising it — so
  // normalising here would hide a 422 the operator needs to read, and would
  // store something other than what they typed.
  assert.match(page, /'config-directory': editConfigDir,/)
  assert.ok(
    !/editConfigDir\.trim\(\)/.test(page),
    'the config directory must be sent as typed, so the server can refuse it',
  )
})

test('the read-only render has TWO states, and the empty one says "root"', () => {
  // Falling back to `/` the way `working-directory` does would be true but
  // illegible for a path whose being empty is a deliberate choice.
  assert.match(page, /t\('fields\.configDirectoryRoot'\)/)
  assert.ok(
    !/attrs\['config-directory'\] === null/.test(page),
    'the read no longer has a null state to test for',
  )
})

test('both operation booleans are offered on the workspace editor', () => {
  // The property is unchanged; where it is written down moved. Since #2253 the
  // editor renders from the shared field table, so the DOM id and the label key
  // live in `lib/workspace-fields.ts` and the page names only the attribute — the
  // literal `id="ws-plan-apply-enabled"` this used to match is now derived from
  // `FIELD_BY_ATTR`.
  //
  // Asserted in BOTH halves rather than one, which is what keeps it as strict
  // as the version it replaces: the page could name an attribute the table does
  // not declare, and the table could declare one no form renders. Neither half
  // alone can see that.
  for (const attr of ['plan-apply-enabled', 'configure-enabled']) {
    assert.match(
      page,
      new RegExp(`attr="${attr}"`),
      `${attr} is not rendered on the workspace editor`,
    )
    assert.match(
      fields,
      new RegExp(`attr: '${attr}'`),
      `${attr} is not declared in the shared field table`,
    )
  }
  assert.match(fields, /id: 'ws-plan-apply-enabled'/)
  assert.match(fields, /id: 'ws-configure-enabled'/)
  assert.match(fields, /'plan-apply-enabled': 'fields\.planApplyEnabled',/)
  assert.match(fields, /'configure-enabled': 'fields\.configureEnabled',/)
})

test('every surface blocks the all-false save the server refuses', () => {
  // A workspace with NO operation can never produce a run, so the server
  // refuses the combination that survives the write. Blocking it here is what
  // turns a 422-after-save into a sentence beside the controls.
  //
  // THREE operations since #2939, and the third term is required rather than
  // tolerated: a guard that stopped at two would block a Helm-only workspace,
  // which is a legitimate shape and the one that change exists to allow.
  // COUNTED, not merely present. Two of these three pages gate several
  // controls on the same flag, so `assert.match` is satisfied while one of
  // them has lost the guard — a presence check where an application check is
  // wanted. Found by mutating a single call site and watching this pass.
  const occurrences = (src: string, re: RegExp) => (src.match(re) ?? []).length

  // Matched by PROPERTY -- a `disabled=` expression that mentions the flag --
  // rather than by the exact expression. The count is what carries the weight
  // and is unchanged; what this survives is a control legitimately gaining a
  // SECOND reason to be disabled, which is what happened when the fleet form's
  // two apply buttons also started refusing an exclusion that matches nothing
  // (#2548). An exact-string count failed there while all three guards were
  // still in place -- a false negative that invites someone to delete the
  // assertion rather than read it.
  //
  // `[^}]*` is sound only while these expressions contain no nested braces,
  // which they do not; a call with an object argument inside `disabled={...}`
  // would need brace matching instead.
  const guarded = (src: string, flag: string) =>
    occurrences(src, new RegExp(`disabled=\\{[^}]*\\b${flag}\\b[^}]*\\}`, 'g'))

  // The expression is multi-line in the page, so the newline and indentation
  // between the assignment and the operands are matched rather than assumed.
  assert.match(
    page,
    /editHasNoOperations =\s*\n?\s*!editPlanApplyEnabled && !editConfigureEnabled && !editHelmEnabled/,
  )
  // One guarded control: Save. (Cancel must stay reachable — an operator who
  // ticked both off needs a way out that is not a save.)
  assert.equal(guarded(page, 'editHasNoOperations'), 1)

  assert.match(
    autodiscovery,
    /ruleHasNoOperations = !planApplyEnabled && !configureEnabled && !helmEnabled/,
  )
  // THREE guarded controls: the submit, the preview, and save-and-propagate.
  // A preview of a rule that cannot be saved is a plan for workspaces nobody
  // can create; propagation SAVES the rule before it propagates (#2621 item
  // 50), so a rule the server would refuse cannot be propagated either -- and
  // its dry run would describe a payload that is never going to be stored.
  assert.equal(guarded(autodiscovery, 'ruleHasNoOperations'), 3)

  // The fleet form blocks only BOTH explicitly false: turning plan/apply off
  // alone is legitimate across a set that already has configure on, and the
  // endpoint answers that against each matched row.
  // Multi-line in the page, and all THREE tri-states must read `'false'` --
  // `'keep'` on any one of them means the matched row keeps whatever it has,
  // so the combination cannot be known to be refused.
  assert.match(
    bulk,
    /uWouldLeaveNoOperations =\s*\n?\s*uPlanApplyEnabled === 'false' && uConfigureEnabled === 'false' && uHelmEnabled === 'false'/,
  )
  // THREE guarded controls: the dry-run preview, Apply, and Confirm apply.
  // Leaving any one unguarded is a path straight to the 422.
  assert.equal(guarded(bulk, 'uWouldLeaveNoOperations'), 3)
})

test('the inventory tab gate keys on configure-enabled, not on the path', () => {
  // THE regression this file exists for. `config-directory` is now present on
  // every workspace, so the old `dir != null` test opened the tab for all of
  // them; and an emptiness test on it would shut the tab for every workspace
  // whose configure operation runs at the root, which is the common case.
  assert.match(panel, /\['configure-enabled'\] === true/)
  // Anchored on the SUBSCRIPT, not on the bare attribute name: the module's own
  // docstring names `config-directory` to record why it is no longer the gate,
  // and a name-only matcher would be satisfied by that prose — the shape of
  // matcher that reports a gap as closed because a comment mentions it.
  assert.ok(
    !/\['config-directory'\]/.test(panel),
    'the gate must not READ config-directory — it is true for every workspace now',
  )
})

test('the inventory tab gate reads the workspace off the native prefix', () => {
  // `/api/tfe/v2` is engine-filtered to Terraform and drops these attributes,
  // so the compatibility prefix would answer 200 with the key missing — a gate
  // that silently never opens.
  assert.match(panel, /apiFetch\(`\/api\/v1\/workspaces\/\$\{workspaceId\}`\)/)
  assert.ok(
    !/\/api\/(tfe\/)?v2\//.test(panel),
    'the inventory panel must not reach the TFE compatibility surface',
  )
})

test('the retired inventory settings surface is gone', () => {
  for (const [name, src] of [
    ['page.tsx', page],
    ['inventory-panel.tsx', panel],
  ] as const) {
    assert.ok(!/inventory\/settings/.test(src), `${name} still calls the deleted route`)
    assert.ok(!/SettingsView/.test(src), `${name} still references the settings view`)
  }
  // Scoped to the panel: its `t` is bound to `workspaceDetail.inventory`, so a
  // bare `t('settings.…')` there reads a deleted key. The page has its own,
  // unrelated `workspaceDetail.settings` namespace for the Configuration card.
  assert.ok(
    !/\bt\(['"`]settings\./.test(panel),
    'the inventory panel still reads a deleted inventory.settings.* key',
  )
  assert.ok(
    !/\bnav\.settings\b|'settings'/.test(panel),
    "the inventory panel still offers a 'settings' sub-view",
  )
})
