/** What one node is doing now, in the pieces its page lays out: a strip of
 *  readings, the history of its GPU and memory, the processes holding the
 *  GPU, and its disks.
 *
 * This was the Monitoring page, then a panel beside the node list, then five
 * tabs — each of which left most of a wide screen empty. It is one page now:
 * the readings are a strip across the top, and everything else sits in rows
 * that share the width.
 */

import { useState } from "react";
import { OctagonX } from "lucide-react";
import { translate, useI18n, type Language } from "@/lib/i18n";
import { killGpuProcess } from "@/lib/api";
import { cn, formatSize } from "@/lib/utils";
import { formatMb, type MemoryLayout } from "@/lib/memoryLayout";
import { AlertModal, ConfirmModal, ErrorLine, IconButton, InfoTip, NodeState, READING, Section, Spinner, Stat, StatStrip, Table, THead, Th, Tr, Td } from "@/ui";
import TidyMemory from "@/components/TidyMemory";
import { HealthHistoryChart } from "@/components/HealthHistoryChart";
import HistoryRange from "@/components/HistoryRange";
import { useUsageHistory } from "@/hooks/useUsageHistory";
import { LIVE_WINDOW } from "@/lib/metricHistory";
import { reasonText } from "@/components/nodes/NodePressure";
import { MemoryBar } from "@/components/overview/NodeCard";
import { usageCharts } from "@/lib/usageCharts";
import type { ClusterNode, GPUProcess, MacPressure, NodeStats, NodeUsage, ThermalState } from "@/lib/types";

function tempTone(c: number | null | undefined): string | undefined {
  if (c == null) return undefined;
  return c > 80 ? "text-bad" : c > 65 ? "text-warn" : undefined;
}

/** A thin usage bar in the token colours: good below 70, warn to 90, bad above. */
export function UsageBar({ percent, className }: { percent: number; className?: string }) {
  const pct = Math.max(0, Math.min(100, percent));
  const tone = pct > 90 ? "bg-bad" : pct > 70 ? "bg-warn" : "bg-good";
  return (
    <div className={cn("h-1.5 overflow-hidden rounded-full bg-bg2", className)}>
      <div className={cn("h-full rounded-full transition-[width] duration-500", tone)} style={{ width: `${pct}%` }} />
    </div>
  );
}

function Labelled({ label, value, percent }: { label: React.ReactNode; value: string; percent: number }) {
  return (
    <div className="space-y-1">
      <div className="flex justify-between gap-3 text-[12.5px]">
        <span className="min-w-0 truncate text-muted">{label}</span>
        <span className="font-mono">{value}</span>
      </div>
      <UsageBar percent={percent} />
    </div>
  );
}

/** Unknown, not idle: a node that did not answer says why, in place of the
 *  readings it could not give. */
export function NodeUnreachable({ stats }: { stats: NodeStats }) {
  const { t } = useI18n();
  return (
    <p className="text-[13px] text-muted" data-testid={`node-live-unreachable-${stats.id}`}>
      {stats.error || t("monitoring.unreachable")}
    </p>
  );
}

/** Literal maps, so each key is visible to the i18n lint. */
const PRESSURE_LABEL: Record<MacPressure["level"], string> = {
  normal: "nodesPage.pressureNormal",
  warning: "nodesPage.pressureWarning",
  critical: "nodesPage.pressureCritical",
  unknown: "nodesPage.pressureUnknown",
};
const PRESSURE_TONE: Record<MacPressure["level"], string> = {
  normal: "",
  warning: "text-warn",
  critical: "text-bad",
  unknown: "text-muted",
};

const THERMAL_LABEL: Record<ThermalState, string> = {
  nominal: "nodesPage.thermalNominal",
  fair: "nodesPage.thermalFair",
  serious: "nodesPage.thermalSerious",
  critical: "nodesPage.thermalCritical",
};
const THERMAL_TONE: Record<ThermalState, string> = {
  nominal: "",
  fair: "",
  serious: "text-warn",
  critical: "text-bad",
};

/** A Mac's GPU idles on a few milliwatts and works on a few watts. */
function formatWatts(watts: number): string {
  return watts < 10 ? watts.toFixed(1) : String(Math.round(watts));
}

/** Several GPUs read as one value each, in order: "12% · 30%". */
function perGpu(stats: NodeStats, pick: (g: NodeStats["gpu"][number]) => string | null): string {
  const values = stats.gpu.map(pick).filter((v): v is string => v !== null);
  return values.length > 0 ? values.join(" · ") : "—";
}

