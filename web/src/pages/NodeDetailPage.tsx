/** One node, on a page of its own: `/cluster/:id`.
 *
 * A strip of what it reports now, what is wrong with it, and under them a tab
 * per task: how it is doing (Overview), finding and repairing a fault
 * (Health), what fills its disks (Storage), what it is made of and how it is
 * set (Hardware), and what its host reported (Events). The strip stays over
 * every tab, and the tab is in the address, so a link opens the right one.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Globe, RefreshCw, Server, Stethoscope, Wrench } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { fetchCache, fetchFabric, fetchNodeDiagnostics, fetchNodeHelper, fetchNodeSignals, fetchNodes, probeNodeOutbound, updateNode } from "@/lib/api";
import { isSchedulable } from "@/lib/nodeRole";
import { useQuery } from "@/hooks/useQuery";
import { isGb10 } from "@/lib/gpuClock";
import { useNodeStats } from "@/hooks/useNodeStats";
import StatsStreamNote from "@/components/StatsStreamNote";
import { useUsageHistory } from "@/hooks/useUsageHistory";
import { fabricSeries } from "@/lib/usageCharts";
import { HealthHistoryChart } from "@/components/HealthHistoryChart";
import { useSharedNodeHealth } from "@/hooks/useNodeHealth";
import { isLiveRun, useDeployments } from "@/hooks/useDeployments";
import { memoryLayout, runColors } from "@/lib/memoryLayout";
import type { ClusterNode, FabricResponse, NodeHelper, NodeFinding, NodeOutbound, NodeSignalsWindow, NodeStats } from "@/lib/types";
import { Button, DetailHeader, EmptyState, ErrorLine, InfoTip, NodeState as NodeStateBadge, Section, Spinner, Skeleton, Tabs, Toggle, tabTips } from "@/ui";
import { FindingLine, NodeActions, STATE_CONDITION, interfaceSummary, useNodeActions } from "@/components/NodeRegistry";
import { NodeAgentLine, NodeHistory, NodeProcesses, NodeStatStrip, NodeStorage } from "@/components/nodes/NodeLive";
import { NodeFabricPorts } from "@/components/FabricCard";
import NodeEvents from "@/components/nodes/NodeEvents";
import NodeDoctorHistory from "@/components/nodes/NodeDoctorHistory";
import NodePressure, { mergeSignals } from "@/components/nodes/NodePressure";
import NodeDoctor from "@/components/NodeDoctor";
import NodeSweep, { sweepProblems, sweepSpeaks } from "@/components/nodes/NodeSweep";
import NodeRole from "@/components/nodes/NodeRole";
import HelperChip from "@/components/nodes/HelperChip";
import HelperInstallDialog, { helperNeedsInstall } from "@/components/nodes/HelperInstallDialog";
import GpuClockLimit from "@/components/nodes/GpuClockLimit";
import GpuWiredLimit from "@/components/nodes/GpuWiredLimit";
import CachesSection from "@/components/library/CachesSection";
import NodeGpu, { gpuThrottleFindings } from "@/components/nodes/NodeGpu";

/** The agent's stale window: twice its ten-minute interval. */
const REACH_STALE_MS = 20 * 60 * 1000;

/** Whether the node reaches the Hub and its registries: one line, and a button
 *  that asks its agent now. A node never asked says so — unknown is not down. */
