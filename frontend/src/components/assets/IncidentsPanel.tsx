import { App, Button, Empty, Flex, Segmented, Select, Table, Tag, Typography } from 'antd';
import { Card } from '../shared/Card';

import { Popconfirm } from '../shared/Popconfirm';
import type { ColumnsType } from 'antd/es/table';
import { useState } from 'react';

import {
  INCIDENT_RESOLUTION_LABELS,
  type Incident,
  type IncidentAssignee,
  type IncidentResolution,
  acknowledgeIncident,
  assignIncident,
  isOwned,
  listAssignableUsers,
  listIncidents,
  resolveIncident,
} from '../../api/incidents';
import { useMe } from '../../auth/useMe';
import { AssigneeText } from './AssigneeText';
import { useAsyncData } from '../../hooks/useAsyncData';
import { errorMessage } from '../../utils/errors';
import { AsyncBody } from '../AsyncBody';
import { formatTimestamp } from '../results/resultsFormat';
import { IncidentEvidenceDrawer } from './IncidentEvidenceDrawer';
import { MODAL_TRANSITION } from '../shared/Modal';
import { ResultStatusTag } from '../shared/StatusTag';

/**
 * Resolve, with an optional "what was it?". The answer is how the false-positive rate is
 * measured, so it is asked at the moment of resolving — but never required: an unstated
 * resolution is recorded as unstated, not guessed.
 */
function ResolveButton({
  busy,
  name,
  onResolve,
}: {
  busy: boolean;
  /** The incident's check, so the button says which incident it resolves. */
  name: string;
  onResolve: (resolution: IncidentResolution | null) => void;
}) {
  const [resolution, setResolution] = useState<IncidentResolution | null>(null);
  return (
    <Popconfirm
      title="Resolve this incident?"
      okText="Resolve"
      // Fade, not antd's scaling zoom: the Select below sizes its dropdown from its on-screen
      // width, which is still scaled down while the popover opens (#2466).
      motion={{ motionName: MODAL_TRANSITION }}
      description={
        <Flex vertical gap={4} style={{ width: 300 }}>
          <Typography.Text type="secondary" id="incident-resolution-label">
            What was it? (optional)
          </Typography.Text>
          <Select<IncidentResolution>
            aria-labelledby="incident-resolution-label"
            allowClear
            placeholder="Not stated"
            value={resolution ?? undefined}
            onChange={(value) => setResolution(value ?? null)}
            options={Object.entries(INCIDENT_RESOLUTION_LABELS).map(([value, label]) => ({
              value: value as IncidentResolution,
              label,
            }))}
          />
        </Flex>
      }
      onConfirm={() => onResolve(resolution)}
      // A choice made and then cancelled must not ride along on the next open.
      onOpenChange={(open) => {
        if (!open) setResolution(null);
      }}
    >
      <Button size="small" type="primary" loading={busy} aria-label={`Resolve ${name}`}>
        Resolve
      </Button>
    </Popconfirm>
  );
}

const UNASSIGN = '__unassign__';

/**
 * Pick who owns an incident. The options are fetched when the list first opens and are exactly
 * the users the assignment accepts: everyone with edit on the incident's suite.
 */
function AssignPicker({
  incident,
  busy,
  onAssign,
}: {
  incident: Incident;
  busy: boolean;
  onAssign: (userId: string | null) => void;
}) {
  const { message } = App.useApp();
  const [users, setUsers] = useState<IncidentAssignee[] | null>(null);
  const [loading, setLoading] = useState(false);
  const load = async () => {
    if (users !== null || loading) return;
    setLoading(true);
    try {
      setUsers(await listAssignableUsers(incident.id));
    } catch (err) {
      message.error(`Could not load who can be assigned: ${errorMessage(err)}`);
    } finally {
      setLoading(false);
    }
  };
  const current = incident.assignee?.id;
  const options = [
    ...(incident.assignee ? [{ value: UNASSIGN, label: 'Unassign' }] : []),
    ...(users ?? []).map((u) => ({
      value: u.id,
      label: u.display_name ? `${u.display_name} (${u.email})` : u.email,
    })),
  ];
  return (
    <Select<string>
      size="small"
      style={{ width: 200 }}
      aria-label={`Assign ${incidentName(incident)}`}
      placeholder={incident.assignee ? 'Reassign…' : 'Assign…'}
      value={null}
      loading={loading || busy}
      disabled={busy}
      showSearch={{ optionFilterProp: 'label' }}
      notFoundContent={loading ? 'Loading…' : 'Nobody else has edit on this suite'}
      onOpenChange={(open) => {
        if (open) void load();
      }}
      options={options.filter((o) => o.value !== current)}
      onChange={(value) => onAssign(value === UNASSIGN ? null : value)}
    />
  );
}

