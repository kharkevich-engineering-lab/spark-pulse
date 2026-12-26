//! eBPF in the `serve` unit (#255): the engine every host probe shares.
//!
//! A [`Probe`] attaches a prebuilt, CO-RE BPF object (compiled in CI, embedded
//! with `include_bytes!`, never compiled on the node) to a kernel hook and
//! hands back a [`Handle`] that drains its ring buffer into host events. The
//! [`ProbeSet`] owns the handles, one drain thread, the helper's own
//! 1000-event ring (what `PollEvents` serves and the agent's ring stamps) and
//! the resource guard.
//!
//! **A probe that cannot attach is a capability the helper does not offer, not a
//! fault.** No BTF, a helper without `CAP_BPF`/`CAP_PERFMON`, a tracepoint the
//! kernel lacks, lockdown, `EPERM`: each is reported with the kernel's own
//! reason in `HelloReply.unavailable` (`ebpf.oom unavailable: <reason>`) and
//! nothing else changes. So is a probe the guard dropped for flooding.
//!
//! Probes live in this module, one file each: [`oom`] is the first, then
//! [`reclaim`] (direct reclaim and compaction stalls, #256, aggregated in the
//! kernel) and [`rdma`] (RDMA registration failures, #257, experimental and
//! symbol-gated). Each is gated on its own and reports `ebpf.<name>
//! unavailable: <reason>` on its own.

pub mod btf;
pub mod cgroup;
pub mod guard;
#[cfg(target_os = "linux")]
pub mod loader;
pub mod oom;
pub mod rdma;
pub mod reclaim;

use crate::proto::{HelperEvents, HostEvent};
use cgroup::Resolver;
use std::collections::VecDeque;
use std::os::fd::RawFd;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Events the helper keeps for a reader that is behind.
pub const RING_CAPACITY: usize = 1000;
/// Events one `PollEvents` answers when the caller names no `max`.
pub const DEFAULT_PAGE: usize = 100;
/// What a probe's reason starts with when it does not apply to this node at all
/// (no RoCE links), which is not the same as failing to attach.
pub const NOT_APPLICABLE: &str = "not applicable:";

/// How often the drain thread looks at the probes' ring buffers.
pub const DRAIN_EVERY: Duration = Duration::from_millis(250);

// Linux capability numbers (`linux/capability.h`).
const CAP_PERFMON: u32 = 38;
const CAP_BPF: u32 = 39;

/// The host as a probe sees it. Tests point every path at a scratch tree.
#[derive(Debug, Clone)]
pub struct ProbeEnv {
    /// `/sys/kernel/btf/vmlinux`.
    pub btf: PathBuf,
    /// Where tracefs is mounted, tried in order.
    pub tracefs: Vec<PathBuf>,
    /// `/proc/self/status`, for the effective capability set.
    pub proc_status: PathBuf,
    /// `/sys/class/infiniband`: whether the node has RDMA (RoCE) links.
    pub infiniband: PathBuf,
    pub page_size: u64,
}

impl ProbeEnv {
    pub fn host() -> ProbeEnv {
        let page = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
        ProbeEnv {
            btf: PathBuf::from("/sys/kernel/btf/vmlinux"),
            tracefs: vec![
                PathBuf::from("/sys/kernel/tracing"),
                PathBuf::from("/sys/kernel/debug/tracing"),
            ],
            proc_status: PathBuf::from("/proc/self/status"),
            infiniband: PathBuf::from("/sys/class/infiniband"),
            page_size: if page > 0 { page as u64 } else { 4096 },
        }
    }

    /// The prerequisites every eBPF probe shares: BTF for CO-RE, and the two
    /// capabilities that load and attach a program.
    pub fn require_ebpf(&self) -> Result<(), String> {
        if !self.btf.exists() {
            return Err(format!(
                "this kernel has no BTF ({} is missing)",
                self.btf.display()
            ));
        }
        let status = std::fs::read_to_string(&self.proc_status)
            .map_err(|e| format!("cannot read {}: {e}", self.proc_status.display()))?;
        let effective = effective_capabilities(&status)
            .ok_or_else(|| "no CapEff line in the process status".to_string())?;
        let mut missing = Vec::new();
        if effective & (1 << CAP_BPF) == 0 {
            missing.push("CAP_BPF");
        }
        if effective & (1 << CAP_PERFMON) == 0 {
            missing.push("CAP_PERFMON");
        }
        if !missing.is_empty() {
            return Err(format!("the helper lacks {}", missing.join(" and ")));
        }
        Ok(())
    }

    /// A tracepoint's `format` file, from whichever tracefs mount has it.
    pub fn tracepoint_format(&self, category: &str, name: &str) -> Result<String, String> {
        let mut last = None;
        for root in &self.tracefs {
            let path = root.join("events").join(category).join(name).join("format");
            match std::fs::read_to_string(&path) {
                Ok(text) => return Ok(text),
                Err(e) => last = Some(format!("{}: {e}", path.display())),
            }
        }
        Err(format!(
            "tracepoint {category}:{name} is not available ({})",
            last.unwrap_or_else(|| "no tracefs mount known".to_string())
        ))
    }
}

