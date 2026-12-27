//! The memory guard: say so before a node that shares one pool of memory
//! between the CPU and the GPU freezes.
//!
//! On a unified-memory machine a run that outgrows the node does not fail, it
//! freezes everything: the page cache is gone, the swap is thrashing, and no
//! process (nor this agent's gRPC thread, nor sshd) gets to run. The kernel's
//! OOM killer acts too late or never. So a thread of this agent watches, and
//! says what it sees while it can still be heard.
//!
//! What it watches, and why it is a thread of its own rather than a task:
//!
//! * `MemAvailable`, PSI `full avg10` and the swap-in rate, read with `pread`
//!   from files kept open into buffers that are allocated once. A tick
//!   allocates nothing, so a node with no memory left does not stop it.
//! * It is a std thread, not a tokio task: the runtime's workers may be the
//!   very things that are stuck. Only its own buffers are locked in memory
//!   (`mlock`), never the whole process; `locked` says whether that worked.
//!
//! What it decides is [`Detector::feed`], a pure function of samples. The
//! signal is sustained and combined, never one reading: swap that is merely
//! large, a low `MemFree` that the page cache explains, or an IO stall from
//! unrelated builds do not warn. A tick that was missed, or a reading that
//! could not be made, is unknown and never a trigger.
//!
//! The mode (`off`, `warn`) is the node's own: it is kept in a file in the
//! agent's directory, so a node whose control plane is gone keeps it.

use std::collections::VecDeque;
use std::fs::File;
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use crate::proto::MemoryGuard as GuardFact;
use spark_pulse_helper::proto as hp;

use super::host_events::{Availability, Batch, Source, Sourced};

const GIB: u64 = 1024 * 1024 * 1024;

/// The name its events carry.
pub const SOURCE: &str = "guard";
pub const KIND_WARN: &str = "mem.guard_warn";
pub const KIND_CLEAR: &str = "mem.guard_clear";

/// A warn needs the available memory under the floor for this long.
pub const WARN_FOR_MS: u64 = 15_000;
/// The floor is the larger of this and [`WARN_FRACTION`] of the node.
pub const WARN_FLOOR_BYTES: u64 = 3 * GIB;
pub const WARN_FRACTION: f64 = 0.025;
/// Pressure: tasks were all stalled on memory this share of the last 10 s ...
pub const WARN_PSI_FULL_AVG10: f64 = 5.0;
/// ... or this many pages a second were read back in from swap.
pub const WARN_SWAPIN_PER_S: f64 = 1000.0;
/// It ends when the available memory is above this many times the floor.
pub const RELEASE_FACTOR: u64 = 2;
/// A gap between two samples this long is a missed tick: unknown.
pub const MAX_GAP_MS: u64 = 3_000;
/// Samples are taken this often, and this often once memory is getting short.
pub const SLOW_TICK: Duration = Duration::from_secs(1);
pub const FAST_TICK: Duration = Duration::from_millis(200);
pub const FAST_BELOW_BYTES: u64 = 8 * GIB;

/// How much of the series around a warn is kept: this long before and after.
pub const RECORD_SPAN_MS: u64 = 150_000;
/// One row a second at most, so the record is bounded whatever the tick.
const RECORD_EVERY_MS: u64 = 1_000;
const RECORD_ROWS: usize = (2 * RECORD_SPAN_MS / RECORD_EVERY_MS) as usize + 8;
/// Records kept on disk: the newest ones.
pub const RECORDS_KEPT: usize = 10;

/// What the guard is told to do.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum Mode {
    Off = 0,
    Warn = 1,
}

