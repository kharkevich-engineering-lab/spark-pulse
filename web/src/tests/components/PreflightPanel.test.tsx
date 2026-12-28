/** The pre-flight panel: three verdicts shown as three verdicts, and every
 * row naming its node and its remedy. */

import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import PreflightPanel, {
  checksToShow,
  describeCost,
  groupFits,
  memoryLine,
  splitShape,
  vramFits,
} from "@/components/PreflightPanel";
import type { PreflightCheck, PreflightReport } from "@/lib/types";
import { translatorFor } from "@/tests/translator";

/** `describeCost` returns a sentence, so it is handed a translator; the
 *  dictionary these assertions quote is the English one. */
const EN = translatorFor("en");

const check = (over: Partial<PreflightCheck> = {}): PreflightCheck => ({
  id: "image",
  title: "Engine image",
  node: "spark-02",
  node_id: "peer-1",
  status: "warn",
  observed: "the image is not on spark-02; about 25.0 GB will transfer",
  remedy: "Pre-seed it with POST /api/images/sync.",
  delay_bytes: 26_843_545_600,
  costs_time: true,
  detail: {},
  ...over,
});

const report = (over: Partial<PreflightReport> = {}): PreflightReport => {
  const base: PreflightReport = {
    verdict: "ready",
    summary: "ready: every check passed",
    can_proceed: true,
    delays: false,
    estimated_transfer_bytes: 0,
    counts: { pass: 9, warn: 0, fail: 0 },
    nodes: [
      { id: "c", label: "spark-01", address: "", is_control_plane: true, ranks: [0] },
    ],
    checks: [],
    blocking: [],
    delaying: [],
    advisories: [],
    plan: {
      recipe_id: "r",
      engine: "vllm",
      variant: "default",
      image_ref: "ghcr.io/example/vllm:0.1.0",
      model: "Qwen/Qwen3-8B",
      port: 9000,
      rendezvous_port: null,
      node_count: 1,
    },
    checked_at: "2026-01-01T00:00:00+00:00",
  };
  return { ...base, ...over };
};

describe("checksToShow", () => {
  it("puts what blocks before what merely delays", () => {
    const failed = check({ id: "reachability", status: "fail" });
    const slow = check();
    const advisory = check({ id: "gpu", costs_time: false, delay_bytes: 0 });
    const rows = checksToShow(
      report({ blocking: [failed], delaying: [slow], advisories: [advisory] }),
    );
    expect(rows.map((c) => c.id)).toEqual(["reachability", "image", "gpu"]);
  });

  it("lists nothing when everything passed", () => {
    expect(checksToShow(report())).toEqual([]);
  });
});

describe("describeCost", () => {
  it("says what a slow deployment will move, and where", () => {
    expect(
      describeCost(
        report({
          verdict: "slow",
          delaying: [check()],
          estimated_transfer_bytes: 26_843_545_600,
        }),
        EN,
      ),
    ).toBe("25.0 GB has to transfer to spark-02 before this starts");
  });

  it("does not invent a size it was not given", () => {
    expect(
      describeCost(
        report({
          verdict: "slow",
          delaying: [check({ delay_bytes: 0 })],
          estimated_transfer_bytes: 0,
        }),
        EN,
      ),
    ).toContain("data of unreported size");
  });

  it("counts the failures and names their nodes when blocked", () => {
    expect(
      describeCost(
        report({
          verdict: "blocked",
          can_proceed: false,
          blocking: [check({ status: "fail", node: "spark-03" })],
        }),
        EN,
      ),
    ).toBe("1 check failed on spark-03");
  });
});

