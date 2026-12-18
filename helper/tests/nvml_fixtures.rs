//! Pins the schema `examples/nvml_dump.rs` writes (#245) and holds every
//! committed fixture under `agent/tests/fixtures/nvml/` to it. #251 and #304
//! read the same files, so a fixture that stops parsing fails here first.

use std::path::PathBuf;

use serde_json::Value;

fn dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../agent/tests/fixtures/nvml")
}

fn fixtures() -> Vec<(String, Value)> {
    let mut out = Vec::new();
    for e in std::fs::read_dir(dir()).expect("fixture directory exists") {
        let p = e.unwrap().path();
        if p.extension().and_then(|x| x.to_str()) != Some("json") {
            continue;
        }
        let name = p.file_name().unwrap().to_string_lossy().to_string();
        let text = std::fs::read_to_string(&p).unwrap();
        let v: Value = serde_json::from_str(&text).unwrap_or_else(|e| panic!("{name}: {e}"));
        out.push((name, v));
    }
    out.sort_by(|a, b| a.0.cmp(&b.0));
    out
}

fn is_uint_or_null(v: &Value) -> bool {
    v.is_null() || v.is_u64()
}

fn check(name: &str, d: &Value) {
    let ctx = |m: &str| format!("{name}: {m}");
    assert_eq!(d["schema_version"], 1, "{}", ctx("schema_version"));
    assert_eq!(d["tool"], "nvml_dump", "{}", ctx("tool"));
    assert!(
        d["transcribed"].is_boolean(),
        "{}",
        ctx("transcribed is a bool")
    );
    assert!(d["host"].is_string(), "{}", ctx("host"));
    assert!(
        matches!(d["role"].as_str(), Some("user" | "root")),
        "{}",
        ctx("role is user or root")
    );
    assert_eq!(
        d["role"] == "root",
        d["euid"] == 0,
        "{}",
        ctx("role agrees with euid")
    );
    assert!(d["build"]["arch"].is_string(), "{}", ctx("build.arch"));
    assert!(
        matches!(d["build"]["target_env"].as_str(), Some("gnu" | "musl")),
        "{}",
        ctx("build.target_env")
    );
    assert!(d["lib"].is_string(), "{}", ctx("lib"));
    assert!(d["device_index"].is_u64(), "{}", ctx("device_index"));

    let init = &d["init"];
    assert!(init["ok"].is_boolean(), "{}", ctx("init.ok"));
    assert!(is_uint_or_null(&init["micros"]), "{}", ctx("init.micros"));
    if init["ok"] == false {
        assert!(init["error_code"].is_string(), "{}", ctx("init.error_code"));
    }

    let cost = &d["cost"];
    for k in ["init_micros", "first_poll_micros", "steady_poll_micros"] {
        assert!(is_uint_or_null(&cost[k]), "{}", ctx(&format!("cost.{k}")));
    }

    // Nullable: a transcribed fixture has no raw run to quote.
    let smi = &d["nvidia_smi_compute_apps"];
    if !smi.is_null() {
        assert!(smi["rows"].is_array(), "{}", ctx("smi rows"));
        for r in smi["rows"].as_array().unwrap() {
            assert!(r["pid"].is_u64(), "{}", ctx("smi pid"));
        }
    }
    let missing = &d["init_missing_library"];
    if !missing.is_null() {
        assert!(missing["ok"].is_boolean(), "{}", ctx("missing.ok"));
        if missing["ok"] == false {
            assert!(
                missing["error_code"].is_string(),
                "{}",
                ctx("missing.error_code")
            );
        }
    }

    let calls = d["calls"]
        .as_array()
        .unwrap_or_else(|| panic!("{}", ctx("calls")));
    let mut seen = std::collections::HashSet::new();
    for c in calls {
        let call = c["call"]
            .as_str()
            .unwrap_or_else(|| panic!("{}", ctx("call name")));
        assert!(
            seen.insert(call.to_string()),
            "{}",
            ctx(&format!("{call} twice"))
        );
        assert!(
            is_uint_or_null(&c["micros"]),
            "{}",
            ctx(&format!("{call}.micros"))
        );
        match c["status"].as_str() {
            Some("ok") => assert!(c.get("value").is_some(), "{}", ctx(call)),
            Some("error") => {
                assert!(
                    c["error_code"].is_string(),
                    "{}",
                    ctx(&format!("{call} error_code"))
                );
                assert!(
                    c["value"].is_null(),
                    "{}",
                    ctx(&format!("{call} value on error"))
                );
            }
            other => panic!("{}", ctx(&format!("{call}: status {other:?}"))),
        }
    }
}

#[test]
fn there_are_fixtures_and_every_one_follows_the_dump_schema() {
    let all = fixtures();
    assert!(!all.is_empty(), "no fixtures under {}", dir().display());
    for (name, doc) in &all {
        check(name, doc);
    }
}

#[test]
fn file_names_say_what_they_hold() {
    for (name, doc) in fixtures() {
        let stem = name.trim_end_matches(".json");
        let role = doc["role"].as_str().unwrap();
        assert!(
            stem.ends_with(&format!("-{role}")),
            "{name}: the file name must end in -{role}"
        );
        assert!(
            ["gb10-", "rtx3060-", "rtx4090l-"]
                .iter()
                .any(|prefix| stem.starts_with(prefix)),
            "{name}: expected a gb10-, rtx3060- or rtx4090l- prefix"
        );
    }
}

