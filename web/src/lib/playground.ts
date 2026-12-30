/** The Playground's client: what the server answers, and the one place a
 *  request to it is made.
 *
 * Every call names a run; the server decides the host, the port and the path.
 * Nothing is stored by the server. What a panel holds is kept by
 * `playgroundStore`, in the page and in this browser's IndexedDB.
 */

import { ApiError } from "@/lib/api";
import { formatNumber } from "@/lib/benchmarks";

/** What a chat answer may run to unless the Options say otherwise: room for a
 *  page of prose or a file of code. A recipe names no figure of its own. */
export const DEFAULT_MAX_TOKENS = 4096;
/** The most the server passes on (`tools/playground.py` MAX_TOKENS). */
export const MAX_TOKENS = 8192;

export interface PlaygroundRun {
  id: string;
  name: string;
  model: string;
  node: string;
  kind: string;
  /** False for a kind the Playground does not talk to yet. */
  supported: boolean;
  /** A long job (video, music): it comes in a later release. */
  later: boolean;
  /** The run's LoRAs: what a picture can be drawn with, and the words that call each. */
  loras?: PlaygroundLora[];
}

export interface PlaygroundLora {
  name: string;
  trigger: string;
  scale: number;
}

export type Verdict = "works" | "looks_wrong" | "failed";

export interface CheckResult {
  kind: string;
  verdict: Verdict;
  /** Which way an answer looked wrong (`empty_text`, `zero_vector`, …). */
  reason: string | null;
  /** A thing worth saying about a good answer: `only_thought`, `cut_short`, `cloned_sample`. */
  note: string | null;
  /** What came back, to say beside the time: dimensions, width and height, seconds of sound, … */
  came_back: { characters?: number; dimensions?: number; width?: number; height?: number; audio_seconds?: number; answers?: number; words?: number };
  /** The engine's own words when it failed. */
  error: string | null;
  first_token_seconds: number | null;
  total_seconds: number | null;
  tokens: number | null;
  tokens_per_second: number | null;
}

export interface ChatPart {
  type: "text" | "image_url";
  text?: string;
  image_url?: { url: string };
}

export interface ChatTurn {
  role: "system" | "user" | "assistant";
  content: string | ChatPart[];
}

export interface ChatSettings {
  max_tokens: number;
  temperature: number | null;
  thinking: boolean | null;
}

export interface ChatUsage {
  prompt_tokens?: number;
  completion_tokens?: number;
}

/** One step of a streamed answer. */
export interface ChatDelta {
  thinking?: string;
  content?: string;
  usage?: ChatUsage;
  /** An error event inside the stream: the engine's words. */
  error?: string;
  /** The stream said it was finished (a finish reason, or the end marker). */
  finished?: boolean;
}

export interface EmbeddingAnswer {
  dimensions: number;
  tokens: number | null;
  norms: (number | null)[];
  preview: number[][];
  similarity: number | null;
  seconds: number;
}

export interface DecisionQuestion {
  type: "choice" | "yes_no" | "score";
  text: string;
  options: string[];
}

export interface DecisionAnswer {
  seconds: number;
  answers: { question: string; type: string; bars: { label: string; probability: number | null }[] }[];
}

export interface ImageAnswer {
  seconds: number;
  seed: number | null;
  /** The LoRA it was drawn with, by name. */
  lora?: string | null;
  bytes: number;
  decodable: boolean;
  mime: string | null;
  width: number | null;
  height: number | null;
  image_base64: string;
}

export interface SpeechAnswer {
  seconds: number;
  bytes: number;
  decodable: boolean;
  audio_seconds: number | null;
  sample_rate: number | null;
  silent: boolean;
  audio_base64: string;
}

export interface TranscriptionAnswer {
  text: string;
  seconds: number;
}

export interface SseParser {
  push(chunk: string): ChatDelta[];
  /** The last frame, when the stream ended without a newline after it. */
  flush(): ChatDelta[];
}

/** Parse the server-sent events of a chat stream into steps. Tolerates a
 *  chunk that ends mid-line, a comment line and a line that is not JSON. */
