import { DRAW_MIN_SAMPLES, HealthHistoryChart, formatSpan, type HealthSeries } from "@/components/HealthHistoryChart";
import HistoryRange from "@/components/HistoryRange";
import { chartPoints } from "@/lib/metricHistory";
import { useI18n, type Translator } from "@/lib/i18n";
import { InfoTip, Section } from "@/ui";
import type { EngineMetricsWindow, EngineMetricSample } from "@/lib/types";

/**
 * What the engine itself says about its own load.
 *
 * Every number here was published by the engine's Prometheus endpoint or
 * differenced from two of its counters. Four things this deliberately does not
 * show:
 *
 * - **No percentiles.** Neither engine publishes one — every latency is a
 *   cumulative histogram, and a p95 needs a range query across several scrapes.
 *   Reading one off a bucket midpoint would be making it up. If you want
 *   percentiles, point Prometheus at the same endpoint.
 * - **No restart count.** The deployment record keeps a single `started_at`
 *   and overwrites it on every transition, so the timing of earlier attempts
 *   is already gone. It cannot be a series and is not drawn as one.
 * - **No check success rate.** On one box that number reads 100% until it
 *   reads 0%, which is the status badge with extra steps.
 * - **No line across a hole.** A counter that went backwards is an engine
 *   restart, so the rate across that interval is unknown, not zero: the sample
 *   carries no value and the chart breaks and shades the interval.
 */

interface EngineMetricsPanelProps {
  window: EngineMetricsWindow | null;
  loading?: boolean;
  /** Seconds back, and what the reader picks instead. */
  range: number;
  onRange: (seconds: number) => void;
}

/** The instants a line must not be drawn into, in chart milliseconds.
 *
 * A reset makes the rate across that interval unknowable. The sample after it
 * is a real measurement of the counter and stays on the chart; what is missing
 * is the rate, so the *line* stops there. */
function resetBreaks(samples: EngineMetricSample[]): number[] {
  return samples.filter((s) => s.counter_reset).map((s) => s.t * 1000);
}

/** Whether the engine counts tokens. An image server counts requests only: it
 *  has no KV cache and nothing to preempt. */
function countsTokens(s: EngineMetricSample | undefined): boolean {
  return !s || (s.completed_total ?? null) === null || s.prompt_tokens_total !== null || s.generation_tokens_total !== null;
}

/** Whether anything was asked of the engine in this window. The prompt rate
 *  counts only for an engine that counts no requests: SGLang's own health
 *  checks move its prompt counter by a token now and then. */
export function wasBusy(samples: EngineMetricSample[]): boolean {
  const finished = samples.map((s) => s.completed_total ?? null).filter((n): n is number => n !== null);
  return (
    samples.some((s) => (s.running ?? 0) > 0 || (s.waiting ?? 0) > 0 || (s.generation_tokens_per_second ?? 0) > 0) ||
    finished.some((n) => n !== finished[0]) ||
    (finished.length === 0 && samples.some((s) => (s.prompt_tokens_per_second ?? 0) > 0))
  );
}

/** Whether any reading in the window says something of the engine's requests. */
export function reportsRequests(samples: EngineMetricSample[]): boolean {
  return samples.some((s) => [s.running, s.waiting, s.completed_total, s.generation_tokens_per_second].some((n) => n != null));
}

export function engineSeries(window: EngineMetricsWindow, t: Translator["t"]): HealthSeries[] {
  const s = window.samples;
  const breaks = resetBreaks(s);
  return [
    {
      label: t("engineMetrics.requestsRunning"),
      unit: "",
      // A request counter is not decoding anything, and vLLM-Omni's gauge is
      // every job it has accepted: the hint says what the figure can mean.
      hint: t(countsTokens(s[s.length - 1]) ? "engineMetrics.runningHint" : "engineMetrics.runningRequestsHint"),
      samples: chartPoints(s, (x) => x.running),
    },
    {
      label: t("engineMetrics.queueDepth"),
      unit: "",
      hint: t("engineMetrics.queuedHint"),
      samples: chartPoints(s, (x) => x.waiting),
    },
    {
      // A fraction from 0 to 1 at the wire; shown as a percentage, which is a
      // change of unit, not of value.
      label: t("engineMetrics.kvUsed"),
      unit: "%",
      max: 100,
      hint: t("engineMetrics.kvCacheHint"),
      samples: chartPoints(s, (x) => x.kv_fraction, 100),
    },
    {
      label: t("engineMetrics.outputTokens"),
      unit: "",
      samples: chartPoints(s, (x) => x.generation_tokens_per_second),
      breaks,
    },
    {
      label: t("engineMetrics.promptTokens"),
      unit: "",
      samples: chartPoints(s, (x) => x.prompt_tokens_per_second),
      breaks,
    },
  ].filter((series) => series.samples.length > 0);
}

