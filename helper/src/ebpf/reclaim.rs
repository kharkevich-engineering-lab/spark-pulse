//! Direct reclaim and compaction stalls: `vmscan` and `compaction` tracepoints
//! (#256).
//!
//! The programs (`helper/ebpf/src/reclaim.rs`) pair each task's `begin` with its
//! `end` and add the stall to a **per-cgroup histogram kept in the kernel**; no
//! stall is streamed. This side does two things with that:
//!
//! * every [`READ_EVERY`] it reads and clears the histogram, resolves each
//!   cgroup to its container, and keeps the result for [`WINDOW`] in
//!   [`StallShared`], which `ReadStallSummaries` answers from without touching
//!   the drain thread;
//! * a **single** stall at or above `memory.stall_event_ms` arrives as one ring
//!   buffer record and becomes a `mem.reclaim_stall` host event.
//!
//! Only histogram buckets and totals are reported: both are exact, and no
//! percentile is claimed (the same rule the engine metrics keep).

use super::cgroup::Resolver;
use super::oom::Clock;
use super::{DrainCtx, Handle, Loader, Probe, ProbeEnv, RingSource};
use crate::proto::{HostEvent, StallSummary};
use spark_pulse_ebpf_common as common;
use std::collections::{BTreeMap, VecDeque};
use std::os::fd::RawFd;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

pub const NAME: &str = "ebpf.reclaim";
pub const KIND: &str = "mem.reclaim_stall";
/// A warning: the node was slow, nothing was lost.
pub const SEVERITY: u32 = 2;
/// How often the kernel's histogram is read and cleared.
pub const READ_EVERY: Duration = Duration::from_secs(5);
/// How much history `ReadStallSummaries` covers.
pub const WINDOW: Duration = Duration::from_secs(60);
/// The default single-stall event threshold, `memory.stall_event_ms`.
pub const DEFAULT_THRESHOLD_MS: u32 = 500;
/// Records one pass reads at most.
pub const MAX_PER_PASS: usize = 256;
pub const KIND_RECLAIM: &str = "reclaim";
pub const KIND_COMPACTION: &str = "compaction";

/// The tracepoints the program attaches to, as `(category, name)`.
pub const RECLAIM_BEGIN: (&str, &str) = ("vmscan", "mm_vmscan_direct_reclaim_begin");
pub const RECLAIM_END: (&str, &str) = ("vmscan", "mm_vmscan_direct_reclaim_end");
pub const COMPACTION_BEGIN: (&str, &str) = ("compaction", "mm_compaction_begin");
pub const COMPACTION_END: (&str, &str) = ("compaction", "mm_compaction_end");
pub const COMPACTION_ORDER: (&str, &str) = ("compaction", "mm_compaction_try_to_compact_pages");

/// What the loader needs to know of the running kernel.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Plan {
    /// Where `order` is in the direct-reclaim `begin` record (0: not known).
    pub reclaim_order_offset: u32,
    /// Whether compaction stalls can be measured here: its three tracepoints
    /// (`begin`, `end` and `try_to_compact_pages`, which tells a direct
    /// compaction from kcompactd's) all exist. `Err` carries what is missing; a
    /// kernel without them still gets the reclaim half.
    pub compaction: Result<(), String>,
    /// Where `order` is in `mm_compaction_try_to_compact_pages`'s record
    /// (0: not known; the program then reads the order as 0).
    pub compact_order_offset: u32,
    /// The initial single-stall threshold.
    pub threshold_ns: u64,
    /// Where `task_struct.flags` is in the running kernel's BTF, so the program
    /// can leave kernel threads (kcompactd, khugepaged, and whatever writes
    /// `compact_memory`) out of the stalls. 0: not known, nothing is filtered by
    /// it (compaction still needs the direct entry on the same thread).
    pub task_flags_offset: u32,
}

/// One cell of the kernel's histogram, summed over CPUs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HistCell {
    pub cgroup_id: u64,
    pub kind: u32,
    /// A bucket (a count) or [`common::BUCKET_TOTAL_NS`] (nanoseconds).
    pub bucket: u32,
    pub value: u64,
}

/// The stall program's ring buffer and histogram. [`RingSource`] reads the
/// single-stall records.
pub trait StallSource: RingSource {
    /// Change the single-stall threshold now.
    fn set_threshold_ns(&mut self, ns: u64) -> Result<(), String>;
    /// Read and clear the histogram.
    fn take_histograms(&mut self) -> Vec<HistCell>;
    /// Whether compaction stalls are being measured: `Err` says why not (a
    /// tracepoint that would not attach), and the answer is then reclaim only,
    /// never a compaction zero.
    fn compaction_status(&self) -> Result<(), String> {
        Ok(())
    }
}

/// The offset of `field` in a tracepoint `format` text, for an `int`-sized one.
pub fn field_offset(format: &str, field: &str) -> Option<u32> {
    format.lines().find_map(|line| {
        let rest = line.trim().strip_prefix("field:")?;
        let mut parts = rest.split(';').map(str::trim);
        let decl = parts.next()?;
        let name = decl.split_whitespace().last()?;
        if name != field {
            return None;
        }
        parts
            .find_map(|p| p.strip_prefix("offset:"))
            .and_then(|v| v.trim().parse::<u32>().ok())
    })
}

