/** Deploy options — engine, model override and extra args, plus a dry-run preview.

Sits above the recipe form in the deploy drawer. "Preview" calls
POST /api/deployments/plan, which resolves the engine, image ref, model and the
exact command that would run, so the operator sees it before deploying.

The engine picker is limited to engines that can actually run this recipe: a v1
recipe carries a vLLM `command` template and therefore pins itself to vLLM.
*/

import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n, type Translator } from "@/lib/i18n";
import { getConfig, useConfig } from "@/lib/config";
import { fetchEngines, fetchModels, fetchNodes, planDeployment, runPreflight } from "@/lib/api";
import { KubernetesPreview } from "@/components/KubernetesPreview";
import type {
  ClusterNode,
  DeployPlan,
  DeployPlanRequest,
  EngineSummary,
  MemoryBudget,
  PreflightReport,
  RecipeDetail,
} from "@/lib/types";
import { AlertCircle, ChevronDown, Eye } from "lucide-react";
import { Button, ErrorLine, Field, Input, Select } from "@/ui";
import { formatSize } from "@/lib/utils";
import { isSchedulable } from "@/lib/nodeRole";
import MemoryBar from "@/components/MemoryBar";
import PreflightPanel from "@/components/PreflightPanel";

export interface DeployOptionsValue {
  engine?: string;
  model?: string;
  extra_args?: string[];
  /** Addresses this deployment should span. Empty/omitted means solo on the
   *  control node — see the node selector below for why the control node's
   *  own address is always the first entry once there is more than one. */
  nodes?: string[];
  /** Tensor-parallel width. Undefined means "whatever the recipe declares";
   *  the form seeds it from there so the number on screen is the number sent. */
  tensor_parallel?: number;
  /** Pipeline-parallel depth, same convention as `tensor_parallel`. */
  pipeline_parallel?: number;
  /** A port the operator typed: a pin, kept even when taken (the pre-flight
   *  then blocks). Undefined leaves the recipe's port as a preference, which
   *  the planner moves when a node the run occupies already holds it. */
  port?: number;
  /** A memory fraction the operator typed, sent as `params.gpu_memory_utilization`.
   *  Undefined leaves the recipe's own. */
  gpu_memory_utilization?: number;
}

/** The parallelism shape the form can express. `dp` is deliberately absent:
 *  no recipe in the tree sets it and no engine block maps it to a flag, so
 *  offering a control for it would be offering a knob with nothing behind it.
 *  The server still counts it — see `_check_capacity` — which is why the
 *  occupancy line below says what *this* shape occupies rather than claiming
 *  to be the rule. */
export interface Parallelism {
  tensor_parallel: number;
  pipeline_parallel: number;
}

/** A recipe's declared parallelism, as the number the form should start at.
 *
 * `params` and `defaults` are the same dict on the wire (the API writes both
 * from one source); `params` is read first because it is the name the v2
 * schema uses. Anything missing or unreadable is 1, which is what the engine
 * would render for an absent parameter anyway.
 */
export function recipeParallelism(recipe: RecipeDetail): Parallelism {
  const declared = { ...(recipe.defaults ?? {}), ...(recipe.params ?? {}) };
  const read = (key: string): number => {
    const raw = declared[key];
    const n = typeof raw === "number" ? raw : Number.parseInt(String(raw ?? ""), 10);
    return Number.isFinite(n) && n >= 1 ? Math.floor(n) : 1;
  };
  return { tensor_parallel: read("tensor_parallel"), pipeline_parallel: read("pipeline_parallel") };
}

/** The port a recipe would like, if it names one. A preference, not a pin. */
export function recipePort(recipe: RecipeDetail): number | undefined {
  const declared = { ...(recipe.defaults ?? {}), ...(recipe.params ?? {}) };
  return parsePort(String(declared.port ?? ""));
}

/** The memory fraction a recipe declares, if it declares one. */
export function recipeFraction(recipe: RecipeDetail): number | undefined {
  const declared = { ...(recipe.defaults ?? {}), ...(recipe.params ?? {}) };
  return parseFraction(String(declared.gpu_memory_utilization ?? ""));
}

/** A typed memory fraction, when it is one: above 0, at most 1. */
export function parseFraction(raw: string): number | undefined {
  const text = raw.trim();
  if (!/^(\d+(\.\d*)?|\.\d+)$/.test(text)) return undefined;
  const n = Number.parseFloat(text);
  return n > 0 && n <= 1 ? n : undefined;
}

/** The names of the variables the container is given, sorted. Values are not
 *  listed here: a credential's is already replaced by the server. */
function planEnvNames(plan: DeployPlan): string[] {
  return Object.keys(plan.container.env ?? {}).sort();
}

/** What the container mounts, as ``host`` and ``inside`` pairs. */
function planMounts(plan: DeployPlan): [string, string][] {
  return Object.entries(plan.container.mounts ?? {}).sort(([a], [b]) => a.localeCompare(b));
}

/** One node's budget in one line: who is there, and how much fits beside them. */
export function describeBudget(entry: MemoryBudget, i18n: Translator): string {
  const runs = entry.holders
    .map((h) => {
      const claim =
        h.bytes === null
          ? i18n.t("memoryBudget.unknown")
          : h.fraction !== null
            ? h.fraction.toFixed(2)
            : formatSize(h.bytes);
      return `${h.name} (${claim})`;
    })
    .join(", ");
  const args = { node: entry.label, runs };
  if (entry.total_bytes === null || entry.max_fraction === null) {
    return i18n.t("memoryBudget.unread", args);
  }
  if (entry.max_fraction <= 0) return i18n.t("memoryBudget.full", args);
  return i18n.t("memoryBudget.shares", { ...args, max: entry.max_fraction.toFixed(2) });
}

/** A typed port, when it is one: a whole number from 1 to 65535. */
export function parsePort(raw: string): number | undefined {
  if (!/^\d+$/.test(raw.trim())) return undefined;
  const n = Number.parseInt(raw, 10);
  return n >= 1 && n <= 65535 ? n : undefined;
}

/** How many nodes a shape occupies. One GPU per node, so this is the product. */
export function occupancy(shape: Parallelism): number {
  return shape.tensor_parallel * shape.pipeline_parallel;
}

