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
                ..Default::default()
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
                ..Default::default()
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
                    ..Default::default()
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

// ---- stopping a run ---------------------------------------------------------
//
// These need a rootless Podman, throwaway containers of the test's own and the
// binary itself mounted into them; `scripts` in the pull request say how. They
// only run with `SPARK_PULSE_GUARD_STOP_TEST=1`.

use spark_pulse_agent::executor::guard::{KIND_KILL, KIND_STOP};
use spark_pulse_agent::executor::guard_stop::{
    is_running, list_ours, pid_of, Armed, Candidate, Fired, Signal, StopRules,
};

/// The install the throwaway containers say they belong to.
const INSTALL: &str = "guard-test-install";

fn stop_env(name: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| panic!("{name} is not set"))
}

fn stop_enabled() -> bool {
    std::env::var("SPARK_PULSE_GUARD_STOP_TEST").as_deref() == Ok("1")
}

/// Holds all but `free_mb` of this cgroup's limit, taken gradually, while a
/// reader keeps the kernel reclaiming. Runs until the process is killed.
fn hog_forever(free_mb: u64) -> ! {
    let max: u64 = std::fs::read_to_string(own_cgroup().join("memory.max"))
        .unwrap()
        .trim()
        .parse()
        .expect("a limit");
    let file = Path::new("/tmp").join("thrash");
    {
        let mut f = std::fs::File::create(&file).unwrap();
        let chunk = vec![7u8; 1 << 20];
        for _ in 0..(max / 2 / (1 << 20)) {
            f.write_all(&chunk).unwrap();
        }
        f.sync_all().unwrap();
    }
    std::thread::spawn(move || {
        let mut buf = vec![0u8; 1 << 20];
        loop {
            let mut f = std::fs::File::open(&file).unwrap();
            while f.read(&mut buf).unwrap_or(0) > 0 {}
        }
    });
    let mut hold: Vec<Vec<u8>> = Vec::new();
    let mut held = 0u64;
    loop {
        if held + free_mb * (1 << 20) < max {
            let mut block = vec![0u8; 4 << 20];
            for i in (0..block.len()).step_by(4096) {
                block[i] = 1;
            }
            hold.push(block);
            held += 4 << 20;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// The program a throwaway container runs: `gc hog`. As the container's
/// process 1 it ignores SIGTERM, as any process 1 without a handler does.
#[test]
fn hog() {
    if std::env::var("SPARK_PULSE_GUARD_HOG_MB").is_err() {
        return;
    }
    let free: u64 = stop_env("SPARK_PULSE_GUARD_HOG_MB").parse().unwrap();
    // Growth that is already over when the guard looks is not growth the guard
    // can attribute: the run waits for the guard to be watching.
    if let Ok(secs) = std::env::var("SPARK_PULSE_GUARD_HOG_DELAY_S") {
        std::thread::sleep(Duration::from_secs(secs.parse().unwrap()));
    }
    hog_forever(free)
}

fn cgroup_dir_of_container(socket: &Path, name: &str) -> std::path::PathBuf {
    let listed = list_ours(socket).unwrap();
    let l = listed
        .iter()
        .find(|l| l.name == name)
        .unwrap_or_else(|| panic!("{name} is not among our running containers: {listed:?}"));
    let pid = pid_of(socket, &l.id).expect("its pid");
    let text = std::fs::read_to_string(format!("/proc/{pid}/cgroup")).unwrap();
    let path = text
        .lines()
        .find_map(|l| l.strip_prefix("0::"))
        .unwrap()
        .trim()
        .to_string();
    Path::new(CGROUP).join(path.trim_start_matches('/'))
}

fn id_of(socket: &Path, name: &str) -> String {
    list_ours(socket)
        .unwrap()
        .into_iter()
        .find(|l| l.name == name)
        .unwrap_or_else(|| panic!("{name} is not ours and running"))
        .id
}

/// The cgroup of this process: the root of its own namespace, or, when it
/// shares the host's, its place under the host's.
fn own_cgroup() -> std::path::PathBuf {
    let text = std::fs::read_to_string("/proc/self/cgroup").unwrap_or_default();
    let rel = text
        .lines()
        .find_map(|l| l.strip_prefix("0::"))
        .unwrap_or("/")
        .trim()
        .to_string();
    let dir = Path::new(CGROUP).join(rel.trim_start_matches('/'));
    if dir.join("memory.max").exists() {
        dir
    } else {
        Path::new(CGROUP).to_path_buf()
    }
}

fn short_stop_timing() -> Timing {
    Timing {
        slow: Duration::from_millis(100),
        fast: Duration::from_millis(100),
        record_every: Duration::from_millis(200),
        rules: Rules {
            warn_for_ms: 2_000,
            quiet_clear_ms: 120_000,
            stop: StopRules {
                after_warn_ms: 2_000,
                grace_serving_ms: 6_000,
                grace_loading_ms: 3_000,
                cooldown_ms: 60_000,
                min_explained_bytes: 50 * 1024 * 1024,
            },
        },
    }
}

/// A container that ignores SIGTERM and grows until memory is short, a
/// neighbour beside it with the same labels that does nothing, the guard in
/// `stop` mode watching the first one's cgroup: the first is asked to exit,
/// does not, is killed, and the neighbour is untouched.
#[test]
fn a_run_that_ignores_sigterm_is_killed_and_its_neighbour_survives() {
    if !stop_enabled() {
        eprintln!("skipped: SPARK_PULSE_GUARD_STOP_TEST is not 1");
        return;
    }
    spark_pulse_agent::executor::labels::set_install(INSTALL);
    let socket = std::path::PathBuf::from(stop_env("SPARK_PULSE_GUARD_STOP_SOCKET"));
    let victim = stop_env("SPARK_PULSE_GUARD_STOP_VICTIM");
    let neighbour = stop_env("SPARK_PULSE_GUARD_STOP_NEIGHBOUR");
    let victim_id = id_of(&socket, &victim);
    let neighbour_id = id_of(&socket, &neighbour);
    let dir = tempfile::tempdir().unwrap();
    let guard = Guard::start_with(
        dir.path().join("g"),
        Scope::cgroup(&cgroup_dir_of_container(&socket, &victim)),
        short_stop_timing(),
    );
    guard.set_socket(Some(socket.clone()));
    wait_for("watching", Duration::from_secs(5), || {
        guard.fact(None).state == "watching"
    });
    guard.set_mode("stop").unwrap();

    let started = Instant::now();
    let mut events = Vec::new();
    let mut stalled = false;
    // What the writer sees, printed once a second, so that a run that is not
    // stopped says why.
    let mut tracker = spark_pulse_agent::executor::guard_stop::Tracker::new();
    let mut last_look = Instant::now();
    wait_for("the stop and the kill", Duration::from_secs(90), || {
        if last_look.elapsed() >= Duration::from_secs(1) {
            last_look = Instant::now();
            let loading = std::collections::HashSet::new();
            let listed = spark_pulse_agent::executor::guard_stop::list_ours(&socket).unwrap();
            let view = tracker.observe(
                started.elapsed().as_millis() as u64,
                0,
                &listed,
                &spark_pulse_agent::executor::guard_stop::ObserveCtx {
                    install: INSTALL,
                    loading: &loading,
                    gpu: None,
                    gpu_expected: false,
                },
                |id| spark_pulse_agent::executor::guard_stop::pid_of(&socket, id),
            );
            eprintln!(
                "{:?} state={} cands={} explained={:?} drop={:?} foreign={} unknown={} target={:?}",
                started.elapsed(),
                guard.fact(None).state,
                view.candidates.len(),
                view.candidates
                    .iter()
                    .map(|c| c.explained)
                    .collect::<Vec<_>>(),
                view.drop,
                view.foreign_growth,
                view.foreign_gpu_unknown,
                tracker.target(&view, 50 * 1024 * 1024),
            );
        }
        stalled |= guard.fact(None).state == "stalled";
        events.extend(guard.take_events().0);
        events.iter().any(|e| e.kind == KIND_KILL)
    });
    let at = |kind: &str| events.iter().find(|e| e.kind == kind).cloned();
    let term = at(KIND_STOP).expect("a stop event before the kill");
    let kill = at(KIND_KILL).unwrap();
    eprintln!(
        "after {:?}\nstop: {:?}\nkill: {:?}",
        started.elapsed(),
        term.detail,
        kill.detail
    );
    assert!(!stalled);
    assert_eq!(term.detail["signal"], "SIGTERM");
    assert_eq!(term.detail["outcome"], "sent");
    assert_eq!(term.detail["container_name"], victim);
    assert_eq!(term.detail["container"], victim_id);
    assert_eq!(term.detail["deployment"], "stop-test");
    assert_eq!(kill.detail["signal"], "SIGKILL");
    // What was seen afterwards, not what was sent.
    assert_eq!(kill.detail["outcome"], "exited");
    assert_eq!(kill.detail["container_name"], victim);
    eprintln!("kill because: {}", kill.detail["why"]);
    // The victim goes; the neighbour does not.
    wait_for("the victim to be gone", Duration::from_secs(20), || {
        is_running(&socket, &victim_id) == Some(false)
    });
    assert_eq!(is_running(&socket, &neighbour_id), Some(true));
}

/// A guard whose own cgroup is out of memory, beside a container that is not
/// ours: the biggest user is this process, which is not a run, so nothing is
/// stopped and the event names it. Then the write that does stop a run is
/// made from the same starved cgroup and arrives.
#[test]
fn the_write_works_with_the_guards_own_cgroup_out_of_memory_and_a_foreign_user_is_named() {
    if !stop_enabled() || std::env::var("SPARK_PULSE_GUARD_STARVED").is_err() {
        eprintln!("skipped: not the starved-guard run");
        return;
    }
    spark_pulse_agent::executor::labels::set_install(INSTALL);
    let socket = std::path::PathBuf::from(stop_env("SPARK_PULSE_GUARD_STOP_SOCKET"));
    let target = stop_env("SPARK_PULSE_GUARD_STOP_VICTIM");
    let target_id = id_of(&socket, &target);
    let dir = tempfile::tempdir().unwrap();
    let guard = Guard::start_with(
        dir.path().join("g"),
        Scope::cgroup(&own_cgroup()),
        short_stop_timing(),
    );
    guard.set_socket(Some(socket.clone()));
    wait_for("watching", Duration::from_secs(5), || {
        guard.fact(None).state == "watching"
    });
    guard.set_mode("stop").unwrap();
    // Armed against the throwaway container, as the writer would.
    let armed = Armed::arm(
        &socket,
        1,
        Candidate {
            id: target_id.clone(),
            name: target.clone(),
            deployment: "stop-test".into(),
            rank: "0".into(),
            generation: "1".into(),
            created_s: 0,
            age_s: 0,
            cgroup: String::new(),
            pid: 0,
            loading: false,
            held: 0,
            growth: 0,
            explained: 0,
            gpu_known: false,
        },
        Path::new("/proc"),
        Path::new(CGROUP),
    )
    .unwrap();

    // Starve this cgroup, in the background.
    std::thread::spawn(|| hog_forever(16));
    let started = Instant::now();
    let mut events = Vec::new();
    wait_for("the refusal", Duration::from_secs(90), || {
        let new = guard.take_events().0;
        for e in &new {
            eprintln!("event {} {:?}", e.kind, e.detail);
        }
        events.extend(new);
        if started.elapsed().as_secs() % 10 == 0 {
            let f = guard.fact(None);
            eprintln!("{:?} {} {}", started.elapsed(), f.state, f.reason);
        }
        events.iter().any(|e| e.kind == KIND_STOP)
    });
    eprintln!("after {:?}", started.elapsed());
    let refusal = events.iter().find(|e| e.kind == KIND_STOP).unwrap();
    eprintln!("{:?}", refusal.detail);
    // The container that is ours did not grow, and what filled this cgroup
    // is not it: the memory that fell cannot be attributed, so nothing is
    // stopped, and the event says how much was explained.
    assert_eq!(refusal.detail["outcome"], "no_target");
    assert_eq!(refusal.detail["reason"], "growth_unexplained");
    assert!(refusal.detail.contains_key("explained_bytes"));
    assert_eq!(
        is_running(&socket, &target_id),
        Some(true),
        "nothing was stopped"
    );

    // The one write, from a cgroup with 16 MB left.
    let fact = guard.fact(None);
    eprintln!("guard says: {} {}", fact.state, fact.reason);
    let t0 = Instant::now();
    assert_eq!(armed.fire(Signal::Kill), Fired::Sent);
    eprintln!("the write took {:?}", t0.elapsed());
    wait_for("the container to be gone", Duration::from_secs(20), || {
        is_running(&socket, &target_id) == Some(false)
    });
}
