import { Alert, Button, Descriptions, Flex, Tag, Typography } from 'antd';

import type { AnchorVerification, AuditChainStatus } from '../../api/admin';
import { formatTimestamp } from '../../components/results/resultsFormat';
import { Section } from './parts';
import { STATUS_TAG, useAuditChainVerify } from './useAuditChainVerify';

/** Tamper-evidence status for the append-only audit log (ADR 0041 §9). */
export function AuditChainCard() {
  const { state, verify } = useAuditChainVerify();

  return (
    <Section title="Audit chain">
      <Typography.Text type="secondary">
        Every audit event is hashed over the one before it, so a row that was edited or removed
        breaks the chain. Verification reads the whole hashed set into memory and may take a while
        on a large log, so it only runs when you ask for it.
      </Typography.Text>

      <Flex align="center" gap={12} wrap>
        <Button type="primary" onClick={verify} loading={state.status === 'running'}>
          Verify now
        </Button>
        {state.status === 'idle' && <Tag>Not verified this session</Tag>}
        {state.status === 'done' && (
          <>
            <Tag color={STATUS_TAG[state.result.status].color}>
              {STATUS_TAG[state.result.status].label}
            </Tag>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              Checked {formatTimestamp(state.checkedAt)}
            </Typography.Text>
          </>
        )}
        {state.status === 'failed' && <Tag color="orange">Not verified — the check failed</Tag>}
      </Flex>

      {state.status === 'failed' && (
        <Alert
          type="error"
          showIcon
          title="Could not verify the audit chain"
          description={
            <Flex vertical gap={4}>
              <span>
                {state.failure.message} — this says nothing about whether the chain is intact, only
                that the check did not complete.
              </span>
              {state.failure.requestId && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  Request ID: <Typography.Text code>{state.failure.requestId}</Typography.Text>
                </Typography.Text>
              )}
            </Flex>
          }
        />
      )}

      {state.status === 'done' && <ChainResult result={state.result} />}
    </Section>
  );
}

function EventsAlert({
  count,
  ids,
  title,
  detail,
}: {
  count: number;
  ids: string[];
  title: string;
  detail: string;
}) {
  if (count === 0) return null;
  return (
    <Alert
      type="error"
      showIcon
      title={`${count} ${title}`}
      description={
        <Flex vertical gap={4}>
          <span>{detail}</span>
          {ids.length > 0 && (
            <ul style={{ margin: 0, paddingInlineStart: 20 }}>
              {ids.map((id) => (
                <li key={id}>
                  <Typography.Text code>{id}</Typography.Text>
                </li>
              ))}
            </ul>
          )}
          {count > ids.length && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {ids.length} of {count} listed.
            </Typography.Text>
          )}
        </Flex>
      }
    />
  );
}

