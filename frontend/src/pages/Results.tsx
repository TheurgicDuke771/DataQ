import { PlayCircleOutlined } from '../components/shared/icons';
import {
  Alert,
  Button,
  Empty,
  Flex,
  Select,
  Spin,
  Switch,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';

import {
  listConnections,
  CONNECTION_ENVS,
  type ConnectionEnv,
  DATASOURCE_CATEGORIES,
  DATASOURCE_CATEGORY,
  DATASOURCE_CATEGORY_LABELS,
  type DatasourceCategory,
  envLabel,
} from '../api/connections';
import {
  listPipelineRuns,
  listRuns,
  triggeredByText,
  type PipelineRun,
  type Run,
  type RunListPage,
  type RunStatus,
  RUN_STATUSES,
} from '../api/runs';
import { listSuites } from '../api/suites';
import {
  ORCHESTRATION_PROVIDERS,
  type OrchestrationProvider,
  PROVIDER_LABELS,
} from '../api/triggerBindings';
import { Page } from '../components/layout/Page';
import { RunNowPanel } from '../components/runs/RunNowPanel';
import { boundedTextStyle, ellipsisColumn } from '../components/shared/ellipsisColumn';
import { Filter } from '../components/shared/Filter';
import { useAsyncData, type AsyncState } from '../hooks/useAsyncData';
import {
  formatDuration,
  formatTimestamp,
  isWithinWindowDays,
} from '../components/results/resultsFormat';
import { PageError } from '../components/feedback/PageError';
import { WINDOW_PRESETS } from '../components/shared/windowPresets';
import { RunChecksCell, RunStatusTag } from '../components/shared/StatusTag';
import { RowLink } from '../components/shared/RowLink';
import { ImportedTestsCell } from '../components/runs/ImportedTestsCell';
import { PageHeading } from '../components/layout/Headings';

const LIST_LIMIT = 200;

// Client-side pagination for the runs / pipeline-runs tables.
const ROWS_PER_PAGE = 20;
const tablePagination = (noun: string) => ({
  pageSize: ROWS_PER_PAGE,
  showSizeChanger: false,
  hideOnSinglePage: true,
  showTotal: (total: number) => `${total} ${noun}`,
});

/**
 * Date-window presets for the Results date filter (no true range picker → no dayjs dependency):
 * Results' own 'all' option prepended to the presets shared with the Dashboard range selector
 */
const DATE_WINDOWS = [{ value: 'all', label: 'All time' }, ...WINDOW_PRESETS] as const;
type DateWindow = (typeof DATE_WINDOWS)[number]['value'];

export function Results() {
  const [runNowOpen, setRunNowOpen] = useState(false);
  // The Pipeline runs tab starts a 30 s refresh of both tables the first time it opens, and it
  // keeps going on the Runs tab; this switch pauses it (WCAG 2.2.2).
  const [refreshing, setRefreshing] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(true);
  // Runs fetch lifted from the tabs (#349): RunsTab and PipelineRunsTab both need the same
  // `listRuns` page — the latter only to correlate triggered DQ runs.
  const { state: runsState, reload: reloadRuns } = useAsyncData(() =>
    listRuns({ limit: LIST_LIMIT }),
  );
  // Last-good runs snapshot (#1114 review).
  const [lastGoodRuns, setLastGoodRuns] = useState<RunListPage | null>(null);
  // Adjust state during render (React's documented pattern for "remember the latest X"), not in an
  // effect — an effect would commit the stale render first and only fix it up a tick later.
  if (runsState.status === 'ok' && runsState.data !== lastGoodRuns) {
    setLastGoodRuns(runsState.data);
  }
  return (
    <Page>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <PageHeading>Results</PageHeading>
        <Flex align="center" gap={16} wrap>
          {refreshing && (
            <label className="dq-auto-refresh">
              <Switch size="small" checked={autoRefresh} onChange={setAutoRefresh} />
              <Typography.Text type="secondary">Refresh every 30 s</Typography.Text>
            </label>
          )}
          <Button type="primary" icon={<PlayCircleOutlined />} onClick={() => setRunNowOpen(true)}>
            Run now
          </Button>
        </Flex>
      </Flex>
      <RunNowPanel open={runNowOpen} onClose={() => setRunNowOpen(false)} />
      <Tabs
        defaultActiveKey="runs"
        onChange={(key) => {
          if (key === 'pipelines') setRefreshing(true);
        }}
        items={[
          {
            key: 'runs',
            label: 'Runs',
            children: (
              <RunsTab runsState={runsState} lastGoodRuns={lastGoodRuns} reloadRuns={reloadRuns} />
            ),
          },
          {
            key: 'pipelines',
            label: 'Pipeline runs',
            children: (
              <PipelineRunsTab
                runsState={runsState}
                reloadRuns={reloadRuns}
                autoRefresh={autoRefresh}
              />
            ),
          },
        ]}
      />
    </Page>
  );
}

// ───────────────────────────── Runs tab ─────────────────────────────

/** Per-suite facts the run filters need: display name + the env / datasource
 *  category of the suite's connection (a run only carries `suite_id`). */
interface SuiteMeta {
  name: string;
  env: ConnectionEnv | null;
  category: DatasourceCategory | null;
}

function RunsTab({
  runsState: state,
  lastGoodRuns,
  reloadRuns,
}: {
  runsState: AsyncState<RunListPage>;
  /**
   * The last successfully-loaded runs page, tracked by the parent (#1114) — non-null once any
   * fetch has ever succeeded, regardless of `state`'s current status.
   */
  lastGoodRuns: RunListPage | null;
  reloadRuns: () => void;
}) {
  // Runs come from the parent (shared with PipelineRunsTab, #349); fetch the accessible suites +
  // connections locally (for id→name and the env / datasource of each suite).
  const navigate = useNavigate();
  const { state: suitesState } = useAsyncData(() => listSuites());
  const { state: connectionsState } = useAsyncData(() => listConnections());

  const [status, setStatus] = useState<RunStatus | 'all'>('all');
  const [suiteId, setSuiteId] = useState<string | 'all'>('all');
  const [env, setEnv] = useState<ConnectionEnv | 'all'>('all');
  const [category, setCategory] = useState<DatasourceCategory | 'all'>('all');
  const [dateWindow, setDateWindow] = useState<DateWindow>('all');

  // suite_id → { name, env, datasource category }, joining suites to their
  // connection. Missing connection (still loading / inaccessible) → null facts.
  const suiteMeta = useMemo(() => {
    const map = new Map<string, SuiteMeta>();
    if (suitesState.status !== 'ok') return map;
    const conns = connectionsState.status === 'ok' ? connectionsState.data : [];
    const connById = new Map(conns.map((c) => [c.id, c]));
    for (const s of suitesState.data) {
      const conn = connById.get(s.connection_id);
      map.set(s.id, {
        name: s.name,
        env: conn?.env ?? null,
        category: conn ? DATASOURCE_CATEGORY[conn.type] : null,
      });
    }
    return map;
  }, [suitesState, connectionsState]);

  // Suite options sorted by name — the filter offers every accessible suite, not
  // only those with runs in the current page.
  const suiteOptions = useMemo(
    () =>
      [...suiteMeta.entries()]
        .map(([id, meta]) => ({ value: id, label: meta.name }))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [suiteMeta],
  );

  // The data to render: the live 'ok' page, or — on 'error' — the last page that DID load, if any
  // (#1114).
  const runsData = state.status === 'ok' ? state.data : lastGoodRuns;
  const backgroundRunsFailed = state.status === 'error' && runsData !== null;
  // Honest truncation (#1108) — the same disclosure the Pipeline tab makes, and the reason `/runs`
  // gained `X-Total-Count` at all.
  const runsTruncated = runsData !== null && runsData.items.length < runsData.total;

  if (state.status === 'loading') return <Spin description="Loading runs…" size="large" />;
  if (state.status === 'error' && runsData === null) {
    return (
      <PageError
        headingLevel={2}
        error={state.error}
        kind={state.kind}
        httpStatus={state.httpStatus}
        requestId={state.requestId}
        onRetry={reloadRuns}
      />
    );
  }

  const windowDays = dateWindow === 'all' ? null : Number(dateWindow);
  const runs = (runsData?.items ?? []).filter((r: Run) => {
    if (status !== 'all' && r.status !== status) return false;
    if (suiteId !== 'all' && r.suite_id !== suiteId) return false;
    // Keep runs with unknown env/datasource visible under any filter — a shared-suite viewer may
    // lack access to the underlying connection (meta is null), and listRuns is already suite-
    // scoped.
    const meta = suiteMeta.get(r.suite_id);
    if (env !== 'all' && meta?.env != null && meta.env !== env) return false;
    if (category !== 'all' && meta?.category != null && meta.category !== category) return false;
    if (windowDays !== null && !isWithinWindowDays(r.started_at ?? r.created_at, windowDays))
      return false;
    return true;
  });

  const columns: ColumnsType<Run> = [
    {
      title: 'Suite',
      dataIndex: 'suite_id',
      render: (id: string, run: Run) => (
        <RowLink to={`/results/${run.id}`}>
          {suiteMeta.get(id)?.name ?? <Typography.Text code>{id.slice(0, 8)}</Typography.Text>}
        </RowLink>
      ),
    },
    {
      title: 'Status',
      dataIndex: 'status',
      width: 120,
      render: (s: RunStatus) => <RunStatusTag status={s} />,
    },
    {
      // Data-quality outcome (passed/total), coloured by worst severity — distinct from the
      // execution Status.
      title: 'Checks',
      width: 100,
      render: (_: unknown, run: Run) => <RunChecksCell run={run} />,
    },
    { title: 'Triggered by', render: (_: unknown, run: Run) => triggeredByText(run) },
    {
      title: 'Started',
      dataIndex: 'started_at',
      render: (t: string | null) => formatTimestamp(t),
    },
    {
      title: 'Duration',
      width: 110,
      render: (_: unknown, run: Run) => formatDuration(run.started_at, run.finished_at),
    },
  ];

  // Env / datasource are derived from the suite→connection join (suiteMeta), so both fetches must
  // succeed before those two filters can compute anything.
  const metaReady = suitesState.status === 'ok' && connectionsState.status === 'ok';
  const metaFailed = suitesState.status === 'error' || connectionsState.status === 'error';

  return (
    <Flex vertical gap={16}>
      {backgroundRunsFailed && (
        <Alert
          type="warning"
          showIcon
          title="Showing the last loaded runs"
          description="A background refresh of the runs list failed, so this table may be slightly out of date. Retrying automatically."
        />
      )}
      {metaFailed && (
        <Alert
          type="warning"
          showIcon
          title="Environment / datasource filters unavailable"
          description="Couldn't load suites or connections, so runs can't be filtered by environment or datasource. All runs are still shown."
        />
      )}
      {runsTruncated && runsData !== null && (
        <Alert
          type="info"
          showIcon
          title={`Loaded the ${runsData.items.length} most recent of ${runsData.total} runs`}
          description="The filters below only narrow what's already loaded, so older runs can't be reached from this page."
        />
      )}
      <Flex gap={16} align="flex-end" wrap="wrap">
        <Filter label="Status">
          <Select<RunStatus | 'all'>
            value={status}
            onChange={setStatus}
            style={{ width: 150 }}
            options={[
              { value: 'all', label: 'All' },
              ...RUN_STATUSES.map((s) => ({ value: s, label: s })),
            ]}
          />
        </Filter>
        <Filter label="Suite">
          <Select<string | 'all'>
            value={suiteId}
            onChange={setSuiteId}
            style={{ width: 220 }}
            showSearch={{ optionFilterProp: 'label' }}
            options={[{ value: 'all', label: 'All suites' }, ...suiteOptions]}
          />
        </Filter>
        <Filter label="Environment">
          <Select<ConnectionEnv | 'all'>
            value={env}
            onChange={setEnv}
            disabled={!metaReady}
            loading={!metaReady && !metaFailed}
            style={{ width: 130 }}
            options={[
              { value: 'all', label: 'All' },
              ...CONNECTION_ENVS.map((e) => ({ value: e, label: envLabel(e) })),
            ]}
          />
        </Filter>
        <Filter label="Datasource">
          <Select<DatasourceCategory | 'all'>
            value={category}
            onChange={setCategory}
            disabled={!metaReady}
            loading={!metaReady && !metaFailed}
            style={{ width: 160 }}
            options={[
              { value: 'all', label: 'All' },
              ...DATASOURCE_CATEGORIES.map((c) => ({
                value: c,
                label: DATASOURCE_CATEGORY_LABELS[c],
              })),
            ]}
          />
        </Filter>
        <Filter label="Date">
          <Select<DateWindow>
            value={dateWindow}
            onChange={setDateWindow}
            style={{ width: 150 }}
            options={DATE_WINDOWS.map((w) => ({ value: w.value, label: w.label }))}
          />
        </Filter>
      </Flex>
      <Table<Run>
        scroll={{ x: 'max-content' }}
        rowKey="id"
        columns={columns}
        dataSource={runs}
        pagination={tablePagination('runs')}
        locale={{ emptyText: <Empty description="No runs match these filters." /> }}
        onRow={(run) => ({
          onClick: () => navigate(`/results/${run.id}`),
          style: { cursor: 'pointer' },
        })}
      />
    </Flex>
  );
}

// ─────────────────────────── Pipeline runs tab ──────────────────────

/** Pipeline-runs auto-poll cadence — orchestrator runs move on the minute scale,
 *  so 30s keeps the panel near-live without hammering the API. */
const PIPELINE_POLL_MS = 30_000;

function PipelineRunsTab({
  runsState,
  reloadRuns,
  autoRefresh = true,
  pollMs = PIPELINE_POLL_MS,
}: {
  runsState: AsyncState<RunListPage>;
  reloadRuns: () => void;
  autoRefresh?: boolean;
  pollMs?: number;
}) {
  // Pipeline runs fetched locally; the DQ runs they may have triggered come from the parent (shared
  // with RunsTab, #349).
  const { state, reload } = useAsyncData(() => listPipelineRuns({ limit: LIST_LIMIT }));
  const [provider, setProvider] = useState<'all' | OrchestrationProvider>('all');
  const [dateWindow, setDateWindow] = useState<DateWindow>('all');

  // Refresh both sources on the poll cadence; `reload` keeps the current rows
  // visible across the refetch (no flash back to the spinner).
  useEffect(() => {
    if (!autoRefresh) return;
    const id = setInterval(() => {
      reload();
      reloadRuns();
    }, pollMs);
    return () => clearInterval(id);
  }, [reload, reloadRuns, pollMs, autoRefresh]);

  // The server correlates pipeline runs to the DQ runs they spawned (one per
  // binding) and fails closed on a colliding trigger marker; this page only
  // resolves those ids against the runs it has loaded.
  const runsById = useMemo(() => {
    const map = new Map<string, Run>();
    if (runsState.status !== 'ok') return map;
    for (const r of runsState.data.items) map.set(r.id, r);
    return map;
  }, [runsState]);

  if (state.status === 'loading') return <Spin description="Loading pipeline runs…" size="large" />;
  if (state.status === 'error') {
    return (
      <PageError
        headingLevel={2}
        error={state.error}
        kind={state.kind}
        httpStatus={state.httpStatus}
        requestId={state.requestId}
        onRetry={reload}
      />
    );
  }

  const { items: pipelineRuns, total } = state.data;
  // Honest truncation (#1108): the tab fetches a single `LIST_LIMIT`-row page.
  const truncated = pipelineRuns.length < total;

  const windowDays = dateWindow === 'all' ? null : Number(dateWindow);
  const rows = pipelineRuns.filter((p) => {
    if (provider !== 'all' && p.provider !== provider) return false;
    if (windowDays !== null && !isWithinWindowDays(p.started_at ?? p.created_at, windowDays))
      return false;
    return true;
  });

  const columns: ColumnsType<PipelineRun> = [
    {
      title: 'Provider',
      dataIndex: 'provider',
      width: 140,
      render: (p: OrchestrationProvider) => <Tag>{PROVIDER_LABELS[p]}</Tag>,
    },
    { title: 'Pipeline / DAG', dataIndex: 'pipeline_or_dag_id' },
    {
      // The provider's own run id — the handle for cross-referencing this run in ADF / Airflow when
      // debugging.
      title: 'Provider run',
      dataIndex: 'provider_run_id',
      width: 200,
      render: (v: string) => (
        <Typography.Text code copyable={{ text: v }} style={{ fontSize: 12 }}>
          <Tooltip title={v}>
            <span style={boundedTextStyle(120)}>{v}</span>
          </Tooltip>
        </Typography.Text>
      ),
    },
    { title: 'Env', dataIndex: 'env', width: 80, render: (e: string) => e.toUpperCase() },
    {
      title: 'Status',
      dataIndex: 'status',
      width: 110,
      render: (s: string) => <RunStatusTag status={s} />,
    },
    // Next to the status it explains: it is why someone opens this tab, and as the last column it
    // sat past the table's scroll edge even at 1440 px.
    ellipsisColumn<PipelineRun>('Failure reason', 'failure_reason', 260),
    {
      title: 'DQ run',
      width: 160,
      render: (_: unknown, p: PipelineRun) => {
        const triggered = (p.triggered_run_ids ?? [])
          .map((id) => runsById.get(id))
          .filter((r): r is Run => r !== undefined);
        if (triggered.length === 0) return <Typography.Text type="secondary">—</Typography.Text>;
        return (
          <Flex gap={6} wrap="wrap">
            {triggered.map((r) => (
              <RowLink key={r.id} to={`/results/${r.id}`}>
                <RunStatusTag status={r.status} />
              </RowLink>
            ))}
          </Flex>
        );
      },
    },
    {
      // ADR 0057: a dbt build's own tests, evaluated by dbt and recorded by DataQ. Their runs are
      // not "DQ runs" the pipeline triggered, so they get their own column.
      title: 'Imported tests',
      width: 200,
      render: (_: unknown, p: PipelineRun) => (
        <ImportedTestsCell
          state={p.test_results_import}
          runIds={p.imported_run_ids ?? []}
          runsById={runsById}
        />
      ),
    },
    {
      title: 'Started',
      dataIndex: 'started_at',
      render: (t: string | null) => formatTimestamp(t),
    },
  ];

  // The DQ-run column joins against listRuns; if that fetch failed, every row
  // would show '—' — a confidently-wrong "no triggered runs". Flag it instead. (#348)
  const runsJoinFailed = runsState.status === 'error';

  return (
    <Flex vertical gap={16}>
      {runsJoinFailed && (
        <Alert
          type="warning"
          showIcon
          title="Triggered DQ runs unavailable"
          description="Couldn't load DataQ runs, so the “DQ run” column can't show which runs each pipeline triggered. Pipeline runs below are still accurate."
        />
      )}
      {truncated && (
        <Alert
          type="info"
          showIcon
          title={`Loaded the ${pipelineRuns.length} most recent of ${total} pipeline runs`}
          // Deliberately NOT "narrow the filters to see older runs": the provider and date selects
          // below are client-side over this already-loaded page.
          description="The filters below only narrow what's already loaded, so older pipeline runs can't be reached from this page."
        />
      )}
      <Flex gap={12} align="flex-end" wrap>
        <Filter label="Provider">
          <Select<'all' | OrchestrationProvider>
            value={provider}
            onChange={setProvider}
            style={{ width: 180 }}
            aria-label="Provider"
            options={[
              { value: 'all', label: 'All' },
              ...ORCHESTRATION_PROVIDERS.map((p) => ({ value: p, label: PROVIDER_LABELS[p] })),
            ]}
          />
        </Filter>
        <Filter label="Date">
          <Select<DateWindow>
            value={dateWindow}
            onChange={setDateWindow}
            style={{ width: 150 }}
            options={DATE_WINDOWS.map((w) => ({ value: w.value, label: w.label }))}
          />
        </Filter>
      </Flex>
      <Table<PipelineRun>
        scroll={{ x: 'max-content' }}
        rowKey="id"
        columns={columns}
        dataSource={rows}
        pagination={tablePagination('pipeline runs')}
        locale={{ emptyText: <Empty description="No pipeline runs monitored yet." /> }}
      />
    </Flex>
  );
}
