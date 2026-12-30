/** The doctor, for one node: what is wrong with the machine, and who can fix it.
 *
 * `spark_pulse/agent/doctor.py`'s face. It was a modal, then a prose list in a
 * panel beside the node list — a paragraph per check, the passing ones among
 * them, which made a two-problem node a long scroll. Now each problem is an
 * entry with its name in words, what was found and how to fix it in plain
 * sight, worst first; the button that repairs them and the password it may
 * need come right after. Everything that passed or was not looked at is folded
 * into one row, grouped by category when opened. It mounts
 * when the operator runs the checks and diagnoses then; "Repair what is
 * fixable" is the one button that changes anything, and it acts only on the
 * `fixable-here` findings.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Wrench } from "lucide-react";
import { fetchNodeDoctor, treatNode } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { checkName } from "@/lib/doctorChecks";
import { cn, formatSize } from "@/lib/utils";
import {
  Button,
  ConfirmModal,
  ErrorLine,
  Field,
  InfoTip,
  Input,
  NodeState,
  Spinner,
  Table,
  THead,
  Th,
  Tr,
  Td,
  type NodeCondition,
  Tip,
} from "@/ui";
import type { ClusterNode, DoctorFinding, DoctorReport } from "@/lib/types";

/** The doctor's four verdicts in the one node vocabulary. It used to have four
 *  icons of its own — a tick, a triangle, an alert and an info — which is a
 *  second thing to learn for the same four states the rest of the app already
 *  says with a coloured dot. */
const STATUS_STATE: Record<DoctorFinding["status"], NodeCondition> = {
  ok: "ok",
  warn: "warn",
  broken: "bad",
  unknown: "unknown",
};

/** Worst first: what is broken, then what warns, then the rest. */
const RANK: Record<DoctorFinding["status"], number> = { broken: 0, warn: 1, unknown: 2, ok: 3 };

/** The catalogue's categories, in the order a group is read when two tie. A
 *  finding the catalogue does not hold answers to `other`, last. */
const CATEGORIES = ["agent", "runtime", "gpu", "fabric", "host", "kernel", "identity"];

export interface FindingGroup {
  category: string;
  worst: DoctorFinding["status"];
  items: DoctorFinding[];
}

/** Findings under their category: the worst group first, and inside a group
 *  the worst finding first. The problems are listed in this order too. */
export function groupFindings(findings: DoctorFinding[]): FindingGroup[] {
  const groups = new Map<string, DoctorFinding[]>();
  for (const f of findings) {
    const key = f.category && CATEGORIES.includes(f.category) ? f.category : "other";
    groups.set(key, [...(groups.get(key) ?? []), f]);
  }
  const order = (c: string) => (c === "other" ? CATEGORIES.length : CATEGORIES.indexOf(c));
  return [...groups.entries()]
    .map(([category, list]) => {
      const items = [...list].sort((a, b) => RANK[a.status] - RANK[b.status]);
      return { category, worst: items[0].status, items };
    })
    .sort((a, b) => RANK[a.worst] - RANK[b.worst] || order(a.category) - order(b.category));
}

function GroupHeader({ group }: { group: FindingGroup }) {
  const { t } = useI18n();
  return (
    <p className="flex items-center gap-2 border-b border-line bg-bg2 px-3 py-1.5 text-[12.5px] font-medium" data-testid={`doctor-group-${group.category}`}>
      {t(`nodes.doctor.category.${group.category}`)}
      <span className="font-normal text-muted">({group.items.length})</span>
    </p>
  );
}

const WHO: Record<string, string> = {
  "fixable-here": "nodes.doctor.fixable",
  "needs-a-decision": "nodes.doctor.decision",
  "needs-a-human-on-that-machine": "nodes.doctor.human",
};

/** Commands keep their columns and their font; a sentence reads as one. */
const isCommand = (remedy: string) => remedy.includes("\n") || remedy.startsWith("sudo ");

