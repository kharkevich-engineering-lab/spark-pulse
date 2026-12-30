import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { fetchNodeEvents } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { NodeEvent, NodeEventsWindow } from "@/lib/types";
import {
  EmptyRow,
  ErrorLine,
  Pager,
  SearchInput,
  Table,
  Td,
  THead,
  Th,
  Toolbar,
  Tr,
} from "@/ui";

/**
 * What the node's host reported: Xid, OOM kills, stalls.
 *
 * Stored by the control plane (a kill at 03:00 is read at 09:00), newest first.
 * A node that cannot be asked says so rather than showing an empty list, and a
 * gap says events were missed rather than being hidden. The kind is the
 * reporter's own short identifier (`gpu.xid`), shown as it is.
 *
 * Read a page at a time, and searched by the server, so a search covers every
 * stored event and not only the page shown.
 */

const POLL_MS = 10_000;
const PAGE = 25;
/** How long typing rests before the search is asked for. */
const SEARCH_DELAY_MS = 250;
const COLUMNS = 4;

/** The process and any extra detail, as one short line. */
export function eventDetail(e: NodeEvent, t?: (key: string) => string): string {
  const who = e.comm
    ? `${e.comm}${e.pid ? ` (${e.pid})` : ""}`
    : e.pid
      ? String(e.pid)
      : "";
  // An event the agent kept across a restart says so in words.
  const after = e.detail?.reported_after_restart === "true" && t ? t("nodeEvents.afterRestart") : "";
  const extra = Object.entries(e.detail ?? {})
    .filter(([k]) => !(after && k === "reported_after_restart"))
    .map(([k, v]) => `${k}=${v}`)
    .join(" ");
  return [who, after, extra].filter(Boolean).join(" · ");
}

/** What a gap row says, by its reason; neutral for a reason this build does
 *  not know (an older or newer control plane). */
export function gapText(e: NodeEvent, t: (key: string) => string): string {
  const reason = e.detail?.reason;
  if (
    reason === "overflow" ||
    reason === "source_restart" ||
    reason === "agent_restart"
  ) {
    return t(`nodeEvents.gap_${reason}`);
  }
  return t("nodeEvents.gap");
}

export function whenOf(e: NodeEvent): string {
  return new Date(e.time_unix_ms).toLocaleString();
}

/** The kinds that have a name an operator reads; any other shows its own id. */
const KIND_LABELS: Record<string, string> = {
  "mem.oom_kill": "nodeEvents.kindLabel.oomKill",
  "mem.reclaim_stall": "nodeEvents.kindLabel.reclaimStall",
  "net.rdma_reg_mr_failed": "nodeEvents.kindLabel.rdmaRegistration",
  "mem.guard_warn": "nodeEvents.kindLabel.guardWarn",
  "mem.guard_clear": "nodeEvents.kindLabel.guardClear",
  "mem.guard_stop": "nodeEvents.kindLabel.guardStop",
  "mem.guard_kill": "nodeEvents.kindLabel.guardKill",
};

/** Where the reader is: the search, and the cursor of each page gone through
 *  to get here (none on the newest). A cursor is an event's id, so an older
 *  page keeps its rows while new events arrive. */
interface Place {
  q: string;
  cursors: number[];
}

const START: Place = { q: "", cursors: [] };

/** One node's list: a different node is a different list, from its start. */
export default function NodeEvents({ nodeId }: { nodeId: string }) {
  return <EventList key={nodeId} nodeId={nodeId} />;
}

