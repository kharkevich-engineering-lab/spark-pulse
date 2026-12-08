//! The aya loader: the one place the helper talks to the kernel's BPF.
//!
//! The BPF programs are written in Rust (`helper/ebpf/`), compiled by CI to a
//! CO-RE object and embedded here. A build with no object (a developer's
//! `cargo test`) embeds an empty file and every probe then reports why it is
//! unavailable instead of failing to build. Nothing is compiled on a node.

use super::{Loader, RingSource};
use aya::maps::{MapData, RingBuf};
use aya::programs::TracePoint;
use aya::Ebpf;

/// The OOM programs, from `build.rs` (empty when none was built).
static OOM_OBJECT: &[u8] = aya::include_bytes_aligned!(concat!(env!("OUT_DIR"), "/oom.bpf.o"));

pub struct AyaLoader;

impl Loader for AyaLoader {
    fn load_oom(&self) -> Result<Box<dyn RingSource>, String> {
        if OOM_OBJECT.is_empty() {
            return Err(
                "this helper was built without its BPF object (helper/ebpf/prebuilt/oom.bpf.o)"
                    .to_string(),
            );
        }
        let mut ebpf =
            Ebpf::load(OOM_OBJECT).map_err(|e| format!("loading the BPF object: {e}"))?;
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
        let map = ebpf
            .take_map("EVENTS")
            .ok_or("the BPF object has no EVENTS ring buffer")?;
        let ring =
            RingBuf::try_from(map).map_err(|e| format!("EVENTS is not a ring buffer: {e}"))?;
        Ok(Box::new(AyaRing { ring, _ebpf: ebpf }))
    }
}

/// A ring buffer and the loaded object that keeps its program attached.
struct AyaRing {
    ring: RingBuf<MapData>,
    _ebpf: Ebpf,
}

impl RingSource for AyaRing {
    fn next_record(&mut self) -> Option<Vec<u8>> {
        self.ring.next().map(|item| item.to_vec())
    }
}