/// The `CapEff:` mask of a `/proc/<pid>/status` text.
pub fn effective_capabilities(status: &str) -> Option<u64> {
    status
        .lines()
        .find_map(|l| l.strip_prefix("CapEff:"))
        .and_then(|v| u64::from_str_radix(v.trim(), 16).ok())
}

/// Loads a probe's BPF object and attaches it. The real one is aya's
/// ([`loader::AyaLoader`]); a test hands in a scripted one.
pub trait Loader {
    /// Load, attach `oom:mark_victim` and return its ring buffer. `offsets` are
    /// the kernel's member offsets for the victim cgroup walk; without them the
    /// walk's program does nothing.
    fn load_oom(&self, offsets: Option<&btf::VictimOffsets>)
        -> Result<Box<dyn RingSource>, String>;

    /// Load and attach the reclaim and compaction stall programs (#256).
    fn load_reclaim(&self, _plan: &reclaim::Plan) -> Result<Box<dyn reclaim::StallSource>, String> {
        Err("eBPF is not supported by this loader".to_string())
    }

    /// Load the RDMA registration programs and attach the named targets (#257).
    fn load_rdma(&self, _targets: &[rdma::Target]) -> Result<Box<dyn RingSource>, String> {
        Err("eBPF is not supported by this loader".to_string())
    }
}

/// A BPF ring buffer, read a record at a time.
pub trait RingSource: Send {
    fn next_record(&mut self) -> Option<Vec<u8>>;

    /// The ring buffer's descriptor, readable when a record is committed.
    fn raw_fd(&self) -> Option<RawFd> {
        None
    }

    /// Whether the victim cgroup walk is attached (a victim record will follow
    /// each formatted one).
    fn victim_walk(&self) -> bool {
        false
    }
}

/// What a drain has at hand.
pub struct DrainCtx<'a> {
    pub resolver: &'a mut Resolver,
    pub clock: oom::Clock,
}

/// An attached probe.
pub trait Handle: Send {
    /// The descriptor the drain thread waits on; `None` is polled on a timer.
    fn raw_fd(&self) -> Option<RawFd> {
        None
    }

    /// Everything the probe's ring buffer holds now, as events (no `seq`).
    fn drain(&mut self, ctx: &mut DrainCtx) -> Vec<HostEvent>;

    /// Whether the rate guard may shed only this probe's event path (its
    /// aggregates are kept in the kernel and cost nothing per event), rather
    /// than detach it.
    fn guards_events_only(&self) -> bool {
        false
    }

    /// Drop this probe's events until `until`.
    fn mute_events(&mut self, _until: Instant) {}
}

/// One kind of probe.
pub trait Probe: Send {
    fn name(&self) -> &'static str;
    /// The label reported in `HelloReply`: `ebpf.<name>`.
    fn capability(&self) -> &'static str;
    /// Attach, or say why not. Never panics and never stops the helper.
    fn attach(&self, env: &ProbeEnv, loader: &dyn Loader) -> Result<Box<dyn Handle>, String>;
    /// The stall state this probe shares with the set, for the probe that has
    /// one (the reclaim probe): the set takes it from the probes it is given,
    /// so there is no second copy to keep in step.
    fn stall_state(&self) -> Option<Arc<reclaim::StallShared>> {
        None
    }
}

/// The helper's own event ring: sequence numbers from 1 within an epoch.
pub struct EventRing {
    epoch: u64,
    last_seq: u64,
    events: VecDeque<HostEvent>,
    capacity: usize,
}

impl EventRing {
    pub fn new(capacity: usize) -> EventRing {
        let epoch = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0);
        EventRing {
            epoch,
            last_seq: 0,
            events: VecDeque::new(),
            capacity,
        }
    }

    pub fn push(&mut self, mut event: HostEvent) {
        self.last_seq += 1;
        event.seq = self.last_seq;
        if self.events.len() == self.capacity {
            self.events.pop_front();
        }
        self.events.push_back(event);
    }

    /// The events after `after_cursor` (at most `max`, [`DEFAULT_PAGE`] when 0).
    /// `gap` says events between the cursor and the oldest one kept are gone.
    pub fn page(&self, after_cursor: u64, max: u32) -> HelperEvents {
        let max = match max as usize {
            0 => DEFAULT_PAGE,
            n => n.min(self.capacity),
        };
        let oldest = self.events.front().map(|e| e.seq);
        let gap = oldest.is_some_and(|o| after_cursor.saturating_add(1) < o);
        let events: Vec<HostEvent> = self
            .events
            .iter()
            .filter(|e| e.seq > after_cursor)
            .take(max)
            .cloned()
            .collect();
        let next_cursor = events.last().map(|e| e.seq).unwrap_or(after_cursor);
        HelperEvents {
            events,
            next_cursor,
            epoch: self.epoch,
            gap,
        }
    }
}

