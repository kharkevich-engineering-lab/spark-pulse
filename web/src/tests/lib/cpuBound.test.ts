/** One core at its limit while the GPU waits: said only when every reading of the
 *  last minute agrees, never from a gap. */

import { describe, expect, it } from "vitest";
import { coreIsTheBottleneck } from "@/lib/cpuBound";
import type { NodeUsage, UsageReading } from "@/lib/types";

const reading = (t: number, core: number | null | undefined, gpu: number | null): UsageReading => ({
  t,
  memory_used: null,
  memory_total: null,
  cpu: 5,
  cpu_busiest_core: core,
  gpus: [{ uuid: "u", utilization: gpu, temperature: null, power: null, memory_used: null, memory_total: null }],
});

const usage = (series: UsageReading[]): NodeUsage => ({ id: "n", available: true, reason: null, detail: null, series });
const every10 = (core: number | null, gpu: number | null, from = 0, count = 7) =>
  Array.from({ length: count }, (_, i) => reading(from + i * 10, core, gpu));

describe("coreIsTheBottleneck", () => {
  it("holds when the busiest core is at its limit and the GPU under half used for the minute", () => {
    expect(coreIsTheBottleneck(usage(every10(99, 20)), 62)).toBe(true);
  });

  it("does not hold when the GPU is busy, the core is not at its limit, or one reading breaks it", () => {
    expect(coreIsTheBottleneck(usage(every10(99, 70)), 62)).toBe(false);
    expect(coreIsTheBottleneck(usage(every10(80, 20)), 62)).toBe(false);
    const dip = every10(99, 20);
    dip[3] = reading(30, 40, 20);
    expect(coreIsTheBottleneck(usage(dip), 62)).toBe(false);
  });

  it("only looks at the last minute", () => {
    const series = [...every10(40, 90, 0, 6), ...every10(99, 20, 60, 7)];
    expect(coreIsTheBottleneck(usage(series), 122)).toBe(true);
  });

  it("is not a yes from a reading that is missing", () => {
    expect(coreIsTheBottleneck(usage(every10(null, 20)), 62)).toBe(false);
    expect(coreIsTheBottleneck(usage(every10(99, null)), 62)).toBe(false);
    const noCpu = every10(99, 20).map((r) => ({ ...r, cpu_busiest_core: undefined }));
    expect(coreIsTheBottleneck(usage(noCpu), 62)).toBe(false);
    const noGpu = every10(99, 20).map((r) => ({ ...r, gpus: [] }));
    expect(coreIsTheBottleneck(usage(noGpu), 62)).toBe(false);
  });

  it("needs most of a minute of readings, and a node that is being read", () => {
    expect(coreIsTheBottleneck(usage(every10(99, 20, 0, 3)), 22)).toBe(false);
    expect(coreIsTheBottleneck(usage(every10(99, 20)), 62 + 40)).toBe(false);
    expect(coreIsTheBottleneck(undefined, 0)).toBe(false);
    expect(coreIsTheBottleneck(usage([]), 0)).toBe(false);
  });
});
