import { render, screen, waitFor, within } from '@testing-library/react';
import { Link, MemoryRouter, Route, Routes, useParams } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { getIncident, type Incident, listIncidents } from '../../src/api/incidents';
import { getRun, listRuns, type Run, type RunDetail as RunDetailType } from '../../src/api/runs';
import { type Check, type Suite, getSuite, listChecks } from '../../src/api/suites';
import { RunDetail } from '../../src/pages/RunDetail';
import { downloadCsv, downloadJson } from '../../src/utils/download';
import { setupUser } from '../support/user';

vi.mock('../../src/api/runs', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/runs')>();
  return { ...actual, getRun: vi.fn(), listRuns: vi.fn() };
});

vi.mock('../../src/api/suites', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/suites')>();
  return { ...actual, getSuite: vi.fn(), listChecks: vi.fn() };
});

vi.mock('../../src/api/incidents', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/incidents')>();
  return {
    ...actual,
    listIncidents: vi.fn(),
    getIncident: vi.fn(),
    getIncidentNarrative: vi.fn().mockResolvedValue({
      narrative: null,
      invocation_id: null,
      generated_at: null,
      withheld_reason: null,
    }),
  };
});

vi.mock('../../src/utils/download', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/utils/download')>();
  return { ...actual, downloadCsv: vi.fn(), downloadJson: vi.fn() };
});

const mockGetRun = vi.mocked(getRun);
const mockListRuns = vi.mocked(listRuns);
const mockGetSuite = vi.mocked(getSuite);
const mockListChecks = vi.mocked(listChecks);
const mockListIncidents = vi.mocked(listIncidents);
const mockGetIncident = vi.mocked(getIncident);

const suite: Suite = {
  id: 's1',
  name: 'Orders quality',
  description: null,
  connection_id: 'c1',
  target: { table: 'ORDERS' },
  created_by: 'u1',
};

const check: Check = {
  id: 'chk1',
  suite_id: 's1',
  name: 'order_id not null',
  kind: 'expectation',
  expectation_type: 'expect_column_values_to_not_be_null',
  config: { column: 'order_id' },
  warn_threshold: null,
  fail_threshold: null,
  critical_threshold: null,
  alert_snoozed_until: null,
};

const runDetail: RunDetailType = {
  id: 'r1',
  suite_id: 's1',
  status: 'succeeded',
  triggered_by: 'manual:u1',
  started_at: '2026-06-11T00:00:00Z',
  finished_at: '2026-06-11T00:00:12Z',
  created_at: '2026-06-11T00:00:00Z',
  checks_total: 1,
  checks_passed: 0,
  worst_severity: 'warn',
  failure_reason: null,
  results: [
    {
      id: 'res1',
      check_id: 'chk1',
      status: 'warn',
      metric_value: 2,
      duration_ms: null,
      observed_value: { unexpected_percent: 2 },
      expected_value: null,
      // Redacted at the API boundary (#226): counts kept, cell values masked.
      sample_failures: {
        unexpected_count: 2,
        unexpected_percent: 2,
        partial_unexpected_list: [{ order_id: '<redacted>' }, { order_id: '<redacted>' }],
      },
      // Every column masked (#424) — the base fixture's sample above.
      redaction: 'full',
      redacted_columns: ['order_id'],
    },
  ],
};

/** Stands in for the comparison page: shows which pair the menu navigated to, in order. */
function CompareProbe() {
  const { runId, otherRunId } = useParams();
  return <div>{`compare ${runId} → ${otherRunId}`}</div>;
}

