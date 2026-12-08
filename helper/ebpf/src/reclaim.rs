//! Direct reclaim and compaction stalls (#256).
//!
//! A task that cannot get a page stalls in the kernel: it reclaims (`vmscan:
//! mm_vmscan_direct_reclaim_begin`/`_end`) or compacts (`compaction:
//! mm_compaction_begin`/`_end`) on the allocation's own time, and the current
//! task is the one that waits. So the pairing key is the thread (`pid_tgid`) and
//! the attribution is `bpf_get_current_cgroup_id()` at the end.
//!
//! **Nothing is streamed per event.** On `end` the stall is added to a
//! per-cgroup histogram kept in the kernel (`HIST`, per-CPU so two CPUs never
//! race on a counter) and the helper reads and clears it every few seconds. Only
//! a single stall at or above `THRESHOLD_NS` (set at run time through `CONFIG`,
//! from `memory.stall_event_ms`) is written to the ring buffer, as one
//! `StallRecord`. The program touches map lookups and a ktime read.
//!
//! `mm_compaction_begin` carries no allocation order; `mm_compaction_try_to_
//! compact_pages` (just before it, on the same thread) does, so that program
//! remembers it, and **a compaction counts only when that entry exists**: it is
//! what separates a task stalled in direct compaction from kcompactd,
//! khugepaged or a `compact_memory` write, which compact without it. The entry
//! stays for the whole direct compaction (one begin/end pair per zone, each end refreshing its timestamp), is overwritten by the thread's next `try_to_compact_pages` and is dropped once it has been quiet for `DIRECT_ENTRY_FRESH_NS`: there is no exit probe on `try_to_compact_pages` to clear it. Kernel threads (`PF_KTHREAD`, through the
//! `task_struct.flags` offset the helper reads from BTF) are left out of both
//! kinds.
//!
//! The reclaim `order` offset is read from the running kernel's tracefs
//! `format` file by the helper and handed in as a global (`ORDER_OFFSET_*`);
//! the nonexistent offset 0 means "do not read it".
#![no_std]
#![no_main]

use aya_ebpf::{
    helpers::{
        bpf_get_current_cgroup_id, bpf_get_current_pid_tgid, bpf_get_current_task,
        bpf_ktime_get_ns, bpf_probe_read_kernel,
    },
    macros::{map, tracepoint},
    maps::{Array, LruHashMap, LruPerCpuHashMap, RingBuf},
    programs::TracePointContext,
};
use core::ptr::read_volatile;
use spark_pulse_ebpf_common::{
    direct_entry_fresh, is_kernel_thread as flags_are_kernel_thread, stall_bucket, stall_duration,
    StallKey, StallRecord, StallStart, BUCKET_TOTAL_NS, STALL_COMPACTION, STALL_RECLAIM,
};

/// Where `order` sits in `mm_vmscan_direct_reclaim_begin`'s record, and in
/// `mm_compaction_try_to_compact_pages`'s. 0: not known.
#[no_mangle]
static ORDER_OFFSET_RECLAIM: u32 = 0;
#[no_mangle]
static ORDER_OFFSET_COMPACT: u32 = 0;
/// Where `task_struct.flags` is; 0: not known.
#[no_mangle]
static TASK_FLAGS_OFFSET: u32 = 0;

/// Thread (with the kind in the top bit) to when its stall began.
#[map]
static START: LruHashMap<u64, StallStart> = LruHashMap::with_max_entries(8192, 0);

/// Thread to the order its last `try_to_compact_pages` asked for and when that
/// entry was made or last refreshed (a zone's end). Stale after
/// `DIRECT_ENTRY_FRESH_NS`: the direct compaction is over.
#[map]
static ORDERS: LruHashMap<u64, StallStart> = LruHashMap::with_max_entries(8192, 0);

/// `(cgroup, kind, bucket)` to a count; `BUCKET_TOTAL_NS` holds nanoseconds.
/// An LRU map: a flood of short-lived cgroups evicts the oldest, it never
/// fails an insert.
#[map]
static HIST: LruPerCpuHashMap<StallKey, u64> = LruPerCpuHashMap::with_max_entries(16384, 0);

/// Index 0: `THRESHOLD_NS`, the stall that becomes an event. Set by the helper.
#[map]
static CONFIG: Array<u64> = Array::with_max_entries(1, 0);

/// 64 KiB: single stalls above the threshold only.
#[map]
static EVENTS: RingBuf = RingBuf::with_byte_size(64 * 1024, 0);

#[tracepoint(category = "vmscan", name = "mm_vmscan_direct_reclaim_begin")]
pub fn reclaim_begin(ctx: TracePointContext) -> u32 {
    if is_kernel_thread() {
        return 0;
    }
    let order = read_order(&ctx, &ORDER_OFFSET_RECLAIM);
    begin(STALL_RECLAIM, order);
    0
}

#[tracepoint(category = "vmscan", name = "mm_vmscan_direct_reclaim_end")]
pub fn reclaim_end(_ctx: TracePointContext) -> u32 {
    end(STALL_RECLAIM);
    0
}

