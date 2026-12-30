/** Runs: one list, three pills.
 *
 * What a row says about itself (where its ranks are, how it is doing, how long
 * it has been up), which pill it lands under, and the three different things
 * the teardown button means — plus everything the expanded row carried before
 * the page was one page: the log stream, the per-rank read, the engine's own
 * metrics window and the deployment event stream.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import RunsPage from "@/pages/RunsPage";
import RunDetailPage from "@/pages/RunDetailPage";
import { FUN_FACT_TOPICS, curlExample, curlKind, shellQuote } from "@/components/RunRow";
import { translatorFor } from "@/tests/translator";
import { MEASURED_VIEW, benchmark, failed, measuring } from "@/tests/benchmarkFixtures";
import type { Deployment } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  // Inert by default: only the tests that care about rank state stub it.
  fetchDeployment: vi.fn(() => Promise.resolve(undefined)),
  fetchDeployments: vi.fn(),
  // Also inert by default: the metrics panel is exercised in its own file and
  // in the tests below that stub this deliberately.
  fetchEngineMetrics: vi.fn(() => Promise.resolve(undefined)),
  // An empty history by default — every run that has not had one stubbed has
  // nothing stored, which is what the old behaviour looked like.
  fetchDeploymentEvents: vi.fn(() =>
    Promise.resolve({ resource: "", events: [], total: 0, limit: 200 }),
  ),
  stopDeployment: vi.fn(),
  removeDeployment: vi.fn(),
  connectLogStream: vi.fn(() => () => {}),
  runBenchmark: vi.fn(),
  fetchBenchmarks: vi.fn(() => Promise.resolve([])),
  fetchLatestByRecipe: vi.fn(() => Promise.resolve({})),
  compareRuns: vi.fn(),
  deleteBenchmark: vi.fn(),
  // Nothing waiting on a download unless a test says so.
  fetchScheduledDeploys: vi.fn(() => Promise.resolve([])),
  fetchModelDownloads: vi.fn(() => Promise.resolve([])),
  cancelScheduledDeploy: vi.fn(() => Promise.resolve({})),
  // The registry names a run's machines; empty unless a test says so.
  fetchNodes: vi.fn(() => Promise.resolve([])),
}));

/** The feature flag, readable by the tests that turn it off. */
const appConfig = vi.hoisted(
  () =>
    ({ benchmarking_enabled: true, playground_enabled: false }) as {
      benchmarking_enabled: boolean;
      playground_enabled: boolean;
      benchmarking_tool?: { available: boolean; reason: string; install: string };
    },
);
vi.mock("@/lib/config", () => ({
  useConfig: () => ({ config: appConfig, configLoaded: true }),
}));

import {
  cancelScheduledDeploy,
  connectLogStream,
  fetchBenchmarks,
  fetchModelDownloads,
  fetchNodes,
  fetchScheduledDeploys,
  fetchDeployments,
  removeDeployment,
  runBenchmark,
  stopDeployment,
} from "@/lib/api";

function deployment(over: Partial<Deployment> = {}): Deployment {
  return {
    id: "solo",
    recipe_id: "qwen3-8b",
    name: "solo job",
    params: {},
    nodes: null,
    status: "running",
    pid: null,
    port: 9000,
    created_at: "2026-01-01T00:00:00+00:00",
    started_at: null,
    stopped_at: null,
    error_message: null,
    node_count: 1,
    ...over,
  };
}

const SOLO = deployment();
const GANG = deployment({
  id: "gang",
  name: "gang job",
  node_count: 2,
  nodes: ["10.0.0.10", "10.0.0.11"],
  params: { tensor_parallel: 2 },
});
/** A record written before the field existed. */
const LEGACY = deployment({ id: "legacy", name: "legacy job", node_count: undefined });

function show(path = "/jobs") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/jobs" element={<RunsPage />} />
        <Route path="/jobs/:id" element={<RunDetailPage />} />
        <Route path="/playground" element={<p>playground page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

/** Move to a pill by its label — the counts are part of the accessible name. */
async function openTab(label: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("tab", { name: new RegExp(`^${label}`) }));
}

beforeEach(() => {
  vi.mocked(fetchNodes).mockResolvedValue([]);
  appConfig.benchmarking_enabled = true;
  appConfig.playground_enabled = false;
  appConfig.benchmarking_tool = undefined;
});

/** "Download and deploy" from the lab: the deploy waits on a 5 GB download,
 *  and until it lands there is no run. Runs said nothing, so it looked like
 *  nothing had happened. */
