'use strict'

// The entrypoint `action.yml` names. Deliberately thin: everything worth testing is in
// exchange.js, which takes its environment by argument so the tests need no runner.
const { run } = require('./exchange')

run({
  // `with:` arrives as INPUT_<NAME>, upper-cased with spaces as underscores.
  inputs: {
    host: process.env.INPUT_HOST,
    audience: process.env.INPUT_AUDIENCE,
    token: process.env.INPUT_TOKEN,
    retries: process.env.INPUT_RETRIES
  },
  env: process.env,
  fetchImpl: fetch,
  stdout: (s) => process.stdout.write(s)
}).catch((err) => {
  // ::error:: rather than a bare throw, so the message lands on the job summary and the
  // annotation rather than only in the log. The stack is never useful here -- every
  // failure this can produce is a configuration or a refusal, not a crash.
  process.stdout.write(`::error::${String(err && err.message || err).replace(/\r?\n/g, '%0A')}\n`)
  process.exitCode = 1
})
