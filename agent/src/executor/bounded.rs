//! Running one external command with a hard, self-enforcing timeout.
//!
//! The agent shells out for the few things Docker's SDK cannot answer —
//! `nvidia-smi`, `df`, `nmcli`, `ip`, `ping`, a host probe. Every one of them
//! can wedge: a hung GPU driver leaves `nvidia-smi` blocked forever, a
//! NetworkManager mid-transaction leaves `nmcli` waiting on a D-Bus reply that
//! never comes. A blocked child here is not merely a slow answer — these run
//! on the executor, and `/sse/metrics` asks every node for its stats every few
//! seconds, so one wedged binary pins a worker and the node reads "unreachable"
//! while it is fine.
//!
//! So every external command runs through here, and three rules hold:
//!
//! * **Its own process group.** The child is placed in a fresh group
//!   (`process_group(0)`, which is `setpgid(0, 0)`) so a timeout can signal the *whole tree* — a shell and
//!   every process in its pipeline — not just the leader we happened to spawn.
//!   A pipeline whose leader is killed while its children keep the output pipe
//!   open would otherwise never reach EOF, and the draining threads would
//!   block forever.
//!
//! * **`TERM`, a short grace, then `KILL`.** A child that ignores `SIGTERM`
//!   does not get to hold a worker: after a brief grace the group is `SIGKILL`ed,
//!   which cannot be caught, so the reap and the pipe EOF are guaranteed to
//!   arrive promptly.
//!
//! * **Signal before we reap.** Only this function ever waits on the child, and
//!   it signals the group *before* reaping the leader. A pid that has already
//!   been reaped can be reused by the kernel for an unrelated process, and
//!   signalling a reused pid is how a timeout ends up killing something it
//!   never started.

