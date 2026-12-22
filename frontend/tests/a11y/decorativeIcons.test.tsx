// Icons are decoration unless named: a control's accessible name is its own text, not the
// icon's file name ("plus New channel", "dashboard Dashboard").
import { render, screen } from '@testing-library/react';
import { Button, Menu } from 'antd';
import { describe, expect, it } from 'vitest';

import * as icons from '../../src/components/shared/icons';
import {
  DashboardOutlined,
  InfoCircleOutlined,
  PlusOutlined,
} from '../../src/components/shared/icons';

describe('shared icons', () => {
  it('leave a button named by its text alone', () => {
    render(<Button icon={<PlusOutlined />}>New channel</Button>);
    expect(screen.getByRole('button').getAttribute('aria-hidden')).toBeNull();
    expect(screen.getByRole('button', { name: 'New channel' })).toBeTruthy();
  });

  it('leave a menu item named by its label alone', () => {
    render(<Menu items={[{ key: 'd', icon: <DashboardOutlined />, label: 'Dashboard' }]} />);
    expect(screen.getByRole('menuitem', { name: 'Dashboard' })).toBeTruthy();
  });

  it('keep an icon that is given a name', () => {
    render(<InfoCircleOutlined aria-label="What the model sees" />);
    expect(screen.getByRole('img', { name: 'What the model sees' })).toBeTruthy();
  });

  it('hide every icon the module exports', () => {
    for (const [name, Icon] of Object.entries(icons)) {
      const { container, unmount } = render(<Icon />);
      expect(container.firstElementChild?.getAttribute('aria-hidden'), name).toBe('true');
      unmount();
    }
  });
});
