//! The GPU sensor's event watcher (#317).
//!
//! `spark-pulse-helper gpu-sensor` answers `ReadGpuEvents` from a ring the
//! watcher fills on a thread of its own:
//!
//! * **One type at a time.** `XidCriticalError`, `PState` and `Clock` are
//!   registered separately on every GPU: a GB10 refuses the combined mask
//!   because it does not support the ECC types (#245), and one refusal must
//!   not hide the types that are supported. Each type is probed on a scratch
//!   set first, because a refused registration releases the set it was made
//!   on.
//! * **`nvmlEventSetWait_v2`**, a second at a time, so the thread notices a
//!   stop and a driver that went away.
//! * **A ring of the last [`RING_CAPACITY`]**, numbered from 1 within an epoch
//!   (the watcher's start), paged like the helper's own ring: the agent keeps
//!   the cursor and the epoch, and a sensor restart is a new epoch.
//! * **Xid is always an event** (`gpu.xid`, the code in `detail.xid`). A
//!   pstate or clock change is one only when it comes with a throttle reason
//!   that is a fault ([`faults_at`]: [`FAULT_REASONS`]; `idle` is not one,
//!   #304, and nor is `sw_power_cap` alone at an idle P-state, P8 or above,
//!   #508), and only when the set of faults changes, so a GPU held at its
//!   power cap for an hour is one event and not one per clock step.
//! * **A fault that comes back within [`REFLAP_WINDOW_MS`] is the same
//!   change** (#508). The last set reported per GPU is kept when the mask
//!   reads empty, with when it went away; the same set returning inside the
//!   window is not a new event. An idle GB10 parks on and off its cap every
//!   2-4 s, which was one event per flip, about 1000 an hour.
//! * **Not watching is said, never silence.** NVML that did not start, a GPU
//!   that refused the Xid registration, a wait that failed: each is the
//!   page's `unavailable`, so an empty ring is never read as "no errors".
//!
//! The decisions are pure over [`EventDriver`], which the NVML watcher
//! implements and the tests implement from the recorded fixtures.

use crate::proto::{GpuEventRegistration, GpuEvents, HostEvent};
use crate::sensor::{throttle_reason_names, Read1, ReadError};
use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Events the sensor keeps for an agent that is behind.
pub const RING_CAPACITY: usize = 256;
/// Events one `ReadGpuEvents` answers when the caller names no `max`.
pub const DEFAULT_PAGE: usize = 200;
/// One wait, in milliseconds.
pub const WAIT_MS: u32 = 1000;
/// How long the watcher waits before starting NVML again after it failed.
pub const RETRY: Duration = Duration::from_secs(10);

/// The label every event carries.
pub const SOURCE: &str = "sensor";
pub const KIND_XID: &str = "gpu.xid";
pub const KIND_THROTTLE: &str = "gpu.throttle";

/// The throttle reasons that are a fault: the GPU is held down by power or
/// heat. `idle` (nothing to run), the application and display clock settings
/// and sync boost are the GPU doing what it was told, not a fault.
pub const FAULT_REASONS: [&str; 5] = [
    "sw_power_cap",
    "hw_slowdown",
    "sw_thermal_slowdown",
    "hw_thermal_slowdown",
    "hw_power_brake_slowdown",
];

/// The first idle P-state: at P8 and above the GPU is parked, and a power cap
/// alone there is the GPU sitting on its cap with nothing to run, not a fault.
pub const IDLE_PSTATE: u32 = 8;

/// A fault set that went away and comes back within this long is the same
/// change, not a new event.
pub const REFLAP_WINDOW_MS: i64 = 60_000;

/// What an event before the watcher has started says.
pub const STARTING: &str = "the GPU event watcher is starting";

/// A wait that has not come back in this long is a driver that stopped
/// answering: the watcher is not watching, whatever it last said.
pub const STALE: Duration = Duration::from_secs(10);

/// The event types the watcher registers, in order.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum EventType {
    Xid,
    PState,
    Clock,
}

impl EventType {
    pub const ALL: [EventType; 3] = [EventType::Xid, EventType::PState, EventType::Clock];

    pub fn name(self) -> &'static str {
        match self {
            EventType::Xid => "xid",
            EventType::PState => "pstate",
            EventType::Clock => "clock",
        }
    }
}