function renderAt(runId: string) {
  return render(
    <MemoryRouter initialEntries={[`/results/${runId}`]}>
      <Routes>
        <Route path="/results/:runId" element={<RunDetail />} />
        <Route path="/results" element={<div>results-list</div>} />
        <Route path="/results/:runId/compare/:otherRunId" element={<CompareProbe />} />
        <Route path="/assets/:assetId" element={<div>asset page</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

/** Scoped query bound to the interactive on-screen region (`data-testid` `rd-screen`). */
function screenRegion() {
  return within(screen.getByTestId('rd-screen'));
}

// Default: no incidents (#1634) — the tests that care about the linkage override this.
beforeEach(() => {
  mockListIncidents.mockResolvedValue([]);
  // Default: no other runs of the suite — the tests of the "Compare with…" menu override this.
  mockListRuns.mockResolvedValue({ items: [], total: 0 });
});

afterEach(() => {
  vi.clearAllMocks();
});

describe('RunDetail page', () => {
  it('loads the run by id and renders its per-check results', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);

    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('Orders quality')).toBeInTheDocument();
    // check_id → name + expectation + severity tag.
    expect(region.getByText('order_id not null')).toBeInTheDocument();
    expect(region.getByText('expect_column_values_to_not_be_null')).toBeInTheDocument();
    expect(region.getByText('warn')).toBeInTheDocument();
    // Checks-passed stat: 0 of 1 passed (the one result is a warn).
    expect(region.getByText('0 / 1')).toBeInTheDocument();
    expect(mockGetRun).toHaveBeenCalledWith('r1');
  });

  it('shows the check engine in the results table, defaulting to GX (#1551)', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]); // engine omitted — pre-ADR-0036 fixture
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('order_id not null')).toBeInTheDocument();
    expect(region.getByText('GX')).toBeInTheDocument();
  });

  it('shows DMF distinctly from GX in the results table — a materially different debugging context (#1551)', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([{ ...check, engine: 'dmf' }]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('order_id not null')).toBeInTheDocument();
    expect(region.getByText('DMF')).toBeInTheDocument();
    expect(region.queryByText('GX')).not.toBeInTheDocument();
  });

  it('em-dashes the Engine cell for a result whose check was deleted (#1551)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check_id: 'chk-gone' }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]); // 'chk1' only — 'chk-gone' is absent
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('Orders quality');
    expect(region.queryByText('GX')).not.toBeInTheDocument();
    expect(region.queryByText('DMF')).not.toBeInTheDocument();
  });

  it('names a result whose check was deleted as a deleted check, not a raw id (#1931)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check_id: 'chk-gone-0001' }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('Deleted check (chk-gone)')).toBeInTheDocument();
  });

  it('does not call checks deleted when the check list failed to load (#1931)', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockRejectedValue(new Error('forbidden'));
    renderAt('r1');
    const region = screenRegion();

    await waitFor(() => expect(region.getByText('warn')).toBeInTheDocument());
    expect(region.queryByText(/Deleted check/)).not.toBeInTheDocument();
  });

  it('keeps the recorded outcome and says how many results were removed with deleted checks', async () => {
    // The run recorded 3 evaluated checks, 1 passing; two of its results went with their checks.
    mockGetRun.mockResolvedValue({
      ...runDetail,
      checks_total: 3,
      checks_passed: 1,
      worst_severity: 'fail',
      results_removed: 2,
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('1 / 3')).toBeInTheDocument();
    expect(region.getByText(/2 results were removed with checks deleted/)).toBeInTheDocument();
    expect(screen.getByTestId('report-removed-notice')).toHaveTextContent('2 results were removed');
  });

  it('says a run whose every result was removed lost them to deleted checks', async () => {
    mockGetRun.mockResolvedValue({ ...runDetail, results: [], results_removed: 1 });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText(/checks have been deleted since it ran/)).toBeInTheDocument();
    expect(region.getByText(/1 result was removed/)).toBeInTheDocument();
  });

  it('shows no removal notice when nothing was removed', async () => {
    mockGetRun.mockResolvedValue({ ...runDetail, results_removed: 0 });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('0 / 1')).toBeInTheDocument();
    expect(region.queryByText(/removed with checks deleted/)).not.toBeInTheDocument();
    expect(screen.queryByTestId('report-removed-notice')).not.toBeInTheDocument();
  });

  it('says a completed run with no results lost them to deleted checks (#1931)', async () => {
    mockGetRun.mockResolvedValue({ ...runDetail, status: 'succeeded', results: [] });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([]);
    renderAt('r1');
    const region = screenRegion();

    expect(
      await region.findByText(/This run completed and has no check results/),
    ).toBeInTheDocument();
    expect(region.queryByText(/did not complete/)).not.toBeInTheDocument();
  });

  it('surfaces an Asset link that navigates to the asset (#773)', async () => {
    mockGetRun.mockResolvedValue({ ...runDetail, asset_id: 'asset-9' });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const user = setupUser();

    await user.click(await screen.findByText('Asset'));
    expect(await screen.findByText('asset page')).toBeInTheDocument();
  });

  it('omits the Asset link when the run has no resolved asset (#773)', async () => {
    mockGetRun.mockResolvedValue({ ...runDetail, asset_id: null });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    expect(await region.findByText('Orders quality')).toBeInTheDocument();
    expect(region.queryByText('Asset')).not.toBeInTheDocument();
  });

  it('surfaces the failure reason for a failed run (#605)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      status: 'failed',
      failure_reason: 'The datasource rejected the credentials, or a required grant is missing.',
      results: [],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);

    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('This run failed to execute')).toBeInTheDocument();
    expect(region.getByText(/The datasource rejected the credentials/)).toBeInTheDocument();
  });

  it('marks a snoozed check in the results table (#653 — triage surface)', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([{ ...check, alert_snoozed_until: '2099-01-01T00:00:00Z' }]);

    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('order_id not null')).toBeInTheDocument();
    expect(region.getByText(/Snoozed until/)).toBeInTheDocument();
  });

  it('still renders when the suite name and checks fail to load', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockRejectedValue(new Error('forbidden'));
    mockListChecks.mockRejectedValue(new Error('forbidden'));

    renderAt('r1');
    const region = screenRegion();

    // Falls back to a suite-id stub heading; the result row still shows (by id).
    await waitFor(() => expect(region.getByText('warn')).toBeInTheDocument());
  });

  it('falls back to just the failing-sample (no CheckTrend) for a result whose check was deleted', async () => {
    // check_id 'chk-gone' has no matching entry in listChecks (e.g. the check was deleted after the
    // run).
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          check_id: 'chk-gone',
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]); // 'chk1' only — 'chk-gone' is absent
    renderAt('r1');
    // Scoped (#345): the print-only RunReport also renders the (fallback, unresolved-id) check
    // name.
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('Orders quality');
    // The row still shows (by id) and is still expandable via sample_failures.
    expect(region.getByText('Deleted check (chk-gone)')).toBeInTheDocument();
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    // No CheckTrend: its Chart/Table view toggle never renders.
    expect(region.queryByText('Chart')).not.toBeInTheDocument();
    expect(region.queryByText('Table')).not.toBeInTheDocument();
  });

  it('shows an error when the run fails to load', async () => {
    mockGetRun.mockRejectedValue(new Error('boom'));
    renderAt('rX');
    // #910: dedicated error page, not the old inline alert. A plain Error is a
    // CLIENT failure → 500; only a real network failure claims 503 (#930 review).
    expect(await screen.findByText('500 — Something went wrong')).toBeInTheDocument();
  });

  it('exports the run results as CSV with check names resolved', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const user = setupUser();

    await user.click(await screen.findByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download CSV'));

    expect(downloadCsv).toHaveBeenCalledTimes(1);
    const [filename, headers, rows] = vi.mocked(downloadCsv).mock.calls[0];
    expect(filename).toBe('orders_quality_run_r1.csv');
    expect(headers).toEqual([
      'check',
      'expectation',
      'engine',
      'dimension',
      'check_as_of',
      'status',
      'metric_value',
      'observed',
      'sampled',
    ]);
    // check_id → name, observed scalar JSON-stringified. The payload carries no snapshot, so the
    // live check stands in and the row says `current` rather than passing it off as history.
    expect(rows[0]).toEqual([
      'order_id not null',
      'expect_column_values_to_not_be_null',
      'gx',
      '',
      'current',
      'warn',
      2,
      '{"unexpected_percent":2}',
      'no',
    ]);
  });

  it('surfaces the redacted failing-row sample in a check’s expanded row', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    // Count is surfaced; the masked cell value shows the shape, not real data.
    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.getByText(/2 rows/)).toBeInTheDocument();
    expect(region.getAllByText('<redacted>').length).toBeGreaterThan(0);
    // #424: every column masked -> the header must say so, honestly.
    expect(region.getByText(/values redacted/)).toBeInTheDocument();
  });

  // -- #424: the sample header must match the actual per-column redaction state -- Scoped to the
  // on-screen region throughout (`screenRegion()`) -- since the print-only `RunReport` (#345) also
  // renders the check name "order_id not null", the unscoped `screen.findByText` these started as
  // would now match twice; the redaction-label assertions after each expand aren't duplicated (the
  // report omits samples entirely) but stay scoped for consistency.

  it('says "values shown" when the API reports no columns were redacted', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_count: 2,
            partial_unexpected_list: [-12.5, -5.0],
          },
          redaction: 'none',
          redacted_columns: [],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.getByText(/values shown/)).toBeInTheDocument();
    expect(region.queryByText(/values redacted/)).not.toBeInTheDocument();
  });

  it('names the redacted columns when the API reports a partial mix, and renders the identifier row (#1183)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_index_list: [{ order_id: 'ORD-1', email: '<redacted>' }],
          },
          redaction: 'partial',
          redacted_columns: ['email'],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.getByText(/1 column redacted/)).toBeInTheDocument();
    expect(region.queryByText(/values redacted/)).not.toBeInTheDocument();
    // #1183: the identifier row must actually render — a masked column and a shown identifier
    // column can both come out of `unexpected_index_list`.
    expect(region.getAllByText('order_id').length).toBeGreaterThan(0);
    expect(region.getByText('ORD-1')).toBeInTheDocument();
    expect(region.getAllByText('email').length).toBeGreaterThan(0);
    expect(region.getByText('<redacted>')).toBeInTheDocument();
  });

  it('says why each masked column was masked, beside its name', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_index_list: [
              { order_id: 'ORD-1', email: '<redacted>', notes: '<redacted>' },
            ],
          },
          redaction: 'partial',
          redacted_columns: ['email', 'notes'],
          redaction_reasons: { email: 'inherited_tag', notes: 'default_mask' },
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    const list = await region.findByRole('list', { name: 'Masked columns and why' });
    const items = within(list).getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent('email — tag inherited through lineage');
    expect(items[1]).toHaveTextContent('notes — never classified — masked as a precaution');
  });

  it('lists a masked column without a reason when the API sends none', async () => {
    // The base fixture: `redacted_columns` but no `redaction_reasons` (an older API).
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    const list = await region.findByRole('list', { name: 'Masked columns and why' });
    const items = within(list).getAllByRole('listitem');
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent(/^order_id$/);
  });

  // ── #1183: unexpected_index_list identifier column ─────────────────────

  it('prefers unexpected_index_list over partial_unexpected_list, surfacing the identifier column (#1183)', async () => {
    // Real prod shape (Iceberg — Purchase Orders, `supplier_id not null`): unexpected_index_list
    // carries the identifier + failing value as a row dict.
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_count: 12,
            unexpected_percent: 1.29,
            unexpected_index_list: [
              { po_id: 'PO-20260727T063156-00010', supplier_id: null },
              { po_id: 'PO-20260727T063156-00011', supplier_id: null },
            ],
            partial_unexpected_list: [null, null],
          },
          redaction: 'none',
          redacted_columns: [],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    // The identifier column header and a real PO value are visible — this is exactly what #1183
    // reported as missing (a single bare "value" column of nulls instead).
    expect(region.getAllByText('po_id').length).toBeGreaterThan(0);
    expect(region.getByText('PO-20260727T063156-00010')).toBeInTheDocument();
    expect(region.getByText('PO-20260727T063156-00011')).toBeInTheDocument();
    // The failing column's null values em-dash rather than render "null".
    expect(region.getAllByText('—').length).toBeGreaterThan(0);
    expect(region.queryByText('null')).not.toBeInTheDocument();
    // No lone "value" column from partial_unexpected_list — the index list won.
    expect(region.queryByText('value')).not.toBeInTheDocument();
  });

  it('caps the rendered rows and shows a "not shown" count for a large unexpected_index_list (#1190 review)', async () => {
    // Unlike partial_unexpected_list (GX-capped ~20 on every engine), GX's unexpected_index_list is
    // NOT capped under result_format=COMPLETE on the pandas engine (flat-file/ADLS/S3/Iceberg).
    const bigIndexList = Array.from({ length: 45 }, (_, i) => ({
      po_id: `PO-${String(i).padStart(5, '0')}`,
      supplier_id: null,
    }));
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_count: 45,
            unexpected_percent: 12.3,
            unexpected_index_list: bigIndexList,
          },
          redaction: 'none',
          redacted_columns: [],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    // The header still reports the true total (45 rows) even though the table
    // renders far fewer.
    expect(region.getByText(/45 rows/)).toBeInTheDocument();
    // Only the first 20 rows render into the DOM.
    expect(region.getByText('PO-00000')).toBeInTheDocument();
    expect(region.getByText('PO-00019')).toBeInTheDocument();
    expect(region.queryByText('PO-00020')).not.toBeInTheDocument();
    expect(region.queryByText('PO-00044')).not.toBeInTheDocument();
    // The truncation note names how many were left out (45 total - 20 shown).
    expect(region.getByText('+25 more rows not shown')).toBeInTheDocument();
  });

  it('does not show a "not shown" note when the sample fits within the cap (#1190 review)', async () => {
    mockGetRun.mockResolvedValue(runDetail); // fixture sample has 2 rows, well under the cap
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.queryByText(/more rows? not shown/)).not.toBeInTheDocument();
  });

  it('falls back to partial_unexpected_list (a bare "value" column) when unexpected_index_list is absent (#1183)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_count: 2,
            unexpected_percent: 5,
            partial_unexpected_list: [-12.5, -5.0],
          },
          redaction: 'none',
          redacted_columns: [],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.getAllByText('value').length).toBeGreaterThan(0);
    expect(region.getByText('-12.5')).toBeInTheDocument();
    expect(region.getByText('-5')).toBeInTheDocument();
  });

  it('also falls back when unexpected_index_list is present but not dict-shaped (#1183)', async () => {
    // Defence in depth: the backend already strips a non-dict index list
    // (`gx_runner._is_identifier_index_list`), but the frontend must not trust an unexpected shape
    // either.
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_count: 2,
            unexpected_index_list: [1, 2],
            partial_unexpected_list: ['<redacted>', '<redacted>'],
          },
          redaction: 'full',
          redacted_columns: ['email'],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.getAllByText('value').length).toBeGreaterThan(0);
    expect(region.getAllByText('<redacted>').length).toBeGreaterThan(0);
  });

  it('falls back to "partially redacted" when partial has no nameable column (#1115)', async () => {
    // Reachable when an anonymous mask (a scalar partial_unexpected_list with no tested_column)
    // coincides with some other column being shown: the tracker reports "partial" but has no
    // column name to attribute the mask to, so redacted_columns is empty. "0 columns redacted"
    // would be false-adjacent.
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: {
            unexpected_index_list: [{ order_id: 'ORD-1' }],
            partial_unexpected_list: ['a@x.com'],
          },
          redaction: 'partial',
          redacted_columns: [],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.getByText(/partially redacted/)).toBeInTheDocument();
    expect(region.queryByText(/column.*redacted/)).not.toBeInTheDocument();
    expect(region.queryByText(/^values redacted$/)).not.toBeInTheDocument();
    expect(region.queryByText(/values shown/)).not.toBeInTheDocument();
  });

  it('omits any redaction claim when the sample has no data-bearing content', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sample_failures: { unexpected_count: 3, unexpected_percent: 12.5 },
          redaction: null,
          redacted_columns: [],
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText(/Failing rows/)).toBeInTheDocument();
    expect(region.queryByText(/values redacted/)).not.toBeInTheDocument();
    expect(region.queryByText(/values shown/)).not.toBeInTheDocument();
    expect(region.queryByText(/column.*redacted/)).not.toBeInTheDocument();
  });

  it('offers the suite\'s other runs under "Compare with…" and opens the older one as the base', async () => {
    const older: Run = {
      ...runDetail,
      id: 'r0',
      created_at: '2026-06-10T00:00:00Z',
      started_at: '2026-06-10T00:00:00Z',
      checks_passed: 1,
      worst_severity: null,
    };
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    // The list includes the run itself; the menu must leave it out.
    mockListRuns.mockResolvedValue({ items: [runDetail, older], total: 2 });
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('Orders quality');
    // One more than the menu shows, because the page includes the run itself.
    expect(mockListRuns).toHaveBeenCalledWith({ suite_id: 's1', limit: 21 });
    await user.click(
      region.getByRole('button', { name: 'Compare with another run of this suite' }),
    );
    const items = await screen.findAllByRole('menuitem');
    // The quick list, then the entry to the full picker.
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent(/succeeded · 1\/1 passed/);
    expect(items[1]).toHaveTextContent('More runs…');
    await user.click(items[0]);
    // The older run is the base, so the deltas read as what changed since it.
    expect(await screen.findByText('compare r0 → r1')).toBeInTheDocument();
  });

  it('"More runs…" opens the picker, and the earlier run of the pair is the base either way', async () => {
    const newer: Run = { ...runDetail, id: 'r9', created_at: '2026-09-01T00:00:00Z' };
    const older: Run = { ...runDetail, id: 'r0', created_at: '2026-06-10T00:00:00Z' };
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListRuns.mockImplementation(async (params) =>
      params?.exclude_run_id
        ? { items: [newer, older], total: 2 }
        : { items: [runDetail, older], total: 2 },
    );
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('Orders quality');
    await user.click(
      region.getByRole('button', { name: 'Compare with another run of this suite' }),
    );
    await user.click(await screen.findByRole('menuitem', { name: 'More runs…' }));
    const dialog = await screen.findByRole('dialog', { name: 'Compare with another run' });
    expect(mockListRuns).toHaveBeenLastCalledWith(
      expect.objectContaining({ suite_id: 's1', exclude_run_id: 'r1', limit: 10, offset: 0 }),
    );
    const pick = await within(dialog).findAllByRole('button', { name: /^Compare with the run/ });
    expect(pick).toHaveLength(2);
    // A run newer than this one: this run is the base.
    await user.click(pick[0]);
    expect(await screen.findByText('compare r1 → r9')).toBeInTheDocument();
  });

  it('opens the older pick from the picker as the base', async () => {
    const older: Run = { ...runDetail, id: 'r0', created_at: '2026-06-10T00:00:00Z' };
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListRuns.mockImplementation(async (params) =>
      params?.exclude_run_id
        ? { items: [older], total: 1 }
        : { items: [runDetail, older], total: 2 },
    );
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('Orders quality');
    await user.click(
      region.getByRole('button', { name: 'Compare with another run of this suite' }),
    );
    await user.click(await screen.findByRole('menuitem', { name: 'More runs…' }));
    const dialog = await screen.findByRole('dialog', { name: 'Compare with another run' });
    await user.click(await within(dialog).findByRole('button', { name: /^Compare with the run/ }));
    expect(await screen.findByText('compare r0 → r1')).toBeInTheDocument();
  });

  it('disables "Compare with…" when the suite has no other run', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListRuns.mockResolvedValue({ items: [runDetail], total: 1 });
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('Orders quality');
    expect(region.getByRole('button', { name: /Compare with/ })).toBeDisabled();
  });

  it('exports the run as JSON (failing-row sample omitted from the payload)', async () => {
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const user = setupUser();

    await user.click(await screen.findByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download JSON'));

    expect(downloadJson).toHaveBeenCalledTimes(1);
    const [filename, payload] = vi.mocked(downloadJson).mock.calls[0];
    expect(filename).toBe('orders_quality_run_r1.json');
    const body = payload as {
      run: { suite_name: string; triggered_by: string; triggered_by_label: string | null };
      checks: { sampling: unknown }[];
    };
    expect(body.run.suite_name).toBe('Orders quality');
    // The marker stays the machine-readable key; the label rides beside it, null when absent.
    expect(body.run.triggered_by).toBe('manual:u1');
    expect(body.run.triggered_by_label).toBeNull();
    expect(body.checks).toHaveLength(1);
    // Explicit null, not an absent key: JSON is the machine-readable artifact most likely to feed
    // downstream reporting.
    expect(body.checks[0].sampling).toBeNull();
  });

  it('carries the whole sampling record into the JSON export (#1333 F2)', async () => {
    const sampling = {
      strategy: 'random' as const,
      requested_rows: 100_000,
      rows: 100_000,
      total_rows: 5_000_000,
      sampled: true,
      seed: 7,
    };
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], sampling }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const user = setupUser();

    await user.click(await screen.findByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download JSON'));

    const [, payload] = vi.mocked(downloadJson).mock.calls[0];
    const body = payload as { checks: { sampling: unknown }[] };
    // The record, not a flag — the strategy, the rows seen and the population
    // are what let a consumer judge the verdict instead of only discounting it.
    expect(body.checks[0].sampling).toEqual(sampling);
  });

  it('names why expected values were withheld in the JSON export', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          expected_value: { column: 'TIER', value_set: ['<redacted>'] },
          expected_value_redaction: 'policy' as const,
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const user = setupUser();

    await user.click(await screen.findByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download JSON'));

    const [, payload] = vi.mocked(downloadJson).mock.calls[0];
    const body = payload as { checks: { expected_value_redaction: unknown }[] };
    expect(body.checks[0].expected_value_redaction).toBe('policy');
  });

  it('marks a sampled row in the CSV export (#1333 F2)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sampling: {
            strategy: 'head',
            requested_rows: 100,
            rows: 100,
            total_rows: 5000,
            sampled: true,
          },
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const user = setupUser();

    await user.click(await screen.findByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download CSV'));

    const [, headers, rows] = vi.mocked(downloadCsv).mock.calls[0];
    expect(rows[0][headers.indexOf('sampled')]).toBe('yes');
  });

  // ── PDF report export (#345) ───────────────────────────────────────────
  describe('PDF report export (#345)', () => {
    it('offers a Print / Save as PDF option in the download menu', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');
      const user = setupUser();

      await user.click(await screen.findByRole('button', { name: /download/i }));

      expect(await screen.findByText('Print / Save as PDF')).toBeInTheDocument();
    });

    it('invokes window.print() — the browser IS the PDF export, zero new deps', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      const printSpy = vi.fn();
      vi.stubGlobal('print', printSpy);
      renderAt('r1');
      const user = setupUser();

      await user.click(await screen.findByRole('button', { name: /download/i }));
      await user.click(await screen.findByText('Print / Save as PDF'));

      expect(printSpy).toHaveBeenCalledTimes(1);
      vi.unstubAllGlobals();
    });

    it('disables Print / Save as PDF alongside CSV/JSON when the run has no results', async () => {
      mockGetRun.mockResolvedValue({ ...runDetail, results: [] });
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      // The whole Dropdown trigger is disabled (same gate as CSV/JSON) — no
      // menu opens, so "Print / Save as PDF" never renders.
      expect(await screen.findByRole('button', { name: /download/i })).toBeDisabled();
    });

    it('renders the print-only report with the run meta + per-check table', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      // Suite header, run meta, and the per-check row all present — the report renders
      // unconditionally (hidden by print CSS, not by React) so `window.print()` has no async data-
      // fetch to race.
      expect(within(report).getByText('Orders quality')).toBeInTheDocument();
      expect(within(report).getByText(/Run r1/)).toBeInTheDocument();
      expect(within(report).getByText('manual:u1')).toBeInTheDocument();
      expect(within(report).getByText('order_id not null')).toBeInTheDocument();
      expect(
        within(report).getByText('expect_column_values_to_not_be_null (current)'),
      ).toBeInTheDocument();
      expect(within(report).getByText('warn')).toBeInTheDocument();
      expect(within(report).getByText('2')).toBeInTheDocument();
      // Engine (#1551) — defaults to GX, printed as plain text (no Tag survives print). The fixture
      // payload predates #1613, so the live check is the fallback and the cell says "(current)".
      expect(within(report).getByText('GX (current)')).toBeInTheDocument();
    });

    it('prints DMF distinctly from GX (#1551)', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([{ ...check, engine: 'dmf' }]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      expect(within(report).getByText('DMF (current)')).toBeInTheDocument();
      expect(within(report).queryByText(/^GX/)).not.toBeInTheDocument();
    });

    it('marks a snoozed check with a print-friendly "(snoozed)" suffix (#653 parity)', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([{ ...check, alert_snoozed_until: '2099-01-01T00:00:00Z' }]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      // The interactive table gets a <SnoozedTag> Tag/Tooltip beside the check name; a Tag doesn't
      // survive print.
      expect(within(report).getByText('order_id not null (snoozed)')).toBeInTheDocument();
    });

    it('omits the "(snoozed)" suffix for a check that is not currently snoozed', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      // Explicit null (not snoozed) and a lapsed-in-the-past snooze both count
      // as "not currently snoozed" per `isSnoozed` (#370).
      mockListChecks.mockResolvedValue([{ ...check, alert_snoozed_until: '2000-01-01T00:00:00Z' }]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      expect(within(report).getByText('order_id not null')).toBeInTheDocument();
      expect(within(report).queryByText(/\(snoozed\)/)).not.toBeInTheDocument();
    });

    it('carries the sampled caveat into the printed report (#1333 F1)', async () => {
      // The report is the artifact that gets circulated, and it outlives the page that would have
      // explained it.
      mockGetRun.mockResolvedValue({
        ...runDetail,
        results: [
          {
            ...runDetail.results[0],
            sampling: {
              strategy: 'head',
              requested_rows: 100_000,
              rows: 100_000,
              total_rows: 5_000_000,
              sampled: true,
            },
          },
        ],
      });
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      expect(within(report).getByTestId('report-sampled-notice')).toHaveTextContent(
        'Every check ran on a SAMPLE of the data',
      );
      // …and per row, so a reader scanning the table sees which verdicts it
      // applies to rather than having to hold the header in mind.
      expect(within(report).getByText(/order_id not null \(sampled\)/)).toBeInTheDocument();
    });

    it('says nothing about sampling on an ordinary complete run', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      expect(within(report).queryByTestId('report-sampled-notice')).not.toBeInTheDocument();
      expect(within(report).queryByText(/\(sampled\)/)).not.toBeInTheDocument();
    });

    it('shows who triggered the run on the page and in the report', async () => {
      mockGetRun.mockResolvedValue({ ...runDetail, triggered_by_label: 'Manual — Olivia Admin' });
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      expect(within(report).getByText('Manual — Olivia Admin')).toBeInTheDocument();
      // Page header stat + the print report.
      expect(screen.getAllByText('Manual — Olivia Admin')).toHaveLength(2);
      expect(screen.queryByText('manual:u1')).not.toBeInTheDocument();
    });

    it('formats the failing-rows percent and the Metric cell, keeping the full value in a title', async () => {
      mockGetRun.mockResolvedValue({
        ...runDetail,
        results: [
          {
            ...runDetail.results[0],
            metric_value: 0.11474469305794606,
            sample_failures: { unexpected_count: 1, unexpected_percent: 0.05875440658049354 },
          },
        ],
      });
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');
      const region = screenRegion();
      const user = setupUser();

      await region.findByText('0.115');
      expect(region.getByTestId('metric-value')).toHaveAttribute('title', '0.11474469305794606');
      await user.click(region.getByRole('button', { name: /^Details for / }));
      const percent = await region.findByTestId('failing-percent');
      expect(percent).toHaveTextContent('0.0588%');
      expect(percent).toHaveAttribute('title', '0.05875440658049354%');
      expect(region.queryByText(/0\.058754/)).not.toBeInTheDocument();
    });

    it('em-dashes a null triggered_by / metric_value in the report', async () => {
      mockGetRun.mockResolvedValue({
        ...runDetail,
        triggered_by: null,
        results: [{ ...runDetail.results[0], metric_value: null }],
      });
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      const emDashes = within(report).getAllByText('—');
      // One for "Triggered by", one for the check row's "Metric" cell.
      expect(emDashes.length).toBeGreaterThanOrEqual(2);
    });

    it('marks a withheld min/max metric Masked in the table and the report, never as a dash', async () => {
      mockGetRun.mockResolvedValue({
        ...runDetail,
        results: [
          { ...runDetail.results[0], metric_value: null, metric_value_redaction: 'policy' },
        ],
      });
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      expect(within(report).getByText('Masked')).toBeInTheDocument();
      // The report's own Masked badge, plus the results table's.
      expect(screen.getAllByText('Masked')).toHaveLength(2);
    });

    it('omits sample failing rows from the report (redaction parity with CSV/JSON, #226)', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      const report = await screen.findByTestId('run-report');
      // The fixture's sample_failures carries a partial_unexpected_list (even though every cell is
      // already API-redacted to "<redacted>"); the report must not surface it at all.
      expect(within(report).queryByText(/Failing rows/)).not.toBeInTheDocument();
      expect(within(report).queryByText('<redacted>')).not.toBeInTheDocument();
      expect(within(report).queryByText(/unexpected_count/)).not.toBeInTheDocument();
    });

    it('sets the tab title to suite + short run id (#345 a11y ask)', async () => {
      mockGetRun.mockResolvedValue(runDetail);
      mockGetSuite.mockResolvedValue(suite);
      mockListChecks.mockResolvedValue([check]);
      renderAt('r1');

      await screenRegion().findByText('Orders quality');
      expect(document.title).toContain('Orders quality');
      expect(document.title).toContain('r1');
    });
  });
});

