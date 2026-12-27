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
use crate::services::{failed, load_state, need_systemctl, partial, NO_SYSTEMCTL};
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
fn sysctl_file(env: &Env, argv_path: &str) -> Result<PathBuf, String> {
    let path = Path::new(argv_path);
    let name = path
        .file_name()
        .filter(|name| {
            path.parent() == Some(Path::new("/etc/sysctl.d")) && *name != ".." && *name != "."
        })
        .ok_or_else(|| format!("{argv_path} is not a file in /etc/sysctl.d"))?;
    Ok(env.sysctl_dir.join(name))
}

/// How long one step may run, and the most a whole change may take. The
/// action's own timeout (`TIMEOUT`) is above the budget, so a slow step is
/// reported by name here rather than cut off by the server.
const STEP_TIMEOUT: Duration = Duration::from_secs(30);
const BUDGET_CAP: Duration = Duration::from_secs(80);

/// The time a change of `steps` may take: the sum of its steps' own bounds,
/// capped.
fn budget(steps: usize) -> Duration {
    (STEP_TIMEOUT * steps as u32).min(BUDGET_CAP)
}

/// Run `program` with `args` and an empty environment, for at most `limit`
/// (and never past the action's own deadline, see [`crate::budget`]).
pub(crate) fn run_bounded(
    program: &Path,
    args: &[&str],
    limit: Duration,
) -> Result<String, String> {
    run_bounded_env(program, args, limit, &[])
}

/// What a bounded child said, whatever its exit status.
pub(crate) struct Captured {
    pub success: bool,
    /// How it ended, for a message: `exit status 3`, `signal 11`.
    pub ended: String,
    pub stdout: String,
    pub stderr: String,
    /// The child ended but a descendant kept its output open past the grace
    /// wait, so `stdout` and `stderr` are what arrived, not all of it. An empty
    /// string here is unknown, not "said nothing".
    pub truncated: bool,
}

/// How a child ended, in words: the exit code, or the signal that killed it
/// (which has no code, and is what a crash or an out-of-memory kill looks like).
pub(crate) fn describe_status(status: &std::process::ExitStatus) -> String {
    use std::os::unix::process::ExitStatusExt;
    match (status.code(), status.signal()) {
        (Some(code), _) => format!("exit status {code}"),
        (None, Some(signal)) => format!("killed by signal {signal}"),
        _ => "ended abnormally".to_string(),
    }
}

impl Captured {
    /// What the child printed, or why that is not known.
    pub fn stdout_known(&self, label: &str) -> Result<&str, String> {
        if self.truncated {
            Err(format!(
                "{label}: its output was cut short, so it is unknown"
            ))
        } else {
            Ok(&self.stdout)
        }
    }

    /// What it said on stderr, saying so when that was cut short.
    pub fn stderr_note(&self) -> String {
        if self.truncated {
            format!("{} (output cut short)", self.stderr.trim())
        } else {
            self.stderr.trim().to_string()
        }
    }
}

/// [`run_bounded`] with the named variables and nothing else in the
/// environment (a script that finds its own tools through `PATH`). Its output
/// is returned, so it is read as a whole or not at all: output cut short is an
/// error. A command whose output is not read uses [`run_bounded_do_env`].
pub(crate) fn run_bounded_env(
    program: &Path,
    args: &[&str],
    limit: Duration,
    vars: &[(&str, &str)],
) -> Result<String, String> {
    let out = run_captured(program, args, limit, vars)?;
    let label = format!("{} {}", program.display(), args.join(" "));
    if out.success {
        Ok(out.stdout_known(&label)?.trim().to_string())
    } else {
        Err(format!("{label} failed: {}", out.stderr_note()))
    }
}

/// [`run_bounded_env`] for a command whose output nobody reads (a `restart`, a
/// `set-ntp`): its success is its exit status, so a descendant that kept the
/// pipe open past the grace does not turn a success into an error. The cut-short
/// output is noted on stderr, where the journal has it.
pub(crate) fn run_bounded_do_env(
    program: &Path,
    args: &[&str],
    limit: Duration,
    vars: &[(&str, &str)],
) -> Result<(), String> {
    let out = run_captured(program, args, limit, vars)?;
    let label = format!("{} {}", program.display(), args.join(" "));
    if !out.success {
        return Err(format!(
            "{label} failed ({}): {}",
            out.ended,
            out.stderr_note()
        ));
    }
    if out.truncated {
        eprintln!(
            "spark-pulse-helper: {label}: its output was cut short (a child kept the pipe open)"
        );
    }
    Ok(())
}

