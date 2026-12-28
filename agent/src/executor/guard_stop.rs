//! Stopping a run before it freezes its node: the guard's `stop` mode.
//!
//! This is new and opt-in. The guard's `warn` says so while it can still be
//! heard; `stop` also asks one of our own containers to exit, because on a
//! unified-memory node the kernel's OOM killer acts too late or never.
//!
//! What it may and may not do. When in doubt it stops nothing and says why.
//!
//! * **Only our containers, of this install.** A candidate carries
//!   `spark-pulse.managed=true`, a `spark-pulse.deployment` label and the
//!   `spark-pulse.install` label this node's agent wrote at create from its
//!   cluster's id. Another install's container, an unlabelled one, and one
//!   started before the label existed are never candidates (the page says the
//!   last need a redeploy to be covered).
//! * **The run's own growth must explain the shortage.** The chosen run's
//!   growth over the last 30 s (anonymous, shared and kernel memory charged to
//!   its cgroup, and the GPU memory NVML says its processes hold, the larger
//!   of the two so a byte counted by both is not counted twice) must be at
//!   least a floor and at least half of what available memory fell by in the
//!   same time, and the processes that are not ours must not have grown more.
//!   Memory nobody can attribute is "no target", never "the engine" and never
//!   "somebody else".
//! * **Which one.** Among the runs that explain it: one the control plane says
//!   is still loading first (the latest started), else the one that grew most.
//!   Never "the largest", never by age alone. A run whose readiness the agent
//!   was not told of is a serving run.
//! * **Pinned.** SIGTERM is sent to one container. SIGKILL, later, goes to that
//!   one and no other, and only while memory is still short: a container that
//!   is gone, or memory back above the clear level, ends the episode.
//! * **How.** SIGTERM goes to the engine's own processes (a container's
//!   process 1 ignores it, see [`Armed`]). SIGKILL goes to the same processes
//!   through pidfds first, which need no daemon, and to the runtime's socket
//!   second, on a connection opened earlier with the request formatted. The
//!   guard's thread does `pidfd_send_signal` and `write` and allocates
//!   nothing. What happened is reported from what is observed afterwards. If
//!   the runtime cannot be reached over a unix socket, the guard says it can
//!   only warn.
//! * **How hard.** SIGTERM at the stop. Then up to 20 s for a serving run
//!   (5 s for one still loading), unless memory keeps falling. SIGKILL
//!   earlier only under 0.5 GiB available or a full-stall average over 50%.
//!   The GPU is settled after a SIGKILL.
//!
//! Everything here that is not the signals runs on the writer's thread, which
//! may wait on the runtime, on `/proc` and on the disk as long as it likes.
//! The decision itself ([`Stopper`]) is a pure function of samples.

use std::collections::{HashMap, HashSet, VecDeque};
use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::Value;

use super::guard::Sample;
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
/// The newest this many samples must each be lower than the one before: a
/// load that has levelled off still has a falling two-second average for a
/// moment, and is not stopped for it.
const FAST_RECENT: usize = 3;
/// Some memory pressure must be seen for the fast path: a full stall of at
/// least this many percent (an unreadable pressure file is none).
pub const FAST_PSI_FULL_AVG10: f64 = 1.0;
/// How long a control plane's word on which runs are loading is believed.
pub const LOADING_STALE_S: u64 = 30;

/// The least a run must have grown by in the window to be a candidate at all,
/// and the share of the fall in available memory it must account for.
pub const MIN_EXPLAINED_BYTES: u64 = 512 * 1024 * 1024;
/// The window growth is measured over.
pub const GROWTH_WINDOW_MS: u64 = 30_000;

/// How the stop is timed; tests shorten it.
#[derive(Debug, Clone, Copy)]
pub struct StopRules {
    pub after_warn_ms: u64,
    pub grace_serving_ms: u64,
    pub grace_loading_ms: u64,
    pub cooldown_ms: u64,
    /// The least growth a candidate must show (tests make it small).
    pub min_explained_bytes: u64,
}

impl Default for StopRules {
    fn default() -> Self {
        Self {
            after_warn_ms: STOP_AFTER_WARN_MS,
            grace_serving_ms: GRACE_SERVING_MS,
            grace_loading_ms: GRACE_LOADING_MS,
            cooldown_ms: COOLDOWN_MS,
            min_explained_bytes: MIN_EXPLAINED_BYTES,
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
    /// The phase a SIGKILL that could not be sent was decided in.
    restore: Option<Phase>,
}

/// Memory is back when it is above this: the warn's own clear level.
pub fn clear_level(floor: u64) -> u64 {
    floor + floor / 2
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
            restore: None,
        }
    }

    /// A SIGKILL that could not be sent (the pinned target was being
    /// refreshed at that instant): decide it again at the next sample.
    pub fn retry_kill(&mut self) {
        if let Some(phase) = self.restore.take() {
            self.phase = phase;
        }
    }

    /// Whether a SIGTERM was sent and the episode is still going.
    pub fn is_termed(&self) -> bool {
        matches!(self.phase, Phase::Termed { .. })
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
        // By index: this runs on the guard's thread, which allocates nothing.
        let mut first = None;
        let mut count = 0usize;
        for (i, (t, _)) in self.hist[..self.len].iter().enumerate() {
            if t_now.saturating_sub(*t) <= RATE_WINDOW_MS {
                first.get_or_insert(i);
                count += 1;
            }
        }
        let (t_old, avail_old) = self.hist[first?];
        if count < RATE_MIN_SAMPLES {
            return None;
        }
        let span = t_now.saturating_sub(t_old);
        if span < RATE_MIN_SPAN_MS || avail_old <= avail_now {
            return None;
        }
        Some((avail_old - avail_now) as f64 * 1000.0 / span as f64)
    }

    /// Whether each of the newest samples is lower than the one before it.
    fn still_falling(&self) -> bool {
        if self.len <= FAST_RECENT {
            return false;
        }
        (self.len - FAST_RECENT..self.len).all(|i| self.hist[i].1 < self.hist[i - 1].1)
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
        self.step_with(s, floor, warning, loading, false)
    }

    /// As [`step`], and `gone` says the container that was asked has gone.
    pub fn step_with(
        &mut self,
        s: &Sample,
        floor: u64,
        warning: bool,
        loading: bool,
        gone: bool,
    ) -> Action {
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
                // The episode is over when the one that was asked is gone, or
                // when memory is back: nothing is killed for a shortage that
                // no longer is, and never a different container for it.
                if gone {
                    self.phase = Phase::Cooling {
                        until: s.t_ms + self.rules.cooldown_ms,
                    };
                    return Action::None;
                }
                if s.avail >= clear_level(floor) {
                    self.phase = Phase::Cooling {
                        until: s.t_ms + self.rules.cooldown_ms,
                    };
                    return Action::None;
                }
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
                        self.restore = Some(self.phase);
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
                let pressed = s.psi_full_avg10.is_some_and(|p| p >= FAST_PSI_FULL_AVG10);
                let fast = loading
                    && s.avail < floor
                    && pressed
                    && self.still_falling()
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
    /// The run's generation label: which launch of the run this container is.
    pub generation: String,
    pub created_s: u64,
    /// Seconds since it was created.
    pub age_s: u64,
    /// Its cgroup, from its main process (`0::/…`).
    pub cgroup: String,
    /// The container's own process 1, on the host.
    pub pid: u32,
    /// Whether the control plane said, lately, that the run is still loading.
    /// A run the agent was not told of is serving.
    pub loading: bool,
    /// `memory.current`, for the event.
    pub held: u64,
    /// Growth of `held` over the last 30 s (or since it was first seen).
    pub growth: u64,
    /// What this run's growth accounts for over the window: the larger of the
    /// growth of its anonymous, shared and kernel memory and of the GPU memory
    /// its processes hold. The larger, not the sum: the same bytes may be in
    /// both, and counting them twice would explain a shortage that is not.
    pub explained: u64,
    /// Whether NVML said what every GPU process of the run holds.
    pub gpu_known: bool,
}

/// The candidates that explain the shortage, then the one to stop, or `None`.
/// Pure. A run that grew less than `min_explained` is not a candidate however
/// young, old or large it is.
pub fn choose(candidates: &[Candidate], min_explained: u64) -> Option<usize> {
    let eligible: Vec<usize> = (0..candidates.len())
        .filter(|i| candidates[*i].explained >= min_explained)
        .collect();
    let latest = |i: &usize| (candidates[*i].created_s, *i);
    let loading = eligible
        .iter()
        .copied()
        .filter(|i| candidates[*i].loading)
        .max_by_key(latest);
    loading.or_else(|| {
        eligible
            .iter()
            .copied()
            .max_by_key(|i| (candidates[*i].explained, candidates[*i].created_s, *i))
    })
}

/// Whether `pid`'s cgroup belongs to one of the candidates: it is the
/// container's cgroup or below it. A process in a cgroup *above* a container
/// (the one both share) is not the container's.
pub fn owned_by(cgroup_file: &str, candidates: &[Candidate]) -> Option<usize> {
    let path = cgroup_path(cgroup_file)?;
    candidates
        .iter()
        .position(|c| path == c.cgroup || path.starts_with(&format!("{}/", c.cgroup)))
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
    pub generation: String,
    /// The install label: whose container this is. Empty on one created
    /// before the label existed.
    pub install: String,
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
            let label = |key: &str| {
                labels_map
                    .get(key)
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string()
            };
            Some(Listed {
                id,
                name,
                deployment,
                rank: label(labels::RANK),
                generation: label(labels::GENERATION),
                install: label(labels::INSTALL),
                created_s: item.get("Created").and_then(Value::as_u64).unwrap_or(0),
            })
        })
        .collect()
}

