/** What the NVML sensor reads about each GPU: clocks against their maxima, the
 *  performance state, why the clocks are held down, ECC, the driver.
 *
 * Every row is there only when the device answered for it. A GB10 has no
 * memory clock, no ECC and no meaningful PCIe link, and `nvidia-smi` reads
 * none of this at all — a row for any of those would read "0 MHz", which says
 * the GPU is stopped rather than that nobody measured. A throttle reason is a
 * chip only when it is a fault (the server's `throttle_faults`): `idle` is a
 * GPU with nothing to do, and never a chip or a finding.
 */

import { Gauge } from "lucide-react";
import { useI18n, type Translator } from "@/lib/i18n";
import { formatMb } from "@/lib/memoryLayout";
import { cn } from "@/lib/utils";
import type { GPUStats, GpuThrottleFault, NodeFinding, NodeStats } from "@/lib/types";
import { InfoTip, KeyValues, Section } from "@/ui";

/** A literal map, so each key is visible to the i18n lint. */
const FAULT_LABEL: Record<GpuThrottleFault, string> = {
  power_cap: "nodeGpu.fault.powerCap",
  thermal: "nodeGpu.fault.thermal",
  power_brake: "nodeGpu.fault.powerBrake",
  hw_slowdown: "nodeGpu.fault.hwSlowdown",
};

/** The kinds this build names; a Set, so an inherited key is never one. */
const KNOWN_FAULTS: ReadonlySet<string> = new Set(Object.keys(FAULT_LABEL));

function faultsOf(gpu: GPUStats): GpuThrottleFault[] {
  return (gpu.throttle_faults ?? []).filter((f): f is GpuThrottleFault => KNOWN_FAULTS.has(f));
}

/** A GPU's name, with its index when the node has more than one. */
function gpuLabel(gpu: GPUStats, many: boolean): string {
  const name = gpu.name || gpu.gpu;
  return many ? `${name} #${gpu.index}` : name;
}

function lowerAfterFirst(text: string, index: number): string {
  return index === 0 ? text : text.charAt(0).toLowerCase() + text.slice(1);
}

/** A finding per throttled GPU, for the node's Findings list. Derived from the
 *  live reading, so it goes away on the poll that no longer reports it. Holding
 *  at the power cap is what a GPU under inference load does, so a power cap on
 *  its own is information; thermal, a power brake or a hardware slowdown is a
 *  warning. */
export function gpuThrottleFindings(stats: NodeStats | undefined, t: Translator["t"]): NodeFinding[] {
  if (!stats?.reachable) return [];
  const many = stats.gpu.length > 1;
  return stats.gpu.flatMap((gpu) => {
    const faults = faultsOf(gpu);
    if (faults.length === 0) return [];
    return [
      {
        code: `gpu-throttled-${gpu.index}`,
        severity: faults.some((f) => f !== "power_cap") ? ("warning" as const) : ("info" as const),
        summary: t("nodeGpu.finding", {
          gpu: gpuLabel(gpu, many),
          // Read as one sentence: only the first starts with a capital.
          reasons: faults.map((f, i) => lowerAfterFirst(t(FAULT_LABEL[f]), i)).join(", "),
        }),
        remedy: "",
        node_ids: [stats.id],
      },
    ];
  });
}

/** Clock against its maximum: the figure, and a thin bar when the maximum is known. */
function Clock({ current, max }: { current: number; max: number | null | undefined }) {
  const { t } = useI18n();
  const pct = max ? Math.max(0, Math.min(100, (current / max) * 100)) : null;
  return (
    <div className="space-y-1">
      <span className="font-mono tabular-nums">
        {max ? t("nodeGpu.clockOf", { current, max }) : t("nodeGpu.clock", { current })}
      </span>
      {pct !== null && (
        <div className="h-1 max-w-[220px] overflow-hidden rounded-full bg-bg2">
          <div className="h-full rounded-full bg-primary" style={{ width: `${pct}%` }} />
        </div>
      )}
    </div>
  );
}

type LimitControl = (limitMb: number) => React.ReactNode;