describe("RunsPage — a deploy waiting on its model", () => {
  const ENTRY = {
    id: "s-1",
    model: "Qwen/Qwen2.5-0.5B-Instruct-GGUF",
    download_job_id: "job-1",
    status: "waiting",
    name: "qwen gguf",
    recipe_id: "custom-qwen",
    request: {},
    deployment_id: "",
    error: "",
    created_at: "",
    finished_at: "",
  };
  const JOB = {
    id: "job-1",
    model: ENTRY.model,
    source: "hf",
    revision: null,
    allow_patterns: null,
    status: "running",
    bytes_done: 2 * 1024 ** 3,
    bytes_total: 5 * 1024 ** 3,
    current_file: null,
    path: null,
    error: null,
    created_at: "",
    started_at: null,
    finished_at: null,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(fetchScheduledDeploys).mockResolvedValue([ENTRY] as never);
    vi.mocked(fetchModelDownloads).mockResolvedValue([JOB] as never);
  });

  // `clearAllMocks` keeps implementations, so put back "nothing waiting" for
  // every describe after this one.
  afterEach(() => {
    vi.mocked(fetchScheduledDeploys).mockResolvedValue([]);
    vi.mocked(fetchModelDownloads).mockResolvedValue([]);
  });

  it("is on Live at once, with the download's progress and where to watch it", async () => {
    show();

    const row = await screen.findByTestId("waiting-s-1");
    expect(row).toHaveTextContent("qwen gguf");
    expect(row).toHaveTextContent("Waiting for model");
    expect(screen.getByTestId("waiting-progress-s-1")).toHaveTextContent(/Downloading the model: 40%/);
    expect(within(row).getByRole("link", { name: "watch the download" })).toHaveAttribute("href", "/models");
    expect(within(row).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
    expect(screen.getByRole("tab", { name: /^Live \(1\)/ })).toHaveAttribute("aria-selected", "true");
    // Not "no runs yet": something is happening.
    expect(screen.queryByText(/Nothing is running/)).toBeNull();
  });

  it("can be called off from the row", async () => {
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Cancel the deploy of qwen gguf" }));

    const dialog = await screen.findByRole("dialog", { name: "Cancel this deploy" });
    expect(within(dialog).getByRole("checkbox", { name: /Also stop downloading/ })).toBeChecked();
    expect(cancelScheduledDeploy).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Cancel the deploy" }));

    expect(cancelScheduledDeploy).toHaveBeenCalledWith("s-1", false);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("can keep the download when the deploy is called off, and says when it could not be", async () => {
    vi.mocked(cancelScheduledDeploy).mockRejectedValueOnce(new Error("already being created"));
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Cancel the deploy of qwen gguf" }));
    await user.click(await screen.findByRole("checkbox", { name: /Also stop downloading/ }));
    await user.click(screen.getByRole("button", { name: "Cancel the deploy" }));

    expect(cancelScheduledDeploy).toHaveBeenCalledWith("s-1", true);
    expect(await screen.findByText("already being created")).toBeInTheDocument();
  });

  it("says the run is being created once the model has landed", async () => {
    vi.mocked(fetchScheduledDeploys).mockResolvedValue([{ ...ENTRY, status: "deploying" }] as never);
    show();

    expect(await screen.findByTestId("waiting-progress-s-1")).toHaveTextContent(
      "The model is here; the run is being created",
    );
    expect(screen.queryByRole("button", { name: /Cancel the deploy/ })).toBeNull();
  });
});

describe("RunsPage tabs", () => {
  const RUNNING = deployment({ id: "r1", name: "running job", status: "running" });
  const FINISHED = deployment({ id: "f1", name: "finished job", status: "stopped" });
  const ERRORED = deployment({ id: "e1", name: "errored job", status: "error" });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchDeployments).mockResolvedValue([RUNNING, FINISHED, ERRORED]);
  });

  it("counts what is live and what is finished, and opens on the live ones", async () => {
    show();

    expect(await screen.findByRole("tab", { name: /^Live \(1\)/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("tab", { name: /^Finished \(2\)/ })).toBeInTheDocument();
    expect(screen.getByTestId("deployment-r1")).toBeInTheDocument();
    expect(screen.queryByTestId("deployment-f1")).toBeNull();
  });

  it("puts a stopped run and a failed one under Finished", async () => {
    show();
    await openTab("Finished");

    expect(screen.getByTestId("deployment-f1")).toBeInTheDocument();
    expect(screen.getByTestId("deployment-e1")).toBeInTheDocument();
    expect(screen.queryByTestId("deployment-r1")).toBeNull();
  });

  /** `?run=<id>` is how an older link points at one run; the run has a page
   *  of its own now, and the link lands on it. */
  it("sends an old link to one run to that run's page", async () => {
    show("/jobs?run=f1");
    expect(await screen.findByTestId("run-detail-f1")).toBeInTheDocument();
    await waitFor(() => expect(connectLogStream).toHaveBeenCalledWith("f1", expect.any(Function)));
  });

  /** Landing on an empty Live tab with a history sitting behind Finished is a
   *  page that looks broken to somebody who has stopped everything. */
  it("opens on the history when nothing is live", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([FINISHED]);
    show();

    expect(await screen.findByTestId("deployment-f1")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Finished/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("offers no Try it while the playground is off", async () => {
    show();
    await screen.findByTestId("deployment-r1");
    expect(screen.queryByRole("button", { name: "Try it" })).toBeNull();
  });

  it("offers Try it on a live run once the playground is on, and opens it on that run", async () => {
    appConfig.playground_enabled = true;
    show();
    const row = await screen.findByTestId("deployment-r1");
    await userEvent.click(within(row).getByRole("button", { name: "Try it" }));
    expect(await screen.findByText("playground page")).toBeInTheDocument();
  });

  it("has no Benchmarks pill: what was measured is a page of its own", async () => {
    show();

    await screen.findByTestId("deployment-r1");
    expect(screen.queryByRole("tab", { name: /^Benchmarks/ })).toBeNull();
    expect(screen.getByRole("tab", { name: /^Live/ })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Finished/ })).toBeInTheDocument();
  });

  it("reads no benchmarks, and still offers the launcher, when the feature is off", async () => {
    appConfig.benchmarking_enabled = false;
    show();

    await screen.findByTestId("deployment-r1");
    expect(fetchBenchmarks).not.toHaveBeenCalled();
  });

  /** Off, the button stays and the dialog says why nothing can start, and
   *  where to turn it on — a button that vanished explained nothing. */
  it("keeps the button when the feature is off, and the dialog says where to turn it on", async () => {
    appConfig.benchmarking_enabled = false;
    show();

    const row = await screen.findByTestId("deployment-r1");
    await userEvent.setup().click(within(row).getByRole("button", { name: "Benchmark" }));

    const notice = await screen.findByTestId("benchmarking-off");
    expect(notice).toHaveTextContent("Benchmarking is off");
    expect(within(notice).getByRole("link", { name: "Turn it on in Settings → General" })).toHaveAttribute(
      "href",
      "/settings#general",
    );
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByRole("button", { name: /Start|Run/ })).toBeDisabled();
  });

  /** The lab: llama-benchy was not installed. The click is told what to
   *  install, and nothing starts that would fail out of sight. */
  it("says what to install when the benchmark tool is missing", async () => {
    appConfig.benchmarking_tool = {
      available: false,
      reason: "llama-benchy is not installed on the control plane",
      install: "pip install 'spark-pulse[benchmarking]'",
    };
    show();

    const row = await screen.findByTestId("deployment-r1");
    await userEvent.setup().click(within(row).getByRole("button", { name: "Benchmark" }));

    const notice = await screen.findByTestId("benchmarking-missing");
    expect(notice).toHaveTextContent("llama-benchy");
    expect(
      within(notice).getByRole("button", { name: "Copy the install command pip install 'spark-pulse[benchmarking]'" }),
    ).toHaveTextContent("pip install 'spark-pulse[benchmarking]'");
    expect(within(screen.getByRole("dialog")).getByRole("button", { name: /Start|Run/ })).toBeDisabled();
  });

  /** On the lab the click read as nothing: the benchmark failed at once and
   *  only the server log said why. */
  /** A stored failure from before is not news: neither the row nor the
   *  dialog brings it up. The dialog says what is in the way now. */
  it("brings up no past failure, on the row or in the dialog", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      failed("connection refused on :9000", { deployment_id: "r1" }),
    ]);
    show();

    const row = await screen.findByTestId("deployment-r1");
    await userEvent.setup().click(await within(row).findByRole("button", { name: "Benchmark" }));
    await screen.findByRole("dialog");
    expect(document.body).not.toHaveTextContent("connection refused");
    expect(row).not.toHaveTextContent("failed");
  });

  it("says the benchmark is measuring while it runs", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      measuring({ deployment_id: "r1" }),
    ]);
    show();

    const row = await screen.findByTestId("deployment-r1");
    expect(await within(row).findByText("measuring…")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: /Benchmark/ })).toBeDisabled();
  });

  it("says there are no runs at all rather than showing an empty pill", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    show();

    expect(await screen.findByText("No runs yet — deploy a recipe.")).toBeInTheDocument();
    expect(screen.getByText("Recipes are on the Deploy page.")).toBeInTheDocument();
  });

  it("says the live pill is empty without claiming the history is", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([FINISHED]);
    show();
    await openTab("Live");

    expect(await screen.findByText("Nothing is serving.")).toBeInTheDocument();
  });

  it("says the history is empty when everything is still running", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([RUNNING]);
    show();
    await openTab("Finished");

    expect(await screen.findByText("No finished runs.")).toBeInTheDocument();
  });

  it("surfaces a failed load instead of an empty list", async () => {
    vi.mocked(fetchDeployments).mockRejectedValue(new Error("API 503: backend restarting"));
    show();

    expect(await screen.findByText("API 503: backend restarting")).toBeInTheDocument();
    expect(screen.queryByText("No runs yet — deploy a recipe.")).toBeNull();
  });
});

