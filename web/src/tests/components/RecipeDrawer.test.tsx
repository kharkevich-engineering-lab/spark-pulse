/** The deploy drawer: what is offered, what is refused, and what is confirmed.
 *
 * The drawer is where a recipe becomes a deployment, so the properties that
 * matter are the ones that stop an operator doing the wrong thing: a recipe
 * already running cannot be deployed again, a cluster-only recipe on a solo
 * install says why rather than failing at the API, and resetting a
 * customization asks first because it is not undoable.
 */

import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import RecipeDrawer from "@/components/RecipeDrawer";
import type { RecipeDetail } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchEngines: vi.fn().mockResolvedValue({
    engines: ["vllm", "sglang"].map((engine) => ({
      key: `${engine}/default`,
      engine,
      variant: "default",
      version: "0.1.0",
      enabled: true,
      available: true,
    })),
  }),
  fetchModels: vi.fn().mockResolvedValue([]),
  fetchNodes: vi.fn().mockResolvedValue([]),
  planDeployment: vi.fn(),
  runPreflight: vi.fn(),
}));

vi.mock("@/components/LazyCodeEditor", () => ({
  default: ({ value }: { value: string }) => <textarea readOnly value={value} />,
}));

const RECIPE = {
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
  solo_only: false,
  cluster_only: false,
  is_customized: false,
  recipe_version: "2",
  engine: "vllm",
  engines: ["vllm"],
  source: "bundled",
  engine_support: [],
  min_nodes: null,
  engine_specs: {},
} as unknown as RecipeDetail;

function renderDrawer(props: Partial<React.ComponentProps<typeof RecipeDrawer>> = {}) {
  const onClose = vi.fn();
  const onError = vi.fn();
  const onDeploy = vi.fn().mockResolvedValue(undefined);
  const onSaveCustomization = vi.fn();
  const onReset = vi.fn().mockResolvedValue(undefined);
  const result = render(
    <MemoryRouter>
    <RecipeDrawer
      recipe={RECIPE}
      customization={{}}
      isRunning={false}
      clusterAvailable={false}
      onClose={onClose}
      onError={onError}
      onDeploy={onDeploy}
      onSaveCustomization={onSaveCustomization}
      onReset={onReset}
      {...props}
    />
    </MemoryRouter>,
  );
  return { ...result, onClose, onError, onDeploy, onSaveCustomization, onReset };
}