impl Mode {
    pub fn parse(word: &str) -> Option<Mode> {
        match word.trim() {
            "off" => Some(Mode::Off),
            "warn" => Some(Mode::Warn),
            _ => None,
        }
    }
    pub fn word(self) -> &'static str {
        match self {
            Mode::Off => "off",
            Mode::Warn => "warn",
        }
    }
    fn from_u8(n: u8) -> Mode {
        if n == Mode::Off as u8 {
            Mode::Off
        } else {
            Mode::Warn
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
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Verdict {
    Quiet,
    Warn(Reading),
    Clear(Reading),
}

/// The floor under which memory is short for a node of `total` bytes.
pub fn floor_of(total: u64) -> u64 {
    WARN_FLOOR_BYTES.max((total as f64 * WARN_FRACTION) as u64)
}

/// The decision, sample by sample. Holds no clock and reads no file.
#[derive(Debug, Default)]
pub struct Detector {
    prev: Option<Sample>,
    low_since: Option<u64>,
    warned: bool,
}

impl Detector {
    pub fn is_warning(&self) -> bool {
        self.warned
    }

    /// Forget what was seen, after the guard was off.
    pub fn reset(&mut self) {
        *self = Detector::default();
    }

    pub fn feed(&mut self, s: Sample) -> Verdict {
        let prev = self.prev.replace(s);
        let gap = match prev {
            Some(p) => s.t_ms < p.t_ms || s.t_ms - p.t_ms > MAX_GAP_MS,
            None => true,
        };
        // A missed tick or no pressure reading is unknown: it does not count
        // toward a warn, and it does not end one.
        let Some(psi) = s.psi_full_avg10 else {
            self.low_since = None;
            return Verdict::Quiet;
        };
        let swapin = match (prev, s.pswpin) {
            (Some(p), Some(now)) if !gap => match p.pswpin {
                // A counter that went backwards is no rate for this interval.
                Some(before) if now >= before && s.t_ms > p.t_ms => {
                    Some((now - before) as f64 * 1000.0 / (s.t_ms - p.t_ms) as f64)
                }
                _ => None,
            },
            _ => None,
        };
        if gap {
            self.low_since = None;
            return Verdict::Quiet;
        }
        let floor = floor_of(s.total);
        let limit = if self.warned {
            floor * RELEASE_FACTOR
        } else {
            floor
        };
        let low = s.avail < limit;
        let reading = |low_for_ms| Reading {
            avail: s.avail,
            total: s.total,
            floor,
            psi_full_avg10: psi,
            swapin_per_s: swapin,
            low_for_ms,
        };
        if !low {
            self.low_since = None;
            if self.warned {
                self.warned = false;
                return Verdict::Clear(reading(0));
            }
            return Verdict::Quiet;
        }
        let since = *self.low_since.get_or_insert(s.t_ms);
        let low_for = s.t_ms - since;
        if self.warned {
            return Verdict::Quiet;
        }
        let pressed = psi >= WARN_PSI_FULL_AVG10 || swapin.is_some_and(|r| r >= WARN_SWAPIN_PER_S);
        if low_for >= WARN_FOR_MS && pressed {
            self.warned = true;
            return Verdict::Warn(reading(low_for));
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
        }
    }
}

/// Open files and the buffers they are read into, allocated once.
struct Reader {
    meminfo: File,
    pressure: Option<File>,
    vmstat: Option<File>,
    mem_buf: Box<[u8; 8192]>,
    psi_buf: Box<[u8; 512]>,
    vm_buf: Box<[u8; 16384]>,
}

fn read_into<'a>(file: &File, buf: &'a mut [u8]) -> Option<&'a str> {
    let n = file.read_at(buf, 0).ok()?;
    std::str::from_utf8(&buf[..n]).ok()
}

impl Reader {
    fn open(scope: &Scope) -> Result<Self, String> {
        let meminfo = File::open(&scope.meminfo)
            .map_err(|e| format!("{} cannot be read: {e}", scope.meminfo.display()))?;
        let pressure = File::open(&scope.pressure).map_err(|_| {
            "this kernel has no memory pressure information (PSI); \
             the guard does not watch on available memory alone"
                .to_string()
        })?;
        Ok(Self {
            meminfo,
            pressure: Some(pressure),
            vmstat: File::open(&scope.vmstat).ok(),
            mem_buf: Box::new([0; 8192]),
            psi_buf: Box::new([0; 512]),
            vm_buf: Box::new([0; 16384]),
        })
    }

    /// Lock the buffers into memory; whether it worked.
    fn lock(&self) -> bool {
        let mut ok = true;
        for (p, n) in [
            (self.mem_buf.as_ptr(), self.mem_buf.len()),
            (self.psi_buf.as_ptr(), self.psi_buf.len()),
            (self.vm_buf.as_ptr(), self.vm_buf.len()),
        ] {
            // SAFETY: a valid allocation of n bytes that outlives the call.
            ok &= unsafe { libc::mlock(p.cast(), n) } == 0;
        }
        ok
    }

