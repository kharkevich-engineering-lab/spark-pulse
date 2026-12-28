/** The segmented control: a few short choices, all in sight, as real radios. */

import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Sun } from "lucide-react";
import { Segmented } from "@/ui";

const OPTIONS = [
  { id: "off", label: "Off" },
  { id: "warn", label: "Warn", icon: Sun },
  { id: "stop", label: "Stop" },
] as const;

describe("Segmented", () => {
  it("is a radio group named by its label, with the value checked", () => {
    render(<Segmented label="Memory guard" options={OPTIONS} value="warn" onChange={() => {}} />);
    const group = screen.getByRole("radiogroup", { name: "Memory guard" });
    expect(group).toBeInTheDocument();
    expect(screen.getAllByRole("radio")).toHaveLength(3);
    expect(screen.getByRole("radio", { name: "Warn" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Off" })).not.toBeChecked();
  });

  it("reports the choice that was clicked, and does not report the one already chosen", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Segmented label="Guard" options={OPTIONS} value="warn" onChange={onChange} />);

    await user.click(screen.getByRole("radio", { name: "Stop" }));
    expect(onChange).toHaveBeenCalledWith("stop");
    onChange.mockClear();
    await user.click(screen.getByRole("radio", { name: "Warn" }));
    expect(onChange).not.toHaveBeenCalled();
  });

  it("moves with the arrow keys, as radios do", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Segmented label="Guard" options={OPTIONS} value="off" onChange={onChange} />);

    screen.getByRole("radio", { name: "Off" }).focus();
    await user.keyboard("{ArrowRight}");
    expect(onChange).toHaveBeenCalledWith("warn");
  });

  it("offers nothing to click while disabled", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Segmented label="Guard" options={OPTIONS} value="off" onChange={onChange} disabled />);

    for (const radio of screen.getAllByRole("radio")) expect(radio).toBeDisabled();
    await user.click(screen.getByText("Stop"));
    expect(onChange).not.toHaveBeenCalled();
  });

  it("passes aria-describedby on to the group", () => {
    render(<Segmented label="Guard" options={OPTIONS} value="off" onChange={() => {}} aria-describedby="why" />);
    expect(screen.getByRole("radiogroup")).toHaveAttribute("aria-describedby", "why");
  });

  it("draws an icon only where an option has one", () => {
    const { container } = render(<Segmented label="Guard" options={OPTIONS} value="off" onChange={() => {}} />);
    expect(container.querySelectorAll("svg")).toHaveLength(1);
  });
});
