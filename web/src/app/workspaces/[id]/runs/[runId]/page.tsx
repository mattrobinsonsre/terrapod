'use client'

import { Suspense, useEffect, useLayoutEffect, useState, useCallback, useMemo, useRef } from 'react'
import { useRouter, useParams, useSearchParams } from 'next/navigation'
import { useLocale, useTranslations } from 'next-intl'
import dynamic from 'next/dynamic'
import Link from 'next/link'
import Convert from 'ansi-to-html'
import NavBar from '@/components/nav-bar'
import { PageHeader } from '@/components/page-header'
import { ConnectionStatus } from '@/components/connection-status'
import { LoadingSpinner } from '@/components/loading-spinner'
import { ErrorBanner } from '@/components/error-banner'
import { PlanAiSummary } from '@/components/plan-ai-summary'
import { ResourceUsage, parseMemoryToBytes, humanBytes } from '@/components/resource-usage'
import { SecurityPanel } from '@/components/security-panel'
import { HostsPanel } from '@/components/hosts-panel'
import { AIPolicyPanel } from '@/components/ai-policy-panel'
import { getAuthState } from '@/lib/auth'
import { useConfirm } from '@/lib/use-confirm'
import { apiFetch } from '@/lib/api'
import { useRunEvents } from '@/lib/use-run-events'
import { useIsTouch } from '@/lib/use-media-query'
import { createLogFollower, type LogFollower } from '@/lib/log-follower'
import { useFormat } from '@/lib/format'
import { logPaneHeightPx } from '@/lib/log-pane-height'
import { parsePlanLogIndex, type PlanEntryAction } from '@/lib/plan-log-index'
import { filterHostLog, parseHostLog, pickerHostList, stripHostTags } from '@/lib/host-log'
import { hostStatusKey } from '@/lib/host-status'
import { ArrowDownToLine, RefreshCw, Download, Palette } from 'lucide-react'

import {
  DEFAULT_ENGINE,
  PHASE_STATUSES,
  engineWord,
  phaseKey,
  vocabularyFor,
} from '@/lib/phase-vocabulary'
import { gateOf, holdActivityKey, phaseOf, type Gate } from '@/lib/run-hold'
import { RUN_TIMELINE_KEYS } from '@/lib/run-timeline'
import { initialRunView } from '@/lib/run-initial-view'
import { CopyButton } from '@/components/copy-button'
import { isNoChangesRun, runChipClass } from '@/lib/run-no-changes'

// WebGL (three.js) — client-only, never SSR'd. Loaded on demand (#761).
const ImpactGraph = dynamic(() => import('@/components/impact-graph').then((m) => m.ImpactGraph), {
  ssr: false,
  loading: () => <LoadingSpinner />,
})
// Cost tab (#871) — loaded on demand; data-only cost breakdown.
const CostPanel = dynamic(() => import('@/components/cost-panel').then((m) => m.CostPanel), {
  loading: () => <LoadingSpinner />,
})
// AI cost estimate (#871) — the model pricing what the deterministic engine couldn't; renders beside
// CostPanel in the Cost tab. Its own SSE-driven refresh (cost_summary_* events).
const CostAiSummary = dynamic(
  () => import('@/components/cost-ai-summary').then((m) => m.CostAiSummary),
  { loading: () => null },
)

interface RunActions {
  'is-confirmable': boolean
  'is-discardable': boolean
  'is-cancelable': boolean
  'is-retryable': boolean
}

interface RunAttrs {
  status: string
  // The post-plan gate holding the run, if any (#1725).
  'blocked-by'?: string | null
  source: string
  message: string
  'discard-reason': string | null
  'error-message': string | null
  'execution-backend': string
  engine?: string
  // Which pool actually ran it, and which could have (#1231).
  'agent-pool-id'?: string | null
  'candidate-agent-pool-ids'?: string[]
  'created-at': string
  'auto-apply': boolean
  'auto-apply-mode': string
  'auto-apply-declined-reason': string | null
  'plan-only': boolean
  // The Ansible half (#1974). `is-configure` means the run carries a
  // configure; with `configure-after-apply` it is a composite that applies
  // first, and without it a standalone configure. Either way its output is
  // its own log artifact, which is what the Configure pane reads (#2144).
  'is-configure'?: boolean
  // What the run IS, in one word (#2507): `plan_apply`, `configure` or
  // `full`. Derived by the server from `is-configure` and
  // `configure-after-apply`, so no surface derives it itself -- which is what
  // `initialRunView` reads to decide the view this page opens on (#2509).
  // Optional because a build can outlive the server that sends it; absent
  // falls through to Overview, which is this page's own default anyway.
  'run-kind'?: string
  /** Which playbook THIS run was asked to configure (#2527). Empty means the
   *  workspace's `default-playbook`, which is what a git-driven configure
   *  runs -- so the two are shown differently rather than resolved. */
  playbook?: string
  /** The run's own `--limit` (#2693). THE thing an operator needs from a
   *  configure's record: without it the page cannot distinguish a run that
   *  configured three hosts from one that configured the whole estate. Empty
   *  means the workspace's `default_limit`, which may itself be empty and
   *  therefore the entire inventory. */
  limit?: string
  /** Which execution environment ran the playbook, and what it was sized at.
   *  The EE is where the work happens on a configure, so its image and request
   *  belong on the record beside the orchestrator's. */
  'ee-image'?: string
  'ee-resource-cpu'?: string
  'ee-resource-memory'?: string
  'configure-parallelism'?: number
  /** When a LIVE configure's output last changed (#1977). Absent otherwise. */
  'last-output-at'?: string
  // `tofu plan -out=FILE` (#1903) -- apply-capable, apply deferred.
  'save-plan': boolean
  'is-destroy': boolean
  'target-addrs': string[]
  'replace-addrs': string[]
  'refresh-only': boolean
  'refresh': boolean
  'allow-empty-apply': boolean
  // The variables this run overrode with -var / -var-file (#2377). KEYS
  // ONLY -- the server never echoes a value back, because a value typed on
  // a command line may be a secret and nothing marks which.
  'run-variable-keys': string[]
  // Pulumi only (#1553, #1560): whether this update is bound to the plan its
  // preview saved. Null on every other engine, which have no such distinction —
  // so `!= null` is the engine test, not a separate one.
  'pulumi-bind-plan'?: boolean | null
  'vcs-commit-sha': string | null
  'vcs-branch': string | null
  'vcs-pull-request-number': number | null
  'has-changes': boolean
  'is-drift-detection': boolean
  'has-json-output'?: boolean
  'has-cost-estimate'?: boolean
  'cost-monthly-min'?: number
  'cost-monthly-max'?: number
  'cost-currency'?: string
  'plan-summary': {
    add: number
    change: number
    destroy: number
    replace: number
    import: number
  } | null
  'workspace-name': string
  'workspace-has-vcs': boolean
  'module-overrides': Record<string, string> | null
  'status-timestamps': Record<string, string>
  'created-by': string
  'resource-cpu': string
  'resource-memory': string
  'peak-memory-bytes': number | null
  // Per phase (#2475): the flat peak above is whichever phase reported LAST,
  // which on a composite run is the configure rather than the apply.
  'phase-profiles'?: Record<
    string,
    { 'peak-memory-bytes': number | null; 'peak-cpu-usec': number | null; 'exit-code': number | null }
  >
  'peak-cpu-usec': number | null
  'runner-exit-code': number | null
  'runner-exit-reason': string
  'runner-exit-status': string
  actions: RunActions
  permissions: Record<string, boolean>
}

interface Run {
  id: string
  attributes: RunAttrs
  relationships?: {
    'configuration-version'?: { data: { id: string; type: string } | null }
    [key: string]: unknown
  }
}

interface PlanApply {
  id: string
  attributes: {
    status: string
    'log-read-url': string | null
  }
}

// Top-level run views (#721). Overview summarises the run; each aspect with
// more to show has its own tab — AI analysis and OPA policy only appear when
// the run actually has them. Details holds the metadata / timeline / run
// options / resource usage.
type RunView =
  | 'overview'
  | 'ai'
  | 'opa'
  | 'security'
  | 'impact'
  | 'cost'
  | 'hosts'
  | 'configure'
  | 'plan'
  | 'apply'
  | 'details'

// Run statuses in which the plan phase is over — the server's
// `_POST_PLAN_STATES` for the plan log endpoint. The plan log is then only
// waiting for its stored copy (#1591).
const PLAN_PHASE_DONE = ['planned', 'confirmed', 'applying', 'applied', 'errored', 'discarded', 'canceled']

/**
 * The three log phases a run can have.
 *
 * Named here rather than written out at each use because there was no shared
 * type: the union `'plan' | 'apply'` was spelled three times in this file and
 * nowhere else, so adding a third phase meant finding all three by hand.
 */
export type LogPhase = 'plan' | 'apply' | 'configure'

// Statuses in which a configure's log is worth reading. `configuring` is the
// live one; the terminal states are when its stored copy is still arriving.
// `confirmed` and `applying` are excluded deliberately -- on a composite the
// configure has not started yet, and an empty pane that says nothing is worse
// than a pane that is not there.
const CONFIGURE_VISIBLE = ['configuring', 'canceling', 'applied', 'errored', 'canceled', 'discarded']

// How far below the pane's top edge a jumped-to line lands, in pixels — about
// two lines of the log's monospace type. Deliberately a fixed gap rather than a
// fraction of the pane: what you want to read extends downward from the line,
// so anything proportional pushes the line towards the middle and spends the
// space above it on output you have already scrolled past.
const LINE_LEAD_IN = 36

const ansiConverter = new Convert({
  fg: '#cbd5e1',
  bg: 'transparent',
  escapeXML: true,
})

