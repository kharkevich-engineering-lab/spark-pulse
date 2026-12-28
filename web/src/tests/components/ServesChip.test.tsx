/** What a recipe or a run serves, and what that changes on the page.
 *
 * Chat is the default and shows nothing. Anything else gets a chip — on the
 * recipe card, in the drawer's header and on the run row. A benchmark is
 * offered where something measures the kind: llama-benchy for chat, the
 * control plane's own timing for pictures, clips and embeddings. For the rest
 * (music) it is not offered, and the backend would refuse it with a 409.
 */

import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import ServesChip from "@/components/ServesChip";
import RunRow from "@/components/RunRow";
import RecipeCard from "@/components/RecipeCard";
import BenchmarkLauncher from "@/components/BenchmarkLauncher";
import { runBenchmark } from "@/lib/api";
import { benchmarkKind, servesChat } from "@/lib/utils";
import type { Deployment, RecipeSummary } from "@/lib/types";

vi.mock("@/lib/api", () => ({ runBenchmark: vi.fn() }));

const run = (over: Partial<Deployment> = {}): Deployment => ({
  id: "dep-1",
  recipe_id: "oci-qwen3-embedding-4b",
  name: "qwen3-embedding",
  params: {},
  nodes: null,
  status: "running",
  pid: null,
  port: 8001,
  created_at: "2026-10-06T10:00:00Z",
  started_at: "2026-10-06T10:00:00Z",
  stopped_at: null,
  error_message: null,
  ...over,
});

const recipe = (over: Partial<RecipeSummary> = {}): RecipeSummary => ({
  id: "oci-qwen3-embedding-4b",
  name: "Qwen3-Embedding-4B",
  model: "Qwen/Qwen3-Embedding-4B",
  container: "vllm-node",
  description: "Embeddings.",
  solo_only: true,
  cluster_only: false,
  mods: [],
  defaults: {},
  is_customized: false,
  recipe_version: "2",
  engine: "vllm",
  engines: ["vllm"],
  params: {},
  source: "oci",
  engine_support: [],
  ...over,
});

const row = (r: Deployment) =>
  render(
    <MemoryRouter>
      <RunRow run={r} onTeardown={vi.fn()} onBenchmark={vi.fn()} />
    </MemoryRouter>,
  );

describe("servesChat", () => {
  it("reads absence and chat as chat, and nothing else", () => {
    expect(servesChat(undefined)).toBe(true);
    expect(servesChat(null)).toBe(true);
    expect(servesChat("")).toBe(true);
    expect(servesChat("chat")).toBe(true);
    expect(servesChat("embedding")).toBe(false);
  });
});

describe("benchmarkKind", () => {
  it("names the driver for a kind, and none for a kind nothing measures", () => {
    expect(benchmarkKind(undefined)).toBe("chat");
    expect(benchmarkKind("chat")).toBe("chat");
    expect(benchmarkKind("image")).toBe("image");
    expect(benchmarkKind("video")).toBe("video");
    expect(benchmarkKind("embedding")).toBe("embedding");
    expect(benchmarkKind("speech")).toBe("speech");
    expect(benchmarkKind("transcription")).toBe("transcription");
    expect(benchmarkKind("music")).toBe("music");
    expect(benchmarkKind("decision")).toBe("decision");
    expect(benchmarkKind("hologram")).toBeNull();
  });
});

describe("ServesChip", () => {
  it("says nothing for chat, the default", () => {
    const { container } = render(<ServesChip serves="chat" />);
    expect(container).toBeEmptyDOMElement();
    expect(render(<ServesChip />).container).toBeEmptyDOMElement();
  });

  it.each([
    ["embedding", "Embeddings"],
    ["image", "Image"],
    ["video", "Video"],
    ["speech", "Speech"],
    ["transcription", "Transcription"],
    ["music", "Music"],
    ["decision", "Decisions"],
  ])("names %s", (kind, label) => {
    render(<ServesChip serves={kind} />);
    expect(screen.getByTestId("serves-chip")).toHaveTextContent(label);
  });

  it("shows a kind this build does not know as it was stored", () => {
    render(<ServesChip serves="hologram" />);
    expect(screen.getByTestId("serves-chip")).toHaveTextContent("hologram");
  });

  it("says chat too where a column asks for it, so its cells read alike", () => {
    const { unmount } = render(<ServesChip serves="chat" showChat />);
    expect(screen.getByTestId("serves-chip")).toHaveTextContent("Chat");
    unmount();
    render(<ServesChip showChat />);
    expect(screen.getByTestId("serves-chip")).toHaveTextContent("Chat");
  });
});

