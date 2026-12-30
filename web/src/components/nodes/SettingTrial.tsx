/** Measure a node setting before and after, on a run that is already serving.
 *
 *  It starts nothing: the person picks a run that serves now. The button says how
 *  long it takes and that the run's real users will notice. While it runs the
 *  setting alternates (A B A B); if it is cancelled, fails or the control plane
 *  restarts the setting goes back, and the answer says so. A finished one offers
 *  keep or undo, and the eight benchmarks to compare. */

import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { cancelSettingTrial, fetchTrialRuns, fetchTrials, applySettingTrial, keepSettingTrial, startSettingTrial, stopRestoringSettingTrial, undoSettingTrial } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { SettingTrial as Trial, TrialMetric, TrialRun } from "@/lib/types";
import { Button, ErrorLine, Select } from "@/ui";

const POLL_MS = 5000;

/** One signed figure, as it reads: a minus sign, not a hyphen. */
function signed(n: number, digits = 1): string {
  const text = Math.abs(n).toFixed(digits);
  return n < 0 ? `\u2212${text}` : n > 0 ? `+${text}` : text;
}

export default function SettingTrial({
  nodeId,
  limit,
  tryMhz,
  onChanged,
}: {
  nodeId: string;
  /** The limit the node holds now: 0 for none. */
  limit: number;
  /** The value to try. */
  tryMhz: number;
  onChanged?: () => void;
}) {
  const { t, language } = useI18n();
  const number = (n: number) => new Intl.NumberFormat(language).format(n);
  const [runs, setRuns] = useState<TrialRun[]>([]);
  const [run, setRun] = useState("");
  const [trial, setTrial] = useState<Trial | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const [available, seen] = await Promise.all([fetchTrialRuns(nodeId), fetchTrials(nodeId)]);
      setRuns(available.runs);
      setTrial(seen.trials[0] ?? null);
    } catch {
      // Not offered when it cannot be read: unknown is not an empty list.
    }
  }, [nodeId]);

  useEffect(() => {
    void load();
  }, [load]);

  const running = trial?.status === "running";
  // An ended trial reads as ended a moment before the settling it started is on
  // its record: keep reading until nothing is owed, so the page never keeps a
  // stale "not put back yet".
  const polling = running || (trial?.restore_owed.length ?? 0) > 0;
  useEffect(() => {
    if (!polling) return;
    const timer = setInterval(() => void load(), POLL_MS);
    return () => clearInterval(timer);
  }, [polling, load]);

  // The setting the trial changed: the card above reads it again once it ends.
  const status = trial?.status;
  useEffect(() => {
    // Starting or ending: the card above reads the limit and whether it may be changed.
    if (status) onChanged?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status]);

  const act = async (work: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      await load();
    }
  };

  const before = limit > 0 ? t("gpuClock.limited", { mhz: number(limit) }) : t("gpuClock.trial.noLimit");
  const chosen = run || runs[0]?.deployment_id || "";
  const picked = runs.find((r) => r.deployment_id === chosen);

  if (running && trial) {
    return (
      <div className="space-y-1 border-t border-line pt-2" data-testid="setting-trial">
        <p className="text-[12.5px]" role="status">
          {t("gpuClock.trial.running", { step: Math.min(trial.step + 1, trial.plan.length), total: trial.plan.length, run: trial.recipe_name })}
        </p>
        <p className="text-[12.5px] text-muted">{t("gpuClock.trial.realUsers")}</p>
        <Button tip={t("tips.settingTrial.cancelTrial")} size="sm" disabled={busy} onClick={() => void act(() => cancelSettingTrial(trial.id))}>
          {t("gpuClock.trial.cancel")}
        </Button>
        <ErrorLine>{error}</ErrorLine>
      </div>
    );
  }

  const finished = trial && trial.status !== "running" && !trial.kept ? trial : null;

  return (
    <div className="space-y-2 border-t border-line pt-2" data-testid="setting-trial">
      {finished && (
        <TrialAnswer
          trial={finished}
          before={before}
          busy={busy}
          number={number}
          onKeep={() => void act(() => keepSettingTrial(finished.id))}
          onApply={() => void act(() => applySettingTrial(finished.id))}
          onStop={() => void act(() => stopRestoringSettingTrial(finished.id))}
          onUndo={() => void act(() => undoSettingTrial(finished.id))}
        />
      )}
      {runs.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2">
          {runs.length > 1 && (
            <Select aria-label={t("gpuClock.trial.runLabel")} value={chosen} onChange={(e) => setRun(e.target.value)}>
              {runs.map((r) => (
                <option key={r.deployment_id} value={r.deployment_id}>
                  {r.name || r.deployment_id}
                </option>
              ))}
            </Select>
          )}
          <Button tip={t("tips.settingTrial.startTrial")}
            size="sm"
            disabled={busy || limit === tryMhz}
            onClick={() =>
              void act(() => startSettingTrial(nodeId, chosen, tryMhz))
            }
          >
            {t("gpuClock.trial.start", { mhz: number(tryMhz), minutes: picked?.minutes ?? 0 })}
          </Button>
          <span className="text-[12.5px] text-muted">{t("gpuClock.trial.realUsers")}</span>
          {picked && picked.nodes.length > 1 && (
            <span className="text-[12.5px] text-muted">{t("gpuClock.trial.everyNode", { nodes: picked.nodes.join(", ") })}</span>
          )}
        </div>
      ) : (
        <p className="text-[12.5px] text-muted">{t("gpuClock.trial.noRun")}</p>
      )}
      <ErrorLine>{error}</ErrorLine>
    </div>
  );
}

