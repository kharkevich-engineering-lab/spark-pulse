import type { RecipeSummary, RecipeDetail, Deployment, MemoryResponse, CacheResponse, CacheCleanResponse, Settings, SecretsResponse, ModSummary, ModDetail, RecipeCustomization, CustomRecipeInfo, CustomModInfo, ModFileMap, BenchmarkResult, BenchmarkComparison, OciRegistry, OciRegistryUpdate, OciCollection, OciCollectionState, OciCollectionApplyResult, OciRecipeMeta, OciAutoUpdateSettings, EngineListResponse, EngineIndexRefreshResult, ModelEntry, ModelSource, ModelDownloadJob, ModelSyncResult, ModelPresence, ModelDeleteResult, ImageEntry, ImagePullJob, ImageSyncResult, ImagePresence, ImageDeleteResult, DeployPlan, DeployPlanRequest, MemoryTidy, Placement, KubernetesPlan, KubernetesPlanRequest, PreflightReport, EngineMetricsWindow, NodeSignalsWindow, UsageHistory, NodeEventsWindow, NodeHealth, DoctorHistoryWindow, NodeHelper, ScheduledDeploy, GpuClockLimit, SettingTrial, TrialRun, UpdateStatus, UpgradePlan } from "@/lib/types";

import type { DeploymentEventPage } from "@/lib/operations";

const API = "/api";

/** An API error that keeps the parsed body around.
 *
 * FastAPI's `HTTPException(detail=...)` is sometimes a plain string and
 * sometimes a structured object (e.g. `{message, preflight}` from the
 * pre-flight gate); `payload` is that body, whichever shape it took, so a
 * caller that needs more than the message — the pre-flight report, say — can
 * reach it without re-parsing anything. It still extends `Error`, so every
 * existing `e instanceof Error ? e.message : ...` call site keeps working.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly payload: unknown;

  constructor(status: number, message: string, payload: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

/** The human part of a FastAPI error body, when it has one. */
function detailMessage(payload: unknown): string | null {
  if (!payload || typeof payload !== "object") return null;
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (
    detail &&
    typeof detail === "object" &&
    typeof (detail as { message?: unknown }).message === "string"
  ) {
    return (detail as { message: string }).message;
  }
  return null;
}

/** A failure in words for a person: the server's own sentence without the
 *  status code, and a memory refusal without the API's field name. */
export function failureText(error: unknown): string | null {
  if (!(error instanceof ApiError)) return error instanceof Error ? error.message : null;
  return memoryRefusal(error) ?? detailMessage(error.payload) ?? error.message;
}

/** Why no node has room for a run, or null for any other failure. */
export function memoryRefusal(error: unknown): string | null {
  if (!(error instanceof ApiError) || error.status !== 400) return null;
  const detail = (error.payload as { detail?: { memory_fit?: { reason?: unknown } } } | null)?.detail;
  const reason = typeof detail === "object" ? detail?.memory_fit?.reason : null;
  return typeof reason === "string" && reason ? reason : null;
}

/** One id as a single path segment. `.` and `..` name no resource and would be
 *  resolved away by the browser, so they are refused. */
function seg(id: string | number): string {
  const text = String(id);
  if (text === "" || text === "." || text === "..") throw new Error(`not a valid id: "${text}"`);
  return encodeURIComponent(text);
}

/** An id that is a path itself (a recipe id `bundled/qwen`, a model id
 *  `org/name`): each part is encoded, the `/` between the parts is kept, and a
 *  `.` or `..` part is refused. */
function idPath(id: string): string {
  return id.split("/").map(seg).join("/");
}

async function json<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json", ...((init?.headers as Record<string, string>) || {}) };
  const res = await fetch(`${API}${path}`, { headers, credentials: "include", ...init });
  if (res.status === 401) {
    // Redirect to login on any 401 (cookie-based auth — no token to check)
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  if (!res.ok) {
    const text = await res.text();
    let payload: unknown = text;
    try {
      payload = JSON.parse(text);
    } catch {
      // Not JSON — the raw text is the whole story.
    }
    throw new ApiError(res.status, `API ${res.status}: ${detailMessage(payload) ?? text}`, payload);
  }
  return res.json();
}

// ── Recipes ─────────────────────────────────────────────────────────────────

export async function fetchRecipes(signal?: AbortSignal): Promise<RecipeSummary[]> { return json<RecipeSummary[]>("/recipes", { signal }); }
export async function fetchRecipe(id: string): Promise<RecipeDetail> { return json<RecipeDetail>(`/recipes/${idPath(id)}`); }

// ── Deployments ─────────────────────────────────────────────────────────────

