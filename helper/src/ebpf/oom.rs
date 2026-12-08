//! The OOM-kill probe: `oom:mark_victim`.
//!
//! The kernel program (`helper/ebpf/`) does the least a program can: on the
//! tracepoint it copies the first [`DATA_LEN`] bytes of the tracepoint record
//! and the *current* task's tgid and cgroup id into the ring buffer. Everything
//! else is here, in userspace, where it can be tested and where the running
//! kernel's own `format` file says where each field is (so a kernel that
//! extended the tracepoint with uid, comm and memory stats is read as far as it
//! goes, and one that did not gives a pid and a comm).
//!
//! **The victim is not the current task.** At `mark_victim` the current task is
//! whichever one's allocation triggered the OOM killer; the victim is the
//! tracepoint's `pid`. The container reported is the victim's, resolved from
//! `/proc/<pid>/cgroup`; the allocator's pid and container are kept as
//! `trigger_pid` and `trigger_container_id` when they differ.

use super::cgroup::Resolver;
use super::{DrainCtx, Handle, Loader, Probe, ProbeEnv, RingSource};
use crate::proto::HostEvent;
use std::collections::BTreeMap;

pub const NAME: &str = "ebpf.oom";
pub const KIND: &str = "mem.oom_kill";
/// Matches the `error` end of the severities the other sources use.
pub const SEVERITY: u32 = 3;
/// How much of the tracepoint record the program copies.
pub const DATA_LEN: usize = 128;
/// The ring buffer record (`helper/ebpf/src/main.rs`, `OomRecord`).
pub const RECORD_LEN: usize = 24 + DATA_LEN;
/// The ring buffer's size: a power-of-two multiple of the page size.
pub const RING_BYTES: u32 = 256 * 1024;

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

/// What the program wrote into the ring buffer for one kill.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Record<'a> {
    /// `CLOCK_MONOTONIC`, nanoseconds, when the tracepoint fired.
    pub ktime_ns: u64,
    /// The current task's process id: the allocation that triggered the killer.
    pub trigger_pid: u32,
    pub trigger_cgroup: u64,
    pub data: &'a [u8],
}

/// The ring buffer record's bytes: `ktime u64, tgid u32, tid u32, cgroup u64,
/// data [u8; DATA_LEN]`, little-endian.
pub fn parse_record(bytes: &[u8]) -> Result<Record<'_>, String> {
    if bytes.len() < RECORD_LEN {
        return Err(format!(
            "short ring buffer record: {} bytes, wanted {RECORD_LEN}",
            bytes.len()
        ));
    }
    Ok(Record {
        ktime_ns: le(&bytes[0..8]),
        trigger_pid: le(&bytes[8..12]) as u32,
        trigger_cgroup: le(&bytes[16..24]),
        data: &bytes[24..RECORD_LEN],
    })
}

/// When the event was decoded, on both clocks, so the kernel's monotonic stamp
/// becomes a wall time.
#[derive(Debug, Clone, Copy)]
pub struct Clock {
    pub wall_ms: i64,
    pub mono_ns: u64,
    pub now: std::time::Instant,
}

/// One kill as a host event.
pub fn decode(
    bytes: &[u8],
    layout: &Layout,
    resolver: &mut Resolver,
    clock: Clock,
    page_size: u64,
) -> Result<HostEvent, String> {
    let record = parse_record(bytes)?;
    let data = record.data;
    let victim =
        unsigned(data, layout.pid).ok_or("the record is shorter than the pid field")? as u32;
    let mut comm = layout.comm.and_then(|f| text(data, f)).unwrap_or_default();
    if comm.is_empty() {
        comm = std::fs::read_to_string(format!("/proc/{victim}/comm"))
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
    }
    let attribution = resolver.of_pid(victim);
    let mut detail = BTreeMap::new();
    let scale = if layout.kilobytes { 1024 } else { page_size };
    let bytes_of = |f: Option<Field>| {
        f.and_then(|f| unsigned(data, f))
            .map(|n| n.saturating_mul(scale))
    };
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
    if record.trigger_pid != victim {
        detail.insert("trigger_pid".to_string(), record.trigger_pid.to_string());
    }
    let trigger = resolver.of_cgroup_id(record.trigger_cgroup, clock.now);
    if let Some(id) = &trigger {
        if attribution.container_id.as_ref() != Some(id) {
            detail.insert("trigger_container_id".to_string(), id.clone());
        }
    }
    if let Some(reason) = &attribution.reason {
        detail.insert("attribution".to_string(), reason.clone());
    }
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
        let source = loader.load_oom()?;
        Ok(Box::new(OomHandle {
            layout,
            source,
            page_size: env.page_size,
        }))
    }
}