    fn sample(&mut self, t_ms: u64) -> Option<Sample> {
        let (avail, total) = parse_meminfo(read_into(&self.meminfo, &mut *self.mem_buf)?)?;
        let psi = self
            .pressure
            .as_ref()
            .and_then(|f| read_into(f, &mut *self.psi_buf))
            .and_then(parse_psi_full_avg10);
        let pswpin = self
            .vmstat
            .as_ref()
            .and_then(|f| read_into(f, &mut *self.vm_buf))
            .and_then(parse_pswpin);
        Some(Sample {
            t_ms,
            avail,
            total,
            psi_full_avg10: psi,
            pswpin,
        })
    }
}

// ---- the record around a warn -----------------------------------------------

/// The series, kept so the thresholds can be judged from real events.
struct Recorder {
    rows: VecDeque<Sample>,
    last_t: Option<u64>,
    /// Set by a warn: when the record is written.
    write_at: Option<u64>,
    dir: PathBuf,
}

pub fn csv_of(rows: impl Iterator<Item = Sample>) -> String {
    let mut out = String::from("t_ms,avail_bytes,total_bytes,psi_full_avg10,pswpin\n");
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

impl Recorder {
    fn new(dir: PathBuf) -> Self {
        Self {
            rows: VecDeque::with_capacity(RECORD_ROWS),
            last_t: None,
            write_at: None,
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
        // Before a warn the oldest row goes; after one, up to the span after
        // it is kept whole.
        let keep = if self.write_at.is_some() {
            RECORD_ROWS
        } else {
            (RECORD_SPAN_MS / RECORD_EVERY_MS) as usize
        };
        while self.rows.len() >= keep {
            self.rows.pop_front();
        }
        self.rows.push_back(s);
    }

    fn warned(&mut self, now_ms: u64) {
        self.write_at.get_or_insert(now_ms + RECORD_SPAN_MS);
    }

    /// Write the record once its span is over; the file's name, if written.
    fn due(&mut self, now_ms: u64, wall_s: u64) -> Option<String> {
        if self.write_at.is_none_or(|at| now_ms < at) {
            return None;
        }
        self.write_at = None;
        let name = format!("warn-{wall_s}.csv");
        let body = csv_of(self.rows.iter().copied());
        let wrote = std::fs::create_dir_all(&self.dir)
            .and_then(|_| std::fs::write(self.dir.join(&name), body))
            .is_ok();
        self.rows.clear();
        if wrote {
            prune_records(&self.dir);
            Some(name)
        } else {
            None
        }
    }
}

fn prune_records(dir: &Path) {
    let Ok(read) = std::fs::read_dir(dir) else {
        return;
    };
    let mut names: Vec<String> = read
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| n.starts_with("warn-") && n.ends_with(".csv"))
        .collect();
    // The name carries the wall clock in seconds, so name order is time order
    // for as long as seconds have the same number of digits.
    names.sort_by_key(|n| (n.len(), n.clone()));
    while names.len() > RECORDS_KEPT {
        let _ = std::fs::remove_file(dir.join(names.remove(0)));
    }
}

// ---- the thread -------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum State {
    Starting,
    Watching,
    Warning,
    Off,
    Unsupported(String),
}

/// What the guard's thread hands to the writer's: plain values, so handing
/// one over allocates nothing.
#[derive(Debug, Clone, Copy)]
enum Msg {
    Sample(Sample),
    /// A verdict, with the wall clock (ms) it was reached at.
    Verdict(Verdict, i64),
}

/// How many messages the hand-over holds. At 5 samples a second this is
/// minutes of a writer that is stuck on a disk.
const HANDOVER_CAPACITY: usize = 2048;
/// Verdicts are rare and must not be crowded out by samples: their own ring.
const VERDICT_CAPACITY: usize = 64;

/// The only thing between the guard's thread and anything that can wait for
/// the disk. Both rings are allocated once; handing over takes a lock for the
/// length of a copy, and when a ring is full the oldest message goes (a gap in
/// the record) rather than the guard waiting.
struct Handover {
    samples: Mutex<VecDeque<Msg>>,
    verdicts: Mutex<VecDeque<Msg>>,
}

impl Handover {
    fn new() -> Self {
        Self {
            samples: Mutex::new(VecDeque::with_capacity(HANDOVER_CAPACITY)),
            verdicts: Mutex::new(VecDeque::with_capacity(VERDICT_CAPACITY)),
        }
    }

