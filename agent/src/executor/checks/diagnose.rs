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

/// The tier of each read: `light` runs on every sweep, `full` on demand.
fn tier_of(check: &str) -> &'static str {
    match check {
        "agent_privilege" | "fabric_peers" => "full",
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
}

impl Ran {
    pub fn ok(&self) -> bool {
        self.code == 0 && !self.timed_out
    }
}

/// The few programs the reads exec, by argv. The real one runs them bounded; the
/// tests answer from a table.
pub trait Exec {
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
                ..Ran::default()
            },
            Ok(output) if output.timed_out() => Ran {
                code: -1,
                stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
                stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
                timed_out: true,
            },
            Ok(output) => Ran {
                code: output.status.and_then(|s| s.code()).unwrap_or(-1),
                stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
                stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
                timed_out: false,
            },
        }
    }
}

/// Who the agent is, as the node's own files say.
#[derive(Debug, Clone, Default)]
pub struct Identity {
    pub user: String,
    pub uid: u32,
    /// The effective gid, then the supplementary ones: what `id -G` prints.
    pub gids: Vec<u32>,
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
        }
    }
}

/// Where the interface addresses come from: `getifaddrs` for real, a table in
/// the tests.
pub trait Addresses {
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

/// Answer a `Diagnose` request.
pub fn run(req: &Diagnose, env: &Env) -> Diagnosis {
    let mut reply = Diagnosis::default();
    for check in &req.checks {
        if req.tier == "light" && tier_of(check) == "full" {
            continue;
        }
        match check.as_str() {
            "unit" => reply.findings.push(unit(env, &req.unit)),
            "linger" => reply.findings.push(linger(env, &req.unit)),
            "docker_socket" => reply.findings.push(docker_socket(env)),
            "agent_disk" => reply.findings.push(agent_disk(env, &req.identity_dirs)),
            "clock" => reply.findings.push(clock()),
            "agent_privilege" => reply.findings.push(agent_privilege(env)),
            "fabric" => reply.findings.extend(fabric(env)),
            "fabric_counters" => reply.findings.push(fabric_counters(env, &req.counters)),
            "versions" => reply.findings.push(versions(env)),
            "fabric_peers" => reply.findings.extend(fabric_peers(env, &req.peers)),
            "engine_caches" => reply.findings.extend(engine_caches(env, &req.cache_dirs)),
            "tunings" => reply.findings.extend(tunings(env, &req.tunings)),
            other => reply.findings.push(finding(
                other,
                "doctor",
                UNKNOWN,
                "unknown_check",
                "",
                vec![],
            )),
        }
    }
    reply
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

// -- unit and linger -----------------------------------------------------------

/// The agent's own unit under both managers: ``active`` and ``enabled`` for the
/// user's and for the system's. Which scope it lives in is not known here.
fn unit(env: &Env, unit: &str) -> CheckFinding {
    let user_active = systemctl(env, &["--user", "is-active", unit]);
    let user_enabled = systemctl(env, &["--user", "is-enabled", unit]);
    let system_active = systemctl(env, &["is-active", unit]);
    let system_enabled = systemctl(env, &["is-enabled", unit]);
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
    let user_active = systemctl(env, &["--user", "is-active", unit]);
    let system_active = systemctl(env, &["is-active", unit]);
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

fn docker_socket(env: &Env) -> CheckFinding {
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
    let state = systemctl(env, &["is-active", "docker"]);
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
    let (groups, account) = group_names(env);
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
        ],
    )
}

/// `(the running process's group names, the account's group names)`: what
/// `id -nG` and `id -nG <user>` print. The two differ after a `usermod -aG` that
/// the running manager has not picked up.
fn group_names(env: &Env) -> (Vec<String>, Vec<String>) {
    let table: Vec<(String, u32, Vec<String>)> = env
        .host
        .read("/etc/group")
        .unwrap_or_default()
        .lines()
        .filter_map(|line| {
            let mut fields = line.split(':');
            let name = fields.next()?.to_string();
            let _ = fields.next()?;
            let gid = fields.next()?.parse().ok()?;
            let members = fields
                .next()
                .unwrap_or("")
                .split(',')
                .filter(|m| !m.is_empty())
                .map(str::to_string)
                .collect();
            Some((name, gid, members))
        })
        .collect();
    let name_of = |gid: u32| {
        table
            .iter()
            .find(|(_, g, _)| *g == gid)
            .map(|(n, _, _)| n.clone())
    };
    let process = env
        .identity
        .gids
        .iter()
        .filter_map(|g| name_of(*g))
        .collect();
    let primary: Option<u32> = env.host.read("/etc/passwd").and_then(|passwd| {
        passwd.lines().find_map(|line| {
            let f: Vec<&str> = line.split(':').collect();
            (f.first() == Some(&env.identity.user.as_str()))
                .then(|| f.get(3).and_then(|g| g.parse().ok()))
                .flatten()
        })
    });
    let mut account: Vec<String> = primary.and_then(name_of).into_iter().collect();
    for (name, _, members) in &table {
        if members.contains(&env.identity.user) && !account.contains(name) {
            account.push(name.clone());
        }
    }
    (process, account)
}

// -- disk and clock ------------------------------------------------------------

/// Free bytes where the agent keeps its identity: the first of the directories
/// that exists, else `$HOME`.
fn agent_disk(env: &Env, dirs: &[String]) -> CheckFinding {
    let home = env.host.home.clone();
    for dir in dirs.iter().map(String::as_str).chain(std::iter::once("~")) {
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
                vec![int("free_bytes", available), text("path", expanded)],
            );
        }
    }
    unreadable("agent_disk", "unmeasured")
}

