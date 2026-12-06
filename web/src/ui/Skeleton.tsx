/** What a page will look like, drawn while it loads.
 *
 * A list or a detail page used to open on a 32px spinner in the middle of an
 * empty area, and then the content arrived and pushed everything into place.
 * A skeleton holds the shape the content will take — rows for a table, cards
 * for a catalogue, a strip of figures and two panels for one thing's page — so
 * the page does not jump when the data lands, and the eye is already where
 * the first row will be.
 *
 * It is announced exactly as the spinner was (a `status` named by `label`),
 * and the shapes themselves are hidden from the accessibility tree. Motion is
 * a slow pulse, off under `prefers-reduced-motion`.
 */

import { cn } from "@/lib/utils";

const BLOCK = "rounded-sm bg-[color-mix(in_srgb,var(--text)_7%,transparent)] motion-safe:animate-pulse";

export function SkeletonBlock({ className }: { className?: string }) {
  return <div aria-hidden="true" className={cn(BLOCK, className)} />;
}

export interface SkeletonProps {
  /** Read out, as the spinner's label was: "Loading". */
  label: string;
  /** Rows of a table, cards of a catalogue, or the page about one thing. */
  variant?: "table" | "cards" | "detail";
  /** How many rows or cards. */
  count?: number;
  className?: string;
}

/** The widths a row's cells take, so the rows do not look stamped out. */
const ROW_WIDTHS = ["w-[22%]", "w-[12%]", "w-[14%]", "w-[20%]", "w-[10%]"];

export function Skeleton({ label, variant = "table", count, className }: SkeletonProps) {
  return (
    <div role="status" aria-label={label} className={className}>
      {variant === "table" && (
        <div aria-hidden="true" className="overflow-hidden rounded-md border border-line bg-surface">
          <div className="flex gap-6 border-b border-line px-3 py-3">
            {ROW_WIDTHS.map((w) => (
              <SkeletonBlock key={w} className={cn("h-2.5", w)} />
            ))}
          </div>
          {Array.from({ length: count ?? 6 }, (_, i) => (
            <div key={i} className="flex items-center gap-6 border-b border-line px-3 py-3.5 last:border-b-0">
              {ROW_WIDTHS.map((w, j) => (
                <SkeletonBlock key={j} className={cn("h-3", w, j > 0 && "opacity-70")} />
              ))}
            </div>
          ))}
        </div>
      )}

      {variant === "cards" && (
        <div aria-hidden="true" className="grid grid-cols-1 gap-3 min-[900px]:grid-cols-2">
          {Array.from({ length: count ?? 6 }, (_, i) => (
            <div key={i} className="space-y-3 rounded-md border border-line bg-surface p-5">
              <SkeletonBlock className="h-4 w-[45%]" />
              <SkeletonBlock className="h-3 w-[85%]" />
              <SkeletonBlock className="h-3 w-[60%]" />
              <div className="flex gap-2 pt-1">
                <SkeletonBlock className="h-6 w-20" />
                <SkeletonBlock className="h-6 w-24" />
              </div>
            </div>
          ))}
        </div>
      )}

      {variant === "detail" && (
        <div aria-hidden="true" className="space-y-4">
          <div className="grid grid-cols-2 gap-px overflow-hidden rounded-md border border-line bg-line min-[900px]:grid-cols-4">
            {Array.from({ length: 4 }, (_, i) => (
              <div key={i} className="space-y-3 bg-surface p-5">
                <SkeletonBlock className="h-2.5 w-[40%]" />
                <SkeletonBlock className="h-5 w-[55%]" />
              </div>
            ))}
          </div>
          <div className="grid grid-cols-1 gap-4 min-[900px]:grid-cols-2">
            {Array.from({ length: 2 }, (_, i) => (
              <div key={i} className="space-y-4 rounded-md border border-line bg-surface p-5">
                <SkeletonBlock className="h-4 w-[35%]" />
                <SkeletonBlock className="h-24 w-full" />
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

export default Skeleton;
