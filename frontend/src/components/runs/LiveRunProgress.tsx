import { App, Alert, Button, Empty, Flex, Progress, Spin, Typography } from 'antd';
import { Drawer } from '../shared/Drawer';
import SimpleList from '../SimpleList';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';

import {
  cancelRun,
  getRunProgress,
  type ResultStatus,
  type RunProgress,
  type RunStatus,
} from '../../api/runs';
import { formatDurationMs, RUN_BAR_STATUS } from '../results/resultsFormat';
import { errorMessage } from '../../utils/errors';
import { ResultStatusTag, RunStatusTag } from '../shared/StatusTag';

/** Run lifecycle states past which polling stops. */
const TERMINAL: readonly RunStatus[] = ['succeeded', 'failed', 'cancelled'];
const DEFAULT_POLL_MS = 1500;

function isTerminal(status: RunStatus): boolean {
  return TERMINAL.includes(status);
}

/**
 * Live run-progress drawer — opens on a queued run and polls `GET /runs/{id}/progress` until the
 * run is terminal, showing the run lifecycle, a completed/total bar.
 */
export function LiveRunProgress({
  runId,
  suiteName,
  canManage,
  pollMs = DEFAULT_POLL_MS,
  onClose,
}: {
  runId: string | null;
  suiteName: string | null;
  canManage: boolean;
  /** Poll interval; overridable so tests can drive it deterministically. */
  pollMs?: number;
  onClose: () => void;
}) {
  return (
    <Drawer
      open={runId !== null}
      onClose={onClose}
      size={560}
      title={`Run progress${suiteName ? ` · ${suiteName}` : ''}`}
      destroyOnHidden
    >
      {runId !== null && (
        <LiveRunProgressBody key={runId} runId={runId} canManage={canManage} pollMs={pollMs} />
      )}
    </Drawer>
  );
}

