import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { IncidentDetail, IncidentEvidence } from '../../src/api/incidents';
import { getIncident } from '../../src/api/incidents';
import { IncidentEvidenceDrawer } from '../../src/components/assets/IncidentEvidenceDrawer';

// The drawer's asset refs use AssetLink, which navigates via react-router — every render needs a
// Router ancestor, same as any other test that renders it (RunDetail.test.tsx, IncidentsPanel).
function renderDrawer(incidentId: string | null, onClose = vi.fn()) {
  return render(
    <MemoryRouter>
      <IncidentEvidenceDrawer incidentId={incidentId} onClose={onClose} />
    </MemoryRouter>,
  );
}

// `blastRadiusAssetsAndQualifiers` is a pure normalizer the component itself calls — real
// implementation kept via `importOriginal` rather than re-mocked, so only the two network calls
// are stubbed.
vi.mock('../../src/api/incidents', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/incidents')>();
  return {
    ...actual,
    getIncident: vi.fn(),
    getIncidentNarrative: vi.fn().mockResolvedValue({
      narrative: null,
      invocation_id: null,
      generated_at: null,
      withheld_reason: null,
    }),
  };
});
const mockGetIncident = vi.mocked(getIncident);

function fullEvidence(): IncidentEvidence {
  return {
    generated_at: '2026-08-20T10:00:00Z',
    check: {
      id: 'chk-1',
      name: 'order_id not null',
      expectation_type: 'expect_column_values_to_not_be_null',
      kind: 'expectation',
    },
    asset: { id: 'a1', namespace: 'snowflake://acct', name: 'ORDERS', env: 'prod' },
    failing_result: {
      status: 'fail',
      metric_value: 4.2,
      observed_value: { unexpected_percent: 4.2 },
      expected_value: null,
    },
    metric_trend: [
      { status: 'fail', metric_value: 4.2, created_at: '2026-08-20T09:00:00Z', run_id: 'r1' },
      { status: 'pass', metric_value: 0, created_at: '2026-08-19T09:00:00Z', run_id: 'r0' },
    ],
    sibling_checks: [{ check_name: 'order_total positive', status: 'pass' }],
    upstream_pipeline_run: {
      provider: 'adf',
      pipeline_or_dag_id: 'pl_orders',
      provider_run_id: 'run-77',
      status: 'succeeded',
      started_at: '2026-08-20T08:00:00Z',
      finished_at: '2026-08-20T08:10:00Z',
      duration_seconds: 600,
      delay_seconds_vs_history: 120,
    },
    downstream_blast_radius: [
      { id: 'a2', namespace: 'snowflake://acct', name: 'ORDER_SUMMARY', env: 'prod' },
    ],
    profile_diff: null,
  };
}

function detail(evidence: IncidentEvidence | null): IncidentDetail {
  return {
    id: 'inc-1',
    asset_id: 'a1',
    check_id: 'chk-1',
    suite_id: 's1',
    status: 'open',
    resolved_by: null,
    occurrence_count: 2,
    created_at: '2026-08-20T09:00:00Z',
    last_seen_at: '2026-08-20T09:00:00Z',
    acknowledged_at: null,
    resolved_at: null,
    check_name: 'order_id not null',
    asset_namespace: 'snowflake://acct',
    asset_name: 'ORDERS',
    latest_status: 'fail',
    acknowledged_by: null,
    resolved_by_user_id: null,
    prior_incident_id: null,
    acknowledge_note: null,
    resolution_note: null,
    evidence,
  };
}

afterEach(() => vi.clearAllMocks());

