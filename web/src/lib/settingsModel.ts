/** What the Settings page is made of: one table of rows.
 *
 * The page used to be 1,260 lines in which every setting was its own block of
 * markup, so what a setting's default was, which unit it was in, whether the
 * environment could fix it and when a change reached a run were all written
 * out again, by hand, in the place each was needed. Here a row says what it is
 * once, and the page draws every row the same way from it: the name and the
 * line of help come from the dictionary under `settingsForm.rows.<id>`, the
 * default comes from the server (`Settings.defaults`, read from the packaged
 * file through the same properties the code uses), and a row the environment
 * fixes is found in `Settings.env_fixed`.
 *
 * Nothing here draws anything. The pure parts (paths into the form, what
 * counts as a change, how a duration reads) live here so they can be tested
 * without a browser.
 */

import type { MachineCounts, Settings } from "@/lib/types";
import { escapeRegExp } from "@/lib/utils";

/** The five sections, in the order an operator meets them. */
export const SECTIONS = ["general", "runs", "nodes", "access", "about"] as const;
export type SectionId = (typeof SECTIONS)[number];

export const isSectionId = (v: string): v is SectionId => (SECTIONS as readonly string[]).includes(v);

/** When a saved change reaches what it governs, as the code does it.
 *
 *  - `nextRun`: read when a run is planned or started; a run in flight keeps
 *    what it was given.
 *  - `nextPull`: read when an image pull starts.
 *  - `nextCheck`: read by the health sweep, on its next pass.
 *  - `nextCleanup`: read when old runs are next cleared.
 *  - `now`: read each time it is asked, so it applies as soon as it is saved.
 */
export type Applies = "nextRun" | "nextPull" | "nextCheck" | "nextCleanup" | "now";

/** A number's unit, shown beside the input. */
export type Unit = "seconds" | "days" | "ms" | "gb" | "count";

/** `linux` is any node that runs containers; `spark` a DGX Spark. */
export type MachineNeed = "linux" | "spark";

interface RowBase {
  /** The key under `settingsForm.rows` and the row's address in the DOM. */
  id: string;
  section: SectionId;
  /** Behind the section's "Advanced" fold. */
  advanced?: boolean;
  /** Where the value lives in the settings; the first path is the one the row
   *  is named after. Empty for a row that holds nothing the server keeps. */
  paths: readonly (readonly string[])[];
  applies?: Applies;
  /** The card it sits in, in a section of several. */
  card?: "starting" | "memory" | "containers";
  /** The only machines the option does anything on; absent for every kind. */
  machines?: MachineNeed;
  /** Words that find the row though they are not in its name or its help. */
  keywords?: string;
}

export interface ToggleRow extends RowBase {
  kind: "toggle";
  /** What the form holds when the server does not say. */
  fallback: boolean;
}

export interface NumberRow extends RowBase {
  kind: "number";
  min: number;
  max: number;
  step?: number;
  unit: Unit;
  /** Empty means null: no limit. */
  nullable?: boolean;
  /** 0 is allowed even though `min` is above it (0 turns the sweep off). */
  allowZero?: boolean;
  /** Read in minutes where whole: seconds underneath, a unit to switch. */
  duration?: boolean;
}

export interface ChoiceRow extends RowBase {
  kind: "choice";
  options: readonly string[];
  fallback: string;
}

export interface LinesRow extends RowBase {
  kind: "lines";
}

/** A control that is not a plain input: drawn by the section that owns it. */
export interface CustomRow extends RowBase {
  kind: "custom";
}

/** A reading, not a setting. Listed so a search finds it. */
export interface FactRow extends RowBase {
  kind: "fact";
}

export type RowDef = ToggleRow | NumberRow | ChoiceRow | LinesRow | CustomRow | FactRow;

/** What a section says once in its heading, so its rows need not each repeat it. */
export const SECTION_APPLIES: Partial<Record<SectionId, Applies>> = { runs: "nextRun" };

const at = (...path: string[]) => path;

