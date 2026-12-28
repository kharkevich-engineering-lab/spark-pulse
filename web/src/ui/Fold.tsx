/** What opens under a line: advanced settings, a chat's options, a list too
 *  long to show at once. One look for all of them. It keeps its own state
 *  unless the caller passes `open`. */

import { useState } from "react";
import { ChevronDown } from "lucide-react";
import { cn } from "@/lib/utils";

export interface FoldProps {
  id?: string;
  title: React.ReactNode;
  /** A small badge after the title. */
  note?: React.ReactNode;
  open?: boolean;
  onToggle?: () => void;
  /** Held open: a search or a refused value is inside. */
  disabled?: boolean;
  children: React.ReactNode;
}

export function Fold({ id, title, note, open: held, onToggle, disabled, children }: FoldProps) {
  const [own, setOwn] = useState(false);
  const open = held ?? own;
  return (
    <div>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={onToggle ?? (() => setOwn(!open))}
        disabled={disabled}
        className="flex w-full items-center gap-1.5 text-left text-[13.5px] font-medium text-muted transition-colors hover:text-text disabled:cursor-default disabled:hover:text-muted"
      >
        <ChevronDown size={16} aria-hidden="true" className={cn("shrink-0 transition-transform", !open && "-rotate-90")} />
        {title}
        {note && <span className="ml-1 rounded-full bg-blue/15 px-2 py-0.5 text-[12px] font-normal text-text">{note}</span>}
      </button>
      {open && (
        <div id={id} className="mt-3">
          {children}
        </div>
      )}
    </div>
  );
}

export default Fold;
