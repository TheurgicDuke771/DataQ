import { App as AntApp, Form, InputNumber } from 'antd';
import { render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { getSuiteCadence, type SuiteCadence } from '../../src/api/suites';
import { FreshnessCadenceHint } from '../../src/components/checks/FreshnessCadenceHint';
import { setupUser } from '../support/user';

vi.mock('../../src/api/suites', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/api/suites')>();
  return { ...actual, getSuiteCadence: vi.fn() };
});
const mockCadence = vi.mocked(getSuiteCadence);

const BOUND: SuiteCadence = {
  bound: true,
  provider: 'adf',
  pipeline_or_dag_id: 'daily_orders_load',
  env: 'prod',
  sample_count: 14,
  insufficient_history: false,
  median_gap_hours: 24,
  max_gap_hours: 26,
  suggested_fail_threshold_hours: 32.5,
};

function renderHint() {
  return render(
    <AntApp>
      <Form>
        <Form.Item name="fail_threshold" label="Fail ≥">
          <InputNumber />
        </Form.Item>
        <FreshnessCadenceHint suiteId="s1" />
      </Form>
    </AntApp>,
  );
}

afterEach(() => vi.clearAllMocks());

describe('FreshnessCadenceHint', () => {
  it("states the bound pipeline's cadence and fills the fail threshold it suggests", async () => {
    mockCadence.mockResolvedValue(BOUND);
    const user = setupUser();
    renderHint();

    const hint = await screen.findByTestId('freshness-cadence-hint');
    expect(hint).toHaveTextContent(
      'This suite runs after daily_orders_load (Azure Data Factory, PROD), which lands about every 24 h; its longest gap over 14 runs was 26 h. A fail threshold of 32.5 h allows for that gap.',
    );
    await user.click(screen.getByRole('button', { name: 'Use 32.5 h' }));
    await waitFor(() => expect(screen.getByLabelText('Fail ≥')).toHaveValue('32.5'));
  });

  it('says when the pipeline has too few runs to suggest a threshold', async () => {
    mockCadence.mockResolvedValue({
      ...BOUND,
      sample_count: 2,
      insufficient_history: true,
      median_gap_hours: null,
      max_gap_hours: null,
      suggested_fail_threshold_hours: null,
    });
    renderHint();

    expect(await screen.findByTestId('freshness-cadence-hint')).toHaveTextContent(
      'too few runs yet (2) to suggest a threshold',
    );
    expect(screen.queryByRole('button', { name: /^Use / })).toBeNull();
  });

  it.each([
    ['no pipeline is bound', () => mockCadence.mockResolvedValue({ ...BOUND, bound: false })],
    ['the cadence cannot be read', () => mockCadence.mockRejectedValue(new Error('403'))],
  ])('shows nothing when %s', async (_, arrange) => {
    arrange();
    renderHint();
    await waitFor(() => expect(mockCadence).toHaveBeenCalledWith('s1', expect.any(AbortSignal)));
    await Promise.resolve();
    expect(screen.queryByTestId('freshness-cadence-hint')).toBeNull();
  });
});
