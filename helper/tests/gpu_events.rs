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
    event_of, fault_reasons, register_all, watch, EventDriver, EventType, Ring, State, Waited,
    KIND_THROTTLE, KIND_XID, RING_CAPACITY, SOURCE, STARTING,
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
        gpu: 0,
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
        gpu: 0,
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
    // Clear, then back: a second event.
    d.mask = Some(0);
    assert_eq!(event_of(&d, &w, &mut faults, 9), None);
    d.mask = Some(0x40);
    assert!(event_of(&d, &w, &mut faults, 10).is_some());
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
        gpu: 0,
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