/// What one wait came to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Waited {
    /// `xid` is the code for an Xid event; `None` when the driver could not
    /// say. `gpu` is `None` when the event's device could not name its index:
    /// such an event is kept, attributed to no GPU rather than to GPU 0.
    Event {
        gpu: Option<u32>,
        kind: EventType,
        xid: Option<u64>,
    },
    /// Nothing happened in the wait (or an interrupt arrived): the healthy
    /// outcome on a quiet GPU.
    Timeout,
    /// The wait itself failed (the GPU fell off the bus, the driver went).
    Failed(String),
}

/// The raw event-set calls a [`SetBuilder`] is made of: what NVML offers,
/// where adding a type to a set *consumes it on failure* (the wrapper releases
/// it), which is why a set is rebuilt rather than reused.
pub trait RawSets {
    type Set;
    fn create(&self) -> Read1<Self::Set>;
    /// Add `kind` on `gpu` to `set`; on failure the set is gone.
    fn add(&self, set: Self::Set, gpu: u32, kind: EventType) -> Read1<Self::Set>;
    fn release(&self, set: Self::Set);
}

/// One event set over every GPU, built one registration at a time, and
/// **rebuilt** when a registration that passed its scratch probe still fails
/// on the real set: that failure released the set and every type already on
/// it, so the builder makes a fresh one and adds back everything that had
/// succeeded. Only the type that failed is refused; the others keep watching.
pub struct SetBuilder<R: RawSets> {
    raw: R,
    set: Option<R::Set>,
    /// What is on `set` now, in the order it was added.
    held: Vec<(u32, EventType)>,
    /// Types a rebuild had to drop since [`SetBuilder::take_dropped`] last
    /// asked, with why: they registered once and are not watched now.
    dropped: Vec<(u32, EventType, ReadError)>,
}

impl<R: RawSets> SetBuilder<R> {
    pub fn new(raw: R) -> Read1<Self> {
        let set = Some(raw.create()?);
        Ok(SetBuilder {
            raw,
            set,
            held: Vec::new(),
            dropped: Vec::new(),
        })
    }

    pub fn raw(&self) -> &R {
        &self.raw
    }

    pub fn set(&self) -> Option<&R::Set> {
        self.set.as_ref()
    }

    /// What is registered on the set now.
    pub fn held(&self) -> &[(u32, EventType)] {
        &self.held
    }

    /// The types a rebuild dropped since the last call, with the error each
    /// gave: a registration that succeeded once and is not on the set now.
    pub fn take_dropped(&mut self) -> Vec<(u32, EventType, ReadError)> {
        std::mem::take(&mut self.dropped)
    }

    /// Register `kind` on `gpu`. A scratch set is tried first (a refusal
    /// there costs nothing); then the real set.
    pub fn register(&mut self, gpu: u32, kind: EventType) -> Read1<()> {
        let scratch = self.raw.create()?;
        let probed = self.raw.add(scratch, gpu, kind)?;
        self.raw.release(probed);
        let set = match self.set.take() {
            Some(set) => set,
            None => self.rebuild()?,
        };
        match self.raw.add(set, gpu, kind) {
            Ok(set) => {
                self.set = Some(set);
                self.held.push((gpu, kind));
                Ok(())
            }
            Err(e) => {
                // The set went with the failure: build it again with what it
                // held, and refuse only this type.
                self.set = self.rebuild().ok();
                Err(e)
            }
        }
    }

    /// A fresh set holding what `held` says. A type that no longer adds is
    /// dropped (and kept in `dropped`, so the caller can say so) and the set
    /// started again without it (its failure took the set and what was on
    /// it), so this ends: every retry holds one fewer. A set that cannot be
    /// created leaves `held` as it was, so a later rebuild still knows what
    /// to add back.
    fn rebuild(&mut self) -> Read1<R::Set> {
        let mut wanted = std::mem::take(&mut self.held);
        'again: loop {
            let mut set = match self.raw.create() {
                Ok(set) => set,
                Err(e) => {
                    self.held = wanted;
                    return Err(e);
                }
            };
            for i in 0..wanted.len() {
                let (gpu, kind) = wanted[i];
                match self.raw.add(set, gpu, kind) {
                    Ok(s) => set = s,
                    Err(e) => {
                        wanted.remove(i);
                        self.dropped.push((gpu, kind, e));
                        continue 'again;
                    }
                }
            }
            self.held = wanted;
            return Ok(set);
        }
    }
}

