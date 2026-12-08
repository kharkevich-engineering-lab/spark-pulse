//! The aya loader: the one place the helper talks to the kernel's BPF.
//!
//! The BPF programs are written in Rust (`helper/ebpf/`), compiled by CI to a
//! CO-RE object and embedded here. A build with no object (a developer's
//! `cargo test`) embeds an empty file and every probe then reports why it is
//! unavailable instead of failing to build. Nothing is compiled on a node.

use super::btf::VictimOffsets;
use super::rdma::Target;
use super::reclaim::{HistCell, Plan, StallSource};
use super::{Loader, RingSource};
use aya::maps::{Array, MapData, PerCpuHashMap, RingBuf};
use aya::programs::{KProbe, RawTracePoint, TracePoint};
use aya::{Ebpf, EbpfLoader};
use spark_pulse_ebpf_common as common;
use std::os::fd::{AsRawFd, RawFd};

/// The OOM programs, from `build.rs` (empty when none was built).
static OOM_OBJECT: &[u8] = aya::include_bytes_aligned!(concat!(env!("OUT_DIR"), "/oom.bpf.o"));

/// The reclaim and compaction programs (empty when none was built).
static RECLAIM_OBJECT: &[u8] =
    aya::include_bytes_aligned!(concat!(env!("OUT_DIR"), "/reclaim.bpf.o"));

/// The RDMA registration programs (empty when none was built).
static RDMA_OBJECT: &[u8] = aya::include_bytes_aligned!(concat!(env!("OUT_DIR"), "/rdma.bpf.o"));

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

    fn load_reclaim(&self, plan: &Plan) -> Result<Box<dyn StallSource>, String> {
        if RECLAIM_OBJECT.is_empty() {
            return Err(
                "this helper was built without its BPF object (helper/ebpf/prebuilt/reclaim.bpf.o)"
                    .to_string(),
            );
        }
        let mut ebpf = EbpfLoader::new()
            .set_global("ORDER_OFFSET_RECLAIM", &plan.reclaim_order_offset, true)
            .set_global("ORDER_OFFSET_COMPACT", &plan.compact_order_offset, true)
            .set_global("TASK_FLAGS_OFFSET", &plan.task_flags_offset, true)
            .load(RECLAIM_OBJECT)
            .map_err(|e| format!("loading the BPF object: {e}"))?;
        let (category, begin) = super::reclaim::RECLAIM_BEGIN;
        load_tracepoint(&mut ebpf, "reclaim_begin", category, begin)?;
        let (category, end) = super::reclaim::RECLAIM_END;
        load_tracepoint(&mut ebpf, "reclaim_end", category, end)?;
        // Compaction counts only a thread that came in through
        // `try_to_compact_pages`, so that tracepoint is attached first and
        // always (the order is read as 0 where its offset is unknown). If it, or
        // either of the pair, cannot be attached, compaction is reported
        // unavailable with the reason and nothing is left half-measuring: a
        // measured zero would be a lie.
        let mut compaction = plan.compaction.clone();
        if compaction.is_ok() {
            let (category, order) = super::reclaim::COMPACTION_ORDER;
            let (_, begin) = super::reclaim::COMPACTION_BEGIN;
            let (_, end) = super::reclaim::COMPACTION_END;
            compaction = load_tracepoint(&mut ebpf, "compaction_order", category, order)
                .and_then(|()| load_tracepoint(&mut ebpf, "compaction_begin", category, begin))
                .and_then(|()| load_tracepoint(&mut ebpf, "compaction_end", category, end))
                .map_err(|e| format!("compaction stalls are not measured: {e}"));
        }
        if let Err(reason) = &compaction {
            eprintln!("spark-pulse-helper: ebpf.reclaim: {reason}");
        }
        let mut config: Array<MapData, u64> = Array::try_from(
            ebpf.take_map("CONFIG")
                .ok_or("the BPF object has no CONFIG map")?,
        )
        .map_err(|e| format!("CONFIG is not an array: {e}"))?;
        config
            .set(0, plan.threshold_ns, 0)
            .map_err(|e| format!("setting the stall threshold: {e}"))?;
        let hist: PerCpuHashMap<MapData, [u8; common::STALL_KEY_LEN], u64> =
            PerCpuHashMap::try_from(
                ebpf.take_map("HIST")
                    .ok_or("the BPF object has no HIST map")?,
            )
            .map_err(|e| format!("HIST is not a per-CPU hash map: {e}"))?;
        let ring = RingBuf::try_from(
            ebpf.take_map("EVENTS")
                .ok_or("the BPF object has no EVENTS ring buffer")?,
        )
        .map_err(|e| format!("EVENTS is not a ring buffer: {e}"))?;
        Ok(Box::new(AyaStalls {
            ring,
            hist,
            config,
            compaction,
            _ebpf: ebpf,
        }))
    }

    fn load_rdma(&self, targets: &[Target]) -> Result<Box<dyn RingSource>, String> {
        if RDMA_OBJECT.is_empty() {
            return Err(
                "this helper was built without its BPF object (helper/ebpf/prebuilt/rdma.bpf.o)"
                    .to_string(),
            );
        }
        let mut ebpf = EbpfLoader::new()
            .load(RDMA_OBJECT)
            .map_err(|e| format!("loading the BPF object: {e}"))?;
        let mut attached = 0;
        for target in targets {
            match attach_kprobe_pair(&mut ebpf, target) {
                Ok(()) => attached += 1,
                // The one every kernel with RDMA has fails the probe; an
                // optional driver function that will not attach is an addition
                // that is left off.
                Err(e) if target.required => return Err(e),
                Err(e) => eprintln!(
                    "spark-pulse-helper: ebpf.rdma: {} is left off ({e})",
                    target.function
                ),
            }
        }
        if attached == 0 {
            return Err("no registration function could be attached".to_string());
        }
        let ring = RingBuf::try_from(
            ebpf.take_map("EVENTS")
                .ok_or("the BPF object has no EVENTS ring buffer")?,
        )
        .map_err(|e| format!("EVENTS is not a ring buffer: {e}"))?;
        Ok(Box::new(AyaRing {
            ring,
            victim_walk: false,
            _ebpf: ebpf,
        }))
    }
}

