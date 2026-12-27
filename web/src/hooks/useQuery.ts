import { useState, useEffect, useCallback, useRef } from "react";

export interface UseQueryResult<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  /** Resolves once the request is settled: `true` if fresh data landed,
   *  `false` if it failed or was superseded. A caller that saves and then
   *  re-reads can wait for it, and know whether what it holds is the new answer. */
  refetch: () => Promise<boolean>;
}

/** One request in flight per fetcher, however many hooks asked for it.
 *
 *  A page that reads `/api/nodes` in three components made three requests at
 *  mount. The entry exists only while the request does — nothing is kept
 *  after it settles, so there is no cache to go stale — and only a hook's
 *  first read joins it: a `refetch` is asked precisely because something
 *  changed, and an answer begun before the change would be the old one.
 *  The request is cancelled over the network only when every hook that joined
 *  has gone, not when the first of them unmounts. */
interface Shared {
  promise: Promise<unknown>;
  controller: AbortController;
  subscribers: number;
}
const inflight = new Map<unknown, Shared>();

/** An answer several components hold is one object. Sorting or pushing onto it
 *  in place would reorder it under all of them, so outside production it is
 *  frozen and the one that does it throws where the mistake is made. */
function freezeShared<T>(value: T): T {
  if (import.meta.env.PROD || value === null || typeof value !== "object" || Object.isFrozen(value)) return value;
  for (const inner of Object.values(value as object)) freezeShared(inner);
  return Object.freeze(value);
}

function join<T>(fetcher: (signal?: AbortSignal) => Promise<T>, signal: AbortSignal): Promise<T> {
  let entry = inflight.get(fetcher);
  if (!entry) {
    const controller = new AbortController();
    const created: Shared = { promise: Promise.resolve(), controller, subscribers: 0 };
    created.promise = fetcher(controller.signal).then(freezeShared).finally(() => {
      if (inflight.get(fetcher) === created) inflight.delete(fetcher);
    });
    inflight.set(fetcher, created);
    entry = created;
  }
  const shared = entry;
  shared.subscribers += 1;
  signal.addEventListener("abort", () => {
    shared.subscribers -= 1;
    if (shared.subscribers <= 0) {
      // Abandoned: nobody joins a request that has been cancelled.
      if (inflight.get(fetcher) === shared) inflight.delete(fetcher);
      shared.controller.abort();
    }
  });
  return shared.promise as Promise<T>;
}

/** A fetcher may ignore the signal entirely — most just resolve a promise —
 *  but one that forwards it to `fetch` gets a request that is actually
 *  cancelled over the network, not merely a response the hook throws away. */
export function useQuery<T>(fetcher: (signal?: AbortSignal) => Promise<T>): UseQueryResult<T> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const hasDataRef = useRef(false);

  const load = useCallback((shared: boolean): Promise<boolean> => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const signal = controller.signal;
    if (!hasDataRef.current) setLoading(true);
    setError(null);
    return (shared ? join(fetcher, signal) : fetcher(signal)).then((res) => {
      if (!signal.aborted) {
        setData(res);
        hasDataRef.current = true;
        setLoading(false);
      }
      return !signal.aborted;
    }).catch((e) => {
      if (!signal.aborted && e.name !== "AbortError") {
        setError(e.message);
        setLoading(false);
      }
      return false;
    });
  }, [fetcher]);
  const refetch = useCallback(() => load(false), [load]);

  useEffect(() => {
    void load(true);
    // Abandon an in-flight request rather than let it land — and try to set
    // state — on a hook nothing is reading any more.
    return () => abortRef.current?.abort();
  }, [load]);

  return { data, loading, error, refetch };
}
