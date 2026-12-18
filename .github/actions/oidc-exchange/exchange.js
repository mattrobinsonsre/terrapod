'use strict'

// The whole action, as a module with no dependencies, so `index.js` is a few lines of
// wiring and everything testable is testable without a runner.
//
// ZERO DEPENDENCIES IS THE DESIGN, not an omission. `@actions/core` is the conventional
// choice and would force an `ncc` bundle committed to `dist/` plus a gate keeping it in
// step with source -- a standing maintenance cost, and a supply chain, for a credential
// path in a repository that SHA-pins all of its own `uses:`. Everything we need from it
// is two documented workflow commands and `fetch`, which node24 has natively.

const { appendFileSync } = require('node:fs')

/** A 4xx is the caller's and is FINAL; a 5xx, a timeout or a socket error is transient. */
class Final extends Error {}

/**
 * Bounded retry, per this repository's hard requirement: every outbound call retries
 * transient failures with backoff, and NEVER retries a definitive 4xx.
 *
 * `sleep` is injected so the tests do not spend the backoff -- a test that really slept
 * would be slow enough that someone would eventually lower the attempts to speed it up,
 * which is how a retry requirement quietly becomes one attempt.
 */
async function withRetry (label, attempts, fn, { sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  let last
  for (let i = 1; i <= attempts; i++) {
    try {
      return await fn()
    } catch (err) {
      if (err instanceof Final) throw err
      last = err
      if (i < attempts) await sleep(250 * 2 ** (i - 1))
    }
  }
  throw new Error(`${label} failed after ${attempts} attempt(s): ${last && last.message}`)
}

/**
 * Mint the workflow's OIDC token.
 *
 * The URL and bearer come from the runner's own environment and exist only when the job
 * declares `permissions: id-token: write`. Their ABSENCE is the single most likely
 * mistake in using this action, so it is named rather than surfaced as a null later.
 */
async function mintWorkflowToken ({ audience, env, fetchImpl, attempts, sleep }) {
  const url = env.ACTIONS_ID_TOKEN_REQUEST_URL
  const bearer = env.ACTIONS_ID_TOKEN_REQUEST_TOKEN
  if (!url || !bearer) {
    throw new Final(
      'No OIDC token is available to this job. Add `permissions:\n' +
      '  id-token: write` to the job (or the workflow) -- without it the runner sets\n' +
      'neither ACTIONS_ID_TOKEN_REQUEST_URL nor ACTIONS_ID_TOKEN_REQUEST_TOKEN.'
    )
  }
  const target = `${url}&audience=${encodeURIComponent(audience)}`
  return withRetry('minting the workflow OIDC token', attempts, async () => {
    const res = await fetchImpl(target, { headers: { authorization: `bearer ${bearer}` } })
    if (res.status >= 400 && res.status < 500) {
      throw new Final(`the runner refused to mint an OIDC token (HTTP ${res.status})`)
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const body = await res.json()
    if (!body || typeof body.value !== 'string' || !body.value) {
      throw new Error('the runner returned no token value')
    }
    return body.value
  }, { sleep })
}

/**
 * Exchange it for a Terrapod API token.
 *
 * TERRAPOD'S REFUSAL IS DELIBERATELY OPAQUE -- one message whatever went wrong, so a
 * caller cannot probe the deployment's trust configuration. So this must NOT dress it up
 * as a diagnosis: it reports the refusal and points at where the answer actually is,
 * which is the operator's trust-policy list, not anything the pipeline can see.
 */
async function exchange ({ host, token, grant, fetchImpl, attempts, sleep }) {
  const base = String(host).replace(/\/+$/, '')
  const url = `${base}/api/v1/auth/oidc-exchange`
  return withRetry('exchanging the token', attempts, async () => {
    const res = await fetchImpl(url, {
      method: 'POST',
      headers: { 'content-type': 'application/vnd.api+json' },
      body: JSON.stringify({ data: { attributes: { token, grant } } })
    })
    if (res.status === 401) {
      throw new Final(
        'Terrapod refused the token. Its refusals are deliberately indistinguishable -- ' +
        'the same message whatever went wrong -- so this cannot say which. An operator ' +
        'can see the reason: check that the grant you named exists, is enabled, is for ' +
        'this issuer, and that its conditions match this pipeline\'s claims; that the ' +
        'issuer is still declared in the chart, and that the audience minted ' +
        'here equals the one declared for that issuer.'
      )
    }
    if (res.status >= 400 && res.status < 500) {
      let detail = ''
      try { detail = (await res.json()).detail || '' } catch { /* body need not be JSON */ }
      throw new Final(`Terrapod rejected the request (HTTP ${res.status})${detail ? `: ${detail}` : ''}`)
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const body = await res.json()
    const attrs = (body && body.data && body.data.attributes) || {}
    if (typeof attrs.token !== 'string' || !attrs.token) {
      throw new Error('the response carried no token')
    }
    return attrs
  }, { sleep })
}

/**
 * The two workflow commands we would otherwise take a dependency for.
 *
 * MASKING HAPPENS BEFORE THE OUTPUT IS WRITTEN, and that ordering is the point: a token
 * written to $GITHUB_OUTPUT first would already be in the log by the time it was masked.
 * `::add-mask::` is a line-oriented command, so a value containing a newline could not be
 * masked as one unit -- a JWT and a Terrapod token carry none, and this refuses rather
 * than masking half of one.
 */
function emit ({ attrs, env, stdout, appendFile = appendFileSync }) {
  const token = attrs.token
  if (/[\r\n]/.test(token)) {
    throw new Final('the token contains a newline and cannot be masked as one value')
  }
  stdout(`::add-mask::${token}\n`)

  const out = env.GITHUB_OUTPUT
  if (!out) throw new Final('GITHUB_OUTPUT is not set; this does not look like a runner')
  const rows = [
    ['token', token],
    ['expires-at', attrs['expires-at'] || ''],
    ['roles', JSON.stringify(attrs.roles || [])],
    // The server's own answer rather than an echo of the input: it is the grant actually
    // assumed, and it is authoritative if the two ever disagree.
    ['grant', attrs.grant || '']
  ]
  // The heredoc form, because a value is not ours to assume is single-line even when
  // this one is -- and a delimiter collision would silently truncate the output file.
  const delim = `ghadelim_${Math.random().toString(36).slice(2)}`
  for (const [k, v] of rows) {
    if (String(v).includes(delim)) throw new Final('output delimiter collision')
    appendFile(out, `${k}<<${delim}\n${v}\n${delim}\n`)
  }
}

/** Refuse a configuration that cannot mean one thing. */
function resolveInputs (inputs) {
  const host = (inputs.host || '').trim()
  const audience = (inputs.audience || '').trim()
  const token = (inputs.token || '').trim()
  const grant = (inputs.grant || '').trim()
  if (!host) throw new Final('`host` is required')
  // Required by the server since #2782: the caller names the grant it is assuming, as
  // AWS takes a `RoleArn` and Vault takes `role=`. Refused here rather than letting the
  // server answer `422 grant: required` -- a request-shape error is ours to catch, and
  // unlike the 401 it is NOT the deliberately indistinguishable refusal.
  if (!grant) throw new Final('`grant` is required: name the Terrapod OIDC grant this pipeline assumes')
  if (!/^https?:\/\//.test(host)) throw new Final('`host` must be an http(s) URL')
  if (audience && token) {
    throw new Final('`audience` and `token` are mutually exclusive: supply the audience to mint one, or the token to exchange one')
  }
  if (!audience && !token) {
    throw new Final('one of `audience` (mint a token) or `token` (exchange one you have) is required')
  }
  const attempts = Number.parseInt(inputs.retries || '3', 10)
  if (!Number.isFinite(attempts) || attempts < 1) throw new Final('`retries` must be a positive integer')
  return { host, audience, token, grant, attempts }
}

async function run ({ inputs, env, fetchImpl, stdout, appendFile, sleep }) {
  const { host, audience, token, grant, attempts } = resolveInputs(inputs)
  const oidc = token || await mintWorkflowToken({ audience, env, fetchImpl, attempts, sleep })
  const attrs = await exchange({ host, token: oidc, grant, fetchImpl, attempts, sleep })
  emit({ attrs, env, stdout, appendFile })
  return attrs
}

module.exports = { Final, withRetry, mintWorkflowToken, exchange, emit, resolveInputs, run }
