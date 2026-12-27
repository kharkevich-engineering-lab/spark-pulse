//! GPU persistence mode as a helper repair (#406), hosted by `actions`.
//!
//! `SetGpuPersistence` takes no argument, so a caller names no command and no
//! unit. It prefers `nvidia-persistenced.service` where the node has the unit
//! (`systemctl enable --now`, which survives a reboot) and falls back to
//! `nvidia-smi -pm 1` (until the next boot). Both are a fixed argv under an
//! empty environment, each bounded by what is left of one deadline.

use crate::catalogue::{Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure};
use crate::services::{failed, partial};
use crate::tunings::{run_bounded, run_bounded_do, unit_missing};
use std::time::{Duration, Instant};

const UNIT: &str = "nvidia-persistenced.service";
const NO_NVIDIA_SMI: &str = "nvidia-smi is missing: ";
/// Every command's bound, and the whole action's (the action's own timeout is
/// above it, so a slow step is named here rather than cut off by the server).
const STEP_TIMEOUT: Duration = Duration::from_secs(30);
const BUDGET: Duration = Duration::from_secs(50);

/// How often the mode is read while the daemon is given time to set it.
const POLL_EVERY: Duration = Duration::from_millis(250);

/// The persistence mode of every GPU as the driver reports it right now:
/// `enabled` (all of them), `disabled` (any), `not_reported` (`N/A`, a GB10's
/// answer) or `unknown` (the query itself failed).
fn read_mode(env: &Env, limit: Duration) -> &'static str {
    match run_bounded(
        &env.nvidia_smi,
        &["--query-gpu=persistence_mode", "--format=csv,noheader"],
        limit,
    ) {
        Ok(out) => classify(&out),
        Err(_) => "unknown",
    }
}

fn classify(out: &str) -> &'static str {
    let lines: Vec<&str> = out
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    if lines.is_empty() {
        "unknown"
    } else if lines.iter().any(|l| l.eq_ignore_ascii_case("disabled")) {
        "disabled"
    } else if lines.iter().all(|l| l.eq_ignore_ascii_case("enabled")) {
        "enabled"
    } else {
        "not_reported"
    }
}

/// Read the mode until it is settled, for at most the env's settle time (and
/// what is left of the deadline): a daemon takes a moment. `disabled` and
/// `unknown` are both "not yet": one failed query while the daemon takes over
/// is not an answer. `enabled` and `not_reported` (a GB10's `N/A`) are final.
fn settled_mode(env: &Env, deadline: Instant) -> Result<&'static str, String> {
    let until = (Instant::now() + env.persistence_settle).min(deadline);
    loop {
        let mode = read_mode(env, left(deadline)?);
        if !matches!(mode, "disabled" | "unknown") || Instant::now() >= until {
            return Ok(mode);
        }
        std::thread::sleep(POLL_EVERY);
    }
}

/// What the node says about the persistence daemon's unit.
enum UnitState {
    Present,
    /// No systemd, or systemd has no such unit: the flag is the way.
    Absent,
    /// The manager failed to answer (timeout, bus error): the flag is the way
    /// too, but the reply says the unit was not looked at.
    Unanswered,
}

fn unit_state(env: &Env, limit: Duration) -> UnitState {
    if !env.systemctl.exists() {
        return UnitState::Absent;
    }
    match unit_missing(env, UNIT, limit) {
        Ok(false) => UnitState::Present,
        Ok(true) => UnitState::Absent,
        Err(_) => UnitState::Unanswered,
    }
}

fn left(deadline: Instant) -> Result<Duration, String> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        Err("the change ran out of its time budget".to_string())
    } else {
        Ok(left.min(STEP_TIMEOUT))
    }
}

