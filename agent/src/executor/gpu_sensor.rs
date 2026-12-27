//! The agent's side of the GPU sensor (#251).
//!
//! NVML cannot be loaded into this static musl binary, so
//! `spark-pulse-helper gpu-sensor` (a glibc process, unprivileged, the agent's
//! own user) reads it and this supervises that process:
//!
//! * **Lazy.** Nothing is spawned until the first GPU read asks.
//! * **One child**, kept between reads, spoken to in length-prefixed prost over
//!   its stdin and stdout.
//! * **Silence over [`SILENCE`] is a hang.** A wedged driver blocks the sensor
//!   inside a call; the sensor aborts itself at 6 s, and this kills it at 8 s
//!   whatever the cause, then reports the read as failed. The caller falls back
//!   to `nvidia-smi`.
//! * **At most [`MAX_STARTS_PER_MINUTE`] starts a minute.** A sensor that dies
//!   as it starts is not restarted in a loop; the reads in between say so.
//!
//! Every failure is a string the caller puts on `NodeStats.unavailable`. This
//! module never panics a stats call.

use std::collections::VecDeque;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use prost::Message;
use spark_pulse_helper::proto::{
    sensor_reply, sensor_request, GpuEvents, GpuSample, ReadGpuEvents, SampleGpus, SensorReply,
    SensorRequest,
};
use spark_pulse_helper::sensor::{read_frame, write_frame};

/// How long the sensor may say nothing to a request before it is killed.
pub const SILENCE: Duration = Duration::from_secs(8);

/// The sensor is started at most this many times in any minute.
pub const MAX_STARTS_PER_MINUTE: usize = 5;

/// Where a sensor binary may sit beside the running agent: the bundle's
/// `bin/spark-pulse-helper`, and the wheel's per-architecture name.
pub fn sibling_candidates(exe: &Path) -> Vec<PathBuf> {
    let Some(dir) = exe.parent() else {
        return Vec::new();
    };
    let mut out = vec![dir.join(crate::facts::HELPER_NAME)];
    if let Some(arch) = exe
        .file_name()
        .and_then(|n| n.to_str())
        .and_then(|n| n.strip_prefix("spark-pulse-agent-"))
        .and_then(|n| n.strip_suffix("-unknown-linux-musl"))
    {
        out.push(dir.join(format!(
            "{}-{arch}-unknown-linux-gnu",
            crate::facts::HELPER_NAME
        )));
    }
    out
}

/// How long a start that finds its binary "text file busy" is retried: a file
/// that was just written (an update unpacking the helper) can still be open for
/// writing in a process that forked at that moment, which `exec` refuses until
/// that descriptor closes, a few milliseconds later. It is a start that needs
/// another moment, not a sensor that is down.
/// How often a read waiting on the sensor checks that it is still alive.
const EXIT_POLL: Duration = Duration::from_millis(100);
const BUSY_RETRIES: u32 = 40;
const BUSY_WAIT: Duration = Duration::from_millis(25);

fn spawn_retrying_busy(
    mut spawn: impl FnMut() -> std::io::Result<Child>,
) -> std::io::Result<Child> {
    let mut tries = 0;
    loop {
        match spawn() {
            Err(e) if e.raw_os_error() == Some(libc::ETXTBSY) && tries < BUSY_RETRIES => {
                tries += 1;
                std::thread::sleep(BUSY_WAIT);
            }
            other => return other,
        }
    }
}

struct Running {
    child: Child,
    stdin: ChildStdin,
    frames: Receiver<std::io::Result<Option<Vec<u8>>>>,
}

