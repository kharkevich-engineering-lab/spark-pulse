/** Settings, as five sections over one form.
 *
 * What matters more than the layout: every control writes the key it claims
 * to (the Docker card once posted a block the API refused); only what this
 * page changed is sent, so a change made from the CLI or another tab is not
 * undone; a row says its default, its unit and when a change reaches a run
 * from the one table in `lib/settingsModel`; a row the environment fixes says
 * which variable and cannot be edited; and the one save bar follows the
 * operator from section to section.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { I18nProvider, LOADERS } from "@/lib/i18n";
import SettingsPage from "@/pages/SettingsPage";
import { useConfig } from "@/lib/config";
import { ROWS } from "@/lib/settingsModel";
import type { ModelSource, Settings } from "@/lib/types";

vi.mock("@/lib/config", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/config")>();
  return { ...actual, useConfig: vi.fn(actual.useConfig) };
});

vi.mock("@/lib/api", () => ({
  fetchSettings: vi.fn(),
  fetchNodes: vi.fn(),
  updateSettings: vi.fn(),
  fetchSecrets: vi.fn(),
  saveSecrets: vi.fn(),
  deleteSecret: vi.fn(),
  fetchModelSources: vi.fn(),
  saveModelSources: vi.fn(),
  refreshEngines: vi.fn(),
  fetchEngines: vi.fn(),
  fetchOciRegistries: vi.fn(),
  addOciRegistry: vi.fn(),
  updateOciRegistry: vi.fn(),
  removeOciRegistry: vi.fn(),
  testOciRegistry: vi.fn(),
  fetchOciAutoUpdateSettings: vi.fn(),
  updateOciAutoUpdateSettings: vi.fn(),
  runOciAutoUpdate: vi.fn(),
  fetchMcpTools: vi.fn(),
  fetchMcpGrants: vi.fn(),
  revokeMcpGrant: vi.fn(),
}));

import {
  deleteSecret,
  fetchMcpGrants,
  fetchMcpTools,
  revokeMcpGrant,
  fetchModelSources,
  fetchNodes,
  fetchOciAutoUpdateSettings,
  fetchOciRegistries,
  fetchSecrets,
  fetchSettings,
  refreshEngines,
  fetchEngines,
  saveModelSources,
  saveSecrets,
  updateSettings,
} from "@/lib/api";

/** What the server serves as the default of every editable setting. */
const DEFAULTS = {
  default_port_range_start: 9000,
  default_port_range_end: 9100,
  agent_auto_update: true,
  job_retention_days: 7,
  deploy_ready_timeout_seconds: 900,
  docker_pull_stall_timeout_seconds: 600,
  benchmarking_enabled: false,
  playground_enabled: false, assistant_enabled: true, assistant_model: "", assistant_approval: "risky", assistant_memory: true,
  docker: {
    privileged: true,
    memory_limit_gb: 110,
    memory_swap_limit_gb: null,
    shm_size_gb: 64,
    pids_limit: 4096,
    nofile_limit: 1048576,
    cache_dirs: ["~/.cache/vllm", "~/.triton"],
    keep_entrypoint: false,
  },
  mod: { network_policy: "warn" as const },
  memory: {
    compact_before_launch: false,
    check_before_launch: true,
    launch_wait_seconds: 90,
    lazy_nccl_communicators: false,
    node_tuning: [],
    stall_event_ms: 500,
    guard: "warn" as const,
  },
  doctor: { sweep_interval_seconds: 600 },
  image_registry: { host: "" },
};

const SETTINGS: Settings = {
  default_port_range_start: 9000,
  default_port_range_end: 9100,
  webui_port: 8100,
  agent_auto_update: true,
  job_retention_days: 7,
  benchmarking_enabled: false,
  playground_enabled: false, assistant_enabled: true, assistant_model: "", assistant_approval: "risky", assistant_memory: true,
  deploy_ready_timeout_seconds: 900,
  docker_pull_stall_timeout_seconds: 600,
  default_engine: "vllm",
  engine_indexes: ["https://acme.test/engines.json"],
  engine_index_cache_ttl_seconds: 3600,
  docker: {
    privileged: true,
    memory_limit_gb: 110,
    memory_swap_limit_gb: null,
    shm_size_gb: 64,
    pids_limit: 4096,
    nofile_limit: 1048576,
    cache_dirs: ["~/.cache/vllm", "~/.triton"],
    keep_entrypoint: false,
  },
  mod: { network_policy: "warn" },
  memory: {
    compact_before_launch: false,
    check_before_launch: true,
    launch_wait_seconds: 90,
    lazy_nccl_communicators: false,
    node_tuning: [],
    stall_event_ms: 500,
    guard: "warn" as const,
  },
  doctor: { sweep_interval_seconds: 600 },
  image_registry: { host: "" },
  defaults: DEFAULTS,
  env_managed: [],
  env_fixed: {},
  environment: {
    database_url: "postgresql+psycopg://db.internal/spark_pulse",
    database_backend: "postgresql+psycopg",
    external_url: "https://pulse.acme.test",
    cors_allowed_origins: ["http://localhost:8100"],
    auth_enabled: true,
    oidc_provider_url: "https://id.acme.test",
    mcp_enabled: true,
    mcp_path: "/mcp",
    control_agent: "off",
    version: "2.99.0",
    settings_path: "~/.config/spark-pulse/settings.json",
    environment_decides: {},
    image_registry: { mode: "proxy", address: "10.0.0.1", port: 5000, upstream: "https://ghcr.io", host_default: "control" },
  },
};

const SOURCES: ModelSource[] = [
  { name: "huggingface", type: "hf_hub", endpoint: "https://huggingface.co", token_secret: "" },
];

/** Shows where the router is, so a test can see a hash rewritten. */
function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname + location.hash}</p>;
}

function renderPage(entry = "/settings") {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route
          path="/settings"
          element={
            <>
              <SettingsPage />
              <Where />
              <Link to="/elsewhere">Elsewhere</Link>
            </>
          }
        />
        <Route path="/elsewhere" element={<p>Elsewhere page</p>} />
        <Route path="/engines" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

/** Open one section. The page remembers the last per browser, so a test that
 *  needs one says so rather than assuming the default. */
async function openSection(name: RegExp | string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("tab", { name }));
}

const saveButton = () => screen.getByRole("button", { name: /save settings/i });
const noSaveBar = () => expect(screen.queryByTestId("settings-save-bar")).toBeNull();
const rowOf = (id: string) => document.querySelector<HTMLElement>(`[data-row="${id}"]`)!;

async function openAdvanced(section = /^Runs/) {
  await openSection(section);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /^Advanced/ }));
}

function seedApi() {
  vi.clearAllMocks();
  vi.mocked(useConfig).mockReset();
  localStorage.clear();
  vi.mocked(fetchSettings).mockResolvedValue(SETTINGS);
  vi.mocked(fetchNodes).mockResolvedValue([]);
  vi.mocked(fetchSecrets).mockResolvedValue({ hf_token: "" });
  vi.mocked(saveSecrets).mockResolvedValue({ hf_token: "" });
  vi.mocked(updateSettings).mockResolvedValue(SETTINGS);
  vi.mocked(fetchModelSources).mockResolvedValue(SOURCES);
  vi.mocked(saveModelSources).mockResolvedValue(SOURCES);
  vi.mocked(fetchOciRegistries).mockResolvedValue([]);
  vi.mocked(fetchOciAutoUpdateSettings).mockResolvedValue({ enabled: false, overwrite_local: false });
  vi.mocked(refreshEngines).mockResolvedValue({ refreshed: true, engines: 2, indexes: [] });
  vi.mocked(fetchEngines).mockResolvedValue({ default_engine: "vllm", engines: [] });
  vi.mocked(fetchMcpTools).mockResolvedValue([]);
  vi.mocked(fetchMcpGrants).mockResolvedValue({ enabled: true, grants: [] });
}

// ── The sections ────────────────────────────────────────────────────────────