/// [`run_bounded_do_env`] with an empty environment.
pub(crate) fn run_bounded_do(program: &Path, args: &[&str], limit: Duration) -> Result<(), String> {
    run_bounded_do_env(program, args, limit, &[])
}

/// Run a child to the end or to `limit` (cut to the action's remaining time):
/// its output is drained as it runs, so a chatty child cannot fill a pipe and
/// stall, and a child that outlives the limit is killed and reaped. The wait
/// for its output after the kill is bounded too: a grandchild that kept the
/// pipe open is abandoned, not waited for.
pub(crate) fn run_captured(
    program: &Path,
    args: &[&str],
    limit: Duration,
    vars: &[(&str, &str)],
) -> Result<Captured, String> {
    let mut command = Command::new(program);
    command.args(args).env_clear().envs(vars.iter().copied());
    spawn_within(
        command,
        limit,
        &format!("{} {}", program.display(), args.join(" ")),
    )
}

/// Spawn `command` (stdin closed, output captured) and wait for it as
/// [`run_captured`] does; `label` names it in an error.
pub(crate) fn spawn_within(
    mut command: Command,
    limit: Duration,
    label: &str,
) -> Result<Captured, String> {
    use std::io::Read;
    let limit = crate::budget::clamp(limit);
    if limit.is_zero() {
        return Err(format!("{label}: the action's time ran out"));
    }
    let mut child = command
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .map_err(|e| format!("cannot run {label}: {e}"))?;
    fn drain<R: Read + Send + 'static>(pipe: Option<R>) -> std::sync::mpsc::Receiver<String> {
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut bytes = Vec::new();
            if let Some(mut pipe) = pipe {
                let _ = pipe.read_to_end(&mut bytes);
            }
            let _ = tx.send(String::from_utf8_lossy(&bytes).into_owned());
        });
        rx
    }
    let out = drain(child.stdout.take());
    let err = drain(child.stderr.take());
    let started = std::time::Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if started.elapsed() >= limit => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!(
                    "{label} did not finish in {}s",
                    limit.as_secs().max(1)
                ));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(e) => return Err(format!("cannot wait for {label}: {e}")),
        }
    };
    let grace = Duration::from_secs(1);
    let stdout = out.recv_timeout(grace);
    let stderr = err.recv_timeout(grace);
    Ok(Captured {
        success: status.success(),
        ended: describe_status(&status),
        truncated: stdout.is_err() || stderr.is_err(),
        stdout: stdout.unwrap_or_default(),
        stderr: stderr.unwrap_or_default(),
    })
}

/// Whether systemd has no such unit (`LoadState=not-found`).
pub(crate) fn unit_missing(env: &Env, unit: &str, limit: Duration) -> Result<bool, String> {
    let state = run_bounded(
        &env.systemctl,
        &["show", "--property=LoadState", "--value", unit],
        limit,
    )?;
    Ok(state == "not-found")
}

/// What a step did to a file, so a later failure can put it back.
struct Undo {
    path: PathBuf,
    before: Option<Vec<u8>>,
}

/// What is left of the change's budget, or why there is none.
fn remaining(deadline: std::time::Instant) -> Result<Duration, String> {
    let left = deadline.saturating_duration_since(std::time::Instant::now());
    if left.is_zero() {
        Err("the change ran out of its time budget".to_string())
    } else {
        Ok(left)
    }
}

