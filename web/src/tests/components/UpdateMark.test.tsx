import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import UpdateMark, { POLL_MS } from "@/components/UpdateMark";
import type { UpdateStatus, UpgradePlan } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchUpgradePlan: vi.fn(), startUpgrade: vi.fn() }));
import { fetchUpgradePlan, startUpgrade } from "@/lib/api";

const OUT: UpdateStatus = {
  version: "2.16.2",
  enabled: true,
  latest: "2.17.0",
  update_available: true,
  release_url: "https://github.com/kharkevich-engineering-lab/spark-pulse/releases/tag/v2.17.0",
  checked_at: "2026-12-27T17:00:00+00:00",
  detail: "",
};

const CAN: UpgradePlan = {
  from: "2.16.2",
  to: "2.17.0",
  can_upgrade: true,
  reasons: [],
  commands: ["uv tool upgrade spark-pulse", "spark-pulse stop-service --user", "spark-pulse start-service --user"],
  busy: { downloads: 0, benchmarks: 0, runs_settling: 0 },
  state: {},
};

const at = (state: string, more: Partial<UpgradePlan["state"]> = {}): UpgradePlan => ({ ...CAN, state: { state, to: "2.17.0", ...more } });

let reload: ReturnType<typeof vi.fn>;
let version: () => Promise<{ version: string }>;

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  reload = vi.fn();
  Object.defineProperty(window, "location", { configurable: true, value: { ...window.location, reload } });
  version = async () => ({ version: "2.16.2" });
  vi.stubGlobal("fetch", vi.fn(async () => ({ json: () => version() })));
  vi.mocked(fetchUpgradePlan).mockResolvedValue(CAN);
  vi.mocked(startUpgrade).mockResolvedValue({ state: "backing_up", to: "2.17.0" });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const user = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
const tick = () => act(() => vi.advanceTimersByTimeAsync(POLL_MS));

async function openDialog(update: UpdateStatus = OUT) {
  const u = user();
  render(<UpdateMark update={update} />);
  await u.click(screen.getByTestId("update-mark"));
  await screen.findByTestId("update-commands");
  return u;
}