describe("SettingsPage sections", () => {
  beforeEach(seedApi);

  it("offers five sections, and opens on General showing only its rows", async () => {
    renderPage();

    const tabs = await screen.findAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(["General", "Runs", "Nodes", "Access", "About"]);
    expect(await screen.findByText("Colour theme")).toBeInTheDocument();
    expect(screen.queryByText("Port range")).toBeNull();
  });

  it("switches to the section that was clicked, and writes it into the address", async () => {
    renderPage();
    await openSection("Runs");

    expect(await screen.findByText("Port range")).toBeInTheDocument();
    expect(screen.queryByText("Colour theme")).toBeNull();
    expect(screen.getByTestId("where")).toHaveTextContent("/settings#runs");
  });

  it("comes back to the section the operator was last on", async () => {
    const { unmount } = renderPage();
    await openSection("Nodes");
    await screen.findByText("Update agents automatically");
    unmount();

    renderPage();

    expect(await screen.findByText("Update agents automatically")).toBeInTheDocument();
  });

  it("opens the section the hash names, over the remembered one", async () => {
    localStorage.setItem("spark-pulse:settings-tab", "nodes");

    renderPage("/settings#about");

    expect(await screen.findByText("Configuration file")).toBeInTheDocument();
  });

  it("ignores a hash that names nothing", async () => {
    renderPage("/settings#nothing-is-called-this");

    expect(await screen.findByText("Colour theme")).toBeInTheDocument();
  });

  /** Every address that named one of the old eight tabs still arrives
   *  somewhere true, and the hash is rewritten so a copied link keeps working. */
  it.each([
    ["deployment", "runs", "Port range"],
    ["containers", "runs", "Port range"],
    ["memory", "runs", "Check memory before a start"],
    ["features", "general", "Benchmarks"],
    ["mcp", "access", "claude mcp add"],
    ["preferences", "general", "Colour theme"],
    ["secrets", "general", "Hugging Face token"],
    ["environment", "about", "Configuration file"],
  ])("sends the old #%s to %s", async (old, now, text) => {
    renderPage(`/settings#${old}`);

    expect((await screen.findAllByText(new RegExp(text)))[0]).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent(`/settings#${now}`));
  });

  it("sends the old #library to the engines' sources", async () => {
    renderPage("/settings#library");

    await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/engines#sources"));
  });

  it("still renders, and still switches, when the browser refuses to remember anything", async () => {
    const get = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("site data is blocked");
    });
    const put = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("site data is blocked");
    });
    try {
      renderPage();
      expect(await screen.findByText("Colour theme")).toBeInTheDocument();
      await openSection("Runs");
      expect(await screen.findByText("Port range")).toBeInTheDocument();
    } finally {
      get.mockRestore();
      put.mockRestore();
    }
  });

  it("keeps the sections in a navigation landmark, as one tab list that moves with the arrow keys", async () => {
    const user = userEvent.setup();
    renderPage();
    const nav = await screen.findByRole("navigation", { name: "Settings" });
    const general = within(nav).getByRole("tab", { name: "General" });

    general.focus();
    await user.keyboard("{ArrowRight}");

    expect(within(nav).getByRole("tab", { name: "Runs" })).toHaveAttribute("aria-selected", "true");
  });
});

// ── The rows ────────────────────────────────────────────────────────────────

