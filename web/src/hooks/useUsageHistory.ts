/** What every node's GPU and memory did, kept up to date while the page is open.
 *
 * Of live readings this loads the window once and then asks for the difference;
 * a window of stored points is read whole, at the pace its points change. A hidden tab asks for nothing and catches up when it is
 * shown. A missed poll keeps what was there.
 */

import { useEffect, useRef, useState } from "react";
import { fetchUsageHistory } from "@/lib/api";
import { pollMs } from "@/lib/metricHistory";
import { usePageVisible } from "@/hooks/usePageVisible";
import type { NodeUsage, UsageHistory } from "@/lib/types";

export const POLL_MS = 10_000;

/** A slow node's answer is recorded late, under the time it was asked: each
 *  poll reaches back this many seconds so that reading is not missed. */
const OVERLAP_SECONDS = 60;

/** Fold a newer answer into the one held, and drop what left the window. */
export function mergeUsage(held: UsageHistory, next: UsageHistory, windowSeconds: number): UsageHistory {
  const before = new Map(held.nodes.map((n) => [n.id, n.series]));
  const floor = next.now - windowSeconds;
  return {
    ...next,
    nodes: next.nodes.map((node) => {
      const old = before.get(node.id) ?? [];
      const have = new Set(old.map((r) => r.t));
      const series = [...old, ...node.series.filter((r) => !have.has(r.t))];
      return { ...node, series: series.filter((r) => r.t >= floor).sort((a, b) => a.t - b.t) };
    }),
  };
}

export interface UseUsageHistoryResult {
  nodes: Map<string, NodeUsage>;
  /** The control plane's clock at the last answer, in epoch seconds. */
  now: number;
  error: string | null;
}

const NOTHING: UseUsageHistoryResult = { nodes: new Map(), now: 0, error: null };

export function useUsageHistory(windowSeconds: number, nodeId?: string): UseUsageHistoryResult {
  const [result, setResult] = useState<UseUsageHistoryResult>(NOTHING);
  const held = useRef<{ key: string; history: UsageHistory } | null>(null);
  const visible = usePageVisible();
  const key = `${windowSeconds}|${nodeId ?? ""}`;

  useEffect(() => {
    if (!visible) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    if (held.current?.key !== key) {
      held.current = null;
      setResult(NOTHING);
    }
    const load = async (): Promise<void> => {
      const prev = held.current?.history;
      const live = prev?.step_seconds === null ? prev : undefined;
      const since = live && live.now - OVERLAP_SECONDS;
      const next = await fetchUsageHistory(windowSeconds, nodeId, since);
      if (!alive) return;
      if (live && live.started_at !== next.started_at) {
        // The control plane restarted: what is held is not this window's.
        held.current = null;
        return load();
      }
      const history = live ? mergeUsage(live, next, windowSeconds) : next;
      held.current = { key, history };
      setResult({ nodes: new Map(history.nodes.map((n) => [n.id, n])), now: history.now, error: null });
    };
    // One at a time: the next is due only when this one has answered.
    const tick = () =>
      load()
        .catch((e: unknown) => {
          if (alive) setResult((r) => ({ ...r, error: e instanceof Error ? e.message : String(e) }));
        })
        .finally(() => {
          if (alive) timer = setTimeout(tick, pollMs(held.current?.history.step_seconds ?? null, POLL_MS));
        });
    void tick();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [visible, key, windowSeconds, nodeId]);

  return result;
}

export default useUsageHistory;
