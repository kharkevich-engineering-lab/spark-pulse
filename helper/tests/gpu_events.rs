//! The GPU sensor's event watcher (#317), over the recorded NVML fixtures
//! (`agent/tests/fixtures/nvml/`, #245).
//!
//! What the recordings hold: each type's registration on a GB10 (Xid, pstate
//! and clock registered; both ECC types `NotSupported`), a wait that timed out
//! (spark-a) and a wait that delivered a clock change (spark-b). **No recording
//! holds an Xid event**, because neither Spark raised one while #245 ran, so
//! the Xid tests below use fixture-shaped data: the wait outcome a GB10 would
//! give, with a code from NVIDIA's catalogue.

use std::collections::{HashMap, VecDeque};
use std::io::Cursor;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use prost::Message;
use serde_json::Value;
use spark_pulse_helper::gpu_events::{
    event_of, fault_reasons, faults_at, register_all, watch, EventDriver, EventType, RawSets,
    Ring, SetBuilder, State, Waited, KIND_THROTTLE, KIND_XID, REFLAP_WINDOW_MS, RING_CAPACITY,
    SOURCE, STARTING,
};
use spark_pulse_helper::proto::{
    sensor_reply, sensor_request, FailureKind, HostEvent, ReadGpuEvents, SensorReply, SensorRequest,
};
use spark_pulse_helper::sensor::ReadError;
use spark_pulse_helper::sensor::{read_frame, serve, serve_with_events, write_frame, Read1};

const FIXTURES: [&str; 4] = [
    "gb10-spark-a-user.json",
    "gb10-spark-a-root.json",
    "gb10-spark-b-user.json",
    "gb10-spark-b-root.json",
];

fn fixture(name: &str) -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../agent/tests/fixtures/nvml")
        .join(name);
    serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
}

fn call<'a>(f: &'a Value, name: &str) -> &'a Value {
    f["calls"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["call"] == name)
        .unwrap_or_else(|| panic!("fixture has no {name}"))
}

fn answer(c: &Value) -> Read1<&Value> {
    if c["status"] == "ok" {
        Ok(&c["value"])
    } else if c["error_code"] == "NotSupported" {
        Err(ReadError::NotSupported)
    } else {
        Err(ReadError::Other(c["error_code"].as_str().unwrap().into()))
    }
}

/// The recorded wait, as the watcher reads it.
fn recorded_wait(f: &Value) -> Waited {
    let v = &call(f, "event_wait")["value"];
    if v["timed_out"] == true {
        return Waited::Timeout;
    }
    let ev = v["event"].as_str().unwrap();
    let kind = if ev.contains("CRITICAL_XID_ERROR") {
        EventType::Xid
    } else if ev.contains("PSTATE_CHANGE") {
        EventType::PState
    } else {
        EventType::Clock
    };
    Waited::Event {
        gpu: Some(0),
        kind,
        xid: None,
    }
}

/// A one-GPU driver answering what a fixture recorded, with its waits queued.
struct Recorded {
    f: Value,
    waits: VecDeque<Waited>,
    /// Registrations to refuse with the recorded ECC answer, by type.
    refuse: Vec<EventType>,
    /// The throttle mask to answer instead of the recorded one.
    mask: Option<u64>,
    /// The performance state to answer instead of the recorded one.
    pstate: Option<u32>,
    registered: Vec<EventType>,
}

impl Recorded {
    fn new(name: &str) -> Self {
        let f = fixture(name);
        let waits = VecDeque::from([recorded_wait(&f)]);
        Recorded {
            f,
            waits,
            refuse: Vec::new(),
            mask: None,
            pstate: None,
            registered: Vec::new(),
        }
    }
}

