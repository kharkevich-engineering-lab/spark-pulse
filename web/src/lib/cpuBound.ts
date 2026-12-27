/** Whether one CPU core is what a serving run's node is waiting on.
 *
 * An engine's scheduler, tokenizer and image or video pre-processing often sit
 * on one core. That core at its limit while the GPU waits is a bottleneck that
 * the node's average CPU use hides (one core of twenty is 5%). This says so only
 * when the readings leave no doubt, and it is information, not a finding.
 */

import type { NodeUsage } from "@/lib/types";

/** The busiest core counts as at its limit from here. */
export const CORE_LIMIT_PERCENT = 95;
/** The GPU counts as waiting under here. */
export const GPU_WAITING_PERCENT = 50;
/** How long both must hold, in seconds. */
export const WINDOW_SECONDS = 60;
/** The readings are ten seconds apart: five cover most of the minute. */
const MIN_READINGS = 5;
/** The newest reading may be this old before the node counts as not being read. */
const MAX_AGE_SECONDS = 30;

/** True when, over the last minute, every reading has the busiest core at its
 *  limit and the GPU under half used. A reading without either figure, too few
 *  readings, or a node not read lately is "not known", which is not a yes. */
export function coreIsTheBottleneck(usage: NodeUsage | undefined, now: number): boolean {
  if (!usage || usage.series.length === 0) return false;
  const newest = usage.series[usage.series.length - 1].t;
  if (now - newest > MAX_AGE_SECONDS) return false;
  const window = usage.series.filter((r) => r.t > newest - WINDOW_SECONDS - 1);
  if (window.length < MIN_READINGS) return false;
  if (newest - window[0].t < WINDOW_SECONDS - 15) return false;
  return window.every((r) => {
    const gpu = r.gpus.flatMap((g) => (g.utilization == null ? [] : [g.utilization]));
    return (
      r.cpu_busiest_core != null &&
      r.cpu_busiest_core >= CORE_LIMIT_PERCENT &&
      gpu.length > 0 &&
      Math.max(...gpu) < GPU_WAITING_PERCENT
    );
  });
}