describe("UpdateMark", () => {
  it.each([
    ["nothing was answered", null],
    ["there is no newer release", { ...OUT, latest: "2.16.2", update_available: false, release_url: null }],
    ["it is not known", { ...OUT, latest: null, update_available: null, release_url: null, detail: "PyPI could not be asked" }],
    ["the check is off", { ...OUT, enabled: false, latest: null, update_available: null, release_url: null }],
  ])("draws nothing when %s", (_why, update) => {
    const { container } = render(<UpdateMark update={update} />);
    expect(container).toBeEmptyDOMElement();
    expect(fetchUpgradePlan).not.toHaveBeenCalled();
  });

  it("names the release that is out, and asks for no plan until it is opened", () => {
    render(<UpdateMark update={OUT} />);
    expect(screen.getByRole("button", { name: "Spark Pulse 2.17.0 is out" })).toHaveTextContent("2.17.0");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(fetchUpgradePlan).not.toHaveBeenCalled();
  });

  it("keeps only the icon where the sidebar is folded", () => {
    render(<UpdateMark update={OUT} compact />);
    const mark = screen.getByRole("button", { name: "Spark Pulse 2.17.0 is out" });
    expect(mark).not.toHaveTextContent("2.17.0");
  });

  it("opens the two versions, the notes, the upgrade and the commands, and closes", async () => {
    const u = await openDialog();

    expect(screen.getByText("This control plane runs 2.16.2. The newest release is 2.17.0.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Release notes" })).toHaveAttribute("href", OUT.release_url);
    expect(screen.getByRole("link", { name: "Upgrade guide" })).toHaveAttribute("href", expect.stringContaining("/guide/upgrades"));
    expect(await screen.findByRole("button", { name: "Upgrade to 2.17.0" })).toBeInTheDocument();
    expect(screen.queryByTestId("update-busy")).not.toBeInTheDocument();
    expect(screen.getByTestId("update-commands")).toHaveTextContent("spark-pulse start-service");

    await u.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("update-commands")).not.toBeInTheDocument();
  });

  it("gives the reasons and only the commands where it cannot upgrade itself", async () => {
    vi.mocked(fetchUpgradePlan).mockResolvedValue({ ...CAN, can_upgrade: false, reasons: ["this install was not made with pip"] });
    await openDialog();

    expect(await screen.findByTestId("update-reasons")).toHaveTextContent("this install was not made with pip");
    expect(screen.queryByRole("button", { name: /Upgrade/ })).not.toBeInTheDocument();
    expect(screen.getByTestId("update-commands")).toBeInTheDocument();
  });

  it("says so when the plan cannot be read, and leads to the guide", async () => {
    vi.mocked(fetchUpgradePlan).mockRejectedValue(new Error("not reached"));
    const u = user();
    render(<UpdateMark update={{ ...OUT, release_url: null }} />);
    await u.click(screen.getByTestId("update-mark"));

    expect(await screen.findByText("not reached")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Upgrade guide" })).toHaveAttribute("href", expect.stringContaining("/docs/guide/upgrades"));
    expect(screen.queryByRole("link", { name: "Release notes" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Upgrade|Copy/ })).not.toBeInTheDocument();
    expect(screen.queryByTestId("update-commands")).not.toBeInTheDocument();
  });

  it("walks the steps, waits out the restart and reloads on the new version", async () => {
    const u = await openDialog();
    await u.click(await screen.findByRole("button", { name: "Upgrade to 2.17.0" }));

    expect(startUpgrade).toHaveBeenCalledWith(false);
    expect(await screen.findByTestId("update-step")).toHaveTextContent("Backing up");
    expect(screen.queryByTestId("update-commands")).not.toBeInTheDocument();

    vi.mocked(fetchUpgradePlan).mockResolvedValue(at("installing"));
    await tick();
    expect(screen.getByTestId("update-step")).toHaveTextContent("Installing");

    // Nobody answers between the old process and the new one.
    version = async () => {
      throw new Error("connection refused");
    };
    await tick();
    expect(screen.getByTestId("update-step")).toHaveTextContent("Restarting");
    expect(reload).not.toHaveBeenCalled();

    version = async () => ({ version: "2.17.0" });
    await tick();
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("reloads when the attempt is settled, even on the same version", async () => {
    const u = await openDialog();
    await u.click(await screen.findByRole("button", { name: "Upgrade to 2.17.0" }));
    vi.mocked(fetchUpgradePlan).mockResolvedValue(at("done"));
    await tick();
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("says what a restart would end, and going on is the yes", async () => {
    vi.mocked(fetchUpgradePlan).mockResolvedValue({ ...CAN, busy: { downloads: 2, benchmarks: 1 } });
    const u = await openDialog();

    expect(await screen.findByTestId("update-busy")).toHaveTextContent("2 download job(s), 1 benchmark(s), 0 run(s)");
    await u.click(screen.getByRole("button", { name: "Upgrade anyway" }));
    expect(startUpgrade).toHaveBeenCalledWith(true);
  });

  it("shows a refusal and keeps the button", async () => {
    vi.mocked(startUpgrade).mockRejectedValueOnce(new Error("an upgrade is under way")).mockRejectedValueOnce("plain");
    const u = await openDialog();
    await u.click(await screen.findByRole("button", { name: "Upgrade to 2.17.0" }));

    expect(await screen.findByText("an upgrade is under way")).toBeInTheDocument();
    await u.click(screen.getByRole("button", { name: "Upgrade to 2.17.0" }));
    expect(await screen.findByText("plain")).toBeInTheDocument();
    expect(screen.queryByTestId("update-step")).not.toBeInTheDocument();
  });

  it("stops and says why when the upgrade fails", async () => {
    const u = await openDialog();
    await u.click(await screen.findByRole("button", { name: "Upgrade to 2.17.0" }));
    vi.mocked(fetchUpgradePlan).mockResolvedValue(at("failed", { error: "the new build did not pass its check" }));
    await tick();

    expect(await screen.findByText("The upgrade failed: the new build did not pass its check")).toBeInTheDocument();
    expect(screen.getByTestId("update-commands")).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
    const asked = vi.mocked(fetchUpgradePlan).mock.calls.length;
    await tick();
    expect(vi.mocked(fetchUpgradePlan).mock.calls.length).toBe(asked);
  });

  it("does not repeat the failure of an attempt at another release", async () => {
    vi.mocked(fetchUpgradePlan).mockResolvedValue({ ...CAN, state: { state: "failed", to: "2.16.5", error: "old news" } });
    await openDialog();
    await screen.findByRole("button", { name: "Upgrade to 2.17.0" });
    expect(screen.queryByText(/old news/)).not.toBeInTheDocument();
  });

  it("picks up an upgrade that is already under way", async () => {
    vi.mocked(fetchUpgradePlan).mockResolvedValue(at("checking"));
    const u = user();
    render(<UpdateMark update={OUT} />);
    await u.click(screen.getByTestId("update-mark"));

    expect(await screen.findByTestId("update-step")).toHaveTextContent("Checking the new build");
    vi.mocked(fetchUpgradePlan).mockResolvedValue(at("rolling_back"));
    await tick();
    expect(screen.getByTestId("update-step")).toHaveTextContent("Putting the old one back");
  });

  it("copies the commands", async () => {
    const u = await openDialog();
    // After user-event's own clipboard stub, which setup() installs.
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    await u.click(screen.getByRole("button", { name: "Copy" }));

    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("spark-pulse stop-service"));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });
});