/// The whole change, within `budget`.
fn run_within(env: &Env, budget: Duration) -> Result<proto::GpuPersistenceSet, Failure> {
    SetGpuPersistence::available(env).map_err(failed)?;
    let deadline = Instant::now() + budget;
    let flag = |deadline| -> Result<(), String> {
        run_bounded_do(&env.nvidia_smi, &["-pm", "1"], left(deadline)?)
    };
    let state = unit_state(env, left(deadline).map_err(failed)?);
    if matches!(state, UnitState::Present) {
        run_bounded_do(
            &env.systemctl,
            &["enable", "--now", UNIT],
            left(deadline).map_err(failed)?,
        )
        .map_err(failed)?;
        // From here the node has been changed: running out of time is an
        // answer (`unknown`, with what was done), never a failure that would
        // be run again another way over a unit already enabled.
        let mut flag_run = false;
        // The unit being enabled is not the mode being on: a daemon started
        // with `--no-persistence-mode` leaves it off. Read it back, and if it
        // stays off, set it with the flag as well. Running out of time is
        // `unknown`; the flag itself failing is a failure, said to be partial
        // because the unit is already enabled.
        let observed = match settled_mode(env, deadline) {
            Err(_) => "unknown",
            Ok(observed) if !matches!(observed, "disabled" | "unknown") => observed,
            // Still off, or the read itself never answered: the flag once, and
            // its exit status and the read-back are the real answers.
            Ok(_) => match left(deadline) {
                Err(_) => "unknown",
                Ok(limit) => {
                    flag_run = true;
                    if let Err(why) = run_bounded_do(&env.nvidia_smi, &["-pm", "1"], limit) {
                        return Err(partial(format!(
                            "{UNIT} was enabled, then the flag failed: {why}"
                        )));
                    }
                    left(deadline).map_or("unknown", |limit| read_mode(env, limit))
                }
            },
        };
        return Ok(proto::GpuPersistenceSet {
            method: "nvidia-persistenced".to_string(),
            observed: observed.to_string(),
            flag_run,
            manager_unanswered: false,
        });
    }
    flag(deadline).map_err(failed)?;
    let observed = read_mode(env, left(deadline).map_err(failed)?);
    Ok(proto::GpuPersistenceSet {
        method: "nvidia-smi".to_string(),
        observed: observed.to_string(),
        flag_run: true,
        manager_unanswered: matches!(state, UnitState::Unanswered),
    })
}

pub struct SetGpuPersistence;

impl Action for SetGpuPersistence {
    type Req = proto::SetGpuPersistence;
    type Rep = proto::GpuPersistenceSet;
    const NAME: &'static str = "SetGpuPersistence";
    const TIMEOUT: Duration = Duration::from_secs(60);

    /// A node with no driver has nothing to persist.
    fn available(env: &Env) -> Result<(), String> {
        if env.nvidia_smi.exists() {
            Ok(())
        } else {
            Err(format!("{NO_NVIDIA_SMI}{}", env.nvidia_smi.display()))
        }
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_NVIDIA_SMI)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(_req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        run_within(env, BUDGET)
    }

    fn sample() -> Self::Req {
        proto::SetGpuPersistence {}
    }

