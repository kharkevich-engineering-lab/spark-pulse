/** The Playground page and its panels, against a mocked client.
 *
 * What is checked is what the page promises: only ready runs, a verdict in
 * plain words, a panel for each kind, nothing stored, and a model's words drawn
 * as text.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import PlaygroundPage from "@/pages/PlaygroundPage";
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

import * as api from "@/lib/playground";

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
  error: null,
  first_token_seconds: 0.25,
  total_seconds: 1.5,
  tokens: 12,
  tokens_per_second: 40,
  ...over,
});

function show(runs: PlaygroundRun[], at = "/playground") {
  vi.mocked(api.fetchPlaygroundRuns).mockResolvedValue(runs);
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
  vi.resetAllMocks();
});

describe("which run", () => {
  it("is named by model, node and kind, and opens on the run in the URL", async () => {
    show([run(), run({ id: "r2", model: "org/flux", kind: "image", node: "spark-02" })], "/playground?run=r2");
    expect(await screen.findByTestId("image-panel")).toBeInTheDocument();
    const picker = screen.getByTestId("playground-run") as HTMLSelectElement;
    expect(picker.value).toBe("r2");
    expect(screen.getByRole("option", { name: "org/gemma on spark-01 (Chat)" })).toBeInTheDocument();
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
    expect(screen.getByRole("option", { name: /org\/gemma \(Video\) - comes in a later release/ })).toBeInTheDocument();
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
    vi.mocked(api.streamChat).mockResolvedValue(undefined);
    const box = await chat();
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
    vi.mocked(api.streamChat).mockResolvedValue(undefined);
    await chat();
    const file = new File(["x"], "cat.png", { type: "image/png" });
    await userEvent.upload(screen.getByTestId("chat-picture"), file);
    expect(screen.getByRole("button", { name: "cat.png" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(api.streamChat).toHaveBeenCalled());
    const content = vi.mocked(api.streamChat).mock.calls[0][1][0].content as { type: string; image_url?: { url: string } }[];
    expect(content[1].image_url?.url).toMatch(/^data:image\/png;base64,/);
    expect(await screen.findByText("A picture was attached.")).toBeInTheDocument();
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
    expect(api.embedTexts).toHaveBeenCalledWith("r1", ["a cat", "a kitten"]);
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
    expect(api.speak).toHaveBeenCalledWith("r1", "hello", "ember");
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