impl Running {
    fn kill(mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Why a read gave nothing. `hung` is a driver that stopped answering: the
/// caller must not then ask `nvidia-smi`, which would block on the same driver
/// for its own 8 s.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Fault {
    pub reason: String,
    pub hung: bool,
}

impl Fault {
    fn new(reason: impl Into<String>) -> Self {
        Fault {
            reason: reason.into(),
            hung: false,
        }
    }
}

/// How long a failure is remembered instead of asked again: NVML failing to
/// start does not mend in a second, and a hung driver is not asked by every
/// poll queued behind the first.
const REMEMBER_FAILURE: Duration = Duration::from_secs(60);
const REMEMBER_HANG: Duration = Duration::from_secs(30);

#[derive(Default)]
struct State {
    running: Option<Running>,
    starts: VecDeque<Instant>,
    /// The last *sample* failure and when it stops being believed. Only the
    /// sample path reads it: a stats call that failed says nothing about
    /// whether the event watcher is watching.
    failed: Option<(Fault, Instant)>,
    /// The last events read that hung, and when it stops being believed: the
    /// events path's own memory, so a wedged pipe is not asked every poll.
    events_hung: Option<(Fault, Instant)>,
}

/// The supervisor. One per agent; see [`global`].
pub struct Sensor {
    /// The binary to run; `None` when none sits beside the agent.
    binary: Option<PathBuf>,
    args: Vec<String>,
    silence: Duration,
    state: Mutex<State>,
    /// A read is being waited on. Others do not queue behind it on `state`:
    /// they are answered from `last` at once.
    in_flight: AtomicBool,
    last: Mutex<Last>,
}

/// What the latest finished read said, for callers that arrive during the next.
#[derive(Default)]
struct Last {
    good: Option<(GpuSample, Instant)>,
    fault: Option<Fault>,
}

/// A good sample this young is as good as asking again.
const FRESH: Duration = Duration::from_secs(10);

/// Clears `in_flight` on every way out of `sample`.
struct Flight<'a>(&'a AtomicBool);

impl Drop for Flight<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::SeqCst);
    }
}

impl Sensor {
    /// A supervisor for `binary`, run as `<binary> gpu-sensor`.
    pub fn new(binary: Option<PathBuf>) -> Self {
        Sensor::with(binary, vec!["gpu-sensor".to_string()], SILENCE)
    }

    /// As [`new`](Self::new) with the arguments and the silence bound chosen:
    /// tests run a fake sensor script.
    pub fn with(binary: Option<PathBuf>, args: Vec<String>, silence: Duration) -> Self {
        Sensor {
            binary,
            args,
            silence,
            state: Mutex::new(State::default()),
            in_flight: AtomicBool::new(false),
            last: Mutex::new(Last::default()),
        }
    }

    fn spawn(&self, binary: &Path) -> Result<Running, String> {
        let mut child = spawn_retrying_busy(|| {
            Command::new(binary)
                .args(&self.args)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
        })
        .map_err(|e| format!("the sensor could not be started ({e})"))?;
        let stdin = child.stdin.take().ok_or("the sensor has no stdin")?;
        let mut stdout = child.stdout.take().ok_or("the sensor has no stdout")?;
        let (tx, frames) = mpsc::channel();
        std::thread::spawn(move || loop {
            let frame = read_frame(&mut stdout);
            let end = !matches!(frame, Ok(Some(_)));
            if tx.send(frame).is_err() || end {
                break;
            }
        });
        Ok(Running {
            child,
            stdin,
            frames,
        })
    }

    /// One reading. `Err` says why there is none, in a form for `unavailable`.
    ///
    /// Only a broken conversation ends the child: a timeout, an end of file, an
    /// undecodable reply or a failed write. A clean `Failure` reply (NVML did
    /// not start, no driver) leaves a healthy child running and is remembered
    /// for [`REMEMBER_FAILURE`], so a node without NVML does not respawn the
    /// sensor on every poll and trip the start cap.
    pub fn sample(&self) -> Result<GpuSample, Fault> {
        if self.in_flight.swap(true, Ordering::SeqCst) {
            // Another poll is waiting on the sensor (up to the silence bound).
            // Joining its wait would hold every caller of the stats call that
            // long: answer from what it last said instead.
            let last = self.last.lock().unwrap_or_else(|e| e.into_inner());
            if let Some((sample, at)) = &last.good {
                if at.elapsed() < FRESH {
                    return Ok(sample.clone());
                }
            }
            return Err(last.fault.clone().unwrap_or_else(|| {
                Fault::new("a GPU read is already in progress; not waiting on it")
            }));
        }
        let _flight = Flight(&self.in_flight);
        let outcome = self.sample_locked();
        let mut last = self.last.lock().unwrap_or_else(|e| e.into_inner());
        match &outcome {
            Ok(s) => {
                last.good = Some((s.clone(), Instant::now()));
                last.fault = None;
            }
            Err(f) => last.fault = Some(f.clone()),
        }
        outcome
    }

