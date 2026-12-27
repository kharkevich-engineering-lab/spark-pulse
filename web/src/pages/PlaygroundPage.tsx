/** Playground: try a running model from the app, and check that it works.
 *
 * Pick a run that is ready (named by model, node and kind); the kind decides the
 * panel. One button, Check this model, sends one small request and says in plain
 * words whether it works. Nothing typed here is kept: a conversation lives in
 * this page and is gone when it closes.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { wasAborted } from "@/hooks/usePlaygroundCalls";
import { Link, useSearchParams } from "react-router-dom";
import { FlaskConical } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { useQuery } from "@/hooks/useQuery";
import { Button, EmptyState, ErrorLine, Field, PageHeader, Select, Skeleton } from "@/ui";
import CheckVerdict from "@/components/playground/CheckVerdict";
import { PLAYGROUND_KINDS } from "@/components/playground/kinds";
import { checkModel, fetchPlaygroundRuns, type CheckResult, type PlaygroundRun } from "@/lib/playground";

function runLabel(run: PlaygroundRun, t: (key: string, vars?: Record<string, string | number>) => string): string {
  return t(run.node ? "playground.runLabel" : "playground.runLabelNoNode", {
    model: run.model || run.name,
    node: run.node,
    kind: t(`benchmarking.kind.${run.kind}`),
  });
}

export default function PlaygroundPage() {
  const { t } = useI18n();
  const [params, setParams] = useSearchParams();
  const read = useCallback((signal?: AbortSignal) => fetchPlaygroundRuns(signal), []);
  const { data, loading, error } = useQuery(read);
  const [result, setResult] = useState<CheckResult | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);

  const runs = data ?? [];
  const wanted = params.get("run");
  const chosen = runs.find((r) => r.id === wanted) ?? runs.find((r) => r.supported) ?? runs[0] ?? null;

  const checkCall = useRef<AbortController | null>(null);

  // A different run is a different conversation: the last verdict is not its,
  // and a check still on its way is ended. Leaving the page ends it too.
  useEffect(() => {
    setResult(null);
    setCheckError(null);
    setChecking(false);
    return () => {
      checkCall.current?.abort();
      checkCall.current = null;
    };
  }, [chosen?.id]);

  const check = async () => {
    if (!chosen) return;
    checkCall.current?.abort();
    const call = new AbortController();
    checkCall.current = call;
    setChecking(true);
    setCheckError(null);
    try {
      const got = await checkModel(chosen.id, call.signal);
      if (!call.signal.aborted) setResult(got);
    } catch (e) {
      if (wasAborted(e) || call.signal.aborted) return;
      setResult(null);
      setCheckError(e instanceof Error ? e.message : String(e));
    } finally {
      if (!call.signal.aborted) setChecking(false);
    }
  };

  const Panel = chosen?.supported ? PLAYGROUND_KINDS[chosen.kind] : undefined;

  return (
    <div className="space-y-6" data-testid="playground-page">
      <PageHeader
        title={t("playground.title")}
        description={t("playground.description")}
        actions={
          <Button variant="primary" icon={FlaskConical} loading={checking} disabled={!Panel} onClick={() => void check()}>
            {t("playground.check.button")}
          </Button>
        }
      />
      {loading && !data && <Skeleton variant="table" label={t("common.loading")} />}
      {error && <ErrorLine>{t("playground.failed", { error })}</ErrorLine>}
      {data && runs.length === 0 && (
        <EmptyState
          icon={FlaskConical}
          action={
            <Link to="/recipes">
              <Button variant="primary">{t("playground.empty.action")}</Button>
            </Link>
          }
        >
          {t("playground.empty.title")}
        </EmptyState>
      )}
      {chosen && (
        <>
          <Field label={t("playground.run")}>
            {(p) => (
              <Select {...p} className="py-0!" data-testid="playground-run" value={chosen.id} onChange={(e) => setParams({ run: e.target.value })}>
                {runs.map((r) => (
                  <option key={r.id} value={r.id} disabled={!r.supported}>
                    {runLabel(r, t)}
                    {r.later ? ` - ${t("playground.later")}` : ""}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          {runs.some((r) => r.later) && <p className="text-[12.5px] text-muted">{t("playground.laterNote")}</p>}
          {checkError && <ErrorLine>{checkError}</ErrorLine>}
          {result && <CheckVerdict result={result} />}
          {Panel && <Panel key={chosen.id} run={chosen} />}
          <p className="text-[12.5px] text-muted">{t("playground.kept")}</p>
        </>
      )}
    </div>
  );
}