describe("RunsPage row", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchDeployments).mockResolvedValue([SOLO, GANG, LEGACY]);
  });

  it("names the machines a run's ranks landed on, and the shape it was given", async () => {
    show();

    const row = await screen.findByTestId("deployment-gang");
    expect(row).toHaveTextContent("tp 2 · 10.0.0.10 + 10.0.0.11");
  });

  it("says nothing multi-node about a run on one machine", async () => {
    show();

    const row = await screen.findByTestId("deployment-solo");
    expect(row).toHaveTextContent("this node");
  });

  /** The record keeps an address; the registry has the name a person knows. */
  it("names a run's machines by the registry's name for their address, the control plane's own when it names none", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([
      { id: "c", name: "ark-desktop", address: "10.0.0.5", is_control_plane: true },
      { id: "p", name: "spark-02", address: "10.0.0.6", is_control_plane: false },
    ] as never);
    vi.mocked(fetchDeployments).mockResolvedValue([
      deployment({ id: "gang2", name: "gang2 job", nodes: ["10.0.0.5", "10.0.0.6"], node_count: 2, params: { tensor_parallel: 2 } }),
      deployment({ id: "bare", name: "bare job" }),
      deployment({ id: "far", name: "far job", nodes: ["10.9.9.9"], node_count: 1 }),
    ]);
    show();

    await waitFor(() => expect(screen.getByTestId("deployment-gang2")).toHaveTextContent("tp 2 · ark-desktop + spark-02"));
    expect(screen.getByTestId("deployment-bare")).toHaveTextContent("ark-desktop");
    expect(screen.getByTestId("deployment-bare")).not.toHaveTextContent("this node");
    // An address the registry does not know stays as the record has it.
    expect(screen.getByTestId("deployment-far")).toHaveTextContent("10.9.9.9");
  });

  it("falls back to what the record says when the registry cannot be read", async () => {
    vi.mocked(fetchNodes).mockRejectedValue(new Error("registry down"));
    vi.mocked(fetchDeployments).mockResolvedValue([deployment({ id: "bare", name: "bare job" })]);
    show();

    expect(await screen.findByTestId("deployment-bare")).toHaveTextContent("this node");
  });

  /** "this node :8000" from the lab: which node, and a port is not an address. */
  it("names the node a solo run is on, and gives an endpoint to copy", async () => {
    const onDesktop = deployment({
      id: "desk",
      name: "desk job",
      port: 8000,
      ranks: [{ rank: 0, node: "", host: "ark-desktop", container_name: "c", is_head: true }],
    });
    vi.mocked(fetchDeployments).mockResolvedValue([onDesktop]);
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    show();

    const row = await screen.findByTestId("deployment-desk");
    expect(row).toHaveTextContent("ark-desktop");
    expect(row).not.toHaveTextContent("this node");
    // The control node: the machine this page was reached on.
    const url = `http://${window.location.hostname}:8000/v1`;
    expect(within(row).getByTestId("run-endpoint")).toHaveTextContent(url);

    // The whole chip is the button. fireEvent, not userEvent: user-event
    // installs a clipboard of its own.
    fireEvent.click(within(row).getByRole("button", { name: `Copy the endpoint ${url}` }));
    expect(writeText).toHaveBeenCalledWith(url);
    // The answer is on the chip, where the operator is looking.
    await waitFor(() => expect(within(row).getByTestId("run-endpoint")).toHaveTextContent("Copied to clipboard"));
    // Announced too: the endpoint's live region says it (the curl has its own).
    expect(within(row).getAllByRole("status").map((e) => e.textContent)).toContain("Copied to clipboard");
  });

  it("copies a curl that asks the run for a fun fact, next to the endpoint", async () => {
    const onDesktop = deployment({
      id: "desk3",
      name: "desk job 3",
      port: 8000,
      served_model: "Qwen/Qwen2.5-0.5B-Instruct",
      ranks: [{ rank: 0, node: "", host: "ark-desktop", container_name: "c", is_head: true }],
    });
    vi.mocked(fetchDeployments).mockResolvedValue([onDesktop]);
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    show();

    const row = await screen.findByTestId("deployment-desk3");
    fireEvent.click(within(row).getByRole("button", { name: "Copy a curl that asks this run for a fun fact" }));

    const command = (writeText.mock.calls[0] as unknown as [string])[0];
    expect(command).toMatch(
      new RegExp(`^curl -s http://${window.location.hostname}:8000/v1/chat/completions `),
    );
    const body = JSON.parse(command.slice(command.indexOf("-d '") + 4, -1));
    expect(body.model).toBe("Qwen/Qwen2.5-0.5B-Instruct");
    expect(body.messages[0].content).toMatch(/^Tell me one surprising fun fact about .+, in two sentences\.$/);
    await waitFor(() => expect(within(row).getByTestId("run-curl")).toHaveTextContent("curl copied"));
  });

  /** "Saturn's rings" closed the shell's quote and broke the command. */
  it("builds a command a shell reads back whole, for every topic", () => {
    // What a POSIX shell makes of one single-quoted word written by shellQuote.
    const unquote = (word: string) => {
      expect(word.startsWith("'") && word.endsWith("'")).toBe(true);
      return word.slice(1, -1).split("'\\''").join("'");
    };
    expect(shellQuote("it's")).toBe("'it'\\''s'");
    expect(unquote(shellQuote("it's 'quoted'"))).toBe("it's 'quoted'");

    // Every topic, in both languages: French is full of apostrophes.
    for (const language of ["en", "fr"] as const) {
      const { t } = translatorFor(language);
      FUN_FACT_TOPICS.forEach((id, index) => {
        const command = curlExample("http://localhost:8000/v1", "m", t, () => index);
        const word = command.slice(command.indexOf(" -d ") + 4);
        const body = JSON.parse(unquote(word));
        expect(body.messages[0].content).toContain(t(`runs.funFact.topics.${id}`));
      });
    }
  });

  it("asks in the page's language", () => {
    const fr = curlExample("http://h/v1", "m", translatorFor("fr").t, () => 0);
    expect(fr).toContain("Donne-moi une anecdote surprenante sur les pieuvres");
    const en = curlExample("http://h/v1", "m", translatorFor("en").t, () => 0);
    expect(en).toContain("Tell me one surprising fun fact about octopuses");
  });

  /** The example was a chat completion for every run, embedding runs included. */
  it("asks for what the run serves, not always for a chat completion", () => {
    const { t } = translatorFor("en");
    const body = (command: string) => {
      const from = command.indexOf("-d '") + 4;
      return JSON.parse(command.slice(from, command.indexOf("}'", from) + 1));
    };

    const embedding = curlExample("http://h/v1", "m", t, () => 0, "embedding");
    expect(embedding).toMatch(/^curl -s http:\/\/h\/v1\/embeddings /);
    expect(body(embedding)).toEqual({
      model: "m",
      input: "Tell me one surprising fun fact about octopuses, in two sentences.",
    });

    const image = curlExample("http://h/v1", "m", t, () => 0, "image");
    expect(image).toMatch(/^curl -s http:\/\/h\/v1\/images\/generations /);
    expect(body(image)).toEqual({
      model: "m",
      prompt: "A postcard illustration about octopuses",
      size: "1024x1024",
      response_format: "b64_json",
    });
    // The answer is base64 inside JSON, so the command ends by writing a file.
    expect(image.endsWith(" | jq -r '.data[0].b64_json' | base64 -d > image.png")).toBe(true);

    expect(curlExample("http://h/v1", "m", translatorFor("fr").t, () => 0, "image")).toContain(
      "Une illustration de carte postale sur les pieuvres",
    );
    // Unsaid is chat, as before.
    expect(curlExample("http://h/v1", "m", t, () => 0)).toContain("/v1/chat/completions ");
  });

  /** A clip is a job: created with a form, polled, then fetched. */
  it("asks a video run for a clip in the three calls its API takes", () => {
    const { t } = translatorFor("en");
    const video = curlExample("http://h/v1", "org/model", t, () => 0, "video");

    const steps = video.split("; ");
    expect(steps[0]).toBe("U=http://h/v1/videos");
    // Create: a multipart form, with only fields both engines read alike.
    expect(steps[1]).toBe(
      `ID=$(curl -s "$U" --form-string 'model=org/model' ` +
        `--form-string 'prompt=A short film scene about octopuses' ` +
        `-F size=832x480 -F seconds=3 | jq -r .id)`,
    );
    // Poll while the job is queued or running, and stop on anything else.
    expect(steps[2]).toBe(`while S=$(curl -s "$U/$ID" | jq -r .status)`);
    expect(steps[3]).toBe(`[ "$S" = queued ] || [ "$S" = in_progress ]`);
    expect(steps[4]).toBe("do sleep 10");
    expect(steps[5]).toBe("done");
    // Fetch only what completed, and say how it ended either way.
    expect(steps[6]).toBe(`[ "$S" = completed ] && curl -s "$U/$ID/content" -o video.mp4`);
    expect(steps[7]).toBe(`echo "$S"`);
    expect(video).not.toContain("application/json");
  });

  it("writes a video prompt a shell reads back whole, in the page's language", () => {
    for (const language of ["en", "fr"] as const) {
      const { t } = translatorFor(language);
      FUN_FACT_TOPICS.forEach((id, index) => {
        const command = curlExample("http://h/v1", "m", t, () => index, "video");
        const from = command.indexOf("--form-string 'prompt=") + "--form-string ".length;
        const word = command.slice(from, command.indexOf(" -F size="));
        expect(word.startsWith("'") && word.endsWith("'")).toBe(true);
        const read = word.slice(1, -1).split("'\\''").join("'");
        expect(read).toBe(`prompt=${t("runs.videoPrompt", { topic: t(`runs.funFact.topics.${id}`) })}`);
      });
    }
    expect(curlExample("http://h/v1", "m", translatorFor("fr").t, () => 0, "video")).toContain(
      "Une courte scène de film sur les pieuvres",
    );
  });

  /** Speech names a voice only when the server lists one; jq builds the body
   *  on the machine that runs it, so the model and text reach it as words. */
  it("asks a speech run to speak, in a voice the run lists", () => {
    const { t } = translatorFor("en");
    const speech = curlExample("http://h/v1", "Qwen/Qwen3-TTS", t, () => 0, "speech");
    const [voices, speak] = speech.split("; ");
    expect(voices).toContain("V=$(curl -s http://h/v1/audio/voices | jq -r");
    expect(speak).toContain("curl -s http://h/v1/audio/speech ");
    expect(speak).toContain("--arg m 'Qwen/Qwen3-TTS'");
    expect(speak).toContain("--arg t 'Here is something surprising about octopuses.'");
    expect(speak).toContain('if $v == "" then {} else {voice: $v} end');
    expect(speak.endsWith("-o speech.wav")).toBe(true);
  });

  it("sends speech.wav back to a transcription run", () => {
    const { t } = translatorFor("en");
    expect(curlExample("http://h/v1", "openai/whisper", t, () => 0, "transcription")).toBe(
      "curl -s http://h/v1/audio/transcriptions --form-string 'model=openai/whisper' -F file=@speech.wav | jq -r .text",
    );
  });

  it("asks vLLM-Omni for a song through speech, and ACE-Step as a job at its root", () => {
    const { t } = translatorFor("en");
    const song = curlExample("http://h/v1", "MiniMax/Music", t, () => 0, "music");
    expect(song).toContain("curl -s http://h/v1/audio/speech ");
    expect(song).toContain('"instructions":"A bright acoustic pop song');
    expect(song).toContain("octopuses");
    expect(song.endsWith("-o song.wav")).toBe(true);

    const job = curlExample("http://h:8001/v1", "ACE/Step", t, () => 0, "song-job").split("; ");
    expect(job[0]).toBe("B=http://h:8001");
    expect(job[1]).toContain(`curl -s "$B/release_task"`);
    expect(job[1]).toContain('"audio_duration":30');
    expect(job.join("; ")).toContain(`"$B/query_result"`);
    expect(job.join("; ")).toContain(`curl -s "$B$F" -o song.wav`);
    expect(job.at(-1)).toBe(`echo "$R" | jq .status`);
  });

  it("has an example for chat, embedding, image and video, and none for a kind it cannot ask", () => {
    expect(curlKind(undefined)).toBe("chat");
    expect(curlKind(null)).toBe("chat");
    expect(curlKind("chat")).toBe("chat");
    expect(curlKind("embedding")).toBe("embedding");
    expect(curlKind("image")).toBe("image");
    expect(curlKind("video")).toBe("video");
    expect(curlKind("speech")).toBe("speech");
    expect(curlKind("transcription")).toBe("transcription");
    expect(curlKind("music")).toBe("music");
    expect(curlKind("music", "vllm-omni")).toBe("music");
    expect(curlKind("music", "ace-step")).toBe("song-job");
    expect(curlKind("decision")).toBe("decision");
    expect(curlKind("decision", "laya")).toBe("decision");
    expect(curlKind("hologram")).toBeNull();
  });

  it.each([
    ["image", "Copy a curl that asks this run for a picture", "/v1/images/generations "],
    ["embedding", "Copy a curl that asks this run for an embedding", "/v1/embeddings "],
    ["video", "Copy a snippet that asks this run for a short clip", "/v1/videos; "],
    ["music", "Copy a snippet that asks this run for a song", "/v1/audio/speech "],
    ["decision", "Copy a curl that asks this run two questions about a message", "/v1/systemone "],
  ])("copies a curl for what an %s run serves", async (serves, label, path) => {
    const run = deployment({ id: `kind-${serves}`, name: `${serves} job`, port: 8000, model: "org/model", serves });
    vi.mocked(fetchDeployments).mockResolvedValue([run]);
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    show();

    const row = await screen.findByTestId(`deployment-kind-${serves}`);
    fireEvent.click(within(row).getByRole("button", { name: label }));
    const command = (writeText.mock.calls[0] as unknown as [string])[0];
    expect(command).toContain(`http://${window.location.hostname}:8000${path}`);
    expect(command).toContain(serves === "video" ? "'model=org/model'" : '"model":"org/model"');
    expect(command).not.toContain("chat/completions");
  });

  it("asks a decision run typed questions about one state and reads the probabilities", () => {
    const t = (key: string) => key;
    const command = curlExample("http://h:30000/v1", "Cloudflare/clef-flash", t, () => 0, "decision");
    expect(command.startsWith("curl -s http://h:30000/v1/systemone ")).toBe(true);
    const body = JSON.parse(command.match(/-d '(.*)' \| jq/)![1]);
    expect(body.model).toBe("Cloudflare/clef-flash");
    expect(body.state).toBe("runs.decisionState");
    expect(body.questions.team.type).toBe("choice");
    expect(Object.keys(body.questions.team.criteria)).toEqual(["billing", "tech", "delivery"]);
    expect(body.questions.refund).toEqual({ type: "noul", instructions: "runs.decisionClaim" });
    expect(command.endsWith("| jq .answers")).toBe(true);
  });

  it("offers the endpoint and no curl for a kind it has no request for", async () => {
    const run = deployment({ id: "kind-hologram", name: "hologram job", port: 8000, serves: "hologram" });
    vi.mocked(fetchDeployments).mockResolvedValue([run]);
    show();

    const row = await screen.findByTestId("deployment-kind-hologram");
    expect(within(row).getByTestId("run-endpoint")).toBeInTheDocument();
    expect(within(row).queryByTestId("run-curl")).toBeNull();
  });

  it("says so on the chip when the clipboard refuses", async () => {
    const onDesktop = deployment({
      id: "desk2",
      name: "desk job 2",
      port: 8000,
      ranks: [{ rank: 0, node: "", host: "ark-desktop", container_name: "c", is_head: true }],
    });
    vi.mocked(fetchDeployments).mockResolvedValue([onDesktop]);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn(() => Promise.reject(new Error("denied"))) },
      configurable: true,
    });
    show();

    const row = await screen.findByTestId("deployment-desk2");
    fireEvent.click(within(row).getByRole("button", { name: /Copy the endpoint/ }));
    await waitFor(() => expect(within(row).getByTestId("run-endpoint")).toHaveTextContent("Could not copy"));
  });

  it("points a peer's run at that peer's address", async () => {
    const onPeer = deployment({
      id: "peer",
      name: "peer job",
      port: 9001,
      ranks: [{ rank: 0, node: "10.0.0.11", host: "spark-b", container_name: "c", is_head: true }],
    });
    vi.mocked(fetchDeployments).mockResolvedValue([onPeer]);
    show();

    const row = await screen.findByTestId("deployment-peer");
    expect(within(row).getByTestId("run-endpoint")).toHaveTextContent("http://10.0.0.11:9001/v1");
  });

  it("leaves a record with no node_count alone rather than failing on it", async () => {
    show();

    const row = await screen.findByTestId("deployment-legacy");
    expect(row).toHaveTextContent("legacy job");
  });

  it("shows the port, the engine and the model as chips", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([
      deployment({ id: "c1", name: "chipped", engine: "vllm", variant: "default", model: "Qwen/Qwen3-8B" }),
    ]);
    show();

    const row = await screen.findByTestId("deployment-c1");
    expect(row).toHaveTextContent("vllm/default");
    expect(row).toHaveTextContent("Qwen/Qwen3-8B");
    expect(row).toHaveTextContent(":9000");
  });

  /** The two numbers an operator arrives with a question about. They come from
   *  the run's own latest benchmark, and say "—" rather than nothing when
   *  nobody has measured it. */
  it("carries the latest benchmark's numbers on the row", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([
      benchmark({
        benchmark_id: "old",
        started_at: "2026-01-01T00:00:00+00:00",
        view: { headline: { ...MEASURED_VIEW.headline!, value: 1 } },
      }),
      benchmark({ benchmark_id: "new" }),
    ]);
    show();

    const row = await screen.findByTestId("deployment-solo");
    await waitFor(() => expect(row).toHaveTextContent("45.2 tok/s"));
    expect(row).toHaveTextContent("0.4 s");
  });

  it("writes an em dash for a run nobody has benchmarked", async () => {
    show();

    const row = await screen.findByTestId("deployment-legacy");
    expect(within(row).getByText("Last benchmark").parentElement).toHaveTextContent("—");
  });

  it("says how long a live run has been serving", async () => {
    show();

    const row = await screen.findByTestId("deployment-solo");
    expect(within(row).getByText("Serving")).toBeInTheDocument();
    expect(row).toHaveTextContent(/up \d/);
  });

  it("says when a finished run ended, and how long it lasted", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([
      deployment({
        id: "done",
        name: "done job",
        status: "stopped",
        started_at: "2026-01-01T10:00:00Z",
        stopped_at: "2026-01-01T12:30:00Z",
      }),
    ]);
    show();

    const row = await screen.findByTestId("deployment-done");
    expect(within(row).getByText("Ended")).toBeInTheDocument();
    expect(row).toHaveTextContent("2h 30m");
  });
});

