//! Node tunings and time sync as helper repairs (#308), hosted by `actions`.
//!
//! `SetTuning` and `SetConsequentialTuning` carry the same data and differ only
//! in the class they accept, so the `disruptive` flag of each is exact: the
//! first refuses a tuning whose catalogue entry is `consequential` (`desktop`,
//! `snapd`), the second refuses every other. The caller names an `id` and a
//! `direction` and nothing else: the steps are the catalogue's, embedded from
//! `catalogue/tunings.json` (exported from the control plane's `node_tuning.py`
//! by `scripts/export-tuning-catalogue.py`, so the helper holds no second copy
//! of a command), each run by an absolute path with an empty environment. The
//! four programs a step may name are fixed by `build.rs`; `tee` and `rm` are
//! done in-process, and only on a file directly under `/etc/sysctl.d`.

use crate::catalogue::{Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure};
use crate::services::{failed, load_state, need_systemctl, systemctl, NO_SYSTEMCTL};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

/// One command of a tuning: an exact argv, the unit it concerns (a step on a
/// unit the node lacks is skipped, as the doctor leaves it out) and the text a
/// `tee` step writes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Step {
    pub argv: &'static [&'static str],
    pub unit: Option<&'static str>,
    pub stdin: Option<&'static str>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TuningSpec {
    pub id: &'static str,
    pub consequential: bool,
    pub advisory: bool,
    pub apply: &'static [Step],
    pub restore: &'static [Step],
}

include!(concat!(env!("OUT_DIR"), "/tunings_gen.rs"));

pub fn tuning_named(id: &str) -> Option<&'static TuningSpec> {
    TUNINGS.iter().find(|t| t.id == id)
}

const NO_SYSCTL: &str = "sysctl is missing: ";
const NO_TIMEDATECTL: &str = "timedatectl is missing: ";

/// The catalogue entry a request names, refused unless it is of the class asked.
fn lookup(id: &str, direction: &str, consequential: bool) -> Result<&'static TuningSpec, String> {
    if direction != "apply" && direction != "restore" {
        return Err(format!(
            "direction is `apply` or `restore`, not {direction:?}"
        ));
    }
    let tuning = tuning_named(id).ok_or_else(|| format!("{id:?} is not a node tuning"))?;
    if tuning.advisory {
        return Err(format!(
            "{id} is advisory only: a person edits the kernel command line"
        ));
    }
    match (tuning.consequential, consequential) {
        (true, false) => Err(format!(
            "{id} changes what a person at the machine sees or loses: it is a \
             SetConsequentialTuning, not a SetTuning"
        )),
        (false, true) => Err(format!(
            "{id} is not a consequential tuning: it is a SetTuning"
        )),
        _ => Ok(tuning),
    }
}

/// A `/etc/sysctl.d` file named by a step, mapped under the env's directory.
/// Only a file directly in that directory is ever touched.
fn sysctl_file(env: &Env, argv_path: &str) -> Result<PathBuf, Failure> {
    let path = Path::new(argv_path);
    let name = path
        .file_name()
        .filter(|name| {
            path.parent() == Some(Path::new("/etc/sysctl.d")) && *name != ".." && *name != "."
        })
        .ok_or_else(|| failed(format!("{argv_path} is not a file in /etc/sysctl.d")))?;
    Ok(env.sysctl_dir.join(name))
}

/// Whether systemd has no such unit (`LoadState=not-found`).
fn unit_missing(env: &Env, unit: &str) -> Result<bool, Failure> {
    let state =
        systemctl(env, &["show", "--property=LoadState", "--value", unit]).map_err(failed)?;
    Ok(state == "not-found")
}