function Problem({ f }: { f: DoctorFinding }) {
  const { t } = useI18n();
  return (
    <li className="space-y-1 border-b border-line px-3 py-2.5 last:border-b-0" data-testid={`doctor-check-${f.check}`}>
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[13px]">
        <span className="inline-flex items-center gap-2 font-medium">
          <NodeState state={STATUS_STATE[f.status]} dotOnly />
          {checkName(t, f.check)}
        </span>
        {checkName(t, f.check) !== f.check && <span className="font-mono text-[12px] text-muted">{f.check}</span>}
        {WHO[f.verdict] && <span className="ml-auto text-[12.5px] text-muted">{t(WHO[f.verdict])}</span>}
      </div>
      <p className="break-words text-[13px]">{f.detail}</p>
      {f.remedy && (
        <div className="text-[13px] text-muted">
          <span className="font-medium">{t("nodes.doctor.label", { label: t("nodesPage.howToFix") })} </span>
          <span className={cn("whitespace-pre-line break-words", isCommand(f.remedy) && "font-mono text-[12px]")}>{f.remedy}</span>
        </div>
      )}
    </li>
  );
}

function PassedRow({ f }: { f: DoctorFinding }) {
  const { t } = useI18n();
  return (
    <li
      className="grid grid-cols-1 gap-x-3 border-b border-line px-3 py-1.5 text-[12.5px] text-muted last:border-b-0 min-[640px]:grid-cols-[11rem_minmax(0,1fr)]"
      data-testid={`doctor-check-${f.check}`}
    >
      <span className="inline-flex items-center gap-2 text-text" title={f.check}>
        <NodeState state={STATUS_STATE[f.status]} dotOnly />
        {checkName(t, f.check)}
      </span>
      <span className="break-words">{f.detail}</span>
    </li>
  );
}

type KernelFixState = "offered" | "pending" | "applied";

/** The fix of a known kernel problem a finding offers, has written or has in
 *  effect, from the finding's typed marker: `kernel_fix[_pending|_applied]:id`. */
function kernelFixOf(f: DoctorFinding): { id: string; state: KernelFixState } | null {
  const [kind, id] = (f.reading ?? "").split(":");
  const states: Record<string, KernelFixState> = {
    kernel_fix: "offered",
    kernel_fix_pending: "pending",
    kernel_fix_applied: "applied",
  };
  const state = states[kind ?? ""];
  return state && id ? { id, state } : null;
}

/** What a person decides about a known kernel problem. Writing the setting is
 *  a click here and never a side effect of "Repair what is fixable"; it does
 *  not reboot the node, and the row says so before it is asked. */
function KernelFixSection({
  findings,
  node,
  busy,
  onChange,
}: {
  findings: DoctorFinding[];
  node: ClusterNode;
  /** The fix being changed, or null. */
  busy: string | null;
  onChange: (id: string, direction: "apply" | "restore") => void;
}) {
  const { t } = useI18n();
  const [asking, setAsking] = useState<string | null>(null);
  const fixes = new Map<string, { id: string; state: KernelFixState; decide: boolean }>();
  for (const f of findings) {
    const fix = kernelFixOf(f);
    if (!fix || fixes.has(fix.id)) continue;
    fixes.set(fix.id, { ...fix, decide: f.verdict === "needs-a-decision" });
  }
  if (fixes.size === 0) return null;
  return (
    <div data-testid="doctor-kernel-fix" className="space-y-2">
      <p className="text-[13px] font-medium">{t("nodes.doctor.kernelFix.title")}</p>
      {[...fixes.values()].map((fix) => (
        <div
          key={fix.id}
          data-testid={`doctor-kernel-fix-${fix.id}`}
          className="flex flex-wrap items-center justify-between gap-2 text-[13px]"
        >
          <span className="text-muted">{t(`nodes.doctor.kernelFix.state.${fix.state}`)}</span>
          {fix.state === "offered" && fix.decide && (
            <Button tip={t("tips.nodeDoctor.applyKernelFix")} size="sm" variant="primary" loading={busy === fix.id} disabled={busy !== null} onClick={() => setAsking(fix.id)}>
              {t("nodes.doctor.kernelFix.apply", { fix: "kho=off" })}
            </Button>
          )}
          {fix.state !== "offered" && (
            <Button tip={t("tips.nodeDoctor.removeKernelFix")} size="sm" variant="ghost" loading={busy === fix.id} disabled={busy !== null} onClick={() => onChange(fix.id, "restore")}>
              {t("nodes.doctor.kernelFix.remove", { fix: "kho=off" })}
            </Button>
          )}
        </div>
      ))}
      {asking && (
        <ConfirmModal
          open
          onClose={() => setAsking(null)}
          onConfirm={() => {
            const id = asking;
            setAsking(null);
            onChange(id, "apply");
          }}
          title={t("nodes.doctor.kernelFix.confirmTitle", { fix: "kho=off", node: node.name })}
          message={t("nodes.doctor.kernelFix.confirmBody")}
          confirmLabel={t("nodes.doctor.kernelFix.apply", { fix: "kho=off" })}
        />
      )}
    </div>
  );
}

