//! The machine's own readings and the verdicts on them: GPU, memory, listening
//! ports, interfaces, free disk and the shape of free memory (#364).
//!
//! Every reading is a file or a syscall, or one direct `exec` with an argv
//! (`nvidia-smi`), and never a shell. `[N/A]` — what a DGX Spark's `nvidia-smi`
//! says for GPU memory because the pool is unified — stays *absent*, never zero:
//! zero would read as "no memory", which is a different and alarming claim.

use std::collections::BTreeSet;
use std::ffi::CString;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use super::{finding, flag, int, list, num, text, BROKEN, OK, WARN};
use crate::executor::bounded;
use crate::proto::{CheckFinding, CheckNode, WantedPath, WantedPort};

/// What `nvidia-smi` may take before it is killed and read as "no GPU".
const NVIDIA_SMI_TIMEOUT: Duration = Duration::from_secs(20);

/// Bytes demanded beyond the payload when the request names no policy.
const DEFAULT_DISK_HEADROOM: f64 = 1.25;

/// Where the files are. The real host is rooted at `/`; the tests root it at a
/// fixture tree.
#[derive(Debug, Clone)]
pub struct Host {
    root: PathBuf,
    /// The directories the agent's own `PATH` names, in order.
    pub path_dirs: Vec<PathBuf>,
    pub home: PathBuf,
    pub user: String,
    pub uid: u32,
    pub xdg_config_home: Option<PathBuf>,
    pub xdg_data_home: Option<PathBuf>,
    pub xdg_runtime_dir: Option<PathBuf>,
    pub page_size: u64,
}

impl Host {
    /// This machine.
    pub fn real() -> Self {
        // SAFETY: geteuid has no preconditions.
        let uid = unsafe { libc::geteuid() };
        let env_path = |name: &str| std::env::var_os(name).map(PathBuf::from);
        Self {
            root: PathBuf::from("/"),
            path_dirs: std::env::var_os("PATH")
                .map(|p| std::env::split_paths(&p).collect())
                .unwrap_or_default(),
            home: home_dir(uid),
            user: user_name(uid),
            uid,
            xdg_config_home: env_path("XDG_CONFIG_HOME"),
            xdg_data_home: env_path("XDG_DATA_HOME"),
            xdg_runtime_dir: env_path("XDG_RUNTIME_DIR"),
            page_size: crate::executor::stats::page_size(),
        }
    }

    /// Where the host's files live, for the tests.
    #[cfg(test)]
    pub fn root_for_tests(&self) -> &Path {
        &self.root
    }

    /// A host whose files live under `root`, for the tests.
    pub fn for_tests(root: &Path) -> Self {
        Self {
            root: root.to_path_buf(),
            path_dirs: vec![root.join("usr/bin")],
            home: PathBuf::from("/home/spark"),
            user: "spark".to_string(),
            uid: 1000,
            xdg_config_home: None,
            xdg_data_home: None,
            xdg_runtime_dir: None,
            page_size: 4096,
        }
    }

    /// An absolute host path, under the fixture root when there is one.
    pub fn at(&self, absolute: impl AsRef<Path>) -> PathBuf {
        let path = absolute.as_ref();
        match path.strip_prefix("/") {
            Ok(relative) => self.root.join(relative),
            Err(_) => self.root.join(path),
        }
    }

    pub fn read(&self, absolute: &str) -> Option<String> {
        fs::read_to_string(self.at(absolute)).ok()
    }

    /// Whether a program is an executable file in one of the `PATH` directories.
    pub fn on_path(&self, program: &str) -> bool {
        use std::os::unix::fs::PermissionsExt;
        self.path_dirs.iter().any(|dir| {
            fs::metadata(dir.join(program))
                .is_ok_and(|meta| meta.is_file() && meta.permissions().mode() & 0o111 != 0)
        })
    }

    /// `/proc/meminfo`, or on a Mac the kernel's own count; `None` when it
    /// cannot be read.
    pub fn meminfo(&self) -> Option<MemInfo> {
        #[cfg(target_os = "macos")]
        if self.is_real() {
            return crate::macos::memory().map(|memory| MemInfo {
                total: memory.total,
                available: Some(memory.total.saturating_sub(memory.used)),
            });
        }
        parse_meminfo(&self.read("/proc/meminfo")?)
    }

    #[cfg(target_os = "macos")]
    fn is_real(&self) -> bool {
        self.root == Path::new("/")
    }

    /// Every TCP port something listens on, from `/proc/net/tcp` and `tcp6`, or
    /// on a Mac from `netstat`. `None` when they cannot be read.
    pub fn listening_ports(&self) -> Option<BTreeSet<u16>> {
        #[cfg(target_os = "macos")]
        if self.is_real() {
            return netstat_ports();
        }
        let v4 = self.read("/proc/net/tcp");
        let v6 = self.read("/proc/net/tcp6");
        if v4.is_none() && v6.is_none() {
            return None;
        }
        let mut ports = BTreeSet::new();
        for table in [v4, v6].into_iter().flatten() {
            ports.extend(parse_listening(&table));
        }
        Some(ports)
    }

    pub fn net_devices(&self) -> Option<BTreeSet<String>> {
        dir_names(&self.at("/sys/class/net"))
    }

    /// `/sys/class/infiniband`; a node with no RoCE hardware has no such
    /// directory and that is an empty list, not an unreadable one.
    pub fn ib_devices(&self) -> Option<BTreeSet<String>> {
        Some(dir_names(&self.at("/sys/class/infiniband")).unwrap_or_default())
    }

    /// Free blocks per buddy order and the page size they are counted in.
    pub fn memory_shape(&self) -> Option<Shape> {
        let text = self.read("/proc/buddyinfo")?;
        let blocks = crate::executor::stats::buddy_blocks(&text);
        (self.page_size > 0 && !blocks.is_empty()).then_some(Shape {
            page_size: self.page_size,
            blocks,
            normal: crate::executor::stats::buddy_zone_nodes(&text, "Normal"),
        })
    }