/// Run one step, every command in it bounded by what is left before
/// `deadline`, so a change never outlives the action's own timeout. `Ok(false)`
/// is a step skipped for want of its unit.
fn run_step(
    step: &Step,
    env: &Env,
    undo: &mut Vec<Undo>,
    deadline: std::time::Instant,
) -> Result<bool, String> {
    if let Some(unit) = step.unit {
        if unit_missing(env, unit, remaining(deadline)?)? {
            return Ok(false);
        }
    }
    let (program, args) = step
        .argv
        .split_first()
        .ok_or_else(|| "a catalogue step has no argv".to_string())?;
    match *program {
        "/usr/bin/systemctl" => {
            need_systemctl(env)?;
            run_bounded_do(&env.systemctl, args, remaining(deadline)?)?;
        }
        "/usr/sbin/sysctl" => {
            if !env.sysctl.exists() {
                return Err(format!("{NO_SYSCTL}{}", env.sysctl.display()));
            }
            run_bounded_do(&env.sysctl, args, remaining(deadline)?)?;
        }
        "/usr/bin/tee" => {
            let [target] = args else {
                return Err("a tee step names one file".to_string());
            };
            let path = sysctl_file(env, target)?;
            let before = std::fs::read(&path).ok();
            std::fs::write(&path, step.stdin.unwrap_or(""))
                .map_err(|e| format!("cannot write {}: {e}", path.display()))?;
            // Only a write that happened is something to put back.
            undo.push(Undo { path, before });
        }
        "/usr/bin/rm" => {
            let [flag, target] = args else {
                return Err("an rm step names one file".to_string());
            };
            if *flag != "-f" {
                return Err("an rm step is `rm -f <file>`".to_string());
            }
            let path = sysctl_file(env, target)?;
            let before = std::fs::read(&path).ok();
            match std::fs::remove_file(&path) {
                Ok(()) => undo.push(Undo { path, before }),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                Err(e) => return Err(format!("cannot remove {}: {e}", path.display())),
            }
        }
        other => return Err(format!("{other} is not a program the helper runs")),
    }
    Ok(true)
}

fn shown(step: &Step) -> String {
    step.argv
        .iter()
        .map(|a| a.rsplit('/').next().unwrap_or(a))
        .take(1)
        .chain(step.argv.iter().skip(1).copied())
        .collect::<Vec<_>>()
        .join(" ")
}

/// Put the files a failed change wrote or removed back as they were.
fn roll_back(undo: Vec<Undo>) -> Vec<String> {
    let mut said = Vec::new();
    for item in undo.into_iter().rev() {
        let done = match &item.before {
            Some(bytes) => std::fs::write(&item.path, bytes),
            None => match std::fs::remove_file(&item.path) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
                _ => Ok(()),
            },
        };
        said.push(match done {
            Ok(()) => format!("put {} back", item.path.display()),
            Err(e) => format!("could not put {} back: {e}", item.path.display()),
        });
    }
    said
}

/// The failure of a change that stopped part-way. A step that failed after
/// another one ran says so in a `partial:` detail naming the steps that ran,
/// the one that failed and what was undone, so the caller reports a node in an
/// unknown half-state instead of running everything again; a failure of the
/// very first step changed nothing and is an ordinary failure.
fn stopped(ran: &[String], failed_step: &str, why: &str, undone: &[String]) -> Failure {
    if ran.is_empty() && undone.is_empty() {
        return failed(format!("{failed_step}: {why}"));
    }
    partial(format!(
        "{failed_step}: {why}; ran: [{}]; undone: [{}]",
        ran.join("; "),
        undone.join("; ")
    ))
}