export async function fetchDeployments(signal?: AbortSignal): Promise<Deployment[]> { return json<Deployment[]>("/deployments", { signal }); }
export async function createDeployment(body: { recipe_id: string; name: string; params: Record<string, unknown>; nodes?: string[]; automatic?: boolean; engine?: string; variant?: string; model?: string; extra_args?: string[]; allow_missing_model?: boolean; skip_preflight?: boolean; skip_memory_fit?: boolean }): Promise<Deployment> { return json<Deployment>("/deployments", { method: "POST", body: JSON.stringify(body) }); }
/** Dry run: resolve engine, image, model and the rendered command without deploying. */
export async function planDeployment(body: DeployPlanRequest): Promise<DeployPlan> { return json<DeployPlan>("/deployments/plan", { method: "POST", body: JSON.stringify(body) }); }
/** The same run as Kubernetes manifests (#164): a dry run, nothing applied. */
export async function planKubernetes(body: KubernetesPlanRequest): Promise<KubernetesPlan> { return json<KubernetesPlan>("/deployments/plan/kubernetes", { method: "POST", body: JSON.stringify(body) }); }
export async function fetchDeployment(id: string): Promise<Deployment> { return json<Deployment>(`/deployments/${seg(id)}`); }

// ── Pre-flight ──────────────────────────────────────────────────────────────

/** Check every node the deployment would touch. Takes the plan's own body. */
/** Where a run that names no node would go; `{ automatic: false }` when only
 *  one node could take it. A refusal (it fits nowhere) rejects with each
 *  node's figure. */
export async function fetchPlacement(body: DeployPlanRequest): Promise<Placement | { automatic: false }> {
  return json<Placement | { automatic: false }>("/deployments/placement", { method: "POST", body: JSON.stringify(body) });
}
/** Drop the page cache and compact a node's memory, now. Answers what was done
 *  and by which path; a failure is an answer, a tidy already running is a 409. */
export async function tidyNodeMemory(nodeId: string): Promise<MemoryTidy> {
  return json<MemoryTidy>(`/nodes/${seg(nodeId)}/memory/tidy`, { method: "POST" });
}
export async function runPreflight(body: DeployPlanRequest): Promise<PreflightReport> { return json<PreflightReport>("/preflight/run", { method: "POST", body: JSON.stringify(body) }); }

/** Stops a live run. One that has already ended is left as it is, so a retry cannot clear its history. */
export async function stopDeployment(id: string): Promise<void> { await json(`/deployments/${seg(id)}`, { method: "DELETE" }); }
/** Clears a run's record, stopping its containers first when it is still live. */
export async function removeDeployment(id: string): Promise<void> { await json(`/deployments/${seg(id)}?remove=true`, { method: "DELETE" }); }

// ── Deployments waiting on a model download ─────────────────────────────────

/** Every deployment queued behind a download; `activeOnly` drops the settled. */
export async function fetchScheduledDeploys(activeOnly = false): Promise<ScheduledDeploy[]> {
  return json<ScheduledDeploy[]>(`/scheduled-deploys${activeOnly ? "?active_only=true" : ""}`);
}
/** Start the model download and record this deployment to run when it lands.
 *  Takes the same body as `createDeployment` — the one that just came back
 *  with a missing model — so nothing has to be reassembled. */
export async function scheduleDeploy(body: { recipe_id: string; name: string; params: Record<string, unknown>; nodes?: string[]; automatic?: boolean; engine?: string; variant?: string; model?: string; extra_args?: string[]; skip_memory_fit?: boolean }): Promise<ScheduledDeploy> {
  return json<ScheduledDeploy>("/scheduled-deploys", { method: "POST", body: JSON.stringify(body) });
}
/** Call it off. The download goes too unless `keepDownload` says otherwise. */
export async function cancelScheduledDeploy(id: string, keepDownload = false): Promise<ScheduledDeploy> {
  return json<ScheduledDeploy>(`/scheduled-deploys/${seg(id)}?cancel_download=${keepDownload ? "false" : "true"}`, { method: "DELETE" });
}
/** GPU use, temperature, power and memory for the last `window` seconds, of
 *  every node or of `nodeId`; with `since`, only the readings newer than that. */
export async function fetchUsageHistory(window = 3600, nodeId?: string, since?: number): Promise<UsageHistory> {
  const node = nodeId === undefined ? "" : `&node_id=${encodeURIComponent(nodeId)}`;
  const tail = since === undefined ? "" : `&since=${since}`;
  return json<UsageHistory>(`/memory/history?window=${window}${node}${tail}`);
}
/** A node's memory pressure (PSI, reclaim) for the last `window` seconds;
 *  with `since` (unix seconds), only the readings newer than that. */
export async function fetchNodeSignals(id: string, window = 3600, since?: number): Promise<NodeSignalsWindow> {
  const tail = since === undefined ? "" : `&since=${since}`;
  return json<NodeSignalsWindow>(`/nodes/${seg(id)}/signals?window=${window}${tail}`);
}

/** What the doctor found and did on a node, kept, newest first. `before` is the
 *  `seq` of the oldest row already held. */
export async function fetchNodeDoctorHistory(
  id: string,
  opts: { limit?: number; before_seq?: number } = {},
): Promise<DoctorHistoryWindow> {
  const params = new URLSearchParams();
  if (opts.limit !== undefined) params.set("limit", String(opts.limit));
  if (opts.before_seq !== undefined) params.set("before_seq", String(opts.before_seq));
  const query = params.toString();
  return json<DoctorHistoryWindow>(`/nodes/${seg(id)}/doctor/history${query ? `?${query}` : ""}`);
}

