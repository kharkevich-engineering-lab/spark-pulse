import { useState } from "react";
import HistoryRange from "@/components/HistoryRange";
import NodePressure, { mergeSignals } from "@/components/nodes/NodePressure";
import { useMetricWindow } from "@/hooks/useMetricWindow";
import { fetchNodeSignals } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { LIVE_WINDOW } from "@/lib/metricHistory";
import type { NodeSignalsWindow } from "@/lib/types";
import { ErrorLine, InfoTip, Section } from "@/ui";

const POLL_MS = 10_000;

/** The window, or what is newer than the live readings already held. */
async function readSignals(id: string, range: number, held: NodeSignalsWindow | null): Promise<NodeSignalsWindow | null> {
  const last = held?.step_seconds === null ? held.series[held.series.length - 1]?.t : undefined;
  const next = await fetchNodeSignals(id, range, last);
  if (!next || next.node_id !== id) return null;
  if (!held || last === undefined) return next;
  // The control plane restarted since: what is held is not its window.
  return mergeSignals(held, next, range) ?? fetchNodeSignals(id, range);
}

/** A node's memory pressure over the window the reader picks. */
export default function NodePressureSection({ nodeId }: { nodeId: string }) {
  const { t } = useI18n();
  const [range, setRange] = useState<number>(LIVE_WINDOW);
  const signals = useMetricWindow<NodeSignalsWindow>(`${nodeId}|${range}`, (held) => readSignals(nodeId, range, held), POLL_MS);
  return (
    <Section
      title={t("pressure.heading")}
      className="overflow-visible"
      actions={
        <>
          <InfoTip label={t("pressure.about")}>{t("pressure.caption")}</InfoTip>
          <HistoryRange value={range} onChange={setRange} />
        </>
      }
    >
      <ErrorLine>{signals.error}</ErrorLine>
      <NodePressure window={signals.data} loading={signals.loading} />
    </Section>
  );
}
