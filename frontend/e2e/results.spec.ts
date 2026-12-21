import { expect, test } from '@playwright/test';

// Seeded runs / results / pipeline-runs (backend/scripts/demo_data.py) read through the real API
// and rendered on the in-app Results page (ADR 0018 — the suite-scoped, redaction-aware surface,
// not Grafana).
test.describe('Results page', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/results');
    await expect(page.getByRole('heading', { name: 'Results', level: 3 })).toBeVisible();
  });

  test('lists seeded runs and drills into the severity-spread run (pass/warn/fail)', async ({
    page,
  }) => {
    // The seeded runs resolve to the suite name; the run status tags render.
    await expect(page.getByText('Orders quality').first()).toBeVisible();
    await expect(page.getByText('succeeded').first()).toBeVisible();
    await expect(page.getByText('failed').first()).toBeVisible();

    // Target the severity-spread run by its "Triggered by" marker (there are two succeeded runs now
    // — this one and the operational-spectrum run).
    await page
      .locator('tr.ant-table-row')
      .filter({ hasText: 'seed:run:succeeded' })
      .first()
      .click();
    await expect(page).toHaveURL(/\/results\/[0-9a-f-]+$/);
    // Scoped to the interactive region (#345): the print-only PDF report renders a parallel copy of
    // the check names/statuses (hidden outside a print context, but still in the DOM).
    const runDetail = page.getByTestId('rd-screen');
    await expect(runDetail.getByText('order_id not null')).toBeVisible();
    await expect(runDetail.getByText('amount in range')).toBeVisible();
    await expect(runDetail.getByText('expect_column_values_to_be_between').first()).toBeVisible();
    // The warn + fail severity tiers from the seeded spread are visible.
    await expect(runDetail.getByText('warn').first()).toBeVisible();
    await expect(runDetail.getByText('fail').first()).toBeVisible();
  });

  test('expands the failed check to its redacted failing-value sample', async ({ page }) => {
    await page
      .locator('tr.ant-table-row')
      .filter({ hasText: 'seed:run:succeeded' })
      .first()
      .click();
    await expect(page).toHaveURL(/\/results\/[0-9a-f-]+$/);

    // The seeded fail ("status in set") carries sample_failures; its tested column (`status`) is
    // not PII.
    const row = page.locator('tr.ant-table-row').filter({ hasText: 'status in set' });
    await row.getByRole('button', { name: /^Details for / }).click();
    await expect(page.getByText('unknwon')).toBeVisible();
    await expect(page.getByText('REFNDED')).toBeVisible();
  });

  test('drills into the operational-spectrum run (critical / error / skip)', async ({ page }) => {
    // The second succeeded run carries the operational vocabulary the first
    // doesn't: a critical breach, an error (evaluation threw), and a skip.
    await page.locator('tr.ant-table-row').filter({ hasText: 'seed:run:mixed' }).first().click();
    await expect(page).toHaveURL(/\/results\/[0-9a-f-]+$/);
    // Scoped to the interactive region (#345) — see the comment in the
    // previous test.
    const runDetail = page.getByTestId('rd-screen');
    await expect(runDetail.getByText('status in set')).toBeVisible();
    await expect(runDetail.getByText('critical').first()).toBeVisible();
    await expect(runDetail.getByText('error').first()).toBeVisible();
    await expect(runDetail.getByText('skip').first()).toBeVisible();
  });

  test('shows the orchestration pipeline-runs monitoring feed', async ({ page }) => {
    await page.getByRole('tab', { name: 'Pipeline runs' }).click();

    // All three seeded pipeline runs (ADF succeeded, Airflow failed, ADF failed
    // with a full-length provider error) are listed.
    await expect(page.getByText('daily_orders_load')).toBeVisible();
    await expect(page.getByText('events_streaming')).toBeVisible();
    await expect(page.getByText('hourly_payments_load')).toBeVisible();
    await expect(page.getByText('upstream source timed out')).toBeVisible();
  });

  // #1282: the column `width` + `ellipsis` that #1185/#1208 shipped were inert — `scroll={{ x:
  // 'max-content' }}` sizes the table from its content.
  test('bounds a long failure reason instead of stretching the table', async ({ page }) => {
    await page.getByRole('tab', { name: 'Pipeline runs' }).click();

    const row = page.locator('tr.ant-table-row').filter({ hasText: 'hourly_payments_load' });
    await expect(row).toHaveCount(1);
    const text = row.getByText(/Operation on target LoadPaymentsToSnowflake failed/);
    await expect(text).toBeVisible();

    const box = await text.evaluate((el) => ({
      rendered: el.getBoundingClientRect().width,
      // Overflowing content is what makes text-overflow: ellipsis actually
      // paint an ellipsis; equal widths mean the text fit, i.e. no bound.
      full: el.scrollWidth,
      clientWidth: el.clientWidth,
    }));

    // `boundedTextStyle(260)` from ellipsisColumn('Failure reason', …, 260).
    expect(box.rendered).toBeLessThanOrEqual(260);
    expect(box.full).toBeGreaterThan(box.clientWidth);

    // …and the table itself stays near the viewport rather than being dragged out to the length of
    // the error string (the user-visible symptom: an unusably long horizontal scrollbar).
    const table = page
      .locator('.ant-table table')
      .filter({ has: page.getByRole('columnheader', { name: 'Failure reason' }) });
    const tableWidth = await table.evaluate((el) => el.getBoundingClientRect().width);
    expect(tableWidth).toBeGreaterThan(0);
    const viewport = page.viewportSize();
    expect(tableWidth).toBeLessThan((viewport?.width ?? 1280) * 1.5);

    // Bounding the Provider-run id must not push its copy button onto a second line.
    const idBox = await table.evaluate((el) => {
      const headers = [...el.querySelectorAll('th')].map((th) => th.textContent?.trim());
      const idx = headers.indexOf('Provider run');
      const row = [...el.querySelectorAll('tr.ant-table-row')].find((r) =>
        r.textContent?.includes('events_streaming'),
      );
      const cell = row?.children[idx];
      const span = cell?.querySelector('span[style*="max-width"]');
      const copy = cell?.querySelector('.ant-typography-copy');
      if (!span || !copy) return null;
      return {
        idClipped: span.scrollWidth > Math.ceil(span.clientWidth),
        copyWrapped: copy.getBoundingClientRect().top > span.getBoundingClientRect().bottom - 2,
      };
    });
    expect(idBox).toEqual({ idClipped: true, copyWrapped: false });
  });

  // The run-detail Observed column is the other half of #1282, and the half the fix's own argument
  // says only a browser can validate.
  test('bounds a long observed_value on the run-detail page', async ({ page }) => {
    await page.locator('tr.ant-table-row').filter({ hasText: 'seed:run:mixed' }).first().click();
    await expect(page).toHaveURL(/\/results\/[0-9a-f-]+$/);

    // Scoped to the interactive region (#345): the print-only RunReport renders a parallel,
    // unbounded copy of the same payload.
    const observed = page
      .getByTestId('rd-screen')
      .locator('td span[style*="max-width"]')
      .filter({ hasText: /snowflake\.connector\.errors\.ProgrammingError/ });
    await expect(observed).toBeVisible();

    const box = await observed.evaluate((el) => ({
      rendered: el.getBoundingClientRect().width,
      full: el.scrollWidth,
      clientWidth: el.clientWidth,
    }));

    // `OBSERVED_COLUMN_WIDTH` in src/pages/RunDetail.tsx — restated rather than
    // imported, to keep the React page out of this process.
    expect(box.rendered).toBeLessThanOrEqual(220);
    expect(box.full).toBeGreaterThan(box.clientWidth);
  });

  test('an expanded comparison result fits the run-detail table', async ({ page }) => {
    // The seed has no comparison check, so the seeded run's first result is served as one.
    let checkId = '';
    await page.route(/\/api\/v1\/runs\/[0-9a-f-]+$/, async (route) => {
      const run = await (await route.fetch()).json();
      const first = run.results[0];
      checkId = first.check_id;
      first.observed_value = {
        source_rows: 2720,
        target_rows: 2720,
        matched: 2718,
        mismatched: 1,
        additional_in_source: 1,
        additional_in_target: 0,
        mismatch_percent: 0.11,
      };
      first.sample_failures = {
        mismatched: [{ order_id: 1, status_src: 'paid', status_tgt: 'refunded', currency: 'EUR' }],
        additional_in_source: [{ order_id: 2, status_src: 'paid', currency: 'EUR' }],
      };
      await route.fulfill({ json: run });
    });
    await page.route(/\/api\/v1\/suites\/[0-9a-f-]+\/checks$/, async (route) => {
      const checks = await (await route.fetch()).json();
      for (const c of checks) if (c.id === checkId) c.kind = 'comparison';
      await route.fulfill({ json: checks });
    });

    await page
      .locator('tr.ant-table-row')
      .filter({ hasText: 'seed:run:succeeded' })
      .first()
      .click();
    const runDetail = page.getByTestId('rd-screen');
    const table = runDetail.locator('.ant-table-content').first();
    const row = runDetail.locator('tr.ant-table-row').first();
    await expect(row).toBeVisible();
    const collapsed = await table.evaluate((el) => el.scrollWidth);

    await row.getByRole('button', { name: /^Details for / }).click();
    const detail = runDetail.getByTestId('comparison-result-detail');
    await expect(detail.getByText('Mismatch %')).toBeVisible();

    // Expanding a comparison once widened the table from its columns' width to ~500,000 px.
    expect(await table.evaluate((el) => el.scrollWidth)).toBeLessThanOrEqual(collapsed + 1);
    expect(await detail.evaluate((el) => el.getBoundingClientRect().width)).toBeLessThanOrEqual(
      collapsed,
    );
  });
});

