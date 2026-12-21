import { expect, type Page, test } from '@playwright/test';

import { settle } from '../scripts/a11y/settle';
import { routes } from './support/routes';
import { spoken, startScreenReader, walk } from './support/virtualScreenReader';

// What a screen reader is given to announce, from the Virtual Screen Reader: landmarks,
// headings, a dialog, a field in error and a saved change. It computes speech from the page's
// accessibility semantics, so it guards against regressions; what NVDA and VoiceOver actually
// say is recorded by the screen-reader workflow.

async function open(page: Page, url: string): Promise<void> {
  await page.goto(url);
  await expect(page.getByRole('main')).toBeVisible();
  await settle(page);
  await startScreenReader(page);
}

test.describe('Screen reader: landmarks and headings', () => {
  // Each test walks every route, as the WCAG keyboard walk does.
  test.beforeEach(() => test.setTimeout(240_000));

  test('every route announces its banner and main landmarks', async ({ page, request }) => {
    for (const [name, url] of await routes(request)) {
      await open(page, url);
      const landmarks = await walk(page, 'moveToNextLandmark');
      expect(landmarks, name).toEqual(expect.arrayContaining(['banner', 'main']));
    }
  });

  test('every route announces a navigation landmark', async ({ page, request }) => {
    test.fail(true, 'the side navigation is a menu in an aside, not a nav (#3181)');
    for (const [name, url] of await routes(request)) {
      await open(page, url);
      expect(await walk(page, 'moveToNextLandmark'), name).toContain('navigation');
    }
  });

  test("every route's first heading is a level-1 heading", async ({ page, request }) => {
    test.fail(true, 'page titles are level-3 headings, and the 404 has none (#3181)');
    for (const [name, url] of await routes(request)) {
      await open(page, url);
      const [first] = await walk(page, 'moveToNextHeading', 1);
      expect(first ?? 'no heading', name).toMatch(/^heading, .+, level 1$/);
    }
  });
});

test.describe('Screen reader: dialogs, errors and status', () => {
  test('a dialog announces its name and that it is modal, then its first field', async ({
    page,
  }) => {
    await open(page, '/admin/settings');
    await page.getByRole('button', { name: 'New channel' }).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('dialog', { name: 'New channel' })).toBeVisible();
    await expect.poll(async () => (await spoken(page)).at(-1)).toBe('textbox, Channel name');
    expect(await spoken(page)).toContain('dialog, New channel, modal');
  });

  test('a field in error announces the error, that it is invalid and required', async ({
    page,
  }) => {
    await open(page, '/suites/new');
    await page.getByRole('button', { name: /Create & add checks/ }).click();
    await expect(page.getByLabel('Name')).toHaveAttribute('aria-invalid', 'true');
    await page.getByLabel('Name').focus();
    await expect
      .poll(async () => (await spoken(page)).at(-1))
      .toMatch(/^textbox, Name, Please enter Name, invalid, .*required$/);
  });

  test('a saved change is announced without moving focus', async ({ page, request }) => {
    const assets = (await (await request.get('/api/v1/assets')).json()) as { id: string }[];
    // Not the first asset: assets.spec.ts overrides that one.
    const assetId = assets[assets.length - 1].id;
    try {
      await open(page, `/assets/${assetId}`);
      await page
        .getByRole('button', { name: /Sensitivity of this table’s automatic checks/ })
        .focus();
      await page.keyboard.press('Enter');
      const block = page.getByTestId('coverage-sensitivity');
      await block.getByRole('switch', { name: 'Set for this table: Row count thresholds' }).focus();
      await page.keyboard.press('Space');
      const save = block.getByRole('button', { name: 'Save' });
      await save.focus();
      await page.keyboard.press('Enter');
      await expect.poll(() => spoken(page)).toContain('assertive: Saved for this table');
      await expect
        .poll(() =>
          page.evaluate(
            () => !!document.activeElement?.closest('[data-testid="coverage-sensitivity"]'),
          ),
        )
        .toBe(true);
    } finally {
      await request.patch(`/api/v1/assets/${assetId}`, { data: { auto_coverage_config: null } });
    }
  });
});