describe("RunRow", () => {
  it("offers a benchmark on a live chat run", () => {
    row(run({ serves: "chat" }));
    expect(screen.getByRole("button", { name: /Benchmark/ })).toBeInTheDocument();
    expect(screen.queryByTestId("serves-chip")).toBeNull();
  });

  it("offers a benchmark on a run recorded before the field existed", () => {
    row(run());
    expect(screen.getByRole("button", { name: /Benchmark/ })).toBeInTheDocument();
  });

  it.each(["image", "video", "embedding", "speech", "transcription", "music", "decision"])("offers a benchmark on a live %s run", (kind) => {
    row(run({ serves: kind }));
    expect(screen.getByRole("button", { name: /Benchmark/ })).toBeInTheDocument();
  });

  it("hides the benchmark and shows the chip on a run nothing measures", () => {
    row(run({ serves: "hologram" }));
    expect(screen.queryByRole("button", { name: /Benchmark/ })).toBeNull();
    expect(screen.getByTestId("serves-chip")).toHaveTextContent("hologram");
    // Stop is still there, the one action, full width.
    expect(screen.getByRole("button", { name: /Stop/ })).toBeInTheDocument();
  });
});

describe("RecipeCard", () => {
  it("chips an embeddings recipe and not a chat one", () => {
    const { rerender } = render(
      <RecipeCard onDeploy={vi.fn()} r={recipe({ serves: "embedding" })} isRunning={false} clusterBlocked={false} onSelect={vi.fn()} />,
    );
    expect(screen.getByTestId("serves-chip")).toHaveTextContent("Embeddings");
    rerender(
      <RecipeCard onDeploy={vi.fn()} r={recipe({ serves: "chat" })} isRunning={false} clusterBlocked={false} onSelect={vi.fn()} />,
    );
    expect(screen.queryByTestId("serves-chip")).toBeNull();
  });
});

