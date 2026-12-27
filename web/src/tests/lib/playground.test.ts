import { afterEach, describe, expect, it, vi } from "vitest";
import {
  PLAYABLE_KINDS,
  answerFigures,
  askDecision,
  blobOf,
  checkModel,
  createSseParser,
  duration,
  embedTexts,
  fetchPlaygroundRuns,
  fetchVoices,
  makeImage,
  microphoneBlocker,
  playable,
  readDataUrl,
  saveBlob,
  speak,
  streamChat,
  transcribe,
} from "@/lib/playground";
import { PLAYGROUND_KINDS } from "@/components/playground/kinds";
import { ApiError } from "@/lib/api";

const SETTINGS = { max_tokens: 10, temperature: null, thinking: null };

function reply(body: unknown, status = 200) {
  return Promise.resolve(new Response(typeof body === "string" ? body : JSON.stringify(body), { status }));
}

afterEach(() => vi.unstubAllGlobals());

describe("the stream parser", () => {
  it("reads content, thinking and usage, across chunks that split a line", () => {
    const parser = createSseParser();
    const a = parser.push('data: {"choices":[{"delta":{"reasoning_content":"hm"}}]}\n\ndata: {"choices":[{"delta":{"con');
    const b = parser.push('tent":"hi"}}]}\n\n: comment\ndata: nonsense\ndata: {"choices":[],"usage":{"completion_tokens":3}}\ndata: [DONE]\n');
    expect(a).toEqual([{ thinking: "hm" }]);
    expect(b).toEqual([{ content: "hi" }, { usage: { completion_tokens: 3 } }, { finished: true }]);
  });

  it("reads the other spelling of thinking and ignores an empty delta", () => {
    const parser = createSseParser();
    expect(parser.push('data: {"choices":[{"delta":{"reasoning":"x"}}]}\ndata: {"choices":[{"delta":{}}]}\n')).toEqual([{ thinking: "x" }]);
  });

  it("flushes a last frame that has no newline after it", () => {
    const parser = createSseParser();
    expect(parser.push('data: {"choices":[{"delta":{"content":"end"}}]}')).toEqual([]);
    expect(parser.flush()).toEqual([{ content: "end" }]);
    expect(parser.flush()).toEqual([]);
  });

  it("reads an error event and a finish reason", () => {
    const parser = createSseParser();
    expect(parser.push('data: {"error":{"message":"CUDA error"}}\ndata: {"error":"plain"}\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n')).toEqual([
      { error: "CUDA error" },
      { error: "plain" },
      { finished: true },
    ]);
  });
});

describe("what the page saw of an answer", () => {
  it("leaves out what it did not see: never a zero", () => {
    expect(answerFigures(0, null, 2000, null)).toEqual({ firstTokenSeconds: null, totalSeconds: 2, tokensIn: null, tokensOut: null, tokensPerSecond: null });
    const got = answerFigures(0, 500, 2500, { prompt_tokens: 4, completion_tokens: 40 });
    expect(got.firstTokenSeconds).toBe(0.5);
    expect(got.tokensPerSecond).toBe(20);
    expect(got.tokensIn).toBe(4);
  });

  it("writes a short time in milliseconds, so it never reads as 0 s", () => {
    expect(duration(0.004)).toBe("4 ms");
    expect(duration(0.00001)).toBe("1 ms");
    expect(duration(2.5)).toMatch(/2\.5 s/);
  });

  it("offers Try it for the kinds with a panel, and the panels are those kinds", () => {
    expect(playable(undefined)).toBe(true);
    expect(playable("image")).toBe(true);
    expect(playable("video")).toBe(false);
    expect([...PLAYABLE_KINDS].sort()).toEqual(Object.keys(PLAYGROUND_KINDS).sort());
  });

  it("says why the microphone is off", () => {
    vi.stubGlobal("isSecureContext", false);
    expect(microphoneBlocker()).toBe("insecure");
    vi.stubGlobal("isSecureContext", true);
    expect(microphoneBlocker()).toBe("unsupported");
  });
});

