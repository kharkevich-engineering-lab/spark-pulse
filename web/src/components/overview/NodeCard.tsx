/** One node on the overview: whether it answers, and who holds its memory.
 *
 * The memory bar is the point. Deciding whether a recipe fits beside what is
 * already running used to mean opening Monitoring, reading two blocks of big
 * numbers and doing the sum; here the runs are coloured slices of one bar,
 * the same colour on every node a run spans, and the free figure is printed.
 */

import { Link } from "react-router-dom";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { NodeState, Tip, type NodeCondition } from "@/ui";
import { formatMb, type MemoryLayout } from "@/lib/memoryLayout";
import { DRAW_MIN_SAMPLES, Sparkline } from "@/components/HealthHistoryChart";
import { gpuUseSeries } from "@/lib/usageCharts";
import type { ClusterNode, NodeStats, NodeUsage } from "@/lib/types";

const CONDITION: Record<string, NodeCondition> = { healthy: "ok", unknown: "unknown", dead: "bad" };

/** What the node is in the middle of, if anything: its agent on its way to
 *  the shipped build, its helper following, or an agent that is behind with
 *  nobody moving it. An agent that is restarting is not on the wire, so
 *  `updating` is read before `connected`. */
export function nodeUpgrade(node?: ClusterNode): "agent" | "helper" | "outdated" | null {
  if (node?.agent?.updating) return "agent";
  if (node?.agent?.connected && node.agent.current === false) return "outdated";
  if (node?.agent?.connected && node.helper_updating) return "helper";
  return null;
}

/** The condition the card leads with: unreachable beats the registry's word
 *  unless the node is restarting its agent, which is why it does not answer,
 *  and an agent or helper that is behind or on its way is a warning on an
 *  otherwise healthy node. */
export function nodeCondition(stats: NodeStats, node?: ClusterNode): NodeCondition {
  if (!stats.reachable) return node?.agent?.updating ? "warn" : "bad";
  if (nodeUpgrade(node)) return "warn";
  return node ? CONDITION[node.state] ?? "unknown" : "ok";
}

export function MemoryBar({ layout, className }: { layout: MemoryLayout; className?: string }) {
  const t = useT();
  return (
    <div
      role="img"
      aria-label={t("overview.memoryAria", { free: formatMb(layout.freeMb), total: formatMb(layout.totalMb) })}
      className={cn("flex h-2.5 w-full overflow-hidden rounded-full bg-bg2", className)}
    >
      {layout.segments.map((s, i) => (
        <span
          key={`${s.kind}-${s.id}-${i}`}
          title={`${segmentLabel(s, t)} · ${formatMb(s.mb)}`}
          className="h-full border-r border-bg last:border-r-0"
          style={{ width: `${(s.mb / layout.totalMb) * 100}%`, background: s.color }}
        />
      ))}
    </div>
  );
}

function segmentLabel(s: MemoryLayout["segments"][number], t: ReturnType<typeof useT>): string {
  if (s.kind === "system") return t("overview.memSystem");
  if (s.kind === "other") return t("overview.memOther");
  return s.label;
}

function Stat({ label, value, note, tip }: { label: string; value: string; note?: string; tip?: string }) {
  return (
    <div className="min-w-0">
      <Tip text={tip}>
        <p className="w-fit max-w-full truncate text-[10.5px] font-semibold uppercase tracking-[0.1em] text-muted">{label}</p>
      </Tip>
      <p className="font-mono text-[15px] tabular-nums">{value}</p>
      {note && <p className="truncate text-[11px] text-muted">{note}</p>}
    </div>
  );
}

export interface NodeCardProps {
  stats: NodeStats;
  node?: ClusterNode;
  layout: MemoryLayout | null;
  /** What the node did lately, and the control plane's clock it was read by. */
  usage?: NodeUsage;
  now?: number;
}

export default function NodeCard({ stats, node, layout, usage, now = 0 }: NodeCardProps) {
  const t = useT();
  const line = usage && gpuUseSeries(usage, now, t);
  const gpu = stats.gpu?.[0];
  const condition = nodeCondition(stats, node);
  const upgrade = condition === "warn" ? nodeUpgrade(node) : null;
  const upgradeLabel = { agent: t("overview.agentUpdating"), helper: t("overview.helperUpdating"), outdated: t("overview.agentOutdated") };
  const dash = "—";

  return (
    <article
      data-testid={`node-card-${stats.id}`}
      className="flex min-w-0 flex-col gap-3 rounded-md border border-line bg-surface p-4"
    >
      <header className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Link to={`/cluster/${encodeURIComponent(stats.id)}`} className="truncate font-semibold text-text hover:text-blue2">
            {stats.name}
          </Link>
          {stats.is_control_plane && (
            <span className="rounded-full border border-line px-2 text-[11px] text-muted">{t("nodes.controlPlane")}</span>
          )}
        </div>
        <NodeState
          state={condition}
          label={upgrade ? upgradeLabel[upgrade] : undefined}
          title={stats.error || undefined}
        />
      </header>

      {layout ? (
        <div className="space-y-1.5">
          <MemoryBar layout={layout} />
          <p className="text-[12px] text-muted">
            <span className="font-mono text-text tabular-nums">{formatMb(layout.freeMb)}</span>{" "}
            {t("overview.freeOf", { total: formatMb(layout.totalMb) })}
            {layout.segments
              .filter((s) => s.kind === "run")
              .map((s) => (
                <span key={s.id} className="ml-2 inline-flex items-center gap-1 whitespace-nowrap">
                  <span aria-hidden="true" className="h-2 w-2 rounded-sm" style={{ background: s.color }} />
                  {s.label} <span className="font-mono tabular-nums">{formatMb(s.mb)}</span>
                </span>
              ))}
          </p>
        </div>
      ) : (
        <p className="text-[12px] text-muted">{stats.error || t("overview.memoryUnknown")}</p>
      )}

      {stats.memory_guard?.state === "warning" && !stats.memory_guard.last_known && (
        <p data-testid="node-memory-warning" className="text-[12.5px] text-warn">
          {t("overview.memoryRunningOut")}
        </p>
      )}

      <div className={cn("grid gap-2", stats.cpu_percent != null ? "grid-cols-2 min-[520px]:grid-cols-4" : "grid-cols-3")}>
        <Stat tip={t("tips.nodeCard.cardGpu")} label={t("overview.gpu")} value={gpu?.utilization != null ? `${gpu.utilization}%` : dash} />
        <Stat tip={t("tips.nodeCard.cardTemp")} label={t("overview.temp")} value={gpu?.temperature != null ? `${gpu.temperature}°` : dash} />
        <Stat tip={t("tips.nodeCard.cardPower")} label={t("overview.power")} value={gpu?.power_draw != null ? `${Math.round(gpu.power_draw)} W` : dash} />
        {stats.cpu_percent != null && (
          <Stat tip={t("tips.nodeCard.cardCpu")}
            label={t("overview.cpu")}
            value={`${Math.round(stats.cpu_percent)}%`}
            note={stats.cpu_busiest_core_percent != null ? t("nodesPage.cpuBusiestCore", { percent: Math.round(stats.cpu_busiest_core_percent) }) : undefined}
          />
        )}
      </div>

      {line && line.samples.length >= DRAW_MIN_SAMPLES && <Sparkline compact series={line} />}
    </article>
  );
}