describe('RunDetail — Observed column bounding (#1207)', () => {
  // #1184's review dismissed this column as "always a compact scalar/small dict" — false for
  // schema_drift.
  const schemaDriftCheck: Check = {
    id: 'chk3',
    suite_id: 's1',
    name: 'orders schema drift',
    kind: 'schema_drift',
    expectation_type: 'monitor:schema_drift',
    config: {},
    warn_threshold: null,
    fail_threshold: null,
    critical_threshold: null,
    alert_snoozed_until: null,
  };

  const longObservedValue = {
    added: Array.from({ length: 12 }, (_, i) => `new_column_${i}`),
    removed: ['legacy_flag'],
    type_changed: Array.from({ length: 8 }, (_, i) => ({
      column: `col_${i}`,
      from: 'VARCHAR',
      to: 'NUMBER',
    })),
    columns_checked: 40,
  };

  it('bounds a long structured (schema_drift-shaped) observed_value with an ellipsis column and shows the full payload on hover', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          check_id: 'chk3',
          observed_value: longObservedValue,
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([schemaDriftCheck]);
    renderAt('r1');
    // Scoped (#345): the print-only RunReport also renders `formatScalar` of the same
    // observed_value as plain text, so an unscoped screen query would match twice.
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('orders schema drift');

    const expectedText = JSON.stringify(longObservedValue);
    const trigger = region.getByText(expectedText);
    // The `ant-table-cell-ellipsis` class alone proved nothing — it was present in production the
    // whole time the column rendered unbounded (#1282).
    expect(trigger.closest('td')).toHaveClass('ant-table-cell-ellipsis');
    expect(trigger.closest('span[style]')).toHaveStyle({
      maxWidth: '220px',
      overflow: 'hidden',
      textOverflow: 'ellipsis',
      whiteSpace: 'nowrap',
    });

    await user.hover(trigger);
    // The custom Tooltip renders in a portal, outside the `rd-screen` region.
    expect(await screen.findByRole('tooltip')).toHaveTextContent(expectedText);
  });

  it('leaves a compact scalar observed_value rendering unchanged', async () => {
    // The base `runDetail` fixture already carries a compact { unexpected_percent: 2 }
    // observed_value on an ordinary expectation check.
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('{"unexpected_percent":2}')).toBeInTheDocument();
  });

  it('renders the em-dash placeholder for a null observed_value with no tooltip trigger (unchanged, no #1190 regression)', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], observed_value: null }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    const row = region.getByText('order_id not null').closest('tr') as HTMLElement;
    const observedCell = row.querySelector('td.ant-table-cell-ellipsis');
    expect(observedCell).toHaveTextContent('—');

    const user = setupUser();
    await user.hover(observedCell as HTMLElement);
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
  });
});

