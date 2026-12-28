import { useState } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import DeployOptions, {
  deployParams,
  describeImagePresence, describeModelPresence,
  describeModelSource,
  describeBudget,
  describeOccupancy,
  eligibleEngines,
  engineChoices,
  engineLabel,
  occupancy,
  parseExtraArgs,
  parseFraction,
  describePlacement,
  parsePort,
  requestAutomatic,
  requestNodes,
  proposeParallelism,
  recipeParallelism,
  recipeFraction,
  recipePort,
  takesLlmParams,
  type DeployOptionsValue,
} from "@/components/DeployOptions";
import { ApiError } from "@/lib/api";
import type { ClusterNode, EngineSummary, MemoryBudget, Placement, RecipeDetail } from "@/lib/types";
import { translatorFor } from "@/tests/translator";
import { escapeRegExp } from "@/lib/utils";

/** The helpers below take a translator; the dictionary they read is the one
 *  these assertions quote. */
const EN = translatorFor("en");

vi.mock("@/lib/api", async (importOriginal) => ({
  // The error type and the two readers of it are the real ones.
  ...(await importOriginal<typeof import("@/lib/api")>()),
  fetchEngines: vi.fn(),
  fetchModels: vi.fn(),
  fetchNodes: vi.fn(),
  fetchPlacement: vi.fn(),
  planDeployment: vi.fn(),
  planKubernetes: vi.fn(),
  runPreflight: vi.fn(),
}));

import { fetchEngines, fetchModels, fetchNodes, fetchPlacement, planDeployment, runPreflight } from "@/lib/api";

// What /api/config says about the control agent; auto until a test says off.
let controlAgent: "auto" | "off" = "auto";
beforeEach(() => {
  controlAgent = "auto";
  // One node could take the run, unless a test says the control plane chooses.
  vi.mocked(fetchPlacement).mockResolvedValue({ automatic: false });
});
vi.mock("@/lib/config", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/config")>();
  return { ...real, getConfig: () => ({ ...real.getConfig(), control_agent: controlAgent }) };
});

const node = (name: string, address: string, extra: Partial<ClusterNode> = {}): ClusterNode => ({
  id: `node-${address}`,
  name,
  address,
  is_control_plane: false,
  ssh_user: "",
  ssh_key_path: "",
  ethernet_interface: "",
  infiniband_interfaces: [],
  state: "healthy",
  last_seen: null,
  machine_id: "",
  ...extra,
});

const CONTROL_NODE = node("spark-01", "192.168.1.100", { id: "control-1", is_control_plane: true });
const PEER_NODE = node("spark-02", "10.0.0.11", { id: "peer-1" });
const PEER_NODE_2 = node("spark-03", "10.0.0.12", { id: "peer-2" });

/** A `DeployOptions` wired to real state, the way `RecipeDrawer` wires it —
 *  needed for anything that checks the value the control produces feeds back
 *  into what the control itself renders (the world size, node checkboxes). */
function ControlledDeployOptions({
  recipe,
  onDeploy = vi.fn(),
  ...rest
}: {
  recipe: RecipeDetail;
  onDeploy?: () => void;
  deploying?: boolean;
  held?: string;
}) {
  const [value, setValue] = useState<DeployOptionsValue>({});
  return <DeployOptions recipe={recipe} value={value} onChange={setValue} onDeploy={onDeploy} {...rest} />;
}

/** How long the preview takes to follow the options: it waits for them to rest
 *  before it asks, so a test waits a little longer than the default. */
const SETTLE = { timeout: 4000 };
const planShown = () => screen.findByTestId("deploy-plan", undefined, SETTLE);
const planAsked = () => waitFor(() => expect(planDeployment).toHaveBeenCalled(), SETTLE);
/** The body of the plan request asked last. */
const lastPlan = () => vi.mocked(planDeployment).mock.calls.at(-1)![0];
const lastPreflight = () => vi.mocked(runPreflight).mock.calls.at(-1)![0];

const engine = (name: string, extra: Partial<EngineSummary> = {}): EngineSummary =>
  ({
    engine: name,
    variant: "default",
    key: `${name}/default`,
    description: "",
    image: `ghcr.io/example/${name}`,
    image_ref: `ghcr.io/example/${name}:0.1.0`,
    version: "0.1.0",
    tag: "0.1.0",
    digest: null,
    legacy_tags: [],
    capabilities: { mods: false, pr_mods: false, solo: true, cluster: false, mesh: false },
    verified: [],
    ports: { api: 8000, rendezvous: null },
    readiness: "/v1/models",
    metrics: "/metrics",
    source: "bundled",
    enabled: true,
    ...extra,
  }) as EngineSummary;

const V1_RECIPE = {
  id: "qwen3-8b",
  name: "Qwen3 8B",
  model: "Qwen/Qwen3-8B",
  container: "vllm-node",
  command: "vllm serve Qwen/Qwen3-8B --port {port}",
  description: "",
  mods: [],
  defaults: {},
  env: {},
  build_args: [],
  solo_only: false,
  cluster_only: false,
} as unknown as RecipeDetail;

const V2_RECIPE = { ...V1_RECIPE, id: "generic", command: "" } as RecipeDetail;

/** A recipe that already declares a shape occupying two nodes. */
const TP2_RECIPE = {
  ...V2_RECIPE,
  id: "tp2",
  defaults: { tensor_parallel: 2, pipeline_parallel: 1 },
  params: { tensor_parallel: 2, pipeline_parallel: 1 },
} as unknown as RecipeDetail;

/** A bundled v2 recipe: the API reports a verdict per engine. */
const DUAL_ENGINE_RECIPE = {
  ...V2_RECIPE,
  id: "bundled/qwen2.5-0.5b-instruct",
  engines: ["vllm", "sglang"],
  engine_support: [
    { engine: "sglang", supported: true, reason: "", enabled: true },
    { engine: "vllm", supported: true, reason: "", enabled: true },
  ],
} as unknown as RecipeDetail;

/** A v1 recipe: the API explains why SGLang cannot run it. */
const REPORTED_V1_RECIPE = {
  ...V1_RECIPE,
  engines: ["vllm"],
  engine_support: [
    {
      engine: "sglang",
      supported: false,
      reason: "recipe carries an engine-specific command for 'vllm'",
      enabled: true,
    },
    { engine: "vllm", supported: true, reason: "", enabled: true },
  ],
} as unknown as RecipeDetail;

const PLAN = {
  deployment_id: "abc123",
  recipe_id: "qwen3-8b",
  recipe_name: "Qwen3 8B",
  name: "Qwen3 8B",
  engine: "vllm",
  variant: "default",
  image_ref: "ghcr.io/example/vllm:0.1.0",
  model: "Qwen/Qwen3-8B",
  solo: true,
  nodes: [],
  node_count: 1,
  port: 9000,
  rendezvous_port: null,
  readiness_path: "/v1/models",
  readiness_url: "http://127.0.0.1:9000/v1/models",
  metrics_path: "/metrics",
  mods: ["fix-qwen"],
  params: {},
  extra_args: [],
  launch_command: "vllm serve Qwen/Qwen3-8B --port 9000",
  ranks: [],
  container: {
    privileged: true,
    network_host: true,
    ipc_host: true,
    shm_size_gb: 64,
  },
  cache_mounts: [],
  warnings: ["recipe container tag 'vllm-node-mxfp4' is not claimed by any engine"],
  runtime: "native",
  created_at: "2026-01-01T00:00:00+00:00",
};

/** A pre-flight that found one thing worth saying, on a named node. */
const CHECK = {
  id: "image",
  title: "Engine image",
  node: "spark-02",
  node_id: "peer-1",
  status: "warn",
  observed: "ghcr.io/example/vllm:0.1.0 is not on spark-02",
  remedy: "Pre-seed it with POST /api/images/sync.",
  delay_bytes: 26_843_545_600,
  costs_time: true,
  detail: {},
};

const REPORT = {
  verdict: "slow",
  summary: "will run, but about 25.0 GB has to transfer first across spark-02",
  can_proceed: true,
  delays: true,
  estimated_transfer_bytes: 26_843_545_600,
  counts: { pass: 8, warn: 1, fail: 0 },
  nodes: [
    { id: "control-1", label: "spark-01", address: "", is_control_plane: true, ranks: [0] },
    { id: "peer-1", label: "spark-02", address: "10.0.0.11", is_control_plane: false, ranks: [1] },
  ],
  checks: [CHECK],
  blocking: [],
  delaying: [CHECK],
  advisories: [],
  plan: {
    recipe_id: "qwen3-8b",
    engine: "vllm",
    variant: "default",
    image_ref: "ghcr.io/example/vllm:0.1.0",
    model: "Qwen/Qwen3-8B",
    port: 9000,
    rendezvous_port: null,
    node_count: 2,
  },
  checked_at: "2026-01-01T00:00:00+00:00",
};

describe("parseExtraArgs", () => {
  it("splits on whitespace", () => {
    expect(parseExtraArgs("--a 1 --b")).toEqual(["--a", "1", "--b"]);
  });

  it("keeps quoted values together", () => {
    expect(parseExtraArgs('--chat-template "my template.jinja"')).toEqual([
      "--chat-template",
      "my template.jinja",
    ]);
  });

  it("is empty for blank input", () => {
    expect(parseExtraArgs("   ")).toEqual([]);
  });
});

describe("eligibleEngines", () => {
  it("limits a v1 command recipe to vLLM", () => {
    const engines = [engine("vllm"), engine("sglang")];
    expect(eligibleEngines(engines, V1_RECIPE, EN).map((e) => e.engine)).toEqual(["vllm"]);
  });

  it("offers every enabled engine for a recipe without a command", () => {
    const engines = [engine("vllm"), engine("sglang")];
    expect(eligibleEngines(engines, V2_RECIPE, EN).map((e) => e.engine)).toEqual(["vllm", "sglang"]);
  });

  it("hides disabled engines", () => {
    const engines = [engine("vllm"), engine("sglang", { enabled: false })];
    expect(eligibleEngines(engines, V2_RECIPE, EN).map((e) => e.engine)).toEqual(["vllm"]);
  });

  it("follows the API's per-engine verdict over the command heuristic", () => {
    const engines = [engine("vllm"), engine("sglang")];
    expect(eligibleEngines(engines, DUAL_ENGINE_RECIPE, EN).map((e) => e.engine)).toEqual([
      "vllm",
      "sglang",
    ]);
  });

  it("drops an engine the API reports as unsupported, keeping its reason", () => {
    const engines = [engine("vllm"), engine("sglang")];
    const choices = engineChoices(engines, REPORTED_V1_RECIPE, EN);

    expect(choices.filter((c) => c.supported).map((c) => c.engine.engine)).toEqual(["vllm"]);
    const refused = choices.find((c) => c.engine.engine === "sglang");
    expect(refused?.supported).toBe(false);
    expect(refused?.reason).toContain("engine-specific command");
  });

  it("keeps an engine with no published image, and says that is why", () => {
    // Not hidden: "the engine I read about is missing from the list" is the
    // harder question to answer than "here it is, and here is why not".
    const engines = [engine("vllm"), engine("llama-cpp", { available: false })];
    const shown = engineChoices(engines, V2_RECIPE, EN).find(
      (c) => c.engine.engine === "llama-cpp",
    );

    expect(shown?.supported).toBe(false);
    expect(shown?.reason).toContain("no image has been published");
  });

  /** The x86 lab: vllm's image is arm64-only, llama-cpp's is multi-arch (#172). */
  it("offers only the variants whose image runs on this fleet", () => {
    const engines = [engine("vllm"), engine("llama-cpp")];
    const recipe = {
      ...V2_RECIPE,
      fit: { verdict: "runs", reason: "", engines: { "llama-cpp": ["default"] } },
    } as typeof V2_RECIPE;
    const choices = engineChoices(engines, recipe, EN);

    expect(choices.filter((c) => c.supported).map((c) => c.engine.engine)).toEqual(["llama-cpp"]);
    expect(choices.find((c) => c.engine.engine === "vllm")?.reason).toBe(
      "no image for this fleet's platform",
    );
  });

  it("narrows nothing while a node's platform is unknown", () => {
    const engines = [engine("vllm"), engine("sglang")];
    const recipe = {
      ...V2_RECIPE,
      fit: { verdict: "unknown", reason: "", engines: { vllm: ["default"] } },
    } as typeof V2_RECIPE;

    expect(eligibleEngines(engines, recipe, EN).map((e) => e.engine)).toEqual(["vllm", "sglang"]);
  });

  it("does not second-guess an older payload that reports no availability", () => {
    const engines = [engine("vllm"), engine("sglang")];

    expect(eligibleEngines(engines, V2_RECIPE, EN).map((e) => e.engine)).toEqual([
      "vllm",
      "sglang",
    ]);
  });

  it("falls back to the command heuristic when no verdict is reported", () => {
    const engines = [engine("vllm"), engine("sglang")];
    const refused = engineChoices(engines, V1_RECIPE, EN).find((c) => c.engine.engine === "sglang");
    expect(refused?.supported).toBe(false);
    expect(refused?.reason).toContain("engine-specific command");
  });
});