describe("the calls", () => {
  it("name a run and never a path of the caller's", async () => {
    const fetcher = vi.fn(() => reply({ verdict: "works" }));
    vi.stubGlobal("fetch", fetcher);
    await checkModel("a b/c");
    expect((fetcher.mock.calls[0] as unknown as [string])[0]).toBe("/api/playground/a%20b%2Fc/check");
  });

  it("send each operation to its own route", async () => {
    const fetcher = vi.fn(() => reply({ voices: ["alloy"], text: "t", ok: true }));
    vi.stubGlobal("fetch", fetcher);
    await embedTexts("r", ["a"]);
    await askDecision("r", "s", []);
    await makeImage("r", { prompt: "p" });
    await speak("r", "hello", "alloy");
    expect(await fetchVoices("r")).toEqual(["alloy"]);
    await transcribe("r", new Blob(["x"]), "a.wav", "en");
    await transcribe("r", new Blob(["x"]), "a.wav");
    const urls = fetcher.mock.calls.map((c) => (c as unknown as [string])[0]);
    expect(urls).toEqual([
      "/api/playground/r/embeddings",
      "/api/playground/r/decision",
      "/api/playground/r/image",
      "/api/playground/r/speech",
      "/api/playground/r/voices",
      "/api/playground/r/transcription",
      "/api/playground/r/transcription",
    ]);
  });

  it("turn a refusal into an error that carries the server's words", async () => {
    vi.stubGlobal("fetch", vi.fn(() => reply({ detail: "run x is not ready yet" }, 409)));
    await expect(checkModel("x")).rejects.toMatchObject({ status: 409, message: "run x is not ready yet" });
    vi.stubGlobal("fetch", vi.fn(() => reply({ detail: [{ msg: "too long" }, { msg: "bad" }] }, 422)));
    await expect(checkModel("x")).rejects.toThrow("too long; bad");
    vi.stubGlobal("fetch", vi.fn(() => reply("plain text", 500)));
    await expect(fetchPlaygroundRuns()).rejects.toBeInstanceOf(ApiError);
    vi.stubGlobal("fetch", vi.fn(() => reply("no", 500)));
    await expect(fetchVoices("r")).rejects.toThrow("no");
    await expect(transcribe("r", new Blob(), "a")).rejects.toThrow("no");
  });

  it("send a signed-out caller to the sign-in page", async () => {
    vi.stubGlobal("fetch", vi.fn(() => reply("", 401)));
    const location = { href: "" };
    vi.stubGlobal("location", location);
    await expect(checkModel("x")).rejects.toThrow("Unauthorized");
    await expect(fetchPlaygroundRuns()).rejects.toThrow("Unauthorized");
    await expect(streamChat("x", [], SETTINGS, () => {}, new AbortController().signal)).rejects.toThrow("Unauthorized");
    expect(location.href).toBe("/login");
  });

  it("read the runs", async () => {
    vi.stubGlobal("fetch", vi.fn(() => reply([{ id: "a" }])));
    expect(await fetchPlaygroundRuns()).toEqual([{ id: "a" }]);
  });
});

describe("streaming a chat answer", () => {
  it("hands each step over as it arrives, and sends only what the page chose", async () => {
    const encoder = new TextEncoder();
    const body = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"choices":[{"delta":{"content":"he"}}]}\n\n'));
        controller.enqueue(encoder.encode('data: {"choices":[{"delta":{"content":"llo"}}]}\n\n'));
        controller.close();
      },
    });
    const fetcher = vi.fn(() => Promise.resolve(new Response(body)));
    vi.stubGlobal("fetch", fetcher);
    const got: string[] = [];
    await streamChat("r", [{ role: "user", content: "x" }], { max_tokens: 5, temperature: 0.5, thinking: false }, (d) => got.push(d.content ?? ""), new AbortController().signal);
    expect(got).toEqual(["he", "llo"]);
    const sent = JSON.parse((fetcher.mock.calls[0] as unknown as [string, { body: string }])[1].body);
    expect(Object.keys(sent).sort()).toEqual(["max_tokens", "messages", "temperature", "thinking"]);
  });

  it("fails with the server's words", async () => {
    vi.stubGlobal("fetch", vi.fn(() => reply({ detail: "429 wait" }, 429)));
    await expect(streamChat("r", [], SETTINGS, () => {}, new AbortController().signal)).rejects.toMatchObject({ status: 429 });
  });
});

describe("files", () => {
  it("reads a picture as a data URL and a payload as a blob", async () => {
    expect(await readDataUrl(new Blob(["abc"], { type: "image/png" }))).toMatch(/^data:image\/png;base64,/);
    const blob = blobOf(btoa("hi"), "audio/wav");
    expect(blob.type).toBe("audio/wav");
    expect(blob.size).toBe(2);
  });

  it("hands a blob to the browser as a download", () => {
    vi.useFakeTimers();
    const url = vi.fn(() => "blob:x");
    const revoke = vi.fn();
    vi.stubGlobal("URL", { createObjectURL: url, revokeObjectURL: revoke });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    saveBlob(new Blob(["x"]), "a.png");
    expect(click).toHaveBeenCalled();
    vi.advanceTimersByTime(1500);
    expect(revoke).toHaveBeenCalledWith("blob:x");
    click.mockRestore();
    vi.useRealTimers();
  });
});
