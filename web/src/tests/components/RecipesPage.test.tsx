/** The recipes page: the catalogue, and the way to a recipe's own page.
 *
 * Deploying, customising and uninstalling moved to the recipe's page
 * (`RecipePage.test.tsx`). What is held here is what the list decides:
 *
 * * **A cluster-only recipe on a solo install is hidden, not broken.** It is
 *   collapsed behind a count rather than offered and then refused.
 * * **A recipe that will not run here is last, dimmed, with the reason.**
 * * **Choosing a recipe opens its page**, from a card, a table row or a custom
 *   file that lists as one.
 */

import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import RecipesPage from "@/pages/RecipesPage";
import type {
  CustomModInfo,
  CustomRecipeInfo,
  Deployment,
  ModSummary,
  RecipeDetail,
  RecipeSummary,
  Settings,
} from "@/lib/types";

vi.mock("@/lib/api", async () => {
  // `RecipesPage` narrows a failed create with `e instanceof ApiError`, so the
  // class has to be the real one — a stub would make every failure look like
  // a generic error and the pre-flight gate would never render.
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ApiError: actual.ApiError,
    fetchRecipes: vi.fn(),
    fetchRecipe: vi.fn(),
    fetchDeployments: vi.fn(),
    createDeployment: vi.fn(),
    memoryRefusal: () => null,
    failureText: (e: unknown) => (e instanceof Error ? e.message : null),
    scheduleDeploy: vi.fn(),
    fetchScheduledDeploys: vi.fn(() => Promise.resolve([])),
    fetchModelDownloads: vi.fn(() => Promise.resolve([])),
    fetchSettings: vi.fn(),
    fetchRecipeCustomization: vi.fn(),
    saveRecipeCustomization: vi.fn(),
    deleteRecipeCustomization: vi.fn(),
    fetchMods: vi.fn(),
    fetchMod: vi.fn(),
    listCustomRecipes: vi.fn(),
    saveCustomRecipe: vi.fn(),
    deleteCustomRecipe: vi.fn(),
    listCustomMods: vi.fn(),
    getCustomModFiles: vi.fn(),
    saveCustomModFiles: vi.fn(),
    deleteCustomMod: vi.fn(),
    getCustomRecipeContent: vi.fn(),
    importRecipes: vi.fn(),
    fetchEngines: vi.fn(),
    fetchModels: vi.fn(),
    fetchNodes: vi.fn(),
    fetchPlacement: vi.fn(() => Promise.resolve({ automatic: false })),
    planDeployment: vi.fn(),
    runPreflight: vi.fn(),
    uninstallOciRecipe: vi.fn(),
    fetchOciRegistries: vi.fn(),
    fetchOciCollections: vi.fn(),
    fetchOciCollectionState: vi.fn(),
    applyOciCollection: vi.fn(),
    fetchOciMeta: vi.fn(),
    fetchOciRegistryVersions: vi.fn(),
    fetchOciAutoUpdateSettings: vi.fn(),
    addOciRegistry: vi.fn(),
    updateOciRegistry: vi.fn(),
    removeOciRegistry: vi.fn(),
    testOciRegistry: vi.fn(),
    updateOciAutoUpdateSettings: vi.fn(),
    runOciAutoUpdate: vi.fn(),
  };
});

vi.mock("@/components/LazyCodeEditor", () => ({
  default: ({
    value,
    onChange,
  }: {
    value: string;
    onChange: (e: React.ChangeEvent<HTMLTextAreaElement>) => void;
  }) => <textarea aria-label="Recipe YAML" value={value} onChange={onChange} />,
}));

