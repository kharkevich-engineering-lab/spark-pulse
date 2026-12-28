//! What this machine is doing right now.
//!
//! `facts` answers what the node *is* — GPU count, memory size, kernel — once,
//! at enrolment. This answers what it is doing: utilisation, temperature, free
//! memory, the processes holding it. The monitoring page asks every node the
//! same question, and the machine the control plane happens to run on is not a
//! different kind of node.
//!
//! Two rules, both inherited from `facts`:
//!
//! **Nothing here may fail.** A node without `nvidia-smi` still answers, with
//! an empty GPU list and a line in `unavailable` saying why. A panel that
//! shows nothing is a worse answer than one that says what it could not read,
//! and an agent that refuses to report because one probe failed is the worst
//! answer of all.
//!
//! **An absent measurement stays absent.** A DGX Spark's `nvidia-smi` reports
//! `[N/A]` for GPU memory, because the pool is unified. Reporting that as zero
//! would make the monitoring page say a full machine is empty, which is the
//! same defect the pre-flight had to grow a special case for.

// A Mac reads none of what the Linux half below parses, and its tests still run
// there. On Linux an unused item is an error as everywhere else.
#![cfg_attr(target_os = "macos", allow(dead_code))]

use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::time::{Duration, Instant};

use super::bounded;
use std::collections::HashMap;

use crate::proto::{
    BuddyInfo, DiskStat, GetNodeStats, GpuProcess, GpuStat, HubSpace, MemoryStat, NodeStats,
    PressureStat, PsiLine, StallSummary,
};
use spark_pulse_helper::proto::{GpuSample, StallSummaries};

/// How long `nvidia-smi` may run before it is killed and reported unavailable.
///
/// A wedged GPU driver leaves `nvidia-smi` blocked indefinitely; the monitoring
/// page asks for stats every few seconds, so an unbounded call here is how one
/// bad driver takes the whole node's stats — and eventually its heartbeat —
/// down. A killed probe degrades to "GPUs: nvidia-smi timed out", not a hang.
const NVIDIA_SMI_TIMEOUT: Duration = Duration::from_secs(8);

/// How long `df` may run per mount. A stuck NFS or a dying disk can hang
/// `statfs` forever; the free-space line is worth less than a live node.
const DF_TIMEOUT: Duration = Duration::from_secs(5);

/// Fields asked of `nvidia-smi`, in order.
const GPU_QUERY: &str = "index,name,uuid,memory.total,memory.used,memory.free,\
utilization.gpu,temperature.gpu,power.draw,power.limit";

const PROCESS_QUERY: &str = "pid,process_name,used_gpu_memory";

/// Mount points worth reporting, in the order an operator cares about them.
///
/// Not every mount: a Spark has dozens of overlay and tmpfs entries and none
/// of them is the disk that fills up. These are where images, models and the
/// control plane's own state live.
#[cfg(not(target_os = "macos"))]
const MOUNTS: &[&str] = &["/", "/var/lib/docker", "/home"];
/// A Mac's volumes share one container, so its root says it all.
#[cfg(target_os = "macos")]
const MOUNTS: &[&str] = &["/"];

/// The `/proc/vmstat` counters worth keeping: the ones that say a node was
/// stalling on memory. A fixed list, so a kernel that adds a hundred counters
/// cannot bloat the message; `allocstall_*` is a prefix because the zone
/// suffix (`_dma`, `_normal`, `_movable`, `_device`) varies by kernel.
const VMSTAT_EXACT: &[&str] = &[
    "compact_stall",
    "compact_fail",
    "oom_kill",
    "pgmajfault",
    "pswpin",
    "pswpout",
];
const VMSTAT_PREFIX: &str = "allocstall_";

/// Whether `section` was asked for. An empty mask means everything.
fn wants(include: &[String], section: &str) -> bool {
    include.is_empty() || include.iter().any(|s| s == section)
}

/// [`collect`], and the helper's stall summaries when `stalls` is named (#256).
///
/// `stalls` is opt-in like `proc_pressure`: an empty mask is the call as it was.
/// The summaries come from the helper's eBPF probe through its socket; a helper
/// that is absent, or whose probe is not attached, is reported in
/// `unavailable` as `stalls: <reason>` and leaves the list empty, which the
/// control plane reads as unknown and never as a quiet node.
pub fn collect_with_stalls(request: &GetNodeStats, paths: &super::helper::Paths) -> NodeStats {
    let mut stats = collect(&request.include);
    if request.include.iter().any(|s| s == "memory_guard") {
        // A guard that is not running is said so: an agent that sends nothing
        // at all is the one the control plane calls too old.
        stats.memory_guard = Some(match super::guard::global() {
            Some(guard) => guard.fact(None),
            None => crate::proto::MemoryGuard {
                state: "not_running".into(),
                reason: "this agent started no memory guard".into(),
                ..Default::default()
            },
        });
    }
    if request.include.iter().any(|s| s == "stalls") {
        apply_stalls(
            &mut stats,
            super::helper::read_stalls(paths, request.stall_event_ms),
        );
    }
    stats
}

/// Put a helper answer (or its absence) on the stats.
pub fn apply_stalls(stats: &mut NodeStats, answer: Result<StallSummaries, String>) {
    match answer {
        Ok(read) => {
            stats.stalls = read
                .summaries
                .into_iter()
                .map(|s| StallSummary {
                    container_id: s.container_id,
                    kind: s.kind,
                    count: s.count,
                    total_ns: s.total_ns,
                    buckets: s.buckets,
                })
                .collect();
            stats.stalls_window_seconds = read.window_seconds;
            // Reclaim answered; say what did not, so it never reads as a zero.
            if !read.compaction_unavailable.is_empty() {
                stats.unavailable.push(format!(
                    "stalls: compaction: {}",
                    read.compaction_unavailable
                ));
            }
            if !read.degraded.is_empty() {
                stats
                    .unavailable
                    .push(format!("stalls: degraded: {}", read.degraded));
            }
        }
        Err(reason) => stats.unavailable.push(format!("stalls: {reason}")),
    }
}