impl EventDriver for Recorded {
    fn count(&self) -> Read1<u32> {
        Ok(1)
    }
    fn register(&mut self, _gpu: u32, kind: EventType) -> Read1<()> {
        let name = if self.refuse.contains(&kind) {
            // What a GB10 says to a type it does not support.
            "event_register_single_bit_ecc_error"
        } else {
            match kind {
                EventType::Xid => "event_register_critical_xid_error",
                EventType::PState => "event_register_pstate_change",
                EventType::Clock => "event_register_clock_change",
            }
        };
        answer(call(&self.f, name)).map(|_| ())?;
        self.registered.push(kind);
        Ok(())
    }
    fn wait(&mut self, _timeout_ms: u32) -> Waited {
        self.waits
            .pop_front()
            .unwrap_or_else(|| Waited::Failed("the recording ends here".into()))
    }
    fn clocks_event_reasons(&self, _gpu: u32) -> Read1<u64> {
        if let Some(m) = self.mask {
            return Ok(m);
        }
        answer(call(&self.f, "current_clocks_event_reasons")).map(|v| v["mask"].as_u64().unwrap())
    }
    fn performance_state(&self, _gpu: u32) -> Read1<u32> {
        if let Some(p) = self.pstate {
            return Ok(p);
        }
        // The dump wrote the wrapper's variant name.
        const NAMES: [&str; 16] = [
            "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
            "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen",
        ];
        answer(call(&self.f, "performance_state"))
            .map(|v| NAMES.iter().position(|n| v == *n).unwrap() as u32)
    }
}

fn shared() -> Arc<Mutex<State>> {
    Arc::new(Mutex::new(State::new(RING_CAPACITY, 42)))
}

/// Fixture-shaped: an Xid 79 (fell off the bus) on GPU 0.
fn xid(code: u64) -> Waited {
    Waited::Event {
        gpu: Some(0),
        kind: EventType::Xid,
        xid: Some(code),
    }
}

