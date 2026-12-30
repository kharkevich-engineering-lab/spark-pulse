/** What the background health sweep found, for the node page's Findings.
 *
 * The sweep reads the doctor's light checks through the node's agent on an
 * interval and repairs nothing, so each finding here points at the doctor on
 * the node for the fix. A node that could not be asked keeps its last findings
 * and says so: stale is never shown as healthy.
 */

import { checkName } from "@/lib/doctorChecks";
import { useI18n } from "@/lib/i18n";
import type { DoctorFinding, NodeHealth } from "@/lib/types";
import { formatDuration } from "@/lib/utils";
import { Button, InfoTip } from "@/ui";

/** The problems: a warning or a broken check. These are what the count and the
 *  list's dot are about. */
export function sweepProblems(health: NodeHealth | null): DoctorFinding[] {
  return (health?.findings ?? []).filter((f) => f.status === "warn" || f.status === "broken");
}

/** What a check could not say. Shown, but neither a problem nor a pass. */
export function sweepUnknowns(health: NodeHealth | null): DoctorFinding[] {
  return (health?.findings ?? []).filter((f) => f.status === "unknown");
}

/** Whether the sweep has anything to say, so the page can drop "No findings". */
export function sweepSpeaks(health: NodeHealth | null): boolean {
  return !!health && (health.stale || sweepProblems(health).length + sweepUnknowns(health).length > 0);
}

/** When the sweep last heard from the node, in seconds since the epoch. The
 *  API sends unix seconds; an ISO string is read too, so a server that ever
 *  says so does not show NaN. */
export function checkedAtSeconds(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  const asNumber = Number(value);
  if (Number.isFinite(asNumber)) return asNumber;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed / 1000;
}

const TONE: Record<DoctorFinding["status"], string> = {
  ok: "text-muted",
  unknown: "text-muted",
  warn: "text-warn",
  broken: "text-bad",
};

export default function NodeSweep({
  nodeId,
  health,
  onOpenDoctor,
}: {
  nodeId: string;
  health: NodeHealth | null;
  onOpenDoctor: () => void;
}) {
  const { t } = useI18n();
  if (!health || !sweepSpeaks(health)) return null;
  const listed = [...sweepProblems(health), ...sweepUnknowns(health)];
  const checkedAt = checkedAtSeconds(health.checked_at);
  const checked = checkedAt !== null ? new Date(checkedAt * 1000).toLocaleString() : null;
  return (
    <div className="space-y-1.5" data-testid={`node-sweep-${nodeId}`}>
      {health.stale && (
        <p role="note" className="text-[13px] text-warn" data-testid={`node-sweep-stale-${nodeId}`}>
          {health.off
            ? t("nodesPage.sweepOff")
            : t("nodesPage.sweepStale", { reason: health.reason || t("nodesPage.sweepNoReason") })}
          {checked ? ` ${t("nodesPage.sweepKept", { when: checked })}` : ""}
          {checkedAt !== null
            ? ` ${t("nodesPage.sweepAge", {
                age: formatDuration(Math.max(0, Math.floor(Date.now() / 1000 - checkedAt))),
              })}`
            : ""}
        </p>
      )}
      {listed.map((finding) => (
        <p key={finding.check} role="note" className={`flex items-start gap-1.5 text-[13px] ${TONE[finding.status]}`}>
          <span className="min-w-0">
            <span className="font-medium">{t("nodes.doctor.label", { label: checkName(t, finding.check) })}</span> {finding.detail}
          </span>
          {finding.remedy && (
            <InfoTip label={t("nodesPage.howToFix")}>
              <span className="break-words font-mono text-[12px]">{finding.remedy}</span>
            </InfoTip>
          )}
        </p>
      ))}
      {listed.length > 0 && (
        <Button tip={t("tips.nodeSweep.openDoctor")} size="sm" onClick={onOpenDoctor}>
          {t("nodesPage.sweepOpenDoctor")}
        </Button>
      )}
    </div>
  );
}
