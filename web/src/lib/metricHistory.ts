/** The windows a chart can be read over, and how a stored point is drawn.
 *
 * Up to an hour the control plane answers with the readings themselves. Beyond
 * it, or when a restart lost part of the hour, it answers with points: each the
 * mean of its step, with the low and the peak of the same shape beside it. */

import type { HealthSample } from "@/components/HealthHistoryChart";

/** The longest window made of the readings themselves, in seconds. */
export const LIVE_WINDOW = 3600;

/** What the reader can pick, in seconds. */
export const RANGES = [900, LIVE_WINDOW, 6 * 3600, 86_400, 7 * 86_400, 30 * 86_400] as const;

/** How long to wait before asking again: a point of a minute or more changes
 *  slowly, and the whole window is read each time. */
export function pollMs(step: number | null, live: number): number {
  return step === null ? live : Math.max(60, step / 2) * 1000;
}

/** A reading, or a point with the low and the peak of what it stands for. */
export interface Ranged<T> {
  t: number;
  low?: T;
  peak?: T;
}

/** One figure of each reading as the chart's samples. A reading that does not
 *  have the figure gives no sample. */
export function chartPoints<T extends Ranged<T>>(
  readings: T[],
  pick: (r: T) => number | null | undefined,
  scale = 1,
): HealthSample[] {
  return readings.flatMap((r) => {
    const value = pick(r);
    if (value == null) return [];
    const sample: HealthSample = { t: r.t * 1000, value: value * scale };
    const low = r.low && pick(r.low);
    const high = r.peak && pick(r.peak);
    return low == null || high == null ? [sample] : [{ ...sample, low: low * scale, high: high * scale }];
  });
}
