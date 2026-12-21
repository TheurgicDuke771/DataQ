import { App as AntApp } from 'antd';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { createConnection, testDraftConnection } from '../../src/api/connections';
import { ConnectionNew } from '../../src/pages/ConnectionNew';
import { setupUser, type User } from '../support/user';

vi.mock('../../src/api/connections', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/connections')>();
  return { ...actual, createConnection: vi.fn(), testDraftConnection: vi.fn() };
});

const mockCreate = vi.mocked(createConnection);
const mockTestDraft = vi.mocked(testDraftConnection);

// Render the page and a stub /connections route so the post-create navigation
// has somewhere to land.
function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/connections/new']}>
      <AntApp>
        <Routes>
          <Route path="/connections/new" element={<ConnectionNew />} />
          <Route path="/connections" element={<div>Connections list</div>} />
        </Routes>
      </AntApp>
    </MemoryRouter>,
  );
}

afterEach(() => vi.clearAllMocks());

describe('ConnectionNew', () => {
  it('categorizes the source picker with datasources first, orchestration last', () => {
    renderPage();
    // The category labels render (datasources fan out; orchestration is optional).
    expect(screen.getByText('Warehouses')).toBeInTheDocument();
    expect(screen.getByText('Cloud Storage')).toBeInTheDocument();
    expect(screen.getByText('Orchestration')).toBeInTheDocument();
    // Datasources lead; Orchestration is last (a suite always needs a datasource).
    const labels = screen.getAllByText(/Orchestration|Warehouses|Lakehouses|Cloud Storage/);
    expect(labels[0]).toHaveTextContent('Warehouses');
    expect(labels[labels.length - 1]).toHaveTextContent('Orchestration');
    // The Orchestration note frames it as optional (cron/manual also run suites).
    expect(
      screen.getByText(/Optional — connect Azure Data Factory, Apache Airflow or dbt/),
    ).toBeInTheDocument();
    // A datasource and all three orchestration sources are offered.
    expect(screen.getByText('Snowflake')).toBeInTheDocument();
    expect(screen.getByText('Azure Data Factory')).toBeInTheDocument();
    expect(screen.getByText('dbt')).toBeInTheDocument();
  });

  it('opens a source from the keyboard: each source card is a focusable button', async () => {
    const user = setupUser();
    renderPage();

    // Named by its visible text (WCAG 2.5.3): the source, then its blurb.
    const card = screen.getByRole('button', { name: /^Snowflake Cloud/ });
    expect(card).toHaveAttribute('tabindex', '0');
    card.focus();
    await user.keyboard('{Enter}');
    expect(screen.queryByRole('button', { name: 'Snowflake' })).not.toBeInTheDocument();
    const heading = await screen.findByRole('heading', { name: 'New Snowflake connection' });
    await waitFor(() => expect(heading).toHaveFocus());
  });

  it('creates a dbt orchestration connection with a jobs list and no secret (file://)', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({
      id: 'c9',
      name: 'dbt-prod',
      type: 'dbt',
      env: 'prod',
      config: {},
      has_secret: false,
      created_by: 'u1',
    });
    renderPage();

    await user.click(screen.getByText('dbt'));
    expect(screen.getByRole('heading', { name: /New dbt connection/ })).toBeInTheDocument();

    await user.type(screen.getByLabelText('Name'), 'dbt-prod');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('PROD'));
    await user.type(screen.getByLabelText('Project name'), 'analytics');
    await user.type(screen.getByLabelText('Artifacts URI'), 'file:///data/dbt');
    // `jobs` is a free-entry tags input (comma-separated) → config.jobs is a string[].
    await user.type(screen.getByLabelText('Jobs'), 'nightly,hourly,');
    // The credential is optional — a local file:// artifacts path needs none.
    await user.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    const payload = mockCreate.mock.calls[0][0];
    expect(payload).toMatchObject({ name: 'dbt-prod', type: 'dbt', env: 'prod' });
    expect(payload.config.jobs).toEqual(['nightly', 'hourly']);
    expect(payload.secret ?? '').toBe(''); // no secret required for file://
  }, 15_000);

  // The backend's blank-coercion design (#1063) rests on a claim about THIS form: that a cleared
  // optional field submits "" rather than being omitted.
  it('omits an untouched optional S3 endpoint, and submits "" for a cleared one', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({
      id: 'c7',
      name: 's3-local',
      type: 's3',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();

    await user.click(screen.getByText('AWS S3'));
    await user.type(screen.getByLabelText('Name'), 's3-local');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    await user.type(screen.getByLabelText('Bucket'), 'landing');
    await user.type(screen.getByLabelText('Region'), 'us-east-1');
    await user.type(screen.getByLabelText('Access key ID'), 'AKIA');
    await user.type(screen.getByLabelText('Secret access key'), 'sekret');

    // Addressing style: never touched → antd carries the key with `undefined`, which JSON
    // serialization drops, so the backend never sees it and the model default (`auto`) applies.
    await user.type(screen.getByLabelText(/^Endpoint URL/), 'http://minio:9000');
    await user.clear(screen.getByLabelText(/^Endpoint URL/));

    await user.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    const { config } = mockCreate.mock.calls[0][0];
    expect(config.endpoint_url).toBe('');
    expect(config.addressing_style).toBeUndefined();
    // Assert on the WIRE, not the in-memory object: `undefined` is dropped by JSON serialization,
    // so what the API actually receives has no `addressing_style` key at all.
    expect(JSON.parse(JSON.stringify(config))).toEqual({
      bucket: 'landing',
      region: 'us-east-1',
      access_key_id: 'AKIA',
      endpoint_url: '',
    });
  }, 15_000);

  it('submits a filled S3 endpoint and addressing style verbatim', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({
      id: 'c8',
      name: 's3-minio',
      type: 's3',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();

    await user.click(screen.getByText('AWS S3'));
    await user.type(screen.getByLabelText('Name'), 's3-minio');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    await user.type(screen.getByLabelText('Bucket'), 'landing');
    await user.type(screen.getByLabelText('Region'), 'us-east-1');
    await user.type(screen.getByLabelText('Access key ID'), 'AKIA');
    await user.type(screen.getByLabelText('Secret access key'), 'sekret');
    await user.type(screen.getByLabelText(/^Endpoint URL/), 'http://minio:9000');
    await user.type(screen.getByLabelText(/^Addressing style/), 'path');

    await user.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate.mock.calls[0][0].config).toMatchObject({
      bucket: 'landing',
      endpoint_url: 'http://minio:9000',
      addressing_style: 'path',
    });
  }, 15_000);

  // #1066: ConfigTextField used to append its own "(optional)" suffix on top of the one antd's
  // `requiredMark="optional"` already renders for any field with no `required` rule.
  it('renders exactly one "(optional)" marker on an optional field label', async () => {
    const user = setupUser();
    renderPage();

    await user.click(screen.getByText('AWS S3'));
    const endpointLabel = screen.getByText(
      (content, element) => element?.tagName === 'LABEL' && content.startsWith('Endpoint URL'),
    );

    expect(endpointLabel.textContent).toContain('(optional)');
    expect(endpointLabel.textContent).not.toMatch(/\(optional\).*\(optional\)/);
  });

  it('does not leak name/env when re-picking a different type', async () => {
    const user = setupUser();
    renderPage();

    // Pick Snowflake, fill the name, then go back to the picker.
    await user.click(screen.getByText('Snowflake'));
    await user.type(screen.getByLabelText('Name'), 'sf-dev');
    await user.click(screen.getAllByRole('button', { name: 'Back' })[0]);

    // Re-pick a different type — the form must start clean (no leftover name).
    await user.click(screen.getByText('Apache Airflow'));
    expect(
      screen.getByRole('heading', { name: /New Apache Airflow connection/ }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Name')).toHaveValue('');
  });

  it('picks a type, fills the form, creates, and navigates to the list', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({
      id: 'c1',
      name: 'sf-dev',
      type: 'snowflake',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();

    // Step 1: pick Snowflake → the type-specific form appears.
    await user.click(screen.getByText('Snowflake'));
    expect(screen.getByRole('heading', { name: /New Snowflake connection/ })).toBeInTheDocument();

    // Step 2: fill name + env + the Snowflake-required fields + secret.
    await user.type(screen.getByLabelText('Name'), 'sf-dev');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    for (const label of ['Account', 'User', 'Database', 'Schema', 'Warehouse', 'Role']) {
      await user.type(screen.getByLabelText(label), `${label.toLowerCase()}-val`);
    }
    await user.type(screen.getByLabelText('Password'), 'sekret');

    await user.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    const payload = mockCreate.mock.calls[0][0];
    expect(payload).toMatchObject({
      name: 'sf-dev',
      type: 'snowflake',
      env: 'dev',
      secret: 'sekret',
    });
    // Navigated to the list on success.
    expect(await screen.findByText('Connections list')).toBeInTheDocument();
  });

  it('submits inventory_sync=true by default, on by default (asset-first, 2026-09)', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({
      id: 'c1',
      name: 'sf-inv',
      type: 'snowflake',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();

    await user.click(screen.getByText('Snowflake'));
    await user.type(screen.getByLabelText('Name'), 'sf-inv');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    for (const label of ['Account', 'User', 'Database', 'Schema', 'Warehouse', 'Role']) {
      await user.type(screen.getByLabelText(label), `${label.toLowerCase()}-val`);
    }
    // The toggle renders as an antd Switch (role=switch), default ON.
    const toggle = screen.getByRole('switch', { name: /Inventory sync/ });
    expect(toggle).toBeChecked();
    await user.type(screen.getByLabelText('Password'), 'sekret');

    await user.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate.mock.calls[0][0].config).toMatchObject({ inventory_sync: true });
  });

  it('submits inventory_sync=false when the toggle is switched off', async () => {
    const user = setupUser();
    mockCreate.mockResolvedValue({
      id: 'c1',
      name: 'sf-inv',
      type: 'snowflake',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();

    await user.click(screen.getByText('Snowflake'));
    await user.type(screen.getByLabelText('Name'), 'sf-inv');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    for (const label of ['Account', 'User', 'Database', 'Schema', 'Warehouse', 'Role']) {
      await user.type(screen.getByLabelText(label), `${label.toLowerCase()}-val`);
    }
    const toggle = screen.getByRole('switch', { name: /Inventory sync/ });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    await user.type(screen.getByLabelText('Password'), 'sekret');

    await user.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate.mock.calls[0][0].config).toMatchObject({ inventory_sync: false });
  });

  // The Snowflake create-form boilerplate shared by the key-pair tests: mock the
  // response, pick the type, fill name + env + required fields, switch to key pair.
  async function startSnowflakeKeyPair(user: User, name: string) {
    mockCreate.mockResolvedValue({
      id: 'c1',
      name,
      type: 'snowflake',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();

    await user.click(screen.getByText('Snowflake'));
    await user.type(screen.getByLabelText('Name'), name);
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    for (const label of ['Account', 'User', 'Database', 'Schema', 'Warehouse', 'Role']) {
      await user.type(screen.getByLabelText(label), `${label.toLowerCase()}-val`);
    }
    // Switch auth to key pair → PEM textarea + optional passphrase appear,
    // and Role becomes required (GX's key-pair form mandates it).
    await user.click(screen.getByLabelText('Auth type'));
    await user.click(await screen.findByText('Key pair (RSA)'));
    expect(screen.getByLabelText('Role')).toBeInTheDocument(); // no "(optional)"
    await user.type(screen.getByLabelText('Role'), 'role-val');
  }

  async function submittedSecret(user: User): Promise<unknown> {
    await user.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    return mockCreate.mock.calls[0][0].secret;
  }

  it('composes the combined key-pair payload when a passphrase is given', async () => {
    const user = setupUser();
    await startSnowflakeKeyPair(user, 'sf-kp');
    await user.type(screen.getByLabelText('Private key (PEM)'), 'PEM-KEY');
    await user.type(screen.getByLabelText(/Key passphrase/), 'pp');

    expect(await submittedSecret(user)).toBe(
      JSON.stringify({ private_key: 'PEM-KEY', passphrase: 'pp' }),
    );
  }, 15_000);

  it('sends the bare PEM key when no passphrase is given', async () => {
    const user = setupUser();
    await startSnowflakeKeyPair(user, 'sf-kp');
    await user.type(screen.getByLabelText('Private key (PEM)'), 'PEM-KEY');

    expect(await submittedSecret(user)).toBe('PEM-KEY');
  }, 15_000);

  it('does not leak a stale passphrase after switching auth back to password', async () => {
    const user = setupUser();
    await startSnowflakeKeyPair(user, 'sf-pw');
    // Type a passphrase… then reconsider and go back to password auth.
    await user.type(screen.getByLabelText(/Key passphrase/), 'stale-pp');
    await user.click(screen.getByLabelText('Auth type'));
    // Two 'Password' texts exist while the dropdown is open (the option + the
    // secret label) — pick the option inside the dropdown, then the input.
    await user.click(await screen.findByTitle('Password'));
    await user.type(screen.getByLabelText('Password', { selector: 'input#secret' }), 'sekret');

    // The stale passphrase must NOT wrap the password into a JSON payload.
    expect(await submittedSecret(user)).toBe('sekret');
  }, 15_000);

  // ───────────────────── Test connection button (#351) ─────────────────────

  async function fillSnowflakeDraft(user: User) {
    await user.click(screen.getByText('Snowflake'));
    await user.type(screen.getByLabelText('Name'), 'sf-dev');
    await user.click(screen.getByLabelText('Environment'));
    await user.click(await screen.findByText('DEV'));
    for (const label of ['Account', 'User', 'Database', 'Schema', 'Warehouse', 'Role']) {
      await user.type(screen.getByLabelText(label), `${label.toLowerCase()}-val`);
    }
    await user.type(screen.getByLabelText('Password'), 'sekret');
  }

  it('tests the draft config/secret and shows a Connected badge on success', async () => {
    const user = setupUser();
    mockTestDraft.mockResolvedValue({ ok: true });
    renderPage();
    await fillSnowflakeDraft(user);

    await user.click(screen.getByRole('button', { name: 'Test connection' }));

    await waitFor(() => expect(mockTestDraft).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('Connected')).toBeInTheDocument();
    // Create is untouched — the probe never persists anything.
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it('clears a stale Connected badge as soon as a field changes after testing green', async () => {
    // #351 review: a green test, then an edited host/secret, must not keep claiming Connected —
    // repo precedent is Connections.tsx `clearHealth` ("the prior pass/fail no longer holds").
    const user = setupUser();
    mockTestDraft.mockResolvedValue({ ok: true });
    renderPage();
    await fillSnowflakeDraft(user);

    await user.click(screen.getByRole('button', { name: 'Test connection' }));
    expect(await screen.findByText('Connected')).toBeInTheDocument();

    // Edit a field post-test — the stale verdict must disappear immediately,
    // without needing a second test click.
    await user.type(screen.getByLabelText('Account'), '-edited');

    expect(screen.queryByText('Connected')).not.toBeInTheDocument();
  });

  it('composes the SAME payload shape as Create — type/env/config/secret', async () => {
    const user = setupUser();
    mockTestDraft.mockResolvedValue({ ok: true });
    renderPage();
    await fillSnowflakeDraft(user);

    await user.click(screen.getByRole('button', { name: 'Test connection' }));

    await waitFor(() => expect(mockTestDraft).toHaveBeenCalledTimes(1));
    expect(mockTestDraft).toHaveBeenCalledWith({
      type: 'snowflake',
      env: 'dev',
      config: expect.objectContaining({
        account: 'account-val',
        user: 'user-val',
        database: 'database-val',
        schema: 'schema-val',
        warehouse: 'warehouse-val',
        role: 'role-val',
      }),
      secret: 'sekret',
    });
  });

  it('surfaces a failed test inline without blocking Create', async () => {
    const user = setupUser();
    mockTestDraft.mockRejectedValue(new Error('connection test failed'));
    mockCreate.mockResolvedValue({
      id: 'c1',
      name: 'sf-dev',
      type: 'snowflake',
      env: 'dev',
      config: {},
      has_secret: true,
      created_by: 'u1',
    });
    renderPage();
    await fillSnowflakeDraft(user);

    await user.click(screen.getByRole('button', { name: 'Test connection' }));

    await waitFor(() => expect(mockTestDraft).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('connection test failed')).toBeInTheDocument();

    // A failed test does not block Save — the saved-connection flow already
    // allows an untested save today.
    await user.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
  });

  it('does not call the draft-test API when required fields are missing', async () => {
    const user = setupUser();
    renderPage();
    await user.click(screen.getByText('Snowflake'));

    await user.click(screen.getByRole('button', { name: 'Test connection' }));

    expect(mockTestDraft).not.toHaveBeenCalled();
  });
});
