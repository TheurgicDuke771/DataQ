import { expect, type Page, test } from '@playwright/test';

// The Members tab's three sections (membership, members, access grants) load independently, and
// each one that arrives late pushes the ones below it down; a click mid-shift can land on nothing.
// Under dev-bypass one of the two "not enforced" alerts is always there once membership has loaded,
// and by then every section has rendered, loaded or spinning.
async function gotoMembers(page: Page) {
  await page.goto('/admin/members');
  await expect(page.getByText(/^Membership is not enforced/)).toBeVisible();
  await expect(page.getByRole('main').locator('.ant-spin-spinning')).toHaveCount(0);
}

// Workspace-admin surfaces (#289 + ADR 0027): the dev-bypass identity is in WORKSPACE_ADMIN_EMAILS
// (compose + CI), so /admin is reachable and the admin-only footer nav renders.
test.describe('Admin control centre', () => {
  test('lands on the overview tab with the workspace counts', async ({ page }) => {
    await page.goto('/admin');
    await expect(page.getByRole('heading', { name: 'Admin', level: 3 })).toBeVisible();
    // /admin redirects to /admin/overview.
    await expect(page).toHaveURL(/\/admin\/overview$/);

    const main = page.getByRole('main');
    for (const card of ['Members', 'Suites', 'Open incidents', 'Runs today']) {
      await expect(main.getByText(card, { exact: true }).first()).toBeVisible();
    }
    // The seed has no invite record, so this must read as untracked, not as zero.
    await expect(main.getByText('Pending first sign-in is not tracked yet')).toBeVisible();
    await expect(main.getByText(/across \d+ connection\(s\)/)).toBeVisible();
  });

  test('overview states every health signal, including the ones nothing watches', async ({
    page,
  }) => {
    await page.goto('/admin/overview');
    const main = page.getByRole('main');

    await expect(main.getByText('Needs attention')).toBeVisible();
    await expect(main.getByText('Workspace health')).toBeVisible();
    for (const item of [
      'Audit chain',
      'Scheduler & worker',
      'Secret store',
      'Orchestration polling',
    ]) {
      await expect(main.getByText(item, { exact: true })).toBeVisible();
    }
    // Never verified on load — the same rule the compliance card follows.
    await expect(main.getByText('Not verified this session')).toBeVisible();

    // The seeded stack never polls its orchestration connections, so at least one row must
    // be present and it must say "not monitored" rather than being quietly absent.
    const feedRow = main
      .getByText(/polling not monitored|never observed|never run|Queue depth unknown/)
      .first();
    await expect(feedRow).toBeVisible();
    // Every signal carries a verb that goes somewhere.
    await expect(
      main
        .getByRole('link', { name: /View connection|View connections|Details|View suites/ })
        .first(),
    ).toBeVisible();
  });

  test('a long sign-in allowlist wraps its values instead of widening the table', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.route('**/api/v1/admin/workspace-config', async (route) => {
      const response = await route.fetch();
      const config = (await response.json()) as {
        signup_allowlists: { values: string[] }[];
      };
      config.signup_allowlists[0].values = Array.from(
        { length: 30 },
        (_, i) => `person-${i}@example.org`,
      );
      await route.fulfill({ response, json: config });
    });
    await page.goto('/admin/settings');
    const scroller = page
      .getByRole('table', { name: 'Sign-in allowlists' })
      .locator('xpath=ancestor::div[contains(@class, "ant-table-content")]');
    await expect(page.getByText('person-29@example.org')).toBeVisible();
    const { scrollWidth, clientWidth } = await scroller.evaluate((el) => ({
      scrollWidth: el.scrollWidth,
      clientWidth: el.clientWidth,
    }));
    expect(scrollWidth).toBeLessThanOrEqual(clientWidth);
  });

  test('deep-links straight into a sub-page and switches tabs by URL', async ({ page }) => {
    await page.goto('/admin/suites');
    await expect(page.getByRole('tab', { name: 'Suites' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    // Unscoped visibility: the seeded suite.
    await expect(page.getByRole('main').getByText('Orders quality').first()).toBeVisible();

    await page.getByRole('tab', { name: 'Members' }).click();
    await expect(page).toHaveURL(/\/admin\/members$/);
    await expect(page.getByRole('main').getByText('dev-bypass@dataq.local').first()).toBeVisible();
  });

  test('the retired /settings URL redirects into the admin settings tab', async ({ page }) => {
    await page.goto('/settings');
    await expect(page).toHaveURL(/\/admin\/settings$/);
    await expect(page.getByRole('button', { name: 'Send test email' })).toBeVisible();
  });

  test('integrations exposes the inbound orchestration webhook config', async ({ page }) => {
    await page.goto('/admin/integrations');
    const webhooks = page
      .locator('.ant-card', { hasText: 'Inbound webhooks (orchestration)' })
      .first();
    await expect(webhooks).toBeVisible();
    // One row per seeded orchestration provider; the ready-to-paste URL lives in a readonly input
    // (getByText can't see input values), ADF's token masked behind the reveal toggle. Scoped to
    // the card: the polling table below names the same providers.
    await expect(webhooks.getByText('Azure Data Factory', { exact: true })).toBeVisible();
    await expect(webhooks.getByText('Apache Airflow', { exact: true })).toBeVisible();
    await expect(webhooks.locator('input[readonly]').first()).toHaveValue(
      /orchestration\/events\//,
    );
    await expect(webhooks.getByRole('button', { name: /Regenerate/ }).first()).toBeVisible();
    await expect(page.getByText('Polling health (10-min fallback)')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Poll all now' })).toBeVisible();
    await expect(page.getByText('Warehouse inventory sync')).toBeVisible();
  });

  test('compliance exposes the audit log and the deployment posture', async ({ page }) => {
    await page.goto('/admin/compliance');
    // `exact`: the data-subject card below also mentions the audit log in prose.
    await expect(page.getByText('Audit log', { exact: true })).toBeVisible();
    await expect(page.getByText('Deployment & data residency')).toBeVisible();
  });

  test('verifies the audit chain on demand, and not before', async ({ page }) => {
    await page.goto('/admin/compliance');
    // The check walks the whole hashed set, so it must not fire on load.
    await expect(page.getByText('Not verified this session')).toBeVisible();

    await page.getByRole('button', { name: 'Verify now' }).click();
    // A seeded stack has hashed rows, so this is 'Intact'; a chain-less one is
    // 'Nothing to verify'. Either is a real answer — 'Not verified' is not.
    await expect(page.getByText(/^(Intact|Nothing to verify|Broken)$/).first()).toBeVisible();
    await expect(page.getByText('Events in chain')).toBeVisible();
  });

  test('answers a data-subject request and gates erasure behind the typed value', async ({
    page,
  }) => {
    await page.goto('/admin/compliance');
    await expect(page.getByText('Data-subject rights (GDPR / CCPA)')).toBeVisible();

    // Both verbs stay disabled until a subject is actually named.
    await expect(page.getByRole('button', { name: 'Export data' })).toBeDisabled();

    const subject = 'nobody-e2e@example.invalid';
    await page.getByPlaceholder('e.g. email').fill('email');
    await page.getByPlaceholder('e.g. alice@example.com').fill(subject);

    await page.getByRole('button', { name: 'Export data' }).click();
    await expect(page.getByText('Export receipt')).toBeVisible();
    // The seed captures no per-column sample rows, so the honest empty answer is
    // the expected one — and it is the one that must not read as a clean bill of
    // health for the warehouse.
    await expect(page.getByText('No captured data matches this subject')).toBeVisible();
    // `.last()`: antd's own dismiss "X" carries aria-label="Close" too, so the
    // footer button is the second match.
    await page.getByRole('button', { name: 'Close' }).last().click();

    // Erasure is only exercised as far as its gate: the seed has no disposable
    // subject, and erasure is irreversible.
    await page.getByRole('button', { name: 'Erase subject' }).click();
    const confirm = page.getByRole('button', { name: 'Erase permanently' });
    await expect(confirm).toBeDisabled();
    await page.getByLabel('Type the subject value to confirm').fill(subject.slice(0, -1));
    await expect(confirm).toBeDisabled();
    await page.getByLabel('Type the subject value to confirm').fill(subject);
    await expect(confirm).toBeEnabled();

    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByText('Erasure receipt')).toBeHidden();
  });

  // Role management (ADR 0033, #742).
  const membersTable = (page: import('@playwright/test').Page) =>
    page
      .getByRole('main')
      .locator('table')
      .filter({ has: page.getByRole('columnheader', { name: 'Role', exact: true }) });

  const memberRow = (page: import('@playwright/test').Page, email: string) =>
    membersTable(page).locator('tr').filter({ hasText: email }).first();

  async function chooseRole(page: import('@playwright/test').Page, role: string) {
    await page
      .locator('.ant-select-dropdown:not(.ant-select-dropdown-hidden)')
      .locator('.ant-select-item-option-content')
      .filter({ hasText: new RegExp(`^${role}$`) })
      .click();
  }

  test('sets the automatic-coverage sensitivity for one check and resets it', async ({
    page,
    request,
  }) => {
    try {
      await setAndResetCoverage(page);
    } finally {
      // Workspace state shared by every spec: put it back even when the test fails part-way.
      await request.delete('/api/v1/admin/coverage');
    }
  });

  async function setAndResetCoverage(page: Page) {
    await page.goto('/admin/settings');
    const card = page.locator('.ant-card', { hasText: 'Sensitivity of automatic checks' });
    await expect(card.getByText('Defaults', { exact: true })).toBeVisible();
    const profile = card.getByTestId('coverage-profile');
    const warn = profile.getByRole('spinbutton', { name: 'Column profile warn deviations' });
    // Not set here: the built-in value shows, read-only, with where it comes from.
    await expect(warn).toBeDisabled();
    await expect(profile.getByText('Built-in default')).toBeVisible();

    await card
      .getByRole('switch', { name: 'Set for the workspace: Column profile thresholds' })
      .click();
    for (const [tier, value] of [
      ['critical', '9'],
      ['fail', '7'],
      ['warn', '5'],
    ]) {
      const input = profile.getByRole('spinbutton', { name: `Column profile ${tier} deviations` });
      await input.fill(value);
      await input.blur();
    }
    await card.getByRole('button', { name: 'Save' }).click();
    await expect(card.getByText('Customised', { exact: true })).toBeVisible();
    // The server's answer, re-read: the other checks still follow the built-in default.
    await page.reload();
    await expect(warn).toHaveValue('5.0');
    await expect(card.getByTestId('coverage-volume').getByText('Built-in default')).toBeVisible();

    await card.getByRole('button', { name: 'Reset to defaults' }).click();
    await expect(card.getByText('Defaults', { exact: true })).toBeVisible();
    await expect(warn).toBeDisabled();
  }

  test('edits a member’s workspace role and reflects the server’s answer', async ({ page }) => {
    await gotoMembers(page);
    // `analyst@dataq.local` — the demo seed's non-admin member
    // (`scripts/demo_data.py`).
    const row = memberRow(page, 'analyst@dataq.local');
    await expect(row).toBeVisible();

    await row.getByRole('combobox').click();
    await chooseRole(page, 'viewer');
    await expect(page.locator('.ant-message').getByText(/is now viewer/i)).toBeVisible();

    // Reload to prove it PERSISTED, rather than merely rendering an optimistic
    // local update — and that the deep link comes back to the same tab.
    await page.reload();
    const reloaded = memberRow(page, 'analyst@dataq.local');
    await expect(reloaded).toContainText('viewer');

    // Put it back, so the spec is re-runnable against a persistent stack.
    await reloaded.getByRole('combobox').click();
    await chooseRole(page, 'member');
    await expect(page.locator('.ant-message').getByText(/is now member/i)).toBeVisible();
  });

  test('refuses to change the dev-bypass identity’s role, with a reason', async ({ page }) => {
    // It is force-written to admin on every request (#741), so accepting the change would 200 and
    // silently revert.
    await gotoMembers(page);
    const row = memberRow(page, 'dev-bypass@dataq.local');
    await expect(row).toBeVisible();

    await row.getByRole('combobox').click();
    await chooseRole(page, 'viewer');
    // The spec is signed in AS dev-bypass, so this is a self-demotion: confirm it first —
    // the server's refusal is what the test is about, not the confirmation step.
    await page.getByRole('dialog').getByRole('button', { name: 'Demote me' }).click();

    await expect(page.locator('.ant-message').getByText(/dev-bypass identity/i)).toBeVisible();
    await expect(row).toContainText('admin');
  });

  // Workspace membership (ADR 0043, #1693).
  const membershipTable = (page: import('@playwright/test').Page) =>
    page
      .getByRole('main')
      .locator('table')
      .filter({ has: page.getByRole('columnheader', { name: 'Source', exact: true }) });

  test('admits a member, shows it pending, then removes it', async ({ page }) => {
    await gotoMembers(page);
    const email = `e2e-${Date.now()}@dataq.local`;

    await page.getByRole('button', { name: 'Add member' }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByPlaceholder('person@example.com').fill(email);
    await dialog.getByRole('button', { name: 'Add', exact: true }).click();

    // Admitted but never signed in — not a failure state, and the table says so.
    const row = membershipTable(page).locator('tr').filter({ hasText: email }).first();
    await expect(row).toBeVisible();
    await expect(row).toContainText('pending first sign-in');

    // Reload proves it PERSISTED, and — the point of this spec — that writing the
    // first managed member did not lock this dev-bypass lane out of its own app.
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Admin', level: 3 })).toBeVisible();
    const reloaded = membershipTable(page).locator('tr').filter({ hasText: email }).first();
    await expect(reloaded).toBeVisible();

    // Put it back, so the spec is re-runnable against a persistent stack.
    await reloaded.getByRole('button', { name: 'Remove' }).click();
    await page.getByRole('button', { name: 'Remove member' }).click();
    await expect(membershipTable(page).locator('tr').filter({ hasText: email })).toHaveCount(0);
  });

  test('the switch-on import is surfaced for review, not left to be discovered', async ({
    page,
  }) => {
    // Self-contained: `fullyParallel` is on outside CI, so this must not depend
    // on the spec above having already turned enforcement on. It performs its
    // own add, which triggers the import when the table is still empty and is
    // harmless when it is not, then removes its own row.
    await gotoMembers(page);
    const email = `e2e-import-${Date.now()}@dataq.local`;
    await page.getByRole('button', { name: 'Add member' }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByPlaceholder('person@example.com').fill(email);
    await dialog.getByRole('button', { name: 'Add', exact: true }).click();

    // The import admitted every existing user provisionally; the banner counts
    // them, and the dev-bypass identity is among the rows awaiting review.
    await expect(page.getByText(/Review \d+ imported member/)).toBeVisible();
    await expect(
      membershipTable(page).locator('tr').filter({ hasText: 'dev-bypass@dataq.local' }).first(),
    ).toContainText('imported');

    const own = membershipTable(page).locator('tr').filter({ hasText: email }).first();
    await own.getByRole('button', { name: 'Remove' }).click();
    await page.getByRole('button', { name: 'Remove member' }).click();
    await expect(membershipTable(page).locator('tr').filter({ hasText: email })).toHaveCount(0);
  });
});

// Workspace-admin suite writes (#1698). Everything here acts on a suite the spec
// creates itself over the API — the seeded suites carry the rest of the E2E lane's
// expectations, and two of these three verbs are irreversible.
test.describe('Admin suite writes', () => {
  const ANALYST = 'analyst@dataq.local';

  async function seedSuite(page: import('@playwright/test').Page) {
    const suiteName = `e2e-admin-writes-${Date.now()}`;
    const connections = await (await page.request.get('/api/v1/connections')).json();
    const datasource = connections.find(
      (c: { type: string }) => !['adf', 'airflow', 'dbt'].includes(c.type),
    );
    expect(datasource, 'the seeded stack has a datasource connection').toBeTruthy();
    const created = await page.request.post('/api/v1/suites', {
      data: { name: suiteName, connection_id: datasource.id },
    });
    expect(created.ok()).toBe(true);
    const suite = await created.json();

    const users = await (await page.request.get('/api/v1/admin/users')).json();
    const analyst = users.find((u: { email: string }) => u.email === ANALYST);
    expect(analyst, 'the demo seed provisions the analyst').toBeTruthy();
    return { suiteId: suite.id as string, suiteName, analystId: analyst.id as string };
  }

  test('revokes a per-suite grant the admin never owned', async ({ page }) => {
    const { suiteId, suiteName, analystId } = await seedSuite(page);
    const shared = await page.request.post(`/api/v1/suites/${suiteId}/shares`, {
      data: { user_id: analystId, permission: 'view' },
    });
    expect(shared.ok()).toBe(true);

    await gotoMembers(page);
    const row = page
      .getByRole('main')
      .locator('tr')
      .filter({ hasText: suiteName })
      .filter({ hasText: ANALYST });
    await expect(row).toBeVisible();

    try {
      await row.getByRole('button', { name: 'Revoke' }).click();
      await page.locator('.ant-popconfirm').getByRole('button', { name: 'Revoke' }).click();
      // The grant gone from the SERVER before the reload (a reload can cancel the request), and
      // the list loaded after it: an absence asserted on a table still loading proves nothing.
      await expect
        .poll(async () => {
          const shares = await (await page.request.get(`/api/v1/suites/${suiteId}/shares`)).json();
          return shares.some((s: { user_id: string }) => s.user_id === analystId);
        })
        .toBe(false);

      await page.reload();
      await expect(page.getByRole('main').locator('tr.ant-table-row').first()).toBeVisible();
      await expect(
        page.getByRole('main').locator('tr').filter({ hasText: suiteName }).filter({
          hasText: ANALYST,
        }),
      ).toHaveCount(0);
    } finally {
      await page.request.delete(`/api/v1/admin/suites/${suiteId}`);
    }
  });

  test('transfers ownership and then deletes the suite behind a typed confirmation', async ({
    page,
  }) => {
    const { suiteId, suiteName } = await seedSuite(page);
    try {
      await page.goto('/admin/suites');
      const row = page.getByRole('main').locator('tr').filter({ hasText: suiteName });
      await expect(row).toBeVisible();

      await row.getByRole('button', { name: 'Transfer' }).click();
      // Keyboard selection: rc-virtual-list parks options off-viewport, so clicking
      // an option by role is flaky in this lane (see notifications.spec.ts). Enter picks
      // the ACTIVE option, which the list marks after the search results render; pressed
      // before that, it picks nothing (Firefox and WebKit, #2766).
      const picker = page.getByRole('dialog').getByRole('combobox');
      await picker.fill('analyst');
      await expect(
        page.locator('.ant-select-item-option-active', { hasText: ANALYST }),
      ).toBeVisible();
      await picker.press('Enter');
      const transfer = page.getByRole('dialog').getByRole('button', { name: 'Transfer' });
      await expect(transfer).toBeEnabled();
      await transfer.click();
      // The modal closes once the transfer has answered; a reload before that can cancel it.
      await expect(page.getByRole('dialog')).toBeHidden();

      await page.reload();
      await expect(
        page.getByRole('main').locator('tr').filter({ hasText: suiteName }),
      ).toContainText(ANALYST);

      // Delete — on the suite this spec created, never a seeded one.
      const afterTransfer = page.getByRole('main').locator('tr').filter({ hasText: suiteName });
      await afterTransfer.getByRole('button', { name: 'Delete' }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog.getByText(/This cannot be undone/)).toBeVisible();
      const confirm = dialog.getByRole('button', { name: 'Delete' });
      await expect(confirm).toBeDisabled();
      await dialog.getByLabel('Suite name confirmation').fill(suiteName);
      await expect(confirm).toBeEnabled();
      await confirm.click();
      // Wait for the delete to answer before reloading (a reload can cancel it), and for the
      // list to load after it: an absence asserted on a table still loading proves nothing.
      await expect(dialog).toBeHidden();
      await expect
        .poll(async () => (await page.request.get(`/api/v1/suites/${suiteId}`)).status())
        .toBe(404);

      await page.reload();
      await expect(page.getByRole('main').locator('tr.ant-table-row').first()).toBeVisible();
      await expect(page.getByRole('main').locator('tr').filter({ hasText: suiteName })).toHaveCount(
        0,
      );
    } finally {
      // A miss before the UI delete must not leave this suite in the shared seeded stack.
      await page.request.delete(`/api/v1/admin/suites/${suiteId}`);
    }
  });
});

// The offboarding pass (#1699). The target is the seed's dedicated offboarding
// fixture — never a role fixture, whose PAT the per-role specs depend on — and
// the suite it owns is one this spec creates and hands to it.
test.describe('Admin offboarding', () => {
  const TARGET = 'offboard-target@dataq.local';
  const HEIR = 'analyst@dataq.local';

  test('hands over the suites, revokes the credentials, and says what it skipped', async ({
    page,
  }) => {
    const users = await (await page.request.get('/api/v1/admin/users')).json();
    const target = users.find((u: { email: string }) => u.email === TARGET);
    expect(target, 'the seed provisions the offboarding fixture').toBeTruthy();

    // Give the target a suite to hand over: created here, then transferred to
    // them, so nothing the rest of the lane relies on is touched.
    const suiteName = `e2e-offboard-${Date.now()}`;
    const connections = await (await page.request.get('/api/v1/connections')).json();
    const datasource = connections.find(
      (c: { type: string }) => !['adf', 'airflow', 'dbt'].includes(c.type),
    );
    const created = await page.request.post('/api/v1/suites', {
      data: { name: suiteName, connection_id: datasource.id },
    });
    expect(created.ok()).toBe(true);
    const suite = await created.json();
    const handover = await page.request.post(`/api/v1/admin/suites/${suite.id}/transfer`, {
      data: { new_owner_user_id: target.id, keep_previous_owner_access: false },
    });
    expect(handover.ok()).toBe(true);
    // A retry must not inherit this attempt's suite: the delete runs whatever happens below.
    const cleanup = async () => {
      await page.request.delete(`/api/v1/admin/suites/${suite.id}`);
    };

    try {
      await gotoMembers(page);
      // The address appears in more than one table (users, membership, grants) —
      // the row that offboards is the one carrying the button.
      const row = page
        .getByRole('main')
        .locator('tr')
        .filter({ has: page.getByRole('button', { name: 'Offboard', exact: true }) })
        .filter({ hasText: TARGET })
        .first();
      await expect(row).toBeVisible();
      await row.getByRole('button', { name: 'Offboard', exact: true }).click();

      const dialog = page.getByRole('dialog');
      await expect(dialog.getByText(suiteName)).toBeVisible();
      const confirm = dialog.getByRole('button', { name: 'Offboard', exact: true });
      await expect(confirm).toBeDisabled();

      // Keyboard selection: rc-virtual-list parks options off-viewport, so clicking
      // an option by role is flaky in this lane (see notifications.spec.ts).
      const picker = dialog.getByRole('combobox');
      await picker.fill('analyst');
      await expect(page.locator('.ant-select-item-option-active', { hasText: HEIR })).toBeVisible();
      await picker.press('Enter');
      await dialog.getByLabel('Confirm email address').fill(TARGET);
      await expect(confirm).toBeEnabled();
      await confirm.click();

      // The receipt states what ran AND what did not — a skipped step must never
      // be silent.
      await expect(dialog.getByText(`${TARGET} has been offboarded`)).toBeVisible();
      await expect(dialog.getByText('Suites transferred')).toBeVisible();
      await expect(dialog.getByText('Tokens revoked')).toBeVisible();

      const after = await (await page.request.get('/api/v1/admin/suites')).json();
      const moved = after.find((s: { id: string }) => s.id === suite.id);
      expect(moved.owner_email).toBe(HEIR);
    } finally {
      await cleanup();
    }
  });
});

// A link inside running text is underlined by the global rule, not only where a class was added,
// so it is not told apart by colour alone (#1673, WCAG 1.4.1).
test('a link in an alert is underlined without a class of its own', async ({ page }) => {
  await page.goto('/admin/settings');
  const link = page.locator('.ant-alert-description a', { hasText: 'Suites' }).first();
  await expect(link).toBeVisible();
  await expect(link).not.toHaveClass(/dq-text-link/);
  await expect(link).toHaveCSS('text-decoration-line', 'underline');
});