fn load_tracepoint(
    ebpf: &mut Ebpf,
    program: &str,
    category: &str,
    name: &str,
) -> Result<(), String> {
    let program: &mut TracePoint = ebpf
        .program_mut(program)
        .ok_or_else(|| format!("the BPF object has no {program} program"))?
        .try_into()
        .map_err(|e| format!("{program} is not a tracepoint program: {e}"))?;
    program
        .load()
        .map_err(|e| format!("loading {category}:{name}: {e}"))?;
    program
        .attach(category, name)
        .map_err(|e| format!("attaching {category}:{name}: {e}"))?;
    Ok(())
}

/// An entry kprobe and a kretprobe on one function.
fn attach_kprobe_pair(ebpf: &mut Ebpf, target: &Target) -> Result<(), String> {
    for program in [target.enter, target.exit] {
        let probe: &mut KProbe = ebpf
            .program_mut(program)
            .ok_or_else(|| format!("the BPF object has no {program} program"))?
            .try_into()
            .map_err(|e| format!("{program} is not a kprobe program: {e}"))?;
        probe
            .load()
            .map_err(|e| format!("loading {program}: {e}"))?;
        probe
            .attach(target.function, 0)
            .map_err(|e| format!("attaching {program} to {}: {e}", target.function))?;
    }
    Ok(())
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

/// The stall programs' ring, histogram and threshold, and the loaded object
/// that keeps them attached.
struct AyaStalls {
    ring: RingBuf<MapData>,
    hist: PerCpuHashMap<MapData, [u8; common::STALL_KEY_LEN], u64>,
    config: Array<MapData, u64>,
    compaction: Result<(), String>,
    _ebpf: Ebpf,
}

impl RingSource for AyaStalls {
    fn next_record(&mut self) -> Option<Vec<u8>> {
        self.ring.next().map(|item| item.to_vec())
    }

    fn raw_fd(&self) -> Option<RawFd> {
        Some(self.ring.as_raw_fd())
    }
}

impl StallSource for AyaStalls {
    fn compaction_status(&self) -> Result<(), String> {
        self.compaction.clone()
    }

    fn set_threshold_ns(&mut self, ns: u64) -> Result<(), String> {
        self.config
            .set(0, ns, 0)
            .map_err(|e| format!("setting the stall threshold: {e}"))
    }

    /// Read every cell (summed over the CPUs) and delete it. A stall added
    /// between the read and the delete of its cell is lost: the histogram is a
    /// rate, not a ledger.
    fn take_histograms(&mut self) -> Vec<HistCell> {
        let keys: Vec<[u8; common::STALL_KEY_LEN]> =
            self.hist.keys().filter_map(Result::ok).collect();
        let mut cells = Vec::with_capacity(keys.len());
        for bytes in keys {
            let key = common::StallKey::from_bytes(bytes);
            if let Ok(values) = self.hist.get(&bytes, 0) {
                let value = values.iter().fold(0u64, |acc, v| acc.saturating_add(*v));
                cells.push(HistCell {
                    cgroup_id: key.cgroup_id,
                    kind: key.kind,
                    bucket: key.bucket,
                    value,
                });
            }
            let _ = self.hist.remove(&bytes);
        }
        cells
    }
}
