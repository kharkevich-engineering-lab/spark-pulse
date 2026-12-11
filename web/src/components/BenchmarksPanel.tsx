/** The benchmark history, as a tab of Runs.
 *
 * This was a page of its own with a nav entry of its own, and the first thing
 * it asked for was a deployment id typed by hand — which is to say it asked
 * the operator to carry an identifier across from the list of runs it was
 * sitting next to. The launcher moved onto the run itself, so what is left
 * here is the record: what has been measured, what the latest numbers per
 * recipe are, and how two runs compare.
 *
 * Two sub-views, not three. "Comparison" was a tab that showed nothing at all
 * until two runs had been ticked and a button pressed — an empty destination
 * whose emptiness meant "you have not done something elsewhere yet". The
 * comparison now renders where the selection was made, under the runs it is
 * comparing.
 */

import { useState } from "react";
import { useI18n } from "@/lib/i18n";
import { fetchLatestByRecipe, compareRuns, deleteBenchmark } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import {
  AlertModal,
  Button,
  ConfirmModal,
  EmptyState,
  ErrorLine,
  IconButton,
  Spinner,
  StatusBadge,
  Table,
  Tabs,
  Td,
  Th,
  THead,
  Tr,
  useSort,
} from "@/ui";
import {
  BarChart3,
  Flame,
  Table as TableIcon,
  Trash2,
  TrendingDown,
  TrendingUp,
  X,
} from "lucide-react";
import type { BenchmarkResult } from "@/lib/types";

type View = "history" | "summary";

export interface BenchmarksPanelProps {
  /** The history, read once by the page so the run rows can use it too. */
  benchmarks: BenchmarkResult[] | null;
  loading: boolean;
  error: string | null;
  refetch: () => void;
}

const formatNumber = (n: number, decimals = 1) => n.toFixed(decimals);

type Results = Record<string, unknown> | null;

/** What a benchmark measured. Results from before a benchmark named its kind
 *  are chat: nothing else could be measured then. */
type Kind = "chat" | "image" | "video" | "embedding" | "speech" | "transcription" | "music" | "decision";
const KINDS: { kind: Kind; title: string }[] = [
  { kind: "chat", title: "benchmarking.kind.chat" },
  { kind: "image", title: "benchmarking.kind.image" },
  { kind: "video", title: "benchmarking.kind.video" },
  { kind: "embedding", title: "benchmarking.kind.embedding" },
  { kind: "speech", title: "benchmarking.kind.speech" },
  { kind: "transcription", title: "benchmarking.kind.transcription" },
  { kind: "music", title: "benchmarking.kind.music" },
  { kind: "decision", title: "benchmarking.kind.decision" },
];

function kindOf(results: Results | undefined): Kind {
  const kind = results?.kind;
  return KINDS.some((k) => k.kind === kind) ? (kind as Kind) : "chat";
}

/** A share as a percentage: a word error rate of 0.0625 reads 6.3%. */
const percent = (key: string) => (results: Results) => {
  const value = results?.[key];
  return typeof value === "number" ? `${formatNumber(value * 100)}%` : DASH;
};

/** Seconds as milliseconds, for a figure that is a few dozen or hundred of them. */
const millis = (key: string) => (results: Results) => {
  const value = results?.[key];
  return typeof value === "number" ? `${Math.round(value * 1000)} ms` : DASH;
};

/** A raw figure and the same one after the fitted temperatures, as `0.146 → 0.142`.
 *  A dash where it was not measured. */
const rawToCalibrated = (key: string) => (results: Results) => {
  const raw = results?.[key];
  const fitted = results?.[`${key}_calibrated`];
  if (typeof raw !== "number") return DASH;
  return typeof fitted === "number" ? `${raw.toFixed(3)} → ${fitted.toFixed(3)}` : raw.toFixed(3);
};

/** Seconds of first sound, in milliseconds: it is a few dozen of them. */
function firstAudio(results: Results) {
  const value = results?.first_audio_seconds;
  return typeof value === "number" ? `${Math.round(value * 1000)} ms` : DASH;
}

/** The voice a phrase was spoken in. A model that only copies a voice
 *  (Qwen3-TTS Base) is sent a recording instead of a name, and its result's
 *  settings say `task_type: Base` with the `ref_audio` it copied. */
