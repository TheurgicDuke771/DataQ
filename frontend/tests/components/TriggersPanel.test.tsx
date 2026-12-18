import { App as AntApp } from 'antd';
import { render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  createTriggerBinding,
  deleteTriggerBinding,
  listEnvNearMisses,
  listTriggerBindings,
  ORCHESTRATION_PROVIDERS,
  PROVIDER_LABELS,
  setTriggerBindingEnabled,
  type TriggerBinding,
} from '../../src/api/triggerBindings';
import { listPipelines, type PipelineRun } from '../../src/api/runs';
import { listSuites, type Suite } from '../../src/api/suites';
import { TriggersPanel } from '../../src/components/suites/TriggersPanel';
import { selectOption } from '../support/antd';
import { setupUser } from '../support/user';

vi.mock('../../src/api/suites', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/suites')>();
  return { ...actual, listSuites: vi.fn() };
});
const mockSuites = vi.mocked(listSuites);

vi.mock('../../src/api/runs', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/runs')>();
  return { ...actual, listPipelines: vi.fn() };
});
const mockPipelines = vi.mocked(listPipelines);

function seenRun(provider: string, id: string, env: string): PipelineRun {
  return {
    id: `${provider}-${id}-${env}`,
    connection_id: 'c-orch',
    provider,
    pipeline_or_dag_id: id,
    env,
    provider_run_id: 'r1',
    status: 'succeeded',
    failure_reason: null,
    started_at: null,
    finished_at: null,
    created_at: '2026-12-18T00:00:00Z',
    imported_run_ids: [],
  } as PipelineRun;
}

function suite(id: string, name: string): Suite {
  return {
    id,
    name,
    description: null,
    connection_id: 'c1',
    target: null,
    created_by: 'u1',
  };
}

vi.mock('../../src/api/triggerBindings', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/triggerBindings')>();
  return {
    ...actual,
    listTriggerBindings: vi.fn(),
    createTriggerBinding: vi.fn(),
    setTriggerBindingEnabled: vi.fn(),
    deleteTriggerBinding: vi.fn(),
    listEnvNearMisses: vi.fn(),
  };
});

const mockList = vi.mocked(listTriggerBindings);
const mockCreate = vi.mocked(createTriggerBinding);
const mockToggle = vi.mocked(setTriggerBindingEnabled);
const mockDelete = vi.mocked(deleteTriggerBinding);
const mockNearMisses = vi.mocked(listEnvNearMisses);

const BINDING: TriggerBinding = {
  id: 'b1',
  provider: 'adf',
  pipeline_or_dag_id: 'nightly-load',
  env: 'prod',
  suite_id: 's1',
  enabled: true,
  warnings: [],
};

function renderPanel(props: Partial<Parameters<typeof TriggersPanel>[0]> = {}) {
  return render(
    <AntApp>
      <TriggersPanel suiteId="s1" canManage {...props} />
    </AntApp>,
  );
}

afterEach(() => vi.clearAllMocks());

// Every test gets an empty near-miss list by default (#1199) — only the dedicated describe block
// below overrides it, so the pre-existing tests above don't have to know this fetch exists.
beforeEach(() => {
  mockNearMisses.mockResolvedValue([]);
  mockPipelines.mockResolvedValue([]);
  mockSuites.mockResolvedValue([suite('s1', 'this suite'), suite('s-up', 'orders upstream')]);
});

