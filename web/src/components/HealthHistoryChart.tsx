/** Small charts of recent readings: one series each, on its own axis. */

import { useState } from "react";
import { useI18n, type Translator } from "@/lib/i18n";
import { cn } from "@/lib/utils";

// ── Health History Chart ─────────────────────────────────────────────────────
//
// Nothing in the browser stores a series. This chart draws what the page hands
// it: the last hour's own readings, or the points the control plane keeps for a
// month, each a mean with the low and the peak of what it stands for.
//
// It never invents a point, and it never invents a line. Fewer than two real
// samples is not a chart, and is rendered as the sentence "not enough history
// yet". The x axis is each sample's own timestamp rather than its position in
// the array, so five seconds of stream and ten minutes of silence are not drawn
// the same width — and where the stream stopped, or where a counter reset made
// a rate unknowable, the line breaks and the missing stretch is shaded instead
// of being bridged by a straight line no measurement supports.

export interface HealthSample {
  /** Epoch milliseconds. This is the x axis, not the array index. */
  t: number;
  value: number;
  /** What the readings behind a mean reached; absent on a single reading. */
  low?: number;
  high?: number;
}

export interface HealthSeries {
  label: string;
  /** Rendered straight after the number: "%", "°C", "" for a count. */
  unit: string;
  /** What the figure means, on hover. */
  hint?: string;
  /** The least the axis reaches: 100 for a share of something, so 12% is
   *  drawn low rather than filling the plot. A higher reading extends it. */
  max?: number;
  samples: HealthSample[];
  /**
   * Instants the line must not be drawn *into*, on top of the gaps inferred
   * from the timestamps. A page that knows a measurement is missing for a
   * reason of its own — a counter reset, say, which makes the rate across that
   * interval unknowable rather than zero — declares it here, as the epoch
   * millisecond timestamp of the sample the line may not reach.
   */
  breaks?: number[];
  /**
   * When the series was last known to be complete, in epoch milliseconds. A
   * node that stopped answering has no reading since its last one: the axis
   * then runs on to here with the silence shaded, and the headline figure is a
   * dash, because the last reading is not what it is doing now.
   */
  until?: number;
}

interface HealthHistoryChartProps {
  series: HealthSeries[];
  className?: string;
  /** A taller plot. */
  tall?: boolean;
}

/** Two points is the minimum that can honestly be drawn as a line. */
const MIN_SAMPLES = 2;

/**
 * The fewest samples the chart *shows* as a line. Two points are honest but
 * say nothing — a flat stroke across the panel captioned "over the last 1 s",
 * which reads as a broken chart. Four is fifteen seconds of the five-second
 * stream: a shape, not a segment. Until then the panel says it is collecting.
 */
export const DRAW_MIN_SAMPLES = 4;

/**
 * How many times the usual interval a silence must exceed before it counts as
 * a gap rather than a slow tick. Three is loose enough that one dropped frame
 * is still a line, and tight enough that an `EventSource` reconnect is not.
 */
const GAP_FACTOR = 3;

const VIEW_W = 300;
const VIEW_H = 40;
const VIEW_PAD = 3;

/**
 * The usual interval between samples, taken from the samples themselves.
 *
 * The median rather than the mean, so that one ten-minute silence cannot
 * redefine "usual" and thereby hide itself.
 */
export function medianInterval(samples: HealthSample[]): number {
  const gaps: number[] = [];
  for (let i = 1; i < samples.length; i++) gaps.push(samples[i].t - samples[i - 1].t);
  if (gaps.length === 0) return 0;
  gaps.sort((a, b) => a - b);
  const mid = Math.floor(gaps.length / 2);
  return gaps.length % 2 ? gaps[mid] : (gaps[mid - 1] + gaps[mid]) / 2;
}

/** The indices the line must not be drawn into. */
export function sparklineBreaks(
  samples: HealthSample[],
  breaks: number[] = [],
): number[] {
  if (samples.length < MIN_SAMPLES) return [];
  const usual = medianInterval(samples);
  const declared = new Set(breaks);
  const at: number[] = [];
  for (let i = 1; i < samples.length; i++) {
    const silent = usual > 0 && samples[i].t - samples[i - 1].t > usual * GAP_FACTOR;
    if (silent || declared.has(samples[i].t)) at.push(i);
  }
  return at;
}

