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
//! never an event. A source that can say whether it is watching (the GPU
//! sensor, #317) answers [`Source::availability`], which goes out on every
//! answer as `HostEvents.sources`, so "no events" and "not watching" never
//! read the same.

use std::collections::VecDeque;
use std::sync::Mutex;

use prost::Message;
use spark_pulse_helper::proto as hp;

use crate::proto::{GetHostEvents, HostEventSource, HostEvents, InvokeHelper, StampedHostEvent};

use super::gpu_sensor::{EventsFault, Sensor};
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

/// Where host events come from: the helper's ring and the GPU sensor's.
pub trait Source: Send {
    /// The name every event of this source carries as its identity.
    fn name(&self) -> &'static str;
    fn poll(&mut self) -> Batch;
    /// Whether the source is watching, and why not, for a source that can
    /// say. `None` says nothing (the helper's units report themselves).
    fn availability(&self) -> Option<Availability> {
        None
    }
}

/// What a source says about itself: its state and why.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Availability {
    pub state: SourceState,
    pub reason: String,
}

pub use crate::proto::host_event_source::State as SourceState;

impl Availability {
    pub fn watching() -> Self {
        Self {
            state: SourceState::Watching,
            reason: String::new(),
        }
    }
    pub fn not_watching(reason: impl Into<String>) -> Self {
        Self {
            state: SourceState::NotWatching,
            reason: reason.into(),
        }
    }
    pub fn unknown(reason: impl Into<String>) -> Self {
        Self {
            state: SourceState::Unknown,
            reason: reason.into(),
        }
    }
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
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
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
        let inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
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
            sources: Vec::new(),
        }
    }
}

/// The ring and the sources feeding it.
pub struct Hub {
    ring: Ring,
    sources: Mutex<Vec<Box<dyn Source>>>,
    /// What the last poll of the sources said about each, kept outside the
    /// sources' lock so a caller that did not poll still answers with it.
    availability: Mutex<Vec<HostEventSource>>,
}

impl Hub {
    /// A ring fed by the helper's `serve` unit.
    pub fn new(paths: Paths) -> Self {
        Self::with_sources(Ring::new(RING_CAPACITY), {
            let mut sources: Vec<Box<dyn Source>> = vec![
                Box::new(HelperSource::new(paths)),
                Box::new(SensorSource::new(super::gpu_sensor::global())),
            ];
            if let Some(guard) = super::guard::global() {
                sources.push(Box::new(super::guard::GuardSource::new(guard)));
            }
            sources
        })
    }

    pub fn with_sources(ring: Ring, sources: Vec<Box<dyn Source>>) -> Self {
        // Before the first poll every source that can say is unknown, with
        // the sources' own initial reason.
        let availability = Mutex::new(Self::availability_of(&sources));
        Self {
            ring,
            sources: Mutex::new(sources),
            availability,
        }
    }

    /// Pull what every source has, then answer from the ring. Blocking: a
    /// source talks to a socket.
    pub fn poll(&self, request: &GetHostEvents) -> HostEvents {
        // One caller polls the sources; a concurrent one is answered from the
        // ring as it stands rather than waiting on, or repeating, the poll.
        // Polling is what mutates a source's cursor, so two at once would read
        // the same page twice and push it twice.
        let sources = match self.sources.try_lock() {
            Ok(sources) => Some(sources),
            Err(std::sync::TryLockError::Poisoned(e)) => Some(e.into_inner()),
            Err(std::sync::TryLockError::WouldBlock) => None,
        };
        if let Some(mut sources) = sources {
            // One source that panics is that source not watching: the others
            // are still read, and the answer says which one and that it broke.
            let mut broken = Vec::new();
            for source in sources.iter_mut() {
                match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| source.poll())) {
                    Ok(batch) => self.ring.push(source.name(), batch),
                    Err(_) => {
                        tracing::error!(source = source.name(), "reading host events panicked");
                        broken.push(source.name().to_string());
                    }
                }
            }
            let mut availability = Self::availability_of(&sources);
            for name in broken {
                availability.retain(|a| a.source != name);
                availability.push(HostEventSource {
                    source: name,
                    state: SourceState::NotWatching as i32,
                    reason: "reading it failed inside the agent; see the agent's log".into(),
                });
            }
            *self.availability.lock().unwrap_or_else(|e| e.into_inner()) = availability;
        }
        let mut answer = self.ring.read(request);
        // Whoever polled, the answer says what the last poll left: a caller
        // that found the sources busy never answers "nothing to say".
        answer.sources = self
            .availability
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        answer
    }

    fn availability_of(sources: &[Box<dyn Source>]) -> Vec<HostEventSource> {
        sources
            .iter()
            .filter_map(|s| {
                s.availability().map(|a| HostEventSource {
                    source: s.name().to_string(),
                    state: a.state as i32,
                    reason: a.reason,
                })
            })
            .collect()
    }
}

