/** A setting as a row: the name and what it means on the left, the control on
 *  the right, the label naming the control. */

import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { Input } from "@/ui";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";

describe("SettingRow", () => {
  it("names the control by its label, and describes it by the hint", () => {
    render(
      <SettingRow label="Retention" hint="Days to keep runs.">
        {(control) => <Input {...control} />}
      </SettingRow>,
    );
    const input = screen.getByLabelText("Retention");
    expect(input).toHaveAccessibleDescription("Days to keep runs.");
    expect(input).not.toHaveAttribute("aria-invalid");
  });

  it("marks the control invalid and describes it by the error as well", () => {
    render(
      <SettingRow label="Retention" hint="Days to keep runs." error="must be a whole number">
        {(control) => <Input {...control} />}
      </SettingRow>,
    );
    const input = screen.getByLabelText("Retention");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("Days to keep runs. must be a whole number");
    expect(screen.getByRole("alert")).toHaveTextContent("must be a whole number");
  });

  it("takes a plain child as the control, and gives it no wiring", () => {
    render(
      <SettingRow label="Theme">
        <span>dark</span>
      </SettingRow>,
    );
    expect(screen.getByText("dark")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("gives each row its own id, so two labels never name one control", () => {
    render(
      <>
        <SettingRow label="One">{(c) => <Input {...c} />}</SettingRow>
        <SettingRow label="Two">{(c) => <Input {...c} />}</SettingRow>
      </>,
    );
    expect(screen.getByLabelText("One")).not.toBe(screen.getByLabelText("Two"));
  });
});

describe("SettingsSection", () => {
  it("shows a title, the first sentence of a hint, and its actions", () => {
    render(
      <SettingsSection title="Starting" hint="Changes apply from the next run." actions={<button type="button">Refresh</button>}>
        <p>a row</p>
      </SettingsSection>,
    );
    expect(screen.getByRole("heading", { name: "Starting" })).toBeInTheDocument();
    expect(screen.getByText("Changes apply from the next run.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(screen.getByText("a row")).toBeInTheDocument();
  });

  it("leaves a gap above itself unless it is the first on its tab", () => {
    const { container, rerender } = render(<SettingsSection title="A">x</SettingsSection>);
    expect(container.querySelector("section")).toHaveClass("mt-4");
    rerender(
      <SettingsSection first title="A">
        x
      </SettingsSection>,
    );
    expect(container.querySelector("section")).not.toHaveClass("mt-4");
  });
});