function NodeReach({ node }: { node: ClusterNode }) {
  const { t } = useI18n();
  const [local, setLocal] = useState<{ reading: NodeOutbound; at: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Whichever reading is newer: the agent's own periodic one can overtake a
  // manual check made a while ago.
  // The local reading is dropped once it is past the stale window (this
  // browser's clock, from when it arrived), or once the node reports a reading
  // of its own that is older than it. A node reporting none (checked_unix 0)
  // has not contradicted it: a fresh check stands until the node says more.
  const nodeForgot = !!local && (node.outbound?.checked_unix ?? 0) > 0 && node.outbound!.checked_unix < local.reading.checked_unix;
  const checked = local && Date.now() - local.at <= REACH_STALE_MS && !nodeForgot ? local.reading : null;
  const reach =
    checked && checked.checked_unix >= (node.outbound?.checked_unix ?? 0) ? checked : node.outbound;
  // A literal map, so each key is visible to the i18n lint, and any state a
  // newer agent invents reads as unknown rather than as a missing key.
  const word = (state: string) =>
    state === "reachable"
      ? t("nodesPage.reachReachable")
      : state === "unreachable"
        ? t("nodesPage.reachUnreachable")
        : t("nodesPage.reachUnknown");

  const check = () => {
    setBusy(true);
    setError(null);
    probeNodeOutbound(node.id)
      .then((reading) => setLocal({ reading, at: Date.now() }))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false));
  };

  // Each Hub endpoint on its own line; an agent that reports only the total
  // (or a control plane older than the field) gets the one summary line.
  const hubs = reach?.hubs?.length ? reach.hubs : [{ host: "", state: reach?.huggingface ?? "unknown", detail: "" }];
  const detail = (d?: string) => (d ? ` (${d === "certificate not trusted" ? t("nodesPage.reachCertNotTrusted") : d})` : "");
  // Never checked is no reading at all; a reading of unknowns still says what it found.
  const never = !reach || reach.checked_unix === 0;
  return (
    <Section
      title={t("nodesPage.reachTitle")}
      actions={
        <Button tip={t("tips.nodeDetailPage.checkReach")} size="sm" icon={Globe} onClick={check} disabled={busy}>
          {busy ? t("nodesPage.reachChecking") : t("nodesPage.reachCheck")}
        </Button>
      }
    >
      <div data-testid={`node-reach-${node.id}`} className="space-y-1 text-[12.5px]">
        {never || !reach ? (
          <p className="text-muted">{t("nodesPage.reachNever")}</p>
        ) : (
          <>
            {hubs.map((h) => (
              <p key={`hub-${h.host}`}>
                {t("nodesPage.reachLine", { target: hubs.length > 1 ? h.host : t("nodesPage.reachHub"), state: word(h.state) })}
                {detail(h.detail)}
              </p>
            ))}
            {reach.registries.map((r) => (
              <p key={r.host}>
                {t("nodesPage.reachLine", { target: r.host, state: word(r.state) })}
                {detail(r.detail)}
              </p>
            ))}
            {reach.checked_unix > 0 && (
              <p className="text-muted">
                {t("nodesPage.reachCheckedAt", { time: new Date(reach.checked_unix * 1000).toLocaleTimeString() })}
                {reach.via_proxy && ` · ${t("nodesPage.reachViaProxy")}`}
              </p>
            )}
          </>
        )}
        <ErrorLine>{error ? t("nodesPage.reachFailed", { error }) : null}</ErrorLine>
      </div>
    </Section>
  );
}

/** How far back the fabric's lines go, in seconds. */
const FABRIC_WINDOW = 900;

/** Whether new runs may be placed here. One switch, applied at once; the
 *  server's refusal (the last schedulable node cannot be switched off) is
 *  shown as it came. */
function NodeScheduling({ node, onChanged }: { node: ClusterNode; onChanged: () => void }) {
  const { t } = useI18n();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const on = isSchedulable(node);
  const change = (next: boolean) => {
    setBusy(true);
    setError(null);
    updateNode(node.id, { schedulable: next })
      .then(onChanged)
      .catch((e) => setError(t("nodesPage.schedulableFailed", { error: e instanceof Error ? e.message : String(e) })))
      .finally(() => setBusy(false));
  };
  return (
    <Section
      title={t("nodesPage.schedulable")}
      actions={<Toggle tip={t("tips.nodeDetailPage.schedulableSwitch")} on={on} onChange={change} label={t("nodesPage.schedulable")} disabled={busy} />}
    >
      <div data-testid={`node-scheduling-${node.id}`} className="space-y-1 text-[12.5px]">
        <p className="text-muted">{t("nodesPage.schedulableHelp")}</p>
        <ErrorLine>{error}</ErrorLine>
      </div>
    </Section>
  );
}

