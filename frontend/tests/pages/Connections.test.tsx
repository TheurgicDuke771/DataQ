import { App as AntApp } from 'antd';
import { render, screen, waitFor, within } from '@testing-library/react';
import { MeContext } from '../../src/auth/meContext';
import { MemoryRouter } from 'react-router-dom';

import { WithMe } from '../support/me';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  type Connection,
  deleteConnection,
  listConnections,
  reauthConnection,
  testConnection,
} from '../../src/api/connections';
import { Connections } from '../../src/pages/Connections';
import { setupUser } from '../support/user';

// Keep the real CONNECTION_TYPES / labels; mock only the network functions.
vi.mock('../../src/api/connections', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/connections')>();
  return {
    ...actual,
    listConnections: vi.fn(),
    testConnection: vi.fn(),
    deleteConnection: vi.fn(),
    reauthConnection: vi.fn(),
  };
});

const mockList = vi.mocked(listConnections);
const mockTest = vi.mocked(testConnection);
const mockDelete = vi.mocked(deleteConnection);
const mockReauth = vi.mocked(reauthConnection);

function conn(overrides: Partial<Connection>): Connection {
  return {
    id: 'c1',
    name: 'sf-dev',
    type: 'snowflake',
    env: 'dev',
    config: {},
    has_secret: true,
    created_by: 'u1',
    ...overrides,
  };
}

// ConnectionCard uses antd's App.useApp() for messages → wrap in <AntApp>; the page navigates to
// /connections/new → wrap in a router.
function renderPage() {
  return render(
    <MemoryRouter>
      <WithMe>
        <AntApp>
          <Connections />
        </AntApp>
      </WithMe>
    </MemoryRouter>,
  );
}

afterEach(() => {
  vi.clearAllMocks();
});