/** Paths that report the same size and the same free space are one disk seen
 *  from several places: one bar, with every path on it. */
export function byDisk(disks: NodeStats["disk"]): { disk: NodeStats["disk"][number]; mounts: string[] }[] {
  const seen = new Map<string, { disk: NodeStats["disk"][number]; mounts: string[] }>();
  for (const disk of disks) {
    const key = `${disk.total}:${disk.free}`;
    const held = seen.get(key);
    if (held) held.mounts.push(disk.mount);
    else seen.set(key, { disk, mounts: [disk.mount] });
  }
  return [...seen.values()];
}

/** Everything the node reports right now, as one strip across the page.
 * A node that did not answer
 * keeps the strip — what the registry knows still holds — and says why in
 * place of its readings. */
export function NodeStatStrip({
  node,
  stats,
  layout,
  loading,
}: {
  node: ClusterNode;
  stats?: NodeStats;
  layout: MemoryLayout | null;
  loading: boolean;
}) {
  const { t } = useI18n();
  const gpus = stats?.reachable ? stats.gpu : [];
  const gpuMemory = gpus.filter((g) => g.memory_supported);
  // A card with memory of its own does not draw from the host's pool, so the
  // shape of that pool says nothing about where its weights land.
  const shape = stats?.reachable && gpuMemory.length === 0 ? stats.memory_shape : null;
  const pressure = stats?.reachable ? stats.mac_pressure : null;
  const thermal = stats?.reachable ? stats.thermal_state : null;
  const hottest = gpus.reduce<number | null>((max, g) => (g.temperature == null ? max : Math.max(max ?? g.temperature, g.temperature)), null);

  return (
    <StatStrip data-testid={`node-strip-${node.id}`}>
        <Stat tip={t("tips.nodeLive.hostMemory")} label={t("nodesPage.memory")} width="wide">
          {!stats ? (
            loading ? <Spinner size="sm" label={t("common.loading")} /> : <p className="text-[13px] text-muted">{t("monitoring.unreachable")}</p>
          ) : !stats.reachable ? (
            <NodeUnreachable stats={stats} />
          ) : layout ? (
            <div className="space-y-1.5">
              <p className="text-[12.5px] text-muted">
                <span className={cn(READING, "text-text")}>{formatMb(layout.usedMb)}</span>{" "}
                {t("nodesPage.usedOf", { total: formatMb(layout.totalMb) })}
              </p>
              <MemoryBar layout={layout} />
              <ul className="flex flex-wrap gap-x-3 gap-y-0.5 text-[12px] text-muted">
                {layout.segments
                  .filter((seg) => seg.kind === "run")
                  .map((seg) => (
                    <li key={seg.id} className="inline-flex items-center gap-1.5">
                      <span className="h-2 w-2 rounded-sm" style={{ background: seg.color }} />
                      {seg.label} <span className="font-mono">{formatMb(seg.mb)}</span>
                    </li>
                  ))}
              </ul>
              {stats.unavailable.length > 0 && (
                <ul className="space-y-0.5 text-[12px] text-warn">
                  {stats.unavailable.map((what) => (
                    <li key={what}>{t("monitoring.couldNotRead", { what })}</li>
                  ))}
                </ul>
              )}
            </div>
          ) : (
            <p className="text-[13px] text-muted">{t("overview.memoryUnknown")}</p>
          )}
        </Stat>
        {gpus.length > 0 && stats && (
          <>
            <Stat tip={t("tips.nodeLive.gpuUtilization")} label={t("monitoring.gpuUtilization")} data-testid={`gpu-${stats.id}-${gpus[0].gpu}`}>
              <p className={READING}>{perGpu(stats, (g) => (g.utilization != null ? `${g.utilization}%` : null))}</p>
              <p className="truncate text-[12px] text-muted">{gpus.map((g) => g.name || g.gpu).join(" · ")}</p>
            </Stat>
            {/* macOS gives a program that is not root a state, not degrees. */}
            {stats.gpu_source === "iokit" ? (
              <Stat tip={t("tips.nodeLive.macThermalState")} label={t("nodesPage.thermalState")} data-testid={`mac-thermal-${node.id}`}>
                <p className={cn(READING, thermal && THERMAL_TONE[thermal])}>{thermal ? t(THERMAL_LABEL[thermal]) : "—"}</p>
              </Stat>
            ) : (
              <Stat tip={t("tips.nodeLive.gpuTemperature")} label={t("monitoring.temperature")}>
                <p className={cn(READING, tempTone(hottest))}>{perGpu(stats, (g) => (g.temperature != null ? `${g.temperature}°C` : null))}</p>
                {/* The GPU's own figure can sit well below the hottest zone. */}
                {stats.hottest_sensor && (
                  <p className="text-[12px] text-muted" title={stats.hottest_sensor.name ?? undefined} data-testid={`hottest-${node.id}`}>
                    {t("nodesPage.hottestSensorValue", { celsius: Math.round(stats.hottest_sensor.celsius) })}
                  </p>
                )}
              </Stat>
            )}
            <Stat tip={t("tips.nodeLive.gpuPowerDraw")} label={stats.gpu_source === "iokit" ? t("nodesPage.gpuPower") : t("nodesPage.power")}>
              <p className={READING}>
                {perGpu(stats, (g) =>
                  g.power_draw != null
                    ? `${formatWatts(g.power_draw)}${g.power_limit != null ? ` / ${Math.round(g.power_limit)}` : ""} W`
                    : null,
                )}
              </p>
            </Stat>
            {gpuMemory.length > 0 && (
              <Stat tip={t("tips.nodeLive.gpuOwnMemory")} label={t("monitoring.memory")}>
                {gpuMemory.map((g) => (
                  <Labelled
                    key={g.uuid || g.gpu}
                    label=""
                    value={`${formatMb(g.memory_used)} / ${formatMb(g.memory_total)}`}
                    percent={g.memory_total > 0 ? (g.memory_used / g.memory_total) * 100 : 0}
                  />
                ))}
              </Stat>
            )}
          </>
        )}
        {pressure && (
          <Stat tip={t("tips.nodeLive.macMemoryPressure")} label={t("nodesPage.memoryPressure")} width="roomy" data-testid={`mac-pressure-${node.id}`}>
            <p className={cn(READING, PRESSURE_TONE[pressure.level])}>{t(PRESSURE_LABEL[pressure.level])}</p>
            <p className="text-[12px] text-muted">
              {t("nodesPage.memoryPressureDetail", {
                wired: formatMb(pressure.wired),
                compressed: formatMb(pressure.compressed),
                swap: pressure.swap_used != null ? formatMb(pressure.swap_used) : "—",
              })}
            </p>
          </Stat>
        )}
        {shape && (
          <Stat tip={t("tips.nodeLive.contiguousFree")} label={t("nodesPage.memoryShape")} width="roomy" data-testid={`memory-shape-${node.id}`}>
            <p className="flex items-center gap-1">
              <span className={cn(READING, shape.fragmented && "text-warn")}>{`${Math.round(shape.contiguous_percent)}%`}</span>
              <InfoTip label={t("nodesPage.memoryShapeAbout")}>
                {t("nodesPage.memoryShapeDetail", {
                  contiguous: formatSize(shape.contiguous_bytes),
                  free: formatSize(shape.free_bytes),
                  largest: formatSize(shape.largest_block_bytes),
                })}
              </InfoTip>
            </p>
            {shape.fragmented && <p className="text-[12px] text-warn">{t("nodesPage.memoryShapeFragmented")}</p>}
            <TidyMemory node={node} />
          </Stat>
        )}
        {/* After the GPU and memory, which are what a run lives on. Unknown (the
            first reading, an older agent) draws nothing rather than 0. */}
        {stats?.reachable && stats.cpu_percent != null && (
          <Stat tip={t("tips.nodeLive.cpuBusy")} label={t("nodesPage.cpu")} data-testid={`cpu-${node.id}`}>
            <p className={READING}>{`${Math.round(stats.cpu_percent)}%`}</p>
            {stats.cpu_busiest_core_percent != null && (
              <p className="text-[12px] text-muted">
                {t("nodesPage.cpuBusiestCore", { percent: Math.round(stats.cpu_busiest_core_percent) })}
              </p>
            )}
          </Stat>
        )}
        {stats?.reachable && gpus.length === 0 && (
          <Stat tip={t("tips.nodeLive.noGpu")} label={t("monitoring.gpuUtilization")}>
            <p className="text-[13px] text-muted">{t("nodesPage.noGpu")}</p>
          </Stat>
        )}
    </StatStrip>
  );
}