/** A node's privileged helper, one reading per unit. */
export async function fetchNodeHelper(id: string): Promise<NodeHelper> {
  return json<NodeHelper>(`/nodes/${seg(id)}/helper`);
}

/** What a node's host reported, newest first (stored by the control plane).
 *  `before_id` is the previous page's `next_before_id`: only older rows come back. */
export async function fetchNodeEvents(
  id: string,
  opts: { limit?: number; before_id?: number; kind?: string; q?: string } = {},
): Promise<NodeEventsWindow> {
  const params = new URLSearchParams();
  if (opts.limit !== undefined) params.set("limit", String(opts.limit));
  if (opts.before_id !== undefined) params.set("before_id", String(opts.before_id));
  if (opts.kind) params.set("kind", opts.kind);
  if (opts.q) params.set("q", opts.q);
  const query = params.toString();
  return json<NodeEventsWindow>(`/nodes/${seg(id)}/events${query ? `?${query}` : ""}`);
}

/** The engine's own metrics window for one deployment. Empty with a stated
 *  reason whenever the engine publishes nothing — see `EngineMetricsWindow`. */
export async function fetchEngineMetrics(id: string, window = 3600): Promise<EngineMetricsWindow> { return json<EngineMetricsWindow>(`/deployments/${seg(id)}/metrics?window=${window}`); }

/** One run's stored event timeline, newest first.
 *
 * The panel used to show only what the open tab had seen, so a run that
 * finished before the page was opened had no timeline at all. `before` is a
 * timestamp from a previous page and is encoded, because a `+` in a query
 * string arrives as a space.
 */
export async function fetchDeploymentEvents(
  id: string,
  options: { limit?: number; before?: string } = {},
): Promise<DeploymentEventPage> {
  const query = new URLSearchParams();
  if (options.limit !== undefined) query.set("limit", String(options.limit));
  if (options.before) query.set("before", options.before);
  const suffix = query.toString() ? `?${query.toString()}` : "";
  return json<DeploymentEventPage>(`/deployments/${seg(id)}/events${suffix}`);
}

// ── Memory ──────────────────────────────────────────────────────────────────

export async function fetchMemory(): Promise<MemoryResponse> { return json<MemoryResponse>("/memory"); }
export async function killGpuProcess(pid: number, node = ""): Promise<{ killed: boolean; pid: number; error?: string }> {
  // The node is part of the address of a process: the same pid on two Sparks
  // is two different processes, and the endpoint used to be able to reach only
  // one of them.
  if (!Number.isSafeInteger(pid) || pid < 0) throw new Error(`not a valid process id: ${pid}`);
  return json(`/memory/processes/${seg(pid)}?node=${encodeURIComponent(node)}`, { method: "DELETE" });
}

// ── Cache ───────────────────────────────────────────────────────────────────

export async function fetchCache(signal?: AbortSignal): Promise<CacheResponse> { return json<CacheResponse>("/cache", { signal }); }
export async function cleanCache(node: string, name: string): Promise<CacheCleanResponse> { return json<CacheCleanResponse>("/cache/clean", { method: "POST", body: JSON.stringify({ node, name }) }); }
export async function cleanAllCaches(node: string): Promise<CacheCleanResponse> { return json<CacheCleanResponse>("/cache/clean-all", { method: "POST", body: JSON.stringify({ node }) }); }

// ── Settings ────────────────────────────────────────────────────────────────

export async function fetchUpdate(signal?: AbortSignal): Promise<UpdateStatus> { return json<UpdateStatus>("/update", { signal }); }
export async function fetchUpgradePlan(signal?: AbortSignal): Promise<UpgradePlan> { return json<UpgradePlan>("/update/upgrade", { signal }); }
export async function startUpgrade(confirmBusy: boolean): Promise<UpgradePlan["state"]> { return json<UpgradePlan["state"]>("/update/upgrade", { method: "POST", body: JSON.stringify({ confirm_busy: confirmBusy }) }); }
export async function fetchSettings(signal?: AbortSignal): Promise<Settings> { return json<Settings>("/settings", { signal }); }
export async function updateSettings(partial: Partial<Settings>): Promise<Settings> { return json<Settings>("/settings", { method: "PUT", body: JSON.stringify(partial) }); }
export async function fetchSecrets(signal?: AbortSignal): Promise<SecretsResponse> { return json<SecretsResponse>("/settings/secrets", { signal }); }
export async function saveSecrets(partial: { hf_token?: string }): Promise<SecretsResponse> { return json<SecretsResponse>("/settings/secrets", { method: "PUT", body: JSON.stringify(partial) }); }
export async function deleteSecret(key: string): Promise<void> { await json(`/settings/secrets/${seg(key)}`, { method: "DELETE" }); }

// ── MCP clients (OAuth grants) ───────────────────────────────────────────────

/** One MCP tool, as `tools/list` reports it. */
export interface McpTool {
  name: string;
  title?: string;
  description?: string;
  annotations?: { readOnlyHint?: boolean; destructiveHint?: boolean };
}
/** The MCP catalogue — the same definitions `tools/list` answers. Read here,
 *  with the session, because `/mcp` takes only an OAuth token while sign-in is
 *  on. */
