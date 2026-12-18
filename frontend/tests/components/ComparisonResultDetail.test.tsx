import { render, screen, within } from '@testing-library/react';
import { App } from 'antd';
import { describe, expect, it, vi } from 'vitest';

import { downloadComparisonReport, type Result } from '../../src/api/runs';
import { ComparisonResultDetail } from '../../src/components/results/ComparisonResultDetail';
import { setupUser } from '../support/user';

vi.mock('../../src/api/runs', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/runs')>();
  return { ...actual, downloadComparisonReport: vi.fn().mockResolvedValue(undefined) };
});

const result: Result = {
  id: 'r1',
  check_id: 'chk1',
  status: 'fail',
  metric_value: 75,
  duration_ms: null,
  observed_value: {
    source_rows: 3,
    target_rows: 3,
    matched: 1,
    mismatched: 1,
    additional_in_source: 1,
    additional_in_target: 1,
    mismatch_percent: 75.0,
  },
  expected_value: null,
  sample_failures: {
    mismatched: [{ order_id: '3', amount_src: '30', amount_tgt: '31' }],
    additional_in_source: [{ order_id: '1', amount_src: '10' }],
  },
  redaction: 'none',
  redacted_columns: [],
};

describe('ComparisonResultDetail', () => {
  it('renders bucket counts, sample tables, and download actions', async () => {
    render(
      <App>
        <ComparisonResultDetail runId="run1" result={result} />
      </App>,
    );
    expect(screen.getByText('Mismatch %')).toBeInTheDocument();
    // JSON numbers render via String() — 75.0 arrives as 75.
    expect(screen.getAllByText('75').length).toBeGreaterThan(0);
    expect(screen.getByText('Mismatched (sample)')).toBeInTheDocument();
    expect(screen.getByText('Only in source (sample)')).toBeInTheDocument();
    // Sample cells render (suffixed column headers appear once per bucket table).
    expect(screen.getAllByText('amount_src').length).toBeGreaterThan(0);
    expect(screen.getByText('31')).toBeInTheDocument();

    await setupUser().click(screen.getByRole('button', { name: /CSV report/ }));
    expect(vi.mocked(downloadComparisonReport)).toHaveBeenCalledWith('run1', 'r1', 'csv');
    await setupUser().click(screen.getByRole('button', { name: /XLSX report/ }));
    expect(vi.mocked(downloadComparisonReport)).toHaveBeenCalledWith('run1', 'r1', 'xlsx');
  });

  it('lists which columns were compared and which were not', () => {
    render(
      <App>
        <ComparisonResultDetail
          runId="run1"
          result={{
            ...result,
            observed_value: {
              ...result.observed_value,
              columns_compared: ['amount'],
              columns_only_in_source: ['legacy_flag'],
              columns_only_in_target: [],
              columns_not_compared: ['channel', 'store_id'],
            },
          }}
        />
      </App>,
    );
    const schema = within(screen.getByTestId('comparison-schema'));
    expect(schema.getByText('amount')).toBeInTheDocument();
    expect(schema.getByText('legacy_flag')).toBeInTheDocument();
    expect(schema.getByText('On both sides, not compared')).toBeInTheDocument();
    expect(schema.getByText('channel, store_id')).toBeInTheDocument();
    // An empty side is left out rather than shown blank.
    expect(schema.queryByText('Only in target')).not.toBeInTheDocument();
  });

  it('shows no Columns section for a result without a schema diff', () => {
    render(
      <App>
        <ComparisonResultDetail runId="run1" result={result} />
      </App>,
    );
    expect(screen.queryByTestId('comparison-schema')).not.toBeInTheDocument();
  });

  it('renders no sample tables for a fully reconciled result', () => {
    render(
      <App>
        <ComparisonResultDetail
          runId="run1"
          result={{ ...result, sample_failures: null, observed_value: { matched: 5 } }}
        />
      </App>,
    );
    expect(screen.getByText('Matched')).toBeInTheDocument();
    expect(screen.queryByText('Mismatched (sample)')).not.toBeInTheDocument();
  });

  it('explains a suppressed sample instead of reading like a clean reconciliation (#1880 review)', () => {
    // Counts show real mismatches, but redaction is zero_sample — without the
    // note, this is indistinguishable from the "fully reconciled" case above.
    render(
      <App>
        <ComparisonResultDetail
          runId="run1"
          result={{ ...result, sample_failures: null, redaction: 'zero_sample' }}
        />
      </App>,
    );
    expect(screen.getByTestId('comparison-zero-sample-note')).toBeInTheDocument();
    expect(screen.queryByText('Mismatched (sample)')).not.toBeInTheDocument();
  });

  it('omits the zero-sample note for a genuinely reconciled result', () => {
    render(
      <App>
        <ComparisonResultDetail
          runId="run1"
          result={{ ...result, sample_failures: null, observed_value: { matched: 5 } }}
        />
      </App>,
    );
    expect(screen.queryByTestId('comparison-zero-sample-note')).not.toBeInTheDocument();
  });
});

describe('ComparisonResultDetail — columns grain (#799)', () => {
  it('renders value-grain counters and the per-column breakdown', () => {
    render(
      <App>
        <ComparisonResultDetail
          runId="run1"
          result={{
            ...result,
            observed_value: {
              source_rows: 3,
              target_rows: 3,
              matched_values: 4,
              mismatched_values: 1,
              additional_in_source_values: 1,
              additional_in_target_values: 0,
              mismatch_percent: 33.3333,
              per_column: {
                amount: {
                  matched: 2,
                  mismatched: 1,
                  additional_in_source: 0,
                  additional_in_target: 0,
                },
                status: {
                  matched: 2,
                  mismatched: 0,
                  additional_in_source: 1,
                  additional_in_target: 0,
                },
              },
            },
            sample_failures: {
              mismatched: [{ order_id: '3', amount_src: '30', amount_tgt: '31' }],
            },
          }}
        />
      </App>,
    );
    expect(screen.getByText('Mismatched values')).toBeInTheDocument();
    expect(screen.getByTestId('comparison-per-column')).toBeInTheDocument();
    expect(screen.getByText('amount')).toBeInTheDocument();
    expect(screen.getByText('status')).toBeInTheDocument();
  });
});
