import { App as AntApp } from 'antd';
import { render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { type Connection, getConnection, listConnections } from '../../src/api/connections';
import { type Check, createCheck, getSuite, type Suite } from '../../src/api/suites';
import { CheckNew } from '../../src/pages/CheckNew';
import { setupUser, type User } from '../support/user';

// listConnections is a real (jsdom-XHR) call unless mocked — jsdom 30 hangs such a
// request against a relative URL with no server instead of rejecting quickly (jsdom 29
// did), so the component's `state` never settles without this mock.
vi.mock('../../src/api/connections', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/connections')>();
  return { ...actual, getConnection: vi.fn(), listConnections: vi.fn() };
});

vi.mock('../../src/api/suites', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/suites')>();
  return { ...actual, createCheck: vi.fn(), getSuite: vi.fn() };
});

const mockCreate = vi.mocked(createCheck);
const mockGetSuite = vi.mocked(getSuite);
const mockGetConnection = vi.mocked(getConnection);
const mockListConnections = vi.mocked(listConnections);
mockListConnections.mockResolvedValue([]);

const suite: Suite = {
  id: 's1',
  name: 'orders-suite',
  description: null,
  connection_id: 'conn1',
  target: { table: 'ORDERS' },
  created_by: 'u1',
};

const snowflakeConnection: Connection = {
  id: 'conn1',
  name: 'sf-dev',
  type: 'snowflake',
  env: 'dev',
  config: {},
  has_secret: true,
  created_by: 'u1',
};

// Render the page at /suites/s1/checks/new with a stub suite-detail route so the
// post-create navigation has somewhere to land.
function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/suites/s1/checks/new']}>
      <AntApp>
        <Routes>
          <Route path="/suites/:suiteId/checks/new" element={<CheckNew />} />
          <Route path="/suites/:suiteId" element={<div>Suite detail</div>} />
        </Routes>
      </AntApp>
    </MemoryRouter>,
  );
}

afterEach(() => vi.clearAllMocks());

describe('CheckNew', () => {
  it('shows the datasource-agnostic categories (schema drift is real now, #592)', () => {
    renderPage();
    expect(screen.getByText('Column values')).toBeInTheDocument();
    expect(screen.getByText('Table shape')).toBeInTheDocument();
    // Schema is a real, datasource-agnostic category (#592) — no reserved card left.
    expect(screen.getByText('Schema')).toBeInTheDocument();
    expect(screen.queryByText('Schema drift')).not.toBeInTheDocument();
    expect(screen.queryByText('coming soon')).not.toBeInTheDocument();
    // Freshness/Volume are real categories, but SQL-datasource-gated — with no
    // connection loaded here they're hidden.
    expect(screen.queryByText('Freshness')).not.toBeInTheDocument();
    expect(screen.queryByText('Volume')).not.toBeInTheDocument();
  });

  it('walks category → expectation → config, creates, and navigates back', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({} as Check);
    renderPage();

    // Step 1 → pick a category.
    await user.click(screen.getByText('Column values'));
    // Step 2 → pick an expectation within it.
    await user.click(await screen.findByText('Column values in set'));
    // Step 3 → fill config (value-set list is split/trimmed) + name.
    await user.type(await screen.findByLabelText('Name'), 'status in set');
    await user.type(screen.getByLabelText('Column'), 'status');
    await user.type(screen.getByLabelText('Allowed values'), 'active, closed , pending');

    await user.click(screen.getByRole('button', { name: 'Create check' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate).toHaveBeenCalledWith('s1', {
      name: 'status in set',
      kind: 'expectation',
      engine: 'gx',
      expectation_type: 'expect_column_values_to_be_in_set',
      config: { column: 'status', value_set: ['active', 'closed', 'pending'] },
      // ADR 0038: the derived default is SENT, not left for the backend — the
      // form shows it as a selected value, so it must be what gets stored.
      dimension: 'validity',
      warn_threshold: null,
      fail_threshold: null,
      critical_threshold: null,
    });
    expect(await screen.findByText('Suite detail')).toBeInTheDocument();
  });

  it('reaches a check form from the keyboard alone: Tab, Enter and Space on the tiles', async () => {
    const user = setupUser();
    renderPage();

    const category = screen.getByRole('button', { name: /^Column values/ });
    for (let i = 0; i < 20 && document.activeElement !== category; i++) await user.tab();
    expect(category).toHaveFocus();
    await user.keyboard('{Enter}');

    // The picked tile is gone: focus moves to the new step's heading, not to <body>.
    const heading = await screen.findByRole('heading', { name: 'Column values' });
    await waitFor(() => expect(heading).toHaveFocus());
    const expectation = await screen.findByRole('button', { name: /^Column values in set/ });
    for (let i = 0; i < 40 && document.activeElement !== expectation; i++) await user.tab();
    expect(expectation).toHaveFocus();
    await user.keyboard(' ');
    expect(await screen.findByLabelText('Allowed values')).toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).not.toBe(document.body));
  });

  it('rejects a delimiter-only value-set instead of saving an empty config', async () => {
    const user = setupUser();
    renderPage();

    await user.click(screen.getByText('Column values'));
    await user.click(await screen.findByText('Column values in set'));
    await user.type(await screen.findByLabelText('Name'), 'bad set');
    await user.type(screen.getByLabelText('Column'), 'status');
    await user.type(screen.getByLabelText('Allowed values'), ' , ');

    await user.click(screen.getByRole('button', { name: 'Create check' }));

    expect(await screen.findByText('Enter at least one value')).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });
});

