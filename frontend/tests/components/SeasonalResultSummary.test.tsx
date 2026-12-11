import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { SeasonalResultSummary } from '../../src/components/results/SeasonalResultSummary';

const period = { start: '2026-11-27', end: '2026-11-27', unit: 'day' };

describe('SeasonalResultSummary', () => {
  it('renders nothing for a result that judged no period', () => {
    const { container } = render(<SeasonalResultSummary observed={{ z_score: 1, mean: 3 }} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('gives the expected value, the declared entry and that the calendar changed the verdict', () => {
    render(
      <SeasonalResultSummary
        observed={{
          period,
          z_score: 0.4,
          mean: 5050,
          stddev: 125,
          yearly: { applied: true, level: 1000, index: 5, expected: 5000, years: 2 },
          declared: {
            inside: {
              name: 'Black Friday',
              occurrence: { start: '2026-11-27', end: '2026-11-30' },
              first_year: false,
              banded: true,
            },
            verdict_without: 'fail',
            z_score_without: 12.5,
            verdict_changed: true,
            missing: [],
          },
          history: { observed: 40, backfilled: 300 },
        }}
      />,
    );
    const summary = screen.getByTestId('seasonal-result-summary');
    expect(screen.getByRole('group', { name: 'How this period was judged' })).toContainElement(
      summary,
    );
    expect(summary).toHaveTextContent('Period judged2026-11-27');
    expect(summary).toHaveTextContent('expected 5000 (level 1000 × index 5, from 2 earlier years)');
    expect(summary).toHaveTextContent('inside Black Friday (2026-11-27 – 2026-11-30)');
    expect(summary).toHaveTextContent(
      'changed the verdict: without the calendar it would have been fail (z 12.50)',
    );
    expect(summary).toHaveTextContent('40 measured by runs, 300 seeded from the table');
  });

  it('says why the yearly comparison was not applied, and a first-year unbanded rise', () => {
    render(
      <SeasonalResultSummary
        observed={{
          period: { start: '2026-11-23', end: '2026-11-29', unit: 'week' },
          yearly: { applied: false, reason: 'no_earlier_year' },
          declared: {
            inside: { name: 'Launch', first_year: true, banded: false },
            verdict_changed: false,
            missing: ['x'],
          },
        }}
      />,
    );
    expect(screen.getByText('2026-11-23 – 2026-11-29')).toBeInTheDocument();
    expect(
      screen.getByText(
        'not applied: no earlier year in the history; scored against the recent window',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'inside Launch; its first occurrence in the history, so a rise was not banded',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText('did not change the verdict')).toBeInTheDocument();
    expect(screen.getByText('1 attached entry is no longer on the calendar')).toBeInTheDocument();
  });

  it('says a period outside every attached entry is outside', () => {
    render(
      <SeasonalResultSummary
        observed={{ period, declared: { inside: null, verdict_changed: false, missing: [] } }}
      />,
    );
    expect(screen.getByText('outside every attached entry')).toBeInTheDocument();
  });

  it('explains a whole-table yearly run with no period: its day, the run basis and the daily history', () => {
    render(
      <SeasonalResultSummary
        observed={{
          target_metric: 'row_count',
          value: 2400,
          z_score: 0.5,
          mean: 2350,
          stddev: 100,
          yearly: {
            applied: true,
            level: 980,
            index: 2.4,
            expected: 2350,
            years: 2,
            basis: 'runs',
          },
          daily: { timezone: 'Europe/Berlin', day: '2026-11-27', days: 400, first: '2025-10-01' },
          declared: {
            inside: { name: 'Black Friday', first_year: false, banded: true },
            verdict_changed: false,
            missing: [],
          },
        }}
      />,
    );
    const summary = screen.getByTestId('seasonal-result-summary');
    expect(screen.getByRole('group', { name: 'How this run was judged' })).toContainElement(
      summary,
    );
    expect(summary).not.toHaveTextContent('Period judged');
    expect(summary).toHaveTextContent('Day judged2026-11-27 (Europe/Berlin)');
    expect(summary).toHaveTextContent(
      'expected 2350 (level 980 × index 2.40, from 2 earlier years); the level is the mean of the recent runs, each divided by its own day’s index',
    );
    expect(summary).toHaveTextContent('2350 ± 100 (z 0.50)');
    expect(summary).toHaveTextContent('400 closed days from 2025-10-01');
    expect(summary).toHaveTextContent('inside Black Friday');
    expect(summary).not.toHaveTextContent('seeded from the table');
  });

  it('says why yearly did not apply to a whole-table run and that its daily history waits a year', () => {
    render(
      <SeasonalResultSummary
        observed={{
          target_metric: 'freshness_age_hours',
          value: 2,
          yearly: { applied: false, reason: 'no_earlier_year' },
          daily: { timezone: 'UTC', days: 0, first: null },
        }}
      />,
    );
    expect(
      screen.getByText(
        'not applied: no earlier year in the history; scored against the recent runs as they stand',
      ),
    ).toBeInTheDocument();
    // A result stored before the run recorded its day.
    expect(screen.getByText('not recorded (UTC)')).toBeInTheDocument();
    expect(screen.getByText(/no closed day yet; it cannot be seeded/)).toBeInTheDocument();
  });

  it('renders nothing for a whole-table result scored without yearly', () => {
    const { container } = render(
      <SeasonalResultSummary observed={{ target_metric: 'row_count', value: 3, mean: 2 }} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