#[test]
fn the_gb10_fixtures_say_memory_is_not_supported_and_processes_and_xid_are_ok() {
    let all = fixtures();
    let status = |d: &Value, call: &str| {
        d["calls"]
            .as_array()
            .unwrap()
            .iter()
            .find(|c| c["call"] == call)
            .map(|c| c["status"].as_str().unwrap().to_string())
    };
    for (name, doc) in all.iter().filter(|(n, _)| n.starts_with("gb10-")) {
        assert_eq!(
            status(doc, "memory_info_v2").as_deref(),
            Some("error"),
            "{name}"
        );
        assert_eq!(
            status(doc, "running_compute_processes").as_deref(),
            Some("ok"),
            "{name}"
        );
        assert_eq!(
            status(doc, "event_register_critical_xid_error").as_deref(),
            Some("ok"),
            "{name}"
        );
    }
}

/// A discrete card answers what a GB10 cannot: its own memory, the memory
/// clock, PCIe throughput and BAR1 (the RTX 4090 Laptop dumps, #484). ECC is
/// NotSupported on a GeForce card, as on the GB10.
#[test]
fn the_discrete_fixtures_answer_memory_clock_and_pcie() {
    let discrete: Vec<_> = fixtures()
        .into_iter()
        .filter(|(n, _)| n.starts_with("rtx"))
        .collect();
    assert!(!discrete.is_empty(), "no discrete-card fixture");
    for (name, doc) in &discrete {
        for ok in [
            "memory_info_v1",
            "memory_info_v2",
            "bar1_memory_info",
            "clock_memory_mhz",
            "max_clock_memory_mhz",
            "pcie_throughput_tx_kbs",
            "pcie_throughput_rx_kbs",
            "running_compute_processes",
        ] {
            assert_eq!(
                call(doc, ok).map(|c| c["status"].as_str().unwrap()),
                Some("ok"),
                "{name}: {ok}"
            );
        }
        // Under WSL2 the driver supports no event type at all (below).
        let xid = if name.contains("-wsl-") {
            "error"
        } else {
            "ok"
        };
        assert_eq!(
            call(doc, "event_register_critical_xid_error").map(|c| c["status"].as_str().unwrap()),
            Some(xid),
            "{name}: event_register_critical_xid_error"
        );
        let total = call(doc, "memory_info_v2").unwrap()["value"]["total"]
            .as_u64()
            .unwrap();
        assert!(total > 0, "{name}: a discrete card reports its memory");
        assert_eq!(
            call(doc, "ecc_mode").map(|c| c["status"].as_str().unwrap()),
            Some("error"),
            "{name}: ecc_mode"
        );
    }
}

/// The same card under WSL2 (#484): the Windows driver keeps events and
/// processes to itself. No event type is supported, and the process lists
/// answer `ok` and are empty although a vLLM engine was serving.
#[test]
fn the_wsl_fixtures_have_no_events_and_no_processes() {
    let wsl: Vec<_> = fixtures()
        .into_iter()
        .filter(|(n, _)| n.contains("-wsl-"))
        .collect();
    assert!(!wsl.is_empty(), "no WSL fixture");
    for (name, doc) in &wsl {
        let events = call(doc, "supported_event_types").unwrap();
        assert_eq!(events["value"]["bits"].as_u64(), Some(0), "{name}");
        for list in ["running_compute_processes", "running_graphics_processes"] {
            let c = call(doc, list).unwrap();
            assert_eq!(c["status"].as_str(), Some("ok"), "{name}: {list}");
            assert_eq!(
                c["value"].as_array().map(Vec::len),
                Some(0),
                "{name}: {list}"
            );
        }
        let used = call(doc, "memory_info_v2").unwrap()["value"]["used"]
            .as_u64()
            .unwrap();
        assert!(
            used > 3 << 30,
            "{name}: an engine held memory while the lists were empty"
        );
    }
}

fn call<'a>(d: &'a Value, name: &str) -> Option<&'a Value> {
    d["calls"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["call"] == name)
}

#[test]
fn every_call_the_matrix_names_is_in_every_fixture() {
    let doc = std::fs::read_to_string(
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../docs/research/nvml-support-matrix.md"),
    )
    .unwrap();
    let table = doc
        .split("## Matrix")
        .nth(1)
        .and_then(|t| t.split("### What follows").next())
        .unwrap();
    let mut named = Vec::new();
    for row in table.lines().filter(|l| l.starts_with("| ")).skip(1) {
        let cell = row.split('|').nth(2).unwrap_or("");
        for part in cell.split('`').skip(1).step_by(2) {
            named.push(part.to_string());
        }
    }
    assert!(named.len() > 20, "the matrix names its calls: {named:?}");
    for (name, d) in fixtures().iter() {
        for n in &named {
            assert!(
                call(d, n).is_some(),
                "{name}: the matrix names {n}, the fixture has no such call"
            );
        }
    }
}

#[test]
fn an_ok_process_call_carries_an_array_that_matches_nvidia_smi_when_both_are_there() {
    for (name, d) in fixtures() {
        for n in ["running_compute_processes", "running_graphics_processes"] {
            if let Some(c) = call(&d, n) {
                if c["status"] == "ok" {
                    assert!(c["value"].is_array(), "{name}: {n} is ok without a list");
                }
            }
        }
        let smi = &d["nvidia_smi_compute_apps"];
        if let Some(c) = call(&d, "running_compute_processes") {
            if c["status"] == "ok" && !smi.is_null() {
                let pids = |v: &Value| {
                    let mut p: Vec<u64> = v
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|p| p["pid"].as_u64().unwrap())
                        .collect();
                    p.sort();
                    p
                };
                assert_eq!(
                    pids(&c["value"]),
                    pids(&smi["rows"]),
                    "{name}: NVML and nvidia-smi disagree on the pids"
                );
            }
        }
    }
}
