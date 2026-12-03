'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { useTranslations } from 'next-intl'
import NavBar from '@/components/nav-bar'
import { PageHeader } from '@/components/page-header'
import { LoadingSpinner } from '@/components/loading-spinner'
import { ErrorBanner } from '@/components/error-banner'
import { EmptyState } from '@/components/empty-state'
import { getAuthState } from '@/lib/auth'
import { useConfirm } from '@/lib/use-confirm'
import { apiFetch, fetchAllPages } from '@/lib/api'
import { useFormat } from '@/lib/format'
import {
  LINKS_PATH,
  type LinkError,
  type VcsAccount,
  type VcsHost,
  type VcsLink,
  declareBody,
  errorDetail,
  hostKey,
  hostLabel,
  isolate,
  linkError,
  loadAvatar,
  parseAccount,
  parseHosts,
  parseLinks,
  pinChoices,
  pinDelegatesAdmin,
  previewBody,
  providerName,
} from '@/lib/vcs-identity-links'

const JSON_API = { 'Content-Type': 'application/vnd.api+json' }
const INPUT =
  'w-full min-h-11 sm:min-h-0 px-3 py-2 border border-slate-600 rounded-lg bg-slate-700 text-slate-100 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-brand-500 focus:border-transparent'
const BUTTON =
  'min-h-11 px-4 py-2 rounded-lg text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed'

// The CSP keeps img-src to self/data/blob, so a remote avatar is fetched into a
// blob URL typed by an allowlist; anything else falls back to an initial.
function useAvatar(url: string): string | null {
  const [src, setSrc] = useState<string | null>(null)
  useEffect(() => {
    let objectUrl: string | null = null
    let cancelled = false
    void loadAvatar(url, (u, init) => fetch(u, init)).then((blob) => {
      if (cancelled || !blob) return
      objectUrl = URL.createObjectURL(blob)
      setSrc(objectUrl)
    })
    return () => {
      cancelled = true
      if (objectUrl) URL.revokeObjectURL(objectUrl)
      setSrc(null)
    }
  }, [url])
  return src
}

function Avatar({ account, alt }: { account: VcsAccount; alt: string }) {
  const src = useAvatar(account.avatarUrl)
  if (src) {
    // eslint-disable-next-line @next/next/no-img-element -- a blob: URL of a fetched avatar; next/image cannot optimise it
    return <img src={src} alt={alt} className="w-14 h-14 rounded-full flex-shrink-0 bg-slate-700" />
  }
  return (
    <div
      role="img"
      aria-label={alt}
      data-testid="vcs-avatar-initial"
      className="w-14 h-14 rounded-full flex-shrink-0 bg-slate-700 text-slate-300 text-xl font-semibold flex items-center justify-center uppercase"
    >
      {account.login.slice(0, 1)}
    </div>
  )
}