    fn push(ring: &Mutex<VecDeque<Msg>>, capacity: usize, msg: Msg) {
        let mut ring = ring.lock().unwrap_or_else(|e| e.into_inner());
        if ring.len() >= capacity {
            ring.pop_front();
        }
        ring.push_back(msg);
    }

    fn sample(&self, sample: Sample) {
        Self::push(&self.samples, HANDOVER_CAPACITY, Msg::Sample(sample));
    }

    fn verdict(&self, verdict: Verdict, wall_ms: i64) {
        Self::push(
            &self.verdicts,
            VERDICT_CAPACITY,
            Msg::Verdict(verdict, wall_ms),
        );
    }

    fn drain(&self) -> (Vec<Msg>, Vec<Msg>) {
        let take = |ring: &Mutex<VecDeque<Msg>>| {
            ring.lock()
                .unwrap_or_else(|e| e.into_inner())
                .drain(..)
                .collect::<Vec<_>>()
        };
        (take(&self.samples), take(&self.verdicts))
    }
}

struct Shared {
    mode: AtomicU8,
    locked: AtomicBool,
    state: Mutex<State>,
    outbox: Mutex<Vec<hp::HostEvent>>,
    handover: Handover,
    dir: PathBuf,
}

/// The guard: its thread, its mode and what it has to say.
pub struct Guard {
    shared: Arc<Shared>,
}

fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn mode_file(dir: &Path) -> PathBuf {
    dir.join("mode")
}

fn stored_mode(dir: &Path) -> Mode {
    std::fs::read_to_string(mode_file(dir))
        .ok()
        .and_then(|w| Mode::parse(&w))
        .unwrap_or(Mode::Warn)
}

impl Guard {
    /// Start watching `scope`, keeping its mode and records in `dir`.
    pub fn start(dir: PathBuf, scope: Scope) -> Guard {
        let shared = Arc::new(Shared {
            mode: AtomicU8::new(stored_mode(&dir) as u8),
            locked: AtomicBool::new(false),
            state: Mutex::new(State::Starting),
            outbox: Mutex::new(Vec::new()),
            handover: Handover::new(),
            dir,
        });
        let theirs = Arc::clone(&shared);
        let writer = Arc::clone(&shared);
        // Everything that can wait for a disk or the process table is here,
        // never on the guard's thread.
        let _ = std::thread::Builder::new()
            .name("memory-guard-writer".into())
            .spawn(move || write_loop(writer));
        let spawned = std::thread::Builder::new()
            .name("memory-guard".into())
            .spawn(move || run(theirs, scope));
        if let Err(e) = spawned {
            set_state(
                &shared,
                State::Unsupported(format!("the guard's thread did not start: {e}")),
            );
        }
        Guard { shared }
    }

    pub fn mode(&self) -> Mode {
        Mode::from_u8(self.shared.mode.load(Ordering::Relaxed))
    }

    /// Keep `mode` on disk and take it now. A refusal says why.
    pub fn set_mode(&self, word: &str) -> Result<Mode, String> {
        let mode = Mode::parse(word)
            .ok_or_else(|| format!("this agent has no guard mode called '{}'", word.trim()))?;
        std::fs::create_dir_all(&self.shared.dir)
            .and_then(|_| {
                let tmp = self.shared.dir.join("mode.tmp");
                std::fs::write(&tmp, mode.word())?;
                std::fs::rename(&tmp, mode_file(&self.shared.dir))
            })
            .map_err(|e| format!("the mode could not be kept: {e}"))?;
        self.shared.mode.store(mode as u8, Ordering::Relaxed);
        Ok(mode)
    }

    /// What the guard says about itself.
    pub fn fact(&self, refused: Option<String>) -> GuardFact {
        let mode = self.mode();
        let state = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        let (word, reason) = match (&*state, mode) {
            (State::Unsupported(why), _) => ("unsupported", why.clone()),
            (_, Mode::Off) => ("off", String::new()),
            (State::Starting, _) => ("starting", String::new()),
            (State::Warning, _) => ("warning", String::new()),
            _ => ("watching", String::new()),
        };
        GuardFact {
            mode: mode.word().into(),
            state: word.into(),
            reason: refused.unwrap_or(reason),
            locked: self.shared.locked.load(Ordering::Relaxed),
        }
    }