fn change(tuning: &TuningSpec, direction: &str, env: &Env) -> Result<proto::TuningSet, Failure> {
    let steps = if direction == "apply" {
        tuning.apply
    } else {
        tuning.restore
    };
    let limit = budget(steps.len());
    let deadline = std::time::Instant::now() + limit;
    let (mut ran, mut skipped) = (Vec::<String>::new(), 0u32);
    let mut undo = Vec::new();
    for step in steps {
        if std::time::Instant::now() >= deadline {
            let undone = roll_back(std::mem::take(&mut undo));
            return Err(stopped(
                &ran,
                &shown(step),
                &format!("the change ran out of its {}s budget", limit.as_secs()),
                &undone,
            ));
        }
        match run_step(step, env, &mut undo, deadline) {
            Ok(true) => ran.push(shown(step)),
            Ok(false) => skipped += 1,
            Err(why) => {
                // A drop-in written for a value that then could not be set is
                // put back: the node keeps its old setting and its old file.
                let undone = roll_back(std::mem::take(&mut undo));
                return Err(stopped(&ran, &shown(step), &why, &undone));
            }
        }
    }
    Ok(proto::TuningSet {
        id: tuning.id.to_string(),
        direction: direction.to_string(),
        steps_run: ran.len() as u32,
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
    let mut seen = Vec::new();
    for unit in tuning
        .apply
        .iter()
        .chain(tuning.restore)
        .filter_map(|s| s.unit)
    {
        if !seen.contains(&unit) {
            seen.push(unit);
            manager_answers(env, unit)?;
        }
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
    const TIMEOUT: Duration = Duration::from_secs(90);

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
    const TIMEOUT: Duration = Duration::from_secs(90);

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

/// Time services that, when active, are in charge of the clock: `timedatectl
/// set-ntp true` would start `systemd-timesyncd` beside them and the two would
/// fight. The same list the agent's `time_sync` read reports from.
const OTHER_TIME_SERVICES: [&str; 5] = [
    "chronyd.service",
    "chrony.service",
    "ntpd.service",
    "ntp.service",
    "ntpsec.service",
];

/// The first of those that is active. A unit that is not active exits non-zero,
/// which is an error here and so is not it.
fn active_time_service(env: &Env) -> Option<&'static str> {
    OTHER_TIME_SERVICES.into_iter().find(|unit| {
        run_bounded(
            &env.systemctl,
            &["is-active", "--", unit],
            Duration::from_secs(5),
        )
        .is_ok_and(|said| said == "active")
    })
}

fn need_timedatectl(env: &Env) -> Result<(), String> {
    if env.timedatectl.exists() {
        Ok(())
    } else {
        Err(format!("{NO_TIMEDATECTL}{}", env.timedatectl.display()))
    }
}

/// What `timedatectl show -p NTP --value` says: `yes` or `no`.
fn ntp_enabled(env: &Env, limit: Duration) -> Result<bool, String> {
    let said = run_bounded(&env.timedatectl, &["show", "-p", "NTP", "--value"], limit)?;
    match said.as_str() {
        "yes" => Ok(true),
        "no" => Ok(false),
        other => Err(format!("timedatectl reported NTP={other:?}")),
    }
}

impl Action for SetTimeSync {
    type Req = proto::SetTimeSync;
    type Rep = proto::TimeSyncSet;
    const NAME: &'static str = "SetTimeSync";
    // Two bounded steps (the switch, the read back) and a margin.
    const TIMEOUT: Duration = Duration::from_secs(70);

    fn available(env: &Env) -> Result<(), String> {
        need_timedatectl(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_TIMEDATECTL)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    /// `timedatectl set-ntp true|false` by fixed argv, each step bounded by
    /// what is left of the budget, then the switch is read back. A read-back
    /// that fails or disagrees is a `partial:` failure naming the step that
    /// ran, so the caller does not repeat a change that was made.
    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        if req.enabled {
            if let Some(other) = active_time_service(env) {
                return Err(Failure::new(
                    crate::proto::FailureKind::Refused,
                    format!(
                        "{other} is in charge of the clock: not starting \
                         systemd-timesyncd beside it"
                    ),
                ));
            }
        }
        let word = if req.enabled { "true" } else { "false" };
        let deadline = std::time::Instant::now() + budget(2);
        let step = format!("timedatectl set-ntp {word}");
        let first = remaining(deadline).map_err(failed)?.min(STEP_TIMEOUT);
        run_bounded_do(&env.timedatectl, &["set-ntp", word], first)
            .map_err(|why| failed(format!("{step}: {why}")))?;
        let partial = |why: String| partial(format!("reading NTP back: {why}; ran: [{step}]"));
        let left = remaining(deadline).map_err(partial)?.min(STEP_TIMEOUT);
        let enabled = ntp_enabled(env, left).map_err(partial)?;
        if enabled != req.enabled {
            return Err(partial(format!(
                "timedatectl still reads NTP={}; ran: [{step}]",
                if enabled { "yes" } else { "no" }
            )));
        }
        Ok(proto::TimeSyncSet { enabled })
    }

    fn sample() -> Self::Req {
        proto::SetTimeSync { enabled: true }
    }

    /// `timedatectl` answers (D-Bus reachable, polkit); nothing is set.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        need_timedatectl(env)?;
        ntp_enabled(env, STEP_TIMEOUT).map(|_| ())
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
                "swappiness",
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
    fn a_step_that_fails_after_another_ran_is_a_partial_failure_naming_both() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = recorder(
            dir.path(),
            "systemctl",
            "case \"$*\" in *cups.path*) echo nope >&2; exit 1;; *) echo loaded;; esac",
        );
        let err = SetTuning::run(&set("printing", "apply"), &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::Partial as i32, "{err:?}");
        assert!(err.detail.starts_with("partial: "), "{err:?}");
        assert!(
            err.detail.contains("systemctl disable --now cups.socket"),
            "{err:?}"
        );
        assert!(
            err.detail.contains("cups.path") && err.detail.contains("nope"),
            "{err:?}"
        );
    }

    #[test]
    fn the_watermark_drop_in_is_put_back_when_sysctl_fails() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.sysctl = recorder(dir.path(), "sysctl", "echo denied >&2; exit 1");
        let file = env.sysctl_dir.join("90-watermark-boost.conf");
        let err = SetTuning::run(&set("watermark_boost", "apply"), &env).unwrap_err();
        assert!(!file.exists(), "the drop-in was left behind");
        assert!(err.detail.starts_with("partial: "), "{err:?}");
        assert!(
            err.detail.contains("put ") && err.detail.contains("back"),
            "{err:?}"
        );
        // A drop-in that was there before comes back as it was.
        fs::write(&file, "old\n").unwrap();
        SetTuning::run(&set("watermark_boost", "apply"), &env).unwrap_err();
        assert_eq!(fs::read_to_string(&file).unwrap(), "old\n");
    }

    #[test]
    fn a_step_that_hangs_is_killed_and_the_budget_is_the_steps_sum_capped() {
        assert_eq!(budget(1), Duration::from_secs(30));
        assert_eq!(budget(2), Duration::from_secs(60));
        assert_eq!(budget(4), BUDGET_CAP);
        assert!(BUDGET_CAP < SetTuning::TIMEOUT);
        let dir = tempfile::tempdir().unwrap();
        let script = recorder(dir.path(), "slow", "sleep 5");
        let started = std::time::Instant::now();
        let err = run_bounded(&script, &[], Duration::from_millis(200)).unwrap_err();
        assert!(err.contains("did not finish"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn a_child_is_never_given_longer_than_the_action_has_left() {
        let dir = tempfile::tempdir().unwrap();
        let script = recorder(dir.path(), "slow", "sleep 5");
        crate::budget::start(Duration::from_millis(300));
        let started = std::time::Instant::now();
        let err = run_bounded(&script, &[], Duration::from_secs(60)).unwrap_err();
        crate::budget::start(Duration::ZERO);
        let spent = run_bounded(&script, &[], Duration::from_secs(60)).unwrap_err();
        crate::budget::start(Duration::from_secs(3600));
        assert!(err.contains("did not finish"), "{err}");
        assert!(spent.contains("time ran out"), "{spent}");
        assert!(started.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn a_child_killed_by_a_signal_says_which() {
        let out = run_captured(
            Path::new("/bin/sh"),
            &["-c", "kill -SEGV $$"],
            Duration::from_secs(5),
            &[],
        )
        .unwrap();
        assert!(!out.success);
        assert_eq!(out.ended, "killed by signal 11");
        let out = run_captured(
            Path::new("/bin/sh"),
            &["-c", "exit 3"],
            Duration::from_secs(5),
            &[],
        )
        .unwrap();
        assert_eq!(out.ended, "exit status 3");
    }

    #[test]
    fn output_held_open_by_a_descendant_is_flagged_not_read_as_empty() {
        // The child ends at once; a background sleeper keeps the pipe open.
        let out = run_captured(
            Path::new("/bin/sh"),
            &["-c", "sleep 5 & echo hi"],
            Duration::from_secs(5),
            &[],
        )
        .unwrap();
        assert!(out.success && out.truncated);
        assert!(out.stdout_known("x").is_err());
        let error = run_bounded(
            Path::new("/bin/sh"),
            &["-c", "sleep 5 & echo hi"],
            Duration::from_secs(5),
        )
        .unwrap_err();
        assert!(error.contains("cut short"), "{error}");
        // A command whose output nobody reads keeps its success.
        assert!(run_bounded_do(
            Path::new("/bin/sh"),
            &["-c", "sleep 5 & echo hi"],
            Duration::from_secs(5)
        )
        .is_ok());
    }

    #[test]
    fn a_chatty_child_does_not_stall_on_a_full_pipe() {
        let dir = tempfile::tempdir().unwrap();
        let script = recorder(dir.path(), "loud", "head -c 300000 /dev/zero | tr '\\0' x");
        let said = run_bounded(&script, &[], Duration::from_secs(10)).unwrap();
        assert!(said.len() >= 300_000);
    }

    #[test]
    fn a_step_near_the_deadline_gets_only_the_time_left_and_stops_before_the_timeout() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = recorder(
            dir.path(),
            "systemctl",
            "case \"$1\" in show) echo loaded;; *) sleep 5;; esac",
        );
        let step = tuning_named("bluetooth").unwrap().apply[0];
        let started = std::time::Instant::now();
        let deadline = started + Duration::from_millis(400);
        let err = run_step(&step, &env, &mut Vec::new(), deadline).unwrap_err();
        assert!(err.contains("did not finish"), "{err}");
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "{:?}",
            started.elapsed()
        );
        // Past the deadline nothing starts at all.
        let past = std::time::Instant::now() - Duration::from_secs(1);
        assert!(run_step(&step, &env, &mut Vec::new(), past)
            .unwrap_err()
            .contains("budget"));
        assert!(BUDGET_CAP < SetTuning::TIMEOUT);
    }

    #[test]
    fn a_tee_that_could_not_write_is_an_ordinary_failure_with_nothing_to_undo() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.sysctl_dir = dir.path().join("missing-dir");
        let err = SetTuning::run(&set("watermark_boost", "apply"), &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::Failed as i32);
        assert!(!err.detail.starts_with("partial: "), "{err:?}");
        assert_eq!(log(dir.path(), "sysctl"), "");
        assert!(!log(dir.path(), "timedatectl").contains("set-ntp"));
    }

    #[test]
    fn the_dry_run_asks_about_every_distinct_unit_of_both_directions() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        SetTuning::dry_run(&set("printing", "apply"), &env).unwrap();
        let shown = log(dir.path(), "systemctl");
        for unit in [
            "cups.socket",
            "cups.path",
            "cups-browsed.service",
            "cups.service",
        ] {
            assert_eq!(shown.matches(unit).count(), 1, "{unit}: {shown}");
        }
        // A manager that cannot answer for a unit only the restore names fails it.
        let mut env = env_in(dir.path());
        env.systemctl = recorder(dir.path(), "systemctl", "echo broken >&2; exit 1");
        assert!(SetTuning::dry_run(&set("printing", "apply"), &env).is_err());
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
    fn time_sync_sets_the_switch_then_reads_it_back() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        let done = SetTimeSync::run(&proto::SetTimeSync { enabled: true }, &env).unwrap();
        assert!(done.enabled);
        assert_eq!(
            log(dir.path(), "timedatectl"),
            "set-ntp true\nshow -p NTP --value\n"
        );
    }

    #[test]
    fn time_sync_is_refused_while_chrony_is_in_charge_and_nothing_is_set() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = recorder(
            dir.path(),
            "systemctl",
            "case \"$*\" in *chrony.service*) echo active;; *) exit 3;; esac",
        );
        let refused = SetTimeSync::run(&proto::SetTimeSync { enabled: true }, &env).unwrap_err();
        assert_eq!(refused.kind, FailureKind::Refused as i32, "{refused:?}");
        assert!(refused.detail.contains("chrony"), "{}", refused.detail);
        assert_eq!(log(dir.path(), "timedatectl"), "");
        // Switching the service off is never refused for that reason.
        assert!(SetTimeSync::run(&proto::SetTimeSync { enabled: false }, &env).is_err());
        assert_eq!(
            log(dir.path(), "timedatectl"),
            "set-ntp false\nshow -p NTP --value\n"
        );
    }

    #[test]
    fn time_sync_that_reads_back_the_other_way_is_a_partial_failure() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.timedatectl = recorder(dir.path(), "timedatectl", "echo no");
        let failure = SetTimeSync::run(&proto::SetTimeSync { enabled: true }, &env).unwrap_err();
        assert_eq!(failure.kind, FailureKind::Partial as i32);
        assert!(failure.detail.starts_with("partial:"), "{}", failure.detail);
        assert!(
            failure.detail.contains("set-ntp true"),
            "{}",
            failure.detail
        );
    }

    #[test]
    fn time_sync_that_cannot_be_set_changes_nothing_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.timedatectl = recorder(dir.path(), "timedatectl", "echo nope >&2; exit 1");
        let failure = SetTimeSync::run(&proto::SetTimeSync { enabled: true }, &env).unwrap_err();
        assert!(
            !failure.detail.starts_with("partial:"),
            "{}",
            failure.detail
        );
        assert!(failure.detail.contains("nope"), "{}", failure.detail);
        // The read back never ran: nothing was set.
        assert_eq!(log(dir.path(), "timedatectl"), "set-ntp true\n");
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