// Issue #568 — the check editor must reject an inverted threshold set (warn > fail, or fail >
// critical) client-side.
describe('CheckNew — threshold ordering (issue #568)', () => {
  const fillBasicCheck = async (user: User, name: string) => {
    await user.click(screen.getByText('Column values'));
    await user.click(await screen.findByText('Column values in set'));
    await user.type(await screen.findByLabelText('Name'), name);
    await user.type(screen.getByLabelText('Column'), 'status');
    await user.type(screen.getByLabelText('Allowed values'), 'active, closed');
  };

  it('blocks warn > fail with a clear inline error', async () => {
    const user = setupUser();
    renderPage();

    await fillBasicCheck(user, 'inverted warn/fail');
    await user.type(screen.getByLabelText('Warn ≥'), '90');
    await user.type(screen.getByLabelText('Fail ≥'), '50');

    await user.click(screen.getByRole('button', { name: 'Create check' }));

    expect(await screen.findByText('Fail must be ≥ Warn')).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it('blocks fail > critical with a clear inline error', async () => {
    const user = setupUser();
    renderPage();

    await fillBasicCheck(user, 'inverted fail/critical');
    await user.type(screen.getByLabelText('Fail ≥'), '50');
    await user.type(screen.getByLabelText('Critical ≥'), '10');

    await user.click(screen.getByRole('button', { name: 'Create check' }));

    expect(await screen.findByText('Critical must be ≥ Fail')).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it('allows equal, ascending, and partially-set thresholds', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({} as Check);
    renderPage();

    await fillBasicCheck(user, 'valid thresholds');
    await user.type(screen.getByLabelText('Warn ≥'), '10');
    await user.type(screen.getByLabelText('Fail ≥'), '10');
    await user.type(screen.getByLabelText('Critical ≥'), '20');

    await user.click(screen.getByRole('button', { name: 'Create check' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate).toHaveBeenCalledWith(
      's1',
      expect.objectContaining({
        warn_threshold: 10,
        fail_threshold: 10,
        critical_threshold: 20,
      }),
    );
  });
});

// Issue #768 — expect_column_values_to_be_of_type's `type_` field needs a datasource-tailored hint
// (GX compares against different type vocabularies per execution engine): the dialect's fully-
// qualified type on SQL-backed Snowflake, vs the Python value type name on every pandas-backed
// runner (UC, flat files, Iceberg).
describe('CheckNew — type_ hint (issue #768)', () => {
  const pickTypeExpectation = async (user: User) => {
    await user.click(screen.getByText('Column values'));
    await user.click(await screen.findByText('Column values are of type'));
  };

  it('shows the SQL-dialect hint for a Snowflake suite and creates with type_', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue(snowflakeConnection);
    mockCreate.mockResolvedValue({} as Check);
    renderPage();

    await pickTypeExpectation(user);
    expect(await screen.findByText(/dialect/i)).toBeInTheDocument();
    expect(screen.getByText(/DECIMAL\(38, 0\)/)).toBeInTheDocument();

    await user.type(screen.getByLabelText('Name'), 'amount is decimal');
    await user.type(screen.getByLabelText('Column'), 'amount');
    await user.type(screen.getByLabelText('Type'), 'DECIMAL(38, 0)');
    await user.click(screen.getByRole('button', { name: 'Create check' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate).toHaveBeenCalledWith('s1', {
      name: 'amount is decimal',
      kind: 'expectation',
      engine: 'gx',
      expectation_type: 'expect_column_values_to_be_of_type',
      config: { column: 'amount', type_: 'DECIMAL(38, 0)' },
      dimension: 'validity',
      warn_threshold: null,
      fail_threshold: null,
      critical_threshold: null,
    });
  });

  it('hides the types a Fabric SQL connection refuses (#2140)', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue({
      ...snowflakeConnection,
      type: 'mssql',
      refused_expectation_types: ['expect_column_values_to_be_unique'],
    });
    renderPage();

    await user.click(await screen.findByText('Column values'));
    expect(await screen.findByText('Column values not null')).toBeInTheDocument();
    expect(screen.queryByText('Column values unique')).not.toBeInTheDocument();
  });

  it('shows the pandas-dtype hint for a flat-file (S3) suite', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue({ ...snowflakeConnection, type: 's3' });
    renderPage();

    await pickTypeExpectation(user);
    expect(await screen.findByText(/int64/)).toBeInTheDocument();
    // Stable substring of the pandas-path wording (PR-#781 review: UC/CSV string
    // columns are object dtype — object or str both pass).
    expect(screen.getByText(/`object` or `str` both pass/)).toBeInTheDocument();
    // Nullable-integer upcast caveat is present too.
    expect(screen.getByText(/NULLs report `float64`/)).toBeInTheDocument();
  });

  it('shows the generic fallback hint before the connection has loaded', async () => {
    const user = setupUser();
    // getSuite/getConnection never resolve within the test, so the hint renders
    // from the catalog's static default the whole time.
    mockGetSuite.mockReturnValue(new Promise(() => {}));
    renderPage();

    await pickTypeExpectation(user);
    expect(await screen.findByText(/execution engine/i)).toBeInTheDocument();
  });
});

describe('CheckNew — "Generate from a description" shortcut card (#1845 follow-up)', () => {
  it("does not appear in the category grid, and Custom SQL's count stays honest at 1", async () => {
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue(snowflakeConnection);
    renderPage();

    // Not a category of its own — it sets the SAME expectationType as the real Custom SQL
    // spec, so the outer grid must never claim there are two expectation types here.
    expect(screen.queryByText('Generate from a description')).not.toBeInTheDocument();
    const customSqlCard = (await screen.findByText('Custom SQL')).closest('.ant-card');
    expect(customSqlCard).not.toBeNull();
    expect(within(customSqlCard as HTMLElement).getByText('1 expectation')).toBeInTheDocument();
  });

  it('the Custom SQL card itself opens the form WITHOUT the generate panel (#1929)', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue(snowflakeConnection);
    renderPage();

    await user.click(await screen.findByText('Custom SQL'));
    await user.click(await screen.findByText(/A SQL query that should return no rows/));

    expect(await screen.findByLabelText('Name')).toBeInTheDocument();
    expect(screen.queryByTestId('sql-generate-panel')).not.toBeInTheDocument();
  });

  it('going back from the generate form and choosing Custom SQL drops the panel (#1929)', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue(snowflakeConnection);
    renderPage();

    await user.click(await screen.findByText('Custom SQL'));
    await user.click(await screen.findByText('Generate from a description'));
    expect(await screen.findByTestId('sql-generate-panel')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Back' }));
    await user.click(await screen.findByText(/A SQL query that should return no rows/));

    expect(await screen.findByLabelText('Name')).toBeInTheDocument();
    expect(screen.queryByTestId('sql-generate-panel')).not.toBeInTheDocument();
  });

  it('is absent from the Custom SQL step when Custom SQL is not offered (no SQL connection)', () => {
    renderPage();
    expect(screen.queryByText('Custom SQL')).not.toBeInTheDocument();
  });

  it('sits beside the real Custom SQL card and opens the form with the generate panel', async () => {
    const user = setupUser();
    mockGetSuite.mockResolvedValue(suite);
    mockGetConnection.mockResolvedValue(snowflakeConnection);
    renderPage();

    await user.click(await screen.findByText('Custom SQL'));
    // Both cards are visible on the same step — the real expectation and the shortcut.
    expect(await screen.findByText(/A SQL query that should return no rows/)).toBeInTheDocument();
    expect(screen.getByText('Generate from a description')).toBeInTheDocument();

    await user.click(screen.getByText('Generate from a description'));

    // The same check type as the real Custom SQL card, with the generate panel on top.
    expect(await screen.findByTestId('sql-generate-panel')).toBeInTheDocument();
    expect(screen.getByLabelText('Name')).toBeInTheDocument();

    // "Back" returns to the Custom SQL step, where both cards are still there.
    await user.click(screen.getByRole('button', { name: 'Back' }));
    expect(await screen.findByRole('heading', { name: 'Custom SQL' })).toBeInTheDocument();
    expect(screen.getByText('Generate from a description')).toBeInTheDocument();
  });
});
