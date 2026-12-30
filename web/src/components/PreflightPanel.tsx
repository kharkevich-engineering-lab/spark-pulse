/** The pre-flight result, in the deploy preview.
 *
 * This is where an operator decides, so this is where the answer belongs.
 * `docs/design/cluster-agent-plan.md` section 8 asks for diagnostics rather than
 * mysteries, and the whole point of the panel is that a problem arrives with
 * its node and its remedy attached rather than as a colour.
 *
 * Three things are deliberate:
 *
 * * **Three verdicts, shown as three verdicts.** `blocked` and `slow` are not
 *   shades of the same red. Needing a 26 GB pull is a wait worth planning for;
 *   an unreachable node is a stop. A panel that renders both as "problems"
 *   teaches an operator to ignore it.
 * * **Passing checks are counted, not listed.** Nine green rows per node push
 *   the one row that matters off the screen. The count is there so the panel
 *   is visibly not empty when everything is fine.
 * * **Every listed row names its node and its remedy.** Never "docker
 *   missing" on its own.
 */

import { AlertTriangle, CheckCircle2, Info, XCircle } from "lucide-react";
import { useI18n, type Translator } from "@/lib/i18n";
import type { ClusterNode, MemoryTidy, PreflightCheck, PreflightReport, PreflightVerdict } from "@/lib/types";
import { formatSize } from "@/lib/utils";
import { Button } from "@/ui";
import TidyMemory, { TidyResult } from "@/components/TidyMemory";

/** How each verdict reads, and the tone it is shown in.
 *
 * The three are kept apart on purpose — `blocked` and `slow` are not shades of
 * one red — so each carries its own key and its own colour. */
export const VERDICT_STYLE: Record<
  PreflightVerdict,
  { labelKey: string; className: string }
> = {
  ready: { labelKey: "preflight.ready", className: "bg-success/20 text-success border-success/30" },
  slow: {
    labelKey: "preflight.slow",
    className: "bg-warning/20 text-warning border-warning/30",
  },
  blocked: {
    labelKey: "preflight.blocked",
    className: "bg-danger/20 text-danger border-danger/30",
  },
};

/** The checks worth a row: everything that did not pass, failures first.
 *
 * Order is the operator's order of work — what stops the deploy, then what
 * delays it, then what is merely worth knowing.
 */
export function checksToShow(report: PreflightReport): PreflightCheck[] {
  return [...report.blocking, ...report.delaying, ...report.advisories];
}

/** One line under the verdict: what it will cost, in the units time is in. */
export function describeCost(report: PreflightReport, i18n: Translator): string {
  if (report.verdict === "blocked") {
    const nodes = new Set(report.blocking.map((c) => c.node));
    return i18n.plural("preflight.checksFailed", report.blocking.length, {
      nodes: [...nodes].join(", "),
    });
  }
  if (report.delaying.length === 0) return report.summary;
  const bytes = report.estimated_transfer_bytes;
  const moved = bytes > 0 ? formatSize(bytes) : i18n.t("preflight.unreportedSize");
  const nodes = new Set(report.delaying.map((c) => c.node));
  return i18n.t("preflight.transferFirst", { moved, nodes: [...nodes].join(", ") });
}

/** The memory estimate, shown even when it passes.
 *
 * Counting passing checks rather than listing them is right for "docker is
 * installed": there is nothing to read. It is wrong for this one. "19.0 GB
 * needed, 96.7 GB free, 16.0 GB of it KV cache at 8,192 tokens" is the
 * sentence an operator wants *before* choosing a context length — and a
 * check that only ever speaks up in red never teaches anyone what the
 * headroom was on the deploys that worked.
 *
 * Only when there is a figure. The check also passes when it could not work
 * the fit out at all, and "could not tell" is a line for the API, not for the
 * panel where the decision is made.
 */
export function memoryLine(report: PreflightReport): string {
  const shown = new Set(checksToShow(report).map((c) => `${c.node_id}-${c.id}`));
  const estimate = report.checks.find(
    (c) =>
      c.id === "vram" &&
      c.detail?.total_bytes != null &&
      !shown.has(`${c.node_id}-${c.id}`),
  );
  return estimate ? estimate.observed : "";
}