/** The teardown path.
 *
 * One button does three different things depending on what the run is doing —
 * stop a running one, cancel a pending one, forget a finished one — and the
 * confirmation is the only place the operator is told which. Getting that
 * wrong means someone clicks "Stop" expecting a graceful shutdown and instead
 * erases the record of a run, or clicks expecting to tidy history and kills a
 * live model. So the wording of each of the three is pinned here.
 */
describe("RunsPage teardown", () => {
  const RUNNING = deployment({ id: "run1", name: "running job", status: "running" });
  const PENDING = deployment({ id: "pend1", name: "pending job", status: "pending" });
  const FINISHED = deployment({ id: "old1", name: "finished job", status: "stopped" });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(connectLogStream).mockReturnValue(() => {});
    vi.mocked(fetchDeployments).mockResolvedValue([RUNNING, PENDING, FINISHED]);
    vi.mocked(stopDeployment).mockResolvedValue(undefined);
    vi.mocked(removeDeployment).mockResolvedValue(undefined);
  });

  it("calls stopping a running model what it is, and terminates it once confirmed", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Stop" }));

    expect(await screen.findByRole("heading", { name: "Stop this run" })).toBeInTheDocument();
    expect(screen.getByText(/Stop “running job”\? Its containers go/)).toBeInTheDocument();
    expect(stopDeployment).not.toHaveBeenCalled();

    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(stopDeployment).toHaveBeenCalledWith("run1"));
  });

  it("calls stopping a run that has not started yet a cancel", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-pend1");
    await user.click(within(row).getByRole("button", { name: "Cancel" }));

    expect(await screen.findByRole("heading", { name: "Cancel this run" })).toBeInTheDocument();
    expect(screen.getByText(/Cancel “pending job” before it starts\?/)).toBeInTheDocument();
  });

  it("calls clearing a finished run a removal, not a stop", async () => {
    const user = userEvent.setup();
    show();
    await openTab("Finished");

    const row = await screen.findByTestId("deployment-old1");
    await user.click(within(row).getByRole("button", { name: "Remove" }));

    expect(await screen.findByRole("heading", { name: "Remove this run" })).toBeInTheDocument();
    expect(screen.getByText(/Remove “finished job” from the history\?/)).toBeInTheDocument();
    expect(screen.queryByText(/Its containers go/)).toBeNull();

    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(removeDeployment).toHaveBeenCalledWith("old1"));
    // A removal is its own request: a stop of a finished run clears nothing.
    expect(stopDeployment).not.toHaveBeenCalled();
  });

  it("leaves the run alone when the confirmation is dismissed", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Stop" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(stopDeployment).not.toHaveBeenCalled();
  });

  it("says why a stop failed instead of leaving the row looking untouched", async () => {
    const user = userEvent.setup();
    vi.mocked(stopDeployment).mockRejectedValue(new Error("API 500: container is wedged"));
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Stop" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Stop" }));

    expect(await screen.findByText("API 500: container is wedged")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "OK" }));
    await waitFor(() => expect(screen.queryByText("API 500: container is wedged")).toBeNull());
  });
});

