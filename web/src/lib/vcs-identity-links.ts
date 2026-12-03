/** Pure logic behind `/settings/vcs-identities`, kept out of the page so unit tests drive it. */

export const LINKS_PATH = '/api/v1/vcs-identity-links'

export interface VcsHost {
  provider: string
  host: string
}

export interface VcsAccount {
  provider: string
  host: string
  id: string
  login: string
  name: string
  avatarUrl: string
}

export interface VcsLink {
  id: string
  provider: string
  host: string
  vcsUserId: string
  login: string
  pinnedRoles: string[]
  linkedVia: string
  linkedAt: string
}

const PROVIDER_NAMES: Record<string, string> = { github: 'GitHub', gitlab: 'GitLab' }

export function providerName(provider: string): string {
  return PROVIDER_NAMES[provider] ?? provider
}

/** One stable value per (provider, host), for a `<select>` option. */
export function hostKey(h: VcsHost): string {
  return `${h.provider}:${h.host}`
}

/** Hostnames and product names, so not copy to translate. */
export function hostLabel(h: VcsHost): string {
  return `${h.host} (${providerName(h.provider)})`
}

type Resource = { id?: unknown; attributes?: Record<string, unknown> }

const str = (v: unknown) => (typeof v === 'string' ? v : v == null ? '' : String(v))

export function parseHosts(data: unknown): VcsHost[] {
  if (!Array.isArray(data)) return []
  return data
    .map((r: Resource) => ({ provider: str(r?.attributes?.provider), host: str(r?.attributes?.host) }))
    .filter((h) => h.provider && h.host)
}

export function parseAccount(r: Resource | undefined): VcsAccount | null {
  const a = r?.attributes
  if (!a || !str(a['vcs-user-id'])) return null
  return {
    provider: str(a.provider),
    host: str(a.host),
    id: str(a['vcs-user-id']),
    login: str(a['vcs-login']),
    name: str(a.name),
    avatarUrl: str(a['avatar-url']),
  }
}

export function parseLinks(data: unknown): VcsLink[] {
  if (!Array.isArray(data)) return []
  return data
    .filter((r: Resource) => typeof r?.id === 'string' && r.attributes)
    .map((r: Resource) => {
      const a = r.attributes!
      const pinned = Array.isArray(a['pinned-roles']) ? a['pinned-roles'].map(str) : []
      return {
        id: str(r.id),
        provider: str(a.provider),
        host: str(a.host),
        vcsUserId: str(a['vcs-user-id']),
        login: str(a['vcs-login']),
        pinnedRoles: pinned,
        linkedVia: str(a['linked-via']),
        linkedAt: str(a['linked-at']),
      }
    })
}

/** The declare body; the login is trimmed, nothing else is transformed. */
export function declareBody(h: VcsHost, login: string, pin: Iterable<string>) {
  return {
    data: {
      type: 'vcs-identity-links',
      attributes: {
        provider: h.provider,
        host: h.host,
        'vcs-login': login.trim(),
        'pinned-roles': [...pin].sort(),
      },
    },
  }
}

export function previewBody(h: VcsHost, login: string) {
  return {
    data: {
      type: 'vcs-identity-links',
      attributes: { provider: h.provider, host: h.host, 'vcs-login': login.trim() },
    },
  }
}

/** The pin checkboxes: the caller's own roles, `everyone` first, `admin` last; none preselected. */
export function pinChoices(roles: readonly string[]): string[] {
  const rank = (r: string) => (r === 'everyone' ? 0 : r === 'admin' ? 2 : 1)
  return [...new Set(roles.filter(Boolean))].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
}

export function pinDelegatesAdmin(pin: Iterable<string>): boolean {
  return [...pin].includes('admin')
}

/** Every refusal the page explains in its own words; `pinNotHeld` carries the role names. */
export type LinkErrorKind =
  | 'alreadyLinked'
  | 'notFound'
  | 'notPerson'
  | 'invalidLogin'
  | 'noConnection'
  | 'providerUnreachable'
  | 'notInteractive'
  | 'noIdentityProvider'
  | 'pinEmpty'
  | 'pinNotHeld'
  | 'linkGone'
  | 'recordFailed'
  | 'network'
  | 'generic'

export const LINK_ERROR_KINDS: readonly LinkErrorKind[] = [
  'alreadyLinked',
  'notFound',
  'notPerson',
  'invalidLogin',
  'noConnection',
  'providerUnreachable',
  'notInteractive',
  'noIdentityProvider',
  'pinEmpty',
  'pinNotHeld',
  'linkGone',
  'recordFailed',
  'network',
  'generic',
]

