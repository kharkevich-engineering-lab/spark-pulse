/** Deploy options — where the run goes, its engine, the rarer options under a
fold, and a dry-run preview.

The preview sits beside the form and follows it: it calls
POST /api/deployments/plan, which resolves the engine, image ref, model and the
exact command that would run, so the operator sees it before deploying.

The engine picker is limited to engines that can actually run this recipe: a v1
recipe carries a vLLM `command` template and therefore pins itself to vLLM.
*/

import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n, type Translator } from "@/lib/i18n";
import { getConfig, useConfig } from "@/lib/config";
import { ApiError, failureText, fetchEngines, fetchModels, fetchNodes, fetchPlacement, memoryRefusal, planDeployment, runPreflight } from "@/lib/api";
import { KubernetesPreview } from "@/components/KubernetesPreview";
import type {
  ClusterNode,
  MemoryTidy,
  DeployPlan,
  DeployPlanRequest,
  EngineSummary,
  MemoryBudget,
  Placement,
  PreflightReport,
  RecipeDetail,
} from "@/lib/types";
import { RefreshCw, Rocket } from "lucide-react";
import { Button, ErrorLine, Field, Fold, Input, Section, Select, Tip } from "@/ui";
import { cn, formatSize } from "@/lib/utils";
import { isSchedulable } from "@/lib/nodeRole";
import MemoryBar from "@/components/MemoryBar";
import PreflightPanel from "@/components/PreflightPanel";

/** How long a changed field waits before the node choice is asked again. */
export const PLACEMENT_DEBOUNCE_MS = 500;

export interface DeployOptionsValue {
  engine?: string;
  model?: string;
  extra_args?: string[];
  /** `auto` (the default) lets the control plane choose the node; `manual`
   *  sends `nodes`, the ones the operator ticked. */
  nodeMode?: "auto" | "manual";
  /** The nodes the operator picked, leader first. Read only in `manual`. */
  nodes?: string[];
  /** Where automatic resolved to, once. It is what is sent, so the preview,
   *  the pre-flight and the create all name the node that was shown. */
  placed?: string[];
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

/** The nodes a request names: the operator's pick, or where automatic resolved
 *  to. Undefined names none, and the control plane chooses at create. */
export function requestNodes(value: DeployOptionsValue): string[] | undefined {
  const named = value.nodeMode === "manual" ? value.nodes : value.placed;
  return named?.length ? named : undefined;
}

/** True when `requestNodes` is only what Automatic showed, so the server
 *  chooses again at create. A node the operator ticked is never marked. */
export function requestAutomatic(value: DeployOptionsValue): true | undefined {
  return value.nodeMode !== "manual" && requestNodes(value) ? true : undefined;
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

/** Where automatic would go and why, in one line the operator can check. */
export function describePlacement(placement: Placement, i18n: Translator): string {
  const { t } = i18n;
  if (placement.nodes.length > 1) {
    return t("deployOptions.autoSpans", {
      nodes: placement.labels.join(", "),
      count: placement.nodes.length,
    });
  }
  const chosen = placement.candidates.find((c) => c.address === placement.nodes[0]);
  const parts: string[] = [];
  if (chosen?.left_bytes != null) parts.push(t("deployOptions.autoLeft", { size: formatSize(chosen.left_bytes) }));
  else if (chosen?.free_bytes != null) parts.push(t("deployOptions.autoFree", { size: formatSize(chosen.free_bytes) }));
  else parts.push(t("deployOptions.autoUnknown"));
  if (chosen?.ready) parts.push(t("deployOptions.autoHas"));
  if (chosen?.broken_memory) parts.push(t("deployOptions.autoBroken"));
  const skipped = placement.candidates.filter(
    (c) => c.address !== placement.nodes[0] && c.broken_memory && c.readable && c.fits,
  );
  if (skipped.length > 0 && !chosen?.broken_memory) {
    return `${placement.labels[0]}: ${parts.join(", ")}; ${t("deployOptions.autoSkipped", { nodes: skipped.map((c) => c.label).join(", ") })}`;
  }
  return `${placement.labels[0]}: ${parts.join(", ")}`;
}

/** The occupancy line: how many nodes this shape uses, against how many are
 *  chosen. The server is still the one that refuses. */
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

/** The engine a deploy uses, as one dropdown: only what can run the recipe
 *  (the same `engineChoices` the plan agrees with), its own default first. */
function EngineSelect({
  recipe,
  engines,
  value,
  onChange,
  ...control
}: {
  recipe: RecipeDetail;
  engines: EngineSummary[];
  value: string | undefined;
  onChange: (engine: string | undefined) => void;
  id?: string;
}) {
  const { t } = useI18n();
  return (
    <Select
      {...control}
      data-testid="deploy-engine"
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value || undefined)}
      className="font-mono text-sm"
    >
      <option value="">
        {recipe.engine
          ? t("deployOptions.recipeDefaultEngine", {
              engine: recipe.variant ? `${recipe.engine}/${recipe.variant}` : recipe.engine,
            })
          : t("deployOptions.recipeDefault")}
      </option>
      {engines.map((engine) => (
        <option key={engine.key} value={engine.key}>
          {engineLabel(engine)}
        </option>
      ))}
    </Select>
  );
}

