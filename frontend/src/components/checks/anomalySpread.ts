/**
 * The least spread a run is scored against (`AnomalyParams.spread_floor_at` in monitors.py): a
 * percent of the mean for counts and sums, hours for freshness age, none for the column profile.
 */
export function spreadFloor(config: Record<string, unknown> | undefined, mean: number): number {
  // The defaults are monitors.py's SPREAD_FLOOR_PCT_DEFAULT and SPREAD_FLOOR_HOURS_DEFAULT.
  const set = (key: string, fallback: number): number => {
    const value = config?.[key];
    return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
  };
  const metric = config?.target_metric;
  if (metric === 'freshness_age_hours') return set('spread_floor_hours', 0.25);
  if (metric === 'row_count' || metric === 'period_row_count' || metric === 'period_sum') {
    return (set('spread_floor_pct', 0.2) / 100) * Math.abs(mean);
  }
  return 0;
}
