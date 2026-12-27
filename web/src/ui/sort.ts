/** Sorting a table by a click on a column's title.
 *
 * One click sorts up, the next down, the third puts the rows back in the order
 * the page gave them. Numbers compare as numbers, dates as dates, text with
 * `localeCompare` and numeric collation (so "item 10" follows "item 9"), and a
 * row with no value — null, undefined, an empty string or a dash — stays at
 * the bottom whichever way the column runs. The state lives in the page, like
 * a filter: it is not written to the address or kept between visits.
 */

import { useMemo, useState } from "react";

export type SortValue = number | string | Date | boolean | null | undefined;
export type SortDir = "asc" | "desc";
export interface SortState {
  key: string;
  dir: SortDir;
}

function missing(v: SortValue): boolean {
  return v === null || v === undefined || v === "" || v === "—" || (typeof v === "number" && Number.isNaN(v));
}

function compare(a: SortValue, b: SortValue): number {
  if (a instanceof Date || b instanceof Date) return +new Date(a as Date) - +new Date(b as Date);
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "boolean" && typeof b === "boolean") return Number(a) - Number(b);
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
}

/** `rows` sorted by `value`, missing values last in either direction. Stable. Pure. */
export function sortRows<T>(rows: readonly T[], value: (row: T) => SortValue, dir: SortDir): T[] {
  const sign = dir === "asc" ? 1 : -1;
  return rows
    .map((row, index) => ({ row, index, v: value(row) }))
    .sort((x, y) => {
      const mx = missing(x.v);
      const my = missing(y.v);
      if (mx || my) return mx === my ? x.index - y.index : mx ? 1 : -1;
      return sign * compare(x.v, y.v) || x.index - y.index;
    })
    .map((e) => e.row);
}

/** The next state after a click on `key`: up, down, then none. Pure. */
export function nextSort(current: SortState | null, key: string): SortState | null {
  if (!current || current.key !== key) return { key, dir: "asc" };
  return current.dir === "asc" ? { key, dir: "desc" } : null;
}

export interface SortProps {
  sortDir: SortDir | null;
  onSort: () => void;
}

/** Sorted rows and the props a sortable `<Th>` takes, for the columns in `columns`. */
export function useSort<T>(rows: readonly T[], columns: Record<string, (row: T) => SortValue>) {
  const [sort, setSort] = useState<SortState | null>(null);
  const value = sort ? columns[sort.key] : undefined;
  const sorted = useMemo(
    () => (sort && value ? sortRows(rows, value, sort.dir) : (rows as T[])),
    // `columns` is rebuilt each render; the key and direction are what change the order.
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `columns` is rebuilt each render; the key and direction are what change the order
    [rows, sort?.key, sort?.dir],
  );
  const sortable = (key: string): SortProps => ({
    sortDir: sort?.key === key ? sort.dir : null,
    onSort: () => setSort((s) => nextSort(s, key)),
  });
  return { sorted, sortable, sort };
}
