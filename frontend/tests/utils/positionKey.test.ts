import { describe, expect, it } from 'vitest';

import { positionKey } from '../../src/utils/positionKey';

describe('positionKey', () => {
  it('keys each row by its position, after the prefix', () => {
    const rows = [{ a: 1 }, { a: 1 }, { a: 2 }];
    const key = positionKey(rows, 'missing-');
    expect(rows.map(key)).toEqual(['missing-0', 'missing-1', 'missing-2']);
  });

  it('takes one argument, so antd does not warn about the deprecated index', () => {
    expect(positionKey([{}]).length).toBe(1);
  });
});
