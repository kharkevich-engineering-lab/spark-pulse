/** The assistant: a conversation beside whatever page is open.
 *
 * It lies over the right edge of the page without dimming it, so the page
 * stays in use while it answers; on a very wide screen it takes a column of
 * its own, and on a phone the whole screen. It knows which page is open, so
 * "why did this fail" needs no name.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { History, Maximize2, Minimize2, SquarePen, X } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { useQuery } from "@/hooks/useQuery";
import { useStickToEnd } from "@/hooks/useStickToEnd";
import { fetchAssistant, openApproval, useAssistant, type AssistantModel, type Entry } from "@/lib/assistant";
import { PulseIcon } from "@/components/BrandIcons";
import AnswerText from "@/components/chat/AnswerText";
import Composer from "@/components/chat/Composer";
import ToEnd from "@/components/chat/ToEnd";
import ReadError from "@/components/ReadError";
import { Button, ErrorLine, IconButton, Select, Spinner, Tip } from "@/ui";
import AssistantKept from "./AssistantKept";
import { Approval, Step } from "./AssistantParts";

/** Which questions fit the page: a run's, a node's, or the whole installation's. */
export function suggestionsFor(pathname: string): string[] {
  if (/^\/jobs\/./.test(pathname)) return ["runWhy", "runStop", "memory"];
  if (/^\/cluster/.test(pathname)) return ["memory", "nodeTidy", "running"];
  if (/^\/recipes/.test(pathname)) return ["deploy", "memory", "running"];
  return ["running", "failed", "memory", "deploy"];
}

