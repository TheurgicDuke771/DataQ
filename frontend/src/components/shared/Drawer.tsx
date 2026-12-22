import { Drawer as AntDrawer, type DrawerProps } from 'antd';
import { useId } from 'react';

/** antd's Drawer with focus inside its dialog once it has opened. antd focuses the drawer's
 *  outer wrapper, which sits outside the `role="dialog"` element, so a screen reader announces
 *  no dialog. Use it for every drawer; ESLint rejects importing `Drawer` from antd directly. */
export function Drawer({ afterOpenChange, rootClassName, ...props }: DrawerProps) {
  const marker = `dq-drawer-${useId().replace(/[^\w-]/g, '')}`;
  return (
    <AntDrawer
      {...props}
      rootClassName={rootClassName ? `${rootClassName} ${marker}` : marker}
      afterOpenChange={(open) => {
        if (open) focusDialog(marker);
        afterOpenChange?.(open);
      }}
    />
  );
}

/** Focus the drawer's dialog, unless the drawer's content has already put focus inside it. */
function focusDialog(marker: string) {
  const dialog = document.querySelector<HTMLElement>(`.${marker} [role="dialog"]`);
  if (!dialog || dialog.contains(document.activeElement)) return;
  if (!dialog.hasAttribute('tabindex')) dialog.setAttribute('tabindex', '-1');
  dialog.focus({ preventScroll: true });
}
