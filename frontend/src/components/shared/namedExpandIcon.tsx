import type { TableProps } from 'antd';
import { createContext, useContext, type ComponentProps, type ReactNode } from 'react';

type ExpandIconProps = ComponentProps<
  NonNullable<NonNullable<TableProps<unknown>['components']>['ExpandIcon']>
>;

const RowName = createContext<(record: never) => string>(() => 'this row');

/** Names the expand controls of the table inside it after their rows. */
export function ExpandRowNames<T>({
  nameOf,
  children,
}: {
  nameOf: (record: T) => string;
  children: ReactNode;
}) {
  return (
    <RowName.Provider value={nameOf as (record: never) => string}>{children}</RowName.Provider>
  );
}

/**
 * A table's expand control named after its row ("Details for order_id not null"), not antd's
 * "Expand row" on every row. Pass it as `components={{ ExpandIcon: NamedExpandIcon }}` inside
 * `ExpandRowNames`. One component for every table, so a re-render never remounts the button
 * (and drops its focus). The name stays the same open or shut; `aria-expanded` says which.
 */
export function NamedExpandIcon(props: ExpandIconProps) {
  const nameOf = useContext(RowName) as (record: unknown) => string;
  const { prefixCls, expanded, expandable, onClick } = props;
  const icon = `${prefixCls}-row-expand-icon`;
  if (!expandable) return <span className={`${icon} ${icon}-spaced`} />;
  return (
    <button
      type="button"
      className={`${icon} ${icon}-${expanded ? 'expanded' : 'collapsed'}`}
      aria-label={
        props.type === 'row' ? `Details for ${nameOf(props.record)}` : 'Details for every row'
      }
      aria-expanded={expanded}
      onClick={onClick}
    />
  );
}
