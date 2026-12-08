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