/// Run one step. `Ok(false)` is a step skipped for want of its unit.
fn run_step(step: &Step, env: &Env) -> Result<bool, Failure> {
    if let Some(unit) = step.unit {
        if unit_missing(env, unit)? {
            return Ok(false);
        }
    }
    let (program, args) = step
        .argv
        .split_first()
        .ok_or_else(|| failed("a catalogue step has no argv"))?;
    match *program {
        "/usr/bin/systemctl" => {
            need_systemctl(env).map_err(failed)?;
            systemctl(env, args).map_err(failed)?;
        }
        "/usr/sbin/sysctl" => {
            if !env.sysctl.exists() {
                return Err(failed(format!("{NO_SYSCTL}{}", env.sysctl.display())));
            }
            let output = Command::new(&env.sysctl)
                .args(args)
                .env_clear()
                .output()
                .map_err(|e| failed(format!("cannot run {}: {e}", env.sysctl.display())))?;
            if !output.status.success() {
                return Err(failed(format!(
                    "sysctl {} failed: {}",
                    args.join(" "),
                    String::from_utf8_lossy(&output.stderr).trim()
                )));
            }
        }
        "/usr/bin/tee" => {
            let [target] = args else {
                return Err(failed("a tee step names one file"));
            };
            let path = sysctl_file(env, target)?;
            let text = step.stdin.unwrap_or("");
            std::fs::write(&path, text)
                .map_err(|e| failed(format!("cannot write {}: {e}", path.display())))?;
        }
        "/usr/bin/rm" => {
            let [flag, target] = args else {
                return Err(failed("an rm step names one file"));
            };
            if *flag != "-f" {
                return Err(failed("an rm step is `rm -f <file>`"));
            }
            let path = sysctl_file(env, target)?;
            match std::fs::remove_file(&path) {
                Ok(()) => {}
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                Err(e) => return Err(failed(format!("cannot remove {}: {e}", path.display()))),
            }
        }
        other => return Err(failed(format!("{other} is not a program the helper runs"))),
    }
    Ok(true)
}

fn change(tuning: &TuningSpec, direction: &str, env: &Env) -> Result<proto::TuningSet, Failure> {
    let steps = if direction == "apply" {
        tuning.apply
    } else {
        tuning.restore
    };
    let (mut run, mut skipped) = (0u32, 0u32);
    // Stops at the first step that fails: a node is never left with the second
    // half of a change reported as done.
    for step in steps {
        if run_step(step, env)? {
            run += 1;
        } else {
            skipped += 1;
        }
    }
    Ok(proto::TuningSet {
        id: tuning.id.to_string(),
        direction: direction.to_string(),
        steps_run: run,
        steps_skipped: skipped,
    })
}

fn uses(tuning: &TuningSpec, program: &str) -> bool {
    tuning
        .apply
        .iter()
        .chain(tuning.restore)
        .any(|s| s.argv.first() == Some(&program))
}

fn needs_programs(tuning: &TuningSpec, env: &Env) -> Result<(), String> {
    if uses(tuning, "/usr/bin/systemctl") {
        need_systemctl(env)?;
    }
    if uses(tuning, "/usr/sbin/sysctl") && !env.sysctl.exists() {
        return Err(format!("{NO_SYSCTL}{}", env.sysctl.display()));
    }
    Ok(())
}

/// The manager answers about `unit`, loaded or not (a node may lack it).
fn manager_answers(env: &Env, unit: &str) -> Result<(), String> {
    match load_state(env, unit) {
        Ok(()) => Ok(()),
        Err(e) if e.contains("not-found") => Ok(()),
        Err(e) => Err(e),
    }
}

/// What a dry run can read without changing anything: systemd answers, and
/// the drop-in directory is writable from this unit when the host has one.
fn dry_run_tuning(tuning: &TuningSpec, env: &Env) -> Result<(), String> {
    needs_programs(tuning, env)?;
    if let Some(unit) = tuning.apply.iter().find_map(|s| s.unit) {
        manager_answers(env, unit)?;
    }
    if uses(tuning, "/usr/bin/tee") && env.sysctl_dir.is_dir() {
        let dir = std::ffi::CString::new(env.sysctl_dir.as_os_str().as_encoded_bytes())
            .map_err(|_| "the sysctl directory has a NUL in its name".to_string())?;
        if unsafe { libc::access(dir.as_ptr(), libc::W_OK) } != 0 {
            return Err(format!(
                "cannot write {}: {}",
                env.sysctl_dir.display(),
                std::io::Error::last_os_error()
            ));
        }
    }
    Ok(())
}

fn lacks(reason: &str) -> bool {
    reason.starts_with(NO_SYSTEMCTL) || reason.starts_with(NO_SYSCTL)
}

// ── SetTuning ───────────────────────────────────────────────────────────────

pub struct SetTuning;

impl Action for SetTuning {
    type Req = proto::SetTuning;
    type Rep = proto::TuningSet;
    const NAME: &'static str = "SetTuning";
    const TIMEOUT: Duration = Duration::from_secs(60);