describe("SettingsPage Runs", () => {
  beforeEach(seedApi);

  it("shows the always-shown rows and keeps the container limits behind Advanced", async () => {
    renderPage("/settings#runs");

    for (const name of [
      "Port range",
      "Start timeout",
      "Check memory before a start",
      "Tidy memory before a start",
      "Also tidy when another model is running",
      "Mods that download files",
      "Privileged containers",
      "Memory limit",
    ]) {
      expect(await screen.findByText(name)).toBeInTheDocument();
    }
    // The history's age is kept on General, not here.
    expect(screen.queryByText("Keep history for")).toBeNull();
    expect(screen.queryByText("Process limit")).toBeNull();
    expect(screen.queryByText("Cache directories")).toBeNull();

    await openAdvanced();

    for (const name of [
      "Process limit",
      "Open file limit",
      "Cache directories",
      "Image pull stall timeout",
      "Lazy NCCL communicators",
    ]) {
      expect(screen.getByText(name)).toBeInTheDocument();
    }
  });

  it("reads a duration in minutes where it is whole, with the unit one choice away", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");

    const field = await screen.findByLabelText("Start timeout");
    expect(field).toHaveValue(15);
    const unit = screen.getByLabelText("Unit of Start timeout");
    expect(unit).toHaveValue("minutes");

    await user.selectOptions(unit, "seconds");
    expect(screen.getByLabelText("Start timeout")).toHaveValue(900);
  });

  it("reads a duration that is not whole minutes in seconds", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, deploy_ready_timeout_seconds: 90 });
    renderPage("/settings#runs");

    expect(await screen.findByLabelText("Start timeout")).toHaveValue(90);
    expect(screen.getByLabelText("Unit of Start timeout")).toHaveValue("seconds");
  });

  it("stores a duration typed in minutes as seconds", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");

    fireEvent.change(await screen.findByLabelText("Start timeout"), { target: { value: "20" } });
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ deploy_ready_timeout_seconds: 1200 }));
  });

  it("states each unit beside its input", async () => {
    renderPage("/settings#runs");

    expect(await within(await screen.findByText("Memory limit").then(() => rowOf("memory_limit"))).findByText("GB")).toBeInTheDocument();
    await openSection("General");
    await screen.findByText("Keep history for");
    expect(within(rowOf("retention")).getByText("days")).toBeInTheDocument();
  });

  it("says when a change applies, from what the code does", async () => {
    renderPage("/settings#runs");

    // Said once in the section's heading, not on every row of it.
    expect(await screen.findByText("Changes apply from the next run.")).toBeInTheDocument();
    expect(within(rowOf("ready_timeout")).queryByText(/Applies from the next run\./)).toBeNull();
    await openAdvanced();
    expect(within(rowOf("pull_stall")).getByText(/Applies from the next image pull\./)).toBeInTheDocument();
    // On General, where nothing is said once for the section, the row says it.
    await openSection("General");
    expect(within(await screen.findByText("Keep history for").then(() => rowOf("retention"))).getByText(/Applies at the next clean-up of old runs\./)).toBeInTheDocument();
  });

  it("shows the default only when the value is not the default, and resets one row", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");
    await screen.findByText("Keep history for");
    expect(within(rowOf("retention")).queryByText(/Default:/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Reset Keep history for/ })).toBeNull();

    fireEvent.change(screen.getByLabelText("Keep history for"), { target: { value: "30" } });
    expect(within(rowOf("retention")).getByText(/Default: 7 days/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Reset Keep history for to its default" }));

    expect(screen.getByLabelText("Keep history for")).toHaveValue(7);
    // Back to what was loaded: nothing to save.
    noSaveBar();
  });

  it("resets a row whose saved value is not the default, and then saves the default", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, job_retention_days: 30 });
    renderPage("/settings#general");

    await user.click(await screen.findByRole("button", { name: "Reset Keep history for to its default" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ job_retention_days: 7 }));
  });

  it("resets a duration to its default in the words it is read in", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, deploy_ready_timeout_seconds: 1200 });
    renderPage("/settings#runs");

    expect(await within(await screen.findByText("Start timeout").then(() => rowOf("ready_timeout"))).findByText(/Default: 15 minutes/)).toBeInTheDocument();
  });

  it("resets the port range as a pair", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");

    fireEvent.change(await screen.findByLabelText("Port range start"), { target: { value: "9500" } });
    fireEvent.change(screen.getByLabelText("Port range end"), { target: { value: "9600" } });
    expect(within(rowOf("port_range")).getByText(/Default: 9000–9100/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Reset Port range to its default" }));

    expect(screen.getByLabelText("Port range start")).toHaveValue(9000);
    expect(screen.getByLabelText("Port range end")).toHaveValue(9100);
  });

  it("writes the port range under its two keys", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");

    fireEvent.change(await screen.findByLabelText("Port range start"), { target: { value: "9500" } });
    fireEvent.change(screen.getByLabelText("Port range end"), { target: { value: "9600" } });
    await user.click(saveButton());

    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({ default_port_range_start: 9500, default_port_range_end: 9600 }),
    );
  });

  it("shows the memory wait only while the check is on", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    expect(await screen.findByLabelText("Longest wait for memory")).toHaveValue(90);

    await user.click(screen.getByRole("switch", { name: "Check memory before a start" }));
    expect(screen.queryByLabelText("Longest wait for memory")).toBeNull();

    await user.click(screen.getByRole("switch", { name: "Check memory before a start" }));
    expect(screen.getByLabelText("Longest wait for memory")).toBeInTheDocument();
  });

  it("saves the memory check, its wait and compaction under the memory block", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");

    fireEvent.change(await screen.findByLabelText("Longest wait for memory"), { target: { value: "120" } });
    await user.click(screen.getByRole("switch", { name: "Tidy memory before a start" }));
    await user.click(saveButton());

    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({
        memory: { launch_wait_seconds: 120, compact_before_launch: true },
      }),
    );
  });

  it("holds a half-typed number back and clamps it when the field is left", async () => {
    renderPage("/settings#runs");
    const wait = await screen.findByLabelText("Longest wait for memory");

    fireEvent.change(wait, { target: { value: "99999" } });
    // Out of range: the form still holds what it had.
    noSaveBar();
    fireEvent.blur(wait);

    expect(screen.getByLabelText("Longest wait for memory")).toHaveValue(3600);
    expect(screen.getByTestId("settings-save-bar")).toBeInTheDocument();
  });

  it("puts a number left empty back to what it was", async () => {
    renderPage("/settings#runs");
    const wait = await screen.findByLabelText("Longest wait for memory");

    fireEvent.change(wait, { target: { value: "" } });
    fireEvent.blur(wait);

    expect(screen.getByLabelText("Longest wait for memory")).toHaveValue(90);
    noSaveBar();
  });

  it("writes each container limit under the docker block, and an emptied limit as no limit", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await openAdvanced();

    fireEvent.change(screen.getByLabelText("Memory limit"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Process limit"), { target: { value: "8192" } });
    fireEvent.change(screen.getByLabelText("Open file limit"), { target: { value: "2048" } });
    await user.click(screen.getByRole("switch", { name: "Privileged containers" }));
    await user.click(saveButton());

    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({
        docker: expect.objectContaining({
          memory_limit_gb: null,
          pids_limit: 8192,
          nofile_limit: 2048,
          privileged: false,
        }),
      }),
    );
  });

  it("says no limit where there is none", async () => {
    renderPage("/settings#runs");

    expect(await screen.findByLabelText("Memory limit")).toHaveAttribute("placeholder", "no limit");
  });

  it("counts, on the closed fold, the rows that are not at their default", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, docker: { ...SETTINGS.docker!, pids_limit: 8192 } });
    renderPage("/settings#runs");

    expect(await screen.findByRole("button", { name: /^Advanced/ })).toHaveTextContent("1 changed");
  });

  it("edits the cache directories one per line, and keeps the blank line being typed", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await openAdvanced();
    const box = screen.getByLabelText("Cache directories");

    await user.click(box);
    await user.type(box, "{Enter}~/.cache/mine");

    expect(box).toHaveValue("~/.cache/vllm\n~/.triton\n~/.cache/mine");
    await user.click(saveButton());
    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({
        docker: expect.objectContaining({ cache_dirs: ["~/.cache/vllm", "~/.triton", "~/.cache/mine"] }),
      }),
    );
  });

  /** The check reads run.sh for three commands. A page that said it blocked
   *  network access would promise what it does not do. */
  it("says what the mods' network check looks at, and does not promise to block access", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    const row = within((await screen.findByText("Mods that download files")).closest("[data-row]") as HTMLElement);

    expect(row.getByText(/curl, wget and pip/)).toBeInTheDocument();
    expect(row.getByText(/does not stop a mod that downloads another way/)).toBeInTheDocument();
    await user.click(row.getByRole("radio", { name: "Refuse" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ mod: { network_policy: "deny" } }));
  });

  it("no longer offers the cluster switch, the runtime, the worker threads or the entrypoint", async () => {
    renderPage();
    for (const hash of ["general", "runs", "nodes", "access", "about"]) {
      await openSection(new RegExp(`^${hash}`, "i"));
      await screen.findByRole("tab", { selected: true });
    }
    const page = document.body.textContent ?? "";
    expect(page).not.toMatch(/Force cluster mode/);
    expect(page).not.toMatch(/Worker threads/);
    expect(page).not.toMatch(/Keep the image entrypoint/);
    expect(screen.queryByText("Runtime")).toBeNull();
  });
});

describe("SettingsPage Nodes", () => {
  beforeEach(seedApi);

  it("shows the always-shown rows, with the stall threshold under Advanced", async () => {
    const user = userEvent.setup();
    renderPage("/settings#nodes");

    for (const name of ["Update agents automatically", "Health check interval", "Memory guard", "Clean-up checks"]) {
      expect(await screen.findByText(name)).toBeInTheDocument();
    }
    expect(screen.queryByText("Stall event threshold")).toBeNull();
    await user.click(screen.getByRole("button", { name: /^Advanced/ }));
    expect(screen.getByText("Stall event threshold")).toBeInTheDocument();
  });

  it("clamps the stall threshold when the field is left, and takes a complete one at once", async () => {
    renderPage("/settings#nodes");
    await openAdvanced(/^Nodes/);
    const field = screen.getByLabelText("Stall event threshold");

    fireEvent.change(field, { target: { value: "750" } });
    expect(screen.getByTestId("settings-save-bar")).toBeInTheDocument();
    fireEvent.change(field, { target: { value: "5" } });
    fireEvent.blur(field);

    expect(screen.getByLabelText("Stall event threshold")).toHaveValue(100);
  });

  it("saves the agent auto-update switch", async () => {
    const user = userEvent.setup();
    renderPage("/settings#nodes");

    await user.click(await screen.findByRole("switch", { name: "Update agents automatically" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ agent_auto_update: false }));
  });

  it("edits the health check interval, reads it in minutes, and takes 0 as off", async () => {
    const user = userEvent.setup();
    renderPage("/settings#nodes");
    const field = await screen.findByLabelText("Health check interval");
    expect(field).toHaveValue(10);

    // 30 seconds is neither off nor a minute: it waits for the field to be left.
    await user.selectOptions(screen.getByLabelText("Unit of Health check interval"), "seconds");
    fireEvent.change(screen.getByLabelText("Health check interval"), { target: { value: "30" } });
    noSaveBar();
    fireEvent.blur(screen.getByLabelText("Health check interval"));
    expect(screen.getByLabelText("Health check interval")).toHaveValue(60);

    fireEvent.change(screen.getByLabelText("Health check interval"), { target: { value: "0" } });
    await user.click(saveButton());
    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ doctor: { sweep_interval_seconds: 0 } }));
  });

  it("turns the memory guard off and saves only that", async () => {
    const user = userEvent.setup();
    renderPage("/settings#nodes");
    const group = await screen.findByRole("radiogroup", { name: "Memory guard" });

    expect(within(group).getAllByRole("radio").map((o) => o.parentElement?.textContent)).toEqual(["Off", "Warn", "Stop the run"]);
    expect(within(group).getByRole("radio", { name: "Warn" })).toBeChecked();
    await user.click(within(group).getByRole("radio", { name: "Off" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ memory: { guard: "off" } }));
  });

  it("lists the node clean-ups, each off until chosen, and saves them in catalogue order", async () => {
    const user = userEvent.setup();
    renderPage("/settings#nodes");

    await user.click(await screen.findByRole("switch", { name: "Snap daemon" }));
    await user.click(screen.getByRole("switch", { name: "Bluetooth" }));
    await user.click(saveButton());

    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({ memory: expect.objectContaining({ node_tuning: ["bluetooth", "snapd"] }) }),
    );
  });

  /** It used to sit on Memory and also switched on the experimental NCCL
   *  option, which nobody asked for by wanting the desktop session checked. */
  it("Enable all turns on every clean-up and nothing else", async () => {
    const user = userEvent.setup();
    renderPage("/settings#nodes");

    await user.click(await screen.findByRole("button", { name: "Enable all" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    const memory = (vi.mocked(updateSettings).mock.calls[0][0] as { memory: Record<string, unknown> }).memory;
    expect(Object.keys(memory)).toEqual(["node_tuning"]);
    expect((memory.node_tuning as string[]).length).toBe(9);
  });

  it("turns every clean-up off again", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, memory: { ...SETTINGS.memory!, node_tuning: ["desktop"] } });
    renderPage("/settings#nodes");

    await user.click(await screen.findByRole("button", { name: "Turn all off" }));

    expect(screen.getByRole("switch", { name: "Desktop session" })).toHaveAttribute("aria-checked", "false");
  });

  it("marks a switch the environment fixes, names the variable, and will not edit it", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      agent_auto_update: false,
      env_fixed: { agent_auto_update: "SPARK_PULSE_AGENT_AUTO_UPDATE" },
    });
    renderPage("/settings#nodes");

    expect(await screen.findByText(/Fixed by SPARK_PULSE_AGENT_AUTO_UPDATE in this process's environment/)).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Update agents automatically" })).toBeDisabled();
    // Nor does it offer a default to go back to: the environment decides.
    expect(screen.queryByRole("button", { name: /Reset Update agents/ })).toBeNull();
  });
});

