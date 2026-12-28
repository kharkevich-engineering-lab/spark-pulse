//! The doctor's node-local reads (#366).
//!
//! The doctor used to send this node shell text: `systemctl is-active`,
//! `df -Pk`, `sudo -n -l`, a `for` loop over `/sys/class/infiniband`, a `find ! -user
//! | head | wc`. Each is a reading the agent takes itself, from `/proc`, `/sys`,
//! `statvfs`, `getifaddrs`, or one direct `exec` with an argv — never a shell —
//! so the agent holds the catalogue and answers with typed readings, and the
//! control plane sends only *which* reads it wants and the few values they need.
//!
//! What is judged here is only what is true of the node alone and needs no
//! policy: whether the agent may run the sudoers drop-ins (the expected texts
//! come from this binary's own renderer, [`crate::render`], #359). What a low
//! disk, a fabric port at the wrong rate or a skew between nodes *means* stays
//! on the control plane, which holds the registry and the words.
//!
//! One check answers with one scalar finding (empty `subject`) and, where the
//! reading is a table, one finding per row (`subject` names the row). A read the
//! agent could not take is `unknown` with a `reason_code`, never a pass.

use std::fs;
use std::os::unix::fs::MetadataExt;
use std::process::Command;
use std::time::{Duration, Instant};

use super::host::{expand_home, first_line, statvfs, Host};
use super::{finding, flag, int, list, num, text, OK, UNKNOWN};
use crate::executor::bounded;
use crate::proto::{CheckFinding, Diagnose, Diagnosis, TuningRead};

/// How long the whole request may take. Every read is bounded by what is left
/// of it, so a slow one answers `unknown` and the rest of the report stands. The
/// control plane waits this long plus a margin (`diagnosis.py`'s `HUB_TIMEOUT`;
/// a test holds the two together).
pub const DEADLINE: Duration = Duration::from_secs(60);

/// The most one exec of a read may take before it is killed.
const EXEC_TIMEOUT: Duration = Duration::from_secs(15);

/// A whole `ping` is bounded by its own `-w 6`; this is only the backstop.
const PING_TIMEOUT: Duration = Duration::from_secs(10);

/// How many peers one request pings.
const MAX_PEERS: usize = 4;

/// How many foreign-owned entries are counted before the walk stops: a cache
/// with 17,980 is as broken as one with 20,000.
pub const FOREIGN_ENTRY_CAP: u64 = 10_000;

/// How long the ownership walk of one request may take.
const WALK_BUDGET: Duration = Duration::from_secs(45);

/// `systemctl show` reports 2**64-1 for a unit with no cgroup yet.
const UNSET_MEMORY: u64 = 1 << 63;

/// A directory the doctor may ask about: under the agent user's home as `~/…`,
/// with no `..` component. Anything else — an absolute path, another home, a
/// climb out of this one — is refused, the way `CleanCache` refuses it.
pub fn confined(dir: &str) -> bool {
    dir.strip_prefix("~/").is_some_and(|rest| {
        !rest.is_empty() && !rest.split('/').any(|part| part == ".." || part.is_empty())
    })
}

/// Where the agent keeps its identity when it runs as a system unit.
pub const SYSTEM_IDENTITY: &str = "/var/lib/spark-pulse/agent";

/// An absolute path with no `.`, `..` or empty component, and not `/`.
fn clean_absolute(path: &str) -> bool {
    let Some(rest) = path.strip_prefix('/') else {
        return false;
    };
    rest.split('/')
        .all(|p| !p.is_empty() && p != "." && p != "..")
}

/// A place the operating system owns, which no engine cache is: `/`, `/etc`,
/// `/usr`, `/bin`, `/sbin`, `/lib*`, `/boot`, `/proc`, `/sys`, `/dev`, `/run`
/// and `/var` — except the agent's own `/var/lib/spark-pulse`.
pub fn system_path(path: &str) -> bool {
    let rest = path.strip_prefix('/').unwrap_or(path);
    let first = rest.split('/').next().unwrap_or("");
    if first.is_empty() {
        return true;
    }
    if matches!(
        first,
        "etc" | "usr" | "bin" | "sbin" | "boot" | "proc" | "sys" | "dev" | "run"
    ) || first.starts_with("lib")
    {
        return true;
    }
    first == "var" && path != "/var/lib/spark-pulse" && !path.starts_with("/var/lib/spark-pulse/")
}

/// Whether this process may create entries in `dir` (write and search).
fn can_create_under(dir: &std::path::Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(path) = std::ffi::CString::new(dir.as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: `path` is a valid NUL-terminated string for the call.
    unsafe { libc::access(path.as_ptr(), libc::W_OK | libc::X_OK) == 0 }
}

/// Whether the agent will count an engine cache, or the reason it will not.
///
/// Under its home (`confined`) always. An absolute directory — an `HF_HOME` on
/// another disk, which a peer's agent has no way to know from its own
/// environment — when it is no system path and is itself a directory the agent
/// owns (not a link to one). Counting only reads, under the deadline, so that
/// is enough.
pub fn engine_bound(dir: &str, host: &Host, uid: u32) -> Result<(), &'static str> {
    if confined(dir) {
        return Ok(());
    }
    if !clean_absolute(dir) || system_path(dir) {
        return Err("refused_path");
    }
    match fs::symlink_metadata(host.at(dir)) {
        Ok(meta) if meta.is_dir() && meta.uid() == uid => Ok(()),
        // Not there is zero entries, as for a `~/` directory, and it is
        // measured where it would be made: at the nearest ancestor that
        // exists. That ancestor is followed through links (a mount point or a
        // link to one is a normal parent) and has to be a directory the agent
        // can create under, because that is who would make the cache.
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            let mut at = std::path::PathBuf::from(dir);
            while at.pop() && !at.as_os_str().is_empty() {
                let real = host.at(&at);
                match fs::metadata(&real) {
                    Ok(meta) if meta.is_dir() && can_create_under(&real) => return Ok(()),
                    Ok(_) => return Err("not_owned"),
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                    Err(_) => return Err("not_owned"),
                }
            }
            Err("not_owned")
        }
        _ => Err("not_owned"),
    }
}

/// A directory whose filesystem may stand for the identity store: under the
/// home, or the system unit's own directory.
pub fn identity_dir(dir: &str) -> bool {
    confined(dir) || dir == SYSTEM_IDENTITY
}

/// The tier of each read: `light` runs on every sweep, `full` on demand.
fn tier_of(check: &str) -> &'static str {
    match check {
        "agent_privilege" | "fabric_peers" | "gpu_xid" => "full",
        _ => "light",
    }
}

/// What one exec said.
#[derive(Debug, Clone, Default)]
pub struct Ran {
    /// The exit status; 127 when the program could not be started, -1 when it
    /// was killed at its timeout.
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
    /// The program does not exist (the exec itself failed with `NotFound`),
    /// which is not the same as it having run and failed.
    pub not_found: bool,
}

impl Ran {
    pub fn ok(&self) -> bool {
        self.code == 0 && !self.timed_out
    }
}

/// The few programs the reads exec, by argv. The real one runs them bounded; the
/// tests answer from a table.
pub trait Exec: Sync {
    fn run(&self, program: &str, args: &[&str], timeout: Duration) -> Ran;
}

pub struct RealExec;

impl Exec for RealExec {
    fn run(&self, program: &str, args: &[&str], timeout: Duration) -> Ran {
        let mut command = Command::new(program);
        command.args(args);
        match bounded::run(command, timeout) {
            Err(error) => Ran {
                code: 127,
                stderr: format!("{program}: {error}"),
                not_found: error.kind() == std::io::ErrorKind::NotFound,
                ..Ran::default()
            },
            Ok(output) if output.timed_out() => Ran {
                code: -1,
                stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
                stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
                timed_out: true,
                not_found: false,
            },
            Ok(output) => Ran {
                code: output.status.and_then(|s| s.code()).unwrap_or(-1),
                stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
                stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
                timed_out: false,
                not_found: false,
            },
        }
    }
}

/// An [`Exec`] that never runs past the request's deadline: each program gets
/// the least of its own timeout and what is left, and none starts once nothing
/// is.
struct Limited<'a> {
    inner: &'a dyn Exec,
    deadline: Instant,
}

impl Exec for Limited<'_> {
    fn run(&self, program: &str, args: &[&str], timeout: Duration) -> Ran {
        let left = self.deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Ran {
                code: -1,
                timed_out: true,
                ..Ran::default()
            };
        }
        self.inner.run(program, args, timeout.min(left))
    }
}

/// Who the agent is, as the node's own files say.
#[derive(Debug, Clone, Default)]
pub struct Identity {
    pub user: String,
    pub uid: u32,
    /// The effective gid, then the supplementary ones: what `id -G` prints.
    pub gids: Vec<u32>,
    /// The account's groups as the name service lists them (`getgrouplist`):
    /// what `id -G <user>` prints, primary first.
    pub account_gids: Vec<u32>,
    /// Whether the name service answered for the account: `false` is *unread*,
    /// never an empty list that reads as not being in any group.
    pub account_read: bool,
    /// Whether the names are resolved when a read asks (the real agent), under
    /// that request's deadline, rather than being held here already.
    pub live_names: bool,
    /// Whether launchd keeps this agent, rather than systemd.
    pub launchd: bool,
    /// A name for each gid above, as the name service gives it (`getgrgid_r`),
    /// so a group from LDAP or sssd is named and `/etc/group` is never parsed.
    pub group_names: std::collections::BTreeMap<u32, String>,
}

/// The name service's name for a group, or `None` for a gid it does not know.
#[allow(clippy::unnecessary_cast)] // gid_t is u32 on Linux and not everywhere
pub fn nss_group_name(gid: u32) -> Option<String> {
    let mut buffer = vec![0u8; 4096];
    loop {
        // SAFETY: `group` and `result` are valid for the call, and `buffer` is
        // handed over with its true length.
        let mut group: libc::group = unsafe { std::mem::zeroed() };
        let mut result: *mut libc::group = std::ptr::null_mut();
        let code = unsafe {
            libc::getgrgid_r(
                gid as libc::gid_t,
                &mut group,
                buffer.as_mut_ptr() as *mut libc::c_char,
                buffer.len(),
                &mut result,
            )
        };
        if code == libc::ERANGE && buffer.len() < (1 << 20) {
            buffer.resize(buffer.len() * 2, 0);
            continue;
        }
        if code != 0 || result.is_null() {
            return None;
        }
        // SAFETY: on success `gr_name` points at a NUL-terminated string inside
        // `buffer`, which is alive here.
        let name = unsafe { std::ffi::CStr::from_ptr(group.gr_name) };
        return Some(name.to_string_lossy().into_owned());
    }
}

#[cfg(target_os = "macos")]
type GroupSlot = libc::c_int;
#[cfg(not(target_os = "macos"))]
type GroupSlot = libc::gid_t;

/// The groups the name service says `user` belongs to, the primary one first:
/// `getgrouplist` over the account's primary gid from `getpwnam_r`.
#[allow(clippy::unnecessary_cast)] // gid_t and the slot type differ by platform
pub fn nss_account_gids(user: &str) -> Option<Vec<u32>> {
    let name = std::ffi::CString::new(user).ok()?;
    let mut buffer = vec![0u8; 4096];
    // SAFETY: as for `getgrgid_r` above.
    let mut passwd: libc::passwd = unsafe { std::mem::zeroed() };
    loop {
        let mut found: *mut libc::passwd = std::ptr::null_mut();
        let code = unsafe {
            libc::getpwnam_r(
                name.as_ptr(),
                &mut passwd,
                buffer.as_mut_ptr() as *mut libc::c_char,
                buffer.len(),
                &mut found,
            )
        };
        if code == libc::ERANGE && buffer.len() < (1 << 20) {
            buffer.resize(buffer.len() * 2, 0);
            continue;
        }
        if code != 0 || found.is_null() {
            return None;
        }
        break;
    }
    let primary = passwd.pw_gid as GroupSlot;
    let mut count: libc::c_int = 32;
    loop {
        let mut groups: Vec<GroupSlot> = vec![0; count as usize];
        let mut n = count;
        // SAFETY: `groups` holds `n` slots; the call writes at most that many
        // and says how many it needed in `n`.
        let got =
            unsafe { libc::getgrouplist(name.as_ptr(), primary, groups.as_mut_ptr(), &mut n) };
        if got >= 0 {
            groups.truncate(n.max(0) as usize);
            return Some(groups.into_iter().map(|g| g as u32).collect());
        }
        if n <= count {
            return None;
        }
        count = n;
    }
}

impl Identity {
    pub fn real(host: &Host) -> Self {
        // SAFETY: getegid has no preconditions; getgroups is called with a
        // buffer it is told the size of.
        let egid = unsafe { libc::getegid() };
        let mut gids = vec![egid as u32];
        let count = unsafe { libc::getgroups(0, std::ptr::null_mut()) };
        if count > 0 {
            let mut buffer = vec![0 as libc::gid_t; count as usize];
            let got = unsafe { libc::getgroups(count, buffer.as_mut_ptr()) };
            if got > 0 {
                for gid in &buffer[..got as usize] {
                    if !gids.contains(gid) {
                        gids.push(*gid);
                    }
                }
            }
        }
        Self {
            user: host.user.clone(),
            uid: host.uid,
            gids,
            account_gids: Vec::new(),
            account_read: false,
            live_names: true,
            launchd: cfg!(target_os = "macos"),
            group_names: Default::default(),
        }
    }
}

/// Where the interface addresses come from: `getifaddrs` for real, a table in
/// the tests.
pub trait Addresses: Sync {
    fn cidrs(&self, netdev: &str) -> Vec<String>;
}

pub struct RealAddresses;

impl Addresses for RealAddresses {
    fn cidrs(&self, netdev: &str) -> Vec<String> {
        crate::facts::ipv4_cidrs(netdev)
    }
}

/// Everything a read needs besides the request.
pub struct Env<'a> {
    pub host: &'a Host,
    pub exec: &'a dyn Exec,
    pub identity: &'a Identity,
    pub addresses: &'a dyn Addresses,
}

/// Answer a `Diagnose` request within [`DEADLINE`].
pub fn run(req: &Diagnose, env: &Env) -> Diagnosis {
    run_within(req, env, DEADLINE)
}

/// Answer a `Diagnose` request within `budget`.
///
/// The reads are independent, so they run side by side; each exec is clamped to
/// what is left of the budget, so nothing outlives it by more than a moment and
/// a read that did not finish answers `unknown`/`deadline` while the others
/// stand. The clock is read first, at receipt, and answered beside how long the
/// whole request then took (`handled_ms`), so the control plane can place the
/// reading on its own clock at the midpoint of the network legs.
pub fn run_within(req: &Diagnose, env: &Env, budget: Duration) -> Diagnosis {
    let received = Instant::now();
    let deadline = received + budget;
    let checks: Vec<&String> = req
        .checks
        .iter()
        .filter(|c| !(req.tier == "light" && tier_of(c) == "full"))
        .collect();
    let clock_reading = checks.iter().any(|c| c.as_str() == "clock").then(clock);
    let limited = Limited {
        inner: env.exec,
        deadline,
    };
    let env = Env {
        host: env.host,
        exec: &limited,
        identity: env.identity,
        addresses: env.addresses,
    };
    let mut answers: Vec<Vec<CheckFinding>> = std::thread::scope(|scope| {
        let env = &env;
        let clock_reading = &clock_reading;
        let handles: Vec<_> = checks
            .iter()
            .map(|check| {
                scope.spawn(move || match check.as_str() {
                    "clock" => clock_reading.clone().into_iter().collect(),
                    other => answer(other, req, env, deadline),
                })
            })
            .collect();
        handles
            .into_iter()
            .zip(&checks)
            .map(|(handle, check)| {
                handle
                    .join()
                    .unwrap_or_else(|_| vec![unreadable(check, "unreadable")])
            })
            .collect()
    });
    let past = Instant::now() >= deadline;
    let handled = received.elapsed().as_millis() as i64;
    for finding in answers.iter_mut().flatten() {
        if past && finding.status == UNKNOWN && finding.reason_code == "timeout" {
            finding.reason_code = "deadline".to_string();
        }
        if finding.check == "clock" {
            finding
                .readings
                .push(int("handled_ms", handled.max(0) as u64));
        }
    }
    Diagnosis {
        findings: answers.into_iter().flatten().collect(),
    }
}

fn answer(check: &str, req: &Diagnose, env: &Env, deadline: Instant) -> Vec<CheckFinding> {
    match check {
        "unit" => vec![unit(env, &req.unit)],
        "linger" => vec![linger(env, &req.unit)],
        "agent_identity" => vec![agent_identity(env, deadline)],
        "docker_socket" => vec![docker_socket(env, deadline)],
        "agent_disk" => vec![agent_disk(env, &req.identity_dirs)],
        "agent_privilege" => vec![agent_privilege(env)],
        "fabric" => fabric(env),
        "fabric_counters" => vec![fabric_counters(env, &req.counters)],
        "versions" => vec![versions(env)],
        "gpu" => vec![gpu(env)],
        "gpu_xid" => vec![gpu_xid(env)],
        "time_sync" => vec![time_sync(env)],
        "storage" => storage(env, &req.model_dir),
        "swap" => vec![swap(
            env,
            req.tier == "full" && !req.swap_baseline,
            deadline,
        )],
        "nvme" => nvme(env),
        "kernel" => vec![kernel(env)],
        "mac" => vec![mac(env)],
        "fabric_peers" => fabric_peers(env, &req.peers),
        "engine_caches" => engine_caches(env, &req.cache_dirs, deadline),
        "tunings" => tunings(env, &req.tunings),
        other => vec![finding(
            other,
            "doctor",
            UNKNOWN,
            "unknown_check",
            "",
            vec![],
        )],
    }
}

/// How long `agent_identity` waits for the name service; unanswered, the
/// account's groups are reported unread.
const IDENTITY_NSS_BOUND: Duration = Duration::from_secs(2);

/// Who the agent is: the user the engine caches are given back to, and the
/// groups it is in and its account has (a group repair confirms itself from
/// these, without the `docker version` and journal a full `docker_socket` read
/// takes). Cheap, so a repair asks it instead of walking the caches.
fn agent_identity(env: &Env, deadline: Instant) -> CheckFinding {
    if env.identity.user.is_empty() {
        return unreadable("agent_identity", "unmeasured");
    }
    // The name service gets a short bound of its own: a repair asks this to
    // confirm itself, and a hung sssd must not hold it for the whole request.
    let bound = deadline.min(Instant::now() + IDENTITY_NSS_BOUND);
    let (groups, account, account_read) = group_names(env, bound);
    read_ok(
        "agent_identity",
        vec![
            text("user", env.identity.user.clone()),
            int("uid", u64::from(env.identity.uid)),
            list("groups", &groups),
            list("account_groups", &account),
            flag("account_groups_read", account_read),
        ],
    )
}

fn read_ok(check: &str, readings: Vec<crate::proto::Reading>) -> CheckFinding {
    finding(check, "doctor", OK, "read", "", readings)
}

fn unreadable(check: &str, reason: &str) -> CheckFinding {
    finding(check, "doctor", UNKNOWN, reason, "", vec![])
}

fn first(text: &str) -> String {
    text.trim().lines().next().unwrap_or("").trim().to_string()
}

fn systemctl(env: &Env, args: &[&str]) -> Ran {
    env.exec.run("systemctl", args, EXEC_TIMEOUT)
}

/// The five unit types the doctor reads (`diagnosis.UNIT_SUFFIXES`, the same
/// list on the control plane).
pub const UNIT_SUFFIXES: [&str; 5] = [".service", ".socket", ".timer", ".target", ".path"];

/// Whether `name` may be handed to `systemctl` as a unit: the characters a unit
/// name has, one of the five suffixes the doctor reads, and no leading `-` that
/// a command line would take for an option.
pub fn valid_unit(name: &str) -> bool {
    if name.starts_with('-') {
        return false;
    }
    let Some(stem) = UNIT_SUFFIXES
        .iter()
        .find_map(|suffix| name.strip_suffix(suffix))
    else {
        return false;
    };
    !stem.is_empty()
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "@._:-".contains(c))
}

/// `systemctl <verb…> -- <unit>`: the `--` keeps a unit from ever being an option.
fn systemctl_unit(env: &Env, verb: &[&str], unit: &str) -> Ran {
    let mut args: Vec<&str> = verb.to_vec();
    args.push("--");
    args.push(unit);
    systemctl(env, &args)
}

// -- unit and linger -----------------------------------------------------------