/// Read the sections named in `include` (empty reads everything).
///
/// A section that is not named is not read and starts nothing: a sampler that
/// asks for `proc_pressure` alone costs two `/proc` reads and never forks
/// `nvidia-smi`.
pub fn collect(include: &[String]) -> NodeStats {
    let mut unavailable = Vec::new();

    let (gpus, processes, gpu_source, gpu_source_detail) = if wants(include, "gpus") {
        #[cfg(target_os = "macos")]
        {
            read_metal(&mut unavailable)
        }
        #[cfg(not(target_os = "macos"))]
        {
            read_gpus(&mut unavailable, || super::gpu_sensor::global().sample())
        }
    } else {
        (Vec::new(), Vec::new(), String::new(), String::new())
    };

    let memory = if wants(include, "memory") {
        match meminfo() {
            Some(memory) => Some(memory),
            None => {
                unavailable.push(format!("memory: {MEMORY_SOURCE} is unreadable"));
                None
            }
        }
    } else {
        None
    };

    // A Mac has no buddy allocator to describe, which is not a failed reading.
    let buddy = if wants(include, "buddy") && !cfg!(target_os = "macos") {
        match fs::read_to_string("/proc/buddyinfo") {
            Ok(text) => Some(BuddyInfo {
                page_size_bytes: page_size(),
                free_blocks: buddy_blocks(&text),
            }),
            Err(error) => {
                unavailable.push(format!(
                    "memory shape: /proc/buddyinfo is unreadable ({error})"
                ));
                None
            }
        }
    } else {
        None
    };

    // Only a request that names it reads (or reports on) these two files: an
    // empty mask is the stats call as it was before they existed, and a node
    // with psi=0 must not gain an `unavailable` line for it.
    let asked = include.iter().any(|s| s == "proc_pressure");
    if asked && cfg!(target_os = "macos") {
        unavailable.push("pressure: macOS publishes no PSI".to_string());
    }
    let (pressure, vm_counters) = if asked && !cfg!(target_os = "macos") {
        let pressure = match fs::read_to_string("/proc/pressure/memory") {
            Ok(text) => parse_psi(&text),
            Err(error) => {
                unavailable.push(format!(
                    "pressure: /proc/pressure/memory is unreadable ({error}); \
                     the kernel may be booted with psi=0"
                ));
                None
            }
        };
        let counters = match fs::read_to_string("/proc/vmstat") {
            Ok(text) => parse_vmstat(&text),
            Err(error) => {
                unavailable.push(format!("reclaim: /proc/vmstat is unreadable ({error})"));
                HashMap::new()
            }
        };
        (pressure, counters)
    } else {
        (None, HashMap::new())
    };

    let load = wants(include, "load");
    // Read only with `load`, and only when asked for: the first read of a fresh
    // agent has nothing to compare with and says so by saying nothing.
    let cpu = if load {
        super::cpu::read()
    } else {
        super::cpu::Use::default()
    };
    let (disks, cpu_count, load_average_1m) = (
        if wants(include, "disks") {
            disks()
        } else {
            Vec::new()
        },
        // Absent when not asked for or not readable, never 0.
        if wants(include, "load") {
            num_cpus()
        } else {
            None
        },
        // Absent when unread or not asked for, never 0.
        if load { load_average() } else { None },
    );

    // With the GPUs: the hottest sensor beside the GPU's own temperature.
    let hottest = if wants(include, "gpus") {
        super::thermal::read()
    } else {
        None
    };

    NodeStats {
        hottest_sensor_name: hottest.as_ref().map(|h| h.name.clone()).unwrap_or_default(),
        hottest_sensor_celsius: hottest.map(|h| h.celsius),
        gpu_source,
        gpu_source_detail,
        gpus,
        memory,
        buddy,
        disks,
        processes,
        cpu_count,
        load_average_1m,
        cpu_percent: cpu.total_percent,
        cpu_busiest_core_percent: cpu.busiest_core_percent,
        pressure,
        vm_counters,
        unavailable,
        stalls: Vec::new(),
        stalls_window_seconds: 0,
        #[cfg(target_os = "macos")]
        thermal_state: wants(include, "gpus")
            .then(crate::macos::thermal_state)
            .flatten(),
        #[cfg(not(target_os = "macos"))]
        thermal_state: None,
        mac_pressure: if wants(include, "memory") {
            mac_pressure()
        } else {
            None
        },
        fabric: include
            .iter()
            .any(|s| s == "fabric")
            .then(|| crate::facts::fabric_stats("/sys/class".as_ref(), "/proc/uptime".as_ref())),
        hub: if wants(include, "hub") {
            hub_space()
        } else {
            None
        },
        memory_guard: None,
    }
}

/// The GPUs and their processes, and which reader answered (`gpu_source`).
///
/// NVML through the supervised sensor first: typed calls, no process spawn per
/// poll. When the sensor cannot answer (no sibling binary, the library does not
/// load, `Nvml::init` fails, it hung or crashed) the reason goes on
/// `unavailable` and `nvidia-smi` is asked instead, so a node with a driver but
/// no sensor reads exactly as it did before the sensor existed. With neither:
/// no GPUs, one more line, source `none`, never a panic.
fn read_gpus(
    unavailable: &mut Vec<String>,
    sensor: impl FnOnce() -> Result<GpuSample, super::gpu_sensor::Fault>,
) -> (Vec<GpuStat>, Vec<GpuProcess>, String, String) {
    match sensor() {
        Ok(sample) => {
            // A call that failed (not one the device does not support) leaves
            // its field absent and is said here.
            unavailable.extend(sample.problems.iter().map(|p| format!("GPUs: {p}")));
            let (gpus, processes) = from_sample(sample);
            (gpus, processes, "nvml".to_string(), String::new())
        }
        // A driver that stopped answering would block `nvidia-smi` for its own
        // timeout too: report it and ask nobody else this poll.
        Err(fault) if fault.hung => {
            unavailable.push(format!("GPUs: NVML sensor: {}", fault.reason));
            (Vec::new(), Vec::new(), "none".to_string(), fault.reason)
        }
        Err(fault) => {
            let (gpus, processes, answered) = read_gpus_smi(unavailable);
            if answered {
                // The fallback works, so this is not a warning: a node
                // without the helper would show one forever.
                (gpus, processes, "nvidia-smi".to_string(), fault.reason)
            } else {
                unavailable.push(format!("GPUs: NVML sensor: {}", fault.reason));
                (gpus, processes, "none".to_string(), fault.reason)
            }
        }
    }
}

/// The `nvidia-smi` path. `true` when it answered the GPU query.
fn read_gpus_smi(unavailable: &mut Vec<String>) -> (Vec<GpuStat>, Vec<GpuProcess>, bool) {
    let mut answered = true;
    let gpus = match nvidia_smi(&["--query-gpu", GPU_QUERY]) {
        Ok(rows) => rows.iter().filter_map(|row| gpu_from(row)).collect(),
        Err(reason) => {
            unavailable.push(format!("GPUs: {reason}"));
            answered = false;
            Vec::new()
        }
    };
    let processes = match nvidia_smi(&["--query-compute-apps", PROCESS_QUERY]) {
        Ok(rows) => rows.iter().filter_map(|row| process_from(row)).collect(),
        Err(reason) => {
            unavailable.push(format!("GPU processes: {reason}"));
            Vec::new()
        }
    };
    (gpus, processes, answered)
}

