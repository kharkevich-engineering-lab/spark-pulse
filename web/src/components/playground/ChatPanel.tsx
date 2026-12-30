/** Chat: a streamed conversation with the run.
 *
 * The conversation lives in this component and nowhere else. A model's words
 * are untrusted: they are drawn from Markdown with no HTML, and a picture is
 * only ever the one the person attached (a data URL), so nothing remote loads.
 */

import { useRef, useState } from "react";
import AnswerText from "@/components/chat/AnswerText";
import Composer from "@/components/chat/Composer";
import ToEnd from "@/components/chat/ToEnd";
import { useStickToEnd } from "@/hooks/useStickToEnd";
import { useKept } from "@/hooks/useKept";
import { CLEARED } from "@/lib/playgroundStore";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { ImagePlus, Trash2 } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { ErrorLine, Field, IconButton, Input, Select, Spinner, Tip } from "@/ui";
import { formatNumber } from "@/lib/benchmarks";
import {
  answerFigures,
  readDataUrl,
  streamChat,
  type AnswerFigures,
  type ChatTurn,
  type ChatUsage,
  type PlaygroundRun,
} from "@/lib/playground";
import { DEFAULT_MAX_TOKENS, MAX_TOKENS, duration } from "@/lib/playground";
import { cn } from "@/lib/utils";
import Fold from "@/ui/Fold";

interface Message {
  role: "user" | "assistant";
  text: string;
  picture?: string;
  thinking?: string;
  figures?: AnswerFigures;
  stopped?: boolean;
  cutShort?: boolean;
  thinkingWasOff?: boolean;
  error?: string;
}

