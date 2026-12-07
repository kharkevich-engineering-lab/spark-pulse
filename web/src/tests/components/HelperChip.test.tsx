/** The helper chip: a line per unit, an explained absence, the control node's command. */

import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import HelperChip from "@/components/nodes/HelperChip";
import { I18nProvider } from "@/lib/i18n";
import type { HelperUnit, HelperUnitState, NodeHelper } from "@/lib/types";

const PEER = { id: "peer", is_control_plane: false, ssh_user: "spark" };
const CONTROL = { id: "control", is_control_plane: true, ssh_user: "" };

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

const INSTALL_COMMAND = "spark-pulse install-helper";

function helper(serve: HelperUnitState, actions: HelperUnitState, reason = "", install_command = ""): NodeHelper {
  return { units: [unit("SERVE", serve), unit("ACTIONS", actions)], reason, install_command };
}

function show(props: Partial<React.ComponentProps<typeof HelperChip>> & { helper: NodeHelper | null }) {
  return render(
    <I18nProvider>
      <HelperChip node={PEER} {...props} />
    </I18nProvider>,
  );
}

const line = (name: string) => screen.getByTestId(`helper-unit-${name}`);

afterEach(() => {
  localStorage.clear();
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
    expect(screen.getByText(/whether it can be installed over SSH/)).toBeInTheDocument();
  });

  it("names the join command for a node with no SSH user", () => {
    show({ node: { ...PEER, ssh_user: "" }, helper: helper("ABSENT", "ABSENT") });
    expect(screen.getByText(/join command with --helper/)).toBeInTheDocument();
  });

  it("says why a node could not be asked, and offers no install for it", () => {
    show({ helper: helper("UNKNOWN", "UNKNOWN", "the node's agent is older than the helper protocol") });
    expect(screen.getByText("the node's agent is older than the helper protocol")).toBeInTheDocument();
    expect(screen.queryByText(/installed over SSH/)).toBeNull();
  });

  it("offers nothing to install when both units run", () => {
    show({ node: CONTROL, helper: helper("RUNNING", "RUNNING") });
    expect(screen.queryByText(INSTALL_COMMAND)).toBeNull();
  });

  it("gives the control node its command with a copy button", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    show({ node: CONTROL, helper: helper("ABSENT", "STOPPED", "", INSTALL_COMMAND) });
    expect(screen.getByText(INSTALL_COMMAND)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: `Copy the command ${INSTALL_COMMAND}` }));
    expect(writeText).toHaveBeenCalledWith(INSTALL_COMMAND);
    await waitFor(() => expect(screen.getByText("Copied")).toBeInTheDocument());
  });

  it("keeps quiet when the clipboard refuses", async () => {
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockRejectedValue(new Error("no")) },
      configurable: true,
    });
    show({ node: CONTROL, helper: helper("ABSENT", "ABSENT", "", INSTALL_COMMAND) });
    await userEvent.click(screen.getByRole("button", { name: /Copy the command/ }));
    expect(screen.queryByText("Copied")).toBeNull();
  });

  it("says an out of date or newer helper is, from what the route judged", () => {
    const stale = { ...helper("RUNNING", "RUNNING"), units: [unit("SERVE", "RUNNING", { currency: "out_of_date" }), unit("ACTIONS", "RUNNING", { currency: "newer" })] };
    show({ helper: stale });
    expect(within(line("serve")).getByText(/Out of date/)).toBeInTheDocument();
    expect(within(line("actions")).getByText(/Newer than the helper/)).toBeInTheDocument();
  });

  it("offers the install for an out of date helper too, the command on the control node", () => {
    const stale = { units: [unit("SERVE", "RUNNING", { currency: "out_of_date" }), unit("ACTIONS", "RUNNING")], reason: "", install_command: "" };
    const { unmount } = show({ node: CONTROL, helper: { ...stale, install_command: INSTALL_COMMAND } });
    expect(screen.getByText(INSTALL_COMMAND)).toBeInTheDocument();
    unmount();
    show({ helper: stale });
    expect(screen.getByText(/whether it can be installed over SSH/)).toBeInTheDocument();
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