    fn available(env: &Env) -> Result<(), String> {
        need_systemctl(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        lacks(reason)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        lookup(&req.id, &req.direction, false).map(|_| ())
    }

    fn validate_host(req: &Self::Req, env: &Env) -> Result<(), String> {
        needs_programs(lookup(&req.id, &req.direction, false)?, env)
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let tuning = lookup(&req.id, &req.direction, false).map_err(failed)?;
        change(tuning, &req.direction, env)
    }

    fn sample() -> Self::Req {
        proto::SetTuning {
            id: "bluetooth".to_string(),
            direction: "apply".to_string(),
        }
    }

    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        dry_run_tuning(lookup(&req.id, &req.direction, false)?, env)
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetTuning(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::TuningSet(rep)
    }
}

// ── SetConsequentialTuning ──────────────────────────────────────────────────

pub struct SetConsequentialTuning;

impl Action for SetConsequentialTuning {
    type Req = proto::SetConsequentialTuning;
    type Rep = proto::TuningSet;
    const NAME: &'static str = "SetConsequentialTuning";
    const TIMEOUT: Duration = Duration::from_secs(60);

    fn available(env: &Env) -> Result<(), String> {
        need_systemctl(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        lacks(reason)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        lookup(&req.id, &req.direction, true).map(|_| ())
    }

    fn validate_host(req: &Self::Req, env: &Env) -> Result<(), String> {
        needs_programs(lookup(&req.id, &req.direction, true)?, env)
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let tuning = lookup(&req.id, &req.direction, true).map_err(failed)?;
        change(tuning, &req.direction, env)
    }

    fn sample() -> Self::Req {
        proto::SetConsequentialTuning {
            id: "desktop".to_string(),
            direction: "apply".to_string(),
        }
    }

    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        dry_run_tuning(lookup(&req.id, &req.direction, true)?, env)
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetConsequentialTuning(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::TuningSet(rep)
    }
}

// ── SetTimeSync ─────────────────────────────────────────────────────────────

pub struct SetTimeSync;

fn need_timedatectl(env: &Env) -> Result<(), String> {
    if env.timedatectl.exists() {
        Ok(())
    } else {
        Err(format!("{NO_TIMEDATECTL}{}", env.timedatectl.display()))
    }
}

impl Action for SetTimeSync {
    type Req = proto::SetTimeSync;
    type Rep = proto::TimeSyncSet;
    const NAME: &'static str = "SetTimeSync";
    const TIMEOUT: Duration = Duration::from_secs(30);