describe('Connections', () => {
  it('groups connections by type with env + credential badges', async () => {
    mockList.mockResolvedValue([
      conn({ id: 'c1', name: 'sf-dev', type: 'snowflake', env: 'dev', has_secret: true }),
      conn({ id: 'c2', name: 's3-prod', type: 's3', env: 'prod', has_secret: false }),
    ]);

    renderPage();

    expect(await screen.findByText('sf-dev')).toBeInTheDocument();
    expect(screen.getByText('Snowflake')).toBeInTheDocument();
    expect(screen.getByText('AWS S3')).toBeInTheDocument();
    expect(screen.getByText('DEV')).toBeInTheDocument();
    expect(screen.getByText('PROD')).toBeInTheDocument();
    expect(screen.getByText('credential set')).toBeInTheDocument();
    expect(screen.getByText('no credential')).toBeInTheDocument();
  });

  it('says no credential is needed, neutrally, when the backend reports it not applicable', async () => {
    const health = {
      consecutive_auth_failures: 0,
      last_auth_failure_at: null,
      last_auth_success_at: null,
      last_error: null,
    };
    mockList.mockResolvedValue([
      conn({
        id: 'g1',
        name: 'gcs-public',
        type: 'gcs',
        env: 'dev',
        has_secret: false,
        credential_health: { status: 'not_applicable', ...health },
      }),
      conn({
        id: 'g2',
        name: 'gcs-keyed',
        type: 'gcs',
        env: 'qa',
        has_secret: false,
        credential_health: { status: 'unknown', ...health },
      }),
      // Switched to a credential-less mode: the old secret is still stored, and unused.
      conn({
        id: 'g3',
        name: 'trino-open',
        type: 'trino',
        env: 'dev',
        has_secret: true,
        credential_health: { status: 'not_applicable', ...health },
      }),
    ]);

    renderPage();

    expect(await screen.findByText('gcs-public')).toBeInTheDocument();
    expect(screen.getAllByText('No credential needed')).toHaveLength(2);
    expect(screen.queryByText('credential set')).not.toBeInTheDocument();
    // The connection that does need a credential and lacks one is still a warning.
    expect(screen.getAllByText('no credential')).toHaveLength(1);
    // No credential, so no expiry to say anything about: only the keyed connection has a badge.
    expect(screen.getAllByText(/^expiry (unknown|not visible)$/)).toHaveLength(1);
  });

  it('shows the data-quality score only for a connection that has one', async () => {
    mockList.mockResolvedValue([
      conn({ id: 'c1', name: 'sf-dev', type: 'snowflake', env: 'dev', health_score: 87.5 }),
      conn({ id: 'c2', name: 'sf-new', type: 'snowflake', env: 'qa', health_score: null }),
    ]);

    renderPage();

    expect(await screen.findByText('DQ score 87.5')).toBeInTheDocument();
    // No score is not a score of 0.
    expect(screen.getAllByText(/DQ score/)).toHaveLength(1);
  });

  it('flags a datasource whose recent runs are all failing, without clicking Test (#954)', async () => {
    // The whole point: a dead credential must be visible on the LIST.
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'sf-orders',
        consecutive_run_failures: 4,
        last_run_error: 'The datasource rejected the credentials.',
      }),
      conn({ id: 'c2', name: 'sf-healthy' }),
    ]);

    renderPage();

    expect(await screen.findByText('runs failing (4×)')).toBeInTheDocument();
    // …and a healthy connection stays unbadged, so the signal means something.
    expect(screen.queryByText(/runs failing \(0/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/runs failing/)).toHaveLength(1);
  });

  it('warns before a credential expires, and stays silent when it cannot know (#838)', async () => {
    // The half #828 left undone: an ADLS SAS states its own expiry, so the product can say so
    // BEFORE lineage goes dark for six days.
    const inDays = (d: number) => new Date(Date.now() + d * 86_400_000).toISOString();
    mockList.mockResolvedValue([
      conn({ id: 'c1', name: 'adls-soon', credential_expires_at: inDays(5) }),
      conn({ id: 'c2', name: 'adls-dead', credential_expires_at: inDays(-1) }),
      conn({ id: 'c3', name: 'sf-no-expiry', credential_expires_at: null }),
      conn({ id: 'c4', name: 'adls-fine', credential_expires_at: inDays(120) }),
    ]);

    renderPage();

    expect(await screen.findByText('credential expires in 5d')).toBeInTheDocument();
    expect(screen.getByText('credential expired')).toBeInTheDocument();
    // Exactly two badges: the unknown and the far-off credentials are unbadged,
    // so the signal keeps meaning something.
    expect(screen.getAllByText(/credential expire/)).toHaveLength(2);
  });

  it('says "expiry unknown" when the credential has never been checked (#1024)', async () => {
    // Saying nothing for both "no expiry" and "not looked yet" is what made an unchecked credential
    // look safe: the absence of a warning read as reassurance.
    mockList.mockResolvedValue([conn({ id: 'c1', name: 'never-checked' })]);

    renderPage();

    expect(await screen.findByText('expiry unknown')).toBeInTheDocument();
  });

  it('flags a connection whose inventory sync is failing, only when opted in (#1104)', async () => {
    // A connection opted into inventory sync whose principal can't read the enumeration query used
    // to fail every daily tick invisibly: toggle on, connection test green, zero assets.
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'uc-catalog',
        type: 'unity_catalog',
        config: { inventory_sync: true },
        inventory_sync_failing_since: '2026-08-01T00:00:00Z',
        inventory_sync_last_error:
          'Inventory sync is missing a SELECT grant on `system.information_schema`.',
      }),
      // Opted in but currently healthy — no badge.
      conn({
        id: 'c2',
        name: 'uc-healthy',
        type: 'unity_catalog',
        config: { inventory_sync: true },
      }),
      // Explicitly opted OUT (asset-first default, 2026-09: a missing key opts IN, so this
      // must set `inventory_sync: false` to actually be the not-opted-in case), even though
      // failing_since happens to be set — must stay unbadged, since the badge is scoped to
      // opted-in connections only.
      conn({
        id: 'c3',
        name: 'uc-not-opted-in',
        type: 'unity_catalog',
        config: { inventory_sync: false },
        inventory_sync_failing_since: '2026-08-01T00:00:00Z',
      }),
    ]);

    renderPage();

    await screen.findByText('uc-catalog');
    expect(screen.getAllByText('inventory sync failing')).toHaveLength(1);
  });

  it('shows a neutral note for a database that has always enumerated zero tables (#1242)', async () => {
    // Snowflake's INFORMATION_SCHEMA is privilege-filtered, not access-denied, so a role with no
    // grants "succeeds" at zero rows — indistinguishable from a genuinely empty database.
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'sf-empty-db',
        config: { inventory_sync: true },
        inventory_sync_last_table_count: 0,
        inventory_sync_zero_since: null,
      }),
    ]);

    renderPage();

    expect(await screen.findByText('0 tables found')).toBeInTheDocument();
    expect(screen.queryByText('tables dropped to 0')).not.toBeInTheDocument();
  });

  it('flags a drop from N>0 to 0 tables distinctly from the neutral zero state (#1242)', async () => {
    // The privilege-loss/dropped-database signal: a connection that USED TO see
    // tables and now sees none is worth flagging, unlike one that always did.
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'sf-dropped',
        config: { inventory_sync: true },
        inventory_sync_last_table_count: 0,
        inventory_sync_zero_since: '2026-08-01T00:00:00Z',
      }),
      // Currently N>0 — neither badge shows.
      conn({
        id: 'c2',
        name: 'sf-healthy-count',
        config: { inventory_sync: true },
        inventory_sync_last_table_count: 12,
      }),
    ]);

    renderPage();

    expect(await screen.findByText('tables dropped to 0')).toBeInTheDocument();
    expect(screen.queryByText('0 tables found')).not.toBeInTheDocument();
    expect(screen.getAllByText('tables dropped to 0')).toHaveLength(1);
  });

  it('never shows a zero-table badge for a connection currently failing to sync (#1242)', async () => {
    // A stale `inventory_sync_last_table_count` from before the sync started erroring must not
    // render as if it were the current state.
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'uc-failing-with-stale-count',
        type: 'unity_catalog',
        config: { inventory_sync: true },
        inventory_sync_failing_since: '2026-08-01T00:00:00Z',
        inventory_sync_last_error: 'Inventory sync is missing a SELECT grant.',
        inventory_sync_last_table_count: 0,
      }),
    ]);

    renderPage();

    expect(await screen.findByText('inventory sync failing')).toBeInTheDocument();
    expect(screen.queryByText('0 tables found')).not.toBeInTheDocument();
    expect(screen.queryByText('tables dropped to 0')).not.toBeInTheDocument();
  });

  it('stays silent once checked and the credential states no expiry', async () => {
    // A Snowflake PAT or S3 key genuinely has no readable lifetime. Having looked,
    // silence is the correct and permanent answer — not a nag we cannot resolve.
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'checked-no-expiry',
        credential_expiry_checked_at: '2026-07-26T00:00:00Z',
      }),
    ]);

    renderPage();

    await screen.findByText('checked-no-expiry');
    expect(screen.queryByText('expiry unknown')).not.toBeInTheDocument();
  });

  it('says a service-principal secret expiry is not visible, never silence (#1680)', async () => {
    // A client secret DOES expire — in Entra, where DataQ cannot read it. No badge there would
    // read as "does not expire".
    mockList.mockResolvedValue([
      conn({
        id: 'sp',
        name: 'onelake-sp',
        type: 'adls_gen2',
        config: {
          account_url: 'https://onelake.blob.fabric.microsoft.com',
          container: 'ws',
          auth_type: 'service_principal',
          tenant_id: 't',
          client_id: 'c',
        },
        credential_expiry_checked_at: '2026-09-27T00:00:00Z',
      }),
      conn({
        id: 'sas',
        name: 'lake-sas',
        type: 'adls_gen2',
        config: { account_url: 'https://a.blob.core.windows.net', container: 'raw' },
        credential_expiry_checked_at: '2026-09-27T00:00:00Z',
      }),
    ]);

    renderPage();

    await screen.findByText('onelake-sp');
    // Only the service-principal card: a checked SAS with no expiry stays silent.
    expect(screen.getAllByText('expiry not visible')).toHaveLength(1);
    await setupUser().hover(screen.getByText('expiry not visible'));
    expect(await screen.findByText(/track it in Entra ID/)).toBeInTheDocument();
  });

  it('shows an empty state when there are no connections', async () => {
    mockList.mockResolvedValue([]);

    renderPage();

    expect(await screen.findByText('No connections yet')).toBeInTheDocument();
    // An admin is offered the next step (the header has its own "New connection").
    expect(screen.getByRole('button', { name: 'Add a connection' })).toBeInTheDocument();
  });

  it('tells a member who adds connections instead of offering a button that would 403', async () => {
    mockList.mockResolvedValue([]);

    render(
      <MemoryRouter>
        <WithMe role="member">
          <AntApp>
            <Connections />
          </AntApp>
        </WithMe>
      </MemoryRouter>,
    );

    expect(await screen.findByText('A workspace admin adds connections.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add a connection' })).not.toBeInTheDocument();
  });

  it('does not say who adds connections before the role is known', async () => {
    mockList.mockResolvedValue([]);

    render(
      <MemoryRouter>
        <MeContext.Provider value={{ status: 'loading' }}>
          <AntApp>
            <Connections />
          </AntApp>
        </MeContext.Provider>
      </MemoryRouter>,
    );

    expect(await screen.findByText('No connections yet')).toBeInTheDocument();
    expect(screen.queryByText('A workspace admin adds connections.')).not.toBeInTheDocument();
  });

  it('runs a connectivity test from a card and shows a healthy badge', async () => {
    mockList.mockResolvedValue([conn({ id: 'c1', name: 'sf-dev' })]);
    mockTest.mockResolvedValue({ ok: true });

    renderPage();
    await screen.findByText('sf-dev');
    await setupUser().click(screen.getByRole('button', { name: 'Test sf-dev (dev)' }));

    expect(mockTest).toHaveBeenCalledWith('c1');
    expect(await screen.findByText('healthy')).toBeInTheDocument();
  });

  it('bulk-tests every connection via "Test all" and flags failures with a re-auth link', async () => {
    const user = setupUser();
    mockList.mockResolvedValue([
      conn({ id: 'c1', name: 'sf-dev' }),
      conn({ id: 'c2', name: 's3-prod', type: 's3' }),
    ]);
    // c1 reachable, c2 unreachable.
    mockTest.mockImplementation((id: string) => Promise.resolve({ ok: id === 'c1' }));

    renderPage();
    await screen.findByText('sf-dev');
    await user.click(screen.getByRole('button', { name: 'Test all' }));

    // Both tested; one healthy, one unreachable + a re-auth affordance.
    await waitFor(() => expect(mockTest).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('healthy')).toBeInTheDocument();
    expect(await screen.findByText('unreachable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Re-authenticate' })).toBeInTheDocument();
  });

  it('clears the unreachable badge after a successful re-authentication', async () => {
    const user = setupUser();
    mockList.mockResolvedValue([conn({ id: 'c1', name: 'sf-dev' })]);
    mockTest.mockResolvedValue({ ok: false });
    mockReauth.mockResolvedValue({ ok: true });

    renderPage();
    await screen.findByText('sf-dev');

    // Fail a test → unreachable badge + inline re-auth link.
    await user.click(screen.getByRole('button', { name: 'Test sf-dev (dev)' }));
    expect(await screen.findByText('unreachable')).toBeInTheDocument();

    // Re-auth via the inline link, rotate the credential successfully.
    await user.click(screen.getByRole('button', { name: 'Re-authenticate' }));
    await user.type(await screen.findByLabelText('New: Password'), 'fresh-secret');
    await user.click(screen.getByRole('button', { name: 'Rotate credential' }));

    // The stale verdict is dropped — badge + link gone until re-tested.
    await waitFor(() => expect(mockReauth).toHaveBeenCalledWith('c1', 'fresh-secret', false));
    await waitFor(() => expect(screen.queryByText('unreachable')).not.toBeInTheDocument());
  });

  it('surfaces a load error', async () => {
    mockList.mockRejectedValue(new Error('boom'));

    renderPage();

    // #910: dedicated error page, not the old inline alert. A plain Error is a
    // CLIENT failure → 500; only a real network failure claims 503 (#930 review).
    expect(await screen.findByText('500 — Something went wrong')).toBeInTheDocument();
    expect(screen.getByText('boom')).toBeInTheDocument();
  });

  it('deletes a connection via the actions menu after confirming', async () => {
    const user = setupUser();
    mockList.mockResolvedValue([conn({ id: 'c1', name: 'sf-dev' })]);
    mockDelete.mockResolvedValue();

    renderPage();
    await screen.findByText('sf-dev');

    // Open the card's actions menu and choose Delete.
    await user.click(screen.getByRole('button', { name: 'sf-dev (dev) actions' }));
    await user.click(await screen.findByText('Delete'));

    // Confirm in the modal (its OK button is also labelled "Delete").
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(mockDelete).toHaveBeenCalledWith('c1'));
  });

  // ── DMF capability probe (#1867, ADR 0036 §3) ─────────────────────────────

  it('shows "not yet tested" for a snowflake connection that has never been probed', async () => {
    mockList.mockResolvedValue([conn({ id: 'c1', name: 'sf-fresh', engine_capabilities: null })]);

    renderPage();

    expect(await screen.findByText('DMF: not yet tested')).toBeInTheDocument();
  });

  it('shows DMF as available once the probe succeeds', async () => {
    mockList.mockResolvedValue([
      conn({ id: 'c1', name: 'sf-dmf-ok', engine_capabilities: { dmf: { available: true } } }),
    ]);

    renderPage();

    expect(await screen.findByText('DMF available')).toBeInTheDocument();
    expect(screen.queryByText(/DMF: not yet tested/)).not.toBeInTheDocument();
  });

  it('flags DMF as unavailable with its classified reason, never raw driver text', async () => {
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'sf-no-dmf',
        engine_capabilities: {
          dmf: {
            available: false,
            reason:
              "the connection's role cannot invoke Snowflake system data metric functions — DMFs need Enterprise Edition and the SNOWFLAKE.DATA_METRIC_USER database role",
          },
        },
      }),
    ]);

    renderPage();

    expect(await screen.findByText('DMF unavailable')).toBeInTheDocument();
  });

  it('shows an undetermined probe as "couldn\'t determine", not as unavailable', async () => {
    mockList.mockResolvedValue([
      conn({
        id: 'c1',
        name: 'sf-dmf-unknown',
        engine_capabilities: {
          dmf: { available: null, status: 'undetermined', reason: 'no table to probe with' },
        },
      }),
    ]);

    renderPage();

    expect(await screen.findByText("DMF: couldn't determine")).toBeInTheDocument();
    expect(screen.queryByText('DMF unavailable')).not.toBeInTheDocument();
  });

  it('never renders a DMF badge for a non-snowflake connection', async () => {
    mockList.mockResolvedValue([conn({ id: 'c1', name: 's3-lake', type: 's3' })]);

    renderPage();

    await screen.findByText('s3-lake');
    expect(screen.queryByText(/DMF/)).not.toBeInTheDocument();
  });
});