    /// Free space on the filesystem that holds `path`, or on the nearest
    /// ancestor that exists: a docker root or a hub cache that has never been
    /// created is an ordinary state, and the filesystem it will be created on
    /// is the one to measure.
    pub fn measure(&self, path: &str) -> Option<Measured> {
        if (path == "~" || path.starts_with("~/")) && self.home.as_os_str().is_empty() {
            // No $HOME and no passwd home: the path cannot be placed, and
            // walking up from it would answer for `/`.
            return None;
        }
        let mut logical = PathBuf::from(expand_home(path, &self.home));
        while !self.at(&logical).is_dir() {
            if !logical.pop() || logical.as_os_str().is_empty() {
                logical = PathBuf::from("/");
                break;
            }
        }
        let real = self.at(&logical);
        let (total, available) = statvfs(&real)?;
        // Resolve links so `/var/run` and the like land on their real mount;
        // under a fixture root the logical path is already the answer.
        let resolved = if self.root == Path::new("/") {
            fs::canonicalize(&real).unwrap_or(real)
        } else {
            logical
        };
        let mount = self
            .read("/proc/self/mountinfo")
            .map(|info| mount_of(&info, &resolved))
            .unwrap_or_else(|| "/".to_string());
        Some(Measured {
            mount,
            total_bytes: total,
            available_bytes: available,
        })
    }
}

/// The user's passwd entry (`name`, `home`), read with `getpwuid_r` into a
/// buffer this function owns, so nothing points into libc's static storage.
pub(crate) fn passwd_entry(uid: u32) -> Option<(String, String)> {
    let mut size = match unsafe { libc::sysconf(libc::_SC_GETPW_R_SIZE_MAX) } {
        n if n > 0 => n as usize,
        _ => 1024,
    };
    loop {
        let mut buffer = vec![0 as libc::c_char; size];
        // SAFETY: an all-zero passwd is a valid value to be filled in.
        let mut entry: libc::passwd = unsafe { std::mem::zeroed() };
        let mut found: *mut libc::passwd = std::ptr::null_mut();
        // SAFETY: every pointer is to storage owned here and alive for the call.
        let code = unsafe {
            libc::getpwuid_r(
                uid,
                &mut entry,
                buffer.as_mut_ptr(),
                buffer.len(),
                &mut found,
            )
        };
        if code == libc::ERANGE && size < 1 << 20 {
            size *= 2;
            continue;
        }
        if code != 0 || found.is_null() {
            return None;
        }
        // SAFETY: on success both strings are NUL-terminated inside `buffer`,
        // and are copied out before it is dropped.
        let (name, home) = unsafe {
            (
                std::ffi::CStr::from_ptr(entry.pw_name)
                    .to_string_lossy()
                    .into_owned(),
                std::ffi::CStr::from_ptr(entry.pw_dir)
                    .to_string_lossy()
                    .into_owned(),
            )
        };
        return Some((name, home));
    }
}

fn user_name(uid: u32) -> String {
    passwd_entry(uid)
        .map(|(name, _)| name)
        .filter(|name| !name.is_empty())
        .or_else(|| std::env::var("USER").ok())
        .unwrap_or_default()
}

/// `$HOME`, else the passwd home: an agent started without the variable
/// still has a home, and an unexpandable `~` must never read as `/`.
fn home_dir(uid: u32) -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|home| !home.as_os_str().is_empty())
        .or_else(|| {
            passwd_entry(uid)
                .map(|(_, home)| PathBuf::from(home))
                .filter(|home| !home.as_os_str().is_empty())
        })
        .unwrap_or_default()
}

pub(super) fn expand_home(path: &str, home: &Path) -> String {
    match path.strip_prefix("~/") {
        Some(rest) if !home.as_os_str().is_empty() => {
            home.join(rest).to_string_lossy().into_owned()
        }
        _ => path.to_string(),
    }
}

pub(super) fn dir_names(dir: &Path) -> Option<BTreeSet<String>> {
    let entries = fs::read_dir(dir).ok()?;
    Some(
        entries
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect(),
    )
}

pub(super) fn statvfs(path: &Path) -> Option<(u64, u64)> {
    let c_path = CString::new(path.as_os_str().as_encoded_bytes()).ok()?;
    // SAFETY: statvfs fills a struct we own from a NUL-terminated path.
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(c_path.as_ptr(), &mut stat) } != 0 {
        return None;
    }
    let block = stat.f_frsize as u64;
    Some((stat.f_blocks as u64 * block, stat.f_bavail as u64 * block))
}

/// Free and total bytes and inodes of the filesystem holding a path. A
/// filesystem that keeps no inode table (btrfs, zfs) reports zero inodes: that
/// is *not reported*, and the caller must not judge it.
pub(super) struct FsStats {
    pub free_bytes: u64,
    pub total_bytes: u64,
    pub free_inodes: u64,
    pub total_inodes: u64,
}

pub(super) fn statvfs_inodes(path: &Path) -> Option<FsStats> {
    let c_path = CString::new(path.as_os_str().as_encoded_bytes()).ok()?;
    // SAFETY: statvfs fills a struct we own from a NUL-terminated path.
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(c_path.as_ptr(), &mut stat) } != 0 {
        return None;
    }
    let block = stat.f_frsize as u64;
    Some(FsStats {
        free_bytes: stat.f_bavail as u64 * block,
        total_bytes: stat.f_blocks as u64 * block,
        free_inodes: stat.f_favail as u64,
        total_inodes: stat.f_files as u64,
    })
}

/// The longest mount point in a `mountinfo` table that holds `path`.
pub fn mount_of(mountinfo: &str, path: &Path) -> String {
    let mut best = "/".to_string();
    for line in mountinfo.lines() {
        let Some(point) = line.split_whitespace().nth(4) else {
            continue;
        };
        let point = unescape_mount(point);
        if path.starts_with(&point) && point.len() >= best.len() {
            best = point;
        }
    }
    best
}

