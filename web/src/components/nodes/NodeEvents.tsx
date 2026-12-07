import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { fetchNodeEvents } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { NodeEvent, NodeEventsWindow } from "@/lib/types";
import { Button, EmptyRow, ErrorLine, Table, Td, THead, Th, Tr } from "@/ui";

/**
 * What the node's host reported: Xid, OOM kills, stalls.
 *
 * Stored by the control plane (a kill at 03:00 is read at 09:00), newest first.
 * A node that cannot be asked says so rather than showing an empty list, and a
 * gap says events were missed rather than being hidden. The kind is the
 * reporter's own short identifier (`gpu.xid`), shown as it is.
 */

const POLL_MS = 10_000;
const PAGE = 50;
const COLUMNS = 4;

/** The process and any extra detail, as one short line. */
export function eventDetail(e: NodeEvent): string {
  const who = e.comm ? `${e.comm}${e.pid ? ` (${e.pid})` : ""}` : e.pid ? String(e.pid) : "";
  const extra = Object.entries(e.detail ?? {})
    .map(([k, v]) => `${k}=${v}`)
    .join(" ");
  return [who, extra].filter(Boolean).join(" · ");
}

export function whenOf(e: NodeEvent): string {
  return new Date(e.time_unix_ms).toLocaleString();
}

export default function NodeEvents({ nodeId }: { nodeId: string }) {
  const { t } = useI18n();
  const [win, setWin] = useState<NodeEventsWindow | null>(null);
  const [older, setOlder] = useState<NodeEvent[]>([]);
  // The cursor of the last older page loaded; `undefined` until one is.
  const [olderCursor, setOlderCursor] = useState<number | null | undefined>(undefined);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const alive = useRef(true);

  const load = useCallback(() => {
    return fetchNodeEvents(nodeId, { limit: PAGE })
      .then((w) => {
        if (!alive.current) return;
        setWin(w);
        setError(null);
      })
      .catch((e: unknown) => {
        if (alive.current) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (alive.current) setLoading(false);
      });
  }, [nodeId]);

  useEffect(() => {
    alive.current = true;
    setWin(null);
    setOlder([]);
    setOlderCursor(undefined);
    setLoading(true);
    void load();
    const tick = () => {
      if (!document.hidden) void load();
    };
    const timer = setInterval(tick, POLL_MS);
    document.addEventListener("visibilitychange", tick);
    return () => {
      alive.current = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [load]);

  if (!win) {
    return (
      <>
        <ErrorLine>{error}</ErrorLine>
        {!error && (
          <p className="text-[12.5px] text-muted">{loading ? t("nodeEvents.reading") : t("nodeEvents.none")}</p>
        )}
      </>
    );
  }

  // The newest page is replaced on every poll; older pages are appended once.
  const events = [...win.events, ...older.filter((o) => !win.events.some((e) => e.id === o.id))];
  // Paged by the server's own cursor, never by guessing from a timestamp.
  const cursor = olderCursor === undefined ? win.next_before_id : olderCursor;
  const showOlder = cursor !== null;
  const failed = win.reason === "store_failed";

  const loadOlder = () => {
    if (cursor === null) return;
    setMore(true);
    fetchNodeEvents(nodeId, { limit: PAGE, before_id: cursor })
      .then((w) => {
        setOlder((prev) => [...prev, ...w.events]);
        setOlderCursor(w.next_before_id);
      })
      .catch((e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setMore(false));
  };

  return (
    <div className="space-y-2" data-testid="node-events">
      <ErrorLine>{error}</ErrorLine>
      {win.reachable === false && (
        <div
          data-testid="node-events-unreachable"
          className="rounded-md border border-dashed border-border p-3 text-xs text-text-muted"
        >
          <p className="font-medium text-text">{t("nodeEvents.notReachable")}</p>
          {win.detail && <p>{win.detail}</p>}
          {events.length > 0 && <p>{t("nodeEvents.storedBefore")}</p>}
        </div>
      )}
      {failed && (
        <p data-testid="node-events-store-failed" className="text-[12.5px] text-danger">
          {t("nodeEvents.storeFailed")}
        </p>
      )}
      {win.reachable !== false && !failed && win.detail && (
        <p data-testid="node-events-note" className="text-[12.5px] text-muted">
          {win.detail}
        </p>
      )}
      {(win.reachable !== false || events.length > 0) && (
        <Table>
          <THead>
            <Th>{t("nodeEvents.time")}</Th>
            <Th>{t("nodeEvents.kind")}</Th>
            <Th>{t("nodeEvents.where")}</Th>
            <Th>{t("nodeEvents.detail")}</Th>
          </THead>
          <tbody>
            {events.length === 0 && win.reachable !== false && !failed && (
              <EmptyRow colSpan={COLUMNS}>{t("nodeEvents.none")}</EmptyRow>
            )}
            {events.map((e) =>
              e.gap ? (
                <Tr key={e.id} data-testid="node-event-gap" className="bg-warning/10">
                  <Td muted className="whitespace-nowrap">
                    {whenOf(e)}
                  </Td>
                  <Td colSpan={COLUMNS - 1}>{t("nodeEvents.gap")}</Td>
                </Tr>
              ) : (
                <Tr key={e.id} data-testid="node-event">
                  <Td muted className="whitespace-nowrap" title={e.timestamp}>
                    {whenOf(e)}
                  </Td>
                  <Td>
                    <span className="inline-flex rounded-full border border-border px-2 py-0.5 font-mono text-xs">
                      {e.kind}
                    </span>
                  </Td>
                  <Td mono>
                    {e.run_id ? (
                      <Link to={`/jobs/${encodeURIComponent(e.run_id)}`} className="hover:text-blue2">
                        {e.container_id.slice(0, 12) || e.run_id}
                      </Link>
                    ) : (
                      e.container_id.slice(0, 12)
                    )}
                  </Td>
                  <Td className="max-w-[360px] truncate" title={eventDetail(e)}>
                    {eventDetail(e)}
                  </Td>
                </Tr>
              ),
            )}
          </tbody>
        </Table>
      )}
      {showOlder && (
        <Button size="sm" onClick={loadOlder} disabled={more}>
          {t("nodeEvents.older")}
        </Button>
      )}
    </div>
  );
}
