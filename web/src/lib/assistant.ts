/** The assistant's client and its conversation.
 *
 * The server keeps the conversation; this is the one on screen. It lives outside
 * the panel, so it survives closing the panel and moving between pages. A turn
 * sends only the operator's words, or yes or no to what was asked.
 */

import { create } from "zustand";
import { ApiError } from "@/lib/api";

export interface AssistantModel {
  run_id: string;
  name: string;
  model: string;
  node: string;
  /** False when the run was started without tool calling; null when unknown. */
  tools: boolean | null;
}

export interface AssistantStatus {
  models: AssistantModel[];
  chosen: string | null;
  default_model: string;
  /** Settings names a model that no run serves now. */
  default_missing: boolean;
}

export interface Named {
  id: string;
  name: string;
}

export interface StepPart {
  kind: "step";
  id: string;
  tool: string;
  title: string;
  args: Record<string, unknown>;
  state: "running" | "done" | "failed";
  text?: string;
}

export interface ApprovalPart {
  kind: "approval";
  id: string;
  tool: string;
  title: string;
  args: Record<string, unknown>;
  destructive: boolean;
  /** "Do not ask again in this conversation" is on offer. */
  allowable: boolean;
  about: { run?: Named; node?: Named; own_run?: boolean };
  state: "open" | "approved" | "declined";
}

export type Part = { kind: "text"; text: string } | { kind: "thinking"; text: string } | StepPart | ApprovalPart;

export type Entry =
  | { role: "user"; text: string }
  | { role: "assistant"; parts: Part[]; model?: string; error?: string; stopped?: boolean; rounds?: boolean };

export interface ConversationSummary {
  id: string;
  title: string;
  /** Epoch seconds. */
  updated_at: number;
}

export interface Memory {
  id: string;
  text: string;
  created_at: number;
}

export type TurnEvent =
  | { type: "conversation"; id: string; title: string }
  | { type: "text" | "thinking"; delta: string }
  | { type: "step"; id: string; tool: string; title: string; args: Record<string, unknown> }
  | { type: "result"; id: string; ok: boolean; text: string }
  | ({ type: "approval" } & Omit<ApprovalPart, "kind" | "state">)
  | { type: "done"; stopped?: string }
  | { type: "error"; message: string };

