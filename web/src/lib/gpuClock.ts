/** What a GPU clock limit does to the clock the node reads. The driver reports
 *  no locked clock, so whether a limit is in effect is judged from the graphics
 *  clock under load, never from the limit that was asked for. */

import type { GPUStats } from "@/lib/types";

/** The GPU is busy enough that its clock sits at the top of what it is allowed. */
export const LOAD_PERCENT = 30;
/** Above the limit by more than this, the limit is not holding. */
export const SLACK_MHZ = 50;

/** The limit is offered to a GB10 only: the figures it rests on are its own. */
export function isGb10(gpus: GPUStats[]): boolean {
  return gpus.some((g) => /GB10/i.test(g.name || g.gpu));
}

export type ClockEffect =
  | { kind: "none" }
  | { kind: "wait" }
  | { kind: "in"; mhz: number }
  | { kind: "not"; mhz: number };

/** `wait` until there is a load to read it under; `in` when the clock is at or
 *  below the limit plus the slack, `not` when it is above. */
export function clockEffect(limitMhz: number, gpu: GPUStats | undefined): ClockEffect {
  if (!limitMhz) return { kind: "none" };
  const clock = gpu?.graphics_clock_mhz;
  const busy = gpu?.utilization;
  if (clock == null || busy == null || busy < LOAD_PERCENT) return { kind: "wait" };
  return clock > limitMhz + SLACK_MHZ ? { kind: "not", mhz: clock } : { kind: "in", mhz: clock };
}
