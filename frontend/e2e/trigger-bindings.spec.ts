import { expect, test } from '@playwright/test';

// TriggersPanel on the seeded suite's detail page: bind an orchestrator pipeline (run-on-success,
// CLAUDE.md §4 — the one place a pipeline id meets a suite), toggle it, and remove it.
test.describe('Suite triggers panel', () => {
  const card = (page: import('@playwright/test').Page) =>
    page.locator('.ant-card').filter({ hasText: 'orchestrator pipeline' });

  test.beforeEach(async ({ page }) => {
    await page.goto('/suites');
    await page.getByText('Orders quality').click();
    await expect(page).toHaveURL(/\/suites\/[0-9a-f-]+$/);
    await expect(card(page).getByText('Triggers', { exact: true })).toBeVisible();
  });

  test('bind a pipeline, disable it, then remove it', async ({ page }) => {
    const panel = card(page);
    const pipelineId = `e2e_pl_${Date.now()}`;

    // Provider + Env are antd Selects: focus the combobox, wait for the dropdown, then Enter
    // accepts the auto-highlighted FIRST option (an ArrowDown first would move to the second — rc-
    // select pre-highlights option 0 when nothing is selected).
    const provider = panel.getByLabel('Provider');
    await provider.click();
    await expect(page.locator('.ant-select-dropdown').last()).toBeVisible();
    await provider.press('Enter');

    await panel.getByRole('combobox', { name: 'Pipeline / DAG id' }).fill(pipelineId);

    const env = panel.getByLabel('Env');
    await env.click();
    await expect(page.locator('.ant-select-dropdown').last()).toBeVisible();
    await env.press('Enter');

    await panel.getByRole('button', { name: 'Add' }).click();
    await expect(
      page.locator('.ant-message').getByText(`${pipelineId}: trigger added`),
    ).toBeVisible();

    // Listed with its provider label and enabled by default.
    const row = panel.locator('[role="listitem"]').filter({ hasText: pipelineId });
    await expect(row).toBeVisible();
    await expect(row.getByText('Azure Data Factory')).toBeVisible();
    await expect(row.getByRole('switch')).toBeChecked();

    // Disable (run-on-success stops firing without losing the binding).
    await row.getByRole('switch').click();
    await expect(page.locator('.ant-message').getByText(`${pipelineId}: disabled`)).toBeVisible();

    // Remove — immediate (no confirm) — and the row disappears.
    await row.getByRole('button', { name: `Remove ${pipelineId}` }).click();
    await expect(page.locator('.ant-message').getByText(`${pipelineId}: removed`)).toBeVisible();
    await expect(panel.locator('[role="listitem"]').filter({ hasText: pipelineId })).toHaveCount(0);
  });

  test('a pipeline DataQ has seen run is offered, picked and added from the keyboard', async ({
    page,
  }) => {
    const panel = card(page);
    const provider = panel.getByLabel('Provider');
    await provider.click();
    await page.locator('.ant-select-dropdown').last().getByTitle('Azure Data Factory').click();

    const env = panel.getByLabel('Env');
    await env.click();
    await page.locator('.ant-select-dropdown').last().getByTitle('PROD').click();
    // The seed has seen ADF run daily_orders_load in prod.
    const field = panel.getByRole('combobox', { name: 'Pipeline / DAG id' });
    await field.fill('daily');
    const suggestion = page
      .locator('.ant-select-item-option')
      .filter({ hasText: 'daily_orders_load' });
    await expect(suggestion).toBeVisible();
    await field.press('ArrowDown');
    // Enter on the highlighted suggestion picks it: it does not add the "daily" typed so far.
    await field.press('Enter');
    await expect(field).toHaveValue('daily_orders_load');

    // With the list closed, Enter in the field adds.
    await field.focus();
    await field.press('Enter');
    await expect(
      page.locator('.ant-message').getByText('daily_orders_load: trigger added'),
    ).toBeVisible();
    // One binding: the pick added no "daily" one of its own.
    await expect(panel.locator('[role="listitem"]').filter({ hasText: 'daily' })).toHaveCount(1);

    // The emptied field keeps focus and its list, which would cover the row's Remove button.
    await field.press('Escape');
    const row = panel.locator('[role="listitem"]').filter({ hasText: 'daily_orders_load' });
    await row.getByRole('button', { name: 'Remove daily_orders_load' }).click();
    await expect(row).toHaveCount(0);
  });
});
