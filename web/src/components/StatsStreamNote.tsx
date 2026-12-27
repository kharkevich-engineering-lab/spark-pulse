import { ErrorLine } from "@/ui";
import { useI18n } from "@/lib/i18n";
import type { StreamProblem, UseNodeStatsResult } from "@/hooks/useNodeStats";

/** The reason in the operator's language. The hook gives a code, never a
 *  sentence; only a server error frame brings text of its own. */
function reason(problem: StreamProblem, t: ReturnType<typeof useI18n>["t"]): string {
  switch (problem.code) {
    case "server":
      return t("streams.serverError", { message: problem.message });
    case "lost":
      return t("streams.lost", { time: problem.at });
    case "reconnecting":
      return t("streams.reconnecting");
    case "refused":
      return t("streams.refused");
  }
}

/** Says so when the readings on screen are no longer arriving: frozen numbers
 *  look exactly like current ones, so the page names it, with the reason. */
export default function StatsStreamNote({ stats }: { stats: Pick<UseNodeStatsResult, "stale" | "streamError"> }) {
  const { t } = useI18n();
  if (!stats.stale && !stats.streamError) return null;
  const why = stats.streamError ? reason(stats.streamError, t) : "";
  return <ErrorLine>{stats.stale ? `${t("streams.readingsStale")} ${why}`.trim() : why}</ErrorLine>;
}
