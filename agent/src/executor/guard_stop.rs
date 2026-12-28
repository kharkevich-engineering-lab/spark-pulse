//! Stopping a run before it freezes its node: the guard's `stop` mode.
//!
//! This is new and opt-in. The guard's `warn` says so while it can still be
//! heard; `stop` also asks one of our own containers to exit, because on a
//! unified-memory node the kernel's OOM killer acts too late or never.
//!
//! What it may and may not do, in the order the design fixed it:
//!
//! * **Only our containers.** A candidate carries `spark-pulse.managed=true`
//!   and a `spark-pulse.deployment` label. Another install's container, or one
//!   with no labels, is never a candidate, and when the biggest user of memory
//!   is not one of ours nothing is stopped: the event names its command, pid
//!   and size and leaves the decision to a person.
//! * **Which one.** A run that is *loading* (young, and its memory is
//!   growing) first, the latest started; else the one whose memory grew most
//!   in the last 30 s, ties to the latest start. Never "the largest": that is
//!   the serving run that has been right all along.
//! * **How.** SIGKILL is a raw write to the runtime's socket, `POST
//!   /containers/{id}/kill?signal=SIGKILL`, on a connection opened a second
//!   earlier with the request already formatted: the guard's thread does one
//!   `write` and allocates nothing. SIGTERM goes to the engine's own
//!   processes (see [`Armed`]: a container's process 1 ignores it). If the
//!   runtime cannot be reached over a unix socket, the guard says it can only
//!   warn.
//! * **How hard.** SIGTERM at the stop. Then up to 20 s for a serving run
//!   (5 s for one still loading), unless memory keeps falling. SIGKILL
//!   earlier only under 0.5 GiB available or a full-stall average over 50%.
//!   The event says which happened, and the GPU is settled after a SIGKILL.
//!
//! Everything here that is not the final `write` runs on the writer's thread,
//! which may wait on the runtime, on `/proc` and on the disk as long as it
//! likes. The decision itself ([`Stopper`]) is a pure function of samples.

use std::collections::{HashMap, VecDeque};
use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::Value;

use super::guard::{top_process, Sample};
use super::labels;

const GIB: u64 = 1024 * 1024 * 1024;

/// How long after the warn's time of 15 s memory must still be short before a
/// stop (the warn itself is 15 s of short memory plus pressure).
pub const STOP_AFTER_WARN_MS: u64 = 10_000;
/// The wait for a serving run to exit on SIGTERM.
pub const GRACE_SERVING_MS: u64 = 20_000;
/// The wait for a run that is still loading: it holds nothing worth saving.
pub const GRACE_LOADING_MS: u64 = 5_000;
/// SIGKILL at once under this much available memory.
pub const KILL_BELOW_BYTES: u64 = GIB / 2;
/// SIGKILL at once above this full-stall average.
pub const KILL_PSI_FULL_AVG10: f64 = 50.0;
/// After a SIGTERM, memory that has fallen by a quarter of the floor more in
/// this long is still falling: the wait is over.
pub const STILL_FALLING_AFTER_MS: u64 = 3_000;
/// One stop at most this often: the next candidate needs the last to be gone.
pub const COOLDOWN_MS: u64 = 30_000;

/// The window the fall rate is read over, and the least samples it needs.
pub const RATE_WINDOW_MS: u64 = 2_000;
const RATE_MIN_SPAN_MS: u64 = 1_000;
const RATE_MIN_SAMPLES: usize = 4;
const RATE_HISTORY: usize = 24;
/// A run still loading may be stopped before the usual hold when memory is
/// under the floor, falling, and would end within this many seconds at the
/// rate it falls now. A load that never goes under the floor is never stopped
/// by it, however fast it falls.
pub const FAST_END_S: f64 = 3.0;
/// Samples in a row that must say so.
const FAST_SAMPLES: u32 = 2;

/// A run is loading while it is younger than this and its memory is growing.
pub const LOADING_AGE_S: u64 = 20 * 60;
/// Growth over the window that counts as growing.
pub const LOADING_GROWTH_BYTES: u64 = 512 * 1024 * 1024;
/// The window growth is measured over.
pub const GROWTH_WINDOW_MS: u64 = 30_000;

/// How the stop is timed; tests shorten it.
#[derive(Debug, Clone, Copy)]
pub struct StopRules {
    pub after_warn_ms: u64,
    pub grace_serving_ms: u64,
    pub grace_loading_ms: u64,
    pub cooldown_ms: u64,
}

impl Default for StopRules {
    fn default() -> Self {
        Self {
            after_warn_ms: STOP_AFTER_WARN_MS,
            grace_serving_ms: GRACE_SERVING_MS,
            grace_loading_ms: GRACE_LOADING_MS,
            cooldown_ms: COOLDOWN_MS,
        }
    }
}

/// Why the stop was asked for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TermWhy {
    /// Memory stayed short for the warn's hold and then for ten seconds more.
    WarnHeld,
    /// A run still loading was falling so fast that memory would end first.
    FastFall,
}

impl TermWhy {
    pub fn word(self) -> &'static str {
        match self {
            TermWhy::WarnHeld => "short_held",
            TermWhy::FastFall => "falling_fast",
        }
    }
    pub fn code(self) -> u64 {
        match self {
            TermWhy::WarnHeld => 1,
            TermWhy::FastFall => 2,
        }
    }
}

/// Why SIGKILL followed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KillWhy {
    /// Under half a GiB available.
    LowMemory,
    /// The kernel stalls everything on memory.
    Pressure,
    /// It did not exit in time.
    GraceOver,
    /// Memory went on falling after SIGTERM.
    StillFalling,
}

