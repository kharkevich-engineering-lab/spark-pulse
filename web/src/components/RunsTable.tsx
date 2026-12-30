/** Runs as a console lists them: one table, full width.
 *
 * On a wide screen a run is a row — name, phase, engine, model, nodes, port,
 * throughput, uptime — so twenty runs fit where three cards did. A run opens
 * on a page of its own (`/jobs/:id`): a panel beside the list was a second
 * scrolling column inside a scrolling page. Under 1200px Runs keeps
 * `RunRow`'s cards, which link to the same page.
 */

import { Link, useNavigate } from "react-router-dom";
import { useT } from "@/lib/i18n";
import { formatDuration } from "@/lib/utils";
import { IconButton, StatusBadge, Th, isSettling, useSort } from "@/ui";
import { isLiveRun } from "@/hooks/useDeployments";
import { Square, Trash2, X } from "lucide-react";
import ServesChip from "./ServesChip";
import { benchmarkReading, placement, secondsBetween } from "./RunRow";
import type { BenchmarkResult, ClusterNode, Deployment } from "@/lib/types";
import type { PullProgress } from "@/lib/operations";

type T = ReturnType<typeof useT>;

/** Live: how long it has served. Finished: when it ended and how long it ran. */
export function runTiming(run: Deployment, t: T, now = Date.now()): string {
  const started = run.started_at || run.created_at;
  if (isLiveRun(run)) return formatDuration(secondsBetween(started, now));
  if (!run.stopped_at) return "—";
  const at = new Date(run.stopped_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return t("runs.endedAt", { at, duration: formatDuration(secondsBetween(started, run.stopped_at)) });
}

/** Which of the three words a teardown uses. A live deployment is stopped, one
 *  that never started is cancelled, and a finished one is a record being
 *  cleared — three different consequences, three dialogs. */
export const teardownKind = (run: Deployment): "stop" | "cancel" | "remove" =>
  !isLiveRun(run) ? "remove" : run.status === "pending" ? "cancel" : "stop";

export function teardownLabel(run: Deployment, t: T): string {
  if (!isLiveRun(run)) return t("runs.remove");
  return run.status === "pending" ? t("runs.cancel") : t("runs.stop");
}

export function teardownIcon(run: Deployment) {
  if (!isLiveRun(run)) return Trash2;
  return run.status === "pending" ? X : Square;
}

export function throughputOf(benchmark: BenchmarkResult | undefined, t: T): string {
  if (benchmark?.status === "running") return t("runs.benchmarkMeasuring");
  return benchmarkReading(benchmark) ?? "—";
}

/** Where a run's own page is. */
export const runPath = (id: string) => `/jobs/${encodeURIComponent(id)}`;

export interface RunsTableProps {
  runs: Deployment[];
  /** The registry, which names the machines the runs are on. */
  nodes?: ClusterNode[] | null;
  onTeardown: (run: Deployment) => void;
  benchmarks: Map<string, BenchmarkResult>;
  pulls: Map<string, PullProgress>;
}

export function RunsTable({ runs, nodes, onTeardown, benchmarks, pulls }: RunsTableProps) {
  const t = useT();
  const navigate = useNavigate();
  // A column no row has a value for is a column of dashes: finished runs were
  // never measured and have no uptime, so on that list the two columns go and
  // the names and models get the width.
  const showThroughput = runs.some((run) => throughputOf(benchmarks.get(run.id), t) !== "—");
  const showUp = runs.some((run) => runTiming(run, t) !== "—");
  const { sorted, sortable } = useSort(runs, {
    run: (run) => run.name,
    phase: (run) => run.phase ?? run.status,
    engine: (run) => run.engine ?? null,
    model: (run) => run.model || null,
    nodes: (run) => placement(run, t("runs.thisNode"), nodes),
    port: (run) => run.port ?? null,
    throughput: (run) => {
      const shown = parseFloat(throughputOf(benchmarks.get(run.id), t));
      return Number.isFinite(shown) ? shown : null;
    },
    // When it started: the column reads as how long ago, so up is the newest first.
    up: (run) => {
      const at = run.started_at || run.created_at;
      return at ? -new Date(at).getTime() : null;
    },
  });
  return (
    <div className="overflow-x-auto rounded-md border border-line bg-surface">
      <table className="w-full border-collapse text-[13px]" data-testid="runs-table">
        <thead>
          <tr className="border-b border-line">
            <Th tip={t("runsTable.tipRun")} {...sortable("run")}>{t("overview.colRun")}</Th>
            <Th tip={t("runsTable.tipPhase")} {...sortable("phase")}>{t("overview.colPhase")}</Th>
            <Th tip={t("runsTable.tipEngine")} {...sortable("engine")}>{t("overview.colEngine")}</Th>
            <Th tip={t("runsTable.tipModel")} {...sortable("model")}>{t("runs.model")}</Th>
            <Th tip={t("runsTable.tipNodes")} {...sortable("nodes")}>{t("overview.colNodes")}</Th>
            <Th tip={t("runsTable.tipPort")} {...sortable("port")}>{t("overview.colPort")}</Th>
            {showThroughput && (
              <Th tip={t("runsTable.tipThroughput")} numeric {...sortable("throughput")}>
                {t("runs.throughput")}
              </Th>
            )}
            {showUp && (
              <Th tip={t("runsTable.tipUp")} numeric {...sortable("up")}>
                {t("overview.colUp")}
              </Th>
            )}
            <Th srOnly>{t("runs.actions")}</Th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((run) => {
            const pull = run.status === "pulling" ? pulls.get(run.id) : undefined;
            const label = teardownLabel(run, t);
            return (
              <tr
                key={run.id}
                data-testid={`deployment-${run.id}`}
                onClick={() => navigate(runPath(run.id))}
                className="cursor-pointer border-b border-line last:border-b-0 transition-colors hover:bg-[color-mix(in_srgb,var(--text)_4%,transparent)]"
              >
                <td className="max-w-[260px] py-2 pl-4 pr-3">
                  <Link
                    to={runPath(run.id)}
                    onClick={(e) => e.stopPropagation()}
                    className="block max-w-full truncate font-semibold text-text hover:text-blue2"
                  >
                    {run.name}
                  </Link>
                </td>
                <td className="whitespace-nowrap px-3 py-2">
                  <StatusBadge
                    status={run.status}
                    sync={run.sync}
                    syncReason={run.sync_reason}
                    syncIntent={run.sync_intent}
                    phase={run.phase}
                    phaseVerified={run.phase_verified}
                    phaseReason={run.phase_reason}
                    progress={pull?.percent}
                  />
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-muted">
                  {run.engine ? `${run.engine}${run.variant ? `/${run.variant}` : ""}` : "—"}
                </td>
                <td className="max-w-[240px] truncate px-3 py-2 text-muted" title={run.model || undefined}>
                  {run.model || "—"} <ServesChip serves={run.serves} />
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-muted">{placement(run, t("runs.thisNode"), nodes)}</td>
                <td className="whitespace-nowrap px-3 py-2 font-mono tabular-nums">{run.port ? `:${run.port}` : "—"}</td>
                {showThroughput && (
                  <td className="whitespace-nowrap px-3 py-2 text-right font-mono tabular-nums">
                    {throughputOf(benchmarks.get(run.id), t)}
                  </td>
                )}
                {showUp && (
                  <td className="whitespace-nowrap px-3 py-2 text-right font-mono tabular-nums text-muted">
                    {runTiming(run, t)}
                  </td>
                )}
                <td className="whitespace-nowrap px-2 py-1 text-right" onClick={(e) => e.stopPropagation()}>
                  <IconButton
                    size="sm"
                    variant="ghost"
                    icon={teardownIcon(run)}
                    label={t("runs.teardownFor", { action: label, name: run.name })}
                    disabled={isSettling(run.sync, run.phase)}
                    onClick={() => onTeardown(run)}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