/** Every row of the page. The order is the order on screen. */
export const ROWS: readonly RowDef[] = [
  // ── General ────────────────────────────────────────────────────────────
  { id: "theme", section: "general", kind: "custom", paths: [], keywords: "dark light appearance colour color" },
  { id: "language", section: "general", kind: "custom", paths: [], keywords: "french english français" },
  { id: "hf_token", section: "general", kind: "custom", paths: [], keywords: "huggingface hugging face secret gated download" },
  { id: "benchmarking", section: "general", kind: "toggle", paths: [at("benchmarking_enabled")], fallback: false, applies: "now", keywords: "benchmark" },
  { id: "playground", section: "general", kind: "toggle", paths: [at("playground_enabled")], fallback: true, applies: "now", keywords: "playground try chat test model" },
  { id: "update_check", section: "general", kind: "toggle", paths: [at("update_check")], fallback: true, applies: "now", keywords: "release version new update pypi upgrade" },
  { id: "self_update", section: "general", kind: "toggle", paths: [at("self_update")], fallback: true, applies: "now", keywords: "upgrade update release install restart" },
  { id: "assistant", section: "general", kind: "toggle", paths: [at("assistant_enabled")], fallback: true, applies: "now", keywords: "assistant ai helper chat ask copilot" },
  { id: "assistant_model", section: "general", kind: "custom", paths: [at("assistant_model")], applies: "now", keywords: "assistant ai helper model default" },
  { id: "assistant_approval", section: "general", kind: "choice", paths: [at("assistant_approval")], fallback: "risky", applies: "now", options: ["risky", "every"], keywords: "assistant approve confirm ask permission" },
  { id: "assistant_memory", section: "general", kind: "toggle", paths: [at("assistant_memory")], fallback: true, applies: "now", keywords: "assistant remember forget history" },
  { id: "retention", section: "general", kind: "number", paths: [at("job_retention_days")], unit: "days", min: 0, max: 365, applies: "nextCleanup", keywords: "history keep retention" },

  // ── Runs ───────────────────────────────────────────────────────────────
  { id: "port_range", section: "runs", card: "starting", kind: "custom", paths: [at("default_port_range_start"), at("default_port_range_end")], applies: "nextRun" },
  { id: "ready_timeout", section: "runs", card: "starting", kind: "number", paths: [at("deploy_ready_timeout_seconds")], unit: "seconds", duration: true, min: 30, max: 7200, applies: "nextRun", keywords: "readiness timeout" },
  { id: "memory_check", section: "runs", card: "memory", kind: "toggle", paths: [at("memory", "check_before_launch")], fallback: true, applies: "nextRun" },
  { id: "launch_wait", section: "runs", card: "memory", kind: "number", paths: [at("memory", "launch_wait_seconds")], unit: "seconds", min: 0, max: 3600, applies: "nextRun" },
  { id: "compact", section: "runs", card: "memory", machines: "linux", kind: "toggle", paths: [at("memory", "compact_before_launch")], fallback: false, applies: "nextRun", keywords: "drop caches" },
  { id: "compact_beside", section: "runs", card: "memory", machines: "linux", kind: "toggle", paths: [at("memory", "compact_beside_runs")], fallback: false, applies: "nextRun", keywords: "drop caches unbroken" },
  {
    id: "mod_policy",
    section: "runs",
    card: "starting",
    machines: "linux",
    kind: "choice",
    paths: [at("mod", "network_policy")],
    fallback: "warn",
    applies: "nextRun",
    keywords: "curl wget pip",
    options: ["allow", "warn", "deny"],
  },
  { id: "privileged", section: "runs", card: "containers", machines: "linux", kind: "toggle", paths: [at("docker", "privileged")], fallback: true, applies: "nextRun", keywords: "container" },
  { id: "memory_limit", section: "runs", card: "containers", machines: "linux", kind: "number", paths: [at("docker", "memory_limit_gb")], unit: "gb", min: 0, max: 100000, nullable: true, applies: "nextRun", keywords: "container ram" },
  { id: "pids", section: "runs", card: "containers", machines: "linux", advanced: true, kind: "number", paths: [at("docker", "pids_limit")], unit: "count", min: 64, max: 4194304, step: 64, applies: "nextRun", keywords: "container processes threads" },
  { id: "nofile", section: "runs", card: "containers", machines: "linux", advanced: true, kind: "number", paths: [at("docker", "nofile_limit")], unit: "count", min: 1024, max: 16777216, step: 1024, applies: "nextRun", keywords: "container file descriptors" },
  { id: "cache_dirs", section: "runs", card: "containers", machines: "linux", advanced: true, kind: "lines", paths: [at("docker", "cache_dirs")], applies: "nextRun", keywords: "container kernels vllm flashinfer triton" },
  { id: "pull_stall", section: "runs", card: "containers", machines: "linux", advanced: true, kind: "number", paths: [at("docker_pull_stall_timeout_seconds")], unit: "seconds", duration: true, min: 30, max: 3600, allowZero: true, applies: "nextPull", keywords: "image pull" },
  { id: "lazy_nccl", section: "runs", card: "containers", machines: "linux", advanced: true, kind: "toggle", paths: [at("memory", "lazy_nccl_communicators")], fallback: false, applies: "nextRun", keywords: "experimental" },

  // ── Nodes ──────────────────────────────────────────────────────────────
  { id: "agent_auto_update", section: "nodes", kind: "toggle", paths: [at("agent_auto_update")], fallback: true, applies: "now", keywords: "upgrade" },
  { id: "sweep", section: "nodes", kind: "number", paths: [at("doctor", "sweep_interval_seconds")], unit: "seconds", duration: true, min: 60, max: 86400, allowZero: true, applies: "nextCheck", keywords: "doctor health sweep" },
  { id: "memory_guard", section: "nodes", machines: "linux", kind: "choice", paths: [at("memory", "guard")], fallback: "warn", applies: "now", options: ["off", "warn", "stop"], keywords: "memory freeze out of memory pressure swap stop kill run" },
  { id: "node_cleanup", section: "nodes", machines: "linux", kind: "custom", paths: [at("memory", "node_tuning")], applies: "nextCheck" },
  { id: "stall_event", section: "nodes", machines: "linux", advanced: true, kind: "number", paths: [at("memory", "stall_event_ms")], unit: "ms", min: 100, max: 60000, applies: "now", keywords: "reclaim compaction" },

  // ── Access ─────────────────────────────────────────────────────────────
  { id: "sign_in", section: "access", kind: "fact", paths: [], keywords: "auth oidc login authentication" },
  { id: "external_url", section: "access", kind: "fact", paths: [], keywords: "redirect host" },
  { id: "origins", section: "access", kind: "fact", paths: [], keywords: "cors browser" },
  { id: "mcp", section: "access", kind: "custom", paths: [], keywords: "model context protocol endpoint client tools claude" },

  // ── About ──────────────────────────────────────────────────────────────
  { id: "version", section: "about", kind: "fact", paths: [] },
  { id: "database", section: "about", kind: "fact", paths: [], keywords: "state store postgresql sqlite" },
  { id: "config_file", section: "about", kind: "fact", paths: [], keywords: "settings.json configuration" },
  { id: "webui_port", section: "about", kind: "fact", paths: [], keywords: "port listen" },
  { id: "control_agent", section: "about", kind: "fact", paths: [] },
  { id: "environment", section: "about", kind: "fact", paths: [], keywords: "variable env" },
];

