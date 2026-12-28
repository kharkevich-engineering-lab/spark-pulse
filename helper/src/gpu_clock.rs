//! A GB10's graphics clock limit as a helper action, hosted by `actions`.
//!
//! `SetGpuClockLimit {max_mhz}` names one number and nothing else. `0` takes
//! the limit away; otherwise it is `MIN_MHZ` up to the GPU's own
//! `clocks.max.gr`, read from the driver at the time. The change is
//! `nvidia-smi -lgc 1400,<max>` kept across a reboot by one oneshot unit whose
//! text is a constant here but for that number: the unit is written, enabled and
//! restarted, and "off" disables and removes it and runs `nvidia-smi -rgc`.
//!
//! The driver reports no locked-clock value (`-q -d CLOCK` has none), so the
//! limit this reads back is the one in the unit file, and a limit set by hand is
//! not seen. "Off" therefore resets the clocks to the driver's default, a hand
//! set limit included. Every command is a fixed argv under an empty
//! environment, bounded by what is left of one deadline.

use crate::catalogue::{Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure};
use crate::services::{failed, partial};
use crate::tunings::{run_bounded, run_bounded_do, run_captured};
use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Mutex, MutexGuard, TryLockError};
use std::time::{Duration, Instant};

const UNIT: &str = "spark-pulse-gpu-clock.service";
const NO_NVIDIA_SMI: &str = "nvidia-smi is missing: ";
/// The lowest limit offered: below it a GPU is slow, not cooler.
pub const MIN_MHZ: u32 = 1400;
/// A sanity bound on the request itself. The real ceiling is the GPU's own.
const MAX_REQUEST_MHZ: u32 = 10_000;
const STEP_TIMEOUT: Duration = Duration::from_secs(30);
/// Everything one request does, a rollback included, under the action's own
/// timeout of 60 s.
const BUDGET: Duration = Duration::from_secs(48);
/// What the forward steps leave for putting the node back.
const ROLLBACK_RESERVE: Duration = Duration::from_secs(14);
/// The reads that check a request on the node, together.
const VALIDATE_BUDGET: Duration = Duration::from_secs(20);
/// A read of the limit and its unit's state, together, inside its 15 s.
const READ_BUDGET: Duration = Duration::from_secs(12);
/// Only a GB10 is offered a limit; taking one away is allowed anywhere.
const GB10: &str = "GB10";

/// One change at a time: two requests share one unit file, and the second's
/// rollback must not remove what the first has just reported as set.
static CHANGE: Mutex<()> = Mutex::new(());
static TEMPS: AtomicU32 = AtomicU32::new(0);

fn lock_until(by: Instant) -> Result<MutexGuard<'static, ()>, String> {
    loop {
        match CHANGE.try_lock() {
            Ok(guard) => return Ok(guard),
            // A panic in another change left nothing half-held: the files are
            // always written whole.
            Err(TryLockError::Poisoned(p)) => return Ok(p.into_inner()),
            Err(TryLockError::WouldBlock) if Instant::now() < by => {
                std::thread::sleep(Duration::from_millis(40));
            }
            Err(TryLockError::WouldBlock) => {
                return Err("another change of the clock limit is running; try again".to_string())
            }
        }
    }
}

/// The unit's whole text, for one limit.
pub fn unit_text(max_mhz: u32) -> String {
    format!(
        "# Written by Spark Pulse (SetGpuClockLimit). Remove it with the app, or:\n\
         # systemctl disable --now {UNIT}; rm /etc/systemd/system/{UNIT}\n\
         [Unit]\n\
         Description=Spark Pulse GPU clock limit\n\
         After=nvidia-persistenced.service\n\
         # A driver that is not ready at boot is tried again, five times at most.\n\
         StartLimitIntervalSec=300\n\
         StartLimitBurst=5\n\
         \n\
         [Service]\n\
         Type=oneshot\n\
         RemainAfterExit=yes\n\
         TimeoutStartSec=30\n\
         Restart=on-failure\n\
         RestartSec=15\n\
         ExecStart=/usr/bin/nvidia-smi -lgc {MIN_MHZ},{max_mhz}\n\
         ExecStop=-/usr/bin/nvidia-smi -rgc\n\
         \n\
         [Install]\n\
         WantedBy=multi-user.target\n"
    )
}