    fn available(env: &Env) -> Result<(), String> {
        need_timedatectl(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_TIMEDATECTL)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    /// `timedatectl set-ntp true|false`, a fixed argv.
    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let word = if req.enabled { "true" } else { "false" };
        let output = Command::new(&env.timedatectl)
            .args(["set-ntp", word])
            .env_clear()
            .output()
            .map_err(|e| failed(format!("cannot run {}: {e}", env.timedatectl.display())))?;
        if !output.status.success() {
            return Err(failed(format!(
                "timedatectl set-ntp {word} failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            )));
        }
        Ok(proto::TimeSyncSet {
            enabled: req.enabled,
        })
    }

    fn sample() -> Self::Req {
        proto::SetTimeSync { enabled: true }
    }

    /// `timedatectl` answers (D-Bus reachable, polkit); nothing is set.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        need_timedatectl(env)?;
        let output = Command::new(&env.timedatectl)
            .args(["show", "--property=NTP", "--value"])
            .env_clear()
            .output()
            .map_err(|e| format!("cannot run {}: {e}", env.timedatectl.display()))?;
        if output.status.success() {
            Ok(())
        } else {
            Err(format!(
                "timedatectl show failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            ))
        }
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetTimeSync(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::TimeSyncSet(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::FailureKind;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;

    /// A script that appends its argv to `<dir>/<name>.log`, then runs `body`.
    fn recorder(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        fs::write(
            &path,
            format!(
                "#!/bin/sh\necho \"$@\" >> {}/{name}.log\n{body}\n",
                dir.display()
            ),
        )
        .unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        path
    }

    fn log(dir: &Path, name: &str) -> String {
        fs::read_to_string(dir.join(format!("{name}.log"))).unwrap_or_default()
    }

    fn env_in(dir: &Path) -> Env {
        let sysctl_dir = dir.join("sysctl.d");
        fs::create_dir_all(&sysctl_dir).unwrap();
        Env {
            systemctl: recorder(dir, "systemctl", "echo loaded"),
            sysctl: recorder(dir, "sysctl", "echo ok"),
            sysctl_dir,
            timedatectl: recorder(dir, "timedatectl", "echo yes"),
            ..Env::default()
        }
    }

    fn set(id: &str, direction: &str) -> proto::SetTuning {
        proto::SetTuning {
            id: id.to_string(),
            direction: direction.to_string(),
        }
    }

    fn set_consequential(id: &str, direction: &str) -> proto::SetConsequentialTuning {
        proto::SetConsequentialTuning {
            id: id.to_string(),
            direction: direction.to_string(),
        }
    }

    #[test]
    fn the_catalogue_is_the_exports_eight_and_two_are_consequential() {
        let ids: Vec<_> = TUNINGS.iter().map(|t| t.id).collect();
        assert_eq!(
            ids,
            [
                "desktop",
                "bluetooth",
                "printing",
                "snapd",
                "dgx_dashboard",
                "fwupd_refresh",
                "watermark_boost",
                "splash"
            ]
        );
        let consequential: Vec<_> = TUNINGS
            .iter()
            .filter(|t| t.consequential)
            .map(|t| t.id)
            .collect();
        assert_eq!(consequential, ["desktop", "snapd"]);
        let advisory: Vec<_> = TUNINGS
            .iter()
            .filter(|t| t.advisory)
            .map(|t| t.id)
            .collect();
        assert_eq!(advisory, ["splash"]);
        assert!(tuning_named("splash").unwrap().apply.is_empty());
    }

    #[test]
    fn each_class_refuses_the_others_tunings_and_unknown_ids() {
        for tuning in TUNINGS.iter().filter(|t| !t.advisory) {
            let plain = SetTuning::validate(&set(tuning.id, "apply"));
            let consequential =
                SetConsequentialTuning::validate(&set_consequential(tuning.id, "restore"));
            assert_eq!(plain.is_ok(), !tuning.consequential, "{}", tuning.id);
            assert_eq!(consequential.is_ok(), tuning.consequential, "{}", tuning.id);
        }
        assert!(SetTuning::validate(&set("avahi", "apply")).is_err());
        assert!(SetConsequentialTuning::validate(&set_consequential("avahi", "apply")).is_err());
        assert!(SetTuning::validate(&set("", "apply")).is_err());
        // An advisory tuning is never carried out, in either class.
        assert!(SetTuning::validate(&set("splash", "apply"))
            .unwrap_err()
            .contains("advisory"));
        assert!(SetConsequentialTuning::validate(&set_consequential("splash", "apply")).is_err());
        for direction in ["", "toggle", "Apply", "apply "] {
            assert!(SetTuning::validate(&set("bluetooth", direction)).is_err());
        }
    }

    #[test]
    fn a_unit_tuning_runs_the_catalogues_argv_for_each_unit_and_direction() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        let done = SetTuning::run(&set("printing", "apply"), &env).unwrap();
        assert_eq!((done.steps_run, done.steps_skipped), (4, 0));
        let disabled: Vec<String> = log(dir.path(), "systemctl")
            .lines()
            .filter(|l| l.starts_with("disable"))
            .map(str::to_string)
            .collect();
        assert_eq!(
            disabled,
            [
                "disable --now cups.socket",
                "disable --now cups.path",
                "disable --now cups-browsed.service",
                "disable --now cups.service"
            ]
        );
        SetTuning::run(&set("printing", "restore"), &env).unwrap();
        let enabled: Vec<String> = log(dir.path(), "systemctl")
            .lines()
            .filter(|l| l.starts_with("enable"))
            .map(str::to_string)
            .collect();
        // The service before its socket and path.
        assert_eq!(enabled.first().unwrap(), "enable --now cups.service");
        assert_eq!(enabled.last().unwrap(), "enable --now cups.socket");
    }

    #[test]
    fn a_unit_the_node_lacks_is_skipped_not_a_failure() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = recorder(
            dir.path(),
            "systemctl",
            "case \"$*\" in *show*cups-browsed*) echo not-found;; *) echo loaded;; esac",
        );
        let done = SetTuning::run(&set("printing", "apply"), &env).unwrap();
        assert_eq!((done.steps_run, done.steps_skipped), (3, 1));
        assert!(!log(dir.path(), "systemctl").contains("disable --now cups-browsed"));
    }

    #[test]
    fn the_desktop_goes_through_the_consequential_class_and_sets_the_target() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        assert!(SetTuning::validate(&set("desktop", "apply")).is_err());
        SetConsequentialTuning::run(&set_consequential("desktop", "apply"), &env).unwrap();
        let text = log(dir.path(), "systemctl");
        assert!(text.contains("set-default multi-user.target"), "{text}");
        assert!(text.contains("disable --now gdm3.service"), "{text}");
        SetConsequentialTuning::run(&set_consequential("desktop", "restore"), &env).unwrap();
        assert!(log(dir.path(), "systemctl").contains("set-default graphical.target"));
    }

    #[test]
    fn the_watermark_boost_is_a_drop_in_and_a_sysctl_and_goes_back_to_the_default() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        let done = SetTuning::run(&set("watermark_boost", "apply"), &env).unwrap();
        assert_eq!(done.steps_run, 2);
        let file = env.sysctl_dir.join("90-watermark-boost.conf");
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "vm.watermark_boost_factor = 0\n"
        );
        assert_eq!(
            log(dir.path(), "sysctl").trim(),
            "-w vm.watermark_boost_factor=0"
        );
        SetTuning::run(&set("watermark_boost", "restore"), &env).unwrap();
        assert!(!file.exists());
        assert!(log(dir.path(), "sysctl").contains("-w vm.watermark_boost_factor=15000"));
        // Restoring when the drop-in is already gone is not an error.
        SetTuning::run(&set("watermark_boost", "restore"), &env).unwrap();
    }

    #[test]
    fn a_failing_step_stops_the_change_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = recorder(
            dir.path(),
            "systemctl",
            "case \"$1\" in show) echo loaded;; *) echo nope >&2; exit 1;; esac",
        );
        let err = SetTuning::run(&set("printing", "apply"), &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::Failed as i32, "{err:?}");
        assert!(err.detail.contains("nope"), "{err:?}");
        // Only the first disable was tried.
        assert_eq!(
            log(dir.path(), "systemctl")
                .lines()
                .filter(|l| l.starts_with("disable"))
                .count(),
            1
        );
    }

    #[test]
    fn a_file_outside_the_sysctl_directory_is_never_named() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        for path in [
            "/etc/passwd",
            "/etc/sysctl.d/../passwd",
            "/etc/sysctl.d/a/b",
            "x",
            "/etc/sysctl.d/..",
        ] {
            assert!(sysctl_file(&env, path).is_err(), "{path}");
        }
        assert_eq!(
            sysctl_file(&env, "/etc/sysctl.d/90-watermark-boost.conf").unwrap(),
            env.sysctl_dir.join("90-watermark-boost.conf")
        );
    }