impl KillWhy {
    pub fn word(self) -> &'static str {
        match self {
            KillWhy::LowMemory => "under_half_gib",
            KillWhy::Pressure => "stalled_on_memory",
            KillWhy::GraceOver => "did_not_exit",
            KillWhy::StillFalling => "still_falling",
        }
    }
    pub fn code(self) -> u64 {
        match self {
            KillWhy::LowMemory => 1,
            KillWhy::Pressure => 2,
            KillWhy::GraceOver => 3,
            KillWhy::StillFalling => 4,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Action {
    None,
    Term(TermWhy),
    Kill(KillWhy),
}

#[derive(Debug, Clone, Copy)]
enum Phase {
    Idle,
    Termed {
        at: u64,
        avail_at: u64,
        loading: bool,
    },
    /// A stop or kill was done: nothing more until `until`.
    Cooling {
        until: u64,
    },
}

/// The decision to stop, sample by sample. A plain value with a fixed
/// history: it reads nothing and allocates nothing.
#[derive(Debug)]
pub struct Stopper {
    rules: StopRules,
    hist: [(u64, u64); RATE_HISTORY],
    len: usize,
    warned_at: Option<u64>,
    fast_run: u32,
    phase: Phase,
    /// Stops that could not be sent in this episode.
    attempts: u8,
}

impl Stopper {
    pub fn new(rules: StopRules) -> Self {
        Self {
            rules,
            hist: [(0, 0); RATE_HISTORY],
            len: 0,
            warned_at: None,
            fast_run: 0,
            phase: Phase::Idle,
            attempts: 0,
        }
    }

    /// A SIGTERM that could not be sent (the writer was swapping the target,
    /// or the connection had gone): decide again at the next sample, up to
    /// three times, then wait out the cooldown.
    pub fn retry_term(&mut self, t_ms: u64) {
        self.attempts += 1;
        self.phase = if self.attempts < 3 {
            Phase::Idle
        } else {
            self.attempts = 0;
            Phase::Cooling {
                until: t_ms + self.rules.cooldown_ms,
            }
        };
    }

    /// There was nothing of ours to stop: the event says so, and there is no
    /// SIGKILL to follow for a run that was never asked. Wait out the
    /// cooldown before looking again.
    pub fn nothing_to_stop(&mut self, t_ms: u64) {
        self.attempts = 0;
        self.phase = Phase::Cooling {
            until: t_ms + self.rules.cooldown_ms,
        };
    }

    /// Forget everything, after the mode was changed.
    pub fn reset(&mut self) {
        *self = Stopper::new(self.rules);
    }

    fn push(&mut self, t_ms: u64, avail: u64) {
        if self.len > 0 && t_ms < self.hist[self.len - 1].0 {
            self.len = 0;
        }
        if self.len == RATE_HISTORY {
            self.hist.copy_within(1.., 0);
            self.len -= 1;
        }
        self.hist[self.len] = (t_ms, avail);
        self.len += 1;
    }

    /// Bytes a second that available memory has been falling over the last
    /// ~2 s, or `None` when it is not falling or too little is known: a gap
    /// or a short window is never a rate.
    pub fn fall_rate(&self) -> Option<f64> {
        let (t_now, avail_now) = *self.hist[..self.len].last()?;
        let window: Vec<&(u64, u64)> = self.hist[..self.len]
            .iter()
            .filter(|(t, _)| t_now - t <= RATE_WINDOW_MS)
            .collect();
        if window.len() < RATE_MIN_SAMPLES {
            return None;
        }
        let (t_old, avail_old) = *window[0];
        let span = t_now - t_old;
        if span < RATE_MIN_SPAN_MS || avail_old <= avail_now {
            return None;
        }
        Some((avail_old - avail_now) as f64 * 1000.0 / span as f64)
    }

    /// Seconds until memory ends at the rate it is falling now.
    pub fn seconds_to_end(&self) -> Option<f64> {
        let rate = self.fall_rate()?;
        let (_, avail) = *self.hist[..self.len].last()?;
        Some(avail as f64 / rate)
    }

    /// One sample. `warning` is whether the detector's warn is open, `loading`
    /// whether the run that would be stopped is still loading.
    pub fn step(&mut self, s: &Sample, floor: u64, warning: bool, loading: bool) -> Action {
        self.push(s.t_ms, s.avail);
        if warning {
            self.warned_at.get_or_insert(s.t_ms);
        } else {
            self.warned_at = None;
        }
        match self.phase {
            Phase::Cooling { until } => {
                if s.t_ms >= until {
                    self.phase = Phase::Idle;
                }
                Action::None
            }
            Phase::Termed {
                at,
                avail_at,
                loading: was_loading,
            } => {
                let psi = s.psi_full_avg10.unwrap_or(0.0);
                let why = if s.avail < KILL_BELOW_BYTES {
                    Some(KillWhy::LowMemory)
                } else if psi > KILL_PSI_FULL_AVG10 {
                    Some(KillWhy::Pressure)
                } else {
                    let since = s.t_ms.saturating_sub(at);
                    let grace = if was_loading {
                        self.rules.grace_loading_ms
                    } else {
                        self.rules.grace_serving_ms
                    };
                    if since >= grace {
                        Some(KillWhy::GraceOver)
                    } else if since >= STILL_FALLING_AFTER_MS.min(grace)
                        && s.avail + floor / 4 < avail_at
                    {
                        Some(KillWhy::StillFalling)
                    } else {
                        None
                    }
                };
                match why {
                    Some(why) => {
                        self.phase = Phase::Cooling {
                            until: s.t_ms + self.rules.cooldown_ms,
                        };
                        Action::Kill(why)
                    }
                    None => Action::None,
                }
            }
            Phase::Idle => {
                // The fast path is for a run that is still loading and only
                // there: a serving run's memory is not falling this way, and
                // one that is is not stopped for it.
                let fast = loading
                    && s.avail < floor
                    && self.seconds_to_end().is_some_and(|e| e <= FAST_END_S);
                self.fast_run = if fast { self.fast_run + 1 } else { 0 };
                let held = self
                    .warned_at
                    .is_some_and(|w| s.t_ms.saturating_sub(w) >= self.rules.after_warn_ms)
                    && s.avail < floor;
                let why = if self.fast_run >= FAST_SAMPLES {
                    Some(TermWhy::FastFall)
                } else if held {
                    Some(TermWhy::WarnHeld)
                } else {
                    None
                };
                match why {
                    Some(why) => {
                        self.fast_run = 0;
                        self.phase = Phase::Termed {
                            at: s.t_ms,
                            avail_at: s.avail,
                            loading,
                        };
                        Action::Term(why)
                    }
                    None => Action::None,
                }
            }
        }
    }
}

// ---- who may be stopped -----------------------------------------------------

/// One of our containers, as the runtime lists it and as its cgroup reads.
#[derive(Debug, Clone, PartialEq)]
pub struct Candidate {
    pub id: String,
    pub name: String,
    pub deployment: String,
    pub rank: String,
    pub created_s: u64,
    /// Seconds since it was created.
    pub age_s: u64,
    /// Its cgroup, from its main process (`0::/…`).
    pub cgroup: String,
    /// The container's own process 1, on the host.
    pub pid: u32,
    pub held: u64,
    /// Growth of `held` over the last 30 s (or since it was first seen).
    pub growth: u64,
}

impl Candidate {
    pub fn loading(&self) -> bool {
        self.age_s <= LOADING_AGE_S && self.growth >= LOADING_GROWTH_BYTES
    }
}

/// The candidate to stop, or `None` when there is none. Pure.
pub fn choose(candidates: &[Candidate]) -> Option<usize> {
    let latest = |i: &usize| (candidates[*i].created_s, *i);
    let loading = (0..candidates.len())
        .filter(|i| candidates[*i].loading())
        .max_by_key(latest);
    loading.or_else(|| {
        (0..candidates.len()).max_by_key(|i| (candidates[*i].growth, candidates[*i].created_s, *i))
    })
}

/// Whether `pid`'s cgroup belongs to one of the candidates. Pure over the
/// text of `/proc/<pid>/cgroup`.
pub fn owned_by(cgroup_file: &str, candidates: &[Candidate]) -> Option<usize> {
    let path = cgroup_path(cgroup_file)?;
    candidates.iter().position(|c| {
        path == c.cgroup
            || path.starts_with(&format!("{}/", c.cgroup))
            || c.cgroup.starts_with(&format!("{path}/"))
    })
}

/// The path a `/proc/<pid>/cgroup` file names (cgroup v2: `0::/…`).
pub fn cgroup_path(text: &str) -> Option<String> {
    text.lines()
        .find_map(|l| l.strip_prefix("0::"))
        .map(|p| p.trim().to_string())
}

/// What the runtime lists. Pure over its JSON.
#[derive(Debug, Clone, PartialEq)]
pub struct Listed {
    pub id: String,
    pub name: String,
    pub deployment: String,
    pub rank: String,
    pub created_s: u64,
}

/// Our running containers in a `GET /containers/json` answer: every one has
/// the managed label with the value `true` *and* names a deployment. A filter
/// in the query is not trusted to have done it.
pub fn parse_list(body: &[u8]) -> Vec<Listed> {
    let Ok(Value::Array(items)) = serde_json::from_slice::<Value>(body) else {
        return Vec::new();
    };
    items
        .iter()
        .filter_map(|item| {
            let labels_map = item.get("Labels")?.as_object()?;
            let managed = labels_map.get(labels::MANAGED)?.as_str()? == "true";
            let deployment = labels_map.get(labels::DEPLOYMENT)?.as_str()?.to_string();
            if !managed || deployment.is_empty() {
                return None;
            }
            if item.get("State").and_then(Value::as_str) != Some("running") {
                return None;
            }
            let id = item.get("Id")?.as_str()?.to_string();
            if id.len() != 64 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
                return None;
            }
            let name = item
                .get("Names")
                .and_then(|n| n.get(0))
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim_start_matches('/')
                .to_string();
            Some(Listed {
                id,
                name,
                deployment,
                rank: labels_map
                    .get(labels::RANK)
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
                created_s: item.get("Created").and_then(Value::as_u64).unwrap_or(0),
            })
        })
        .collect()
}

/// Memory of each container over the last 30 s, and where each lives.
pub struct Tracker {
    proc_root: PathBuf,
    cgroup_root: PathBuf,
    history: HashMap<String, VecDeque<(u64, u64)>>,
    cgroups: HashMap<String, (u32, String)>,
}

impl Tracker {
    pub fn new() -> Self {
        Self::under(Path::new("/proc"), Path::new("/sys/fs/cgroup"))
    }

    pub fn under(proc_root: &Path, cgroup_root: &Path) -> Self {
        Self {
            proc_root: proc_root.to_path_buf(),
            cgroup_root: cgroup_root.to_path_buf(),
            history: HashMap::new(),
            cgroups: HashMap::new(),
        }
    }

    /// Read the memory of every listed container, and say what each holds and
    /// how it has grown. A container that cannot be read is left out, never
    /// counted as holding nothing.
    pub fn observe(
        &mut self,
        now_ms: u64,
        now_s: u64,
        listed: &[Listed],
        mut pid_of: impl FnMut(&str) -> Option<u32>,
    ) -> Vec<Candidate> {
        let live: Vec<&str> = listed.iter().map(|l| l.id.as_str()).collect();
        self.history.retain(|id, _| live.contains(&id.as_str()));
        self.cgroups.retain(|id, _| live.contains(&id.as_str()));
        let mut out = Vec::new();
        for l in listed {
            if !self.cgroups.contains_key(&l.id) {
                let Some(pid) = pid_of(&l.id) else { continue };
                let Ok(text) =
                    std::fs::read_to_string(self.proc_root.join(pid.to_string()).join("cgroup"))
                else {
                    continue;
                };
                let Some(path) = cgroup_path(&text) else {
                    continue;
                };
                self.cgroups.insert(l.id.clone(), (pid, path));
            }
            let (pid, cgroup) = self.cgroups[&l.id].clone();
            let file = self
                .cgroup_root
                .join(cgroup.trim_start_matches('/'))
                .join("memory.current");
            let Some(held) = std::fs::read_to_string(&file)
                .ok()
                .and_then(|t| t.trim().parse::<u64>().ok())
            else {
                continue;
            };
            let history = self.history.entry(l.id.clone()).or_default();
            history.push_back((now_ms, held));
            while history
                .front()
                .is_some_and(|(t, _)| now_ms.saturating_sub(*t) > GROWTH_WINDOW_MS)
            {
                history.pop_front();
            }
            let oldest = history.front().map_or(held, |(_, h)| *h);
            out.push(Candidate {
                id: l.id.clone(),
                name: l.name.clone(),
                deployment: l.deployment.clone(),
                rank: l.rank.clone(),
                created_s: l.created_s,
                age_s: now_s.saturating_sub(l.created_s),
                cgroup,
                pid,
                held,
                growth: held.saturating_sub(oldest),
            });
        }
        out
    }

    /// Where the control groups are read.
    pub fn cgroup_root(&self) -> &Path {
        &self.cgroup_root
    }

    /// The candidate to stop, unless the biggest user of memory is not one of
    /// ours. `Err` says what it is instead.
    pub fn target(&self, candidates: &[Candidate]) -> Result<Option<usize>, Foreign> {
        let Some(index) = choose(candidates) else {
            return Ok(None);
        };
        if let Some((pid, comm, rss)) = top_process(&self.proc_root) {
            let owned =
                std::fs::read_to_string(self.proc_root.join(pid.to_string()).join("cgroup"))
                    .ok()
                    .and_then(|text| owned_by(&text, candidates));
            if owned.is_none() {
                return Err(Foreign { pid, comm, rss });
            }
        }
        Ok(Some(index))
    }
}

impl Default for Tracker {
    fn default() -> Self {
        Self::new()
    }
}

/// The biggest user of memory, when it is not one of ours.
#[derive(Debug, Clone, PartialEq)]
pub struct Foreign {
    pub pid: u32,
    pub comm: String,
    pub rss: u64,
}

// ---- the runtime's socket ---------------------------------------------------

const IO_TIMEOUT: Duration = Duration::from_secs(2);

/// One request, one answer, the connection closed: for the writer's thread.
pub fn request(socket: &Path, method: &str, path: &str) -> std::io::Result<(u16, Vec<u8>)> {
    let mut stream = UnixStream::connect(socket)?;
    stream.set_read_timeout(Some(IO_TIMEOUT))?;
    stream.set_write_timeout(Some(IO_TIMEOUT))?;
    stream.write_all(
        format!(
            "{method} {path} HTTP/1.1\r\nHost: d\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        .as_bytes(),
    )?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw)?;
    parse_response(&raw).ok_or_else(|| std::io::Error::other("the runtime's answer was not HTTP"))
}

/// Status and body of an HTTP/1.1 answer that was read to its end.
pub fn parse_response(raw: &[u8]) -> Option<(u16, Vec<u8>)> {
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n")?;
    let head = std::str::from_utf8(&raw[..split]).ok()?;
    let status: u16 = head
        .lines()
        .next()?
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()?;
    let chunked = head
        .lines()
        .any(|l| l.to_ascii_lowercase().starts_with("transfer-encoding:") && l.contains("chunked"));
    let body = &raw[split + 4..];
    if !chunked {
        return Some((status, body.to_vec()));
    }
    let mut out = Vec::new();
    let mut rest = body;
    loop {
        let line_end = rest.windows(2).position(|w| w == b"\r\n")?;
        let size =
            usize::from_str_radix(std::str::from_utf8(&rest[..line_end]).ok()?.trim(), 16).ok()?;
        rest = &rest[line_end + 2..];
        if size == 0 {
            return Some((status, out));
        }
        if rest.len() < size + 2 {
            return None;
        }
        out.extend_from_slice(&rest[..size]);
        rest = &rest[size + 2..];
    }
}

/// Our running containers, from the runtime on `socket`.
pub fn list_ours(socket: &Path) -> std::io::Result<Vec<Listed>> {
    let filters = "%7B%22label%22%3A%5B%22spark-pulse.managed%3Dtrue%22%5D%7D";
    let (status, body) = request(
        socket,
        "GET",
        &format!("/containers/json?filters={filters}"),
    )?;
    if status != 200 {
        return Err(std::io::Error::other(format!(
            "the runtime answered {status} to the container list"
        )));
    }
    Ok(parse_list(&body))
}

/// The main process of a container, from its inspect.
pub fn pid_of(socket: &Path, id: &str) -> Option<u32> {
    let (status, body) = request(socket, "GET", &format!("/containers/{id}/json")).ok()?;
    if status != 200 {
        return None;
    }
    let v: Value = serde_json::from_slice(&body).ok()?;
    let pid = v.get("State")?.get("Pid")?.as_u64()?;
    (pid > 0).then_some(pid as u32)
}

/// Whether the container is still running.
pub fn is_running(socket: &Path, id: &str) -> Option<bool> {
    let (status, body) = request(socket, "GET", &format!("/containers/{id}/json")).ok()?;
    match status {
        404 => Some(false),
        200 => {
            let v: Value = serde_json::from_slice(&body).ok()?;
            Some(v.get("State")?.get("Running")?.as_bool()?)
        }
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Signal {
    Term,
    Kill,
}

impl Signal {
    pub fn word(self) -> &'static str {
        match self {
            Signal::Term => "SIGTERM",
            Signal::Kill => "SIGKILL",
        }
    }
}

/// What a `fire` came to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fired {
    Sent,
    /// Nothing is armed: no candidate, or the biggest user is not ours.
    NoTarget,
    /// The write failed (the connection went away, or the buffer is full).
    WriteFailed,
    /// The writer was swapping the target at that instant: try again.
    Busy,
}

const REQUEST_BYTES: usize = 256;

/// A request kept ready: formatted, with its connection open.
struct Ready {
    stream: UnixStream,
    bytes: [u8; REQUEST_BYTES],
    len: usize,
}

impl Ready {
    fn open(socket: &Path, id: &str, signal: Signal) -> std::io::Result<Ready> {
        let stream = UnixStream::connect(socket)?;
        stream.set_nonblocking(true)?;
        let text = format!(
            "POST /containers/{id}/kill?signal={} HTTP/1.1\r\nHost: d\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            signal.word()
        );
        if text.len() > REQUEST_BYTES {
            return Err(std::io::Error::other("the request does not fit its buffer"));
        }
        let mut bytes = [0u8; REQUEST_BYTES];
        bytes[..text.len()].copy_from_slice(text.as_bytes());
        Ok(Ready {
            stream,
            bytes,
            len: text.len(),
        })
    }

    /// One `write` of the ready bytes. Allocates nothing and never waits.
    fn send(&self) -> bool {
        matches!((&self.stream).write(&self.bytes[..self.len]), Ok(n) if n == self.len)
    }
}

/// A container chosen to be stopped, with what the two signals need ready.
///
/// **SIGTERM goes to the engine, not to the container.** A run's container
/// keeps a `sleep infinity` as its process 1 and the engine is an `exec`
/// inside it, so a SIGTERM to the container reaches a process 1 that ignores
/// it (a `docker stop` waits ten seconds and kills for that reason): the
/// engine would never hear it. The engine's processes are in the container's
/// cgroup, and the agent signals them itself, through pidfds opened while
/// the container was chosen, which cannot reach a process that has since
/// died and whose number was reused. **SIGKILL goes to the container**, over
/// the runtime's socket as designed: it kills every process of the container.
pub struct Armed {
    pub generation: u64,
    pub candidate: Candidate,
    pub loading: bool,
    /// The engine's processes (the container's, less its process 1).
    pidfds: Vec<std::os::fd::OwnedFd>,
    kill: Ready,
}

impl Armed {
    pub fn arm(
        socket: &Path,
        generation: u64,
        candidate: Candidate,
        cgroup_root: &Path,
    ) -> std::io::Result<Armed> {
        Ok(Armed {
            generation,
            loading: candidate.loading(),
            pidfds: engine_pidfds(cgroup_root, &candidate),
            kill: Ready::open(socket, &candidate.id, Signal::Kill)?,
            candidate,
        })
    }

    /// How many processes a SIGTERM would reach.
    pub fn engine_processes(&self) -> usize {
        self.pidfds.len()
    }

    /// Send the signal. SIGTERM is one `pidfd_send_signal` per engine process,
    /// SIGKILL one `write` on a connection that is already open. Neither
    /// allocates, and neither waits.
    pub fn fire(&self, signal: Signal) -> Fired {
        match signal {
            Signal::Kill => {
                if self.kill.send() {
                    Fired::Sent
                } else {
                    Fired::WriteFailed
                }
            }
            Signal::Term => {
                let delivered = self
                    .pidfds
                    .iter()
                    .filter(|fd| signal_pidfd(fd.as_raw_fd(), libc::SIGTERM))
                    .count();
                if delivered > 0 {
                    Fired::Sent
                } else {
                    Fired::WriteFailed
                }
            }
        }
    }
}

/// The pids in a cgroup's `cgroup.procs`, less the container's own process 1.
pub fn engine_pids(procs: &str, main_pid: u32) -> Vec<u32> {
    procs
        .lines()
        .filter_map(|l| l.trim().parse::<u32>().ok())
        .filter(|pid| *pid != main_pid && *pid > 1)
        .collect()
}

#[cfg(target_os = "linux")]
fn engine_pidfds(cgroup_root: &Path, c: &Candidate) -> Vec<std::os::fd::OwnedFd> {
    use std::os::fd::FromRawFd;
    let path = cgroup_root
        .join(c.cgroup.trim_start_matches('/'))
        .join("cgroup.procs");
    let Ok(text) = std::fs::read_to_string(path) else {
        return Vec::new();
    };
    engine_pids(&text, c.pid)
        .into_iter()
        .filter_map(|pid| {
            // SAFETY: a plain syscall with integer arguments.
            let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid as libc::c_long, 0) };
            // SAFETY: a non-negative result is a descriptor that is ours.
            (fd >= 0).then(|| unsafe { std::os::fd::OwnedFd::from_raw_fd(fd as i32) })
        })
        .collect()
}

