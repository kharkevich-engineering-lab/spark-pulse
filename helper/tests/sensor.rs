//! The GPU sensor (#251): its protocol over pipes, and `sample` over the
//! recorded NVML fixtures (`agent/tests/fixtures/nvml/`, #245).
//!
//! Only GB10 fixtures exist: there is no RTX 3060 recording, so field presence
//! for a discrete card (memory totals, a power limit) is not covered here.

use std::io::Cursor;
use std::path::PathBuf;

use prost::Message;
use serde_json::Value;
use spark_pulse_helper::proto::{
    sensor_reply, sensor_request, FailureKind, SampleGpus, SensorReply, SensorRequest,
};
use spark_pulse_helper::sensor::{
    read_frame, sample, serve, throttle_reason_names, write_frame, ClockKind, Device, Gpus, Read1,
    ReadError,
};

fn fixture(name: &str) -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../agent/tests/fixtures/nvml")
        .join(name);
    serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
}

/// A device that answers what a fixture recorded.
#[derive(Clone)]
struct Recorded(Value);

impl Recorded {
    fn call(&self, name: &str) -> Read1<&Value> {
        let c = self.0["calls"]
            .as_array()
            .unwrap()
            .iter()
            .find(|c| c["call"] == name)
            .unwrap_or_else(|| panic!("fixture has no {name}"));
        if c["status"] == "ok" {
            Ok(&c["value"])
        } else if c["error_code"] == "NotSupported" {
            Err(ReadError::NotSupported)
        } else {
            Err(ReadError::Other(c["error_code"].as_str().unwrap().into()))
        }
    }
}

impl Device for Recorded {
    fn name(&self) -> Read1<String> {
        self.call("name").map(|v| v.as_str().unwrap().into())
    }
    fn uuid(&self) -> Read1<String> {
        self.call("uuid").map(|v| v.as_str().unwrap().into())
    }
    fn memory(&self) -> Read1<(u64, u64, u64)> {
        self.call("memory_info_v2").map(|v| {
            (
                v["total"].as_u64().unwrap(),
                v["used"].as_u64().unwrap(),
                v["free"].as_u64().unwrap(),
            )
        })
    }
    fn utilization(&self) -> Read1<u32> {
        self.call("utilization_rates")
            .map(|v| v["gpu"].as_u64().unwrap() as u32)
    }
    fn temperature(&self) -> Read1<u32> {
        self.call("temperature_gpu_c")
            .map(|v| v.as_u64().unwrap() as u32)
    }
    fn power_milliwatts(&self) -> Read1<u32> {
        self.call("power_usage_mw")
            .map(|v| v.as_u64().unwrap() as u32)
    }
    fn power_limit_milliwatts(&self) -> Read1<u32> {
        self.call("power_limit_mw")
            .map(|v| v.as_u64().unwrap() as u32)
    }
    fn compute_processes(&self) -> Read1<Vec<(u32, Option<u64>)>> {
        self.call("running_compute_processes").map(|v| {
            v.as_array()
                .unwrap()
                .iter()
                .map(|p| {
                    (
                        p["pid"].as_u64().unwrap() as u32,
                        p["used_gpu_memory_bytes"].as_u64(),
                    )
                })
                .collect()
        })
    }
    fn clock(&self, kind: ClockKind) -> Read1<u32> {
        self.call(&format!("clock_{}_mhz", domain(kind)))
            .map(|v| v.as_u64().unwrap() as u32)
    }
    fn max_clock(&self, kind: ClockKind) -> Read1<u32> {
        self.call(&format!("max_clock_{}_mhz", domain(kind)))
            .map(|v| v.as_u64().unwrap() as u32)
    }
    fn performance_state(&self) -> Read1<u32> {
        // The dump wrote the wrapper's variant name.
        const NAMES: [&str; 16] = [
            "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
            "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen",
        ];
        self.call("performance_state").map(|v| {
            NAMES
                .iter()
                .position(|n| v == *n)
                .unwrap_or_else(|| panic!("pstate {v}")) as u32
        })
    }
    fn clocks_event_reasons(&self) -> Read1<u64> {
        self.call("current_clocks_event_reasons")
            .map(|v| v["mask"].as_u64().unwrap())
    }
    fn ecc_errors(&self, corrected: bool) -> Read1<u64> {
        let which = if corrected {
            "corrected"
        } else {
            "uncorrected"
        };
        self.call(&format!("ecc_errors_{which}_aggregate"))
            .map(|v| v.as_u64().unwrap())
    }
    fn energy_millijoules(&self) -> Read1<u64> {
        self.call("total_energy_consumption_mj")
            .map(|v| v.as_u64().unwrap())
    }
    fn pcie_link(&self) -> Read1<(u32, u32)> {
        let gen = self.call("pcie_link_gen")?.as_u64().unwrap() as u32;
        let width = self.call("pcie_link_width")?.as_u64().unwrap() as u32;
        Ok((gen, width))
    }
}

