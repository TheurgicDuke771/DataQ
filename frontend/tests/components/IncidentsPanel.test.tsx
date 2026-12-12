import { App as AntApp } from 'antd';
import { render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  type Incident,
  type IncidentDetail,
  acknowledgeIncident,
  assignIncident,
  getIncident,
  listAssignableUsers,
  listIncidents,
  resolveIncident,
} from '../../src/api/incidents';
import { IncidentsPanel } from '../../src/components/assets/IncidentsPanel';
import { WithMe } from '../support/me';
import { setupUser } from '../support/user';

vi.mock('../../src/api/incidents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../src/api/incidents')>()),
  listIncidents: vi.fn(),
  acknowledgeIncident: vi.fn(),
  resolveIncident: vi.fn(),
  assignIncident: vi.fn(),
  listAssignableUsers: vi.fn(),
  getIncident: vi.fn(),
  getIncidentNarrative: vi.fn().mockResolvedValue({
    narrative: null,
    invocation_id: null,
    generated_at: null,
    withheld_reason: null,
  }),
}));
const mockList = vi.mocked(listIncidents);
const mockAck = vi.mocked(acknowledgeIncident);
const mockResolve = vi.mocked(resolveIncident);
const mockGetIncident = vi.mocked(getIncident);
const mockAssign = vi.mocked(assignIncident);
const mockAssignable = vi.mocked(listAssignableUsers);

function incident(over: Partial<Incident> = {}): Incident {
  return {
    id: 'inc-1',
    asset_id: 'a1',
    check_id: 'c1',
    suite_id: 's1',
    status: 'open',
    resolved_by: null,
    occurrence_count: 3,
    created_at: '2026-07-01T08:00:00Z',
    last_seen_at: '2026-07-01T09:00:00Z',
    acknowledged_at: null,
    resolved_at: null,
    check_name: 'orders not null',
    asset_namespace: 'snowflake://acct',
    asset_name: 'ORDERS',
    latest_status: 'fail',
    ...over,
  };
}

function detail(over: Partial<IncidentDetail> = {}): IncidentDetail {
  return {
    ...incident(over),
    acknowledged_by: null,
    resolved_by_user_id: null,
    prior_incident_id: null,
    acknowledge_note: null,
    resolution_note: null,
    evidence: null,
    ...over,
  };
}

afterEach(() => vi.clearAllMocks());

function renderPanel(permissionBySuite: Record<string, string>, restrictedSuiteCount = 0) {
  return render(
    <AntApp>
      <IncidentsPanel
        assetId="a1"
        permissionBySuite={permissionBySuite}
        restrictedSuiteCount={restrictedSuiteCount}
      />
    </AntApp>,
  );
}

