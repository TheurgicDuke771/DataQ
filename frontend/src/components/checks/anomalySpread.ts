/**
 * The least spread a run is scored against (`AnomalyParams.spread_floor_at` in monitors.py): a
 * percent of the mean for counts and sums, hours for freshness age, none for the column profile.
 */
export function spreadFloor(config: Record<string, unknown> | undefined, mean: number): number {
  const set = (key: string): number => {
    const value = config?.[key];
    return typeof value === 'number' && Number.isFinite(value) ? value : 1;
  };
  const metric = config?.target_metric;
  if (metric === 'freshness_age_hours') return set('spread_floor_hours');
  if (metric === 'row_count' || metric === 'period_row_count' || metric === 'period_sum') {
    return (set('spread_floor_pct') / 100) * Math.abs(mean);
  }
  return 0;
}
