import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { theme } from 'antd';
import { describe, expect, it } from 'vitest';

import { getAppTheme } from '../../src/theme';

// A text field, select or date picker is identified by its border alone, so the border holds
// 3:1 (WCAG 1.4.11) against the field's own fill and against each surface a field sits on.
const css = readFileSync(resolve(__dirname, '../../src/styles.css'), 'utf8');
const hex = (selector: string, name: string): string => {
  const start = css.indexOf(`${selector} {`);
  const body = css.slice(start, css.indexOf('\n}', start));
  const m = body.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})`));
  if (!m) throw new Error(`${name} not in ${selector}`);
  return m[1];
};

function luminance(color: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(color.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const contrast = (a: string, b: string): number => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};
/** antd hands colours back as #rrggbb or rgb(); the field fill is opaque. */
const toHex = (color: string): string => {
  const rgb = color.match(/^rgba?\((\d+),\s*(\d+),\s*(\d+)/);
  if (!rgb) return color.slice(0, 7);
  return `#${rgb
    .slice(1, 4)
    .map((n) => Number(n).toString(16).padStart(2, '0'))
    .join('')}`;
};

describe.each([
  ['light', ':root'],
  ['dark', ":root[data-theme='dark']"],
] as const)('%s theme field border', (mode, selector) => {
  const token = theme.getDesignToken(getAppTheme(mode));
  const border = toHex(token.colorBorder);
  const surroundings = {
    'the field fill': toHex(token.colorBgContainer),
    '--dq-surface': hex(selector, '--dq-surface'),
    '--dq-canvas': hex(selector, '--dq-canvas'),
  };

  it.each(Object.entries(surroundings))('is 3:1 against %s', (_name, background) => {
    expect(contrast(border, background)).toBeGreaterThanOrEqual(3);
  });
});
