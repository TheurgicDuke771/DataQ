import { CheckCircleOutlined, ExclamationCircleOutlined } from '@ant-design/icons';
import { Flex, Tag, Typography } from 'antd';

import type { ChannelDelivery } from '../../api/notificationChannels';
import { formatTimestamp } from '../results/resultsFormat';

const LABELS: Record<ChannelDelivery['state'], string> = {
  failed: 'Last delivery failed',
  delivered: 'Delivered',
  never_attempted: 'Never attempted',
  skipped: 'No delivery yet',
};

/** A channel's last-delivery standing as text, never colour alone. `compact` shows only a failure
 *  (for inline use beside a channel name); the full form adds the reason and when. */
export function DeliveryState({
  delivery,
  compact = false,
}: {
  delivery: ChannelDelivery | undefined;
  compact?: boolean;
}) {
  if (!delivery) return null;
  const failed = delivery.state === 'failed';
  if (compact && !failed) return null;
  const tag = (
    <Tag
      color={failed ? 'error' : delivery.state === 'delivered' ? 'success' : 'default'}
      icon={
        failed ? (
          <ExclamationCircleOutlined aria-hidden />
        ) : delivery.state === 'delivered' ? (
          <CheckCircleOutlined aria-hidden />
        ) : undefined
      }
    >
      {LABELS[delivery.state]}
    </Tag>
  );
  if (compact) return tag;
  return (
    <Flex vertical gap={2}>
      {tag}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {detail(delivery)}
      </Typography.Text>
    </Flex>
  );
}

function detail(delivery: ChannelDelivery): string {
  if (delivery.state === 'never_attempted') {
    return 'No alert has been due here yet, so it has not been shown to work.';
  }
  if (delivery.state === 'failed') {
    const suites =
      delivery.scope === 'workspace' && delivery.failed_suite_count > 0
        ? ` For ${delivery.failed_suite_count} suite(s).`
        : '';
    const status = delivery.last_failure_http_status
      ? ` (HTTP ${delivery.last_failure_http_status})`
      : '';
    return `${formatTimestamp(delivery.last_failed_at)}${status}: ${
      delivery.last_failure_reason_text ?? 'no reason was recorded.'
    }${suites} The next run of the same failure retries it.`;
  }
  if (delivery.state === 'delivered') {
    return `Last delivered ${formatTimestamp(delivery.last_delivered_at)}.`;
  }
  return `Nothing has been delivered here; last considered ${formatTimestamp(delivery.last_attempted_at)}.`;
}
