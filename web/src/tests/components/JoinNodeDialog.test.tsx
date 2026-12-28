import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import JoinNodeDialog from "@/components/JoinNodeDialog";
import type { JoinToken } from "@/lib/types";

vi.mock("@/lib/api", () => ({ createJoinToken: vi.fn(), revokeJoinToken: vi.fn() }));
import { createJoinToken, revokeJoinToken } from "@/lib/api";

let authOn = false;
vi.mock("@/lib/config", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/config")>();
  return { ...real, useConfig: () => ({ ...real.useConfig(), config: { auth_enabled: authOn } }) };
});

const TOKEN: JoinToken = {
  id: "abcd1234abcd1234",
  token: "sp-join-v1.PIN.SECRET",
  ca_pin: "PIN",
  expires_at: "2030-01-01T00:00:00Z",
  preapproved: false,
  name: "spark-03",
  command: "curl -fsSL http://cp/agent/bin?platform=$T -o a && ./a install --token-stdin",
  bundles: { "aarch64-unknown-linux-musl": "abc" },
  warning: null,
};

describe("JoinNodeDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    authOn = false;
  });

  it("needs a name before it creates anything", () => {
    render(<JoinNodeDialog onClose={() => {}} />);
    expect(screen.getByRole("button", { name: "Create command" })).toBeDisabled();
  });

  it("sends the name, lifetime and pre-approval, then shows the command once", async () => {
    const user = userEvent.setup();
    authOn = true;
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={() => {}} />);

    await user.type(screen.getByLabelText("Name"), " spark-03 ");
    await user.selectOptions(screen.getByLabelText("Valid for"), "900");
    await user.click(screen.getByRole("switch", { name: "Admit on arrival" }));
    await user.click(screen.getByRole("button", { name: "Create command" }));

    expect(createJoinToken).toHaveBeenCalledWith({ name: "spark-03", ttl_seconds: 900, preapproved: true, sudoers: true, helper: false, boot: false });
    expect(await screen.findByTestId("join-command")).toHaveTextContent("--token-stdin");
    // The command carries no token: it is shown on its own, to paste at the prompt.
    expect(screen.getByTestId("join-command")).not.toHaveTextContent("SECRET");
    expect(screen.getByTestId("join-token")).toHaveTextContent("sp-join-v1.PIN.SECRET");
    // Held in state only: nothing is written to browser storage.
    expect(JSON.stringify({ ...localStorage })).not.toContain("SECRET");
    expect(JSON.stringify({ ...sessionStorage })).not.toContain("SECRET");
  });

  it("copies the command and shows the server's warning", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    vi.mocked(createJoinToken).mockResolvedValue({ ...TOKEN, warning: "no agent bundle is packaged" });
    render(<JoinNodeDialog onClose={() => {}} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));

    expect(await screen.findByText("no agent bundle is packaged")).toBeInTheDocument();
    expect(screen.getByText(/appears on Awaiting approval|Awaiting approval/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(TOKEN.command));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy token" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(TOKEN.token));
  });

  it("survives a clipboard that refuses", async () => {
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockRejectedValue(new Error("no")) },
      configurable: true,
    });
    vi.mocked(createJoinToken).mockResolvedValue({ ...TOKEN, preapproved: true });
    render(<JoinNodeDialog onClose={() => {}} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    await user.click(await screen.findByRole("button", { name: "Copy" }));
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  });

  it("says why the command could not be created", async () => {
    const user = userEvent.setup();
    vi.mocked(createJoinToken).mockRejectedValue(new Error("transport is not running"));
    render(<JoinNodeDialog onClose={() => {}} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    expect(await screen.findByText("transport is not running")).toBeInTheDocument();
  });

  it("closes from Cancel and from Done", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={onClose} />);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    await user.click(await screen.findByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("does not offer a pre-approved join while sign-in is off", async () => {
    const user = userEvent.setup();
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={() => {}} />);
    expect(screen.getByRole("switch", { name: "Admit on arrival" })).toBeDisabled();
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    expect(createJoinToken).toHaveBeenCalledWith(expect.objectContaining({ preapproved: false }));
  });

  it("offers start at boot as a Mac option, off until it is chosen", async () => {
    const user = userEvent.setup();
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={() => {}} />);
    const boot = screen.getByRole("switch", { name: "Start at boot (Mac only)" });
    expect(boot).toHaveAttribute("aria-checked", "false");
    await user.type(screen.getByLabelText("Name"), "mini");
    await user.click(boot);
    await user.click(screen.getByRole("button", { name: "Create command" }));
    expect(createJoinToken).toHaveBeenCalledWith(expect.objectContaining({ boot: true }));
  });

  it("defaults to the shortest lifetime", async () => {
    const user = userEvent.setup();
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={() => {}} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    expect(createJoinToken).toHaveBeenCalledWith(expect.objectContaining({ ttl_seconds: 900 }));
  });

  it("copies by selection where the clipboard API is missing", async () => {
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    const exec = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, "execCommand", { value: exec, configurable: true });
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={() => {}} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    await user.click(await screen.findByRole("button", { name: "Copy" }));
    expect(exec).toHaveBeenCalledWith("copy");
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("says so when nothing could copy the command", async () => {
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    Object.defineProperty(document, "execCommand", { value: vi.fn().mockReturnValue(false), configurable: true });
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    render(<JoinNodeDialog onClose={() => {}} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    await user.click(await screen.findByRole("button", { name: "Copy" }));
    expect(await screen.findByText(/Could not copy/)).toBeInTheDocument();
  });

  it("revokes the command it made when asked, and leaves it live on Done", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    vi.mocked(revokeJoinToken).mockResolvedValue({ revoked: true });
    render(<JoinNodeDialog onClose={onClose} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    await user.click(await screen.findByRole("button", { name: "Revoke the command" }));
    expect(revokeJoinToken).toHaveBeenCalledWith(TOKEN.id);
    expect(onClose).toHaveBeenCalledWith(null);
  });

  it("says why a revoke failed and stays open", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    vi.mocked(createJoinToken).mockResolvedValue(TOKEN);
    vi.mocked(revokeJoinToken).mockRejectedValue(new Error("already used"));
    render(<JoinNodeDialog onClose={onClose} />);
    await user.type(screen.getByLabelText("Name"), "spark-03");
    await user.click(screen.getByRole("button", { name: "Create command" }));
    await user.click(await screen.findByRole("button", { name: "Revoke the command" }));
    expect(await screen.findByText("already used")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });
});