export function createSseParser(): SseParser {
  let buffer = "";
  const line = (raw: string): ChatDelta | null => {
    const text = raw.trim();
    if (!text.startsWith("data:")) return null;
    const data = text.slice(5).trim();
    if (!data) return null;
    if (data === "[DONE]") return { finished: true };
    let parsed: unknown;
    try {
      parsed = JSON.parse(data);
    } catch {
      return null;
    }
    const event = parsed as {
      choices?: { delta?: { content?: string; reasoning_content?: string; reasoning?: string }; finish_reason?: string | null }[];
      usage?: ChatUsage;
      error?: { message?: string } | string;
    };
    const step: ChatDelta = {};
    if (event.error) step.error = typeof event.error === "string" ? event.error : (event.error.message ?? "error");
    const delta = event.choices?.[0]?.delta;
    const thinking = delta?.reasoning_content || delta?.reasoning;
    if (thinking) step.thinking = thinking;
    if (delta?.content) step.content = delta.content;
    if (event.usage) step.usage = event.usage;
    if (event.choices?.[0]?.finish_reason) step.finished = true;
    return Object.keys(step).length ? step : null;
  };
  return {
    push(chunk) {
      buffer += chunk;
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      return lines.map(line).filter((d): d is ChatDelta => d !== null);
    },
    flush() {
      const rest = buffer;
      buffer = "";
      const step = rest ? line(rest) : null;
      return step ? [step] : [];
    },
  };
}

async function failure(res: Response): Promise<ApiError> {
  const text = await res.text();
  let payload: unknown = text;
  let message = text;
  try {
    payload = JSON.parse(text);
    const detail = (payload as { detail?: unknown }).detail;
    if (typeof detail === "string") message = detail;
    else if (Array.isArray(detail)) message = detail.map((d) => (d as { msg?: string }).msg ?? "").join("; ");
  } catch {
    // Not JSON: the text is the whole story.
  }
  return new ApiError(res.status, message, payload);
}

const base = (id: string) => `/api/playground/${encodeURIComponent(id)}`;

async function post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify(body),
    signal,
  });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  if (!res.ok) throw await failure(res);
  return (await res.json()) as T;
}

export const fetchPlaygroundRuns = async (signal?: AbortSignal): Promise<PlaygroundRun[]> => {
  const res = await fetch("/api/playground/runs", { credentials: "include", signal });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  if (!res.ok) throw await failure(res);
  return (await res.json()) as PlaygroundRun[];
};

export const checkModel = (id: string, signal?: AbortSignal) => post<CheckResult>(`${base(id)}/check`, {}, signal);

export const embedTexts = (id: string, texts: string[], signal?: AbortSignal) => post<EmbeddingAnswer>(`${base(id)}/embeddings`, { texts }, signal);

export const askDecision = (id: string, state: string, questions: DecisionQuestion[], signal?: AbortSignal) =>
  post<DecisionAnswer>(`${base(id)}/decision`, { state, questions }, signal);

export const makeImage = (id: string, body: { prompt: string; size?: string; steps?: number; seed?: number; lora?: string }, signal?: AbortSignal) =>
  post<ImageAnswer>(`${base(id)}/image`, body, signal);

export const fetchVoices = async (id: string, signal?: AbortSignal): Promise<string[]> => {
  const res = await fetch(`${base(id)}/voices`, { credentials: "include", signal });
  if (!res.ok) throw await failure(res);
  return ((await res.json()) as { voices: string[] }).voices;
};

/** What a model that only copies a voice needs: a recording and what is said in
 *  it, or the recording the server ships. */
export interface VoiceToCopy {
  ref_audio?: string;
  ref_text?: string;
  sample?: boolean;
}

export const speak = (id: string, text: string, voice?: string, copy?: VoiceToCopy, signal?: AbortSignal) =>
  post<SpeechAnswer>(`${base(id)}/speech`, { text, voice: voice || null, ...copy }, signal);

/** Whether a refusal is a speech model asking for a voice to copy. */
export const asksForAVoiceToCopy = (message: string): boolean => /task_type|ref_audio/.test(message);

