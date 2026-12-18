import { Dropdown as AntDropdown, type DropdownProps } from 'antd';
import { cloneElement, isValidElement, useCallback, useRef, useState, type Ref } from 'react';

/** The DOM node behind a ref value: an element, or a component handle (antd's Tooltip) that
 *  exposes one as `nativeElement`. */
function domNode(value: unknown): HTMLElement | null {
  if (value instanceof HTMLElement) return value;
  const native = (value as { nativeElement?: unknown } | null)?.nativeElement;
  return native instanceof HTMLElement ? native : null;
}

function assignRef(ref: Ref<unknown> | undefined, value: unknown) {
  if (typeof ref === 'function') ref(value);
  else if (ref) (ref as { current: unknown }).current = value;
}

/** antd's Dropdown, giving focus back to its trigger when a menu item is picked. antd leaves
 *  focus on the picked item, which hides with its menu: a dialog that item opens then has no
 *  opener to return focus to, and it falls to `<body>`. ESLint rejects importing `Dropdown`
 *  from antd directly. */
export function Dropdown({ children, onOpenChange, ...props }: DropdownProps) {
  const [node, setNodeState] = useState<HTMLElement | null>(null);
  const trigger = useRef<HTMLElement | null>(null);
  const child = isValidElement<{ ref?: Ref<unknown> }>(children) ? children : null;
  const childRef = child?.props.ref;
  const setNode = useCallback(
    (value: unknown) => {
      setNodeState(domNode(value));
      assignRef(childRef, value);
    },
    [childRef],
  );

  return (
    <AntDropdown
      {...props}
      onOpenChange={(open, info) => {
        if (open) {
          // Only this menu's own trigger, focused: a menu opened by hover leaves focus where it was.
          const active = document.activeElement;
          trigger.current = active instanceof HTMLElement && node?.contains(active) ? active : null;
        } else if (info.source === 'menu' && trigger.current?.isConnected) {
          // Before the picked item's own work renders, so a dialog it opens records the trigger.
          trigger.current.focus();
        }
        onOpenChange?.(open, info);
      }}
    >
      {child ? cloneElement(child, { ref: setNode }) : children}
    </AntDropdown>
  );
}
