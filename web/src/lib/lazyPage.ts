import { lazy, type ComponentType, type LazyExoticComponent } from "react";

/** Set once a failed chunk has cost a reload; cleared by the next chunk that loads. */
const RELOADED_KEY = "spark-pulse-chunk-reload";

/** A page loaded on demand, that survives an upgrade underneath an open tab.
 *
 * Every build names its chunks by content hash, so a tab opened before an
 * upgrade asks for files the new server no longer has and gets a 404. That is
 * the one failure every upgrade produces. The page is reloaded once, which
 * fetches the new index and the new names; if the same failure comes back the
 * error is thrown for the error boundary to show, because a reload that does
 * not help must not become a loop. The guard lives in `sessionStorage`, which
 * is per tab and survives the reload. Without storage there is no guard, so
 * there is no reload.
 */
export function lazyPage<T extends ComponentType<any>>(
  load: () => Promise<{ default: T }>,
): LazyExoticComponent<T> {
  return lazy(() =>
    load().then(
      (module) => {
        try {
          sessionStorage.removeItem(RELOADED_KEY);
        } catch {
          // No storage: nothing to clear.
        }
        return module;
      },
      (error: unknown) => {
        try {
          if (sessionStorage.getItem(RELOADED_KEY) === null) {
            sessionStorage.setItem(RELOADED_KEY, "1");
            window.location.reload();
            // The page is going away; nothing should render in the meantime.
            return new Promise<never>(() => {});
          }
        } catch {
          // Cannot guard against a loop, so do not reload.
        }
        throw error;
      },
    ),
  );
}