describe("DeployOptions", () => {
  beforeEach(() => {
    vi.mocked(fetchEngines).mockResolvedValue({
      default_engine: "vllm",
      engines: [engine("vllm"), engine("sglang")],
    });
    vi.mocked(fetchModels).mockResolvedValue([
      { id: "Qwen/Qwen3-8B" },
      { id: "openai/gpt-oss-120b" },
    ] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(fetchPlacement).mockResolvedValue({ automatic: false });
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const open = async () => {
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    return user;
  };

  /** The engine is chosen beside Deploy, not in the folded panel. */
  const engineOptions = () =>
    Array.from(screen.getByLabelText("Engine").querySelectorAll("option")).map((o) => o.textContent);

  it("offers only the engines the recipe can run", async () => {
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    await waitFor(() => expect(engineOptions()).toEqual(["Recipe default", "vllm · 0.1.0"]));
  });

  it("names the recipe's own engine as the default", async () => {
    render(<DeployOptions recipe={{ ...V1_RECIPE, engine: "vllm" }} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    await waitFor(() => expect(engineOptions()[0]).toBe("vllm (recipe default)"));
  });

  it("shows the engine before anything is opened, and keeps it out of the options fold", async () => {
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    expect(screen.getByLabelText("Engine")).toBeInTheDocument();
    expect(screen.queryByLabelText("Model override")).not.toBeInTheDocument();
    await open();
    await waitFor(() => expect(screen.getByLabelText("Model override")).toBeInTheDocument());
    expect(screen.getAllByLabelText("Engine")).toHaveLength(1);
  });

  it("says why an engine is unavailable", async () => {
    render(<DeployOptions recipe={REPORTED_V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    await open();

    await waitFor(() => expect(screen.getByTestId("engines-unavailable")).toBeInTheDocument());
    expect(screen.getByText(/unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/engine-specific command/)).toBeInTheDocument();
  });

  it("offers both engines for a recipe that declares both", async () => {
    render(<DeployOptions recipe={DUAL_ENGINE_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    await waitFor(() => expect(engineOptions()).toHaveLength(3));
    expect(engineOptions().slice(1)).toEqual(["vllm · 0.1.0", "sglang · 0.1.0"]);
  });

  it("reports the chosen engine", async () => {
    const onChange = vi.fn();
    render(<DeployOptions recipe={V2_RECIPE} value={{}} onChange={onChange} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await waitFor(() => expect(engineOptions()).toContain("sglang · 0.1.0"));
    // engine/variant, not the bare engine name: the backend splits on "/",
    // and two variants of one engine are two different images.
    await user.selectOptions(screen.getByLabelText("Engine"), "sglang/default");
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ engine: "sglang/default" }));
    await user.selectOptions(screen.getByLabelText("Engine"), "");
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ engine: undefined }));
  });

  it("reports a model override", async () => {
    const onChange = vi.fn();
    render(<DeployOptions recipe={V2_RECIPE} value={{}} onChange={onChange} onDeploy={vi.fn()} />);
    const user = await open();
    await user.type(screen.getByLabelText("Model override"), "o");
    expect(onChange).toHaveBeenLastCalledWith({ model: "o" });
  });

  it("parses extra args into argv", async () => {
    const onChange = vi.fn();
    render(<DeployOptions recipe={V2_RECIPE} value={{}} onChange={onChange} onDeploy={vi.fn()} />);
    const user = await open();

    await user.type(screen.getByLabelText("Extra args"), "--x");
    expect(onChange).toHaveBeenLastCalledWith({ extra_args: ["--x"] });
  });

  it("previews the plan by itself: command, image, model and warnings", async () => {
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();

    // Nobody pressed anything: the preview follows the options.
    await planShown();
    // The command and the container are under their own fold.
    expect(screen.queryByText("vllm serve Qwen/Qwen3-8B --port 9000")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Command and container" }));
    expect(screen.getByText("vllm serve Qwen/Qwen3-8B --port 9000")).toBeInTheDocument();
    expect(screen.getByText("ghcr.io/example/vllm:0.1.0")).toBeInTheDocument();
    expect(screen.getByText("Qwen/Qwen3-8B")).toBeInTheDocument();
    expect(screen.getByText("fix-qwen")).toBeInTheDocument();
    expect(screen.getByText(/is not claimed by any engine/)).toBeInTheDocument();
    expect(screen.getByText(/privileged · network host/)).toBeInTheDocument();

    expect(vi.mocked(planDeployment)).toHaveBeenCalledWith({
      recipe_id: "qwen3-8b",
      engine: "vllm",
      model: undefined,
      extra_args: [],
      nodes: undefined,
      // The plan is asked about the shape the form is showing, always — a
      // preview of some other parallelism is a preview of another deployment.
      params: { tensor_parallel: 1, pipeline_parallel: 1 },
    });
  });

  /** A preview is the answer for the options it was asked about: when they
   *  change it stays, said to be updating, and is asked again once they rest. */
  it("keeps the preview, marked as updating, while the options change, and asks again", async () => {
    render(<ControlledDeployOptions recipe={V2_RECIPE} />);
    const user = await open();
    await planShown();
    const asked = vi.mocked(planDeployment).mock.calls.length;

    await user.type(screen.getByLabelText("Extra args"), "--x");

    expect(screen.getByTestId("deploy-plan")).toBeInTheDocument();
    expect(screen.getByText("Updating…")).toBeInTheDocument();
    await waitFor(() => expect(vi.mocked(planDeployment).mock.calls.length).toBeGreaterThan(asked), SETTLE);
    expect(lastPlan().extra_args).toEqual(["--x"]);
    await waitFor(() => expect(screen.queryByText("Updating…")).not.toBeInTheDocument(), SETTLE);
  });

  it("asks only once for a field typed key by key", async () => {
    render(<ControlledDeployOptions recipe={V2_RECIPE} />);
    const user = await open();
    await planShown();
    vi.mocked(planDeployment).mockClear();

    await user.type(screen.getByLabelText("Extra args"), "--long-flag");
    await waitFor(() => expect(planDeployment).toHaveBeenCalled(), SETTLE);
    await new Promise((resolve) => setTimeout(resolve, 700));

    expect(planDeployment).toHaveBeenCalledTimes(1);
    expect(lastPlan().extra_args).toEqual(["--long-flag"]);
  });

  it("asks again at once, and shows the new answer, when Check again is pressed", async () => {
    render(<ControlledDeployOptions recipe={V2_RECIPE} />);
    const user = userEvent.setup();
    await planShown();
    const asked = vi.mocked(planDeployment).mock.calls.length;
    vi.mocked(planDeployment).mockResolvedValue({ ...PLAN, launch_command: "vllm serve again" } as never);

    const again = screen.getByRole("button", { name: "Check again" });
    await waitFor(() => expect(again).toBeEnabled(), SETTLE);
    await user.click(again);

    await waitFor(() => expect(vi.mocked(planDeployment).mock.calls.length).toBe(asked + 1));
    await user.click(screen.getByRole("button", { name: "Command and container" }));
    expect(await screen.findByText("vllm serve again")).toBeInTheDocument();
  });

  it("ignores a preview that lands after the options changed", async () => {
    let land!: (v: never) => void;
    vi.mocked(planDeployment).mockReturnValueOnce(new Promise((r) => (land = r)));
    render(<ControlledDeployOptions recipe={V2_RECIPE} />);
    const user = await open();
    await planAsked();

    await user.type(screen.getByLabelText("Extra args"), "--x");
    await act(async () => land({ ...PLAN, launch_command: "the old answer" } as never));

    expect(screen.queryByTestId("deploy-plan")).not.toBeInTheDocument();
    // Only the answer to the question now on the form is drawn.
    await planShown();
    expect(lastPlan().extra_args).toEqual(["--x"]);
    expect(screen.queryByText("the old answer")).not.toBeInTheDocument();
  });

  it("shows why a plan was refused", async () => {
    vi.mocked(planDeployment).mockRejectedValue(
      new Error("engine 'sglang/default' cannot run this recipe"),
    );
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "sglang" }} onChange={vi.fn()} onDeploy={vi.fn()} />);

    expect(await screen.findByText(/cannot run this recipe/, undefined, SETTLE)).toBeInTheDocument();
    expect(screen.getByTestId("deploy-plan-error")).toBeInTheDocument();
    expect(screen.queryByTestId("deploy-plan")).not.toBeInTheDocument();
    // A failure that is not the server's refusal does not hold Deploy.
    expect(screen.getByTestId("deploy-start")).toBeEnabled();
  });

  it("holds Deploy when the server refused the plan, and not for a memory refusal", async () => {
    vi.mocked(planDeployment).mockRejectedValue(
      new ApiError(400, "400", { detail: "engine 'sglang/default' cannot run this recipe" }),
    );
    const { unmount } = render(
      <DeployOptions recipe={V1_RECIPE} value={{ engine: "sglang" }} onChange={vi.fn()} onDeploy={vi.fn()} />,
    );
    expect(await screen.findByText(/cannot run this recipe/, undefined, SETTLE)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("deploy-start")).toBeDisabled());
    unmount();

    // Memory has its own way past: Deploy asks, and the operator may go on.
    vi.mocked(planDeployment).mockRejectedValue(
      new ApiError(400, "400", { detail: { memory_fit: { reason: "spark-01 has 3 GiB left" } } }),
    );
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    expect(await screen.findByText(/spark-01 has 3 GiB left/, undefined, SETTLE)).toBeInTheDocument();
    expect(screen.getByTestId("deploy-start")).toBeEnabled();
  });

  it("shows the plan's failure in the server's words, without the status code", async () => {
    vi.mocked(planDeployment).mockRejectedValue(new ApiError(409, "409 Conflict", { detail: "port 9000 is taken" }));
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    expect(await screen.findByTestId("deploy-plan-error", undefined, SETTLE)).toHaveTextContent("port 9000 is taken");
    expect(screen.getByTestId("deploy-plan-error")).not.toHaveTextContent("409");
  });
});

describe("describeImagePresence", () => {
  it("says how much will download when the image is absent", () => {
    expect(describeImagePresence({ image_present: false, image_size_bytes: null }, EN)).toBe(
      "image not pulled, several GB will download first",
    );
  });

  it("quotes the known size when the plan has one", () => {
    expect(
      describeImagePresence({ image_present: false, image_size_bytes: 26_843_545_600 }, EN),
    ).toBe("image not pulled, 25.0 GB will download first");
  });

  it("says the image is pulled, with its size", () => {
    expect(
      describeImagePresence({ image_present: true, image_size_bytes: 26_843_545_600 }, EN),
    ).toBe("pulled · 25.0 GB");
  });
});