function voice(results: Results, t: (key: string) => string) {
  const settings = (results?.settings ?? {}) as Record<string, unknown>;
  if (settings.task_type === "Base" || settings.ref_audio) return t("benchmarking.voiceCloned");
  return setting("voice")(results);
}

/** One column of a summary table: its heading, and how a result fills it. */
interface Column {
  label: string;
  cell: (results: Results, t: (key: string) => string) => string;
}

const DASH = "—";

/** A figure off the result, or a dash when it was not measured. */
const figure =
  (key: string, decimals = 1, suffix = "") =>
  (results: Results) => {
    const value = results?.[key];
    return typeof value === "number" ? `${formatNumber(value, decimals)}${suffix}` : DASH;
  };

/** What the benchmark asked for, as it was asked. */
const setting = (key: string) => (results: Results) => {
  const value = (results?.settings as Record<string, unknown> | undefined)?.[key];
  return typeof value === "number" || typeof value === "string" ? String(value) : DASH;
};

/** A clip's frame size: the one asked for, else the one the clip itself has. */
function clipSize(results: Results) {
  const asked = setting("size")(results);
  const made = results?.clip_size;
  return asked !== DASH ? asked : typeof made === "string" && made ? made : DASH;
}

/** Fewer readings of the node than this say nothing of how busy its GPU was:
 *  the server leaves those figures out (`MIN_HOST_SAMPLES`), and a result
 *  stored before it did still carries them — 0% and 12 W off one reading. */
const MIN_HOST_SAMPLES = 3;

/** A figure about the GPU's work, or a dash when the node was barely read. */
const whileRead =
  (cell: (results: Results) => string) =>
  (results: Results) => {
    const samples = results?.host_samples;
    return typeof samples === "number" && samples < MIN_HOST_SAMPLES ? DASH : cell(results);
  };

/** Fastest to slowest, when more than one was timed. */
function range(results: Results) {
  const low = results?.seconds_min;
  const high = results?.seconds_max;
  if (typeof low !== "number" || typeof high !== "number") return DASH;
  return `${formatNumber(low)}–${formatNumber(high)} s`;
}

