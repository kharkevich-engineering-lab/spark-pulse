/** Benchmarks: how fast is each model here?
 *
 * One row per benchmark, newest first. A row says what was measured (the
 * recipe, its engine and how many nodes), the result in words with its unit and
 * condition, how that moved from the previous benchmark of the same setup, and
 * when. A running one shows how far it is; a failed one says why in the row; one
 * that measured nothing says so rather than showing a blank figure. The whole
 * row opens the benchmark's own page (`BenchmarkDetailPage`).
 *
 * Two rows ticked can be compared on a page of their own, addressed by URL
 * (`BenchmarkComparePage`). Every figure, its direction and the change are the
 * server's (`benchmark_figures`); this page only says them.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Flame } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { useConfig } from "@/lib/config";
import { fetchBenchmarks } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import { useDeployments } from "@/hooks/useDeployments";
import { Button, EmptyState, ErrorLine, PageHeader, SearchInput, Skeleton, Tabs, Toolbar, matchesQuery, Tip, tabTips } from "@/ui";
import BenchmarkLauncher from "@/components/BenchmarkLauncher";
import NewBenchmarkDialog from "@/components/NewBenchmarkDialog";
import {
  benchmarkName,
  changeText,
  formatWhen,
  headlineText,
  latestMeasured,
  progressPercent,
  verdictClass,
} from "@/lib/benchmarks";
import { cn } from "@/lib/utils";
import type { BenchmarkResult, Deployment } from "@/lib/types";

/** How often a list with a benchmark in it is read again, in ms. */
export const BENCHMARKS_POLL_MS = 3000;

/** The newest measured benchmark of each recipe on each engine. */
export function latestPerModel(benchmarks: readonly BenchmarkResult[]): BenchmarkResult[] {
  const seen = new Set<string>();
  const kept: BenchmarkResult[] = [];
  for (const bench of benchmarks) {
    if (bench.view.state !== "measured") continue;
    const key = `${bench.recipe_id}@${bench.view.engine ?? ""}`;
    if (seen.has(key)) continue;
    seen.add(key);
    kept.push(bench);
  }
  return kept;
}

function Row({
  bench,
  language,
  selected,
  onSelect,
}: {
  bench: BenchmarkResult;
  language: string;
  selected: boolean;
  onSelect: () => void;
}) {
  const { t, plural } = useI18n();
  const { view } = bench;
  const name = benchmarkName(bench);
  const percent = progressPercent(view);
  const sentence = headlineText(view, t);
  const change = changeText(view, t);
  const where = [view.engine, view.nodes ? plural("benchmarking.nodes", view.nodes) : null].filter(Boolean).join(" · ");

  return (
    <li
      data-testid={`benchmark-${bench.benchmark_id}`}
      className="flex items-stretch border-b border-line last:border-b-0 hover:bg-[color-mix(in_srgb,var(--text)_4%,transparent)]"
    >
      <label className="flex shrink-0 cursor-pointer items-center px-3">
        <Tip text={t("tips.benchmarksPage.pickForCompare")}><input
          type="checkbox"
          className="accent-[var(--blue)]"
          checked={selected}
          onChange={onSelect}
          aria-label={t("benchmarking.selectForCompare", { name })}
        /></Tip>
      </label>
      <Link
        to={`/benchmarking/${encodeURIComponent(bench.benchmark_id)}`}
        className="grid min-w-0 flex-1 gap-x-4 gap-y-1 py-3 pr-4 no-underline hover:no-underline min-[900px]:grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)_8.5rem]"
      >
        <span className="min-w-0">
          <span className="block truncate text-[14px] font-semibold text-text">{name}</span>
          <span className="block truncate text-[12.5px] text-muted">
            {[t(`benchmarking.kind.${view.kind}`), where].filter(Boolean).join(" · ")}
          </span>
        </span>
        <span className="min-w-0 text-[14px]">
          {view.state === "measured" && (
            <>
              <span className="block text-text">{sentence}</span>
              {change && <span className={cn("block text-[12.5px]", verdictClass(view.change?.verdict))}>{change}</span>}
            </>
          )}
          {view.state === "measuring" && (
            <span className="block">
              <span className="block animate-pulse text-blue2">
                {percent === null ? t("benchmarking.measuring") : t("benchmarking.measuringPercent", { percent })}
              </span>
              {percent !== null && (
                <span className="mt-1 block h-1.5 max-w-[320px] overflow-hidden rounded-full bg-bg2">
                  <span
                    role="progressbar"
                    aria-label={t("benchmarking.measuringPercent", { percent })}
                    aria-valuenow={percent}
                    className="block h-full bg-blue-cta transition-all"
                    style={{ width: `${percent}%` }}
                  />
                </span>
              )}
            </span>
          )}
          {view.state === "failed" && (
            <span className="line-clamp-2 text-bad">
              {view.reason ? t("benchmarking.failedRow", { reason: view.reason }) : t("benchmarking.failedNoReason")}
            </span>
          )}
          {view.state === "nothing" && <span className="text-muted">{t("benchmarking.nothingRow")}</span>}
        </span>
        <span className="whitespace-nowrap text-[12.5px] text-muted min-[900px]:text-right">
          {formatWhen(bench.started_at, language)}
        </span>
      </Link>
    </li>
  );
}