export async function fetchMcpTools(signal?: AbortSignal): Promise<McpTool[]> { return (await json<{ tools?: McpTool[] }>("/mcp/tools", { signal })).tools ?? []; }
export interface McpGrant { client_id: string; client_name: string; user: string; subject?: string; last_used: number; scope: string }
export async function fetchMcpGrants(signal?: AbortSignal): Promise<{ enabled: boolean; grants: McpGrant[] }> { return json("/oauth/grants", { signal }); }
/** Disconnect one user's grant of a client — a metadata-document client is
 *  one id shared by every user of it. */
export async function revokeMcpGrant(clientId: string, subject?: string): Promise<void> {
  const query = subject ? `?subject=${encodeURIComponent(subject)}` : "";
  await json(`/oauth/grants/${seg(clientId)}${query}`, { method: "DELETE" });
}

// ── Mods ─────────────────────────────────────────────────────────────────────

export async function fetchMods(signal?: AbortSignal): Promise<ModSummary[]> { return json<ModSummary[]>("/mods", { signal }); }
export async function fetchMod(id: string): Promise<ModDetail> { return json<ModDetail>(`/mods/${seg(id)}`); }

// ── Recipe Customizations ────────────────────────────────────────────────────

export async function fetchRecipeCustomization(recipeId: string): Promise<RecipeCustomization> { return json<RecipeCustomization>(`/recipes/customize/${idPath(recipeId)}`); }
export async function saveRecipeCustomization(recipeId: string, customization: RecipeCustomization): Promise<RecipeCustomization> { return json<RecipeCustomization>(`/recipes/customize/${idPath(recipeId)}`, { method: "PUT", body: JSON.stringify(customization) }); }
export async function deleteRecipeCustomization(recipeId: string): Promise<{ deleted: boolean }> { return json<{ deleted: boolean }>(`/recipes/customize/${idPath(recipeId)}`, { method: "DELETE" }); }

// ── SSE ─────────────────────────────────────────────────────────────────────

export function connectLogStream(deploymentId: string, onMessage: (event: string, data: unknown) => void): () => void {
  const es = new EventSource(`/sse/logs/${seg(deploymentId)}`);
  const parse = (raw: string) => {
    try { return JSON.parse(raw); }
    catch { return null; }
  };
  es.addEventListener("log", (e: MessageEvent) => { const d = parse(e.data); if (d !== null) onMessage("log", d); });
  es.addEventListener("status", (e: MessageEvent) => { const d = parse(e.data); if (d !== null) onMessage("status", d); });
  es.addEventListener("error", (e: MessageEvent) => { const d = parse(e.data); if (d !== null) onMessage("error", d); });
  // More was written between two polls than one read holds: lines are missing here.
  es.addEventListener("gap", (e: MessageEvent) => onMessage("gap", parse(e.data) ?? {}));
  // The server has said there will be nothing more. Closing here is not
  // tidiness: `EventSource` reconnects by itself whenever the connection ends,
  // and the reconnected stream replays the log from the top — which appended
  // the same lines again every few seconds, for ever, on any deployment that
  // had stopped.
  es.addEventListener("end", () => { es.close(); onMessage("end", {}); });
  return () => es.close();
}

// ── Custom Files ────────────────────────────────────────────────────────────

export async function listCustomRecipes(): Promise<CustomRecipeInfo[]> {
  return json<CustomRecipeInfo[]>("/custom-files/recipes/list");
}

export async function getCustomRecipeContent(recipeId: string): Promise<{ content: string; id: string }> {
  return json<{ content: string; id: string }>(`/custom-files/recipes/${idPath(recipeId)}`);
}

export async function saveCustomRecipe(recipeId: string, yamlContent: string): Promise<{ saved: boolean }> {
  return json<{ saved: boolean }>(`/custom-files/recipes/${idPath(recipeId)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content: yamlContent }),
  });
}

export async function deleteCustomRecipe(recipeId: string): Promise<{ deleted: boolean }> {
  return json<{ deleted: boolean }>(`/custom-files/recipes/${idPath(recipeId)}`, { method: "DELETE" });
}

export async function listCustomMods(): Promise<CustomModInfo[]> {
  return json<CustomModInfo[]>("/custom-files/mods/list");
}

export async function getCustomModFiles(modId: string): Promise<{ files: ModFileMap; id: string }> {
  return json<{ files: ModFileMap; id: string }>(`/custom-files/mods/${idPath(modId)}`);
}

export async function saveCustomModFiles(modId: string, files: ModFileMap): Promise<{ saved: boolean }> {
  return json<{ saved: boolean }>(`/custom-files/mods/${idPath(modId)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(files),
  });
}

export async function deleteCustomMod(modId: string): Promise<{ deleted: boolean }> {
  return json<{ deleted: boolean }>(`/custom-files/mods/${idPath(modId)}`, { method: "DELETE" });
}

// ── Benchmarking ──────────────────────────────────────────────────────────────

export async function fetchBenchmarks(signal?: AbortSignal): Promise<BenchmarkResult[]> {
  return json<BenchmarkResult[]>("/benchmarks", { signal });
}

