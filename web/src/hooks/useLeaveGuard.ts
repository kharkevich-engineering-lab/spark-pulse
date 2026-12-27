import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

/** Warn before an operator walks away from changes that are not saved.
 *
 * The router here is a `BrowserRouter`, which has no blocker, so the two ways a
 * page is left are caught where they happen: closing or reloading the tab
 * (`beforeunload`, which the browser words itself) and following a link to
 * another page (a click on an internal anchor, held back and put to the
 * operator). Back and forward are not caught: the history API gives no moment
 * to ask.
 *
 * Returns the address waiting on an answer, and what to do with it.
 */
export function useLeaveGuard(dirty: boolean) {
  const navigate = useNavigate();
  const [pending, setPending] = useState<string | null>(null);

  useEffect(() => {
    if (!dirty) return;
    const onUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const anchor = (e.target instanceof Element ? e.target.closest("a[href]") : null) as HTMLAnchorElement | null;
      if (!anchor || anchor.target === "_blank" || anchor.hasAttribute("download")) return;
      const url = new URL(anchor.href, window.location.href);
      if (url.origin !== window.location.origin) return;
      // The same page (a hash change) is not leaving it.
      if (url.pathname === window.location.pathname) return;
      e.preventDefault();
      e.stopPropagation();
      setPending(url.pathname + url.search + url.hash);
    };
    window.addEventListener("beforeunload", onUnload);
    // Capture, so the router's own handler never sees the click.
    document.addEventListener("click", onClick, true);
    return () => {
      window.removeEventListener("beforeunload", onUnload);
      document.removeEventListener("click", onClick, true);
    };
  }, [dirty]);

  return {
    pending,
    stay: () => setPending(null),
    leave: () => {
      const to = pending;
      setPending(null);
      if (to) void navigate(to);
    },
  };
}