function stripAnsi(text: string): string {
  // \x1b is the ESC that opens every SGR colour sequence terraform emits.
  return text.replace(/\x1b\[[0-9;]*[a-zA-Z]/g, '')
}

function stripStxEtx(text: string): string {
  return text.replace(/[\x02\x03]/g, '')
}

function downloadFile(content: string, filename: string) {
  const blob = new Blob([content], { type: 'text/plain' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}

function fmtDuration(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  const rs = s % 60
  if (m < 60) return `${m}m ${rs}s`
  const h = Math.floor(m / 60)
  return `${h}h ${m % 60}m`
}

function relTime(iso: string, now: number, t: ReturnType<typeof useTranslations>): string {
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return ''
  const s = Math.floor((now - ts) / 1000)
  if (s < 60) return t('relTime.justNow')
  const m = Math.floor(s / 60)
  if (m < 60) return t('relTime.minutesAgo', { count: m })
  const h = Math.floor(m / 60)
  if (h < 24) return t('relTime.hoursAgo', { count: h })
  const d = Math.floor(h / 24)
  return t('relTime.daysAgo', { count: d })
}

// The "at a glance" strip at the top of Overview (#721) — the run's current
// state and what it's doing right now. Live phases pulse and show a ticking
// elapsed timer; terminal states show how long ago they finished.
function RunActivityHeader({
  status,
  timestamps,
  planOnly,
  isConfirmable,
  engine,
  gate = null,
  reportedStatus,
  onOpenGate,
  hasChanges,
}: {
  status: string
  gate?: Gate | null
  reportedStatus?: string
  // Opens the tab that shows what holds the run. Absent when no tab does.
  onOpenGate?: () => void
  timestamps: Record<string, string>
  planOnly: boolean
  isConfirmable: boolean
  engine?: string
  // Null/undefined for a run whose plan has not produced the flag yet.
  hasChanges?: boolean | null
}) {
  const t = useTranslations('runDetail')
  // The four phase states are the engine's vocabulary, not the platform's: a
  // Pulumi run previews and updates where Terraform plans and applies (#1407 §3).
  // Everything else here — queued, errored, canceled — is the platform's own and
  // reads the same whatever engine produced it.
  const tPhase = useTranslations()
  const phase = (group: 'runStatus' | 'activity', state: string) =>
    tPhase(phaseKey(engine, group, state))
  // The rest of the phase vocabulary — the lines that *describe* the phase
  // rather than name it ("Plan complete", "Starting apply"). Same engine, same
  // namespace, so the strip can never disagree with itself (#1911).
  const word = (name: string) => engineWord(tPhase, engine, name)
  // A run held after its plan is waiting for a person, not doing anything: no
  // pulse, no ticking timer (#1725).
  const live =
    !gate &&
    ['pending', 'queued', 'planning', 'confirmed', 'applying', 'configuring', 'canceling'].includes(status)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!live) return
    const h = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(h)
  }, [live])

  type Info = { label: string; activity: string; dot: string; card: string; sinceKey?: string }
  const map: Record<string, Info> = {
    pending: { label: t('status.pending'), activity: t('activity.pending'), dot: 'bg-slate-400', card: 'border-slate-700/50 bg-slate-800/40' },
    queued: { label: t('status.queued'), activity: t('activity.queued'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10', sinceKey: 'queued-at' },
    planning: { label: phase('runStatus', 'planning'), activity: phase('activity', 'planning'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10', sinceKey: 'planning-at' },
    planned: {
      label: phase('runStatus', 'planned'),
      activity: isConfirmable
        ? word('activityPlannedConfirmable')
        : planOnly
          ? word('activityPlannedSpeculative')
          : word('activityPlannedComplete'),
      dot: 'bg-indigo-400',
      card: isConfirmable ? 'border-indigo-800/40 bg-indigo-900/10' : 'border-slate-700/50 bg-slate-800/40',
      sinceKey: 'planned-at',
    },
    confirmed: { label: t('status.confirmed'), activity: word('activityConfirmed'), dot: 'bg-indigo-400', card: 'border-indigo-800/40 bg-indigo-900/10', sinceKey: 'confirmed-at' },
    applying: { label: phase('runStatus', 'applying'), activity: phase('activity', 'applying'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10', sinceKey: 'applying-at' },
    canceling: { label: t('status.canceling'), activity: t('activity.canceling'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10' },
    // Plain `t()` rather than `phase()`: planning and applying take the
    // engine's word because Terraform and Pulumi name them differently, but a
    // configure is always Ansible, so there is no per-engine wording to pick.
    // Active yellow and `configuring-at`, matching `applying` -- without the
    // entry this status fell through to the raw string and a grey dot, so a
    // running configure read as inert and finished.
    configuring: { label: t('status.configuring'), activity: t('activity.configuring'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10', sinceKey: 'configuring-at' },
    // The Helm pair and its gate (#2939). Plain `t()` for the same reason the
    // configure above uses it: planning and applying take the ENGINE's word
    // because Terraform and Pulumi name them differently, and Helm is not an
    // engine -- a compare reads the same whichever engine the workspace runs.
    //
    // Entries at all, in the spine piece, because without one a status falls
    // through to the raw string and a grey dot -- which is how a running
    // configure once read as inert and finished.
    comparing: { label: t('status.comparing'), activity: t('activity.comparing'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10', sinceKey: 'comparing-at' },
    // `compared` is the SECOND review gate, so it takes `planned`'s indigo
    // rather than the active yellow: the run is waiting for a person, not
    // working.
    compared: { label: t('status.compared'), activity: t('activity.compared'), dot: 'bg-indigo-400', card: 'border-indigo-800/40 bg-indigo-900/10', sinceKey: 'compared-at' },
    deploy_confirmed: { label: t('status.deploy_confirmed'), activity: t('activity.deploy_confirmed'), dot: 'bg-indigo-400', card: 'border-indigo-800/40 bg-indigo-900/10' },
    deploying: { label: t('status.deploying'), activity: t('activity.deploying'), dot: 'bg-yellow-400', card: 'border-yellow-800/40 bg-yellow-900/10', sinceKey: 'deploying-at' },
    applied:
      isNoChangesRun({ status, 'has-changes': hasChanges, 'plan-only': planOnly })
        ? {
            // A zero-change run short-circuits to `applied` without ever
            // launching an apply (#1794). The status is right; "Applied" was
            // not — on a workspace with auto-apply OFF it reads as though
            // something was applied without anyone confirming it.
            // Reuses the wording the change card and the log surface already
            // use for this state, so the page does not grow a second name for
            // the same thing.
            label: t('changes.noChanges'),
            activity: word('logApplySkipped'),
            dot: 'bg-slate-400',
            card: 'border-slate-700/50 bg-slate-800/40',
            sinceKey: 'applied-at',
          }
        : { label: phase('runStatus', 'applied'), activity: word('activityApplied'), dot: 'bg-green-400', card: 'border-green-800/40 bg-green-900/10', sinceKey: 'applied-at' },
    errored: { label: t('status.errored'), activity: t('activity.errored'), dot: 'bg-red-400', card: 'border-red-800/40 bg-red-900/10', sinceKey: 'errored-at' },
    canceled: { label: t('status.canceled'), activity: t('activity.canceled'), dot: 'bg-slate-400', card: 'border-slate-700/50 bg-slate-800/40', sinceKey: 'canceled-at' },
    discarded: { label: t('status.discarded'), activity: word('activityDiscarded'), dot: 'bg-slate-400', card: 'border-slate-700/50 bg-slate-800/40', sinceKey: 'discarded-at' },
  }
  const held: Info | null = gate
    ? {
        label: t('status.awaitingDecision'),
        activity: t(`activity.${holdActivityKey(gate, reportedStatus ?? status)}`),
        dot: 'bg-amber-400',
        card: 'border-amber-800/40 bg-amber-900/10',
        sinceKey: 'planned-at',
      }
    : null
  const info = held ?? map[status] ?? { label: status, activity: '', dot: 'bg-slate-400', card: 'border-slate-700/50 bg-slate-800/40' }
  const sinceTs = info.sinceKey ? timestamps[info.sinceKey] : undefined
  const sinceMs = sinceTs ? Date.parse(sinceTs) : NaN
  const elapsed = !Number.isNaN(sinceMs) ? now - sinceMs : undefined

  // A held run's banner is the way to what holds it: the whole strip opens
  // the tab with the failing checks (#1704).
  const Strip = onOpenGate ? 'button' : 'div'
  return (
    <Strip
      {...(onOpenGate ? { type: 'button' as const, onClick: onOpenGate } : {})}
      className={`mb-6 w-full text-left rounded-lg border p-4 flex items-center gap-3 ${info.card} ${onOpenGate ? 'cursor-pointer hover:brightness-125 transition' : ''}`}
    >
      <span className="relative flex h-3 w-3 flex-shrink-0">
        {live && (
          <span className={`animate-ping absolute inline-flex h-full w-full rounded-full opacity-75 ${info.dot}`} />
        )}
        <span className={`relative inline-flex rounded-full h-3 w-3 ${info.dot}`} />
      </span>
      <div className="min-w-0 flex-1">
        <span className="text-sm font-semibold text-slate-100">{info.label}</span>
        {info.activity && <span className="text-sm text-slate-400"> — {info.activity}</span>}
      </div>
      {live && elapsed !== undefined && (
        <span className="text-xs text-slate-400 tabular-nums flex-shrink-0" title={t('activity.elapsedTitle')}>
          {fmtDuration(elapsed)}
        </span>
      )}
      {!live && sinceTs && (
        <span className="text-xs text-slate-500 flex-shrink-0">{relTime(sinceTs, now, t)}</span>
      )}
      {onOpenGate && <span className="text-slate-500 flex-shrink-0" aria-hidden="true">›</span>}
    </Strip>
  )
}

type CardTone = 'neutral' | 'good' | 'warn' | 'bad' | 'active'

const CARD_TONE: Record<CardTone, string> = {
  neutral: 'text-slate-300',
  good: 'text-green-300',
  warn: 'text-amber-300',
  bad: 'text-red-300',
  active: 'text-indigo-300',
}

// One at-a-glance summary card on Overview. When `onClick` is set the whole
// card is a button that drills into the matching tab (#721).
function SummaryCard({
  label,
  value,
  sub,
  tone = 'neutral',
  onClick,
}: {
  label: string
  value: React.ReactNode
  sub?: string
  tone?: CardTone
  onClick?: () => void
}) {
  const base = 'rounded-lg border border-slate-700/50 bg-slate-800/40 p-4 text-start w-full'
  const body = (
    <>
      <div className="text-xs uppercase tracking-wider text-slate-500 mb-1 flex items-center justify-between">
        <span>{label}</span>
        {onClick && <span className="text-slate-500" aria-hidden="true">›</span>}
      </div>
      <div className={`text-sm font-semibold ${CARD_TONE[tone]}`}>{value}</div>
      {sub && <div className="text-xs text-slate-500 mt-0.5">{sub}</div>}
    </>
  )
  if (onClick) {
    return (
      <button
        type="button"
        onClick={onClick}
        className={`${base} transition-colors hover:bg-slate-700/50 hover:border-slate-600 focus:outline-none focus:ring-2 focus:ring-brand-500`}
      >
        {body}
      </button>
    )
  }
  return <div className={base}>{body}</div>
}

/**
 * Log viewer (#722). The log is rendered inline with **no inner scrollbar** —
 * the page itself is the scroll container, so the newest streaming lines can
 * never be trapped inside an off-screen fixed-height box (the old
 * `max-h-[600px] overflow-y-auto` bug: on a tall viewport the tail lived
 * inside a small pane below the fold, and the pane growing from "no output"
 * reflowed the page and shifted the window). Instead:
 *  - the `<pre>` grows with the content and wraps long lines (no horizontal
 *    scroll either — mobile-friendly);
 *  - "follow" pins the **window** to the tail. We scroll in `useLayoutEffect`
 *    (before paint) so an append/resize never shows a visible jump;
 *  - at-bottom is measured against the **window**, so scrolling up to read
 *    disengages follow and a floating "Jump to latest" affordance snaps back.
 */
/**
 * One plan-index entry's action, as a label (#1590).
 *
 * A switch of literal keys rather than `t(`log.index.action.${action}`)`: the
 * i18n resolve gate deliberately skips dynamically-built keys, so the template
 * form would pass CI and then throw MISSING_MESSAGE in front of an operator.
 *
 * `summaryLabel` is the engine's word for the summary block — a Pulumi preview
 * does not end in a "Plan summary" (#1911) — so it arrives resolved rather than
 * as a key this helper would have to look up without knowing the engine.
 */
function planActionLabel(
  t: ReturnType<typeof useTranslations>,
  action: PlanEntryAction,
  summaryLabel: string,
): string {
  switch (action) {
    case 'create':
      return t('log.index.action.create')
    case 'update':
      return t('log.index.action.update')
    case 'replace':
      return t('log.index.action.replace')
    case 'destroy':
      return t('log.index.action.destroy')
    case 'read':
      return t('log.index.action.read')
    case 'move':
      return t('log.index.action.move')
    case 'import':
      return t('log.index.action.import')
    case 'error':
      return t('log.index.action.error')
    case 'warning':
      return t('log.index.action.warning')
    default:
      return summaryLabel
  }
}

function LogPanel({
  log,
  precomputedHtml,
  loading,
  emptyMessage,
  phase,
  runId,
  isStreaming,
  logComplete = false,
  onRefresh,
  engine,
  lastOutputAt,
  initialHost = '',
  onHostChange,
}: {
  log: string | null
  precomputedHtml?: string
  loading: boolean
  emptyMessage: string
  phase: LogPhase
  runId: string
  isStreaming: boolean
  /** The run's engine, so the plan index names the summary block its way (#1911). */
  engine?: string
  /**
   * When a LIVE configure's output last changed (#1977), RFC3339.
   *
   * The API sends it only while `status` is `configuring`, so this is
   * `undefined` for every plan, apply and finished run and the indicator is
   * data-gated by its own absence -- a terraform-only deployment never renders
   * it and has nothing to turn off.
   *
   * It answers the question a streaming log cannot: a quiet pane looks
   * identical whether ansible is mid-task or wedged. A configure silent past
   * `configureNoProgressSeconds` is errored, so this counts up only within the
   * window the server is willing to wait.
   */
  lastOutputAt?: string | null
  /**
   * The per-host filter, read from the URL (#2413 F17).
   *
   * `host=` is view state rather than a display toggle -- it changes what the
   * pane CONTAINS rather than how it is rendered -- so AGENTS.md requires the
   * URL to be its source of truth, and it was `useState`-only: "the configure
   * log, filtered to this host" had no address, so it could not be linked to,
   * survive a reload, or be shared. It is also the prerequisite for the
   * result-indicator links (F16), which are all of the form
   * `?view=configure&host=<name>`.
   *
   * Initialised from the param and written back on change, which is exactly
   * the idiom `view` already uses on this page. Like `view`, that gives
   * reload, deep-link and share; the browser's Back button does not step
   * through filter changes, and matching the existing pattern is worth more
   * here than fixing that for one param.
   */
  initialHost?: string
  onHostChange?: (host: string) => void
  /**
   * True once the server has marked this phase's log complete (#1590). The
   * plan index appears only then: a settled log parses in one pass, so the
   * streaming path keeps exactly the rendering it has today and the entries
   * never shift under the operator as more text arrives.
   */
  logComplete?: boolean
  onRefresh?: () => void
}) {
  // Scroll model is viewport-driven (#722, #719): on desktop the log is a
  // normal inner-scroll pane (the familiar CI-log behaviour — it scrolls
  // independently of the page); on a phone a nested scroll region is a touch
  // trap, so the pane just expands and the *page* is the scroll container.
  // Same component; the scroll target branches on POINTER, not width — a nested
  // scroll region is a touch trap regardless of how wide the screen is, so a
  // touch tablet/foldable page-scrolls too, while a mouse (any width) keeps the
  // inner pane. Mirrors the CSS `fine:` overflow on the <pre> below.
  const t = useTranslations('runDetail')
  const isTouch = useIsTouch()
  // The per-host status strings are the Hosts tab's (#1928), reused rather
  // than restated, so the picker and the table cannot disagree about a word.
  const tHosts = useTranslations('runDetail.hosts')
  // #1977's quiet-for indicator renders a locale-aware relative time.
  const fmt = useFormat()
  const tRoot = useTranslations()
  const summaryLabel = engineWord(tRoot, engine, 'logIndexSummary')
  const [colorMode, setColorMode] = useState(true)
  // Follow the tail by default while streaming; a static (finished) log opens
  // at the top so the operator reads from the start.
  const [following, setFollowing] = useState(isStreaming)
  // `useState` reads its argument once, and this panel routinely mounts before
  // the run is streaming — confirming an apply switches to this tab while the
  // run is still `confirmed`. Re-engage on the false->true edge, adjusted
  // during render so there is no frame with follow wrongly off. Only the edge:
  // tracking `isStreaming` wholesale would re-pin the tail on every render and
  // fight an operator who scrolled up to read.
  const [wasStreaming, setWasStreaming] = useState(isStreaming)
  if (wasStreaming !== isStreaming) {
    setWasStreaming(isStreaming)
    if (isStreaming) setFollowing(true)
  }
  // A callback ref, not `useRef`, because this panel renders an empty state
  // until the log arrives: on the first render there is no <pre> at all. A
  // plain ref leaves the scroll effect below with nothing to attach to AND no
  // dependency change to make it retry once the element appears, so the
  // listener is simply never registered — which is how follow became
  // impossible to disengage by scrolling (#1271). Holding the node in state
  // makes its arrival a render, so everything keyed on it re-runs.
  const [pre, setPre] = useState<HTMLPreElement | null>(null)

  const cleanLog = useMemo(() => (log ? stripStxEtx(log) : null), [log])

  // The per-host switch (#2144, #2513). Parsed from the log's own content, so
  // the control appears only when the runner actually framed it: an older
  // runner image emits ansible's plain output, and the fallback is the whole
  // log with the switch absent rather than an empty per-host pane. Both
  // framings parse -- v2's blocks and v1's per-line prefixes -- because a
  // stored log outlives the runner image that wrote it.
  const hostLog = useMemo(() => parseHostLog(cleanLog), [cleanLog])
  const [hostFilter, setHostFilter] = useState(initialHost)

  // Every host the run TARGETED, not only those that have produced output
  // yet. An inventory host ansible has not reached is exactly what someone
  // goes looking for, and the log alone cannot name it -- a host with no
  // output has no tagged line to be found in. `/host-results` is complete
  // from run creation: it unions the recap rows with the run's own resolved
  // inventory, so mid-run it already returns every targeted host.
  //
  // Refetched on the streaming edge rather than per log chunk, because the
  // two halves settle at different times: the host LIST is complete from
  // creation, while a status comes from the PLAY RECAP and so is not known
  // for any host until the phase ends. Polling per chunk would be a request
  // per chunk to learn nothing.
  const [hostRows, setHostRows] = useState<{ host: string; status: string }[]>([])
  useEffect(() => {
    if (!hostLog.tagged) return
    let cancelled = false
    ;(async () => {
      try {
        const res = await apiFetch(`/api/v1/runs/${runId}/host-results`)
        if (!res.ok || cancelled) return
        const d = await res.json()
        if (cancelled) return
        setHostRows(
          (d.data || [])
            .map((r: { attributes?: { host?: string; status?: string } }) => ({
              host: r.attributes?.host ?? '',
              status: r.attributes?.status ?? '',
            }))
            .filter((r: { host: string }) => r.host),
        )
      } catch {
        /* The picker degrades to the hosts the log names, never to nothing:
           an unreachable read must not remove a control that works. */
      }
    })()
    return () => {
      cancelled = true
    }
  }, [runId, hostLog.tagged, isStreaming])

  // The union lives in `host-log.ts` so it has a gate of its own: the only
  // coverage for it here would be an E2E spec, and the property -- that a
  // targeted host which produced nothing is still offered -- is pure logic.
  const pickerHosts = useMemo(
    () => pickerHostList(hostLog.hosts, hostRows),
    [hostLog.hosts, hostRows],
  )

  // The text actually shown. For a framed log this is never `cleanLog`: even
  // the unfiltered view has the format header removed, and a v1 log has its
  // per-line prefixes removed too, because those are the viewer's framing
  // rather than output.
  const shownLog = useMemo(() => {
    if (!hostLog.tagged) return cleanLog
    return hostFilter ? filterHostLog(hostLog, hostFilter) : stripHostTags(cleanLog)
  }, [hostLog, hostFilter, cleanLog])

  const htmlContent = useMemo(() => {
    // The page's precomputed HTML is an incremental conversion of the RAW log,
    // so it still carries the framing and cannot serve a framed one -- and
    // converting per render is what the filter costs. A fresh Convert, for
    // the reason the indexed path gives: the shared instance carries SGR state
    // between calls and would drift colour.
    if (hostLog.tagged) {
      if (!shownLog || !colorMode) return ''
      return new Convert({ fg: '#cbd5e1', bg: 'transparent', escapeXML: true }).toHtml(shownLog)
    }
    if (precomputedHtml !== undefined) return precomputedHtml
    if (!cleanLog) return ''
    if (!colorMode) return ''
    return ansiConverter.toHtml(cleanLog)
  }, [cleanLog, colorMode, precomputedHtml, hostLog.tagged, shownLog])

  const plainContent = useMemo(() => {
    if (!shownLog) return ''
    return stripAnsi(shownLog)
  }, [shownLog])

  // The plan index (#1590), built only from a log the server has marked
  // complete. A still-arriving log would shift its own entries under the
  // operator, and the `Plan: N to add…` line only lands with the final read —
  // so waiting costs nothing and keeps the streaming path exactly as it was.
  const planIndex = useMemo(
    () => (phase === 'plan' && logComplete ? parsePlanLogIndex(cleanLog) : []),
    [phase, logComplete, cleanLog],
  )

  // One node per line, so an entry has something to scroll to and highlight —
  // the single blob the viewer normally renders has nothing to anchor to. A
  // fresh Convert per pass: ansi-to-html carries SGR state between calls, so
  // the shared module-level instance would drift colour from line to line.
  const indexedLines = useMemo(() => {
    if (planIndex.length === 0 || !cleanLog) return []
    const convert = new Convert({ fg: '#cbd5e1', bg: 'transparent', escapeXML: true })
    // A blank line still needs a box, or the log's spacing collapses.
    return cleanLog.split('\n').map(text => ({ text, html: convert.toHtml(text) || '&nbsp;' }))
  }, [planIndex.length, cleanLog])

  const [highlighted, setHighlighted] = useState<number | null>(null)
  // Bumped on every jump so choosing the same entry twice scrolls again: the
  // line number alone would be unchanged and React would not re-run the effect.
  const [jump, setJump] = useState(0)

  const scrollToLine = useCallback((line: number) => {
    setHighlighted(line)
    setJump(n => n + 1)
  }, [])

  // Move the active scroller to the chosen line, then let the highlight fade.
  // Two branches, the same split as scrollToBottom — with a mouse the pane
  // scrolls, on touch the page does, and doing only one silently does nothing
  // on the other platform.
  useEffect(() => {
    if (highlighted === null || !pre) return
    // Query the node rather than capturing it through a ref callback. A ref
    // spelled `i === highlighted ? setNode : undefined` only attaches on the
    // render *after* the selection, and React does not re-run a ref for a node
    // it already mounted with undefined — so the node stayed null, the effect
    // returned here, and nothing scrolled at all. By this point the line is in
    // the DOM, so asking for it directly is both simpler and reliable.
    const node = pre.querySelector<HTMLElement>(`[data-log-line="${highlighted}"]`)
    if (!node) return
    if (isTouch) {
      const top = node.getBoundingClientRect().top + window.scrollY
      window.scrollTo({ top: Math.max(0, top - 96), behavior: 'smooth' })
    } else {
      // Measure the line against the pane, not via offsetTop. offsetTop is
      // relative to the nearest *positioned* ancestor, and the <pre> is not
      // positioned — so it carried the distance from somewhere further up the
      // page, the pane scrolled too far, and the chosen line ended up above the
      // top edge. Rect-difference plus the current scroll is independent of
      // where the offsetParent happens to be.
      const offsetWithinPane =
        node.getBoundingClientRect().top - pre.getBoundingClientRect().top + pre.scrollTop
      pre.scrollTo({
        // Near the top, not the middle. A resource change extends *downward*
        // from the line that announces it — the diff beneath is the part worth
        // reading — so placing the announcement near the top leaves the most
        // room for the rest of it. A fraction of the pane (a third, say) puts
        // the line mid-pane and wastes the half above it on what came before.
        // The small gap is a couple of lines, enough that the line does not
        // sit flush against the edge and look cut off.
        top: Math.max(0, offsetWithinPane - LINE_LEAD_IN),
        behavior: 'smooth',
      })
    }
    const handle = setTimeout(() => setHighlighted(null), 2000)
    return () => clearTimeout(handle)
  }, [highlighted, jump, isTouch, pre])

  const isAtBottom = useCallback(() => {
    if (isTouch) {
      const doc = document.documentElement
      return window.innerHeight + window.scrollY >= doc.scrollHeight - 80
    }
    if (!pre) return true
    return pre.scrollHeight - pre.scrollTop - pre.clientHeight < 60
  }, [isTouch, pre])

  const scrollToBottom = useCallback(
    (smooth = false) => {
      const opts: ScrollToOptions = { behavior: smooth ? 'smooth' : 'auto' }
      if (isTouch) window.scrollTo({ top: document.documentElement.scrollHeight, ...opts })
      else pre?.scrollTo({ top: pre.scrollHeight, ...opts })
    },
    [isTouch, pre],
  )

  // Pin the active scroller to the tail when following and the content changes.
  // Runs in useLayoutEffect (synchronously before paint) so a fresh chunk or
  // the panel's own resize never flashes an intermediate scroll position.
  //
  // Keyed on `shownLog`, the text actually rendered, rather than on the `log`
  // prop: switching the per-host filter changes the content without any new
  // chunk arriving, and #2144 requires the switch to preserve follow. Keyed on
  // `log` it did not -- a filtered view opened short of its own tail and stayed
  // there until the next chunk happened to land, which on a finished run is
  // never.
  useLayoutEffect(() => {
    if (following) scrollToBottom(false)
  }, [shownLog, colorMode, following, scrollToBottom])

  // Track the scroller's position so scrolling up to read disengages follow and
  // scrolling back to the bottom re-engages it. The listener is on the window
  // (touch — the page scrolls) or the inner pane (mouse).
  useEffect(() => {
    const onScroll = () => {
      setFollowing(isAtBottom())
    }
    const el = isTouch ? window : pre
    if (!el) return
    el.addEventListener('scroll', onScroll, { passive: true })
    // Seed from the current position. This runs after the layout effect above
    // has already pinned the tail, so attaching mid-stream does not read a
    // stale "not at bottom" and immediately disengage follow.
    onScroll()
    return () => el.removeEventListener('scroll', onScroll)
  }, [isTouch, isAtBottom, pre])

  // While this phase is producing output, the pane is its final size from the
  // first paint (#1547). It used to grow from nothing as the log arrived —
  // reflowing on every chunk until it hit its cap, worst exactly when output
  // was fastest — so there was nowhere to scroll to in anticipation of the
  // tail. Now the box, and with it the page, is laid out before the first
  // line, and you can park at the bottom and let the output come to you.
  //
  // Only while streaming. A finished short log shrinks to fit rather than
  // sitting in a mostly empty reserved box, and a phase that never runs (the
  // apply tab of a plan-only run) keeps its one-line empty state.
  const reserve = isStreaming

  // #2217: the pane is sized to the space actually left below it, measured,
  // rather than to a fraction of the viewport.
  //
  // `70vh` was wrong in both directions at once. As a cap it left a gap that
  // moved with the window — negative on an ordinary laptop (the pane ran off
  // the bottom) and a growing band of dead space on a tall monitor — because
  // 70% of the viewport has nothing to do with how much room is left under a
  // header of a given height. As a floor it was worse: once the content above
  // exceeds 30vh a 70vh box cannot fit inside the viewport at all, so the
  // floor GUARANTEED the overflow the cap was there to prevent.
  //
  // The top is measured DOCUMENT-relative (`+ window.scrollY`). Viewport
  // relative would shrink and grow the pane as the page scrolls, which is both
  // visually unpleasant and a resize feedback loop waiting to happen; the nav
  // is `sticky top-0` so the document-relative top is stable under scroll, and
  // at rest the two agree — which is the state the requirement is about.
  //
  // Touch is deliberately untouched: the effect returns before measuring, so
  // the custom property is never set there and the `fine:`-gated classes that
  // read it have nothing to apply. The pane grows to its content and the PAGE
  // scrolls, exactly as #722 and #1547 left it. If this effect never runs at
  // all, that is also what a precise pointer falls back to — an unset variable
  // is an invalid length, so the cap simply does not apply. There is no `vh`
  // fallback on purpose: it would reintroduce the bug it replaced.
  const [reserveEl, setReserveEl] = useState<HTMLDivElement | null>(null)
  useLayoutEffect(() => {
    if (isTouch || !reserveEl) return
    let last = -1
    const apply = () => {
      const top = reserveEl.getBoundingClientRect().top + window.scrollY
      const px = logPaneHeightPx(top, window.innerHeight)
      // Writing unconditionally is a layout change, which re-fires the observer
      // below; only writing on a change is what stops that being a loop.
      if (px === last) return
      last = px
      reserveEl.style.setProperty('--log-avail', `${px}px`)
    }
    apply()
    window.addEventListener('resize', apply, { passive: true })
    // The pane also moves when something ABOVE it changes height — a title
    // wrapping, a policy banner arriving, the tab row growing — and no resize
    // event reports any of that.
    const observer = new ResizeObserver(apply)
    observer.observe(document.body)
    return () => {
      window.removeEventListener('resize', apply)
      observer.disconnect()
    }
  }, [isTouch, reserveEl])

  if (loading && !reserve) {
    return (
      <div className="bg-slate-900 rounded-lg border border-slate-700/50 p-6">
        <LoadingSpinner />
      </div>
    )
  }

  if (!log && !reserve) {
    return (
      <div className="bg-slate-900 rounded-lg border border-slate-700/50 p-6 text-sm text-slate-500">
        {emptyMessage}
      </div>
    )
  }

  const shortId = runId.replace(/^run-/, '').split('-').pop() ?? runId

  return (
    <div
      data-testid={`log-pane-${phase}`}
      className="bg-slate-900 rounded-lg border border-slate-700/50 overflow-hidden"
    >
      <div className="flex items-center justify-between gap-2 flex-wrap px-4 py-2 border-b border-slate-700/50 bg-slate-800/50">
        <div className="flex items-center gap-2">
          {/* Single Color toggle (checkbox-style): on = ANSI colours, off =
              plain text. Consolidated from the old two-button Color/Plain pair
              to free a slot on a phone-width toolbar row. */}
          <button
            onClick={() => setColorMode((c) => !c)}
            aria-pressed={colorMode}
            className={`px-2 py-1 text-xs rounded font-medium transition-colors inline-flex items-center gap-1 ${
              colorMode
                ? 'bg-brand-600 text-white'
                : 'bg-slate-700 text-slate-400 hover:text-slate-200'
            }`}
            title={colorMode ? t('log.colorOnTitle') : t('log.colorOffTitle')}
          >
            <Palette className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">{t('log.color')}</span>
          </button>
        </div>
        {/* Two groups: utility icons (refresh/copy/download — icon-only on a
            phone) and, separated by a divider, the scroll-nav controls
            (Follow/End). End keeps its text label at every width — an unlabelled
            down-arrow reads as a second Download next to the real one. */}
        <div className="flex items-center gap-2">
          <div className="flex items-center gap-1.5">
            {onRefresh && (
              <button
                onClick={onRefresh}
                className="px-2 py-1 text-xs rounded font-medium bg-slate-700 text-slate-400 hover:text-slate-200 transition-colors inline-flex items-center gap-1"
                title={t('log.refreshTitle')}
                aria-label={t('log.refreshTitle')}
              >
                <RefreshCw className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">{t('log.refresh')}</span>
              </button>
            )}
            {plainContent && (
              <CopyButton
                value={plainContent}
                label={t('log.copy')}
                ariaLabel={t('log.copyAria')}
                title={t('log.copyTitle')}
                responsiveLabel
                size="compact"
                testId="run-log-copy"
              />
            )}
            {/* One download button — the current Color/Plain mode decides what
                it saves: colored (ANSI codes preserved) in Color mode, stripped
                plain text in Plain mode. Absent until there is a log to save, now
                that the toolbar shows while a streaming phase is still waiting
                for its first line. */}
            {cleanLog && (
            <button
              onClick={() =>
                colorMode
                  ? downloadFile(cleanLog ?? '', `${shortId}-${phase}.log`)
                  : downloadFile(plainContent, `${shortId}-${phase}-plain.log`)
              }
              className="px-2 py-1 text-xs rounded font-medium bg-slate-700 text-slate-400 hover:text-slate-200 transition-colors inline-flex items-center gap-1"
              title={colorMode ? t('log.downloadColorTitle') : t('log.downloadPlainTitle')}
              aria-label={t('log.downloadAria')}
            >
              <Download className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">{t('log.download')}</span>
            </button>
            )}
          </div>
          {/* Scroll-nav group, divider-separated from the utilities. Both keep
              their text label at all widths so they never read as another icon. */}
          <div className="flex items-center gap-1.5 border-s border-slate-700/60 ps-2">
            {/* Follow appears only while the log is streaming: a persistent
                auto-tail toggle. Green when engaged; the scroll listener also
                flips it as the operator scrolls up/down. */}
            {isStreaming && (
              <button
                onClick={() => {
                  const next = !following
                  setFollowing(next)
                  if (next) scrollToBottom(true)
                }}
                aria-pressed={following}
                className={`px-2 py-1 text-xs rounded font-medium transition-colors inline-flex items-center gap-1 ${
                  following
                    ? 'bg-green-600/20 text-green-300'
                    : 'bg-slate-700 text-slate-400 hover:text-slate-200'
                }`}
                title={following ? t('log.followOnTitle') : t('log.followOffTitle')}
              >
                <span className={`w-1.5 h-1.5 rounded-full bg-green-400 ${following ? 'animate-pulse' : ''}`} />
                {t('log.follow')}
              </button>
            )}
            {/* The plan index (#1590): jump to any resource change, or to the
                summary. Plan logs only, and only once the log is whole — a
                still-arriving log would shift its own entries, and the
                `Plan: N to add…` line only lands with the final read. */}
            {planIndex.length > 0 && (
              <>
                <label htmlFor={`log-index-${phase}`} className="sr-only">
                  {t('log.index.label')}
                </label>
                <select
                  id={`log-index-${phase}`}
                  data-testid={`log-index-${phase}`}
                  value=""
                  onChange={e => {
                    const at = Number(e.target.value)
                    if (Number.isInteger(at)) scrollToLine(at)
                    // Reset to the placeholder so choosing the same entry twice
                    // fires again — this is a jump control, not a state field.
                    e.target.value = ''
                  }}
                  className="px-2 py-1 text-xs rounded font-medium bg-slate-700 text-slate-400 hover:text-slate-200 transition-colors max-w-[12rem] focus:border-brand-500 focus:outline-none"
                  title={engineWord(tRoot, engine, 'logIndexTitle')}
                >
                  <option value="">{t('log.index.label')}</option>
                  {planIndex.map(entry => (
                    <option key={`${entry.line}-${entry.address}`} value={entry.line}>
                      {entry.action === 'summary'
                        ? summaryLabel
                        : `${planActionLabel(t, entry.action, summaryLabel)} · ${entry.address}`}
                    </option>
                  ))}
                </select>
              </>
            )}
            {/* The per-host filter (#2144). A FILTER, not a jump like the plan
                index beside it: the ask was to "see only output for a specific
                host", so the selection is state and persists across the
                mid-run updates rather than resetting to a placeholder.

                Data-gated on the log carrying tags, so a Terraform or Pulumi
                run never sees it and neither does a configure from a runner
                that predates the callback. */}
            {hostLog.tagged && (
              <>
                <label htmlFor={`log-hosts-${phase}`} className="sr-only">
                  {t('log.hosts.label')}
                </label>
                <select
                  id={`log-hosts-${phase}`}
                  data-testid={`log-hosts-${phase}`}
                  value={hostFilter}
                  onChange={e => {
                    setHostFilter(e.target.value)
                    onHostChange?.(e.target.value)
                  }}
                  className="px-2 py-1 text-xs rounded font-medium bg-slate-700 text-slate-400 hover:text-slate-200 transition-colors max-w-[12rem] focus:border-brand-500 focus:outline-none"
                  title={t('log.hosts.title')}
                >
                  <option value="">{t('log.hosts.all')}</option>
                  {pickerHosts.map(({ host, status }) => {
                    // `hostStatusKey` returns null for a status the server
                    // has added and the UI does not know, so the option falls
                    // back to the bare name rather than rendering a raw
                    // lower-case slug among translated ones (#1334).
                    const key = status ? hostStatusKey(status) : null
                    return (
                      <option key={host} value={host}>
                        {key ? `${host} \u2014 ${tHosts(key)}` : host}
                      </option>
                    )
                  })}
                </select>
              </>
            )}
            {/* How long this configure has been quiet (#1977). Deliberately
                NOT a control: the row already carries seven and the responsive
                guard calls it the point where a phone starts scrolling
                sideways, so this is text that wraps rather than an eighth
                button. Data-gated on the attribute, which the API sends only
                for a live configure. */}
            {isStreaming && lastOutputAt && (
              <span
                data-testid={`log-last-output-${phase}`}
                className="px-2 py-1 text-xs text-slate-500"
                title={t('log.lastOutputTitle')}
              >
                {t('log.lastOutput', { when: fmt.relativeTime(lastOutputAt) })}
              </span>
            )}
            {/* "End" jumps to the tail (one-shot). Distinct from Follow: End is a
                single scroll-to-bottom, always available; Follow is the streaming
                auto-tail mode. Phones have a built-in scroll-to-top, so no Top. */}
            <button
              onClick={() => scrollToBottom(true)}
              className="px-2 py-1 text-xs rounded font-medium bg-slate-700 text-slate-400 hover:text-slate-200 transition-colors inline-flex items-center gap-1"
              title={t('log.endTitle')}
            >
              <ArrowDownToLine className="w-3.5 h-3.5" />
              {t('log.end')}
            </button>
          </div>
        </div>
      </div>

      {/* With a precise pointer (`fine:`) the pane is a bounded inner-scroll
          region — it scrolls independently of the page, the familiar CI-log
          behaviour. On a touch device it has no max-height and no inner
          overflow, so it expands and the *page* scrolls (no nested-scroll touch
          trap) — regardless of width, so a wide touch tablet is safe too. The
          `fine:` CSS variant matches `useIsTouch()`, so the CSS scroller and
          the JS tail-follow logic agree. */}
      {/* The reserved height lives on this wrapper, not on the <pre>, and only
          with a precise pointer — the same `fine:` gate as the inner scroll
          (#1547). On touch the wrapper has no height of its own, so the page
          stays the scroll container exactly as #722 made it.

          Keeping it off the <pre> is deliberate: the <pre> still appears only
          once there is output, so the callback ref and follow-mode below
          attach exactly as they did (#1271) — nothing about when the scroll
          listener registers has changed, only the box it sits in. */}
      <div
        ref={setReserveEl}
        data-testid={`log-reserve-${phase}`}
        className={reserve ? 'fine:min-h-[var(--log-avail)]' : undefined}
      >
        {!log ? (
          loading ? (
            <div className="p-6">
              <LoadingSpinner />
            </div>
          ) : (
            <div className="p-6 text-sm text-slate-500">{emptyMessage}</div>
          )
        ) : planIndex.length > 0 ? (
          /* Only an indexed plan log renders a node per line (#1590): jumping
             to a line and highlighting it needs something to anchor to, and the
             single blob below has nothing. Confined to a log the server has
             marked complete, so the streaming path — and everything #722,
             #1271, #1547 and #1591 settled about it — is untouched, and this
             text is parsed and laid out exactly once. */
          <pre
            ref={setPre}
            data-testid={`log-pre-${phase}`}
            className="log-term rounded-lg p-4 text-sm font-mono whitespace-pre-wrap break-words fine:max-h-[var(--log-avail)] fine:overflow-y-auto"
          >
            {indexedLines.map((line, i) => (
              <div
                key={i}
                data-log-line={i}
                className={i === highlighted ? 'bg-amber-400/20 rounded-sm' : undefined}
                dangerouslySetInnerHTML={colorMode ? { __html: line.html } : undefined}
              >
                {colorMode ? undefined : line.text}
              </div>
            ))}
          </pre>
        ) : colorMode ? (
          <pre
            ref={setPre}
            data-testid={`log-pre-${phase}`}
            className="log-term rounded-lg p-4 text-sm font-mono whitespace-pre-wrap break-words fine:max-h-[var(--log-avail)] fine:overflow-y-auto"
            dangerouslySetInnerHTML={{ __html: htmlContent }}
          />
        ) : (
          <pre
            ref={setPre}
            data-testid={`log-pre-${phase}`}
            className="log-term rounded-lg p-4 text-sm font-mono whitespace-pre-wrap break-words fine:max-h-[var(--log-avail)] fine:overflow-y-auto"
          >
            {plainContent}
          </pre>
        )}
      </div>

    </div>
  )
}

// useSearchParams() requires a Suspense boundary or `next build` fails to
// statically analyse the route (Next 16). Matches the convention used by every
// other useSearchParams page (login, workspaces, labels, …).

/** Mode value -> i18n key. The API value is snake_case; the key is camel. */
function autoApplyModeKey(mode: string): string {
  return mode === 'create_update' ? 'createUpdate' : mode
}

export default function RunDetailPage() {
  return (
    <Suspense fallback={null}>
      <RunDetailPageInner />
    </Suspense>
  )
}

function RunDetailPageInner() {
  const t = useTranslations('runDetail')
  const { confirmTouchMutation } = useConfirm()
  // Root namespace, for the per-engine phase vocabulary (#1911). Every label on
  // this page that names a phase reads from here, so the pill, the status card,
  // the tabs and the buttons can never show two different words for one run.
  const tPhase = useTranslations()
  const locale = useLocale()
  // Shared with the workspace page — same four values, one set of labels.
  const tMode = useTranslations('common.autoApplyMode')
  const router = useRouter()
  const params = useParams()
  const workspaceId = params.id as string
  const runId = params.runId as string
  const [run, setRun] = useState<Run | null>(null)
  // Which engine's words this run is described in, and which of its surfaces
  // apply at all (#1911). Null until the run loads; every reader falls back to
  // Terraform, which is what the column defaults to.
  const runEngine = run?.attributes.engine
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [actionLoading, setActionLoading] = useState('')
  // The workspace's RBAC + lock state, for the drift-remediation button
  // (#1340). The run's own `permissions` block is state-based (can this run be
  // applied), not "may this user queue an apply" — so it cannot answer it.
  const [wsCanApply, setWsCanApply] = useState(false)
  // Plan-only runs need only can-queue-run; retrying one is queuing a plan (#1599).
  const [wsCanPlan, setWsCanPlan] = useState(false)
  // A destroy run is its own grant (run:apply-destroy); run:apply does not cover
  // it, so retrying one is gated on can-queue-destroy (#1634).
  const [wsCanDestroy, setWsCanDestroy] = useState(false)
  const [wsLocked, setWsLocked] = useState(false)

  const [planLog, setPlanLog] = useState<string | null>(null)
  const [applyLog, setApplyLog] = useState<string | null>(null)
  const [planHtml, setPlanHtml] = useState('')
  const [applyHtml, setApplyHtml] = useState('')
  // True once a plan-log response has carried ETX: the log is whole (#1590).
  // The index is built only then — a terminal run status is not the same
  // moment, because the follower keeps re-reading a finished phase until the
  // server marks it complete, and the `Plan: N to add…` line arrives with it.
  const [planLogComplete, setPlanLogComplete] = useState(false)
  const [planLogLoading, setPlanLogLoading] = useState(false)
  const [applyLogLoading, setApplyLogLoading] = useState(false)
  // The configure phase (#2144). A third pane rather than output folded into
  // the apply's: a composite run executes a SEPARATE configure Job whose log is
  // its own artifact, so there is nothing to fold.
  const [configureLog, setConfigureLog] = useState<string | null>(null)
  const [configureHtml, setConfigureHtml] = useState('')
  const [configureLogLoading, setConfigureLogLoading] = useState(false)
  // Bumped when the SSE `plan_summary_ready` event arrives so the
  // PlanAiSummary component refetches without forcing the whole run to
  // reload.
  const [aiSummaryRefresh, setAiSummaryRefresh] = useState(0)
  // Bumped when the deterministic cost estimate lands, so the Cost tab
  // re-fetches rather than keeping a mount-time 404 for ever (#2119).
  const [costRefresh, setCostRefresh] = useState(0)
  // Bumped on the SSE cost_summary_* events so CostAiSummary refetches live
  // (#871) without reloading the whole run.
  const [costSummaryRefresh, setCostSummaryRefresh] = useState(0)

  // Lightweight status of the AI analysis + policy checks, used by the
  // Overview summary cards and to decide whether the AI / OPA tabs appear.
  // The full panels in those tabs self-fetch as before; these are just the
  // at-a-glance rollups. `present:false` means the run has no such data (AI
  // disabled / no policy sets), so the corresponding tab is hidden.
  const [aiInfo, setAiInfo] = useState<{ present: boolean; status?: string; risk?: string } | null>(null)
  const [policyInfo, setPolicyInfo] = useState<
    { present: boolean; status?: string; passed?: number; total?: number; failed?: number } | null
  >(null)
  // Security-scan rollup (#1036) — drives the Overview card + Security tab
  // visibility. `present:false` means the run has no scan (scanning off).
  const [hostCount, setHostCount] = useState(0)
  const [securityInfo, setSecurityInfo] = useState<
    { present: boolean; status?: string; blocking?: number; engine?: string } | null
  >(null)

  // Cached log-read-url to avoid re-fetching plan/apply object each cycle
  const planLogUrl = useRef<string | null>(null)
  const applyLogUrl = useRef<string | null>(null)
  const configureLogUrl = useRef<string | null>(null)
  // Phase -> its cached capability URL. A table rather than a ternary chain:
  // the two readers below both had one, and a third phase meant editing both
  // in step. The URL is cached because it carries a signed capability the log
  // body is then fetched with, credential-less.
  const LOG_URL_REFS: Record<LogPhase, React.MutableRefObject<string | null>> = {
    plan: planLogUrl,
    apply: applyLogUrl,
    configure: configureLogUrl,
  }
  // One follower per phase (#1591): owns the offset, the fetch serialisation,
  // the live poll while the phase streams, and following a finished phase's
  // log until the server marks it complete. See web/src/lib/log-follower.ts.
  const planFollower = useRef<LogFollower | null>(null)
  const applyFollower = useRef<LogFollower | null>(null)
  const configureFollower = useRef<LogFollower | null>(null)

  const searchParams = useSearchParams()
  const tabParam = searchParams.get('tab')
  // #2413 F17. Read once, as `view` is: `LogPanel` owns the live value and
  // writes it back through `switchHost`.
  const hostParam = searchParams.get('host') ?? ''

  // Top-level view (#721): this is a faithful split — everything that was on
  // the single-scroll run page stays on the default "Overview" view exactly as
  // before (banners, policy, plan-summary, AI, actions, details, timeline,
  // resource usage); ONLY the plan and apply logs move to their own top-level
  // tabs (Plan Log / Apply Log). Nothing that was visible becomes hidden.
  // Deep-link preservation: a legacy `?tab=plan|apply` link (and the
  // transitional `?view=logs`/`?view=details`) with no explicit log view maps
  // onto the matching tab, so old links from the runs list and the
  // confirm-redirect keep working.
  const viewParam = searchParams.get('view')
  const KNOWN_VIEWS: RunView[] = [
    'overview',
    'ai',
    'opa',
    'security',
    'impact',
    'cost',
    'hosts',
    'configure',
    'plan',
    'apply',
    'details',
  ]
  const initialView: RunView = KNOWN_VIEWS.includes(viewParam as RunView)
    ? (viewParam as RunView)
    : viewParam === 'logs' || tabParam === 'plan'
      ? 'plan'
      : tabParam === 'apply'
        ? 'apply'
        : 'overview'
  const [activeView, setActiveView] = useState<RunView>(initialView)
  // Whether the run has loaded yet, for the "decide once" half of #2509. A
  // ref rather than state: it must not re-render, and the poll loop calls
  // `loadRun` repeatedly -- so without it the view would snap back on every
  // refresh, which is the tab jumping under the reader that the issue forbids.
  const firstLoad = useRef(true)

  /** Put the per-host filter in the URL, so the filtered log has an address.
   *
   *  Deliberately does NOT clear on a view change: switching to the plan log
   *  and back should bring the filter with you, and no other view reads the
   *  param -- the picker is gated on the log carrying host tags, which only a
   *  configure from a current runner does. */
  const switchHost = useCallback((host: string) => {
    const url = new URL(window.location.href)
    if (host) url.searchParams.set('host', host)
    else url.searchParams.delete('host')
    window.history.replaceState({}, '', url.toString())
  }, [])

  const switchView = useCallback((view: RunView) => {
    setActiveView(view)
    const url = new URL(window.location.href)
    url.searchParams.set('view', view)
    url.searchParams.delete('tab') // superseded by `view`
    window.history.replaceState({}, '', url.toString())
    window.scrollTo({ top: 0 })
  }, [])

  const loadRun = useCallback(async () => {
    try {
      const res = await apiFetch(`/api/v1/runs/${runId}`)
      if (!res.ok) throw new Error(t('errors.loadRun'))
      const data = await res.json()
      setRun(data.data)
      // The default view, chosen from what the run IS -- ONCE, on the first
      // load (#2509). A configure-only run has no plan and no apply, so the
      // configure log is the only log it has and is what the reader came for;
      // today that cost an extra click every time, including straight after
      // queuing the configure.
      //
      // `?view=` / `?tab=` always win, so a deep link is untouched. And the
      // choice is made on the FIRST load only -- the `firstLoad` guard -- so a
      // later poll cannot move a tab under somebody reading Overview, which is
      // the constraint the issue is explicit about.
      if (firstLoad.current) {
        firstLoad.current = false
        if (!viewParam && !tabParam) {
          const pick = initialRunView({
            runKind: data.data?.attributes?.['run-kind'],
            status: data.data?.attributes?.status,
            statusTimestamps: data.data?.attributes?.['status-timestamps'],
          })
          // Through `switchView`, so the URL says what is on screen: the view
          // the page chose is then addressable, shareable and survives a
          // reload, which a state-only choice is not. `replaceState`, so no
          // history entry is pushed and Back still leaves the run page.
          if (pick) switchView(pick)
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : t('errors.loadRun'))
    } finally {
      setLoading(false)
    }
  }, [runId, t, viewParam, tabParam, switchView])

  // Overview rollups for AI + policy (see aiInfo/policyInfo above).
  const loadAiInfo = useCallback(async () => {
    try {
      const res = await apiFetch(`/api/terrapod/v1/runs/${runId}/plan-summary`)
      if (res.status === 404) { setAiInfo({ present: false }); return }
      if (!res.ok) return
      const d = await res.json()
      const a = d.data?.attributes
      setAiInfo({ present: true, status: a?.status, risk: a?.['risk-level'] })
    } catch {
      /* rollup is best-effort chrome */
    }
  }, [runId])

  const loadPolicyInfo = useCallback(async () => {
    try {
      const res = await apiFetch(`/api/terrapod/v1/runs/${runId}/policy-evaluations`)
      if (!res.ok) return
      const d = await res.json()
      const evals = (d.data || []) as unknown[]
      const s = d.meta?.summary
      setPolicyInfo({
        present: evals.length > 0,
        status: s?.status,
        passed: s?.passed,
        total: s?.total,
        failed: s?.failed,
      })
    } catch {
      /* rollup is best-effort chrome */
    }
  }, [runId])

  // Per-host results (#1928). Only the COUNT is needed here -- the panel
  // fetches the rows -- because the tab is gated on there being any, which is
  // what keeps a terraform or pulumi run from showing it at all.
  const loadHostCount = useCallback(async () => {
    try {
      const res = await apiFetch(`/api/v1/runs/${runId}/host-results`)
      if (!res.ok) {
        setHostCount(0)
        return
      }
      const d = await res.json()
      setHostCount(d.meta?.pagination?.['total-count'] ?? (d.data || []).length)
    } catch {
      /* the tab is chrome: an unreachable read hides it rather than erroring */
    }
  }, [runId])

  const loadSecurityInfo = useCallback(async () => {
    // Checkov and Trivy read Terraform plan JSON, so an engine that produces
    // none is never scanned and the API refuses to enable scanning on its
    // workspaces at all (#1567). Not asking is the honest form of that: the
    // card and the tab stay absent rather than appearing empty (#1911).
    if (vocabularyFor(runEngine) !== DEFAULT_ENGINE) { setSecurityInfo({ present: false }); return }
    try {
      const res = await apiFetch(`/api/terrapod/v1/runs/${runId}/security-scan`)
      if (!res.ok) { setSecurityInfo({ present: false }); return }
      const d = await res.json()
      const a = d.data?.attributes
      const s = d.meta?.summary
      setSecurityInfo({
        present: !!a,
        status: s?.status,
        blocking: a?.summary?.blocking,
        engine: a?.engine,
      })
    } catch {
      /* rollup is best-effort chrome */
    }
  }, [runId, runEngine])

  useEffect(() => {
    if (!getAuthState()) { router.push('/login'); return }
    loadRun()
  }, [router, loadRun])

  // Workspace RBAC + lock, for the drift-remediation button (#1340). The run's
  // own `permissions` block is state-based ("can this run be applied"), not
  // "may this user queue an apply", so it cannot answer this. Best-effort: if
  // the fetch fails the button simply does not appear, which is the safe
  // direction — never offer an apply we cannot stand behind.
  useEffect(() => {
    let cancelled = false
    apiFetch(`/api/v1/workspaces/${workspaceId}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (cancelled || !d?.data?.attributes) return
        setWsCanApply(!!d.data.attributes.permissions?.['can-queue-apply'])
        setWsCanPlan(!!d.data.attributes.permissions?.['can-queue-run'])
        setWsCanDestroy(!!d.data.attributes.permissions?.['can-queue-destroy'])
        setWsLocked(!!d.data.attributes.locked)
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [workspaceId])

  // Keep the Overview rollups fresh: AI on mount + whenever a summary
  // lifecycle SSE event bumps aiSummaryRefresh; policy on mount + whenever the
  // run status changes (evals land during planning / an override can unblock).
  useEffect(() => { loadAiInfo() }, [loadAiInfo, aiSummaryRefresh])
  useEffect(() => { loadPolicyInfo() }, [loadPolicyInfo, run?.attributes.status])
  useEffect(() => { loadSecurityInfo() }, [loadSecurityInfo, run?.attributes.status])
  // Re-read on a status change: a configure's rows land when it finishes, so a
  // page opened while it was still running would otherwise never show the tab.
  useEffect(() => { loadHostCount() }, [loadHostCount, run?.attributes.status])

  // Real-time updates via SSE — reload the run on a status change OR on `run_updated`
  // (a column written outside a transition), and refresh logs on `log_updated`.
  const { connected: sseConnected } = useRunEvents(workspaceId, useCallback((event) => {
    const bareId = runId.replace(/^run-/, '')
    // `run_updated` carries no status change: it means a column the page
    // renders was written outside a transition (#2119). Three artifact uploads
    // do that, and on the Terraform path two of them land AFTER the
    // plan-result POST that drove the status change — so without this the
    // Changes and Cost cards stay empty until the operator reloads.
    if (
      event.event === 'reconnect' ||
      ((event.event === 'run_status_change' || event.event === 'run_updated') &&
        event.run_id === bareId)
    ) {
      loadRun()
    }
    // The Cost tab fetches its own estimate, and its effect keys only on the
    // run id — so a panel mounted while the run was still planning kept the
    // 404 it got for the life of the page. Bump it when the estimate lands.
    if (event.event === 'run_updated' && event.run_id === bareId && event.changed === 'cost-estimate') {
      setCostRefresh((n) => n + 1)
    }
    if (event.event === 'log_updated' && event.run_id === bareId) {
      if (event.phase === 'plan') loadPlanLog()
      else if (event.phase === 'apply') loadApplyLog()
      else if (event.phase === 'configure') {
        loadConfigureLog()
        // `last-output-at` is on the run document, recomputed per read from the
        // progress marker in Redis (`runs.py`'s `last_output_at`), so the log
        // refresh alone left it frozen at whatever it said on mount -- and
        // because the relative time re-renders, it then counted UPWARD while
        // output was actively arriving. The listener answers the reconciler's
        // `stream_logs` every cycle whether or not ansible produced anything,
        // so this fires about every ten seconds for the life of a configure,
        // which is the cadence the indicator needs. Nothing extra is published
        // server-side for the same reason.
        loadRun()
      }
    }
    // Any of the summary-lifecycle events should trigger a refetch
    // (pending, ready, errored, skipped, message_posted). The
    // component handles rendering for each status.
    if (
      [
        'plan_summary_ready',
        'plan_summary_pending',
        'plan_summary_errored',
        'plan_summary_skipped',
        'plan_summary_message_posted',
      ].includes(event.event) && event.run_id === bareId
    ) {
      setAiSummaryRefresh((n) => n + 1)
    }
    // AI cost-estimate lifecycle events (incl. a chat turn) → refetch the
    // CostAiSummary panel + its chat thread.
    if (
      [
        'cost_summary_ready',
        'cost_summary_pending',
        'cost_summary_errored',
        'cost_summary_skipped',
        'cost_summary_message_posted',
      ].includes(event.event) && event.run_id === bareId
    ) {
      setCostSummaryRefresh((n) => n + 1)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps -- the callback is deliberately referentially stable — adding the loader would re-create it every render and churn the SSE subscription
  }, [runId, loadRun]))

  // Each phase's follower is told where its phase is on every status change.
  // `streaming` runs the incremental poll (#722): SSE `log_updated` events are
  // the primary trigger, but they can be missed (dropped connection, coalesced
  // bursts), so a cheap offset-based poll guarantees the client catches up.
  // `finished` keeps fetching with a bounded backoff until the server sends
  // the end-of-log marker (#1591): the stored log, with its tail, is uploaded
  // after the run has already turned terminal, so one fetch at the transition
  // usually lands before it and would otherwise never be repeated.
  useEffect(() => {
    if (!run) return
    // Read the phase, not the raw status: in the Terraform Enterprise vocabulary
    // a held run reports `policy_override` and the like, which is still the plan
    // phase (#1704). A held run's plan has finished, so its log is complete.
    const status = phaseOf(run.attributes.status)
    const held = gateOf(run.attributes) !== null
    if (['planning', 'planned', 'confirmed', 'applying', 'canceling', 'applied', 'errored', 'canceled', 'discarded'].includes(status)) {
      getPlanFollower().setPhase(
        status === 'planning' && !held ? 'streaming' : status === 'planning' || PLAN_PHASE_DONE.includes(status) ? 'finished' : 'idle',
      )
      setPlanLogLoading(prev => planLog === null ? true : prev)
      loadPlanLog(true).finally(() => setPlanLogLoading(false))
    } else {
      getPlanFollower().setPhase('idle')
    }
    if (['applying', 'canceling', 'applied', 'errored'].includes(status) && !run.attributes['plan-only']) {
      getApplyFollower().setPhase(
        status === 'applying' ? 'streaming' : status === 'canceling' ? 'idle' : 'finished',
      )
      setApplyLogLoading(prev => applyLog === null ? true : prev)
      loadApplyLog(true).finally(() => setApplyLogLoading(false))
    } else {
      getApplyFollower().setPhase('idle')
    }
    // `configuring` appears in NEITHER list above, so before this both
    // followers went idle for a configuring run and its log was unreachable
    // for that reason as well as for having no route (#2144).
    if (run.attributes['is-configure'] && CONFIGURE_VISIBLE.includes(status)) {
      getConfigureFollower().setPhase(
        status === 'configuring' ? 'streaming' : status === 'canceling' ? 'idle' : 'finished',
      )
      setConfigureLogLoading(prev => configureLog === null ? true : prev)
      loadConfigureLog(true).finally(() => setConfigureLogLoading(false))
    } else {
      getConfigureFollower().setPhase('idle')
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps -- deliberately keyed on the run's id + status — depending on the log state or the loaders would loop, since this effect is what sets them
  }, [run?.id, run?.attributes.status, run?.attributes['blocked-by']])

  // Stop the followers' timers when the page goes away.
  useEffect(() => () => {
    planFollower.current?.dispose()
    applyFollower.current?.dispose()
    configureFollower.current?.dispose()
  }, [])

  async function fetchLogUrl(phase: LogPhase): Promise<string | null> {
    const urlRef = LOG_URL_REFS[phase]
    if (urlRef.current) return urlRef.current
    // The sub-resource is named for the phase on every one of the three, so
    // the phase IS the endpoint rather than something mapped to it.
    const res = await apiFetch(`/api/terrapod/v1/runs/${runId}/${phase}`)
    if (!res.ok) return null
    const data = await res.json()
    const obj = data.data as PlanApply
    const url = obj.attributes['log-read-url']
    if (url) urlRef.current = url
    return url
  }

  /** Read one phase's log from `offset`; null when it is not available yet. */
  async function readLog(phase: LogPhase, offset: number, fresh: boolean): Promise<Uint8Array | null> {
    const urlRef = LOG_URL_REFS[phase]
    if (fresh) urlRef.current = null
    const url = await fetchLogUrl(phase)
    if (!url) return null
    const logRes = await fetch(`${url}?offset=${offset}`)
    if (!logRes.ok) return null
    return new Uint8Array(await logRes.arrayBuffer())
  }

  function getPlanFollower(): LogFollower {
    if (!planFollower.current) {
      planFollower.current = createLogFollower({
        read: (offset, fresh) => readLog('plan', offset, fresh),
        onText: (chunk) => {
          const html = ansiConverter.toHtml(chunk)
          // Always a whole replace: the follower reads from offset 0 on every
          // fetch, because the live snapshot is a SLIDING window.
          setPlanLog(chunk || null)
          setPlanHtml(html)
          // Read after the text is applied, so "complete" can never be true for
          // a log the viewer has not been given yet (#1590). A reset clears it
          // in the follower, so a refetched log stops being complete until its
          // ETX arrives again.
          setPlanLogComplete(planFollower.current?.isComplete() ?? false)
        },
      })
    }
    return planFollower.current
  }

  function getApplyFollower(): LogFollower {
    if (!applyFollower.current) {
      applyFollower.current = createLogFollower({
        read: (offset, fresh) => readLog('apply', offset, fresh),
        onText: (chunk) => {
          const html = ansiConverter.toHtml(chunk)
          // Always a whole replace: the follower reads from offset 0 on every
          // fetch, because the live snapshot is a SLIDING window.
          setApplyLog(chunk || null)
          setApplyHtml(html)
        },
      })
    }
    return applyFollower.current
  }

  function getConfigureFollower(): LogFollower {
    if (!configureFollower.current) {
      configureFollower.current = createLogFollower({
        read: (offset, fresh) => readLog('configure', offset, fresh),
        onText: (chunk) => {
          // The raw text is kept as well as the HTML, because the per-host
          // filter works on the text: the tag is in the bytes, and parsing
          // highlighted HTML to find it would be parsing our own output twice.
          const html = ansiConverter.toHtml(chunk)
          // Always a whole replace: the follower reads from offset 0 on every
          // fetch, because the live snapshot is a SLIDING window.
          setConfigureLog(chunk || null)
          setConfigureHtml(html)
        },
      })
    }
    return configureFollower.current
  }

  function loadConfigureLog(reset = false): Promise<void> {
    return getConfigureFollower().fetch(reset)
  }

  function loadPlanLog(reset = false): Promise<void> {
    return getPlanFollower().fetch(reset)
  }

  function loadApplyLog(reset = false): Promise<void> {
    return getApplyFollower().fetch(reset)
  }

  // The same engine the loaders above keyed on, under the name the render half
  // reads it by.
  const engine = runEngine
  const word = (name: string) => engineWord(tPhase, engine, name)
  // A status that names a phase belongs to the engine; everything else (queued,
  // errored, canceled…) is the platform's own and reads the same either way.
  const statusLabel = (status: string) =>
    PHASE_STATUSES.has(status)
      ? tPhase(phaseKey(engine, 'runStatus', status))
      : t.has(`status.${status}`)
        ? t(`status.${status}`)
        : status

  async function handleAction(action: 'confirm' | 'discard' | 'cancel' | 'retry') {
    setActionLoading(action)
    setError('')
    try {
      // "apply" is what confirms a planned run — the TFE V2 verb, kept.
      //
      // The PREFIX is native for all four. These endpoints are served on both
      // surfaces, and the TFE one answers 404 for any workspace that is not
      // Terraform (#1904) — so on /api/v2 the primary apply gate was
      // unreachable for a Pulumi run, from the page that is its only UI.
      // A person operating a Pulumi stack is not a `go-tfe` client.
      const apiAction = action === 'confirm' ? 'apply' : action
      const prefix = '/api/v1'
      const res = await apiFetch(`${prefix}/runs/${runId}/actions/${apiAction}`, { method: 'POST' })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        throw new Error(data.detail || t(`errors.action.${action}`))
      }
      if (action === 'retry') {
        const data = await res.json()
        const newRunId = data?.data?.id
        if (newRunId) {
          router.push(`/workspaces/${workspaceId}/runs/${newRunId}`)
          return
        }
      }
      // Confirm = applies — jump straight to the Apply Log tab so the user
      // watches the apply stream instead of staying on the overview.
      if (action === 'confirm') {
        switchView('apply')
      }
      await loadRun()
    } catch (err) {
      setError(err instanceof Error ? err.message : t(`errors.action.${action}`))
    } finally {
      setActionLoading('')
    }
  }

  // Touch is a fat-finger danger zone — a stray tap on Apply/Discard/Cancel/
  // Retry mutates infra or state. On a touch device (phone, tablet, foldable —
  // any width) gate every state-changing action behind the browser-native
  // confirm(); with a precise pointer (mouse/trackpad) execute immediately.
  // Keyed on pointer, not width, so a wide touch tablet is still guarded.
  function requestAction(action: 'confirm' | 'discard' | 'cancel' | 'retry') {
    const prompts: Record<string, string> = {
      // Apply and discard name a phase; cancel and retry name the run itself.
      confirm: word('confirmApply'),
      discard: word('confirmDiscard'),
      cancel: t('confirm.cancel'),
      retry: t('confirm.retry'),
    }
    if (!confirmTouchMutation(prompts[action])) return
    handleAction(action)
  }


  function formatTimestamp(iso: string | undefined): string {
    if (!iso) return '-'
    return new Date(iso).toLocaleString()
  }

  if (loading) return <><NavBar /><main className="px-4 sm:px-6 lg:px-8 py-8 max-w-6xl mx-auto"><LoadingSpinner /></main></>
  if (!run) return <><NavBar /><main className="px-4 sm:px-6 lg:px-8 py-8 max-w-6xl mx-auto"><ErrorBanner message={t('notFound')} /></main></>

  // Logic keys on the phase, whichever vocabulary the API used; the display
  // keys on what holds the run (#1704).
  const reportedStatus: string = run.attributes.status
  const attrs = { ...run.attributes, status: phaseOf(reportedStatus) }
  const gate = gateOf(run.attributes)
  const actions = attrs.actions
  const timestamps = attrs['status-timestamps'] || {}

  // ── Tabs (#721) — AI + OPA appear only when the run has them; Apply only
  // for plan+apply runs. `view` clamps to Overview if the active tab isn't
  // available (e.g. a deep link to ?view=ai on a run with no AI summary).
  // Labels shorten below `md` so all six tabs need less horizontal scroll on a
  // phone ("Plan"/"Apply" vs "Plan Log"/"Apply Log"); desktop keeps the full
  // words. The " Log" suffix is CSS-hidden on mobile — one DRY label.
  const planLabel = tPhase.rich(phaseKey(engine, 'words', 'tabPlanLabel'), {
    log: (chunks) => <span className="hidden md:inline"> {chunks}</span>,
  })
  const applyLabel = tPhase.rich(phaseKey(engine, 'words', 'tabApplyLabel'), {
    log: (chunks) => <span className="hidden md:inline"> {chunks}</span>,
  })
  // The same treatment, from `runDetail` rather than the phase vocabulary:
  // "Configure" does not vary by engine, because a configure is a phase and
  // not an engine with phases of its own. `phases.*` has entries for terraform
  // and pulumi only, so a vocabulary lookup here would fall back to
  // Terraform's words and label this pane "Apply log".
  const configureLabel = t.rich('tabs.configureLabel', {
    log: (chunks) => <span className="hidden md:inline"> {chunks}</span>,
  })
  // Each tab carries a rich label (for the desktop bar) AND a plain-text label
  // (for the mobile <select>, whose <option>s can't hold JSX).
  // Tab order (#1036 review): Overview → Plan → Cost → Security → OPA → Impact
  // → AI → Details → Apply. The AI tab is the capstone SYNTHESIS — it consumes
  // the deterministic signals (plan, cost, scan) — so it sits AFTER everything
  // that feeds it, just past Impact. Plan is early (you review the change
  // first); Apply is last (it only exists post-apply). OPA rides next to
  // Security as the other governance gate. The AI tab shows if EITHER AI engine
  // has output — the plan summary or the architecture critique. Conditional tabs
  // collapse out when their data is absent.
  const tabs: [RunView, React.ReactNode, string][] = [
    ['overview', t('tabs.overview'), t('tabs.overview')],
    ['plan', planLabel, word('tabPlanFull')],
    ...((attrs['has-cost-estimate']
      ? [['cost', t('tabs.cost'), t('tabs.costFull')]]
      : []) as [RunView, React.ReactNode, string][]),
    ...((securityInfo?.present
      ? [['security', t('tabs.security'), t('tabs.securityFull')]]
      : []) as [RunView, React.ReactNode, string][]),
    ...((policyInfo?.present ? [['opa', t('tabs.opa'), t('tabs.opaFull')]] : []) as [RunView, React.ReactNode, string][]),
    ...((attrs['has-json-output']
      ? [['impact', t('tabs.impact'), t('tabs.impactFull')]]
      : []) as [RunView, React.ReactNode, string][]),
    // Per-host results (#1928). Data-gated, not flagged: a terraform or pulumi
    // run has no hosts, so the tab simply is not there and such a deployment
    // pays nothing for Ansible -- the same rule the Cost/Security/OPA tabs
    // follow (#1986).
    ...((hostCount > 0
      ? [['hosts', t('tabs.hosts'), t('tabs.hostsFull')]]
      : []) as [RunView, React.ReactNode, string][]),
    // Also present when the AI policy gate (#1766) holds this run. A run held
    // waiting for a verdict has no summary yet, so gating the tab on the
    // summary alone would hide the only page that says why it is held.
    ...((aiInfo?.present || gate === 'ai-policy'
      ? [['ai', t('tabs.ai'), t('tabs.aiFull')]]
      : []) as [RunView, React.ReactNode, string][]),
    ['details', t('tabs.details'), t('tabs.details')],
    ...((attrs['plan-only'] ? [] : [['apply', applyLabel, word('tabApplyFull')]]) as [RunView, React.ReactNode, string][]),
    // The configure log (#2144). Data-gated on the run carrying a configure,
    // not on a flag: a terraform or pulumi run has no configure phase, so the
    // tab is simply not there -- the same rule as the Hosts tab above.
    //
    // It is LAST because that is the order the phases run in: a composite
    // applies and then configures, so the pane sits after the apply's.
    // "Configure" is phase-neutral vocabulary rather than an engine's word --
    // a configure is a phase, not an engine with phases of its own -- so it
    // comes from `runDetail.tabs` and not from the phase vocabulary.
    ...((attrs['is-configure']
      ? [['configure', configureLabel, t('tabs.configureFull')]]
      : []) as [RunView, React.ReactNode, string][]),
  ]
  const availableViews = new Set(tabs.map((t) => t[0]))
  const view: RunView = availableViews.has(activeView) ? activeView : 'overview'

  // ── Overview summary cards ──────────────────────────────────────────
  const ps = attrs['plan-summary']
  // Money stays LTR + locale-formatted, matching CostPanel's own formatting so
  // the card and the tab it opens never disagree on the figure.
  const costRange = (() => {
    const lo = attrs['cost-monthly-min']
    const hi = attrs['cost-monthly-max']
    if (typeof lo !== 'number') return ''
    const money = (n: number) =>
      new Intl.NumberFormat(locale, {
        style: 'currency',
        currency: attrs['cost-currency'] || 'USD',
        maximumFractionDigits: 2,
      }).format(n)
    return typeof hi === 'number' && hi !== lo ? `${money(lo)} – ${money(hi)}` : money(lo)
  })()

  const changeCard: { value: React.ReactNode; sub?: string; tone: CardTone } = (() => {
    if (attrs['has-changes'] === false && !attrs['plan-only'] && ['planned', 'applied'].includes(attrs.status)) {
      return { value: t('changes.noChanges'), tone: 'neutral' }
    }
    if (ps) {
      // Colour-coded counts (add=green, change=amber, destroy=red,
      // replace=orange, import=blue) read far faster than a flat "+2 ~1 -3",
      // with a plain-English breakdown underneath now there's room for it.
      const segs: { k: string; sym: string; n: number; cls: string; word: string }[] = [
        { k: 'add', sym: '+', n: ps.add, cls: 'text-green-400', word: t('changes.toAdd') },
        { k: 'change', sym: '~', n: ps.change, cls: 'text-amber-400', word: t('changes.toChange') },
        { k: 'destroy', sym: '−', n: ps.destroy, cls: 'text-red-400', word: t('changes.toDestroy') },
        { k: 'replace', sym: '±', n: ps.replace, cls: 'text-orange-400', word: t('changes.toReplace') },
        { k: 'import', sym: '↓', n: ps.import, cls: 'text-indigo-400', word: t('changes.toImport') },
      ].filter((s) => s.n > 0)
      if (segs.length === 0) return { value: t('changes.noChanges'), tone: 'neutral' }
      return {
        value: (
          <span className="flex flex-wrap gap-x-3 gap-y-0.5 tabular-nums">
            {segs.map((s) => (
              <span key={s.k} className={s.cls}>
                {s.sym}
                {s.n}
              </span>
            ))}
          </span>
        ),
        sub: segs.map((s) => `${s.n} ${s.word}`).join(', '),
        tone: 'neutral',
      }
    }
    if (!gate && ['pending', 'queued', 'planning'].includes(attrs.status)) return { value: word('changesPlanning'), tone: 'neutral' }
    return { value: '—', tone: 'neutral' }
  })()

  const aiCard: { value: string; sub?: string; tone: CardTone; clickable: boolean } = (() => {
    if (!aiInfo) return { value: '…', tone: 'neutral', clickable: false }
    if (!aiInfo.present) return { value: t('ai.notAvailable'), tone: 'neutral', clickable: false }
    switch (aiInfo.status) {
      case 'ready':
        return {
          value: t('ai.ready'),
          sub: aiInfo.risk ? t('ai.riskSub', { risk: aiInfo.risk }) : undefined,
          tone: aiInfo.risk === 'high' || aiInfo.risk === 'critical' ? 'bad' : aiInfo.risk === 'medium' ? 'warn' : 'good',
          clickable: true,
        }
      case 'pending':
        return { value: t('ai.generating'), tone: 'active', clickable: true }
      case 'skipped':
        return { value: t('ai.skipped'), tone: 'neutral', clickable: true }
      case 'errored':
        return { value: t('ai.failed'), tone: 'bad', clickable: true }
      default:
        return { value: aiInfo.status ?? t('ai.available'), tone: 'neutral', clickable: true }
    }
  })()

  const policyCard: { value: string; sub?: string; tone: CardTone; clickable: boolean } = (() => {
    if (!policyInfo) return { value: '…', tone: 'neutral', clickable: false }
    if (!policyInfo.present) return { value: t('policy.none'), tone: 'neutral', clickable: false }
    if (policyInfo.status === 'blocked') return { value: t('policy.blocked'), sub: t('policy.failedSub', { count: policyInfo.failed ?? 0 }), tone: 'bad', clickable: true }
    if ((policyInfo.failed ?? 0) > 0)
      return { value: t('policy.advisoryIssues'), sub: t('policy.passedSub', { passed: policyInfo.passed ?? 0, total: policyInfo.total ?? 0 }), tone: 'warn', clickable: true }
    return { value: t('policy.passed'), sub: `${policyInfo.passed}/${policyInfo.total}`, tone: 'good', clickable: true }
  })()

  const securityCard: { value: string; sub?: string; tone: CardTone; clickable: boolean } = (() => {
    if (!securityInfo) return { value: '…', tone: 'neutral', clickable: false }
    if (!securityInfo.present) return { value: t('security.none'), tone: 'neutral', clickable: false }
    if (securityInfo.status === 'blocked')
      return { value: t('security.blocked'), sub: t('security.blockingSub', { count: securityInfo.blocking ?? 0 }), tone: 'bad', clickable: true }
    return { value: t('security.passed'), tone: 'good', clickable: true }
  })()

  const resourceCard: { value: string; sub?: string; tone: CardTone } = (() => {
    const exit = attrs['runner-exit-status']
    const peak = attrs['peak-memory-bytes']
    if (exit === 'oom' || exit === 'killed') return { value: t('resources.overLimit'), sub: t('resources.oomKilled'), tone: 'bad' }
    if (peak != null) {
      const limit = parseMemoryToBytes(attrs['resource-memory']) * 2
      const pct = Number.isFinite(limit) && limit > 0 ? Math.round((peak / limit) * 100) : null
      const tone: CardTone = pct == null ? 'neutral' : pct >= 95 ? 'bad' : pct >= 80 ? 'warn' : 'good'
      const label = pct == null ? t('resources.recorded') : pct >= 95 ? t('resources.nearLimit') : pct >= 80 ? t('resources.high') : t('resources.withinLimits')
      return { value: label, sub: `${humanBytes(peak)}${pct != null ? ` · ${pct}%` : ''}`, tone }
    }
    return { value: '—', tone: 'neutral' }
  })()

  // A drift run that found drift is the one case where the obvious next step
  // is a fresh remediation run, so offer it right there (#1340). Not shown
  // when drift found nothing — there is nothing to fix, and an apply button
  // would only invite a pointless run.
  const showRemediateDrift =
    attrs['is-drift-detection'] &&
    attrs['has-changes'] === true &&
    wsCanApply &&
    !wsLocked

  // A retry is a new run, so it needs what queuing that run needs: a plan for
  // a plan-only run, a destroy for a destroy run, an apply otherwise (#1599,
  // #1634). The run's own `is-retryable` says only that its state allows it;
  // offering the button to someone the API will refuse is the thing #1340
  // stopped doing for drift remediation.
  const canRetry =
    actions['is-retryable'] &&
    (attrs['plan-only'] ? wsCanPlan : attrs['is-destroy'] ? wsCanDestroy : wsCanApply)

  const hasActions =
    showRemediateDrift ||
    actions['is-confirmable'] ||
    actions['is-discardable'] ||
    actions['is-cancelable'] ||
    canRetry

  // Status pills — reused in the desktop header (top-right) and, on mobile, in
  // the combined status+actions row below the title (one row, not two).
  const statusBadges = (
    <>
      {attrs['is-destroy'] && (
        <span className="inline-flex items-center px-3 py-1 rounded-full text-sm font-medium bg-red-900/50 text-red-300">
          {t('badge.destroy')}
        </span>
      )}
      {attrs['plan-only'] && !attrs['is-destroy'] && (
        <span className="inline-flex items-center px-3 py-1 rounded-full text-sm font-medium bg-cyan-900/50 text-cyan-300">
          {word('badgePlanOnly')}
        </span>
      )}
      {/* Not exclusive with the two above: a saved plan can be a destroy, and
          this is the badge that explains why the workspace is free while this
          run sits at `planned`. */}
      {attrs['save-plan'] && (
        <span
          className="inline-flex items-center px-3 py-1 rounded-full text-sm font-medium bg-violet-900/50 text-violet-300"
          title={t('badge.savedPlanHint')}
        >
          {t('badge.savedPlan')}
        </span>
      )}
      {gate ? (
        <span className="inline-flex items-center px-3 py-1 rounded-full text-sm font-medium bg-amber-900/50 text-amber-300">
          {t('status.awaitingDecision')}
        </span>
      ) : (
        <span className={`inline-flex items-center px-3 py-1 rounded-full text-sm font-medium ${runChipClass(attrs)}`}>
          {isNoChangesRun(attrs) ? t('changes.noChanges') : statusLabel(attrs.status)}
        </span>
      )}
    </>
  )

  // Primary run actions — shared between the desktop bar and the mobile row.
  // Labels go terse below `md` (Apply / Retry / Cancel) and full at `md+`
  // (Confirm & Apply / Retry Run / Cancel Run). `requestAction` inserts the
  // mobile confirm step; desktop runs immediately.
  async function remediateDrift() {
    // Deliberately a NEW run rather than applying this one: a drift run is
    // plan-only and its plan is a detection artifact, so the right output is an
    // ordinary run against current config with default options.
    if (!confirmTouchMutation(word('driftRemediateConfirm'))) return
    setActionLoading('remediate')
    try {
      const res = await apiFetch('/api/v1/runs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/vnd.api+json' },
        body: JSON.stringify({
          data: {
            type: 'runs',
            attributes: { 'plan-only': false, message: t('drift.remediateMessage') },
            relationships: { workspace: { data: { type: 'workspaces', id: workspaceId } } },
          },
        }),
      })
      if (!res.ok) {
        const d = await res.json().catch(() => ({}))
        throw new Error(d.detail || t('drift.remediateFailed'))
      }
      const newId = (await res.json().catch(() => null))?.data?.id
      if (newId) router.push(`/workspaces/${workspaceId}/runs/${newId}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : t('drift.remediateFailed'))
    } finally {
      setActionLoading('')
    }
  }

  const actionButtons = (
    <>
      {showRemediateDrift && (
        <button
          onClick={remediateDrift}
          disabled={!!actionLoading}
          className="px-3 md:px-4 py-2 rounded-lg text-sm font-medium bg-amber-500 hover:bg-amber-500/80 disabled:bg-amber-900/40 disabled:text-amber-600/70 text-black transition-colors"
          title={word('driftRemediateTitle')}
        >
          {actionLoading === 'remediate' ? t('actions.queuing') : word('driftRemediate')}
        </button>
      )}
      {canRetry && (
        <button
          onClick={() => requestAction('retry')}
          disabled={!!actionLoading}
          className="px-3 md:px-4 py-2 rounded-lg text-sm font-medium bg-brand-600 hover:bg-brand-600/80 disabled:bg-brand-800 disabled:text-brand-400 text-white transition-colors"
        >
          {actionLoading === 'retry' ? t('actions.retrying') : (
            <>
              <span className="md:hidden">{t('actions.retryShort')}</span>
              <span className="hidden md:inline">{t('actions.retryFull')}</span>
            </>
          )}
        </button>
      )}
      {actions['is-confirmable'] && (
        <button
          onClick={() => requestAction('confirm')}
          disabled={!!actionLoading}
          className="px-3 md:px-4 py-2 rounded-lg text-sm font-medium bg-green-500 hover:bg-green-500/80 disabled:bg-green-800 disabled:text-green-400 text-black transition-colors"
        >
          {actionLoading === 'confirm' ? t('actions.confirming') : (
            <>
              <span className="md:hidden">{word('actionConfirmShort')}</span>
              <span className="hidden md:inline">{word('actionConfirmFull')}</span>
            </>
          )}
        </button>
      )}
      {actions['is-discardable'] && (
        <button
          onClick={() => requestAction('discard')}
          disabled={!!actionLoading}
          className="px-3 md:px-4 py-2 rounded-lg text-sm font-medium bg-slate-700 hover:bg-slate-600 disabled:bg-slate-800 disabled:text-slate-400 text-slate-200 transition-colors"
        >
          {actionLoading === 'discard' ? t('actions.discarding') : t('actions.discard')}
        </button>
      )}
      {actions['is-cancelable'] && (
        <button
          onClick={() => requestAction('cancel')}
          disabled={!!actionLoading}
          className="px-3 md:px-4 py-2 rounded-lg text-sm font-medium bg-red-600 hover:bg-red-600/80 disabled:bg-red-800 disabled:text-red-400 text-white transition-colors"
        >
          {actionLoading === 'cancel' ? t('actions.canceling') : (
            <>
              <span className="md:hidden">{t('actions.cancelShort')}</span>
              <span className="hidden md:inline">{t('actions.cancelFull')}</span>
            </>
          )}
        </button>
      )}
    </>
  )

  return (
    <>
      <NavBar />
      <main className="px-4 sm:px-6 lg:px-8 py-8 max-w-6xl mx-auto">
        <div className="mb-4">
          <Link href={`/workspaces/${workspaceId}?tab=runs`} className="text-sm text-slate-400 hover:text-slate-200">
            &larr; {t('backTo', { name: attrs['workspace-name'] || t('workspaceFallback') })}
          </Link>
        </div>

        <PageHeader
          title={
            attrs['workspace-name']
              ? t('header.titleWithWorkspace', { workspace: attrs['workspace-name'], id: run.id.replace(/^run-/, '').split('-').pop() ?? '' })
              : t('header.title', { id: run.id.replace(/^run-/, '').split('-').pop() ?? '' })
          }
          description={attrs.message || t('header.description', { source: attrs.source })}
          actions={
            <div className="flex items-center gap-2">
              <ConnectionStatus connected={sseConnected} />
              {/* Desktop keeps the status pills top-right beside the title. On
                  mobile they move down to share one row with the action buttons
                  (see below), so they're hidden here below `md`. */}
              <div className="hidden md:flex items-center gap-2">{statusBadges}</div>
            </div>
          }
        />

        {error && <ErrorBanner message={error} />}

        {/* Primary run actions live OUTSIDE the tab structure (#721) so they
            stay reachable from any tab — confirm an apply while watching the
            plan log, cancel from Details, retry from anywhere.

            Mobile (`< md`): the status pills + action buttons share ONE row
            below the title (the header pills are desktop-only). A tapped
            state-changing action is gated behind a native confirm() (see
            requestAction). This row always renders on mobile so the status pill
            has a home even when there are no actions. */}
        <div className="md:hidden flex flex-wrap items-center gap-x-4 gap-y-2 mb-6">
          <div className="flex items-center gap-2">{statusBadges}</div>
          <div className="flex flex-wrap items-center gap-2">{actionButtons}</div>
        </div>
        {/* Desktop (`md+`): buttons only (pills are in the header), single
            click — unchanged. */}
        {hasActions && (
          <div className="hidden md:flex flex-wrap gap-3 mb-6">{actionButtons}</div>
        )}

        {/* Whether the update performs exactly the operations the preview
            showed (#1553, #1560). It belongs HERE rather than in Details
            because it is a property of the decision being taken, and the
            moment of approval is the only moment it can change anyone's mind.
            Pulumi-only: the attribute is null on every other engine, so the
            null check is the engine check. Shown only while the run is
            confirmable — after that it is history, and Details carries it. */}
        {actions['is-confirmable'] && attrs['pulumi-bind-plan'] != null && (
          <div
            data-testid="run-bind-plan"
            className={
              'mb-6 px-3 py-2 rounded-lg border text-xs ' +
              (attrs['pulumi-bind-plan']
                ? 'bg-slate-800/50 border-slate-700/50 text-slate-300'
                : 'bg-amber-900/20 border-amber-800/50 text-amber-200')
            }
          >
            {attrs['pulumi-bind-plan'] ? t('bindPlan.bound') : t('bindPlan.unbound')}
          </div>
        )}

        {/* View tabs (#721) — Overview summarises the run; AI and OPA appear
            only when the run has them; each log gets its own full-height tab;
            Details holds metadata / timeline / resource usage / run options.
            Six tabs don't fit a phone, so the strip scrolls horizontally with a
            end-edge fade cueing there's more (mobile only — desktop fits). */}
        {/* Mobile (`< md`): a native <select> view picker — one tap, native
            picker, no awful horizontal-scroll strip. Desktop (`md+`): the tab
            bar (all tabs fit, so no scroll/fade needed). One `tabs` source, two
            viewport-driven presentations; the URL stays the source of truth via
            switchView either way. */}
        <div className="mb-6 md:hidden">
          <label htmlFor="run-view-select" className="sr-only">
            {t('runSection')}
          </label>
          <select
            id="run-view-select"
            value={view}
            onChange={(e) => switchView(e.target.value as RunView)}
            className="w-full rounded-lg border border-slate-700 bg-slate-800 px-3 py-2.5 text-sm font-medium text-slate-100 focus:border-brand-500 focus:outline-none"
          >
            {tabs.map(([v, , text]) => (
              <option key={v} value={v}>
                {text}
              </option>
            ))}
          </select>
        </div>
        <div className="hidden border-b border-slate-700/50 mb-6 md:block overflow-x-auto">
          <div className="flex gap-1 -mb-px whitespace-nowrap">
            {tabs.map(([v, label]) => (
              <button
                key={v}
                onClick={() => switchView(v)}
                aria-current={view === v ? 'page' : undefined}
                className={`px-4 py-2 text-sm font-medium border-b-2 whitespace-nowrap transition-colors ${
                  view === v
                    ? 'border-brand-500 text-brand-400'
                    : 'border-transparent text-slate-400 hover:text-slate-200 hover:border-slate-600'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        {view === 'overview' && (
        <>
        {/* Run status + live activity at a glance (#721). */}
        <RunActivityHeader
          status={attrs.status}
          gate={gate}
          reportedStatus={reportedStatus}
          onOpenGate={
            gate === 'policy' && policyInfo?.present
              ? () => switchView('opa')
              : gate === 'security-scan' && tabs.some(([v]) => v === 'security')
                ? () => switchView('security')
                : // The AI gate's verdict renders in the AI tab, which is
                  // present whenever that gate holds the run — a run held
                  // waiting for a verdict has no summary yet, and the tab is
                  // widened for exactly that case.
                  gate === 'ai-policy' && tabs.some(([v]) => v === 'ai')
                  ? () => switchView('ai')
                  : undefined
          }
          engine={engine}
          hasChanges={attrs['has-changes']}
          timestamps={timestamps}
          planOnly={attrs['plan-only']}
          isConfirmable={actions['is-confirmable']}
        />

        {/* Destroy run warning */}
        {attrs['is-destroy'] && (
          <div className="mb-6 p-4 bg-red-900/20 rounded-lg border border-red-800/50">
            <p className="text-sm text-red-300">
              {t.rich('banner.destroy', { strong: (chunks) => <strong>{chunks}</strong> })}
            </p>
          </div>
        )}

        {/* Agent plan-only indicator for CLI-sourced runs on VCS-connected workspaces */}
        {attrs['plan-only'] && attrs.source === 'tfe-api' && attrs['workspace-has-vcs'] && run.relationships?.['configuration-version']?.data && (
          <div className="mb-6 p-4 bg-cyan-900/20 rounded-lg border border-cyan-800/50">
            <p className="text-sm text-cyan-300">
              {tPhase.rich(phaseKey(engine, 'words', 'bannerPlanOnlyCli'), {
                strong: (chunks) => <strong>{chunks}</strong>,
              })}
            </p>
          </div>
        )}

        {/* Module override banner for module-test runs */}
        {attrs['module-overrides'] && (
          <div className="mb-6 p-4 bg-purple-900/20 rounded-lg border border-purple-800/50">
            <p className="text-sm text-purple-300">
              {t.rich('banner.moduleOverridesPrefix', { strong: (chunks) => <strong>{chunks}</strong> })}
              {attrs['vcs-pull-request-number'] && <> {t('banner.moduleOverridesFromPr', { number: attrs['vcs-pull-request-number'] })}</>}
              {' '}&mdash; {Object.keys(attrs['module-overrides']).map(coord => (
                <code key={coord} className="bg-purple-900/50 px-1.5 py-0.5 rounded text-xs font-mono">{coord}</code>
              ))}
              {' '}{t('banner.moduleOverridesSuffix')}
            </p>
          </div>
        )}

        {/* Error message */}
        {attrs['error-message'] && (
          <div className="mb-6 p-4 bg-red-900/20 rounded-lg border border-red-800/50">
            <h3 className="text-sm font-medium text-red-400 mb-1">{t('errorHeading')}</h3>
            <pre className="text-sm text-red-300 whitespace-pre-wrap font-mono">{attrs['error-message']}</pre>
          </div>
        )}

        {/* Discard reason (#646/#647): why a discarded plan can no longer apply. */}
        {attrs.status === 'discarded' && attrs['discard-reason'] && (
          <div className="mb-6 p-4 bg-amber-900/20 rounded-lg border border-amber-800/50">
            <h3 className="text-sm font-medium text-amber-400 mb-1">{word('discardedHeading')}</h3>
            <p className="text-sm text-amber-200">{attrs['discard-reason']}</p>
          </div>
        )}

        {/* At-a-glance summary cards (#721) — each drills into its own tab. */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 mb-6">
          <SummaryCard
            label={t('cards.changes')}
            value={changeCard.value}
            sub={changeCard.sub}
            tone={changeCard.tone}
            onClick={() => switchView('plan')}
          />
          {/* Cost (#871) — the overview is the at-a-glance rollup, so the
              headline monthly figure belongs here beside the other signals,
              not only behind its own tab. Reuses the Cost tab's own strings. */}
          {attrs['has-cost-estimate'] && typeof attrs['cost-monthly-min'] === 'number' && (
            <SummaryCard
              label={t('cards.cost')}
              value={t('cost.perMonth', { amount: costRange })}
              sub={t('cost.monthlyTotal')}
              onClick={() => switchView('cost')}
            />
          )}
          <SummaryCard
            label={t('cards.aiAnalysis')}
            value={aiCard.value}
            sub={aiCard.sub}
            tone={aiCard.tone}
            onClick={aiCard.clickable ? () => switchView('ai') : undefined}
          />
          <SummaryCard
            label={t('cards.policyChecks')}
            value={policyCard.value}
            sub={policyCard.sub}
            tone={policyCard.tone}
            onClick={policyCard.clickable ? () => switchView('opa') : undefined}
          />
          {securityInfo?.present && (
            <SummaryCard
              label={t('cards.security')}
              value={securityCard.value}
              sub={securityCard.sub}
              tone={securityCard.tone}
              onClick={securityCard.clickable ? () => switchView('security') : undefined}
            />
          )}
          <SummaryCard
            label={t('cards.resources')}
            value={resourceCard.value}
            sub={resourceCard.sub}
            tone={resourceCard.tone}
            onClick={() => switchView('details')}
          />
        </div>
        </>
        )}

        {/* AI analysis tab (#401) — the run's single AI analysis: a plan summary
            + a GROUNDED design review (security/reliability/cost/ops, #963/#1036)
            folded into its risk factors, fed by the deterministic scan + cost.
            The tab only appears when the run has an AI summary. */}
        {view === 'ai' && (
          <>
            {/* The gate's ruling (#1766) sits ABOVE the narrative: when a run is
                held, the verdict and its override are what the operator came
                for, and the summary is the context behind it. The panel hides
                itself when the gate is off. */}
            <AIPolicyPanel
              runId={runId}
              runStatus={attrs.status}
              engine={engine}
              onChanged={() => {
                loadRun()
                loadAiInfo()
              }}
            />
            <PlanAiSummary
              runId={runId.replace(/^run-/, '')}
              refreshKey={aiSummaryRefresh}
              engine={engine}
            />
          </>
        )}

        {/* OPA policy tab (#343) — full evaluations + admin override; the tab
            only appears when the run has policy checks. */}
        {view === 'opa' && (
          <PolicyPanel
            runId={runId}
            runStatus={attrs.status}
            engine={engine}
            onChanged={() => {
              loadRun()
              loadPolicyInfo()
            }}
          />
        )}

        {/* Security-scan tab (#1036) — the deterministic Checkov/Trivy findings
            + block/override. (The AI architecture critic moved to the AI tab —
            it's a broad, grounded design review, not security-specific.) */}
        {view === 'security' && (
          <SecurityPanel
            runId={runId}
            runStatus={attrs.status}
            onChanged={() => {
              loadRun()
              loadSecurityInfo()
            }}
          />
        )}

        {/* Per-host results (#1928) — a configure reports per HOST, so this is
            the table of them, including the hosts the run targeted and never
            reached. */}
        {/* #2413 F16. The panel's result indicators carry you to the output
            that explains them, which needs both halves of the run page's view
            state -- the view and F17's host param -- so the page supplies one
            callback that sets both. */}
        {view === 'hosts' && (
          <HostsPanel
            runId={runId}
            onOpenHostLog={(host) => {
              switchHost(host)
              switchView('configure')
            }}
          />
        )}

        {/* Impact graph tab (#761) — interactive plan dependency + blast-radius
            view; the tab only appears when the run produced a JSON plan. */}
        {view === 'impact' && <ImpactGraph runId={runId.replace(/^run-/, '')} />}

        {/* Cost tab (#871) — the deterministic breakdown, with the AI cost
            estimate (pricing what the engine couldn't) rendered beside it. The tab
            appears when the run produced a cost estimate (has-cost-estimate);
            the AI panel self-hides when the feature is off. */}
        {view === 'cost' && (
          <div className="flex flex-col gap-6">
            <CostPanel runId={runId.replace(/^run-/, '')} engine={engine} refreshKey={costRefresh} />
            <CostAiSummary runId={runId.replace(/^run-/, '')} refreshKey={costSummaryRefresh} />
          </div>
        )}

        {view === 'details' && (
        <>
        {/* Resource usage panel (#430) — peak memory/CPU alongside the
            workspace's requested/limit, plus an OOM tag when the listener
            observed an OOMKilled / exit-137 termination. Returns null when no
            peak data is present (pre-#430 runs). */}
        <div className="mb-6">
          <ResourceUsage
            resourceMemory={attrs['resource-memory']}
            peakMemoryBytes={attrs['peak-memory-bytes']}
            runnerExitStatus={attrs['runner-exit-status']}
            phaseProfiles={attrs['phase-profiles']}
            phaseLabels={{
              plan: tPhase(phaseKey(engine, 'words', 'phaseLabelPlan')),
              apply: tPhase(phaseKey(engine, 'words', 'phaseLabelApply')),
              configure: tPhase('common.resourceUsage.phaseConfigure'),
            }}
            // #2693. On a configure the playbook runs in the EE sidecar, and
            // `collect_profile` reads the RUNNER container's own cgroup -- so
            // this figure is the orchestrator's and the EE's is not collected
            // at all. Saying so is the fix available here; pairing the
            // orchestrator's peak with the EE's larger request would read as
            // reassuring and describe neither container.
            orchestratorOnly={!!attrs['is-configure']}
          />
        </div>

        {/* Run metadata */}
        <div className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-6 mb-6">
          <h3 className="text-sm font-medium text-slate-300 mb-4">{t('details.heading')}</h3>
          <dl className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-4">
            <div>
              <dt className="text-xs text-slate-500">{t('details.executionBackend')}</dt>
              <dd className="mt-1 text-sm text-slate-200">{attrs['execution-backend'] === 'terraform' ? 'Terraform' : 'OpenTofu'}</dd>
            </div>
            <div>
              <dt className="text-xs text-slate-500">{t('details.source')}</dt>
              <dd className="mt-1 text-sm text-slate-200">{attrs.source}</dd>
            </div>
            {attrs['agent-pool-id'] ? (
              <div>
                <dt className="text-xs text-slate-500">{t('details.agentPool')}</dt>
                <dd className="mt-1 text-sm text-slate-200">
                  <Link
                    href={`/admin/agent-pools/${attrs['agent-pool-id']}`}
                    className="hover:text-brand-400 transition-colors"
                  >
                    {attrs['agent-pool-id']}
                  </Link>
                  {(attrs['candidate-agent-pool-ids']?.length ?? 0) > 1 ? (
                    <span className="block text-xs text-slate-500 mt-0.5">
                      {t('details.agentPoolCandidates', {
                        count: attrs['candidate-agent-pool-ids']!.length,
                      })}
                    </span>
                  ) : null}
                </dd>
              </div>
            ) : null}
            <div>
              <dt className="text-xs text-slate-500">{t('details.autoApply')}</dt>
              {/* The mode this run was created under, shown as its raw enum
                  value like `execution-backend` beside it — an API identifier,
                  not prose. Yes/No lost the distinction between `always` and
                  the conditional modes. When a conditional mode declined, the
                  server's reason is appended so a run parked in `planned`
                  explains itself instead of looking stuck (#1274). */}
              <dd className="mt-1 text-sm text-slate-200">
                {tMode(autoApplyModeKey(attrs['auto-apply-mode'] || (attrs['auto-apply'] ? 'always' : 'never')))}
                {attrs['auto-apply-declined-reason'] ? (
                  <span className="text-amber-300">
                    {' — '}{t('details.autoApplyHeld')}: {attrs['auto-apply-declined-reason']}
                  </span>
                ) : null}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-slate-500">{word('detailsPlanOnly')}</dt>
              <dd className="mt-1 text-sm text-slate-200">{attrs['plan-only'] ? t('common.yes') : t('common.no')}</dd>
            </div>
            {/* Which playbook a configure ran (#2527). Shown only on a run
                that carries one, and only when the run NAMED it: an empty
                `playbook` means the workspace's own default, which is a
                property of the workspace rather than of this run, and this
                page has no workspace document to read it from. The runs list
                shows the resolved value, because it has one. */}
            {attrs['is-configure'] && attrs.playbook && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.playbook')}</dt>
                <dd className="mt-1 text-sm text-slate-200 font-mono break-all">{attrs.playbook}</dd>
              </div>
            )}
            {/* #2693. The limit is NOT truncated and wraps instead: a real one
                is a list of hostnames, and an elided one answers the question
                it exists to answer only by accident. An empty limit is stated
                rather than omitted -- "the whole inventory" is a fact about the
                run, where a missing row reads as "not recorded". */}
            {attrs['is-configure'] && (
              <div className="col-span-2 min-w-0">
                <dt className="text-xs text-slate-500">{t('details.limit')}</dt>
                <dd className="mt-1 text-sm text-slate-200 font-mono break-words">
                  {attrs.limit?.trim() ? attrs.limit : <span className="font-sans italic text-slate-400">{t('details.limitWholeInventory')}</span>}
                </dd>
              </div>
            )}
            {attrs['is-configure'] && attrs['ee-image'] && (
              <div className="col-span-2 min-w-0">
                <dt className="text-xs text-slate-500">{t('details.eeImage')}</dt>
                <dd className="mt-1 text-sm text-slate-200 font-mono break-all">{attrs['ee-image']}</dd>
              </div>
            )}
            {attrs['is-configure'] && (attrs['ee-resource-cpu'] || attrs['ee-resource-memory']) && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.eeResources')}</dt>
                <dd className="mt-1 text-sm text-slate-200 font-mono">
                  {t('details.eeResourcesValue', {
                    cpu: attrs['ee-resource-cpu'] || '—',
                    memory: attrs['ee-resource-memory'] || '—',
                  })}
                </dd>
              </div>
            )}
            {attrs['is-configure'] && attrs['configure-parallelism'] != null && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.configureParallelism')}</dt>
                <dd className="mt-1 text-sm text-slate-200 font-mono">{attrs['configure-parallelism']}</dd>
              </div>
            )}
            {attrs['created-by'] && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.triggeredBy')}</dt>
                <dd className="mt-1 text-sm text-slate-200">{attrs['created-by']}</dd>
              </div>
            )}
            <div>
              <dt className="text-xs text-slate-500">{t('details.created')}</dt>
              <dd className="mt-1 text-sm text-slate-200">{formatTimestamp(attrs['created-at'])}</dd>
            </div>
            {attrs['vcs-commit-sha'] && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.commit')}</dt>
                <dd className="mt-1 text-sm text-slate-200 font-mono">{attrs['vcs-commit-sha'].slice(0, 8)}</dd>
              </div>
            )}
            {attrs['vcs-branch'] && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.branch')}</dt>
                <dd className="mt-1 text-sm text-slate-200">{attrs['vcs-branch']}</dd>
              </div>
            )}
            {attrs['vcs-pull-request-number'] && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.prMr')}</dt>
                <dd className="mt-1 text-sm text-slate-200">#{attrs['vcs-pull-request-number']}</dd>
              </div>
            )}
            {(run.relationships?.['created-state-version'] as { data: { id: string } | null } | undefined)?.data && (
              <div>
                <dt className="text-xs text-slate-500">{t('details.stateVersion')}</dt>
                <dd className="mt-1 text-sm">
                  <Link href={`/workspaces/${workspaceId}?tab=state`} className="text-brand-400 hover:text-brand-300">
                    {t('details.viewState')}
                  </Link>
                </dd>
              </div>
            )}
          </dl>

          {/* Run options (only show when non-default) */}
          {(attrs['target-addrs']?.length > 0 || attrs['replace-addrs']?.length > 0 || attrs['refresh-only'] || !attrs['refresh'] || attrs['allow-empty-apply'] || attrs['run-variable-keys']?.length > 0) && (
            <div className="mt-4 pt-4 border-t border-slate-700/50">
              <h4 className="text-xs text-slate-500 mb-2">{t('details.runOptions')}</h4>
              <div className="flex flex-wrap gap-2">
                {attrs['target-addrs']?.map((addr: string) => (
                  <span key={addr} className="inline-flex items-center px-2 py-0.5 rounded text-xs font-mono bg-amber-900/40 text-amber-300 border border-amber-800/50">
                    -target={addr}
                  </span>
                ))}
                {attrs['replace-addrs']?.map((addr: string) => (
                  <span key={addr} className="inline-flex items-center px-2 py-0.5 rounded text-xs font-mono bg-orange-900/40 text-orange-300 border border-orange-800/50">
                    -replace={addr}
                  </span>
                ))}
                {attrs['refresh-only'] && (
                  <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-mono bg-purple-900/40 text-purple-300 border border-purple-800/50">
                    -refresh-only
                  </span>
                )}
                {!attrs['refresh'] && (
                  <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-mono bg-slate-700 text-slate-300 border border-slate-600">
                    -refresh=false
                  </span>
                )}
                {attrs['allow-empty-apply'] && (
                  <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-mono bg-teal-900/40 text-teal-300 border border-teal-800/50">
                    -allow-empty-apply
                  </span>
                )}
                {/* The KEY, with no value: the API never returns one (#2377).
                    No translated string here on purpose -- a CLI flag and a
                    variable name are identifiers, not UX copy, exactly like
                    every sibling chip above. */}
                {attrs['run-variable-keys']?.map((key: string) => (
                  <span key={key} className="inline-flex items-center px-2 py-0.5 rounded text-xs font-mono bg-sky-900/40 text-sky-300 border border-sky-800/50">
                    -var {key}{/* i18n-ignore: a CLI flag and a variable name, not copy */}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* Status timeline -- order comes from RUN_TIMELINE_KEYS, which is
            chronological and tested; see web/src/lib/run-timeline.ts */}
        <div className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-6 mb-6">
          <h3 className="text-sm font-medium text-slate-300 mb-4">{t('timeline.heading')}</h3>
          <div className="space-y-2">
            {RUN_TIMELINE_KEYS.map(key => [key, ({
              'queued-at': t('timeline.queued'),
              'planning-at': word('timelinePlanningStarted'),
              'planned-at': word('timelinePlanComplete'),
              'confirmed-at': t('timeline.confirmed'),
              'applying-at': word('timelineApplyingStarted'),
              'configuring-at': t('timeline.configuring'),
              'applied-at': word('timelineApplied'),
              'errored-at': t('timeline.errored'),
              'canceled-at': t('timeline.canceled'),
              'discarded-at': t('timeline.discarded'),
            } as Record<string, string>)[key]] as const)
              .filter(([key]) => timestamps[key as string])
              .map(([key, label]) => (
                <div key={key} className="flex items-center gap-3">
                  <div className="w-2 h-2 rounded-full bg-brand-500 flex-shrink-0" />
                  <span className="text-sm text-slate-300 w-36">{label}</span>
                  <span className="text-xs text-slate-500 font-mono">{formatTimestamp(timestamps[key as string])}</span>
                </div>
              ))}
          </div>
        </div>
        </>
        )}

        {/* Plan log */}
        {view === 'plan' && (
          <LogPanel
            log={planLog}
            precomputedHtml={planHtml}
            loading={planLogLoading}
            emptyMessage={word('logPlanEmpty')}
            phase="plan"
            engine={engine}
            runId={runId}
            isStreaming={attrs.status === 'planning' && !gate}
            logComplete={planLogComplete}
            initialHost={hostParam}
            onHostChange={switchHost}
            onRefresh={() => loadPlanLog(true)}
          />
        )}

        {/* Configure log (#2144, #2513). The per-host switch lives inside
            LogPanel and appears from the log's own content, so nothing here
            has to know how the runner framed it. */}
        {view === 'configure' && (
          <LogPanel
            log={configureLog}
            // Used only on the UNFRAMED path -- a configure from a runner that
            // predates the callback. A framed log cannot use it, because it is
            // an incremental conversion of the raw bytes and still carries the
            // framing; LogPanel recomputes in that case. Passing it anyway
            // rather than `undefined` keeps the older-runner case on the same
            // fast path as plan and apply.
            precomputedHtml={configureHtml}
            loading={configureLogLoading}
            emptyMessage={t('log.configureEmpty')}
            phase="configure"
            // #1977. Only ever present on a live configure.
            lastOutputAt={attrs['last-output-at']}
            engine={engine}
            runId={runId}
            isStreaming={attrs.status === 'configuring'}
            // #2413 F17. Passed to all three panels rather than this one alone:
            // the picker and the filter are both gated on the LOG carrying the
            // framing (`shownLog` returns `cleanLog` untouched when it does
            // not), so a phase that gains it later needs no change here. Today
            // only a configure from a current runner carries it.
            initialHost={hostParam}
            onHostChange={switchHost}
            onRefresh={() => loadConfigureLog(true)}
          />
        )}

        {/* Apply log */}
        {view === 'apply' && (
          <LogPanel
            log={applyLog}
            precomputedHtml={applyHtml}
            loading={applyLogLoading}
            emptyMessage={
              // A plan with no changes is marked applied without running an apply
              // at all, so there is no log to wait for.
              isNoChangesRun(attrs)
                ? word('logApplySkipped')
                : word('logApplyEmpty')
            }
            phase="apply"
            engine={engine}
            runId={runId}
            isStreaming={attrs.status === 'applying'}
            initialHost={hostParam}
            onHostChange={switchHost}
            onRefresh={() => loadApplyLog(true)}
          />
        )}
      </main>
    </>
  )
}

// ── OPA policy evaluations panel (#343) ────────────────────────────────

interface PolicyEvalResult {
  policy: string
  passed: boolean
  violations: string[]
  warnings: string[]
  error: string | null
}

interface PolicyEval {
  id: string
  attributes: {
    'policy-set-name': string
    'enforcement-level': string
    outcome: string
    result: { policies?: PolicyEvalResult[]; error?: string }
    'overridden-by': string | null
  }
}

interface PolicySummary {
  status: string
  total: number
  passed: number
  failed: number
}

/**
 * The run-level `meta` of the policy-evaluations document.
 *
 * `can-override` is `run:override`, resolved by the server per workspace. The
 * control used to be gated on platform `isAdmin()`, which hides it from a
 * reviewer the API would allow: that capability is in the admin WORKSPACE tier
 * and grantable on its own, precisely so it can go to someone who should not
 * have the workspace's settings. Optional because a server one minor behind does
 * not send it; absent reads as not-permitted, which fails closed.
 */
interface PolicyMeta {
  permissions?: { 'can-override'?: boolean }
}

function outcomeBadge(outcome: string): string {
  if (outcome === 'passed') return 'bg-green-900/50 text-green-300'
  if (outcome === 'failed') return 'bg-red-900/50 text-red-300'
  return 'bg-amber-900/50 text-amber-300' // errored
}

function PolicyPanel({
  runId,
  runStatus,
  onChanged,
  engine,
}: {
  runId: string
  runStatus: string
  onChanged: () => void
  /** The run's engine, so "it will not apply" reads for the right one (#1911). */
  engine?: string
}) {
  const t = useTranslations('runDetail')
  const tRoot = useTranslations()
  const [evals, setEvals] = useState<PolicyEval[]>([])
  const [summary, setSummary] = useState<PolicySummary | null>(null)
  const [meta, setMeta] = useState<PolicyMeta | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [overriding, setOverriding] = useState(false)
  const [err, setErr] = useState('')
  const { promptReason } = useConfirm()

  const load = useCallback(async () => {
    try {
      const res = await apiFetch(`/api/terrapod/v1/runs/${runId}/policy-evaluations`)
      if (res.ok) {
        const data = await res.json()
        setEvals(data.data || [])
        setSummary(data.meta?.summary || null)
        setMeta(data.meta || null)
      }
    } catch {
      /* policy checks are non-critical chrome — stay quiet on failure */
    } finally {
      setLoaded(true)
    }
  }, [runId])

  useEffect(() => {
    load()
  }, [load])

  // Poll while the run is still in `planning` — that's the only window
  // where evaluations could land for the first time, an override could
  // come from another tab and unblock, or a runner re-post could land.
  // Once the run leaves `planning` (planned, applying, applied, errored,
  // cancelled, discarded), the policy state is settled and we stop —
  // otherwise a workspace with no applicable policy sets would poll
  // forever, since "no evals" looks the same as "evals not yet recorded".
  useEffect(() => {
    if (!loaded) return
    if (runStatus !== 'planning') return
    const needsPoll =
      evals.length === 0 || summary?.status === 'blocked'
    if (!needsPoll) return
    const handle = window.setInterval(load, 10_000)
    return () => window.clearInterval(handle)
  }, [loaded, runStatus, evals.length, summary?.status, load])

  if (!loaded || evals.length === 0) return null

  const blocked = summary?.status === 'blocked'

  async function override() {
    // This control had NO guard at all, where its two siblings had a
    // touch-only confirm. The reason prompt gives all three the same
    // treatment, and it is required, so it runs in both pointer modes.
    const reason = promptReason(
      tRoot('common.overrideReasonPrompt', {
        consequence: tRoot(phaseKey(engine, 'words', 'policyOverrideConfirm')),
      })
    )
    if (reason === null) return
    setOverriding(true)
    setErr('')
    try {
      const res = await apiFetch(`/api/terrapod/v1/runs/${runId}/actions/override-policy`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/vnd.api+json' },
        body: JSON.stringify({ data: { attributes: { reason } } }),
      })
      if (!res.ok) {
        const d = await res.json().catch(() => ({}))
        throw new Error(d.detail || t('policyPanel.overrideFailedStatus', { status: res.status }))
      }
      await load()
      onChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : t('policyPanel.overrideFailed'))
    } finally {
      setOverriding(false)
    }
  }

  return (
    <div className="mb-6 bg-slate-800/50 rounded-lg border border-slate-700/50 p-4">
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-sm font-semibold text-slate-200">{t('policyPanel.heading')}</h3>
        {summary && (
          <span className="text-xs text-slate-400">
            {t('policyPanel.passedCount', { passed: summary.passed, total: summary.total })}
          </span>
        )}
      </div>

      {blocked && (
        <div className="mb-3 p-3 bg-red-900/20 rounded-lg border border-red-800/50">
          <p className="text-sm text-red-300">
            {tRoot.rich(phaseKey(engine, 'words', 'policyBlockedMessage'), {
              strong: (chunks) => <strong>{chunks}</strong>,
            })}
          </p>
          {meta?.permissions?.['can-override'] && (
            <button
              onClick={override}
              disabled={overriding}
              className="mt-2 px-3 py-1.5 rounded-lg text-sm font-medium bg-red-900/40 hover:bg-red-900/60 disabled:opacity-50 text-red-300 transition-colors"
            >
              {overriding ? t('policyPanel.overriding') : t('policyPanel.overrideContinue')}
            </button>
          )}
        </div>
      )}
      {err && <p className="mb-3 text-sm text-red-400">{err}</p>}

      <div className="space-y-3">
        {evals.map((ev) => {
          const a = ev.attributes
          const policies = a.result?.policies || []
          return (
            <div key={ev.id} className="border border-slate-700/40 rounded-lg p-3">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-sm font-medium text-slate-200">{a['policy-set-name']}</span>
                <span
                  className={`inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium ${
                    a['enforcement-level'] === 'mandatory'
                      ? 'bg-red-900/40 text-red-300'
                      : 'bg-amber-900/40 text-amber-300'
                  }`}
                >
                  {t.has(`policyPanel.enforcement.${a['enforcement-level']}`) ? t(`policyPanel.enforcement.${a['enforcement-level']}`) : a['enforcement-level']}
                </span>
                <span
                  className={`inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium ${outcomeBadge(a.outcome)}`}
                >
                  {t.has(`policyPanel.outcome.${a.outcome}`) ? t(`policyPanel.outcome.${a.outcome}`) : a.outcome}
                </span>
                {a['overridden-by'] && (
                  <span className="text-xs text-slate-500">{t('policyPanel.overriddenBy', { by: a['overridden-by'] })}</span>
                )}
              </div>
              {a.result?.error && (
                <div className="mt-2 p-2 bg-red-900/20 rounded border border-red-800/40">
                  <p className="text-xs text-red-300 font-mono whitespace-pre-wrap">{a.result.error}</p>
                </div>
              )}
              {policies.length > 0 && (
                <div className="mt-3 space-y-2">
                  {policies.map((p) => (
                    <div key={p.policy} className="text-xs border-s-2 ps-3 py-1" style={{borderColor: p.passed ? '#4ade80' : p.error ? '#f59e0b' : '#f87171'}}>
                      <div className="flex items-center gap-2">
                        <span className={p.passed ? 'text-green-400' : p.error ? 'text-amber-400' : 'text-red-400'}>
                          {p.passed ? '✓' : p.error ? '⚠' : '✗'}
                        </span>
                        <span className="text-slate-200 font-medium">{p.policy}</span>
                        {p.passed && <span className="text-green-500">{t('policyPanel.policyPassed')}</span>}
                      </div>
                      {p.error && (
                        <div className="mt-1 ms-5 p-2 bg-amber-900/20 rounded border border-amber-800/40">
                          <p className="text-amber-300 font-mono whitespace-pre-wrap">{p.error}</p>
                        </div>
                      )}
                      {!p.passed && !p.error && (!p.violations || p.violations.length === 0) && (
                        <p className="mt-1 ms-5 text-slate-400 italic">{t('policyPanel.noDenyMessage')}</p>
                      )}
                      {p.violations && p.violations.length > 0 && (
                        <ul className="mt-1 ms-5 space-y-0.5">
                          {p.violations.map((v: string, i: number) => (
                            <li key={`v${i}`} className="text-red-300 font-mono">
                              &bull; {v}
                            </li>
                          ))}
                        </ul>
                      )}
                      {p.warnings && p.warnings.length > 0 && (
                        <ul className="mt-1 ms-5 space-y-0.5">
                          {p.warnings.map((w: string, i: number) => (
                            <li key={`w${i}`} className="text-amber-300 font-mono">
                              &bull; {w}
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
