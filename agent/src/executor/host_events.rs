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

/// What one source had to report.
#[derive(Debug, Default)]
pub struct Batch {
    pub events: Vec<hp::HostEvent>,
    /// The source dropped events before this agent could read them.
    pub gap: bool,
}

/// Where host events come from. Implemented by the helper's ring today and by
/// the GPU sensor's later.
pub trait Source: Send {
    fn poll(&mut self) -> Batch;
}

struct Stamped {
    seq: u64,
    event: hp::HostEvent,
}

struct Inner {
    events: VecDeque<Stamped>,
    /// The last `seq` assigned; 0 before any.
    last_seq: u64,
    /// A source reported a drop that no reader has been told about yet.
    source_gap: bool,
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
                source_gap: false,
            }),
        }
    }

    /// Stamp and keep one batch. Every event gets the next `seq`, in order.
    pub fn push(&self, batch: Batch) {
        let mut inner = self.inner.lock().unwrap();
        inner.source_gap |= batch.gap;
        for event in batch.events {
            inner.last_seq += 1;
            let seq = inner.last_seq;
            inner.events.push_back(Stamped { seq, event });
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
                event: Some(e.event.clone()),
            })
            .collect();
        let next_seq = events
            .last()
            .map(|e| e.seq)
            .unwrap_or(after.min(inner.last_seq));
        let gap = dropped || std::mem::take(&mut inner.source_gap);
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
            self.ring.push(source.poll());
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
                self.epoch = Some(page.epoch);
                self.cursor = 0;
                continue;
            }
            self.epoch = Some(page.epoch);
            batch.gap |= page.gap;
            let full = page.events.len() as u32 >= DEFAULT_PAGE;
            let moved = page.next_cursor != self.cursor;
            self.cursor = page.next_cursor;
            batch.events.extend(page.events);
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
            events: kinds.iter().map(|k| event(k)).collect(),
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
        ring.push(batch(&["1", "2", "3", "4", "5"]));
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
        ring.push(batch(&["a", "b"]));
        // The caller held 500 under epoch 7; this ring is epoch 8.
        let got = ring.read(&ask(500, 7));
        assert_eq!(got.boot_epoch, 8);
        assert_eq!(got.events.len(), 2, "nothing is dropped or skipped");
        assert!(!got.gap);
    }

    #[test]
    fn a_source_that_lost_events_marks_one_answer_as_a_gap() {
        let ring = Ring::with_epoch(10, 7);
        ring.push(Batch {
            events: vec![event("a")],
            gap: true,
        });
        assert!(ring.read(&ask(0, 7)).gap);
        assert!(!ring.read(&ask(1, 7)).gap, "told once");
    }

    #[test]
    fn a_page_is_bounded() {
        let ring = Ring::with_epoch(10, 7);
        ring.push(batch(&["a", "b", "c"]));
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
}