describe("BenchmarkLauncher", () => {
  it("says why and will not start against a run nothing measures", () => {
    render(<BenchmarkLauncher run={run({ serves: "hologram" })} onClose={vi.fn()} onStarted={vi.fn()} />);
    expect(screen.getByText(/No benchmark exists yet for what this run serves/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Run$/ })).toBeDisabled();
  });

  it("asks a speech run for a voice and a phrase, and sends only what was typed", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    const user = userEvent.setup();
    render(<BenchmarkLauncher run={run({ serves: "speech" })} onClose={vi.fn()} onStarted={vi.fn()} />);
    expect(screen.getByTestId("benchmark-speech-fields")).toBeInTheDocument();
    expect(screen.queryByText(/context length/i)).toBeNull();
    await user.type(screen.getByLabelText("Voice"), "ryan");
    await user.click(screen.getByRole("button", { name: /^Run$/ }));
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({ voice: "ryan" });
  });

  it("asks a music run for songs, and sends an instrumental as no lyrics", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    const user = userEvent.setup();
    render(<BenchmarkLauncher run={run({ serves: "music" })} onClose={vi.fn()} onStarted={vi.fn()} />);
    expect(screen.getByTestId("benchmark-music-fields")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Song length, seconds"), "20");
    await user.click(screen.getByLabelText("Instrumental, no lyrics"));
    await user.click(screen.getByRole("button", { name: /^Run$/ }));
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({ seconds: 20, lyrics: "" });
  });

  it("asks a decision run which questions and how big a batch, and sends a choice only", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    const user = userEvent.setup();
    render(<BenchmarkLauncher run={run({ serves: "decision" })} onClose={vi.fn()} onStarted={vi.fn()} />);
    expect(screen.getByTestId("benchmark-decision-fields")).toBeInTheDocument();
    expect(screen.queryByText(/context length/i)).toBeNull();
    await user.click(screen.getByRole("button", { name: /^Run$/ }));
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({});
    await user.selectOptions(screen.getByLabelText("Questions"), "ru");
    await user.type(screen.getByLabelText("Questions per batch"), "4");
    await user.click(screen.getByRole("button", { name: /^Run$/ }));
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({ language: "ru", batch_size: 4 });
  });

  it("asks a transcription run which recording and API, and sends a choice only", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    const user = userEvent.setup();
    render(<BenchmarkLauncher run={run({ serves: "transcription" })} onClose={vi.fn()} onStarted={vi.fn()} />);
    await user.click(screen.getByRole("button", { name: /^Run$/ }));
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({});
    await user.selectOptions(screen.getByLabelText("Recording"), "ru");
    await user.selectOptions(screen.getByLabelText("API"), "chat");
    await user.click(screen.getByRole("button", { name: /^Run$/ }));
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({ language: "ru", api: "chat" });
  });

  it("asks an embedding run for requests and texts, not for token metrics", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    render(<BenchmarkLauncher run={run({ serves: "embedding" })} onClose={vi.fn()} onStarted={vi.fn()} />);

    expect(screen.getByTestId("benchmark-embedding-fields")).toBeInTheDocument();
    expect(screen.queryByText("Benchmark types")).toBeNull();
    expect(screen.queryByTestId("benchmark-media-fields")).toBeNull();
    await userEvent.type(screen.getByLabelText("Requests"), "5");
    await userEvent.type(screen.getByLabelText("Texts per request"), "32");
    await userEvent.click(screen.getByRole("button", { name: /^Run$/ }));

    // An empty field is the server's default, so it is not sent.
    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({
      requests: 5,
      batch_size: 32,
    });
  });

  it("asks a picture run for pictures, not for token metrics", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    const onStarted = vi.fn();
    render(<BenchmarkLauncher run={run({ serves: "image" })} onClose={vi.fn()} onStarted={onStarted} />);

    expect(screen.getByTestId("benchmark-media-fields")).toBeInTheDocument();
    expect(screen.queryByText("Benchmark types")).toBeNull();
    expect(screen.queryByLabelText("Clip length, seconds")).toBeNull();
    await userEvent.type(screen.getByLabelText("Pictures"), "5");
    await userEvent.type(screen.getByLabelText("Size"), "512x512");
    await userEvent.type(screen.getByLabelText("Steps"), "4");
    await userEvent.click(screen.getByRole("button", { name: /^Run$/ }));

    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0]).toMatchObject({
      deployment_id: run().id,
      params: { requests: 5, size: "512x512", steps: 4 },
    });
    expect(onStarted).toHaveBeenCalled();
  });

  it("sends nothing a video run was not asked, so the defaults hold", async () => {
    vi.mocked(runBenchmark).mockResolvedValue({} as never);
    render(<BenchmarkLauncher run={run({ serves: "video" })} onClose={vi.fn()} onStarted={vi.fn()} />);

    expect(screen.getByLabelText("Clip length, seconds")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /^Run$/ }));

    expect(vi.mocked(runBenchmark).mock.calls.at(-1)?.[0].params).toEqual({});
  });

  it("does not ask a picture run for llama-benchy", () => {
    const tool = { available: false, reason: "not installed", install: "pip install x" };
    render(
      <BenchmarkLauncher run={run({ serves: "image" })} onClose={vi.fn()} onStarted={vi.fn()} tool={tool} />,
    );
    expect(screen.queryByTestId("benchmarking-missing")).toBeNull();
    expect(screen.getByRole("button", { name: /^Run$/ })).toBeEnabled();
  });
});
