/** Calls a Playground panel makes, all ended when the panel goes.
 *
 * `begin()` hands out an AbortController that is aborted when the panel
 * unmounts (leaving the page, or choosing another run, which remounts the
 * panel), so the connection closes, the server closes the engine's, and a late
 * answer never lands under another run.
 */

import { useCallback, useEffect, useRef } from "react";

export const wasAborted = (e: unknown): boolean => (e as { name?: string } | null)?.name === "AbortError";

export function usePlaygroundCalls(): () => AbortController {
  const live = useRef(new Set<AbortController>());
  useEffect(() => {
    const calls = live.current;
    return () => {
      calls.forEach((c) => c.abort());
      calls.clear();
    };
  }, []);
  return useCallback(() => {
    const controller = new AbortController();
    live.current.add(controller);
    return controller;
  }, []);
}
