import { HealthHistoryChart, type HealthSeries } from "@/components/HealthHistoryChart";
import { useI18n, type Translator } from "@/lib/i18n";
import type { NodeSignalSample, NodeSignalsWindow } from "@/lib/types";

/**
 * Memory pressure on one node, from the kernel's own counters.
 *
 * PSI says what share of the time tasks were stalled on memory; the reclaim
 * stalls per minute say the node was in direct reclaim. Both come from /proc
 * through the node's agent, every five seconds, and live in the control plane's
 * memory. A node that publishes no PSI says why instead of drawing an empty
 * chart, and a counter reset (a reboot) breaks the line rather than drawing a
 * negative or a spike.
 */

function points(samples: NodeSignalSample[], pick: (s: NodeSignalSample) => number | null) {
  return samples
    .filter((s) => pick(s) !== null)
    .map((s) => ({ t: s.t * 1000, value: pick(s) as number }));
}

/** Fold an incremental answer (`?since=`) into the window already held.
 *
 * The status fields come from the newest answer; the readings are appended and
 * capped at what the control plane keeps. A different `started_at` means the
 * control plane restarted, so the old readings are not this window's: the
 * caller is told to load it afresh (`null`). */
export function mergeSignals(
  prev: NodeSignalsWindow,
  next: NodeSignalsWindow,
): NodeSignalsWindow | null {
  if (prev.started_at !== next.started_at) return null;
  const cap = Math.max(1, Math.round(next.window_seconds / next.sample_interval_seconds));
  const lastT = prev.series.length ? prev.series[prev.series.length - 1].t : -Infinity;
  const fresh = next.series.filter((s) => s.t > lastT);
  return { ...next, series: [...prev.series, ...fresh].slice(-cap) };
}

/** The codes the server answers instead of a sentence. */
const REASON_CODES = ["unreachable", "no_psi", "no_sample", "agent_old", "no_data"];

/** A server reason code as the operator's language; any other text as it is. */
export function reasonText(reason: string | null | undefined, t: Translator["t"]): string | null {
  if (!reason) return null;
  return REASON_CODES.includes(reason) ? t(`pressure.reasons.${reason}`) : reason;
}

export function pressureSeries(w: NodeSignalsWindow, t: Translator["t"]): HealthSeries[] {
  const s = w.series;
  const breaks = s.filter((x) => x.counter_reset || x.gap).map((x) => x.t * 1000);
  return [
    {
      label: t("pressure.someAvg10"),
      unit: "%",
      max: 100,
      samples: points(s, (x) => x.psi_some_avg10),
    },
    {
      label: t("pressure.fullAvg10"),
      unit: "%",
      max: 100,
      samples: points(s, (x) => x.psi_full_avg10),
    },
    {
      label: t("pressure.reclaimStalls"),
      unit: "",
      samples: points(s, (x) => x.reclaim_stalls_per_minute),
      breaks,
    },
    {
      label: t("pressure.reclaimStallMs"),
      unit: "",
      samples: points(s, (x) => x.reclaim_stall_ms_per_min ?? null),
      breaks,
    },
    {
      label: t("pressure.compactionStallMs"),
      unit: "",
      samples: points(s, (x) => x.compaction_stall_ms_per_min ?? null),
      breaks,
    },
  ].filter((series) => series.samples.length > 0);
}

/** One line on what the node's memory guard is doing. A node that cannot be
 *  asked now shows what it last said and how old that is, never a bare state. */