describe('RunDetail — anomaly cold-start hint (#593)', () => {
  const anomalyCheck: Check = {
    id: 'chk2',
    suite_id: 's1',
    name: 'orders volume anomaly',
    kind: 'anomaly',
    expectation_type: 'monitor:anomaly',
    config: { target_metric: 'row_count', window: 14, min_points: 7, seasonality: false },
    warn_threshold: null,
    fail_threshold: 3,
    critical_threshold: null,
    alert_snoozed_until: null,
  };

  const coldStartRun: RunDetailType = {
    ...runDetail,
    results: [
      {
        id: 'res2',
        check_id: 'chk2',
        status: 'skip',
        metric_value: null,
        duration_ms: null,
        observed_value: {
          target_metric: 'row_count',
          value: 32840,
          points: 3,
          window: 14,
          min_points: 7,
          seasonality: false,
          insufficient_history: true,
          reason: 'insufficient_history',
        },
        expected_value: null,
        sample_failures: null,
        redaction: null,
        redacted_columns: [],
      },
    ],
  };

  it('shows a friendly "collecting history" hint instead of the raw observed_value JSON', async () => {
    mockGetRun.mockResolvedValue(coldStartRun);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([anomalyCheck]);
    renderAt('r1');
    // Scoped (#345): the print-only RunReport also renders the check name.
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('orders volume anomaly');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText('Collecting history: 3 of 7 points')).toBeInTheDocument();
  });

  it('does not show the hint for a scored (non-cold-start) anomaly result', async () => {
    const scoredRun: RunDetailType = {
      ...runDetail,
      results: [
        {
          id: 'res3',
          check_id: 'chk2',
          status: 'fail',
          metric_value: 4.2,
          duration_ms: null,
          observed_value: {
            target_metric: 'row_count',
            value: 32840,
            points: 14,
            z_score: 4.2,
            mean: 30000,
            stddev: 600,
            deviation: 2840,
            degenerate_stddev: false,
          },
          expected_value: null,
          redaction: null,
          redacted_columns: [],
          // Non-null with zero rows (unlike a raw GX sample, an anomaly result never carries one —
          // this shape just gives the "No sample rows captured." branch something concrete to
          // render so the test can confirm the row actually expanded).
          sample_failures: {
            unexpected_count: 0,
            unexpected_percent: 0,
            partial_unexpected_list: [],
          },
        },
      ],
    };
    mockGetRun.mockResolvedValue(scoredRun);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([anomalyCheck]);
    renderAt('r1');
    // Scoped (#345): the print-only RunReport also renders the check name.
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('orders volume anomaly');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    expect(await region.findByText('No sample rows captured.')).toBeInTheDocument();
    expect(region.queryByText(/Collecting history/)).not.toBeInTheDocument();
  });

  it('does not show the hint for a non-anomaly check even if a cold-start-shaped payload appears', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...coldStartRun.results[0],
          check_id: 'chk1',
          sample_failures: {
            unexpected_count: 0,
            unexpected_percent: 0,
            partial_unexpected_list: [],
          },
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]); // kind: 'expectation'
    renderAt('r1');
    // Scoped (#345): the print-only RunReport also renders the check name.
    const region = screenRegion();
    const user = setupUser();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /^Details for / }));

    await region.findByText('No sample rows captured.');
    expect(region.queryByText(/Collecting history/)).not.toBeInTheDocument();
  });

  // ── sampled-ness (#595/#1325) ──────────────────────────────────────

  it('shows no sampling surface at all for an ordinary complete run', async () => {
    // The default fixture carries no `sampling`, which is what every result
    // written before scale-aware execution means. Nothing may change for it.
    mockGetRun.mockResolvedValue(runDetail);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.queryByTestId('sampled-run-notice')).not.toBeInTheDocument();
    expect(region.queryByTestId('sampled-tag')).not.toBeInTheDocument();
  });

  it('tags the sampled check and caveats the run header', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sampling: {
            strategy: 'head',
            requested_rows: 100_000,
            rows: 100_000,
            total_rows: 5_000_000,
            sampled: true,
          },
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.getByTestId('sampled-tag')).toBeInTheDocument();
    // The header caveat matters most: someone who reads "0 / 1 passed" and
    // leaves must not do so believing the verdict covered the dataset.
    expect(region.getByTestId('sampled-run-notice')).toHaveTextContent(
      'Every check ran on a sample',
    );
  });

  it('does not badge a "sample" that covered the whole dataset', async () => {
    // rows === total_rows and `sampled: false` — the read was complete, so a caveat here would be a
    // false one.
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        {
          ...runDetail.results[0],
          sampling: {
            strategy: 'head',
            requested_rows: 100_000,
            rows: 40,
            total_rows: 40,
            sampled: false,
          },
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.queryByTestId('sampled-tag')).not.toBeInTheDocument();
    expect(region.queryByTestId('sampled-run-notice')).not.toBeInTheDocument();
  });
});