describe("SettingsPage General", () => {
  beforeEach(seedApi);

  it("says that the theme and the language belong to this browser", async () => {
    renderPage();

    expect(await screen.findByRole("heading", { name: "This browser" })).toBeInTheDocument();
    expect(screen.getByText(/not sent to the control plane/)).toBeInTheDocument();
  });

  it("applies the theme choice, remembers it and sends nothing to the server", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("radio", { name: /Dark/ }));

    expect(screen.getByRole("radio", { name: /Dark/ })).toBeChecked();
    expect(localStorage.getItem("spark-pulse-theme")).toBe("dark");
    expect(updateSettings).not.toHaveBeenCalled();
    noSaveBar();
  });

  it("offers each language in its own name, and marks the one in use", async () => {
    renderPage();

    const select = await screen.findByLabelText("Language");
    expect(select).toHaveValue("en");
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual(expect.arrayContaining(["English", "Français"]));
  });

  it("says so when the language chosen cannot be loaded", async () => {
    const original = LOADERS.fr;
    LOADERS.fr = () => Promise.reject(new Error("404"));
    try {
      const user = userEvent.setup();
      render(
        <I18nProvider>
          <MemoryRouter initialEntries={["/settings"]}>
            <SettingsPage />
          </MemoryRouter>
        </I18nProvider>,
      );
      await user.selectOptions(await screen.findByLabelText("Language"), "fr");
      expect(await screen.findByText("The language could not be loaded, so nothing changed.")).toBeInTheDocument();
      expect(screen.getByLabelText("Language")).toHaveValue("en");
    } finally {
      LOADERS.fr = original;
    }
  });

  it("carries the benchmarks switch into the saved form, and says it applies at once", async () => {
    const user = userEvent.setup();
    renderPage();

    // Applying at once is what a save does, so the row says nothing about when.
    expect(within(await screen.findByText("Benchmarks").then(() => rowOf("benchmarking"))).queryByText(/Applies/)).toBeNull();
    await user.click(screen.getByRole("switch", { name: "Benchmarks" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ benchmarking_enabled: true }));
  });

  it("turns the Playground on", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("switch", { name: "Playground" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ playground_enabled: true }));
  });

  // A row in the table that no section draws is a setting nobody can reach,
  // and nothing else notices: the search even counts it.
  it.each(["general", "runs", "nodes"] as const)("draws every editable row of %s", async (section) => {
    renderPage(`/settings#${section}`);
    const user = userEvent.setup();
    await waitFor(() => expect(document.querySelector("[data-row]")).not.toBeNull());
    const advanced = screen.queryByRole("button", { name: /^Advanced/ });
    if (advanced) await user.click(advanced);

    const editable = ROWS.filter((r) => r.section === section && r.kind !== "custom" && r.kind !== "fact").map((r) => r.id);
    expect(editable.length).toBeGreaterThan(0);
    expect(editable.filter((id) => !rowOf(id))).toEqual([]);
  });

  it("has editable rows in no other section", () => {
    const sections = new Set(ROWS.filter((r) => r.kind !== "custom" && r.kind !== "fact").map((r) => r.section));
    expect([...sections].sort()).toEqual(["general", "nodes", "runs"]);
  });
});

describe("SettingsPage Hugging Face token", () => {
  beforeEach(() => {
    seedApi();
    vi.mocked(saveSecrets).mockResolvedValue({ hf_token: "••••cdef" });
    vi.mocked(deleteSecret).mockResolvedValue(undefined);
  });

  it("says what it is for and that none is set", async () => {
    renderPage();

    expect(await screen.findByText(/download gated or private models/)).toBeInTheDocument();
    expect(screen.getByText("Not set.")).toBeInTheDocument();
  });

  it("will not save an empty token, and clears the field once one is stored", async () => {
    const user = userEvent.setup();
    renderPage();
    const field = await screen.findByPlaceholderText("hf_…");
    // Nothing typed, nothing to save: the bar is not there.
    noSaveBar();

    await user.type(field, "hf_abcdef");
    await user.click(await screen.findByRole("button", { name: /save settings/i }));

    await waitFor(() => expect(saveSecrets).toHaveBeenCalledWith({ hf_token: "hf_abcdef" }));
    await waitFor(() => expect(field).toHaveValue(""));
  });

  it("hides the token by default and reveals it only on request", async () => {
    const user = userEvent.setup();
    renderPage();

    const field = await screen.findByPlaceholderText("hf_…");
    expect(field).toHaveAttribute("type", "password");
    await user.click(screen.getByRole("button", { name: "Show token" }));
    expect(field).toHaveAttribute("type", "text");
  });

  it("shows only the tail of a stored token, and offers to replace and to remove it", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSecrets).mockResolvedValue({ hf_token: "••••••••wxyz" });
    renderPage();

    expect(await screen.findByText("Active ···wxyz")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Enter new token to replace…")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear token" }));
    await waitFor(() => expect(deleteSecret).toHaveBeenCalledWith("hf_token"));
  });

  it("says why a token could not be stored, or cleared", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSecrets).mockResolvedValue({ hf_token: "••••••••wxyz" });
    vi.mocked(saveSecrets).mockRejectedValue(new Error("API 500: secrets file is read-only"));
    vi.mocked(deleteSecret).mockRejectedValue(new Error("API 500: cannot remove"));
    renderPage();
    await screen.findByText("Active ···wxyz");

    await user.type(screen.getByPlaceholderText("Enter new token to replace…"), "hf_abcdef");
    await user.click(await screen.findByRole("button", { name: /save settings/i }));
    expect(await screen.findByText("API 500: secrets file is read-only")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear token" }));
    expect(await screen.findByText("API 500: cannot remove")).toBeInTheDocument();
  });
});