/** The node's agent, in a line under its name: what it runs and whether it is
 *  the version this control plane ships. */
export function NodeAgentLine({ node }: { node: ClusterNode }) {
  const { t } = useI18n();
  const runtime = node.agent?.runtime;
  const version = node.agent?.version;
  return (
    <span data-testid={`node-agent-${node.id}`}>
      {version ? (
        <>
          {t("nodesPage.agent")} <span className="font-mono">{version}</span>{" "}
          <span className={cn(node.agent?.current === false && "text-warn")}>
            {node.agent?.current === false
              ? node.agent.updating
                ? t("nodes.agentUpdating")
                : t("nodes.agentStale")
              : t("fleet.agentCurrent")}
          </span>
        </>
      ) : (
        t("nodes.noAgent")
      )}
      {runtime?.name && (
        <span data-testid={`node-runtime-${node.id}`}>
          {" · "}
          {t("nodes.runtime", { name: runtime.name, version: runtime.version })}
          {runtime.rootless && ` · ${t("nodes.rootless")}`}
        </span>
      )}
    </span>
  );
}

interface HistoryProps {
  stats?: NodeStats;
  usage?: NodeUsage;
  now: number;
}

/** The lines of one window. A node that stopped answering keeps its own, with
 *  the silence since shaded. */
