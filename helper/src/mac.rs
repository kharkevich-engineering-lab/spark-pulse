//! A Mac's root actions (#532), hosted by its one unit, `actions`.
//!
//! Each runs one program macOS ships, by a fixed argv and an empty environment,
//! and reads the result back: a caller gives a number, never a word.

use crate::catalogue::{Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure, FailureKind};
use crate::services::failed;
use crate::tunings::run_bounded;
use std::io::Write as _;
use std::path::PathBuf;
use std::time::Duration;

const STEP: Duration = Duration::from_secs(10);
/// `purge` waits for the disk.
const PURGE: Duration = Duration::from_secs(60);
const WIRED_LIMIT: &str = "iogpu.wired_limit_mb";
/// What the GPU may never be given: macOS and the agent need it. The larger of
/// 3 GiB and an eighth of the memory, until #530 has measured it.
const KEEP_MB: u64 = 3 * 1024;
const KEEP_SHARE: u64 = 8;
/// A limit under half the memory would be below macOS's own choice.
const LEAST_SHARE: u64 = 2;

#[derive(Debug, Clone)]
pub struct MacEnv {
    pub sysctl: PathBuf,
    pub purge: PathBuf,
    pub pmset: PathBuf,
    /// The wired limit to apply again after a reboot. No file is macOS's own.
    pub wired_limit_file: PathBuf,
}

impl Default for MacEnv {
    fn default() -> Self {
        MacEnv {
            sysctl: PathBuf::from("/usr/sbin/sysctl"),
            purge: PathBuf::from("/usr/sbin/purge"),
            pmset: PathBuf::from("/usr/bin/pmset"),
            wired_limit_file: PathBuf::from("/etc/spark-pulse/gpu-wired-limit-mb"),
        }
    }
}

fn there(program: &std::path::Path) -> Result<(), String> {
    program
        .exists()
        .then_some(())
        .ok_or_else(|| format!("{} is missing", program.display()))
}

fn sysctl_number(env: &Env, name: &str) -> Result<u64, String> {
    let out = run_bounded(&env.mac.sysctl, &["-n", name], STEP)?;
    out.trim()
        .parse()
        .map_err(|_| format!("{name} reads {:?}, not a number", out.trim()))
}

/// The limits a Mac with `memory_mb` may be given. Pure.
fn bounds(memory_mb: u64) -> (u64, u64) {
    (
        memory_mb / LEAST_SHARE,
        memory_mb.saturating_sub(KEEP_MB.max(memory_mb / KEEP_SHARE)),
    )
}

fn check_limit(limit_mb: u32, memory_mb: u64) -> Result<(), String> {
    let (least, most) = bounds(memory_mb);
    if limit_mb == 0 || (least..=most).contains(&u64::from(limit_mb)) {
        return Ok(());
    }
    Err(format!(
        "a Mac with {memory_mb} MB takes a limit of {least} to {most} MB, or 0, not {limit_mb}"
    ))
}

fn write_limit(env: &Env, limit_mb: u32) -> Result<(), String> {
    let setting = format!("{WIRED_LIMIT}={limit_mb}");
    run_bounded(&env.mac.sysctl, &[&setting], STEP).map(|_| ())
}

fn record_limit(env: &Env, limit_mb: u32) -> std::io::Result<()> {
    let path = &env.mac.wired_limit_file;
    if limit_mb == 0 {
        return match std::fs::remove_file(path) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
            _ => Ok(()),
        };
    }
    let new = path.with_extension("new");
    // On disk before the rename: a power cut must not leave an empty record.
    let mut file = std::fs::File::create(&new)?;
    file.write_all(format!("{limit_mb}\n").as_bytes())?;
    file.sync_all()?;
    std::fs::rename(&new, path)
}

/// Apply the recorded limit when the helper starts: macOS forgets it at a
/// reboot. `None` when nothing is recorded.
pub fn reapply_wired_limit(env: &Env) -> Option<Result<u32, String>> {
    let text = match std::fs::read_to_string(&env.mac.wired_limit_file) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return None,
        Err(e) => return Some(Err(format!("cannot read the recorded limit: {e}"))),
    };
    Some((|| {
        let limit: u32 = text
            .trim()
            .parse()
            .map_err(|_| format!("the recorded limit is {:?}, not a number", text.trim()))?;
        // The disk may have moved to a Mac with less memory.
        check_limit(limit, sysctl_number(env, "hw.memsize")? >> 20)?;
        write_limit(env, limit)?;
        Ok(limit)
    })())
}