describe("SettingsPage Access", () => {
  beforeEach(seedApi);

  /** Sign-in off is a fact, not an alarm: the owner keeps it off on purpose. */
  it("says sign-in is off as a plain fact, with a link to how it works and nothing to switch", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      environment: { ...SETTINGS.environment!, auth_enabled: false },
    });
    renderPage("/settings#access");

    const row = within(await screen.findByText("Sign-in").then(() => rowOf("sign_in")));
    expect(row.getByText("Off")).toBeInTheDocument();
    expect(row.getByText(/Sign-in is off: anyone who can reach this address can use it/)).toBeInTheDocument();
    expect(row.getByRole("link", { name: "How sign-in works" })).toHaveAttribute(
      "href",
      "https://spark-pulse.kharkevich.com/docs/authentication/",
    );
    expect(row.queryByRole("switch")).toBeNull();
    expect(row.queryByRole("alert")).toBeNull();
    expect(row.getByText("Off").className).not.toMatch(/warn|bad/);
  });

  it("says sign-in is on, with the identity provider", async () => {
    renderPage("/settings#access");

    const row = within(await screen.findByText("Sign-in").then(() => rowOf("sign_in")));
    expect(row.getByText("On")).toBeInTheDocument();
    expect(row.getByText("https://id.acme.test")).toBeInTheDocument();
  });

  it("reports the external address and the allowed origins", async () => {
    renderPage("/settings#access");

    expect(await screen.findByText("https://pulse.acme.test")).toBeInTheDocument();
    expect(screen.getByText("http://localhost:8100")).toBeInTheDocument();
  });

  it("says when no external address is pinned", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      environment: { ...SETTINGS.environment!, external_url: "" },
    });
    renderPage("/settings#access");

    expect(await screen.findByText("not pinned")).toBeInTheDocument();
  });

  it("gives the MCP endpoint with a copy button, and the client command", async () => {
    const user = userEvent.setup();
    const write = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText: write }, configurable: true });
    renderPage("/settings#access");

    expect(await screen.findByText("http://localhost:8100/mcp")).toBeInTheDocument();
    expect(screen.getByText(/claude mcp add --transport http spark-pulse http:\/\/localhost:8100\/mcp/)).toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: "Copy" })[0]);
    await waitFor(() => expect(write).toHaveBeenCalledWith("http://localhost:8100/mcp"));
  });

  /** jsdom serves this suite from port 3000 and the backend says 8100, so the
   *  page is looking at the dev server, where the browser's own origin has no
   *  MCP on it. */
  it("points at the backend's port, not the browser's, and says why", async () => {
    renderPage("/settings#access");

    expect(await screen.findByText(/Vite dev server on port 3000/)).toBeInTheDocument();
  });

  it("says a client signs in through OAuth when sign-in is on, and lists the connected clients", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, webui_port: 3000 });
    vi.mocked(fetchMcpGrants).mockResolvedValue({
      grants: [{ client_id: "c1", client_name: "Claude Code", subject: "s", user: "alex", renewed_at: 1_700_000_000 }],
    } as never);
    renderPage("/settings#access");

    expect(await screen.findByText("Clients sign in through OAuth.")).toBeInTheDocument();
    expect(await screen.findByText("Claude Code")).toBeInTheDocument();
    expect(screen.getByText(/alex · access last renewed/)).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Disconnect" }));
    const dialog = await screen.findByRole("dialog", { name: "Disconnect this client" });
    expect(dialog).toHaveTextContent("Claude Code loses its access as alex at once.");
    expect(revokeMcpGrant).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(revokeMcpGrant).toHaveBeenCalledWith("c1", "s"));
  });

  it("disconnects nobody when the question is declined", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, webui_port: 3000 });
    vi.mocked(fetchMcpGrants).mockResolvedValue({
      grants: [{ client_id: "c1", client_name: "", subject: "s", user: "alex", renewed_at: 1_700_000_000 }],
    } as never);
    renderPage("/settings#access");

    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Disconnect" }));
    const dialog = await screen.findByRole("dialog", { name: "Disconnect this client" });
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(revokeMcpGrant).not.toHaveBeenCalled();
  });

  it("says the endpoint is open while sign-in is off", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      webui_port: 3000,
      environment: { ...SETTINGS.environment!, auth_enabled: false },
    });
    renderPage("/settings#access");

    expect(await screen.findByText("Open while sign-in is off.")).toBeInTheDocument();
  });

  it("says MCP is not mounted, with how to turn it on, instead of an endpoint that answers 404", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      environment: { ...SETTINGS.environment!, mcp_enabled: false },
    });
    renderPage("/settings#access");

    expect(await screen.findByText(/Nothing is listening at \/mcp/)).toBeInTheDocument();
    expect(screen.getByText(/SPARK_PULSE_MCP_ENABLED=true/)).toBeInTheDocument();
    expect(screen.queryByText("http://localhost:8100/mcp")).toBeNull();
  });

  /** A hundred and twenty names in a column were most of the old page. */
  it("counts the tools, keeps them folded, and filters them once opened", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchMcpTools).mockResolvedValue([
      { name: "list_recipes", description: "List all deployment recipes" },
      { name: "get_memory", description: "Read memory", annotations: { readOnlyHint: true } },
    ]);
    renderPage("/settings#access");

    const fold = await screen.findByRole("button", { name: "2 tools" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("list_recipes")).toBeNull();

    await user.click(fold);
    expect(await screen.findByText("list_recipes")).toBeInTheDocument();
    expect(screen.getByText("read-only")).toBeInTheDocument();

    await user.type(screen.getByRole("searchbox", { name: "Filter tools" }), "memory");
    expect(screen.queryByText("list_recipes")).toBeNull();
    expect(screen.getByText("get_memory")).toBeInTheDocument();

    await user.type(screen.getByRole("searchbox", { name: "Filter tools" }), "zzz");
    expect(screen.getByText("No tool matches.")).toBeInTheDocument();
  });

  it("says the tool list could not be read rather than showing an empty one", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchMcpTools).mockRejectedValue(new Error("503"));
    renderPage("/settings#access");

    await user.click(await screen.findByRole("button", { name: /tools/ }));

    expect(await screen.findByText("Could not read the tool list from http://localhost:8100/mcp.")).toBeInTheDocument();
  });

  it("lists the connection snippets for other clients behind a fold", async () => {
    const user = userEvent.setup();
    renderPage("/settings#access");

    await user.click(await screen.findByRole("button", { name: "Other clients" }));

    expect(screen.getByText("mcp.json")).toBeInTheDocument();
    expect(screen.getByText("claude_desktop_config.json", { selector: "span" })).toBeInTheDocument();
  });
});

describe("SettingsPage About", () => {
  beforeEach(seedApi);

  it("reports the version, the database, the configuration file and the control agent", async () => {
    renderPage("/settings#about");

    expect(await screen.findByText("2.99.0")).toBeInTheDocument();
    expect(screen.getByText("postgresql+psycopg://db.internal/spark_pulse")).toBeInTheDocument();
    expect(screen.getByText("~/.config/spark-pulse/settings.json")).toBeInTheDocument();
    expect(within(rowOf("control_agent")).getByText("no")).toBeInTheDocument();
    expect(screen.getByText("8100")).toBeInTheDocument();
  });

  it("names the variable that fixes a value, and lists them", async () => {
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      env_managed: ["webui_port"],
      environment: {
        ...SETTINGS.environment!,
        environment_decides: { webui_port: "WEBUI_PORT", control_agent: "SPARK_PULSE_CONTROL_AGENT" },
      },
    });
    renderPage("/settings#about");

    expect(await screen.findByText(/Fixed by WEBUI_PORT/)).toBeInTheDocument();
    expect(screen.getByText(/Fixed by SPARK_PULSE_CONTROL_AGENT/)).toBeInTheDocument();
    const list = within(rowOf("environment"));
    expect(list.getByText("WEBUI_PORT")).toBeInTheDocument();
    expect(list.getByText("SPARK_PULSE_CONTROL_AGENT")).toBeInTheDocument();
  });

  it("lists no variables when the environment fixes nothing", async () => {
    renderPage("/settings#about");
    await screen.findByText("2.99.0");

    expect(rowOf("environment")).toBeNull();
  });

  it("offers nothing to edit", async () => {
    renderPage("/settings#about");
    await screen.findByText("2.99.0");

    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
    expect(screen.queryAllByRole("searchbox")).toHaveLength(1); // the search box
    expect(screen.queryAllByRole("switch")).toHaveLength(0);
    expect(screen.queryByRole("combobox")).toBeNull();
  });
});