const NODE_TABS = ["overview", "health", "storage", "hardware", "events"] as const;
type NodeTab = (typeof NODE_TABS)[number];
const isNodeTab = (v: string): v is NodeTab => (NODE_TABS as readonly string[]).includes(v);

/** This node's engine caches, read when the tab is opened: its agent measures
 *  the directories. */
function NodeCaches({ nodeId }: { nodeId: string }) {
  const cache = useQuery(fetchCache); // silent-read: CachesSection shows its error
  return <CachesSection cache={cache} nodeId={nodeId} />;
}

export default function NodeDetailPage() {
  const { t } = useI18n();
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const asked = params.get("tab") ?? "";
  const tab: NodeTab = isNodeTab(asked) ? asked : "overview";
  // Overview is the page's own address. A tab replaces the last one, so Back
  // goes to the list and not through every tab that was opened.
  const openTab = (next: string) => setParams(next === "overview" ? {} : { tab: next }, { replace: true });

  const { data: nodes, loading, error, refetch } = useQuery<ClusterNode[]>(fetchNodes);
  const stats = useNodeStats();
  const usage = useUsageHistory(3600, id);
  const { deployments, nodeHealth } = useDeployments();
  const [findings, setFindings] = useState<NodeFinding[]>([]);
  const [findingsError, setFindingsError] = useState<string | null>(null);
  // One connection: the deployments hook already holds the stream the sweep's
  // frames arrive on.
  const { health, loading: healthLoading, refetch: refetchHealth } = useSharedNodeHealth(id, nodeHealth);
  const [fabric, setFabric] = useState<FabricResponse | null>(null);
  const [fabricError, setFabricError] = useState<string | null>(null);
  // The helper is one cheap read of what the node's agent finds.
  // The reading carries its node, so a page that moves to another node never
  // shows the last one's units under the new heading.
  const readHelper = useCallback(async () => ({ id, helper: await fetchNodeHelper(id) }), [id]);
  const { data: helperRead, error: helperError, refetch: refetchHelper } = useQuery<{ id: string; helper: NodeHelper }>(readHelper);
  const helper = helperRead?.id === id ? helperRead.helper : null;
  // The doctor is asked when somebody asks: it logs into the machine.
  const [checksRun, setChecksRun] = useState(0);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [installingHelper, setInstallingHelper] = useState(false);

  // The node's memory pressure, polled while the page is open. A missed poll
  // keeps the last window.
  const [signals, setSignals] = useState<NodeSignalsWindow | null>(null);
  const [signalsLoading, setSignalsLoading] = useState(true);
  const [signalsError, setSignalsError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    let held: NodeSignalsWindow | null = null;
    setSignals(null);
    setSignalsLoading(true);
    setSignalsError(null);
    // The window once, then only what is newer than the last reading held.
    const load = (): Promise<void> => {
      const last = held && held.series.length ? held.series[held.series.length - 1].t : undefined;
      const incremental = held !== null && last !== undefined;
      return fetchNodeSignals(id, 3600, incremental ? last : undefined)
        .then((w) => {
          if (!alive) return;
          if (!w || w.node_id !== id) {
            held = null;
          } else if (incremental && held) {
            const merged = mergeSignals(held, w);
            if (merged === null) {
              held = null;
              return load();
            }
            held = merged;
          } else {
            held = w;
          }
          setSignals(held);
          setSignalsLoading(false);
          setSignalsError(null);
        })
        .catch((e: unknown) => {
          if (!alive) return;
          setSignalsLoading(false);
          setSignalsError(e instanceof Error ? e.message : String(e));
        });
    };
    void load();
    // A hidden tab asks for nothing; it catches up when it is shown again.
    const tick = () => {
      if (!document.hidden) void load();
    };
    const timer = setInterval(tick, 10_000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      alive = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [id]);

  const node = nodes?.find((n) => n.id === id);
  const live: NodeStats | undefined = stats.nodes.find((s) => s.id === id);
  const canSetWiredLimit = !!helper?.units.some((u) => u.capabilities?.includes("action.set_gpu_wired_limit"));

  const nodeUsage = usage.nodes.get(id);
  const traffic = useMemo(
    () =>
      nodeUsage
        ? fabricSeries({ ...nodeUsage, series: nodeUsage.series.filter((r) => r.t >= usage.now - FABRIC_WINDOW) }, usage.now, t)
        : [],
    [nodeUsage, usage.now, t],
  );

  const runNames = useMemo(() => new Map((deployments ?? []).map((d) => [d.id, d.name])), [deployments]);
  const layout = useMemo(() => {
    if (!live) return null;
    const runs = (deployments ?? []).filter(isLiveRun);
    return memoryLayout(live, runs, runColors(runs));
  }, [live, deployments]);

  const loadDiagnostics = useCallback(() => {
    fetchNodeDiagnostics()
      .then((result) => {
        setFindings(result.findings);
        setFindingsError(null);
      })
      // The last findings stay: a failed read is not "nothing found".
      .catch((e) => setFindingsError(e instanceof Error ? e.message : String(e)));
  }, []);
  useEffect(loadDiagnostics, [loadDiagnostics]);

  // A repair can install the helper, so it is read again with the node.
  const reload = useCallback(() => {
    void refetch();
    loadDiagnostics();
    void refetchHelper();
    refetchHealth();
  }, [refetch, loadDiagnostics, refetchHelper, refetchHealth]);

  const actions = useNodeActions({ reload, onForgotten: () => navigate("/cluster") });

  // The fabric is one cheap read of what the agents reported.
  useEffect(() => {
    fetchFabric()
      .then(setFabric)
      .catch((e) => setFabricError(e instanceof Error ? e.message : String(e)));
  }, []);

  // The header is drawn while the node loads, so the row the page opens with
  // is the row it keeps — the title arrives, the bar does not jump.
  if (loading && !nodes) {
    return (
      <>
        <DetailHeader backTo="/cluster" backLabel={t("nav.nodes")} title={id} />
        <Skeleton variant="detail" label={t("common.loading")} />
      </>
    );
  }

  if (!node) {
    return (
      <div className="space-y-3">
        <DetailHeader backTo="/cluster" backLabel={t("nav.nodes")} title={id} />
        <ErrorLine>{error}</ErrorLine>
        <EmptyState icon={Server} action={<Link to="/cluster">{t("nodesPage.backToNodes")}</Link>}>
          {t("nodesPage.notFound", { id })}
        </EmptyState>
      </div>
    );
  }

  // A throttled GPU is read off the live stats, so it leaves the list on the
  // poll that no longer reports it.
  const nodeFindings = [
    ...gpuThrottleFindings(live, t),
    ...findings.filter((f) => f.node_ids.length === 1 && f.node_ids[0] === node.id),
  ];
  const reachable = live?.reachable ?? false;
  const hasStorage = reachable && live !== undefined && live.disk.length > 0;

  const problems = nodeFindings.length + sweepProblems(health).length;
  const interfaces = interfaceSummary(node);
  const isMac = (node.platform ?? "").startsWith("darwin/");
  const tabs = [
    { id: "overview", label: t("nodesPage.tabs.overview") },
    { id: "health", label: t("nodesPage.tabs.health"), count: problems > 0 ? problems : undefined },
    { id: "storage", label: t("nodesPage.tabs.storage") },
    { id: "hardware", label: t("nodesPage.tabs.hardware") },
    { id: "events", label: t("nodesPage.tabs.events") },
  ];
  const findingsSection = (
    <Section title={t("nodesPage.findings")} meta={problems > 0 ? String(problems) : undefined}>
      <NodeSweep
        nodeId={node.id}
        health={health}
        onOpenDoctor={() => {
          setChecksRun((n) => n + 1);
          openTab("health");
        }}
      />
      {nodeFindings.length > 0 ? (
        <div className="space-y-1.5" data-testid={`node-finding-${node.id}`}>
          {nodeFindings.map((finding) => (
            <FindingLine key={finding.code} finding={finding} />
          ))}
        </div>
      ) : (
        !sweepSpeaks(health) &&
        !findingsError && <p className="text-[12.5px] text-muted">{t("nodesPage.noFindings")}</p>
      )}
      {findingsError && (
        <ErrorLine>{t("readErrors.failed", { what: t("readErrors.findings"), error: findingsError })}</ErrorLine>
      )}
    </Section>
  );

  return (
    <div data-testid={`node-detail-${node.id}`}>
      <DetailHeader
        backTo="/cluster"
        backLabel={t("nav.nodes")}
        title={node.name}
        badge={<NodeStateBadge state={STATE_CONDITION[node.state] ?? "unknown"} />}
        subtitle={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="font-mono">{node.address || "—"}</span>
            <NodeRole node={node} />
            <NodeAgentLine node={node} />
          </span>
        }
        actions={<NodeActions node={node} {...actions.actionsFor(node)} />}
      />

      <ErrorLine>{actions.error}</ErrorLine>
      <StatsStreamNote stats={stats} />

      <div className="space-y-3">
        <NodeStatStrip node={node} stats={live} layout={layout} loading={stats.loading} />

        <Tabs
          variant="sections"
          label={t("nodesPage.tabs.label")}
          tabs={tabTips(tabs, { overview: t("tips.nodeDetailPage.tabOverview"), health: t("tips.nodeDetailPage.tabHealth"), storage: t("tips.nodeDetailPage.tabStorage"), hardware: t("tips.nodeDetailPage.tabHardware"), events: t("tips.nodeDetailPage.tabEvents") })}
          value={tab}
          onChange={openTab}
          className="!mt-5"
        />

        {tab === "overview" && (
          <>
            {/* Something wrong is read first; nothing wrong is a line at the side. */}
            {problems > 0 && findingsSection}
            <NodeHistory stats={live} usage={nodeUsage} now={usage.now} />
            <ErrorLine>{usage.error}</ErrorLine>
            <div className="grid grid-cols-1 items-start gap-3 min-[1100px]:grid-cols-[minmax(0,5fr)_minmax(0,3fr)]">
              <div className="min-w-0 space-y-3">
                {live && reachable && <NodeProcesses stats={live} runNames={runNames} onChanged={stats.refresh} />}
              </div>
              <div className="min-w-0 space-y-3">
                <NodeScheduling node={node} onChanged={reload} />
                {/* Not before the sweep has answered: "nothing found" would be a guess. */}
                {problems === 0 && !healthLoading && findingsSection}
              </div>
            </div>
          </>
        )}

        {tab === "health" && (
          <>
            {problems > 0 && findingsSection}
            <Section
              title={t("fleet.doctorSection")}
              actions={
                <>
                  <Button tip={t("tips.nodeDetailPage.toggleDoctorHistory")} size="sm" variant="ghost" aria-expanded={historyOpen} onClick={() => setHistoryOpen((v) => !v)}>
                    {historyOpen ? t("doctorHistory.hide") : t("doctorHistory.show")}
                  </Button>
                  <Button tip={t("tips.nodeDetailPage.runChecks")}
                    size="sm"
                    icon={checksRun > 0 ? RefreshCw : Stethoscope}
                    onClick={() => setChecksRun((n) => n + 1)}
                  >
                    {checksRun > 0 ? t("nodesPage.runChecksAgain") : t("nodesPage.runChecks")}
                  </Button>
                </>
              }
            >
              {checksRun > 0 ? (
                <NodeDoctor key={checksRun} node={node} onChanged={reload} onDiagnosed={refetchHelper} onInstallHelper={() => setInstallingHelper(true)} />
              ) : (
                <p className="text-[12.5px] text-muted">{t("nodesPage.checksIdle")}</p>
              )}
              {historyOpen && (
                <div className="mt-4 border-t border-line pt-4">
                  <h3 className="mb-2 text-[13px]">{t("doctorHistory.heading")}</h3>
                  <NodeDoctorHistory nodeId={node.id} refreshKey={checksRun} />
                </div>
              )}
            </Section>
            <div className="grid grid-cols-1 items-start gap-3 min-[1100px]:grid-cols-2">
              <NodeReach key={node.id} node={node} />
              <Section
                title={t("helper.title")}
                actions={
                  helper && (
                    <Button tip={t("tips.nodeDetailPage.installHelper")} size="sm" icon={Wrench} onClick={() => setInstallingHelper(true)}>
                      {t(helperNeedsInstall(helper) ? "helper.install.install" : "helper.install.reinstall")}
                    </Button>
                  )
                }
              >
                <HelperChip node={node} helper={helper} error={helperError} />
              </Section>
            </div>
            {/* PSI is Linux's; a Mac's pressure is in the strip above. */}
            {!isMac && (
              <Section
                title={t("pressure.heading")}
                className="overflow-visible"
                actions={<InfoTip label={t("pressure.about")}>{t("pressure.volatileCaption")}</InfoTip>}
              >
                <ErrorLine>{signalsError}</ErrorLine>
                <NodePressure window={signals} loading={signalsLoading} />
              </Section>
            )}
          </>
        )}

        {tab === "storage" && (
          <>
            {live && hasStorage && <NodeStorage stats={live} />}
            <NodeCaches nodeId={node.id} />
          </>
        )}

        {tab === "hardware" && (
          <div className="grid grid-cols-1 items-start gap-3 min-[1100px]:grid-cols-[minmax(0,5fr)_minmax(0,3fr)]">
            <div className="min-w-0 space-y-3">
              {/* The limit rests on a GB10's own measurements: no other GPU is offered it. */}
              {live && !isMac && isGb10(live.gpu) && (
                <GpuClockLimit
                  nodeId={node.id}
                  nodeName={node.name}
                  peers={(nodes ?? [])
                    .filter((n) => n.id !== node.id && isGb10(stats.nodes.find((s) => s.id === n.id)?.gpu ?? []))
                    .map((n) => ({ id: n.id, name: n.name }))}
                  stats={live}
                  onChanged={stats.refresh}
                />
              )}
              {/* A Mac has no ConnectX port. */}
              {!isMac && (
                <Section
                  title={t("fleet.fabricPorts")}
                  description={interfaces === "—" ? undefined : <span className="break-words font-mono">{interfaces}</span>}
                >
                  <ErrorLine>{fabricError}</ErrorLine>
                  {fabric || fabricError ? (
                    <NodeFabricPorts
                      node={fabric?.nodes.find((n) => n.node_id === node.id)}
                      plan={fabric?.plan?.nodes.find((n) => n.node_id === node.id)}
                      usage={nodeUsage}
                      now={usage.now}
                    />
                  ) : (
                    <Spinner size="sm" label={t("common.loading")} />
                  )}
                  {traffic.length > 0 && <HealthHistoryChart series={traffic} className="mt-4" />}
                </Section>
              )}
            </div>
            <div className="min-w-0 space-y-3">
              {live && (
                <NodeGpu
                  stats={live}
                  limit={(mb) => (
                    <GpuWiredLimit nodeId={node.id} limitMb={mb} canSet={canSetWiredLimit} onChanged={stats.refresh} />
                  )}
                />
              )}
            </div>
          </div>
        )}

        {/* A table with a sentence in every row: it needs the page's width. */}
        {tab === "events" && (
          <Section title={t("nodeEvents.heading")}>
            <NodeEvents nodeId={node.id} />
          </Section>
        )}

        {installingHelper && (
          <HelperInstallDialog
            node={node}
            helper={helper}
            onClose={() => setInstallingHelper(false)}
            onInstalled={refetchHelper}
          />
        )}

      </div>

      {actions.dialogs}
    </div>
  );
}
