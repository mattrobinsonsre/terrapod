import type { Page, Route } from '@playwright/test';

// No runner in E2E: serve the run (single + list) as `applied` with the given `has-changes`.
export async function stubAppliedRun(
  page: Page,
  runId: string,
  hasChanges: boolean | null,
  // A real zero-change run carries these `status-timestamps`; false leaves a run that never started a phase.
  phases = true,
): Promise<void> {
  const patch = (attrs: Record<string, unknown>) => {
    attrs.status = 'applied';
    attrs['has-changes'] = hasChanges;
    if (phases) {
      attrs['status-timestamps'] = {
        ...(attrs['status-timestamps'] as Record<string, string> | undefined),
        'planning-at': '2026-01-01T00:00:00Z',
        'planned-at': '2026-01-01T00:01:00Z',
        'applying-at': '2026-01-01T00:01:01Z',
        'applied-at': '2026-01-01T00:01:01Z',
      };
    }
  };
  await page.route(`**/api/*/runs/${runId}`, async (route: Route) => {
    const res = await route.fetch();
    const json = await res.json().catch(() => null);
    if (!json?.data?.attributes) return route.fulfill({ response: res });
    patch(json.data.attributes);
    await route.fulfill({ response: res, json });
  });
  await page.route('**/api/*/workspaces/*/runs*', async (route: Route) => {
    const res = await route.fetch();
    const json = await res.json().catch(() => null);
    if (!Array.isArray(json?.data)) return route.fulfill({ response: res });
    for (const r of json.data) if (r.id === runId) patch(r.attributes);
    await route.fulfill({ response: res, json });
  });
}