/// Which tracepoints this kernel has, and where `order` is: the `Plan`, or why
/// the probe cannot run.
pub fn plan(env: &ProbeEnv, threshold_ms: u32) -> Result<Plan, String> {
    env.require_ebpf()?;
    let begin = env.tracepoint_format(RECLAIM_BEGIN.0, RECLAIM_BEGIN.1)?;
    env.tracepoint_format(RECLAIM_END.0, RECLAIM_END.1)?;
    let missing: Vec<&str> = [COMPACTION_BEGIN, COMPACTION_END, COMPACTION_ORDER]
        .iter()
        .filter(|(category, name)| env.tracepoint_format(category, name).is_err())
        .map(|(_, name)| *name)
        .collect();
    let compaction = if missing.is_empty() {
        Ok(())
    } else {
        Err(format!(
            "compaction stalls are not measured: {} not found in this kernel's tracefs",
            missing.join(", ")
        ))
    };
    let compact_order_offset = if compaction.is_ok() {
        env.tracepoint_format(COMPACTION_ORDER.0, COMPACTION_ORDER.1)
            .ok()
            .and_then(|f| field_offset(&f, "order"))
            .unwrap_or(0)
    } else {
        0
    };
    let task_flags_offset = std::fs::read(&env.btf)
        .ok()
        .and_then(|btf| super::btf::member_offsets(&btf, &[("task_struct", "flags")]).ok())
        .and_then(|found| {
            found
                .get(&("task_struct".to_string(), "flags".to_string()))
                .copied()
        })
        .unwrap_or(0);
    Ok(Plan {
        task_flags_offset,
        reclaim_order_offset: field_offset(&begin, "order").unwrap_or(0),
        compaction,
        compact_order_offset,
        threshold_ns: u64::from(threshold_ms) * 1_000_000,
    })
}

/// One kind in one container (or the host) over the window.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Summary {
    /// Empty for a cgroup that is no container's (the host's own).
    pub container_id: String,
    pub kind: &'static str,
    pub count: u64,
    pub total_ns: u64,
    pub buckets: Vec<u64>,
}

impl Summary {
    fn empty(container_id: &str, kind: &'static str) -> Summary {
        Summary {
            container_id: container_id.to_string(),
            kind,
            count: 0,
            total_ns: 0,
            buckets: vec![0; common::STALL_BUCKETS as usize],
        }
    }

    pub fn to_proto(&self) -> StallSummary {
        StallSummary {
            container_id: self.container_id.clone(),
            kind: self.kind.to_string(),
            count: self.count,
            total_ns: self.total_ns,
            buckets: self.buckets.clone(),
        }
    }
}

fn kind_name(kind: u32) -> Option<&'static str> {
    match kind {
        common::STALL_RECLAIM => Some(KIND_RECLAIM),
        common::STALL_COMPACTION => Some(KIND_COMPACTION),
        _ => None,
    }
}

