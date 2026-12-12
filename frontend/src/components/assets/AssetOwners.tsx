import { TeamOutlined } from '@ant-design/icons';
import { Flex, Typography } from 'antd';

import type { AssetDetail } from '../../api/assets';

/**
 * Who owns the asset, for every reader (ADR 0056 §3): the owner set on it, else the owners of
 * the suites that check it, named only through suites the reader can see. Withheld owned suites
 * are counted, so a partial list never reads as the whole one.
 */
export function AssetOwners({ asset }: { asset: AssetDetail }) {
  const source = asset.owner_source;
  if (source === undefined) return null; // an API predating owners
  const owners = asset.owners ?? [];
  const withheld = asset.restricted_owner_suite_count ?? 0;
  const names = owners.map((o) => o.display_name || o.email).join(', ');
  let text: string;
  if (source === 'none') {
    text = 'No owner recorded';
  } else if (source === 'asset') {
    text = `${names} (set on this asset)`;
  } else {
    const hidden =
      withheld === 0
        ? ''
        : `the owners of ${withheld} suite${withheld === 1 ? '' : 's'} you cannot see`;
    const shown = names ? `${names} (owners of the suites that check it)` : '';
    text = [shown, hidden].filter(Boolean).join(withheld && names ? ', and ' : '');
  }
  return (
    <Flex gap={8} align="center" wrap>
      <TeamOutlined style={{ color: '#8c8c8c' }} aria-hidden />
      <Typography.Text type="secondary">Owned by:</Typography.Text>
      <Typography.Text type={source === 'none' ? 'secondary' : undefined}>{text}</Typography.Text>
    </Flex>
  );
}
