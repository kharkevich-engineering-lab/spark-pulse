import { describe, expect, it } from "vitest";
import { clockEffect, isGb10, LOAD_PERCENT, SLACK_MHZ } from "@/lib/gpuClock";
import type { GPUStats } from "@/lib/types";

const gpu = (over: Partial<GPUStats> = {}): GPUStats =>
  ({ index: 0, gpu: "0", uuid: "g", name: "NVIDIA GB10", utilization: 90, graphics_clock_mhz: 2200, ...over }) as GPUStats;

describe("isGb10", () => {
  it("is only a GB10", () => {
    expect(isGb10([gpu()])).toBe(true);
    expect(isGb10([gpu({ name: "", gpu: "GB10" })])).toBe(true);
    expect(isGb10([gpu({ name: "NVIDIA GeForce RTX 3060" })])).toBe(false);
    expect(isGb10([])).toBe(false);
  });
});

describe("clockEffect", () => {
  it("says nothing with no limit", () => {
    expect(clockEffect(0, gpu())).toEqual({ kind: "none" });
  });

  it("waits for a load, and for a clock to read", () => {
    expect(clockEffect(2200, gpu({ utilization: LOAD_PERCENT - 1 }))).toEqual({ kind: "wait" });
    expect(clockEffect(2200, gpu({ utilization: null }))).toEqual({ kind: "wait" });
    expect(clockEffect(2200, gpu({ graphics_clock_mhz: null }))).toEqual({ kind: "wait" });
    expect(clockEffect(2200, undefined)).toEqual({ kind: "wait" });
  });

  it("is in effect up to the limit and the slack above it", () => {
    expect(clockEffect(2200, gpu({ graphics_clock_mhz: 2200 }))).toEqual({ kind: "in", mhz: 2200 });
    expect(clockEffect(2200, gpu({ graphics_clock_mhz: 2200 + SLACK_MHZ }))).toEqual({ kind: "in", mhz: 2250 });
  });

  it("is not in effect when the clock is above that under load", () => {
    expect(clockEffect(2200, gpu({ graphics_clock_mhz: 2200 + SLACK_MHZ + 1 }))).toEqual({ kind: "not", mhz: 2251 });
  });
});
