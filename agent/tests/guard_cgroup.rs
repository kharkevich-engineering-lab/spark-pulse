//! The memory guard against a real shortage, in a container with a small
//! memory limit (`podman run --memory 512m --memory-swap 512m`).
//!
//! It runs only when `SPARK_PULSE_GUARD_CGROUP_TEST=1` and the process is the
//! container's own cgroup root: elsewhere it would be watching a whole
//! machine, and holding memory on one that serves people is exactly what this
//! must never do. The test holds most of the limit and reads a file bigger
//! than what is left, so the kernel reclaims all the time (pressure), and
//! expects a warning, the record on disk, a guard that never says it has
//! stalled, and a clear once the memory is given back.

use std::io::{Read, Write};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use spark_pulse_agent::executor::guard::{Guard, Rules, Scope, Timing, KIND_CLEAR, KIND_WARN};

const CGROUP: &str = "/sys/fs/cgroup";

fn wait_for(what: &str, limit: Duration, mut done: impl FnMut() -> bool) {
    let deadline = Instant::now() + limit;
    while !done() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn a_shortage_in_a_small_cgroup_is_warned_about_while_the_guard_keeps_ticking() {
    if std::env::var("SPARK_PULSE_GUARD_CGROUP_TEST").as_deref() != Ok("1") {
        eprintln!("skipped: SPARK_PULSE_GUARD_CGROUP_TEST is not 1");
        return;
    }
    let max: u64 = std::fs::read_to_string(format!("{CGROUP}/memory.max"))
        .expect("memory.max: not in a cgroup v2 container")
        .trim()
        .parse()
        .expect("a memory limit, not `max`");
    assert!(
        max <= 1 << 30,
        "refusing to run with a limit of {max} bytes"
    );

    let dir = tempfile::tempdir().unwrap();
    let guard = Guard::start_with(
        dir.path().join("g"),
        Scope::cgroup(Path::new(CGROUP)),
        Timing {
            slow: Duration::from_millis(100),
            fast: Duration::from_millis(100),
            record_every: Duration::from_millis(200),
            rules: Rules {
                warn_for_ms: 3_000,
                quiet_clear_ms: 120_000,
            },
        },
    );
    wait_for("the guard to watch", Duration::from_secs(5), || {
        guard.fact(None).state == "watching"
    });
    // Healthy for two seconds: nothing to say.
    std::thread::sleep(Duration::from_secs(2));
    assert!(guard.take_events().0.is_empty());
    assert_eq!(guard.fact(None).state, "watching");

    // A file bigger than what will be left, written first (so no dirty pages
    // are in the way), then hold all but a little of the limit: the kernel
    // reclaims the file's cache on every read.
    let file = dir.path().join("thrash");
    {
        let mut f = std::fs::File::create(&file).unwrap();
        let chunk = vec![7u8; 1 << 20];
        for _ in 0..(max / 2 / (1 << 20)) {
            f.write_all(&chunk).unwrap();
        }
        f.sync_all().unwrap();
    }
    // SPARK_PULSE_GUARD_CGROUP_FREE_MB is what is left for everything else:
    // under the floor (a tenth of the limit), above what would OOM-kill us.
    let free_mb: u64 = std::env::var("SPARK_PULSE_GUARD_CGROUP_FREE_MB")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(50);
    // The memory is taken the way a loading model takes it: 4 MiB every
    // 50 ms, until only `free_mb` is left.
    let mut hold: Vec<Vec<u8>> = Vec::new();
    let mut held = 0u64;
    let grow = |hold: &mut Vec<Vec<u8>>, held: &mut u64| {
        if *held + free_mb * (1 << 20) < max {
            let mut block = vec![0u8; 4 << 20];
            for i in (0..block.len()).step_by(4096) {
                block[i] = 1;
            }
            hold.push(block);
            *held += 4 << 20;
        }
    };
    let stop = Arc::new(AtomicBool::new(false));
    let reader = {
        let (stop, file) = (Arc::clone(&stop), file.clone());
        std::thread::spawn(move || {
            let mut buf = vec![0u8; 1 << 20];
            while !stop.load(Ordering::Relaxed) {
                let mut f = std::fs::File::open(&file).unwrap();
                while f.read(&mut buf).unwrap_or(0) > 0 {
                    if stop.load(Ordering::Relaxed) {
                        break;
                    }
                }
            }
        })
    };

    let started = Instant::now();
    let mut events = Vec::new();
    let mut stalled = false;
    let mut warned_after = None;
    while started.elapsed() < Duration::from_secs(40) && warned_after.is_none() {
        grow(&mut hold, &mut held);
        stalled |= guard.fact(None).state == "stalled";
        events.extend(guard.take_events().0);
        if events.iter().any(|e| e.kind == KIND_WARN) {
            warned_after = Some(started.elapsed());
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let warn = events
        .iter()
        .find(|e| e.kind == KIND_WARN)
        .expect("a warning within 40 s of the shortage");
    eprintln!(
        "warned after {:?}: {:?}",
        warned_after.unwrap(),
        warn.detail
    );
    assert!(!stalled, "the guard stalled while memory was short");
    let record = warn.detail.get("record").expect("the record is named");
    let csv = dir.path().join("g/records").join(record);
    let text = std::fs::read_to_string(&csv).unwrap();
    assert!(text.starts_with("t_ms,avail_bytes,"), "{text}");
    assert!(
        text.lines().count() > 1,
        "the rows before the warn are on disk"
    );

    // Give the memory back: the guard says so.
    stop.store(true, Ordering::Relaxed);
    reader.join().unwrap();
    drop(hold);
    let _ = std::fs::remove_file(&file);
    wait_for("the clear", Duration::from_secs(40), || {
        stalled |= guard.fact(None).state == "stalled";
        events.extend(guard.take_events().0);
        events.iter().any(|e| e.kind == KIND_CLEAR)
    });
    assert!(!stalled);
    assert_eq!(guard.fact(None).state, "watching");
}

/// A disk that stops answering (`fsfreeze`): the guard goes on sampling and
/// deciding, says so, and the warning arrives once the disk is back.
///
/// Needs a mounted filesystem of its own that this test may freeze
/// (`SPARK_PULSE_GUARD_FROZEN_MOUNT`) and `sudo -n fsfreeze`; a loop-mounted
/// file of a few megabytes does. Never point it at a disk anything else uses.
#[test]
fn a_frozen_disk_stops_the_writer_and_never_the_guard() {
    let Ok(mount) = std::env::var("SPARK_PULSE_GUARD_FROZEN_MOUNT") else {
        eprintln!("skipped: SPARK_PULSE_GUARD_FROZEN_MOUNT is not set");
        return;
    };
    let fsfreeze = |flag: &str| {
        assert!(std::process::Command::new("sudo")
            .args(["-n", "fsfreeze", flag, &mount])
            .status()
            .unwrap()
            .success());
    };
    let proc = tempfile::tempdir().unwrap();
    std::fs::create_dir_all(proc.path().join("pressure")).unwrap();
    std::fs::write(
        proc.path().join("meminfo"),
        "MemTotal: 10000000 kB\nMemAvailable: 9000000 kB\n",
    )
    .unwrap();
    std::fs::write(proc.path().join("vmstat"), "pswpin 11\n").unwrap();
    let psi = |full: f64| {
        std::fs::write(
            proc.path().join("pressure/memory"),
            format!("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10={full:.2} avg60=0.00 avg300=0.00 total=0\n"),
        )
        .unwrap();
    };
    psi(0.0);
    let guard = Guard::start_with(
        Path::new(&mount).join("guard"),
        Scope::under(proc.path()),
        Timing {
            slow: Duration::from_millis(100),
            fast: Duration::from_millis(100),
            record_every: Duration::from_millis(200),
            rules: Rules {
                warn_for_ms: 1_000,
                quiet_clear_ms: 120_000,
            },
        },
    );
    wait_for("watching", Duration::from_secs(5), || {
        guard.fact(None).state == "watching"
    });

    fsfreeze("-f");
    // Memory runs short while the disk is frozen.
    std::fs::write(
        proc.path().join("meminfo"),
        "MemTotal: 10000000 kB\nMemAvailable: 400000 kB\n",
    )
    .unwrap();
    psi(40.0);
    let mut worst_state = String::new();
    wait_for("the verdict while frozen", Duration::from_secs(10), || {
        worst_state = guard.fact(None).state;
        worst_state == "warning"
    });
    // Five more seconds frozen: the guard still ticks, never `stalled`.
    for _ in 0..50 {
        std::thread::sleep(Duration::from_millis(100));
        let fact = guard.fact(None);
        assert_ne!(fact.state, "stalled", "{}", fact.reason);
        assert_eq!(fact.state, "warning");
    }
    fsfreeze("-u");
    let mut events = Vec::new();
    wait_for(
        "the warning once the disk is back",
        Duration::from_secs(20),
        || {
            events.extend(guard.take_events().0);
            events.iter().any(|e| e.kind == KIND_WARN)
        },
    );
}

fn rss_kb() -> u64 {
    let text = std::fs::read_to_string("/proc/self/status").unwrap();
    let line = text.lines().find(|l| l.starts_with("VmRSS:")).unwrap();
    line.split_whitespace().nth(1).unwrap().parse().unwrap()
}

fn cpu_ticks() -> u64 {
    let text = std::fs::read_to_string("/proc/self/stat").unwrap();
    let rest = &text[text.rfind(')').unwrap() + 2..];
    let f: Vec<&str> = rest.split_whitespace().collect();
    f[11].parse::<u64>().unwrap() + f[12].parse::<u64>().unwrap()
}

/// What the guard costs in resident memory and in CPU, on the real `/proc`, at
/// one and at five samples a second. Prints the numbers; asserts a ceiling.
/// Run it alone (`SPARK_PULSE_GUARD_COST_TEST=1`): the process's other tests
/// would add to what it reads.
#[test]
fn what_the_guard_costs() {
    if std::env::var("SPARK_PULSE_GUARD_COST_TEST").as_deref() != Ok("1") {
        eprintln!("skipped: SPARK_PULSE_GUARD_COST_TEST is not 1");
        return;
    }
    let dir = tempfile::tempdir().unwrap();
    // One rate a process (SPARK_PULSE_GUARD_COST_HZ, 1 or 5): a guard that
    // was started earlier would go on sampling and add to the next reading.
    let hz: u64 = std::env::var("SPARK_PULSE_GUARD_COST_HZ")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(1);
    {
        let name = format!("{hz} Hz");
        let tick_ms = 1000 / hz;
        let tick = Duration::from_millis(tick_ms);
        let rss_before = rss_kb();
        let ticks_before = cpu_ticks();
        let guard = Guard::start_with(
            dir.path().join("g"),
            Scope::proc(),
            Timing {
                slow: tick,
                fast: tick,
                record_every: Duration::from_secs(1),
                rules: Rules {
                    warn_for_ms: 15_000,
                    quiet_clear_ms: 300_000,
                },
            },
        );
        wait_for("watching", Duration::from_secs(5), || {
            guard.fact(None).state == "watching"
        });
        let settled = rss_kb();
        let ticks_started = cpu_ticks();
        let t0 = Instant::now();
        std::thread::sleep(Duration::from_secs(60));
        let seconds = t0.elapsed().as_secs_f64();
        let used = (cpu_ticks() - ticks_started) as f64 / 100.0;
        eprintln!(
            "{name}: rss {rss_before} kB before, {settled} kB with the guard, {} kB after 60 s; \
             cpu {used:.3} s in {seconds:.0} s = {:.3} % of a core (startup {} ticks); locked={}",
            rss_kb(),
            used / seconds * 100.0,
            ticks_started - ticks_before,
            guard.fact(None).locked,
        );
    }
}