/// The limit a unit file's text applies, 0 when it names none.
pub fn limit_in(text: &str) -> u32 {
    text.lines()
        .find_map(|line| line.strip_prefix("ExecStart=/usr/bin/nvidia-smi -lgc "))
        .and_then(|rest| rest.split_once(','))
        .and_then(|(_, max)| max.trim().parse().ok())
        .unwrap_or(0)
}

fn unit_path(env: &Env) -> PathBuf {
    env.systemd_dir.join(UNIT)
}

fn wants_path(env: &Env) -> PathBuf {
    env.systemd_dir.join("multi-user.target.wants").join(UNIT)
}

fn left(deadline: Instant) -> Result<Duration, String> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        Err("the change ran out of its time budget".to_string())
    } else {
        Ok(left.min(STEP_TIMEOUT))
    }
}

fn available(env: &Env) -> Result<(), String> {
    if env.nvidia_smi.exists() {
        Ok(())
    } else {
        Err(format!("{NO_NVIDIA_SMI}{}", env.nvidia_smi.display()))
    }
}

/// The GPU's own maximum graphics clock, `None` when the driver does not say.
fn read_max(env: &Env, limit: Duration) -> Option<u32> {
    run_bounded(
        &env.nvidia_smi,
        &["--query-gpu=clocks.max.gr", "--format=csv,noheader,nounits"],
        limit,
    )
    .ok()
    .and_then(|out| out.lines().next().and_then(|l| l.trim().parse().ok()))
}

/// Put `bytes` at `path` without ever leaving a half-written unit: a temp
/// file of its own name, then a rename, then the directory made durable.
fn put(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let mut temp = PathBuf::from(path);
    let n = TEMPS.fetch_add(1, Ordering::Relaxed);
    temp.set_file_name(format!(".{UNIT}.{}.{n}.tmp", std::process::id()));
    let write = || -> std::io::Result<()> {
        let mut file = fs::File::create(&temp)?;
        file.write_all(bytes)?;
        file.sync_all()?;
        fs::set_permissions(&temp, fs::Permissions::from_mode(0o644))?;
        fs::rename(&temp, path)?;
        if let Some(dir) = path.parent() {
            fs::File::open(dir)?.sync_all()?;
        }
        Ok(())
    };
    write().map_err(|e| {
        let _ = fs::remove_file(&temp);
        if e.raw_os_error() == Some(30) {
            // EROFS: a unit installed before /etc/systemd/system was among the
            // paths it may write. Only an install writes the unit.
            return format!(
                "{} is read-only for this helper's unit; reinstall the helper to renew it",
                path.parent().unwrap_or(path).display()
            );
        }
        format!("cannot write {}: {e}", path.display())
    })
}

fn remove(path: &Path) -> Result<(), String> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!("cannot remove {}: {e}", path.display())),
    }
}

/// What a half-done take-away leaves: why it stopped and what had been done.
struct Undone {
    why: String,
    ran: Vec<&'static str>,
}

impl Undone {
    fn into_failure(self) -> Failure {
        if self.ran.is_empty() {
            return failed(self.why);
        }
        partial(format!(
            "{}; ran: [{}]; the clocks may still be limited, so check with nvidia-smi -q -d CLOCK and run `sudo nvidia-smi -rgc` if they are",
            self.why,
            self.ran.join(", ")
        ))
    }
}