/// What `Hello` and `PollEvents` see: short locks, never held across a drain.
struct Shared {
    ring: Mutex<EventRing>,
    /// One entry per probe, in order: the capability and whether it is live.
    status: Mutex<Vec<(&'static str, Result<(), String>)>>,
}

/// Attaches a probe again; the real host's closes over its probe, env and loader.
pub type Reattach = Box<dyn Fn() -> Result<Box<dyn Handle>, String> + Send>;

/// How long a probe the rate guard dropped stays off before it is attached again.
pub const COOLDOWN: Duration = Duration::from_secs(60);

/// What only the drain thread touches: the attached handles and their guards.
struct Live {
    name: &'static str,
    capability: &'static str,
    handle: Option<Box<dyn Handle>>,
    guard: guard::RateGuard,
    limit: u32,
    /// When a dropped probe may be attached again (`None`: not at all).
    retry_at: Option<Instant>,
    reattach: Option<Reattach>,
}

/// Every probe of one `serve` process, and the ring they feed.
///
/// Draining and decoding (which read `/proc`, walk the cgroup filesystem and
/// may be slow) happen with **no** lock the request path takes: `PollEvents`
/// and `Hello` wait only for the instants a batch is pushed or a status set.
pub struct ProbeSet {
    shared: Shared,
    live: Mutex<Vec<Live>>,
    /// Bumped when a probe is attached again, so the drain thread rebuilds the
    /// descriptors it waits on.
    generation: std::sync::atomic::AtomicU64,
    /// What `ReadStallSummaries` answers from (#256).
    stalls: Arc<reclaim::StallShared>,
}

impl ProbeSet {
    /// No probes: the ring exists and stays empty. What a `Server` starts with,
    /// and what the `actions` and `caches` units have.
    pub fn empty() -> Arc<ProbeSet> {
        Self::attach(&[], &ProbeEnv::host(), &NoLoader, guard::DEFAULT_LIMIT)
    }

    /// The real host: every probe, attached once, then drained on a thread that
    /// wakes when a ring buffer is readable.
    pub fn host() -> Arc<ProbeSet> {
        let env = ProbeEnv::host();
        let probes: Vec<Box<dyn Probe>> = vec![
            Box::new(oom::OomProbe),
            Box::new(reclaim::ReclaimProbe {
                shared: reclaim::StallShared::new(),
            }),
            Box::new(rdma::RdmaProbe),
        ];
        #[cfg(target_os = "linux")]
        let loader = loader::AyaLoader;
        #[cfg(not(target_os = "linux"))]
        let loader = NoLoader;
        let set = Self::attach(&probes, &env, &loader, guard::DEFAULT_LIMIT);
        // A probe the rate guard drops comes back after the cool-down.
        #[cfg(target_os = "linux")]
        for (index, probe) in probes.into_iter().enumerate() {
            let env = env.clone();
            set.set_reattach(
                index,
                Box::new(move || probe.attach(&env, &loader::AyaLoader)),
            );
        }
        set.spawn_drain(Resolver::host());
        set
    }

    /// Attach each probe, keeping the reason for any that cannot. The stall
    /// state is the one the reclaim probe holds, so a caller cannot hand the set
    /// a different one.
    pub fn attach(
        probes: &[Box<dyn Probe>],
        env: &ProbeEnv,
        loader: &dyn Loader,
        limit: u32,
    ) -> Arc<ProbeSet> {
        let stalls = probes
            .iter()
            .find_map(|p| p.stall_state())
            .unwrap_or_else(reclaim::StallShared::new);
        let mut status = Vec::new();
        let mut live = Vec::new();
        for p in probes {
            let handle = match p.attach(env, loader) {
                Ok(handle) => {
                    status.push((p.capability(), Ok(())));
                    Some(handle)
                }
                Err(reason) => {
                    eprintln!(
                        "spark-pulse-helper: {} unavailable: {reason}",
                        p.capability()
                    );
                    status.push((p.capability(), Err(reason)));
                    None
                }
            };
            live.push(Live {
                name: p.name(),
                capability: p.capability(),
                handle,
                guard: guard::RateGuard::new(limit),
                limit,
                retry_at: None,
                reattach: None,
            });
        }
        Arc::new(ProbeSet {
            shared: Shared {
                ring: Mutex::new(EventRing::new(RING_CAPACITY)),
                status: Mutex::new(status),
            },
            live: Mutex::new(live),
            generation: Default::default(),
            stalls,
        })
    }

    /// The stall summaries of the last minute, or why there are none: the
    /// reclaim probe's own reason when it is not attached. A threshold other
    /// than 0 is handed to the probe and applied on its next pass.
    pub fn stall_summaries(&self, threshold_ms: u32) -> Result<Vec<reclaim::Summary>, String> {
        let status = self
            .report()
            .into_iter()
            .find(|(capability, _)| *capability == reclaim::NAME);
        match status {
            None => Err(format!(
                "{} is not one of this unit's probes",
                reclaim::NAME
            )),
            Some((_, Err(reason))) => Err(reason),
            Some((_, Ok(()))) => {
                self.stalls.request_threshold_ms(threshold_ms);
                Ok(self.stalls.summaries(Instant::now()))
            }
        }
    }

    /// What the reclaim probe says beside its summaries: why compaction is not
    /// measured, and whether it is degraded.
    pub fn stall_notes(&self) -> (Option<String>, Option<String>) {
        (self.stalls.compaction_unavailable(), self.stalls.degraded())
    }

    /// How probe `index` is attached again after the rate guard dropped it.
    pub fn set_reattach(&self, index: usize, reattach: Reattach) {
        if let Ok(mut live) = self.live.lock() {
            if let Some(slot) = live.get_mut(index) {
                slot.reattach = Some(reattach);
            }
        }
    }

