#!/usr/bin/env node
/**
 * Assert that every message key the code asks for exists in every catalog.
 *
 * This is not what `check-i18n-completeness.mjs` does. That one checks key
 * *parity across locales* — every catalog holds the same set. Parity is
 * necessary and not sufficient: thirty-two locales holding the same wrong key
 * are indistinguishable from thirty-two holding the right one, because parity
 * has no view of what the components request. That gap shipped a namespace
 * typo (#1334) which every gate passed and which only a human opening the page
 * found, as a MISSING_MESSAGE thrown at render.
 *
 * So this walks the other direction: extract `useTranslations('ns')` +
 * `t('key')` pairs from the source, and resolve each against every catalog.
 * `t.rich('key')` counts too: it was invisible here until #2621, which is how
 * two keys this form asks for came to render as their own dotted names in the
 * UI, in every locale, with this gate green.
 *
 * It is deliberately conservative. Only statically-analysable literals are
 * checked — a key built at runtime (`t(\`status.${x}\`)`) is skipped rather
 * than guessed at, because a false failure here would train people to ignore
 * the gate, which is worse than the narrower coverage.
 */

import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'

const SRC = 'src'
const MESSAGES = 'messages'

function walk(dir, out = []) {
  for (const entry of readdirSync(dir)) {
    const p = join(dir, entry)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (p.endsWith('.tsx') || p.endsWith('.ts')) out.push(p)
  }
  return out
}

function resolve(obj, dotted) {
  let cur = obj
  for (const part of dotted.split('.')) {
    if (cur == null || typeof cur !== 'object' || !(part in cur)) return false
    cur = cur[part]
  }
  return typeof cur === 'string'
}

const catalogs = new Map()
for (const f of readdirSync(MESSAGES).filter((f) => f.endsWith('.json'))) {
  catalogs.set(f.replace(/\.json$/, ''), JSON.parse(readFileSync(join(MESSAGES, f), 'utf8')))
}

// en-GB is a deliberate spelling-delta subset: it carries only the strings that
// differ from American English. src/i18n/request.ts deep-merges `en` beneath
// every locale, so those absences are filled at runtime and are not a defect.
// Checking the file would therefore report thousands of intentional gaps.
//
// Excluding it costs nothing for the bug this gate exists to catch: a key filed
// under the wrong namespace is missing from the `en` base too, so it fails in
// all thirty-two of the remaining catalogs.
catalogs.delete('en-GB')
// A translator is `t` or any `tXxx` binding. The gate used to recognise only
// the literal name `t`, which left 310 call sites unchecked -- a module here
// commonly binds several namespaces and gives each its own alias (`tWs`,
// `tDetail`, `tCommon`). That is the extend-a-set class: the matcher was
// correct about everything it still looked at, and the set of translator names
// grew without it. `t[A-Z]` is what keeps an ordinary identifier out; `tab(`
// and `total(` are lowercase after the `t` and cannot match. The fixtures below
// assert both directions before the scan runs, so narrowing this fails loudly
// rather than quietly checking less.
const TRANSLATOR_CALL = /\bt(?:[A-Z][A-Za-z0-9]*)?(?:\.rich)?\(\s*['"]([^'"${}]+)['"]/g
const SCOPED_NS = /useTranslations\(\s*['"]([^'"]+)['"]\s*\)/g
const UNSCOPED_NS = /useTranslations\(\s*\)/

// Literal fixtures, asserted BEFORE the scan. A count over the tree cannot do
// this job: a module dropping its last aliased call is benign, a matcher losing
// the alias arm is not, and a per-form count cannot tell those apart.
function selfTest() {
  const matches = (s) => [...s.matchAll(new RegExp(TRANSLATOR_CALL.source, 'g'))].map((m) => m[1])
  const cases = [
    ["t('a.b')", ['a.b']],
    ['t.rich("a.b")', ['a.b']],
    ["tWs('a.b')", ['a.b']],
    ["tDetail('a.b')", ['a.b']],
    ["tWs.rich('a.b')", ['a.b']],
    // Must NOT match: an ordinary identifier that merely starts with `t`.
    ["tab('a.b')", []],
    ["total('a.b')", []],
    ["format('a.b')", []],
    // Must NOT match: a key built at run time stays out, as it always has.
    ['t(`status.${x}`)', []],
  ]
  for (const [input, want] of cases) {
    const got = matches(input)
    if (JSON.stringify(got) !== JSON.stringify(want)) {
      console.error(
        `\nFAIL — the translator matcher is wrong before it has scanned anything.` +
          `\n  input:    ${input}\n  expected: ${JSON.stringify(want)}\n  got:      ${JSON.stringify(got)}\n`
      )
      process.exit(1)
    }
  }
  // The root arm: a bare `useTranslations()` is scoped to the root, so its keys
  // are whole paths. Without this the widened matcher reports every such key as
  // unresolvable -- four of them on this tree, all correct.
  if (!UNSCOPED_NS.test('const tRoot = useTranslations()')) {
    console.error('\nFAIL — an unscoped useTranslations() is not recognised.\n')
    process.exit(1)
  }
  if (UNSCOPED_NS.test("useTranslations('workspaceDetail')")) {
    console.error('\nFAIL — a scoped useTranslations() is being read as unscoped.\n')
    process.exit(1)
  }
}
selfTest()

const requested = []
for (const file of walk(SRC)) {
  const src = readFileSync(file, 'utf8')
  // A module commonly binds several namespaces; take them all and try each.
  const namespaces = [...src.matchAll(new RegExp(SCOPED_NS.source, 'g'))].map((m) => m[1])
  // '' is the ROOT namespace, which is what a bare useTranslations() binds.
  if (UNSCOPED_NS.test(src)) namespaces.push('')
  if (namespaces.length === 0) continue
  for (const m of src.matchAll(new RegExp(TRANSLATOR_CALL.source, 'g'))) {
    requested.push({ file, key: m[1], namespaces })
  }
}

const failures = []
for (const { file, key, namespaces } of requested) {
  for (const [locale, catalog] of catalogs) {
    // A key is satisfied if it resolves under ANY namespace the module uses.
    // A root-scoped key joins with no dot: `${''}.${key}` is `.key`, which
    // resolves under nothing and would report every one of them as missing.
    const ok = namespaces.some((ns) => resolve(catalog, ns ? `${ns}.${key}` : key))
    if (!ok) failures.push(`${locale}: ${namespaces.map((n) => n || '<root>').join('|')}.${key}  (${file})`)
  }
}

const checked = requested.length
if (failures.length) {
  console.error(`\nFAIL — ${failures.length} requested key(s) do not resolve:\n`)
  for (const f of failures.slice(0, 40)) console.error('  ' + f)
  if (failures.length > 40) console.error(`  ... and ${failures.length - 40} more`)
  console.error('\nA key the code asks for is missing, or is filed under the wrong namespace.\n')
  process.exit(1)
}

console.log(
  `\nPASS — ${checked} requested key(s) resolve in all ${catalogs.size} catalogs.`
)
