/** The node's privileged helper: one line per unit, state and version.
 *
 * `serve` and `actions` are separate root services and a node can have one
 * running and the other stopped, so each is its own line. A helper that is not
 * there is an explained absence, never drawn as an error: the node still runs
 * engines, it just gives up what the helper does. For the control node the
 * command that installs it is here, with a copy button.
 */

import { useEffect, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { ClusterNode, HelperUnit, HelperUnitState, NodeHelper } from "@/lib/types";
import { Code, ErrorLine, Spinner, TONE_TEXT } from "@/ui";
import type { StatusTone } from "@/ui";


const TONE: Record<HelperUnitState, StatusTone> = {
  RUNNING: "good",
  STOPPED: "warn",
  ABSENT: "muted",
  INCOMPATIBLE: "warn",
  REFUSED: "warn",
  UNKNOWN: "muted",
};

const STATE_LABEL: Record<HelperUnitState, string> = {
  RUNNING: "helper.state.running",
  STOPPED: "helper.state.stopped",
  ABSENT: "helper.state.absent",
  INCOMPATIBLE: "helper.state.incompatible",
  REFUSED: "helper.state.refused",
  UNKNOWN: "helper.state.unknown",
};

const UNIT_LABEL: Record<HelperUnit["unit"], string> = {
  SERVE: "helper.unit.serve",
  ACTIONS: "helper.unit.actions",
  CACHES: "helper.unit.caches",
};

const LOSES: Record<HelperUnit["unit"], string> = {
  SERVE: "helper.loses.serve",
  ACTIONS: "helper.loses.actions",
  CACHES: "helper.loses.caches",
};

function CopyCommand({ command }: { command: string }) {
  const t = useT();
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard refused: the command is on screen to select.
    }
  };
  return (
    <span className="inline-flex items-center gap-2">
      <Code>{command}</Code>
      <button
        type="button"
        onClick={copy}
        aria-label={t("helper.copyCommand", { command })}
        className="flex shrink-0 items-center gap-1.5 text-[13px] text-muted transition-colors hover:text-text"
      >
        {copied ? <Check size={13} className="text-good" /> : <Copy size={13} />}
        {copied ? t("common.copied") : t("common.copy")}
      </button>
    </span>
  );
}

export interface HelperChipProps {
  node: Pick<ClusterNode, "id" | "is_control_plane" | "ssh_user">;
  /** `null` while the read is in flight. */
  helper: NodeHelper | null;
  error?: string | null;
}

export default function HelperChip({ node, helper, error }: HelperChipProps) {
  const t = useT();
  // A read that failed beside one that worked keeps the last reading on screen.
  if (!helper) {
    return error ? <ErrorLine>{t("helper.failed", { error })}</ErrorLine> : <Spinner size="sm" label={t("common.loading")} />;
  }

  // Not there, or there and out of date: either is put right by an install.
  const missing = helper.units.filter(
    (u) => (u.state !== "RUNNING" && u.state !== "UNKNOWN") || (u.state === "RUNNING" && u.currency === "out_of_date"),
  );
  return (
    <div data-testid={`node-helper-${node.id}`} className="space-y-2 text-[12.5px]">
      <ErrorLine>{error ? t("helper.failed", { error }) : null}</ErrorLine>
      {helper.units.map((unit) => (
        <div key={unit.unit} data-testid={`helper-unit-${unit.unit.toLowerCase()}`} data-state={unit.state} className="space-y-0.5">
          <p className="flex flex-wrap items-center gap-x-2">
            <span>{t(UNIT_LABEL[unit.unit])}</span>
            <span className={cn("inline-flex items-center gap-1.5", TONE_TEXT[TONE[unit.state]])}>
              <span aria-hidden className="inline-block h-1.5 w-1.5 rounded-full bg-current" />
              {t(STATE_LABEL[unit.state])}
            </span>
            {unit.state === "RUNNING" && unit.version && <span className="font-mono text-muted">{unit.version}</span>}
          </p>
          {unit.state === "RUNNING" && unit.currency === "out_of_date" && <p className="text-warn">{t("helper.outOfDate")}</p>}
          {unit.state === "RUNNING" && unit.currency === "newer" && <p className="text-muted">{t("helper.newer")}</p>}
          {unit.state !== "RUNNING" && unit.state !== "UNKNOWN" && <p className="text-muted">{t(LOSES[unit.unit])}</p>}
        </div>
      ))}
      {helper.reason && <p className="text-muted">{helper.reason}</p>}
      {missing.length > 0 &&
        (helper.install_command ? (
          <div className="space-y-1">
            <p className="text-muted">{t("helper.installHere")}</p>
            <CopyCommand command={helper.install_command} />
          </div>
        ) : (
          <p className="text-muted">{node.ssh_user ? t("helper.installDoctor") : t("helper.installJoined")}</p>
        ))}
    </div>
  );
}