/** Remove one result for good. Refused with a 409 while the run is still going. */
export async function deleteBenchmark(id: string): Promise<void> {
  await json(`/benchmarks/${seg(id)}`, { method: "DELETE" });
}

export async function fetchBenchmark(id: string, signal?: AbortSignal): Promise<BenchmarkResult> {
  return json<BenchmarkResult>(`/benchmarks/${seg(id)}`, { signal });
}

export async function compareRuns(runIds: string[], baseId?: string, signal?: AbortSignal): Promise<BenchmarkComparison> {
  return json<BenchmarkComparison>("/benchmarks/compare", {
    method: "POST",
    body: JSON.stringify({ run_ids: runIds, base_id: baseId }),
    signal,
  });
}

// ── OCI Registry ─────────────────────────────────────────────────────────────

export async function fetchOciRegistries(signal?: AbortSignal): Promise<OciRegistry[]> {
  return json<OciRegistry[]>("/oci/registries", { signal });
}

export async function addOciRegistry(registry: Partial<OciRegistry>): Promise<OciRegistry> {
  return json<OciRegistry>("/oci/registries", { method: "POST", body: JSON.stringify(registry) });
}

export async function updateOciRegistry(name: string, registry: OciRegistryUpdate): Promise<OciRegistry> {
  return json<OciRegistry>(`/oci/registries/${seg(name)}`, { method: "PUT", body: JSON.stringify(registry) });
}

export async function removeOciRegistry(name: string): Promise<void> {
  await json(`/oci/registries/${seg(name)}`, { method: "DELETE" });
}

export async function testOciRegistry(name: string): Promise<{ ok: boolean; error?: string }> {
  return json(`/oci/registries/${seg(name)}/test-connection`);
}

export async function fetchOciRegistryVersions(name: string): Promise<{ versions: string[] }> {
  return json(`/oci/registries/${seg(name)}/versions`);
}

export async function fetchOciCollections(registry?: string, version?: string, signal?: AbortSignal): Promise<OciCollection[]> {
  const params = new URLSearchParams();
  if (registry) params.set("registry", registry);
  if (version) params.set("version", version);
  const query = params.toString();
  return json<OciCollection[]>(`/oci/collections${query ? `?${query}` : ""}`, { signal });
}

/** A collection's newest version and each recipe's one state in it. The
 *  matching of a listed recipe to an installed file happens on the server,
 *  which holds the slug rule and the sidecars. */
export async function fetchOciCollectionState(name: string, registry?: string, signal?: AbortSignal): Promise<OciCollectionState> {
  const query = registry ? `?${new URLSearchParams({ registry })}` : "";
  return json<OciCollectionState>(`/oci/collections/${seg(name)}/state${query}`, { signal });
}

/** Install or update the named recipes, one result each. Recipes with local
 *  edits are skipped unless `overwrite_local`, which is sent only after the
 *  operator has said so. */
