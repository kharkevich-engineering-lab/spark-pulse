/** What the background health sweep found, for the node page's Findings.
 *
 * The sweep reads the doctor's light checks through the node's agent on an
 * interval and repairs nothing, so each finding here points at the doctor on
 * the node for the fix. A node that could not be asked keeps its last findings
 * and says so: stale is never shown as healthy.
 */

import { useI18n } from "@/lib/i18n";
import type { DoctorFinding, NodeHealth } from "@/lib/types";
import { Button, InfoTip } from "@/ui";

/** The findings worth a line: everything but a check that passed. */
export function sweepProblems(health: NodeHealth | null): DoctorFinding[] {
  return (health?.findings ?? []).filter((f) => f.status !== "ok");
}

/** Whether the sweep has anything to say, so the page can drop "No findings". */
export function sweepSpeaks(health: NodeHealth | null): boolean {
  return !!health && (health.stale || sweepProblems(health).length > 0);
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
  const problems = sweepProblems(health);
  const checked = health.checked_at ? new Date(health.checked_at * 1000).toLocaleString() : null;
  return (
    <div className="space-y-1.5" data-testid={`node-sweep-${nodeId}`}>
      {health.stale && (
        <p role="note" className="text-[13px] text-warn" data-testid={`node-sweep-stale-${nodeId}`}>
          {t("nodesPage.sweepStale", { reason: health.reason || t("nodesPage.sweepNoReason") })}
          {checked ? ` ${t("nodesPage.sweepKept", { when: checked })}` : ""}
        </p>
      )}
      {problems.map((finding) => (
        <p key={finding.check} role="note" className={`flex items-start gap-1.5 text-[13px] ${TONE[finding.status]}`}>
          <span className="min-w-0">{finding.detail}</span>
          {finding.remedy && (
            <InfoTip label={t("nodesPage.howToFix")}>
              <span className="break-words font-mono text-[12px]">{finding.remedy}</span>
            </InfoTip>
          )}
        </p>
      ))}
      {problems.length > 0 && (
        <Button size="sm" onClick={onOpenDoctor}>
          {t("nodesPage.sweepOpenDoctor")}
        </Button>
      )}
    </div>
  );
}