/// What the watcher asks of the driver.
pub trait EventDriver {
    fn count(&self) -> Read1<u32>;
    /// Register one type on one GPU, alone: a refusal leaves every other
    /// registration in place.
    fn register(&mut self, gpu: u32, kind: EventType) -> Read1<()>;
    /// Types that had registered and were lost since the last call (a
    /// rebuilt set that could not take them back), with why. A driver that
    /// never loses one has nothing to say.
    fn take_dropped(&mut self) -> Vec<(u32, EventType, ReadError)> {
        Vec::new()
    }
    fn wait(&mut self, timeout_ms: u32) -> Waited;
    /// The current clocks-event (throttle) reason mask.
    fn clocks_event_reasons(&self, gpu: u32) -> Read1<u64>;
    /// The performance state's number: 0 for `P0`.
    fn performance_state(&self, gpu: u32) -> Read1<u32>;
}

fn detail_of(e: &ReadError) -> String {
    match e {
        ReadError::NotSupported => "not supported".to_string(),
        ReadError::Other(d) => d.clone(),
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// The watcher's ring, numbered from 1 within an epoch.
pub struct Ring {
    epoch: u64,
    last_seq: u64,
    events: VecDeque<HostEvent>,
    capacity: usize,
}

impl Ring {
    pub fn new(capacity: usize, epoch: u64) -> Ring {
        Ring {
            epoch: epoch.max(1),
            last_seq: 0,
            events: VecDeque::new(),
            capacity: capacity.max(1),
        }
    }

    pub fn push(&mut self, mut event: HostEvent) {
        self.last_seq += 1;
        event.seq = self.last_seq;
        if self.events.len() == self.capacity {
            self.events.pop_front();
        }
        self.events.push_back(event);
    }

    /// The events after `since`, oldest first; `gap` when some between the
    /// cursor and the oldest kept were dropped.
    pub fn page(&self, since: u64, max: u32) -> GpuEvents {
        let max = match max as usize {
            0 => DEFAULT_PAGE,
            n => n.min(self.capacity),
        };
        let oldest = self.events.front().map(|e| e.seq);
        let gap = oldest.is_some_and(|o| since.saturating_add(1) < o);
        let events: Vec<HostEvent> = self
            .events
            .iter()
            .filter(|e| e.seq > since)
            .take(max)
            .cloned()
            .collect();
        let next_cursor = events.last().map(|e| e.seq).unwrap_or(since);
        GpuEvents {
            events,
            next_cursor,
            epoch: self.epoch,
            gap,
            ..GpuEvents::default()
        }
    }
}

/// What a reader sees: the ring, the registrations, and why Xid errors are
/// not being watched (empty while they are).
pub struct State {
    pub ring: Ring,
    pub registrations: Vec<GpuEventRegistration>,
    pub unavailable: String,
    /// When the last wait came back; `None` before the first.
    pub alive_at: Option<Instant>,
}

impl State {
    pub fn new(capacity: usize, epoch: u64) -> State {
        State {
            ring: Ring::new(capacity, epoch),
            registrations: Vec::new(),
            unavailable: STARTING.to_string(),
            alive_at: None,
        }
    }

    /// One `ReadGpuEvents` answer. A watcher whose wait has been out for
    /// longer than [`STALE`] is not watching and says so, whatever else it
    /// last said (a refused Xid registration on one GPU included): a hung
    /// wait means no GPU is being watched.
    pub fn read(&self, since: u64, max: u32) -> GpuEvents {
        let hung = self.alive_at.filter(|at| at.elapsed() > STALE).map(|at| {
            format!(
                "the GPU event wait has not returned in {}s; the driver may be hung",
                at.elapsed().as_secs()
            )
        });
        let starting = hung.is_none() && self.unavailable == STARTING;
        let unavailable = match (hung, self.unavailable.is_empty()) {
            (Some(h), true) => h,
            (Some(h), false) => format!("{h}; {}", self.unavailable),
            (None, _) => self.unavailable.clone(),
        };
        GpuEvents {
            registrations: self.registrations.clone(),
            unavailable,
            starting,
            ..self.ring.page(since, max)
        }
    }
}

pub type Shared = Arc<Mutex<State>>;

fn lock(shared: &Shared) -> std::sync::MutexGuard<'_, State> {
    shared.lock().unwrap_or_else(|e| e.into_inner())
}

/// Register every type on every GPU, one at a time. Returns the outcome of
/// each and why Xid errors are not watched (empty when they are on every GPU).
pub fn register_all(driver: &mut dyn EventDriver) -> (Vec<GpuEventRegistration>, String) {
    let count = match driver.count() {
        Ok(n) => n,
        Err(e) => {
            return (
                Vec::new(),
                format!("could not count the GPUs: {}", detail_of(&e)),
            )
        }
    };
    if count == 0 {
        return (Vec::new(), "no GPU to watch".to_string());
    }
    let mut out = Vec::new();
    let mut refused = Vec::new();
    for gpu in 0..count {
        for kind in EventType::ALL {
            let r = driver.register(gpu, kind);
            let detail = r.as_ref().err().map(detail_of).unwrap_or_default();
            out.push(GpuEventRegistration {
                gpu_index: gpu,
                r#type: kind.name().to_string(),
                registered: r.is_ok(),
                detail,
            });
            // The rebuild a refusal causes may lose a type that had passed:
            // it is not watched any more, whatever it said then.
            for (lost_gpu, lost, e) in driver.take_dropped() {
                if let Some(entry) = out
                    .iter_mut()
                    .find(|o| o.gpu_index == lost_gpu && o.r#type == lost.name())
                {
                    entry.registered = false;
                    entry.detail =
                        format!("lost when the event set was rebuilt ({})", detail_of(&e));
                }
            }
        }
    }
    for r in out
        .iter()
        .filter(|r| r.r#type == EventType::Xid.name() && !r.registered)
    {
        refused.push(format!(
            "GPU {} refused the Xid registration ({})",
            r.gpu_index, r.detail
        ));
    }
    (out, refused.join("; "))
}

/// The active throttle reasons in `mask` that are a fault.
pub fn fault_reasons(mask: u64) -> Vec<String> {
    throttle_reason_names(mask)
        .into_iter()
        .filter(|n| FAULT_REASONS.contains(&n.as_str()))
        .collect()
}

/// The faults in `mask` at performance state `pstate`: [`fault_reasons`],
/// less `sw_power_cap` when it is the only one and the GPU is at an idle
/// P-state. A P-state that could not be read is not idle.
pub fn faults_at(mask: u64, pstate: Option<u32>) -> Vec<String> {
    let faults = fault_reasons(mask);
    let idle = pstate.is_some_and(|p| p >= IDLE_PSTATE);
    if idle && faults.len() == 1 && faults[0] == "sw_power_cap" {
        return Vec::new();
    }
    faults
}

/// The faults last reported on one GPU, and when they went away (`None`
/// while they are still held).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LastFaults {
    pub reasons: Vec<String>,
    pub cleared_at_ms: Option<i64>,
}

/// The event one wait outcome is, if any. `faults` holds the faults last
/// reported per GPU: a pstate or clock change is reported when the set
/// changes to a non-empty one, unless it is the set last reported coming
/// back within [`REFLAP_WINDOW_MS`] of going away. A change with none marks
/// the set as gone and keeps it.
pub fn event_of(
    driver: &dyn EventDriver,
    waited: &Waited,
    faults: &mut HashMap<u32, LastFaults>,
    time_unix_ms: i64,
) -> Option<HostEvent> {
    let Waited::Event { gpu, kind, xid } = waited else {
        return None;
    };
    let mut event = HostEvent {
        time_unix_ms,
        source: SOURCE.into(),
        ..HostEvent::default()
    };
    if let Some(gpu) = gpu {
        event.detail.insert("gpu".into(), gpu.to_string());
    }
    match kind {
        EventType::Xid => {
            event.kind = KIND_XID.into();
            event.severity = 3;
            event.detail.insert(
                "xid".into(),
                xid.map(|c| c.to_string())
                    .unwrap_or_else(|| "unknown".to_string()),
            );
            Some(event)
        }
        EventType::PState | EventType::Clock => {
            // A change on a GPU we cannot name says nothing we can read the
            // throttle mask of; a mask that cannot be read says nothing about
            // a fault.
            let gpu = (*gpu)?;
            let mask = driver.clocks_event_reasons(gpu).ok()?;
            let pstate = driver.performance_state(gpu).ok();
            let now = faults_at(mask, pstate);
            if now.is_empty() {
                if let Some(last) = faults.get_mut(&gpu) {
                    last.cleared_at_ms.get_or_insert(time_unix_ms);
                }
                return None;
            }
            if let Some(last) = faults.get_mut(&gpu) {
                if last.reasons == now {
                    let back_soon = last
                        .cleared_at_ms
                        .is_none_or(|at| time_unix_ms.saturating_sub(at) < REFLAP_WINDOW_MS);
                    last.cleared_at_ms = None;
                    if back_soon {
                        return None;
                    }
                }
            }
            faults.insert(
                gpu,
                LastFaults {
                    reasons: now.clone(),
                    cleared_at_ms: None,
                },
            );
            event.kind = KIND_THROTTLE.into();
            event.severity = 2;
            event.detail.insert("change".into(), kind.name().into());
            event.detail.insert("reasons".into(), now.join(","));
            if let Some(p) = pstate {
                event.detail.insert("pstate".into(), format!("P{p}"));
            }
            Some(event)
        }
    }
}

/// Register, then wait until a wait fails or `stop` says so. The ring and the
/// registrations go into `shared`; the lock is never held across a driver
/// call. Returns why it stopped watching.
pub fn watch(driver: &mut dyn EventDriver, shared: &Shared, stop: &dyn Fn() -> bool) -> String {
    {
        // A (re)start is not a hung wait from the last run: nothing is being
        // waited on until registration is done.
        let mut state = lock(shared);
        state.alive_at = None;
        state.unavailable = STARTING.to_string();
    }
    let (registrations, refused) = register_all(driver);
    let any = registrations.iter().any(|r| r.registered);
    {
        let mut state = lock(shared);
        state.registrations = registrations;
        state.unavailable = if !any && refused.is_empty() {
            "no GPU event type could be registered".to_string()
        } else {
            refused
        };
    }
    if !any {
        return lock(shared).unavailable.clone();
    }
    let mut faults = HashMap::new();
    lock(shared).alive_at = Some(Instant::now());
    while !stop() {
        match driver.wait(WAIT_MS) {
            Waited::Failed(reason) => {
                lock(shared).alive_at = None;
                return format!("waiting for GPU events failed: {reason}");
            }
            waited => {
                let event = event_of(driver, &waited, &mut faults, now_ms());
                let mut state = lock(shared);
                state.alive_at = Some(Instant::now());
                if let Some(event) = event {
                    state.ring.push(event);
                }
            }
        }
    }
    "the watcher was stopped".to_string()
}

/// Start the watcher thread over NVML and return what it fills.
pub fn start() -> Shared {
    let epoch = now_ms() as u64;
    let shared: Shared = Arc::new(Mutex::new(State::new(RING_CAPACITY, epoch)));
    let filled = shared.clone();
    std::thread::spawn(move || loop {
        let reason = nvml_watch(&filled);
        {
            let mut state = lock(&filled);
            state.unavailable = reason;
            state.alive_at = None;
        }
        std::thread::sleep(RETRY);
    });
    shared
}

#[cfg(target_os = "linux")]
fn nvml_watch(shared: &Shared) -> String {
    use nvml_impl::NvmlEvents;
    use nvml_wrapper::Nvml;
    use std::ffi::OsStr;
    let nvml = match Nvml::builder()
        .lib_path(OsStr::new(crate::sensor::NVML_LIB))
        .init()
    {
        Ok(n) => n,
        Err(e) => return format!("NVML did not start: {e}"),
    };
    let mut driver = match NvmlEvents::new(&nvml) {
        Ok(d) => d,
        Err(e) => return format!("could not make an NVML event set: {e}"),
    };
    watch(&mut driver, shared, &|| false)
}

#[cfg(not(target_os = "linux"))]
fn nvml_watch(_shared: &Shared) -> String {
    "GPU events are read on Linux only".to_string()
}

#[cfg(target_os = "linux")]
mod nvml_impl {
    use super::*;
    use nvml_wrapper::bitmasks::event::EventTypes;
    use nvml_wrapper::enum_wrappers::device::PerformanceState;
    use nvml_wrapper::enums::event::XidError;
    use nvml_wrapper::error::NvmlError;
    use nvml_wrapper::event::EventSet;
    use nvml_wrapper::Nvml;

    fn map<T>(r: Result<T, NvmlError>) -> Read1<T> {
        r.map_err(|e| match e {
            NvmlError::NotSupported => ReadError::NotSupported,
            other => ReadError::Other(other.to_string()),
        })
    }

    fn bits(kind: EventType) -> EventTypes {
        match kind {
            EventType::Xid => EventTypes::CRITICAL_XID_ERROR,
            EventType::PState => EventTypes::PSTATE_CHANGE,
            EventType::Clock => EventTypes::CLOCK_CHANGE,
        }
    }

    /// NVML's event-set calls, for [`SetBuilder`].
    pub struct NvmlSets<'a>(&'a Nvml);

    impl<'a> RawSets for NvmlSets<'a> {
        type Set = EventSet<'a>;
        fn create(&self) -> Read1<EventSet<'a>> {
            map(self.0.create_event_set())
        }
        fn add(&self, set: EventSet<'a>, gpu: u32, kind: EventType) -> Read1<EventSet<'a>> {
            let device = map(self.0.device_by_index(gpu))?;
            map(device.register_events(bits(kind), set).map_err(|e| e.error))
        }
        fn release(&self, set: EventSet<'a>) {
            let _ = set.release_events();
        }
    }

    /// One event set over every GPU, built one registration at a time.
    pub struct NvmlEvents<'a> {
        nvml: &'a Nvml,
        sets: SetBuilder<NvmlSets<'a>>,
    }

    impl<'a> NvmlEvents<'a> {
        pub fn new(nvml: &'a Nvml) -> Result<Self, String> {
            Ok(NvmlEvents {
                nvml,
                sets: SetBuilder::new(NvmlSets(nvml)).map_err(|e| detail_of(&e))?,
            })
        }
    }

    impl EventDriver for NvmlEvents<'_> {
        fn count(&self) -> Read1<u32> {
            map(self.nvml.device_count())
        }

        fn register(&mut self, gpu: u32, kind: EventType) -> Read1<()> {
            self.sets.register(gpu, kind)
        }

        fn take_dropped(&mut self) -> Vec<(u32, EventType, ReadError)> {
            self.sets.take_dropped()
        }

        fn wait(&mut self, timeout_ms: u32) -> Waited {
            let Some(set) = self.sets.set() else {
                return Waited::Failed("the event set could not be rebuilt".into());
            };
            match set.wait(timeout_ms) {
                Ok(data) => {
                    let gpu = data.device.index().ok();
                    let kind = if data.event_type.contains(EventTypes::CRITICAL_XID_ERROR) {
                        EventType::Xid
                    } else if data.event_type.contains(EventTypes::PSTATE_CHANGE) {
                        EventType::PState
                    } else if data.event_type.contains(EventTypes::CLOCK_CHANGE) {
                        EventType::Clock
                    } else {
                        return Waited::Timeout;
                    };
                    let xid = match data.event_data {
                        Some(XidError::Value(v)) => Some(v),
                        _ => None,
                    };
                    Waited::Event { gpu, kind, xid }
                }
                Err(NvmlError::Timeout) => Waited::Timeout,
                Err(e) => Waited::Failed(e.to_string()),
            }
        }

        fn clocks_event_reasons(&self, gpu: u32) -> Read1<u64> {
            let device = map(self.nvml.device_by_index(gpu))?;
            let sym = map(nvml_wrapper::error::nvml_sym(
                self.nvml
                    .lib()
                    .nvmlDeviceGetCurrentClocksEventReasons
                    .as_ref(),
            ))?;
            let mut mask: u64 = 0;
            // SAFETY: the handle is live while `device` is, and `mask` is a
            // valid out-pointer for the one u64 NVML writes.
            map(unsafe { nvml_wrapper::error::nvml_try(sym(device.handle(), &mut mask)) })?;
            Ok(mask)
        }

        fn performance_state(&self, gpu: u32) -> Read1<u32> {
            let device = map(self.nvml.device_by_index(gpu))?;
            use PerformanceState::*;
            Ok(match map(device.performance_state())? {
                Zero => 0,
                One => 1,
                Two => 2,
                Three => 3,
                Four => 4,
                Five => 5,
                Six => 6,
                Seven => 7,
                Eight => 8,
                Nine => 9,
                Ten => 10,
                Eleven => 11,
                Twelve => 12,
                Thirteen => 13,
                Fourteen => 14,
                Fifteen => 15,
                Unknown => return Err(ReadError::NotSupported),
            })
        }
    }
}
