//! The OOM probe's two programs (#255).
//!
//! * `mark_victim` (a tracepoint program on `oom:mark_victim`) copies the first
//!   `DATA_LEN` bytes of the tracepoint record, plus the *current* task's tgid
//!   and cgroup id. The record's layout differs between kernels, so the helper
//!   reads the running kernel's `format` file and decodes the bytes in
//!   userspace. The current task is the one whose allocation triggered the
//!   killer, not the victim.
//! * `mark_victim_task` (a raw tracepoint program on the same event) is handed
//!   the **victim's** `task_struct`, which the formatted record does not carry,
//!   and reports the victim's pid and cgroup id: `task->cgroups->dfl_cgrp->kn->id`.
//!   Aya cannot emit CO-RE field relocations from Rust, so the helper reads the
//!   four member offsets from the running kernel's BTF at load time and passes
//!   them in as globals; the program walks the chain with `bpf_probe_read_kernel`.
//!   With no offsets (`HAVE_OFFSETS` 0) it does nothing and the helper falls
//!   back to `/proc/<pid>/cgroup`.
//!
//! The ring buffer record is `spark_pulse_ebpf_common::OomRecord`, shared with
//! the helper.
#![no_std]
#![no_main]

use aya_ebpf::{
    helpers::{
        bpf_get_current_cgroup_id, bpf_get_current_pid_tgid, bpf_ktime_get_ns,
        bpf_probe_read_kernel,
    },
    macros::{map, raw_tracepoint, tracepoint},
    maps::RingBuf,
    programs::{RawTracePointContext, TracePointContext},
};
use aya_ebpf::EbpfContext;
use core::ptr::read_volatile;
use spark_pulse_ebpf_common::{OomRecord, DATA_LEN, KIND_RECORD, KIND_VICTIM};

// Member offsets in the running kernel, set by the loader before the program
// is loaded (`EbpfLoader::set_global`).
#[no_mangle]
static HAVE_OFFSETS: u32 = 0;
#[no_mangle]
static TASK_PID: u32 = 0;
#[no_mangle]
static TASK_TGID: u32 = 0;
#[no_mangle]
static TASK_CGROUPS: u32 = 0;
#[no_mangle]
static CSS_SET_DFL_CGRP: u32 = 0;
#[no_mangle]
static CGROUP_KN: u32 = 0;
#[no_mangle]
static KN_ID: u32 = 0;

/// 256 KiB: a power-of-two multiple of the page size.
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
    let mut record = OomRecord::zeroed();
    record.kind = KIND_RECORD;
    record.ktime_ns = unsafe { bpf_ktime_get_ns() };
    record.tgid = (pid_tgid >> 32) as u32;
    record.tid = pid_tgid as u32;
    record.cgroup_id = unsafe { bpf_get_current_cgroup_id() };
    record.data = data;
    EVENTS.output(&record, 0)
}

#[raw_tracepoint(tracepoint = "mark_victim")]
pub fn mark_victim_task(ctx: RawTracePointContext) -> i32 {
    let _ = try_victim(&ctx);
    0
}

#[allow(unused_unsafe)]
fn try_victim(ctx: &RawTracePointContext) -> Result<(), i64> {
    if unsafe { read_volatile(&HAVE_OFFSETS) } == 0 {
        return Ok(());
    }
    // Argument 0 of `trace_mark_victim(struct task_struct *task, ...)`.
    let task = unsafe { *(ctx.as_ptr() as *const u64) };
    let pid: u32 = unsafe { bpf_probe_read_kernel((task + off(&TASK_PID)) as *const u32) }?;
    let tgid: u32 = unsafe { bpf_probe_read_kernel((task + off(&TASK_TGID)) as *const u32) }?;
    let cgroups: u64 =
        unsafe { bpf_probe_read_kernel((task + off(&TASK_CGROUPS)) as *const u64) }?;
    let dfl: u64 =
        unsafe { bpf_probe_read_kernel((cgroups + off(&CSS_SET_DFL_CGRP)) as *const u64) }?;
    let kn: u64 = unsafe { bpf_probe_read_kernel((dfl + off(&CGROUP_KN)) as *const u64) }?;
    let id: u64 = unsafe { bpf_probe_read_kernel((kn + off(&KN_ID)) as *const u64) }?;
    let mut record = OomRecord::zeroed();
    record.kind = KIND_VICTIM;
    record.pid = pid;
    record.tgid = tgid;
    record.ktime_ns = unsafe { bpf_ktime_get_ns() };
    record.cgroup_id = id;
    EVENTS.output(&record, 0)
}

#[inline(always)]
fn off(global: &u32) -> u64 {
    u64::from(unsafe { read_volatile(global) })
}

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[link_section = "license"]
#[used]
#[no_mangle]
static LICENSE: [u8; 13] = *b"Dual MIT/GPL\0";
