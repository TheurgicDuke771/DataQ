import { Flex, Typography } from 'antd';
import type { ReactNode } from 'react';

/** A card title with a one-line purpose under it. The subtitle wraps: antd's card head is
 *  `nowrap`, which clipped it at phone widths. */
export function PanelTitle({ title, children }: { title: ReactNode; children: ReactNode }) {
  return (
    <Flex vertical gap={2}>
      <Typography.Text strong>{title}</Typography.Text>
      <Typography.Text
        type="secondary"
        style={{ fontSize: 12, fontWeight: 400, whiteSpace: 'normal' }}
      >
        {children}
      </Typography.Text>
    </Flex>
  );
}
