/** Measure a node setting before and after, on a run that is already serving.
 *
 *  It starts nothing: the person picks a run that serves now. The button says how
 *  long it takes and that the run's real users will notice. While it runs the
 *  setting alternates (A B A B); if it is cancelled, fails or the control plane
 *  restarts the setting goes back, and the answer says so. A finished one offers
 *  keep or undo, and the four benchmarks to compare. */

import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { cancelSettingTrial, fetchTrialRuns, fetchTrials, keepSettingTrial, startSettingTrial, undoSettingTrial } from "@/lib/api";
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
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => void load(), POLL_MS);
    return () => clearInterval(timer);
  }, [running, load]);

  // The setting the trial changed: the card above reads it again once it ends.
  const status = trial?.status;
  useEffect(() => {
    if (status && status !== "running") onChanged?.();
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
        <Button size="sm" disabled={busy} onClick={() => void act(() => cancelSettingTrial(trial.id))}>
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
          <Button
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

function figure(t: ReturnType<typeof useI18n>["t"], kind: "speed" | "temperature" | "power", m: TrialMetric | undefined): string | null {
  if (!m) return null;
  if (!m.measurable) return t(`gpuClock.trial.${kind}.same`);
  if (kind === "temperature") return t("gpuClock.trial.temperature.change", { delta: signed(m.change) });
  return t(`gpuClock.trial.${kind}.change`, { percent: m.percent === null ? "" : signed(m.percent) });
}

function TrialAnswer({
  trial,
  before,
  busy,
  number,
  onKeep,
  onUndo,
}: {
  trial: Trial;
  before: string;
  busy: boolean;
  number: (n: number) => string;
  onKeep: () => void;
  onUndo: () => void;
}) {
  const { t } = useI18n();
  if (trial.status !== "completed") {
    return (
      <p className="text-[12.5px] text-muted" data-testid="setting-trial-answer">
        {t(`gpuClock.trial.ended.${trial.status}`)}
        {trial.status === "error" && trial.message ? ` ${trial.message}.` : ""}{" "}
        {trial.restore_owed.length > 0 ? t("gpuClock.trial.notRestored") : t("gpuClock.trial.restored")}
        {trial.notes.map((note) => ` ${note}.`).join("")}
      </p>
    );
  }
  const metrics = trial.verdict?.metrics ?? {};
  const parts = [figure(t, "speed", metrics.speed), figure(t, "temperature", metrics.temperature), figure(t, "power", metrics.power)].filter(
    (p): p is string => p !== null,
  );
  const where = trial.nodes.map((n) => n.name).join(", ");
  const sentence = !trial.verdict?.measurable
    ? t("gpuClock.trial.noDifference", { mhz: number(trial.value), nodes: where })
    : t("gpuClock.trial.verdict", { mhz: number(trial.value), nodes: where, parts: parts.join(", ") });
  const ids = trial.legs.map((l) => l.benchmark_id).filter(Boolean);
  return (
    <div className="space-y-1" data-testid="setting-trial-answer">
      <p className="text-[13px] font-medium">{sentence}</p>
      {trial.notes.length > 0 && <p className="text-[12.5px] text-muted">{trial.notes.join(". ")}.</p>}
      {trial.restore_owed.length > 0 && <p className="text-[12.5px] text-muted">{t("gpuClock.trial.notRestored")}</p>}
      {trial.undone ? (
        <p className="text-[12.5px] text-muted">{t("gpuClock.trial.undone", { before })}</p>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" disabled={busy} onClick={onKeep}>
            {t("gpuClock.trial.keep", { mhz: number(trial.value) })}
          </Button>
          <Button size="sm" disabled={busy} onClick={onUndo}>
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