describe('RunDetail — incident linkage (#1634)', () => {
  function activeIncident(over: Partial<Incident> = {}): Incident {
    return {
      id: 'inc-1',
      asset_id: 'asset-9',
      check_id: 'chk1',
      suite_id: 's1',
      status: 'open',
      resolved_by: null,
      occurrence_count: 4,
      created_at: '2026-06-11T00:00:00Z',
      last_seen_at: '2026-06-11T00:00:00Z',
      acknowledged_at: null,
      resolved_at: null,
      check_name: 'order_id not null',
      asset_namespace: 'snowflake://acct',
      asset_name: 'ORDERS',
      latest_status: 'fail',
      ...over,
    };
  }

  const failingRun: RunDetailType = {
    ...runDetail,
    asset_id: 'asset-9',
    results: [{ ...runDetail.results[0], status: 'fail' }],
  };

  it('tags a breaching row with an open incident and opens its evidence on click', async () => {
    mockGetRun.mockResolvedValue(failingRun);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListIncidents.mockResolvedValue([activeIncident()]);
    mockGetIncident.mockResolvedValue({
      ...activeIncident(),
      acknowledged_by: null,
      resolved_by_user_id: null,
      prior_incident_id: null,
      acknowledge_note: null,
      resolution_note: null,
      evidence: null,
    });
    renderAt('r1');
    const region = screenRegion();
    const user = setupUser();

    const tag = await region.findByText('Incident');
    expect(mockListIncidents).toHaveBeenCalledWith({ asset_id: 'asset-9', suite_id: 's1' });

    await user.click(tag);
    expect(await screen.findByText('Incident evidence')).toBeInTheDocument();
    expect(mockGetIncident).toHaveBeenCalledWith('inc-1');
  });

  it('does not tag a breaching row when no incident is open for that check', async () => {
    mockGetRun.mockResolvedValue(failingRun);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListIncidents.mockResolvedValue([]); // beforeEach default, explicit for clarity

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.queryByText('Incident')).not.toBeInTheDocument();
  });

  it('tags a warn row too — warn is a breaching tier that opens/attaches an incident (db.models.FAILING_TIERS)', async () => {
    mockGetRun.mockResolvedValue({ ...runDetail, asset_id: 'asset-9' }); // base fixture: status 'warn'
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListIncidents.mockResolvedValue([activeIncident()]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.getByText('Incident')).toBeInTheDocument();
  });

  it('does not tag a passing row even when the check has an open incident from a prior run', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      asset_id: 'asset-9',
      results: [{ ...runDetail.results[0], status: 'pass' }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListIncidents.mockResolvedValue([activeIncident()]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.queryByText('Incident')).not.toBeInTheDocument();
  });

  it('ignores a resolved incident for the linkage (only open/acknowledged link)', async () => {
    mockGetRun.mockResolvedValue(failingRun);
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    mockListIncidents.mockResolvedValue([activeIncident({ status: 'resolved' })]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.queryByText('Incident')).not.toBeInTheDocument();
  });

  it('skips the incidents fetch entirely when the run has no resolved asset', async () => {
    mockGetRun.mockResolvedValue({ ...failingRun, asset_id: null });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);

    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(mockListIncidents).not.toHaveBeenCalled();
    expect(region.queryByText('Incident')).not.toBeInTheDocument();
  });
});

