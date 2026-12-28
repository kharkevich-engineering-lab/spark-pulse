import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import NodeDoctor from "@/components/NodeDoctor";
import type { ClusterNode, DoctorFinding, DoctorReport, NodeTuningId } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchNodeDoctor: vi.fn(), treatNode: vi.fn() }));

import { fetchNodeDoctor, treatNode } from "@/lib/api";

function node(over: Partial<ClusterNode> = {}): ClusterNode {
  return {
    id: "peer",
    name: "gx10-b90f",
    address: "10.0.0.11",
    is_control_plane: false,
    ssh_user: "spark",
    ssh_key_path: "",
    ethernet_interface: "",
    infiniband_interfaces: [],
    state: "healthy",
    last_seen: null,
    machine_id: "",
    ...over,
  };
}

function report(over: Partial<DoctorReport> = {}): DoctorReport {
  return {
    node_id: "peer",
    host: "10.0.0.11",
    channels: ["ssh", "agent"],
    findings: [
      { check: "unit", status: "ok", detail: "active and enabled", channel: "ssh", verdict: "nothing-to-do", remedy: "" },
      {
        check: "docker-socket",
        status: "broken",
        detail: "spark is not in the docker group",
        channel: "ssh",
        verdict: "fixable-here",
        remedy: "usermod -aG docker spark, then restart the manager",
      },
      {
        check: "disk",
        status: "warn",
        detail: "4 GiB free",
        channel: "ssh",
        verdict: "needs-a-human-on-that-machine",
        remedy: "free space on that machine",
      },
    ],
    repairs: [],
    healthy: false,
    ...over,
  };
}

