import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import type { Run, TestResultsImport } from '../../src/api/runs';
import { ImportedTestsCell } from '../../src/components/runs/ImportedTestsCell';

function renderCell(state: TestResultsImport | null, runIds: string[] = [], runs: Run[] = []) {
  return render(
    <MemoryRouter>
      <ImportedTestsCell
        state={state}
        runIds={runIds}
        runsById={new Map(runs.map((r) => [r.id, r]))}
      />
    </MemoryRouter>,
  );
}

describe('ImportedTestsCell', () => {
  it('shows a dash when the build has no import', () => {
    renderCell(null);
    expect(screen.getByText('—')).toBeInTheDocument();
  });

  it('says in text, not only on hover, what an import recorded and missed', () => {
    renderCell({ status: 'imported', imported: 12, failed: 0, unmapped: { ephemeral: 2 } });
    expect(screen.getByText('Imported')).toBeInTheDocument();
    expect(screen.getByText('12 recorded · 2 on no asset')).toBeInTheDocument();
  });

  it.each([
    [{ status: 'pending', reason: 'missing' }, 'Retrying', 'artefacts not published yet'],
    [{ status: 'queued' }, 'Queued', null],
    [
      { status: 'unavailable', reason: 'timed_out', last_reason: 'stale' },
      'Not imported',
      'gave up after 24 hours · artefacts belong to another build',
    ],
    [
      { status: 'partial', reason: 'timed_out', last_reason: 'partial', imported: 3, failed: 1 },
      'Partly imported',
      '3 recorded · 1 not recorded · gave up after 24 hours · some tests could not be recorded',
    ],
    [
      { status: 'pending', reason: 'missing', detail: 'read_failed' },
      'Retrying',
      'artefacts not published yet · artefacts could not be read',
    ],
  ] as [TestResultsImport, string, string | null][])(
    'names the %o outcome',
    (state, label, detail) => {
      renderCell(state);
      expect(screen.getByText(label)).toBeInTheDocument();
      if (detail) expect(screen.getByText(detail)).toBeInTheDocument();
    },
  );

  it('shows an unknown status as itself, never as a known one', () => {
    renderCell({ status: 'something_new' });
    expect(screen.getByText('something_new')).toBeInTheDocument();
  });

  it('links the import runs it has loaded and counts the rest', () => {
    const run = { id: 'r1', status: 'succeeded' } as Run;
    renderCell({ status: 'imported', imported: 4 }, ['r1', 'r2', 'r3'], [run]);
    expect(screen.getByRole('link')).toHaveAttribute('href', '/results/r1');
    expect(screen.getByText('+2 more')).toBeInTheDocument();
  });
});
