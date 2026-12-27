/** Words and numbers for a benchmark, from what the server decided.
 *
 * The server says which figure is the headline, at what condition it was read
 * and which way is better; nothing here ranks or averages. What is here is how
 * those facts read in a sentence, in the operator's language.
 */

import type { Translator } from "@/lib/i18n";
import type { BenchmarkFigure, BenchmarkResult, BenchmarkView, FigureDirection } from "@/lib/types";

/** The language numbers are written in: the page's own, as the i18n provider sets it. */
function locale(): string {
  return (typeof document !== "undefined" && document.documentElement.lang) || "en";
}

/** A figure to the digits that mean something, written the way the page's
 *  language writes numbers (3,794 in English, 3 794 in French). Seconds keep two
 *  significant digits, because a wait of 0.177 s and one of 0.18 s are the same
 *  wait; everything else keeps three or four, fewer as the number grows. */
export function formatNumber(value: number, unit?: string): string {
  const size = Math.abs(value);
  let digits: number;
  if (unit === "s" && size < 100) {
    digits = size === 0 ? 0 : Math.max(0, 1 - Math.floor(Math.log10(size)));
    value = Number(value.toPrecision(2));
  } else if (size >= 100) digits = 0;
  else if (size >= 10) digits = 1;
  else if (size >= 1) digits = 2;
  else digits = 3;
  return new Intl.NumberFormat(locale(), { maximumFractionDigits: digits }).format(value);
}

/** A figure with its unit: "52.8 tok/s", "6.25 %" as "6.25%". */
export function formatFigure(figure: Pick<BenchmarkFigure, "value" | "unit">): string {
  const number = formatNumber(figure.value, figure.unit);
  if (!figure.unit) return number;
  return figure.unit === "%" ? `${number}%` : `${number} ${figure.unit}`;
}

/** The figures a sentence names beside the headline, and the words for each. */
const BESIDE = ["first_token_seconds", "word_error_rate", "first_audio_seconds"] as const;

/** "53 tok/s for one user · first word in 0.4 s": the result in words. */
export function headlineText(view: BenchmarkView, t: Translator["t"]): string | null {
  const head = view.headline;
  if (!head) return null;
  const value = formatNumber(head.value, head.unit);
  let main: string;
  if (view.kind === "chat") {
    const users = Number(head.condition.users ?? 1);
    main = users === 1 ? t("benchmarking.say.chat", { value }) : t("benchmarking.say.chatUsers", { value, users });
  } else if (view.kind === "image") {
    const size = head.condition.size;
    main = size
      ? t("benchmarking.say.imageAt", { value, size: String(size) })
      : t("benchmarking.say.image", { value });
  } else {
    main = t(`benchmarking.say.${view.kind}`, { value });
  }
  const beside = head.beside
    .filter((f) => (BESIDE as readonly string[]).includes(f.key))
    .map((f) => t(`benchmarking.sayBeside.${f.key}`, { value: formatNumber(f.value, f.unit) }));
  return [main, ...beside].join(" · ");
}

/** "8% faster": how the headline moved from the previous benchmark. */
export function changeText(view: BenchmarkView, t: Translator["t"]): string | null {
  const change = view.change;
  if (!change) return null;
  if (change.verdict === "same") return t("benchmarking.change.same");
  const size = formatNumber(Math.abs(change.percent));
  const timed = change.group === "speed" || change.group === "wait";
  const word =
    change.verdict === "better"
      ? t(timed ? "benchmarking.change.faster" : "benchmarking.change.better")
      : t(timed ? "benchmarking.change.slower" : "benchmarking.change.worse");
  return `${size}% ${word}`;
}

/** The tone a verdict is drawn in: better is green and worse red, whatever the
 *  sign of the number; a figure that is neither is not coloured. */
export function verdictClass(verdict: string | null | undefined): string {
  if (verdict === "better") return "text-good";
  if (verdict === "worse") return "text-bad";
  return "text-muted";
}

/** "Higher is better" for a figure, from the direction the server declared. */
export function directionText(direction: FigureDirection, t: Translator["t"]): string {
  return t(`benchmarking.direction.${direction}`);
}

/** When it was run, short: "12 Dec, 14:05". */
export function formatWhen(iso: string, language: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  return at.toLocaleString(language, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

/** Just the day, for a column heading. */
export function formatDay(iso: string, language: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  return at.toLocaleDateString(language, { day: "numeric", month: "short" });
}

/** What the row should be named: the recipe, else the model the server answered as. */
export function benchmarkName(bench: BenchmarkResult): string {
  return bench.recipe_name || bench.view.model || bench.recipe_id || bench.benchmark_id.slice(0, 8);
}

/** How far a running benchmark is, 0 to 100. */
export function progressPercent(view: BenchmarkView): number | null {
  const progress = view.progress;
  if (!progress || progress.total < 1) return null;
  return Math.min(100, Math.floor((progress.done / progress.total) * 100));
}

/** The newest benchmark of a recipe that measured something: what a launcher
 *  judges the time of a new one by. */
export function latestMeasured(benchmarks: readonly BenchmarkResult[] | null, recipeId: string): BenchmarkResult | undefined {
  let latest: BenchmarkResult | undefined;
  for (const bench of benchmarks ?? []) {
    if (bench.recipe_id !== recipeId || bench.view.state !== "measured") continue;
    if (!latest || bench.started_at > latest.started_at) latest = bench;
  }
  return latest;
}

/** A figure's name. The energy figure is for one item, and what an item is
 *  depends on the kind: the whole benchmark for chat, a picture, a clip, a request. */
export function figureLabel(key: string, kind: string, t: Translator["t"]): string {
  if (key === "gpu_energy_wh_per_item") return t(`benchmarking.energyFor.${kind}`);
  return t(`benchmarking.metric.${key}.label`);
}

/** What a figure means, in the same kind-aware way. */
export function figureHelp(key: string, kind: string, t: Translator["t"]): string {
  if (key === "gpu_energy_wh_per_item") return t(`benchmarking.energyHelp.${kind}`);
  return t(`benchmarking.metric.${key}.help`);
}