describe("describeModelPresence", () => {
  it("says the model has to be fetched, and that Deploy will offer to", () => {
    expect(describeModelPresence({ model_present: false }, EN)).toBe(
      "not downloaded — Deploy will offer to fetch it",
    );
  });

  it("says nothing alarming when the model is here", () => {
    expect(describeModelPresence({ model_present: true }, EN)).toBe("downloaded");
  });
});

describe("DeployOptions model presence", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    controlAgent = "auto";
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
  });

  /** The plan is a dry run and permits a missing model, so this was the one
   *  blocking condition the preview stayed silent about — the operator met it
   *  as a 400 after pressing Deploy. */
  it("warns in the preview when the model is not downloaded", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      model: "acme/absent-70b",
      model_present: false,
    } as never);
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await planShown();

    await waitFor(() =>
      expect(screen.getByTestId("deploy-plan-model-presence")).toHaveTextContent(
        "not downloaded",
      ),
    );
  });

  it("lists the environment's names and the mounts, never a credential's value", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      container: {
        ...PLAN.container,
        env: { HF_TOKEN: "[REDACTED]", VLLM_X: "1" },
        mounts: { "/home/op/.cache/huggingface": "/home/spark/.cache/huggingface" },
      },
    } as never);
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await planShown();
    await user.click(screen.getByRole("button", { name: "Command and container" }));

    const env = await screen.findByTestId("deploy-plan-env");
    expect(env).toHaveTextContent("HF_TOKEN, VLLM_X");
    expect(env).not.toHaveTextContent("REDACTED");
    expect(screen.getByTestId("deploy-plan-mounts")).toHaveTextContent(
      "/home/op/.cache/huggingface → /home/spark/.cache/huggingface",
    );
  });

  it("stays quiet when the model is already in the catalogue", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      model: "acme/here-7b",
      model_present: true,
    } as never);
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await planShown();

    await waitFor(() =>
      expect(screen.getByTestId("deploy-plan-model-presence")).toHaveTextContent("downloaded"),
    );
  });

  /** A v1 recipe embeds the model in the command template; there is no model
   *  to have an opinion about, and a row saying "not downloaded" would be a
   *  lie the operator cannot act on. */
  it("says nothing at all when the plan resolves no model", async () => {
    vi.mocked(planDeployment).mockResolvedValue({ ...PLAN, model: "", model_present: true } as never);
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await planShown();

    await screen.findByTestId("deploy-plan");
    expect(screen.queryByTestId("deploy-plan-model-presence")).not.toBeInTheDocument();
  });
});

describe("DeployOptions image presence", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
  });

  it("warns in the preview when the deploy would have to pull first", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      image_present: false,
      image_size_bytes: 26_843_545_600,
    } as never);
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await planShown();

    await waitFor(() =>
      expect(
        screen.getByText("image not pulled, 25.0 GB will download first"),
      ).toBeInTheDocument(),
    );
  });

  it("says nothing alarming when the image is already there", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      image_present: true,
      image_size_bytes: 26_843_545_600,
    } as never);
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await planShown();

    await waitFor(() => expect(screen.getByText("pulled · 25.0 GB")).toBeInTheDocument());
    expect(screen.queryByText(/will download first/)).not.toBeInTheDocument();
  });

});

/** The preview is where an operator decides, so it is where the pre-flight goes. */
describe("DeployOptions pre-flight", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const previewed = async () => {
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await planShown();
    return user;
  };

  it("asks the pre-flight the same question it asked the plan", async () => {
    await previewed();

    await waitFor(() => expect(screen.getByTestId("preflight")).toBeInTheDocument());
    expect(vi.mocked(runPreflight)).toHaveBeenCalledWith(
      lastPlan(),
    );
  });

  it("shows the verdict and names the node and the remedy", async () => {
    await previewed();

    await waitFor(() => expect(screen.getByTestId("preflight")).toBeInTheDocument());
    expect(screen.getByTestId("preflight-verdict")).toHaveTextContent("Ready, but slow");
    expect(screen.getByText(/is not on spark-02/)).toBeInTheDocument();
    expect(screen.getByText(/Pre-seed it with/)).toBeInTheDocument();
  });

  it("puts the shape the pre-flight offers into the fields, and previews it again", async () => {
    const split = {
      ...CHECK,
      id: "split",
      title: "Model split",
      status: "fail",
      node: "spark-01",
      observed: "tp*pp is 1 and 2 nodes are selected",
      remedy: "",
      costs_time: false,
      delay_bytes: 0,
      detail: { suggest_tensor_parallel: 2, suggest_pipeline_parallel: 1 },
    };
    vi.mocked(runPreflight).mockResolvedValue({
      ...REPORT,
      verdict: "blocked",
      can_proceed: false,
      blocking: [split],
      delaying: [],
      checks: [split],
    } as never);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await planShown();

    await user.click(await screen.findByTestId("preflight-use-shape"));
    await user.click(screen.getByRole("button", { name: /more options/i }));

    expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2);
    expect(screen.getByLabelText("Pipeline parallel")).toHaveValue(1);
    await waitFor(() => expect(lastPlan().params).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 }), SETTLE);
  });

  it("still shows the plan when the pre-flight itself fails", async () => {
    vi.mocked(runPreflight).mockRejectedValue(new Error("preflight exploded"));
    await previewed();

    await waitFor(() => expect(screen.getByTestId("deploy-plan")).toBeInTheDocument());
    expect(screen.queryByTestId("preflight")).not.toBeInTheDocument();
  });
});

/** A single-node registry has exactly one possible answer to "which nodes take
 *  part" — the control node, alone — so there is nothing for a selector to
 *  offer, and one should not appear just because the feature exists. */
describe("the parallelism a recipe declares", () => {
  it("is 1x1 when the recipe says nothing", () => {
    expect(recipeParallelism(V1_RECIPE)).toEqual({ tensor_parallel: 1, pipeline_parallel: 1 });
  });

  it("is what the recipe declares", () => {
    expect(recipeParallelism(TP2_RECIPE)).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 });
  });

  it("reads `params`, which is the name the v2 schema uses", () => {
    const recipe = {
      ...V2_RECIPE,
      defaults: {},
      params: { tensor_parallel: 4, pipeline_parallel: 2 },
    } as unknown as RecipeDetail;
    expect(recipeParallelism(recipe)).toEqual({ tensor_parallel: 4, pipeline_parallel: 2 });
  });

  /** Recipes are YAML an operator can hand-edit, so the value can be a string
   *  or nonsense. Neither should put NaN into a request body. */
  it("takes a numeric string, and refuses anything that is not a count", () => {
    const stringy = { ...V2_RECIPE, params: { tensor_parallel: "2" } } as unknown as RecipeDetail;
    expect(recipeParallelism(stringy).tensor_parallel).toBe(2);
    const junk = {
      ...V2_RECIPE,
      params: { tensor_parallel: "many", pipeline_parallel: 0 },
    } as unknown as RecipeDetail;
    expect(recipeParallelism(junk)).toEqual({ tensor_parallel: 1, pipeline_parallel: 1 });
  });
});

describe("proposeParallelism", () => {
  it("leaves a shape that already fits alone", () => {
    const fits = { tensor_parallel: 2, pipeline_parallel: 1 };
    expect(proposeParallelism(2, fits)).toBe(fits);
  });

  /** The whole point: ticking a second node must leave a form that deploys. */
  it("widens tensor parallelism to the node count", () => {
    expect(proposeParallelism(2, { tensor_parallel: 1, pipeline_parallel: 1 })).toEqual({
      tensor_parallel: 2,
      pipeline_parallel: 1,
    });
    expect(proposeParallelism(4, { tensor_parallel: 1, pipeline_parallel: 1 })).toEqual({
      tensor_parallel: 4,
      pipeline_parallel: 1,
    });
  });

  it("comes back down when peers are unticked", () => {
    expect(proposeParallelism(1, { tensor_parallel: 4, pipeline_parallel: 1 })).toEqual({
      tensor_parallel: 1,
      pipeline_parallel: 1,
    });
  });

  /** A pipeline depth is a property of the model's layers, not of how many
   *  machines happen to be ticked, so it survives when it still divides. */
  it("keeps a pipeline depth the node count divides by", () => {
    expect(proposeParallelism(4, { tensor_parallel: 1, pipeline_parallel: 2 })).toEqual({
      tensor_parallel: 2,
      pipeline_parallel: 2,
    });
  });

  it("falls back to a flat shape when the depth does not divide", () => {
    expect(proposeParallelism(3, { tensor_parallel: 1, pipeline_parallel: 2 })).toEqual({
      tensor_parallel: 3,
      pipeline_parallel: 1,
    });
  });

  it("counts the product as the nodes occupied", () => {
    expect(occupancy({ tensor_parallel: 2, pipeline_parallel: 3 })).toBe(6);
  });
});

describe("describeOccupancy", () => {
  it("says a matching shape uses exactly the nodes selected", () => {
    const fit = describeOccupancy({ tensor_parallel: 2, pipeline_parallel: 1 }, 2, EN);
    expect(fit.fits).toBe(true);
    expect(fit.text).toBe("tp=2 pp=1 uses 2 nodes, one GPU each.");
  });

  it("uses the singular for a solo deployment", () => {
    expect(describeOccupancy({ tensor_parallel: 1, pipeline_parallel: 1 }, 1, EN).text).toBe(
      "tp=1 pp=1 uses 1 node, one GPU each.",
    );
  });

  it("says what to do when the shape is too small for the nodes chosen", () => {
    const fit = describeOccupancy({ tensor_parallel: 1, pipeline_parallel: 1 }, 2, EN);
    expect(fit.fits).toBe(false);
    expect(fit.text).toBe(
      "tp=1 pp=1 uses 1 node, and 2 nodes are chosen. Choose fewer nodes or raise the parallelism.",
    );
  });

  it("says what to do when the shape is too large for the nodes chosen", () => {
    const fit = describeOccupancy({ tensor_parallel: 4, pipeline_parallel: 1 }, 2, EN);
    expect(fit.fits).toBe(false);
    expect(fit.text).toBe(
      "tp=4 pp=1 needs 4 nodes, and this is 2 nodes. Choose more nodes or lower the parallelism.",
    );
  });
});

describe("deployParams", () => {
  it("sends the recipe's own shape when the operator has changed nothing", () => {
    expect(deployParams(TP2_RECIPE, {})).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 });
  });

  it("sends what the operator set", () => {
    expect(deployParams(V1_RECIPE, { tensor_parallel: 4, pipeline_parallel: 2 })).toEqual({
      tensor_parallel: 4,
      pipeline_parallel: 2,
    });
  });
});

