import { expect, test } from '@playwright/test';

import { settle } from '../scripts/a11y/settle';

// A row's button says which row it acts on ("Delete Orders quality"), so a screen reader's list
// of buttons tells them apart. Only the pages whose rows repeat an action are checked.
const PAGES = ['/connections', '/admin/suites', '/admin/members', '/admin/integrations'];

for (const url of PAGES) {
  test(`${url}: no two buttons share a name`, async ({ page }) => {
    await page.goto(url);
    await expect(page.getByRole('main')).toBeVisible();
    await settle(page);
    const repeated = await page.evaluate(() => {
      const seen: Record<string, number> = {};
      for (const el of document.querySelectorAll<HTMLElement>('main button')) {
        const box = el.getBoundingClientRect();
        if (!box.width || !box.height || el.tabIndex < 0) continue;
        const name = (el.getAttribute('aria-label') || el.innerText).replace(/\s+/g, ' ').trim();
        if (name) seen[name] = (seen[name] ?? 0) + 1;
      }
      return Object.entries(seen).filter(([, n]) => n > 1);
    });
    expect(repeated).toEqual([]);
  });
}