/// Take the limit away: the unit stopped (which runs `-rgc`), disabled and
/// removed, and the clocks reset directly as well in case it was never running.
fn take_away(env: &Env, deadline: Instant) -> Result<(), Undone> {
    let mut ran: Vec<&'static str> = Vec::new();
    let stop = |ran: &Vec<&'static str>, why: String| Undone {
        why,
        ran: ran.clone(),
    };
    let path = unit_path(env);
    if path.exists() {
        // A unit that is not loaded makes these fail; the file is what matters.
        let by = left(deadline).map_err(|w| stop(&ran, w))?;
        let _ = run_bounded_do(&env.systemctl, &["disable", "--now", UNIT], by);
        ran.push("disabled and stopped the unit");
    }
    remove(&path).map_err(|w| stop(&ran, w))?;
    remove(&wants_path(env)).map_err(|w| stop(&ran, w))?;
    ran.push("removed the unit");
    if path.parent().is_some_and(Path::exists) {
        let by = left(deadline).map_err(|w| stop(&ran, w))?;
        run_bounded_do(&env.systemctl, &["daemon-reload"], by).map_err(|w| stop(&ran, w))?;
        ran.push("reloaded systemd");
    }
    let by = left(deadline).map_err(|w| stop(&ran, w))?;
    run_bounded_do(&env.nvidia_smi, &["-rgc"], by).map_err(|w| stop(&ran, w))
}

/// What a systemd query answers: `is-enabled` and `is-active` exit 0 for yes
/// and print a state word for no. A query that timed out, or answered
/// something else, is `None`: unknown is not "no".
fn unit_is(env: &Env, query: &str, deadline: Instant) -> Option<bool> {
    const NO: [&str; 8] = [
        "inactive",
        "failed",
        "deactivating",
        "activating",
        "disabled",
        "not-found",
        "masked",
        "linked",
    ];
    let by = left(deadline).ok()?.min(Duration::from_secs(3));
    let out = run_captured(&env.systemctl, &[query, UNIT], by, &[]).ok()?;
    if out.success {
        return Some(true);
    }
    NO.contains(&out.stdout.trim()).then_some(false)
}

/// The names of the GPUs the driver reports.
fn read_names(env: &Env, limit: Duration) -> Vec<String> {
    run_bounded(
        &env.nvidia_smi,
        &["--query-gpu=name", "--format=csv,noheader"],
        limit,
    )
    .map(|out| out.lines().map(|l| l.trim().to_string()).collect())
    .unwrap_or_default()
}

pub struct SetGpuClockLimit;

impl Action for SetGpuClockLimit {
    type Req = proto::SetGpuClockLimit;
    type Rep = proto::GpuClockLimitSet;
    const NAME: &'static str = "SetGpuClockLimit";
    const TIMEOUT: Duration = Duration::from_secs(60);

    fn available(env: &Env) -> Result<(), String> {
        available(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_NVIDIA_SMI)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        match req.max_mhz {
            0 => Ok(()),
            m if (MIN_MHZ..=MAX_REQUEST_MHZ).contains(&m) => Ok(()),
            m => Err(format!(
                "{m} MHz is not a limit this helper sets: 0 for none, or {MIN_MHZ} up to the GPU's maximum"
            )),
        }
    }

