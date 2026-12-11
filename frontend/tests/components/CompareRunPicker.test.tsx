import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { listRuns, type Run } from '../../src/api/runs';
import { CompareRunPicker } from '../../src/components/runs/CompareRunPicker';
import { selectOption } from '../support/antd';
import { setupUser } from '../support/user';

vi.mock('../../src/api/runs', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/runs')>();
  return { ...actual, listRuns: vi.fn() };
});

const mockListRuns = vi.mocked(listRuns);

const makeRun = (n: number, over: Partial<Run> = {}): Run => ({
  id: `r${n}`,
  suite_id: 's1',
  status: 'succeeded',
  triggered_by: 'manual:u1',
  triggered_by_label: 'Manual · Ada',
  started_at: `2026-05-${String(n).padStart(2, '0')}T10:00:00Z`,
  finished_at: null,
  created_at: `2026-05-${String(n).padStart(2, '0')}T10:00:00Z`,
  checks_total: 4,
  checks_passed: 4,
  worst_severity: null,
  failure_reason: null,
  ...over,
});

function renderPicker(props: Partial<Parameters<typeof CompareRunPicker>[0]> = {}) {
  return render(
    <CompareRunPicker
      open
      suiteId="s1"
      currentRunId="current"
      onPick={vi.fn()}
      onClose={vi.fn()}
      {...props}
    />,
  );
}

afterEach(() => vi.clearAllMocks());

describe('CompareRunPicker', () => {
  it('asks for the suite, leaves the current run out server-side, and lists the page', async () => {
    mockListRuns.mockResolvedValue({ items: [makeRun(3), makeRun(2)], total: 2 });
    renderPicker();

    expect(await screen.findAllByText('Manual · Ada')).toHaveLength(2);
    expect(mockListRuns).toHaveBeenCalledWith({
      suite_id: 's1',
      exclude_run_id: 'current',
      status: undefined,
      trigger: undefined,
      created_from: undefined,
      created_until: undefined,
      limit: 10,
      offset: 0,
    });
    expect(screen.getAllByRole('button', { name: /^Compare with the run started/ })).toHaveLength(
      2,
    );
  });

  it('hands the chosen run to onPick', async () => {
    const user = setupUser();
    const onPick = vi.fn();
    const run = makeRun(3);
    mockListRuns.mockResolvedValue({ items: [run], total: 1 });
    renderPicker({ onPick });

    await user.click(await screen.findByRole('button', { name: /^Compare with the run started/ }));
    expect(onPick).toHaveBeenCalledWith(run);
  });

  it('pages through the suite with the offset, from the server total', async () => {
    const user = setupUser();
    mockListRuns.mockImplementation(async (params) => ({
      items: [makeRun(params?.offset === 10 ? 20 : 19)],
      total: 23,
    }));
    renderPicker();

    await screen.findByText('23 runs');
    await user.click(screen.getByRole('button', { name: 'Page 2' }));
    await waitFor(() =>
      expect(mockListRuns).toHaveBeenLastCalledWith(
        expect.objectContaining({ offset: 10, limit: 10 }),
      ),
    );
    await user.click(screen.getByRole('button', { name: 'Page 3' }));
    await waitFor(() =>
      expect(mockListRuns).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 20 })),
    );
  });

  it('filters by status and trigger and returns to the first page', async () => {
    const user = setupUser();
    mockListRuns.mockResolvedValue({ items: [makeRun(3)], total: 23 });
    renderPicker();
    await screen.findByText('23 runs');
    await user.click(screen.getByRole('button', { name: 'Page 2' }));
    await waitFor(() =>
      expect(mockListRuns).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 10 })),
    );

    await selectOption(user, 'failed', { index: 0 });
    await waitFor(() =>
      expect(mockListRuns).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: 'failed', offset: 0 }),
      ),
    );
    await selectOption(user, 'Schedule', { index: 1, by: 'text' });
    await waitFor(() =>
      expect(mockListRuns).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: 'failed', trigger: 'schedule', offset: 0 }),
      ),
    );
  });

  it('turns the date fields into a half-open created window covering both days', async () => {
    mockListRuns.mockResolvedValue({ items: [], total: 0 });
    renderPicker();
    await screen.findByText('No other runs of this suite.');

    fireEvent.change(screen.getByLabelText('Created on or after'), {
      target: { value: '2026-05-02' },
    });
    fireEvent.change(screen.getByLabelText('Created on or before'), {
      target: { value: '2026-05-04' },
    });
    await waitFor(() => {
      const last = mockListRuns.mock.calls.at(-1)?.[0];
      expect(last?.created_from).toBe(new Date(2026, 4, 2).toISOString());
      // The end day is included, so the bound is the start of the day after it.
      expect(last?.created_until).toBe(new Date(2026, 4, 5).toISOString());
    });
  });

  it('says so when a filter matches nothing, and clearing it asks again unfiltered', async () => {
    const user = setupUser();
    mockListRuns.mockResolvedValue({ items: [], total: 0 });
    renderPicker();
    expect(await screen.findByText('No other runs of this suite.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeDisabled();

    await selectOption(user, 'failed', { index: 0 });
    expect(await screen.findByText('No runs match these filters.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    await waitFor(() => {
      const last = mockListRuns.mock.calls.at(-1)?.[0];
      expect(last?.status).toBeUndefined();
      expect(last?.offset).toBe(0);
    });
    expect(await screen.findByText('No other runs of this suite.')).toBeInTheDocument();
  });

  it('shows a failed read instead of an empty table', async () => {
    mockListRuns.mockRejectedValue(new Error('boom'));
    renderPicker();
    expect(await screen.findByText(/Could not load runs: boom/)).toBeInTheDocument();
  });

  it('does not read anything while closed', () => {
    renderPicker({ open: false });
    expect(mockListRuns).not.toHaveBeenCalled();
  });
});
