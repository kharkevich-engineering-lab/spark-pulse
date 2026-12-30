/** One benchmark: what it found, what it means and how it was run.
 *
 * It opens on one plain sentence, then three or four figures, each with a line
 * on what it means and which way is better. A chat benchmark then shows how
 * speed holds as users are added and how the first word slows as the prompt
 * grows, and every test it ran. After that: what the node did, the settings
 * used, the change against the previous benchmark of the same setup, the
 * report as stored, a link to the run, Run again with the same settings, and
 * Delete. Which figure is the result, at what condition and which way is
 * better are the server's; nothing here ranks or averages.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Flame, Trash2 } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { deleteBenchmark, fetchBenchmark, fetchBenchmarks, runBenchmark } from "@/lib/api";
import { useDeployments } from "@/hooks/useDeployments";
import { useQuery } from "@/hooks/useQuery";
import {
  Button,
  ConfirmModal,
  DetailHeader,
  EmptyState,
  ErrorLine,
  KeyValues,
  Section,
  Select,
  Skeleton,
  Stat,
  StatStrip,
  Table,
  Td,
  Th,
  THead,
  Tr,
  READING,
} from "@/ui";
import { measurable } from "@/components/NewBenchmarkDialog";
import BenchmarkChart from "@/components/BenchmarkChart";
import {
  benchmarkName,
  changeText,
  directionText,
  figureHelp,
  figureLabel,
  formatFigure,
  formatNumber,
  formatWhen,
  headlineText,
  progressPercent,
  verdictClass,
} from "@/lib/benchmarks";
import { cn } from "@/lib/utils";
import type { BenchmarkFigure, BenchmarkResult } from "@/lib/types";

const READ_MS = 3000;

/** The columns of a test table that give way on a phone: speed and the first
 *  word stay beside the users and the prompt, so nothing needs a sideways scroll. */
const WIDE_ONLY = "max-[599px]:hidden";

/** Tighter cells on a phone, and headings that may wrap, so four columns fit. */
const SNUG = "max-[599px]:px-2 max-[599px]:whitespace-normal";

/** A reading, or a dash for one the test did not return: never a zero. */
const figureOrDash = (value: number | null, unit?: string) => (value === null ? "—" : formatNumber(value, unit));

/** A figure's own words: its name, what it means, and which way is better. */
function FigureCell({ figure, kind }: { figure: BenchmarkFigure; kind: string }) {
  const { t } = useI18n();
  return (
    <Stat tip={t("tips.benchmarkDetailPage.headlineFigure")} label={figureLabel(figure.key, kind, t)} width="roomy" data-testid={`figure-${figure.key}`}>
      <p className={READING}>{formatFigure(figure)}</p>
      <p className="mt-1 text-[12.5px] text-muted">
        {figureHelp(figure.key, kind, t)}
        {figure.users ? ` ${t("benchmarking.atUsers", { users: figure.users })}` : ""}
      </p>
      <p className="mt-0.5 text-[12px] text-muted">{directionText(figure.direction, t)}</p>
    </Stat>
  );
}

function settingValue(value: unknown, yes: string): string {
  if (Array.isArray(value)) return value.map((v) => (typeof v === "number" ? formatNumber(v) : String(v))).join(", ");
  if (value === true) return yes;
  return typeof value === "number" ? formatNumber(value) : String(value);
}