function EventList({ nodeId }: { nodeId: string }) {
  const { t } = useI18n();
  const [typed, setTyped] = useState("");
  const [place, setPlace] = useState<Place>(START);
  // The last page that arrived and the place it was read for: it stays up
  // until the next one is here.
  const [shown, setShown] = useState<{
    place: Place;
    win: NodeEventsWindow;
  } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const q = typed.trim();
    if (q === place.q) return;
    const timer = setTimeout(() => setPlace({ q, cursors: [] }), SEARCH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [typed, place.q]);

  useEffect(() => {
    // An answer for a place the reader has left, or after unmount, is dropped.
    let left = false;
    const load = () =>
      fetchNodeEvents(nodeId, {
        limit: PAGE,
        before_id: place.cursors.at(-1),
        q: place.q || undefined,
      })
        .then((win) => {
          if (left) return;
          setError(null);
          if (win.events.length === 0 && place.cursors.length > 0) {
            // Retention removed the whole page: the one before it is the last.
            setPlace({ ...place, cursors: place.cursors.slice(0, -1) });
            return;
          }
          setShown({ place, win });
        })
        .catch((e: unknown) => {
          if (!left) setError(e instanceof Error ? e.message : String(e));
        });
    void load();
    const tick = () => {
      if (!document.hidden) void load();
    };
    const timer = setInterval(tick, POLL_MS);
    document.addEventListener("visibilitychange", tick);
    return () => {
      left = true;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [nodeId, place]);

  if (!shown) {
    return (
      <>
        <ErrorLine>{error}</ErrorLine>
        {!error && (
          <p className="text-[12.5px] text-muted">
            {t("nodeEvents.reading")}
          </p>
        )}
      </>
    );
  }

  const { win } = shown;
  const { events } = win;
  const { q, cursors } = shown.place;
  const older = win.next_before_id;
  const failed = win.reason === "store_failed";
  // "Nothing reported" is an answer only a node that was actually read can
  // give: one not read yet, or whose agent cannot report, says so instead.
  const notRead = win.reachable === null || win.reason === "agent_old";
  // Whether Xid errors are being watched: an empty list is only "no errors"
  // when the sensor says it is watching.
  const sensor = win.sources?.find((s) => s.source === "sensor");

  return (
    <div className="space-y-2" data-testid="node-events">
      <ErrorLine>{error}</ErrorLine>
      {win.reachable === false && (
        <div
          data-testid="node-events-unreachable"
          className="rounded-md border border-dashed border-border p-3 text-xs text-text-muted"
        >
          <p className="font-medium text-text">
            {t("nodeEvents.notReachable")}
          </p>
          {win.detail && <p>{win.detail}</p>}
          {events.length > 0 && <p>{t("nodeEvents.storedBefore")}</p>}
        </div>
      )}
      {failed && (
        <p
          data-testid="node-events-store-failed"
          className="text-[12.5px] text-danger"
        >
          {t("nodeEvents.storeFailed")}
        </p>
      )}
      {win.reachable === true && sensor && sensor.available !== true && (
        <div
          data-testid="node-events-sensor"
          className="rounded-md border border-dashed border-border p-3 text-xs text-text-muted"
        >
          <p className="font-medium text-text">
            {sensor.available === false
              ? t("nodeEventSources.notWatching")
              : t("nodeEventSources.unknown")}
          </p>
          {sensor.reason && <p>{sensor.reason}</p>}
        </div>
      )}
      {win.reachable !== false && !failed && notRead && (
        <p data-testid="node-events-note" className="text-[12.5px] text-muted">
          {win.reason === "agent_old"
            ? t("nodeEvents.agentOld")
            : t("nodeEvents.notRead")}
        </p>
      )}
      {(events.length > 0 || typed || q) && (
        <Toolbar className="mb-0">
          <SearchInput tip={t("tips.nodeEvents.searchEvents")}
            value={typed}
            onChange={setTyped}
            label={t("nodeEvents.search")}
            clearLabel={t("common.clear")}
          />
        </Toolbar>
      )}
      {events.length === 0 && !q && !failed && win.reachable !== false && !notRead && (
        <p className="text-[12.5px] text-muted">{t("nodeEvents.none")}</p>
      )}
      {(events.length > 0 || q) && (
          <Table>
            <THead>
              <Th tip={t("tips.nodeEvents.colTime")}>{t("nodeEvents.time")}</Th>
              <Th tip={t("tips.nodeEvents.colKind")}>{t("nodeEvents.kind")}</Th>
              <Th tip={t("tips.nodeEvents.colContainer")}>{t("nodeEvents.where")}</Th>
              <Th tip={t("tips.nodeEvents.colDetail")}>{t("nodeEvents.detail")}</Th>
            </THead>
            <tbody>
              {events.length === 0 && (
                <EmptyRow colSpan={COLUMNS}>
                  {t("nodeEvents.noMatch")}
                </EmptyRow>
              )}
              {events.map((e) =>
                e.gap ? (
                  <Tr
                    key={e.id}
                    data-testid="node-event-gap"
                    className="bg-warning/10"
                  >
                    <Td muted className="whitespace-nowrap">
                      {whenOf(e)}
                    </Td>
                    <Td colSpan={COLUMNS - 1}>{gapText(e, t)}</Td>
                  </Tr>
                ) : (
                  <Tr key={e.id} data-testid="node-event">
                    <Td muted className="whitespace-nowrap" title={e.timestamp}>
                      {whenOf(e)}
                    </Td>
                    <Td>
                      <span
                        title={e.kind}
                        className="inline-flex rounded-full border border-border px-2 py-0.5 font-mono text-xs"
                      >
                        {KIND_LABELS[e.kind] ? t(KIND_LABELS[e.kind]) : e.kind}
                      </span>
                    </Td>
                    <Td mono>
                      {e.run_id ? (
                        <Link
                          to={`/jobs/${encodeURIComponent(e.run_id)}`}
                          className="hover:text-blue2"
                        >
                          {e.container_id.slice(0, 12) || e.run_id}
                        </Link>
                      ) : (
                        e.container_id.slice(0, 12)
                      )}
                    </Td>
                    <Td
                      className="max-w-[360px] truncate"
                      title={eventDetail(e, t)}
                    >
                      {eventDetail(e, t)}
                    </Td>
                  </Tr>
                ),
              )}
            </tbody>
          </Table>
        )}
      <Pager
        range={t("nodeEvents.range", {
          from: win.offset + 1,
          to: win.offset + events.length,
          total: win.total,
        })}
        newerLabel={t("nodeEvents.newer")}
        olderLabel={t("nodeEvents.older")}
        onNewer={
          cursors.length > 0
            ? () => setPlace({ q, cursors: cursors.slice(0, -1) })
            : null
        }
        onOlder={
          older !== null
            ? () => setPlace({ q, cursors: [...cursors, older] })
            : null
        }
        // A page that failed can be asked for again.
        busy={shown.place !== place && !error}
      />
    </div>
  );
}