/// A sensor sample as the protocol's own stats. Every optional stays optional;
/// the driver's versions, which NVML reads once for the machine, go on every
/// GPU, and an empty one is absent.
pub(crate) fn from_sample(sample: GpuSample) -> (Vec<GpuStat>, Vec<GpuProcess>) {
    let present = |v: &str| (!v.is_empty()).then(|| v.to_string());
    let driver_version = present(&sample.driver_version);
    let cuda_driver_version = present(&sample.cuda_driver_version);
    let gpus = sample
        .gpus
        .into_iter()
        .map(|g| GpuStat {
            index: g.index,
            name: g.name,
            uuid: g.uuid,
            memory_total_bytes: g.memory_total_bytes,
            memory_used_bytes: g.memory_used_bytes,
            memory_free_bytes: g.memory_free_bytes,
            utilization_percent: g.utilization_percent,
            temperature_celsius: g.temperature_celsius,
            power_watts: g.power_watts,
            power_limit_watts: g.power_limit_watts,
            graphics_clock_mhz: g.graphics_clock_mhz,
            graphics_clock_max_mhz: g.graphics_clock_max_mhz,
            sm_clock_mhz: g.sm_clock_mhz,
            sm_clock_max_mhz: g.sm_clock_max_mhz,
            video_clock_mhz: g.video_clock_mhz,
            video_clock_max_mhz: g.video_clock_max_mhz,
            mem_clock_mhz: g.mem_clock_mhz,
            mem_clock_max_mhz: g.mem_clock_max_mhz,
            performance_state: g.performance_state,
            throttle_reasons: g.throttle_reasons,
            ecc_corrected: g.ecc_corrected,
            ecc_uncorrected: g.ecc_uncorrected,
            energy_millijoules: g.energy_millijoules,
            pcie_gen: g.pcie_gen,
            pcie_width: g.pcie_width,
            driver_version: driver_version.clone(),
            cuda_driver_version: cuda_driver_version.clone(),
            // A Mac's alone.
            working_set_bytes: None,
            wired_limit_mb: None,
        })
        .collect();
    let processes = sample
        .processes
        .into_iter()
        .map(|p| GpuProcess {
            pid: p.pid,
            name: p.name,
            used_memory_bytes: p.used_memory_bytes,
            container_id: container_of(p.pid).unwrap_or_default(),
            gpu_percent: None,
        })
        .collect();
    (gpus, processes)
}

/// `/proc/pressure/memory`: `some avg10=0.00 avg60=0.00 avg300=0.00 total=0`
/// and the same for `full`. `None` when neither line parses.
pub(crate) fn parse_psi(text: &str) -> Option<PressureStat> {
    let mut stat = PressureStat::default();
    for line in text.lines() {
        let mut words = line.split_whitespace();
        let kind = words.next();
        let Some(parsed) = psi_line(words) else {
            continue;
        };
        match kind {
            Some("some") => stat.some = Some(parsed),
            Some("full") => stat.full = Some(parsed),
            _ => {}
        }
    }
    (stat.some.is_some() || stat.full.is_some()).then_some(stat)
}

fn psi_line<'a>(words: impl Iterator<Item = &'a str>) -> Option<PsiLine> {
    let mut line = PsiLine::default();
    let mut seen = 0;
    for word in words {
        let Some((key, value)) = word.split_once('=') else {
            continue;
        };
        match key {
            "avg10" => line.avg10 = value.parse().ok()?,
            "avg60" => line.avg60 = value.parse().ok()?,
            "avg300" => line.avg300 = value.parse().ok()?,
            "total" => line.total_us = value.parse().ok()?,
            _ => continue,
        }
        seen += 1;
    }
    (seen == 4).then_some(line)
}

/// The allowlisted counters of `/proc/vmstat`; everything else is ignored.
pub(crate) fn parse_vmstat(text: &str) -> HashMap<String, u64> {
    text.lines()
        .filter_map(|line| {
            let (name, value) = line.split_once(' ')?;
            let wanted = VMSTAT_EXACT.contains(&name) || name.starts_with(VMSTAT_PREFIX);
            if !wanted {
                return None;
            }
            Some((name.to_string(), value.trim().parse().ok()?))
        })
        .collect()
}

/// Run one `nvidia-smi` query and split its CSV into fields.
///
/// The binary being absent is an answer, not an error to propagate: plenty of
/// machines that run this agent have no NVIDIA driver, and they still have
/// memory and disks worth reporting.
fn nvidia_smi(args: &[&str]) -> Result<Vec<Vec<String>>, String> {
    let key = args.join(" ");
    let asked = Instant::now();
    let _flight = SMI_GATE.enter(asked, NVIDIA_SMI_TIMEOUT)?;
    // A caller that waited for a run of the same question has its answer: the
    // one that ended after it asked is shared, not run again.
    if let Some(answer) = SMI_SHARE.reuse(&key, asked) {
        return answer;
    }
    let answer = run_nvidia_smi(args);
    SMI_SHARE.store(key, answer.clone());
    answer
}

type SmiRows = Result<Vec<Vec<String>>, String>;

/// The last answer, for those who waited for it.
struct SmiShare(std::sync::Mutex<Option<(String, Instant, SmiRows)>>);

impl SmiShare {
    const fn new() -> Self {
        SmiShare(std::sync::Mutex::new(None))
    }

    fn reuse(&self, key: &str, asked: Instant) -> Option<SmiRows> {
        let held = self.0.lock().ok()?;
        match held.as_ref() {
            Some((k, at, answer)) if k == key && *at >= asked => Some(answer.clone()),
            _ => None,
        }
    }

    fn store(&self, key: String, answer: SmiRows) {
        if let Ok(mut held) = self.0.lock() {
            *held = Some((key, Instant::now(), answer));
        }
    }
}

static SMI_SHARE: SmiShare = SmiShare::new();

fn run_nvidia_smi(args: &[&str]) -> SmiRows {
    let mut command = Command::new("nvidia-smi");
    command.args(args).arg("--format=csv,noheader,nounits");
    let output = bounded::run(command, NVIDIA_SMI_TIMEOUT)
        .map_err(|error| format!("nvidia-smi could not be run ({error})"))?;

    if output.timed_out() {
        let why = format!(
            "nvidia-smi timed out after {}s (the driver may be wedged)",
            NVIDIA_SMI_TIMEOUT.as_secs()
        );
        SMI_GATE.remember_failure(Instant::now(), &why);
        return Err(why);
    }
    SMI_GATE.forget_failure();
    if !output.status.map(|s| s.success()).unwrap_or(false) {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let first = stderr.lines().next().unwrap_or("no output").trim();
        return Err(format!("nvidia-smi failed: {first}"));
    }

    Ok(String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| line.split(',').map(|f| f.trim().to_string()).collect())
        .collect())
}

/// How long a timed-out `nvidia-smi` is not asked again: every poll that
/// followed it would otherwise spend another `NVIDIA_SMI_TIMEOUT` on a wedged
/// driver and leave an abandoned process each time.
const SMI_BACKOFF: Duration = Duration::from_secs(60);

/// One `nvidia-smi` at a time, and none for a while after one hung. The
/// stats are asked every few seconds by several callers; the fallback must
/// not stack processes on a driver that does not answer. A caller that finds
/// one running **waits** for it (within the time one is allowed to take) and
/// then asks its own question; only the back-off after a timeout refuses at
/// once.
struct SmiGate {
    state: std::sync::Mutex<SmiState>,
    freed: std::sync::Condvar,
}

#[derive(Default)]
struct SmiState {
    running: bool,
    failed: Option<(Instant, String)>,
}