describe('TriggersPanel', () => {
  it('lists bindings with pipeline id, provider, and env', async () => {
    mockList.mockResolvedValue([BINDING]);
    renderPanel();

    expect(await screen.findByText('nightly-load')).toBeInTheDocument();
    expect(screen.getByText('Azure Data Factory')).toBeInTheDocument();
    expect(screen.getByText('PROD')).toBeInTheDocument();
  });

  it('shows an empty state when there are no triggers', async () => {
    mockList.mockResolvedValue([]);
    renderPanel();

    expect(
      await screen.findByText('No triggers — this suite runs only on manual / scheduled runs.'),
    ).toBeInTheDocument();
  });

  it('offers every orchestration provider in the add-form dropdown (#652 — incl. dbt)', async () => {
    // Parametrized over the shared tuple so the NEXT provider addition is caught
    // here too, not just dbt (the ADR-0029 gap this guards against).
    mockList.mockResolvedValue([]);
    const user = setupUser();
    renderPanel();
    await screen.findByText(/No triggers/);

    const [providerSelect] = screen.getAllByRole('combobox');
    await user.click(providerSelect);
    for (const provider of ORCHESTRATION_PROVIDERS) {
      // findByTitle: AntD's role=option list is a truncated a11y mirror; the
      // real dropdown items carry the label as `title`.
      expect(await screen.findByTitle(PROVIDER_LABELS[provider])).toBeInTheDocument();
    }
    expect(ORCHESTRATION_PROVIDERS).toContain('dbt');
  });

  it('adds a binding from the provider/pipeline/env form', async () => {
    mockList.mockResolvedValue([]);
    mockCreate.mockResolvedValue(BINDING);
    const user = setupUser();
    renderPanel();
    await screen.findByText(/No triggers/);

    // Three comboboxes in the add form: [0] provider, [1] the pipeline id, [2] env.
    await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
    await user.type(screen.getByRole('combobox', { name: 'Pipeline / DAG id' }), 'nightly-load');
    await selectOption(user, 'PROD', { index: 2, by: 'text' });
    await user.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() =>
      expect(mockCreate).toHaveBeenCalledWith({
        provider: 'adf',
        env: 'prod',
        pipeline_or_dag_id: 'nightly-load',
        suite_id: 's1',
      }),
    );
  });

  describe('pipeline id suggestions', () => {
    const SEEN = [
      seenRun('adf', 'nightly-load', 'prod'),
      seenRun('adf', 'nightly-load', 'dev'),
      seenRun('adf', 'hourly-sync', 'dev'),
      seenRun('airflow', 'nightly_dag', 'prod'),
    ];
    // The pipeline-id options' own label (an id, then its envs); the provider and env lists
    // stay mounted after they close.
    const suggestions = () =>
      [
        ...document.querySelectorAll(
          '.ant-select-item-option-content > .ant-flex > span:first-child',
        ),
      ].map((o) => o.textContent);

    it('offers the ids seen for the chosen provider, with the envs they ran in', async () => {
      mockList.mockResolvedValue([]);
      mockPipelines.mockResolvedValue(SEEN);
      const user = setupUser();
      renderPanel();
      await screen.findByText(/No triggers/);

      await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
      await user.click(screen.getByRole('combobox', { name: 'Pipeline / DAG id' }));
      await waitFor(() => expect(suggestions()).toEqual(['hourly-sync', 'nightly-load']));
      expect(screen.getByText('PROD, DEV')).toBeInTheDocument();

      await user.click(screen.getByText('nightly-load', { selector: 'span' }));
      expect(screen.getByRole('combobox', { name: 'Pipeline / DAG id' })).toHaveValue(
        'nightly-load',
      );
    });

    it('narrows the suggestions to the chosen env and to what is typed', async () => {
      mockList.mockResolvedValue([]);
      mockPipelines.mockResolvedValue(SEEN);
      const user = setupUser();
      renderPanel();
      await screen.findByText(/No triggers/);

      await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
      await selectOption(user, 'PROD', { index: 2, by: 'text' });
      await user.click(screen.getByRole('combobox', { name: 'Pipeline / DAG id' }));
      await waitFor(() => expect(suggestions()).toEqual(['nightly-load']));
      // hourly-sync ran only in dev: nothing matches, so the list closes.
      const field = screen.getByRole('combobox', { name: 'Pipeline / DAG id' });
      await user.type(field, 'hourly');
      await waitFor(() => expect(field).toHaveAttribute('aria-expanded', 'false'));
    });

    it('asks the server for the chosen provider, then for its env too', async () => {
      mockList.mockResolvedValue([]);
      mockPipelines.mockResolvedValue(SEEN);
      const user = setupUser();
      renderPanel();
      await screen.findByText(/No triggers/);
      expect(mockPipelines).not.toHaveBeenCalled();

      await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
      await waitFor(() =>
        expect(mockPipelines).toHaveBeenLastCalledWith(
          { provider: 'adf' },
          expect.any(AbortSignal),
        ),
      );
      await selectOption(user, 'PROD', { index: 2, by: 'text' });
      await waitFor(() =>
        expect(mockPipelines).toHaveBeenLastCalledWith(
          { provider: 'adf', env: 'prod' },
          expect.any(AbortSignal),
        ),
      );
    });

    it('adds what is typed on Enter when no suggestion is highlighted', async () => {
      mockList.mockResolvedValue([]);
      mockPipelines.mockResolvedValue(SEEN);
      mockCreate.mockResolvedValue(BINDING);
      const user = setupUser();
      renderPanel();
      await screen.findByText(/No triggers/);

      await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
      await selectOption(user, 'PROD', { index: 2, by: 'text' });
      // "load" matches nightly-load inside the id, not as its start: nothing is highlighted.
      await user.type(screen.getByRole('combobox', { name: 'Pipeline / DAG id' }), 'load{Enter}');

      await waitFor(() =>
        expect(mockCreate).toHaveBeenCalledWith({
          provider: 'adf',
          env: 'prod',
          pipeline_or_dag_id: 'load',
          suite_id: 's1',
        }),
      );
    });

    it('still adds an id DataQ has not seen, when the listing fails', async () => {
      mockList.mockResolvedValue([]);
      mockPipelines.mockRejectedValue(new Error('boom'));
      mockCreate.mockResolvedValue(BINDING);
      const user = setupUser();
      renderPanel();
      await screen.findByText(/No triggers/);

      await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
      await selectOption(user, 'PROD', { index: 2, by: 'text' });
      await user.type(
        screen.getByRole('combobox', { name: 'Pipeline / DAG id' }),
        'brand-new{Enter}',
      );

      await waitFor(() =>
        expect(mockCreate).toHaveBeenCalledWith({
          provider: 'adf',
          env: 'prod',
          pipeline_or_dag_id: 'brand-new',
          suite_id: 's1',
        }),
      );
    });
  });

  it('toggles a binding enabled state', async () => {
    mockList.mockResolvedValue([BINDING]);
    mockToggle.mockResolvedValue({ ...BINDING, enabled: false });
    const user = setupUser();
    renderPanel();
    await screen.findByText('nightly-load');

    await user.click(screen.getByRole('switch', { name: 'Enable nightly-load' }));

    await waitFor(() => expect(mockToggle).toHaveBeenCalledWith('b1', false));
  });

  // ── #1186: ambiguous-orchestration-URL advisory warning ──────────────────

  it('surfaces a #1186 ambiguous-URL warning after creating a binding', async () => {
    mockList.mockResolvedValue([]);
    mockCreate.mockResolvedValue({
      ...BINDING,
      warnings: [
        {
          code: 'ambiguous_orchestration_url',
          message: 'This adf connection shares its resource with the qa connection.',
          other_envs: ['qa'],
        },
      ],
    });
    const user = setupUser();
    renderPanel();
    await screen.findByText(/No triggers/);

    await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
    await user.type(screen.getByRole('combobox', { name: 'Pipeline / DAG id' }), 'nightly-load');
    await selectOption(user, 'PROD', { index: 2, by: 'text' });
    await user.click(screen.getByRole('button', { name: 'Add' }));

    expect(
      await screen.findByText('This adf connection shares its resource with the qa connection.'),
    ).toBeInTheDocument();
  });

  it('shows no warning toast when create returns none', async () => {
    mockList.mockResolvedValue([]);
    mockCreate.mockResolvedValue(BINDING); // warnings: []
    const user = setupUser();
    renderPanel();
    await screen.findByText(/No triggers/);

    await selectOption(user, 'Azure Data Factory', { index: 0, by: 'text' });
    await user.type(screen.getByRole('combobox', { name: 'Pipeline / DAG id' }), 'nightly-load');
    await selectOption(user, 'PROD', { index: 2, by: 'text' });
    await user.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalled());
    expect(screen.queryByText(/ambiguous/i)).not.toBeInTheDocument();
  });

  it('surfaces a #1186 warning after re-enabling a binding', async () => {
    mockList.mockResolvedValue([{ ...BINDING, enabled: false }]);
    mockToggle.mockResolvedValue({
      ...BINDING,
      enabled: true,
      warnings: [
        {
          code: 'ambiguous_orchestration_url',
          message: 'Re-enabling this binding is now ambiguous across envs.',
          other_envs: ['dev'],
        },
      ],
    });
    const user = setupUser();
    renderPanel();
    await screen.findByText('nightly-load');

    await user.click(screen.getByRole('switch', { name: 'Enable nightly-load' }));

    expect(
      await screen.findByText('Re-enabling this binding is now ambiguous across envs.'),
    ).toBeInTheDocument();
  });

  it('removes a binding', async () => {
    mockList.mockResolvedValue([BINDING]);
    mockDelete.mockResolvedValue();
    const user = setupUser();
    renderPanel();
    await screen.findByText('nightly-load');

    await user.click(screen.getByRole('button', { name: 'Remove nightly-load' }));

    await waitFor(() => expect(mockDelete).toHaveBeenCalledWith('b1'));
  });

  it('is read-only for a non-editor (no add form, no toggle/remove)', async () => {
    mockList.mockResolvedValue([BINDING]);
    renderPanel({ canManage: false });
    await screen.findByText('nightly-load');

    expect(screen.queryByRole('button', { name: 'Add' })).not.toBeInTheDocument();
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Remove nightly-load' })).not.toBeInTheDocument();
    // The enabled state is shown read-only as a tag.
    expect(screen.getByText('enabled')).toBeInTheDocument();
  });
});

