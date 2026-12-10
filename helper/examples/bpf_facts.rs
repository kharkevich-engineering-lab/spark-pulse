//! What this kernel offers eBPF (#246): one `key=value` per line, read-only,
//! no BPF toolchain. Run it as an ordinary user on each node and paste the
//! output into `docs/research/ebpf-kernel-matrix.md`:
//!
//!     cargo run --release --example bpf_facts
//!
//! The keys are the matrix columns, and `helper/tests/bpf_probe_output.rs`
//! parses a committed sample and checks it against the key lists below, so
//! the output and the table cannot drift. A value is never empty: a fact that
//! cannot be read (tracefs and `/proc/kallsyms` can be root-only) is
//! `unknown`, never a guess. A kernel function the compiler renamed
//! (`ib_umem_get.isra.0`) is `renamed:<name>`, not absent, because a probe
//! attaches by the name the kernel has.

#[cfg(not(target_os = "linux"))]
fn main() {
    eprintln!("bpf_facts: eBPF facts come from a Linux kernel");
    std::process::exit(2);
}

#[cfg(target_os = "linux")]
fn main() {
    linux::run();
}

/// `CONFIG_<name>` options; the key is `config_<name lowercased>`.
#[cfg(target_os = "linux")]
const CONFIG: &[&str] = &[
    "DEBUG_INFO_BTF",
    "DEBUG_INFO_BTF_MODULES",
    "BPF_SYSCALL",
    "BPF_JIT",
    "BPF_JIT_ALWAYS_ON",
    "BPF_LSM",
    "KPROBES",
    "UPROBE_EVENTS",
    "FPROBE",
    "PSI",
    "CGROUP_BPF",
];

/// Tracepoints; the key is `tp_<category>_<event>`.
#[cfg(target_os = "linux")]
const TRACEPOINTS: &[&str] = &[
    "oom:mark_victim",
    "vmscan:mm_vmscan_direct_reclaim_begin",
    "vmscan:mm_vmscan_direct_reclaim_end",
    "vmscan:mm_vmscan_memcg_reclaim_begin",
    "compaction:mm_compaction_begin",
    "compaction:mm_compaction_end",
    "compaction:mm_compaction_try_to_compact_pages",
];

/// Kernel functions the `reg_mr` probe attaches to; the key is `sym_<name>`.
#[cfg(target_os = "linux")]
const SYMBOLS: &[&str] = &[
    "ib_umem_get",
    "mlx5_ib_reg_user_mr",
    "mlx5_ib_reg_user_mr_dmabuf",
    "ib_uverbs_reg_mr",
    "ib_umem_release",
];

/// Modules whose BTF the RDMA probes need.
#[cfg(target_os = "linux")]
const BTF_MODULES: &[&str] = &["mlx5_ib", "ib_core", "ib_uverbs"];

#[cfg(target_os = "linux")]
mod linux {
    use super::{BTF_MODULES, CONFIG, SYMBOLS, TRACEPOINTS};
    use std::io::Read;
    use std::path::Path;

    fn emit(key: &str, value: &str) {
        let value = value.trim();
        println!("{key}={}", if value.is_empty() { "unknown" } else { value });
    }

    fn first_line(path: &str) -> String {
        std::fs::read_to_string(path)
            .ok()
            .and_then(|s| s.lines().next().map(str::to_string))
            .unwrap_or_default()
    }

    fn uname() -> (String, String) {
        let mut u: libc::utsname = unsafe { std::mem::zeroed() };
        if unsafe { libc::uname(&mut u) } != 0 {
            return (String::new(), String::new());
        }
        let text = |f: &[libc::c_char]| {
            let bytes: Vec<u8> = f
                .iter()
                .take_while(|c| **c != 0)
                .map(|c| *c as u8)
                .collect();
            String::from_utf8_lossy(&bytes).into_owned()
        };
        (text(&u.release), text(&u.machine))
    }

    fn pretty_name() -> String {
        std::fs::read_to_string("/etc/os-release")
            .ok()
            .and_then(|s| {
                s.lines()
                    .find_map(|l| l.strip_prefix("PRETTY_NAME=").map(str::to_string))
            })
            .map(|v| v.trim_matches('"').to_string())
            .unwrap_or_default()
    }

    /// The running kernel's config, from `/boot` or `/proc/config.gz`.
    fn kernel_config(release: &str) -> Option<String> {
        if let Ok(text) = std::fs::read_to_string(format!("/boot/config-{release}")) {
            return Some(text);
        }
        let file = std::fs::File::open("/proc/config.gz").ok()?;
        let mut text = String::new();
        flate2::read::GzDecoder::new(file)
            .read_to_string(&mut text)
            .ok()?;
        Some(text)
    }

