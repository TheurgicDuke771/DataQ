import { type APIRequestContext, expect, type Page, test } from '@playwright/test';

import { settle } from '../scripts/a11y/settle';

// Browser evidence for the WCAG 2.1 criteria an automated scan cannot settle and a browser can:
// keyboard operation, focus visibility, change on focus, resize, orientation, content on hover
// or focus, and error identification. The conformance report cites these tests; what needs a
// screen reader stays out of scope here.

type Route = [name: string, url: string];

async function routes(request: APIRequestContext): Promise<Route[]> {
  const get = async <T>(path: string): Promise<T> => (await (await request.get(path)).json()) as T;
  const suites = await get<{ id: string; name: string }[]>('/api/v1/suites');
  const suite = suites.find((s) => s.name === 'Orders quality');
  expect(suite, 'the seeded "Orders quality" suite').toBeDefined();
  const id = suite?.id ?? '';
  const [checks, assets, connections, contracts, runs] = await Promise.all([
    get<{ id: string }[]>(`/api/v1/suites/${id}/checks`),
    get<{ id: string }[]>('/api/v1/assets'),
    get<{ id: string }[]>('/api/v1/connections'),
    get<{ id: string }[]>('/api/v1/contracts'),
    get<{ id: string }[]>(`/api/v1/runs?suite_id=${id}&limit=2`),
  ]);
  return [
    ['dashboard', '/dashboard'],
    ['connections', '/connections'],
    ['new connection', '/connections/new'],
    ['edit connection', `/connections/${connections[0].id}/edit`],
    ['suites', '/suites'],
    ['suite', `/suites/${id}`],
    ['new suite', '/suites/new'],
    ['edit suite', `/suites/${id}/edit`],
    ['new check', `/suites/${id}/checks/new`],
    ['edit check', `/suites/${id}/checks/${checks[0].id}/edit`],
    ['results', '/results'],
    ['run', `/results/${runs[0].id}`],
    ['run comparison', `/results/${runs[1].id}/compare/${runs[0].id}`],
    ['assets', '/assets'],
    ['asset', `/assets/${assets[0].id}`],
    ['contracts', '/contracts'],
    ['contract', `/contracts/${contracts[0].id}`],
    ...['overview', 'members', 'suites', 'integrations', 'settings', 'calendar', 'compliance'].map(
      (sub): Route => [`admin ${sub}`, `/admin/${sub}`],
    ),
    ['profile', '/profile'],
    ['not found', '/no-such-route'],
  ];
}

async function open(page: Page, url: string): Promise<void> {
  await page.goto(url);
  await expect(page.getByRole('main')).toBeVisible();
  await settle(page);
}

/** The focused element, as an identity that stays the same each time it comes round. */
async function focused(page: Page): Promise<string | null> {
  return page.evaluate(() => {
    const el = document.activeElement as (HTMLElement & { dqStop?: number }) | null;
    if (!el || el === document.body) return null;
    const w = window as unknown as { dqStops?: number };
    el.dqStop ??= w.dqStops = (w.dqStops ?? 0) + 1;
    const name = el.getAttribute('aria-label') ?? el.innerText?.trim().slice(0, 40) ?? '';
    return `#${el.dqStop} ${el.tagName.toLowerCase()} "${name}"`;
  });
}

const MAX_STOPS = 200;

/** Tab from the top until focus comes back round; every stop, in order. */
async function tabThrough(page: Page, onStop?: () => Promise<void>): Promise<string[]> {
  const url = page.url();
  const stops: string[] = [];
  for (let i = 0; i < MAX_STOPS; i++) {
    await page.keyboard.press('Tab');
    // 3.2.1: moving focus alone never navigates.
    expect(page.url(), `focus on stop ${i + 1} changed the page`).toBe(url);
    const stop = await focused(page);
    // Round: focus left the page or came back to the first stop. Any other repeat is a loop
    // that never reaches the rest of the page.
    if (stop === null || stop === stops[0]) return stops;
    // Firefox can move a Tab past the last control into its own toolbar and leave
    // activeElement where it was. That is leaving the page if the next Tab comes back round to
    // the top; a control that keeps focus through more presses is a trap.
    if (stop === stops.at(-1) && stops.length > 1) {
      for (let extra = 0; extra < 3; extra++) {
        await page.keyboard.press('Tab');
        const next = await focused(page);
        if (next === null || next === stops[0]) return stops;
        if (next !== stop) break;
      }
    }
    expect(stops, `focus loops back to stop ${stops.indexOf(stop) + 1}`).not.toContain(stop);
    stops.push(stop);
    await onStop?.();
  }
  throw new Error(`focus never came back round in ${MAX_STOPS} Tab presses`);
}