type Translate = ReturnType<typeof useI18n>["t"];

/** What changed in one figure, or null when it did not and is not worth a word. */
function figure(t: Translate, kind: "temperature" | "power", m: TrialMetric | undefined, indicative: boolean): string | null {
  if (!m || !m.measurable) return null;
  const text =
    kind === "temperature"
      ? t("gpuClock.trial.temperature.change", { delta: signed(m.change) })
      : t("gpuClock.trial.power.change", { percent: m.percent === null ? "" : signed(m.percent) });
  return kind === "temperature" && indicative ? `${text} ${t("gpuClock.trial.indicative")}` : text;
}

/** The speed's own words: how much, and the range it is in. */
function speedFigure(t: Translate, m: TrialMetric): string {
  const percent = (n: number) => signed(m.a ? (n / m.a) * 100 : 0);
  return t("gpuClock.trial.speed.change", { percent: m.percent === null ? "" : signed(m.percent), low: percent(m.interval[0]), high: percent(m.interval[1]) });
}

/** A setting still to be put back: why, and a way to stop trying. */
function Owed({ trial, busy, onStop }: { trial: Trial; busy: boolean; onStop: () => void }) {
  const { t } = useI18n();
  if (trial.restore_owed.length === 0) return null;
  return (
    <div className="space-y-1" data-testid="setting-trial-owed">
      <p className="text-[12.5px] text-muted">{t("gpuClock.trial.notRestored")}</p>
      {trial.nodes
        .filter((n) => trial.restore_owed.includes(n.node_id))
        .map((n) => (
          <p key={n.node_id} className="text-[12.5px] text-muted">
            {t("gpuClock.trial.owedWhy", { node: n.name, why: trial.restore_why?.[n.node_id] ?? "" })}
          </p>
        ))}
      <Button tip={t("tips.settingTrial.stopTrying")} size="sm" disabled={busy} onClick={onStop}>
        {t("gpuClock.trial.stopTrying")}
      </Button>
    </div>
  );
}