    fn validate_host(req: &Self::Req, env: &Env) -> Result<(), String> {
        if req.max_mhz == 0 {
            return Ok(());
        }
        // One deadline for both reads, inside the action's own.
        let deadline = Instant::now() + VALIDATE_BUDGET;
        let names = read_names(env, left(deadline)?.min(Duration::from_secs(8)));
        if !names.iter().any(|n| n.contains(GB10)) {
            return Err(
                "this GPU is not a GB10: a limit is only offered there (removing one is allowed anywhere)"
                    .to_string(),
            );
        }
        match read_max(env, left(deadline)?.min(Duration::from_secs(8))) {
            Some(max) if req.max_mhz > max => Err(format!(
                "{} MHz is above this GPU's maximum of {max} MHz",
                req.max_mhz
            )),
            Some(_) => Ok(()),
            None => {
                Err("the GPU's maximum clock could not be read, so no limit is set".to_string())
            }
        }
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        available(env).map_err(failed)?;
        let deadline = Instant::now() + BUDGET;
        let forward = deadline - ROLLBACK_RESERVE;
        let _one_at_a_time = lock_until(forward).map_err(failed)?;
        let max = read_max(env, left(forward).map_err(failed)?).unwrap_or(0);
        if req.max_mhz == 0 {
            take_away(env, deadline).map_err(Undone::into_failure)?;
            return Ok(proto::GpuClockLimitSet {
                limit_mhz: 0,
                max_mhz: max,
                persisted: false,
                active: false,
            });
        }
        // The driver's own answer first, directly: a unit that fails to start
        // under Restart=on-failure would make `restart` wait out its timeout
        // and hide nvidia-smi's message. Nothing is written if it refuses.
        let range = format!("{MIN_MHZ},{}", req.max_mhz);
        run_bounded_do(
            &env.nvidia_smi,
            &["-lgc", &range],
            left(forward).map_err(failed)?,
        )
        .map_err(failed)?;
        let path = unit_path(env);
        let before = fs::read(&path).ok();
        if let Err(why) = put(&path, unit_text(req.max_mhz).as_bytes()) {
            // The clocks are limited now, with no unit to keep it: say so.
            return Err(partial(format!(
                "{why}; the limit is set on the running clocks but not kept across a restart"
            )));
        }
        let applied = (|| -> Result<(), String> {
            run_bounded_do(&env.systemctl, &["daemon-reload"], left(forward)?)?;
            run_bounded_do(&env.systemctl, &["enable", UNIT], left(forward)?)?;
            // Failed starts count against StartLimitBurst; only boot retries should.
            let _ = run_bounded_do(&env.systemctl, &["reset-failed", UNIT], left(forward)?);
            run_bounded_do(&env.systemctl, &["restart", UNIT], left(forward)?)
        })();
        if let Err(why) = applied {
            // Put the node back as it was: the old unit, or none. The failed
            // restart has already run the old unit's ExecStop (-rgc), so an old
            // limit is only back once it is started again.
            let back: Result<(), Failure> = match &before {
                Some(old) => put(&path, old)
                    .and_then(|()| {
                        run_bounded_do(&env.systemctl, &["daemon-reload"], left(deadline)?)?;
                        let _ = run_bounded_do(
                            &env.systemctl,
                            &["reset-failed", UNIT],
                            left(deadline)?,
                        );
                        run_bounded_do(&env.systemctl, &["restart", UNIT], left(deadline)?)
                    })
                    .map_err(failed),
                None => take_away(env, deadline).map_err(Undone::into_failure),
            };
            return match back {
                Ok(()) => Err(failed(format!("{why}; the node was put back as it was"))),
                Err(restore) => Err(partial(format!(
                    "{why}; putting the node back failed: {}; the clocks may still be limited or the old limit not applied",
                    restore.detail
                ))),
            };
        }
        Ok(proto::GpuClockLimitSet {
            limit_mhz: req.max_mhz,
            max_mhz: max,
            persisted: true,
            active: true,
        })
    }

    fn sample() -> Self::Req {
        proto::SetGpuClockLimit { max_mhz: 2200 }
    }

    /// Everything but the write: the driver's tool is there and the unit
    /// directory is one this unit may write.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        available(env)?;
        let dir = &env.systemd_dir;
        let c = std::ffi::CString::new(dir.as_os_str().as_encoded_bytes())
            .map_err(|e| e.to_string())?;
        // SAFETY: `access` reads a NUL-terminated path and nothing else.
        if unsafe { libc::access(c.as_ptr(), libc::W_OK) } != 0 {
            return Err(format!(
                "{} is not writable by this unit: {}",
                dir.display(),
                std::io::Error::last_os_error()
            ));
        }
        Ok(())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetGpuClockLimit(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::GpuClockLimitSet(rep)
    }
}