describe('IncidentEvidenceDrawer', () => {
  it('renders nothing fetched when incidentId is null (drawer closed)', () => {
    renderDrawer(null);
    expect(mockGetIncident).not.toHaveBeenCalled();
    expect(screen.queryByText('Incident evidence')).not.toBeInTheDocument();
  });

  it('renders every populated layer of a full evidence card', async () => {
    mockGetIncident.mockResolvedValue(detail(fullEvidence()));
    renderDrawer('inc-1');

    expect(await screen.findByText('order_id not null')).toBeInTheDocument();
    expect(screen.getByText('expect_column_values_to_not_be_null')).toBeInTheDocument();
    // The asset ref (AssetRef) splits namespace/name and env across nested elements — assert by
    // substring, like the blast-radius assertion below — plus its navigable AssetLink.
    expect(screen.getAllByText(/snowflake:\/\/acct\.ORDERS/).length).toBeGreaterThan(0);
    expect(screen.getAllByText('Asset').length).toBeGreaterThan(0);
    // Failing result.
    expect(screen.getAllByText('fail').length).toBeGreaterThan(0);
    // Metric trend — both rows render.
    expect(screen.getByText('order_total positive')).toBeInTheDocument();
    // Upstream pipeline.
    expect(screen.getByText('pl_orders')).toBeInTheDocument();
    expect(screen.getByText('run-77')).toBeInTheDocument();
    expect(screen.getByText('+120s')).toBeInTheDocument();
    // Blast radius.
    expect(screen.getByText(/ORDER_SUMMARY/)).toBeInTheDocument();
    // profile_diff is null in the fixture — must say so explicitly, not render blank.
    expect(screen.getByText(/Not available — not implemented yet/)).toBeInTheDocument();
    expect(mockGetIncident).toHaveBeenCalledWith('inc-1');
  });

  it('marks a withheld failing metric and trend point Masked, not as a missing value', async () => {
    const evidence = fullEvidence();
    const failing = evidence.failing_result;
    if (!failing) throw new Error('fixture has a failing result');
    evidence.failing_result = {
      ...failing,
      metric_value: null,
      metric_value_redaction: 'own_tag',
    };
    evidence.metric_trend = [
      {
        status: 'fail',
        metric_value: null,
        metric_value_redaction: 'own_tag',
        created_at: '2026-08-20T09:00:00Z',
        run_id: 'r1',
      },
    ];
    mockGetIncident.mockResolvedValue(detail(evidence));
    renderDrawer('inc-1');

    await screen.findByText('order_id not null');
    expect(screen.getAllByText('Masked')).toHaveLength(2);
  });

  it('renders an explicit "Not available" for every null layer (a layer failure), not blank', async () => {
    mockGetIncident.mockResolvedValue(
      detail({
        generated_at: '2026-08-20T10:00:00Z',
        check: null,
        asset: null,
        failing_result: null,
        metric_trend: null,
        sibling_checks: null,
        upstream_pipeline_run: null,
        downstream_blast_radius: null,
        profile_diff: null,
      }),
    );
    renderDrawer('inc-1');

    await screen.findByText('Captured', { exact: false });
    // One "Not available" per null layer: check&asset, failing result, metric trend, siblings,
    // upstream pipeline (with its own reason), blast radius, profile diff.
    const notAvailable = screen.getAllByText(/Not available/);
    expect(notAvailable.length).toBeGreaterThanOrEqual(7);
    expect(
      screen.getByText(/Not available — not triggered by a monitored pipeline/),
    ).toBeInTheDocument();
  });

  it('distinguishes an empty metric trend / siblings / blast radius from a null (failed) layer', async () => {
    mockGetIncident.mockResolvedValue(
      detail({
        ...fullEvidence(),
        metric_trend: [],
        sibling_checks: [],
        downstream_blast_radius: [],
      }),
    );
    renderDrawer('inc-1');

    expect(
      await screen.findByText('No prior readings recorded for this check.'),
    ).toBeInTheDocument();
    expect(screen.getByText('No other checks ran alongside this one.')).toBeInTheDocument();
    expect(screen.getByText('No downstream assets recorded.')).toBeInTheDocument();
  });

  // #1990: a suspended-prune (or failing/stale/coarse) lineage source qualifies the blast
  // radius the same way `get_asset`'s `lineage.qualified_by` does.
  it('warns when the blast radius carries a lineage-source qualifier', async () => {
    mockGetIncident.mockResolvedValue(
      detail({
        ...fullEvidence(),
        downstream_blast_radius: {
          assets: [{ id: 'a2', namespace: 'snowflake://acct', name: 'ORDER_SUMMARY', env: 'prod' }],
          qualified_by: [
            "warehouse lineage on 'warehouse-dev' has never pruned removed edges — edges below " +
              'may include dependencies that no longer exist (new edges are still discovered ' +
              'normally, so this is a risk of EXTRA edges, not missing ones)',
          ],
        },
      }),
    );
    renderDrawer('inc-1');

    expect(await screen.findByText('Lineage source may be unreliable')).toBeInTheDocument();
    expect(screen.getByText(/risk of EXTRA edges, not missing ones/)).toBeInTheDocument();
    // The assets themselves still render — a qualifier hedges the answer, it doesn't hide it.
    expect(screen.getByText(/ORDER_SUMMARY/)).toBeInTheDocument();
  });

  it('renders a legacy bare-array blast radius (pre-#1990) with no qualifier warning', async () => {
    mockGetIncident.mockResolvedValue(detail(fullEvidence()));
    renderDrawer('inc-1');

    await screen.findByText(/ORDER_SUMMARY/);
    expect(screen.queryByText('Lineage source may be unreliable')).not.toBeInTheDocument();
  });

  it('shows an explicit reason when delay_seconds_vs_history has no baseline', async () => {
    const evidence = fullEvidence();
    const pipeline = evidence.upstream_pipeline_run;
    if (!pipeline) throw new Error('fixture must carry an upstream_pipeline_run');
    mockGetIncident.mockResolvedValue(
      detail({
        ...evidence,
        upstream_pipeline_run: { ...pipeline, delay_seconds_vs_history: null },
      }),
    );
    renderDrawer('inc-1');

    expect(
      await screen.findByText(/Not available — no completed prior run to compare against/),
    ).toBeInTheDocument();
  });

  it('names the pipeline that triggered the run when its pipeline run is not recorded', async () => {
    mockGetIncident.mockResolvedValue(
      detail({
        ...fullEvidence(),
        upstream_pipeline_run: null,
        pipeline_trigger: {
          triggered: true,
          provider: 'adf',
          marker: 'adf:dataq_gate_fail:f53aff52',
          pipeline_run: 'not_recorded',
        },
      }),
    );
    renderDrawer('inc-1');

    expect(await screen.findByText('adf:dataq_gate_fail:f53aff52')).toBeInTheDocument();
    expect(screen.getByText(/not recorded in DataQ yet/)).toBeInTheDocument();
    expect(screen.queryByText(/not triggered by a/)).not.toBeInTheDocument();
  });

  it('says a run with no pipeline trigger was manual or scheduled', async () => {
    mockGetIncident.mockResolvedValue(
      detail({
        ...fullEvidence(),
        upstream_pipeline_run: null,
        pipeline_trigger: { triggered: false },
      }),
    );
    renderDrawer('inc-1');

    expect(
      await screen.findByText(
        /Not available — not triggered by a pipeline \(a manual or scheduled run\)/,
      ),
    ).toBeInTheDocument();
  });

  it('hedges when the trigger layer itself could not be built', async () => {
    mockGetIncident.mockResolvedValue(
      detail({ ...fullEvidence(), upstream_pipeline_run: null, pipeline_trigger: null }),
    );
    renderDrawer('inc-1');

    expect(
      await screen.findByText(/Not available — not triggered by a monitored pipeline, or/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/a manual or scheduled run\)/)).not.toBeInTheDocument();
  });

  it('shows an empty-card state when the incident has no evidence recorded at all', async () => {
    mockGetIncident.mockResolvedValue(detail(null));
    renderDrawer('inc-1');

    expect(
      await screen.findByText('No evidence card recorded for this incident.'),
    ).toBeInTheDocument();
  });

  it('surfaces a load error', async () => {
    mockGetIncident.mockRejectedValue(new Error('boom'));
    renderDrawer('inc-1');

    expect(await screen.findByText('Failed to load incident evidence')).toBeInTheDocument();
  });

  it('refetches when the incident id changes while the drawer stays open', async () => {
    mockGetIncident.mockImplementation(() => Promise.resolve(detail(fullEvidence())));
    const { rerender } = renderDrawer('inc-1');
    await screen.findByText('order_id not null');
    expect(mockGetIncident).toHaveBeenCalledWith('inc-1');

    rerender(
      <MemoryRouter>
        <IncidentEvidenceDrawer incidentId="inc-2" onClose={vi.fn()} />
      </MemoryRouter>,
    );
    await within(screen.getByRole('dialog')).findByText('order_id not null');
    expect(mockGetIncident).toHaveBeenCalledWith('inc-2');
  });
});

