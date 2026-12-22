import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// axe cannot judge these: fills live in SVG and <Progress> strokes, and it silently skips some
// inline-coloured text. So the token VALUES are held to the WCAG ratios directly.
const css = readFileSync(resolve(__dirname, '../../src/styles.css'), 'utf8');

function block(selector: string): Record<string, string> {
  const start = css.indexOf(`${selector} {`);
  if (start < 0) throw new Error(`no ${selector} block in styles.css`);
  const body = css.slice(start, css.indexOf('\n}', start));
  return Object.fromEntries(
    [...body.matchAll(/(--dq-[\w-]+):\s*(#[0-9a-fA-F]{6})\s*;/g)].map((m) => [m[1], m[2]]),
  );
}

const light = block(':root');
const dark = { ...light, ...block(":root[data-theme='dark']") };

function luminance(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const FILLS = ['good', 'warning', 'bad', 'neutral'].map((k) => `--dq-severity-${k}`);
const GRAPHICS = [...FILLS, '--dq-critical', '--dq-error'];
const TEXT = [...FILLS.map((k) => `${k}-text`), '--dq-muted'];

describe.each([
  ['light', light],
  ['dark', dark],
])('%s theme tokens', (_name, vars) => {
  const backgrounds = ['--dq-surface', '--dq-canvas'];

  it.each(GRAPHICS)('%s is 3:1 against every background (WCAG 1.4.11)', (token) => {
    for (const bg of backgrounds) {
      expect(contrast(vars[token], vars[bg]), `${token} on ${bg}`).toBeGreaterThanOrEqual(3);
    }
  });

  it.each(TEXT)('%s is 4.5:1 against every background (WCAG 1.4.3)', (token) => {
    for (const bg of backgrounds) {
      expect(contrast(vars[token], vars[bg]), `${token} on ${bg}`).toBeGreaterThanOrEqual(4.5);
    }
  });
});

describe.each([
  ['light', light],
  ['dark', dark],
])('%s theme count badge', (_name, vars) => {
  it('white count text on --dq-count-bg is 4.5:1 (WCAG 1.4.3)', () => {
    expect(contrast('#ffffff', vars['--dq-count-bg'])).toBeGreaterThanOrEqual(4.5);
  });
});

describe('printing from the dark theme', () => {
  // Paper is white: browsers drop page backgrounds, so dark-theme ink would print faint on it.
  it('declares the dark tokens for the screen only, in one place', () => {
    const dark = ":root[data-theme='dark'] {";
    const at = css.indexOf(dark);
    expect(css.indexOf(dark, at + 1), 'a second dark token block').toBe(-1);
    // The nearest enclosing at-rule before it is `@media screen`, still open where it starts.
    const before = css.slice(0, at);
    const media = before.lastIndexOf('@media');
    expect(before.slice(media)).toMatch(/^@media screen \{/);
    expect(before.slice(media).match(/^\}/m), 'the screen block closed before it').toBeNull();
  });

  it('paints the antd Tag in the report with the token ink too', () => {
    const print = css.slice(css.indexOf('@media print {'));
    expect(print).toMatch(/\.rd-report \.ant-tag \{\s*color: var\(--dq-ink\) !important;/);
  });

  it('paints the report with the token ink and paper, not what antd would give it', () => {
    const print = css.slice(css.indexOf('@media print {'));
    expect(print).toMatch(
      /\.rd-report \{\s*color: var\(--dq-ink\);\s*background: var\(--dq-surface\);/,
    );
  });
});

describe('links in running text', () => {
  // A link told apart from its sentence by colour alone fails WCAG 1.4.1 (#1673).
  const rule = css.slice(
    css.indexOf('.dq-text-link,'),
    css.indexOf('}', css.indexOf('.dq-text-link,')),
  );

  it('underlines a link inside prose containers by default', () => {
    for (const container of [
      '.ant-typography',
      '.ant-form-item-extra',
      '.ant-alert-description',
      'p',
    ]) {
      expect(rule, container).toContain(container);
    }
    // antd's Typography.Link sets text-decoration: none at a higher specificity.
    expect(rule).toContain('text-decoration: underline !important');
  });

  it('leaves standalone links and list items alone', () => {
    expect(rule).toMatch(/a:not\(\.dq-row-link, \.ant-btn, \[role='button'\]/);
    // antd's menus and pagination are list items with links.
    expect(rule).not.toMatch(/\bli\b/);
  });
});
