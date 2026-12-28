import { describe, expect, it } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import LoraList from "@/components/LoraList";
import type { RecipeLora } from "@/lib/types";

const LORAS: RecipeLora[] = [
  {
    name: "retroanime",
    repo: "krea/Krea-2-LoRA-retroanime",
    file: "retroanime.safetensors",
    trigger: "Purple retro anime style",
    scale: 0.8,
    path: "/loras/retroanime",
  },
  { name: "plain", repo: "org/plain", file: "plain.safetensors", trigger: "", scale: 1, path: "/loras/plain" },
];

describe("LoraList", () => {
  it("draws nothing for a recipe or a run without any", () => {
    const { container } = render(<LoraList loras={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("gives each LoRA the path a request names, its trigger and its strength", () => {
    render(<LoraList loras={LORAS} />);

    fireEvent.click(screen.getByRole("button", { name: "About LoRAs" }));
    expect(screen.getByText(/in the request's lora field/)).toBeInTheDocument();
    const [, first, second] = screen.getAllByRole("row");
    expect(within(first).getByText("/loras/retroanime")).toHaveAttribute("title", "krea/Krea-2-LoRA-retroanime/retroanime.safetensors");
    expect(within(first).getByText("Purple retro anime style")).toBeInTheDocument();
    expect(within(first).getByText("0.8")).toBeInTheDocument();
    // A LoRA that needs no phrase says so, and is not an empty cell.
    expect(within(second).getByText("none")).toBeInTheDocument();
  });
});