/** The shape to propose when the operator changes the node count.
 *
 * One GPU per node means the world size *is* the node count, so a shape that
 * occupies anything else is refused — too large as "does not fit", too small
 * as a launch vLLM refuses outright. Ticking a second node must
 * therefore leave the form in a state that works, and the only free variable
 * the operator has not spoken about is tensor width.
 *
 * So: leave a shape that already fits alone, keep a deliberate pipeline depth
 * when the node count divides by it, and otherwise fall back to the one shape
 * that always fits a one-GPU-per-node cluster — `tp = nodes, pp = 1`.
 */
export function proposeParallelism(nodeCount: number, current: Parallelism): Parallelism {
  const nodes = Math.max(1, nodeCount);
  if (occupancy(current) === nodes) return current;
  const pp = current.pipeline_parallel;
  if (pp >= 1 && nodes % pp === 0) {
    return { tensor_parallel: nodes / pp, pipeline_parallel: pp };
  }
  return { tensor_parallel: nodes, pipeline_parallel: 1 };
}

/** The peers a recipe's own shape asks for, before the operator ticks any.
 *
 * A recipe declaring `tensor_parallel: 2` is a two-node recipe, and the form
 * used to open it on one: the peer sat unticked inside a collapsed section,
 * so Deploy sent a solo request the server refused with "does not fit 1
 * node(s)" on a control plane with a second Spark enrolled and healthy. The
 * shape is the recipe's statement of how many nodes it wants, so the form
 * starts there.
 *
 * Registry order, and only peers that can be asked — a node marked dead is
 * not offered as a default. When too few are left the answer is no peers at
 * all rather than a partial set: a partial set is refused just the same, and
 * solo with the occupancy line saying why is the plainer state to land in.
 */
export function defaultPeers(nodes: ClusterNode[], shape: Parallelism): string[] {
  const wanted = occupancy(shape) - 1;
  if (wanted < 1) return [];
  const usable = nodes.filter(
    (n) => !n.is_control_plane && isSchedulable(n) && n.state !== "dead" && n.agent?.connected !== false,
  );
  if (usable.length < wanted) return [];
  return usable.slice(0, wanted).map((n) => n.address);
}

/** The nodes to name when the control node does not take runs: the lowest-id
 *  registered, schedulable, not-dead peers the shape occupies — the server's
 *  own default (`node_choice.default_nodes`) made visible so the operator can
 *  change it. Fewer when fewer exist; the caller proposes a shape that fits. */
export function defaultWithoutControl(nodes: ClusterNode[], shape: Parallelism): string[] {
  const wanted = Math.max(1, occupancy(shape));
  return nodes
    .filter((n) => !n.is_control_plane && isSchedulable(n) && n.state !== "dead")
    .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
    .slice(0, wanted)
    .map((n) => n.address);
}

/** The occupancy line: what this shape occupies against what is selected.
 *
 * Worded from the server's own refusals (`native_runtime._check_capacity`) on
 * purpose. The operator meets one of those sentences if they press Preview or
 * Deploy anyway, and two different explanations of one rule read as two rules.
 */
export function describeOccupancy(
  shape: Parallelism,
  nodeCount: number,
  i18n: Translator,
): { fits: boolean; text: string } {
  const needed = occupancy(shape);
  const flags = `tp=${shape.tensor_parallel} pp=${shape.pipeline_parallel}`;
  const nodeWord = (n: number) => i18n.plural("deployOptions.nodeWord", n);
  if (needed === nodeCount) {
    return {
      fits: true,
      text: i18n.t("deployOptions.occupancyFits", { flags, nodes: nodeWord(nodeCount) }),
    };
  }
  if (needed > nodeCount) {
    return {
      fits: false,
      text: i18n.t("deployOptions.occupancyTooMany", {
        flags,
        nodes: nodeWord(nodeCount),
        needed,
        needs: nodeWord(needed),
      }),
    };
  }
  return {
    fits: false,
    text: i18n.t("deployOptions.occupancyTooFew", {
      flags,
      needed,
      nodes: nodeWord(nodeCount),
      spare: nodeCount - needed,
      needs: nodeWord(needed),
      count: nodeCount,
    }),
  };
}

/** Whether the recipe's engine reads the language-model knobs: tensor and
 * pipeline parallelism and a GPU memory fraction.
 *
 * A run that serves pictures, video, speech or music is a diffusion or audio server:
 * it has no rank layout to shape and maps no fraction, so the fields would be
 * controls wired to nothing, and the params they send would be noise in the
 * request. Absent is chat, as everywhere else `serves` is read.
 */
export function takesLlmParams(recipe: Pick<RecipeDetail, "serves">): boolean {
  const serves = recipe.serves || "chat";
  // A recogniser runs on vLLM, and a decision model on SGLang (Clef), both
  // taking a memory fraction and a context length like any language model;
  // speech and music servers take neither.
  return serves === "chat" || serves === "embedding" || serves === "transcription" || serves === "decision";
}

/** The `params` body a plan, a pre-flight and a create all get.
 *
 * Falls back to the recipe's own numbers so an unseeded form still sends what
 * it displays: previewing and deploying must be the same request, or the
 * preview is a description of some other deployment.
 */
export function deployParams(
  recipe: RecipeDetail,
  value: DeployOptionsValue,
): Record<string, unknown> {
  const declared = recipeParallelism(recipe);
  if (!takesLlmParams(recipe)) {
    // Nothing the form hides is sent: see `takesLlmParams`.
    return value.port !== undefined ? { port: value.port } : {};
  }
  return {
    tensor_parallel: value.tensor_parallel ?? declared.tensor_parallel,
    pipeline_parallel: value.pipeline_parallel ?? declared.pipeline_parallel,
    // Only a typed port is sent. The recipe's own stays with the recipe, where
    // the planner reads it as a preference; sending it here would pin it.
    ...(value.port !== undefined ? { port: value.port } : {}),
    // Same rule as the port: only a typed fraction is sent, so an empty field
    // means the recipe's own and not a copy of it frozen into the request.
    ...(value.gpu_memory_utilization !== undefined
      ? { gpu_memory_utilization: value.gpu_memory_utilization }
      : {}),
  };
}