#[cfg(not(target_os = "linux"))]
fn engine_pidfds(_: &Path, _: &Candidate) -> Vec<std::os::fd::OwnedFd> {
    Vec::new()
}

#[cfg(target_os = "linux")]
fn signal_pidfd(fd: i32, signal: i32) -> bool {
    // SAFETY: a plain syscall; the null `siginfo` means the default.
    unsafe {
        libc::syscall(
            libc::SYS_pidfd_send_signal,
            fd as libc::c_long,
            signal as libc::c_long,
            std::ptr::null::<libc::c_void>(),
            0 as libc::c_long,
        ) == 0
    }
}

#[cfg(not(target_os = "linux"))]
fn signal_pidfd(_: i32, _: i32) -> bool {
    false
}

/// How the pieces of what is armed are kept for the guard's thread.
pub fn describe(c: &Candidate) -> String {
    format!("{} ({})", c.name, c.id.get(..12).unwrap_or(&c.id))
}

#[cfg(test)]
mod tests {
    use super::*;

    const TOTAL: u64 = 128 * GIB;

    fn floor() -> u64 {
        super::super::guard::floor_of(TOTAL)
    }

    fn sample(t_ms: u64, avail: u64, psi: Option<f64>) -> Sample {
        Sample {
            t_ms,
            avail,
            total: TOTAL,
            psi_full_avg10: psi,
            pswpin: None,
        }
    }

