/** A panel's state that is kept: `useState`, held by the Playground's store.
 *
 * By run and by name, so it is there when the panel is shown again, and the
 * setter writes to the store, not to the panel: a request that finishes after
 * its panel has gone still lands its answer.
 */

import { useCallback, useRef, useSyncExternalStore } from "react";
import { readKept, watchKept, writeKept } from "@/lib/playgroundStore";

export function useKept<T>(run: string, name: string, initial: T | (() => T)): [T, (next: T | ((was: T) => T)) => void] {
  // One value for the life of the panel: a new `[]` each render is a new snapshot each time.
  const first = useRef<{ value: T } | null>(null);
  if (!first.current) first.current = { value: typeof initial === "function" ? (initial as () => T)() : initial };
  const start = first.current.value;
  const value = useSyncExternalStore(
    useCallback((fn: () => void) => watchKept(run, name, fn), [run, name]),
    () => readKept(run, name, start),
  );
  const set = useCallback((next: T | ((was: T) => T)) => writeKept(run, name, next, start), [run, name, start]);
  return [value, set];
}
