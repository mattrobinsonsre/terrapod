'use client'

/**
 * Which run events post to a workspace's Slack channel (#2865).
 *
 * A mode select plus four checkboxes, rather than four checkboxes alone,
 * because the setting is a TRI-STATE and `lib/slack-triggers.ts` records why:
 * `null` inherits the deployment default and `[]` posts nothing, and a bare set
 * of checkboxes says both of those with the same empty box.
 *
 * ONE editor for all four surfaces -- workspace create, the Configuration tab,
 * the autodiscovery rule template and bulk update -- because the control is
 * identical on each: every one of them sets a CONCRETE value for this
 * attribute, which is the test `dynamic-inventory-field.tsx` applies. Bulk
 * update's extra state is "leave unchanged", and that is carried by the
 * `uSet*` opt-in checkbox OUTSIDE this component, exactly as it is for the
 * labels, var-files and audience editors -- so composing there costs nothing
 * and the three states this editor owns keep the same meaning on all four.
 *
 * The valid set is fixed at four, so these are checkboxes and not a free-text
 * list: the API refuses anything outside `SLACK_TRIGGERS` with a 422, and a
 * textarea would make that refusal the operator's problem to discover.
 */

import { useTranslations } from 'next-intl'
import {
  SLACK_TRIGGERS,
  normaliseTriggers,
  triggersMode,
  withTrigger,
  type SlackTrigger,
} from '@/lib/slack-triggers'

/**
 * One event's label.
 *
 * Every key spelled LITERALLY, never `t(LABEL[trigger])`. `i18n:check`
 * verifies that every REQUESTED key resolves in all 32 catalogues by reading
 * the call sites, so a computed key is invisible to it and a missing
 * translation would reach an operator as a raw dotted key instead of failing
 * the build. `dynamic-inventory-field.tsx` records the same decision, and it
 * read better as a map there too.
 */
function EventLabel({ trigger }: { trigger: SlackTrigger }) {
  const t = useTranslations('workspaceDetail')
  if (trigger === 'run:needs_attention') return <>{t('slack.events.needsAttention')}</>
  if (trigger === 'run:errored') return <>{t('slack.events.errored')}</>
  if (trigger === 'run:drift_detected') return <>{t('slack.events.driftDetected')}</>
  return <>{t('slack.events.completed')}</>
}

export function SlackTriggersEditor({
  value,
  onChange,
  disabled,
  idPrefix = 'ws-slack-triggers',
}: {
  /** The stored value: `null`/absent to inherit, else the chosen list. */
  value: unknown
  onChange: (next: SlackTrigger[] | null) => void
  disabled?: boolean
  /**
   * Namespaces the checkbox ids so two surfaces can render the editor on one
   * page without colliding. Defaults to the `FIELDS` id, so the workspace
   * forms keep the one locator a `FieldSpec.id` exists to give them.
   */
  idPrefix?: string
}) {
  const t = useTranslations('workspaceDetail')
  const mode = triggersMode(value)
  const chosen = normaliseTriggers(value) ?? []

  return (
    <div className="mt-1 space-y-2 min-w-0">
      <select
        id={idPrefix}
        data-testid={idPrefix}
        value={mode}
        disabled={disabled}
        // `null` on the way back to inherit, and the EMPTY LIST on the way to
        // choose -- not the four. Seeding all four would make switching the
        // select a silent write of "all of them, on purpose", which the API
        // and the read surface deliberately tell apart from "all of them, by
        // default": `_effective_slack` reports an inherited full set as `null`
        // precisely so a client can distinguish the two.
        onChange={(e) => onChange(e.target.value === 'inherit' ? null : [])}
        className="w-full sm:w-96 px-3 py-2 text-sm border border-slate-600 rounded bg-slate-700 text-slate-100 focus:outline-none focus:ring-1 focus:ring-brand-500 disabled:opacity-50 disabled:cursor-not-allowed"
      >
        <option value="inherit">{t('slack.triggersInherit')}</option>
        <option value="choose">{t('slack.triggersChoose')}</option>
      </select>

      {mode === 'choose' && (
        <>
          {/* A fieldset so the group has one accessible name for the four
              boxes. `min-w-0` is not decoration: a fieldset defaults to
              `min-inline-size: min-content` and will not shrink below its
              content at phone width, which is the single CSS line behind a
              horizontal-scroll defect this repo has already met. */}
          <fieldset className="min-w-0 border-0 p-0 m-0" disabled={disabled}>
            <legend className="sr-only">{t('slack.triggers')}</legend>
            <div className="space-y-1">
              {SLACK_TRIGGERS.map((trigger) => (
                <label
                  key={trigger}
                  className="flex items-center gap-2 min-h-11 sm:min-h-0 text-sm text-slate-200"
                >
                  <input
                    type="checkbox"
                    id={`${idPrefix}-${trigger.replace(':', '-').replace(/_/g, '-')}`}
                    data-testid={`${idPrefix}-${trigger.replace(':', '-').replace(/_/g, '-')}`}
                    checked={chosen.includes(trigger)}
                    onChange={(e) => onChange(withTrigger(value, trigger, e.target.checked))}
                    className="rounded border-slate-600 bg-slate-700 text-brand-600 focus:ring-brand-500 disabled:opacity-50 disabled:cursor-not-allowed"
                  />
                  <EventLabel trigger={trigger} />
                </label>
              ))}
            </div>
          </fieldset>
          {chosen.length === 0 && (
            <p className="text-xs text-amber-300" data-testid={`${idPrefix}-none`}>
              {t('slack.triggersNone')}
            </p>
          )}
          {/* Shown exactly when `Applied` is EXCLUDED, which is the one moment
              the reassurance is load-bearing: excluding it is the commonest
              narrowing (on an auto-applying workspace every merge applies, so
              it is noise), and the obvious fear is that an approver stops
              hearing how their own run ended. They do not -- where an approval
              was posted the result still threads under it, and only the
              STANDALONE post is suppressed. Surfaced here rather than left in
              the docs because this checkbox is where the question is asked. */}
          {chosen.length > 0 && !chosen.includes('run:completed') && (
            <p className="text-xs text-slate-400" data-testid={`${idPrefix}-approval-note`}>
              {t('slack.triggersApprovalNote')}
            </p>
          )}
        </>
      )}
    </div>
  )
}
