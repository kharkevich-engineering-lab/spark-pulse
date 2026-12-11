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
  const who = e.comm
    ? `${e.comm}${e.pid ? ` (${e.pid})` : ""}`
    : e.pid
      ? String(e.pid)
      : "";
  const extra = Object.entries(e.detail ?? {})
    .map(([k, v]) => `${k}=${v}`)
    .join(" ");
  return [who, extra].filter(Boolean).join(" · ");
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

/** Merge rows into the held list by id, newest first. A row already held is
 *  replaced (its run may have been resolved since), never duplicated. */
export function mergeEvents(
  held: NodeEvent[],
  incoming: NodeEvent[],
): NodeEvent[] {
  const byId = new Map<number, NodeEvent>();
  for (const e of held) byId.set(e.id, e);
  for (const e of incoming) byId.set(e.id, e);
  return [...byId.values()].sort((x, y) => y.id - x.id);
}

/** Drop rows older than the oldest id the server still holds: retention
 *  removed them there, and a list that kept them would show what is gone.
 *  `null` is a server holding none. */
export function dropRetired(
  rows: NodeEvent[],
  oldestId: number | null,
): NodeEvent[] {
  return oldestId === null ? [] : rows.filter((e) => e.id >= oldestId);
}

/** Pages one poll follows to reach what it already holds, so a burst between
 *  two polls leaves no hole between the newest page and the older ones. */
const CATCH_UP_PAGES = 5;

/** The kinds that have a name an operator reads; any other shows its own id. */
const KIND_LABELS: Record<string, string> = {
  "mem.oom_kill": "nodeEvents.kindLabel.oomKill",
  "mem.reclaim_stall": "nodeEvents.kindLabel.reclaimStall",
  "net.rdma_reg_mr_failed": "nodeEvents.kindLabel.rdmaRegistration",
};

export default function NodeEvents({ nodeId }: { nodeId: string }) {
  const { t } = useI18n();
  // One accumulated list, keyed by id. A poll merges new rows in; it never
  // replaces what is held, so nothing vanishes between pages.
  const [events, setEvents] = useState<NodeEvent[]>([]);
  // How the node stands now (reachable, why not, how many are stored).
  const [meta, setMeta] = useState<NodeEventsWindow | null>(null);
  // The cursor for the next older page, owned by loading older pages and
  // never moved by a poll; `null` when there is none.
  const [cursor, setCursor] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  // Which node and mount a response belongs to: a late answer for another
  // node, or after unmount, is dropped.
  const generation = useRef(0);
  const held = useRef<NodeEvent[]>([]);
  const started = useRef(false);

  const load = useCallback(
    (gen: number) => {
      const current = () => generation.current === gen;
      const newest = held.current.length ? held.current[0].id : 0;
      const first = !started.current;
      const catchUp = async () => {
        const newestPage = await fetchNodeEvents(nodeId, { limit: PAGE });
        if (!current()) return;
        let page = newestPage;
        let rows = page.events;
        // A full page of rows newer than anything held means more arrived
        // than one page carries: follow the cursor down to what is held.
        let hops = 0;
        const gapBelow = () =>
          page.next_before_id !== null &&
          rows.length > 0 &&
          rows[rows.length - 1].id > newest;
        while (!first && gapBelow() && hops < CATCH_UP_PAGES) {
          hops += 1;
          page = await fetchNodeEvents(nodeId, {
            limit: PAGE,
            before_id: page.next_before_id as number,
          });
          if (!current()) return;
          rows = [...rows, ...page.events];
        }
        // The standing of the node is the newest page's, not the last page
        // a catch-up reached; and what retention removed is dropped.
        // The hop limit reached with the gap still open: what is held and what
        // was just read are not contiguous, so the list starts over from the
        // newest page rather than showing a hole.
        const holed = !first && gapBelow();
        held.current = dropRetired(
          mergeEvents(holed ? [] : held.current, rows),
          newestPage.oldest_id,
        );
        setEvents(held.current);
        setMeta(newestPage);
        if (first || holed) {
          started.current = true;
          setCursor(page.next_before_id);
        } else if (newestPage.next_before_id !== null) {
          // There was nothing older when the list opened and now there is: the
          // cursor is the oldest row held, so Show older appears.
          const oldestHeld = held.current[held.current.length - 1]?.id ?? null;
          const serverOldest = newestPage.oldest_id;
          const older =
            oldestHeld !== null &&
            serverOldest !== null &&
            oldestHeld > serverOldest;
          setCursor((prev) => (prev === null && older ? oldestHeld : prev));
        }
        setError(null);
      };
      return catchUp()
        .catch((e: unknown) => {
          if (current()) setError(e instanceof Error ? e.message : String(e));
        })
        .finally(() => {
          if (current()) setLoading(false);
        });
    },
    [nodeId],
  );

  useEffect(() => {
    generation.current += 1;
    const gen = generation.current;
    held.current = [];
    started.current = false;
    setEvents([]);
    setMeta(null);
    setCursor(null);
    setLoading(true);
    void load(gen);
    const tick = () => {
      if (!document.hidden) void load(gen);
    };
    const timer = setInterval(tick, POLL_MS);
    document.addEventListener("visibilitychange", tick);
    return () => {
      // Invalidate every request still in flight for this node and mount.
      generation.current += 1;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [load]);

  if (!meta) {
    return (
      <>
        <ErrorLine>{error}</ErrorLine>
        {!error && (
          <p className="text-[12.5px] text-muted">
            {loading ? t("nodeEvents.reading") : t("nodeEvents.none")}
          </p>
        )}
      </>
    );
  }

  const win = meta;
  const showOlder = cursor !== null;
  const failed = win.reason === "store_failed";
  // "Nothing reported" is an answer only a node that was actually read can
  // give: one not read yet, or whose agent cannot report, says so instead.
  const notRead = win.reachable === null || win.reason === "agent_old";
  // Whether Xid errors are being watched: an empty list is only "no errors"
  // when the sensor says it is watching.
  const sensor = win.sources?.find((s) => s.source === "sensor");

  const loadOlder = () => {
    if (cursor === null) return;
    const gen = generation.current;
    setMore(true);
    fetchNodeEvents(nodeId, { limit: PAGE, before_id: cursor })
      .then((w) => {
        if (generation.current !== gen) return;
        held.current = mergeEvents(held.current, w.events);
        setEvents(held.current);
        setCursor(w.next_before_id);
      })
      .catch((e: unknown) => {
        if (generation.current === gen)
          setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (generation.current === gen) setMore(false);
      });
  };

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
      {(win.reachable !== false || events.length > 0) &&
        !(notRead && events.length === 0) && (
          <Table>
            <THead>
              <Th>{t("nodeEvents.time")}</Th>
              <Th>{t("nodeEvents.kind")}</Th>
              <Th>{t("nodeEvents.where")}</Th>
              <Th>{t("nodeEvents.detail")}</Th>
            </THead>
            <tbody>
              {events.length === 0 &&
                win.reachable !== false &&
                !failed &&
                !notRead && (
                  <EmptyRow colSpan={COLUMNS}>{t("nodeEvents.none")}</EmptyRow>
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
                      title={eventDetail(e)}
                    >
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