fn clock() -> CheckFinding {
    match std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) {
        Ok(now) => read_ok("clock", vec![int("epoch_seconds", now.as_secs())]),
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
    let mut expected_kinds = Vec::new();
    for (kind, _) in crate::render::DROPINS {
        expected_kinds.push(kind.to_string());
        let commands = crate::render::sudoers(kind, "agent")
            .map(|t| expected_commands(&t))
            .unwrap_or_default();
        if !commands.iter().all(|c| listed.contains(c)) {
            missing.push(kind.to_string());
        }
    }
    read_ok(
        "agent_privilege",
        vec![
            flag("is_root", is_root),
            flag("blocked", blocked),
            flag("all", all),
            list("missing", &missing),
            list("dropins", &expected_kinds),
        ],
    )
}

/// The literal commands a rendered drop-in grants.
pub fn expected_commands(rendered: &str) -> Vec<String> {
    let mut commands = Vec::new();
    for line in rendered.lines() {
        if line.trim_start().starts_with('#') {
            continue;
        }
        if let Some((_, spec)) = line.split_once("NOPASSWD:") {
            commands.extend(
                spec.split(", ")
                    .map(|c| c.trim().to_string())
                    .filter(|c| !c.is_empty()),
            );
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
            for command in spec.split(',') {
                let command = command.split_whitespace().collect::<Vec<_>>().join(" ");
                if !command.is_empty() {
                    listed.push(command);
                }
            }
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
        let netdev = fs::read_dir(env.host.at(format!("{base}/device/net")))
            .ok()
            .and_then(|mut d| d.next())
            .and_then(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .unwrap_or_default();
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
    let mut findings = vec![read_ok("fabric_peers", vec![])];
    for peer in peers.iter().take(MAX_PEERS) {
        if peer.parse::<std::net::Ipv4Addr>().is_err() {
            continue;
        }
        let ran = env.exec.run(
            "ping",
            &[
                "-c", "3", "-W", "2", "-w", "6", "-M", "do", "-s", "8972", peer,
            ],
            PING_TIMEOUT,
        );
        let message = first_line(if ran.stderr.trim().is_empty() {
            &ran.stdout
        } else {
            &ran.stderr
        });
        findings.push(finding(
            "fabric_peers",
            "peer",
            OK,
            "read",
            peer,
            vec![int("code", ran.code), text("message", message)],
        ));
    }
    findings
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
        let netdev = fs::read_dir(env.host.at(IB_ROOT))
            .ok()
            .and_then(|d| {
                let mut names: Vec<String> = d
                    .flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .collect();
                names.sort();
                names.into_iter().find_map(|device| {
                    fs::read_dir(env.host.at(format!("{IB_ROOT}/{device}/device/net")))
                        .ok()?
                        .flatten()
                        .map(|e| e.file_name().to_string_lossy().into_owned())
                        .next()
                })
            })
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

// -- engine caches -------------------------------------------------------------

/// How many entries under `dir` are not owned by `uid`, counting up to
/// `FOREIGN_ENTRY_CAP + 1`. The walk does not follow symlinks (a symlink is
/// judged by its own owner) and does not cross filesystems. `None` when the
/// budget ran out.
fn foreign_count(host: &Host, dir: &str, uid: u32, deadline: Instant) -> Option<u64> {
    let root = host.at(dir);
    let Ok(meta) = fs::symlink_metadata(&root) else {
        return Some(0);
    };
    let device = meta.dev();
    let cap = FOREIGN_ENTRY_CAP + 1;
    let mut count = 0u64;
    let mut stack = vec![(root, meta)];
    while let Some((path, meta)) = stack.pop() {
        if meta.uid() != uid {
            count += 1;
            if count >= cap {
                return Some(cap);
            }
        }
        if Instant::now() > deadline {
            return None;
        }
        if !meta.is_dir() || meta.dev() != device {
            continue;
        }
        let Ok(entries) = fs::read_dir(&path) else {
            continue;
        };
        for entry in entries.flatten() {
            if let Ok(child) = fs::symlink_metadata(entry.path()) {
                stack.push((entry.path(), child));
            }
        }
    }
    Some(count)
}

fn engine_caches(env: &Env, dirs: &[String]) -> Vec<CheckFinding> {
    let mut findings = vec![read_ok(
        "engine_caches",
        vec![text("user", env.identity.user.clone())],
    )];
    let deadline = Instant::now() + WALK_BUDGET;
    for dir in dirs {
        let expanded = expand_home(dir, &env.host.home);
        match foreign_count(env.host, &expanded, env.identity.uid, deadline) {
            Some(count) => findings.push(finding(
                "engine_caches",
                "dir",
                OK,
                "read",
                dir,
                vec![int("count", count)],
            )),
            None => findings.push(finding(
                "engine_caches",
                "dir",
                UNKNOWN,
                "timeout",
                dir,
                vec![],
            )),
        }
    }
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
        if !tuning.units.is_empty() {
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
    fn the_unit_is_read_under_both_managers() {
        let exec = Table::new(&[
            (
                "systemctl --user is-active spark-pulse-agent.service",
                0,
                "active\n",
                "",
            ),
            (
                "systemctl --user is-enabled spark-pulse-agent.service",
                0,
                "enabled\n",
                "",
            ),
            (
                "systemctl is-active spark-pulse-agent.service",
                3,
                "inactive\n",
                "",
            ),
            (
                "systemctl is-enabled spark-pulse-agent.service",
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
                "systemctl --user is-active spark-pulse-agent.service",
                0,
                "active\n",
                "",
            ),
            (
                "systemctl is-active spark-pulse-agent.service",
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
            ("systemctl is-active docker", 3, "failed\n", ""),
            (
                "journalctl -u docker --no-pager -n 20",
                0,
                "dockerd: initializing buildkit: invalid database\n",
                "",
            ),
        ]);
        let root = scratch("docker");
        write(
            &root,
            "/etc/group",
            "spark:x:1000:\ndocker:x:27:spark\nadm:x:4:spark\n",
        );
        write(
            &root,
            "/etc/passwd",
            "spark:x:1000:1000::/home/spark:/bin/bash\n",
        );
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
            ("systemctl is-active docker", 0, "active\n", ""),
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
            req.identity_dirs = vec![
                "/nowhere/identity".to_string(),
                "/home/spark/.local".to_string(),
            ];
        });
        assert!(int_of(&found[0], "free_bytes") > 0);
        assert_eq!(text_of(&found[0], "path"), "/home/spark/.local");
        let none = ask(
            &scratch("disk-none"),
            &Table::new(&[]),
            "agent_disk",
            |req| {
                req.identity_dirs = vec!["/nowhere".to_string()];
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

    const LISTING_HEAD: &str = "User spark may run the following commands on dgx:\n";

    fn all_dropin_commands() -> Vec<String> {
        crate::render::DROPINS
            .iter()
            .flat_map(|(kind, _)| {
                expected_commands(&crate::render::sudoers(kind, "agent").unwrap())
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
        let exec = Table::new(&[("sudo -n -l", 0, &listing, "")]);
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
        let nmcli = expected_commands(&crate::render::sudoers("nmcli", "agent").unwrap());
        let listing = format!("{LISTING_HEAD}    (root) NOPASSWD: {}\n", nmcli.join(", "));
        let exec = Table::new(&[("sudo -n -l", 0, &listing, "")]);
        let found = ask(&scratch("sudo-partial"), &exec, "agent_privilege", |_| {});
        assert_eq!(list_of(&found[0], "missing"), vec!["memory", "tuning"]);
    }

    #[test]
    fn unrestricted_sudo_grants_every_command() {
        let listing = format!("{LISTING_HEAD}    (ALL : ALL) NOPASSWD: ALL\n");
        let exec = Table::new(&[("sudo -n -l", 0, &listing, "")]);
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
            Some(0)
        );
        assert_eq!(
            foreign_count(&host, "/home/spark/.cache/vllm", me + 1, deadline),
            Some(3)
        );
        assert_eq!(
            foreign_count(&host, "/home/spark/.cache/absent", me, deadline),
            Some(0)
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
        assert_eq!(foreign_count(&host, "/d", me + 1, deadline), Some(41));
    }

    #[test]
    fn a_clean_up_reads_its_units_and_what_else_it_asked_for() {
        let shown = "Id=bluetooth.service\nLoadState=loaded\nUnitFileState=enabled\nActiveState=active\nMemoryCurrent=3145728\n\n\
                     Id=cups.service\nLoadState=not-found\nUnitFileState=\nActiveState=inactive\nMemoryCurrent=[not set]\n";
        let exec = Table::new(&[
            (
                "systemctl show -p Id -p LoadState -p UnitFileState -p ActiveState -p MemoryCurrent bluetooth.service cups.service",
                0,
                shown,
                "",
            ),
            ("systemctl get-default", 0, "graphical.target\n", ""),
            ("snap list", 0, "Name Version\ncore22 1\nsnapd 2\n", ""),
        ]);
        let root = scratch("tuning");
        write(&root, "/proc/sys/vm/watermark_boost_factor", "15000\n");
        write(&root, "/proc/cmdline", "quiet splash\n");
        let found = ask(&root, &exec, "tunings", |req| {
            req.tunings = vec![TuningRead {
                id: "desktop".to_string(),
                units: vec!["bluetooth.service".to_string(), "cups.service".to_string()],
                also: ["default_target", "watermark", "cmdline", "snaps"]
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
        assert_eq!(list_of(summary, "cmdline"), vec!["quiet", "splash"]);
        assert_eq!(list_of(summary, "snaps"), vec!["core22", "snapd"]);
    }

    #[test]
    fn an_unknown_check_is_unknown_not_silently_skipped() {
        let found = ask(&scratch("what"), &Table::new(&[]), "does_not_exist", |_| {});
        assert_eq!(found[0].status, "unknown");
        assert_eq!(found[0].reason_code, "unknown_check");
    }
}