describe("DeployOptions parallelism", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const openOptions = async () => {
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-parallelism")).toBeInTheDocument());
    return user;
  };

  it("seeds both fields from the recipe, so the number shown is the number sent", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    await openOptions();

    expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2);
    expect(screen.getByLabelText("Pipeline parallel")).toHaveValue(1);
  });

  it("seeds a recipe that declares nothing at 1", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openOptions();

    expect(screen.getByLabelText("Tensor parallel")).toHaveValue(1);
  });

  it("proposes the shape that fits as nodes are picked", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = await openOptions();

    // Automatic takes as many nodes as the shape occupies.
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=2 pp=1 uses 2 nodes");
    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(1));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));

    await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2));
    expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes");
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=2 pp=1 uses 2 nodes");
  });

  it("follows the node count back down when a node is unticked", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = await openOptions();

    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));

    await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(1));
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("uses 1 node");
  });

  it("opens a two-node recipe on automatic, with its own shape", async () => {
    const onChange = vi.fn();
    function Spy() {
      const [value, setValue] = useState<DeployOptionsValue>({});
      return (
        <DeployOptions
          recipe={TP2_RECIPE}
          value={value}
          onDeploy={vi.fn()}
          onChange={(next) => {
            onChange(next);
            setValue(next);
          }}
        />
      );
    }
    render(<Spy />);

    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ nodeMode: "auto", nodes: undefined, tensor_parallel: 2 }),
      ),
    );
    await openOptions();
    expect(screen.getByLabelText(/automatic/i)).toBeChecked();
    expect(screen.getByLabelText(new RegExp(PEER_NODE.name))).not.toBeChecked();
    expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes, ranks 0-1");
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=2 pp=1 uses 2 nodes");
  });

  it("starts a recipe that runs on one node on automatic, with no node picked", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openOptions();

    expect(screen.getByLabelText(/automatic/i)).toBeChecked();
    expect(screen.getByLabelText(new RegExp(PEER_NODE.name))).not.toBeChecked();
    // One node needs no line about ranks.
    expect(screen.queryByTestId("deploy-world-size")).not.toBeInTheDocument();
  });

  /** Ticking nodes is the more recent word about the shape: a shape that does
   *  not occupy the nodes ticked cannot run on them, typed or not. */
  it("reshapes to the nodes ticked, also after the operator typed a shape", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = await openOptions();

    const tp = screen.getByLabelText("Tensor parallel");
    await user.clear(tp);
    await user.type(tp, "4");
    await waitFor(() => expect(tp).toHaveValue(4));

    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await waitFor(() => expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes"));
    expect(tp).toHaveValue(2);
    expect(screen.getByLabelText("Pipeline parallel")).toHaveValue(1);
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=2 pp=1 uses 2 nodes");
  });

  it("shows the mismatch live while a shape is being typed", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = await openOptions();

    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await waitFor(() =>
      expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("uses 2 nodes"),
    );

    const tp = screen.getByLabelText("Tensor parallel");
    await user.clear(tp);
    await user.type(tp, "1");
    await waitFor(() =>
      expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=1 pp=1 uses 1 node, and 2 nodes are chosen"),
    );
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("Choose fewer nodes or raise the parallelism");
  });

  /** Half-typed text is not an instruction. Clearing the field to retype must
   *  not snap the value back to a digit — that is how "2" becomes "12". */
  it("keeps the last whole number while the field is empty", async () => {
    const onChange = vi.fn();
    render(<DeployOptions recipe={TP2_RECIPE} value={{ tensor_parallel: 2 }} onChange={onChange} onDeploy={vi.fn()} />);
    const user = await openOptions();

    onChange.mockClear();
    await user.clear(screen.getByLabelText("Tensor parallel"));
    expect(screen.getByLabelText("Tensor parallel")).toHaveValue(null);
    expect(onChange).not.toHaveBeenCalled();
  });

  it("sends the shape to the plan and the pre-flight, and the same one to both", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = await openOptions();

    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(2));
    await planShown();

    await planAsked();
    const planned = lastPlan();
    expect(planned.params).toEqual({ tensor_parallel: 2, pipeline_parallel: 1 });
    await waitFor(() => expect(runPreflight).toHaveBeenCalled(), SETTLE);
    expect(lastPreflight().params).toEqual(planned.params);
  });

  it("sends a pipeline depth the operator set", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = await openOptions();

    const pp = screen.getByLabelText("Pipeline parallel");
    await user.clear(pp);
    await user.type(pp, "2");
    await waitFor(() => expect(pp).toHaveValue(2));
    await planShown();

    await planAsked();
    expect(lastPlan().params).toMatchObject({
      pipeline_parallel: 2,
    });
  });

  /** The registry can hold one node, or none, and the shape still matters:
   *  a tp of 2 on one node is refused just as loudly. */
  it("offers the control with no node selector at all", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    await openOptions();

    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=2 pp=1 needs 2 nodes, and this is 1 node");
  });
});

describe("DeployOptions node selection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  it("shows no node control when the registry has only the control node", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByLabelText("Model override")).toBeInTheDocument());
    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
  });

  it("shows no node control when the registry is empty", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([]);
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByLabelText("Model override")).toBeInTheDocument());
    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
  });

  it("lets the operator pick nodes and reports the world size as ranks", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes, ranks 0-1");

    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await waitFor(() =>
      expect(screen.queryByTestId("deploy-world-size")).not.toBeInTheDocument(),
    );

    await user.click(screen.getByLabelText(new RegExp(PEER_NODE_2.name)));
    await waitFor(() =>
      expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes, ranks 0-1"),
    );

    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await waitFor(() =>
      expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("3 nodes, ranks 0-2"),
    );
  });

  it("never lists a node that is not schedulable, and says which were left out", async () => {
    const off = node("spark-09", "10.0.0.19", { id: "peer-9", schedulable: false });
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, off]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.queryByLabelText(/spark-09/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/spark-02/)).toBeInTheDocument();
    expect(screen.getByTestId("deploy-hidden-nodes")).toHaveTextContent("spark-09");
  });

  it("lets the operator choose among peers when the control node takes no runs", async () => {
    const control = { ...CONTROL_NODE, schedulable: false };
    vi.mocked(fetchNodes).mockResolvedValue([control, PEER_NODE_2, PEER_NODE]);
    const onChange = vi.fn();
    function Harness() {
      const [value, setValue] = useState<DeployOptionsValue>({});
      return (
        <DeployOptions
          recipe={V1_RECIPE}
          value={value}
          onDeploy={vi.fn()}
          onChange={(v) => {
            onChange(v);
            setValue(v);
          }}
        />
      );
    }
    render(<Harness />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.queryByLabelText(/spark-01/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/automatic/i)).toBeChecked();

    await user.click(screen.getByLabelText(/spark-03/));
    expect(screen.getByLabelText(/spark-03/)).toBeChecked();
    expect(screen.getByLabelText(/automatic/i)).not.toBeChecked();
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ nodeMode: "manual", nodes: [PEER_NODE_2.address] }),
    );
  });

  it("keeps the old reading for a missing control row when the deployment is not control-only", async () => {
    controlAgent = "auto";
    vi.mocked(fetchNodes).mockResolvedValue([PEER_NODE, PEER_NODE_2]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    // This machine counts as a node, so a solo run is one node and no peer is ticked.
    expect(screen.getByLabelText(/spark-02/)).not.toBeChecked();
    // One node needs no line about ranks.
    expect(screen.queryByTestId("deploy-world-size")).not.toBeInTheDocument();
  });

  it("counts only the peers when there is no control node at all", async () => {
    controlAgent = "off";
    vi.mocked(fetchNodes).mockResolvedValue([PEER_NODE]);
    const { unmount } = render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    // One node to choose from: nothing to pick, and the run is one node wide.
    await waitFor(() => expect(screen.getByTestId("deploy-occupancy")).toBeInTheDocument());
    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("uses 1 node");
    unmount();

    vi.mocked(fetchNodes).mockResolvedValue([PEER_NODE, PEER_NODE_2]);
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.getByLabelText(/automatic/i)).toBeChecked();
    expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes, ranks 0-1");
    expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("uses 2 nodes");
  });

  it("never offers a stale control row in a control-only deployment", async () => {
    controlAgent = "off";
    // /api/nodes reports the stale row as not schedulable.
    vi.mocked(fetchNodes).mockResolvedValue([
      { ...CONTROL_NODE, schedulable: false },
      PEER_NODE,
      PEER_NODE_2,
    ]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.queryByLabelText(/spark-01/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/spark-02/)).toBeInTheDocument();
  });

  it("lists no stale control row as switched off in a control-only deployment", async () => {
    controlAgent = "off";
    vi.mocked(fetchNodes).mockResolvedValue([{ ...CONTROL_NODE, schedulable: false }, PEER_NODE, PEER_NODE_2]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.queryByTestId("deploy-hidden-nodes")).not.toBeInTheDocument();
  });

  it("does not re-seed over the operator's choice when the config says control-only late", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    const user = userEvent.setup();
    const { rerender } = render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    await user.click(screen.getByLabelText(/spark-03/));
    expect(screen.getByLabelText(/spark-03/)).toBeChecked();
    controlAgent = "off";
    rerender(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    expect(screen.getByLabelText(/spark-03/)).toBeChecked();
  });

  it("says so when no node takes runs", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([{ ...CONTROL_NODE, schedulable: false }]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    expect(await screen.findByTestId("deploy-no-schedulable")).toBeInTheDocument();
    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
  });

  it("still says which nodes were left out when none remain to choose between", async () => {
    const off = node("spark-09", "10.0.0.19", { id: "peer-9", schedulable: false });
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, off]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /more options/i }));
    expect(await screen.findByTestId("deploy-hidden-nodes")).toHaveTextContent("spark-09");
    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
  });

  it("drops a node switched off while the dialog was closed and goes back to automatic", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    const onChange = vi.fn();
    function Harness() {
      const [value, setValue] = useState<DeployOptionsValue>({});
      return (
        <DeployOptions
          recipe={V1_RECIPE}
          value={value}
          onDeploy={vi.fn()}
          onChange={(v) => {
            onChange(v);
            setValue(v);
          }}
        />
      );
    }
    render(<Harness />);
    const user = userEvent.setup();
    const toggle = screen.getByRole("button", { name: /more options/i });
    await user.click(toggle);
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    await user.click(screen.getByLabelText(/spark-02/));
    await waitFor(() => expect(screen.getByLabelText(/spark-02/)).toBeChecked());

    // spark-02 is switched off elsewhere; reopening reads the registry again.
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, { ...PEER_NODE, schedulable: false }, PEER_NODE_2]);
    await user.click(toggle);
    await user.click(toggle);
    await waitFor(() => expect(screen.queryByLabelText(/spark-02/)).not.toBeInTheDocument());
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ nodeMode: "auto", nodes: undefined }),
    );
    expect(screen.getByLabelText(/automatic/i)).toBeChecked();
    // One node needs no line about ranks.
    expect(screen.queryByTestId("deploy-world-size")).not.toBeInTheDocument();
  });

  it("raises no notice when more than one node is selected", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE]);
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));

    await waitFor(() =>
      expect(screen.getByTestId("deploy-world-size")).toHaveTextContent("2 nodes"),
    );
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it("lets the control node be picked like any other", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE]);
    const onChange = vi.fn();
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={onChange} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    const control = screen.getByLabelText(new RegExp(CONTROL_NODE.name)) as HTMLInputElement;
    expect(control.disabled).toBe(false);
    await user.click(control);
    // Named alone, it plans as the unnamed solo run (the server normalises it).
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ nodeMode: "manual", nodes: [CONTROL_NODE.address] }),
    );
  });

  it("puts the control node first and sends only the selected addresses to the plan and pre-flight", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await planShown();

    await planAsked();
    expect(lastPlan()).toMatchObject({
      nodes: [CONTROL_NODE.address, PEER_NODE.address],
    });
    await waitFor(() => expect(runPreflight).toHaveBeenCalled(), SETTLE);
    expect(lastPreflight()).toMatchObject({
      nodes: [CONTROL_NODE.address, PEER_NODE.address],
    });
    // The one that leads says so.
    expect(screen.getByTestId("deploy-node-leader")).toBeInTheDocument();
  });
});