/// Group the kernel's cells by container and kind. A cell for a bucket past the
/// last, or for a kind this side does not know, is dropped rather than guessed
/// at. A cgroup that is not a container's is reported under the empty id.
pub fn fold_cells(
    cells: &[HistCell],
    container_of: &mut dyn FnMut(u64) -> Option<String>,
) -> Vec<Summary> {
    let mut by: BTreeMap<(String, &'static str), Summary> = BTreeMap::new();
    for cell in cells {
        let Some(kind) = kind_name(cell.kind) else {
            continue;
        };
        let container = container_of(cell.cgroup_id).unwrap_or_default();
        let entry = by
            .entry((container.clone(), kind))
            .or_insert_with(|| Summary::empty(&container, kind));
        if cell.bucket == common::BUCKET_TOTAL_NS {
            entry.total_ns = entry.total_ns.saturating_add(cell.value);
        } else if cell.bucket < common::STALL_BUCKETS {
            let slot = &mut entry.buckets[cell.bucket as usize];
            *slot = slot.saturating_add(cell.value);
            entry.count = entry.count.saturating_add(cell.value);
        }
    }
    by.into_values()
        .filter(|s| s.count > 0 || s.total_ns > 0)
        .collect()
}

/// What `ReadStallSummaries` answers from: the helper's threshold request and
/// the last [`WINDOW`] of summaries. Shared between the drain thread (which
/// fills it) and the request path (which reads it) and never held across a
/// drain.
pub struct StallShared {
    threshold_ms: AtomicU32,
    windows: Mutex<VecDeque<(Instant, Vec<Summary>)>>,
    /// Why compaction is not measured, when it is not.
    compaction_unavailable: Mutex<Option<String>>,
    /// Set after [`DEGRADED_AFTER`] failed threshold writes in a row.
    degraded: Mutex<Option<String>>,
}

impl StallShared {
    pub fn new() -> Arc<StallShared> {
        Arc::new(StallShared {
            threshold_ms: AtomicU32::new(DEFAULT_THRESHOLD_MS),
            windows: Mutex::new(VecDeque::new()),
            compaction_unavailable: Mutex::new(None),
            degraded: Mutex::new(None),
        })
    }

    pub fn set_compaction_unavailable(&self, reason: Option<String>) {
        if let Ok(mut r) = self.compaction_unavailable.lock() {
            *r = reason;
        }
    }

    pub fn compaction_unavailable(&self) -> Option<String> {
        self.compaction_unavailable
            .lock()
            .ok()
            .and_then(|r| r.clone())
    }

    pub fn set_degraded(&self, reason: Option<String>) {
        if let Ok(mut r) = self.degraded.lock() {
            *r = reason;
        }
    }

    pub fn degraded(&self) -> Option<String> {
        self.degraded.lock().ok().and_then(|r| r.clone())
    }

    pub fn threshold_ms(&self) -> u32 {
        self.threshold_ms.load(Ordering::SeqCst)
    }

    /// Ask for a new single-stall threshold; 0 leaves the current one.
    pub fn request_threshold_ms(&self, ms: u32) {
        if ms != 0 {
            self.threshold_ms.store(ms, Ordering::SeqCst);
        }
    }

    pub fn push(&self, at: Instant, summaries: Vec<Summary>) {
        if let Ok(mut windows) = self.windows.lock() {
            windows.push_back((at, summaries));
            while windows
                .front()
                .is_some_and(|(t, _)| at.saturating_duration_since(*t) > WINDOW)
            {
                windows.pop_front();
            }
        }
    }

    /// The last [`WINDOW`], merged. Empty (not zero-filled) when nothing stalled.
    pub fn summaries(&self, now: Instant) -> Vec<Summary> {
        let Ok(windows) = self.windows.lock() else {
            return Vec::new();
        };
        let mut merged: BTreeMap<(String, &'static str), Summary> = BTreeMap::new();
        for (at, summaries) in windows.iter() {
            if now.saturating_duration_since(*at) > WINDOW {
                continue;
            }
            for s in summaries {
                let entry = merged
                    .entry((s.container_id.clone(), s.kind))
                    .or_insert_with(|| Summary::empty(&s.container_id, s.kind));
                entry.count = entry.count.saturating_add(s.count);
                entry.total_ns = entry.total_ns.saturating_add(s.total_ns);
                for (slot, b) in entry.buckets.iter_mut().zip(&s.buckets) {
                    *slot = slot.saturating_add(*b);
                }
            }
        }
        merged.into_values().collect()
    }
}

/// One single-stall record, decoded.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StallEvent {
    pub kind: &'static str,
    pub order: u32,
    pub ktime_ns: u64,
    pub duration_ns: u64,
    pub tgid: u32,
    pub tid: u32,
    pub cgroup_id: u64,
}

fn le(bytes: &[u8]) -> u64 {
    bytes
        .iter()
        .take(8)
        .rev()
        .fold(0u64, |acc, b| (acc << 8) | u64::from(*b))
}

/// A ring buffer record's bytes, at the offsets `spark_pulse_ebpf_common` gives.
pub fn parse_record(bytes: &[u8]) -> Result<StallEvent, String> {
    if bytes.len() < common::STALL_RECORD_LEN {
        return Err(format!(
            "short stall record: {} bytes, wanted {}",
            bytes.len(),
            common::STALL_RECORD_LEN
        ));
    }
    let word = |off: usize, len: usize| le(&bytes[off..off + len]);
    let kind = word(common::STALL_OFF_KIND, 4) as u32;
    Ok(StallEvent {
        kind: kind_name(kind).ok_or_else(|| format!("stall record of unknown kind {kind}"))?,
        order: word(common::STALL_OFF_ORDER, 4) as u32,
        ktime_ns: word(common::STALL_OFF_KTIME, 8),
        duration_ns: word(common::STALL_OFF_DURATION, 8),
        tgid: word(common::STALL_OFF_TGID, 4) as u32,
        tid: word(common::STALL_OFF_TID, 4) as u32,
        cgroup_id: word(common::STALL_OFF_CGROUP, 8),
    })
}

/// One stall as a host event.
pub fn to_event(stall: &StallEvent, resolver: &mut Resolver, clock: Clock) -> HostEvent {
    let comm = std::fs::read_to_string(format!("/proc/{}/comm", stall.tid))
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    let container = resolver.of_cgroup_id(stall.cgroup_id, clock.now);
    let mut detail = BTreeMap::new();
    detail.insert("kind".to_string(), stall.kind.to_string());
    detail.insert(
        "duration_ms".to_string(),
        (stall.duration_ns / 1_000_000).to_string(),
    );
    if stall.kind == KIND_COMPACTION {
        detail.insert("order".to_string(), stall.order.to_string());
    }
    let age_ms = clock.mono_ns.saturating_sub(stall.ktime_ns) / 1_000_000;
    HostEvent {
        time_unix_ms: clock.wall_ms - age_ms as i64,
        source: "helper".to_string(),
        kind: KIND.to_string(),
        severity: SEVERITY,
        pid: stall.tgid,
        comm,
        container_id: container.unwrap_or_default(),
        cgroup_id: stall.cgroup_id,
        detail: detail.into_iter().collect(),
        seq: 0,
    }
}

/// The probe. It holds the state `ReadStallSummaries` reads, because that is
/// shared with the request path and the probe set owns neither.
pub struct ReclaimProbe {
    pub shared: Arc<StallShared>,
}

impl Probe for ReclaimProbe {
    fn stall_state(&self) -> Option<Arc<StallShared>> {
        Some(Arc::clone(&self.shared))
    }

    fn name(&self) -> &'static str {
        NAME
    }

    fn capability(&self) -> &'static str {
        NAME
    }

    fn attach(&self, env: &ProbeEnv, loader: &dyn Loader) -> Result<Box<dyn Handle>, String> {
        let threshold = self.shared.threshold_ms();
        let plan = plan(env, threshold)?;
        let source = loader.load_reclaim(&plan)?;
        self.shared.set_compaction_unavailable(
            plan.compaction
                .clone()
                .and(source.compaction_status())
                .err(),
        );
        self.shared.set_degraded(None);
        Ok(Box::new(ReclaimHandle {
            source,
            shared: Arc::clone(&self.shared),
            applied_ms: threshold,
            last_read: None,
            failures: 0,
            last_logged: None,
            muted_until: None,
        }))
    }
}

