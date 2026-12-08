//! The OOM-kill probe: `oom:mark_victim`.
//!
//! Two programs (`helper/ebpf/src/oom.rs`) write to one ring buffer, in the
//! layout `spark_pulse_ebpf_common::OomRecord` defines for both sides:
//!
//! * a **tracepoint** program copies the first `DATA_LEN` bytes of the
//!   formatted tracepoint record and the *current* task's tgid and cgroup id.
//!   Where each field of the record is, is read from the running kernel's own
//!   `format` file here (so a kernel that extended the tracepoint with uid, comm
//!   and memory stats is read as far as it goes).
//! * a **raw tracepoint** program is handed the *victim's* `task_struct` and
//!   reports the victim's pid and cgroup id (`task->cgroups->dfl_cgrp->kn->id`,
//!   with member offsets read from the kernel's BTF, [`super::btf`]).
//!
//! **The victim is not the current task.** The current task is whichever one's
//! allocation triggered the OOM killer. The container reported is the victim's:
//! its cgroup id, resolved through the cgroup index, and `/proc/<pid>/cgroup`
//! only as the fallback (no BTF offsets, or the victim's id never arrived). The
//! allocator is kept as `trigger_pid` and `trigger_container_id` when it differs.
//!
//! The two records of one kill are paired by victim pid. Their order is not
//! guaranteed, so a formatted record waits one pass for its victim record.

use super::cgroup::{container_id_of_path, Attribution, Resolver};
use super::{DrainCtx, Handle, Loader, Probe, ProbeEnv, RingSource};
use crate::proto::HostEvent;
use spark_pulse_ebpf_common as common;
use std::collections::{BTreeMap, HashMap};
use std::os::fd::RawFd;
use std::time::{Duration, Instant};

pub const NAME: &str = "ebpf.oom";
pub const KIND: &str = "mem.oom_kill";
/// Matches the `error` end of the severities the other sources use.
pub const SEVERITY: u32 = 3;
pub use common::{DATA_LEN, RECORD_LEN};
/// Records one pass reads at most, so a flood cannot hold the drain thread.
pub const MAX_PER_PASS: usize = 1024;
/// A victim record nobody claimed is forgotten after this long.
const VICTIM_TTL: Duration = Duration::from_secs(10);

/// Where one field of the tracepoint record is.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Field {
    pub offset: usize,
    pub size: usize,
    pub signed: bool,
    /// `__data_loc`: the field holds `(len << 16) | offset` of its bytes.
    pub data_loc: bool,
}

/// The fields of `oom:mark_victim` on the running kernel.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Layout {
    pub pid: Field,
    pub comm: Option<Field>,
    pub total_vm: Option<Field>,
    pub anon_rss: Option<Field>,
    pub file_rss: Option<Field>,
    pub shmem_rss: Option<Field>,
    pub uid: Option<Field>,
    pub pgtables: Option<Field>,
    pub oom_score_adj: Option<Field>,
    /// Whether the memory figures are kilobytes (the print format says `kB`)
    /// rather than pages.
    pub kilobytes: bool,
}

/// Read a tracepoint `format` file. `Err` when it carries no `pid`.
pub fn parse_format(text: &str) -> Result<Layout, String> {
    let mut fields: BTreeMap<String, Field> = BTreeMap::new();
    for line in text.lines() {
        let Some(rest) = line.trim().strip_prefix("field:") else {
            continue;
        };
        let mut parts = rest.split(';').map(str::trim);
        let Some(decl) = parts.next() else { continue };
        let number = |key: &str, parts: &[&str]| {
            parts
                .iter()
                .find_map(|p| p.strip_prefix(key))
                .and_then(|v| v.trim().parse::<usize>().ok())
        };
        let rest: Vec<&str> = parts.collect();
        let (Some(offset), Some(size)) = (number("offset:", &rest), number("size:", &rest)) else {
            continue;
        };
        let signed = number("signed:", &rest) == Some(1);
        let Some(name) = decl
            .split_whitespace()
            .last()
            .map(|t| t.split('[').next().unwrap_or(t).to_string())
        else {
            continue;
        };
        fields.insert(
            name,
            Field {
                offset,
                size,
                signed,
                data_loc: decl.contains("__data_loc"),
            },
        );
    }
    let get = |name: &str| fields.get(name).copied();
    let Some(pid) = get("pid") else {
        return Err("the oom:mark_victim format has no pid field".to_string());
    };
    Ok(Layout {
        pid,
        comm: get("comm"),
        total_vm: get("total_vm"),
        anon_rss: get("anon_rss"),
        file_rss: get("file_rss"),
        shmem_rss: get("shmem_rss"),
        uid: get("uid"),
        pgtables: get("pgtables"),
        oom_score_adj: get("oom_score_adj"),
        kilobytes: text.contains("total-vm=%lukB") || text.contains("rss=%lukB"),
    })
}