describe("engine picker with two variants of one engine", () => {
  // Publishing vllm-b12x makes this real: two images with different kernels.
  // The picker used to render `value={engine.engine}`, so both options said
  // "vllm · 0.1.0" and both deployed the default variant.
  const vllm = {
    engine: "vllm",
    variant: "default",
    key: "vllm/default",
    version: "0.1.0",
  } as unknown as EngineSummary;
  const b12x = {
    engine: "vllm",
    variant: "b12x",
    key: "vllm/b12x",
    version: "0.1.0",
  } as unknown as EngineSummary;

  it("names the variant, and says nothing where there is none", () => {
    expect(engineLabel(vllm)).toBe("vllm · 0.1.0");
    expect(engineLabel(b12x)).toBe("vllm/b12x · 0.1.0");
  });

  it("gives each variant its own option value", () => {
    // registry.select() splits the value on "/", so engine/variant is the
    // wire form. A bare "vllm" for the b12x option deploys the other image.
    const options = [vllm, b12x].map((e) => ({ value: e.key, label: engineLabel(e) }));
    expect(options.map((o) => o.value)).toEqual(["vllm/default", "vllm/b12x"]);
    expect(new Set(options.map((o) => o.label)).size).toBe(2);
  });
});

describe("DeployOptions when the form's own lookups fail", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  /** Three independent lookups fill this form. None of them is the form: a
   *  node registry that cannot be reached must not cost the operator the
   *  engine picker, the args field or the preview. */
  it("still previews, and says what failed, when the engine, model and node lookups all fail", async () => {
    vi.mocked(fetchEngines).mockRejectedValue(new Error("engines are down"));
    vi.mocked(fetchModels).mockRejectedValue(new Error("no catalogue"));
    vi.mocked(fetchNodes).mockRejectedValue(new Error("no registry"));

    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));

    await waitFor(() => expect(screen.getByLabelText("Model override")).toBeInTheDocument());
    // No registry means no topology to choose, but it is said, not drawn as
    // a cluster of one: the lookups that failed are named with the reason.
    expect(screen.queryByTestId("deploy-nodes")).not.toBeInTheDocument();
    expect(screen.getByTestId("deploy-read-error-nodes")).toHaveTextContent("Could not read the nodes: no registry");
    expect(screen.getByTestId("deploy-read-error-engines")).toHaveTextContent("engines are down");
    expect(screen.getByTestId("deploy-read-error-models")).toHaveTextContent("no catalogue");

    await planShown();
    // With no list of nodes the run cannot be placed, so Deploy waits.
    expect(screen.getByTestId("deploy-start")).toBeDisabled();
  });

  /** Deploy is off while there is no node list: a run sent without one would be
   *  placed by a control plane the form could not see into. */
  it("holds the deploy while no node can be read, and lets go once they load", async () => {
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockRejectedValueOnce(new Error("no registry")).mockResolvedValue([CONTROL_NODE, PEER_NODE]);

    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("deploy-start")).toBeDisabled());
    expect(screen.getByRole("button", { name: "Check again" })).toBeDisabled();
    expect(screen.getByTestId("deploy-read-error-nodes")).toHaveTextContent("Could not read the nodes: no registry");

    // Opening the options reads the registry again.
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-start")).toBeEnabled());
    expect(screen.queryByTestId("deploy-read-error-nodes")).toBeNull();
  });

  it("offers a Retry beside the failed node read, outside the options, and Deploy is let go when it works", async () => {
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockRejectedValueOnce(new Error("no registry")).mockResolvedValue([CONTROL_NODE, PEER_NODE]);

    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    // The options are still closed: the message and its button are not inside them.
    const retry = await screen.findByTestId("deploy-read-retry-nodes");
    expect(screen.getByTestId("deploy-start")).toBeDisabled();

    await userEvent.setup().click(retry);
    await waitFor(() => expect(screen.getByTestId("deploy-start")).toBeEnabled());
    expect(screen.queryByTestId("deploy-read-error-nodes")).toBeNull();
  });

  it("tries the node read again by itself while there are no nodes", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(fetchEngines).mockResolvedValue({ engines: [] } as never);
      vi.mocked(fetchModels).mockResolvedValue([] as never);
      vi.mocked(fetchNodes).mockRejectedValueOnce(new Error("no registry")).mockResolvedValue([CONTROL_NODE, PEER_NODE]);

      render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
      await act(async () => {});
      expect(screen.getByTestId("deploy-start")).toBeDisabled();

      await act(async () => void vi.advanceTimersByTime(5100));
      expect(screen.getByTestId("deploy-start")).toBeEnabled();
      expect(vi.mocked(fetchNodes)).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops a node read that finishes after a newer one, and does not start a tick on top of one", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(fetchEngines).mockResolvedValue({ engines: [] } as never);
      vi.mocked(fetchModels).mockResolvedValue([] as never);
      let failLate!: (e: Error) => void;
      vi.mocked(fetchNodes)
        .mockRejectedValueOnce(new Error("first"))
        .mockImplementationOnce(() => new Promise((_, reject) => (failLate = reject)) as never)
        .mockResolvedValue([CONTROL_NODE, PEER_NODE]);
      render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
      await act(async () => {});
      expect(screen.getByTestId("deploy-start")).toBeDisabled();

      // The tick starts a read that hangs; the next tick must not start another.
      await act(async () => void vi.advanceTimersByTime(5100));
      await act(async () => void vi.advanceTimersByTime(5100));
      expect(vi.mocked(fetchNodes)).toHaveBeenCalledTimes(2);

      // A manual Retry is a newer read: it succeeds, and the hung one failing
      // afterwards must not bring the error back.
      await act(async () => screen.getByTestId("deploy-read-retry-nodes").click());
      expect(screen.getByTestId("deploy-start")).toBeEnabled();
      await act(async () => failLate(new Error("late")));
      expect(screen.queryByTestId("deploy-read-error-nodes")).toBeNull();
      expect(screen.getByTestId("deploy-start")).toBeEnabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the nodes it already had when a later read fails", async () => {
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValueOnce([CONTROL_NODE, PEER_NODE]).mockRejectedValue(new Error("blip"));

    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    // Close and reopen: the second read fails and the list stays.
    await user.click(screen.getByRole("button", { name: /more options/i }));
    expect(await screen.findByTestId("deploy-read-error-nodes")).toHaveTextContent("blip");
    expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument();
    // A list that was read is still a list: Deploy is not held for a blip.
    expect(screen.getByTestId("deploy-start")).toBeEnabled();
  });

  it("keeps the engine picker's one always-valid option when engines cannot be read", async () => {
    vi.mocked(fetchEngines).mockRejectedValue(new Error("engines are down"));
    render(<DeployOptions recipe={V1_RECIPE} value={{}} onChange={vi.fn()} onDeploy={vi.fn()} />);
    await waitFor(() => expect(fetchEngines).toHaveBeenCalled());
    expect(screen.getByLabelText("Engine")).toHaveValue("");
    expect(screen.getByRole("option", { name: "Recipe default" })).toBeInTheDocument();
    expect(await screen.findByText(/Could not read the engines: engines are down/)).toBeInTheDocument();
  });

  it("goes back to automatic when automatic is picked again", async () => {
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE]);

    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());

    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    expect(screen.getByLabelText(new RegExp(PEER_NODE.name))).toBeChecked();
    await user.click(screen.getByLabelText(/automatic/i));
    expect(screen.getByLabelText(/automatic/i)).toBeChecked();
    expect(screen.getByLabelText(new RegExp(PEER_NODE.name))).not.toBeChecked();
  });
});

describe("describeModelSource", () => {
  const PATH = "/home/spark/.cache/huggingface/hub/models--a--b/snapshots/r/m.gguf";

  it("names the cache and the file, because the path is the evidence", () => {
    expect(describeModelSource({ model_source: "hf-cache", model_path: PATH }, EN)).toBe(
      `the model cache on the node · ${PATH}`,
    );
  });

  it("says the engine will fetch its own copy when nothing was resolved", () => {
    expect(describeModelSource({ model_source: "engine-download", model_path: "" }, EN)).toBe(
      "the engine fetches its own copy",
    );
  });
});

describe("DeployOptions model source", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
  });

  async function preview() {
    render(<DeployOptions recipe={V1_RECIPE} value={{ engine: "vllm" }} onChange={vi.fn()} onDeploy={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await planShown();
  }

  it("shows the resolved file when the node already holds it", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      model: "PrismML/Bonsai-2-27B-GGUF",
      model_source: "hf-cache",
      model_path: "/home/spark/.cache/huggingface/hub/models--a--b/snapshots/r/m.gguf",
    } as never);

    await preview();

    await waitFor(() =>
      expect(screen.getByTestId("deploy-plan-model-source")).toHaveTextContent("m.gguf"),
    );
  });

  it("says so when the engine will download a second copy", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      model: "PrismML/Bonsai-2-27B-GGUF",
      model_source: "engine-download",
      model_path: "",
    } as never);

    await preview();

    await waitFor(() =>
      expect(screen.getByTestId("deploy-plan-model-source")).toHaveTextContent(
        "fetches its own copy",
      ),
    );
  });

  /** Every other engine reads the snapshot the catalogue lists, so there is no
   *  choice to report and a row claiming one would be noise. */
  it("says nothing for an engine that is handed a model id", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      model: "Qwen/Qwen3-8B",
      model_source: "",
      model_path: "",
    } as never);

    await preview();

    await waitFor(() => expect(screen.getByText(/preview/i)).toBeInTheDocument());
    expect(screen.queryByTestId("deploy-plan-model-source")).toBeNull();
  });

  it("says when memory will be compacted before launch, and otherwise nothing", async () => {
    vi.mocked(planDeployment).mockResolvedValue({ ...PLAN, compact_before_launch: true } as never);
    await preview();
    await waitFor(() =>
      expect(screen.getByTestId("deploy-plan-compaction")).toHaveTextContent("compacted"),
    );
  });

  it("says nothing about compaction while the setting is off", async () => {
    vi.mocked(planDeployment).mockResolvedValue({ ...PLAN, compact_before_launch: false } as never);
    await preview();
    await waitFor(() => expect(screen.getByText(/preview/i)).toBeInTheDocument());
    expect(screen.queryByTestId("deploy-plan-compaction")).toBeNull();
  });
});

/** A recipe from the OCI collection: every one of them says `port: 8000`. */
const PORT_RECIPE = {
  ...V2_RECIPE,
  id: "oci-port",
  defaults: { port: 8000 },
  params: { port: 8000 },
} as unknown as RecipeDetail;

describe("recipePort and parsePort", () => {
  it("reads the recipe's preference, and nothing that is not a port", () => {
    expect(recipePort(PORT_RECIPE)).toBe(8000);
    expect(recipePort(V1_RECIPE)).toBeUndefined();
    expect(recipePort({ ...V2_RECIPE, params: { port: "9001" } } as unknown as RecipeDetail)).toBe(
      9001,
    );
  });

  it("takes only a whole number from 1 to 65535", () => {
    expect(parsePort("8000")).toBe(8000);
    expect(parsePort(" 9001 ")).toBe(9001);
    expect(parsePort("0")).toBeUndefined();
    expect(parsePort("65536")).toBeUndefined();
    expect(parsePort("80a")).toBeUndefined();
    expect(parsePort("")).toBeUndefined();
  });
});

describe("deployParams port", () => {
  /** The recipe's port stays with the recipe: sent, it would become a pin. */
  it("sends no port when none was typed", () => {
    expect(deployParams(PORT_RECIPE, {})).not.toHaveProperty("port");
  });

  it("sends a typed port, which the server keeps as a pin", () => {
    expect(deployParams(PORT_RECIPE, { port: 8123 })).toMatchObject({ port: 8123 });
  });
});

