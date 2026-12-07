//! The agent's ring of host events (#254).
//!
//! The control plane polls each node with one cursor. For that cursor to mean
//! anything the **ring assigns the one `seq` and the one `boot_epoch` to every
//! event, whatever its source**: the helper's own `PollEvents` ring (#248) is
//! the first source, the GPU sensor's Xid ring (#317) the next, and neither one
//! can move the cursor the control plane holds by restarting.
//!
//! * `seq` starts at 1 and only grows within an epoch.
//! * `boot_epoch` is this ring's creation time, so an agent restart (seqs start
//!   again at 1) is recognisably another ring. A caller's cursor names the
//!   epoch it was taken under; a cursor from another epoch is not a position
//!   here, so the answer starts from the oldest event kept.
//! * The ring keeps [`RING_CAPACITY`] events. `gap` is true when events the
//!   caller never saw were dropped for want of room, or when a source said it
//!   dropped some.
//!
//! A source is a [`Source`]: polled whenever the control plane asks, it
//! returns what it has not yet reported and whether it lost any. A source that
//! cannot be reached reports nothing; unavailability is the source's own state,
//! never an event.

use std::collections::VecDeque;
use std::sync::Mutex;

use prost::Message;
use spark_pulse_helper::proto as hp;

use crate::proto::{GetHostEvents, HostEvents, InvokeHelper, StampedHostEvent};

use super::helper::{self, Paths};

/// Events kept. The control plane keeps the same number per node.
pub const RING_CAPACITY: usize = 1000;

/// A page when the caller names none, and the most one answer carries.
pub const DEFAULT_PAGE: u32 = 200;
pub const MAX_PAGE: u32 = 1000;

/// One event with the identity its source gave it.
#[derive(Debug, Clone)]
pub struct Sourced {
    pub event: hp::HostEvent,
    /// The source's own epoch and position: stable across this agent's restarts.
    /// A position of 0 is "the source did not say".
    pub epoch: u64,
    pub seq: u64,
    /// A record that the source lost events here, not an event it reported.
    pub gap: bool,
}

/// Why a source lost events.
pub const REASON_OVERFLOW: &str = "overflow";
pub const REASON_SOURCE_RESTART: &str = "source_restart";

/// A loss as an event of its own: it gets its own `seq` in the ring, is
/// delivered and acknowledged like any other event (so a gap-only answer
/// advances the cursor and a failed store reads it again), and two losses are
/// two records. `position` is where in the source the loss happened.
pub fn gap_record(epoch: u64, position: u64, reason: &str) -> Sourced {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0);
    let mut event = hp::HostEvent {
        time_unix_ms: now,
        source: "agent".into(),
        kind: GAP_KIND.into(),
        ..Default::default()
    };
    event.detail.insert("reason".into(), reason.into());
    Sourced {
        event,
        epoch,
        seq: position.max(1),
        gap: true,
    }
}

/// The kind of a gap record.
pub const GAP_KIND: &str = "gap";

/// What one source had to report.
#[derive(Debug, Default)]
pub struct Batch {
    /// Events and gap records, in the order they happened.
    pub events: Vec<Sourced>,
}

/// Where host events come from. Implemented by the helper's ring today and by
/// the GPU sensor's later.
pub trait Source: Send {
    /// The name every event of this source carries as its identity.
    fn name(&self) -> &'static str;
    fn poll(&mut self) -> Batch;
}

struct Stamped {
    seq: u64,
    /// The source's name; a gap record's is `<name>:gap`, so a loss never
    /// shares an identity with an event at the same position.
    source: String,
    item: Sourced,
}

struct Inner {
    events: VecDeque<Stamped>,
    /// The last `seq` assigned; 0 before any.
    last_seq: u64,
}

/// The ring itself: stamping, capacity, cursors.
pub struct Ring {
    capacity: usize,
    epoch: u64,
    inner: Mutex<Inner>,
}

impl Ring {
    pub fn new(capacity: usize) -> Self {
        let epoch = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(1)
            .max(1);
        Self::with_epoch(capacity, epoch)
    }

    pub fn with_epoch(capacity: usize, epoch: u64) -> Self {
        Self {
            capacity: capacity.max(1),
            epoch,
            inner: Mutex::new(Inner {
                events: VecDeque::new(),
                last_seq: 0,
            }),
        }
    }

