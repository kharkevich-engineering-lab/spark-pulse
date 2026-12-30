/** The Playground page and its panels, against a mocked client.
 *
 * What is checked is what the page promises: only ready runs, a verdict in
 * plain words, a panel for each kind, state kept by run and calls that outlive
 * the page, and a model's words drawn as text.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import PlaygroundPage from "@/pages/PlaygroundPage";
import { forgetForTests, readKept, runningCalls } from "@/lib/playgroundStore";
import type { CheckResult, PlaygroundRun } from "@/lib/playground";

vi.mock("@/lib/playground", async () => {
  const actual = await vi.importActual<typeof import("@/lib/playground")>("@/lib/playground");
  return {
    ...actual,
    fetchPlaygroundRuns: vi.fn(),
    checkModel: vi.fn(),
    streamChat: vi.fn(),
    embedTexts: vi.fn(),
    askDecision: vi.fn(),
    makeImage: vi.fn(),
    fetchVoices: vi.fn(),
    speak: vi.fn(),
    transcribe: vi.fn(),
    saveBlob: vi.fn(),
  };
});

vi.mock("@/lib/api", async () => ({
  ...(await vi.importActual<typeof import("@/lib/api")>("@/lib/api")),
  fetchNodes: vi.fn(),
}));

import * as api from "@/lib/playground";
import { fetchNodes } from "@/lib/api";
import type { ClusterNode } from "@/lib/types";

/** The chat's options are behind a fold; this opens it. */
async function openOptions() {
  const fold = await screen.findByTestId("chat-options");
  const button = within(fold).getByRole("button", { name: /^Options/ });
  if (button.getAttribute("aria-expanded") !== "true") await userEvent.click(button);
}

const run = (over: Partial<PlaygroundRun> = {}): PlaygroundRun => ({
  id: "r1",
  name: "Gemma",
  model: "org/gemma",
  node: "spark-01",
  kind: "chat",
  supported: true,
  later: false,
  ...over,
});

const verdict = (over: Partial<CheckResult> = {}): CheckResult => ({
  kind: "chat",
  verdict: "works",
  reason: null,
  note: null,
  came_back: {},
  error: null,
  first_token_seconds: 0.25,
  total_seconds: 1.5,
  tokens: 12,
  tokens_per_second: 40,
  ...over,
});

function show(runs: PlaygroundRun[], at = "/playground", registry: Partial<ClusterNode>[] = []) {
  vi.mocked(api.fetchPlaygroundRuns).mockResolvedValue(runs);
  vi.mocked(fetchNodes).mockResolvedValue(registry as ClusterNode[]);
  return render(
    <MemoryRouter initialEntries={[at]}>
      <Routes>
        <Route path="/playground" element={<PlaygroundPage />} />
        <Route path="/recipes" element={<p>recipes</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  forgetForTests();
  vi.resetAllMocks();
  vi.mocked(fetchNodes).mockResolvedValue([]);
});

describe("which run", () => {
  it("is named by model, node and kind, and opens on the run in the URL", async () => {
    show([run(), run({ id: "r2", model: "org/flux", kind: "image", node: "spark-02" })], "/playground?run=r2");
    expect(await screen.findByTestId("image-panel")).toBeInTheDocument();
    const picker = screen.getByTestId("playground-run") as HTMLSelectElement;
    expect(picker.value).toBe("r2");
    expect(screen.getByRole("option", { name: "Gemma on spark-01 (Chat)" })).toBeInTheDocument();
  });

  it("names a run's machine by the registry's name for its address, and the control plane's own when it has none", async () => {
    const registry = [
      { id: "a", name: "ark-desktop", address: "10.0.0.5", is_control_plane: true },
      { id: "b", name: "spark-02", address: "10.0.0.6", is_control_plane: false },
    ];
    show(
      [
        run({ node: "10.0.0.6" }),
        run({ id: "r2", name: "Flux", kind: "image", node: "10.0.0.5, 10.0.0.6" }),
        run({ id: "r3", name: "Qwen", node: "" }),
        run({ id: "r4", name: "Lost", node: "10.9.9.9" }),
      ],
      "/playground",
      registry,
    );
    expect(await screen.findByRole("option", { name: "Gemma on spark-02 (Chat)" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Flux on ark-desktop + spark-02 (Pictures)" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Qwen on ark-desktop (Chat)" })).toBeInTheDocument();
    // An address the registry does not know stays as it is.
    expect(screen.getByRole("option", { name: "Lost on 10.9.9.9 (Chat)" })).toBeInTheDocument();
  });

  it("shows the model of the chosen run under the picker", async () => {
    show([run()]);
    expect(await screen.findByText("org/gemma")).toBeInTheDocument();
  });

  it("with nothing ready points to Recipes", async () => {
    show([]);
    expect(await screen.findByText("No run is ready to try.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Open Recipes" }));
    expect(await screen.findByText("recipes")).toBeInTheDocument();
  });

  it("lists a long-job run with the line that says it comes later, and gives it no panel", async () => {
    show([run({ id: "v", kind: "video", supported: false, later: true, node: "" })]);
    expect(await screen.findByText(/Video and music runs are long jobs/)).toBeInTheDocument();
    expect(screen.getByRole("option", { name: /Gemma \(Video\) - comes in a later release/ })).toBeInTheDocument();
    expect(screen.queryByTestId("chat-panel")).toBeNull();
    expect(screen.getByRole("button", { name: "Check this model" })).toBeDisabled();
  });

  it("says when the runs could not be read, and changes run from the picker", async () => {
    vi.mocked(api.fetchPlaygroundRuns).mockRejectedValue(new Error("offline"));
    render(<MemoryRouter><PlaygroundPage /></MemoryRouter>);
    expect(await screen.findByText(/Could not read the runs: offline/)).toBeInTheDocument();
  });

  it("switches panel with the picker", async () => {
    show([run(), run({ id: "r2", model: "org/emb", kind: "embedding" })]);
    expect(await screen.findByTestId("chat-panel")).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByTestId("playground-run"), "r2");
    expect(await screen.findByTestId("embedding-panel")).toBeInTheDocument();
  });
});

