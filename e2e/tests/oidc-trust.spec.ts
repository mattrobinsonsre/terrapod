import { test, expect } from '@playwright/test';
import { expectNoHorizontalPageScroll } from '../helpers/responsive';

// The page is admin-only and its create form is gated on the chart declaring at least one
// OIDC issuer. The e2e stack declares none, which is the DEFAULT posture and is exactly
// the state an operator first meets — so these assert what that state looks like rather
// than skipping, because "no issuers" is the case most likely to be got wrong.
test.describe('Inbound OIDC federation', () => {
  test('the page loads and explains the default state', async ({ page }) => {
    await page.goto('/admin/oidc-trust');
    await expect(page.locator('h1:has-text("Inbound OIDC Federation")')).toBeVisible({ timeout: 15_000 });

    // With no issuer declared there is nothing to create a policy against, so the
    // action is disabled rather than offering a form that can only be refused.
    const newButton = page.getByRole('button', { name: 'New policy' });
    await expect(newButton).toBeVisible();
    await expect(newButton).toBeDisabled();

    // And the reason is on the page, naming the chart key, because this cannot be
    // fixed from here and an operator needs to know where it is fixed.
    await expect(page.getByText(/No OIDC issuers are declared/)).toBeVisible();
    await expect(page.getByText(/api\.config\.oidc_trust\.issuers/)).toBeVisible();
  });

  test('the empty state says declaring an issuer grants nothing by itself', async ({ page }) => {
    // The sentence that stops an operator declaring an issuer and expecting a pipeline
    // to work. It is the single most load-bearing piece of copy on the page.
    await page.goto('/admin/oidc-trust');
    await expect(page.getByText(/grants nothing by itself/)).toBeVisible({ timeout: 15_000 });
  });

  test('the declared-issuer list is presented as read-only', async ({ page }) => {
    // There is deliberately no control here that adds an issuer, because adding one is
    // adding a root of trust and belongs in the chart. A page that offered the action and
    // then failed would read as a bug rather than as a boundary.
    await page.goto('/admin/oidc-trust');
    await expect(page.locator('h1:has-text("Inbound OIDC Federation")')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: /issuer/i })).toHaveCount(0);
  });

  // NOTE on the MUTATION flows -- create, edit, enable/disable and delete. NONE of them
  // is reachable in this stack, and that is a property of the stack rather than an
  // oversight here: it declares no OIDC issuer, so the create action is disabled, no
  // policy row can exist, and therefore no row action can be clicked. Declaring one
  // would invert the three tests above, which assert the default posture an operator
  // first meets. The wiring those flows depend on is gated instead by
  // `web/tests/oidc-trust-row-actions.test.ts` -- that every row action reaches BOTH the
  // desktop table and the phone cards, which is the defect a desktop-only test cannot
  // see -- and the server side by `services/tests/api/test_oidc_trust_policies.py`.
  // Stated rather than left blank, because an absent test reads as an untested feature
  // and this one is untestable here for a reason worth knowing.

  // NOTE on the RBAC negative: every Playwright project in this suite carries the ADMIN
  // session, so a "non-admin is redirected" test here would run as admin and pass without
  // asserting anything — the weak-test shape. The boundary is enforced server-side
  // (`require_admin` on every mutation, `require_admin_or_audit` on every read) and is
  // covered by `services/tests/api/test_oidc_trust_policies.py::TestTheGates`, which
  // drives a plain user and an audit principal against the real routes.
});