    /// Stamp and keep one batch. Every event gets the next `seq`, in order.
    pub fn push(&self, source: &'static str, batch: Batch) {
        let mut inner = self.inner.lock().unwrap();
        for item in batch.events {
            inner.last_seq += 1;
            let seq = inner.last_seq;
            let source = if item.gap {
                format!("{source}:gap")
            } else {
                source.to_string()
            };
            inner.events.push_back(Stamped { seq, source, item });
            if inner.events.len() > self.capacity {
                inner.events.pop_front();
            }
        }
    }

    /// The events after `request.after_seq`, oldest first.
    pub fn read(&self, request: &GetHostEvents) -> HostEvents {
        let inner = self.inner.lock().unwrap();
        // A cursor from another ring is not a position in this one.
        let after = if request.boot_epoch != 0 && request.boot_epoch != self.epoch {
            0
        } else {
            request.after_seq
        };
        let page = match request.max {
            0 => DEFAULT_PAGE,
            n => n.min(MAX_PAGE),
        } as usize;
        // The caller wants `after + 1` onwards; if the oldest kept is later,
        // the ones between were dropped before it came back for them.
        let dropped = matches!(
            inner.events.front().map(|e| e.seq),
            Some(first) if first > after.saturating_add(1)
        );
        let events: Vec<StampedHostEvent> = inner
            .events
            .iter()
            .filter(|e| e.seq > after)
            .take(page)
            .map(|e| StampedHostEvent {
                seq: e.seq,
                event: Some(e.item.event.clone()),
                source: e.source.clone(),
                source_epoch: e.item.epoch,
                source_seq: e.item.seq,
            })
            .collect();
        let next_seq = events
            .last()
            .map(|e| e.seq)
            .unwrap_or(after.min(inner.last_seq));
        // Only the ring's own overflow is a flag: it is computed from the
        // caller's cursor, so it is repeated until the cursor passes it. A
        // source's loss is a record in the ring instead.
        let gap = dropped;
        HostEvents {
            events,
            next_seq,
            boot_epoch: self.epoch,
            gap,
        }
    }
}

/// The ring and the sources feeding it.
pub struct Hub {
    ring: Ring,
    sources: Mutex<Vec<Box<dyn Source>>>,
}

impl Hub {
    /// A ring fed by the helper's `serve` unit.
    pub fn new(paths: Paths) -> Self {
        Self::with_sources(
            Ring::new(RING_CAPACITY),
            vec![Box::new(HelperSource::new(paths))],
        )
    }

    pub fn with_sources(ring: Ring, sources: Vec<Box<dyn Source>>) -> Self {
        Self {
            ring,
            sources: Mutex::new(sources),
        }
    }

    /// Pull what every source has, then answer from the ring. Blocking: a
    /// source talks to a socket.
    pub fn poll(&self, request: &GetHostEvents) -> HostEvents {
        // One caller polls the sources; a concurrent one is answered from the
        // ring as it stands rather than waiting on, or repeating, the poll.
        // Polling is what mutates a source's cursor, so two at once would read
        // the same page twice and push it twice.
        if let Ok(mut sources) = self.sources.try_lock() {
            for source in sources.iter_mut() {
                self.ring.push(source.name(), source.poll());
            }
        }
        self.ring.read(request)
    }
}

/// The helper's own event ring, read through its `serve` unit.
///
/// Holds the helper's cursor and epoch, which are the helper's and never
/// leave this agent: when the helper restarts (a new epoch) the cursor goes
/// back to 0 and the ring's `seq` carries on regardless.
pub struct HelperSource {
    paths: Paths,
    cursor: u64,
    epoch: Option<u64>,
    /// The last loss reported as `(epoch, position, reason)`: a page that keeps saying
    /// `gap` for the same loss is one record, not one per poll.
    last_gap: Option<(u64, u64, &'static str)>,
    /// The last page said `gap`: a flag that stays up is one loss, reported on
    /// its rising edge.
    flag_up: bool,
}

/// Pages drained per poll, so a flood cannot hold one request for ever. A
/// restart's re-read of the new ring from its start has an allowance of its
/// own: it does not use these up.
const MAX_PAGES: usize = 5;

/// Epoch changes followed in one poll.
const MAX_RESTARTS: usize = 3;

impl HelperSource {
    pub fn new(paths: Paths) -> Self {
        Self {
            paths,
            cursor: 0,
            epoch: None,
            last_gap: None,
            flag_up: false,
        }
    }

