/** A small line chart of a benchmark: one thing changes along the bottom.
 *
 * Drawn like the health charts: plain SVG on the page's own colours, a zero
 * baseline (a speed drawn from its own minimum reads as a cliff), thin lines,
 * a marker on every measured point, the values named on hover or focus and a
 * legend whenever there are two lines. Lines differ by dash as well as by
 * tone, so the legend never leans on colour alone. Every point carries its
 * values as an accessible name, which is what a screen reader reads in place
 * of the picture. One point is not a line, so it draws nothing.
 */

import { useEffect, useId, useRef, useState } from "react";
import { axisTop } from "@/components/HealthHistoryChart";
import { formatNumber } from "@/lib/benchmarks";

export interface ChartLine {
  name: string;
  /** Values by point, aligned with `at`. */
  values: number[];
  dashed?: boolean;
}

export interface BenchmarkChartProps {
  title: string;
  /** What the bottom axis is, said once: "Users". */
  xLabel: string;
  /** What the side axis is: "tok/s". */
  unit: string;
  /** The x of each point, as it is named: 1, 4, 8. */
  at: number[];
  lines: ChartLine[];
  /** Name the point in the tooltip and on the axis. */
  formatAt?: (x: number) => string;
  /** Points are spread by value (a context length) or evenly (1, 2, 4, 8). */
  spread?: "value" | "even";
  "data-testid"?: string;
}

/** The width a chart is drawn at before it has been measured (and where nothing measures). */
const FALLBACK_W = 520;
const MIN_W = 260;
const H = 220;
const LEFT = 44;
const RIGHT = 26;
const TOP = 22;
const BOTTOM = 38;

const SERIES_STROKE = ["var(--blue2)", "var(--text)"];

export function BenchmarkChart({
  title,
  xLabel,
  unit,
  at,
  lines,
  formatAt = String,
  spread = "even",
  ...rest
}: BenchmarkChartProps) {
  const [focus, setFocus] = useState<number | null>(null);
  const id = useId();
  // Drawn at its real width, one unit to a pixel, so the type stays the size it
  // was set at on a phone instead of shrinking with the picture.
  const box = useRef<HTMLDivElement>(null);
  const [measured, setMeasured] = useState(0);
  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(() => setMeasured(Math.floor(el.getBoundingClientRect().width)));
    watch.observe(el);
    return () => watch.disconnect();
  }, []);
  const W = Math.max(MIN_W, measured || FALLBACK_W);
  if (at.length < 2) return null;
  const top = axisTop(Math.max(...lines.flatMap((l) => l.values)));
  const width = W - LEFT - RIGHT;
  const height = H - TOP - BOTTOM;
  const first = at[0];
  const span = at[at.length - 1] - first;
  const x = (i: number) =>
    LEFT + (spread === "value" && span > 0 ? ((at[i] - first) / span) * width : (i / (at.length - 1)) * width);
  const y = (v: number) => TOP + height - (v / top) * height;
  const ticks = [0, top / 2, top];

  return (
    <figure className="min-w-0" data-testid={rest["data-testid"]}>
      <figcaption className="mb-1 flex flex-wrap items-baseline justify-between gap-x-3 text-[12.5px]">
        <span className="font-medium">{title}</span>
        {lines.length > 1 && (
          <ul className="flex flex-wrap gap-x-3 text-muted">
            {lines.map((line, i) => (
              <li key={line.name} className="flex items-center gap-1.5">
                <svg width="18" height="6" aria-hidden="true">
                  <line
                    x1="0"
                    x2="18"
                    y1="3"
                    y2="3"
                    stroke={SERIES_STROKE[i]}
                    strokeWidth="2"
                    strokeDasharray={line.dashed ? "4 3" : undefined}
                  />
                </svg>
                {line.name}
              </li>
            ))}
          </ul>
        )}
      </figcaption>
      <div className="relative" ref={box}>
        <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} className="block max-w-full" role="img" aria-labelledby={`${id}-t`}>
          <title id={`${id}-t`}>{title}</title>
          {ticks.map((tick) => (
            <g key={tick}>
              <line x1={LEFT} x2={W - RIGHT} y1={y(tick)} y2={y(tick)} stroke="var(--line)" strokeWidth="1" />
              <text x={LEFT - 6} y={y(tick) + 4} textAnchor="end" fontSize="12" fill="var(--color-text-muted)">
                {formatNumber(tick, unit === "s" ? "s" : undefined)}
              </text>
            </g>
          ))}
          <text x={LEFT - 6} y={10} textAnchor="start" fontSize="12" fill="var(--color-text-muted)">
            {unit}
          </text>
          {at.map((value, i) => (
            <text key={value} x={x(i)} y={H - BOTTOM + 15} textAnchor="middle" fontSize="12" fill="var(--color-text-muted)">
              {formatAt(value)}
            </text>
          ))}
          <text x={LEFT + width / 2} y={H - 3} textAnchor="middle" fontSize="12" fill="var(--color-text-muted)">
            {xLabel}
          </text>
          {focus !== null && (
            <line x1={x(focus)} x2={x(focus)} y1={TOP} y2={TOP + height} stroke="var(--line-strong)" strokeWidth="1" />
          )}
          {lines.map((line, li) => (
            <g key={line.name}>
              <path
                d={line.values.map((v, i) => `${i === 0 ? "M" : "L"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ")}
                fill="none"
                stroke={SERIES_STROKE[li]}
                strokeWidth="2"
                strokeDasharray={line.dashed ? "5 4" : undefined}
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              {line.values.map((v, i) => (
                <circle key={at[i]} cx={x(i)} cy={y(v)} r="4" fill="var(--surface)" stroke={SERIES_STROKE[li]} strokeWidth="2" />
              ))}
            </g>
          ))}
          {at.map((value, i) => (
            <rect
              key={value}
              data-testid={`chart-hit-${i}`}
              x={x(i) - 18}
              y={TOP}
              width="36"
              height={height}
              fill="transparent"
              tabIndex={0}
              role="img"
              aria-label={`${formatAt(value)}: ${lines.map((l) => `${l.name} ${formatNumber(l.values[i], unit)} ${unit}`).join(", ")}`}
              onMouseEnter={() => setFocus(i)}
              onMouseLeave={() => setFocus(null)}
              onFocus={() => setFocus(i)}
              onBlur={() => setFocus(null)}
            />
          ))}
        </svg>
        {focus !== null && (
          <div
            data-testid="chart-tip"
            className="pointer-events-none absolute top-1 rounded-sm border border-line bg-bg2 px-2 py-1 text-[12px] shadow"
            style={{ left: `${Math.min(70, Math.max(0, (x(focus) / W) * 100 - 8))}%` }}
          >
            <p className="font-medium">{formatAt(at[focus])}</p>
            {lines.map((line) => (
              <p key={line.name} className="tabular-nums text-muted">
                {line.name}: <span className="text-text">{formatNumber(line.values[focus], unit)}</span> {unit}
              </p>
            ))}
          </div>
        )}
      </div>
    </figure>
  );
}

export default BenchmarkChart;
