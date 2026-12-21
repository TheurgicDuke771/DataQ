import { expect, heard, open, record, steps, test } from './support';

// What NVDA, VoiceOver and Orca say on a few DataQ screens that the static demo also has. The
// transcripts are the evidence for the conformance report; the assertions are only the few that
// hold across all three readers' wording.

test.use({ screenReaderStartOptions: { capture: true } });

// Landmarks and headings are walked in separate tests, each from a freshly loaded page: a second
// walk in the same test needs the reader to find the reloaded page again, which Orca in Chromium
// and VoiceOver in WebKit get wrong, and NVDA's cursor is left past the title by the first walk.
for (const [name, path] of [
  ['dashboard', '/'],
  ['suites', '/suites'],
  ['admin-settings', '/admin/settings'],
] as const) {
  test(`${name}: landmarks`, async ({ page, screenReader, browserName }) => {
    // Orca's next-landmark command in Firefox re-reads the banner and never moves on, while the
    // same page in Chromium walks banner, complementary, main: a reader and browser limit.
    test.fail(
      process.platform === 'linux' && browserName === 'firefox',
      'Orca landmark navigation in Firefox stays on the banner',
    );
    await open(page, path);
    await screenReader.navigateToWebContent();
    const landmarks = await steps(screenReader, () => screenReader.nextLandmark(), 4);
    record(`${name}-landmarks`, { landmarks });
    expect(landmarks.join(' '), 'the main landmark is announced').toMatch(/\bmain\b/i);
  });

  test(`${name}: headings`, async ({ page, screenReader }) => {
    await open(page, path);
    await screenReader.navigateToWebContent();
    const headings = await steps(screenReader, () => screenReader.nextHeading(), 6);
    record(`${name}-headings`, { headings });
    // "Heading not found" is not a heading: match each reader's announcement of a real one.
    expect(headings.join(' '), 'a heading is reachable').toMatch(
      /heading(,| level)? .*?\d|heading \d|level \d/i,
    );
  });
}

test('a dialog is announced by name when it opens', async ({ page, screenReader }) => {
  await open(page, '/admin/settings');
  await screenReader.navigateToWebContent();
  // The reader presses the keys: Orca follows real key events, not focus moved by script.
  await page.getByRole('button', { name: /New channel/ }).focus();
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Enter');
  await expect(page.getByRole('dialog', { name: 'New channel' })).toBeVisible();
  // NVDA reads "New channel, dialog" and the field; Orca the dialog's text; VoiceOver in Firefox
  // only the field, and in Chromium that its cursor is "inside of a dialog".
  const inside = /Channel name|inside of a dialog/;
  const said = await heard(screenReader, inside);
  record('dialog', { said });
  expect(said.join(' '), 'focus is announced inside the dialog').toMatch(inside);
});

test('a field in error is announced with its error', async ({ page, screenReader }) => {
  await open(page, '/suites/new');
  await screenReader.navigateToWebContent();
  await page.getByRole('button', { name: /Create & add checks/ }).click();
  await expect(page.getByLabel('Name')).toHaveAttribute('aria-invalid', 'true');
  await page.getByLabel('Name').focus();
  await screenReader.press('Shift+Tab');
  await screenReader.clearSpokenPhraseLog();
  await screenReader.press('Tab');
  const said = await heard(screenReader, /Please enter Name/);
  record('field-error', { said });
  expect(said.join(' '), 'the error is announced').toMatch(/Please enter Name/);
});
