import { expect, fullStack, listen, open, record, test, url } from './support';
import type { Page } from '@playwright/test';

// Flows the static demo cannot show, because they need the API: a run, a confirmation, search,
// notifications, a run's results and saving a check. Orca's lane runs these against the full
// stack; NVDA and VoiceOver read the demo, so they skip them.

test.use({ screenReaderStartOptions: { capture: true } });
test.skip(!fullStack, 'needs a full stack behind SR_BASE_URL (SR_FULL_STACK=1)');

async function suitePath(page: Page, name: string): Promise<string> {
  const suites = (await (await page.request.get(url('/api/v1/suites'))).json()) as {
    id: string;
    name: string;
  }[];
  const suite = suites.find((s) => s.name === name);
  if (!suite) throw new Error(`seeded suite "${name}" not found`);
  return `/suites/${suite.id}`;
}

test('a started run is announced', async ({ page, screenReader }) => {
  await open(page, await suitePath(page, 'Orders quality'));
  await screenReader.navigateToWebContent();
  await page.getByRole('button', { name: /Run$/ }).first().focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  const said = await listen(screenReader, 10_000);
  record('run-now', { said });
  expect(said.join(' '), 'the run is announced').toMatch(/Run queued|Run started|running/i);
});

test('a delete asks first, and Escape returns to the button', async ({ page, screenReader }) => {
  await open(page, await suitePath(page, 'Orders quality'));
  await screenReader.navigateToWebContent();
  await page.getByRole('button', { name: 'Delete', exact: true }).focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  const opened = await listen(screenReader, 3_000);
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Escape');
  const closed = await listen(screenReader, 2_000);
  record('delete-confirm', { opened, closed });
  expect(opened.join(' '), 'the consequence is read').toMatch(/cannot be undone/i);
  expect(closed.join(' '), 'focus returns to Delete').toMatch(/Delete/);
});

test('search reads its results', async ({ page, screenReader }) => {
  await open(page, '/dashboard');
  await screenReader.navigateToWebContent();
  await page
    .getByRole('button', { name: /Search/ })
    .first()
    .focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  const opened = await listen(screenReader, 2_500);
  await screenReader.clearSpokenPhraseLog();
  for (const key of 'orders') await screenReader.press(key);
  const typed = await listen(screenReader, 2_500);
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('ArrowDown');
  const moved = await listen(screenReader, 1_500);
  await screenReader.press('Escape');
  record('search', { opened, typed, moved });
  expect(opened.join(' '), 'the search box is announced').toMatch(/Search DataQ/);
  expect(moved.join(' '), 'a result is read').toMatch(/Orders/);
});

test('the notifications drawer reads its items', async ({ page, screenReader }) => {
  await open(page, '/dashboard');
  await screenReader.navigateToWebContent();
  await page
    .getByRole('button', { name: /Notifications/ })
    .first()
    .focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  const opened = await listen(screenReader, 3_000);
  await screenReader.clearSpokenPhraseLog();
  for (let i = 0; i < 4; i++) await screenReader.press('Tab');
  const tabbing = await listen(screenReader, 1_500);
  // Records only: a drawer opens with focus outside its dialog (#3194), so what a reader says
  // on opening depends on timing, and the bell's own "opens dialog" would match any check.
  record('notifications', { opened, tabbing });
});

test("a run's results table", async ({ page, screenReader }) => {
  await open(page, '/results');
  await screenReader.navigateToWebContent();
  await screenReader.clearSpokenPhraseLog();
  for (let i = 0; i < 4; i++) await screenReader.nextHeading();
  const headings = [...(await screenReader.spokenPhraseLog())];
  await screenReader.clearSpokenPhraseLog();
  for (let i = 0; i < 8; i++) await screenReader.press('Tab');
  const tabbing = await listen(screenReader, 1_500);
  record('results', { headings, tabbing });
  expect(tabbing.join(' '), 'the table is reachable').toMatch(/table|row/i);
});

test('saving a check', async ({ page, screenReader }) => {
  test.fail(true, 'antd inserts the save toast as a new alert, which Orca does not read (#3202)');
  const suite = await suitePath(page, 'Orders quality');
  await open(page, suite);
  await screenReader.navigateToWebContent();
  await page.getByRole('button', { name: /^Edit order_id not null$/ }).focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  await expect(page).toHaveTitle(/Edit check/);
  const opened = await listen(screenReader, 3_000);
  await page.getByRole('button', { name: /^Save/ }).first().focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  await expect(page.locator('.ant-message-notice').filter({ hasText: 'saved' })).toBeVisible();
  const saved = await listen(screenReader, 4_000);
  record('check-save', { opened, saved });
  expect(saved.join(' '), 'the save is announced').toMatch(/: saved/);
});
