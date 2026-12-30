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
import { benchmark, measuredNothing } from "@/tests/benchmarkFixtures";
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

  /** The row says the server's headline, with the server's unit. */
  function measuredWith(key: string, unit: string, value: number, kind: string): BenchmarkResult {
    return benchmark({
      view: { kind, headline: { key, value, unit, direction: "higher", group: "speed", beside: [], condition: {} } },
    } as never);
  }

  it("says texts a second on a measured embedding run", () => {
    const measured = measuredWith("texts_per_second", "texts/s", 212.34, "embedding");
    table([run({ status: "running", serves: "embedding" })], new Map([["r1", measured]]));
    expect(screen.getByText("212 texts/s")).toBeInTheDocument();
  });

  /** A picture or clip run was timed, not counted in tokens: the figure says
   *  what one costs, and never borrows the tokens unit. */
  it.each([
    ["image", "s", 2.13, "2.1 s"],
    ["video", "s", 68, "68 s"],
  ])("says seconds for one on a measured %s run", (kind, unit, value, text) => {
    const measured = measuredWith("seconds_per_item", unit, value, kind);
    table([run({ status: "running", serves: kind })], new Map([["r1", measured]]));
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/tok\/s/)).toBeNull();
  });

  it("shows no figure for a benchmark that failed or measured nothing", () => {
    table([run({ status: "running" })], new Map([["r1", measuredNothing()]]));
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

  /** The column shows the phase, so it sorts by it: two runs the store both
   *  calls running are told apart by what the nodes say. */
  it("sorts Phase by the phase shown, not by the stored status", () => {
    table([
      run({ id: "a", name: "Alpha", status: "running", phase: "stopping" }),
      run({ id: "b", name: "Beta", status: "running", phase: "queued" }),
    ] as never);
    fireEvent.click(screen.getByRole("button", { name: "Phase" }));
    expect(screen.getAllByTestId(/^deployment-/).map((r) => r.dataset.testid)).toEqual(["deployment-b", "deployment-a"]);
  });
});