describe("PreflightPanel", () => {
  it("shows a blocked verdict as a stop, not as a slow deployment", () => {
    render(
      <PreflightPanel
        report={report({
          verdict: "blocked",
          can_proceed: false,
          counts: { pass: 2, warn: 0, fail: 1 },
          blocking: [
            check({
              id: "reachability",
              title: "Reachable",
              status: "fail",
              observed: "could not open a connection to spark-02 (10.0.0.11)",
              remedy: "Check that spark-02 is powered on and routable.",
            }),
          ],
        })}
      />,
    );
    expect(screen.getByTestId("preflight-verdict")).toHaveTextContent("Blocked");
    expect(screen.getByText(/could not open a connection to spark-02/)).toBeInTheDocument();
    expect(screen.getByText(/powered on and routable/)).toBeInTheDocument();
    expect(screen.getByTestId("preflight-check-fail")).toBeInTheDocument();
  });

  it("shows a slow deployment as ready with a wait attached", () => {
    render(
      <PreflightPanel
        report={report({
          verdict: "slow",
          delaying: [check()],
          estimated_transfer_bytes: 26_843_545_600,
        })}
      />,
    );
    expect(screen.getByTestId("preflight-verdict")).toHaveTextContent("Ready, but slow");
    expect(screen.getByTestId("preflight-check-warn")).toBeInTheDocument();
    expect(screen.queryByTestId("preflight-check-fail")).not.toBeInTheDocument();
  });

  it("counts the passing checks rather than listing nine green rows", () => {
    render(<PreflightPanel report={report()} />);
    expect(screen.getByTestId("preflight-verdict")).toHaveTextContent("Ready");
    expect(screen.getByText(/9 checks passed across 1 node/)).toBeInTheDocument();
    expect(screen.queryByTestId("preflight-checks")).not.toBeInTheDocument();
    expect(screen.getByText(/Nothing to fix/)).toBeInTheDocument();
  });

  it("names the node on every row it shows", () => {
    render(
      <PreflightPanel
        report={report({
          verdict: "blocked",
          blocking: [check({ status: "fail", node: "spark-02" })],
          advisories: [check({ id: "gpu", node: "spark-01", costs_time: false })],
        })}
      />,
    );
    const rows = screen.getByTestId("preflight-checks");
    expect(rows).toHaveTextContent("spark-02");
    expect(rows).toHaveTextContent("spark-01");
  });
});

describe("memoryLine", () => {
  const fits = check({
    id: "vram",
    title: "GPU memory",
    node: "spark-01",
    node_id: "c",
    status: "pass",
    observed:
      "Qwen/Qwen3-8B needs about 19.0 GB on spark-01 " +
      "(16.0 GB of that is KV cache at 8,192 tokens) and 96.7 GB is free",
    remedy: "",
    delay_bytes: 0,
    costs_time: false,
    detail: { total_bytes: 20_401_094_656, fits: true },
  });

  it("shows the headroom on a deploy where nothing is wrong", () => {
    render(<PreflightPanel report={report({ checks: [fits] })} />);

    expect(screen.getByTestId("preflight-memory").textContent).toContain("96.7 GB is free");
  });

  it("says nothing when the fit could not be worked out", () => {
    const unknown = check({
      ...fits,
      observed: "could not work out whether Qwen/Qwen3-8B fits on spark-01",
      detail: { total_bytes: null, fits: null },
    });

    expect(memoryLine(report({ checks: [unknown] }))).toBe("");
  });

  it("does not repeat a warning that already has its own row", () => {
    const tight = check({ ...fits, status: "warn", detail: { total_bytes: 9e10 } });

    expect(memoryLine(report({ checks: [tight], advisories: [tight] }))).toBe("");
  });
});

const vram = (node: string, detail: Record<string, unknown>): PreflightCheck =>
  check({ id: "vram", status: "pass", node, node_id: `id-${node}`, costs_time: false, delay_bytes: 0, detail });

const TWO_NODES = [
  { id: "id-spark-01", label: "spark-01", address: "", is_control_plane: true, ranks: [0] },
  { id: "id-spark-02", label: "spark-02", address: "10.0.0.11", is_control_plane: false, ranks: [1] },
];

describe("vramFits", () => {
  const fit = { fraction: 0.5, min_fraction: 0.3333, max_fraction: 0.7, max_model_len_fit: 131072 };

  it("rounds the smallest fraction up and the largest down", () => {
    const [one] = vramFits(report({ checks: [vram("spark-01", fit)] }));
    expect(one).toMatchObject({ min: "0.34", max: "0.70", context: 131072, current: 0.5 });
  });

  /** More than the node has left holds nothing, so there is no range to name. */
  it("names no range when the smallest fraction is above the largest", () => {
    const [one] = vramFits(
      report({ checks: [vram("spark-01", { ...fit, min_fraction: 0.8, max_fraction: 0.6 })] }),
    );
    expect(one.min).toBeNull();
    expect(one.max).toBe("0.60");
    expect(one.context).toBe(131072);
  });

  it("names a range that is a single value", () => {
    const [one] = vramFits(report({ checks: [vram("spark-01", { ...fit, min_fraction: 0.6, max_fraction: 0.6 })] }));
    expect(one).toMatchObject({ min: "0.60", max: "0.60" });
  });

  it("reads nothing from a check with neither a fraction nor a context", () => {
    expect(vramFits(report({ checks: [vram("spark-01", {})] }))).toEqual([]);
  });
});

describe("groupFits", () => {
  const entry = (node: string, min: string | null) => ({
    key: node,
    node,
    min,
    max: "0.70",
    context: 4096,
    current: 0.5,
  });

  it("puts nodes with the same answer on one line", () => {
    const groups = groupFits([entry("spark-01", "0.34"), entry("spark-02", "0.34"), entry("spark-03", "0.50")]);
    expect(groups.map((g) => g.nodes)).toEqual([["spark-01", "spark-02"], ["spark-03"]]);
  });
});

