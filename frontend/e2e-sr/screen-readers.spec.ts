import { screenReaderTest as test } from '@guidepup/playwright';
import { expect, type Page } from '@playwright/test';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

// What NVDA, VoiceOver and Orca say on a few DataQ screens. The transcripts are the evidence
// for the conformance report and are written to test-results/screen-readers/spoken/; the
// assertions are only the few that hold across all three readers' wording.
//
// SR_BASE_URL is the app's root: the built static demo (the default) or a full stack.

const base = new URL(process.env.SR_BASE_URL ?? 'http://127.0.0.1:4173/DataQ/demo/');
const reader = { win32: 'nvda', darwin: 'voiceover', linux: 'orca' }[process.platform as string];

test.use({ screenReaderStartOptions: { capture: true } });

type Reader = Parameters<Parameters<typeof test>[2]>[0]['screenReader'];

async function open(page: Page, path: string): Promise<void> {
  await page.goto(new URL(path.replace(/^\//, ''), base).toString(), { waitUntil: 'load' });
  await expect(page.getByRole('main')).toBeVisible();
  await page.waitForLoadState('networkidle');
}

function record(name: string, transcript: Record<string, string[]>): void {
  const out = join(test.info().project.outputDir, 'spoken');
  mkdirSync(out, { recursive: true });
  writeFileSync(join(out, `${reader}-${name}.json`), JSON.stringify(transcript, null, 2));
}

async function steps(screenReader: Reader, command: () => Promise<void>, n: number) {
  const said: string[] = [];
  for (let i = 0; i < n; i++) {
    await screenReader.clearSpokenPhraseLog();
    await command();
    said.push((await screenReader.spokenPhraseLog()).join(' | '));
  }
  return said;
}

// What the reader says after focus moves: its own announcement, and if that does not match
// yet, what it says on one step forward.
async function heard(screenReader: Reader, expected: RegExp): Promise<string[]> {
  const said = async () => (await screenReader.spokenPhraseLog()).join(' | ');
  await expect
    .poll(said, { timeout: 5_000 })
    .toMatch(expected)
    .catch(() => undefined);
  if (!expected.test(await said())) await screenReader.next();
  return screenReader.spokenPhraseLog();
}

for (const [name, path] of [
  ['dashboard', '/'],
  ['suites', '/suites'],
  ['admin-settings', '/admin/settings'],
] as const) {
  test(`${name}: landmarks and headings`, async ({ page, screenReader }) => {
    await open(page, path);
    await screenReader.navigateToWebContent();
    const landmarks = await steps(screenReader, () => screenReader.nextLandmark(), 4);
    const headings = await steps(screenReader, () => screenReader.nextHeading(), 6);
    record(name, { landmarks, headings });
    expect(landmarks.join(' '), 'the main landmark is announced').toMatch(/\bmain\b/i);
    expect(headings.join(' '), 'a heading is reachable').toMatch(/heading/i);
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
  const said = await heard(screenReader, /New channel/);
  record('dialog', { said });
  expect(said.join(' '), 'the dialog name is announced').toMatch(/New channel/);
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