/// Held while one `nvidia-smi` runs.
struct SmiFlight<'a>(&'a SmiGate);

impl Drop for SmiFlight<'_> {
    fn drop(&mut self) {
        if let Ok(mut state) = self.0.state.lock() {
            state.running = false;
        }
        self.0.freed.notify_all();
    }
}

impl SmiGate {
    const fn new() -> Self {
        SmiGate {
            state: std::sync::Mutex::new(SmiState {
                running: false,
                failed: None,
            }),
            freed: std::sync::Condvar::new(),
        }
    }

    /// Permission to run one, or why not (said as the reading's reason).
    /// Waits up to `wait` for one that is running; the back-off refuses
    /// immediately, and again if the one waited for is what failed.
    fn enter(&self, now: Instant, wait: Duration) -> Result<SmiFlight<'_>, String> {
        let give_up = Instant::now() + wait;
        let mut state = self
            .state
            .lock()
            .map_err(|_| "nvidia-smi is not asked".to_string())?;
        let mut at = now;
        loop {
            if let Some((failed_at, why)) = &state.failed {
                let age = at.saturating_duration_since(*failed_at);
                if age < SMI_BACKOFF {
                    return Err(format!(
                        "{why}; not asked again for {}s",
                        (SMI_BACKOFF - age).as_secs() + 1
                    ));
                }
            }
            if !state.running {
                state.running = true;
                return Ok(SmiFlight(self));
            }
            let left = give_up.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err("nvidia-smi from an earlier poll is still running".to_string());
            }
            state = self
                .freed
                .wait_timeout(state, left)
                .map_err(|_| "nvidia-smi is not asked".to_string())?
                .0;
            at = Instant::now();
        }
    }

    fn remember_failure(&self, now: Instant, why: &str) {
        if let Ok(mut state) = self.state.lock() {
            state.failed = Some((now, why.to_string()));
        }
    }

    fn forget_failure(&self) {
        if let Ok(mut state) = self.state.lock() {
            state.failed = None;
        }
    }
}

static SMI_GATE: SmiGate = SmiGate::new();

/// `[N/A]`, `[Not Supported]` and an empty field all mean "no measurement".
fn measured(field: Option<&String>) -> Option<&str> {
    let value = field?.trim();
    if value.is_empty() || value.starts_with('[') {
        return None;
    }
    Some(value)
}

fn mib(field: Option<&String>) -> Option<u64> {
    measured(field)?
        .parse::<f64>()
        .ok()
        .map(|v| (v * 1_048_576.0) as u64)
}

fn number(field: Option<&String>) -> Option<f64> {
    measured(field)?.parse::<f64>().ok()
}

fn gpu_from(row: &[String]) -> Option<GpuStat> {
    if row.len() < 3 {
        return None;
    }
    Some(GpuStat {
        index: measured(row.first())?.parse().ok()?,
        name: row.get(1).cloned().unwrap_or_default(),
        uuid: row.get(2).cloned().unwrap_or_default(),
        memory_total_bytes: mib(row.get(3)),
        memory_used_bytes: mib(row.get(4)),
        memory_free_bytes: mib(row.get(5)),
        utilization_percent: number(row.get(6)),
        temperature_celsius: number(row.get(7)),
        power_watts: number(row.get(8)),
        power_limit_watts: number(row.get(9)),
        // The rest is the NVML sensor's alone.
        ..GpuStat::default()
    })
}

fn process_from(row: &[String]) -> Option<GpuProcess> {
    if row.len() < 2 {
        return None;
    }
    let pid: u32 = measured(row.first())?.parse().ok()?;
    Some(GpuProcess {
        pid,
        name: row.get(1).cloned().unwrap_or_default(),
        used_memory_bytes: mib(row.get(2)),
        container_id: container_of(pid).unwrap_or_default(),
        gpu_percent: None,
    })
}

/// The container a pid belongs to, from its cgroup.
///
/// The control plane decides whether that container is one of *its* own — it
/// is the only side that knows what it started. This just says which container
/// the process is in, or nothing.
fn container_of(pid: u32) -> Option<String> {
    let cgroup = fs::read_to_string(format!("/proc/{pid}/cgroup")).ok()?;
    let marker = cgroup.find("docker-")?;
    let rest = &cgroup[marker + "docker-".len()..];
    let id: String = rest.chars().take_while(|c| c.is_ascii_hexdigit()).collect();
    (id.len() >= 12).then(|| id[..12].to_string())
}

#[cfg(target_os = "macos")]
const MEMORY_SOURCE: &str = "host_statistics64";
#[cfg(not(target_os = "macos"))]
const MEMORY_SOURCE: &str = "/proc/meminfo";

/// The helper's last answer for the GPU's clock, and when it was given.
#[cfg(target_os = "macos")]
type Clock = Result<(Option<u32>, Option<u32>), String>;
#[cfg(target_os = "macos")]
static CLOCK: std::sync::Mutex<(Option<(Instant, Clock)>, bool)> =
    std::sync::Mutex::new((None, false));

/// The GPU's clock as the helper last read it, asked again in the background:
/// a sample takes a third of a second and starts a process, which no reading of
/// the page waits for. An answer nobody has refreshed for a while is not told.
#[cfg(target_os = "macos")]
fn metal_clock() -> Clock {
    const AGAIN: Duration = Duration::from_secs(4);
    const STALE: Duration = Duration::from_secs(20);
    let mut held = CLOCK.lock().unwrap_or_else(|e| e.into_inner());
    let age = held.0.as_ref().map(|(at, _)| at.elapsed());
    if !held.1 && age.is_none_or(|age| age >= AGAIN) {
        held.1 = true;
        std::thread::spawn(|| {
            // A read that panics is an answer too, or nothing would ask again.
            let read = std::panic::catch_unwind(|| {
                super::memory::gpu_clock(&super::helper::Paths::default())
            })
            .unwrap_or_else(|_| Err("reading it failed".to_string()));
            *CLOCK.lock().unwrap_or_else(|e| e.into_inner()) =
                (Some((Instant::now(), read)), false);
        });
    }
    match &held.0 {
        Some((at, read)) if at.elapsed() < STALE => read.clone(),
        _ => Err("the GPU's clock is being read".to_string()),
    }
}