#[tracepoint(category = "compaction", name = "mm_compaction_try_to_compact_pages")]
pub fn compaction_order(ctx: TracePointContext) -> u32 {
    // Only a task that entered through `try_to_compact_pages` has a direct
    // compaction stall; kcompactd, khugepaged and a `compact_memory` write call
    // `compact_zone` without passing here, and a kernel thread is left out even
    // when it does.
    if is_kernel_thread() {
        return 0;
    }
    let order = read_order(&ctx, &ORDER_OFFSET_COMPACT);
    let key = unsafe { bpf_get_current_pid_tgid() };
    let entry = StallStart {
        ts_ns: unsafe { bpf_ktime_get_ns() },
        order,
        _pad: 0,
    };
    let _ = ORDERS.insert(&key, &entry, 0);
    0
}

#[tracepoint(category = "compaction", name = "mm_compaction_begin")]
pub fn compaction_begin(_ctx: TracePointContext) -> u32 {
    let thread = unsafe { bpf_get_current_pid_tgid() };
    // No entry: this thread did not come through `try_to_compact_pages`. The
    // entry stays across every zone of one direct compaction (a begin and an
    // end each), and the thread's next `try_to_compact_pages` overwrites it.
    let now = unsafe { bpf_ktime_get_ns() };
    let order = match unsafe { ORDERS.get(&thread) } {
        Some(e) if direct_entry_fresh(e.ts_ns, now) => e.order,
        Some(_) => {
            // That direct compaction finished a while ago.
            let _ = ORDERS.remove(&thread);
            return 0;
        }
        None => return 0,
    };
    begin(STALL_COMPACTION, order);
    0
}

#[tracepoint(category = "compaction", name = "mm_compaction_end")]
pub fn compaction_end(_ctx: TracePointContext) -> u32 {
    end(STALL_COMPACTION);
    // Keep the entry for the next zone, and note that this compaction is still
    // going.
    let thread = unsafe { bpf_get_current_pid_tgid() };
    let order = match unsafe { ORDERS.get(&thread) } {
        Some(e) => e.order,
        None => return 0,
    };
    let entry = StallStart {
        ts_ns: unsafe { bpf_ktime_get_ns() },
        order,
        _pad: 0,
    };
    let _ = ORDERS.insert(&thread, &entry, 0);
    0
}

/// Whether the current task is a kernel thread. Unknown (no offset, or a read
/// that fails) is "no": the stall is counted rather than lost.
#[inline(always)]
fn is_kernel_thread() -> bool {
    let offset = unsafe { read_volatile(&TASK_FLAGS_OFFSET) } as u64;
    if offset == 0 {
        return false;
    }
    let task = unsafe { bpf_get_current_task() };
    let flags: u32 = match unsafe { bpf_probe_read_kernel((task + offset) as *const u32) } {
        Ok(f) => f,
        Err(_) => return false,
    };
    flags_are_kernel_thread(flags)
}

/// The key of one thread's open stall of one kind. A tgid is under 2^22, so
/// the top bit is free for the kind.
#[inline(always)]
fn thread_key(kind: u32) -> u64 {
    let thread = unsafe { bpf_get_current_pid_tgid() };
    if kind == STALL_COMPACTION {
        thread | (1 << 63)
    } else {
        thread
    }
}

#[inline(always)]
fn begin(kind: u32, order: u32) {
    let start = StallStart {
        ts_ns: unsafe { bpf_ktime_get_ns() },
        order,
        _pad: 0,
    };
    let _ = START.insert(&thread_key(kind), &start, 0);
}

#[inline(always)]
fn end(kind: u32) {
    let key = thread_key(kind);
    let now = unsafe { bpf_ktime_get_ns() };
    let (began, order) = match unsafe { START.get(&key) } {
        Some(s) => (Some(s.ts_ns), s.order),
        None => (None, 0),
    };
    let _ = START.remove(&key);
    // An `end` whose `begin` this program never saw (it was attached
    // mid-stall, or the entry was evicted), or a clock step back: nothing to
    // measure.
    let Some(duration) = stall_duration(began, now) else {
        return;
    };
    let cgroup = unsafe { bpf_get_current_cgroup_id() };
    add(cgroup, kind, stall_bucket(duration), 1);
    add(cgroup, kind, BUCKET_TOTAL_NS, duration);
    let threshold = match CONFIG.get(0) {
        Some(t) => *t,
        None => u64::MAX,
    };
    if threshold != 0 && duration >= threshold {
        let thread = unsafe { bpf_get_current_pid_tgid() };
        let mut record = StallRecord::zeroed();
        record.kind = kind;
        record.order = order;
        record.ktime_ns = now;
        record.duration_ns = duration;
        record.tgid = (thread >> 32) as u32;
        record.tid = thread as u32;
        record.cgroup_id = cgroup;
        let _ = EVENTS.output(&record, 0);
    }
}

/// Add `by` to one histogram cell. Per-CPU: no other CPU touches this copy.
#[inline(always)]
fn add(cgroup_id: u64, kind: u32, bucket: u32, by: u64) {
    let key = StallKey {
        cgroup_id,
        kind,
        bucket,
    };
    if let Some(cell) = HIST.get_ptr_mut(&key) {
        unsafe { *cell += by };
        return;
    }
    let _ = HIST.insert(&key, &by, 0);
}

#[inline(always)]
fn read_order(ctx: &TracePointContext, global: &u32) -> u32 {
    let offset = unsafe { read_volatile(global) } as usize;
    if offset == 0 {
        return 0;
    }
    match unsafe { ctx.read_at::<i32>(offset) } {
        Ok(order) if order >= 0 => order as u32,
        _ => 0,
    }
}

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[link_section = "license"]
#[used]
#[no_mangle]
static LICENSE: [u8; 13] = *b"Dual MIT/GPL\0";