function LiveRunProgressBody({
  runId,
  canManage,
  pollMs,
}: {
  runId: string;
  canManage: boolean;
  pollMs: number;
}) {
  const { message } = App.useApp();
  const [progress, setProgress] = useState<RunProgress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // `stopped` latches once the run reaches a terminal state (poll-observed or cancel-forced).
  const stoppedRef = useRef(false);

  // Poll until terminal via a self-scheduling timeout (not setInterval, so a slow request can't
  // pile up overlapping fetches).
  useEffect(() => {
    let active = true;
    stoppedRef.current = false;
    const tick = async () => {
      try {
        const next = await getRunProgress(runId);
        if (!active || stoppedRef.current) return;
        setProgress(next);
        setError(null);
        if (isTerminal(next.status)) {
          stoppedRef.current = true;
        } else {
          timerRef.current = setTimeout(tick, pollMs);
        }
      } catch (err) {
        if (!active || stoppedRef.current) return;
        setError(errorMessage(err, String(err)));
        // Keep polling through a transient error rather than freezing the live view; the cadence is
        // bounded by pollMs, and a terminal status / unmount still stops it.
        timerRef.current = setTimeout(tick, pollMs);
      }
    };
    void tick();
    return () => {
      active = false;
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [runId, pollMs]);

  const onCancel = async () => {
    setCancelling(true);
    try {
      const run = await cancelRun(runId);
      // Stop polling and latch terminal so an in-flight pre-cancel poll can't
      // flip the status back to `running`.
      stoppedRef.current = true;
      if (timerRef.current) clearTimeout(timerRef.current);
      setProgress((p) => (p ? { ...p, status: run.status, finished_at: run.finished_at } : p));
      // No success toast: antd's toasts are role="alert", so it would be announced on top of the
      // live region's "Run cancelled", and the status tag already shows it on screen.
    } catch (err) {
      message.error(`Cancel failed: ${errorMessage(err)}`);
    } finally {
      setCancelling(false);
    }
  };

  // The live region is on the page from the first render, empty: a region added together with
  // its text is not reliably announced, so it must exist before its first message (#1673).
  // Non-zero per-status counts, computed once: the tags show them, the region speaks them.
  const tallies = progress
    ? (Object.entries(progress.counts).filter(([, n]) => n > 0) as [ResultStatus, number][])
    : [];
  const announcement = progress
    ? progressAnnouncement(
        progress.status,
        progress.completed_checks,
        progress.total_checks,
        tallies,
      )
    : '';
  return (
    <>
      <span role="status" aria-live="polite" className="dq-sr-only" data-testid="run-announce">
        {announcement}
      </span>
      {progress ? (
        <ProgressView
          progress={progress}
          tallies={tallies}
          error={error}
          canManage={canManage}
          cancelling={cancelling}
          onCancel={onCancel}
        />
      ) : error ? (
        <Alert type="error" showIcon title="Failed to load run progress" description={error} />
      ) : (
        <Spin description="Starting run…" size="large" />
      )}
    </>
  );
}

function ProgressView({
  progress,
  tallies,
  error,
  canManage,
  cancelling,
  onCancel,
}: {
  progress: RunProgress;
  tallies: [ResultStatus, number][];
  /** A transient poll error while earlier progress is still shown. */
  error: string | null;
  canManage: boolean;
  cancelling: boolean;
  onCancel: () => void;
}) {
  const { status, total_checks, completed_checks, checks, elapsed_ms, batched_pending } = progress;
  const terminal = isTerminal(status);
  const percent = total_checks > 0 ? Math.round((completed_checks / total_checks) * 100) : 0;
  // A RUNNING run that has resolved nothing has no honest percentage to draw — see the component
  // docstring.
  const queued = status === 'queued';
  const noProgressToShowYet = status === 'running' && completed_checks === 0 && total_checks > 0;
  // Only render an elapsed time the server actually measured.
  const elapsed =
    elapsed_ms === null || elapsed_ms === undefined ? null : formatDurationMs(elapsed_ms);
  // Per-status histogram of resolved checks (#316) — show only non-zero buckets;
  // an all-pending run has none yet, so the row stays empty until results land.

  return (
    <Flex vertical gap={16}>
      <Flex gap={12} align="center" wrap>
        <RunStatusTag status={status} />
        <Typography.Text type="secondary">
          {completed_checks} / {total_checks} checks
        </Typography.Text>
        {elapsed !== null && (
          <Typography.Text type="secondary" data-testid="run-elapsed">
            {terminal ? 'took' : 'running for'} {elapsed}
          </Typography.Text>
        )}
        {canManage && !terminal && (
          <Button danger size="small" loading={cancelling} onClick={onCancel}>
            Cancel
          </Button>
        )}
      </Flex>

      {queued && (
        <Flex gap={10} align="center" data-testid="run-queued">
          <Spin size="small" />
          <Typography.Text type="secondary">
            Queued — waiting for a worker to pick this run up.
          </Typography.Text>
        </Flex>
      )}

      {noProgressToShowYet ? (
        <Flex gap={10} align="center" data-testid="run-heartbeat">
          <Spin size="small" />
          {/* The "why" is offered only when the server says the run's composition
              supports it (`batched_pending`). Inferring it from
              `completed_checks === 0` asserted a mechanism that is wrong for a
              comparison-only suite that is merely slow — the same
              confidently-wrong shape this component exists to avoid. */}
          <Typography.Text type="secondary">
            {batched_pending
              ? 'Running — no check has resolved yet. The remaining checks are evaluated in batches, so they report together rather than one by one.'
              : 'Running — no check has resolved yet.'}
          </Typography.Text>
        </Flex>
      ) : (
        !queued && (
          <Progress aria-label="Run progress" percent={percent} status={RUN_BAR_STATUS[status]} />
        )
      )}

      {tallies.length > 0 && (
        <Flex gap={6} wrap>
          {tallies.map(([s, n]) => (
            <ResultStatusTag key={s} status={s}>
              {s} · {n}
            </ResultStatusTag>
          ))}
        </Flex>
      )}

      {/* A transient poll error while we still have prior progress to show. */}
      {error && (
        <Alert type="warning" showIcon title="Progress update failed" description={error} />
      )}

      {checks.length === 0 ? (
        <Empty description="This suite has no checks to run." />
      ) : (
        <SimpleList<(typeof checks)[number]>
          size="small"
          dataSource={checks}
          rowKey="check_id"
          renderItem={(c) => (
            <SimpleList.Item>
              <Typography.Text>{c.name}</Typography.Text>
              <CheckStatus status={c.status} terminal={terminal} />
            </SimpleList.Item>
          )}
        />
      )}

      {/* Always offer the persistent results surface — the drawer can be closed
          mid-run, and (unlike the old navigate-on-run) it's the only in-app path
          back to this run until the recent-runs table lands. */}
      <Link to="/results">View full results →</Link>
    </Flex>
  );
}

/**
 * A check's status cell: a resolved check shows its severity tag; a pending check spins *while the
 * run is live*, but on a terminal run (a check that never produced a result.
 */
function CheckStatus({ status, terminal }: { status: ResultStatus | null; terminal: boolean }) {
  if (status === null) {
    if (terminal) {
      return <Typography.Text type="secondary">not run</Typography.Text>;
    }
    return (
      <Flex gap={6} align="center">
        <Spin size="small" />
        <Typography.Text type="secondary">pending</Typography.Text>
      </Flex>
    );
  }
  return <ResultStatusTag status={status} />;
}

/** The live region's text (#1673): the run's status, how far it has got in quarters while
 *  running, and the outcome when it ends. Coarse on purpose, so a screen reader is not interrupted by every
 *  poll. */
function progressAnnouncement(
  status: RunStatus,
  completed: number,
  total: number,
  tallies: [string, number][],
): string {
  if (status === 'queued') return 'Run queued.';
  if (isTerminal(status)) {
    const outcome = tallies.map(([s, n]) => `${n} ${s}`).join(', ');
    return `Run ${status}: ${completed} of ${total} checks done${outcome ? ` (${outcome})` : ''}.`;
  }
  if (total === 0) return 'Run running.';
  // Every check resolved, the run still finishing (incidents, alerts): not "100% done".
  if (completed >= total) return 'Run running: all checks done, finishing.';
  const quarter = Math.floor((completed / total) * 4) * 25;
  return quarter === 0 ? 'Run running.' : `Run running: about ${quarter}% of checks done.`;
}