describe("DeployOptions port", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(planDeployment).mockResolvedValue({ ...PLAN, port: 8000, warnings: [] } as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const open = async (recipe: RecipeDetail = PORT_RECIPE) => {
    render(<ControlledDeployOptions recipe={recipe} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    return user;
  };

  it("is empty with the recipe's port as its placeholder", async () => {
    await open();

    const field = screen.getByTestId("deploy-port");
    expect(field).toHaveValue("");
    expect(field).toHaveAttribute("placeholder", "8000");
    expect(screen.getByLabelText("API port")).toBe(field);
  });

  it("says the planner picks one when the recipe names none", async () => {
    await open(V1_RECIPE);

    expect(screen.getByTestId("deploy-port")).toHaveAttribute("placeholder", "next free");
  });

  it("previews without a port when the field is empty", async () => {
    await open();

    await planShown();

    await planAsked();
    expect(lastPlan().params).not.toHaveProperty("port");
  });

  it("sends a typed port as a pin, to the plan and the pre-flight alike", async () => {
    const user = await open();

    await user.type(screen.getByTestId("deploy-port"), "8123");
    await planShown();

    await waitFor(() => expect(runPreflight).toHaveBeenCalled(), SETTLE);
    expect(lastPlan().params).toMatchObject({ port: 8123 });
    expect(lastPreflight().params).toMatchObject({ port: 8123 });
  });

  it("refuses what is not a port, and sends nothing for it", async () => {
    const user = await open();

    const field = screen.getByTestId("deploy-port");
    await user.type(field, "99999");

    expect(screen.getByText("A port is a whole number from 1 to 65535.")).toBeInTheDocument();
    expect(field).toHaveAttribute("aria-invalid", "true");
    await planShown();
    await planAsked();
    expect(lastPlan().params).not.toHaveProperty("port");
  });

  it("goes back to the preference when the field is cleared", async () => {
    const user = await open();

    const field = screen.getByTestId("deploy-port");
    await user.type(field, "8123");
    await user.clear(field);
    await planShown();

    await planAsked();
    expect(lastPlan().params).not.toHaveProperty("port");
  });

  it("shows the port the plan chose, and that it moved", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      port: 9000,
      warnings: ["port 8000 is held by run first; this run gets 9000"],
    } as never);
    await open();

    await planShown();

    await waitFor(() =>
      expect(screen.getByTestId("deploy-plan-port")).toHaveTextContent("9000 · moved from 8000"),
    );
    expect(
      screen.getByText("port 8000 is held by run first; this run gets 9000"),
    ).toBeInTheDocument();
  });

  it("says nothing moved when the plan kept the preference", async () => {
    await open();

    await planShown();

    await waitFor(() => expect(screen.getByTestId("deploy-plan-port")).toHaveTextContent("8000"));
    expect(screen.getByTestId("deploy-plan-port")).not.toHaveTextContent("moved");
  });
});

/** A recipe that names its memory fraction, as the bundled smoke test does. */
const FRACTION_RECIPE = {
  ...V2_RECIPE,
  id: "fraction",
  defaults: { gpu_memory_utilization: 0.2 },
  params: { gpu_memory_utilization: 0.2 },
} as unknown as RecipeDetail;

const GIB = 1024 ** 3;

/** The control node, with run `qwen` already holding 0.80 of it. */
const SHARED: MemoryBudget = {
  node: "",
  key: "",
  label: "spark-01",
  total_bytes: 121 * GIB,
  reserve_bytes: 4 * GIB,
  holders: [
    {
      id: "q1",
      name: "qwen",
      fraction: 0.8,
      bytes: 96.8 * GIB,
      source: "fraction",
      reason: "",
    },
  ],
  held_bytes: 96.8 * GIB,
  left_bytes: 20.2 * GIB,
  max_fraction: 0.16,
  claim_fraction: 0.5,
  claim_bytes: 60.5 * GIB,
  fits: false,
  complete: true,
  reason: "",
  unknown: [],
};

describe("recipeFraction and parseFraction", () => {
  it("reads the recipe's fraction, and nothing that is not one", () => {
    expect(recipeFraction(FRACTION_RECIPE)).toBe(0.2);
    expect(recipeFraction(V1_RECIPE)).toBeUndefined();
  });

  it("takes only a number above 0 and at most 1", () => {
    expect(parseFraction("0.5")).toBe(0.5);
    expect(parseFraction(" .16 ")).toBe(0.16);
    expect(parseFraction("1")).toBe(1);
    expect(parseFraction("0")).toBeUndefined();
    expect(parseFraction("1.2")).toBeUndefined();
    expect(parseFraction("half")).toBeUndefined();
    expect(parseFraction("")).toBeUndefined();
  });
});

describe("deployParams gpu_memory_utilization", () => {
  it("sends none when none was typed, and a typed one as given", () => {
    expect(deployParams(FRACTION_RECIPE, {})).not.toHaveProperty("gpu_memory_utilization");
    expect(deployParams(FRACTION_RECIPE, { gpu_memory_utilization: 0.3 })).toMatchObject({
      gpu_memory_utilization: 0.3,
    });
  });
});

describe("describeBudget", () => {
  it("names the node, who holds it and how much still fits", () => {
    expect(describeBudget(SHARED, EN)).toBe("Shares spark-01 with qwen (0.80). Up to 0.16 fits.");
  });

  it("gives a measured run its bytes and an unsized one its ignorance", () => {
    const entry: MemoryBudget = {
      ...SHARED,
      holders: [
        { ...SHARED.holders[0], name: "bonsai", fraction: null, bytes: 8 * GIB, source: "measured" },
        { ...SHARED.holders[0], name: "x", fraction: null, bytes: null, source: "unknown" },
      ],
    };
    expect(describeBudget(entry, EN)).toBe(
      "Shares spark-01 with bonsai (8.0 GB), x (unknown). Up to 0.16 fits.",
    );
  });

  it("says nothing more fits, and when the node's memory was not read", () => {
    expect(describeBudget({ ...SHARED, max_fraction: 0 }, EN)).toBe(
      "Shares spark-01 with qwen (0.80). Nothing more fits.",
    );
    expect(describeBudget({ ...SHARED, total_bytes: null, max_fraction: null }, EN)).toBe(
      "Shares spark-01 with qwen (0.80). Its memory could not be read.",
    );
  });
});

describe("DeployOptions GPU memory", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      warnings: [],
      gpu_memory_utilization: 0.5,
      memory_budget: [SHARED],
    } as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const open = async (recipe: RecipeDetail = FRACTION_RECIPE) => {
    render(<ControlledDeployOptions recipe={recipe} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    return user;
  };

  it("is empty with the recipe's fraction as its placeholder", async () => {
    await open();

    const field = screen.getByTestId("deploy-gpu-memory");
    expect(field).toHaveValue("");
    expect(field).toHaveAttribute("placeholder", "0.2");
    expect(screen.getByLabelText("GPU memory")).toBe(field);
  });

  it("says the engine decides when the recipe names none", async () => {
    await open(V1_RECIPE);

    expect(screen.getByTestId("deploy-gpu-memory")).toHaveAttribute(
      "placeholder",
      "engine default",
    );
  });

  it("sends a typed fraction to the plan and the pre-flight", async () => {
    const user = await open();

    await user.type(screen.getByTestId("deploy-gpu-memory"), "0.5");
    await planShown();

    await waitFor(() => expect(runPreflight).toHaveBeenCalled(), SETTLE);
    expect(lastPlan().params).toMatchObject({
      gpu_memory_utilization: 0.5,
    });
    expect(lastPreflight().params).toMatchObject({
      gpu_memory_utilization: 0.5,
    });
  });

  it("refuses what is not a fraction, and sends nothing for it", async () => {
    const user = await open();

    const field = screen.getByTestId("deploy-gpu-memory");
    await user.type(field, "1.5");

    expect(screen.getByText("A fraction above 0, up to 1.")).toBeInTheDocument();
    expect(field).toHaveAttribute("aria-invalid", "true");
    await planShown();
    await planAsked();
    expect(lastPlan().params).not.toHaveProperty(
      "gpu_memory_utilization",
    );
  });

  it("shows who shares the node and applies the fraction that fits", async () => {
    const user = await open();

    await planShown();

    const line = await screen.findByTestId("deploy-memory-budget");
    expect(line).toHaveTextContent("Shares spark-01 with qwen (0.80). Up to 0.16 fits.");
    await user.click(screen.getByTestId("deploy-memory-apply"));
    expect(screen.getByTestId("deploy-gpu-memory")).toHaveValue("0.16");

    await planShown();
    await waitFor(() => expect(planDeployment).toHaveBeenCalledTimes(2));
    expect(vi.mocked(planDeployment).mock.calls[1][0].params).toMatchObject({
      gpu_memory_utilization: 0.16,
    });
  });

  it("offers nothing to apply when the run already fits", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      warnings: [],
      gpu_memory_utilization: 0.1,
      memory_budget: [{ ...SHARED, claim_fraction: 0.1, fits: true }],
    } as never);
    await open();

    await planShown();

    await screen.findByTestId("deploy-memory-budget");
    expect(screen.queryByTestId("deploy-memory-apply")).toBeNull();
  });

  it("says nothing when the node is the run's alone", async () => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      warnings: [],
      memory_budget: [{ ...SHARED, holders: [] }],
    } as never);
    await open();

    await planShown();

    await screen.findByTestId("deploy-plan");
    expect(screen.queryByTestId("deploy-memory-budget")).toBeNull();
  });
});

