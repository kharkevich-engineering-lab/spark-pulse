/** The one row at the top of a page: what it is, what to do, and the search.
 *
 * The shell used to draw a bar holding only the command palette, and the page
 * drew its title row under it: two rules and 110px before the first row of
 * data, with the page's actions scrolling away under a bar that had room for
 * them. Now the page header *is* the bar. On a wide screen the shell hands its
 * search box down through this context, the page's header puts it at the end
 * of its own row, and the row sticks to the top as the page scrolls, so the
 * title and the primary action stay in reach.
 *
 * A header says it is there (`register`), and the shell draws its own bar
 * only when none is — a page still loading, or a phone, where the bar carries
 * the brand and the menu and the page header sits in the page as before.
 *
 * The header stays inside the page's own markup rather than being portalled
 * into the shell, so "the heading inside this run's page" is still a question
 * a test or a screen reader can ask of that page.
 */

import { createContext, useContext, useEffect, useLayoutEffect, type ReactNode } from "react";

export interface ShellHeaderSlot {
  /** The shell's search box, for the end of the header row. */
  search: ReactNode;
  /** Say a header is on screen; the returned function says it has gone. */
  register: () => () => void;
}

export const ShellHeaderContext = createContext<ShellHeaderSlot | null>(null);

/** The header row's look when it is the top bar: full-bleed, sticky, frosted. */
export const SHELL_ROW =
  "sticky top-0 z-40 -mx-6 -mt-5 mb-5 flex h-14 shrink-0 items-center gap-3 px-6 " +
  "border-b border-line bg-[color-mix(in_srgb,var(--bg)_86%,transparent)] backdrop-blur-[18px]";

const PRODUCT = "Spark Pulse";

/** The search box to draw at the end of the row, or null where the shell keeps its own bar.
 *
 * Registers before paint, so the shell's bar and this row never show together.
 */
export function useShellHeader(): ReactNode {
  const slot = useContext(ShellHeaderContext);
  useLayoutEffect(() => slot?.register(), [slot]);
  return slot?.search ?? null;
}

/** Name the browser tab after the page: "Runs · Spark Pulse", not "Spark Pulse" on every tab. */
export function useDocumentTitle(title: ReactNode): void {
  const text = typeof title === "string" ? title.replace(/\.$/, "").trim() : "";
  useEffect(() => {
    if (text) document.title = `${text} · ${PRODUCT}`;
  }, [text]);
}