pub struct SetGpuWiredLimit;

impl Action for SetGpuWiredLimit {
    type Req = proto::SetGpuWiredLimit;
    type Rep = proto::GpuWiredLimitSet;
    const NAME: &'static str = "SetGpuWiredLimit";
    const TIMEOUT: Duration = Duration::from_secs(45);

    fn available(env: &Env) -> Result<(), String> {
        there(&env.mac.sysctl)
    }

    /// The bound is the host's memory: see `run`.
    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        // Here, not in `validate_host`: an unreadable size is this Mac's fault,
        // and an `INVALID_ARGUMENT` would blame the caller's number.
        let memory_mb = sysctl_number(env, "hw.memsize").map_err(failed)? >> 20;
        check_limit(req.limit_mb, memory_mb)
            .map_err(|e| Failure::new(FailureKind::InvalidArgument, e))?;
        write_limit(env, req.limit_mb).map_err(failed)?;
        record_limit(env, req.limit_mb).map_err(|e| {
            Failure::new(
                FailureKind::Partial,
                format!("the limit is set, and a reboot will undo it: cannot record it: {e}"),
            )
        })?;
        let limit = sysctl_number(env, WIRED_LIMIT).map_err(failed)?;
        Ok(proto::GpuWiredLimitSet {
            limit_mb: u32::try_from(limit).unwrap_or(u32::MAX),
        })
    }

    fn sample() -> Self::Req {
        proto::SetGpuWiredLimit { limit_mb: 0 }
    }

    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        sysctl_number(env, WIRED_LIMIT).map(|_| ())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetGpuWiredLimit(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::GpuWiredLimitSet(rep)
    }
}

pub struct PurgeCaches;

impl Action for PurgeCaches {
    type Req = proto::PurgeCaches;
    type Rep = proto::CachesPurged;
    const NAME: &'static str = "PurgeCaches";
    const TIMEOUT: Duration = Duration::from_secs(70);

    fn available(env: &Env) -> Result<(), String> {
        there(&env.mac.purge)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(_req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        run_bounded(&env.mac.purge, &[], PURGE).map_err(failed)?;
        Ok(proto::CachesPurged {})
    }

    fn sample() -> Self::Req {
        proto::PurgeCaches {}
    }

    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        there(&env.mac.purge)
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::PurgeCaches(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::CachesPurged(rep)
    }
}

/// `sleep` under `AC Power:` in what `pmset -g custom` prints. Pure.
fn mains_sleep_minutes(text: &str) -> Option<u32> {
    let mut on_mains = false;
    for line in text.lines() {
        if !line.starts_with(char::is_whitespace) {
            on_mains = line.trim_end() == "AC Power:";
            continue;
        }
        let mut words = line.split_whitespace();
        if on_mains && words.next() == Some("sleep") {
            return words.next()?.parse().ok();
        }
    }
    None
}

fn read_sleep(env: &Env) -> Result<u32, String> {
    let text = run_bounded(&env.mac.pmset, &["-g", "custom"], STEP)?;
    mains_sleep_minutes(&text)
        .ok_or_else(|| "pmset names no sleep setting for mains power".to_string())
}

pub struct SetServingPower;

impl Action for SetServingPower {
    type Req = proto::SetServingPower;
    type Rep = proto::ServingPowerSet;
    const NAME: &'static str = "SetServingPower";
    const TIMEOUT: Duration = Duration::from_secs(30);

