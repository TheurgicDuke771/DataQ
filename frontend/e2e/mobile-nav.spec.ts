import { expect, test } from '@playwright/test';

// Mobile overlay nav (#801).
test.describe('mobile overlay nav (390px)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('nav overlays the content instead of consuming layout width', async ({ page }) => {
    await page.goto('/dashboard');

    // The inline nav is gone at this width — no visible sider nav link, and the
    // ☰ toggle is the way in.
    const toggle = page.getByRole('button', { name: 'Toggle navigation' });
    await expect(toggle).toBeVisible();
    await expect(page.getByRole('link', { name: 'Assets' })).toHaveCount(0);

    // The Sider has collapsed to zero width; wait out its CSS width transition so the content has
    // grown to the full viewport (390px, minus a hairline border).
    await expect(page.locator('.ant-layout-sider')).toHaveClass(/ant-layout-sider-zero-width/);
    const content = page.locator('.ant-layout-content');
    const fullWidth = async () => (await content.boundingBox())?.width ?? 0;
    await expect.poll(fullWidth).toBeGreaterThanOrEqual(388);

    // Open the overlay: a dialog (the Drawer) with its scrim appears above the page.
    await toggle.click();
    const drawer = page.getByRole('dialog');
    await expect(drawer).toBeVisible();
    await expect(page.locator('.ant-drawer-mask')).toBeVisible();
    await expect(drawer.getByRole('link', { name: 'Assets' })).toBeVisible();

    // The content keeps its full width with the nav open — the Drawer overlays it,
    // it does not reflow the page (the whole point of #801).
    await expect.poll(fullWidth).toBeGreaterThanOrEqual(388);

    // Choosing a nav item navigates and closes the overlay.
    await drawer.getByRole('link', { name: 'Assets' }).click();
    await expect(page).toHaveURL(/\/assets$/);
    await expect(page.getByRole('dialog')).toBeHidden();
  });

  test('the header shows the account avatar alone, its name kept for assistive tech', async ({
    page,
  }) => {
    await page.goto('/dashboard');
    const account = page.locator('header').getByRole('button', { name: 'Dev Bypass User' });
    await expect(account).toBeVisible();
    // The name once wrapped one character per line (34 × 88 px) past the 56 px header.
    const name = await account
      .locator('.ant-typography')
      .evaluate((el) => el.getBoundingClientRect().height);
    expect(name).toBeLessThanOrEqual(1);
  });

  test('between phone and tablet widths the header still fits', async ({ page }) => {
    await page.setViewportSize({ width: 600, height: 844 });
    await page.goto('/dashboard');
    const header = page.locator('header');
    await expect(header.getByRole('button', { name: 'Dev Bypass User' })).toBeVisible();
    const { scrollWidth, clientWidth } = await header.evaluate((el) => ({
      scrollWidth: el.scrollWidth,
      clientWidth: el.clientWidth,
    }));
    expect(scrollWidth).toBeLessThanOrEqual(clientWidth);
    const name = await header
      .getByRole('button', { name: 'Dev Bypass User' })
      .locator('.ant-typography')
      .evaluate((el) => el.getBoundingClientRect().height);
    expect(name).toBeLessThanOrEqual(1);
  });

  test('tapping the scrim closes the overlay without navigating', async ({ page }) => {
    await page.goto('/dashboard');
    await page.getByRole('button', { name: 'Toggle navigation' }).click();
    const drawer = page.getByRole('dialog');
    await expect(drawer).toBeVisible();

    // The mask spans the viewport, so its centre is under the drawer (placement="left", flush
    // with the edge): tap the visible scrim to the drawer's right, once the slide-in has settled.
    await expect.poll(async () => Math.round((await drawer.boundingBox())?.x ?? -1)).toBe(0);
    const panel = await drawer.boundingBox();
    const mask = page.locator('.ant-drawer-mask');
    const scrim = await mask.boundingBox();
    if (!panel || !scrim) throw new Error('drawer or mask has no layout box');
    const panelRight = panel.x + panel.width;
    expect(panelRight).toBeLessThan(scrim.x + scrim.width);
    await mask.click({
      position: { x: (panelRight + scrim.x + scrim.width) / 2 - scrim.x, y: scrim.height / 2 },
    });
    await expect(drawer).toBeHidden();
    await expect(page).toHaveURL(/\/dashboard$/);
  });
});