fn le(bytes: &[u8]) -> u64 {
    bytes
        .iter()
        .take(8)
        .rev()
        .fold(0u64, |acc, b| (acc << 8) | u64::from(*b))
}

fn slice(data: &[u8], f: Field) -> Option<&[u8]> {
    data.get(f.offset..f.offset.checked_add(f.size)?)
}

fn unsigned(data: &[u8], f: Field) -> Option<u64> {
    slice(data, f).map(le)
}

fn signed(data: &[u8], f: Field) -> Option<i64> {
    let bytes = slice(data, f)?;
    let raw = le(bytes);
    let bits = (bytes.len().min(8) * 8) as u32;
    if bits == 0 || bits >= 64 {
        return Some(raw as i64);
    }
    let shift = 64 - bits;
    Some(((raw << shift) as i64) >> shift)
}

fn text(data: &[u8], f: Field) -> Option<String> {
    let bytes = if f.data_loc {
        let word = unsigned(data, f)?;
        let (offset, len) = ((word & 0xffff) as usize, (word >> 16) as usize);
        data.get(offset..offset.checked_add(len)?)?
    } else {
        slice(data, f)?
    };
    let end = bytes.iter().position(|b| *b == 0).unwrap_or(bytes.len());
    let s = String::from_utf8_lossy(&bytes[..end]).into_owned();
    (!s.is_empty()).then_some(s)
}

/// One ring buffer record, split.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Record<'a> {
    pub kind: u32,
    /// `KIND_VICTIM`: the victim's pid (its thread id).
    pub pid: u32,
    /// `CLOCK_MONOTONIC`, nanoseconds, when the tracepoint fired.
    pub ktime_ns: u64,
    /// `KIND_RECORD`: the current task's tgid, the allocation that triggered
    /// the killer. `KIND_VICTIM`: the victim's tgid.
    pub trigger_pid: u32,
    /// `KIND_RECORD`: the current task's cgroup. `KIND_VICTIM`: the victim's.
    pub cgroup: u64,
    pub data: &'a [u8],
}

/// A ring buffer record's bytes, at the offsets `spark_pulse_ebpf_common` gives.
pub fn parse_record(bytes: &[u8]) -> Result<Record<'_>, String> {
    if bytes.len() < RECORD_LEN {
        return Err(format!(
            "short ring buffer record: {} bytes, wanted {RECORD_LEN}",
            bytes.len()
        ));
    }
    Ok(Record {
        kind: le(&bytes[common::OFF_KIND..common::OFF_KIND + 4]) as u32,
        pid: le(&bytes[common::OFF_PID..common::OFF_PID + 4]) as u32,
        ktime_ns: le(&bytes[common::OFF_KTIME..common::OFF_KTIME + 8]),
        trigger_pid: le(&bytes[common::OFF_TGID..common::OFF_TGID + 4]) as u32,
        cgroup: le(&bytes[common::OFF_CGROUP..common::OFF_CGROUP + 8]),
        data: &bytes[common::OFF_DATA..common::OFF_DATA + DATA_LEN],
    })
}

/// When the event was decoded, on both clocks, so the kernel's monotonic stamp
/// becomes a wall time.
#[derive(Debug, Clone, Copy)]
pub struct Clock {
    pub wall_ms: i64,
    pub mono_ns: u64,
    pub now: Instant,
}

/// The victim pid a formatted record names.
fn victim_pid(record: &Record, layout: &Layout) -> Option<u32> {
    unsigned(record.data, layout.pid).map(|p| p as u32)
}

/// Does the task that triggered the killer differ from the victim? Like with
/// like: the victim's *tgid* (from the BPF walk; its pid when that never
/// arrived) against the trigger's tgid, and nothing to say when both are in
/// the same cgroup.
pub fn trigger_differs(
    trigger_tgid: u32,
    trigger_cgroup: u64,
    victim_pid: u32,
    victim: Option<Victim>,
) -> bool {
    if victim.is_some_and(|v| v.cgroup == trigger_cgroup) {
        return false;
    }
    trigger_tgid != victim.map(|v| v.tgid).unwrap_or(victim_pid)
}

/// What the BPF walk learned of the victim.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Victim {
    pub cgroup: u64,
    pub tgid: u32,
}