type AssigneeFilter = 'all' | 'mine' | 'unowned';

/**
 * Incidents section on the asset page (ADR 0034 #761) — the *active* incidents (open /
 * acknowledged) on this asset, with occurrence count, edit-gated ack/resolve, and (#1634) an
 * evidence drawer any viewer can open — reading WHY an incident opened only needs suite `view`.
 */
export function IncidentsPanel({
  assetId,
  permissionBySuite,
  restrictedSuiteCount = 0,
  initialIncidentId = null,
  onEvidenceClosed,
}: {
  assetId: string;
  permissionBySuite: Record<string, string>;
  restrictedSuiteCount?: number;
  /** An incident to open in the evidence drawer straight away — the notification feed's
   *  `?incident=` deep link lands here. */
  initialIncidentId?: string | null;
  /** Fired when the evidence drawer closes, so the owner of `?incident=` can drop it. */
  onEvidenceClosed?: () => void;
}) {
  const { state, reload } = useAsyncData(() => listIncidents({ asset_id: assetId }));
  const me = useMe();
  const myId = me.status === 'ok' ? me.data.id : null;
  const [filter, setFilter] = useState<AssigneeFilter>('all');
  const [evidenceIncidentId, setEvidenceIncidentId] = useState<string | null>(initialIncidentId);
  // A second deep link while this panel is mounted (following another feed entry for the same
  // asset) changes the prop, not the mount — so a changed prop re-opens the drawer (React's
  // adjust-state-during-render pattern, not an effect).
  const [seenDeepLink, setSeenDeepLink] = useState(initialIncidentId);
  if (initialIncidentId !== seenDeepLink) {
    setSeenDeepLink(initialIncidentId);
    if (initialIncidentId) setEvidenceIncidentId(initialIncidentId);
  }
  const closeEvidence = () => {
    setEvidenceIncidentId(null);
    onEvidenceClosed?.();
  };
  return (
    <Card size="small" title="Incidents">
      <AsyncBody
        state={state}
        loadingText="Loading incidents…"
        errorTitle="Failed to load incidents"
      >
        {(incidents) => (
          <>
            <Segmented<AssigneeFilter>
              aria-label="Show incidents"
              style={{ marginBottom: 8 }}
              value={filter}
              onChange={setFilter}
              options={[
                { value: 'all', label: 'All' },
                { value: 'mine', label: 'Assigned to me', disabled: myId === null },
                { value: 'unowned', label: 'Unowned' },
              ]}
            />
            <IncidentsTable
              filter={filter}
              incidents={incidents.filter(
                (i) =>
                  i.status !== 'resolved' &&
                  (filter === 'all' ||
                    (filter === 'mine' ? isOwned(i) && i.assignee?.id === myId : !isOwned(i))),
              )}
              permissionBySuite={permissionBySuite}
              onChanged={reload}
              onViewEvidence={setEvidenceIncidentId}
            />
            {restrictedSuiteCount > 0 && (
              <Typography.Text
                type="secondary"
                style={{ fontSize: 12, display: 'block', marginTop: 8 }}
              >
                {restrictedSuiteCount === 1
                  ? 'Incidents from 1 suite outside your access are not shown here.'
                  : `Incidents from ${restrictedSuiteCount} suites outside your access are not shown here.`}
              </Typography.Text>
            )}
          </>
        )}
      </AsyncBody>
      <IncidentEvidenceDrawer incidentId={evidenceIncidentId} onClose={closeEvidence} />
    </Card>
  );
}

const ACTING_LEVELS = new Set(['edit', 'admin', 'owner']);

const STATUS_COLOR: Record<string, string> = {
  open: 'red',
  acknowledged: 'gold',
};