    /// A gap record for a loss at `position`, unless that loss was reported.
    fn gap_once(&mut self, epoch: u64, position: u64, reason: &'static str) -> Option<Sourced> {
        if self.last_gap == Some((epoch, position, reason)) {
            return None;
        }
        self.last_gap = Some((epoch, position, reason));
        Some(gap_record(epoch, position, reason))
    }

    /// One `PollEvents` to the `serve` unit; `None` when it cannot be reached
    /// or answers with anything but events.
    fn ask(&self) -> Option<hp::HelperEvents> {
        let request = hp::HelperRequest {
            id: 1,
            action: Some(hp::helper_request::Action::PollEvents(hp::PollEvents {
                after_cursor: self.cursor,
                max: DEFAULT_PAGE,
            })),
        }
        .encode_to_vec();
        let invoke = InvokeHelper {
            unit: hp::Unit::Serve as i32,
            request,
        };
        let answer = helper::invoke(&self.paths, &invoke).ok()?;
        match hp::HelperReply::decode(answer.reply.as_slice()) {
            Ok(hp::HelperReply {
                outcome: Some(hp::helper_reply::Outcome::Events(events)),
                ..
            }) => Some(events),
            _ => None,
        }
    }
}

impl Source for HelperSource {
    fn name(&self) -> &'static str {
        "helper"
    }

    fn poll(&mut self) -> Batch {
        let mut batch = Batch::default();
        // Restarts seen this poll: every ask is compared with the epoch held,
        // so a second restart between two asks is not taken for the first. A
        // helper that changes epoch on every ask is given up on after a few.
        let mut restarts = 0;
        let mut pages = 0;
        // At most MAX_PAGES pages of events, plus the one extra ask a restart
        // costs (the answer that revealed it is not a page of events).
        while pages < MAX_PAGES {
            // Unreachable, absent or refused: nothing to report, and the
            // cursor stays where it was.
            let Some(page) = self.ask() else { break };
            let known = self.epoch;
            if known.is_some_and(|epoch| epoch != page.epoch) {
                if restarts >= MAX_RESTARTS {
                    break;
                }
                // The helper restarted: the cursor named a position in a ring
                // that is gone, so this page may have skipped events. Whatever
                // the old ring held past it is lost, and that is a record; the
                // new ring is then read from its beginning.
                restarts += 1;
                batch
                    .events
                    .extend(self.gap_once(page.epoch, 1, REASON_SOURCE_RESTART));
                self.epoch = Some(page.epoch);
                self.cursor = 0;
                continue;
            }
            pages += 1;
            self.epoch = Some(page.epoch);
            // Each event's position is the helper's own, never inferred from
            // the cursor: a ring that wrapped skips positions. A gap between
            // the cursor and the first position is the loss, but only once
            // this source has been read in this epoch: what came before the
            // agent first looked is not something it lost.
            let first = page.events.first().map(|e| e.seq).filter(|&s| s != 0);
            let wrapped = known == Some(page.epoch)
                && first.is_some_and(|seq| seq > self.cursor.saturating_add(1));
            let rising = page.gap && !self.flag_up;
            self.flag_up = page.gap;
            if wrapped || (rising && known == Some(page.epoch)) {
                let position = first.unwrap_or(self.cursor + 1);
                batch
                    .events
                    .extend(self.gap_once(page.epoch, position, REASON_OVERFLOW));
            }
            let full = page.events.len() as u32 >= DEFAULT_PAGE;
            let moved = page.next_cursor != self.cursor;
            self.cursor = page.next_cursor;
            batch
                .events
                .extend(page.events.into_iter().map(|event| Sourced {
                    epoch: page.epoch,
                    seq: event.seq,
                    event,
                    gap: false,
                }));
            if !(full && moved) {
                break;
            }
        }
        batch
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::os::unix::net::UnixListener;
    use std::sync::Arc;

    fn event(kind: &str) -> hp::HostEvent {
        hp::HostEvent {
            kind: kind.into(),
            source: "test".into(),
            ..Default::default()
        }
    }

    fn batch(kinds: &[&str]) -> Batch {
        Batch {
            events: kinds
                .iter()
                .enumerate()
                .map(|(i, k)| Sourced {
                    event: event(k),
                    epoch: 1,
                    seq: i as u64 + 1,
                    gap: false,
                })
                .collect(),
        }
    }

    fn ask(after: u64, epoch: u64) -> GetHostEvents {
        GetHostEvents {
            after_seq: after,
            max: 0,
            boot_epoch: epoch,
        }
    }

    fn kinds_of(got: &HostEvents) -> Vec<String> {
        got.events
            .iter()
            .map(|e| e.event.as_ref().unwrap().kind.clone())
            .collect()
    }

    fn reason_of(e: &StampedHostEvent) -> String {
        e.event
            .as_ref()
            .unwrap()
            .detail
            .get("reason")
            .cloned()
            .unwrap_or_default()
    }

    struct Queue(Arc<Mutex<Vec<Batch>>>);

    impl Source for Queue {
        fn name(&self) -> &'static str {
            "queue"
        }

        fn poll(&mut self) -> Batch {
            let mut queued = self.0.lock().unwrap();
            if queued.is_empty() {
                Batch::default()
            } else {
                queued.remove(0)
            }
        }
    }

