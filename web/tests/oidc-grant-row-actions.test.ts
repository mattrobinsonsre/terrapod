// Every row action reaches BOTH renders of the grant list, and the edit payload
// carries only what the API's PATCH accepts (#2782).
//
// Two defects this exists for, each invisible to the other kind of check:
//
//  1. THE DUAL RENDER. The page draws each grant twice -- a `hidden md:block`
//     table and a `MobileCardList` -- and both are in the DOM at every width. An
//     action added to one and forgotten in the other renders perfectly on the
//     developer's desktop and is simply absent on a phone, with every desktop
//     test passing. The set of actions is DERIVED from the handlers the page
//     defines, so a fifth one is covered the day it is written rather than when
//     somebody remembers this file.
//
//  2. A CONTROL THAT DOES NOTHING. `PATCH /oidc-grants/{id}` applies only
//     the attributes the caller sent, and it does not read `name` at all. Sending
//     one would be ignored silently, so the form shows the name read-only and the
//     edit payload omits it. A `name` in that payload is the flag-nothing-reads
//     shape: it type-checks, it serialises, the request succeeds, and the field
//     the operator edited is discarded.
//
// Run with: npm run test:unit

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const PAGE = fileURLToPath(
  new URL('../src/app/admin/oidc-grants/page.tsx', import.meta.url),
)

/** Row-action handlers, derived from what the page defines rather than listed. */
function rowActionHandlers(src: string): string[] {
  // `handleSubmit` is the form's, not a row's -- it takes a FormEvent, where every
  // row action takes the grant. Discriminating on the parameter type is what keeps
  // this derived: a new row action is picked up, and a new form handler is not.
  const found = [...src.matchAll(/function (handle[A-Z]\w*)\(p: Grant\)/g)]
  return found.map((m) => m[1]).sort()
}

/** The slice of the page that draws the desktop table, and the one that draws cards. */
function renders(src: string): { table: string; cards: string } {
  const tableAt = src.indexOf('hidden md:block')
  const cardsAt = src.indexOf('<MobileCardList')
  assert.ok(tableAt !== -1, 'no `hidden md:block` table render found')
  assert.ok(cardsAt > tableAt, 'no <MobileCardList> render found after the table')
  return { table: src.slice(tableAt, cardsAt), cards: src.slice(cardsAt) }
}

/** The attribute literal the EDIT branch sends. */
function editAttributes(src: string): string {
  const at = src.indexOf('const attributes = editing')
  assert.ok(at !== -1, 'the create/edit payload ternary was not found')
  const open = src.indexOf('{', at)
  // Brace-match, because the object contains nested braces and a regex cannot read
  // depth -- the recorded trap from the ICU and JSX scanners.
  let depth = 0
  for (let i = open; i < src.length; i++) {
    if (src[i] === '{') depth++
    else if (src[i] === '}') {
      depth--
      if (depth === 0) return src.slice(open, i + 1)
    }
  }
  throw new Error('unbalanced braces in the edit payload')
}

// --- fixtures asserted BEFORE the scan, so narrowing a matcher fails by name
// --- rather than quietly shrinking what is checked.
test('the matchers are not vacuous', () => {
  const fixture = `
    async function handleSubmit(e: React.FormEvent) {}
    function handleEdit(p: Grant) {}
    async function handleToggle(p: Grant) {}
  `
  assert.deepEqual(rowActionHandlers(fixture), ['handleEdit', 'handleToggle'])
  assert.ok(!rowActionHandlers(fixture).includes('handleSubmit'))

  const payload = 'const attributes = editing ? { issuer, description } : { name, issuer }'
  assert.equal(editAttributes(payload), '{ issuer, description }')
})

test('every row action is offered in BOTH renders', () => {
  const src = readFileSync(PAGE, 'utf8')
  const handlers = rowActionHandlers(src)
  // A floor, so a matcher that stops matching fails instead of passing on nothing.
  assert.ok(handlers.length >= 3, `expected at least 3 row actions, found ${handlers.length}`)
  assert.ok(handlers.includes('handleEdit'), 'the page offers no edit action')

  const { table, cards } = renders(src)
  for (const h of handlers) {
    assert.ok(table.includes(`${h}(p)`), `${h} is missing from the desktop table`)
    assert.ok(cards.includes(`${h}(p)`), `${h} is missing from the phone cards`)
  }
})

test('the edit payload omits name, which PATCH does not accept', () => {
  const src = readFileSync(PAGE, 'utf8')
  const attrs = editAttributes(src)
  assert.ok(!/\bname\b/.test(attrs), `the edit payload sends a name: ${attrs}`)
  // The control: the attributes it DOES send, so this cannot pass by sending nothing.
  // Matched as they are WRITTEN -- `issuer`/`description` are shorthand, `conditions:`
  // and `roles:` are keyed. A bare `roles` would also match the `rolesText` the value is
  // built from, so the key could be dropped entirely and this would still pass.
  for (const sent of ['issuer,', 'conditions:', 'roles:', 'description,']) {
    assert.ok(attrs.includes(sent), `the edit payload drops ${sent}`)
  }
})
