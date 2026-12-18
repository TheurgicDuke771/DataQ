import { ConfigProvider, Dropdown as AntDropdown, type DropdownProps } from 'antd';
import { useContext, useRef } from 'react';

/** antd's Dropdown, giving focus back to its trigger when a menu item is picked. antd leaves
 *  focus on the picked item, which hides with its menu: a dialog that item opens then has no
 *  opener to return focus to, and it falls to `<body>`. ESLint rejects importing `Dropdown`
 *  from antd directly. */
export function Dropdown({ onOpenChange, ...props }: DropdownProps) {
  const { getPrefixCls } = useContext(ConfigProvider.ConfigContext);
  const triggerClass = `.${getPrefixCls('dropdown')}-trigger`;
  const trigger = useRef<HTMLElement | null>(null);
  return (
    <AntDropdown
      {...props}
      onOpenChange={(open, info) => {
        if (open) {
          // Only a focused trigger: a menu opened by hover leaves focus wherever it was.
          trigger.current = document.activeElement?.closest<HTMLElement>(triggerClass) ?? null;
        } else if (info.source === 'menu' && trigger.current?.isConnected) {
          // Before the picked item's own work renders, so a dialog it opens records the trigger.
          trigger.current.focus();
        }
        onOpenChange?.(open, info);
      }}
    />
  );
}
