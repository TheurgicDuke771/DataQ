import { screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { MembershipView, WorkspaceMember } from '../../../src/api/admin';
import {
  addWorkspaceMember,
  confirmWorkspaceMember,
  listWorkspaceMembers,
  removeWorkspaceMember,
} from '../../../src/api/admin';
import { MembershipPanel } from '../../../src/pages/admin/MembershipPanel';
import { renderSubPage } from './adminFixtures';
import { setupUser } from '../../support/user';

vi.mock('../../../src/api/admin', () => ({
  listWorkspaceMembers: vi.fn(),
  addWorkspaceMember: vi.fn(),
  removeWorkspaceMember: vi.fn(),
  confirmWorkspaceMember: vi.fn(),
  WORKSPACE_ROLES: ['admin', 'member', 'viewer'],
}));

const mockList = vi.mocked(listWorkspaceMembers);
const mockAdd = vi.mocked(addWorkspaceMember);
const mockRemove = vi.mocked(removeWorkspaceMember);
const mockConfirm = vi.mocked(confirmWorkspaceMember);

function member(overrides: Partial<WorkspaceMember> = {}): WorkspaceMember {
  return {
    id: 'm1',
    email: 'ada@x.io',
    initial_role: 'member',
    source: 'admin',
    invited_by_email: 'admin@dataq.io',
    created_at: '2026-09-01T00:00:00Z',
    user_id: 'u1',
    stored_role: 'member',
    status: 'active',
    env_listed: false,
    removable: true,
    ...overrides,
  };
}

function view(overrides: Partial<MembershipView> = {}): MembershipView {
  return {
    enforcement_active: true,
    enforced: true,
    enforced_reason: null,
    unmanaged_user_count: 0,
    env_allowed_domains: [],
    members: [member()],
    ...overrides,
  };
}

beforeEach(() => mockList.mockResolvedValue(view()));
afterEach(() => vi.clearAllMocks());

describe('MembershipPanel', () => {
  it('lists members with their source and status', async () => {
    mockList.mockResolvedValue(
      view({ members: [member(), member({ id: 'm2', email: 'pending@x.io', status: 'pending' })] }),
    );
    renderSubPage(<MembershipPanel />);

    expect(await screen.findByText('ada@x.io')).toBeInTheDocument();
    expect(screen.getByText('active')).toBeInTheDocument();
    expect(screen.getByText('pending first sign-in')).toBeInTheDocument();
    // The actions column has a name for screen readers, though it shows none.
    expect(screen.getByRole('columnheader', { name: 'Actions' })).toBeInTheDocument();
  });

  it('says enforcement is off rather than letting an empty list read as "nobody"', async () => {
    mockList.mockResolvedValue(
      view({ enforcement_active: false, unmanaged_user_count: 4, members: [] }),
    );
    renderSubPage(<MembershipPanel />);

    expect(await screen.findByText('Membership is not enforced yet')).toBeInTheDocument();
    expect(screen.getByText(/4 existing users/)).toBeInTheDocument();
  });

  it('banners imported rows for review with per-row verbs', async () => {
    mockList.mockResolvedValue(view({ members: [member({ source: 'auto_import' })] }));
    renderSubPage(<MembershipPanel />);

    expect(await screen.findByText('Review 1 imported member')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Confirm\b/ })).toBeInTheDocument();
  });

  it('confirms an imported member and reloads', async () => {
    mockList.mockResolvedValue(view({ members: [member({ source: 'auto_import' })] }));
    mockConfirm.mockResolvedValue(member());
    renderSubPage(<MembershipPanel />);

    await setupUser().click(await screen.findByRole('button', { name: /^Confirm\b/ }));
    await waitFor(() => expect(mockConfirm).toHaveBeenCalledWith('m1'));
    // Reloaded, rather than patching the row in place from the response.
    await waitFor(() => expect(mockList.mock.calls.length).toBeGreaterThan(1));
  });

  it('removes a member after the confirmation step', async () => {
    mockRemove.mockResolvedValue(undefined);
    renderSubPage(<MembershipPanel />);

    // The row's action names the member it removes (#1673).
    await setupUser().click(await screen.findByRole('button', { name: 'Remove ada@x.io' }));
    await setupUser().click(await screen.findByRole('button', { name: 'Remove member' }));
    await waitFor(() => expect(mockRemove).toHaveBeenCalledWith('m1'));
  });

  it('shows a failed mutation instead of silently doing nothing', async () => {
    mockConfirm.mockRejectedValue(new Error('nope'));
    mockList.mockResolvedValue(view({ members: [member({ source: 'auto_import' })] }));
    renderSubPage(<MembershipPanel />);

    await setupUser().click(await screen.findByRole('button', { name: /^Confirm\b/ }));
    expect(await screen.findByText(/nope/)).toBeInTheDocument();
  });

  it('surfaces a load error rather than an empty table', async () => {
    mockList.mockRejectedValueOnce(new Error('boom'));
    renderSubPage(<MembershipPanel />);
    expect(await screen.findByText('Failed to load workspace members')).toBeInTheDocument();
  });

  it('warns that the first add turns enforcement on, with the real count', async () => {
    mockList.mockResolvedValue(
      view({ enforcement_active: false, unmanaged_user_count: 3, members: [] }),
    );
    renderSubPage(<MembershipPanel />);

    await setupUser().click(await screen.findByRole('button', { name: 'Add member' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('This turns membership enforcement on')).toBeInTheDocument();
    expect(dialog.getByText(/imports your 3 existing users/)).toBeInTheDocument();
  });

  it('adds a member with the chosen initial role', async () => {
    mockAdd.mockResolvedValue({
      member: member({ id: 'm2', email: 'new@x.io' }),
      auto_imported_count: 0,
      enforcement_active: true,
      enforced: true,
      enforced_reason: null,
    });
    renderSubPage(<MembershipPanel />);

    await setupUser().click(await screen.findByRole('button', { name: 'Add member' }));
    await setupUser().type(screen.getByPlaceholderText('person@example.com'), 'new@x.io');
    await setupUser().click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => expect(mockAdd).toHaveBeenCalledWith('new@x.io', 'member'));
  });
  it('shows an env-listed address as a row that cannot be removed here', async () => {
    // Omitting it reads as "not admitted"; offering Remove would report a
    // revocation the env var immediately undoes.
    mockList.mockResolvedValue(
      view({
        members: [
          member(),
          member({
            id: 'm-env',
            email: 'ops@acme.io',
            source: 'env',
            env_listed: true,
            removable: false,
          }),
        ],
      }),
    );
    renderSubPage(<MembershipPanel />);

    expect(await screen.findByText('ops@acme.io')).toBeInTheDocument();
    expect(screen.getByText('listed in the environment')).toBeInTheDocument();
    // getAllByRole walks the a11y tree with getComputedStyle per ancestor —
    // ~1.5s here in jsdom, 15s+ on a loaded CI runner. Text lookup is O(1).
    const disabled = screen
      .getAllByText('Remove')
      .map((el) => el.closest('button'))
      .filter((b) => b?.hasAttribute('disabled'));
    expect(disabled).toHaveLength(1);
  });

  it('says a domain allowlist admits people no row can represent', async () => {
    mockList.mockResolvedValue(view({ env_allowed_domains: ['acme.io'] }));
    renderSubPage(<MembershipPanel />);
    expect(await screen.findByText(/admitted by domain/i)).toBeInTheDocument();
  });

  it('says so when a non-empty list is not actually enforced', async () => {
    mockList.mockResolvedValue(
      view({ enforced: false, enforced_reason: 'developer bypass is active on this deployment' }),
    );
    renderSubPage(<MembershipPanel />);
    expect(await screen.findByText(/not enforced on this stack/i)).toBeInTheDocument();
  });
});