export default function BenchmarksPage() {
  const { t, language } = useI18n();
  const { config } = useConfig();
  const navigate = useNavigate();
  const { deployments } = useDeployments();
  const read = useCallback((signal?: AbortSignal) => fetchBenchmarks(signal), []);
  const { data, loading, error, refetch } = useQuery(read);
  const benchmarks = useMemo(() => data ?? [], [data]);

  const measuring = benchmarks.some((b) => b.view.state === "measuring");
  useEffect(() => {
    if (!measuring) return;
    const timer = setInterval(() => void refetch(), BENCHMARKS_POLL_MS);
    return () => clearInterval(timer);
  }, [measuring, refetch]);

  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("all");
  const [scope, setScope] = useState<"all" | "latest">("all");
  const [selected, setSelected] = useState<string[]>([]);
  const [picking, setPicking] = useState(false);
  const [target, setTarget] = useState<Deployment | null>(null);

  const kinds = useMemo(() => [...new Set(benchmarks.map((b) => b.view.kind))], [benchmarks]);
  const hasRepeats = latestPerModel(benchmarks).length < benchmarks.filter((b) => b.view.state === "measured").length;

  const shown = useMemo(() => {
    const base = scope === "latest" ? latestPerModel(benchmarks) : benchmarks;
    return base.filter(
      (b) =>
        (kind === "all" || b.view.kind === kind) &&
        matchesQuery(query, b.recipe_name, b.recipe_id, b.view.engine, b.view.model),
    );
  }, [benchmarks, kind, scope, query]);

  const toggle = (id: string) =>
    setSelected((now) => (now.includes(id) ? now.filter((x) => x !== id) : [...now, id]));
  // Ticked and still in the list, in the order they were ticked: another
  // person may have deleted one since.
  const chosen = selected.flatMap((id) => benchmarks.find((b) => b.benchmark_id === id) ?? []);
  const sameKind = new Set(chosen.map((b) => b.view.kind)).size <= 1;

  return (
    <div className="space-y-4">
      <PageHeader
        eyebrow={t("nav.benchmarks")}
        title={t("benchmarking.title")}
        description={t("benchmarking.count", { count: benchmarks.length })}
        actions={
          <Button tip={t("tips.benchmarksPage.newBenchmark")} variant="primary" icon={Flame} onClick={() => setPicking(true)}>
            {t("benchmarking.newBenchmark")}
          </Button>
        }
      />

      <Toolbar>
        <SearchInput tip={t("tips.benchmarksPage.searchBenchmarks")} value={query} onChange={setQuery} label={t("benchmarking.search")} clearLabel={t("common.clear")} />
        {kinds.length > 1 && (
          <Tabs
            label={t("benchmarking.title")}
            value={kind}
            onChange={setKind}
            tabs={tabTips([
              { id: "all", label: t("benchmarking.allKinds"), count: benchmarks.length },
              ...kinds.map((k) => ({
                id: k,
                label: t(`benchmarking.kind.${k}`),
                count: benchmarks.filter((b) => b.view.kind === k).length,
              })),
            ], { all: t("tips.benchmarksPage.kindAll"), chat: t("tips.benchmarksPage.kindChat"), image: t("tips.benchmarksPage.kindImage"), video: t("tips.benchmarksPage.kindVideo"), embedding: t("tips.benchmarksPage.kindEmbedding"), speech: t("tips.benchmarksPage.kindSpeech"), transcription: t("tips.benchmarksPage.kindTranscription"), music: t("tips.benchmarksPage.kindMusic"), decision: t("tips.benchmarksPage.kindDecision") })}
          />
        )}
        {hasRepeats && (
          <Tabs
            label={t("benchmarking.latestOnly")}
            value={scope}
            onChange={(id) => setScope(id as "all" | "latest")}
            tabs={tabTips([
              { id: "all", label: t("benchmarking.allResults") },
              { id: "latest", label: t("benchmarking.latestOnly") },
            ], { all: t("tips.benchmarksPage.scopeAll"), latest: t("tips.benchmarksPage.scopeLatest") })}
          />
        )}
      </Toolbar>

      {chosen.length > 0 && (
        <div className="flex flex-wrap items-center gap-2" data-testid="compare-bar">
          {sameKind ? (
            <Button tip={t("tips.benchmarksPage.compareSelected")}
              size="sm"
              variant="primary"
              disabled={chosen.length < 2}
              onClick={() => navigate(`/benchmarking/compare?ids=${chosen.map((b) => encodeURIComponent(b.benchmark_id)).join(",")}`)}
            >
              {t("benchmarking.compareSelected", { count: chosen.length })}
            </Button>
          ) : (
            <ErrorLine>{t("benchmarking.compare.kinds")}</ErrorLine>
          )}
          <Button tip={null} size="sm" onClick={() => setSelected([])}>
            {t("benchmarking.clearSelection")}
          </Button>
        </div>
      )}

      <ErrorLine>{error ? t("readErrors.failed", { what: t("nav.benchmarks"), error }) : null}</ErrorLine>
      {loading && data === null && <Skeleton variant="table" label={t("common.loading")} />}

      {data !== null && benchmarks.length === 0 && (
        <EmptyState icon={Flame} hint={t("benchmarking.emptyHint")}>
          {t("benchmarking.empty")}
        </EmptyState>
      )}
      {benchmarks.length > 0 && shown.length === 0 && (
        <EmptyState icon={Flame} hint={t("benchmarking.noMatchHint")}>
          {t("benchmarking.noMatch")}
        </EmptyState>
      )}
      {shown.length > 0 && (
        <ul className="overflow-hidden rounded-md border border-line bg-surface" data-testid="benchmark-list">
          {shown.map((b) => (
            <Row
              key={b.benchmark_id}
              bench={b}
              language={language}
              selected={selected.includes(b.benchmark_id)}
              onSelect={() => toggle(b.benchmark_id)}
            />
          ))}
        </ul>
      )}

      {picking && (
        <NewBenchmarkDialog
          runs={deployments ?? []}
          onClose={() => setPicking(false)}
          onPick={(run) => {
            setPicking(false);
            setTarget(run);
          }}
        />
      )}
      {target && (
        <BenchmarkLauncher
          run={target}
          enabled={config?.benchmarking_enabled ?? false}
          tool={config?.benchmarking_tool}
          previous={latestMeasured(benchmarks, target.recipe_id)}
          onClose={() => setTarget(null)}
          onStarted={(started) => navigate(`/benchmarking/${encodeURIComponent(started.benchmark_id)}`)}
        />
      )}
    </div>
  );
}