struct ReclaimHandle {
    source: Box<dyn StallSource>,
    shared: Arc<StallShared>,
    applied_ms: u32,
    last_read: Option<Instant>,
    /// Threshold writes that failed in a row.
    failures: u32,
    last_logged: Option<Instant>,
    /// While set and in the future, ring records are read and dropped: the
    /// flood guard shed the event path, the histogram carries on.
    muted_until: Option<Instant>,
}

/// Failed threshold writes in a row after which the probe is reported degraded.
pub const DEGRADED_AFTER: u32 = 5;
/// The most often a failed threshold write is logged.
pub const LOG_EVERY: Duration = Duration::from_secs(60);

impl Handle for ReclaimHandle {
    fn raw_fd(&self) -> Option<RawFd> {
        self.source.raw_fd()
    }

    fn guards_events_only(&self) -> bool {
        true
    }

    fn mute_events(&mut self, until: Instant) {
        self.muted_until = Some(until);
    }

    fn drain(&mut self, ctx: &mut DrainCtx) -> Vec<HostEvent> {
        let now = ctx.clock.now;
        let wanted = self.shared.threshold_ms();
        if wanted != self.applied_ms {
            match self.source.set_threshold_ns(u64::from(wanted) * 1_000_000) {
                Ok(()) => {
                    self.applied_ms = wanted;
                    self.failures = 0;
                    self.shared.set_degraded(None);
                }
                Err(e) => {
                    self.failures += 1;
                    // Every pass would log it: once a minute is enough.
                    if self
                        .last_logged
                        .map(|at| now.saturating_duration_since(at) >= LOG_EVERY)
                        .unwrap_or(true)
                    {
                        self.last_logged = Some(now);
                        eprintln!("spark-pulse-helper: {NAME}: threshold: {e}");
                    }
                    if self.failures >= DEGRADED_AFTER {
                        self.shared.set_degraded(Some(format!(
                            "the stall threshold could not be applied ({} times in a row): {e}",
                            self.failures
                        )));
                    }
                }
            }
        }
        let due = self
            .last_read
            .map(|at| now.saturating_duration_since(at) >= READ_EVERY)
            .unwrap_or(true);
        if due {
            self.last_read = Some(now);
            let cells = self.source.take_histograms();
            let resolver = &mut *ctx.resolver;
            let summaries = fold_cells(&cells, &mut |id| resolver.of_cgroup_id(id, now));
            self.shared.push(now, summaries);
        }
        let muted = self.muted_until.is_some_and(|until| now < until);
        if !muted {
            self.muted_until = None;
        }
        let mut events = Vec::new();
        for _ in 0..MAX_PER_PASS {
            let Some(bytes) = self.source.next_record() else {
                break;
            };
            if muted {
                continue; // read and dropped: the ring must not back up
            }
            match parse_record(&bytes) {
                Ok(stall) => events.push(to_event(&stall, ctx.resolver, ctx.clock)),
                Err(e) => eprintln!("spark-pulse-helper: {NAME}: {e}"),
            }
        }
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use common::{stall_bucket, stall_duration, StallRecord};
    use std::collections::HashMap;

    const BEGIN_FORMAT: &str = "name: mm_vmscan_direct_reclaim_begin
format:
\tfield:unsigned short common_type;\toffset:0;\tsize:2;\tsigned:0;
\tfield:int common_pid;\toffset:4;\tsize:4;\tsigned:1;

\tfield:int order;\toffset:8;\tsize:4;\tsigned:1;
\tfield:unsigned long gfp_flags;\toffset:16;\tsize:8;\tsigned:0;
";

    #[test]
    fn only_a_direct_entry_on_a_user_task_is_a_compaction_stall() {
        use common::{compaction_counts, is_kernel_thread, PF_KTHREAD};
        // The direct path: a user task that came through try_to_compact_pages.
        assert!(compaction_counts(true, 0));
        // kcompactd, khugepaged and a compact_memory write have no entry.
        assert!(!compaction_counts(false, 0));
        // A kernel thread is excluded even with one.
        assert!(!compaction_counts(true, PF_KTHREAD | 0x40));
        assert!(is_kernel_thread(PF_KTHREAD) && !is_kernel_thread(0x40));
    }

    #[test]
    fn the_programs_entry_rules_hold_over_a_threads_life() {
        // The rules the BPF program applies, over a model of its map: the entry
        // is made (overwritten) by try_to_compact_pages, never for a kernel
        // thread; every zone's begin counts while it stands; nothing removes it
        // at an end, so one direct compaction over three zones is three stalls.
        let mut orders = std::collections::HashSet::new();
        let mut counted = 0;
        let try_to_compact = |orders: &mut std::collections::HashSet<u64>, tid: u64, flags| {
            if !common::is_kernel_thread(flags) {
                orders.insert(tid);
            }
        };
        let zone = |orders: &std::collections::HashSet<u64>, tid: u64, flags| {
            common::compaction_counts(orders.contains(&tid), flags)
        };
        // A stalled allocation: one entry, three zones.
        try_to_compact(&mut orders, 1, 0);
        for _ in 0..3 {
            counted += usize::from(zone(&orders, 1, 0));
        }
        assert_eq!(counted, 3);
        // kcompactd's and a compact_memory write's zones never had an entry.
        assert!(!zone(&orders, 2, 0));
        // A kernel thread is not entered, and not counted if it were.
        try_to_compact(&mut orders, 3, common::PF_KTHREAD);
        assert!(!zone(&orders, 3, common::PF_KTHREAD));
        assert!(!zone(&orders, 3, 0));
        // The next direct compaction on the thread overwrites its entry.
        try_to_compact(&mut orders, 1, 0);
        assert!(zone(&orders, 1, 0) && orders.len() == 1);
    }

    #[test]
    fn a_direct_entry_goes_stale_once_the_compaction_has_been_quiet() {
        use common::{direct_entry_fresh, DIRECT_ENTRY_FRESH_NS};
        let made = 5_000_000_000u64;
        // Zones follow each other: each end refreshes the entry.
        assert!(direct_entry_fresh(made, made + 10_000_000));
        let refreshed = made + 400_000_000;
        assert!(direct_entry_fresh(refreshed, refreshed + 900_000_000));
        // A compaction a second later, by another path, is not that one.
        assert!(!direct_entry_fresh(
            refreshed,
            refreshed + DIRECT_ENTRY_FRESH_NS + 1
        ));
        // A clock step back is never fresh.
        assert!(!direct_entry_fresh(made, made - 1));
    }

    #[test]
    fn a_muted_event_path_drops_the_ring_and_keeps_the_histogram() {
        let shared = StallShared::new();
        let cells = vec![cell(1, common::STALL_RECLAIM, 3, 2)];
        let source = Flood {
            cells,
            records: (0..10)
                .map(|_| record(common::STALL_RECLAIM, 0, 900_000_000))
                .collect(),
        };
        let mut handle = ReclaimHandle {
            source: Box::new(source),
            shared: shared.clone(),
            applied_ms: DEFAULT_THRESHOLD_MS,
            last_read: None,
            failures: 0,
            last_logged: None,
            muted_until: None,
        };
        assert!(handle.guards_events_only());
        let mut resolver = Resolver::new(
            std::path::PathBuf::from("/nonexistent"),
            std::path::PathBuf::from("/nonexistent"),
        );
        let c = clock();
        handle.mute_events(c.now + Duration::from_secs(30));
        let events = handle.drain(&mut DrainCtx {
            resolver: &mut resolver,
            clock: c,
        });
        assert!(events.is_empty(), "a muted path emits nothing");
        // The histogram was still read.
        assert_eq!(shared.summaries(c.now).len(), 1);
        // And the ring was emptied, not left to back up.
        assert!(handle.source.next_record().is_none());
    }

    #[test]
    fn compaction_needs_all_three_tracepoints_and_says_which_is_missing() {
        let s = crate::ebpf::tests::host((1 << 39) | (1 << 38), true, true);
        let tracefs = &s.env.tracefs[0];
        let write = |(category, name): (&str, &str)| {
            let d = tracefs.join("events").join(category).join(name);
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("format"), BEGIN_FORMAT).unwrap();
        };
        write(RECLAIM_BEGIN);
        write(RECLAIM_END);
        write(COMPACTION_BEGIN);
        write(COMPACTION_END);
        // The order tracepoint is the one that tells direct from kcompactd.
        let reason = plan(&s.env, 500).unwrap().compaction.unwrap_err();
        assert!(
            reason.contains("mm_compaction_try_to_compact_pages"),
            "{reason}"
        );
        assert!(reason.contains("not measured"), "{reason}");
        write(COMPACTION_ORDER);
        let all = plan(&s.env, 500).unwrap();
        assert!(all.compaction.is_ok());
        // Its format has no `order` field here: still attached, order read as 0.
        assert_eq!(all.compact_order_offset, 8);
    }