fn domain(kind: ClockKind) -> &'static str {
    match kind {
        ClockKind::Graphics => "graphics",
        ClockKind::Sm => "sm",
        ClockKind::Video => "video",
        ClockKind::Memory => "memory",
    }
}

/// A driver with one device, which is `Recorded` or a wrapper of it.
struct One<D: Device + Clone + 'static>(Value, D);

fn one(f: Value) -> One<Recorded> {
    One(f.clone(), Recorded(f))
}

impl<D: Device + Clone + 'static> Gpus for One<D> {
    fn driver_version(&self) -> Read1<String> {
        Recorded(self.0.clone())
            .call("driver_version")
            .map(|v| v.as_str().unwrap().into())
    }
    fn cuda_driver_version(&self) -> Read1<i32> {
        Recorded(self.0.clone())
            .call("cuda_driver_version")
            .map(|v| v.as_i64().unwrap() as i32)
    }
    fn count(&self) -> Read1<u32> {
        Ok(1)
    }
    fn device(&self, _index: u32) -> Read1<Box<dyn Device + '_>> {
        Ok(Box::new(self.1.clone()))
    }
    fn process_name(&self, _pid: u32) -> Option<String> {
        None
    }
}

/// The recording, with some answers replaced.
#[derive(Clone)]
struct Patched {
    rec: Recorded,
    memory: Option<Read1<(u64, u64, u64)>>,
    temperature: Option<Read1<u32>>,
    reasons: Option<Read1<u64>>,
}

impl Patched {
    fn of(f: Value) -> Self {
        Patched {
            rec: Recorded(f),
            memory: None,
            temperature: None,
            reasons: None,
        }
    }
}

impl Device for Patched {
    fn name(&self) -> Read1<String> {
        self.rec.name()
    }
    fn uuid(&self) -> Read1<String> {
        self.rec.uuid()
    }
    fn memory(&self) -> Read1<(u64, u64, u64)> {
        self.memory.clone().unwrap_or_else(|| self.rec.memory())
    }
    fn utilization(&self) -> Read1<u32> {
        self.rec.utilization()
    }
    fn temperature(&self) -> Read1<u32> {
        self.temperature
            .clone()
            .unwrap_or_else(|| self.rec.temperature())
    }
    fn power_milliwatts(&self) -> Read1<u32> {
        self.rec.power_milliwatts()
    }
    fn power_limit_milliwatts(&self) -> Read1<u32> {
        self.rec.power_limit_milliwatts()
    }
    fn compute_processes(&self) -> Read1<Vec<(u32, Option<u64>)>> {
        self.rec.compute_processes()
    }
    fn clock(&self, kind: ClockKind) -> Read1<u32> {
        self.rec.clock(kind)
    }
    fn max_clock(&self, kind: ClockKind) -> Read1<u32> {
        self.rec.max_clock(kind)
    }
    fn performance_state(&self) -> Read1<u32> {
        self.rec.performance_state()
    }
    fn clocks_event_reasons(&self) -> Read1<u64> {
        self.reasons
            .clone()
            .unwrap_or_else(|| self.rec.clocks_event_reasons())
    }
    fn ecc_errors(&self, corrected: bool) -> Read1<u64> {
        self.rec.ecc_errors(corrected)
    }
    fn energy_millijoules(&self) -> Read1<u64> {
        self.rec.energy_millijoules()
    }
    fn pcie_link(&self) -> Read1<(u32, u32)> {
        self.rec.pcie_link()
    }
}