describe('IncidentsPanel', () => {
  it('renders active incidents with state, severity and occurrence count', async () => {
    mockList.mockResolvedValue([incident()]);
    renderPanel({ s1: 'owner' });
    expect(await screen.findByText('orders not null')).toBeInTheDocument();
    expect(screen.getByText('open')).toBeInTheDocument();
    expect(screen.getByText('fail')).toBeInTheDocument();
    expect(screen.getByText('3')).toBeInTheDocument();
  });

  it('filters out resolved incidents (only shows open/acknowledged)', async () => {
    mockList.mockResolvedValue([
      incident({ id: 'open-1', check_name: 'live check' }),
      incident({ id: 'res-1', status: 'resolved', check_name: 'closed check' }),
    ]);
    renderPanel({ s1: 'owner' });
    expect(await screen.findByText('live check')).toBeInTheDocument();
    expect(screen.queryByText('closed check')).not.toBeInTheDocument();
  });

  it('shows the empty state when there are no open incidents', async () => {
    mockList.mockResolvedValue([]);
    renderPanel({ s1: 'owner' });
    expect(await screen.findByText('No open incidents.')).toBeInTheDocument();
  });

  it('gates ack/resolve behind edit — a view-share sees "View only"', async () => {
    mockList.mockResolvedValue([incident()]);
    renderPanel({ s1: 'view' });
    expect(await screen.findByText('View only')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Acknowledge\b/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Resolve\b/ })).not.toBeInTheDocument();
  });

  it('lets an editor acknowledge an open incident and reloads', async () => {
    mockList.mockResolvedValue([incident()]);
    mockAck.mockResolvedValue(detail({ status: 'acknowledged' }));
    renderPanel({ s1: 'edit' });
    // Each row's actions say which incident they act on (#1673).
    await setupUser().click(
      await screen.findByRole('button', { name: /^Acknowledge orders not null, opened / }),
    );
    expect(
      screen.getByRole('button', { name: /^Resolve orders not null, opened / }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: /^View evidence: orders not null, opened / }),
    ).toBeInTheDocument();
    await waitFor(() => expect(mockAck).toHaveBeenCalledWith('inc-1'));
    // Reloads the list after the mutation.
    expect(mockList.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it('hides Acknowledge on an already-acknowledged incident but keeps Resolve', async () => {
    mockList.mockResolvedValue([incident({ status: 'acknowledged' })]);
    renderPanel({ s1: 'owner' });
    await screen.findByText('acknowledged');
    expect(screen.queryByRole('button', { name: /^Acknowledge\b/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Resolve\b/ })).toBeInTheDocument();
  });

  it('resolves an incident through the confirm popover', async () => {
    mockList.mockResolvedValue([incident()]);
    mockResolve.mockResolvedValue(detail({ status: 'resolved' }));
    renderPanel({ s1: 'owner' });
    await setupUser().click(await screen.findByRole('button', { name: /^Resolve\b/ }));
    // Popconfirm — WAIT for the confirming "Resolve" to render before clicking: findAll resolves on
    // the first match (the trigger), and clicking the trigger again toggles the popover closed.
    await waitFor(() =>
      expect(screen.getAllByRole('button', { name: /^Resolve\b/ }).length).toBeGreaterThan(1),
    );
    const confirms = screen.getAllByRole('button', { name: /^Resolve\b/ });
    await setupUser().click(confirms[confirms.length - 1]);
    await waitFor(() => expect(mockResolve).toHaveBeenCalledWith('inc-1', undefined, null));
  }, 15000);

  it('surfaces a failed acknowledge, resets busy, and does not reload', async () => {
    mockList.mockResolvedValue([incident()]);
    mockAck.mockRejectedValue(new Error('forbidden'));
    renderPanel({ s1: 'edit' });
    await setupUser().click(await screen.findByRole('button', { name: /^Acknowledge\b/ }));
    await waitFor(() => expect(mockAck).toHaveBeenCalled());
    // The error surfaces to the user…
    expect(await screen.findByText(/Action failed: forbidden/)).toBeInTheDocument();
    // …the list is NOT reloaded (initial fetch only)…
    expect(mockList).toHaveBeenCalledTimes(1);
    // …and the action button is usable again (busy state reset in finally).
    const ackButton = await screen.findByRole('button', { name: /Acknowledge/ });
    expect(ackButton).toBeEnabled();
    expect(ackButton).not.toHaveClass('ant-btn-loading');
  }, 15000);

  it('sends the chosen resolution, and none when the choice is left alone', async () => {
    mockList.mockResolvedValue([incident()]);
    mockResolve.mockResolvedValue(detail({ status: 'resolved' }));
    renderPanel({ s1: 'owner' });
    const user = setupUser();

    await user.click(await screen.findByRole('button', { name: /^Resolve\b/ }));
    await user.click(await screen.findByRole('combobox', { name: 'What was it? (optional)' }));
    await user.click(await screen.findByText('False positive — nothing was wrong'));
    const confirms = screen.getAllByRole('button', { name: /^Resolve\b/ });
    await user.click(confirms[confirms.length - 1]);

    await waitFor(() =>
      expect(mockResolve).toHaveBeenCalledWith('inc-1', undefined, 'false_positive'),
    );
  });

  it('surfaces a failed resolve without reloading', async () => {
    mockList.mockResolvedValue([incident()]);
    mockResolve.mockRejectedValue(new Error('nope'));
    renderPanel({ s1: 'owner' });
    await setupUser().click(await screen.findByRole('button', { name: /^Resolve\b/ }));
    await waitFor(() =>
      expect(screen.getAllByRole('button', { name: /^Resolve\b/ }).length).toBeGreaterThan(1),
    );
    const confirms = screen.getAllByRole('button', { name: /^Resolve\b/ });
    await setupUser().click(confirms[confirms.length - 1]);
    expect(await screen.findByText(/Action failed: nope/)).toBeInTheDocument();
    expect(mockList).toHaveBeenCalledTimes(1);
  }, 15000);

  it('qualifies the list when hidden suites compose the asset (ADR 0037)', async () => {
    mockList.mockResolvedValue([]);
    renderPanel({}, 2);
    expect(
      await screen.findByText('Incidents from 2 suites outside your access are not shown here.'),
    ).toBeInTheDocument();
  });

  it('shows no qualifier when every composing suite is visible', async () => {
    mockList.mockResolvedValue([]);
    renderPanel({ s1: 'owner' });
    expect(await screen.findByText('No open incidents.')).toBeInTheDocument();
    expect(screen.queryByText(/outside your access/)).not.toBeInTheDocument();
  });

  it('surfaces a load error', async () => {
    mockList.mockRejectedValue(new Error('boom'));
    renderPanel({ s1: 'owner' });
    expect(await screen.findByText('Failed to load incidents')).toBeInTheDocument();
  });

  // ── evidence drawer (#1634) ─────────────────────────────────────────

  it('opens the evidence drawer for an incident, available to a view-only share too', async () => {
    mockList.mockResolvedValue([incident()]);
    mockGetIncident.mockResolvedValue(
      detail({
        evidence: {
          generated_at: '2026-08-20T10:00:00Z',
          check: {
            id: 'c1',
            name: 'orders not null',
            expectation_type: 'expect_column_values_to_not_be_null',
            kind: 'expectation',
          },
          asset: null,
          failing_result: null,
          metric_trend: null,
          sibling_checks: null,
          upstream_pipeline_run: null,
          downstream_blast_radius: null,
          profile_diff: null,
        },
      }),
    );
    // View-only share (no edit) — reading evidence must not need the acting permission.
    renderPanel({ s1: 'view' });

    await setupUser().click(await screen.findByRole('button', { name: /^View\b/ }));
    expect(await screen.findByText('Incident evidence')).toBeInTheDocument();
    expect(mockGetIncident).toHaveBeenCalledWith('inc-1');
    // The Check & asset section resolves — proves the drawer is wired to the real id.
    await screen.findByText('expect_column_values_to_not_be_null');
  });
});

