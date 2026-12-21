import { expect, test, type Page } from '@playwright/test';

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

// What a page hides at a width or spacing it should take (WCAG 2.1 SC 1.4.10 and 1.4.12): an
// element in `main` that ends past its right edge, or text its box cuts off. What scrolls on
// its own (tables, the tab strip, code) and form controls' internals are left out.
async function lostContent(page: Page): Promise<string[]> {
  return page.locator('main#dq-main').evaluate((main) => {
    const own = '.ant-table-content, .ant-table-body, .ant-tabs-nav, .monaco-editor, pre, svg';
    const control = '.ant-switch, .ant-input-number, .ant-select, input, textarea';
    const edge = main.getBoundingClientRect().right + 1;
    const lost = new Set<string>();
    for (const el of main.querySelectorAll<HTMLElement>('*')) {
      if (el.closest(own) || el.closest(control)) continue;
      const text = (el.textContent ?? '').trim().slice(0, 40);
      const box = el.getBoundingClientRect();
      // Outermost element past the edge that holds text or can be operated: a decorative
      // backdrop that `main` clips is neither.
      const operable = el.matches('a, button, [tabindex]');
      const parent = el.parentElement?.getBoundingClientRect();
      if ((text || operable) && box.width && box.right > edge && parent && parent.right <= edge)
        lost.add(`past the edge: ${el.className} "${text}"`);
      const css = getComputedStyle(el);
      const cutX =
        (css.overflowX === 'hidden' || css.textOverflow === 'ellipsis') &&
        el.scrollWidth > el.clientWidth + 1;
      const cutY =
        (css.overflowY === 'hidden' || css.webkitLineClamp !== 'none') &&
        el.scrollHeight > el.clientHeight + 2;
      if ((cutX || cutY) && text) lost.add(`cut off: ${el.className} "${text}"`);
    }
    return [...lost];
  });
}

async function routePaths(page: Page): Promise<Record<string, string>> {
  const suites = (await (await page.request.get('/api/v1/suites')).json()) as {
    id: string;
    name: string;
  }[];
  const suite = suites.find((s) => s.name === 'Orders quality') ?? suites[0];
  const checks = (await (await page.request.get(`/api/v1/suites/${suite.id}/checks`)).json()) as {
    id: string;
  }[];
  return {
    '/dashboard': '/dashboard',
    '/assets': '/assets',
    '/connections': '/connections',
    '/connections/new': '/connections/new',
    '/suites': '/suites',
    '/suites/:id': `/suites/${suite.id}`,
    '/suites/:id/checks/:id/edit': `/suites/${suite.id}/checks/${checks[0].id}/edit`,
    '/profile': '/profile',
    '/admin/integrations': '/admin/integrations',
  };
}

async function open(page: Page, path: string): Promise<void> {
  await page.goto(path);
  await expect(page.getByRole('heading').first()).toBeVisible();
  await page.waitForLoadState('networkidle');
}

test.describe('reflow at 320 px (WCAG 1.4.10)', () => {
  test.use({ viewport: { width: 320, height: 640 } });

  for (const route of [
    '/dashboard',
    '/assets',
    '/connections',
    '/connections/new',
    '/suites',
    '/suites/:id',
    '/suites/:id/checks/:id/edit',
    '/profile',
    '/admin/integrations',
  ]) {
    test(`${route} keeps its content in view`, async ({ page }) => {
      await open(page, (await routePaths(page))[route]);
      expect(await lostContent(page)).toEqual([]);
    });
  }
});

test.describe('text spacing (WCAG 1.4.12)', () => {
  // The SC's spacing, as its own test page sets it.
  const SPACING =
    '* { line-height: 1.5 !important; letter-spacing: 0.12em !important; ' +
    'word-spacing: 0.16em !important; } p { margin-bottom: 2em !important; }';

  for (const [width, routes] of [
    [1280, ['/suites', '/connections/new', '/profile', '/dashboard']],
    [320, ['/suites', '/connections/new', '/profile', '/dashboard']],
  ] as const) {
    test.describe(`at ${width} px`, () => {
      test.use({ viewport: { width, height: 900 } });
      for (const route of routes) {
        test(`${route} loses no text`, async ({ page }) => {
          await open(page, (await routePaths(page))[route]);
          await page.addStyleTag({ content: SPACING });
          expect(await lostContent(page)).toEqual([]);
        });
      }
    });
  }
});
