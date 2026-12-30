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
    expect(within(first).getByText("/loras/retroanime")).toHaveAttribute("title", "krea/Krea-2-LoRA-retroanime: retroanime.safetensors");
    // No recipe here keeps a LoRA from an engine, so there is no such column.
    expect(screen.queryByText("Engines")).not.toBeInTheDocument();
    expect(within(first).getByText("Purple retro anime style")).toBeInTheDocument();
    expect(within(first).getByText("0.8")).toBeInTheDocument();
    // A LoRA that needs no phrase says so, and is not an empty cell.
    expect(within(second).getByText("none")).toBeInTheDocument();
  });

  it("says which engines a LoRA is for, and names every file of one that is several", () => {
    const pair: RecipeLora = {
      name: "fast", repo: "org/pair", files: { transformer: "high.safetensors", transformer_2: "low.safetensors" },
      engines: ["sglang-diffusion"], trigger: "", scale: 1, path: "/loras/fast",
    };
    render(<LoraList loras={[pair, LORAS[1]]} />);

    const [, first, second] = screen.getAllByRole("row");
    expect(within(first).getByText("/loras/fast")).toHaveAttribute("title", "org/pair: high.safetensors, low.safetensors");
    expect(within(first).getByText("sglang-diffusion")).toBeInTheDocument();
    expect(within(second).getByText("every engine")).toBeInTheDocument();
  });

  it("on an engine told by a call, gives the file and names the call", () => {
    const use = {
      call: { path: "/v1/set_lora", body: { lora_nickname: "plain", lora_path: "/loras/plain/adapter_model.safetensors", strength: 1 } },
      off: { path: "/v1/unmerge_lora_weights", body: {} },
    };
    render(<LoraList loras={[{ ...LORAS[1], use }]} />);

    fireEvent.click(screen.getByRole("button", { name: "About LoRAs" }));
    expect(screen.getByText(/POST its name and path to \/v1\/set_lora/)).toBeInTheDocument();
    expect(screen.getByText("/loras/plain/adapter_model.safetensors")).toBeInTheDocument();
  });
});