    fn sample_locked(&self) -> Result<GpuSample, Fault> {
        let request = SensorRequest {
            request: Some(sensor_request::Request::Sample(SampleGpus {})),
        };
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        self.exchange(
            &mut state,
            request,
            Purpose::Sample,
            |outcome| match outcome {
                sensor_reply::Outcome::Sample(s) => Ok(s),
                _ => Err(Answer::Broken(Fault::new(
                    "the GPU sensor answered a sample with something else",
                ))),
            },
        )
    }

    /// The GPU events the sensor's watcher kept past `since` (#317).
    ///
    /// Shares the child with [`sample`](Self::sample). A sample being waited
    /// on is not queued behind: the answer is `Busy`, and the caller keeps
    /// what it last knew. The sample's own in-flight flag is left alone, so an
    /// events read never makes a stats call answer from its last result. The
    /// sensor answers from its ring without touching the driver, so a sample
    /// that arrives during one waits milliseconds. A clean refusal (an older
    /// sensor that does not watch) is not remembered, so it never holds back
    /// the next sample.
    pub fn events(&self, since: u64, max: u32) -> Result<GpuEvents, EventsFault> {
        let mut state = match self.state.try_lock() {
            Ok(state) => state,
            Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner(),
            Err(std::sync::TryLockError::WouldBlock) => return Err(EventsFault::Busy),
        };
        let request = SensorRequest {
            request: Some(sensor_request::Request::Events(ReadGpuEvents {
                since,
                max,
            })),
        };
        self.exchange(
            &mut state,
            request,
            Purpose::Events,
            |outcome| match outcome {
                sensor_reply::Outcome::Events(e) => Ok(e),
                _ => Err(Answer::Broken(Fault::new(
                    "the GPU sensor answered an events request with something else",
                ))),
            },
        )
        .map_err(EventsFault::Down)
    }

    /// One request to the child, started if need be. Each [`Purpose`] reads
    /// and writes only its own remembered failure: a sample's clean `Failure`
    /// is kept for [`REMEMBER_FAILURE`] and a hang for [`REMEMBER_HANG`]; an
    /// events read keeps only its own hangs.
    fn exchange<T>(
        &self,
        state: &mut State,
        request: SensorRequest,
        purpose: Purpose,
        accept: impl FnOnce(sensor_reply::Outcome) -> Result<T, Answer>,
    ) -> Result<T, Fault> {
        let Some(binary) = self.binary.as_deref() else {
            return Err(Fault::new(
                "the GPU sensor (spark-pulse-helper) is not beside the agent",
            ));
        };
        let now = Instant::now();
        let remembered = match purpose {
            Purpose::Sample => &mut state.failed,
            Purpose::Events => &mut state.events_hung,
        };
        if let Some((fault, until)) = remembered {
            if now < *until {
                return Err(fault.clone());
            }
            *remembered = None;
        }
        // A child kept from an earlier read may have exited since (it ended on
        // its own between two reads). Writing to it fails, or its pipe reads end
        // of file with no reply: nothing was asked of it that it could have
        // answered, so the read is made again once on a fresh child (within the
        // start cap) instead of being lost. A child started for this very read
        // that exits is a crash, and is not retried.
        let mut kept = state.running.is_some();
        let asked = loop {
            if state.running.is_none() {
                while state
                    .starts
                    .front()
                    .is_some_and(|t| now.duration_since(*t) > Duration::from_secs(60))
                {
                    state.starts.pop_front();
                }
                if state.starts.len() >= MAX_STARTS_PER_MINUTE {
                    return Err(Fault::new(format!(
                        "the GPU sensor stopped {MAX_STARTS_PER_MINUTE} times in a minute; \
                         not restarting it yet"
                    )));
                }
                state.starts.push_back(now);
                state.running = Some(self.spawn(binary).map_err(Fault::new)?);
            }
            let asked = self.ask(state.running.as_mut().expect("started above"), &request);
            if kept && matches!(asked, Err(Answer::Gone(_))) {
                if let Some(running) = state.running.take() {
                    running.kill();
                }
                kept = false;
                continue;
            }
            break asked;
        };
        let outcome = asked.and_then(accept);
        match &outcome {
            Ok(_) => {}
            Err(Answer::Broken(fault) | Answer::Gone(fault)) => {
                if let Some(running) = state.running.take() {
                    running.kill();
                }
                if fault.hung {
                    let until = Some((fault.clone(), Instant::now() + REMEMBER_HANG));
                    match purpose {
                        Purpose::Sample => state.failed = until,
                        Purpose::Events => state.events_hung = until,
                    }
                }
            }
            Err(Answer::Failed(fault)) => {
                if purpose == Purpose::Sample {
                    state.failed = Some((fault.clone(), Instant::now() + REMEMBER_FAILURE));
                }
            }
        }
        outcome.map_err(|a| match a {
            Answer::Broken(f) | Answer::Gone(f) | Answer::Failed(f) => f,
        })
    }

