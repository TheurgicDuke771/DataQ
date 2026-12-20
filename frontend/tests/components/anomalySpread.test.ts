import { describe, expect, it } from 'vitest';

import { spreadFloor } from '../../src/components/checks/anomalySpread';

describe('spreadFloor', () => {
  it('is 0.2% of the mean for counts and sums by default, or the check’s own percent', () => {
    expect(spreadFloor({ target_metric: 'row_count' }, 68_000)).toBeCloseTo(136);
    expect(spreadFloor({ target_metric: 'period_sum' }, -500)).toBeCloseTo(1);
    expect(spreadFloor({ target_metric: 'period_row_count', spread_floor_pct: 5 }, 200)).toBe(10);
    expect(spreadFloor({ target_metric: 'row_count', spread_floor_pct: 0 }, 200)).toBe(0);
  });

  it('is hours for freshness age, and none for the column profile or a missing config', () => {
    expect(spreadFloor({ target_metric: 'freshness_age_hours' }, 30)).toBe(0.25);
    expect(
      spreadFloor({ target_metric: 'freshness_age_hours', spread_floor_hours: 0.25 }, 30),
    ).toBe(0.25);
    expect(spreadFloor({ target_metric: 'column_profile' }, 100)).toBe(0);
    expect(spreadFloor(undefined, 100)).toBe(0);
  });
});
