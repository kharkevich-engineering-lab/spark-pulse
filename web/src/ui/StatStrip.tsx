/** The figures a page opens with, as one strip across it.
 *
 * Cells share the width and wrap on a narrow screen; the hairlines between
 * them are each cell's own left and top borders, pulled one pixel out of the
 * frame, so a wrapped row never leaves a hole.
 */

import { cn } from "@/lib/utils";
import { useTip } from "./Tooltip";

/** The type of a reading in a cell. */
export const READING = "font-mono text-[18px] leading-snug tabular-nums";

export function StatStrip({ children, ...rest }: { children: React.ReactNode; "data-testid"?: string }) {
  return (
    <div className="overflow-hidden rounded-md border border-line bg-surface" data-testid={rest["data-testid"]}>
      <div className="-ml-px -mt-px flex flex-wrap">{children}</div>
    </div>
  );
}

const WIDTH = {
  normal: "flex-[1_1_120px]",
  /** A reading with a line of detail under it. */
  roomy: "flex-[1.6_1_200px]",
  /** A bar, or a list. */
  wide: "flex-[2_1_280px]",
} as const;

export interface StatProps {
  label: string;
  width?: keyof typeof WIDTH;
  children: React.ReactNode;
  "data-testid"?: string;
  /** What the reading is and where it comes from, shown on hover of its label. */
  tip?: string | null;
}

/** One cell: a small label over a reading. */
export function Stat({ label, width = "normal", children, tip, ...rest }: StatProps) {
  const explained = useTip(tip);
  return (
    <div data-testid={rest["data-testid"]} className={cn("min-w-0 border-l border-t border-line px-4 py-3", WIDTH[width])}>
      <p className="mb-1 w-fit text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted" {...explained.props}>
        {label}
      </p>
      {explained.bubble}
      {children}
    </div>
  );
}

export default StatStrip;