    /// The next frame from the child, or why none came. Waits up to `silence`,
    /// but looks at the child every [`EXIT_POLL`]: one that has exited with
    /// nothing to say is `Disconnected` at once. Its pipe is not trusted to say
    /// so, because another process forked at the wrong moment can hold a copy
    /// of the write end open (on macOS a pipe is made close-on-exec in a second
    /// step), and the read would then wait out the whole silence bound on a
    /// child that is already gone, and be remembered as a hang.
    fn await_frame(
        running: &mut Running,
        silence: Duration,
    ) -> Result<std::io::Result<Option<Vec<u8>>>, RecvTimeoutError> {
        let deadline = Instant::now() + silence;
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            match running.frames.recv_timeout(left.min(EXIT_POLL)) {
                Err(RecvTimeoutError::Timeout) => {
                    if matches!(running.child.try_wait(), Ok(Some(_))) {
                        // A last look: the reply may have been in flight when
                        // the child ended.
                        return match running.frames.recv_timeout(EXIT_POLL) {
                            Err(RecvTimeoutError::Timeout) => Err(RecvTimeoutError::Disconnected),
                            other => other,
                        };
                    }
                    if left <= EXIT_POLL {
                        return Err(RecvTimeoutError::Timeout);
                    }
                }
                other => return other,
            }
        }
    }

    fn ask(
        &self,
        running: &mut Running,
        request: &SensorRequest,
    ) -> Result<sensor_reply::Outcome, Answer> {
        let broken = |reason: String| Answer::Broken(Fault::new(reason));
        let gone = |reason: String| Answer::Gone(Fault::new(reason));
        write_frame(&mut running.stdin, &request.encode_to_vec())
            .map_err(|e| gone(format!("the GPU sensor is not taking requests ({e})")))?;
        let _ = running.stdin.flush();
        match Self::await_frame(running, self.silence) {
            Ok(Ok(Some(body))) => match SensorReply::decode(body.as_slice()) {
                Ok(SensorReply {
                    outcome: Some(sensor_reply::Outcome::Failure(f)),
                }) => Err(Answer::Failed(Fault::new(f.detail))),
                Ok(SensorReply {
                    outcome: Some(outcome),
                }) => Ok(outcome),
                Ok(_) => Err(broken("the GPU sensor sent an empty reply".to_string())),
                Err(e) => Err(broken(format!(
                    "the GPU sensor sent an undecodable reply ({e})"
                ))),
            },
            Ok(Ok(None)) => Err(gone("the GPU sensor exited".to_string())),
            Ok(Err(e)) => Err(broken(format!(
                "the GPU sensor's reply was unreadable ({e})"
            ))),
            Err(RecvTimeoutError::Timeout) => Err(Answer::Broken(Fault {
                reason: format!(
                    "the GPU sensor hung (no answer in {}s); it was killed",
                    self.silence.as_secs().max(1)
                ),
                hung: true,
            })),
            Err(RecvTimeoutError::Disconnected) => Err(gone("the GPU sensor exited".to_string())),
        }
    }
}

