//! The memory guard: say so before a node that shares one pool of memory
//! between the CPU and the GPU freezes.
//!
//! On a unified-memory machine a run that outgrows the node does not fail, it
//! freezes everything: the page cache is gone, the swap is thrashing, and no
//! process (nor this agent's gRPC thread, nor sshd) gets to run. The kernel's
//! OOM killer acts too late or never. So a thread of this agent watches, and
//! says what it sees while it can still be heard.
//!
//! Two threads, and the line between them is the point:
//!
//! * **The guard's thread** (`hot`) reads three files with `pread` into
//!   buffers allocated once, decides ([`Detector::feed`]) and hands a
//!   fixed-size record to a preallocated ring. After it has started it
//!   allocates nothing, takes no lock, scans no process, logs nothing and
//!   writes no file: state is atomics, the ring is atomics, and a full ring
//!   drops the newest record and counts it rather than wait. What it reads and
//!   writes (its buffers, the rings, its stack) is `mlock`ed and pre-faulted,
//!   and `locked` says whether that worked, for that and nothing more.
//! * **The writer's thread** (`write_loop`) is an ordinary one: it keeps the
//!   series, builds the events, finds the biggest process, logs and writes the
//!   files, and may wait on a disk for as long as it likes. Nothing waits for it.
//!
//! What the guard decides is a pure function of samples. The signal is
//! sustained and combined, never one reading: swap that is merely large, a
//! low `MemFree` that the page cache explains, or an IO stall from unrelated
//! builds do not warn. A tick that was late or a reading that could not be
//! made is unknown: it keeps the time already counted and adds none of its own
//! evidence, and a gap alone never warns.
//!
//! The mode (`off`, `warn`) is the node's own: it is kept in a file in the
//! agent's directory, so a node whose control plane is gone keeps it.

use std::collections::{HashMap, HashSet, VecDeque};
use std::fs::File;
use std::io::Write;
use std::os::unix::fs::{FileExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use crate::proto::MemoryGuard as GuardFact;
use spark_pulse_helper::proto as hp;

use super::guard_stop::{
    self, Action, Armed, Candidate, Fired, NoTarget, ObserveCtx, Signal, StopRules, Stopper,
    Tracker,
};
use super::host_events::{gap_record, Availability, Batch, Source, Sourced, REASON_OVERFLOW};

const GIB: u64 = 1024 * 1024 * 1024;

/// The name its events carry.
pub const SOURCE: &str = "guard";
pub const KIND_WARN: &str = "mem.guard_warn";
pub const KIND_CLEAR: &str = "mem.guard_clear";
/// A run's container was asked to exit (SIGTERM), or killed (SIGKILL), or the
/// stop found nothing it may stop.
pub const KIND_STOP: &str = "mem.guard_stop";
pub const KIND_KILL: &str = "mem.guard_kill";

/// A warn needs the available memory under the floor for this long.
pub const WARN_FOR_MS: u64 = 15_000;
/// The floor is 2.5% of the node, at least 3 GiB and never more than 10% of it.
pub const WARN_FLOOR_BYTES: u64 = 3 * GIB;
pub const WARN_FRACTION: f64 = 0.025;
pub const WARN_FRACTION_MAX: f64 = 0.10;
/// Pressure: tasks were all stalled on memory this share of the last 10 s ...
pub const WARN_PSI_FULL_AVG10: f64 = 5.0;
/// ... or this many pages a second were read back in from swap, over a window.
pub const WARN_SWAPIN_PER_S: f64 = 1000.0;
/// The window the swap-in rate is taken over, and the least span it needs.
pub const SWAP_WINDOW_MS: u64 = 5_000;
pub const SWAP_MIN_SPAN_MS: u64 = 3_000;
const SWAP_HISTORY: usize = 32;
/// It ends when the available memory is above this many times the floor
/// (as 3 over 2), or when nothing has pressed for [`QUIET_CLEAR_MS`].
pub const CLEAR_NUMERATOR: u64 = 3;
pub const CLEAR_DENOMINATOR: u64 = 2;
pub const QUIET_CLEAR_MS: u64 = 5 * 60_000;
/// A warn needs this many observed low samples, so a gap is never the evidence.
const MIN_LOW_SAMPLES: u32 = 3;
/// A gap between two samples this long is a missed tick.
pub const MAX_GAP_MS: u64 = 3_000;
/// Consecutive unreadable ticks before the guard says it cannot watch.
const MISSES_BEFORE_FAULT: u32 = 3;
/// One warn is an event per this long per node; the rest are counted.
pub const WARN_EVENT_EVERY_MS: i64 = 30 * 60_000;

/// Samples are taken this often, and this often once memory is getting short.
pub const SLOW_TICK: Duration = Duration::from_secs(1);
pub const FAST_TICK: Duration = Duration::from_millis(200);
pub const FAST_BELOW_BYTES: u64 = 8 * GIB;
/// How often the writer looks at what the guard handed over.
const WRITER_TICK: Duration = Duration::from_millis(250);

/// How much of the series around a warn is kept: this long before and after.
pub const RECORD_SPAN_MS: u64 = 150_000;
/// One row a second at most, so the record is bounded whatever the tick.
const RECORD_EVERY_MS: u64 = 1_000;
/// After a warn the record is appended to and synced this often, so a machine
/// that freezes and is reset still leaves a file with what led to it.
const RECORD_FLUSH_EVERY: Duration = Duration::from_secs(5);
/// Records kept on disk: the newest ones.
pub const RECORDS_KEPT: usize = 10;

/// What the guard is told to do.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum Mode {
    Off = 0,
    Warn = 1,
    /// Warn, and ask one of our own containers to exit before the node
    /// freezes. Opt-in.
    Stop = 2,
}

impl Mode {
    pub fn parse(word: &str) -> Option<Mode> {
        match word.trim() {
            "off" => Some(Mode::Off),
            "warn" => Some(Mode::Warn),
            "stop" => Some(Mode::Stop),
            _ => None,
        }
    }
    pub fn word(self) -> &'static str {
        match self {
            Mode::Off => "off",
            Mode::Warn => "warn",
            Mode::Stop => "stop",
        }
    }
    fn from_u8(n: u8) -> Mode {
        match n {
            0 => Mode::Off,
            2 => Mode::Stop,
            _ => Mode::Warn,
        }
    }
}

/// One instant. `None` is a reading that could not be made, never a zero.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Sample {
    pub t_ms: u64,
    pub avail: u64,
    pub total: u64,
    pub psi_full_avg10: Option<f64>,
    /// `pswpin` of /proc/vmstat: pages read in from swap since boot.
    pub pswpin: Option<u64>,
}

/// What a warn or a clear says about the node.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Reading {
    pub avail: u64,
    pub total: u64,
    pub floor: u64,
    pub psi_full_avg10: f64,
    pub swapin_per_s: Option<f64>,
    pub low_for_ms: u64,
    /// Late ticks counted while memory was low.
    pub gaps: u32,
}

/// Why a warn ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClearReason {
    /// Memory is back above the clear level.
    Recovered,
    /// Memory is still low, but nothing has pressed for five minutes.
    NoPressure,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Verdict {
    Quiet,
    Warn(Reading),
    Clear(Reading, ClearReason),
}

/// The floor under which memory is short for a node of `total` bytes: 2.5% of
/// it, at least 3 GiB, and never more than 10% of it (a small PC would
/// otherwise be short from the start).
pub fn floor_of(total: u64) -> u64 {
    let wanted = WARN_FLOOR_BYTES.max((total as f64 * WARN_FRACTION) as u64);
    wanted.min((total as f64 * WARN_FRACTION_MAX) as u64)
}

/// The numbers a warn is judged by; tests shorten the times.
#[derive(Debug, Clone, Copy)]
pub struct Rules {
    pub warn_for_ms: u64,
    pub quiet_clear_ms: u64,
    pub stop: StopRules,
}

impl Default for Rules {
    fn default() -> Self {
        Self {
            warn_for_ms: WARN_FOR_MS,
            quiet_clear_ms: QUIET_CLEAR_MS,
            stop: StopRules::default(),
        }
    }
}

/// The decision, sample by sample. Holds no clock, reads no file and, being a
/// plain value with a fixed history, allocates nothing.
#[derive(Debug)]
pub struct Detector {
    rules: Rules,
    prev_t: Option<u64>,
    low_since: Option<u64>,
    low_samples: u32,
    gaps: u32,
    warned: bool,
    last_pressed: u64,
    swap: [(u64, u64); SWAP_HISTORY],
    swap_len: usize,
}

impl Default for Detector {
    fn default() -> Self {
        Self::new(Rules::default())
    }
}

impl Detector {
    pub fn new(rules: Rules) -> Self {
        Self {
            rules,
            prev_t: None,
            low_since: None,
            low_samples: 0,
            gaps: 0,
            warned: false,
            last_pressed: 0,
            swap: [(0, 0); SWAP_HISTORY],
            swap_len: 0,
        }
    }

    pub fn is_warning(&self) -> bool {
        self.warned
    }

    /// Forget what was seen, after the guard was off.
    pub fn reset(&mut self) {
        *self = Detector::new(self.rules);
    }

    /// Pages a second read back from swap over the last ~5 s, or `None` when
    /// the window is too short or the counter went backwards.
    fn swapin_rate(&mut self, t_ms: u64, counter: Option<u64>) -> Option<f64> {
        let counter = counter?;
        if self.swap_len > 0 && counter < self.swap[self.swap_len - 1].1 {
            self.swap_len = 0;
        }
        if self.swap_len == SWAP_HISTORY {
            self.swap.copy_within(1.., 0);
            self.swap_len -= 1;
        }
        self.swap[self.swap_len] = (t_ms, counter);
        self.swap_len += 1;
        let oldest = self.swap[..self.swap_len]
            .iter()
            .find(|(t, _)| t_ms - t <= SWAP_WINDOW_MS)?;
        let span = t_ms - oldest.0;
        if span < SWAP_MIN_SPAN_MS {
            return None;
        }
        Some((counter - oldest.1) as f64 * 1000.0 / span as f64)
    }

    pub fn feed(&mut self, s: Sample) -> Verdict {
        let late = match self.prev_t.replace(s.t_ms) {
            Some(p) => s.t_ms < p || s.t_ms - p > MAX_GAP_MS,
            None => false,
        };
        if late {
            // A stalled guard is a symptom, not a reason to forget how long
            // memory has been short: the time is kept, the gap is counted,
            // and the rate across it is unknown.
            self.gaps = self.gaps.saturating_add(1);
            self.swap_len = 0;
        }
        let swapin = self.swapin_rate(s.t_ms, s.pswpin);
        // No pressure reading: unknown. It adds no evidence either way.
        let Some(psi) = s.psi_full_avg10 else {
            return Verdict::Quiet;
        };
        let floor = floor_of(s.total);
        let pressed = psi >= WARN_PSI_FULL_AVG10 || swapin.is_some_and(|r| r >= WARN_SWAPIN_PER_S);
        let reading = |low_for_ms: u64, gaps: u32| Reading {
            avail: s.avail,
            total: s.total,
            floor,
            psi_full_avg10: psi,
            swapin_per_s: swapin,
            low_for_ms,
            gaps,
        };
        if self.warned {
            if pressed {
                self.last_pressed = s.t_ms;
            }
            let clear_at = floor * CLEAR_NUMERATOR / CLEAR_DENOMINATOR;
            let reason = if s.avail >= clear_at {
                Some(ClearReason::Recovered)
            } else if s.t_ms.saturating_sub(self.last_pressed) >= self.rules.quiet_clear_ms {
                Some(ClearReason::NoPressure)
            } else {
                None
            };
            let Some(reason) = reason else {
                return Verdict::Quiet;
            };
            self.warned = false;
            if reason == ClearReason::Recovered {
                self.low_since = None;
                self.low_samples = 0;
                self.gaps = 0;
            } else {
                // Still short: a new warn needs pressure to come back, and
                // counts its time from now.
                self.low_since = Some(s.t_ms);
                self.low_samples = 0;
            }
            return Verdict::Clear(reading(0, 0), reason);
        }
        if s.avail >= floor {
            self.low_since = None;
            self.low_samples = 0;
            self.gaps = 0;
            return Verdict::Quiet;
        }
        let since = *self.low_since.get_or_insert(s.t_ms);
        self.low_samples = self.low_samples.saturating_add(1);
        let low_for = s.t_ms.saturating_sub(since);
        if low_for >= self.rules.warn_for_ms && pressed && self.low_samples >= MIN_LOW_SAMPLES {
            self.warned = true;
            self.last_pressed = s.t_ms;
            return Verdict::Warn(reading(low_for, self.gaps));
        }
        Verdict::Quiet
    }
}

// ---- reading the files ------------------------------------------------------

fn field_kib(text: &str, key: &str) -> Option<u64> {
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix(key) {
            return rest
                .strip_prefix(':')?
                .split_whitespace()
                .next()?
                .parse()
                .ok();
        }
    }
    None
}

/// `(MemAvailable, MemTotal)` in bytes.
pub fn parse_meminfo(text: &str) -> Option<(u64, u64)> {
    let avail = field_kib(text, "MemAvailable")?;
    let total = field_kib(text, "MemTotal")?;
    (total > 0).then_some((avail * 1024, total * 1024))
}

/// `full avg10` of /proc/pressure/memory.
pub fn parse_psi_full_avg10(text: &str) -> Option<f64> {
    let line = text.lines().find(|l| l.starts_with("full "))?;
    line.split_whitespace()
        .find_map(|w| w.strip_prefix("avg10="))?
        .parse()
        .ok()
}

pub fn parse_pswpin(text: &str) -> Option<u64> {
    text.lines()
        .find_map(|l| l.strip_prefix("pswpin "))?
        .trim()
        .parse()
        .ok()
}

/// Where the three files are: `/proc`, or a directory shaped like it.
#[derive(Debug, Clone)]
pub struct Scope {
    pub meminfo: PathBuf,
    pub pressure: PathBuf,
    pub vmstat: PathBuf,
    /// A cgroup (v2) whose memory is the node, for a container test: its
    /// `memory.max`, `memory.current`, `memory.stat` and `memory.pressure`
    /// stand in for the three files, and there is no swap-in counter.
    pub cgroup: Option<PathBuf>,
}

impl Scope {
    pub fn proc() -> Self {
        Self::under(Path::new("/proc"))
    }
    pub fn under(root: &Path) -> Self {
        Self {
            meminfo: root.join("meminfo"),
            pressure: root.join("pressure/memory"),
            vmstat: root.join("vmstat"),
            cgroup: None,
        }
    }

    /// The memory of one cgroup, as the node's.
    pub fn cgroup(dir: &Path) -> Self {
        Self {
            meminfo: dir.join("memory.current"),
            pressure: dir.join("memory.pressure"),
            vmstat: PathBuf::new(),
            cgroup: Some(dir.to_path_buf()),
        }
    }
}

/// `(available, total)` of a cgroup: what its limit leaves, counting the file
/// cache and reclaimable slab it could give back, as `MemAvailable` does.
pub fn cgroup_available(max: u64, current: u64, stat: &str) -> Option<(u64, u64)> {
    let field = |key: &str| -> u64 {
        stat.lines()
            .find_map(|l| l.strip_prefix(key)?.trim().parse().ok())
            .unwrap_or(0)
    };
    let reclaimable = field("inactive_file ") + field("active_file ") + field("slab_reclaimable ");
    let used = current.saturating_sub(reclaimable);
    (max > 0).then(|| (max.saturating_sub(used), max))
}

/// The three files, by index into the miss counters.
const MEMINFO: usize = 0;
const PRESSURE: usize = 1;
const VMSTAT: usize = 2;
const FILE_NAMES: [&str; 3] = ["/proc/meminfo", "/proc/pressure/memory", "/proc/vmstat"];

