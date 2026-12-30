/** One run, on a page of its own: `/jobs/:id`.
 *
 * It was a panel beside the Runs table — and before that a card that expanded
 * in place. Both put a second scrolling column inside a scrolling page: the
 * log, the ranks, the engine's metrics and the event timeline stacked into one
 * tall box, with the list it was opened from squeezed beside it. So a run has
 * an address, a back link, and three tabs, none of them long:
 *
 * - **Overview** — how it is doing (how long it has served, the latest
 *   benchmark, the engine's metrics), what it is made of and where its ranks
 *   are, beside what it just did.
 * - **Logs** — the stream, in a terminal-sized box: a log is the one thing
 *   that is allowed a scroll of its own.
 * - **Events** — the stored timeline, with the live frames merged onto it.
 *
 * The tab is `?tab=`, so a link can open the logs directly. Everything here is
 * read for this one run only: its ranks' live state, its metrics window and
 * its history cost a request each, and nobody pays for runs nobody opened.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Flame, FlaskConical, Terminal } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { useConfig } from "@/lib/config";
import { playable } from "@/lib/playground";
import {
  connectLogStream,
  fetchBenchmarks,
  fetchDeployment,
  fetchDeploymentEvents,
  fetchEngineMetrics,
  fetchNodes,
  removeDeployment,
  stopDeployment,
} from "@/lib/api";
import { EventType, eventFromFrame, latestPullProgress, mergeEvents } from "@/lib/operations";
import type { DeploymentEvent } from "@/lib/operations";
import { benchmarkKind, cn, formatSize } from "@/lib/utils";
import { usePageVisible } from "@/hooks/usePageVisible";
import { useQuery } from "@/hooks/useQuery";
import LoraList from "@/components/LoraList";
import ReadError from "@/components/ReadError";
import { useDeployments, isLiveRun } from "@/hooks/useDeployments";
import {
  AlertModal,
  Button,
  ConfirmModal,
  DetailHeader,
  EmptyState,
  ErrorLine,
  READING,
  Section,
  Stat,
  StatStrip,
  StatusBadge,
  Tabs,
  isSettling,
  Skeleton, tabTips } from "@/ui";
import EventStreamViewer from "@/components/EventStreamViewer";
import RankList, { hasRanksToShow } from "@/components/RankList";
import EngineMetricsPanel from "@/components/EngineMetrics";
import ServesChip from "@/components/ServesChip";
import BenchmarkLauncher from "@/components/BenchmarkLauncher";
import { CurlExample, Endpoint, endpointUrl, firstWordReading, placement } from "@/components/RunRow";
import { runTiming, teardownIcon, teardownKind, teardownLabel, throughputOf } from "@/components/RunsTable";
import type { BenchmarkResult, Deployment, EngineMetricsWindow } from "@/lib/types";

/** How often a running run's per-rank state is re-read, in ms. Matches the
 *  list's own poll so the two never drift by more than one interval. */
const RANK_POLL_MS = 10000;
/** How often a run mid-change is re-read, until it settles. */
const SETTLING_POLL_MS = 1500;

/** How often the engine's metrics window is re-read, in ms. The backend
 *  sampler's own cadence: reading faster returns the same window twice. */
const METRICS_POLL_MS = 5000;

/** How many stored events are read. One page, newest first. */
const EVENT_HISTORY_LIMIT = 200;
/** How many of the latest events Overview shows beside the details. */
const RECENT_EVENTS = 12;

function clockOf(iso: string): string {
  const d = new Date(iso);
  return Number.isFinite(d.getTime())
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
    : "";
}

/** How many log lines are kept in the browser. */
const LOG_LINES = 500;

const HOST_EVENT_TYPES = new Set<string>([
  EventType.HOST_EVENT,
  EventType.HOST_STALL,
  EventType.HOST_OOM_KILL,
  EventType.HOST_RDMA_FAILURE,
]);

/** What a host event is: the kind it carries, else the one its type stands for
 *  (a stored timeline from before the kind was sent still reads right). */
function hostKindOf(e: DeploymentEvent): string {
  const kind = e.metadata?.kind;
  if (typeof kind === "string" && kind) return kind;
  switch (e.event_type) {
    case EventType.HOST_STALL:
      return "mem.reclaim_stall";
    case EventType.HOST_OOM_KILL:
      return "mem.oom_kill";
    case EventType.HOST_RDMA_FAILURE:
      return "net.rdma_reg_mr_failed";
    default:
      return "other";
  }
}