describe('check identity as of the result (#1613)', () => {
  const asOfDmf = {
    name: 'order_id not null',
    kind: 'expectation',
    engine: 'dmf',
    expectation_type: 'dmf:null_count',
    dimension: 'completeness',
    column: 'order_id',
    resolved_from: 'version' as const,
  };

  it('prefers the result snapshot over the live check in the results table', async () => {
    // The live check says gx / unclassified / expect_column_values_to_not_be_null — it was
    // re-pointed and re-classified AFTER this run. The result must still read dmf / Completeness.
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check: asOfDmf }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([{ ...check, engine: 'gx', dimension: null }]);
    renderAt('r1');
    const region = screenRegion();

    expect(await region.findByText('order_id not null')).toBeInTheDocument();
    expect(region.getByText('DMF')).toBeInTheDocument();
    expect(region.queryByText('GX')).not.toBeInTheDocument();
    expect(region.getByText('Completeness')).toBeInTheDocument();
    expect(region.getByText('dmf:null_count')).toBeInTheDocument();
    expect(region.queryByText('expect_column_values_to_not_be_null')).not.toBeInTheDocument();
    expect(region.queryByText('(current)')).not.toBeInTheDocument();
  });

  it('marks a live-resolved snapshot "(current)" and explains it', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check: { ...asOfDmf, resolved_from: 'live' } }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    // One marker per as-of cell: expectation, engine, dimension.
    const markers = region.getAllByText('(current)');
    expect(markers).toHaveLength(3);
    expect(markers[0]).toHaveAccessibleName(/no version history/);
  });

  it('falls back to the live check, marked "(current)", when the payload carries no snapshot', async () => {
    mockGetRun.mockResolvedValue(runDetail); // pre-#1613 payload: no `check` on the result
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([{ ...check, engine: 'dmf', dimension: 'validity' }]);
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    expect(region.getByText('DMF')).toBeInTheDocument();
    expect(region.getByText('Validity')).toBeInTheDocument();
    expect(region.getAllByText('(current)')).toHaveLength(3);
  });

  it('prints the snapshot in the report, with a "(current)" suffix and footnote only for live fallbacks', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [
        { ...runDetail.results[0], check: asOfDmf },
        {
          ...runDetail.results[0],
          id: 'res2',
          check_id: 'chk2',
          check: { ...asOfDmf, engine: 'gx', dimension: null, resolved_from: 'live' },
        },
      ],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([{ ...check, engine: 'gx', dimension: null }]);
    renderAt('r1');

    const report = await screen.findByTestId('run-report');
    expect(within(report).getByText('DMF')).toBeInTheDocument();
    expect(within(report).getByText('Completeness')).toBeInTheDocument();
    expect(within(report).getByText('GX (current)')).toBeInTheDocument();
    expect(within(report).getByText('Unclassified (current)')).toBeInTheDocument();
    expect(within(report).getByTestId('report-current-footnote')).toBeInTheDocument();
  });

  it('omits the report footnote when every result carries a real snapshot', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check: asOfDmf }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');

    const report = await screen.findByTestId('run-report');
    expect(within(report).queryByTestId('report-current-footnote')).not.toBeInTheDocument();
    expect(within(report).queryByText(/\(current\)/)).not.toBeInTheDocument();
  });

  it('exports the as-of expectation type, not the live one', async () => {
    const user = setupUser();
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check: asOfDmf }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download JSON'));
    const [, payload] = vi.mocked(downloadJson).mock.calls[0] as [
      string,
      {
        checks: {
          expectation_type: string;
          engine: string;
          dimension: string;
          check_as_of: string;
        }[];
      },
    ];
    expect(payload.checks[0]).toMatchObject({
      expectation_type: 'dmf:null_count',
      engine: 'dmf',
      dimension: 'completeness',
      check_as_of: 'version',
    });
  });

  it('exports a live fallback as `current`, never as history', async () => {
    const user = setupUser();
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check: { ...asOfDmf, resolved_from: 'live' } }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    await user.click(region.getByRole('button', { name: /download/i }));
    await user.click(await screen.findByText('Download CSV'));
    const [, headers, rows] = vi.mocked(downloadCsv).mock.calls[0];
    expect(rows[0][headers.indexOf('check_as_of')]).toBe('current');
  });

  it('marks a later-version stand-in "(later)" in the table and the report, with its own footnote', async () => {
    mockGetRun.mockResolvedValue({
      ...runDetail,
      results: [{ ...runDetail.results[0], check: { ...asOfDmf, resolved_from: 'later_version' } }],
    });
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    renderAt('r1');
    const region = screenRegion();

    await region.findByText('order_id not null');
    const markers = region.getAllByText('(later)');
    expect(markers).toHaveLength(3);
    expect(markers[0]).toHaveAccessibleName(/postdates this result/);
    expect(region.queryByText('(current)')).not.toBeInTheDocument();
    const report = screen.getByTestId('run-report');
    expect(within(report).getByText('DMF (later)')).toBeInTheDocument();
    expect(within(report).getByTestId('report-later-footnote')).toBeInTheDocument();
    expect(within(report).queryByTestId('report-current-footnote')).not.toBeInTheDocument();
  });
});