/// Open files and the buffers they are read into, allocated once.
struct Reader {
    files: [File; 3],
    /// `memory.max` and `memory.stat`, for a cgroup scope.
    cgroup: Option<[File; 2]>,
    mem_buf: Box<[u8; 8192]>,
    psi_buf: Box<[u8; 512]>,
    vm_buf: Box<[u8; 16384]>,
}

fn read_into<'a>(file: &File, buf: &'a mut [u8]) -> Option<&'a str> {
    let n = file.read_at(buf, 0).ok()?;
    std::str::from_utf8(&buf[..n]).ok()
}

/// Lock `len` bytes at `ptr` into memory; whether it worked.
fn lock_range(ptr: *const u8, len: usize) -> bool {
    // SAFETY: the caller passes a live allocation of at least `len` bytes.
    unsafe { libc::mlock(ptr.cast(), len) == 0 }
}

impl Reader {
    fn open(scope: &Scope) -> Result<Self, String> {
        let meminfo = File::open(&scope.meminfo)
            .map_err(|e| format!("{} cannot be opened: {e}", scope.meminfo.display()))?;
        let pressure = File::open(&scope.pressure).map_err(|_| {
            "this kernel has no memory pressure information (PSI); \
             the guard does not watch on available memory alone"
                .to_string()
        })?;
        let (vmstat, cgroup) = match &scope.cgroup {
            Some(dir) => {
                let open = |name: &str| {
                    File::open(dir.join(name))
                        .map_err(|e| format!("{}/{name} cannot be opened: {e}", dir.display()))
                };
                // No swap-in counter in a cgroup: the file is a stand-in that
                // is never read.
                (
                    File::open("/dev/null").map_err(|e| e.to_string())?,
                    Some([open("memory.max")?, open("memory.stat")?]),
                )
            }
            None => (
                File::open(&scope.vmstat)
                    .map_err(|e| format!("{} cannot be opened: {e}", scope.vmstat.display()))?,
                None,
            ),
        };
        Ok(Self {
            files: [meminfo, pressure, vmstat],
            cgroup,
            mem_buf: Box::new([0; 8192]),
            psi_buf: Box::new([0; 512]),
            vm_buf: Box::new([0; 16384]),
        })
    }

    fn lock(&self) -> bool {
        lock_range(self.mem_buf.as_ptr(), self.mem_buf.len())
            & lock_range(self.psi_buf.as_ptr(), self.psi_buf.len())
            & lock_range(self.vm_buf.as_ptr(), self.vm_buf.len())
    }

    /// One reading, and which files did not answer. A sample needs only
    /// meminfo; a file that did not answer leaves its field `None`.
    fn sample(&mut self, t_ms: u64) -> (Option<Sample>, [bool; 3]) {
        let mut missed = [false; 3];
        let mem = match &self.cgroup {
            Some([max, stat]) => {
                let max = read_into(max, &mut *self.psi_buf).and_then(|t| t.trim().parse().ok());
                let current = read_into(&self.files[MEMINFO], &mut *self.psi_buf)
                    .and_then(|t| t.trim().parse().ok());
                let stat = read_into(stat, &mut *self.mem_buf);
                match (max, current, stat) {
                    (Some(max), Some(current), Some(stat)) => cgroup_available(max, current, stat),
                    _ => None,
                }
            }
            None => read_into(&self.files[MEMINFO], &mut *self.mem_buf).and_then(parse_meminfo),
        };
        missed[MEMINFO] = mem.is_none();
        let psi =
            read_into(&self.files[PRESSURE], &mut *self.psi_buf).and_then(parse_psi_full_avg10);
        missed[PRESSURE] = psi.is_none();
        let swap = if self.cgroup.is_some() {
            None
        } else {
            read_into(&self.files[VMSTAT], &mut *self.vm_buf).and_then(parse_pswpin)
        };
        missed[VMSTAT] = swap.is_none() && self.cgroup.is_none();
        let sample = mem.map(|(avail, total)| Sample {
            t_ms,
            avail,
            total,
            psi_full_avg10: psi,
            pswpin: swap,
        });
        (sample, missed)
    }
}

// ---- the hand-over ----------------------------------------------------------

/// Words in one record.
const WORDS: usize = 12;
const NONE_BITS: u64 = u64::MAX;

const KIND_SAMPLE: u64 = 1;
const KIND_V_WARN: u64 = 2;
const KIND_V_CLEAR_RECOVERED: u64 = 3;
const KIND_V_CLEAR_QUIET: u64 = 4;
const KIND_V_STOP: u64 = 5;

type Record = [u64; WORDS];

fn bits_of(v: Option<f64>) -> u64 {
    v.map_or(NONE_BITS, f64::to_bits)
}

fn float_of(bits: u64) -> Option<f64> {
    (bits != NONE_BITS).then(|| f64::from_bits(bits))
}

fn sample_record(s: &Sample) -> Record {
    let mut r = [0; WORDS];
    r[0] = KIND_SAMPLE;
    r[1] = s.t_ms;
    r[2] = s.avail;
    r[3] = s.total;
    r[4] = bits_of(s.psi_full_avg10);
    r[5] = s.pswpin.unwrap_or(NONE_BITS);
    r
}

fn sample_of(r: &Record) -> Sample {
    Sample {
        t_ms: r[1],
        avail: r[2],
        total: r[3],
        psi_full_avg10: float_of(r[4]),
        pswpin: (r[5] != NONE_BITS).then_some(r[5]),
    }
}

fn verdict_record(kind: u64, t_ms: u64, wall_ms: i64, d: &Reading) -> Record {
    let mut r = [0; WORDS];
    r[0] = kind;
    r[1] = t_ms;
    r[2] = d.avail;
    r[3] = d.total;
    r[4] = d.psi_full_avg10.to_bits();
    r[6] = d.floor;
    r[7] = bits_of(d.swapin_per_s);
    r[8] = d.low_for_ms;
    r[9] = wall_ms as u64;
    r[10] = u64::from(d.gaps);
    r
}

fn reading_of(r: &Record) -> Reading {
    Reading {
        avail: r[2],
        total: r[3],
        floor: r[6],
        psi_full_avg10: f64::from_bits(r[4]),
        swapin_per_s: float_of(r[7]),
        low_for_ms: r[8],
        gaps: r[10] as u32,
    }
}

/// A single-producer, single-consumer ring of fixed-size records made of
/// atomics, allocated once. The producer never waits: a full ring drops the
/// newest record and counts it.
struct Ring {
    slots: Vec<AtomicU64>,
    capacity: usize,
    head: AtomicUsize,
    tail: AtomicUsize,
    dropped: AtomicU64,
}

impl Ring {
    fn new(capacity: usize) -> Self {
        Self {
            slots: (0..capacity * WORDS).map(|_| AtomicU64::new(0)).collect(),
            capacity,
            head: AtomicUsize::new(0),
            tail: AtomicUsize::new(0),
            dropped: AtomicU64::new(0),
        }
    }

    fn push(&self, record: &Record) -> bool {
        let head = self.head.load(Ordering::Relaxed);
        let tail = self.tail.load(Ordering::Acquire);
        if head - tail >= self.capacity {
            self.dropped.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        let base = (head % self.capacity) * WORDS;
        for (i, word) in record.iter().enumerate() {
            self.slots[base + i].store(*word, Ordering::Relaxed);
        }
        self.head.store(head + 1, Ordering::Release);
        true
    }

    fn pop(&self) -> Option<Record> {
        let tail = self.tail.load(Ordering::Relaxed);
        if tail == self.head.load(Ordering::Acquire) {
            return None;
        }
        let base = (tail % self.capacity) * WORDS;
        let mut record = [0; WORDS];
        for (i, word) in record.iter_mut().enumerate() {
            *word = self.slots[base + i].load(Ordering::Relaxed);
        }
        self.tail.store(tail + 1, Ordering::Release);
        Some(record)
    }

    /// Records waiting.
    fn len(&self) -> usize {
        self.head
            .load(Ordering::Relaxed)
            .saturating_sub(self.tail.load(Ordering::Relaxed))
    }

    fn lock(&self) -> bool {
        lock_range(self.slots.as_ptr().cast(), self.slots.len() * 8)
    }
}

/// How many samples the hand-over holds: at one a second, minutes of a writer
/// that is stuck on a disk.
const SAMPLE_RING: usize = 512;
/// Verdicts are rare and must not be crowded out by samples: their own ring.
const VERDICT_RING: usize = 32;
/// Places in the verdict ring that only a warn may take: when a writer that is
/// stuck leaves the ring nearly full, it is a clear that is dropped, never the
/// warn.
const VERDICT_RESERVE: usize = 8;

// ---- what the guard is doing ------------------------------------------------

const STARTING: u8 = 0;
const WATCHING: u8 = 1;
const WARNING: u8 = 2;
const OFF: u8 = 3;
const UNSUPPORTED: u8 = 4;

/// Events waiting for the control plane: a fixed ring with a count of what
/// it had to drop.
struct Outbox {
    queue: VecDeque<hp::HostEvent>,
    dropped: u64,
    /// Everything ever dropped, for the fact.
    dropped_total: u64,
}

const OUTBOX_CAPACITY: usize = 64;

impl Outbox {
    fn push(&mut self, event: hp::HostEvent) {
        if self.queue.len() >= OUTBOX_CAPACITY {
            self.queue.pop_front();
            self.dropped += 1;
            self.dropped_total += 1;
        }
        self.queue.push_back(event);
    }
}

/// How the guard's loops are timed; tests make them quick.
#[derive(Debug, Clone, Copy)]
pub struct Timing {
    pub slow: Duration,
    pub fast: Duration,
    /// How often a sample is handed over for the record.
    pub record_every: Duration,
    pub rules: Rules,
}

impl Default for Timing {
    fn default() -> Self {
        Self {
            slow: SLOW_TICK,
            fast: FAST_TICK,
            record_every: Duration::from_millis(RECORD_EVERY_MS),
            rules: Rules::default(),
        }
    }
}

/// What the guard's thread needs to stop a run, handed to it by the writer's
/// thread: the container chosen, with what the signals need ready. The guard's
/// thread only ever `try_lock`s these.
#[derive(Default)]
struct StopShared {
    /// The container that would be asked to exit now.
    armed: Mutex<Option<Armed>>,
    /// The container that was asked. SIGKILL goes to this one and to no other,
    /// whatever the writer has armed since.
    pinned: Mutex<Option<Armed>>,
    /// The armed container is still loading (read by the guard's thread).
    loading: AtomicBool,
    /// The generation of the pinned container once the writer saw it gone.
    gone: AtomicU64,
    /// The guard's thread ended an episode: the writer lets go of the pinned
    /// container (dropping it frees memory, which the guard's thread does not).
    release: AtomicBool,
    /// The runtime's unix socket, when the node has one.
    socket: Mutex<Option<PathBuf>>,
    /// Where the control groups are read, for the writer's observations.
    cgroup_root: Mutex<Option<PathBuf>>,
    /// Why stop can only warn here, when it can.
    note: Mutex<Option<String>>,
    /// The containers that were armed lately, by generation, so the writer can
    /// say which one a record of the guard's thread was about.
    infos: Mutex<VecDeque<(u64, Candidate)>>,
    /// Why nothing could be stopped, when nothing could.
    no_target: Mutex<Option<NoTarget>>,
    /// The deployments the control plane said are loading, and when. Believed
    /// for [`guard_stop::LOADING_STALE_S`] seconds; without it every run is
    /// serving.
    loading_set: Mutex<Option<(Instant, HashSet<String>)>>,
    /// GPU memory by process, as NVML last said it.
    gpu: Mutex<Option<(Instant, GpuByPid)>>,
    /// Our containers with no install label.
    uncovered: AtomicUsize,
    /// NVML has not answered lately (see [`GPU_FRESH`]): who holds the GPU
    /// memory cannot be told, which on a unified-memory node is most of it.
    gpu_blind: AtomicBool,
    /// NVML has answered at least once: this node has a GPU that can be read,
    /// so a later silence is a blindness and not a node without one.
    gpu_ever: AtomicBool,
    /// The newest sample the writer has seen: available and total memory
    /// (zero before the first). What decides how often the writer looks.
    avail: AtomicU64,
    total: AtomicU64,
    /// Memory is short now (under the clear level, or a warning is open), or
    /// stop is on: the writer looks every 1-2 s and the NVML poll every 2 s.
    close: AtomicBool,
    /// What stop would have done, as event details, kept fresh in warn mode.
    would: Mutex<Vec<(String, String)>>,
}

/// GPU memory by process id; `None` for a process NVML would not size.
type GpuByPid = HashMap<u32, Option<u64>>;

/// `try_lock` that waits for no one: `None` is a lock somebody holds.
fn try_lock<T>(m: &Mutex<T>) -> Option<std::sync::MutexGuard<'_, T>> {
    match m.try_lock() {
        Ok(g) => Some(g),
        Err(std::sync::TryLockError::Poisoned(p)) => Some(p.into_inner()),
        Err(std::sync::TryLockError::WouldBlock) => None,
    }
}

struct Shared {
    stop: StopShared,
    mode: AtomicU8,
    /// Set when the mode file could not be read and `warn` is assumed.
    mode_note: Mutex<Option<String>>,
    state: AtomicU8,
    /// Which file stopped answering (index + 1), or 0.
    fault: AtomicU8,
    locked: AtomicBool,
    /// Wall seconds of the guard's last tick: a thread that stopped says so.
    heartbeat_s: AtomicU64,
    /// Wall seconds of the writer's last turn, and whether it could not start:
    /// a writer that is dead or stuck means events cannot be delivered.
    writer_beat_s: AtomicU64,
    writer_failed: AtomicBool,
    /// Warns counted since the last one that became an event, and the wall
    /// time of the last warn of any kind.
    more_warns: AtomicU64,
    last_warn_ms: AtomicU64,
    /// Why the guard could not start, written once before it is read.
    unsupported: OnceLock<String>,
    samples: Ring,
    verdicts: Ring,
    outbox: Mutex<Outbox>,
    dir: PathBuf,
    timing: Timing,
}

/// The guard: its threads, its mode and what it has to say.
pub struct Guard {
    shared: Arc<Shared>,
}

fn wall_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn mode_file(dir: &Path) -> PathBuf {
    dir.join("mode")
}

/// The mode on disk and a note when the file could not be trusted. A missing
/// file is the default; an empty, unreadable or unknown one, or a link, reads
/// as `warn` and says so.
fn stored_mode(dir: &Path) -> (Mode, Option<String>) {
    let path = mode_file(dir);
    if std::fs::symlink_metadata(&path).is_err() {
        return (Mode::Warn, None);
    }
    let read = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)
        .and_then(std::io::read_to_string);
    match read.ok().and_then(|w| Mode::parse(&w)) {
        Some(mode) => (mode, None),
        None => (
            Mode::Warn,
            Some(format!(
                "the mode file {} is empty, unreadable or not a mode; warn is assumed",
                path.display()
            )),
        ),
    }
}

