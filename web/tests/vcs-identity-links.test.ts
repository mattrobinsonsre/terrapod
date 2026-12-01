import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { describe, it } from 'node:test'

import {
  DETAIL_PREFIXES,
  LINK_ERROR_KINDS,
  AVATAR_MAX_BYTES,
  avatarType,
  declareBody,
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
} from '../src/lib/vcs-identity-links.ts'

// The server answers refusals with messages, not codes; the gates below derive them from its source.

const REPO = join(import.meta.dirname, '..', '..')
const SERVICE = readFileSync(join(REPO, 'services/terrapod/services/vcs_identity_service.py'), 'utf8')
const ROUTER = readFileSync(join(REPO, 'services/terrapod/api/routers/vcs_identity_links.py'), 'utf8')
const MESSAGES = join(import.meta.dirname, '..', 'messages')
const CONFIG = readFileSync(join(import.meta.dirname, '..', 'src', 'i18n', 'config.ts'), 'utf8')
const PAGE = readFileSync(
  join(import.meta.dirname, '..', 'src', 'app', 'settings', 'vcs-identities', 'page.tsx'),
  'utf8',
)

/** Each LinkRefused subclass and the status it answers with (422 unless set). */
function refusalStatuses(): Map<string, number> {
  const out = new Map<string, number>([['LinkRefused', 422]])
  const re = /^class (\w+)\((\w+)\):\n((?:[ \t]+.*\n|\n)*)/gm
  for (const m of SERVICE.matchAll(re)) {
    const parent = out.get(m[2])
    if (parent === undefined) continue
    const own = m[3].match(/status_code = (\d+)/)
    out.set(m[1], own ? Number(own[1]) : parent)
  }
  return out
}