// ── Search ──────────────────────────────────────────────────────────────────

describe("SettingsPage search", () => {
  beforeEach(seedApi);

  it("finds a setting in another section, under that section's name", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "curl");

    expect(await screen.findByText("Mods that download files")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Runs" })).toBeInTheDocument();
    expect(screen.queryByText("Colour theme")).toBeNull();
  });

  it("looks inside Advanced and opens it by itself", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "file descriptors");

    expect(await screen.findByLabelText("Open file limit")).toBeInTheDocument();
    expect(screen.queryByText("Memory limit")).toBeNull();
  });

  it("finds a setting by what it does, across sections", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "memory");

    expect(await screen.findByText("Memory guard")).toBeInTheDocument();
    expect(screen.getByText("Check memory before a start")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Nodes" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Runs" })).toBeInTheDocument();
    expect(screen.queryByText("Update agents automatically")).toBeNull();
  });

  it("finds a clean-up by its own name inside the group", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "bluetooth");

    expect(await screen.findByRole("switch", { name: "Bluetooth" })).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "Snap daemon" })).toBeNull();
  });

  it("finds the MCP section", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "claude");

    expect(await screen.findByText("http://localhost:8100/mcp")).toBeInTheDocument();
  });

  it("counts the matches on each section tab", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "timeout");

    const runs = await screen.findByRole("tab", { name: /^Runs/ });
    expect(runs).toHaveTextContent("Runs (2)");
    // A section with no match carries no badge.
    expect(screen.getByRole("tab", { name: "About" })).not.toHaveTextContent("(0)");
  });

  it("says when a change applies on each row of a search result, out of its section", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "start timeout");

    expect(await within(await screen.findByText("Start timeout").then(() => rowOf("ready_timeout"))).findByText(/Applies from the next run\./)).toBeInTheDocument();
  });

  it("says when nothing matches, and returns to the section when cleared", async () => {
    const user = userEvent.setup();
    renderPage();
    const box = await screen.findByRole("searchbox", { name: "Search settings" });

    await user.type(box, "qqqqqq");
    expect(await screen.findByText('No setting matches "qqqqqq".')).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear" }));
    expect(await screen.findByText("Colour theme")).toBeInTheDocument();
  });

  it("keeps an edit made in a search result", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "history");
    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    await user.clear(screen.getByRole("searchbox", { name: "Search settings" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ job_retention_days: 30 }));
  });
});

// ── Saving ──────────────────────────────────────────────────────────────────

describe("SettingsPage saving", () => {
  beforeEach(seedApi);

  it("shows no save bar until something changes", async () => {
    renderPage("/settings#runs");
    await screen.findByText("Port range");

    noSaveBar();
  });

  it("counts the unsaved changes across every section", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");

    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    expect(screen.getByText("1 unsaved change on this page.")).toBeInTheDocument();
    await openSection("Nodes");
    await user.click(await screen.findByRole("switch", { name: "Bluetooth" }));
    await user.click(screen.getByRole("switch", { name: "Snap daemon" }));

    expect(screen.getByText("3 unsaved changes on this page.")).toBeInTheDocument();
  });

  it("saves edits made in a section the operator has since left", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");

    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    await openSection("Nodes");
    await user.click(await screen.findByRole("switch", { name: "Update agents automatically" }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ job_retention_days: 30, agent_auto_update: false }));
  });

  it("confirms where the settings landed", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");

    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    await user.click(saveButton());

    expect(await screen.findByText(/Saved to/)).toBeInTheDocument();
    expect(screen.getByText("~/.config/spark-pulse/settings.json")).toBeInTheDocument();
  });

  it("discards the edits and puts every field back", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");

    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    await user.click(screen.getByRole("button", { name: /discard/i }));

    expect(screen.getByLabelText("Keep history for")).toHaveValue(7);
    noSaveBar();
  });

  it("sends only the keys this page changed, so a change made elsewhere is not undone", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await screen.findByLabelText("Port range start");

    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, job_retention_days: 99 });
    fireEvent.change(screen.getByLabelText("Port range start"), { target: { value: "9500" } });
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateSettings).mock.calls[0][0]).toEqual({ default_port_range_start: 9500 });
  });

  it("does not write over a key somebody else changed, and says which", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await screen.findByLabelText("Port range start");

    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, default_port_range_start: 9300 });
    fireEvent.change(screen.getByLabelText("Port range start"), { target: { value: "9500" } });
    await user.click(saveButton());

    expect(await screen.findByText(/Changed elsewhere since this page loaded: default_port_range_start/)).toBeInTheDocument();
    expect(updateSettings).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Port range start")).toHaveValue(9500);
    await user.click(saveButton());
    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ default_port_range_start: 9500 }));
  });

  it("after a clash, what was not touched follows the server: a second save does not revert it", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await screen.findByLabelText("Port range start");

    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, default_port_range_start: 9300, job_retention_days: 99 });
    fireEvent.change(screen.getByLabelText("Port range start"), { target: { value: "9500" } });
    await user.click(saveButton());
    await screen.findByText(/Changed elsewhere since this page loaded: default_port_range_start/);

    await openSection("General");
    expect(await screen.findByLabelText("Keep history for")).toHaveValue(99);
    await user.click(saveButton());
    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateSettings).mock.calls[0][0]).toEqual({ default_port_range_start: 9500 });
  });

  it("after a clash, Discard puts back what the server holds now", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await screen.findByLabelText("Port range start");

    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, default_port_range_start: 9300, job_retention_days: 99 });
    fireEvent.change(screen.getByLabelText("Port range start"), { target: { value: "9500" } });
    await user.click(saveButton());
    await screen.findByText(/Changed elsewhere/);

    await user.click(screen.getByRole("button", { name: /discard/i }));

    expect(screen.getByLabelText("Port range start")).toHaveValue(9300);
    await openSection("General");
    expect(await screen.findByLabelText("Keep history for")).toHaveValue(99);
    expect(screen.queryByRole("button", { name: /save settings/i })).toBeNull();
  });

  it("saves a typed token with the bar, through a clash, and never sends the masked value", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, hf_token: "••••••••old1" } as never);
    renderPage("/settings#general");

    await user.type(await screen.findByPlaceholderText(/hf_|replace/i), "hf_typed");
    await openSection("Runs");
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, default_port_range_start: 9300, hf_token: "••••••••new2" } as never);
    fireEvent.change(await screen.findByLabelText("Port range start"), { target: { value: "9500" } });
    await user.click(saveButton());
    await screen.findByText(/Changed elsewhere since this page loaded: default_port_range_start/);
    // The typed token went to its own endpoint with the first save.
    expect(saveSecrets).toHaveBeenCalledWith({ hf_token: "hf_typed" });
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    const sent = vi.mocked(updateSettings).mock.calls[0][0] as Record<string, unknown>;
    expect(sent).toEqual({ default_port_range_start: 9500 });
    expect(JSON.stringify(sent)).not.toContain("••");
    expect(saveSecrets).toHaveBeenCalledTimes(1);
  });

  it("says why a save was refused instead of claiming it worked", async () => {
    const user = userEvent.setup();
    vi.mocked(updateSettings).mockRejectedValue(new Error("API 403: settings are read-only"));
    renderPage("/settings#runs");

    fireEvent.change(await screen.findByLabelText("Port range start"), { target: { value: "9500" } });
    await user.click(saveButton());

    expect(await screen.findByText("API 403: settings are read-only")).toBeInTheDocument();
    expect(screen.queryByText(/Saved to/)).toBeNull();
  });

  /** The server names the field it refused by its dotted path. The message
   *  belongs at that field, not in a bar the operator is not looking at. */
  it("shows a refused field's message at that field", async () => {
    const user = userEvent.setup();
    vi.mocked(updateSettings).mockRejectedValue(
      new Error("API 400: memory.launch_wait_seconds must be whole seconds from 0 to 3600"),
    );
    renderPage("/settings#runs");

    fireEvent.change(await screen.findByLabelText("Longest wait for memory"), { target: { value: "100" } });
    await user.click(saveButton());

    const row = within(rowOf("launch_wait"));
    expect(await row.findByText("memory.launch_wait_seconds must be whole seconds from 0 to 3600")).toBeInTheDocument();
    expect(screen.getByText("Not saved: a setting was refused.")).toBeInTheDocument();
    // Editing the field clears its message.
    fireEvent.change(screen.getByLabelText("Longest wait for memory"), { target: { value: "110" } });
    expect(row.queryByText(/must be whole seconds/)).toBeNull();
  });

  it("takes the operator to the section of a refused field, and opens Advanced for it", async () => {
    const user = userEvent.setup();
    vi.mocked(updateSettings).mockRejectedValue(new Error("API 400: docker.pids_limit must be at least 64"));
    renderPage("/settings#runs");
    await openAdvanced();
    fireEvent.change(screen.getByLabelText("Process limit"), { target: { value: "8192" } });
    await openSection("General");
    await user.click(saveButton());

    expect(await within(
        await waitFor(() => {
          const row = rowOf("pids");
          if (!row) throw new Error("the row is not drawn yet");
          return row;
        }),
      ).findByText("docker.pids_limit must be at least 64")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Runs/ })).toHaveAttribute("aria-selected", "true");
  });

  it("shows the whole message in the bar when it names no field of this page", async () => {
    const user = userEvent.setup();
    vi.mocked(updateSettings).mockRejectedValue(new Error("API 400: something else was wrong"));
    renderPage("/settings#general");

    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    await user.click(saveButton());

    expect(await screen.findByText("API 400: something else was wrong")).toBeInTheDocument();
  });

  it("cancels its \"Saved\" timer when the page is left", async () => {
    const user = userEvent.setup();
    const { unmount } = renderPage("/settings#runs");
    fireEvent.change(await screen.findByLabelText("Port range start"), { target: { value: "9500" } });
    const set = vi.spyOn(globalThis, "setTimeout");
    const clear = vi.spyOn(globalThis, "clearTimeout");
    try {
      await user.click(saveButton());
      await screen.findByText(/Saved to/);
      const at = set.mock.calls.findIndex(([, ms]) => ms === 3000);
      expect(at).toBeGreaterThanOrEqual(0);
      unmount();
      expect(clear).toHaveBeenCalledWith(set.mock.results[at].value);
    } finally {
      set.mockRestore();
      clear.mockRestore();
    }
  });
});

