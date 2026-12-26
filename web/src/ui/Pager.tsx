/** Under a list read a page at a time, newest first: which rows these are, and
 *  the way to the newer and the older ones. Draws nothing for a single page. */

import { ChevronLeft, ChevronRight } from "lucide-react";
import { Button } from "./Button";

export interface PagerProps {
  /** Which rows these are: "26–50 of 312". */
  range: string;
  newerLabel: string;
  olderLabel: string;
  /** `null` where there is no such page. */
  onNewer: (() => void) | null;
  onOlder: (() => void) | null;
  /** A page is on its way. */
  busy?: boolean;
}

export function Pager({ range, newerLabel, olderLabel, onNewer, onOlder, busy = false }: PagerProps) {
  if (!onNewer && !onOlder) return null;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="text-[12.5px] text-muted tabular-nums">{range}</span>
      <div className="flex gap-1.5">
        <Button size="sm" onClick={onNewer ?? undefined} disabled={busy || !onNewer}>
          <ChevronLeft size={14} aria-hidden="true" />
          {newerLabel}
        </Button>
        <Button size="sm" onClick={onOlder ?? undefined} disabled={busy || !onOlder}>
          {olderLabel}
          <ChevronRight size={14} aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}

export default Pager;
