//! The eBPF probes against a real kernel (#255). Skipped unless
//! `SPARK_PULSE_BPF_TESTS=1`: loading a program needs `CAP_BPF` and
//! `CAP_PERFMON` (run it as root), a kernel with BTF, and the prebuilt object
//! (`scripts/build-helper-ebpf.sh`). The helper-ebpf CI job runs it that way;
//! the default `cargo test` does not.
//!
//! It proves the object **loads and attaches** (the verifier accepts it, the
//! tracepoint exists, the ring buffer opens). The kill itself is the owner's
//! to run on a Spark: an OOM that cannot be provoked casually in CI, and not on
//! a node that has frozen before.

use spark_pulse_helper::ebpf::ProbeSet;

fn enabled() -> bool {
    std::env::var("SPARK_PULSE_BPF_TESTS").as_deref() == Ok("1")
}

#[cfg(target_os = "linux")]
#[test]
fn the_oom_probe_loads_and_attaches_on_this_kernel() {
    if !enabled() {
        eprintln!("skipped: SPARK_PULSE_BPF_TESTS is not 1");
        return;
    }
    let set = ProbeSet::host();
    let report = set.report();
    let (capability, status) = &report[0];
    assert_eq!(*capability, "ebpf.oom");
    assert!(status.is_ok(), "ebpf.oom unavailable: {:?}", status);
    // Nothing has been killed: the ring answers, empty.
    assert!(set.poll(0, 0).events.is_empty());
}

#[cfg(not(target_os = "linux"))]
#[test]
fn ebpf_is_linux_only() {
    let _ = enabled();
    let set = ProbeSet::host();
    assert!(set.report()[0].1.is_err());
}
