/** Benchmarks: how fast is each model here?
 *
 * One row per benchmark, saying what was measured, the result in words and how
 * it moved; a running one shows how far it is, a failed one says why, and one
 * that measured nothing says so. A row is a link to the benchmark's own page.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import BenchmarksPage, { latestPerModel } from "@/pages/BenchmarksPage";
import { benchmark, failed, measuredNothing, measuring } from "@/tests/benchmarkFixtures";
import type { Deployment } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchBenchmarks: vi.fn(),
  fetchDeployments: vi.fn(() => Promise.resolve([])),
  runBenchmark: vi.fn(),
  connectLogStream: vi.fn(() => () => {}),
}));

const appConfig = vi.hoisted(() => ({ benchmarking_enabled: true }) as { benchmarking_enabled: boolean });
vi.mock("@/lib/config", () => ({ useConfig: () => ({ config: appConfig, configLoaded: true }) }));

import { fetchBenchmarks, fetchDeployments, runBenchmark } from "@/lib/api";

function Where() {
  const at = useLocation();
  return <p data-testid="where">{at.pathname + at.search}</p>;
}

function show() {
  return render(
    <MemoryRouter initialEntries={["/benchmarking"]}>
      <Routes>
        <Route path="/benchmarking" element={<BenchmarksPage />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

function live(over: Partial<Deployment> = {}): Deployment {
  return {
    id: "run1",
    recipe_id: "qwen3-8b",
    name: "Qwen3 8B",
    params: { max_model_len: 32768 },
    nodes: null,
    status: "running",
    pid: null,
    port: 8000,
    created_at: "2026-01-01T00:00:00+00:00",
    started_at: null,
    stopped_at: null,
    error_message: null,
    node_count: 1,
    serves: "chat",
    ...over,
  } as Deployment;
}

const FASTER = benchmark({
  benchmark_id: "new",
  started_at: "2026-01-05T00:00:00+00:00",
  view: { change: { previous_id: "old", previous_at: "2026-01-02T00:00:00+00:00", key: "single_user_tps", group: "speed", percent: 8, verdict: "better" } },
});
const OLD = benchmark({ benchmark_id: "old", started_at: "2026-01-02T00:00:00+00:00" });

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchDeployments).mockResolvedValue([]);
  vi.mocked(fetchBenchmarks).mockResolvedValue([FASTER, OLD]);
});

describe("BenchmarksPage", () => {
  it("says the result in words, with the change against the previous one in green", async () => {
    show();

    const row = await screen.findByTestId("benchmark-new");
    expect(row).toHaveTextContent("Qwen3 8B");
    expect(row).toHaveTextContent("vllm · 1 node");
    expect(row).toHaveTextContent("45.2 tok/s for one user · first word in 0.4 s");
    expect(within(row).getByText("8% faster")).toHaveClass("text-good");
    expect(screen.getByRole("heading", { name: "Benchmarks" })).toBeInTheDocument();
  });

  it("colours a change that is worse red, whatever the sign of the number", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      benchmark({
        view: { change: { previous_id: "old", previous_at: "2026-01-02T00:00:00+00:00", key: "first_token_seconds", group: "wait", percent: 30, verdict: "worse" } },
      }),
    ]);
    show();

    expect(await screen.findByText("30% slower")).toHaveClass("text-bad");
  });

  it("opens the benchmark's own page from the whole row", async () => {
    const user = userEvent.setup();
    show();

    await user.click(within(await screen.findByTestId("benchmark-new")).getByRole("link"));

    expect(await screen.findByTestId("where")).toHaveTextContent("/benchmarking/new");
  });

  it("shows how far a running benchmark is, says why a failed one failed and marks one that measured nothing", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      measuring({ benchmark_id: "m" }),
      failed("HTTP 400: return_token_ids", { benchmark_id: "f" }),
      failed("", { benchmark_id: "f2", view: { reason: null } }),
      measuredNothing({ benchmark_id: "n" }),
    ]);
    show();

    const running = await screen.findByTestId("benchmark-m");
    expect(running).toHaveTextContent("Measuring, 33%");
    expect(within(running).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "33");
    expect(screen.getByTestId("benchmark-f")).toHaveTextContent("Failed: HTTP 400: return_token_ids");
    expect(screen.getByTestId("benchmark-f2")).toHaveTextContent("Failed");
    expect(screen.getByTestId("benchmark-n")).toHaveTextContent("Measured nothing");
  });

  it("says measuring without a percent when the total is not known", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([measuring({ view: { progress: null } })]);
    show();

    const row = await screen.findByTestId("benchmark-b1");
    expect(row).toHaveTextContent("Measuring");
    expect(within(row).queryByRole("progressbar")).toBeNull();
  });

  it("reads the list again while one is measuring, and stops when none is", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(fetchBenchmarks).mockResolvedValue([measuring()]);
      show();
      await screen.findByTestId("benchmark-b1");
      const reads = vi.mocked(fetchBenchmarks).mock.calls.length;
      vi.mocked(fetchBenchmarks).mockResolvedValue([benchmark()]);
      await vi.advanceTimersByTimeAsync(3100);
      await waitFor(() => expect(vi.mocked(fetchBenchmarks).mock.calls.length).toBeGreaterThan(reads));
      await screen.findByText("45.2 tok/s for one user", { exact: false });
      const settled = vi.mocked(fetchBenchmarks).mock.calls.length;
      await vi.advanceTimersByTimeAsync(7000);
      expect(vi.mocked(fetchBenchmarks).mock.calls.length).toBe(settled);
    } finally {
      vi.useRealTimers();
    }
  });

  it("offers a kind filter only when there is more than one kind", async () => {
    show();
    await screen.findByTestId("benchmark-new");
    expect(screen.queryByRole("tab", { name: /^Pictures/ })).toBeNull();
  });

  it("filters by kind, and says when nothing matches", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      FASTER,
      benchmark({ benchmark_id: "img", recipe_name: "Flux", view: { kind: "image" } }),
    ]);
    show();

    await user.click(await screen.findByRole("tab", { name: /^Pictures/ }));
    expect(screen.queryByTestId("benchmark-new")).toBeNull();
    expect(screen.getByTestId("benchmark-img")).toBeInTheDocument();

    await user.type(screen.getByRole("searchbox"), "zzz");
    expect(await screen.findByText("No benchmark matches")).toBeInTheDocument();
  });

  it("searches by recipe, engine and model", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      FASTER,
      benchmark({ benchmark_id: "other", recipe_id: "gemma", recipe_name: "Gemma", view: { engine: "sglang", model: "google/gemma" } }),
    ]);
    show();

    await user.type(await screen.findByRole("searchbox"), "sglang");
    expect(screen.queryByTestId("benchmark-new")).toBeNull();
    expect(screen.getByTestId("benchmark-other")).toBeInTheDocument();
  });

  it("shows only the newest benchmark of each model on request", async () => {
    const user = userEvent.setup();
    show();

    await user.click(await screen.findByRole("tab", { name: "Latest per model" }));
    expect(screen.getByTestId("benchmark-new")).toBeInTheDocument();
    expect(screen.queryByTestId("benchmark-old")).toBeNull();
  });

  it("keeps the latest filter out of the way when no model has been measured twice", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([FASTER]);
    show();
    await screen.findByTestId("benchmark-new");
    expect(screen.queryByRole("tab", { name: "Latest per model" })).toBeNull();
  });

  it("explains an empty page and offers the way to a first benchmark", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([]);
    show();

    expect(await screen.findByText("No benchmarks yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New benchmark" })).toBeInTheDocument();
  });

  it("says a read failed rather than showing an empty list", async () => {
    vi.mocked(fetchBenchmarks).mockRejectedValue(new Error("boom"));
    show();

    expect(await screen.findByText(/boom/)).toBeInTheDocument();
  });
});

describe("compare selection", () => {
  it("opens the compare page with the ticked benchmarks in the address", async () => {
    const user = userEvent.setup();
    show();

    const boxes = await screen.findAllByRole("checkbox", { name: "Select Qwen3 8B to compare" });
    await user.click(boxes[0]);
    expect(screen.getByRole("button", { name: "Compare 1" })).toBeDisabled();
    await user.click(boxes[1]);
    await user.click(screen.getByRole("button", { name: "Compare 2" }));

    expect(await screen.findByTestId("where")).toHaveTextContent("/benchmarking/compare?ids=new,old");
  });

  it("leaves out a ticked benchmark that has since been deleted", async () => {
    const user = userEvent.setup();
    const third = benchmark({ benchmark_id: "third", started_at: "2026-01-01T00:00:00+00:00" });
    const running = measuring({ benchmark_id: "busy", recipe_name: "Busy" });
    vi.mocked(fetchBenchmarks).mockResolvedValue([FASTER, OLD, third, running]);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      show();
      const boxes = await screen.findAllByRole("checkbox", { name: "Select Qwen3 8B to compare" });
      for (const box of boxes) await user.click(box);
      expect(screen.getByRole("button", { name: "Compare 3" })).toBeEnabled();
      vi.mocked(fetchBenchmarks).mockResolvedValue([FASTER, third]);
      await vi.advanceTimersByTimeAsync(10_000);
      await user.click(await screen.findByRole("button", { name: "Compare 2" }));
    } finally {
      vi.useRealTimers();
    }
    expect(await screen.findByTestId("where")).toHaveTextContent("/benchmarking/compare?ids=new,third");
  });

  it("refuses to compare different kinds, in words", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      FASTER,
      benchmark({ benchmark_id: "img", recipe_name: "Flux", view: { kind: "image" } }),
    ]);
    show();

    await user.click(await screen.findByRole("checkbox", { name: "Select Qwen3 8B to compare" }));
    await user.click(screen.getByRole("checkbox", { name: "Select Flux to compare" }));

    expect(screen.getByTestId("compare-bar")).toHaveTextContent("different kinds of work");
    await user.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(screen.queryByTestId("compare-bar")).toBeNull();
  });
});

describe("a new benchmark", () => {
  it("picks a live run, then asks what to measure, and opens the benchmark it started", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchDeployments).mockResolvedValue([live()]);
    vi.mocked(runBenchmark).mockResolvedValue(benchmark({ benchmark_id: "started" }));
    show();

    await user.click(await screen.findByRole("button", { name: "New benchmark" }));
    const pick = await screen.findByRole("dialog");
    await user.click(within(pick).getByRole("button", { name: "Continue" }));
    await user.click(await screen.findByRole("button", { name: "Run" }));

    await waitFor(() => expect(runBenchmark).toHaveBeenCalledWith(expect.objectContaining({ deployment_id: "run1" })));
    expect(await screen.findByTestId("where")).toHaveTextContent("/benchmarking/started");
  });

  it("says when no run is live, and does not offer to continue", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchDeployments).mockResolvedValue([live({ status: "stopped" }), live({ id: "emb", serves: "unknown-kind" })]);
    show();

    await user.click(await screen.findByRole("button", { name: "New benchmark" }));
    const pick = await screen.findByRole("dialog");
    expect(within(pick).getByTestId("pick-run-none")).toBeInTheDocument();
    expect(within(pick).getByRole("button", { name: "Continue" })).toBeDisabled();
    await user.click(within(pick).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("lets the operator choose among several live runs", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchDeployments).mockResolvedValue([live(), live({ id: "run2", name: "Second", engine: "sglang" } as never)]);
    vi.mocked(runBenchmark).mockResolvedValue(benchmark({ benchmark_id: "started" }));
    show();

    await user.click(await screen.findByRole("button", { name: "New benchmark" }));
    await user.selectOptions(await screen.findByRole("combobox"), "run2");
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(await screen.findByRole("button", { name: "Run" }));

    await waitFor(() => expect(runBenchmark).toHaveBeenCalledWith(expect.objectContaining({ deployment_id: "run2" })));
  });
});

describe("latestPerModel", () => {
  it("keeps the first of each recipe and engine, and none that measured nothing", () => {
    const a = benchmark({ benchmark_id: "a" });
    const b = benchmark({ benchmark_id: "b" });
    const c = benchmark({ benchmark_id: "c", view: { engine: "sglang" } });
    const none = measuredNothing({ benchmark_id: "n", recipe_id: "other" });
    expect(latestPerModel([a, b, c, none]).map((x) => x.benchmark_id)).toEqual(["a", "c"]);
  });
});