// ── #1199: currently-active env near-miss badge ────────────────────────────

describe('TriggersPanel — env near-miss badge (#1199)', () => {
  it('shows an env-mismatch badge for a binding with a matching near-miss', async () => {
    mockList.mockResolvedValue([BINDING]);
    mockNearMisses.mockResolvedValue([
      {
        provider: 'adf',
        pipeline_or_dag_id: 'nightly-load',
        run_env: 'qa',
        binding_env: 'prod',
        updated_at: '2026-08-08T00:00:00Z',
      },
    ]);
    renderPanel();

    expect(await screen.findByLabelText('Env mismatch near-miss: qa')).toBeInTheDocument();
    // The badge names the env runs are actually landing in — without it a user
    // staring at two badges on one binding can't tell them apart.
    expect(screen.getByText(/env mismatch: QA/)).toBeInTheDocument();
  });

  it('shows no badge when there is no near-miss for any binding', async () => {
    mockList.mockResolvedValue([BINDING]);
    mockNearMisses.mockResolvedValue([]);
    renderPanel();

    await screen.findByText('nightly-load');
    expect(screen.queryByLabelText(/^Env mismatch near-miss/)).not.toBeInTheDocument();
  });

  it('does not badge a binding whose (provider, pipeline_or_dag_id) matches but env does not', async () => {
    // A near-miss for a DIFFERENT binding_env than this exact binding must not false-positive onto
    // it — matching is on the full (provider, pipeline_or_dag_id, binding_env) tuple.
    mockList.mockResolvedValue([BINDING]); // env: 'prod'
    mockNearMisses.mockResolvedValue([
      {
        provider: 'adf',
        pipeline_or_dag_id: 'nightly-load',
        run_env: 'dev',
        binding_env: 'qa', // this binding is 'prod', not 'qa'
        updated_at: '2026-08-08T00:00:00Z',
      },
    ]);
    renderPanel();

    await screen.findByText('nightly-load');
    expect(screen.queryByLabelText(/^Env mismatch near-miss/)).not.toBeInTheDocument();
  });

  it('dates the mismatch instead of asserting it is happening right now', async () => {
    // The row only proves the mismatch was OBSERVED, and it stays inside the 48h recency window for
    // up to two days after the last occurrence.
    const observedAt = '2026-08-08T00:00:00Z';
    mockList.mockResolvedValue([BINDING]);
    mockNearMisses.mockResolvedValue([
      {
        provider: 'adf',
        pipeline_or_dag_id: 'nightly-load',
        run_env: 'qa',
        binding_env: 'prod',
        updated_at: observedAt,
      },
    ]);
    const user = setupUser();
    renderPanel();

    await user.hover(await screen.findByLabelText('Env mismatch near-miss: qa'));

    const tip = await screen.findByRole('tooltip');
    expect(tip).toHaveTextContent(`Last observed ${new Date(observedAt).toLocaleString()}`);
  });

  it('badges EVERY current mismatch on one binding, not just the first', async () => {
    // The #1186 root case this feature exists to catch: two orchestrator connections reporting the
    // same DAG id against two different wrong envs.
    mockList.mockResolvedValue([BINDING]); // env: 'prod'
    mockNearMisses.mockResolvedValue([
      {
        provider: 'adf',
        pipeline_or_dag_id: 'nightly-load',
        run_env: 'qa',
        binding_env: 'prod',
        updated_at: '2026-08-08T00:00:00Z',
      },
      {
        provider: 'adf',
        pipeline_or_dag_id: 'nightly-load',
        run_env: 'uat',
        binding_env: 'prod',
        updated_at: '2026-08-07T00:00:00Z',
      },
    ]);
    renderPanel();

    expect(await screen.findByLabelText('Env mismatch near-miss: qa')).toBeInTheDocument();
    expect(screen.getByLabelText('Env mismatch near-miss: uat')).toBeInTheDocument();
  });

  it('refetches near-misses after a binding is disabled, not just the bindings list', async () => {
    // Disabling the binding resolves its near-miss server-side (the candidate set is re-derived
    // from ENABLED bindings only).
    mockList.mockResolvedValue([BINDING]);
    mockToggle.mockResolvedValue({ ...BINDING, enabled: false });
    mockNearMisses.mockResolvedValue([
      {
        provider: 'adf',
        pipeline_or_dag_id: 'nightly-load',
        run_env: 'qa',
        binding_env: 'prod',
        updated_at: '2026-08-08T00:00:00Z',
      },
    ]);
    const user = setupUser();
    renderPanel();
    await screen.findByLabelText('Env mismatch near-miss: qa');
    // Baseline is read, not asserted as 1 — StrictMode double-invokes the mount
    // effect, and what matters is that the toggle causes a FURTHER fetch.
    const onMount = mockNearMisses.mock.calls.length;

    mockNearMisses.mockResolvedValue([]);
    await user.click(screen.getByRole('switch', { name: 'Enable nightly-load' }));

    await waitFor(() => expect(mockNearMisses.mock.calls.length).toBeGreaterThan(onMount));
    await waitFor(() =>
      expect(screen.queryByLabelText(/^Env mismatch near-miss/)).not.toBeInTheDocument(),
    );
  });

  it('scopes the fetch to this suite rather than pulling the whole workspace', async () => {
    mockList.mockResolvedValue([]);
    renderPanel();
    await screen.findByText(/No triggers/);

    expect(mockNearMisses).toHaveBeenCalledWith('s1');
  });

  // The "near-miss fetch fails without blocking the bindings list" case is covered in its own file
  // (TriggersPanel.nearMissResilience.test.tsx): mixing a rejected `listEnvNearMisses` mock into
  // this file's other renders of the same component trips a vitest/RTL cross-test unhandled-
  // rejection timing false-positive (confirmed via isolated bisection — the exact same test body
  // passes reliably alone and fails only when another test in the same file also renders
  // `TriggersPanel`), unrelated to the component's actual behaviour, which the isolated file
  // proves out.
});