    #[test]
    fn one_seq_runs_across_two_sources() {
        let a = Arc::new(Mutex::new(vec![batch(&["gpu.xid"])]));
        let b = Arc::new(Mutex::new(vec![batch(&[
            "mem.oom_kill",
            "mem.reclaim_stall",
        ])]));
        let hub = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(Queue(a)), Box::new(Queue(b))],
        );
        let got = hub.poll(&ask(0, 0));
        let seqs: Vec<u64> = got.events.iter().map(|e| e.seq).collect();
        assert_eq!(seqs, vec![1, 2, 3]);
        assert_eq!(got.next_seq, 3);
        assert_eq!(got.boot_epoch, 7);
        assert!(!got.gap);
    }

    #[test]
    fn polling_twice_does_not_repeat() {
        let q = Arc::new(Mutex::new(vec![batch(&["a", "b"]), batch(&["c"])]));
        let hub = Hub::with_sources(Ring::with_epoch(10, 7), vec![Box::new(Queue(q))]);
        let first = hub.poll(&ask(0, 7));
        assert_eq!(first.events.len(), 2);
        let second = hub.poll(&ask(first.next_seq, 7));
        assert_eq!(second.events.len(), 1);
        assert_eq!(second.events[0].seq, 3);
        let third = hub.poll(&ask(second.next_seq, 7));
        assert!(third.events.is_empty());
        assert_eq!(third.next_seq, 3, "the cursor stays where it was");
    }

    #[test]
    fn overflow_drops_the_oldest_and_says_so() {
        let ring = Ring::with_epoch(3, 7);
        ring.push("q", batch(&["1", "2", "3", "4", "5"]));
        // A caller that had seen up to 1 missed 2.
        let late = ring.read(&ask(1, 7));
        assert!(late.gap);
        let seqs: Vec<u64> = late.events.iter().map(|e| e.seq).collect();
        assert_eq!(seqs, vec![3, 4, 5]);
        // One that kept up missed nothing.
        let current = ring.read(&ask(2, 7));
        assert!(!current.gap);
        assert_eq!(current.events.len(), 3);
        // The ring's own overflow is repeated until the cursor passes it.
        assert!(ring.read(&ask(1, 7)).gap);
    }

    #[test]
    fn a_cursor_from_another_epoch_starts_from_the_oldest() {
        let ring = Ring::with_epoch(10, 8);
        ring.push("q", batch(&["a", "b"]));
        // The caller held 500 under epoch 7; this ring is epoch 8.
        let got = ring.read(&ask(500, 7));
        assert_eq!(got.boot_epoch, 8);
        assert_eq!(got.events.len(), 2, "nothing is dropped or skipped");
        assert!(!got.gap);
    }

    #[test]
    fn a_page_is_bounded() {
        let ring = Ring::with_epoch(10, 7);
        ring.push("q", batch(&["a", "b", "c"]));
        let got = ring.read(&GetHostEvents {
            after_seq: 0,
            max: 2,
            boot_epoch: 0,
        });
        assert_eq!(got.events.len(), 2);
        assert_eq!(got.next_seq, 2);
    }

    #[test]
    fn a_gap_record_has_its_own_seq_and_a_name_of_its_own() {
        let ring = Ring::with_epoch(10, 7);
        let mut b = batch(&["a"]);
        b.events.push(gap_record(5, 3, REASON_OVERFLOW));
        ring.push("helper", b);
        let got = ring.read(&ask(0, 7));
        assert_eq!(got.events.len(), 2);
        assert_eq!(got.events[1].seq, 2);
        assert_eq!(got.events[1].source, "helper:gap");
        assert_eq!(got.events[1].source_seq, 3);
        assert_eq!(reason_of(&got.events[1]), "overflow");
    }

    #[test]
    fn a_gap_only_answer_advances_the_cursor_and_two_gaps_are_two_records() {
        let ring = Ring::with_epoch(10, 7);
        ring.push(
            "helper",
            Batch {
                events: vec![gap_record(5, 1, REASON_SOURCE_RESTART)],
            },
        );
        let first = ring.read(&ask(0, 7));
        assert_eq!(first.events.len(), 1);
        assert_eq!(first.next_seq, 1, "a gap-only answer moves the cursor");
        // Taken: it is not reported again.
        let again = ring.read(&ask(first.next_seq, 7));
        assert!(again.events.is_empty());
        // A failed store reads it again from the old cursor.
        assert_eq!(ring.read(&ask(0, 7)).events.len(), 1);
        // A second loss is a second record.
        ring.push(
            "helper",
            Batch {
                events: vec![gap_record(6, 1, REASON_SOURCE_RESTART)],
            },
        );
        let second = ring.read(&ask(first.next_seq, 7));
        assert_eq!(second.events.len(), 1);
        assert_eq!(second.events[0].seq, 2);
    }

    /// A scratch `serve` unit answering `PollEvents` from a script; returns the
    /// cursors it was asked with.
    fn serve(socket: &std::path::Path, replies: Vec<hp::HelperEvents>) -> Arc<Mutex<Vec<u64>>> {
        let listener = UnixListener::bind(socket).unwrap();
        let seen = Arc::new(Mutex::new(Vec::new()));
        let kept = seen.clone();
        std::thread::spawn(move || {
            let mut script = replies.into_iter().peekable();
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut len = [0u8; 4];
                if stream.read_exact(&mut len).is_err() {
                    continue;
                }
                let mut body = vec![0u8; u32::from_be_bytes(len) as usize];
                let _ = stream.read_exact(&mut body);
                if let Ok(hp::HelperRequest {
                    action: Some(hp::helper_request::Action::PollEvents(p)),
                    ..
                }) = hp::HelperRequest::decode(body.as_slice())
                {
                    kept.lock().unwrap().push(p.after_cursor);
                }
                let Some(events) = script.next() else { return };
                let reply = hp::HelperReply {
                    id: 1,
                    outcome: Some(hp::helper_reply::Outcome::Events(events)),
                }
                .encode_to_vec();
                let _ = stream.write_all(&(reply.len() as u32).to_be_bytes());
                let _ = stream.write_all(&reply);
            }
        });
        seen
    }

    /// A helper page whose events sit at the helper's own positions.
    fn page_at(epoch: u64, next: u64, events: &[(u64, &str)]) -> hp::HelperEvents {
        hp::HelperEvents {
            events: events
                .iter()
                .map(|(seq, k)| hp::HostEvent {
                    seq: *seq,
                    ..event(k)
                })
                .collect(),
            next_cursor: next,
            epoch,
            gap: false,
        }
    }

    /// Positions 1.. in order.
    fn page(epoch: u64, next: u64, kinds: &[&str]) -> hp::HelperEvents {
        let events: Vec<(u64, &str)> = kinds
            .iter()
            .enumerate()
            .map(|(i, k)| (i as u64 + 1, *k))
            .collect();
        page_at(epoch, next, &events)
    }

    fn paths(dir: &std::path::Path) -> Paths {
        Paths {
            serve: dir.join("helper.sock"),
            actions: dir.join("actions.sock"),
            caches: dir.join("caches.sock"),
            binary: dir.join("spark-pulse-helper"),
        }
    }

    fn helper_hub(paths: Paths, epoch: u64) -> Hub {
        Hub::with_sources(
            Ring::with_epoch(10, epoch),
            vec![Box::new(HelperSource::new(paths))],
        )
    }

    #[test]
    fn a_helper_restart_is_a_gap_record_and_its_new_ring_is_read_from_the_start() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        let seen = serve(
            &paths.serve,
            vec![
                page(1, 2, &["a", "b"]),
                // The helper restarted: epoch 2, and this page answered a
                // cursor of 2 from a ring that no longer exists.
                page_at(2, 5, &[(5, "skipped")]),
                // Asked again from 0, its new ring.
                page(2, 1, &["c"]),
            ],
        );
        let hub = helper_hub(paths, 7);
        let first = hub.poll(&ask(0, 7));
        assert_eq!(first.events.len(), 2);
        let second = hub.poll(&ask(first.next_seq, 7));
        assert_eq!(kinds_of(&second), vec!["gap", "c"]);
        let seqs: Vec<u64> = second.events.iter().map(|e| e.seq).collect();
        assert_eq!(seqs, vec![3, 4], "the ring's seq carries on");
        assert_eq!(reason_of(&second.events[0]), "source_restart");
        assert_eq!(*seen.lock().unwrap(), vec![0, 2, 0]);
    }

    #[test]
    fn a_helper_that_restarted_to_an_empty_ring_still_yields_a_gap_only_answer() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        serve(
            &paths.serve,
            vec![page(1, 1, &["a"]), page_at(2, 0, &[]), page_at(2, 0, &[])],
        );
        let hub = helper_hub(paths, 7);
        let first = hub.poll(&ask(0, 7));
        let second = hub.poll(&ask(first.next_seq, 7));
        assert_eq!(kinds_of(&second), vec!["gap"]);
        assert_eq!(second.next_seq, 2, "a gap-only answer advances the cursor");
    }

    #[test]
    fn a_helper_that_is_not_there_reports_nothing_and_no_gap() {
        let dir = tempfile::tempdir().unwrap();
        let hub = helper_hub(paths(dir.path()), 7);
        let got = hub.poll(&ask(0, 0));
        assert!(got.events.is_empty());
        assert!(!got.gap);
        assert_eq!(got.boot_epoch, 7);
    }

    #[test]
    fn every_event_carries_the_position_the_helper_gave_it() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        // The helper's ring wrapped: its positions skip.
        serve(
            &paths.serve,
            vec![page_at(5, 9, &[(4, "a"), (7, "b"), (9, "c")])],
        );
        let got = helper_hub(paths, 7).poll(&ask(0, 7));
        let ids: Vec<(String, u64, u64)> = got
            .events
            .iter()
            .map(|e| (e.source.clone(), e.source_epoch, e.source_seq))
            .collect();
        assert_eq!(
            ids,
            vec![
                ("helper".to_string(), 5, 4),
                ("helper".to_string(), 5, 7),
                ("helper".to_string(), 5, 9)
            ],
            "never cursor + 1 + i"
        );
    }

    #[test]
    fn a_wrapped_helper_ring_read_again_by_a_restarted_agent_has_the_same_identities() {
        let wrapped = || page_at(5, 9, &[(4, "a"), (7, "b"), (9, "c")]);
        let identities = |epoch: u64| -> Vec<(u64, u64)> {
            let dir = tempfile::tempdir().unwrap();
            let paths = paths(dir.path());
            serve(&paths.serve, vec![wrapped()]);
            helper_hub(paths, epoch)
                .poll(&ask(0, 0))
                .events
                .iter()
                .map(|e| (e.source_epoch, e.source_seq))
                .collect()
        };
        assert_eq!(identities(7), identities(8));
    }

    #[test]
    fn the_first_read_of_a_wrapped_ring_is_not_a_loss_but_a_later_one_is() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        serve(
            &paths.serve,
            vec![
                // The agent's first look: positions start at 40.
                page_at(5, 41, &[(40, "a"), (41, "b")]),
                // Next: 43 follows 41, so 42 was overwritten before it was read.
                page_at(5, 43, &[(43, "c")]),
            ],
        );
        let hub = helper_hub(paths, 7);
        let first = hub.poll(&ask(0, 7));
        assert_eq!(kinds_of(&first), vec!["a", "b"]);
        let second = hub.poll(&ask(first.next_seq, 7));
        assert_eq!(kinds_of(&second), vec!["gap", "c"]);
        assert_eq!(reason_of(&second.events[0]), "overflow");
        assert_eq!(second.events[0].source_seq, 43);
    }

    #[test]
    fn a_persistent_gap_flag_at_the_same_position_is_one_record() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        let mut flagged = page_at(5, 12, &[(12, "x")]);
        flagged.gap = true;
        let again = || {
            let mut p = page_at(5, 12, &[]);
            p.gap = true;
            p
        };
        serve(
            &paths.serve,
            vec![page_at(5, 1, &[(1, "a")]), flagged, again(), again()],
        );
        let hub = helper_hub(paths, 7);
        let first = hub.poll(&ask(0, 7));
        let second = hub.poll(&ask(first.next_seq, 7));
        assert_eq!(kinds_of(&second), vec!["gap", "x"]);
        let third = hub.poll(&ask(second.next_seq, 7));
        assert!(
            kinds_of(&third).is_empty(),
            "the same loss is not reported twice"
        );
    }

    #[test]
    fn a_restart_does_not_use_up_the_allowance_of_pages() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        let mut replies = vec![page(1, 1, &["a"]), page_at(2, 9, &[(9, "skipped")])];
        // The new ring read from its start, every page full, until the cap.
        let full = |n: u64| {
            let events: Vec<(u64, String)> = (0..DEFAULT_PAGE as u64)
                .map(|i| (n * 1000 + i + 1, "e".to_string()))
                .collect();
            let refs: Vec<(u64, &str)> = events.iter().map(|(s, k)| (*s, k.as_str())).collect();
            page_at(2, n * 1000 + DEFAULT_PAGE as u64, &refs)
        };
        for n in 0..MAX_PAGES as u64 {
            replies.push(full(n));
        }
        let seen = serve(&paths.serve, replies);
        let hub = helper_hub(paths, 7);
        hub.poll(&ask(0, 7));
        hub.poll(&ask(1, 7));
        // Two asks for the first poll's single page... then the restart's ask
        // and MAX_PAGES pages of the new ring.
        assert_eq!(seen.lock().unwrap().len(), 1 + 1 + MAX_PAGES);
    }

    #[test]
    fn a_second_restart_between_two_asks_is_a_second_gap() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        serve(
            &paths.serve,
            vec![
                page(1, 1, &["a"]),
                // Epoch 2 on the next ask, then 3 on the re-read.
                page_at(2, 4, &[(4, "x")]),
                page_at(3, 9, &[(9, "y")]),
                page(3, 1, &["z"]),
            ],
        );
        let hub = helper_hub(paths, 7);
        let first = hub.poll(&ask(0, 7));
        let second = hub.poll(&ask(first.next_seq, 7));
        let reasons: Vec<String> = second
            .events
            .iter()
            .filter(|e| e.event.as_ref().unwrap().kind == "gap")
            .map(reason_of)
            .collect();
        assert_eq!(reasons, vec!["source_restart", "source_restart"]);
        assert_eq!(kinds_of(&second).last().map(String::as_str), Some("z"));
    }

    #[test]
    fn a_loss_of_another_reason_at_the_same_position_is_its_own_record() {
        let mut source = HelperSource::new(paths(std::path::Path::new("/nonexistent")));
        assert!(source.gap_once(5, 1, REASON_SOURCE_RESTART).is_some());
        assert!(source.gap_once(5, 1, REASON_SOURCE_RESTART).is_none());
        assert!(source.gap_once(5, 1, REASON_OVERFLOW).is_some());
    }

    #[test]
    fn a_concurrent_caller_is_answered_from_the_ring_without_polling() {
        let polled = Arc::new(Mutex::new(0usize));
        struct Slow(Arc<Mutex<usize>>, std::sync::mpsc::Receiver<()>);
        impl Source for Slow {
            fn name(&self) -> &'static str {
                "slow"
            }
            fn poll(&mut self) -> Batch {
                *self.0.lock().unwrap() += 1;
                // Held until the test lets go, with the source lock taken.
                let _ = self.1.recv();
                batch(&["a"])
            }
        }
        let (release, wait) = std::sync::mpsc::channel();
        let hub = Arc::new(Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(Slow(polled.clone(), wait))],
        ));
        let first = {
            let hub = hub.clone();
            std::thread::spawn(move || hub.poll(&ask(0, 7)))
        };
        // Wait until the first caller is inside the source.
        while *polled.lock().unwrap() == 0 {
            std::thread::yield_now();
        }
        let second = hub.poll(&ask(0, 7));
        assert!(
            second.events.is_empty(),
            "answered from the ring as it stands"
        );
        assert_eq!(*polled.lock().unwrap(), 1, "it did not poll");
        release.send(()).unwrap();
        assert_eq!(first.join().unwrap().events.len(), 1);
    }
}