/// Write a file so that a reset leaves the old one or the new one: a temp
/// file of its own name that is never followed, synced, renamed and the
/// directory synced.
fn write_atomic(dir: &Path, name: &str, body: &[u8]) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    let tmp = dir.join(format!("{name}.{}.{nanos}.tmp", std::process::id()));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    let written = file.write_all(body).and_then(|_| file.sync_all());
    if let Err(e) = written {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    drop(file);
    if let Err(e) = std::fs::rename(&tmp, dir.join(name)) {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    sync_dir(dir);
    Ok(())
}

fn sync_dir(dir: &Path) {
    if let Ok(d) = File::open(dir) {
        let _ = d.sync_all();
    }
}

impl Guard {
    /// Start watching `scope`, keeping its mode and records in `dir`.
    pub fn start(dir: PathBuf, scope: Scope) -> Guard {
        Self::start_with(dir, scope, Timing::default())
    }

    pub fn start_with(dir: PathBuf, scope: Scope, timing: Timing) -> Guard {
        let (mode, note) = stored_mode(&dir);
        let shared = Arc::new(Shared {
            stop: StopShared::default(),
            mode: AtomicU8::new(mode as u8),
            mode_note: Mutex::new(note),
            state: AtomicU8::new(STARTING),
            fault: AtomicU8::new(0),
            locked: AtomicBool::new(false),
            heartbeat_s: AtomicU64::new(0),
            writer_beat_s: AtomicU64::new((wall_ms() / 1000) as u64),
            writer_failed: AtomicBool::new(false),
            more_warns: AtomicU64::new(0),
            last_warn_ms: AtomicU64::new(0),
            unsupported: OnceLock::new(),
            samples: Ring::new(SAMPLE_RING),
            verdicts: Ring::new(VERDICT_RING),
            outbox: Mutex::new(Outbox {
                queue: VecDeque::with_capacity(OUTBOX_CAPACITY),
                dropped: 0,
                dropped_total: 0,
            }),
            dir,
            timing,
        });
        let writer = Arc::clone(&shared);
        let spawned_writer = std::thread::Builder::new()
            .name("memory-guard-writer".into())
            .spawn(move || write_loop(writer));
        if spawned_writer.is_err() {
            shared.writer_failed.store(true, Ordering::Release);
        }
        let theirs = Arc::clone(&shared);
        let spawned = std::thread::Builder::new()
            .name("memory-guard".into())
            // The stack is part of what is locked, so it is small and known.
            .stack_size(HOT_STACK)
            .spawn(move || hot(theirs, scope));
        if let Err(e) = spawned {
            let _ = shared
                .unsupported
                .set(format!("the guard's thread did not start: {e}"));
            shared.state.store(UNSUPPORTED, Ordering::Release);
        }
        Guard { shared }
    }

    pub fn mode(&self) -> Mode {
        Mode::from_u8(self.shared.mode.load(Ordering::Relaxed))
    }

    /// The runtime's socket, which `stop` writes to. `None` is a node whose
    /// runtime is not on a unix socket: the guard says it can only warn.
    pub fn set_socket(&self, socket: Option<PathBuf>) {
        *self
            .shared
            .stop
            .socket
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = socket;
    }

    /// The deployments the control plane says are still loading. Not told:
    /// every run is serving (the control plane's word is believed for
    /// [`guard_stop::LOADING_STALE_S`] seconds).
    pub fn set_loading(&self, deployments: &[String]) {
        *self
            .shared
            .stop
            .loading_set
            .lock()
            .unwrap_or_else(|e| e.into_inner()) =
            Some((Instant::now(), deployments.iter().cloned().collect()));
    }

    /// Take `word` as the mode, writing the file only when it differs from
    /// what is kept. A refusal says why.
    pub fn set_mode(&self, word: &str) -> Result<Mode, String> {
        let mode = Mode::parse(word)
            .ok_or_else(|| format!("this agent has no guard mode called '{}'", word.trim()))?;
        let (kept, note) = stored_mode(&self.shared.dir);
        let already = kept == mode && note.is_none() && mode_file(&self.shared.dir).exists();
        // An absent file is the default: asking for it needs no write either.
        let default_asked = mode == Mode::Warn
            && note.is_none()
            && std::fs::symlink_metadata(mode_file(&self.shared.dir)).is_err();
        if !already && !default_asked {
            write_atomic(&self.shared.dir, "mode", mode.word().as_bytes())
                .map_err(|e| format!("the mode could not be kept: {e}"))?;
        }
        self.shared.mode.store(mode as u8, Ordering::Relaxed);
        *self
            .shared
            .mode_note
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = None;
        Ok(mode)
    }

    /// What the guard says about itself.
    pub fn fact(&self, refused: Option<String>) -> GuardFact {
        let s = &self.shared;
        let mode = self.mode();
        let note = s
            .mode_note
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        let fault = s.fault.load(Ordering::Acquire);
        let now_s = (wall_ms() / 1000) as u64;
        let beat = s.heartbeat_s.load(Ordering::Relaxed);
        let (state, reason) = match s.state.load(Ordering::Acquire) {
            UNSUPPORTED => (
                "unsupported",
                s.unsupported.get().cloned().unwrap_or_default(),
            ),
            _ if mode == Mode::Off => ("off", String::new()),
            _ if fault != 0 => (
                "unsupported",
                format!(
                    "{} did not answer; the guard cannot watch until it does",
                    FILE_NAMES[usize::from(fault) - 1]
                ),
            ),
            STARTING => ("starting", String::new()),
            _ if s.writer_failed.load(Ordering::Acquire) => (
                "stalled",
                "events cannot be delivered: the guard's writer thread did not start".to_string(),
            ),
            _ if now_s.saturating_sub(s.writer_beat_s.load(Ordering::Relaxed))
                > STALLED_AFTER_S =>
            {
                (
                    "stalled",
                    format!(
                    "events cannot be delivered: the guard's writer thread has not run for {} s \
                     (a disk that does not answer, or a thread that died)",
                    now_s.saturating_sub(s.writer_beat_s.load(Ordering::Relaxed))
                ),
                )
            }
            _ if beat != 0 && now_s.saturating_sub(beat) > STALLED_AFTER_S => (
                "stalled",
                format!(
                    "the guard's thread has not run for {} s",
                    now_s.saturating_sub(beat)
                ),
            ),
            WARNING => ("warning", String::new()),
            _ => ("watching", String::new()),
        };
        let stop_note = if mode == Mode::Stop {
            let note = s
                .stop
                .note
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .clone();
            let uncovered = s.stop.uncovered.load(Ordering::Relaxed);
            let cover = (uncovered > 0).then(|| {
                format!(
                    "{uncovered} run(s) here were started before stop could tell whose they are \
                     and are never stopped: redeploy them to be covered"
                )
            });
            let blind = s.stop.gpu_blind.load(Ordering::Relaxed).then(|| {
                "cannot tell who uses the GPU memory (NVML has not answered for 10 s), \
                 so stop will not stop a run for a shortage it cannot attribute"
                    .to_string()
            });
            let parts: Vec<String> = [note, cover, blind].into_iter().flatten().collect();
            (!parts.is_empty()).then(|| parts.join("; "))
        } else {
            None
        };
        let reason = refused
            .or_else(|| (!reason.is_empty()).then_some(reason))
            .or(stop_note)
            .or(note)
            .unwrap_or_default();
        GuardFact {
            mode: mode.word().into(),
            state: state.into(),
            reason,
            locked: s.locked.load(Ordering::Relaxed),
            more_warns: s.more_warns.load(Ordering::Relaxed) as u32,
            last_warn_unix_ms: s.last_warn_ms.load(Ordering::Relaxed) as i64,
            dropped_samples: s.samples.dropped.load(Ordering::Relaxed),
            dropped_verdicts: s.verdicts.dropped.load(Ordering::Relaxed),
            dropped_events: s
                .outbox
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .dropped_total,
        }
    }

    /// The events not yet taken, and how many were dropped since.
    pub fn take_events(&self) -> (Vec<hp::HostEvent>, u64) {
        let mut outbox = self.shared.outbox.lock().unwrap_or_else(|e| e.into_inner());
        let events: Vec<_> = outbox.queue.drain(..).collect();
        let dropped = std::mem::take(&mut outbox.dropped);
        drop(outbox);
        if events.iter().any(|e| e.kind == KIND_WARN) {
            // Handed over: after a reset it is not reported a second time.
            let _ = std::fs::remove_file(self.shared.dir.join(PENDING_FILE));
        }
        (events, dropped)
    }
}

/// A guard whose thread has not ticked for this long is stalled.
const STALLED_AFTER_S: u64 = 10;
const HOT_STACK: usize = 512 * 1024;
/// How much stack below the loop is touched and locked.
const HOT_STACK_LOCKED: usize = 128 * 1024;

// ---- the guard's thread -----------------------------------------------------

/// Touch every page of the stack below this frame so it is mapped, then lock
/// it. Whatever the loop's calls will use is within it.
#[inline(never)]
fn lock_stack() -> bool {
    let mut pad = [0u8; HOT_STACK_LOCKED];
    for i in (0..pad.len()).step_by(4096) {
        // SAFETY: in bounds of `pad`; volatile so the touch is not removed.
        unsafe { std::ptr::write_volatile(pad.as_mut_ptr().add(i), 1) };
    }
    let ok = lock_range(pad.as_ptr(), pad.len());
    std::hint::black_box(&pad);
    ok
}

fn set_state(shared: &Shared, state: u8) {
    shared.state.store(state, Ordering::Release);
}

fn hot(shared: Arc<Shared>, scope: Scope) {
    let mut reader = match Reader::open(&scope) {
        Ok(r) => r,
        Err(why) => {
            let _ = shared.unsupported.set(why);
            set_state(&shared, UNSUPPORTED);
            return;
        }
    };
    if !cfg!(target_os = "linux") {
        let _ = shared
            .unsupported
            .set("memory pressure is not read on this platform".into());
        set_state(&shared, UNSUPPORTED);
        return;
    }
    // What this thread reads and writes, and nothing else. The soft limit on
    // locked memory is raised to what the hard limit allows, never above what
    // is needed and never lowering either.
    raise_memlock_soft();
    let locked = reader.lock() & shared.samples.lock() & shared.verdicts.lock() & lock_stack();
    shared.locked.store(locked, Ordering::Relaxed);
    set_state(&shared, WATCHING);

    let timing = shared.timing;
    let mut detector = Detector::new(timing.rules);
    let mut stopper = Stopper::new(timing.rules.stop);
    let mut stop_armed = false;
    // The generation of the container that was asked to exit, while the
    // episode lasts; 0 when none was.
    let mut pinned_gen = 0u64;
    let started = Instant::now();
    let mut tick = timing.slow;
    let mut was_off = false;
    let mut misses = [0u32; 3];
    let mut last_record_ms: Option<u64> = None;
    let record_every_ms = timing.record_every.as_millis() as u64;
    loop {
        std::thread::sleep(tick);
        let t_ms = started.elapsed().as_millis() as u64;
        shared
            .heartbeat_s
            .store((wall_ms() / 1000) as u64, Ordering::Relaxed);
        if Mode::from_u8(shared.mode.load(Ordering::Relaxed)) == Mode::Off {
            if !was_off {
                detector.reset();
                stopper.reset();
                set_state(&shared, OFF);
                was_off = true;
            }
            tick = timing.slow;
            continue;
        }
        if was_off {
            set_state(&shared, WATCHING);
            was_off = false;
        }
        let (sample, missed) = reader.sample(t_ms);
        let mut fault = 0u8;
        for (i, miss) in missed.iter().enumerate() {
            misses[i] = if *miss {
                misses[i].saturating_add(1)
            } else {
                0
            };
            if fault == 0 && misses[i] >= MISSES_BEFORE_FAULT {
                fault = i as u8 + 1;
            }
        }
        shared.fault.store(fault, Ordering::Release);
        let Some(sample) = sample else {
            // Unknown: the detector sees the late tick when the next lands.
            continue;
        };
        tick = if sample.avail < FAST_BELOW_BYTES {
            timing.fast
        } else {
            timing.slow
        };
        if last_record_ms.is_none_or(|t| t_ms.saturating_sub(t) >= record_every_ms) {
            last_record_ms = Some(t_ms);
            shared.samples.push(&sample_record(&sample));
        }
        let verdict = detector.feed(sample);
        if Mode::from_u8(shared.mode.load(Ordering::Relaxed)) == Mode::Stop {
            stop_armed = true;
            stop_step(
                &shared,
                &mut stopper,
                &sample,
                detector.is_warning(),
                t_ms,
                &mut pinned_gen,
            );
        } else if stop_armed {
            stopper.reset();
            stop_armed = false;
            if pinned_gen != 0 {
                shared.stop.release.store(true, Ordering::Release);
                pinned_gen = 0;
            }
        }
        match verdict {
            Verdict::Quiet => {}
            Verdict::Warn(r) => {
                set_state(&shared, WARNING);
                shared
                    .verdicts
                    .push(&verdict_record(KIND_V_WARN, t_ms, wall_ms(), &r));
            }
            Verdict::Clear(r, why) => {
                set_state(&shared, WATCHING);
                // The warn is over: so is any decision it led to.
                stopper.reset();
                if pinned_gen != 0 {
                    shared.stop.release.store(true, Ordering::Release);
                    pinned_gen = 0;
                }
                let kind = match why {
                    ClearReason::Recovered => KIND_V_CLEAR_RECOVERED,
                    ClearReason::NoPressure => KIND_V_CLEAR_QUIET,
                };
                // A clear gives way to a warn when the ring is nearly full.
                if shared.verdicts.len() + VERDICT_RESERVE >= VERDICT_RING {
                    shared.verdicts.dropped.fetch_add(1, Ordering::Relaxed);
                } else {
                    shared
                        .verdicts
                        .push(&verdict_record(kind, t_ms, wall_ms(), &r));
                }
            }
        }
    }
}

/// One sample of the stop decision, as the guard's thread takes it: decide,
/// act, and say when an episode is over so the writer lets go of what was
/// pinned. Nothing here allocates or waits.
fn stop_step(
    shared: &Shared,
    stopper: &mut Stopper,
    sample: &Sample,
    warning: bool,
    t_ms: u64,
    pinned_gen: &mut u64,
) {
    let floor = floor_of(sample.total);
    let loading = shared.stop.loading.load(Ordering::Relaxed);
    let gone = *pinned_gen != 0 && shared.stop.gone.load(Ordering::Acquire) == *pinned_gen;
    let action = stopper.step_with(sample, floor, warning, loading, gone);
    if action != Action::None {
        stop_now(shared, stopper, action, sample, floor, t_ms, pinned_gen);
    }
    // The episode is over (the container went, memory came back, the kill was
    // sent): the writer lets go of what was pinned.
    if *pinned_gen != 0 && !stopper.is_termed() {
        shared.stop.release.store(true, Ordering::Release);
        *pinned_gen = 0;
    }
}

/// A stop or a kill, decided: SIGTERM to the chosen container's engine, or
/// SIGKILL to the one that was asked and to no other, and a record for the
/// writer's thread to say it. Nothing here allocates or waits.
fn stop_now(
    shared: &Shared,
    stopper: &mut Stopper,
    action: Action,
    s: &Sample,
    floor: u64,
    t_ms: u64,
    pinned_gen: &mut u64,
) {
    let (signal, why) = match action {
        Action::Term(why) => (Signal::Term, why.code()),
        Action::Kill(why) => (Signal::Kill, why.code()),
        Action::None => return,
    };
    let (fired, generation) = match signal {
        Signal::Term => ask(shared, pinned_gen),
        Signal::Kill => kill_pinned(shared, *pinned_gen),
    };
    if matches!(fired, Fired::Busy) {
        // Not lost: decided again at the next sample.
        match signal {
            Signal::Term => stopper.retry_term(t_ms),
            Signal::Kill => stopper.retry_kill(),
        }
        return;
    }
    // With nothing armed there is nothing to wait for and nothing to kill: the
    // guard says so once and looks again after its cooldown.
    if signal == Signal::Term && matches!(fired, Fired::NoTarget) {
        stopper.nothing_to_stop(t_ms);
    }
    let mut r = [0; WORDS];
    r[0] = KIND_V_STOP;
    r[1] = t_ms;
    r[2] = s.avail;
    r[3] = s.total;
    r[4] = bits_of(s.psi_full_avg10);
    r[6] = floor;
    r[7] = if signal == Signal::Term { 1 } else { 2 };
    r[8] = why;
    r[9] = wall_ms() as u64;
    r[10] = match fired {
        Fired::Sent => 0,
        Fired::NoTarget | Fired::Busy => 1,
        Fired::WriteFailed => 2,
    };
    r[11] = generation;
    shared.verdicts.push(&r);
}

/// Ask the armed container to exit, and pin it: what is asked is what a later
/// SIGKILL goes to. `try_lock`: the writer's thread is swapping targets for a
/// moment at most, and the guard does not wait for it.
fn ask(shared: &Shared, pinned_gen: &mut u64) -> (Fired, u64) {
    let Some(mut pinned) = try_lock(&shared.stop.pinned) else {
        return (Fired::Busy, 0);
    };
    if pinned.is_some() {
        // The writer has not let go of the last one yet.
        return (Fired::Busy, 0);
    }
    let Some(mut armed) = try_lock(&shared.stop.armed) else {
        return (Fired::Busy, 0);
    };
    let Some(target) = armed.take() else {
        return (Fired::NoTarget, 0);
    };
    let fired = target.fire(Signal::Term);
    let generation = target.generation;
    *pinned = Some(target);
    *pinned_gen = generation;
    (fired, generation)
}

/// SIGKILL to the container that was asked, and to nothing else.
fn kill_pinned(shared: &Shared, pinned_gen: u64) -> (Fired, u64) {
    let Some(pinned) = try_lock(&shared.stop.pinned) else {
        return (Fired::Busy, 0);
    };
    match pinned.as_ref() {
        Some(a) if a.generation == pinned_gen && pinned_gen != 0 => {
            (a.fire(Signal::Kill), a.generation)
        }
        _ => (Fired::NoTarget, 0),
    }
}

/// What the guard needs locked: its buffers, rings and stack, a little over
/// 200 KB. A soft limit under that is raised to it when the hard limit allows;
/// nothing is lowered, and a hard limit that is too low stays (and `locked`
/// says so).
const MEMLOCK_NEEDED: u64 = 1 << 20;

fn raise_memlock_soft() {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: `limit` is a valid out-pointer for the call.
    if unsafe { libc::getrlimit(libc::RLIMIT_MEMLOCK, &mut limit) } != 0 {
        return;
    }
    let wanted = (MEMLOCK_NEEDED as libc::rlim_t).min(limit.rlim_max);
    if limit.rlim_cur >= wanted {
        return;
    }
    limit.rlim_cur = wanted;
    // SAFETY: `limit` is valid; only the soft limit changes, within the hard.
    unsafe { libc::setrlimit(libc::RLIMIT_MEMLOCK, &limit) };
}

// ---- the record around a warn -----------------------------------------------

pub fn csv_header() -> &'static str {
    "t_ms,avail_bytes,total_bytes,psi_full_avg10,pswpin\n"
}