use std::io::{self, Read};
use std::os::unix::process::CommandExt;
use std::process::{Command, ExitStatus, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// How often the wait loop polls for the child having exited.
const POLL_INTERVAL: Duration = Duration::from_millis(20);

/// How long a timed-out child is given to honour `SIGTERM` before `SIGKILL`.
const KILL_GRACE: Duration = Duration::from_millis(500);

/// What a bounded run produced.
///
/// `status` is `None` exactly when the command was killed at its timeout;
/// `Some` carries the real exit status. `stdout`/`stderr` are whatever was
/// drained before the child ended, so a chatty command that timed out still
/// yields whatever it managed to say.
pub struct Output {
    pub status: Option<ExitStatus>,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    /// More than [`MAX_CAPTURE`] came out of one pipe: `stdout` or `stderr`
    /// holds the tail.
    pub truncated: bool,
}

impl Output {
    /// True when the command was killed because it overran its timeout.
    pub fn timed_out(&self) -> bool {
        self.status.is_none()
    }
}

/// Run `command` with a hard `timeout`, killing its whole process group on
/// expiry. Errors only if the child could not be spawned at all.
pub fn run(mut command: Command, timeout: Duration) -> io::Result<Output> {
    command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    // A fresh process group, so a timeout can signal the entire tree with
    // `kill(-pgid, ...)`. It is asked of the standard library's `process_group`
    // and not set by a `pre_exec` closure, on purpose: a closure makes Rust
    // `fork` and run it in the child, and on macOS a `fork` in a process that
    // has other threads can land in the child while another thread is inside
    // libSystem's first-use setup (`libSystem_atfork_child` ->
    // `_notify_fork_child` -> `_os_once_gate_corruption_abort`). The child is
    // then killed before it execs, and the caller reads a command that died of
    // `SIGKILL` with no output. Without a closure the standard library starts
    // the child with `posix_spawn` and the group as a spawn attribute, which
    // forks nothing.
    command.process_group(0);

    let mut child = command.spawn()?;
    // The group id equals the child's pid, because `setpgid(0, 0)` made the
    // child a group leader. Signalling `-pid` reaches the whole group.
    let pid = child.id() as libc::pid_t;

    // Drain both pipes on their own threads into buffers we also hold: a full
    // pipe must never wedge the child while we wait, and reading to EOF is how
    // we learn every process in the group has released the write end. The
    // buffers are shared so that what was read survives a reader we have to
    // abandon (a process that escaped the group and keeps the pipe open).
    let out = child.stdout.take().expect("stdout was piped");
    let err = child.stderr.take().expect("stderr was piped");
    let out_drain = drain(out);
    let err_drain = drain(err);

    let status = wait_bounded(child, pid, timeout);

    // The leader is reaped, so its id may already be anyone's: nothing is
    // signalled from here on. A child that exited by itself and left a
    // background process holding a pipe is not ours to kill; when it timed out
    // the group was killed before the leader was reaped. Either way the readers
    // get a grace to reach EOF and, if they do not, the output read so far is
    // returned and the reader abandoned. The wait never depends on the child.
    let deadline = Instant::now() + DRAIN_GRACE;
    // A reader still waiting is told to end, so a command that is polled does
    // not leak a thread and a descriptor for as long as the stray process lives.
    if !(out_drain.finished(deadline) & err_drain.finished(deadline)) {
        out_drain.abandon();
        err_drain.abandon();
    }
    Ok(Output {
        status,
        truncated: out_drain.truncated() || err_drain.truncated(),
        stdout: out_drain.take(),
        stderr: err_drain.take(),
    })
}

/// The most one pipe's output that is kept: the tail, which is where a command
/// says what went wrong. A chatty command cannot grow the agent without bound.
pub const MAX_CAPTURE: usize = 4 * 1024 * 1024;

/// How long the readers get to reach EOF once the child is gone.
const DRAIN_GRACE: Duration = Duration::from_secs(1);

/// How long a killed leader is waited for before it is left to a reaper thread
/// (a process in uninterruptible sleep does not die when signalled).
const REAP_GRACE: Duration = Duration::from_secs(2);

/// One pipe being read on its own thread.
struct Drain {
    /// Told to end when the reader is abandoned.
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
    buffer: std::sync::Arc<std::sync::Mutex<Vec<u8>>>,
    dropped: std::sync::Arc<std::sync::atomic::AtomicBool>,
    done: std::sync::mpsc::Receiver<()>,
    finished: std::cell::Cell<bool>,
}

/// How often a reader looks at its stop flag while nothing is arriving.
const DRAIN_POLL_MS: libc::c_int = 100;

fn drain<R: Read + std::os::fd::AsRawFd + Send + 'static>(mut pipe: R) -> Drain {
    let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let stopped = stop.clone();
    let fd = pipe.as_raw_fd();
    // Non-blocking, and waited for with `poll`, so a reader that has been
    // abandoned (a process that left the group still holds the write end)
    // notices its flag and ends, closing its descriptor, instead of sitting in
    // `read` for as long as that process lives.
    unsafe {
        let flags = libc::fcntl(fd, libc::F_GETFL);
        if flags >= 0 {
            libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK);
        }
    }
    let buffer = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let (tx, done) = std::sync::mpsc::channel();
    let sink = buffer.clone();
    let dropped = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let cut = dropped.clone();
    thread::spawn(move || {
        let mut chunk = [0u8; 8192];
        loop {
            if stopped.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            let mut waiting = libc::pollfd {
                fd,
                events: libc::POLLIN,
                revents: 0,
            };
            let ready = unsafe { libc::poll(&mut waiting, 1, DRAIN_POLL_MS) };
            if ready < 0 {
                if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                break;
            }
            if ready == 0 {
                continue;
            }
            match pipe.read(&mut chunk) {
                Ok(0) => break,
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) => {}
                Err(_) => break,
                Ok(n) => {
                    if let Ok(mut held) = sink.lock() {
                        held.extend_from_slice(&chunk[..n]);
                        if held.len() > MAX_CAPTURE {
                            let excess = held.len() - MAX_CAPTURE;
                            held.drain(..excess);
                            cut.store(true, std::sync::atomic::Ordering::SeqCst);
                        }
                    }
                }
            }
        }
        let _ = tx.send(());
    });
    Drain {
        stop,
        buffer,
        dropped,
        done,
        finished: std::cell::Cell::new(false),
    }
}

impl Drain {
    /// Whether the reader reached EOF by `deadline`.
    fn finished(&self, deadline: Instant) -> bool {
        if self.finished.get() {
            return true;
        }
        let wait = deadline.saturating_duration_since(Instant::now());
        // A disconnected channel means the thread ended either way.
        let done = !matches!(
            self.done.recv_timeout(wait),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout)
        );
        self.finished.set(done);
        done
    }

    /// Tell the reader to end (it does within one poll interval).
    fn abandon(&self) {
        self.stop.store(true, std::sync::atomic::Ordering::SeqCst);
    }

    fn truncated(&self) -> bool {
        self.dropped.load(std::sync::atomic::Ordering::SeqCst)
    }

    fn take(&self) -> Vec<u8> {
        self.buffer
            .lock()
            .map(|mut held| std::mem::take(&mut *held))
            .unwrap_or_default()
    }
}