    fn fds(&self) -> Vec<RawFd> {
        self.live
            .lock()
            .map(|l| {
                l.iter()
                    .filter_map(|p| p.handle.as_ref().and_then(|h| h.raw_fd()))
                    .collect()
            })
            .unwrap_or_default()
    }

    /// Wait on every attached ring buffer's descriptor and drain when one is
    /// readable (or, at most [`IDLE_WAKE`] later, so a quiet probe's guard and
    /// held records still move). Nothing is spawned with nothing attached.
    pub(crate) fn spawn_drain(self: &Arc<Self>, mut resolver: Resolver) {
        // A probe with no descriptor is polled on the timer, so it is the
        // attached handles that decide, not the descriptors.
        let attached = self
            .live
            .lock()
            .map(|l| l.iter().any(|p| p.handle.is_some() || p.reattach.is_some()))
            .unwrap_or(false);
        if !attached {
            return;
        }
        let fds = self.fds();
        // The cgroup index is walked once before the first kill can need it.
        resolver.warm(Instant::now());
        let set = Arc::clone(self);
        crate::vital(move || {
            let mut epoll = Epoll::new(&fds);
            let mut seen = 0;
            loop {
                match &epoll {
                    Some(e) => e.wait(IDLE_WAKE),
                    None => std::thread::sleep(FALLBACK_POLL),
                }
                set.drain_once(&mut resolver, wall_clock());
                let generation = set.generation.load(std::sync::atomic::Ordering::SeqCst);
                if generation != seen {
                    seen = generation;
                    epoll = Epoll::new(&set.fds());
                }
            }
        });
    }

    /// One pass over every live probe. A probe over its rate, or one that
    /// panicked, is detached and reported from then on; its events of this pass
    /// are dropped with it.
    pub fn drain_once(&self, resolver: &mut Resolver, clock: oom::Clock) {
        let Ok(mut live) = self.live.lock() else {
            return;
        };
        for (i, slot) in live.iter_mut().enumerate() {
            if slot.handle.is_none() {
                self.try_reattach(slot, i, clock.now);
            }
            let Some(handle) = slot.handle.as_mut() else {
                continue;
            };
            let drained = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                let mut ctx = DrainCtx { resolver, clock };
                handle.drain(&mut ctx)
            }));
            let events = match drained {
                Ok(events) => events,
                Err(panic) => {
                    let what = crate::panic_text(&*panic);
                    self.detach(slot, i, format!("the probe panicked: {what}"));
                    continue;
                }
            };
            match slot.guard.record(clock.now, events.len() as u32) {
                Ok(()) => {
                    if !events.is_empty() {
                        if let Ok(mut ring) = self.shared.ring.lock() {
                            events.into_iter().for_each(|e| ring.push(e));
                        }
                    }
                }
                Err(reason) if slot.handle.as_ref().is_some_and(|h| h.guards_events_only()) => {
                    // Over its rate on the event path only: the events are shed
                    // for the cool-down and the histogram, which is kept in the
                    // kernel, carries on.
                    eprintln!(
                        "spark-pulse-helper: {} {reason}; its events are dropped for {} s, its histograms continue",
                        slot.capability,
                        COOLDOWN.as_secs()
                    );
                    if let Some(h) = slot.handle.as_mut() {
                        h.mute_events(clock.now + COOLDOWN);
                    }
                    slot.guard = guard::RateGuard::new(slot.limit);
                }
                Err(reason) => {
                    // Over its rate: off for the cool-down, then attached again.
                    let retry = slot.reattach.is_some().then(|| clock.now + COOLDOWN);
                    slot.retry_at = retry;
                    let said = match retry {
                        Some(_) => format!(
                            "{reason}; detached for a {} s cool-down, then attached again",
                            COOLDOWN.as_secs()
                        ),
                        None => reason,
                    };
                    self.detach(slot, i, said);
                }
            }
        }
    }

    fn try_reattach(&self, slot: &mut Live, index: usize, now: Instant) {
        let (Some(at), Some(reattach)) = (slot.retry_at, slot.reattach.as_ref()) else {
            return;
        };
        if now < at {
            return;
        }
        match reattach() {
            Ok(handle) => {
                eprintln!("spark-pulse-helper: {} attached again", slot.capability);
                slot.handle = Some(handle);
                slot.guard = guard::RateGuard::new(slot.limit);
                slot.retry_at = None;
                self.set_status(index, Ok(()));
                self.generation
                    .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }
            Err(reason) => {
                slot.retry_at = Some(now + COOLDOWN);
                self.set_status(
                    index,
                    Err(format!(
                        "{reason}; the next attempt is in {} s",
                        COOLDOWN.as_secs()
                    )),
                );
            }
        }
    }

    fn set_status(&self, index: usize, status: Result<(), String>) {
        if let Ok(mut all) = self.shared.status.lock() {
            if let Some(entry) = all.get_mut(index) {
                entry.1 = status;
            }
        }
    }

    fn detach(&self, slot: &mut Live, index: usize, reason: String) {
        eprintln!(
            "spark-pulse-helper: {} {reason}; the probe is detached",
            slot.capability
        );
        slot.handle = None;
        self.set_status(index, Err(reason));
    }

    /// `(capability, ok or the reason)` for every probe, for `Hello`.
    pub fn report(&self) -> Vec<(&'static str, Result<(), String>)> {
        self.shared
            .status
            .lock()
            .map(|s| s.clone())
            .unwrap_or_default()
    }

    /// The names of the probes, for tests and logs.
    pub fn names(&self) -> Vec<&'static str> {
        self.live
            .lock()
            .map(|l| l.iter().map(|s| s.name).collect())
            .unwrap_or_default()
    }

    pub fn poll(&self, after_cursor: u64, max: u32) -> HelperEvents {
        match self.shared.ring.lock() {
            Ok(ring) => ring.page(after_cursor, max),
            Err(_) => EventRing::new(RING_CAPACITY).page(after_cursor, max),
        }
    }
}