fn csv_rows(rows: impl Iterator<Item = Sample>) -> String {
    let mut out = String::new();
    for s in rows {
        let psi = s.psi_full_avg10.map(|v| v.to_string()).unwrap_or_default();
        let swap = s.pswpin.map(|v| v.to_string()).unwrap_or_default();
        out.push_str(&format!(
            "{},{},{},{},{}\n",
            s.t_ms, s.avail, s.total, psi, swap
        ));
    }
    out
}

pub fn csv_of(rows: impl Iterator<Item = Sample>) -> String {
    format!("{}{}", csv_header(), csv_rows(rows))
}

/// The series, kept so the thresholds can be judged from real events. Before a
/// warn only the last stretch is kept in memory; at the warn it is written and
/// synced, and what comes after is appended and synced every few seconds, so a
/// node that freezes and is reset still leaves a file.
struct Recorder {
    /// The number the next record file gets: one more than the highest kept.
    next_seq: u64,
    before: VecDeque<Sample>,
    last_t: Option<u64>,
    active: Option<Active>,
    dir: PathBuf,
}

struct Active {
    file: File,
    end_ms: u64,
    pending: Vec<Sample>,
    last_flush: Instant,
}

impl Recorder {
    fn new(dir: PathBuf) -> Self {
        Self {
            next_seq: record_seqs(&dir).last().map_or(1, |(seq, _)| seq + 1),
            before: VecDeque::with_capacity((RECORD_SPAN_MS / RECORD_EVERY_MS) as usize + 1),
            last_t: None,
            active: None,
            dir,
        }
    }

    fn push(&mut self, s: Sample) {
        if self
            .last_t
            .is_some_and(|t| s.t_ms >= t && s.t_ms - t < RECORD_EVERY_MS)
        {
            return;
        }
        self.last_t = Some(s.t_ms);
        if let Some(active) = &mut self.active {
            active.pending.push(s);
            return;
        }
        let keep = (RECORD_SPAN_MS / RECORD_EVERY_MS) as usize;
        while self.before.len() >= keep {
            self.before.pop_front();
        }
        self.before.push_back(s);
    }

    /// A warn at `latest_ms`: write what led to it now, and sync it.
    fn warned(&mut self, latest_ms: u64) -> Option<String> {
        if self.active.is_some() {
            return None;
        }
        let name = format!("warn-{:06}.csv", self.next_seq);
        self.next_seq += 1;
        let body = csv_of(self.before.iter().copied());
        let opened = std::fs::create_dir_all(&self.dir).and_then(|_| {
            let mut file = std::fs::OpenOptions::new()
                .write(true)
                .create(true)
                .truncate(true)
                .mode(0o600)
                .open(self.dir.join(&name))?;
            file.write_all(body.as_bytes())?;
            file.sync_all()?;
            sync_dir(&self.dir);
            Ok(file)
        });
        let file = opened.ok()?;
        self.before.clear();
        self.active = Some(Active {
            file,
            end_ms: latest_ms + RECORD_SPAN_MS,
            pending: Vec::new(),
            last_flush: Instant::now(),
        });
        prune_records(&self.dir);
        Some(name)
    }

    /// Append what has come in, every few seconds, and close the file when
    /// its span is over.
    fn tick(&mut self, latest_ms: u64) {
        let Some(active) = &mut self.active else {
            return;
        };
        let over = latest_ms >= active.end_ms;
        if !active.pending.is_empty() && (over || active.last_flush.elapsed() >= RECORD_FLUSH_EVERY)
        {
            let body = csv_rows(active.pending.drain(..));
            let _ = active
                .file
                .write_all(body.as_bytes())
                .and_then(|_| active.file.sync_data());
            active.last_flush = Instant::now();
        }
        if over {
            self.active = None;
        }
    }
}

/// The record files in `dir` and their sequence numbers, oldest first. The
/// number is the guard's own count, never a clock.
fn record_seqs(dir: &Path) -> Vec<(u64, String)> {
    let Ok(read) = std::fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut files: Vec<(u64, String)> = read
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter_map(|n| {
            let seq = n
                .strip_prefix("warn-")?
                .strip_suffix(".csv")?
                .parse()
                .ok()?;
            Some((seq, n))
        })
        .collect();
    files.sort();
    files
}

fn prune_records(dir: &Path) {
    let mut files = record_seqs(dir);
    while files.len() > RECORDS_KEPT {
        let (_, name) = files.remove(0);
        let _ = std::fs::remove_file(dir.join(name));
    }
}

// ---- the writer's thread ----------------------------------------------------

/// The last warn not yet handed to the control plane, kept beside the CSV so a
/// machine that freezes and is reset reports it when it is back.
const PENDING_FILE: &str = "pending-warn.json";

fn event_json(e: &hp::HostEvent) -> String {
    serde_json::json!({
        "time_unix_ms": e.time_unix_ms,
        "kind": e.kind,
        "severity": e.severity,
        "pid": e.pid,
        "comm": e.comm,
        "detail": e.detail,
    })
    .to_string()
}

fn event_of_json(text: &str) -> Option<hp::HostEvent> {
    let v: serde_json::Value = serde_json::from_str(text).ok()?;
    let mut event = hp::HostEvent {
        time_unix_ms: v["time_unix_ms"].as_i64()?,
        source: SOURCE.into(),
        kind: v["kind"].as_str()?.into(),
        severity: v["severity"].as_u64()? as u32,
        pid: v["pid"].as_u64().unwrap_or(0) as u32,
        comm: v["comm"].as_str().unwrap_or("").into(),
        ..Default::default()
    };
    for (k, val) in v["detail"].as_object()? {
        event.detail.insert(k.clone(), val.as_str()?.into());
    }
    Some(event)
}

/// What the writer remembers about the warns it has reported.
#[derive(Default)]
struct Reported {
    /// The guard's own clock (milliseconds) at the last warn that became an
    /// event, and what was available then.
    last_t_ms: Option<u64>,
    last_avail: u64,
    suppressed: u32,
    /// A warn was reported and not yet cleared.
    open: bool,
}

fn write_loop(shared: Arc<Shared>) {
    let mut recorder = Recorder::new(shared.dir.join("records"));
    let mut reported = Reported::default();
    let mut latest = 0u64;
    // A warn from before a reset that was never handed over.
    if let Ok(text) = std::fs::read_to_string(shared.dir.join(PENDING_FILE)) {
        if let Some(mut event) = event_of_json(&text) {
            event
                .detail
                .insert("reported_after_restart".into(), "true".into());
            shared
                .outbox
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(event);
        }
    }
    let mut stopw = StopWriter::new();
    loop {
        std::thread::sleep(WRITER_TICK);
        stopw.tick(&shared);
        shared
            .writer_beat_s
            .store((wall_ms() / 1000) as u64, Ordering::Relaxed);
        while let Some(r) = shared.samples.pop() {
            let s = sample_of(&r);
            shared.stop.avail.store(s.avail, Ordering::Relaxed);
            shared.stop.total.store(s.total, Ordering::Relaxed);
            latest = latest.max(s.t_ms);
            recorder.push(s);
        }
        while let Some(r) = shared.verdicts.pop() {
            if r[0] == KIND_V_STOP {
                handle_stop(&shared, &r);
            } else {
                handle_verdict(&shared, &mut recorder, &mut reported, &r, latest);
            }
        }
        recorder.tick(latest);
    }
}

fn handle_verdict(
    shared: &Shared,
    recorder: &mut Recorder,
    reported: &mut Reported,
    r: &Record,
    latest: u64,
) {
    let wall = r[9] as i64;
    let reading = reading_of(r);
    match r[0] {
        KIND_V_WARN => {
            let t = r[1];
            // The evidence is always kept: a worse shortage ten minutes after
            // a first one must leave its series too.
            let record = recorder.warned(latest);
            shared.last_warn_ms.store(wall as u64, Ordering::Relaxed);
            // One event per half hour by the guard's own clock, so a clock
            // that steps back cannot silence it, unless this one is clearly
            // worse than the one reported.
            let due = reported
                .last_t_ms
                .is_none_or(|l| t.saturating_sub(l) >= WARN_EVENT_EVERY_MS as u64);
            let worse =
                !due && reading.avail.saturating_mul(10) <= reported.last_avail.saturating_mul(9);
            if !due && !worse {
                reported.suppressed += 1;
                shared
                    .more_warns
                    .store(u64::from(reported.suppressed), Ordering::Relaxed);
                return;
            }
            let mut event = warn_event(&reading, wall);
            // In warn mode: which run stop would have chosen, and why (or why
            // none). Evidence from real nodes, nothing is done with it.
            if Mode::from_u8(shared.mode.load(Ordering::Relaxed)) == Mode::Warn {
                let would = shared.stop.would.lock().unwrap_or_else(|e| e.into_inner());
                for (k, v) in would.iter() {
                    event.detail.insert(k.clone(), v.clone());
                }
            }
            if worse {
                event.detail.insert(
                    "worse_than_reported_bytes".into(),
                    reported.last_avail.to_string(),
                );
            }
            if reported.suppressed > 0 {
                event
                    .detail
                    .insert("suppressed_warns".into(), reported.suppressed.to_string());
                reported.suppressed = 0;
            }
            shared.more_warns.store(0, Ordering::Relaxed);
            if let Some(name) = record {
                event.detail.insert("record".into(), name);
            }
            let _ = write_atomic(&shared.dir, PENDING_FILE, event_json(&event).as_bytes());
            tracing::info!("the memory guard warned: memory is running out");
            reported.last_t_ms = Some(t);
            reported.last_avail = reading.avail;
            reported.open = true;
            shared
                .outbox
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(event);
        }
        // Handled by `handle_stop`, which needs the shared state to be an `Arc`.
        KIND_V_STOP => {}
        KIND_V_CLEAR_RECOVERED | KIND_V_CLEAR_QUIET => {
            if !std::mem::take(&mut reported.open) {
                return;
            }
            let why = if r[0] == KIND_V_CLEAR_QUIET {
                "no_pressure"
            } else {
                "recovered"
            };
            let mut event = base_event(KIND_CLEAR, 0, &reading, wall);
            event.detail.insert("reason".into(), why.into());
            shared
                .outbox
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(event);
        }
        _ => {}
    }
}

// ---- the writer's half of stopping a run ------------------------------------

/// How often the writer looks at the runtime's containers and re-arms.
const STOP_REFRESH: Duration = Duration::from_secs(1);
/// In warn mode the same look is taken, to say what stop would have done:
/// every 2 s from the moment memory is short, and every 10 s otherwise (three
/// points fill the growth window), so the default mode costs next to nothing.
const WOULD_REFRESH: Duration = Duration::from_secs(2);
const CALM_REFRESH: Duration = Duration::from_secs(10);
/// A connection is replaced at least this often: one the runtime closed for
/// being idle must not be what the guard's write goes to.
const REARM_EVERY: Duration = Duration::from_secs(2);
/// How long a SIGKILL is watched for the container to be gone.
const KILL_OBSERVED_FOR: Duration = Duration::from_secs(10);
/// How old NVML's last answer may be and still be used.
const GPU_FRESH: Duration = Duration::from_secs(10);
/// The same while memory is not short and the poll is slow.
const GPU_FRESH_CALM: Duration = Duration::from_secs(25);

struct StopWriter {
    tracker: Tracker,
    generation: u64,
    last_refresh: Option<Instant>,
    armed_at: Option<Instant>,
    pinned_at: Option<Instant>,
    started: Instant,
    gpu_started: bool,
    /// A container that was asked or killed and had an NVIDIA device open: the
    /// GPU is settled once its engine is gone.
    watch: Option<(Armed, Instant)>,
    /// A settle is running (one at a time).
    settling: Arc<AtomicBool>,
}

impl StopWriter {
    fn new() -> Self {
        Self {
            tracker: Tracker::new(),
            generation: 0,
            last_refresh: None,
            armed_at: None,
            pinned_at: None,
            started: Instant::now(),
            gpu_started: false,
            watch: None,
            settling: Arc::new(AtomicBool::new(false)),
        }
    }

    fn tick(&mut self, shared: &Arc<Shared>) {
        // The guard's thread ended an episode: let go of what was pinned.
        if shared.stop.release.swap(false, Ordering::AcqRel) {
            let released = shared
                .stop
                .pinned
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .take();
            self.pinned_at = None;
            // Whatever ended the episode, an engine that had the GPU open is
            // watched until it is gone, and the GPU settled then.
            if let Some(a) = released.filter(|a| a.had_device) {
                self.watch = Some((a, Instant::now()));
            }
        }
        let mode = Mode::from_u8(shared.mode.load(Ordering::Relaxed));
        if mode != Mode::Stop {
            if self.armed_at.take().is_some() {
                self.disarm(shared, None);
            }
            *shared.stop.pinned.lock().unwrap_or_else(|e| e.into_inner()) = None;
            if mode == Mode::Off {
                shared
                    .stop
                    .would
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .clear();
                return;
            }
        }
        // Short: a warning is open, or available memory is under the clear
        // level. Before the first sample nothing is known, which is short.
        let avail = shared.stop.avail.load(Ordering::Relaxed);
        let total = shared.stop.total.load(Ordering::Relaxed);
        let short = total == 0
            || shared.state.load(Ordering::Acquire) == WARNING
            || avail < guard_stop::clear_level(floor_of(total));
        let close = mode == Mode::Stop || short;
        shared.stop.close.store(close, Ordering::Relaxed);
        let every = if mode == Mode::Stop {
            STOP_REFRESH
        } else if short {
            WOULD_REFRESH
        } else {
            CALM_REFRESH
        };
        if self.last_refresh.is_some_and(|t| t.elapsed() < every) {
            return;
        }
        self.last_refresh = Some(Instant::now());
        self.settle_after_stop(shared, short);
        *shared
            .stop
            .cgroup_root
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = Some(self.tracker.cgroup_root().to_path_buf());
        self.start_gpu_poller(shared);
        if mode == Mode::Stop {
            self.hold_pinned(shared);
        }
        self.refresh(shared, mode == Mode::Stop);
    }

