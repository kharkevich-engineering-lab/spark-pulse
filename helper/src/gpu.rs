//! GPU persistence mode as a helper repair (#406), hosted by `actions`.
//!
//! `SetGpuPersistence` takes no argument, so a caller names no command and no
//! unit. It prefers `nvidia-persistenced.service` where the node has the unit
//! (`systemctl enable --now`, which survives a reboot) and falls back to
//! `nvidia-smi -pm 1` (until the next boot). Both are a fixed argv under an
//! empty environment, each bounded by what is left of one deadline.

use crate::catalogue::{Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure};
use crate::services::failed;
use crate::tunings::{run_bounded, unit_missing};
use std::time::{Duration, Instant};

const UNIT: &str = "nvidia-persistenced.service";
const NO_NVIDIA_SMI: &str = "nvidia-smi is missing: ";
/// Every command's bound, and the whole action's (the action's own timeout is
/// above it, so a slow step is named here rather than cut off by the server).
const STEP_TIMEOUT: Duration = Duration::from_secs(30);
const BUDGET: Duration = Duration::from_secs(50);

/// Whether the node has the persistence daemon's unit. A node without systemd
/// has none; one whose manager does not answer is an error, never "no unit".
fn has_unit(env: &Env, limit: Duration) -> Result<bool, String> {
    if !env.systemctl.exists() {
        return Ok(false);
    }
    Ok(!unit_missing(env, UNIT, limit)?)
}

fn left(deadline: Instant) -> Result<Duration, String> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        Err("the change ran out of its time budget".to_string())
    } else {
        Ok(left.min(STEP_TIMEOUT))
    }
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
        Self::available(env).map_err(failed)?;
        let deadline = Instant::now() + BUDGET;
        if has_unit(env, left(deadline).map_err(failed)?).map_err(failed)? {
            run_bounded(
                &env.systemctl,
                &["enable", "--now", UNIT],
                left(deadline).map_err(failed)?,
            )
            .map_err(failed)?;
            return Ok(proto::GpuPersistenceSet {
                method: "nvidia-persistenced".to_string(),
            });
        }
        run_bounded(
            &env.nvidia_smi,
            &["-pm", "1"],
            left(deadline).map_err(failed)?,
        )
        .map_err(failed)?;
        Ok(proto::GpuPersistenceSet {
            method: "nvidia-smi".to_string(),
        })
    }

    fn sample() -> Self::Req {
        proto::SetGpuPersistence {}
    }

    /// What can be read without changing anything: the driver's tool is there
    /// and, where systemd is, the manager answers about the unit.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        Self::available(env)?;
        has_unit(env, STEP_TIMEOUT).map(|_| ())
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
    use std::os::unix::fs::PermissionsExt;
    use std::path::{Path, PathBuf};

    fn script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        path
    }

    /// An env whose `nvidia-smi` and `systemctl` append their argv to `log`;
    /// `systemctl show` answers `load_state`.
    fn env(dir: &Path, load_state: &str, smi_exit: u8) -> (Env, PathBuf) {
        let log = dir.join("log");
        let systemctl = script(
            dir,
            "systemctl",
            &format!(
                "if [ \"$1\" = show ]; then echo {load_state}; exit 0; fi\n\
                 echo \"systemctl $@\" >> {}",
                log.display()
            ),
        );
        let nvidia_smi = script(
            dir,
            "nvidia-smi",
            &format!(
                "echo \"nvidia-smi $@\" >> {}; exit {smi_exit}",
                log.display()
            ),
        );
        let env = Env {
            systemctl,
            nvidia_smi,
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
        let (env, log) = env(dir.path(), "loaded", 0);
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-persistenced");
        assert_eq!(
            logged(&log),
            "systemctl enable --now nvidia-persistenced.service\n"
        );
    }

    #[test]
    fn a_node_without_the_unit_runs_nvidia_smi_as_argv() {
        let dir = tempfile::tempdir().unwrap();
        let (env, log) = env(dir.path(), "not-found", 0);
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-smi");
        assert_eq!(logged(&log), "nvidia-smi -pm 1\n");
    }

    #[test]
    fn a_node_without_systemd_runs_nvidia_smi() {
        let dir = tempfile::tempdir().unwrap();
        let (mut env, log) = env(dir.path(), "loaded", 0);
        env.systemctl = dir.path().join("no-systemctl");
        let rep = SetGpuPersistence::run(&proto::SetGpuPersistence {}, &env).unwrap();
        assert_eq!(rep.method, "nvidia-smi");
        assert_eq!(logged(&log), "nvidia-smi -pm 1\n");
    }

    #[test]
    fn a_failing_command_is_a_failure_not_a_success() {
        let dir = tempfile::tempdir().unwrap();
        let (env, _) = env(dir.path(), "not-found", 1);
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
