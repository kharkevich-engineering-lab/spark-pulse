import { useCallback, useEffect, useRef, useState } from "react";
import { fetchNodeDoctorHistory } from "@/lib/api";
import { checkName } from "@/lib/doctorChecks";
import { useI18n } from "@/lib/i18n";
import type { DoctorHistoryEvent, DoctorHistoryWindow } from "@/lib/types";
import { Button, EmptyRow, ErrorLine, Table, Td, THead, Th, Tr, useSort } from "@/ui";

/**
 * What the doctor found and did on this node, kept by the control plane.
 *
 * Newest first: reads that found something, treats, each repair with how it
 * was carried out (helper, SSH or a line left for the operator) and whether it
 * applied, and the sweep's changes. The limits are the server's and are said
 * under the list, because a history that quietly forgets reads as one that
 * never had it.
 */

const PAGE = 25;
const POLL_MS = 20_000;
const COLUMNS = 4;

/** Rows merged by id, newest first. A row already held is replaced. */
export function mergeHistory(
  held: DoctorHistoryEvent[],
  incoming: DoctorHistoryEvent[],
): DoctorHistoryEvent[] {
  const bySeq = new Map<number, DoctorHistoryEvent>();
  for (const e of held) bySeq.set(e.seq, e);
  for (const e of incoming) bySeq.set(e.seq, e);
  return [...bySeq.values()].sort((a, b) => b.seq - a.seq);
}

/** A poll's newest page replaces what is held in its range: a held row newer
 *  than the page's oldest that the page no longer carries was trimmed. */
export function replaceFirstPage(
  held: DoctorHistoryEvent[],
  page: DoctorHistoryEvent[],
  full: boolean,
): DoctorHistoryEvent[] {
  // A short page is everything the server holds.
  if (!full || page.length === 0) return mergeHistory([], page);
  const floor = page[page.length - 1].seq;
  return mergeHistory(
    held.filter((e) => e.seq < floor),
    page,
  );
}

const KINDS = ["diagnose", "treat", "repair", "transition"];
const VIAS = ["helper", "ssh", "human"];
const TRIGGERS = ["manual", "mcp", "sweep"];

/** What the row says, in a line. */
export function summary(e: DoctorHistoryEvent, t: (key: string) => string): string {
  const parts: string[] = [];
  if (e.check) parts.push(checkName(t, e.check));
  if (e.status_from || e.status_to) {
    parts.push([e.status_from, e.status_to].filter(Boolean).join(" → "));
  }
  if (e.kind === "repair") {
    parts.push(e.applied ? t("doctorHistory.applied") : t("doctorHistory.notApplied"));
  }
  if (e.detail) parts.push(e.detail);
  return parts.join(" · ");
}

export default function NodeDoctorHistory({
  nodeId,
  refreshKey = 0,
}: {
  nodeId: string;
  /** Changes when a doctor call finished on this page, to read again now. */
  refreshKey?: number;
}) {
  const { t } = useI18n();
  const [events, setEvents] = useState<DoctorHistoryEvent[]>([]);
  const [meta, setMeta] = useState<DoctorHistoryWindow | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const generation = useRef(0);

  const load = useCallback(
    (gen: number) =>
      fetchNodeDoctorHistory(nodeId, { limit: PAGE })
        .then((w) => {
          if (generation.current !== gen) return;
          setMeta(w);
          setEvents((held) => replaceFirstPage(held, w.events, w.events.length >= PAGE));
          setError(null);
        })
        .catch((e: unknown) => {
          if (generation.current === gen) setError(e instanceof Error ? e.message : String(e));
        })
        .finally(() => {
          if (generation.current === gen) setLoading(false);
        }),
    [nodeId],
  );

  useEffect(() => {
    generation.current += 1;
    const gen = generation.current;
    setEvents([]);
    setMeta(null);
    setLoading(true);
    void load(gen);
    const tick = () => {
      if (!document.hidden) void load(gen);
    };
    const timer = setInterval(tick, POLL_MS);
    return () => {
      generation.current += 1;
      clearInterval(timer);
    };
  }, [load, refreshKey]);

  const loadOlder = () => {
    const oldest = events[events.length - 1];
    if (!oldest) return;
    const gen = generation.current;
    setMore(true);
    fetchNodeDoctorHistory(nodeId, { limit: PAGE, before_seq: oldest.seq })
      .then((w) => {
        if (generation.current !== gen) return;
        setEvents((held) => mergeHistory(held, w.events));
        setMeta(w);
      })
      .catch((e: unknown) => {
        if (generation.current === gen) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (generation.current === gen) setMore(false);
      });
  };

  const word = (group: string, list: string[], value: string) =>
    list.includes(value) ? t(`doctorHistory.${group}.${value}`) : value;
  const { sorted, sortable } = useSort(events, {
    time: (e) => (e.timestamp ? new Date(e.timestamp) : null),
    kind: (e) => word("kinds", KINDS, e.kind),
    how: (e) => (e.via ? word("vias", VIAS, e.via) : word("triggers", TRIGGERS, e.trigger)),
  });

  return (
    <div className="space-y-2" data-testid="doctor-history">
      <ErrorLine>{error}</ErrorLine>
      {loading && !meta && <p className="text-[12.5px] text-muted">{t("doctorHistory.reading")}</p>}
      {meta && (
        <Table>
          <THead>
            <Th tip={t("tips.nodeDoctorHistory.colTime")} {...sortable("time")}>{t("doctorHistory.time")}</Th>
            <Th tip={t("tips.nodeDoctorHistory.colKind")} {...sortable("kind")}>{t("doctorHistory.kind")}</Th>
            <Th tip={t("tips.nodeDoctorHistory.colHow")} {...sortable("how")}>{t("doctorHistory.how")}</Th>
            <Th tip={t("tips.nodeDoctorHistory.colWhat")}>{t("doctorHistory.what")}</Th>
          </THead>
          <tbody>
            {events.length === 0 && <EmptyRow colSpan={COLUMNS}>{t("doctorHistory.none")}</EmptyRow>}
            {sorted.map((e) => (
              <Tr key={e.seq} data-testid={`doctor-history-${e.kind}`}>
                <Td muted className="whitespace-nowrap" title={e.timestamp}>
                  {new Date(e.timestamp).toLocaleString()}
                </Td>
                <Td>{word("kinds", KINDS, e.kind)}</Td>
                <Td muted>
                  {[
                    e.via ? word("vias", VIAS, e.via) : "",
                    word("triggers", TRIGGERS, e.trigger),
                    e.principal,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Td>
                <Td className="max-w-[420px] truncate" title={e.action || e.detail}>
                  {summary(e, t)}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
      {meta && events.length < meta.total && (
        <Button tip={t("tips.nodeDoctorHistory.showOlder")} size="sm" onClick={loadOlder} disabled={more}>
          {t("doctorHistory.older")}
        </Button>
      )}
      {meta && (
        <p className="text-[12px] text-muted" data-testid="doctor-history-retention">
          {t("doctorHistory.retention", { max: meta.max_per_node, days: meta.retention_days })}
        </p>
      )}
    </div>
  );
}