/// One kill as a host event. `victim` is the victim's cgroup id and tgid from
/// the BPF walk, when they arrived; without them (or when the id no longer
/// resolves) the victim's `/proc/<pid>/cgroup` answers.
pub fn decode(
    record: &Record,
    victim_walk: Option<Victim>,
    layout: &Layout,
    resolver: &mut Resolver,
    clock: Clock,
    page_size: u64,
) -> Result<HostEvent, String> {
    let data = record.data;
    let victim = victim_pid(record, layout).ok_or("the record is shorter than the pid field")?;
    let mut comm = layout.comm.and_then(|f| text(data, f)).unwrap_or_default();
    if comm.is_empty() {
        comm = std::fs::read_to_string(format!("/proc/{victim}/comm"))
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
    }
    let from_bpf = victim_walk.map(|v| v.cgroup).and_then(|id| {
        resolver
            .path_of_id(id, clock.now)
            .map(|path| (id, container_id_of_path(path), path.to_string()))
    });
    let (attribution, source) = match from_bpf {
        Some((id, Some(container), _)) => (
            Attribution {
                cgroup_id: Some(id),
                container_id: Some(container),
                reason: None,
            },
            "bpf",
        ),
        Some((id, None, path)) => (
            Attribution {
                cgroup_id: Some(id),
                container_id: None,
                reason: Some(format!("not in a container scope ({path})")),
            },
            "bpf",
        ),
        None => (resolver.of_pid(victim), "proc"),
    };
    let mut detail = BTreeMap::new();
    let scale = if layout.kilobytes { 1024 } else { page_size };
    let bytes_of = |f: Option<Field>| {
        f.and_then(|f| unsigned(data, f))
            .map(|n| n.saturating_mul(scale))
    };
    // Best effort: the victim is usually gone by now. Pid 1 in its namespace is
    // the container's keepalive, which is how a run's engine is told from it.
    if let Some(ns) = std::fs::read_to_string(format!("/proc/{victim}/status"))
        .ok()
        .and_then(|status| ns_pid_of(&status))
    {
        detail.insert("ns_pid".to_string(), ns.to_string());
    }
    if let Some(adj) = layout.oom_score_adj.and_then(|f| signed(data, f)) {
        detail.insert("oom_score_adj".to_string(), adj.to_string());
    }
    let parts = [layout.anon_rss, layout.file_rss, layout.shmem_rss];
    if parts.iter().any(Option::is_some) {
        let rss: u64 = parts.iter().filter_map(|f| bytes_of(*f)).sum();
        detail.insert("rss_bytes".to_string(), rss.to_string());
    }
    if let Some(vm) = bytes_of(layout.total_vm) {
        detail.insert("total_vm_bytes".to_string(), vm.to_string());
    }
    if let Some(pg) = bytes_of(layout.pgtables) {
        detail.insert("pgtables_bytes".to_string(), pg.to_string());
    }
    if let Some(uid) = layout.uid.and_then(|f| unsigned(data, f)) {
        detail.insert("uid".to_string(), uid.to_string());
    }
    if trigger_differs(record.trigger_pid, record.cgroup, victim, victim_walk) {
        detail.insert("trigger_pid".to_string(), record.trigger_pid.to_string());
    }
    // The allocator's container, when it is not the victim's.
    let trigger = resolver.of_cgroup_id(record.cgroup, clock.now);
    if let Some(id) = &trigger {
        if attribution.container_id.as_ref() != Some(id) {
            detail.insert("trigger_container_id".to_string(), id.clone());
        }
    }
    if let Some(reason) = &attribution.reason {
        detail.insert("attribution".to_string(), reason.clone());
    }
    detail.insert("attribution_source".to_string(), source.to_string());
    let age_ms = clock.mono_ns.saturating_sub(record.ktime_ns) / 1_000_000;
    Ok(HostEvent {
        time_unix_ms: clock.wall_ms - age_ms as i64,
        source: "helper".to_string(),
        kind: KIND.to_string(),
        severity: SEVERITY,
        pid: victim,
        comm,
        container_id: attribution.container_id.unwrap_or_default(),
        cgroup_id: attribution.cgroup_id.unwrap_or(0),
        detail: detail.into_iter().collect(),
        seq: 0,
    })
}

/// The innermost pid of a process, from `/proc/<pid>/status`'s `NSpid:` line
/// (`NSpid:\t4242\t1`: pid 4242 on the host, 1 in its own namespace).
pub fn ns_pid_of(status: &str) -> Option<u32> {
    status
        .lines()
        .find_map(|l| l.strip_prefix("NSpid:"))
        .and_then(|rest| rest.split_whitespace().last())
        .and_then(|n| n.parse().ok())
}

/// The probe.
pub struct OomProbe;