/// Wait for the child, escalating `TERM` → `KILL` if it overruns `timeout`.
///
/// Returns `Some(status)` if it exited on its own, `None` if we had to kill it.
fn wait_bounded(
    mut child: std::process::Child,
    pid: libc::pid_t,
    timeout: Duration,
) -> Option<ExitStatus> {
    if let Some(status) = poll_for(&mut child, timeout) {
        return Some(status);
    }

    // Overran. Signal the whole group before anyone reaps the leader, so a
    // reused pid cannot be hit, then give it a short grace to exit cleanly. We
    // still report a timeout (`None`) whether it dies from our TERM or needs
    // KILL — having had to signal it *is* the timeout; only finishing on its
    // own before we signalled counts as a real exit.
    kill_group(pid, libc::SIGTERM);
    // Waited for without reaping (`WNOWAIT`): a leader that is reaped before
    // the group is killed leaves its id free to be reused, and `kill(-id)`
    // would then address someone else's group.
    wait_exited_unreaped(pid, KILL_GRACE);
    // SIGKILL the whole group unconditionally — even when the leader exited on
    // our TERM. A same-group child that outlived it (a double-fork, or one that
    // re-traps TERM) still holds the write end of the output pipes, so the
    // readers would never see EOF. SIGKILL cannot be caught, so it ends any
    // survivor for certain and closes the pipes. The leader is still unreaped
    // here (a zombie keeps its group id), so the signal cannot go astray.
    kill_group(pid, libc::SIGKILL);
    if poll_for(&mut child, REAP_GRACE).is_none() {
        // Still not gone after SIGKILL: it is in uninterruptible sleep (a
        // wedged driver). It is this function's only waiter, so a detached
        // thread reaps it whenever the kernel lets it go, and the caller is
        // answered now instead of waiting on the driver.
        tracing::warn!(
            pid,
            "a killed child has not exited; reaping it in the background"
        );
        thread::spawn(move || {
            let _ = child.wait();
        });
    }
    None
}

/// Wait up to `dur` for the child to have exited, **without** reaping it.
fn wait_exited_unreaped(pid: libc::pid_t, dur: Duration) -> bool {
    let deadline = Instant::now() + dur;
    loop {
        // Safety: `waitid` fills a zeroed `siginfo_t` we own; with `WNOWAIT`
        // the child stays a zombie, so its pid is not released.
        let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
        let rc = unsafe {
            libc::waitid(
                libc::P_PID,
                pid as libc::id_t,
                &mut info,
                libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
            )
        };
        if rc == -1 {
            if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return false;
        }
        // With WNOHANG a child that has not changed state leaves si_pid at 0.
        if unsafe { info.si_pid() } != 0 {
            return true;
        }
        if Instant::now() >= deadline {
            return false;
        }
        thread::sleep(POLL_INTERVAL);
    }
}

/// Poll `try_wait` until the child exits or `dur` elapses.
fn poll_for(child: &mut std::process::Child, dur: Duration) -> Option<ExitStatus> {
    let deadline = Instant::now() + dur;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(status),
            // A wait error means the child is unwaitable (already reaped
            // elsewhere, which cannot happen here) — treat it as gone.
            Err(_) => return None,
            Ok(None) => {}
        }
        if Instant::now() >= deadline {
            return None;
        }
        thread::sleep(POLL_INTERVAL);
    }
}

