import { type CardProps } from 'antd';
import { Card } from '../shared/Card';
import type { KeyboardEvent } from 'react';

/** A card that picks something: a button to the keyboard and to assistive tech, a card to the eye. */
export function PickerCard({
  onPick,
  className,
  ...props
}: Omit<CardProps, 'onClick' | 'onKeyDown' | 'role' | 'tabIndex'> & { onPick: () => void }) {
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      onPick();
    }
  };
  return (
    <Card
      hoverable
      {...props}
      className={['dq-card--interactive', className].filter(Boolean).join(' ')}
      role="button"
      tabIndex={0}
      onClick={onPick}
      onKeyDown={onKeyDown}
    />
  );
}