/// The helper's own event ring, read through its `serve` unit.
///
/// Holds the helper's cursor and epoch, which are the helper's and never
/// leave this agent: when the helper restarts (a new epoch) the cursor goes
/// back to 0 and the ring's `seq` carries on regardless.
pub struct HelperSource {
    paths: Paths,
    pager: Pager,
}

/// A cursor over a source's own numbered ring (the helper's, the sensor's):
/// its epoch, its position, and the losses already reported.
#[derive(Default)]
pub struct Pager {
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
            pager: Pager::default(),
        }
    }

    /// One `PollEvents` to the `serve` unit; `None` when it cannot be reached
    /// or answers with anything but events.
    fn ask(paths: &Paths, cursor: u64) -> Option<hp::HelperEvents> {
        let request = hp::HelperRequest {
            id: 1,
            action: Some(hp::helper_request::Action::PollEvents(hp::PollEvents {
                after_cursor: cursor,
                max: DEFAULT_PAGE,
            })),
        }
        .encode_to_vec();
        let invoke = InvokeHelper {
            unit: hp::Unit::Serve as i32,
            request,
        };
        let answer = helper::invoke(paths, &invoke).ok()?;
        match hp::HelperReply::decode(answer.reply.as_slice()) {
            Ok(hp::HelperReply {
                outcome: Some(hp::helper_reply::Outcome::Events(events)),
                ..
            }) => Some(events),
            _ => None,
        }
    }
}

impl Pager {
    /// A gap record for a loss at `position`, unless that loss was reported.
    fn gap_once(&mut self, epoch: u64, position: u64, reason: &'static str) -> Option<Sourced> {
        if self.last_gap == Some((epoch, position, reason)) {
            return None;
        }
        self.last_gap = Some((epoch, position, reason));
        Some(gap_record(epoch, position, reason))
    }

    /// Drain pages from `ask(cursor)` (`None`: the source could not be read,
    /// and the cursor stays where it was) into one batch.
    pub fn drain(&mut self, mut ask: impl FnMut(u64) -> Option<hp::HelperEvents>) -> Batch {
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
            let Some(page) = ask(self.cursor) else { break };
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

impl Source for HelperSource {
    fn name(&self) -> &'static str {
        "helper"
    }

    fn poll(&mut self) -> Batch {
        let paths = &self.paths;
        self.pager.drain(|cursor| Self::ask(paths, cursor))
    }
}

/// The GPU sensor's event ring (#317), read over the sensor's own pipe.
///
/// Its events are `source: sensor` (`gpu.xid`, and `gpu.throttle` for a
/// pstate or clock change with a fault). A sensor that cannot be asked, an
/// older one that does not watch, or a watcher that says it is not watching
/// is `NOT_WATCHING` with the reason; before the first answer, and while the
/// watcher is still registering, it is unknown. An answer while a sample
/// holds the sensor keeps the last verdict.
pub struct SensorSource {
    sensor: &'static Sensor,
    pager: Pager,
    available: Availability,
}

/// What the sensor source says before it has been asked.
pub const SENSOR_NOT_ASKED: &str = "the GPU sensor has not been asked yet";

impl SensorSource {
    pub fn new(sensor: &'static Sensor) -> Self {
        Self {
            sensor,
            pager: Pager::default(),
            available: Availability::unknown(SENSOR_NOT_ASKED),
        }
    }
}

impl Source for SensorSource {
    fn name(&self) -> &'static str {
        "sensor"
    }

