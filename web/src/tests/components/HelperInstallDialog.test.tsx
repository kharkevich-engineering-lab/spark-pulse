/** Installing the helper over SSH: which login it asks for, and what it sends. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import HelperInstallDialog from "@/components/nodes/HelperInstallDialog";
import { fetchNodeHostKey, installNodeHelper } from "@/lib/api";
import { I18nProvider } from "@/lib/i18n";
import type { HelperInstallResult, HelperUnit, HelperUnitState, NodeHelper } from "@/lib/types";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchNodeHostKey: vi.fn(),
  installNodeHelper: vi.fn(),
}));

const PEER = { id: "peer", name: "spark-02", address: "10.0.0.2", ssh_user: "alex" };
const CONTROL = { id: "control", name: "spark-01", address: "10.0.0.1", ssh_user: "" };

function helper(state: HelperUnitState, currency: HelperUnit["currency"] = "current"): NodeHelper {
  const unit = (name: HelperUnit["unit"]): HelperUnit => ({
    unit: name,
    state,
    version: "2.11.0",
    binary_sha256: "",
    protocol_version: 1,
    capabilities: [],
    unavailable: [],
    detail: "",
    currency,
  });
  return { units: [unit("SERVE"), unit("ACTIONS"), unit("CACHES")], reason: "", install_command: "" };
}

const result = (over: Partial<HelperInstallResult> = {}): HelperInstallResult => ({
  status: "installed",
  reason: "",
  refused: "",
  version: "2.12.0",
  notes: [],
  concessions: [],
  ...over,
});

function show(node = PEER, read: NodeHelper | null = helper("STOPPED")) {
  const onInstalled = vi.fn();
  const onClose = vi.fn();
  render(
    <I18nProvider>
      <HelperInstallDialog node={node} helper={read} onClose={onClose} onInstalled={onInstalled} />
    </I18nProvider>,
  );
  return { onInstalled, onClose };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchNodeHostKey).mockResolvedValue({ host: "h", port: 22, algorithm: "ssh-ed25519", fingerprint: "SHA256:abc" });
  vi.mocked(installNodeHelper).mockResolvedValue(result());
});

describe("HelperInstallDialog", () => {
  it("asks a node it can log in to for the sudo password only", async () => {
    const user = userEvent.setup();
    const { onInstalled, onClose } = show();
    expect(await screen.findByText(/SHA256:abc/)).toBeInTheDocument();
    expect(fetchNodeHostKey).toHaveBeenCalledTimes(1);
    expect(screen.queryByLabelText("SSH password")).toBeNull();
    await user.type(screen.getByLabelText("sudo password"), "s3cret{Enter}");
    await waitFor(() =>
      expect(installNodeHelper).toHaveBeenCalledWith("peer", {
        username: "alex",
        auth: "control_plane_key",
        host_key_fingerprint: "SHA256:abc",
        sudo_password: "s3cret",
        force_helper: false,
      }),
    );
    expect(await screen.findByText("Installed 2.12.0")).toBeInTheDocument();
    expect(onInstalled).toHaveBeenCalled();
    await user.click(screen.getAllByRole("button", { name: "Close" }).at(-1)!);
    expect(onClose).toHaveBeenCalled();
  });

  it("asks the control node for a login, and tries that password for sudo", async () => {
    const user = userEvent.setup();
    show(CONTROL);
    await screen.findByText(/SHA256:abc/);
    const install = screen.getByRole("button", { name: "Install" });
    expect(install).toBeDisabled();
    await user.type(screen.getByLabelText("SSH user"), "alex");
    await user.type(screen.getByLabelText("SSH password"), "pw");
    await user.click(install);
    expect(installNodeHelper).toHaveBeenCalledWith("control", {
      username: "alex",
      auth: "password",
      host_key_fingerprint: "SHA256:abc",
      password: "pw",
      force_helper: false,
    });
  });

  it("can use another login than the stored one", async () => {
    const user = userEvent.setup();
    show();
    await user.click(screen.getByRole("button", { name: "Use another login" }));
    expect(screen.getByLabelText("SSH user")).toHaveValue("alex");
    expect(screen.getByLabelText("SSH password")).toBeInTheDocument();
  });

  it("replaces a healthy helper, but a newer one only on purpose", async () => {
    show(PEER, helper("RUNNING"));
    expect(screen.getByRole("button", { name: "Reinstall" })).toBeInTheDocument();
    expect(screen.getByRole("switch")).toBeChecked();
    await screen.findByText(/SHA256:abc/);
  });

  it("leaves the switch off for a newer helper and says what a refusal needs", async () => {
    const user = userEvent.setup();
    vi.mocked(installNodeHelper).mockResolvedValue(result({ status: "skipped", reason: "it is newer", refused: "downgrade" }));
    show(PEER, helper("RUNNING", "newer"));
    expect(screen.getByRole("switch")).not.toBeChecked();
    await screen.findByText(/SHA256:abc/);
    await user.click(screen.getByRole("button", { name: "Reinstall" }));
    expect(await screen.findByText("it is newer")).toBeInTheDocument();
    expect(screen.getByText(/to install the older one/)).toBeInTheDocument();
    await user.click(screen.getByRole("switch"));
    await user.click(screen.getByRole("button", { name: "Reinstall" }));
    expect(vi.mocked(installNodeHelper).mock.calls.at(-1)?.[1].force_helper).toBe(true);
  });

  it("says why the node could not be reached, and asks again", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodeHostKey).mockRejectedValueOnce(new Error("cannot reach 10.0.0.2"));
    show();
    expect(await screen.findByText("cannot reach 10.0.0.2")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Install" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Check host key" }));
    expect(await screen.findByText(/SHA256:abc/)).toBeInTheDocument();
  });

  it("keeps what was typed when the login is refused", async () => {
    const user = userEvent.setup();
    vi.mocked(installNodeHelper).mockRejectedValue(new Error("refused the credentials"));
    const { onInstalled } = show();
    await screen.findByText(/SHA256:abc/);
    await user.type(screen.getByLabelText("sudo password"), "x{Enter}");
    expect(await screen.findByText("refused the credentials")).toBeInTheDocument();
    expect(screen.getByLabelText("sudo password")).toHaveValue("x");
    expect(onInstalled).not.toHaveBeenCalled();
  });
});