    fn gb(v: f64) -> u64 {
        (v * GIB as f64) as u64
    }

    /// A load that takes `rate_gb` GB a second from `from_gb` down to `to_gb`
    /// and stays there, sampled five times a second for `seconds`.
    fn load(from_gb: f64, to_gb: f64, rate_gb: f64, seconds: u64) -> Vec<Sample> {
        (0..seconds * 5)
            .map(|i| {
                let t = i * 200;
                let avail = (from_gb - rate_gb * t as f64 / 1000.0).max(to_gb);
                sample(t, gb(avail), Some(0.0))
            })
            .collect()
    }

    fn actions(
        stopper: &mut Stopper,
        samples: &[Sample],
        warning: bool,
        loading: bool,
    ) -> Vec<(u64, Action)> {
        samples
            .iter()
            .filter_map(|s| {
                let a = stopper.step(s, floor(), warning, loading);
                (a != Action::None).then_some((s.t_ms, a))
            })
            .collect()
    }

    #[test]
    fn a_normal_large_load_that_ends_with_six_gb_free_is_never_stopped() {
        // 3 GB a second, from 100 GB free down to 6 GB: far above the floor.
        let mut stopper = Stopper::new(StopRules::default());
        let series = load(100.0, 6.0, 3.0, 60);
        assert!(actions(&mut stopper, &series, false, true).is_empty());
        // The fall is fast, and that alone is not a reason.
        assert!(floor() > gb(3.0));
    }