describe("SettingsPage leaving with unsaved changes", () => {
  beforeEach(seedApi);

  it("asks before following a link away, and stays when told to", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");
    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });

    await user.click(screen.getByRole("link", { name: "Elsewhere" }));

    expect(await screen.findByText("Leave without saving?")).toBeInTheDocument();
    expect(screen.getByText("1 change on this page is not saved and will be lost.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("Elsewhere page")).toBeNull();
    expect(screen.getByLabelText("Keep history for")).toHaveValue(30);
  });

  it("leaves when told to", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");
    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });

    await user.click(screen.getByRole("link", { name: "Elsewhere" }));
    await user.click(await screen.findByRole("button", { name: "Leave" }));

    expect(await screen.findByText("Elsewhere page")).toBeInTheDocument();
  });

  it("does not ask when nothing has changed", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await screen.findByText("Port range");

    await user.click(screen.getByRole("link", { name: "Elsewhere" }));

    expect(await screen.findByText("Elsewhere page")).toBeInTheDocument();
  });

  it("asks the browser before the tab is closed, only while there is something to lose", async () => {
    renderPage("/settings#general");
    await screen.findByText("Keep history for");

    const clean = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(clean);
    expect(clean.defaultPrevented).toBe(false);

    fireEvent.change(screen.getByLabelText("Keep history for"), { target: { value: "30" } });
    const dirty = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(dirty);
    expect(dirty.defaultPrevented).toBe(true);
  });

  it("does not ask for a click that opens a new tab or an address outside the app", async () => {
    renderPage("/settings#general");
    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });

    const outside = document.createElement("a");
    outside.href = "https://example.com/";
    document.body.appendChild(outside);
    fireEvent.click(outside);
    const blank = document.createElement("a");
    blank.href = "/elsewhere";
    blank.target = "_blank";
    document.body.appendChild(blank);
    fireEvent.click(blank);
    fireEvent.click(screen.getByText("Keep history for"));

    expect(screen.queryByText("Leave without saving?")).toBeNull();
  });
});

// ── The states before settings arrive ───────────────────────────────────────

describe("SettingsPage loading", () => {
  beforeEach(seedApi);

  it("shows nothing but a spinner until the settings arrive", () => {
    vi.mocked(fetchSettings).mockReturnValue(new Promise(() => {}));
    renderPage();

    expect(screen.queryByRole("heading", { name: "Settings" })).toBeNull();
  });

  it("surfaces a failed load in place of the whole form", async () => {
    vi.mocked(fetchSettings).mockRejectedValue(new Error("API 500: settings.json is corrupt"));
    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not read the settings: API 500: settings.json is corrupt");
    expect(screen.queryByRole("heading", { name: "Settings" })).toBeNull();
  });
});

