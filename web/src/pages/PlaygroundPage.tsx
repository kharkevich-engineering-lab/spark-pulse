/** Playground: try a running model from the app, and check that it works.
 *
 * Pick a run that is ready (named by model, node and kind); the kind decides the
 * panel. One button, Check this model, sends one small request and says in plain
 * words whether it works. Nothing typed here is kept: a conversation lives in
 * this page and is gone when it closes.
 */

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { wasAborted } from "@/hooks/usePlaygroundCalls";
import { Link, useSearchParams } from "react-router-dom";
import { FlaskConical } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { useQuery } from "@/hooks/useQuery";
import { fetchNodes } from "@/lib/api";
import { Button, ConfirmModal, EmptyState, ErrorLine, Field, PageHeader, Select, Skeleton } from "@/ui";
import CheckVerdict from "@/components/playground/CheckVerdict";
import { PLAYGROUND_KINDS } from "@/components/playground/kinds";
import { cn, formatSize } from "@/lib/utils";
import { clearKept, keptBytes, restoreKept, watchAll } from "@/lib/playgroundStore";
import { checkModel, fetchPlaygroundRuns, type CheckResult, type PlaygroundRun } from "@/lib/playground";

function runLabel(run: PlaygroundRun, node: string, t: (key: string, vars?: Record<string, string | number>) => string): string {
  return t(node ? "playground.runLabel" : "playground.runLabelNoNode", {
    name: run.name || run.model,
    node,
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
  // What an earlier visit kept is read back before a panel is drawn, so a
  // panel starts from it and not from nothing.
  const [restored, setRestored] = useState(false);
  useEffect(() => {
    let here = true;
    void restoreKept().then(() => here && setRestored(true));
    return () => {
      here = false;
    };
  }, []);
  const kept = useSyncExternalStore(watchAll, keptBytes);
  const [clearing, setClearing] = useState(false);

  const { data: nodes } = useQuery(fetchNodes); // silent-read: a run is then named by its node's address
  // An empty address is the control plane's own machine.
  const nodeOf = (run: PlaygroundRun) =>
    run.node
      ? run.node.split(", ").map((a) => nodes?.find((n) => n.address === a)?.name ?? a).join(" + ")
      : nodes?.find((n) => n.is_control_plane)?.name ?? "";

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

  // A conversation fills the window and scrolls inside itself; the other kinds
  // are forms, as long as what they answer.
  const chatting = Boolean(chosen?.supported) && chosen?.kind === "chat";
  const Panel = chosen?.supported ? PLAYGROUND_KINDS[chosen.kind] : undefined;

  return (
    <div className={cn("space-y-4", chatting && "flex flex-col min-[900px]:-mb-10 min-[900px]:h-[calc(100dvh-2.25rem)] max-[899px]:-mb-8 max-[899px]:h-[calc(100dvh-5.75rem)]")} data-testid="playground-page">
      <PageHeader
        title={t("playground.title")}
        description={t("playground.description")}
        actions={
          <Button tip={t("tips.playgroundPage.checkModel")} icon={FlaskConical} loading={checking} disabled={!Panel} onClick={() => void check()}>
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
              <Button tip={t("tips.playgroundPage.openRecipes")} variant="primary">{t("playground.empty.action")}</Button>
            </Link>
          }
        >
          {t("playground.empty.title")}
        </EmptyState>
      )}
      {chosen && (
        <>
          <Field label={t("playground.run")} hint={chosen.model} className="max-w-[560px]">
            {(p) => (
              <Select {...p} data-testid="playground-run" value={chosen.id} onChange={(e) => setParams({ run: e.target.value })}>
                {runs.map((r) => (
                  <option key={r.id} value={r.id} disabled={!r.supported}>
                    {runLabel(r, nodeOf(r), t)}
                    {r.later ? ` - ${t("playground.later")}` : ""}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          {runs.some((r) => r.later) && <p className="text-[12.5px] text-muted">{t("playground.laterNote")}</p>}
          {checkError && <ErrorLine>{checkError}</ErrorLine>}
          {result && <CheckVerdict result={result} />}
          {Panel && restored && <Panel key={chosen.id} run={chosen} />}
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-muted" data-testid="playground-kept">
            <span>{kept > 0 ? t("playground.kept", { size: formatSize(kept) }) : t("playground.keptNothing")}</span>
            <Button size="sm" tip={t("playground.clearKeptTip")} onClick={() => setClearing(true)}>
              {t("playground.clearKept")}
            </Button>
          </p>
          <ConfirmModal
            open={clearing}
            onClose={() => setClearing(false)}
            // Closed when the browser has forgotten, not before: a reload in
            // between would bring the history back.
            onConfirm={async () => {
              await clearKept();
              setClearing(false);
            }}
            title={t("playground.clearKeptTitle")}
            message={t("playground.clearKeptMessage")}
            confirmLabel={t("playground.clearKept")}
            confirmVariant="danger"
          />
        </>
      )}
    </div>
  );
}
