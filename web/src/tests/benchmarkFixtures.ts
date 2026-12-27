/** A benchmark as the API sends it: the stored record and the server's view. */

import type { BenchmarkResult, BenchmarkView } from "@/lib/types";

const TOKENS = { unit: "tok/s", direction: "higher", group: "speed" } as const;

/** A measured chat benchmark: 45.2 tok/s for one user, the first word in 0.4 s. */
export const MEASURED_VIEW: BenchmarkView = {
  kind: "chat",
  state: "measured",
  engine: "vllm",
  nodes: 1,
  model: "Qwen/Qwen3-8B",
  headline: {
    key: "single_user_tps",
    value: 45.2,
    ...TOKENS,
    beside: [{ key: "first_token_seconds", value: 0.4, unit: "s", direction: "lower", group: "wait" }],
    condition: { users: 1, context_tokens: 512 },
  },
  figures: [
    { key: "single_user_tps", value: 45.2, ...TOKENS },
    { key: "best_total_tps", value: 120.5, ...TOKENS, users: 4 },
    { key: "first_token_seconds", value: 0.4, unit: "s", direction: "lower", group: "wait" },
    { key: "prefill_tps", value: 2100, ...TOKENS },
    { key: "gpu_power_mean_w", value: 61.5, unit: "W", direction: "neutral", group: "node" },
  ],
  change: null,
  reason: null,
  progress: null,
};

export function benchmark(over: Partial<Omit<BenchmarkResult, "view">> & { view?: Partial<BenchmarkView> } = {}): BenchmarkResult {
  const { view, ...rest } = over;
  return {
    benchmark_id: "b1",
    deployment_id: "solo",
    recipe_id: "qwen3-8b",
    recipe_name: "Qwen3 8B",
    baseline_id: null,
    status: "completed",
    started_at: "2026-01-02T00:00:00+00:00",
    completed_at: "2026-01-02T00:01:00+00:00",
    params: {},
    results: { kind: "chat", engine: "vllm", node_count: 1 },
    ...rest,
    view: { ...MEASURED_VIEW, ...view },
  };
}

type Over = Partial<Omit<BenchmarkResult, "view">> & { view?: Partial<BenchmarkView> };

/** One still being measured, a third of the way. */
export const measuring = ({ view, ...over }: Over = {}) =>
  benchmark({
    status: "running",
    results: null,
    completed_at: null,
    ...over,
    view: { state: "measuring", headline: null, figures: [], progress: { done: 4, total: 12 }, ...view },
  });

/** One that failed, with the engine's words. */
export const failed = (reason = "HTTP 400: nope", { view, ...over }: Over = {}) =>
  benchmark({
    status: "error",
    results: { error: reason },
    ...over,
    view: { state: "failed", headline: null, figures: [], reason, ...view },
  });

/** One that finished and measured nothing. */
export const measuredNothing = ({ view, ...over }: Over = {}) =>
  benchmark({ ...over, view: { state: "nothing", headline: null, figures: [], ...view } });
