import path from 'path';
import { test, expect, type Page, type Route, type Request } from '@playwright/test';
import { getStoredToken, uniqueName, API_URL } from '../helpers/api';
import { expectNoHorizontalPageScroll } from '../helpers/responsive';

// Declaring needs a real VCS host, which this stack lacks, so host answers are fixtures;
// a malformed login and an unreachable host go through the real BFF and API.

const LINKS = '/api/v1/vcs-identity-links';
const USER_AUTH = path.join(__dirname, '..', '.auth', 'user.json');
const OCTOCAT = {
  type: 'vcs-accounts',
  id: '583231',
  attributes: {
    provider: 'github',
    host: 'github.com',
    'vcs-user-id': '583231',
    'vcs-login': 'octocat',
    name: 'The Octocat',
    'avatar-url': '',
  },
};

type Link = { id: string; type: string; attributes: Record<string, unknown> };

function link(id: string, login: string, roles: string[], vcsUserId = '583231'): Link {
  return {
    id,
    type: 'vcs-identity-links',
    attributes: {
      provider: 'github',
      host: 'github.com',
      'vcs-user-id': vcsUserId,
      'vcs-login': login,
      'pinned-roles': roles,
      'linked-via': 'declared',
      'linked-at': '2026-11-30T12:00:00Z',
    },
  };
}

const page1 = (data: unknown[]) => ({
  data,
  meta: { pagination: { 'current-page': 1, 'page-size': 100, 'total-count': data.length, 'total-pages': 1 } },
});

/** Serve the link API from memory; `preview`, `declare` and `hosts` override those answers. */
async function mockApi(
  page: Page,
  opts: {
    links?: Link[];
    preview?: (route: Route) => Promise<void>;
    declare?: (route: Route) => Promise<void>;
    hosts?: (route: Route) => Promise<void>;
  } = {},
) {
  const state = { links: [...(opts.links ?? [])], posted: [] as unknown[], deleted: [] as string[] };
  await page.route((url) => url.pathname === `${LINKS}/hosts`, (route) =>
    opts.hosts ? opts.hosts(route) : route.fulfill({
      json: page1([{ type: 'vcs-identity-hosts', id: 'github:github.com', attributes: { provider: 'github', host: 'github.com' } }]),
    }),
  );
  await page.route((url) => url.pathname === `${LINKS}/preview`, (route) =>
    opts.preview ? opts.preview(route) : route.fulfill({ json: { data: OCTOCAT } }),
  );
  await page.route((url) => url.pathname === LINKS, async (route) => {
    if (route.request().method() === 'POST') {
      if (opts.declare) return opts.declare(route);
      const body = route.request().postDataJSON();
      state.posted.push(body);
      const created = link(`vcsid-${state.links.length + 1}`, 'octocat', body.data.attributes['pinned-roles']);
      state.links.push(created);
      return route.fulfill({ status: 201, json: { data: created } });
    }
    return route.fulfill({ json: page1(state.links) });
  });
  await page.route((url) => url.pathname.startsWith(`${LINKS}/vcsid-`), (route) => {
    const id = new URL(route.request().url()).pathname.split('/').pop()!;
    state.deleted.push(id);
    state.links = state.links.filter((l) => l.id !== id);
    return route.fulfill({ status: 204, body: '' });
  });
  return state;
}

async function lookUp(page: Page, login: string) {
  await page.getByLabel('Login', { exact: true }).fill(login);
  await page.getByRole('button', { name: 'Look up account' }).click();
}