/** The one launcher: it opens from the run it will measure, so there is no id
 *  to type and no way to point it at something that does not exist. */
describe("RunsPage benchmark launcher", () => {
  const RUNNING = deployment({ id: "run1", name: "running job", status: "running" });
  const PENDING = deployment({ id: "pend1", name: "pending job", status: "pending" });
  const FINISHED = deployment({ id: "old1", name: "finished job", status: "stopped" });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(connectLogStream).mockReturnValue(() => {});
    vi.mocked(fetchDeployments).mockResolvedValue([RUNNING, PENDING, FINISHED]);
  });

  it("offers a benchmark only for a model that is actually serving", async () => {
    show();

    const running = await screen.findByTestId("deployment-run1");
    expect(within(running).getByRole("button", { name: "Benchmark" })).toBeEnabled();
    expect(
      within(screen.getByTestId("deployment-pend1")).getByRole("button", { name: "Benchmark" }),
    ).toBeDisabled();
    await openTab("Finished");
    expect(
      within(screen.getByTestId("deployment-old1")).queryByRole("button", { name: "Benchmark" }),
    ).toBeNull();
  });

  it("names the run it is about to measure and sends its own id, not a typed one", async () => {
    const user = userEvent.setup();
    vi.mocked(runBenchmark).mockResolvedValue(benchmark());
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));

    expect(await screen.findByRole("heading", { name: "Benchmark this run" })).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toHaveAttribute("aria-labelledby");
    expect(screen.getByText(/Measure “running job” while it serves/)).toBeInTheDocument();
    // No free-text target: there is nothing to mistype.
    expect(screen.queryByLabelText(/Target Deployment/)).toBeNull();

    await user.click(screen.getByRole("button", { name: "Run" }));

    await waitFor(() =>
      expect(runBenchmark).toHaveBeenCalledWith(
        expect.objectContaining({
          deployment_id: "run1",
          recipe_id: "qwen3-8b",
          recipe_name: "running job",
          params: { pp: [512], tg: [128], depth: [0], concurrency: [1], runs: 2 },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "Benchmark this run" })).toBeNull(),
    );
  });

  it("sends what the chosen preset says it asks, as the tool's own parameters", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByTestId("preset-users"));
    await user.click(dialog.getByRole("button", { name: "Run" }));

    await waitFor(() =>
      expect(runBenchmark).toHaveBeenCalledWith(
        expect.objectContaining({
          params: { pp: [512], tg: [128], depth: [0], concurrency: [1, 2, 4, 8], runs: 2 },
        }),
      ),
    );
  });

  it("sizes the long-context preset by the run's own context limit, and says when it cannot", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchDeployments).mockResolvedValue([
      deployment({ id: "run1", name: "running job", status: "running", params: { max_model_len: 20000 } }),
    ]);
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByTestId("preset-context"));
    await user.click(dialog.getByRole("button", { name: "Run" }));

    // 65536 does not fit 20000 tokens, 16384 plus a prompt and a reply does.
    await waitFor(() =>
      expect(runBenchmark).toHaveBeenCalledWith(
        expect.objectContaining({ params: expect.objectContaining({ depth: [0, 4096, 16384] }) }),
      ),
    );
  });

  it("will not offer a long prompt for a run that states no context limit", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    const dialog = within(screen.getByRole("dialog"));

    expect(dialog.getByTestId("preset-context")).toBeDisabled();
    expect(dialog.getByTestId("preset-context")).toHaveTextContent("does not state a context limit");
  });

  it("sends the Advanced fields as typed, and refuses a list that is not numbers", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByText("Advanced"));
    const users = await dialog.findByLabelText("Parallel users");
    fireEvent.change(users, { target: { value: "1, x" } });
    expect(dialog.getByRole("button", { name: "Run" })).toBeDisabled();
    expect(dialog.getByText(/whole numbers above zero/)).toBeInTheDocument();

    fireEvent.change(users, { target: { value: "1, 3" } });
    fireEvent.change(dialog.getByLabelText("Context before the prompt, tokens"), { target: { value: "0, 1024" } });
    await user.click(dialog.getByRole("button", { name: "Run" }));

    await waitFor(() =>
      expect(runBenchmark).toHaveBeenCalledWith(
        expect.objectContaining({
          params: { pp: [512], tg: [128], depth: [0, 1024], concurrency: [1, 3], runs: 2 },
        }),
      ),
    );
  });

  it("warns that a benchmark loads a run other people may be using", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));

    expect(await screen.findByTestId("benchmark-shared-warning")).toHaveTextContent("other people may be using");
  });

  it("says how long a preset takes only when an earlier benchmark of the recipe allows it", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchBenchmarks).mockResolvedValue([benchmark({ recipe_id: "qwen3-8b" })]);
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));

    // Three passes of reading 512 tokens at 2100 tok/s and writing 128 at 45.2: 9 s, rounded up.
    expect(await screen.findByTestId("preset-quick")).toHaveTextContent("Up to about 10 s");
    // The basis is said once, under the cards, not on each of them.
    expect(screen.getByTestId("benchmark-estimate-basis")).toHaveTextContent("Times are ceilings, judged by the last benchmark");
    expect(screen.getByTestId("preset-quick")).not.toHaveTextContent("judged");
  });

  it("says there is nothing to judge the time by when the recipe was never measured", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchBenchmarks).mockResolvedValue([]);
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));

    expect(await screen.findByTestId("benchmark-estimate-basis")).toHaveTextContent("No earlier benchmark");
    expect(screen.getByTestId("preset-quick")).not.toHaveTextContent("Up to about");
  });

  it("explains a refused benchmark rather than closing on a failure", async () => {
    const user = userEvent.setup();
    vi.mocked(runBenchmark).mockRejectedValue(new Error("benchmarking is disabled"));
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    await user.click(screen.getByRole("button", { name: "Run" }));

    expect(await screen.findByText("benchmarking is disabled")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Benchmark this run" })).toBeInTheDocument();
  });

  it("backs out of a benchmark without running one", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));

    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "Benchmark this run" })).toBeNull(),
    );
    expect(runBenchmark).not.toHaveBeenCalled();
  });

  it("closes the launcher from its own X", async () => {
    const user = userEvent.setup();
    show();

    const row = await screen.findByTestId("deployment-run1");
    await user.click(within(row).getByRole("button", { name: "Benchmark" }));
    await user.click(within(screen.getByRole("dialog")).getByTitle("Close"));

    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "Benchmark this run" })).toBeNull(),
    );
  });
});

