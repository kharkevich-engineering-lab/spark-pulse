/** One benchmark: the sentence, the figures with what they mean, the charts,
 *  every test, and what to do next. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import BenchmarkDetailPage from "@/pages/BenchmarkDetailPage";
import { MEASURED_VIEW, benchmark, failed, measuredNothing, measuring } from "@/tests/benchmarkFixtures";

vi.mock("@/lib/api", () => ({
  fetchBenchmark: vi.fn(),
  fetchBenchmarks: vi.fn(),
  runBenchmark: vi.fn(),
  deleteBenchmark: vi.fn(),
  fetchDeployments: vi.fn(),
  connectLogStream: vi.fn(() => () => {}),
}));
import { deleteBenchmark, fetchBenchmark, fetchBenchmarks, fetchDeployments, runBenchmark } from "@/lib/api";

function Where() {
  const at = useLocation();
  return <p data-testid="where">{at.pathname + at.search}</p>;
}

function show(id = "b1") {
  return render(
    <MemoryRouter initialEntries={[`/benchmarking/${id}`]}>
      <Routes>
        <Route path="/benchmarking/compare" element={<Where />} />
        <Route path="/benchmarking/:id" element={<BenchmarkDetailPage />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

const FULL = benchmark({
  params: { pp: [512], tg: [128], depth: [0], concurrency: [1, 4], runs: 2 },
  results: { kind: "chat", engine: "vllm", node_count: 1, token_counting: "usage", tool: "llama-benchy" },
  view: {
    change: { previous_id: "prev", previous_at: "2026-01-01T00:00:00+00:00", key: "single_user_tps", group: "speed", percent: 8, verdict: "better" },
    figures: [
      ...MEASURED_VIEW.figures,
      { key: "peak_tps", value: 60, unit: "tok/s", direction: "higher", group: "speed" },
      { key: "ttft_p95", value: 0.9, unit: "s", direction: "lower", group: "wait" },
    ],
    settings: { users: [1, 4], context_tokens: [512], reply_tokens: [128], stream: true },
    series: {
      by_users: [
        { users: 1, total_tps: 45, per_user_tps: 45 },
        { users: 4, total_tps: 120, per_user_tps: 30 },
      ],
      by_context: [
        { context_tokens: 512, first_token_seconds: 0.4 },
        { context_tokens: 4096, first_token_seconds: 1.8 },
      ],
    },
    tests: [
      { users: 1, context_tokens: 512, reply_tokens: 128, prefill_tps: 2100, total_tps: 45, peak_tps: 50, first_token_seconds: 0.4 },
      { users: 4, context_tokens: 512, reply_tokens: null, prefill_tps: null, total_tps: null, peak_tps: null, first_token_seconds: null },
    ],
  },
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchBenchmark).mockResolvedValue(FULL);
  vi.mocked(fetchBenchmarks).mockResolvedValue([FULL]);
  vi.mocked(fetchDeployments).mockResolvedValue([{ id: "solo", status: "running", serves: "chat" }] as never);
});

describe("BenchmarkDetailPage", () => {
  it("opens on one plain sentence and the change against the previous benchmark", async () => {
    show();

    const sentence = await screen.findByTestId("benchmark-sentence");
    expect(sentence).toHaveTextContent("45.2 tok/s for one user · first word in 0.4 s");
    // The change is the second thing said, directly under the sentence.
    const change = screen.getByTestId("benchmark-change");
    expect(sentence.nextElementSibling).toBe(change);
    expect(within(change).getByText(/8% faster/)).toHaveClass("text-good");
    expect(screen.getByRole("heading", { name: "Qwen3 8B" })).toBeInTheDocument();
  });

  it("gives each headline figure its meaning and which way is better", async () => {
    show();

    const figures = await screen.findByTestId("benchmark-figures");
    const speed = within(figures).getByTestId("figure-single_user_tps");
    expect(speed).toHaveTextContent("45.2 tok/s");
    expect(speed).toHaveTextContent("Higher is better");
    expect(within(figures).getByTestId("figure-first_token_seconds")).toHaveTextContent("Lower is better");
    // The total speed says at how many users it was reached.
    expect(within(figures).getByTestId("figure-best_total_tps")).toHaveTextContent("4 users");
    // What the GPU drew is not a headline: it is under the node's own section.
    expect(within(figures).queryByTestId("figure-gpu_power_mean_w")).toBeNull();
    expect(screen.getByText("61.5 W")).toBeInTheDocument();
    // Four cards at most; the rest are a list below.
    expect(within(figures).queryByTestId("figure-peak_tps")).toBeNull();
    expect(screen.getByText(/60 tok\/s · Higher is better/)).toBeInTheDocument();
  });

  it("draws speed against users and the first word against context, and every test", async () => {
    show();

    expect(await screen.findByTestId("chart-users")).toBeInTheDocument();
    expect(screen.getByTestId("chart-context")).toBeInTheDocument();
    const table = screen.getByTestId("benchmark-tests");
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    // A test that returned nothing is a dash, never a zero.
    expect(within(table).getAllByText("—").length).toBeGreaterThanOrEqual(5);
  });

  it("lists the settings used and how tokens were counted", async () => {
    show();

    await screen.findByTestId("benchmark-sentence");
    expect(screen.getAllByText("512").length).toBeGreaterThan(0);
    expect(screen.getByText("1, 4")).toBeInTheDocument();
    expect(screen.getByText("Yes")).toBeInTheDocument();
    expect(screen.getByText("The engine's usage count")).toBeInTheDocument();
  });

  it("names the item of the energy figure by the kind, and a chat's is the whole benchmark", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(
      benchmark({
        view: {
          kind: "image",
          figures: [...MEASURED_VIEW.figures, { key: "gpu_energy_wh_per_item", value: 0.038, unit: "Wh", direction: "lower", group: "node" }],
        },
      }),
    );
    const { unmount } = show();
    expect(await screen.findByText("Energy a picture")).toBeInTheDocument();
    unmount();
    vi.mocked(fetchBenchmark).mockResolvedValue(
      benchmark({
        view: { figures: [...MEASURED_VIEW.figures, { key: "gpu_energy_wh_per_item", value: 2, unit: "Wh", direction: "lower", group: "node" }] },
      }),
    );
    show();
    expect(await screen.findByText("Energy, whole benchmark")).toBeInTheDocument();
  });

  it("puts what the node did beside the settings, and keeps a phone's test table to the columns that answer", async () => {
    show();

    await screen.findByText("What the node did");
    const row = screen.getByText("What the node did").closest("[class*='grid']");
    expect(row).toContainElement(screen.getByText("Settings used"));
    const table = screen.getByTestId("benchmark-tests");
    // Speed and the first word come straight after users and the prompt;
    // the rest give way under 600px, so nothing needs a sideways scroll.
    const heads = within(table).getAllByRole("columnheader");
    expect(heads.map((h) => h.textContent?.toLowerCase())).toEqual([
      expect.stringContaining("users"),
      expect.stringContaining("prompt"),
      expect.stringContaining("speed"),
      expect.stringContaining("first"),
      expect.stringContaining("reply"),
      expect.stringContaining("reading"),
      expect.stringContaining("peak"),
    ]);
    expect(heads.slice(0, 4).every((h) => !h.className.includes("max-[599px]:hidden"))).toBe(true);
    expect(heads.slice(4).every((h) => h.className.includes("max-[599px]:hidden"))).toBe(true);
  });

  it("writes the table's numbers with separators and two digits for a wait", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(
      benchmark({
        view: {
          tests: [{ users: 1, context_tokens: 16896, reply_tokens: 128, prefill_tps: 3794, total_tps: 45.2, peak_tps: 50, first_token_seconds: 0.177 }],
        },
      }),
    );
    show();

    const table = await screen.findByTestId("benchmark-tests");
    expect(table).toHaveTextContent("16,896");
    expect(table).toHaveTextContent("3,794");
    expect(table).toHaveTextContent("0.18");
    expect(table).not.toHaveTextContent("0.177");
  });

  it("lets a single chart take the whole card", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(benchmark({ view: { series: { by_users: FULL.view.series!.by_users } } }));
    show();

    const charts = await screen.findByTestId("benchmark-charts");
    expect(charts.className).not.toContain("grid-cols-2");
    expect(within(charts).getByTestId("chart-users")).toBeInTheDocument();
  });

  it("links to the previous benchmark and the run", async () => {
    show();

    const change = await screen.findByTestId("benchmark-change");
    expect(within(change).getByRole("link")).toHaveAttribute("href", "/benchmarking/prev");
    expect(screen.getByRole("link", { name: "Open the run" })).toHaveAttribute("href", "/jobs/solo");
  });

  it("says nothing to compare with when there is no previous one", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(benchmark({ view: { change: null } }));
    show();

    expect(await screen.findByText(/No earlier benchmark/)).toBeInTheDocument();
  });

  it("says the change was inside the noise without a verdict word", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(
      benchmark({ view: { change: { previous_id: "prev", previous_at: "2026-01-01T00:00:00+00:00", key: "k", group: "speed", percent: 0.5, verdict: "same" } } }),
    );
    show();

    expect(await screen.findByTestId("benchmark-change")).toHaveTextContent("about the same");
  });

  it("offers a comparison with another benchmark of the same kind", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      FULL,
      benchmark({ benchmark_id: "other", recipe_name: "Gemma" }),
      benchmark({ benchmark_id: "img", recipe_name: "Flux", view: { kind: "image" } }),
    ]);
    show();

    const pick = await screen.findByRole("combobox", { name: "Compare with" });
    expect(within(pick).queryByText(/Flux/)).toBeNull();
    await user.selectOptions(pick, "other");

    expect(await screen.findByTestId("where")).toHaveTextContent("/benchmarking/compare?ids=b1,other");
  });

  it("keeps the raw report one click away", async () => {
    show();

    const raw = await screen.findByTestId("benchmark-raw");
    expect(raw).toHaveTextContent("token_counting");
  });

  it("runs again with the same settings and opens the new one", async () => {
    const user = userEvent.setup();
    vi.mocked(runBenchmark).mockResolvedValue(benchmark({ benchmark_id: "again" }));
    show();

    await user.click(await screen.findByRole("button", { name: "Run again" }));

    await waitFor(() =>
      expect(runBenchmark).toHaveBeenCalledWith({
        deployment_id: "solo",
        recipe_id: "qwen3-8b",
        recipe_name: "Qwen3 8B",
        params: FULL.params,
      }),
    );
    // The address it opened is the new benchmark's own page.
    await waitFor(() => expect(fetchBenchmark).toHaveBeenCalledWith("again", expect.anything()));
  });

  it.each([
    ["is gone", []],
    ["has stopped", [{ id: "solo", status: "stopped", serves: "chat" }]],
  ])("does not offer to run again when the run %s, and says why", async (_when, runs) => {
    vi.mocked(fetchDeployments).mockResolvedValue(runs as never);
    show();

    expect(await screen.findByTestId("run-again-reason")).toHaveTextContent("is not serving now");
    expect(screen.getByRole("button", { name: "Run again" })).toBeDisabled();
    expect(screen.getByRole("link", { name: "Benchmark another run" })).toHaveAttribute("href", "/benchmarking");
  });

  it("still offers it when the runs could not be read", async () => {
    vi.mocked(fetchDeployments).mockRejectedValue(new Error("down"));
    show();

    expect(await screen.findByRole("button", { name: "Run again" })).toBeEnabled();
    expect(screen.queryByTestId("run-again-reason")).toBeNull();
  });

  it("says why it could not run again and stays", async () => {
    const user = userEvent.setup();
    vi.mocked(runBenchmark).mockRejectedValue(new Error("the run is gone"));
    show();

    await user.click(await screen.findByRole("button", { name: "Run again" }));

    expect(await screen.findByText("the run is gone")).toBeInTheDocument();
  });

  it("asks before it deletes, and goes back to the list after", async () => {
    const user = userEvent.setup();
    vi.mocked(deleteBenchmark).mockResolvedValue(undefined as never);
    show();

    await user.click(await screen.findByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Qwen3 8B");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(deleteBenchmark).toHaveBeenCalledWith("b1"));
    expect(await screen.findByTestId("where")).toHaveTextContent("/benchmarking");
  });

  it("keeps the page and says so when a delete fails, and when the dialog is cancelled", async () => {
    const user = userEvent.setup();
    vi.mocked(deleteBenchmark).mockRejectedValue(new Error("locked"));
    show();

    await user.click(await screen.findByRole("button", { name: "Delete" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(deleteBenchmark).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    expect(await screen.findByText("locked")).toBeInTheDocument();
  });

  it("shows the engine's reason on a failed benchmark, and no figures", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(failed("HTTP 400: return_token_ids"));
    show();

    expect(await screen.findByText("It failed: HTTP 400: return_token_ids")).toBeInTheDocument();
    expect(screen.queryByTestId("benchmark-figures")).toBeNull();
    expect(screen.queryByTestId("benchmark-sentence")).toBeNull();
  });

  it("says a failed benchmark with no reason has none", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(failed("", { view: { reason: null } }));
    show();

    expect(await screen.findByText("Failed")).toBeInTheDocument();
  });

  it("says a benchmark that measured nothing is not a result", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(measuredNothing());
    show();

    expect(await screen.findByTestId("benchmark-nothing")).toHaveTextContent("measured nothing");
  });

  it("shows how far a running one is, locks the buttons and reads it again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(fetchBenchmark).mockResolvedValue(measuring());
      show();

      const bar = await screen.findByTestId("benchmark-measuring");
      expect(bar).toHaveTextContent("Measuring, 33%");
      expect(screen.getByRole("button", { name: "Run again" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();

      vi.mocked(fetchBenchmark).mockResolvedValue(FULL);
      await vi.advanceTimersByTimeAsync(3100);
      expect(await screen.findByTestId("benchmark-sentence")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says measuring plainly when it does not know the total", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(measuring({ view: { progress: null } }));
    show();

    const bar = await screen.findByTestId("benchmark-measuring");
    expect(bar).toHaveTextContent("Measuring");
    expect(within(bar).queryByRole("progressbar")).toBeNull();
  });

  it("says when the benchmark is not there, with a way back", async () => {
    vi.mocked(fetchBenchmark).mockRejectedValue(new Error("not found"));
    show("gone");

    expect(await screen.findByText(/not found/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Benchmarks/ })).toHaveAttribute("href", "/benchmarking");
  });

  it("draws no chart for one that has no curve, and no table without tests", async () => {
    vi.mocked(fetchBenchmark).mockResolvedValue(benchmark({ view: { series: {}, tests: [], settings: {} } }));
    show();

    await screen.findByTestId("benchmark-sentence");
    expect(screen.queryByTestId("benchmark-charts")).toBeNull();
    expect(screen.queryByTestId("benchmark-tests")).toBeNull();
  });
});