const FIXTURES: [&str; 4] = [
    "gb10-spark-a-root.json",
    "gb10-spark-a-user.json",
    "gb10-spark-b-root.json",
    "gb10-spark-b-user.json",
];

#[test]
fn a_gb10_sample_has_what_it_measures_and_nothing_it_does_not() {
    for name in FIXTURES {
        let s = sample(&one(fixture(name))).unwrap();
        assert_eq!(s.gpus.len(), 1, "{name}");
        let g = &s.gpus[0];
        assert_eq!(g.name, "NVIDIA GB10", "{name}");
        assert!(!g.uuid.is_empty(), "{name}");
        assert!(g.utilization_percent.is_some(), "{name}");
        assert!(g.temperature_celsius.is_some(), "{name}");
        assert!(g.power_watts.is_some_and(|w| w > 0.0), "{name}");
        // The pool is unified and the limit is not published: absent, not zero.
        assert_eq!(g.memory_total_bytes, None, "{name}");
        assert_eq!(g.memory_used_bytes, None, "{name}");
        assert_eq!(g.memory_free_bytes, None, "{name}");
        assert_eq!(g.power_limit_watts, None, "{name}");
        // NotSupported is expected and says nothing.
        assert!(s.problems.is_empty(), "{name}: {:?}", s.problems);
    }
}

/// #304: what a GB10 answers beyond #251's fields, and what it does not.
#[test]
fn a_gb10_sample_has_clocks_energy_pstate_and_throttle_reasons() {
    for name in FIXTURES {
        let f = fixture(name);
        let s = sample(&one(f.clone())).unwrap();
        let g = &s.gpus[0];
        let rec = Recorded(f);
        let u = |call: &str| rec.call(call).unwrap().as_u64().unwrap();
        assert_eq!(
            g.graphics_clock_mhz,
            Some(u("clock_graphics_mhz") as u32),
            "{name}"
        );
        assert_eq!(g.sm_clock_mhz, Some(u("clock_sm_mhz") as u32), "{name}");
        assert_eq!(
            g.video_clock_mhz,
            Some(u("clock_video_mhz") as u32),
            "{name}"
        );
        assert_eq!(g.graphics_clock_max_mhz, Some(3003), "{name}");
        assert_eq!(g.sm_clock_max_mhz, Some(3003), "{name}");
        assert_eq!(g.video_clock_max_mhz, Some(3003), "{name}");
        assert_eq!(
            g.energy_millijoules,
            Some(u("total_energy_consumption_mj")),
            "{name}"
        );
        assert!(
            matches!(g.performance_state.as_deref(), Some("P0") | Some("P8")),
            "{name}: {:?}",
            g.performance_state
        );
        // Measured, none active: present with an empty list.
        let reasons = g.throttle_reasons.as_ref().expect("measured");
        assert!(reasons.active.is_empty(), "{name}: {:?}", reasons.active);
        // Not supported on a GB10: absent, never zero.
        assert_eq!(g.mem_clock_mhz, None, "{name}");
        assert_eq!(g.mem_clock_max_mhz, None, "{name}");
        assert_eq!(g.ecc_corrected, None, "{name}");
        assert_eq!(g.ecc_uncorrected, None, "{name}");
        // The link answers 1 / x1 on a unified pool and means nothing there.
        assert_eq!(g.pcie_gen, None, "{name}");
        assert_eq!(g.pcie_width, None, "{name}");
        assert!(s.driver_version.starts_with("580."), "{name}");
        assert_eq!(s.cuda_driver_version, "13.0", "{name}");
    }
}

