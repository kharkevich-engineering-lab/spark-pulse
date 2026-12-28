/** The assistant's panel over a server that streams what the test says. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import AssistantPanel, { newVoice, suggestionsFor } from "@/components/assistant/AssistantPanel";
import { applyEvent, readEvents, useAssistant, type AssistantModel, type Entry, type TurnEvent } from "@/lib/assistant";

const model = (over: Partial<AssistantModel> = {}): AssistantModel => ({ run_id: "r1", name: "big", model: "org/big", node: "n", tools: true, ...over });
const SMALL = model({ run_id: "r2", name: "small", model: "org/small" });
const DEAF = model({ run_id: "r3", name: "deaf", model: "org/deaf", tools: false });

let models: AssistantModel[];
let chosen: string | null;
/** What each turn streams, in order; an Error is a refusal before the stream. */
let turns: (TurnEvent[] | Error | "hang")[];
let sent: Record<string, unknown>[];
let kept: { conversations: { id: string; title: string; updated_at: number }[]; memories: { id: string; text: string; created_at: number }[]; on: boolean };
let calls: string[];
let refuse: string | null;

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

function server(url: string, init?: RequestInit): Promise<Response> {
  const method = init?.method ?? "GET";
  const path = url.replace("/api/assistant", "");
  if (method !== "GET" || path.startsWith("/conversations/")) calls.push(`${method} ${path}`);
  if (refuse && calls[calls.length - 1] === refuse) return Promise.resolve(json({ detail: "not now" }, 409));
  if (path === "") return Promise.resolve(json({ models, chosen, default_model: "", default_missing: false }));
  if (path === "/conversations" && method === "GET") return Promise.resolve(json({ conversations: kept.conversations, days: 90 }));
  if (path === "/memory" && method === "GET") return Promise.resolve(json({ memories: kept.memories, on: kept.on }));
  if (method === "DELETE") {
    const id = path.split("/")[2];
    if (path.startsWith("/memory")) kept.memories = id ? kept.memories.filter((m) => m.id !== id) : [];
    else kept.conversations = id ? kept.conversations.filter((c) => c.id !== id) : [];
    return Promise.resolve(json({ removed: 1 }));
  }
  if (path.startsWith("/conversations/")) {
    return Promise.resolve(json({ id: "old", entries: [{ role: "user", text: "earlier" }, { role: "assistant", model: "big", parts: [{ kind: "text", text: "said before" }] }] }));
  }
  sent.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
  const next = turns.shift() ?? [];
  if (next instanceof Error) return Promise.resolve(json({ detail: next.message }, 409));
  const signal = init?.signal;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      const say = (e: TurnEvent) => c.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(e)}\n\n`));
      if (next === "hang") {
        say({ type: "text", delta: "half" });
        signal?.addEventListener("abort", () => c.error(Object.assign(new Error("aborted"), { name: "AbortError" })));
        return;
      }
      next.forEach(say);
      c.close();
    },
  });
  return Promise.resolve(new Response(stream));
}

const START: TurnEvent = { type: "conversation", id: "c1", title: "t" };
const DONE: TurnEvent = { type: "done" };
const approval = (over: object = {}): TurnEvent => ({
  type: "approval", id: "k1", tool: "stop_deployment", title: "Stop a run", args: { id: "r9" }, destructive: true, allowable: false,
  about: { run: { id: "r9", name: "my-run" } }, ...over,
});

const show = (path = "/") => render(<MemoryRouter initialEntries={[path]}><AssistantPanel /></MemoryRouter>);
const box = () => screen.getByRole("textbox", { name: "Message to the assistant" });
async function ask(text: string) {
  await waitFor(() => expect(box()).toBeEnabled());
  await userEvent.type(box(), `${text}{Enter}`);
  await waitFor(() => expect(useAssistant.getState().busy).toBe(false));
}

beforeEach(() => {
  models = [model()];
  chosen = "r1";
  turns = [];
  sent = [];
  calls = [];
  refuse = null;
  kept = { conversations: [], memories: [], on: true };
  vi.stubGlobal("fetch", vi.fn(server));
  useAssistant.setState({ open: true, wide: false, id: null, entries: [], busy: false, runId: null });
});

describe("who answers", () => {
  it("asks to run a chat model when none is running, and cannot be written to", async () => {
    models = [];
    chosen = null;
    show();
    expect(await screen.findByText("No model is running. To continue, run a chat model.")).toBeInTheDocument();
    expect(box()).toBeDisabled();
    expect(screen.getByRole("button", { name: "Open Recipes" })).toBeEnabled();
  });

  it("says so when none of them can use tools", async () => {
    models = [DEAF];
    chosen = null;
    show();
    expect(await screen.findByText(/run a chat model that can use tools/)).toBeInTheDocument();
  });

  it("keeps a conversation on screen when its model has gone", async () => {
    models = [];
    chosen = null;
    useAssistant.setState({ id: "c1", entries: [{ role: "user", text: "hello" }, { role: "assistant", parts: [{ kind: "text", text: "hi" }] }] });
    show();
    expect(await screen.findByTestId("assistant-nobody")).toHaveTextContent("To continue, run a chat model.");
    expect(screen.getByText("hi")).toBeInTheDocument();
  });

  it("asks which when several can, and switches in the middle", async () => {
    models = [model(), SMALL, DEAF];
    chosen = null;
    turns = [[START, { type: "text", delta: "one" }, DONE], [START, { type: "text", delta: "two" }, DONE]];
    show();
    await userEvent.click(await screen.findByRole("button", { name: /org\/big/ }));
    await ask("first");
    const picker = screen.getByRole("combobox", { name: "Model that answers" });
    expect(within(picker).getByRole("option", { name: "deaf (cannot use tools)" })).toBeDisabled();
    await userEvent.selectOptions(picker, "r2");
    await ask("second");
    expect(sent.map((s) => [s.run_id, s.conversation_id, s.text])).toEqual([["r1", null, "first"], ["r2", "c1", "second"]]);
  });

  it("says where another model took over", () => {
    const said = (m?: string): Entry => ({ role: "assistant", parts: [], model: m });
    const talk: Entry[] = [said("big"), { role: "user", text: "x" }, said("big"), said("small"), said()];
    expect(talk.map((_, i) => newVoice(talk, i))).toEqual([null, null, null, "small", null]);
  });
});

describe("a conversation", () => {
  it("offers questions that fit the page and shows the steps of an answer", async () => {
    turns = [[
      START,
      { type: "step", id: "a", tool: "find_tools", title: "", args: { query: "disk" } },
      { type: "result", id: "a", ok: true, text: "Get memory" },
      { type: "step", id: "b", tool: "get_memory", title: "Node memory and GPU", args: { node: "n1" } },
      { type: "result", id: "b", ok: false, text: '{"error":"gone"}' },
      { type: "step", id: "c", tool: "remember", title: "", args: { text: "likes tea" } },
      { type: "result", id: "c", ok: true, text: "{}" },
      { type: "step", id: "d", tool: "forget", title: "", args: { id: "x" } },
      { type: "result", id: "d", ok: true, text: "forgotten" },
      { type: "text", delta: "**All** " }, { type: "text", delta: "good" },
      DONE,
    ]];
    show("/jobs/abc");
    await userEvent.click(await screen.findByRole("button", { name: "Why did this run fail?" }));
    expect(await screen.findByText("Looked for a tool: disk")).toBeInTheDocument();
    expect(screen.getByText("Remembered: likes tea")).toBeInTheDocument();
    expect(screen.getByText("Forgot something it was told")).toBeInTheDocument();
    expect(screen.getByText("All").tagName).toBe("STRONG");
    expect(screen.getByLabelText("Failed")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Node memory and GPU/ }));
    expect(screen.getByText(/"error": "gone"/)).toBeInTheDocument();
    expect(sent[0]).toMatchObject({ page: "/jobs/abc" });
    expect(suggestionsFor("/cluster/x")).toContain("nodeTidy");
    expect(suggestionsFor("/recipes")).toContain("deploy");
  });

  it("asks before a risky change, and sends yes or no", async () => {
    turns = [
      [START, approval({ about: { run: { id: "r9", name: "my-run" }, own_run: true } }), DONE],
      [START, { type: "step", id: "k1", tool: "stop_deployment", title: "Stop a run", args: {} }, { type: "result", id: "k1", ok: true, text: "ok" }, approval({ id: "k2", about: { node: { id: "n1", name: "node-1" } }, args: { node_id: "n1", list: ["a", "b"], deep: { x: 1 }, none: null } }), DONE],
      [START, { type: "text", delta: "left alone" }, DONE],
    ];
    show();
    await ask("stop it");
    const card = screen.getByTestId("assistant-approval");
    expect(within(card).getByRole("link", { name: "my-run" })).toHaveAttribute("href", "/jobs/r9");
    expect(card).toHaveTextContent("Stopping it ends this conversation.");
    expect(within(card).queryByRole("checkbox")).toBeNull();
    await userEvent.click(within(card).getByRole("button", { name: "Approve" }));

    const second = await screen.findByText("node-1");
    expect(second.closest("div")).toHaveTextContent("a, b");
    // The step says it was done: no second line for the yes.
    expect(screen.queryByText(/^Approved\./)).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Don't" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "Don't" }));
    expect(await screen.findByText("left alone")).toBeInTheDocument();
    expect(screen.getByText("Not done. Stop a run: node-1")).toBeInTheDocument();
    expect(sent.slice(1).map((s) => s.decision)).toEqual([
      { id: "k1", approve: true, always: false },
      { id: "k2", approve: false, always: false },
    ]);
  });

  it("can be told not to ask again, where that is on offer", async () => {
    turns = [[START, approval({ destructive: false, allowable: true, about: {} }), DONE], [START, DONE]];
    show();
    await ask("start it");
    await userEvent.click(screen.getByRole("checkbox", { name: "Don't ask again for this in this conversation" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(sent[1]?.decision).toEqual({ id: "k1", approve: true, always: true }));
    expect(await screen.findByText("Approved. Stop a run")).toBeInTheDocument();
  });

  it("takes something else said over an open question as a no", async () => {
    turns = [[START, approval(), DONE], [START, DONE]];
    show();
    await ask("stop it");
    await ask("what else?");
    expect(screen.queryByTestId("assistant-approval")).toBeNull();
    expect(sent[1]).toMatchObject({ text: "what else?" });
  });

  it("offers another try after an error and after many steps", async () => {
    turns = [[START, { type: "error", message: "engine gone" }], [START, { type: "done", stopped: "rounds" }], [START, { type: "text", delta: "there" }, DONE]];
    show();
    await ask("hello");
    expect(screen.getByText("engine gone")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await userEvent.click(await screen.findByRole("button", { name: "Go on" }));
    expect(await screen.findByText("there")).toBeInTheDocument();
    expect(sent[1]).toEqual({ run_id: "r1", conversation_id: "c1", page: "/" });
  });

  it("sends the words again when the server never took them", async () => {
    turns = [new Error("too many"), [START, DONE]];
    show();
    await ask("hello");
    expect(screen.getByText("too many")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(sent[1]).toMatchObject({ text: "hello", conversation_id: null }));
  });

  it("stops, keeping what was said", async () => {
    turns = ["hang"];
    show();
    await waitFor(() => expect(box()).toBeEnabled());
    await userEvent.type(box(), "go{Enter}");
    expect(await screen.findByText("half")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(await screen.findByText("Stopped.")).toBeInTheDocument();
    expect(screen.getByText("half")).toBeInTheDocument();
  });

  it("starts afresh, widens, and closes on Escape", async () => {
    turns = [[START, DONE]];
    show();
    await ask("hello");
    await userEvent.click(screen.getByRole("button", { name: "New conversation" }));
    expect(useAssistant.getState()).toMatchObject({ id: null, entries: [] });
    await userEvent.click(screen.getByRole("button", { name: "Wider" }));
    expect(screen.getByRole("button", { name: "Narrower" })).toBeInTheDocument();
    fireEvent.keyDown(box(), { key: "Escape" });
    expect(useAssistant.getState().open).toBe(false);
  });

  it("looks again for who can answer while it is open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      models = [];
      chosen = null;
      show();
      await screen.findByText(/run a chat model/);
      models = [model()];
      chosen = "r1";
      await act(() => vi.advanceTimersByTimeAsync(15_100));
      await waitFor(() => expect(box()).toBeEnabled());
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("history and memory", () => {
  const open = async () => userEvent.click(await screen.findByRole("button", { name: "History and memory" }));

  it("opens an earlier conversation and goes on in it", async () => {
    kept.conversations = [{ id: "old", title: "earlier", updated_at: 1_800_000_000 }];
    turns = [[{ ...START, id: "old" } as TurnEvent, DONE]];
    show();
    await open();
    expect(await screen.findByText("Kept for 90 days.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /^earlier/ }));
    expect(await screen.findByText("said before")).toBeInTheDocument();
    await ask("and now?");
    expect(sent[0]).toMatchObject({ conversation_id: "old", text: "and now?" });
  });

  it("says why one could not be opened", async () => {
    kept.conversations = [{ id: "old", title: "earlier", updated_at: 1 }];
    refuse = "GET /conversations/old";
    show();
    await open();
    await userEvent.click(await screen.findByRole("button", { name: /^earlier/ }));
    expect(await screen.findByText("not now")).toBeInTheDocument();
  });

  it("deletes one, then all, and clears the one on screen", async () => {
    kept.conversations = [{ id: "a", title: "first", updated_at: 1 }, { id: "b", title: "second", updated_at: 2 }];
    useAssistant.setState({ id: "a", entries: [{ role: "user", text: "first" }] });
    show();
    await open();
    await userEvent.click(await screen.findByRole("button", { name: "Delete: second" }));
    await waitFor(() => expect(screen.queryByText("second")).toBeNull());
    expect(useAssistant.getState().id).toBe("a");
    await userEvent.click(screen.getByRole("button", { name: "Delete all" }));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
    expect(await screen.findByText("No conversations yet.")).toBeInTheDocument();
    expect(useAssistant.getState().id).toBeNull();
    expect(calls).toEqual(["DELETE /conversations/b", "DELETE /conversations"]);
  });

  it("shows what it keeps in mind, forgets it, and says when memory is off", async () => {
    kept.memories = [{ id: "m1", text: "likes tea", created_at: 1 }, { id: "m2", text: "small models", created_at: 2 }];
    kept.on = false;
    show();
    await open();
    await userEvent.click(screen.getByRole("tab", { name: "Memory" }));
    expect(await screen.findByText("likes tea")).toBeInTheDocument();
    expect(screen.getByText(/Memory is off in Settings/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Forget: likes tea" }));
    await waitFor(() => expect(screen.queryByText("likes tea")).toBeNull());
    refuse = "DELETE /memory";
    await userEvent.click(screen.getByRole("button", { name: "Forget all" }));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
    expect(await screen.findByText("not now")).toBeInTheDocument();
    expect(screen.getByText("small models")).toBeInTheDocument();
  });
});

describe("the stream", () => {
  it("keeps an unfinished event and skips what is not one", () => {
    const got = readEvents('data: {"type":"text","delta":"a"}\nevent: x\ndata: {bad\ndata: {"ty');
    expect(got.events).toEqual([{ type: "text", delta: "a" }]);
    expect(got.rest).toBe('data: {"ty');
    expect(applyEvent([], { type: "done" })).toEqual([]);
  });
});
