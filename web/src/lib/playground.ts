/** The Playground's client: what the server answers, and the one place a
 *  request to it is made.
 *
 * Every call names a run; the server decides the host, the port and the path.
 * Nothing here is stored (no localStorage, no cache): a conversation lives in
 * the page that holds it.
 */

import { ApiError } from "@/lib/api";
import { formatNumber } from "@/lib/benchmarks";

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
}

export type Verdict = "works" | "looks_wrong" | "failed";

export interface CheckResult {
  kind: string;
  verdict: Verdict;
  /** Which way an answer looked wrong (`empty_text`, `zero_vector`, …). */
  reason: string | null;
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

/** Parse the server-sent events of a chat stream into steps. Tolerates a
 *  chunk that ends mid-line, a comment line and a line that is not JSON. */
export function createSseParser(): (chunk: string) => ChatDelta[] {
  let buffer = "";
  return (chunk) => {
    buffer += chunk;
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    const out: ChatDelta[] = [];
    for (const raw of lines) {
      const line = raw.trim();
      if (!line.startsWith("data:")) continue;
      const data = line.slice(5).trim();
      if (!data || data === "[DONE]") continue;
      let parsed: unknown;
      try {
        parsed = JSON.parse(data);
      } catch {
        continue;
      }
      const event = parsed as {
        choices?: { delta?: { content?: string; reasoning_content?: string; reasoning?: string } }[];
        usage?: ChatUsage;
      };
      const delta = event.choices?.[0]?.delta;
      const step: ChatDelta = {};
      const thinking = delta?.reasoning_content || delta?.reasoning;
      if (thinking) step.thinking = thinking;
      if (delta?.content) step.content = delta.content;
      if (event.usage) step.usage = event.usage;
      if (step.thinking || step.content || step.usage) out.push(step);
    }
    return out;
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

export const embedTexts = (id: string, texts: string[]) => post<EmbeddingAnswer>(`${base(id)}/embeddings`, { texts });

export const askDecision = (id: string, state: string, questions: DecisionQuestion[]) =>
  post<DecisionAnswer>(`${base(id)}/decision`, { state, questions });

export const makeImage = (id: string, body: { prompt: string; size?: string; steps?: number; seed?: number }) =>
  post<ImageAnswer>(`${base(id)}/image`, body);

export const fetchVoices = async (id: string): Promise<string[]> => {
  const res = await fetch(`${base(id)}/voices`, { credentials: "include" });
  if (!res.ok) throw await failure(res);
  return ((await res.json()) as { voices: string[] }).voices;
};

export const speak = (id: string, text: string, voice?: string) =>
  post<SpeechAnswer>(`${base(id)}/speech`, { text, voice: voice || null });

export async function transcribe(id: string, file: Blob, name: string, language?: string): Promise<TranscriptionAnswer> {
  const form = new FormData();
  form.append("file", file, name);
  if (language) form.append("language", language);
  const res = await fetch(`${base(id)}/transcription`, { method: "POST", credentials: "include", body: form });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as TranscriptionAnswer;
}

/** Stream a chat answer. `onDelta` is called as it arrives; aborting `signal`
 *  closes the connection, and the server closes the engine's, which stops it. */
export async function streamChat(
  id: string,
  turns: ChatTurn[],
  settings: ChatSettings,
  onDelta: (delta: ChatDelta) => void,
  signal: AbortSignal,
): Promise<void> {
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
  const parse = createSseParser();
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    for (const step of parse(decoder.decode(value, { stream: true }))) onDelta(step);
  }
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
