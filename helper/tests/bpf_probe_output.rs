//! The output of `helper/examples/bpf_facts.rs` (#246) parsed into a struct
//! whose fields are the columns of `docs/research/ebpf-kernel-matrix.md`, so
//! the output and the table cannot drift apart. The sample is the real
//! `bpf_facts` run as root on the 6.17.0-1021-nvidia Spark (`memlock_ulimit` is
//! root's, not the operator's `unlimited` over SSH: the matrix lists both).
//! The sample is also checked against the example's own key lists.

use std::collections::BTreeMap;

const SAMPLE: &str = include_str!("fixtures/bpf_probe_sample.txt");
const SOURCE: &str = include_str!("../examples/bpf_facts.rs");

/// One host's row of the matrix. A field per key; no key is optional.
#[derive(Debug)]
struct Row {
    kernel: String,
    arch: String,
    os: String,
    btf_vmlinux: String,
    btf_vmlinux_bytes: u64,
    btf_modules: Vec<String>,
    config: BTreeMap<String, String>,
    secure_boot: String,
    lockdown: String,
    unprivileged_bpf_disabled: String,
    perf_event_paranoid: String,
    kptr_restrict: String,
    memlock_ulimit: String,
    cgroup: String,
    tracepoints: BTreeMap<String, String>,
    symbols: BTreeMap<String, String>,
}

fn parse(text: &str) -> Result<Row, String> {
    let mut map: BTreeMap<String, String> = BTreeMap::new();
    for line in text.lines().filter(|l| !l.trim().is_empty()) {
        let (k, v) = line
            .split_once('=')
            .ok_or_else(|| format!("not key=value: {line}"))?;
        if v.trim().is_empty() {
            return Err(format!("empty value for {k}"));
        }
        if map.insert(k.to_string(), v.to_string()).is_some() {
            return Err(format!("duplicate key {k}"));
        }
    }
    let mut take = |k: &str| map.remove(k).ok_or_else(|| format!("missing key {k}"));
    let kernel = take("kernel")?;
    let arch = take("arch")?;
    let os = take("os")?;
    let btf_vmlinux = take("btf_vmlinux")?;
    let btf_vmlinux_bytes = take("btf_vmlinux_bytes")?
        .parse()
        .map_err(|e| format!("btf_vmlinux_bytes: {e}"))?;
    let btf_modules = take("btf_modules")?
        .split(',')
        .map(str::to_string)
        .collect();
    let secure_boot = take("secure_boot")?;
    let lockdown = take("lockdown")?;
    let unprivileged_bpf_disabled = take("unprivileged_bpf_disabled")?;
    let perf_event_paranoid = take("perf_event_paranoid")?;
    let kptr_restrict = take("kptr_restrict")?;
    let memlock_ulimit = take("memlock_ulimit")?;
    let cgroup = take("cgroup")?;
    let mut config = BTreeMap::new();
    let mut tracepoints = BTreeMap::new();
    let mut symbols = BTreeMap::new();
    for (k, v) in std::mem::take(&mut map) {
        if let Some(name) = k.strip_prefix("config_") {
            config.insert(name.to_string(), v);
        } else if let Some(name) = k.strip_prefix("tp_") {
            tracepoints.insert(name.to_string(), v);
        } else if let Some(name) = k.strip_prefix("sym_") {
            symbols.insert(name.to_string(), v);
        } else {
            return Err(format!("unknown key {k}"));
        }
    }
    Ok(Row {
        kernel,
        arch,
        os,
        btf_vmlinux,
        btf_vmlinux_bytes,
        btf_modules,
        config,
        secure_boot,
        lockdown,
        unprivileged_bpf_disabled,
        perf_event_paranoid,
        kptr_restrict,
        memlock_ulimit,
        cgroup,
        tracepoints,
        symbols,
    })
}

