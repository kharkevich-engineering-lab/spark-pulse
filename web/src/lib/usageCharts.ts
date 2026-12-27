/** A node's usage window as the series the charts draw.
 *
 * A figure the device never reported has no series: a GB10 has no memory of its
 * own and a Mac no temperature, and neither gets an empty chart.
 */

import { carried } from "@/lib/fabricLinks";
import type { Translator } from "@/lib/i18n";
import type { HealthSeries } from "@/components/HealthHistoryChart";
import type { NodeUsage, UsageReading } from "@/lib/types";

type T = Translator["t"];

const GB = 1024;

function points(series: UsageReading[], pick: (r: UsageReading) => number | null | undefined) {
  return series.flatMap((r) => {
    const value = pick(r);
    return value == null ? [] : [{ t: r.t * 1000, value }];
  });
}

/** The memory axis reaches all there is, so a half-full pool is drawn half full. */
function memory(
  label: string,
  series: UsageReading[],
  until: number,
  pick: (r: UsageReading) => { memory_used: number | null; memory_total: number | null } | undefined,
): HealthSeries {
  const inGb = (mb: number | null | undefined) => (mb == null ? null : mb / GB);
  const total = Math.max(0, ...series.map((r) => pick(r)?.memory_total ?? 0));
  return { label, unit: " GB", max: total / GB, until, samples: points(series, (r) => inGb(pick(r)?.memory_used)) };
}

export interface UsageGroup {
  /** The GPU's UUID, or null for the node itself. */
  gpu: string | null;
  series: HealthSeries[];
}

/** One group per GPU. The node's own memory joins the only GPU's row, and has a
 *  row of its own beside several. */
export function usageCharts(usage: NodeUsage, now: number, t: T): UsageGroup[] {
  const { series } = usage;
  const until = now * 1000;
  const uuids = [...new Set(series.flatMap((r) => r.gpus.map((g) => g.uuid)))];
  const groups: UsageGroup[] = uuids.map((uuid) => {
    const of = (r: UsageReading) => r.gpus.find((g) => g.uuid === uuid);
    return {
      gpu: uuid,
      series: [
        { label: t("monitoring.gpuUtilization"), unit: "%", max: 100, until, samples: points(series, (r) => of(r)?.utilization) },
        { label: t("monitoring.temperature"), unit: "°C", max: 100, until, samples: points(series, (r) => of(r)?.temperature) },
        { label: t("nodesPage.power"), unit: " W", until, samples: points(series, (r) => of(r)?.power) },
        memory(t("nodesPage.gpuMemory"), series, until, of),
      ],
    };
  });
  const own = memory(t("nodesPage.memory"), series, until, (r) => r);
  const cpu = cpuSeries(usage, now, t);
  const hottest = { label: t("nodesPage.hottestSensor"), unit: "°C", until, samples: points(series, (r) => r.hottest_sensor) };
  if (groups.length === 1) groups[0].series.push(own, ...cpu, hottest);
  else groups.push({ gpu: null, series: [own, ...cpu, hottest] });
  return groups
    .map((g) => ({ ...g, series: g.series.filter((s) => s.samples.length > 0) }))
    .filter((g) => g.series.length > 0);
}

/** How busy the node's CPUs were: all the cores together, and the busiest one.
 *  The second is the one that finds an engine held up by a single thread. */
export function cpuSeries(usage: NodeUsage, now: number, t: T): HealthSeries[] {
  return [
    { label: t("nodesPage.cpuUse"), unit: "%", max: 100, until: now * 1000, samples: points(usage.series, (r) => r.cpu) },
    { label: t("nodesPage.cpuBusiestCoreSeries"), unit: "%", max: 100, until: now * 1000, samples: points(usage.series, (r) => r.cpu_busiest_core) },
  ];
}

/** The one line a node's card has room for: how busy its busiest GPU was. */
export function gpuUseSeries(usage: NodeUsage, now: number, t: T): HealthSeries {
  return {
    label: t("monitoring.gpuUtilization"),
    unit: "%",
    max: 100,
    until: now * 1000,
    samples: points(usage.series, (r) => {
      const used = r.gpus.flatMap((g) => (g.utilization == null ? [] : [g.utilization]));
      return used.length > 0 ? Math.max(...used) : null;
    }),
  };
}

/** What the node sent and received over its RoCE ports, all of them together. */
export function fabricSeries(usage: NodeUsage, now: number, t: T): HealthSeries[] {
  const total = (way: "tx" | "rx") =>
    points(usage.series, (r) =>
      r.fabric?.length ? carried(new Map(r.fabric.map((p) => [p.netdev, p])), r.fabric.map((p) => p.netdev), way) : null,
    );
  const unit = ` ${t("fabric.gbpsUnit")}`;
  return [
    { label: t("fabric.sent"), unit, until: now * 1000, samples: total("tx") },
    { label: t("fabric.received"), unit, until: now * 1000, samples: total("rx") },
  ].filter((s) => s.samples.length > 0);
}