/// #484: a discrete card (an RTX 4090 Laptop GPU, x86_64, driver 620) answers
/// what a GB10 cannot: its own memory, the memory clock and the PCIe link.
/// ECC is NotSupported on a GeForce card: absent, as on the GB10.
#[test]
fn a_discrete_sample_has_memory_memory_clock_and_pcie() {
    for name in ["rtx4090l-laptop-user.json", "rtx4090l-laptop-root.json"] {
        let f = fixture(name);
        let s = sample(&one(f.clone())).unwrap();
        let g = &s.gpus[0];
        let rec = Recorded(f);
        let mem = rec.call("memory_info_v2").unwrap();
        assert_eq!(g.name, "NVIDIA GeForce RTX 4090 Laptop GPU", "{name}");
        assert_eq!(g.memory_total_bytes, mem["total"].as_u64(), "{name}");
        assert!(g.memory_used_bytes.is_some(), "{name}");
        assert!(g.memory_free_bytes.is_some(), "{name}");
        assert_eq!(
            g.mem_clock_mhz,
            rec.call("clock_memory_mhz")
                .unwrap()
                .as_u64()
                .map(|v| v as u32),
            "{name}"
        );
        assert_eq!(g.mem_clock_max_mhz, Some(9001), "{name}");
        assert_eq!(g.pcie_width, Some(16), "{name}");
        assert!(g.pcie_gen.is_some_and(|gen| gen >= 1), "{name}");
        assert_eq!(g.ecc_corrected, None, "{name}");
        assert_eq!(g.ecc_uncorrected, None, "{name}");
        assert!(g.power_watts.is_some_and(|w| w > 0.0), "{name}");
        assert!(s.driver_version.starts_with("620."), "{name}");
        assert!(s.problems.is_empty(), "{name}: {:?}", s.problems);
    }
}

#[test]
fn the_pstate_is_read_as_its_number() {
    let s = sample(&one(fixture("gb10-spark-a-user.json"))).unwrap();
    assert_eq!(s.gpus[0].performance_state.as_deref(), Some("P0"));
    let s = sample(&one(fixture("gb10-spark-b-user.json"))).unwrap();
    assert_eq!(s.gpus[0].performance_state.as_deref(), Some("P8"));
}

#[test]
fn the_throttle_mask_reads_as_names_and_idle_is_one_of_them() {
    assert!(throttle_reason_names(0).is_empty());
    assert_eq!(throttle_reason_names(0x1), vec!["idle"]);
    assert_eq!(
        throttle_reason_names(0x1ff),
        vec![
            "idle",
            "applications_clocks_setting",
            "sw_power_cap",
            "hw_slowdown",
            "sync_boost",
            "sw_thermal_slowdown",
            "hw_thermal_slowdown",
            "hw_power_brake_slowdown",
            "display_clock_setting",
        ]
    );
    // A bit NVML added later is not guessed at.
    assert_eq!(throttle_reason_names(0x4 | 0x1000), vec!["sw_power_cap"]);
}

/// A device whose clocks-event call fails is absent, not "none active".
#[test]
fn unmeasured_throttle_reasons_are_absent_not_empty() {
    let f = fixture(FIXTURES[0]);
    let device = Patched {
        reasons: Some(Err(ReadError::NotSupported)),
        ..Patched::of(f.clone())
    };
    let s = sample(&One(f, device)).unwrap();
    assert!(s.gpus[0].throttle_reasons.is_none());
    assert!(s.problems.is_empty());
}

#[test]
fn a_transient_memory_failure_does_not_drop_the_pcie_link() {
    // A memory read that fails for another reason this once is not a unified
    // pool: the link is still read, and the failure is a problem.
    let f = fixture(FIXTURES[0]);
    let device = Patched {
        memory: Some(Err(ReadError::Other("Unknown".into()))),
        ..Patched::of(f.clone())
    };
    let s = sample(&One(f, device)).unwrap();
    assert_eq!(s.gpus[0].pcie_gen, Some(1));
    assert_eq!(s.gpus[0].memory_total_bytes, None);
    assert_eq!(s.problems, vec!["GPU 0 memory: Unknown"]);
}

/// A card with memory of its own reports its PCIe link; the GB10 fixtures are
/// recorded with memory unsupported, so this answers memory on top of them.
#[test]
fn a_card_with_its_own_memory_reports_its_pcie_link() {
    let f = fixture(FIXTURES[0]);
    let device = Patched {
        memory: Some(Ok((12 << 30, 1 << 30, 11 << 30))),
        ..Patched::of(f.clone())
    };
    let s = sample(&One(f, device)).unwrap();
    assert_eq!(s.gpus[0].pcie_gen, Some(1));
    assert_eq!(s.gpus[0].pcie_width, Some(1));
}