/** The node clean-ups, kept apart from the faults: nothing here is wrong with
 *  the node, it is memory a model could have. Applying one is a click on that
 *  row, never a side effect of "Repair what is fixable". */
function TuningSection({
  findings,
  busy,
  onChange,
}: {
  findings: DoctorFinding[];
  /** The id being changed, or null. */
  busy: string | null;
  onChange: (id: string, direction: "apply" | "restore") => void;
}) {
  const { t } = useI18n();
  const [asking, setAsking] = useState<DoctorFinding | null>(null);
  // A tip has nothing to read back, so it is in neither count.
  const present = findings.filter((f) => f.tuning?.present && !f.tuning.tip);
  const applied = present.filter((f) => f.tuning?.applied).length;

  const confirmBody = (f: DoctorFinding) => {
    const id = f.tuning!.id;
    if (id === "snapd") {
      const snaps = f.tuning!.snaps ?? [];
      return snaps.length > 0
        ? t("nodeCleanup.doctor.confirmSnapd", { snaps: snaps.join(", ") })
        : t("nodeCleanup.doctor.confirmSnapdNone");
    }
    return t("nodeCleanup.doctor.confirmDesktop");
  };

  return (
    <div data-testid="doctor-tuning" className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="text-[13px] font-medium">{t("nodeCleanup.title")}</p>
        <p className="text-[13px] text-muted" data-testid="doctor-tuning-summary">
          {t("nodeCleanup.doctor.summary", { applied, total: present.length })}
        </p>
      </div>
      <div className="overflow-hidden rounded-md border border-line">
        <Table>
          <THead>
            <Th tip={t("tips.nodeDoctor.cleanupItem")}>{t("nodeCleanup.doctor.colItem")}</Th>
            <Th tip={t("tips.nodeDoctor.cleanupState")}>{t("nodeCleanup.doctor.colState")}</Th>
            <Th tip={t("tips.nodeDoctor.cleanupAction")}>{t("nodeCleanup.doctor.colAction")}</Th>
          </THead>
          <tbody>
            {findings.map((f) => {
              const info = f.tuning!;
              const state =
                f.status === "unknown"
                  ? "unknown"
                  : !info.present
                    ? "notPresent"
                    : info.tip
                      ? "tip"
                      : info.applied
                      ? "applied"
                      : "notApplied";
              const commands = info.applied ? info.restore_commands : info.apply_commands;
              const mine = busy === info.id;
              return (
                <Tr key={f.check} data-testid={`doctor-tuning-${info.id}`} muted={state === "notPresent"}>
                  <Td className="font-medium">
                    <span className="block">{t(`nodeCleanup.items.${info.id}.name`)}</span>
                    <span className="block text-[12.5px] font-normal text-muted">{t(`nodeCleanup.items.${info.id}.help`)}</span>
                    {state === "notApplied" && info.memory_bytes ? (
                      <span className="block text-[12.5px] font-normal text-muted">
                        {t("nodeCleanup.doctor.holds", { size: formatSize(info.memory_bytes) })}
                      </span>
                    ) : null}
                  </Td>
                  <Td className="whitespace-nowrap text-[13px] text-muted">{t(`nodeCleanup.doctor.state.${state}`)}</Td>
                  <Td>
                    {state === "unknown" || state === "notPresent" ? null : info.can_treat ? (
                      info.applied ? (
                        <Button tip={t("tips.nodeDoctor.restoreCleanup")} size="sm" variant="ghost" loading={mine} disabled={busy !== null} onClick={() => onChange(info.id, "restore")}>
                          {t("nodeCleanup.doctor.restore")}
                        </Button>
                      ) : (
                        <Button tip={t("tips.nodeDoctor.applyCleanup")}
                          size="sm"
                          variant="primary"
                          loading={mine}
                          disabled={busy !== null}
                          onClick={() => (info.consequential ? setAsking(f) : onChange(info.id, "apply"))}
                        >
                          {t("nodeCleanup.doctor.apply")}
                        </Button>
                      )
                    ) : (
                      <InfoTip label={t("nodeCleanup.doctor.runThere")}>
                        <span className="block break-words font-mono text-[12px]">
                          {commands.map((c) => (
                            <span key={c} className="block">
                              {c}
                            </span>
                          ))}
                        </span>
                      </InfoTip>
                    )}
                  </Td>
                </Tr>
              );
            })}
          </tbody>
        </Table>
      </div>
      {asking && (
        <ConfirmModal
          open
          onClose={() => setAsking(null)}
          onConfirm={() => {
            const id = asking.tuning!.id;
            setAsking(null);
            onChange(id, "apply");
          }}
          title={t("nodeCleanup.doctor.confirmTitle", { name: t(`nodeCleanup.items.${asking.tuning!.id}.name`) })}
          message={confirmBody(asking)}
          confirmLabel={t("nodeCleanup.doctor.apply")}
        />
      )}
    </div>
  );
}

