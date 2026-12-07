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
    pub epoch: u64,
    pub seq: u64,
}

/// What one source had to report.
#[derive(Debug, Default)]
pub struct Batch {
    pub events: Vec<Sourced>,
    /// The source dropped events before this agent could read them (it
    /// overflowed, or it restarted and its old ring is gone).
    pub gap: bool,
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
    source: &'static str,
    item: Sourced,
}

struct Inner {
    events: VecDeque<Stamped>,
    /// The last `seq` assigned; 0 before any.
    last_seq: u64,
    /// A source reported a drop that no reader has moved past yet.
    gap_pending: bool,
    /// The `next_seq` the pending gap was last reported with. It is cleared
    /// only when a read arrives with a cursor at or beyond that, so a caller
    /// that failed to store the answer and asks again is told again.
    gap_reported_through: Option<u64>,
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
                gap_pending: false,
                gap_reported_through: None,
            }),
        }
    }

    /// Stamp and keep one batch. Every event gets the next `seq`, in order.
    pub fn push(&self, source: &'static str, batch: Batch) {
        let mut inner = self.inner.lock().unwrap();
        inner.gap_pending |= batch.gap;
        for item in batch.events {
            inner.last_seq += 1;
            let seq = inner.last_seq;
            inner.events.push_back(Stamped { seq, source, item });
            if inner.events.len() > self.capacity {
                inner.events.pop_front();
            }
        }
    }

    /// The events after `request.after_seq`, oldest first.
    pub fn read(&self, request: &GetHostEvents) -> HostEvents {
        let mut inner = self.inner.lock().unwrap();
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
                source: e.source.to_string(),
                source_epoch: e.item.epoch,
                source_seq: e.item.seq,
            })
            .collect();
        let next_seq = events
            .last()
            .map(|e| e.seq)
            .unwrap_or(after.min(inner.last_seq));
        // A caller back with a cursor past the answer that reported the gap
        // has taken it; one still at the old cursor (its store failed) has not.
        if inner
            .gap_reported_through
            .is_some_and(|through| after >= through)
        {
            inner.gap_pending = false;
            inner.gap_reported_through = None;
        }
        let gap = dropped || inner.gap_pending;
        if inner.gap_pending {
            inner.gap_reported_through = Some(next_seq);
        }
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
        for source in self.sources.lock().unwrap().iter_mut() {
            self.ring.push(source.name(), source.poll());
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
}

/// Pages drained per poll, so a flood cannot hold one request for ever.
const MAX_PAGES: usize = 5;