describe('IncidentEvidenceDrawer ownership (ADR 0056)', () => {
  it('names the assignee and how many owners were told, and how many were left out', async () => {
    mockGetIncident.mockResolvedValue({
      ...detail(fullEvidence()),
      assignee: { id: 'u1', email: 'ada@acme.io', display_name: 'Ada' },
      assignee_has_access: true,
      owner_notifications_sent: 20,
      owner_notifications_capped: 4,
    });
    renderDrawer('inc-1');
    expect(await screen.findByText('Ada')).toBeInTheDocument();
    expect(
      screen.getByText(
        '20 asset owners were notified in the app; 4 more were left out by the notification limits.',
      ),
    ).toBeInTheDocument();
  });

  it('tells "nobody owns it" apart from "routing did not run"', async () => {
    mockGetIncident.mockResolvedValue({
      ...detail(null),
      owner_notifications_sent: 0,
      owner_notifications_capped: 0,
    });
    const { unmount } = renderDrawer('inc-1');
    expect(await screen.findByText('Unassigned')).toBeInTheDocument();
    expect(screen.getByText(/^Nobody owns this asset or anything downstream/)).toBeInTheDocument();
    unmount();

    mockGetIncident.mockResolvedValue(detail(null));
    renderDrawer('inc-2');
    expect(await screen.findByText(/^Owner routing did not run for it/)).toBeInTheDocument();
  });
});
