import { Alert, Button, Form } from 'antd';

import type { ConnectionEnv } from '../../api/connections';
import { envLabel } from '../../api/connections';
import { getSuiteCadence } from '../../api/suites';
import { PROVIDER_LABELS, type TriggerProvider } from '../../api/triggerBindings';
import { useAsyncData } from '../../hooks/useAsyncData';

const hours = (h: number) => `${Number(h.toFixed(1))} h`;

/** Under a freshness check's thresholds: how often the suite's bound pipeline lands, and the
 *  fail threshold that allows for its longest gap. Nothing when no pipeline is bound or the
 *  cadence cannot be read. */
export function FreshnessCadenceHint({ suiteId }: { suiteId: string }) {
  const form = Form.useFormInstance();
  const { state } = useAsyncData((signal) => getSuiteCadence(suiteId, signal));
  if (state.status !== 'ok' || !state.data.bound) return null;
  const c = state.data;
  const provider = PROVIDER_LABELS[c.provider as TriggerProvider] ?? c.provider;
  const pipeline = `${c.pipeline_or_dag_id} (${provider}, ${envLabel(c.env as ConnectionEnv)})`;
  const suggested = c.suggested_fail_threshold_hours;

  if (c.insufficient_history || suggested === null || c.median_gap_hours === null) {
    return (
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        data-testid="freshness-cadence-hint"
        title={`This suite runs after ${pipeline}, which has too few runs yet (${c.sample_count}) to suggest a threshold.`}
      />
    );
  }
  return (
    <Alert
      type="info"
      showIcon
      style={{ marginBottom: 16 }}
      data-testid="freshness-cadence-hint"
      title={`This suite runs after ${pipeline}, which lands about every ${hours(c.median_gap_hours)}; its longest gap over ${c.sample_count} runs was ${hours(c.max_gap_hours ?? c.median_gap_hours)}. A fail threshold of ${hours(suggested)} allows for that gap.`}
      action={
        <Button
          size="small"
          onClick={() => {
            form.setFieldValue('fail_threshold', suggested);
            void form.validateFields(['warn_threshold', 'fail_threshold', 'critical_threshold']);
          }}
        >
          Use {hours(suggested)}
        </Button>
      }
    />
  );
}