test.describe('VCS identity links: declare and revoke', () => {
  test('previews the account, pins nothing by default, declares, then revokes behind a confirm', async ({ page }) => {
    const state = await mockApi(page);
    await page.goto('/settings/vcs-identities');

    await expect(page.getByRole('heading', { name: 'VCS identities' })).toBeVisible();
    await expect(page.getByTestId('vcs-link-not-honoured')).toContainText('push access');
    await expect(page.getByText('You have not linked any VCS account.')).toBeVisible();

    await lookUp(page, 'octocat');
    const card = page.getByTestId('vcs-account-preview');
    await expect(card).toContainText('The Octocat');
    await expect(card).toContainText('@octocat');
    await expect(card).toContainText('\u2068GitHub\u2069 id \u2068583231\u2069');

    // The narrowest pin is the default: nothing ticked, so nothing to submit.
    const boxes = page.getByRole('checkbox');
    expect(await boxes.count()).toBeGreaterThan(0);
    for (const box of await boxes.all()) await expect(box).not.toBeChecked();
    const declare = page.getByRole('button', { name: 'Link this account' });
    await expect(declare).toBeDisabled();

    const admin = page.getByRole('checkbox', { name: 'admin' });
    await admin.check();
    await expect(page.getByText(/Pinning admin delegates all of your authority/)).toBeVisible();
    await declare.click();

    // Identifiers are wrapped in Unicode isolates (U+2068..U+2069) for right-to-left locales.
    await expect(page.getByRole('status')).toHaveText(/^Linked \u2068@octocat\u2069 on \u2068github\.com\u2069\.$/);
    expect(state.posted).toEqual([
      {
        data: {
          type: 'vcs-identity-links',
          attributes: { provider: 'github', host: 'github.com', 'vcs-login': 'octocat', 'pinned-roles': ['admin'] },
        },
      },
    ]);
    const revoke = page.getByRole('button', { name: 'Revoke the link for @octocat on github.com' });
    await expect(revoke).toBeVisible();

    // Dismissed: nothing is sent and the link stays.
    page.once('dialog', (d) => d.dismiss());
    await revoke.click();
    await expect(revoke).toBeVisible();
    expect(state.deleted).toEqual([]);

    let message = '';
    page.once('dialog', (d) => {
      message = d.message();
      void d.accept();
    });
    await revoke.click();
    await expect(page.getByText('You have not linked any VCS account.')).toBeVisible();
    expect(message.replace(/[\u2068\u2069]/g, '')).toContain('@octocat on github.com');
    expect(state.deleted).toEqual(['vcsid-1']);
  });
});

