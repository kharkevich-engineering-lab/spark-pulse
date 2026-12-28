/** The recipes page: the deploy an operator starts, and the gate that stops it.
 *
 * This is the only page a deployment is started from, so the properties held
 * here are the ones that decide whether a deploy happens at all:
 *
 * * **A blocked pre-flight is a report, not an alert.** A 409 carries the
 *   same checks the preview showed plus a stop sign; reducing it to a
 *   one-line "Error" would take away the only thing that tells the operator
 *   which node to go and fix. Every other failure *is* a one-line alert.
 * * **"Deploy anyway" re-issues the same deploy.** Same name, same nodes,
 *   same engine — only `skip_preflight` differs. An override that quietly
 *   changed the deployment would be worse than no override.
 * * **A cluster-only recipe on a solo install is hidden, not broken.** It is
 *   collapsed behind a count rather than offered and then refused.
 */

import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useNavigate } from "react-router-dom";
import RecipesPage from "@/pages/RecipesPage";
import type {
  CustomModInfo,
  CustomRecipeInfo,
  Deployment,
  ModSummary,
  PreflightReport,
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
  ApiError,
  createDeployment,
  fetchScheduledDeploys,
  scheduleDeploy,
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

const blockedReport = (): PreflightReport => ({
  verdict: "blocked",
  summary: "blocked: 1 check failed on spark-02",
  can_proceed: false,
  delays: false,
  estimated_transfer_bytes: 0,
  counts: { pass: 8, warn: 0, fail: 1 },
  nodes: [
    { id: "peer-1", label: "spark-02", address: "10.0.0.11", is_control_plane: false, ranks: [1] },
  ],
  checks: [],
  blocking: [
    {
      id: "docker",
      title: "Docker",
      node: "spark-02",
      node_id: "peer-1",
      status: "fail",
      observed: "docker is not installed on spark-02",
      remedy: "Install Docker on spark-02 and add the spark user to the docker group.",
      delay_bytes: 0,
      costs_time: false,
      detail: {},
    },
  ],
  delaying: [],
  advisories: [],
  plan: {
    recipe_id: "bundled/qwen3-8b",
    engine: "vllm",
    variant: "default",
    image_ref: "ghcr.io/acme/vllm:0.1.0",
    model: "Qwen/Qwen3-8B",
    port: 9000,
    rendezvous_port: 29501,
    node_count: 2,
  },
  checked_at: "2026-01-01T00:00:00Z",
});

/** The 409 the create endpoint returns when the pre-flight gate stops it. */
const gateError = (report: PreflightReport) =>
  new ApiError(409, "API 409: docker is missing on spark-02", {
    detail: { message: "docker is missing on spark-02", preflight: report },
  });

/** The 400 a create returns when the model has not been downloaded. */
const missingModelError = (model = "unsloth/Qwen3-27B-NVFP4") =>
  new ApiError(400, `API 400: model '${model}' is not in the local catalogue`, {
    detail: {
      message: `model '${model}' is not in the local catalogue; download it first or deploy with allow_missing_model`,
      missing_model: { model, recipe_id: "bundled/qwen3-8b", name: "qwen3-8b" },
    },
  });

const memoryFitError = () =>
  new ApiError(400, "API 400: recipe 'x' will not fit here by memory", {
    detail: {
      message: "recipe 'x' will not fit here by memory: needs ~62 GB, 18 GB on spark-01. To start it anyway, set skip_memory_fit",
      memory_fit: { reason: "needs ~62 GB, 18 GB on spark-01" },
    },
  });

/** The page needs a router: the cluster hint links to /cluster and /settings. */
const renderPage = () => render(<MemoryRouter><RecipesPage /></MemoryRouter>);

const openDeployDrawer = async (name = "Qwen3 8B") => {
  await userEvent.click(await screen.findByText(name));
  return screen.findByRole("heading", { name });
};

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

  /** `?recipe=<id>` is how the command palette opens a recipe's drawer. */
  it("opens the drawer of the recipe a link names", async () => {
    render(
      <MemoryRouter initialEntries={["/recipes?recipe=" + encodeURIComponent(SOLO.id)]}>
        <RecipesPage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(fetchRecipe).toHaveBeenCalledWith(SOLO.id));
    expect(await screen.findByTestId("drawer-footer")).toBeInTheDocument();
  });

  /** The drawer is one component for every recipe; its form state must not
   *  outlive the recipe it was filled in for. */
  it("does not carry one recipe's options into the next a link opens", async () => {
    const OTHER = summary({ id: "bundled/other", name: "Other" });
    vi.mocked(fetchRecipes).mockResolvedValue([SOLO, OTHER]);
    vi.mocked(fetchRecipe).mockImplementation((id: string) =>
      Promise.resolve(detail({ id, name: id === OTHER.id ? "Other" : "Qwen3 8B" })),
    );
    const Go = () => {
      const navigate = useNavigate();
      return <button onClick={() => navigate("/recipes?recipe=" + encodeURIComponent(OTHER.id))}>go</button>;
    };
    render(
      <MemoryRouter initialEntries={["/recipes"]}>
        <Go />
        <RecipesPage />
      </MemoryRouter>,
    );
    await openDeployDrawer();
    await userEvent.click(screen.getByRole("button", { name: /deploy options/i }));
    await userEvent.type(screen.getByLabelText("Extra args"), "--foo");

    await userEvent.click(screen.getByRole("button", { name: "go" }));
    await screen.findByRole("heading", { name: "Other" });
    await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

    await waitFor(() => expect(createDeployment).toHaveBeenCalled());
    expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({ recipe_id: OTHER.id });
    expect(vi.mocked(createDeployment).mock.calls[0][0].extra_args).toBeUndefined();
  });

  it("ignores a link to a recipe it does not have", async () => {
    render(
      <MemoryRouter initialEntries={["/recipes?recipe=nope"]}>
        <RecipesPage />
      </MemoryRouter>,
    );
    await screen.findByText("Qwen3 8B");
    expect(fetchRecipe).not.toHaveBeenCalled();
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
    it("lists recipes as a table on a wide screen, opening the drawer from a row", async () => {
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
      await waitFor(() => expect(fetchRecipe).toHaveBeenCalledWith(SOLO.id));
      expect(await screen.findByTestId("drawer-footer")).toBeInTheDocument();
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

  /** The gap this whole feature closes: an OCI-installed recipe used to be
   *  removable only from the separate OCI Registry page. */
  describe("uninstalling an OCI recipe", () => {
    it("offers an uninstall action and calls the API with the installed filename", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, OCI_RECIPE]);
      renderPage();
      await screen.findByText("Qwen3 8B");

      // From the recipe's details, at the bottom — the card has no trash icon.
      expect(screen.queryByRole("button", { name: "Uninstall Qwen3 32B" })).toBeNull();
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ id: OCI_RECIPE.id, name: "Qwen3 32B", source: "oci" }));
      await openDeployDrawer("Qwen3 32B");
      await userEvent.click(within(screen.getByTestId("drawer-footer")).getByRole("button", { name: "Uninstall" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Uninstall" }));

      await waitFor(() => expect(uninstallOciRecipe).toHaveBeenCalledWith("Qwen3-32B"));
      // The recipe is gone from the list the moment the backend confirms it,
      // not just from whatever the card happened to be showing.
      await waitFor(() => expect(fetchRecipes).toHaveBeenCalledTimes(2));
    });

    it("asks before uninstalling, and does nothing on cancel", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, OCI_RECIPE]);
      renderPage();
      await screen.findByText("Qwen3 8B");

      vi.mocked(fetchRecipe).mockResolvedValue(detail({ id: OCI_RECIPE.id, name: "Qwen3 32B", source: "oci" }));
      await openDeployDrawer("Qwen3 32B");
      await userEvent.click(within(screen.getByTestId("drawer-footer")).getByRole("button", { name: "Uninstall" }));
      expect(screen.getByText(/Qwen3 32B is removed from disk/)).toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(uninstallOciRecipe).not.toHaveBeenCalled();
    });

    it("reports a failed uninstall without removing the card", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, OCI_RECIPE]);
      vi.mocked(uninstallOciRecipe).mockRejectedValue(new Error("recipe is in use"));
      renderPage();
      await screen.findByText("Qwen3 8B");

      vi.mocked(fetchRecipe).mockResolvedValue(detail({ id: OCI_RECIPE.id, name: "Qwen3 32B", source: "oci" }));
      await openDeployDrawer("Qwen3 32B");
      await userEvent.click(within(screen.getByTestId("drawer-footer")).getByRole("button", { name: "Uninstall" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Uninstall" }));

      expect(await screen.findByText("recipe is in use")).toBeInTheDocument();
      expect(screen.getByText("Qwen3 32B")).toBeInTheDocument();
    });

    it("offers no uninstall for a bundled recipe, only the managed hint", async () => {
      renderPage();
      const card = (await screen.findByText("Qwen3 8B")).closest('[role="button"]')!;

      expect(within(card as HTMLElement).queryByRole("button", { name: /Uninstall/ })).not.toBeInTheDocument();
      expect(card).toHaveAttribute("title", "Managed recipe — cannot be deleted");
    });
  });

  describe("deploying", () => {
    it("creates the deployment the drawer describes and closes it", async () => {
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({
        recipe_id: "bundled/qwen3-8b",
        name: "Qwen3 8B",
      });
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: "Deploy" })).not.toBeInTheDocument(),
      );
    });

    /** The create body used to carry `params: {}`, so a two-node deploy went
     *  out at the recipe's `tensor_parallel: 1` and the server refused it —
     *  with no control anywhere in the UI that could have raised it. */
    it("carries the parallelism and the nodes the deploy form is showing", async () => {
      vi.mocked(fetchNodes).mockResolvedValue([
        {
          id: "control-1",
          name: "spark-01",
          address: "192.168.1.100",
          is_control_plane: true,
        },
        { id: "peer-1", name: "spark-02", address: "10.0.0.11", is_control_plane: false },
      ] as never);
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({ solo_only: false, params: { tensor_parallel: 2, pipeline_parallel: 1 } }),
      );
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: /deploy options/i }));
      await userEvent.click(await screen.findByLabelText(/spark-02/));
      await userEvent.click(screen.getByLabelText(/spark-01/));
      // Picking both proposed the shape that fits, so this is a deploy the
      // operator can actually make without editing a recipe file.
      await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2));

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({
        recipe_id: "bundled/qwen3-8b",
        nodes: ["192.168.1.100", "10.0.0.11"],
        params: { tensor_parallel: 2, pipeline_parallel: 1 },
      });
    });

    it("reduces an ordinary failure to one line the operator can read", async () => {
      vi.mocked(createDeployment).mockRejectedValue(
        new ApiError(400, "API 400: port 9000 is already bound", { detail: "port 9000" }),
      );
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      expect(await screen.findByText("API 400: port 9000 is already bound")).toBeInTheDocument();
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
      // The drawer stays: closing it would lose the options typed into it.
      expect(screen.getByRole("button", { name: "Deploy" })).toBeInTheDocument();
    });

    it("shows the pre-flight report, not an alert, when the gate refuses", async () => {
      vi.mocked(createDeployment).mockRejectedValue(gateError(blockedReport()));
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      const modal = await screen.findByTestId("preflight-block-modal");
      expect(
        within(modal).getByRole("heading", { name: "Pre-flight blocked this deploy" }),
      ).toBeInTheDocument();
      // The report names the node and what to do about it — the whole point
      // of showing the report rather than the message.
      expect(within(modal).getByText("spark-02")).toBeInTheDocument();
      expect(within(modal).getByText(/Install Docker on spark-02/)).toBeInTheDocument();
      expect(within(modal).getByTestId("preflight-verdict")).toHaveTextContent("Blocked");
    });

    /** The override has to survive the drawer closing under it. The drawer
     *  calls `onClose()` the moment `onDeploy` resolves, and a gated create
     *  *resolves* — the page handles the 409 itself rather than rethrowing —
     *  so by the time the report is on screen the drawer is gone. The blocked
     *  deploy therefore has to carry its own recipe; reading it back off the
     *  page's selection left this button doing nothing at all. */
    it("re-issues the identical deploy with the gate skipped", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(gateError(blockedReport()))
        .mockResolvedValueOnce({ id: "d-1" } as unknown as Deployment);
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("preflight-block-modal");

      // The drawer stays under the dialog until the deploy goes through.
      expect(screen.getByRole("button", { name: "Deploy options" })).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalledTimes(2));
      const [first, second] = vi.mocked(createDeployment).mock.calls.map(([body]) => body);
      // Same deploy, one flag different. An override that quietly changed the
      // recipe, the name or the nodes would be worse than no override.
      expect(second).toEqual({ ...first, skip_preflight: true });
      await waitFor(() =>
        expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument(),
      );
      expect(screen.queryByRole("button", { name: "Deploy options" })).not.toBeInTheDocument();
    });

    it("falls back to a plain alert when even the override is refused", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(gateError(blockedReport()))
        .mockRejectedValueOnce(new Error("API 500: docker daemon is gone"));
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("preflight-block-modal");

      await userEvent.click(screen.getByRole("button", { name: "Deploy anyway" }));

      expect(await screen.findByText(/docker daemon is gone/)).toBeInTheDocument();
      // The report goes: it is no longer what is standing in the way.
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    it("lets the operator back out of a blocked deploy", async () => {
      vi.mocked(createDeployment).mockRejectedValue(gateError(blockedReport()));
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: /deploy options/i }));
      await userEvent.type(screen.getByLabelText("Extra args"), "--foo");
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("preflight-block-modal");

      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(1);
      // The drawer is still there, with what was typed into it.
      expect(screen.getByLabelText("Extra args")).toHaveValue("--foo");
    });

    /** A 409 whose body is not a report is still just an error; treating it
     *  as a gate would render an empty modal with an override button. */
    it("treats a 409 without a report as an ordinary failure", async () => {
      vi.mocked(createDeployment).mockRejectedValue(
        new ApiError(409, "API 409: conflict", { detail: "conflict" }),
      );
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      expect(await screen.findByText("API 409: conflict")).toBeInTheDocument();
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    /** The failure this whole path exists for. An operator who is told
     *  "download it first" has to leave the page, find the Models page, and
     *  retype an id they can only read off an error message — and then come
     *  back later and remember what they were doing. */
    it("offers to download the model instead of reporting the 400", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      const modal = await screen.findByTestId("missing-model-modal");
      expect(within(modal).getByText(/unsloth\/Qwen3-27B-NVFP4/)).toBeInTheDocument();
      // The raw error is not what they see.
      expect(screen.queryByText(/allow_missing_model/)).not.toBeInTheDocument();
    });

    it("offers Deploy anyway for a memory refusal, in words and without the API field", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memoryFitError());
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      const modal = await screen.findByTestId("memory-fit-modal");
      expect(within(modal).getByText(/needs ~62 GB, 18 GB on spark-01/)).toBeInTheDocument();
      expect(within(modal).getByText(/choose Deploy anyway/)).toBeInTheDocument();
      expect(within(modal).getByText(/may fail while loading/)).toBeInTheDocument();
      expect(screen.queryByText(/skip_memory_fit/)).not.toBeInTheDocument();
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    it("re-issues the identical deploy with skip_memory_fit, and nothing else skipped", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memoryFitError())
        .mockResolvedValueOnce({ id: "d-1" } as unknown as Deployment);
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalledTimes(2));
      const first = vi.mocked(createDeployment).mock.calls[0][0];
      const second = vi.mocked(createDeployment).mock.calls[1][0];
      expect(second).toEqual({ ...first, skip_memory_fit: true });
      expect(second.skip_preflight).toBeUndefined();
      await waitFor(() => expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument());
    });

    it("opens the pre-flight dialog, not an alert, when the forced deploy is then blocked", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memoryFitError())
        .mockRejectedValueOnce(gateError(blockedReport()))
        .mockResolvedValueOnce({ id: "d-1" } as unknown as Deployment);
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      const memory = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(memory).getByRole("button", { name: "Deploy anyway" }));

      const block = await screen.findByTestId("preflight-block-modal");
      expect(within(block).getByText(/Install Docker on spark-02/)).toBeInTheDocument();
      expect(screen.queryByText(/API 409/)).not.toBeInTheDocument();

      // Going past that too keeps the first choice: both are skipped, once.
      await userEvent.click(within(block).getByRole("button", { name: "Deploy anyway" }));
      await waitFor(() => expect(createDeployment).toHaveBeenCalledTimes(3));
      expect(vi.mocked(createDeployment).mock.calls[2][0]).toMatchObject({
        skip_preflight: true,
        skip_memory_fit: true,
      });
    });

    it("keeps the choice when the forced deploy then needs the model downloaded", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memoryFitError())
        .mockRejectedValueOnce(missingModelError());
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1", model: "m", status: "waiting" } as never);
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      const memory = await screen.findByTestId("memory-fit-modal");
      await userEvent.click(within(memory).getByRole("button", { name: "Deploy anyway" }));
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(scheduleDeploy).toHaveBeenCalled());
      expect(vi.mocked(scheduleDeploy).mock.calls[0][0]).toMatchObject({ skip_memory_fit: true });
    });

    it("leaves the memory dialog with the deploy not made when Cancel is chosen", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memoryFitError());
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(1);
    });

    it("reports a failure of the forced deploy as an error", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memoryFitError())
        .mockRejectedValueOnce(new Error("port 9000 is already bound"));
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Deploy anyway" }));

      expect(await screen.findByText("port 9000 is already bound")).toBeInTheDocument();
    });

    it("schedules the identical deploy behind the download", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      vi.mocked(scheduleDeploy).mockResolvedValue({
        id: "s-1",
        model: "unsloth/Qwen3-27B-NVFP4",
        status: "waiting",
      } as never);
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(scheduleDeploy).toHaveBeenCalled());
      const create = vi.mocked(createDeployment).mock.calls[0][0];
      const scheduled = vi.mocked(scheduleDeploy).mock.calls[0][0];
      // The deploy that eventually runs must be the one they asked for, and
      // the model is filled in from the error when the form left it implicit.
      expect(scheduled).toEqual({ ...create, model: "unsloth/Qwen3-27B-NVFP4" });
    });

    it("says the deploy will happen on its own", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1" } as never);
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      expect(await screen.findByText(/will deploy on its own/)).toBeInTheDocument();
      // News, not a failure: it must not wear the error mark.
      expect(document.querySelector("[data-tone]")).toHaveAttribute("data-tone", "info");
    });

    it("lets the operator decline the download", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
      expect(scheduleDeploy).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Deploy" })).toBeInTheDocument();
    });

    it("reports a download that could not even be started", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      vi.mocked(scheduleDeploy).mockRejectedValue(new Error("API 502: hub unreachable"));
      renderPage();
      await openDeployDrawer();
      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      expect(await screen.findByText(/hub unreachable/)).toBeInTheDocument();
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
    });

    /** A 400 that is not about a model is still just an error; treating it as
     *  the offer would prompt to download nothing at all. */
    it("treats a 400 without a model as an ordinary failure", async () => {
      vi.mocked(createDeployment).mockRejectedValue(
        new ApiError(400, "API 400: port 9000 is already bound", { detail: { message: "port taken" } }),
      );
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Deploy" }));

      expect(await screen.findByText("API 400: port 9000 is already bound")).toBeInTheDocument();
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
    });

    it("says so when the recipe itself could not be opened", async () => {
      vi.mocked(fetchRecipe).mockRejectedValue(new Error("recipe file is malformed"));
      renderPage();

      await userEvent.click(await screen.findByText("Qwen3 8B"));

      expect(await screen.findByText("recipe file is malformed")).toBeInTheDocument();
    });
  });

  describe("customization", () => {
    it("saves the edited fields and reopens the recipe as customized", async () => {
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      const model = screen.getByDisplayValue("Qwen/Qwen3-8B");
      await userEvent.clear(model);
      await userEvent.type(model, "Qwen/Qwen3-32B");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() =>
        expect(saveRecipeCustomization).toHaveBeenCalledWith("bundled/qwen3-8b", {
          model: "Qwen/Qwen3-32B",
        }),
      );
    });

    it("reports a customization the backend would not store", async () => {
      vi.mocked(saveRecipeCustomization).mockRejectedValue(new Error("config dir is read-only"));
      renderPage();
      await openDeployDrawer();

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      expect(await screen.findByText("config dir is read-only")).toBeInTheDocument();
    });

    /** Resetting from inside the drawer leaves the drawer open, so the page
     *  re-reads the recipe: what the drawer names afterwards is the
     *  *original* recipe, and the edit session is over. */
    it("reopens the original recipe after a reset from inside the drawer", async () => {
      vi.mocked(fetchRecipe)
        .mockResolvedValueOnce(detail({ model: "Qwen/Qwen3-32B", is_customized: true }))
        .mockResolvedValue(detail());
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      renderPage();
      await openDeployDrawer();
      expect(screen.getByText("Qwen/Qwen3-32B")).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
      await userEvent.click(screen.getByRole("button", { name: "Reset" }));
      // The confirmation's own button, not the footer's Reset beside it.
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reset" }));

      await waitFor(() =>
        expect(deleteRecipeCustomization).toHaveBeenCalledWith("bundled/qwen3-8b"),
      );
      expect(await screen.findByText("Qwen/Qwen3-8B")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Deploy" })).toBeInTheDocument();
    });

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

    it("deploys a custom file through the recipe it lists as", async () => {
      vi.mocked(fetchRecipes).mockResolvedValue([SOLO, summary({ id: "custom-mine", name: "Mine", source: "custom" })]);
      renderPage();
      await screen.findByText("Qwen3 8B");
      await enterCustomMode();

      await userEvent.click(await screen.findByRole("button", { name: "Deploy Mine" }));
      await waitFor(() => expect(fetchRecipe).toHaveBeenCalledWith("custom-mine"));
      await userEvent.click(screen.getByRole("button", { name: "Edit Mine" }));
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
