//! RDMA memory-registration failures (#257): experimental, symbol-gated.
//!
//! A registration that fails with `ENOMEM` is how a node whose memory the
//! fabric cannot pin shows itself to NCCL (`reg_mr` failing on a peer after a
//! kernel regression), and the first anyone knew was a log read afterwards. The
//! kernel functions that fail are internal and move between versions, so this
//! probe is **gated on the kernel's own BTF**: each function is attached only
//! if BTF names it, and a kernel without `ib_umem_get` reports
//! `ebpf.rdma unavailable: symbol ib_umem_get not found in kernel BTF` and
//! nothing else happens. It is also **off unless the node has RoCE links**: a
//! node with no RDMA device loads nothing from this family.
//!
//! Only a failed registration writes anything (a successful one is a map
//! lookup in the kernel and no record), so the volume is that of the failures.
//! A single failing `reg_mr` fails in the pinning function and again in the
//! driver function that called it: those records are one event here, naming
//! every function it failed in.

use super::btf;
use super::cgroup::Resolver;
use super::oom::Clock;
use super::{DrainCtx, Handle, Loader, Probe, ProbeEnv, RingSource};
use crate::proto::HostEvent;
use spark_pulse_ebpf_common as common;
use std::collections::BTreeMap;
use std::os::fd::RawFd;
use std::path::Path;

pub const NAME: &str = "ebpf.rdma";
pub const KIND: &str = "net.rdma_reg_mr_failed";
/// An error: the registration did not happen.
pub const SEVERITY: u32 = 3;
/// Records one pass reads at most.
pub const MAX_PER_PASS: usize = 256;
/// Two failures of one thread with one errno this close are one registration
/// failing at two levels of the call.
pub const MERGE_NS: u64 = 50_000_000;

/// A kernel function the probe can attach to, and the programs that do it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Target {
    pub function: &'static str,
    pub enter: &'static str,
    pub exit: &'static str,
    pub symbol: u32,
    /// Without this one the probe is unavailable; the others are an addition.
    pub required: bool,
}

pub const TARGETS: [Target; 3] = [
    Target {
        function: "ib_umem_get",
        enter: "umem_get_enter",
        exit: "umem_get_exit",
        symbol: common::SYM_IB_UMEM_GET,
        required: true,
    },
    Target {
        function: "mlx5_ib_reg_user_mr",
        enter: "reg_user_mr_enter",
        exit: "reg_user_mr_exit",
        symbol: common::SYM_MLX5_REG_USER_MR,
        required: false,
    },
    Target {
        function: "mlx5_ib_reg_user_mr_dmabuf",
        enter: "reg_dmabuf_enter",
        exit: "reg_dmabuf_exit",
        symbol: common::SYM_MLX5_REG_USER_MR_DMABUF,
        required: false,
    },
];

/// The function behind a record's `symbol`.
pub fn function_of(symbol: u32) -> &'static str {
    TARGETS
        .iter()
        .find(|t| t.symbol == symbol)
        .map(|t| t.function)
        .unwrap_or("unknown")
}

/// Whether this node has a RoCE link: an RDMA device with a port whose link
/// layer is Ethernet (or one that does not say, which is read as RoCE since an
/// InfiniBand port always does).
pub fn has_roce(infiniband: &Path) -> bool {
    let Ok(devices) = std::fs::read_dir(infiniband) else {
        return false;
    };
    for device in devices.flatten() {
        let ports = device.path().join("ports");
        let Ok(ports) = std::fs::read_dir(&ports) else {
            // A device that lists no ports: present is all that is known.
            return true;
        };
        for port in ports.flatten() {
            match std::fs::read_to_string(port.path().join("link_layer")) {
                Ok(layer) if layer.trim().eq_ignore_ascii_case("InfiniBand") => {}
                _ => return true,
            }
        }
    }
    false
}

