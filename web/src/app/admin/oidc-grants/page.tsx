'use client'

import { useEffect, useState, useCallback } from 'react'
import { useRouter } from 'next/navigation'
import { useTranslations, useLocale } from 'next-intl'
import NavBar from '@/components/nav-bar'
import { PageHeader } from '@/components/page-header'
import { LoadingSpinner } from '@/components/loading-spinner'
import { ErrorBanner } from '@/components/error-banner'
import { EmptyState } from '@/components/empty-state'
import { SortableHeader } from '@/components/sortable-header'
import { MobileCardList } from '@/components/mobile-card-list'
import { HintWithDetail } from '@/components/hint-with-detail'
import { getAuthState, isAdmin } from '@/lib/auth'
import { apiFetch, fetchAllPages } from '@/lib/api'
import { useSortable } from '@/lib/use-sortable'
import { useConfirm } from '@/lib/use-confirm'
import { usePollingInterval } from '@/lib/use-polling-interval'

interface Grant {
  id: string
  attributes: {
    name: string
    issuer: string
    conditions: Record<string, string>
    roles: string[]
    description: string
    enabled: boolean
    'issuer-declared': boolean
    'token-ttl-seconds': number | null
    'token-max-ttl-seconds': number | null
    'last-used-at': string | null
  }
}

// One producer for the table and the phone cards. `null` is not "no lifetime" -- it is
// the deployment default, which is the opposite of unbounded, so it must not render blank.
//
// The unit comes from `Intl.NumberFormat`, not from a hardcoded letter: "3h" is only right
// in some locales, and the alternative is three plural-aware catalogue keys per unit in
// every language for a table cell. Narrow display keeps it short enough for the column.
function lifetimeLabel(seconds: number | null, dflt: string, locale: string): string {
  if (seconds == null) return dflt
  const [value, unit] =
    seconds % 86400 === 0 && seconds >= 86400
      ? [seconds / 86400, 'day' as const]
      : seconds % 3600 === 0 && seconds >= 3600
        ? [seconds / 3600, 'hour' as const]
        : seconds % 60 === 0 && seconds >= 60
          ? [seconds / 60, 'minute' as const]
          : [seconds, 'second' as const]
  try {
    return new Intl.NumberFormat(locale, { style: 'unit', unit, unitDisplay: 'narrow' }).format(value)
  } catch {
    // A locale tag Intl does not know, or an environment without the unit style. The
    // number alone is still true; a thrown formatter must not take the cell with it.
    return String(value)
  }
}

interface DeclaredIssuer {
  name: string
  'issuer-url': string
  audience: string
  'is-self': boolean
}

type SortKey = 'name' | 'issuer' | 'enabled' | 'lastUsed'

