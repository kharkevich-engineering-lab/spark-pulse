//! The OOM ring buffer record, defined once.
//!
//! `helper/ebpf/` (no_std, built for BPF) writes it and `helper/src/ebpf/oom.rs`
//! reads it; both depend on this crate, so a field moved here moves in both,
//! and the helper's tests hold the offsets and size it publishes to the struct.
#![no_std]

use core::mem::{offset_of, size_of};

/// Bytes of the `oom:mark_victim` tracepoint record copied into a record.
pub const DATA_LEN: usize = 128;

/// A copy of the tracepoint record (`data`) and the *current* task: the one
/// whose allocation triggered the OOM killer.
pub const KIND_RECORD: u32 = 1;
/// The *victim's* identity, read from the task the raw tracepoint is handed:
/// `pid` and `cgroup_id` are the victim's.
pub const KIND_VICTIM: u32 = 2;

/// One ring buffer record, both kinds. Little-endian, no padding.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct OomRecord {
    pub kind: u32,
    /// `KIND_VICTIM`: the victim's pid (`task->pid`). Otherwise 0.
    pub pid: u32,
    /// `CLOCK_MONOTONIC`, nanoseconds.
    pub ktime_ns: u64,
    /// `KIND_RECORD`: the current task's tgid (the allocation that triggered
    /// the killer). `KIND_VICTIM`: the victim's tgid.
    pub tgid: u32,
    pub tid: u32,
    /// `KIND_RECORD`: the current task's cgroup id. `KIND_VICTIM`: the victim's.
    pub cgroup_id: u64,
    /// `KIND_RECORD` only; zero for `KIND_VICTIM`.
    pub data: [u8; DATA_LEN],
}

pub const RECORD_LEN: usize = size_of::<OomRecord>();
pub const OFF_KIND: usize = offset_of!(OomRecord, kind);
pub const OFF_PID: usize = offset_of!(OomRecord, pid);
pub const OFF_KTIME: usize = offset_of!(OomRecord, ktime_ns);
pub const OFF_TGID: usize = offset_of!(OomRecord, tgid);
pub const OFF_CGROUP: usize = offset_of!(OomRecord, cgroup_id);
pub const OFF_DATA: usize = offset_of!(OomRecord, data);

impl OomRecord {
    pub const fn zeroed() -> OomRecord {
        OomRecord {
            kind: 0,
            pid: 0,
            ktime_ns: 0,
            tgid: 0,
            tid: 0,
            cgroup_id: 0,
            data: [0; DATA_LEN],
        }
    }

    /// The bytes as the program writes them.
    pub fn as_bytes(&self) -> &[u8] {
        // SAFETY: `repr(C)`, no padding (asserted below), plain integers.
        unsafe { core::slice::from_raw_parts(self as *const Self as *const u8, RECORD_LEN) }
    }
}

// No padding: the sum of the fields is the size.
const _: () = assert!(RECORD_LEN == 4 + 4 + 8 + 4 + 4 + 8 + DATA_LEN);

// ── Reclaim and compaction stalls (#256) ─────────────────────────────────────

/// `StallKey.kind`, and `StallRecord.kind`.
pub const STALL_RECLAIM: u32 = 1;
pub const STALL_COMPACTION: u32 = 2;

/// Histogram buckets: bucket `i` holds stalls of at least `2^i` and under
/// `2^(i+1)` microseconds (bucket 0 also anything shorter, the last anything
/// longer). 32 buckets reach past half an hour.
pub const STALL_BUCKETS: u32 = 32;
/// The `StallKey.bucket` that holds the cgroup's summed stall time in
/// nanoseconds rather than a count.
pub const BUCKET_TOTAL_NS: u32 = 0xFFFF;

/// The key of the per-cgroup histogram map: 16 bytes, no padding. The value is
/// a `u64` (a count, or nanoseconds for `BUCKET_TOTAL_NS`).
#[repr(C)]
#[derive(Clone, Copy)]
pub struct StallKey {
    pub cgroup_id: u64,
    pub kind: u32,
    pub bucket: u32,
}