/// Which of `names` the running kernel's BTF (vmlinux and every module's) names
/// as a function.
pub fn symbols_in_btf(btf_path: &Path, names: &[&str]) -> Result<Vec<String>, String> {
    let kernel = std::fs::read(btf_path).map_err(|e| format!("{}: {e}", btf_path.display()))?;
    let base_len = btf::string_section_len(&kernel)?;
    let mut found = btf::functions_named(&kernel, 0, names)?;
    if found.len() == names.len() {
        return Ok(found);
    }
    // The module BTFs sit beside vmlinux and are split against it.
    if let Some(dir) = btf_path.parent() {
        let own = btf_path.file_name();
        if let Ok(entries) = std::fs::read_dir(dir) {
            let mut files: Vec<_> = entries.flatten().map(|e| e.path()).collect();
            files.sort();
            for path in files {
                if path.file_name() == own {
                    continue;
                }
                let Ok(module) = std::fs::read(&path) else {
                    continue;
                };
                if let Ok(here) = btf::functions_named(&module, base_len, names) {
                    for name in here {
                        if !found.contains(&name) {
                            found.push(name);
                        }
                    }
                }
                if found.len() == names.len() {
                    break;
                }
            }
        }
    }
    Ok(found)
}

/// The targets to attach on this host, or why the probe cannot run.
pub fn plan(env: &ProbeEnv) -> Result<Vec<Target>, String> {
    if !has_roce(&env.infiniband) {
        return Err(format!(
            "not applicable: this node has no RoCE links (no RDMA device under {})",
            env.infiniband.display()
        ));
    }
    env.require_ebpf()?;
    let names: Vec<&str> = TARGETS.iter().map(|t| t.function).collect();
    let found = symbols_in_btf(&env.btf, &names)?;
    let mut chosen = Vec::new();
    for target in TARGETS {
        if found.iter().any(|f| f == target.function) {
            chosen.push(target);
        } else if target.required {
            return Err(format!(
                "symbol {} not found in kernel BTF",
                target.function
            ));
        }
    }
    Ok(chosen)
}

/// One failed registration, as a program wrote it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    pub symbol: u32,
    pub errno: u32,
    pub ktime_ns: u64,
    pub length: u64,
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
pub fn parse_record(bytes: &[u8]) -> Result<Failure, String> {
    if bytes.len() < common::RDMA_RECORD_LEN {
        return Err(format!(
            "short rdma record: {} bytes, wanted {}",
            bytes.len(),
            common::RDMA_RECORD_LEN
        ));
    }
    let word = |off: usize, len: usize| le(&bytes[off..off + len]);
    Ok(Failure {
        symbol: word(common::RDMA_OFF_SYMBOL, 4) as u32,
        errno: word(common::RDMA_OFF_ERRNO, 4) as u32,
        ktime_ns: word(common::RDMA_OFF_KTIME, 8),
        length: word(common::RDMA_OFF_LENGTH, 8),
        tgid: word(common::RDMA_OFF_TGID, 4) as u32,
        tid: word(common::RDMA_OFF_TID, 4) as u32,
        cgroup_id: word(common::RDMA_OFF_CGROUP, 8),
    })
}

/// The name of an errno a registration can fail with; empty when it is not one
/// of the few worth naming.
pub fn errno_name(errno: u32) -> &'static str {
    match errno {
        1 => "EPERM",
        4 => "EINTR",
        7 => "E2BIG",
        11 => "EAGAIN",
        12 => "ENOMEM",
        13 => "EACCES",
        14 => "EFAULT",
        16 => "EBUSY",
        22 => "EINVAL",
        28 => "ENOSPC",
        95 => "EOPNOTSUPP",
        524 => "ENOTSUPP",
        _ => "",
    }
}

/// Records that are one registration failing at two levels of the call, grouped.
/// Each group is in time order, so its first record is the innermost function.
pub fn group(mut failures: Vec<Failure>) -> Vec<Vec<Failure>> {
    failures.sort_by_key(|f| f.ktime_ns);
    let mut groups: Vec<Vec<Failure>> = Vec::new();
    for failure in failures {
        let joined = groups.iter_mut().find(|g| {
            g.last().is_some_and(|last| {
                last.tid == failure.tid
                    && last.errno == failure.errno
                    && failure.ktime_ns.saturating_sub(last.ktime_ns) <= MERGE_NS
            })
        });
        match joined {
            Some(g) => g.push(failure),
            None => groups.push(vec![failure]),
        }
    }
    groups
}

