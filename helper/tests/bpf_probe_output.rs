//! The output of `helper/examples/bpf_probe.sh` (#246) parsed into a struct
//! whose fields are the columns of `docs/research/ebpf-kernel-matrix.md`, so
//! the script and the table cannot drift apart. The sample is a committed
//! shape (values from the 6.17 Spark measurements in the issue, `os`,
//! `btf_vmlinux_bytes` and `memlock_ulimit` illustrative), not a measurement.
//! The sample is also checked against the script's own `emit` lines.

use std::collections::BTreeMap;

const SAMPLE: &str = include_str!("fixtures/bpf_probe_sample.txt");
const SCRIPT: &str = include_str!("../examples/bpf_probe.sh");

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
    bpftool: String,
    bpf_features: String,
}

fn parse(text: &str) -> Result<Row, String> {
    let mut map: BTreeMap<String, String> = BTreeMap::new();
    for line in text.lines().filter(|l| !l.trim().is_empty()) {
        let (k, v) = line
            .split_once('=')
            .ok_or_else(|| format!("not key=value: {line}"))?;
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
    let bpftool = take("bpftool")?;
    let bpf_features = take("bpf_features")?;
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
        bpftool,
        bpf_features,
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
    assert_eq!(row.memlock_ulimit, "8192");
    assert_eq!(row.cgroup, "unified");
    assert_eq!(row.tracepoints.len(), 7);
    assert_eq!(row.tracepoints["oom_mark_victim"], "present");
    assert_eq!(row.symbols.len(), 5);
    assert_eq!(row.symbols["ib_umem_get"], "present");
    assert_eq!(row.bpftool, "absent");
    assert_eq!(row.bpf_features, "unknown");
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

/// Every key the script can print is in the sample, and the other way round,
/// so renaming one without the other fails here.
#[test]
fn the_sample_and_the_script_name_the_same_keys() {
    let sample: Vec<&str> = SAMPLE
        .lines()
        .filter_map(|l| l.split_once('=').map(|(k, _)| k))
        .collect();
    // Literal `emit key ...` lines.
    let mut from_script: Vec<String> = SCRIPT
        .lines()
        .filter_map(|l| {
            let l = l.trim_start();
            let rest = l.strip_prefix("emit ")?;
            let key = rest.split_whitespace().next()?;
            (!key.contains('$') && !key.contains('"')).then(|| key.to_string())
        })
        .collect();
    // `emit "tp_..."`, `emit "sym_..."` and the config loop.
    for line in SCRIPT.lines() {
        let l = line.trim_start();
        if let Some(rest) = l.strip_prefix("emit \"") {
            let key = rest.split('"').next().unwrap();
            if key.starts_with("tp_") || key.starts_with("sym_") {
                from_script.push(key.to_string());
            }
        }
    }
    let options = SCRIPT
        .split("for opt in")
        .nth(1)
        .and_then(|s| s.split("; do").next())
        .expect("the config loop");
    for opt in options.replace('\\', " ").split_whitespace() {
        from_script.push(format!("config_{}", opt.to_lowercase()));
    }
    from_script.sort();
    from_script.dedup();
    let mut sample_sorted: Vec<String> = sample.iter().map(|s| s.to_string()).collect();
    sample_sorted.sort();
    assert_eq!(sample_sorted, from_script);
}