describe("DeployOptions memory bar and fit values", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const preview = async (budget: MemoryBudget[], report: unknown = REPORT) => {
    vi.mocked(planDeployment).mockResolvedValue({
      ...PLAN,
      warnings: [],
      gpu_memory_utilization: 0.5,
      memory_budget: budget,
    } as never);
    vi.mocked(runPreflight).mockResolvedValue(report as never);
    render(<ControlledDeployOptions recipe={FRACTION_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await planShown();
    await screen.findByTestId("deploy-plan");
    return user;
  };

  it("draws a bar with the run's claim, the holder and the free rest", async () => {
    await preview([{ ...SHARED, fits: true, claim_bytes: 10 * GIB, claim_fraction: 0.08 }]);
    const bar = await screen.findByRole("img", { name: /Memory on spark-01/ });
    expect(bar.getAttribute("aria-label")).toContain("qwen 96.8 GB");
    expect(screen.getByTestId("memory-seg-claim")).toHaveTextContent("This run 10.0 GB");
    expect(screen.getByTestId("memory-seg-free")).toBeInTheDocument();
    expect(screen.queryByTestId("memory-seg-over")).toBeNull();
    expect(screen.queryByTestId("memory-seg-outside")).toBeNull();
  });

  it("shows the overflow when the claim does not fit", async () => {
    await preview([SHARED]);
    // 96.8 + 4 + 60.5 = 161.3 GiB on 121 GiB.
    expect(await screen.findByTestId("memory-seg-over")).toHaveTextContent("Over by 40.3 GB");
    expect(screen.getByTestId("memory-seg-free")).toHaveTextContent("Free 0 B");
  });

  it("shows memory held outside any run only from 2 GiB", async () => {
    await preview([{ ...SHARED, fits: true, claim_bytes: 5 * GIB, unattributed_bytes: 1 * GIB }]);
    await screen.findByTestId("deploy-memory-bar");
    expect(screen.queryByTestId("memory-seg-outside")).toBeNull();
  });

  it("includes memory held outside any run when it is large", async () => {
    await preview([{ ...SHARED, fits: true, claim_bytes: 5 * GIB, unattributed_bytes: 6 * GIB }]);
    expect(await screen.findByTestId("memory-seg-outside")).toHaveTextContent("Outside any run 6.0 GB");
  });

  it("draws the bar for a node the run is alone on, with no sharing line", async () => {
    await preview([{ ...SHARED, holders: [], fits: true, claim_bytes: 60 * GIB }]);
    expect(await screen.findByTestId("deploy-memory-bar")).toBeInTheDocument();
    expect(screen.queryByTestId("deploy-memory-budget")).toBeNull();
  });

  it("draws nothing when the node's memory was not read", async () => {
    await preview([{ ...SHARED, holders: [], total_bytes: null }]);
    expect(screen.queryByTestId("deploy-memory-bar")).toBeNull();
  });

  it("offers the pre-flight's smallest fraction, and puts it in the field", async () => {
    const report = {
      ...REPORT,
      checks: [
        {
          id: "vram",
          title: "GPU memory",
          node: "spark-01",
          node_id: "c",
          status: "pass",
          observed: "ok",
          remedy: "",
          delay_bytes: 0,
          costs_time: false,
          detail: { fraction: 0.5, min_fraction: 0.3333, max_fraction: 0.7, max_model_len_fit: 131072 },
        },
      ],
    };
    const user = await preview([], report);
    expect(await screen.findByTestId("preflight-vram-fit")).toHaveTextContent(
      "GPU memory fits from 0.34 to 0.70.",
    );
    expect(screen.getByTestId("preflight-vram-fit")).toHaveTextContent("Longest context that fits: 131,072 tokens.");
    await user.click(screen.getByTestId("preflight-use-min"));
    expect(screen.getByLabelText(/GPU memory/i)).toHaveValue("0.34");
  });
});

describe("a recipe that serves pictures or video", () => {
  const IMAGE_RECIPE = { ...V1_RECIPE, id: "flux", serves: "image" } as RecipeDetail;
  const VIDEO_RECIPE = { ...V1_RECIPE, id: "wan", serves: "video" } as RecipeDetail;

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE]);
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  it("reads the language-model knobs only for chat and embedding", () => {
    expect(takesLlmParams({})).toBe(true);
    expect(takesLlmParams({ serves: "chat" })).toBe(true);
    expect(takesLlmParams({ serves: "embedding" })).toBe(true);
    expect(takesLlmParams({ serves: "image" })).toBe(false);
    expect(takesLlmParams({ serves: "video" })).toBe(false);
    expect(takesLlmParams({ serves: "speech" })).toBe(false);
    expect(takesLlmParams({ serves: "music" })).toBe(false);
    // A recogniser runs on vLLM, which takes a fraction and a context length.
    expect(takesLlmParams({ serves: "transcription" })).toBe(true);
    // A decision model runs on SGLang (Clef), which takes them too.
    expect(takesLlmParams({ serves: "decision" })).toBe(true);
  });

  it("sends no parallelism and no fraction, only a typed port", () => {
    expect(deployParams(IMAGE_RECIPE, {})).toEqual({});
    expect(
      deployParams(VIDEO_RECIPE, { tensor_parallel: 2, pipeline_parallel: 1, gpu_memory_utilization: 0.5, port: 8123 }),
    ).toEqual({ port: 8123 });
  });

  it("shows the port and the extra arguments, and neither parallelism nor a memory fraction", async () => {
    render(<ControlledDeployOptions recipe={IMAGE_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-port")).toBeInTheDocument());

    expect(screen.getByTestId("deploy-extra-args")).toBeInTheDocument();
    expect(screen.queryByTestId("deploy-parallelism")).toBeNull();
    expect(screen.queryByTestId("deploy-gpu-memory")).toBeNull();
  });

  it("previews with the params it shows", async () => {
    render(<ControlledDeployOptions recipe={VIDEO_RECIPE} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await planShown();

    await planAsked();
    expect(lastPlan()).toMatchObject({ recipe_id: "wan", params: {} });
  });
});

const PLACED: Placement = {
  automatic: true,
  nodes: [PEER_NODE.address],
  labels: ["spark-02"],
  reason: "spark-02: 61 GiB left after the run",
  warnings: [],
  candidates: [
    {
      id: "control-1",
      label: "spark-01",
      address: CONTROL_NODE.address,
      is_control: true,
      readable: true,
      fits: true,
      ready: true,
      broken_memory: false,
      free_bytes: 20 * GIB,
      left_bytes: 12 * GIB,
      why_not: "",
      memory_ok: true,
      claim_bytes: null,
      claim_source: "",
      total_bytes: null,
      room_bytes: null,
      holders: ["qwen3-8b"],
    },
    {
      id: "peer-1",
      label: "spark-02",
      address: PEER_NODE.address,
      is_control: false,
      readable: true,
      fits: true,
      ready: true,
      broken_memory: false,
      free_bytes: 100 * GIB,
      left_bytes: 61 * GIB,
      why_not: "",
      memory_ok: true,
      claim_bytes: null,
      claim_source: "",
      total_bytes: null,
      room_bytes: null,
      holders: [],
    },
  ],
};

describe("requestNodes", () => {
  it("names the operator's pick in manual, where automatic resolved to otherwise", () => {
    expect(requestNodes({ nodeMode: "manual", nodes: ["a"], placed: ["b"] })).toEqual(["a"]);
    expect(requestNodes({ nodes: ["a"], placed: ["b"] })).toEqual(["b"]);
    expect(requestNodes({ nodeMode: "auto", nodes: ["a"] })).toBeUndefined();
    expect(requestNodes({ nodeMode: "manual", nodes: [] })).toBeUndefined();
  });
});

describe("requestAutomatic", () => {
  it("marks only what Automatic showed, never an operator's pick", () => {
    expect(requestAutomatic({ placed: ["b"] })).toBe(true);
    expect(requestAutomatic({ nodeMode: "auto", placed: ["b"] })).toBe(true);
    expect(requestAutomatic({ nodeMode: "manual", nodes: ["a"], placed: ["b"] })).toBeUndefined();
    expect(requestAutomatic({})).toBeUndefined();
  });
});

describe("describePlacement", () => {
  it("says where, how much is left, and that the model is there", () => {
    expect(describePlacement(PLACED, EN)).toBe("spark-02: 61.0 GB left after the run, has the model and the image");
  });

  it("says the memory was not read rather than drawing it as zero", () => {
    const unread = { ...PLACED, candidates: [{ ...PLACED.candidates[1], left_bytes: null, free_bytes: null, ready: false }] };
    expect(describePlacement(unread, EN)).toBe("spark-02: memory not read");
  });

  it("names every node of a run that spans several", () => {
    const spans = { ...PLACED, nodes: ["a", "b"], labels: ["spark-01", "spark-02"] };
    expect(describePlacement(spans, EN)).toBe("spark-01, spark-02: the run spans 2 nodes");
  });
});

describe("describePlacement and a memory the driver cannot use", () => {
  it("says which node was skipped and why", () => {
    const skipped = {
      ...PLACED,
      candidates: [{ ...PLACED.candidates[0], broken_memory: true }, PLACED.candidates[1]],
    };
    expect(describePlacement(skipped, EN)).toContain(
      "spark-01 skipped: its free memory is in pieces too small for the GPU driver",
    );
  });

  it("says so when the node chosen has it, because nothing else had room", () => {
    const only = { ...PLACED, candidates: [PLACED.candidates[0], { ...PLACED.candidates[1], broken_memory: true }] };
    expect(describePlacement(only, EN)).toContain("its free memory is in pieces too small for the GPU driver");
  });
});

describe("DeployOptions automatic placement", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE]);
    vi.mocked(fetchPlacement).mockResolvedValue(PLACED);
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const openIt = async () => {
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /more options/i }));
    await waitFor(() => expect(screen.getByTestId("deploy-nodes")).toBeInTheDocument());
    return user;
  };

  it("shows where it would go and why, first in the list", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    const line = await screen.findByTestId("deploy-node-auto-line");
    await waitFor(() => expect(line).toHaveTextContent("spark-02: 61.0 GB left after the run, has the model and the image"));
    const rows = screen.getAllByRole("radio");
    expect(rows[0]).toBe(screen.getByLabelText(/automatic/i));
  });

  it("sends the node it resolved, to the preview and the pre-flight alike", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    await waitFor(() => expect(screen.getByTestId("deploy-node-auto-line")).toHaveTextContent("spark-02"));
    await planShown();

    await planAsked();
    expect(lastPlan()).toMatchObject({ nodes: [PEER_NODE.address] });
    await waitFor(() => expect(runPreflight).toHaveBeenCalled(), SETTLE);
    expect(lastPreflight()).toMatchObject({ nodes: [PEER_NODE.address] });
  });

  it("shows each node's free memory and what runs there", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    await waitFor(() => expect(screen.getAllByTestId("deploy-node-figures")).toHaveLength(2));
    const [control, peer] = screen.getAllByTestId("deploy-node-figures");
    expect(control).toHaveTextContent("20.0 GB free · running qwen3-8b");
    expect(peer).toHaveTextContent("100.0 GB free · nothing running");
  });

  it("says when a node's memory was not read, and never draws it as zero", async () => {
    vi.mocked(fetchPlacement).mockResolvedValue({
      ...PLACED,
      candidates: [{ ...PLACED.candidates[0], free_bytes: null, left_bytes: null }, PLACED.candidates[1]],
    });
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    await waitFor(() => expect(screen.getAllByTestId("deploy-node-figures")).toHaveLength(2));
    expect(screen.getAllByTestId("deploy-node-figures")[0]).toHaveTextContent("memory not read");
    expect(screen.getAllByTestId("deploy-node-figures")[0]).not.toHaveTextContent("0 B");
  });

  it("says why nothing was chosen when it fits nowhere", async () => {
    vi.mocked(fetchPlacement).mockRejectedValue(new Error("no node has room: spark-01 (8 GiB left); spark-02 (3 GiB left)"));
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    expect(await screen.findByTestId("deploy-node-auto-line")).toHaveTextContent("No node was chosen: no node has room");
  });

  it("repeats a warning about a node that could not be read", async () => {
    vi.mocked(fetchPlacement).mockResolvedValue({ ...PLACED, warnings: ["spark-02 could not be read (no answer)"] });
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    expect(await screen.findByText("spark-02 could not be read (no answer)")).toBeInTheDocument();
  });

  it("sends nothing and says nothing when only one node could take the run", async () => {
    vi.mocked(fetchPlacement).mockResolvedValue({ automatic: false });
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await openIt();
    await planShown();
    await planAsked();
    expect(lastPlan().nodes).toBeUndefined();
    expect(screen.queryAllByTestId("deploy-node-figures")).toHaveLength(0);
  });

  it("names what the operator picked, whatever automatic resolved to", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = await openIt();
    await waitFor(() => expect(screen.getByTestId("deploy-node-auto-line")).toHaveTextContent("spark-02"));
    await user.click(screen.getByLabelText(new RegExp(CONTROL_NODE.name)));
    await planShown();
    await planAsked();
    expect(lastPlan()).toMatchObject({ nodes: [CONTROL_NODE.address] });
  });

  it("takes exactly one node for a recipe that cannot span, and as many as the shape needs otherwise", async () => {
    render(<ControlledDeployOptions recipe={{ ...V1_RECIPE, solo_only: true }} />);
    const user = await openIt();
    expect(screen.getAllByRole("radio")).toHaveLength(3);
    await user.click(screen.getByLabelText(new RegExp(escapeRegExp(CONTROL_NODE.address))));
    await user.click(screen.getByLabelText(new RegExp(escapeRegExp(PEER_NODE.address))));
    expect(screen.getByLabelText(new RegExp(escapeRegExp(PEER_NODE.address)))).toBeChecked();
    expect(screen.getByLabelText(new RegExp(escapeRegExp(CONTROL_NODE.address)))).not.toBeChecked();
    // One node needs no line about ranks.
    expect(screen.queryByTestId("deploy-world-size")).not.toBeInTheDocument();
  });

  it("offers the nodes and asks for the automatic one before anything is opened", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    expect(await screen.findByTestId("deploy-node-selector")).toBeInTheDocument();
    expect(screen.queryByLabelText("Model override")).not.toBeInTheDocument();
    await waitFor(() => expect(fetchPlacement).toHaveBeenCalledTimes(1));
  });

  it("names the only node and asks nothing when there is one", async () => {
    vi.clearAllMocks();
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    render(<ControlledDeployOptions recipe={V2_RECIPE} />);
    await userEvent.setup().click(screen.getAllByRole("button", { name: /more options/i }).at(-1)!);
    await waitFor(() => expect(screen.getAllByLabelText("Model override").length).toBeGreaterThan(0));
    expect(screen.getByTestId("deploy-only-node")).toHaveTextContent(CONTROL_NODE.name);
    expect(fetchPlacement).not.toHaveBeenCalled();
  });

  it("asks once for a field typed key by key, and the first time at once", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = await openIt();
    await waitFor(() => expect(fetchPlacement).toHaveBeenCalledTimes(1));
    await user.type(screen.getByTestId("deploy-port"), "8001");
    expect(fetchPlacement).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(fetchPlacement).toHaveBeenCalledTimes(2), { timeout: 2000 });
    await new Promise((resolve) => setTimeout(resolve, 700));
    expect(fetchPlacement).toHaveBeenCalledTimes(2);
  });

  it("names its choices as one group, announces the answer, and is a radio beside the nodes", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = await openIt();
    const group = screen.getByRole("group", { name: "Where it runs" });
    const auto = within(group).getByRole("radio", { name: /automatic/i });
    expect(auto).toBeChecked();
    expect(auto).toHaveAccessibleDescription(/spark-02|choosing|left after/i);
    const line = screen.getByTestId("deploy-node-auto-line");
    expect(line).toHaveAttribute("aria-live", "polite");
    // The state is what a screen reader hears: ticking a node unchecks Automatic.
    await user.click(within(group).getByRole("checkbox", { name: /spark-01/i }));
    expect(auto).not.toBeChecked();
    expect(within(group).getByRole("checkbox", { name: /spark-01/i })).toBeChecked();
  });

  it("is reachable and operable from the keyboard, Automatic first", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = await openIt();
    const group = screen.getByRole("group", { name: "Where it runs" });
    const auto = within(group).getByRole("radio", { name: /automatic/i });
    const boxes = within(group).getAllByRole("checkbox");
    auto.focus();
    await user.keyboard(" ");
    expect(auto).toBeChecked();
    await user.tab();
    expect(boxes[0]).toHaveFocus();
    await user.keyboard(" ");
    expect(boxes[0]).toBeChecked();
    expect(auto).not.toBeChecked();
    await user.tab({ shift: true });
    expect(auto).toHaveFocus();
    await user.keyboard(" ");
    expect(auto).toBeChecked();
    expect(boxes[0]).not.toBeChecked();
  });

  it("asks for several nodes explicitly when the shape needs them, and only under Automatic", async () => {
    render(<ControlledDeployOptions recipe={{ ...V1_RECIPE, params: { tensor_parallel: 2 } }} />);
    await openIt();
    await waitFor(() => expect(fetchPlacement).toHaveBeenCalled());
    expect(vi.mocked(fetchPlacement).mock.calls[0][0]).toMatchObject({ spread: 2 });
  });
});