test.describe('WCAG 2.1: keyboard (2.1.1, 2.1.2, 3.2.1)', () => {
  test('every route can be tabbed through and out of, and focus never navigates', async ({
    page,
    request,
  }) => {
    test.setTimeout(240_000);
    for (const [name, url] of await routes(request)) {
      await test.step(name, async () => {
        await open(page, url);
        const stops = await tabThrough(page);
        // 2.1.2: Tab leaves every stop and gets back round, so nothing traps focus.
        expect(stops.length, `${name}: focus reached no control`).toBeGreaterThan(3);
        // Shift+Tab walks back as well.
        await page.keyboard.press('Shift+Tab');
        expect(await focused(page)).not.toBe(stops[0]);
      });
    }
  });
});

/** The box a person sees for the focused element: a visually hidden input's wrapper. */
async function visibleBox(page: Page) {
  return page.evaluate(() => {
    // A composite field draws its focus on the wrapper, not on the input inside it.
    const wrapper = document.activeElement?.closest<HTMLElement>(
      '.ant-select, .ant-picker, .ant-input-affix-wrapper, .ant-input-number',
    );
    let el = wrapper ?? (document.activeElement as HTMLElement | null);
    for (let i = 0; el && i < 4; i++, el = el.parentElement) {
      const r = el.getBoundingClientRect();
      if (r.width > 2 && r.height > 2 && getComputedStyle(el).opacity !== '0') {
        return { x: r.x, y: r.y, width: r.width, height: r.height };
      }
    }
    return null;
  });
}

/**
 * The focused element's box once it stops moving. Content above it can still be loading when
 * Tab lands (WebKit, admin settings), and a picture cut from the old place shows no focus.
 */
async function settledBox(page: Page) {
  let last = await visibleBox(page);
  for (let i = 0; i < 10 && last; i++) {
    await page.waitForTimeout(100);
    const next = await visibleBox(page);
    if (next && next.x === last.x && next.y === last.y && next.width === last.width) return next;
    last = next;
  }
  return last;
}

/**
 * A picture of `clip` once it stops changing. A focus style applied from a React state update
 * (an Ant Design Select's focused class) can land after the first frame, notably in WebKit.
 */
async function settledShot(
  page: Page,
  clip: { x: number; y: number; width: number; height: number },
): Promise<Buffer> {
  let last = await page.screenshot({ clip, animations: 'disabled' });
  for (let i = 0; i < 10; i++) {
    await page.waitForTimeout(100);
    const next = await page.screenshot({ clip, animations: 'disabled' });
    if (next.equals(last)) return next;
    last = next;
  }
  return last;
}

const COMPOSITE = '.ant-select, .ant-picker, .ant-input-affix-wrapper, .ant-input-number';

/** Wait (up to 1 s) until the last focused element's composite wrapper is, or is not, focused. */
async function wrapperFocused(page: Page, want: boolean) {
  await page
    .waitForFunction(
      ([selector, wanted]) => {
        const last = (window as unknown as { dqLast?: HTMLElement }).dqLast;
        const el = wanted ? document.activeElement : last;
        const w = el?.closest(selector as string);
        return !w || /-focused\b/.test(w.className) === wanted;
      },
      [COMPOSITE, want] as const,
      { timeout: 1_000 },
    )
    .catch(() => undefined);
}

test.describe('WCAG 2.1: focus visible (2.4.7)', () => {
  // One route of each kind of control: tables and menus, forms with selects and switches,
  // a detail page with tabs and tooltips, and the admin settings forms.
  const families = new Set(['results', 'edit check', 'suite', 'admin settings']);

  test('every Tab stop looks different focused than it does blurred', async ({ page, request }) => {
    test.setTimeout(240_000);
    const viewport = page.viewportSize() ?? { width: 1280, height: 720 };
    for (const [name, url] of (await routes(request)).filter(([n]) => families.has(n))) {
      await test.step(name, async () => {
        await open(page, url);
        const invisible: string[] = [];
        await tabThrough(page, async () => {
          // A composite field shows focus once React marks its wrapper focused, and stops
          // showing it once React clears the mark, so wait for each before its picture.
          await wrapperFocused(page, true);
          const box = await settledBox(page);
          if (!box) return;
          const x = Math.max(0, box.x - 6);
          const y = Math.max(0, box.y - 6);
          const clip = {
            x,
            y,
            width: Math.min(viewport.width - x, box.width + 12),
            height: Math.min(viewport.height - y, box.height + 12),
          };
          if (clip.width <= 0 || clip.height <= 0) return;
          const shown = await settledShot(page, clip);
          const stop = await focused(page);
          await page.evaluate(() => {
            const el = document.activeElement as HTMLElement;
            (window as unknown as { dqLast: HTMLElement }).dqLast = el;
            el.blur();
          });
          await wrapperFocused(page, false);
          const hidden = await settledShot(page, clip);
          await page.evaluate(() => (window as unknown as { dqLast: HTMLElement }).dqLast.focus());
          if (shown.equals(hidden)) {
            invisible.push(stop ?? '?');
            await test.info().attach(`no visible focus: ${stop}`, {
              body: shown,
              contentType: 'image/png',
            });
          }
        });
        expect(invisible, `${name}: Tab stops with no visible focus`).toEqual([]);
      });
    }
  });
});