/** What the engine has done since it started: counters, not rates. */
function Totals({ latest }: { latest: EngineMetricSample }) {
  const { t, language } = useI18n();
  const count = (n: number) =>
    new Intl.NumberFormat(language, { maximumFractionDigits: 1, notation: n >= 100_000 ? "compact" : "standard" }).format(n);
  const items = [
    { label: t("engineMetrics.finished"), value: latest.completed_total, title: t("engineMetrics.finishedHint") },
    { label: t("engineMetrics.promptTotal"), value: latest.prompt_tokens_total },
    { label: t("engineMetrics.outputTotal"), value: latest.generation_tokens_total },
    { label: t("engineMetrics.preemptions"), value: latest.preemptions_total, title: t("engineMetrics.preemptionsHint") },
  ].filter((i): i is typeof i & { value: number } => i.value != null);
  if (items.length === 0) return null;
  return (
    <dl className="flex flex-wrap items-baseline gap-x-5 gap-y-1 text-[12.5px]" data-testid="engine-metrics-totals">
      <dt className="text-muted">{t("engineMetrics.sinceStart")}</dt>
      {items.map((i) => (
        <div key={i.label} className="flex items-baseline gap-1.5" title={i.title}>
          <dt className="text-muted">{i.label}</dt>
          <dd className="font-mono tabular-nums">{count(i.value)}</dd>
        </div>
      ))}
    </dl>
  );
}

/** Why there is nothing to draw — never an empty chart standing in for it. */
function Unavailable({ window: w }: { window: EngineMetricsWindow }) {
  const { t } = useI18n();
  return (
    <div
      data-testid="engine-metrics-unavailable"
      className="p-4 rounded-md border border-dashed border-border text-xs text-text-muted space-y-1"
    >
      <p className="font-medium text-text">{t("engineMetrics.unavailable")}</p>
      <p>{w.detail ?? t("engineMetrics.unreadable")}</p>
    </div>
  );
}

export default function EngineMetricsPanel({ window: w, loading = false, range, onRange }: EngineMetricsPanelProps) {
  const { t, plural } = useI18n();
  const samples = w?.available ? w.samples : [];
  const latest = samples[samples.length - 1];
  const resets = samples.filter((s) => s.counter_reset).length;
  // A window with no request in it is one sentence, not five flat lines.
  // It is said only of an engine that reports its requests, and of a minute or
  // more: a missing reading is unknown, and twenty quiet seconds are not idle.
  const covered = latest ? (latest.t - samples[0].t) * 1000 : 0;
  const idle = samples.length >= DRAW_MIN_SAMPLES && covered >= 60_000 && reportsRequests(samples) && !wasBusy(samples);

  return (
    <Section
      title={t("engineMetrics.heading")}
      actions={
        <>
          <InfoTip label={t("engineMetrics.about")}>
            <span className="block">{t("engineMetrics.caption")}</span>
            <span className="mt-2 block">{t("engineMetrics.noPercentiles")}</span>
          </InfoTip>
          <HistoryRange value={range} onChange={onRange} />
        </>
      }
      className="overflow-visible"
      data-testid="engine-metrics"
    >
      {!w ? (
        <p className="text-[12.5px] text-muted">{loading ? t("engineMetrics.reading") : t("engineMetrics.noneYet")}</p>
      ) : !w.available ? (
        <Unavailable window={w} />
      ) : (
        <div className="space-y-4">
          {resets > 0 && (
            <p data-testid="engine-metrics-reset" className="text-[12.5px] text-warning">
              {plural("engineMetrics.counterResets", resets)}
            </p>
          )}
          {idle ? (
            <p data-testid="engine-metrics-idle" className="text-[14px]">
              {t("engineMetrics.idle", { span: formatSpan(covered, t) })}
            </p>
          ) : (
            <HealthHistoryChart series={engineSeries(w, t)} />
          )}
          {latest && <Totals latest={latest} />}
        </div>
      )}
    </Section>
  );
}
