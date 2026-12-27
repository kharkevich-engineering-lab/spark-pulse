/** What a chat benchmark can be asked, in terms of what the tool takes.
 *
 * Each preset is a set of the tool's own parameters (prompt sizes `pp`, reply
 * sizes `tg`, context before the prompt `depth`, parallel users `concurrency`,
 * `runs`), so what a preset says it answers is what is sent. Nothing here is
 * read by the mock alone.
 */

import type { BenchmarkResult, Deployment } from "@/lib/types";

export interface ChatParams {
  pp: number[];
  tg: number[];
  depth: number[];
  concurrency: number[];
  runs: number;
}

export type PresetId = "quick" | "users" | "context";
export const PRESETS: readonly PresetId[] = ["quick", "users", "context"];

const BASE = { pp: [512], tg: [128], runs: 2 } as const;

/** Context sizes a long-context preset tries, before the run's own limit cuts them. */
const DEPTHS = [0, 4096, 16384, 65536];

/** The run's context limit, when its recipe states one. */
export function contextLimitOf(run: Pick<Deployment, "params">): number | null {
  const limit = Number(run.params?.max_model_len);
  return Number.isFinite(limit) && limit > 0 ? limit : null;
}

/** A preset's parameters, or `null` when it cannot be sized for this run: a
 *  long-context test needs to know how long a context the run accepts. */
export function presetParams(id: PresetId, contextLimit: number | null): ChatParams | null {
  if (id === "quick") return { ...BASE, pp: [...BASE.pp], tg: [...BASE.tg], depth: [0], concurrency: [1] };
  if (id === "users") return { ...BASE, pp: [...BASE.pp], tg: [...BASE.tg], depth: [0], concurrency: [1, 2, 4, 8] };
  if (contextLimit === null) return null;
  const room = DEPTHS.filter((d) => d + BASE.pp[0] + BASE.tg[0] <= contextLimit);
  if (room.length < 2) return null;
  return { ...BASE, pp: [...BASE.pp], tg: [...BASE.tg], depth: room, concurrency: [1] };
}

/** Whole numbers above zero from "1, 4, 8", or `null` when it is not that. */
export function parseList(text: string): number[] | null {
  const parts = text.split(",").map((part) => part.trim());
  if (parts.length === 0 || parts.some((part) => !/^\d+$/.test(part) || Number(part) < 1)) return null;
  return parts.map(Number);
}

/** The list as text for a field. */
export const listText = (values: number[]): string => values.join(", ");

/** How long a set of parameters takes, judged by an earlier benchmark of the
 *  same recipe: reading each prompt at the speed it read one, and writing each
 *  reply at the speed it wrote for one user. Users are taken to share that
 *  speed, which is the slowest they can do, so this is a ceiling. `null` when
 *  there is no earlier figure to judge by. */
export function estimateSeconds(params: ChatParams, previous: BenchmarkResult | undefined): number | null {
  const view = previous?.view;
  if (!view || view.state !== "measured" || view.kind !== "chat") return null;
  const speed = view.headline?.value;
  const read = view.figures.find((f) => f.key === "prefill_tps")?.value;
  if (!speed || !read || view.headline?.condition.users !== 1) return null;
  let seconds = 0;
  for (const depth of params.depth)
    for (const pp of params.pp)
      for (const tg of params.tg)
        for (const users of params.concurrency)
          seconds += (params.runs + 1) * (((depth + pp) * users) / read + (tg * users) / speed);
  return Math.max(10, Math.ceil(seconds / 10) * 10);
}

/** An estimate in the words it deserves: seconds under a minute, else whole minutes, rounded up. */
export function estimateText(seconds: number): string {
  return seconds < 60 ? `${seconds} s` : `${Math.ceil(seconds / 60)} min`;
}