pub const STALL_KEY_LEN: usize = size_of::<StallKey>();
const _: () = assert!(STALL_KEY_LEN == 16);

impl StallKey {
    /// The key as the userspace map reads it: little-endian bytes.
    pub fn from_bytes(bytes: [u8; STALL_KEY_LEN]) -> StallKey {
        let cgroup = u64::from_le_bytes([
            bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
        ]);
        StallKey {
            cgroup_id: cgroup,
            kind: u32::from_le_bytes([bytes[8], bytes[9], bytes[10], bytes[11]]),
            bucket: u32::from_le_bytes([bytes[12], bytes[13], bytes[14], bytes[15]]),
        }
    }
}

/// The histogram bucket of a stall of `ns` nanoseconds.
#[inline(always)]
pub const fn stall_bucket(ns: u64) -> u32 {
    let us = ns / 1000;
    if us < 2 {
        return 0;
    }
    let b = 63 - us.leading_zeros();
    if b >= STALL_BUCKETS {
        STALL_BUCKETS - 1
    } else {
        b
    }
}

/// How long a stall lasted, given when its `begin` was seen (if it was) and
/// when its `end` was. `None` for an `end` with no `begin` (the program
/// attached mid-stall, or the start was evicted) and for a clock that went
/// backwards: neither is a stall to count.
#[inline(always)]
pub const fn stall_duration(began: Option<u64>, now: u64) -> Option<u64> {
    match began {
        Some(b) if now >= b => Some(now - b),
        _ => None,
    }
}

/// `PF_KTHREAD` (`include/linux/sched.h`): the task is a kernel thread.
pub const PF_KTHREAD: u32 = 0x0020_0000;

/// Is a task with these `task_struct.flags` a kernel thread?
#[inline(always)]
pub const fn is_kernel_thread(flags: u32) -> bool {
    flags & PF_KTHREAD != 0
}

/// Whether a compaction that has just begun on a thread is a stall to count.
///
/// Only a task that came in through `mm_compaction_try_to_compact_pages` (so a
/// direct entry was recorded for it) is stalled by compaction; kcompactd,
/// khugepaged and a `compact_memory` write run `compact_zone` without one, and
/// a kernel thread is never counted whichever way it got there.
#[inline(always)]
pub const fn compaction_counts(direct_entry: bool, flags: u32) -> bool {
    direct_entry && !is_kernel_thread(flags)
}

/// How long a direct-compaction entry stays valid after it was made or after
/// the last zone's end refreshed it. One direct compaction is a run of per-zone
/// begin/end pairs with no gap to speak of; a second of silence means that
/// compaction is over (there is no exit probe on `try_to_compact_pages` to say
/// so), and a later compaction on the thread that did not come in directly must
/// not count.
pub const DIRECT_ENTRY_FRESH_NS: u64 = 1_000_000_000;

/// Is a direct entry last touched at `touched_ns` still this compaction's, at
/// `now_ns`? A clock step back is not fresh.
#[inline(always)]
pub const fn direct_entry_fresh(touched_ns: u64, now_ns: u64) -> bool {
    now_ns >= touched_ns && now_ns - touched_ns <= DIRECT_ENTRY_FRESH_NS
}

/// A single stall above the threshold: the only per-event record. Little-endian,
/// no padding.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct StallRecord {
    pub kind: u32,
    /// The allocation order the stall was for (0 when the kernel did not say).
    pub order: u32,
    /// `CLOCK_MONOTONIC` when the stall ended.
    pub ktime_ns: u64,
    pub duration_ns: u64,
    pub tgid: u32,
    pub tid: u32,
    pub cgroup_id: u64,
}

