import { orcaKeyCodeCommands, voiceOverKeyCodeCommands } from '@guidepup/guidepup';
import { screenReaderTest as test } from '@guidepup/playwright';
import { expect, type Page } from '@playwright/test';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

// Shared by the real-screen-reader specs. SR_BASE_URL is the app's root: the built static demo
// (the default) or a full stack; SR_FULL_STACK=1 says a real API is behind it.

export { test, expect };
export const base = new URL(process.env.SR_BASE_URL ?? 'http://127.0.0.1:4173/DataQ/demo/');
export const fullStack = process.env.SR_FULL_STACK === '1';
const reader = { win32: 'nvda', darwin: 'voiceover', linux: 'orca' }[process.platform as string];

export type Reader = Parameters<Parameters<typeof test>[2]>[0]['screenReader'];

export const url = (path: string): string => new URL(path.replace(/^\//, ''), base).toString();

export async function open(page: Page, path: string): Promise<void> {
  await page.goto(url(path), { waitUntil: 'load' });
  await expect(page.getByRole('main')).toBeVisible();
  await page.waitForLoadState('networkidle');
}

/** Reloads `path` and puts the reader back at the top of the page for a second walk. Finding
 *  the browser again misfires after a reload: Orca's title check in Chromium Alt+Tabs away from
 *  it, and VoiceOver's Item Chooser in WebKit no longer lists "web content". Their window still
 *  has focus, so they only move to the top of the page; NVDA goes the whole way round. */
export async function reopen(page: Page, screenReader: Reader, path: string): Promise<void> {
  await open(page, path);
  if (reader === 'nvda') return screenReader.navigateToWebContent();
  await page.locator('body').focus();
  await screenReader.perform(
    reader === 'orca'
      ? orcaKeyCodeCommands.CaretNavigator.StartOfFile
      : voiceOverKeyCodeCommands.moveToAreaTop,
  );
}

/** Writes a transcript to test-results/screen-readers/<project>/spoken/<reader>-<browser>-<name>.json. */
export function record(name: string, transcript: Record<string, string[]>): void {
  const { project } = test.info();
  const out = join(project.outputDir, 'spoken');
  mkdirSync(out, { recursive: true });
  const file = `${reader}-${project.name}-${name}.json`;
  writeFileSync(join(out, file), JSON.stringify(transcript, null, 2));
}

/** What the reader says on each of `n` repeats of a command. */
export async function steps(screenReader: Reader, command: () => Promise<void>, n: number) {
  const said: string[] = [];
  for (let i = 0; i < n; i++) {
    await screenReader.clearSpokenPhraseLog();
    await command();
    said.push((await screenReader.spokenPhraseLog()).join(' | '));
  }
  return said;
}

/**
 * What the reader says after focus moves: its own announcement, and if that does not match
 * yet, what it says on one step forward.
 */
export async function heard(screenReader: Reader, expected: RegExp): Promise<string[]> {
  const said = async () => (await screenReader.spokenPhraseLog()).join(' | ');
  await expect
    .poll(said, { timeout: 5_000 })
    .toMatch(expected)
    .catch(() => undefined);
  if (!expected.test(await said())) await screenReader.next();
  return screenReader.spokenPhraseLog();
}

/** Everything the reader says within `ms`, for announcements that arrive on their own. */
export async function listen(screenReader: Reader, ms: number): Promise<string[]> {
  await new Promise((resolve) => setTimeout(resolve, ms));
  return [...(await screenReader.spokenPhraseLog())];
}