/// Which kind of request an exchange is, for the failure it may remember.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Purpose {
    Sample,
    Events,
}

/// Why an events read gave nothing.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EventsFault {
    /// A sample is being waited on; ask again next poll.
    Busy,
    /// The sensor cannot be asked, or refused: the reason.
    Down(Fault),
}

/// What one request came to: the child is unusable (`Broken`) or answered that
/// it could not read (`Failed`), which leaves it running.
enum Answer {
    /// The child is gone: it exited, or its pipe is closed. Retried once when
    /// it was a child kept from an earlier read.
    Gone(Fault),
    Broken(Fault),
    Failed(Fault),
}

/// The agent's one supervisor, over the helper beside the running binary.
pub fn global() -> &'static Sensor {
    static SENSOR: OnceLock<Sensor> = OnceLock::new();
    SENSOR.get_or_init(|| {
        let binary = std::env::current_exe()
            .ok()
            .map(|exe| sibling_candidates(&exe))
            .and_then(|c| c.into_iter().find(|p| p.is_file()));
        Sensor::new(binary)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use spark_pulse_helper::proto::SensorGpu;
    use std::os::unix::fs::PermissionsExt;

    fn script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        crate::testutil::write_executable(&path, format!("#!/bin/sh\n{body}\n"));
        path
    }

    /// One framed canned reply.
    fn reply_bytes() -> Vec<u8> {
        let sample = GpuSample {
            gpus: vec![SensorGpu {
                name: "fake".into(),
                ..Default::default()
            }],
            ..Default::default()
        };
        let reply = SensorReply {
            outcome: Some(sensor_reply::Outcome::Sample(sample)),
        };
        let body = reply.encode_to_vec();
        let mut framed = (body.len() as u32).to_be_bytes().to_vec();
        framed.extend(body);
        framed
    }

    fn answering(dir: &Path) -> PathBuf {
        let bytes = dir.join("reply.bin");
        std::fs::write(&bytes, reply_bytes()).unwrap();
        // Consume one request frame (4 length bytes, then its 2-byte body),
        // answer, repeat.
        script(
            dir,
            "answering",
            &format!(
                "while [ \"$(dd bs=1 count=6 2>/dev/null | wc -c)\" -eq 6 ]; do cat {}; done",
                bytes.display()
            ),
        )
    }

    #[test]
    fn a_missing_binary_is_a_reason_not_a_panic() {
        let sensor = Sensor::new(None);
        let err = sensor.sample().unwrap_err().reason;
        assert!(err.contains("not beside the agent"), "{err}");
    }

    #[test]
    fn a_sensor_that_answers_is_read_and_kept_between_reads() {
        let dir = tempfile::tempdir().unwrap();
        let sensor = Sensor::with(Some(answering(dir.path())), vec![], Duration::from_secs(30));
        for _ in 0..3 {
            let sample = sensor.sample().unwrap();
            assert_eq!(sample.gpus[0].name, "fake");
        }
        let state = sensor.state.lock().unwrap();
        assert_eq!(state.starts.len(), 1, "one child served all three reads");
    }

    #[test]
    fn a_sensor_that_sleeps_is_killed_and_the_next_read_starts_another() {
        let dir = tempfile::tempdir().unwrap();
        let hang = script(dir.path(), "hang", "sleep 30");
        let sensor = Sensor::with(Some(hang), vec![], Duration::from_millis(300));
        let began = Instant::now();
        let fault = sensor.sample().unwrap_err();
        assert!(fault.hung);
        let err = fault.reason;
        assert!(err.contains("hung"), "{err}");
        assert!(began.elapsed() < Duration::from_secs(5));
        assert!(sensor.state.lock().unwrap().running.is_none());
    }

    #[test]
    fn a_sensor_that_exits_at_once_is_a_crash_and_restarts_are_capped() {
        let dir = tempfile::tempdir().unwrap();
        let crash = script(dir.path(), "crash", "exit 3");
        let sensor = Sensor::with(Some(crash), vec![], Duration::from_secs(30));
        for _ in 0..MAX_STARTS_PER_MINUTE {
            let err = sensor.sample().unwrap_err().reason;
            assert!(
                err.contains("exited") || err.contains("not taking requests"),
                "{err}"
            );
        }
        let err = sensor.sample().unwrap_err().reason;
        assert!(err.contains("not restarting it yet"), "{err}");
    }

    #[test]
    fn a_clean_exit_after_one_answer_is_started_again_for_the_next_read() {
        let dir = tempfile::tempdir().unwrap();
        let bytes = dir.path().join("reply.bin");
        std::fs::write(&bytes, reply_bytes()).unwrap();
        let once = script(
            dir.path(),
            "once",
            &format!(
                "dd bs=1 count=6 of=/dev/null 2>/dev/null; cat {}",
                bytes.display()
            ),
        );
        let sensor = Sensor::with(Some(once), vec![], Duration::from_secs(30));
        let first = sensor.sample();
        assert!(first.is_ok(), "the first read: {first:?}");
        // The child has exited between the reads. Its pipe is found closed and
        // the read is made again on a fresh child, so no reading is lost ...
        let second = sensor.sample();
        assert!(
            second.is_ok(),
            "the read after the child exited: {second:?}"
        );
        // ... and the same again for the one after.
        let third = sensor.sample();
        assert!(third.is_ok(), "the third read: {third:?}");
    }

    #[test]
    fn a_start_that_finds_the_binary_busy_for_a_moment_is_retried() {
        let dir = tempfile::tempdir().unwrap();
        let bytes = dir.path().join("reply.bin");
        std::fs::write(&bytes, reply_bytes()).unwrap();
        let path = dir.path().join("busy");
        // Open for writing, as a file is while another process that forked at
        // that moment still holds the descriptor: `exec` answers ETXTBSY.
        std::fs::write(&path, format!("#!/bin/sh\ncat {}\n", bytes.display())).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        let holder = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
        let release = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            drop(holder);
        });
        let sensor = Sensor::with(Some(path), vec![], Duration::from_secs(30));
        let read = sensor.sample();
        release.join().unwrap();
        assert!(read.is_ok(), "{read:?}");
    }

    #[test]
    fn a_sensor_that_exits_at_every_start_is_not_retried_inside_one_read() {
        let dir = tempfile::tempdir().unwrap();
        let crash = script(dir.path(), "crash", "exit 3");
        let sensor = Sensor::with(Some(crash), vec![], Duration::from_secs(30));
        // One start per read: a child started for the read that exits is a
        // crash, so only a kept child is retried and the cap still counts.
        let _ = sensor.sample();
        assert_eq!(sensor.state.lock().unwrap().starts.len(), 1);
    }

    #[test]
    fn a_hung_read_is_remembered_so_the_next_poll_does_not_wait_again() {
        let dir = tempfile::tempdir().unwrap();
        let hang = script(dir.path(), "hang", "sleep 30");
        let sensor = Sensor::with(Some(hang), vec![], Duration::from_millis(300));
        assert!(sensor.sample().unwrap_err().hung);
        // Asked again, a read that waited would have killed and started the
        // child anew: one start is the proof it answered from memory, and it
        // does not depend on how long a busy machine takes.
        assert!(sensor.sample().unwrap_err().hung);
        assert_eq!(sensor.state.lock().unwrap().starts.len(), 1);
    }

    #[test]
    fn a_failure_reply_keeps_the_child_and_is_not_asked_again_for_a_while() {
        use spark_pulse_helper::proto::{Failure, FailureKind};
        let dir = tempfile::tempdir().unwrap();
        let reply = SensorReply {
            outcome: Some(sensor_reply::Outcome::Failure(Failure::new(
                FailureKind::Failed,
                "NVML did not start: no driver",
            ))),
        };
        let body = reply.encode_to_vec();
        let mut framed = (body.len() as u32).to_be_bytes().to_vec();
        framed.extend(body);
        let bytes = dir.path().join("failure.bin");
        std::fs::write(&bytes, framed).unwrap();
        let sensor = Sensor::with(
            Some(script(
                dir.path(),
                "nonvml",
                &format!(
                    "while [ \"$(dd bs=1 count=6 2>/dev/null | wc -c)\" -eq 6 ]; do cat {}; done",
                    bytes.display()
                ),
            )),
            vec![],
            Duration::from_secs(5),
        );
        // Many polls: one start, never the "stopped 5 times" message.
        for _ in 0..20 {
            let fault = sensor.sample().unwrap_err();
            assert!(!fault.hung);
            assert_eq!(fault.reason, "NVML did not start: no driver");
        }
        let state = sensor.state.lock().unwrap();
        assert_eq!(state.starts.len(), 1);
        assert!(state.running.is_some(), "a clean failure leaves the child");
    }

    #[test]
    fn a_caller_during_a_hung_read_is_answered_at_once() {
        let dir = tempfile::tempdir().unwrap();
        let hang = script(dir.path(), "hang", "sleep 30");
        let sensor = std::sync::Arc::new(Sensor::with(Some(hang), vec![], Duration::from_secs(2)));
        let first = {
            let sensor = sensor.clone();
            std::thread::spawn(move || sensor.sample())
        };
        // The first read is waiting on the child once it holds the flight.
        while !sensor.in_flight.load(Ordering::SeqCst) {
            std::thread::sleep(Duration::from_millis(2));
        }
        let err = sensor.sample().unwrap_err();
        // Answered while the first read is still waiting on the child, not
        // after it: the order, not a stopwatch.
        assert!(!first.is_finished(), "it waited for the first read");
        assert!(err.reason.contains("already in progress"), "{}", err.reason);
        assert!(first.join().unwrap().unwrap_err().hung);
    }

    #[test]
    fn a_remembered_sample_failure_does_not_answer_an_events_read() {
        use spark_pulse_helper::proto::{Failure, FailureKind};
        let dir = tempfile::tempdir().unwrap();
        let frame = |reply: SensorReply| {
            let body = reply.encode_to_vec();
            let mut framed = (body.len() as u32).to_be_bytes().to_vec();
            framed.extend(body);
            framed
        };
        let failure = dir.path().join("failure.bin");
        std::fs::write(
            &failure,
            frame(SensorReply {
                outcome: Some(sensor_reply::Outcome::Failure(Failure::new(
                    FailureKind::Failed,
                    "NVML did not start: no driver",
                ))),
            }),
        )
        .unwrap();
        let events = dir.path().join("events.bin");
        std::fs::write(
            &events,
            frame(SensorReply {
                outcome: Some(sensor_reply::Outcome::Events(GpuEvents {
                    epoch: 9,
                    ..Default::default()
                })),
            }),
        )
        .unwrap();
        // The first request (a sample) fails cleanly; every later one (an
        // events read: its body is not 2 bytes) gets a page.
        let script = script(
            dir.path(),
            "split",
            &format!(
                "dd bs=1 count=6 of=/dev/null 2>/dev/null; cat {f}\n\
                 while len=$(dd bs=4 count=1 2>/dev/null | od -An -tu1); [ -n \"$len\" ]; do\n\
                 set -- $len; n=$(( ($1<<24)|($2<<16)|($3<<8)|$4 ))\n\
                 [ \"$n\" -gt 0 ] && dd bs=$n count=1 of=/dev/null 2>/dev/null\n\
                 cat {e}\ndone",
                f = failure.display(),
                e = events.display()
            ),
        );
        let sensor = Sensor::with(Some(script), vec![], Duration::from_secs(30));
        assert!(sensor.sample().is_err());
        // The sample's failure is remembered for the sample ...
        assert_eq!(
            sensor.sample().unwrap_err().reason,
            "NVML did not start: no driver"
        );
        // ... and does not stand in for the watcher's own answer.
        let page = sensor.events(0, 0).expect("the events read is asked");
        assert_eq!(page.epoch, 9);
    }

    #[test]
    fn the_sibling_is_found_by_bundle_and_wheel_names() {
        let c = sibling_candidates(Path::new(
            "/x/bin/spark-pulse-agent-aarch64-unknown-linux-musl",
        ));
        assert_eq!(c[0], Path::new("/x/bin/spark-pulse-helper"));
        assert_eq!(
            c[1],
            Path::new("/x/bin/spark-pulse-helper-aarch64-unknown-linux-gnu")
        );
    }
}
