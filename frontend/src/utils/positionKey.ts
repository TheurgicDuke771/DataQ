/** A Table `rowKey` for rows with no identity of their own: each row's position in `rows`,
 *  after `prefix`. antd deprecates reading the position from `rowKey`'s second argument. */
export function positionKey<T>(rows: readonly T[], prefix = ''): (row: T) => string {
  const keys = new Map<T, string>();
  rows.forEach((row, i) => {
    if (!keys.has(row)) keys.set(row, `${prefix}${i}`);
  });
  return (row) => keys.get(row) ?? '';
}