/** What the expanded row shows: the container that is actually running, the
 *  ranks it spans, and the live log. */
/** Since a delete records an intent and returns, the row survives the request
 *  that asked for it to go. What the operator sees while the reconciler works
 *  is the whole point of the change: the record still says what it is, plus
 *  what has been asked of it, and the buttons that would ask again are shut. */
describe("RunsPage convergence", () => {
  const SETTLED = deployment({ id: "ok1", name: "settled job", status: "running", sync: "in_sync" });
  /** A live run the operator has asked to stop. It is still running: the
   *  containers are gone only when a node says so. */
  const GOING = deployment({
    id: "go1",
    name: "going job",
    status: "running",
    sync: "in_progress",
    sync_reason: "waiting on a node",
  });
  /** A finished run whose record is being cleared out of history. */
  const CLEARING = deployment({ id: "hist1", name: "cleared job", status: "stopped", sync: "deleting" });

  class CapturingEventSource {
    static instances: CapturingEventSource[] = [];
    url: string;
    readyState = 1;
    onmessage: ((e: MessageEvent) => void) | null = null;
    onopen: (() => void) | null = null;
    onerror: (() => void) | null = null;

    constructor(url: string) {
      this.url = url;
      CapturingEventSource.instances.push(this);
    }
    addEventListener() {}
    removeEventListener() {}
    close() {
      this.readyState = 2;
    }
    emit(payload: unknown) {
      this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
    }
  }

  beforeEach(() => {
    vi.clearAllMocks();
    CapturingEventSource.instances = [];
    vi.stubGlobal("EventSource", CapturingEventSource);
    vi.mocked(connectLogStream).mockReturnValue(() => {});
    vi.mocked(fetchDeployments).mockResolvedValue([SETTLED, GOING, CLEARING]);
    vi.mocked(stopDeployment).mockResolvedValue(undefined);
  });

  it("says a running run is still running while it is being stopped", async () => {
    show();

    const row = within(await screen.findByTestId("deployment-go1"));
    // Not "stopped": the container may still be holding its GPU.
    expect(row.getByText("Running")).toBeInTheDocument();
    expect(row.getByTestId("sync-in_progress")).toHaveAttribute("title", "waiting on a node");
  });

  it("shuts the stop button while the stop is in flight", async () => {
    show();

    const row = within(await screen.findByTestId("deployment-go1"));

    expect(row.getByTitle("Waiting for the nodes to catch up")).toBeDisabled();
  });

  it("shuts the remove button too, so the record is not asked twice", async () => {
    show();
    await openTab("Finished");

    const row = within(await screen.findByTestId("deployment-hist1"));

    expect(row.getByRole("button", { name: "Remove" })).toBeDisabled();
    expect(row.getByTitle("Waiting for the nodes to catch up")).toBeDisabled();
  });

  /** #205: the server's one phase is what the row shows, and what shuts the
   *  actions — not the pair, which a page used to combine itself. */
  it("shows a run's phase as its one state and shuts the stop while it settles", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([
      deployment({
        id: "ph1",
        name: "phased job",
        status: "running",
        sync: "in_progress",
        sync_intent: "stop",
        phase: "stopping",
        phase_verified: true,
        phase_reason: "stop requested",
      }),
    ]);
    show();

    const row = within(await screen.findByTestId("deployment-ph1"));
    expect(row.getByTestId("phase-stopping")).toHaveTextContent("Stopping…");
    expect(row.queryByText("Running")).toBeNull();
    expect(row.getByTitle("Waiting for the nodes to catch up")).toBeDisabled();
  });

  it("leaves a settled run's actions alone", async () => {
    show();

    const row = within(await screen.findByTestId("deployment-ok1"));

    expect(row.getByRole("button", { name: "Stop" })).toBeEnabled();
    expect(row.queryByTestId("sync-in_sync")).toBeNull();
  });

  /** Convergence changed the record, so the row on screen is stale. Waiting
   *  for the ten-second poll is what made a delete look like nothing had
   *  happened. */
  it("re-reads the list when the reconciler says a record changed", async () => {
    show();
    await screen.findByTestId("deployment-go1");
    await waitFor(() =>
      expect(CapturingEventSource.instances.find((s) => s.url === "/sse/events/deployments")).toBeDefined(),
    );
    const stream = CapturingEventSource.instances.find((s) => s.url === "/sse/events/deployments")!;
    const before = vi.mocked(fetchDeployments).mock.calls.length;

    act(() =>
      stream.emit({
        type: "deployment_sync",
        event_id: "e1",
        timestamp: "2026-01-01T00:00:00Z",
        message: "removal requested",
        resource: "go1",
        resource_type: "deployment",
      }),
    );

    await waitFor(() =>
      expect(vi.mocked(fetchDeployments).mock.calls.length).toBeGreaterThan(before),
    );
  });

  it("re-reads the list on a lifecycle frame the stream carries", async () => {
    show();
    await screen.findByTestId("deployment-go1");
    await waitFor(() =>
      expect(CapturingEventSource.instances.find((s) => s.url === "/sse/events/deployments")).toBeDefined(),
    );
    const stream = CapturingEventSource.instances.find((s) => s.url === "/sse/events/deployments")!;
    const before = vi.mocked(fetchDeployments).mock.calls.length;

    act(() =>
      stream.emit({
        type: "deployment_stopped",
        event_id: "e3",
        timestamp: "2026-01-01T00:00:00Z",
        message: "rank 0 is gone",
        resource: "go1",
        resource_type: "deployment",
      }),
    );

    await waitFor(() =>
      expect(vi.mocked(fetchDeployments).mock.calls.length).toBeGreaterThan(before),
    );
  });

  it("does not re-read the list for an ordinary log event", async () => {
    show();
    await screen.findByTestId("deployment-go1");
    await waitFor(() =>
      expect(CapturingEventSource.instances.find((s) => s.url === "/sse/events/deployments")).toBeDefined(),
    );
    const stream = CapturingEventSource.instances.find((s) => s.url === "/sse/events/deployments")!;
    const before = vi.mocked(fetchDeployments).mock.calls.length;

    act(() =>
      stream.emit({
        type: "deployment.started",
        event_id: "e2",
        timestamp: "2026-01-01T00:00:00Z",
        message: "rank 0 is serving",
        resource: "go1",
        resource_type: "deployment",
      }),
    );

    expect(vi.mocked(fetchDeployments).mock.calls.length).toBe(before);
  });
});