/// The sensor's per-pid memory against the stored `nvidia-smi
/// --query-compute-apps` output of the same moment, within 1 MiB, because the
/// memory budget's `measured` source must not change meaning.
#[test]
fn nvml_and_nvidia_smi_agree_per_pid() {
    const MIB: i128 = 1 << 20;
    for name in FIXTURES {
        let f = fixture(name);
        let s = sample(&one(f.clone())).unwrap();
        let rows = f["nvidia_smi_compute_apps"]["rows"].as_array().unwrap();
        assert_eq!(s.processes.len(), rows.len(), "{name}");
        for row in rows {
            let pid = row["pid"].as_u64().unwrap() as u32;
            let smi = row["used_gpu_memory_mib"].as_i64().unwrap() as i128 * MIB;
            let nvml = s
                .processes
                .iter()
                .find(|p| p.pid == pid)
                .unwrap_or_else(|| panic!("{name}: pid {pid} missing from NVML"))
                .used_memory_bytes
                .expect("a memory figure") as i128;
            assert!(
                (nvml - smi).abs() <= MIB,
                "{name}: pid {pid}: {nvml} vs {smi}"
            );
        }
    }
}

#[test]
fn a_failure_other_than_not_supported_is_a_problem_and_the_field_stays_absent() {
    let f = fixture(FIXTURES[0]);
    let device = Patched {
        temperature: Some(Err(ReadError::Other("GPU is lost".into()))),
        ..Patched::of(f.clone())
    };
    let s = sample(&One(f, device)).unwrap();
    assert_eq!(s.gpus[0].temperature_celsius, None);
    assert_eq!(s.problems, vec!["GPU 0 temperature: GPU is lost"]);
}

fn sample_request() -> Vec<u8> {
    SensorRequest {
        request: Some(sensor_request::Request::Sample(SampleGpus {})),
    }
    .encode_to_vec()
}

#[test]
fn a_sample_request_round_trips_over_pipes() {
    let mut input = Vec::new();
    write_frame(&mut input, &sample_request()).unwrap();
    write_frame(&mut input, &sample_request()).unwrap();
    let mut output = Vec::new();
    let mut calls = 0;
    serve(&mut Cursor::new(input), &mut output, || {
        calls += 1;
        sample(&one(fixture(FIXTURES[1])))
    })
    .unwrap();
    assert_eq!(calls, 2);
    let mut out = Cursor::new(output);
    for _ in 0..2 {
        let body = read_frame(&mut out).unwrap().unwrap();
        match SensorReply::decode(body.as_slice()).unwrap().outcome {
            Some(sensor_reply::Outcome::Sample(s)) => assert_eq!(s.gpus[0].name, "NVIDIA GB10"),
            other => panic!("{other:?}"),
        }
    }
    assert!(read_frame(&mut out).unwrap().is_none());
}

#[test]
fn an_unreadable_driver_and_a_bad_frame_are_failures_not_exits() {
    let mut input = Vec::new();
    write_frame(&mut input, b"\xff\xff\xff").unwrap();
    write_frame(&mut input, &sample_request()).unwrap();
    let mut output = Vec::new();
    serve(&mut Cursor::new(input), &mut output, || {
        Err("NVML did not start: x".into())
    })
    .unwrap();
    let mut out = Cursor::new(output);
    let kinds: Vec<i32> = (0..2)
        .map(|_| {
            let body = read_frame(&mut out).unwrap().unwrap();
            match SensorReply::decode(body.as_slice()).unwrap().outcome {
                Some(sensor_reply::Outcome::Failure(f)) => f.kind,
                other => panic!("{other:?}"),
            }
        })
        .collect();
    assert_eq!(
        kinds,
        vec![
            FailureKind::InvalidArgument as i32,
            FailureKind::Failed as i32
        ]
    );
}

