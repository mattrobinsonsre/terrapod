import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

import { RUN_STATUSES, runStatusChipClass } from '../src/lib/workspace-status.ts'
import { isNoChangesRun, runChipClass } from '../src/lib/run-no-changes.ts'

// A zero-change run stays `applied`; only its label and chip change (#2761).

test('an applied, non-plan-only run with has-changes false is a no-changes run', () => {
  assert.equal(isNoChangesRun({ status: 'applied', 'has-changes': false, 'plan-only': false }), true)
})

test('a run that omits plan-only is not plan-only', () => {
  assert.equal(isNoChangesRun({ status: 'applied', 'has-changes': false }), true)
})

test('an applied run with changes keeps reading as applied', () => {
  assert.equal(isNoChangesRun({ status: 'applied', 'has-changes': true, 'plan-only': false }), false)
})

test('an applied run whose has-changes is unknown keeps reading as applied', () => {
  assert.equal(isNoChangesRun({ status: 'applied' }), false)
  assert.equal(isNoChangesRun({ status: 'applied', 'has-changes': undefined }), false)
  assert.equal(isNoChangesRun({ status: 'applied', 'has-changes': null }), false)
})

test('a plan-only run is never a no-changes run', () => {
  assert.equal(isNoChangesRun({ status: 'applied', 'has-changes': false, 'plan-only': true }), false)
})

test('a planned run with no changes is left to the Changes card', () => {
  assert.equal(isNoChangesRun({ status: 'planned', 'has-changes': false, 'plan-only': false }), false)
})

test('no status other than applied reads as no changes, whatever has-changes says', () => {
  const wrong: string[] = []
  for (const s of RUN_STATUSES) {
    if (s.filter === 'applied') continue
    for (const hc of [false, true, null, undefined]) {
      if (isNoChangesRun({ status: s.filter, 'has-changes': hc, 'plan-only': false })) {
        wrong.push(`${s.filter}/${String(hc)}`)
      }
    }
  }
  assert.deepEqual(wrong, [])
})

test('a no-changes run gets a neutral chip, not the green applied one', () => {
  const none = runChipClass({ status: 'applied', 'has-changes': false, 'plan-only': false })
  // The exact value, tied to the one producer -- the finished grey canceled and
  // discarded already carry -- so a palette change there has to carry here. The
  // `notEqual` this replaces constrained one wrong value out of all of them, so a
  // red or an amber chip satisfied it.
  assert.equal(none, runStatusChipClass('canceled'))
  // What an equality cannot say, being relative: never green, whatever
  // `canceled` becomes.
  assert.doesNotMatch(none, /green/)
})

test('every other run keeps the chip its status already had', () => {
  for (const s of RUN_STATUSES) {
    assert.equal(runChipClass({ status: s.filter, 'has-changes': true }), runStatusChipClass(s.filter), s.filter)
  }
  assert.equal(
    runChipClass({ status: 'applied', 'has-changes': false, 'plan-only': true }),
    runStatusChipClass('applied'),
  )
})

// Both pages must label the run chip through the helper, with the existing key.
const RUN_PAGE = readFileSync('src/app/workspaces/[id]/runs/[runId]/page.tsx', 'utf8')
const WORKSPACE_PAGE = readFileSync('src/app/workspaces/[id]/page.tsx', 'utf8')

test('the run page header chip is labelled and coloured through the helper', () => {
  assert.match(RUN_PAGE, /runChipClass\(attrs\)/)
  assert.match(RUN_PAGE, /isNoChangesRun\(attrs\)\s*\?\s*t\('changes\.noChanges'\)/)
  assert.doesNotMatch(RUN_PAGE, /runStatusChipClass\(attrs\.status\)/)
})

test('the Runs tab rows are labelled and coloured through the helper', () => {
  assert.doesNotMatch(WORKSPACE_PAGE, /runStatusLabel\(run\.attributes\.status\)/)
  assert.doesNotMatch(WORKSPACE_PAGE, /runStatusChipClass\(run\.attributes\.status\)/)
  assert.match(WORKSPACE_PAGE, /runChipClass\(run\.attributes\)/)
  assert.match(WORKSPACE_PAGE, /isNoChangesRun\(run\)\s*\?\s*tRun\('changes\.noChanges'\)/)
})

test('the run page activity header decides No changes through the helper', () => {
  assert.match(RUN_PAGE, /isNoChangesRun\(\{ status, 'has-changes': hasChanges, 'plan-only': planOnly \}\)/)
  assert.doesNotMatch(RUN_PAGE, /hasChanges === false/)
})
