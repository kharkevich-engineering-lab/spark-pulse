import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import GpuClockLimit from "@/components/nodes/GpuClockLimit";
import { fetchGpuClockLimit, setGpuClockLimit } from "@/lib/api";
import type { GpuClockLimit as Read, NodeStats } from "@/lib/types";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<object>()),
  fetchGpuClockLimit: vi.fn(),
  setGpuClockLimit: vi.fn(),
}));

const read = (over: Partial<Read> = {}): Read => ({
  supported: true,
  measuring: false,
  reason: "",
  detail: "",
  limit_mhz: 0,
  max_mhz: 3003,
  persisted: false,
  active: false,
  min_mhz: 1400,
  recommended_mhz: 2200,
  ...over,
});

const stats = (clock: number | null, utilization: number | null = 90) =>
  ({
    id: "n",
    gpu: [{ index: 0, gpu: "0", uuid: "g", name: "NVIDIA GB10", graphics_clock_mhz: clock, utilization }],
  }) as unknown as NodeStats;

describe("GpuClockLimit", () => {
  beforeEach(() => {
    vi.mocked(fetchGpuClockLimit).mockReset();
    vi.mocked(setGpuClockLimit).mockReset();
  });

  it("says the limit could not be read, and reads again on Retry", async () => {
    vi.mocked(fetchGpuClockLimit).mockRejectedValueOnce(new Error("API 500: helper down"));
    render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not read the clock limit: API 500: helper down");
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read());
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("says no limit, and applies nothing until a click", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read());
    render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    expect(await screen.findByTestId("gpu-clock-state")).toHaveTextContent("No limit set by Spark Pulse");
    expect(setGpuClockLimit).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Remove limit" })).toBeNull();
  });

  it("applies the recommended limit on a click and reads the node again", async () => {
    vi.mocked(fetchGpuClockLimit)
      .mockResolvedValueOnce(read())
      .mockResolvedValue(read({ limit_mhz: 2200, persisted: true, active: true }));
    vi.mocked(setGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2200, persisted: true, active: true }));
    const changed = vi.fn();
    render(<GpuClockLimit nodeId="n" stats={stats(2405, 5)} onChanged={changed} />);
    await userEvent.click(await screen.findByRole("button", { name: "Limit to 2,200 MHz (suggested)" }));
    expect(setGpuClockLimit).toHaveBeenCalledWith("n", 2200);
    await waitFor(() => expect(screen.getByTestId("gpu-clock-state")).toHaveTextContent("Limited to 2,200 MHz"));
    expect(screen.getByTestId("gpu-clock-state")).toHaveTextContent("Kept across restarts");
    expect(changed).toHaveBeenCalledOnce();
    // Nothing is loaded, so there is nothing to read it under yet.
    expect(screen.getByText("Check under the next load.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Limit to 2,200 MHz (suggested)" })).toBeDisabled();
  });

  it("takes a value of its own inside the bounds, and refuses one outside", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read());
    vi.mocked(setGpuClockLimit).mockResolvedValue(read({ limit_mhz: 1800 }));
    render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    await userEvent.click(await screen.findByRole("button", { name: "Other value" }));
    const input = screen.getByLabelText("Limit in MHz");
    expect(screen.getByText("From 1,400 to 3,003 MHz.")).toBeInTheDocument();
    await userEvent.type(input, "1000");
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    await userEvent.clear(input);
    await userEvent.type(input, "4000");
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    await userEvent.clear(input);
    await userEvent.type(input, "1800");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(setGpuClockLimit).toHaveBeenCalledWith("n", 1800);
    await waitFor(() => expect(screen.queryByLabelText("Limit in MHz")).toBeNull());
  });

  it("starts the field at the limit that is set, and cancels it", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2000, persisted: true, active: true }));
    render(<GpuClockLimit nodeId="n" stats={stats(2000)} />);
    await userEvent.click(await screen.findByRole("button", { name: "Other value" }));
    expect(screen.getByLabelText("Limit in MHz")).toHaveValue(2000);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Limit in MHz")).toBeNull();
  });

  it("offers to reset the clocks with no limit of ours, which clears one set by hand", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read());
    vi.mocked(setGpuClockLimit).mockResolvedValue(read());
    render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    expect(await screen.findByText("Clears any limit, one set by hand included.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Reset the clocks" }));
    expect(setGpuClockLimit).toHaveBeenCalledWith("n", 0);
  });

  it("says a limit that failed at boot is not applied, and applies it again on a click", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2000, persisted: true, active: false }));
    vi.mocked(setGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2000, persisted: true, active: true }));
    render(<GpuClockLimit nodeId="n" stats={stats(3003)} />);
    expect(await screen.findByTestId("gpu-clock-state")).toHaveTextContent(
      "Set to 2,000 MHz, but not applied since the last start",
    );
    expect(screen.queryByText(/Kept across restarts/)).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Apply again" }));
    expect(setGpuClockLimit).toHaveBeenCalledWith("n", 2000);
  });

  it("does not call a limit unapplied when systemd did not say", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2200, persisted: null, active: null }));
    render(<GpuClockLimit nodeId="n" stats={stats(2200)} />);
    expect(await screen.findByTestId("gpu-clock-state")).toHaveTextContent("Limited to 2,200 MHz");
    expect(screen.getByTestId("gpu-clock-state")).not.toHaveTextContent("Kept across restarts");
    expect(screen.queryByRole("button", { name: "Apply again" })).toBeNull();
  });

  it("removes the limit", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2200, persisted: true, active: true }));
    vi.mocked(setGpuClockLimit).mockResolvedValue(read());
    render(<GpuClockLimit nodeId="n" stats={stats(2200)} />);
    await userEvent.click(await screen.findByRole("button", { name: "Remove limit" }));
    expect(setGpuClockLimit).toHaveBeenCalledWith("n", 0);
  });

  it("says whether the limit holds, from the clock under load and not from the limit asked for", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ limit_mhz: 2200, persisted: true, active: true }));
    const { rerender } = render(<GpuClockLimit nodeId="n" stats={stats(2200)} />);
    expect(await screen.findByText("In effect: 2,200 MHz under load.")).toBeInTheDocument();
    rerender(<GpuClockLimit nodeId="n" stats={stats(3003)} />);
    expect(screen.getByRole("status")).toHaveTextContent("Not in effect: 3,003 MHz under load, above the limit.");
  });

  it("shows what the node said when it refuses", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read());
    vi.mocked(setGpuClockLimit).mockRejectedValue(new Error("1400 up to the GPU's maximum"));
    render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    await userEvent.click(await screen.findByRole("button", { name: "Limit to 2,200 MHz (suggested)" }));
    expect(await screen.findByText(/1400 up to the GPU/)).toBeInTheDocument();
  });

  it("says why it cannot be read, and shows nothing for a Mac or a node with no driver", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ supported: false, reason: "helper_old", limit_mhz: null, max_mhz: null }));
    const first = render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    expect(await screen.findByText("This node's helper is too old for this. Update it.")).toBeInTheDocument();
    first.unmount();
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ supported: false, reason: "failed", detail: "boom", limit_mhz: null, max_mhz: null }));
    const second = render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
    expect(await screen.findByText("The limit could not be read: boom")).toBeInTheDocument();
    second.unmount();
    for (const reason of ["not_linux", "no_gpu"]) {
      vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ supported: false, reason, limit_mhz: null, max_mhz: null }));
      const { container, unmount } = render(<GpuClockLimit nodeId="n" stats={stats(2405)} />);
      await waitFor(() => expect(fetchGpuClockLimit).toHaveBeenCalled());
      await waitFor(() => expect(container).toBeEmptyDOMElement());
      unmount();
    }
  });

  it("warns, and does not block, when another GB10 holds a different limit", async () => {
    vi.mocked(fetchGpuClockLimit).mockImplementation((id: string) =>
      Promise.resolve(read(id === "n" ? { limit_mhz: 2200, persisted: true, active: true } : { limit_mhz: 0 })),
    );
    render(
      <GpuClockLimit nodeId="n" nodeName="spark-01" peers={[{ id: "m", name: "spark-02" }]} stats={stats(2200)} />,
    );
    const warning = await screen.findByTestId("gpu-clock-differs");
    expect(warning).toHaveTextContent("spark-01 is at 2,200 MHz, spark-02 has no limit");
    expect(screen.getByRole("button", { name: "Remove limit" })).toBeEnabled();
  });

  it("says nothing when the nodes agree, or a peer cannot be read", async () => {
    vi.mocked(fetchGpuClockLimit).mockImplementation((id: string) =>
      id === "x"
        ? Promise.reject(new Error("down"))
        : id === "y"
          ? Promise.resolve(read({ supported: false, reason: "no_helper", limit_mhz: null }))
          : Promise.resolve(read({ limit_mhz: 2200, persisted: true, active: true })),
    );
    render(
      <GpuClockLimit
        nodeId="n"
        peers={[
          { id: "m", name: "spark-02" },
          { id: "x", name: "spark-03" },
          { id: "y", name: "spark-04" },
        ]}
        stats={stats(2200)}
      />,
    );
    await screen.findByText("In effect: 2,200 MHz under load.");
    await waitFor(() => expect(fetchGpuClockLimit).toHaveBeenCalledWith("y"));
    expect(screen.queryByTestId("gpu-clock-differs")).toBeNull();
  });

  it("shows that a measurement is running instead of the form", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue(read({ measuring: true }));
    render(<GpuClockLimit nodeId="n" peers={[]} stats={stats(3003)} />);
    expect(await screen.findByTestId("gpu-clock-measuring")).toHaveTextContent(
      "A measurement is running on this node: cancel it first.",
    );
    expect(screen.queryByRole("button", { name: /Limit to/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Other value" })).toBeNull();
  });
});