/// The Metal GPU, from the IO registry, and who used it since the last reading.
/// Its memory is the host's, so no total is reported, as on a DGX Spark.
#[cfg(target_os = "macos")]
fn read_metal(unavailable: &mut Vec<String>) -> (Vec<GpuStat>, Vec<GpuProcess>, String, String) {
    let Some(gpu) = crate::macos::gpu() else {
        unavailable.push("GPUs: the IO registry names none".to_string());
        return (Vec::new(), Vec::new(), "none".to_string(), String::new());
    };
    let activity = crate::macos::gpu_activity();
    if activity.working_set_bytes.is_none() {
        unavailable.push(
            "GPU working set: Metal gave none that holds now; after a limit is removed, restarting the agent asks again"
                .to_string(),
        );
    }
    let (clock, detail) = match metal_clock() {
        Ok((None, most)) => ((None, most), "GPU clock: the GPU is idle".to_string()),
        Ok(clock) => (clock, String::new()),
        Err(why) => ((None, None), format!("GPU clock: {why}")),
    };
    let stat = GpuStat {
        graphics_clock_mhz: clock.0,
        graphics_clock_max_mhz: clock.1,
        name: gpu.model,
        utilization_percent: activity.utilization_percent,
        memory_used_bytes: activity.in_use_bytes,
        working_set_bytes: activity.working_set_bytes,
        wired_limit_mb: activity.wired_limit_mb,
        power_watts: crate::macos::gpu_watts(),
        ..Default::default()
    };
    let users = crate::macos::gpu_users()
        .into_iter()
        .map(|user| GpuProcess {
            pid: user.pid,
            name: user.name,
            gpu_percent: Some(user.percent),
            ..Default::default()
        })
        .collect();
    let runs = super::native::Jobs::of_this_user()
        .map(|jobs| super::native::processes(&jobs))
        .unwrap_or_default();
    let processes = with_runs(users, runs, crate::macos::resident_bytes);
    (vec![stat], processes, "iokit".to_string(), detail)
}

/// The GPU's users with this node's runs named among them, and what each run
/// holds. A run is there whether or not it used the GPU just now: an idle
/// engine keeps its model in memory. Pure.
#[cfg(any(target_os = "macos", test))]
fn with_runs(
    mut processes: Vec<GpuProcess>,
    runs: Vec<(u32, String)>,
    resident: impl Fn(u32) -> Option<u64>,
) -> Vec<GpuProcess> {
    for (pid, id) in runs {
        let index = match processes.iter().position(|process| process.pid == pid) {
            Some(index) => index,
            None => {
                processes.push(GpuProcess {
                    pid,
                    name: id.rsplit('.').next().unwrap_or(&id).to_string(),
                    ..Default::default()
                });
                processes.len() - 1
            }
        };
        processes[index].container_id = id;
        processes[index].used_memory_bytes = resident(pid);
    }
    processes
}

fn mac_pressure() -> Option<crate::proto::MacPressure> {
    #[cfg(target_os = "macos")]
    {
        let memory = crate::macos::memory()?;
        Some(crate::proto::MacPressure {
            level: crate::macos::pressure_level().unwrap_or_default(),
            available_percent: crate::macos::available_percent(),
            wired_bytes: memory.wired,
            compressed_bytes: memory.compressed,
            swap_used_bytes: crate::macos::swap_used_bytes(),
        })
    }
    #[cfg(not(target_os = "macos"))]
    {
        None
    }
}

#[cfg(target_os = "macos")]
fn meminfo() -> Option<MemoryStat> {
    let memory = crate::macos::memory()?;
    Some(MemoryStat {
        total_bytes: memory.total,
        used_bytes: memory.used,
        available_bytes: memory.total - memory.used,
    })
}

#[cfg(not(target_os = "macos"))]
fn meminfo() -> Option<MemoryStat> {
    let text = fs::read_to_string("/proc/meminfo").ok()?;
    let mut total = 0_u64;
    let mut available = 0_u64;
    for line in text.lines() {
        let (key, rest) = line.split_once(':')?;
        let kb: u64 = rest.split_whitespace().next()?.parse().unwrap_or(0);
        match key {
            "MemTotal" => total = kb * 1024,
            "MemAvailable" => available = kb * 1024,
            _ => {}
        }
    }
    (total > 0).then_some(MemoryStat {
        total_bytes: total,
        used_bytes: total.saturating_sub(available),
        available_bytes: available,
    })
}

/// Free blocks per order, summed over every zone of every NUMA node.
///
/// Each line of `/proc/buddyinfo` reads `Node 0, zone   Normal  a b c …`,
/// the counts indexed by order. Zones differ in how many orders they print on
/// some kernels, so the sum is as long as the longest line, and a line that
/// does not parse adds nothing rather than shifting the others.
pub(crate) fn buddy_blocks(text: &str) -> Vec<u64> {
    let mut sums: Vec<u64> = Vec::new();
    for line in text.lines() {
        let Some((_, rest)) = line.split_once("zone") else {
            continue;
        };
        // After `zone` comes the zone's name, then the counts.
        let counts: Option<Vec<u64>> = rest
            .split_whitespace()
            .skip(1)
            .map(|field| field.parse().ok())
            .collect();
        let Some(counts) = counts else { continue };
        if sums.len() < counts.len() {
            sums.resize(counts.len(), 0);
        }
        for (order, count) in counts.into_iter().enumerate() {
            sums[order] += count;
        }
    }
    sums
}

/// One named zone's free blocks per order, one list per NUMA node in the order
/// they appear. Each node is its own pool: the GPU driver takes from the node's
/// zone, so a node with nothing large is not helped by another one's blocks.
pub(crate) fn buddy_zone_nodes(text: &str, zone: &str) -> Vec<Vec<u64>> {
    let mut nodes: Vec<(String, Vec<u64>)> = Vec::new();
    for line in text.lines() {
        let Some((head, rest)) = line.split_once("zone") else {
            continue;
        };
        let mut fields = rest.split_whitespace();
        if fields.next() != Some(zone) {
            continue;
        }
        let counts: Option<Vec<u64>> = fields.map(|field| field.parse().ok()).collect();
        let Some(counts) = counts else { continue };
        let node = head.trim().trim_end_matches(',').to_string();
        match nodes.iter_mut().find(|(name, _)| *name == node) {
            Some((_, sums)) => {
                if sums.len() < counts.len() {
                    sums.resize(counts.len(), 0);
                }
                for (order, count) in counts.into_iter().enumerate() {
                    sums[order] += count;
                }
            }
            None => nodes.push((node, counts)),
        }
    }
    nodes.into_iter().map(|(_, counts)| counts).collect()
}

/// The base page size, which order zero means. 4 KiB on a DGX Spark (whose
/// kernel keeps 14 orders, so its largest block is 32 MiB), 64 KiB on some
/// arm64 kernels, and the counts mean nothing without it.
pub(crate) fn page_size() -> u64 {
    // SAFETY: sysconf takes no pointers and has no preconditions.
    let size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    if size > 0 {
        size as u64
    } else {
        4096
    }
}

fn disks() -> Vec<DiskStat> {
    MOUNTS.iter().filter_map(|mount| disk(mount)).collect()
}

#[cfg(target_os = "macos")]
fn disk(mount: &str) -> Option<DiskStat> {
    let (total_bytes, used_bytes, free_bytes) = crate::macos::disk(mount)?;
    Some(DiskStat {
        mount: mount.to_string(),
        total_bytes,
        used_bytes,
        free_bytes,
    })
}

