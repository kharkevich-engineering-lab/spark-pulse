/** The wide runs table drops a column no row has a value for.
 *
 * A finished run was never measured and has no uptime, so the Finished list
 * used to end in two columns of em dashes.
 */

import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { RunsTable } from "@/components/RunsTable";
import { I18nProvider } from "@/lib/i18n";
import type { BenchmarkResult, Deployment } from "@/lib/types";

function run(over: Partial<Deployment> = {}): Deployment {
  return {
    id: "r1",
    recipe_id: "qwen3-8b",
    name: "Qwen3 8B",
    params: {},
    nodes: null,
    status: "stopped",
    pid: null,
    port: 8000,
    created_at: "2026-01-01T00:00:00+00:00",
    started_at: null,
    stopped_at: null,
    error_message: null,
    node_count: 1,
    ...over,
  } as Deployment;
}

function table(runs: Deployment[], benchmarks = new Map<string, BenchmarkResult>()) {
  return render(
    <I18nProvider>
      <MemoryRouter>
        <RunsTable runs={runs} onTeardown={() => {}} benchmarks={benchmarks} pulls={new Map()} />
      </MemoryRouter>
    </I18nProvider>,
  );
}

describe("RunsTable", () => {
  it("leaves out throughput and uptime when no row has either", () => {
    table([run()]);
    expect(screen.queryByRole("columnheader", { name: "Throughput" })).toBeNull();
    expect(screen.queryByRole("columnheader", { name: "Up" })).toBeNull();
    expect(screen.getByRole("columnheader", { name: "Port" })).toBeInTheDocument();
  });

  it("keeps a column as soon as one row has a value for it", () => {
    table([
      run(),
      run({ id: "r2", name: "live one", status: "running", started_at: "2026-01-01T00:00:00+00:00" }),
    ]);
    expect(screen.getByRole("columnheader", { name: "Up" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Throughput" })).toBeNull();
  });

  it("says texts a second on a measured embedding run", () => {
    const measured = {
      benchmark_id: "b1",
      status: "completed",
      results: { kind: "embedding", texts_per_second: 212.34 },
    } as unknown as BenchmarkResult;
    table([run({ status: "running", serves: "embedding" })], new Map([["r1", measured]]));
    expect(screen.getByText("212.3 texts/s")).toBeInTheDocument();
  });

  /** A picture or clip run was timed, not counted in tokens: the figure says
   *  what one costs, and never borrows the tokens unit. */
  it.each([
    ["image", "2.1 s / picture"],
    ["video", "68.0 s / clip"],
  ])("says seconds for one on a measured %s run", (kind, text) => {
    const measured = {
      benchmark_id: "b1",
      status: "completed",
      results: { kind, seconds_per_item: kind === "image" ? 2.13 : 68 },
    } as unknown as BenchmarkResult;
    table([run({ status: "running", serves: kind })], new Map([["r1", measured]]));
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/tok\/s/)).toBeNull();
  });

  it("sorts by a column on a click on its title, the run without a port last", () => {
    table([
      run({ id: "a", name: "Alpha", port: 9000 }),
      run({ id: "b", name: "Beta", port: null as unknown as number }),
      run({ id: "c", name: "Gamma", port: 8000 }),
    ]);
    const ids = () => screen.getAllByTestId(/^deployment-/).map((r) => r.dataset.testid);
    const port = screen.getByRole("button", { name: "Port" });
    fireEvent.click(port);
    expect(ids()).toEqual(["deployment-c", "deployment-a", "deployment-b"]);
    fireEvent.click(port);
    expect(ids()).toEqual(["deployment-a", "deployment-c", "deployment-b"]);
    expect(screen.getByRole("columnheader", { name: "Port" })).toHaveAttribute("aria-sort", "descending");
  });
});