/** The fallback poll.
 *
 * It exists for what the stream cannot say — a dropped connection, a frame the
 * backend does not send. Nothing live means nothing can change without a
 * frame, so an idle control plane is asked for nothing at all.
 */
describe("RunsPage polling", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("re-reads the list while something is live", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([SOLO]);
    show();
    await vi.waitFor(() => expect(screen.getByTestId("deployment-solo")).toBeInTheDocument());
    // The row is drawn before the effect that starts the timer has run.
    await act(async () => {});
    const before = vi.mocked(fetchDeployments).mock.calls.length;

    await act(async () => {
      vi.advanceTimersByTime(10_000);
    });

    expect(vi.mocked(fetchDeployments).mock.calls.length).toBeGreaterThan(before);
  });

  it("asks for nothing when every run has finished", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([
      deployment({ id: "f1", name: "finished job", status: "stopped" }),
    ]);
    show();
    await vi.waitFor(() => expect(screen.getByTestId("deployment-f1")).toBeInTheDocument());
    // The row is drawn before the effect that starts the timer has run.
    await act(async () => {});
    const before = vi.mocked(fetchDeployments).mock.calls.length;

    await act(async () => {
      vi.advanceTimersByTime(30_000);
    });

    expect(vi.mocked(fetchDeployments).mock.calls.length).toBe(before);
  });
});

