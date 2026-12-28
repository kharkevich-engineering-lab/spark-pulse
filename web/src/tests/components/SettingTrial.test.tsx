import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import SettingTrial from "@/components/nodes/SettingTrial";
import { applySettingTrial, cancelSettingTrial, stopRestoringSettingTrial, fetchTrialRuns, fetchTrials, keepSettingTrial, startSettingTrial, undoSettingTrial } from "@/lib/api";
import type { SettingTrial as Trial } from "@/lib/types";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<object>()),
  fetchTrialRuns: vi.fn(),
  fetchTrials: vi.fn(),
  startSettingTrial: vi.fn(),
  keepSettingTrial: vi.fn(),
  applySettingTrial: vi.fn(),
  stopRestoringSettingTrial: vi.fn(),
  cancelSettingTrial: vi.fn(),
  undoSettingTrial: vi.fn(),
}));

const metric = (a: number, b: number, measurable: boolean, percent: number | null = null) => ({
  a,
  b,
  change: b - a,
  percent,
  spread: 1,
  interval: [b - a - 1, b - a + 1] as [number, number],
  measurable,
  detectable_percent: 3.3,
});

const verdict = (call: "faster" | "slower" | "none" | "unknown" | "traffic", metrics = {}, over = {}) => ({
  call,
  measurable: call === "faster" || call === "slower",
  metrics,
  traffic_checked: true,
  temperature_indicative: true,
  ...over,
});

const trial = (over: Partial<Trial> = {}): Trial => ({
  id: "t1",
  status: "completed",
  setting: "gpu_clock_limit",
  node_id: "n",
  deployment_id: "d1",
  recipe_name: "Qwen",
  nodes: [{ node_id: "n", name: "spark-01", original: 0, applied: 2200 }],
  value: 2200,
  step: 4,
  plan: ["W", "A", "B", "B", "A", "B", "A", "A", "B"],
  legs: ["b0", "b1", "b2", "b3"].map((id, i) => ({
    label: (["W", "A", "B", "B"] as const)[i],
    voided: i === 3,
    traffic: "quiet" as const,
    value: i > 1 ? 2200 : 0,
    benchmark_id: id,
    tokens_per_second: 30,
    temperature_c: 50,
    power_w: 60,
  })),
  verdict: null,
  message: "",
  restored: true,
  restore_owed: [],
  restore_why: {},
  notes: [],
  kept: false,
  applied_anyway: false,
  undone: false,
  ...over,
});

const run = (id = "d1", name = "Qwen", nodes = ["spark-01"], minutes = 12) => ({ deployment_id: id, name, recipe_id: "q", nodes, minutes });
const runs = (list = [run()]) => vi.mocked(fetchTrialRuns).mockResolvedValue({ runs: list });
const seen = (...list: Trial[]) => vi.mocked(fetchTrials).mockResolvedValue({ trials: list });

function show(props: Partial<React.ComponentProps<typeof SettingTrial>> = {}) {
  return render(
    <MemoryRouter>
      <SettingTrial nodeId="n" limit={0} tryMhz={2200} {...props} />
    </MemoryRouter>,
  );
}

