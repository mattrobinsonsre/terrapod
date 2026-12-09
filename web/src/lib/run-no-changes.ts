// A zero-change plan lands in `applied` with no apply (#2761); only an explicit `has-changes: false` reads "No changes".
//
// The workspaces LIST pill stays green "Applied" by design: its one producer,
// `tfe_v2._workspace_json`, gives `latest-run` no `has-changes`, so that surface
// cannot tell -- widening it would be an API addition, not a display fix.

import { runStatusChipClass } from './workspace-status.ts'

/** The attributes this reads. Structural, so either page's run satisfies it. */
export interface NoChangesInput {
  status: string
  'has-changes'?: boolean | null
  'plan-only'?: boolean | null
}

export function isNoChangesRun(run: NoChangesInput): boolean {
  return run.status === 'applied' && run['has-changes'] === false && !run['plan-only']
}

// The finished grey, as for canceled/discarded: nothing ran, so nothing green.
const NO_CHANGES_CHIP = 'bg-slate-700 text-slate-400'

/** The chip classes for a run: neutral for a no-changes run, else by status. */
export function runChipClass(run: NoChangesInput): string {
  return isNoChangesRun(run) ? NO_CHANGES_CHIP : runStatusChipClass(run.status)
}