/** Map a timestamp onto the view box. */
function xFor(t: number, first: number, spanMs: number): number {
  // Every sample at the same instant: there is no axis to spread them along,
  // and spreading them anyway would invent the very thing this exists to fix.
  return spanMs === 0 ? 0 : ((t - first) / spanMs) * VIEW_W;
}

/** The axis top for a peak: the next round number at or above it. */
export function axisTop(peak: number, atLeast = 0): number {
  const wanted = Math.max(peak, atLeast);
  if (wanted <= 0) return 1;
  const magnitude = 10 ** Math.floor(Math.log10(wanted));
  const step = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((n) => n * magnitude >= wanted * 0.9999) ?? 10;
  return step * magnitude;
}

const FLOOR = VIEW_H - VIEW_PAD;

/** The stretches of line between gaps, as view-box points.
 *
 * The axis starts at zero and ends at `top`. It used to run from the series'
 * own low to its own peak, which drew 37.9 → 38 tok/s as a cliff and a steady
 * zero as a line across the middle: the shape said nothing about the size. */
function stretches(samples: HealthSample[], breaks: number[], top: number): [number, number][][] {
  if (samples.length < MIN_SAMPLES) return [];
  const first = samples[0].t;
  const spanMs = samples[samples.length - 1].t - first;
  const broken = new Set(sparklineBreaks(samples, breaks));
  const out: [number, number][][] = [];
  samples.forEach((s, i) => {
    if (i === 0 || broken.has(i)) out.push([]);
    const share = Math.max(0, Math.min(1, s.value / top));
    out[out.length - 1].push([xFor(s.t, first, spanMs), FLOOR - share * (FLOOR - VIEW_PAD)]);
  });
  return out;
}