export interface LinkError {
  kind: LinkErrorKind
  status: number
  roles?: string
}

// Refusals share statuses, so the kind is read off each message's opening;
// a unit test pins these prefixes against the service and router sources.
export const DETAIL_PREFIXES: ReadonlyArray<readonly [string, LinkErrorKind]> = [
  ['No account with that login', 'notFound'],
  ['Only an account the VCS host confirms is a person', 'notPerson'],
  ['vcs-login must be a VCS username', 'invalidLogin'],
  ['No VCS connection is configured', 'noConnection'],
  ['pinned-roles must be a non-empty list', 'pinEmpty'],
  ['You can only pin roles assigned to you now', 'pinNotHeld'],
  ['This principal has no recorded identity provider', 'noIdentityProvider'],
  ['VCS identity links can only be managed', 'notInteractive'],
  ['The VCS host could not be asked', 'providerUnreachable'],
  ['The link could not be recorded', 'recordFailed'],
]

/** Status 0 is a fetch that rejected; a bare gateway answer is the BFF or a proxy, not the API. */
const NETWORK_STATUSES = new Set([0, 502, 503, 504])

/** Map a refused response to what the page says; never echoes a holder. */
export function linkError(status: number, detail: unknown): LinkError {
  if (status === 409) return { kind: 'alreadyLinked', status }
  if (status === 404) return { kind: 'linkGone', status }
  const text = typeof detail === 'string' ? detail : ''
  const hit = DETAIL_PREFIXES.find(([prefix]) => text.startsWith(prefix))
  if (hit) {
    if (hit[1] === 'pinNotHeld') {
      const roles = text.slice(text.lastIndexOf(':') + 1).trim()
      return { kind: 'pinNotHeld', status, roles }
    }
    return { kind: hit[1], status }
  }
  if (status === 403) return { kind: 'notInteractive', status }
  if (NETWORK_STATUSES.has(status)) return { kind: 'network', status }
  return { kind: 'generic', status }
}

/** The `detail` of a JSON:API error body, either envelope. */
export async function errorDetail(res: Response): Promise<string> {
  const body = await res.json().catch(() => null)
  const d = body?.detail ?? body?.errors?.[0]?.detail
  return typeof d === 'string' ? d : ''
}

/** First-strong isolates, so a login or host keeps its own direction inside RTL prose. */
export function isolate(text: string): string {
  return `\u2068${text}\u2069`
}

export const AVATAR_MAX_BYTES = 1_000_000

// SVG is excluded: a blob: URL is same-origin, so an SVG opened in its own tab runs script here.
const AVATAR_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp'])

/** The allowlisted image type a Content-Type names, or null. */
export function avatarType(contentType: string | null): string | null {
  const base = (contentType ?? '').split(';')[0].trim().toLowerCase()
  return AVATAR_TYPES.has(base) ? base : null
}

function isHttps(url: string): boolean {
  try {
    return new URL(url).protocol === 'https:'
  } catch {
    return false
  }
}

async function readCapped(res: Response, max: number): Promise<Uint8Array | null> {
  const declared = Number(res.headers.get('content-length'))
  if (Number.isFinite(declared) && declared > max) return null
  if (!res.body) return null
  const reader = res.body.getReader()
  const parts: Uint8Array[] = []
  let total = 0
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    total += value.byteLength
    if (total > max) {
      await reader.cancel().catch(() => {})
      return null
    }
    parts.push(value)
  }
  if (total === 0) return null
  const out = new Uint8Array(total)
  let at = 0
  for (const p of parts) {
    out.set(p, at)
    at += p.byteLength
  }
  return out
}

type FetchLike = (url: string, init: RequestInit) => Promise<Response>

// An avatar as a blob typed by the allowlist (never the server's), or null for the initial letter.
// No credentials, referrer or redirects; https only.
export async function loadAvatar(url: string, fetchImpl: FetchLike): Promise<Blob | null> {
  if (!isHttps(url)) return null
  try {
    const res = await fetchImpl(url, { credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error' })
    if (!res.ok || (res.url && !isHttps(res.url))) return null
    const type = avatarType(res.headers.get('content-type'))
    if (!type) return null
    const bytes = await readCapped(res, AVATAR_MAX_BYTES)
    return bytes ? new Blob([bytes as BlobPart], { type }) : null
  } catch {
    return null
  }
}
