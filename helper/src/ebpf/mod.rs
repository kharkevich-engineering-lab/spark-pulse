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
//! Probes live in this module, one file each: [`oom`] is the first. The others
//! (reclaim and compaction stalls #256, RDMA registration failures #257) add a
//! file and one line in [`ProbeSet::host`].

pub mod cgroup;
pub mod guard;
#[cfg(target_os = "linux")]
pub mod loader;
pub mod oom;

use crate::proto::{HelperEvents, HostEvent};
use cgroup::Resolver;
use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Events the helper keeps for a reader that is behind.
pub const RING_CAPACITY: usize = 1000;
/// Events one `PollEvents` answers when the caller names no `max`.
pub const DEFAULT_PAGE: usize = 100;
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
    /// Load, attach `oom:mark_victim` and return its ring buffer.
    fn load_oom(&self) -> Result<Box<dyn RingSource>, String>;
}

/// A BPF ring buffer, read a record at a time.
pub trait RingSource: Send {
    fn next_record(&mut self) -> Option<Vec<u8>>;
}

/// What a drain has at hand.
pub struct DrainCtx<'a> {
    pub resolver: &'a mut Resolver,
    pub clock: oom::Clock,
}

/// An attached probe.
pub trait Handle: Send {
    /// Everything the probe's ring buffer holds now, as events (no `seq`).
    fn drain(&mut self, ctx: &mut DrainCtx) -> Vec<HostEvent>;
}

/// One kind of probe.
pub trait Probe {
    fn name(&self) -> &'static str;
    /// The label reported in `HelloReply`: `ebpf.<name>`.
    fn capability(&self) -> &'static str;
    /// Attach, or say why not. Never panics and never stops the helper.
    fn attach(&self, env: &ProbeEnv, loader: &dyn Loader) -> Result<Box<dyn Handle>, String>;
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
        let gap = oldest.is_some_and(|o| after_cursor + 1 < o);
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

struct Slot {
    name: &'static str,
    capability: &'static str,
    status: Result<(), String>,
    handle: Option<Box<dyn Handle>>,
    guard: guard::RateGuard,
}

struct Inner {
    ring: EventRing,
    slots: Vec<Slot>,
}

/// Every probe of one `serve` process, and the ring they feed.
pub struct ProbeSet {
    inner: Mutex<Inner>,
}

impl ProbeSet {
    /// No probes: the ring exists and stays empty. What a `Server` starts with,
    /// and what the `actions` and `caches` units have.
    pub fn empty() -> Arc<ProbeSet> {
        Self::attach(&[], &ProbeEnv::host(), &NoLoader, guard::DEFAULT_LIMIT)
    }

    /// The real host: every probe, attached once, then drained on a thread.
    pub fn host() -> Arc<ProbeSet> {
        let env = ProbeEnv::host();
        let probes: Vec<Box<dyn Probe>> = vec![Box::new(oom::OomProbe)];
        #[cfg(target_os = "linux")]
        let loader = loader::AyaLoader;
        #[cfg(not(target_os = "linux"))]
        let loader = NoLoader;
        let set = Self::attach(&probes, &env, &loader, guard::DEFAULT_LIMIT);
        set.spawn_drain(Resolver::host());
        set
    }

    /// Attach each probe, keeping the reason for any that cannot.
    pub fn attach(
        probes: &[Box<dyn Probe>],
        env: &ProbeEnv,
        loader: &dyn Loader,
        limit: u32,
    ) -> Arc<ProbeSet> {
        let slots = probes
            .iter()
            .map(|p| {
                let (status, handle) = match p.attach(env, loader) {
                    Ok(handle) => (Ok(()), Some(handle)),
                    Err(reason) => {
                        eprintln!(
                            "spark-pulse-helper: {} unavailable: {reason}",
                            p.capability()
                        );
                        (Err(reason), None)
                    }
                };
                Slot {
                    name: p.name(),
                    capability: p.capability(),
                    status,
                    handle,
                    guard: guard::RateGuard::new(limit),
                }
            })
            .collect();
        Arc::new(ProbeSet {
            inner: Mutex::new(Inner {
                ring: EventRing::new(RING_CAPACITY),
                slots,
            }),
        })
    }

    fn spawn_drain(self: &Arc<Self>, mut resolver: Resolver) {
        let set = Arc::clone(self);
        std::thread::spawn(move || loop {
            std::thread::sleep(DRAIN_EVERY);
            set.drain_once(&mut resolver, wall_clock());
        });
    }

    /// One pass over every live probe. A probe over its rate is detached and
    /// reported from then on; its events of this pass are dropped with it.
    pub fn drain_once(&self, resolver: &mut Resolver, clock: oom::Clock) {
        let Ok(mut inner) = self.inner.lock() else {
            return;
        };
        let Inner { ring, slots } = &mut *inner;
        for slot in slots.iter_mut() {
            let Some(handle) = slot.handle.as_mut() else {
                continue;
            };
            let mut ctx = DrainCtx { resolver, clock };
            let events = handle.drain(&mut ctx);
            match slot.guard.record(clock.now, events.len() as u32) {
                Ok(()) => events.into_iter().for_each(|e| ring.push(e)),
                Err(reason) => {
                    eprintln!(
                        "spark-pulse-helper: {} {reason}; the probe is detached",
                        slot.capability
                    );
                    slot.status = Err(reason);
                    slot.handle = None;
                }
            }
        }
    }

    /// `(capability, ok or the reason)` for every probe, for `Hello`.
    pub fn report(&self) -> Vec<(&'static str, Result<(), String>)> {
        self.inner
            .lock()
            .map(|i| {
                i.slots
                    .iter()
                    .map(|s| (s.capability, s.status.clone()))
                    .collect()
            })
            .unwrap_or_default()
    }

    /// The names of the probes, for tests and logs.
    pub fn names(&self) -> Vec<&'static str> {
        self.inner
            .lock()
            .map(|i| i.slots.iter().map(|s| s.name).collect())
            .unwrap_or_default()
    }

    pub fn poll(&self, after_cursor: u64, max: u32) -> HelperEvents {
        match self.inner.lock() {
            Ok(inner) => inner.ring.page(after_cursor, max),
            Err(_) => EventRing::new(RING_CAPACITY).page(after_cursor, max),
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
    fn load_oom(&self) -> Result<Box<dyn RingSource>, String> {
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
        fn load_oom(&self) -> Result<Box<dyn RingSource>, String> {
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
        let mut out = Vec::new();
        out.extend_from_slice(&4_000_000_000u64.to_le_bytes());
        out.extend_from_slice(&777u32.to_le_bytes());
        out.extend_from_slice(&777u32.to_le_bytes());
        out.extend_from_slice(&0u64.to_le_bytes());
        let mut data = vec![0u8; oom::DATA_LEN];
        data[8..12].copy_from_slice(&4242i32.to_le_bytes());
        out.extend_from_slice(&data);
        out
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
}