    /// NVML's view of the GPU's memory by process, on a thread of its own: the
    /// sensor may take seconds on a wedged driver, and nothing else here may
    /// wait for that.
    fn start_gpu_poller(&mut self, shared: &Arc<Shared>) {
        if std::mem::replace(&mut self.gpu_started, true) {
            return;
        }
        let shared = Arc::clone(shared);
        let _ = std::thread::Builder::new()
            .name("memory-guard-gpu".into())
            .spawn(move || loop {
                // Every 2 s while the guard looks closely, every 10 s while
                // memory is not short.
                let calm = !shared.stop.close.load(Ordering::Relaxed);
                std::thread::sleep(Duration::from_secs(if calm { 10 } else { 2 }));
                if Mode::from_u8(shared.mode.load(Ordering::Relaxed)) == Mode::Off {
                    continue;
                }
                let answer = match super::gpu_sensor::global().sample() {
                    Ok(sample) => {
                        shared.stop.gpu_ever.store(true, Ordering::Relaxed);
                        let mut by_pid: HashMap<u32, Option<u64>> = HashMap::new();
                        for p in sample.processes {
                            let entry = by_pid.entry(p.pid).or_insert(Some(0));
                            *entry = match (*entry, p.used_memory_bytes) {
                                (Some(sum), Some(bytes)) => Some(sum + bytes),
                                _ => None,
                            };
                        }
                        Some((Instant::now(), by_pid))
                    }
                    Err(_) => None,
                };
                *shared.stop.gpu.lock().unwrap_or_else(|e| e.into_inner()) = answer;
            });
    }

    /// Keep what was asked ready for a SIGKILL, and say when it has gone.
    fn hold_pinned(&mut self, shared: &Shared) {
        let socket = shared
            .stop
            .socket
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        let Some(socket) = socket else { return };
        let mut slot = shared.stop.pinned.lock().unwrap_or_else(|e| e.into_inner());
        let Some(pinned) = slot.as_mut() else { return };
        if pinned.engines_gone(self.tracker.cgroup_root())
            || guard_stop::gone(&socket, &pinned.candidate, self.tracker.cgroup_root())
        {
            shared.stop.gone.store(pinned.generation, Ordering::Release);
            return;
        }
        if self.pinned_at.is_none_or(|t| t.elapsed() >= REARM_EVERY) {
            self.pinned_at = Some(Instant::now());
            let _ = pinned.refresh(
                &socket,
                self.tracker.proc_root(),
                self.tracker.cgroup_root(),
            );
        }
    }

    /// After a guard stop whose engine had the GPU open: once its processes
    /// are gone, and memory is no longer short (a CUDA context needs some),
    /// settle the GPU, best effort, one at a time. The control plane's own
    /// teardown comes after the engine is gone, finds no device open, and
    /// would not.
    fn settle_after_stop(&mut self, shared: &Shared, short: bool) {
        let Some((armed, since)) = &self.watch else {
            return;
        };
        let socket = shared
            .stop
            .socket
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        let root = self.tracker.cgroup_root();
        let gone = armed.engines_gone(root)
            || socket
                .as_deref()
                .is_some_and(|s| guard_stop::gone(s, &armed.candidate, root));
        match guard_stop::settle_due(
            armed.had_device,
            gone,
            short,
            since.elapsed(),
            self.settling.load(Ordering::Acquire),
        ) {
            guard_stop::Settle::Wait => {}
            guard_stop::Settle::Drop => self.watch = None,
            guard_stop::Settle::Now => {
                self.watch = None;
                self.settling.store(true, Ordering::Release);
                let flag = Arc::clone(&self.settling);
                let spawned = std::thread::Builder::new()
                    .name("memory-guard-settle".into())
                    .spawn(move || {
                        super::gpu_settle::settle_blocking();
                        flag.store(false, Ordering::Release);
                    });
                if spawned.is_err() {
                    self.settling.store(false, Ordering::Release);
                }
            }
        }
    }

    /// What stop would have done, for the next warn event in warn mode.
    fn say_would(&self, shared: &Shared, container: &str, why: &str, more: &[(&str, String)]) {
        let mut v = vec![
            ("would_stop".to_string(), container.to_string()),
            ("would_stop_why".to_string(), why.to_string()),
        ];
        v.extend(more.iter().map(|(k, x)| (k.to_string(), x.clone())));
        *shared.stop.would.lock().unwrap_or_else(|e| e.into_inner()) = v;
    }

    /// Nothing is armed, and `why` (when there is one) is what the guard says
    /// about it.
    fn disarm(&mut self, shared: &Shared, why: Option<String>) {
        *shared.stop.armed.lock().unwrap_or_else(|e| e.into_inner()) = None;
        shared.stop.loading.store(false, Ordering::Relaxed);
        *shared.stop.note.lock().unwrap_or_else(|e| e.into_inner()) = why;
    }

    fn refresh(&mut self, shared: &Shared, arm: bool) {
        let socket = shared
            .stop
            .socket
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        let Some(socket) = socket else {
            self.armed_at = None;
            self.say_would(shared, "none", "no_runtime_socket", &[]);
            self.disarm(
                shared,
                Some(
                    "stop can only warn here: the container runtime is not on a unix socket"
                        .to_string(),
                ),
            );
            return;
        };
        let listed = match guard_stop::list_ours(&socket) {
            Ok(listed) => listed,
            Err(e) => {
                self.armed_at = None;
                self.say_would(shared, "none", "runtime_did_not_answer", &[]);
                self.disarm(
                    shared,
                    Some(format!(
                        "stop can only warn now: the container runtime did not answer ({e})"
                    )),
                );
                return;
            }
        };
        let now_ms = self.started.elapsed().as_millis() as u64;
        let now_s = (wall_ms() / 1000) as u64;
        let loading: HashSet<String> = shared
            .stop
            .loading_set
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .filter(|(at, _)| at.elapsed().as_secs() < guard_stop::LOADING_STALE_S)
            .map(|(_, set)| set.clone())
            .unwrap_or_default();
        let gpu: Option<HashMap<u32, Option<u64>>> = shared
            .stop
            .gpu
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .filter(|(at, _)| {
                at.elapsed()
                    < if shared.stop.close.load(Ordering::Relaxed) {
                        GPU_FRESH
                    } else {
                        GPU_FRESH_CALM
                    }
            })
            .map(|(_, map)| map.clone());
        shared.stop.gpu_blind.store(
            gpu.is_none() && shared.stop.gpu_ever.load(Ordering::Relaxed),
            Ordering::Relaxed,
        );
        let install = super::labels::install();
        let view = self.tracker.observe(
            now_ms,
            now_s,
            &listed,
            &ObserveCtx {
                install: &install,
                loading: &loading,
                gpu: gpu.as_ref(),
                gpu_expected: shared.stop.gpu_ever.load(Ordering::Relaxed),
            },
            |id| guard_stop::pid_of(&socket, id),
        );
        shared
            .stop
            .uncovered
            .store(view.uncovered, Ordering::Relaxed);
        let min = shared.timing.rules.stop.min_explained_bytes;
        let target = self.tracker.target(&view, min);
        *shared
            .stop
            .no_target
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = target.as_ref().err().cloned();
        if !arm {
            // Warn mode: say what would have been chosen, arm nothing.
            match &target {
                Ok(i) => {
                    let c = &view.candidates[*i];
                    self.say_would(
                        shared,
                        &c.name,
                        "run_explains_the_shortage",
                        &[
                            ("would_stop_deployment", c.deployment.clone()),
                            ("would_stop_explained_bytes", c.explained.to_string()),
                            ("would_stop_loading", c.loading.to_string()),
                        ],
                    );
                }
                Err(why) => {
                    let mut more = Vec::new();
                    match why {
                        NoTarget::Foreign {
                            comm,
                            foreign_growth,
                            explained,
                            ..
                        } => {
                            more.push(("would_stop_foreign", comm.clone()));
                            more.push((
                                "would_stop_foreign_growth_bytes",
                                foreign_growth.to_string(),
                            ));
                            more.push(("would_stop_explained_bytes", explained.to_string()));
                        }
                        NoTarget::Unexplained {
                            explained, drop, ..
                        } => {
                            more.push(("would_stop_explained_bytes", explained.to_string()));
                            if let Some(d) = drop {
                                more.push(("would_stop_drop_bytes", d.to_string()));
                            }
                        }
                        _ => {}
                    }
                    self.say_would(shared, "none", why.reason(), &more);
                }
            }
            return;
        }
        let index = match target {
            Ok(index) => index,
            // Nothing of ours that explains the shortage, or what is not ours
            // grew more: the guard warns and says which.
            Err(_) => {
                self.armed_at = None;
                self.disarm(shared, None);
                return;
            }
        };
        let chosen = &view.candidates[index];
        let same = shared
            .stop
            .armed
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .is_some_and(|a| a.candidate.id == chosen.id);
        if same && self.armed_at.is_some_and(|t| t.elapsed() < REARM_EVERY) {
            shared.stop.loading.store(chosen.loading, Ordering::Relaxed);
            return;
        }
        self.generation += 1;
        match Armed::arm(
            &socket,
            self.generation,
            chosen.clone(),
            self.tracker.proc_root(),
            self.tracker.cgroup_root(),
        ) {
            Ok(armed) => {
                shared.stop.loading.store(armed.loading, Ordering::Relaxed);
                {
                    let mut infos = shared.stop.infos.lock().unwrap_or_else(|e| e.into_inner());
                    if infos.len() >= 8 {
                        infos.pop_front();
                    }
                    infos.push_back((self.generation, chosen.clone()));
                }
                *shared.stop.armed.lock().unwrap_or_else(|e| e.into_inner()) = Some(armed);
                *shared.stop.note.lock().unwrap_or_else(|e| e.into_inner()) = None;
                self.armed_at = Some(Instant::now());
            }
            Err(e) => {
                self.armed_at = None;
                self.disarm(
                    shared,
                    Some(format!(
                        "stop can only warn now: the runtime's socket cannot be written to ({e})"
                    )),
                );
            }
        }
    }
}

/// What a record of the guard's thread about a stop becomes: an event. A
/// SIGKILL is reported from what is observed afterwards (is the container
/// gone?), on a thread of its own, and the GPU is settled once it is.
fn handle_stop(shared: &Arc<Shared>, r: &Record) {
    let candidate = shared
        .stop
        .infos
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .iter()
        .find(|(g, _)| *g == r[11])
        .map(|(_, c)| c.clone());
    let no_target = shared
        .stop
        .no_target
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    let killed = r[7] == 2 && r[10] == 0;
    if !killed {
        let event = stop_event(r, candidate.as_ref(), no_target.as_ref(), None);
        tracing::warn!(
            kind = %event.kind,
            outcome = ?event.detail.get("outcome"),
            container = ?event.detail.get("container_name"),
            "the memory guard acted on a run"
        );
        shared
            .outbox
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push(event);
        return;
    }
    let socket = shared
        .stop
        .socket
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    let cgroup_root = shared
        .stop
        .cgroup_root
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone()
        .unwrap_or_else(|| PathBuf::from("/sys/fs/cgroup"));
    let shared = Arc::clone(shared);
    let r = *r;
    let _ = std::thread::Builder::new()
        .name("memory-guard-kill".into())
        .spawn(move || {
            let mut exited = false;
            if let (Some(socket), Some(c)) = (&socket, &candidate) {
                let until = Instant::now() + KILL_OBSERVED_FOR;
                while Instant::now() < until {
                    if guard_stop::gone(socket, c, &cgroup_root) {
                        exited = true;
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(250));
                }
            }
            let observed = if exited { "exited" } else { "not_exited" };
            let event = stop_event(&r, candidate.as_ref(), None, Some(observed));
            tracing::warn!(
                kind = %event.kind,
                outcome = observed,
                container = ?event.detail.get("container_name"),
                "the memory guard killed a run"
            );
            shared
                .outbox
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(event);
        });
}

/// The event for a stop or a kill. Pure over the record and what was armed.
/// `observed` is what was seen after a SIGKILL (`exited`, `not_exited`); a
/// SIGTERM's outcome is whether a signal was delivered.
fn stop_event(
    r: &Record,
    candidate: Option<&Candidate>,
    no_target: Option<&NoTarget>,
    observed: Option<&str>,
) -> hp::HostEvent {
    let signal = if r[7] == 2 {
        Signal::Kill
    } else {
        Signal::Term
    };
    let reading = Reading {
        avail: r[2],
        total: r[3],
        floor: r[6],
        psi_full_avg10: float_of(r[4]).unwrap_or(0.0),
        swapin_per_s: None,
        low_for_ms: 0,
        gaps: 0,
    };
    let kind = if signal == Signal::Kill {
        KIND_KILL
    } else {
        KIND_STOP
    };
    let mut event = base_event(kind, 3, &reading, r[9] as i64);
    if float_of(r[4]).is_none() {
        event.detail.remove("psi_full_avg10");
    }
    let outcome = match (observed, r[10]) {
        (Some(seen), _) => seen,
        (None, 0) => "sent",
        (None, 2) => "write_failed",
        _ => "no_target",
    };
    let d = &mut event.detail;
    d.insert("signal".into(), signal.word().into());
    d.insert("outcome".into(), outcome.into());
    let why = match signal {
        Signal::Term => match r[8] {
            2 => guard_stop::TermWhy::FastFall.word(),
            _ => guard_stop::TermWhy::WarnHeld.word(),
        },
        Signal::Kill => match r[8] {
            1 => guard_stop::KillWhy::LowMemory.word(),
            2 => guard_stop::KillWhy::Pressure.word(),
            4 => guard_stop::KillWhy::StillFalling.word(),
            _ => guard_stop::KillWhy::GraceOver.word(),
        },
    };
    d.insert("why".into(), why.into());
    match (candidate, outcome) {
        (Some(c), "sent" | "write_failed" | "exited" | "not_exited") => {
            event.container_id = c.id.clone();
            let d = &mut event.detail;
            d.insert("container".into(), c.id.clone());
            d.insert("container_name".into(), c.name.clone());
            d.insert("deployment".into(), c.deployment.clone());
            d.insert("rank".into(), c.rank.clone());
            d.insert("generation".into(), c.generation.clone());
            d.insert("held_bytes".into(), c.held.to_string());
            d.insert("growth_bytes".into(), c.growth.to_string());
            d.insert("explained_bytes".into(), c.explained.to_string());
            d.insert("gpu_known".into(), c.gpu_known.to_string());
            d.insert("loading".into(), c.loading.to_string());
        }
        _ => {
            // Nothing was stopped: say why, and what is using the memory.
            let d = &mut event.detail;
            d.insert(
                "reason".into(),
                no_target.map_or("no_run_to_stop", NoTarget::reason).into(),
            );
            match no_target {
                Some(NoTarget::Foreign {
                    pid,
                    comm,
                    rss,
                    foreign_growth,
                    explained,
                }) => {
                    event.pid = *pid;
                    event.comm = comm.clone();
                    let d = &mut event.detail;
                    d.insert("top_rss_bytes".into(), rss.to_string());
                    d.insert("foreign_growth_bytes".into(), foreign_growth.to_string());
                    d.insert("explained_bytes".into(), explained.to_string());
                }
                Some(NoTarget::Unexplained {
                    explained,
                    drop,
                    needed,
                }) => {
                    d.insert("explained_bytes".into(), explained.to_string());
                    d.insert("needed_bytes".into(), needed.to_string());
                    if let Some(drop) = drop {
                        d.insert("drop_bytes".into(), drop.to_string());
                    }
                }
                _ => {}
            }
        }
    }
    if outcome == "sent" && event.pid == 0 {
        if let Some((pid, comm, rss)) = top_process(Path::new("/proc")) {
            event.pid = pid;
            event.comm = comm;
            event.detail.insert("top_rss_bytes".into(), rss.to_string());
        }
    }
    event
}