/// The kernel's own word on a Mac's memory: the pressure level and the percent
/// it counts as available.
#[cfg(target_os = "macos")]
fn mac_memory() -> (Option<u32>, Option<u32>) {
    (
        crate::macos::pressure_level(),
        crate::macos::available_percent(),
    )
}
#[cfg(not(target_os = "macos"))]
fn mac_memory() -> (Option<u32>, Option<u32>) {
    (None, None)
}

/// The idle minutes after which this Mac sleeps on mains power, 0 for never:
/// `sleep` under `AC Power:` in what `pmset -g custom` prints. `pmset -g` alone
/// answers for the power it is on now, which on battery is not what a node that
/// serves is judged by, nor what the repair sets. Pure.
fn sleep_minutes(settings: &str) -> Option<u64> {
    let mut on_mains = false;
    for line in settings.lines() {
        if !line.starts_with(char::is_whitespace) {
            on_mains = line.trim_end() == "AC Power:";
            continue;
        }
        let mut words = line.split_whitespace();
        if on_mains && words.next() == Some("sleep") {
            return words.next()?.parse().ok();
        }
    }
    None
}

/// Whether the boot job starts this user's agent: the file is one per Mac, and
/// another account's says nothing about this one's.
fn starts_for(job: &str, user: &str) -> bool {
    crate::render::plist_text("a user name", user)
        .is_ok_and(|user| job.contains(&format!("<string>{user}</string>")))
}

/// Whether macOS logs `user` in after a boot: it names them, and holds the
/// password it needs to. Anybody can see that file; its content is root's.
fn logs_in_by_itself(env: &Env, user: &str) -> bool {
    const LOGIN_WINDOW: &str = "/Library/Preferences/com.apple.loginwindow";
    let named = env.exec.run(
        "defaults",
        &["read", LOGIN_WINDOW, "autoLoginUser"],
        EXEC_TIMEOUT,
    );
    named.ok()
        && named.stdout.trim() == user
        && env.host.at("/etc/kcpassword").symlink_metadata().is_ok()
}

/// What only a Mac has. A value that could not be read is left out.
fn mac(env: &Env) -> CheckFinding {
    let (level, available) = mac_memory();
    let settings = env.exec.run("pmset", &["-g", "custom"], EXEC_TIMEOUT);
    let minutes = settings
        .ok()
        .then(|| sleep_minutes(&settings.stdout))
        .flatten();
    let mut readings: Vec<_> = [
        ("pressure_level", level.map(u64::from)),
        ("available_percent", available.map(u64::from)),
        ("sleep_minutes", minutes),
    ]
    .into_iter()
    .filter_map(|(name, value)| value.map(|value| int(name, value)))
    .collect();
    if readings.is_empty() {
        return unreadable("mac", "unmeasured");
    }
    let user = env.identity.user.as_str();
    let job = std::fs::read_to_string(env.host.at(crate::render::BOOT_JOB));
    readings.push(flag(
        "boot_job",
        job.is_ok_and(|job| starts_for(&job, user)),
    ));
    readings.push(flag("auto_login", logs_in_by_itself(env, user)));
    read_ok("mac", readings)
}

/// A Mac's agent under launchd: whether its job is loaded and running.
fn launchd_job(env: &Env, uid: u32) -> CheckFinding {
    let label = crate::render::LAUNCHD_LABEL;
    let printed = env.exec.run(
        "launchctl",
        &["print", &format!("user/{uid}/{label}")],
        EXEC_TIMEOUT,
    );
    if printed.timed_out {
        return unreadable("unit", "timeout");
    }
    let running = printed.ok()
        && printed
            .stdout
            .lines()
            .any(|line| line.trim() == "state = running");
    read_ok(
        "unit",
        vec![text("launchd_job", label), flag("launchd_running", running)],
    )
}

/// The agent's own unit under both managers: ``active`` and ``enabled`` for the
/// user's and for the system's. Which scope it lives in is not known here.
fn unit(env: &Env, unit: &str) -> CheckFinding {
    if !valid_unit(unit) {
        return unreadable("unit", "invalid_unit");
    }
    if env.identity.launchd {
        return launchd_job(env, env.identity.uid);
    }
    let user_active = systemctl_unit(env, &["--user", "is-active"], unit);
    let user_enabled = systemctl_unit(env, &["--user", "is-enabled"], unit);
    let system_active = systemctl_unit(env, &["is-active"], unit);
    let system_enabled = systemctl_unit(env, &["is-enabled"], unit);
    if [&user_active, &user_enabled, &system_active, &system_enabled]
        .iter()
        .any(|r| r.timed_out)
    {
        return unreadable("unit", "timeout");
    }
    read_ok(
        "unit",
        vec![
            text("user_active", first(&user_active.stdout)),
            text("user_enabled", first(&user_enabled.stdout)),
            flag("user_enabled_ok", user_enabled.ok()),
            text("system_active", first(&system_active.stdout)),
            text("system_enabled", first(&system_enabled.stdout)),
            flag("system_enabled_ok", system_enabled.ok()),
        ],
    )
}

fn linger(env: &Env, unit: &str) -> CheckFinding {
    if !valid_unit(unit) {
        return unreadable("linger", "invalid_unit");
    }
    let user_active = systemctl_unit(env, &["--user", "is-active"], unit);
    let system_active = systemctl_unit(env, &["is-active"], unit);
    let user = env.identity.user.clone();
    let linger = if user.is_empty() {
        Ran {
            code: 1,
            stderr: "the agent's user is unknown".to_string(),
            ..Ran::default()
        }
    } else {
        env.exec.run(
            "loginctl",
            &["show-user", &user, "-p", "Linger"],
            EXEC_TIMEOUT,
        )
    };
    if user_active.timed_out || system_active.timed_out || linger.timed_out {
        return unreadable("linger", "timeout");
    }
    let value = linger
        .stdout
        .trim()
        .split_once('=')
        .map(|(_, v)| v.trim().to_string())
        .unwrap_or_default();
    read_ok(
        "linger",
        vec![
            text("user_active", first(&user_active.stdout)),
            text("system_active", first(&system_active.stdout)),
            text("user", user),
            text("linger", value),
            flag("linger_ok", linger.ok()),
            text(
                "linger_message",
                first_line(if linger.stderr.trim().is_empty() {
                    &linger.stdout
                } else {
                    &linger.stderr
                }),
            ),
        ],
    )
}

// -- docker --------------------------------------------------------------------

fn docker_socket(env: &Env, deadline: Instant) -> CheckFinding {
    let version = env.exec.run(
        "docker",
        &["version", "--format", "{{.Server.Version}}"],
        EXEC_TIMEOUT,
    );
    if version.timed_out {
        return unreadable("docker_socket", "timeout");
    }
    let version_ok = version.ok() && !version.stdout.trim().is_empty();
    let problem = if version.stderr.trim().is_empty() {
        version.stdout.trim().to_string()
    } else {
        version.stderr.trim().to_string()
    };
    let state = systemctl_unit(env, &["is-active"], "docker");
    let unit_state = {
        let said = first(&state.stdout);
        if said.is_empty() {
            let err = first(&state.stderr);
            if err.is_empty() {
                "unknown".to_string()
            } else {
                err
            }
        } else {
            said
        }
    };
    // The journal is only worth reading when the daemon is not answering.
    let daemon_down = problem
        .to_ascii_lowercase()
        .contains("cannot connect to the docker daemon");
    let (journal_ok, journal, journal_problem) = if !version_ok && daemon_down {
        let ran = env.exec.run(
            "journalctl",
            &["-u", "docker", "--no-pager", "-n", "20"],
            EXEC_TIMEOUT,
        );
        let problem = if ran.stderr.trim().is_empty() {
            ran.stdout.trim().to_string()
        } else {
            ran.stderr.trim().to_string()
        };
        (ran.ok(), ran.stdout.trim().to_string(), problem)
    } else {
        (false, String::new(), String::new())
    };
    let (groups, account, account_read) = group_names(env, deadline);
    read_ok(
        "docker_socket",
        vec![
            flag("version_ok", version_ok),
            text("version", first(&version.stdout)),
            text("problem", problem),
            text("unit_state", unit_state),
            flag("journal_ok", journal_ok),
            text("journal", journal),
            text("journal_problem", journal_problem),
            text("user", env.identity.user.clone()),
            list("groups", &groups),
            list("account_groups", &account),
            flag("account_groups_read", account_read),
        ],
    )
}

/// `(the running process's group names, the account's group names, whether the
/// account's were read)`: what `id -nG` and `id -nG <user>` print. The two
/// differ after a `usermod -aG` that the running manager has not picked up.
///
/// The name service can hang (sssd, LDAP), so a real agent resolves the names
/// here, on a thread this read waits for only until the request's deadline; a
/// resolution that did not finish is *unread*, never an empty list.
fn group_names(env: &Env, deadline: Instant) -> (Vec<String>, Vec<String>, bool) {
    let identity = env.identity;
    let (gids, account_gids, names, read) = if identity.live_names {
        let user = identity.user.clone();
        let gids = identity.gids.clone();
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let account = nss_account_gids(&user);
            let read = account.is_some();
            let account = account.unwrap_or_default();
            let names: std::collections::BTreeMap<u32, String> = gids
                .iter()
                .chain(&account)
                .filter_map(|gid| nss_group_name(*gid).map(|name| (*gid, name)))
                .collect();
            let _ = tx.send((account, names, read));
        });
        match rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
            Ok((account, names, read)) => (identity.gids.clone(), account, names, read),
            Err(_) => return (Vec::new(), Vec::new(), false),
        }
    } else {
        (
            identity.gids.clone(),
            identity.account_gids.clone(),
            identity.group_names.clone(),
            identity.account_read,
        )
    };
    let name_of = |gid: &u32| names.get(gid).cloned();
    (
        gids.iter().filter_map(name_of).collect(),
        account_gids.iter().filter_map(name_of).collect(),
        read,
    )
}

// -- disk and clock ------------------------------------------------------------

/// Free bytes where the agent keeps its identity: the first of the directories
/// that exists, else `$HOME`.
fn agent_disk(env: &Env, dirs: &[String]) -> CheckFinding {
    if env.host.home.as_os_str().is_empty() {
        return unreadable("agent_disk", "no_home");
    }
    let home = env.host.home.clone();
    let refused: Vec<String> = dirs.iter().filter(|d| !identity_dir(d)).cloned().collect();
    for dir in dirs
        .iter()
        .filter(|d| identity_dir(d))
        .map(String::as_str)
        .chain(std::iter::once("~"))
    {
        let expanded = expand_home(dir, &home);
        let expanded = if expanded == "~" {
            home.to_string_lossy().into_owned()
        } else {
            expanded
        };
        if expanded.is_empty() || !env.host.at(&expanded).exists() {
            continue;
        }
        if let Some((_, available)) = statvfs(&env.host.at(&expanded)) {
            return read_ok(
                "agent_disk",
                vec![
                    int("free_bytes", available),
                    text("path", expanded),
                    list("refused", &refused),
                ],
            );
        }
    }
    unreadable(
        "agent_disk",
        if refused.is_empty() {
            "unmeasured"
        } else {
            "refused_path"
        },
    )
}

fn clock() -> CheckFinding {
    match std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) {
        Ok(now) => read_ok(
            "clock",
            vec![
                int("epoch_seconds", now.as_secs()),
                int("epoch_ms", now.as_millis() as u64),
            ],
        ),
        Err(_) => unreadable("clock", "before_epoch"),
    }
}

// -- sudo ----------------------------------------------------------------------

/// What `sudo -n -l` says the agent may run without a password, compared with
/// the drop-ins this binary renders. Blocked sudo, root and `NOPASSWD: ALL` are
/// facts of the node; which drop-in is *served by the helper instead*, and what
/// is lost without one, is the control plane's to say.
fn agent_privilege(env: &Env) -> CheckFinding {
    let ran = env.exec.run("sudo", &["-n", "-l"], EXEC_TIMEOUT);
    if ran.timed_out {
        return unreadable("agent_privilege", "timeout");
    }
    let said = format!("{}\n{}", ran.stdout, ran.stderr);
    let lower = said.to_ascii_lowercase();
    let is_root = said.lines().any(|l| l.starts_with("User root may run"))
        && said
            .lines()
            .any(|l| l.trim_end().ends_with(" ALL") && l.contains(')'));
    let blocked = ["no new privileges", "must be owned by uid 0"]
        .iter()
        .any(|m| lower.contains(m));
    let listed = listed_commands(&said);
    let all = listed.iter().any(|c| c == "ALL");
    let mut missing = Vec::new();
    let mut outdated = Vec::new();
    let mut unsupported = Vec::new();
    let mut undetermined = Vec::new();
    // Unsupported, and the wide rules an older release wrote are still listed:
    // they keep working, and stay until a person removes them.
    let mut wide = Vec::new();
    let mut expected_kinds = Vec::new();
    // What this machine's sudo can pin decides what the drop-ins are written as.
    // The installer asks the same way (`render::detect_sudo`).
    let support = crate::render::detect_sudo(&|program, args| {
        let ran = env.exec.run(program, args, EXEC_TIMEOUT);
        (ran.code == 0 && !ran.timed_out).then_some(ran.stdout)
    });
    for (kind, _) in crate::render::DROPINS {
        expected_kinds.push(kind.to_string());
        let text = match crate::render::sudoers_for(kind, "agent", support) {
            Ok(text) => text,
            Err(error) if error.downcast_ref::<crate::render::NotWritable>().is_some() => {
                // Not missing: no write would fix it. Either this sudo cannot
                // read the rule, or it could not be asked, and then the node
                // is not judged at all.
                if support == crate::render::SudoSupport::Unknown {
                    undetermined.push(kind.to_string());
                } else {
                    unsupported.push(kind.to_string());
                    let legacy = crate::render::legacy_commands(kind);
                    if !legacy.is_empty() && legacy.iter().all(|c| listed.contains(c)) {
                        wide.push(kind.to_string());
                    }
                }
                continue;
            }
            Err(_) => continue,
        };
        let commands = expected_commands(&text);
        if !commands.iter().all(|c| listed.contains(c)) {
            missing.push(kind.to_string());
            // Missing, but what an older release wrote is there: out of date.
            let legacy = crate::render::legacy_commands(kind);
            if !legacy.is_empty() && legacy.iter().all(|c| listed.contains(c)) {
                outdated.push(kind.to_string());
            }
        }
    }
    let sudo_rs = support == crate::render::SudoSupport::SudoRs;
    read_ok(
        "agent_privilege",
        vec![
            flag("is_root", is_root),
            flag("blocked", blocked),
            flag("all", all),
            list("missing", &missing),
            list("outdated", &outdated),
            list("unsupported", &unsupported),
            list("undetermined", &undetermined),
            list("wide", &wide),
            flag("sudo_rs", sudo_rs),
            list("dropins", &expected_kinds),
        ],
    )
}

/// The commands of one `NOPASSWD:` list. sudo separates them with a comma and a
/// space (or a line end), and a comma inside an argument — `/bin/x a,b` — has
/// neither, so it stays inside its command. The expected texts and the listing
/// are split by this one rule.
fn split_commands(spec: &str) -> Vec<String> {
    let mut commands = Vec::new();
    let mut current = String::new();
    let mut chars = spec.chars().peekable();
    while let Some(c) = chars.next() {
        // sudo -l prints a sudoers escape as written: `vm.x\=0` for the `vm.x=0`
        // a drop-in grants. Read the escaped character as itself, so a listing
        // and a rendered drop-in compare equal; an escaped comma never splits.
        let escaped = chars
            .peek()
            .is_some_and(|n| matches!(*n, ',' | ':' | '=' | '\\'));
        if c == '\\' && escaped {
            current.push(chars.next().unwrap_or(c));
        } else if c == ',' && chars.peek().is_none_or(|n| n.is_whitespace()) {
            commands.push(std::mem::take(&mut current));
        } else {
            current.push(c);
        }
    }
    commands.push(current);
    commands
        .iter()
        .map(|c| c.split_whitespace().collect::<Vec<_>>().join(" "))
        .filter(|c| !c.is_empty())
        .collect()
}

/// The literal commands a rendered drop-in grants.
pub fn expected_commands(rendered: &str) -> Vec<String> {
    let mut commands = Vec::new();
    for line in rendered.lines() {
        if line.trim_start().starts_with('#') {
            continue;
        }
        if let Some((_, spec)) = line.split_once("NOPASSWD:") {
            commands.extend(split_commands(spec));
        }
    }
    commands
}

/// Every command a `sudo -l` listing grants without a password. sudo wraps a
/// long list onto indented continuation lines, usually after a comma: an entry
/// starts at a `(runas)` and runs until the next.
pub fn listed_commands(listing: &str) -> Vec<String> {
    let mut entries: Vec<String> = Vec::new();
    for line in listing.lines() {
        let starts_entry = line.trim_start().starts_with('(')
            && line.starts_with(char::is_whitespace)
            && line.contains(')');
        if starts_entry || entries.is_empty() || !line.starts_with(' ') {
            entries.push(line.trim().to_string());
        } else if let Some(last) = entries.last_mut() {
            last.push(' ');
            last.push_str(line.trim());
        }
    }
    let mut listed = Vec::new();
    for entry in entries {
        if let Some((_, spec)) = entry.split_once("NOPASSWD:") {
            listed.extend(split_commands(spec));
        }
    }
    listed
}

// -- fabric --------------------------------------------------------------------

const IB_ROOT: &str = "/sys/class/infiniband";

fn read_trim(host: &Host, path: &str) -> String {
    host.read(path)
        .map(|t| t.trim().to_string())
        .unwrap_or_default()
}