// Paper is white whatever the screen theme: browsers drop page backgrounds when printing, so the
// dark theme's light ink would print faint grey. window.print() fires `beforeprint`, which renders
// the app light (ThemeModeProvider); emulateMedia alone does not fire it, so the test does.
test('a run printed from the dark theme prints light: ink, paper and antd surfaces', async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem('dq-theme-mode', 'dark'));
  await page.goto('/results');
  await page.locator('tr.ant-table-row a.dq-row-link').first().click();
  await expect(page.getByTestId('rd-screen')).toBeVisible();
  const html = page.locator('html');
  await expect(html).toHaveAttribute('data-theme', 'dark');
  await page.evaluate(() => window.dispatchEvent(new Event('beforeprint')));
  await page.emulateMedia({ media: 'print' });
  await expect(html).toHaveAttribute('data-theme', 'light');
  const report = page.getByTestId('run-report');
  await expect(report).toBeVisible();
  // --dq-ink and --dq-surface at their light values, #1f2430 on white.
  await expect(report).toHaveCSS('color', 'rgb(31, 36, 48)');
  await expect(page.locator('.ant-layout-content')).toHaveCSS(
    'background-color',
    'rgb(255, 255, 255)',
  );
  await page.emulateMedia({ media: 'screen' });
  await page.evaluate(() => window.dispatchEvent(new Event('afterprint')));
  await expect(html).toHaveAttribute('data-theme', 'dark');
});
