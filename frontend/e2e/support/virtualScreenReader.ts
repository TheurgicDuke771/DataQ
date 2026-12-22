import type { Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

// The Virtual Screen Reader's browser bundle, loaded into the page as a module. It is one
// self-contained file whose only export statement names `virtual`; the page reaches it as
// `window.dqVirtual`.
type Virtual = {
  start(options: { container: Element }): Promise<void>;
  stop(): Promise<void>;
  perform(command: unknown): Promise<void>;
  commands: Record<string, unknown>;
  lastSpokenPhrase(): Promise<string>;
  spokenPhraseLog(): Promise<string[]>;
};
declare global {
  interface Window {
    dqVirtual: Virtual;
  }
}
const bundle = (() => {
  const path = createRequire(import.meta.url).resolve('@guidepup/virtual-screen-reader/browser.js');
  const source = readFileSync(path, 'utf8');
  const exports = source.match(/export\{([^}]*)\}/);
  const local = exports?.[1]
    .split(',')
    .map((part) => part.trim().split(/\s+as\s+/))
    .find(([, name]) => name === 'virtual')?.[0];
  if (!exports || !local)
    throw new Error('the Virtual Screen Reader bundle no longer exports `virtual`');
  return `${source.replace(exports[0], '')}\nwindow.dqVirtual = ${local};`;
})();

/** Start the virtual screen reader on the page's body. */
export async function startScreenReader(page: Page): Promise<void> {
  await page.addScriptTag({ type: 'module', content: bundle });
  await page.waitForFunction(() => 'dqVirtual' in window);
  await page.evaluate(() => window.dqVirtual.start({ container: document.body }));
}

export async function stopScreenReader(page: Page): Promise<void> {
  await page.evaluate(() => window.dqVirtual.stop());
}

/** Run a command until the spoken phrase stops changing; every phrase on the way. */
export async function walk(page: Page, command: string, max = 60): Promise<string[]> {
  return page.evaluate(
    async ({ command, max }) => {
      const v = window.dqVirtual;
      const out: string[] = [];
      for (let i = 0; i < max; i++) {
        await v.perform(v.commands[command]);
        const phrase: string = await v.lastSpokenPhrase();
        if (out.includes(phrase)) break;
        out.push(phrase);
      }
      return out;
    },
    { command, max },
  );
}

export async function spoken(page: Page): Promise<string[]> {
  return page.evaluate(() => window.dqVirtual.spokenPhraseLog());
}
