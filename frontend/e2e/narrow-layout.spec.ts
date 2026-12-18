import { expect, test } from '@playwright/test';

// Layout at a phone width: what clipped or overflowed at 390 px.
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
});