    /// What can be read without changing anything: the driver's tool is there.
    /// A manager that does not answer about the unit is not a reason to
    /// refuse, since the flag is the fallback.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        Self::available(env)
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetGpuPersistence(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::GpuPersistenceSet(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::{Path, PathBuf};

    fn script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        crate::testutil::write_executable(&path, format!("#!/bin/sh\n{body}\n"));
        path
    }

    /// An env whose `nvidia-smi` and `systemctl` append their argv to `log` and
    /// share a mode file. `systemctl show` answers `load_state`; `enable` sets
    /// the mode at once (`now`), after a delay (`later`) or never (`never`: a
    /// daemon started with `--no-persistence-mode`).
    fn env(dir: &Path, load_state: &str, daemon: &str, smi_exit: u8) -> (Env, PathBuf) {
        let log = dir.join("log");
        let mode = dir.join("mode");
        std::fs::write(&mode, "Disabled\n").unwrap();
        let on_enable = match daemon {
            "now" => format!("echo Enabled > {}", mode.display()),
            "later" => format!(
                "(sleep 0.6; echo Enabled > {}) >/dev/null 2>&1 &",
                mode.display()
            ),
            _ => ":".to_string(),
        };
        let systemctl = script(
            dir,
            "systemctl",
            &format!(
                "if [ \"$1\" = show ]; then echo {load_state}; exit 0; fi\n\
                 echo \"systemctl $@\" >> {}\n{on_enable}",
                log.display()
            ),
        );
        let nvidia_smi = script(
            dir,
            "nvidia-smi",
            &format!(
                "case \"$1\" in\n\
                 -pm) echo \"nvidia-smi $@\" >> {log}; [ {smi_exit} = 0 ] && echo Enabled > {mode}; exit {smi_exit};;\n\
                 *) cat {mode};;\nesac",
                log = log.display(),
                mode = mode.display()
            ),
        );
        let env = Env {
            systemctl,
            nvidia_smi,
            persistence_settle: Duration::from_millis(2000),
            ..Env::default()
        };
        (env, log)
    }

    fn logged(log: &Path) -> String {
        std::fs::read_to_string(log).unwrap_or_default()
    }

    #[test]
    fn a_node_with_the_unit_enables_it_and_never_runs_the_flag() {
        let dir = tempfile::tempdir().unwrap();
        let (env, log) = env(dir.path(), "loaded", "now", 0);
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-persistenced");
        assert_eq!(rep.observed, "enabled");
        assert!(!rep.flag_run);
        assert_eq!(
            logged(&log),
            "systemctl enable --now nvidia-persistenced.service\n"
        );
    }

    #[test]
    fn a_daemon_that_is_slow_to_set_the_mode_is_waited_for() {
        let dir = tempfile::tempdir().unwrap();
        let (env, log) = env(dir.path(), "loaded", "later", 0);
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.observed, "enabled");
        assert!(!rep.flag_run, "{}", logged(&log));
    }