import {
  createDeployment,
  fetchScheduledDeploys,
  deleteCustomMod,
  deleteCustomRecipe,
  deleteRecipeCustomization,
  fetchDeployments,
  fetchEngines,
  fetchMod,
  fetchModels,
  fetchMods,
  fetchNodes,
  fetchRecipe,
  fetchRecipeCustomization,
  fetchRecipes,
  fetchSettings,
  getCustomModFiles,
  getCustomRecipeContent,
  listCustomMods,
  listCustomRecipes,
  saveCustomModFiles,
  saveCustomRecipe,
  saveRecipeCustomization,
  uninstallOciRecipe,
  fetchOciAutoUpdateSettings,
  fetchOciCollections,
  fetchOciMeta,
  fetchOciRegistries,
  fetchOciRegistryVersions,
} from "@/lib/api";

const summary = (over: Partial<RecipeSummary> = {}): RecipeSummary => ({
  id: "bundled/qwen3-8b",
  name: "Qwen3 8B",
  model: "Qwen/Qwen3-8B",
  container: "vllm-node",
  description: "Qwen3 at 8B, one GPU",
  solo_only: true,
  cluster_only: false,
  mods: [],
  defaults: {},
  is_customized: false,
  recipe_version: "2",
  engine: "vllm",
  engines: ["vllm"],
  params: {},
  source: "bundled",
  engine_support: [],
  ...over,
});

const detail = (over: Partial<RecipeDetail> = {}): RecipeDetail =>
  ({
    ...summary(),
    command: "",
    env: {},
    build_args: [],
    min_nodes: null,
    engine_specs: {},
    ...over,
  }) as RecipeDetail;

const SOLO = summary();
const CLUSTER_ONLY = summary({
  id: "bundled/big-mesh",
  name: "Big Mesh",
  solo_only: false,
  cluster_only: true,
});
const OCI_RECIPE = summary({
  id: "oci-Qwen3-32B",
  name: "Qwen3 32B",
  source: "oci",
});

const MOD: ModSummary = {
  id: "flash-attn",
  description: "Swap in the fused attention kernel",
  files: [{ name: "run.sh", kind: "script" }],
  has_patches: true,
};

/** A solo install: this machine and nothing else enrolled. */
const SETTINGS = {
  cluster: { available: false, node_count: 1 },
} as Settings;

/** The same install once a second Spark is enrolled. */
const CLUSTER_SETTINGS = {
  cluster: { available: true, node_count: 2 },
} as Settings;

const CUSTOM_RECIPE: CustomRecipeInfo = {
  id: "custom/mine",
  name: "Mine",
  filename: "mine.yaml",
  filepath: "/cfg/mine.yaml",
  created_at: 0,
};

const CUSTOM_MOD: CustomModInfo = {
  id: "custom/my-mod",
  name: "My Mod",
  description: "does a thing",
  filepath: "/cfg/mods/my-mod",
  has_run_sh: true,
};

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname}</p>;
}

/** The list at /recipes; a recipe's page is somewhere else, so it is only
 *  said where the router went. */
const renderPage = () =>
  render(
    <MemoryRouter initialEntries={["/recipes"]}>
      <Where />
      <Routes>
        <Route path="/recipes" element={<RecipesPage />} />
        <Route path="/recipes/*" element={<p>a recipe</p>} />
      </Routes>
    </MemoryRouter>,
  );

