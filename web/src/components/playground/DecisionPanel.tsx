import { useKept } from "@/hooks/useKept";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { Plus, X } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { Button, ErrorLine, Field, IconButton, Input, Select, Textarea } from "@/ui";
import { formatNumber } from "@/lib/benchmarks";
import { askDecision, type DecisionAnswer, type DecisionQuestion, type PlaygroundRun, duration } from "@/lib/playground";
import { cn } from "@/lib/utils";

interface Row {
  type: DecisionQuestion["type"];
  text: string;
  options: string;
}

export default function DecisionPanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [state, setState] = useKept(run.id, "state", t("playground.decision.example.state"));
  const [rows, setRows] = useKept<Row[]>(run.id, "rows", () => [
    { type: "choice", text: t("playground.decision.example.team"), options: t("playground.decision.example.teams") },
    { type: "yes_no", text: t("playground.decision.example.refund"), options: "" },
    { type: "score", text: t("playground.decision.example.urgent"), options: t("playground.decision.example.levels") },
  ]);
  const [busy, setBusy] = useKept(run.id, "busy", false);
  const [error, setError] = useKept<string | null>(run.id, "error", null);
  const [answer, setAnswer] = useKept<DecisionAnswer | null>(run.id, "answer", null);
  const { begin, done, stop } = usePlaygroundCalls(run.id);

  const patch = (i: number, change: Partial<Row>) => setRows((all) => all.map((r, k) => (k === i ? { ...r, ...change } : r)));

  const go = async () => {
    if (busy) return;
    const call = begin();
    setBusy(true);
    setError(null);
    try {
      const questions = rows
        .filter((r) => r.text.trim())
        .map((r) => ({
          type: r.type,
          text: r.text.trim(),
          options: r.type === "yes_no" ? [] : r.options.split(",").map((o) => o.trim()).filter(Boolean),
        }));
      setAnswer(await askDecision(run.id, state.trim(), questions, call.signal));
    } catch (e) {
      if (wasAborted(e)) return;
      setAnswer(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      done(call);
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4" data-testid="decision-panel">
      <Field label={t("playground.decision.state")} hint={t("playground.decision.stateHint")}>
        {(p) => <Textarea {...p} rows={3} value={state} onChange={(e) => setState(e.target.value)} />}
      </Field>
      <div className="space-y-2">
        {rows.map((r, i) => (
          <div key={i} className="grid items-center gap-2 min-[900px]:grid-cols-[9rem_1fr_1fr_auto]">
            <Select aria-label={t("playground.decision.type")} value={r.type} onChange={(e) => patch(i, { type: e.target.value as Row["type"] })}>
              <option value="choice">{t("playground.decision.choice")}</option>
              <option value="yes_no">{t("playground.decision.yesNo")}</option>
              <option value="score">{t("playground.decision.score")}</option>
            </Select>
            <Input aria-label={t("playground.decision.question")} value={r.text} onChange={(e) => patch(i, { text: e.target.value })} />
            <Input
              aria-label={t("playground.decision.options")}
              placeholder={t("playground.decision.optionsHint")}
              disabled={r.type === "yes_no"}
              value={r.options}
              onChange={(e) => patch(i, { options: e.target.value })}
            />
            <IconButton icon={X} label={t("playground.decision.remove")} onClick={() => setRows((all) => all.filter((_, k) => k !== i))} />
          </div>
        ))}
        <Button tip={t("tips.decisionPanel.addQuestion")} size="sm" icon={Plus} onClick={() => setRows((all) => [...all, { type: "choice", text: "", options: "" }])}>
          {t("playground.decision.add")}
        </Button>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button tip={t("tips.decisionPanel.askDecision")} variant="primary" loading={busy} disabled={!state.trim() || rows.every((r) => !r.text.trim())} onClick={() => void go()}>
          {t("playground.decision.ask")}
        </Button>
        {busy && <Button tip={t("playground.stopTip")} onClick={() => stop()}>{t("playground.stop")}</Button>}
      </div>
      {error && <ErrorLine>{error}</ErrorLine>}
      {answer && (
        <div className="space-y-4" data-testid="decision-answer">
          {answer.answers.map((a, i) => {
            const top = Math.max(...a.bars.map((b) => b.probability ?? -1));
            return (
              <div key={i}>
                <p className="mb-1 text-[14px] font-semibold">{a.question}</p>
                <div className="grid grid-cols-[minmax(0,10rem)_1fr_4rem] items-center gap-x-3 gap-y-1 text-[13px]">
                  {a.bars.map((b) => (
                    <div key={b.label} className="contents">
                      <span className="truncate">{b.label}</span>
                      <span className="h-2 rounded-full bg-bg2">
                        <span
                          className={cn("block h-2 rounded-full", b.probability === top ? "bg-blue-cta" : "bg-muted")}
                          style={{ width: `${(b.probability ?? 0) * 100}%` }}
                        />
                      </span>
                      <span className="text-right">{b.probability === null ? t("playground.decision.unknown") : `${formatNumber(b.probability * 100)}%`}</span>
                    </div>
                  ))}
                </div>
              </div>
            );
          })}
          <p className="text-[12.5px] text-muted">{t("playground.decision.took", { value: duration(answer.seconds) })}</p>
        </div>
      )}
    </div>
  );
}