/// How long the drain thread waits with nothing readable.
///
/// Never longer than [`reclaim::READ_EVERY`]: the histogram read, a changed
/// threshold and a lone RDMA failure are all flushed by a pass that no ring
/// descriptor asked for.
pub const IDLE_WAKE: Duration = Duration::from_secs(1);
const _: () = assert!(IDLE_WAKE.as_millis() <= reclaim::READ_EVERY.as_millis());
/// What it sleeps for when epoll could not be set up.
const FALLBACK_POLL: Duration = Duration::from_millis(250);

/// An epoll set over ring buffer descriptors. A BPF ring buffer's fd is
/// pollable: it is readable when a record is committed.
struct Epoll(RawFd);

impl Epoll {
    fn new(fds: &[RawFd]) -> Option<Epoll> {
        #[cfg(target_os = "linux")]
        {
            let epfd = unsafe { libc::epoll_create1(libc::EPOLL_CLOEXEC) };
            if epfd < 0 {
                return None;
            }
            for fd in fds {
                let mut event = libc::epoll_event {
                    events: libc::EPOLLIN as u32,
                    u64: *fd as u64,
                };
                if unsafe { libc::epoll_ctl(epfd, libc::EPOLL_CTL_ADD, *fd, &mut event) } != 0 {
                    unsafe { libc::close(epfd) };
                    return None;
                }
            }
            Some(Epoll(epfd))
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = fds;
            None
        }
    }

    fn wait(&self, timeout: Duration) {
        #[cfg(target_os = "linux")]
        {
            let mut events = [libc::epoll_event { events: 0, u64: 0 }; 8];
            unsafe {
                libc::epoll_wait(
                    self.0,
                    events.as_mut_ptr(),
                    events.len() as i32,
                    timeout.as_millis() as i32,
                );
            }
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = (self.0, timeout);
        }
    }
}

/// Both clocks, now.
pub fn wall_clock() -> oom::Clock {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) };
    oom::Clock {
        wall_ms: SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0),
        mono_ns: ts.tv_sec as u64 * 1_000_000_000 + ts.tv_nsec as u64,
        now: Instant::now(),
    }
}

/// A loader for builds and hosts that carry no BPF support.
pub struct NoLoader;

impl Loader for NoLoader {
    fn load_oom(&self, _: Option<&btf::VictimOffsets>) -> Result<Box<dyn RingSource>, String> {
        Err("eBPF is not supported on this platform".to_string())
    }

    fn load_reclaim(&self, _: &reclaim::Plan) -> Result<Box<dyn reclaim::StallSource>, String> {
        Err("eBPF is not supported on this platform".to_string())
    }

