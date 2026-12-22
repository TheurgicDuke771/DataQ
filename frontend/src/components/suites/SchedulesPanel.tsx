import { DeleteOutlined } from '../shared/icons';
import { App, Button, Empty, Flex, Input, Select, Switch, Table, Tag, Typography } from 'antd';
import { Card } from '../shared/Card';
import type { ColumnsType } from 'antd/es/table';
import { useMemo, useState } from 'react';

import {
  createSchedule,
  deleteSchedule,
  listSchedules,
  type Schedule,
  type ScheduleSkipReason,
  timezoneOptions,
  updateSchedule,
} from '../../api/schedules';
import { useAsyncData } from '../../hooks/useAsyncData';
import { AsyncBody } from '../AsyncBody';
import { formatTimestamp } from '../results/resultsFormat';
import { errorMessage } from '../../utils/errors';
import { useAppModal } from '../../hooks/useAppModal';
import { PanelTitle } from '../layout/PanelTitle';

const SKIP_REASONS: Record<ScheduleSkipReason, string> = {
  run_in_flight: 'A run was already queued or running',
  invalid_target: 'The run target does not resolve',
  imported_suite: 'DataQ does not run imported results',
};

/** Suite-detail panel for cron-driven run schedules (A7). */
export function SchedulesPanel({ suiteId, canManage }: { suiteId: string; canManage: boolean }) {
  const { state, reload } = useAsyncData(() => listSchedules(suiteId));

  return (
    <Card
      size="small"
      title={
        <PanelTitle title="Schedules">Run this suite automatically on a cron cadence.</PanelTitle>
      }
    >
      <SchedulesBody state={state} suiteId={suiteId} canManage={canManage} onChanged={reload} />
    </Card>
  );
}

function SchedulesBody({
  state,
  suiteId,
  canManage,
  onChanged,
}: {
  state: ReturnType<typeof useAsyncData<Schedule[]>>['state'];
  suiteId: string;
  canManage: boolean;
  onChanged: () => void;
}) {
  return (
    <AsyncBody state={state} loadingText="Loading schedules…" errorTitle="Failed to load schedules">
      {(schedules) => (
        <Flex vertical gap={16}>
          {canManage && <AddSchedule suiteId={suiteId} onAdded={onChanged} />}
          {schedules.length === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="No schedules — this suite runs only on manual / triggered runs."
            />
          ) : (
            <ScheduleTable schedules={schedules} canManage={canManage} onChanged={onChanged} />
          )}
        </Flex>
      )}
    </AsyncBody>
  );
}