function rows(gpu: GPUStats, t: Translator["t"], limit?: LimitControl): [React.ReactNode, React.ReactNode][] {
  const out: [React.ReactNode, React.ReactNode][] = [];
  const clocks: [string, number | null | undefined, number | null | undefined][] = [
    ["nodeGpu.graphicsClock", gpu.graphics_clock_mhz, gpu.graphics_clock_max_mhz],
    ["nodeGpu.smClock", gpu.sm_clock_mhz, gpu.sm_clock_max_mhz],
    ["nodeGpu.videoClock", gpu.video_clock_mhz, gpu.video_clock_max_mhz],
    ["nodeGpu.memClock", gpu.mem_clock_mhz, gpu.mem_clock_max_mhz],
  ];
  for (const [key, current, max] of clocks) {
    if (current != null) out.push([t(key), <Clock current={current} max={max} />]);
  }
  if (gpu.working_set != null) {
    out.push([
      t("nodeGpu.workingSet"),
      <span className="font-mono tabular-nums">
        {t("nodeGpu.workingSetOf", {
          used: gpu.working_set_used != null ? formatMb(gpu.working_set_used) : "—",
          limit: formatMb(gpu.working_set),
        })}
      </span>,
    ]);
  }
  if (gpu.wired_limit_mb != null) {
    out.push([
      t("nodeGpu.wiredLimit"),
      limit ? (
        limit(gpu.wired_limit_mb)
      ) : gpu.wired_limit_mb > 0 ? (
        <span className="font-mono tabular-nums">{formatMb(gpu.wired_limit_mb)}</span>
      ) : (
        t("nodeGpu.wiredLimitDefault")
      ),
    ]);
  }
  if (gpu.performance_state) {
    out.push([t("nodeGpu.performanceState"), <span className="font-mono">{gpu.performance_state}</span>]);
  }
  if (gpu.ecc_corrected != null || gpu.ecc_uncorrected != null) {
    const uncorrected = gpu.ecc_uncorrected ?? 0;
    out.push([
      t("nodeGpu.ecc"),
      <span className={cn("font-mono tabular-nums", uncorrected > 0 && "text-bad")}>
        {[
          gpu.ecc_corrected != null ? t("nodeGpu.eccCorrected", { count: gpu.ecc_corrected }) : null,
          gpu.ecc_uncorrected != null ? t("nodeGpu.eccUncorrected", { count: gpu.ecc_uncorrected }) : null,
        ]
          .filter(Boolean)
          .join(" · ")}
      </span>,
    ]);
  }
  if (gpu.energy_millijoules != null) {
    out.push([
      t("nodeGpu.energy"),
      <span className="font-mono tabular-nums">{t("nodeGpu.kwh", { value: (gpu.energy_millijoules / 3.6e9).toFixed(1) })}</span>,
    ]);
  }
  if (gpu.pcie_gen != null) {
    out.push([
      t("nodeGpu.pcie"),
      <span className="font-mono">
        {gpu.pcie_width != null
          ? t("nodeGpu.pcieLink", { gen: gpu.pcie_gen, width: gpu.pcie_width })
          : t("nodeGpu.pcieGen", { gen: gpu.pcie_gen })}
      </span>,
    ]);
  }
  if (gpu.driver_version) {
    out.push([
      t("nodeGpu.driver"),
      <span className="font-mono">
        {gpu.cuda_driver_version
          ? t("nodeGpu.driverCuda", { driver: gpu.driver_version, cuda: gpu.cuda_driver_version })
          : gpu.driver_version}
      </span>,
    ]);
  }
  return out;
}

function GpuBlock({ gpu, many, limit }: { gpu: GPUStats; many: boolean; limit?: LimitControl }) {
  const { t } = useI18n();
  const faults = faultsOf(gpu);
  const items = rows(gpu, t, limit);
  return (
    <div className="space-y-2" data-testid={`gpu-block-${gpu.index}`}>
      {(many || faults.length > 0) && (
        <div className="flex flex-wrap items-center gap-1.5">
          {many && <span className="text-[12.5px] font-medium">{gpuLabel(gpu, many)}</span>}
          {faults.map((f) => (
            <span
              key={f}
              data-testid="gpu-throttle-chip"
              className="inline-flex items-center gap-1 rounded-full border border-warn/40 bg-warn/15 px-2 py-0.5 text-xs text-warn"
            >
              <Gauge size={11} />
              {t(FAULT_LABEL[f])}
            </span>
          ))}
        </div>
      )}
      {items.length > 0 ? (
        <KeyValues items={items} />
      ) : (
        <p className="text-[12.5px] text-muted">{t("nodeGpu.nothing")}</p>
      )}
    </div>
  );
}

/** The node's GPU section, or nothing when no GPU reported anything for it:
 *  an nvidia-smi fallback or an older server reads none of these, and a card
 *  holding only a footnote is an empty card. */
export default function NodeGpu({ stats, limit }: { stats: NodeStats; limit?: LimitControl }) {
  const { t } = useI18n();
  if (!stats.reachable) return null;
  if (!stats.gpu.some((gpu) => faultsOf(gpu).length > 0 || rows(gpu, t).length > 0)) return null;
  const source =
    stats.gpu_source === "nvml"
      ? t("nodeGpu.byNvml")
      : stats.gpu_source === "nvidia-smi"
        ? t("nodeGpu.byNvidiaSmi")
        : stats.gpu_source === "iokit"
          ? t("nodeGpu.byIokit")
          : null;
  return (
    <Section title={t("nodeGpu.heading")} data-testid={`node-gpu-${stats.id}`}>
      <div className="space-y-4">
        {stats.gpu.map((gpu) => (
          <GpuBlock key={gpu.uuid || gpu.index} gpu={gpu} many={stats.gpu.length > 1} limit={limit} />
        ))}
        {source && (
          <p className="flex items-center gap-1.5 text-[12px] text-muted" data-testid="gpu-source">
            {source}
            {stats.gpu_source_detail && (
              <InfoTip label={stats.gpu_source === "iokit" ? t("nodeGpu.whyNoClock") : t("nodeGpu.whyNotNvml")}>
                <span className="break-words">{stats.gpu_source_detail}</span>
              </InfoTip>
            )}
          </p>
        )}
      </div>
    </Section>
  );
}
