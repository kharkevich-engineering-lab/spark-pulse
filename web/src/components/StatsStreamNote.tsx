import { ErrorLine } from "@/ui";
import { useI18n } from "@/lib/i18n";
import type { UseNodeStatsResult } from "@/hooks/useNodeStats";

/** Says so when the readings on screen are no longer arriving: frozen numbers
 *  look exactly like current ones, so the page names it, with the reason. */
export default function StatsStreamNote({ stats }: { stats: Pick<UseNodeStatsResult, "stale" | "streamError"> }) {
  const { t } = useI18n();
  if (!stats.stale && !stats.streamError) return null;
  const why = stats.streamError ? ` ${stats.streamError}` : "";
  return <ErrorLine>{stats.stale ? `${t("streams.readingsStale")}${why}` : stats.streamError}</ErrorLine>;
}
