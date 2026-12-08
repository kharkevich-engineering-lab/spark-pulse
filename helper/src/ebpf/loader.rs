//! The aya loader: the one place the helper talks to the kernel's BPF.
//!
//! The BPF programs are written in Rust (`helper/ebpf/`), compiled by CI to a
//! CO-RE object and embedded here. A build with no object (a developer's
//! `cargo test`) embeds an empty file and every probe then reports why it is
//! unavailable instead of failing to build. Nothing is compiled on a node.

use super::btf::VictimOffsets;
use super::{Loader, RingSource};
use aya::maps::{MapData, RingBuf};
use aya::programs::{RawTracePoint, TracePoint};
use aya::{Ebpf, EbpfLoader};
use std::os::fd::{AsRawFd, RawFd};

/// The OOM programs, from `build.rs` (empty when none was built).
static OOM_OBJECT: &[u8] = aya::include_bytes_aligned!(concat!(env!("OUT_DIR"), "/oom.bpf.o"));

pub struct AyaLoader;

impl Loader for AyaLoader {
    fn load_oom(&self, offsets: Option<&VictimOffsets>) -> Result<Box<dyn RingSource>, String> {
        if OOM_OBJECT.is_empty() {
            return Err(
                "this helper was built without its BPF object (helper/ebpf/prebuilt/oom.bpf.o)"
                    .to_string(),
            );
        }
        let mut loader = EbpfLoader::new();
        if let Some(o) = offsets {
            loader
                .set_global("HAVE_OFFSETS", &1u32, true)
                .set_global("TASK_PID", &o.task_pid, true)
                .set_global("TASK_TGID", &o.task_tgid, true)
                .set_global("TASK_CGROUPS", &o.task_cgroups, true)
                .set_global("CSS_SET_DFL_CGRP", &o.css_set_dfl_cgrp, true)
                .set_global("CGROUP_KN", &o.cgroup_kn, true)
                .set_global("KN_ID", &o.kn_id, true);
        }
        let mut ebpf = loader
            .load(OOM_OBJECT)
            .map_err(|e| format!("loading the BPF object: {e}"))?;
        let program: &mut TracePoint = ebpf
            .program_mut("mark_victim")
            .ok_or("the BPF object has no mark_victim program")?
            .try_into()
            .map_err(|e| format!("mark_victim is not a tracepoint program: {e}"))?;
        program
            .load()
            .map_err(|e| format!("loading mark_victim: {e}"))?;
        program
            .attach("oom", "mark_victim")
            .map_err(|e| format!("attaching oom:mark_victim: {e}"))?;
        // The victim's own cgroup is an addition to the probe: if the kernel
        // refuses the raw tracepoint, the formatted record is still delivered
        // and attributed through /proc.
        let victim_walk = match offsets {
            Some(_) => {
                match attach_victim_walk(&mut ebpf) {
                    Ok(()) => true,
                    Err(e) => {
                        eprintln!("spark-pulse-helper: ebpf.oom: no victim cgroup walk ({e}); using /proc");
                        false
                    }
                }
            }
            None => false,
        };
        let map = ebpf
            .take_map("EVENTS")
            .ok_or("the BPF object has no EVENTS ring buffer")?;
        let ring =
            RingBuf::try_from(map).map_err(|e| format!("EVENTS is not a ring buffer: {e}"))?;
        Ok(Box::new(AyaRing {
            ring,
            victim_walk,
            _ebpf: ebpf,
        }))
    }
}

fn attach_victim_walk(ebpf: &mut Ebpf) -> Result<(), String> {
    let program: &mut RawTracePoint = ebpf
        .program_mut("mark_victim_task")
        .ok_or("the BPF object has no mark_victim_task program")?
        .try_into()
        .map_err(|e| format!("mark_victim_task is not a raw tracepoint program: {e}"))?;
    program.load().map_err(|e| format!("loading: {e}"))?;
    program
        .attach("mark_victim")
        .map_err(|e| format!("attaching: {e}"))?;
    Ok(())
}

/// A ring buffer and the loaded object that keeps its programs attached.
struct AyaRing {
    ring: RingBuf<MapData>,
    victim_walk: bool,
    _ebpf: Ebpf,
}

impl RingSource for AyaRing {
    fn next_record(&mut self) -> Option<Vec<u8>> {
        self.ring.next().map(|item| item.to_vec())
    }

    fn raw_fd(&self) -> Option<RawFd> {
        Some(self.ring.as_raw_fd())
    }

    fn victim_walk(&self) -> bool {
        self.victim_walk
    }
}