impl HelperSource {
    pub fn new(paths: Paths) -> Self {
        Self {
            paths,
            cursor: 0,
            epoch: None,
        }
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
        let mut restarted = false;
        for _ in 0..=MAX_PAGES {
            // Unreachable, absent or refused: nothing to report, and the
            // cursor stays where it was.
            let Some(page) = self.ask() else { break };
            if !restarted && self.epoch.is_some_and(|known| known != page.epoch) {
                // The helper restarted: the cursor named a position in a ring
                // that is gone, so this page may have skipped events. Start
                // the new ring from its beginning.
                restarted = true;
                // Whatever the old ring held past our cursor is gone.
                batch.gap = true;
                self.epoch = Some(page.epoch);
                self.cursor = 0;
                continue;
            }
            self.epoch = Some(page.epoch);
            batch.gap |= page.gap;
            let full = page.events.len() as u32 >= DEFAULT_PAGE;
            let moved = page.next_cursor != self.cursor;
            // Events in a page follow the cursor it was asked from, one each.
            let first = self.cursor + 1;
            batch.events.extend(
                page.events
                    .into_iter()
                    .enumerate()
                    .map(|(i, event)| Sourced {
                        event,
                        epoch: page.epoch,
                        seq: first + i as u64,
                    }),
            );
            self.cursor = page.next_cursor;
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
                })
                .collect(),
            gap: false,
        }
    }

    fn ask(after: u64, epoch: u64) -> GetHostEvents {
        GetHostEvents {
            after_seq: after,
            max: 0,
            boot_epoch: epoch,
        }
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
        ring.push("queue", batch(&["1", "2", "3", "4", "5"]));
        // A caller that had seen up to 1 missed 2.
        let late = ring.read(&ask(1, 7));
        assert!(late.gap);
        let seqs: Vec<u64> = late.events.iter().map(|e| e.seq).collect();
        assert_eq!(seqs, vec![3, 4, 5]);
        // One that kept up missed nothing.
        let current = ring.read(&ask(2, 7));
        assert!(!current.gap);
        assert_eq!(current.events.len(), 3);
    }

    #[test]
    fn a_cursor_from_another_epoch_starts_from_the_oldest() {
        let ring = Ring::with_epoch(10, 8);
        ring.push("queue", batch(&["a", "b"]));
        // The caller held 500 under epoch 7; this ring is epoch 8.
        let got = ring.read(&ask(500, 7));
        assert_eq!(got.boot_epoch, 8);
        assert_eq!(got.events.len(), 2, "nothing is dropped or skipped");
        assert!(!got.gap);
    }

    #[test]
    fn a_source_that_lost_events_marks_one_answer_as_a_gap() {
        let ring = Ring::with_epoch(10, 7);
        ring.push(
            "queue",
            Batch {
                events: batch(&["a"]).events,
                gap: true,
            },
        );
        assert!(ring.read(&ask(0, 7)).gap);
        assert!(!ring.read(&ask(1, 7)).gap, "told once");
    }

    #[test]
    fn a_page_is_bounded() {
        let ring = Ring::with_epoch(10, 7);
        ring.push("queue", batch(&["a", "b", "c"]));
        let got = ring.read(&GetHostEvents {
            after_seq: 0,
            max: 2,
            boot_epoch: 0,
        });
        assert_eq!(got.events.len(), 2);
        assert_eq!(got.next_seq, 2);
    }

    /// A scratch `serve` unit answering `PollEvents` from a script; returns the
    /// cursors it was asked with.
    fn serve(socket: &std::path::Path, replies: Vec<hp::HelperEvents>) -> Arc<Mutex<Vec<u64>>> {
        let listener = UnixListener::bind(socket).unwrap();
        let seen = Arc::new(Mutex::new(Vec::new()));
        let kept = seen.clone();
        std::thread::spawn(move || {
            let mut script = replies.into_iter();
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

    fn page(epoch: u64, next: u64, kinds: &[&str]) -> hp::HelperEvents {
        hp::HelperEvents {
            events: kinds.iter().map(|k| event(k)).collect(),
            next_cursor: next,
            epoch,
            gap: false,
        }
    }

    fn paths(dir: &std::path::Path) -> Paths {
        Paths {
            serve: dir.join("helper.sock"),
            actions: dir.join("actions.sock"),
            binary: dir.join("spark-pulse-helper"),
        }
    }

    #[test]
    fn a_helper_restart_resets_its_cursor_and_not_the_rings_seq() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        let seen = serve(
            &paths.serve,
            vec![
                page(1, 2, &["a", "b"]),
                // The helper restarted: epoch 2, and this page answered a
                // cursor of 2 from a ring that no longer exists.
                page(2, 5, &["skipped"]),
                // Asked again from 0, its new ring.
                page(2, 1, &["c"]),
            ],
        );
        let hub = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(HelperSource::new(paths))],
        );
        let first = hub.poll(&ask(0, 7));
        assert_eq!(first.events.len(), 2);
        let second = hub.poll(&ask(first.next_seq, 7));
        let seqs: Vec<u64> = second.events.iter().map(|e| e.seq).collect();
        assert_eq!(seqs, vec![3], "the ring's seq carries on");
        assert_eq!(second.events[0].event.as_ref().unwrap().kind, "c");
        assert_eq!(*seen.lock().unwrap(), vec![0, 2, 0]);
    }

    #[test]
    fn a_helper_that_is_not_there_reports_nothing_and_no_gap() {
        let dir = tempfile::tempdir().unwrap();
        let hub = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(HelperSource::new(paths(dir.path())))],
        );
        let got = hub.poll(&ask(0, 0));
        assert!(got.events.is_empty());
        assert!(!got.gap);
        assert_eq!(got.boot_epoch, 7);
    }

    #[test]
    fn every_event_carries_its_sources_identity() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        serve(&paths.serve, vec![page(5, 3, &["a", "b", "c"])]);
        let hub = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(HelperSource::new(paths))],
        );
        let got = hub.poll(&ask(0, 7));
        let ids: Vec<(String, u64, u64)> = got
            .events
            .iter()
            .map(|e| (e.source.clone(), e.source_epoch, e.source_seq))
            .collect();
        assert_eq!(
            ids,
            vec![
                ("helper".to_string(), 5, 1),
                ("helper".to_string(), 5, 2),
                ("helper".to_string(), 5, 3)
            ]
        );
    }

    #[test]
    fn a_restarted_agent_reading_the_helper_again_reports_the_same_identities() {
        // The helper's ring is untouched by the agent's restart, so a new
        // agent (cursor 0) is handed the same events under new seqs.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        serve(
            &paths.serve,
            vec![page(5, 2, &["a", "b"]), page(5, 2, &["a", "b"])],
        );
        let identities = |hub: &Hub| -> Vec<(u64, u64)> {
            hub.poll(&ask(0, 0))
                .events
                .iter()
                .map(|e| (e.source_epoch, e.source_seq))
                .collect()
        };
        let first = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(HelperSource::new(paths.clone()))],
        );
        let second = Hub::with_sources(
            Ring::with_epoch(10, 8),
            vec![Box::new(HelperSource::new(paths))],
        );
        assert_eq!(identities(&first), identities(&second));
    }

    #[test]
    fn a_helper_epoch_change_is_a_gap() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths(dir.path());
        serve(
            &paths.serve,
            vec![
                page(1, 1, &["a"]),
                page(2, 5, &["skipped"]),
                page(2, 1, &["b"]),
            ],
        );
        let hub = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(HelperSource::new(paths))],
        );
        let first = hub.poll(&ask(0, 7));
        assert!(!first.gap, "the first epoch seen is not a restart");
        let second = hub.poll(&ask(first.next_seq, 7));
        assert!(second.gap, "the helper's old ring is gone");
    }

    #[test]
    fn a_reported_gap_is_repeated_until_the_cursor_passes_it() {
        let ring = Ring::with_epoch(10, 7);
        ring.push("q", batch(&["a"]));
        let _ = ring.read(&ask(0, 7));
        ring.push(
            "q",
            Batch {
                events: batch(&["b"]).events,
                gap: true,
            },
        );
        // The caller failed to store this answer and asks again from 1.
        let first = ring.read(&ask(1, 7));
        assert!(first.gap);
        let retry = ring.read(&ask(1, 7));
        assert!(retry.gap, "still told, the cursor never moved");
        // It stored it this time: the next read is from the answer's cursor.
        let after = ring.read(&ask(first.next_seq, 7));
        assert!(!after.gap);
    }
}
