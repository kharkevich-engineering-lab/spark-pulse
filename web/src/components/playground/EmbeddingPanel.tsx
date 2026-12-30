import { useKept } from "@/hooks/useKept";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { useI18n } from "@/lib/i18n";
import { Button, ErrorLine, Field, Textarea } from "@/ui";
import { formatNumber } from "@/lib/benchmarks";
import { embedTexts, type EmbeddingAnswer, type PlaygroundRun, duration } from "@/lib/playground";

export default function EmbeddingPanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [first, setFirst] = useKept(run.id, "first", "");
  const [second, setSecond] = useKept(run.id, "second", "");
  const [busy, setBusy] = useKept(run.id, "busy", false);
  const [error, setError] = useKept<string | null>(run.id, "error", null);
  const [answer, setAnswer] = useKept<EmbeddingAnswer | null>(run.id, "answer", null);
  const { begin, done, stop } = usePlaygroundCalls(run.id);

  const go = async () => {
    if (busy) return;
    const call = begin();
    setBusy(true);
    setError(null);
    try {
      setAnswer(await embedTexts(run.id, [first.trim(), ...(second.trim() ? [second.trim()] : [])], call.signal));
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
    <div className="space-y-4" data-testid="embedding-panel">
      <div className="grid gap-3 min-[900px]:grid-cols-2">
        <Field tip={t("tips.embeddingPanel.embeddingText")} label={t("playground.embedding.first")}>
          {(p) => <Textarea {...p} rows={3} value={first} onChange={(e) => setFirst(e.target.value)} />}
        </Field>
        <Field label={t("playground.embedding.second")} hint={t("playground.embedding.secondHint")}>
          {(p) => <Textarea {...p} rows={3} value={second} onChange={(e) => setSecond(e.target.value)} />}
        </Field>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button tip={t("tips.embeddingPanel.embed")} variant="primary" loading={busy} disabled={!first.trim()} onClick={() => void go()}>
          {t("playground.embedding.embed")}
        </Button>
        {busy && <Button tip={t("playground.stopTip")} onClick={() => stop()}>{t("playground.stop")}</Button>}
      </div>
      {error && <ErrorLine>{error}</ErrorLine>}
      {answer && (
        <dl className="grid gap-x-6 gap-y-1 text-[14px] min-[600px]:grid-cols-[auto_1fr]" data-testid="embedding-answer">
          <dt className="text-muted">{t("playground.embedding.dimensions")}</dt>
          <dd>{answer.dimensions}</dd>
          {answer.similarity !== null && (
            <>
              <dt className="text-muted">{t("playground.embedding.similarity")}</dt>
              <dd data-testid="embedding-similarity">{formatNumber(answer.similarity)}</dd>
            </>
          )}
          {answer.tokens !== null && (
            <>
              <dt className="text-muted">{t("playground.embedding.tokens")}</dt>
              <dd>{answer.tokens}</dd>
            </>
          )}
          <dt className="text-muted">{t("playground.embedding.preview")}</dt>
          <dd className="break-all font-mono text-[12.5px]">{answer.preview[0]?.join(", ")} …</dd>
          <dt className="text-muted">{t("playground.embedding.took")}</dt>
          <dd>{duration(answer.seconds)}</dd>
        </dl>
      )}
    </div>
  );
}