    #[test]
    fn a_load_that_stops_above_the_floor_is_never_stopped() {
        // Down to 4 GB free, 3 GB a second: above the floor (3.2 GB), so the
        // fast path never counts it however quickly it fell.
        let mut stopper = Stopper::new(StopRules::default());
        let series = load(100.0, 4.0, 3.0, 60);
        assert!(actions(&mut stopper, &series, false, true).is_empty());
    }

    #[test]
    fn a_load_that_runs_the_node_out_is_stopped_before_it_ends() {
        // 4 GB a second all the way down: the fast path asks as it passes the
        // floor, under a second before the end.
        let mut stopper = Stopper::new(StopRules::default());
        let series = load(100.0, 0.0, 4.0, 40);
        let done = actions(&mut stopper, &series, false, true);
        let (t_ms, action) = done[0];
        assert_eq!(action, Action::Term(TermWhy::FastFall));
        // Memory reaches zero at 25 s; the stop comes at about 24.6 s.
        assert!(t_ms < 25_000, "stopped at {t_ms} ms");
        let left = series.iter().find(|s| s.t_ms == t_ms).unwrap().avail;
        assert!(left < floor() && left > 0);
    }

    #[test]
    fn a_fast_fall_shortens_the_hold_for_a_loading_run_and_never_for_a_serving_one() {
        let series = load(100.0, 0.0, 4.0, 40);
        let mut loading = Stopper::new(StopRules::default());
        assert!(!actions(&mut loading, &series, false, true).is_empty());
        let mut serving = Stopper::new(StopRules::default());
        assert!(
            actions(&mut serving, &series, false, false).is_empty(),
            "a serving run waits for the warn and its hold"
        );
    }