describe("Check this model", () => {
  it("says it works, with the figures that exist", async () => {
    vi.mocked(api.checkModel).mockResolvedValue(verdict());
    show([run()]);
    await userEvent.click(await screen.findByRole("button", { name: "Check this model" }));
    const box = await screen.findByTestId("check-verdict");
    expect(box).toHaveTextContent("It works.");
    expect(box).toHaveTextContent("first token 250 ms");
    expect(box).toHaveTextContent("40 tokens a second");
  });

  it("leaves out a figure that was not measured, and says why an answer looks wrong", async () => {
    vi.mocked(api.checkModel).mockResolvedValue(
      verdict({ verdict: "looks_wrong", reason: "zero_vector", first_token_seconds: null, tokens: null, tokens_per_second: null }),
    );
    show([run()]);
    await userEvent.click(await screen.findByRole("button", { name: "Check this model" }));
    const box = await screen.findByTestId("check-verdict");
    expect(box).toHaveTextContent("it looks wrong: the vector is all zeros");
    expect(box).not.toHaveTextContent("first token");
    expect(box).not.toHaveTextContent("0 tokens");
  });

  it("gives the engine's own words when it failed, and a refusal as an error line", async () => {
    vi.mocked(api.checkModel).mockResolvedValueOnce(verdict({ verdict: "failed", error: "502 CUDA out of memory", total_seconds: null, first_token_seconds: null, tokens: null, tokens_per_second: null }));
    show([run()]);
    await userEvent.click(await screen.findByRole("button", { name: "Check this model" }));
    expect(await screen.findByText("502 CUDA out of memory")).toBeInTheDocument();
    vi.mocked(api.checkModel).mockRejectedValueOnce(new Error("run r1 is not ready yet"));
    await userEvent.click(screen.getByRole("button", { name: "Check this model" }));
    expect(await screen.findByText("run r1 is not ready yet")).toBeInTheDocument();
    expect(screen.queryByTestId("check-verdict")).toBeNull();
  });
});