/** `raise X("...")` with adjacent literals joined: the message the API sends. */
function raisedMessages(): Array<{ cls: string; message: string }> {
  const out: Array<{ cls: string; message: string }> = []
  for (const m of SERVICE.matchAll(/raise (\w+)\(\s*((?:f?"[^"]*"\s*)+)/g)) {
    const message = [...m[2].matchAll(/f?"([^"]*)"/g)].map((s) => s[1]).join('')
    out.push({ cls: m[1], message })
  }
  return out
}

/** `HTTPException(status_code=N, detail="...")` literals the router raises itself. */
function routerMessages(): Array<{ status: number; message: string }> {
  const re = /HTTPException\(\s*status_code=(\d+),\s*detail=\s*((?:"[^"]*"\s*)+)/g
  return [...ROUTER.matchAll(re)].map((m) => ({
    status: Number(m[1]),
    message: [...m[2].matchAll(/"([^"]*)"/g)].map((x) => x[1]).join(''),
  }))
}

/** Refusals the page cannot provoke, each with the reason. */
const UNREACHABLE: Record<string, string> = {
  UnsupportedProvider: 'the host picker offers only pairs the hosts route returned',
  'Expected a JSON:API body with data.attributes': 'the page always sends data.attributes',
}

describe('linkError maps every refusal the service can send', () => {
  const statuses = refusalStatuses()
  const raised = raisedMessages()

  it('finds the refusals it is about (a matcher that stops matching fails here)', () => {
    for (const cls of ['NotInteractive', 'AccountNotFound', 'BotAccount', 'InvalidPin', 'LookupFailed']) {
      assert.ok(statuses.has(cls), `${cls} not found in vcs_identity_service.py`)
    }
    assert.equal(statuses.get('LookupFailed'), 502)
    assert.equal(statuses.get('AlreadyLinked'), 409)
    assert.equal(statuses.get('NotInteractive'), 403)
    assert.ok(raised.length >= 8, `only ${raised.length} raised messages matched`)
  })

  it('gives each raised message its own kind, never the generic one', () => {
    for (const { cls, message } of raised) {
      const status = statuses.get(cls)
      if (status === undefined) continue
      if (cls in UNREACHABLE) continue
      const got = linkError(status, message)
      assert.notEqual(got.kind, 'generic', `${cls} (${status}) "${message}" maps to generic`)
    }
  })

  it('gives each message the router raises itself its own kind too', () => {
    const own = routerMessages()
    assert.ok(own.length >= 3, `only ${own.length} router messages matched`)
    assert.ok(own.some((r) => r.status === 500), 'the router no longer raises its 500')
    for (const { status, message } of own) {
      if (message in UNREACHABLE) continue
      const got = linkError(status, message)
      assert.notEqual(got.kind, 'generic', `router ${status} "${message}" maps to generic`)
    }
    assert.equal(linkError(500, 'The link could not be recorded; nothing was changed').kind, 'recordFailed')
  })

  it('keeps every exemption and every prefix tied to something the server still says', () => {
    const own = routerMessages()
    for (const key of Object.keys(UNREACHABLE)) {
      assert.ok(
        raised.some((r) => r.cls === key) || own.some((r) => r.message === key),
        `exemption ${key} is no longer raised`,
      )
    }
    for (const [prefix] of DETAIL_PREFIXES) {
      assert.ok(
        raised.some((r) => r.message.startsWith(prefix)) || own.some((r) => r.message.startsWith(prefix)),
        `nothing the server raises starts with "${prefix}"`,
      )
    }
  })

  it('maps by status where the status alone decides', () => {
    assert.equal(linkError(409, 'anything').kind, 'alreadyLinked')
    assert.equal(linkError(502, 'The VCS host could not be asked about that login; try again later').kind, 'providerUnreachable')
    assert.equal(linkError(404, 'VCS identity link not found').kind, 'linkGone')
    assert.equal(linkError(403, 'some other 403').kind, 'notInteractive')
    assert.equal(linkError(500, 'boom').kind, 'generic')
    assert.equal(linkError(422, undefined).kind, 'generic')
  })

  it('blames the network, not the VCS host, when Terrapod itself was not reached', () => {
    // status 0 is a fetch that rejected; a bare 502/503/504 is the BFF or a proxy, not the API.
    for (const status of [0, 502, 503, 504]) assert.equal(linkError(status, '').kind, 'network', String(status))
    assert.equal(linkError(502, 'Bad Gateway').kind, 'network')
  })

  it('never carries the 409 detail, so a holder can never be shown', () => {
    const got = linkError(409, 'held by someone@example.com')
    assert.deepEqual(Object.keys(got).sort(), ['kind', 'status'])
  })

  it('names the roles a pin may not hold', () => {
    const got = linkError(
      422,
      'You can only pin roles assigned to you now (not ones your identity provider grants at sign-in): ops, sre',
    )
    assert.deepEqual(got, { kind: 'pinNotHeld', status: 422, roles: 'ops, sre' })
  })
})

describe('pin choices', () => {
  it('offers the caller own roles, narrowest first and admin last, once each', () => {
    assert.deepEqual(pinChoices(['admin', 'sre', 'everyone', 'dev', 'sre', '']), [
      'everyone',
      'dev',
      'sre',
      'admin',
    ])
  })

  it('flags admin as a full delegation', () => {
    assert.equal(pinDelegatesAdmin(new Set(['dev'])), false)
    assert.equal(pinDelegatesAdmin(new Set(['dev', 'admin'])), true)
  })

  it('starts with nothing ticked', () => {
    assert.match(PAGE, /useState<Set<string>>\(new Set\(\)\)/)
    assert.doesNotMatch(PAGE, /setPin\(new Set\(\[/)
  })
})

describe('request and response shapes', () => {
  const gh = { provider: 'github', host: 'github.com' }

  it('builds kebab-case JSON:API bodies, trimming only the login', () => {
    assert.deepEqual(declareBody(gh, '  octocat ', new Set(['sre', 'dev'])), {
      data: {
        type: 'vcs-identity-links',
        attributes: { provider: 'github', host: 'github.com', 'vcs-login': 'octocat', 'pinned-roles': ['dev', 'sre'] },
      },
    })
    assert.deepEqual(previewBody(gh, 'octocat').data.attributes, {
      provider: 'github',
      host: 'github.com',
      'vcs-login': 'octocat',
    })
  })

  it('parses links, hosts and the previewed account', () => {
    const links = parseLinks([
      {
        id: 'vcsid-1',
        type: 'vcs-identity-links',
        attributes: {
          provider: 'gitlab',
          host: 'gitlab.example.com:8443',
          'vcs-user-id': '42',
          'vcs-login': 'jane',
          'pinned-roles': ['dev'],
          'linked-via': 'declared',
          'linked-at': '2026-11-30T12:00:00Z',
        },
      },
      { type: 'not-a-link' },
    ])
    assert.equal(links.length, 1)
    assert.deepEqual(links[0], {
      id: 'vcsid-1',
      provider: 'gitlab',
      host: 'gitlab.example.com:8443',
      vcsUserId: '42',
      login: 'jane',
      pinnedRoles: ['dev'],
      linkedVia: 'declared',
      linkedAt: '2026-11-30T12:00:00Z',
    })
    assert.equal(hostLabel(links[0]), 'gitlab.example.com:8443 (GitLab)')
    assert.deepEqual(parseHosts([{ attributes: gh }, { attributes: { provider: 'github' } }]), [gh])
    assert.equal(hostKey(gh), 'github:github.com')
    assert.equal(parseAccount({ attributes: { 'vcs-login': 'x' } }), null)
    assert.equal(
      parseAccount({ attributes: { 'vcs-user-id': '583231', 'vcs-login': 'octocat', name: 'The Octocat' } })?.id,
      '583231',
    )
  })
})

describe('avatars', () => {
  const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
  type Init = { status?: number; headers?: Record<string, string>; url?: string }
  /** A fetch that answers once with `body`, recording what it was asked. */
  function fakeFetch(body: BodyInit | null, init: Init = {}) {
    const calls: Array<{ url: string; opts: RequestInit }> = []
    const impl = async (url: string, opts: RequestInit) => {
      calls.push({ url, opts })
      const res = new Response(body, { status: init.status ?? 200, headers: init.headers })
      Object.defineProperty(res, 'url', { value: init.url ?? url })
      return res
    }
    return { impl, calls }
  }
  const URL_OK = 'https://avatars.example.test/u/1'

  it('keeps only png, jpeg, gif and webp, whatever the parameters', () => {
    assert.equal(avatarType('image/png'), 'image/png')
    assert.equal(avatarType('IMAGE/JPEG; charset=binary'), 'image/jpeg')
    assert.equal(avatarType('image/gif'), 'image/gif')
    assert.equal(avatarType('image/webp'), 'image/webp')
    for (const bad of ['image/svg+xml', 'text/html', 'image/svg+xml; charset=utf-8', 'application/octet-stream', '', null]) {
      assert.equal(avatarType(bad), null, String(bad))
    }
  })

  it('rebuilds a png as a png blob, fetched without credentials or redirects', async () => {
    const { impl, calls } = fakeFetch(PNG, { headers: { 'content-type': 'image/png', 'content-length': '8' } })
    const blob = await loadAvatar(URL_OK, impl)
    assert.ok(blob)
    assert.equal(blob!.type, 'image/png')
    assert.equal(blob!.size, 8)
    assert.equal(calls[0].opts.credentials, 'omit')
    assert.equal(calls[0].opts.redirect, 'error')
    assert.equal(calls[0].opts.referrerPolicy, 'no-referrer')
  })

  it('never keeps the server type: a mislabelled body is typed by the allowlist', async () => {
    const { impl } = fakeFetch(PNG, { headers: { 'content-type': 'image/jpeg; x=1' } })
    assert.equal((await loadAvatar(URL_OK, impl))!.type, 'image/jpeg')
  })

  it('refuses an svg, so it falls back to the initial', async () => {
    const svg = '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    const { impl } = fakeFetch(svg, { headers: { 'content-type': 'image/svg+xml' } })
    assert.equal(await loadAvatar(URL_OK, impl), null)
  })

  it('refuses an oversize image from its Content-Length before reading the body', async () => {
    let pulled = 0
    // highWaterMark 0: the stream pulls only when someone reads it.
    const stream = new ReadableStream({ pull(c) { pulled++; c.enqueue(PNG); c.close() } }, { highWaterMark: 0 })
    const { impl } = fakeFetch(stream, {
      headers: { 'content-type': 'image/png', 'content-length': String(AVATAR_MAX_BYTES + 1) },
    })
    assert.equal(await loadAvatar(URL_OK, impl), null)
    assert.equal(pulled, 0, 'the body was read although Content-Length already said too big')
  })

  it('stops reading a body with no length once it passes the cap', async () => {
    const chunk = new Uint8Array(256 * 1024)
    let sent = 0
    const stream = new ReadableStream({
      pull(c) {
        sent += chunk.length
        c.enqueue(chunk)
        if (sent > AVATAR_MAX_BYTES * 4) c.close()
      },
    })
    const { impl } = fakeFetch(stream, { headers: { 'content-type': 'image/png' } })
    assert.equal(await loadAvatar(URL_OK, impl), null)
    assert.ok(sent <= AVATAR_MAX_BYTES + 2 * chunk.length, `read ${sent} bytes past a ${AVATAR_MAX_BYTES} cap`)
  })

  it('refuses http, a non-https final url, a failed fetch and a non-2xx answer', async () => {
    const png = { headers: { 'content-type': 'image/png' } }
    const never = fakeFetch(PNG, png)
    assert.equal(await loadAvatar('http://avatars.example.test/u/1', never.impl), null)
    assert.equal(await loadAvatar('javascript:alert(1)', never.impl), null)
    assert.equal(await loadAvatar('', never.impl), null)
    assert.equal(never.calls.length, 0)
    assert.equal(await loadAvatar(URL_OK, fakeFetch(PNG, { ...png, url: 'http://elsewhere.test/a.png' }).impl), null)
    assert.equal(await loadAvatar(URL_OK, fakeFetch(PNG, { ...png, status: 404 }).impl), null)
    const throws = async () => { throw new TypeError('redirect mode is error') }
    assert.equal(await loadAvatar(URL_OK, throws), null)
  })
})

describe('bidi isolation', () => {
  it('wraps an identifier in first-strong isolates so an RTL sentence cannot flip it', () => {
    assert.equal(isolate('@octocat'), '\u2068@octocat\u2069')
  })
})

describe('the "not honoured yet" sentence expires with the dispatcher change', () => {
  // Only true while no PR-comment path resolves a link. When one does, this fails on purpose.
  it('holds only while nothing outside the service calls resolve_principal', () => {
    const root = join(REPO, 'services/terrapod')
    const files = (readdirSync(root, { recursive: true }) as string[]).filter((f) => f.endsWith('.py'))
    assert.ok(files.length > 100, `only ${files.length} python files under services/terrapod: re-point this gate`)
    assert.ok(files.includes('services/vcs_command_dispatcher.py'), 'the dispatcher moved: re-point this gate')
    assert.ok(SERVICE.includes('def resolve_principal('), 'resolve_principal moved: re-point this gate')
    const callers = files.filter(
      (f) => f !== 'services/vcs_identity_service.py' && /resolve_principal/.test(readFileSync(join(root, f), 'utf8')),
    )
    assert.deepEqual(
      callers,
      [],
      'Something now resolves VCS identity links (see the files above), so the page line "Nothing acts through ' +
        'a link until ..." is false. Delete settings.vcsIdentities.notHonouredYet from every catalogue ' +
        '(and en-GB), its JSX block (data-testid="vcs-link-not-honoured") in ' +
        'web/src/app/settings/vcs-identities/page.tsx, its E2E assertion in e2e/tests/vcs-identities.spec.ts ' +
        'and this test; then reword docs/vcs-workflows.md.',
    )
  })
})

describe('the page wording in every offered locale', () => {
  const locales = (() => {
    const block = CONFIG.match(/export const locales = \[([\s\S]*?)\] as const/)
    assert.ok(block, 'could not find the `locales` array')
    return [...block![1].matchAll(/'([^']+)'/g)].map((m) => m[1])
  })()
  const load = (l: string) => JSON.parse(readFileSync(join(MESSAGES, `${l}.json`), 'utf8'))
  const en = load('en').settings.vcsIdentities

  it('has an error message for every kind (the page builds these keys at runtime)', () => {
    for (const loc of locales.filter((l) => l !== 'en-GB')) {
      const errors = load(loc).settings?.vcsIdentities?.errors ?? {}
      for (const kind of LINK_ERROR_KINDS) {
        assert.equal(typeof errors[kind], 'string', `${loc}: settings.vcsIdentities.errors.${kind}`)
      }
    }
  })

  it('never uses the catalogue own word for Cancel as its word for Revoke', () => {
    // A confirm() offers OK/Cancel; a Revoke button reading "Cancel" makes the dialog ambiguous.
    for (const loc of locales) {
      const cat = load(loc)
      const revoke = cat.settings?.vcsIdentities?.revoke
      if (!revoke) continue
      const cancels = new Set<string>()
      const walk = (o: Record<string, unknown>) => {
        for (const [k, v] of Object.entries(o)) {
          if (v && typeof v === 'object') walk(v as Record<string, unknown>)
          else if (k.toLowerCase() === 'cancel' && typeof v === 'string') cancels.add(v.trim().toLowerCase())
        }
      }
      walk(cat)
      assert.ok(loc === 'en-GB' || cancels.size > 0, `${loc}: no cancel key found; re-point this gate`)
      assert.ok(!cancels.has(revoke.trim().toLowerCase()), `${loc}: revoke reads "${revoke}", the same as Cancel`)
    }
  })

  it('never names the holder of a claimed account', () => {
    for (const loc of locales.filter((l) => l !== 'en-GB')) {
      const msg: string = load(loc).settings.vcsIdentities.errors.alreadyLinked
      assert.doesNotMatch(msg, /\{/, `${loc}: alreadyLinked must carry no placeholder`)
    }
  })

  it('is translated, not English copied, outside en and en-GB', () => {
    for (const loc of locales.filter((l) => l !== 'en' && l !== 'en-GB')) {
      const got = load(loc).settings.vcsIdentities
      for (const key of ['description', 'notHonouredYet', 'pin.help', 'errors.alreadyLinked']) {
        const pick = (o: Record<string, unknown>) =>
          key.split('.').reduce<unknown>((v, k) => (v as Record<string, unknown>)?.[k], o)
        assert.notEqual(pick(got), pick(en), `${loc}: ${key} is the English string`)
      }
    }
  })
})
