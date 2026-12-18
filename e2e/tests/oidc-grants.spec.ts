import { test, expect } from '@playwright/test';
import { createRole, deleteRole, getStoredToken, uniqueName } from '../helpers/api';

// This stack enables Terrapod's OWN issuer (`TERRAPOD_AUTH__OIDC_ISSUER__ENABLED` plus
// `TERRAPOD_OIDC_TRUST__SELF_TRUST` in docker-compose.e2e.yml), which is what makes this
// page's mutations reachable at all. `self` is the one issuer needing nothing in `oidc_trust.issuers` and
// no outbound reach — a token this deployment signed is verified in process against the
// key set it publishes — so it is the only trust root an e2e stack can hold without
// federating with something real.
//
// The NO-ISSUER state is still covered, by stubbing the issuers route rather than by
// configuring the stack for it. That state is what an operator meets on day one and is
// worth asserting; doing it with `page.route` means both states are covered through the
// real page, instead of the stack's configuration deciding which one we can see.
test.describe('Inbound OIDC federation', () => {
  const ISSUERS = '**/api/v1/oidc-grants/issuers';

  test('with no issuer declared the action is disabled and the page says where to fix it', async ({ page }) => {
    await page.route(ISSUERS, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: '{"data":[]}' }),
    );
    await page.goto('/admin/oidc-grants');
    await expect(page.locator('h1:has-text("Inbound OIDC Federation")')).toBeVisible({ timeout: 15_000 });

    // There is nothing to create a grant against, so the action is disabled rather than
    // offering a form that can only be refused.
    await expect(page.getByRole('button', { name: 'New grant' })).toBeDisabled();

    // And the reason is on the page, naming the chart key, because this cannot be fixed
    // from here and an operator needs to know where it is fixed.
    await expect(page.getByText(/No OIDC issuers are declared/)).toBeVisible();
    await expect(page.getByText(/api\.config\.oidc_trust\.issuers/)).toBeVisible();
  });

  test('the empty state says declaring an issuer grants nothing by itself', async ({ page }) => {
    // The sentence that stops an operator declaring an issuer and expecting a pipeline
    // to work. It is the single most load-bearing piece of copy on the page.
    await page.goto('/admin/oidc-grants');
    await expect(page.getByText(/grants nothing by itself/)).toBeVisible({ timeout: 15_000 });
  });

  test('the declared-issuer list is presented as read-only', async ({ page }) => {
    // There is deliberately no control here that adds an issuer, because adding one is
    // adding a root of trust and belongs in the chart. A page that offered the action and
    // then failed would read as a bug rather than as a boundary.
    await page.goto('/admin/oidc-grants');
    await expect(page.locator('h1:has-text("Inbound OIDC Federation")')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: /issuer/i })).toHaveCount(0);
  });

  test('self is offered as an issuer, and its real audience is shown', async ({ page }) => {
    await page.goto('/admin/oidc-grants');
    await expect(page.locator('h1:has-text("Inbound OIDC Federation")')).toBeVisible({ timeout: 15_000 });

    // Its identifier is the sentinel, carried as both issuer and audience -- so the
    // chip shows it once rather than printing the same value twice.
    const list = page.getByText('Declared issuers').locator('..');
    await expect(list.getByText('self', { exact: true })).toBeVisible();
    await expect(list.getByText('urn:terrapod:self')).toBeVisible();
  });

  test('a grant can be created, EDITED, and deleted', async ({ page }) => {
    const name = uniqueName('e2e-selfpol');
    // A role that EXISTS. `roles` is validated against the Role TABLE, and
    // `everyone` is a built-in rather than a row -- so pinning it is refused at the
    // write boundary, which presents as the row simply never appearing.
    const role = uniqueName('e2e-selfrole');
    const adminToken = getStoredToken();
    await createRole(adminToken, role, ['workspace:read']);
    page.on('dialog', (d) => d.accept());

    await page.goto('/admin/oidc-grants');
    await expect(page.locator('h1:has-text("Inbound OIDC Federation")')).toBeVisible({ timeout: 15_000 });

    // --- create ---------------------------------------------------------------
    await page.getByRole('button', { name: 'New grant' }).click();
    await page.getByLabel('Name').fill(name);
    // `self` requires a claim that tells runs apart — a grant matching only "a token
    // from this deployment" grants its roles to every run and is refused for that reason.
    await page.getByLabel('Conditions').fill('workspace_id=ws-e2e-one');
    // Roles is a PICKER, not a free-text list: tick the role rather than typing it.
    // Asserted as a checkbox rather than by label alone, so that if the control ever
    // goes back to a text field this fails on the CONTROL rather than on a timeout.
    await page.getByRole('checkbox', { name: role, exact: true }).check();
    // The lifetime fields are optional and in seconds; set the default so the read-back
    // below exercises the number input in both directions.
    await page.getByLabel('Default lifetime').fill('900');
    await page.getByRole('button', { name: 'Create' }).click();

    const row = page.locator('tr', { hasText: name });
    await expect(row).toBeVisible({ timeout: 15_000 });
    await expect(row.getByText('workspace_id=ws-e2e-one')).toBeVisible();

    // --- edit: the thing that previously needed a delete and a recreate --------
    await row.getByRole('button', { name: 'Edit' }).click();

    // The name is shown but NOT editable: PATCH does not read it, so an editable field
    // would silently discard whatever was typed.
    const nameField = page.getByLabel('Name');
    await expect(nameField).toHaveValue(name);
    await expect(nameField).toBeDisabled();

    // The conditions read back in the same notation they were written in.
    await expect(page.getByLabel('Conditions')).toHaveValue('workspace_id=ws-e2e-one');

    // The picker reads back TICKED, and the lifetime reads back as the number that was
    // written. Both are the edit path's own code -- a grant loaded for editing has to
    // repopulate them from the response -- and neither is covered anywhere else.
    await expect(page.getByRole('checkbox', { name: role, exact: true })).toBeChecked();
    await expect(page.getByLabel('Default lifetime')).toHaveValue('900');
    // Left blank on create, so it must read back EMPTY rather than as the inherited
    // value -- the server does not resolve a default into the stored column, and a form
    // that showed one would write it on the next save.
    await expect(page.getByLabel('Maximum lifetime')).toHaveValue('');
    await page.getByLabel('Conditions').fill('workspace_id=ws-e2e-two\nagent_pool_id=ap-e2e');
    await page.getByRole('button', { name: 'Save changes' }).click();

    // The row carries the new conditions, and the grant is the SAME row — which is the
    // whole point of editing rather than recreating.
    await expect(row.getByText('workspace_id=ws-e2e-two')).toBeVisible({ timeout: 15_000 });
    await expect(row.getByText('agent_pool_id=ap-e2e')).toBeVisible();
    await expect(page.locator('tr', { hasText: name })).toHaveCount(1);

    // --- teardown: this spec owns the row it made -----------------------------
    await row.getByRole('button', { name: 'Delete' }).click();
    await expect(page.locator('tr', { hasText: name })).toHaveCount(0, { timeout: 15_000 });
    await deleteRole(adminToken, role);
  });

  // NOTE on the RBAC negative: every Playwright project in this suite carries the ADMIN
  // session, so a "non-admin is redirected" test here would run as admin and pass without
  // asserting anything — the weak-test shape. The boundary is enforced server-side
  // (`require_admin` on every mutation, `require_admin_or_audit` on every read) and is
  // covered by `services/tests/api/test_oidc_grants.py::TestTheGates`, which
  // drives a plain user and an audit principal against the real routes.
});
