import { expect, type Page } from '@playwright/test';

const CREATE = /\/api\/v1\/suites\/[0-9a-f-]+\/checks$/;

/** Submit the check form, wait for the create to answer, then for the suite page. Waiting on the
 *  URL alone gave the request only `toHaveURL`'s expect timeout, which a loaded stack outlasts
 *  while the click itself did its job. */
export async function submitNewCheck(page: Page): Promise<void> {
  const [created] = await Promise.all([
    page.waitForResponse(
      (r) => r.request().method() === 'POST' && CREATE.test(new URL(r.url()).pathname),
    ),
    page.getByRole('button', { name: 'Create check' }).click(),
  ]);
  expect(created.status(), await created.text()).toBe(201);
  await expect(page).toHaveURL(/\/suites\/[0-9a-f-]+$/);
}