export default function ChatPanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [messages, setMessages] = useKept<Message[]>(run.id, "messages", []);
  const [input, setInput] = useKept(run.id, "input", "");
  const [system, setSystem] = useKept(run.id, "system", "");
  const [maxTokens, setMaxTokens] = useKept(run.id, "maxTokens", String(DEFAULT_MAX_TOKENS));
  const [temperature, setTemperature] = useKept(run.id, "temperature", "");
  const [thinking, setThinking] = useKept(run.id, "thinking", "default");
  const [picture, setPicture] = useKept<File | null>(run.id, "picture", null);
  const [busy, setBusy] = useKept(run.id, "busy", false);
  const sending = useRef(false);
  const { begin, done, stop } = usePlaygroundCalls(run.id);
  const [pictureError, setPictureError] = useState(false);
  const pictureInput = useRef<HTMLInputElement>(null);

  const patchLast = (change: (m: Message) => Message) =>
    setMessages((all) => all.map((m, i) => (i === all.length - 1 ? change(m) : m)));

  const changed = [system.trim() !== "", maxTokens !== String(DEFAULT_MAX_TOKENS), temperature !== "", thinking !== "default"].filter(Boolean).length;

  const send = async () => {
    const text = input.trim();
    // A second Enter before the first has started must not send twice.
    if ((!text && !picture) || busy || sending.current) return;
    sending.current = true;
    let attached: string | undefined;
    try {
      attached = picture ? await readDataUrl(picture) : undefined;
    } catch {
      setPictureError(true);
      sending.current = false;
      return;
    }
    setPictureError(false);
    const history = [...messages, { role: "user" as const, text, picture: attached }];
    const turns: ChatTurn[] = [
      ...(system.trim() ? [{ role: "system" as const, content: system.trim() }] : []),
      ...history.map((m): ChatTurn =>
        m.picture
          ? { role: m.role, content: [{ type: "text", text: m.text }, { type: "image_url", image_url: { url: m.picture } }] }
          : { role: m.role, content: m.text },
      ),
    ];
    setMessages([...history, { role: "assistant", text: "" }]);
    setInput("");
    setPicture(null);
    if (pictureInput.current) pictureInput.current.value = "";
    setBusy(true);
    const controller = begin();
    const thinkingOff = thinking === "off";
    const started = performance.now();
    let first: number | null = null;
    let usage: ChatUsage | null = null;
    let stopped = false;
    let complete = false;
    try {
      ({ complete } = await streamChat(
        run.id,
        turns,
        {
          max_tokens: Math.max(1, Math.min(Number(maxTokens) || DEFAULT_MAX_TOKENS, MAX_TOKENS)),
          temperature: temperature === "" ? null : Number(temperature),
          thinking: thinking === "off" ? false : null,
        },
        (delta) => {
          if ((delta.content || delta.thinking) && first === null) first = performance.now();
          if (delta.usage) usage = delta.usage;
          patchLast((m) => ({
            ...m,
            text: m.text + (delta.content ?? ""),
            thinking: delta.thinking ? (m.thinking ?? "") + delta.thinking : m.thinking,
          }));
        },
        controller.signal,
      ));
    } catch (e) {
      // A call ended with a reason rejects with the reason, not an AbortError.
      if (wasAborted(e) || controller.signal.aborted) stopped = true;
      else patchLast((m) => ({ ...m, error: e instanceof Error ? e.message : String(e) }));
    }
    done(controller);
    // The conversation was cleared: there is no answer left to finish.
    if (controller.signal.reason === CLEARED) return;
    patchLast((m) => ({
      ...m,
      stopped,
      thinkingWasOff: thinkingOff,
      cutShort: !stopped && !m.error && !complete,
      figures: m.error ? undefined : answerFigures(started, first, performance.now(), usage),
    }));
    setBusy(false);
    sending.current = false;
  };

  const clear = () => {
    stop(CLEARED);
    sending.current = false;
    setBusy(false);
    setMessages([]);
  };

  const log = useStickToEnd<HTMLDivElement>(messages);

  return (
    <div className="flex min-h-[420px] flex-1 flex-col overflow-hidden rounded-md border border-line bg-surface" data-testid="chat-panel">
      <div className="relative min-h-0 flex-1">
        {/* The log scrolls on its own: the box to write in stays where it is. */}
        {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scrolling region is reached with the keyboard to be scrolled */}
        <div ref={log.ref} onScroll={log.onScroll} tabIndex={0} role="region" aria-label={t("playground.chat.conversation")} className="h-full overflow-y-auto px-4" data-testid="chat-scroll">
          {messages.length === 0 && (
            <p className="flex h-full items-center justify-center px-4 text-center text-[13px] text-muted">{t("playground.chat.empty")}</p>
          )}
          <ol className={cn("mx-auto max-w-[52rem] space-y-5", messages.length > 0 && "py-5")} aria-busy={busy} data-testid="chat-log">
            {messages.map((m, i) => (
              <li
                key={i}
                data-role={m.role}
                aria-live={m.role === "assistant" && i === messages.length - 1 && !busy ? "polite" : "off"}
                className={cn("text-[14px]", m.role === "user" && "ml-auto w-fit max-w-[85%] rounded-md border border-line bg-bg2 px-3 py-2")}
              >
                {m.picture && <img src={m.picture} alt={t("playground.chat.pictureSent")} className="mb-2 max-h-48 max-w-full rounded-sm" />}
                {m.thinking && (
                  <details className="mb-2 text-[13px] text-muted">
                    <summary className="cursor-pointer">{t("playground.chat.thought")}</summary>
                    <p className="mt-1 whitespace-pre-wrap break-words border-l-2 border-line pl-3">{m.thinking}</p>
                  </details>
                )}
                {m.role === "assistant" ? <AnswerText text={m.text} /> : m.text && <p className="whitespace-pre-wrap break-words">{m.text}</p>}
                {busy && i === messages.length - 1 && !m.text && !m.thinking && <Spinner size="sm" label={t("common.loading")} />}
                {m.error && <ErrorLine>{m.error}</ErrorLine>}
                {m.stopped && <p className="mt-1 text-[12.5px] text-muted">{t("playground.chat.stopped")}</p>}
                {m.thinkingWasOff && m.thinking && <p className="mt-1 text-[12.5px] text-muted">{t("playground.chat.thinksAnyway")}</p>}
                {m.cutShort && <p className="mt-1 text-[12.5px] text-warn">{t("playground.chat.cutShort")}</p>}
                {m.figures && <Figures figures={m.figures} />}
              </li>
            ))}
          </ol>
        </div>
        <ToEnd show={log.away} onClick={log.toEnd} />
      </div>

      <div className="border-t border-line px-4 pb-1 pt-3">
        <div className="mx-auto max-w-[52rem]">
          <Composer
            value={input}
            onChange={setInput}
            onSend={() => {
              log.toEnd();
              void send();
            }}
            onStop={() => stop()}
            busy={busy}
            ready={picture !== null}
            label={t("playground.chat.message")}
            placeholder={t("playground.chat.placeholder")}
          >
            <IconButton size="sm" icon={ImagePlus} label={t("playground.chat.attach")} className="border-transparent" onClick={() => pictureInput.current?.click()} />
            <IconButton size="sm" icon={Trash2} label={t("playground.chat.clear")} className="border-transparent" onClick={clear} disabled={messages.length === 0 && !busy} />
            {picture && <span className="min-w-0 truncate text-[12.5px] text-muted">{picture.name}</span>}
            <Tip text={null}><input
              ref={pictureInput}
              type="file"
              accept="image/*"
              hidden
              data-testid="chat-picture"
              onChange={(e) => setPicture(e.target.files?.[0] ?? null)}
            /></Tip>
          </Composer>
          {pictureError && <ErrorLine>{t("playground.fileUnreadable")}</ErrorLine>}
        </div>
      </div>

      <div className="px-4" data-testid="chat-options">
        <div className="mx-auto max-w-[52rem] py-2"><Fold
          title={
            <>
              {t("playground.chat.options")}
              {changed > 0 && <span className="ml-2 font-normal text-muted">{t("playground.chat.optionsChanged", { count: changed })}</span>}
            </>
          }
        >
      <div className="grid gap-3 pb-1 min-[600px]:grid-cols-2 min-[1000px]:grid-cols-[2fr_1fr_1fr_1fr]">
          <Field tip={t("tips.chatPanel.systemPrompt")} label={t("playground.chat.system")}>
            {(p) => <Input {...p} value={system} onChange={(e) => setSystem(e.target.value)} />}
          </Field>
          <Field tip={t("tips.chatPanel.maxTokens")} label={t("playground.chat.maxTokens")}>
            {(p) => <Input {...p} type="number" min={1} max={MAX_TOKENS} value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} />}
          </Field>
          <Field tip={t("tips.chatPanel.temperature")} label={t("playground.chat.temperature")}>
            {(p) => (
              <Input {...p} type="number" min={0} max={2} step={0.1} placeholder={t("playground.chat.modelDefault")} value={temperature} onChange={(e) => setTemperature(e.target.value)} />
            )}
          </Field>
          <Field label={t("playground.chat.thinking")} hint={t("playground.chat.thinkingHint")}>
            {(p) => (
              <Select {...p} value={thinking} onChange={(e) => setThinking(e.target.value)}>
                <option value="default">{t("playground.chat.modelDefault")}</option>
                <option value="off">{t("playground.chat.thinkingOff")}</option>
              </Select>
            )}
          </Field>
        </div>
        </Fold></div>
      </div>
    </div>
  );
}

function Figures({ figures }: { figures: AnswerFigures }) {
  const { t } = useI18n();
  const parts = [
    figures.firstTokenSeconds !== null && t("playground.chat.firstToken", { value: duration(figures.firstTokenSeconds) }),
    figures.tokensPerSecond !== null && t("playground.chat.rate", { value: formatNumber(figures.tokensPerSecond) }),
    figures.tokensIn !== null && t("playground.chat.tokensIn", { value: figures.tokensIn }),
    figures.tokensOut !== null && t("playground.chat.tokensOut", { value: figures.tokensOut }),
    t("playground.chat.took", { value: duration(figures.totalSeconds) }),
  ].filter(Boolean);
  return (
    <p className="mt-2 text-[12.5px] text-muted" data-testid="chat-figures">
      {parts.join(" · ")}
    </p>
  );
}