const TABS = ["overview", "logs", "events"] as const;
type DetailTab = (typeof TABS)[number];

export default function RunDetailPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const { t } = useI18n();
  const { config } = useConfig();
  const benchmarkingEnabled = config?.benchmarking_enabled ?? false;

  const [params, setParams] = useSearchParams();
  const asked = params.get("tab");
  const tab: DetailTab = (TABS as readonly string[]).includes(asked ?? "") ? (asked as DetailTab) : "overview";
  const setTab = (next: string) =>
    setParams(
      (prev) => {
        const out = new URLSearchParams(prev);
        if (next === "overview") out.delete("tab");
        else out.set("tab", next);
        return out;
      },
      { replace: true },
    );

  const { deployments, loading, error, refetch, events, clearEvents } = useDeployments();
  const run = deployments?.find((d) => d.id === id) ?? null;
  const pull = run?.status === "pulling" ? latestPullProgress(events).get(id) : undefined;

  // ── The latest benchmark, which is what the figures say ──────────────────
  const readBenchmarks = useCallback(
    (signal?: AbortSignal): Promise<BenchmarkResult[]> =>
      benchmarkingEnabled ? fetchBenchmarks(signal) : Promise.resolve([]),
    [benchmarkingEnabled],
  );
  const { data: benchmarks, error: benchmarksError, refetch: refetchBenchmarks } = useQuery(readBenchmarks);
  const benchmark = useMemo(() => {
    let latest: BenchmarkResult | undefined;
    for (const bench of benchmarks ?? []) {
      if (bench.deployment_id !== id) continue;
      if (!latest || new Date(bench.started_at) > new Date(latest.started_at)) latest = bench;
    }
    return latest;
  }, [benchmarks, id]);
  const measuring = benchmark?.status === "running";
  useEffect(() => {
    if (!measuring) return;
    const timer = setInterval(() => refetchBenchmarks(), 3000);
    return () => clearInterval(timer);
  }, [measuring, refetchBenchmarks]);

  // ── A change in flight is watched closely ────────────────────────────────
  // "Stopping…" is settled by one event, and a page that misses it — a stream
  // reconnecting, a frame landing before the record is written — would sit on
  // "Stopping…" until the list's ten-second poll. While the run is mid-change
  // the page re-reads it every 1.5 s, and stops as soon as it has settled.
  const settlingNow = run ? isSettling(run.sync, run.phase) || run.sync === "in_progress" : false;
  useEffect(() => {
    if (!settlingNow) return;
    const timer = setInterval(refetch, SETTLING_POLL_MS);
    return () => clearInterval(timer);
  }, [settlingNow, refetch]);

  // ── The ranks' live state, only while it is running ──────────────────────
  // A pending run has no containers yet and a stopped one has none by design;
  // inspecting either would paint every rank red for saying what the badge
  // already says. A failed read leaves the list's ranks standing.
  const running = run?.status === "running";
  const [detail, setDetail] = useState<Deployment | null>(null);
  const wantedRef = useRef<string | null>(null);
  wantedRef.current = running ? id : null;
  const loadDetail = useCallback((which: string) => {
    if (wantedRef.current !== which) return;
    fetchDeployment(which)
      .then((dep) => {
        if (wantedRef.current === which) setDetail(dep);
      })
      // A missed poll keeps the ranks the list gave and says nothing: the next
      // poll is seconds away, and the list's ranks are what the page had.
      .catch(() => {});
  }, []);
  useEffect(() => {
    setDetail(null);
    if (!running) return;
    loadDetail(id);
    const timer = setInterval(() => loadDetail(id), RANK_POLL_MS);
    return () => clearInterval(timer);
  }, [running, id, loadDetail]);
  const ranks = detail && detail.id === id ? detail : null;

  // ── The engine's metrics window ──────────────────────────────────────────
  // Asked for whatever the state: a stopped run answers "there is no engine
  // to ask", which is worth showing. A missed poll keeps the last window.
  const [metrics, setMetrics] = useState<EngineMetricsWindow | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(true);
  const [metricsError, setMetricsError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    setMetrics(null);
    setMetricsLoading(true);
    setMetricsError(null);
    const load = () =>
      fetchEngineMetrics(id)
        .then((w) => {
          if (!alive) return;
          // A window is only ever this run's: one for another run is dropped.
          setMetrics(w && w.deployment_id === id ? w : null);
          setMetricsLoading(false);
          setMetricsError(null);
        })
        .catch((e: unknown) => {
          if (!alive) return;
          setMetricsLoading(false);
          setMetricsError(e instanceof Error ? e.message : String(e));
        });
    void load();
    const timer = setInterval(load, METRICS_POLL_MS);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [id]);

  // ── The stored timeline, read once; live frames land on top of it ────────
  const [history, setHistory] = useState<{ events: DeploymentEvent[]; total: number } | null>(null);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyError, setHistoryError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    setHistory(null);
    setHistoryLoading(true);
    setHistoryError(null);
    fetchDeploymentEvents(id, { limit: EVENT_HISTORY_LIMIT })
      .then((page) => {
        if (!alive) return;
        setHistory({ events: page.events.map(eventFromFrame), total: page.total });
        setHistoryLoading(false);
      })
      .catch((e: unknown) => {
        // The live frames alone, which is what the panel had before the store;
        // the panel says the stored ones could not be read.
        if (!alive) return;
        setHistoryLoading(false);
        setHistoryError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      alive = false;
    };
  }, [id]);
  const timeline = useMemo(() => {
    const merged = mergeEvents(
      events.filter((e) => e.resource === id),
      history?.events ?? [],
    );
    return { events: merged, total: Math.max(history?.total ?? 0, merged.length) };
  }, [events, history, id]);
  const hostEvents = useMemo(() => timeline.events.filter((e) => HOST_EVENT_TYPES.has(e.event_type)), [timeline]);

  // ── The log stream, for as long as the page is open and looked at ────────
  const [logs, setLogs] = useState<string[]>([]);
  const [streaming, setStreaming] = useState(true);
  const logRef = useRef<HTMLDivElement | null>(null);
  const pinnedRef = useRef(true);
  const visible = usePageVisible();
  /** The run whose log is complete, so there is nothing to reopen. */
  const endedRef = useRef<string | null>(null);
  /** The marker for skipped lines, kept in a ref so a language change does not
   *  reopen the stream. */
  const gapNote = useRef("");
  gapNote.current = t("streams.logGap");
  const repeatNote = useRef("");
  repeatNote.current = t("streams.logRepeated");
  useEffect(() => {
    endedRef.current = null;
    setLogs([]);
    setStreaming(true);
    pinnedRef.current = true;
  }, [id]);
  useEffect(() => {
    if (!visible || endedRef.current === id) return;
    // A stream starts with the log so far, so its first line replaces what an
    // earlier one left here rather than following it.
    let first = true;
    const stop = connectLogStream(id, (event, data) => {
      if (event === "log") {
        const fresh = first;
        first = false;
        setLogs((prev) => fresh ? [(data as { text: string }).text] : [...prev.slice(-(LOG_LINES - 1)), (data as { text: string }).text]);
      } else if (event === "gap") {
        // Lines went by between two polls of the log, or a window of one
        // repeating line hides whether new ones arrived; mark where.
        const note = (data as { reason?: string }).reason === "repeated" ? repeatNote.current : gapNote.current;
        setLogs((prev) => [...prev.slice(-(LOG_LINES - 1)), `… ${note}`]);
      } else if (event === "status") {
        refetch();
        loadDetail(id);
      } else if (event === "end") {
        // The run is no longer serving; the connection has closed itself.
        endedRef.current = id;
        setStreaming(false);
      }
    });
    return () => stop?.();
  }, [id, visible, refetch, loadDetail]);
  // Follow the tail only while the reader is at the bottom.
  useEffect(() => {
    const el = logRef.current;
    if (el && pinnedRef.current) el.scrollTop = el.scrollHeight;
  }, [logs, tab]);
  const onLogScroll = () => {
    const el = logRef.current;
    if (el) pinnedRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  };

  // ── Actions ───────────────────────────────────────────────────────────────
  const { data: nodes } = useQuery(fetchNodes); // silent-read: a run is then placed by its node's address
  const [confirming, setConfirming] = useState(false);
  const [benchmarkOpen, setBenchmarkOpen] = useState(false);
  const [alert, setAlert] = useState<{ title: string; message: string } | null>(null);

  const teardown = async (target: Deployment) => {
    const kind = teardownKind(target);
    try {
      await (kind === "remove" ? removeDeployment(target.id) : stopDeployment(target.id));
      // A removed record has no page to stay on.
      if (kind === "remove") void navigate("/jobs");
      else refetch();
    } catch (e) {
      setAlert({ title: t("common.error"), message: e instanceof Error ? e.message : t("runs.stopFailed") });
    }
  };

  if (!run) {
    return (
      <div className="space-y-4">
        <DetailHeader backTo="/jobs" backLabel={t("nav.runs")} title={id} />
        {loading || (!deployments && !error) ? (
          <Skeleton variant="detail" label={t("common.loading")} />
        ) : error ? (
          <ErrorLine>{error}</ErrorLine>
        ) : (
          <EmptyState
            icon={Terminal}
            hint={t("runs.notFoundHint")}
            action={
              <Link to="/jobs" className="text-blue2 hover:underline">
                {t("runs.seeAll")}
              </Link>
            }
          >
            {t("runs.notFound")}
          </EmptyState>
        )}
      </div>
    );
  }

  const live = isLiveRun(run);
  const settling = isSettling(run.sync, run.phase);
  const url = endpointUrl(run, window.location.hostname);
  const firstWord = firstWordReading(benchmark);
  const label = teardownLabel(run, t);
  const kind = teardownKind(run);
  const TeardownIcon = teardownIcon(run);

  return (
    <div data-testid={`run-detail-${run.id}`}>
      <DetailHeader
        backTo="/jobs"
        backLabel={t("nav.runs")}
        title={run.name}
        badge={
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
        }
        subtitle={
          ((url && live) || (run.serves && run.serves !== "chat")) && <div className="flex flex-wrap items-center gap-1.5">
            <ServesChip serves={run.serves} />
            {url && live && (
              <span className="flex min-w-0 flex-wrap items-center gap-1.5">
                <Endpoint url={url} />
                <CurlExample
                  url={url}
                  model={run.served_model || run.model || ""}
                  serves={run.serves}
                  engine={run.engine}
                />
              </span>
            )}
          </div>
        }
        actions={
          <>
            {live && benchmarkKind(run.serves) !== null && (
              <Button tip={t("tips.runDetailPage.benchmark")}
                icon={Flame}
                onClick={() => setBenchmarkOpen(true)}
                disabled={run.status !== "running" || measuring}
                loading={measuring}
              >
                {t("runs.benchmark")}
              </Button>
            )}
            {live && config?.playground_enabled && playable(run.serves) && (
              <Button tip={t("tips.runDetailPage.tryIt")}
                icon={FlaskConical}
                onClick={() => navigate(`/playground?run=${encodeURIComponent(run.id)}`)}
                disabled={run.status !== "running"}
              >
                {t("runs.tryIt")}
              </Button>
            )}
            <Button tip={t("tips.runDetailPage.teardown")}
              title={settling ? t("runs.settling") : undefined}
              variant="danger"
              icon={TeardownIcon}
              disabled={settling}
              onClick={() => setConfirming(true)}
            >
              {label}
            </Button>
          </>
        }
      />

      {pull && (
        <div className="mb-4" data-testid={`pull-${run.id}`}>
          <p className="text-[13px] text-muted">
            {t("runs.pullingImage", {
              percent: Math.floor(pull.percent),
              done: formatSize(pull.bytesDone),
              total: pull.bytesTotal ? formatSize(pull.bytesTotal) : "?",
            })}
          </p>
          <div className="mt-1 h-1.5 max-w-[420px] overflow-hidden rounded-full bg-bg2">
            <div
              role="progressbar"
              aria-label={t("runs.pullProgressLabel", { name: run.name })}
              aria-valuenow={Math.floor(pull.percent)}
              className="h-full bg-blue-cta transition-all"
              style={{ width: `${pull.percent}%` }}
            />
          </div>
        </div>
      )}

      <Tabs
        variant="sections"
        label={run.name}
        value={tab}
        onChange={setTab}
        className="mb-4"
        tabs={tabTips([
          { id: "overview", label: t("runs.tabOverview") },
          { id: "logs", label: t("runs.logs") },
          { id: "events", label: t("runs.tabEvents"), count: timeline.total },
        ], { overview: t("tips.runDetailPage.tabOverview"), logs: t("tips.runDetailPage.tabLogs"), events: t("tips.runDetailPage.tabEvents") })}
      />

      {tab === "overview" && (
        // Top to bottom: how it is doing, across the page, then what it is
        // made of beside what it just did.
        <div className="space-y-3">
          <ErrorLine>{run.error_message}</ErrorLine>
          <StatStrip data-testid="run-figures">
            <Stat tip={t("tips.runDetailPage.runTiming")} label={live ? t("runs.serving") : t("runs.ended")}>
              <p className={READING}>{runTiming(run, t)}</p>
            </Stat>
            <Stat tip={t("tips.runDetailPage.lastBenchmark")} label={t("runs.throughput")}>
              {benchmark ? (
                <p className={cn(READING, measuring && "animate-pulse text-blue2")}>{throughputOf(benchmark, t)}</p>
              ) : (
                <p className="text-[13px] leading-[25px] text-muted">{t("runs.notMeasured")}</p>
              )}
            </Stat>
            {firstWord && (
              <Stat tip={t("tips.runDetailPage.firstWord")} label={t("runs.firstToken")}>
                <p className={READING}>{firstWord}</p>
              </Stat>
            )}
          </StatStrip>
          {/* A failed read is not "no metrics yet"; the last window stays. */}
          <ReadError what={t("readErrors.benchmarks")} error={benchmarksError} onRetry={refetchBenchmarks} />
          {live && metricsError && <ErrorLine>{t("readErrors.failed", { what: t("readErrors.metrics"), error: metricsError })}</ErrorLine>}
          {live && (!metricsError || metrics) && <EngineMetricsPanel window={metrics} loading={metricsLoading} />}
          <div className="grid grid-cols-1 items-start gap-3 min-[1100px]:grid-cols-2">
            <div className="min-w-0 space-y-3">
          <Section title={t("runs.details")}>
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-[13px]">
              <dt className="text-muted">{t("runs.recipe")}</dt>
              <dd className="truncate font-mono">{run.recipe_id}</dd>
              {run.engine && (
                <>
                  <dt className="text-muted">{t("runs.engine")}</dt>
                  <dd className="truncate font-mono">
                    {run.engine}
                    {run.variant ? `/${run.variant}` : ""}
                  </dd>
                </>
              )}
              {run.image_ref && (
                <>
                  <dt className="text-muted">{t("runs.image")}</dt>
                  <dd className="break-all font-mono">
                    {run.image_ref}
                  </dd>
                </>
              )}
              <dt className="text-muted">{t("runs.model")}</dt>
              <dd className="truncate font-mono">{run.model || t("runs.modelFromCommand")}</dd>
              <dt className="text-muted">{t("overview.colNodes")}</dt>
              <dd className="truncate font-mono">{placement(run, t("runs.thisNode"), nodes)}</dd>
              {run.container_name && (
                <>
                  <dt className="text-muted">{t("runs.container")}</dt>
                  <dd className="truncate font-mono">{run.container_name}</dd>
                </>
              )}
              {run.port ? (
                <>
                  <dt className="text-muted">{t("overview.colPort")}</dt>
                  <dd className="font-mono">{run.port}</dd>
                </>
              ) : null}
            </dl>
            {run.warnings && run.warnings.length > 0 && (
              <ul className="mt-2 space-y-1 text-[12.5px] text-warn" data-testid="run-warnings">
                {run.warnings.map((w) => (
                  <li key={w}>{w}</li>
                ))}
              </ul>
            )}
          </Section>
          <LoraList loras={run.loras} data-testid="run-loras" />
          {hasRanksToShow(ranks?.ranks ?? run.ranks, ranks?.orphans ?? run.orphans) && (
            <Section>
              <RankList ranks={ranks?.ranks ?? run.ranks} orphans={ranks?.orphans ?? run.orphans} />
            </Section>
          )}
            </div>
            <div className="min-w-0 space-y-3">
        <Section
          flush
          title={t("runs.recentEvents")}
          actions={
            timeline.events.length > RECENT_EVENTS ? (
              <Button tip={t("tips.runDetailPage.allEvents")} size="sm" variant="ghost" onClick={() => setTab("events")}>
                {t("runs.allEvents")}
              </Button>
            ) : undefined
          }
          data-testid="run-recent-events"
        >
          {timeline.events.length === 0 ? (
            historyError ? (
              <ErrorLine className="px-4 py-3">{t("readErrors.failed", { what: t("readErrors.events"), error: historyError })}</ErrorLine>
            ) : (
              <p className="px-4 py-3 text-[12.5px] text-muted">{historyLoading ? t("common.loading") : t("runs.noEvents")}</p>
            )
          ) : (
            <ol className="divide-y divide-line">
              {timeline.events.slice(0, RECENT_EVENTS).map((e) => (
                <li key={e.event_id} className="flex gap-3 px-4 py-1.5 text-[12.5px]">
                  <span className="w-11 shrink-0 font-mono tabular-nums text-muted">{clockOf(e.timestamp)}</span>
                  <span
                    title={e.message}
                    className={cn(
                      "min-w-0 truncate",
                      e.severity === "error" ? "text-bad" : e.severity === "warning" ? "text-warn" : "text-muted",
                    )}
                  >
                    {e.message}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </Section>
        <Section flush title={t("runs.hostEvents")} data-testid="run-host-events">
          {hostEvents.length === 0 ? (
            historyError ? (
              <ErrorLine className="px-4 py-3">{t("readErrors.failed", { what: t("readErrors.events"), error: historyError })}</ErrorLine>
            ) : (
              <p className="px-4 py-3 text-[12.5px] text-muted">{historyLoading ? t("common.loading") : t("runs.noHostEvents")}</p>
            )
          ) : (
            <ol className="divide-y divide-line">
              {hostEvents.slice(0, RECENT_EVENTS).map((e) => (
                <li key={e.event_id} className="flex flex-wrap gap-x-3 px-4 py-1.5 text-[12.5px]">
                  <span className="w-11 shrink-0 font-mono tabular-nums text-muted">{clockOf(e.timestamp)}</span>
                  <span className="shrink-0 rounded bg-surface px-1.5 font-mono text-[11.5px] text-muted">
                    {t(`runs.hostKind.${hostKindOf(e).replace(/[^a-z_]/g, "_")}`)}
                  </span>
                  {e.node ? <span className="shrink-0 font-mono text-muted">{e.node}</span> : null}
                  <span
                    title={e.message}
                    className={cn("min-w-0 truncate", e.severity === "error" ? "text-bad" : e.severity === "warning" ? "text-warn" : "text-muted")}
                  >
                    {e.message}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </Section>
            </div>
          </div>
        </div>
      )}

      {tab === "logs" && (
        <Section
          flush
          title={
            streaming ? (
              <span className="inline-flex items-center gap-1.5">
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-good" />
                {t("runs.streaming")}
              </span>
            ) : (
              t("runs.streamStopped")
            )
          }
        >
          <div
            ref={logRef}
            onScroll={onLogScroll}
            data-testid="run-logs"
            className="h-[60vh] min-h-[240px] overflow-auto whitespace-pre-wrap bg-bg p-4 font-mono text-[13px]"
          >
            {(logs.length ? logs : [t("runs.noLogs")]).map((line, i) => (
              <div key={i} className="leading-relaxed text-muted last:text-text">
                {line}
              </div>
            ))}
          </div>
        </Section>
      )}

      {tab === "events" && (
        <Section>
          {historyError && <ErrorLine>{t("readErrors.failed", { what: t("readErrors.events"), error: historyError })}</ErrorLine>}
          <EventStreamViewer
            events={timeline.events}
            total={timeline.total}
            loading={historyLoading}
            resource={run.id}
            onClear={() => {
              // The panel is cleared, not the store: reopening the page reads
              // the timeline back. Nothing here can destroy a run's history.
              clearEvents(run.id);
              setHistory({ events: [], total: 0 });
            }}
          />
        </Section>
      )}

      <ConfirmModal
        open={confirming}
        onClose={() => setConfirming(false)}
        onConfirm={() => {
          setConfirming(false);
          void teardown(run);
        }}
        title={t(`runs.${kind}Title`)}
        message={t(`runs.${kind}Body`, { name: run.name })}
        confirmLabel={t(`runs.${kind}`)}
        confirmVariant="danger"
      />
      <AlertModal open={alert !== null} onClose={() => setAlert(null)} title={alert?.title ?? ""} message={alert?.message ?? ""} />
      {benchmarkOpen && (
        <BenchmarkLauncher
          run={run}
          enabled={benchmarkingEnabled}
          tool={config?.benchmarking_tool}
          onClose={() => setBenchmarkOpen(false)}
          onStarted={() => {
            setBenchmarkOpen(false);
            void refetchBenchmarks();
          }}
        />
      )}
    </div>
  );
}