    fn available(env: &Env) -> Result<(), String> {
        there(&env.mac.pmset)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(_req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let previous = read_sleep(env).map_err(failed)?;
        // Only ever 0: any other number puts an idle Mac to sleep at once.
        run_bounded(&env.mac.pmset, &["-c", "sleep", "0"], STEP).map_err(failed)?;
        Ok(proto::ServingPowerSet {
            sleep_minutes: read_sleep(env).map_err(failed)?,
            previous_sleep_minutes: previous,
        })
    }

    fn sample() -> Self::Req {
        proto::SetServingPower {}
    }

    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        read_sleep(env).map(|_| ())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetServingPower(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::ServingPowerSet(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::catalogue::{on_platform, spec_named, SPECS};
    use crate::proto::Platform;

    #[test]
    fn the_limit_leaves_the_mac_its_own_memory() {
        // 16 GB: 3 GiB is kept. 128 GB: an eighth is.
        assert_eq!(bounds(16_384), (8_192, 13_312));
        assert_eq!(bounds(131_072), (65_536, 114_688));
        assert!(check_limit(0, 16_384).is_ok());
        assert!(check_limit(13_312, 16_384).is_ok());
        assert!(check_limit(13_313, 16_384).is_err());
        assert!(check_limit(1_024, 16_384).is_err());
    }

    #[test]
    fn an_unreadable_memory_size_is_not_the_callers_mistake() {
        let mut env = Env::default();
        env.mac.sysctl = PathBuf::from("/nonexistent/sysctl");
        let failure = SetGpuWiredLimit::run(&proto::SetGpuWiredLimit { limit_mb: 12_000 }, &env)
            .err()
            .unwrap();
        assert_eq!(failure.kind, FailureKind::Failed as i32);
    }

    #[test]
    fn the_sleep_setting_is_the_one_for_mains_power() {
        let laptop = "Battery Power:\n sleep                1\n\
                      AC Power:\n displaysleep         10\n sleep                5\n";
        assert_eq!(mains_sleep_minutes(laptop), Some(5));
        assert_eq!(mains_sleep_minutes("Battery Power:\n sleep  1\n"), None);
        assert_eq!(mains_sleep_minutes(""), None);
    }

    /// Any other number put an idle Mac mini to sleep the moment it was set.
    #[test]
    fn sleep_is_only_ever_turned_off() {
        use std::os::unix::fs::PermissionsExt as _;
        let dir = tempfile::tempdir().unwrap();
        let (tool, set) = (dir.path().join("pmset"), dir.path().join("set"));
        let script = format!(
            "#!/bin/sh\n[ \"$1\" = -g ] || echo \"$@\" > {0}\n\
             if [ -e {0} ]; then n=0; else n=5; fi\n\
             printf 'AC Power:\\n sleep %s\\n' $n\n",
            set.display()
        );
        std::fs::write(&tool, script).unwrap();
        std::fs::set_permissions(&tool, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut env = Env::default();
        env.mac.pmset = tool;
        let done = SetServingPower::run(&proto::SetServingPower {}, &env)
            .ok()
            .unwrap();
        assert_eq!((done.sleep_minutes, done.previous_sleep_minutes), (0, 5));
        assert_eq!(std::fs::read_to_string(set).unwrap(), "-c sleep 0\n");
    }

    #[test]
    fn the_recorded_limit_goes_when_macos_chooses_again() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = Env::default();
        env.mac.wired_limit_file = dir.path().join("limit");
        assert!(reapply_wired_limit(&env).is_none());
        record_limit(&env, 12_000).unwrap();
        assert_eq!(
            std::fs::read_to_string(&env.mac.wired_limit_file).unwrap(),
            "12000\n"
        );
        record_limit(&env, 0).unwrap();
        record_limit(&env, 0).unwrap();
        assert!(!env.mac.wired_limit_file.exists());
        std::fs::write(&env.mac.wired_limit_file, "lots").unwrap();
        assert!(reapply_wired_limit(&env).unwrap().is_err());
    }

    #[test]
    fn a_platform_has_its_own_actions_and_the_protocol() {
        let of = |platform| -> Vec<&str> {
            SPECS
                .iter()
                .filter(|s| on_platform(platform, s))
                .map(|s| s.name)
                .collect()
        };
        assert_eq!(
            of(Platform::Darwin),
            [
                "Hello",
                "Ping",
                "UpdateHelper",
                "SetGpuWiredLimit",
                "PurgeCaches",
                "SetServingPower"
            ]
        );
        assert!(!of(Platform::Linux).contains(&"PurgeCaches"));
        assert!(spec_named("SetGpuWiredLimit")
            .unwrap()
            .capabilities
            .is_empty());
    }
}
