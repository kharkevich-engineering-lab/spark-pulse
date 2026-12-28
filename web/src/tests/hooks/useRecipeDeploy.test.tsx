/** Deploying a recipe, and the three ways it can stop on a question.
 *
 * A create can be refused for a reason the operator can answer. Each answer
 * re-issues the exact request that was refused with one thing added, so the
 * properties held here are about the request: it is kept whole, the skip is
 * the only difference, and a question already gone past is not asked again.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useRecipeDeploy, type DeployRequest } from "@/hooks/useRecipeDeploy";
import type { Deployment, Placement, PreflightReport, RecipeDetail } from "@/lib/types";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  createDeployment: vi.fn(),
  scheduleDeploy: vi.fn(),
  fetchRecipe: vi.fn(),
  fetchPlacement: vi.fn(),
}));

import { ApiError, createDeployment, fetchPlacement, fetchRecipe, scheduleDeploy } from "@/lib/api";

const REQUEST: DeployRequest = {
  recipe_id: "bundled/qwen3-8b",
  name: "Qwen3 8B",
  params: { tensor_parallel: 1, pipeline_parallel: 1 },
  nodes: ["10.0.0.11"],
  automatic: true,
  engine: "vllm/default",
};

const report = (): PreflightReport =>
  ({
    verdict: "blocked",
    summary: "blocked: 1 check failed on spark-02",
    can_proceed: false,
    delays: false,
    estimated_transfer_bytes: 0,
    counts: { pass: 8, warn: 0, fail: 1 },
    nodes: [{ id: "p", label: "spark-02", address: "10.0.0.11", is_control_plane: false, ranks: [0] }],
    checks: [],
    blocking: [
      {
        id: "docker",
        title: "Docker",
        node: "spark-02",
        node_id: "p",
        status: "fail",
        observed: "docker is not installed on spark-02",
        remedy: "Install Docker on spark-02.",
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
      image_ref: "x",
      model: "m",
      port: 9000,
      rendezvous_port: null,
      node_count: 1,
    },
    checked_at: "2026-01-01T00:00:00Z",
  }) as PreflightReport;

const gate = () => new ApiError(409, "API 409", { detail: { preflight: report() } });
const memory = () =>
  new ApiError(400, "API 400", { detail: { message: "will not fit", memory_fit: { reason: "needs 62 GB, 18 GB left" } } });
const missing = (model = "acme/big-70b") =>
  new ApiError(400, "API 400", { detail: { message: "download it", missing_model: { model } } });

interface Handlers {
  onStarted: (run: Deployment) => void;
  onScheduled: (model: string, name: string) => void;
  onError: (message: string) => void;
}

let handlers: Handlers;

function Harness({ request = REQUEST }: { request?: DeployRequest }) {
  const { deploy, deployDefaults, busy, dialog } = useRecipeDeploy(handlers);
  return (
    <div>
      <button onClick={() => void deploy(request)}>go</button>
      <button onClick={() => void deployDefaults("bundled/big")}>quick</button>
      <output data-testid="busy">{String(busy)}</output>
      {dialog}
    </div>
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  handlers = { onStarted: vi.fn(), onScheduled: vi.fn(), onError: vi.fn() };
});

const go = () => userEvent.click(screen.getByRole("button", { name: "go" }));

describe("useRecipeDeploy", () => {
  it("hands the run that started to the page, and shows no dialog", async () => {
    vi.mocked(createDeployment).mockResolvedValue({ id: "d-1" } as Deployment);
    render(<Harness />);

    await go();

    await waitFor(() => expect(handlers.onStarted).toHaveBeenCalledWith({ id: "d-1" }));
    expect(createDeployment).toHaveBeenCalledWith(REQUEST);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(handlers.onError).not.toHaveBeenCalled();
  });

  it("is busy while the create is out, and not after", async () => {
    let finish!: (run: Deployment) => void;
    vi.mocked(createDeployment).mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<Harness />);

    await go();
    expect(screen.getByTestId("busy")).toHaveTextContent("true");
    finish({ id: "d-1" } as Deployment);

    await waitFor(() => expect(screen.getByTestId("busy")).toHaveTextContent("false"));
  });

  it("gives an ordinary failure to the page in the server's words", async () => {
    vi.mocked(createDeployment).mockRejectedValue(new ApiError(500, "API 500: boom", { detail: "docker is gone" }));
    render(<Harness />);

    await go();

    await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("docker is gone"));
    expect(handlers.onStarted).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByTestId("busy")).toHaveTextContent("false");
  });

  it("says it failed when nothing readable came back", async () => {
    vi.mocked(createDeployment).mockRejectedValue(undefined);
    render(<Harness />);

    await go();

    await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("Failed to deploy"));
  });

  describe("when the pre-flight refuses", () => {
    it("shows the report, with the gate named for tests to find", async () => {
      vi.mocked(createDeployment).mockRejectedValue(gate());
      render(<Harness />);

      await go();

      const block = await screen.findByTestId("preflight-block-modal");
      expect(within(block).getByText(/Install Docker on spark-02/)).toBeInTheDocument();
      expect(handlers.onError).not.toHaveBeenCalled();
    });

    it("re-issues the request whole, with the gate skipped and nothing else", async () => {
      vi.mocked(createDeployment).mockRejectedValueOnce(gate()).mockResolvedValueOnce({ id: "d-2" } as Deployment);
      render(<Harness />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(handlers.onStarted).toHaveBeenCalledWith({ id: "d-2" }));
      expect(vi.mocked(createDeployment).mock.calls[1][0]).toEqual({ ...REQUEST, skip_preflight: true });
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    it("is not asked twice: a refusal after the gate was skipped is the error", async () => {
      vi.mocked(createDeployment).mockRejectedValue(gate());
      render(<Harness />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(handlers.onError).toHaveBeenCalled());
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(2);
    });

    it("is an ordinary failure when the 409 carries no report", async () => {
      vi.mocked(createDeployment).mockRejectedValue(new ApiError(409, "API 409", { detail: "busy" }));
      render(<Harness />);

      await go();

      await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("busy"));
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });

    it("is an ordinary failure when the report is not an object", async () => {
      vi.mocked(createDeployment).mockRejectedValue(new ApiError(409, "API 409", { detail: { preflight: "yes" } }));
      render(<Harness />);

      await go();

      await waitFor(() => expect(handlers.onError).toHaveBeenCalled());
      expect(screen.queryByTestId("preflight-block-modal")).not.toBeInTheDocument();
    });
  });

  describe("when the memory does not add up", () => {
    it("asks in words, with the figures and the risk, and never the API's field", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memory());
      render(<Harness />);

      await go();

      const modal = await screen.findByTestId("memory-fit-modal");
      expect(within(modal).getByText(/needs 62 GB, 18 GB left/)).toBeInTheDocument();
      expect(within(modal).getByText(/Qwen3 8B/)).toBeInTheDocument();
      expect(modal).not.toHaveTextContent(/skip_memory_fit/);
    });

    it("re-issues the request whole, with the memory check skipped and nothing else", async () => {
      vi.mocked(createDeployment).mockRejectedValueOnce(memory()).mockResolvedValueOnce({ id: "d-3" } as Deployment);
      render(<Harness />);
      await go();
      await userEvent.click(within(await screen.findByTestId("memory-fit-modal")).getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(handlers.onStarted).toHaveBeenCalled());
      expect(vi.mocked(createDeployment).mock.calls[1][0]).toEqual({ ...REQUEST, skip_memory_fit: true });
    });

    it("drops the question on Cancel and makes no deploy", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memory());
      render(<Harness />);
      await go();
      await userEvent.click(within(await screen.findByTestId("memory-fit-modal")).getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument();
      expect(createDeployment).toHaveBeenCalledTimes(1);
    });

    it("is not asked twice: the figures are then the error", async () => {
      vi.mocked(createDeployment).mockRejectedValue(memory());
      render(<Harness />);
      await go();
      await userEvent.click(within(await screen.findByTestId("memory-fit-modal")).getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("needs 62 GB, 18 GB left"));
      expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument();
    });

    it("carries the choice to the next question: both skips are kept, once each", async () => {
      vi.mocked(createDeployment)
        .mockRejectedValueOnce(memory())
        .mockRejectedValueOnce(gate())
        .mockResolvedValueOnce({ id: "d-4" } as Deployment);
      render(<Harness />);
      await go();
      await userEvent.click(within(await screen.findByTestId("memory-fit-modal")).getByRole("button", { name: "Deploy anyway" }));
      await userEvent.click(within(await screen.findByTestId("preflight-block-modal")).getByRole("button", { name: "Deploy anyway" }));

      await waitFor(() => expect(createDeployment).toHaveBeenCalledTimes(3));
      expect(vi.mocked(createDeployment).mock.calls[2][0]).toEqual({
        ...REQUEST,
        skip_memory_fit: true,
        skip_preflight: true,
      });
    });
  });

  describe("when the model is not here", () => {
    it("offers to download it, naming the model and the run", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missing());
      render(<Harness />);

      await go();

      const modal = await screen.findByTestId("missing-model-modal");
      expect(within(modal).getByText(/acme\/big-70b/)).toBeInTheDocument();
      expect(within(modal).getByText(/Qwen3 8B/)).toBeInTheDocument();
    });

    it("schedules the same request behind the download, and tells the page what is waiting", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missing());
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1" } as never);
      render(<Harness />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(handlers.onScheduled).toHaveBeenCalledWith("acme/big-70b", "Qwen3 8B"));
      // The model is filled in from the refusal when the request left it implicit.
      expect(scheduleDeploy).toHaveBeenCalledWith({ ...REQUEST, model: "acme/big-70b" });
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
      expect(screen.getByTestId("busy")).toHaveTextContent("false");
    });

    it("keeps a model the operator chose, rather than the one the refusal names", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missing("acme/other-8b"));
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1" } as never);
      render(<Harness request={{ ...REQUEST, model: "acme/mine-7b" }} />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(scheduleDeploy).toHaveBeenCalled());
      expect(vi.mocked(scheduleDeploy).mock.calls[0][0].model).toBe("acme/mine-7b");
    });

    it("does not carry the pre-flight skip into the scheduled run", async () => {
      vi.mocked(createDeployment).mockRejectedValueOnce(gate()).mockRejectedValueOnce(missing());
      vi.mocked(scheduleDeploy).mockResolvedValue({ id: "s-1" } as never);
      render(<Harness />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: "Deploy anyway" }));
      await userEvent.click(await screen.findByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(scheduleDeploy).toHaveBeenCalled());
      expect(vi.mocked(scheduleDeploy).mock.calls[0][0]).not.toHaveProperty("skip_preflight");
    });

    it("gives the page a download that could not be started, and closes the question", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missing());
      vi.mocked(scheduleDeploy).mockRejectedValue(new Error("hub unreachable"));
      render(<Harness />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("hub unreachable"));
      expect(handlers.onScheduled).not.toHaveBeenCalled();
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
    });

    it("says the download could not be started when the failure has no words", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missing());
      vi.mocked(scheduleDeploy).mockRejectedValue(undefined);
      render(<Harness />);
      await go();
      await userEvent.click(await screen.findByRole("button", { name: /Download and deploy/ }));

      await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("Could not start the download"));
    });

    it("is an ordinary failure when the 400 names no model", async () => {
      vi.mocked(createDeployment).mockRejectedValue(
        new ApiError(400, "API 400", { detail: { message: "port taken", missing_model: { model: "" } } }),
      );
      render(<Harness />);

      await go();

      await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("port taken"));
      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
    });

    it("lets the operator decline", async () => {
      vi.mocked(createDeployment).mockRejectedValue(missing());
      render(<Harness />);
      await go();
      await userEvent.click(within(await screen.findByTestId("missing-model-modal")).getByRole("button", { name: "Cancel" }));

      expect(screen.queryByTestId("missing-model-modal")).not.toBeInTheDocument();
      expect(scheduleDeploy).not.toHaveBeenCalled();
    });
  });

  it("closes a question that is open when a later deploy starts", async () => {
    vi.mocked(createDeployment).mockRejectedValueOnce(memory()).mockResolvedValueOnce({ id: "d-5" } as Deployment);
    render(<Harness />);
    await go();
    await screen.findByTestId("memory-fit-modal");

    await userEvent.click(within(screen.getByTestId("memory-fit-modal")).getByRole("button", { name: "Deploy anyway" }));

    await waitFor(() => expect(screen.queryByTestId("memory-fit-modal")).not.toBeInTheDocument());
    expect(handlers.onStarted).toHaveBeenCalledWith({ id: "d-5" });
  });
});

describe("deploying with the defaults", () => {
  const recipe = (tensor_parallel: number) =>
    ({ id: "bundled/big", name: "Big", params: { tensor_parallel, max_model_len: 4096, port: 8000 } }) as unknown as RecipeDetail;
  const quick = () => userEvent.click(screen.getByRole("button", { name: "quick" }));

  it("leaves the node to the server when one is enough, and pins nothing", async () => {
    vi.mocked(fetchRecipe).mockResolvedValue(recipe(1));
    vi.mocked(createDeployment).mockResolvedValue({ id: "d1" } as Deployment);
    render(<Harness />);
    await quick();

    await waitFor(() => expect(handlers.onStarted).toHaveBeenCalledWith({ id: "d1" }));
    expect(fetchPlacement).not.toHaveBeenCalled();
    expect(createDeployment).toHaveBeenCalledWith({
      recipe_id: "bundled/big",
      name: "Big",
      params: { tensor_parallel: 1, pipeline_parallel: 1 },
      nodes: undefined,
      automatic: undefined,
    });
  });

  it("asks for as many nodes as the recipe's shape needs", async () => {
    vi.mocked(fetchRecipe).mockResolvedValue(recipe(2));
    vi.mocked(fetchPlacement).mockResolvedValue({ automatic: true, nodes: ["10.0.0.11", "10.0.0.12"] } as Placement);
    vi.mocked(createDeployment).mockResolvedValue({ id: "d2" } as Deployment);
    render(<Harness />);
    await quick();

    await waitFor(() => expect(handlers.onStarted).toHaveBeenCalled());
    expect(fetchPlacement).toHaveBeenCalledWith(expect.objectContaining({ recipe_id: "bundled/big", spread: 2 }));
    expect(createDeployment).toHaveBeenCalledWith(
      expect.objectContaining({ nodes: ["10.0.0.11", "10.0.0.12"], automatic: true }),
    );
  });

  it("says why no nodes were found, and starts nothing", async () => {
    vi.mocked(fetchRecipe).mockResolvedValue(recipe(2));
    vi.mocked(fetchPlacement).mockRejectedValue(memory());
    render(<Harness />);
    await quick();

    await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith("needs 62 GB, 18 GB left"));
    expect(createDeployment).not.toHaveBeenCalled();
    expect(screen.getByTestId("busy")).toHaveTextContent("false");
  });

  it("asks the same questions as a deploy from the page", async () => {
    vi.mocked(fetchRecipe).mockResolvedValue(recipe(1));
    vi.mocked(createDeployment).mockRejectedValue(missing());
    render(<Harness />);
    await quick();

    expect(await screen.findByTestId("missing-model-modal")).toHaveTextContent("acme/big-70b");
  });
});