/** What the vram check says about the GPU memory field: the range that holds
 *  the model at its context, and the longest context that fits. */
export interface VramFit {
  key: string;
  node: string;
  min: string | null;
  max: string | null;
  context: number | null;
  /** The fraction in the field now; a one-click value is pointless when it is the same. */
  current: number | null;
}

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

export function vramFits(report: PreflightReport): VramFit[] {
  return report.checks
    .filter((c) => c.id === "vram")
    .flatMap((c) => {
      const min = num(c.detail?.min_fraction);
      const max = num(c.detail?.max_fraction);
      const context = num(c.detail?.max_model_len_fit);
      // More than the node has left holds nothing: there is no range to name
      // and no fraction to offer, only a shorter context.
      const holds = min !== null && (max === null || min <= max);
      if (min === null && context === null) return [];
      return [
        {
          key: `${c.node_id}-${c.id}`,
          node: c.node,
          // Rounded up: a fraction a hair under the minimum is not enough.
          min: !holds ? null : (Math.ceil(min * 100) / 100).toFixed(2),
          max: max === null ? null : (Math.floor(max * 100) / 100).toFixed(2),
          context,
          current: num(c.detail?.fraction),
        },
      ];
    });
}

/** The parallelism a refused split offers instead, when there is one. */
export function splitShape(
  check: PreflightReport["checks"][number],
): { tensor_parallel: number; pipeline_parallel: number } | null {
  const tp = num(check.detail?.suggest_tensor_parallel);
  const pp = num(check.detail?.suggest_pipeline_parallel);
  return check.id === "split" && tp !== null && pp !== null
    ? { tensor_parallel: tp, pipeline_parallel: pp }
    : null;
}

/** Nodes with the same answer share one line. */
export function groupFits(fits: VramFit[]): { fit: VramFit; nodes: string[] }[] {
  const groups = new Map<string, { fit: VramFit; nodes: string[] }>();
  for (const fit of fits) {
    const same = [fit.min, fit.max, fit.context, fit.current].join("|");
    const group = groups.get(same);
    if (group) group.nodes.push(fit.node);
    else groups.set(same, { fit, nodes: [fit.node] });
  }
  return [...groups.values()];
}

const STATUS_ICON = {
  fail: XCircle,
  warn: AlertTriangle,
  pass: CheckCircle2,
} as const;

const STATUS_TONE = {
  fail: "text-danger",
  warn: "text-warning",
  pass: "text-success",
} as const;

