import { Alert, Button, Empty, Flex, Input, Select, Table, Typography } from 'antd';
import { Drawer } from '../shared/Drawer';
import type { ColumnsType } from 'antd/es/table';
import { useEffect, useState } from 'react';

import { listRuns, RUN_STATUSES, type Run, type RunStatus, triggeredByText } from '../../api/runs';
import { errorMessage } from '../../utils/errors';
import { formatTimestamp } from '../results/resultsFormat';
import { RunChecksCell, RunStatusTag } from '../shared/StatusTag';

const PAGE_SIZE = 10;

/** `triggered_by` kinds the picker can filter on (the marker prefix the API matches). */
const TRIGGER_KINDS = [
  { value: 'manual', label: 'Manual' },
  { value: 'schedule', label: 'Schedule' },
  { value: 'mcp', label: 'MCP' },
  { value: 'probe', label: 'Probe' },
  { value: 'suite', label: 'Suite' },
  { value: 'adf', label: 'ADF' },
  { value: 'airflow', label: 'Airflow' },
  { value: 'dbt', label: 'dbt' },
] as const;

/** A `<input type="date">` value as the local-midnight instant it starts, `days` days later. */
function localDayStart(value: string, days = 0): string | undefined {
  if (!value) return undefined;
  const [y, m, d] = value.split('-').map(Number);
  if (!y || !m || !d) return undefined;
  return new Date(y, m - 1, d + days).toISOString();
}

/**
 * Every run of a suite as the other side of a comparison — the "Compare with…" menu only lists the
 * 20 most recent. A server-paged table, filtered by status, trigger and creation date; the run the
 * page is already showing never appears.
 */
export function CompareRunPicker({
  open,
  suiteId,
  currentRunId,
  onPick,
  onClose,
}: {
  open: boolean;
  suiteId: string;
  currentRunId: string;
  onPick: (run: Run) => void;
  onClose: () => void;
}) {
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState<RunStatus>();
  const [trigger, setTrigger] = useState<string>();
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  // The last read to settle, keyed by the query it answered: `loading` is "the current query has
  // no answer yet", so a filter change shows the old rows as loading rather than as the answer.
  const [settled, setSettled] = useState<{
    key: string;
    data?: { items: Run[]; total: number };
    error?: string;
  } | null>(null);

  const query = {
    suite_id: suiteId,
    exclude_run_id: currentRunId,
    status,
    trigger,
    created_from: localDayStart(from),
    created_until: localDayStart(to, 1),
    limit: PAGE_SIZE,
    offset: (page - 1) * PAGE_SIZE,
  };
  const key = JSON.stringify(query);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    listRuns(JSON.parse(key) as typeof query).then(
      (data) => {
        if (!cancelled) setSettled({ key, data });
      },
      (err: unknown) => {
        if (!cancelled) setSettled({ key, error: errorMessage(err) });
      },
    );
    return () => {
      cancelled = true;
    };
  }, [open, key]);

  const loading = settled?.key !== key;
  const data = settled?.data ?? null;
  const error = settled?.key === key ? (settled.error ?? null) : null;

  const filtered = Boolean(status || trigger || from || to);
  const reset = () => {
    setStatus(undefined);
    setTrigger(undefined);
    setFrom('');
    setTo('');
    setPage(1);
  };
  // A filter change starts from the first page: the old page number may not exist any more.
  const onFilter = (apply: () => void) => {
    apply();
    setPage(1);
  };

  const label = (r: Run) => formatTimestamp(r.started_at ?? r.created_at);
  const columns: ColumnsType<Run> = [
    { title: 'Started', key: 'started', render: (_, r) => label(r) },
    { title: 'Status', key: 'status', render: (_, r) => <RunStatusTag status={r.status} /> },
    { title: 'Checks', key: 'checks', render: (_, r) => <RunChecksCell run={r} /> },
    { title: 'Triggered by', key: 'trigger', render: (_, r) => triggeredByText(r) },
    {
      title: 'Action',
      key: 'action',
      render: (_, r) => (
        <Button
          size="small"
          onClick={() => onPick(r)}
          aria-label={`Compare with the run started ${label(r)}`}
        >
          Compare
        </Button>
      ),
    },
  ];

  return (
    <Drawer
      title="Compare with another run"
      open={open}
      onClose={onClose}
      size={760}
      destroyOnHidden
    >
      <Flex vertical gap={16}>
        <Typography.Paragraph type="secondary" style={{ margin: 0 }}>
          Pick any other run of this suite. The earlier of the two is the base, so the deltas read
          as what changed since.
        </Typography.Paragraph>
        <Flex gap={12} wrap align="end">
          <label>
            <Typography.Text type="secondary">Status</Typography.Text>
            <br />
            <Select
              aria-label="Filter by status"
              allowClear
              placeholder="Any status"
              style={{ width: 150 }}
              value={status}
              onChange={(v?: RunStatus) => onFilter(() => setStatus(v))}
              options={RUN_STATUSES.map((s) => ({ value: s, label: s }))}
            />
          </label>
          <label>
            <Typography.Text type="secondary">Triggered by</Typography.Text>
            <br />
            <Select
              aria-label="Filter by trigger"
              allowClear
              placeholder="Any trigger"
              style={{ width: 150 }}
              value={trigger}
              onChange={(v?: string) => onFilter(() => setTrigger(v))}
              options={TRIGGER_KINDS.map((t) => ({ value: t.value, label: t.label }))}
            />
          </label>
          <label>
            <Typography.Text type="secondary">From</Typography.Text>
            <br />
            <Input
              type="date"
              aria-label="Created on or after"
              style={{ width: 160 }}
              value={from}
              max={to || undefined}
              onChange={(e) => onFilter(() => setFrom(e.target.value))}
            />
          </label>
          <label>
            <Typography.Text type="secondary">To</Typography.Text>
            <br />
            <Input
              type="date"
              aria-label="Created on or before"
              style={{ width: 160 }}
              value={to}
              min={from || undefined}
              onChange={(e) => onFilter(() => setTo(e.target.value))}
            />
          </label>
          <Button onClick={reset} disabled={!filtered}>
            Clear filters
          </Button>
        </Flex>
        <div role="status" className="dq-sr-only">
          {loading ? 'Loading runs' : `${data?.total ?? 0} runs match`}
        </div>
        {error && <Alert type="error" showIcon title={`Could not load runs: ${error}`} />}
        <Table<Run>
          size="small"
          rowKey="id"
          columns={columns}
          dataSource={data?.items ?? []}
          loading={loading}
          pagination={{
            current: page,
            pageSize: PAGE_SIZE,
            total: data?.total ?? 0,
            showSizeChanger: false,
            hideOnSinglePage: true,
            showTotal: (total) => `${total} runs`,
            onChange: setPage,
          }}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  filtered ? 'No runs match these filters.' : 'No other runs of this suite.'
                }
              />
            ),
          }}
        />
      </Flex>
    </Drawer>
  );
}