/// `df` rather than `statfs` here: a stuck NFS mount hangs the call, and a
/// process can be killed for it.
#[cfg(not(target_os = "macos"))]
fn disk(mount: &str) -> Option<DiskStat> {
    let mut command = Command::new("df");
    command.args(["-B1", "--output=size,used,avail", mount]);
    let output = bounded::run(command, DF_TIMEOUT).ok()?;
    // A timeout (`status` is None) or a non-zero exit both mean "no reading for
    // this mount", which the caller reports as its absence rather than a zero.
    if !output.status.map(|s| s.success()).unwrap_or(false) {
        return None;
    }
    let text = String::from_utf8_lossy(&output.stdout);
    let fields: Vec<u64> = text
        .lines()
        .nth(1)?
        .split_whitespace()
        .filter_map(|f| f.parse().ok())
        .collect();
    (fields.len() == 3).then(|| DiskStat {
        mount: mount.to_string(),
        total_bytes: fields[0],
        used_bytes: fields[1],
        free_bytes: fields[2],
    })
}

/// Where the Hugging Face hub cache is: `HF_HUB_CACHE`, else `$HF_HOME/hub`,
/// else `~/.cache/huggingface/hub` (what the engine containers bind).
fn hub_dir() -> Option<PathBuf> {
    let from_env = |name: &str| {
        std::env::var(name)
            .ok()
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
    };
    if let Some(dir) = from_env("HF_HUB_CACHE") {
        return Some(PathBuf::from(dir));
    }
    if let Some(home) = from_env("HF_HOME") {
        return Some(PathBuf::from(home).join("hub"));
    }
    super::cache::home_dir().map(|h| h.join(".cache/huggingface/hub"))
}

/// The room on the filesystem the hub cache sits on, read with `statvfs` of the
/// directory or its nearest existing parent (it may not have been made yet).
fn hub_space() -> Option<HubSpace> {
    let dir = hub_dir()?;
    let mut probe = dir.as_path();
    while !probe.exists() {
        probe = probe.parent()?;
    }
    let path = std::ffi::CString::new(probe.as_os_str().as_encoded_bytes()).ok()?;
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    // SAFETY: `path` is a valid NUL-terminated string and `stat` a zeroed
    // `statvfs` the call fills in.
    if unsafe { libc::statvfs(path.as_ptr(), &mut stat) } != 0 {
        return None;
    }
    let block = stat.f_frsize as u64;
    Some(HubSpace {
        path: dir.to_string_lossy().to_string(),
        total_bytes: stat.f_blocks as u64 * block,
        free_bytes: stat.f_bavail as u64 * block,
    })
}

/// The logical cores, or `None` when the system will not say: an unreadable
/// count is unknown, and 0 cores is not a machine.
fn num_cpus() -> Option<u32> {
    std::thread::available_parallelism()
        .map(|n| n.get() as u32)
        .ok()
}

#[cfg(target_os = "macos")]
fn load_average() -> Option<f64> {
    crate::macos::load_average()
}