function Findings({ report }: { report: DoctorReport }) {
  const { plural, t } = useI18n();
  const [showRest, setShowRest] = useState(false);
  const listed = report.findings.filter((f) => !f.tuning);
  const isProblem = (f: DoctorFinding) => f.status === "warn" || f.status === "broken";
  const problems = groupFindings(listed.filter(isProblem)).flatMap((g) => g.items);
  problems.sort((a, b) => RANK[a.status] - RANK[b.status]);
  const rest = listed.filter((f) => !isProblem(f));
  return (
    <div data-testid="doctor-findings" className="overflow-hidden rounded-md border border-line">
      {problems.length > 0 && (
        <ul data-testid="doctor-problems">
          {problems.map((f) => (
            <Problem key={f.check} f={f} />
          ))}
        </ul>
      )}
      {rest.length > 0 && (
        <Tip text={t("tips.nodeDoctor.toggleOtherChecks")}><button
          type="button"
          onClick={() => setShowRest((v) => !v)}
          aria-expanded={showRest}
          className={cn(
            "flex w-full items-center gap-1 px-3 py-2 text-left text-[12.5px] text-muted hover:text-text",
            problems.length > 0 && "border-t border-line",
          )}
        >
          {showRest ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
          {plural("nodes.doctor.moreChecks", rest.length)}
        </button></Tip>
      )}
      {showRest &&
        groupFindings(rest).map((g) => (
          <div key={g.category} className="border-t border-line">
            <GroupHeader group={g} />
            <ul>
              {g.items.map((f) => (
                <PassedRow key={f.check} f={f} />
              ))}
            </ul>
          </div>
        ))}
    </div>
  );
}

/** Two boot times this far apart are one boot, read twice. */
const BOOT_TOLERANCE_SECONDS = 120;

type RebootOwed = { nodeId: string; checks: string[]; bootedAt: number | null };

/** A fresh answer settles what is still owed a reboot: nothing once the node
 *  has booted since, and after a plain diagnosis only the checks that still
 *  read as waiting. A treat's own answer keeps what it has just made owed. */
function reconcileReboot(held: RebootOwed, next: DoctorReport, fromTreat: boolean): RebootOwed {
  const booted = next.booted_at ?? null;
  const rebooted = booted !== null && held.bootedAt !== null && booted > held.bootedAt + BOOT_TOLERANCE_SECONDS;
  if (rebooted) return { nodeId: held.nodeId, checks: [], bootedAt: booted };
  if (fromTreat) return held;
  const waiting = new Set(next.findings.filter((f) => kernelFixOf(f)?.state === "pending").map((f) => f.check));
  return { ...held, checks: held.checks.filter((c) => waiting.has(c)) };
}

interface Props {
  node: ClusterNode;
  /** A repair changes the machine, so whoever holds the node list reloads it. */
  onChanged: () => void;
  /** The diagnosis came back: what it read of the helper is current. */
  onDiagnosed?: () => void;
  /** Open the helper's install, which asks for its own login. */
  onInstallHelper?: () => void;
}

export default function NodeDoctor({ node, onChanged, onDiagnosed, onInstallHelper }: Props) {
  const { t } = useI18n();
  const [held, setHeld] = useState<{ nodeId: string; report: DoctorReport } | null>(null);
  // A report of another node is not this node's: it is never shown or acted on.
  const report = held && held.nodeId === node.id ? held.report : null;
  const setReport = useCallback((next: DoctorReport) => setHeld({ nodeId: node.id, report: next }), [node.id]);
  // The latest diagnose request: a late answer of an earlier one (a node the
  // dialog has left, or an older call for this one) is dropped whole.
  const latestDiagnose = useRef(0);
  // The node on screen now, for a handler created on an earlier render; null
  // once the dialog is gone.
  const shownNode = useRef<string | null>(node.id);
  shownNode.current = node.id;
  // Cleanups run after the next render has assigned it, so the effect assigns
  // it again; unmounting leaves it null.
  useEffect(() => {
    shownNode.current = node.id;
    return () => {
      shownNode.current = null;
    };
  }, [node.id]);
  // Whether a diagnose is in flight, read by a handler without waiting on a render.
  const diagnoseInFlight = useRef(false);
  const [diagnosing, setDiagnosing] = useState(true);
  const [repairing, setRepairing] = useState(false);
  const [changing, setChanging] = useState<string | null>(null);
  const [forcing, setForcing] = useState<string | null>(null);
  const [sudoPassword, setSudoPassword] = useState("");
  // The checks a repair just fixed that only take effect after a reboot. The
  // plan that said so is gone once the finding is, so it is kept from the
  // report the repair started on.
  const [owedState, setOwedState] = useState<RebootOwed>({
    nodeId: node.id,
    checks: [],
    bootedAt: null,
  });
  const owesReboot: RebootOwed = useMemo(
    () => (owedState.nodeId === node.id ? owedState : { nodeId: node.id, checks: [], bootedAt: null }),
    [owedState, node.id],
  );
  // A change is made against the list of the node it was made for, never another's.
  const setOwesReboot = useCallback(
    (forNode: string, change: (held: RebootOwed) => RebootOwed) =>
      setOwedState((held) => change(held.nodeId === forNode ? held : { nodeId: forNode, checks: [], bootedAt: null })),
    [],
  );
  // Whether the password field has ever been wanted: it stays mounted across
  // the treat's answer, which may have an empty plan, so what was typed is
  // not lost and the field does not jump away under the cursor.
  // It is kept as the id of the node it was wanted for, so it resets on its own
  // when the dialog moves to another node.
  const [passwordWantedFor, setPasswordWantedFor] = useState<string | null>(null);
  const passwordWanted = passwordWantedFor === node.id;
  // The report the handlers read: a click acts on the one now on screen, not on
  // the render that created the handler.
  const reportRef = useRef<DoctorReport | null>(null);
  useEffect(() => {
    reportRef.current = report;
  }, [report]);
  const [errorState, setErrorState] = useState<{ nodeId: string; message: string } | null>(null);
  const error = errorState && errorState.nodeId === node.id ? errorState.message : null;
  const setError = useCallback(
    (message: string | null) => setErrorState(message === null ? null : { nodeId: node.id, message }),
    [node.id],
  );
  // With nothing to show for this node yet, the spinner is the page: the render
  // where the node changes included.
  const loading = diagnosing || (!report && !error);

  // One action at a time: each of them diagnoses again when it is done.
  const busy = repairing || changing !== null;

  // The callback is the page's, new on every render of it: kept out of the
  // deps so a re-render of the page never diagnoses again.
  const diagnosed = useRef(onDiagnosed);
  diagnosed.current = onDiagnosed;
  // The same for the translator: a language change is no reason to ask the node.
  const tRef = useRef(t);
  tRef.current = t;

  const diagnose = useCallback(async () => {
    const mine = ++latestDiagnose.current;
    const stale = () => mine !== latestDiagnose.current;
    diagnoseInFlight.current = true;
    setDiagnosing(true);
    setError(null);
    try {
      const next = await fetchNodeDoctor(node.id);
      if (stale()) return;
      setOwesReboot(node.id, (held) => reconcileReboot(held, next, false));
      setReport(next);
      diagnosed.current?.();
    } catch (e) {
      if (stale()) return;
      setError(e instanceof Error ? e.message : tRef.current("nodes.doctor.diagnoseFailed"));
    } finally {
      if (!stale()) {
        diagnoseInFlight.current = false;
        setDiagnosing(false);
      }
    }
  }, [node.id, setReport, setOwesReboot, setError]);

  useEffect(() => {
    void diagnose();
    // Leaving the node (or the page) drops the read in flight.
    return () => {
      latestDiagnose.current += 1;
      diagnoseInFlight.current = false;
    };
  }, [diagnose]);

  /** A treat's answer is the new report; what it fixed that waits on a reboot
   *  is read against the plan the old one made. */
  const forNode = node.id;
  const taken = (next: DoctorReport) => {
    // A diagnose of this node still in flight may have read it before the
    // treat: its answer must not replace this one.
    if (shownNode.current === forNode && diagnoseInFlight.current) {
      latestDiagnose.current += 1;
      diagnoseInFlight.current = false;
      setDiagnosing(false);
    }
    const current = reportRef.current;
    const needing = new Set((current?.repairs_plan ?? []).filter((p) => p.needs_reboot).map((p) => p.check));
    const done = next.repairs.filter((r) => r.applied && needing.has(r.check)).map((r) => r.check);
    if (done.length > 0) {
      setOwesReboot(node.id, (held) => ({
        nodeId: node.id,
        checks: [...new Set([...held.checks, ...done])],
        bootedAt: held.bootedAt ?? current?.booted_at ?? next.booted_at ?? null,
      }));
    }
    setOwesReboot(node.id, (held) => reconcileReboot(held, next, true));
    setReport(next);
  };

  const repair = async () => {
    if (busy) return;
    setRepairing(true);
    setError(null);
    try {
      taken(await treatNode(node.id, sudoPassword || undefined));
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.doctor.repairFailed"));
    } finally {
      setRepairing(false);
    }
  };

  /** Carry out a gated repair anyway: the operator's decision, for that
   *  check only, after they confirmed what it stops. */
  const force = async (check: string) => {
    if (busy) return;
    setForcing(null);
    setRepairing(true);
    setError(null);
    try {
      taken(await treatNode(node.id, sudoPassword || undefined, { force: [check] }));
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.doctor.repairFailed"));
    } finally {
      setRepairing(false);
    }
  };

  /** Apply or restore one clean-up. Naming it is the only way one changes. */
  const change = async (id: string, direction: "apply" | "restore") => {
    if (busy) return;
    setChanging(id);
    setError(null);
    try {
      taken(await treatNode(node.id, sudoPassword || undefined, { [direction]: [id] }));
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.doctor.repairFailed"));
    } finally {
      setChanging(null);
    }
  };

  // A clean-up is not a fault, so it is neither counted as one nor repaired by
  // the button that repairs faults.
  const faults = (report?.findings ?? []).filter((f) => !f.tuning);
  const tunings = (report?.findings ?? []).filter((f) => f.tuning);
  // The helper install is its own button: the repair never runs it.
  const fixable = faults.filter((f) => f.verdict === "fixable-here" && f.status !== "ok" && !f.install);
  const problems = faults.filter((f) => f.status === "warn" || f.status === "broken");
  const canRepair = fixable.length > 0 && !node.is_control_plane;
  const canInstall =
    onInstallHelper !== undefined &&
    faults.some((f) => f.install || (f.check.startsWith("helper-") && f.status === "warn"));
  const canChange = tunings.some((f) => f.tuning?.can_treat && f.tuning.present);
  // The password is asked for only when the plan has an SSH step that needs
  // one. A control plane too old to send a plan asks as it did.
  const plan = report?.repairs_plan;
  // A clean-up or a kernel setting named by a click rides the same call, so
  // either being on offer asks too: its plan entry is not in `repairs_plan`.
  const kernelOffered = faults.some((f) => {
    const fix = kernelFixOf(f);
    return fix !== null && (fix.state !== "offered" || f.verdict === "needs-a-decision");
  });
  const needsPassword =
    (plan === undefined ? canRepair : plan.some((p) => p.needs_password || p.fallback_needs_password)) || canChange || kernelOffered;
  if (report && needsPassword && !passwordWanted) setPasswordWantedFor(node.id);
  // A reboot is owed for what was just fixed and for a setting written and waiting.
  const pendingReboot = [
    ...new Set([
      ...owesReboot.checks,
      ...faults.filter((f) => kernelFixOf(f)?.state === "pending").map((f) => f.check),
    ]),
  ];

  return (
    <div data-testid={`doctor-${node.id}`}>
      {loading && (
        <p className="flex items-center gap-2 text-[13px] text-muted" role="status">
          <Spinner size="sm" />
          {t("nodes.doctor.running")}
        </p>
      )}

      {report && !loading && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
            <span className={problems.length === 0 ? "text-good" : "text-muted"}>
              {problems.length === 0
                ? t("nodes.doctor.healthy")
                : t("nodes.doctor.problems", { count: problems.length })}
            </span>
            {report.channels.length > 0 && (
              <span className="text-[13px] text-muted">
                {t("nodes.doctor.channels", { channels: report.channels.join(", ") })}
              </span>
            )}
          </div>

          {pendingReboot.length > 0 && (
            <p
              role="status"
              data-testid="doctor-reboot-banner"
              className="rounded-md border border-line bg-bg2 px-3 py-2 text-[13px] text-warn"
            >
              {t("nodes.doctor.rebootBanner", { checks: pendingReboot.map((c) => checkName(t, c)).join(", ") })}
            </p>
          )}

          <Findings report={report} />

          {(passwordWanted || canRepair || canInstall) && (
            <div className="flex flex-wrap items-end gap-3" data-testid="doctor-actions">
              {passwordWanted && (
                <div className="w-full min-[520px]:w-72">
                  <Field
                    label={t("nodes.doctor.sudoPassword")}
                    hint={t(
                      // A repair that needs it outright is the one to explain.
                      (plan ?? []).some((p) => p.fallback_needs_password) && !(plan ?? []).some((p) => p.needs_password)
                        ? "nodes.doctor.sudoFallbackNote"
                        : "nodes.doctor.sudoNote",
                    )}
                  >
                    {(control) => (
                      <Input
                        {...control}
                        type="password"
                        autoComplete="off"
                        value={sudoPassword}
                        onChange={(e) => setSudoPassword(e.target.value)}
                        disabled={busy}
                      />
                    )}
                  </Field>
                </div>
              )}
              {canRepair && (
                <Button tip={t("tips.nodeDoctor.repairFixable")}
                  size="sm"
                  variant="primary"
                  icon={Wrench}
                  loading={repairing}
                  disabled={busy}
                  onClick={repair}
                  className="w-full min-[520px]:w-auto"
                >
                  {repairing ? t("nodes.doctor.repairing") : t("nodes.doctor.repair")}
                </Button>
              )}
              {canInstall && (
                <Button tip={t("tips.nodeDoctor.openHelperInstall")}
                  size="sm"
                  icon={Wrench}
                  disabled={busy}
                  onClick={onInstallHelper}
                  className="w-full min-[520px]:w-auto"
                >
                  {t("nodes.doctor.installHelper")}
                </Button>
              )}
            </div>
          )}

          <ErrorLine>{error}</ErrorLine>

          {report.repairs.length > 0 && (
            <div data-testid="doctor-repairs">
              <p className="mb-1 text-[13px] font-medium">{t("nodes.doctor.repairs")}</p>
              <ul className="space-y-1 text-[13px]">
                {report.repairs.map((r, i) => (
                  <li key={i} className="flex items-start gap-2">
                    <span className={r.applied ? "text-good" : "text-muted"}>
                      {r.applied ? t("nodes.doctor.applied") : t("nodes.doctor.notApplied")}
                    </span>
                    <span className="text-muted">
                      {r.via && (
                        <span className="mr-1.5 whitespace-nowrap text-text" data-testid={`doctor-via-${r.check}`}>
                          {t(`nodes.doctor.via.${r.via}`)}
                        </span>
                      )}
                      {t("nodes.doctor.label", { label: checkName(t, r.check) })} {r.detail}
                    </span>
                    {r.decision && !r.applied && (
                      <Button tip={t("tips.nodeDoctor.forceDockerRestart")}
                        size="sm"
                        variant="danger"
                        disabled={busy}
                        onClick={() => setForcing(r.check)}
                        className="ml-auto shrink-0"
                        data-testid={`doctor-force-${r.check}`}
                      >
                        {t("nodes.doctor.force.button")}
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {forcing && (
            <ConfirmModal
              open
              onClose={() => setForcing(null)}
              onConfirm={() => void force(forcing)}
              title={t("nodes.doctor.force.confirmTitle", { check: checkName(t, forcing), node: node.name })}
              message={t("nodes.doctor.force.confirmBody")}
              confirmLabel={t("nodes.doctor.force.button")}
              confirmVariant="danger"
            />
          )}

          <KernelFixSection findings={faults} node={node} busy={changing} onChange={change} />

          {tunings.length > 0 && <TuningSection findings={tunings} busy={changing ?? (repairing ? "" : null)} onChange={change} />}

        </div>
      )}

      {!report && !loading && <ErrorLine>{error}</ErrorLine>}
    </div>
  );
}
