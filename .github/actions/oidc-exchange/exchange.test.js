'use strict'

// Driven as a module with its environment injected, so every one of these runs without a
// runner, a network, or a real clock. `sleep` is injected for the reason the module says:
// a test that really waited out the backoff would be slow enough that someone would
// eventually lower the attempts to speed it up.

const test = require('node:test')
const assert = require('node:assert')
const { Final, withRetry, mintWorkflowToken, exchange, emit, resolveInputs, run } =
  require('./exchange')

const NOSLEEP = () => Promise.resolve()
const JWT = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJyZXBvOm8vcjpyZWY6cmVmcy9oZWFkcy9tYWluIn0.sig'
// Structurally a Terrapod token so the fixture reads like the real thing, but with no
// entropy in the secret half -- a random-looking one is flagged by the secret scan,
// correctly: a token-shaped high-entropy literal in a repository is worth a question
// whoever wrote it, and the answer must not be an allowlist entry for a fixture.
const APITOK = 'at-example.tpod.EXAMPLE-NOT-A-REAL-TOKEN'

const res = (status, body) => ({
  status, ok: status >= 200 && status < 300, json: async () => body
})

test('resolveInputs refuses every configuration that cannot mean one thing', async (t) => {
  const bad = [
    [{}, 'host'],
    [{ host: 'terrapod.example.com', audience: 'a', grant: 'g' }, 'http(s) URL'],
    [{ host: 'https://h', audience: 'a', token: 't', grant: 'g' }, 'mutually exclusive'],
    [{ host: 'https://h', grant: 'g' }, 'one of'],
    // Required since #2782: the caller names the grant it assumes.
    [{ host: 'https://h', audience: 'a' }, '`grant` is required'],
    [{ host: 'https://h', audience: 'a', grant: 'g', retries: '0' }, 'positive integer'],
    [{ host: 'https://h', audience: 'a', grant: 'g', retries: 'three' }, 'positive integer']
  ]
  for (const [inputs, needle] of bad) {
    assert.throws(() => resolveInputs(inputs), (e) => e instanceof Final && e.message.includes(needle),
      `expected a Final naming ${needle} for ${JSON.stringify(inputs)}`)
  }
  // And the two that are legitimate.
  assert.equal(resolveInputs({ host: 'https://h/', audience: 'a', grant: 'g' }).host, 'https://h/')
  assert.equal(resolveInputs({ host: 'https://h', token: JWT, grant: 'g' }).token, JWT)
})

