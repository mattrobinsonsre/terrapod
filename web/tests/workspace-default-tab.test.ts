// The workspace page opens on Runs, and Runs leads the tab strip.
//
// Runs is by a long way the most-visited view on that page, so it is both the
// default and the first tab. Those are two separate pieces of data — a literal
// in the `?tab=` resolution, and a position in the `tabGroups` array — and a
// strip whose first tab is not the one the page opens on reads as a bug rather
// than as a choice. So the page keeps ONE producer, `DEFAULT_TAB`, and this
// file asserts the strip agrees with it, derived from the array's own order
// rather than from a value written down here.
//
// It also pins the half that is easy to lose while moving the default around:
// an explicit `?tab=runs` must still select Runs. Two clauses can redirect a
// requested tab (a Terraform-only view on a Pulumi workspace, and Inventory on
// a workspace with none), and if the default ever landed inside one of them the
// page could never show it at all. That is asserted as a property of whatever
// `DEFAULT_TAB` happens to be, not of the string `runs`.
//
// Run with: npm run test:unit   (node:test, no test framework dependency)

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const PAGE = 'src/app/workspaces/[id]/page.tsx'
const page = readFileSync(PAGE, 'utf8')

/** The one producer of "which tab does this page open on". */
function defaultTab(): string {
  const m = page.match(/^const DEFAULT_TAB: Tab = '([a-z-]+)'$/m)
  assert.ok(m, `no DEFAULT_TAB in ${PAGE} — has it been renamed or inlined?`)
  return m[1]
}

/** The tab-strip groups, in the order the strip renders them. */
function groupKeys(): string[] {
  const block = page.match(/const tabGroups: \{[^\n]*\n([\s\S]*?)\n  \] as /)
  assert.ok(block, `no tabGroups array in ${PAGE} — has it been renamed?`)
  const keys = [...block[1].matchAll(/^\s*\{ key: '([a-z-]+)'/gm)].map((m) => m[1])
  assert.ok(keys.length > 5, `only ${keys.length} tab groups matched — the matcher has stopped matching`)
  return keys
}

/**
 * The names in a tab `Set` literal. Both declaration forms in the page are
 * admitted (`Set<string> = new Set([...])` and `Set<Tab> = new Set<Tab>([...])`)
 * — reading only one is how this matcher silently stopped matching once.
 */
function tabSet(name: string): string[] {
  const m = page.match(new RegExp(`const ${name}: Set<[A-Za-z]+> = new Set(?:<Tab>)?\\(\\[([^\\]]*)\\]\\)`))
  assert.ok(m, `no ${name} in ${PAGE} — has it been renamed?`)
  const names = [...m[1].matchAll(/'([a-z-]+)'/g)].map((x) => x[1])
  assert.ok(names.length > 0, `${name} parsed as empty — the matcher has stopped matching`)
  return names
}

/** The expression that can redirect a requested tab to the default. */
function redirectClause(): string {
  const m = page.match(/const activeTab: Tab =([\s\S]*?)\n      : requestedTab\n/)
  assert.ok(m, `no activeTab resolution in ${PAGE} — has it been restructured?`)
  return m[1]
}

test('the page opens on Runs', () => {
  assert.equal(defaultTab(), 'runs')
})

test('the tab strip leads with the default tab', () => {
  // Derived from the array, so the two cannot drift apart whichever tab the
  // default becomes.
  assert.equal(groupKeys()[0], defaultTab())
})

test('the default tab is one the page will actually serve', () => {
  assert.ok(
    tabSet('VALID_TABS').includes(defaultTab()),
    `the default tab ${defaultTab()} is not a valid ?tab= value`,
  )
  // A `?tab=` naming the default must not be redirected away from it, or the
  // page could never show the view it opens on.
  assert.ok(
    !tabSet('TERRAFORM_ONLY_TABS').includes(defaultTab()),
    'the default tab is Terraform-only, so a Pulumi workspace could never show it',
  )
})

test('an explicitly requested default tab is passed through, not redirected', () => {
  const clause = redirectClause()
  const redirected = [...clause.matchAll(/requestedTab === '([a-z-]+)'/g)].map((m) => m[1])
  assert.ok(redirected.length > 0, 'no requestedTab comparison found — the matcher has stopped matching')
  assert.ok(
    !redirected.includes(defaultTab()),
    `the redirect clause names ${defaultTab()}, which is the default tab: ?tab=${defaultTab()} would not select it`,
  )
})

test('the default is read from the one constant, never written again as a literal', () => {
  // The bare-URL default, the unknown-`?tab=` fallback and the unavailable-view
  // fallback are three sites; a literal in any of them is a second producer.
  const reads = [...page.matchAll(/DEFAULT_TAB/g)].length
  assert.ok(reads >= 4, `DEFAULT_TAB is read ${reads - 1} times besides its declaration, expected 3`)
  assert.ok(
    !/searchParams\.get\('tab'\) \|\| '/.test(page),
    'the bare-URL default is a literal rather than DEFAULT_TAB',
  )
  assert.ok(
    /\n      \? DEFAULT_TAB\n/.test(page),
    'the unavailable-view fallback is a literal rather than DEFAULT_TAB',
  )
})