export async function applyOciCollection(
  name: string,
  body: { recipes: string[]; version?: string; registry?: string; overwrite_local?: boolean },
): Promise<OciCollectionApplyResult> {
  return json<OciCollectionApplyResult>(`/oci/collections/${seg(name)}/apply`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function fetchOciMeta(signal?: AbortSignal): Promise<OciRecipeMeta[]> {
  return json<OciRecipeMeta[]>("/oci/recipes/meta", { signal });
}

export async function fetchOciAutoUpdateSettings(signal?: AbortSignal): Promise<OciAutoUpdateSettings> {
  return json<OciAutoUpdateSettings>("/oci/auto-update/settings", { signal });
}

export async function updateOciAutoUpdateSettings(partial: Partial<OciAutoUpdateSettings>): Promise<OciAutoUpdateSettings> {
  return json<OciAutoUpdateSettings>("/oci/auto-update/settings", {
    method: "PUT",
    body: JSON.stringify(partial),
  });
}

export async function runOciAutoUpdate(): Promise<{ success?: boolean; skipped?: boolean; reason?: string; updated?: number; log?: string[]; error?: string }> {
  return json("/oci/auto-update/run", { method: "POST" });
}

export async function uninstallOciRecipe(recipeName: string): Promise<{ success: boolean; recipe: string; action: string }> {
  return json<{ success: boolean; recipe: string; action: string }>(`/oci/recipes/${seg(recipeName)}`, {
    method: "DELETE",
  });
}

export async function runBenchmark(body: {
  deployment_id: string;
  recipe_id?: string;
  recipe_name?: string;
  params?: Record<string, unknown>;
}): Promise<BenchmarkResult> {
  return json<BenchmarkResult>("/benchmarks", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

// ── Network Discovery ────────────────────────────────────────────────────────

export interface DiscoveryInterface {
  name: string;
  ip: string | null;
  mtu: number;
  is_up: boolean;
  type: "ethernet" | "infiniband" | "loopback" | "docker" | "thunderbolt" | "other";
}

export interface InfinibandDevice {
  hca: string;
  ports: number[];
  net_devices: string[];
  state: string;
}

export interface NcclDefaults {
  socket_ifname: string;
  ib_hca: string | null;
  ib_disable: boolean;
}

export interface DiscoveryResult {
  local_ip: string | null;
  ethernet_if: string | null;
  infiniband_present: boolean;
  infiniband_devices: InfinibandDevice[];
  interfaces: DiscoveryInterface[];
  nccl_defaults: NcclDefaults | null;
  validation_errors: string[];
}

export interface ValidationResult {
  healthy: boolean;
  warnings: string[];
  errors: string[];
}

export interface DiscoveryResponse {
  detected: DiscoveryResult;
  validation: ValidationResult;
}

export async function runDiscovery(): Promise<DiscoveryResponse> {
  return json<DiscoveryResponse>("/discovery", { method: "POST" });
}

// ── Engines ─────────────────────────────────────────────────────────────────

export async function fetchEngines(signal?: AbortSignal): Promise<EngineListResponse> { return json<EngineListResponse>("/engines", { signal }); }
export async function refreshEngines(): Promise<EngineIndexRefreshResult> { return json<EngineIndexRefreshResult>("/engines/refresh", { method: "POST" }); }

// ── Models ───────────────────────────────────────────────────────────────────

export async function fetchModels(signal?: AbortSignal): Promise<ModelEntry[]> {
  return (await json<{ models: ModelEntry[] }>("/models", { signal })).models;
}

export async function fetchModelSources(signal?: AbortSignal): Promise<ModelSource[]> {
  return (await json<{ sources: ModelSource[] }>("/models/sources", { signal })).sources;
}

export async function saveModelSources(sources: ModelSource[]): Promise<ModelSource[]> {
  return (await json<{ sources: ModelSource[] }>("/models/sources", { method: "PUT", body: JSON.stringify({ sources }) })).sources;
}

export async function startModelDownload(body: { model: string; source?: string; revision?: string; allow_patterns?: string[] }): Promise<ModelDownloadJob> {
  return json<ModelDownloadJob>("/models/download", { method: "POST", body: JSON.stringify(body) });
}

export async function fetchModelDownloads(): Promise<ModelDownloadJob[]> {
  return (await json<{ jobs: ModelDownloadJob[] }>("/models/downloads")).jobs;
}

export async function cancelModelDownload(jobId: string): Promise<ModelDownloadJob> {
  return json<ModelDownloadJob>(`/models/downloads/${seg(jobId)}/cancel`, { method: "POST" });
}

export async function syncModelToNodes(
  id: string,
  nodes: string[],
  sshUser?: string,
  options?: { deep?: boolean; force?: boolean },
): Promise<ModelSyncResult> {
  return json<ModelSyncResult>(`/models/${idPath(id)}/sync`, {
    method: "POST",
    body: JSON.stringify({
      nodes,
      ssh_user: sshUser,
      deep: options?.deep,
      force: options?.force,
    }),
  });
}

export async function fetchModelPresence(id: string, nodes: string[]): Promise<ModelPresence> {
  return json<ModelPresence>(`/models/${idPath(id)}/presence?nodes=${encodeURIComponent(nodes.join(","))}`);
}

export async function deleteModel(id: string, nodes: string[] = []): Promise<ModelDeleteResult> {
  // A model replicated to four Sparks is on four disks; deleting it from one
  // of them and saying it is gone is how 26 GB stays where nobody looks.
  return json<ModelDeleteResult>(
    `/models/${idPath(id)}?nodes=${encodeURIComponent(nodes.join(","))}`,
    { method: "DELETE" },
  );
}

// ── Engine images ──────────────────────────────────────────────────
//
// An image ref carries slashes and colons, so it never goes in the path: the
// catalogue is flat and every ref-taking call passes it in the body or query.

export async function fetchImages(signal?: AbortSignal): Promise<ImageEntry[]> {
  return (await json<{ images: ImageEntry[] }>("/images", { signal })).images;
}

export async function startImagePull(ref: string): Promise<ImagePullJob> {
  return json<ImagePullJob>("/images/pull", { method: "POST", body: JSON.stringify({ ref }) });
}

export async function fetchImagePulls(): Promise<ImagePullJob[]> {
  return (await json<{ jobs: ImagePullJob[] }>("/images/pulls")).jobs;
}

export async function cancelImagePull(jobId: string): Promise<ImagePullJob> {
  return json<ImagePullJob>(`/images/pulls/${seg(jobId)}/cancel`, { method: "POST" });
}

/** Remove an image here, and from any nodes named.
 *
 * `syncImageToNodes` fills every machine in the cluster; without a node list
 * here, only this one could ever be cleaned.
 */
export async function deleteImage(ref: string, nodes: string[] = []): Promise<ImageDeleteResult> {
  const query = new URLSearchParams({ ref });
  if (nodes.length > 0) query.set("nodes", nodes.join(","));
  return json<ImageDeleteResult>(`/images?${query}`, { method: "DELETE" });
}

export async function syncImageToNodes(ref: string, nodes: string[], sshUser?: string): Promise<ImageSyncResult> {
  return json<ImageSyncResult>("/images/sync", { method: "POST", body: JSON.stringify({ ref, nodes, ssh_user: sshUser }) });
}

export async function fetchImagePresence(ref: string, nodes: string[]): Promise<ImagePresence> {
  return json<ImagePresence>(
    `/images/presence?ref=${encodeURIComponent(ref)}&nodes=${encodeURIComponent(nodes.join(','))}`,
  );
}

// ── Node registry ────────────────────────────────────────────────────────────

import type { AddNodeRequest, AgentUpdateResult, ClusterNode, DiscoverNodesResult, DoctorReport, FabricApplyRequest, FabricApplyResponse, FabricResponse, InstallAgentRequest, InstallHelperRequest, HelperInstallResult, InstallReport, JoinToken, JoinTokenRequest, NodeFinding, NodeHostKey, NodeOutbound } from "@/lib/types";

export async function fetchNodes(signal?: AbortSignal): Promise<ClusterNode[]> {
  return json<ClusterNode[]>("/nodes", { signal });
}

/** Register a node. The id is minted by the server and is never sent. */
export async function addNode(body: AddNodeRequest): Promise<ClusterNode> {
  return json<ClusterNode>("/nodes", { method: "POST", body: JSON.stringify(body) });
}

export async function updateNode(id: string, changes: Partial<ClusterNode>): Promise<ClusterNode> {
  return json<ClusterNode>(`/nodes/${seg(id)}`, { method: "PATCH", body: JSON.stringify(changes) });
}

/** Forget a node. Wiping its identity and uninstalling its agent are separate. */
export async function removeNode(id: string): Promise<{ removed: boolean; node: ClusterNode }> {
  return json(`/nodes/${seg(id)}`, { method: "DELETE" });
}

/** Mint a join token: one command to run on a new node, no SSH. The token is
 * in the reply once and is not kept anywhere. */
export async function createJoinToken(body: JoinTokenRequest): Promise<JoinToken> {
  return json<JoinToken>("/nodes/join-tokens", { method: "POST", body: JSON.stringify(body) });
}

/** End a join token nobody has used yet. */
export async function revokeJoinToken(id: string): Promise<{ revoked: boolean }> {
  return json(`/nodes/join-tokens/${seg(id)}`, { method: "DELETE" });
}

/** Let a node that is awaiting approval connect. */
export async function admitNode(id: string): Promise<ClusterNode> {
  return json<ClusterNode>(`/nodes/${seg(id)}/admit`, { method: "POST" });
}

/** Refuse a node that is awaiting approval. */
export async function denyNode(id: string): Promise<{ denied: boolean; node: ClusterNode }> {
  return json(`/nodes/${seg(id)}/deny`, { method: "POST" });
}

/** Browse the LAN for peers. Returns an empty list when mDNS is unavailable. */
export async function discoverNodes(timeout = 3): Promise<DiscoverNodesResult> {
  return json<DiscoverNodesResult>(`/nodes/discover?timeout=${timeout}`);
}

/** What the background health sweep last found on a node: the doctor's light
 *  checks. `stale` means the node could not be asked at the last sweep and
 *  these are its previous findings. */
export async function fetchNodeHealth(id: string): Promise<NodeHealth> {
  return json<NodeHealth>(`/nodes/${seg(id)}/health`);
}

export async function fetchNodeDiagnostics(): Promise<{ findings: NodeFinding[] }> {
  return json<{ findings: NodeFinding[] }>("/nodes/diagnostics");
}

/** One thing that is wrong with the control plane itself. */
export interface ControlPlaneProblem {
  kind: "database" | "loop" | "agent";
  name: string;
  why: string;
}

/** The detailed health answer: `/health` stays liveness, this says what works. */
export interface ControlPlaneHealth {
  status: "ok" | "degraded";
  role: string;
  problems: ControlPlaneProblem[];
}

export async function fetchControlPlaneHealth(signal?: AbortSignal): Promise<ControlPlaneHealth> {
  return json<ControlPlaneHealth>("/health", { signal });
}

/** Update a node's agent over its own stream — no SSH. The agent unpacks the
 * bundle, repoints current, replies, and restarts onto it. */
export async function updateNodeAgent(id: string): Promise<AgentUpdateResult> {
  return json<AgentUpdateResult>(`/nodes/${seg(id)}/update`, { method: "POST" });
}

/** Check now whether a node reaches the Hub and its registries. */
export async function probeNodeOutbound(id: string): Promise<NodeOutbound> {
  return json<NodeOutbound>(`/nodes/${seg(id)}/outbound-probe`, { method: "POST" });
}

/** Why is a node not working, read-only — nothing is changed. */
export async function fetchNodeDoctor(id: string): Promise<DoctorReport> {
  return json<DoctorReport>(`/nodes/${seg(id)}/doctor`);
}

/** Diagnose, repair what is safely repairable over SSH, and check again. The
 * sudo password, if any, is used for this call and kept nowhere. */
export async function treatNode(
  id: string,
  sudoPassword?: string,
  /** Node clean-ups to change. Naming one is the only way one is changed. */
  change?: { apply?: string[]; restore?: string[]; force?: string[] },
): Promise<DoctorReport> {
  const body: Record<string, unknown> = sudoPassword ? { sudo_password: sudoPassword } : {};
  if (change?.apply?.length) body.apply = change.apply;
  if (change?.restore?.length) body.restore = change.restore;
  // The checks whose gated repair the operator decided to force.
  if (change?.force?.length) body.force = change.force;
  return json<DoctorReport>(`/nodes/${seg(id)}/doctor`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** The SSH host key a node offers. Sends nothing to the node — no user, no
 * secret — so it is safe to ask an address that turns out to be the wrong
 * machine. */
export async function fetchNodeHostKey(id: string, port = 22): Promise<NodeHostKey> {
  return json<NodeHostKey>(`/nodes/${seg(id)}/host-key?port=${port}`);
}

/** Install, enrol and start the agent on a registered node.
 *
 * The credentials in `body` are used for this one call and stored nowhere;
 * what the node keeps afterwards is the control plane's public key. The
 * request lasts as long as the install does — copying the agent, enrolling,
 * waiting for it to dial home — which is tens of seconds, not a round trip. */
export async function installNodeAgent(id: string, body: InstallAgentRequest): Promise<InstallReport> {
  return json<InstallReport>(`/nodes/${seg(id)}/install`, { method: "POST", body: JSON.stringify(body) });
}

/** Install or reinstall the privileged helper over one SSH login. The secrets
 * in `body` are used for this call and kept nowhere. */
export async function installNodeHelper(id: string, body: InstallHelperRequest): Promise<HelperInstallResult> {
  return json<HelperInstallResult>(`/nodes/${seg(id)}/helper/install`, { method: "POST", body: JSON.stringify(body) });
}

/** How much of a Mac's memory its GPU may keep, in MB; 0 is macOS's own choice. */
export async function setGpuWiredLimit(id: string, limitMb: number): Promise<{ limit_mb: number }> {
  return json(`/nodes/${seg(id)}/gpu-wired-limit`, { method: "POST", body: JSON.stringify({ limit_mb: limitMb }) });
}

/** The graphics clock limit a node holds, and what it can be set to. */
export async function fetchGpuClockLimit(id: string, signal?: AbortSignal): Promise<GpuClockLimit> {
  return json<GpuClockLimit>(`/nodes/${seg(id)}/gpu-clock-limit`, { signal });
}

/** Limit a GB10's graphics clock in MHz, or take the limit away with 0. */
export async function setGpuClockLimit(id: string, maxMhz: number): Promise<GpuClockLimit> {
  return json<GpuClockLimit>(`/nodes/${seg(id)}/gpu-clock-limit`, { method: "POST", body: JSON.stringify({ max_mhz: maxMhz }) });
}

// ── Measuring a node setting before and after ───────────────────────────────

/** The chat runs serving on a node that a measurement can use, and its minutes. */
export async function fetchTrialRuns(nodeId: string, signal?: AbortSignal): Promise<{ runs: TrialRun[] }> {
  return json(`/trials/runs?node_id=${encodeURIComponent(nodeId)}`, { signal });
}

/** A node's measurements, newest first. */
export async function fetchTrials(nodeId: string, signal?: AbortSignal): Promise<{ trials: SettingTrial[] }> {
  return json(`/trials?node_id=${encodeURIComponent(nodeId)}`, { signal });
}

/** Measure a GPU clock limit of `value` MHz on a run that already serves. */
export async function startSettingTrial(nodeId: string, deploymentId: string, value: number): Promise<SettingTrial> {
  return json<SettingTrial>("/trials", { method: "POST", body: JSON.stringify({ node_id: nodeId, deployment_id: deploymentId, value }) });
}

/** Stop it now and put the setting back. */
export async function cancelSettingTrial(id: string): Promise<SettingTrial> {
  return json<SettingTrial>(`/trials/${seg(id)}/cancel`, { method: "POST" });
}

/** Stop trying to put a setting back; the note says what a node may still hold. */
export async function stopRestoringSettingTrial(id: string): Promise<SettingTrial> {
  return json<SettingTrial>(`/trials/${seg(id)}/stop-restoring`, { method: "POST" });
}

/** After a measurement that could not tell: set the tried value anyway. */
export async function applySettingTrial(id: string): Promise<SettingTrial> {
  return json<SettingTrial>(`/trials/${seg(id)}/apply`, { method: "POST" });
}

/** After it completed: record that the tried value stays. */
export async function keepSettingTrial(id: string): Promise<SettingTrial> {
  return json<SettingTrial>(`/trials/${seg(id)}/keep`, { method: "POST" });
}

/** After it completed: put each node back, where it still holds what the trial set. */
export async function undoSettingTrial(id: string): Promise<SettingTrial> {
  return json<SettingTrial>(`/trials/${seg(id)}/undo`, { method: "POST" });
}

// ── The ConnectX fabric ─────────────────────────────────────────────────────

/** Every node's ports as its agent last reported them, and the plan for all. */
export async function fetchFabric(override = false): Promise<FabricResponse> {
  return json<FabricResponse>(`/fabric${override ? "?override=true" : ""}`);
}

/** Write and apply the plan on the proposed nodes, then read each back. The
 * sudo password, if any, is used for this call and kept nowhere. */
export async function applyFabric(body: FabricApplyRequest = {}): Promise<FabricApplyResponse> {
  return json<FabricApplyResponse>("/fabric/apply", { method: "POST", body: JSON.stringify(body) });
}

