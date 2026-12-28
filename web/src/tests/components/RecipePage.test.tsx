/** A recipe's own page: where it would run, what that would do, and Deploy.
 *
 * This is the page a deployment is started from, so the properties held here
 * are the ones that decide whether a deploy happens at all:
 *
 * * **A blocked pre-flight is a report, not an alert.** A 409 carries the
 *   same checks the preview showed plus a stop sign; reducing it to a
 *   one-line "Error" would take away the only thing that tells the operator
 *   which node to go and fix. Every other failure *is* a one-line alert.
 * * **"Deploy anyway" re-issues the same deploy.** Same name, same nodes,
 *   same engine, only the one skip differs. An override that quietly changed
 *   the deployment would be worse than no override.
 * * **What cannot start says so, beside Deploy.** A cluster-only recipe on a
 *   solo install and one with no image for this fleet are held with the
 *   reason, rather than refused by the server after the click.
 * * **Customize is the same page.** The options chosen are kept while the
 *   recipe is edited, and Cancel comes back to them.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import RecipePage from "@/pages/RecipePage";
import { recipePath } from "@/lib/recipePath";
import type { Deployment, PreflightReport, RecipeDetail, Settings } from "@/lib/types";

vi.mock("@/lib/api", async (importOriginal) => ({
  // The error type and the readers of it are the real ones: a stub would make
  // every failure look like a generic error and no gate would ever render.
  ...(await importOriginal<typeof import("@/lib/api")>()),
  fetchRecipe: vi.fn(),
  fetchRecipeCustomization: vi.fn(),
  saveRecipeCustomization: vi.fn(),
  deleteRecipeCustomization: vi.fn(),
  uninstallOciRecipe: vi.fn(),
  fetchSettings: vi.fn(),
  fetchDeployments: vi.fn(),
  createDeployment: vi.fn(),
  scheduleDeploy: vi.fn(),
  fetchEngines: vi.fn(),
  fetchModels: vi.fn(),
  fetchNodes: vi.fn(),
  fetchPlacement: vi.fn(),
  planDeployment: vi.fn(),
  runPreflight: vi.fn(),
  fetchMods: vi.fn(),
}));

vi.mock("@/components/LazyCodeEditor", () => ({
  default: ({ value }: { value: string }) => <textarea readOnly value={value} />,
}));

import {
  ApiError,
  createDeployment,
  deleteRecipeCustomization,
  fetchDeployments,
  fetchEngines,
  fetchMods,
  fetchModels,
  fetchNodes,
  fetchPlacement,
  fetchRecipe,
  fetchRecipeCustomization,
  fetchSettings,
  planDeployment,
  runPreflight,
  saveRecipeCustomization,
  scheduleDeploy,
  uninstallOciRecipe,
} from "@/lib/api";

const RECIPE_ID = "bundled/qwen3-8b";

const detail = (over: Partial<RecipeDetail> = {}): RecipeDetail =>
  ({
    id: RECIPE_ID,
    name: "Qwen3 8B",
    model: "Qwen/Qwen3-8B",
    container: "vllm-node",
    command: "",
    description: "Qwen3 at 8B, one GPU",
    mods: [],
    defaults: {},
    params: {},
    env: {},
    build_args: [],
    solo_only: true,
    cluster_only: false,
    is_customized: false,
    recipe_version: "2",
    engine: "vllm",
    engines: ["vllm"],
    source: "bundled",
    engine_support: [],
    min_nodes: null,
    engine_specs: {},
    ...over,
  }) as RecipeDetail;

/** A solo install: this machine and nothing else enrolled. */
const SOLO_INSTALL = { cluster: { available: false, node_count: 1 } } as Settings;
const CLUSTER_INSTALL = { cluster: { available: true, node_count: 2 } } as Settings;

const PLAN = {
  deployment_id: "abc",
  recipe_id: RECIPE_ID,
  name: "Qwen3 8B",
  engine: "vllm",
  variant: "default",
  image_ref: "ghcr.io/example/vllm:0.1.0",
  model: "Qwen/Qwen3-8B",
  port: 9000,
  mods: [],
  warnings: [],
  launch_command: "vllm serve",
  container: { privileged: true, network_host: true, ipc_host: true, shm_size_gb: 64 },
};

const blockedReport = (): PreflightReport => ({
  verdict: "blocked",
  summary: "blocked: 1 check failed on spark-02",
  can_proceed: false,
  delays: false,
  estimated_transfer_bytes: 0,
  counts: { pass: 8, warn: 0, fail: 1 },
  nodes: [{ id: "peer-1", label: "spark-02", address: "10.0.0.11", is_control_plane: false, ranks: [1] }],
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
    recipe_id: RECIPE_ID,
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
      missing_model: { model, recipe_id: RECIPE_ID, name: "qwen3-8b" },
    },
  });