test('BOUNDED RETRY: a transient failure is retried, a 4xx never is', async (t) => {
  await t.test('a 5xx is retried up to the bound and then reported', async () => {
    let calls = 0
    const fetchImpl = async () => { calls++; return res(503, {}) }
    await assert.rejects(
      exchange({ host: 'https://h', token: JWT, grant: 'g', fetchImpl, attempts: 3, sleep: NOSLEEP }),
      /failed after 3 attempt\(s\)/
    )
    assert.equal(calls, 3, 'every attempt in the bound should be spent on a 5xx')
  })

  await t.test('the request body carries BOTH the token and the grant', async () => {
    // The gate this file did not have. Nothing captured the outbound body, so when the
    // server made `grant` required (#2782) the action went on posting `{token}` alone
    // and every exchange got `422 grant: required` -- with all 17 tests green, because
    // the only `grant` in this file was in a RESPONSE fixture. CI runs these tests and
    // nothing calls the action, so there was no other signal.
    let body = null
    const fetchImpl = async (_url, opts) => {
      body = JSON.parse(opts.body)
      return res(200, { data: { attributes: { token: APITOK } } })
    }
    await exchange({ host: 'https://h', token: JWT, grant: 'gh-publish', fetchImpl, attempts: 1, sleep: NOSLEEP })
    assert.equal(body.data.attributes.token, JWT, 'the OIDC token must reach the server')
    assert.equal(body.data.attributes.grant, 'gh-publish', 'the grant being assumed must reach the server')
  })

  await t.test('a 5xx that then succeeds returns the token', async () => {
    let calls = 0
    const fetchImpl = async () => {
      calls++
      return calls < 3 ? res(500, {}) : res(200, { data: { attributes: { token: APITOK } } })
    }
    const attrs = await exchange({ host: 'https://h', token: JWT, grant: 'g', fetchImpl, attempts: 3, sleep: NOSLEEP })
    assert.equal(attrs.token, APITOK)
    assert.equal(calls, 3)
  })

  await t.test('a 401 is FINAL -- one call, never retried', async () => {
    let calls = 0
    const fetchImpl = async () => { calls++; return res(401, { detail: 'nope' }) }
    await assert.rejects(
      exchange({ host: 'https://h', token: JWT, grant: 'g', fetchImpl, attempts: 5, sleep: NOSLEEP }),
      (e) => e instanceof Final
    )
    assert.equal(calls, 1, 'a definitive refusal must not be retried')
  })

  await t.test('a 422 is FINAL too, and carries the server detail', async () => {
    let calls = 0
    const fetchImpl = async () => { calls++; return res(422, { detail: 'token: required' }) }
    await assert.rejects(
      exchange({ host: 'https://h', token: JWT, grant: 'g', fetchImpl, attempts: 5, sleep: NOSLEEP }),
      (e) => e instanceof Final && e.message.includes('token: required')
    )
    assert.equal(calls, 1)
  })

  await t.test('a thrown socket error is transient', async () => {
    let calls = 0
    const fetchImpl = async () => { calls++; throw new Error('ECONNRESET') }
    await assert.rejects(
      exchange({ host: 'https://h', token: JWT, grant: 'g', fetchImpl, attempts: 2, sleep: NOSLEEP }),
      /failed after 2 attempt\(s\)/
    )
    assert.equal(calls, 2)
  })

  await t.test('backoff grows and is bounded', async () => {
    const waits = []
    await withRetry('x', 4, async () => { throw new Error('t') }, { sleep: (ms) => { waits.push(ms); return Promise.resolve() } })
      .catch(() => {})
    assert.deepEqual(waits, [250, 500, 1000], 'one sleep fewer than attempts, doubling')
  })
})

test('the refusal does NOT pretend to diagnose what Terrapod would not say', async () => {
  const fetchImpl = async () => res(401, {})
  await assert.rejects(
    exchange({ host: 'https://h', token: JWT, grant: 'g', fetchImpl, attempts: 1, sleep: NOSLEEP }),
    (e) => {
      assert.match(e.message, /deliberately indistinguishable/)
      // It must point at the three things an OPERATOR can check, and claim none of them.
      for (const n of ['the grant you named', 'issuer', 'audience']) assert.ok(e.message.includes(n), n)
      return true
    }
  )
})

test('minting names the missing permission rather than failing on a null later', async () => {
  for (const env of [{}, { ACTIONS_ID_TOKEN_REQUEST_URL: 'u' }, { ACTIONS_ID_TOKEN_REQUEST_TOKEN: 't' }]) {
    await assert.rejects(
      mintWorkflowToken({ audience: 'a', env, fetchImpl: async () => res(200, {}), attempts: 1, sleep: NOSLEEP }),
      (e) => e instanceof Final && e.message.includes('id-token: write')
    )
  }
})

test('minting percent-encodes the audience into the request URL', async () => {
  let seen
  const fetchImpl = async (u) => { seen = u; return res(200, { value: JWT }) }
  const got = await mintWorkflowToken({
    audience: 'https://tp.example.com/self?x=1&y=2',
    env: { ACTIONS_ID_TOKEN_REQUEST_URL: 'https://r/t?api-version=1', ACTIONS_ID_TOKEN_REQUEST_TOKEN: 'bt' },
    fetchImpl, attempts: 1, sleep: NOSLEEP
  })
  assert.equal(got, JWT)
  assert.ok(seen.includes('audience=https%3A%2F%2Ftp.example.com%2Fself%3Fx%3D1%26y%3D2'),
    `audience must be encoded, got ${seen}`)
  assert.ok(!seen.includes('&y=2'), 'an unencoded & would inject a query parameter')
})

