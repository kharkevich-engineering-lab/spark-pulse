/** Whether this tab is the one being looked at.
 *
 * An event stream holds one of the six connections a browser allows to one
 * host over HTTP/1.1, for as long as the page is open and across every tab. A
 * few background tabs used all six, and then no tab could make a request. So
 * a stream is held only while its tab is visible.
 */

import { useSyncExternalStore } from "react";

function subscribe(onChange: () => void): () => void {
  document.addEventListener("visibilitychange", onChange);
  return () => document.removeEventListener("visibilitychange", onChange);
}

export function usePageVisible(): boolean {
  return useSyncExternalStore(subscribe, () => document.visibilityState !== "hidden");
}

export default usePageVisible;
