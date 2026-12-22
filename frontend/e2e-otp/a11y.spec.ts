import AxeBuilder from '@axe-core/playwright';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, test } from './fixtures';
import {
  type AxeViolationLike,
  filterGated,
  newViolationsMessage,
  ratchet,
  toRecords,
} from '../scripts/a11y/ratchet';
import { settle } from '../scripts/a11y/settle';

// The sign-in screen (#1670 item 1) only exists under this lane — dev-bypass (e2e/) has
// no sign-in wall, so it's the one route this baseline scans here rather than in
// e2e/a11y.spec.ts. Shares the same committed baseline (frontend/a11y-baseline.json) and
// ratchet module as the dev-bypass routes and the Vitest component lane; see
// e2e/a11y.spec.ts for the full rationale.
const __dirname = dirname(fileURLToPath(import.meta.url));
const BASELINE_PATH = resolve(__dirname, '../a11y-baseline.json');
const CAPTURE = process.env.A11Y_BASELINE === '1';

// The sign-in card is fixed light, but its form follows the app's theme unless pinned: the
// dark scan is the one that catches a light-on-white label or button.
for (const theme of ['light', 'dark'] as const) {
  test(`sign-in screen [${theme}]`, async ({ page }) => {
    await page.addInitScript((m) => localStorage.setItem('dq-theme-mode', m), theme);
    await page.goto('/');
    await expect(page.getByLabel('Email address')).toBeVisible();
    // A dark scan that silently rendered light would pass for the wrong reason.
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);

    const surface = `route:/sign-in${theme === 'dark' ? '@dark' : ''}`;
    await settle(page);
    const results = await new AxeBuilder({ page }).options({ ancestry: true }).analyze();
    const gated = filterGated(results.violations as AxeViolationLike[]);
    const records = toRecords(surface, gated);
    const { newViolations } = ratchet(surface, records, { path: BASELINE_PATH, capture: CAPTURE });
    expect(newViolations, newViolationsMessage(surface, newViolations)).toEqual([]);
  });
}

test('a signed-out visitor on a deep link is told they are on the sign-in screen', async ({
  page,
}) => {
  await page.goto('/admin/members');
  await expect(page.getByLabel('Email address')).toBeVisible();
  // Not "Members · Admin": the title names what is on screen, not what the URL asked for.
  await expect(page).toHaveTitle('Sign in · DataQ');
});
