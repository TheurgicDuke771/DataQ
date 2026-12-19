import { expect, test } from '@playwright/test';

// Layout at a phone width (the `mobile` project): what clipped or overflowed at 390 px.
test.describe('narrow layout (390px)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('panel subtitles wrap instead of being clipped at the card edge', async ({ page }) => {
    const suites = (await (await page.request.get('/api/v1/suites')).json()) as { id: string }[];
    await page.goto(`/suites/${suites[0].id}`);
    const subtitles = page.locator('.ant-card-head-title .ant-typography-secondary');
    await expect(subtitles.first()).toBeVisible();
    const clipped = await subtitles.evaluateAll((els) =>
      els
        .filter((el) => el.scrollWidth > el.clientWidth + 1)
        .map((el) => el.textContent?.slice(0, 40)),
    );
    expect(clipped).toEqual([]);
  });

  test("a schedule's Status switch is in view without scrolling the table sideways", async ({
    page,
  }) => {
    const suites = (await (await page.request.get('/api/v1/suites')).json()) as {
      id: string;
      name: string;
    }[];
    const suite = suites.find((s) => s.name === 'Orders quality') ?? suites[0];
    const created = await page.request.post('/api/v1/schedules', {
      data: { suite_id: suite.id, cron: '0 3 * * 6', timezone: 'Europe/Amsterdam' },
    });
    expect(created.ok()).toBe(true);
    const { id } = (await created.json()) as { id: string };
    try {
      await page.goto(`/suites/${suite.id}`);
      const card = page.locator('.ant-card').filter({ hasText: 'cron cadence' });
      // By its id: schedules have no uniqueness guard, so a leftover row could share the cron.
      const row = card.locator(`tr[data-row-key="${id}"]`);
      await row.scrollIntoViewIfNeeded();
      const scroller = card.locator('.ant-table-content');
      const status = row.getByRole('switch');
      await expect(status).toBeVisible();
      // The table scrolls sideways at this width; the switch must not sit past its right edge.
      expect(await scroller.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
      const right = (b: { x: number; width: number } | null) => (b ? b.x + b.width : NaN);
      const edge = right(await scroller.boundingBox());
      expect(right(await status.boundingBox())).toBeLessThanOrEqual(edge);
    } finally {
      await page.request.delete(`/api/v1/schedules/${id}`);
    }
  });

  // Every main route fits the phone's width: whatever scrolls sideways does so inside its own
  // scroller, never the page.
  for (const route of [
    '/dashboard',
    '/assets',
    '/connections',
    '/suites',
    '/suites/:id',
    '/contracts',
    '/results',
    '/results/:id',
    '/profile',
    '/admin/settings',
  ]) {
    test(`${route} does not scroll the page sideways`, async ({ page }) => {
      let path = route;
      if (route === '/suites/:id') {
        const suites = (await (await page.request.get('/api/v1/suites')).json()) as {
          id: string;
        }[];
        path = `/suites/${suites[0].id}`;
      } else if (route === '/results/:id') {
        const runs = (await (await page.request.get('/api/v1/runs?limit=1')).json()) as {
          id: string;
        }[];
        path = `/results/${runs[0].id}`;
      }
      await page.goto(path);
      await expect(page.locator('main#dq-main h3, main#dq-main h4').first()).toBeVisible();
      await page.waitForLoadState('networkidle');
      // The content area scrolls on its own (`main` is overflow: auto), so the document alone
      // never overflows: measure both.
      const overflow = await page.evaluate(() =>
        [document.documentElement, document.querySelector('main#dq-main')]
          .filter((el): el is HTMLElement => el instanceof HTMLElement)
          .filter((el) => el.scrollWidth > el.clientWidth)
          .map((el) => `${el.tagName.toLowerCase()} ${el.scrollWidth}px in ${el.clientWidth}px`),
      );
      expect(overflow).toEqual([]);
    });
  }

  test('a deep-linked suite opens on its detail, in view', async ({ page }) => {
    const suites = (await (await page.request.get('/api/v1/suites')).json()) as {
      id: string;
      name: string;
    }[];
    await page.goto(`/suites/${suites[0].id}`);
    await expect(page.getByRole('link', { name: 'All suites' })).toBeInViewport();
    await expect(page.getByRole('heading', { name: suites[0].name, level: 4 })).toBeInViewport();
  });
});