#[test]
fn a_failed_sample_drops_the_handle_so_the_next_request_initialises_again() {
    use spark_pulse_helper::sensor::read_once;
    use std::cell::Cell;
    let inits = Cell::new(0);
    let mut slot: Option<u32> = None;
    let init = || {
        inits.set(inits.get() + 1);
        Ok(inits.get())
    };
    // Handle 1 is the one a reloaded driver left stale: its read fails, and the
    // request after must run `init` for a fresh handle.
    let read = |h: &u32| match *h {
        1 => Err("stale".to_string()),
        _ => Ok(spark_pulse_helper::proto::GpuSample::default()),
    };
    // First request: init, read fails on handle 1 -> handle dropped.
    assert!(read_once(&mut slot, init, read).is_err());
    assert!(slot.is_none());
    // Next request: init again (handle 2), the read now succeeds and is kept.
    assert!(read_once(&mut slot, init, read).is_ok());
    assert_eq!(inits.get(), 2);
    assert_eq!(slot, Some(2));
    // A good handle is reused, not re-initialised.
    assert!(read_once(&mut slot, init, read).is_ok());
    assert_eq!(inits.get(), 2);
}

#[test]
fn a_failed_init_is_an_error_and_is_tried_again() {
    use spark_pulse_helper::sensor::read_once;
    let mut slot: Option<u32> = None;
    let read = |_: &u32| Ok(spark_pulse_helper::proto::GpuSample::default());
    assert!(read_once(&mut slot, || Err("no driver".into()), read).is_err());
    assert!(read_once(&mut slot, || Ok(1), read).is_ok());
}

#[test]
fn a_driver_that_opens_fewer_gpus_than_it_counts_fails_the_sample() {
    struct Two(Value);
    impl Gpus for Two {
        fn driver_version(&self) -> Read1<String> {
            Ok(String::new())
        }
        fn cuda_driver_version(&self) -> Read1<i32> {
            Err(ReadError::NotSupported)
        }
        fn count(&self) -> Read1<u32> {
            Ok(2)
        }
        fn device(&self, index: u32) -> Read1<Box<dyn Device + '_>> {
            if index == 0 {
                Ok(Box::new(Recorded(self.0.clone())))
            } else {
                Err(ReadError::Other("GPU is lost".into()))
            }
        }
        fn process_name(&self, _: u32) -> Option<String> {
            None
        }
    }
    let err = sample(&Two(fixture(FIXTURES[0]))).unwrap_err();
    assert!(err.starts_with("1 of 2 GPUs could be opened"), "{err}");
}

#[test]
fn an_oversize_frame_is_refused_before_it_is_allocated() {
    let mut bytes = u32::MAX.to_be_bytes().to_vec();
    bytes.extend([0; 8]);
    assert!(read_frame(&mut Cursor::new(bytes)).is_err());
}

/// Run by the owner on a Spark: NVML in this process against a live
/// `nvidia-smi --query-compute-apps`, per pid, within 1 MiB.
/// `cargo test --test sensor -- --ignored live_parity`.
#[test]
#[ignore = "needs an NVIDIA driver; run by hand on a node"]
fn live_parity_with_nvidia_smi() {
    let gpus = spark_pulse_helper::sensor::NvmlGpus::init().expect("NVML loads");
    let s = sample(&gpus).unwrap();
    let out = std::process::Command::new("nvidia-smi")
        .args([
            "--query-compute-apps=pid,used_gpu_memory",
            "--format=csv,noheader,nounits",
        ])
        .output()
        .unwrap();
    for line in String::from_utf8_lossy(&out.stdout)
        .lines()
        .filter(|l| !l.trim().is_empty())
    {
        let (pid, mib) = line.split_once(',').unwrap();
        let pid: u32 = pid.trim().parse().unwrap();
        let smi = mib.trim().parse::<i128>().unwrap() << 20;
        let nvml = s
            .processes
            .iter()
            .find(|p| p.pid == pid)
            .expect("pid in NVML")
            .used_memory_bytes
            .unwrap() as i128;
        assert!((nvml - smi).abs() <= 1 << 20, "pid {pid}: {nvml} vs {smi}");
    }
}