describe("splitShape", () => {
  it("reads the shape a refused split offers", () => {
    expect(
      splitShape(check({ id: "split", detail: { suggest_tensor_parallel: 2, suggest_pipeline_parallel: 1 } })),
    ).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 });
  });

  it("offers none when the check is another one, or names only half a shape", () => {
    expect(splitShape(check({ id: "gpu", detail: { suggest_tensor_parallel: 2, suggest_pipeline_parallel: 1 } }))).toBeNull();
    expect(splitShape(check({ id: "split", detail: { suggest_tensor_parallel: 2 } }))).toBeNull();
    expect(splitShape(check({ id: "split", detail: {} }))).toBeNull();
  });
});

describe("PreflightPanel fits and shapes", () => {
  const fit = { fraction: 0.5, min_fraction: 0.3333, max_fraction: 0.7, max_model_len_fit: 131072 };

  it("names the nodes of a line only when the run spans several", () => {
    const { unmount } = render(<PreflightPanel report={report({ checks: [vram("spark-01", fit)] })} />);
    expect(screen.getByTestId("preflight-vram-fit")).toHaveTextContent("GPU memory fits from 0.34 to 0.70.");
    expect(screen.getByTestId("preflight-vram-fit")).not.toHaveTextContent("spark-01");
    unmount();

    render(
      <PreflightPanel
        report={report({ nodes: TWO_NODES, checks: [vram("spark-01", fit), vram("spark-02", { ...fit, max_fraction: 0.5 })] })}
      />,
    );
    const lines = screen.getAllByTestId("preflight-vram-fit");
    expect(lines).toHaveLength(2);
    expect(lines[0]).toHaveTextContent("spark-01");
    expect(lines[1]).toHaveTextContent("spark-02");
  });

  it("gives nodes with the same answer one line, naming them all", () => {
    render(
      <PreflightPanel
        report={report({ nodes: TWO_NODES, checks: [vram("spark-01", fit), vram("spark-02", fit)] })}
      />,
    );
    const line = screen.getByTestId("preflight-vram-fit");
    expect(line).toHaveTextContent("spark-01, spark-02");
  });

  it("says no range and offers no fraction when none holds the model, only the shorter context", async () => {
    const onUseFraction = vi.fn();
    render(
      <PreflightPanel
        onUseFraction={onUseFraction}
        report={report({ checks: [vram("spark-01", { ...fit, min_fraction: 0.8, max_fraction: 0.6 })] })}
      />,
    );
    const line = screen.getByTestId("preflight-vram-fit");
    expect(line).not.toHaveTextContent("GPU memory fits from");
    expect(line).toHaveTextContent("Longest context that fits: 131,072 tokens.");
    expect(screen.queryByTestId("preflight-use-min")).not.toBeInTheDocument();
  });

  it("hands the fraction to the field when it is chosen", async () => {
    const onUseFraction = vi.fn();
    render(<PreflightPanel onUseFraction={onUseFraction} report={report({ checks: [vram("spark-01", fit)] })} />);
    await userEvent.setup().click(screen.getByTestId("preflight-use-min"));
    expect(onUseFraction).toHaveBeenCalledWith("0.34");
  });

  const refusedSplit = check({
    id: "split",
    title: "Model split",
    status: "fail",
    costs_time: false,
    delay_bytes: 0,
    observed: "tp*pp is 4 and 2 nodes are selected",
    remedy: "",
    detail: { suggest_tensor_parallel: 2, suggest_pipeline_parallel: 1 },
  });

  it("offers the shape a refused split names, and hands it over when chosen", async () => {
    const onUseShape = vi.fn();
    render(<PreflightPanel onUseShape={onUseShape} report={report({ verdict: "blocked", can_proceed: false, blocking: [refusedSplit] })} />);

    const button = screen.getByTestId("preflight-use-shape");
    expect(button).toHaveTextContent("Use tensor 2, pipeline 1");
    await userEvent.setup().click(button);
    expect(onUseShape).toHaveBeenCalledWith({ tensor_parallel: 2, pipeline_parallel: 1 });
  });

  it("offers no shape when the page cannot take one, or the check names none", () => {
    const blocked = { verdict: "blocked" as const, can_proceed: false };
    const { unmount } = render(<PreflightPanel report={report({ ...blocked, blocking: [refusedSplit] })} />);
    expect(screen.queryByTestId("preflight-use-shape")).not.toBeInTheDocument();
    unmount();

    render(
      <PreflightPanel
        onUseShape={vi.fn()}
        report={report({ ...blocked, blocking: [{ ...refusedSplit, detail: {} }] })}
      />,
    );
    expect(screen.queryByTestId("preflight-use-shape")).not.toBeInTheDocument();
  });
});