test('MASKING HAPPENS BEFORE THE OUTPUT IS WRITTEN', async () => {
  // The ordering is the whole point: a token written to $GITHUB_OUTPUT first is already
  // in the log by the time it is masked. Asserted as an ORDER, not as both being present.
  const order = []
  emit({
    attrs: { token: APITOK, 'expires-at': '2026-01-01T00:00:00Z', roles: ['publisher'], grant: 'gh-publish' },
    env: { GITHUB_OUTPUT: '/dev/null' },
    stdout: (s) => order.push(['mask', s]),
    appendFile: (_f, s) => order.push(['output', s])
  })
  assert.equal(order[0][0], 'mask', 'the mask command must come first')
  assert.equal(order[0][1], `::add-mask::${APITOK}\n`)
  assert.ok(order.slice(1).every((r) => r[0] === 'output'))
})

test('emit writes every output, heredoc-delimited', async () => {
  const written = []
  emit({
    attrs: { token: APITOK, 'expires-at': '2026-01-01T00:00:00Z', roles: ['a', 'b'], grant: 'gh-publish' },
    env: { GITHUB_OUTPUT: '/dev/null' },
    stdout: () => {},
    appendFile: (_f, s) => written.push(s)
  })
  const all = written.join('')
  for (const k of ['token', 'expires-at', 'roles', 'grant']) {
    assert.match(all, new RegExp(`^${k}<<ghadelim_`, 'm'), `${k} missing`)
  }
  assert.ok(all.includes(JSON.stringify(['a', 'b'])), 'roles should be JSON')
})

test('emit refuses a token it could not mask as one value', async () => {
  assert.throws(
    () => emit({ attrs: { token: 'a\nb' }, env: { GITHUB_OUTPUT: '/dev/null' }, stdout: () => {}, appendFile: () => {} }),
    (e) => e instanceof Final && /newline/.test(e.message)
  )
})

test('emit refuses when GITHUB_OUTPUT is absent -- but masks first', async () => {
  const order = []
  assert.throws(
    () => emit({ attrs: { token: APITOK }, env: {}, stdout: (s) => order.push(s), appendFile: () => {} }),
    (e) => e instanceof Final && /GITHUB_OUTPUT/.test(e.message)
  )
  assert.equal(order.length, 1, 'the mask is still emitted before we discover the output file is missing')
})

test('end to end: mint, exchange, mask, output', async () => {
  const calls = []
  const fetchImpl = async (u, o) => {
    calls.push(u)
    if (u.startsWith('https://r/')) return res(200, { value: JWT })
    assert.equal(JSON.parse(o.body).data.attributes.token, JWT, 'the minted token is what is exchanged')
    assert.equal(o.headers['content-type'], 'application/vnd.api+json')
    return res(200, { data: { attributes: { token: APITOK, 'expires-at': 'Z', roles: ['r'], grant: 'gh-publish' } } })
  }
  const masked = []
  const outs = []
  await run({
    inputs: { host: 'https://tp.example.com/', audience: 'aud', grant: 'gh-publish' },
    env: { ACTIONS_ID_TOKEN_REQUEST_URL: 'https://r/t?v=1', ACTIONS_ID_TOKEN_REQUEST_TOKEN: 'bt', GITHUB_OUTPUT: '/dev/null' },
    fetchImpl, stdout: (s) => masked.push(s), appendFile: (_f, s) => outs.push(s), sleep: NOSLEEP
  })
  assert.equal(calls.length, 2)
  // The trailing slash on `host` must not double up in the path.
  assert.equal(calls[1], 'https://tp.example.com/api/v1/auth/oidc-exchange')
  assert.ok(masked[0].includes(APITOK))
  assert.ok(outs.join('').includes(APITOK))
})

test('a supplied token skips minting entirely', async () => {
  const calls = []
  const fetchImpl = async (u) => {
    calls.push(u)
    return res(200, { data: { attributes: { token: APITOK } } })
  }
  await run({
    inputs: { host: 'https://tp.example.com', token: JWT, grant: 'gh-publish' },
    env: { GITHUB_OUTPUT: '/dev/null' },   // no id-token permission, and none needed
    fetchImpl, stdout: () => {}, appendFile: () => {}, sleep: NOSLEEP
  })
  assert.equal(calls.length, 1, 'only the exchange')
})