describe("RecipeDrawer", () => {
  it("names the recipe and its model in the header", () => {
    renderDrawer();
    expect(screen.getByRole("heading", { name: "Qwen3 8B" })).toBeInTheDocument();
    expect(screen.getByText("Qwen/Qwen3-8B")).toBeInTheDocument();
    // Chat is the default and says nothing.
    expect(screen.queryByTestId("serves-chip")).toBeNull();
  });

  it("says in the header when a recipe serves something other than chat", () => {
    renderDrawer({ recipe: { ...RECIPE, serves: "embedding" } as RecipeDetail });
    expect(screen.getByTestId("serves-chip")).toHaveTextContent("Embeddings");
  });

  it("deploys under the name the form holds and closes itself", async () => {
    const { onDeploy, onClose } = renderDrawer();

    await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

    await waitFor(() => expect(onDeploy).toHaveBeenCalled());
    expect(onDeploy.mock.calls[0][0]).toBe("Qwen3 8B");
    expect(onClose).toHaveBeenCalled();
  });

  /** The drawer used to send `params: {}` no matter what the deploy options
   *  showed, so the parallelism an operator set in the form never reached the
   *  create — and a two-node deploy was refused with no control that could
   *  fix it. */
  it("carries the parallelism the deploy options are showing", async () => {
    const recipe = {
      ...RECIPE,
      defaults: { tensor_parallel: 2, pipeline_parallel: 1 },
      params: { tensor_parallel: 2, pipeline_parallel: 1 },
    } as unknown as RecipeDetail;
    const { onDeploy } = renderDrawer({ recipe });

    await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

    await waitFor(() => expect(onDeploy).toHaveBeenCalled());
    expect(onDeploy.mock.calls[0][1]).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 });
  });

  it("reads, and does not deploy, a recipe that will not run on this fleet", () => {
    const recipe = {
      ...RECIPE,
      fit: { verdict: "wont_run", reason: "no amd64 image for vllm", engines: {} },
    } as unknown as RecipeDetail;
    renderDrawer({ recipe });

    expect(screen.getByTestId("recipe-not-here")).toHaveTextContent(
      "This recipe won't run on this fleet: no amd64 image for vllm.",
    );
    expect(screen.getByRole("button", { name: "Deploy" })).toBeDisabled();
  });

  it("carries a parallelism the operator raised by hand", async () => {
    const { onDeploy } = renderDrawer();

    await userEvent.click(screen.getByRole("button", { name: /deploy options/i }));
    const tp = await screen.findByLabelText("Tensor parallel");
    await userEvent.clear(tp);
    await userEvent.type(tp, "2");
    await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

    await waitFor(() => expect(onDeploy).toHaveBeenCalled());
    expect(onDeploy.mock.calls[0][1]).toMatchObject({ tensor_parallel: 2 });
  });

  /** A failed deploy has to reach the page's alert; a drawer that swallowed
   *  it would close on a deployment that never started. */
  it("hands a failed deploy to the page rather than closing quietly", async () => {
    const onDeploy = vi.fn().mockRejectedValue(new Error("port 9000 is taken"));
    const { onError, onClose } = renderDrawer({ onDeploy });

    await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

    await waitFor(() => expect(onError).toHaveBeenCalledWith("port 9000 is taken"));
    expect(onClose).not.toHaveBeenCalled();
  });

  it("refuses to deploy a recipe that is already running", () => {
    renderDrawer({ isRunning: true });
    expect(screen.getByRole("button", { name: "Deploy" })).toBeDisabled();
    expect(screen.getByText("Running")).toBeInTheDocument();
  });

  /** A cluster-only recipe on a solo install cannot start, and saying so in
   *  the drawer is cheaper than a 400 after the operator has clicked. */
  it("explains a cluster-only recipe on a solo install instead of letting it fail", () => {
    const clusterOnly = { ...RECIPE, cluster_only: true } as RecipeDetail;
    renderDrawer({ recipe: clusterOnly, clusterAvailable: false });

    expect(screen.getByText(/needs two or more nodes/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Join a node" })).toHaveAttribute("href", "/cluster");
    expect(screen.getByRole("button", { name: "Deploy" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Customize" })).toBeDisabled();
  });

  it("allows a cluster-only recipe once there are two nodes", () => {
    const clusterOnly = { ...RECIPE, cluster_only: true } as RecipeDetail;
    renderDrawer({ recipe: clusterOnly, clusterAvailable: true });

    expect(screen.queryByText(/needs two or more nodes/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Deploy" })).toBeEnabled();
  });

  it("offers Customize for a stock recipe and Edit custom for a customized one", () => {
    const { unmount } = renderDrawer();
    expect(screen.getByRole("button", { name: "Customize" })).toBeInTheDocument();
    unmount();

    renderDrawer({ customization: { model: "Qwen/Qwen3-32B" } });
    expect(screen.getByRole("button", { name: "Edit custom" })).toBeInTheDocument();
  });

  it("swaps Deploy for Save once editing starts, and hides the deploy options", async () => {
    renderDrawer();
    expect(screen.getByRole("button", { name: "Deploy options" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Customize" }));

    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Deploy" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Deploy options" })).not.toBeInTheDocument();
    // The engine is a per-deploy choice, not part of a customization.
    expect(screen.queryByLabelText("Engine")).not.toBeInTheDocument();
  });

  it("leaves edit mode once a save succeeds", async () => {
    renderDrawer({ customization: { model: "m" } });

    await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Deploy" })).toBeInTheDocument(),
    );
  });

  it("stays in edit mode and reports a save that failed", async () => {
    const onSaveCustomization = vi.fn().mockRejectedValue(new Error("disk full"));
    const { onError } = renderDrawer({ onSaveCustomization, customization: { model: "m" } });

    await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(onError).toHaveBeenCalledWith("disk full"));
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  /** Reset deletes a customization the operator may have spent an afternoon
   *  on, so it asks — and names the recipe it is about to revert. */
  it("asks before discarding a customization, and names it", async () => {
    const { onReset } = renderDrawer({ customization: { model: "m" } });

    await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
    await userEvent.click(screen.getByRole("button", { name: "Reset" }));

    expect(screen.getByText(/Reset "Qwen3 8B" to its original recipe\?/)).toBeInTheDocument();
    expect(onReset).not.toHaveBeenCalled();

    // The confirmation's own button, not the footer's Reset beside it.
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reset" }));
    await waitFor(() => expect(onReset).toHaveBeenCalled());
  });

  it("keeps the customization when the reset prompt is dismissed", async () => {
    const { onReset } = renderDrawer({ customization: { model: "m" } });

    await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
    await userEvent.click(screen.getByRole("button", { name: "Reset" }));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByText(/to its original recipe/)).not.toBeInTheDocument();
    expect(onReset).not.toHaveBeenCalled();
  });

  it("offers no Reset for a recipe that was never customized", async () => {
    renderDrawer({ customization: {} });
    await userEvent.click(screen.getByRole("button", { name: "Customize" }));
    expect(screen.queryByRole("button", { name: "Reset" })).not.toBeInTheDocument();
  });

  it("closes when the operator dismisses it", async () => {
    const { onClose } = renderDrawer();
    // The header's ✕ is the only button with no accessible name.
    const dismiss = screen
      .getAllByRole("button")
      .find((b) => b.textContent === "" && b.querySelector("svg.lucide-x"))!;
    await userEvent.click(dismiss);
    expect(onClose).toHaveBeenCalled();
  });

  /** The engine is the choice that most changes a deploy, so it sits with
   *  the recipe's own fields rather than inside the folded options panel. */
  it("picks the engine among the recipe's fields and deploys on it", async () => {
    const recipe = {
      ...RECIPE,
      engines: ["vllm", "sglang"],
      engine_support: ["vllm", "sglang"].map((engine) => ({ engine, supported: true, reason: "", enabled: true })),
    } as unknown as RecipeDetail;
    const { onDeploy } = renderDrawer({ recipe });
    const footer = screen.getByTestId("drawer-footer");
    expect(within(footer).queryByLabelText("Engine")).not.toBeInTheDocument();
    const select = screen.getByLabelText("Engine");
    await waitFor(() => expect(within(select).getByRole("option", { name: /sglang/ })).toBeInTheDocument());
    expect(within(select).getAllByRole("option")[0]).toHaveTextContent("vllm (recipe default)");

    await userEvent.selectOptions(select, "sglang/default");
    await userEvent.click(within(footer).getByRole("button", { name: "Deploy" }));

    await waitFor(() => expect(onDeploy).toHaveBeenCalled());
    expect(onDeploy.mock.calls[0][2]).toMatchObject({ engine: "sglang/default" });
  });

  it("shows no deploy affordance at all when the page offers no deploy", () => {
    renderDrawer({ onDeploy: undefined });
    expect(screen.queryByLabelText("Engine")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Deploy" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Deploy options" })).not.toBeInTheDocument();
  });
});