/// One reading of a container.
struct Point {
    t: u64,
    held: u64,
    charged: u64,
    gpu: Option<u64>,
}

/// What the writer's thread tells the tracker besides the runtime's list.
pub struct ObserveCtx<'a> {
    /// This node's install id; empty means "unknown", and then nothing is ours.
    pub install: &'a str,
    /// Deployments the control plane said are loading, lately.
    pub loading: &'a HashSet<String>,
    /// GPU memory by pid; `None` for a pid NVML would not say. `None` for the
    /// whole map: NVML could not be read.
    pub gpu: Option<&'a HashMap<u32, Option<u64>>>,
    /// NVML has answered on this node before: its silence now is a blindness
    /// (what else uses the GPU memory cannot be seen), not a node without a
    /// GPU.
    pub gpu_expected: bool,
}

/// What one look at the node showed.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct View {
    pub candidates: Vec<Candidate>,
    /// Our containers that carry no install label (started before the label
    /// existed): never stopped, and the page says they need a redeploy.
    pub uncovered: usize,
    /// How far available memory fell over the window, or `None` when it could
    /// not be read.
    pub drop: Option<u64>,
    /// How much the processes that are not ours grew by over the window.
    pub foreign_growth: u64,
    /// A process that is not ours has GPU memory NVML would not size: what
    /// else grew is unknown, and unknown is never zero.
    pub foreign_gpu_unknown: bool,
    /// The biggest process that is not ours.
    pub top_foreign: Option<(u32, String, u64)>,
}

/// Why nothing was stopped.
#[derive(Debug, Clone, PartialEq)]
pub enum NoTarget {
    /// None of our runs is on this node.
    NoRuns,
    /// What is not ours grew at least as much as the run would explain.
    Foreign {
        pid: u32,
        comm: String,
        rss: u64,
        foreign_growth: u64,
        explained: u64,
    },
    /// No run's growth accounts for the shortage: the memory that fell cannot
    /// be attributed to one of ours, and the guard does not guess.
    Unexplained {
        explained: u64,
        drop: Option<u64>,
        needed: u64,
    },
    /// Something that is not ours holds GPU memory NVML would not size, so
    /// what else grew cannot be said.
    ForeignUnknown,
}

impl NoTarget {
    pub fn reason(&self) -> &'static str {
        match self {
            NoTarget::NoRuns => "no_run_to_stop",
            NoTarget::Foreign { .. } => "top_not_ours",
            NoTarget::Unexplained { .. } => "growth_unexplained",
            NoTarget::ForeignUnknown => "foreign_gpu_unknown",
        }
    }
}

const PAGE: u64 = 4096;

/// Memory of each container over the last 30 s, and where each lives.
pub struct Tracker {
    proc_root: PathBuf,
    cgroup_root: PathBuf,
    history: HashMap<String, VecDeque<Point>>,
    cgroups: HashMap<String, (u32, String)>,
    avail: VecDeque<(u64, u64)>,
    /// Whether each look in the window had GPU figures.
    gpu_seen: VecDeque<(u64, bool)>,
    /// Every process that is not ours: its readings over the window and when
    /// it was first seen.
    foreign: HashMap<u32, ForeignProc>,
    /// When the first scan of other processes was made: what was there then is
    /// the baseline; what appears later is new.
    foreign_since: Option<u64>,
}

struct ForeignProc {
    first_seen: u64,
    /// Present at the first scan, so its earlier size is not known.
    baseline: bool,
    points: VecDeque<(u64, u64)>,
}

fn read_u64(path: &Path) -> Option<u64> {
    std::fs::read_to_string(path).ok()?.trim().parse().ok()
}

/// `anon + shmem + kernel` of a `memory.stat`: what is charged to the group
/// and is not page cache the kernel can give back. Returned with `swapcached`,
/// the pages that are both in memory and in swap.
fn charged_of(stat: &str) -> (u64, u64) {
    let mut charged = 0u64;
    let mut swapcached = 0u64;
    for l in stat.lines() {
        let Some((k, v)) = l.split_once(' ') else {
            continue;
        };
        let Ok(v) = v.trim().parse::<u64>() else {
            continue;
        };
        match k {
            "anon" | "shmem" | "kernel" => charged += v,
            "swapcached" => swapcached = v,
            _ => {}
        }
    }
    (charged, swapcached)
}