describe("SettingsPage what a save sends", () => {
  beforeEach(seedApi);

  const sentOf = () => vi.mocked(updateSettings).mock.calls[0][0] as Record<string, unknown>;

  it("sends only the changed leaf of a nested block, never the rest of it", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      docker: { ...SETTINGS.docker!, cap_add: ["SYS_NICE"], devices: ["/dev/infiniband"] },
    } as never);
    renderPage("/settings#runs");
    await user.click(await screen.findByRole("button", { name: /^Advanced/ }));

    fireEvent.change(await screen.findByLabelText("Process limit"), { target: { value: "8192" } });
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(sentOf()).toEqual({ docker: { pids_limit: 8192 } });
  });

  it("asks for a key to be removed, not written down, when a row goes back to its default", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, docker: { ...SETTINGS.docker!, memory_limit_gb: 96 } });
    renderPage("/settings#runs");
    await user.click(await screen.findByRole("button", { name: /^Advanced/ }));

    await user.click(await screen.findByRole("button", { name: /Reset Memory limit/i }));
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(sentOf()).toEqual({ unset: ["docker.memory_limit_gb"] });
  });

  it("keeps null as a value: an emptied limit is written as no limit", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await user.click(await screen.findByRole("button", { name: /^Advanced/ }));

    fireEvent.change(await screen.findByLabelText("Memory limit"), { target: { value: "" } });
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(sentOf()).toEqual({ docker: { memory_limit_gb: null } });
  });

  it("accepts 0 for the image pull stall: it turns the timeout off", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await user.click(await screen.findByRole("button", { name: /^Advanced/ }));

    const field = await screen.findByLabelText("Image pull stall timeout");
    fireEvent.change(field, { target: { value: "0" } });
    fireEvent.blur(field);
    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(sentOf()).toEqual({ docker_pull_stall_timeout_seconds: 0 });
  });

  it("is not a clash when someone else changed another leaf of the same block", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await user.click(await screen.findByRole("button", { name: /^Advanced/ }));
    fireEvent.change(await screen.findByLabelText("Process limit"), { target: { value: "8192" } });
    // Meanwhile the server's open file limit moved: same block, a different leaf.
    vi.mocked(fetchSettings).mockResolvedValue({ ...SETTINGS, docker: { ...SETTINGS.docker!, nofile_limit: 2048 } });

    await user.click(saveButton());

    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    expect(sentOf()).toEqual({ docker: { pids_limit: 8192 } });
    expect(screen.queryByText(/Changed elsewhere/)).toBeNull();
  });

  it("is a clash only when both sides moved the same leaf, and the operator's edit stays over the server's", async () => {
    const user = userEvent.setup();
    renderPage("/settings#runs");
    await user.click(await screen.findByRole("button", { name: /^Advanced/ }));
    fireEvent.change(await screen.findByLabelText("Process limit"), { target: { value: "8192" } });
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      job_retention_days: 30,
      docker: { ...SETTINGS.docker!, pids_limit: 6144 },
    });

    await user.click(saveButton());

    expect(await screen.findByText(/Changed elsewhere since this page loaded: docker\.pids_limit/)).toBeInTheDocument();
    expect(updateSettings).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Process limit")).toHaveValue(8192);
  });

  it("does not report a failed read-back as a failed save", async () => {
    const user = userEvent.setup();
    vi.mocked(useConfig).mockReturnValue({
      config: null,
      configLoaded: true,
      reload: vi.fn().mockRejectedValue(new Error("config is down")),
    } as never);
    renderPage("/settings#general");
    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });

    await user.click(saveButton());

    expect(await screen.findByText(/Saved to/)).toBeInTheDocument();
    expect(screen.queryByText("config is down")).toBeNull();
  });

  it("keeps what is typed while the read-back after a save is in flight", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");
    fireEvent.change(await screen.findByLabelText("Keep history for"), { target: { value: "30" } });
    let release: (v: Settings) => void = () => undefined;
    // The save lands; the read-back that follows is held.
    vi.mocked(fetchSettings).mockResolvedValueOnce(SETTINGS);
    vi.mocked(fetchSettings).mockImplementationOnce(() => new Promise<Settings>((resolve) => (release = resolve)));

    await user.click(saveButton());
    await waitFor(() => expect(updateSettings).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText("Keep history for"), { target: { value: "45" } });
    release({ ...SETTINGS, job_retention_days: 30 });

    await waitFor(() => expect(screen.getByLabelText("Keep history for")).toHaveValue(45));
    expect(screen.getByTestId("settings-save-bar")).toBeInTheDocument();
  });

  it("counts a typed token as unsaved: the bar is up and leaving asks", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");

    await user.type(await screen.findByPlaceholderText(/hf_|replace/i), "hf_typed");

    expect(screen.getByTestId("settings-save-bar")).toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "Elsewhere" }));
    expect(await screen.findByText("Leave without saving?")).toBeInTheDocument();
  });

  it("saves a typed token from the bar, and Discard clears it", async () => {
    const user = userEvent.setup();
    renderPage("/settings#general");
    const field = await screen.findByPlaceholderText(/hf_|replace/i);

    await user.type(field, "hf_typed");
    await user.click(screen.getByRole("button", { name: /discard/i }));
    expect(screen.getByPlaceholderText(/hf_|replace/i)).toHaveValue("");
    noSaveBar();

    await user.type(screen.getByPlaceholderText(/hf_|replace/i), "hf_again");
    await user.click(saveButton());

    await waitFor(() => expect(saveSecrets).toHaveBeenCalledWith({ hf_token: "hf_again" }));
    expect(updateSettings).not.toHaveBeenCalled();
  });
});

// ── Laid out by the machines there are ─────────────────────────────────────

describe("SettingsPage by machine kind", () => {
  beforeEach(seedApi);

  const withMachines = (machines: { mac: number; pc: number; other: number }, extra: Partial<Settings> = {}) =>
    vi.mocked(fetchSettings).mockResolvedValue({
      ...SETTINGS,
      ...extra,
      environment: { ...SETTINGS.environment!, machines },
    });

  it("shows every row, with no tag, when the machines are not known or there are none yet", async () => {
    withMachines({ mac: 0, pc: 0, other: 0 });
    renderPage("/settings#runs");

    expect(await screen.findByText("Privileged containers")).toBeInTheDocument();
    expect(screen.getByText("Containers")).toBeInTheDocument();
    expect(screen.queryByText("Linux")).toBeNull();
  });

  it("leaves out what a fleet of Macs cannot use: the containers, the tidying and the mods", async () => {
    withMachines({ mac: 2, pc: 0, other: 0 });
    renderPage("/settings#runs");

    expect(await screen.findByText("Port range")).toBeInTheDocument();
    expect(screen.getByText("Check memory before a start")).toBeInTheDocument();
    for (const name of ["Privileged containers", "Memory limit", "Tidy memory before a start", "Mods that download files"]) {
      expect(screen.queryByText(name)).toBeNull();
    }
    expect(screen.queryByText("Containers")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Advanced/ })).toBeNull();
  });

  it("leaves the memory guard and the clean-ups off Nodes on Macs alone, and names the per-machine settings", async () => {
    withMachines({ mac: 1, pc: 0, other: 0 });
    vi.mocked(fetchNodes).mockResolvedValue([
      { id: "m1", name: "mini", address: "10.0.0.9", platform: "darwin/arm64", state: "healthy", is_control_plane: false },
      { id: "p1", name: "desk", address: "10.0.0.8", platform: "linux/amd64", state: "healthy", is_control_plane: false },
      { id: "s1", name: "spark-02", address: "10.0.0.7", platform: "linux/arm64", state: "healthy", is_control_plane: false },
      { id: "w1", name: "waiting", address: "10.0.0.6", platform: "linux/arm64", state: "awaiting_approval", is_control_plane: false },
    ] as never);
    renderPage("/settings#nodes");

    expect(await screen.findByText("Update agents automatically")).toBeInTheDocument();
    expect(screen.queryByText("Memory guard")).toBeNull();
    expect(screen.queryByText("Clean-up checks")).toBeNull();

    // Each machine's own setting is on its page: a Mac's memory, a Spark's clock, nothing for a PC.
    expect(await screen.findByText("Set on each machine")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "GPU memory limit" })).toHaveAttribute("href", "/cluster/m1");
    expect(screen.getByRole("link", { name: "GPU clock limit" })).toHaveAttribute("href", "/cluster/s1");
    expect(within(screen.getByRole("heading", { name: "Set on each machine" }).closest("section")!).getAllByRole("link")).toHaveLength(2);
    expect(screen.queryByText("waiting")).toBeNull();
    expect(screen.queryByText("desk")).toBeNull();
  });

  it("tags a Linux-only option when some of the machines cannot use it, and not otherwise", async () => {
    withMachines({ mac: 1, pc: 0, other: 1 });
    renderPage("/settings#runs");

    const tagged = await screen.findByText("Tidy memory before a start");
    expect(within(tagged.closest("[data-row]") as HTMLElement).getByText("Linux")).toBeInTheDocument();
    // The containers card says it once in its heading, not on every row.
    expect(within(rowOf("privileged")).queryByText("Linux")).toBeNull();
    expect(within(screen.getByRole("heading", { name: "Containers" }).parentElement!).getByText("Linux")).toBeInTheDocument();
  });

  it("offers a DGX Spark-only clean-up only where there is a Spark, and keeps one that is on", async () => {
    withMachines({ mac: 0, pc: 2, other: 0 });
    const first = renderPage("/settings#nodes");
    expect(await screen.findByRole("switch", { name: "Snap daemon" })).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "DGX dashboard" })).toBeNull();
    first.unmount();

    withMachines({ mac: 0, pc: 2, other: 0 }, { memory: { ...SETTINGS.memory!, node_tuning: ["dgx_dashboard"] } });
    renderPage("/settings#nodes");
    expect(await screen.findByRole("switch", { name: "DGX dashboard" })).toHaveAttribute("aria-checked", "true");
  });

  it("keeps a row in sight that holds something other than its default, though no machine can use it", async () => {
    withMachines({ mac: 2, pc: 0, other: 0 }, { docker: { ...SETTINGS.docker!, privileged: false } });
    renderPage("/settings#runs");

    expect(await screen.findByText("Privileged containers")).toBeInTheDocument();
    expect(screen.queryByText("Memory limit")).toBeNull();
  });

  it("does not offer a search result for an option no machine can use", async () => {
    withMachines({ mac: 2, pc: 0, other: 0 });
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByRole("searchbox", { name: "Search settings" }), "curl");

    expect(await screen.findByText(/No setting matches/)).toBeInTheDocument();
  });
});
