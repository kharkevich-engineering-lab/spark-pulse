/** What a recipe sets, to read: only what it does set. */

import { describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import RecipeFacts from "@/components/RecipeFacts";
import type { RecipeDetail } from "@/lib/types";

const recipe = (over: Partial<RecipeDetail> = {}): RecipeDetail =>
  ({
    id: "bundled/qwen3-8b",
    name: "Qwen3 8B",
    model: "Qwen/Qwen3-8B",
    container: "vllm-node",
    command: "",
    description: "",
    mods: [],
    defaults: {},
    params: {},
    env: {},
    build_args: [],
    ...over,
  }) as RecipeDetail;

const labels = () => screen.getAllByRole("term").map((el) => el.textContent);

describe("RecipeFacts", () => {
  it("names the model and the container, and nothing the recipe does not set", () => {
    render(<RecipeFacts recipe={recipe()} />);

    expect(labels()).toEqual(["Model", "Container"]);
    const facts = within(screen.getByTestId("recipe-facts"));
    expect(facts.getByText("Qwen/Qwen3-8B")).toBeInTheDocument();
    expect(facts.getByText("vllm-node")).toBeInTheDocument();
  });

  it("has a line for each thing the recipe sets, in reading order", () => {
    render(
      <RecipeFacts
        recipe={recipe({
          defaults: { max_model_len: 8192, enable_prefix_caching: true },
          env: { HF_HOME: "/models" },
          build_args: ["--build-arg X=1", "--build-arg Y=2"],
          mods: ["flash-attn", "fix-qwen"],
          command: "  vllm serve {model} --port {port}\n",
        })}
      />,
    );

    expect(labels()).toEqual([
      "Model",
      "Container",
      "Default parameters",
      "Environment variables",
      "Build args",
      "Mods",
      "Command template",
    ]);
    expect(screen.getByText("max_model_len")).toBeInTheDocument();
    expect(screen.getByText("8192")).toBeInTheDocument();
    expect(screen.getByText("true")).toBeInTheDocument();
    expect(screen.getByText("HF_HOME")).toBeInTheDocument();
    expect(screen.getByText("/models")).toBeInTheDocument();
    expect(screen.getByText("--build-arg X=1 --build-arg Y=2")).toBeInTheDocument();
    expect(screen.getByText("flash-attn, fix-qwen")).toBeInTheDocument();
    // The template is shown as written, without the blank space around it.
    expect(screen.getByText("vllm serve {model} --port {port}")).toBeInTheDocument();
  });

  it("writes a value that is not text as JSON, not as [object Object]", () => {
    render(<RecipeFacts recipe={recipe({ defaults: { rope_scaling: { type: "yarn", factor: 4 } } })} />);

    expect(screen.getByText('{"type":"yarn","factor":4}')).toBeInTheDocument();
    expect(screen.queryByText(/object Object/)).not.toBeInTheDocument();
  });

  it("leaves out the model line for a recipe whose command carries it", () => {
    render(<RecipeFacts recipe={recipe({ model: "", command: "vllm serve x" })} />);

    expect(labels()).toEqual(["Container", "Command template"]);
  });

  it("copes with a payload that leaves the lists out", () => {
    const bare = recipe({ defaults: undefined, env: undefined, build_args: undefined, mods: undefined } as never);
    render(<RecipeFacts recipe={bare} />);

    expect(labels()).toEqual(["Model", "Container"]);
  });
});