#[cfg(not(target_os = "macos"))]
fn load_average() -> Option<f64> {
    fs::read_to_string("/proc/loadavg")
        .ok()?
        .split_whitespace()
        .next()?
        .parse()
        .ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nvidia_smi_runs_one_at_a_time_and_not_again_soon_after_a_hang() {
        let gate = SmiGate::new();
        let now = Instant::now();
        let none = Duration::ZERO;
        let first = gate.enter(now, none).unwrap();
        let busy = gate.enter(now, none).err().unwrap();
        assert!(busy.contains("still running"), "{busy}");
        drop(first);
        assert!(gate.enter(now, none).is_ok());
        gate.remember_failure(now, "nvidia-smi timed out after 8s");
        let held = gate
            .enter(now + Duration::from_secs(5), none)
            .err()
            .unwrap();
        assert!(
            held.contains("timed out") && held.contains("not asked again"),
            "{held}"
        );
        assert!(gate.enter(now + SMI_BACKOFF, none).is_ok());
        gate.forget_failure();
        assert!(gate.enter(now + Duration::from_secs(5), none).is_ok());
    }

    #[test]
    fn a_waiter_for_the_same_question_shares_the_answer_and_others_ask_their_own() {
        let share = SmiShare::new();
        let asked = Instant::now();
        assert!(share.reuse("q", asked).is_none());
        std::thread::sleep(Duration::from_millis(5));
        share.store("q".into(), Ok(vec![vec!["1".into()]]));
        assert_eq!(share.reuse("q", asked), Some(Ok(vec![vec!["1".into()]])));
        // A different question, or one asked after that answer, runs its own.
        assert!(share.reuse("other", asked).is_none());
        std::thread::sleep(Duration::from_millis(5));
        assert!(share.reuse("q", Instant::now()).is_none());
        share.store("q".into(), Err("failed".into()));
        assert_eq!(share.reuse("q", asked), Some(Err("failed".into())));
    }

    #[test]
    fn an_overlapping_call_waits_for_the_one_running_and_then_asks_its_own() {
        let gate = std::sync::Arc::new(SmiGate::new());
        let first = gate.enter(Instant::now(), Duration::ZERO).unwrap();
        let waiter = {
            let gate = gate.clone();
            std::thread::spawn(move || {
                gate.enter(Instant::now(), Duration::from_secs(5))
                    .map(|_flight| ())
            })
        };
        std::thread::sleep(Duration::from_millis(150));
        drop(first);
        assert!(waiter.join().unwrap().is_ok(), "the waiter was refused");
    }

    #[test]
    fn a_waiter_is_refused_at_once_when_the_one_it_waited_for_timed_out() {
        let gate = std::sync::Arc::new(SmiGate::new());
        let first = gate.enter(Instant::now(), Duration::ZERO).unwrap();
        let waiter = {
            let gate = gate.clone();
            std::thread::spawn(move || {
                gate.enter(Instant::now(), Duration::from_secs(5))
                    .map(|_flight| ())
            })
        };
        std::thread::sleep(Duration::from_millis(100));
        gate.remember_failure(Instant::now(), "nvidia-smi timed out after 8s");
        drop(first);
        let refused = waiter.join().unwrap().unwrap_err();
        assert!(refused.contains("not asked again"), "{refused}");
    }

    #[test]
    fn a_run_on_a_mac_is_listed_with_what_it_holds() {
        let gpu_user = |pid, name: &str| GpuProcess {
            pid,
            name: name.to_string(),
            gpu_percent: Some(40.0),
            ..Default::default()
        };
        let listed = with_runs(
            vec![gpu_user(7, "llama-server"), gpu_user(450, "WindowServer")],
            vec![
                (7, "com.sparkpulse.run.sp-a".to_string()),
                (9, "com.sparkpulse.run.sp-b".to_string()),
                (11, "com.sparkpulse.run.sp-c".to_string()),
            ],
            |pid| (pid != 11).then_some(u64::from(pid) * 100),
        );
        let row = |pid| listed.iter().find(|p| p.pid == pid).unwrap();
        // Busy: one row, with both readings.
        assert_eq!(row(7).gpu_percent, Some(40.0));
        assert_eq!(row(7).used_memory_bytes, Some(700));
        assert_eq!(row(7).container_id, "com.sparkpulse.run.sp-a");
        // Idle: still there, and no share of the GPU is claimed for it.
        assert_eq!(row(9).name, "sp-b");
        assert_eq!(row(9).gpu_percent, None);
        assert_eq!(row(9).used_memory_bytes, Some(900));
        // Unread is absent, and somebody else's process is not ours.
        assert_eq!(row(11).used_memory_bytes, None);
        assert_eq!(row(450).container_id, "");
        assert_eq!(row(450).used_memory_bytes, None);
        assert_eq!(listed.len(), 4);
    }

    #[test]
    fn an_unified_memory_gpu_reports_no_memory_rather_than_zero() {
        // What a DGX Spark's nvidia-smi actually prints.
        let row: Vec<String> = "0, NVIDIA GB10, GPU-abc, [N/A], [N/A], [N/A], 12, 41, [N/A], [N/A]"
            .split(',')
            .map(|f| f.trim().to_string())
            .collect();

        let gpu = gpu_from(&row).expect("a row with an index is a GPU");

        assert_eq!(gpu.name, "NVIDIA GB10");
        assert_eq!(gpu.memory_total_bytes, None);
        assert_eq!(gpu.utilization_percent, Some(12.0));
        assert_eq!(gpu.temperature_celsius, Some(41.0));
        assert_eq!(gpu.power_watts, None);
        assert_eq!(gpu.power_limit_watts, None);
        // NVML's fields are not read through nvidia-smi: absent, not zero.
        assert_eq!(gpu.graphics_clock_mhz, None);
        assert_eq!(gpu.throttle_reasons, None);
        assert_eq!(gpu.energy_millijoules, None);
    }

    #[test]
    fn a_gpu_that_reports_memory_reports_it_in_bytes() {
        let row: Vec<String> = "0, NVIDIA A100, GPU-x, 81920, 1024, 80896, 0, 35, 42.5, 300"
            .split(',')
            .map(|f| f.trim().to_string())
            .collect();

        let gpu = gpu_from(&row).unwrap();

        assert_eq!(gpu.memory_total_bytes, Some(81920 * 1_048_576));
        assert_eq!(gpu.memory_used_bytes, Some(1024 * 1_048_576));
        assert_eq!(gpu.power_watts, Some(42.5));
        assert_eq!(gpu.power_limit_watts, Some(300.0));
    }

    #[test]
    fn a_truncated_row_is_skipped_rather_than_half_read() {
        let row: Vec<String> = vec!["0".into()];
        assert!(gpu_from(&row).is_none());
    }

    #[test]
    fn a_process_row_carries_its_pid_and_memory() {
        let row: Vec<String> = "2957747, python3, 24576"
            .split(',')
            .map(|f| f.trim().to_string())
            .collect();

        let process = process_from(&row).unwrap();

        assert_eq!(process.pid, 2957747);
        assert_eq!(process.name, "python3");
        assert_eq!(process.used_memory_bytes, Some(24576 * 1_048_576));
    }

    #[test]
    fn buddy_counts_are_summed_per_order_across_zones() {
        let text = "Node 0, zone      DMA      1      0      2\n\
                    Node 0, zone   Normal    100     50     25      3\n";

        assert_eq!(buddy_blocks(text), vec![101, 50, 27, 3]);
    }

    #[test]
    fn a_zone_is_read_on_its_own() {
        let text = "Node 0, zone      DMA 1 1 1 1\nNode 0, zone   Normal 5 4 3\nNode 1, zone   Normal 1 1 1\n";
        assert_eq!(
            buddy_zone_nodes(text, "Normal"),
            vec![vec![5, 4, 3], vec![1, 1, 1]]
        );
        assert_eq!(buddy_zone_nodes(text, "DMA"), vec![vec![1, 1, 1, 1]]);
        assert!(buddy_zone_nodes(text, "Movable").is_empty());
    }

    #[test]
    fn a_buddy_line_that_does_not_parse_adds_nothing() {
        let text = "garbage\nNode 0, zone Normal 1 x 3\nNode 0, zone Movable 4 5\n";

        assert_eq!(buddy_blocks(text), vec![4, 5]);
    }

    #[test]
    fn the_page_size_is_a_power_of_two() {
        assert!(page_size().is_power_of_two());
    }

    #[test]
    fn collecting_never_panics_without_a_driver() {
        // The point of the module: a node with no nvidia-smi still answers.
        let stats = collect(&[]);
        assert!(stats.cpu_count.is_some_and(|n| n > 0));
    }

    #[test]
    fn psi_reads_some_and_full() {
        let text = "some avg10=1.50 avg60=0.75 avg300=0.10 total=12345\n\
                    full avg10=0.25 avg60=0.00 avg300=0.00 total=99\n";
        let stat = parse_psi(text).unwrap();
        let some = stat.some.unwrap();
        assert_eq!(some.avg10, 1.5);
        assert_eq!(some.total_us, 12345);
        assert_eq!(stat.full.unwrap().avg10, 0.25);
    }

    #[test]
    fn psi_with_no_parsable_line_is_absent() {
        assert!(parse_psi("").is_none());
        assert!(parse_psi("some avg10=x\n").is_none());
    }

    #[test]
    fn psi_tolerates_a_kernel_with_extra_fields() {
        let text = "some avg10=0.00 avg60=0.00 avg300=0.00 total=1 extra=7\n";
        assert_eq!(parse_psi(text).unwrap().some.unwrap().total_us, 1);
    }

    #[test]
    fn vmstat_keeps_only_the_allowlist() {
        let text = "nr_free_pages 100\nallocstall_normal 7\nallocstall_movable 2\n\
                    compact_stall 3\ncompact_fail 1\noom_kill 0\npgmajfault 55\n\
                    pswpin 4\npswpout 5\nsome_new_counter 9\ncompact_success 8\n";
        let counters = parse_vmstat(text);
        assert_eq!(counters.len(), 8);
        assert_eq!(counters["allocstall_normal"], 7);
        assert_eq!(counters["pswpout"], 5);
        assert!(!counters.contains_key("some_new_counter"));
        assert!(!counters.contains_key("compact_success"));
    }

    #[test]
    fn vmstat_skips_a_line_that_does_not_parse() {
        assert!(parse_vmstat("oom_kill lots\noom_kill\n").is_empty());
    }

    #[test]
    fn an_empty_mask_reads_no_pressure_and_reports_nothing_about_it() {
        let stats = collect(&[]);
        assert!(stats.pressure.is_none());
        assert!(stats.vm_counters.is_empty());
        assert!(!stats
            .unavailable
            .iter()
            .any(|u| u.starts_with("pressure") || u.starts_with("reclaim")));
    }

    #[test]
    fn the_mask_limits_what_is_read() {
        // Naming only proc_pressure reads nothing else: no GPUs, no memory,
        // and so no nvidia-smi was started to produce an empty list.
        let stats = collect(&["proc_pressure".to_string()]);
        assert!(stats.gpus.is_empty() && stats.processes.is_empty());
        assert!(stats.memory.is_none() && stats.buddy.is_none());
        assert!(stats.disks.is_empty());
        assert_eq!(stats.cpu_count, None);
        // Not asked for is not 0: the load and the CPU use are absent.
        assert!(stats.load_average_1m.is_none());
        assert!(stats.hottest_sensor_celsius.is_none() && stats.hottest_sensor_name.is_empty());
        assert!(stats.cpu_percent.is_none() && stats.cpu_busiest_core_percent.is_none());
        assert!(!stats.unavailable.iter().any(|u| u.starts_with("GPUs")));
    }

    #[test]
    fn helper_stalls_become_stats_and_a_missing_probe_is_a_reason_not_a_zero() {
        let mut stats = NodeStats::default();
        apply_stalls(
            &mut stats,
            Ok(StallSummaries {
                summaries: vec![spark_pulse_helper::proto::StallSummary {
                    container_id: "abc123abc123".into(),
                    kind: "compaction".into(),
                    count: 4,
                    total_ns: 9_000_000,
                    buckets: vec![0, 0, 4],
                }],
                window_seconds: 60,
                unavailable: String::new(),
                compaction_unavailable: "compaction stalls are not measured: x".into(),
                degraded: "threshold".into(),
            }),
        );
        assert_eq!(
            stats.unavailable,
            vec![
                "stalls: compaction: compaction stalls are not measured: x",
                "stalls: degraded: threshold"
            ]
        );
        stats.unavailable.clear();
        assert_eq!(stats.stalls.len(), 1);
        assert_eq!(stats.stalls[0].kind, "compaction");
        assert_eq!(stats.stalls[0].buckets, vec![0, 0, 4]);
        assert_eq!(stats.stalls_window_seconds, 60);
        assert!(stats.unavailable.is_empty());

        let mut none = NodeStats::default();
        apply_stalls(&mut none, Err("this kernel has no BTF".to_string()));
        assert!(none.stalls.is_empty());
        assert_eq!(none.unavailable, vec!["stalls: this kernel has no BTF"]);
    }

    #[test]
    fn stalls_are_read_only_when_named_and_a_node_with_no_helper_says_why() {
        let dir = tempfile::tempdir().unwrap();
        let paths = super::super::helper::Paths {
            serve: dir.path().join("helper.sock"),
            actions: dir.path().join("actions.sock"),
            caches: dir.path().join("caches.sock"),
            binary: dir.path().join("spark-pulse-helper"),
        };
        // Not named: no helper is asked, nothing is said about stalls.
        let quiet = collect_with_stalls(
            &GetNodeStats {
                include: vec!["proc_pressure".to_string()],
                stall_event_ms: 0,
            },
            &paths,
        );
        assert!(!quiet.unavailable.iter().any(|u| u.starts_with("stalls")));
        // Named, and nothing is listening: the reason, and no summaries.
        let asked = collect_with_stalls(
            &GetNodeStats {
                include: vec!["stalls".to_string()],
                stall_event_ms: 500,
            },
            &paths,
        );
        assert!(asked.stalls.is_empty());
        assert!(
            asked.unavailable.iter().any(|u| u.starts_with("stalls: ")),
            "{:?}",
            asked.unavailable
        );
        assert!(asked.gpus.is_empty() && asked.memory.is_none());
    }

    fn sample_of(gpu_name: &str) -> GpuSample {
        use spark_pulse_helper::proto::{SensorGpu, SensorProcess, ThrottleReasons};
        GpuSample {
            driver_version: "580.159.03".into(),
            cuda_driver_version: "13.0".into(),
            gpus: vec![SensorGpu {
                name: gpu_name.into(),
                temperature_celsius: Some(57.0),
                graphics_clock_mhz: Some(2405),
                performance_state: Some("P0".into()),
                throttle_reasons: Some(ThrottleReasons { active: vec![] }),
                ..Default::default()
            }],
            processes: vec![SensorProcess {
                pid: 1,
                name: "engine".into(),
                used_memory_bytes: None,
                gpu_index: 0,
            }],
            problems: vec!["GPU 0 power: GPU is lost".into()],
        }
    }

    use super::super::gpu_sensor::Fault;

    #[test]
    fn a_sensor_answer_is_nvml_and_keeps_absent_fields_absent() {
        let mut unavailable = Vec::new();
        let (gpus, processes, source, detail) =
            read_gpus(&mut unavailable, || Ok(sample_of("NVIDIA GB10")));
        assert_eq!(source, "nvml");
        assert_eq!(detail, "");
        assert_eq!(gpus[0].name, "NVIDIA GB10");
        assert_eq!(gpus[0].memory_total_bytes, None);
        assert_eq!(gpus[0].power_limit_watts, None);
        assert_eq!(gpus[0].temperature_celsius, Some(57.0));
        assert_eq!(gpus[0].graphics_clock_mhz, Some(2405));
        assert_eq!(gpus[0].mem_clock_mhz, None);
        assert_eq!(gpus[0].performance_state.as_deref(), Some("P0"));
        // Measured with none active stays a present, empty list.
        assert!(gpus[0]
            .throttle_reasons
            .as_ref()
            .is_some_and(|r| r.active.is_empty()));
        assert_eq!(gpus[0].ecc_corrected, None);
        assert_eq!(gpus[0].pcie_gen, None);
        assert_eq!(gpus[0].driver_version.as_deref(), Some("580.159.03"));
        assert_eq!(gpus[0].cuda_driver_version.as_deref(), Some("13.0"));
        assert_eq!(processes[0].used_memory_bytes, None);
        // A failed call is said; nothing else is.
        assert_eq!(unavailable, vec!["GPUs: GPU 0 power: GPU is lost"]);
    }

    #[test]
    fn a_missing_sensor_is_a_detail_not_a_warning_while_nvidia_smi_answers() {
        let mut unavailable = Vec::new();
        let (_g, _p, source, detail) = read_gpus(&mut unavailable, || {
            Err(Fault {
                reason: "not beside the agent".into(),
                hung: false,
            })
        });
        assert_eq!(detail, "not beside the agent");
        if source == "nvidia-smi" {
            assert!(unavailable.is_empty(), "{unavailable:?}");
        } else {
            // No nvidia-smi on this machine: neither reader works, so it is said.
            assert_eq!(source, "none");
            assert!(unavailable
                .iter()
                .any(|u| u == "GPUs: NVML sensor: not beside the agent"));
        }
    }

    #[test]
    fn a_hung_sensor_skips_the_fallback_and_says_so() {
        let mut unavailable = Vec::new();
        let (gpus, _p, source, _d) = read_gpus(&mut unavailable, || {
            Err(Fault {
                reason: "hung".into(),
                hung: true,
            })
        });
        assert!(gpus.is_empty());
        assert_eq!(source, "none");
        assert_eq!(unavailable, vec!["GPUs: NVML sensor: hung"]);
    }

    #[test]
    fn gpus_not_asked_for_start_no_reader_and_name_no_source() {
        let stats = collect(&["load".to_string()]);
        assert!(stats.gpus.is_empty());
        assert_eq!(stats.gpu_source, "");
        assert!(!stats.unavailable.iter().any(|u| u.starts_with("GPUs")));
    }
}