    pub fn take_events(&self) -> Vec<hp::HostEvent> {
        std::mem::take(&mut *self.shared.outbox.lock().unwrap_or_else(|e| e.into_inner()))
    }
}

fn set_state(shared: &Shared, state: State) {
    *shared.state.lock().unwrap_or_else(|e| e.into_inner()) = state;
}

fn run(shared: Arc<Shared>, scope: Scope) {
    if !cfg!(target_os = "linux") {
        set_state(
            &shared,
            State::Unsupported("memory pressure is not read on this platform".into()),
        );
        return;
    }
    let mut reader = match Reader::open(&scope) {
        Ok(r) => r,
        Err(why) => {
            set_state(&shared, State::Unsupported(why));
            return;
        }
    };
    shared.locked.store(reader.lock(), Ordering::Relaxed);
    let mut detector = Detector::default();
    let started = Instant::now();
    let mut tick = SLOW_TICK;
    let mut was_off = false;
    loop {
        std::thread::sleep(tick);
        let t_ms = started.elapsed().as_millis() as u64;
        if Mode::from_u8(shared.mode.load(Ordering::Relaxed)) == Mode::Off {
            if !was_off {
                detector.reset();
                set_state(&shared, State::Off);
                was_off = true;
            }
            tick = SLOW_TICK;
            continue;
        }
        was_off = false;
        let Some(sample) = reader.sample(t_ms) else {
            // Unknown: the detector sees the gap when the next sample lands.
            continue;
        };
        tick = if sample.avail < FAST_BELOW_BYTES {
            FAST_TICK
        } else {
            SLOW_TICK
        };
        shared.handover.sample(sample);
        match detector.feed(sample) {
            Verdict::Quiet => {
                let state = if detector.is_warning() {
                    State::Warning
                } else {
                    State::Watching
                };
                set_state(&shared, state);
            }
            Verdict::Warn(r) => {
                set_state(&shared, State::Warning);
                shared.handover.verdict(Verdict::Warn(r), now_ms());
            }
            Verdict::Clear(r) => {
                set_state(&shared, State::Watching);
                shared.handover.verdict(Verdict::Clear(r), now_ms());
            }
        }
    }
}

/// The writer: keeps the record, builds the events, writes the files. It may
/// wait on a disk; nothing waits for it.
fn write_loop(shared: Arc<Shared>) {
    let mut recorder = Recorder::new(shared.dir.join("records"));
    let mut latest = 0u64;
    loop {
        std::thread::sleep(WRITER_TICK);
        let (samples, verdicts) = shared.handover.drain();
        let mut events = Vec::new();
        for msg in samples {
            if let Msg::Sample(s) = msg {
                latest = latest.max(s.t_ms);
                recorder.push(s);
            }
        }
        for msg in verdicts {
            match msg {
                Msg::Verdict(Verdict::Warn(r), wall) => {
                    recorder.warned(latest);
                    events.push(warn_event(&r, wall));
                }
                Msg::Verdict(Verdict::Clear(r), wall) => events.push(clear_event(&r, wall)),
                _ => {}
            }
        }
        if !events.is_empty() {
            shared
                .outbox
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .extend(events);
        }
        if let Some(name) = recorder.due(latest, (now_ms() / 1000) as u64) {
            tracing::info!(record = %name, "the memory guard wrote the series around a warning");
        }
    }
}

/// How often the writer looks at what the guard handed over.
const WRITER_TICK: Duration = Duration::from_millis(250);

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
    if let Some((pid, comm, rss)) = top_process(Path::new("/proc")) {
        event.pid = pid;
        event.comm = comm;
        event.detail.insert("top_rss_bytes".into(), rss.to_string());
    }
    event
}

fn clear_event(r: &Reading, wall_ms: i64) -> hp::HostEvent {
    base_event(KIND_CLEAR, 0, r, wall_ms)
}

/// The guard's events as a host-event source.
pub struct GuardSource {
    guard: &'static Guard,
}

impl GuardSource {
    pub fn new(guard: &'static Guard) -> Self {
        Self { guard }
    }
}

