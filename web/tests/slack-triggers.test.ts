/**
 * The Slack trigger tri-state (#2865).
 *
 * The property under test is that THREE states stay tellable apart: `null`
 * inherits the deployment default, `[]` posts nothing, and a list is that
 * list. A control that collapsed any two of them would look identical on
 * screen and silently change what a workspace does -- the editor's whole
 * reason for having a mode select rather than four bare checkboxes.
 *
 * The last test is a CROSS-LANGUAGE contract: the four events are declared in
 * `services/terrapod/config.py` and validated there, so a value the UI offers
 * that the API does not know is a guaranteed 422 the operator discovers by
 * being refused. Read out of the Python as text rather than restated here,
 * because a restatement is a second copy to drift.
 *
 * Run with: npm run test:unit
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import path from 'node:path'
import {
  SLACK_TRIGGERS,
  isSlackTrigger,
  normaliseTriggers,
  triggersMode,
  withTrigger,
} from '../src/lib/slack-triggers.ts'

describe('normaliseTriggers', () => {
  it('reads both absent forms as inherit, not as an empty choice', () => {
    // THE distinction. `undefined` is what the create form holds for an
    // untouched field and `null` is what the API stores for "inherit", and
    // reading either as `[]` would render a workspace that posts all four
    // events as one that posts none.
    assert.equal(normaliseTriggers(null), null)
    assert.equal(normaliseTriggers(undefined), null)
  })

  it('keeps an explicit empty list as an empty list', () => {
    // The other side of the same distinction: `[]` is a decision, so it must
    // NOT fold back to `null`. Round-tripping it as inherit would quietly
    // re-enable a channel the operator silenced.
    assert.deepEqual(normaliseTriggers([]), [])
  })

  it('drops an unrecognised entry rather than throwing', () => {
    // A value the server knows and this build does not is a skew, and the
    // honest rendering of a skew is the subset this build understands.
    assert.deepEqual(normaliseTriggers(['run:errored', 'run:invented']), ['run:errored'])
  })

  it('dedupes, because the API dedupes and the checkboxes cannot show a repeat', () => {
    assert.deepEqual(normaliseTriggers(['run:errored', 'run:errored']), ['run:errored'])
  })

  it('reads a non-list as inherit rather than coercing it', () => {
    for (const bad of ['run:errored', 42, true, {}]) {
      assert.equal(normaliseTriggers(bad), null, `${JSON.stringify(bad)} was not refused`)
    }
  })
})

describe('triggersMode', () => {
  it('is inherit only for the absent forms', () => {
    assert.equal(triggersMode(null), 'inherit')
    assert.equal(triggersMode(undefined), 'inherit')
    assert.equal(triggersMode([]), 'choose')
    assert.equal(triggersMode(['run:errored']), 'choose')
  })
})

describe('withTrigger', () => {
  it('starts an explicit list with JUST the ticked event, never the four minus one', () => {
    // From `inherit`, seeding all four and removing one would turn "take the
    // deployment default" into "everything except this" -- a different and much
    // broader statement than the operator made by ticking one box.
    assert.deepEqual(withTrigger(null, 'run:errored', true), ['run:errored'])
  })

  it('returns the canonical order whatever order the boxes were clicked', () => {
    // A Terraform provider reads this value back, so a set that round-trips in
    // a different order than it was written reads as drift on the next plan.
    const clickedBackwards = withTrigger(
      withTrigger(null, 'run:completed', true),
      'run:needs_attention',
      true,
    )
    assert.deepEqual(clickedBackwards, ['run:needs_attention', 'run:completed'])
    assert.deepEqual(
      clickedBackwards,
      SLACK_TRIGGERS.filter((t) => clickedBackwards.includes(t)),
      'the result is not in SLACK_TRIGGERS order',
    )
  })

  it('unticking the last one gives the empty list, not inherit', () => {
    // The transition the editor warns about, and the one that must not fold:
    // `[]` posts nothing, where `null` would resume the deployment default.
    const emptied = withTrigger(['run:errored'], 'run:errored', false)
    assert.deepEqual(emptied, [])
    assert.notEqual(emptied, null)
  })

  it('is idempotent, so a re-render cannot change the value', () => {
    const once = withTrigger(['run:errored'], 'run:completed', true)
    assert.deepEqual(withTrigger(once, 'run:completed', true), once)
  })
})

describe('isSlackTrigger', () => {
  it('accepts the four and refuses anything else', () => {
    for (const t of SLACK_TRIGGERS) assert.ok(isSlackTrigger(t), `${t} was refused`)
    for (const bad of ['run:planned', '', null, undefined, 1]) {
      assert.ok(!isSlackTrigger(bad), `${JSON.stringify(bad)} was accepted`)
    }
  })
})

describe('the UI and the API agree on which four events exist', () => {
  it('matches SLACK_TRIGGERS in services/terrapod/config.py', () => {
    const here = path.dirname(fileURLToPath(import.meta.url))
    const config = readFileSync(
      path.join(here, '..', '..', 'services', 'terrapod', 'config.py'),
      'utf8',
    )
    const block = config.match(/^SLACK_TRIGGERS = frozenset\(\s*\{([^}]*)\}/m)
    assert.ok(
      block,
      'SLACK_TRIGGERS not found in config.py — this gate reads it by shape, so ' +
        'update the matcher rather than deleting the assertion',
    )
    const fromApi = [...block[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]).sort()
    // A floor, so a changed declaration shape cannot make the comparison pass
    // on an empty set — the way this whole class of gate stops meaning anything.
    assert.equal(fromApi.length, 4, `parsed ${fromApi.length} triggers out of config.py`)
    assert.deepEqual(
      [...SLACK_TRIGGERS].sort(),
      fromApi,
      'the UI offers a different event set from the one the API validates against, ' +
        'so a checkbox here is either a guaranteed 422 or a setting nobody can reach',
    )
  })
})
