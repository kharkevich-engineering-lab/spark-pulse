//! `oom:mark_victim` (#255).
//!
//! As little as a program can do: copy the first `DATA_LEN` bytes of the
//! tracepoint record, plus the *current* task's tgid and cgroup id, into the
//! ring buffer. The record layout differs between kernels (7.0 added uid, comm
//! and memory figures), so the helper reads the running kernel's own `format`
//! file and decodes the bytes in userspace; nothing here depends on a struct
//! field offset, so there is nothing to relocate.
//!
//! The current task is the one whose allocation triggered the killer, not the
//! victim. The victim is the record's `pid`, and the helper attributes that.
#![no_std]
#![no_main]

use aya_ebpf::{
    helpers::{bpf_get_current_cgroup_id, bpf_get_current_pid_tgid, bpf_ktime_get_ns},
    macros::{map, tracepoint},
    maps::RingBuf,
    programs::TracePointContext,
};

/// Bytes of the tracepoint record copied. Mirrored by `oom::DATA_LEN` in the helper.
const DATA_LEN: usize = 128;

/// Mirrored by `oom::parse_record` in the helper: `ktime u64, tgid u32,
/// tid u32, cgroup u64, data`, little-endian.
#[repr(C)]
struct OomRecord {
    ktime_ns: u64,
    tgid: u32,
    tid: u32,
    cgroup_id: u64,
    data: [u8; DATA_LEN],
}

/// 256 KiB: a power-of-two multiple of the page size, room for ~1700 records.
#[map]
static EVENTS: RingBuf = RingBuf::with_byte_size(256 * 1024, 0);

#[tracepoint(category = "oom", name = "mark_victim")]
pub fn mark_victim(ctx: TracePointContext) -> u32 {
    let _ = try_mark_victim(&ctx);
    0
}

#[allow(unused_unsafe)]
fn try_mark_victim(ctx: &TracePointContext) -> Result<(), i64> {
    let data: [u8; DATA_LEN] = unsafe { ctx.read_at::<[u8; DATA_LEN]>(0) }?;
    let pid_tgid = unsafe { bpf_get_current_pid_tgid() };
    let record = OomRecord {
        ktime_ns: unsafe { bpf_ktime_get_ns() },
        tgid: (pid_tgid >> 32) as u32,
        tid: pid_tgid as u32,
        cgroup_id: unsafe { bpf_get_current_cgroup_id() },
        data,
    };
    EVENTS.output(&record, 0)
}

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[link_section = "license"]
#[used]
#[no_mangle]
static LICENSE: [u8; 13] = *b"Dual MIT/GPL\0";
