/** The top of a page about one thing: where it lives, what it is, what to do.
 *
 * A run, a node: things with enough to say that a panel beside the list
 * became a second scrolling column inside a scrolling page. They get a page of
 * their own instead — the back link names the list it came from, so the way
 * back is a click and the browser's Back does the same.
 *
 * Inside the shell on a wide screen the header is the top bar (`ShellHeader`):
 * the back link becomes a breadcrumb before the title — "Runs / qwen-27b" —
 * the actions and the search box close the row, and the subtitle, which can
 * be two lines of chips and an endpoint, sits under the bar in the page.
 */

import { Link } from "react-router-dom";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { cn } from "@/lib/utils";
import { SHELL_ROW, useDocumentTitle, useShellHeader } from "./ShellHeader";

export interface DetailHeaderProps {
  /** The list this thing belongs to. */
  backTo: string;
  backLabel: string;
  title: React.ReactNode;
  /** Beside the title: a status badge. */
  badge?: React.ReactNode;
  /** Under the title: an address, an endpoint. One line. */
  subtitle?: React.ReactNode;
  /** Buttons, right-aligned. */
  actions?: React.ReactNode;
  className?: string;
}

export function DetailHeader({ backTo, backLabel, title, badge, subtitle, actions, className }: DetailHeaderProps) {
  const search = useShellHeader();
  useDocumentTitle(title);

  if (search) {
    return (
      <>
        <div className={cn(SHELL_ROW, subtitle ? "mb-3" : undefined, className)}>
          <div className="flex min-w-0 flex-1 items-center gap-x-1.5">
            <Link
              to={backTo}
              className="shrink-0 rounded-sm text-[14px] font-medium text-muted no-underline hover:text-text hover:no-underline"
            >
              {backLabel}
            </Link>
            <ChevronRight size={14} aria-hidden="true" className="shrink-0 text-muted" />
            <h1
              className="min-w-0 truncate text-[18px] font-bold leading-tight tracking-[-0.02em]"
              title={typeof title === "string" ? title : undefined}
            >
              {title}
            </h1>
            {badge && <div className="ml-1.5 shrink-0">{badge}</div>}
          </div>
          {search}
          {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
        </div>
        {subtitle && <div className="mb-5 min-w-0 text-[13px] text-muted">{subtitle}</div>}
      </>
    );
  }

  return (
    <div className={cn("mb-4 border-b border-line pb-3", className)}>
      <Link
        to={backTo}
        className="mb-2 inline-flex items-center gap-1 text-[12.5px] text-muted hover:text-text"
      >
        <ChevronLeft size={14} aria-hidden="true" />
        {backLabel}
      </Link>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        {/* The basis sends the buttons to a row of their own on a phone, rather
            than squeezing the title and its chips into what they leave. */}
        <div className="min-w-0 flex-[1_1_280px]">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1">
            <h1 className="min-w-0 break-words text-[20px] font-bold leading-tight tracking-[-0.02em]">{title}</h1>
            {badge}
          </div>
          {subtitle && <div className="mt-1 min-w-0 text-[13px] text-muted">{subtitle}</div>}
        </div>
        {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
      </div>
    </div>
  );
}

export default DetailHeader;