function ChainResult({ result }: { result: AuditChainStatus }) {
  return (
    <Flex vertical gap={12}>
      {result.status === 'broken' && result.first_break && (
        <Alert
          type="error"
          showIcon
          title="The audit chain is broken"
          description={
            <Flex vertical gap={4}>
              <span>
                First break at event{' '}
                <Typography.Text code>{result.first_break.event_id}</Typography.Text>
                {result.first_break.occurred_at
                  ? `, recorded ${formatTimestamp(result.first_break.occurred_at)}`
                  : ' (its timestamp could not be read)'}
                . Events written after this point cannot be shown to be untampered.
              </span>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                Expected previous hash{' '}
                <Typography.Text code>
                  {result.first_break.expected_prev_hash ?? '—'}
                </Typography.Text>
                , found{' '}
                <Typography.Text code>{result.first_break.actual_prev_hash ?? '—'}</Typography.Text>
              </Typography.Text>
            </Flex>
          }
        />
      )}
      <EventsAlert
        count={result.unreached_count ?? 0}
        ids={result.unreached_event_ids ?? []}
        title="event(s) are not part of the chain"
        detail="No link from the newest event leads to them. Either they were added to the table directly, or the record of which event is newest was altered and they are the real history. Compare them with a backup or a published chain head before you rely on either."
      />
      <EventsAlert
        count={result.late_unhashed_count ?? 0}
        ids={result.late_unhashed_event_ids ?? []}
        title="event(s) have no hash but were recorded after the chain started"
        detail="DataQ hashes every event it writes, so these were added to the table directly. Compare them with a backup before you rely on them."
      />
      {result.status === 'empty' && (
        <Alert
          type="info"
          showIcon
          title="No hashed events yet"
          description="Nothing has been written to the chain, so there is nothing to verify. This is not the same as a verified-intact log."
        />
      )}

      <Descriptions column={1} size="small">
        <Descriptions.Item label="Events in chain">{result.verified_count}</Descriptions.Item>
        <Descriptions.Item label="Not covered by the chain">
          {result.unverifiable_legacy_count === 0 ? (
            <Typography.Text type="secondary">None</Typography.Text>
          ) : (
            `${result.unverifiable_legacy_count} event(s) from before the chain started — real history, just not hash-covered`
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Scrubbed">
          {(result.scrubbed_count ?? 0) === 0 ? (
            <Typography.Text type="secondary">None</Typography.Text>
          ) : (
            `${result.scrubbed_count} event(s) whose config was scrubbed — vouched for by a scrub record, not their own hash`
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Chain head">
          {result.chain_head_hash ? (
            <Typography.Text code copyable={{ text: result.chain_head_hash }}>
              {result.chain_head_hash.slice(0, 16)}…
            </Typography.Text>
          ) : (
            <Typography.Text type="secondary">None</Typography.Text>
          )}
        </Descriptions.Item>
        <Descriptions.Item label="External anchor">
          {result.anchor_mode === 'webhook' ? (
            <Tag color="green">Anchored off-box (webhook)</Tag>
          ) : result.anchor_mode === 'object_lock' ? (
            <Tag color="green">Anchored off-box (immutable object store)</Tag>
          ) : (
            <Flex vertical gap={2}>
              <Tag>Not configured</Tag>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                Without an anchor the chain is only internally consistent — anyone able to rewrite
                the whole table could also rewrite the hashes.
              </Typography.Text>
            </Flex>
          )}
        </Descriptions.Item>
        {result.anchors && (
          <Descriptions.Item label="Anchors read back">
            <AnchorReadBack anchors={result.anchors} />
          </Descriptions.Item>
        )}
      </Descriptions>
    </Flex>
  );
}

const ANCHOR_TAG: Record<
  AnchorVerification['status'] | 'malformed' | 'unanchored',
  { color: string; label: string }
> = {
  ok: { color: 'green', label: 'Every published head is in the chain' },
  mismatch: { color: 'red', label: 'A published head is missing from the chain' },
  malformed: { color: 'orange', label: 'An object under the anchor prefix is not an anchor' },
  unanchored: { color: 'red', label: 'A scrub has no receipt in the store' },
  empty: { color: 'default', label: 'Nothing published yet' },
  unavailable: { color: 'orange', label: 'Anchor store unreachable — not checked' },
};

function AnchorReadBack({ anchors }: { anchors: AnchorVerification }) {
  const unanchored = anchors.unanchored_scrub_count ?? 0;
  const tag =
    anchors.status !== 'mismatch' || anchors.missing_count > 0
      ? ANCHOR_TAG[anchors.status]
      : unanchored > 0
        ? ANCHOR_TAG.unanchored
        : ANCHOR_TAG.malformed;
  return (
    <Flex vertical gap={4}>
      <Tag color={tag.color}>{tag.label}</Tag>
      {anchors.status === 'unavailable' ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {anchors.error} — this says nothing about the anchors, only that they could not be read.
        </Typography.Text>
      ) : (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {anchors.checked_count} checked{anchors.truncated ? ' (newest only)' : ''}:{' '}
          {anchors.present_count} present, {anchors.purged_count} explained by retention,{' '}
          {anchors.missing_count} missing, {anchors.malformed_count} not an anchor.
        </Typography.Text>
      )}
      {anchors.status === 'mismatch' && anchors.missing_count > 0 && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          A missing head means the database was restored to before that anchor was published, or the
          chain was rewritten. Heads older than the last retention purge are expected to be gone and
          are counted separately.
        </Typography.Text>
      )}
      {anchors.status !== 'unavailable' && (anchors.scrub_receipt_count ?? 0) + unanchored > 0 && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {anchors.scrub_receipt_count ?? 0} scrub receipt(s) read, {unanchored} scrub(s) with no
          receipt, {anchors.orphan_receipt_count ?? 0} receipt(s) naming no scrub.
        </Typography.Text>
      )}
      {unanchored > 0 && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          A scrub with no receipt was not written by the app, or its receipt failed to publish (the
          log says which). Scrubs from before the anchor's first publish are not judged.
        </Typography.Text>
      )}
      {(anchors.unanchored_scrub_event_ids ?? []).map((id) => (
        <Typography.Text key={`scrub-${id}`} code style={{ fontSize: 12 }}>
          unanchored scrub: {id}
        </Typography.Text>
      ))}
      {anchors.findings.map((f, i) => (
        <Typography.Text key={`${i}-${f.key}`} code style={{ fontSize: 12 }}>
          {f.match}: {f.key}
        </Typography.Text>
      ))}
    </Flex>
  );
}