/** On a wide screen Runs is a console table, full width. A run opens on its
 *  own page rather than in a panel beside the list. */
describe("RunsPage — the wide layout", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(window, "innerWidth", { writable: true, configurable: true, value: 1400 });
    vi.mocked(fetchDeployments).mockResolvedValue([
      SOLO,
      GANG,
      deployment({ id: "pending", name: "pending job", status: "pending", phase: "queued", port: null }),
      deployment({
        id: "done",
        name: "done job",
        status: "stopped",
        phase: "stopped",
        started_at: "2026-01-01T00:00:00+00:00",
        stopped_at: "2026-01-01T01:30:00+00:00",
      }),
    ]);
    vi.mocked(fetchBenchmarks).mockResolvedValue([benchmark()]);
  });

  afterEach(() => {
    Object.defineProperty(window, "innerWidth", { writable: true, configurable: true, value: 1024 });
  });

  it("lists the runs as table rows with the figures in columns", async () => {
    show();
    const table = await screen.findByTestId("runs-table");
    const row = within(table).getByTestId("deployment-solo");
    expect(row).toHaveTextContent(":9000");
    expect(await within(row).findByText("45.2 tok/s")).toBeInTheDocument();
    expect(within(table).getByTestId("deployment-pending")).toHaveTextContent("—");
    expect(within(table).queryByTestId("deployment-done")).toBeNull();
    expect(within(table).getByRole("columnheader", { name: "Model" })).toBeInTheDocument();
    // A row, not a card: the row carries the run name as a table cell.
    expect(screen.getByTestId("deployment-solo").tagName).toBe("TR");
  });

  it("opens a run's page from its name, and from anywhere on its row", async () => {
    const user = userEvent.setup();
    show();
    const table = await screen.findByTestId("runs-table");
    expect(within(table).getByRole("link", { name: "gang job" })).toHaveAttribute("href", "/jobs/gang");

    await user.click(within(table).getByTestId("deployment-gang"));
    expect(await screen.findByTestId("run-detail-gang")).toBeInTheDocument();
    expect(screen.queryByTestId("runs-table")).toBeNull();
  });

  it("tears a run down from its row without opening it", async () => {
    const user = userEvent.setup();
    show();
    const table = await screen.findByTestId("runs-table");
    await user.click(within(table).getByRole("button", { name: "Cancel pending job" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("pending job");
    expect(screen.queryByTestId("run-detail-pending")).toBeNull();
  });

  it("says when a finished run ended and how long it ran", async () => {
    const user = userEvent.setup();
    show();
    await openTab("Finished");
    const row = await screen.findByTestId("deployment-done");
    expect(row).toHaveTextContent(/ran 1h 30m/);
    await user.click(within(row).getByRole("button", { name: "Remove done job" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("done job");
  });
});
