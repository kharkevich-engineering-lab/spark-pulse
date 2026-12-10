//! The spike's hello program (#246): a tracepoint on `oom:mark_victim` that
//! pushes `{pid, tid, cgroup_id, comm}` of the *current* task into a ring
//! buffer. It reads no struct field and no tracepoint field, so it needs
//! nothing a kernel can rename: it measures whether a program loads and
//! attaches under a given capability set, nothing more. The production OOM
//! probe is `oom.rs`.
//!
//! Run by `helper/examples/bpf_hello.rs`, which decodes the same record.
#![no_std]
#![no_main]

use aya_ebpf::{
    helpers::{bpf_get_current_cgroup_id, bpf_get_current_comm, bpf_get_current_pid_tgid},
    macros::{map, tracepoint},
    maps::RingBuf,
    programs::TracePointContext,
};

/// 32 bytes, little-endian, no padding.
#[repr(C)]
#[derive(Clone, Copy)]
struct Hello {
    pid: u32,
    tid: u32,
    cgroup_id: u64,
    comm: [u8; 16],
}

#[map]
static EVENTS: RingBuf = RingBuf::with_byte_size(64 * 1024, 0);

#[tracepoint(category = "oom", name = "mark_victim")]
#[allow(unused_unsafe)]
pub fn hello(_ctx: TracePointContext) -> u32 {
    let pid_tgid = unsafe { bpf_get_current_pid_tgid() };
    let record = Hello {
        pid: (pid_tgid >> 32) as u32,
        tid: pid_tgid as u32,
        cgroup_id: unsafe { bpf_get_current_cgroup_id() },
        comm: unsafe { bpf_get_current_comm() }.unwrap_or([0; 16]),
    };
    let _ = EVENTS.output(&record, 0);
    0
}

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[link_section = "license"]
#[used]
#[no_mangle]
static LICENSE: [u8; 13] = *b"Dual MIT/GPL\0";