pub struct GetGpuClockLimit;

impl Action for GetGpuClockLimit {
    type Req = proto::GetGpuClockLimit;
    type Rep = proto::GpuClockLimitRead;
    const NAME: &'static str = "GetGpuClockLimit";
    const TIMEOUT: Duration = Duration::from_secs(15);

    fn available(env: &Env) -> Result<(), String> {
        available(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_NVIDIA_SMI)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(_req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        available(env).map_err(failed)?;
        let deadline = Instant::now() + READ_BUDGET;
        let limit = fs::read_to_string(unit_path(env))
            .map(|text| limit_in(&text))
            .unwrap_or(0);
        let max = left(deadline)
            .ok()
            .and_then(|by| read_max(env, by.min(Duration::from_secs(5))))
            .unwrap_or(0);
        // No limit of ours: nothing to be kept or applied, which is known.
        let (persisted, active) = if limit == 0 {
            (Some(false), Some(false))
        } else {
            (
                unit_is(env, "is-enabled", deadline),
                unit_is(env, "is-active", deadline),
            )
        };
        Ok(proto::GpuClockLimitRead {
            limit_mhz: limit,
            max_mhz: max,
            persisted,
            active,
        })
    }

    fn sample() -> Self::Req {
        proto::GetGpuClockLimit {}
    }

    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        available(env)
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::GetGpuClockLimit(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::GpuClockLimitRead(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    /// A script that appends its argv to `<dir>/<name>.log`, then runs `body`.
    fn recorder(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        crate::testutil::write_executable(
            &path,
            format!(
                "#!/bin/sh\necho \"$@\" >> {}/{name}.log\n{body}\n",
                dir.display()
            ),
        );
        path
    }

    fn log(dir: &Path, name: &str) -> String {
        fs::read_to_string(dir.join(format!("{name}.log"))).unwrap_or_default()
    }

    /// A node whose driver says its maximum is 3003 MHz and whose manager
    /// answers `systemctl_body`.
    fn env_in(dir: &TempDir, systemctl_body: &str) -> Env {
        let systemd_dir = dir.path().join("system");
        fs::create_dir_all(systemd_dir.join("multi-user.target.wants")).unwrap();
        Env {
            systemd_dir,
            nvidia_smi: recorder(
                dir.path(),
                "nvidia-smi",
                "case \"$1\" in --query-gpu=clocks.max.gr) echo 3003;; --query-gpu=name) echo 'NVIDIA GB10';; esac",
            ),
            systemctl: recorder(dir.path(), "systemctl", systemctl_body),
            ..Env::default()
        }
    }

    fn set(max_mhz: u32) -> proto::SetGpuClockLimit {
        proto::SetGpuClockLimit { max_mhz }
    }

    #[test]
    fn only_zero_or_a_bounded_number_is_accepted() {
        assert!(SetGpuClockLimit::validate(&set(0)).is_ok());
        assert!(SetGpuClockLimit::validate(&set(2200)).is_ok());
        assert!(SetGpuClockLimit::validate(&set(MIN_MHZ)).is_ok());
        assert!(SetGpuClockLimit::validate(&set(MIN_MHZ - 1)).is_err());
        assert!(SetGpuClockLimit::validate(&set(1)).is_err());
        assert!(SetGpuClockLimit::validate(&set(MAX_REQUEST_MHZ + 1)).is_err());
    }

    #[test]
    fn a_limit_above_the_gpus_maximum_is_refused_on_the_node() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        assert!(SetGpuClockLimit::validate_host(&set(3003), &env).is_ok());
        let why = SetGpuClockLimit::validate_host(&set(3004), &env).unwrap_err();
        assert!(why.contains("3003"), "{why}");
        // No maximum read, no limit set.
        let blind = Env {
            nvidia_smi: recorder(dir.path(), "blind", "echo '[N/A]'"),
            ..env_in(&dir, "exit 0")
        };
        assert!(SetGpuClockLimit::validate_host(&set(2200), &blind).is_err());
        assert!(SetGpuClockLimit::validate_host(&set(0), &blind).is_ok());
    }

    #[test]
    fn the_unit_is_fixed_text_with_one_number() {
        let text = unit_text(2200);
        assert!(text.contains("ExecStart=/usr/bin/nvidia-smi -lgc 1400,2200\n"));
        assert!(text.contains("ExecStop=-/usr/bin/nvidia-smi -rgc\n"));
        assert!(text.contains("TimeoutStartSec=30\n"));
        assert!(text.contains("StartLimitBurst=5\n"));
        assert_eq!(text.matches("2200").count(), 1);
        assert_eq!(limit_in(&text), 2200);
        assert_eq!(limit_in("[Unit]\n"), 0);
    }

    #[test]
    fn setting_writes_the_unit_then_enables_and_restarts_it() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        let done = SetGpuClockLimit::run(&set(2200), &env).unwrap();
        assert_eq!(
            (done.limit_mhz, done.max_mhz, done.persisted),
            (2200, 3003, true)
        );
        assert_eq!(
            fs::read_to_string(env.systemd_dir.join(UNIT)).unwrap(),
            unit_text(2200)
        );
        assert_eq!(
            log(dir.path(), "systemctl"),
            format!("daemon-reload\nenable {UNIT}\nreset-failed {UNIT}\nrestart {UNIT}\n")
        );
        // The driver was asked directly, first.
        assert!(
            log(dir.path(), "nvidia-smi").contains("-lgc 1400,2200"),
            "{}",
            log(dir.path(), "nvidia-smi")
        );
        // No temp file is left behind.
        assert_eq!(fs::read_dir(&env.systemd_dir).unwrap().count(), 2);
    }

    #[test]
    fn reading_gives_the_limit_and_the_unit_s_own_state() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        let none = GetGpuClockLimit::run(&proto::GetGpuClockLimit {}, &env).unwrap();
        assert_eq!(
            (none.limit_mhz, none.max_mhz, none.persisted, none.active),
            (0, 3003, Some(false), Some(false))
        );
        SetGpuClockLimit::run(&set(2200), &env).unwrap();
        let held = GetGpuClockLimit::run(&proto::GetGpuClockLimit {}, &env).unwrap();
        assert_eq!(
            (held.limit_mhz, held.persisted, held.active),
            (2200, Some(true), Some(true))
        );
        // A unit that failed at boot: enabled, not active.
        let failed_at_boot = Env {
            systemctl: recorder(
                dir.path(),
                "boot",
                "if [ \"$1\" = is-active ]; then echo inactive; exit 3; fi; exit 0",
            ),
            ..env_in(&dir, "exit 0")
        };
        let read = GetGpuClockLimit::run(&proto::GetGpuClockLimit {}, &failed_at_boot).unwrap();
        assert_eq!(
            (read.limit_mhz, read.persisted, read.active),
            (2200, Some(true), Some(false))
        );
    }