describe("chat", () => {
  async function chat() {
    show([run()]);
    return screen.findByLabelText("Message");
  }

  it("sends on Enter and not on Shift+Enter, streams the answer and says its figures", async () => {
    vi.mocked(api.streamChat).mockImplementation(async (_id, _turns, _s, onDelta) => {
      onDelta({ thinking: "let me see" });
      onDelta({ content: "Hel" });
      onDelta({ content: "lo" });
      onDelta({ usage: { prompt_tokens: 3, completion_tokens: 9 } });
      return { complete: true };
    });
    const box = await chat();
    await userEvent.type(box, "hi{Shift>}{Enter}{/Shift}there");
    expect(api.streamChat).not.toHaveBeenCalled();
    await userEvent.type(box, "{Enter}");
    await waitFor(() => expect(screen.getByTestId("chat-figures")).toBeInTheDocument());
    const log = screen.getByTestId("chat-log");
    expect(log).toHaveTextContent("Hello");
    expect(log).toHaveTextContent("let me see");
    expect(log).toHaveTextContent("3 tokens in");
    expect(log).toHaveTextContent("9 tokens out");
    const turns = vi.mocked(api.streamChat).mock.calls[0][1];
    expect(turns).toEqual([{ role: "user", content: "hi\nthere" }]);
  });

  it("sends the system prompt, the limits and thinking off", async () => {
    vi.mocked(api.streamChat).mockResolvedValue({ complete: true });
    const box = await chat();
    await openOptions();
    await userEvent.type(screen.getByLabelText("System prompt"), "Be brief");
    fireEvent.change(screen.getByLabelText("Max tokens"), { target: { value: "99999" } });
    fireEvent.change(screen.getByLabelText("Temperature"), { target: { value: "0.3" } });
    await userEvent.selectOptions(screen.getByLabelText("Thinking"), "off");
    await userEvent.type(box, "go{Enter}");
    await waitFor(() => expect(api.streamChat).toHaveBeenCalled());
    const [, turns, settings] = vi.mocked(api.streamChat).mock.calls[0];
    expect(turns[0]).toEqual({ role: "system", content: "Be brief" });
    expect(settings).toEqual({ max_tokens: 8192, temperature: 0.3, thinking: false });
  });

  it("draws a model's markup as text, never as elements", async () => {
    vi.mocked(api.streamChat).mockImplementation(async (_i, _t, _s, onDelta) => {
      onDelta({ content: '<img src="http://evil.example/x.png" onerror="alert(1)"><b>bold</b>' });
      return { complete: true };
    });
    const box = await chat();
    await userEvent.type(box, "x{Enter}");
    const log = await screen.findByTestId("chat-log");
    await waitFor(() => expect(log).toHaveTextContent("<b>bold</b>"));
    expect(log.querySelector("img")).toBeNull();
    expect(log.querySelector("b")).toBeNull();
  });

  it("Stop ends the answer and says it was stopped; Clear empties the conversation", async () => {
    vi.mocked(api.streamChat).mockImplementation(
      (_i, _t, _s, _d, signal) =>
        new Promise((_, reject) => {
          signal.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
        }),
    );
    const box = await chat();
    await userEvent.type(box, "x{Enter}");
    await userEvent.click(await screen.findByRole("button", { name: "Stop" }));
    expect(await screen.findByText("Stopped.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.getByTestId("chat-log")).toBeEmptyDOMElement();
  });

  it("shows the server's refusal under the answer", async () => {
    vi.mocked(api.streamChat).mockRejectedValue(new Error("8 playground requests are already running"));
    const box = await chat();
    await userEvent.type(box, "x{Enter}");
    expect(await screen.findByText(/already running/)).toBeInTheDocument();
    expect(screen.queryByTestId("chat-figures")).toBeNull();
  });

  it("attaches a picture as a data URL and says one was sent", async () => {
    vi.mocked(api.streamChat).mockResolvedValue({ complete: true });
    await chat();
    const file = new File(["x"], "cat.png", { type: "image/png" });
    await userEvent.upload(screen.getByTestId("chat-picture"), file);
    expect(screen.getByText("cat.png")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(api.streamChat).toHaveBeenCalled());
    const content = vi.mocked(api.streamChat).mock.calls[0][1][0].content as { type: string; image_url?: { url: string } }[];
    expect(content[1].image_url?.url).toMatch(/^data:image\/png;base64,/);
    expect(await screen.findByAltText("A picture was attached.")).toBeInTheDocument();
  });
});

describe("leaving, and what the screen says", () => {
  it("ends a check still on its way when another run is chosen, and drops its late verdict", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(api.checkModel).mockImplementation(
      (_id, s) =>
        new Promise((_, reject) => {
          signal = s;
          s?.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
        }),
    );
    show([run(), run({ id: "r2", model: "org/emb", kind: "embedding" })]);
    await userEvent.click(await screen.findByRole("button", { name: "Check this model" }));
    await userEvent.selectOptions(screen.getByTestId("playground-run"), "r2");
    expect(signal?.aborted).toBe(true);
    expect(screen.queryByTestId("check-verdict")).toBeNull();
    expect(screen.queryByText(/aborted/)).toBeNull();
  });

  it("lets a panel's call go on when the page is left, and has its answer on coming back", async () => {
    let signal: AbortSignal | undefined;
    let answer: (value: Awaited<ReturnType<typeof api.embedTexts>>) => void = () => {};
    vi.mocked(api.embedTexts).mockImplementation((_i, _t, s) => {
      signal = s;
      return new Promise((resolve) => (answer = resolve));
    });
    const first = show([run({ kind: "embedding" })]);
    await userEvent.type(await screen.findByLabelText("Text"), "a");
    await userEvent.click(screen.getByRole("button", { name: "Embed" }));
    expect(runningCalls()).toBe(1);
    first.unmount();
    // Leaving ends nothing: the call is the run's.
    expect(signal?.aborted).toBe(false);
    answer({ dimensions: 768, tokens: 1, norms: [1], preview: [[0.1, 0.2]], similarity: null, seconds: 0.2 });
    await waitFor(() => expect(runningCalls()).toBe(0));

    show([run({ kind: "embedding" })]);
    // What was typed and what came back are both there, and nothing is busy.
    expect(await screen.findByLabelText("Text")).toHaveValue("a");
    expect(screen.getByText(/768/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });

  it("Stop ends a call under way and frees the panel", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(api.embedTexts).mockImplementation(
      (_i, _t, s) =>
        new Promise((_, reject) => {
          signal = s;
          s?.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
        }),
    );
    show([run({ kind: "embedding" })]);
    await userEvent.type(await screen.findByLabelText("Text"), "a");
    await userEvent.click(screen.getByRole("button", { name: "Embed" }));
    await userEvent.click(await screen.findByRole("button", { name: "Stop" }));
    expect(signal?.aborted).toBe(true);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Stop" })).toBeNull());
    expect(runningCalls()).toBe(0);
    expect(screen.queryByText(/aborted/)).toBeNull();
  });

  it("keeps each run's own state, and Clear forgets every run's after asking", async () => {
    show([run({ kind: "embedding" }), run({ id: "r2", model: "org/other", kind: "embedding" })]);
    await userEvent.type(await screen.findByLabelText("Text"), "for the first");
    await userEvent.selectOptions(screen.getByTestId("playground-run"), "r2");
    expect(await screen.findByLabelText("Text")).toHaveValue("");
    await userEvent.type(screen.getByLabelText("Text"), "for the second");
    await userEvent.selectOptions(screen.getByTestId("playground-run"), "r1");
    expect(await screen.findByLabelText("Text")).toHaveValue("for the first");

    await userEvent.click(screen.getByRole("button", { name: "Clear this history" }));
    // Asked first: nothing is gone until it is confirmed.
    expect(readKept("r2", "first", "")).toBe("for the second");
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Clear this history" }));
    await waitFor(() => expect(screen.getByLabelText("Text")).toHaveValue(""));
    expect(readKept("r2", "first", "")).toBe("");
  });

  it("starts a chat with room for a long answer unless the options say otherwise", async () => {
    vi.mocked(api.streamChat).mockResolvedValue({ complete: true });
    show([run()]);
    await openOptions();
    expect(screen.getByLabelText("Max tokens")).toHaveValue(4096);
    await userEvent.type(screen.getByRole("textbox", { name: /message/i }), "hi{Enter}");
    await waitFor(() => expect(vi.mocked(api.streamChat).mock.calls[0][2]).toMatchObject({ max_tokens: 4096 }));
  });

  it("keeps the options behind one fold and says how many differ", async () => {
    show([run()]);
    const fold = await screen.findByTestId("chat-options");
    expect(within(fold).getByRole("button", { name: /^Options/ })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("System prompt")).toBeNull();
    expect(fold).not.toHaveTextContent("changed");
    await openOptions();
    fireEvent.change(screen.getByLabelText("Temperature"), { target: { value: "0.3" } });
    await userEvent.type(screen.getByLabelText("System prompt"), "x");
    expect(fold).toHaveTextContent("2 changed");
  });

  it("says Situation on the decision form", async () => {
    show([run({ kind: "decision" })]);
    expect(await screen.findByLabelText("Situation")).toBeInTheDocument();
  });

  it("tells what came back beside the time, and the note on a good answer", async () => {
    vi.mocked(api.checkModel).mockResolvedValue(
      verdict({ kind: "image", note: "only_thought", came_back: { width: 512, height: 512 } }),
    );
    show([run()]);
    await userEvent.click(await screen.findByRole("button", { name: "Check this model" }));
    const box = await screen.findByTestId("check-verdict");
    expect(box).toHaveTextContent("512×512 picture");
    expect(box).toHaveTextContent("It only thought");
  });

  it("draws fenced code in a block with Copy and keeps line breaks", async () => {
    const write = vi.fn(() => Promise.resolve());
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: write } });
    vi.mocked(api.streamChat).mockImplementation(async (_i, _t, _s, onDelta) => {
      onDelta({ content: "one\ntwo\n```js\nlet a = 1;\n```" });
      return { complete: true };
    });
    show([run()]);
    await userEvent.type(await screen.findByLabelText("Message"), "x{Enter}");
    const code = await screen.findByTestId("answer-code");
    expect(code.querySelector("pre")).toHaveTextContent("let a = 1;");
    await userEvent.click(code.querySelector("button") as HTMLElement);
    await waitFor(() => expect(write).toHaveBeenCalledWith("let a = 1;"));
    vi.unstubAllGlobals();
  });

  it("shows a stream that ended without its marker as cut short, and an error event as an error", async () => {
    vi.mocked(api.streamChat).mockResolvedValueOnce({ complete: false });
    show([run()]);
    const box = await screen.findByLabelText("Message");
    await userEvent.type(box, "x{Enter}");
    expect(await screen.findByText(/Cut short/)).toBeInTheDocument();
    vi.mocked(api.streamChat).mockRejectedValueOnce(new Error("CUDA error"));
    await userEvent.type(box, "y{Enter}");
    expect(await screen.findByText("CUDA error")).toBeInTheDocument();
  });

  it("says when a model thinks although Thinking is off, and only then", async () => {
    vi.mocked(api.streamChat).mockImplementation(async (_i, _t, _s, onDelta) => {
      onDelta({ thinking: "hmm" });
      onDelta({ content: "ok" });
      return { complete: true };
    });
    show([run()]);
    const box = await screen.findByLabelText("Message");
    await userEvent.type(box, "a{Enter}");
    await screen.findByTestId("chat-figures");
    expect(screen.queryByText("This model thinks even with Thinking off.")).toBeNull();
    await openOptions();
    await userEvent.selectOptions(screen.getByLabelText("Thinking"), "off");
    await userEvent.type(box, "b{Enter}");
    expect(await screen.findByText("This model thinks even with Thinking off.")).toBeInTheDocument();
    expect(screen.getAllByText("This model thinks even with Thinking off.")).toHaveLength(1);
  });

  it("does not send twice on a double Enter, and says a picture that cannot be read", async () => {
    let release: (v: { complete: boolean }) => void = () => {};
    vi.mocked(api.streamChat).mockImplementation(() => new Promise((r) => (release = r)));
    show([run()]);
    const box = await screen.findByLabelText("Message");
    await userEvent.type(box, "x");
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1));
    release({ complete: true });
    const reader = vi.spyOn(FileReader.prototype, "readAsDataURL").mockImplementation(function (this: FileReader) {
      this.onerror?.(new ProgressEvent("error") as ProgressEvent<FileReader>);
    });
    await userEvent.upload(screen.getByTestId("chat-picture"), new File(["x"], "c.png", { type: "image/png" }));
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByText("That file could not be read.")).toBeInTheDocument();
    reader.mockRestore();
  });

  it("speech: a model that only copies a voice is offered a recording or the sample", async () => {
    vi.mocked(api.fetchVoices).mockResolvedValue([]);
    vi.mocked(api.speak)
      .mockRejectedValueOnce(new Error("400 Base checkpoint needs task_type"))
      .mockResolvedValue({ seconds: 0.4, bytes: 9, decodable: false, audio_seconds: null, sample_rate: null, silent: false, audio_base64: "" });
    show([run({ kind: "speech" })]);
    await userEvent.type(await screen.findByLabelText("Text to speak"), "hello");
    await userEvent.click(screen.getByRole("button", { name: "Speak" }));
    const box = await screen.findByTestId("speech-clone");
    await userEvent.click(screen.getByRole("button", { name: "Use the bundled sample" }));
    await waitFor(() => expect(vi.mocked(api.speak).mock.calls[1][3]).toEqual({ sample: true }));
    await userEvent.upload(screen.getByLabelText("Recording"), new File(["x"], "v.wav", { type: "audio/wav" }));
    await userEvent.type(screen.getByLabelText("What the recording says"), "hi there");
    await userEvent.click(box.querySelectorAll("button")[0] as HTMLElement);
    await waitFor(() => expect(vi.mocked(api.speak).mock.calls[2][3]).toMatchObject({ ref_text: "hi there" }));
  });
});

