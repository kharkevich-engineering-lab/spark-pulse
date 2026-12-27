/** Benchmarks side by side, against one of them. Better is green and worse is
 *  red whatever the sign of the number; a figure that is neither is not
 *  coloured; and what differed in the settings is said. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import BenchmarkComparePage from "@/pages/BenchmarkComparePage";
import { benchmark } from "@/tests/benchmarkFixtures";
import type { BenchmarkComparison } from "@/lib/types";

vi.mock("@/lib/api", async () => {
  class ApiError extends Error {
    status: number;
    payload: unknown;
    constructor(status: number, message: string, payload: unknown) {
      super(message);
      this.status = status;
      this.payload = payload;
    }
  }
  return { compareRuns: vi.fn(), ApiError };
});
import { ApiError, compareRuns } from "@/lib/api";

function Where() {
  const at = useLocation();
  return <p data-testid="where">{at.pathname + at.search}</p>;
}

function show(search = "?ids=a,b") {
  return render(
    <MemoryRouter initialEntries={[`/benchmarking/compare${search}`]}>
      <Routes>
        <Route path="/benchmarking/compare" element={<><BenchmarkComparePage /><Where /></>} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

const A = benchmark({ benchmark_id: "a", recipe_name: "Qwen3 8B", started_at: "2026-01-02T12:00:00+00:00" });
const B = benchmark({ benchmark_id: "b", recipe_name: "Gemma", started_at: "2026-01-03T12:00:00+00:00" });

const COMPARISON: BenchmarkComparison = {
  kind: "chat",
  base: "a",
  run_ids: ["a", "b"],
  runs: { a: A, b: B },
  groups: [
    {
      group: "speed",
      figures: [
        { key: "single_user_tps", unit: "tok/s", direction: "higher", group: "speed", values: { a: { value: 40, percent: null, verdict: null }, b: { value: 50, percent: 25, verdict: "better" } } },
      ],
    },
    {
      group: "wait",
      figures: [
        // More seconds is worse, so a rise is red.
        { key: "first_token_seconds", unit: "s", direction: "lower", group: "wait", values: { a: { value: 0.4, percent: null, verdict: null }, b: { value: 0.6, percent: 50, verdict: "worse" } } },
      ],
    },
    {
      group: "node",
      figures: [
        { key: "gpu_power_mean_w", unit: "W", direction: "neutral", group: "node", values: { a: { value: 60, percent: null, verdict: null }, b: { value: 70, percent: 16.7, verdict: "neutral" } } },
        { key: "prefill_tps", unit: "tok/s", direction: "higher", group: "speed", values: { a: { value: 2100, percent: null, verdict: null }, b: { value: null, percent: null, verdict: null } } },
      ],
    },
  ],
  settings_diff: [{ key: "users", values: { a: [1], b: [1, 4] } }],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(compareRuns).mockResolvedValue(COMPARISON);
});

describe("BenchmarkComparePage", () => {
  it("names the columns by recipe and day, and groups the figures", async () => {
    show();

    const table = await screen.findByTestId("compare-table");
    expect(within(table).getByRole("link", { name: /Qwen3 8B · Jan 2/ })).toHaveAttribute("href", "/benchmarking/a");
    expect(within(table).getByRole("link", { name: /Gemma · Jan 3/ })).toHaveAttribute("href", "/benchmarking/b");
    expect(within(table).getByText("(base)")).toBeInTheDocument();
    for (const group of ["Speed", "Waiting", "Node"]) expect(within(table).getByText(group)).toBeInTheDocument();
    expect(compareRuns).toHaveBeenCalledWith(["a", "b"], undefined, expect.anything());
  });

  it("draws better in green and worse in red, whichever way the number went, and neutral in neither", async () => {
    show();

    const faster = await screen.findByTestId("delta-single_user_tps-b");
    expect(faster).toHaveTextContent("+25%");
    expect(faster).toHaveClass("text-good");
    const slower = screen.getByTestId("delta-first_token_seconds-b");
    expect(slower).toHaveTextContent("+50%");
    expect(slower).toHaveClass("text-bad");
    expect(slower).toHaveTextContent("worse");
    const power = screen.getByTestId("delta-gpu_power_mean_w-b");
    expect(power).toHaveClass("text-muted");
    expect(power.className).not.toMatch(/text-good|text-bad/);
    expect(screen.queryByTestId("delta-single_user_tps-a")).toBeNull();
  });

  it("says which way is better beside each figure, and a dash for one a run did not measure", async () => {
    show();

    expect(await screen.findByTestId("compare-row-single_user_tps")).toHaveTextContent("Higher is better");
    expect(screen.getByTestId("compare-row-first_token_seconds")).toHaveTextContent("Lower is better");
    expect(screen.getByTestId("compare-row-prefill_tps")).toHaveTextContent("—");
  });

  it("says in words what the benchmarks asked for differently", async () => {
    show();

    const differs = await screen.findByTestId("compare-differs");
    expect(differs).toHaveTextContent("not like for like");
    // Said in column order and without naming the columns when there are two.
    expect(differs).toHaveTextContent("Parallel users: 1 and 1, 4");
    expect(differs).not.toHaveTextContent("Qwen3 8B · Jan 2");
  });

  it("tells two benchmarks of one recipe on one day apart, by engine and then by time", async () => {
    const sg = benchmark({ benchmark_id: "a", recipe_name: "Gemma", started_at: "2026-01-02T12:00:00+00:00", view: { engine: "sglang" } });
    const vl = benchmark({ benchmark_id: "b", recipe_name: "Gemma", started_at: "2026-01-02T12:00:00+00:00", view: { engine: "vllm" } });
    vi.mocked(compareRuns).mockResolvedValue({ ...COMPARISON, runs: { a: sg, b: vl } });
    const { unmount } = show();
    expect(await screen.findByRole("link", { name: /Gemma · Jan 2 · sglang/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Gemma · Jan 2 · vllm/ })).toBeInTheDocument();
    unmount();

    const later = benchmark({ benchmark_id: "b", recipe_name: "Gemma", started_at: "2026-01-02T15:30:00+00:00", view: { engine: "sglang" } });
    vi.mocked(compareRuns).mockResolvedValue({ ...COMPARISON, runs: { a: sg, b: later } });
    show();
    expect(await screen.findAllByRole("link", { name: /Gemma · Jan 2 · sglang · Jan 2/ })).toHaveLength(2);
  });

  it("names the columns in a settings difference only when there are more than two", async () => {
    const c = benchmark({ benchmark_id: "c", recipe_name: "Mistral", started_at: "2026-01-04T12:00:00+00:00" });
    vi.mocked(compareRuns).mockResolvedValue({
      ...COMPARISON,
      run_ids: ["a", "b", "c"],
      runs: { a: A, b: B, c },
      settings_diff: [{ key: "users", values: { a: [1], b: [1, 4], c: [1, 8] } }],
    });
    show("?ids=a,b,c");

    const differs = await screen.findByTestId("compare-differs");
    expect(differs).toHaveTextContent("Qwen3 8B · Jan 2: 1; Gemma · Jan 3: 1, 4; Mistral · Jan 4: 1, 8");
  });

  it("says nothing of settings when they match", async () => {
    vi.mocked(compareRuns).mockResolvedValue({ ...COMPARISON, settings_diff: [] });
    show();

    await screen.findByTestId("compare-table");
    expect(screen.queryByTestId("compare-differs")).toBeNull();
  });

  it("changes the base in the address and asks again", async () => {
    const user = userEvent.setup();
    show();

    await user.selectOptions(await screen.findByRole("combobox"), "b");

    expect(await screen.findByTestId("where")).toHaveTextContent("base=b");
    expect(compareRuns).toHaveBeenLastCalledWith(["a", "b"], "b", expect.anything());
  });

  it("asks for at least two when the address names fewer", async () => {
    show("?ids=a");

    expect(await screen.findByText(/at least two/)).toBeInTheDocument();
    expect(compareRuns).not.toHaveBeenCalled();
  });

  it("refuses benchmarks of different kinds in words, not as an error code", async () => {
    vi.mocked(compareRuns).mockRejectedValue(new ApiError(409, "different kinds of benchmark", null));
    show();

    expect(await screen.findByText(/different kinds of work/)).toBeInTheDocument();
  });

  it("says one that measured nothing leaves nothing to compare", async () => {
    vi.mocked(compareRuns).mockRejectedValue(new ApiError(409, "a benchmark that measured nothing", null));
    show();

    expect(await screen.findByText(/measured nothing, so there is nothing to compare/)).toBeInTheDocument();
  });

  it("says one still measuring and one that failed in their own words", async () => {
    vi.mocked(compareRuns).mockRejectedValue(new ApiError(409, "benchmark b is still measuring, so there is nothing to compare yet", null));
    const first = show();

    expect(await screen.findByText(/still measuring\. Compare them once/)).toBeInTheDocument();
    first.unmount();

    vi.mocked(compareRuns).mockRejectedValue(new ApiError(409, "benchmark b failed, so there is nothing to compare", null));
    show();
    expect(await screen.findByText(/One of these failed/)).toBeInTheDocument();
  });

  it("says a failed read as a failed read", async () => {
    vi.mocked(compareRuns).mockRejectedValue(new Error("offline"));
    show();

    expect(await screen.findByText(/Could not compare these benchmarks: offline/)).toBeInTheDocument();
  });

  it("says when they share no figure", async () => {
    vi.mocked(compareRuns).mockResolvedValue({ ...COMPARISON, groups: [], settings_diff: [] });
    show();

    expect(await screen.findByText(/share no figure/)).toBeInTheDocument();
  });
});