test.describe('VCS identity links: refusals', () => {
  const cases: Array<[string, number, string, RegExp]> = [
    ['already linked, holder never named', 409, 'held by victim@example.com', /already linked to a Terrapod identity, and Terrapod does not say whose/],
    ['not found', 422, 'No account with that login exists on that host', /No account with that login exists on that host/],
    ['bot or organization', 422, 'Only an account the VCS host confirms is a person can be linked, not a bot or an organization', /is a bot or an organization/],
    ['provider unreachable', 502, 'The VCS host could not be asked about that login; try again later', /could not be reached to look up that login/],
    ['Terrapod itself unreachable (a bare gateway 502)', 502, 'Bad Gateway', /Terrapod could not be reached/],
    ['scoped token', 403, 'VCS identity links can only be managed from a session or an interactive token', /signed-in session or an interactive token/],
  ];
  for (const [name, status, detail, shown] of cases) {
    test(`says plainly when preview is refused: ${name}`, async ({ page }) => {
      await mockApi(page, {
        preview: (route) => route.fulfill({ status, json: { detail, errors: [{ status: String(status), detail }] } }),
      });
      await page.goto('/settings/vcs-identities');
      await lookUp(page, 'octocat');
      await expect(page.getByText(shown)).toBeVisible();
      await expect(page.getByText('victim@example.com')).toHaveCount(0);
      await expect(page.getByTestId('vcs-account-preview')).toHaveCount(0);
    });
  }

  test('a malformed login and an unreachable host, through the real API', async ({ page }) => {
    // The API retries a transport failure with backoff before answering 502 (~35s here).
    test.setTimeout(120_000);
    const token = getStoredToken();
    const host = `${uniqueName('e2e-vcsid')}.invalid`;
    const created = await fetch(`${API_URL}/api/terrapod/v1/vcs-connections`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/vnd.api+json' },
      body: JSON.stringify({
        data: {
          type: 'vcs-connections',
          attributes: {
            name: uniqueName('e2e-vcsid'),
            provider: 'gitlab',
            'server-url': `https://${host}`,
            token: 'glpat-e2e-not-a-real-token' /* gitleaks:allow — fixture, not a credential */,
          },
        },
      }),
    });
    expect(created.ok).toBeTruthy();
    const connId = (await created.json()).data.id;
    try {
      await page.goto('/settings/vcs-identities');
      await page.getByLabel('Host').selectOption({ label: `${host} (GitLab)` });

      await lookUp(page, 'bad..login');
      await expect(page.getByText(/That is not a valid login/)).toBeVisible();

      await lookUp(page, 'someone');
      await expect(page.getByText(/could not be reached to look up that login/)).toBeVisible({ timeout: 90_000 });
      await expect(page.getByTestId('vcs-account-preview')).toHaveCount(0);
    } finally {
      await fetch(`${API_URL}/api/terrapod/v1/vcs-connections/${connId}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      });
    }
  });
});

test.describe('VCS identity links: the list request', () => {
  test.use({ storageState: USER_AUTH });

  // Not a cross-user negative (no VCS host to make a link): it shows only that the list request
  // has no owner filter. Row scoping is the API test's (test_vcs_identity_links.py).
  test('asks for the caller list with no owner or filter, and renders what it gets', async ({ page }) => {
    const requests: Request[] = [];
    page.on('request', (r) => {
      if (new URL(r.url()).pathname === LINKS) requests.push(r);
    });
    await page.goto('/settings/vcs-identities');
    await expect(page.getByText('You have not linked any VCS account.')).toBeVisible();
    expect(requests.length).toBeGreaterThan(0);
    for (const r of requests) {
      const params = [...new URL(r.url()).searchParams.keys()].filter((k) => !k.startsWith('page['));
      expect(params, 'the list carries no owner or filter of its own').toEqual([]);
    }
  });
});

test.describe('VCS identity links: responsive guard', () => {
  for (const width of [390, 768, 1440]) {
    test(`no horizontal scroll and real tap targets at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await mockApi(page, {
        links: [
          link('vcsid-a', 'a-really-long-login-name-that-goes-on-and-on-1234567890', ['everyone', 'platform-engineering-readers', 'admin']),
          link('vcsid-b', 'octocat', ['dev']),
        ],
      });
      await page.goto('/settings/vcs-identities');
      await lookUp(page, 'octocat');
      await expect(page.getByTestId('vcs-account-preview')).toBeVisible();
      await expectNoHorizontalPageScroll(page);

      const revoke = page.getByRole('button', { name: /Revoke the link for @octocat/ }).filter({ visible: true });
      await expect(revoke).toHaveCount(1);
      if (width < 640) {
        const box = await revoke.boundingBox();
        expect(box!.height).toBeGreaterThanOrEqual(44);
        const size = await page.getByLabel('Login', { exact: true }).evaluate((el) => getComputedStyle(el).fontSize);
        expect(parseFloat(size)).toBeGreaterThanOrEqual(16);
      }
    });
  }
});