export const rowById = (id: string): RowDef => {
  const row = ROWS.find((r) => r.id === id);
  if (!row) throw new Error(`no settings row ${id}`);
  return row;
};

/** The rows of one section, optionally only its Advanced ones or only the rest. */
export const rowsOf = (section: SectionId, advanced: boolean): RowDef[] =>
  ROWS.filter((r) => r.section === section && Boolean(r.advanced) === advanced);

// ── Which machines an option is for ─────────────────────────────────────────

/** Whether some machine of the install can use it. A server that does not say
 *  which machines it has, or an install with none yet, hides nothing. */
export function someMachineUses(need: MachineNeed | undefined, machines: MachineCounts | undefined): boolean {
  if (!need || !machines || machines.mac + machines.pc + machines.other === 0) return true;
  return machines.other > 0 || (need === "linux" && machines.pc > 0);
}

/** Whether some machine of the install cannot, which is when a row says who can. */
export function someMachineCannot(need: MachineNeed | undefined, machines: MachineCounts | undefined): boolean {
  if (!need || !machines) return false;
  return machines.mac > 0 || (need === "spark" && machines.pc > 0);
}

/** Whether the page shows the row: some machine can use it, or it holds
 *  something other than the default, which must never be out of sight. */
export function rowApplies(row: RowDef, settings: Settings): boolean {
  return (
    someMachineUses(row.machines, settings.environment?.machines) ||
    differsFromDefault(settings as unknown as Form, row, settings.defaults)
  );
}