struct OomHandle {
    layout: Layout,
    source: Box<dyn RingSource>,
    page_size: u64,
}

impl Handle for OomHandle {
    fn drain(&mut self, ctx: &mut DrainCtx) -> Vec<HostEvent> {
        let mut events = Vec::new();
        while let Some(bytes) = self.source.next_record() {
            match decode(
                &bytes,
                &self.layout,
                ctx.resolver,
                ctx.clock,
                self.page_size,
            ) {
                Ok(event) => events.push(event),
                Err(e) => eprintln!("spark-pulse-helper: ebpf.oom: {e}"),
            }
        }
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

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

    fn clock() -> Clock {
        Clock {
            wall_ms: 1_700_000_100_000,
            mono_ns: 5_000_000_000,
            now: Instant::now(),
        }
    }

    /// The ring buffer bytes for one kill, the way the program writes them.
    pub(crate) fn record(trigger_pid: u32, trigger_cgroup: u64, data: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(&4_000_000_000u64.to_le_bytes()); // 1 s before `clock`
        out.extend_from_slice(&trigger_pid.to_le_bytes());
        out.extend_from_slice(&trigger_pid.to_le_bytes());
        out.extend_from_slice(&trigger_cgroup.to_le_bytes());
        let mut padded = data.to_vec();
        padded.resize(DATA_LEN, 0);
        out.extend_from_slice(&padded);
        assert_eq!(out.len(), RECORD_LEN);
        out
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
        use std::os::unix::fs::MetadataExt;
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

    #[test]
    fn the_victim_is_attributed_not_the_task_that_triggered_the_kill() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, victim_cg, alloc_cg) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        // Task 777 (container OTHER) allocates; 4242 (container DOCKER) dies.
        let bytes = record(777, alloc_cg, &victim_data(4242, "python3"));
        let event = decode(&bytes, &layout, &mut r, clock(), 4096).unwrap();
        assert_eq!(event.kind, "mem.oom_kill");
        assert_eq!(event.pid, 4242);
        assert_eq!(event.comm, "python3");
        assert_eq!(event.container_id, DOCKER);
        assert_eq!(event.cgroup_id, victim_cg);
        let d = &event.detail;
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
    fn a_self_inflicted_kill_names_no_trigger() {
        let dir = tempfile::tempdir().unwrap();
        let (mut r, victim_cg, _) = resolver(dir.path());
        let layout = parse_format(FORMAT).unwrap();
        let bytes = record(4242, victim_cg, &victim_data(4242, "python3"));
        let event = decode(&bytes, &layout, &mut r, clock(), 4096).unwrap();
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
        let event = decode(&bytes, &layout, &mut r, clock(), 4096).unwrap();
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
        let event = decode(&bytes, &layout, &mut r, clock(), 16384).unwrap();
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
        assert!(decode(&[1, 2, 3], &layout, &mut r, clock(), 4096).is_err());
        // A layout whose pid lies past what was copied.
        let mut far = layout.clone();
        far.pid.offset = DATA_LEN + 10;
        let bytes = record(1, 0, &victim_data(4242, "x"));
        assert!(decode(&bytes, &far, &mut r, clock(), 4096).is_err());
    }
}