/** Split a free-text args field into argv, respecting simple quoting. */
export function parseExtraArgs(raw: string): string[] {
  const matches = raw.match(/"[^"]*"|'[^']*'|\S+/g);
  if (!matches) return [];
  return matches.map((token) =>
    (token.startsWith('"') && token.endsWith('"')) || (token.startsWith("'") && token.endsWith("'"))
      ? token.slice(1, -1)
      : token,
  );
}

/** How an engine reads in the picker.
 *
 * The variant has to be here. Two variants of one engine — vllm and
 * vllm-b12x — are two different images with different kernels, and labelling
 * both "vllm · 0.1.0" gives the operator two identical options. "default" is
 * the absence of a variant, so it is the one that stays unsaid.
 */
export function engineLabel(engine: EngineSummary): string {
  const name = engine.variant && engine.variant !== "default"
    ? `${engine.engine}/${engine.variant}`
    : engine.engine;
  return `${name} · ${engine.version}`;
}

export interface EngineChoice {
  engine: EngineSummary;
  supported: boolean;
  /** Empty when supported; otherwise why this engine cannot run the recipe. */
  reason: string;
}

/** Every enabled engine with the backend's verdict on this recipe.
 *
 * The verdict comes from `recipe.engine_support`, which the API computes with
 * the same engine plugins that plan the deployment, so the picker offers
 * exactly what a deploy would accept. Older payloads without that field fall
 * back to the one rule the frontend can apply on its own: a `command:`
 * template is written in vLLM's flags.
 */
export function engineChoices(
  engines: EngineSummary[],
  recipe: RecipeDetail,
  i18n: Translator,
): EngineChoice[] {
  const support = new Map((recipe.engine_support ?? []).map((e) => [e.engine, e]));
  const hasCommand = Boolean(recipe.command && recipe.command.trim());

  return engines
    .filter((e) => e.enabled)
    .map((engine) => {
      // An engine with no published image cannot run anything, whatever it
      // says about the recipe: pulling it answers 403. It stays in the list
      // as an unavailable row rather than vanishing, because "the engine I
      // read about is missing" is the harder question to answer.
      if (engine.available === false) {
        return {
          engine,
          supported: false,
          reason: i18n.t("deployOptions.noImagePublished"),
        };
      }
      const reported = support.get(engine.engine);
      if (reported && !reported.supported) {
        return { engine, supported: false, reason: reported.reason };
      }
      // Whether this variant's image runs on this fleet's platforms (#172).
      // Only a known answer narrows the list: `unknown` is a node that has not
      // said what it is, and the plan decides then.
      const fit = recipe.fit;
      if (fit && fit.verdict !== "unknown" && !(fit.engines[engine.engine] ?? []).includes(engine.variant)) {
        return { engine, supported: false, reason: i18n.t("deployOptions.notForThisFleet") };
      }
      if (reported) {
        return { engine, supported: reported.supported, reason: reported.reason };
      }
      const supported = !hasCommand || engine.engine === "vllm";
      return {
        engine,
        supported,
        reason: supported ? "" : i18n.t("deployOptions.commandPinsVllm"),
      };
    });
}

/** What the plan says about the image being on this host, in one line.
 *
 * An absent image used to mean a silent multi-minute download once the deploy
 * had started; saying so here is the whole point of asking the plan.
 */
export function describeImagePresence(
  plan: Pick<DeployPlan, "image_present" | "image_size_bytes">,
  i18n: Translator,
): string {
  if (plan.image_present) {
    return plan.image_size_bytes
      ? i18n.t("deployOptions.imagePulledSize", { size: formatSize(plan.image_size_bytes) })
      : i18n.t("deployOptions.imagePulled");
  }
  const size = plan.image_size_bytes
    ? formatSize(plan.image_size_bytes)
    : i18n.t("deployOptions.severalGb");
  return i18n.t("deployOptions.imageMissing", { size });
}

/** What the plan says about the model being on this host, in one line.
 *
 * The same reason as the image above, but sharper: an absent image costs a
 * wait, an absent model is a create that will be refused outright. The plan
 * permits a missing model — it is a dry run — so this used to be the one
 * blocking condition the preview stayed silent about, and the operator met it
 * as a 400 after pressing Deploy.
 */
export function describeModelPresence(
  plan: Pick<DeployPlan, "model_present">,
  i18n: Translator,
): string {
  return i18n.t(plan.model_present ? "deployOptions.modelHere" : "deployOptions.modelMissing");
}

/** Where the engine reads the model from, for the engines that get a choice.
 *
 * llama.cpp is the only one today: `-hf` makes it download its own copy beside
 * the one already on the node, so the plan resolves the file and this says
 * which of the two happened — with the path, because that is the evidence.
 */
export function describeModelSource(
  plan: Pick<DeployPlan, "model_source" | "model_path">,
  i18n: Translator,
): string {
  if (plan.model_source !== "hf-cache") return i18n.t("deployOptions.sourceEngineDownload");
  return `${i18n.t("deployOptions.sourceCache")} · ${plan.model_path}`;
}

/** Engines that may actually run this recipe. */
export function eligibleEngines(
  engines: EngineSummary[],
  recipe: RecipeDetail,
  i18n: Translator,
): EngineSummary[] {
  return engineChoices(engines, recipe, i18n)
    .filter((c) => c.supported)
    .map((c) => c.engine);
}

/** The engine a deploy uses, as one dropdown.
 *
 *  Among the recipe's own fields — name, model, container, engine — rather
 *  than inside the folded "Deploy options" panel, where a recipe that runs on
 *  SGLang and vLLM looked as though it had no choice at all. Offers only what
 *  can run it (the same `engineChoices` the plan agrees with), and the
 *  recipe's own default first. */
export function EngineSelect({
  recipe,
  value,
  onChange,
}: {
  recipe: RecipeDetail;
  value: string | undefined;
  onChange: (engine: string | undefined) => void;
}) {
  const i18n = useI18n();
  const [engines, setEngines] = useState<EngineSummary[]>([]);
  const [readError, setReadError] = useState<string | null>(null);
  useEffect(() => {
    fetchEngines()
      .then((r) => {
        setEngines(r.engines);
        setReadError(null);
      })
      // The list already read stays: a failed read is not "no engines".
      .catch((e) => setReadError(e instanceof Error ? e.message : String(e)));
  }, []);
  const available = useMemo(() => eligibleEngines(engines, recipe, i18n), [engines, recipe, i18n]);
  return (
    <>
    <Select
      aria-label={i18n.t("deployOptions.engine")}
      data-testid="deploy-engine"
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value || undefined)}
      className="font-mono text-sm"
    >
      <option value="">
        {recipe.engine
          ? i18n.t("deployOptions.recipeDefaultEngine", {
              engine: recipe.variant ? `${recipe.engine}/${recipe.variant}` : recipe.engine,
            })
          : i18n.t("deployOptions.recipeDefault")}
      </option>
      {available.map((engine) => (
        <option key={engine.key} value={engine.key}>
          {engineLabel(engine)}
        </option>
      ))}
    </Select>
    {readError && <ErrorLine>{i18n.t("readErrors.failed", { what: i18n.t("readErrors.engines"), error: readError })}</ErrorLine>}
    </>
  );
}