// ── Paths into the form ─────────────────────────────────────────────────────

type Form = Record<string, unknown>;

export const dotted = (path: readonly string[]): string => path.join(".");

/** The value at a path, or undefined when any step is missing. */
export function getAt(form: unknown, path: readonly string[]): unknown {
  let node: unknown = form;
  for (const key of path) {
    if (node === null || typeof node !== "object") return undefined;
    node = (node as Record<string, unknown>)[key];
  }
  return node;
}

/** A copy of the form with the value at the path replaced; blocks on the way
 *  are copied, never mutated. */
export function setAt(form: Form, path: readonly string[], value: unknown): Form {
  const [head, ...rest] = path;
  if (rest.length === 0) return { ...form, [head]: value };
  const child = (form[head] ?? {}) as Form;
  return { ...form, [head]: setAt(child, rest, value) };
}

/** Whether two settings hold the same value, nested blocks included. */
export function sameValue(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/** A row's value, or what the form falls back to when the server was silent. */
export function valueOf(form: Form, row: RowDef): unknown {
  const value = getAt(form, row.paths[0] ?? []);
  if (value !== undefined) return value;
  if (row.kind === "toggle" || row.kind === "choice") return row.fallback;
  return undefined;
}

/** The value a path holds in the packaged defaults. */
export function defaultAt(defaults: Settings["defaults"] | undefined, path: readonly string[]): unknown {
  return defaults ? getAt(defaults, path) : undefined;
}

/** Whether a row holds something other than the packaged default. A row with
 *  no served default, or none that the server keeps, is never "changed". */
export function differsFromDefault(form: Form, row: RowDef, defaults: Settings["defaults"] | undefined): boolean {
  if (row.paths.length === 0 || !defaults) return false;
  return row.paths.some((path) => {
    const want = defaultAt(defaults, path);
    return want !== undefined && !sameValue(getAt(form, path) ?? null, want ?? null);
  });
}

/** The form with every path of the row put back to the packaged default. */
export function resetRow(form: Form, row: RowDef, defaults: Settings["defaults"] | undefined): Form {
  let next = form;
  for (const path of row.paths) {
    const want = defaultAt(defaults, path);
    if (want !== undefined) next = setAt(next, path, want);
  }
  return next;
}

/** How many settings differ between two forms. A list of node clean-ups counts
 *  by how many were switched; every other value counts once. */
export function changeCount(form: Form, base: Form | null): number {
  if (!base) return 0;
  const leaves = (node: unknown, prefix: string, out: Map<string, unknown>) => {
    if (node !== null && typeof node === "object" && !Array.isArray(node)) {
      for (const [k, v] of Object.entries(node as Form)) leaves(v, prefix ? `${prefix}.${k}` : k, out);
    } else {
      out.set(prefix, node);
    }
    return out;
  };
  const a = leaves(form, "", new Map());
  const b = leaves(base, "", new Map());
  let n = 0;
  for (const key of new Set([...a.keys(), ...b.keys()])) {
    const x = a.get(key);
    const y = b.get(key);
    if (sameValue(x, y)) continue;
    if (Array.isArray(x) && Array.isArray(y) && key === "memory.node_tuning") {
      const was = new Set(y as string[]);
      const is = new Set(x as string[]);
      n += [...is].filter((i) => !was.has(i)).length + [...was].filter((i) => !is.has(i)).length;
    } else {
      n += 1;
    }
  }
  return n;
}

// ── Leaves: what a save sends ──────────────────────────────────────────────

/** Every path some row edits, once. These are the leaves the page can change;
 *  anything else in the settings (a docker `devices` list, say) is never sent. */
const LEAF_PATHS: readonly (readonly string[])[] = (() => {
  const seen = new Set<string>();
  const out: (readonly string[])[] = [];
  for (const row of ROWS)
    for (const path of row.paths) {
      const key = dotted(path);
      if (!seen.has(key)) {
        seen.add(key);
        out.push(path);
      }
    }
  return out;
})();

/** The leaves whose value differs between two forms, as dotted paths. */
export function changedLeaves(form: Form, base: Form | null): string[] {
  if (!base) return [];
  return LEAF_PATHS.filter((p) => !sameValue(getAt(form, p), getAt(base, p))).map(dotted);
}

/** The server's settings with the leaves this form changed (against `base`)
 *  laid over them: what a refetch does to a form with edits in it. */
export function rebased(latest: Form, form: Form, base: Form): Form {
  let next: Form = { ...latest };
  for (const path of LEAF_PATHS) {
    const value = getAt(form, path);
    if (!sameValue(value, getAt(base, path)) && value !== undefined) next = setAt(next, path, value);
  }
  return next;
}

/** Leaves changed on both sides to different values: the only real clash. A
 *  leaf the server changed and this form did not is not one, nor is one both
 *  sides moved to the same value. */
export function clashingLeaves(latest: Form, form: Form, base: Form): string[] {
  return LEAF_PATHS.filter((p) => {
    const mine = getAt(form, p);
    return (
      !sameValue(mine, getAt(base, p)) && !sameValue(getAt(latest, p), getAt(base, p)) && !sameValue(getAt(latest, p), mine)
    );
  }).map(dotted);
}

/** The body of a save: only the leaves that changed. A nested leaf goes in its
 *  block, where the server merges it onto what is stored. One that is back at
 *  the packaged default is not written down but listed in `unset`, so the
 *  default (or an engine's own profile) applies again instead of being pinned.
 *  `null` stays a value (no limit). */
export function saveBody(form: Form, base: Form | null, defaults: Settings["defaults"] | undefined): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  const unset: string[] = [];
  for (const path of LEAF_PATHS) {
    const value = getAt(form, path);
    if (!base || sameValue(value, getAt(base, path)) || value === undefined) continue;
    if (path.length === 1) {
      body[path[0]] = value;
      continue;
    }
    const want = defaultAt(defaults, path);
    if (want !== undefined && sameValue(value ?? null, want ?? null)) {
      unset.push(dotted(path));
      continue;
    }
    const [block, ...rest] = path;
    body[block] = setAt((body[block] as Form | undefined) ?? {}, rest, value);
  }
  if (unset.length > 0) body.unset = unset;
  return body;
}