impl Source for GuardSource {
    fn name(&self) -> &'static str {
        SOURCE
    }

    fn poll(&mut self) -> Batch {
        Batch {
            events: self
                .guard
                .take_events()
                .into_iter()
                .map(|event| Sourced {
                    event,
                    epoch: 0,
                    seq: 0,
                    gap: false,
                })
                .collect(),
        }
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

    /// Feed a run of samples, one a second, and say if any of them warned.
    fn warns(rows: &[(f64, f64, u64)]) -> Option<u64> {
        let mut d = Detector::default();
        for (i, (a, p, w)) in rows.iter().enumerate() {
            if matches!(d.feed(s(i as u64, *a, *p, *w)), Verdict::Warn(_)) {
                return Some(i as u64);
            }
        }
        None
    }

    fn csv(text: &str) -> Vec<(f64, f64, u64)> {
        text.lines()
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
        // Memory goes under the 3.04 GB floor at t=40; fifteen seconds later.
        assert!((55..=57).contains(&at), "warned at {at}");
    }

    #[test]
    fn short_memory_with_no_pressure_does_not_warn() {
        // The page cache explains a low MemFree, but MemAvailable is the
        // number here: low and quiet (no stall, no swap-in) is not a warn.
        let rows: Vec<_> = (0..120).map(|_| (2.0, 0.0, 0u64)).collect();
        assert_eq!(warns(&rows), None);
    }

    #[test]
    fn swap_in_is_a_rate_never_the_size_of_the_swap() {
        // 1,500 pages a second while short: a warn without any PSI.
        let rows: Vec<_> = (0..60).map(|i| (2.0, 0.0, 1500 * i as u64)).collect();
        assert!(warns(&rows).is_some());
        // The same memory with the swap-in counter standing still: none.
        let rows: Vec<_> = (0..60).map(|_| (2.0, 0.0, 9_000_000u64)).collect();
        assert_eq!(warns(&rows), None);
    }

    #[test]
    fn a_missed_tick_is_unknown_and_restarts_the_count() {
        let mut d = Detector::default();
        for t in 0..10 {
            assert_eq!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Quiet);
        }
        // Nothing for ten seconds, then still short: the count starts again.
        for t in 20..36 {
            assert_eq!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Quiet, "t={t}");
        }
        assert!(matches!(d.feed(s(36, 1.0, 30.0, 0)), Verdict::Warn(_)));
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
        let mut verdicts = Vec::new();
        for t in 0..40 {
            // PSI quiet, swap-in counter reset at t=20: never a negative rate
            // and never a warn from it.
            let counter = if t < 20 { 5_000_000 } else { 10 };
            verdicts.push(d.feed(s(t, 1.0, 0.0, counter)));
        }
        assert!(verdicts.iter().all(|v| *v == Verdict::Quiet));
    }

    #[test]
    fn it_clears_only_above_twice_the_floor() {
        let mut d = Detector::default();
        let mut t = 0;
        while !matches!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Warn(_)) {
            t += 1;
            assert!(t < 60);
        }
        // Back over the floor but under twice it: still warning.
        for _ in 0..5 {
            t += 1;
            assert_eq!(d.feed(s(t, 4.0, 0.0, 0)), Verdict::Quiet);
        }
        assert!(d.is_warning());
        t += 1;
        assert!(matches!(d.feed(s(t, 9.0, 0.0, 0)), Verdict::Clear(_)));
        assert!(!d.is_warning());
        // And it can warn again.
        let mut again = false;
        for _ in 0..40 {
            t += 1;
            again |= matches!(d.feed(s(t, 1.0, 30.0, 0)), Verdict::Warn(_));
        }
        assert!(again);
    }

    #[test]
    fn the_floor_is_three_gib_or_two_and_a_half_percent() {
        assert_eq!(floor_of(16 * GIB), 3 * GIB);
        assert_eq!(floor_of(200 * GIB), (200.0 * GIB as f64 * 0.025) as u64);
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

    #[test]
    fn the_reader_reads_a_directory_shaped_like_proc() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("pressure")).unwrap();
        std::fs::write(
            dir.path().join("meminfo"),
            "MemTotal: 1000 kB\nMemAvailable: 400 kB\n",
        )
        .unwrap();
        std::fs::write(
            dir.path().join("pressure/memory"),
            "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=7.50 avg60=0.00 avg300=0.00 total=0\n",
        )
        .unwrap();
        std::fs::write(dir.path().join("vmstat"), "pswpin 11\n").unwrap();
        let mut reader = Reader::open(&Scope::under(dir.path())).unwrap();
        let sample = reader.sample(5).unwrap();
        assert_eq!(sample.avail, 400 * 1024);
        assert_eq!(sample.psi_full_avg10, Some(7.5));
        assert_eq!(sample.pswpin, Some(11));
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

    #[test]
    fn the_mode_is_kept_in_a_file_and_an_unknown_one_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let scope = Scope::under(&dir.path().join("none"));
        let guard = Guard::start(dir.path().join("g"), scope);
        assert_eq!(guard.mode(), Mode::Warn);
        assert_eq!(guard.set_mode("off"), Ok(Mode::Off));
        assert_eq!(stored_mode(&dir.path().join("g")), Mode::Off);
        assert!(guard.set_mode("stop").is_err());
        assert!(guard.set_mode("").is_err());
        assert_eq!(guard.mode(), Mode::Off);
    }

    #[test]
    fn the_record_is_bounded_and_the_oldest_files_go() {
        let dir = tempfile::tempdir().unwrap();
        let mut rec = Recorder::new(dir.path().to_path_buf());
        for t in 0..1000u64 {
            rec.push(s(t, 5.0, 0.0, 0));
        }
        assert!(rec.rows.len() <= (RECORD_SPAN_MS / RECORD_EVERY_MS) as usize);
        rec.warned(1_000_000);
        for t in 1000..1400u64 {
            rec.push(s(t, 5.0, 0.0, 0));
        }
        assert!(rec.rows.len() <= RECORD_ROWS);
        assert!(rec.due(1_000_000 + RECORD_SPAN_MS - 1, 1).is_none());
        for n in 1..=(RECORDS_KEPT as u64 + 3) {
            rec.rows.push_back(s(n, 5.0, 0.0, 0));
            rec.write_at = Some(0);
            assert!(rec.due(1, 1_000 + n).is_some());
        }
        let files = std::fs::read_dir(dir.path()).unwrap().count();
        assert_eq!(files, RECORDS_KEPT);
        assert!(dir
            .path()
            .join(format!("warn-{}.csv", 1_000 + RECORDS_KEPT as u64 + 3))
            .exists());
    }

    #[test]
    fn the_guard_hands_over_without_waiting_and_drops_the_oldest_when_full() {
        let h = Handover::new();
        for t in 0..(HANDOVER_CAPACITY as u64 + 10) {
            h.sample(s(t, 5.0, 0.0, 0));
        }
        let (samples, verdicts) = h.drain();
        assert_eq!(samples.len(), HANDOVER_CAPACITY);
        assert!(verdicts.is_empty());
        let Msg::Sample(first) = samples[0] else {
            panic!("a sample")
        };
        assert_eq!(first.t_ms, 10_000);
        // A verdict has a ring of its own: samples never crowd it out.
        for t in 0..5000u64 {
            h.sample(s(t, 5.0, 0.0, 0));
        }
        h.verdict(Verdict::Quiet, 1);
        assert_eq!(h.drain().1.len(), 1);
    }

    #[test]
    fn a_warn_reaches_the_outbox_and_the_record_from_the_writer_not_the_guard() {
        let dir = tempfile::tempdir().unwrap();
        let shared = Arc::new(Shared {
            mode: AtomicU8::new(Mode::Warn as u8),
            locked: AtomicBool::new(false),
            state: Mutex::new(State::Watching),
            outbox: Mutex::new(Vec::new()),
            handover: Handover::new(),
            dir: dir.path().to_path_buf(),
        });
        let mut d = Detector::default();
        for t in 0..40 {
            let sample = s(t, 1.0, 30.0, 0);
            shared.handover.sample(sample);
            if let Verdict::Warn(r) = d.feed(sample) {
                shared.handover.verdict(Verdict::Warn(r), 1_700_000_000_000);
            }
        }
        let writer = Arc::clone(&shared);
        std::thread::spawn(move || write_loop(writer));
        let deadline = Instant::now() + Duration::from_secs(5);
        while shared.outbox.lock().unwrap().is_empty() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let events = shared.outbox.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].kind, KIND_WARN);
        assert_eq!(events[0].time_unix_ms, 1_700_000_000_000);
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
}