function TrialAnswer({
  trial,
  before,
  busy,
  number,
  onKeep,
  onApply,
  onStop,
  onUndo,
}: {
  trial: Trial;
  before: string;
  busy: boolean;
  number: (n: number) => string;
  onKeep: () => void;
  onApply: () => void;
  onStop: () => void;
  onUndo: () => void;
}) {
  const { t } = useI18n();
  if (trial.status !== "completed") {
    return (
      <div className="space-y-1" data-testid="setting-trial-answer">
      <p className="text-[12.5px] text-muted">
        {t(`gpuClock.trial.ended.${trial.status}`)}
        {trial.status === "error" && trial.message ? ` ${trial.message}.` : ""}{" "}
        {trial.restore_owed.length > 0 ? "" : t("gpuClock.trial.restored")}
        {trial.notes.map((note) => ` ${note}.`).join("")}
      </p>
      <Owed trial={trial} busy={busy} onStop={onStop} />
      </div>
    );
  }
  const verdict = trial.verdict;
  const metrics = verdict?.metrics ?? {};
  const where = trial.nodes.map((n) => n.name).join(", ");
  const mhz = number(trial.value);
  const beside = [figure(t, "temperature", metrics.temperature, !!verdict?.temperature_indicative), figure(t, "power", metrics.power, false)].filter(
    (p): p is string => p !== null,
  );
  const inconclusive = verdict?.call === "traffic" || verdict?.call === "unknown" || !verdict;
  let sentence: string;
  if (verdict?.call === "traffic") {
    sentence = t("gpuClock.trial.traffic");
  } else if (!verdict || verdict.call === "unknown" || !metrics.speed) {
    sentence = t("gpuClock.trial.unknown");
  } else if (verdict.call === "none") {
    sentence = t("gpuClock.trial.noDifference", { mhz, nodes: where, detectable: String(metrics.speed.detectable_percent ?? "") });
    if (beside.length > 0) sentence += ` ${beside.join(", ")}.`;
  } else {
    sentence = t("gpuClock.trial.verdict", { mhz, nodes: where, parts: [speedFigure(t, metrics.speed), ...beside].join(", ") });
  }
  const ids = trial.legs.filter((l) => l.label !== "W" && !l.voided).map((l) => l.benchmark_id).filter(Boolean);
  return (
    <div className="space-y-1" data-testid="setting-trial-answer">
      <p className="text-[13px] font-medium">{sentence}</p>
      {verdict && verdict.call !== "traffic" && !verdict.traffic_checked && (
        <p className="text-[12.5px] text-muted">{t("gpuClock.trial.trafficUnchecked")}</p>
      )}
      {trial.notes.length > 0 && <p className="text-[12.5px] text-muted">{trial.notes.join(". ")}.</p>}
      <Owed trial={trial} busy={busy} onStop={onStop} />
      {inconclusive && !trial.applied_anyway ? (
        <div className="space-y-1">
          <p className="text-[12.5px] text-muted">{t("gpuClock.trial.putBack")}</p>
          <Button tip={t("tips.settingTrial.applyAnyway")} size="sm" disabled={busy} onClick={onApply}>
            {t("gpuClock.trial.applyAnyway", { mhz })}
          </Button>
        </div>
      ) : trial.undone ? (
        <p className="text-[12.5px] text-muted">{t("gpuClock.trial.undone", { before })}</p>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button tip={t("tips.settingTrial.keep")} size="sm" disabled={busy} onClick={onKeep}>
            {t("gpuClock.trial.keep", { mhz: number(trial.value) })}
          </Button>
          <Button tip={t("tips.settingTrial.undo")} size="sm" disabled={busy} onClick={onUndo}>
            {t("gpuClock.trial.undo")}
          </Button>
          {ids.length > 1 && (
            <Link className="text-[12.5px] underline" to={`/benchmarking/compare?ids=${ids.join(",")}&base=${ids[0]}`}>
              {t("gpuClock.trial.compare")}
            </Link>
          )}
        </div>
      )}
    </div>
  );
}