function HistoryCharts({ stats, usage, now }: HistoryProps) {
  const { t } = useI18n();
  if (!usage) return <p className="text-[12.5px] text-muted">{t("history.reading")}</p>;
  const groups = usageCharts(usage, now, t);
  const nameOf = (uuid: string) => {
    const gpu = stats?.gpu.find((g) => g.uuid === uuid);
    return gpu ? gpu.name || gpu.gpu : uuid;
  };
  return (
    <div className="space-y-5" data-testid={`node-history-${usage.id}`}>
      {!usage.available && (
        <p className="text-[12.5px] text-muted">
          {/* What a read that failed says is the agent's own sentence. */}
          {usage.reason === "no_data"
            ? usage.detail ?? t("nodesPage.historyEmpty")
            : [reasonText(usage.reason, t), usage.detail].filter(Boolean).join(": ")}
        </p>
      )}
      {groups.map((group) => (
        <div key={group.gpu ?? "node"}>
          {groups.length > 1 && (
            <h3 className="mb-2 text-[13px]">{group.gpu === null ? t("nodesPage.wholeNode") : nameOf(group.gpu)}</h3>
          )}
          <HealthHistoryChart tall series={group.series} />
        </div>
      ))}
      {usage.available && groups.length === 0 && (
        <p className="text-[12.5px] text-muted">{t("nodesPage.historyEmpty")}</p>
      )}
    </div>
  );
}

/** A window longer than the live hour the page holds, read for itself. */
function StoredHistory({ nodeId, range, stats }: { nodeId: string; range: number; stats?: NodeStats }) {
  const { nodes, now, error } = useUsageHistory(range, nodeId);
  const usage = nodes.get(nodeId);
  return (
    <>
      <ErrorLine>{error}</ErrorLine>
      {(usage || !error) && <HistoryCharts stats={stats} usage={usage} now={now} />}
    </>
  );
}

/** What the node's GPU and memory did, over a window the reader picks. `usage`
 *  is the hour the page already follows. */
export function NodeHistory({ nodeId, stats, usage, now }: HistoryProps & { nodeId: string }) {
  const { t } = useI18n();
  const [range, setRange] = useState<number>(LIVE_WINDOW);
  if (!usage) return null;
  const live = range <= LIVE_WINDOW && { ...usage, series: usage.series.filter((r) => r.t >= now - range) };
  return (
    <Section
      title={t("nodesPage.history")}
      className="overflow-visible"
      actions={
        <>
          <InfoTip label={t("nodesPage.historyAbout")}>{t("nodesPage.historyCaption")}</InfoTip>
          <HistoryRange value={range} onChange={setRange} />
        </>
      }
    >
      {live ? <HistoryCharts stats={stats} usage={live} now={now} /> : <StoredHistory nodeId={nodeId} range={range} stats={stats} />}
    </Section>
  );
}

/** Name what dies, in the terms the row already showed. */
function killMessage(p: GPUProcess, node: NodeStats, language: Language): string {
  const held = translate(language, "monitoring.killHeld", { mb: p.used_memory });
  const provenance = [
    translate(language, p.is_tracked ? "monitoring.killTracked" : "monitoring.killUntracked"),
    translate(language, "monitoring.killOnNode", {
      node: node.name || node.address || translate(language, "monitoring.controlPlane"),
    }),
  ].join(" ");
  return translate(language, "monitoring.killBody", { pid: p.pid, name: p.process_name, held, provenance });
}