fn mem_available(proc_root: &Path) -> Option<u64> {
    let text = std::fs::read_to_string(proc_root.join("meminfo")).ok()?;
    let kb: u64 = text
        .lines()
        .find_map(|l| l.strip_prefix("MemAvailable:"))?
        .split_whitespace()
        .next()?
        .parse()
        .ok()?;
    Some(kb * 1024)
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
            avail: VecDeque::new(),
            gpu_seen: VecDeque::new(),
            foreign: HashMap::new(),
            foreign_since: None,
        }
    }

    pub fn proc_root(&self) -> &Path {
        &self.proc_root
    }

    pub fn cgroup_root(&self) -> &Path {
        &self.cgroup_root
    }

    /// Where a container lives now. What was resolved before is believed only
    /// while its main process is still in the same cgroup: a restarted
    /// container has a new process, a recycled pid is somewhere else, and
    /// either asks the runtime again.
    fn resolve(
        &mut self,
        l: &Listed,
        pid_of: &mut impl FnMut(&str) -> Option<u32>,
    ) -> Option<(u32, String)> {
        let read = |pid: u32| {
            std::fs::read_to_string(self.proc_root.join(pid.to_string()).join("cgroup"))
                .ok()
                .and_then(|t| cgroup_path(&t))
        };
        if let Some((pid, path)) = self.cgroups.get(&l.id) {
            if read(*pid).as_deref() == Some(path.as_str()) {
                return Some((*pid, path.clone()));
            }
        }
        self.cgroups.remove(&l.id);
        let pid = pid_of(&l.id)?;
        let path = read(pid)?;
        self.cgroups.insert(l.id.clone(), (pid, path.clone()));
        Some((pid, path))
    }

    /// Read the memory of every listed container of ours, and of everything
    /// else, and say what each holds and how it has grown. A container that
    /// cannot be read is left out, never counted as holding nothing.
    pub fn observe(
        &mut self,
        now_ms: u64,
        now_s: u64,
        listed: &[Listed],
        ctx: &ObserveCtx,
        mut pid_of: impl FnMut(&str) -> Option<u32>,
    ) -> View {
        let live: Vec<&str> = listed.iter().map(|l| l.id.as_str()).collect();
        self.history.retain(|id, _| live.contains(&id.as_str()));
        self.cgroups.retain(|id, _| live.contains(&id.as_str()));
        let window = |t: u64| now_ms.saturating_sub(t) > GROWTH_WINDOW_MS;

        if let Some(a) = mem_available(&self.proc_root) {
            self.avail.push_back((now_ms, a));
        }
        while self.avail.front().is_some_and(|(t, _)| window(*t)) {
            self.avail.pop_front();
        }
        let drop = self.avail.back().map(|(_, now)| {
            let peak = self.avail.iter().map(|(_, a)| *a).max().unwrap_or(*now);
            peak.saturating_sub(*now)
        });

        let mut uncovered = 0;
        let mut candidates = Vec::new();
        for l in listed {
            if l.install.is_empty() {
                uncovered += 1;
                continue;
            }
            if ctx.install.is_empty() || l.install != ctx.install {
                continue; // another install's: not ours, never touched
            }
            let Some((pid, cgroup)) = self.resolve(l, &mut pid_of) else {
                continue;
            };
            let dir = self.cgroup_root.join(cgroup.trim_start_matches('/'));
            let (Some(held), Some(stat)) = (
                read_u64(&dir.join("memory.current")),
                std::fs::read_to_string(dir.join("memory.stat")).ok(),
            ) else {
                continue;
            };
            // Memory that was swapped out and comes back is not growth: anon
            // falls when it goes and rises when it returns. What the group
            // holds is anon + shmem + kernel + what is in swap, less the pages
            // that are in both. `memory.stat` has no `swap` line on every
            // kernel, so the group's own file is read; a group whose swap
            // cannot be read is unknown, and unknown is left out, never zero.
            let Some(swap) = read_u64(&dir.join("memory.swap.current")) else {
                continue;
            };
            let (resident, swapcached) = charged_of(&stat);
            let charged = (resident + swap).saturating_sub(swapcached);
            let gpu = ctx.gpu.and_then(|map| {
                let procs = std::fs::read_to_string(dir.join("cgroup.procs")).ok()?;
                let mut sum = 0u64;
                for pid in procs.lines().filter_map(|l| l.trim().parse::<u32>().ok()) {
                    if let Some(entry) = map.get(&pid) {
                        sum += (*entry)?; // a pid NVML would not size: unknown
                    }
                }
                Some(sum)
            });
            let history = self.history.entry(l.id.clone()).or_default();
            history.push_back(Point {
                t: now_ms,
                held,
                charged,
                gpu,
            });
            while history.front().is_some_and(|p| window(p.t)) {
                history.pop_front();
            }
            let oldest = history.front().expect("a point was just pushed");
            let charged_growth = charged.saturating_sub(oldest.charged);
            let gpu_growth = match (gpu, oldest.gpu) {
                (Some(n), Some(o)) => Some(n.saturating_sub(o)),
                _ => None,
            };
            candidates.push(Candidate {
                id: l.id.clone(),
                name: l.name.clone(),
                deployment: l.deployment.clone(),
                rank: l.rank.clone(),
                generation: l.generation.clone(),
                created_s: l.created_s,
                age_s: now_s.saturating_sub(l.created_s),
                cgroup,
                pid,
                loading: ctx.loading.contains(&l.deployment),
                held,
                growth: held.saturating_sub(oldest.held),
                explained: charged_growth.max(gpu_growth.unwrap_or(0)),
                gpu_known: gpu_growth.is_some(),
            });
        }

        // Everything that is not one of ours (our own runs without this
        // install's label and other installs' count as not ours): a parallel
        // build is many small processes, and one of them is never the biggest.
        // Each process's growth is counted where it is positive, and the
        // growths are summed, so one that ends does not hide another that
        // grows; a process that is new in the window counts in full. On a
        // unified-memory GPU the CUDA allocations are in neither the cgroup nor
        // the RSS, so a process's GPU memory (NVML, per pid) counts with its
        // resident memory: a foreign load is seen the same way ours is.
        let first_scan = self.foreign_since.is_none();
        self.foreign_since.get_or_insert(now_ms);
        // Foreign GPU growth is read like with like. NVML silent on a node where
        // it has answered, or a window whose first look had GPU figures and
        // this one has none (or the other way round), would put the whole GPU
        // memory in, or leave it out, of what else grew: that is unknown.
        let gpu_now = ctx.gpu.is_some();
        self.gpu_seen.push_back((now_ms, gpu_now));
        while self.gpu_seen.front().is_some_and(|(t, _)| window(*t)) {
            self.gpu_seen.pop_front();
        }
        let mut foreign_gpu_unknown = (ctx.gpu.is_none() && ctx.gpu_expected)
            || self.gpu_seen.iter().any(|(_, seen)| *seen != gpu_now);
        let mut top: Option<(u32, u64)> = None;
        let mut seen: HashSet<u32> = HashSet::new();
        if let Ok(dir) = std::fs::read_dir(&self.proc_root) {
            for entry in dir.flatten() {
                let Some(pid) = entry
                    .file_name()
                    .to_str()
                    .and_then(|n| n.parse::<u32>().ok())
                else {
                    continue;
                };
                let Ok(cgroup) = std::fs::read_to_string(entry.path().join("cgroup")) else {
                    continue;
                };
                if owned_by(&cgroup, &candidates).is_some() {
                    continue;
                }
                let Ok(statm) = std::fs::read_to_string(entry.path().join("statm")) else {
                    continue;
                };
                let mut f = statm.split_whitespace().skip(1);
                let resident: u64 = f.next().and_then(|w| w.parse().ok()).unwrap_or(0);
                let shared: u64 = f.next().and_then(|w| w.parse().ok()).unwrap_or(0);
                let mut bytes = resident.saturating_sub(shared) * PAGE;
                match ctx.gpu.and_then(|m| m.get(&pid)) {
                    Some(Some(n)) => bytes += n,
                    Some(None) => foreign_gpu_unknown = true,
                    None => {}
                }
                seen.insert(pid);
                if top.is_none_or(|(_, b)| bytes > b) {
                    top = Some((pid, bytes));
                }
                let p = self.foreign.entry(pid).or_insert_with(|| ForeignProc {
                    first_seen: now_ms,
                    baseline: first_scan,
                    points: VecDeque::new(),
                });
                p.points.push_back((now_ms, bytes));
                while p.points.front().is_some_and(|(t, _)| window(*t)) {
                    p.points.pop_front();
                }
            }
        }
        self.foreign.retain(|pid, _| seen.contains(pid));
        let mut foreign_growth = 0u64;
        for p in self.foreign.values() {
            let Some((_, now)) = p.points.back() else {
                continue;
            };
            // Its size at the start of the window; nothing, when it was not
            // there (and the first scan could not tell what it was before).
            let before = if p.baseline || now_ms.saturating_sub(p.first_seen) > GROWTH_WINDOW_MS {
                p.points.front().map_or(*now, |(_, b)| *b)
            } else {
                0
            };
            foreign_growth += now.saturating_sub(before);
        }
        let top_foreign = top.map(|(pid, bytes)| {
            let comm = std::fs::read_to_string(self.proc_root.join(pid.to_string()).join("comm"))
                .map(|c| c.trim().to_string())
                .unwrap_or_default();
            (pid, comm, bytes)
        });
        View {
            candidates,
            uncovered,
            drop,
            foreign_growth,
            foreign_gpu_unknown,
            top_foreign,
        }
    }

    /// The run to stop, or why none is. When in doubt: none.
    pub fn target(&self, view: &View, min_explained: u64) -> Result<usize, NoTarget> {
        if view.candidates.is_empty() {
            return Err(NoTarget::NoRuns);
        }
        let best = view
            .candidates
            .iter()
            .map(|c| c.explained)
            .max()
            .unwrap_or(0);
        let Some(index) = choose(&view.candidates, min_explained) else {
            return Err(NoTarget::Unexplained {
                explained: best,
                drop: view.drop,
                needed: min_explained,
            });
        };
        let chosen = &view.candidates[index];
        if view.foreign_gpu_unknown {
            return Err(NoTarget::ForeignUnknown);
        }
        if let Some((pid, comm, rss)) = &view.top_foreign {
            if view.foreign_growth > chosen.explained {
                return Err(NoTarget::Foreign {
                    pid: *pid,
                    comm: comm.clone(),
                    rss: *rss,
                    foreign_growth: view.foreign_growth,
                    explained: chosen.explained,
                });
            }
        }
        match view.drop {
            Some(drop) if chosen.explained.saturating_mul(2) >= drop => Ok(index),
            drop => Err(NoTarget::Unexplained {
                explained: chosen.explained,
                drop,
                needed: min_explained,
            }),
        }
    }
}

