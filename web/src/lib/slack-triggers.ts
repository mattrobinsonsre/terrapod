/**
 * Which run events reach a workspace's Slack channel (#2865).
 *
 * In `lib/` rather than beside the control for the reason `dynamic-inventory.ts`
 * is: the runner is bare `node --test` with no transpiler, so it can import a
 * `.ts` and not a `.tsx`. The real logic here is the TRI-STATE -- `null`
 * inherits, `[]` posts nothing, a list is that list -- and leaving it inside
 * JSX would make it untestable.
 *
 * THE TRI-STATE IS THE WHOLE POINT, and it is why this is not a plain list
 * control. `slack_triggers` is nullable where `slack_channel` carries its
 * inherit marker in-band, because `[]` is a meaningful thing to say about a
 * list and so cannot double as "unset" -- the `configure_parallelism` shape.
 * So a control offering only a set of checkboxes could express "post nothing"
 * and "inherit the deployment default" with the same empty box, and those are
 * different settings: one is a decision and the other is the absence of one.
 *
 * `undefined` folds to `null` rather than being a fourth state. The create
 * form seeds nothing for this attribute (its column default IS null), and
 * `toAttributes` drops `undefined`, so an untouched form sends no key at all
 * and the API applies its own default. Reading absent as "inherit" is therefore
 * what the form is actually about to create.
 */

/**
 * The four events, in the order the UI lists them.
 *
 * Mirrors `SLACK_TRIGGERS` in `services/terrapod/config.py`, which the API
 * validates against -- a value outside it is refused with a 422 naming the
 * valid set, so offering one as a checkbox would be offering a guaranteed
 * refusal. The ORDER is this file's own and is the order
 * `docs/slack-integration.md` introduces them in: the two that need a person
 * first, then the two that report.
 */
export const SLACK_TRIGGERS = [
  'run:needs_attention',
  'run:errored',
  'run:drift_detected',
  'run:completed',
] as const

export type SlackTrigger = (typeof SLACK_TRIGGERS)[number]

/** Whether a stored value is one of the four. */
export function isSlackTrigger(v: unknown): v is SlackTrigger {
  return typeof v === 'string' && (SLACK_TRIGGERS as readonly string[]).includes(v)
}

/**
 * The stored value, narrowed: `null` for inherit, else the recognised subset.
 *
 * Unrecognised entries are DROPPED rather than refused. This reads a value the
 * server has already validated, so an unknown one means the server knows a
 * trigger this build does not -- a runner/UI skew -- and the honest rendering
 * of that is the four this build understands, not a crash. It is also why the
 * editor writes the whole set it rendered: see `withTrigger`.
 */
export function normaliseTriggers(raw: unknown): SlackTrigger[] | null {
  if (raw === null || raw === undefined) return null
  if (!Array.isArray(raw)) return null
  const seen: SlackTrigger[] = []
  for (const t of raw) {
    if (isSlackTrigger(t) && !seen.includes(t)) seen.push(t)
  }
  return seen
}

/** Which of the two modes a stored value is in. */
export type TriggersMode = 'inherit' | 'choose'

export function triggersMode(raw: unknown): TriggersMode {
  return normaliseTriggers(raw) === null ? 'inherit' : 'choose'
}

/**
 * The value after ticking or clearing one box, in `SLACK_TRIGGERS` order.
 *
 * Rebuilt by FILTERING the canonical order rather than by appending, so the
 * list the API stores does not depend on the order an operator happened to
 * click. A Terraform provider reads this value back, and a set that round-trips
 * in a different order than it was written reads as drift on the next plan.
 *
 * From `inherit`, ticking a box starts an explicit list containing just it --
 * never the four minus one, which would silently turn "take the default" into
 * "all of them except this", a different and much broader statement.
 */
export function withTrigger(
  raw: unknown,
  trigger: SlackTrigger,
  on: boolean,
): SlackTrigger[] {
  const current = normaliseTriggers(raw) ?? []
  const next = new Set(current)
  if (on) next.add(trigger)
  else next.delete(trigger)
  return SLACK_TRIGGERS.filter((t) => next.has(t))
}