/// One finding per RDMA device: its port's state and rate, its netdev, that
/// netdev's operstate and MTU, and every IPv4 address it holds. A node with no
/// RDMA device answers the scalar alone.
/// The netdev behind an RDMA device. A device with several names under
/// `device/net` is read the same way every time: the first, sorted.
fn netdev_of(host: &Host, device: &str) -> String {
    let mut names: Vec<String> = fs::read_dir(host.at(format!("{IB_ROOT}/{device}/device/net")))
        .map(|d| {
            d.flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    names.sort();
    names.into_iter().next().unwrap_or_default()
}

fn fabric(env: &Env) -> Vec<CheckFinding> {
    let mut findings = vec![read_ok("fabric", vec![])];
    let mut devices: Vec<String> = fs::read_dir(env.host.at(IB_ROOT))
        .map(|d| {
            d.flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    devices.sort();
    for device in devices {
        let base = format!("{IB_ROOT}/{device}");
        let netdev = netdev_of(env.host, &device);
        let mut readings = vec![
            text(
                "state",
                read_trim(env.host, &format!("{base}/ports/1/state")),
            ),
            text("rate", read_trim(env.host, &format!("{base}/ports/1/rate"))),
            text("netdev", netdev.clone()),
        ];
        if !netdev.is_empty() {
            readings.push(text(
                "operstate",
                read_trim(env.host, &format!("/sys/class/net/{netdev}/operstate")),
            ));
            if let Ok(mtu) =
                read_trim(env.host, &format!("/sys/class/net/{netdev}/mtu")).parse::<i64>()
            {
                readings.push(int("mtu", mtu));
            }
            readings.push(list("cidrs", &env.addresses.cidrs(&netdev)));
        } else {
            readings.push(text("operstate", ""));
            readings.push(list::<String>("cidrs", &[]));
        }
        findings.push(finding("fabric", "port", OK, "read", &device, readings));
    }
    findings
}

/// Whether a counter name is a plain `counters/<name>` or `hw_counters/<name>`.
fn plain_counter(name: &str) -> bool {
    let Some((dir, leaf)) = name.split_once('/') else {
        return false;
    };
    (dir == "counters" || dir == "hw_counters")
        && !leaf.is_empty()
        && leaf.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// `<device>/<port>/<dir>/<name>` for every named counter of every port.
fn fabric_counters(env: &Env, wanted: &[String]) -> CheckFinding {
    let mut readings = Vec::new();
    let mut devices: Vec<String> = fs::read_dir(env.host.at(IB_ROOT))
        .map(|d| {
            d.flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    devices.sort();
    for device in devices {
        let mut ports: Vec<String> = fs::read_dir(env.host.at(format!("{IB_ROOT}/{device}/ports")))
            .map(|d| {
                d.flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .filter(|n| n.chars().all(|c| c.is_ascii_digit()))
                    .collect()
            })
            .unwrap_or_default();
        ports.sort();
        for port in ports {
            for counter in wanted.iter().filter(|c| plain_counter(c)) {
                let path = format!("{IB_ROOT}/{device}/ports/{port}/{counter}");
                if let Ok(value) = read_trim(env.host, &path).parse::<u64>() {
                    readings.push(num(&format!("{device}/{port}/{counter}"), value as f64));
                }
            }
        }
    }
    read_ok("fabric_counters", readings)
}

/// Three unfragmentable 9000-byte echoes to each peer: 8972 payload bytes plus
/// headers is a 9000 frame, and `-M do` forbids splitting it, so a path that
/// cannot carry it fails. `ping` exits 0 when any reply came back and 1 when
/// every one was lost; any other exit is the tool failing.
fn fabric_peers(env: &Env, peers: &[String]) -> Vec<CheckFinding> {
    let valid: Vec<&String> = peers
        .iter()
        .take(MAX_PEERS)
        .filter(|p| p.parse::<std::net::Ipv4Addr>().is_ok())
        .collect();
    // Each ping is bounded by its own `-w 6`; side by side, the slowest is the
    // whole read rather than the sum.
    let rows: Vec<CheckFinding> = std::thread::scope(|scope| {
        let handles: Vec<_> = valid
            .iter()
            .map(|peer| scope.spawn(move || ping(env, peer)))
            .collect();
        handles
            .into_iter()
            .zip(&valid)
            .map(|(handle, peer)| {
                handle.join().unwrap_or_else(|_| {
                    finding("fabric_peers", "peer", UNKNOWN, "unreadable", peer, vec![])
                })
            })
            .collect()
    });
    let mut findings = vec![read_ok("fabric_peers", vec![])];
    findings.extend(rows);
    findings
}

fn ping(env: &Env, peer: &str) -> CheckFinding {
    let ran = env.exec.run(
        "ping",
        &[
            "-c", "3", "-W", "2", "-w", "6", "-M", "do", "-s", "8972", peer,
        ],
        PING_TIMEOUT,
    );
    if ran.timed_out {
        return finding("fabric_peers", "peer", UNKNOWN, "timeout", peer, vec![]);
    }
    let message = first_line(if ran.stderr.trim().is_empty() {
        &ran.stdout
    } else {
        &ran.stderr
    });
    finding(
        "fabric_peers",
        "peer",
        OK,
        "read",
        peer,
        vec![int("code", ran.code), text("message", message)],
    )
}

// -- versions ------------------------------------------------------------------

fn versions(env: &Env) -> CheckFinding {
    let kernel = read_trim(env.host, "/proc/sys/kernel/osrelease");
    let driver = {
        let ran = env.exec.run(
            "nvidia-smi",
            &["--query-gpu=driver_version", "--format=csv,noheader"],
            EXEC_TIMEOUT,
        );
        if ran.ok() {
            first(&ran.stdout)
        } else {
            String::new()
        }
    };
    let firmware = {
        let mut devices: Vec<String> = fs::read_dir(env.host.at(IB_ROOT))
            .map(|d| {
                d.flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .collect()
            })
            .unwrap_or_default();
        devices.sort();
        let netdev = devices
            .iter()
            .map(|device| netdev_of(env.host, device))
            .find(|netdev| !netdev.is_empty())
            .unwrap_or_default();
        if netdev.is_empty() {
            String::new()
        } else {
            let ran = env.exec.run("ethtool", &["-i", &netdev], EXEC_TIMEOUT);
            ran.stdout
                .lines()
                .find_map(|l| l.strip_prefix("firmware-version: "))
                .map(|v| v.trim().to_string())
                .unwrap_or_default()
        }
    };
    let runtime = {
        let ran = env.exec.run(
            "docker",
            &["version", "--format", "{{.Server.Version}}"],
            EXEC_TIMEOUT,
        );
        if ran.ok() {
            first(&ran.stdout)
        } else {
            String::new()
        }
    };
    read_ok(
        "versions",
        vec![
            text("kernel", kernel),
            text("driver", driver),
            text("firmware", firmware),
            text("runtime", runtime),
        ],
    )
}

// -- the kernel (#267) ---------------------------------------------------------

/// The file the helper's `SetKernelCmdlineSnippet` writes for `kho-off`. Read
/// here (it is world-readable) so "applied, pending reboot" is the file set
/// against `/proc/cmdline`, never a guess.
pub const KHO_SNIPPET: &str = "/etc/default/grub.d/99-zz-kho-off.cfg";

/// One `Name:   123 kB` line of `/proc/meminfo`, in kB.
fn meminfo_kb(meminfo: &str, key: &str) -> Option<u64> {
    meminfo.lines().find_map(|line| {
        let (name, rest) = line.split_once(':')?;
        if name != key {
            return None;
        }
        rest.split_whitespace().next()?.parse::<u64>().ok()
    })
}

/// What the doctor needs to name a kernel's known problems: the release and
/// version line, the machine's architecture, the CMA pool as `/proc/meminfo`
/// reports it (absent on a kernel without one, which is *not reported*, never
/// zero), the command line as words, the uptime, and the KHO snippet file. A
/// file that could not be read leaves its readings out and its flag false.
fn kernel(env: &Env) -> CheckFinding {
    let release = read_trim(env.host, "/proc/sys/kernel/osrelease");
    let version = first(&env.host.read("/proc/version").unwrap_or_default());
    let meminfo = env.host.read("/proc/meminfo");
    let cmdline = env.host.read("/proc/cmdline");
    let snippet = env.host.read(KHO_SNIPPET);
    let mut readings = vec![
        text("release", release),
        text("version", version),
        text("arch", std::env::consts::ARCH),
        flag("meminfo_read", meminfo.is_some()),
        flag("cmdline_read", cmdline.is_some()),
        flag("kho_snippet_present", snippet.is_some()),
        text("kho_snippet", snippet.unwrap_or_default()),
    ];
    if let Some(info) = &meminfo {
        if let (Some(total), Some(free)) =
            (meminfo_kb(info, "CmaTotal"), meminfo_kb(info, "CmaFree"))
        {
            readings.push(int("cma_total_kb", total));
            readings.push(int("cma_free_kb", free));
        }
    }
    let words: Vec<String> = cmdline
        .unwrap_or_default()
        .split_whitespace()
        .map(str::to_string)
        .collect();
    readings.push(list("cmdline", &words));
    if let Some(up) = uptime_seconds(env.host) {
        readings.push(int("uptime_seconds", up));
    }
    read_ok("kernel", readings)
}

// -- the GPU stack (#268) ------------------------------------------------------

/// The directories CDI specs are read from, in the order the runtimes look.
const CDI_DIRS: [&str; 2] = ["/var/run/cdi", "/etc/cdi"];

/// The most Xid lines one answer carries (the newest); `xid_truncated` says so.
const MAX_XID_LINES: usize = 500;

/// What a field NVML declined to report (`[N/A]`, `N/A`) reads as: not
/// reported, an empty reading and never a zero.
fn reported(value: &str) -> String {
    let v = value.trim();
    if v.is_empty() || v.eq_ignore_ascii_case("n/a") || v.eq_ignore_ascii_case("[n/a]") {
        String::new()
    } else {
        v.to_string()
    }
}

/// `driver_version, name` per GPU from `nvidia-smi --format=csv,noheader`: the
/// first driver reported and each distinct GPU name.
fn parse_driver_rows(output: &str) -> (String, Vec<String>) {
    let mut driver = String::new();
    let mut names: Vec<String> = Vec::new();
    for row in output.lines() {
        let (version, name) = row.split_once(',').unwrap_or((row, ""));
        let version = reported(version);
        if driver.is_empty() {
            driver = version;
        }
        let name = reported(name);
        if !name.is_empty() && !names.contains(&name) {
            names.push(name);
        }
    }
    (driver, names)
}

/// The version out of `/proc/driver/nvidia/version`, for a node whose
/// `nvidia-smi` is absent or cannot reach NVML: the first dotted number on the
/// `NVRM version:` line.
fn parse_proc_driver(text: &str) -> String {
    text.lines()
        .find(|l| l.starts_with("NVRM version:"))
        .and_then(|l| {
            l.split_whitespace().find(|w| {
                w.contains('.')
                    && w.chars().all(|c| c.is_ascii_digit() || c == '.')
                    && w.starts_with(|c: char| c.is_ascii_digit())
            })
        })
        .unwrap_or("")
        .to_string()
}

/// `nvidia-smi --query-gpu=persistence_mode --format=csv,noheader`, one line
/// per GPU (`-q -d PERSISTENCE_MODE` is refused by driver 580, #508):
/// `enabled` when every GPU says `Enabled`, `disabled` when any says
/// `Disabled` (either case-insensitive), `not_reported` when a GPU says
/// anything else (`[N/A]`), empty when there are no lines.
fn parse_persistence(output: &str) -> &'static str {
    let mut seen = "";
    for line in output.lines().map(str::trim).filter(|l| !l.is_empty()) {
        if line.eq_ignore_ascii_case("disabled") {
            return "disabled";
        } else if line.eq_ignore_ascii_case("enabled") {
            if seen.is_empty() {
                seen = "enabled";
            }
        } else {
            seen = "not_reported";
        }
    }
    seen
}

/// The driver version a CDI spec was generated for: the suffix of the first
/// `libcuda.so.<version>` (or `libnvidia-ml.so.<version>`) it names.
fn cdi_driver_version(spec: &str) -> String {
    for lib in ["libcuda.so.", "libnvidia-ml.so."] {
        for (at, _) in spec.match_indices(lib) {
            let version: String = spec[at + lib.len()..]
                .chars()
                .take_while(|c| c.is_ascii_digit() || *c == '.')
                .collect();
            let version = version.trim_end_matches('.').to_string();
            if version.contains('.') {
                return version;
            }
        }
    }
    String::new()
}

/// What `nvidia-ctk --version` says: the text after `version` on its first
/// line that has one (`NVIDIA Container Toolkit CLI version 1.18.0`).
fn parse_ctk_version(output: &str) -> String {
    output
        .lines()
        .find_map(|l| l.split_once("version"))
        .map(|(_, v)| v.trim_start_matches(':').trim().to_string())
        .unwrap_or_default()
}

/// Every NVIDIA CDI spec in the CDI directories, as `path|driver version`
/// (the version is empty when the spec names no driver library). A spec is
/// NVIDIA's when it declares the `nvidia.com/` kind.
fn cdi_specs(host: &Host) -> Vec<String> {
    let mut found = Vec::new();
    for dir in CDI_DIRS {
        let mut names: Vec<String> = fs::read_dir(host.at(dir))
            .map(|d| {
                d.flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .filter(|n| n.ends_with(".yaml") || n.ends_with(".yml") || n.ends_with(".json"))
                    .collect()
            })
            .unwrap_or_default();
        names.sort();
        for name in names {
            let path = format!("{dir}/{name}");
            if let Ok(body) = fs::read_to_string(host.at(&path)) {
                if body.contains("nvidia.com/") {
                    found.push(format!("{path}|{}", cdi_driver_version(&body)));
                }
            }
        }
    }
    found
}

/// The node's boot time (`btime` in `/proc/stat`), epoch seconds; 0 when it
/// cannot be read. An Xid stored before it belongs to a boot that is over.
fn boot_epoch(host: &Host) -> u64 {
    read_trim(host, "/proc/stat")
        .lines()
        .find_map(|l| l.strip_prefix("btime "))
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(0)
}

/// Whether a journalctl stderr says the user cannot see the system journal
/// (the kernel log lives there): the notice it prints, with or without an
/// error exit, when the user is in neither `adm` nor `systemd-journal`.
fn journal_refused(stderr: &str) -> bool {
    let low = stderr.to_lowercase();
    low.contains("insufficient permissions")
        || low.contains("no journal files were opened")
        || low.contains("not seeing messages from other users")
}

/// Where the toolkit's CLI is installed when it is not on the agent's `PATH`
/// (a user unit's `PATH` is short: it carries neither `/usr/local/bin` nor the
/// NVIDIA toolkit's own directory on every image).
const CTK_PATHS: [&str; 3] = [
    "/usr/bin/nvidia-ctk",
    "/usr/local/bin/nvidia-ctk",
    "/usr/local/nvidia/toolkit/nvidia-ctk",
];

/// `nvidia-ctk --version`, by name first, then from the well-known places: a
/// program that is on the node but off the agent's `PATH` is present.
fn run_ctk(env: &Env) -> Ran {
    let ran = env.exec.run("nvidia-ctk", &["--version"], EXEC_TIMEOUT);
    if !ran.not_found {
        return ran;
    }
    for path in CTK_PATHS {
        if env.host.at(path).is_file() {
            return env.exec.run(path, &["--version"], EXEC_TIMEOUT);
        }
    }
    ran
}

/// The driver, the toolkit, the CDI spec and persistence mode, read together.
/// `nvidia-smi` runs directly (the agent has no NVML read yet); a field it
/// declines to report (`[N/A]`) is empty, never zero.
fn gpu(env: &Env) -> CheckFinding {
    let ran = env.exec.run(
        "nvidia-smi",
        &["--query-gpu=driver_version,name", "--format=csv,noheader"],
        EXEC_TIMEOUT,
    );
    let (mut driver, names) = if ran.ok() {
        parse_driver_rows(&ran.stdout)
    } else {
        (String::new(), Vec::new())
    };
    if driver.is_empty() {
        driver = parse_proc_driver(&read_trim(env.host, "/proc/driver/nvidia/version"));
    }
    let persistence = {
        let ran = env.exec.run(
            "nvidia-smi",
            &["--query-gpu=persistence_mode", "--format=csv,noheader"],
            EXEC_TIMEOUT,
        );
        if ran.ok() {
            parse_persistence(&ran.stdout)
        } else {
            ""
        }
    };
    let ctk = run_ctk(env);
    let ctk_version = if ctk.ok() {
        parse_ctk_version(&ctk.stdout)
    } else {
        String::new()
    };
    let cdi_specs = cdi_specs(env.host);
    read_ok(
        "gpu",
        vec![
            text("driver", driver),
            list("gpu_names", &names),
            text("persistence", persistence),
            flag("ctk_present", !ctk.not_found),
            flag("ctk_timed_out", ctk.timed_out),
            text("ctk_version", ctk_version),
            list("cdi_specs", &cdi_specs),
        ],
    )
}

/// The Xid errors in a kernel log as `code|timestamp`, oldest first. A line is
/// `NVRM: Xid (PCI:0000:0f:00): 79, pid=…`; the timestamp is the journal's own
/// (`-o short-iso`), the first word of the line.
fn parse_xid_lines(log: &str) -> Vec<String> {
    let mut found = Vec::new();
    for line in log.lines() {
        let Some((_, rest)) = line.split_once("NVRM: Xid") else {
            continue;
        };
        let Some((_, after)) = rest.split_once("): ") else {
            continue;
        };
        let code: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();
        if code.is_empty() {
            continue;
        }
        let when = line.split_whitespace().next().unwrap_or("");
        found.push(format!("{code}|{when}"));
    }
    found
}

/// The Xid errors of the last 24 hours in the kernel log, read as the agent's
/// own user (`journalctl -k`, constant arguments, no shell).
///
/// With `--grep`, journalctl exits 1 (`-ENOENT` in `action_show`, systemd's
/// `journalctl-show.c`) and prints `-- No entries --` when nothing matched:
/// that, with an empty stderr, is *no Xid*. Any other failure is a log that
/// was not read. And an empty answer is only trusted after a second,
/// unfiltered read (`journalctl -k -n 0`) shows the user can see the system
/// journal at all: a user in neither `adm` nor `systemd-journal` gets an empty
/// answer and a notice, not an error.
fn gpu_xid(env: &Env) -> CheckFinding {
    let boot = boot_epoch(env.host);
    let unread = |why: String| {
        read_ok(
            "gpu_xid",
            vec![
                flag("xid_read", false),
                text("xid_problem", why),
                list::<String>("xid_events", &[]),
                flag("xid_truncated", false),
                int("boot_epoch", boot),
            ],
        )
    };
    let ran = env.exec.run(
        "journalctl",
        &[
            "-k",
            "-b",
            "--since=-24h",
            "-g",
            "NVRM: Xid",
            "-o",
            "short-iso",
            "--no-pager",
        ],
        EXEC_TIMEOUT,
    );
    let mut events = parse_xid_lines(&ran.stdout);
    let no_match = ran.code == 1 && !ran.timed_out && ran.stderr.trim().is_empty();
    if events.is_empty() {
        if journal_refused(&ran.stderr) {
            return unread(first(&ran.stderr));
        }
        if !ran.ok() && !no_match {
            return unread(first(&ran.stderr));
        }
        let probe = env
            .exec
            .run("journalctl", &["-k", "-n", "0", "--no-pager"], EXEC_TIMEOUT);
        if !probe.ok() || journal_refused(&probe.stderr) {
            return unread(first(&probe.stderr));
        }
    }
    let truncated = events.len() > MAX_XID_LINES;
    if truncated {
        events.drain(..events.len() - MAX_XID_LINES);
    }
    read_ok(
        "gpu_xid",
        vec![
            flag("xid_read", true),
            text("xid_problem", ""),
            list("xid_events", &events),
            flag("xid_truncated", truncated),
            int("boot_epoch", boot),
        ],
    )
}

// -- the host (#270): time sync, the model disk, container storage, swap, NVMe --

/// Time services other than `systemd-timesyncd` that may be in charge of the
/// clock. The helper refuses `SetTimeSync` while one of these is active (the
/// same list, `OTHER_TIME_SERVICES` in `helper/src/tunings.rs`).
const OTHER_TIME_SERVICES: [&str; 5] = [
    "chronyd.service",
    "chrony.service",
    "ntpd.service",
    "ntp.service",
    "ntpsec.service",
];

/// The first of those that is `active`, or empty.
fn other_time_service(env: &Env) -> String {
    for unit in OTHER_TIME_SERVICES {
        let ran = systemctl_unit(env, &["is-active"], unit);
        if ran.ok() && ran.stdout.trim() == "active" {
            return unit.trim_end_matches(".service").to_string();
        }
    }
    String::new()
}

/// Seconds since boot, from `/proc/uptime`.
fn uptime_seconds(host: &Host) -> Option<u64> {
    let text = host.read("/proc/uptime")?;
    let first = text.split_whitespace().next()?;
    Some(first.parse::<f64>().ok()? as u64)
}

/// How long `systemd-timesyncd` has been active: the uptime less the monotonic
/// time it entered `active`. `None` when the unit never was (zero), or its
/// state could not be read, or another time service is in use.
fn time_service_age(env: &Env, uptime: Option<u64>) -> Option<u64> {
    let ran = systemctl(
        env,
        &[
            "show",
            "-p",
            "ActiveEnterTimestampMonotonic",
            "--value",
            "systemd-timesyncd.service",
        ],
    );
    if !ran.ok() {
        return None;
    }
    let entered = ran.stdout.trim().parse::<u64>().ok()? / 1_000_000;
    if entered == 0 {
        return None;
    }
    Some(uptime?.saturating_sub(entered))
}

/// What `timedatectl show -p NTPSynchronized -p NTP` printed, as `yes`/`no`
/// each, or empty when the key is absent or says anything else.
fn parse_time_show(output: &str) -> (String, String) {
    let word = |key: &str| {
        output
            .lines()
            .find_map(|l| l.strip_prefix(key).and_then(|r| r.strip_prefix('=')))
            .map(|v| v.trim().to_ascii_lowercase())
            .filter(|v| v == "yes" || v == "no")
            .unwrap_or_default()
    };
    (word("NTPSynchronized"), word("NTP"))
}

/// Whether the kernel clock is disciplined by a time service, and whether the
/// node's time service is switched on. `timedatectl` is the one thing that
/// answers both (it asks `systemd-timedated` over D-Bus), so it runs directly
/// as an argv; a node without it, or one it cannot reach, is *not read*.
fn time_sync(env: &Env) -> CheckFinding {
    let ran = env.exec.run(
        "timedatectl",
        &["show", "-p", "NTPSynchronized", "-p", "NTP"],
        EXEC_TIMEOUT,
    );
    if ran.timed_out {
        return unreadable("time_sync", "timeout");
    }
    let (synchronized, ntp) = if ran.ok() {
        parse_time_show(&ran.stdout)
    } else {
        (String::new(), String::new())
    };
    let problem = if ran.ok() && !synchronized.is_empty() {
        String::new()
    } else if ran.not_found {
        "timedatectl is not installed".to_string()
    } else if ran.ok() {
        "timedatectl did not report NTPSynchronized".to_string()
    } else {
        first(if ran.stderr.trim().is_empty() {
            &ran.stdout
        } else {
            &ran.stderr
        })
    };
    let uptime = uptime_seconds(env.host);
    let mut readings = vec![
        flag("read", !synchronized.is_empty()),
        text("problem", problem),
        text("synchronized", synchronized),
        text("ntp", ntp),
        text("other_service", other_time_service(env)),
    ];
    if let Some(up) = uptime {
        readings.push(int("uptime_seconds", up));
    }
    if let Some(age) = time_service_age(env, uptime) {
        readings.push(int("service_age_seconds", age));
    }
    read_ok("time_sync", readings)
}

/// `(driver, root)` out of `<driver> <root>`, the one line the runtime's
/// `info --format` prints. The driver is one word; the root is the rest.
fn parse_storage_line(output: &str) -> (String, String) {
    let line = output.lines().next().unwrap_or("").trim();
    match line.split_once(' ') {
        Some((driver, root)) => (driver.trim().to_string(), root.trim().to_string()),
        None => (line.to_string(), String::new()),
    }
}

/// What the node's container runtime says it stores layers with and where:
/// Docker first, Podman when there is no `docker` program. A runtime that is
/// installed and does not answer (a daemon that is down) is a problem to
/// report, never a reason to fall to the other.
fn container_storage(env: &Env) -> (&'static str, String, String, String) {
    let docker = env.exec.run(
        "docker",
        &["info", "--format", "{{.Driver}} {{.DockerRootDir}}"],
        EXEC_TIMEOUT,
    );
    // `podman-docker` makes `docker` an alias of Podman, whose `info` has no
    // `.Driver` or `.DockerRootDir`: that failure is the shim's, not a daemon
    // that is down, so it falls through to the Podman question.
    if !docker.not_found && !(docker.ok() || docker.timed_out) && docker_is_podman(env) {
        return podman_storage(env);
    }
    if !docker.not_found {
        return if docker.ok() && !docker.stdout.trim().is_empty() {
            let (driver, root) = parse_storage_line(&docker.stdout);
            ("docker", driver, root, String::new())
        } else if docker.timed_out {
            (
                "docker",
                String::new(),
                String::new(),
                "docker info timed out".to_string(),
            )
        } else {
            let said = if docker.stderr.trim().is_empty() {
                &docker.stdout
            } else {
                &docker.stderr
            };
            ("docker", String::new(), String::new(), first(said))
        };
    }
    podman_storage(env)
}

/// Whether the `docker` on the `PATH` is Podman's shim (`podman-docker`): its
/// `--version` says which program answered.
fn docker_is_podman(env: &Env) -> bool {
    let ran = env.exec.run("docker", &["--version"], EXEC_TIMEOUT);
    format!("{} {}", ran.stdout, ran.stderr)
        .to_ascii_lowercase()
        .contains("podman")
}

/// The Podman half of [`container_storage`].
fn podman_storage(env: &Env) -> (&'static str, String, String, String) {
    let podman = env.exec.run(
        "podman",
        &[
            "info",
            "--format",
            "{{.Store.GraphDriverName}} {{.Store.GraphRoot}}",
        ],
        EXEC_TIMEOUT,
    );
    if podman.not_found {
        return (
            "",
            String::new(),
            String::new(),
            "neither docker nor podman is installed".to_string(),
        );
    }
    if podman.ok() && !podman.stdout.trim().is_empty() {
        let (driver, root) = parse_storage_line(&podman.stdout);
        return ("podman", driver, root, String::new());
    }
    let said = if podman.stderr.trim().is_empty() {
        &podman.stdout
    } else {
        &podman.stderr
    };
    ("podman", String::new(), String::new(), first(said))
}

/// One filesystem row: the free and total bytes and inodes of the filesystem
/// holding `path`, measured at the nearest directory that exists (a cache not
/// yet created sits on its parent's filesystem). A path that cannot be
/// measured is an `unknown` row with its reason.
fn fs_row(host: &Host, subject: &str, path: &str) -> CheckFinding {
    let mut at = std::path::PathBuf::from(path);
    while !host.at(&at).exists() {
        if !at.pop() || at.as_os_str().is_empty() {
            break;
        }
    }
    let exact = at == std::path::Path::new(path);
    let shown = at.to_string_lossy().into_owned();
    match super::host::statvfs_inodes(&host.at(&at)) {
        Some(s) => finding(
            "storage",
            "fs",
            OK,
            "read",
            subject,
            vec![
                text("path", shown),
                flag("exact", exact),
                int("free_bytes", s.free_bytes),
                int("total_bytes", s.total_bytes),
                int("free_inodes", s.free_inodes),
                int("total_inodes", s.total_inodes),
            ],
        ),
        None => finding(
            "storage",
            "fs",
            UNKNOWN,
            "unmeasured",
            subject,
            vec![text("path", shown)],
        ),
    }
}

/// The container runtime's storage driver and root, and the free space and
/// inodes on the filesystems a model and an engine image land on: the Hugging
/// Face cache and the runtime's root. Both disk and driver checks read this.
fn storage(env: &Env, model_dir: &str) -> Vec<CheckFinding> {
    let (runtime, driver, root, problem) = container_storage(env);
    let mut found = vec![read_ok(
        "storage",
        vec![
            text("runtime", runtime),
            text("driver", driver.clone()),
            text("root", root.clone()),
            flag("driver_read", !driver.is_empty()),
            text("problem", problem),
        ],
    )];
    // The directory the control plane says the engine binds, never one chosen
    // here. One the agent will not read is an unknown row naming why.
    if !model_dir.is_empty() {
        match engine_bound(model_dir, env.host, env.host.uid) {
            Ok(()) if !env.host.home.as_os_str().is_empty() || !confined(model_dir) => {
                let path = expand_home(model_dir, &env.host.home);
                found.push(fs_row(env.host, "hf-cache", &path));
            }
            Ok(()) => found.push(finding(
                "storage",
                "fs",
                UNKNOWN,
                "no_home",
                "hf-cache",
                vec![],
            )),
            Err(reason) => found.push(finding(
                "storage",
                "fs",
                UNKNOWN,
                reason,
                "hf-cache",
                vec![text("path", model_dir)],
            )),
        }
    }
    if root.starts_with('/') {
        found.push(fs_row(env.host, "engine-root", &root));
    }
    found
}

/// `(name, size KiB, used KiB)` per swap area in `/proc/swaps`.
fn parse_swaps(text: &str) -> Vec<(String, u64, u64)> {
    text.lines()
        .skip(1)
        .filter_map(|line| {
            let mut fields = line.split_whitespace();
            let name = fields.next()?.to_string();
            let _kind = fields.next()?;
            let size = fields.next()?.parse().ok()?;
            let used = fields.next()?.parse().ok()?;
            Some((name, size, used))
        })
        .collect()
}

/// `(pswpin, pswpout)`: the pages swapped in and out since boot. Both or neither.
fn parse_swap_counters(text: &str) -> Option<(u64, u64)> {
    let counter = |key: &str| {
        text.lines()
            .find_map(|l| l.strip_prefix(key).and_then(|r| r.strip_prefix(' ')))
            .and_then(|v| v.trim().parse::<u64>().ok())
    };
    Some((counter("pswpin")?, counter("pswpout")?))
}

/// How long an on-demand swap read watches the counters. A node with nothing
/// stored to compare against (no earlier reading) is otherwise never seen
/// thrashing.
#[cfg(not(test))]
const SWAP_SAMPLE_GAP: Duration = Duration::from_secs(3);
#[cfg(test)]
const SWAP_SAMPLE_GAP: Duration = Duration::from_millis(60);

/// What the node does while an on-demand swap read waits between its two
/// samples, in a test: a `proc/vmstat.later` under the host's root, if there is
/// one, becomes the counters at that moment. It happens at a point the test
/// chooses, not in a window a busy machine may miss, and only for the host
/// whose root holds the file. Renamed into place, a read never sees half.
#[cfg(test)]
fn during_swap_gap_for_tests(host: &Host) {
    let proc = host.root_for_tests().join("proc");
    let later = proc.join("vmstat.later");
    if later.exists() {
        std::fs::rename(later, proc.join("vmstat")).unwrap();
    }
}

/// The swap areas and the kernel's swap counters. A file that could not be
/// read leaves its readings out and its flag false: no areas read is not "no
/// swap". On an on-demand (`full`) read the counters are read a second time
/// `SWAP_SAMPLE_GAP` later, when the request's deadline leaves room for it, and
/// the difference is reported with the gap it covers; a light sweep never waits.
fn swap(env: &Env, on_demand: bool, deadline: Instant) -> CheckFinding {
    let swaps = env.host.read("/proc/swaps");
    let counters = env
        .host
        .read("/proc/vmstat")
        .and_then(|t| parse_swap_counters(&t));
    let mut readings = vec![
        flag("swaps_read", swaps.is_some()),
        flag("counters_read", counters.is_some()),
    ];
    if let Some(text) = &swaps {
        let areas = parse_swaps(text);
        let described: Vec<String> = areas
            .iter()
            .map(|(name, size, used)| format!("{name}|{size}|{used}"))
            .collect();
        readings.push(int("total_kb", areas.iter().map(|a| a.1).sum::<u64>()));
        readings.push(int("used_kb", areas.iter().map(|a| a.2).sum::<u64>()));
        readings.push(list("areas", &described));
    }
    if let Ok(swappiness) = read_trim(env.host, "/proc/sys/vm/swappiness").parse::<u64>() {
        readings.push(int("swappiness", swappiness));
    }
    // Whether anything waits for the swapping: absent where the kernel has no
    // pressure accounting, never zero.
    if let Some(full) = env
        .host
        .read("/proc/pressure/memory")
        .and_then(|t| crate::executor::stats::parse_psi(&t))
        .and_then(|p| p.full)
    {
        readings.push(text("stall_full_avg10", format!("{:.2}", full.avg10)));
    }
    if let Some((swapped_in, swapped_out)) = counters {
        readings.push(int("pswpin", swapped_in));
        readings.push(int("pswpout", swapped_out));
        let room = deadline.saturating_duration_since(Instant::now());
        if on_demand && room > SWAP_SAMPLE_GAP + Duration::from_secs(1) {
            let sampled_from = Instant::now();
            #[cfg(test)]
            during_swap_gap_for_tests(env.host);
            std::thread::sleep(SWAP_SAMPLE_GAP);
            let elapsed = sampled_from.elapsed();
            if let Some((again_in, again_out)) = env
                .host
                .read("/proc/vmstat")
                .and_then(|t| parse_swap_counters(&t))
            {
                // A counter that went backwards is reported as such (a
                // negative), never clamped to quiet.
                readings.push(int(
                    "sample_seconds",
                    elapsed.as_secs_f64().round().max(1.0) as u64,
                ));
                readings.push(int("pswpin_delta", again_in as i64 - swapped_in as i64));
                readings.push(int("pswpout_delta", again_out as i64 - swapped_out as i64));
            }
        }
    }
    read_ok("swap", readings)
}

const NVME_ROOT: &str = "/sys/class/nvme";

/// A sysfs number, or `None` when the file is missing or not one.
fn sysfs_number(host: &Host, path: &str) -> Option<f64> {
    host.read(path)?.trim().parse::<f64>().ok()
}

/// Every NVMe controller's model, firmware, state and temperature, from the
/// controller's own sysfs entry and its `hwmon` child (both readable by any
/// user). The SMART log needs `CAP_SYS_ADMIN`, so it is left to a person. A
/// node whose kernel has no `/sys/class/nvme` answers `present` false; one
/// whose directory cannot be listed answers `listed` false.
fn nvme(env: &Env) -> Vec<CheckFinding> {
    let host = env.host;
    let names = match fs::read_dir(host.at(NVME_ROOT)) {
        Ok(entries) => {
            let mut names: Vec<String> = entries
                .flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .filter(|n| {
                    n.strip_prefix("nvme")
                        .is_some_and(|d| !d.is_empty() && d.chars().all(|c| c.is_ascii_digit()))
                })
                .collect();
            names.sort();
            names
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return vec![read_ok(
                "nvme",
                vec![flag("present", false), flag("listed", true)],
            )];
        }
        Err(error) => {
            return vec![read_ok(
                "nvme",
                vec![
                    flag("present", true),
                    flag("listed", false),
                    text("problem", first(&error.to_string())),
                ],
            )];
        }
    };
    let mut found = vec![read_ok(
        "nvme",
        vec![flag("present", !names.is_empty()), flag("listed", true)],
    )];
    for name in names {
        let base = format!("{NVME_ROOT}/{name}");
        let word = |leaf: &str| read_trim(host, &format!("{base}/{leaf}"));
        let state = word("state");
        let mut hwmons: Vec<String> = fs::read_dir(host.at(&base))
            .map(|d| {
                d.flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .filter(|n| n.starts_with("hwmon"))
                    .collect()
            })
            .unwrap_or_default();
        hwmons.sort();
        let mut readings = vec![
            text("model", word("model")),
            text("firmware_rev", word("firmware_rev")),
            flag("state_read", !state.is_empty()),
            text("state", state),
        ];
        if let Some(hwmon) = hwmons.first() {
            let degrees = |leaf: &str| {
                sysfs_number(host, &format!("{base}/{hwmon}/{leaf}")).map(|m| m / 1000.0)
            };
            if let Some(temp) = degrees("temp1_input") {
                readings.push(num("temp_c", temp));
            }
            if let Some(crit) = degrees("temp1_crit") {
                readings.push(num("crit_c", crit));
            }
            if let Some(alarm) = sysfs_number(host, &format!("{base}/{hwmon}/temp1_alarm")) {
                readings.push(int("alarm", alarm as i64));
            }
        }
        found.push(finding("nvme", "controller", OK, "read", &name, readings));
    }
    found
}

// -- engine caches -------------------------------------------------------------

/// Why a directory could not be counted at all.
#[derive(Debug, PartialEq)]
enum Unread {
    /// The budget ran out.
    Time,
}

/// What was counted under a directory.
#[derive(Debug, PartialEq)]
struct Counted {
    count: u64,
    /// The count is a floor: something below could not be read (a directory the
    /// agent may not enter, an error mid-walk), so there may be more.
    lower_bound: bool,
}

fn denied(error: &std::io::Error) -> bool {
    matches!(
        error.kind(),
        std::io::ErrorKind::PermissionDenied | std::io::ErrorKind::NotFound
    )
}

/// How many entries under `dir` are not owned by `uid`, counting up to
/// `FOREIGN_ENTRY_CAP + 1`. The root is resolved first, so a cache that is a
/// link to another disk is counted where it is; below it the walk does not
/// follow symlinks (a symlink is judged by its own owner) and does not cross
/// filesystems.
///
/// Entries are counted as they are met, and the deadline and the cap are checked
/// per entry, so a huge directory cannot outrun either. A directory the agent
/// may not enter keeps the count of the entry itself and the walk goes on, with
/// the result flagged a lower bound; any other error stops the walk and returns
/// what was counted, flagged the same. A directory that is not there is zero.
/// Only an exhausted budget is [`Unread::Time`].
fn foreign_count(host: &Host, dir: &str, uid: u32, deadline: Instant) -> Result<Counted, Unread> {
    let mut counted = Counted {
        count: 0,
        lower_bound: false,
    };
    let root = match fs::canonicalize(host.at(dir)) {
        Ok(root) => root,
        Err(error) => {
            counted.lower_bound = error.kind() != std::io::ErrorKind::NotFound;
            return Ok(counted);
        }
    };
    let meta = match fs::symlink_metadata(&root) {
        Ok(meta) => meta,
        Err(error) => {
            counted.lower_bound = error.kind() != std::io::ErrorKind::NotFound;
            return Ok(counted);
        }
    };
    let device = meta.dev();
    let cap = FOREIGN_ENTRY_CAP + 1;
    if meta.uid() != uid {
        counted.count += 1;
    }
    let mut stack = vec![root];
    while let Some(path) = stack.pop() {
        let entries = match fs::read_dir(&path) {
            Ok(entries) => entries,
            Err(error) => {
                if error.kind() != std::io::ErrorKind::NotFound {
                    counted.lower_bound = true;
                    if !denied(&error) {
                        return Ok(counted);
                    }
                }
                continue;
            }
        };
        for entry in entries {
            if counted.count >= cap {
                counted.count = cap;
                return Ok(counted);
            }
            if Instant::now() > deadline {
                if counted.count > 0 {
                    counted.lower_bound = true;
                    return Ok(counted);
                }
                return Err(Unread::Time);
            }
            let entry = match entry {
                Ok(entry) => entry,
                Err(error) => {
                    if error.kind() == std::io::ErrorKind::NotFound {
                        continue;
                    }
                    counted.lower_bound = true;
                    if denied(&error) {
                        continue;
                    }
                    return Ok(counted);
                }
            };
            let child = match fs::symlink_metadata(entry.path()) {
                Ok(child) => child,
                Err(error) => {
                    if error.kind() == std::io::ErrorKind::NotFound {
                        continue;
                    }
                    counted.lower_bound = true;
                    if denied(&error) {
                        continue;
                    }
                    return Ok(counted);
                }
            };
            if child.uid() != uid {
                counted.count += 1;
            }
            if child.is_dir() && child.dev() == device {
                stack.push(entry.path());
            }
        }
    }
    counted.count = counted.count.min(cap);
    Ok(counted)
}

/// The directories a walk is still running on. A read blocked on a hung mount
/// never returns, so without this every read would leave one more thread
/// behind it: while an earlier walk of a directory is unfinished the next read
/// answers `timeout` at once and starts nothing.
static WALKING: std::sync::OnceLock<std::sync::Mutex<std::collections::HashSet<String>>> =
    std::sync::OnceLock::new();

struct Walking(String);

impl Walking {
    fn claim(key: String) -> Option<Self> {
        let set = WALKING.get_or_init(Default::default);
        let mut held = set.lock().unwrap_or_else(|e| e.into_inner());
        held.insert(key.clone()).then(|| Self(key))
    }
}

impl Drop for Walking {
    fn drop(&mut self) {
        if let Some(set) = WALKING.get() {
            set.lock()
                .unwrap_or_else(|e| e.into_inner())
                .remove(&self.0);
        }
    }
}

#[cfg(test)]
static TEST_WALKS_STARTED: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
#[cfg(test)]
static TEST_WALK_RELEASE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// One cache directory's row: refused with a reason, counted, or out of time.
fn walk_cache_dir(host: &Host, dir: &str, uid: u32, deadline: Instant) -> CheckFinding {
    if let Err(reason) = engine_bound(dir, host, uid) {
        return finding("engine_caches", "dir", UNKNOWN, reason, dir, vec![]);
    }
    let expanded = expand_home(dir, &host.home);
    match foreign_count(host, &expanded, uid, deadline) {
        Ok(counted) => finding(
            "engine_caches",
            "dir",
            OK,
            "read",
            dir,
            vec![
                int("count", counted.count),
                flag("lower_bound", counted.lower_bound),
            ],
        ),
        Err(Unread::Time) => finding("engine_caches", "dir", UNKNOWN, "timeout", dir, vec![]),
    }
}

fn engine_caches(env: &Env, dirs: &[String], request_deadline: Instant) -> Vec<CheckFinding> {
    if env.host.home.as_os_str().is_empty() {
        return vec![unreadable("engine_caches", "no_home")];
    }
    let deadline = request_deadline.min(Instant::now() + WALK_BUDGET);
    // The directories are independent, so they are walked side by side, each
    // on a detached thread this read waits for only until the deadline: a read
    // blocked on a hung mount (NFS) cannot be interrupted, and a scope that had
    // to join it would hold the whole reply past the request's deadline. A
    // directory that did not answer in time is `unknown`, never a count.
    let (tx, rx) = std::sync::mpsc::channel();
    let mut answered: Vec<Option<CheckFinding>> = vec![None; dirs.len()];
    // A directory listed twice is walked once and answers for both: the
    // second claim would otherwise find the first's and read as `timeout`.
    let mut first_of: std::collections::HashMap<String, usize> = Default::default();
    let mut copies: Vec<(usize, usize)> = Vec::new();
    for (index, dir) in dirs.iter().enumerate() {
        let key = env
            .host
            .at(expand_home(dir, &env.host.home))
            .to_string_lossy()
            .into_owned();
        if let Some(&earlier) = first_of.get(&key) {
            copies.push((index, earlier));
            continue;
        }
        first_of.insert(key.clone(), index);
        let Some(claim) = Walking::claim(key) else {
            // An earlier walk of this directory is still stuck: say so now.
            answered[index] = Some(finding(
                "engine_caches",
                "dir",
                UNKNOWN,
                "timeout",
                dir,
                vec![],
            ));
            continue;
        };
        let (tx, dir, host, uid) = (tx.clone(), dir.clone(), env.host.clone(), env.identity.uid);
        std::thread::spawn(move || {
            #[cfg(test)]
            {
                if dir.contains("block-me") {
                    TEST_WALKS_STARTED.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    while !TEST_WALK_RELEASE.load(std::sync::atomic::Ordering::SeqCst) {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                }
            }
            // A panicking walk is a directory that could not be read, not one
            // that hung: it answers `unreadable` rather than waiting out the
            // deadline as a `timeout`.
            let row = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                walk_cache_dir(&host, &dir, uid, deadline)
            }))
            .unwrap_or_else(|_| {
                finding("engine_caches", "dir", UNKNOWN, "unreadable", &dir, vec![])
            });
            drop(claim);
            let _ = tx.send((index, row));
        });
    }
    drop(tx);
    let copy_indexes: std::collections::HashSet<usize> = copies.iter().map(|c| c.0).collect();
    // A walk that ran out of its own budget answers just after the deadline;
    // a little grace lets that answer arrive as the timeout it is.
    let wait_until = deadline + Duration::from_millis(250);
    while answered
        .iter()
        .enumerate()
        .any(|(i, row)| row.is_none() && !copy_indexes.contains(&i))
    {
        match rx.recv_timeout(wait_until.saturating_duration_since(Instant::now())) {
            Ok((index, row)) => answered[index] = Some(row),
            Err(_) => break,
        }
    }
    // A copy answers with its original's row, whatever that is: a walk still
    // pending when the wait ended is `None` here and reads `timeout` below for
    // both, so a copy is never reported complete before its original is.
    for (index, earlier) in copies {
        answered[index] = answered[earlier].clone();
    }
    let rows: Vec<CheckFinding> = answered
        .into_iter()
        .zip(dirs)
        .map(|(row, dir)| {
            row.unwrap_or_else(|| finding("engine_caches", "dir", UNKNOWN, "timeout", dir, vec![]))
        })
        .collect();
    let mut findings = vec![read_ok(
        "engine_caches",
        vec![text("user", env.identity.user.clone())],
    )];
    findings.extend(rows);
    findings
}

// -- node clean-ups ------------------------------------------------------------

/// One unit as `systemctl show` reports it, parsed from its stanza.
struct UnitStanza {
    name: String,
    load_state: String,
    file_state: String,
    active_state: String,
    memory: Option<u64>,
}

fn parse_show(output: &str) -> Vec<UnitStanza> {
    let mut found = Vec::new();
    let mut fields: std::collections::BTreeMap<String, String> = Default::default();
    let mut flush = |fields: &mut std::collections::BTreeMap<String, String>| {
        if let Some(name) = fields.get("Id").filter(|n| !n.is_empty()).cloned() {
            let memory = fields
                .get("MemoryCurrent")
                .and_then(|m| m.parse::<u64>().ok())
                .filter(|m| *m < UNSET_MEMORY);
            found.push(UnitStanza {
                name,
                load_state: fields.get("LoadState").cloned().unwrap_or_default(),
                file_state: fields.get("UnitFileState").cloned().unwrap_or_default(),
                active_state: fields.get("ActiveState").cloned().unwrap_or_default(),
                memory,
            });
        }
        fields.clear();
    };
    for line in output.lines() {
        if line.trim().is_empty() {
            flush(&mut fields);
        } else if let Some((key, value)) = line.split_once('=') {
            fields.insert(key.trim().to_string(), value.trim().to_string());
        }
    }
    flush(&mut fields);
    found
}

fn tunings(env: &Env, requested: &[TuningRead]) -> Vec<CheckFinding> {
    let mut findings = vec![read_ok("tunings", vec![])];
    for tuning in requested {
        let wants = |what: &str| tuning.also.iter().any(|a| a == what);
        let mut summary = Vec::new();
        if !tuning.units.is_empty() && !tuning.units.iter().all(|u| valid_unit(u)) {
            summary.push(flag("units_read", false));
        } else if !tuning.units.is_empty() {
            let mut args: Vec<&str> = vec![
                "show",
                "-p",
                "Id",
                "-p",
                "LoadState",
                "-p",
                "UnitFileState",
                "-p",
                "ActiveState",
                "-p",
                "MemoryCurrent",
            ];
            args.push("--");
            args.extend(tuning.units.iter().map(String::as_str));
            let ran = systemctl(env, &args);
            let stanzas = parse_show(&ran.stdout);
            summary.push(flag("units_read", !stanzas.is_empty()));
            for unit in stanzas {
                let mut readings = vec![
                    text("name", unit.name.clone()),
                    text("load_state", unit.load_state),
                    text("file_state", unit.file_state),
                    text("active_state", unit.active_state),
                ];
                if let Some(memory) = unit.memory {
                    readings.push(int("memory_bytes", memory));
                }
                findings.push(finding("tunings", "unit", OK, "read", &tuning.id, readings));
            }
        }
        if wants("default_target") {
            let ran = systemctl(env, &["get-default"]);
            summary.push(text("default_target", first(&ran.stdout)));
        }
        if wants("watermark") {
            summary.push(text(
                "watermark",
                read_trim(env.host, "/proc/sys/vm/watermark_boost_factor"),
            ));
        }
        if wants("swappiness") {
            summary.push(text(
                "swappiness",
                read_trim(env.host, "/proc/sys/vm/swappiness"),
            ));
        }
        if wants("cmdline") {
            let words: Vec<String> = env
                .host
                .read("/proc/cmdline")
                .unwrap_or_default()
                .split_whitespace()
                .map(str::to_string)
                .collect();
            summary.push(list("cmdline", &words));
        }
        if wants("snaps") {
            let ran = env.exec.run("snap", &["list"], EXEC_TIMEOUT);
            let names: Vec<String> = if ran.ok() {
                ran.stdout
                    .lines()
                    .skip(1)
                    .filter_map(|l| l.split_whitespace().next().map(str::to_string))
                    .collect()
            } else {
                Vec::new()
            };
            summary.push(flag("snaps_read", ran.ok()));
            summary.push(list("snaps", &names));
        }
        findings.push(finding(
            "tunings", "summary", OK, "read", &tuning.id, summary,
        ));
    }
    findings
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::reading;
    use std::collections::BTreeMap;
    use std::path::Path;

    struct Table(BTreeMap<String, Ran>);

    impl Table {
        fn new(rows: &[(&str, i32, &str, &str)]) -> Self {
            Self(
                rows.iter()
                    .map(|(k, code, out, err)| {
                        (
                            k.to_string(),
                            Ran {
                                code: *code,
                                stdout: out.to_string(),
                                stderr: err.to_string(),
                                timed_out: false,
                                not_found: false,
                            },
                        )
                    })
                    .collect(),
            )
        }
    }

    impl Exec for Table {
        fn run(&self, program: &str, args: &[&str], _t: Duration) -> Ran {
            let key = format!("{program} {}", args.join(" "));
            self.0.get(&key).cloned().unwrap_or(Ran {
                code: 127,
                stderr: format!("not scripted: {key}"),
                not_found: true,
                ..Ran::default()
            })
        }
    }

    struct Cidrs(BTreeMap<String, Vec<String>>);
    impl Addresses for Cidrs {
        fn cidrs(&self, netdev: &str) -> Vec<String> {
            self.0.get(netdev).cloned().unwrap_or_default()
        }
    }

    fn write(root: &Path, path: &str, body: &str) {
        let full = root.join(path.trim_start_matches('/'));
        fs::create_dir_all(full.parent().unwrap()).unwrap();
        fs::write(full, body).unwrap();
    }

    /// Waits for a condition another thread brings about, as long as that
    /// takes; a condition that never comes is a failure, not a hang.
    fn wait_for(mut done: impl FnMut() -> bool) {
        let give_up = Instant::now() + Duration::from_secs(30);
        while !done() {
            assert!(Instant::now() < give_up, "the condition never came");
            std::thread::sleep(Duration::from_millis(2));
        }
    }

    fn scratch(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("diagnose-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn value<'a>(f: &'a CheckFinding, name: &str) -> &'a reading::Value {
        f.readings
            .iter()
            .find(|r| r.name == name)
            .and_then(|r| r.value.as_ref())
            .unwrap_or_else(|| panic!("no reading {name} in {:?}", f.readings))
    }

    fn text_of(f: &CheckFinding, name: &str) -> String {
        match value(f, name) {
            reading::Value::Text(t) => t.clone(),
            other => panic!("{name} is {other:?}"),
        }
    }

    fn flag_of(f: &CheckFinding, name: &str) -> bool {
        match value(f, name) {
            reading::Value::Flag(b) => *b,
            other => panic!("{name} is {other:?}"),
        }
    }

    fn int_of(f: &CheckFinding, name: &str) -> i64 {
        match value(f, name) {
            reading::Value::Integer(i) => *i,
            other => panic!("{name} is {other:?}"),
        }
    }

    fn list_of(f: &CheckFinding, name: &str) -> Vec<String> {
        match value(f, name) {
            reading::Value::List(l) => l.values.clone(),
            other => panic!("{name} is {other:?}"),
        }
    }

    fn ask(
        root: &Path,
        exec: &Table,
        check: &str,
        mutate: impl FnOnce(&mut Diagnose),
    ) -> Vec<CheckFinding> {
        let host = Host::for_tests(root);
        let identity = Identity {
            user: "spark".to_string(),
            uid: 1000,
            gids: vec![1000, 27],
            account_gids: vec![1000, 27, 4],
            account_read: true,
            live_names: false,
            launchd: false,
            group_names: BTreeMap::from([
                (1000, "spark".to_string()),
                (27, "docker".to_string()),
                (4, "adm".to_string()),
            ]),
        };
        let addresses = Cidrs(BTreeMap::from([(
            "enp1s0f0np0".to_string(),
            vec![
                "169.254.1.1/16".to_string(),
                "192.168.100.11/24".to_string(),
            ],
        )]));
        let mut req = Diagnose {
            tier: "full".to_string(),
            checks: vec![check.to_string()],
            unit: "spark-pulse-agent.service".to_string(),
            ..Default::default()
        };
        mutate(&mut req);
        let env = Env {
            host: &host,
            exec,
            identity: &identity,
            addresses: &addresses,
        };
        run(&req, &env).findings
    }

    #[test]
    fn a_macs_unit_check_reads_its_launchd_job() {
        let host = Host::for_tests(&scratch("launchd"));
        let addresses = Cidrs(BTreeMap::new());
        let identity = Identity {
            uid: 501,
            launchd: true,
            ..Identity::default()
        };
        let job = "launchctl print user/501/com.sparkpulse.agent";
        let read = |exec: &Table| {
            let env = Env {
                host: &host,
                exec,
                identity: &identity,
                addresses: &addresses,
            };
            let found = unit(&env, "spark-pulse-agent.service");
            assert_eq!(text_of(&found, "launchd_job"), "com.sparkpulse.agent");
            flag_of(&found, "launchd_running")
        };
        assert!(read(&Table::new(&[(
            job,
            0,
            "x = {\n\tstate = running\n}\n",
            ""
        )])));
        assert!(!read(&Table::new(&[(
            job,
            0,
            "x = {\n\tstate = not running\n}\n",
            ""
        )])));
        assert!(!read(&Table::new(&[(
            job,
            113,
            "",
            "Could not find service"
        )])));
    }

    #[test]
    fn a_macs_sleep_is_read_and_a_missing_line_is_not_never() {
        let settings = |line: &str| {
            // A MacBook's battery section comes first, and is not the one read.
            format!(
                "Battery Power:\n sleep 1\nAC Power:\n disksleep  0\n{line}\n displaysleep 10\n"
            )
        };
        assert_eq!(sleep_minutes(&settings(" sleep                0")), Some(0));
        assert_eq!(
            sleep_minutes(&settings(" sleep  15 (sleep prevented by powerd)")),
            Some(15)
        );
        assert_eq!(sleep_minutes(&settings("")), None);
    }

    #[test]
    fn a_macs_boot_is_this_users_or_nobodys() {
        let layout = crate::render::UserLayout::on(crate::render::Platform::Mac, "/Users/sp");
        let job = crate::render::boot_plist(&layout, "sp").unwrap();
        assert!(starts_for(&job, "sp"));
        assert!(!starts_for(&job, "s") && !starts_for(&job, "other"));
    }

    #[test]
    fn a_macs_read_leaves_out_what_it_could_not_read() {
        let root = scratch("mac");
        let has_sleep = |f: &CheckFinding| f.readings.iter().any(|r| r.name == "sleep_minutes");
        let read = Table::new(&[("pmset -g custom", 0, "AC Power:\n sleep 10\n", "")]);
        assert_eq!(
            int_of(&ask(&root, &read, "mac", |_| {})[0], "sleep_minutes"),
            10
        );
        for exec in [
            Table::new(&[("pmset -g custom", 1, "AC Power:\n sleep 10\n", "no")]),
            Table::new(&[]),
        ] {
            let found = &ask(&root, &exec, "mac", |_| {})[0];
            assert!(!has_sleep(found));
            // Only a Mac has the other two readings.
            if cfg!(target_os = "macos") {
                assert!(int_of(found, "pressure_level") > 0);
                assert!((0..=100).contains(&int_of(found, "available_percent")));
            } else {
                assert_eq!(found.reason_code, "unmeasured");
            }
        }
    }

    #[test]
    fn the_unit_is_read_under_both_managers() {
        let exec = Table::new(&[
            (
                "systemctl --user is-active -- spark-pulse-agent.service",
                0,
                "active\n",
                "",
            ),
            (
                "systemctl --user is-enabled -- spark-pulse-agent.service",
                0,
                "enabled\n",
                "",
            ),
            (
                "systemctl is-active -- spark-pulse-agent.service",
                3,
                "inactive\n",
                "",
            ),
            (
                "systemctl is-enabled -- spark-pulse-agent.service",
                1,
                "disabled\n",
                "",
            ),
        ]);
        let found = ask(&scratch("unit"), &exec, "unit", |_| {});
        assert_eq!(found.len(), 1);
        assert_eq!(text_of(&found[0], "user_active"), "active");
        assert!(flag_of(&found[0], "user_enabled_ok"));
        assert_eq!(text_of(&found[0], "user_enabled"), "enabled");
        assert_eq!(text_of(&found[0], "system_active"), "inactive");
        assert!(!flag_of(&found[0], "system_enabled_ok"));
        assert_eq!(text_of(&found[0], "system_enabled"), "disabled");
    }

    #[test]
    fn lingering_is_the_value_after_the_equals_sign() {
        let exec = Table::new(&[
            (
                "systemctl --user is-active -- spark-pulse-agent.service",
                0,
                "active\n",
                "",
            ),
            (
                "systemctl is-active -- spark-pulse-agent.service",
                3,
                "inactive\n",
                "",
            ),
            ("loginctl show-user spark -p Linger", 0, "Linger=yes\n", ""),
        ]);
        let found = ask(&scratch("linger"), &exec, "linger", |_| {});
        assert_eq!(text_of(&found[0], "linger"), "yes");
        assert!(flag_of(&found[0], "linger_ok"));
        assert_eq!(text_of(&found[0], "user"), "spark");
    }

    #[test]
    fn a_daemon_that_does_not_answer_brings_its_journal() {
        let exec = Table::new(&[
            (
                "docker version --format {{.Server.Version}}",
                1,
                "",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\n",
            ),
            ("systemctl is-active -- docker", 3, "failed\n", ""),
            (
                "journalctl -u docker --no-pager -n 20",
                0,
                "dockerd: initializing buildkit: invalid database\n",
                "",
            ),
        ]);
        let root = scratch("docker");
        let found = ask(&root, &exec, "docker_socket", |_| {});
        let f = &found[0];
        assert!(!flag_of(f, "version_ok"));
        assert_eq!(text_of(f, "unit_state"), "failed");
        assert!(flag_of(f, "journal_ok"));
        assert!(text_of(f, "journal").contains("invalid database"));
        assert_eq!(list_of(f, "groups"), vec!["spark", "docker"]);
        assert_eq!(list_of(f, "account_groups"), vec!["spark", "docker", "adm"]);
    }

    #[test]
    fn a_healthy_daemon_reads_no_journal() {
        let exec = Table::new(&[
            (
                "docker version --format {{.Server.Version}}",
                0,
                "29.2.1\n",
                "",
            ),
            ("systemctl is-active -- docker", 0, "active\n", ""),
        ]);
        let found = ask(&scratch("docker-ok"), &exec, "docker_socket", |_| {});
        assert!(flag_of(&found[0], "version_ok"));
        assert_eq!(text_of(&found[0], "version"), "29.2.1");
        assert!(!flag_of(&found[0], "journal_ok"));
    }

    #[test]
    fn disk_is_measured_where_the_identity_lives_else_home() {
        let root = scratch("disk");
        fs::create_dir_all(root.join("home/spark/.local")).unwrap();
        let found = ask(&root, &Table::new(&[]), "agent_disk", |req| {
            req.identity_dirs = vec!["~/nowhere/identity".to_string(), "~/.local".to_string()];
        });
        assert!(int_of(&found[0], "free_bytes") > 0);
        assert_eq!(text_of(&found[0], "path"), "/home/spark/.local");
        let none = ask(
            &scratch("disk-none"),
            &Table::new(&[]),
            "agent_disk",
            |req| {
                req.identity_dirs = vec!["~/nowhere".to_string()];
            },
        );
        // `~` is /home/spark in the fixture host, which does not exist under the root.
        assert_eq!(none[0].status, "unknown");
        assert_eq!(none[0].reason_code, "unmeasured");
    }

    #[test]
    fn the_clock_is_the_nodes_own() {
        let found = ask(&scratch("clock"), &Table::new(&[]), "clock", |_| {});
        assert!(int_of(&found[0], "epoch_seconds") > 1_700_000_000);
    }

    #[test]
    fn the_light_tier_leaves_the_full_reads_alone() {
        let found = ask(
            &scratch("tier"),
            &Table::new(&[]),
            "agent_privilege",
            |req| {
                req.tier = "light".to_string();
            },
        );
        assert!(found.is_empty());
    }

    /// What `sudo -V` says on a current sudo, as the installer asks for it.
    const CURRENT_SUDO: (&str, i32, &str, &str) =
        ("env LC_ALL=C sudo -V", 0, "Sudo version 1.9.15p5\n", "");

    const LISTING_HEAD: &str = "User spark may run the following commands on dgx:\n";

    fn all_dropin_commands() -> Vec<String> {
        crate::render::DROPINS
            .iter()
            .flat_map(|(kind, _)| {
                expected_commands(
                    &crate::render::sudoers_for(kind, "agent", crate::render::SudoSupport::Regex)
                        .unwrap(),
                )
            })
            .collect()
    }

    #[test]
    fn a_wrapped_listing_of_every_dropin_is_nothing_missing() {
        let commands = all_dropin_commands();
        let mut listing = LISTING_HEAD.to_string();
        listing.push_str("    (root) NOPASSWD: ");
        for (index, command) in commands.iter().enumerate() {
            if index > 0 && index % 3 == 0 {
                listing.push_str(",\n        ");
            } else if index > 0 {
                listing.push_str(", ");
            }
            listing.push_str(command);
        }
        listing.push('\n');
        let exec = Table::new(&[("sudo -n -l", 0, &listing, ""), CURRENT_SUDO]);
        let found = ask(&scratch("sudo-ok"), &exec, "agent_privilege", |_| {});
        assert!(list_of(&found[0], "missing").is_empty());
        assert!(!flag_of(&found[0], "blocked"));
        assert_eq!(
            list_of(&found[0], "dropins"),
            vec!["nmcli", "memory", "tuning"]
        );
    }

    #[test]
    fn a_missing_dropin_is_named() {
        let nmcli = expected_commands(
            &crate::render::sudoers_for("nmcli", "agent", crate::render::SudoSupport::Regex)
                .unwrap(),
        );
        let listing = format!("{LISTING_HEAD}    (root) NOPASSWD: {}\n", nmcli.join(", "));
        let exec = Table::new(&[("sudo -n -l", 0, &listing, ""), CURRENT_SUDO]);
        let found = ask(&scratch("sudo-partial"), &exec, "agent_privilege", |_| {});
        assert_eq!(list_of(&found[0], "missing"), vec!["memory", "tuning"]);
    }

    #[test]
    fn the_old_wildcard_rules_read_as_out_of_date_not_as_absent() {
        let legacy = crate::render::legacy_commands("nmcli");
        let listing = format!("{LISTING_HEAD}    (root) NOPASSWD: {}\n", legacy.join(", "));
        let exec = Table::new(&[("sudo -n -l", 0, &listing, ""), CURRENT_SUDO]);
        let found = ask(&scratch("sudo-legacy"), &exec, "agent_privilege", |_| {});
        assert!(list_of(&found[0], "missing").contains(&"nmcli".to_string()));
        assert_eq!(list_of(&found[0], "outdated"), vec!["nmcli"]);
        // A node with no nmcli drop-in at all is missing it, not out of date.
        let none = Table::new(&[("sudo -n -l", 0, LISTING_HEAD, ""), CURRENT_SUDO]);
        let found = ask(&scratch("sudo-none"), &none, "agent_privilege", |_| {});
        assert!(list_of(&found[0], "outdated").is_empty());
    }

    fn with_sudo(version: &'static str, listing: &str) -> Table {
        Table::new(&[
            ("sudo -n -l", 0, listing, ""),
            ("env LC_ALL=C sudo -V", 0, version, ""),
        ])
    }

    #[test]
    fn an_old_sudo_has_no_nmcli_rule_to_miss_and_hides_nothing_else() {
        for (name, version, rs) in [
            ("old", "Sudo version 1.9.9\n", false),
            ("rs", "sudo-rs 0.2.8\n", true),
        ] {
            let found = ask(
                &scratch(&format!("sudo-{name}")),
                &with_sudo(version, LISTING_HEAD),
                "agent_privilege",
                |_| {},
            );
            assert_eq!(list_of(&found[0], "unsupported"), vec!["nmcli"]);
            assert_eq!(list_of(&found[0], "missing"), vec!["memory", "tuning"]);
            assert!(list_of(&found[0], "undetermined").is_empty());
            assert!(list_of(&found[0], "wide").is_empty());
            assert_eq!(flag_of(&found[0], "sudo_rs"), rs);
        }
    }

    #[test]
    fn the_wide_rules_left_on_an_old_sudo_are_named() {
        let legacy = crate::render::legacy_commands("nmcli");
        let listing = format!("{LISTING_HEAD}    (root) NOPASSWD: {}\n", legacy.join(", "));
        let found = ask(
            &scratch("sudo-old-wide"),
            &with_sudo("Sudo version 1.9.5p2\n", &listing),
            "agent_privilege",
            |_| {},
        );
        assert_eq!(list_of(&found[0], "unsupported"), vec!["nmcli"]);
        assert_eq!(list_of(&found[0], "wide"), vec!["nmcli"]);
    }

    #[test]
    fn a_sudo_that_cannot_be_asked_is_not_judged_for_nmcli() {
        // `sudo -V` unscripted (not found), failing, or unreadable.
        for (name, exec) in [
            ("none", Table::new(&[("sudo -n -l", 0, LISTING_HEAD, "")])),
            ("garbled", with_sudo("what is this\n", LISTING_HEAD)),
        ] {
            let found = ask(
                &scratch(&format!("sudo-unknown-{name}")),
                &exec,
                "agent_privilege",
                |_| {},
            );
            assert_eq!(list_of(&found[0], "undetermined"), vec!["nmcli"]);
            assert!(list_of(&found[0], "unsupported").is_empty());
            assert!(!list_of(&found[0], "missing").contains(&"nmcli".to_string()));
            assert_eq!(list_of(&found[0], "missing"), vec!["memory", "tuning"]);
        }
    }

    #[test]
    fn unrestricted_sudo_grants_every_command() {
        let listing = format!("{LISTING_HEAD}    (ALL : ALL) NOPASSWD: ALL\n");
        let exec = Table::new(&[("sudo -n -l", 0, &listing, ""), CURRENT_SUDO]);
        let found = ask(&scratch("sudo-all"), &exec, "agent_privilege", |_| {});
        assert!(flag_of(&found[0], "all"));
    }

    #[test]
    fn a_sandboxed_sudo_is_blocked_and_root_is_root() {
        let blocked = Table::new(&[(
            "sudo -n -l",
            1,
            "",
            "sudo: The \"no new privileges\" flag is set, which prevents sudo from running as root.\n",
        )]);
        let found = ask(
            &scratch("sudo-blocked"),
            &blocked,
            "agent_privilege",
            |_| {},
        );
        assert!(flag_of(&found[0], "blocked"));
        let root = Table::new(&[(
            "sudo -n -l",
            0,
            "User root may run the following commands on dgx:\n    (ALL : ALL) ALL\n",
            "",
        )]);
        let found = ask(&scratch("sudo-root"), &root, "agent_privilege", |_| {});
        assert!(flag_of(&found[0], "is_root"));
    }

    fn fabric_tree(root: &Path) {
        for (dev, netdev, state) in [
            ("rocep1s0f0", "enp1s0f0np0", "4: ACTIVE"),
            ("rocep1s0f1", "enp1s0f1np1", "1: DOWN"),
        ] {
            write(
                root,
                &format!("/sys/class/infiniband/{dev}/ports/1/state"),
                &format!("{state}\n"),
            );
            write(
                root,
                &format!("/sys/class/infiniband/{dev}/ports/1/rate"),
                "200 Gb/sec (2X NDR)\n",
            );
            write(
                root,
                &format!("/sys/class/infiniband/{dev}/ports/1/counters/symbol_error"),
                "7\n",
            );
            write(
                root,
                &format!("/sys/class/infiniband/{dev}/ports/1/hw_counters/out_of_buffer"),
                "0\n",
            );
            fs::create_dir_all(
                root.join(format!("sys/class/infiniband/{dev}/device/net/{netdev}")),
            )
            .unwrap();
            write(root, &format!("/sys/class/net/{netdev}/mtu"), "9000\n");
            write(root, &format!("/sys/class/net/{netdev}/operstate"), "up\n");
        }
    }

    #[test]
    fn each_rdma_device_is_a_row_with_its_netdev_mtu_and_addresses() {
        let root = scratch("fabric");
        fabric_tree(&root);
        let found = ask(&root, &Table::new(&[]), "fabric", |_| {});
        assert_eq!(found.len(), 3);
        let first = &found[1];
        assert_eq!(first.subject, "rocep1s0f0");
        assert_eq!(text_of(first, "state"), "4: ACTIVE");
        assert_eq!(text_of(first, "netdev"), "enp1s0f0np0");
        assert_eq!(int_of(first, "mtu"), 9000);
        assert_eq!(
            list_of(first, "cidrs"),
            vec!["169.254.1.1/16", "192.168.100.11/24"]
        );
        assert_eq!(found[2].subject, "rocep1s0f1");
        assert!(list_of(&found[2], "cidrs").is_empty());
    }

    #[test]
    fn a_node_with_no_rdma_device_answers_the_scalar_alone() {
        let found = ask(&scratch("no-rdma"), &Table::new(&[]), "fabric", |_| {});
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].subject, "");
    }

    #[test]
    fn only_the_named_plain_counters_are_read() {
        let root = scratch("counters");
        fabric_tree(&root);
        let found = ask(&root, &Table::new(&[]), "fabric_counters", |req| {
            req.counters = vec![
                "counters/symbol_error".to_string(),
                "hw_counters/out_of_buffer".to_string(),
                "../../etc/passwd".to_string(),
                "counters/not_there".to_string(),
            ];
        });
        let names: Vec<&str> = found[0].readings.iter().map(|r| r.name.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "rocep1s0f0/1/counters/symbol_error",
                "rocep1s0f0/1/hw_counters/out_of_buffer",
                "rocep1s0f1/1/counters/symbol_error",
                "rocep1s0f1/1/hw_counters/out_of_buffer",
            ]
        );
    }

    #[test]
    fn peers_are_pinged_by_argv_and_a_bad_address_is_not() {
        let ping = "ping -c 3 -W 2 -w 6 -M do -s 8972 192.168.100.12";
        let exec = Table::new(&[(ping, 1, "3 packets transmitted, 0 received\n", "")]);
        let found = ask(&scratch("peers"), &exec, "fabric_peers", |req| {
            req.peers = vec![
                "192.168.100.12".to_string(),
                "not an address; rm -rf /".to_string(),
            ];
        });
        assert_eq!(found.len(), 2);
        assert_eq!(found[1].subject, "192.168.100.12");
        assert_eq!(int_of(&found[1], "code"), 1);
    }

    #[test]
    fn versions_read_the_kernel_the_driver_and_the_firmware() {
        let root = scratch("versions");
        fabric_tree(&root);
        write(&root, "/proc/sys/kernel/osrelease", "6.17.0-1021-nvidia\n");
        let exec = Table::new(&[
            (
                "nvidia-smi --query-gpu=driver_version --format=csv,noheader",
                0,
                "580.95.05\n",
                "",
            ),
            (
                "ethtool -i enp1s0f0np0",
                0,
                "driver: mlx5_core\nfirmware-version: 28.45.1020 (NVD0000000033)\n",
                "",
            ),
            (
                "docker version --format {{.Server.Version}}",
                0,
                "29.2.1\n",
                "",
            ),
        ]);
        let found = ask(&root, &exec, "versions", |_| {});
        assert_eq!(text_of(&found[0], "kernel"), "6.17.0-1021-nvidia");
        assert_eq!(text_of(&found[0], "driver"), "580.95.05");
        assert_eq!(text_of(&found[0], "firmware"), "28.45.1020 (NVD0000000033)");
        assert_eq!(text_of(&found[0], "runtime"), "29.2.1");
    }

    #[test]
    fn the_gpu_stack_is_read_by_argv_and_na_is_not_reported() {
        let root = scratch("gpu");
        write(
            &root,
            "/var/run/cdi/nvidia.yaml",
            "kind: nvidia.com/gpu\nhostPath: /usr/lib/aarch64-linux-gnu/libcuda.so.580.95.05\n",
        );
        write(
            &root,
            "/etc/cdi/old.json",
            "{\"kind\": \"nvidia.com/gpu\", \"p\": \"libcuda.so.575.51.03\"}",
        );
        write(&root, "/etc/cdi/other.yaml", "kind: vendor.com/thing\n");
        let exec = Table::new(&[
            (
                "nvidia-smi --query-gpu=driver_version,name --format=csv,noheader",
                0,
                "580.95.05, NVIDIA GB10\n",
                "",
            ),
            (
                "nvidia-smi --query-gpu=persistence_mode --format=csv,noheader",
                0,
                "[N/A]\n",
                "",
            ),
            (
                "nvidia-ctk --version",
                0,
                "NVIDIA Container Toolkit CLI version 1.18.0\n",
                "",
            ),
        ]);
        let found = ask(&root, &exec, "gpu", |_| {});
        assert_eq!(text_of(&found[0], "driver"), "580.95.05");
        assert_eq!(list_of(&found[0], "gpu_names"), vec!["NVIDIA GB10"]);
        assert_eq!(text_of(&found[0], "persistence"), "not_reported");
        assert_eq!(text_of(&found[0], "ctk_version"), "1.18.0");
        assert_eq!(
            list_of(&found[0], "cdi_specs"),
            vec![
                "/var/run/cdi/nvidia.yaml|580.95.05",
                "/etc/cdi/old.json|575.51.03"
            ]
        );
        assert!(flag_of(&found[0], "ctk_present"));
    }

    #[test]
    fn a_missing_nvidia_ctk_is_not_found_not_a_failure() {
        let root = scratch("gpu-no-ctk");
        let exec = Table::new(&[]);
        let found = ask(&root, &exec, "gpu", |_| {});
        assert!(!flag_of(&found[0], "ctk_present"));

        let failing = Table::new(&[("nvidia-ctk --version", 1, "", "boom")]);
        let found = ask(&root, &failing, "gpu", |_| {});
        assert!(flag_of(&found[0], "ctk_present"));
        assert!(!flag_of(&found[0], "ctk_timed_out"));
    }

    #[test]
    fn an_nvidia_ctk_off_the_path_is_found_in_its_usual_place() {
        let root = scratch("gpu-ctk-off-path");
        write(&root, "/usr/local/bin/nvidia-ctk", "#!/bin/sh\n");
        let exec = Table::new(&[(
            "/usr/local/bin/nvidia-ctk --version",
            0,
            "NVIDIA Container Toolkit CLI version 1.18.0\n",
            "",
        )]);
        let found = ask(&root, &exec, "gpu", |_| {});
        assert!(flag_of(&found[0], "ctk_present"));
        assert_eq!(text_of(&found[0], "ctk_version"), "1.18.0");
    }

    const XID_READ: &str = "journalctl -k -b --since=-24h -g NVRM: Xid -o short-iso --no-pager";
    const XID_PROBE: &str = "journalctl -k -n 0 --no-pager";
    const HINT: &str = "Hint: You are currently not seeing messages from other users and the system.\n      Users in groups 'adm', 'systemd-journal' can see all messages.\n";

    fn xid_read(rows: &[(&str, i32, &str, &str)]) -> CheckFinding {
        static N: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let n = N.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let root = scratch(&format!("xid-{n}"));
        write(&root, "/proc/stat", "cpu 1 2 3\nbtime 1700000000\n");
        let exec = Table::new(rows);
        ask(&root, &exec, "gpu_xid", |_| {}).remove(0)
    }

    #[test]
    fn a_kernel_log_the_user_cannot_read_is_not_a_clean_one() {
        // An error exit with the permission notice.
        let found = xid_read(&[(
            XID_READ,
            1,
            "",
            "No journal files were opened due to insufficient permissions.\n",
        )]);
        assert!(!flag_of(&found, "xid_read"));
        assert!(text_of(&found, "xid_problem").contains("insufficient permissions"));
    }

    #[test]
    fn the_hint_about_other_users_is_a_log_that_was_not_read() {
        // Exit 0, no lines, the hint: journalctl succeeded at showing nothing.
        let found = xid_read(&[(XID_READ, 0, "-- No entries --\n", HINT)]);
        assert!(!flag_of(&found, "xid_read"));
        // The filtered read said no match, cleanly; the unfiltered probe shows
        // the hint: the journal is not the user's to read.
        let found = xid_read(&[
            (XID_READ, 1, "-- No entries --\n", ""),
            (XID_PROBE, 0, "", HINT),
        ]);
        assert!(!flag_of(&found, "xid_read"));
        assert!(text_of(&found, "xid_problem").contains("not seeing messages"));
    }

    #[test]
    fn no_match_is_exit_one_with_nothing_on_stderr_and_is_no_entries() {
        let found = xid_read(&[
            (XID_READ, 1, "-- No entries --\n", ""),
            (XID_PROBE, 0, "", ""),
        ]);
        assert!(flag_of(&found, "xid_read"));
        assert!(list_of(&found, "xid_events").is_empty());
        assert_eq!(int_of(&found, "boot_epoch"), 1_700_000_000);
    }

    #[test]
    fn a_failure_that_is_not_no_match_is_not_no_entries() {
        // Exit 1 with something on stderr, a timeout-style exit, a crash.
        for (code, err) in [(1, "Failed to open journal\n"), (2, ""), (-1, "")] {
            let found = xid_read(&[(XID_READ, code, "", err), (XID_PROBE, 0, "", "")]);
            assert!(!flag_of(&found, "xid_read"), "{code} {err}");
        }
    }

    #[test]
    fn lines_found_are_read_even_beside_the_hint() {
        let found = xid_read(&[(
            XID_READ,
            0,
            "2026-12-07T10:00:00+0000 h kernel: NVRM: Xid (PCI:0000:0f:00): 79, pid=1\n",
            HINT,
        )]);
        assert!(flag_of(&found, "xid_read"));
        assert_eq!(list_of(&found, "xid_events").len(), 1);
    }

    #[test]
    fn the_xid_read_is_a_full_tier_read() {
        let root = scratch("xid-tier");
        let exec = Table::new(&[]);
        let found = ask(&root, &exec, "gpu_xid", |r| r.tier = "light".to_string());
        assert!(found.is_empty());
    }

    // -- the host (#270) ------------------------------------------------------

    const TIME: &str = "timedatectl show -p NTPSynchronized -p NTP";
    const DOCKER_INFO: &str = "docker info --format {{.Driver}} {{.DockerRootDir}}";
    const PODMAN_INFO: &str =
        "podman info --format {{.Store.GraphDriverName}} {{.Store.GraphRoot}}";

    fn row<'a>(found: &'a [CheckFinding], subject: &str) -> &'a CheckFinding {
        found
            .iter()
            .find(|f| f.subject == subject)
            .unwrap_or_else(|| panic!("no row {subject}"))
    }

    fn num_of(f: &CheckFinding, name: &str) -> f64 {
        match value(f, name) {
            reading::Value::Number(n) => *n,
            other => panic!("{name} is {other:?}"),
        }
    }

    #[test]
    fn time_sync_is_read_by_argv_and_each_word_is_yes_or_no() {
        let root = scratch("time");
        let exec = Table::new(&[(TIME, 0, "NTP=yes\nNTPSynchronized=no\n", "")]);
        let found = ask(&root, &exec, "time_sync", |_| {});
        assert!(flag_of(&found[0], "read"));
        assert_eq!(text_of(&found[0], "synchronized"), "no");
        assert_eq!(text_of(&found[0], "ntp"), "yes");
        // A value that is neither word is not read.
        let odd = Table::new(&[(TIME, 0, "NTPSynchronized=maybe\n", "")]);
        let found = ask(&root, &odd, "time_sync", |_| {});
        assert!(!flag_of(&found[0], "read"));
        assert_eq!(text_of(&found[0], "synchronized"), "");
    }

    #[test]
    fn time_sync_carries_the_uptime_and_how_long_the_service_has_run() {
        let root = scratch("time-age");
        write(&root, "/proc/uptime", "7200.55 14000.00\n");
        let exec = Table::new(&[
            (TIME, 0, "NTP=yes\nNTPSynchronized=no\n", ""),
            (
                "systemctl show -p ActiveEnterTimestampMonotonic --value systemd-timesyncd.service",
                0,
                "7190000000\n",
                "",
            ),
        ]);
        let found = ask(&root, &exec, "time_sync", |_| {});
        assert_eq!(int_of(&found[0], "uptime_seconds"), 7200);
        assert_eq!(int_of(&found[0], "service_age_seconds"), 10);
        // Neither reading is made up when its source is missing.
        let bare = scratch("time-age-none");
        let none = Table::new(&[(TIME, 0, "NTP=yes\nNTPSynchronized=no\n", "")]);
        let found = ask(&bare, &none, "time_sync", |_| {});
        assert!(found[0].readings.iter().all(|r| r.name != "uptime_seconds"));
        assert!(found[0]
            .readings
            .iter()
            .all(|r| r.name != "service_age_seconds"));
    }

    #[test]
    fn time_sync_names_another_time_service_that_is_active() {
        let root = scratch("time-other");
        let exec = Table::new(&[
            (TIME, 0, "NTP=no\nNTPSynchronized=no\n", ""),
            ("systemctl is-active -- chrony.service", 0, "active\n", ""),
        ]);
        let found = ask(&root, &exec, "time_sync", |_| {});
        assert_eq!(text_of(&found[0], "other_service"), "chrony");
        let quiet = Table::new(&[(TIME, 0, "NTP=no\nNTPSynchronized=no\n", "")]);
        let found = ask(&root, &quiet, "time_sync", |_| {});
        assert_eq!(text_of(&found[0], "other_service"), "");
    }

    #[test]
    fn a_model_dir_the_agent_would_not_read_is_an_unknown_row_not_a_guess() {
        let root = scratch("storage-refused");
        let exec = Table::new(&[(DOCKER_INFO, 0, "overlay2 /var/lib/docker\n", "")]);
        let found = ask(&root, &exec, "storage", |r| {
            r.model_dir = "/etc".to_string()
        });
        let cache = row(&found, "hf-cache");
        assert_eq!(cache.status, UNKNOWN);
        assert_eq!(cache.reason_code, "refused_path");
        // None named: no row at all, so the control plane says it was not asked.
        let found = ask(&root, &exec, "storage", |_| {});
        assert!(found.iter().all(|f| f.subject != "hf-cache"));
    }

    #[test]
    fn time_sync_that_cannot_be_asked_is_not_read_and_says_why() {
        let root = scratch("time-missing");
        let found = ask(&root, &Table::new(&[]), "time_sync", |_| {});
        assert!(!flag_of(&found[0], "read"));
        assert!(text_of(&found[0], "problem").contains("not installed"));
        let failing = Table::new(&[(TIME, 1, "", "Failed to connect to bus\n")]);
        let found = ask(&root, &failing, "time_sync", |_| {});
        assert!(!flag_of(&found[0], "read"));
        assert!(text_of(&found[0], "problem").contains("Failed to connect"));
    }

    #[test]
    fn storage_names_the_driver_and_measures_the_cache_and_the_runtime_root() {
        let root = scratch("storage");
        fs::create_dir_all(root.join("home/spark/.cache/huggingface")).unwrap();
        fs::create_dir_all(root.join("var/lib/docker")).unwrap();
        let exec = Table::new(&[(DOCKER_INFO, 0, "overlayfs /var/lib/docker\n", "")]);
        let found = ask(&root, &exec, "storage", |r| {
            r.model_dir = "~/.cache/huggingface".to_string()
        });
        assert_eq!(text_of(&found[0], "runtime"), "docker");
        assert_eq!(text_of(&found[0], "driver"), "overlayfs");
        assert_eq!(text_of(&found[0], "root"), "/var/lib/docker");
        let cache = row(&found, "hf-cache");
        assert_eq!(cache.status, OK);
        assert!(flag_of(cache, "exact"));
        assert!(int_of(cache, "total_bytes") > 0);
        let engine = row(&found, "engine-root");
        assert_eq!(engine.status, OK);
        assert!(int_of(engine, "free_bytes") <= int_of(engine, "total_bytes"));
    }

    #[test]
    fn a_cache_not_yet_created_is_measured_on_its_nearest_parent() {
        let root = scratch("storage-parent");
        fs::create_dir_all(root.join("home/spark")).unwrap();
        let exec = Table::new(&[(DOCKER_INFO, 0, "overlay2 /var/lib/docker\n", "")]);
        let found = ask(&root, &exec, "storage", |r| {
            r.model_dir = "~/.cache/huggingface".to_string()
        });
        let cache = row(&found, "hf-cache");
        assert_eq!(cache.status, OK);
        assert!(!flag_of(cache, "exact"));
        // A root that is not there is measured where it would be, and says so.
        let engine = row(&found, "engine-root");
        assert_eq!(engine.status, OK);
        assert!(!flag_of(engine, "exact"));
    }

    #[test]
    fn storage_falls_to_podman_only_when_there_is_no_docker_program() {
        let root = scratch("storage-podman");
        let exec = Table::new(&[(
            PODMAN_INFO,
            0,
            "overlay /home/spark/.local/share/containers/storage\n",
            "",
        )]);
        let found = ask(&root, &exec, "storage", |r| {
            r.model_dir = "~/.cache/huggingface".to_string()
        });
        assert_eq!(text_of(&found[0], "runtime"), "podman");
        assert_eq!(text_of(&found[0], "driver"), "overlay");
        // Docker installed and not answering stays Docker's problem.
        let down = Table::new(&[
            (DOCKER_INFO, 1, "", "Cannot connect to the Docker daemon\n"),
            (PODMAN_INFO, 0, "overlay /x\n", ""),
        ]);
        let found = ask(&root, &down, "storage", |_| {});
        assert_eq!(text_of(&found[0], "runtime"), "docker");
        assert!(!flag_of(&found[0], "driver_read"));
        assert!(text_of(&found[0], "problem").contains("Cannot connect"));
        // Neither installed.
        let found = ask(&root, &Table::new(&[]), "storage", |_| {});
        assert_eq!(text_of(&found[0], "runtime"), "");
        assert!(text_of(&found[0], "problem").contains("neither docker nor podman"));
    }

    #[test]
    fn a_podman_docker_shim_reads_its_storage_through_podman() {
        let root = scratch("storage-shim");
        let exec = Table::new(&[
            (
                DOCKER_INFO,
                125,
                "",
                "Error: template parsing error: can't evaluate field Driver\n",
            ),
            ("docker --version", 0, "podman version 4.9.3\n", ""),
            (
                PODMAN_INFO,
                0,
                "overlay /home/spark/.local/share/containers/storage\n",
                "",
            ),
        ]);
        let found = ask(&root, &exec, "storage", |_| {});
        assert_eq!(text_of(&found[0], "runtime"), "podman");
        assert_eq!(text_of(&found[0], "driver"), "overlay");
        assert!(flag_of(&found[0], "driver_read"));
        // A real Docker whose daemon is down stays Docker's problem.
        let down = Table::new(&[
            (DOCKER_INFO, 1, "", "Cannot connect to the Docker daemon\n"),
            ("docker --version", 0, "Docker version 27.3.1\n", ""),
            (PODMAN_INFO, 0, "overlay /x\n", ""),
        ]);
        let found = ask(&root, &down, "storage", |_| {});
        assert_eq!(text_of(&found[0], "runtime"), "docker");
        assert!(text_of(&found[0], "problem").contains("Cannot connect"));
    }

    #[test]
    fn swap_areas_and_counters_are_typed_and_a_missing_file_is_not_zero() {
        let root = scratch("swap");
        write(
            &root,
            "/proc/swaps",
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/swap.img\t\t\t\tfile\t\t8388604\t\t1024\t\t-2\n",
        );
        write(
            &root,
            "/proc/vmstat",
            "nr_free_pages 1\npswpin 7\npswpout 9\n",
        );
        write(&root, "/proc/sys/vm/swappiness", "60\n");
        write(
            &root,
            "/proc/pressure/memory",
            "some avg10=9.00 avg60=0.00 avg300=0.00 total=1\nfull avg10=6.25 avg60=0.00 avg300=0.00 total=1\n",
        );
        let found = ask(&root, &Table::new(&[]), "swap", |_| {});
        assert!(flag_of(&found[0], "swaps_read") && flag_of(&found[0], "counters_read"));
        assert_eq!(int_of(&found[0], "total_kb"), 8_388_604);
        assert_eq!(int_of(&found[0], "used_kb"), 1024);
        assert_eq!(int_of(&found[0], "pswpin"), 7);
        assert_eq!(int_of(&found[0], "pswpout"), 9);
        assert_eq!(int_of(&found[0], "swappiness"), 60);
        assert_eq!(text_of(&found[0], "stall_full_avg10"), "6.25");
        assert_eq!(list_of(&found[0], "areas"), vec!["/swap.img|8388604|1024"]);

        let bare = scratch("swap-bare");
        let found = ask(&bare, &Table::new(&[]), "swap", |_| {});
        assert!(!flag_of(&found[0], "swaps_read") && !flag_of(&found[0], "counters_read"));
        assert!(found[0].readings.iter().all(|r| r.name != "total_kb"
            && r.name != "swappiness"
            && r.name != "stall_full_avg10"));
        // One counter without the other is not a reading.
        write(&bare, "/proc/vmstat", "pswpin 1\n");
        let found = ask(&bare, &Table::new(&[]), "swap", |_| {});
        assert!(!flag_of(&found[0], "counters_read"));
    }

    #[test]
    fn an_on_demand_swap_read_samples_the_counters_twice_and_a_sweep_does_not() {
        let root = scratch("swap-twice");
        write(&root, "/proc/swaps", "Filename Type Size Used Priority\n");
        write(&root, "/proc/vmstat", "pswpin 10\npswpout 20\n");
        // The node swaps between the two samples: the second reading is
        // already on disk, and the read puts it in place after the first.
        write(&root, "/proc/vmstat.later", "pswpin 57\npswpout 20\n");
        let found = ask(&root, &Table::new(&[]), "swap", |_| {});
        // The reading itself is the first one, and the difference comes on top.
        assert_eq!(int_of(&found[0], "pswpin"), 10);
        assert_eq!(int_of(&found[0], "pswpin_delta"), 47);
        assert_eq!(int_of(&found[0], "pswpout_delta"), 0);
        assert!(int_of(&found[0], "sample_seconds") >= 1);

        // A light sweep never waits for a second sample.
        let found = ask(&root, &Table::new(&[]), "swap", |r| {
            r.tier = "light".to_string()
        });
        assert!(found[0].readings.iter().all(|r| r.name != "pswpin_delta"));
    }

    #[test]
    fn a_walk_stuck_on_a_hung_mount_is_not_started_again_by_the_next_read() {
        use std::sync::atomic::Ordering;
        let root = scratch("walk-stuck");
        fs::create_dir_all(root.join("home/spark/.cache/block-me")).unwrap();
        let host = Host::for_tests(&root);
        let identity = Identity {
            user: "spark".to_string(),
            uid: 1000,
            ..Identity::default()
        };
        let addresses = Cidrs(BTreeMap::new());
        let exec = Table::new(&[]);
        let env = Env {
            host: &host,
            exec: &exec,
            identity: &identity,
            addresses: &addresses,
        };
        let dirs = vec!["~/.cache/block-me".to_string()];
        TEST_WALK_RELEASE.store(false, Ordering::SeqCst);
        let before = TEST_WALKS_STARTED.load(Ordering::SeqCst);
        let soon = || Instant::now() + Duration::from_millis(80);
        // The first read starts a walker that never finishes: a timeout.
        let first = engine_caches(&env, &dirs, soon());
        // The walker is a thread of its own: it has begun once it says so, and
        // the next read must find it there whatever the machine is doing.
        wait_for(|| TEST_WALKS_STARTED.load(Ordering::SeqCst) > before);
        // The second answers at once, without starting another.
        let second = engine_caches(&env, &dirs, soon());
        for rows in [&first, &second] {
            assert_eq!(rows[1].status, UNKNOWN);
            assert_eq!(rows[1].reason_code, "timeout");
        }
        assert_eq!(TEST_WALKS_STARTED.load(Ordering::SeqCst) - before, 1);
        // Once the walk ends, the directory can be read again.
        TEST_WALK_RELEASE.store(true, Ordering::SeqCst);
        // The walk has ended when its claim on the directory is gone.
        wait_for(|| {
            let held = WALKING.get().unwrap().lock().unwrap();
            !held
                .iter()
                .any(|key| key.contains(&root.display().to_string()))
        });
        let third = engine_caches(&env, &dirs, Instant::now() + Duration::from_secs(5));
        assert_eq!(third[1].status, OK, "{:?}", third[1]);
        assert_eq!(TEST_WALKS_STARTED.load(Ordering::SeqCst) - before, 2);
    }

    #[test]
    fn a_directory_listed_twice_is_counted_once_and_is_not_a_timeout() {
        let root = scratch("walk-twice");
        fs::create_dir_all(root.join("home/spark/.cache/twice")).unwrap();
        let host = Host::for_tests(&root);
        let identity = Identity {
            user: "spark".to_string(),
            uid: 1000,
            ..Identity::default()
        };
        let addresses = Cidrs(BTreeMap::new());
        let exec = Table::new(&[]);
        let env = Env {
            host: &host,
            exec: &exec,
            identity: &identity,
            addresses: &addresses,
        };
        let dirs = vec!["~/.cache/twice".to_string(), "~/.cache/twice".to_string()];
        let rows = engine_caches(&env, &dirs, Instant::now() + Duration::from_secs(5));
        assert_eq!(rows.len(), 3);
        for row in &rows[1..] {
            assert_eq!(row.status, OK, "{row:?}");
        }
    }

    #[test]
    fn an_nvme_controller_is_read_from_its_sysfs_entry_and_its_hwmon() {
        let root = scratch("nvme");
        let base = "/sys/class/nvme/nvme0";
        write(&root, &format!("{base}/model"), "Samsung SSD 990 PRO 4TB\n");
        write(&root, &format!("{base}/firmware_rev"), "4B2QJXD7\n");
        write(&root, &format!("{base}/state"), "live\n");
        write(&root, &format!("{base}/hwmon3/temp1_input"), "41850\n");
        write(&root, &format!("{base}/hwmon3/temp1_crit"), "85000\n");
        write(&root, &format!("{base}/hwmon3/temp1_alarm"), "0\n");
        // Only a controller's own entries count.
        write(&root, "/sys/class/nvme/nvme-subsys0/model", "x\n");
        write(&root, "/sys/class/nvme/nvme/model", "x\n");
        let found = ask(&root, &Table::new(&[]), "nvme", |_| {});
        assert!(flag_of(&found[0], "present") && flag_of(&found[0], "listed"));
        assert_eq!(found.len(), 2);
        let drive = row(&found, "nvme0");
        assert_eq!(text_of(drive, "state"), "live");
        assert!(flag_of(drive, "state_read"));
        assert_eq!(text_of(drive, "firmware_rev"), "4B2QJXD7");
        assert!((num_of(drive, "temp_c") - 41.85).abs() < 1e-9);
        assert_eq!(num_of(drive, "crit_c"), 85.0);
        assert_eq!(int_of(drive, "alarm"), 0);
    }

    #[test]
    fn an_unreadable_nvme_entry_is_left_out_not_zeroed() {
        let root = scratch("nvme-gaps");
        write(&root, "/sys/class/nvme/nvme0/model", "X\n");
        let found = ask(&root, &Table::new(&[]), "nvme", |_| {});
        let drive = row(&found, "nvme0");
        assert!(!flag_of(drive, "state_read"));
        assert!(drive.readings.iter().all(|r| r.name != "temp_c"));
        // No /sys/class/nvme at all is no NVMe hardware, said as such.
        let none = scratch("nvme-none");
        let found = ask(&none, &Table::new(&[]), "nvme", |_| {});
        assert!(!flag_of(&found[0], "present"));
        assert!(flag_of(&found[0], "listed"));
    }

    #[test]
    fn the_kernel_read_carries_release_cma_cmdline_uptime_and_the_snippet() {
        let root = scratch("kernel");
        write(&root, "/proc/sys/kernel/osrelease", "7.0.0-1019-nvidia\n");
        write(
            &root,
            "/proc/version",
            "Linux version 7.0.0-1019-nvidia (buildd) #19\nsecond\n",
        );
        write(
            &root,
            "/proc/meminfo",
            "MemTotal:  1 kB\nCmaTotal:              0 kB\nCmaFree:         9437184 kB\n",
        );
        write(&root, "/proc/cmdline", "BOOT_IMAGE=/vmlinuz ro kho=off\n");
        write(&root, "/proc/uptime", "864000.10 1.00\n");
        write(
            &root,
            KHO_SNIPPET,
            "GRUB_CMDLINE_LINUX_DEFAULT=\"kho=off\"\n",
        );
        let found = ask(&root, &Table::new(&[]), "kernel", |_| {});
        assert_eq!(found.len(), 1);
        let k = &found[0];
        assert_eq!(text_of(k, "release"), "7.0.0-1019-nvidia");
        assert_eq!(
            text_of(k, "version"),
            "Linux version 7.0.0-1019-nvidia (buildd) #19"
        );
        assert_eq!(text_of(k, "arch"), std::env::consts::ARCH);
        assert!(flag_of(k, "meminfo_read") && flag_of(k, "cmdline_read"));
        assert_eq!(int_of(k, "cma_total_kb"), 0);
        assert_eq!(int_of(k, "cma_free_kb"), 9_437_184);
        assert_eq!(
            list_of(k, "cmdline"),
            vec!["BOOT_IMAGE=/vmlinuz", "ro", "kho=off"]
        );
        assert_eq!(int_of(k, "uptime_seconds"), 864_000);
        assert!(flag_of(k, "kho_snippet_present"));
        assert!(text_of(k, "kho_snippet").contains("kho=off"));
    }

    #[test]
    fn a_kernel_with_no_cma_lines_or_files_reports_nothing_not_zero() {
        let root = scratch("kernel-bare");
        write(&root, "/proc/meminfo", "MemTotal: 1 kB\n");
        let found = ask(&root, &Table::new(&[]), "kernel", |_| {});
        let k = &found[0];
        assert!(flag_of(k, "meminfo_read") && !flag_of(k, "cmdline_read"));
        assert!(k.readings.iter().all(|r| r.name != "cma_total_kb"));
        assert!(k.readings.iter().all(|r| r.name != "uptime_seconds"));
        assert!(!flag_of(k, "kho_snippet_present"));
        // One of the two CMA lines alone is not a reading.
        write(&root, "/proc/meminfo", "CmaTotal: 0 kB\n");
        let found = ask(&root, &Table::new(&[]), "kernel", |_| {});
        assert!(found[0].readings.iter().all(|r| r.name != "cma_total_kb"));
    }

    #[test]
    fn the_host_reads_are_light_tier() {
        let root = scratch("host-tier");
        let exec = Table::new(&[]);
        for check in ["time_sync", "storage", "swap", "nvme", "kernel"] {
            let found = ask(&root, &exec, check, |r| r.tier = "light".to_string());
            assert!(!found.is_empty(), "{check}");
        }
    }

    #[test]
    fn the_ownership_walk_counts_what_the_agent_user_does_not_own() {
        let root = scratch("caches");
        fs::create_dir_all(root.join("home/spark/.cache/vllm/sub")).unwrap();
        write(&root, "/home/spark/.cache/vllm/sub/file", "x");
        let me = fs::metadata(root.join("home/spark/.cache/vllm"))
            .unwrap()
            .uid();
        let host = Host::for_tests(&root);
        let deadline = Instant::now() + Duration::from_secs(5);
        // Owned by the walker: nothing foreign. Owned by somebody else: all of it.
        assert_eq!(
            foreign_count(&host, "/home/spark/.cache/vllm", me, deadline),
            Ok(counted(0))
        );
        assert_eq!(
            foreign_count(&host, "/home/spark/.cache/vllm", me + 1, deadline),
            Ok(counted(3))
        );
        assert_eq!(
            foreign_count(&host, "/home/spark/.cache/absent", me, deadline),
            Ok(counted(0))
        );
    }

    #[test]
    fn the_walk_stops_at_the_cap() {
        let root = scratch("cap");
        fs::create_dir_all(root.join("d")).unwrap();
        for i in 0..40 {
            write(&root, &format!("/d/f{i}"), "x");
        }
        let me = fs::metadata(root.join("d")).unwrap().uid();
        let host = Host::for_tests(&root);
        let deadline = Instant::now() + Duration::from_secs(5);
        assert_eq!(
            foreign_count(&host, "/d", me + 1, deadline),
            Ok(counted(41))
        );
    }

    #[test]
    fn a_clean_up_reads_its_units_and_what_else_it_asked_for() {
        let shown = "Id=bluetooth.service\nLoadState=loaded\nUnitFileState=enabled\nActiveState=active\nMemoryCurrent=3145728\n\n\
                     Id=cups.service\nLoadState=not-found\nUnitFileState=\nActiveState=inactive\nMemoryCurrent=[not set]\n";
        let exec = Table::new(&[
            (
                "systemctl show -p Id -p LoadState -p UnitFileState -p ActiveState -p MemoryCurrent -- bluetooth.service cups.service",
                0,
                shown,
                "",
            ),
            ("systemctl get-default", 0, "graphical.target\n", ""),
            ("snap list", 0, "Name Version\ncore22 1\nsnapd 2\n", ""),
        ]);
        let root = scratch("tuning");
        write(&root, "/proc/sys/vm/watermark_boost_factor", "15000\n");
        write(&root, "/proc/sys/vm/swappiness", "60\n");
        write(&root, "/proc/cmdline", "quiet splash\n");
        let found = ask(&root, &exec, "tunings", |req| {
            req.tunings = vec![TuningRead {
                id: "desktop".to_string(),
                units: vec!["bluetooth.service".to_string(), "cups.service".to_string()],
                also: [
                    "default_target",
                    "watermark",
                    "swappiness",
                    "cmdline",
                    "snaps",
                ]
                .iter()
                .map(|s| s.to_string())
                .collect(),
            }];
        });
        let units: Vec<&CheckFinding> = found.iter().filter(|f| f.kind == "unit").collect();
        assert_eq!(units.len(), 2);
        assert_eq!(int_of(units[0], "memory_bytes"), 3145728);
        assert_eq!(text_of(units[1], "load_state"), "not-found");
        assert!(units[1].readings.iter().all(|r| r.name != "memory_bytes"));
        let summary = found.iter().find(|f| f.kind == "summary").unwrap();
        assert_eq!(summary.subject, "desktop");
        assert!(flag_of(summary, "units_read"));
        assert_eq!(text_of(summary, "default_target"), "graphical.target");
        assert_eq!(text_of(summary, "watermark"), "15000");
        assert_eq!(text_of(summary, "swappiness"), "60");
        assert_eq!(list_of(summary, "cmdline"), vec!["quiet", "splash"]);
        assert_eq!(list_of(summary, "snaps"), vec!["core22", "snapd"]);
    }

    #[test]
    fn an_unknown_check_is_unknown_not_silently_skipped() {
        let found = ask(&scratch("what"), &Table::new(&[]), "does_not_exist", |_| {});
        assert_eq!(found[0].status, "unknown");
        assert_eq!(found[0].reason_code, "unknown_check");
    }

    #[test]
    fn the_clock_carries_its_milliseconds_and_how_long_the_request_took() {
        let found = ask(&scratch("clock2"), &Table::new(&[]), "clock", |_| {});
        assert!(int_of(&found[0], "epoch_ms") / 1000 >= int_of(&found[0], "epoch_seconds") - 1);
        assert!(int_of(&found[0], "handled_ms") >= 0);
    }

    #[test]
    fn a_unit_name_is_a_unit_name_and_never_an_option() {
        for good in [
            "spark-pulse-agent.service",
            "user@1000.service",
            "a.b:c_d.timer",
        ] {
            assert!(valid_unit(good), "{good}");
        }
        for bad in [
            "--now.service",
            "-x.service",
            ".service",
            "docker",
            "a b.service",
            "a;b.service",
            "x.service\n",
            "a/b.service",
            "a.mount",
            "-x.path",
        ] {
            assert!(!valid_unit(bad), "{bad}");
        }
        let exec = Table::new(&[]);
        let found = ask(&scratch("badunit"), &exec, "unit", |req| {
            req.unit = "--user.service".to_string();
        });
        assert_eq!(found[0].status, "unknown");
        assert_eq!(found[0].reason_code, "invalid_unit");
    }

    #[test]
    fn a_comma_inside_an_argument_stays_in_its_command() {
        assert_eq!(
            split_commands("/bin/a x,y, /bin/b *,"),
            vec!["/bin/a x,y", "/bin/b *"]
        );
        let listing = "User spark may run the following commands on h:\n    (root) NOPASSWD: /bin/a x,y,\n        /bin/b *\n";
        assert_eq!(listed_commands(listing), vec!["/bin/a x,y", "/bin/b *"]);
        let rendered = "spark ALL=(root) NOPASSWD: /bin/a x,y, /bin/b *\n";
        assert_eq!(expected_commands(rendered), vec!["/bin/a x,y", "/bin/b *"]);
    }

    #[test]
    fn a_listing_that_escapes_an_equals_sign_still_grants_the_tuning_drop_in() {
        // sudo -l on a GB10 prints the sysctl lines with `\=`, as sudoers escapes
        // them; the rendered drop-in has a plain `=`. Both read the same.
        let listing = "User spark may run the following commands on h:\n    (root) NOPASSWD: /usr/sbin/sysctl -w vm.watermark_boost_factor\\=0\n    (root) NOPASSWD: /bin/a x\\,y, /bin/b c\\:d\n";
        assert_eq!(
            listed_commands(listing),
            vec![
                "/usr/sbin/sysctl -w vm.watermark_boost_factor=0",
                "/bin/a x,y",
                "/bin/b c:d"
            ]
        );
        let tuning = crate::render::sudoers("tuning", "spark").unwrap();
        let mut listing = String::from("User spark may run the following commands on h:\n");
        for command in expected_commands(&tuning) {
            let escaped = command.replace('=', "\\=");
            listing.push_str(&format!("    (root) NOPASSWD: {escaped}\n"));
        }
        let listed = listed_commands(&listing);
        assert!(expected_commands(&tuning)
            .iter()
            .all(|c| listed.contains(c)));
    }

    /// An exec that does not finish until another is running beside it (or
    /// five seconds pass): the most that ran at once is what a test reads, so
    /// "side by side" does not rest on a stopwatch a busy machine can beat.
    #[derive(Default)]
    struct Overlapping {
        live: std::sync::atomic::AtomicUsize,
        most: std::sync::atomic::AtomicUsize,
    }
    impl Exec for Overlapping {
        fn run(&self, _program: &str, _args: &[&str], _timeout: Duration) -> Ran {
            use std::sync::atomic::Ordering::SeqCst;
            let now = self.live.fetch_add(1, SeqCst) + 1;
            self.most.fetch_max(now, SeqCst);
            let give_up = Instant::now() + Duration::from_secs(5);
            while self.live.load(SeqCst) < 2 && Instant::now() < give_up {
                std::thread::sleep(Duration::from_millis(2));
            }
            self.most.fetch_max(self.live.load(SeqCst), SeqCst);
            std::thread::sleep(Duration::from_millis(20));
            self.live.fetch_sub(1, SeqCst);
            Ran {
                code: -1,
                timed_out: true,
                ..Ran::default()
            }
        }
    }

    struct Hangs;
    impl Exec for Hangs {
        fn run(&self, _program: &str, _args: &[&str], timeout: Duration) -> Ran {
            std::thread::sleep(timeout.min(Duration::from_millis(400)));
            Ran {
                code: -1,
                timed_out: true,
                ..Ran::default()
            }
        }
    }

    #[test]
    fn a_ping_that_timed_out_is_a_typed_timeout() {
        let root = scratch("pingto");
        let host = Host::for_tests(&root);
        let identity = Identity::default();
        let addresses = Cidrs(BTreeMap::new());
        let env = Env {
            host: &host,
            exec: &Hangs,
            identity: &identity,
            addresses: &addresses,
        };
        let found = fabric_peers(&env, &["192.168.100.12".to_string()]);
        assert_eq!(found[1].status, "unknown");
        assert_eq!(found[1].reason_code, "timeout");
    }

    #[test]
    fn a_slow_read_does_not_cost_the_others_and_says_it_did_not_finish() {
        let root = scratch("deadline");
        let host = Host::for_tests(&root);
        let identity = Identity::default();
        let addresses = Cidrs(BTreeMap::new());
        let env = Env {
            host: &host,
            exec: &Hangs,
            identity: &identity,
            addresses: &addresses,
        };
        let req = Diagnose {
            tier: "full".to_string(),
            checks: vec!["docker_socket".to_string(), "clock".to_string()],
            ..Default::default()
        };
        let started = Instant::now();
        let reply = run_within(&req, &env, Duration::from_millis(100));
        assert!(started.elapsed() < Duration::from_secs(5));
        let by = |name: &str| reply.findings.iter().find(|f| f.check == name).unwrap();
        assert_eq!(by("docker_socket").status, "unknown");
        assert_eq!(by("docker_socket").reason_code, "deadline");
        assert_eq!(by("clock").status, "ok");
    }

    #[test]
    fn the_checks_run_side_by_side_not_one_after_another() {
        let root = scratch("parallel");
        let host = Host::for_tests(&root);
        let identity = Identity::default();
        let addresses = Cidrs(BTreeMap::new());
        let overlap = Overlapping::default();
        let env = Env {
            host: &host,
            exec: &overlap,
            identity: &identity,
            addresses: &addresses,
        };
        let req = Diagnose {
            tier: "full".to_string(),
            checks: vec![
                "docker_socket".to_string(),
                "agent_privilege".to_string(),
                "fabric_peers".to_string(),
            ],
            peers: vec!["192.168.100.12".to_string(), "192.168.100.13".to_string()],
            ..Default::default()
        };
        let reply = run(&req, &env);
        // Run one after another, no exec would ever see another running.
        assert!(overlap.most.load(std::sync::atomic::Ordering::SeqCst) >= 2);
        assert!(reply.findings.len() >= 5);
    }

    #[cfg(unix)]
    #[test]
    fn a_cache_that_is_a_link_is_counted_where_it_points() {
        let root = scratch("linkroot");
        fs::create_dir_all(root.join("elsewhere/cache")).unwrap();
        write(&root, "/elsewhere/cache/file", "x");
        fs::create_dir_all(root.join("home/spark/.cache")).unwrap();
        std::os::unix::fs::symlink(
            root.join("elsewhere/cache"),
            root.join("home/spark/.cache/vllm"),
        )
        .unwrap();
        let me = fs::metadata(root.join("elsewhere/cache")).unwrap().uid();
        let host = Host::for_tests(&root);
        let deadline = Instant::now() + Duration::from_secs(5);
        assert_eq!(
            foreign_count(&host, "/home/spark/.cache/vllm", me + 1, deadline),
            Ok(counted(2))
        );
    }

    fn counted(count: u64) -> Counted {
        Counted {
            count,
            lower_bound: false,
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_directory_the_agent_may_not_enter_is_counted_and_the_walk_goes_on() {
        use std::os::unix::fs::PermissionsExt;
        let root = scratch("denied");
        fs::create_dir_all(root.join("d/locked")).unwrap();
        fs::create_dir_all(root.join("d/open")).unwrap();
        write(&root, "/d/open/file", "x");
        fs::set_permissions(root.join("d/locked"), fs::Permissions::from_mode(0o000)).unwrap();
        let me = fs::metadata(root.join("d")).unwrap().uid();
        let host = Host::for_tests(&root);
        let deadline = Instant::now() + Duration::from_secs(5);
        // Everything is foreign to the walker: d, locked, open, file.
        let found = foreign_count(&host, "/d", me + 1, deadline);
        fs::set_permissions(root.join("d/locked"), fs::Permissions::from_mode(0o755)).unwrap();
        if me == 0 {
            return; // root enters anything: nothing to refuse
        }
        assert_eq!(
            found,
            Ok(Counted {
                count: 4,
                lower_bound: true
            })
        );
    }

    #[test]
    fn the_cap_is_met_while_a_directory_is_still_being_listed() {
        let root = scratch("innercap");
        fs::create_dir_all(root.join("d")).unwrap();
        for i in 0..(FOREIGN_ENTRY_CAP + 50) {
            fs::write(root.join(format!("d/f{i}")), "").unwrap();
        }
        let me = fs::metadata(root.join("d")).unwrap().uid();
        let host = Host::for_tests(&root);
        let deadline = Instant::now() + Duration::from_secs(30);
        assert_eq!(
            foreign_count(&host, "/d", me + 1, deadline),
            Ok(counted(FOREIGN_ENTRY_CAP + 1))
        );
        // And an expired deadline is met inside the listing, not after it.
        assert_eq!(
            foreign_count(&host, "/d", me + 1, Instant::now() - Duration::from_secs(1)),
            Ok(Counted {
                count: 1,
                lower_bound: true
            })
        );
        // Nothing seen before the time ran out is unread, not a floor of zero.
        assert_eq!(
            foreign_count(&host, "/d", me, Instant::now() - Duration::from_secs(1)),
            Err(Unread::Time)
        );
    }

    #[test]
    fn only_paths_under_the_home_without_a_climb_are_asked_about() {
        for good in ["~/.cache/vllm", "~/.config/spark-pulse/agent", "~/a/b.c"] {
            assert!(confined(good), "{good}");
        }
        for bad in [
            "/etc",
            "/home/other/.cache",
            "~",
            "~/",
            "~/../etc",
            "~/a/../../etc",
            "~root/x",
            "~/a//b",
            "cache",
            "",
        ] {
            assert!(!confined(bad), "{bad}");
        }
        let exec = Table::new(&[]);
        let found = ask(&scratch("refuse"), &exec, "engine_caches", |req| {
            req.cache_dirs = vec!["/etc".to_string(), "~/../x".to_string()];
        });
        assert_eq!(found[1].status, "unknown");
        assert_eq!(found[1].reason_code, "refused_path");
        assert_eq!(found[2].reason_code, "refused_path");
        let disk = ask(&scratch("refuse-disk"), &exec, "agent_disk", |req| {
            req.identity_dirs = vec!["/etc".to_string()];
        });
        // `~` is the only candidate left and the fixture has no such home.
        assert_eq!(disk[0].status, "unknown");
        assert_eq!(disk[0].reason_code, "refused_path");
    }

    #[test]
    fn groups_come_from_the_name_service_not_from_etc_group() {
        // This process's own primary group is always known to the name service.
        let egid = unsafe { libc::getegid() } as u32;
        let name = nss_group_name(egid).expect("the effective group has a name");
        assert!(!name.is_empty());
        assert!(nss_group_name(u32::MAX - 7).is_none());
        // The account's groups list the primary one first and nothing twice.
        let user = std::env::var("USER").unwrap_or_default();
        if !user.is_empty() {
            let gids = nss_account_gids(&user).unwrap();
            if !gids.is_empty() {
                let unique: std::collections::BTreeSet<_> = gids.iter().collect();
                assert_eq!(unique.len(), gids.len());
            }
        }
        assert!(nss_account_gids("no such user \u{1}").is_none());
        // And the finding names what the identity says, whatever /etc/group says.
        let root = scratch("nss");
        write(&root, "/etc/group", "spark:x:1000:\ndocker:x:27:\n");
        let found = ask(&root, &Table::new(&[]), "docker_socket", |_| {});
        assert_eq!(list_of(&found[0], "groups"), vec!["spark", "docker"]);
        assert_eq!(
            list_of(&found[0], "account_groups"),
            vec!["spark", "docker", "adm"]
        );
    }

    fn with_host(
        host: &Host,
        identity: &Identity,
        check: &str,
        dirs: &[&str],
    ) -> Vec<CheckFinding> {
        let addresses = Cidrs(BTreeMap::new());
        let exec = Table::new(&[]);
        let env = Env {
            host,
            exec: &exec,
            identity,
            addresses: &addresses,
        };
        let req = Diagnose {
            tier: "full".to_string(),
            checks: vec![check.to_string()],
            cache_dirs: dirs.iter().map(|d| d.to_string()).collect(),
            identity_dirs: dirs.iter().map(|d| d.to_string()).collect(),
            ..Default::default()
        };
        run(&req, &env).findings
    }

    #[test]
    fn an_absolute_cache_is_read_when_it_is_no_system_path_and_the_agent_owns_it() {
        let root = scratch("abscache");
        write(&root, "/mnt/nvme/hf/hub/blob", "x");
        let host = Host::for_tests(&root);
        let me = unsafe { libc::geteuid() };
        assert_eq!(engine_bound("/mnt/nvme/hf", &host, me), Ok(()));
        // Owned by someone else, absent, or not a clean path: refused with a reason.
        assert_eq!(
            engine_bound("/mnt/nvme/hf", &host, me + 1),
            Err("not_owned")
        );
        assert_eq!(engine_bound("/mnt/nvme/none", &host, me), Ok(()));
        // A cache not made yet is judged by its nearest existing ancestor,
        // however many levels up that is, and refused when it is not the
        // agent's own.
        assert_eq!(engine_bound("/mnt/nvme/new/deeper/hf", &host, me), Ok(()));
        // An ancestor that is a link to a directory is followed: a mount point
        // reached through a link is a normal parent.
        std::os::unix::fs::symlink(root.join("mnt/nvme"), root.join("mnt/linked")).unwrap();
        assert_eq!(engine_bound("/mnt/linked/new/hf", &host, me), Ok(()));
        // The nearest existing ancestor being a file, not a directory, refuses.
        write(&root, "/mnt/afile", "x");
        assert_eq!(
            engine_bound("/mnt/afile/new/hf", &host, me),
            Err("not_owned")
        );
        assert_eq!(engine_bound("/mnt/../etc", &host, me), Err("refused_path"));
        for system in [
            "/",
            "/etc",
            "/etc/ssl",
            "/usr/lib",
            "/bin",
            "/sbin",
            "/lib64",
            "/libx",
            "/boot",
            "/proc",
            "/sys",
            "/dev",
            "/run/user",
            "/var",
            "/var/log",
        ] {
            assert!(system_path(system), "{system}");
            assert_eq!(
                engine_bound(system, &host, me),
                Err("refused_path"),
                "{system}"
            );
        }
        assert!(!system_path("/var/lib/spark-pulse/x"));
        assert!(!system_path("/mnt/nvme/hf"));
        let identity = Identity {
            uid: me,
            ..Identity::default()
        };
        let found = with_host(&host, &identity, "engine_caches", &["/mnt/nvme/hf", "/etc"]);
        assert_eq!(found[1].status, "ok");
        assert_eq!(int_of(&found[1], "count"), 0);
        assert_eq!(found[2].status, "unknown");
        assert_eq!(found[2].reason_code, "refused_path");
    }

    #[test]
    fn an_empty_home_is_unknown_not_a_pass() {
        let root = scratch("nohome");
        let mut host = Host::for_tests(&root);
        host.home = std::path::PathBuf::new();
        let identity = Identity::default();
        for check in ["engine_caches", "agent_disk"] {
            let found = with_host(&host, &identity, check, &["~/.cache/vllm"]);
            assert_eq!(found[0].status, "unknown", "{check}");
            assert_eq!(found[0].reason_code, "no_home", "{check}");
        }
    }

    #[test]
    fn the_system_identity_directory_is_allowed_and_the_user_is_read_cheaply() {
        assert!(identity_dir(SYSTEM_IDENTITY));
        assert!(!identity_dir("/var/lib/other"));
        let root = scratch("sysid");
        write(&root, "/var/lib/spark-pulse/agent/x", "1");
        let host = Host::for_tests(&root);
        let identity = Identity {
            user: "spark".to_string(),
            uid: 1000,
            account_gids: vec![1000, 27],
            account_read: true,
            group_names: BTreeMap::from([(1000, "spark".to_string()), (27, "docker".to_string())]),
            ..Identity::default()
        };
        let disk = with_host(&host, &identity, "agent_disk", &[SYSTEM_IDENTITY]);
        assert_eq!(disk[0].status, "ok");
        assert_eq!(text_of(&disk[0], "path"), SYSTEM_IDENTITY);
        let who = with_host(&host, &identity, "agent_identity", &[]);
        assert_eq!(text_of(&who[0], "user"), "spark");
        assert_eq!(int_of(&who[0], "uid"), 1000);
        // The groups a group repair confirms itself from, with no docker probe.
        assert!(flag_of(&who[0], "account_groups_read"));
    }

    #[test]
    fn groups_that_could_not_be_read_are_reported_as_unread() {
        let root = scratch("unread");
        let host = Host::for_tests(&root);
        let identity = Identity {
            user: "spark".to_string(),
            account_read: false,
            ..Identity::default()
        };
        let found = with_host(&host, &identity, "docker_socket", &[]);
        assert!(!flag_of(&found[0], "account_groups_read"));
    }

    #[test]
    fn the_first_netdev_is_the_first_in_sorted_order() {
        let root = scratch("netdev");
        for name in ["enp9s0", "enp1s0f0np0", "enp5s0"] {
            fs::create_dir_all(
                root.join(format!("sys/class/infiniband/rocep1s0f0/device/net/{name}")),
            )
            .unwrap();
        }
        let host = Host::for_tests(&root);
        assert_eq!(netdev_of(&host, "rocep1s0f0"), "enp1s0f0np0");
        assert_eq!(netdev_of(&host, "absent"), "");
    }
}

#[cfg(test)]
mod gpu_tests {
    use super::*;

    #[test]
    fn a_driver_row_that_is_not_reported_is_empty_never_zero() {
        let (driver, names) = parse_driver_rows("580.95.05, NVIDIA GB10\n");
        assert_eq!(driver, "580.95.05");
        assert_eq!(names, vec!["NVIDIA GB10"]);
        let (driver, names) = parse_driver_rows("[N/A], [N/A]\n");
        assert_eq!(driver, "");
        assert!(names.is_empty());
        let (driver, names) = parse_driver_rows(
            "550.120, NVIDIA GeForce RTX 3060\n550.120, NVIDIA GeForce RTX 3060\n",
        );
        assert_eq!(driver, "550.120");
        assert_eq!(names.len(), 1);
    }

    #[test]
    fn the_proc_file_names_the_driver_when_nvidia_smi_cannot() {
        let text = "NVRM version: NVIDIA UNIX Open Kernel Module for aarch64  580.95.05  Release Build  (dvs-builder@U22-I3-B03-04-2)  Wed Sep 3 2025\nGCC version:  gcc version 13.3.0";
        assert_eq!(parse_proc_driver(text), "580.95.05");
        assert_eq!(parse_proc_driver(""), "");
    }

    #[test]
    fn persistence_is_enabled_disabled_or_not_reported() {
        assert_eq!(parse_persistence("Enabled\n"), "enabled");
        assert_eq!(parse_persistence("enabled\nENABLED\n"), "enabled");
        assert_eq!(parse_persistence("Enabled\nDisabled\n"), "disabled");
        assert_eq!(parse_persistence("disabled\n[N/A]\n"), "disabled");
        assert_eq!(parse_persistence("[N/A]\n"), "not_reported");
        assert_eq!(parse_persistence("Enabled\n[N/A]\n"), "not_reported");
        assert_eq!(parse_persistence("[N/A]\nEnabled\n"), "not_reported");
        assert_eq!(parse_persistence("Unknown Error\n"), "not_reported");
        assert_eq!(parse_persistence(""), "");
        assert_eq!(parse_persistence("\n  \n"), "");
    }

    #[test]
    fn the_cdi_spec_names_the_driver_it_was_made_for() {
        let spec = "containerEdits:\n  mounts:\n  - hostPath: /usr/lib/aarch64-linux-gnu/libcuda.so.580.95.05\n";
        assert_eq!(cdi_driver_version(spec), "580.95.05");
        assert_eq!(cdi_driver_version("libcuda.so.1\n"), "");
        assert_eq!(cdi_driver_version("nothing"), "");
    }

    #[test]
    fn the_toolkit_version_is_the_text_after_version() {
        assert_eq!(
            parse_ctk_version("NVIDIA Container Toolkit CLI version 1.18.0\ncommit: abc\n"),
            "1.18.0"
        );
        assert_eq!(parse_ctk_version(""), "");
    }

    #[test]
    fn xid_lines_carry_their_code_and_the_journals_time() {
        let log = "2026-12-07T10:00:00+0000 spark kernel: NVRM: Xid (PCI:0000:0f:00): 79, pid=4000, name=python, channel 0x1\n\
                   2026-12-07T10:00:01+0000 spark kernel: unrelated\n\
                   2026-12-07T10:05:00+0000 spark kernel: NVRM: Xid (PCI:0000:0f:00): 13, Graphics Exception\n";
        assert_eq!(
            parse_xid_lines(log),
            vec!["79|2026-12-07T10:00:00+0000", "13|2026-12-07T10:05:00+0000"]
        );
        assert!(parse_xid_lines("NVRM: Xid (PCI:0000:0f:00): oops\n").is_empty());
    }
}