export async function transcribe(id: string, file: Blob, name: string, language?: string, signal?: AbortSignal): Promise<TranscriptionAnswer> {
  const form = new FormData();
  form.append("file", file, name);
  if (language) form.append("language", language);
  const res = await fetch(`${base(id)}/transcription`, { method: "POST", credentials: "include", body: form, signal });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as TranscriptionAnswer;
}

/** Stream a chat answer. `onDelta` is called as it arrives; aborting `signal`
 *  closes the connection, and the server closes the engine's, which stops it.
 *  Resolves with whether the stream said it was finished: one that just ends is
 *  cut short. An error event inside the stream throws with the engine's words. */
export async function streamChat(
  id: string,
  turns: ChatTurn[],
  settings: ChatSettings,
  onDelta: (delta: ChatDelta) => void,
  signal: AbortSignal,
): Promise<{ complete: boolean }> {
  const res = await fetch(`${base(id)}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ messages: turns, ...settings, temperature: settings.temperature ?? undefined, thinking: settings.thinking ?? undefined }),
    signal,
  });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  if (!res.ok || !res.body) throw await failure(res);
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  const parser = createSseParser();
  let complete = false;
  const hand = (steps: ChatDelta[]) => {
    for (const step of steps) {
      if (step.error) throw new Error(step.error);
      if (step.finished) complete = true;
      onDelta(step);
    }
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    hand(parser.push(decoder.decode(value, { stream: true })));
  }
  hand(parser.push(decoder.decode()));
  hand(parser.flush());
  return { complete };
}

/** The figures under an answer, from what the page itself saw. A figure it did
 *  not see is `null`, never 0. */
export interface AnswerFigures {
  firstTokenSeconds: number | null;
  totalSeconds: number;
  tokensIn: number | null;
  tokensOut: number | null;
  tokensPerSecond: number | null;
}

export function answerFigures(
  startedMs: number,
  firstMs: number | null,
  endedMs: number,
  usage: ChatUsage | null,
): AnswerFigures {
  const out = usage?.completion_tokens ?? null;
  const generating = firstMs === null ? 0 : (endedMs - firstMs) / 1000;
  return {
    firstTokenSeconds: firstMs === null ? null : (firstMs - startedMs) / 1000,
    totalSeconds: (endedMs - startedMs) / 1000,
    tokensIn: usage?.prompt_tokens ?? null,
    tokensOut: out,
    tokensPerSecond: out !== null && generating > 0 ? out / generating : null,
  };
}

/** A file read as a data URL, for a picture attached to a message. */
export function readDataUrl(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error ?? new Error("read failed"));
    reader.readAsDataURL(file);
  });
}

/** A base64 payload as a Blob, for Save and for a player. */
export function blobOf(base64: string, mime: string): Blob {
  const bytes = Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
  return new Blob([bytes], { type: mime });
}

/** Hand a blob to the browser as a download. */
export function saveBlob(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** Why the microphone is off, or null when it can be used. Browsers allow it
 *  only on a secure page: https, or localhost. */
export function microphoneBlocker(): "insecure" | "unsupported" | null {
  if (!window.isSecureContext) return "insecure";
  if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") return "unsupported";
  return null;
}

/** The kinds with a panel, for a page that offers Try it without loading the
 *  panels. `components/playground/kinds.ts` holds the same list; a test keeps
 *  them one. */
export const PLAYABLE_KINDS = ["chat", "embedding", "decision", "image", "speech", "transcription"] as const;

/** Whether a run that serves `serves` (chat when absent) can be tried. */
export function playable(serves: string | undefined): boolean {
  return (PLAYABLE_KINDS as readonly string[]).includes(serves || "chat");
}

/** A time in the unit that keeps it from reading as nothing: milliseconds under
 *  a second, else seconds. A measured 4 ms is "4 ms", never "0 s". */
export function duration(seconds: number): string {
  if (seconds < 1) return `${Math.max(1, Math.round(seconds * 1000))} ms`;
  return `${formatNumber(seconds, "seconds")} s`;
}