const line = (points: [number, number][]) =>
  points.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`).join(" ");

const highOf = (s: HealthSample) => s.high ?? s.value;
const lowOf = (s: HealthSample) => s.low ?? s.value;
const peakOf = (samples: HealthSample[]) => Math.max(...samples.map(highOf));

/**
 * The polyline for one series, spaced by time and broken at every gap.
 *
 * Each break starts a new subpath with `M`, so nothing is drawn across it, and
 * the x of every point is its own timestamp, so the width of the hole is the
 * length of the silence.
 */
export function sparklinePath(samples: HealthSample[], breaks: number[] = [], top = axisTop(peakOf(samples))): string {
  return stretches(samples, breaks, top).map(line).join(" ");
}

/** The wash under the line, closed down to zero and cut at the same gaps. */
export function sparklineArea(samples: HealthSample[], breaks: number[] = [], top = axisTop(peakOf(samples))): string {
  return stretches(samples, breaks, top)
    .filter((points) => points.length > 1)
    .map((points) => `${line(points)} L${points[points.length - 1][0].toFixed(2)},${FLOOR} L${points[0][0].toFixed(2)},${FLOOR} Z`)
    .join(" ");
}

/** From the lowest to the highest reading behind each mean: what an average
 *  hides. Empty when the samples are readings. */
export function sparklineRange(samples: HealthSample[], breaks: number[] = [], top = axisTop(peakOf(samples))): string {
  if (!samples.some((s) => s.high !== undefined)) return "";
  const highs = stretches(samples.map((s) => ({ t: s.t, value: highOf(s) })), breaks, top);
  const lows = stretches(samples.map((s) => ({ t: s.t, value: lowOf(s) })), breaks, top);
  return highs.map((high, i) => `${line([...high, ...lows[i].reverse()])} Z`).join(" ");
}

/** The sample nearest a position along the plot, 0 at its left, 1 at its right. */
export function nearestSample(samples: HealthSample[], share: number): number {
  const first = samples[0].t;
  const at = first + share * (samples[samples.length - 1].t - first);
  let best = 0;
  samples.forEach((s, i) => {
    if (Math.abs(s.t - at) < Math.abs(samples[best].t - at)) best = i;
  });
  return best;
}

/** The x extent of each gap, so it can be shaded rather than merely absent. */
export function sparklineGapBands(
  samples: HealthSample[],
  breaks: number[] = [],
): { x: number; width: number }[] {
  if (samples.length < MIN_SAMPLES) return [];
  const first = samples[0].t;
  const spanMs = samples[samples.length - 1].t - first;
  return sparklineBreaks(samples, breaks).map((i) => {
    const x = xFor(samples[i - 1].t, first, spanMs);
    // A declared break between two adjacent samples is only one interval wide;
    // give it a floor, or the reader cannot see that the line was cut.
    const width = Math.max(xFor(samples[i].t, first, spanMs) - x, 2);
    return { x, width };
  });
}

/** "45 s" / "12 min" / "2 h" / "7 d" — the window the samples actually cover. */
export function formatSpan(ms: number, t: Translator["t"]): string {
  if (ms < 60_000) return `${Math.max(1, Math.round(ms / 1000))} s`;
  if (ms < 3_600_000) return `${Math.round(ms / 60_000)} min`;
  if (ms < 47.5 * 3_600_000) return `${Math.round(ms / 360_000) / 10} h`;
  return t("health.days", { count: Math.round(ms / 8_640_000) / 10 });
}

function formatValue(value: number, unit: string, language: string): string {
  const big = Math.abs(value) >= 10_000;
  return `${new Intl.NumberFormat(language, {
    maximumFractionDigits: 1,
    notation: big ? "compact" : "standard",
  }).format(value)}${unit}`;
}

/** How much of the axis the samples cover: 1 when they reach the present, less
 *  when `until` says nothing has come for longer than a slow tick. */
export function coveredShare(samples: HealthSample[], until?: number): number {
  if (until === undefined || samples.length < MIN_SAMPLES) return 1;
  const last = samples[samples.length - 1].t;
  if (until - last <= medianInterval(samples) * GAP_FACTOR) return 1;
  return (last - samples[0].t) / (until - samples[0].t);
}

interface SparklineProps {
  series: HealthSeries;
  tall?: boolean;
  /** For a card that already prints the figure: a line of text and a low plot. */
  compact?: boolean;
}

export function Sparkline({ series, tall = false, compact = false }: SparklineProps) {
  const { t, plural, language } = useI18n();
  // The reading under the pointer. It takes the place of the latest one in the
  // figure above the plot, where the reader is already looking.
  const [held, setHeld] = useState<number | null>(null);
  const { samples, unit } = series;
  const show = (value: number) => formatValue(value, unit, language);
  const latest = samples[samples.length - 1].value;
  const peak = peakOf(samples);
  const low = Math.min(...samples.map(lowOf));
  const top = axisTop(peak, series.max);
  const spanMs = samples[samples.length - 1].t - samples[0].t;
  const share = coveredShare(samples, series.until);
  const silent = share < 1;
  const span = formatSpan(spanMs / share, t);
  const bands = sparklineGapBands(samples, series.breaks).map((b) => ({ x: b.x * share, width: b.width * share }));
  if (silent) bands.push({ x: share * VIEW_W, width: (1 - share) * VIEW_W });
  const gapNote = bands.length === 0 ? "" : `, ${plural("health.gapsMeasured", bands.length)}`;
  const point = held === null ? null : samples[Math.min(held, samples.length - 1)];
  const pointX = point ? xFor(point.t, samples[0].t, spanMs) * share : 0;
  // The last of several means is neither now nor the window, so points are
  // headed by their average; what the node does now is said elsewhere.
  const averaged = samples.some((s) => s.high !== undefined);
  const average = t("health.average", { value: show(samples.reduce((sum, s) => sum + s.value, 0) / samples.length) });
  const now = averaged ? average : silent ? "—" : show(latest);
  // A time alone does not say which day.
  const timeOf = (at: HealthSample) =>
    spanMs / share < 12 * 3_600_000
      ? new Date(at.t).toLocaleTimeString(language)
      : new Date(at.t).toLocaleString(language, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const range = sparklineRange(samples, series.breaks, top);

  return (
    <div className="flex min-w-0 flex-col" title={series.hint}>
      {compact ? (
        <p className="flex justify-between gap-3 text-[11.5px] text-muted">
          <span>{t("health.lastSpan", { label: series.label, span })}</span>
          <span className="font-mono tabular-nums" data-testid="sparkline-value">
            {point ? `${show(point.value)} · ${timeOf(point)}` : t("health.peak", { peak: show(peak) })}
          </span>
        </p>
      ) : (
        <>
          <p className="text-[12.5px] text-muted">{series.label}</p>
          <div className="flex flex-wrap items-baseline justify-between gap-x-3">
            <span className="font-mono text-[18px] tabular-nums" data-testid="sparkline-value">
              {point ? show(point.value) : now}
            </span>
            <span className="font-mono text-[12px] tabular-nums text-muted">
              {t("health.lowPeak", {
                low: show(point ? lowOf(point) : low),
                peak: show(point ? highOf(point) : peak),
              })}
            </span>
          </div>
        </>
      )}
      <div
        data-testid="sparkline-plot"
        className={cn("mt-auto pt-1.5", compact ? "h-10" : tall ? "h-24" : "h-16")}
        onPointerMove={(e) => {
          const box = e.currentTarget.getBoundingClientRect();
          if (box.width > 0) setHeld(nearestSample(samples, (e.clientX - box.left) / box.width / share));
        }}
        onPointerLeave={() => setHeld(null)}
      >
        <svg
          viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
          preserveAspectRatio="none"
          className="h-full w-full text-primary"
          role="img"
          aria-label={`${series.label}, ${plural("health.samplesOver", samples.length, { span })}, ${averaged ? average : t("health.now", { value: now })}${gapNote}`}
        >
          {bands.map((band, i) => (
            <rect
              key={i}
              data-testid="sparkline-gap"
              x={band.x}
              y={0}
              width={band.width}
              height={VIEW_H}
              fill="var(--color-text-muted)"
              opacity="0.12"
            />
          ))}
          <line x1={0} x2={VIEW_W} y1={FLOOR} y2={FLOOR} stroke="var(--line)" strokeWidth="1" vectorEffect="non-scaling-stroke" />
          <g transform={silent ? `scale(${share.toFixed(4)} 1)` : undefined}>
            {range ? (
              <path data-testid="sparkline-range" d={range} fill="currentColor" opacity="0.22" />
            ) : (
              <path d={sparklineArea(samples, series.breaks, top)} fill="currentColor" opacity="0.14" />
            )}
            <path
              d={sparklinePath(samples, series.breaks, top)}
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              vectorEffect="non-scaling-stroke"
            />
          </g>
          {point && (
            <line
              data-testid="sparkline-crosshair"
              x1={pointX}
              x2={pointX}
              y1={0}
              y2={VIEW_H}
              stroke="var(--color-text-muted)"
              strokeWidth="1"
              vectorEffect="non-scaling-stroke"
            />
          )}
        </svg>
      </div>
      {!compact && (
        <p className="mt-1 flex justify-between gap-2 text-[11.5px] text-muted">
          <span className="whitespace-nowrap">{point ? timeOf(point) : t("health.ago", { span })}</span>
          {bands.length > 0 && (
            <span className="min-w-0 truncate" title={plural("health.gapsNoMeasurement", bands.length)}>
              {plural("health.gapsNoMeasurement", bands.length)}
            </span>
          )}
          <span>{t("health.nowLabel")}</span>
        </p>
      )}
    </div>
  );
}

/** Columns by how many charts there are, so a row is never left with a hole:
 *  the odd one out takes the width that remains. Static classes, because
 *  Tailwind reads them out of the source. */
function columnsFor(count: number): string {
  if (count >= 6 && count <= 8)
    return "@[300px]:grid-cols-2 @[300px]:[&>*:last-child:nth-child(odd)]:col-span-2 @[900px]:grid-cols-4 @[900px]:[&>*:last-child:nth-child(odd)]:col-span-1";
  if (count >= 5)
    return "@[300px]:grid-cols-2 @[300px]:[&>*:last-child:nth-child(odd)]:col-span-2 @[900px]:grid-cols-5 @[900px]:[&>*:last-child:nth-child(odd)]:col-span-1";
  if (count === 4) return "@[300px]:grid-cols-2 @[820px]:grid-cols-4";
  if (count === 3) return "@[640px]:grid-cols-3";
  if (count === 2) return "@[300px]:grid-cols-2";
  return "";
}

export function HealthHistoryChart({ series, className, tall = false }: HealthHistoryChartProps) {
  const { t, plural } = useI18n();
  const drawable = series.filter((s) => s.samples.length >= DRAW_MIN_SAMPLES);
  const collected = series.reduce((most, s) => Math.max(most, s.samples.length), 0);

  if (drawable.length === 0) {
    return (
      <p className={cn("text-[12.5px] text-muted", className)}>
        {collected === 0
          ? t("health.nothingYet")
          : plural("health.samplesSoFar", collected, { needed: DRAW_MIN_SAMPLES })}
      </p>
    );
  }
  // The container is the wrapper: a container query never applies to the
  // element that declares the container.
  return (
    <div className={cn("@container", className)}>
      <div className={cn("grid grid-cols-1 gap-x-5 gap-y-5", columnsFor(drawable.length))}>
        {drawable.map((s) => (
          <Sparkline key={s.label} series={s} tall={tall} />
        ))}
      </div>
    </div>
  );
}