const memoryFitError = () =>
  new ApiError(400, "API 400: recipe 'x' will not fit here by memory", {
    detail: {
      message: "recipe 'x' will not fit here by memory: needs ~62 GB, 18 GB on spark-01. To start it anyway, set skip_memory_fit",
      memory_fit: { reason: "needs ~62 GB, 18 GB on spark-01" },
    },
  });

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname}</p>;
}

const renderPage = (id = RECIPE_ID) =>
  render(
    <MemoryRouter initialEntries={[recipePath(id)]}>
      <Where />
      <Routes>
        <Route path="/recipes" element={<p>the list</p>} />
        <Route path="/recipes/*" element={<RecipePage />} />
        <Route path="/jobs/:id" element={<p>a run</p>} />
        <Route path="/cluster" element={<p>the cluster</p>} />
      </Routes>
    </MemoryRouter>,
  );

const deployButton = () => screen.getByTestId("deploy-start");

/** The page has loaded once its Deploy button is there. */
const opened = async (id = RECIPE_ID) => {
  renderPage(id);
  await screen.findByTestId("deploy-start");
};

describe("RecipePage", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(fetchRecipe).mockResolvedValue(detail());
    vi.mocked(fetchRecipeCustomization).mockResolvedValue({});
    vi.mocked(fetchSettings).mockResolvedValue(SOLO_INSTALL);
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(fetchEngines).mockResolvedValue({
      engines: ["vllm", "sglang"].map((engine) => ({
        key: `${engine}/default`,
        engine,
        variant: "default",
        version: "0.1.0",
        enabled: true,
        available: true,
      })),
    } as never);
    vi.mocked(fetchModels).mockResolvedValue([]);
    vi.mocked(fetchNodes).mockResolvedValue([]);
    vi.mocked(fetchPlacement).mockResolvedValue({ automatic: false });
    vi.mocked(fetchMods).mockResolvedValue([]);
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockRejectedValue(new Error("no preflight here"));
    vi.mocked(createDeployment).mockResolvedValue({ id: "d-1" } as Deployment);
    vi.mocked(saveRecipeCustomization).mockResolvedValue({});
    vi.mocked(deleteRecipeCustomization).mockResolvedValue({ deleted: true });
    vi.mocked(uninstallOciRecipe).mockResolvedValue({ success: true, recipe: "x", action: "uninstalled" });
  });

  describe("the page", () => {
    it("reads the recipe at its own address, id with its slash and all", async () => {
      await opened();

      expect(fetchRecipe).toHaveBeenCalledWith(RECIPE_ID);
      expect(fetchRecipeCustomization).toHaveBeenCalledWith(RECIPE_ID);
    });

    it("names the recipe and its model, and says nothing of chat", async () => {
      await opened();

      expect(screen.getByRole("heading", { name: "Qwen3 8B" })).toBeInTheDocument();
      expect(screen.getAllByText("Qwen/Qwen3-8B").length).toBeGreaterThan(0);
      expect(screen.getByText("Qwen3 at 8B, one GPU")).toBeInTheDocument();
      // A chat page says it is chat: the same chip the table's column shows.
      expect(screen.getByTestId("serves-chip")).toHaveTextContent("Chat");
    });

    it("lists the LoRAs a run of the recipe can apply, and no list for a recipe with none", async () => {
      await opened();
      expect(screen.queryByTestId("recipe-loras")).not.toBeInTheDocument();
    });

    it("shows each LoRA with the path and the trigger a request needs", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({
          loras: [
            {
              name: "retroanime",
              repo: "krea/Krea-2-LoRA-retroanime",
              file: "retroanime.safetensors",
              trigger: "Purple retro anime style",
              scale: 1,
              path: "/loras/retroanime",
            },
          ],
        }),
      );
      await opened();

      const list = within(screen.getByTestId("recipe-loras"));
      expect(list.getByText("/loras/retroanime")).toBeInTheDocument();
      expect(list.getByText("Purple retro anime style")).toBeInTheDocument();
    });

    it("says in the header when a recipe serves something other than chat", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ serves: "embedding" }));
      await opened();

      expect(screen.getByTestId("serves-chip")).toHaveTextContent("Embeddings");
    });

    it("leads back to the list of recipes", async () => {
      await opened();

      expect(screen.getByRole("link", { name: "Recipes" })).toHaveAttribute("href", "/recipes");
    });

    it("shows what the recipe sets, under the options, and only what it sets", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ mods: ["fix-qwen"], defaults: { max_model_len: 8192 } }));
      await opened();

      const facts = within(screen.getByTestId("recipe-facts"));
      expect(facts.getByText("fix-qwen")).toBeInTheDocument();
      expect(facts.getByText("vllm-node")).toBeInTheDocument();
      expect(screen.getByText("What the recipe sets")).toBeInTheDocument();
    });

    it("draws a skeleton while the recipe loads, with the id as its title", async () => {
      vi.mocked(fetchRecipe).mockReturnValue(new Promise(() => {}));
      renderPage();

      expect(await screen.findByRole("heading", { name: RECIPE_ID })).toBeInTheDocument();
      expect(screen.queryByTestId("deploy-start")).not.toBeInTheDocument();
    });

    it("says so, with a way to try again, when the recipe itself could not be opened", async () => {
      vi.mocked(fetchRecipe).mockRejectedValueOnce(new Error("recipe file is malformed"));
      renderPage();

      expect(await screen.findByText(/Could not read the recipe: recipe file is malformed/)).toBeInTheDocument();
      expect(screen.queryByTestId("deploy-start")).not.toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByTestId("deploy-start")).toBeInTheDocument();
    });

    it("still offers the recipe when the settings could not be read, and says so", async () => {
      vi.mocked(fetchSettings).mockRejectedValue(new Error("settings are down"));
      await opened();

      expect(await screen.findByText(/Could not read the settings: settings are down/)).toBeInTheDocument();
      expect(deployButton()).toBeEnabled();
    });

    /** The page is one component for every recipe; what was typed for one must
     *  not outlive the recipe it was typed for. */
    it("does not carry one recipe's options into the next", async () => {
      vi.mocked(fetchRecipe).mockImplementation((id: string) =>
        Promise.resolve(detail({ id, name: id === "bundled/other" ? "Other" : "Qwen3 8B" })),
      );
      const user = userEvent.setup();
      const { unmount } = render(
        <MemoryRouter initialEntries={[recipePath(RECIPE_ID)]}>
          <Routes>
            <Route path="/recipes/*" element={<RecipePage />} />
          </Routes>
        </MemoryRouter>,
      );
      await screen.findByTestId("deploy-start");
      await user.click(screen.getByRole("button", { name: /more options/i }));
      await user.type(screen.getByLabelText("Extra args"), "--foo");
      unmount();

      // Another address, as a link or the palette would open it.
      render(
        <MemoryRouter initialEntries={[recipePath("bundled/other")]}>
          <Routes>
            <Route path="/recipes/*" element={<RecipePage />} />
            <Route path="/jobs/:id" element={<p>a run</p>} />
          </Routes>
        </MemoryRouter>,
      );
      await screen.findByRole("heading", { name: "Other" });
      await user.click(screen.getByTestId("deploy-start"));

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({ recipe_id: "bundled/other" });
      expect(vi.mocked(createDeployment).mock.calls[0][0].extra_args).toBeUndefined();
    });

    it("starts again from nothing when the address changes to another recipe", async () => {
      vi.mocked(fetchRecipe).mockImplementation((id: string) =>
        Promise.resolve(detail({ id, name: id === "bundled/other" ? "Other" : "Qwen3 8B" })),
      );
      const user = userEvent.setup();
      const { Link } = await import("react-router-dom");
      render(
        <MemoryRouter initialEntries={[recipePath(RECIPE_ID)]}>
          <Link to={recipePath("bundled/other")}>next</Link>
          <Routes>
            <Route path="/recipes/*" element={<RecipePage />} />
            <Route path="/jobs/:id" element={<p>a run</p>} />
          </Routes>
        </MemoryRouter>,
      );
      await screen.findByRole("heading", { name: "Qwen3 8B" });
      await user.click(screen.getByRole("button", { name: /more options/i }));
      await user.type(screen.getByLabelText("Extra args"), "--foo");

      await user.click(screen.getByRole("link", { name: "next" }));
      await screen.findByRole("heading", { name: "Other" });
      await user.click(await screen.findByTestId("deploy-start"));

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({ recipe_id: "bundled/other" });
      expect(vi.mocked(createDeployment).mock.calls[0][0].extra_args).toBeUndefined();
    });
  });

  describe("what is offered, and what is held", () => {
    it("picks the engine beside Deploy and deploys on it", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({
          engines: ["vllm", "sglang"],
          engine_support: ["vllm", "sglang"].map((engine) => ({ engine, supported: true, reason: "", enabled: true })) as never,
        }),
      );
      await opened();
      const select = screen.getByLabelText("Engine");
      await waitFor(() => expect(within(select).getByRole("option", { name: /sglang/ })).toBeInTheDocument());
      expect(within(select).getAllByRole("option")[0]).toHaveTextContent("vllm (recipe default)");

      await userEvent.selectOptions(select, "sglang/default");
      await userEvent.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({ engine: "sglang/default" });
    });

    /** Running is a fact worth a line, not a lock: a second copy is a choice. */
    it("says a recipe is already running, links to the run, and still lets it be deployed again", async () => {
      vi.mocked(fetchDeployments).mockResolvedValue([
        { id: "d 1", recipe_id: RECIPE_ID, status: "running" } as Deployment,
      ]);
      await opened();

      const note = await screen.findByTestId("recipe-running");
      expect(note).toHaveTextContent("Already running");
      expect(within(note).getByRole("link", { name: "Open the run" })).toHaveAttribute("href", "/jobs/d%201");
      expect(deployButton()).toBeEnabled();
    });

    it("says nothing about a run that has stopped", async () => {
      vi.mocked(fetchDeployments).mockResolvedValue([
        { id: "d-1", recipe_id: RECIPE_ID, status: "stopped" } as Deployment,
        { id: "d-2", recipe_id: "bundled/other", status: "running" } as Deployment,
      ]);
      await opened();
      await waitFor(() => expect(fetchDeployments).toHaveBeenCalled());

      expect(screen.queryByTestId("recipe-running")).not.toBeInTheDocument();
    });

    /** A cluster-only recipe on a solo install cannot start, and saying so
     *  here is cheaper than a 400 after the operator has clicked. */
    it("explains a cluster-only recipe on a solo install instead of letting it fail", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ cluster_only: true, solo_only: false }));
      await opened();

      expect(await screen.findByText(/needs two or more nodes/)).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Join a node" })).toHaveAttribute("href", "/cluster");
      expect(deployButton()).toBeDisabled();
      // Held, not hidden: the recipe can still be read and customised.
      expect(screen.getByRole("button", { name: "Customize" })).toBeEnabled();
    });

    it("allows a cluster-only recipe once there are two nodes", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ cluster_only: true, solo_only: false }));
      vi.mocked(fetchSettings).mockResolvedValue(CLUSTER_INSTALL);
      await opened();
      await waitFor(() => expect(fetchSettings).toHaveBeenCalled());

      expect(screen.queryByText(/needs two or more nodes/)).not.toBeInTheDocument();
      expect(screen.queryByRole("link", { name: "Join a node" })).not.toBeInTheDocument();
      expect(deployButton()).toBeEnabled();
    });

    it("does not hold a cluster-only recipe before the settings have answered", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ cluster_only: true, solo_only: false }));
      vi.mocked(fetchSettings).mockReturnValue(new Promise(() => {}));
      await opened();

      expect(screen.queryByText(/needs two or more nodes/)).not.toBeInTheDocument();
    });

    it("reads, and does not deploy, a recipe that will not run on this fleet", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({ fit: { verdict: "wont_run", reason: "no amd64 image for vllm", engines: {} } } as never),
      );
      await opened();

      expect(screen.getByText("Won't run here: no amd64 image for vllm")).toBeInTheDocument();
      expect(deployButton()).toBeDisabled();
    });

    it("lets a recipe through that runs here", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({ fit: { verdict: "runs", reason: "", engines: { vllm: ["default"] } } } as never),
      );
      await opened();

      expect(screen.queryByText(/Won't run here/)).not.toBeInTheDocument();
      expect(deployButton()).toBeEnabled();
    });
  });

  describe("deploying", () => {
    it("creates the deployment the page describes and opens its run", async () => {
      await opened();

      await userEvent.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({
        recipe_id: RECIPE_ID,
        name: "Qwen3 8B",
        params: { tensor_parallel: 1, pipeline_parallel: 1 },
      });
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/jobs/d-1"));
    });

    /** The create body used to carry `params: {}`, so a two-node deploy went
     *  out at the recipe's `tensor_parallel: 1` and the server refused it,
     *  with no control anywhere in the UI that could have raised it. */
    it("carries the parallelism the recipe declares", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({
          defaults: { tensor_parallel: 2, pipeline_parallel: 1 },
          params: { tensor_parallel: 2, pipeline_parallel: 1 },
        }),
      );
      await opened();

      await userEvent.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0].params).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 });
    });

    it("carries a parallelism the operator raised by hand", async () => {
      await opened();

      await userEvent.click(screen.getByRole("button", { name: /more options/i }));
      const tp = await screen.findByLabelText("Tensor parallel");
      await userEvent.clear(tp);
      await userEvent.type(tp, "2");
      await userEvent.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0].params).toMatchObject({ tensor_parallel: 2 });
    });

    it("carries the parallelism and the nodes the options are showing", async () => {
      vi.mocked(fetchNodes).mockResolvedValue([
        { id: "control-1", name: "spark-01", address: "192.168.1.100", is_control_plane: true, state: "healthy" },
        { id: "peer-1", name: "spark-02", address: "10.0.0.11", is_control_plane: false, state: "healthy" },
      ] as never);
      vi.mocked(fetchRecipe).mockResolvedValue(
        detail({ solo_only: false, params: { tensor_parallel: 2, pipeline_parallel: 1 } }),
      );
      await opened();

      await userEvent.click(await screen.findByLabelText(/spark-02/));
      await userEvent.click(screen.getByLabelText(/spark-01/));
      // Picking both proposed the shape that fits, so this is a deploy the
      // operator can make without editing a recipe file.
      await userEvent.click(screen.getByRole("button", { name: /more options/i }));
      await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2));

      await userEvent.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      const sent = vi.mocked(createDeployment).mock.calls[0][0];
      expect(sent).toMatchObject({
        recipe_id: RECIPE_ID,
        nodes: ["192.168.1.100", "10.0.0.11"],
        params: { tensor_parallel: 2, pipeline_parallel: 1 },
      });
      // A node the operator ticked is a pin, not what Automatic showed.
      expect(sent.automatic).toBeUndefined();
    });

    it("marks the nodes Automatic chose as chosen by it", async () => {
      vi.mocked(fetchNodes).mockResolvedValue([
        { id: "control-1", name: "spark-01", address: "192.168.1.100", is_control_plane: true, state: "healthy" },
        { id: "peer-1", name: "spark-02", address: "10.0.0.11", is_control_plane: false, state: "healthy" },
      ] as never);
      vi.mocked(fetchPlacement).mockResolvedValue({
        automatic: true,
        nodes: ["10.0.0.11"],
        labels: ["spark-02"],
        reason: "",
        warnings: [],
        candidates: [],
      } as never);
      await opened();
      await waitFor(() => expect(deployButton()).toHaveTextContent("Deploy on spark-02"));

      await userEvent.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({ nodes: ["10.0.0.11"], automatic: true });
    });

    it("sends the model and the extra arguments the options hold", async () => {
      await opened();
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: /more options/i }));
      await user.type(screen.getByLabelText("Model override"), "acme/other-7b");
      await user.type(screen.getByLabelText("Extra args"), "--foo 1");

      await user.click(deployButton());

      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0]).toMatchObject({
        model: "acme/other-7b",
        extra_args: ["--foo", "1"],
      });
    });

    it("reduces an ordinary failure to the server's own sentence", async () => {
      vi.mocked(createDeployment).mockRejectedValue(
        new ApiError(400, "API 400: port 9000 is already bound", { detail: "port 9000 is already bound" }),
      );
      await opened();

      await userEvent.click(deployButton());

      expect(await screen.findByText("port 9000 is already bound")).toBeInTheDocument();
      expect(screen.queryByText(/API 400/)).not.toBeInTheDocument();
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
      // The page stays: leaving it would lose the options typed into it.
      expect(screen.getByTestId("where")).toHaveTextContent(recipePath(RECIPE_ID));
      expect(deployButton()).toBeEnabled();
    });

    it("says it failed when the failure carries no words", async () => {
      vi.mocked(createDeployment).mockRejectedValue("nothing useful");
      await opened();

      await userEvent.click(deployButton());

      expect(await screen.findByText("Failed to deploy")).toBeInTheDocument();
    });

    it("shows the pre-flight report, not an alert, when the gate refuses", async () => {
      vi.mocked(createDeployment).mockRejectedValue(gateError(blockedReport()));
      await opened();

      await userEvent.click(deployButton());

      const modal = await screen.findByTestId("preflight-block-modal");
      expect(within(modal).getByRole("heading", { name: "Pre-flight blocked this deploy" })).toBeInTheDocument();
      // The report names the node and what to do about it: the whole point of
      // showing the report rather than the message.
      expect(within(modal).getByText("spark-02")).toBeInTheDocument();
      expect(within(modal).getByText(/Install Docker on spark-02/)).toBeInTheDocument();
      expect(within(modal).getByTestId("preflight-verdict")).toHaveTextContent("Blocked");
    });

    it("re-issues the identical deploy with the gate skipped, and opens the run", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(gateError(blockedReport()))
        .mockResolvedValueOnce({ id: "d-9" } as Deployment);
      await opened();
      await userEvent.click(deployButton());
      await screen.findByTestId("preflight-block-modal");

      // The page stays under the dialog until the deploy goes through.
      expect(screen.getByRole("button", { name: "More options" })).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalledTimes(2));
      const [first, second] = vi.mocked(createDeployment).mock.calls.map(([body]) => body);
      // Same deploy, one flag different. An override that quietly changed the
      // recipe, the name or the nodes would be worse than no override.
      expect(second).toEqual({ ...first, skip_preflight: true });
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/jobs/d-9"));
    });

    it("falls back to a plain alert when even the override is refused", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(gateError(blockedReport()))
        .mockRejectedValueOnce(new Error("API 500: docker daemon is gone"));
      await opened();
      await userEvent.click(deployButton());
      await screen.findByTestId("preflight-block-modal");

      await userEvent.click(screen.getByRole("button", { name: "Deploy anyway" }));

      expect(await screen.findByText(/docker daemon is gone/)).toBeInTheDocument();
      // The report goes: it is no longer what is standing in the way.
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    it("lets the operator back out of a blocked deploy", async () => {
      vi.mocked(createDeployment).mockRejectedValue(gateError(blockedReport()));
      await opened();
      await userEvent.click(screen.getByRole("button", { name: /more options/i }));
      await userEvent.type(screen.getByLabelText("Extra args"), "--foo");
      await userEvent.click(deployButton());
      await screen.findByTestId("preflight-block-modal");

      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(1);
      // The page is still there, with what was typed into it.
      expect(screen.getByLabelText("Extra args")).toHaveValue("--foo");
    });

    /** A 409 whose body is not a report is still just an error; treating it
     *  as a gate would render an empty modal with an override button. */
    it("treats a 409 without a report as an ordinary failure", async () => {
      vi.mocked(createDeployment).mockRejectedValue(new ApiError(409, "API 409: conflict", { detail: "conflict" }));
      await opened();

      await userEvent.click(deployButton());

      expect(await screen.findByText("conflict")).toBeInTheDocument();
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    /** The failure this whole path exists for. An operator who is told
     *  "download it first" has to leave the page, find the Models page, and
     *  retype an id they can only read off an error message. */
    it("offers to download the model instead of reporting the 400", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      await opened();

      await userEvent.click(deployButton());

      const modal = await screen.findByTestId("missing-model-modal");
      expect(within(modal).getByText(/unsloth\/Qwen3-27B-NVFP4/)).toBeInTheDocument();
      // The raw error is not what they see.
      expect(screen.queryByText(/allow_missing_model/)).not.toBeInTheDocument();
    });

    it("offers Deploy anyway for a memory refusal, in words and without the API field", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memoryFitError());
      await opened();

      await userEvent.click(deployButton());

      const modal = await screen.findByTestId("memory-fit-modal");
      expect(within(modal).getByText(/needs ~62 GB, 18 GB on spark-01/)).toBeInTheDocument();
      expect(within(modal).getByText(/choose Deploy anyway/)).toBeInTheDocument();
      expect(within(modal).getByText(/may fail while loading/)).toBeInTheDocument();
      expect(screen.queryByText(/skip_memory_fit/)).not.toBeInTheDocument();
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    it("re-issues the identical deploy with skip_memory_fit, and nothing else skipped", async () => {
      vi.mocked(createDeployment).mockRejectedValueOnce(memoryFitError()).mockResolvedValueOnce({ id: "d-1" } as Deployment);
      await opened();
      await userEvent.click(deployButton());
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalledTimes(2));
      const [first, second] = vi.mocked(createDeployment).mock.calls.map(([body]) => body);
      expect(second).toEqual({ ...first, skip_memory_fit: true });
      expect(second.skip_preflight).toBeUndefined();
      await waitFor(() => expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument());
    });

    it("opens the pre-flight dialog, not an alert, when the forced deploy is then blocked", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memoryFitError())
        .mockRejectedValueOnce(gateError(blockedReport()))
        .mockResolvedValueOnce({ id: "d-1" } as Deployment);
      await opened();
      await userEvent.click(deployButton());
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
      vi.mocked(createDeployment).mockRejectedValueOnce(memoryFitError()).mockRejectedValueOnce(missingModelError());
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1", model: "m", status: "waiting" } as never);
      await opened();
      await userEvent.click(deployButton());
      const memory = await screen.findByTestId("memory-fit-modal");
      await userEvent.click(within(memory).getByRole("button", { name: "Deploy anyway" }));
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(scheduleDeploy).toHaveBeenCalled());
      expect(vi.mocked(scheduleDeploy).mock.calls[0][0]).toMatchObject({ skip_memory_fit: true });
    });

    it("leaves the memory dialog with the deploy not made when Cancel is chosen", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memoryFitError());
      await opened();
      await userEvent.click(deployButton());
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(1);
    });

    it("reports a failure of the forced deploy as an error", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memoryFitError())
        .mockRejectedValueOnce(new Error("port 9000 is already bound"));
      await opened();
      await userEvent.click(deployButton());
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Deploy anyway" }));

      expect(await screen.findByText("port 9000 is already bound")).toBeInTheDocument();
    });

    /** A refusal that was already gone past is not asked again: it is the
     *  error, in the words of the server. */
    it("does not ask about memory twice", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memoryFitError());
      await opened();
      await userEvent.click(deployButton());
      const modal = await screen.findByTestId("memory-fit-modal");

      await userEvent.click(within(modal).getByRole("button", { name: "Deploy anyway" }));

      expect(await screen.findByText("needs ~62 GB, 18 GB on spark-01")).toBeInTheDocument();
      expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(2);
    });

    it("schedules the identical deploy behind the download", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      vi.mocked(scheduleDeploy).mockResolvedValue({
        id: "s-1",
        model: "unsloth/Qwen3-27B-NVFP4",
        status: "waiting",
      } as never);
      await opened();
      await userEvent.click(deployButton());
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(scheduleDeploy).toHaveBeenCalled());
      const create = vi.mocked(createDeployment).mock.calls[0][0];
      const scheduled = vi.mocked(scheduleDeploy).mock.calls[0][0];
      // The deploy that eventually runs must be the one they asked for, and
      // the model is filled in from the error when the form left it implicit.
      expect(scheduled).toEqual({ ...create, model: "unsloth/Qwen3-27B-NVFP4" });
    });

    it("says the deploy will happen on its own, as news and not as a failure", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1" } as never);
      await opened();
      await userEvent.click(deployButton());
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: /Download and deploy/ }));

      expect(await screen.findByText(/will deploy on its own/)).toBeInTheDocument();
      expect(document.querySelector("[data-tone]")).toHaveAttribute("data-tone", "info");
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
    });

    it("lets the operator decline the download", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      await opened();
      await userEvent.click(deployButton());
      await screen.findByTestId("missing-model-modal");

      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
      expect(scheduleDeploy).not.toHaveBeenCalled();
      expect(deployButton()).toBeInTheDocument();
    });

    it("reports a download that could not even be started", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missingModelError());
      vi.mocked(scheduleDeploy).mockRejectedValue(new Error("API 502: hub unreachable"));
      await opened();
      await userEvent.click(deployButton());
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
      await opened();

      await userEvent.click(deployButton());

      expect(await screen.findByText("port taken")).toBeInTheDocument();
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
    });
  });

  describe("customization", () => {
    it("offers Customize for a stock recipe and Edit custom for a customized one", async () => {
      const { unmount } = render(
        <MemoryRouter initialEntries={[recipePath(RECIPE_ID)]}>
          <Routes>
            <Route path="/recipes/*" element={<RecipePage />} />
          </Routes>
        </MemoryRouter>,
      );
      expect(await screen.findByRole("button", { name: "Customize" })).toBeInTheDocument();
      unmount();

      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      renderPage();
      expect(await screen.findByRole("button", { name: "Edit custom" })).toBeInTheDocument();
    });

    it("swaps Deploy for Save once editing starts, and hides the deploy options", async () => {
      await opened();
      expect(screen.getByRole("button", { name: "More options" })).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));

      expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Deploy/ })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "More options" })).not.toBeInTheDocument();
      // The engine is a per-deploy choice, not part of a customization.
      expect(screen.queryByRole("combobox", { name: "Engine" })).not.toBeInTheDocument();
    });

    it("comes back to the options already chosen when editing is cancelled", async () => {
      await opened();
      await userEvent.click(screen.getByRole("button", { name: /more options/i }));
      await userEvent.type(screen.getByLabelText("Extra args"), "--foo");

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(screen.getByLabelText("Extra args")).toHaveValue("--foo");
      expect(saveRecipeCustomization).not.toHaveBeenCalled();
      await userEvent.click(deployButton());
      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0].extra_args).toEqual(["--foo"]);
    });

    it("saves the edited fields and leaves edit mode as a customized recipe", async () => {
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      const model = screen.getByDisplayValue("Qwen/Qwen3-8B");
      await userEvent.clear(model);
      await userEvent.type(model, "Qwen/Qwen3-32B");
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() =>
        expect(saveRecipeCustomization).toHaveBeenCalledWith(RECIPE_ID, { model: "Qwen/Qwen3-32B" }),
      );
      expect(await screen.findByRole("button", { name: "Edit custom" })).toBeInTheDocument();
      expect(deployButton()).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
      // The recipe is read again, so the page shows what is now stored.
      expect(fetchRecipe).toHaveBeenCalledTimes(2);
    });

    /** The page says a saved change starts the form again: what the form shows
     *  and what the deploy sends must then both be the start. */
    it("starts the options again after a save: the field is empty and nothing of it is sent", async () => {
      await opened();
      await userEvent.click(screen.getByRole("button", { name: /more options/i }));
      await userEvent.type(screen.getByLabelText("Extra args"), "--foo");

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() => expect(saveRecipeCustomization).toHaveBeenCalled());
      await waitFor(() => expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument());
      await userEvent.click(screen.getByRole("button", { name: /more options/i }));
      expect(screen.getByLabelText("Extra args")).toHaveValue("");
      await userEvent.click(deployButton());
      await waitFor(() => expect(createDeployment).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[0][0].extra_args).toBeUndefined();
    });

    it("stays in edit mode and reports a customization the backend would not store", async () => {
      vi.mocked(saveRecipeCustomization).mockRejectedValue(new Error("config dir is read-only"));
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      expect(await screen.findByText("config dir is read-only")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
    });

    it("says it could not save when the failure has no words", async () => {
      vi.mocked(saveRecipeCustomization).mockRejectedValue("nope");
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      expect(await screen.findByText("Failed to save customization")).toBeInTheDocument();
    });

    /** Reset deletes a customization the operator may have spent an afternoon
     *  on, so it asks, and names the recipe it is about to revert. */
    it("asks before discarding a customization, and names it", async () => {
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
      await userEvent.click(screen.getByRole("button", { name: "Reset" }));

      expect(screen.getByText(/Reset "Qwen3 8B" to its original recipe\?/)).toBeInTheDocument();
      expect(deleteRecipeCustomization).not.toHaveBeenCalled();

      // The confirmation's own button, not the header's Reset beside it.
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({});
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reset" }));

      await waitFor(() => expect(deleteRecipeCustomization).toHaveBeenCalledWith(RECIPE_ID));
      // The edit session is over and the recipe is the original again.
      expect(await screen.findByRole("button", { name: "Customize" })).toBeInTheDocument();
      expect(deployButton()).toBeInTheDocument();
    });

    it("keeps the customization when the reset prompt is dismissed", async () => {
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
      await userEvent.click(screen.getByRole("button", { name: "Reset" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));

      expect(screen.queryByText(/to its original recipe/)).not.toBeInTheDocument();
      expect(deleteRecipeCustomization).not.toHaveBeenCalled();
    });

    it("offers no Reset for a recipe that was never customized", async () => {
      await opened();
      await userEvent.click(screen.getByRole("button", { name: "Customize" }));
      expect(screen.queryByRole("button", { name: "Reset" })).not.toBeInTheDocument();
    });

    it("reports a reset the backend refused", async () => {
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      vi.mocked(deleteRecipeCustomization).mockRejectedValue(new Error("nothing to reset"));
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
      await userEvent.click(screen.getByRole("button", { name: "Reset" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reset" }));

      expect(await screen.findByText("nothing to reset")).toBeInTheDocument();
    });

    it("says it could not reset when the failure has no words", async () => {
      vi.mocked(fetchRecipeCustomization).mockResolvedValue({ model: "Qwen/Qwen3-32B" });
      vi.mocked(deleteRecipeCustomization).mockRejectedValue("nope");
      await opened();

      await userEvent.click(screen.getByRole("button", { name: "Edit custom" }));
      await userEvent.click(screen.getByRole("button", { name: "Reset" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reset" }));

      expect(await screen.findByText("Failed to reset customization")).toBeInTheDocument();
    });

    it("hides the note about a run being live while the recipe is edited", async () => {
      vi.mocked(fetchDeployments).mockResolvedValue([{ id: "d-1", recipe_id: RECIPE_ID, status: "running" } as Deployment]);
      await opened();
      await screen.findByTestId("recipe-running");

      await userEvent.click(screen.getByRole("button", { name: "Customize" }));

      expect(screen.queryByTestId("recipe-running")).not.toBeInTheDocument();
    });
  });

  describe("uninstalling an OCI recipe", () => {
    const OCI_ID = "oci-Qwen3-32B";
    const oci = () => detail({ id: OCI_ID, name: "Qwen3 32B", source: "oci" });

    it("offers it in the header, and calls the API with the installed filename", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(oci());
      await opened(OCI_ID);

      await userEvent.click(screen.getByRole("button", { name: "Uninstall" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Uninstall" }));

      await waitFor(() => expect(uninstallOciRecipe).toHaveBeenCalledWith("Qwen3-32B"));
      // The recipe is gone, so the page goes back to the list.
      await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent(/^\/recipes$/));
    });

    it("asks before uninstalling, and does nothing on cancel", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(oci());
      await opened(OCI_ID);

      await userEvent.click(screen.getByRole("button", { name: "Uninstall" }));
      expect(screen.getByText(/Qwen3 32B is removed from disk/)).toBeInTheDocument();
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));

      expect(uninstallOciRecipe).not.toHaveBeenCalled();
      expect(screen.getByTestId("where")).toHaveTextContent(recipePath(OCI_ID));
    });

    it("reports a failed uninstall and stays on the recipe", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(oci());
      vi.mocked(uninstallOciRecipe).mockRejectedValue(new Error("recipe is in use"));
      await opened(OCI_ID);

      await userEvent.click(screen.getByRole("button", { name: "Uninstall" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Uninstall" }));

      expect(await screen.findByText("recipe is in use")).toBeInTheDocument();
      expect(screen.getByText("Could not uninstall Qwen3 32B")).toBeInTheDocument();
      expect(screen.getByTestId("where")).toHaveTextContent(recipePath(OCI_ID));
    });

    it("says nothing is known when the failure has no words", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(oci());
      vi.mocked(uninstallOciRecipe).mockRejectedValue("nope");
      await opened(OCI_ID);

      await userEvent.click(screen.getByRole("button", { name: "Uninstall" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Uninstall" }));

      expect(await screen.findByText("Could not uninstall Qwen3 32B")).toBeInTheDocument();
    });

    it("offers no uninstall for a bundled recipe", async () => {
      await opened();
      expect(screen.queryByRole("button", { name: "Uninstall" })).not.toBeInTheDocument();
    });

    it("takes the id as the filename when it has no collection prefix", async () => {
      vi.mocked(fetchRecipe).mockResolvedValue(detail({ id: "plain", name: "Plain", source: "oci" }));
      await opened("plain");

      await userEvent.click(screen.getByRole("button", { name: "Uninstall" }));
      await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Uninstall" }));

      await waitFor(() => expect(uninstallOciRecipe).toHaveBeenCalledWith("plain"));
    });
  });
});