export default function OIDCGrantsPage() {
  const router = useRouter()
  const t = useTranslations('adminOidcGrants')
  const locale = useLocale()
  const { confirmDelete, confirmTouchMutation } = useConfirm()

  const [grants, setGrants] = useState<Grant[]>([])
  const [issuers, setIssuers] = useState<DeclaredIssuer[]>([])
  // The pickable set, which is exactly what the server validates against: `_known_roles`
  // is `SELECT name FROM roles`, and the built-ins (admin/audit/everyone) are a code-level
  // frozenset that nothing seeds into that table. So no client-side filtering -- the
  // picker cannot offer a role the write boundary would refuse as unknown.
  const [roles, setRoles] = useState<string[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const [showCreate, setShowCreate] = useState(false)
  // The grant being edited, or null for create. ONE form serves both modes on purpose:
  // the conditions parser and the role splitter are the whole of this page's validation,
  // and a separate edit form would be a second producer of both.
  const [editing, setEditing] = useState<Grant | null>(null)
  const [name, setName] = useState('')
  const [issuer, setIssuer] = useState('')
  const [conditionsText, setConditionsText] = useState('')
  const [pickedRoles, setPickedRoles] = useState<string[]>([])
  const [ttlSeconds, setTtlSeconds] = useState('')
  const [maxTtlSeconds, setMaxTtlSeconds] = useState('')
  const [description, setDescription] = useState('')
  const [creating, setCreating] = useState(false)

  const accessor = useCallback(
    (item: Grant, key: SortKey): string | number | null | undefined => {
      switch (key) {
        case 'name': return item.attributes.name
        case 'issuer': return item.attributes.issuer
        case 'enabled': return item.attributes.enabled ? 'a-enabled' : 'b-disabled'
        case 'lastUsed': return item.attributes['last-used-at'] ?? ''
      }
    },
    [],
  )

  const { sortedItems, sortState, toggleSort } = useSortable<Grant, SortKey>(
    grants, 'name', 'asc', accessor, 'oidc-grants',
  )

  useEffect(() => {
    if (!getAuthState()) { router.push('/login'); return }
    if (!isAdmin()) { router.push('/'); return }
    load()
  // eslint-disable-next-line react-hooks/exhaustive-deps -- initial mount load; the loader is a hoisted function declaration recreated each render, so depending on it would re-fetch on every render
  }, [router])

  usePollingInterval(!loading, 60_000, load)

  async function load() {
    try {
      const [rows, iss, rls] = await Promise.all([
        fetchAllPages<Grant>('/api/v1/oidc-grants'),
        apiFetch('/api/v1/oidc-grants/issuers').then(async (r) => {
          if (!r.ok) return []
          const body = await r.json().catch(() => ({ data: [] }))
          return (body.data ?? []) as DeclaredIssuer[]
        }),
        fetchAllPages<{ name: string }>('/api/terrapod/v1/roles')
          .then((rs) => rs.map((r) => r.name).sort((a, b) => a.localeCompare(b)))
          .catch(() => [] as string[]),
      ])
      setGrants(rows)
      setIssuers(iss)
      setRoles(rls)
      if (!issuer && iss.length > 0) setIssuer(iss[0].name)
    } catch (err) {
      setError(err instanceof Error ? err.message : t('errors.load'))
    } finally {
      setLoading(false)
    }
  }

  // `key=value` per line. A free-text JSON box would make a malformed brace an API
  // error rather than something the form can refuse, and the conditions are the whole
  // control — they should be the easiest part of this page to read back.
  function parseConditions(text: string): Record<string, string> {
    const out: Record<string, string> = {}
    for (const line of text.split('\n')) {
      const trimmed = line.trim()
      if (!trimmed) continue
      const eq = trimmed.indexOf('=')
      if (eq <= 0) continue
      out[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim()
    }
    return out
  }

  // The inverse of parseConditions, so a grant opened for editing reads back in the
  // same notation it was written in. Sorted, because a map has no order and an editor
  // that reshuffled the lines on every open would look like it had changed something.
  function formatConditions(c: Record<string, string>): string {
    return Object.entries(c ?? {})
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([k, v]) => `${k}=${v}`)
      .join('\n')
  }

  function resetForm() {
    setName(''); setConditionsText(''); setPickedRoles([]); setTtlSeconds(''); setMaxTtlSeconds(''); setDescription('')
    setEditing(null); setShowCreate(false)
  }

  function handleEdit(p: Grant) {
    setError('')
    setShowCreate(false)
    setEditing(p)
    setName(p.attributes.name)
    setIssuer(p.attributes.issuer)
    setConditionsText(formatConditions(p.attributes.conditions))
    // Only roles that still exist are pre-ticked. A role deleted since the grant was
    // written cannot be offered, and silently dropping it on save is better than a form
    // that cannot be submitted -- the server would refuse it as unknown anyway.
    setPickedRoles((p.attributes.roles ?? []).filter((r) => roles.includes(r)))
    setTtlSeconds(p.attributes['token-ttl-seconds'] == null ? '' : String(p.attributes['token-ttl-seconds']))
    setMaxTtlSeconds(
      p.attributes['token-max-ttl-seconds'] == null ? '' : String(p.attributes['token-max-ttl-seconds']),
    )
    setDescription(p.attributes.description ?? '')
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setCreating(true)
    setError('')
    // `name` is deliberately absent from the edit payload: the API's PATCH does not
    // accept it, so sending it would be ignored silently. The field is shown read-only
    // rather than hidden, because a grant's name is how it is referred to everywhere
    // else and an editor that omitted it would read as having lost it.
    const attributes = editing
      ? {
          issuer,
          conditions: parseConditions(conditionsText),
          roles: pickedRoles,
          'token-ttl-seconds': ttlSeconds.trim() === '' ? null : Number(ttlSeconds),
          'token-max-ttl-seconds': maxTtlSeconds.trim() === '' ? null : Number(maxTtlSeconds),
          description,
        }
      : {
          name,
          issuer,
          conditions: parseConditions(conditionsText),
          roles: pickedRoles,
          'token-ttl-seconds': ttlSeconds.trim() === '' ? null : Number(ttlSeconds),
          'token-max-ttl-seconds': maxTtlSeconds.trim() === '' ? null : Number(maxTtlSeconds),
          description,
        }
    try {
      const res = await apiFetch(
        editing ? `/api/v1/oidc-grants/${editing.id}` : '/api/v1/oidc-grants',
        {
          method: editing ? 'PATCH' : 'POST',
          headers: { 'Content-Type': 'application/vnd.api+json' },
          body: JSON.stringify({ data: { type: 'oidc-grants', attributes } }),
        },
      )
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        throw new Error(
          data.detail ||
            (editing
              ? t('errors.updateStatus', { status: res.status })
              : t('errors.createStatus', { status: res.status })),
        )
      }
      resetForm()
      await load()
    } catch (err) {
      const fallback = editing ? t('errors.update') : t('errors.create')
      setError(err instanceof Error ? err.message : fallback)
    } finally {
      setCreating(false)
    }
  }

  async function handleToggle(p: Grant) {
    // Reversible, so a touch-only guard: turning a grant off stops it being honoured
    // and turning it back on restores it exactly.
    if (!confirmTouchMutation(
      p.attributes.enabled ? t('confirm.disable', { name: p.attributes.name })
                           : t('confirm.enable', { name: p.attributes.name }),
    )) return
    setError('')
    try {
      const res = await apiFetch(`/api/v1/oidc-grants/${p.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/vnd.api+json' },
        body: JSON.stringify({
          data: { type: 'oidc-grants', attributes: { enabled: !p.attributes.enabled } },
        }),
      })
      if (!res.ok) throw new Error(t('errors.toggle'))
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : t('errors.toggle'))
    }
  }

  async function handleDelete(p: Grant) {
    // Irreversible, so BOTH pointer modes are guarded. The message says what the
    // pipeline will see, because the API's refusals are deliberately indistinguishable
    // to a caller — whoever owns it cannot tell from the error that a grant was removed.
    if (!confirmDelete(t('confirm.delete', { name: p.attributes.name }))) return
    setError('')
    try {
      const res = await apiFetch(`/api/v1/oidc-grants/${p.id}`, { method: 'DELETE' })
      if (!res.ok && res.status !== 204) throw new Error(t('errors.delete'))
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : t('errors.delete'))
    }
  }

  const btn = 'px-3 py-1.5 rounded-lg text-xs font-medium transition-colors'
  const field = 'w-full min-w-0 px-3 py-2 border border-slate-600 rounded-lg bg-slate-700 text-slate-100 focus:outline-none focus:ring-2 focus:ring-brand-500 focus:border-transparent'

  function Conditions({ c }: { c: Record<string, string> }) {
    const entries = Object.entries(c ?? {})
    if (entries.length === 0) return <span className="text-xs text-slate-500">{t('noConditions')}</span>
    return (
      <div className="flex flex-wrap gap-1">
        {entries.map(([k, v]) => (
          <span key={k} className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-mono bg-slate-700 text-slate-300">
            {k}={v}
          </span>
        ))}
      </div>
    )
  }

  function Badges({ p }: { p: Grant }) {
    return (
      <>
        {!p.attributes['issuer-declared'] && (
          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-amber-900/50 text-amber-200">
            {t('badges.issuerUndeclared')}
          </span>
        )}
        {!p.attributes.enabled && (
          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-slate-700 text-slate-400">
            {t('badges.disabled')}
          </span>
        )}
      </>
    )
  }

  return (
    <>
      <NavBar />
      <main className="px-4 sm:px-6 lg:px-8 py-8 max-w-6xl mx-auto">
        <PageHeader
          title={t('title')}
          description={t('description')}
          actions={
            <button
              onClick={() => { setEditing(null); setShowCreate(!showCreate) }}
              disabled={issuers.length === 0}
              className="px-4 py-2 min-h-[44px] rounded-lg text-sm font-medium bg-brand-600 hover:bg-brand-600/80 disabled:bg-slate-700 disabled:text-slate-500 text-white transition-colors btn-smoke"
            >
              {showCreate ? t('actions.cancel') : t('actions.new')}
            </button>
          }
        />

        {error && <ErrorBanner message={error} />}

        {!loading && issuers.length === 0 && (
          <div className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-4 mb-6">
            <p className="text-sm text-slate-300">{t('noIssuers.lead')}</p>
            <p className="text-xs text-slate-500 mt-1">{t('noIssuers.detail')}</p>
          </div>
        )}

        {issuers.length > 0 && (
          <div className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-4 mb-6">
            <h2 className="text-sm font-medium text-slate-300 mb-2">{t('issuers.heading')}</h2>
            <p className="text-xs text-slate-500 mb-3">{t('issuers.hint')}</p>
            <div className="flex flex-wrap gap-2">
              {issuers.map((i) => (
                <span key={i.name} className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5 px-2 py-1 rounded-lg bg-slate-700/60 text-xs">
                  <span className="font-mono text-slate-200">{i.name}</span>
                  <span className="text-slate-500 break-all">{i['issuer-url']}</span>
                  {/* The audience is what a reader compares against what their pipeline
                      presents, which is the whole purpose of the field -- the API has
                      always served it and nothing showed it. Omitted for `self`, where it
                      is the same sentinel as the issuer and printing it twice would read
                      as two different facts. */}
                  {i.audience && i.audience !== i['issuer-url'] && (
                    <span className="text-slate-500 break-all">{i.audience}</span>
                  )}
                </span>
              ))}
            </div>
          </div>
        )}

        {(showCreate || editing) && (
          <form onSubmit={handleSubmit} className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-4 mb-6 space-y-3">
            {editing && (
              <h2 className="text-sm font-medium text-slate-200">
                {t('form.editingHeading', { name: editing.attributes.name })}
              </h2>
            )}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="min-w-0">
                <label htmlFor="grant-name" className="block text-sm font-medium text-slate-300 mb-1">{t('form.name')}</label>
                <input id="grant-name" type="text" value={name} onChange={(e) => setName(e.target.value)} required
                  disabled={editing !== null}
                  placeholder="release-publisher" className={`${field} disabled:text-slate-400 disabled:cursor-not-allowed`} /> {/* i18n-ignore: an example grant name, not copy */}
                {editing && <p className="text-xs text-slate-500 mt-1">{t('form.nameLocked')}</p>}
              </div>
              <div className="min-w-0">
                <label htmlFor="grant-issuer" className="block text-sm font-medium text-slate-300 mb-1">{t('form.issuer')}</label>
                <select id="grant-issuer" value={issuer} onChange={(e) => setIssuer(e.target.value)} className={field}>
                  {issuers.map((i) => <option key={i.name} value={i.name}>{i.name}</option>)}
                </select>
              </div>
            </div>
            <div className="min-w-0">
              <label htmlFor="grant-conditions" className="block text-sm font-medium text-slate-300 mb-1">{t('form.conditions')}</label>
              <textarea id="grant-conditions" value={conditionsText} onChange={(e) => setConditionsText(e.target.value)} rows={4}
                placeholder={'repository_id=123456\nref=refs/heads/main'} className={`${field} font-mono text-xs`} />
              <HintWithDetail lead={t('form.conditionsLead')} detail={t('form.conditionsHint')} />
            </div>
            <div className="min-w-0">
              {/* Picked, never typed. The server refuses an unknown role, so a free-text box
                  made an operator guess a name and collect a 422 -- and the set is small,
                  closed, and already on the page. A `fieldset` needs `min-w-0` of its own:
                  its default `min-inline-size: min-content` keeps an intrinsic minimum and
                  overflows a phone rather than shrinking (#719). */}
              <fieldset className="min-w-0 border-0 p-0 m-0">
                <legend className="block text-sm font-medium text-slate-300 mb-1">{t('form.roles')}</legend>
                {roles.length === 0 ? (
                  <p className="text-xs text-amber-300/90">{t('form.noRoles')}</p>
                ) : (
                  <div className="flex flex-wrap gap-x-4 gap-y-1">
                    {roles.map((r) => (
                      <label key={r} htmlFor={`grant-role-${r}`}
                        className="flex items-center gap-2 min-h-[44px] cursor-pointer min-w-0">
                        <input type="checkbox" id={`grant-role-${r}`}
                          checked={pickedRoles.includes(r)}
                          onChange={(e) =>
                            setPickedRoles((prev) =>
                              e.target.checked
                                ? [...prev, r].sort((a, b) => a.localeCompare(b))
                                : prev.filter((x) => x !== r),
                            )
                          }
                          className="w-4 h-4 shrink-0 rounded border-slate-600 bg-slate-800 text-brand-500 focus:ring-brand-500" />
                        <span className="text-sm font-mono text-slate-200 break-all">{r}</span>
                      </label>
                    ))}
                  </div>
                )}
                <p className="text-xs text-slate-500 mt-1">{t('form.rolesHint')}</p>
              </fieldset>
            </div>
            <div className="min-w-0">
              <label htmlFor="grant-ttl" className="block text-sm font-medium text-slate-300 mb-1">{t('form.tokenTtl')}</label>
              <input id="grant-ttl" type="number" min={1} inputMode="numeric" value={ttlSeconds}
                onChange={(e) => setTtlSeconds(e.target.value)}
                placeholder={t('form.tokenTtlPlaceholder')} className={field} />
              <HintWithDetail lead={t('form.tokenTtlLead')} detail={t('form.tokenTtlHint')} />
            </div>
            <div className="min-w-0">
              <label htmlFor="grant-max-ttl" className="block text-sm font-medium text-slate-300 mb-1">{t('form.tokenMaxTtl')}</label>
              <input id="grant-max-ttl" type="number" min={1} inputMode="numeric" value={maxTtlSeconds}
                onChange={(e) => setMaxTtlSeconds(e.target.value)}
                placeholder={t('form.tokenMaxTtlPlaceholder')} className={field} />
              <HintWithDetail lead={t('form.tokenMaxTtlLead')} detail={t('form.tokenMaxTtlHint')} />
            </div>
            <div className="min-w-0">
              <label htmlFor="grant-desc" className="block text-sm font-medium text-slate-300 mb-1">{t('form.description')}</label>
              <input id="grant-desc" type="text" value={description} onChange={(e) => setDescription(e.target.value)} className={field} />
            </div>
            <div className="flex flex-wrap gap-2">
              <button type="submit" disabled={creating}
                className="px-4 py-2 min-h-[44px] rounded-lg text-sm font-medium bg-brand-600 hover:bg-brand-600/80 disabled:bg-slate-700 text-white transition-colors">
                {creating
                  ? (editing ? t('actions.saving') : t('actions.creating'))
                  : (editing ? t('actions.save') : t('actions.create'))}
              </button>
              {editing && (
                <button type="button" onClick={resetForm}
                  className="px-4 py-2 min-h-[44px] rounded-lg text-sm font-medium bg-slate-700 hover:bg-slate-600 text-slate-200 transition-colors">
                  {t('actions.cancel')}
                </button>
              )}
            </div>
          </form>
        )}

        {loading ? (
          <LoadingSpinner />
        ) : grants.length === 0 ? (
          <EmptyState message={t('empty')} />
        ) : (
          <>
            <div className="hidden md:block bg-slate-800/50 rounded-lg border border-slate-700/50 overflow-x-auto">
              <table className="w-full">
                <thead>
                  <tr className="border-b border-slate-700/50">
                    <SortableHeader label={t('columns.name')} sortKey="name" sortState={sortState} onSort={toggleSort} />
                    <SortableHeader label={t('columns.issuer')} sortKey="issuer" sortState={sortState} onSort={toggleSort} />
                    <th className="px-4 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">{t('columns.conditions')}</th>
                    <th className="px-4 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">{t('columns.roles')}</th>
                    <th className="px-4 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">{t('columns.tokenTtl')}</th>
                    <th className="px-4 py-3 text-right text-xs font-medium text-slate-400 uppercase tracking-wider">{t('columns.actions')}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-700/30">
                  {sortedItems.map((p) => (
                    <tr key={p.id} className="hover:bg-slate-700/20 transition-colors">
                      <td className="px-4 py-3">
                        <div className="text-sm font-medium text-slate-100">{p.attributes.name}</div>
                        {p.attributes.description && <div className="text-xs text-slate-500 mt-0.5">{p.attributes.description}</div>}
                        <div className="flex flex-wrap gap-1 mt-1"><Badges p={p} /></div>
                      </td>
                      <td className="px-4 py-3 text-xs font-mono text-slate-300">{p.attributes.issuer}</td>
                      <td className="px-4 py-3"><Conditions c={p.attributes.conditions} /></td>
                      <td className="px-4 py-3">
                        <div className="flex flex-wrap gap-1">
                          {(p.attributes.roles ?? []).map((r) => (
                            <span key={r} className="inline-flex items-center whitespace-nowrap px-2 py-0.5 rounded-full text-xs font-medium bg-brand-900/50 text-brand-200">{r}</span>
                          ))}
                        </div>
                      </td>
                      <td className="px-4 py-3 whitespace-nowrap text-sm font-mono text-slate-300">
                        {lifetimeLabel(p.attributes['token-ttl-seconds'], t('columns.tokenTtlDefault'), locale)}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex gap-2 justify-end">
                          <button onClick={() => handleEdit(p)} className={`${btn} bg-slate-700 hover:bg-slate-600 text-slate-200`}>
                            {t('actions.edit')}
                          </button>
                          <button onClick={() => handleToggle(p)} className={`${btn} bg-slate-700 hover:bg-slate-600 text-slate-200`}>
                            {p.attributes.enabled ? t('actions.disable') : t('actions.enable')}
                          </button>
                          <button onClick={() => handleDelete(p)} className={`${btn} bg-red-900/40 hover:bg-red-900/60 text-red-300`}>
                            {t('actions.delete')}
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <MobileCardList>
              {sortedItems.map((p) => (
                <div key={p.id} className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-4">
                  <div className="text-sm font-medium text-slate-100 break-all">{p.attributes.name}</div>
                  {p.attributes.description && <div className="text-xs text-slate-500 mt-0.5">{p.attributes.description}</div>}
                  <div className="flex flex-wrap gap-1 mt-2"><Badges p={p} /></div>
                  <dl className="mt-3 space-y-2 text-xs">
                    <div>
                      <dt className="text-slate-400">{t('columns.issuer')}</dt>
                      <dd className="font-mono text-slate-200 break-all">{p.attributes.issuer}</dd>
                    </div>
                    <div>
                      <dt className="text-slate-400">{t('columns.conditions')}</dt>
                      <dd className="mt-1"><Conditions c={p.attributes.conditions} /></dd>
                    </div>
                    <div>
                      <dt className="text-slate-400">{t('columns.roles')}</dt>
                      <dd className="mt-1 flex flex-wrap gap-1">
                        {(p.attributes.roles ?? []).map((r) => (
                          <span key={r} className="inline-flex items-center whitespace-nowrap px-2 py-0.5 rounded-full text-xs font-medium bg-brand-900/50 text-brand-200">{r}</span>
                        ))}
                      </dd>
                    </div>
                    <div>
                      <dt className="text-slate-400">{t('columns.tokenTtl')}</dt>
                      <dd className="mt-1 font-mono text-slate-300">
                        {lifetimeLabel(p.attributes['token-ttl-seconds'], t('columns.tokenTtlDefault'), locale)}
                      </dd>
                    </div>
                  </dl>
                  <div className="flex flex-wrap gap-2 mt-3">
                    <button onClick={() => handleEdit(p)} className={`${btn} bg-slate-700 hover:bg-slate-600 text-slate-200`}>
                      {t('actions.edit')}
                    </button>
                    <button onClick={() => handleToggle(p)} className={`${btn} bg-slate-700 hover:bg-slate-600 text-slate-200`}>
                      {p.attributes.enabled ? t('actions.disable') : t('actions.enable')}
                    </button>
                    <button onClick={() => handleDelete(p)} className={`${btn} bg-red-900/40 hover:bg-red-900/60 text-red-300`}>
                      {t('actions.delete')}
                    </button>
                  </div>
                </div>
              ))}
            </MobileCardList>
          </>
        )}
      </main>
    </>
  )
}
