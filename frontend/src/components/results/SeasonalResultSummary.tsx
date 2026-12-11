import { Descriptions } from 'antd';
import { useId } from 'react';

import { yearlyReasonLabel } from '../checks/seasonalTrendData';

type Obj = Record<string, unknown>;

const obj = (v: unknown): Obj | null =>
  v !== null && typeof v === 'object' && !Array.isArray(v) ? (v as Obj) : null;
const num = (v: unknown): number | null => (typeof v === 'number' ? v : null);
const str = (v: unknown): string | null => (typeof v === 'string' ? v : null);

function fmt(v: number | null): string {
  return v === null ? '—' : Number.isInteger(v) ? String(v) : v.toFixed(2);
}

/**
 * What a seasonal anomaly result was judged on: a per-period result's period, or a whole-table
 * yearly result's day and daily history; the yearly comparison (or why it did not apply), the
 * declared calendar entry it fell inside, and whether the calendar changed the verdict. Renders
 * nothing for any other result.
 */
export function SeasonalResultSummary({ observed }: { observed: unknown }) {
  const titleId = useId();
  const v = obj(observed);
  const period = obj(v?.period);
  const yearly = obj(v?.yearly);
  // A whole-table metric has no period: its yearly comparison is what there is to explain.
  if (!v || (!period && !yearly)) return null;
  const daily = period ? null : obj(v.daily);
  const declared = obj(v.declared);
  const inside = obj(declared?.inside);
  const history = obj(v.history);
  const runs = !period;

  const items: { key: string; label: string; children: string }[] = [];
  if (period) {
    const start = str(period.start);
    const end = str(period.end);
    items.push({
      key: 'period',
      label: 'Period judged',
      children: start && end && start !== end ? `${start} – ${end}` : (start ?? '—'),
    });
  } else if (daily) {
    const zone = str(daily.timezone);
    items.push({
      key: 'day',
      label: 'Day judged',
      children: `${str(daily.day) ?? 'not recorded'}${zone ? ` (${zone})` : ''}`,
    });
  }
  if (yearly) {
    const applied = yearly.applied === true;
    const expected = `expected ${fmt(num(yearly.expected))} (level ${fmt(num(yearly.level))} × index ${fmt(num(yearly.index))}, from ${fmt(num(yearly.years))} earlier year${num(yearly.years) === 1 ? '' : 's'})`;
    items.push({
      key: 'yearly',
      label: 'Yearly comparison',
      children: applied
        ? runs
          ? `${expected}; the level is the mean of the recent runs, each divided by its own day’s index`
          : expected
        : `not applied: ${yearlyReasonLabel(str(yearly.reason))}; scored against the recent ${runs ? 'runs as they stand' : 'window'}`,
    });
  }
  if (num(v.mean) !== null && num(v.stddev) !== null) {
    items.push({
      key: 'band',
      label: 'Scored against',
      children: `${fmt(num(v.mean))} ± ${fmt(num(v.stddev))} (z ${fmt(num(v.z_score))})`,
    });
  }
  if (declared) {
    const occurrence = obj(inside?.occurrence);
    items.push({
      key: 'declared',
      label: 'Declared period',
      children: inside
        ? `inside ${str(inside.name) ?? 'an attached entry'}${occurrence ? ` (${str(occurrence.start)} – ${str(occurrence.end)})` : ''}${inside.first_year === true ? '; its first occurrence in the history' : ''}${inside.banded === false ? ', so a rise was not banded' : ''}`
        : 'outside every attached entry',
    });
    const changed = declared.verdict_changed;
    items.push({
      key: 'verdict',
      label: 'Calendar effect',
      children:
        changed === true
          ? `changed the verdict: without the calendar it would have been ${str(declared.verdict_without) ?? 'unbanded'} (z ${fmt(num(declared.z_score_without))})`
          : 'did not change the verdict',
    });
    const missing = Array.isArray(declared.missing) ? declared.missing.length : 0;
    if (missing > 0) {
      items.push({
        key: 'missing',
        label: 'Missing entries',
        children: `${missing} attached entr${missing === 1 ? 'y is' : 'ies are'} no longer on the calendar`,
      });
    }
  }
  if (history) {
    items.push({
      key: 'history',
      label: 'History behind it',
      children: `${fmt(num(history.observed))} measured by runs, ${fmt(num(history.backfilled))} seeded from the table`,
    });
  }
  if (daily) {
    const days = num(daily.days);
    const first = str(daily.first);
    items.push({
      key: 'daily',
      label: 'Daily history',
      children:
        days !== null && days > 0
          ? `${fmt(days)} closed day${days === 1 ? '' : 's'} from ${first ?? '—'}, one value a day (the median of its runs), used only for the yearly index`
          : 'no closed day yet; it cannot be seeded from the table, so a yearly comparison comes a year after yearly seasonality was switched on',
    });
  }

  return (
    <div role="group" aria-labelledby={titleId}>
      <Descriptions
        size="small"
        column={1}
        bordered
        title={
          <span id={titleId}>
            {period ? 'How this period was judged' : 'How this run was judged'}
          </span>
        }
        items={items}
        data-testid="seasonal-result-summary"
      />
    </div>
  );
}