describe('RunDetail on a run-to-run navigation', () => {
  // The command palette opens any run from any page, so the router keeps this element mounted
  // from /results/r1 to /results/r2; the page must load and show r2, not keep r1.
  it('loads the new run when the id changes on the same mounted route', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockListChecks.mockResolvedValue([check]);
    const r2: RunDetailType = {
      ...runDetail,
      id: 'r2',
      status: 'failed',
      checks_total: 0,
      checks_passed: 0,
      worst_severity: null,
      failure_reason: 'warehouse unreachable on r2',
      results: [],
    };
    mockGetRun.mockImplementation(async (id: string) => (id === 'r2' ? r2 : runDetail));

    render(
      <MemoryRouter initialEntries={['/results/r1']}>
        <Link to="/results/r2">open r2</Link>
        <Routes>
          <Route path="/results/:runId" element={<RunDetail />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => expect(screenRegion().getByText('warn')).toBeInTheDocument());

    await user.click(screen.getByRole('link', { name: 'open r2' }));

    await waitFor(() =>
      expect(screenRegion().getByText('warehouse unreachable on r2')).toBeInTheDocument(),
    );
    expect(mockGetRun).toHaveBeenLastCalledWith('r2');
    expect(screenRegion().queryByText('warn')).not.toBeInTheDocument();
  });
});