test.describe('WCAG 2.1: resize and orientation (1.4.4, 1.3.4)', () => {
  test('at 200 % zoom the pages reflow without scrolling sideways', async ({ page, request }) => {
    // A 1280 px window zoomed to 200 % lays out as 640 CSS pixels.
    await page.setViewportSize({ width: 640, height: 400 });
    const all = await routes(request);
    for (const [name, url] of all.filter(([n]) => ['dashboard', 'results', 'suite'].includes(n))) {
      await open(page, url);
      const sideways = await page.evaluate(
        () => (document.scrollingElement?.scrollWidth ?? 0) > window.innerWidth + 1,
      );
      expect(sideways, `${name} scrolls sideways at 200 %`).toBe(false);
    }
  });

  test('a phone held sideways gets the same app, not a rotate prompt', async ({ page }) => {
    await page.setViewportSize({ width: 844, height: 390 });
    await open(page, '/dashboard');
    await expect(page.getByRole('heading', { name: 'Monitoring Dashboard' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Toggle navigation' })).toBeVisible();
  });
});

test.describe('WCAG 2.1: content on hover or focus (1.4.13)', () => {
  test('a tooltip can be hovered, stays while focused and closes on Escape', async ({
    page,
    request,
  }) => {
    const suites = (await (await request.get('/api/v1/suites')).json()) as {
      id: string;
      name: string;
    }[];
    const suite = suites.find((s) => s.name === 'Orders volume');
    if (!suite) throw new Error('seeded suite "Orders volume" not found');
    const name = `wcag disabled ${Date.now()}`;
    const created = await request.post(`/api/v1/suites/${suite.id}/checks`, {
      data: {
        name,
        expectation_type: 'expect_column_values_to_not_be_null',
        config: { column: 'id' },
        enabled: false,
      },
    });
    expect(created.status()).toBe(201);
    const check = (await created.json()) as { id: string };
    try {
      await open(page, `/suites/${suite.id}`);
      // This test's own check: another run's disabled check may be in the same suite.
      const badge = page
        .getByRole('listitem')
        .filter({ hasText: name })
        .getByText('Disabled', { exact: true });
      const tip = page.getByRole('tooltip').filter({ hasText: 'runs skip this check' });

      await badge.hover();
      await expect(tip).toBeVisible();
      // Move once the tooltip has finished opening: mid-zoom its box is still growing.
      const sample = async () => JSON.stringify(await tip.boundingBox());
      let last = '';
      await expect
        .poll(async () => {
          const [prev, now] = [last, (last = await sample())];
          return now !== 'null' && now === prev;
        })
        .toBe(true);
      const box = await tip.boundingBox();
      if (!box) throw new Error('the tooltip has no box');
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2, { steps: 8 });
      await page.waitForTimeout(500);
      await expect(tip, 'moving the pointer onto the tooltip keeps it').toBeVisible();
      await page.keyboard.press('Escape');
      await expect(tip).toBeHidden();

      await page.mouse.move(0, 0);
      await badge.focus();
      await expect(tip).toBeVisible();
      await page.waitForTimeout(1500);
      await expect(tip, 'the tooltip stays while its trigger has focus').toBeVisible();
      await page.keyboard.press('Escape');
      await expect(tip).toBeHidden();
      await expect(badge, 'Escape leaves focus where it was').toBeFocused();
    } finally {
      await request.delete(`/api/v1/suites/${suite.id}/checks/${check.id}`);
    }
  });
});

test.describe('WCAG 2.1: errors (3.3.1, 3.3.2)', () => {
  test('a form submitted empty marks each missing field and says what it needs', async ({
    page,
  }) => {
    await open(page, '/suites/new');
    await page.getByRole('button', { name: /Create & add checks/ }).click();
    const name = page.getByLabel('Name');
    await expect(name).toHaveAttribute('aria-invalid', 'true');
    await expect(name).toHaveAccessibleDescription(/Please enter Name/);
    const connection = page.getByRole('combobox', { name: 'Connection' });
    await expect(connection).toHaveAttribute('aria-invalid', 'true');
    await expect(connection).toHaveAccessibleDescription(/Please enter Connection/);
  });
});