describe('TriggersPanel — suite-on-suite', () => {
  it('offers "Another suite (on success)" with a picker of the other visible suites, no env', async () => {
    mockList.mockResolvedValue([]);
    mockCreate.mockResolvedValue({
      ...BINDING,
      id: 'b2',
      provider: 'suite',
      pipeline_or_dag_id: 's-up',
      env: 'qa',
    });
    const user = setupUser();
    renderPanel();
    await screen.findByText(/No triggers/);

    await selectOption(user, 'Another suite (on success)', { index: 0, by: 'text' });
    // The pipeline id box and the env select make way for the suite picker.
    expect(screen.queryByRole('combobox', { name: 'Pipeline / DAG id' })).toBeNull();
    expect(screen.queryByRole('combobox', { name: 'Env' })).toBeNull();
    await user.click(screen.getByRole('combobox', { name: 'Upstream suite' }));
    // This suite itself is not offered — a suite cannot trigger itself.
    expect(screen.queryByTitle('this suite')).toBeNull();
    await user.click(await screen.findByTitle('orders upstream'));
    await user.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() =>
      expect(mockCreate).toHaveBeenCalledWith({
        provider: 'suite',
        pipeline_or_dag_id: 's-up',
        suite_id: 's1',
      }),
    );
  });

  it('shows a suite binding by the upstream suite name and its derived env', async () => {
    mockList.mockResolvedValue([
      { ...BINDING, id: 'b2', provider: 'suite', pipeline_or_dag_id: 's-up', env: 'qa' },
    ]);
    renderPanel();
    expect(await screen.findByText('orders upstream')).toBeInTheDocument();
    expect(screen.getByText('Another suite (on success)')).toBeInTheDocument();
    expect(screen.getByText('QA')).toBeInTheDocument();
    expect(screen.getByRole('switch', { name: 'Enable orders upstream' })).toBeInTheDocument();
  });

  it("falls back to the suite id when the upstream is outside the user's access", async () => {
    mockSuites.mockResolvedValue([suite('s1', 'this suite')]);
    mockList.mockResolvedValue([
      { ...BINDING, id: 'b2', provider: 'suite', pipeline_or_dag_id: 's-hidden', env: 'qa' },
    ]);
    renderPanel();
    expect(await screen.findByText('s-hidden')).toBeInTheDocument();
  });
});