describe("RecipesPage", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(fetchRecipes).mockResolvedValue([SOLO]);
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(fetchSettings).mockResolvedValue(SETTINGS);
    vi.mocked(fetchMods).mockResolvedValue([MOD]);
    // No collections by default: the catalogue is the installed recipes.
    vi.mocked(fetchOciRegistries).mockResolvedValue([]);
    vi.mocked(fetchOciCollections).mockResolvedValue([]);
    vi.mocked(fetchOciMeta).mockResolvedValue([]);
    vi.mocked(fetchOciRegistryVersions).mockResolvedValue({ versions: [] });
    vi.mocked(fetchOciAutoUpdateSettings).mockResolvedValue({ enabled: false, overwrite_local: false });
    vi.mocked(fetchRecipe).mockResolvedValue(detail());
    vi.mocked(fetchRecipeCustomization).mockResolvedValue({});
    vi.mocked(listCustomRecipes).mockResolvedValue([CUSTOM_RECIPE]);
    vi.mocked(listCustomMods).mockResolvedValue([CUSTOM_MOD]);
    vi.mocked(getCustomModFiles).mockResolvedValue({
      files: { "run.sh": "#!/bin/bash\n" },
      id: CUSTOM_MOD.id,
    });
    vi.mocked(getCustomRecipeContent).mockResolvedValue({
      content: "name: Mine\n",
      id: CUSTOM_RECIPE.id,
    });
    vi.mocked(createDeployment).mockResolvedValue({} as Deployment);
    vi.mocked(saveRecipeCustomization).mockResolvedValue({});
    vi.mocked(deleteRecipeCustomization).mockResolvedValue({ deleted: true });
    vi.mocked(saveCustomRecipe).mockResolvedValue({ saved: true });
    vi.mocked(deleteCustomRecipe).mockResolvedValue({ deleted: true });
    vi.mocked(saveCustomModFiles).mockResolvedValue({ saved: true });
    vi.mocked(deleteCustomMod).mockResolvedValue({ deleted: true });
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [] } as never);
    vi.mocked(fetchModels).mockResolvedValue([]);
    vi.mocked(fetchNodes).mockResolvedValue([]);
    vi.mocked(fetchMod).mockResolvedValue({
      ...MOD,
      script: "#!/bin/bash\necho patched\n",
    });
    vi.mocked(uninstallOciRecipe).mockResolvedValue({
      success: true,
      recipe: "Qwen3-32B",
      action: "uninstalled",
    });
  });

  describe("opening a recipe", () => {
    it("goes to the recipe's page when its card is chosen, id with its slash and all", async () => {
      renderPage();

      await userEvent.click(await screen.findByText("Qwen3 8B"));

      expect(screen.getByTestId("where")).toHaveTextContent("/recipes/bundled/qwen3-8b");
      // The page reads the recipe itself: the list opens nothing.
      expect(fetchRecipe).not.toHaveBeenCalled();
    });

    it("escapes what is not safe in an id, and keeps the slash", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([summary({ id: "custom/my recipe#1", name: "Odd" })]);
      renderPage();

      await userEvent.click(await screen.findByText("Odd"));

      expect(screen.getByTestId("where")).toHaveTextContent("/recipes/custom/my%20recipe%231");
    });

    it("opens no panel beside the list", async () => {
      renderPage();
      await userEvent.click(await screen.findByText("Qwen3 8B"));

      expect(screen.queryByTestId("drawer-footer")).not.toBeInTheDocument();
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    /** `?recipe=<id>` used to open a drawer here; the palette links to the page. */
    it("ignores a recipe named in the query, which is no longer an address", async () => {
      render(
        <MemoryRouter initialEntries={["/recipes?recipe=" + encodeURIComponent(SOLO.id)]}>
          <Where />
          <Routes>
            <Route path="/recipes" element={<RecipesPage />} />
          </Routes>
        </MemoryRouter>,
      );
      await screen.findByText("Qwen3 8B");

      expect(fetchRecipe).not.toHaveBeenCalled();
      expect(screen.getByTestId("where")).toHaveTextContent(/^\/recipes$/);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  describe("listing", () => {
    it("lists each recipe with what it runs and where", async () => {
      renderPage();

      expect(await screen.findByText("Qwen3 8B")).toBeInTheDocument();
      expect(screen.getByText("Qwen3 at 8B, one GPU")).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: /All \(1\)/ })).toBeInTheDocument();
    });

    it("marks a recipe that is already running", async () => {
      vi.mocked(fetchDeployments).mockResolvedValue([
        { id: "d1", recipe_id: SOLO.id, status: "running" } as Deployment,
      ]);
      renderPage();

      expect(await screen.findByText("Running")).toBeInTheDocument();
    });

    /** A cluster-only recipe cannot start on a solo install, so it is folded
     *  away behind a count rather than offered and then refused. */
    it("folds cluster-only recipes away on a solo install", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, CLUSTER_ONLY]);
      renderPage();

      await screen.findByText("Qwen3 8B");
      expect(screen.queryByText("Big Mesh")).not.toBeInTheDocument();

      await userEvent.click(
        screen.getByRole("button", { name: /Show 1 recipe that doesn't run here/ }),
      );
      expect(screen.getByText("Big Mesh")).toBeInTheDocument();
      expect(screen.getByText("Cluster only")).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: /Hide 1 recipe that doesn't run here/ }));
      expect(screen.queryByText("Big Mesh")).not.toBeInTheDocument();
    });

    /** A console lists recipes as rows on a wide screen, the unavailable
     *  ones folded into a second table. */
    it("lists recipes as a table on a wide screen, opening the recipe's page from a row", async () => {
      Object.defineProperty(window, "innerWidth", { writable: true, configurable: true, value: 1400 });
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, CLUSTER_ONLY]);
      renderPage();

      const table = await screen.findByTestId("recipes-table");
      expect(within(table).getByText("Qwen3 8B")).toBeInTheDocument();
      await userEvent.click(
        screen.getByRole("button", { name: /Show 1 recipe that doesn't run here/ }),
      );
      const folded = screen.getByTestId("recipes-table-unavailable");
      expect(within(folded).getByText("Cluster only")).toBeInTheDocument();

      await userEvent.click(within(table).getByRole("button", { name: "Qwen3 8B" }));
      expect(screen.getByTestId("where")).toHaveTextContent("/recipes/bundled/qwen3-8b");
    });

    it("narrows the list by source and by search", async () => {
      const user = userEvent.setup();
      vi.mocked(fetchRecipes).mockResolvedValue([
        SOLO,
        OCI_RECIPE,
        summary({ id: "custom-mine", name: "Mine Deployable", source: "custom", engines: ["sglang"] }),
      ]);
      renderPage();
      await screen.findByText("Qwen3 8B");
      expect(screen.getByRole("tab", { name: /^All \(3\)/ })).toBeInTheDocument();
      const source = screen.getByRole("combobox", { name: "Source" });
      expect(within(source).getByRole("option", { name: "Collections (1)" })).toBeInTheDocument();

      await user.selectOptions(source, "oci");
      expect(screen.getByText("Qwen3 32B")).toBeInTheDocument();
      expect(screen.queryByText("Qwen3 8B")).toBeNull();

      await user.selectOptions(source, "bundled");
      expect(screen.getByText("Qwen3 8B")).toBeInTheDocument();
      expect(screen.queryByText("Qwen3 32B")).toBeNull();

      await user.selectOptions(source, "all");
      await user.type(screen.getByRole("searchbox", { name: "Filter recipes" }), "sglang");
      expect(screen.getByText("Mine Deployable")).toBeInTheDocument();
      expect(screen.queryByText("Qwen3 8B")).toBeNull();

      await user.type(screen.getByRole("searchbox", { name: "Filter recipes" }), " nothing");
      expect(screen.getByText("Nothing matches.")).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Clear" }));
      expect(screen.getByText("Qwen3 8B")).toBeInTheDocument();
    });

    it("says nothing matches in the wide table too", async () => {
      const user = userEvent.setup();
      Object.defineProperty(window, "innerWidth", { writable: true, configurable: true, value: 1400 });
      renderPage();
      await screen.findByTestId("recipes-table");
      await user.type(screen.getByRole("searchbox", { name: "Filter recipes" }), "zzz");
      expect(within(screen.getByTestId("recipes-table")).getByText("Nothing matches.")).toBeInTheDocument();
    });

    /** "Download and deploy" used to leave the card looking untouched while
     *  the model downloaded and the deploy waited behind it. */
    it("marks a recipe whose deploy is waiting on its model as queued", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO]);
      vi.mocked(fetchScheduledDeploys).mockResolvedValue([
        {
          id: "s-1", model: "m", download_job_id: "j", status: "waiting", name: "n",
          recipe_id: SOLO.id, request: {}, deployment_id: "", error: "", created_at: "", finished_at: "",
        },
      ] as never);
      renderPage();

      expect(await screen.findByTestId(`queued-${SOLO.id}`)).toHaveTextContent("Queued");
      vi.mocked(fetchScheduledDeploys).mockResolvedValue([]);
    });

    /** The x86 lab: every bundled engine image is arm64-only (#172). */
    describe("on a fleet the recipe has no image for", () => {
      const NO_AMD64 = {
        ...SOLO,
        id: "vllm-only",
        name: "Arm Only",
        fit: { verdict: "wont_run" as const, reason: "no amd64 image for vllm", engines: {} },
      };
      const RUNS = { ...SOLO, fit: { verdict: "runs" as const, reason: "", engines: { vllm: ["default"] } } };

      it("shows only what runs here, and says how many it folded away", async () => {
        vi.mocked(fetchRecipes).mockResolvedValue([NO_AMD64, RUNS]);
        renderPage();

        await screen.findByText("Qwen3 8B");
        expect(screen.queryByText("Arm Only")).not.toBeInTheDocument();
        expect(screen.getByRole("button", { name: /Show 1 recipe that doesn't run here/ })).toBeInTheDocument();
        // A cluster hint for a recipe that is not about the cluster would
        // send the operator to the wrong page.
        expect(screen.queryByText(/Add a node/)).not.toBeInTheDocument();
      });

      it("says so when nothing in the catalogue runs here", async () => {
        vi.mocked(fetchRecipes).mockResolvedValue([NO_AMD64]);
        renderPage();

        expect(await screen.findByTestId("nothing-runs-here")).toHaveTextContent(
          /Nothing in this catalogue runs on this fleet yet/,
        );
      });

      it("draws it last, dimmed, with the reason, and still lets it be opened", async () => {
        vi.mocked(fetchRecipes).mockResolvedValue([NO_AMD64, RUNS]);
        renderPage();
        await screen.findByText("Qwen3 8B");
        await userEvent.click(screen.getByRole("button", { name: /Show 1 recipe that doesn't run here/ }));

        const names = screen.getAllByText(/Qwen3 8B|Arm Only/).map((e) => e.textContent);
        expect(names.indexOf("Arm Only")).toBeGreaterThan(names.indexOf("Qwen3 8B"));
        expect(screen.getByTestId("not-here-vllm-only")).toHaveTextContent("Won't run here: no amd64 image for vllm");
        const card = screen.getByText("Arm Only").closest("[role='button']");
        expect(card).not.toBeNull();
        expect(card).toHaveClass("opacity-60");
      });
    });

    /** What decides is the count of nodes, and the page says so rather than
     *  naming a setting: there is no switch to hunt for. */
    it("says how many nodes there are and where to join one", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, CLUSTER_ONLY]);
      renderPage();

      await screen.findByText("Qwen3 8B");

      expect(
        screen.getByText(/Cluster recipes need two or more nodes\. You have 1\./),
      ).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Join a node" })).toHaveAttribute(
        "href",
        "/cluster",
      );
      expect(screen.queryByText(/Force cluster mode/)).not.toBeInTheDocument();
    });

    /** The defect this page had: a healthy two-node cluster still filed every
     *  multi-node recipe under "unavailable" until a switch was found. */
    it("offers every recipe once a second node is enrolled", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, CLUSTER_ONLY]);
      vi.mocked(fetchSettings).mockResolvedValue(CLUSTER_SETTINGS);
      renderPage();

      expect(await screen.findByText("Big Mesh")).toBeInTheDocument();
      expect(screen.queryByText(/unavailable recipe/)).not.toBeInTheDocument();
    });

    it("points at Settings when there are no recipes at all", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([]);
      renderPage();

      expect(await screen.findByText("No recipes found.")).toBeInTheDocument();
      expect(
        screen.getByText(/install a collection from a registry/),
      ).toBeInTheDocument();
    });

    it("surfaces a recipe list the backend could not produce", async () => {
      vi.mocked(fetchRecipes).mockRejectedValue(new Error("recipes dir unreadable"));
      renderPage();

      expect(await screen.findByRole("alert")).toHaveTextContent("Could not read the recipes: recipes dir unreadable");
    });
  });

  describe("an OCI recipe", () => {
    it("is uninstalled from its own page, not from the list", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, OCI_RECIPE]);
      renderPage();
      await screen.findByText("Qwen3 8B");

      expect(screen.queryByRole("button", { name: /Uninstall/ })).toBeNull();
    });

    it("offers no uninstall for a bundled recipe, only the managed hint", async () => {
      renderPage();
      const card = (await screen.findByText("Qwen3 8B")).closest('[role="button"]')!;

      expect(within(card as HTMLElement).queryByRole("button", { name: /Uninstall/ })).not.toBeInTheDocument();
      expect(card).toHaveAttribute("title", "Managed recipe — cannot be deleted");
    });
  });

  describe("customization", () => {
    /** Reset deletes work the operator did by hand, so the card's reset
     *  affordance asks before it calls the API. */
    it("asks before resetting a customized recipe from its card", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([summary({ is_customized: true })]);
      renderPage();
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getByRole("button", { name: "Reset to original" }));
      expect(
        screen.getByText(/Reset "Qwen3 8B" to its original recipe\?/),
      ).toBeInTheDocument();
      expect(deleteRecipeCustomization).not.toHaveBeenCalled();

      await userEvent.click(screen.getByRole("button", { name: "Reset" }));
      await waitFor(() =>
        expect(deleteRecipeCustomization).toHaveBeenCalledWith("bundled/qwen3-8b"),
      );
    });

    it("reports a reset the backend refused", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([summary({ is_customized: true })]);
      vi.mocked(deleteRecipeCustomization).mockRejectedValue(new Error("nothing to reset"));
      renderPage();
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getByRole("button", { name: "Reset to original" }));
      await userEvent.click(screen.getByRole("button", { name: "Reset" }));

      expect(await screen.findByText("nothing to reset")).toBeInTheDocument();
    });
  });

  describe("the Custom filter", () => {
    const enterCustomMode = async () => {
      await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Source" }), "custom");
      await waitFor(() => expect(listCustomRecipes).toHaveBeenCalled());
    };

    it("swaps the bundled recipes for the operator's own", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");

      await enterCustomMode();

      expect(await screen.findByText("Mine")).toBeInTheDocument();
      expect(screen.getByText("mine.yaml")).toBeInTheDocument();
      expect(screen.queryByText("Qwen3 8B")).not.toBeInTheDocument();
    });

    it("quick-deploys a custom file as the recipe it lists as, with its defaults", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, summary({ id: "custom-mine", name: "Mine", source: "custom" })]);
      vi.mocked(fetchRecipe).mockResolvedValue({ ...detail(), id: "custom-mine", name: "Mine" });
      vi.mocked(createDeployment).mockResolvedValue({ id: "d9" } as Deployment);
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      const files = within(await screen.findByTestId("custom-recipe-files"));
      await userEvent.click(await files.findByRole("button", { name: "Quick deploy Mine" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalledWith(expect.objectContaining({ recipe_id: "custom-mine" })));
      expect(await screen.findByTestId("where")).toHaveTextContent("/jobs/d9");
    });

    it("asks before it starts a second copy of a running recipe", async () => {
      vi.mocked(fetchDeployments).mockResolvedValue([{ id: "d1", recipe_id: SOLO.id, status: "running" } as Deployment]);
      vi.mocked(createDeployment).mockRejectedValue(new Error("no node answers"));
      renderPage();
      await screen.findByText("Running");

      await userEvent.click(screen.getByRole("button", { name: "Quick deploy Qwen3 8B" }));
      const ask = within(await screen.findByRole("dialog"));
      expect(createDeployment).not.toHaveBeenCalled();
      await userEvent.click(ask.getByRole("button", { name: "Deploy" }));

      expect(await screen.findByText("no node answers")).toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(1);
    });

    it("opens the page of the recipe a custom file lists as", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, summary({ id: "custom-mine", name: "Mine", source: "custom" })]);
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();
      const files = within(await screen.findByTestId("custom-recipe-files"));
      await userEvent.click(await files.findByRole("button", { name: "Deploy Mine" }));
      expect(screen.getByTestId("where")).toHaveTextContent("/recipes/custom-mine");
    });

    it("edits a custom file in its own editor", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, summary({ id: "custom-mine", name: "Mine", source: "custom" })]);
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByRole("button", { name: "Edit Mine" }));
      expect(await screen.findByLabelText("Recipe YAML")).toBeInTheDocument();
    });

    it("says there are none rather than showing an empty grid", async () => {
      vi.mocked(listCustomRecipes).mockResolvedValue([]);
      vi.mocked(listCustomMods).mockResolvedValue([]);
      renderPage();
      await screen.findByText("Qwen3 8B");

      await enterCustomMode();

      expect(await screen.findByText("No custom recipes")).toBeInTheDocument();
    });

    /** The dead end this fixes: the "New recipe" button used to be rendered
     *  inside `{customRecipes.length > 0 && …}`, so the state everybody starts
     *  in offered no way to create the first one — an empty page saying
     *  "create a new recipe to get started" beside no button that would. */
    it("offers to create the first recipe when there are none", async () => {
      vi.mocked(listCustomRecipes).mockResolvedValue([]);
      vi.mocked(listCustomMods).mockResolvedValue([]);
      renderPage();
      await screen.findByText("Qwen3 8B");

      await enterCustomMode();

      await screen.findByText("No custom recipes");
      expect(screen.getByRole("button", { name: /New recipe/ })).toBeInTheDocument();
    });

    it("still offers to create one when some already exist", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");

      await enterCustomMode();

      await screen.findByText("Mine");
      expect(screen.getByRole("button", { name: /New recipe/ })).toBeInTheDocument();
    });

    it("surfaces a custom directory it could not read", async () => {
      vi.mocked(listCustomRecipes).mockRejectedValue(new Error("config dir missing"));
      renderPage();
      await screen.findByText("Qwen3 8B");

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Source" }), "custom");

      expect(await screen.findByText("config dir missing")).toBeInTheDocument();
    });

    it("edits a custom recipe's YAML and writes it back", async () => {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) }));
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByText("Mine"));
      const editor = await screen.findByLabelText("Recipe YAML");
      await waitFor(() => expect(editor).toHaveValue("name: Mine\n"));
      await userEvent.clear(editor);
      await userEvent.type(editor, "name: Renamed");
      await userEvent.click(screen.getByRole("button", { name: /Save/ }));

      await waitFor(() =>
        expect(saveCustomRecipe).toHaveBeenCalledWith("custom/mine", "name: Renamed"),
      );
      vi.unstubAllGlobals();
    });

    it("deletes a custom recipe once the operator confirms", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByText("Mine"));
      await screen.findByLabelText("Recipe YAML");
      // The drawer's own control, not the card's — the card names what it
      // deletes ("Delete Mine"), this one sits beside Save.
      await userEvent.click(screen.getByRole("button", { name: /^Delete$/ }));
      await userEvent.click(screen.getAllByRole("button", { name: "Delete" }).at(-1)!);

      await waitFor(() => expect(deleteCustomRecipe).toHaveBeenCalledWith("custom/mine"));
    });

    /** The editor drawer has had a delete since custom recipes existed, but it
     *  is two clicks and a scroll from the card, so the list looked as though
     *  what it created could not be removed. */
    it("deletes a custom recipe from its card, after confirming", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByRole("button", { name: "Delete Mine" }));
      expect(deleteCustomRecipe).not.toHaveBeenCalled();
      await userEvent.click(screen.getAllByRole("button", { name: "Delete" }).at(-1)!);

      await waitFor(() => expect(deleteCustomRecipe).toHaveBeenCalledWith("custom/mine"));
    });

    /** The lab: a custom recipe deleted in Custom mode was still on the grid
     *  after switching back, because only Custom mode's own list was re-read. */
    it("re-reads the recipe grid after a custom recipe is deleted", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();
      const before = vi.mocked(fetchRecipes).mock.calls.length;

      await userEvent.click(await screen.findByRole("button", { name: "Delete Mine" }));
      await userEvent.click(screen.getAllByRole("button", { name: "Delete" }).at(-1)!);

      await waitFor(() => expect(vi.mocked(fetchRecipes).mock.calls.length).toBeGreaterThan(before));
    });

    it("says why a delete from the card failed", async () => {
      vi.mocked(deleteCustomRecipe).mockRejectedValueOnce(new Error("permission denied"));
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByRole("button", { name: "Delete Mine" }));
      await userEvent.click(screen.getAllByRole("button", { name: "Delete" }).at(-1)!);

      expect(await screen.findByText("permission denied")).toBeInTheDocument();
    });

    it("reports a custom recipe the drawer could not read", async () => {
      vi.mocked(getCustomRecipeContent).mockRejectedValue(new Error("mine.yaml is gone"));
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByText("Mine"));

      expect(await screen.findByText("mine.yaml is gone")).toBeInTheDocument();
    });

    it("closes a custom recipe drawer without writing anything", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();
      await userEvent.click(await screen.findByText("Mine"));
      await screen.findByLabelText("Recipe YAML");

      await userEvent.click(
        screen
          .getAllByRole("button")
          .find((b) => b.textContent === "" && b.querySelector("svg.lucide-x"))!,
      );

      expect(screen.queryByLabelText("Recipe YAML")).not.toBeInTheDocument();
      expect(saveCustomRecipe).not.toHaveBeenCalled();
    });

    /** The list is read from disk, so a newly written recipe only appears
     *  once the page re-reads it — the modal closing is not enough. */
    it("re-reads the custom directory after a new recipe is written", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) }),
      );
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();
      const before = vi.mocked(listCustomRecipes).mock.calls.length;

      await userEvent.click(await screen.findByRole("button", { name: /New recipe/ }));
      const zone = screen.getByText(/Drag and drop a YAML file here/).parentElement!;
      fireEvent.drop(zone, {
        dataTransfer: {
          files: [new File(["name: Fresh\n"], "fresh.yaml", { type: "text/yaml" })],
        },
      });
      await screen.findByRole("heading", { name: "Preview the recipe" });
      await userEvent.click(screen.getByRole("button", { name: /Save recipe/ }));

      await waitFor(() =>
        expect(vi.mocked(listCustomRecipes).mock.calls.length).toBeGreaterThan(before),
      );
      expect(screen.queryByRole("heading", { name: "Preview the recipe" })).not.toBeInTheDocument();
      vi.unstubAllGlobals();
    });

    it("abandons the new-recipe form without writing anything", async () => {
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByRole("button", { name: /New recipe/ }));
      expect(screen.getByRole("heading", { name: "Upload a recipe" })).toBeInTheDocument();

      await userEvent.click(screen.getAllByRole("button", { name: "Cancel" })[0]);
      expect(screen.queryByRole("heading", { name: "Upload a recipe" })).not.toBeInTheDocument();
    });
  });
});