/** How often the node list is read again while it cannot be read. */
const NODES_RETRY_MS = 5000;

export default function DeployOptions({
  recipe,
  value,
  onChange,
  onNodesUnreadable,
}: {
  recipe: RecipeDetail;
  value: DeployOptionsValue;
  onChange: (next: DeployOptionsValue) => void;
  /** Said whenever the nodes cannot be read and none are known: the form then
   *  has no nodes to pick, which is not the same as a cluster of one, so the
   *  caller holds the deploy. */
  onNodesUnreadable?: (unreadable: boolean) => void;
}) {
  const i18n = useI18n();
  const { t, plural } = i18n;
  const [engines, setEngines] = useState<EngineSummary[]>([]);
  const [models, setModels] = useState<string[]>([]);
  const [allNodes, setNodes] = useState<ClusterNode[]>([]);
  /** What could not be read, by list, each with the reason. A list read before
   *  stays on screen; only the failure is added. */
  const [readErrors, setReadErrors] = useState<{ engines?: string; models?: string; nodes?: string }>({});
  const noteRead = (what: "engines" | "models" | "nodes", error: unknown) =>
    setReadErrors((prev) => ({ ...prev, [what]: error === null ? undefined : error instanceof Error ? error.message : String(error) }));
  const [extraArgsText, setExtraArgsText] = useState("");
  // Free text rather than the number itself: a controlled number input snaps
  // an emptied field back to a digit, so clearing it to retype "2" would give
  // "12". The parent only ever hears whole numbers >= 1.
  const [tpText, setTpText] = useState("");
  const [ppText, setPpText] = useState("");
  // Empty is a choice here, not a half-typed number: it means "the recipe's
  // port, moved if taken". Anything typed that is not a port stays on screen
  // with an error and is not sent.
  const [portText, setPortText] = useState("");
  // The same contract for the memory fraction: empty is the recipe's.
  const [fractionText, setFractionText] = useState("");
  // Whether the operator has spoken about tensor width. The node-count
  // proposal below is for a form that is still showing the recipe's number;
  // once an operator has typed one, changing the node count must not quietly
  // replace it.
  const [tpTouched, setTpTouched] = useState(false);
  const [plan, setPlan] = useState<DeployPlan | null>(null);
  const [planBody, setPlanBody] = useState<DeployPlanRequest | null>(null);
  const [preflight, setPreflight] = useState<PreflightReport | null>(null);
  const [planning, setPlanning] = useState(false);
  const [planError, setPlanError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  // Which preview request is the latest. A change to the options bumps it, so
  // an answer to an older question is dropped instead of drawn as the answer.
  const previewSeq = useRef(0);
  const optionsKey = JSON.stringify(value);
  useEffect(() => {
    // A preview describes the options it was asked about; once they change it
    // is a stale answer, so it goes and the operator asks again.
    previewSeq.current += 1;
    setPlan(null);
    setPlanBody(null);
    setPreflight(null);
    setPlanError(null);
    setPlanning(false);
  }, [optionsKey]);

  const loadEngines = () =>
    fetchEngines()
      .then((r) => {
        setEngines(r.engines);
        noteRead("engines", null);
      })
      .catch((e) => noteRead("engines", e));
  const loadModels = () =>
    fetchModels()
      .then((m) => {
        setModels(m.map((entry) => entry.id));
        noteRead("models", null);
      })
      .catch((e) => noteRead("models", e));
  /** Which node read is the latest, and whether one is under way. An answer
   *  to an older read is dropped (a late failure must not put the error back
   *  after a success), and a timer tick does not start a read on top of one. */
  const nodesSeq = useRef(0);
  const nodesBusy = useRef(false);
  const loadNodes = (onlyIfIdle = false) => {
    if (onlyIfIdle && nodesBusy.current) return Promise.resolve();
    const mine = ++nodesSeq.current;
    nodesBusy.current = true;
    return fetchNodes()
      .then((list) => {
        if (mine !== nodesSeq.current) return;
        setNodes(list);
        noteRead("nodes", null);
      })
      .catch((e) => {
        if (mine === nodesSeq.current) noteRead("nodes", e);
      })
      .finally(() => {
        if (mine === nodesSeq.current) nodesBusy.current = false;
      });
  };
  const retryRead = { engines: loadEngines, models: loadModels, nodes: () => loadNodes() };

  useEffect(() => {
    void loadEngines();
    void loadModels();
    // read once when the options mount
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the loaders only set state and are new every render
  }, []);

  // The registry is read again each time the options open: a node switched
  // off meanwhile must stop being offered.
  useEffect(() => {
    void loadNodes();
    // read again when the options open
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the loader only sets state and is new every render
  }, [open]);
  // With no node list at all there is nothing to pick from, which the form
  // would otherwise draw as a cluster of one.
  const nodesUnreadable = readErrors.nodes !== undefined && allNodes.length === 0;
  // Deploy is off while there is no node list, so the read tries again on its
  // own rather than wait for somebody to find the button.
  useEffect(() => {
    if (!nodesUnreadable) return;
    const timer = setInterval(() => void loadNodes(true), NODES_RETRY_MS);
    return () => clearInterval(timer);
    // loadNodes only sets state
    // eslint-disable-next-line react-hooks/exhaustive-deps -- loadNodes is new every render; the timer follows nodesUnreadable alone
  }, [nodesUnreadable]);
  useEffect(() => {
    onNodesUnreadable?.(nodesUnreadable);
    return () => onNodesUnreadable?.(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the parent's callback is told when the state changes, not when it is redefined
  }, [nodesUnreadable]);

  // Control-only is what the configuration says, not what the node list lacks:
  // a list with no control row is also a registry that has not caught up. Read
  // from the config the app already holds; until it says otherwise it is auto.
  const appConfig = useConfig().config ?? getConfig();
  const controlOnly = appConfig.control_agent === "off";

  const declared = useMemo(() => recipeParallelism(recipe), [recipe]);
  const llm = takesLlmParams(recipe);

  // A registry of one (or zero, before the control node has registered
  // itself) has exactly one possible value for "which nodes take part" — the
  // control node, solo — so there is nothing for a selector to select.
  // A node that is not schedulable is never offered: the server would refuse
  // it. When it is the control node that is out, the operator picks among the
  // peers and the first one picked leads (rank 0).
  // In a control-only deployment a control row is a leftover of an earlier
  // run: never a node to pick, count or list as switched off.
  const offered = useMemo(
    () =>
      allNodes.filter(
        // A node awaiting approval is not offered or counted; neither is a
        // control-only deployment's leftover control row.
        (n) => n.state !== "awaiting_approval" && !(controlOnly && n.is_control_plane),
      ),
    [allNodes, controlOnly],
  );
  const nodes = offered;
  const controlRecord = useMemo(() => offered.find((n) => n.is_control_plane), [offered]);
  const controlNode = controlRecord && isSchedulable(controlRecord) ? controlRecord : undefined;
  // No control node leading is the same case whether its row is switched off or
  // the deployment is control-only: the world size is the nodes picked.
  const controlExcluded = offered.length > 0 && !controlNode && (!!controlRecord || controlOnly);
  const otherNodes = useMemo(() => offered.filter((n) => !n.is_control_plane && isSchedulable(n)), [offered]);
  const hiddenNodes = useMemo(() => offered.filter((n) => !isSchedulable(n)), [offered]);

  // Seed from the recipe, once per recipe. Seeding the *parent's* value —
  // rather than only the text on screen — is the point: the plan, the
  // pre-flight and the create all read it, so a form that displayed 2 while
  // sending nothing would preview a deployment nobody asked for.
  //
  // The nodes are seeded the same way, once the registry has answered: the
  // peers the recipe's shape occupies, ticked. One effect rather than two,
  // because both write the parent's value and two writes in one commit would
  // each start from the same stale `value` and the second would drop the first.
  const seededFor = useRef<string | null>(null);
  // Which recipe the nodes were seeded for, and under which control-only reading.
  const nodesSeededRecipe = useRef<string | null>(null);
  const nodesSeededControlOnly = useRef<boolean | null>(null);
  // The array the seed wrote, so an edit by the operator is told apart from it.
  const nodesEdited = useRef(false);
  useEffect(() => {
    let next: DeployOptionsValue | null = null;
    if (seededFor.current !== recipe.id) {
      seededFor.current = recipe.id;
      nodesSeededRecipe.current = null;
      nodesSeededControlOnly.current = null;
      nodesEdited.current = false;
      setTpText(String(declared.tensor_parallel));
      setPpText(String(declared.pipeline_parallel));
      setTpTouched(false);
      setPortText("");
      setFractionText("");
      next = {
        ...value,
        ...declared,
        nodes: undefined,
        port: undefined,
        gpu_memory_utilization: undefined,
      };
    }
    // Once per recipe. The config may land after the nodes, flipping control-only
    // on; that re-seeds only while the operator has not chosen nodes of their own.
    const sameRecipe = nodesSeededRecipe.current === recipe.id;
    const flipped = sameRecipe && nodesSeededControlOnly.current !== controlOnly;
    const untouched = !nodesEdited.current;
    if (nodes.length > 0 && (!sameRecipe || (flipped && untouched))) {
      nodesSeededRecipe.current = recipe.id;
      nodesSeededControlOnly.current = controlOnly;
      if (controlExcluded) {
        const chosen = defaultWithoutControl(nodes, declared);
        if (chosen.length > 0) {
          // Fewer nodes than the shape wants: propose one that fits, so the
          // form is consistent rather than refused at Preview.
          const fits = proposeParallelism(chosen.length, declared);
          if (occupancy(fits) !== occupancy(declared)) {
            setTpText(String(fits.tensor_parallel));
            setPpText(String(fits.pipeline_parallel));
            next = { ...(next ?? value), nodes: chosen, ...fits };
          } else {
            next = { ...(next ?? value), nodes: chosen };
          }
        }
      } else {
        const peers = defaultPeers(nodes, declared);
        if (peers.length > 0 && controlNode) {
          next = { ...(next ?? value), nodes: [controlNode.address, ...peers] };
        }
      }
    }
    // A node named earlier that is no longer offered (switched off, forgotten)
    // is dropped, and the form is brought back to something the server accepts.
    if (nodes.length > 0) {
      const allowed = new Set([...(controlNode ? [controlNode.address] : []), ...otherNodes.map((n) => n.address)]);
      const held = (next ?? value).nodes;
      if (held && held.some((a) => !allowed.has(a))) {
        const peersLeft = held.filter((a) => allowed.has(a) && a !== controlNode?.address);
        const chosen = controlExcluded
          ? peersLeft.length > 0
            ? peersLeft
            : defaultWithoutControl(nodes, declared)
          : peersLeft.length > 0 && controlNode
            ? [controlNode.address, ...peersLeft]
            : undefined;
        const count = controlExcluded ? Math.max(1, chosen?.length ?? 1) : 1 + peersLeft.length;
        const fits = proposeParallelism(count, {
          tensor_parallel: (next ?? value).tensor_parallel ?? declared.tensor_parallel,
          pipeline_parallel: (next ?? value).pipeline_parallel ?? declared.pipeline_parallel,
        });
        setTpText(String(fits.tensor_parallel));
        setPpText(String(fits.pipeline_parallel));
        next = { ...(next ?? value), nodes: chosen && chosen.length > 0 ? chosen : undefined, ...fits };
      }
    }
    if (next) onChange(next);
    // Deliberately only `recipe.id` and the registry: `value` and `onChange`
    // are read fresh from the render that changed it, and re-running on every
    // value change would undo the operator's own edits on the next keystroke.
  // eslint-disable-next-line react-hooks/exhaustive-deps -- seeded once per recipe and registry; value and onChange are read from the render that changed them
  }, [recipe.id, nodes, controlOnly]);

  /** What the form is currently asking for, whether or not the parent kept it. */
  const shape: Parallelism = {
    tensor_parallel: value.tensor_parallel ?? declared.tensor_parallel,
    pipeline_parallel: value.pipeline_parallel ?? declared.pipeline_parallel,
  };

  const choices = useMemo(() => engineChoices(engines, recipe, i18n), [engines, recipe, i18n]);
  const unavailable = useMemo(() => choices.filter((c) => !c.supported), [choices]);

  const selectedAddresses = useMemo(() => new Set(value.nodes ?? []), [value.nodes]);
  const pickedPeers = otherNodes.filter((n) => selectedAddresses.has(n.address)).length;
  const worldSize = controlExcluded ? Math.max(1, pickedPeers) : 1 + pickedPeers;
  // Live, so the mismatch is on screen before Preview is pressed rather than
  // arriving as a 400 afterwards. The server is still the one that decides.
  const fit = describeOccupancy(shape, worldSize, i18n);

  const toggleNode = (address: string) => {
    // An emptied selection is an edit too: the operator chose it.
    nodesEdited.current = true;
    const next = new Set(selectedAddresses);
    if (next.has(address)) next.delete(address);
    else next.add(address);
    // Solo is "no peers picked", not "nothing in the set". The set always
    // holds the control node's own address once anything has been picked, so
    // testing the set for emptiness never fired: unticking the last peer left
    // `nodes: [<control address>]` behind, which is a *cluster of one* — it
    // plans with the machine's LAN address instead of 127.0.0.1 and carries
    // the multi-node warning, for a deployment the operator asked to be solo.
    let peers = otherNodes.filter((n) => next.has(n.address)).map((n) => n.address);
    if (controlExcluded) {
      // No fixed leader: the one already leading keeps rank 0, and a node
      // ticked later joins behind it.
      const held = (value.nodes ?? []).filter((a) => peers.includes(a));
      peers = [...held, ...peers.filter((a) => !held.includes(a))];
    }
    // The control node is never deselectable, so it always leads the list —
    // and always at rank 0, since the plan assigns ranks by array order.
    const ordered = [...(controlNode ? [controlNode.address] : []), ...peers];
    // `undefined`, not `[]`: a solo deploy is the one that names no nodes.
    const chosen = peers.length === 0 ? undefined : ordered;
    const count = controlExcluded ? Math.max(1, peers.length) : peers.length + 1;
    // Propose a shape that fits the new count. Ticking a peer used to leave
    // the form asking for two nodes with a tp of 1, which the server refuses
    // — and no control here could raise it, so the tick was a dead end.
    const proposed = tpTouched ? shape : proposeParallelism(count, shape);
    setTpText(String(proposed.tensor_parallel));
    setPpText(String(proposed.pipeline_parallel));
    onChange({ ...value, nodes: chosen, ...proposed });
  };

  /** Take a typed parallelism value, if it is one. Text that is not a whole
   *  number >= 1 stays on screen and is not sent: half-typed input is not an
   *  instruction, and a form that "corrected" it would fight the operator. */
  const editParallelism = (key: keyof Parallelism, raw: string) => {
    if (key === "tensor_parallel") {
      setTpText(raw);
      setTpTouched(true);
    } else {
      setPpText(raw);
    }
    const parsed = Number.parseInt(raw, 10);
    if (!/^\d+$/.test(raw.trim()) || !Number.isFinite(parsed) || parsed < 1) return;
    onChange({ ...value, [key]: parsed });
  };

  const preferredPort = recipePort(recipe);
  const portInvalid = portText.trim() !== "" && parsePort(portText) === undefined;
  // Unlike parallelism, the last good value is not kept: "8000" typed on the
  // way to "80001" would otherwise stay pinned under an error that says the
  // field holds no port. Text that is not a port sends none.
  const editPort = (raw: string) => {
    setPortText(raw);
    onChange({ ...value, port: parsePort(raw) });
  };

  const preferredFraction = recipeFraction(recipe);
  const fractionInvalid = fractionText.trim() !== "" && parseFraction(fractionText) === undefined;
  const editFraction = (raw: string) => {
    setFractionText(raw);
    onChange({ ...value, gpu_memory_utilization: parseFraction(raw) });
  };

  const preview = async () => {
    const seq = ++previewSeq.current;
    setPlanning(true);
    setPlanError(null);
    setPlan(null);
    setPreflight(null);
    const body = {
      recipe_id: recipe.id,
      engine: value.engine || undefined,
      model: value.model || undefined,
      extra_args: value.extra_args ?? [],
      nodes: value.nodes?.length ? value.nodes : undefined,
      // The same body the deploy sends — see `deployParams`.
      params: deployParams(recipe, value),
    };
    setPlanBody(body);
    try {
      const result = await planDeployment(body);
      if (seq !== previewSeq.current) return;
      setPlan(result);
    } catch (e) {
      if (seq !== previewSeq.current) return;
      setPlanError(e instanceof Error ? e.message : t("deployOptions.previewFailed"));
      setPlanning(false);
      return;
    }
    // The pre-flight is the same question against the real nodes, so it is
    // asked here rather than after a deploy has already started downloading.
    // It can fail on its own without costing the operator the preview.
    try {
      const report = await runPreflight(body);
      if (seq === previewSeq.current) setPreflight(report);
    } catch {
      if (seq === previewSeq.current) setPreflight(null);
    } finally {
      if (seq === previewSeq.current) setPlanning(false);
    }
  };
  return (
    <div className="px-6 pt-5">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-2 text-[14px] font-medium text-muted hover:text-text transition-colors"
        aria-expanded={open}
      >
        <ChevronDown size={16} className={`transition-transform ${open ? "rotate-180" : ""}`} />
        {t("deployOptions.heading")}
      </button>
      {(["engines", "models", "nodes"] as const).map((what) =>
        readErrors[what] ? (
          <ErrorLine key={what} data-testid={`deploy-read-error-${what}`}>
            {t("readErrors.failed", { what: t(`readErrors.${what}`), error: readErrors[what] })}
            {what === "nodes" && nodesUnreadable ? ` ${t("readErrors.nodesHeld")}` : ""}{" "}
            <Button size="sm" variant="ghost" onClick={() => void retryRead[what]()} data-testid={`deploy-read-retry-${what}`}>
              {t("readErrors.retry")}
            </Button>
          </ErrorLine>
        ) : null,
      )}

      {open && (
        <div className="mt-4 space-y-5 p-4 rounded-sm bg-bg border border-line">
          {/* Two columns on a laptop, one on a phone: every field here is a
              single control, so a wide window fits two side by side and a
              390px one fits exactly one. */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Field label={t("deployOptions.modelOverride")}>
              {(control) => (
                <>
                  <Input
                    {...control}
                    mono
                    list="deploy-model-options"
                    type="text"
                    data-testid="deploy-model"
                    value={value.model ?? ""}
                    placeholder={recipe.model || t("deployOptions.modelPlaceholder")}
                    onChange={(e) => onChange({ ...value, model: e.target.value || undefined })}
                  />
                  <datalist id="deploy-model-options">
                    {models.map((id) => (
                      <option key={id} value={id} />
                    ))}
                  </datalist>
                </>
              )}
            </Field>

            <Field
              label={t("deployPort.label")}
              hint={t("deployPort.hint")}
              error={portInvalid ? t("deployPort.invalid") : undefined}
            >
              {(control) => (
                <Input
                  {...control}
                  mono
                  type="text"
                  inputMode="numeric"
                  data-testid="deploy-port"
                  value={portText}
                  placeholder={
                    preferredPort !== undefined ? String(preferredPort) : t("deployPort.auto")
                  }
                  onChange={(e) => editPort(e.target.value)}
                />
              )}
            </Field>

            {llm && (
              <Field
                label={t("memoryBudget.label")}
                hint={t("memoryBudget.hint")}
                error={fractionInvalid ? t("memoryBudget.invalid") : undefined}
              >
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="text"
                    inputMode="decimal"
                    data-testid="deploy-gpu-memory"
                    value={fractionText}
                    placeholder={
                      preferredFraction !== undefined
                        ? String(preferredFraction)
                        : t("memoryBudget.auto")
                    }
                    onChange={(e) => editFraction(e.target.value)}
                  />
                )}
              </Field>
            )}

            {unavailable.length > 0 && (
              <ul className="md:col-span-2 space-y-1" data-testid="engines-unavailable">
                {unavailable.map(({ engine, reason }) => (
                  <li key={engine.key} className="flex items-start gap-1.5 text-[13px] text-muted">
                    <AlertCircle size={13} className="shrink-0 mt-0.5" />
                    <span>
                      {reason
                        ? t("deployOptions.unavailableWhy", { engine: engine.key, reason })
                        : t("deployOptions.unavailable", { engine: engine.key })}
                    </span>
                  </li>
                ))}
              </ul>
            )}

            <Field
              className="md:col-span-2"
              label={t("deployOptions.extraArgs")}
              hint={t("deployOptions.extraArgsNote")}
            >
              {(control) => (
                <Input
                  {...control}
                  mono
                  type="text"
                  data-testid="deploy-extra-args"
                  value={extraArgsText}
                  placeholder={t("deployOptions.extraArgsPlaceholder")}
                  onChange={(e) => {
                    setExtraArgsText(e.target.value);
                    onChange({ ...value, extra_args: parseExtraArgs(e.target.value) });
                  }}
                />
              )}
            </Field>
          </div>

          {llm && <div data-testid="deploy-parallelism" className="space-y-2">
            <span className="block text-[13px] font-medium">{t("deployOptions.parallelism")}</span>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <Field label={t("deployOptions.tensorParallel")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    data-testid="deploy-tensor-parallel"
                    value={tpText}
                    onChange={(e) => editParallelism("tensor_parallel", e.target.value)}
                  />
                )}
              </Field>
              <Field label={t("deployOptions.pipelineParallel")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    data-testid="deploy-pipeline-parallel"
                    value={ppText}
                    onChange={(e) => editParallelism("pipeline_parallel", e.target.value)}
                  />
                )}
              </Field>
            </div>
            <p
              className={`text-[13px] leading-snug ${fit.fits ? "text-muted" : "text-warn"}`}
              data-testid="deploy-occupancy"
            >
              {fit.text}
            </p>
          </div>}

          {nodes.length > 0 && !controlNode && otherNodes.length === 0 && (
            <p className="text-[13px] text-warn" data-testid="deploy-no-schedulable">
              {t("deployOptions.noSchedulable")}
            </p>
          )}

          {(controlNode || controlExcluded ? otherNodes.length >= 1 : nodes.length >= 2) && (
            <div data-testid="deploy-node-selector" className="space-y-2">
              <span className="text-[13px] font-medium">{t("deployOptions.nodes")}</span>
              {/* A node is a name and an address, which together are wider
                  than a phone: each row wraps rather than clipping. */}
              <div
                className="flex flex-col gap-2 p-2 rounded-sm bg-surface border border-line"
                data-testid="deploy-nodes"
              >
                {controlNode && (
                  <label className="flex items-start gap-2 text-[14px] opacity-70">
                    <input type="checkbox" checked disabled className="shrink-0 mt-1" />
                    <span className="flex flex-wrap items-baseline gap-x-2 min-w-0">
                      <span className="break-words">{controlNode.name}</span>
                      <span className="font-mono text-[13px] text-muted break-all">
                        {controlNode.address}
                      </span>
                      <span className="text-[13px] text-muted">
                        {t("deployOptions.controlNode")}
                      </span>
                    </span>
                  </label>
                )}
                {otherNodes.map((node) => (
                  <label key={node.id} className="flex items-start gap-2 text-[14px]">
                    <input
                      type="checkbox"
                      className="shrink-0 mt-1"
                      checked={selectedAddresses.has(node.address)}
                      // Without the control node a run needs one of these.
                      disabled={controlExcluded && pickedPeers === 1 && selectedAddresses.has(node.address)}
                      onChange={() => toggleNode(node.address)}
                    />
                    <span className="flex flex-wrap items-baseline gap-x-2 min-w-0">
                      <span className="break-words">{node.name}</span>
                      <span className="font-mono text-[13px] text-muted break-all">
                        {node.address}
                      </span>
                    </span>
                  </label>
                ))}
              </div>
              <p className="text-[13px] text-muted" data-testid="deploy-world-size">
                {plural("deployOptions.worldSize", worldSize, { last: worldSize - 1 })}
              </p>
            </div>
          )}

          {hiddenNodes.length > 0 && (
            <p className="text-[13px] text-muted" data-testid="deploy-hidden-nodes">
              {t("deployOptions.notSchedulableHidden", { names: hiddenNodes.map((n) => n.name).join(", ") })}
            </p>
          )}

          <Button size="sm" icon={Eye} loading={planning} onClick={preview}>
            {t("deployOptions.preview")}
          </Button>

          {planError && <ErrorLine data-testid="deploy-plan-error">{planError}</ErrorLine>}

          {plan && (
            <div className="space-y-3 text-[14px]" data-testid="deploy-plan">
              {/* References and commands are long and unbreakable, so the plan
                  scrolls inside its own box rather than widening the drawer. */}
              <div className="overflow-x-auto">
                <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 min-w-[18rem]">
                  <dt className="text-muted">{t("deployOptions.engine")}</dt>
                  <dd className="font-mono">
                    {plan.engine}/{plan.variant}
                  </dd>
                  <dt className="text-muted">{t("deployOptions.image")}</dt>
                  <dd className="font-mono break-all">{plan.image_ref}</dd>
                  <dt className="text-muted">{t("deployOptions.onThisHost")}</dt>
                  <dd className={plan.image_present ? "font-mono" : "font-mono text-warn"}>
                    {describeImagePresence(plan, i18n)}
                  </dd>
                  <dt className="text-muted">{t("deployOptions.model")}</dt>
                  <dd className="font-mono break-all">
                    {plan.model || t("deployOptions.fromCommand")}
                  </dd>
                  {plan.model && (
                    <>
                      <dt className="text-muted">{t("deployOptions.inCatalogue")}</dt>
                      <dd
                        className={plan.model_present ? "font-mono" : "font-mono text-warn"}
                        data-testid="deploy-plan-model-presence"
                      >
                        {describeModelPresence(plan, i18n)}
                      </dd>
                    </>
                  )}
                  {plan.model_source && (
                    <>
                      <dt className="text-muted">{t("deployOptions.servedFrom")}</dt>
                      <dd
                        className={
                          plan.model_source === "hf-cache"
                            ? "font-mono break-all"
                            : "font-mono break-all text-warn"
                        }
                        data-testid="deploy-plan-model-source"
                      >
                        {describeModelSource(plan, i18n)}
                      </dd>
                    </>
                  )}
                  <dt className="text-muted">{t("deployOptions.port")}</dt>
                  <dd className="font-mono" data-testid="deploy-plan-port">
                    {plan.port}
                    {value.port === undefined &&
                      preferredPort !== undefined &&
                      plan.port !== preferredPort && (
                        <span className="text-warn">
                          {` · ${t("deployPort.moved", { port: preferredPort })}`}
                        </span>
                      )}
                  </dd>
                  {plan.mods.length > 0 && (
                    <>
                      <dt className="text-muted">{t("deployOptions.mods")}</dt>
                      <dd className="font-mono break-all">{plan.mods.join(", ")}</dd>
                    </>
                  )}
                </dl>
                {plan.compact_before_launch && (
                  <p className="mt-2 text-[12.5px] text-muted" data-testid="deploy-plan-compaction">
                    {t("memorySettings.previewCompact")}
                  </p>
                )}
              </div>

              {(plan.memory_budget ?? []).map((entry) => {
                const shared = entry.holders.length > 0;
                // Offered only where it would change the answer: a fraction
                // engine asking for more than is left, with something left.
                const suggest =
                  plan.gpu_memory_utilization != null &&
                  entry.fits === false &&
                  entry.max_fraction !== null &&
                  entry.max_fraction > 0
                    ? entry.max_fraction.toFixed(2)
                    : null;
                return (
                  <div key={entry.key} className="space-y-1.5">
                    {shared && (
                      <p
                        className={`flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px] ${
                          entry.fits === false ? "text-warn" : "text-muted"
                        }`}
                        data-testid="deploy-memory-budget"
                      >
                        <span>{describeBudget(entry, i18n)}</span>
                        {suggest !== null && (
                          <Button
                            size="sm"
                            variant="ghost"
                            data-testid="deploy-memory-apply"
                            onClick={() => editFraction(suggest)}
                          >
                            {t("memoryBudget.apply", { max: suggest })}
                          </Button>
                        )}
                      </p>
                    )}
                    <MemoryBar entry={entry} />
                  </div>
                );
              })}

              {plan.warnings.map((warning) => (
                <p key={warning} className="text-[13px] text-warn">
                  {warning}
                </p>
              ))}

              {preflight && <PreflightPanel report={preflight} onUseFraction={editFraction} />}

              <div>
                <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-muted mb-1">
                  {t("deployOptions.command")}
                </p>
                <pre className="p-3 rounded-sm bg-surface border border-line text-[12.5px] font-mono overflow-x-auto whitespace-pre-wrap break-words">
                  {plan.launch_command}
                </pre>
              </div>

              <div>
                <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-muted mb-1">
                  {t("deployOptions.container")}
                </p>
                <p className="font-mono text-[13px] text-muted">
                  {t(
                    plan.container.privileged
                      ? "deployOptions.privileged"
                      : "deployOptions.unprivileged",
                  )}
                  {plan.container.network_host ? ` · ${t("deployOptions.networkHost")}` : ""}
                  {plan.container.ipc_host ? ` · ${t("deployOptions.ipcHost")}` : ""}
                  {` · ${t("deployOptions.shm", { gb: plan.container.shm_size_gb })}`}
                </p>
                {planEnvNames(plan).length > 0 && (
                  <p className="mt-1 text-[12.5px] text-muted" data-testid="deploy-plan-env">
                    <span>{t("deployOptions.environment")}</span>{" "}
                    <span className="font-mono break-all">{planEnvNames(plan).join(", ")}</span>
                  </p>
                )}
                {planMounts(plan).length > 0 && (
                  <div className="mt-1 text-[12.5px] text-muted" data-testid="deploy-plan-mounts">
                    <p>{t("deployOptions.mounts")}</p>
                    {planMounts(plan).map(([host, inside]) => (
                      <p key={host} className="font-mono break-all">
                        {`${host} → ${inside}`}
                      </p>
                    ))}
                  </div>
                )}
              </div>

              {planBody && <KubernetesPreview body={planBody} />}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