    #[test]
    fn the_fall_rate_needs_a_window_and_never_comes_from_a_rise_or_a_gap() {
        let mut stopper = Stopper::new(StopRules::default());
        for s in load(100.0, 0.0, 4.0, 1).iter().take(3) {
            stopper.step(s, floor(), false, true);
        }
        assert_eq!(stopper.fall_rate(), None, "three samples are not a window");
        let mut rising = Stopper::new(StopRules::default());
        for i in 0..10u64 {
            rising.step(
                &sample(i * 200, gb(10.0 + i as f64), None),
                floor(),
                false,
                true,
            );
        }
        assert_eq!(rising.fall_rate(), None);
        let mut gap = Stopper::new(StopRules::default());
        gap.step(&sample(0, gb(50.0), None), floor(), false, true);
        gap.step(&sample(10_000, gb(1.0), None), floor(), false, true);
        assert_eq!(
            gap.fall_rate(),
            None,
            "one old and one new sample are not a rate"
        );
    }

    #[test]
    fn a_warn_that_is_held_ten_seconds_stops_with_sigterm_then_waits() {
        let mut stopper = Stopper::new(StopRules::default());
        // Short memory (1 GB free of 128), warned from t=0, no fast fall.
        let flat: Vec<Sample> = (0..400)
            .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
            .collect();
        let done = actions(&mut stopper, &flat, true, false);
        assert_eq!(done[0].1, Action::Term(TermWhy::WarnHeld));
        assert!((10_000..10_400).contains(&done[0].0), "{:?}", done[0]);
        // 1 GB free is above half a GiB and the stall is far below 50%: wait
        // 20 s for a serving run, then kill.
        let (t, kill) = done[1];
        assert_eq!(kill, Action::Kill(KillWhy::GraceOver));
        assert!(
            t - done[0].0 >= 20_000 && t - done[0].0 < 20_400,
            "{done:?}"
        );
    }

    #[test]
    fn a_loading_run_is_given_five_seconds() {
        let mut stopper = Stopper::new(StopRules::default());
        let flat: Vec<Sample> = (0..200)
            .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
            .collect();
        let done = actions(&mut stopper, &flat, true, true);
        assert_eq!(done[1].1, Action::Kill(KillWhy::GraceOver));
        assert!(done[1].0 - done[0].0 < 5_400, "{done:?}");
    }

    #[test]
    fn sigkill_comes_early_only_under_half_a_gib_or_a_stall_over_half() {
        for (avail, psi, why) in [
            (gb(0.4), 10.0, KillWhy::LowMemory),
            (gb(1.0), 60.0, KillWhy::Pressure),
        ] {
            let mut stopper = Stopper::new(StopRules::default());
            let mut series: Vec<Sample> = (0..60)
                .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
                .collect();
            // The term goes at 10 s; from then on the numbers are the case's.
            series.extend((60..70).map(|i| sample(i * 200, avail, Some(psi))));
            let done = actions(&mut stopper, &series, true, false);
            assert!(matches!(done[0].1, Action::Term(_)));
            assert_eq!(done[1].1, Action::Kill(why));
            // The numbers change at 12 s, two seconds after the term.
            assert_eq!(done[1].0, 12_000, "{done:?}");
        }
    }

    #[test]
    fn memory_that_goes_on_falling_after_sigterm_ends_the_wait_early() {
        let mut stopper = Stopper::new(StopRules::default());
        let mut series: Vec<Sample> = (0..60)
            .map(|i| sample(i * 200, gb(2.0), Some(8.0)))
            .collect();
        // After the term at 10 s, 60 MB fewer at each sample: more than a
        // quarter of the floor (0.8 GB) is gone in 3 s, with 1.1 GiB still
        // free (so not the half-GiB rule).
        series
            .extend((60..80).map(|i| sample(i * 200, gb(2.0) - (i - 60) * 60_000_000, Some(8.0))));
        let done = actions(&mut stopper, &series, true, false);
        assert_eq!(done[1].1, Action::Kill(KillWhy::StillFalling), "{done:?}");
        assert!(done[1].0 - done[0].0 < 20_000);
    }

    #[test]
    fn with_nothing_to_stop_there_is_no_kill_to_follow() {
        let mut st = Stopper::new(StopRules::default());
        let mut asked = None;
        for i in 0..400u64 {
            let t = i * 200;
            let avail = if t < 60_000 { gb(30.0) } else { gb(1.0) };
            let a = st.step(&sample(t, avail, Some(60.0)), floor(), t >= 60_000, false);
            if let Action::Term(_) = a {
                asked = Some(t);
                st.nothing_to_stop(t);
            }
            assert!(!matches!(a, Action::Kill(_)), "no kill at {t} ms");
        }
        assert!(asked.is_some());
    }

    #[test]
    fn one_stop_at_a_time_and_a_cooldown_after_it() {
        let mut stopper = Stopper::new(StopRules::default());
        let flat: Vec<Sample> = (0..500)
            .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
            .collect();
        let done = actions(&mut stopper, &flat, true, false);
        // Term at 10 s, kill at 30 s, and the next term only after 30 s more.
        assert_eq!(done.len(), 4, "{done:?}");
        assert!(matches!(done[2].1, Action::Term(_)));
        assert!(done[2].0 - done[1].0 >= 30_000);
    }

    #[test]
    fn a_node_that_recovers_before_the_hold_is_never_stopped() {
        let mut stopper = Stopper::new(StopRules::default());
        let mut series: Vec<Sample> = (0..40)
            .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
            .collect();
        series.extend((40..400).map(|i| sample(i * 200, gb(20.0), Some(0.0))));
        // The warn is open for 8 s, then memory is back and the warn clears.
        let mut done = Vec::new();
        for s in &series {
            let warning = s.t_ms < 8_000;
            let a = stopper.step(s, floor(), warning, false);
            if a != Action::None {
                done.push(a);
            }
        }
        assert!(done.is_empty());
    }

