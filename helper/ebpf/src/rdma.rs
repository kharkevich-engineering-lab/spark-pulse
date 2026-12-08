//! RDMA memory-registration failures (#257), experimental.
//!
//! `ibv_reg_mr` in NCCL reaches the kernel as `ib_umem_get` (pinning the user
//! pages) inside the driver's registration function, and a node whose memory is
//! fragmented or pinned out fails there with `ENOMEM` (the `reg_mr` failure that
//! took a cluster down). Those functions are kernel-internal and move between
//! versions, which is why the helper attaches each one only if the running
//! kernel's BTF names it and why this is labelled experimental.
//!
//! Each registration function has two programs: an **entry kprobe** that stores
//! the length argument per thread, and a **kretprobe** that reads the return
//! value and, when it is an error pointer, writes one `RdmaRecord` to the ring
//! buffer. A successful registration writes nothing. No struct field is read
//! (only argument registers and the return value), so nothing needs CO-RE.
//!
//! The symbols are attached by name by the helper, so any of the three may be
//! absent on a kernel without the others being affected.
#![no_std]
#![no_main]

use aya_ebpf::{
    helpers::{bpf_get_current_cgroup_id, bpf_get_current_pid_tgid, bpf_ktime_get_ns},
    macros::{kprobe, kretprobe, map},
    maps::{LruHashMap, RingBuf},
    programs::{ProbeContext, RetProbeContext},
};
use spark_pulse_ebpf_common::{
    errno_of, is_err_ptr, RdmaRecord, SYM_IB_UMEM_GET, SYM_MLX5_REG_USER_MR,
    SYM_MLX5_REG_USER_MR_DMABUF,
};

/// `(thread, symbol)` to the length its registration was asked for, set at
/// entry. The symbol is part of the key because the registration functions
/// nest on one thread (`mlx5_ib_reg_user_mr` calls `ib_umem_get`), and one
/// shared slot would hand the inner call the outer's length and then lose it.
#[map]
static LENGTHS: LruHashMap<[u64; 2], u64> = LruHashMap::with_max_entries(8192, 0);

/// 64 KiB: failures only.
#[map]
static EVENTS: RingBuf = RingBuf::with_byte_size(64 * 1024, 0);

// `ib_umem_get(struct ib_device *dev, unsigned long addr, size_t size, int access)`
#[kprobe]
pub fn umem_get_enter(ctx: ProbeContext) -> u32 {
    remember(SYM_IB_UMEM_GET, ctx.arg::<u64>(2));
    0
}

#[kretprobe]
pub fn umem_get_exit(ctx: RetProbeContext) -> u32 {
    finish(SYM_IB_UMEM_GET, ctx.ret::<u64>());
    0
}

// `mlx5_ib_reg_user_mr(struct ib_pd *pd, u64 start, u64 length, u64 virt_addr, ...)`
#[kprobe]
pub fn reg_user_mr_enter(ctx: ProbeContext) -> u32 {
    remember(SYM_MLX5_REG_USER_MR, ctx.arg::<u64>(2));
    0
}

#[kretprobe]
pub fn reg_user_mr_exit(ctx: RetProbeContext) -> u32 {
    finish(SYM_MLX5_REG_USER_MR, ctx.ret::<u64>());
    0
}

// `mlx5_ib_reg_user_mr_dmabuf(struct ib_pd *pd, u64 offset, u64 length, ...)`
#[kprobe]
pub fn reg_dmabuf_enter(ctx: ProbeContext) -> u32 {
    remember(SYM_MLX5_REG_USER_MR_DMABUF, ctx.arg::<u64>(2));
    0
}

#[kretprobe]
pub fn reg_dmabuf_exit(ctx: RetProbeContext) -> u32 {
    finish(SYM_MLX5_REG_USER_MR_DMABUF, ctx.ret::<u64>());
    0
}

#[inline(always)]
fn remember(symbol: u32, length: Option<u64>) {
    let thread = unsafe { bpf_get_current_pid_tgid() };
    let _ = LENGTHS.insert(&[thread, u64::from(symbol)], &length.unwrap_or(0), 0);
}

#[inline(always)]
fn finish(symbol: u32, ret: Option<u64>) {
    let thread = unsafe { bpf_get_current_pid_tgid() };
    let key = [thread, u64::from(symbol)];
    let length = match unsafe { LENGTHS.get(&key) } {
        Some(l) => *l,
        None => 0,
    };
    let _ = LENGTHS.remove(&key);
    let Some(ret) = ret else { return };
    // Success is the common case and costs nothing past this point.
    if !is_err_ptr(ret) {
        return;
    }
    let mut record = RdmaRecord::zeroed();
    record.symbol = symbol;
    record.errno = errno_of(ret);
    record.ktime_ns = unsafe { bpf_ktime_get_ns() };
    record.length = length;
    record.tgid = (thread >> 32) as u32;
    record.tid = thread as u32;
    record.cgroup_id = unsafe { bpf_get_current_cgroup_id() };
    let _ = EVENTS.output(&record, 0);
}

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[link_section = "license"]
#[used]
#[no_mangle]
static LICENSE: [u8; 13] = *b"Dual MIT/GPL\0";