    fn load_rdma(&self, _: &[rdma::Target]) -> Result<Box<dyn RingSource>, String> {
        Err("eBPF is not supported on this platform".to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    /// A host that supports everything: BTF, both capabilities, the tracepoint.
    pub(crate) struct Scratch {
        pub dir: tempfile::TempDir,
        pub env: ProbeEnv,
    }

    pub(crate) fn host(caps: u64, with_btf: bool, with_tracepoint: bool) -> Scratch {
        let dir = tempfile::tempdir().unwrap();
        let btf = dir.path().join("vmlinux");
        if with_btf {
            std::fs::write(&btf, b"BTF").unwrap();
        }
        let status = dir.path().join("status");
        std::fs::write(&status, format!("Name:\thelper\nCapEff:\t{caps:016x}\n")).unwrap();
        let tracefs = dir.path().join("tracing");
        if with_tracepoint {
            let d = tracefs.join("events/oom/mark_victim");
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(
                d.join("format"),
                "field:int pid;\toffset:8;\tsize:4;\tsigned:1;\n",
            )
            .unwrap();
        }
        let env = ProbeEnv {
            btf,
            tracefs: vec![tracefs],
            proc_status: status,
            infiniband: dir.path().join("infiniband"),
            page_size: 4096,
        };
        Scratch { dir, env }
    }

    const BOTH: u64 = (1 << CAP_BPF) | (1 << CAP_PERFMON);

    struct Scripted(std::sync::Mutex<Vec<Vec<u8>>>);

    impl RingSource for Scripted {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            self.0.lock().unwrap().pop()
        }
    }

    struct FakeLoader {
        records: Vec<Vec<u8>>,
        refuse: Option<&'static str>,
        called: AtomicBool,
    }

    impl Loader for FakeLoader {
        fn load_oom(&self, _: Option<&btf::VictimOffsets>) -> Result<Box<dyn RingSource>, String> {
            self.called.store(true, Ordering::SeqCst);
            match self.refuse {
                Some(reason) => Err(reason.to_string()),
                None => Ok(Box::new(Scripted(std::sync::Mutex::new(
                    self.records.clone(),
                )))),
            }
        }
    }

    fn loader(records: Vec<Vec<u8>>, refuse: Option<&'static str>) -> FakeLoader {
        FakeLoader {
            records,
            refuse,
            called: AtomicBool::new(false),
        }
    }

    fn probes() -> Vec<Box<dyn Probe>> {
        vec![Box::new(oom::OomProbe)]
    }

    fn reason_of(set: &ProbeSet) -> String {
        set.report()[0].1.clone().unwrap_err()
    }

    #[test]
    fn a_kernel_without_btf_is_unavailable_with_that_reason_and_loads_nothing() {
        let s = host(BOTH, false, true);
        let l = loader(vec![], None);
        let set = ProbeSet::attach(&probes(), &s.env, &l, 200);
        assert!(reason_of(&set).contains("no BTF"), "{}", reason_of(&set));
        assert!(!l.called.load(Ordering::SeqCst));
        assert_eq!(set.report()[0].0, "ebpf.oom");
    }

    #[test]
    fn a_helper_without_cap_bpf_names_the_capability() {
        let s = host(1 << CAP_PERFMON, true, true);
        let set = ProbeSet::attach(&probes(), &s.env, &loader(vec![], None), 200);
        assert_eq!(reason_of(&set), "the helper lacks CAP_BPF");
        let s = host(0, true, true);
        let set = ProbeSet::attach(&probes(), &s.env, &loader(vec![], None), 200);
        assert_eq!(reason_of(&set), "the helper lacks CAP_BPF and CAP_PERFMON");
    }

    #[test]
    fn a_kernel_without_the_tracepoint_says_so() {
        let s = host(BOTH, true, false);
        let set = ProbeSet::attach(&probes(), &s.env, &loader(vec![], None), 200);
        assert!(reason_of(&set).contains("oom:mark_victim is not available"));
    }

    #[test]
    fn a_loader_failure_is_the_kernels_reason_and_does_not_stop_the_set() {
        let s = host(BOTH, true, true);
        let l = loader(vec![], Some("EPERM: operation not permitted (lockdown?)"));
        let set = ProbeSet::attach(&probes(), &s.env, &l, 200);
        assert_eq!(
            reason_of(&set),
            "EPERM: operation not permitted (lockdown?)"
        );
        // The ring still answers.
        let page = set.poll(0, 0);
        assert!(page.events.is_empty() && !page.gap);
    }

    /// 4242 died in a container; the ring buffer bytes are the ones the
    /// program writes, with the current task (777) being someone else.
    fn one_kill() -> Vec<u8> {
        let mut r = spark_pulse_ebpf_common::OomRecord::zeroed();
        r.kind = spark_pulse_ebpf_common::KIND_RECORD;
        r.ktime_ns = 4_000_000_000;
        r.tgid = 777;
        r.tid = 777;
        r.data[8..12].copy_from_slice(&4242i32.to_le_bytes());
        r.as_bytes().to_vec()
    }

    #[test]
    fn a_drain_turns_ring_buffer_bytes_into_sequenced_events() {
        let s = host(BOTH, true, true);
        let l = loader(vec![one_kill(), one_kill()], None);
        let set = ProbeSet::attach(&probes(), &s.env, &l, 200);
        assert!(set.report()[0].1.is_ok());
        let mut resolver = Resolver::new(s.dir.path().join("cg"), s.dir.path().join("proc"));
        set.drain_once(&mut resolver, wall_clock());
        let page = set.poll(0, 0);
        assert_eq!(page.events.len(), 2);
        assert_eq!(page.events[0].kind, "mem.oom_kill");
        assert_eq!(page.events[0].pid, 4242);
        assert_eq!(
            page.events.iter().map(|e| e.seq).collect::<Vec<_>>(),
            vec![1, 2]
        );
        assert_eq!(page.next_cursor, 2);
        // Read from the cursor: nothing new.
        assert!(set.poll(2, 0).events.is_empty());
        assert_eq!(set.poll(1, 0).events.len(), 1);
    }

    struct Flood(usize);

    impl Handle for Flood {
        fn drain(&mut self, _ctx: &mut DrainCtx) -> Vec<HostEvent> {
            (0..self.0).map(|_| HostEvent::default()).collect()
        }
    }

    struct FloodProbe;

    impl Probe for FloodProbe {
        fn name(&self) -> &'static str {
            "flood"
        }
        fn capability(&self) -> &'static str {
            "ebpf.flood"
        }
        fn attach(&self, _: &ProbeEnv, _: &dyn Loader) -> Result<Box<dyn Handle>, String> {
            Ok(Box::new(Flood(500)))
        }
    }

    #[test]
    fn a_probe_over_its_rate_for_ten_seconds_is_detached_with_the_reason() {
        let s = host(BOTH, true, true);
        let set = ProbeSet::attach(
            &[Box::new(FloodProbe) as Box<dyn Probe>],
            &s.env,
            &NoLoader,
            200,
        );
        let mut resolver = Resolver::new(s.dir.path().join("cg"), s.dir.path().join("proc"));
        let t0 = wall_clock();
        let mut at = None;
        for second in 0..15u64 {
            let mut clock = t0;
            clock.now = t0.now + Duration::from_secs(second);
            set.drain_once(&mut resolver, clock);
            if set.report()[0].1.is_err() {
                at = Some(second);
                break;
            }
        }
        let at = at.expect("dropped");
        assert!((9..=10).contains(&at), "dropped at {at}");
        assert!(reason_of(&set).contains("more than 200 events a second for 10 s"));
        // Detached: later passes add nothing.
        let before = set.poll(0, 1000).events.len();
        set.drain_once(&mut resolver, t0);
        assert_eq!(set.poll(0, 1000).events.len(), before);
    }

    #[test]
    fn the_ring_keeps_the_last_thousand_and_says_when_a_reader_missed_some() {
        let mut ring = EventRing::new(RING_CAPACITY);
        for _ in 0..1200 {
            ring.push(HostEvent::default());
        }
        let page = ring.page(0, 1000);
        assert!(page.gap);
        assert_eq!(page.events.len(), 1000);
        assert_eq!(page.events[0].seq, 201);
        let caught_up = ring.page(200, 5);
        assert!(!caught_up.gap);
        assert_eq!(caught_up.next_cursor, 205);
        assert!(!EventRing::new(1000).page(0, 0).gap);
    }

    #[test]
    fn the_capability_mask_is_read_from_the_status_text() {
        assert_eq!(
            effective_capabilities("Name:\tx\nCapEff:\t000000c000000000\n"),
            Some(0xc000000000)
        );
        assert_eq!(effective_capabilities("Name:\tx\n"), None);
    }

    struct Panics;

    impl Handle for Panics {
        fn drain(&mut self, _ctx: &mut DrainCtx) -> Vec<HostEvent> {
            panic!("decoder blew up");
        }
    }

    struct PanicProbe;

    impl Probe for PanicProbe {
        fn name(&self) -> &'static str {
            "panics"
        }
        fn capability(&self) -> &'static str {
            "ebpf.panics"
        }
        fn attach(&self, _: &ProbeEnv, _: &dyn Loader) -> Result<Box<dyn Handle>, String> {
            Ok(Box::new(Panics))
        }
    }

    /// Tests unwind whatever the release does, so it is read where it is set.
    #[test]
    fn the_release_unwinds_or_nothing_here_would_catch_a_panic() {
        let manifest = include_str!("../../Cargo.toml");
        let release = manifest.split("[profile.release]").nth(1).unwrap();
        assert!(release.contains("\npanic = \"unwind\"\n"));
    }

    #[test]
    fn a_probe_that_panics_is_detached_and_hello_stops_claiming_it() {
        let s = host(BOTH, true, true);
        let set = ProbeSet::attach(
            &[
                Box::new(PanicProbe) as Box<dyn Probe>,
                Box::new(FloodProbe) as Box<dyn Probe>,
            ],
            &s.env,
            &NoLoader,
            10_000,
        );
        assert!(set.report().iter().all(|(_, st)| st.is_ok()));
        let mut resolver = Resolver::new(s.dir.path().join("cg"), s.dir.path().join("proc"));
        set.drain_once(&mut resolver, wall_clock());
        let report = set.report();
        let reason = report[0].1.clone().unwrap_err();
        assert!(reason.contains("panicked: decoder blew up"), "{reason}");
        // The other probe is untouched and still delivers.
        assert!(report[1].1.is_ok());
        assert_eq!(set.poll(0, 1000).events.len(), 500);
        // The panicked one is not drained again.
        set.drain_once(&mut resolver, wall_clock());
        assert_eq!(set.poll(0, 1000).events.len(), 1000);
    }

    #[test]
    fn a_dropped_probe_is_attached_again_after_the_cool_down_and_says_so_meanwhile() {
        let s = host(BOTH, true, true);
        let set = ProbeSet::attach(
            &[Box::new(FloodProbe) as Box<dyn Probe>],
            &s.env,
            &NoLoader,
            200,
        );
        let attaches = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let counter = attaches.clone();
        set.set_reattach(
            0,
            Box::new(move || {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(Box::new(Flood(0)) as Box<dyn Handle>)
            }),
        );
        let mut resolver = Resolver::new(s.dir.path().join("cg"), s.dir.path().join("proc"));
        let t0 = wall_clock();
        let at = |secs: u64| {
            let mut c = t0;
            c.now = t0.now + Duration::from_secs(secs);
            c
        };
        let mut dropped_at = None;
        for second in 0..15 {
            set.drain_once(&mut resolver, at(second));
            if set.report()[0].1.is_err() {
                dropped_at = Some(second);
                break;
            }
        }
        let dropped_at = dropped_at.expect("dropped");
        let reason = reason_of(&set);
        assert!(reason.contains("60 s cool-down"), "{reason}");
        // Still off a moment before the cool-down ends.
        set.drain_once(&mut resolver, at(dropped_at + 59));
        assert!(set.report()[0].1.is_err());
        assert_eq!(attaches.load(std::sync::atomic::Ordering::SeqCst), 0);
        // After it: attached again, and the capability is back.
        set.drain_once(&mut resolver, at(dropped_at + 61));
        assert!(set.report()[0].1.is_ok());
        assert_eq!(attaches.load(std::sync::atomic::Ordering::SeqCst), 1);
    }

    #[test]
    fn a_reattach_that_fails_keeps_the_probe_off_and_names_the_next_attempt() {
        let s = host(BOTH, true, true);
        let set = ProbeSet::attach(
            &[Box::new(FloodProbe) as Box<dyn Probe>],
            &s.env,
            &NoLoader,
            200,
        );
        set.set_reattach(0, Box::new(|| Err("EPERM".to_string())));
        let mut resolver = Resolver::new(s.dir.path().join("cg"), s.dir.path().join("proc"));
        let t0 = wall_clock();
        let at = |secs: u64| {
            let mut c = t0;
            c.now = t0.now + Duration::from_secs(secs);
            c
        };
        for second in 0..12 {
            set.drain_once(&mut resolver, at(second));
        }
        set.drain_once(&mut resolver, at(100));
        let reason = reason_of(&set);
        assert!(
            reason.contains("EPERM") && reason.contains("next attempt is in 60 s"),
            "{reason}"
        );
    }

    #[test]
    fn a_cursor_at_the_end_of_the_range_does_not_overflow() {
        let mut ring = EventRing::new(RING_CAPACITY);
        ring.push(HostEvent::default());
        assert!(ring.page(u64::MAX, 0).events.is_empty());
    }

    /// A handle with no descriptor: only the timer ever drains it.
    struct Counting(Arc<std::sync::atomic::AtomicUsize>);

    impl Handle for Counting {
        fn drain(&mut self, _ctx: &mut DrainCtx) -> Vec<HostEvent> {
            self.0.fetch_add(1, Ordering::SeqCst);
            Vec::new()
        }
    }

    struct CountingProbe(Arc<std::sync::atomic::AtomicUsize>);

    impl Probe for CountingProbe {
        fn name(&self) -> &'static str {
            "counting"
        }
        fn capability(&self) -> &'static str {
            "ebpf.counting"
        }
        fn attach(&self, _: &ProbeEnv, _: &dyn Loader) -> Result<Box<dyn Handle>, String> {
            Ok(Box::new(Counting(Arc::clone(&self.0))))
        }
    }

    #[test]
    fn the_drain_thread_wakes_on_a_timeout_even_with_empty_rings_and_no_descriptor() {
        // Held to READ_EVERY at compile time as well (see IDLE_WAKE).
        assert!(IDLE_WAKE <= reclaim::READ_EVERY);
        let s = host(BOTH, true, true);
        let count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let set = ProbeSet::attach(
            &[Box::new(CountingProbe(Arc::clone(&count))) as Box<dyn Probe>],
            &s.env,
            &NoLoader,
            200,
        );
        set.spawn_drain(Resolver::new(
            s.dir.path().join("cg"),
            s.dir.path().join("proc"),
        ));
        // Nothing is ever readable, and the thread still comes round again.
        let began = Instant::now();
        while count.load(Ordering::SeqCst) < 2 && began.elapsed() < Duration::from_secs(6) {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(count.load(Ordering::SeqCst) >= 2, "the drain never woke");
    }

    struct Quiet(Vec<reclaim::HistCell>);

    impl RingSource for Quiet {
        fn next_record(&mut self) -> Option<Vec<u8>> {
            None
        }
    }

    impl reclaim::StallSource for Quiet {
        fn set_threshold_ns(&mut self, _: u64) -> Result<(), String> {
            Ok(())
        }
        fn take_histograms(&mut self) -> Vec<reclaim::HistCell> {
            std::mem::take(&mut self.0)
        }
    }

    struct QuietLoader(Vec<reclaim::HistCell>);

    impl Loader for QuietLoader {
        fn load_oom(&self, _: Option<&btf::VictimOffsets>) -> Result<Box<dyn RingSource>, String> {
            Err("not under test".to_string())
        }
        fn load_reclaim(&self, _: &reclaim::Plan) -> Result<Box<dyn reclaim::StallSource>, String> {
            Ok(Box::new(Quiet(self.0.clone())))
        }
    }

    #[test]
    fn a_histogram_is_flushed_by_the_timer_with_nothing_in_the_ring() {
        let s = host(BOTH, true, true);
        for (category, name) in [reclaim::RECLAIM_BEGIN, reclaim::RECLAIM_END] {
            let d = s.env.tracefs[0].join("events").join(category).join(name);
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(
                d.join("format"),
                "field:int order;\toffset:8;\tsize:4;\tsigned:1;\n",
            )
            .unwrap();
        }
        let cgroup = 77;
        let cells = vec![reclaim::HistCell {
            cgroup_id: cgroup,
            kind: spark_pulse_ebpf_common::STALL_RECLAIM,
            bucket: 3,
            value: 2,
        }];
        let set = ProbeSet::attach(
            &[Box::new(reclaim::ReclaimProbe {
                shared: reclaim::StallShared::new(),
            }) as Box<dyn Probe>],
            &s.env,
            &QuietLoader(cells),
            200,
        );
        set.spawn_drain(Resolver::new(
            s.dir.path().join("cg"),
            s.dir.path().join("proc"),
        ));
        let began = Instant::now();
        loop {
            // The host's own cgroup (no container) is still a summary.
            if set
                .stall_summaries(0)
                .map(|v| !v.is_empty())
                .unwrap_or(false)
            {
                break;
            }
            assert!(
                began.elapsed() < Duration::from_secs(6),
                "the histogram was never read"
            );
            std::thread::sleep(Duration::from_millis(50));
        }
    }
}