describe('IncidentsPanel deep link', () => {
  it('opens the evidence for a changed ?incident= while mounted, and reports the close', async () => {
    mockList.mockResolvedValue([incident({ id: 'inc-1' }), incident({ id: 'inc-2' })]);
    mockGetIncident.mockImplementation(async (id) => detail({ id }));
    const onEvidenceClosed = vi.fn();
    const user = setupUser();
    const props = { assetId: 'a1', permissionBySuite: { s1: 'owner' }, onEvidenceClosed };
    const view = render(
      <AntApp>
        <IncidentsPanel {...props} initialIncidentId="inc-1" />
      </AntApp>,
    );
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(mockGetIncident).toHaveBeenLastCalledWith('inc-1');
    // A second feed entry for the same asset: the prop changes, the mount does not.
    view.rerender(
      <AntApp>
        <IncidentsPanel {...props} initialIncidentId="inc-2" />
      </AntApp>,
    );
    await waitFor(() => expect(mockGetIncident).toHaveBeenLastCalledWith('inc-2'));
    await user.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(onEvidenceClosed).toHaveBeenCalledTimes(1));
  });
});

describe('IncidentsPanel assignees (ADR 0056)', () => {
  const ada = { id: 'u-ada', email: 'ada@acme.io', display_name: 'Ada' };
  const bo = { id: 'u-bo', email: 'bo@acme.io', display_name: null };
  const me = { id: 'me-1', email: 'admin@dataq.local', display_name: 'Test User' };

  function renderWithMe(permissionBySuite: Record<string, string>) {
    return render(
      <AntApp>
        <WithMe>
          <IncidentsPanel assetId="a1" permissionBySuite={permissionBySuite} />
        </WithMe>
      </AntApp>,
    );
  }

  it('names the assignee, and an assignee who lost edit as unowned', async () => {
    mockList.mockResolvedValue([
      incident({ id: 'i1', check_name: 'owned', assignee: ada, assignee_has_access: true }),
      incident({ id: 'i2', check_name: 'stale', assignee: bo, assignee_has_access: false }),
      incident({ id: 'i3', check_name: 'free', assignee: null, assignee_has_access: null }),
    ]);
    renderWithMe({ s1: 'view' });
    expect(await screen.findByText('Ada')).toBeInTheDocument();
    expect(screen.getByText('Unowned: bo@acme.io no longer has edit')).toBeInTheDocument();
    expect(screen.getByText('Unassigned')).toBeInTheDocument();
  });

  it('filters to mine and to unowned, counting a lost-access assignment as unowned', async () => {
    mockList.mockResolvedValue([
      incident({ id: 'i1', check_name: 'mine', assignee: me, assignee_has_access: true }),
      incident({ id: 'i2', check_name: 'stale', assignee: bo, assignee_has_access: false }),
      incident({ id: 'i3', check_name: 'free', assignee: null, assignee_has_access: null }),
      incident({ id: 'i4', check_name: 'theirs', assignee: ada, assignee_has_access: true }),
    ]);
    renderWithMe({ s1: 'view' });
    const user = setupUser();
    await screen.findByText('mine');

    await user.click(screen.getByText('Assigned to me'));
    expect(screen.getByText('mine')).toBeInTheDocument();
    expect(screen.queryByText('theirs')).not.toBeInTheDocument();
    expect(screen.queryByText('free')).not.toBeInTheDocument();

    await user.click(screen.getByText('Unowned'));
    expect(screen.getByText('stale')).toBeInTheDocument();
    expect(screen.getByText('free')).toBeInTheDocument();
    expect(screen.queryByText('mine')).not.toBeInTheDocument();
    expect(screen.queryByText('theirs')).not.toBeInTheDocument();
  });

  it('says so when the filter leaves nothing', async () => {
    mockList.mockResolvedValue([incident({ assignee: ada, assignee_has_access: true })]);
    renderWithMe({ s1: 'view' });
    await screen.findByText('Ada');
    await setupUser().click(screen.getByText('Unowned'));
    expect(screen.getByText('Every open incident has an owner.')).toBeInTheDocument();
  });

  it('lets an editor pick an assignee from the users with edit, and reloads', async () => {
    mockList.mockResolvedValue([incident()]);
    mockAssignable.mockResolvedValue([ada, bo]);
    mockAssign.mockResolvedValue(detail({ assignee: ada, assignee_has_access: true }));
    renderWithMe({ s1: 'edit' });
    const user = setupUser();

    await user.click(
      await screen.findByRole('combobox', { name: /^Assign orders not null, opened / }),
    );
    expect(mockAssignable).toHaveBeenCalledWith('inc-1');
    await user.click(await screen.findByText('Ada (ada@acme.io)'));

    await waitFor(() => expect(mockAssign).toHaveBeenCalledWith('inc-1', 'u-ada'));
    expect(mockList.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText('Unassign')).not.toBeInTheDocument();
  });

  it('offers to unassign an assigned incident, and not to reassign the same person', async () => {
    mockList.mockResolvedValue([incident({ assignee: ada, assignee_has_access: true })]);
    mockAssignable.mockResolvedValue([ada, bo]);
    mockAssign.mockResolvedValue(detail());
    renderWithMe({ s1: 'owner' });
    const user = setupUser();

    await user.click(await screen.findByRole('combobox', { name: /^Assign / }));
    await screen.findByText('bo@acme.io');
    expect(screen.queryByText('Ada (ada@acme.io)')).not.toBeInTheDocument();
    await user.click(screen.getByText('Unassign'));

    await waitFor(() => expect(mockAssign).toHaveBeenCalledWith('inc-1', null));
  });

  it('gives a view-only reader no picker', async () => {
    mockList.mockResolvedValue([incident()]);
    renderWithMe({ s1: 'view' });
    await screen.findByText('View only');
    expect(screen.queryByRole('combobox', { name: /^Assign / })).not.toBeInTheDocument();
  });

  it('surfaces a refused assignment without reloading', async () => {
    mockList.mockResolvedValue([incident()]);
    mockAssignable.mockResolvedValue([ada]);
    mockAssign.mockRejectedValue(new Error('the assignee needs edit'));
    renderWithMe({ s1: 'edit' });
    const user = setupUser();
    await user.click(await screen.findByRole('combobox', { name: /^Assign / }));
    await user.click(await screen.findByText('Ada (ada@acme.io)'));
    expect(await screen.findByText(/Action failed: the assignee needs edit/)).toBeInTheDocument();
    expect(mockList).toHaveBeenCalledTimes(1);
  });
});