describe("the other kinds", () => {
  it("embedding: dimensions, and how alike two texts are", async () => {
    vi.mocked(api.embedTexts).mockResolvedValue({ dimensions: 384, tokens: 7, norms: [1, 1], preview: [[0.1, 0.2]], similarity: 0.8312, seconds: 0.004 });
    show([run({ kind: "embedding" })]);
    await userEvent.type(await screen.findByLabelText("Text"), "a cat");
    await userEvent.type(screen.getByLabelText("Second text"), "a kitten");
    await userEvent.click(screen.getByRole("button", { name: "Embed" }));
    expect(await screen.findByTestId("embedding-similarity")).toHaveTextContent("0.83");
    expect(api.embedTexts).toHaveBeenCalledWith("r1", ["a cat", "a kitten"], expect.any(AbortSignal));
    expect(screen.getByTestId("embedding-answer")).toHaveTextContent("4 ms");
  });

  it("embedding: a refusal is an error line", async () => {
    vi.mocked(api.embedTexts).mockRejectedValue(new Error("nope"));
    show([run({ kind: "embedding" })]);
    await userEvent.type(await screen.findByLabelText("Text"), "a");
    await userEvent.click(screen.getByRole("button", { name: "Embed" }));
    expect(await screen.findByText("nope")).toBeInTheDocument();
  });

  it("decision: typed questions go as typed, and answers draw as bars with unknown said", async () => {
    vi.mocked(api.askDecision).mockResolvedValue({
      seconds: 0.5,
      answers: [
        { question: "Which team?", type: "choice", bars: [{ label: "billing", probability: 0.7 }, { label: "delivery", probability: 0.3 }] },
        { question: "Refund?", type: "yes_no", bars: [{ label: "true", probability: null }, { label: "false", probability: null }] },
      ],
    });
    show([run({ kind: "decision" })]);
    await screen.findByTestId("decision-panel");
    await userEvent.click(screen.getByRole("button", { name: "Add a question" }));
    await userEvent.click(screen.getAllByRole("button", { name: "Remove question" })[3]);
    await userEvent.selectOptions(screen.getAllByLabelText("Type")[0], "score");
    await userEvent.click(screen.getByRole("button", { name: "Ask" }));
    const answer = await screen.findByTestId("decision-answer");
    expect(answer).toHaveTextContent("70%");
    expect(answer).toHaveTextContent("unknown");
    const [, , questions] = vi.mocked(api.askDecision).mock.calls[0];
    expect(questions.map((q) => q.type)).toEqual(["score", "yes_no", "score"]);
    expect(questions[1].options).toEqual([]);
  });

  it("decision: a failure is an error line", async () => {
    vi.mocked(api.askDecision).mockRejectedValue(new Error("a choice or a score needs two options"));
    show([run({ kind: "decision" })]);
    await screen.findByTestId("decision-panel");
    await userEvent.click(screen.getByRole("button", { name: "Ask" }));
    expect(await screen.findByText(/needs two options/)).toBeInTheDocument();
  });

  it("image: a new seed each time unless one is set, and the picture can be saved", async () => {
    vi.mocked(api.makeImage).mockResolvedValue({ seconds: 2.5, seed: null, bytes: 5, decodable: true, mime: "image/png", width: 8, height: 8, image_base64: btoa("png") });
    show([run({ kind: "image" })]);
    await userEvent.type(await screen.findByLabelText("Prompt"), "a lighthouse");
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    const answer = await screen.findByTestId("image-answer");
    expect(answer.querySelector("img")?.getAttribute("src")).toMatch(/^data:image\/png;base64,/);
    const sent = vi.mocked(api.makeImage).mock.calls[0][1];
    expect(sent.seed).toBeGreaterThanOrEqual(0);
    expect(sent.size).toBe("512x512");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveBlob).toHaveBeenCalled();
    await userEvent.type(screen.getByLabelText("Seed"), "7");
    await userEvent.type(screen.getByLabelText("Steps"), "4");
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    await waitFor(() => expect(vi.mocked(api.makeImage).mock.calls[1][1]).toMatchObject({ seed: 7, steps: 4 }));
  });

  it("image: a run's LoRA is picked by name, and its words go into the prompt once", async () => {
    vi.mocked(api.makeImage).mockResolvedValue({ seconds: 2.5, seed: 1, lora: "ink", bytes: 5, decodable: true, mime: "image/png", width: 8, height: 8, image_base64: btoa("png") });
    show([run({ kind: "image", loras: [{ name: "ink", trigger: "ink wash style", scale: 0.8 }, { name: "plain", trigger: "", scale: 1 }] })]);
    await userEvent.type(await screen.findByLabelText("Prompt"), "a lighthouse");
    await userEvent.selectOptions(screen.getByLabelText("LoRA"), "ink");
    await userEvent.click(screen.getByRole("button", { name: 'Add "ink wash style" to the prompt' }));
    expect(screen.getByLabelText("Prompt")).toHaveValue("ink wash style a lighthouse");
    // Said once: the offer goes when the prompt has the words.
    expect(screen.queryByRole("button", { name: /to the prompt/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    expect(await screen.findByText("LoRA ink")).toBeInTheDocument();
    expect(vi.mocked(api.makeImage).mock.calls[0][1]).toMatchObject({ lora: "ink", prompt: "ink wash style a lighthouse" });
    // One that needs no words offers none, and none chosen sends none.
    await userEvent.selectOptions(screen.getByLabelText("LoRA"), "plain");
    expect(screen.queryByRole("button", { name: /to the prompt/ })).not.toBeInTheDocument();
    await userEvent.selectOptions(screen.getByLabelText("LoRA"), "");
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    await waitFor(() => expect(vi.mocked(api.makeImage).mock.calls[1][1].lora).toBeUndefined());
  });

  it("image: earlier pictures stay in a row, can be shown again and removed", async () => {
    const shot = (seed: number) => ({ seconds: 1, seed, bytes: 5, decodable: true, mime: "image/png", width: 8, height: 8, image_base64: btoa(`png${seed}`) });
    vi.mocked(api.makeImage).mockResolvedValueOnce(shot(1)).mockResolvedValueOnce(shot(2));
    show([run({ kind: "image" })]);
    await userEvent.type(await screen.findByLabelText("Prompt"), "one");
    await userEvent.type(screen.getByLabelText("Seed"), "1");
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    await screen.findByTestId("image-answer");
    expect(screen.queryByTestId("image-earlier")).toBeNull();
    await userEvent.clear(screen.getByLabelText("Seed"));
    await userEvent.type(screen.getByLabelText("Seed"), "2");
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    const row = await screen.findByTestId("image-earlier");
    expect(within(row).getAllByRole("listitem")).toHaveLength(1);
    expect(screen.getByText(/seed 2/)).toBeInTheDocument();
    // The earlier one is shown again, and the one shown takes its place in the row.
    await userEvent.click(within(row).getByAltText("one").closest("button")!);
    expect(await screen.findByText(/seed 1/)).toBeInTheDocument();
    expect(within(screen.getByTestId("image-earlier")).getAllByRole("listitem")).toHaveLength(1);
    await userEvent.click(within(screen.getByTestId("image-earlier")).getByRole("button", { name: "Remove this picture" }));
    expect(screen.queryByTestId("image-earlier")).toBeNull();
  });

  it("image: a run without LoRAs shows no picker", async () => {
    show([run({ kind: "image" })]);
    await screen.findByTestId("image-panel");
    expect(screen.queryByLabelText("LoRA")).not.toBeInTheDocument();
  });

  it("image: says when the picture cannot be read", async () => {
    vi.mocked(api.makeImage).mockResolvedValue({ seconds: 1, seed: 1, bytes: 5, decodable: false, mime: null, width: null, height: null, image_base64: "" });
    show([run({ kind: "image" })]);
    await userEvent.type(await screen.findByLabelText("Prompt"), "x");
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    expect(await screen.findByText(/the picture cannot be read/)).toBeInTheDocument();
    vi.mocked(api.makeImage).mockRejectedValue(new Error("bad size"));
    await userEvent.click(screen.getByRole("button", { name: "Make a picture" }));
    expect(await screen.findByText("bad size")).toBeInTheDocument();
  });

  it("speech: the voices the engine lists, a player and Save", async () => {
    vi.mocked(api.fetchVoices).mockResolvedValue(["alloy", "ember"]);
    vi.mocked(api.speak).mockResolvedValue({ seconds: 0.4, bytes: 9, decodable: true, audio_seconds: 1.5, sample_rate: 16000, silent: false, audio_base64: btoa("RIFF") });
    vi.stubGlobal("URL", { createObjectURL: () => "blob:a", revokeObjectURL: () => {} });
    show([run({ kind: "speech" })]);
    await userEvent.selectOptions(await screen.findByLabelText("Voice"), "ember");
    await userEvent.type(screen.getByLabelText("Text to speak"), "hello");
    await userEvent.click(screen.getByRole("button", { name: "Speak" }));
    const answer = await screen.findByTestId("speech-answer");
    expect(answer.querySelector("audio")).not.toBeNull();
    expect(answer).toHaveTextContent("1.5 s of sound");
    expect(api.speak).toHaveBeenCalledWith("r1", "hello", "ember", undefined, expect.any(AbortSignal));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveBlob).toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("speech: no voice control when the engine lists none, silence and failure said", async () => {
    vi.mocked(api.fetchVoices).mockRejectedValue(new Error("x"));
    vi.mocked(api.speak).mockResolvedValueOnce({ seconds: 0.4, bytes: 9, decodable: false, audio_seconds: null, sample_rate: null, silent: true, audio_base64: "" });
    show([run({ kind: "speech" })]);
    await userEvent.type(await screen.findByLabelText("Text to speak"), "hello");
    expect(screen.queryByLabelText("Voice")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Speak" }));
    expect(await screen.findByText(/the audio cannot be read/)).toBeInTheDocument();
    expect(screen.getByText("The audio is silent.")).toBeInTheDocument();
    vi.mocked(api.speak).mockRejectedValueOnce(new Error("no engine"));
    await userEvent.click(screen.getByRole("button", { name: "Speak" }));
    expect(await screen.findByText("no engine")).toBeInTheDocument();
  });

  it("transcription: a file in, text out with Copy; the microphone says why it is off", async () => {
    vi.mocked(api.transcribe).mockResolvedValue({ text: "hello world", seconds: 0.3 });
    const write = vi.fn(() => Promise.resolve());
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: write } });
    show([run({ kind: "transcription" })]);
    await userEvent.upload(await screen.findByLabelText("Recording"), new File(["x"], "a.wav", { type: "audio/wav" }));
    await userEvent.type(screen.getByLabelText("Language"), "en");
    await userEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    expect(await screen.findByText("hello world")).toBeInTheDocument();
    expect(vi.mocked(api.transcribe).mock.calls[0][3]).toBe("en");
    expect(screen.getByRole("button", { name: "Record" })).toBeDisabled();
    expect(screen.getByTestId("mic-blocker")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(write).toHaveBeenCalledWith("hello world"));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
    vi.mocked(api.transcribe).mockRejectedValueOnce(new Error("that recording is larger than 25 MB"));
    await userEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    expect(await screen.findByText(/larger than 25 MB/)).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("transcription: records where the browser allows it", async () => {
    vi.mocked(api.transcribe).mockResolvedValue({ text: "", seconds: 0.1 });
    const stop = vi.fn();
    const track = { stop };
    vi.stubGlobal("isSecureContext", true);
    vi.stubGlobal("navigator", { ...navigator, mediaDevices: { getUserMedia: vi.fn(() => Promise.resolve({ getTracks: () => [track] })) } });
    class FakeRecorder {
      mimeType = "audio/webm";
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      start() {}
      stop() {
        this.ondataavailable?.({ data: new Blob(["a"]) });
        this.onstop?.();
      }
    }
    vi.stubGlobal("MediaRecorder", FakeRecorder);
    show([run({ kind: "transcription" })]);
    await userEvent.click(await screen.findByRole("button", { name: "Record" }));
    await userEvent.click(await screen.findByRole("button", { name: "Stop recording" }));
    await waitFor(() => expect(api.transcribe).toHaveBeenCalled());
    expect(stop).toHaveBeenCalled();
    expect(await screen.findByText("Nothing was heard.")).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("transcription: a refused microphone is an error line", async () => {
    vi.stubGlobal("isSecureContext", true);
    vi.stubGlobal("navigator", { ...navigator, mediaDevices: { getUserMedia: vi.fn(() => Promise.reject(new Error("denied"))) } });
    vi.stubGlobal("MediaRecorder", class {});
    show([run({ kind: "transcription" })]);
    await userEvent.click(await screen.findByRole("button", { name: "Record" }));
    expect(await screen.findByText("denied")).toBeInTheDocument();
    vi.unstubAllGlobals();
  });
});
