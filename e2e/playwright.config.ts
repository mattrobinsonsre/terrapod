import { defineConfig, devices } from '@playwright/test';
import path from 'path';

const BASE_URL = process.env.BASE_URL || 'http://localhost:3000';
const ADMIN_AUTH = path.join(__dirname, '.auth', 'admin.json');

export default defineConfig({
  testDir: './tests',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  // 3 workers per shard in CI. This said 2, reasoning about "the 2-vCPU
  // runner" -- a premise that expired when GitHub's standard hosted runners
  // became 4 vCPU / 16 GiB, so the suite was using half the cores it is given
  // on a job that sits on the critical-path TAIL (the shards finish at +9.4 to
  // +10.0 of a run that ends at +10.7, so shortening one shortens the run).
  //
  // 3 rather than 4 because each shard also boots its own compose stack --
  // postgres, redis, api, web -- in the same job, so the four cores are shared
  // between the stack and the browsers. Memory is not the constraint: 16 GiB
  // against a stack plus a few Chromium instances at a few hundred MB each.
  //
  // Raise to 4 only on measured shard durations, not on the arithmetic.
  workers: process.env.CI ? 3 : 2,
  // CI: each shard emits a `blob` report (auto-named per shard under
  // e2e/blob-report/); the `e2e-report` CI job merges them into one HTML
  // report. `github` gives inline annotations per shard. Local: HTML on failure.
  reporter: process.env.CI
    ? [['blob'], ['github']]
    : [['html', { open: 'on-failure' }]],

  globalSetup: './global-setup.ts',

  use: {
    baseURL: BASE_URL,
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
    actionTimeout: 10_000,
  },

  timeout: 30_000,
  expect: { timeout: 10_000 },

  projects: [
    {
      name: 'auth',
      testMatch: 'auth.spec.ts',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      // No storageState: these assert the BFF's proxy WIRING, and an
      // unauthenticated request proves routing just as well as an authorised
      // one — the CLI prefixes are reached before any session exists (#1381).
      name: 'bff-proxy',
      testMatch: 'bff-proxy.spec.ts',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      name: 'workspaces',
      testMatch: 'workspaces.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'variables',
      testMatch: 'variables.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'admin',
      testMatch: 'admin.spec.ts',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      name: 'navigation',
      testMatch: 'navigation.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'oidc-grants',
      testMatch: 'oidc-grants.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'registry',
      testMatch: 'registry.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'module-autodiscovery',
      testMatch: 'module-autodiscovery.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'rule-propagation',
      testMatch: 'rule-propagation.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'tokens',
      testMatch: 'tokens.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'audit-log',
      testMatch: 'audit-log.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'roles',
      testMatch: 'roles.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'users',
      testMatch: 'users.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'variable-sets',
      testMatch: 'variable-sets.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'execution-hooks',
      testMatch: 'execution-hooks.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'deleted-workspaces',
      testMatch: 'deleted-workspaces.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    // Two projects, not one. These were a single object literal with `name` and
    // `testMatch` each written twice, so the later pair silently won and
    // `pulumi-workspace.spec.ts` was never collected — a whole spec file that
    // could not fail. Duplicate keys in an object literal are legal JS, so
    // nothing complained (#1911).
    {
      name: 'pulumi-workspace',
      testMatch: 'pulumi-workspace.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'vault-diagnostics',
      testMatch: 'vault-diagnostics.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #1967/#1968: the data-gated Inventory tab. The first test asserts the
      // tab is ABSENT on a workspace that has declared nothing, which is the
      // only place that gate is checked.
      name: 'inventory',
      testMatch: 'inventory.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #2507/#2509/#2527: what the run document says a run IS, read by the run
      // list and the run page. Its own project because two of its tests assert
      // an ABSENCE -- a configure-only run must NOT carry the plan+apply badge
      // -- and a project that seeded other runs first would make either answer
      // look right.
      name: 'run-kind',
      testMatch: 'run-kind.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #1974: how a configure STARTS. Its own project because the first test
      // asserts the two trigger controls are ABSENT on a workspace with no
      // configure operation, which every other test here has to enable first.
      name: 'configure-trigger',
      testMatch: 'configure-trigger.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #1928: per-host results for a configure. Its own project because one
      // test asserts the Hosts tab is ABSENT when a run has no hosts, which is
      // the "terraform users pay nothing" property and the reason there is no
      // flag -- every other test here stubs hosts in first.
      name: 'host-results',
      testMatch: 'host-results.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'runs',
      testMatch: 'runs.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #2761: the run header and the Runs tab label a zero-change run.
      name: 'run-no-changes',
      testMatch: 'run-no-changes.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'log-follow',
      testMatch: 'log-follow.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #1547: the run log pane is full height from first paint while streaming.
      name: 'log-reserve',
      testMatch: 'log-reserve.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #1591: a finished log keeps being fetched until its end-of-log marker.
      name: 'log-tail',
      testMatch: 'log-tail.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'log-index',
      testMatch: 'log-index.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #2144: the per-host configure log view. Its own project for the same
      // reason host-results has one -- one test asserts the Configure tab is
      // ABSENT on a run with no configure, so it must not be stubbed in by a
      // neighbour. Note it also serves a log with no end-of-log marker, which
      // is what proves the switch works mid-run rather than waiting for the
      // run to finish the way the plan index deliberately does.
      name: 'configure-log',
      testMatch: 'configure-log.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // The LIVE half of the configure surfaces, which `configure-log` does not
      // cover: it serves a settled body and asserts rendering, where this drives
      // a mocked `log_updated` and asserts the page acts on it. Both defects it
      // guards shipped because no spec here mocked `/runs/events` for configure.
      name: 'configure-live',
      testMatch: 'configure-live.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'impact-graph',
      testMatch: 'impact-graph.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'cost-tab',
      testMatch: 'cost-tab.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #871: the workspace Cost tab (current managed-infra cost from state) +
      // the Overview→Configuration / Configurations→Versions tab renames
      // (query string carries the new keys).
      name: 'workspace-cost-tab',
      testMatch: 'workspace-cost-tab.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // #884: a >10MB upload must stream through the BFF proxy chain (the
      // streaming Route Handler, not the body-capping middleware). Drives raw
      // HTTP through BASE_URL, so no browser storageState is needed.
      name: 'large-upload',
      testMatch: 'large-upload.spec.ts',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      name: 'estate',
      testMatch: 'estate.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'state-graph',
      testMatch: 'state-graph.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // The precise-pointer half of the #719 confirm() guards (Desktop Chrome →
      // fine pointer). The coarse-pointer half is in the 'responsive' project.
      name: 'confirm-guards',
      testMatch: 'confirm-guards.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'ai-summary',
      testMatch: 'ai-summary.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // RBAC negatives set their own per-role storageState (user/audit) inside
      // the spec via test.use(), so no project-level storageState here.
      name: 'rbac-negatives',
      testMatch: 'rbac-negatives.spec.ts',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      // Capability RBAC enforcement drives the API directly with per-principal
      // tokens (admin for setup, a capability-scoped session for the gates), so
      // no project-level storageState is needed.
      name: 'capability-rbac',
      testMatch: 'capability-rbac.spec.ts',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      name: 'manual-lock',
      testMatch: 'manual-lock.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // Multi-pool workspace routing (#1085). Desktop project; the spec's
      // third test sets a phone viewport itself so the pool editor is covered
      // by the mobile guard too.
      name: 'multi-pool',
      testMatch: 'multi-pool.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // Catalog admin + browse run as admin; the in-spec RBAC-negative
      // describe overrides storageState to user.json via test.use().
      name: 'catalog',
      testMatch: 'catalog.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // The HA admin page (#1163). Runs as admin against mocked `/ha/*`
      // fixtures — the e2e stack is a healthy single node, so a follower, a
      // backfilling class and a sampled blob check are only reachable from a
      // fixture. The spec's last two describes override viewport/storageState
      // themselves for the mobile guard and the RBAC negative.
      name: 'ha',
      testMatch: 'ha.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'sse-live-update',
      testMatch: 'sse-live-update.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      name: 'slack',
      testMatch: 'slack.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // Declare, refusals and revoke run as admin; the own-rows describe
      // overrides storageState to user.json via test.use().
      name: 'vcs-identities',
      testMatch: 'vcs-identities.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // The mobile / responsive guard (#719): runs the responsive suite at a
      // phone viewport (Pixel 7, ~412px). The existing Desktop Chrome projects
      // are the desktop guard — together they enforce "one DRY UI, adapted by
      // width, desktop never sacrificed". Grows as #719 stages land.
      name: 'responsive',
      testMatch: 'responsive.spec.ts',
      use: { ...devices['Pixel 7'], storageState: ADMIN_AUTH },
    },
    {
      // Two-tier field hints (#2413 F15). Desktop Chrome on purpose: the
      // click-not-hover and keyboard halves are precise-pointer properties,
      // and the phone-width half lives in the `responsive` project where the
      // coarse pointer is.
      name: 'hint-tiers',
      testMatch: 'hint-tiers.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // i18n language switcher (#767): proves the nav globe dropdown flips
      // strings through the real BFF chain (German full catalog + Spanish
      // fallback + a joke locale), with no MISSING_MESSAGE leak.
      name: 'i18n',
      testMatch: 'i18n.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
    {
      // RTL guard (#829): switching to Arabic/Hebrew/Persian flips <html dir>
      // to "rtl", mirrors the chrome, isolates code islands LTR, and never
      // introduces horizontal page scroll — all through the real BFF chain.
      name: 'rtl',
      testMatch: 'rtl.spec.ts',
      use: { ...devices['Desktop Chrome'], storageState: ADMIN_AUTH },
    },
  ],
});