    fn cand(id: &str, created_s: u64, age_s: u64, held_gb: u64, growth_gb: u64) -> Candidate {
        Candidate {
            id: id.repeat(64),
            name: format!("run-{id}"),
            deployment: "d".into(),
            rank: "0".into(),
            created_s,
            age_s,
            cgroup: format!("/c/{id}"),
            pid: 0,
            held: held_gb * GIB,
            growth: growth_gb * GIB,
        }
    }

    #[test]
    fn a_loading_run_is_chosen_first_and_the_latest_started_of_them() {
        let c = [
            cand("a", 100, 5000, 90, 0), // the big serving run
            cand("b", 4000, 60, 20, 5),  // loading
            cand("c", 4100, 40, 10, 3),  // loading, later
            cand("d", 4200, 30, 1, 0),   // young, not growing
        ];
        assert!(c[1].loading() && c[2].loading() && !c[3].loading() && !c[0].loading());
        assert_eq!(choose(&c), Some(2));
    }

    #[test]
    fn without_a_loading_run_the_fastest_growth_is_chosen_never_the_largest() {
        let c = [
            cand("a", 100, 5000, 90, 0),
            cand("b", 200, 4000, 20, 2),
            cand("c", 300, 3000, 10, 2),
        ];
        // The two that grew grew the same: the later start wins; the 90 GB
        // run is not touched.
        assert_eq!(choose(&c), Some(2));
        assert_eq!(choose(&[]), None);
    }

    #[test]
    fn an_old_run_that_grows_is_not_loading() {
        let mut c = cand("a", 0, LOADING_AGE_S + 1, 50, 10);
        assert!(!c.loading());
        c.age_s = 60;
        assert!(c.loading());
    }

