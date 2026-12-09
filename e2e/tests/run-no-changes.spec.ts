// A zero-change run reads "No changes", not "Applied", on the run header and the Runs tab (#2761).
import { test, expect } from '@playwright/test';
import { getStoredToken, createWorkspace, seedRun, uniqueName } from '../helpers/api';
import { stubAppliedRun } from '../helpers/run-outcome';

type Page = import('@playwright/test').Page;

// The Runs tab renders the chip as a button when a phase started, else a span.
const chip = (page: Page, word: string) =>
  page.locator(':is(span,button).rounded-full:visible', { hasText: new RegExp(`^${word}$`) }).first();

test.describe('Run with no changes', () => {
  test('the Runs tab row reads "No changes" in a neutral chip that links to the phase', async ({ page }) => {
    const token = getStoredToken();
    const wsId = await createWorkspace(token, uniqueName('e2e-nochg-list'));
    const runId = await seedRun(token, wsId, false);
    await stubAppliedRun(page, runId, false);

    await page.goto(`/workspaces/${wsId}?tab=runs`);

    const none = page.locator('button.rounded-full:visible', { hasText: /^No changes$/ });
    await expect(none).toBeVisible({ timeout: 15_000 });
    await expect(none).not.toHaveClass(/green/);
    await expect(none).toHaveAttribute('aria-label', /^No changes — /);
    await expect(chip(page, 'Applied')).toHaveCount(0);
  });

  test('a Runs tab row with no phase started reads "No changes" in a plain chip', async ({ page }) => {
    const token = getStoredToken();
    const wsId = await createWorkspace(token, uniqueName('e2e-nochg-span'));
    const runId = await seedRun(token, wsId, false);
    await stubAppliedRun(page, runId, false, false);

    await page.goto(`/workspaces/${wsId}?tab=runs`);

    const none = page.locator('span.rounded-full:visible', { hasText: /^No changes$/ });
    await expect(none).toBeVisible({ timeout: 15_000 });
    await expect(none).not.toHaveClass(/green/);
    await expect(chip(page, 'Applied')).toHaveCount(0);
  });

  test('the run page header chip reads "No changes" in a neutral chip', async ({ page }) => {
    const token = getStoredToken();
    const wsId = await createWorkspace(token, uniqueName('e2e-nochg-run'));
    const runId = await seedRun(token, wsId, false);
    await stubAppliedRun(page, runId, false);

    await page.goto(`/workspaces/${wsId}/runs/${runId}?view=overview`);

    const none = chip(page, 'No changes');
    await expect(none).toBeVisible({ timeout: 15_000 });
    await expect(none).not.toHaveClass(/green/);
    await expect(chip(page, 'Applied')).toHaveCount(0);
  });

  for (const [label, hasChanges] of [
    ['has changes', true],
    ['has unknown changes', null],
  ] as const) {
    test(`an applied run that ${label} still reads "Applied" in green, on both surfaces`, async ({
      page,
    }) => {
      const token = getStoredToken();
      const wsId = await createWorkspace(token, uniqueName('e2e-nochg-ctl'));
      const runId = await seedRun(token, wsId, false);
      await stubAppliedRun(page, runId, hasChanges);

      await page.goto(`/workspaces/${wsId}?tab=runs`);
      await expect(chip(page, 'Applied')).toHaveClass(/bg-green-900/, { timeout: 15_000 });

      await page.goto(`/workspaces/${wsId}/runs/${runId}?view=overview`);
      await expect(chip(page, 'Applied')).toHaveClass(/bg-green-900/, { timeout: 15_000 });
      await expect(chip(page, 'No changes')).toHaveCount(0);
    });
  }
});