    fn poll(&mut self) -> Batch {
        let sensor = self.sensor;
        let mut verdict: Option<Availability> = None;
        let batch = self
            .pager
            .drain(|cursor| match sensor.events(cursor, DEFAULT_PAGE) {
                Ok(page) => {
                    verdict = Some(if page.starting {
                        Availability::unknown(page.unavailable.clone())
                    } else if page.unavailable.is_empty() {
                        Availability::watching()
                    } else {
                        Availability::not_watching(page.unavailable.clone())
                    });
                    Some(hp::HelperEvents {
                        events: page.events,
                        next_cursor: page.next_cursor,
                        epoch: page.epoch,
                        gap: page.gap,
                    })
                }
                Err(EventsFault::Busy) => None,
                Err(EventsFault::Down(fault)) => {
                    verdict = Some(Availability::not_watching(fault.reason));
                    None
                }
            });
        if let Some(v) = verdict {
            self.available = v;
        }
        batch
    }

    fn availability(&self) -> Option<Availability> {
        Some(self.available.clone())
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

    #[test]
    fn a_source_that_panics_stops_neither_the_others_nor_its_own_next_poll() {
        struct Shaky(u32);
        impl Source for Shaky {
            fn name(&self) -> &'static str {
                "shaky"
            }
            fn poll(&mut self) -> Batch {
                self.0 += 1;
                if self.0 == 1 {
                    panic!("once");
                }
                batch(&[])
            }
            fn availability(&self) -> Option<Availability> {
                Some(Availability::watching())
            }
        }
        let queue = Queue(Arc::new(Mutex::new(vec![batch(&["behind"])])));
        let hub = Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(Shaky(0)), Box::new(queue)],
        );

        let first = hub.poll(&ask(0, 7));
        assert_eq!(kinds_of(&first), ["behind"]);
        assert_eq!(first.sources[0].state, SourceState::NotWatching as i32);
        assert!(!first.sources[0].reason.is_empty());

        let second = hub.poll(&ask(0, 7));
        assert_eq!(second.sources[0].state, SourceState::Watching as i32);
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
        let mut source = Pager::default();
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

    // ── The GPU sensor's source (#317) ──────────────────────────────────────

    /// A fake `gpu-sensor` answering each request frame with the next of
    /// `replies` (the last one repeated).
    fn fake_sensor(dir: &std::path::Path, replies: &[hp::SensorReply]) -> &'static Sensor {
        for (i, r) in replies.iter().enumerate() {
            let body = r.encode_to_vec();
            let mut framed = (body.len() as u32).to_be_bytes().to_vec();
            framed.extend(body);
            std::fs::write(dir.join(format!("reply{}.bin", i + 1)), framed).unwrap();
        }
        let last = replies.len();
        let script = dir.join("sensor");
        crate::testutil::write_executable(
            &script,
            format!(
                "#!/bin/sh\ni=0\nwhile len=$(dd bs=4 count=1 2>/dev/null | od -An -tu1); \
                 [ -n \"$len\" ]; do\n  set -- $len\n  n=$(( ($1<<24)|($2<<16)|($3<<8)|$4 ))\n  \
                 [ \"$n\" -gt 0 ] && dd bs=$n count=1 of=/dev/null 2>/dev/null\n  \
                 i=$((i+1)); [ $i -gt {last} ] && i={last}\n  cat {}/reply$i.bin\ndone\n",
                dir.display()
            ),
        );
        Box::leak(Box::new(Sensor::with(
            Some(script),
            vec![],
            std::time::Duration::from_secs(30),
        )))
    }

    fn sensor_page(
        epoch: u64,
        next: u64,
        events: &[(u64, &str)],
        unavailable: &str,
    ) -> hp::SensorReply {
        let events = events
            .iter()
            .map(|(seq, code)| {
                let mut e = hp::HostEvent {
                    seq: *seq,
                    kind: "gpu.xid".into(),
                    source: "sensor".into(),
                    ..Default::default()
                };
                e.detail.insert("xid".into(), (*code).into());
                e
            })
            .collect();
        hp::SensorReply {
            outcome: Some(hp::sensor_reply::Outcome::Events(hp::GpuEvents {
                events,
                next_cursor: next,
                epoch,
                unavailable: unavailable.into(),
                ..Default::default()
            })),
        }
    }

    fn sensor_hub(sensor: &'static Sensor) -> Hub {
        Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(SensorSource::new(sensor))],
        )
    }

    fn sensor_line(got: &HostEvents) -> (SourceState, String) {
        let s = got
            .sources
            .iter()
            .find(|s| s.source == "sensor")
            .expect("the sensor reports itself");
        (s.state(), s.reason.clone())
    }

    #[test]
    fn an_xid_from_the_sensor_is_stamped_once_and_the_source_is_watching() {
        let dir = tempfile::tempdir().unwrap();
        let sensor = fake_sensor(
            dir.path(),
            &[
                sensor_page(3, 1, &[(1, "79")], ""),
                sensor_page(3, 1, &[], ""),
            ],
        );
        let hub = sensor_hub(sensor);
        let first = hub.poll(&ask(0, 7));
        assert_eq!(kinds_of(&first), vec!["gpu.xid"]);
        let e = &first.events[0];
        assert_eq!(e.source, "sensor");
        assert_eq!((e.source_epoch, e.source_seq), (3, 1));
        assert_eq!(e.event.as_ref().unwrap().detail["xid"], "79");
        assert_eq!(sensor_line(&first), (SourceState::Watching, String::new()));
        let second = hub.poll(&ask(first.next_seq, 7));
        assert!(second.events.is_empty(), "polling again does not repeat it");
    }

    #[test]
    fn a_sensor_that_is_not_there_is_unavailable_with_its_reason() {
        let sensor: &'static Sensor = Box::leak(Box::new(Sensor::new(None)));
        let got = sensor_hub(sensor).poll(&ask(0, 7));
        assert!(got.events.is_empty());
        let (state, reason) = sensor_line(&got);
        assert_eq!(state, SourceState::NotWatching);
        assert!(reason.contains("not beside the agent"), "{reason}");
    }

    #[test]
    fn a_watcher_that_is_not_watching_is_unavailable_not_quiet() {
        let dir = tempfile::tempdir().unwrap();
        let sensor = fake_sensor(
            dir.path(),
            &[sensor_page(3, 0, &[], "NVML did not start: no driver")],
        );
        let got = sensor_hub(sensor).poll(&ask(0, 7));
        assert!(got.events.is_empty());
        assert_eq!(
            sensor_line(&got),
            (
                SourceState::NotWatching,
                "NVML did not start: no driver".to_string()
            )
        );
    }

    #[test]
    fn an_older_sensor_that_refuses_events_is_unavailable_and_samples_still_work() {
        let dir = tempfile::tempdir().unwrap();
        let refusal = hp::SensorReply {
            outcome: Some(hp::sensor_reply::Outcome::Failure(hp::Failure::new(
                hp::FailureKind::Unsupported,
                "this sensor does not watch GPU events",
            ))),
        };
        let sample = hp::SensorReply {
            outcome: Some(hp::sensor_reply::Outcome::Sample(hp::GpuSample::default())),
        };
        let sensor = fake_sensor(dir.path(), &[refusal, sample]);
        let got = sensor_hub(sensor).poll(&ask(0, 7));
        let (state, reason) = sensor_line(&got);
        assert_eq!(state, SourceState::NotWatching);
        assert!(reason.contains("does not watch"), "{reason}");
        // The refusal is not remembered against the next sample.
        assert!(sensor.sample().is_ok());
    }

    #[test]
    fn a_sensor_restart_is_a_gap_record_and_the_new_ring_is_read() {
        let dir = tempfile::tempdir().unwrap();
        let sensor = fake_sensor(
            dir.path(),
            &[
                sensor_page(3, 1, &[(1, "79")], ""),
                // The sensor restarted: a new epoch.
                sensor_page(4, 1, &[(1, "48")], ""),
                sensor_page(4, 1, &[(1, "48")], ""),
                sensor_page(4, 1, &[], ""),
            ],
        );
        let hub = sensor_hub(sensor);
        let first = hub.poll(&ask(0, 7));
        let second = hub.poll(&ask(first.next_seq, 7));
        assert_eq!(kinds_of(&second), vec!["gap", "gpu.xid"]);
        assert_eq!(second.events[0].source, "sensor:gap");
        assert_eq!(reason_of(&second.events[0]), "source_restart");
    }

    #[test]
    fn a_watcher_still_registering_and_a_source_never_asked_are_unknown() {
        let dir = tempfile::tempdir().unwrap();
        let mut starting = sensor_page(3, 0, &[], "the GPU event watcher is starting");
        if let Some(hp::sensor_reply::Outcome::Events(e)) = starting.outcome.as_mut() {
            e.starting = true;
        }
        let sensor = fake_sensor(dir.path(), &[starting]);
        let hub = sensor_hub(sensor);
        // Before any poll the hub already says unknown, not "not watching".
        let before = hub.ring.read(&ask(0, 7));
        assert!(before.sources.is_empty(), "the ring alone says nothing");
        let unasked = hub.availability.lock().unwrap().clone();
        assert_eq!(unasked[0].state(), SourceState::Unknown);
        let got = hub.poll(&ask(0, 7));
        assert_eq!(sensor_line(&got).0, SourceState::Unknown);
    }

    #[test]
    fn a_caller_that_finds_the_sources_busy_still_reports_the_last_verdict() {
        let (release, wait) = std::sync::mpsc::channel::<()>();
        struct Held(std::sync::mpsc::Receiver<()>, Arc<Mutex<bool>>);
        impl Source for Held {
            fn name(&self) -> &'static str {
                "sensor"
            }
            fn poll(&mut self) -> Batch {
                *self.1.lock().unwrap() = true;
                let _ = self.0.recv_timeout(std::time::Duration::from_secs(5));
                Batch::default()
            }
            fn availability(&self) -> Option<Availability> {
                Some(Availability::not_watching("NVML did not start"))
            }
        }
        let inside = Arc::new(Mutex::new(false));
        let hub = Arc::new(Hub::with_sources(
            Ring::with_epoch(10, 7),
            vec![Box::new(Held(wait, inside.clone()))],
        ));
        // A first poll lets the hub record the verdict.
        release.send(()).unwrap();
        hub.poll(&ask(0, 7));
        // A second one holds the sources ... The flag is cleared before that
        // poll starts: cleared after, it could wipe the poll's own "I am in" and
        // the wait below would spin for good.
        *inside.lock().unwrap() = false;
        let first = {
            let hub = hub.clone();
            std::thread::spawn(move || hub.poll(&ask(0, 7)))
        };
        while !*inside.lock().unwrap() {
            std::thread::yield_now();
        }
        // ... and a concurrent caller still says the sensor is not watching.
        let busy = hub.poll(&ask(0, 7));
        assert_eq!(
            sensor_line(&busy),
            (SourceState::NotWatching, "NVML did not start".to_string())
        );
        release.send(()).unwrap();
        first.join().unwrap();
    }

    #[test]
    fn the_helper_says_nothing_about_its_availability() {
        let dir = tempfile::tempdir().unwrap();
        let got = helper_hub(paths(dir.path()), 7).poll(&ask(0, 7));
        assert!(got.sources.is_empty());
    }
}