/// `\040` and friends in a mount point.
fn unescape_mount(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\\'
            && i + 3 < bytes.len()
            && bytes[i + 1..i + 4].iter().all(u8::is_ascii_digit)
        {
            let code = u32::from(bytes[i + 1] - b'0') * 64
                + u32::from(bytes[i + 2] - b'0') * 8
                + u32::from(bytes[i + 3] - b'0');
            out.push(code as u8);
            i += 4;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// A filesystem's size and free bytes.
#[derive(Debug, Clone)]
pub struct Measured {
    pub mount: String,
    pub total_bytes: u64,
    pub available_bytes: u64,
}

/// `/proc/meminfo`, in bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MemInfo {
    pub total: u64,
    pub available: Option<u64>,
}

pub fn parse_meminfo(text: &str) -> Option<MemInfo> {
    let mut total = None;
    let mut available = None;
    for line in text.lines() {
        let Some((key, rest)) = line.split_once(':') else {
            continue;
        };
        let mut parts = rest.split_whitespace();
        let Some(value) = parts.next().and_then(|v| v.parse::<u64>().ok()) else {
            continue;
        };
        let scale = if parts.next().is_some_and(|u| u.eq_ignore_ascii_case("kb")) {
            1024
        } else {
            1
        };
        match key.trim() {
            "MemTotal" => total = Some(value * scale),
            "MemAvailable" => available = Some(value * scale),
            _ => {}
        }
    }
    total.map(|total| MemInfo { total, available })
}

/// The ports in LISTEN state out of `/proc/net/tcp` or `tcp6`.
///
/// A line reads `sl local_address rem_address st …`; the local address is
/// `HEXADDR:HEXPORT` and state `0A` is LISTEN.
pub fn parse_listening(table: &str) -> BTreeSet<u16> {
    let mut ports = BTreeSet::new();
    for line in table.lines().skip(1) {
        let fields: Vec<&str> = line.split_whitespace().collect();
        if fields.len() < 4 || fields[3] != "0A" {
            continue;
        }
        let Some((_, port)) = fields[1].rsplit_once(':') else {
            continue;
        };
        if let Ok(port) = u16::from_str_radix(port, 16) {
            if port > 0 {
                ports.insert(port);
            }
        }
    }
    ports
}

/// What `netstat` may take; it answers in milliseconds.
#[cfg(target_os = "macos")]
const NETSTAT_TIMEOUT: Duration = Duration::from_secs(5);

/// The kernel's socket table, which macOS shows any user through `netstat`.
#[cfg(target_os = "macos")]
fn netstat_ports() -> Option<BTreeSet<u16>> {
    let mut command = Command::new("/usr/sbin/netstat");
    command.args(["-an", "-p", "tcp"]);
    let output = bounded::run(command, NETSTAT_TIMEOUT).ok()?;
    output
        .status
        .is_some_and(|status| status.success())
        .then(|| parse_netstat(&String::from_utf8_lossy(&output.stdout)))
        .flatten()
}

/// The ports in LISTEN state out of `netstat -an -p tcp`: the local address is
/// the fourth column, its port after the last dot.
/// `None` for a table without its heading: a macOS that will not show the
/// sockets prints nothing and still exits 0, which is not "no port is taken".
pub fn parse_netstat(table: &str) -> Option<BTreeSet<u16>> {
    table.contains("Local Address").then_some(())?;
    let ports = table
        .lines()
        .map(|line| line.split_whitespace().collect::<Vec<_>>())
        .filter(|fields| fields.get(5) == Some(&"LISTEN"))
        .filter_map(|fields| fields[3].rsplit_once('.')?.1.parse().ok())
        .filter(|port| *port > 0)
        .collect();
    Some(ports)
}

// ── The GPU ──────────────────────────────────────────────────────────────────

/// One row of `nvidia-smi --query-gpu`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Gpu {
    pub index: u32,
    pub name: String,
    pub memory_total_mib: Option<u64>,
    pub memory_free_mib: Option<u64>,
}

/// What asking `nvidia-smi` produced.
#[derive(Debug, Clone, Default)]
pub struct GpuRead {
    /// The command ran and exited 0.
    pub ok: bool,
    /// The most useful line it said when it did not.
    pub message: String,
    pub gpus: Vec<Gpu>,
}

/// The Mac's own GPU, whose memory is the host's; elsewhere run `nvidia-smi
/// --query-gpu … --format=csv` directly (no shell).
pub fn read_gpus() -> GpuRead {
    #[cfg(target_os = "macos")]
    if let Some(gpu) = crate::macos::gpu() {
        return GpuRead {
            ok: true,
            message: String::new(),
            gpus: vec![Gpu {
                index: 0,
                name: gpu.model,
                memory_total_mib: None,
                memory_free_mib: None,
            }],
        };
    }
    let mut command = Command::new("nvidia-smi");
    command.args([
        "--query-gpu=index,name,memory.total,memory.free",
        "--format=csv,noheader,nounits",
    ]);
    match bounded::run(command, NVIDIA_SMI_TIMEOUT) {
        Err(error) => GpuRead {
            ok: false,
            message: format!("nvidia-smi: {error}"),
            gpus: Vec::new(),
        },
        Ok(output) if output.timed_out() => GpuRead {
            ok: false,
            message: "nvidia-smi timed out".to_string(),
            gpus: Vec::new(),
        },
        Ok(output) => {
            let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
            let stderr = String::from_utf8_lossy(&output.stderr).into_owned();
            let ok = output.status.is_some_and(|s| s.success());
            let said = if stderr.trim().is_empty() {
                &stdout
            } else {
                &stderr
            };
            GpuRead {
                ok,
                message: first_line(said),
                gpus: if ok { parse_gpus(&stdout) } else { Vec::new() },
            }
        }
    }
}

pub(super) fn first_line(text: &str) -> String {
    text.trim()
        .lines()
        .next()
        .unwrap_or("")
        .chars()
        .take(200)
        .collect()
}

/// `index,name,memory.total,memory.free` rows, memory left absent when
/// `nvidia-smi` declines to say.
pub fn parse_gpus(csv: &str) -> Vec<Gpu> {
    let mut gpus = Vec::new();
    for line in csv.trim().lines() {
        let parts: Vec<&str> = line.split(',').map(str::trim).collect();
        if parts.len() < 2 {
            continue;
        }
        let Ok(index) = parts[0].parse::<u32>() else {
            continue;
        };
        gpus.push(Gpu {
            index,
            name: parts[1].to_string(),
            memory_total_mib: parts.get(2).and_then(|v| mib(v)),
            memory_free_mib: parts.get(3).and_then(|v| mib(v)),
        });
    }
    gpus
}

fn mib(raw: &str) -> Option<u64> {
    let value = raw.trim_matches(|c| c == '[' || c == ']' || c == ' ');
    if value.is_empty() || matches!(value, "N/A" | "NA" | "Not Supported" | "Unknown Error") {
        return None;
    }
    value
        .parse::<f64>()
        .ok()
        .filter(|v| *v >= 0.0)
        .map(|v| v as u64)
}