pub const STALL_RECORD_LEN: usize = size_of::<StallRecord>();
pub const STALL_OFF_KIND: usize = offset_of!(StallRecord, kind);
pub const STALL_OFF_ORDER: usize = offset_of!(StallRecord, order);
pub const STALL_OFF_KTIME: usize = offset_of!(StallRecord, ktime_ns);
pub const STALL_OFF_DURATION: usize = offset_of!(StallRecord, duration_ns);
pub const STALL_OFF_TGID: usize = offset_of!(StallRecord, tgid);
pub const STALL_OFF_TID: usize = offset_of!(StallRecord, tid);
pub const STALL_OFF_CGROUP: usize = offset_of!(StallRecord, cgroup_id);

const _: () = assert!(STALL_RECORD_LEN == 4 + 4 + 8 + 8 + 4 + 4 + 8);

impl StallRecord {
    pub const fn zeroed() -> StallRecord {
        StallRecord {
            kind: 0,
            order: 0,
            ktime_ns: 0,
            duration_ns: 0,
            tgid: 0,
            tid: 0,
            cgroup_id: 0,
        }
    }

    pub fn as_bytes(&self) -> &[u8] {
        // SAFETY: `repr(C)`, no padding (asserted above), plain integers.
        unsafe { core::slice::from_raw_parts(self as *const Self as *const u8, STALL_RECORD_LEN) }
    }
}

/// What a begin probe remembers per thread: when it started and, for
/// compaction, the order the allocation asked for.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct StallStart {
    pub ts_ns: u64,
    pub order: u32,
    pub _pad: u32,
}

// ── RDMA memory registration failures (#257) ─────────────────────────────────

/// Which registration function failed (`RdmaRecord.symbol`).
pub const SYM_IB_UMEM_GET: u32 = 1;
pub const SYM_MLX5_REG_USER_MR: u32 = 2;
pub const SYM_MLX5_REG_USER_MR_DMABUF: u32 = 3;

/// A registration that returned an error. Only failures are written: a
/// successful registration costs one map lookup and no record.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct RdmaRecord {
    pub symbol: u32,
    /// The errno, positive (`ENOMEM` is 12).
    pub errno: u32,
    pub ktime_ns: u64,
    /// The length argument the entry probe saw; 0 when it did not.
    pub length: u64,
    pub tgid: u32,
    pub tid: u32,
    pub cgroup_id: u64,
}

pub const RDMA_RECORD_LEN: usize = size_of::<RdmaRecord>();
pub const RDMA_OFF_SYMBOL: usize = offset_of!(RdmaRecord, symbol);
pub const RDMA_OFF_ERRNO: usize = offset_of!(RdmaRecord, errno);
pub const RDMA_OFF_KTIME: usize = offset_of!(RdmaRecord, ktime_ns);
pub const RDMA_OFF_LENGTH: usize = offset_of!(RdmaRecord, length);
pub const RDMA_OFF_TGID: usize = offset_of!(RdmaRecord, tgid);
pub const RDMA_OFF_TID: usize = offset_of!(RdmaRecord, tid);
pub const RDMA_OFF_CGROUP: usize = offset_of!(RdmaRecord, cgroup_id);

const _: () = assert!(RDMA_RECORD_LEN == 4 + 4 + 8 + 8 + 4 + 4 + 8);

impl RdmaRecord {
    pub const fn zeroed() -> RdmaRecord {
        RdmaRecord {
            symbol: 0,
            errno: 0,
            ktime_ns: 0,
            length: 0,
            tgid: 0,
            tid: 0,
            cgroup_id: 0,
        }
    }

    pub fn as_bytes(&self) -> &[u8] {
        // SAFETY: `repr(C)`, no padding (asserted above), plain integers.
        unsafe { core::slice::from_raw_parts(self as *const Self as *const u8, RDMA_RECORD_LEN) }
    }
}

/// Is `ret` (a kernel function's return value) an `ERR_PTR`: one of the top
/// 4095 values of the address space (`IS_ERR_VALUE`)? `-ret` is then the errno.
#[inline(always)]
pub const fn is_err_ptr(ret: u64) -> bool {
    ret >= (-4095i64) as u64
}

/// The errno an `ERR_PTR`, or a negative int return, carries.
#[inline(always)]
pub const fn errno_of(ret: u64) -> u32 {
    (-(ret as i64)) as u32
}