    #[test]
    fn a_daemon_that_leaves_the_mode_off_gets_the_flag_too_and_the_reply_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, log) = env(dir.path(), "loaded", "never", 0);
        env.persistence_settle = Duration::from_millis(300);
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-persistenced");
        assert!(rep.flag_run);
        assert_eq!(rep.observed, "enabled");
        assert_eq!(
            logged(&log),
            "systemctl enable --now nvidia-persistenced.service\nnvidia-smi -pm 1\n"
        );
    }

    #[test]
    fn a_flag_that_fails_after_the_unit_is_enabled_is_a_partial_failure() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, log) = env(dir.path(), "loaded", "never", 1);
        env.persistence_settle = Duration::from_millis(200);
        let err = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap_err();
        assert_eq!(err.kind, proto::FailureKind::Partial as i32, "{err:?}");
        assert!(err.detail.starts_with("partial: "), "{}", err.detail);
        assert!(
            logged(&log).ends_with("nvidia-smi -pm 1\n"),
            "{}",
            logged(&log)
        );
    }

    #[test]
    fn a_mode_that_stays_off_after_both_is_reported_as_off_not_as_success() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, _) = env(dir.path(), "loaded", "never", 0);
        env.persistence_settle = Duration::from_millis(200);
        // The flag "succeeds" but the driver keeps reporting disabled.
        script(
            dir.path(),
            "nvidia-smi",
            "case \"$1\" in -pm) exit 0;; *) echo Disabled;; esac",
        );
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.observed, "disabled");
        assert!(rep.flag_run);
    }

    #[test]
    fn a_node_without_the_unit_runs_nvidia_smi_as_argv() {
        let dir = tempfile::tempdir().unwrap();
        let (env, log) = env(dir.path(), "not-found", "never", 0);
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-smi");
        assert_eq!(rep.observed, "enabled");
        assert_eq!(logged(&log), "nvidia-smi -pm 1\n");
    }

    #[test]
    fn the_readings_are_told_apart() {
        assert_eq!(classify("Enabled\nEnabled\n"), "enabled");
        assert_eq!(classify("Enabled\nDisabled\n"), "disabled");
        assert_eq!(classify("[N/A]\n"), "not_reported");
        assert_eq!(classify(""), "unknown");
    }

    #[test]
    fn one_failed_query_while_the_daemon_takes_over_is_not_the_answer() {
        let dir = tempfile::tempdir().unwrap();
        let (env, _) = env(dir.path(), "loaded", "now", 0);
        // The first read fails, the second says enabled.
        let first = dir.path().join("first");
        script(
            dir.path(),
            "nvidia-smi",
            &format!(
                "case \"$1\" in -pm) exit 0;; esac\n\
                 if [ ! -e {f} ]; then : > {f}; exit 9; fi\necho Enabled",
                f = first.display()
            ),
        );
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.observed, "enabled");
        assert!(!rep.flag_run);
    }

    #[test]
    fn a_deadline_after_the_unit_is_enabled_is_an_unknown_reading_not_a_failure() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, log) = env(dir.path(), "loaded", "never", 0);
        env.persistence_settle = Duration::from_secs(300);
        // Every read fails, so the settle loop runs until the budget does.
        script(
            dir.path(),
            "nvidia-smi",
            "case \"$1\" in -pm) exit 0;; *) exit 9;; esac",
        );
        let rep = run_within(&env, Duration::from_secs(1)).unwrap();
        assert_eq!(rep.method, "nvidia-persistenced");
        assert_eq!(rep.observed, "unknown");
        assert!(logged(&log).contains("enable --now"));
    }

    #[test]
    fn a_manager_that_does_not_answer_falls_back_to_the_flag() {
        let dir = tempfile::tempdir().unwrap();
        let (env, log) = env(dir.path(), "loaded", "never", 0);
        script(dir.path(), "systemctl", "exit 1");
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-smi");
        assert!(rep.manager_unanswered);
        assert_eq!(logged(&log), "nvidia-smi -pm 1\n");
    }

    #[test]
    fn a_settle_window_that_ends_on_unknown_tries_the_flag_once() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, log) = env(dir.path(), "loaded", "never", 0);
        env.persistence_settle = Duration::from_millis(300);
        // Reads never answer; the flag works and the read-back after it does.
        let flagged = dir.path().join("flagged");
        script(
            dir.path(),
            "nvidia-smi",
            &format!(
                "case \"$1\" in -pm) echo \"nvidia-smi $@\" >> {log}; : > {f}; exit 0;; esac\n\
                 if [ -e {f} ]; then echo Enabled; else exit 9; fi",
                log = log.display(),
                f = flagged.display()
            ),
        );
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert!(rep.flag_run);
        assert_eq!(rep.observed, "enabled");
        assert!(!rep.manager_unanswered);
        assert!(
            logged(&log).ends_with("nvidia-smi -pm 1\n"),
            "{}",
            logged(&log)
        );
    }

    #[test]
    fn a_node_without_systemd_runs_nvidia_smi() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, log) = env(dir.path(), "loaded", "now", 0);
        env.systemctl = dir.path().join("no-systemctl");
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-smi");
        assert!(!rep.manager_unanswered);
        assert_eq!(logged(&log), "nvidia-smi -pm 1\n");
    }

    #[test]
    fn a_failing_command_is_a_failure_not_a_success() {
        let dir = tempfile::tempdir().unwrap();
        let (env, _) = env(dir.path(), "not-found", "never", 1);
        let failure = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap_err();
        assert!(failure.detail.contains("nvidia-smi"), "{}", failure.detail);
    }

    #[test]
    fn a_node_with_no_driver_is_unavailable_and_says_it_lacks_hardware() {
        let env = Env {
            nvidia_smi: PathBuf::from("/nonexistent/nvidia-smi"),
            ..Env::default()
        };
        let why = SetGpuPersistence::available(&env).unwrap_err();
        assert!(SetGpuPersistence::lacks_hardware(&why), "{why}");
    }
}