function GuardLine({ guard }: { guard: NonNullable<NodeSignalsWindow["memory_guard"]> }) {
  const { t } = useI18n();
  if (guard.state === "starting") return null;
  const warning = guard.state === "warning" && !guard.last_known;
  const why = guard.reason ?? t("pressure.unreadable");
  const text =
    guard.state === "agent_old"
      ? t("pressure.guardAgentOld")
      : guard.state === "not_running"
        ? t("pressure.guardNotRunning", { reason: why })
      : guard.state === "unsupported"
        ? t("pressure.guardUnsupported", { reason: why })
        : guard.state === "stalled"
          ? t("pressure.guardStalled", { reason: why })
          : guard.state === "off"
            ? t("pressure.guardOff")
            : guard.state === "warning"
              ? t("pressure.guardWarning")
              : guard.locked
                ? t(guard.mode === "stop" ? "pressure.guardWatchingStop" : "pressure.guardWatching")
                : t("pressure.guardUnlocked");
  // A reason the states above do not already carry (the node refused the mode).
  const refused =
    guard.reason && ["watching", "warning", "off"].includes(guard.state) ? ` ${guard.reason}` : "";
  const more =
    guard.more_warns && guard.last_warn_ms
      ? ` ${t("pressure.guardMore", {
          count: guard.more_warns,
          time: new Date(guard.last_warn_ms).toLocaleTimeString(),
        })}`
      : "";
  const d = guard.dropped;
  const lost = d ? d.samples + d.verdicts + d.events : 0;
  const dropped = lost > 0 ? ` ${t("pressure.guardDropped", { count: lost })}` : "";
  const full = `${text}${refused}${more}${dropped}`;
  const shown = guard.last_known
    ? t("pressure.guardLastKnown", { text: full, minutes: Math.max(1, Math.round(guard.age_seconds / 60)) })
    : full;
  return (
    <p data-testid="node-memory-guard" className={`text-[12.5px] ${warning ? "text-warn" : "text-muted"}`}>
      {shown}
    </p>
  );
}

interface NodePressureProps {
  window: NodeSignalsWindow | null;
  loading?: boolean;
}

export default function NodePressure({ window: w, loading = false }: NodePressureProps) {
  const { t } = useI18n();
  if (!w) {
    return (
      <p className="text-[12.5px] text-muted">
        {loading ? t("pressure.reading") : t("pressure.noneYet")}
      </p>
    );
  }
  // Counters can still flow when PSI is off; the chart then has the stalls only.
  const series = pressureSeries(w, t);
  const reason = !w.available
    ? [reasonText(w.reason, t), w.detail].filter(Boolean).join(": ") || t("pressure.unreadable")
    : null;
  return (
    <div className="space-y-2" data-testid="node-pressure">
      {reason && (
        <div
          data-testid="node-pressure-unavailable"
          className="p-3 rounded-md border border-dashed border-border text-xs text-text-muted"
        >
          <p className="font-medium text-text">{t("pressure.unavailable")}</p>
          <p>{reason}</p>
        </div>
      )}
      {series.length > 0 && (
        <HealthHistoryChart series={series} />
      )}
      {!reason && w.stalls && !w.stalls.available && (
        <p data-testid="node-stalls-unavailable" className="text-[12.5px] text-muted">
          {t("pressure.stallsUnavailable", { reason: reasonText(w.stalls.reason, t) ?? t("pressure.unreadable") })}
        </p>
      )}
      {!reason && w.stalls?.available && w.stalls.compaction && (
        <p data-testid="node-compaction-unavailable" className="text-[12.5px] text-muted">
          {t("pressure.compactionUnavailable", { reason: w.stalls.compaction })}
        </p>
      )}
      {!reason && w.stalls?.available && w.stalls.degraded && (
        <p data-testid="node-stalls-degraded" className="text-[12.5px] text-warn">
          {t("pressure.stallsDegraded", { reason: w.stalls.degraded })}
        </p>
      )}
      {w.memory_guard && <GuardLine guard={w.memory_guard} />}
      {!reason && w.detail && (
        <p data-testid="node-pressure-note" className="text-[12.5px] text-muted">
          {w.detail}
        </p>
      )}
      {!reason && series.length === 0 && (
        <p className="text-[12.5px] text-muted">{t("pressure.noneYet")}</p>
      )}
    </div>
  );
}