    #[test]
    fn every_step_the_catalogue_carries_is_one_of_the_four_programs() {
        for tuning in TUNINGS {
            for step in tuning.apply.iter().chain(tuning.restore) {
                assert!(
                    [
                        "/usr/bin/systemctl",
                        "/usr/sbin/sysctl",
                        "/usr/bin/tee",
                        "/usr/bin/rm"
                    ]
                    .contains(&step.argv[0]),
                    "{}: {:?}",
                    tuning.id,
                    step.argv
                );
            }
        }
    }

    #[test]
    fn time_sync_is_one_fixed_argv_in_either_direction() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        assert!(
            SetTimeSync::run(&proto::SetTimeSync { enabled: true }, &env)
                .unwrap()
                .enabled
        );
        assert!(
            !SetTimeSync::run(&proto::SetTimeSync { enabled: false }, &env)
                .unwrap()
                .enabled
        );
        assert_eq!(
            log(dir.path(), "timedatectl"),
            "set-ntp true\nset-ntp false\n"
        );
    }

    #[test]
    fn each_dry_run_passes_over_a_scratch_host_and_changes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        assert!(SetTuning::dry_run(&SetTuning::sample(), &env).is_ok());
        assert!(SetConsequentialTuning::dry_run(&SetConsequentialTuning::sample(), &env).is_ok());
        assert!(SetTimeSync::dry_run(&SetTimeSync::sample(), &env).is_ok());
        let text = log(dir.path(), "systemctl");
        assert!(!text.contains("disable") && !text.contains("set-default"));
        assert_eq!(log(dir.path(), "sysctl"), "");
        assert!(!log(dir.path(), "timedatectl").contains("set-ntp"));
        assert_eq!(fs::read_dir(&env.sysctl_dir).unwrap().count(), 0);
    }

    #[test]
    fn a_host_without_the_tools_skips_the_dry_run_as_unavailable() {
        use crate::catalogue::{registered, UNAVAILABLE_HERE};
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = dir.path().join("no-systemctl");
        env.timedatectl = dir.path().join("no-timedatectl");
        for skip in [
            (registered::<SetTuning>().dry_run_sample)(&env).unwrap_err(),
            (registered::<SetConsequentialTuning>().dry_run_sample)(&env).unwrap_err(),
            (registered::<SetTimeSync>().dry_run_sample)(&env).unwrap_err(),
        ] {
            assert!(skip.starts_with(UNAVAILABLE_HERE), "{skip}");
        }
    }
}
