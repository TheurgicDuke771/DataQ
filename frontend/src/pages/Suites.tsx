import { Dropdown } from '../components/shared/Dropdown';
import { usePageTitle } from '../hooks/usePageTitle';
import { namedPageTitle } from '../utils/pageTitle';
import { ArrowLeftOutlined, PlayCircleOutlined } from '../components/shared/icons';
import { App, Alert, Button, Checkbox, Flex, Grid, Spin, Tag, Tooltip, Typography } from 'antd';
import { Card } from '../components/shared/Card';
import { EmptyState } from '../components/shared/EmptyState';
import SimpleList from '../components/SimpleList';
import { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';

import {
  CONNECTION_KIND,
  CONNECTION_TYPE_LABELS,
  type Connection,
  ENV_COLORS,
  envLabel,
  listConnections,
} from '../api/connections';
import {
  canManageSuite,
  canRunSuite,
  type Check,
  bulkDeleteChecks,
  bulkSetChecksEnabled,
  bulkSetThresholds,
  bulkSnoozeChecks,
  bulkUnsnoozeChecks,
  clearCheckSnooze,
  deleteCheck,
  deleteSuite,
  exportSuite,
  getSuiteDeletionImpact,
  listChecks,
  listSuites,
  rebaselineCheck,
  snoozeCheck,
  type Suite,
  updateCheck,
} from '../api/suites';
import { AssetLink } from '../components/assets/AssetLink';
import { AutomaticTag } from '../components/suites/AutomaticTag';
import { InheritedTag } from '../components/checks/InheritanceNotice';
import { DimensionTag, EngineTag, formatThresholdsCompact } from '../components/checks/checkBadges';
import { BULK_CHECKS_MAX, exceedsBulkLimit } from '../components/checks/bulkLimit';
import { BulkThresholdsModal } from '../components/checks/BulkThresholdsModal';
import { STATEFUL_MONITOR_KINDS } from '../components/checks/expectationCatalog';
import { DisabledTag, isDisabled } from '../components/checks/enabled';
import { isSnoozed, SnoozedTag } from '../components/checks/snooze';
import { ConnectionTypeAvatar } from '../components/connections/connectionVisuals';
import { useCanAuthor, useWorkspaceRole } from '../auth/useMe';
import { Page } from '../components/layout/Page';
import { LiveRunProgress } from '../components/runs/LiveRunProgress';
import { SuggestChecksDrawer } from '../components/suites/SuggestChecksDrawer';
import {
  DELETION_IMPACT_UNAVAILABLE,
  describeDeletionImpact,
} from '../components/suites/deletionImpact';
import { ImportSuiteDrawer } from '../components/suites/ImportSuiteDrawer';
import { NotificationsPanel } from '../components/suites/NotificationsPanel';
import { SamplePolicyPanel } from '../components/suites/SamplePolicyPanel';
import { SchedulesPanel } from '../components/suites/SchedulesPanel';
import { SuggestionsPanel } from '../components/suites/SuggestionsPanel';
import { SharePanel } from '../components/suites/SharePanel';
import { isBatchTarget, summarizeTarget } from '../components/suites/suiteTarget';
import { TriggersPanel } from '../components/suites/TriggersPanel';
import { downloadJson, toFilenameStem } from '../utils/download';
import { type AsyncState, useAsyncData } from '../hooks/useAsyncData';
import { useConfirmDelete } from '../hooks/useConfirmDelete';
import { useRunTrigger } from '../hooks/useRunTrigger';
import { errorMessage } from '../utils/errors';
import { PageError } from '../components/feedback/PageError';
import { RowLink } from '../components/shared/RowLink';
import { TagChips } from '../components/shared/TagChips';
import { TagFilter } from '../components/shared/TagFilter';
import { useAppModal } from '../hooks/useAppModal';
import { PageHeading, SectionHeading } from '../components/layout/Headings';

/** What the re-baseline confirm says is dropped, and what the next run does about it. */
function rebaselineCopy(kind: string): string {
  if (kind === 'pii_drift') {
    return 'Drops the stored baseline of PII-looking unclassified columns. The next run learns the CURRENT set as the new reference and reports skip — columns that drifted so far will read as “known”.';
  }
  if (kind === 'anomaly') {
    return 'Drops the stored history this check compares each value against. The next runs report skip until enough history has built up again, and a day-of-week pattern is relearned from scratch. Attached seasonal periods stay attached.';
  }
  return 'Drops the stored schema baseline. The next run captures the CURRENT column shape as the new reference — drift accumulated so far will read as “no drift”.';
}

/**
 * A suite's identity block — datasource avatar + name + connection/env — shared by the browse-grid
 * card and the master list row so the two never drift.
 */
function SuiteIdentity({
  suite,
  conn,
  size = 40,
  selected = false,
  showDescription = false,
}: {
  suite: Suite;
  conn: Connection | undefined;
  size?: number;
  selected?: boolean;
  showDescription?: boolean;
}) {
  return (
    <Flex
      gap={12}
      align={showDescription ? 'flex-start' : 'center'}
      style={{ width: '100%', minWidth: 0 }}
    >
      {conn && <ConnectionTypeAvatar type={conn.type} size={size} />}
      <Flex vertical gap={2} style={{ minWidth: 0, flex: 1 }}>
        <RowLink to={`/suites/${suite.id}`} block current={selected}>
          <Typography.Text
            strong
            ellipsis
            style={selected ? { color: 'var(--dq-primary)' } : undefined}
          >
            {suite.name}
          </Typography.Text>
        </RowLink>
        {conn ? (
          <Flex gap={6} align="center">
            <Typography.Text type="secondary" style={{ fontSize: 12 }} ellipsis>
              {conn.name}
            </Typography.Text>
            <Tag color={ENV_COLORS[conn.env]} style={{ marginInlineEnd: 0 }}>
              {envLabel(conn.env)}
            </Tag>
            <AutomaticTag origin={suite.origin} />
          </Flex>
        ) : (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            No connection
          </Typography.Text>
        )}
        <TagChips tags={suite.tags} label={`${suite.name} tags`} size="small" />
        {showDescription && suite.description && (
          <Typography.Paragraph
            type="secondary"
            ellipsis={{ rows: 2 }}
            style={{ fontSize: 12, margin: 0, marginTop: 2 }}
          >
            {suite.description}
          </Typography.Paragraph>
        )}
      </Flex>
    </Flex>
  );
}

export function Suites() {
  const navigate = useNavigate();
  // Mirrors the server (which re-enforces with a 403 on both create and import).
  const role = useWorkspaceRole();
  const canAuthor = useCanAuthor();
  // The selected suite is the route (`/suites/:suiteId`) so it deep-links and
  // survives the round-trip to the check editor; `/suites` selects nothing.
  const { suiteId } = useParams<{ suiteId: string }>();
  const selectedId = suiteId ?? null;
  // Server-side AND filter (`tag=a&tag=b`); useAsyncData re-fetches on `reload()`, not on the
  // fetcher's identity, so a filter change bumps it explicitly (the Assets table does the same).
  const [tagFilter, setTagFilter] = useState<string[]>([]);
  const { state, reload } = useAsyncData(() =>
    listSuites(tagFilter.length > 0 ? { tag: tagFilter } : undefined),
  );
  const { state: connState } = useAsyncData(() => listConnections());
  const [importOpen, setImportOpen] = useState(false);
  const onTagFilterChange = (next: string[]) => {
    setTagFilter(next);
    reload();
  };

  const connections = connState.status === 'ok' ? connState.data : [];
  // A suite binds to a datasource only — creating/importing needs at least one
  // (orchestration providers don't count; CLAUDE.md §4, #242).
  const hasDatasource = connections.some((c) => CONNECTION_KIND[c.type] === 'datasource');

  return (
    <Page>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <PageHeading>Suites</PageHeading>
        <Flex gap={8} align="center">
          {/* Viewers cannot create or import a suite (ADR 0033) — both would
              make them an owner, which the capability matrix forbids. Hidden
              rather than disabled: a disabled primary button invites a hunt for
              the precondition that would enable it, and there isn't one. */}
          {canAuthor ? (
            <>
              <Button
                loading={connState.status === 'loading'}
                disabled={!hasDatasource}
                onClick={() => setImportOpen(true)}
              >
                Import
              </Button>
              <Button
                type="primary"
                loading={connState.status === 'loading'}
                disabled={!hasDatasource}
                onClick={() => navigate('/suites/new')}
              >
                New suite
              </Button>
            </>
          ) : (
            role !== null && <Typography.Text type="secondary">Read-only access</Typography.Text>
          )}
        </Flex>
      </Flex>
      <Flex gap={12} align="flex-end" wrap>
        <TagFilter value={tagFilter} onChange={onTagFilterChange} />
      </Flex>
      {connState.status === 'error' && (
        // Suites can still be viewed/deleted, but creating one needs the
        // connection list — surface the failure rather than silently disabling.
        <Alert
          type="warning"
          showIcon
          title="Couldn’t load connections"
          description={`Creating a suite is unavailable until connections load. ${connState.error}`}
        />
      )}
      <SuitesBody
        state={state}
        connections={connections}
        filtered={tagFilter.length > 0}
        canAuthor={role === null ? null : canAuthor}
        hasDatasource={connState.status === 'ok' ? hasDatasource : null}
        selectedId={selectedId}
        onSelect={(id) => navigate(`/suites/${id}`)}
        onEdit={(suite) => navigate(`/suites/${suite.id}/edit`)}
        onDeleted={() => {
          navigate('/suites');
          reload();
        }}
      />
      <ImportSuiteDrawer
        open={importOpen}
        connections={connections}
        onClose={() => setImportOpen(false)}
        onImported={(suite) => {
          setImportOpen(false);
          reload();
          navigate(`/suites/${suite.id}`);
        }}
      />
    </Page>
  );
}

function SuitesBody({
  state,
  connections,
  selectedId,
  onSelect,
  onEdit,
  onDeleted,
  canAuthor,
  hasDatasource,
  filtered = false,
}: {
  state: AsyncState<Suite[]>;
  connections: Connection[];
  /** A tag filter is active — an empty list then means "no match", not "no suites". */
  filtered?: boolean;
  /** `null` until the role is known. */
  canAuthor: boolean | null;
  /** `null` until the connection list has loaded. */
  hasDatasource: boolean | null;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onEdit: (suite: Suite) => void;
  onDeleted: () => void;
}) {
  // Below `md` the side-by-side master-detail leaves ~0px for the detail pane (title wraps one char
  // per line), so a selected suite shows alone.
  const screens = Grid.useBreakpoint();
  const stacked = screens.md === false;
  // Before the early returns: a hook runs on every render. The selected suite names the tab.
  const selectedName =
    state.status === 'ok' ? (state.data.find((s) => s.id === selectedId)?.name ?? null) : null;
  usePageTitle(selectedName ? namedPageTitle(selectedName, 'Suite') : null);
  if (state.status === 'loading') {
    return <Spin description="Loading suites…" size="large" style={{ marginTop: 80 }} />;
  }
  if (state.status === 'error') {
    return (
      <PageError
        headingLevel={2}
        error={state.error}
        kind={state.kind}
        httpStatus={state.httpStatus}
        requestId={state.requestId}
      />
    );
  }
  const suites = state.data;
  if (suites.length === 0 && filtered) {
    return (
      <EmptyState
        title="No suites carry all of those tags"
        description="Clear a tag from the filter to widen the list."
      />
    );
  }
  if (suites.length === 0) {
    // `null` = not known yet (`/me` or the connection list still loading, or failed): say only
    // what is certain rather than "you cannot" or "add a connection first".
    if (canAuthor === null || (canAuthor && hasDatasource === null)) {
      return <EmptyState title="No suites yet" />;
    }
    if (!canAuthor) {
      return (
        <EmptyState
          title="No suites to show"
          description="You see a suite once someone shares it with you."
        />
      );
    }
    return hasDatasource ? (
      <EmptyState
        title="No suites yet"
        description="A suite is a set of checks on one table or file."
        action={{ label: 'New suite', to: '/suites/new' }}
      />
    ) : (
      <EmptyState
        title="No suites yet"
        description="A suite needs a data source connection to run against."
        action={{ label: 'Go to connections', to: '/connections' }}
      />
    );
  }
  const selected = suites.find((s) => s.id === selectedId) ?? null;

  // Nothing selected → a full-width grid of suite cards that fills the page, rather than a narrow
  // list beside a big empty panel.
  if (!selected) {
    return <SuiteGrid suites={suites} connections={connections} onSelect={onSelect} />;
  }

  // Stacked, the list would push the detail a screen-height per ~10 suites down the page; the
  // grid at /suites is the list. The detail keeps one tree position in both layouts, so crossing
  // `md` (a phone rotated) does not remount it and lose a run in progress or a selection.
  return (
    <Flex gap={stacked ? 16 : 24} align={stacked ? 'stretch' : 'flex-start'} vertical={stacked}>
      {stacked ? (
        <Link to="/suites" style={{ alignSelf: 'flex-start' }}>
          <ArrowLeftOutlined aria-hidden /> All suites
        </Link>
      ) : (
        <SuiteList
          suites={suites}
          connections={connections}
          selectedId={selectedId}
          onSelect={onSelect}
        />
      )}
      <div style={{ flex: 1, minWidth: 0 }}>
        <SuiteDetail
          key={selected.id}
          suite={selected}
          connections={connections}
          onEdit={() => onEdit(selected)}
          onDeleted={onDeleted}
        />
      </div>
    </Flex>
  );
}

/** The list beside a selected suite's detail, side by side from `md` up. */
function SuiteList({
  suites,
  connections,
  selectedId,
  onSelect,
}: {
  suites: Suite[];
  connections: Connection[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <Card size="small" style={{ width: 320, flexShrink: 0 }} styles={{ body: { padding: 0 } }}>
      <SimpleList
        dataSource={suites}
        renderItem={(suite) => {
          const conn = connections.find((c) => c.id === suite.connection_id);
          const isSelected = suite.id === selectedId;
          return (
            <SimpleList.Item
              onClick={() => onSelect(suite.id)}
              className="dq-suite-row"
              style={{
                cursor: 'pointer',
                // Longhand (not the `padding` shorthand) so it overrides the shim's own
                // `paddingBlock` deterministically, not by style-key serialization order.
                paddingBlock: 12,
                paddingInline: 16,
                background: isSelected ? 'var(--dq-selected-bg)' : undefined,
              }}
            >
              <SuiteIdentity suite={suite} conn={conn} size={34} selected={isSelected} />
            </SimpleList.Item>
          );
        }}
      />
    </Card>
  );
}

/** Browse view: suite cards in a responsive grid that fills the page width. */
function SuiteGrid({
  suites,
  connections,
  onSelect,
}: {
  suites: Suite[];
  connections: Connection[];
  onSelect: (id: string) => void;
}) {
  return (
    <div
      style={{
        display: 'grid',
        gridTemplateColumns: 'repeat(auto-fill, minmax(min(320px, 100%), 1fr))',
        gap: 16,
      }}
    >
      {suites.map((suite) => (
        <SuiteBrowseCard
          key={suite.id}
          suite={suite}
          conn={connections.find((c) => c.id === suite.connection_id)}
          onSelect={() => onSelect(suite.id)}
        />
      ))}
    </div>
  );
}

/**
 * A suite's browse-grid card — the vertical layout the Connections cards use (avatar top-left +
 * env tag top-right, then name, connection · type.
 */
function SuiteBrowseCard({
  suite,
  conn,
  onSelect,
}: {
  suite: Suite;
  conn: Connection | undefined;
  onSelect: () => void;
}) {
  return (
    <Card
      className="dq-card--interactive"
      style={{ cursor: 'pointer' }}
      styles={{ body: { padding: 20 } }}
      onClick={onSelect}
    >
      <Flex vertical gap={14}>
        <Flex justify="space-between" align="flex-start" style={{ minHeight: 44 }}>
          {conn ? <ConnectionTypeAvatar type={conn.type} size={44} /> : <span />}
          {conn && (
            <Tag color={ENV_COLORS[conn.env]} style={{ marginInlineEnd: 0 }}>
              {envLabel(conn.env)}
            </Tag>
          )}
        </Flex>
        <Flex vertical gap={2} style={{ minWidth: 0 }}>
          <RowLink to={`/suites/${suite.id}`} block>
            <Typography.Text strong className="dq-wrap" style={{ fontSize: 15 }}>
              {suite.name}
            </Typography.Text>
          </RowLink>
          <Typography.Text type="secondary" className="dq-wrap" style={{ fontSize: 13 }}>
            {conn ? `${conn.name} · ${CONNECTION_TYPE_LABELS[conn.type]}` : 'No connection'}
          </Typography.Text>
        </Flex>
        {suite.description && (
          <Typography.Paragraph
            type="secondary"
            className="dq-wrap"
            style={{ margin: 0, fontSize: 13 }}
          >
            {suite.description}
          </Typography.Paragraph>
        )}
        <TagChips tags={suite.tags} label={`${suite.name} tags`} size="small" />
      </Flex>
    </Card>
  );
}

function SuiteDetail({
  suite,
  connections,
  onEdit,
  onDeleted,
}: {
  suite: Suite;
  connections: Connection[];
  onEdit: () => void;
  onDeleted: () => void;
}) {
  const { message } = App.useApp();
  const confirmDelete = useConfirmDelete();
  const navigate = useNavigate();
  // Remounted (keyed by suite.id) when the selection changes → checks refetch.
  const { state, reload } = useAsyncData(() => listChecks(suite.id));
  const connection = connections.find((c) => c.id === suite.connection_id);
  // Batch flat-file targets (#1180) store `pattern` instead of a literal `path`.
  const targetSummary = summarizeTarget(suite.target);
  const isBatchFlatFileTarget = isBatchTarget(suite.target);

  const [exporting, setExporting] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  // The live-progress drawer opens on the run id returned by a manual trigger.
  const [progressRunId, setProgressRunId] = useState<string | null>(null);
  // Managing shares (and deleting) needs admin; the read stamps the caller's level.
  const canManage = canManageSuite(suite);
  // Triggering a run is edit-gated (matches the backend); a null target isn't runnable.
  const canRun = canRunSuite(suite);

  // Open the live-progress drawer on the queued run rather than bouncing to /results.
  const { running, run } = useRunTrigger((queued) => setProgressRunId(queued.id));

  const onExport = async () => {
    setExporting(true);
    try {
      const doc = await exportSuite(suite.id);
      downloadJson(`${toFilenameStem(suite.name)}.json`, doc);
    } catch (err) {
      message.error(`Export failed: ${errorMessage(err)}`);
    } finally {
      setExporting(false);
    }
  };

  // Bumped when the Suggest-checks drawer changes the suite's review queue.
  const [queueNonce, setQueueNonce] = useState(0);
  const onDelete = async () => {
    // Blast-radius counts (#1320) are fetched before the confirm dialog opens so it
    // can state them plainly; a failed fetch degrades to the plain warning below
    // rather than blocking the delete itself.
    const content = await getSuiteDeletionImpact(suite.id)
      .then(describeDeletionImpact)
      .catch(() => DELETION_IMPACT_UNAVAILABLE);
    confirmDelete({
      label: suite.name,
      content,
      onDelete: () => deleteSuite(suite.id),
      onDone: onDeleted,
    });
  };

  return (
    <Flex vertical gap={16}>
      {/* `wrap` + minWidth: on a narrow viewport the action buttons drop to
          their own line instead of squeezing the title to char-per-line (#617). */}
      <Flex justify="space-between" align="flex-start" gap={12} wrap>
        <Flex vertical gap={6} style={{ minWidth: 200 }}>
          <SectionHeading>{suite.name}</SectionHeading>
          {connection ? (
            <Flex gap={8} align="center" wrap>
              <Typography.Text type="secondary">
                {connection.name} · {CONNECTION_TYPE_LABELS[connection.type]}
              </Typography.Text>
              <Tag color={ENV_COLORS[connection.env]}>{envLabel(connection.env)}</Tag>
              {/* Links back to the asset this suite's target resolves to (#773). */}
              <AssetLink assetId={suite.asset_id} />
              <AutomaticTag origin={suite.origin} />
              {suite.contract_id && (
                <Link to={`/contracts/${suite.contract_id}`}>
                  <Tag color="geekblue">Contract · {suite.contract_object}</Tag>
                </Link>
              )}
            </Flex>
          ) : (
            <Typography.Text type="secondary">Connection {suite.connection_id}</Typography.Text>
          )}
          <TagChips tags={suite.tags} label="Suite tags" />
          {targetSummary && (
            <Flex gap={8} align="center" wrap>
              <Typography.Text type="secondary">Target:</Typography.Text>
              <Typography.Text code>{targetSummary}</Typography.Text>
              {isBatchFlatFileTarget && (
                <Tooltip title="This is the configured prefix/pattern/strategy, not a resolved file — the actual file is selected when the suite runs.">
                  <Tag color="processing">Configured, not resolved</Tag>
                </Tooltip>
              )}
            </Flex>
          )}
        </Flex>
        <Flex gap={8} wrap>
          {canRun &&
            (suite.target ? (
              <Button
                type="primary"
                icon={<PlayCircleOutlined />}
                loading={running}
                onClick={() => run(suite)}
              >
                Run
              </Button>
            ) : (
              // No target yet → not runnable; show why rather than a 422 on click.
              <Tooltip title="Set a run target (Edit) before running this suite">
                <span style={{ cursor: 'not-allowed' }}>
                  <Button type="primary" icon={<PlayCircleOutlined />} disabled>
                    Run
                  </Button>
                </span>
              </Tooltip>
            ))}
          <Button onClick={() => setShareOpen(true)}>Share</Button>
          <Button loading={exporting} onClick={onExport}>
            Export
          </Button>
          <Button onClick={onEdit}>Edit</Button>
          <Button danger onClick={onDelete}>
            Delete
          </Button>
        </Flex>
      </Flex>
      {suite.description && <Typography.Paragraph>{suite.description}</Typography.Paragraph>}
      <ChecksList
        suiteId={suite.id}
        state={state}
        canEditChecks={canRun}
        onAdd={() => navigate(`/suites/${suite.id}/checks/new`)}
        onEdit={(check) => navigate(`/suites/${suite.id}/checks/${check.id}/edit`)}
        onChanged={reload}
        onQueueChanged={() => setQueueNonce((n) => n + 1)}
      />
      {/* Re-keyed so it refetches when the Suggest-checks drawer saves rules to the queue or
          adds one that was queued. */}
      <SuggestionsPanel
        key={queueNonce}
        suiteId={suite.id}
        canDecide={canRun}
        onAccepted={reload}
      />
      {/* Triggers + schedules are edit-gated (same as runs): a pipeline/DAG bound
          here runs the suite on its success; a schedule runs it on a cron cadence.
          canRun is exactly the edit-level capability. */}
      <TriggersPanel suiteId={suite.id} canManage={canRun} />
      <SchedulesPanel suiteId={suite.id} canManage={canRun} />
      <NotificationsPanel suiteId={suite.id} canManage={canRun} />
      <SamplePolicyPanel suite={suite} canManage={canRun} />
      <SharePanel
        open={shareOpen}
        suiteId={suite.id}
        ownerId={suite.created_by}
        canManage={canManage}
        onClose={() => setShareOpen(false)}
      />
      <LiveRunProgress
        runId={progressRunId}
        suiteName={suite.name}
        canManage={canRun}
        onClose={() => setProgressRunId(null)}
      />
    </Flex>
  );
}

/** Snooze duration presets — hours, capped well under the backend's 720h max. */
const SNOOZE_PRESETS = [
  { key: '1', label: '1 hour', hours: 1 },
  { key: '24', label: '24 hours', hours: 24 },
  { key: '168', label: '7 days', hours: 168 },
] as const;

/** How often the checks list re-evaluates snooze expiry — a lapsed snooze must
 *  drop its badge/action without a manual refresh (minute granularity is plenty). */
const SNOOZE_TICK_MS = 60_000;

function ChecksList({
  suiteId,
  state,
  canEditChecks,
  onAdd,
  onEdit,
  onChanged,
  onQueueChanged,
}: {
  suiteId: string;
  state: AsyncState<Check[]>;
  /**
   * Edit capability — snooze/unsnooze AND re-baseline (#592) are edit-gated on the backend, so the
   * controls hide for view-only users (matching the sibling panels).
   */
  canEditChecks: boolean;
  onAdd: () => void;
  onEdit: (check: Check) => void;
  onChanged: () => void;
  /** The suite's "Suggested rules" queue changed from inside the Suggest-checks drawer. */
  onQueueChanged?: () => void;
}) {
  const { message } = App.useApp();
  const modal = useAppModal();
  const confirmDelete = useConfirmDelete();
  const [suggestOpen, setSuggestOpen] = useState(false);
  // Ticks so isSnoozed() re-evaluates while the page stays open: without it an
  // expired snooze keeps showing its badge/Unsnooze until the next refetch.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), SNOOZE_TICK_MS);
    return () => clearInterval(id);
  }, []);

  // Bulk selection (edit-gated like every action it leads to). Ids, not rows, so a
  // refetch keeps the selection; `selectedIds` below drops ids whose check is gone.
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [bulkBusy, setBulkBusy] = useState(false);
  const [thresholdsOpen, setThresholdsOpen] = useState(false);
  const toggle = (id: string, on: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });

  const runBulk = async (
    action: () => Promise<{ affected: number }>,
    done: (n: number) => string,
  ) => {
    setBulkBusy(true);
    try {
      const { affected } = await action();
      message.success(done(affected));
      setSelected(new Set());
      onChanged();
    } catch (err) {
      // Refetch: a selected check deleted elsewhere drops out of the selection, so a
      // retry is not refused for the same reason again. The server applies a bulk action
      // to all the checks or none, but a lost response does not say which.
      message.error(`Bulk action failed: ${errorMessage(err)}. The list was refreshed.`);
      onChanged();
      throw err;
    } finally {
      setBulkBusy(false);
    }
  };
  const plural = (n: number) => `${n} check${n === 1 ? '' : 's'}`;

  const onDelete = (check: Check) =>
    confirmDelete({
      label: check.name,
      onDelete: () => deleteCheck(suiteId, check.id),
      onDone: onChanged,
    });

  const onSnooze = async (check: Check, hours: number, label: string) => {
    try {
      await snoozeCheck(suiteId, check.id, hours);
      message.success(`${check.name}: alerts snoozed for ${label}`);
      onChanged();
    } catch (err) {
      message.error(`Snooze failed: ${errorMessage(err)}`);
    }
  };

  const onSetEnabled = async (check: Check, enabled: boolean) => {
    try {
      await updateCheck(suiteId, check.id, { enabled });
      message.success(
        enabled
          ? `${check.name}: enabled, it runs again from the next run`
          : `${check.name}: disabled, runs skip it and its history is kept`,
      );
      onChanged();
    } catch (err) {
      message.error(`${enabled ? 'Enable' : 'Disable'} failed: ${errorMessage(err)}`);
    }
  };

  const onUnsnooze = async (check: Check) => {
    try {
      await clearCheckSnooze(suiteId, check.id);
      message.success(`${check.name}: alerts active again`);
      onChanged();
    } catch (err) {
      message.error(`Unsnooze failed: ${errorMessage(err)}`);
    }
  };

  const onRebaseline = (check: Check) =>
    modal.confirm({
      title: `Re-baseline “${check.name}”?`,
      content: rebaselineCopy(check.kind),
      okText: 'Re-baseline',
      onOk: async () => {
        try {
          await rebaselineCheck(suiteId, check.id);
          message.success(
            check.kind === 'anomaly'
              ? `${check.name}: history dropped — it reports skip until enough runs have built it up again`
              : `${check.name}: baseline dropped — the next run recaptures it`,
          );
          onChanged();
        } catch (err) {
          message.error(`Re-baseline failed: ${errorMessage(err)}`);
          // Re-throw so antd keeps the confirm OPEN on failure — resolving here would close it
          // exactly like a success (the #204 drift useConfirmDelete exists to prevent).
          throw err;
        }
      },
    });

  if (state.status === 'loading') {
    return <Spin description="Loading checks…" />;
  }
  if (state.status === 'error') {
    return <Alert type="error" showIcon title="Failed to load checks" description={state.error} />;
  }
  const checks = state.data;
  const selectedIds = checks.filter((c) => selected.has(c.id)).map((c) => c.id);
  const allSelected = checks.length > 0 && selectedIds.length === checks.length;
  const overBulkLimit = exceedsBulkLimit(selectedIds.length);

  const onBulkDelete = () =>
    modal.confirm({
      title: `Delete ${plural(selectedIds.length)}?`,
      content:
        'Each check is deleted together with its results, version history and baseline. Past runs will show fewer checks. This cannot be undone.',
      okText: `Delete ${plural(selectedIds.length)}`,
      okType: 'danger',
      // Rejecting keeps the confirm open on failure, like the single delete.
      onOk: () =>
        runBulk(
          () => bulkDeleteChecks(suiteId, selectedIds),
          (n) => `${plural(n)} deleted`,
        ),
    });

  return (
    <Card
      size="small"
      title={`Checks (${checks.length})`}
      extra={
        <Flex gap={8}>
          {canEditChecks && (
            <Button size="small" onClick={() => setSuggestOpen(true)}>
              Suggest checks
            </Button>
          )}
          {canEditChecks && (
            <Button type="primary" size="small" onClick={onAdd}>
              Add check
            </Button>
          )}
        </Flex>
      }
    >
      {/* Mounted only while open, so each opening starts from "leave as it is" — a tier
          chosen for one selection must not be pre-filled for the next. */}
      {thresholdsOpen && (
        <BulkThresholdsModal
          open={thresholdsOpen}
          count={selectedIds.length}
          inheriting={checks.filter((c) => selected.has(c.id) && c.inherited).length}
          onCancel={() => setThresholdsOpen(false)}
          onApply={async (thresholds) => {
            await runBulk(
              () => bulkSetThresholds(suiteId, selectedIds, thresholds),
              (n) => `Thresholds set on ${plural(n)}`,
            );
            setThresholdsOpen(false);
          }}
        />
      )}
      <SuggestChecksDrawer
        suiteId={suiteId}
        open={suggestOpen}
        onClose={() => setSuggestOpen(false)}
        onAdded={onChanged}
        onQueueChanged={onQueueChanged}
      />
      {checks.length === 0 ? (
        <EmptyState
          compact
          title="No checks yet"
          description="A check is one rule the data must meet."
          action={canEditChecks ? { label: 'Add a check', onClick: onAdd } : undefined}
          note={canEditChecks ? undefined : 'You have view access to this suite.'}
        />
      ) : (
        <>
          {canEditChecks && (
            <Flex
              align="center"
              gap={12}
              wrap
              style={{ marginBottom: 8, minHeight: 32 }}
              data-testid="checks-bulk-bar"
            >
              <Checkbox
                checked={allSelected}
                indeterminate={selectedIds.length > 0 && !allSelected}
                onChange={(e) =>
                  setSelected(e.target.checked ? new Set(checks.map((c) => c.id)) : new Set())
                }
              >
                Select all
              </Checkbox>
              {selectedIds.length > 0 && (
                <>
                  <Typography.Text type="secondary">{selectedIds.length} selected</Typography.Text>
                  {overBulkLimit && (
                    <Typography.Text type="warning">
                      At most {BULK_CHECKS_MAX} checks can be changed at once — clear some.
                    </Typography.Text>
                  )}
                  <Dropdown
                    menu={{
                      items: SNOOZE_PRESETS.map((p) => ({ key: p.key, label: p.label })),
                      onClick: ({ key }) => {
                        const preset = SNOOZE_PRESETS.find((p) => p.key === key);
                        if (!preset) return;
                        void runBulk(
                          () => bulkSnoozeChecks(suiteId, selectedIds, preset.hours),
                          (n) => `${plural(n)}: alerts snoozed for ${preset.label}`,
                        ).catch(() => undefined);
                      },
                    }}
                    trigger={['click']}
                    disabled={bulkBusy || overBulkLimit}
                  >
                    <Button size="small" loading={bulkBusy} disabled={overBulkLimit}>
                      Snooze selected
                    </Button>
                  </Dropdown>
                  <Button
                    size="small"
                    disabled={bulkBusy || overBulkLimit}
                    onClick={() =>
                      void runBulk(
                        () => bulkUnsnoozeChecks(suiteId, selectedIds),
                        (n) => `${plural(n)}: alerts active again`,
                      ).catch(() => undefined)
                    }
                  >
                    Unsnooze selected
                  </Button>
                  <Button
                    size="small"
                    disabled={bulkBusy || overBulkLimit}
                    onClick={() => setThresholdsOpen(true)}
                  >
                    Set thresholds
                  </Button>
                  <Button
                    size="small"
                    disabled={bulkBusy || overBulkLimit}
                    onClick={() =>
                      void runBulk(
                        () => bulkSetChecksEnabled(suiteId, selectedIds, false),
                        (n) => (n ? `${plural(n)} disabled` : 'Already disabled: nothing changed'),
                      ).catch(() => undefined)
                    }
                  >
                    Disable selected
                  </Button>
                  <Button
                    size="small"
                    disabled={bulkBusy || overBulkLimit}
                    onClick={() =>
                      void runBulk(
                        () => bulkSetChecksEnabled(suiteId, selectedIds, true),
                        (n) => (n ? `${plural(n)} enabled` : 'Already enabled: nothing changed'),
                      ).catch(() => undefined)
                    }
                  >
                    Enable selected
                  </Button>
                  <Button
                    size="small"
                    danger
                    disabled={bulkBusy || overBulkLimit}
                    onClick={onBulkDelete}
                  >
                    Delete selected
                  </Button>
                </>
              )}
            </Flex>
          )}
          <SimpleList
            dataSource={checks}
            renderItem={(check) => (
              <SimpleList.Item
                actions={[
                  // Snooze/unsnooze are edit-gated (backend 403s a viewer), so the
                  // control renders only with the capability — like TriggersPanel.
                  ...(!canEditChecks
                    ? []
                    : isSnoozed(check, now)
                      ? [
                          <Button
                            key="snooze"
                            type="link"
                            size="small"
                            aria-label={`Unsnooze ${check.name}`}
                            onClick={() => onUnsnooze(check)}
                          >
                            Unsnooze
                          </Button>,
                        ]
                      : [
                          <Dropdown
                            key="snooze"
                            menu={{
                              items: SNOOZE_PRESETS.map((p) => ({ key: p.key, label: p.label })),
                              onClick: ({ key }) => {
                                const preset = SNOOZE_PRESETS.find((p) => p.key === key);
                                if (preset) void onSnooze(check, preset.hours, preset.label);
                              },
                            }}
                            trigger={['click']}
                          >
                            <Button type="link" size="small" aria-label={`Snooze ${check.name}`}>
                              Snooze
                            </Button>
                          </Dropdown>,
                        ]),
                  // Re-baseline is for the kinds that keep a stored baseline (the backend 422s
                  // other kinds) and edit-gated like snooze.
                  ...(canEditChecks && STATEFUL_MONITOR_KINDS.has(check.kind)
                    ? [
                        <Button
                          key="rebaseline"
                          type="link"
                          size="small"
                          aria-label={`Re-baseline ${check.name}`}
                          onClick={() => onRebaseline(check)}
                        >
                          Re-baseline
                        </Button>,
                      ]
                    : []),
                  ...(canEditChecks
                    ? [
                        <Button
                          key="enabled"
                          type="link"
                          size="small"
                          aria-label={`${isDisabled(check) ? 'Enable' : 'Disable'} ${check.name}`}
                          onClick={() => onSetEnabled(check, isDisabled(check))}
                        >
                          {isDisabled(check) ? 'Enable' : 'Disable'}
                        </Button>,
                      ]
                    : []),
                  // Each row's actions carry the check's name (#1673): a list of identical
                  // "Edit" / "Delete" buttons does not say which check each one acts on.
                  <Button
                    key="edit"
                    type="link"
                    size="small"
                    aria-label={`Edit ${check.name}`}
                    onClick={() => onEdit(check)}
                  >
                    Edit
                  </Button>,
                  <Button
                    key="delete"
                    type="link"
                    size="small"
                    danger
                    aria-label={`Delete ${check.name}`}
                    onClick={() => onDelete(check)}
                  >
                    Delete
                  </Button>,
                ]}
              >
                <Flex vertical gap={4}>
                  <Flex gap={8} align="center" wrap>
                    {canEditChecks && (
                      <Checkbox
                        aria-label={`Select ${check.name}`}
                        checked={selected.has(check.id)}
                        onChange={(e) => toggle(check.id, e.target.checked)}
                      />
                    )}
                    <Typography.Text strong type={isDisabled(check) ? 'secondary' : undefined}>
                      {check.name}
                    </Typography.Text>
                    <DisabledTag check={check} />
                    {/* Engine + dimension badges (#1551, checkBadges.tsx). */}
                    <EngineTag engine={check.engine} />
                    <AutomaticTag origin={check.origin} />
                    <InheritedTag check={check} />
                    <DimensionTag dimension={check.dimension} />
                    <SnoozedTag check={check} now={now} />
                    <TagChips tags={check.tags} label={`${check.name} tags`} size="small" />
                  </Flex>
                  <Flex gap={6} align="center" wrap>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {check.expectation_type}
                    </Typography.Text>
                    {formatThresholdsCompact(check) && (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        · {formatThresholdsCompact(check)}
                      </Typography.Text>
                    )}
                  </Flex>
                </Flex>
              </SimpleList.Item>
            )}
          />
        </>
      )}
    </Card>
  );
}