impl Probe for OomProbe {
    fn name(&self) -> &'static str {
        NAME
    }

    fn capability(&self) -> &'static str {
        NAME
    }

    fn attach(&self, env: &ProbeEnv, loader: &dyn Loader) -> Result<Box<dyn Handle>, String> {
        env.require_ebpf()?;
        let format = env.tracepoint_format("oom", "mark_victim")?;
        let layout = parse_format(&format)?;
        // The victim walk is an addition: a kernel whose BTF lacks a member
        // still gets the probe, attributed through /proc.
        // `trace_mark_victim` takes the victim's task as argument 0 only on the
        // kernels whose tracepoint also reports the task's comm and memory
        // figures (the same change); before that its one argument is a pid, and
        // the raw program would read a pid as a pointer.
        let offsets = if layout.comm.is_none() {
            Err("this kernel's mark_victim does not take the task".to_string())
        } else {
            std::fs::read(&env.btf)
                .map_err(|e| e.to_string())
                .and_then(|btf| super::btf::victim_offsets(&btf))
        };
        let offsets = match offsets {
            Ok(o) => Some(o),
            Err(e) => {
                eprintln!("spark-pulse-helper: ebpf.oom: no victim cgroup walk ({e}); using /proc");
                None
            }
        };
        let source = loader.load_oom(offsets.as_ref())?;
        Ok(Box::new(OomHandle {
            layout,
            expects_victim: source.victim_walk(),
            source,
            page_size: env.page_size,
            victims: HashMap::new(),
            held: Vec::new(),
        }))
    }
}

struct OomHandle {
    layout: Layout,
    source: Box<dyn RingSource>,
    page_size: u64,
    /// The victim walk is attached, so a victim record is coming.
    expects_victim: bool,
    /// Victim pid to its cgroup id, from `KIND_VICTIM` records.
    victims: HashMap<u32, (Victim, Instant)>,
    /// Formatted records that waited a pass for their victim record.
    held: Vec<Vec<u8>>,
}

impl Handle for OomHandle {
    fn raw_fd(&self) -> Option<RawFd> {
        self.source.raw_fd()
    }