describe("SettingTrial", () => {
  beforeEach(() => {
    vi.mocked(startSettingTrial).mockReset();
    vi.mocked(keepSettingTrial).mockReset();
    vi.mocked(cancelSettingTrial).mockReset();
    vi.mocked(undoSettingTrial).mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it("says how long it takes and that real users will notice, and starts only on a click", async () => {
    runs();
    seen();
    vi.mocked(startSettingTrial).mockResolvedValue(trial({ status: "running", step: 0 }));
    show();
    const button = await screen.findByRole("button", { name: "Measure 2,200 MHz against now (about 12 min)" });
    expect(screen.getByText("Real users of this run will notice.")).toBeInTheDocument();
    expect(startSettingTrial).not.toHaveBeenCalled();
    await userEvent.click(button);
    expect(startSettingTrial).toHaveBeenCalledWith("n", "d1", 2200);
  });

  it("measures nothing when no run is serving, and starts none", async () => {
    runs([]);
    seen();
    show();
    expect(await screen.findByText(/needs a chat run already serving/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Measure/ })).toBeNull();
  });

  it("lets the person pick the run when several serve", async () => {
    runs([run(), run("d2", "Gemma", ["spark-01", "spark-02"], 20)]);
    seen();
    vi.mocked(startSettingTrial).mockResolvedValue(trial({ status: "running" }));
    show();
    await userEvent.selectOptions(await screen.findByLabelText("Run to measure"), "d2");
    // The estimate is the chosen run's own, and every node of it is named.
    expect(screen.getByRole("button", { name: "Measure 2,200 MHz against now (about 20 min)" })).toBeInTheDocument();
    expect(screen.getByText("Changes spark-01, spark-02, all of them.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Measure 2,200 MHz/ }));
    expect(startSettingTrial).toHaveBeenCalledWith("n", "d2", 2200);
  });

  it("shows the step while it runs, polls, and cancels", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    runs();
    seen(trial({ status: "running", step: 1, verdict: null }));
    vi.mocked(cancelSettingTrial).mockResolvedValue(trial({ status: "cancelled" }));
    show();
    expect(await screen.findByRole("status")).toHaveTextContent("Measuring Qwen: step 2 of 9");
    const before = vi.mocked(fetchTrials).mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5200);
    });
    expect(vi.mocked(fetchTrials).mock.calls.length).toBeGreaterThan(before);
    seen(trial({ status: "cancelled", restored: true }));
    await userEvent.click(screen.getByRole("button", { name: "Cancel and put it back" }));
    expect(cancelSettingTrial).toHaveBeenCalledWith("t1");
    expect(await screen.findByText(/Cancelled\. The setting was put back as it was\./)).toBeInTheDocument();
  });

  it("says in one sentence what changed, offers keep or undo, and links the four benchmarks", async () => {
    runs();
    seen(
      trial({
        verdict: verdict("slower", { speed: metric(30, 28.8, true, -4), temperature: metric(60, 48, true), power: metric(80, 51, true, -36.3) }),
      }),
    );
    vi.mocked(undoSettingTrial).mockResolvedValue(trial({ undone: true }));
    const changed = vi.fn();
    show({ onChanged: changed });
    const answer = await screen.findByTestId("setting-trial-answer");
    expect(answer).toHaveTextContent("At 2,200 MHz on spark-01: speed \u22124.0% (between \u22127.3% and \u22120.7%), \u221212.0 °C (indicative: the GPU needs longer to settle), \u221236.3% power.");
    // The warm-up and the spoiled leg are not compared.
    expect(screen.getByRole("link", { name: "Compare the legs" })).toHaveAttribute(
      "href",
      "/benchmarking/compare?ids=b1,b2&base=b1",
    );
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(undoSettingTrial).toHaveBeenCalledWith("t1");
    expect(changed).toHaveBeenCalled();
  });

  it("says no measurable difference when everything is inside the spread, and keep dismisses it", async () => {
    runs();
    seen(trial({ verdict: verdict("none", { speed: metric(30, 29.9, false) }, { traffic_checked: false }) }));
    show();
    expect(await screen.findByText("No measurable difference in speed at 2,200 MHz on spark-01; a change of 3.3% would have shown.")).toBeInTheDocument();
    expect(screen.getByText("Other traffic on the engine could not be checked.")).toBeInTheDocument();
    vi.mocked(keepSettingTrial).mockResolvedValue(trial({ kept: true }));
    seen(trial({ kept: true }));
    await userEvent.click(screen.getByRole("button", { name: "Keep 2,200 MHz" }));
    // Stored on the server, so another browser does not show it again.
    expect(keepSettingTrial).toHaveBeenCalledWith("t1");
    await waitFor(() => expect(screen.queryByTestId("setting-trial-answer")).toBeNull());
  });

  it("says a failed or interrupted trial put the setting back, or that it could not", async () => {
    runs();
    seen(trial({ status: "error", message: "leg B failed: the engine refused", restored: true }));
    const first = show();
    expect(await screen.findByTestId("setting-trial-answer")).toHaveTextContent(
      "It failed. leg B failed: the engine refused. The setting was put back as it was.",
    );
    first.unmount();
    seen(trial({ status: "interrupted", restored: false, restore_owed: ["n"] }));
    show();
    await waitFor(() =>
      expect(screen.getByTestId("setting-trial-answer")).toHaveTextContent(
        "The control plane stopped while it measured. A node could not be put back yet; it is tried again until it is, for up to a day.",
      ),
    );
  });

  it("says too much other traffic, or that a measurement is missing, puts nothing on and offers to apply it anyway", async () => {
    runs();
    seen(trial({ verdict: verdict("traffic") }));
    const first = show();
    expect(await screen.findByText("Too much other traffic to tell.")).toBeInTheDocument();
    expect(screen.getByText("Nothing was left on: every node is as it was.")).toBeInTheDocument();
    // Keep and undo mean nothing for a setting that is not on.
    expect(screen.queryByRole("button", { name: "Keep 2,200 MHz" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
    vi.mocked(applySettingTrial).mockResolvedValue(trial({ verdict: verdict("traffic"), applied_anyway: true }));
    seen(trial({ verdict: verdict("traffic"), applied_anyway: true }));
    await userEvent.click(screen.getByRole("button", { name: "Apply 2,200 MHz anyway" }));
    expect(applySettingTrial).toHaveBeenCalledWith("t1");
    // Applied on the person's say-so, it can be kept or undone like any other.
    expect(await screen.findByRole("button", { name: "Undo" })).toBeInTheDocument();
    first.unmount();
    seen(trial({ verdict: verdict("unknown") }));
    show();
    expect(await screen.findByText("No answer: a measurement is missing.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply 2,200 MHz anyway" })).toBeInTheDocument();
  });

  it("gives temperature and power beside a speed with no difference", async () => {
    runs();
    seen(trial({ verdict: verdict("none", { speed: metric(30, 30, false), temperature: metric(60, 48, true), power: metric(80, 51, true, -36.3) }) }));
    show();
    expect(await screen.findByTestId("setting-trial-answer")).toHaveTextContent(
      "a change of 3.3% would have shown. \u221212.0 °C (indicative: the GPU needs longer to settle), \u221236.3% power.",
    );
  });

  it("says why a setting is still owed and lets the person stop trying", async () => {
    runs();
    seen(trial({ status: "cancelled", restored: false, restore_owed: ["n"], restore_why: { n: "the node did not answer" } }));
    show();
    expect(await screen.findByTestId("setting-trial-owed")).toHaveTextContent("spark-01 is still to be put back: the node did not answer");
    vi.mocked(stopRestoringSettingTrial).mockResolvedValue(trial({ status: "cancelled", notes: ["Stopped trying on request: spark-01 may still hold a 2200 MHz limit"] }));
    seen(trial({ status: "cancelled", notes: ["Stopped trying on request: spark-01 may still hold a 2200 MHz limit"] }));
    await userEvent.click(screen.getByRole("button", { name: "Stop trying" }));
    expect(stopRestoringSettingTrial).toHaveBeenCalledWith("t1");
    expect(await screen.findByText(/Stopped trying on request: spark-01 may still hold/)).toBeInTheDocument();
    expect(screen.queryByTestId("setting-trial-owed")).toBeNull();
  });

  it("offers to stop trying after a completed trial too", async () => {
    runs();
    seen(trial({ verdict: verdict("none", { speed: metric(30, 30, false) }), restore_owed: ["n"], restore_why: {} }));
    show();
    expect(await screen.findByTestId("setting-trial-owed")).toBeInTheDocument();
  });

  it("says what was left alone because somebody changed it", async () => {
    runs();
    seen(trial({ status: "cancelled", notes: ["spark-01 now holds 1800, not the 2200 this measurement set, so it was left as it is"] }));
    show();
    expect(await screen.findByTestId("setting-trial-answer")).toHaveTextContent("spark-01 now holds 1800");
  });

  it("shows what the page can say when a trial was undone, and an error from a call", async () => {
    runs();
    seen(trial({ undone: true, verdict: verdict("none") }));
    vi.mocked(startSettingTrial).mockRejectedValue(new Error("another trial is running"));
    show({ limit: 2000 });
    expect(await screen.findByText("Put back to: Limited to 2,000 MHz.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Measure/ }));
    expect(await screen.findByText("another trial is running")).toBeInTheDocument();
  });

  it("is quiet, not broken, when the node cannot be asked", async () => {
    vi.mocked(fetchTrialRuns).mockRejectedValue(new Error("down"));
    vi.mocked(fetchTrials).mockRejectedValue(new Error("down"));
    show();
    expect(await screen.findByText(/needs a chat run already serving/)).toBeInTheDocument();
  });
});