// ── A refused field ─────────────────────────────────────────────────────────

/** The row a server message is about. The API names the field it refused as
 *  its dotted path ("memory.launch_wait_seconds must be …"), so the message can
 *  be shown at that field instead of in a bar the operator is not looking at. */
export function rowRefused(message: string): RowDef | null {
  let found: RowDef | null = null;
  let longest = 0;
  for (const row of ROWS) {
    for (const path of row.paths) {
      const name = dotted(path);
      if (name.length > longest && new RegExp(`(^|[^\\w.])${escapeRegExp(name)}([^\\w]|$)`).test(message)) {
        found = row;
        longest = name.length;
      }
    }
  }
  return found;
}

// ── Durations ───────────────────────────────────────────────────────────────

export type DurationUnit = "seconds" | "minutes";

/** The unit a number of seconds reads best in: minutes when whole. */
export function durationUnit(seconds: number | null | undefined): DurationUnit {
  return typeof seconds === "number" && seconds >= 60 && seconds % 60 === 0 ? "minutes" : "seconds";
}

export const toUnit = (seconds: number, unit: DurationUnit): number => (unit === "minutes" ? seconds / 60 : seconds);
export const fromUnit = (amount: number, unit: DurationUnit): number =>
  unit === "minutes" ? Math.round(amount * 60) : Math.round(amount);

/** Whether a typed number is one the row accepts. */
export function inRange(row: NumberRow, n: number): boolean {
  if (!Number.isFinite(n)) return false;
  if (row.allowZero && n === 0) return true;
  return n >= row.min && n <= row.max;
}

/** A typed number brought into range: what leaving the field does. */
export function clampTo(row: NumberRow, n: number): number {
  if (row.allowZero && n <= 0) return 0;
  return Math.min(row.max, Math.max(row.min, n));
}
