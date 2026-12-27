/** The helper chip: a line per unit, an explained absence. */

import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import HelperChip from "@/components/nodes/HelperChip";
import { I18nProvider, loadLanguage } from "@/lib/i18n";
import type { HelperUnit, HelperUnitState, NodeHelper } from "@/lib/types";

const PEER: React.ComponentProps<typeof HelperChip>["node"] = { id: "peer" };

function unit(name: HelperUnit["unit"], state: HelperUnitState, over: Partial<HelperUnit> = {}): HelperUnit {
  return {
    unit: name,
    state,
    version: state === "RUNNING" ? "1.30.0" : "",
    binary_sha256: "",
    protocol_version: 1,
    capabilities: [],
    unavailable: [],
    detail: "",
    ...over,
  };
}

function helper(serve: HelperUnitState, actions: HelperUnitState, reason = ""): NodeHelper {
  return { units: [unit("SERVE", serve), unit("ACTIONS", actions)], reason };
}

function show(props: Partial<React.ComponentProps<typeof HelperChip>> & { helper: NodeHelper | null }) {
  return render(
    <I18nProvider>
      <HelperChip node={PEER} {...props} />
    </I18nProvider>,
  );
}

const line = (name: string) => screen.getByTestId(`helper-unit-${name}`);

// French is fetched on demand.
beforeAll(() => loadLanguage("fr"));

afterEach(() => {
  localStorage.clear();
});

describe("HelperChip, updates", () => {
  it("says an update is waiting and for which units", () => {
    show({ helper: helper("RUNNING", "RUNNING"), node: { ...PEER, helper_update: "pending", helper_units_behind: ["serve", "actions"] } });
    expect(screen.getByTestId("helper-update-peer")).toHaveTextContent("A helper update is waiting for: serve, actions.");
  });

  it("says why updates are not available, and nothing when the helper is current", () => {
    const { unmount } = show({ helper: helper("RUNNING", "RUNNING"), node: { ...PEER, helper_update: "unavailable: no key" } });
    expect(screen.getByTestId("helper-update-peer")).toHaveTextContent("Helper updates are off here: no key");
    unmount();
    show({ helper: helper("RUNNING", "RUNNING"), node: { ...PEER, helper_update: "current" } });
    expect(screen.queryByTestId("helper-update-peer")).toBeNull();
  });

  it("says it while the unit read is loading and after it failed", () => {
    const node = { ...PEER, helper_update: "pending", helper_units_behind: ["serve"] };
    const { unmount } = show({ helper: null, node });
    expect(screen.getByTestId("helper-update-peer")).toHaveTextContent("A helper update is waiting for: serve.");
    unmount();
    show({ helper: null, node, error: "agent unreachable" });
    expect(screen.getByText(/agent unreachable/)).toBeInTheDocument();
    expect(screen.getByTestId("helper-update-peer")).toBeInTheDocument();
  });
});

describe("HelperChip", () => {
  it.each([
    ["RUNNING", "Running"],
    ["STOPPED", "Stopped"],
    ["ABSENT", "Not installed"],
    ["INCOMPATIBLE", "Protocol incompatible"],
    ["REFUSED", "Refused"],
    ["UNKNOWN", "Not read"],
  ] as [HelperUnitState, string][])("draws %s on each unit on its own", (state, word) => {
    show({ helper: helper(state, "RUNNING") });
    expect(line("serve")).toHaveAttribute("data-state", state);
    expect(within(line("serve")).getByText(word)).toBeInTheDocument();
    expect(line("actions")).toHaveAttribute("data-state", "RUNNING");
  });

  it("shows serve running and actions stopped as two lines, naming what is lost", () => {
    show({ helper: helper("RUNNING", "STOPPED") });
    expect(within(line("serve")).getByText("Running")).toBeInTheDocument();
    expect(within(line("serve")).getByText("1.30.0")).toBeInTheDocument();
    expect(within(line("actions")).getByText("Stopped")).toBeInTheDocument();
    expect(within(line("actions")).getByText(/memory compaction/)).toBeInTheDocument();
    expect(within(line("serve")).queryByText(/Without it/)).toBeNull();
  });

  it("explains an absent helper rather than drawing an error", () => {
    show({ helper: helper("ABSENT", "ABSENT") });
    expect(screen.getByText(/eBPF events/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says why a node could not be asked", () => {
    show({ helper: helper("UNKNOWN", "UNKNOWN", "the node's agent is older than the helper protocol") });
    expect(screen.getByText("the node's agent is older than the helper protocol")).toBeInTheDocument();
  });

  it("says an out of date or newer helper is, from what the route judged", () => {
    const stale = { ...helper("RUNNING", "RUNNING"), units: [unit("SERVE", "RUNNING", { currency: "out_of_date" }), unit("ACTIONS", "RUNNING", { currency: "newer" })] };
    show({ helper: stale });
    expect(within(line("serve")).getByText(/Out of date/)).toBeInTheDocument();
    expect(within(line("actions")).getByText(/Newer than the helper/)).toBeInTheDocument();
  });

  it("keeps the last reading on screen beside an error, and shows the error alone only without one", () => {
    const { unmount } = show({ helper: helper("RUNNING", "STOPPED"), error: "boom" });
    expect(screen.getByText(/Could not read the helper: boom/)).toBeInTheDocument();
    expect(line("actions")).toHaveAttribute("data-state", "STOPPED");
    unmount();
    show({ helper: null, error: "boom" });
    expect(screen.queryByTestId("helper-unit-serve")).toBeNull();
  });

  it("waits while reading, and says when the read failed", () => {
    const { unmount } = show({ helper: null });
    expect(screen.getByRole("status", { name: "Loading…" })).toBeInTheDocument();
    unmount();
    show({ helper: null, error: "boom" });
    expect(screen.getByText(/Could not read the helper: boom/)).toBeInTheDocument();
  });

  it("speaks French", () => {
    localStorage.setItem("spark-pulse-lang", "fr");
    show({ helper: helper("RUNNING", "ABSENT") });
    expect(within(line("actions")).getByText("Non installé")).toBeInTheDocument();
    expect(within(line("serve")).getByText("En marche")).toBeInTheDocument();
  });
});