/** The processes holding the GPU, each with what started it and a kill. */
export function NodeProcesses({ stats, runNames, onChanged }: { stats: NodeStats; runNames?: ReadonlyMap<string, string>; onChanged: () => void }) {
  const { t, language } = useI18n();
  const [pendingKill, setPendingKill] = useState<GPUProcess | null>(null);
  const [killing, setKilling] = useState<number | null>(null);
  const [alert, setAlert] = useState<{ title: string; message: string } | null>(null);

  async function kill(proc: GPUProcess) {
    setPendingKill(null);
    setKilling(proc.pid);
    try {
      const result = await killGpuProcess(proc.pid, stats.address);
      // A refusal and a success are the same HTTP 200; the flag tells them apart.
      if (!result?.killed) {
        setAlert({
          title: t("fleet.killFailed", { pid: proc.pid }),
          message: result?.error ?? t("fleet.killNoReason", { name: proc.process_name, pid: proc.pid }),
        });
      }
      onChanged();
    } catch (e) {
      setAlert({ title: t("fleet.killError", { pid: proc.pid }), message: e instanceof Error ? e.message : String(e) });
    } finally {
      setKilling(null);
    }
  }

  if (!stats.reachable) return null;
  // A Mac says how much of the GPU's time each process took, not its memory,
  // and lists the desktop's own processes, which are not ours to stop.
  const timed = stats.gpu_source === "iokit";
  return (
    <Section title={t("monitoring.gpuProcesses")} meta={String(stats.processes.length)} flush>
      {stats.processes.length === 0 ? (
        <p className="px-4 py-3 text-[12.5px] text-muted">{t("nodesPage.noProcesses")}</p>
      ) : (
        <Table>
          <THead>
            <Th tip={t("tips.nodeLive.colPid")}>{t("nodesPage.colPid")}</Th>
            <Th tip={t("tips.nodeLive.colProcess")}>{t("nodesPage.colProcess")}</Th>
            <Th tip={t("tips.nodeLive.colMemoryOrGpuTime")} numeric>{t(timed ? "nodesPage.colGpuTime" : "nodesPage.colMemory")}</Th>
            <Th srOnly>{t("runs.actions")}</Th>
          </THead>
          <tbody>
            {stats.processes.map((p) => (
              <Tr key={p.pid} data-testid={`gpu-process-${stats.id}-${p.pid}`}>
                <Td mono muted>
                  {p.pid}
                </Td>
                <Td>
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                    <span>{p.process_name}</span>
                    {p.is_tracked ? (
                      <NodeState
                        state="ok"
                        label={p.deployment ? t("monitoring.heldBy", { deployment: runNames?.get(p.deployment) ?? p.deployment }) : t("monitoring.tracked")}
                      />
                    ) : timed ? null : (
                      <NodeState state="warn" label={t("monitoring.untracked")} />
                    )}
                  </div>
                </Td>
                <Td numeric muted>
                  {!timed ? formatMb(p.used_memory) : p.gpu_percent != null ? `${p.gpu_percent}%` : "—"}
                </Td>
                <Td actions>
                  {!timed && (
                    <IconButton
                      size="sm"
                      variant="danger"
                      icon={OctagonX}
                      loading={killing === p.pid}
                      label={t("nodesPage.killFor", { pid: p.pid, name: p.process_name })}
                      onClick={() => setPendingKill(p)}
                    />
                  )}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
      <ConfirmModal
        open={pendingKill !== null}
        onClose={() => setPendingKill(null)}
        onConfirm={() => pendingKill && kill(pendingKill)}
        title={t("monitoring.killTitle")}
        confirmLabel={t("monitoring.killConfirm")}
        confirmVariant="danger"
        message={pendingKill ? killMessage(pendingKill, stats, language) : ""}
      />
      <AlertModal open={alert !== null} onClose={() => setAlert(null)} title={alert?.title ?? ""} message={alert?.message ?? ""} />
    </Section>
  );
}

/** Every disk the node reports. */
export function NodeStorage({ stats }: { stats: NodeStats }) {
  const { t } = useI18n();
  if (!stats.reachable) return null;
  return (
    <Section title={t("nodesPage.disks")}>
      {stats.disk.length === 0 ? (
        <p className="text-[12.5px] text-muted">{t("nodesPage.noStorage")}</p>
      ) : (
        <div className="space-y-3">
          {byDisk(stats.disk).map(({ disk: d, mounts }) => (
            <div key={d.mount} data-testid={`disk-${stats.id}-${d.mount}`}>
              <Labelled
                label={<span className="font-mono">{mounts.join(" · ")}</span>}
                value={t("nodesPage.diskFree", { free: `${(d.free / 1024 ** 3).toFixed(1)} GB`, percent: d.usage_percent })}
                percent={d.usage_percent}
              />
            </div>
          ))}
        </div>
      )}
    </Section>
  );
}
