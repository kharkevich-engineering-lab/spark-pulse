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
    read_frame, sample, serve, write_frame, Device, Gpus, Read1, ReadError,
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
    #[derive(Clone)]
    struct Broken(Recorded);
    impl Device for Broken {
        fn temperature(&self) -> Read1<u32> {
            Err(ReadError::Other("GPU is lost".into()))
        }
        fn name(&self) -> Read1<String> {
            self.0.name()
        }
        fn uuid(&self) -> Read1<String> {
            self.0.uuid()
        }
        fn memory(&self) -> Read1<(u64, u64, u64)> {
            self.0.memory()
        }
        fn utilization(&self) -> Read1<u32> {
            self.0.utilization()
        }
        fn power_milliwatts(&self) -> Read1<u32> {
            self.0.power_milliwatts()
        }
        fn power_limit_milliwatts(&self) -> Read1<u32> {
            self.0.power_limit_milliwatts()
        }
        fn compute_processes(&self) -> Read1<Vec<(u32, Option<u64>)>> {
            self.0.compute_processes()
        }
    }
    let f = fixture(FIXTURES[0]);
    let s = sample(&One(f.clone(), Broken(Recorded(f)))).unwrap();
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
