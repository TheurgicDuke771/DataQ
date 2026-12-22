// A table's expand controls are named after their rows, and keep focus when a row opens.
import { render, screen } from '@testing-library/react';
import { Table } from 'antd';
import { describe, expect, it } from 'vitest';

import { ExpandRowNames, NamedExpandIcon } from '../../src/components/shared/namedExpandIcon';
import { setupUser } from '../support/user';

type Row = { id: string; name: string };
const ROWS: Row[] = [
  { id: 'a', name: 'order_id not null' },
  { id: 'b', name: 'amount positive' },
];

function Checks() {
  return (
    <ExpandRowNames<Row> nameOf={(row) => row.name}>
      <Table<Row>
        rowKey="id"
        dataSource={ROWS}
        columns={[{ title: 'Check', dataIndex: 'name' }]}
        pagination={false}
        components={{ ExpandIcon: NamedExpandIcon }}
        expandable={{ expandedRowRender: (row) => <p>About {row.name}</p> }}
      />
    </ExpandRowNames>
  );
}

describe('NamedExpandIcon', () => {
  it('names each row its own expand control', () => {
    render(<Checks />);
    expect(screen.getByRole('button', { name: 'Details for order_id not null' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Details for amount positive' })).toBeTruthy();
  });

  it('keeps its name and focus when the row opens, and says it is open', async () => {
    const user = setupUser();
    render(<Checks />);
    const button = screen.getByRole('button', { name: 'Details for amount positive' });
    expect(button).toHaveAttribute('aria-expanded', 'false');
    await user.click(button);
    expect(await screen.findByText('About amount positive')).toBeTruthy();
    const after = screen.getByRole('button', { name: 'Details for amount positive' });
    expect(after).toHaveAttribute('aria-expanded', 'true');
    expect(after).toBe(button);
    expect(document.activeElement).toBe(button);
  });
});
