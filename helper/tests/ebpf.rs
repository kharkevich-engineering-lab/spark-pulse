//! The eBPF probes against a real kernel (#255, #256, #257). Skipped unless
//! `SPARK_PULSE_BPF_TESTS=1`: loading a program needs `CAP_BPF` and
//! `CAP_PERFMON` (run it as root), a kernel with BTF, and the prebuilt objects
//! (`scripts/build-helper-ebpf.sh`). The helper-ebpf CI job runs it that way;
//! the default `cargo test` does not.
//!
//! It proves the objects **load and attach** (the verifier accepts them, the
//! tracepoints exist, the ring buffers open). The kill itself is the owner's
//! to run on a Spark: an OOM that cannot be provoked casually in CI, and not on
//! a node that has frozen before. The RDMA probe is gated on RoCE links and on
//! the kernel's BTF, so a runner without them must say why, not fail.

use spark_pulse_helper::ebpf::ProbeSet;

fn enabled() -> bool {
    std::env::var("SPARK_PULSE_BPF_TESTS").as_deref() == Ok("1")
}

#[cfg(target_os = "linux")]
fn status_of(set: &ProbeSet, capability: &str) -> Result<(), String> {
    set.report()
        .into_iter()
        .find(|(c, _)| *c == capability)
        .unwrap_or_else(|| panic!("{capability} is not reported"))
        .1
}

#[cfg(target_os = "linux")]
#[test]
fn the_oom_probe_loads_and_attaches_on_this_kernel() {
    if !enabled() {
        eprintln!("skipped: SPARK_PULSE_BPF_TESTS is not 1");
        return;
    }
    let set = ProbeSet::host();
    let status = status_of(&set, "ebpf.oom");
    assert!(status.is_ok(), "ebpf.oom unavailable: {:?}", status);
    // Nothing has been killed: the ring answers, empty.
    assert!(set.poll(0, 0).events.is_empty());
}

#[cfg(target_os = "linux")]
#[test]
fn the_reclaim_probe_loads_and_attaches_and_an_idle_node_has_no_stalls() {
    if !enabled() {
        eprintln!("skipped: SPARK_PULSE_BPF_TESTS is not 1");
        return;
    }
    let set = ProbeSet::host();
    let status = status_of(&set, "ebpf.reclaim");
    assert!(status.is_ok(), "ebpf.reclaim unavailable: {:?}", status);
    // The answer is the probe's, with no reason: an idle node is not an
    // unavailable one, and a stall (or none) is whatever the runner did.
    let answer = set.stall_summaries(0).expect("the probe is attached");
    for summary in answer {
        assert!(summary.count > 0 || summary.total_ns > 0);
    }
}

#[cfg(target_os = "linux")]
#[test]
fn the_rdma_probe_attaches_or_says_why_it_is_not_applicable() {
    if !enabled() {
        eprintln!("skipped: SPARK_PULSE_BPF_TESTS is not 1");
        return;
    }
    let set = ProbeSet::host();
    match status_of(&set, "ebpf.rdma") {
        Ok(()) => {}
        // A runner has no RoCE links: loaded nothing, and said so.
        Err(reason) if reason.starts_with("not applicable:") => {}
        // A kernel without the symbol: said so, by name.
        Err(reason) if reason.contains("not found in kernel BTF") => {}
        Err(reason) => panic!("ebpf.rdma unavailable for an unexpected reason: {reason}"),
    }
}

#[cfg(not(target_os = "linux"))]
#[test]
fn ebpf_is_linux_only() {
    let _ = enabled();
    let set = ProbeSet::host();
    assert!(set.report().iter().all(|(_, status)| status.is_err()));
}