export default function PreflightPanel({
  report,
  onUseFraction,
  onUseShape,
  nodes,
  onTidied,
  tidyResults,
  onTidyResult,
}: {
  report: PreflightReport;
  /** The nodes the report names, to offer Tidy memory beside the memory-shape warning. */
  nodes?: ClusterNode[];
  /** Asks the pre-flight again once a node's memory was tidied. */
  onTidied?: () => void;
  /** Puts a fraction in the deploy dialog's GPU memory field. */
  onUseFraction?: (fraction: string) => void;
  /** Sets the parallelism the "Model split" check offers for these nodes. */
  onUseShape?: (shape: { tensor_parallel: number; pipeline_parallel: number }) => void;
  /** What each node's tidy answered (by node id), kept by the parent so the
   *  line survives the pre-flight being asked again. */
  tidyResults?: Record<string, MemoryTidy>;
  onTidyResult?: (answer: MemoryTidy) => void;
}) {
  const i18n = useI18n();
  const { t, plural } = i18n;
  const rows = checksToShow(report);
  const memory = memoryLine(report);
  const fits = vramFits(report);
  const style = VERDICT_STYLE[report.verdict];

  return (
    <div className="space-y-2" data-testid="preflight">
      <div className="flex items-center gap-2 flex-wrap">
        <span className="text-xs uppercase tracking-wide text-text-muted">{t("preflight.label")}</span>
        <span
          className={`px-2 py-0.5 rounded-full border text-xs font-medium ${style.className}`}
          data-testid="preflight-verdict"
        >
          {t(style.labelKey)}
        </span>
        <span className="text-xs text-text-muted" data-testid="preflight-summary">
          {describeCost(report, i18n)}
        </span>
      </div>

      <p className="text-xs text-text-muted">
        {plural("preflight.checksPassed", report.counts.pass, {
          nodes: plural("preflight.nodeWord", report.nodes.length),
        })}
        {report.nodes.length > 0 ? ` (${report.nodes.map((n) => n.label).join(", ")})` : ""}.
      </p>

      {memory && (
        <p className="text-xs text-text-muted" data-testid="preflight-memory">
          {memory}
        </p>
      )}

      {Object.values(tidyResults ?? {}).map((answer) => (
        <div key={answer.node_id} className="flex flex-wrap gap-x-2" data-testid="preflight-tidy-result">
          <span className="font-mono text-[12.5px] text-muted">{answer.node}</span>
          <TidyResult answer={answer} />
        </div>
      ))}

      {groupFits(fits).map(({ fit, nodes: names }) => (
        <p
          key={fit.key}
          className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted"
          data-testid="preflight-vram-fit"
        >
          {report.nodes.length > 1 && <span className="font-mono">{names.join(", ")}</span>}
          {fit.min !== null && fit.max !== null && (
            <span>{t("preflight.fitRange", { min: fit.min, max: fit.max })}</span>
          )}
          {fit.context !== null && (
            <span>{t("preflight.fitContext", { n: fit.context.toLocaleString("en-US") })}</span>
          )}
          {onUseFraction && fit.min !== null && fit.current !== null && Math.abs(fit.current - Number(fit.min)) > 0.001 && (
            <Button tip={t("tips.preflightPanel.useMinFraction")}
              size="sm"
              variant="ghost"
              data-testid="preflight-use-min"
              onClick={() => onUseFraction(fit.min as string)}
            >
              {t("preflight.useMin", { min: fit.min })}
            </Button>
          )}
        </p>
      ))}

      {rows.length === 0 ? (
        <p className="flex items-center gap-1.5 text-xs text-success">
          <CheckCircle2 size={13} className="shrink-0" />
          {t("preflight.nothingToFix")}
        </p>
      ) : (
        <ul className="space-y-2" data-testid="preflight-checks">
          {rows.map((check) => {
            const Icon = STATUS_ICON[check.status];
            return (
              <li
                key={`${check.node_id}-${check.id}-${check.title}`}
                className="flex items-start gap-2 p-2 rounded-md bg-surface border border-border"
                data-testid={`preflight-check-${check.status}`}
              >
                <Icon size={14} className={`shrink-0 mt-0.5 ${STATUS_TONE[check.status]}`} />
                <div className="min-w-0 space-y-0.5">
                  <p className="text-xs">
                    <span className="font-medium">{check.title}</span>
                    <span className="text-text-muted"> · </span>
                    <span className="font-mono text-text-muted">{check.node}</span>
                  </p>
                  <p className="text-xs text-text-muted">{check.observed}</p>
                  {check.remedy && (
                    <p className="flex items-start gap-1.5 text-xs text-text-muted">
                      <Info size={12} className="shrink-0 mt-0.5" />
                      <span>{check.remedy}</span>
                    </p>
                  )}
                  {onUseShape && splitShape(check) && (
                    <Button tip={t("tips.preflightPanel.useSplitShape")}
                      size="sm"
                      variant="ghost"
                      data-testid="preflight-use-shape"
                      onClick={() => onUseShape(splitShape(check)!)}
                    >
                      {t("preflight.useShape", {
                        tp: splitShape(check)!.tensor_parallel,
                        pp: splitShape(check)!.pipeline_parallel,
                      })}
                    </Button>
                  )}
                  {check.id === "memory_shape" && check.status === "warn" && (
                    <TidyNode nodes={nodes} id={check.node_id} onTidied={onTidied} onResult={onTidyResult} />
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function TidyNode({
  nodes,
  id,
  onTidied,
  onResult,
}: {
  nodes?: ClusterNode[];
  id: string;
  onTidied?: () => void;
  onResult?: (answer: MemoryTidy) => void;
}) {
  const node = nodes?.find((n) => n.id === id);
  return node ? <TidyMemory node={node} onTidied={onTidied} onResult={onResult} showResult={false} /> : null;
}