async function ask<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api/assistant${path}`, { credentials: "include", ...init });
  if (!res.ok) throw new ApiError(res.status, await words(res), null);
  return (await res.json()) as T;
}

export const fetchAssistant = (signal?: AbortSignal) => ask<AssistantStatus>("", { signal });
export const fetchConversations = (signal?: AbortSignal) =>
  ask<{ conversations: ConversationSummary[]; days: number }>("/conversations", { signal });
export const fetchMemory = (signal?: AbortSignal) => ask<{ memories: Memory[]; on: boolean }>("/memory", { signal });
/** One by its id, or all of them. */
export const deleteConversation = (id?: string) =>
  ask<{ removed: number }>(id ? `/conversations/${encodeURIComponent(id)}` : "/conversations", { method: "DELETE" });
export const deleteMemory = (id?: string) =>
  ask<{ removed: number }>(id ? `/memory/${encodeURIComponent(id)}` : "/memory", { method: "DELETE" });

async function words(res: Response): Promise<string> {
  const text = await res.text();
  try {
    const detail = (JSON.parse(text) as { detail?: unknown }).detail;
    return typeof detail === "string" ? detail : text;
  } catch {
    return text;
  }
}

/** The events in a piece of the stream, and what is left of an unfinished one. */
export function readEvents(buffer: string): { events: TurnEvent[]; rest: string } {
  const lines = buffer.split("\n");
  const rest = lines.pop() ?? "";
  const events: TurnEvent[] = [];
  for (const line of lines) {
    if (!line.startsWith("data:")) continue;
    try {
      events.push(JSON.parse(line.slice(5)) as TurnEvent);
    } catch {
      // Not ours: skipped.
    }
  }
  return { events, rest };
}

/** What an event does to the parts of the answer being written. */
export function applyEvent(parts: Part[], event: TurnEvent): Part[] {
  if (event.type === "text" || event.type === "thinking") {
    const last = parts[parts.length - 1];
    if (last && last.kind === event.type) return [...parts.slice(0, -1), { kind: event.type, text: last.text + event.delta }];
    return [...parts, { kind: event.type, text: event.delta }];
  }
  if (event.type === "step") {
    const { id, tool, title, args } = event;
    return [...parts, { kind: "step", id, tool, title, args, state: "running" }];
  }
  if (event.type === "result") {
    return parts.map((p) => (p.kind === "step" && p.id === event.id ? { ...p, state: event.ok ? "done" : "failed", text: event.text } : p));
  }
  if (event.type === "approval") {
    const { type: _type, ...rest } = event;
    return [...parts, { kind: "approval", state: "open", ...rest }];
  }
  return parts;
}

interface AssistantState {
  open: boolean;
  wide: boolean;
  /** The conversation on screen; null until its first turn has begun. */
  id: string | null;
  entries: Entry[];
  busy: boolean;
  /** The run chosen in the panel, over the one the server would choose. */
  runId: string | null;
  setOpen: (open: boolean) => void;
  setWide: (wide: boolean) => void;
  choose: (runId: string) => void;
  send: (text: string, runId: string, page: string) => Promise<void>;
  decide: (approve: boolean, always: boolean, runId: string, page: string) => Promise<void>;
  /** Take the last turn up where it ended: after an error, or many steps. */
  resume: (runId: string, page: string) => Promise<void>;
  load: (id: string) => Promise<void>;
  stop: () => void;
  clear: () => void;
}

interface TurnBody {
  text?: string;
  decision?: { id: string; approve: boolean; always: boolean };
}

let controller: AbortController | null = null;

export const useAssistant = create<AssistantState>((set, get) => {
  const patch = (change: (entry: Extract<Entry, { role: "assistant" }>) => Entry) =>
    set((s) => ({
      entries: s.entries.map((e, i) => (i === s.entries.length - 1 && e.role === "assistant" ? change(e) : e)),
    }));

  const run = async (runId: string, page: string, body: TurnBody) => {
    const mine = new AbortController();
    controller = mine;
    set({ busy: true });
    let ended = false;
    try {
      const res = await fetch("/api/assistant/turn", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ run_id: runId, conversation_id: get().id, page, ...body }),
        signal: mine.signal,
      });
      if (!res.ok || !res.body) throw new ApiError(res.status, await words(res), null);
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let rest = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        const got = readEvents(rest + decoder.decode(value, { stream: true }));
        rest = got.rest;
        if (controller !== mine) return;
        for (const event of got.events) {
          if (event.type === "conversation") {
            set({ id: event.id });
          } else if (event.type === "done") {
            ended = true;
            if (event.stopped) patch((e) => ({ ...e, rounds: true }));
          } else if (event.type === "error") {
            ended = true;
            patch((e) => ({ ...e, error: event.message }));
          } else {
            patch((e) => ({ ...e, parts: applyEvent(e.parts, event) }));
          }
        }
      }
      if (!ended) patch((e) => ({ ...e, stopped: true }));
    } catch (e) {
      if (controller !== mine) return;
      const aborted = (e as { name?: string }).name === "AbortError";
      patch((entry) => (aborted ? { ...entry, stopped: true } : { ...entry, error: e instanceof Error ? e.message : String(e) }));
    }
    if (controller !== mine) return;
    controller = null;
    // A step that was cut off is not running any more.
    patch((e) => ({ ...e, parts: e.parts.map((p) => (p.kind === "step" && p.state === "running" ? { ...p, state: "failed" } : p)) }));
    set({ busy: false });
  };

  const drop = () => {
    controller?.abort();
    controller = null;
  };

  return {
    open: false,
    wide: false,
    id: null,
    entries: [],
    busy: false,
    runId: null,
    setOpen: (open) => set({ open }),
    setWide: (wide) => set({ wide }),
    choose: (runId) => set({ runId }),
    send: async (text, runId, page) => {
      if (get().busy || !text.trim()) return;
      // A question asked over an open approval is an answer to it: no.
      set((s) => ({
        entries: [...s.entries.map((e) => settle(e, "declined")), { role: "user", text }, { role: "assistant", parts: [] }],
      }));
      await run(runId, page, { text });
    },
    decide: async (approve, always, runId, page) => {
      const open = openApproval(get().entries);
      if (get().busy || !open) return;
      set((s) => ({ entries: s.entries.map((e) => settle(e, approve ? "approved" : "declined")) }));
      await run(runId, page, { decision: { id: open.id, approve, always } });
    },
    resume: async (runId, page) => {
      const { busy, id, entries } = get();
      if (busy) return;
      const said = entries[entries.length - 2];
      patch(({ parts }) => ({ role: "assistant", parts }));
      // Refused before the server had it: there is no conversation to take up.
      await run(runId, page, id === null && said?.role === "user" ? { text: said.text } : {});
    },
    load: async (id) => {
      drop();
      const got = await ask<{ entries: Entry[] }>(`/conversations/${encodeURIComponent(id)}`);
      set({ id, entries: got.entries, busy: false });
    },
    stop: () => controller?.abort(),
    clear: () => {
      drop();
      set({ id: null, entries: [], busy: false });
    },
  };
});

const settle = (entry: Entry, state: "approved" | "declined"): Entry =>
  entry.role === "assistant"
    ? { ...entry, parts: entry.parts.map((p) => (p.kind === "approval" && p.state === "open" ? { ...p, state } : p)) }
    : entry;

/** The approval waiting for the operator, if the last answer ended on one. */
export function openApproval(entries: Entry[]): ApprovalPart | null {
  const last = entries[entries.length - 1];
  if (!last || last.role !== "assistant") return null;
  return last.parts.find((p): p is ApprovalPart => p.kind === "approval" && p.state === "open") ?? null;
}