/// One failure (possibly seen at several levels) as a host event.
pub fn to_event(group: &[Failure], resolver: &mut Resolver, clock: Clock) -> HostEvent {
    let first = &group[0];
    let length = group.iter().map(|f| f.length).max().unwrap_or(0);
    let comm = std::fs::read_to_string(format!("/proc/{}/comm", first.tid))
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    let container = resolver.of_cgroup_id(first.cgroup_id, clock.now);
    let mut detail = BTreeMap::new();
    detail.insert("errno".to_string(), first.errno.to_string());
    let name = errno_name(first.errno);
    if !name.is_empty() {
        detail.insert("errno_name".to_string(), name.to_string());
    }
    detail.insert("length_bytes".to_string(), length.to_string());
    detail.insert(
        "functions".to_string(),
        group
            .iter()
            .map(|f| function_of(f.symbol))
            .collect::<Vec<_>>()
            .join(","),
    );
    let age_ms = clock.mono_ns.saturating_sub(first.ktime_ns) / 1_000_000;
    HostEvent {
        time_unix_ms: clock.wall_ms - age_ms as i64,
        source: "helper".to_string(),
        kind: KIND.to_string(),
        severity: SEVERITY,
        pid: first.tgid,
        comm,
        container_id: container.unwrap_or_default(),
        cgroup_id: first.cgroup_id,
        detail: detail.into_iter().collect(),
        seq: 0,
    }
}

/// The probe.
pub struct RdmaProbe;

impl Probe for RdmaProbe {
    fn name(&self) -> &'static str {
        NAME
    }

    fn capability(&self) -> &'static str {
        NAME
    }

    fn attach(&self, env: &ProbeEnv, loader: &dyn Loader) -> Result<Box<dyn Handle>, String> {
        let targets = plan(env)?;
        let source = loader.load_rdma(&targets)?;
        Ok(Box::new(RdmaHandle {
            source,
            held: Vec::new(),
        }))
    }
}

struct RdmaHandle {
    source: Box<dyn RingSource>,
    /// Failures that waited a pass in case their other level arrives.
    held: Vec<Failure>,
}

impl Handle for RdmaHandle {
    fn raw_fd(&self) -> Option<RawFd> {
        self.source.raw_fd()
    }