    fn secure_boot() -> String {
        if !Path::new("/sys/firmware/efi").exists() {
            return "not-efi".to_string();
        }
        // 4 attribute bytes, then the value: 1 is enabled.
        let path = "/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c";
        match std::fs::read(path) {
            Ok(bytes) if bytes.len() >= 5 => {
                if bytes[4] == 1 { "enabled" } else { "disabled" }.to_string()
            }
            _ => String::new(),
        }
    }

    /// `[integrity]` out of `none [integrity] confidentiality`.
    fn lockdown() -> String {
        let line = first_line("/sys/kernel/security/lockdown");
        match (line.find('['), line.find(']')) {
            (Some(a), Some(b)) if a < b => line[a + 1..b].to_string(),
            _ => String::new(),
        }
    }

    fn memlock() -> String {
        let mut limit = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        if unsafe { libc::getrlimit(libc::RLIMIT_MEMLOCK, &mut limit) } != 0 {
            return String::new();
        }
        if limit.rlim_cur == libc::RLIM_INFINITY {
            "unlimited".to_string()
        } else {
            // `ulimit -l` counts kibibytes.
            (limit.rlim_cur / 1024).to_string()
        }
    }

    pub fn run() {
        let (release, machine) = uname();
        emit("kernel", &release);
        emit("arch", &machine);
        emit("os", &pretty_name());

        match std::fs::metadata("/sys/kernel/btf/vmlinux") {
            Ok(m) => {
                emit("btf_vmlinux", "present");
                emit("btf_vmlinux_bytes", &m.len().to_string());
            }
            Err(_) => {
                emit("btf_vmlinux", "absent");
                emit("btf_vmlinux_bytes", "0");
            }
        }
        let modules: Vec<&str> = BTF_MODULES
            .iter()
            .copied()
            .filter(|m| Path::new(&format!("/sys/kernel/btf/{m}")).exists())
            .collect();
        emit(
            "btf_modules",
            &if modules.is_empty() {
                "none".to_string()
            } else {
                modules.join(",")
            },
        );

        let config = kernel_config(&release);
        for option in CONFIG {
            let value = match &config {
                None => "unknown".to_string(),
                Some(text) => text
                    .lines()
                    .find_map(|l| l.strip_prefix(&format!("CONFIG_{option}=")))
                    .unwrap_or("n")
                    .to_string(),
            };
            emit(&format!("config_{}", option.to_lowercase()), &value);
        }

        emit("secure_boot", &secure_boot());
        emit("lockdown", &lockdown());
        emit(
            "unprivileged_bpf_disabled",
            &first_line("/proc/sys/kernel/unprivileged_bpf_disabled"),
        );
        emit(
            "perf_event_paranoid",
            &first_line("/proc/sys/kernel/perf_event_paranoid"),
        );
        emit(
            "kptr_restrict",
            &first_line("/proc/sys/kernel/kptr_restrict"),
        );
        emit("memlock_ulimit", &memlock());
        emit(
            "cgroup",
            if Path::new("/sys/fs/cgroup/cgroup.controllers").exists() {
                "unified"
            } else {
                "other"
            },
        );

        // tracefs is root-only on some kernels: unreadable is `unknown`.
        let events = ["/sys/kernel/tracing", "/sys/kernel/debug/tracing"]
            .iter()
            .find_map(|d| std::fs::read_to_string(format!("{d}/available_events")).ok());
        for tracepoint in TRACEPOINTS {
            let value = match &events {
                None => "unknown",
                Some(list) if list.lines().any(|l| l == *tracepoint) => "present",
                Some(_) => "absent",
            };
            emit(&format!("tp_{}", tracepoint.replace(':', "_")), value);
        }

        let kallsyms = std::fs::read_to_string("/proc/kallsyms").ok();
        for symbol in SYMBOLS {
            let value = match &kallsyms {
                None => "unknown".to_string(),
                Some(text) => symbol_state(text, symbol),
            };
            emit(&format!("sym_{symbol}"), &value);
        }
    }

    /// `present` for the exact name, `renamed:<name>` for the compiler's
    /// suffixed one (`.isra.0`, `.constprop.0`, `.cold`), else `absent`. An
    /// exact name wins over a suffixed one.
    fn symbol_state(kallsyms: &str, symbol: &str) -> String {
        let suffixed = format!("{symbol}.");
        let mut renamed = None;
        for name in kallsyms.lines().filter_map(|l| l.split_whitespace().nth(2)) {
            if name == symbol {
                return "present".to_string();
            }
            if renamed.is_none() && name.starts_with(&suffixed) {
                renamed = Some(name.to_string());
            }
        }
        renamed.map_or_else(|| "absent".to_string(), |n| format!("renamed:{n}"))
    }
}