/// A GPU visible, and an honest answer about memory. A node is never failed
/// for memory `nvidia-smi` declined to report: the unified pool is read from
/// `/proc/meminfo` instead.
pub fn judge_gpu(read: &GpuRead, available: Option<u64>) -> CheckFinding {
    if !read.ok || read.gpus.is_empty() {
        return finding(
            "gpu",
            "gpu",
            BROKEN,
            "gpu.none",
            "",
            vec![text("message", read.message.clone())],
        );
    }
    let reported: Vec<&Gpu> = read
        .gpus
        .iter()
        .filter(|g| g.memory_free_mib.is_some())
        .collect();
    let count = read.gpus.len();
    if !reported.is_empty() {
        let free_mib: u64 = reported.iter().filter_map(|g| g.memory_free_mib).sum();
        return finding(
            "gpu",
            "gpu",
            OK,
            "gpu.reported",
            "",
            vec![
                int("gpu_count", count),
                int("free_bytes", free_mib * 1024 * 1024),
                text("memory_source", "nvidia-smi"),
            ],
        );
    }
    if let Some(available) = available.filter(|a| *a > 0) {
        return finding(
            "gpu",
            "gpu",
            OK,
            "gpu.unified",
            "",
            vec![
                int("gpu_count", count),
                int("free_bytes", available),
                text("memory_source", "meminfo"),
            ],
        );
    }
    finding(
        "gpu",
        "gpu",
        WARN,
        "gpu.unreported",
        "",
        vec![
            int("gpu_count", count),
            text("memory_source", "unavailable"),
        ],
    )
}

// ── Ports ────────────────────────────────────────────────────────────────────

/// Every port the run binds on this node, and nothing else.
pub fn judge_ports(wanted: &[WantedPort], listening: Option<&BTreeSet<u16>>) -> Vec<CheckFinding> {
    let Some(listening) = listening else {
        let api = wanted
            .iter()
            .find(|w| w.role == "api")
            .map(|w| w.port)
            .unwrap_or(0);
        return vec![finding(
            "ports",
            "ports",
            WARN,
            "ports.unreadable",
            "",
            vec![int("api_port", api)],
        )];
    };
    wanted
        .iter()
        .filter(|w| w.port > 0)
        .map(|w| {
            let busy = u16::try_from(w.port).is_ok_and(|p| listening.contains(&p));
            let (status, code) = match (busy, w.fatal) {
                (false, _) => (OK, "ports.free"),
                (true, true) => (BROKEN, "ports.bound"),
                (true, false) => (WARN, "ports.bound_nonfatal"),
            };
            finding(
                "ports",
                "ports",
                status,
                code,
                &w.port.to_string(),
                vec![int("port", w.port), text("role", w.role.clone())],
            )
        })
        .collect()
}

// ── Interfaces ───────────────────────────────────────────────────────────────

/// Whether a selector entry names at least one device: an exact hit or a
/// prefix, because NCCL's selectors match by prefix.
pub fn resolves(name: &str, devices: &BTreeSet<String>) -> bool {
    devices.contains(name) || devices.iter().any(|d| d.starts_with(name))
}

/// That the interface names the plan pins exist on the node.
pub fn judge_interfaces(
    netdevs: &[String],
    ibdevs: &[String],
    net: Option<BTreeSet<String>>,
    ib: Option<BTreeSet<String>>,
) -> Vec<CheckFinding> {
    let (Some(net), Some(ib)) = (net, ib) else {
        return vec![finding(
            "interfaces",
            "interfaces",
            WARN,
            "interfaces.unreadable",
            "",
            vec![],
        )];
    };
    let all: Vec<String> = net.union(&ib).cloned().collect();
    let mut net_wanted = netdevs.to_vec();
    net_wanted.sort();
    net_wanted.dedup();
    let mut ib_wanted = ibdevs.to_vec();
    ib_wanted.sort();
    ib_wanted.dedup();
    let rows = net_wanted
        .iter()
        .map(|n| (n, resolves(n, &net), "/sys/class/net"))
        .chain(
            ib_wanted
                .iter()
                .map(|n| (n, resolves(n, &ib), "/sys/class/infiniband")),
        );
    rows.map(|(name, present, where_)| {
        if present {
            finding(
                "interfaces",
                "interfaces",
                OK,
                "interface.present",
                name,
                vec![text("interface", name.clone())],
            )
        } else {
            finding(
                "interfaces",
                "interfaces",
                BROKEN,
                "interface.missing",
                name,
                vec![
                    text("interface", name.clone()),
                    text("where", where_),
                    list("present", &all),
                ],
            )
        }
    })
    .collect()
}

// ── Disk ─────────────────────────────────────────────────────────────────────

/// Room for the image and for the weights, on the filesystems that hold them,
/// grouped by mount point: a node with one big filesystem needs room for both at
/// once, and a node with two needs each separately.
pub fn judge_disk(host: &Host, paths: &[WantedPath], headroom: f64) -> Vec<CheckFinding> {
    let headroom = if headroom > 0.0 {
        headroom
    } else {
        DEFAULT_DISK_HEADROOM
    };
    struct Slot {
        mount: String,
        need: u64,
        roles: Vec<String>,
        available: u64,
    }
    let mut slots: Vec<Slot> = Vec::new();
    let mut unmeasured: Vec<CheckFinding> = Vec::new();
    for wanted in paths {
        let role = if wanted.role == "image_store" {
            "image"
        } else {
            wanted.role.as_str()
        };
        // An empty path is a root nobody could name; it is never guessed.
        let path = wanted.path.trim();
        let found = if path.is_empty() {
            None
        } else {
            host.measure(path)
        };
        let Some(found) = found else {
            if wanted.need_bytes > 0 {
                unmeasured.push(finding(
                    "disk",
                    "disk",
                    WARN,
                    "disk.unmeasured",
                    path,
                    vec![text("role", role), int("need_bytes", wanted.need_bytes)],
                ));
            }
            continue;
        };
        if wanted.need_bytes == 0 {
            continue;
        }
        match slots.iter_mut().find(|s| s.mount == found.mount) {
            Some(slot) => {
                slot.need += wanted.need_bytes;
                slot.roles.push(role.to_string());
            }
            None => slots.push(Slot {
                mount: found.mount,
                need: wanted.need_bytes,
                roles: vec![role.to_string()],
                available: found.available_bytes,
            }),
        }
    }
    if slots.is_empty() && unmeasured.is_empty() {
        return vec![finding(
            "disk",
            "disk",
            OK,
            "disk.nothing_to_write",
            "",
            vec![],
        )];
    }
    slots.sort_by(|a, b| a.mount.cmp(&b.mount));
    let mut findings: Vec<CheckFinding> = slots
        .into_iter()
        .map(|slot| {
            let need = (slot.need as f64 * headroom) as u64;
            let (status, code) = if slot.available >= need {
                (OK, "disk.fits")
            } else {
                (BROKEN, "disk.short")
            };
            finding(
                "disk",
                "disk",
                status,
                code,
                &slot.mount,
                vec![
                    text("mount", slot.mount.clone()),
                    int("available_bytes", slot.available),
                    int("needed_bytes", need),
                    list("for", &slot.roles),
                    int(
                        "headroom_percent",
                        ((headroom - 1.0) * 100.0).round() as i64,
                    ),
                ],
            )
        })
        .collect();
    findings.extend(unmeasured);
    findings
}