    struct Flood {
        cells: Vec<HistCell>,
        records: Vec<Vec<u8>>,
    }

    impl RingSource for Flood {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            self.records.pop()
        }
    }

    impl StallSource for Flood {
        fn set_threshold_ns(&mut self, _: u64) -> Result<(), String> {
            Ok(())
        }
        fn take_histograms(&mut self) -> Vec<HistCell> {
            std::mem::take(&mut self.cells)
        }
    }

    struct FailingThreshold {
        writes: std::sync::Arc<std::sync::atomic::AtomicU32>,
    }

    impl RingSource for FailingThreshold {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            None
        }
    }

    impl StallSource for FailingThreshold {
        fn set_threshold_ns(&mut self, _: u64) -> Result<(), String> {
            self.writes
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Err("map write refused".to_string())
        }
        fn take_histograms(&mut self) -> Vec<HistCell> {
            Vec::new()
        }
        fn compaction_status(&self) -> Result<(), String> {
            Err("compaction stalls are not measured: it would not attach".to_string())
        }
    }

    #[test]
    fn five_failed_threshold_writes_degrade_the_probe_and_a_success_clears_it() {
        let shared = StallShared::new();
        let writes = std::sync::Arc::new(std::sync::atomic::AtomicU32::new(0));
        let mut handle = ReclaimHandle {
            source: Box::new(FailingThreshold {
                writes: writes.clone(),
            }),
            shared: shared.clone(),
            applied_ms: DEFAULT_THRESHOLD_MS,
            last_read: None,
            failures: 0,
            last_logged: None,
            muted_until: None,
        };
        let mut resolver = crate::ebpf::Resolver::new(
            std::path::PathBuf::from("/nonexistent"),
            std::path::PathBuf::from("/nonexistent"),
        );
        shared.request_threshold_ms(900);
        for i in 0..5 {
            assert!(shared.degraded().is_none(), "degraded after {i}");
            let mut ctx = DrainCtx {
                resolver: &mut resolver,
                clock: clock(),
            };
            handle.drain(&mut ctx);
        }
        assert_eq!(writes.load(std::sync::atomic::Ordering::SeqCst), 5);
        assert!(shared.degraded().unwrap().contains("5 times"));
        // Logged once for the five, not five times.
        assert!(handle.last_logged.is_some());
    }

    #[test]
    fn the_task_flags_offset_comes_from_the_kernels_btf_and_is_zero_without_it() {
        let s = crate::ebpf::tests::host((1 << 39) | (1 << 38), true, true);
        for (category, name) in [RECLAIM_BEGIN, RECLAIM_END] {
            let d = s.env.tracefs[0].join("events").join(category).join(name);
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("format"), BEGIN_FORMAT).unwrap();
        }
        // The scratch tree's "BTF" is not a BTF: nothing is filtered by it.
        assert_eq!(plan(&s.env, 500).unwrap().task_flags_offset, 0);
        let mut blob = crate::ebpf::btf::tests::Blob::new();
        blob.structure("task_struct", &[("pid", 4), ("flags", 44)]);
        std::fs::write(&s.env.btf, blob.bytes()).unwrap();
        assert_eq!(plan(&s.env, 500).unwrap().task_flags_offset, 44);
    }

    #[test]
    fn the_order_offset_is_read_from_the_format_file() {
        assert_eq!(field_offset(BEGIN_FORMAT, "order"), Some(8));
        assert_eq!(field_offset(BEGIN_FORMAT, "gfp_flags"), Some(16));
        assert_eq!(field_offset(BEGIN_FORMAT, "missing"), None);
        // A kernel that moved the field is followed, not assumed.
        let moved = BEGIN_FORMAT.replace("offset:8;", "offset:12;");
        assert_eq!(field_offset(&moved, "order"), Some(12));
    }

    #[test]
    fn a_stall_lands_in_the_bucket_of_its_log2_microseconds() {
        assert_eq!(stall_bucket(0), 0);
        assert_eq!(stall_bucket(1_999), 0); // under 2 us
        assert_eq!(stall_bucket(2_000), 1); // 2 us
        assert_eq!(stall_bucket(3_999), 1);
        assert_eq!(stall_bucket(4_000), 2);
        assert_eq!(stall_bucket(1_000_000), 9); // 1 ms: 1000 us is 2^9..2^10
        assert_eq!(stall_bucket(500_000_000), 18); // 500 ms
                                                   // Anything beyond the last bucket stays in it.
        assert_eq!(stall_bucket(u64::MAX), common::STALL_BUCKETS - 1);
    }

    /// The pairing the kernel does, as the programs do it: a thread's `begin`
    /// is kept per (thread, kind), an `end` consumes it, and a duration exists
    /// only when both were seen in order.
    struct Pairing(HashMap<(u64, u32), u64>);

    impl Pairing {
        fn begin(&mut self, thread: u64, kind: u32, at: u64) {
            // Inserting over an open stall replaces it: a missing `end` leaves
            // no stale start behind to be paired with the next one.
            self.0.insert((thread, kind), at);
        }

        fn end(&mut self, thread: u64, kind: u32, at: u64) -> Option<u64> {
            stall_duration(self.0.remove(&(thread, kind)), at)
        }
    }

    #[test]
    fn begin_and_end_pair_per_thread_and_kind() {
        let mut p = Pairing(HashMap::new());
        p.begin(1, common::STALL_RECLAIM, 100);
        p.begin(2, common::STALL_RECLAIM, 150);
        p.begin(1, common::STALL_COMPACTION, 160);
        // Out of order across threads: each pairs with its own begin.
        assert_eq!(p.end(2, common::STALL_RECLAIM, 400), Some(250));
        assert_eq!(p.end(1, common::STALL_COMPACTION, 200), Some(40));
        assert_eq!(p.end(1, common::STALL_RECLAIM, 1_100), Some(1_000));
    }

    #[test]
    fn an_end_with_no_begin_measures_nothing() {
        let mut p = Pairing(HashMap::new());
        // Attached mid-stall, or the start was evicted.
        assert_eq!(p.end(1, common::STALL_RECLAIM, 500), None);
        // And an end consumes its begin: a second end has nothing to pair with.
        p.begin(1, common::STALL_RECLAIM, 100);
        assert_eq!(p.end(1, common::STALL_RECLAIM, 200), Some(100));
        assert_eq!(p.end(1, common::STALL_RECLAIM, 300), None);
    }

    #[test]
    fn a_missing_end_does_not_poison_the_next_stall_and_a_clock_step_back_is_dropped() {
        let mut p = Pairing(HashMap::new());
        p.begin(1, common::STALL_RECLAIM, 100); // its end never came
        p.begin(1, common::STALL_RECLAIM, 5_000);
        assert_eq!(p.end(1, common::STALL_RECLAIM, 5_300), Some(300));
        p.begin(1, common::STALL_RECLAIM, 9_000);
        assert_eq!(p.end(1, common::STALL_RECLAIM, 8_000), None);
    }

    fn cell(cgroup_id: u64, kind: u32, bucket: u32, value: u64) -> HistCell {
        HistCell {
            cgroup_id,
            kind,
            bucket,
            value,
        }
    }

    #[test]
    fn cells_are_grouped_by_container_and_kind_with_a_total() {
        let cells = [
            cell(10, common::STALL_RECLAIM, 3, 4),
            cell(10, common::STALL_RECLAIM, 9, 1),
            cell(
                10,
                common::STALL_RECLAIM,
                common::BUCKET_TOTAL_NS,
                2_000_000,
            ),
            cell(11, common::STALL_RECLAIM, 3, 2), // same container, another scope
            cell(10, common::STALL_COMPACTION, 5, 7),
            cell(99, common::STALL_RECLAIM, 1, 3), // the host's own cgroup
            cell(10, 77, 1, 5),                    // a kind nobody knows
            cell(10, common::STALL_RECLAIM, 200, 5), // a bucket past the end
        ];
        let mut container = |id: u64| match id {
            10 | 11 => Some("abc123".to_string()),
            _ => None,
        };
        let out = fold_cells(&cells, &mut container);
        let find = |c: &str, k: &str| out.iter().find(|s| s.container_id == c && s.kind == k);
        let reclaim = find("abc123", KIND_RECLAIM).unwrap();
        assert_eq!(reclaim.count, 7);
        assert_eq!(reclaim.total_ns, 2_000_000);
        assert_eq!(reclaim.buckets[3], 6);
        assert_eq!(reclaim.buckets[9], 1);
        assert_eq!(find("abc123", KIND_COMPACTION).unwrap().count, 7);
        // The host's own stalls are one entry under the empty id.
        assert_eq!(find("", KIND_RECLAIM).unwrap().count, 3);
        assert_eq!(out.len(), 3);
    }

    #[test]
    fn an_idle_node_has_an_empty_histogram_not_zero_filled_rows() {
        assert!(fold_cells(&[], &mut |_| None).is_empty());
        // A total with no count (a cell that raced a clear) is still a row,
        // a cell of zeros is not.
        let zeros = [cell(1, common::STALL_RECLAIM, 3, 0)];
        assert!(fold_cells(&zeros, &mut |_| None).is_empty());
        let shared = StallShared::new();
        shared.push(Instant::now(), Vec::new());
        assert!(shared.summaries(Instant::now()).is_empty());
    }

    fn summary(container: &str, count: u64) -> Summary {
        let mut s = Summary::empty(container, KIND_RECLAIM);
        s.count = count;
        s.total_ns = count * 1_000_000;
        s.buckets[4] = count;
        s
    }

    #[test]
    fn the_window_merges_what_it_holds_and_forgets_what_is_older() {
        let shared = StallShared::new();
        let t0 = Instant::now();
        shared.push(t0, vec![summary("a", 2)]);
        shared.push(
            t0 + Duration::from_secs(5),
            vec![summary("a", 3), summary("b", 1)],
        );
        let merged = shared.summaries(t0 + Duration::from_secs(10));
        assert_eq!(merged.len(), 2);
        let a = merged.iter().find(|s| s.container_id == "a").unwrap();
        assert_eq!((a.count, a.total_ns, a.buckets[4]), (5, 5_000_000, 5));
        // Past a minute the first window no longer counts, the second does.
        let later = shared.summaries(t0 + Duration::from_secs(64));
        let a = later.iter().find(|s| s.container_id == "a").unwrap();
        assert_eq!(a.count, 3);
        // And a push prunes what fell out of the window.
        shared.push(t0 + Duration::from_secs(70), Vec::new());
        assert_eq!(shared.windows.lock().unwrap().len(), 1);
    }

    #[test]
    fn a_threshold_of_zero_leaves_the_current_one() {
        let shared = StallShared::new();
        assert_eq!(shared.threshold_ms(), DEFAULT_THRESHOLD_MS);
        shared.request_threshold_ms(250);
        shared.request_threshold_ms(0);
        assert_eq!(shared.threshold_ms(), 250);
    }

    fn record(kind: u32, order: u32, duration_ns: u64) -> Vec<u8> {
        let mut r = StallRecord::zeroed();
        r.kind = kind;
        r.order = order;
        r.ktime_ns = 9_000_000_000;
        r.duration_ns = duration_ns;
        r.tgid = 4242;
        r.tid = 4243;
        r.cgroup_id = 77;
        r.as_bytes().to_vec()
    }

    #[test]
    fn a_ring_record_decodes_at_the_offsets_the_program_writes() {
        let bytes = record(common::STALL_COMPACTION, 9, 750_000_000);
        let e = parse_record(&bytes).unwrap();
        assert_eq!(
            e,
            StallEvent {
                kind: KIND_COMPACTION,
                order: 9,
                ktime_ns: 9_000_000_000,
                duration_ns: 750_000_000,
                tgid: 4242,
                tid: 4243,
                cgroup_id: 77,
            }
        );
        assert!(parse_record(&bytes[..10]).unwrap_err().contains("short"));
        assert!(parse_record(&record(9, 0, 1))
            .unwrap_err()
            .contains("unknown kind"));
    }

    fn clock() -> Clock {
        Clock {
            wall_ms: 1_700_000_100_000,
            mono_ns: 10_000_000_000,
            now: Instant::now(),
        }
    }

    #[test]
    fn a_long_stall_is_an_event_with_its_kind_duration_and_container() {
        let dir = tempfile::tempdir().unwrap();
        let id = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2";
        let scope = dir
            .path()
            .join("cgroup/system.slice")
            .join(format!("docker-{id}.scope"));
        std::fs::create_dir_all(&scope).unwrap();
        use std::os::unix::fs::MetadataExt;
        let ino = std::fs::metadata(&scope).unwrap().ino();
        let mut resolver = Resolver::new(dir.path().join("cgroup"), dir.path().join("proc"));
        let mut stall = parse_record(&record(common::STALL_COMPACTION, 9, 750_000_000)).unwrap();
        stall.cgroup_id = ino;
        let event = to_event(&stall, &mut resolver, clock());
        assert_eq!(event.kind, "mem.reclaim_stall");
        assert_eq!(event.container_id, id);
        assert_eq!(event.pid, 4242);
        assert_eq!(event.detail["kind"], "compaction");
        assert_eq!(event.detail["duration_ms"], "750");
        assert_eq!(event.detail["order"], "9");
        // The kernel's stamp is a second before the decode.
        assert_eq!(event.time_unix_ms, 1_700_000_100_000 - 1_000);
        // Reclaim names no order: it is compaction's detail.
        let reclaim = parse_record(&record(common::STALL_RECLAIM, 3, 600_000_000)).unwrap();
        let event = to_event(&reclaim, &mut resolver, clock());
        assert_eq!(event.detail["kind"], "reclaim");
        assert!(!event.detail.contains_key("order"));
        assert!(event.container_id.is_empty());
    }

    struct Fake {
        records: Vec<Vec<u8>>,
        cells: Vec<HistCell>,
        threshold: std::sync::Arc<Mutex<Vec<u64>>>,
    }

    impl RingSource for Fake {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            self.records.pop()
        }
    }

    impl StallSource for Fake {
        fn set_threshold_ns(&mut self, ns: u64) -> Result<(), String> {
            self.threshold.lock().unwrap().push(ns);
            Ok(())
        }

        fn take_histograms(&mut self) -> Vec<HistCell> {
            std::mem::take(&mut self.cells)
        }
    }

    #[test]
    fn a_drain_reads_and_clears_the_histogram_once_per_interval_and_applies_a_new_threshold() {
        let dir = tempfile::tempdir().unwrap();
        let shared = StallShared::new();
        let seen = Arc::new(Mutex::new(Vec::new()));
        let source = Fake {
            records: vec![record(common::STALL_RECLAIM, 0, 900_000_000)],
            cells: vec![
                cell(5, common::STALL_RECLAIM, 10, 2),
                cell(
                    5,
                    common::STALL_RECLAIM,
                    common::BUCKET_TOTAL_NS,
                    2_000_000_000,
                ),
            ],
            threshold: Arc::clone(&seen),
        };
        let mut handle = ReclaimHandle {
            source: Box::new(source),
            shared: Arc::clone(&shared),
            applied_ms: DEFAULT_THRESHOLD_MS,
            last_read: None,
            failures: 0,
            last_logged: None,
            muted_until: None,
        };
        let mut resolver = Resolver::new(dir.path().join("cgroup"), dir.path().join("proc"));
        let c = clock();
        shared.request_threshold_ms(100);
        let events = handle.drain(&mut DrainCtx {
            resolver: &mut resolver,
            clock: c,
        });
        assert_eq!(events.len(), 1);
        assert_eq!(*seen.lock().unwrap(), vec![100_000_000]);
        let held = shared.summaries(c.now);
        assert_eq!(held.len(), 1);
        assert_eq!((held[0].count, held[0].total_ns), (2, 2_000_000_000));
        // A second pass inside the interval reads nothing and sets nothing.
        let again = Clock {
            now: c.now + Duration::from_secs(1),
            ..c
        };
        assert!(handle
            .drain(&mut DrainCtx {
                resolver: &mut resolver,
                clock: again,
            })
            .is_empty());
        assert_eq!(seen.lock().unwrap().len(), 1);
        assert_eq!(shared.summaries(again.now).len(), 1);
    }
}
