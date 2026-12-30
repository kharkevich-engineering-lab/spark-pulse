/** One window of a node's or a run's readings, read again while it is shown.
 *
 * A failed read keeps what was there. A hidden tab asks for nothing and catches
 * up when it is shown. `read` is given what is held, so that it can ask for the
 * difference only; `key` names what is being read, and a new one starts over. */

import { useEffect, useRef, useState } from "react";
import { usePageVisible } from "@/hooks/usePageVisible";
import { pollMs } from "@/lib/metricHistory";

export interface MetricWindow<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
}

export function useMetricWindow<T extends { step_seconds: number | null }>(
  key: string,
  read: (held: T | null) => Promise<T | null>,
  livePollMs: number,
): MetricWindow<T> {
  const [state, setState] = useState<MetricWindow<T> & { key: string }>({ key, data: null, loading: true, error: null });
  const held = useRef<{ key: string; data: T | null }>({ key, data: null });
  const latestRead = useRef(read);
  latestRead.current = read;
  const visible = usePageVisible();

  useEffect(() => {
    if (!visible) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    if (held.current.key !== key) held.current = { key, data: null };
    // One at a time: the next is due only when this one has answered.
    const tick = () =>
      latestRead
        .current(held.current.data)
        .then((data) => {
          if (!alive) return;
          held.current = { key, data };
          setState({ key, data, loading: false, error: null });
        })
        .catch((e: unknown) => {
          if (!alive) return;
          const error = e instanceof Error ? e.message : String(e);
          setState({ key, data: held.current.data, loading: false, error });
        })
        .finally(() => {
          if (alive) timer = setTimeout(tick, pollMs(held.current.data?.step_seconds ?? null, livePollMs));
        });
    void tick();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [key, visible, livePollMs]);

  // The answer to the last question is not the answer to this one.
  return state.key === key ? state : { data: null, loading: true, error: null };
}

export default useMetricWindow;