#[test]
fn the_sample_parses_into_a_row() {
    let row = parse(SAMPLE).expect("the sample parses");
    assert_eq!(row.kernel, "6.17.0-1021-nvidia");
    assert_eq!(row.arch, "aarch64");
    assert!(!row.os.is_empty());
    assert_eq!(row.btf_vmlinux, "present");
    assert!(row.btf_vmlinux_bytes > 1_000_000);
    assert_eq!(row.btf_modules, ["mlx5_ib", "ib_core", "ib_uverbs"]);
    assert_eq!(row.config.len(), 11);
    assert_eq!(row.config["debug_info_btf"], "y");
    assert_eq!(row.secure_boot, "enabled");
    assert_eq!(row.lockdown, "integrity");
    assert_eq!(row.unprivileged_bpf_disabled, "2");
    assert_eq!(row.perf_event_paranoid, "4");
    assert_eq!(row.kptr_restrict, "1");
    assert_eq!(row.memlock_ulimit, "15941900");
    assert_eq!(row.cgroup, "unified");
    assert_eq!(row.tracepoints.len(), 7);
    assert_eq!(row.tracepoints["oom_mark_victim"], "present");
    assert_eq!(row.symbols.len(), 5);
    assert_eq!(row.symbols["ib_umem_get"], "present");
}

#[test]
fn a_missing_or_unknown_key_is_refused() {
    let without: String = SAMPLE
        .lines()
        .filter(|l| !l.starts_with("lockdown="))
        .collect::<Vec<_>>()
        .join("\n");
    assert!(parse(&without).unwrap_err().contains("lockdown"));
    assert!(parse(&format!("{SAMPLE}surprise=1\n"))
        .unwrap_err()
        .contains("surprise"));
}

#[test]
fn an_empty_value_is_refused() {
    let empty = SAMPLE.replace("lockdown=integrity", "lockdown=");
    assert!(parse(&empty).unwrap_err().contains("lockdown"));
}

/// The quoted strings of a `const NAME: &[&str] = &[...]` in the example.
fn list(name: &str) -> Vec<String> {
    let body = SOURCE
        .split(&format!("const {name}: &[&str] = &["))
        .nth(1)
        .and_then(|s| s.split("];").next())
        .unwrap_or_else(|| panic!("no list {name}"));
    body.split('"')
        .skip(1)
        .step_by(2)
        .map(str::to_string)
        .collect()
}

/// Every key the example can print is in the sample, and the other way round,
/// so renaming one without the other fails here.
#[test]
fn the_sample_and_the_example_name_the_same_keys() {
    let mut keys: Vec<String> = [
        "kernel",
        "arch",
        "os",
        "btf_vmlinux",
        "btf_vmlinux_bytes",
        "btf_modules",
        "secure_boot",
        "lockdown",
        "unprivileged_bpf_disabled",
        "perf_event_paranoid",
        "kptr_restrict",
        "memlock_ulimit",
        "cgroup",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    keys.extend(
        list("CONFIG")
            .iter()
            .map(|o| format!("config_{}", o.to_lowercase())),
    );
    keys.extend(
        list("TRACEPOINTS")
            .iter()
            .map(|t| format!("tp_{}", t.replace(':', "_"))),
    );
    keys.extend(list("SYMBOLS").iter().map(|s| format!("sym_{s}")));
    keys.sort();
    let mut sample: Vec<String> = SAMPLE
        .lines()
        .filter_map(|l| l.split_once('=').map(|(k, _)| k.to_string()))
        .collect();
    sample.sort();
    assert_eq!(sample, keys);
}

/// The fixed keys the example emits by literal name are all in the sample.
#[test]
fn every_literal_key_the_example_prints_is_a_column() {
    let mut seen = 0;
    for line in SOURCE.lines() {
        if let Some(rest) = line.trim_start().strip_prefix("emit(\"") {
            let key = rest.split('"').next().unwrap();
            assert!(
                SAMPLE.lines().any(|l| l.starts_with(&format!("{key}="))),
                "{key} is printed by the example but not in the sample"
            );
            seen += 1;
        }
    }
    assert!(seen > 5);
}