    #[test]
    fn off_stops_and_removes_the_unit_and_resets_the_clocks() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetGpuClockLimit::run(&set(2200), &env).unwrap();
        let done = SetGpuClockLimit::run(&set(0), &env).unwrap();
        assert_eq!((done.limit_mhz, done.persisted), (0, false));
        assert!(!env.systemd_dir.join(UNIT).exists());
        assert!(log(dir.path(), "systemctl").contains(&format!("disable --now {UNIT}")));
        assert!(log(dir.path(), "nvidia-smi").contains("-rgc"));
    }

    #[test]
    fn off_on_a_node_with_no_unit_still_resets_the_clocks() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetGpuClockLimit::run(&set(0), &env).unwrap();
        assert!(log(dir.path(), "nvidia-smi").contains("-rgc"));
        assert!(!log(dir.path(), "systemctl").contains("disable"));
    }

    #[test]
    fn a_restart_that_fails_puts_the_node_back_as_it_was() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "case \"$1\" in restart) echo boom >&2; exit 1;; esac");
        let why = SetGpuClockLimit::run(&set(2200), &env).unwrap_err();
        assert!(why.detail.contains("put back as it was"), "{}", why.detail);
        assert!(!env.systemd_dir.join(UNIT).exists());
    }

    #[test]
    fn a_failed_change_over_an_old_limit_keeps_the_old_unit() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetGpuClockLimit::run(&set(2000), &env).unwrap();
        let broken = Env {
            systemctl: recorder(
                dir.path(),
                "broken",
                "case \"$1\" in restart) exit 1;; esac",
            ),
            ..env_in(&dir, "exit 0")
        };
        SetGpuClockLimit::run(&set(2400), &broken).unwrap_err();
        assert_eq!(
            fs::read_to_string(env.systemd_dir.join(UNIT)).unwrap(),
            unit_text(2000)
        );
    }

    /// A manager whose `restart` fails only while the unit file holds `bad`.
    fn refusing(dir: &TempDir, bad: u32) -> Env {
        let unit = dir.path().join("system").join(UNIT);
        env_in(
            dir,
            &format!(
                "if [ \"$1\" = restart ] && grep -q ',{bad}' {}; then exit 1; fi",
                unit.display()
            ),
        )
    }

    #[test]
    fn a_failed_change_over_an_old_limit_starts_the_old_unit_again() {
        let dir = tempfile::tempdir().unwrap();
        let env = refusing(&dir, 2400);
        SetGpuClockLimit::run(&set(2000), &env).unwrap();
        let why = SetGpuClockLimit::run(&set(2400), &env).unwrap_err();
        assert!(why.detail.contains("put back as it was"), "{}", why.detail);
        assert_eq!(
            fs::read_to_string(env.systemd_dir.join(UNIT)).unwrap(),
            unit_text(2000)
        );
        // Enabling and restarting the new one, then restarting the old one.
        let restarts = log(dir.path(), "systemctl")
            .lines()
            .filter(|l| l.starts_with("restart"))
            .count();
        assert_eq!(restarts, 3, "{}", log(dir.path(), "systemctl"));
    }

    #[test]
    fn an_old_unit_that_will_not_start_again_is_reported_partial() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetGpuClockLimit::run(&set(2000), &env).unwrap();
        let broken = Env {
            systemctl: recorder(
                dir.path(),
                "broken",
                "case \"$1\" in restart) exit 1;; esac",
            ),
            ..env_in(&dir, "exit 0")
        };
        let why = SetGpuClockLimit::run(&set(2400), &broken).unwrap_err();
        assert!(
            why.detail.contains("putting the node back failed"),
            "{}",
            why.detail
        );
    }

    #[test]
    fn a_gpu_that_is_not_a_gb10_is_refused_a_limit_but_may_have_it_removed() {
        let dir = tempfile::tempdir().unwrap();
        let other = Env {
            nvidia_smi: recorder(
                dir.path(),
                "other",
                "case \"$1\" in --query-gpu=clocks.max.gr) echo 3003;; --query-gpu=name) echo 'NVIDIA RTX 6000';; esac",
            ),
            ..env_in(&dir, "exit 0")
        };
        let why = SetGpuClockLimit::validate_host(&set(2200), &other).unwrap_err();
        assert!(why.contains("not a GB10"), "{why}");
        assert!(SetGpuClockLimit::validate_host(&set(0), &other).is_ok());
    }

    #[test]
    fn a_take_away_that_stops_half_way_is_partial_and_names_the_clocks() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetGpuClockLimit::run(&set(2200), &env).unwrap();
        let stuck = Env {
            nvidia_smi: recorder(
                dir.path(),
                "stuck",
                "case \"$1\" in -rgc) exit 1;; --query-gpu=clocks.max.gr) echo 3003;; esac",
            ),
            ..env_in(&dir, "exit 0")
        };
        let why = SetGpuClockLimit::run(&set(0), &stuck).unwrap_err();
        assert_eq!(why.kind, crate::proto::FailureKind::Partial as i32);
        assert!(why.detail.contains("removed the unit"), "{}", why.detail);
        assert!(
            why.detail.contains("may still be limited"),
            "{}",
            why.detail
        );
        assert!(!env.systemd_dir.join(UNIT).exists());
    }

    #[test]
    fn two_requests_at_once_never_remove_what_the_other_set() {
        let dir = tempfile::tempdir().unwrap();
        // The second request's restart fails; the first must still hold its limit.
        let env = refusing(&dir, 2400);
        let (a, b) = (env.clone(), env.clone());
        let first = std::thread::spawn(move || SetGpuClockLimit::run(&set(2000), &a));
        let second = std::thread::spawn(move || SetGpuClockLimit::run(&set(2400), &b));
        let (first, second) = (first.join().unwrap(), second.join().unwrap());
        assert!(second.is_err());
        // Whichever ran first, the unit on disk is the one that was reported set.
        let held = limit_in(&fs::read_to_string(env.systemd_dir.join(UNIT)).unwrap_or_default());
        assert_eq!(first.is_ok(), held == 2000, "{first:?} {held}");
    }

    #[test]
    fn a_systemctl_that_does_not_answer_is_unknown_not_not_applied() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetGpuClockLimit::run(&set(2200), &env).unwrap();
        let silent = Env {
            systemctl: recorder(dir.path(), "silent", "exit 1"),
            ..env_in(&dir, "exit 0")
        };
        let read = GetGpuClockLimit::run(&proto::GetGpuClockLimit {}, &silent).unwrap();
        assert_eq!(
            (read.limit_mhz, read.persisted, read.active),
            (2200, None, None)
        );
    }

    #[test]
    fn the_driver_is_asked_first_and_its_own_refusal_is_the_answer() {
        let dir = tempfile::tempdir().unwrap();
        let env = Env {
            nvidia_smi: recorder(
                dir.path(),
                "refuse",
                "case \"$1\" in -lgc) echo 'not supported on this GPU' >&2; exit 4;; --query-gpu=clocks.max.gr) echo 3003;; esac",
            ),
            ..env_in(&dir, "exit 0")
        };
        let why = SetGpuClockLimit::run(&set(2200), &env).unwrap_err();
        assert!(why.detail.contains("-lgc 1400,2200"), "{}", why.detail);
        // Nothing was written or started.
        assert!(!env.systemd_dir.join(UNIT).exists());
        assert_eq!(log(dir.path(), "systemctl"), "");
    }

    #[test]
    fn failed_starts_are_reset_before_the_restart_and_before_the_rollback() {
        let dir = tempfile::tempdir().unwrap();
        let env = refusing(&dir, 2400);
        SetGpuClockLimit::run(&set(2000), &env).unwrap();
        SetGpuClockLimit::run(&set(2400), &env).unwrap_err();
        let calls = log(dir.path(), "systemctl");
        let lines: Vec<&str> = calls.lines().collect();
        for (i, line) in lines.iter().enumerate() {
            if line.starts_with("restart") {
                assert!(lines[i - 1].starts_with("reset-failed"), "{calls}");
            }
        }
    }

    #[test]
    fn a_node_with_no_driver_is_unavailable_and_says_it_lacks_hardware() {
        let env = Env {
            nvidia_smi: PathBuf::from("/nonexistent/nvidia-smi"),
            ..Env::default()
        };
        let why = SetGpuClockLimit::available(&env).unwrap_err();
        assert!(SetGpuClockLimit::lacks_hardware(&why));
        assert!(GetGpuClockLimit::lacks_hardware(
            &GetGpuClockLimit::available(&env).unwrap_err()
        ));
    }
}