/** The engines that cannot run the recipe, one line per reason. */
function unavailableByReason(choices: EngineChoice[]): [string, string[]][] {
  const by = new Map<string, string[]>();
  for (const { engine, supported, reason } of choices) {
    if (!supported) by.set(reason, [...(by.get(reason) ?? []), engine.key.replace(/\/default$/, "")]);
  }
  return [...by];
}

/** How often the node list is read again while it cannot be read. */
const NODES_RETRY_MS = 5000;
/** How long the options rest before the preview is asked again. */
const PREVIEW_DEBOUNCE_MS = 500;

export default function DeployOptions({
  recipe,
  value,
  onChange,
  onDeploy,
  deploying = false,
  held,
  children,
}: {
  recipe: RecipeDetail;
  value: DeployOptionsValue;
  onChange: (next: DeployOptionsValue) => void;
  onDeploy: () => void;
  deploying?: boolean;
  /** Why Deploy is off, said under it; nothing when it is on. */
  held?: React.ReactNode;
  /** What goes under the form, in its column: the recipe's own details. */
  children?: React.ReactNode;
}) {
  const i18n = useI18n();
  const { t, plural } = i18n;
  const [engines, setEngines] = useState<EngineSummary[]>([]);
  const [models, setModels] = useState<string[]>([]);
  const [allNodes, setNodes] = useState<ClusterNode[]>([]);
  const [nodesAnswered, setNodesAnswered] = useState(false);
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
  /** The shape Automatic uses: the recipe's, or the last one typed. */
  const [typedShape, setTypedShape] = useState<Parallelism | null>(null);
  const [plan, setPlan] = useState<DeployPlan | null>(null);
  const [planBody, setPlanBody] = useState<DeployPlanRequest | null>(null);
  const [preflight, setPreflight] = useState<PreflightReport | null>(null);
  // What a tidy answered, by node: held here so it outlives the pre-flight being asked again.
  const [tidied, setTidied] = useState<Record<string, MemoryTidy>>({});
  const [planning, setPlanning] = useState(false);
  const [planError, setPlanError] = useState<string | null>(null);
  // The server refused this very plan, for a reason nobody can deploy past
  // (memory can be: it has its own "deploy anyway").
  const [planRefused, setPlanRefused] = useState(false);
  const [open, setOpen] = useState(false);
  // Which preview request is the latest. A change to the options bumps it, so
  // an answer to an older question is dropped instead of drawn as the answer.
  const previewSeq = useRef(0);
  const optionsKey = JSON.stringify({ ...value, placed: undefined });
  useEffect(() => {
    // What a tidy answered belongs to the options it was asked under.
    setTidied({});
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
        setNodesAnswered(true);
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
  // eslint-disable-next-line react-hooks/exhaustive-deps -- the loaders only set state; the read is for mount
  }, []);

  // The registry is read for each recipe, and again when the options open: a
  // node switched off meanwhile must stop being offered.
  useEffect(() => {
    void loadNodes();
  // eslint-disable-next-line react-hooks/exhaustive-deps -- loadNodes only sets state; the read follows the recipe and `open`
  }, [recipe.id, open]);
  // With no node list at all there is nothing to pick from, which the form
  // would otherwise draw as a cluster of one.
  const nodesRead = nodesAnswered || readErrors.nodes !== undefined;
  const nodesUnreadable = readErrors.nodes !== undefined && allNodes.length === 0;
  // Deploy is off while there is no node list, so the read tries again on its
  // own rather than wait for somebody to find the button.
  useEffect(() => {
    if (!nodesUnreadable) return;
    const timer = setInterval(() => void loadNodes(true), NODES_RETRY_MS);
    return () => clearInterval(timer);
    // loadNodes only sets state
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the timer follows nodesUnreadable alone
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
  const otherNodes = useMemo(() => offered.filter((n) => !n.is_control_plane && isSchedulable(n)), [offered]);
  const hiddenNodes = useMemo(() => offered.filter((n) => !isSchedulable(n)), [offered]);

  // Seed from the recipe, once per recipe. Seeding the *parent's* value —
  // rather than only the text on screen — is the point: the plan, the
  // pre-flight and the create all read it, so a form that displayed 2 while
  // sending nothing would preview a deployment nobody asked for.
  //
  // The nodes are not seeded: a form that names none is automatic, and the
  // control plane chooses (see `resolve_placement`). A node the operator picked
  // is checked against the registry in the same effect, because two effects
  // writing the parent's value in one commit would each start from the same
  // stale `value` and the second would drop the first.
  const seededFor = useRef<string | null>(null);
  useEffect(() => {
    let next: DeployOptionsValue | null = null;
    if (seededFor.current !== recipe.id) {
      seededFor.current = recipe.id;
      setTpText(String(declared.tensor_parallel));
      setPpText(String(declared.pipeline_parallel));
      setTypedShape(null);
      setPortText("");
      setFractionText("");
      next = {
        ...value,
        ...declared,
        nodeMode: "auto",
        nodes: undefined,
        placed: undefined,
        port: undefined,
        gpu_memory_utilization: undefined,
      };
    }
    // A node the operator picked that is no longer offered (switched off,
    // forgotten) is dropped; with none left the form goes back to automatic.
    if (nodes.length > 0 && (next ?? value).nodeMode === "manual") {
      const allowed = new Set([...(controlNode ? [controlNode.address] : []), ...otherNodes.map((n) => n.address)]);
      const held = (next ?? value).nodes ?? [];
      if (held.some((a) => !allowed.has(a))) {
        const left = held.filter((a) => allowed.has(a));
        const fits = proposeParallelism(Math.max(1, left.length), {
          tensor_parallel: (next ?? value).tensor_parallel ?? declared.tensor_parallel,
          pipeline_parallel: (next ?? value).pipeline_parallel ?? declared.pipeline_parallel,
        });
        setTpText(String(fits.tensor_parallel));
        setPpText(String(fits.pipeline_parallel));
        next = left.length > 0
          ? { ...(next ?? value), nodes: left, ...fits }
          : { ...(next ?? value), nodeMode: "auto", nodes: undefined, ...declared };
      }
    }
    if (next) onChange(next);
    // Deliberately only `recipe.id` and the registry: `value` and `onChange`
    // are read fresh from the render that changed it, and re-running on every
    // value change would undo the operator's own edits on the next keystroke.
  // eslint-disable-next-line react-hooks/exhaustive-deps -- seeded once per recipe and registry; value and onChange are read from the render that changed them
  }, [recipe.id, nodes]);

  /** What the form is currently asking for, whether or not the parent kept it. */
  const shape: Parallelism = {
    tensor_parallel: value.tensor_parallel ?? declared.tensor_parallel,
    pipeline_parallel: value.pipeline_parallel ?? declared.pipeline_parallel,
  };

  const choices = useMemo(() => engineChoices(engines, recipe, i18n), [engines, recipe, i18n]);
  const eligible = useMemo(() => choices.filter((c) => c.supported).map((c) => c.engine), [choices]);
  const unavailable = useMemo(() => unavailableByReason(choices), [choices]);

  const manual = value.nodeMode === "manual";
  const picked = manual ? (value.nodes ?? []) : [];
  // A recipe that cannot span nodes picks exactly one; any other picks as many
  // as the shape needs, and the shape follows the count.
  const oneNodeRecipe = recipe.solo_only === true;
  const choosable = (controlNode ? 1 : 0) + otherNodes.length;
  const pickable = choosable >= 2;
  const onlyNode = choosable === 1 ? (controlNode ?? otherNodes[0]) : undefined;
  // Automatic takes as many nodes as the shape occupies, up to those there are.
  const worldSize = manual ? Math.max(1, picked.length) : Math.max(1, Math.min(occupancy(shape), choosable));
  // Live, so the mismatch is on screen before Preview is pressed rather than
  // arriving as a 400 afterwards. The server is still the one that decides.
  const fit = describeOccupancy(shape, worldSize, i18n);

  // Where automatic would go, asked once for what the form asks for now. The
  // answer is what the form then sends, so the node shown is the node used.
  const [placement, setPlacement] = useState<Placement | null>(null);
  const [placementError, setPlacementError] = useState<string | null>(null);
  /** What each node is short of, when that is why none was chosen. */
  const [placementShort, setPlacementShort] = useState<string | null>(null);
  const [placementBusy, setPlacementBusy] = useState(false);
  const placementSeq = useRef(0);
  const latest = useRef(value);
  latest.current = value;
  // Under Automatic a shape that needs several nodes asks for them explicitly:
  // the control plane never spreads a run the form did not ask to spread.
  // Its line is about Automatic, whatever is picked by hand below it: the shape
  // is the one choosing it would use, never the one a pick of two nodes set.
  const autoShape = typedShape ?? declared;
  const autoValue: DeployOptionsValue = manual ? { ...value, ...autoShape } : value;
  const autoNodes = Math.max(1, Math.min(occupancy(autoShape), choosable));
  const spread = autoNodes > 1 ? autoNodes : undefined;
  const placementKey = JSON.stringify({
    recipe: recipe.id,
    engine: value.engine,
    model: value.model,
    args: value.extra_args,
    params: deployParams(recipe, autoValue),
    on: pickable,
    nodes,
    spread,
  });
  const askedOnce = useRef(false);
  useEffect(() => {
    if (!pickable) {
      askedOnce.current = false;
      return;
    }
    const seq = ++placementSeq.current;
    setPlacementBusy(true);
    setPlacementError(null);
    setPlacementShort(null);
    const settle = (placed: string[] | undefined) => {
      const now = latest.current;
      if (JSON.stringify(now.placed) !== JSON.stringify(placed)) onChange({ ...now, placed });
    };
    // The first ask goes at once; what follows waits for typing to stop, so a
    // field edited key by key asks once.
    const wait = askedOnce.current ? PLACEMENT_DEBOUNCE_MS : 0;
    askedOnce.current = true;
    const timer = setTimeout(() => {
      fetchPlacement({
        recipe_id: recipe.id,
        engine: value.engine || undefined,
        model: value.model || undefined,
        extra_args: value.extra_args ?? [],
        params: deployParams(recipe, autoValue),
        spread,
      })
        .then((result) => {
          if (seq !== placementSeq.current) return;
          const found = result.automatic ? result : null;
          setPlacement(found);
          settle(found?.nodes);
        })
        .catch((e) => {
          if (seq !== placementSeq.current) return;
          setPlacement(null);
          setPlacementShort(memoryRefusal(e));
          setPlacementError(
            memoryRefusal(e)
              ? t("deployOptions.autoNoRoom")
              : t("deployOptions.autoRefused", { reason: failureText(e) ?? t("deployOptions.autoFailed") }),
          );
          settle(undefined);
        })
        .finally(() => {
          if (seq === placementSeq.current) setPlacementBusy(false);
        });
    }, wait);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- asked again when what it depends on changes
  }, [placementKey]);

  /** Put the run back on the control plane's choice. */
  const chooseAuto = () => {
    const restored = autoShape;
    setTpText(String(restored.tensor_parallel));
    setPpText(String(restored.pipeline_parallel));
    onChange({ ...value, nodeMode: "auto", nodes: undefined, ...restored });
  };

  /** Pick a node by hand. A one-node recipe takes exactly this one; a
   *  cluster recipe adds or drops it, the control node leading when it is in
   *  and the one leading staying first otherwise. At least one stays picked. */
  const chooseNode = (address: string) => {
    let chosen: string[];
    if (oneNodeRecipe) {
      chosen = [address];
    } else {
      chosen = picked.includes(address) ? picked.filter((a) => a !== address) : [...picked, address];
      if (controlNode && chosen.includes(controlNode.address)) {
        chosen = [controlNode.address, ...chosen.filter((a) => a !== controlNode.address)];
      }
    }
    if (chosen.length === 0) return;
    // The shape follows the nodes, also after one was typed: any other shape
    // cannot run on them.
    const proposed = proposeParallelism(chosen.length, shape);
    setTpText(String(proposed.tensor_parallel));
    setPpText(String(proposed.pipeline_parallel));
    onChange({ ...value, nodeMode: "manual", nodes: chosen, ...proposed });
  };

  /** Take a typed parallelism value, if it is one. Text that is not a whole
   *  number >= 1 stays on screen and is not sent: half-typed input is not an
   *  instruction, and a form that "corrected" it would fight the operator. */
  const editParallelism = (key: keyof Parallelism, raw: string) => {
    if (key === "tensor_parallel") {
      setTpText(raw);
    } else {
      setPpText(raw);
    }
    const parsed = Number.parseInt(raw, 10);
    if (!/^\d+$/.test(raw.trim()) || !Number.isFinite(parsed) || parsed < 1) return;
    setTypedShape({ ...shape, [key]: parsed });
    onChange({ ...value, [key]: parsed });
  };

  /** Take a shape the pre-flight offers for the same nodes. */
  const applyShape = (next: Parallelism) => {
    setTpText(String(next.tensor_parallel));
    setPpText(String(next.pipeline_parallel));
    if (!manual) setTypedShape(next);
    onChange({ ...value, ...next });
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
    const body = {
      recipe_id: recipe.id,
      engine: value.engine || undefined,
      model: value.model || undefined,
      extra_args: value.extra_args ?? [],
      nodes: requestNodes(value),
      // The same body the deploy sends — see `deployParams`.
      params: deployParams(recipe, value),
    };
    setPlanning(true);
    // The pre-flight is the same question against the real nodes, so both are
    // asked at once. It can fail on its own without costing the preview.
    const checks = runPreflight(body).catch(() => null);
    try {
      const result = await planDeployment(body);
      if (seq !== previewSeq.current) return;
      setPlan(result);
      setPlanBody(body);
      setPlanError(null);
      setPlanRefused(false);
      const report = await checks;
      if (seq === previewSeq.current) setPreflight(report);
    } catch (e) {
      if (seq !== previewSeq.current) return;
      setPlan(null);
      setPreflight(null);
      setPlanError(failureText(e) ?? t("deployOptions.previewFailed"));
      setPlanRefused(e instanceof ApiError && e.status === 400 && !memoryRefusal(e));
    } finally {
      if (seq === previewSeq.current) setPlanning(false);
    }
  };

  // The preview follows the options. What is on screen stays, dimmed, until the
  // new answer lands; an answer to an older question is dropped. It waits for
  // Automatic to have settled, since the node it names is part of the question.
  const settled = nodesRead && !placementBusy && seededFor.current === recipe.id;
  const previewKey = settled ? JSON.stringify([value, nodes.length]) : null;
  const [stale, setStale] = useState(true);
  useEffect(() => {
    previewSeq.current += 1;
    setStale(true);
    if (previewKey === null) return;
    const timer = setTimeout(() => {
      setStale(false);
      void preview();
    }, PREVIEW_DEBOUNCE_MS);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- asked again when the question changes
  }, [previewKey]);
  const updating = stale || planning;
  /** Where the run goes, by name: what the button says. */
  const target = (requestNodes(value) ?? (onlyNode ? [onlyNode.address] : []))
    .map((address) => nodes.find((n) => n.address === address)?.name ?? address)
    .join(", ");
  return (
    <div className="grid grid-cols-1 items-start gap-4 min-[1100px]:grid-cols-2 min-[1100px]:grid-rows-[auto_1fr]">
      <Section bodyClassName="space-y-5">
      {(["engines", "models", "nodes"] as const).map((what) =>
        readErrors[what] ? (
          <ErrorLine key={what} data-testid={`deploy-read-error-${what}`}>
            {t("readErrors.failed", { what: t(`readErrors.${what}`), error: readErrors[what] })}
            {what === "nodes" && nodesUnreadable ? ` ${t("readErrors.nodesHeld")}` : ""}{" "}
            <Button tip={null} size="sm" variant="ghost" onClick={() => void retryRead[what]()} data-testid={`deploy-read-retry-${what}`}>
              {t("readErrors.retry")}
            </Button>
          </ErrorLine>
        ) : null,
      )}

          {nodes.length > 0 && !controlNode && otherNodes.length === 0 && (
            <p className="text-[13px] text-warn" data-testid="deploy-no-schedulable">
              {t("deployOptions.noSchedulable")}
            </p>
          )}

          {pickable && (
            <fieldset
              data-testid="deploy-node-selector"
              className="min-w-0 space-y-2 border-0 p-0"
              role={oneNodeRecipe ? "radiogroup" : undefined}
            >
              <legend className="text-[13px] font-medium p-0 mb-2">{t("deployOptions.nodes")}</legend>
              {/* A node is a name and an address, which together are wider
                  than a phone: each row wraps rather than clipping. */}
              <div
                className="flex flex-col gap-2 p-2 rounded-sm bg-surface border border-line"
                data-testid="deploy-nodes"
              >
                <label className="flex items-start gap-2 text-[14px]" data-testid="deploy-node-auto">
                  <Tip text={t("tips.deployOptions.nodeAutomatic")}><input
                    type="radio"
                    name="deploy-node"
                    className="shrink-0 mt-1"
                    checked={!manual}
                    onChange={chooseAuto}
                    aria-describedby="deploy-node-auto-line"
                  /></Tip>
                  <span className="flex flex-col min-w-0">
                    <span>{t("deployOptions.nodeAuto")}</span>
                    <span
                      className={`text-[13px] break-words ${placementError ? "text-warn" : "text-muted"}`}
                      data-testid="deploy-node-auto-line"
                      id="deploy-node-auto-line"
                      role="status"
                      aria-live="polite"
                    >
                      {placementError
                        ? placementError
                        : placement
                          ? describePlacement(placement, i18n)
                          : placementBusy
                            ? t("deployOptions.autoChoosing")
                            : ""}
                    </span>
                    {!manual &&
                      (placement?.warnings ?? []).map((w) => (
                        <span key={w} className="text-[13px] text-warn break-words">
                          {w}
                        </span>
                      ))}
                  </span>
                </label>
                {[...(controlNode ? [controlNode] : []), ...otherNodes].map((node) => {
                  const figures = placement?.candidates.find((c) => c.address === node.address);
                  const rank = picked.indexOf(node.address);
                  return (
                    <label key={node.id} className="flex items-start gap-2 text-[14px]" data-testid="deploy-node-row">
                      <Tip text={t("tips.deployOptions.nodeByHand")}><input
                        type={oneNodeRecipe ? "radio" : "checkbox"}
                        name="deploy-node"
                        className="shrink-0 mt-1"
                        checked={manual && rank >= 0}
                        onChange={() => chooseNode(node.address)}
                      /></Tip>
                      <span className="flex flex-col min-w-0">
                        <span className="flex flex-wrap items-baseline gap-x-2 min-w-0">
                          <span className="break-words">{node.name}</span>
                          <span className="font-mono text-[13px] text-muted break-all">{node.address}</span>
                          {node.is_control_plane && (
                            <span className="text-[13px] text-muted">{t("deployOptions.controlNode")}</span>
                          )}
                          {manual && rank === 0 && picked.length > 1 && (
                            <span className="text-[13px] text-muted" data-testid="deploy-node-leader">
                              {t("deployOptions.nodeLeader")}
                            </span>
                          )}
                        </span>
                        {placement && (
                          <span className="text-[13px] text-muted break-words" data-testid="deploy-node-figures">
                            {figures?.broken_memory ? `${t("deployOptions.nodeBroken")} · ` : ""}
                            {figures?.free_bytes != null
                              ? t("deployOptions.nodeFree", { size: formatSize(figures.free_bytes) })
                              : t("deployOptions.nodeFreeUnknown")}
                            {figures && figures.free_bytes != null
                              ? ` · ${
                                  figures.holders.length > 0
                                    ? t("deployOptions.nodeRuns", { names: figures.holders.join(", ") })
                                    : t("deployOptions.nodeIdle")
                                }`
                              : ""}
                          </span>
                        )}
                      </span>
                    </label>
                  );
                })}
              </div>
              {worldSize > 1 && (
                <p className="text-[13px] text-muted" data-testid="deploy-world-size">
                  {plural("deployOptions.worldSize", worldSize, { last: worldSize - 1 })}
                </p>
              )}
            </fieldset>
          )}

          {llm && !fit.fits && planError && (
            <p className="text-[13px] text-warn" data-testid="deploy-shape-mismatch">
              {fit.text}
            </p>
          )}

          {!pickable && onlyNode && (
            <div data-testid="deploy-only-node">
              <p className="mb-2 text-[13px] font-medium">{t("deployOptions.nodes")}</p>
              <p className="flex flex-wrap items-baseline gap-x-2 text-[14px]">
                {onlyNode.name}
                <span className="font-mono text-[13px] text-muted">{onlyNode.address}</span>
              </p>
            </div>
          )}

          {hiddenNodes.length > 0 && (
            <p className="text-[13px] text-muted" data-testid="deploy-hidden-nodes">
              {t("deployOptions.notSchedulableHidden", { names: hiddenNodes.map((n) => n.name).join(", ") })}
            </p>
          )}

          <div className="space-y-2">
            <Field tip={t("tips.deployOptions.engine")} label={t("deployOptions.engine")}>
              {(control) => (
                <EngineSelect
                  {...control}
                  recipe={recipe}
                  engines={eligible}
                  value={value.engine}
                  onChange={(engine) => onChange({ ...value, engine })}
                />
              )}
            </Field>
            {unavailable.length > 0 && (
              <div className="space-y-1 text-[12.5px] text-muted" data-testid="engines-unavailable">
                {unavailable.map(([reason, names]) => (
                  <p key={reason} className="break-words">
                    {reason
                      ? t("deployOptions.unavailableWhy", { engine: names.join(", "), reason })
                      : t("deployOptions.unavailable", { engine: names.join(", ") })}
                  </p>
                ))}
              </div>
            )}
          </div>

      <Fold title={t("deployOptions.heading")} open={open} onToggle={() => setOpen((v) => !v)}>
        <div className="space-y-5">
          {/* Two columns on a laptop, one on a phone: every field here is a
              single control, so a wide window fits two side by side and a
              390px one fits exactly one. */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Field tip={t("tips.deployOptions.modelOverride")} label={t("deployOptions.modelOverride")}>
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
              <Field tip={t("tips.deployOptions.tensorParallel")} label={t("deployOptions.tensorParallel")}>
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
              <Field tip={t("tips.deployOptions.pipelineParallel")} label={t("deployOptions.pipelineParallel")}>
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

        </div>
      </Fold>
      </Section>

      <Section
        title={t("recipes.deploy")}
        className="min-[1100px]:sticky min-[1100px]:top-[72px] min-[1100px]:row-span-2"
        bodyClassName="space-y-4"
        data-testid="deploy-preview"
      >
        <div className="space-y-2">
          <Button tip={t("tips.deployOptions.deployStart")}
            variant="primary"
            icon={Rocket}
            className="w-full"
            loading={deploying}
            disabled={Boolean(held) || nodesUnreadable || (planRefused && !updating)}
            onClick={onDeploy}
            data-testid="deploy-start"
          >
            {target ? t("deployOptions.deployOn", { nodes: target }) : t("recipes.deploy")}
          </Button>
          {held && <p className="text-[13px] text-warn">{held}</p>}
        </div>
        <div className="flex items-center justify-between gap-3 border-t border-line pt-3">
          <h3 className="text-[13px] font-medium">{t("deployOptions.preview")}</h3>
          <span className="flex items-center gap-2 text-[12.5px] text-muted">
            {updating && t("deployOptions.updating")}
            <Button tip={t("tips.deployOptions.checkAgain")} size="sm" icon={RefreshCw} disabled={updating || nodesUnreadable} onClick={() => void preview()}>
              {t("deployOptions.checkAgain")}
            </Button>
          </span>
        </div>
        <div aria-busy={updating} className={cn("transition-opacity", updating && (plan || planError) && "opacity-50")}>
          {!plan && !planError && <p className="text-[13px] text-muted">{t("deployOptions.previewEmpty")}</p>}
          {planError && (
            <ErrorLine data-testid="deploy-plan-error">
              {/* With no nodes chosen for a run that spans several, the plan is
                  of one node, which nobody asked for. */}
              {!manual && spread && placementError ? (placementShort ?? placementError) : planError}
            </ErrorLine>
          )}
          {plan && (
            <div className="space-y-4 text-[14px]" data-testid="deploy-plan">
              {preflight && <PreflightPanel
                  report={preflight}
                  onUseFraction={editFraction}
                  onUseShape={applyShape}
                  nodes={allNodes}
                  onTidied={() => void preview()}
                  tidyResults={tidied}
                  onTidyResult={(a) => setTidied((all) => ({ ...all, [a.node_id]: a }))}
                />}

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
                          <Button tip={t("tips.deployOptions.useMaxFraction")}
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
                    {(plan.memory_budget ?? []).length > 1 && <p className="font-mono text-[12.5px]">{entry.label}</p>}
                    <MemoryBar entry={entry} />
                  </div>
                );
              })}

              {plan.warnings.map((warning) => (
                <p key={warning} className="text-[13px] text-warn">
                  {warning}
                </p>
              ))}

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
                  {plan.loras?.length > 0 && (
                    <>
                      <dt className="text-muted">{t("loras.title")}</dt>
                      <dd className="font-mono break-words" data-testid="deploy-plan-loras">
                        {plan.loras.map((lora) => lora.name).join(", ")}
                      </dd>
                    </>
                  )}
                </dl>
                {plan.compact_before_launch && (
                  <p className="mt-2 text-[12.5px] text-muted" data-testid="deploy-plan-compaction">
                    {t("memorySettings.previewCompact")}
                  </p>
                )}
              </div>

              <Fold title={t("deployOptions.commandFold")}>
                <div className="space-y-4">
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
              </Fold>
            </div>
          )}
        </div>
      </Section>

      {children}
    </div>
  );
}
