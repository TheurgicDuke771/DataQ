import { Flex, Tag, Typography } from 'antd';
import type { Run, TestResultsImport } from '../../api/runs';
import { RowLink } from '../shared/RowLink';
import { RunStatusTag } from '../shared/StatusTag';

const STATUS: Record<string, { label: string; color: string }> = {
  queued: { label: 'Queued', color: 'processing' },
  pending: { label: 'Retrying', color: 'processing' },
  imported: { label: 'Imported', color: 'success' },
  partial: { label: 'Partly imported', color: 'warning' },
  unavailable: { label: 'Not imported', color: 'warning' },
  failed: { label: 'Import failed', color: 'error' },
};

const REASON: Record<string, string> = {
  missing: 'artefacts not published yet',
  stale: 'artefacts belong to another build',
  malformed: 'artefacts could not be parsed',
  config_invalid: 'connection settings no longer valid',
  import_error: 'import error',
  partial: 'some tests could not be recorded',
  timed_out: 'gave up after 24 hours',
  turned_off: 'import turned off',
  retry_error: 'kept failing',
};

function explain(state: TestResultsImport): string | null {
  const parts: string[] = [];
  if (state.imported != null) parts.push(`${state.imported} recorded`);
  if (state.failed) parts.push(`${state.failed} not recorded`);
  const unmapped = Object.values(state.unmapped ?? {}).reduce((a, b) => a + b, 0);
  if (unmapped) parts.push(`${unmapped} on no asset`);
  for (const reason of [state.reason, state.last_reason]) {
    if (reason && REASON[reason] && !parts.includes(REASON[reason])) parts.push(REASON[reason]);
  }
  if (state.detail === 'read_failed') parts.push('artefacts could not be read');
  return parts.length ? parts.join(' · ') : null;
}

/**
 * The "Imported tests" cell of a pipeline run (ADR 0057): what importing the build's own dbt
 * tests did, said in text (not only a tooltip), and links to the import runs this page loaded.
 */
export function ImportedTestsCell({
  state,
  runIds,
  runsById,
}: {
  state: TestResultsImport | null | undefined;
  runIds: string[];
  runsById: Map<string, Run>;
}) {
  if (!state) return <Typography.Text type="secondary">—</Typography.Text>;
  const shown = STATUS[state.status] ?? { label: state.status, color: 'default' };
  const runs = runIds.map((id) => runsById.get(id)).filter((r): r is Run => r !== undefined);
  const more = runIds.length - runs.length;
  const detail = explain(state);
  return (
    <Flex vertical gap={4}>
      <Flex gap={6} wrap="wrap" align="center">
        <Tag color={shown.color}>{shown.label}</Tag>
        {runs.map((r) => (
          <RowLink key={r.id} to={`/results/${r.id}`}>
            <RunStatusTag status={r.status} />
          </RowLink>
        ))}
        {more > 0 && <Typography.Text type="secondary">+{more} more</Typography.Text>}
      </Flex>
      {detail && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {detail}
        </Typography.Text>
      )}
    </Flex>
  );
}
