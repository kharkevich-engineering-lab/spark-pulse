/** Calls a Playground panel makes. They belong to the run, not to the panel.
 *
 * `begin()` hands out an AbortController the store holds, so the call goes on
 * when the page is left and its answer is there on coming back; `done(call)`
 * says it has finished, and `stop()` ends every call of the run, which is what
 * the panel's Stop does. Nothing ends a call by leaving.
 */

import { useCallback } from "react";
import { beginCall, endCall, stopCalls } from "@/lib/playgroundStore";

export const wasAborted = (e: unknown): boolean => (e as { name?: string } | null)?.name === "AbortError";

export interface PlaygroundCalls {
  begin: () => AbortController;
  done: (call: AbortController) => void;
  stop: (reason?: string) => void;
}

export function usePlaygroundCalls(run: string): PlaygroundCalls {
  const begin = useCallback(() => beginCall(run), [run]);
  const done = useCallback((call: AbortController) => endCall(run, call), [run]);
  const stop = useCallback((reason?: string) => stopCalls(run, reason), [run]);
  return { begin, done, stop };
}