    fn drain(&mut self, ctx: &mut DrainCtx) -> Vec<HostEvent> {
        let waited = std::mem::take(&mut self.held);
        let old_tids: Vec<(u32, u32)> = waited.iter().map(|f| (f.tid, f.errno)).collect();
        let mut all = waited;
        for _ in 0..MAX_PER_PASS {
            let Some(bytes) = self.source.next_record() else {
                break;
            };
            match parse_record(&bytes) {
                Ok(f) => all.push(f),
                Err(e) => eprintln!("spark-pulse-helper: {NAME}: {e}"),
            }
        }
        let mut events = Vec::new();
        for g in group(all) {
            // A group of only new records waits one pass for its other level;
            // one that already waited (or grew past a held record) is emitted.
            let waited = g.iter().any(|f| old_tids.contains(&(f.tid, f.errno)));
            if waited || g.len() > 1 {
                events.push(to_event(&g, ctx.resolver, ctx.clock));
            } else {
                self.held.extend(g);
            }
        }
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use common::RdmaRecord;
    use std::time::Instant;

    fn record(symbol: u32, errno: u32, ktime_ns: u64, length: u64, tid: u32) -> Vec<u8> {
        let mut r = RdmaRecord::zeroed();
        r.symbol = symbol;
        r.errno = errno;
        r.ktime_ns = ktime_ns;
        r.length = length;
        r.tgid = 5000;
        r.tid = tid;
        r.cgroup_id = 31;
        r.as_bytes().to_vec()
    }

    fn clock() -> Clock {
        Clock {
            wall_ms: 1_700_000_100_000,
            mono_ns: 10_000_000_000,
            now: Instant::now(),
        }
    }

    #[test]
    fn a_ring_record_decodes_at_the_offsets_the_program_writes() {
        let bytes = record(common::SYM_IB_UMEM_GET, 12, 9_000_000_000, 1 << 30, 5001);
        let f = parse_record(&bytes).unwrap();
        assert_eq!(
            f,
            Failure {
                symbol: common::SYM_IB_UMEM_GET,
                errno: 12,
                ktime_ns: 9_000_000_000,
                length: 1 << 30,
                tgid: 5000,
                tid: 5001,
                cgroup_id: 31,
            }
        );
        assert!(parse_record(&bytes[..9]).unwrap_err().contains("short"));
    }

    #[test]
    fn the_error_pointer_test_is_the_kernels_is_err_value() {
        assert!(common::is_err_ptr((-12i64) as u64));
        assert!(common::is_err_ptr((-4095i64) as u64));
        assert!(!common::is_err_ptr((-4096i64) as u64));
        assert!(!common::is_err_ptr(0xffff_8000_1234_5678));
        assert!(!common::is_err_ptr(0));
        assert_eq!(common::errno_of((-12i64) as u64), 12);
    }

    #[test]
    fn one_failing_registration_at_two_levels_is_one_event_naming_both() {
        let failures = vec![
            parse_record(&record(
                common::SYM_MLX5_REG_USER_MR,
                12,
                9_000_030_000,
                4096,
                7,
            ))
            .unwrap(),
            parse_record(&record(common::SYM_IB_UMEM_GET, 12, 9_000_000_000, 8192, 7)).unwrap(),
            // Another thread, and the same thread with another errno, are theirs.
            parse_record(&record(common::SYM_IB_UMEM_GET, 12, 9_000_010_000, 1, 8)).unwrap(),
            parse_record(&record(common::SYM_IB_UMEM_GET, 22, 9_000_020_000, 1, 7)).unwrap(),
        ];
        let groups = group(failures);
        assert_eq!(groups.len(), 3);
        let dir = tempfile::tempdir().unwrap();
        let mut resolver = Resolver::new(dir.path().join("c"), dir.path().join("p"));
        let both = groups.iter().find(|g| g.len() == 2).unwrap();
        let event = to_event(both, &mut resolver, clock());
        assert_eq!(event.kind, "net.rdma_reg_mr_failed");
        assert_eq!(event.detail["errno"], "12");
        assert_eq!(event.detail["errno_name"], "ENOMEM");
        assert_eq!(event.detail["length_bytes"], "8192");
        assert_eq!(event.detail["functions"], "ib_umem_get,mlx5_ib_reg_user_mr");
        assert_eq!(event.pid, 5000);
        assert_eq!(event.time_unix_ms, 1_700_000_100_000 - 1_000);
    }

    #[test]
    fn failures_far_apart_in_time_are_two_events() {
        let a = parse_record(&record(common::SYM_IB_UMEM_GET, 12, 1_000_000_000, 1, 7)).unwrap();
        let b = parse_record(&record(common::SYM_IB_UMEM_GET, 12, 2_000_000_000, 1, 7)).unwrap();
        assert_eq!(group(vec![a, b]).len(), 2);
    }

    /// A kernel's sysfs: devices with ports and their link layers.
    fn infiniband(layers: &[(&str, &str)]) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        for (device, layer) in layers {
            let port = dir.path().join(device).join("ports/1");
            std::fs::create_dir_all(&port).unwrap();
            std::fs::write(port.join("link_layer"), format!("{layer}\n")).unwrap();
        }
        dir
    }

    #[test]
    fn a_node_with_no_rdma_device_has_no_roce() {
        let none = tempfile::tempdir().unwrap();
        assert!(!has_roce(none.path()));
        assert!(!has_roce(Path::new("/nonexistent/infiniband")));
    }

    #[test]
    fn an_ethernet_port_is_roce_and_an_infiniband_one_is_not() {
        assert!(has_roce(infiniband(&[("rocep1s0f0", "Ethernet")]).path()));
        assert!(!has_roce(infiniband(&[("mlx5_0", "InfiniBand")]).path()));
        assert!(has_roce(
            infiniband(&[("mlx5_0", "InfiniBand"), ("rocep1s0f1", "Ethernet")]).path()
        ));
    }

    fn host(roce: bool, functions: &[(&str, u32)]) -> (tempfile::TempDir, ProbeEnv) {
        let dir = tempfile::tempdir().unwrap();
        let btf_dir = dir.path().join("btf");
        std::fs::create_dir_all(&btf_dir).unwrap();
        // vmlinux carries no RDMA function; a module's BTF carries them.
        let mut vmlinux = btf::tests::Blob::new();
        vmlinux.structure("task_struct", &[("pid", 8)]);
        let vmlinux = vmlinux.bytes();
        let base_len = btf::string_section_len(&vmlinux).unwrap();
        std::fs::write(btf_dir.join("vmlinux"), &vmlinux).unwrap();
        let mut module = btf::tests::Blob::new();
        for (name, _) in functions {
            module.function(name, base_len);
        }
        std::fs::write(btf_dir.join("ib_uverbs"), module.bytes()).unwrap();
        let sysfs = dir.path().join("infiniband");
        if roce {
            let port = sysfs.join("rocep1s0f0/ports/1");
            std::fs::create_dir_all(&port).unwrap();
            std::fs::write(port.join("link_layer"), "Ethernet\n").unwrap();
        } else {
            std::fs::create_dir_all(&sysfs).unwrap();
        }
        let status = dir.path().join("status");
        std::fs::write(&status, "Name:\thelper\nCapEff:\t000000c000000000\n").unwrap();
        let env = ProbeEnv {
            btf: btf_dir.join("vmlinux"),
            tracefs: vec![],
            proc_status: status,
            infiniband: sysfs,
            page_size: 4096,
        };
        (dir, env)
    }

