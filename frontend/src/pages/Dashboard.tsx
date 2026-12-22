import {
  ApiOutlined,
  CheckCircleOutlined,
  FieldTimeOutlined,
  SafetyCertificateOutlined,
  ThunderboltOutlined,
} from '../components/shared/icons';
import { Alert, Col, Flex, Row, Segmented, Typography } from 'antd';
import { useState } from 'react';

import { getDashboardSummary } from '../api/dashboard';
import { Page } from '../components/layout/Page';
import { AssetHealthLead } from '../components/dashboard/AssetHealthLead';
import { CoveragePanel } from '../components/dashboard/CoveragePanel';
import { GetStartedPanel } from '../components/dashboard/GetStartedPanel';
import { WorkspaceDimensions } from '../components/dashboard/WorkspaceDimensions';
import { MetricCard } from '../components/dashboard/MetricCard';
import { formatDurationMs } from '../components/results/resultsFormat';
import { QualityTrends } from '../components/dashboard/QualityTrends';
import { RecentRuns } from '../components/dashboard/RecentRuns';
import { SuitePerformance } from '../components/dashboard/SuitePerformance';
import { WINDOW_PRESETS } from '../components/shared/windowPresets';
import { useAsyncData } from '../hooks/useAsyncData';

/** Enhanced Monitoring Dashboard (`/dashboard`, ADR 0022) — the post-login landing. */

/**
 * Range option label → trailing window in days for the summary query, shared with the Results date
 * filter (`WINDOW_PRESETS`, #349) so the two surfaces' 24h/7d/30d presets can't drift.
 */
type RangeLabel = (typeof WINDOW_PRESETS)[number]['label'];

function pct(value: number | null): string | null {
  return value === null ? null : `${value}`;
}

export function Dashboard() {
  const [range, setRange] = useState<RangeLabel>('Last 7 days');
  const days = WINDOW_PRESETS.find((r) => r.label === range)?.days ?? 7;
  // Re-fetch when the range changes: bump the fetcher via `reload` after the range state updates
  // (both batch into one render → the effect re-runs with the new window).
  const { state, reload } = useAsyncData(() => getDashboardSummary(days));

  const onRangeChange = (value: RangeLabel) => {
    setRange(value);
    reload();
  };

  const loading = state.status === 'loading';
  const summary = state.status === 'ok' ? state.data : null;
  const kpis = summary?.kpis ?? null;

  return (
    <Page gap={20}>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <div>
          <Typography.Title level={3} style={{ margin: 0 }}>
            Monitoring Dashboard
          </Typography.Title>
          <Typography.Text type="secondary">Your workspace data-quality health.</Typography.Text>
        </div>
        <Segmented<RangeLabel>
          value={range}
          onChange={onRangeChange}
          options={WINDOW_PRESETS.map((r) => r.label)}
        />
      </Flex>

      {/* PANEL-level failure, deliberately an inline Alert not a PageError (#910):
          the page keeps rendering asset health and the tiles below, so a full-page
          error illustration wedged in the middle would misdescribe what failed. */}
      {state.status === 'error' && (
        <Alert type="error" showIcon title="Failed to load dashboard" description={state.error} />
      )}

      <GetStartedPanel />

      {/* Asset-level health leads the dashboard (ADR 0034 navigation inversion,
          #773) — assets are what users reason about; the KPI/trends below stay. */}
      <AssetHealthLead />

      {/* One dimension across every asset — workspace-wide like the lead above, and
          labelled as such because the tiles below cover only the viewer's suites. */}
      <WorkspaceDimensions />
      <CoveragePanel />

      {/* Five tiles: stacked on phones, 2-up on small screens, 3+2 at xl+. */}
      <Row gutter={[16, 16]}>
        <Col xs={24} sm={12} xl={8}>
          <MetricCard
            label="Data Integrity Score"
            value={pct(kpis?.health_score ?? null)}
            unit="%"
            icon={<SafetyCertificateOutlined />}
            progress={kpis?.health_score ?? null}
            delta={kpis?.health_score_delta}
            deltaUnit=" pts"
            loading={loading}
          />
        </Col>
        <Col xs={24} sm={12} xl={8}>
          <MetricCard
            label="Pass Rate"
            value={pct(kpis?.pass_rate ?? null)}
            unit="%"
            icon={<CheckCircleOutlined />}
            progress={kpis?.pass_rate ?? null}
            delta={kpis?.pass_rate_delta}
            deltaUnit=" pts"
            loading={loading}
          />
        </Col>
        <Col xs={24} sm={12} xl={8}>
          <MetricCard
            label="Total Runs"
            value={kpis ? kpis.total_runs : null}
            icon={<ThunderboltOutlined />}
            delta={kpis?.total_runs_delta_pct}
            footnote={`Last ${days === 1 ? '24h' : `${days} days`}`}
            loading={loading}
          />
        </Col>
        <Col xs={24} sm={12} xl={12}>
          <MetricCard
            label="Avg. Duration"
            value={kpis?.avg_duration_ms != null ? formatDurationMs(kpis.avg_duration_ms) : null}
            icon={<FieldTimeOutlined />}
            delta={kpis?.avg_duration_delta_pct}
            deltaGoodWhen="down"
            footnote="Per run, this window"
            loading={loading}
          />
        </Col>
        <Col xs={24} sm={12} xl={12}>
          <MetricCard
            label="Active Connections"
            value={kpis ? kpis.active_connections : null}
            unit="operational"
            icon={<ApiOutlined />}
            loading={loading}
          />
        </Col>
      </Row>

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={15}>
          <QualityTrends trend={summary?.trend ?? []} />
        </Col>
        <Col xs={24} xl={9}>
          <SuitePerformance suites={summary?.suite_performance ?? []} />
        </Col>
      </Row>

      <RecentRuns />
    </Page>
  );
}
