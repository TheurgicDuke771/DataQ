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
  superseded: 'a newer build replaced its artefacts',
  timed_out: 'gave up after 24 hours',
  turned_off: 'import turned off',
  retry_error: 'kept failing',
};

function unmappedTotal(state: TestResultsImport): number {
  return Object.values(state.unmapped ?? {}).reduce((a, b) => a + b, 0);
}

/** Tests the import left out, though it finished: the same rule as the MCP's `all_recorded`. */
function leftOut(state: TestResultsImport): boolean {
  return Boolean(
    state.failed || state.over_cap || state.not_recorded_disabled || unmappedTotal(state),
  );
}

function explain(state: TestResultsImport): string | null {
  const parts: string[] = [];
  if (state.imported != null) parts.push(`${state.imported} recorded`);
  if (state.already_imported) parts.push(`${state.already_imported} already on record`);
  if (state.failed) parts.push(`${state.failed} not recorded`);
  if (state.not_recorded_disabled)
    parts.push(`${state.not_recorded_disabled} on switched-off checks`);
  if (state.over_cap) parts.push(`${state.over_cap} over the 20,000-test cap`);
  const unmapped = unmappedTotal(state);
  if (unmapped) parts.push(`${unmapped} on no asset`);
  // A read that raised is recorded as `missing` with `read_failed`: the artefacts may well be
  // published, so say the read failed, not that they are absent.
  const readFailed = state.detail === 'read_failed';
  for (const reason of [state.reason, state.last_reason]) {
    if (!reason || (readFailed && reason === 'missing')) continue;
    if (REASON[reason] && !parts.includes(REASON[reason])) parts.push(REASON[reason]);
  }
  if (readFailed) parts.push('artefacts could not be read');
  return parts.length ? parts.join(' · ') : null;
}

function label(state: TestResultsImport): { label: string; color: string } {
  const recordedAny = Boolean(state.imported || state.already_imported);
  if (state.status === 'imported' && leftOut(state))
    return { label: 'Imported, incomplete', color: 'warning' };
  // Turned off part-way: some tests were recorded before it stopped.
  if (state.status === 'unavailable' && recordedAny)
    return { label: 'Partly imported', color: 'warning' };
  return STATUS[state.status] ?? { label: state.status, color: 'default' };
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
  const shown = label(state);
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