/** A clip's length: its seconds, and its frames when they are known. */
function clipLength(results: Results) {
  const seconds = results?.clip_seconds;
  const frames = results?.clip_frames;
  const parts = [
    typeof seconds === "number" ? `${formatNumber(seconds)} s` : null,
    typeof frames === "number" ? `${frames} f` : null,
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : DASH;
}

/** Watt-hours span four orders of magnitude between a request of embeddings
 *  and a clip, so the digits follow the size. */
function energy(results: Results) {
  const value = results?.gpu_energy_wh_per_item;
  if (typeof value !== "number") return DASH;
  const text = value >= 10 ? value.toFixed(0) : value >= 0.1 ? value.toFixed(2) : value.toPrecision(2);
  return `${text} Wh`;
}

/** What the node did while the benchmark ran: the same for every kind, read
 *  by the server off the node rank zero is on. `energyLabel` names the item
 *  the energy is for. */
const host = (energyLabel: string): Column[] => [
  { label: "benchmarking.colPeakMemory", cell: figure("node_memory_peak_gb", 1, " GB") },
  { label: "benchmarking.colGpuMemory", cell: figure("gpu_memory_peak_gb", 1, " GB") },
  { label: "benchmarking.colGpuBusy", cell: whileRead(figure("gpu_utilization_mean", 0, "%")) },
  { label: "benchmarking.colGpuPower", cell: whileRead(figure("gpu_power_mean_w", 0, " W")) },
  { label: energyLabel, cell: whileRead(energy) },
  { label: "benchmarking.colReady", cell: figure("ready_seconds", 0, " s") },
];

/** The columns of each kind's table, in order. A kind has its own figures:
 *  one table of all of them was a row of dashes for every run but chat. */
const COLUMNS: Record<Kind, Column[]> = {
  chat: [
    { label: "benchmarking.colThroughput", cell: figure("throughput") },
    { label: "benchmarking.colPrefill", cell: figure("prefill_speed") },
    { label: "benchmarking.colLatency", cell: figure("latency_ms") },
    { label: "benchmarking.colDecode", cell: figure("decode_latency_ms") },
    ...host("benchmarking.colEnergyRun"),
  ],
  image: [
    { label: "benchmarking.colPerPicture", cell: figure("seconds_per_item", 1, " s") },
    { label: "benchmarking.colRange", cell: range },
    { label: "benchmarking.colPerMinute", cell: figure("items_per_minute") },
    { label: "benchmarking.size", cell: setting("size") },
    { label: "benchmarking.steps", cell: setting("steps") },
    { label: "benchmarking.colMegapixels", cell: figure("megapixels_per_second", 2) },
    { label: "benchmarking.colPerStep", cell: figure("seconds_per_step", 2, " s") },
    ...host("benchmarking.colEnergyPicture"),
  ],
  video: [
    { label: "benchmarking.colPerClip", cell: figure("seconds_per_item", 1, " s") },
    { label: "benchmarking.colClipLength", cell: clipLength },
    { label: "benchmarking.size", cell: clipSize },
    { label: "benchmarking.steps", cell: setting("steps") },
    { label: "benchmarking.colComputePerSecond", cell: figure("compute_seconds_per_clip_second", 1, " s") },
    { label: "benchmarking.colFramesPerSecond", cell: figure("frames_per_second", 2) },
    ...host("benchmarking.colEnergyClip"),
  ],
  embedding: [
    { label: "benchmarking.colRequestsPerSecond", cell: figure("requests_per_second") },
    { label: "benchmarking.colTextsPerSecond", cell: figure("texts_per_second") },
    { label: "benchmarking.colTokensPerSecond", cell: figure("tokens_per_second", 0) },
    { label: "benchmarking.colPerRequest", cell: figure("seconds_per_request", 3, " s") },
    { label: "benchmarking.batchSize", cell: setting("batch_size") },
    { label: "benchmarking.textWords", cell: setting("words") },
    { label: "benchmarking.colDimensions", cell: figure("dimensions", 0) },
    ...host("benchmarking.colEnergyRequest"),
  ],
  speech: [
    { label: "benchmarking.colPerRequest", cell: figure("seconds_per_item", 2, " s") },
    { label: "benchmarking.colAudioPerRequest", cell: figure("audio_seconds", 1, " s") },
    { label: "benchmarking.colWorkPerAudioSecond", cell: figure("compute_seconds_per_audio_second", 2, " s") },
    { label: "benchmarking.colFirstAudio", cell: firstAudio },
    { label: "benchmarking.colPerMinute", cell: figure("items_per_minute") },
    { label: "benchmarking.voice", cell: voice },
    ...host("benchmarking.colEnergyRequest"),
  ],
  transcription: [
    { label: "benchmarking.colPerRequest", cell: figure("seconds_per_item", 2, " s") },
    { label: "benchmarking.colAudioPerRequest", cell: figure("audio_seconds", 1, " s") },
    { label: "benchmarking.colWorkPerAudioSecond", cell: figure("compute_seconds_per_audio_second", 3, " s") },
    { label: "benchmarking.colWordErrorRate", cell: percent("word_error_rate") },
    { label: "benchmarking.language", cell: setting("language") },
    { label: "benchmarking.api", cell: setting("api") },
    ...host("benchmarking.colEnergyRequest"),
  ],
  music: [
    { label: "benchmarking.colPerTrack", cell: figure("seconds_per_item", 1, " s") },
    { label: "benchmarking.colTrackLength", cell: figure("audio_seconds", 1, " s") },
    { label: "benchmarking.colWorkPerTrackSecond", cell: figure("compute_seconds_per_audio_second", 2, " s") },
    { label: "benchmarking.api", cell: setting("api") },
    ...host("benchmarking.colEnergyTrack"),
  ],
  decision: [
    { label: "benchmarking.colAccuracy", cell: percent("accuracy") },
    { label: "benchmarking.colAccuracyChoice", cell: percent("accuracy_choice") },
    { label: "benchmarking.colAccuracyNoul", cell: percent("accuracy_noul") },
    { label: "benchmarking.colAccuracyScore", cell: percent("accuracy_score") },
    { label: "benchmarking.colBrier", cell: rawToCalibrated("brier") },
    { label: "benchmarking.colEce", cell: rawToCalibrated("ece") },
    { label: "benchmarking.colQuestionP50", cell: millis("question_seconds_p50") },
    { label: "benchmarking.colQuestionP95", cell: millis("question_seconds_p95") },
    { label: "benchmarking.colBatchP50", cell: millis("batch_seconds_p50") },
    { label: "benchmarking.colQuestionsPerMinute", cell: figure("items_per_minute", 0) },
    ...host("benchmarking.colEnergyQuestion"),
  ],
};

/** The figures of a picture, clip or embedding benchmark that a comparison
 * names in words; any other key is shown as it is spelt. */
const LABELLED_METRICS = new Set([
  "seconds_per_item",
  "seconds_min",
  "seconds_max",
  "items_per_minute",
  "items",
  "warmup_seconds",
  "requests_per_second",
  "texts_per_second",
  "tokens_per_second",
  "seconds_per_request",
  "requests",
  "texts",
  "tokens",
  "dimensions",
  "megapixels_per_second",
  "seconds_per_step",
  "clip_seconds",
  "clip_frames",
  "compute_seconds_per_clip_second",
  "frames_per_second",
  "node_memory_peak_gb",
  "node_memory_rise_gb",
  "gpu_memory_peak_gb",
  "gpu_utilization_mean",
  "gpu_utilization_peak",
  "gpu_power_mean_w",
  "gpu_energy_wh_per_item",
  "host_samples",
  "ready_seconds",
  "audio_seconds",
  "compute_seconds_per_audio_second",
  "first_audio_seconds",
  "sample_rate",
  "word_error_rate",
  "accuracy",
  "accuracy_choice",
  "accuracy_noul",
  "accuracy_score",
  "brier",
  "brier_calibrated",
  "ece",
  "ece_calibrated",
  "question_seconds_p50",
  "question_seconds_p95",
  "batch_seconds_p50",
  "batch_seconds_p95",
]);

/** The number a summary cell shows, for sorting: the first figure in it, or
 *  null for a dash. "4.8–4.9 s" sorts as 4.8, "1024x1024" as 1024. Pure. */
export function cellNumber(text: string): number | null {
  if (text === DASH) return null;
  const found = text.replace(/,/g, "").match(/-?\d+(?:\.\d+)?/);
  return found ? Number(found[0]) : null;
}

/** One kind's table in the summary, each column sorted on a click on its title. */
function SummaryTable({
  kind,
  heading,
  rows,
  engineOf,
}: {
  kind: Kind;
  heading: React.ReactNode;
  rows: [string, BenchmarkResult][];
  engineOf: (bench: BenchmarkResult) => string | null;
}) {
  const { t } = useI18n();
  const columns: Record<string, (row: [string, BenchmarkResult]) => number | string | Date | null> = {
    model: ([, bench]) => bench.recipe_name || bench.recipe_id,
    benchmarked: ([, bench]) => (bench.started_at ? new Date(bench.started_at) : null),
  };
  for (const column of COLUMNS[kind]) {
    columns[column.label] = ([, bench]) => cellNumber(column.cell(bench.results as Results, t));
  }
  const { sorted, sortable } = useSort(rows, columns);
  return (
    <section className="space-y-2" data-testid={`summary-${kind}`}>
      {heading}
      <Table>
        <THead>
          <Th {...sortable("model")}>{t("benchmarking.colModel")}</Th>
          {COLUMNS[kind].map((column) => (
            <Th key={column.label} numeric {...sortable(column.label)}>
              {t(column.label)}
            </Th>
          ))}
          <Th {...sortable("benchmarked")}>{t("benchmarking.colBenchmarked")}</Th>
        </THead>
        <tbody>
          {sorted.map(([rowKey, bench]) => (
            <Tr key={rowKey} data-testid={`summary-row-${rowKey}`}>
              <Td className="max-w-[220px] truncate font-medium">
                {bench.recipe_name || bench.recipe_id}
                {engineOf(bench) && (
                  <span className="block truncate text-[13px] font-normal text-muted">{engineOf(bench)}</span>
                )}
              </Td>
              {COLUMNS[kind].map((column) => (
                <Td key={column.label} numeric>
                  {column.cell(bench.results as Results, t)}
                </Td>
              ))}
              <Td className="text-muted">{new Date(bench.started_at).toLocaleDateString()}</Td>
            </Tr>
          ))}
        </tbody>
      </Table>
    </section>
  );
}

export default function BenchmarksPanel({
  benchmarks,
  loading,
  error,
  refetch,
}: BenchmarksPanelProps) {
  const { t, plural } = useI18n();
  const [view, setView] = useState<View>("history");
  const { data: latestByRecipe, loading: latestLoading } = useQuery(fetchLatestByRecipe);
  const [alertModal, setAlertModal] = useState<{ title: string; message: string } | null>(null);

  const [selectedRunIds, setSelectedRunIds] = useState<string[]>([]);
  const [comparisonResult, setComparisonResult] = useState<{
    runs: Record<string, BenchmarkResult>;
    comparison: Record<string, any>;
    run_ids: string[];
  } | null>(null);

  /** The run the operator asked to delete, held until they confirm. Kept as
   *  the record rather than the id so the dialog can name it. */
  const [deleteTarget, setDeleteTarget] = useState<BenchmarkResult | null>(null);

  /** What the list calls a run — the same fallback chain the row itself uses,
   *  so the dialog names it the way the operator just read it. */
  const runLabel = (bench: BenchmarkResult) =>
    bench.recipe_name || bench.recipe_id || bench.benchmark_id.slice(0, 8);

  const handleDelete = async () => {
    if (!deleteTarget) return;
    const id = deleteTarget.benchmark_id;
    try {
      await deleteBenchmark(id);
      setDeleteTarget(null);
      // A deleted run cannot stay in a comparison selection: the compare call
      // would 404 on an id that is no longer there.
      setSelectedRunIds((prev) => prev.filter((i) => i !== id));
      refetch();
    } catch (e) {
      // The dialog closes and the reason takes its place — a 409 ("still
      // running") is the one an operator most needs to read, and leaving the
      // confirm up behind an alert hides it.
      setDeleteTarget(null);
      setAlertModal({
        title: t("common.error"),
        message: e instanceof Error ? e.message : t("benchmarking.deleteFailed"),
      });
    }
  };

  const toggleSelectRun = (id: string) => {
    setSelectedRunIds((prev) =>
      prev.includes(id) ? prev.filter((i) => i !== id) : [...prev, id],
    );
  };

  const runComparison = async () => {
    if (selectedRunIds.length < 2) return;
    // Seconds for a picture are not set beside tokens a second; the server
    // refuses the same selection, in its own words.
    const kinds = new Set(
      (benchmarks ?? [])
        .filter((b) => selectedRunIds.includes(b.benchmark_id))
        .map((b) => kindOf(b.results as Results)),
    );
    if (kinds.size > 1) {
      setAlertModal({ title: t("runs.compare"), message: t("benchmarking.compareKinds") });
      return;
    }
    try {
      setComparisonResult(await compareRuns(selectedRunIds));
    } catch {
      setAlertModal({ title: t("common.error"), message: t("benchmarking.compareFailed") });
    }
  };

  const renderDiff = (pct: number) => {
    if (pct === 0) return <span className="text-muted">—</span>;
    return (
      <span className={`inline-flex items-center gap-0.5 ${pct > 0 ? "text-good" : "text-bad"}`}>
        {pct > 0 ? <TrendingUp size={14} /> : <TrendingDown size={14} />}
        {formatNumber(Math.abs(pct))}%
      </span>
    );
  };

  // ── History ────────────────────────────────────────────────────────────────

  const renderComparison = () =>
    comparisonResult && (
      <div className="space-y-3 rounded-md border border-line p-4" data-testid="comparison">
        <div className="flex items-center justify-between">
          <h3 className="flex items-center gap-2 text-[17px] font-semibold tracking-[-0.02em]">
            <BarChart3 size={20} className="text-blue2" />
            {t("benchmarking.comparison")}
          </h3>
          <IconButton
            size="sm"
            icon={X}
            label={t("common.close")}
            onClick={() => setComparisonResult(null)}
            className="border-transparent text-muted hover:border-line hover:text-text"
          />
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-[14px]">
            <thead>
              <tr className="border-b border-line">
                <th className="px-4 py-3 text-left font-medium text-muted">
                  {t("benchmarking.colMetric")}
                </th>
                {comparisonResult.run_ids.map((rid) => (
                  <th
                    key={rid}
                    className="min-w-[150px] px-4 py-3 text-left font-medium text-muted"
                  >
                    {comparisonResult.runs[rid]?.recipe_name || rid.slice(0, 8)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {Object.entries(comparisonResult.comparison).map(([metric, comp]: [string, any]) => {
                const values = comp.values;
                const differences = comp.differences || {};
                return (
                  <tr key={metric} className="border-b border-line">
                    <td className="px-4 py-3 font-medium">
                      {LABELLED_METRICS.has(metric)
                        ? t(`benchmarking.metric.${metric}`)
                        : metric.replace(/_/g, " ")}
                    </td>
                    {Object.entries(values).map(([rid, v]: [string, any]) => {
                      const diffs = Object.entries(differences).filter(([k]) => k.startsWith(rid));
                      return (
                        <td key={rid} className="px-4 py-3 font-mono">
                          <div>{formatNumber(v.value, 2)}</div>
                          {diffs.map(([diffKey, diff]: [string, any]) => (
                            <div key={diffKey} className="text-[13px] text-muted">
                              {renderDiff(diff.difference_pct)} vs {diffKey.replace(rid + "_vs_", "")}
                            </div>
                          ))}
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    );

  const renderHistory = () => (
    <div className="space-y-3">
      {selectedRunIds.length >= 2 && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-line p-3">
          <p className="text-[14px] font-medium">
            {plural("runs.selected", selectedRunIds.length)}
          </p>
          <div className="flex items-center gap-2">
            <Button size="sm" variant="primary" icon={BarChart3} onClick={runComparison}>
              {t("runs.compare")}
            </Button>
            <Button size="sm" onClick={() => setSelectedRunIds([])}>
              {t("common.clear")}
            </Button>
          </div>
        </div>
      )}

      {renderComparison()}

      <ErrorLine>{error}</ErrorLine>
      {benchmarks && benchmarks.length > 0 && (
        <div className="space-y-2">
          {benchmarks.map((bench) => (
            <div
              key={bench.benchmark_id}
              className="flex flex-wrap items-center gap-3 rounded-md border border-line bg-surface p-4"
            >
              <input
                type="checkbox"
                aria-label={runLabel(bench)}
                checked={selectedRunIds.includes(bench.benchmark_id)}
                onChange={() => toggleSelectRun(bench.benchmark_id)}
                className="cursor-pointer accent-[var(--blue)]"
              />
              <Flame size={16} className="shrink-0 text-blue2" />
              <div className="min-w-0 flex-1">
                <p className="truncate font-medium">{runLabel(bench)}</p>
                <p className="text-[13px] text-muted">
                  {new Date(bench.started_at).toLocaleDateString()}{" "}
                  {new Date(bench.started_at).toLocaleTimeString()}
                  {bench.recipe_id && <span className="ml-2">recipe: {bench.recipe_id}</span>}
                </p>
              </div>
              <StatusBadge status={bench.status} />
              {bench.baseline_id && (
                <span className="shrink-0 rounded-full border border-line px-2 py-0.5 text-[13px] font-medium text-muted">
                  {t("runs.vsBaseline")}
                </span>
              )}
              <IconButton
                size="sm"
                icon={Trash2}
                label={t("benchmarking.delete")}
                onClick={() => setDeleteTarget(bench)}
                className="border-transparent text-muted hover:border-line hover:text-bad"
              />
            </div>
          ))}
        </div>
      )}
      {benchmarks && benchmarks.length === 0 && !loading && !error && (
        <EmptyState icon={Flame} hint={t("benchmarking.emptyHint")}>
          {t("benchmarking.empty")}
        </EmptyState>
      )}
    </div>
  );

  // ── Summary ────────────────────────────────────────────────────────────────

  const renderSummary = () => {
    const latest = Object.entries(latestByRecipe ?? {});
    // A recipe measured on more than one engine has a row for each, and the
    // engine is then what tells its rows apart.
    const rowsOf = new Map<string, number>();
    for (const [, bench] of latest) {
      rowsOf.set(bench.recipe_id, (rowsOf.get(bench.recipe_id) ?? 0) + 1);
    }
    const engineOf = (bench: BenchmarkResult) => {
      const engine = (bench.results as Results)?.engine;
      return (rowsOf.get(bench.recipe_id) ?? 0) > 1 && typeof engine === "string" ? engine : null;
    };
    // One table for each kind that has a row; a kind nobody measured is not drawn.
    const groups = KINDS.map((group) => ({
      ...group,
      rows: latest.filter(([, bench]) => kindOf(bench.results as Results) === group.kind),
    })).filter((group) => group.rows.length > 0);
    const heading = (title: string) => (
      <h3 className="text-[13px] font-semibold uppercase tracking-[0.08em] text-muted">
        {t(title)}
      </h3>
    );
    return (
      <div className="space-y-3">
        {latestLoading && (
          <div className="flex justify-center py-20">
            <Spinner size="lg" label={t("common.loading")} />
          </div>
        )}
        {groups.length > 0 && (
          <>
            {/* A dozen columns do not survive 390px however they are scrolled:
                the model name goes off screen with the numbers, so the reader
                is swiping a table with no row labels. Under 900 each recipe is
                a card with its own numbers named. */}
            <div className="space-y-4 min-[900px]:hidden" data-testid="summary-cards">
              {groups.map(({ kind, title, rows }) => (
                <section key={kind} className="space-y-2">
                  {heading(title)}
                  {rows.map(([rowKey, bench]) => (
                    <div
                      key={rowKey}
                      className="rounded-md border border-line bg-surface p-4"
                      data-testid={`summary-card-${rowKey}`}
                    >
                      <p className="truncate font-medium">{bench.recipe_name || bench.recipe_id}</p>
                      {engineOf(bench) && (
                        <p className="truncate text-[13px] text-muted">{engineOf(bench)}</p>
                      )}
                      <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1.5 text-[13px]">
                        {COLUMNS[kind].map((column) => (
                          <div key={column.label} className="flex justify-between gap-2">
                            <dt className="text-muted">{t(column.label)}</dt>
                            <dd className="font-mono tabular-nums">
                              {column.cell(bench.results as Results, t)}
                            </dd>
                          </div>
                        ))}
                      </dl>
                      <p className="mt-2 text-[13px] text-muted">
                        {t("benchmarking.colBenchmarked")}{" "}
                        {new Date(bench.started_at).toLocaleDateString()}
                      </p>
                    </div>
                  ))}
                </section>
              ))}
            </div>

            <div className="hidden space-y-6 min-[900px]:block" data-testid="summary-table">
              {groups.map(({ kind, title, rows }) => (
                <SummaryTable
                  key={kind}
                  kind={kind}
                  heading={heading(title)}
                  rows={rows}
                  engineOf={engineOf}
                />
              ))}
            </div>
          </>
        )}
        {latestByRecipe && latest.length === 0 && !latestLoading && (
          <EmptyState icon={TableIcon} hint={t("benchmarking.noDataHint")}>
            {t("benchmarking.noData")}
          </EmptyState>
        )}
      </div>
    );
  };

  return (
    <div className="space-y-4">
      <Tabs
        variant="sections"
        label={t("benchmarking.title")}
        value={view}
        onChange={(id) => setView(id === "summary" ? "summary" : "history")}
        tabs={[
          { id: "history", label: t("benchmarking.history"), count: benchmarks?.length },
          {
            id: "summary",
            label: t("benchmarking.summary"),
            count: latestByRecipe ? Object.keys(latestByRecipe).length : undefined,
          },
        ]}
      />

      {loading && (
        <div className="flex justify-center py-20">
          <Spinner size="lg" label={t("common.loading")} />
        </div>
      )}
      {view === "history" ? renderHistory() : renderSummary()}

      {deleteTarget && (
        <ConfirmModal
          open={!!deleteTarget}
          onClose={() => setDeleteTarget(null)}
          onConfirm={handleDelete}
          title={t("benchmarking.deleteTitle")}
          message={t("benchmarking.deleteMessage", { name: runLabel(deleteTarget) })}
          confirmLabel={t("common.delete")}
          confirmVariant="danger"
        />
      )}

      {alertModal && (
        <AlertModal
          open={!!alertModal}
          onClose={() => setAlertModal(null)}
          title={alertModal.title}
          message={alertModal.message}
        />
      )}
    </div>
  );
}