function ScheduleTable({
  schedules,
  canManage,
  onChanged,
}: {
  schedules: Schedule[];
  canManage: boolean;
  onChanged: () => void;
}) {
  const { message } = App.useApp();
  const modal = useAppModal();
  const [busyId, setBusyId] = useState<string | null>(null);

  // cron is not unique per row (the same cron can run in two timezones), so
  // identify a schedule by cron + timezone in labels/toasts/confirms.
  const label = (s: Schedule) => `${s.cron} (${s.timezone})`;

  const onToggle = async (s: Schedule, enabled: boolean) => {
    setBusyId(s.id);
    try {
      await updateSchedule(s.id, { enabled });
      message.success(`${label(s)}: ${enabled ? 'resumed' : 'paused'}`);
      onChanged();
    } catch (err) {
      message.error(`Update failed: ${errorMessage(err)}`);
    } finally {
      setBusyId(null);
    }
  };

  // Not on the shared useConfirmDelete hook: this site drives a per-row
  // `busyId` spinner around the delete, which the hook's API doesn't express.
  const onRemove = (s: Schedule) => {
    modal.confirm({
      title: `Delete schedule ${label(s)}?`,
      content: 'This suite will no longer run on this cadence.',
      okText: 'Delete',
      okType: 'danger',
      onOk: async () => {
        setBusyId(s.id);
        try {
          await deleteSchedule(s.id);
          message.success(`${label(s)}: removed`);
          onChanged();
        } catch (err) {
          message.error(`Remove failed: ${errorMessage(err)}`);
          throw err; // keep the confirm modal open on failure
        } finally {
          setBusyId(null);
        }
      },
    });
  };

  const columns: ColumnsType<Schedule> = [
    {
      title: 'Cron',
      dataIndex: 'cron',
      render: (cron: string) => <Typography.Text code>{cron}</Typography.Text>,
    },
    { title: 'Timezone', dataIndex: 'timezone' },
    {
      title: 'Next run',
      dataIndex: 'next_run_at',
      render: (t: string) => formatTimestamp(t),
    },
    {
      title: 'Last run',
      dataIndex: 'last_run_at',
      width: 160,
      render: (t: string | null, s) => (
        <Flex vertical>
          {formatTimestamp(t)}
          {s.last_skipped_at && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              Skipped {formatTimestamp(s.last_skipped_at)}
              {s.last_skip_reason && `: ${SKIP_REASONS[s.last_skip_reason]}`}
            </Typography.Text>
          )}
        </Flex>
      ),
    },
    {
      title: 'Status',
      dataIndex: 'enabled',
      // Pinned, so the switch stays in view while a narrow table scrolls, and the pin's edge
      // shadow shows there is more to scroll to.
      fixed: 'right',
      render: (enabled: boolean, s) =>
        canManage ? (
          <Switch
            size="small"
            checked={enabled}
            loading={busyId === s.id}
            onChange={(next) => onToggle(s, next)}
            aria-label={`${enabled ? 'Pause' : 'Resume'} ${label(s)}`}
          />
        ) : (
          <Tag color={enabled ? 'success' : 'default'}>{enabled ? 'enabled' : 'paused'}</Tag>
        ),
    },
    ...(canManage
      ? [
          {
            title: <span className="dq-sr-only">Actions</span>,
            key: 'actions',
            width: 48,
            fixed: 'right' as const,
            render: (_: unknown, s: Schedule) => (
              <Button
                size="small"
                type="text"
                danger
                icon={<DeleteOutlined />}
                loading={busyId === s.id}
                onClick={() => onRemove(s)}
                aria-label={`Remove ${label(s)}`}
              />
            ),
          },
        ]
      : []),
  ];

  return (
    <Table<Schedule>
      scroll={{ x: 'max-content' }}
      rowKey="id"
      size="small"
      columns={columns}
      dataSource={schedules}
      pagination={false}
    />
  );
}

function AddSchedule({ suiteId, onAdded }: { suiteId: string; onAdded: () => void }) {
  const { message } = App.useApp();
  const [cron, setCron] = useState('');
  const [timezone, setTimezone] = useState('UTC');
  const [adding, setAdding] = useState(false);
  const zones = useMemo(() => timezoneOptions(), []);

  const onAdd = async () => {
    const expr = cron.trim();
    if (!expr) return;
    setAdding(true);
    try {
      await createSchedule({ suite_id: suiteId, cron: expr, timezone });
      message.success(`${expr}: scheduled`);
      setCron('');
      onAdded();
    } catch (err) {
      message.error(`Add failed: ${errorMessage(err)}`);
    } finally {
      setAdding(false);
    }
  };

  return (
    <Flex gap={8} align="center" wrap>
      <Input
        value={cron}
        onChange={(e) => setCron(e.target.value)}
        placeholder="Cron e.g. 0 9 * * 1-5 (min hour dom mon dow)"
        style={{ flex: 1, minWidth: 220 }}
        onPressEnter={onAdd}
        aria-label="Cron expression"
      />
      <Select
        showSearch
        value={timezone}
        onChange={setTimezone}
        style={{ width: 220 }}
        options={zones.map((z) => ({ value: z, label: z }))}
        aria-label="Timezone"
      />
      <Button type="primary" loading={adding} disabled={!cron.trim()} onClick={onAdd}>
        Add
      </Button>
    </Flex>
  );
}