    fn drain(&mut self, ctx: &mut DrainCtx) -> Vec<HostEvent> {
        let now = ctx.clock.now;
        let waited = self.held.len();
        let mut candidates = std::mem::take(&mut self.held);
        for _ in 0..MAX_PER_PASS {
            let Some(bytes) = self.source.next_record() else {
                break;
            };
            match parse_record(&bytes) {
                Ok(r) if r.kind == common::KIND_VICTIM => {
                    let walked = Victim {
                        cgroup: r.cgroup,
                        tgid: r.trigger_pid,
                    };
                    self.victims.insert(r.pid, (walked, now));
                }
                Ok(r) if r.kind == common::KIND_RECORD => candidates.push(bytes),
                Ok(r) => eprintln!("spark-pulse-helper: ebpf.oom: record kind {}", r.kind),
                Err(e) => eprintln!("spark-pulse-helper: ebpf.oom: {e}"),
            }
        }
        let mut events = Vec::new();
        for (i, bytes) in candidates.into_iter().enumerate() {
            let Ok(record) = parse_record(&bytes) else {
                continue;
            };
            let walked = victim_pid(&record, &self.layout)
                .and_then(|pid| self.victims.remove(&pid))
                .map(|(v, _)| v);
            if walked.is_none() && self.expects_victim && i >= waited {
                self.held.push(bytes);
                continue;
            }
            match decode(
                &record,
                walked,
                &self.layout,
                ctx.resolver,
                ctx.clock,
                self.page_size,
            ) {
                Ok(event) => events.push(event),
                Err(e) => eprintln!("spark-pulse-helper: ebpf.oom: {e}"),
            }
        }
        self.victims
            .retain(|_, (_, at)| now.saturating_duration_since(*at) < VICTIM_TTL);
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ebpf::btf::VictimOffsets;
    use std::os::unix::fs::MetadataExt;

    /// `oom/mark_victim/format` from a 7.0 kernel, as read on a Spark.
    pub(crate) const FORMAT: &str = "name: mark_victim
ID: 573
format:
\tfield:unsigned short common_type;\toffset:0;\tsize:2;\tsigned:0;
\tfield:unsigned char common_flags;\toffset:2;\tsize:1;\tsigned:0;
\tfield:unsigned char common_preempt_count;\toffset:3;\tsize:1;\tsigned:0;
\tfield:int common_pid;\toffset:4;\tsize:4;\tsigned:1;

\tfield:int pid;\toffset:8;\tsize:4;\tsigned:1;
\tfield:__data_loc char[] comm;\toffset:12;\tsize:4;\tsigned:0;
\tfield:unsigned long total_vm;\toffset:16;\tsize:8;\tsigned:0;
\tfield:unsigned long anon_rss;\toffset:24;\tsize:8;\tsigned:0;
\tfield:unsigned long file_rss;\toffset:32;\tsize:8;\tsigned:0;
\tfield:unsigned long shmem_rss;\toffset:40;\tsize:8;\tsigned:0;
\tfield:uid_t uid;\toffset:48;\tsize:4;\tsigned:0;
\tfield:unsigned long pgtables;\toffset:56;\tsize:8;\tsigned:0;
\tfield:short oom_score_adj;\toffset:64;\tsize:2;\tsigned:1;

print fmt: \"pid=%d comm=%s total-vm=%lukB anon-rss=%lukB file-rss:%lukB shmem-rss:%lukB uid=%u pgtables=%lukB oom_score_adj=%hd\", REC->pid, __get_str(comm), REC->total_vm, REC->anon_rss, REC->file_rss, REC->shmem_rss, REC->uid, REC->pgtables, REC->oom_score_adj
";

    /// An older kernel: the tracepoint carries a pid and a comm and nothing else.
    const OLD_FORMAT: &str = "name: mark_victim
format:
\tfield:int common_pid;\toffset:4;\tsize:4;\tsigned:1;

\tfield:int pid;\toffset:8;\tsize:4;\tsigned:1;
\tfield:char comm[16];\toffset:12;\tsize:16;\tsigned:1;

print fmt: \"pid=%d\", REC->pid
";

    const DOCKER: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const OTHER: &str = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789";

    fn walked(cgroup: u64) -> Victim {
        Victim { cgroup, tgid: 4242 }
    }

    fn clock() -> Clock {
        Clock {
            wall_ms: 1_700_000_100_000,
            mono_ns: 5_000_000_000,
            now: Instant::now(),
        }
    }

    /// The ring buffer bytes of a formatted record, as the program writes them.
    pub(crate) fn record(trigger_pid: u32, trigger_cgroup: u64, data: &[u8]) -> Vec<u8> {
        let mut r = common::OomRecord::zeroed();
        r.kind = common::KIND_RECORD;
        r.ktime_ns = 4_000_000_000; // 1 s before `clock`
        r.tgid = trigger_pid;
        r.tid = trigger_pid;
        r.cgroup_id = trigger_cgroup;
        r.data[..data.len()].copy_from_slice(data);
        r.as_bytes().to_vec()
    }

    /// The victim record the raw tracepoint writes.
    pub(crate) fn victim_record(pid: u32, cgroup: u64) -> Vec<u8> {
        victim_record_of(pid, pid, cgroup)
    }

    pub(crate) fn victim_record_of(pid: u32, tgid: u32, cgroup: u64) -> Vec<u8> {
        let mut r = common::OomRecord::zeroed();
        r.kind = common::KIND_VICTIM;
        r.pid = pid;
        r.tgid = tgid;
        r.cgroup_id = cgroup;
        r.as_bytes().to_vec()
    }

    /// A `mark_victim` record for `victim` as 7.0 lays it out.
    pub(crate) fn victim_data(victim: i32, comm: &str) -> Vec<u8> {
        let mut d = vec![0u8; 80];
        d[8..12].copy_from_slice(&victim.to_le_bytes());
        // __data_loc: 8 bytes of comm at offset 72.
        let word: u32 = (8 << 16) | 72;
        d[12..16].copy_from_slice(&word.to_le_bytes());
        d[16..24].copy_from_slice(&4_000_000u64.to_le_bytes()); // total_vm kB
        d[24..32].copy_from_slice(&3_000_000u64.to_le_bytes()); // anon
        d[32..40].copy_from_slice(&100u64.to_le_bytes()); // file
        d[40..48].copy_from_slice(&20u64.to_le_bytes()); // shmem
        d[48..52].copy_from_slice(&1000u32.to_le_bytes());
        d[56..64].copy_from_slice(&9000u64.to_le_bytes());
        d[64..66].copy_from_slice(&(-998i16).to_le_bytes());
        let name = comm.as_bytes();
        d[72..72 + name.len().min(8)].copy_from_slice(&name[..name.len().min(8)]);
        d
    }

    /// Two containers in a scratch cgroupfs and procfs: the victim's (pid 4242)
    /// and the allocator's (pid 777). Returns their cgroup ids.
    fn resolver(dir: &std::path::Path) -> (Resolver, u64, u64) {
        let cg = dir.join("cgroup");
        let proc = dir.join("proc");
        let victim_dir = cg.join(format!("system.slice/docker-{DOCKER}.scope"));
        let alloc_dir = cg.join(format!("system.slice/docker-{OTHER}.scope"));
        std::fs::create_dir_all(&victim_dir).unwrap();
        std::fs::create_dir_all(&alloc_dir).unwrap();
        for (pid, id) in [(4242, DOCKER), (777, OTHER)] {
            let p = proc.join(pid.to_string());
            std::fs::create_dir_all(&p).unwrap();
            std::fs::write(
                p.join("cgroup"),
                format!("0::/system.slice/docker-{id}.scope\n"),
            )
            .unwrap();
        }
        let victim_cg = std::fs::metadata(&victim_dir).unwrap().ino();
        let alloc_cg = std::fs::metadata(&alloc_dir).unwrap().ino();
        (Resolver::new(&cg, &proc), victim_cg, alloc_cg)
    }

    #[test]
    fn the_format_file_gives_every_field_of_a_current_kernel() {
        let l = parse_format(FORMAT).unwrap();
        assert_eq!(l.pid.offset, 8);
        assert!(l.comm.unwrap().data_loc);
        assert_eq!(l.oom_score_adj.unwrap().size, 2);
        assert!(l.oom_score_adj.unwrap().signed);
        assert!(l.kilobytes);
    }

    #[test]
    fn an_older_format_gives_a_pid_and_a_fixed_comm_only() {
        let l = parse_format(OLD_FORMAT).unwrap();
        assert!(!l.comm.unwrap().data_loc);
        assert!(l.total_vm.is_none() && l.oom_score_adj.is_none() && l.uid.is_none());
        assert!(parse_format("name: x\nformat:\n").is_err());
    }

    /// The record the BPF programs write and the one the helper reads are one
    /// struct (`spark_pulse_ebpf_common`); this holds the reader to its offsets
    /// and size, and a record built through the struct to what it parses.
    #[test]
    fn the_userspace_and_bpf_layouts_agree() {
        assert_eq!(RECORD_LEN, std::mem::size_of::<common::OomRecord>());
        assert_eq!(RECORD_LEN, 160);
        assert_eq!(
            [
                common::OFF_KIND,
                common::OFF_PID,
                common::OFF_KTIME,
                common::OFF_TGID,
                common::OFF_CGROUP,
                common::OFF_DATA
            ],
            [0, 4, 8, 16, 24, 32]
        );
        let mut r = common::OomRecord::zeroed();
        r.kind = common::KIND_VICTIM;
        r.pid = 0x1122_3344;
        r.ktime_ns = 0x0102_0304_0506_0708;
        r.tgid = 0x5566_7788;
        r.cgroup_id = 0x1111_2222_3333_4444;
        r.data[0] = 9;
        r.data[DATA_LEN - 1] = 7;
        let bytes = r.as_bytes();
        assert_eq!(bytes.len(), RECORD_LEN);
        let parsed = parse_record(bytes).unwrap();
        assert_eq!(parsed.kind, common::KIND_VICTIM);
        assert_eq!(parsed.pid, 0x1122_3344);
        assert_eq!(parsed.ktime_ns, 0x0102_0304_0506_0708);
        assert_eq!(parsed.trigger_pid, 0x5566_7788);
        assert_eq!(parsed.cgroup, 0x1111_2222_3333_4444);
        assert_eq!((parsed.data[0], parsed.data[DATA_LEN - 1]), (9, 7));
    }

    #[test]
    fn the_victims_cgroup_id_attributes_the_kill_not_the_task_that_triggered_it() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, victim_cg, alloc_cg) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        // Task 777 (container OTHER) allocates; 4242 (container DOCKER) dies.
        let bytes = record(777, alloc_cg, &victim_data(4242, "python3"));
        let rec = parse_record(&bytes).unwrap();
        let event = decode(
            &rec,
            Some(walked(victim_cg)),
            &layout,
            &mut r,
            clock(),
            4096,
        )
        .unwrap();
        assert_eq!(event.kind, "mem.oom_kill");
        assert_eq!(event.pid, 4242);
        assert_eq!(event.comm, "python3");
        assert_eq!(event.container_id, DOCKER);
        assert_eq!(event.cgroup_id, victim_cg);
        let d = &event.detail;
        assert_eq!(d["attribution_source"], "bpf");
        assert_eq!(d["oom_score_adj"], "-998");
        assert_eq!(
            d["rss_bytes"],
            ((3_000_000u64 + 100 + 20) * 1024).to_string()
        );
        assert_eq!(d["total_vm_bytes"], (4_000_000u64 * 1024).to_string());
        assert_eq!(d["trigger_pid"], "777");
        assert_eq!(d["trigger_container_id"], OTHER);
        assert!(!d.contains_key("attribution"));
        // The kernel's stamp is a second before the decode.
        assert_eq!(event.time_unix_ms, 1_700_000_099_000);
    }

    #[test]
    fn a_victim_cgroup_that_does_not_resolve_falls_back_to_proc() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, _, alloc_cg) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        let bytes = record(777, alloc_cg, &victim_data(4242, "python3"));
        let rec = parse_record(&bytes).unwrap();
        // An id no cgroup has, and no id at all: both read /proc/<pid>/cgroup.
        for id in [Some(walked(u64::MAX)), None] {
            let event = decode(&rec, id, &layout, &mut r, clock(), 4096).unwrap();
            assert_eq!(event.container_id, DOCKER);
            assert_eq!(event.detail["attribution_source"], "proc");
        }
    }

    #[test]
    fn a_self_inflicted_kill_names_no_trigger() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, victim_cg, _) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        let bytes = record(4242, victim_cg, &victim_data(4242, "python3"));
        let rec = parse_record(&bytes).unwrap();
        let event = decode(
            &rec,
            Some(walked(victim_cg)),
            &layout,
            &mut r,
            clock(),
            4096,
        )
        .unwrap();
        assert_eq!(event.container_id, DOCKER);
        assert!(!event.detail.contains_key("trigger_pid"));
        assert!(!event.detail.contains_key("trigger_container_id"));
    }

    #[test]
    fn a_victim_already_gone_keeps_pid_and_comm_and_a_reason() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, _, alloc_cg) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        let bytes = record(777, alloc_cg, &victim_data(31337, "worker"));
        let rec = parse_record(&bytes).unwrap();
        let event = decode(&rec, None, &layout, &mut r, clock(), 4096).unwrap();
        assert_eq!((event.pid, event.comm.as_str()), (31337, "worker"));
        assert_eq!(event.container_id, "");
        assert!(event.detail["attribution"].contains("/proc/31337/cgroup"));
    }

    #[test]
    fn pages_are_scaled_when_the_print_format_is_not_kilobytes() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, _, _) = resolver(dir.path());
        let mut layout = parse_format(FORMAT).unwrap();
        layout.kilobytes = false;
        let bytes = record(4242, 0, &victim_data(4242, "python3"));
        let rec = parse_record(&bytes).unwrap();
        let event = decode(&rec, None, &layout, &mut r, clock(), 16384).unwrap();
        assert_eq!(
            event.detail["total_vm_bytes"],
            (4_000_000u64 * 16384).to_string()
        );
    }

    #[test]
    fn a_truncated_record_is_an_error_not_a_panic() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, _, _) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        assert!(parse_record(&[1, 2, 3]).is_err());
        // A layout whose pid lies past what was copied.
        let mut far = layout.clone();
        far.pid.offset = DATA_LEN + 10;
        let bytes = record(1, 0, &victim_data(4242, "x"));
        let rec = parse_record(&bytes).unwrap();
        assert!(decode(&rec, None, &far, &mut r, clock(), 4096).is_err());
    }

    /// A ring buffer that hands out scripted batches, one per pass: `None`
    /// ends a pass, and the next call loads the next batch.
    struct Batches {
        queue: std::collections::VecDeque<Vec<Vec<u8>>>,
        current: Vec<Vec<u8>>,
        need_load: bool,
    }

    impl RingSource for Batches {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            if self.need_load {
                self.current = self.queue.pop_front().unwrap_or_default();
                self.current.reverse();
                self.need_load = false;
            }
            let next = self.current.pop();
            if next.is_none() {
                self.need_load = true;
            }
            next
        }
        fn victim_walk(&self) -> bool {
            true
        }
    }

    fn handle(batches: Vec<Vec<Vec<u8>>>) -> OomHandle {
        OomHandle {
            layout: parse_format(FORMAT).unwrap(),
            source: Box::new(Batches {
                queue: batches.into(),
                current: Vec::new(),
                need_load: true,
            }),
            page_size: 4096,
            expects_victim: true,
            victims: HashMap::new(),
            held: Vec::new(),
        }
    }

    fn pass(h: &mut OomHandle, r: &mut Resolver) -> Vec<HostEvent> {
        let mut ctx = DrainCtx {
            resolver: r,
            clock: clock(),
        };
        h.drain(&mut ctx)
    }

    #[test]
    fn the_victim_record_pairs_with_its_formatted_record_in_either_order() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, victim_cg, alloc_cg) = resolver(dir.path());
        let formatted = record(777, alloc_cg, &victim_data(4242, "python3"));
        let victim = victim_record(4242, victim_cg);
        for batch in [
            vec![victim.clone(), formatted.clone()],
            vec![formatted.clone(), victim.clone()],
        ] {
            let mut h = handle(vec![batch]);
            let events = pass(&mut h, &mut r);
            assert_eq!(events.len(), 1);
            assert_eq!(events[0].container_id, DOCKER);
            assert_eq!(events[0].detail["attribution_source"], "bpf");
        }
    }

    #[test]
    fn a_formatted_record_waits_one_pass_for_a_victim_record_that_straddles_the_drain() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, victim_cg, alloc_cg) = resolver(dir.path());
        let formatted = record(777, alloc_cg, &victim_data(4242, "python3"));
        let mut h = handle(vec![vec![formatted], vec![victim_record(4242, victim_cg)]]);
        assert!(
            pass(&mut h, &mut r).is_empty(),
            "held for its victim record"
        );
        let events = pass(&mut h, &mut r);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].detail["attribution_source"], "bpf");
    }

    #[test]
    fn a_formatted_record_whose_victim_never_arrives_is_emitted_through_proc() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, _, alloc_cg) = resolver(dir.path());
        let formatted = record(777, alloc_cg, &victim_data(4242, "python3"));
        let mut h = handle(vec![vec![formatted], vec![]]);
        assert!(pass(&mut h, &mut r).is_empty());
        let events = pass(&mut h, &mut r);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].container_id, DOCKER);
        assert_eq!(events[0].detail["attribution_source"], "proc");
    }

    #[test]
    fn one_pass_reads_at_most_the_cap() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, _, alloc_cg) = resolver(dir.path());
        let formatted = record(777, alloc_cg, &victim_data(4242, "python3"));
        let mut h = handle(vec![vec![formatted; MAX_PER_PASS + 50]]);
        h.expects_victim = false;
        let events = pass(&mut h, &mut r);
        assert_eq!(events.len(), MAX_PER_PASS);
        // The rest are still in the buffer for the next pass.
        assert_eq!(pass(&mut h, &mut r).len(), 50);
    }

    #[test]
    fn the_trigger_is_compared_by_tgid_and_skipped_inside_one_cgroup() {
        let v = |cgroup, tgid| Some(Victim { cgroup, tgid });
        // A victim thread (tid 4250) of the triggering process (tgid 4242).
        assert!(!trigger_differs(4242, 7, 4250, v(8, 4242)));
        // Another process, another cgroup.
        assert!(trigger_differs(777, 7, 4250, v(8, 4242)));
        // Another process in the same cgroup: nothing to say.
        assert!(!trigger_differs(777, 8, 4250, v(8, 4242)));
        // No walk: the pid stands in for the tgid.
        assert!(!trigger_differs(4250, 7, 4250, None));
        assert!(trigger_differs(777, 7, 4250, None));
    }

    #[test]
    fn a_kernel_whose_mark_victim_takes_a_pid_gets_no_raw_victim_program() {
        let dir = tempfile::tempdir().unwrap();
        let tp = dir.path().join("tracing/events/oom/mark_victim");
        std::fs::create_dir_all(&tp).unwrap();
        std::fs::write(tp.join("format"), OLD_FORMAT).unwrap();
        std::fs::write(dir.path().join("vmlinux"), b"BTF").unwrap();
        std::fs::write(
            dir.path().join("status"),
            format!("CapEff:\t{:016x}\n", (1u64 << 38) | (1 << 39)),
        )
        .unwrap();
        let env = ProbeEnv {
            btf: dir.path().join("vmlinux"),
            tracefs: vec![dir.path().join("tracing")],
            proc_status: dir.path().join("status"),
            infiniband: dir.path().join("infiniband"),
            page_size: 4096,
        };
        let seen = std::sync::Mutex::new(None);
        struct Seen<'a>(&'a std::sync::Mutex<Option<bool>>);
        impl Loader for Seen<'_> {
            fn load_oom(
                &self,
                offsets: Option<&VictimOffsets>,
            ) -> Result<Box<dyn RingSource>, String> {
                *self.0.lock().unwrap() = Some(offsets.is_some());
                Err("stop".to_string())
            }
        }
        let _ = OomProbe.attach(&env, &Seen(&seen));
        assert_eq!(*seen.lock().unwrap(), Some(false));
    }

    #[test]
    fn the_namespace_pid_is_the_last_nspid_field() {
        assert_eq!(
            ns_pid_of("Name:\tx\nNSpid:\t4242\t1\nPid:\t4242\n"),
            Some(1)
        );
        assert_eq!(ns_pid_of("NSpid:\t77\n"), Some(77));
        assert_eq!(ns_pid_of("Name:\tx\n"), None);
    }
}
