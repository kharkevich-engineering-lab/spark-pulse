/** Chat: a streamed conversation with the run.
 *
 * The conversation lives in this component and nowhere else. A model's words
 * are untrusted: they are drawn as text, never as markup, and a picture is
 * only ever the one the person attached (a data URL), so nothing remote loads.
 */

import { useRef, useState } from "react";
import AnswerText from "./AnswerText";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { ImagePlus, Send, Square, Trash2 } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { Button, ErrorLine, Field, Input, Select, Textarea } from "@/ui";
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
import { duration } from "@/lib/playground";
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
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [system, setSystem] = useState("");
  const [maxTokens, setMaxTokens] = useState("1024");
  const [temperature, setTemperature] = useState("");
  const [thinking, setThinking] = useState("default");
  const [picture, setPicture] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);
  const sending = useRef(false);
  const begin = usePlaygroundCalls();
  const [pictureError, setPictureError] = useState(false);
  const pictureInput = useRef<HTMLInputElement>(null);

  const patchLast = (change: (m: Message) => Message) =>
    setMessages((all) => all.map((m, i) => (i === all.length - 1 ? change(m) : m)));

  const changed = [system.trim() !== "", maxTokens !== "1024", temperature !== "", thinking !== "default"].filter(Boolean).length;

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
    abort.current = controller;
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
          max_tokens: Math.max(1, Math.min(Number(maxTokens) || 1024, 8192)),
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
      if (wasAborted(e)) stopped = true;
      else patchLast((m) => ({ ...m, error: e instanceof Error ? e.message : String(e) }));
    }
    // The page is gone, or the conversation was cleared: nothing to finish.
    if (abort.current !== controller) return;
    patchLast((m) => ({
      ...m,
      stopped,
      thinkingWasOff: thinkingOff,
      cutShort: !stopped && !m.error && !complete,
      figures: m.error ? undefined : answerFigures(started, first, performance.now(), usage),
    }));
    setBusy(false);
    sending.current = false;
    abort.current = null;
  };

  const clear = () => {
    abort.current?.abort();
    abort.current = null;
    sending.current = false;
    setBusy(false);
    setMessages([]);
  };

  return (
    <div className="overflow-hidden rounded-md border border-line bg-surface" data-testid="chat-panel">
      {messages.length === 0 && (
        <p className="px-4 py-10 text-center text-[13px] text-muted">{t("playground.chat.empty")}</p>
      )}
      <ol className={cn("space-y-3", messages.length > 0 && "p-4")} aria-label={t("playground.chat.conversation")} aria-busy={busy} data-testid="chat-log">
        {messages.map((m, i) => (
          <li
            key={i}
            data-role={m.role}
            aria-live={m.role === "assistant" && i === messages.length - 1 && !busy ? "polite" : "off"}
            className={cn("max-w-[46rem] rounded-md border border-line p-3 text-[14px]", m.role === "user" ? "ml-auto bg-bg2" : "bg-surface")}
          >
            {m.picture && <p className="mb-1 text-[12.5px] text-muted">{t("playground.chat.pictureSent")}</p>}
            {m.thinking && (
              <details className="mb-2 text-[13px] text-muted">
                <summary className="cursor-pointer">{t("playground.chat.thought")}</summary>
                <p className="mt-1 whitespace-pre-wrap break-words">{m.thinking}</p>
              </details>
            )}
            {m.role === "assistant" ? <AnswerText text={m.text} /> : <p className="whitespace-pre-wrap break-words">{m.text}</p>}
            {m.error && <ErrorLine>{m.error}</ErrorLine>}
            {m.stopped && <p className="mt-1 text-[12.5px] text-muted">{t("playground.chat.stopped")}</p>}
            {m.thinkingWasOff && m.thinking && <p className="mt-1 text-[12.5px] text-muted">{t("playground.chat.thinksAnyway")}</p>}
            {m.cutShort && <p className="mt-1 text-[12.5px] text-warn">{t("playground.chat.cutShort")}</p>}
            {m.figures && <Figures figures={m.figures} />}
          </li>
        ))}
      </ol>

      <div className="space-y-2 border-t border-line p-4">
        <Textarea
          rows={3}
          value={input}
          aria-label={t("playground.chat.message")}
          placeholder={t("playground.chat.placeholder")}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void send();
            }
          }}
        />
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="primary" icon={Send} onClick={() => void send()} disabled={busy || (!input.trim() && !picture)}>
            {t("playground.chat.send")}
          </Button>
          {busy && (
            <Button icon={Square} onClick={() => abort.current?.abort()}>
              {t("playground.chat.stop")}
            </Button>
          )}
          <Button icon={Trash2} onClick={clear} disabled={messages.length === 0 && !busy}>
            {t("playground.chat.clear")}
          </Button>
          <Button icon={ImagePlus} onClick={() => pictureInput.current?.click()}>
            {picture ? picture.name : t("playground.chat.attach")}
          </Button>
          <input
            ref={pictureInput}
            type="file"
            accept="image/*"
            hidden
            data-testid="chat-picture"
            onChange={(e) => setPicture(e.target.files?.[0] ?? null)}
          />
          <span className="ml-auto text-[12.5px] text-muted max-[600px]:hidden">{t("playground.chat.keys")}</span>
        </div>
        {pictureError && <ErrorLine>{t("playground.fileUnreadable")}</ErrorLine>}
      </div>

      <div className="border-t border-line px-4" data-testid="chat-options">
        <div className="py-3"><Fold
          title={
            <>
              {t("playground.chat.options")}
              {changed > 0 && <span className="ml-2 font-normal text-muted">{t("playground.chat.optionsChanged", { count: changed })}</span>}
            </>
          }
        >
      <div className="grid gap-3 pb-1 min-[600px]:grid-cols-2 min-[1000px]:grid-cols-[2fr_1fr_1fr_1fr]">
          <Field label={t("playground.chat.system")}>
            {(p) => <Input {...p} value={system} onChange={(e) => setSystem(e.target.value)} />}
          </Field>
          <Field label={t("playground.chat.maxTokens")}>
            {(p) => <Input {...p} type="number" min={1} max={8192} value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} />}
          </Field>
          <Field label={t("playground.chat.temperature")}>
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