    #[test]
    fn the_list_keeps_only_running_containers_with_our_labels() {
        let id = |c: char| c.to_string().repeat(64);
        let body = serde_json::json!([
            {"Id": id('a'), "Names": ["/ours"], "State": "running", "Created": 5,
             "Labels": {"spark-pulse.managed": "true", "spark-pulse.deployment": "dep1", "spark-pulse.rank": "1"}},
            {"Id": id('b'), "Names": ["/not-managed"], "State": "running", "Created": 5,
             "Labels": {"spark-pulse.deployment": "dep1"}},
            {"Id": id('c'), "Names": ["/managed-false"], "State": "running", "Created": 5,
             "Labels": {"spark-pulse.managed": "false", "spark-pulse.deployment": "dep1"}},
            {"Id": id('d'), "Names": ["/no-deployment"], "State": "running", "Created": 5,
             "Labels": {"spark-pulse.managed": "true"}},
            {"Id": id('e'), "Names": ["/exited"], "State": "exited", "Created": 5,
             "Labels": {"spark-pulse.managed": "true", "spark-pulse.deployment": "dep1"}},
            {"Id": "short", "Names": ["/bad-id"], "State": "running", "Created": 5,
             "Labels": {"spark-pulse.managed": "true", "spark-pulse.deployment": "dep1"}},
            {"Id": id('f'), "Names": ["/other-install"], "State": "running", "Created": 5,
             "Labels": {"com.other.managed": "true"}},
            {"Id": id('0'), "Names": ["/no-labels"], "State": "running", "Created": 5, "Labels": null}
        ]);
        let listed = parse_list(body.to_string().as_bytes());
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].name, "ours");
        assert_eq!(listed[0].deployment, "dep1");
        assert_eq!(listed[0].rank, "1");
        assert!(parse_list(b"not json").is_empty());
    }

    #[test]
    fn a_process_belongs_to_a_container_by_its_cgroup() {
        let c = [cand("a", 1, 1, 1, 0)];
        assert_eq!(owned_by("0::/c/a\n", &c), Some(0));
        assert_eq!(owned_by("0::/c/a/sub\n", &c), Some(0));
        assert_eq!(owned_by("0::/c/ab\n", &c), None);
        assert_eq!(owned_by("0::/user.slice/other.scope\n", &c), None);
        assert_eq!(owned_by("garbage", &c), None);
    }

    fn fake_node() -> (tempfile::TempDir, tempfile::TempDir) {
        let proc_root = tempfile::tempdir().unwrap();
        let cg = tempfile::tempdir().unwrap();
        (proc_root, cg)
    }

    fn put_process(proc_root: &Path, pid: u32, cgroup: &str, pages: u64, comm: &str) {
        let d = proc_root.join(pid.to_string());
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("cgroup"), format!("0::{cgroup}\n")).unwrap();
        std::fs::write(d.join("statm"), format!("{pages} {pages} 0 0 0 0 0\n")).unwrap();
        std::fs::write(d.join("comm"), format!("{comm}\n")).unwrap();
    }

    fn put_cgroup(root: &Path, cgroup: &str, current: u64) {
        let d = root.join(cgroup.trim_start_matches('/'));
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("memory.current"), format!("{current}\n")).unwrap();
    }

    fn listed(c: char, created_s: u64) -> Listed {
        Listed {
            id: c.to_string().repeat(64),
            name: format!("run-{c}"),
            deployment: "d".into(),
            rank: "0".into(),
            created_s,
        }
    }

    #[test]
    fn growth_is_what_the_last_thirty_seconds_added() {
        let (p, cg) = fake_node();
        put_process(p.path(), 10, "/c/a", 1000, "engine");
        let mut tracker = Tracker::under(p.path(), cg.path());
        let l = [listed('a', 100)];
        for (t, held) in [(0u64, GIB), (10_000, 3 * GIB), (35_000, 6 * GIB)] {
            put_cgroup(cg.path(), "/c/a", held);
            let c = tracker.observe(t, 200, &l, |_| Some(10));
            assert_eq!(c.len(), 1);
            if t == 10_000 {
                assert_eq!(c[0].growth, 2 * GIB);
            }
            if t == 35_000 {
                // The first sample is older than 30 s and is gone.
                assert_eq!(c[0].growth, 3 * GIB);
                assert_eq!(c[0].held, 6 * GIB);
                assert_eq!(c[0].age_s, 100);
            }
        }
    }

    #[test]
    fn a_container_that_cannot_be_read_is_left_out_never_counted_as_nothing() {
        let (p, cg) = fake_node();
        let mut tracker = Tracker::under(p.path(), cg.path());
        let l = [listed('a', 100)];
        assert!(tracker.observe(0, 200, &l, |_| None).is_empty());
        put_process(p.path(), 10, "/c/a", 1000, "engine");
        // No memory.current yet.
        assert!(tracker.observe(0, 200, &l, |_| Some(10)).is_empty());
    }

    #[test]
    fn when_the_biggest_user_is_not_ours_nothing_is_chosen_and_it_is_named() {
        let (p, cg) = fake_node();
        put_process(p.path(), 10, "/c/a", 1_000, "engine");
        put_process(
            p.path(),
            77,
            "/user.slice/session-1.scope",
            9_000_000,
            "other-service",
        );
        put_cgroup(cg.path(), "/c/a", GIB);
        let mut tracker = Tracker::under(p.path(), cg.path());
        let l = [listed('a', 100)];
        let c = tracker.observe(0, 200, &l, |_| Some(10));
        let foreign = tracker.target(&c).unwrap_err();
        assert_eq!(foreign.pid, 77);
        assert_eq!(foreign.comm, "other-service");
        assert_eq!(foreign.rss, 9_000_000 * 4096);
    }

    #[test]
    fn when_the_biggest_user_is_ours_it_is_the_candidate_chosen_by_the_rules() {
        let (p, cg) = fake_node();
        put_process(p.path(), 10, "/c/a", 9_000_000, "engine");
        put_process(p.path(), 11, "/c/b", 1_000, "engine");
        put_cgroup(cg.path(), "/c/a", 90 * GIB);
        put_cgroup(cg.path(), "/c/b", GIB);
        let mut tracker = Tracker::under(p.path(), cg.path());
        let l = [listed('a', 100), listed('b', 200)];
        let pids = |id: &str| Some(if id.starts_with('a') { 10 } else { 11 });
        tracker.observe(0, 5_000, &l, pids);
        put_cgroup(cg.path(), "/c/b", 8 * GIB);
        let c = tracker.observe(20_000, 5_000, &l, pids);
        // b is young (age 4800 s is not young): not loading, but it grew most.
        let index = tracker.target(&c).unwrap().unwrap();
        assert_eq!(c[index].name, "run-b");
    }

    #[test]
    fn no_candidate_is_no_target_even_if_something_else_is_big() {
        let (p, cg) = fake_node();
        put_process(p.path(), 77, "/user.slice/x.scope", 9_000_000, "other");
        let tracker = Tracker::under(p.path(), cg.path());
        assert_eq!(tracker.target(&[]), Ok(None));
    }

    #[test]
    fn an_http_answer_is_read_with_or_without_chunks() {
        let plain = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]";
        assert_eq!(parse_response(plain), Some((200, b"[]".to_vec())));
        let chunked =
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\n[1,\r\n2\r\n2]\r\n0\r\n\r\n";
        assert_eq!(parse_response(chunked), Some((200, b"[1,2]".to_vec())));
        assert_eq!(parse_response(b"nonsense"), None);
        let truncated = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nff\r\nshort";
        assert_eq!(parse_response(truncated), None);
    }

    #[test]
    fn the_kill_request_is_formatted_before_it_is_needed_and_is_one_write() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let c = cand("a", 1, 1, 1, 0);
        let armed = Armed::arm(&path, 1, c.clone(), dir.path()).unwrap();
        let (mut kill, _) = listener.accept().unwrap();
        // Nothing is sent before it is needed.
        let mut buf = [0u8; 512];
        kill.set_read_timeout(Some(Duration::from_millis(100)))
            .unwrap();
        assert!(kill.read(&mut buf).is_err());
        assert_eq!(armed.fire(Signal::Kill), Fired::Sent);
        kill.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let n = kill.read(&mut buf).unwrap();
        let text = std::str::from_utf8(&buf[..n]).unwrap();
        assert!(text.starts_with(&format!(
            "POST /containers/{}/kill?signal=SIGKILL HTTP/1.1\r\n",
            c.id
        )));
        assert!(text.ends_with("\r\n\r\n"));
    }

    #[test]
    fn a_connection_that_went_away_is_a_failed_write_not_a_hang() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let armed = Armed::arm(&path, 1, cand("a", 1, 1, 1, 0), dir.path()).unwrap();
        drop(listener.accept().unwrap());
        // The first write after the peer closed may succeed in the buffer;
        // the second cannot. Either way it returns at once.
        let first = armed.fire(Signal::Kill);
        let second = armed.fire(Signal::Kill);
        assert!(first == Fired::WriteFailed || second == Fired::WriteFailed);
    }

    #[test]
    fn the_engines_processes_are_the_cgroups_less_the_containers_process_one() {
        let procs = "7\n12\n13\nnot a pid\n1\n";
        assert_eq!(engine_pids(procs, 7), vec![12, 13]);
        assert!(engine_pids("", 7).is_empty());
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn sigterm_reaches_the_engine_and_not_the_containers_process_one() {
        use std::os::unix::process::ExitStatusExt;
        let dir = tempfile::tempdir().unwrap();
        let sock = dir.path().join("s.sock");
        let _listener = std::os::unix::net::UnixListener::bind(&sock).unwrap();
        let mut engine = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        let mut keepalive = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        let cg = dir.path().join("c/a");
        std::fs::create_dir_all(&cg).unwrap();
        std::fs::write(
            cg.join("cgroup.procs"),
            format!("{}\n{}\n", keepalive.id(), engine.id()),
        )
        .unwrap();
        let mut c = cand("a", 1, 1, 1, 0);
        c.pid = keepalive.id();
        let armed = Armed::arm(&sock, 1, c, dir.path()).unwrap();
        assert_eq!(armed.engine_processes(), 1);
        assert_eq!(armed.fire(Signal::Term), Fired::Sent);
        assert_eq!(engine.wait().unwrap().signal(), Some(libc::SIGTERM));
        // The container's own process 1 was not signalled.
        std::thread::sleep(Duration::from_millis(100));
        assert!(keepalive.try_wait().unwrap().is_none());
        keepalive.kill().unwrap();
        keepalive.wait().unwrap();
        // The engine is gone: the same signal reaches nothing, and says so
        // rather than reaching whatever has its number now.
        assert_eq!(armed.fire(Signal::Term), Fired::WriteFailed);
    }

    #[test]
    fn a_sigterm_with_no_engine_to_reach_is_a_failed_delivery() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let _listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let armed = Armed::arm(&path, 1, cand("a", 1, 1, 1, 0), dir.path()).unwrap();
        assert_eq!(armed.engine_processes(), 0);
        assert_eq!(armed.fire(Signal::Term), Fired::WriteFailed);
    }
}