// ---- events -----------------------------------------------------------------

/// The biggest process by resident memory: a name for the event, not a target.
pub fn top_process(proc_root: &Path) -> Option<(u32, String, u64)> {
    let mut best: Option<(u32, u64)> = None;
    for entry in std::fs::read_dir(proc_root).ok()?.flatten() {
        let Some(pid) = entry
            .file_name()
            .to_str()
            .and_then(|n| n.parse::<u32>().ok())
        else {
            continue;
        };
        let Ok(statm) = std::fs::read_to_string(entry.path().join("statm")) else {
            continue;
        };
        let pages: u64 = statm
            .split_whitespace()
            .nth(1)
            .and_then(|w| w.parse().ok())
            .unwrap_or(0);
        if best.is_none_or(|(_, p)| pages > p) {
            best = Some((pid, pages));
        }
    }
    let (pid, pages) = best?;
    let comm = std::fs::read_to_string(proc_root.join(pid.to_string()).join("comm"))
        .map(|c| c.trim().to_string())
        .unwrap_or_default();
    Some((pid, comm, pages * 4096))
}

fn base_event(kind: &str, severity: u32, r: &Reading, wall_ms: i64) -> hp::HostEvent {
    let mut event = hp::HostEvent {
        time_unix_ms: wall_ms,
        source: SOURCE.into(),
        kind: kind.into(),
        severity,
        ..Default::default()
    };
    let d = &mut event.detail;
    d.insert("avail_bytes".into(), r.avail.to_string());
    d.insert("total_bytes".into(), r.total.to_string());
    d.insert("floor_bytes".into(), r.floor.to_string());
    d.insert("psi_full_avg10".into(), format!("{:.2}", r.psi_full_avg10));
    if let Some(rate) = r.swapin_per_s {
        d.insert("swapin_per_s".into(), format!("{rate:.0}"));
    }
    event
}

fn warn_event(r: &Reading, wall_ms: i64) -> hp::HostEvent {
    let mut event = base_event(KIND_WARN, 2, r, wall_ms);
    event
        .detail
        .insert("low_for_s".into(), (r.low_for_ms / 1000).to_string());
    if r.gaps > 0 {
        event.detail.insert("late_ticks".into(), r.gaps.to_string());
    }
    if let Some((pid, comm, rss)) = top_process(Path::new("/proc")) {
        event.pid = pid;
        event.comm = comm;
        event.detail.insert("top_rss_bytes".into(), rss.to_string());
    }
    event
}

/// The guard's events as a host-event source.
pub struct GuardSource {
    guard: &'static Guard,
    epoch: u64,
    losses: u64,
}

impl GuardSource {
    pub fn new(guard: &'static Guard) -> Self {
        Self {
            guard,
            epoch: wall_ms() as u64,
            losses: 0,
        }
    }
}

impl Source for GuardSource {
    fn name(&self) -> &'static str {
        SOURCE
    }

    fn poll(&mut self) -> Batch {
        let (events, dropped) = self.guard.take_events();
        let mut out = Vec::with_capacity(events.len() + 1);
        if dropped > 0 {
            // Events were lost between the guard and here: a record that says
            // so, never a quiet node.
            self.losses += 1;
            out.push(gap_record(self.epoch, self.losses, REASON_OVERFLOW));
        }
        out.extend(events.into_iter().map(|event| Sourced {
            event,
            epoch: 0,
            seq: 0,
            gap: false,
        }));
        Batch { events: out }
    }

    fn availability(&self) -> Option<Availability> {
        let fact = self.guard.fact(None);
        Some(match fact.state.as_str() {
            "watching" | "warning" => Availability::watching(),
            "starting" => Availability::unknown("the memory guard is starting"),
            "off" => Availability::not_watching("the memory guard is off on this node"),
            _ => Availability::not_watching(fact.reason),
        })
    }
}

static GLOBAL: OnceLock<Guard> = OnceLock::new();

/// Start the agent's one guard, keeping its files in `dir`. A second call
/// answers with the first.
pub fn start_global(dir: PathBuf) -> &'static Guard {
    GLOBAL.get_or_init(|| Guard::start(dir.join("memory-guard"), Scope::proc()))
}

/// The agent's guard, when it has been started.
pub fn global() -> Option<&'static Guard> {
    GLOBAL.get()
}

#[cfg(test)]
mod tests {
    use super::*;

    const TOTAL: u64 = 121_600_000_000;

    fn s(t_s: u64, avail_gb: f64, psi: f64, pswpin: u64) -> Sample {
        Sample {
            t_ms: t_s * 1000,
            avail: (avail_gb * 1e9) as u64,
            total: TOTAL,
            psi_full_avg10: Some(psi),
            pswpin: Some(pswpin),
        }
    }

    /// Feed a run of samples, one a second, and say when one of them warned.
    fn warns(rows: &[(f64, f64, u64)]) -> Option<u64> {
        let mut d = Detector::default();
        for (i, (a, p, w)) in rows.iter().enumerate() {
            if matches!(d.feed(s(i as u64, *a, *p, *w)), Verdict::Warn(_)) {
                return Some(i as u64);
            }
        }
        None
    }

    /// A fixture: `#` lines are notes, then `avail_gb,psi_full_avg10,pswpin`.
    fn csv(text: &str) -> Vec<(f64, f64, u64)> {
        text.lines()
            .filter(|l| !l.starts_with('#'))
            .skip(1)
            .map(|l| {
                let f: Vec<&str> = l.split(',').collect();
                (
                    f[0].parse().unwrap(),
                    f[1].parse().unwrap(),
                    f[2].parse().unwrap(),
                )
            })
            .collect()
    }

    #[test]
    fn the_healthy_fixtures_never_warn() {
        for (name, text) in [
            (
                "6.4 GB free, 7.7 GB swap",
                include_str!("../../tests/guard/healthy_6_4.csv"),
            ),
            (
                "20.9 GB, 8.9 GB swap",
                include_str!("../../tests/guard/healthy_20_9.csv"),
            ),
            (
                "24.5 GB, 8.3 GB swap, IO builds",
                include_str!("../../tests/guard/healthy_24_5.csv"),
            ),
        ] {
            assert_eq!(warns(&csv(text)), None, "{name}");
        }
    }

    #[test]
    fn a_freeze_warns_once_the_memory_has_been_short_for_fifteen_seconds() {
        let at = warns(&csv(include_str!("../../tests/guard/freeze.csv")));
        let at = at.expect("the freeze warns");
        // Memory goes under the 3.2 GB floor at t=40; fifteen seconds later.
        assert!((55..=57).contains(&at), "warned at {at}");
    }

    /// What the stop would do over a fixture, a sample a second.
    fn stops(rows: &[(f64, f64, u64)], loading: bool) -> Vec<(u64, Action)> {
        let mut detector = Detector::default();
        let mut stopper = Stopper::new(StopRules::default());
        let mut done = Vec::new();
        for (i, (a, p, w)) in rows.iter().enumerate() {
            let sample = s(i as u64, *a, *p, *w);
            detector.feed(sample);
            let action = stopper.step(&sample, floor_of(TOTAL), detector.is_warning(), loading);
            if action != Action::None {
                done.push((i as u64, action));
            }
        }
        done
    }

    #[test]
    fn the_healthy_fixtures_are_never_stopped_loading_or_serving() {
        // The three healthy points are real readings held constant; they say
        // the rules do not fire on a node that is well, not where to put them.
        for text in [
            include_str!("../../tests/guard/healthy_6_4.csv"),
            include_str!("../../tests/guard/healthy_20_9.csv"),
            include_str!("../../tests/guard/healthy_24_5.csv"),
        ] {
            for loading in [false, true] {
                assert!(stops(&csv(text), loading).is_empty());
            }
        }
    }

    #[test]
    fn the_freeze_is_stopped_ten_seconds_after_its_warn_and_not_before() {
        let rows = csv(include_str!("../../tests/guard/freeze.csv"));
        // A serving run: the warn at about 55 s, the term ten seconds on.
        let done = stops(&rows, false);
        let (at, action) = done[0];
        assert_eq!(action, Action::Term(guard_stop::TermWhy::WarnHeld));
        assert!((65..=68).contains(&at), "stopped at {at}");
    }

    #[test]
    fn a_normal_large_load_ending_with_six_gb_free_is_never_stopped() {
        // 3 GB a second from 100 GB free down to 6 GB, then flat for a minute
        // (synthetic: the rate is the fast end of what a model load does).
        let rows: Vec<(f64, f64, u64)> = (0..120u64)
            .map(|t| ((100.0 - 3.0 * t as f64).max(6.0), 0.0, 0))
            .collect();
        for loading in [false, true] {
            assert!(stops(&rows, loading).is_empty());
        }
    }

    #[test]
    fn short_memory_with_no_pressure_does_not_warn() {
        let rows: Vec<_> = (0..120).map(|_| (2.0, 0.0, 0u64)).collect();
        assert_eq!(warns(&rows), None);
    }

    #[test]
    fn swap_in_is_a_rate_over_a_window_never_the_size_of_the_swap() {
        // 1,500 pages a second for a while, while short: a warn without PSI.
        let rows: Vec<_> = (0..60).map(|i| (2.0, 0.0, 1500 * i as u64)).collect();
        assert!(warns(&rows).is_some());
        // The same memory with the counter standing still: none.
        let rows: Vec<_> = (0..60).map(|_| (2.0, 0.0, 9_000_000u64)).collect();
        assert_eq!(warns(&rows), None);
        // One burst inside a single second is not a rate over five.
        let mut rows: Vec<_> = (0..60).map(|_| (2.0, 0.0, 1_000u64)).collect();
        for r in rows.iter_mut().skip(30) {
            r.2 = 4_000;
        }
        assert_eq!(
            warns(&rows),
            None,
            "3,000 pages once is 600 a second over 5 s"
        );
    }

