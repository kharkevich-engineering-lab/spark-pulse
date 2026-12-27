/** The node's privileged helper: one line per unit, state and version.
 *
 * `serve` and `actions` are separate root services and a node can have one
 * running and the other stopped, so each is its own line. A helper that is not
 * there is an explained absence, never drawn as an error: the node still runs
 * engines, it just gives up what the helper does. Installing it is the section's
 * button (`HelperInstallDialog`).
 */

import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { ClusterNode, HelperUnit, HelperUnitState, NodeHelper } from "@/lib/types";
import { ErrorLine, Spinner, TONE_TEXT } from "@/ui";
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

export interface HelperChipProps {
  node: Pick<ClusterNode, "id" | "platform" | "helper_update" | "helper_units_behind">;
  /** `null` while the read is in flight. */
  helper: NodeHelper | null;
  error?: string | null;
}

/** Whether the node's helper is behind the agent's release, from the node record. */
function UpdateLine({ node }: { node: HelperChipProps["node"] }) {
  const t = useT();
  return (
    <>
      {node.helper_update === "pending" && (
        <p className="text-warn" data-testid={`helper-update-${node.id}`}>
          {node.helper_units_behind?.length
            ? t("helperUpdate.pendingUnits", { units: node.helper_units_behind.join(", ") })
            : t("helperUpdate.pending")}
        </p>
      )}
      {node.helper_update?.startsWith("unavailable") && (
        <p className="text-muted" data-testid={`helper-update-${node.id}`}>
          {t("helperUpdate.unavailable", { reason: node.helper_update.replace(/^unavailable:?\s*/, "") || "—" })}
        </p>
      )}
    </>
  );
}

export default function HelperChip({ node, helper, error }: HelperChipProps) {
  const t = useT();
  // A read that failed beside one that worked keeps the last reading on screen.
  // The control plane's own record of an upgrade does not depend on the read
  // of the unit states, so it is said while that read loads or has failed.
  if (!helper) {
    return (
      <div className="space-y-2 text-[12.5px]">
        {error ? <ErrorLine>{t("helper.failed", { error })}</ErrorLine> : <Spinner size="sm" label={t("common.loading")} />}
        <UpdateLine node={node} />
      </div>
    );
  }

  const isMac = (node.platform ?? "").startsWith("darwin/");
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
          {unit.state !== "RUNNING" && unit.state !== "UNKNOWN" && <p className="text-muted">{t(isMac ? "helper.loses.mac" : LOSES[unit.unit])}</p>}
        </div>
      ))}
      {helper.reason && <p className="text-muted">{helper.reason}</p>}
      <UpdateLine node={node} />
    </div>
  );
}