// ── Memory shape ─────────────────────────────────────────────────────────────

/// The buddy allocator's free blocks, counted in `page_size` pages.
#[derive(Debug, Clone)]
pub struct Shape {
    pub page_size: u64,
    pub blocks: Vec<u64>,
    /// The same counts for zone Normal alone, where the GPU driver's own
    /// allocations come from. Empty when the node has no such zone.
    pub normal: Vec<Vec<u64>>,
}

/// The smallest block the GPU driver needs unbroken for a context: measured
/// failing with one block of this size and nothing larger in zone Normal.
const UNBROKEN_BLOCK_BYTES: u64 = 1024 * 1024;

/// Below this share of zone Normal's free memory in blocks of
/// [`UNBROKEN_BLOCK_BYTES`] or more, a GPU engine may not start at all. Not a
/// measured threshold: two failures with practically none, and healthy nodes
/// with tens of percent.
const NO_UNBROKEN_BELOW_PERCENT: f64 = 1.0;

/// The thresholds the verdict rests on, sent by the control plane.
#[derive(Debug, Clone, Copy)]
pub struct ShapePolicy {
    pub fragmented_below_percent: f64,
    pub min_free_bytes: u64,
    pub huge_block_bytes: u64,
}

impl ShapePolicy {
    pub fn from_request(req: &CheckNode) -> Self {
        let or = |value: u64, default: u64| if value > 0 { value } else { default };
        Self {
            fragmented_below_percent: if req.shape_fragmented_below_percent > 0.0 {
                req.shape_fragmented_below_percent
            } else {
                50.0
            },
            min_free_bytes: or(req.shape_min_free_bytes, 1024 * 1024 * 1024),
            huge_block_bytes: or(req.shape_huge_block_bytes, 2 * 1024 * 1024),
        }
    }
}

#[derive(Default)]
struct ZoneReading {
    free: u64,
    unbroken: u64,
    largest: u64,
    percent: f64,
    fails: bool,
}

/// One NUMA node's zone Normal: how much is free, how much of it is in blocks
/// the GPU driver can use whole, and whether practically none is.
fn zone_reading(page_size: u64, counts: &[u64], min_free_bytes: u64) -> ZoneReading {
    let mut r = ZoneReading::default();
    for (order, count) in counts.iter().enumerate() {
        let size = page_size << order;
        r.free += size * count;
        if size >= UNBROKEN_BLOCK_BYTES {
            r.unbroken += size * count;
        }
        if *count > 0 {
            r.largest = size;
        }
    }
    r.percent = if r.free > 0 {
        ((r.unbroken as f64 / r.free as f64) * 1000.0).round() / 10.0
    } else {
        0.0
    };
    r.fails = r.free >= min_free_bytes && r.percent < NO_UNBROKEN_BELOW_PERCENT;
    r
}

