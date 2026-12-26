import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import GpuWiredLimit from "@/components/nodes/GpuWiredLimit";
import { setGpuWiredLimit } from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({ ...(await original<object>()), setGpuWiredLimit: vi.fn() }));

describe("GpuWiredLimit", () => {
  beforeEach(() => {
    vi.mocked(setGpuWiredLimit).mockReset();
  });

  it("only says the limit when no helper can set it", () => {
    render(<GpuWiredLimit nodeId="m" limitMb={0} canSet={false} />);
    expect(screen.getByText("Set by macOS")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("sends the figure in MB and re-reads the node", async () => {
    vi.mocked(setGpuWiredLimit).mockResolvedValue({ limit_mb: 12800 });
    const changed = vi.fn();
    render(<GpuWiredLimit nodeId="m" limitMb={0} canSet onChanged={changed} />);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Limit in GB"), "12.5");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(changed).toHaveBeenCalledOnce());
    expect(setGpuWiredLimit).toHaveBeenCalledWith("m", 12800);
    expect(screen.queryByLabelText("Limit in GB")).toBeNull();
  });

  it("keeps the figure and shows the bounds the helper named", async () => {
    vi.mocked(setGpuWiredLimit).mockRejectedValue(new Error("takes a limit of 8192 to 13312 MB"));
    render(<GpuWiredLimit nodeId="m" limitMb={12288} canSet />);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    const input = screen.getByLabelText("Limit in GB");
    expect(input).toHaveValue(12);
    await userEvent.clear(input);
    await userEvent.type(input, "15");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByText(/8192 to 13312/)).toBeInTheDocument();
    expect(input).toHaveValue(15);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText(/8192 to 13312/)).toBeNull();
  });

  it("takes a figure that is not a round one, and none that comes to nothing", async () => {
    render(<GpuWiredLimit nodeId="m" limitMb={13000} canSet />);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    const input = screen.getByLabelText<HTMLInputElement>("Limit in GB");
    expect(input.validity.valid).toBe(true);
    await userEvent.clear(input);
    await userEvent.type(input, "0.0001");
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  });

  it("gives the choice back to macOS", async () => {
    vi.mocked(setGpuWiredLimit).mockResolvedValue({ limit_mb: 0 });
    render(<GpuWiredLimit nodeId="m" limitMb={12288} canSet />);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(screen.getByRole("button", { name: "Let macOS choose" }));
    await waitFor(() => expect(setGpuWiredLimit).toHaveBeenCalledWith("m", 0));
  });
});