test.describe('VCS identity links: after declaring', () => {
  test('warns and offers revoke when the login resolved to another account by the time it was linked', async ({ page }) => {
    const state = await mockApi(page, {
      declare: (route) =>
        route.fulfill({ status: 201, json: { data: link('vcsid-9', 'octocat', ['admin'], '999') } }),
    });
    await page.goto('/settings/vcs-identities');
    await lookUp(page, 'octocat');
    await page.getByRole('checkbox', { name: 'admin' }).check();
    await page.getByRole('button', { name: 'Link this account' }).click();
    const warning = page.getByTestId('vcs-link-mismatch');
    await expect(warning).toContainText('different account than the one you checked');
    await expect(warning).toContainText('999');
    await expect(page.getByRole('status')).toHaveCount(0);
    page.once('dialog', (d) => void d.accept());
    await warning.getByRole('button', { name: /Revoke the link for @octocat/ }).click();
    await expect(warning).toHaveCount(0);
    expect(state.deleted).toEqual(['vcsid-9']);
  });

  test('says the change was not recorded on the router 500, and both buttons wait while linking', async ({ page }) => {
    let release: () => void = () => {};
    const held = new Promise<void>((r) => (release = r));
    await mockApi(page, {
      declare: async (route) => {
        await held;
        const detail = 'The link could not be recorded; nothing was changed';
        await route.fulfill({ status: 500, json: { detail, errors: [{ status: '500', detail }] } });
      },
    });
    await page.goto('/settings/vcs-identities');
    await lookUp(page, 'octocat');
    await page.getByRole('checkbox', { name: 'admin' }).check();
    await page.getByRole('button', { name: 'Link this account' }).click();
    await expect(page.getByRole('button', { name: 'Choose another account' })).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Linking…' })).toBeDisabled();
    release();
    await expect(page.getByText('Terrapod could not record that change, so nothing was changed.')).toBeVisible();
  });
});

test.describe('VCS identity links: loading the hosts', () => {
  test('a failed hosts load shows only the error, not "no connection configured"', async ({ page }) => {
    await mockApi(page, { hosts: (route) => route.fulfill({ status: 400, json: { detail: 'nope' } }) });
    await page.goto('/settings/vcs-identities');
    await expect(page.getByText('Could not load the hosts you can link an account on.')).toBeVisible();
    await expect(page.getByText(/No VCS connection is configured/)).toHaveCount(0);
  });
});

test.describe('VCS identity links: avatars', () => {
  const AVATAR = 'https://avatars.example.test/u/583231';
  // A 1x1 transparent PNG.
  const PNG = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=',
    'base64',
  );
  const CORS = { 'access-control-allow-origin': '*' };

  async function previewWith(page: Page, serve: (route: Route) => Promise<void>) {
    await mockApi(page, {
      preview: (route) =>
        route.fulfill({ json: { data: { ...OCTOCAT, attributes: { ...OCTOCAT.attributes, 'avatar-url': AVATAR } } } }),
    });
    await page.route(AVATAR, serve);
    await page.goto('/settings/vcs-identities');
    const settled = Promise.race([
      page.waitForEvent('requestfinished', (r) => r.url() === AVATAR),
      page.waitForEvent('requestfailed', (r) => r.url() === AVATAR),
    ]);
    await lookUp(page, 'octocat');
    await expect(page.getByTestId('vcs-account-preview')).toBeVisible();
    await settled;
    // Let the page finish with the answer it got before asserting what it rendered.
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
  }

  test('a png avatar renders from a blob URL', async ({ page }) => {
    await previewWith(page, (route) =>
      route.fulfill({ status: 200, body: PNG, headers: { ...CORS, 'content-type': 'image/png' } }),
    );
    const img = page.getByTestId('vcs-account-preview').getByRole('img', { name: 'Avatar of @octocat' });
    await expect(img).toHaveAttribute('src', /^blob:/);
  });

  const refused: Array<[string, (route: Route) => Promise<void>]> = [
    ['an svg', (route) => route.fulfill({
      status: 200,
      body: '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
      headers: { ...CORS, 'content-type': 'image/svg+xml' },
    })],
    ['an image over 1 MB', (route) => route.fulfill({
      status: 200, body: Buffer.alloc(1_200_000), headers: { ...CORS, 'content-type': 'image/png' },
    })],
    // Non-binding here (the unroutable target falls back anyway); the unit test pins redirect: 'error'.
    ['a redirect', (route) => route.fulfill({
      status: 302, headers: { ...CORS, location: 'https://elsewhere.example.test/a.png' },
    })],
  ];
  for (const [name, serve] of refused) {
    test(`${name} falls back to the initial letter`, async ({ page }) => {
      await previewWith(page, serve);
      const card = page.getByTestId('vcs-account-preview');
      await expect(card.getByTestId('vcs-avatar-initial')).toHaveText('o');
      await expect(card.locator('img')).toHaveCount(0);
    });
  }
});