    #[test]
    fn a_node_without_roce_loads_nothing_and_says_not_applicable() {
        let (_dir, env) = host(false, &[("ib_umem_get", 0)]);
        let reason = plan(&env).unwrap_err();
        assert!(reason.starts_with("not applicable:"), "{reason}");
        assert!(reason.contains("no RoCE links"), "{reason}");
    }

    #[test]
    fn a_kernel_without_ib_umem_get_names_the_missing_symbol() {
        let (_dir, env) = host(true, &[("mlx5_ib_reg_user_mr", 0)]);
        assert_eq!(
            plan(&env).unwrap_err(),
            "symbol ib_umem_get not found in kernel BTF"
        );
    }

    #[test]
    fn only_the_symbols_btf_names_are_attached() {
        let (_dir, env) = host(true, &[("ib_umem_get", 0), ("mlx5_ib_reg_user_mr", 0)]);
        let targets = plan(&env).unwrap();
        let names: Vec<&str> = targets.iter().map(|t| t.function).collect();
        assert_eq!(names, vec!["ib_umem_get", "mlx5_ib_reg_user_mr"]);
    }

    #[test]
    fn a_node_whose_btf_is_missing_says_so() {
        let (dir, mut env) = host(true, &[("ib_umem_get", 0)]);
        env.btf = dir.path().join("btf/absent");
        // The capabilities check comes first and reports no BTF.
        assert!(plan(&env).is_err());
    }

    struct Scripted(Vec<Vec<u8>>);

    impl RingSource for Scripted {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            self.0.pop()
        }
    }

    fn handle(records: Vec<Vec<u8>>) -> RdmaHandle {
        RdmaHandle {
            source: Box::new(Scripted(records)),
            held: Vec::new(),
        }
    }

    fn pass(h: &mut RdmaHandle, more: Vec<Vec<u8>>) -> Vec<HostEvent> {
        let dir = tempfile::tempdir().unwrap();
        let mut resolver = Resolver::new(dir.path().join("c"), dir.path().join("p"));
        h.source = Box::new(Scripted(more));
        h.drain(&mut DrainCtx {
            resolver: &mut resolver,
            clock: clock(),
        })
    }

    #[test]
    fn a_failure_waits_one_pass_for_its_other_level_and_is_then_one_event() {
        let mut h = handle(vec![]);
        // The inner level arrives alone: held.
        let first = record(common::SYM_IB_UMEM_GET, 12, 9_000_000_000, 4096, 7);
        assert!(pass(&mut h, vec![first]).is_empty());
        // The outer level arrives in the next pass: one event, both functions.
        let second = record(common::SYM_MLX5_REG_USER_MR, 12, 9_000_020_000, 4096, 7);
        let events = pass(&mut h, vec![second]);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].detail["functions"],
            "ib_umem_get,mlx5_ib_reg_user_mr"
        );
        // Nothing is left held.
        assert!(pass(&mut h, vec![]).is_empty());
    }

    #[test]
    fn a_lone_failure_is_reported_one_pass_late_not_dropped() {
        let mut h = handle(vec![]);
        let only = record(common::SYM_IB_UMEM_GET, 12, 9_000_000_000, 4096, 7);
        assert!(pass(&mut h, vec![only]).is_empty());
        let events = pass(&mut h, vec![]);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].detail["functions"], "ib_umem_get");
    }

    #[test]
    fn an_idle_node_reports_nothing() {
        let mut h = handle(vec![]);
        assert!(pass(&mut h, vec![]).is_empty());
        assert!(pass(&mut h, vec![]).is_empty());
    }
}
