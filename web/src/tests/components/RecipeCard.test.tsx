/** RecipeCard: what an operator can tell about a recipe without opening it.
 *
 * The badges are a routing decision, not decoration. "Single node"/"Cluster" says
 * whether this install can run it at all, the engine list says what it will
 * run on, and "Custom" says the recipe on disk is no longer the one that
 * shipped. Getting the engine list from `engine_support` rather than from
 * `engines` is the part that matters: the backend already knows which engines
 * are both able and switched on, and the card must not offer one that is not.
 */

import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import RecipeCard from "@/components/RecipeCard";
import type { RecipeSummary } from "@/lib/types";

const recipe = (over: Partial<RecipeSummary> = {}): RecipeSummary => ({
  id: "bundled/qwen3-8b",
  name: "Qwen3-8B",
  model: "Qwen/Qwen3-8B",
  container: "vllm-node",
  description: "A small instruct model.",
  solo_only: false,
  cluster_only: false,
  mods: [],
  defaults: {},
  is_customized: false,
  recipe_version: "2",
  engine: "vllm",
  engines: ["vllm", "sglang"],
  params: {},
  source: "bundled",
  engine_support: [],
  ...over,
});

describe("RecipeCard", () => {
  it("names the recipe and its description, and no image tag", () => {
    render(
      <RecipeCard onDeploy={vi.fn()} r={recipe()} isRunning={false} clusterBlocked={false} onSelect={vi.fn()} />,
    );

    expect(screen.getByText("Qwen3-8B")).toBeInTheDocument();
    expect(screen.getByText("A small instruct model.")).toBeInTheDocument();
    // The image is the recipe page's detail; the card says the engine.
    expect(screen.queryByText("vllm-node")).toBeNull();
  });

  /** The lab: Solo and Cluster landed wherever the wrap put them, and a
   *  llama.cpp recipe read "vllm-node" with no engine at all. */
  it("puts the source and the engines on line one, how it runs on line two", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({
          id: "oci-gguf",
          source: "oci",
          solo_only: true,
          engine_support: [{ engine: "llama-cpp", supported: true, reason: "", enabled: true }],
        })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );

    const one = screen.getByTestId("recipe-line1-oci-gguf");
    expect(one).toHaveTextContent("oci");
    expect(one).toHaveTextContent("llama-cpp");
    expect(one).not.toHaveTextContent("Single node");
    expect(screen.getByTestId("recipe-line2-oci-gguf")).toHaveTextContent("Single node");
  });

  /** A recipe within 10% of a node's memory runs, and says so with the
   *  numbers on hover; it is not dimmed (#173). */
  it("says a tight fit, with why on hover", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe()}
        isRunning={false}
        clusterBlocked={false}
        tight="needs ~11 GB of 13 GB on ark-desktop"
        onSelect={vi.fn()}
      />,
    );
    const chip = screen.getByTestId(`tight-${recipe().id}`);
    expect(chip).toHaveTextContent("Tight fit");
    expect(chip).toHaveAttribute("title", "needs ~11 GB of 13 GB on ark-desktop");
  });

  it("falls back to the model when a recipe carries no description", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ description: "" })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByText("Qwen/Qwen3-8B")).toBeInTheDocument();
  });

  it("opens the recipe when clicked", () => {
    const onSelect = vi.fn();
    render(
      <RecipeCard onDeploy={vi.fn()} r={recipe()} isRunning={false} clusterBlocked={false} onSelect={onSelect} />,
    );

    fireEvent.click(screen.getByRole("button", { name: /^(?!Deploy |Quick deploy ).*Qwen3-8B/ }));
    expect(onSelect).toHaveBeenCalledTimes(1);
  });

  it("marks a recipe that is already running", () => {
    render(<RecipeCard onDeploy={vi.fn()} r={recipe()} isRunning clusterBlocked={false} onSelect={vi.fn()} />);
    expect(screen.getByText("Running")).toBeInTheDocument();
  });

  /** A cluster-only recipe on a single node: shown, explained, and not
   *  openable — the card says why rather than failing at deploy time. */
  it("says 'Cluster only' and refuses to open when this install cannot run it", () => {
    const onSelect = vi.fn();
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ cluster_only: true })}
        isRunning={false}
        clusterBlocked
        onSelect={onSelect}
      />,
    );

    expect(screen.getByText("Cluster only")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^(?!Deploy |Quick deploy ).*Qwen3-8B/ })).not.toBeInTheDocument();
    expect(onSelect).not.toHaveBeenCalled();
  });

  /** One or more nodes is the ordinary case, and a badge for it on every card
   *  would be noise: only a restriction is said. */
  it("says nothing of nodes for a recipe with no restriction", () => {
    render(
      <RecipeCard onDeploy={vi.fn()} r={recipe()} isRunning={false} clusterBlocked={false} onSelect={vi.fn()} />,
    );
    expect(screen.queryByText("Single node")).not.toBeInTheDocument();
    expect(screen.queryByText("Cluster")).not.toBeInTheDocument();
    expect(screen.getByTestId("recipe-line2-bundled/qwen3-8b")).not.toHaveTextContent(/node|cluster/i);
  });

  it("says Cluster for a recipe that needs several nodes", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ cluster_only: true })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByText("Cluster")).toBeInTheDocument();
    expect(screen.queryByText("Single node")).not.toBeInTheDocument();
  });

  it("shows only Solo for a solo-only recipe", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ solo_only: true })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByText("Single node")).toBeInTheDocument();
    expect(screen.queryByText("Cluster")).not.toBeInTheDocument();
  });

  /** `engine_support` is the backend's verdict. An engine that cannot run the
   *  recipe, or that is switched off, must not appear on the card. */
  it("lists only the engines the backend says can run it", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({
          engine_support: [
            { engine: "vllm", supported: true, reason: "", enabled: true },
            { engine: "sglang", supported: false, reason: "recipe pins vllm", enabled: true },
            { engine: "trtllm", supported: true, reason: "", enabled: false },
          ],
        })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.queryByText(/sglang/)).not.toBeInTheDocument();
    expect(screen.queryByText(/trtllm/)).not.toBeInTheDocument();
    // One usable engine is not a choice, so no engine badge is drawn at all.
    expect(screen.queryByText(/vllm ·/)).not.toBeInTheDocument();
  });

  it("names the alternatives when more than one engine can run it", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({
          engine_support: [
            { engine: "vllm", supported: true, reason: "", enabled: true },
            { engine: "sglang", supported: true, reason: "", enabled: true },
          ],
        })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByText("vllm · sglang")).toBeInTheDocument();
  });

  /** Older payloads have no `engine_support`; the declared engine list is the
   *  only thing available and must still be shown. */
  it("falls back to the declared engines when the backend reports no verdict", () => {
    render(
      <RecipeCard onDeploy={vi.fn()} r={recipe()} isRunning={false} clusterBlocked={false} onSelect={vi.fn()} />,
    );
    expect(screen.getByText("vllm · sglang")).toBeInTheDocument();
  });

  it("names the source it knows, and stays quiet about an unknown one", () => {
    const { unmount } = render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ source: "oci" })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByText("oci")).toBeInTheDocument();
    unmount();

    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ source: "unknown" })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.queryByText("unknown")).not.toBeInTheDocument();
  });

  /** Resetting a customised recipe throws away local edits, so the button
   *  must not also open the drawer on its way. */
  it("resets a customised recipe without opening it", () => {
    const onSelect = vi.fn();
    const onReset = vi.fn();
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ is_customized: true })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={onSelect}
        onReset={onReset}
      />,
    );

    expect(screen.getByText("Custom")).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Reset to original"));
    expect(onReset).toHaveBeenCalledTimes(1);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("offers no reset for a recipe that was never customised", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe()}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
        onReset={vi.fn()}
      />,
    );
    expect(screen.queryByTitle("Reset to original")).not.toBeInTheDocument();
  });

  /** An OCI-installed recipe is the one source an operator can actually
   *  remove from here — everywhere else, removal used to mean a trip to the
   *  separate OCI Registry page. */
  /** Uninstall moved into the recipe's details, at the bottom: the card is
   *  only a way in. */
  it("offers no uninstall on the card, even for an OCI-installed recipe", () => {
    render(
      <RecipeCard onDeploy={vi.fn()} r={recipe({ source: "oci", name: "Qwen3-32B" })} isRunning={false} clusterBlocked={false} onSelect={vi.fn()} />,
    );
    expect(screen.queryByRole("button", { name: /Uninstall/ })).toBeNull();
  });

  /** A bundled recipe has nothing here to remove; the tooltip says so is
   *  deliberate, rather than leaving the absence of a delete to read as a
   *  bug. */
  it("hints that a bundled recipe is managed rather than offering a delete", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ source: "bundled" })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button", { name: /Uninstall/ })).not.toBeInTheDocument();
    expect(screen.getByTitle("Managed recipe — cannot be deleted")).toBeInTheDocument();
  });

  /** An id no source claims is `unknown`: nothing knows where it came from,
   *  so it gets neither the badge nor the managed hint that would claim
   *  otherwise. */
  it("neither manages nor labels a recipe whose source is unknown", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ source: "unknown" })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.queryByTitle("Managed recipe — cannot be deleted")).not.toBeInTheDocument();
  });

  it("offers neither an uninstall nor the managed hint for a custom recipe", () => {
    render(
      <RecipeCard onDeploy={vi.fn()}
        r={recipe({ source: "custom" })}
        isRunning={false}
        clusterBlocked={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button", { name: /Uninstall/ })).not.toBeInTheDocument();
    expect(screen.queryByTitle("Managed recipe — cannot be deleted")).not.toBeInTheDocument();
  });

  it("deploys without opening, and not where it cannot run or is only offered", async () => {
    const onDeploy = vi.fn();
    const onSelect = vi.fn();
    const r = { id: "x", name: "X", model: "m", description: "" } as unknown as RecipeSummary;
    const props = { r, isRunning: false, clusterBlocked: false, onSelect, onDeploy };
    const { rerender } = render(<RecipeCard {...props} />);
    await userEvent.click(screen.getByRole("button", { name: "Quick deploy X" }));
    expect(onDeploy).toHaveBeenCalledTimes(1);
    expect(onSelect).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Deploy X" }));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onDeploy).toHaveBeenCalledTimes(1);

    rerender(<RecipeCard {...props} notHere="no image" />);
    expect(screen.getByRole("button", { name: "Quick deploy X" })).toBeDisabled();
    rerender(<RecipeCard {...props} library={{ state: "available", offered: true, action: "install" }} />);
    expect(screen.queryByRole("button", { name: "Quick deploy X" })).toBeNull();
  });
});