/// Signal a whole process group. Safety: `kill` takes two integers and, with a
/// negative pid, addresses the group whose id is `pid` — the group we created.
fn kill_group(pid: libc::pid_t, signal: libc::c_int) {
    unsafe {
        libc::kill(-pid, signal);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sh(script: &str) -> Command {
        let mut cmd = Command::new("/bin/sh");
        cmd.arg("-c").arg(script);
        cmd
    }

    #[test]
    fn it_returns_output_and_a_zero_status() {
        let out = run(sh("echo hello"), Duration::from_secs(5)).unwrap();
        assert!(!out.timed_out());
        assert_eq!(out.status.unwrap().code(), Some(0));
        assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), "hello");
    }

    #[test]
    fn it_carries_a_non_zero_exit_and_stderr() {
        let out = run(sh("echo boom >&2; exit 7"), Duration::from_secs(5)).unwrap();
        assert_eq!(out.status.unwrap().code(), Some(7));
        assert_eq!(String::from_utf8_lossy(&out.stderr).trim(), "boom");
    }

    #[test]
    fn a_command_that_overruns_is_killed_and_returns_promptly() {
        let started = Instant::now();
        let out = run(sh("sleep 30"), Duration::from_millis(200)).unwrap();
        assert!(out.timed_out());
        // TERM + at most the grace, nowhere near the 30s the command asked for.
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "took {:?}",
            started.elapsed()
        );
    }

    #[test]
    fn a_grandchild_that_outlives_a_killed_leader_is_reaped_too() {
        // The shell backgrounds a `sleep` that keeps the output pipe open and
        // ignores TERM, then waits. If the timeout only killed the shell, the
        // draining threads would block on the pipe forever and this test would
        // hang; killing the whole group makes it return.
        let started = Instant::now();
        let out = run(
            sh("trap '' TERM; sleep 30 & sleep 30"),
            Duration::from_millis(200),
        )
        .unwrap();
        assert!(out.timed_out());
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "the group was not killed promptly: {:?}",
            started.elapsed()
        );
    }

    #[test]
    fn a_survivor_of_a_term_killed_leader_still_frees_the_pipe() {
        // The leader does NOT trap TERM, so it exits on our SIGTERM within the
        // grace — but it first backgrounds a child that DOES trap TERM and
        // keeps the output pipe open. If we only reaped the leader (because it
        // exited) and skipped the group SIGKILL, the draining threads would
        // block on that still-open pipe. The child sleeps a bounded 8s, so a
        // regression is slow rather than a CI hang; the assertion catches it.
        let started = Instant::now();
        let out = run(
            sh("(trap '' TERM; sleep 8) & sleep 30"),
            Duration::from_millis(200),
        )
        .unwrap();
        assert!(out.timed_out());
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "the surviving child held the pipe; group was not SIGKILLed: {:?}",
            started.elapsed()
        );
    }

    #[test]
    fn a_background_child_that_holds_the_pipe_after_a_clean_exit_does_not_hold_the_caller() {
        // The command exits at once and says its piece; a `sleep` it left
        // behind keeps the pipe open for two minutes. The caller used to wait for
        // that EOF; now the reader is abandoned after a grace and it returns (the process is left alone).
        let started = Instant::now();
        let out = run(sh("echo said; sleep 120 &"), Duration::from_secs(60)).unwrap();
        assert!(!out.timed_out());
        assert!(
            started.elapsed() < Duration::from_secs(60),
            "waited for the pipe: {:?}",
            started.elapsed()
        );
        assert!(String::from_utf8_lossy(&out.stdout).contains("said"));
    }

    #[test]
    fn a_process_that_left_the_group_and_holds_the_pipe_is_abandoned_not_waited_for() {
        // `perl` makes the sleeper a session leader, out of reach of the group
        // kill, with the pipe still open for 20 s.
        if Command::new("perl").arg("-e").arg("1").status().is_err() {
            return;
        }
        let started = Instant::now();
        let out = run(
            sh("echo said; perl -e 'use POSIX; setsid(); sleep 20' & exit 0"),
            Duration::from_secs(10),
        )
        .unwrap();
        assert!(
            started.elapsed() < Duration::from_secs(6),
            "waited for the pipe: {:?}",
            started.elapsed()
        );
        assert!(String::from_utf8_lossy(&out.stdout).contains("said"));
    }

    #[test]
    fn a_clean_exit_does_not_kill_what_it_left_behind() {
        // Nothing is signalled after the leader is reaped: a background child
        // of a command that exited by itself keeps running (its pipe is
        // abandoned, not its process killed).
        let marker = std::env::temp_dir().join(format!("sp-bounded-{}", std::process::id()));
        let _ = std::fs::remove_file(&marker);
        let script = format!("(sleep 2; touch {}) & echo said", marker.display());
        let out = run(sh(&script), Duration::from_secs(10)).unwrap();
        assert!(!out.timed_out());
        std::thread::sleep(Duration::from_secs(3));
        assert!(marker.exists(), "the background child was killed");
        let _ = std::fs::remove_file(&marker);
    }

    #[test]
    fn what_a_chatty_command_prints_is_capped_and_the_tail_kept() {
        let out = run(
            sh("i=0; while [ $i -lt 700 ]; do head -c 10000 /dev/zero | tr '\\0' a; i=$((i+1)); done; echo END"),
            Duration::from_secs(30),
        )
        .unwrap();
        assert!(out.truncated);
        assert!(out.stdout.len() <= MAX_CAPTURE);
        assert!(String::from_utf8_lossy(&out.stdout)
            .trim_end()
            .ends_with("END"));
    }

    #[test]
    fn an_abandoned_reader_ends_and_a_pipe_nobody_writes_to_does_not_hold_it() {
        let mut fds = [0 as libc::c_int; 2];
        assert_eq!(unsafe { libc::pipe(fds.as_mut_ptr()) }, 0);
        // Safety: both descriptors are fresh and owned here.
        let reader = unsafe { <std::fs::File as std::os::fd::FromRawFd>::from_raw_fd(fds[0]) };
        let _writer = unsafe { <std::fs::File as std::os::fd::FromRawFd>::from_raw_fd(fds[1]) };
        let drained = drain(reader);
        // The write end stays open and silent: the reader waits for it.
        assert!(!drained.finished(Instant::now() + Duration::from_millis(250)));
        drained.abandon();
        assert!(
            drained.finished(Instant::now() + Duration::from_secs(2)),
            "the reader did not end when abandoned"
        );
    }

    #[test]
    fn a_missing_program_is_an_error_not_a_hang() {
        let err = run(
            Command::new("/no/such/spark-pulse-binary"),
            Duration::from_secs(5),
        );
        assert!(err.is_err());
    }
}