describe("DeployOptions Deploy button", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE]);
    vi.mocked(fetchPlacement).mockResolvedValue({ automatic: false });
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  it("is in the preview, before any fold is opened, and names the node the run goes to", async () => {
    const onDeploy = vi.fn();
    render(<ControlledDeployOptions recipe={V1_RECIPE} onDeploy={onDeploy} />);

    const button = await screen.findByTestId("deploy-start");
    expect(within(screen.getByTestId("deploy-preview")).getByTestId("deploy-start")).toBe(button);
    await waitFor(() => expect(button).toHaveTextContent("Deploy on spark-01"));
    expect(screen.queryByLabelText("Model override")).not.toBeInTheDocument();

    await userEvent.setup().click(button);
    expect(onDeploy).toHaveBeenCalledTimes(1);
  });

  it("names the nodes the operator ticked", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = userEvent.setup();
    await user.click(await screen.findByLabelText(new RegExp(PEER_NODE_2.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));

    // Said in the order the run takes them, not the order they were ticked.
    expect(screen.getByTestId("deploy-start")).toHaveTextContent("Deploy on spark-03, spark-02");
  });

  it("says plain Deploy while nothing says where the run goes", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE]);
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await screen.findByTestId("deploy-node-selector");
    expect(screen.getByTestId("deploy-start")).toHaveTextContent(/^Deploy$/);
  });

  it("is held, with the reason under it, when the page says so", async () => {
    const onDeploy = vi.fn();
    render(<ControlledDeployOptions recipe={V1_RECIPE} onDeploy={onDeploy} held="Won't run here: no image" />);

    expect(screen.getByTestId("deploy-start")).toBeDisabled();
    expect(screen.getByText("Won't run here: no image")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByTestId("deploy-start"));
    expect(onDeploy).not.toHaveBeenCalled();
  });

  it("is not held for a run that is only slow, or for a plan that failed for another reason", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    await planShown();
    expect(screen.getByTestId("deploy-start")).toBeEnabled();
  });

  it("cannot be pressed again while the deploy is being made", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} deploying />);
    expect(screen.getByTestId("deploy-start")).toBeDisabled();
  });
});

describe("DeployOptions Automatic and the shape", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchEngines).mockResolvedValue({ engines: [engine("vllm")] } as never);
    vi.mocked(fetchModels).mockResolvedValue([] as never);
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL_NODE, PEER_NODE, PEER_NODE_2]);
    vi.mocked(fetchPlacement).mockResolvedValue({ automatic: false });
    vi.mocked(planDeployment).mockResolvedValue(PLAN as never);
    vi.mocked(runPreflight).mockResolvedValue(REPORT as never);
  });

  const asked = () => vi.mocked(fetchPlacement).mock.calls.map(([body]) => body);

  /** Automatic's line is about Automatic: what ticking nodes did to the shape
   *  is no reason for it to ask for a different run. */
  it("asks for the recipe's own shape, whatever ticking nodes did to the form", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = userEvent.setup();
    await waitFor(() => expect(fetchPlacement).toHaveBeenCalled());
    expect(asked()[0]).toMatchObject({ spread: 2, params: { tensor_parallel: 2, pipeline_parallel: 1 } });
    await user.click(screen.getByRole("button", { name: /more options/i }));

    for (const peer of [CONTROL_NODE, PEER_NODE, PEER_NODE_2]) {
      await user.click(screen.getByLabelText(new RegExp(peer.name)));
    }
    await waitFor(() => expect(screen.getByLabelText("Tensor parallel")).toHaveValue(3));

    await new Promise((resolve) => setTimeout(resolve, 800));
    for (const body of asked()) {
      expect(body).toMatchObject({ spread: 2, params: { tensor_parallel: 2, pipeline_parallel: 1 } });
    }
  });

  it("asks for the shape the operator typed, once they typed one", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await waitFor(() => expect(fetchPlacement).toHaveBeenCalled());
    expect(asked()[0].spread).toBeUndefined();

    await user.click(screen.getByRole("button", { name: /more options/i }));
    const tp = await screen.findByLabelText("Tensor parallel");
    await user.clear(tp);
    await user.type(tp, "3");

    await waitFor(() => expect(asked().at(-1)).toMatchObject({ spread: 3, params: { tensor_parallel: 3 } }), SETTLE);
  });

  it("goes back to the shape Automatic uses when Automatic is picked again", async () => {
    render(<ControlledDeployOptions recipe={TP2_RECIPE} />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /more options/i }));
    await user.click(await screen.findByLabelText(new RegExp(CONTROL_NODE.name)));
    await waitFor(() => expect(screen.getByTestId("deploy-occupancy")).toHaveTextContent("tp=1 pp=1"));
    await user.click(screen.getByLabelText(/automatic/i));

    expect(await screen.findByLabelText("Tensor parallel")).toHaveValue(2);
  });

  /** A shape the nodes cannot take is said where the operator is looking, not
   *  only in the folded options, once the plan has been refused for it. */
  it("says the shape does not fit the nodes beside the refusal, outside the fold", async () => {
    vi.mocked(planDeployment).mockRejectedValue(
      new ApiError(400, "400", { detail: "tp*pp is 1, and 2 nodes are selected" }),
    );
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await user.click(await screen.findByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await user.click(screen.getByRole("button", { name: /more options/i }));
    const tp = await screen.findByLabelText("Tensor parallel");
    await user.clear(tp);
    await user.type(tp, "1");
    await user.click(screen.getByRole("button", { name: /more options/i }));

    expect(await screen.findByTestId("deploy-shape-mismatch", undefined, SETTLE)).toHaveTextContent(
      "tp=1 pp=1 uses 1 node, and 2 nodes are chosen. Choose fewer nodes or raise the parallelism.",
    );
    expect(screen.queryByLabelText("Tensor parallel")).not.toBeInTheDocument();
  });

  it("says nothing about the shape while the plan is not refused, or when the shape fits", async () => {
    render(<ControlledDeployOptions recipe={V1_RECIPE} />);
    const user = userEvent.setup();
    await user.click(await screen.findByLabelText(new RegExp(CONTROL_NODE.name)));
    await user.click(screen.getByLabelText(new RegExp(PEER_NODE.name)));
    await planShown();
    expect(screen.queryByTestId("deploy-shape-mismatch")).not.toBeInTheDocument();

    vi.mocked(planDeployment).mockRejectedValue(new ApiError(400, "400", { detail: "engine cannot run this" }));
    await user.click(screen.getByRole("button", { name: "Check again" }));
    await screen.findByTestId("deploy-plan-error");
    // The shape is two nodes wide and two are chosen: the refusal is about something else.
    expect(screen.queryByTestId("deploy-shape-mismatch")).not.toBeInTheDocument();
  });

  describe("when a run over several nodes is wanted and none could be chosen", () => {
    it("tells the placement's shortage, not the plan of one node nobody asked for", async () => {
      vi.mocked(fetchPlacement).mockRejectedValue(
        new ApiError(400, "400", { detail: { memory_fit: { reason: "spark-02 has 3 GiB left; spark-03 has 5 GiB left" } } }),
      );
      vi.mocked(planDeployment).mockRejectedValue(new Error("the plan of one node failed"));
      render(<ControlledDeployOptions recipe={TP2_RECIPE} />);

      const error = await screen.findByTestId("deploy-plan-error", undefined, SETTLE);
      expect(error).toHaveTextContent("spark-02 has 3 GiB left; spark-03 has 5 GiB left");
      expect(error).not.toHaveTextContent("the plan of one node failed");
      // The line under Automatic says it briefly.
      expect(screen.getByTestId("deploy-node-auto-line")).toHaveTextContent("No node has room for this run.");
    });

    it("tells why the choice failed when it was not about memory", async () => {
      vi.mocked(fetchPlacement).mockRejectedValue(new Error("no node answered"));
      vi.mocked(planDeployment).mockRejectedValue(new Error("the plan of one node failed"));
      render(<ControlledDeployOptions recipe={TP2_RECIPE} />);

      const error = await screen.findByTestId("deploy-plan-error", undefined, SETTLE);
      expect(error).toHaveTextContent("No node was chosen: no node answered");
    });

    it("shows the plan's own error when one node is all that was asked for", async () => {
      vi.mocked(fetchPlacement).mockRejectedValue(new Error("no node answered"));
      vi.mocked(planDeployment).mockRejectedValue(new Error("the plan of one node failed"));
      render(<ControlledDeployOptions recipe={V1_RECIPE} />);

      expect(await screen.findByTestId("deploy-plan-error", undefined, SETTLE)).toHaveTextContent(
        "the plan of one node failed",
      );
    });
  });
});