    #[test]
    fn a_late_tick_keeps_the_time_counts_the_gap_and_is_never_the_evidence() {
        let mut d = Detector::default();
        for t in 0..10 {
            assert_eq!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Quiet);
        }
        // Nothing for ten seconds, then still short: the ten seconds before
        // count, so it warns as soon as there are samples to say so.
        let mut warned = None;
        for t in 20..30 {
            if let Verdict::Warn(r) = d.feed(s(t, 1.0, 30.0, 0)) {
                warned = Some((t, r));
                break;
            }
        }
        let (t, reading) = warned.expect("memory has been short for more than fifteen seconds");
        assert!(t <= 22, "warned at {t}");
        assert_eq!(reading.gaps, 1);
        // But a gap alone is not enough: three observed low samples are.
        let mut d = Detector::default();
        assert_eq!(d.feed(s(0, 1.0, 30.0, 0)), Verdict::Quiet);
        assert_eq!(d.feed(s(30, 1.0, 30.0, 0)), Verdict::Quiet);
        assert!(matches!(d.feed(s(31, 1.0, 30.0, 0)), Verdict::Warn(_)));
    }

    #[test]
    fn a_late_tick_after_a_healthy_sample_starts_nothing() {
        let mut d = Detector::default();
        for t in 0..10 {
            assert_eq!(d.feed(s(t, 20.0, 30.0, 0)), Verdict::Quiet);
        }
        for t in 40..80 {
            let v = d.feed(s(t, 20.0, 30.0, 0));
            assert_eq!(v, Verdict::Quiet);
        }
    }

    #[test]
    fn no_pressure_reading_is_never_a_warn() {
        let mut d = Detector::default();
        for t in 0..60 {
            let mut sample = s(t, 1.0, 30.0, 0);
            sample.psi_full_avg10 = None;
            assert_eq!(d.feed(sample), Verdict::Quiet);
        }
    }

    #[test]
    fn a_counter_that_goes_backwards_gives_no_rate() {
        let mut d = Detector::default();
        for t in 0..40 {
            let counter = if t < 20 { 5_000_000 } else { 10 };
            assert_eq!(d.feed(s(t, 1.0, 0.0, counter)), Verdict::Quiet);
        }
    }

    fn warned(d: &mut Detector) -> u64 {
        let mut t = 0;
        while !matches!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Warn(_)) {
            t += 1;
            assert!(t < 60);
        }
        t
    }

    #[test]
    fn it_clears_only_above_one_and_a_half_times_the_floor() {
        let mut d = Detector::default();
        let mut t = warned(&mut d);
        // The floor is 3.2 GB; 4.0 is under 4.8, still warning.
        for _ in 0..5 {
            t += 1;
            assert_eq!(d.feed(s(t, 4.0, 0.0, 0)), Verdict::Quiet);
        }
        assert!(d.is_warning());
        t += 1;
        assert!(matches!(
            d.feed(s(t, 5.0, 0.0, 0)),
            Verdict::Clear(_, ClearReason::Recovered)
        ));
        assert!(!d.is_warning());
        let mut again = false;
        for _ in 0..40 {
            t += 1;
            again |= matches!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Warn(_));
        }
        assert!(again);
    }

    #[test]
    fn five_quiet_minutes_end_a_warn_though_memory_stays_low() {
        let mut d = Detector::default();
        let mut t = warned(&mut d);
        let mut cleared = None;
        for _ in 0..400 {
            t += 1;
            if let Verdict::Clear(_, why) = d.feed(s(t, 1.0, 0.0, 0)) {
                cleared = Some(why);
                break;
            }
        }
        assert_eq!(cleared, Some(ClearReason::NoPressure));
        assert!(!d.is_warning());
        // Pressure returns while memory is still low: a new warn.
        let mut again = false;
        for _ in 0..40 {
            t += 1;
            again |= matches!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Warn(_));
        }
        assert!(again);
    }

    #[test]
    fn pressure_that_keeps_coming_keeps_the_warn_open() {
        let mut d = Detector::default();
        let mut t = warned(&mut d);
        for _ in 0..1000 {
            t += 1;
            assert_eq!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Quiet);
        }
        assert!(d.is_warning());
    }

    #[test]
    fn the_floor_is_two_and_a_half_percent_between_three_gib_and_a_tenth() {
        assert_eq!(floor_of(121_600_000_000), 3 * GIB);
        assert_eq!(floor_of(200 * GIB), (200.0 * GIB as f64 * 0.025) as u64);
        // An 8 GB PC: 3 GiB would be over a third of it; a tenth is the cap.
        assert_eq!(floor_of(8_000_000_000), 800_000_000);
        assert_eq!(floor_of(16 * GIB), (16.0 * GIB as f64 * 0.10) as u64);
    }

    #[test]
    fn parsers_read_what_the_kernel_writes() {
        let meminfo = "MemTotal:       118750000 kB\nMemFree:         2000000 kB\nMemAvailable:    6250000 kB\n";
        assert_eq!(
            parse_meminfo(meminfo),
            Some((6_250_000 * 1024, 118_750_000 * 1024))
        );
        assert_eq!(parse_meminfo("MemTotal: 5 kB\n"), None);
        let psi = "some avg10=1.50 avg60=0.40 avg300=0.10 total=1234\nfull avg10=0.25 avg60=0.10 avg300=2.60 total=99\n";
        assert_eq!(parse_psi_full_avg10(psi), Some(0.25));
        assert_eq!(parse_psi_full_avg10("some avg10=1.0\n"), None);
        assert_eq!(parse_pswpin("pgpgin 1\npswpin 42\npswpout 7\n"), Some(42));
        assert_eq!(parse_pswpin("pswpout 7\n"), None);
    }

    fn proc_dir(avail_kb: u64, psi: f64) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("pressure")).unwrap();
        set_proc(dir.path(), avail_kb, psi);
        std::fs::write(dir.path().join("vmstat"), "pswpin 11\n").unwrap();
        dir
    }

    fn set_proc(root: &Path, avail_kb: u64, psi: f64) {
        std::fs::write(
            root.join("meminfo"),
            format!("MemTotal: 10000000 kB\nMemAvailable: {avail_kb} kB\n"),
        )
        .unwrap();
        std::fs::write(
            root.join("pressure/memory"),
            format!(
                "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10={psi:.2} avg60=0.00 avg300=0.00 total=0\n"
            ),
        )
        .unwrap();
    }

    #[test]
    fn a_cgroups_available_memory_counts_what_its_cache_could_give_back() {
        let stat = "anon 400\nfile 300\ninactive_file 200\nactive_file 50\nslab_reclaimable 10\n";
        // limit 1000, charged 800 of which 260 is reclaimable: 460 left.
        assert_eq!(cgroup_available(1000, 800, stat), Some((460, 1000)));
        assert_eq!(cgroup_available(0, 800, stat), None);
        // More reclaimable than charged cannot make more than the limit.
        assert_eq!(cgroup_available(1000, 100, stat), Some((1000, 1000)));
    }

    #[test]
    fn a_file_that_fails_to_read_is_a_miss_and_three_make_the_guard_unsupported() {
        // A directory opens and then fails every read, as the kernel's
        // EOPNOTSUPP does for the pressure file under psi=0.
        let dir = proc_dir(9_000_000, 0.0);
        std::fs::remove_file(dir.path().join("pressure/memory")).unwrap();
        std::fs::create_dir(dir.path().join("pressure/memory")).unwrap();
        let mut reader = Reader::open(&Scope::under(dir.path())).unwrap();
        let (sample, missed) = reader.sample(1);
        assert_eq!(missed, [false, true, false]);
        assert_eq!(sample.unwrap().psi_full_avg10, None);
    }

    #[test]
    fn the_reader_reads_a_directory_shaped_like_proc() {
        let dir = proc_dir(400, 7.5);
        let mut reader = Reader::open(&Scope::under(dir.path())).unwrap();
        let (sample, missed) = reader.sample(5);
        let sample = sample.unwrap();
        assert_eq!(missed, [false; 3]);
        assert_eq!(sample.avail, 400 * 1024);
        assert_eq!(sample.psi_full_avg10, Some(7.5));
        assert_eq!(sample.pswpin, Some(11));
        // A file that stops answering is a miss, and its field is unknown.
        std::fs::write(dir.path().join("pressure/memory"), "garbage").unwrap();
        let (sample, missed) = reader.sample(6);
        assert_eq!(missed, [false, true, false]);
        assert_eq!(sample.unwrap().psi_full_avg10, None);
    }

    #[test]
    fn a_kernel_without_pressure_information_is_unsupported_with_a_reason() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("meminfo"), "MemTotal: 1 kB\n").unwrap();
        let Err(why) = Reader::open(&Scope::under(dir.path())) else {
            panic!("a kernel with no PSI is not watched");
        };
        assert!(why.contains("PSI"), "{why}");
    }

    #[cfg(target_os = "linux")]
    fn quick() -> Timing {
        Timing {
            slow: Duration::from_millis(20),
            fast: Duration::from_millis(20),
            record_every: Duration::from_millis(20),
            rules: Rules {
                warn_for_ms: 300,
                quiet_clear_ms: 60_000,
                ..Default::default()
            },
        }
    }

    fn wait_until(what: &str, mut done: impl FnMut() -> bool) {
        let deadline = Instant::now() + Duration::from_secs(10);
        while !done() {
            assert!(Instant::now() < deadline, "timed out waiting for {what}");
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn the_thread_warns_and_the_writer_reports_it_with_the_record_on_disk() {
        let proc = proc_dir(500_000, 40.0);
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::start_with(dir.path().join("g"), Scope::under(proc.path()), quick());
        wait_until("a warning state", || guard.fact(None).state == "warning");
        let mut events = Vec::new();
        wait_until("the warn event", || {
            events.extend(guard.take_events().0);
            !events.is_empty()
        });
        assert_eq!(events[0].kind, KIND_WARN);
        let record = events[0].detail.get("record").cloned().unwrap();
        assert!(dir.path().join("g/records").join(record).exists());
        // Taken: the pending copy is gone.
        assert!(!dir.path().join("g").join(PENDING_FILE).exists());
        // Memory recovers: it says so and the state goes back.
        set_proc(proc.path(), 9_000_000, 0.0);
        wait_until("the guard to be watching again", || {
            guard.fact(None).state == "watching"
        });
        let mut clears = Vec::new();
        wait_until("the clear event", || {
            clears.extend(guard.take_events().0);
            !clears.is_empty()
        });
        assert_eq!(clears[0].kind, KIND_CLEAR);
        assert_eq!(clears[0].detail["reason"], "recovered");
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn in_warn_mode_the_warn_event_says_what_stop_would_have_done() {
        let proc = proc_dir(9_000_000, 0.0);
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::start_with(dir.path().join("g"), Scope::under(proc.path()), quick());
        wait_until("watching", || guard.fact(None).state == "watching");
        // The writer looks every few seconds; this node has no runtime socket,
        // so what stop would have done is "nothing, and why".
        wait_until("the writer's look", || {
            !guard.shared.stop.would.lock().unwrap().is_empty()
        });
        set_proc(proc.path(), 500_000, 40.0);
        let mut events = Vec::new();
        wait_until("the warn event", || {
            events.extend(guard.take_events().0);
            !events.is_empty()
        });
        assert_eq!(events[0].detail["would_stop"], "none");
        assert_eq!(events[0].detail["would_stop_why"], "no_runtime_socket");
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn the_thread_goes_on_when_the_writer_is_stuck() {
        // The writer is the thing a frozen disk stops. Without one, the guard
        // thread still ticks, decides and hands over; it never waits for it.
        let proc = proc_dir(500_000, 40.0);
        let dir = tempfile::tempdir().unwrap();
        let shared = Arc::new(shared_for_test(dir.path(), 8, 2, quick()));
        let theirs = Arc::clone(&shared);
        let scope = Scope::under(proc.path());
        std::thread::spawn(move || hot(theirs, scope));
        wait_until("the verdict", || {
            shared.state.load(Ordering::Acquire) == WARNING
        });
        // The tiny sample ring is full and nothing drains it: the guard drops
        // and counts, and keeps ticking.
        wait_until("a full ring", || {
            shared.samples.dropped.load(Ordering::Relaxed) > 0
        });
        let before = shared.samples.dropped.load(Ordering::Relaxed);
        std::thread::sleep(Duration::from_millis(300));
        assert!(shared.samples.dropped.load(Ordering::Relaxed) > before);
        assert_eq!(shared.verdicts.pop().map(|r| r[0]), Some(KIND_V_WARN));
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn a_file_that_stops_answering_makes_the_guard_unsupported_and_it_recovers() {
        let proc = proc_dir(9_000_000, 0.0);
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::start_with(dir.path().join("g"), Scope::under(proc.path()), quick());
        wait_until("watching", || guard.fact(None).state == "watching");
        std::fs::write(proc.path().join("pressure/memory"), "x").unwrap();
        wait_until("unsupported", || guard.fact(None).state == "unsupported");
        let fact = guard.fact(None);
        assert!(fact.reason.contains("pressure"), "{}", fact.reason);
        set_proc(proc.path(), 9_000_000, 0.0);
        wait_until("watching again", || guard.fact(None).state == "watching");
    }

    #[test]
    fn the_rings_hand_over_records_and_drop_the_newest_when_full() {
        let ring = Ring::new(4);
        for t in 0..6u64 {
            ring.push(&sample_record(&s(t, 5.0, 0.0, 0)));
        }
        assert_eq!(ring.dropped.load(Ordering::Relaxed), 2);
        let first = sample_of(&ring.pop().unwrap());
        assert_eq!(first.t_ms, 0);
        assert_eq!(first.psi_full_avg10, Some(0.0));
        let mut n = 1;
        while ring.pop().is_some() {
            n += 1;
        }
        assert_eq!(n, 4);
        // Records round-trip, with what was unknown still unknown.
        let mut unknown = s(1, 5.0, 0.0, 0);
        unknown.psi_full_avg10 = None;
        unknown.pswpin = None;
        assert_eq!(sample_of(&sample_record(&unknown)), unknown);
        let r = Reading {
            avail: 1,
            total: 2,
            floor: 3,
            psi_full_avg10: 4.5,
            swapin_per_s: None,
            low_for_ms: 6,
            gaps: 7,
        };
        assert_eq!(reading_of(&verdict_record(KIND_V_WARN, 1, 99, &r)), r);
    }

    #[test]
    fn the_mode_is_kept_in_a_file_written_only_when_it_changes() {
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::start(dir.path().join("g"), Scope::under(&dir.path().join("none")));
        assert_eq!(guard.mode(), Mode::Warn);
        // The default asked for: nothing is written.
        assert_eq!(guard.set_mode("warn"), Ok(Mode::Warn));
        assert!(!dir.path().join("g/mode").exists());
        assert_eq!(guard.set_mode("off"), Ok(Mode::Off));
        let written = std::fs::metadata(dir.path().join("g/mode"))
            .unwrap()
            .modified()
            .unwrap();
        assert_eq!(stored_mode(&dir.path().join("g")).0, Mode::Off);
        std::thread::sleep(Duration::from_millis(20));
        assert_eq!(guard.set_mode("off"), Ok(Mode::Off));
        assert_eq!(
            std::fs::metadata(dir.path().join("g/mode"))
                .unwrap()
                .modified()
                .unwrap(),
            written
        );
        assert!(guard.set_mode("freeze").is_err());
        assert!(guard.set_mode("").is_err());
        assert_eq!(guard.mode(), Mode::Off);
        // No temp file is left behind.
        let left: Vec<_> = std::fs::read_dir(dir.path().join("g"))
            .unwrap()
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(left.is_empty());
    }

    #[test]
    fn a_corrupt_or_linked_mode_file_reads_as_warn_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("mode"), "").unwrap();
        let (mode, note) = stored_mode(dir.path());
        assert_eq!(mode, Mode::Warn);
        assert!(note.unwrap().contains("warn is assumed"));
        std::fs::write(dir.path().join("mode"), "freeze\n").unwrap();
        assert!(stored_mode(dir.path()).1.is_some());
        // `stop` is a mode now, and is kept like the others.
        std::fs::write(dir.path().join("mode"), "stop\n").unwrap();
        assert_eq!(stored_mode(dir.path()), (Mode::Stop, None));
        std::fs::remove_file(dir.path().join("mode")).unwrap();
        let target = dir.path().join("elsewhere");
        std::fs::write(&target, "off").unwrap();
        std::os::unix::fs::symlink(&target, dir.path().join("mode")).unwrap();
        let (mode, note) = stored_mode(dir.path());
        assert_eq!((mode, note.is_some()), (Mode::Warn, true));
        // Setting the mode replaces the link, never writes through it.
        let guard = Guard::start(
            dir.path().to_path_buf(),
            Scope::under(&dir.path().join("n")),
        );
        guard.set_mode("off").unwrap();
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "off");
        assert!(!std::fs::symlink_metadata(dir.path().join("mode"))
            .unwrap()
            .file_type()
            .is_symlink());
        // And the fact says what was wrong with the file until it is written.
        std::fs::write(dir.path().join("mode"), "").unwrap();
        let guard = Guard::start(
            dir.path().to_path_buf(),
            Scope::under(&dir.path().join("n")),
        );
        assert!(guard.fact(None).reason.contains("warn is assumed"));
    }

    #[test]
    fn the_record_is_written_at_the_warn_then_appended_and_the_oldest_files_go() {
        let dir = tempfile::tempdir().unwrap();
        let mut rec = Recorder::new(dir.path().to_path_buf());
        for t in 0..1000u64 {
            rec.push(s(t, 5.0, 0.0, 0));
        }
        assert!(rec.before.len() <= (RECORD_SPAN_MS / RECORD_EVERY_MS) as usize);
        let name = rec.warned(1_000_000).unwrap();
        // The rows before the warn are on disk already.
        let at_warn = std::fs::read_to_string(dir.path().join(&name)).unwrap();
        assert!(at_warn.starts_with("t_ms,"));
        assert_eq!(at_warn.lines().count(), 1 + 150);
        // Rows after it are appended once they are flushed.
        rec.push(s(1001, 5.0, 0.0, 0));
        rec.active.as_mut().unwrap().last_flush = Instant::now() - Duration::from_secs(10);
        rec.tick(1_001_000);
        let later = std::fs::read_to_string(dir.path().join(&name)).unwrap();
        assert_eq!(later.lines().count(), 1 + 150 + 1);
        rec.tick(1_000_000 + RECORD_SPAN_MS);
        assert!(rec.active.is_none());
        for n in 1..=(RECORDS_KEPT as u64 + 3) {
            rec.push(s(2000 + n, 5.0, 0.0, 0));
            rec.warned(0).unwrap();
            rec.active = None;
        }
        let files = std::fs::read_dir(dir.path()).unwrap().count();
        assert_eq!(files, RECORDS_KEPT);
        // Pruned by sequence: the newest is the highest number, whatever the
        // clock said, and a restart goes on from it.
        let last = RECORDS_KEPT as u64 + 3 + 1;
        assert!(dir.path().join(format!("warn-{last:06}.csv")).exists());
        assert!(!dir.path().join("warn-000001.csv").exists());
        let again = Recorder::new(dir.path().to_path_buf());
        assert_eq!(again.next_seq, last + 1);
    }

    #[test]
    fn a_warn_not_handed_over_before_a_reset_is_reported_when_the_agent_is_back() {
        let dir = tempfile::tempdir().unwrap();
        let mut event = warn_event(
            &Reading {
                avail: 1,
                total: 2,
                floor: 3,
                psi_full_avg10: 31.2,
                swapin_per_s: Some(4200.0),
                low_for_ms: 16_000,
                gaps: 0,
            },
            1_700_000_000_000,
        );
        event.pid = 0;
        write_atomic(dir.path(), PENDING_FILE, event_json(&event).as_bytes()).unwrap();
        let guard = Guard::start(
            dir.path().to_path_buf(),
            Scope::under(&dir.path().join("n")),
        );
        let mut got = Vec::new();
        wait_until("the saved warn", || {
            got.extend(guard.take_events().0);
            !got.is_empty()
        });
        assert_eq!(got[0].kind, KIND_WARN);
        assert_eq!(got[0].time_unix_ms, 1_700_000_000_000);
        assert_eq!(got[0].detail["reported_after_restart"], "true");
        assert_eq!(got[0].detail["psi_full_avg10"], "31.20");
        assert!(!dir.path().join(PENDING_FILE).exists());
    }

    fn shared_for_test(dir: &Path, samples: usize, verdicts: usize, timing: Timing) -> Shared {
        Shared {
            stop: StopShared::default(),
            mode: AtomicU8::new(Mode::Warn as u8),
            mode_note: Mutex::new(None),
            state: AtomicU8::new(WATCHING),
            fault: AtomicU8::new(0),
            locked: AtomicBool::new(false),
            heartbeat_s: AtomicU64::new(0),
            writer_beat_s: AtomicU64::new((wall_ms() / 1000) as u64),
            writer_failed: AtomicBool::new(false),
            more_warns: AtomicU64::new(0),
            last_warn_ms: AtomicU64::new(0),
            unsupported: OnceLock::new(),
            samples: Ring::new(samples),
            verdicts: Ring::new(verdicts),
            outbox: Mutex::new(Outbox {
                queue: VecDeque::new(),
                dropped: 0,
                dropped_total: 0,
            }),
            dir: dir.to_path_buf(),
            timing,
        }
    }

    fn reading_with(avail: u64) -> Reading {
        Reading {
            avail,
            total: 100,
            floor: 30,
            psi_full_avg10: 9.0,
            swapin_per_s: None,
            low_for_ms: 20_000,
            gaps: 0,
        }
    }

    fn events_of(shared: &Shared) -> Vec<hp::HostEvent> {
        shared
            .outbox
            .lock()
            .unwrap()
            .queue
            .iter()
            .cloned()
            .collect()
    }

    #[test]
    fn one_warn_is_an_event_each_half_hour_by_the_guards_own_clock_and_the_rest_are_counted() {
        let dir = tempfile::tempdir().unwrap();
        let shared = shared_for_test(dir.path(), 4, 4, Timing::default());
        let mut recorder = Recorder::new(dir.path().join("records"));
        let mut reported = Reported::default();
        let r = reading_with(20);
        let warn = |t_ms: u64, wall: i64| verdict_record(KIND_V_WARN, t_ms, wall, &r);
        let clear = |t_ms: u64, wall: i64| verdict_record(KIND_V_CLEAR_RECOVERED, t_ms, wall, &r);
        let t0 = 1_700_000_000_000i64;
        handle_verdict(&shared, &mut recorder, &mut reported, &warn(1_000, t0), 0);
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &clear(2_000, t0 + 10),
            0,
        );
        // Ten minutes later, and the wall clock stepped back an hour.
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &warn(601_000, t0 - 3_600_000),
            0,
        );
        // The page can say "1 more since", and when.
        assert_eq!(shared.more_warns.load(Ordering::Relaxed), 1);
        assert_eq!(
            shared.last_warn_ms.load(Ordering::Relaxed),
            (t0 - 3_600_000) as u64
        );
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &clear(602_000, t0),
            0,
        );
        // Half an hour after the first, by the guard's clock: an event again,
        // with what was counted.
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &warn(1_000 + WARN_EVENT_EVERY_MS as u64, t0 - 3_000_000),
            0,
        );
        let kinds: Vec<_> = events_of(&shared)
            .iter()
            .map(|e| (e.kind.clone(), e.detail.get("suppressed_warns").cloned()))
            .collect();
        assert_eq!(
            kinds,
            vec![
                (KIND_WARN.to_string(), None),
                (KIND_CLEAR.to_string(), None),
                (KIND_WARN.to_string(), Some("1".to_string())),
            ]
        );
        assert_eq!(shared.more_warns.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn every_warn_leaves_its_series_even_when_it_sends_no_event() {
        let dir = tempfile::tempdir().unwrap();
        let shared = shared_for_test(dir.path(), 4, 4, Timing::default());
        let mut recorder = Recorder::new(dir.path().join("records"));
        let mut reported = Reported::default();
        let r = reading_with(20);
        for n in 0..3u64 {
            recorder.active = None;
            handle_verdict(
                &shared,
                &mut recorder,
                &mut reported,
                &verdict_record(KIND_V_WARN, 1_000 + n * 600_000, 0, &r),
                0,
            );
        }
        assert_eq!(events_of(&shared).len(), 1);
        let files = record_seqs(&dir.path().join("records"));
        assert_eq!(files.len(), 3, "{files:?}");
    }

    #[test]
    fn a_clearly_worse_shortage_is_an_event_at_once() {
        let dir = tempfile::tempdir().unwrap();
        let shared = shared_for_test(dir.path(), 4, 4, Timing::default());
        let mut recorder = Recorder::new(dir.path().join("records"));
        let mut reported = Reported::default();
        let warn =
            |t_ms: u64, avail: u64| verdict_record(KIND_V_WARN, t_ms, 0, &reading_with(avail));
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &warn(1_000, 2_000_000_000),
            0,
        );
        // The same size again, ten minutes on: counted.
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &warn(601_000, 1_950_000_000),
            0,
        );
        assert_eq!(events_of(&shared).len(), 1);
        // Clearly less memory: reported, and says what it is worse than.
        handle_verdict(
            &shared,
            &mut recorder,
            &mut reported,
            &warn(1_201_000, 500_000_000),
            0,
        );
        let events = events_of(&shared);
        assert_eq!(events.len(), 2);
        assert_eq!(
            events[1]
                .detail
                .get("worse_than_reported_bytes")
                .map(String::as_str),
            Some("2000000000")
        );
        assert_eq!(
            events[1].detail.get("suppressed_warns").map(String::as_str),
            Some("1")
        );
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn a_warn_is_not_the_verdict_that_is_lost_when_the_ring_is_nearly_full() {
        // The reserve is what makes that so: a clear gives way first.
        const { assert!(VERDICT_RESERVE >= 4 && VERDICT_RESERVE < VERDICT_RING) };
        let dir = tempfile::tempdir().unwrap();
        let proc = proc_dir(500_000, 40.0);
        let shared = Arc::new(shared_for_test(dir.path(), 8, VERDICT_RING, quick()));
        for _ in 0..VERDICT_RING - VERDICT_RESERVE {
            shared.verdicts.push(&[KIND_V_CLEAR_QUIET; WORDS]);
        }
        let theirs = Arc::clone(&shared);
        let scope = Scope::under(proc.path());
        std::thread::spawn(move || hot(theirs, scope));
        wait_until("the warn", || {
            shared.state.load(Ordering::Acquire) == WARNING
        });
        let mut kinds = Vec::new();
        while let Some(r) = shared.verdicts.pop() {
            kinds.push(r[0]);
        }
        assert_eq!(kinds.last(), Some(&KIND_V_WARN), "{kinds:?}");
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn a_writer_that_never_ran_or_stopped_is_a_guard_that_cannot_deliver() {
        let dir = tempfile::tempdir().unwrap();
        let proc = proc_dir(9_000_000, 0.0);
        let guard = Guard::start_with(dir.path().join("g"), Scope::under(proc.path()), quick());
        wait_until("watching", || guard.fact(None).state == "watching");
        // The writer's beat is old: its thread is dead or stuck.
        guard
            .shared
            .writer_beat_s
            .store((wall_ms() / 1000) as u64 - 60, Ordering::Relaxed);
        let fact = guard.fact(None);
        assert_eq!(fact.state, "stalled");
        assert!(
            fact.reason.starts_with("events cannot be delivered"),
            "{}",
            fact.reason
        );
        guard.shared.writer_failed.store(true, Ordering::Release);
        assert!(guard.fact(None).reason.contains("did not start"));
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn the_fact_carries_what_was_dropped_and_what_was_counted() {
        let dir = tempfile::tempdir().unwrap();
        let proc = proc_dir(9_000_000, 0.0);
        let guard = Guard::start_with(dir.path().join("g"), Scope::under(proc.path()), quick());
        wait_until("watching", || guard.fact(None).state == "watching");
        guard.shared.samples.dropped.store(3, Ordering::Relaxed);
        guard.shared.verdicts.dropped.store(2, Ordering::Relaxed);
        guard.shared.outbox.lock().unwrap().dropped_total = 5;
        guard.shared.more_warns.store(4, Ordering::Relaxed);
        guard
            .shared
            .last_warn_ms
            .store(1_700_000_000_000, Ordering::Relaxed);
        let fact = guard.fact(None);
        assert_eq!(
            (
                fact.dropped_samples,
                fact.dropped_verdicts,
                fact.dropped_events
            ),
            (3, 2, 5)
        );
        assert_eq!(
            (fact.more_warns, fact.last_warn_unix_ms),
            (4, 1_700_000_000_000)
        );
    }

    #[test]
    fn the_memlock_soft_limit_is_raised_only_within_the_hard_limit() {
        let mut before = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        unsafe { libc::getrlimit(libc::RLIMIT_MEMLOCK, &mut before) };
        raise_memlock_soft();
        let mut after = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        unsafe { libc::getrlimit(libc::RLIMIT_MEMLOCK, &mut after) };
        assert_eq!(
            after.rlim_max, before.rlim_max,
            "the hard limit is never touched"
        );
        assert!(after.rlim_cur >= before.rlim_cur, "nothing is lowered");
        assert!(
            after.rlim_cur >= (MEMLOCK_NEEDED as libc::rlim_t).min(after.rlim_max),
            "{} of {}",
            after.rlim_cur,
            after.rlim_max
        );
    }

    #[test]
    fn the_outbox_is_a_fixed_ring_that_counts_what_it_dropped_and_says_so() {
        let mut outbox = Outbox {
            queue: VecDeque::new(),
            dropped: 0,
            dropped_total: 0,
        };
        for i in 0..(OUTBOX_CAPACITY as i64 + 5) {
            outbox.push(hp::HostEvent {
                time_unix_ms: i,
                ..Default::default()
            });
        }
        assert_eq!(outbox.queue.len(), OUTBOX_CAPACITY);
        assert_eq!(outbox.dropped, 5);
        assert_eq!(outbox.queue[0].time_unix_ms, 5);
    }

    #[test]
    fn the_csv_leaves_an_unread_value_empty() {
        let mut sample = s(1, 5.0, 0.0, 3);
        sample.psi_full_avg10 = None;
        let text = csv_of([sample].into_iter());
        assert!(
            text.ends_with("1000,5000000000,121600000000,,3\n"),
            "{text}"
        );
    }

    // ---- one container is asked and one is killed -------------------------------

    fn run_candidate(id: char) -> Candidate {
        Candidate {
            id: id.to_string().repeat(64),
            name: format!("run-{id}"),
            deployment: format!("dep-{id}"),
            rank: "0".into(),
            generation: "1".into(),
            created_s: 1,
            age_s: 1,
            cgroup: format!("/c/{id}"),
            pid: 0,
            loading: false,
            held: GIB,
            growth: GIB,
            explained: GIB,
            gpu_known: true,
        }
    }

    struct Pair {
        dir: tempfile::TempDir,
        listener: std::os::unix::net::UnixListener,
        shared: Shared,
        stopper: Stopper,
        pinned_gen: u64,
    }

    impl Pair {
        fn new() -> Pair {
            let dir = tempfile::tempdir().unwrap();
            let listener = std::os::unix::net::UnixListener::bind(dir.path().join("s")).unwrap();
            let shared = shared_for_test(dir.path(), 64, 64, Timing::default());
            Pair {
                dir,
                listener,
                shared,
                stopper: Stopper::new(StopRules::default()),
                pinned_gen: 0,
            }
        }

        /// The writer arms `id` as the next target, and the runtime accepts
        /// the connection it opened for it.
        fn arm(&self, id: char, generation: u64) -> std::os::unix::net::UnixStream {
            let armed = Armed::arm(
                &self.dir.path().join("s"),
                generation,
                run_candidate(id),
                self.dir.path(),
                self.dir.path(),
            )
            .unwrap();
            *self.shared.stop.armed.lock().unwrap() = Some(armed);
            let (stream, _) = self.listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_millis(150)))
                .unwrap();
            stream
        }

        fn feed(&mut self, t_ms: u64, avail: u64, psi: f64) {
            feed_parts(
                &self.shared,
                &mut self.stopper,
                &mut self.pinned_gen,
                t_ms,
                avail,
                psi,
            );
        }

        fn records(&self) -> Vec<Record> {
            let mut out = Vec::new();
            while let Some(r) = self.shared.verdicts.pop() {
                out.push(r);
            }
            out
        }
    }

    fn feed_parts(
        shared: &Shared,
        stopper: &mut Stopper,
        pinned_gen: &mut u64,
        t_ms: u64,
        avail: u64,
        psi: f64,
    ) {
        let sample = Sample {
            t_ms,
            avail,
            total: 128 * GIB,
            psi_full_avg10: Some(psi),
            pswpin: None,
        };
        stop_step(shared, stopper, &sample, true, t_ms, pinned_gen);
    }

    fn heard(stream: &mut std::os::unix::net::UnixStream) -> String {
        let mut buf = [0u8; 512];
        match std::io::Read::read(stream, &mut buf) {
            Ok(n) => String::from_utf8_lossy(&buf[..n]).into_owned(),
            Err(_) => String::new(),
        }
    }

    /// A is asked at 10 s; a moment later the writer has armed B in its place;
    /// then `after` happens. Returns what A's and B's runtime connections got.
    fn episode(after: impl Fn(&mut Pair, u64)) -> (Pair, String, String) {
        let mut p = Pair::new();
        let mut a = p.arm('a', 1);
        let mut b_stream = None;
        let free = 2.0 * GIB as f64;
        for i in 0..400u64 {
            let t = i * 200;
            if t < 12_000 {
                p.feed(t, free as u64, 8.0);
            } else {
                if b_stream.is_none() {
                    b_stream = Some(p.arm('b', 2));
                }
                after(&mut p, t);
            }
        }
        let a_heard = heard(&mut a);
        let mut b = b_stream.unwrap();
        let b_heard = heard(&mut b);
        (p, a_heard, b_heard)
    }

    #[test]
    fn a_kill_goes_to_the_container_that_was_asked_for_every_reason_and_never_to_the_next() {
        let a_id = "a".repeat(64);
        type After = Box<dyn Fn(&mut Pair, u64)>;
        let cases: [(&str, After, u64); 4] = [
            (
                "under half a GiB",
                Box::new(|p, t| p.feed(t, GIB / 4, 8.0)),
                1,
            ),
            (
                "stalled on memory",
                Box::new(|p, t| p.feed(t, 2 * GIB, 70.0)),
                2,
            ),
            (
                "did not exit in time",
                Box::new(|p, t| p.feed(t, 2 * GIB, 8.0)),
                3,
            ),
            (
                "still falling",
                Box::new(|p, t| {
                    // 0.4 GiB a second from 12 s on.
                    let fallen = (t - 12_000) * (GIB / 1000) * 4 / 10;
                    p.feed(t, (2 * GIB).saturating_sub(fallen), 8.0)
                }),
                4,
            ),
        ];
        for (name, after, code) in cases {
            let (p, a_heard, b_heard) = episode(after);
            assert!(
                a_heard.contains(&format!("/containers/{a_id}/kill?signal=SIGKILL")),
                "{name}: the asked one was not killed: {a_heard:?}"
            );
            assert_eq!(b_heard, "", "{name}: the one armed since was written to");
            let records = p.records();
            let kill = records.iter().find(|r| r[7] == 2).expect(name);
            assert_eq!((kill[8], kill[10], kill[11]), (code, 0, 1), "{name}");
        }
    }

    #[test]
    fn a_shortage_that_ends_after_sigterm_kills_nothing_and_touches_no_other_run() {
        // A exits at once, memory is back, and a later shortage that is
        // someone else's finds B armed: the stop it leads to is its own
        // episode, after the cooldown, and never a kill of B for A's.
        let (p, a_heard, b_heard) = episode(|p, t| p.feed(t, 40 * GIB, 0.0));
        assert_eq!(a_heard, "");
        assert_eq!(b_heard, "");
        let records = p.records();
        assert_eq!(
            records.iter().filter(|r| r[7] == 1).count(),
            1,
            "one SIGTERM, to A"
        );
        assert!(records.iter().all(|r| r[7] != 2), "no SIGKILL at all");
    }

    #[test]
    fn a_container_that_is_gone_is_not_killed_and_nothing_else_is() {
        let (p, a_heard, b_heard) = episode(|p, t| {
            p.shared.stop.gone.store(1, Ordering::Release);
            p.feed(t, GIB / 4, 90.0);
        });
        assert_eq!(a_heard, "");
        assert_eq!(b_heard, "");
        assert!(p.records().iter().all(|r| r[7] != 2));
    }

    #[test]
    fn a_kill_that_finds_the_pinned_target_locked_is_sent_at_the_next_sample() {
        let mut p = Pair::new();
        let mut a = p.arm('a', 1);
        // The term goes at 10 s and the kill is due 20 s later, at 30 s.
        for i in 0..145u64 {
            p.feed(i * 200, 2 * GIB, 8.0);
        }
        assert_ne!(p.pinned_gen, 0, "A was asked");
        {
            // The writer holds the pinned target (refreshing it) as the kill
            // falls due, and for a while after: nothing is sent, and it is
            // decided again at each sample rather than given up.
            let _writer_has_it = p.shared.stop.pinned.lock().unwrap();
            for i in 145..160u64 {
                feed_parts(
                    &p.shared,
                    &mut p.stopper,
                    &mut p.pinned_gen,
                    i * 200,
                    2 * GIB,
                    8.0,
                );
            }
            assert_eq!(heard(&mut a), "");
        }
        p.feed(160 * 200, 2 * GIB, 8.0);
        assert!(heard(&mut a).contains("SIGKILL"));
        let records = p.records();
        assert_eq!(records.iter().filter(|r| r[7] == 2).count(), 1, "sent once");
    }
}
