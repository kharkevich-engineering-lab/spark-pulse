//! What the memory guard costs in warn mode and in off mode: CPU of the whole
//! process and requests the writer makes to the container runtime, over a
//! stretch of time on a node whose memory is not short.
//!
//! Runs only when `SPARK_PULSE_GUARD_LOAD_TEST=1`, with the runtime's socket in
//! `SPARK_PULSE_GUARD_LOAD_SOCKET` and the length in `SPARK_PULSE_GUARD_LOAD_SECS`.
//! The socket is reached through a counting relay, so a request is counted
//! without the guard knowing. Prints the figures; asserts only that `off` makes
//! no request.

use std::io::{Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use spark_pulse_agent::executor::guard::{Guard, Scope};

fn cpu_seconds() -> f64 {
    let stat = std::fs::read_to_string("/proc/self/stat").unwrap();
    let after = &stat[stat.rfind(')').unwrap() + 2..];
    let f: Vec<&str> = after.split_whitespace().collect();
    // utime and stime are fields 14 and 15 of the line, 12 and 13 here.
    let ticks: u64 = f[11].parse::<u64>().unwrap() + f[12].parse::<u64>().unwrap();
    // SAFETY: a plain libc call.
    let hz = unsafe { libc::sysconf(libc::_SC_CLK_TCK) } as f64;
    ticks as f64 / hz
}

fn relay(real: PathBuf, at: PathBuf, count: Arc<AtomicU64>) {
    let listener = UnixListener::bind(&at).unwrap();
    std::thread::spawn(move || {
        for client in listener.incoming().flatten() {
            count.fetch_add(1, Ordering::Relaxed);
            let Ok(upstream) = UnixStream::connect(&real) else {
                continue;
            };
            let (mut c1, mut u1) = (client.try_clone().unwrap(), upstream.try_clone().unwrap());
            std::thread::spawn(move || {
                let mut b = [0u8; 8192];
                while let Ok(n) = c1.read(&mut b) {
                    if n == 0 || u1.write_all(&b[..n]).is_err() {
                        break;
                    }
                }
            });
            let (mut c2, mut u2) = (client, upstream);
            std::thread::spawn(move || {
                let mut b = [0u8; 8192];
                while let Ok(n) = u2.read(&mut b) {
                    if n == 0 || c2.write_all(&b[..n]).is_err() {
                        break;
                    }
                }
            });
        }
    });
}

#[test]
fn what_the_guard_costs_in_warn_and_in_off() {
    if std::env::var("SPARK_PULSE_GUARD_LOAD_TEST").as_deref() != Ok("1") {
        eprintln!("skipped: SPARK_PULSE_GUARD_LOAD_TEST is not 1");
        return;
    }
    let real = PathBuf::from(std::env::var("SPARK_PULSE_GUARD_LOAD_SOCKET").unwrap());
    let secs: u64 = std::env::var("SPARK_PULSE_GUARD_LOAD_SECS")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(180);
    let dir = tempfile::tempdir().unwrap();
    let count = Arc::new(AtomicU64::new(0));
    let at = dir.path().join("relay.sock");
    relay(real, at.clone(), Arc::clone(&count));

    let processes = std::fs::read_dir("/proc")
        .unwrap()
        .flatten()
        .filter(|e| {
            e.file_name()
                .to_str()
                .is_some_and(|n| n.parse::<u32>().is_ok())
        })
        .count();
    let guard = Guard::start(dir.path().join("g"), Scope::proc());
    guard.set_socket(Some(at));
    for mode in ["warn", "off"] {
        guard.set_mode(mode).unwrap();
        std::thread::sleep(Duration::from_secs(12));
        let (cpu0, req0, t0) = (cpu_seconds(), count.load(Ordering::Relaxed), Instant::now());
        let span = if mode == "warn" { secs } else { 40 };
        std::thread::sleep(Duration::from_secs(span));
        let wall = t0.elapsed().as_secs_f64();
        let cpu = cpu_seconds() - cpu0;
        let req = count.load(Ordering::Relaxed) - req0;
        eprintln!(
            "mode={mode} processes={processes} over {wall:.0}s: cpu {cpu:.2}s ({:.3}% of one core), runtime requests {req} ({:.1}/min)",
            100.0 * cpu / wall,
            req as f64 * 60.0 / wall
        );
        if mode == "off" {
            assert_eq!(req, 0, "off asks the runtime for nothing");
        }
    }
}