impl Default for Tracker {
    fn default() -> Self {
        Self::new()
    }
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

/// Whether the container has gone, from what is observed: the runtime says it
/// is not running, or its cgroup holds no process any more (which a runtime
/// that is itself starved can still be asked of through the kernel).
pub fn gone(socket: &Path, c: &Candidate, cgroup_root: &Path) -> bool {
    if is_running(socket, &c.id) == Some(false) {
        return true;
    }
    let events = cgroup_root
        .join(c.cgroup.trim_start_matches('/'))
        .join("cgroup.events");
    match std::fs::read_to_string(events) {
        Ok(text) => text.lines().any(|l| l.trim() == "populated 0"),
        Err(e) => e.kind() == std::io::ErrorKind::NotFound,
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
    /// At least one process was signalled, or the runtime was written to.
    /// Whether anything died is observed afterwards, not assumed.
    Sent,
    /// Nothing is armed: no candidate, or nobody was asked.
    NoTarget,
    /// Nothing could be signalled and the write failed.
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

struct PidFd {
    pid: u32,
    fd: std::os::fd::OwnedFd,
    /// The container's own process 1.
    main: bool,
}

/// A container chosen to be stopped, with what the two signals need ready.
///
/// **SIGTERM goes to the engine, not to the container.** A run's container
/// keeps a `sleep infinity` as its process 1 and the engine is an `exec`
/// inside it, so a SIGTERM to the container reaches a process 1 that ignores
/// it: the engine would never hear it. The engine's processes are in the
/// container's cgroup, and the agent signals them itself, through pidfds
/// opened (and checked to still be in that cgroup) while the container was
/// chosen, which cannot reach a process that has since died and whose number
/// was reused.
///
/// **SIGKILL goes to the same processes first and to the runtime second.** The
/// runtime's daemon may be as starved as everything else, and a pidfd needs
/// nothing from it. The write to its socket follows for what the pidfds
/// missed (a process started since they were opened). A signal that was sent
/// is not a process that died: the writer observes that.
pub struct Armed {
    pub generation: u64,
    pub candidate: Candidate,
    pub loading: bool,
    pidfds: Vec<PidFd>,
    kill: Ready,
    /// An engine process was seen in the container at some point: what
    /// "the engine has exited" can be judged against.
    had_engines: bool,
    /// An engine process had an NVIDIA device open: a CUDA client that dies
    /// mid-work can leave a GB10 at full clock, so the GPU is settled once
    /// the engine is gone (the control plane's later teardown finds no device
    /// open and would not).
    pub had_device: bool,
}

impl Armed {
    pub fn arm(
        socket: &Path,
        generation: u64,
        candidate: Candidate,
        proc_root: &Path,
        cgroup_root: &Path,
    ) -> std::io::Result<Armed> {
        let pidfds = open_pidfds(proc_root, cgroup_root, &candidate);
        Ok(Armed {
            generation,
            loading: candidate.loading,
            had_engines: pidfds.iter().any(|p| !p.main),
            had_device: engine_has_device(proc_root, &pidfds),
            pidfds,
            kill: Ready::open(socket, &candidate.id, Signal::Kill)?,
            candidate,
        })
    }

    /// Open the connection and the pidfds again, for a target that is held
    /// while memory is short: a connection the runtime closed for being idle
    /// is not what a SIGKILL should find.
    pub fn refresh(
        &mut self,
        socket: &Path,
        proc_root: &Path,
        cgroup_root: &Path,
    ) -> std::io::Result<()> {
        self.kill = Ready::open(socket, &self.candidate.id, Signal::Kill)?;
        self.pidfds = open_pidfds(proc_root, cgroup_root, &self.candidate);
        self.had_engines |= self.pidfds.iter().any(|p| !p.main);
        self.had_device |= engine_has_device(proc_root, &self.pidfds);
        Ok(())
    }

    /// The engine has exited though the container stays up (its process 1 is
    /// a `sleep`, which a SIGTERM that worked leaves running): engine
    /// processes were there, and the container's cgroup holds nothing but its
    /// own process 1 now. Judged from the kernel, never from the runtime.
    pub fn engines_gone(&self, cgroup_root: &Path) -> bool {
        if !self.had_engines {
            return false;
        }
        let path = cgroup_root
            .join(self.candidate.cgroup.trim_start_matches('/'))
            .join("cgroup.procs");
        match std::fs::read_to_string(path) {
            Ok(text) => cgroup_pids(&text).iter().all(|p| *p == self.candidate.pid),
            Err(e) => e.kind() == std::io::ErrorKind::NotFound,
        }
    }

    /// How many processes a SIGTERM would reach.
    pub fn engine_processes(&self) -> usize {
        self.pidfds.iter().filter(|p| !p.main).count()
    }

    /// Send the signal. Neither signal allocates or waits.
    pub fn fire(&self, signal: Signal) -> Fired {
        match signal {
            Signal::Term => {
                let delivered = self
                    .pidfds
                    .iter()
                    .filter(|p| !p.main)
                    .filter(|p| signal_pidfd(p.fd.as_raw_fd(), libc::SIGTERM))
                    .count();
                if delivered > 0 {
                    Fired::Sent
                } else {
                    Fired::WriteFailed
                }
            }
            Signal::Kill => {
                let delivered = self
                    .pidfds
                    .iter()
                    .filter(|p| signal_pidfd(p.fd.as_raw_fd(), libc::SIGKILL))
                    .count();
                let written = self.kill.send();
                if delivered > 0 || written {
                    Fired::Sent
                } else {
                    Fired::WriteFailed
                }
            }
        }
    }
}

fn engine_has_device(proc_root: &Path, pidfds: &[PidFd]) -> bool {
    pidfds
        .iter()
        .filter(|p| !p.main)
        .any(|p| super::gpu_settle::holds_gpu(proc_root, p.pid))
}

/// What to do about settling the GPU after a guard stop. Pure.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Settle {
    /// Not yet: the engine is still there, memory is short (a CUDA context
    /// needs some), or a settle is already running.
    Wait,
    /// Settle now.
    Now,
    /// Nothing to settle, or too long ago to matter.
    Drop,
}

/// How long a stopped engine is waited for before the GPU is given up on.
pub const SETTLE_WATCH: Duration = Duration::from_secs(600);

pub fn settle_due(
    had_device: bool,
    gone: bool,
    short: bool,
    waited: Duration,
    in_flight: bool,
) -> Settle {
    if !had_device || waited > SETTLE_WATCH {
        return Settle::Drop;
    }
    if !gone || short || in_flight {
        return Settle::Wait;
    }
    Settle::Now
}

/// The pids in a cgroup's `cgroup.procs`.
pub fn cgroup_pids(procs: &str) -> Vec<u32> {
    procs
        .lines()
        .filter_map(|l| l.trim().parse::<u32>().ok())
        .filter(|pid| *pid > 1)
        .collect()
}

/// A pidfd for each process of the container, each checked after it was opened
/// to be in the container's cgroup: a pid read from the file a moment ago may
/// be another process by the time it is opened.
#[cfg(target_os = "linux")]
fn open_pidfds(proc_root: &Path, cgroup_root: &Path, c: &Candidate) -> Vec<PidFd> {
    use std::os::fd::FromRawFd;
    let path = cgroup_root
        .join(c.cgroup.trim_start_matches('/'))
        .join("cgroup.procs");
    let Ok(text) = std::fs::read_to_string(path) else {
        return Vec::new();
    };
    cgroup_pids(&text)
        .into_iter()
        .filter_map(|pid| {
            // SAFETY: a plain syscall with integer arguments.
            let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid as libc::c_long, 0) };
            if fd < 0 {
                return None;
            }
            // SAFETY: a non-negative result is a descriptor that is ours.
            let fd = unsafe { std::os::fd::OwnedFd::from_raw_fd(fd as i32) };
            let now = std::fs::read_to_string(proc_root.join(pid.to_string()).join("cgroup"))
                .ok()
                .and_then(|t| cgroup_path(&t));
            (now.as_deref() == Some(c.cgroup.as_str())).then_some(PidFd {
                pid,
                fd,
                main: pid == c.pid,
            })
        })
        .collect()
}

