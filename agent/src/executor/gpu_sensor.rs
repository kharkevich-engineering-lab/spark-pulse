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
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use prost::Message;
use spark_pulse_helper::proto::{
    sensor_reply, sensor_request, GpuSample, SampleGpus, SensorReply, SensorRequest,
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

#[derive(Default)]
struct State {
    running: Option<Running>,
    starts: VecDeque<Instant>,
}

/// The supervisor. One per agent; see [`global`].
pub struct Sensor {
    /// The binary to run; `None` when none sits beside the agent.
    binary: Option<PathBuf>,
    args: Vec<String>,
    silence: Duration,
    state: Mutex<State>,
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
        }
    }

    fn spawn(&self, binary: &Path) -> Result<Running, String> {
        let mut child = Command::new(binary)
            .args(&self.args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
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
    pub fn sample(&self) -> Result<GpuSample, String> {
        let Some(binary) = self.binary.as_deref() else {
            return Err("the GPU sensor (spark-pulse-helper) is not beside the agent".to_string());
        };
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if state.running.is_none() {
            let now = Instant::now();
            while state
                .starts
                .front()
                .is_some_and(|t| now.duration_since(*t) > Duration::from_secs(60))
            {
                state.starts.pop_front();
            }
            if state.starts.len() >= MAX_STARTS_PER_MINUTE {
                return Err(format!(
                    "the GPU sensor stopped {MAX_STARTS_PER_MINUTE} times in a minute; \
                     not restarting it yet"
                ));
            }
            state.starts.push_back(now);
            state.running = Some(self.spawn(binary)?);
        }
        let outcome = self.ask(state.running.as_mut().expect("started above"));
        // A failure reply leaves the child fine, but it comes back as an `Err`
        // too, and a fresh child costs one start: only the starts are capped.
        if outcome.is_err() {
            if let Some(running) = state.running.take() {
                running.kill();
            }
        }
        outcome
    }

    fn ask(&self, running: &mut Running) -> Result<GpuSample, String> {
        let request = SensorRequest {
            request: Some(sensor_request::Request::Sample(SampleGpus {})),
        };
        write_frame(&mut running.stdin, &request.encode_to_vec())
            .map_err(|e| format!("the GPU sensor is not taking requests ({e})"))?;
        let _ = running.stdin.flush();
        match running.frames.recv_timeout(self.silence) {
            Ok(Ok(Some(body))) => match SensorReply::decode(body.as_slice()) {
                Ok(SensorReply {
                    outcome: Some(sensor_reply::Outcome::Sample(s)),
                }) => Ok(s),
                Ok(SensorReply {
                    outcome: Some(sensor_reply::Outcome::Failure(f)),
                }) => Err(f.detail),
                Ok(_) => Err("the GPU sensor sent an empty reply".to_string()),
                Err(e) => Err(format!("the GPU sensor sent an undecodable reply ({e})")),
            },
            Ok(Ok(None)) => Err("the GPU sensor exited".to_string()),
            Ok(Err(e)) => Err(format!("the GPU sensor's reply was unreadable ({e})")),
            Err(RecvTimeoutError::Timeout) => Err(format!(
                "the GPU sensor hung (no answer in {}s); it was killed",
                self.silence.as_secs().max(1)
            )),
            Err(RecvTimeoutError::Disconnected) => Err("the GPU sensor exited".to_string()),
        }
    }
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
        std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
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
        let err = sensor.sample().unwrap_err();
        assert!(err.contains("not beside the agent"), "{err}");
    }

    #[test]
    fn a_sensor_that_answers_is_read_and_kept_between_reads() {
        let dir = tempfile::tempdir().unwrap();
        let sensor = Sensor::with(Some(answering(dir.path())), vec![], Duration::from_secs(5));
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
        let err = sensor.sample().unwrap_err();
        assert!(err.contains("hung"), "{err}");
        assert!(began.elapsed() < Duration::from_secs(5));
        assert!(sensor.state.lock().unwrap().running.is_none());
    }

    #[test]
    fn a_sensor_that_exits_at_once_is_a_crash_and_restarts_are_capped() {
        let dir = tempfile::tempdir().unwrap();
        let crash = script(dir.path(), "crash", "exit 3");
        let sensor = Sensor::with(Some(crash), vec![], Duration::from_secs(2));
        for _ in 0..MAX_STARTS_PER_MINUTE {
            let err = sensor.sample().unwrap_err();
            assert!(
                err.contains("exited") || err.contains("not taking requests"),
                "{err}"
            );
        }
        let err = sensor.sample().unwrap_err();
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
        let sensor = Sensor::with(Some(once), vec![], Duration::from_secs(5));
        assert!(sensor.sample().is_ok());
        // The child has exited: this read finds the pipe closed ...
        assert!(sensor.sample().is_err());
        // ... and the next one is served by a fresh child.
        assert!(sensor.sample().is_ok());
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