export default function VcsIdentitiesPage() {
  const router = useRouter()
  const t = useTranslations('settings.vcsIdentities')
  const { confirmDelete } = useConfirm()
  const fmt = useFormat()

  const [hosts, setHosts] = useState<VcsHost[]>([])
  const [hostsLoading, setHostsLoading] = useState(true)
  const [hostsError, setHostsError] = useState('')
  const [roles, setRoles] = useState<string[]>([])
  const [links, setLinks] = useState<VcsLink[]>([])
  const [linksLoading, setLinksLoading] = useState(true)
  const [listError, setListError] = useState('')

  const [hostValue, setHostValue] = useState('')
  const [login, setLogin] = useState('')
  const [account, setAccount] = useState<VcsAccount | null>(null)
  const [pin, setPin] = useState<Set<string>>(new Set())
  const [busy, setBusy] = useState<'preview' | 'declare' | null>(null)
  const [formError, setFormError] = useState('')
  const [notice, setNotice] = useState('')
  const [mismatch, setMismatch] = useState<VcsLink | null>(null)
  const [revokingId, setRevokingId] = useState<string | null>(null)

  useEffect(() => {
    const auth = getAuthState()
    if (!auth) {
      router.push('/login')
      return
    }
    setRoles(pinChoices(auth.roles ?? []))
    void loadHosts()
    void loadLinks()
    // eslint-disable-next-line react-hooks/exhaustive-deps -- initial mount load only
  }, [router])

  function describe(err: LinkError): string {
    return t(`errors.${err.kind}`, { status: err.status, roles: isolate(err.roles ?? '') })
  }

  async function loadHosts() {
    try {
      const found = parseHosts(await fetchAllPages(`${LINKS_PATH}/hosts`))
      setHosts(found)
      setHostValue((v) => v || (found[0] ? hostKey(found[0]) : ''))
    } catch {
      setHostsError(t('errors.loadHosts'))
    } finally {
      setHostsLoading(false)
    }
  }

  async function loadLinks() {
    try {
      setLinks(parseLinks(await fetchAllPages(LINKS_PATH)))
      setListError('')
    } catch {
      setListError(t('errors.load'))
    } finally {
      setLinksLoading(false)
    }
  }

  const host = hosts.find((h) => hostKey(h) === hostValue) ?? null

  function resetPreview() {
    setAccount(null)
    setFormError('')
  }

  async function preview() {
    if (!host || !login.trim()) return
    setBusy('preview')
    setFormError('')
    setNotice('')
    setMismatch(null)
    setAccount(null)
    try {
      const res = await apiFetch(`${LINKS_PATH}/preview`, {
        method: 'POST',
        headers: JSON_API,
        body: JSON.stringify(previewBody(host, login)),
      })
      if (!res.ok) {
        setFormError(describe(linkError(res.status, await errorDetail(res))))
        return
      }
      const found = parseAccount((await res.json())?.data)
      if (found) setAccount(found)
      else setFormError(describe({ kind: 'generic', status: res.status }))
    } catch {
      setFormError(describe({ kind: 'network', status: 0 }))
    } finally {
      setBusy(null)
    }
  }

  async function declare() {
    if (!host || !account || pin.size === 0) return
    setBusy('declare')
    setFormError('')
    try {
      const res = await apiFetch(LINKS_PATH, {
        method: 'POST',
        headers: JSON_API,
        body: JSON.stringify(declareBody(host, login, pin)),
      })
      if (!res.ok) {
        setFormError(describe(linkError(res.status, await errorDetail(res))))
        return
      }
      const [created] = parseLinks([(await res.json())?.data])
      if (created) setLinks((prev) => [...prev.filter((l) => l.id !== created.id), created])
      // The server resolves the login again; if it now names another account, say so at once.
      if (created && created.vcsUserId !== account.id) {
        setMismatch(created)
      } else {
        setNotice(t('declared', { login: isolate(`@${created?.login ?? account.login}`), host: isolate(host.host) }))
      }
      setLogin('')
      setAccount(null)
      setPin(new Set())
    } catch {
      setFormError(describe({ kind: 'network', status: 0 }))
    } finally {
      setBusy(null)
    }
  }

  async function revoke(link: VcsLink) {
    if (!confirmDelete(t('confirmRevoke', { login: isolate(`@${link.login}`), host: isolate(link.host) }))) return
    setRevokingId(link.id)
    setListError('')
    setNotice('')
    try {
      const res = await apiFetch(`${LINKS_PATH}/${encodeURIComponent(link.id)}`, { method: 'DELETE' })
      if (res.ok || res.status === 404) {
        setLinks((prev) => prev.filter((l) => l.id !== link.id))
        setMismatch((m) => (m?.id === link.id ? null : m))
      }
      if (!res.ok) setListError(describe(linkError(res.status, await errorDetail(res))))
    } catch {
      setListError(describe({ kind: 'network', status: 0 }))
    } finally {
      setRevokingId(null)
    }
  }

  function togglePin(role: string) {
    setPin((prev) => {
      const next = new Set(prev)
      if (next.has(role)) next.delete(role)
      else next.add(role)
      return next
    })
  }

  const linkedVia = (via: string) => (via === 'declared' ? t('linkedVia.declared') : via)

  const pinnedRoles = (link: VcsLink) => (
    <div className="flex flex-wrap gap-1">
      {link.pinnedRoles.map((r) => (
        <span
          key={r}
          className={`inline-block px-1.5 py-0.5 rounded text-xs font-mono ${
            r === 'admin' ? 'bg-amber-900/50 text-amber-300' : 'bg-slate-700/60 text-slate-300'
          }`}
        >
          {r}
        </span>
      ))}
    </div>
  )

  const revokeButton = (link: VcsLink, full = false) => (
    <button
      type="button"
      onClick={() => revoke(link)}
      disabled={revokingId === link.id}
      aria-label={t('revokeLabel', { login: `@${link.login}`, host: link.host })}
      className={`${BUTTON} ${full ? 'w-full mt-3' : ''} bg-red-900/40 hover:bg-red-900/60 text-red-300`}
    >
      {revokingId === link.id ? t('revoking') : t('revoke')}
    </button>
  )

  return (
    <>
      <NavBar />
      <main className="px-4 sm:px-6 lg:px-8 py-8 max-w-4xl mx-auto">
        <PageHeader title={t('title')} description={t('description')} />

        <div className="mb-6 p-4 rounded-lg border border-amber-800/50 bg-amber-900/20 text-sm space-y-2">
          <p className="text-slate-300">{t('whatItIs')}</p>
          <p className="text-amber-300" data-testid="vcs-link-not-honoured">
            {t('notHonouredYet')}
          </p>
        </div>

        {notice && (
          <div
            role="status"
            className="mb-4 p-3 bg-green-900/30 text-green-300 rounded-lg text-sm border border-green-800/50"
          >
            {notice}
          </div>
        )}

        {mismatch && account === null && (
          <div
            role="alert"
            data-testid="vcs-link-mismatch"
            className="mb-4 p-3 rounded-lg text-sm bg-amber-900/30 text-amber-300 border border-amber-800/50"
          >
            <p>
              {t('mismatch', {
                login: isolate(`@${mismatch.login}`),
                host: isolate(mismatch.host),
                id: isolate(mismatch.vcsUserId),
              })}
            </p>
            {revokeButton(mismatch, true)}
          </div>
        )}

        <section aria-labelledby="vcs-link-form-heading" className="mb-8">
          <h2 id="vcs-link-form-heading" className="text-lg font-semibold text-slate-100 mb-3">
            {t('form.heading')}
          </h2>
          {hostsLoading ? (
            <LoadingSpinner />
          ) : hostsError ? (
            <ErrorBanner message={hostsError} />
          ) : hosts.length === 0 ? (
            <EmptyState message={t('noHosts')} />
          ) : (
            <form
              onSubmit={(e) => {
                e.preventDefault()
                void (account ? declare() : preview())
              }}
              className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-4 space-y-4"
            >
              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label htmlFor="vcs-host" className="block text-sm font-medium text-slate-300 mb-1">
                    {t('form.host')}
                  </label>
                  <select
                    id="vcs-host"
                    value={hostValue}
                    onChange={(e) => {
                      setHostValue(e.target.value)
                      resetPreview()
                    }}
                    className={INPUT}
                  >
                    {hosts.map((h) => (
                      <option key={hostKey(h)} value={hostKey(h)}>
                        {hostLabel(h)}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label htmlFor="vcs-login" className="block text-sm font-medium text-slate-300 mb-1">
                    {t('form.login')}
                  </label>
                  <input
                    id="vcs-login"
                    type="text"
                    dir="ltr"
                    value={login}
                    autoComplete="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    onChange={(e) => {
                      setLogin(e.target.value)
                      resetPreview()
                    }}
                    placeholder={t('form.loginPlaceholder')}
                    aria-describedby="vcs-login-help"
                    className={INPUT}
                  />
                </div>
              </div>
              <p id="vcs-login-help" className="text-xs text-slate-400">
                {t('form.loginHelp')}
              </p>

              {!account && (
                <button
                  type="submit"
                  disabled={!login.trim() || busy !== null}
                  className={`${BUTTON} w-full sm:w-auto bg-slate-700 hover:bg-slate-600 text-slate-100`}
                >
                  {busy === 'preview' ? t('form.previewing') : t('form.preview')}
                </button>
              )}

              {formError && <ErrorBanner message={formError} />}

              {account && (
                <>
                  <div
                    data-testid="vcs-account-preview"
                    className="p-4 rounded-lg border border-slate-600/60 bg-slate-900/40"
                  >
                    <p className="text-sm font-medium text-slate-300 mb-3">{t('preview.heading')}</p>
                    <div className="flex items-center gap-4 min-w-0">
                      <Avatar account={account} alt={t('preview.avatarAlt', { login: `@${account.login}` })} />
                      <div className="min-w-0">
                        <div className="text-slate-100 font-medium break-words">
                          {account.name || <span className="italic text-slate-400">{t('preview.noName')}</span>}
                        </div>
                        <div className="text-slate-300 font-mono text-sm break-all"><bdi>@{account.login}</bdi></div>
                        <div className="text-slate-400 text-xs mt-1 break-all">
                          {t('preview.id', { id: isolate(account.id), provider: isolate(providerName(account.provider)) })}
                        </div>
                      </div>
                    </div>
                    <p className="text-xs text-slate-400 mt-3">{t('preview.notVerified')}</p>
                  </div>

                  <fieldset>
                    <legend className="text-sm font-medium text-slate-300 mb-1">{t('pin.legend')}</legend>
                    <p className="text-xs text-slate-400">{t('pin.help')}</p>
                    <p className="text-xs text-slate-400 mt-1">{t('pin.ownerNote')}</p>
                    <p className="text-xs text-slate-400 mt-1 mb-3">{t('pin.assignedOnly')}</p>
                    {roles.length === 0 ? (
                      <p className="text-sm text-slate-400 italic">{t('pin.noRoles')}</p>
                    ) : (
                      <div className="flex flex-wrap gap-2">
                        {roles.map((role) => (
                          <label
                            key={role}
                            className={`flex items-center gap-2 min-h-11 px-3 py-1.5 rounded-lg border text-sm cursor-pointer transition-colors ${
                              pin.has(role)
                                ? 'bg-brand-900/30 border-brand-700/50 text-brand-200'
                                : 'bg-slate-700/50 border-slate-600/50 text-slate-300 hover:bg-slate-700'
                            }`}
                          >
                            <input
                              type="checkbox"
                              checked={pin.has(role)}
                              onChange={() => togglePin(role)}
                              className="w-4 h-4 rounded border-slate-600 bg-slate-700 text-brand-600 focus:ring-brand-500"
                            />
                            <span className="font-mono break-all">{role}</span>
                          </label>
                        ))}
                      </div>
                    )}
                    {pinDelegatesAdmin(pin) && (
                      <p
                        role="alert"
                        className="mt-3 p-3 rounded-lg text-sm bg-amber-900/30 text-amber-300 border border-amber-800/50"
                      >
                        {t('pin.adminWarning')}
                      </p>
                    )}
                  </fieldset>

                  <div className="flex flex-col-reverse sm:flex-row gap-2">
                    <button
                      type="button"
                      onClick={resetPreview}
                      disabled={busy !== null}
                      className={`${BUTTON} bg-slate-700 hover:bg-slate-600 text-slate-300`}
                    >
                      {t('form.back')}
                    </button>
                    <button
                      type="submit"
                      disabled={pin.size === 0 || busy !== null}
                      className={`${BUTTON} bg-brand-600 hover:bg-brand-600/80 text-white`}
                    >
                      {busy === 'declare' ? t('form.declaring') : t('form.declare')}
                    </button>
                  </div>
                </>
              )}
            </form>
          )}
        </section>

        <section aria-labelledby="vcs-links-heading">
          <h2 id="vcs-links-heading" className="text-lg font-semibold text-slate-100 mb-3">
            {t('list.heading')}
          </h2>
          {listError && <ErrorBanner message={listError} />}
          {linksLoading ? (
            <LoadingSpinner />
          ) : links.length === 0 ? (
            <EmptyState message={t('empty')} />
          ) : (
            <>
              <div className="hidden md:block bg-slate-800/50 rounded-lg border border-slate-700/50 overflow-hidden">
                <table className="w-full text-sm table-fixed">
                  <thead>
                    <tr className="border-b border-slate-700/50">
                      <th className="w-2/5 text-start px-4 py-3 text-slate-400 font-medium">{t('columns.account')}</th>
                      <th className="text-start px-4 py-3 text-slate-400 font-medium">{t('columns.pinnedRoles')}</th>
                      <th className="text-start px-4 py-3 text-slate-400 font-medium">{t('columns.linked')}</th>
                      <th className="w-32 px-4 py-3">
                        <span className="sr-only">{t('columns.actions')}</span>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {links.map((l) => (
                      <tr key={l.id} className="border-b border-slate-700/30 last:border-0 align-top">
                        <td className="px-4 py-3">
                          <div className="font-mono text-slate-200 break-all"><bdi>@{l.login}</bdi></div>
                          <div className="text-xs text-slate-400 break-all"><bdi>{hostLabel(l)}</bdi></div>
                          <div className="text-xs text-slate-500 break-all">
                            {t('preview.id', { id: isolate(l.vcsUserId), provider: isolate(providerName(l.provider)) })}
                          </div>
                        </td>
                        <td className="px-4 py-3">
                          {pinnedRoles(l)}
                        </td>
                        <td className="px-4 py-3 text-xs text-slate-400">
                          <div>{fmt.dateTime(l.linkedAt)}</div>
                          <div>{linkedVia(l.linkedVia)}</div>
                        </td>
                        <td className="px-4 py-3 text-end">
                          {revokeButton(l)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <ul className="md:hidden space-y-3">
                {links.map((l) => (
                  <li key={l.id} className="bg-slate-800/50 rounded-lg border border-slate-700/50 p-4">
                    <div className="font-mono text-sm text-slate-200 break-all"><bdi>@{l.login}</bdi></div>
                    <div className="text-xs text-slate-400 break-all"><bdi>{hostLabel(l)}</bdi></div>
                    <div className="text-xs text-slate-500 break-all">
                      {t('preview.id', { id: isolate(l.vcsUserId), provider: isolate(providerName(l.provider)) })}
                    </div>
                    <div className="mt-2">
                      {pinnedRoles(l)}
                    </div>
                    <div className="mt-2 text-xs text-slate-400">
                      {fmt.dateTime(l.linkedAt)} · {linkedVia(l.linkedVia)}
                    </div>
                    {revokeButton(l, true)}
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      </main>
    </>
  )
}