#[cfg(not(target_os = "linux"))]
fn open_pidfds(_: &Path, _: &Path, _: &Candidate) -> Vec<PidFd> {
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
                sample(t, gb(avail), Some(5.0))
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

    /// The freeze: 1 GB free, warned from the start; the term goes at 10 s.
    fn held_until(stopper: &mut Stopper, until_ms: u64) -> Vec<(u64, Action)> {
        let flat: Vec<Sample> = (0..until_ms / 200)
            .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
            .collect();
        actions(stopper, &flat, true, false)
    }

    #[test]
    fn memory_that_comes_back_after_sigterm_ends_the_episode_with_no_kill() {
        let mut stopper = Stopper::new(StopRules::default());
        assert!(matches!(
            held_until(&mut stopper, 11_000)[0].1,
            Action::Term(_)
        ));
        assert!(stopper.is_termed());
        // The run that was asked exits at 3 s and memory comes back to 20 GB:
        // nothing is killed, 17 s later or ever, for a shortage that is over.
        let mut later = Vec::new();
        for i in 55..1000u64 {
            let t = i * 200;
            let a = stopper.step_with(&sample(t, gb(20.0), Some(0.0)), floor(), true, false, false);
            if a != Action::None {
                later.push((t, a));
            }
        }
        assert!(later.is_empty(), "{later:?}");
        assert!(!stopper.is_termed());
    }

    #[test]
    fn a_container_that_is_gone_ends_the_episode_whatever_memory_does_next() {
        for next_avail in [gb(1.0), gb(0.2)] {
            let mut stopper = Stopper::new(StopRules::default());
            assert!(matches!(
                held_until(&mut stopper, 11_000)[0].1,
                Action::Term(_)
            ));
            let mut later = Vec::new();
            // The cooldown (30 s) is still running for all of this.
            for i in 55..200u64 {
                let t = i * 200;
                let a = stopper.step_with(
                    &sample(t, next_avail, Some(80.0)),
                    floor(),
                    true,
                    false,
                    true,
                );
                if a != Action::None {
                    later.push(a);
                }
            }
            assert!(later.is_empty(), "{later:?}");
        }
    }

    #[test]
    fn a_kill_that_could_not_be_sent_is_decided_again_at_the_next_sample() {
        let mut stopper = Stopper::new(StopRules::default());
        let done = held_until(&mut stopper, 40_000);
        let (t, kill) = done[1];
        assert!(matches!(kill, Action::Kill(_)));
        // The guard found the pinned target locked: the kill is not lost.
        stopper.retry_kill();
        let again = stopper.step_with(
            &sample(t + 200, gb(1.0), Some(8.0)),
            floor(),
            true,
            false,
            false,
        );
        assert!(matches!(again, Action::Kill(_)), "{again:?}");
        // And once it is sent, the cooldown holds.
        let after = stopper.step_with(
            &sample(t + 400, gb(1.0), Some(8.0)),
            floor(),
            true,
            false,
            false,
        );
        assert_eq!(after, Action::None);
    }

    #[test]
    fn a_load_that_levelled_off_under_the_floor_is_never_stopped() {
        // 3 GiB a second down to 2.9 GiB (under the 3.2 GiB floor), then flat.
        // The two-second average still shows a fall for a moment after it
        // stopped; the newest samples do not.
        let mut stopper = Stopper::new(StopRules::default());
        let series = load(100.0, 2.9, 3.0, 60);
        assert!(series.last().unwrap().avail < floor());
        assert!(actions(&mut stopper, &series, false, true).is_empty());
    }

    #[test]
    fn the_fast_path_needs_some_pressure_and_an_unreadable_pressure_file_is_none() {
        let series = load(100.0, 0.0, 4.0, 40);
        for psi in [None, Some(0.0), Some(0.5)] {
            let mut stopper = Stopper::new(StopRules::default());
            let silent: Vec<Sample> = series
                .iter()
                .map(|s| sample(s.t_ms, s.avail, psi))
                .collect();
            assert!(
                actions(&mut stopper, &silent, false, true).is_empty(),
                "psi {psi:?}"
            );
        }
        let mut stopper = Stopper::new(StopRules::default());
        assert!(!actions(&mut stopper, &series, false, true).is_empty());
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

    fn cand(id: &str, created_s: u64, loading: bool, held_gb: u64, explained_gb: u64) -> Candidate {
        Candidate {
            id: id.repeat(64),
            name: format!("run-{id}"),
            deployment: format!("dep-{id}"),
            rank: "0".into(),
            generation: "1".into(),
            created_s,
            age_s: 100,
            cgroup: format!("/c/{id}"),
            pid: 0,
            loading,
            held: held_gb * GIB,
            growth: explained_gb * GIB,
            explained: explained_gb * GIB,
            gpu_known: true,
        }
    }

    const MIN: u64 = MIN_EXPLAINED_BYTES;

    #[test]
    fn a_loading_run_that_explains_the_shortage_is_chosen_first_the_latest_of_them() {
        let c = [
            cand("a", 100, false, 90, 8), // the big serving run, growing too
            cand("b", 4000, true, 20, 5), // loading
            cand("c", 4100, true, 10, 3), // loading, later
            cand("d", 4200, false, 1, 0), // young, not growing
        ];
        assert_eq!(choose(&c, MIN), Some(2));
    }

    #[test]
    fn without_a_loading_run_the_fastest_growth_is_chosen_never_the_largest() {
        let c = [
            cand("a", 100, false, 90, 0),
            cand("b", 200, false, 20, 2),
            cand("c", 300, false, 10, 2),
        ];
        // The two that grew grew the same: the later start wins; the 90 GB
        // run, which did not grow, is not touched.
        assert_eq!(choose(&c, MIN), Some(2));
        assert_eq!(choose(&[], MIN), None);
    }

    #[test]
    fn a_run_that_did_not_grow_is_never_chosen_whatever_its_age_or_its_loading() {
        // A serving run with growth zero, a young one with none, and one the
        // control plane calls loading that has grown nothing: none of them.
        let c = [
            cand("a", 100, false, 90, 0),
            cand("b", 9000, false, 1, 0),
            cand("c", 9100, true, 1, 0),
        ];
        assert_eq!(choose(&c, MIN), None);
        // And under the least, however much it is: 100 MB is not 512.
        let mut small = cand("d", 1, true, 1, 0);
        small.explained = 100 * 1024 * 1024;
        assert_eq!(choose(&[small], MIN), None);
    }

    #[test]
    fn the_list_keeps_only_running_containers_with_our_labels() {
        let id = |c: char| c.to_string().repeat(64);
        let body = serde_json::json!([
            {"Id": id('a'), "Names": ["/ours"], "State": "running", "Created": 5,
             "Labels": {"spark-pulse.managed": "true", "spark-pulse.deployment": "dep1",
                        "spark-pulse.rank": "1", "spark-pulse.generation": "3",
                        "spark-pulse.install": "inst"}},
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
        assert_eq!(listed[0].generation, "3");
        assert_eq!(listed[0].install, "inst");
        assert!(parse_list(b"not json").is_empty());
    }

    #[test]
    fn a_process_belongs_to_a_container_by_its_cgroup_and_an_ancestor_is_not_its_own() {
        let c = [cand("a", 1, false, 1, 0)];
        assert_eq!(owned_by("0::/c/a\n", &c), Some(0));
        assert_eq!(owned_by("0::/c/a/sub\n", &c), Some(0));
        assert_eq!(owned_by("0::/c/ab\n", &c), None);
        // The cgroup the container sits in is shared with everything else in
        // it: a process there is not the container's.
        assert_eq!(owned_by("0::/c\n", &c), None);
        assert_eq!(owned_by("0::/\n", &c), None);
        assert_eq!(owned_by("0::/user.slice/other.scope\n", &c), None);
        assert_eq!(owned_by("garbage", &c), None);
    }

    // ---- a node on disk: /proc and the control groups --------------------------

    struct Node {
        proc: tempfile::TempDir,
        cg: tempfile::TempDir,
    }

    fn node() -> Node {
        Node {
            proc: tempfile::tempdir().unwrap(),
            cg: tempfile::tempdir().unwrap(),
        }
    }

    impl Node {
        fn meminfo(&self, avail_gb: u64) {
            std::fs::write(
                self.proc.path().join("meminfo"),
                format!(
                    "MemTotal: 134217728 kB\nMemAvailable: {} kB\n",
                    avail_gb * 1024 * 1024
                ),
            )
            .unwrap();
        }

        /// A process: `resident` and `shared` pages, in `cgroup`.
        fn process(&self, pid: u32, cgroup: &str, resident: u64, shared: u64, comm: &str) {
            let d = self.proc.path().join(pid.to_string());
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("cgroup"), format!("0::{cgroup}\n")).unwrap();
            std::fs::write(
                d.join("statm"),
                format!("{resident} {resident} {shared} 0 0 0 0\n"),
            )
            .unwrap();
            std::fs::write(d.join("comm"), format!("{comm}\n")).unwrap();
        }

        fn forget(&self, pid: u32) {
            std::fs::remove_dir_all(self.proc.path().join(pid.to_string())).unwrap();
        }

        /// A control group holding `anon` bytes of anonymous memory and the
        /// page cache that makes up the rest of `current`.
        fn group(&self, cgroup: &str, anon: u64, cache: u64, procs: &[u32]) {
            self.group_swapped(cgroup, anon, cache, 0, procs);
        }

        /// The same, with `swap` bytes of the group's memory out in swap.
        fn group_swapped(&self, cgroup: &str, anon: u64, cache: u64, swap: u64, procs: &[u32]) {
            let d = self.cg.path().join(cgroup.trim_start_matches('/'));
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("memory.current"), format!("{}\n", anon + cache)).unwrap();
            std::fs::write(
                d.join("memory.stat"),
                format!("anon {anon}\nfile {cache}\nshmem 0\nkernel 0\n"),
            )
            .unwrap();
            let list: Vec<String> = procs.iter().map(|p| p.to_string()).collect();
            std::fs::write(d.join("cgroup.procs"), list.join("\n")).unwrap();
            std::fs::write(d.join("memory.swap.current"), format!("{swap}\n")).unwrap();
        }

        fn tracker(&self) -> Tracker {
            Tracker::under(self.proc.path(), self.cg.path())
        }
    }

    fn listed(c: char, created_s: u64) -> Listed {
        Listed {
            id: c.to_string().repeat(64),
            name: format!("run-{c}"),
            deployment: format!("dep-{c}"),
            rank: "0".into(),
            generation: "1".into(),
            install: "mine".into(),
            created_s,
        }
    }

    fn ctx<'a>(
        loading: &'a HashSet<String>,
        gpu: Option<&'a HashMap<u32, Option<u64>>>,
    ) -> ObserveCtx<'a> {
        ObserveCtx {
            install: "mine",
            loading,
            gpu,
            gpu_expected: false,
        }
    }

    #[test]
    fn growth_is_what_the_last_thirty_seconds_charged_and_page_cache_is_not_growth() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        for (t, anon, cache) in [
            (0u64, GIB, 0),
            (10_000, 3 * GIB, 20 * GIB),
            (35_000, 6 * GIB, 40 * GIB),
        ] {
            n.group("/c/a", anon, cache, &[10]);
            let v = tracker.observe(t, 200, &l, &ctx(&none, None), |_| Some(10));
            assert_eq!(v.candidates.len(), 1);
            let c = &v.candidates[0];
            if t == 10_000 {
                assert_eq!(
                    c.explained,
                    2 * GIB,
                    "the cache that came with it is not growth"
                );
            }
            if t == 35_000 {
                // The first reading is older than 30 s and is gone.
                assert_eq!(c.explained, 3 * GIB);
                assert_eq!(c.held, 46 * GIB);
                assert_eq!(c.age_s, 100);
            }
        }
    }

    #[test]
    fn gpu_memory_the_cgroup_does_not_charge_explains_a_loading_run_when_nvml_says_it() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        // The cgroup's anonymous memory stays at 1 GiB while the engine's
        // weights land in GPU memory, which is the same memory on a GB10.
        n.group("/c/a", GIB, 0, &[10]);
        let before: HashMap<u32, Option<u64>> = [(10, Some(GIB))].into();
        let first = tracker.observe(0, 200, &l, &ctx(&none, Some(&before)), |_| Some(10));
        assert_eq!(first.candidates[0].explained, 0);
        let after: HashMap<u32, Option<u64>> = [(10, Some(60 * GIB))].into();
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, Some(&after)), |_| Some(10));
        assert_eq!(v.candidates[0].explained, 59 * GIB);
        assert!(v.candidates[0].gpu_known);
    }

    #[test]
    fn gpu_memory_nvml_will_not_size_is_unknown_and_explains_nothing() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        n.group("/c/a", GIB, 0, &[10]);
        let unknown: HashMap<u32, Option<u64>> = [(10, None)].into();
        tracker.observe(0, 200, &l, &ctx(&none, Some(&unknown)), |_| Some(10));
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, Some(&unknown)), |_| Some(10));
        assert_eq!(v.candidates[0].explained, 0);
        assert!(!v.candidates[0].gpu_known);
        // NVML not read at all is the same.
        let v = tracker.observe(21_000, 200, &l, &ctx(&none, None), |_| Some(10));
        assert_eq!(v.candidates[0].explained, 0);
        assert!(!v.candidates[0].gpu_known);
    }

    #[test]
    fn a_container_that_cannot_be_read_is_left_out_never_counted_as_nothing() {
        let n = node();
        n.meminfo(100);
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        assert!(tracker
            .observe(0, 200, &l, &ctx(&none, None), |_| None)
            .candidates
            .is_empty());
        n.process(10, "/c/a", 1000, 0, "engine");
        // No memory.stat yet.
        assert!(tracker
            .observe(0, 200, &l, &ctx(&none, None), |_| Some(10))
            .candidates
            .is_empty());
    }

    /// Two readings a window apart, the second with `grow_gb` more anonymous
    /// memory in `/c/a` and `avail_after` available.
    fn two_looks(n: &Node, tracker: &mut Tracker, grow_gb: u64, avail_after: u64) -> View {
        let l = [listed('a', 100)];
        let none = HashSet::new();
        n.meminfo(100);
        n.group("/c/a", GIB, 0, &[10]);
        tracker.observe(0, 200, &l, &ctx(&none, None), |_| Some(10));
        n.meminfo(avail_after);
        n.group("/c/a", GIB + grow_gb * GIB, 0, &[10]);
        tracker.observe(20_000, 200, &l, &ctx(&none, None), |_| Some(10))
    }

    #[test]
    fn a_run_whose_growth_explains_the_shortage_is_the_target() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        // Available fell by 90 GB; the run grew by 60: more than half.
        let v = two_looks(&n, &mut tracker, 60, 10);
        assert_eq!(v.drop, Some(90 * GIB));
        assert_eq!(tracker.target(&v, MIN), Ok(0));
    }

    #[test]
    fn memory_nobody_can_attribute_is_no_target_and_says_how_much() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        // Available fell by 90 GB; the run grew by 4: not half.
        let v = two_looks(&n, &mut tracker, 4, 10);
        match tracker.target(&v, MIN) {
            Err(NoTarget::Unexplained {
                explained,
                drop,
                needed,
            }) => {
                assert_eq!(explained, 4 * GIB);
                assert_eq!(drop, Some(90 * GIB));
                assert_eq!(needed, MIN);
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_serving_run_that_did_not_grow_is_not_stopped_for_a_shortage_someone_else_made() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let v = two_looks(&n, &mut tracker, 0, 2);
        assert!(matches!(
            tracker.target(&v, MIN),
            Err(NoTarget::Unexplained { explained: 0, .. })
        ));
    }

    #[test]
    fn an_unreadable_meminfo_is_doubt_and_doubt_stops_nothing() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        n.group("/c/a", GIB, 0, &[10]);
        tracker.observe(0, 200, &l, &ctx(&none, None), |_| Some(10));
        n.group("/c/a", 9 * GIB, 0, &[10]);
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, None), |_| Some(10));
        assert_eq!(v.drop, None);
        assert!(matches!(
            tracker.target(&v, MIN),
            Err(NoTarget::Unexplained { drop: None, .. })
        ));
    }

    #[test]
    fn many_small_processes_that_are_not_ours_outweigh_a_run_and_the_biggest_is_named() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        // A parallel build: forty compilers, none of them the biggest user.
        for i in 0..40u32 {
            n.process(1000 + i, "/user.slice/build.scope", 1000, 0, "cc1plus");
        }
        n.meminfo(100);
        n.group("/c/a", GIB, 0, &[10]);
        tracker.observe(0, 200, &l, &ctx(&none, None), |_| Some(10));
        // Each compiler grows by 400 MB (16 GB together); the run by 8 GB.
        for i in 0..40u32 {
            n.process(
                1000 + i,
                "/user.slice/build.scope",
                1000 + 100_000,
                0,
                "cc1plus",
            );
        }
        n.process(
            1007,
            "/user.slice/build.scope",
            1000 + 150_000,
            0,
            "cc1plus",
        );
        n.meminfo(70);
        n.group("/c/a", 9 * GIB, 0, &[10]);
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, None), |_| Some(10));
        assert!(v.foreign_growth > 8 * GIB);
        match tracker.target(&v, MIN) {
            Err(NoTarget::Foreign {
                pid,
                comm,
                rss,
                foreign_growth,
                explained,
            }) => {
                assert_eq!(pid, 1007);
                assert_eq!(comm, "cc1plus");
                assert_eq!(rss, 151_000 * PAGE);
                assert!(foreign_growth > explained);
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn memory_paged_back_in_is_not_growth_and_a_group_whose_swap_is_unknown_is_left_out() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        // A serving engine with 2 GiB resident and 6 GiB in swap; 3 GiB come
        // back in. anon rises by 3 GiB and swap falls by 3 GiB.
        n.group_swapped("/c/a", 2 * GIB, 0, 6 * GIB, &[10]);
        tracker.observe(0, 200, &l, &ctx(&none, None), |_| Some(10));
        n.meminfo(97);
        n.group_swapped("/c/a", 5 * GIB, 0, 3 * GIB, &[10]);
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, None), |_| Some(10));
        assert_eq!(v.candidates[0].explained, 0);
        assert!(tracker.target(&v, MIN).is_err());
        // Pages in both memory and swap are not counted twice.
        let stat = "anon 100\nswapcached 40\nfile 9\n";
        assert_eq!(charged_of(stat), (100, 40));
        // No `memory.swap.current`: unknown, so the group is left out.
        let file = n.cg.path().join("c/a/memory.swap.current");
        std::fs::remove_file(file).unwrap();
        let v = tracker.observe(21_000, 200, &l, &ctx(&none, None), |_| Some(10));
        assert!(v.candidates.is_empty());
    }

    #[test]
    fn what_else_grew_is_summed_per_process_and_one_that_ends_hides_nothing() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        n.process(500, "/user.slice/a.scope", 1000, 0, "cuda-a");
        n.process(501, "/user.slice/b.scope", 1000, 0, "cuda-b");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        n.meminfo(100);
        n.group("/c/a", GIB, 0, &[10]);
        let before: HashMap<u32, Option<u64>> =
            [(10, Some(0)), (500, Some(0)), (501, Some(40 * GIB))].into();
        tracker.observe(0, 200, &l, &ctx(&none, Some(&before)), |_| Some(10));
        // Ours +20 GiB; one foreign program +60 GiB of GPU memory, another
        // freed 40 GiB: the net is +20, but the growth is 60.
        n.meminfo(20);
        n.group("/c/a", 21 * GIB, 0, &[10]);
        let after: HashMap<u32, Option<u64>> =
            [(10, Some(0)), (500, Some(60 * GIB)), (501, Some(0))].into();
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, Some(&after)), |_| Some(10));
        assert_eq!(v.foreign_growth, 60 * GIB);
        assert!(matches!(
            tracker.target(&v, MIN),
            Err(NoTarget::Foreign { .. })
        ));
    }

    #[test]
    fn a_process_that_is_new_in_the_window_counts_in_full_and_the_first_scan_is_the_baseline() {
        let n = node();
        n.process(500, "/user.slice/a.scope", 100_000, 0, "old");
        let mut tracker = n.tracker();
        let none = HashSet::new();
        n.meminfo(100);
        let first = tracker.observe(0, 200, &[], &ctx(&none, None), |_| None);
        assert_eq!(
            first.foreign_growth, 0,
            "what was there at the start is the baseline"
        );
        n.process(501, "/user.slice/b.scope", 250_000, 0, "new");
        let v = tracker.observe(10_000, 200, &[], &ctx(&none, None), |_| None);
        assert_eq!(v.foreign_growth, 250_000 * PAGE);
    }

    #[test]
    fn a_foreign_load_that_lives_in_gpu_memory_counts_as_growth_of_that_process() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        n.process(500, "/user.slice/x.scope", 1000, 0, "python");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        // Our run grows 20 GB in its cgroup; a foreign process loads 60 GB
        // into GPU memory, which is in neither its RSS nor any cgroup.
        let before: HashMap<u32, Option<u64>> = [(10, Some(0)), (500, Some(GIB))].into();
        let after: HashMap<u32, Option<u64>> = [(10, Some(0)), (500, Some(61 * GIB))].into();
        n.meminfo(100);
        n.group("/c/a", GIB, 0, &[10]);
        tracker.observe(0, 200, &l, &ctx(&none, Some(&before)), |_| Some(10));
        n.meminfo(10);
        n.group("/c/a", 21 * GIB, 0, &[10]);
        let v = tracker.observe(20_000, 200, &l, &ctx(&none, Some(&after)), |_| Some(10));
        assert_eq!(v.foreign_growth, 60 * GIB);
        match tracker.target(&v, MIN) {
            Err(NoTarget::Foreign {
                pid,
                foreign_growth,
                explained,
                ..
            }) => {
                assert_eq!(pid, 500);
                assert!(foreign_growth > explained);
            }
            other => panic!("{other:?}"),
        }
        // Without NVML's word on that process, what else grew is unknown.
        let unknown: HashMap<u32, Option<u64>> = [(10, Some(0)), (500, None)].into();
        let v = tracker.observe(21_000, 200, &l, &ctx(&none, Some(&unknown)), |_| Some(10));
        assert_eq!(tracker.target(&v, MIN), Err(NoTarget::ForeignUnknown));
    }

    #[test]
    fn nvml_silent_on_a_node_where_it_has_answered_means_what_else_grew_is_unknown() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        n.process(500, "/user.slice/x.scope", 1000, 0, "python");
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        let expected = |gpu| ObserveCtx {
            install: "mine",
            loading: &none,
            gpu,
            gpu_expected: true,
        };
        // Ours +20 GiB in the cgroup; a foreign program +60 GiB on the GPU,
        // which nobody can see now: ours explains the cgroup, but not this.
        n.meminfo(100);
        n.group("/c/a", GIB, 0, &[10]);
        tracker.observe(0, 200, &l, &expected(None), |_| Some(10));
        n.meminfo(10);
        n.group("/c/a", 21 * GIB, 0, &[10]);
        let v = tracker.observe(20_000, 200, &l, &expected(None), |_| Some(10));
        assert_eq!(tracker.target(&v, MIN), Err(NoTarget::ForeignUnknown));
        // A node that never had NVML is unchanged: ours is picked.
        let mut plain = n.tracker();
        n.group("/c/a", GIB, 0, &[10]);
        n.meminfo(100);
        plain.observe(0, 200, &l, &ctx(&none, None), |_| Some(10));
        n.meminfo(60);
        n.group("/c/a", 21 * GIB, 0, &[10]);
        let v = plain.observe(20_000, 200, &l, &ctx(&none, None), |_| Some(10));
        assert_eq!(plain.target(&v, MIN), Ok(0));
    }

    #[test]
    fn a_window_that_mixes_looks_with_and_without_gpu_figures_is_unknown() {
        let l = [listed('a', 100)];
        let none = HashSet::new();
        let figures: HashMap<u32, Option<u64>> = [(10, Some(0)), (500, Some(60 * GIB))].into();
        for (first, second) in [(false, true), (true, false)] {
            let n = node();
            n.process(10, "/c/a", 1000, 0, "engine");
            n.process(500, "/user.slice/x.scope", 1000, 0, "python");
            let mut tracker = n.tracker();
            n.meminfo(100);
            n.group("/c/a", GIB, 0, &[10]);
            let c = |has: bool| ObserveCtx {
                install: "mine",
                loading: &none,
                gpu: has.then_some(&figures),
                gpu_expected: false,
            };
            tracker.observe(0, 200, &l, &c(first), |_| Some(10));
            n.meminfo(10);
            n.group("/c/a", 21 * GIB, 0, &[10]);
            let v = tracker.observe(20_000, 200, &l, &c(second), |_| Some(10));
            assert_eq!(
                tracker.target(&v, MIN),
                Err(NoTarget::ForeignUnknown),
                "{first} then {second}"
            );
            // Once the window holds only like looks, it is read again.
            let v = tracker.observe(60_000, 200, &l, &c(second), |_| Some(10));
            assert!(!v.foreign_gpu_unknown);
        }
    }

    #[test]
    fn a_run_that_grew_more_than_everything_else_is_the_target_beside_a_busy_node() {
        let n = node();
        n.process(10, "/c/a", 1000, 0, "engine");
        n.process(500, "/system.slice/sshd.service", 50_000, 0, "sshd");
        let mut tracker = n.tracker();
        let v = two_looks(&n, &mut tracker, 40, 40);
        assert_eq!(tracker.target(&v, MIN), Ok(0));
    }

    #[test]
    fn a_container_without_the_install_label_is_never_a_candidate_and_is_counted() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        n.process(11, "/c/b", 1000, 0, "engine");
        n.process(12, "/c/c", 1000, 0, "engine");
        n.group("/c/a", GIB, 0, &[10]);
        n.group("/c/b", GIB, 0, &[11]);
        n.group("/c/c", GIB, 0, &[12]);
        let mut tracker = n.tracker();
        let mut old = listed('b', 100);
        old.install = String::new();
        let mut other = listed('c', 100);
        other.install = "someone-else".into();
        let l = [listed('a', 100), old, other];
        let none = HashSet::new();
        let pids = |id: &str| {
            Some(if id.starts_with('a') {
                10
            } else if id.starts_with('b') {
                11
            } else {
                12
            })
        };
        let v = tracker.observe(0, 200, &l, &ctx(&none, None), pids);
        assert_eq!(v.candidates.len(), 1);
        assert_eq!(v.candidates[0].name, "run-a");
        // The one that predates the label needs a redeploy; the other
        // install's is simply not ours and not counted as ours to fix.
        assert_eq!(v.uncovered, 1);
        // Nothing is ours when this node does not know its own install.
        let blank = ObserveCtx {
            install: "",
            loading: &none,
            gpu: None,
            gpu_expected: false,
        };
        assert!(tracker
            .observe(1, 200, &l, &blank, pids)
            .candidates
            .is_empty());
    }

    #[test]
    fn loading_is_what_the_control_plane_said_and_nothing_else() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        n.group("/c/a", GIB, 0, &[10]);
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let said: HashSet<String> = ["dep-a".to_string()].into();
        let none = HashSet::new();
        let mut young = listed('a', 100);
        young.created_s = 199; // created a second ago
        let l_young = [young];
        assert!(
            tracker
                .observe(0, 200, &l, &ctx(&said, None), |_| Some(10))
                .candidates[0]
                .loading
        );
        // Young and growing, not told: serving.
        assert!(
            !tracker
                .observe(1, 200, &l_young, &ctx(&none, None), |_| Some(10))
                .candidates[0]
                .loading
        );
    }

    #[test]
    fn a_restarted_container_and_a_recycled_pid_are_looked_up_again() {
        let n = node();
        n.meminfo(100);
        n.process(10, "/c/a", 1000, 0, "engine");
        n.group("/c/a", GIB, 0, &[10]);
        let mut tracker = n.tracker();
        let l = [listed('a', 100)];
        let none = HashSet::new();
        let asked = std::cell::Cell::new(0);
        let pid_now = std::cell::Cell::new(10u32);
        let look = |tracker: &mut Tracker, t: u64| {
            tracker.observe(t, 200, &l, &ctx(&none, None), |_| {
                asked.set(asked.get() + 1);
                Some(pid_now.get())
            })
        };
        assert_eq!(look(&mut tracker, 0).candidates[0].pid, 10);
        // Believed while its process is still where it was.
        look(&mut tracker, 1_000);
        assert_eq!(asked.get(), 1);
        // The container restarted: a new main process, the old one gone.
        n.forget(10);
        n.process(11, "/c/a", 1000, 0, "engine");
        pid_now.set(11);
        assert_eq!(look(&mut tracker, 2_000).candidates[0].pid, 11);
        assert_eq!(asked.get(), 2);
        // The pid was recycled by something in another cgroup.
        n.process(11, "/user.slice/x.scope", 1000, 0, "other");
        n.process(12, "/c/a", 1000, 0, "engine");
        pid_now.set(12);
        assert_eq!(look(&mut tracker, 3_000).candidates[0].pid, 12);
        assert_eq!(asked.get(), 3);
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

    #[cfg(target_os = "linux")]
    fn proc_with(procs: &[(u32, &str)]) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        for (pid, cgroup) in procs {
            let d = dir.path().join(pid.to_string());
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("cgroup"), format!("0::{cgroup}\n")).unwrap();
        }
        dir
    }

    #[cfg(target_os = "linux")]
    fn group_with(procs: &[u32]) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        let cg = dir.path().join("c/a");
        std::fs::create_dir_all(&cg).unwrap();
        let list: Vec<String> = procs.iter().map(|p| p.to_string()).collect();
        std::fs::write(cg.join("cgroup.procs"), list.join("\n")).unwrap();
        dir
    }

    #[test]
    fn the_kill_request_is_formatted_before_it_is_needed_and_is_one_write() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let c = cand("a", 1, false, 1, 0);
        let armed = Armed::arm(&path, 1, c.clone(), dir.path(), dir.path()).unwrap();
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
        let armed =
            Armed::arm(&path, 1, cand("a", 1, false, 1, 0), dir.path(), dir.path()).unwrap();
        drop(listener.accept().unwrap());
        // The first write after the peer closed may succeed in the buffer;
        // the second cannot. Either way it returns at once.
        let first = armed.fire(Signal::Kill);
        let second = armed.fire(Signal::Kill);
        assert!(first == Fired::WriteFailed || second == Fired::WriteFailed);
    }

    #[test]
    fn the_pids_of_a_cgroup_leave_out_process_one_and_what_is_not_a_pid() {
        assert_eq!(cgroup_pids("7\n12\n13\nnot a pid\n1\n"), vec![7, 12, 13]);
        assert!(cgroup_pids("").is_empty());
    }

    /// A container made of two real processes: its process 1 and an engine.
    #[cfg(target_os = "linux")]
    struct Pair {
        engine: std::process::Child,
        keepalive: std::process::Child,
        proc_root: tempfile::TempDir,
        cg_root: tempfile::TempDir,
        sock: tempfile::TempDir,
        listener: std::os::unix::net::UnixListener,
        c: Candidate,
    }

    #[cfg(target_os = "linux")]
    fn pair() -> Pair {
        let engine = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        let keepalive = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        let proc_root = proc_with(&[(engine.id(), "/c/a"), (keepalive.id(), "/c/a")]);
        let cg_root = group_with(&[keepalive.id(), engine.id()]);
        let sock = tempfile::tempdir().unwrap();
        let listener = std::os::unix::net::UnixListener::bind(sock.path().join("s")).unwrap();
        let mut c = cand("a", 1, false, 1, 0);
        c.pid = keepalive.id();
        Pair {
            engine,
            keepalive,
            proc_root,
            cg_root,
            sock,
            listener,
            c,
        }
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn sigterm_reaches_the_engine_and_not_the_containers_process_one() {
        use std::os::unix::process::ExitStatusExt;
        let mut p = pair();
        let armed = Armed::arm(
            &p.sock.path().join("s"),
            1,
            p.c.clone(),
            p.proc_root.path(),
            p.cg_root.path(),
        )
        .unwrap();
        assert_eq!(armed.engine_processes(), 1);
        assert_eq!(armed.fire(Signal::Term), Fired::Sent);
        assert_eq!(p.engine.wait().unwrap().signal(), Some(libc::SIGTERM));
        // The container's own process 1 was not signalled.
        std::thread::sleep(Duration::from_millis(100));
        assert!(p.keepalive.try_wait().unwrap().is_none());
        p.keepalive.kill().unwrap();
        p.keepalive.wait().unwrap();
        // The engine is gone: the same signal reaches nothing, and says so
        // rather than reaching whatever has its number now.
        assert_eq!(armed.fire(Signal::Term), Fired::WriteFailed);
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn sigkill_goes_through_the_pidfds_and_needs_no_runtime() {
        use std::os::unix::process::ExitStatusExt;
        let mut p = pair();
        let armed = Armed::arm(
            &p.sock.path().join("s"),
            1,
            p.c.clone(),
            p.proc_root.path(),
            p.cg_root.path(),
        )
        .unwrap();
        // The runtime goes away: its listener and the connection are closed.
        drop(p.listener.accept().unwrap());
        drop(p.listener);
        assert_eq!(armed.fire(Signal::Kill), Fired::Sent);
        assert_eq!(p.engine.wait().unwrap().signal(), Some(libc::SIGKILL));
        assert_eq!(p.keepalive.wait().unwrap().signal(), Some(libc::SIGKILL));
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn a_process_that_is_no_longer_in_the_cgroup_when_opened_is_not_signalled() {
        let mut p = pair();
        // The engine's pid was read from `cgroup.procs`, and by the time it
        // was opened it was another process, in another cgroup.
        std::fs::write(
            p.proc_root
                .path()
                .join(p.engine.id().to_string())
                .join("cgroup"),
            "0::/user.slice/x.scope\n",
        )
        .unwrap();
        let armed = Armed::arm(
            &p.sock.path().join("s"),
            1,
            p.c.clone(),
            p.proc_root.path(),
            p.cg_root.path(),
        )
        .unwrap();
        assert_eq!(armed.engine_processes(), 0);
        assert_eq!(armed.fire(Signal::Term), Fired::WriteFailed);
        assert!(p.engine.try_wait().unwrap().is_none());
        p.engine.kill().unwrap();
        p.engine.wait().unwrap();
        p.keepalive.kill().unwrap();
        p.keepalive.wait().unwrap();
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn a_container_whose_engine_exited_is_gone_though_its_process_one_stays() {
        let p = pair();
        let armed = Armed::arm(
            &p.sock.path().join("s"),
            1,
            p.c.clone(),
            p.proc_root.path(),
            p.cg_root.path(),
        )
        .unwrap();
        // The engine and process 1 are both in the group: not gone.
        assert!(!armed.engines_gone(p.cg_root.path()));
        // The engine exited; process 1 (a sleep) did not.
        std::fs::write(
            p.cg_root.path().join("c/a/cgroup.procs"),
            format!("{}\n", p.keepalive.id()),
        )
        .unwrap();
        assert!(armed.engines_gone(p.cg_root.path()));
        // A container that never showed an engine is not judged this way.
        let none = Armed::arm(
            &p.sock.path().join("s"),
            1,
            cand("z", 1, false, 1, 0),
            p.proc_root.path(),
            p.cg_root.path(),
        )
        .unwrap();
        assert!(!none.engines_gone(p.cg_root.path()));
        let mut p = p;
        let _ = (p.engine.kill(), p.keepalive.kill());
        let _ = (p.engine.wait(), p.keepalive.wait());
    }

    #[test]
    fn the_gpu_is_settled_once_the_engine_is_gone_and_memory_is_not_short() {
        let secs = Duration::from_secs;
        // Nothing had the device open: nothing to settle.
        assert_eq!(settle_due(false, true, false, secs(1), false), Settle::Drop);
        // Still there, memory short (a CUDA context needs some), or one running.
        assert_eq!(settle_due(true, false, false, secs(1), false), Settle::Wait);
        assert_eq!(settle_due(true, true, true, secs(1), false), Settle::Wait);
        assert_eq!(settle_due(true, true, false, secs(1), true), Settle::Wait);
        // Gone, calm, none running.
        assert_eq!(settle_due(true, true, false, secs(1), false), Settle::Now);
        // Too long ago.
        assert_eq!(
            settle_due(true, true, false, SETTLE_WATCH + secs(1), false),
            Settle::Drop
        );
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn an_engine_with_an_nvidia_device_open_is_remembered_and_one_without_is_not() {
        let p = pair();
        let arm = |p: &Pair| {
            Armed::arm(
                &p.sock.path().join("s"),
                1,
                p.c.clone(),
                p.proc_root.path(),
                p.cg_root.path(),
            )
            .unwrap()
        };
        // An engine holding no device.
        let fds = p
            .proc_root
            .path()
            .join(p.engine.id().to_string())
            .join("fd");
        std::fs::create_dir_all(&fds).unwrap();
        assert!(!arm(&p).had_device);
        // The same engine with the GPU open.
        std::os::unix::fs::symlink("/dev/nvidia0", fds.join("3")).unwrap();
        assert!(arm(&p).had_device);
        let mut p = p;
        let _ = (p.engine.kill(), p.keepalive.kill());
        let _ = (p.engine.wait(), p.keepalive.wait());
    }

    #[test]
    fn a_sigterm_with_no_engine_to_reach_is_a_failed_delivery() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let _listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let armed =
            Armed::arm(&path, 1, cand("a", 1, false, 1, 0), dir.path(), dir.path()).unwrap();
        assert_eq!(armed.engine_processes(), 0);
        assert_eq!(armed.fire(Signal::Term), Fired::WriteFailed);
    }

    #[test]
    fn a_container_is_gone_when_the_runtime_says_so_or_its_cgroup_is_empty() {
        let dir = tempfile::tempdir().unwrap();
        let nowhere = dir.path().join("no.sock");
        let c = cand("a", 1, false, 1, 0);
        let cg = dir.path().join("c/a");
        // The runtime cannot be asked and the cgroup is missing: gone.
        assert!(gone(&nowhere, &c, dir.path()));
        std::fs::create_dir_all(&cg).unwrap();
        // The runtime cannot be asked and the cgroup still has processes: not
        // gone, and not said to be.
        std::fs::write(cg.join("cgroup.events"), "populated 1\nfrozen 0\n").unwrap();
        assert!(!gone(&nowhere, &c, dir.path()));
        std::fs::write(cg.join("cgroup.events"), "populated 0\nfrozen 0\n").unwrap();
        assert!(gone(&nowhere, &c, dir.path()));
    }

    // ---- what the guard's thread does may not allocate ---------------------------

    mod no_allocation {
        use std::alloc::{GlobalAlloc, Layout, System};
        use std::cell::Cell;

        thread_local! {
            static COUNTING: Cell<bool> = const { Cell::new(false) };
            static COUNT: Cell<usize> = const { Cell::new(0) };
        }

        pub struct Counting;

        fn note() {
            COUNTING.with(|c| {
                if c.get() {
                    COUNT.with(|n| n.set(n.get() + 1));
                }
            });
        }

        // SAFETY: every call is the system allocator's, after a count.
        unsafe impl GlobalAlloc for Counting {
            unsafe fn alloc(&self, l: Layout) -> *mut u8 {
                note();
                unsafe { System.alloc(l) }
            }
            unsafe fn dealloc(&self, p: *mut u8, l: Layout) {
                unsafe { System.dealloc(p, l) }
            }
            unsafe fn realloc(&self, p: *mut u8, l: Layout, n: usize) -> *mut u8 {
                note();
                unsafe { System.realloc(p, l, n) }
            }
            unsafe fn alloc_zeroed(&self, l: Layout) -> *mut u8 {
                note();
                unsafe { System.alloc_zeroed(l) }
            }
        }

        /// How many allocations `f` made on this thread.
        pub fn allocations(f: impl FnOnce()) -> usize {
            COUNT.with(|n| n.set(0));
            COUNTING.with(|c| c.set(true));
            f();
            COUNTING.with(|c| c.set(false));
            COUNT.with(Cell::get)
        }
    }

    #[global_allocator]
    static COUNTING: no_allocation::Counting = no_allocation::Counting;

    #[test]
    fn deciding_to_stop_allocates_nothing_in_any_phase() {
        let mut stopper = Stopper::new(StopRules::default());
        let flat: Vec<Sample> = (0..800)
            .map(|i| sample(i * 200, gb(1.0), Some(8.0)))
            .collect();
        let falling = load(100.0, 0.0, 4.0, 30);
        let allocated = no_allocation::allocations(|| {
            // Idle, termed, cooling, and the rate and the fall in between.
            for s in flat.iter().chain(falling.iter()) {
                let _ = stopper.step_with(s, floor(), true, true, false);
                let _ = stopper.fall_rate();
                let _ = stopper.seconds_to_end();
            }
            stopper.retry_term(0);
            stopper.retry_kill();
            stopper.nothing_to_stop(0);
        });
        assert_eq!(allocated, 0);
    }

    #[test]
    fn sending_a_signal_allocates_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
        let armed =
            Armed::arm(&path, 1, cand("a", 1, false, 1, 0), dir.path(), dir.path()).unwrap();
        let _held = listener.accept().unwrap();
        let allocated = no_allocation::allocations(|| {
            let _ = armed.fire(Signal::Term);
            let _ = armed.fire(Signal::Kill);
        });
        assert_eq!(allocated, 0);
    }
}