export default function BenchmarkDetailPage() {
  const { id = "" } = useParams();
  const { t, plural, language } = useI18n();
  const navigate = useNavigate();
  const read = useCallback((signal?: AbortSignal) => fetchBenchmark(id, signal), [id]);
  const { data: bench, loading, error, refetch } = useQuery(read);
  const readAll = useCallback((signal?: AbortSignal) => fetchBenchmarks(signal), []);
  const { data: all } = useQuery(readAll); // silent-read: only the optional comparison list; the benchmark itself shows its failure
  const { deployments } = useDeployments();
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const measuring = bench?.view.state === "measuring";
  useEffect(() => {
    if (!measuring) return;
    const timer = setInterval(() => void refetch(), READ_MS);
    return () => clearInterval(timer);
  }, [measuring, refetch]);

  const partners = useMemo(
    () =>
      (all ?? []).filter(
        (b) => b.benchmark_id !== id && b.view.state === "measured" && b.view.kind === bench?.view.kind,
      ),
    [all, id, bench?.view.kind],
  );

  if (loading && !bench) {
    return <Skeleton variant="detail" label={t("common.loading")} />;
  }
  if (!bench) {
    return (
      <div>
        <DetailHeader backTo="/benchmarking" backLabel={t("benchmarking.back")} title={id} />
        <ErrorLine>{error}</ErrorLine>
        <EmptyState icon={Flame}>{t("benchmarking.noMatch")}</EmptyState>
      </div>
    );
  }

  const { view } = bench;
  const name = benchmarkName(bench);
  const sentence = headlineText(view, t);
  const change = changeText(view, t);
  const percent = progressPercent(view);
  const results = bench.results ?? {};
  const strip = view.figures.filter((f) => f.group !== "node");
  const headlineCards = strip.slice(0, 4);
  const more = strip.slice(4);
  const nodeFigures = view.figures.filter((f) => f.group === "node");
  const series = view.series ?? {};
  const where = [view.engine, view.nodes ? plural("benchmarking.nodes", view.nodes) : null];

  // Until the runs have been read nothing is known against this one, so the
  // button stays and the server answers.
  const runGone = deployments !== null && !measurable(deployments).some((run) => run.id === bench.deployment_id);

  const again = async (record: BenchmarkResult) => {
    setBusy(true);
    setProblem(null);
    try {
      const started = await runBenchmark({
        deployment_id: record.deployment_id,
        recipe_id: record.recipe_id,
        recipe_name: record.recipe_name,
        params: record.params,
      });
      void navigate(`/benchmarking/${encodeURIComponent(started.benchmark_id)}`);
    } catch (e) {
      setProblem(e instanceof Error ? e.message : t("benchmarking.runFailed"));
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setConfirm(false);
    try {
      await deleteBenchmark(bench.benchmark_id);
      void navigate("/benchmarking");
    } catch (e) {
      setProblem(e instanceof Error ? e.message : t("benchmarking.deleteFailed"));
    }
  };

  const settings: [string, string][] = [
    ...Object.entries(view.settings ?? {}).map(
      ([key, value]) => [t(`benchmarking.setting.${key}`), settingValue(value, t("benchmarking.yes"))] as [string, string],
    ),
    ...(view.engine ? [[t("benchmarking.setting.engine"), view.engine] as [string, string]] : []),
    ...(view.nodes ? [[t("benchmarking.setting.nodes"), String(view.nodes)] as [string, string]] : []),
    ...(typeof results.token_counting === "string"
      ? [[t("benchmarking.setting.tokens"), t(`benchmarking.tokenCounting.${results.token_counting}`)] as [string, string]]
      : []),
  ];

  return (
    <div className="space-y-4" data-testid={`benchmark-detail-${bench.benchmark_id}`}>
      <DetailHeader
        backTo="/benchmarking"
        backLabel={t("benchmarking.back")}
        title={name}
        subtitle={
          <span>
            {[t(`benchmarking.kind.${view.kind}`), ...where].filter(Boolean).join(" · ")} ·{" "}
            {t("benchmarking.ranAt", { when: formatWhen(bench.started_at, language) })} ·{" "}
            <Link to={`/jobs/${encodeURIComponent(bench.deployment_id)}`}>{t("benchmarking.openRun")}</Link>
          </span>
        }
        actions={
          <>
            <Button tip={t("tips.benchmarkDetailPage.delete")} variant="danger" icon={Trash2} onClick={() => setConfirm(true)} disabled={measuring}>
              {t("benchmarking.delete")}
            </Button>
            <Button tip={t("tips.benchmarkDetailPage.runAgain")} variant="primary" icon={Flame} loading={busy} disabled={measuring || runGone} onClick={() => void again(bench)}>
              {t("benchmarking.runAgain")}
            </Button>
          </>
        }
      />

      {runGone && !measuring && (
        <p className="text-[13px] text-muted" data-testid="run-again-reason">
          {t("benchmarking.runGone")} <Link to="/benchmarking">{t("benchmarking.runGonePick")}</Link>
        </p>
      )}
      <ErrorLine>{problem}</ErrorLine>

      {view.state === "measured" && (
        <div className="space-y-1">
          <p className="text-[18px] font-semibold leading-snug" data-testid="benchmark-sentence">
            {sentence}
          </p>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px]" data-testid="benchmark-change">
            {view.change ? (
              <span>
                {change && view.change.verdict !== "neutral" ? (
                  <span className={cn("font-medium", verdictClass(view.change.verdict))}>
                    {t("benchmarking.changeFrom", { change, when: formatWhen(view.change.previous_at, language) })}
                  </span>
                ) : (
                  t("benchmarking.changeFromNeutral", { when: formatWhen(view.change.previous_at, language) })
                )}{" "}
                <Link to={`/benchmarking/${encodeURIComponent(view.change.previous_id)}`}>{t("benchmarking.viewPrevious")}</Link>
              </span>
            ) : (
              <span className="text-muted">{t("benchmarking.noPrevious")}</span>
            )}
            {partners.length > 0 && (
              <Select
                className="py-0! min-[600px]:w-[300px]!"
                aria-label={t("benchmarking.compareWith")}
                value=""
                onChange={(e) => {
                  if (e.target.value) void navigate(`/benchmarking/compare?ids=${encodeURIComponent(id)},${encodeURIComponent(e.target.value)}`);
                }}
              >
                <option value="">{t("benchmarking.compareWithNone")}</option>
                {partners.map((b) => (
                  <option key={b.benchmark_id} value={b.benchmark_id}>
                    {benchmarkName(b)} · {formatWhen(b.started_at, language)}
                  </option>
                ))}
              </Select>
            )}
          </div>
        </div>
      )}
      {view.state === "measuring" && (
        <div data-testid="benchmark-measuring">
          <p className="animate-pulse text-[16px] text-blue2">
            {percent === null ? t("benchmarking.measuring") : t("benchmarking.measuringPercent", { percent })}
          </p>
          {percent !== null && (
            <div className="mt-1 h-1.5 max-w-[420px] overflow-hidden rounded-full bg-bg2">
              <div role="progressbar" aria-valuenow={percent} aria-label={t("benchmarking.measuring")} className="h-full bg-blue-cta" style={{ width: `${percent}%` }} />
            </div>
          )}
        </div>
      )}
      {view.state === "failed" && (
        <ErrorLine>
          {view.reason ? t("benchmarking.failedWhy", { reason: view.reason }) : t("benchmarking.failedNoReason")}
        </ErrorLine>
      )}
      {view.state === "nothing" && (
        <p className="rounded-sm border border-warning/30 bg-warning/10 p-3 text-[14px] text-warning" data-testid="benchmark-nothing">
          {t("benchmarking.measuredNothing")}
        </p>
      )}

      {headlineCards.length > 0 && (
        <StatStrip data-testid="benchmark-figures">
          {headlineCards.map((f) => (
            <FigureCell key={f.key} figure={f} kind={view.kind} />
          ))}
        </StatStrip>
      )}
      {more.length > 0 && (
        <Section title={t("benchmarking.moreFigures")} bodyClassName="space-y-0">
          <KeyValues
            items={more.map((f) => [figureLabel(f.key, view.kind, t), `${formatFigure(f)} · ${directionText(f.direction, t)}`])}
          />
        </Section>
      )}

      {(series.by_users || series.by_context) && (
        <Section title={t("benchmarking.sectionCharts")}>
          <div className={cn("grid gap-6", series.by_users && series.by_context && "min-[900px]:grid-cols-2")} data-testid="benchmark-charts">
            {series.by_users && (
              <BenchmarkChart
                data-testid="chart-users"
                title={t("benchmarking.chartUsers")}
                xLabel={t("benchmarking.chartUsersX")}
                unit={t("benchmarking.chartUsersUnit")}
                at={series.by_users.map((p) => p.users)}
                lines={[
                  { name: t("benchmarking.lineTotal"), values: series.by_users.map((p) => p.total_tps) },
                  { name: t("benchmarking.linePer"), values: series.by_users.map((p) => p.per_user_tps), dashed: true },
                ]}
              />
            )}
            {series.by_context && (
              <BenchmarkChart
                data-testid="chart-context"
                title={t("benchmarking.chartContext")}
                xLabel={t("benchmarking.chartContextX")}
                unit={t("benchmarking.chartContextUnit")}
                spread="value"
                at={series.by_context.map((p) => p.context_tokens)}
                formatAt={(x) => formatNumber(x)}
                lines={[{ name: t("benchmarking.lineFirst"), values: series.by_context.map((p) => p.first_token_seconds) }]}
              />
            )}
          </div>
        </Section>
      )}

      {view.tests && view.tests.length > 0 && (
        <Section title={t("benchmarking.sectionTests")} flush>
          <Table data-testid="benchmark-tests">
            <THead>
              <Th tip={t("tips.benchmarkDetailPage.testUsers")} numeric className={SNUG}>{t("benchmarking.colUsers")}</Th>
              <Th tip={t("tips.benchmarkDetailPage.testPrompt")} numeric className={SNUG}>{t("benchmarking.colPrompt")}</Th>
              <Th tip={t("tips.benchmarkDetailPage.testSpeed")} numeric className={SNUG}>{t("benchmarking.colTotal")}</Th>
              <Th tip={t("tips.benchmarkDetailPage.testFirstWord")} numeric className={SNUG}>{t("benchmarking.colFirst")}</Th>
              <Th tip={t("tips.benchmarkDetailPage.testReply")} numeric className={WIDE_ONLY}>{t("benchmarking.colReply")}</Th>
              <Th tip={t("tips.benchmarkDetailPage.testReading")} numeric className={WIDE_ONLY}>{t("benchmarking.colRead")}</Th>
              <Th tip={t("tips.benchmarkDetailPage.testPeak")} numeric className={WIDE_ONLY}>{t("benchmarking.colPeak")}</Th>
            </THead>
            <tbody>
              {view.tests.map((row, i) => (
                <Tr key={i}>
                  <Td numeric mono className="max-[599px]:px-2">{row.users}</Td>
                  <Td numeric mono className="max-[599px]:px-2">{formatNumber(row.context_tokens)}</Td>
                  <Td numeric mono className="max-[599px]:px-2">{figureOrDash(row.total_tps)}</Td>
                  <Td numeric mono className="max-[599px]:px-2">{figureOrDash(row.first_token_seconds, "s")}</Td>
                  <Td numeric mono className={WIDE_ONLY}>{row.reply_tokens === null ? "—" : formatNumber(row.reply_tokens)}</Td>
                  <Td numeric mono className={WIDE_ONLY}>{figureOrDash(row.prefill_tps)}</Td>
                  <Td numeric mono className={WIDE_ONLY}>{figureOrDash(row.peak_tps)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </Section>
      )}

      <div className="grid items-start gap-4 min-[900px]:grid-cols-2">
        {nodeFigures.length > 0 && (
          <Section title={t("benchmarking.sectionNode")}>
            <KeyValues items={nodeFigures.map((f) => [figureLabel(f.key, view.kind, t), formatFigure(f)])} />
          </Section>
        )}
        {settings.length > 0 && (
          <Section title={t("benchmarking.sectionSettings")}>
            <KeyValues items={settings} />
          </Section>
        )}
      </div>

      <Section title={t("benchmarking.sectionRaw")}>
        <details>
          <summary className="cursor-pointer text-[13px] text-muted">{t("benchmarking.rawHint")}</summary>
          <pre className="mt-2 max-h-[420px] overflow-auto rounded-sm bg-bg2 p-3 font-mono text-[12px]" data-testid="benchmark-raw">
            {JSON.stringify(bench.results, null, 2)}
          </pre>
        </details>
      </Section>

      {confirm && (
        <ConfirmModal
          open
          onClose={() => setConfirm(false)}
          onConfirm={() => void remove()}
          title={t("benchmarking.deleteTitle")}
          message={t("benchmarking.deleteMessage", { name })}
          confirmLabel={t("benchmarking.delete")}
          confirmVariant="danger"
        />
      )}
    </div>
  );
}