function IncidentsTable({
  filter,
  incidents,
  permissionBySuite,
  onChanged,
  onViewEvidence,
}: {
  filter: AssigneeFilter;
  incidents: Incident[];
  permissionBySuite: Record<string, string>;
  onChanged: () => void;
  onViewEvidence: (incidentId: string) => void;
}) {
  const { message } = App.useApp();
  const [busyId, setBusyId] = useState<string | null>(null);

  const act = async (
    incident: Incident,
    action: 'ack' | 'resolve' | 'assign',
    fn: (id: string) => Promise<unknown>,
  ) => {
    setBusyId(incident.id);
    try {
      await fn(incident.id);
      message.success(
        action === 'ack'
          ? 'Incident acknowledged'
          : action === 'resolve'
            ? 'Incident resolved'
            : 'Assignee updated',
      );
      onChanged();
    } catch (err) {
      message.error(`Action failed: ${errorMessage(err)}`);
    } finally {
      setBusyId(null);
    }
  };

  const columns: ColumnsType<Incident> = [
    {
      title: 'Check',
      dataIndex: 'check_name',
      render: (name: string | null) =>
        name ?? <Typography.Text type="secondary">—</Typography.Text>,
    },
    {
      title: 'State',
      dataIndex: 'status',
      width: 130,
      render: (status: string) => <Tag color={STATUS_COLOR[status]}>{status}</Tag>,
    },
    {
      title: 'Severity',
      dataIndex: 'latest_status',
      width: 100,
      render: (sev: string | null) =>
        sev ? (
          // Shared severity→colour map (resultsFormat) so incidents can't drift
          // from the Results surface's tier colours.
          <ResultStatusTag status={sev} />
        ) : (
          '—'
        ),
    },
    {
      title: 'Assignee',
      key: 'assignee',
      width: 200,
      render: (_: unknown, incident) => <AssigneeText incident={incident} />,
    },
    {
      title: 'Occurrences',
      dataIndex: 'occurrence_count',
      width: 110,
      align: 'center',
    },
    {
      title: 'Last seen',
      dataIndex: 'last_seen_at',
      width: 190,
      render: (ts: string) => formatTimestamp(ts),
    },
    {
      title: 'Evidence',
      key: 'evidence',
      width: 100,
      render: (_: unknown, incident) => (
        <Button
          size="small"
          aria-label={`View evidence: ${incidentName(incident)}`}
          onClick={() => onViewEvidence(incident.id)}
        >
          View
        </Button>
      ),
    },
    {
      title: 'Actions',
      key: 'actions',
      width: 400,
      render: (_: unknown, incident) => {
        const level = permissionBySuite[incident.suite_id];
        if (!level || !ACTING_LEVELS.has(level)) {
          return <Typography.Text type="secondary">View only</Typography.Text>;
        }
        const busy = busyId === incident.id;
        return (
          <Flex gap={8}>
            {incident.status === 'open' && (
              <Button
                size="small"
                loading={busy}
                aria-label={`Acknowledge ${incidentName(incident)}`}
                onClick={() => void act(incident, 'ack', acknowledgeIncident)}
              >
                Acknowledge
              </Button>
            )}
            <ResolveButton
              busy={busy}
              name={incidentName(incident)}
              onResolve={(resolution) =>
                void act(incident, 'resolve', (id) => resolveIncident(id, undefined, resolution))
              }
            />
            <AssignPicker
              incident={incident}
              busy={busy}
              onAssign={(userId) =>
                void act(incident, 'assign', (id) => assignIncident(id, userId))
              }
            />
          </Flex>
        );
      },
    },
  ];

  if (incidents.length === 0) {
    const description = {
      all: 'No open incidents.',
      mine: 'No open incidents assigned to you.',
      unowned: 'Every open incident has an owner.',
    }[filter];
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={description} />;
  }
  return (
    <Table<Incident>
      scroll={{ x: 'max-content' }}
      rowKey="id"
      size="small"
      columns={columns}
      dataSource={incidents}
      pagination={false}
    />
  );
}

/** What an incident's row actions name it by (#1673): its check (or its id when the check is
 *  gone) and when it opened, so identical "Acknowledge" / "Resolve" buttons say which incident
 *  they act on. */
function incidentName(incident: Incident): string {
  // When it opened too: one check reopens as a new incident, and the history lists each.
  const check = incident.check_name ?? `incident ${incident.id.slice(0, 8)}`;
  return `${check}, opened ${formatTimestamp(incident.created_at)}`;
}