/// Is the free memory in pieces a GPU can map with large pages? Advice only: a
/// fragmented node still loads the model, over smaller blocks.
pub fn judge_memory_shape(shape: &Shape, policy: ShapePolicy) -> CheckFinding {
    let mut free = 0_u64;
    let mut contiguous = 0_u64;
    let mut largest = 0_u64;
    for (order, count) in shape.blocks.iter().enumerate() {
        let size = shape.page_size << order;
        let total = size * count;
        free += total;
        if size >= policy.huge_block_bytes {
            contiguous += total;
        }
        if *count > 0 {
            largest = size;
        }
    }
    let percent = if free > 0 {
        ((contiguous as f64 / free as f64) * 1000.0).round() / 10.0
    } else {
        0.0
    };
    let fragmented = free >= policy.min_free_bytes && percent < policy.fragmented_below_percent;
    // Zone Normal on its own, each NUMA node by itself: the other zones' large
    // blocks do not help it, nor do another node's. The node that fails with
    // the most free memory is the one reported; with none failing, the one with
    // the most free.
    let mut judged: Option<ZoneReading> = None;
    for counts in &shape.normal {
        let reading = zone_reading(shape.page_size, counts, policy.min_free_bytes);
        let better = match &judged {
            None => true,
            Some(best) => (reading.fails, reading.free) > (best.fails, best.free),
        };
        if better {
            judged = Some(reading);
        }
    }
    let normal = judged.unwrap_or_default();
    let (normal_free, normal_unbroken, normal_largest, normal_percent) =
        (normal.free, normal.unbroken, normal.largest, normal.percent);
    let no_unbroken_block = normal.fails;
    finding(
        "memory_shape",
        "memory_shape",
        if fragmented || no_unbroken_block {
            WARN
        } else {
            OK
        },
        if no_unbroken_block {
            "memory_shape.no_unbroken_block"
        } else if fragmented {
            "memory_shape.fragmented"
        } else {
            "memory_shape.contiguous"
        },
        "",
        vec![
            int("page_size_bytes", shape.page_size),
            int("free_bytes", free),
            int("contiguous_bytes", contiguous),
            num("contiguous_percent", percent),
            int("largest_block_bytes", largest),
            flag("fragmented", fragmented),
            int("normal_free_bytes", normal_free),
            int("normal_unbroken_bytes", normal_unbroken),
            num("normal_unbroken_percent", normal_percent),
            int("normal_largest_block_bytes", normal_largest),
            flag("no_unbroken_block", no_unbroken_block),
        ],
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::reading::Value;

    fn fixture() -> tempfile::TempDir {
        tempfile::tempdir().unwrap()
    }

    fn put(root: &Path, path: &str, body: &str) {
        let full = root.join(path.trim_start_matches('/'));
        fs::create_dir_all(full.parent().unwrap()).unwrap();
        fs::write(full, body).unwrap();
    }

    fn reading_of<'a>(f: &'a CheckFinding, name: &str) -> Option<&'a Value> {
        f.readings
            .iter()
            .find(|r| r.name == name)
            .and_then(|r| r.value.as_ref())
    }

    /// `/proc/net/tcp` as a node with ssh, the registry and the control plane.
    const TCP: &str = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n\
   0: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1 1 0 100 0 0 10 0\n\
   1: 00000000:1388 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2 1 0 100 0 0 10 0\n\
   2: 0100007F:1F64 0100007F:C350 01 00000000:00000000 00:00000000 00000000  1000        0 3 1 0 100 0 0 10 0\n";

    const TCP6: &str = "  sl  local_address                         remote_address                        st\n\
   0: 00000000000000000000000000000000:1F64 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 4 1 0 100 0 0 10 0\n";

    #[test]
    fn it_reads_listening_ports_from_both_tables_and_skips_other_states() {
        let root = fixture();
        put(root.path(), "/proc/net/tcp", TCP);
        put(root.path(), "/proc/net/tcp6", TCP6);
        let host = Host::for_tests(root.path());
        let ports = host.listening_ports().unwrap();
        // 22 and 5000 listen; 8036 (0x1F64) listens on v6; the ESTABLISHED row
        // on 0x1F64 is not what makes it busy.
        assert_eq!(
            ports.iter().copied().collect::<Vec<_>>(),
            vec![22, 5000, 8036]
        );
    }

    #[test]
    fn it_reads_listening_ports_from_a_macs_netstat() {
        let table = "Active Internet connections (including servers)\n\
Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)    \n\
tcp4       0      0  192.168.1.9.22         192.168.1.4.50122      ESTABLISHED\n\
tcp46      0      0  *.3283                 *.*                    LISTEN     \n\
tcp6       0      0  fe80::1%lo0.8080       *.*                    LISTEN     \n\
tcp4       0      0  127.0.0.1.8000         *.*                    LISTEN     \n\
tcp4       0      0  *.*                    *.*                    CLOSED     \n";
        let ports: Vec<u16> = parse_netstat(table).unwrap().into_iter().collect();
        assert_eq!(ports, vec![3283, 8000, 8080]);
        assert_eq!(parse_netstat(""), None);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn this_mac_answers_for_itself() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let host = Host::real();
        // `None` where macOS keeps the table to itself.
        if let Some(ports) = host.listening_ports() {
            assert!(ports.contains(&listener.local_addr().unwrap().port()));
        }
        let memory = host.meminfo().expect("the kernel answers");
        assert!(memory.available.unwrap() <= memory.total);
    }

    #[test]
    fn unreadable_tables_are_unknown_not_empty() {
        let root = fixture();
        let host = Host::for_tests(root.path());
        assert!(host.listening_ports().is_none());
        let findings = judge_ports(
            &[WantedPort {
                port: 9000,
                role: "api".into(),
                fatal: true,
            }],
            None,
        );
        assert_eq!(findings[0].reason_code, "ports.unreadable");
        assert_eq!(findings[0].status, WARN);
    }

    #[test]
    fn a_bound_port_blocks_only_where_it_is_fatal() {
        let busy: BTreeSet<u16> = [9000, 29501].into_iter().collect();
        let wanted = [
            WantedPort {
                port: 9000,
                role: "api".into(),
                fatal: true,
            },
            WantedPort {
                port: 29501,
                role: "rendezvous".into(),
                fatal: false,
            },
            WantedPort {
                port: 50052,
                role: "rpc".into(),
                fatal: true,
            },
        ];
        let findings = judge_ports(&wanted, Some(&busy));
        let codes: Vec<_> = findings.iter().map(|f| f.reason_code.as_str()).collect();
        assert_eq!(codes, ["ports.bound", "ports.bound_nonfatal", "ports.free"]);
        assert_eq!(findings[0].status, BROKEN);
        assert_eq!(findings[1].status, WARN);
        assert_eq!(findings[2].status, OK);
    }

    #[test]
    fn a_gb10_reports_no_gpu_memory_and_the_pool_is_read_from_meminfo() {
        let gpus = parse_gpus("0, NVIDIA GB10, [N/A], [N/A]\n");
        assert_eq!(gpus.len(), 1);
        assert_eq!(gpus[0].memory_total_mib, None);
        assert_eq!(gpus[0].memory_free_mib, None);
        let read = GpuRead {
            ok: true,
            message: String::new(),
            gpus,
        };
        let verdict = judge_gpu(&read, Some(101_400_000 * 1024));
        assert_eq!(verdict.reason_code, "gpu.unified");
        assert_eq!(verdict.status, OK);
        assert!(matches!(
            reading_of(&verdict, "free_bytes"),
            Some(Value::Integer(v)) if *v == 101_400_000 * 1024
        ));
        // No pool figure either: advice, never a failure.
        let verdict = judge_gpu(&read, None);
        assert_eq!(verdict.reason_code, "gpu.unreported");
        assert_eq!(verdict.status, WARN);
    }

    #[test]
    fn a_workstation_card_reports_its_own_memory() {
        let gpus = parse_gpus("0, NVIDIA GeForce RTX 3060, 12288, 11264\n");
        assert_eq!(gpus[0].memory_total_mib, Some(12288));
        let read = GpuRead {
            ok: true,
            message: String::new(),
            gpus,
        };
        let verdict = judge_gpu(&read, Some(1));
        assert_eq!(verdict.reason_code, "gpu.reported");
        assert!(matches!(
            reading_of(&verdict, "free_bytes"),
            Some(Value::Integer(v)) if *v == 11264 * 1024 * 1024
        ));
    }

    #[test]
    fn no_gpu_is_a_failure_with_what_nvidia_smi_said() {
        let read = GpuRead {
            ok: false,
            message: "NVIDIA-SMI has failed".into(),
            gpus: vec![],
        };
        let verdict = judge_gpu(&read, Some(1));
        assert_eq!(verdict.status, BROKEN);
        assert_eq!(verdict.reason_code, "gpu.none");
        assert!(matches!(
            reading_of(&verdict, "message"),
            Some(Value::Text(t)) if t == "NVIDIA-SMI has failed"
        ));
    }

    #[test]
    fn meminfo_is_read_in_bytes_and_a_missing_available_stays_absent() {
        let info = parse_meminfo("MemTotal:  126950000 kB\nMemAvailable:  101400000 kB\n").unwrap();
        assert_eq!(info.total, 126_950_000 * 1024);
        assert_eq!(info.available, Some(101_400_000 * 1024));
        let info = parse_meminfo("MemTotal: 10 kB\n").unwrap();
        assert_eq!(info.available, None);
        assert!(parse_meminfo("nonsense").is_none());
    }

    #[test]
    fn interfaces_match_by_prefix_and_a_missing_one_names_what_is_there() {
        let net: BTreeSet<String> = ["lo", "eth0", "enp1s0f1np1"].map(String::from).into();
        let ib: BTreeSet<String> = ["rocep1s0f1"].map(String::from).into();
        let findings = judge_interfaces(
            &["enp1s0f1np1".to_string()],
            &["rocep1s0f1".to_string(), "mlx5_0".to_string()],
            Some(net),
            Some(ib),
        );
        // Names are judged sorted within each kind: the netdev, then the RoCE
        // devices `mlx5_0` (absent) and `rocep1s0f1` (present).
        assert_eq!(findings[0].reason_code, "interface.present");
        assert_eq!(findings[1].reason_code, "interface.missing");
        assert_eq!(findings[2].reason_code, "interface.present");
        assert_eq!(findings[1].status, BROKEN);
        assert!(matches!(
            reading_of(&findings[1], "where"),
            Some(Value::Text(t)) if t == "/sys/class/infiniband"
        ));
        // `roce` is a prefix of the device that exists.
        assert!(resolves(
            "rocep1",
            &["rocep1s0f1".to_string()].into_iter().collect()
        ));
    }

    #[test]
    fn a_node_with_no_roce_hardware_has_no_ib_devices_not_an_unreadable_list() {
        let root = fixture();
        fs::create_dir_all(root.path().join("sys/class/net/eth0")).unwrap();
        let host = Host::for_tests(root.path());
        assert_eq!(host.ib_devices().unwrap().len(), 0);
        assert_eq!(host.net_devices().unwrap().len(), 1);
        let empty = Host::for_tests(&root.path().join("missing"));
        assert!(empty.net_devices().is_none());
    }

    #[test]
    fn a_shredded_memory_pool_warns_and_a_healthy_one_does_not() {
        let policy = ShapePolicy {
            fragmented_below_percent: 50.0,
            min_free_bytes: 1 << 30,
            huge_block_bytes: 2 << 20,
        };
        // 4 KiB pages: 4 GiB free in order-0 blocks only.
        let shredded = Shape {
            page_size: 4096,
            blocks: vec![1 << 20],
            normal: vec![],
        };
        let verdict = judge_memory_shape(&shredded, policy);
        assert_eq!(verdict.reason_code, "memory_shape.fragmented");
        assert_eq!(verdict.status, WARN);
        // The same bytes as 2 MiB blocks (order 9).
        let mut blocks = vec![0; 10];
        blocks[9] = 2048;
        let healthy = Shape {
            page_size: 4096,
            blocks,
            normal: vec![],
        };
        let verdict = judge_memory_shape(&healthy, policy);
        assert_eq!(verdict.reason_code, "memory_shape.contiguous");
        assert!(matches!(
            reading_of(&verdict, "contiguous_percent"),
            Some(Value::Number(p)) if (*p - 100.0).abs() < f64::EPSILON
        ));
        // Too little free to say anything about its shape.
        let small = Shape {
            page_size: 4096,
            blocks: vec![1000],
            normal: vec![],
        };
        assert_eq!(judge_memory_shape(&small, policy).status, OK);
    }

    /// A node measured failing to start an engine: 17.7 GB free in zone Normal,
    /// one block of 1 MiB and nothing larger, while the DMA zone still held
    /// large blocks and the sum over zones looked healthy.
    /// Two NUMA nodes: one healthy, one with nothing but 4 KiB pages. Summed they
    /// look fine; the driver on the second node has nothing to build in.
    #[test]
    fn each_numa_node_is_judged_by_itself() {
        let policy = ShapePolicy {
            fragmented_below_percent: 50.0,
            min_free_bytes: 1 << 30,
            huge_block_bytes: 2 << 20,
        };
        let text = "Node 0, zone   Normal 0 0 0 0 0 0 0 0 0 0 0 0 0 4096\n\
                    Node 1, zone   Normal 400000 0 0 0 0 0 0 0 0 0 0 0 0 0\n";
        let shape = Shape {
            page_size: 4096,
            blocks: crate::executor::stats::buddy_blocks(text),
            normal: crate::executor::stats::buddy_zone_nodes(text, "Normal"),
        };
        let verdict = judge_memory_shape(&shape, policy);
        assert_eq!(verdict.reason_code, "memory_shape.no_unbroken_block");
    }

    #[test]
    fn a_zone_normal_with_no_unbroken_block_is_said_even_when_dma_has_large_ones() {
        let policy = ShapePolicy {
            fragmented_below_percent: 50.0,
            min_free_bytes: 1 << 30,
            huge_block_bytes: 2 << 20,
        };
        let text = "Node 0, zone      DMA 0 0 0 0 0 0 0 0 0 0 40\n\
                    Node 0, zone   Normal 76914 110422 122007 85562 48876 23079 11310 4580 1 0 0 0 0 0\n";
        let shape = Shape {
            page_size: 4096,
            blocks: crate::executor::stats::buddy_blocks(text),
            normal: crate::executor::stats::buddy_zone_nodes(text, "Normal"),
        };
        let verdict = judge_memory_shape(&shape, policy);
        assert_eq!(verdict.reason_code, "memory_shape.no_unbroken_block");
        assert_eq!(verdict.status, WARN);
        assert!(matches!(
            reading_of(&verdict, "no_unbroken_block"),
            Some(Value::Flag(true))
        ));
    }

    #[test]
    fn buddyinfo_is_read_from_the_fixture_tree() {
        let root = fixture();
        put(
            root.path(),
            "/proc/buddyinfo",
            "Node 0, zone   Normal  100 50 25 12 6 3 1 0 0 0 0\n",
        );
        let host = Host::for_tests(root.path());
        let shape = host.memory_shape().unwrap();
        assert_eq!(shape.page_size, 4096);
        assert_eq!(shape.blocks[0], 100);
        assert!(Host::for_tests(&root.path().join("none"))
            .memory_shape()
            .is_none());
    }

    #[test]
    fn disk_groups_by_mount_and_demands_headroom() {
        let root = fixture();
        put(
            root.path(),
            "/proc/self/mountinfo",
            "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 8:2 / /data rw - ext4 /dev/sdb1 rw\n",
        );
        fs::create_dir_all(root.path().join("var/lib/docker")).unwrap();
        fs::create_dir_all(root.path().join("data")).unwrap();
        let host = Host::for_tests(root.path());
        let paths = [
            WantedPath {
                path: "/var/lib/docker".into(),
                role: "image_store".into(),
                need_bytes: 1000,
            },
            WantedPath {
                path: "/data/hub".into(),
                role: "weights".into(),
                need_bytes: 2000,
            },
        ];
        let findings = judge_disk(&host, &paths, 1.25);
        assert_eq!(findings.len(), 2);
        assert_eq!(findings[0].subject, "/");
        assert_eq!(findings[1].subject, "/data");
        assert!(matches!(
            reading_of(&findings[1], "needed_bytes"),
            Some(Value::Integer(2500))
        ));
        // A path that does not exist yet is measured on the filesystem it
        // will be created on (the nearest ancestor), so it still answers.
        assert!(findings
            .iter()
            .all(|f| f.status == OK || f.status == BROKEN));
    }

    #[test]
    fn an_empty_root_or_an_unreadable_path_is_unmeasured_never_a_silent_pass() {
        let root = fixture();
        fs::create_dir_all(root.path().join("data")).unwrap();
        let host = Host::for_tests(root.path());
        let paths = [
            WantedPath {
                path: String::new(),
                role: "image_store".into(),
                need_bytes: 1000,
            },
            WantedPath {
                path: "/data/hub".into(),
                role: "weights".into(),
                need_bytes: 2000,
            },
        ];
        let findings = judge_disk(&host, &paths, 1.25);
        let unmeasured: Vec<_> = findings
            .iter()
            .filter(|f| f.reason_code == "disk.unmeasured")
            .collect();
        assert_eq!(unmeasured.len(), 1, "{findings:?}");
        assert_eq!(unmeasured[0].status, WARN);
        assert!(matches!(
            reading_of(unmeasured[0], "role"),
            Some(Value::Text(v)) if v == "image"
        ));
        // The path that could be read is still judged.
        assert!(findings.iter().any(|f| f.reason_code == "disk.fits"));
        // Nothing to write on an empty root is not a finding.
        let idle = [WantedPath {
            path: String::new(),
            role: "image_store".into(),
            need_bytes: 0,
        }];
        assert_eq!(
            judge_disk(&host, &idle, 1.25)[0].reason_code,
            "disk.nothing_to_write"
        );
    }

    #[test]
    fn a_tilde_path_with_no_home_is_unmeasured_never_the_root() {
        let root = fixture();
        let mut host = Host::for_tests(root.path());
        host.home = PathBuf::new();
        assert!(host.measure("~/.cache/huggingface/hub").is_none());
        let findings = judge_disk(
            &host,
            &[WantedPath {
                path: "~/.cache/huggingface/hub".into(),
                role: "weights".into(),
                need_bytes: 10,
            }],
            1.25,
        );
        assert_eq!(findings[0].reason_code, "disk.unmeasured");
    }

    #[test]
    fn the_passwd_entry_of_this_user_has_a_name_and_a_home() {
        let uid = unsafe { libc::geteuid() };
        let (name, home) = passwd_entry(uid).expect("this user has a passwd entry");
        assert!(!name.is_empty() && !home.is_empty());
        assert_eq!(user_name(uid), name);
        assert!(passwd_entry(u32::MAX - 7).is_none());
    }

    #[test]
    fn a_tilde_path_is_measured_in_this_nodes_own_home() {
        let root = fixture();
        put(
            root.path(),
            "/proc/self/mountinfo",
            "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 8:2 / /home/spark rw - ext4 /dev/sdb1 rw\n",
        );
        fs::create_dir_all(root.path().join("home/spark/.cache")).unwrap();
        let host = Host::for_tests(root.path());
        let paths = [WantedPath {
            path: "~/.cache/huggingface/hub".into(),
            role: "weights".into(),
            need_bytes: 10,
        }];
        let findings = judge_disk(&host, &paths, 1.25);
        // This node's home is its own mount, not the control plane's path.
        assert_eq!(findings[0].subject, "/home/spark");
    }

    #[test]
    fn a_node_that_cannot_be_measured_says_so_only_when_bytes_must_land() {
        let host = Host::for_tests(Path::new("/definitely/not/here"));
        let need = [WantedPath {
            path: "/x".into(),
            role: "weights".into(),
            need_bytes: 10,
        }];
        let findings = judge_disk(&host, &need, 1.25);
        assert_eq!(findings[0].reason_code, "disk.unmeasured");
        let none = [WantedPath {
            path: "/x".into(),
            role: "weights".into(),
            need_bytes: 0,
        }];
        let findings = judge_disk(&host, &none, 1.25);
        assert_eq!(findings[0].reason_code, "disk.nothing_to_write");
    }

    #[test]
    fn a_mount_is_the_longest_one_that_holds_the_path() {
        let info = "1 0 8:1 / / rw - ext4 a rw\n2 1 8:2 / /var/lib rw - ext4 b rw\n3 2 8:3 / /var/lib/my\\040disk rw - ext4 c rw\n";
        assert_eq!(mount_of(info, Path::new("/var/lib/docker")), "/var/lib");
        assert_eq!(
            mount_of(info, Path::new("/var/lib/my disk/x")),
            "/var/lib/my disk"
        );
        assert_eq!(mount_of(info, Path::new("/home")), "/");
    }

    #[test]
    fn a_program_is_on_the_path_only_when_it_is_executable() {
        use std::os::unix::fs::PermissionsExt;
        let root = fixture();
        put(root.path(), "/usr/bin/nvidia-container-runtime-hook", "");
        let host = Host::for_tests(root.path());
        assert!(!host.on_path("nvidia-container-runtime-hook"));
        let path = root.path().join("usr/bin/nvidia-container-runtime-hook");
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(host.on_path("nvidia-container-runtime-hook"));
        assert!(!host.on_path("nvidia-ctk"));
    }
}