#[test]
fn the_recorded_registrations_are_three_types_each_on_its_own() {
    for name in FIXTURES {
        let mut d = Recorded::new(name);
        let (regs, refused) = register_all(&mut d);
        let got: Vec<(&str, bool)> = regs
            .iter()
            .map(|r| (r.r#type.as_str(), r.registered))
            .collect();
        assert_eq!(
            got,
            vec![("xid", true), ("pstate", true), ("clock", true)],
            "{name}"
        );
        assert_eq!(refused, "", "{name}: Xid is watched");
        assert_eq!(d.registered.len(), 3, "{name}: one call per type");
    }
}

#[test]
fn a_type_the_device_refuses_leaves_the_others_registered_and_xid_delivered() {
    // The GB10's own answer to ECC, given to pstate and clock.
    let mut d = Recorded::new(FIXTURES[0]);
    d.refuse = vec![EventType::PState, EventType::Clock];
    d.waits = VecDeque::from([xid(79)]);
    let s = shared();
    let why = watch(&mut d, &s, &|| false);
    assert!(why.contains("the recording ends here"), "{why}");
    let state = s.lock().unwrap();
    let regs: Vec<(String, bool, String)> = state
        .registrations
        .iter()
        .map(|r| (r.r#type.clone(), r.registered, r.detail.clone()))
        .collect();
    assert_eq!(
        regs,
        vec![
            ("xid".into(), true, "".into()),
            ("pstate".into(), false, "not supported".into()),
            ("clock".into(), false, "not supported".into()),
        ]
    );
    let page = state.read(0, 0);
    assert_eq!(page.events.len(), 1);
    assert_eq!(page.events[0].kind, KIND_XID);
    assert_eq!(page.events[0].detail["xid"], "79");
}

#[test]
fn a_refused_xid_registration_is_unavailable_with_its_reason() {
    let mut d = Recorded::new(FIXTURES[0]);
    d.refuse = vec![EventType::Xid];
    let (regs, refused) = register_all(&mut d);
    assert_eq!(regs.iter().filter(|r| r.registered).count(), 2);
    assert_eq!(
        refused,
        "GPU 0 refused the Xid registration (not supported)"
    );
}

#[test]
fn nothing_registered_is_said_and_no_wait_is_made() {
    let mut d = Recorded::new(FIXTURES[0]);
    d.refuse = EventType::ALL.to_vec();
    let s = shared();
    let why = watch(&mut d, &s, &|| false);
    assert!(why.contains("refused the Xid registration"), "{why}");
    assert_eq!(d.waits.len(), 1, "no wait on an empty set");
}

#[test]
fn a_recorded_timeout_is_no_event() {
    // spark-a's wait timed out after 5 s: a quiet GPU.
    let d = Recorded::new("gb10-spark-a-user.json");
    let w = recorded_wait(&d.f);
    assert_eq!(w, Waited::Timeout);
    assert_eq!(event_of(&d, &w, &mut HashMap::new(), 1), None);
}

#[test]
fn the_recorded_clock_change_without_a_fault_is_not_an_event() {
    // spark-b's wait delivered a clock change; its throttle mask was 0.
    for name in ["gb10-spark-b-user.json", "gb10-spark-b-root.json"] {
        let d = Recorded::new(name);
        let w = recorded_wait(&d.f);
        assert!(
            matches!(
                w,
                Waited::Event {
                    kind: EventType::Clock,
                    ..
                }
            ),
            "{name}"
        );
        assert_eq!(event_of(&d, &w, &mut HashMap::new(), 1), None, "{name}");
    }
}

#[test]
fn idle_is_not_a_fault() {
    let mut d = Recorded::new("gb10-spark-b-user.json");
    d.mask = Some(0x1); // idle
    let w = recorded_wait(&d.f);
    assert_eq!(event_of(&d, &w, &mut HashMap::new(), 1), None);
    // Nor are the clock settings or sync boost.
    assert!(fault_reasons(0x1 | 0x2 | 0x10 | 0x100).is_empty());
    assert_eq!(fault_reasons(0x1 | 0x4), vec!["sw_power_cap"]);
}

#[test]
fn a_clock_change_with_a_fault_is_one_event_until_the_faults_change() {
    let mut d = Recorded::new("gb10-spark-b-user.json");
    d.mask = Some(0x1 | 0x40); // idle + hw_thermal_slowdown
    let w = recorded_wait(&d.f);
    let mut faults = HashMap::new();
    let e = event_of(&d, &w, &mut faults, 7).unwrap();
    assert_eq!(e.kind, KIND_THROTTLE);
    assert_eq!(e.source, SOURCE);
    assert_eq!(e.detail["reasons"], "hw_thermal_slowdown");
    assert_eq!(e.detail["change"], "clock");
    // spark-b recorded P8 beside its clock change.
    assert_eq!(e.detail["pstate"], "P8");
    // The same faults on the next step say nothing new.
    assert_eq!(event_of(&d, &w, &mut faults, 8), None);
    // Clear, then back within the window: the same change (#508).
    d.mask = Some(0);
    assert_eq!(event_of(&d, &w, &mut faults, 9), None);
    d.mask = Some(0x40);
    assert_eq!(event_of(&d, &w, &mut faults, 10), None);
    // Clear, then back after the window: a second event.
    d.mask = Some(0);
    assert_eq!(event_of(&d, &w, &mut faults, 11), None);
    d.mask = Some(0x40);
    assert!(event_of(&d, &w, &mut faults, 11 + REFLAP_WINDOW_MS).is_some());
}

/// The mask an idle GB10 reported on both Sparks (#508): every 2-4 s a clock
/// event, its reasons flipping between `sw_power_cap` and none.
fn replay_flapping(d: &mut Recorded, cap: u64, pstate: u32) -> usize {
    d.pstate = Some(pstate);
    let w = Waited::Event {
        gpu: Some(0),
        kind: EventType::Clock,
        xid: None,
    };
    let mut faults = HashMap::new();
    let mut events = 0;
    // Ten minutes, a reading every 3 s.
    for step in 0..200i64 {
        d.mask = Some(if step % 2 == 0 { cap } else { 0 });
        if event_of(d, &w, &mut faults, 1_000_000 + step * 3_000).is_some() {
            events += 1;
        }
    }
    events
}

#[test]
fn an_idle_gpu_parking_on_its_power_cap_records_nothing() {
    let mut d = Recorded::new("gb10-spark-b-user.json");
    assert_eq!(replay_flapping(&mut d, 0x1 | 0x4, 8), 0);
    // Deeper idle states too.
    assert_eq!(replay_flapping(&mut d, 0x4, 12), 0);
    assert!(faults_at(0x4, Some(8)).is_empty());
    assert!(faults_at(0x4, Some(15)).is_empty());
}

#[test]
fn a_power_cap_under_load_is_a_fault_and_its_flapping_is_one_event() {
    let mut d = Recorded::new("gb10-spark-b-user.json");
    assert_eq!(faults_at(0x4, Some(0)), vec!["sw_power_cap"]);
    assert_eq!(faults_at(0x4, Some(7)), vec!["sw_power_cap"]);
    // A P-state that could not be read is not idle.
    assert_eq!(faults_at(0x4, None), vec!["sw_power_cap"]);
    // At P0 the cap is a fault, recorded once however often it flaps.
    assert_eq!(replay_flapping(&mut d, 0x4, 0), 1);
}

#[test]
fn a_power_cap_beside_another_fault_at_idle_is_still_a_fault() {
    assert_eq!(
        faults_at(0x4 | 0x40, Some(8)),
        vec!["sw_power_cap", "hw_thermal_slowdown"]
    );
    assert_eq!(faults_at(0x40, Some(8)), vec!["hw_thermal_slowdown"]);
}

#[test]
fn a_thermal_fault_at_p0_is_recorded_the_first_time() {
    let mut d = Recorded::new("gb10-spark-b-user.json");
    d.pstate = Some(0);
    d.mask = Some(0x20); // sw_thermal_slowdown
    let w = recorded_wait(&d.f);
    let e = event_of(&d, &w, &mut HashMap::new(), 1).unwrap();
    assert_eq!(e.kind, KIND_THROTTLE);
    assert_eq!(e.detail["reasons"], "sw_thermal_slowdown");
    assert_eq!(e.detail["pstate"], "P0");
}

#[test]
fn a_different_fault_set_is_a_new_event_within_or_after_the_window() {
    let mut d = Recorded::new("gb10-spark-b-user.json");
    d.pstate = Some(0);
    let w = recorded_wait(&d.f);
    let mut faults = HashMap::new();
    d.mask = Some(0x4);
    assert!(event_of(&d, &w, &mut faults, 1_000).is_some());
    d.mask = Some(0);
    assert_eq!(event_of(&d, &w, &mut faults, 2_000), None);
    // Another set, inside the window: a change all the same.
    d.mask = Some(0x80); // hw_power_brake_slowdown
    let e = event_of(&d, &w, &mut faults, 3_000).unwrap();
    assert_eq!(e.detail["reasons"], "hw_power_brake_slowdown");
    d.mask = Some(0);
    assert_eq!(event_of(&d, &w, &mut faults, 4_000), None);
    // Another again, after the window.
    d.mask = Some(0x8); // hw_slowdown
    let e = event_of(&d, &w, &mut faults, 4_000 + REFLAP_WINDOW_MS + 1).unwrap();
    assert_eq!(e.detail["reasons"], "hw_slowdown");
}

#[test]
fn an_xid_is_always_an_event_with_its_code() {
    let d = Recorded::new(FIXTURES[0]);
    let mut faults = HashMap::new();
    let e = event_of(&d, &xid(48), &mut faults, 5).unwrap();
    assert_eq!(e.kind, KIND_XID);
    assert_eq!(e.source, SOURCE);
    assert_eq!(e.detail["xid"], "48");
    assert_eq!(e.detail["gpu"], "0");
    assert_eq!(e.time_unix_ms, 5);
    let unknown = Waited::Event {
        gpu: Some(0),
        kind: EventType::Xid,
        xid: None,
    };
    assert_eq!(
        event_of(&d, &unknown, &mut faults, 5).unwrap().detail["xid"],
        "unknown"
    );
}

#[test]
fn a_failed_wait_ends_the_watch_with_its_reason() {
    let mut d = Recorded::new(FIXTURES[0]);
    d.waits = VecDeque::from([Waited::Timeout, Waited::Failed("GPU is lost".into())]);
    let why = watch(&mut d, &shared(), &|| false);
    assert_eq!(why, "waiting for GPU events failed: GPU is lost");
}

#[test]
fn the_ring_keeps_256_and_says_when_a_reader_fell_behind() {
    let mut ring = Ring::new(RING_CAPACITY, 3);
    for i in 0..300 {
        ring.push(HostEvent {
            kind: format!("e{i}"),
            ..HostEvent::default()
        });
    }
    let behind = ring.page(0, 1000);
    assert!(behind.gap);
    assert_eq!(behind.events.len(), RING_CAPACITY);
    assert_eq!(behind.events[0].seq, 45);
    let current = ring.page(299, 0);
    assert!(!current.gap);
    assert_eq!(current.events.len(), 1);
    assert_eq!(current.next_cursor, 300);
    assert_eq!(
        ring.page(300, 0).next_cursor,
        300,
        "nothing new: cursor stays"
    );
    assert_eq!(current.epoch, 3);
}

#[test]
fn a_wait_that_never_returns_is_not_watching() {
    let mut state = State::new(RING_CAPACITY, 1);
    state.unavailable.clear();
    state.alive_at = Some(std::time::Instant::now() - std::time::Duration::from_secs(30));
    let page = state.read(0, 0);
    assert!(
        page.unavailable.contains("has not returned"),
        "{}",
        page.unavailable
    );
    state.alive_at = Some(std::time::Instant::now());
    assert_eq!(state.read(0, 0).unavailable, "");
}

#[test]
fn a_hung_wait_is_said_even_beside_a_refused_registration() {
    let mut state = State::new(RING_CAPACITY, 1);
    state.unavailable = "GPU 1 refused the Xid registration (not supported)".into();
    state.alive_at = Some(std::time::Instant::now() - std::time::Duration::from_secs(30));
    let page = state.read(0, 0);
    assert!(page
        .unavailable
        .starts_with("the GPU event wait has not returned"));
    assert!(page.unavailable.contains("GPU 1 refused"));
    assert!(!page.starting);
}

#[test]
fn a_restarted_watch_is_starting_not_hung() {
    let s = shared();
    // What a previous run left: a wait that went out long ago.
    s.lock().unwrap().alive_at =
        Some(std::time::Instant::now() - std::time::Duration::from_secs(60));
    let mut d = Recorded::new(FIXTURES[0]);
    // Stop before the first wait: the watch is registered, nothing waited on.
    let stopped = std::cell::Cell::new(false);
    struct Peek<'a>(&'a Arc<Mutex<State>>, &'a std::cell::Cell<bool>);
    let peek = Peek(&s, &stopped);
    let why = watch(&mut d, &s, &|| {
        let page = peek.0.lock().unwrap().read(0, 0);
        assert!(
            !page.unavailable.contains("has not returned"),
            "{}",
            page.unavailable
        );
        peek.1.set(true);
        true
    });
    assert!(stopped.get());
    assert_eq!(why, "the watcher was stopped");
}

#[test]
fn a_watcher_starting_says_so_as_starting() {
    let state = State::new(RING_CAPACITY, 1);
    let page = state.read(0, 0);
    assert!(page.starting);
    let mut done = State::new(RING_CAPACITY, 1);
    done.unavailable = "NVML did not start".into();
    assert!(!done.read(0, 0).starting);
}

#[test]
fn an_xid_on_a_gpu_that_cannot_be_named_is_kept_without_a_gpu() {
    let d = Recorded::new(FIXTURES[0]);
    let unnamed = Waited::Event {
        gpu: None,
        kind: EventType::Xid,
        xid: Some(79),
    };
    let e = event_of(&d, &unnamed, &mut HashMap::new(), 1).unwrap();
    assert_eq!(e.detail["xid"], "79");
    assert!(!e.detail.contains_key("gpu"), "not attributed to GPU 0");
    // A throttle change on an unnamed GPU has no mask to read.
    let clock = Waited::Event {
        gpu: None,
        kind: EventType::Clock,
        xid: None,
    };
    assert_eq!(event_of(&d, &clock, &mut HashMap::new(), 1), None);
}

/// Fake event sets: a set is the list of `(gpu, type)` on it; `refuse_real`
/// types pass the scratch probe (a fresh set) and fail on a set that already
/// holds something, which consumes it, as NVML's wrapper does.
struct FakeSets {
    refuse_real: Vec<EventType>,
    created: std::cell::Cell<usize>,
}

impl RawSets for FakeSets {
    type Set = Vec<(u32, EventType)>;
    fn create(&self) -> Read1<Self::Set> {
        self.created.set(self.created.get() + 1);
        Ok(Vec::new())
    }
    fn add(&self, mut set: Self::Set, gpu: u32, kind: EventType) -> Read1<Self::Set> {
        if !set.is_empty() && self.refuse_real.contains(&kind) {
            drop(set);
            return Err(ReadError::Other("Unknown".into()));
        }
        set.push((gpu, kind));
        Ok(set)
    }
    fn release(&self, _set: Self::Set) {}
}

#[test]
fn a_real_registration_that_fails_after_its_probe_keeps_the_others() {
    let raw = FakeSets {
        refuse_real: vec![EventType::PState],
        created: std::cell::Cell::new(0),
    };
    let mut b = SetBuilder::new(raw).unwrap();
    assert!(b.register(0, EventType::Xid).is_ok());
    // Passes its probe, fails on the real set: that set is gone.
    assert!(b.register(0, EventType::PState).is_err());
    // The set was rebuilt with Xid on it, and Clock still registers.
    assert_eq!(b.set().unwrap(), &vec![(0, EventType::Xid)]);
    assert!(b.register(0, EventType::Clock).is_ok());
    assert_eq!(
        b.set().unwrap(),
        &vec![(0, EventType::Xid), (0, EventType::Clock)]
    );
    assert_eq!(b.held(), &[(0, EventType::Xid), (0, EventType::Clock)]);
}

#[test]
fn only_the_failed_type_is_refused_in_the_registrations() {
    /// A driver over the builder, with the GB10's recorded types.
    struct Built(SetBuilder<FakeSets>);
    impl EventDriver for Built {
        fn count(&self) -> Read1<u32> {
            Ok(1)
        }
        fn register(&mut self, gpu: u32, kind: EventType) -> Read1<()> {
            self.0.register(gpu, kind)
        }
        fn wait(&mut self, _: u32) -> Waited {
            Waited::Failed("end".into())
        }
        fn clocks_event_reasons(&self, _: u32) -> Read1<u64> {
            Ok(0)
        }
        fn performance_state(&self, _: u32) -> Read1<u32> {
            Ok(0)
        }
    }
    let mut d = Built(
        SetBuilder::new(FakeSets {
            refuse_real: vec![EventType::PState],
            created: std::cell::Cell::new(0),
        })
        .unwrap(),
    );
    let (regs, refused) = register_all(&mut d);
    let got: Vec<(&str, bool)> = regs
        .iter()
        .map(|r| (r.r#type.as_str(), r.registered))
        .collect();
    assert_eq!(got, vec![("xid", true), ("pstate", false), ("clock", true)]);
    assert_eq!(refused, "", "Xid is still watched");
    assert_eq!(d.0.held(), &[(0, EventType::Xid), (0, EventType::Clock)]);
}

/// Scripted event sets for the rebuild's bookkeeping (#500): a set is the list
/// of `(gpu, type)` on it; `refuse_real` types fail on a set already holding
/// something (consuming it), `fail_create_at` is the one `create` call (by
/// number, from 1) that fails, and Xid adds only `xid_adds` times in all.
struct Scripted {
    refuse_real: Vec<EventType>,
    fail_create_at: Option<usize>,
    xid_adds: std::cell::Cell<usize>,
    created: std::cell::Cell<usize>,
}

impl Scripted {
    fn new(refuse_real: Vec<EventType>) -> Self {
        Scripted {
            refuse_real,
            fail_create_at: None,
            xid_adds: std::cell::Cell::new(usize::MAX),
            created: std::cell::Cell::new(0),
        }
    }
}

impl RawSets for Scripted {
    type Set = Vec<(u32, EventType)>;
    fn create(&self) -> Read1<Self::Set> {
        let n = self.created.get() + 1;
        self.created.set(n);
        if self.fail_create_at == Some(n) {
            return Err(ReadError::Other("Insufficient Resources".into()));
        }
        Ok(Vec::new())
    }
    fn add(&self, mut set: Self::Set, gpu: u32, kind: EventType) -> Read1<Self::Set> {
        if kind == EventType::Xid {
            if self.xid_adds.get() == 0 {
                return Err(ReadError::Other("Unknown".into()));
            }
            self.xid_adds.set(self.xid_adds.get() - 1);
        }
        if !set.is_empty() && self.refuse_real.contains(&kind) {
            return Err(ReadError::Other("Unknown".into()));
        }
        set.push((gpu, kind));
        Ok(set)
    }
    fn release(&self, _set: Self::Set) {}
}

/// A one-GPU driver over a [`SetBuilder`], reporting what its rebuilds drop.
struct OverBuilder(SetBuilder<Scripted>);

impl EventDriver for OverBuilder {
    fn count(&self) -> Read1<u32> {
        Ok(1)
    }
    fn register(&mut self, gpu: u32, kind: EventType) -> Read1<()> {
        self.0.register(gpu, kind)
    }
    fn take_dropped(&mut self) -> Vec<(u32, EventType, ReadError)> {
        self.0.take_dropped()
    }
    fn wait(&mut self, _: u32) -> Waited {
        Waited::Failed("end".into())
    }
    fn clocks_event_reasons(&self, _: u32) -> Read1<u64> {
        Ok(0)
    }
    fn performance_state(&self, _: u32) -> Read1<u32> {
        Ok(0)
    }
}

#[test]
fn a_rebuild_whose_set_cannot_be_created_keeps_what_it_held() {
    // Creates: 1 the builder's set, 2 Xid's probe, 3 PState's probe, 4 the
    // rebuild after PState fails on the real set, which fails.
    let mut raw = Scripted::new(vec![EventType::PState]);
    raw.fail_create_at = Some(4);
    let mut b = SetBuilder::new(raw).unwrap();
    assert!(b.register(0, EventType::Xid).is_ok());
    assert!(b.register(0, EventType::PState).is_err());
    assert!(b.set().is_none(), "no set could be made");
    assert_eq!(b.held(), &[(0, EventType::Xid)], "Xid is still wanted");
    assert!(b.take_dropped().is_empty(), "nothing was dropped");
    // The next registration rebuilds with Xid back on it.
    assert!(b.register(0, EventType::Clock).is_ok());
    assert_eq!(
        b.set().unwrap(),
        &vec![(0, EventType::Xid), (0, EventType::Clock)]
    );
    assert_eq!(b.held(), &[(0, EventType::Xid), (0, EventType::Clock)]);
}

#[test]
fn a_type_the_rebuild_drops_is_refused_and_xid_reads_unwatched() {
    // Xid adds on its probe and on the real set, then never again: the
    // rebuild PState's failure causes cannot put it back.
    let raw = Scripted::new(vec![EventType::PState]);
    raw.xid_adds.set(2);
    let mut d = OverBuilder(SetBuilder::new(raw).unwrap());
    let (regs, refused) = register_all(&mut d);
    let got: Vec<(&str, bool)> = regs
        .iter()
        .map(|r| (r.r#type.as_str(), r.registered))
        .collect();
    assert_eq!(
        got,
        vec![("xid", false), ("pstate", false), ("clock", true)]
    );
    assert!(
        regs[0]
            .detail
            .starts_with("lost when the event set was rebuilt"),
        "{}",
        regs[0].detail
    );
    assert!(
        refused.starts_with("GPU 0 refused the Xid registration (lost when"),
        "{refused}"
    );
    assert_eq!(d.0.held(), &[(0, EventType::Clock)]);

    // And the watcher says so rather than reading as watching.
    let raw = Scripted::new(vec![EventType::PState]);
    raw.xid_adds.set(2);
    let mut d = OverBuilder(SetBuilder::new(raw).unwrap());
    let s = shared();
    watch(&mut d, &s, &|| false);
    let page = s.lock().unwrap().read(0, 0);
    assert!(
        page.unavailable.contains("refused the Xid registration"),
        "{}",
        page.unavailable
    );
}

#[test]
fn a_watcher_not_yet_registered_says_it_is_starting() {
    let state = State::new(RING_CAPACITY, 1);
    let page = state.read(0, 0);
    assert!(page.events.is_empty());
    assert_eq!(page.unavailable, STARTING);
}

fn events_request(since: u64) -> Vec<u8> {
    SensorRequest {
        request: Some(sensor_request::Request::Events(ReadGpuEvents {
            since,
            max: 0,
        })),
    }
    .encode_to_vec()
}

#[test]
fn an_events_request_round_trips_over_pipes() {
    let s = shared();
    s.lock().unwrap().unavailable.clear();
    let mut d = Recorded::new(FIXTURES[0]);
    d.waits = VecDeque::from([xid(79)]);
    watch(&mut d, &s, &|| false);
    let mut input = Vec::new();
    write_frame(&mut input, &events_request(0)).unwrap();
    write_frame(&mut input, &events_request(1)).unwrap();
    let mut output = Vec::new();
    serve_with_events(
        &mut Cursor::new(input),
        &mut output,
        || unreachable!("no sample asked"),
        |since, max| Ok(s.lock().unwrap().read(since, max)),
    )
    .unwrap();
    let mut out = Cursor::new(output);
    let mut pages = Vec::new();
    for _ in 0..2 {
        let body = read_frame(&mut out).unwrap().unwrap();
        match SensorReply::decode(body.as_slice()).unwrap().outcome {
            Some(sensor_reply::Outcome::Events(p)) => pages.push(p),
            other => panic!("{other:?}"),
        }
    }
    assert_eq!(pages[0].events.len(), 1);
    assert_eq!(pages[0].next_cursor, 1);
    assert_eq!(pages[0].epoch, 42);
    assert!(pages[1].events.is_empty(), "read past it: not again");
}

#[test]
fn a_sensor_without_a_watcher_answers_events_as_unsupported() {
    let mut input = Vec::new();
    write_frame(&mut input, &events_request(0)).unwrap();
    let mut output = Vec::new();
    serve(&mut Cursor::new(input), &mut output, || unreachable!()).unwrap();
    let body = read_frame(&mut Cursor::new(output)).unwrap().unwrap();
    match SensorReply::decode(body.as_slice()).unwrap().outcome {
        Some(sensor_reply::Outcome::Failure(f)) => {
            assert_eq!(f.kind, FailureKind::Unsupported as i32)
        }
        other => panic!("{other:?}"),
    }
}