export default function AssistantPanel() {
  const { t } = useI18n();
  const { pathname } = useLocation();
  const { id, entries, busy, wide, runId, setOpen, setWide, choose, send, decide, resume, load, stop, clear } = useAssistant();
  const { data: status, loading, error, refetch } = useQuery(fetchAssistant);
  const [input, setInput] = useState("");
  const [kept, setKept] = useState(false);
  const [failed, setFailed] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const log = useStickToEnd<HTMLDivElement>(kept ? null : entries);

  const able = useMemo(() => (status?.models ?? []).filter((m) => m.tools !== false), [status]);
  const model = able.find((m) => m.run_id === runId) ?? able.find((m) => m.run_id === status?.chosen) ?? null;
  const approval = openApproval(entries);

  useEffect(() => {
    if (!kept) box.current?.focus();
  }, [model?.run_id, kept]);

  // A run that starts or stops while the panel is open changes who can answer.
  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) void refetch();
    }, 15_000);
    return () => clearInterval(timer);
  }, [refetch]);

  const ask = (text: string) => {
    if (!model || !text.trim() || busy) return;
    setInput("");
    setKept(false);
    log.toEnd();
    void send(text.trim(), model.run_id, pathname);
  };

  const openTalk = async (talk: string) => {
    setFailed("");
    try {
      await load(talk);
      setKept(false);
      log.toEnd();
    } catch (e) {
      setFailed(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- Escape closes the panel from any control inside it
    <aside
      aria-label={t("assistant.title")}
      data-testid="assistant-panel"
      onKeyDown={(e) => {
        if (e.key === "Escape") setOpen(false);
      }}
      className={cn(
        "fixed inset-y-0 right-0 z-50 flex w-full flex-col border-l border-line bg-bg shadow-2xl",
        wide ? "min-[700px]:w-[min(760px,70vw)]" : "min-[700px]:w-[420px] min-[1700px]:shadow-none",
      )}
    >
      <header className="flex h-14 shrink-0 items-center gap-2 border-b border-line pl-4 pr-2">
        <PulseIcon className="shrink-0 text-blue2" size={20} />
        <h2 className="text-[15px] font-bold tracking-[-0.01em]">{t("assistant.title")}</h2>
        <span className="ml-auto" />
        <IconButton
          size="sm"
          icon={SquarePen}
          label={t("assistant.fresh")}
          className="border-transparent"
          disabled={entries.length === 0 && !kept}
          onClick={() => {
            clear();
            setKept(false);
          }}
        />
        <IconButton
          size="sm"
          icon={History}
          label={t("assistant.kept")}
          aria-pressed={kept}
          className={cn("border-transparent", kept && "bg-surface")}
          onClick={() => {
            setFailed("");
            setKept(!kept);
          }}
        />
        <IconButton
          size="sm"
          icon={wide ? Minimize2 : Maximize2}
          label={t(wide ? "assistant.narrower" : "assistant.wider")}
          className="border-transparent max-[699px]:hidden"
          onClick={() => setWide(!wide)}
        />
        <IconButton size="sm" icon={X} label={t("assistant.close")} className="border-transparent" onClick={() => setOpen(false)} />
      </header>

      <div className="relative min-h-0 flex-1">
        {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scrolling region is reached with the keyboard to be scrolled */}
        <div ref={log.ref} onScroll={log.onScroll} tabIndex={0} role="region" aria-label={t("assistant.conversation")} className="h-full overflow-y-auto px-4 py-4">
          {loading && !status && <Spinner size="sm" label={t("common.loading")} />}
          <ReadError what={t("readErrors.assistant")} error={error} onRetry={refetch} />
          {failed && <ErrorLine>{failed}</ErrorLine>}
          {kept && <AssistantKept current={id} onOpen={(talk) => void openTalk(talk)} onGone={clear} />}
          {!kept && status && !model && entries.length === 0 && <NoModel able={able} models={status.models} onChoose={choose} />}
          {!kept && model && entries.length === 0 && (
            <div className="space-y-4">
              <p className="text-[14px] leading-relaxed">{t("assistant.hello")}</p>
              <ul className="space-y-2">
                {suggestionsFor(pathname).map((id) => (
                  <li key={id}>
                    <Tip text={t("tips.assistantPanel.suggestion")}><button
                      type="button"
                      onClick={() => ask(t(`assistant.suggest.${id}`))}
                      className="w-full rounded-md border border-line bg-surface px-3 py-2 text-left text-[13.5px] transition-colors hover:border-line-strong"
                    >
                      {t(`assistant.suggest.${id}`)}
                    </button></Tip>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {!kept && entries.length > 0 && (
            <ol className="space-y-5" aria-busy={busy} data-testid="assistant-log">
              {entries.map((entry, i) => (
                <Said
                  key={i}
                  entry={entry}
                  answers={newVoice(entries, i)}
                  last={i === entries.length - 1}
                  busy={busy || !model}
                  onDecide={(yes, always) => model && void decide(yes, always, model.run_id, pathname)}
                  onResume={() => model && void resume(model.run_id, pathname)}
                />
              ))}
            </ol>
          )}
        </div>
        <ToEnd show={log.away && entries.length > 0 && !kept} onClick={log.toEnd} />
      </div>

      <div className="shrink-0 border-t border-line p-3">
        {status && !model && (entries.length > 0 || kept) && (
          <div className="mb-3" data-testid="assistant-nobody">
            <NoModel able={able} models={status.models} onChoose={choose} />
          </div>
        )}
        <Composer
          ref={box}
          value={input}
          onChange={setInput}
          onSend={() => ask(input)}
          onStop={stop}
          busy={busy}
          disabled={!model}
          label={t("assistant.message")}
          placeholder={approval ? t("assistant.placeholderApproval") : t("assistant.placeholder")}
        >
          {model && status && (
            <Select
              aria-label={t("assistant.model")}
              value={model.run_id}
              onChange={(e) => choose(e.target.value)}
              className="h-8 max-w-[260px] border-transparent bg-transparent text-[12.5px] text-muted"
            >
              {status.models.map((m) => (
                <option key={m.run_id} value={m.run_id} disabled={m.tools === false}>
                  {m.tools === false ? t("assistant.cannotUse", { model: m.name || m.model }) : m.name || m.model}
                </option>
              ))}
            </Select>
          )}
        </Composer>
      </div>
    </aside>
  );
}

/** The model that answers here, when it is not the one that answered before. */
export function newVoice(entries: Entry[], at: number): string | null {
  const said = entries.slice(0, at + 1).flatMap((e) => (e.role === "assistant" && e.model ? [e.model] : []));
  const entry = entries[at];
  if (entry.role !== "assistant" || !entry.model || said.length < 2) return null;
  return said[said.length - 2] === entry.model ? null : entry.model;
}

interface SaidProps {
  entry: Entry;
  answers: string | null;
  last: boolean;
  busy: boolean;
  onDecide: (approve: boolean, always: boolean) => void;
  onResume: () => void;
}

function Said({ entry, answers, last, busy, onDecide, onResume }: SaidProps) {
  const { t } = useI18n();
  if (entry.role === "user") {
    return (
      <li data-role="user" className="ml-auto w-fit max-w-[88%] whitespace-pre-wrap break-words rounded-md border border-line bg-bg2 px-3 py-2 text-[14px]">
        {entry.text}
      </li>
    );
  }
  const tail = entry.parts[entry.parts.length - 1];
  // Between two words, or two steps, there is nothing to show but that it works.
  const waiting = last && busy && (!tail || tail.kind === "thinking" || (tail.kind === "step" && tail.state !== "running") || (tail.kind === "approval" && tail.state !== "open"));
  return (
    <li data-role="assistant" aria-live={last && !busy ? "polite" : "off"} className="space-y-2.5 text-[14px]">
      {answers && <p className="text-[12px] text-muted">{t("assistant.answers", { model: answers })}</p>}
      {entry.parts.map((part, i) =>
        part.kind === "text" ? (
          <AnswerText key={i} text={part.text} />
        ) : part.kind === "step" ? (
          <Step key={i} part={part} />
        ) : part.kind === "approval" ? (
          // Approved and under way: the step that follows says what it did.
          part.state === "approved" && entry.parts.some((p) => p.kind === "step" && p.id === part.id) ? null : (
            <Approval key={i} part={part} busy={busy} onDecide={onDecide} />
          )
        ) : null,
      )}
      {waiting && (
        <p className="flex items-center gap-1.5 text-[12.5px] text-muted">
          <Spinner size="sm" label={t("assistant.working")} />
          {t("assistant.thinking")}
        </p>
      )}
      {entry.stopped && <p className="text-[12.5px] text-muted">{t("playground.chat.stopped")}</p>}
      {entry.rounds && <p className="text-[12.5px] text-warn">{t("assistant.rounds")}</p>}
      {entry.error && <ErrorLine>{entry.error}</ErrorLine>}
      {last && !busy && (entry.error || entry.rounds) && (
        <Button tip={t("tips.assistantPanel.resumeTurn")} size="sm" onClick={onResume}>{t(entry.error ? "assistant.again" : "assistant.goOn")}</Button>
      )}
    </li>
  );
}

/** Nobody to answer: which run could, or what to start. */
function NoModel({ able, models, onChoose }: { able: AssistantModel[]; models: AssistantModel[]; onChoose: (runId: string) => void }) {
  const { t } = useI18n();
  const navigate = useNavigate();
  if (able.length > 1) {
    return (
      <div className="space-y-3">
        <p className="text-[14px]">{t("assistant.choose")}</p>
        <ul className="space-y-2">
          {able.map((m) => (
            <li key={m.run_id}>
              <Tip text={t("tips.assistantPanel.chooseRun")}><button
                type="button"
                onClick={() => onChoose(m.run_id)}
                className="w-full rounded-md border border-line bg-surface px-3 py-2 text-left transition-colors hover:border-line-strong"
              >
                <span className="block truncate text-[13.5px] font-medium">{m.name}</span>
                <span className="block truncate text-[12px] text-muted">{m.model}</span>
              </button></Tip>
            </li>
          ))}
        </ul>
        <p className="text-[12.5px] text-muted">{t("assistant.chooseDefault")}</p>
      </div>
    );
  }
  return (
    <div className="space-y-3">
      <p className="text-[14px]">{t(models.length > 0 ? "assistant.noTools" : "assistant.noModel")}</p>
      {models.length > 0 && <p className="text-[12.5px] text-muted">{t("assistant.noToolsHelp")}</p>}
      <Button tip={t("tips.assistantPanel.openRecipes")} size="sm" variant="primary" onClick={() => navigate("/recipes")}>{t("playground.empty.action")}</Button>
    </div>
  );
}