describe("NodeDoctor", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchNodeDoctor).mockResolvedValue(report());
    vi.mocked(treatNode).mockResolvedValue(report());
  });

  it("diagnoses on open, worst first, and says who can fix each", async () => {
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    const findings = await screen.findByTestId("doctor-findings");
    const [first, second] = within(screen.getByTestId("doctor-problems")).getAllByRole("listitem");
    expect(first).toHaveTextContent("Docker access");
    expect(first).toHaveTextContent("Fixable from here");
    expect(second).toHaveTextContent("Disk space");
    expect(second).toHaveTextContent("Needs someone on that node");
    expect(screen.getByText("2 to look at")).toBeInTheDocument();
    // How to fix it is in plain sight, under what was found.
    expect(first).toHaveTextContent("How to fix: usermod -aG docker spark");
    expect(findings).toBeInTheDocument();
    expect(fetchNodeDoctor).toHaveBeenCalledWith("peer");
    // Diagnosis alone never repairs.
    expect(treatNode).not.toHaveBeenCalled();
  });

  it("folds what passed into one row, and opens it on request", async () => {
    const user = userEvent.setup();
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    const findings = await screen.findByTestId("doctor-findings");
    expect(within(findings).queryByText("unit")).toBeNull();
    const fold = within(findings).getByRole("button", { name: "1 more check, passed or not looked at" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    await user.click(fold);
    expect(within(findings).getByTestId("doctor-check-unit")).toHaveTextContent("active and enabled");
    // A passing check carries no remedy and no verdict.
    expect(within(screen.getByTestId("doctor-check-unit")).queryByRole("button")).toBeNull();
  });

  it("offers a repair only for fixable findings, and passes the sudo password", async () => {
    const user = userEvent.setup();
    vi.mocked(treatNode).mockResolvedValue(
      report({
        findings: [{ check: "docker-socket", status: "ok", detail: "reachable", channel: "ssh", verdict: "nothing-to-do", remedy: "" }],
        repairs: [{ check: "docker-socket", action: "usermod -aG docker spark", applied: true, detail: "added and applied" }],
        healthy: true,
      }),
    );
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    await user.type(screen.getByLabelText("sudo password"), "s3cret");
    await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
    await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", "s3cret"));
    expect(await screen.findByTestId("doctor-repairs")).toHaveTextContent("added and applied");
    expect(screen.getByText("Nothing wrong that the doctor can see.")).toBeInTheDocument();
  });

  it("offers the decision a gated repair waits on, confirmed, for that check only", async () => {
    const user = userEvent.setup();
    const gated = report({
      repairs: [
        {
          check: "docker-socket",
          action: "helper RestartDocker(force=False)",
          applied: false,
          detail: "needs-a-decision: 2 managed container(s) are running",
          via: "helper",
          decision: true,
        },
        { check: "disk", action: "none", applied: false, detail: "not attempted" },
      ],
    });
    vi.mocked(treatNode).mockResolvedValueOnce(gated).mockResolvedValueOnce(
      report({
        repairs: [{ check: "docker-socket", action: "helper RestartDocker(force=True)", applied: true, detail: "restarted" }],
      }),
    );
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    expect(screen.queryByTestId("doctor-force-docker-socket")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
    const button = await screen.findByTestId("doctor-force-docker-socket");
    expect(screen.queryByTestId("doctor-force-disk")).toBeNull();
    await user.click(button);
    // Nothing is forced until the operator confirms what it stops.
    expect(treatNode).toHaveBeenCalledTimes(1);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Force Docker access on gx10-b90f?");
    await user.click(within(dialog).getByRole("button", { name: "Restart anyway" }));
    await waitFor(() =>
      expect(treatNode).toHaveBeenLastCalledWith("peer", undefined, { force: ["docker-socket"] }),
    );
    expect(await screen.findByTestId("doctor-repairs")).toHaveTextContent("restarted");
    expect(screen.queryByTestId("doctor-force-docker-socket")).toBeNull();
  });

  it("drops the decision when it is dismissed", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodeDoctor).mockResolvedValue(
      report({
        repairs: [
          { check: "docker-socket", action: "a", applied: false, detail: "needs-a-decision", via: "helper", decision: true },
        ],
      }),
    );
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await user.click(await screen.findByTestId("doctor-force-docker-socket"));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(treatNode).not.toHaveBeenCalled();
  });

  it("announces up front that a helper clean-up's SSH fallback needs the password", async () => {
    vi.mocked(fetchNodeDoctor).mockResolvedValue(
      report({
        repairs_plan: [
          {
            check: "tuning-bluetooth",
            repair: "set-tuning",
            transport: "helper",
            needs_ssh: false,
            needs_password: false,
            disruptive: false,
            reversible: "undo",
            needs_reboot: false,
            line: "",
            fallback_needs_password: true,
          },
        ],
      }),
    );
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    expect(screen.getByText(/only if the helper cannot do it/)).toBeInTheDocument();
  });

  it("explains the repair that needs the password outright over one that may", async () => {
    vi.mocked(fetchNodeDoctor).mockResolvedValue(
      report({
        repairs_plan: [
          {
            check: "tuning-bluetooth",
            repair: "set-tuning",
            transport: "helper",
            needs_ssh: false,
            needs_password: false,
            disruptive: false,
            reversible: "undo",
            needs_reboot: false,
            line: "",
            fallback_needs_password: true,
          },
          {
            check: "docker-socket",
            repair: "add-docker-group",
            transport: "ssh",
            needs_ssh: true,
            needs_password: true,
            disruptive: false,
            reversible: "undo",
            needs_reboot: false,
            line: "",
          },
        ],
      }),
    );
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    expect(screen.getByText(/such as adding the docker group/)).toBeInTheDocument();
    expect(screen.queryByText(/only if the helper cannot do it/)).toBeNull();
  });

  it("says nothing of a fallback password when the plan names none", async () => {
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    expect(screen.queryByText(/only if the helper cannot do it/)).toBeNull();
  });

  it("shows no repair button when nothing is fixable here", async () => {
    vi.mocked(fetchNodeDoctor).mockResolvedValue(
      report({
        findings: [{ check: "disk", status: "warn", detail: "low", channel: "ssh", verdict: "needs-a-human-on-that-machine", remedy: "free space" }],
      }),
    );
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    expect(screen.queryByRole("button", { name: "Repair what is fixable" })).toBeNull();
  });

  it("does not offer a repair on the control node", async () => {
    render(<NodeDoctor node={node({ is_control_plane: true })} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    expect(screen.queryByRole("button", { name: "Repair what is fixable" })).toBeNull();
    expect(screen.queryByLabelText("sudo password")).toBeNull();
  });

  it("surfaces a failure to diagnose", async () => {
    vi.mocked(fetchNodeDoctor).mockRejectedValue(new Error("API 503: the agent transport is not running"));
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("transport is not running");
  });

  it("drops a read that answers after the dialog is gone", async () => {
    let answer: (r: DoctorReport) => void = () => {};
    vi.mocked(fetchNodeDoctor).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const onDiagnosed = vi.fn();
    const { unmount } = render(<NodeDoctor node={node()} onChanged={() => {}} onDiagnosed={onDiagnosed} />);
    unmount();
    await act(async () => answer(report()));
    expect(onDiagnosed).not.toHaveBeenCalled();
  });

  it("keeps a treat's report over a read that started before it", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    let treated: (r: DoctorReport) => void = () => {};
    vi.mocked(treatNode).mockReturnValue(new Promise((resolve) => (treated = resolve)));
    await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
    // Away and back while the treat runs: a fresh read of this node is in flight.
    let reread: (r: DoctorReport) => void = () => {};
    vi.mocked(fetchNodeDoctor).mockReturnValue(new Promise((resolve) => (reread = resolve)));
    rerender(<NodeDoctor node={node({ id: "other" })} onChanged={() => {}} />);
    rerender(<NodeDoctor node={node()} onChanged={() => {}} />);
    const healed = report({ findings: [report().findings[0]], healthy: true });
    await act(async () => treated(healed));
    await act(async () => reread(report()));
    expect(await screen.findByTestId("doctor-findings")).toBeInTheDocument();
    expect(screen.queryByText("spark is not in the docker group")).not.toBeInTheDocument();
  });

  it("keeps the report and says why when a repair fails", async () => {
    const user = userEvent.setup();
    vi.mocked(treatNode).mockRejectedValue(new Error("API 502: sudo password refused"));
    render(<NodeDoctor node={node()} onChanged={() => {}} />);
    await screen.findByTestId("doctor-findings");
    await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("sudo password refused");
    expect(screen.getByTestId("doctor-findings")).toBeInTheDocument();
  });
  describe("node clean-up", () => {
    function tuning(id: NodeTuningId, over: Partial<NonNullable<DoctorFinding["tuning"]>> = {}, status: DoctorFinding["status"] = "warn"): DoctorFinding {
      return {
        check: `tuning-${id.replace("_", "-")}`,
        status,
        detail: "",
        channel: "ssh",
        verdict: status === "warn" ? "fixable-here" : "nothing-to-do",
        remedy: "",
        tuning: {
          id,
          present: true,
          applied: false,
          consequential: false,
          can_treat: true,
          memory_bytes: null,
          apply_commands: [`sudo systemctl disable --now ${id}.service`],
          restore_commands: [`sudo systemctl enable --now ${id}.service`],
          ...over,
        },
      };
    }

    function withTunings(findings: DoctorFinding[]) {
      const faults = report().findings;
      return report({ findings: [...faults, ...findings] });
    }

    it("shows nothing when no clean-up was selected", async () => {
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.queryByTestId("doctor-tuning")).toBeNull();
    });

    it("says how many of the present ones are applied, and offers Apply or Restore", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        withTunings([
          tuning("bluetooth", { applied: true }, "ok"),
          tuning("printing", { memory_bytes: 15 * 1024 * 1024 }),
          tuning("dgx_dashboard", { present: false }, "ok"),
        ]),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      const section = await screen.findByTestId("doctor-tuning");

      expect(screen.getByTestId("doctor-tuning-summary")).toHaveTextContent("1 of 2 applied");
      const bluetooth = within(section).getByTestId("doctor-tuning-bluetooth");
      expect(bluetooth).toHaveTextContent("Applied");
      expect(within(bluetooth).getByRole("button", { name: "Restore" })).toBeInTheDocument();
      const printing = within(section).getByTestId("doctor-tuning-printing");
      expect(printing).toHaveTextContent("Not applied");
      expect(printing).toHaveTextContent("Holds 15");
      expect(within(printing).getByRole("button", { name: "Apply" })).toBeInTheDocument();
      const dashboard = within(section).getByTestId("doctor-tuning-dgx_dashboard");
      expect(dashboard).toHaveTextContent("Not on this node");
      expect(within(dashboard).queryByRole("button")).toBeNull();
      expect(treatNode).not.toHaveBeenCalled();
    });

    it("shows the display-memory tip with the steps, and counts it as neither applied nor present", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        withTunings([
          tuning("bluetooth", { applied: true }, "ok"),
          tuning(
            "display_memory",
            {
              tip: true,
              can_treat: false,
              apply_commands: ["Advanced > Advanced Menu > Platform Configuration > Display Reserved Memory"],
              restore_commands: [],
            },
            "ok",
          ),
        ]),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      const section = await screen.findByTestId("doctor-tuning");
      expect(screen.getByTestId("doctor-tuning-summary")).toHaveTextContent("1 of 1 applied");
      const row = within(section).getByTestId("doctor-tuning-display_memory");
      expect(row).toHaveTextContent("Display memory");
      expect(row).toHaveTextContent("Check in firmware");
      expect(within(row).queryByRole("button", { name: "Apply" })).toBeNull();
      expect(treatNode).not.toHaveBeenCalled();
    });

    it("is not a fault: it neither counts as a problem nor offers the repair button", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({ findings: [tuning("bluetooth")], healthy: true }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      expect(screen.getByText("Nothing wrong that the doctor can see.")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Repair what is fixable" })).toBeNull();
      // But a clean-up can be applied, which needs the sudo password field.
      expect(screen.getByLabelText("sudo password")).toBeInTheDocument();
    });

    it("applies one named item with the password, after no confirm for a plain one", async () => {
      const user = userEvent.setup();
      const changed = vi.fn();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(withTunings([tuning("bluetooth")]));
      vi.mocked(treatNode).mockResolvedValue(withTunings([tuning("bluetooth", { applied: true }, "ok")]));
      render(<NodeDoctor node={node()} onChanged={changed} />);
      await screen.findByTestId("doctor-tuning");

      await user.type(screen.getByLabelText("sudo password"), "pw");
      await user.click(within(screen.getByTestId("doctor-tuning-bluetooth")).getByRole("button", { name: "Apply" }));

      await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", "pw", { apply: ["bluetooth"] }));
      expect(await screen.findByTestId("doctor-tuning-summary")).toHaveTextContent("1 of 1 applied");
      expect(changed).toHaveBeenCalled();
    });

    it("restores by naming the item", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(withTunings([tuning("printing", { applied: true }, "ok")]));
      vi.mocked(treatNode).mockResolvedValue(withTunings([tuning("printing")]));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      await user.click(screen.getByRole("button", { name: "Restore" }));

      await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", undefined, { restore: ["printing"] }));
    });

    it("names the text console before the desktop is turned off", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(withTunings([tuning("desktop", { consequential: true })]));
      vi.mocked(treatNode).mockResolvedValue(withTunings([tuning("desktop", { consequential: true, applied: true }, "ok")]));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      await user.click(within(screen.getByTestId("doctor-tuning-desktop")).getByRole("button", { name: "Apply" }));

      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("Apply Desktop session?");
      expect(dialog).toHaveTextContent("text console");
      expect(treatNode).not.toHaveBeenCalled();

      await user.click(within(dialog).getByRole("button", { name: "Apply" }));
      await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", undefined, { apply: ["desktop"] }));
    });

    it("cancelling the confirm changes nothing", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(withTunings([tuning("desktop", { consequential: true })]));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      await user.click(within(screen.getByTestId("doctor-tuning-desktop")).getByRole("button", { name: "Apply" }));
      await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));

      expect(treatNode).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("lists the snaps that would stop", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        withTunings([tuning("snapd", { consequential: true, snaps: ["firefox", "gnome-42-2204"] })]),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      await user.click(within(screen.getByTestId("doctor-tuning-snapd")).getByRole("button", { name: "Apply" }));

      expect(await screen.findByRole("dialog")).toHaveTextContent("firefox, gnome-42-2204");
    });

    it("says so when no snap is installed", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(withTunings([tuning("snapd", { consequential: true, snaps: [] })]));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      await user.click(within(screen.getByTestId("doctor-tuning-snapd")).getByRole("button", { name: "Apply" }));

      expect(await screen.findByRole("dialog")).toHaveTextContent("No snaps are installed");
    });

    it("gives the control node the commands to run there instead of buttons", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({
          findings: [
            tuning("bluetooth", { can_treat: false }),
            tuning("printing", { can_treat: false, applied: true }, "ok"),
          ],
        }),
      );
      render(<NodeDoctor node={node({ is_control_plane: true })} onChanged={() => {}} />);
      const section = await screen.findByTestId("doctor-tuning");

      expect(within(section).queryByRole("button", { name: "Apply" })).toBeNull();
      expect(within(section).queryByRole("button", { name: "Restore" })).toBeNull();
      expect(screen.queryByLabelText("sudo password")).toBeNull();
      await user.click(within(screen.getByTestId("doctor-tuning-bluetooth")).getByRole("button", { name: "Run on that node" }));
      expect(screen.getByRole("tooltip")).toHaveTextContent("sudo systemctl disable --now bluetooth.service");
    });

    it("shows what could not be read as not read", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        withTunings([{ ...tuning("bluetooth"), status: "unknown", verdict: "nothing-to-do" }]),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      const row = await screen.findByTestId("doctor-tuning-bluetooth");
      expect(row).toHaveTextContent("Not read");
      expect(within(row).queryByRole("button")).toBeNull();
    });

    it("surfaces a failed change and keeps the report", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(withTunings([tuning("bluetooth")]));
      vi.mocked(treatNode).mockRejectedValue(new Error("API 502: sudo password refused"));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");

      await user.click(screen.getByRole("button", { name: "Apply" }));

      expect(await screen.findByRole("alert")).toHaveTextContent("sudo password refused");
      expect(screen.getByTestId("doctor-tuning")).toBeInTheDocument();
    });
  });

  describe("the helper", () => {
    const helperFinding = (over: Partial<DoctorFinding> = {}): DoctorFinding => ({
      check: "helper-serve",
      status: "warn",
      detail: "the serve helper unit is stopped",
      channel: "agent",
      verdict: "fixable-here",
      remedy: "re-run the helper install over SSH",
      install: true,
      ...over,
    });

    it("opens the helper's own install, never the repair", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(report({ findings: [helperFinding()] }));
      const onDiagnosed = vi.fn();
      const onInstallHelper = vi.fn();
      render(<NodeDoctor node={node()} onChanged={() => {}} onDiagnosed={onDiagnosed} onInstallHelper={onInstallHelper} />);
      await screen.findByTestId("doctor-findings");
      await waitFor(() => expect(onDiagnosed).toHaveBeenCalled());
      // The repair button is for faults a repair fixes; this one is the helper's.
      expect(screen.queryByRole("button", { name: "Repair what is fixable" })).toBeNull();
      await user.click(screen.getByRole("button", { name: "Install the helper" }));
      expect(onInstallHelper).toHaveBeenCalled();
      expect(treatNode).not.toHaveBeenCalled();
    });

    it("is offered on the control node too, and not for a helper that is fine", async () => {
      const human = helperFinding({ install: false, verdict: "needs-a-human-on-that-machine" });
      vi.mocked(fetchNodeDoctor).mockResolvedValue(report({ findings: [human] }));
      const { unmount } = render(<NodeDoctor node={node({ is_control_plane: true })} onChanged={() => {}} onInstallHelper={() => {}} />);
      expect(await screen.findByRole("button", { name: "Install the helper" })).toBeInTheDocument();
      unmount();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(report({ findings: [helperFinding({ status: "ok", install: false })] }));
      render(<NodeDoctor node={node()} onChanged={() => {}} onInstallHelper={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.queryByRole("button", { name: "Install the helper" })).toBeNull();
    });
  });

  it("shows the spinner for the node on screen when a late answer for the previous node arrives", async () => {
    let answerA: (r: DoctorReport) => void = () => {};
    let answerB: (r: DoctorReport) => void = () => {};
    vi.mocked(fetchNodeDoctor)
      .mockReturnValueOnce(new Promise((resolve) => (answerA = resolve)))
      .mockReturnValueOnce(new Promise((resolve) => (answerB = resolve)));
    const { rerender } = render(<NodeDoctor node={node({ id: "a" })} onChanged={() => {}} />);
    rerender(<NodeDoctor node={node({ id: "b" })} onChanged={() => {}} />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    await act(async () => answerA(report({ node_id: "a" })));
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.queryByTestId("doctor-findings")).toBeNull();
    await act(async () => answerB(report({ node_id: "b" })));
    expect(await screen.findByTestId("doctor-findings")).toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("drops a late answer for a node the dialog has left: B answers first, then A resolves", async () => {
    const onDiagnosed = vi.fn();
    let answerA: (r: DoctorReport) => void = () => {};
    vi.mocked(fetchNodeDoctor)
      .mockReturnValueOnce(new Promise((resolve) => (answerA = resolve)))
      .mockResolvedValueOnce(
        report({
          node_id: "b",
          findings: [{ check: "only-b", status: "warn", detail: "b says", channel: "ssh", verdict: "needs-a-human-on-that-machine", remedy: "" }],
        }),
      );
    const { rerender } = render(<NodeDoctor node={node({ id: "a" })} onChanged={() => {}} onDiagnosed={onDiagnosed} />);
    rerender(<NodeDoctor node={node({ id: "b" })} onChanged={() => {}} onDiagnosed={onDiagnosed} />);
    expect(await screen.findByText("only-b")).toBeInTheDocument();
    expect(onDiagnosed).toHaveBeenCalledTimes(1);
    await act(async () => answerA(report({ node_id: "a" })));
    expect(screen.getByText("only-b")).toBeInTheDocument();
    expect(screen.queryByText("docker-socket")).toBeNull();
    expect(onDiagnosed).toHaveBeenCalledTimes(1);
  });

  it("keeps the spinner going A to B to A until the last request answers", async () => {
    const answers: Array<(r: DoctorReport) => void> = [];
    vi.mocked(fetchNodeDoctor).mockImplementation(() => new Promise((resolve) => answers.push(resolve)));
    const { rerender } = render(<NodeDoctor node={node({ id: "a" })} onChanged={() => {}} />);
    rerender(<NodeDoctor node={node({ id: "b" })} onChanged={() => {}} />);
    rerender(<NodeDoctor node={node({ id: "a" })} onChanged={() => {}} />);
    await act(async () => answers[1](report({ node_id: "b" })));
    expect(screen.getByRole("status")).toBeInTheDocument();
    await act(async () => answers[0](report({ node_id: "a" })));
    expect(screen.getByRole("status")).toBeInTheDocument();
    await act(async () => answers[2](report({ node_id: "a" })));
    expect(screen.queryByRole("status")).toBeNull();
    expect(await screen.findByTestId("doctor-findings")).toBeInTheDocument();
  });

  it("allows one action at a time: while one is in flight the others are shut", async () => {
    const user = userEvent.setup();
    const helperFinding: DoctorFinding = {
      check: "helper-serve", status: "warn", detail: "stopped", channel: "agent",
      verdict: "fixable-here", remedy: "install", install: true,
    };
    vi.mocked(fetchNodeDoctor).mockResolvedValue(
      report({ findings: [helperFinding, ...report().findings.filter((f) => f.check === "docker-socket")] }),
    );
    let finish: (r: DoctorReport) => void = () => {};
    vi.mocked(treatNode).mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<NodeDoctor node={node()} onChanged={() => {}} onInstallHelper={() => {}} />);
    await screen.findByTestId("doctor-findings");

    await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
    expect(screen.getByRole("button", { name: "Install the helper" })).toBeDisabled();
    expect(screen.getByLabelText("sudo password")).toBeDisabled();
    await user.click(screen.getByRole("button", { name: /Repair|Repairing/ }));
    expect(treatNode).toHaveBeenCalledTimes(1);
    finish(report());
    await waitFor(() => expect(screen.getByLabelText("sudo password")).not.toBeDisabled());
  });
  describe("a known kernel problem", () => {
    const kernel = (over: Partial<DoctorFinding> = {}): DoctorFinding => ({
      check: "cma-signature",
      status: "warn",
      detail: "CmaTotal is 0 kB: a known regression (source: https://example.com/t)",
      channel: "agent",
      verdict: "needs-a-decision",
      remedy: "boot an older kernel, or try kho=off",
      reading: "kernel_fix:kho-off",
      ...over,
    });

    it("offers the setting as a decision, asks first, and names it in apply", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(report({ findings: [kernel(), kernel({ check: "kernel-known-issues" })] }));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      // One row for the fix, however many findings carry it.
      expect(screen.getAllByTestId("doctor-kernel-fix-kho-off")).toHaveLength(1);
      await user.click(screen.getByRole("button", { name: "Apply kho=off (needs a reboot)" }));
      expect(treatNode).not.toHaveBeenCalled();
      expect(screen.getByRole("dialog")).toHaveTextContent("does not reboot the node");
      await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Apply kho=off (needs a reboot)" }));
      await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", undefined, { apply: ["kho-off"] }));
    });

    it("says the setting waits for a reboot and offers to take it away", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({ findings: [kernel({ reading: "kernel_fix_pending:kho-off", verdict: "nothing-to-do" })] }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.getByTestId("doctor-kernel-fix")).toHaveTextContent("waits for a reboot");
      expect(screen.queryByRole("button", { name: "Apply kho=off (needs a reboot)" })).toBeNull();
      await user.click(screen.getByRole("button", { name: "Remove kho=off" }));
      await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", undefined, { restore: ["kho-off"] }));
    });

    it("shows a setting in effect, and offers no apply when only a person can do it", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({ findings: [kernel({ reading: "kernel_fix_applied:kho-off", status: "ok", verdict: "nothing-to-do" })] }),
      );
      const { unmount } = render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.getByTestId("doctor-kernel-fix")).toHaveTextContent("running kernel");
      unmount();

      vi.mocked(fetchNodeDoctor).mockResolvedValue(report({ findings: [kernel({ verdict: "needs-a-human-on-that-machine" })] }));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.queryByRole("button", { name: "Apply kho=off (needs a reboot)" })).toBeNull();
    });

    it("draws nothing for a finding with no marker", async () => {
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.queryByTestId("doctor-kernel-fix")).toBeNull();
    });
  });

  describe("categories, how a repair ran, and the password", () => {
    const f = (check: string, status: DoctorFinding["status"], category: string, over: Partial<DoctorFinding> = {}): DoctorFinding => ({
      check,
      status,
      detail: `${check} detail`,
      channel: "agent",
      verdict: "fixable-here",
      remedy: "",
      category,
      ...over,
    });
    const plan = (check: string, over: Record<string, unknown> = {}) => ({
      check,
      repair: check,
      transport: "helper" as const,
      needs_ssh: false,
      needs_password: false,
      disruptive: false,
      reversible: "undo",
      needs_reboot: false,
      line: "",
      ...over,
    });

    it("groups by category, the worst group first and the worst finding first inside it", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({
          findings: [
            f("clock", "warn", "host"),
            f("persistence", "warn", "gpu"),
            f("docker-socket", "broken", "runtime"),
            f("disk", "broken", "host"),
            f("fabric-mtu", "ok", "fabric"),
          ],
        }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      const findings = await screen.findByTestId("doctor-findings");
      const order = within(screen.getByTestId("doctor-problems"))
        .getAllByRole("listitem")
        .map((r) => r.getAttribute("data-testid"));
      // Broken before warnings, and with a category kept together.
      expect(order).toEqual([
        "doctor-check-docker-socket",
        "doctor-check-disk",
        "doctor-check-clock",
        "doctor-check-persistence",
      ]);
      // A check this build has no words for keeps its id.
      expect(screen.getByTestId("doctor-check-persistence")).toHaveTextContent("persistence");
      // What passed stays folded, and is grouped when opened.
      expect(within(findings).queryByTestId("doctor-group-fabric")).toBeNull();
      await userEvent.setup().click(within(findings).getByRole("button", { name: /more check/ }));
      expect(within(findings).getByTestId("doctor-group-fabric")).toHaveTextContent("Fabric");
    });

    it("says how each repair was carried out", async () => {
      const user = userEvent.setup();
      vi.mocked(treatNode).mockResolvedValue(
        report({
          findings: [],
          repairs: [
            { check: "docker-socket", action: "a", applied: true, detail: "done", via: "helper" },
            { check: "linger", action: "b", applied: true, detail: "enabled", via: "ssh" },
            { check: "disk", action: "c", applied: false, detail: "free space", via: "human" },
            { check: "unit", action: "d", applied: true, detail: "re-read", via: "" },
          ],
        }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
      const repairs = await screen.findByTestId("doctor-repairs");
      expect(within(repairs).getByTestId("doctor-via-docker-socket")).toHaveTextContent("by the helper");
      expect(within(repairs).getByTestId("doctor-via-linger")).toHaveTextContent("over SSH");
      expect(within(repairs).getByTestId("doctor-via-disk")).toHaveTextContent("run this yourself");
      expect(within(repairs).queryByTestId("doctor-via-unit")).toBeNull();
    });

    it("asks for the sudo password only when the plan has an SSH step that needs one", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(report({ repairs_plan: [plan("docker-socket")] }));
      const { unmount } = render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.getByRole("button", { name: "Repair what is fixable" })).toBeInTheDocument();
      expect(screen.queryByLabelText("sudo password")).toBeNull();
      unmount();

      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({ repairs_plan: [plan("docker-socket", { transport: "ssh", needs_ssh: true, needs_password: true })] }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.getByLabelText("sudo password")).toBeInTheDocument();
    });

    it("shows a banner for a setting waiting on a reboot, and for a repair that needs one", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({
          findings: [f("docker-socket", "broken", "runtime"), f("cma-signature", "warn", "kernel", { reading: "kernel_fix_pending:kho-off" })],
          repairs_plan: [plan("docker-socket", { needs_reboot: true })],
        }),
      );
      vi.mocked(treatNode).mockResolvedValue(
        report({ findings: [], repairs: [{ check: "docker-socket", action: "a", applied: true, detail: "ok", via: "helper" }] }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.getByTestId("doctor-reboot-banner")).toHaveTextContent("Kernel memory pool");
      expect(screen.getByTestId("doctor-reboot-banner")).not.toHaveTextContent("Docker access");
      await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
      await waitFor(() => expect(screen.getByTestId("doctor-reboot-banner")).toHaveTextContent("Docker access"));
    });

    it("clears the reboot banner once the node has booted since", async () => {
      const user = userEvent.setup();
      const clean = (id: NodeTuningId): DoctorFinding => ({
        check: `tuning-${id}`,
        status: "warn",
        detail: "",
        channel: "agent",
        verdict: "fixable-here",
        remedy: "",
        tuning: {
          id,
          present: true,
          applied: false,
          consequential: false,
          can_treat: true,
          memory_bytes: null,
          apply_commands: [],
          restore_commands: [],
        },
      });
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({
          findings: [f("docker-socket", "broken", "runtime"), clean("bluetooth")],
          repairs_plan: [plan("docker-socket", { needs_reboot: true })],
          booted_at: 1_000_000,
        }),
      );
      vi.mocked(treatNode)
        .mockResolvedValueOnce(
          report({
            findings: [clean("bluetooth")],
            repairs: [{ check: "docker-socket", action: "a", applied: true, detail: "ok", via: "helper" }],
            booted_at: 1_000_005,
          }),
        )
        .mockResolvedValueOnce(report({ findings: [], booted_at: 1_005_000 }));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
      // Read twice a few seconds apart is one boot: the banner stays.
      await waitFor(() => expect(screen.getByTestId("doctor-reboot-banner")).toHaveTextContent("Docker access"));
      await user.click(screen.getByRole("button", { name: "Apply" }));
      // A later boot time is a reboot: nothing is owed any more.
      await waitFor(() => expect(screen.queryByTestId("doctor-reboot-banner")).toBeNull());
    });

    it("keeps a pending kernel setting in the banner only while the node still reads it as pending", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({ findings: [f("cma-signature", "ok", "kernel")], booted_at: 5 }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.queryByTestId("doctor-reboot-banner")).toBeNull();
    });

    it("still asks for the password when a clean-up or a kernel setting is on offer, with an empty plan", async () => {
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({
          findings: [
            {
              check: "tuning-bluetooth",
              status: "warn",
              detail: "",
              channel: "agent",
              verdict: "fixable-here",
              remedy: "",
              tuning: {
                id: "bluetooth",
                present: true,
                applied: false,
                consequential: false,
                can_treat: true,
                memory_bytes: null,
                apply_commands: [],
                restore_commands: [],
              },
            },
          ],
          repairs_plan: [],
        }),
      );
      const { unmount } = render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-tuning");
      expect(screen.getByLabelText("sudo password")).toBeInTheDocument();
      unmount();

      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({
          findings: [f("cma-signature", "warn", "kernel", { verdict: "needs-a-decision", reading: "kernel_fix:kho-off" })],
          repairs_plan: [],
        }),
      );
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-kernel-fix");
      expect(screen.getByLabelText("sudo password")).toBeInTheDocument();
    });

    it("keeps the password field mounted, with what was typed, across a treat that leaves an empty plan", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchNodeDoctor).mockResolvedValue(
        report({ repairs_plan: [plan("docker-socket", { transport: "ssh", needs_ssh: true, needs_password: true })] }),
      );
      vi.mocked(treatNode).mockResolvedValue(report({ findings: [], repairs: [], repairs_plan: [] }));
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      await user.type(screen.getByLabelText("sudo password"), "pw");
      await user.click(screen.getByRole("button", { name: "Repair what is fixable" }));
      await waitFor(() => expect(treatNode).toHaveBeenCalledWith("peer", "pw"));
      await screen.findByText("Nothing wrong that the doctor can see.");
      expect(screen.getByLabelText("sudo password")).toHaveValue("pw");
    });

    it("shows no banner when nothing waits on a reboot", async () => {
      render(<NodeDoctor node={node()} onChanged={() => {}} />);
      await screen.findByTestId("doctor-findings");
      expect(screen.queryByTestId("doctor-reboot-banner")).toBeNull();
    });
  });
});
