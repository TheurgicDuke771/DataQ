import { fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AuditChainStatus } from '../../../src/api/admin';
import { verifyAuditChain } from '../../../src/api/admin';
import { AuditChainCard } from '../../../src/pages/admin/AuditChainCard';
import { renderSubPage } from './adminFixtures';

vi.mock('../../../src/api/admin', () => ({ verifyAuditChain: vi.fn() }));

const mockVerify = vi.mocked(verifyAuditChain);

const CHAIN_OK: AuditChainStatus = {
  status: 'ok',
  verified_count: 412,
  unverifiable_legacy_count: 0,
  chain_head_hash: 'abcdef0123456789abcdef0123456789',
  anchor_mode: 'none',
  first_break: null,
};

// Braces are load-bearing: `mockResolvedValue` returns the mock, and a function
// returned from beforeEach is run by vitest as a teardown hook — which would
// call the mock an extra time and leave an unhandled rejection behind it.
beforeEach(() => {
  mockVerify.mockResolvedValue(CHAIN_OK);
});
afterEach(() => vi.clearAllMocks());

describe('AuditChainCard', () => {
  it('does not verify on mount — the check reads the whole hashed set', async () => {
    renderSubPage(<AuditChainCard />);
    expect(await screen.findByText('Not verified this session')).toBeInTheDocument();
    expect(mockVerify).not.toHaveBeenCalled();
    expect(screen.getByText(/may take a while on a large log/)).toBeInTheDocument();
  });

  it('reports an intact chain with its counts, and says an unanchored chain is only internally consistent', async () => {
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('Intact')).toBeInTheDocument();
    expect(mockVerify).toHaveBeenCalledTimes(1);
    expect(screen.getByText('412')).toBeInTheDocument();
    expect(screen.getByText('Not configured')).toBeInTheDocument();
    expect(screen.getByText(/could also rewrite the hashes/)).toBeInTheDocument();
  });

  it('reports a break with the blamed event rather than a bare failure', async () => {
    mockVerify.mockResolvedValue({
      status: 'broken',
      verified_count: 9,
      unverifiable_legacy_count: 3,
      chain_head_hash: 'deadbeef',
      anchor_mode: 'webhook',
      first_break: {
        event_id: 'ev-42',
        occurred_at: '2026-08-20T10:00:00Z',
        expected_prev_hash: 'aaa',
        actual_prev_hash: 'bbb',
      },
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('The audit chain is broken')).toBeInTheDocument();
    expect(screen.getByText('Broken')).toBeInTheDocument();
    expect(screen.getByText('ev-42')).toBeInTheDocument();
    expect(screen.queryByText('Intact')).not.toBeInTheDocument();
    // Legacy rows are reported, never folded into the verified count.
    expect(screen.getByText(/3 event\(s\) from before the chain started/)).toBeInTheDocument();
  });

  it('names the events that sit beside an otherwise intact chain', async () => {
    mockVerify.mockResolvedValue({
      ...CHAIN_OK,
      status: 'broken',
      unreached_count: 3,
      unreached_event_ids: ['ev-stray'],
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('3 event(s) are not part of the chain')).toBeInTheDocument();
    expect(screen.getAllByRole('listitem').map((li) => li.textContent)).toEqual(['ev-stray']);
    expect(screen.getByText('1 of 3 listed.')).toBeInTheDocument();
    expect(screen.getByText('Broken')).toBeInTheDocument();
    expect(screen.queryByText('The audit chain is broken')).not.toBeInTheDocument();
  });

  it('names unhashed events recorded after the chain started', async () => {
    mockVerify.mockResolvedValue({
      ...CHAIN_OK,
      status: 'broken',
      late_unhashed_count: 2,
      late_unhashed_event_ids: ['ev-late-2', 'ev-late-1'],
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(
      await screen.findByText('2 event(s) have no hash but were recorded after the chain started'),
    ).toBeInTheDocument();
    expect(screen.getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'ev-late-2',
      'ev-late-1',
    ]);
    expect(screen.queryByText(/listed\./)).not.toBeInTheDocument();
    expect(screen.queryByText(/not part of the chain/)).not.toBeInTheDocument();
  });

  it('an empty chain is not reported as intact', async () => {
    mockVerify.mockResolvedValue({
      status: 'empty',
      verified_count: 0,
      unverifiable_legacy_count: 0,
      chain_head_hash: null,
      anchor_mode: 'none',
      first_break: null,
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('No hashed events yet')).toBeInTheDocument();
    expect(screen.getByText('Nothing to verify')).toBeInTheDocument();
    expect(screen.queryByText('Intact')).not.toBeInTheDocument();
  });

  it('a failed verification is never rendered as an intact chain', async () => {
    mockVerify.mockRejectedValue(new Error('Request failed with status code 500'));
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('Could not verify the audit chain')).toBeInTheDocument();
    expect(screen.getByText(/says nothing about whether the chain is intact/)).toBeInTheDocument();
    expect(screen.getByText('Not verified — the check failed')).toBeInTheDocument();
    expect(screen.queryByText('Intact')).not.toBeInTheDocument();
    expect(screen.queryByText('Events in chain')).not.toBeInTheDocument();
  });

  it('an object-lock anchor is reported as anchored, with the read-back verdict', async () => {
    mockVerify.mockResolvedValue({
      ...CHAIN_OK,
      anchor_mode: 'object_lock',
      anchors: {
        status: 'mismatch',
        checked_count: 3,
        present_count: 1,
        purged_count: 1,
        missing_count: 1,
        malformed_count: 0,
        findings: [
          {
            key: 'audit-anchors/20261020T000000000000Z-abc.json',
            label: 'audit_chain_daily',
            head_hash: 'abc',
            as_of: '2026-10-20T00:00:00Z',
            match: 'missing',
          },
        ],
        truncated: false,
        error: null,
      },
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(
      await screen.findByText('Anchored off-box (immutable object store)'),
    ).toBeInTheDocument();
    expect(screen.queryByText('Not configured')).not.toBeInTheDocument();
    expect(screen.getByText('A published head is missing from the chain')).toBeInTheDocument();
    expect(screen.getByText(/1 present, 1 explained by retention, 1 missing/)).toBeInTheDocument();
    expect(
      screen.getByText(/missing: audit-anchors\/20261020T000000000000Z-abc.json/),
    ).toBeInTheDocument();
    expect(screen.getByText(/restored to before that anchor was published/)).toBeInTheDocument();
  });

  it('a mismatch made only of foreign objects is not described as a restore', async () => {
    mockVerify.mockResolvedValue({
      ...CHAIN_OK,
      anchor_mode: 'object_lock',
      anchors: {
        status: 'mismatch',
        checked_count: 2,
        present_count: 1,
        purged_count: 0,
        missing_count: 0,
        malformed_count: 1,
        findings: [
          {
            key: 'audit-anchors/x.json',
            label: null,
            head_hash: null,
            as_of: null,
            match: 'malformed',
          },
          {
            key: 'audit-anchors/x.json',
            label: null,
            head_hash: null,
            as_of: null,
            match: 'malformed',
          },
        ],
        truncated: false,
        error: null,
      },
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(
      await screen.findByText('An object under the anchor prefix is not an anchor'),
    ).toBeInTheDocument();
    expect(
      screen.queryByText('A published head is missing from the chain'),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/restored to before that anchor/)).not.toBeInTheDocument();
    // Two versions of one key are both listed, not collapsed by a duplicate React key.
    expect(screen.getAllByText('malformed: audit-anchors/x.json')).toHaveLength(2);
  });

  it('a scrub with no receipt is named as such, not as a restore or a foreign object', async () => {
    mockVerify.mockResolvedValue({
      ...CHAIN_OK,
      scrubbed_count: 1,
      anchor_mode: 'object_lock',
      anchors: {
        status: 'mismatch',
        checked_count: 1,
        present_count: 1,
        purged_count: 0,
        missing_count: 0,
        malformed_count: 0,
        findings: [],
        truncated: false,
        error: null,
        scrub_receipt_count: 0,
        unanchored_scrub_count: 1,
        unanchored_scrub_event_ids: ['scrub-1'],
        orphan_receipt_count: 0,
      },
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('A scrub has no receipt in the store')).toBeInTheDocument();
    expect(screen.getByText('unanchored scrub: scrub-1')).toBeInTheDocument();
    expect(screen.getByText(/1 event\(s\) whose config was scrubbed/)).toBeInTheDocument();
    expect(
      screen.queryByText('An object under the anchor prefix is not an anchor'),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/restored to before that anchor/)).not.toBeInTheDocument();
  });

  it('an unreachable anchor store is reported as unchecked, never as empty', async () => {
    mockVerify.mockResolvedValue({
      ...CHAIN_OK,
      anchor_mode: 'object_lock',
      anchors: {
        status: 'unavailable',
        checked_count: 0,
        present_count: 0,
        purged_count: 0,
        missing_count: 0,
        malformed_count: 0,
        findings: [],
        truncated: false,
        error: 'EndpointConnectionError: Could not connect',
      },
    });
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));

    expect(await screen.findByText('Anchor store unreachable — not checked')).toBeInTheDocument();
    expect(screen.getByText(/EndpointConnectionError: Could not connect/)).toBeInTheDocument();
    expect(screen.queryByText('Nothing published yet')).not.toBeInTheDocument();
  });

  it('re-verifying replaces the previous result', async () => {
    renderSubPage(<AuditChainCard />);
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));
    expect(await screen.findByText('Intact')).toBeInTheDocument();

    mockVerify.mockRejectedValueOnce(new Error('boom'));
    fireEvent.click(screen.getByRole('button', { name: /Verify now/ }));
    await waitFor(() => expect(screen.queryByText('Intact')).not.toBeInTheDocument());
    expect(mockVerify).toHaveBeenCalledTimes(2);
  });
});
