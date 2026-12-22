//! An engine as a launchd job: how a Mac runs a rank (#524).
//!
//! A Mac runs no container, so a rank there is a process of this user's, and
//! launchd is its parent rather than the agent: an agent that restarts takes no
//! engine with it. What a container's labels are to Docker, `labels.json` beside
//! the job is here, so a control plane that restarts rebuilds its view the same
//! way.
//!
//! **Not a way to run a command.** The program has to be a file under this
//! node's engines directory, which only the agent fills, and each argument is
//! one element of the job's `ProgramArguments`: no shell reads any of it. What
//! an engine does with its arguments is the engine's: this keeps out programs
//! that are not engines, so an interpreter must not be installed as one.
//!
//! The engine runs under `sandbox-exec`, in the profile [`confinement`] writes.
//! A container shows an engine its caches and nothing else of the operator's
//! home, and so does this. The profile is this agent's: no request names a path
//! in it.
//!
//! Every function takes a [`Jobs`], which says where things are and how
//! `launchctl` is run, so the logic is tested on Linux too.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use super::{bounded, labels, DockerResult, OpError};
use crate::apple_model;
use crate::proto::{ContainerInfo, ContainerStatus, RunNative};
use crate::render::plist_text;

const LABEL_PREFIX: &str = "com.sparkpulse.run.";
/// `launchctl print`'s answer for a job that is not loaded.
const NOT_LOADED: i32 = 113;
const ASK_TIMEOUT: Duration = Duration::from_secs(10);
/// What launchd gives a job between `SIGTERM` and `SIGKILL`.
const EXIT_TIMEOUT_SECONDS: u64 = 30;
const SANDBOX: &str = "/usr/bin/sandbox-exec";
/// Variables that make a loader or an interpreter run something else first.
const INJECTING: [&str; 10] = [
    "BASH_ENV",
    "ENV",
    "NODE_OPTIONS",
    "PERL5LIB",
    "PERL5OPT",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "RUBYLIB",
    "RUBYOPT",
];
/// The runs being started, by directory: on disk and not loaded *yet*, which
/// would otherwise read as a run that ended.
static STARTING: Mutex<BTreeSet<PathBuf>> = Mutex::new(BTreeSet::new());
/// The most of a log that is read for its tail.
const LOG_WINDOW: u64 = 1 << 20;

/// What one `launchctl` call said.
#[derive(Debug, Clone, Default)]
pub struct Said {
    /// `None` when it did not finish in time or could not be run.
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

type Launchctl = Box<dyn Fn(&[&str], Duration) -> Said + Send + Sync>;

/// Where this user's runs are, and how launchd is asked about them.
pub struct Jobs {
    /// One directory per run: its plist and its labels.
    runs: PathBuf,
    logs: PathBuf,
    /// The only place a program may come from.
    engines: PathBuf,
    home: PathBuf,
    sandbox: PathBuf,
    /// This user's `DARWIN_USER_CACHE_DIR`, where Metal keeps compiled shaders.
    caches: Option<PathBuf>,
    /// `user/<uid>`, the domain that exists with nobody logged in.
    domain: String,
    launchctl: Launchctl,
    pause: Duration,
    /// How long a job that was told to stop may take to be gone.
    grace: Duration,
}

impl Jobs {
    pub fn of_this_user() -> DockerResult<Self> {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .filter(|home| home.is_absolute())
            .ok_or_else(|| failed("this agent has no HOME to keep runs in"))?;
        // SAFETY: `getuid` has no preconditions and cannot fail.
        let uid = unsafe { libc::getuid() };
        let mut jobs = Self::at(&home, uid, Box::new(launchctl));
        #[cfg(target_os = "macos")]
        {
            jobs.caches = crate::macos::user_cache_dir();
        }
        #[cfg(not(target_os = "macos"))]
        {
            jobs.caches = None;
        }
        Ok(jobs)
    }

    fn at(home: &Path, uid: u32, launchctl: Launchctl) -> Self {
        Self {
            runs: home.join("Library/Application Support/spark-pulse/runs"),
            logs: home.join("Library/Logs/spark-pulse/runs"),
            engines: home.join("Library/Caches/spark-pulse/engines"),
            home: home.to_path_buf(),
            sandbox: PathBuf::from(SANDBOX),
            caches: None,
            domain: format!("user/{uid}"),
            launchctl,
            pause: Duration::from_millis(250),
            grace: Duration::from_secs(EXIT_TIMEOUT_SECONDS + 5),
        }
    }

    fn target(&self, name: &str) -> String {
        format!("{}/{LABEL_PREFIX}{name}", self.domain)
    }

    fn log(&self, name: &str) -> PathBuf {
        self.logs.join(format!("{name}.log"))
    }

    fn print(&self, name: &str) -> Said {
        (self.launchctl)(&["print", &self.target(name)], ASK_TIMEOUT)
    }

    fn state(&self, name: &str) -> State {
        // Read before launchd is asked, so a start that ends in between leaves
        // the older, still true, answer.
        let starting = starting().contains(&self.runs.join(name));
        let state = state_of(&self.print(name));
        if starting && state.status == "exited" && state.exit_code.is_none() {
            return State::only("created");
        }
        state
    }

    /// Unload a job and say whether launchd no longer holds it. No answer is
    /// not "gone".
    fn unload(&self, name: &str) -> bool {
        let deadline = Instant::now() + self.grace;
        let _ = (self.launchctl)(&["bootout", &self.target(name)], self.grace);
        loop {
            if self.print(name).code == Some(NOT_LOADED) {
                return true;
            }
            if Instant::now() >= deadline {
                tracing::error!(%name, "launchd still holds the job");
                return false;
            }
            std::thread::sleep(self.pause);
        }
    }
}

fn starting() -> std::sync::MutexGuard<'static, BTreeSet<PathBuf>> {
    STARTING.lock().unwrap_or_else(|e| e.into_inner())
}

/// A run's place in [`STARTING`], given up when the start returns.
struct Start(PathBuf);

impl Start {
    fn claim(directory: &Path) -> Option<Self> {
        starting()
            .insert(directory.to_path_buf())
            .then(|| Self(directory.to_path_buf()))
    }
}

impl Drop for Start {
    fn drop(&mut self) {
        starting().remove(&self.0);
    }
}

fn launchctl(args: &[&str], timeout: Duration) -> Said {
    let mut command = Command::new("launchctl");
    command.args(args);
    match bounded::run(command, timeout) {
        Ok(output) => Said {
            code: output.status.and_then(|status| status.code()),
            stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        },
        Err(error) => Said {
            stderr: format!("launchctl: {error}"),
            ..Said::default()
        },
    }
}

fn failed(message: impl Into<String>) -> OpError {
    OpError::new("RuntimeError", message)
}

/// A run's name is a directory, a file and part of a launchd label.
fn checked_name(name: &str) -> DockerResult<&str> {
    let fits = !name.is_empty()
        && name.len() <= 200
        && name.starts_with(|c: char| c.is_ascii_alphanumeric())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b));
    fits.then_some(name)
        .ok_or_else(|| OpError::new("ValueError", format!("not a run name: {name:?}")))
}

/// The program, when it is a file under the engines directory and any link on
/// the way stays inside it. Kept as it was named: a Python environment is found
/// from the path its interpreter was started by.
fn checked_program(jobs: &Jobs, program: &str) -> DockerResult<PathBuf> {
    let refused = |why: &str| {
        OpError::new(
            "ValueError",
            format!(
                "will not run {program:?}: {why} (engines are in {:?})",
                jobs.engines
            ),
        )
    };
    let engines = fs::canonicalize(&jobs.engines).map_err(|_| refused("no engine is installed"))?;
    let path = Path::new(program);
    let climbs = path.components().any(|part| part == Component::ParentDir);
    if climbs || !path.starts_with(&jobs.engines) {
        return Err(refused("it is not a path in there"));
    }
    let real = fs::canonicalize(path).map_err(|_| refused("there is no such file"))?;
    if !real.starts_with(&engines) || !real.is_file() {
        return Err(refused("it is not an installed engine"));
    }
    Ok(path.to_path_buf())
}

/// Start a rank: write its job and load it.
pub fn run(jobs: &Jobs, request: RunNative) -> DockerResult<ContainerInfo> {
    let name = checked_name(&request.name)?.to_string();
    let (program, arguments) = request
        .argv
        .split_first()
        .ok_or_else(|| OpError::new("ValueError", "a run needs a program"))?;
    // The one program that is not a downloaded engine: this agent's own.
    let own = program == apple_model::NAME;
    let program = if own {
        std::env::current_exe().map_err(|error| failed(format!("finding this agent: {error}")))?
    } else {
        checked_program(jobs, program)?
    };
    let mut env: BTreeMap<String, String> = request.env_vars.into_iter().collect();
    if let Some(key) = env.keys().find(|key| {
        key.is_empty()
            || key.contains('=')
            || key.starts_with("DYLD_")
            || key.starts_with("BASH_FUNC_")
            || INJECTING.contains(&key.as_str())
    }) {
        return Err(OpError::new(
            "ValueError",
            format!("will not set {key:?} for an engine"),
        ));
    }
    env.entry("HOME".into())
        .or_insert_with(|| jobs.home.display().to_string());
    // Never unconfined without a word: Apple calls the program deprecated.
    if !jobs.sandbox.is_file() {
        return Err(failed(format!(
            "will not run an engine unconfined: this Mac has no {}",
            jobs.sandbox.display()
        )));
    }
    let scratch = jobs.runs.join(&name).join("tmp");
    env.insert("TMPDIR".into(), scratch.display().to_string());

    let mut metadata = request.metadata.unwrap_or_default();
    let image = metadata.image.clone();
    let labels = labels::prepare(&mut metadata, &name, &image);

    make_private(&jobs.runs)?;
    let mut argv = vec![
        jobs.sandbox.display().to_string(),
        "-p".to_string(),
        confinement(jobs, &name, own.then_some(program.as_path()))?,
        program.display().to_string(),
    ];
    if own {
        argv.push(apple_model::NAME.into());
    }
    argv.extend_from_slice(arguments);
    let plist = plist(jobs, &name, &argv, &env)
        .map_err(|error| OpError::new("ValueError", error.to_string()))?;

    let directory = jobs.runs.join(&name);
    let taken = || failed(format!("a run named {name} is already on this node"));
    let _start = Start::claim(&directory).ok_or_else(taken)?;
    if directory.exists() {
        return Err(taken());
    }
    make_private(&jobs.logs)?;

    // Written aside and moved into place, so a listing never reads half a
    // record. The dot keeps it from being one.
    let aside = jobs.runs.join(format!(".{name}"));
    let _ = fs::remove_dir_all(&aside); // of a start that was cut short
    let written = (|| {
        make_private(&aside.join("tmp"))?;
        let labels = serde_json::to_vec(&labels).map_err(|e| failed(e.to_string()))?;
        write_private(&aside.join("labels.json"), &labels)?;
        write_private(&aside.join("job.plist"), plist.as_bytes())?;
        // An earlier run of this name left no log; the engine appends to this one.
        write_private(&jobs.log(&name), b"")?;
        fs::rename(&aside, &directory)
            .map_err(|error| failed(format!("creating {}: {error}", directory.display())))
    })();
    if let Err(error) = written {
        let _ = fs::remove_dir_all(&aside);
        return Err(error);
    }

    let job = directory.join("job.plist").display().to_string();
    let said = (jobs.launchctl)(&["bootstrap", &jobs.domain, &job], ASK_TIMEOUT);
    if said.code != Some(0) {
        let reason = match said.stderr.trim() {
            "" => "it did not answer in time",
            reason => reason,
        };
        // It may be loaded all the same. The record goes only once it is not:
        // an engine nobody has a record of cannot be stopped.
        let left = if jobs.unload(&name) {
            forget(jobs, &name);
            ""
        } else {
            "; it may be running, and stopping the run takes it away"
        };
        return Err(failed(format!(
            "launchd did not start {name}: {reason}{left}"
        )));
    }
    Ok(info(jobs, &name, labels))
}

/// Stop a rank and remove it, as `stop_container` does: `true` once it is gone,
/// `false` for one that was not there or would not go. Never an error. launchd
/// gives the engine [`EXIT_TIMEOUT_SECONDS`] and then kills it.
pub fn stop(jobs: &Jobs, name: &str) -> bool {
    let Ok(name) = checked_name(name) else {
        return false;
    };
    if !jobs.runs.join(name).is_dir() && jobs.print(name).code == Some(NOT_LOADED) {
        return false;
    }
    let gone = jobs.unload(name);
    if gone {
        forget(jobs, name);
    }
    gone
}

/// `running`, `created`, `exited`, `missing` or `unknown`: the vocabulary of
/// `get_container_status`, and like it `unknown` is never `missing`.
pub fn status(jobs: &Jobs, name: &str) -> ContainerStatus {
    let known = checked_name(name).is_ok_and(|name| jobs.runs.join(name).is_dir());
    if !known {
        return ContainerStatus {
            status: "missing".into(),
            state_json: "{}".into(),
            error: Some(format!("Run '{name}' not found")),
            ..Default::default()
        };
    }
    let state = jobs.state(name);
    ContainerStatus {
        running: state.status == "running",
        status: state.status.into(),
        id: Some(format!("{LABEL_PREFIX}{name}")),
        error: state.error.clone(),
        state_json: state.to_json(),
    }
}

/// The end of a rank's output; a negative `tail` is all that is read. A run that
/// is not there is a string, as for a container.
pub fn logs(jobs: &Jobs, name: &str, tail: Option<i32>) -> DockerResult<String> {
    let name = checked_name(name)?;
    let mut file = match fs::File::open(jobs.log(name)) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Ok(format!("Run '{name}' not found"))
        }
        Err(error) => return Err(failed(format!("reading the log: {error}"))),
    };
    let mut read = || -> std::io::Result<Vec<u8>> {
        let from = file.metadata()?.len().saturating_sub(LOG_WINDOW);
        file.seek(SeekFrom::Start(from))?;
        let mut bytes = Vec::new();
        // Bounded: the engine may be writing while this reads.
        Read::take(&mut file, LOG_WINDOW).read_to_end(&mut bytes)?;
        if from > 0 {
            // The window opens inside a line; what is left of it is not one.
            let end = bytes
                .iter()
                .position(|b| *b == b'\n')
                .map_or(0, |at| at + 1);
            bytes.drain(..end);
        }
        Ok(bytes)
    };
    let bytes = read().map_err(|error| failed(format!("reading the log: {error}")))?;
    let text = String::from_utf8_lossy(&bytes);
    let wanted = usize::try_from(tail.unwrap_or(200)).unwrap_or(usize::MAX);
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    Ok(lines[lines.len().saturating_sub(wanted)..].concat())
}

/// Every run on this node whose labels match.
pub fn list(jobs: &Jobs, wanted: &BTreeMap<String, String>) -> DockerResult<Vec<ContainerInfo>> {
    let entries = match fs::read_dir(&jobs.runs) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(failed(format!("reading the runs: {error}"))),
    };
    let mut found = Vec::new();
    for entry in entries {
        // A list that silently leaves one out reads as "that run is gone".
        let entry = entry.map_err(|error| failed(format!("reading the runs: {error}")))?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if checked_name(&name).is_err() {
            continue;
        }
        let read = match fs::read(entry.path().join("labels.json")) {
            // Being removed right now.
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => Err(error.to_string()),
            Ok(bytes) => serde_json::from_slice(&bytes).map_err(|error| error.to_string()),
        };
        let labels: BTreeMap<String, String> = match read {
            Ok(labels) => labels,
            // Nothing runs under this record, so leaving it out hides nothing,
            // and the others are still told.
            Err(error) if jobs.print(&name).code == Some(NOT_LOADED) => {
                tracing::error!(%name, %error, "a run's labels are unreadable");
                continue;
            }
            Err(error) => return Err(failed(format!("the labels of {name}: {error}"))),
        };
        if labels::labels_match(&labels, wanted) {
            found.push(info(jobs, &name, labels));
        }
    }
    found.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(found)
}

/// The process of each run that is up, by the id the run is listed under.
///
/// Best effort: it feeds a reading, and a run left out of it is one whose
/// memory is unknown, never one that holds none.
pub fn processes(jobs: &Jobs) -> Vec<(u32, String)> {
    let Ok(entries) = fs::read_dir(&jobs.runs) else {
        return Vec::new();
    };
    let mut found: Vec<(u32, String)> = entries
        .flatten()
        .filter_map(|entry| {
            let name = entry.file_name().to_string_lossy().into_owned();
            checked_name(&name).ok()?;
            let pid = pid_of(&jobs.print(&name))?;
            Some((pid, format!("{LABEL_PREFIX}{name}")))
        })
        .collect();
    found.sort();
    found
}

/// The process of a job launchd says is running. Pure.
fn pid_of(said: &Said) -> Option<u32> {
    if state_of(said).status != "running" {
        return None;
    }
    said.stdout
        .lines()
        .find_map(|line| line.strip_prefix("\tpid = ")?.trim().parse().ok())
}

fn info(jobs: &Jobs, name: &str, labels: BTreeMap<String, String>) -> ContainerInfo {
    let metadata = labels::from_labels(&labels);
    ContainerInfo {
        id: format!("{LABEL_PREFIX}{name}"),
        name: name.to_string(),
        status: jobs.state(name).status.to_string(),
        image: metadata.image.clone(),
        metadata: Some(metadata),
        labels: labels.into_iter().collect(),
    }
}

/// A job as `launchctl print` describes it.
#[derive(Debug, PartialEq)]
struct State {
    status: &'static str,
    exit_code: Option<i32>,
    signal: Option<i32>,
    error: Option<String>,
}

impl State {
    fn only(status: &'static str) -> Self {
        Self {
            status,
            exit_code: None,
            signal: None,
            error: None,
        }
    }

    /// In Docker's words, which the control plane already reads. `Signal` is
    /// ours: a `SIGKILL` nobody asked for is probably the kernel's, for memory.
    fn to_json(&self) -> String {
        let mut state = serde_json::Map::new();
        state.insert("Status".into(), self.status.into());
        state.insert("Running".into(), (self.status == "running").into());
        if let Some(code) = self.exit_code.or(self.signal.map(|signal| 128 + signal)) {
            state.insert("ExitCode".into(), code.into());
        }
        if let Some(signal) = self.signal {
            state.insert("Signal".into(), signal.into());
        }
        serde_json::Value::Object(state).to_string()
    }
}

/// Read what launchd said of a job this node has a record of. Pure.
fn state_of(said: &Said) -> State {
    match said.code {
        Some(0) => {}
        // On disk and not loaded: the Mac restarted, and a run is not started
        // again by itself.
        Some(NOT_LOADED) => return State::only("exited"),
        _ => {
            return State {
                error: Some(match said.stderr.trim() {
                    "" => "launchd did not answer".to_string(),
                    reason => reason.to_string(),
                }),
                ..State::only("unknown")
            }
        }
    }
    // One tab is the job's own line; deeper ones are its nested blocks.
    let field = |name: &str| {
        said.stdout.lines().find_map(|line| {
            let line = line.strip_prefix('\t')?;
            line.strip_prefix(name)?.strip_prefix(" = ")
        })
    };
    match field("state") {
        Some("running") => State::only("running"),
        Some("not running") => {
            // `Killed: 9`
            let signal = field("last terminating signal")
                .and_then(|text| text.rsplit(' ').next())
                .and_then(|number| number.parse().ok());
            // `(never exited)` is a job that has not run yet.
            let exit_code = field("last exit code")
                .and_then(|text| text.split(':').next())
                .and_then(|number| number.trim().parse().ok());
            State {
                exit_code: exit_code.filter(|_| signal.is_none()),
                signal,
                ..State::only(if signal.is_some() || exit_code.is_some() {
                    "exited"
                } else {
                    "created"
                })
            }
        }
        // On its way up (`spawn scheduled`, `xpcproxy`).
        Some(_) => State::only("created"),
        None => State {
            error: Some("launchd named no state for the job".into()),
            ..State::only("unknown")
        },
    }
}

/// What the engine of the run `name` may touch, in `sandbox-exec`'s language.
/// The last rule that matches wins.
///
/// It writes to its own scratch directory, to llama.cpp's download cache and to
/// Metal's compiled shaders (without those a start on an M6 took 6.4 s, not
/// 0.5), and nowhere else. Its log is opened by launchd. Of the home it reads
/// the engines and the model caches, but not the hub's token: a run that needs
/// one is given it. The rest of the disk it may read, and the network is open.
///
/// `program` is one that is kept somewhere else in the home, to be read too.
fn confinement(jobs: &Jobs, name: &str, program: Option<&Path>) -> DockerResult<String> {
    // Rules are held against the path with every link followed.
    let home = real(&jobs.home);
    let scratch = real(&jobs.runs).join(name).join("tmp");
    let downloads = real(&home.join(".cache/llama.cpp"));
    let hub = home.join(".cache/huggingface");
    let mut written = vec![quoted("subpath", &scratch)?, quoted("subpath", &downloads)?];
    if let Some(caches) = &jobs.caches {
        for folder in ["com.apple.metal", "com.apple.metalfe"] {
            written.push(quoted("subpath", &real(caches).join(folder))?);
        }
    }
    let mut read = vec![
        quoted("subpath", &real(&jobs.engines))?,
        quoted("subpath", &real(&hub))?,
        quoted("subpath", &scratch)?,
        quoted("subpath", &downloads)?,
    ];
    if let Some(program) = program {
        read.push(quoted("literal", &real(program))?);
    }
    let tokens = [
        quoted("literal", &real(&hub).join("token"))?,
        quoted("literal", &real(&hub).join("stored_tokens"))?,
    ];
    Ok(format!(
        "(version 1) (allow default) \
         (deny file-write*) \
         (allow file-write* (literal \"/dev/null\") (literal \"/dev/dtracehelper\") {}) \
         (deny file-read-data {}) (allow file-read-data {}) (deny file-read-data {})",
        written.join(" "),
        quoted("subpath", &home)?,
        read.join(" "),
        tokens.join(" "),
    ))
}

/// `path` with its links followed, as far as it exists: the engine may be the
/// one to make the rest.
fn real(path: &Path) -> PathBuf {
    if let Ok(real) = fs::canonicalize(path) {
        return real;
    }
    match (path.parent(), path.file_name()) {
        (Some(parent), Some(name)) => real(parent).join(name),
        _ => path.to_path_buf(),
    }
}

/// `(subpath "/a/b")`. A path that is not text cannot be put in a rule, and one
/// left out would change what the rule says.
fn quoted(filter: &str, path: &Path) -> DockerResult<String> {
    let text = path
        .to_str()
        .ok_or_else(|| failed(format!("{} is not a text path", path.display())))?;
    let text = text.replace('\\', "\\\\").replace('"', "\\\"");
    Ok(format!("({filter} \"{text}\")"))
}

/// The job. `KeepAlive` is off because the reconciler decides on restarts, and
/// `Interactive` is what the measurements of #523 were made with: launchd
/// throttles the I/O and the CPU of anything less.
fn plist(
    jobs: &Jobs,
    name: &str,
    command: &[String],
    env: &BTreeMap<String, String>,
) -> anyhow::Result<String> {
    let mut argv = String::new();
    for argument in command {
        argv += &format!(
            "\t\t<string>{}</string>\n",
            plist_text("an argument", argument)?
        );
    }
    let mut variables = String::new();
    for (key, value) in env {
        variables += &format!(
            "\t\t<key>{}</key>\n\t\t<string>{}</string>\n",
            plist_text("a variable's name", key)?,
            plist_text(&format!("the variable {key}"), value)
                .map_err(|_| anyhow::anyhow!("the variable {key} holds a control character"))?,
        );
    }
    let log = plist_text("a log path", &jobs.log(name).display().to_string())?;
    let home = plist_text("a home", &jobs.home.display().to_string())?;
    Ok(format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>{LABEL_PREFIX}{name}</string>
	<key>ProgramArguments</key>
	<array>
{argv}	</array>
	<key>EnvironmentVariables</key>
	<dict>
{variables}	</dict>
	<key>WorkingDirectory</key>
	<string>{home}</string>
	<key>LimitLoadToSessionType</key>
	<string>Background</string>
	<key>ProcessType</key>
	<string>Interactive</string>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<false/>
	<key>ExitTimeOut</key>
	<integer>{EXIT_TIMEOUT_SECONDS}</integer>
	<key>StandardOutPath</key>
	<string>{log}</string>
	<key>StandardErrorPath</key>
	<string>{log}</string>
</dict>
</plist>
"#
    ))
}

fn make_private(directory: &Path) -> DockerResult<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(directory)
        .map_err(|error| failed(format!("creating {}: {error}", directory.display())))
}

/// The plist carries the run's environment, credentials included.
fn write_private(path: &Path, bytes: &[u8]) -> DockerResult<()> {
    fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)
        .and_then(|mut file| file.write_all(bytes))
        .map_err(|error| failed(format!("writing {}: {error}", path.display())))
}

fn forget(jobs: &Jobs, name: &str) {
    for result in [
        fs::remove_dir_all(jobs.runs.join(name)),
        fs::remove_file(jobs.log(name)),
    ] {
        if let Err(error) = result {
            if error.kind() != std::io::ErrorKind::NotFound {
                tracing::warn!(%name, %error, "could not remove what a run left");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::ContainerMetadata;
    use std::sync::{Arc, Mutex};

    const RUNNING: &str = "x = {\n\tstate = running\n\tpid = 7\n}\n";

    #[test]
    fn a_run_that_is_up_is_found_by_its_process() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        assert_eq!(processes(&jobs), vec![]);
        fs::create_dir_all(jobs.runs.join("sp-a")).unwrap();
        // On disk and not loaded.
        assert_eq!(processes(&jobs), vec![]);
        fake.lock().unwrap().loaded = true;
        assert_eq!(
            processes(&jobs),
            vec![(7, "com.sparkpulse.run.sp-a".to_string())]
        );
        // A pid of a nested block is not the job's.
        fake.lock().unwrap().print =
            "x = {\n\tstate = running\n\tevent = {\n\t\tpid = 9\n\t}\n}\n".into();
        assert_eq!(processes(&jobs), vec![]);
        fake.lock().unwrap().print = "x = {\n\tstate = not running\n}\n".into();
        assert_eq!(processes(&jobs), vec![]);
    }

    /// A launchd of one job: loaded by `bootstrap`, gone after `bootout`.
    #[derive(Default)]
    struct Fake {
        loaded: bool,
        print: String,
        refuse: Option<&'static str>,
        silent: bool,
        calls: Vec<String>,
    }

    fn said(code: i32, stdout: &str, stderr: &str) -> Said {
        Said {
            code: Some(code),
            stdout: stdout.into(),
            stderr: stderr.into(),
        }
    }

    fn node(home: &Path) -> (Jobs, Arc<Mutex<Fake>>) {
        let fake = Arc::new(Mutex::new(Fake {
            print: RUNNING.into(),
            ..Fake::default()
        }));
        let shared = fake.clone();
        let mut jobs = Jobs::at(
            home,
            501,
            Box::new(move |args, _| {
                let mut fake = shared.lock().unwrap();
                fake.calls.push(args.join(" "));
                if fake.silent {
                    return Said::default();
                }
                match args[0] {
                    "bootstrap" => match fake.refuse {
                        Some(why) => said(5, "", why),
                        None => {
                            fake.loaded = true;
                            said(0, "", "")
                        }
                    },
                    "bootout" => {
                        fake.loaded = false;
                        said(0, "", "")
                    }
                    _ if fake.loaded => said(0, &fake.print, ""),
                    _ => said(NOT_LOADED, "", "Could not find service"),
                }
            }),
        );
        jobs.sandbox = home.join("sandbox-exec");
        fs::write(&jobs.sandbox, "x").unwrap();
        jobs.pause = Duration::from_millis(1);
        jobs.grace = Duration::from_millis(20);
        fs::create_dir_all(jobs.engines.join("llama/bin")).unwrap();
        fs::write(jobs.engines.join("llama/bin/llama-server"), "x").unwrap();
        (jobs, fake)
    }

    fn request(jobs: &Jobs, name: &str) -> RunNative {
        RunNative {
            name: name.into(),
            argv: vec![
                jobs.engines
                    .join("llama/bin/llama-server")
                    .display()
                    .to_string(),
                "--alias".into(),
                "a <b> & $(c)".into(),
            ],
            env_vars: [("HF_TOKEN".to_string(), "s3cret".to_string())].into(),
            metadata: Some(ContainerMetadata {
                deployment: "d1".into(),
                recipe: "r1".into(),
                image: "llama-cpp/metal".into(),
                generation: 2,
                ..Default::default()
            }),
        }
    }

    fn mode(path: &Path) -> u32 {
        use std::os::unix::fs::PermissionsExt;
        fs::metadata(path).unwrap().permissions().mode() & 0o777
    }

    #[test]
    fn a_run_is_started_listed_read_and_stopped() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        let info = run(&jobs, request(&jobs, "sp-d1-g2-r0")).unwrap();
        assert_eq!(info.status, "running");
        assert_eq!(info.metadata.as_ref().unwrap().deployment, "d1");

        let directory = jobs.runs.join("sp-d1-g2-r0");
        let plist = fs::read_to_string(directory.join("job.plist")).unwrap();
        assert!(plist.contains("<string>a &lt;b&gt; &amp; $(c)</string>"));
        assert!(plist.contains("<string>com.sparkpulse.run.sp-d1-g2-r0</string>"));
        // It holds the token.
        assert_eq!(mode(&directory.join("job.plist")), 0o600);
        assert_eq!(mode(&directory), 0o700);
        assert_eq!(
            fake.lock().unwrap().calls[0],
            format!(
                "bootstrap user/501 {}",
                directory.join("job.plist").display()
            )
        );

        let of = |deployment: &str| {
            let wanted = [(labels::DEPLOYMENT.to_string(), deployment.to_string())].into();
            list(&jobs, &wanted).unwrap().len()
        };
        assert_eq!((of("d1"), of("d2")), (1, 0));
        let read = status(&jobs, "sp-d1-g2-r0");
        assert!(read.running && read.error.is_none());

        fs::write(jobs.log("sp-d1-g2-r0"), "one\ntwo\nthree\n").unwrap();
        assert_eq!(logs(&jobs, "sp-d1-g2-r0", Some(2)).unwrap(), "two\nthree\n");

        assert!(stop(&jobs, "sp-d1-g2-r0"));
        assert_eq!(status(&jobs, "sp-d1-g2-r0").status, "missing");
        assert!(!directory.exists() && !jobs.log("sp-d1-g2-r0").exists());
        assert!(!stop(&jobs, "sp-d1-g2-r0"));
    }

    #[test]
    fn only_an_installed_engine_is_run() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        std::os::unix::fs::symlink("/bin/sh", jobs.engines.join("sh")).unwrap();
        let link = jobs.engines.join("sh").display().to_string();
        let climb = jobs
            .engines
            .join("sh/../llama/bin/llama-server")
            .display()
            .to_string();
        for program in ["/bin/sh", "llama-server", &link, &climb] {
            let mut asked = request(&jobs, "r");
            asked.argv[0] = program.to_string();
            assert_eq!(
                run(&jobs, asked).unwrap_err().kind,
                "ValueError",
                "{program}"
            );
        }
        for key in ["DYLD_INSERT_LIBRARIES", "BASH_ENV", "PYTHONSTARTUP", "A=B"] {
            let mut injected = request(&jobs, "r");
            injected.env_vars.insert(key.into(), "/tmp/x".into());
            assert_eq!(
                run(&jobs, injected).unwrap_err().kind,
                "ValueError",
                "{key}"
            );
        }
        for name in ["", "..", "../x", "a/b", ".x", "a b"] {
            assert!(run(&jobs, request(&jobs, name)).is_err(), "{name}");
        }
        assert!(fake.lock().unwrap().calls.is_empty());
        assert!(!jobs.runs.exists());
    }

    #[test]
    fn an_engine_is_run_inside_its_profile() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, _) = node(home.path());
        run(&jobs, request(&jobs, "sp-d1-g2-r0")).unwrap();
        let directory = jobs.runs.join("sp-d1-g2-r0");
        let plist = fs::read_to_string(directory.join("job.plist")).unwrap();
        let at = |text: &str| plist.find(text).unwrap_or_else(|| panic!("no {text}"));
        assert!(at("/sandbox-exec</string>") < at("(deny file-write*)"));
        assert!(at("(deny file-write*)") < at("llama-server</string>"));
        assert!(directory.join("tmp").is_dir());
        assert!(plist.contains("sp-d1-g2-r0/tmp</string>"), "TMPDIR");
    }

    #[test]
    fn the_model_macos_ships_is_served_by_this_agent() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, _) = node(home.path());
        let mut request = request(&jobs, "r");
        request.argv = vec!["apple-model".into(), "--port".into(), "8080".into()];
        run(&jobs, request).unwrap();
        let plist = fs::read_to_string(jobs.runs.join("r/job.plist")).unwrap();
        let agent = std::env::current_exe().unwrap();
        let start = format!(
            "<string>{}</string>\n\t\t<string>apple-model</string>\n\t\t<string>--port</string>",
            agent.display()
        );
        assert!(plist.contains(&start), "{plist}");
        assert!(plist.contains(&format!("(literal \"{}\")", real(&agent).display())));
    }

    #[test]
    fn an_engine_is_never_run_unconfined() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        fs::remove_file(&jobs.sandbox).unwrap();
        let error = run(&jobs, request(&jobs, "sp-d1-g2-r0")).unwrap_err();
        assert!(error.message.contains("unconfined"), "{}", error.message);
        assert!(!fake.lock().unwrap().loaded);
    }

    #[test]
    fn a_path_cannot_end_its_rule() {
        assert_eq!(
            quoted("subpath", Path::new("/a\") (x \\")).unwrap(),
            r#"(subpath "/a\") (x \\")"#
        );
    }

    #[test]
    fn a_folder_yet_to_be_made_is_named_past_its_links() {
        let home = tempfile::tempdir().unwrap();
        let elsewhere = fs::canonicalize(home.path()).unwrap().join("disk");
        fs::create_dir(&elsewhere).unwrap();
        let link = home.path().join("cache");
        std::os::unix::fs::symlink(&elsewhere, &link).unwrap();
        assert_eq!(real(&link.join("a/b")), elsewhere.join("a/b"));
    }

    /// What the profile lets a program do, by the system's own word.
    #[cfg(target_os = "macos")]
    #[test]
    fn a_confined_program_keeps_to_its_own_files() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, _) = node(home.path());
        let scratch = jobs.runs.join("r/tmp");
        let hub = home.path().join(".cache/huggingface");
        fs::create_dir_all(&scratch).unwrap();
        fs::create_dir_all(&hub).unwrap();
        for (path, text) in [
            (home.path().join("secret"), "s"),
            (hub.join("token"), "t"),
            (hub.join("model"), "m"),
        ] {
            fs::write(path, text).unwrap();
        }
        let profile = confinement(&jobs, "r", None).unwrap();
        let allowed = |script: String| {
            Command::new(SANDBOX)
                .args(["-p", &profile, "/bin/sh", "-c", &script])
                .output()
                .unwrap()
                .status
                .success()
        };
        let home = home.path().display();
        let scratch = scratch.display();
        assert!(allowed(format!("echo x > '{scratch}/a'")));
        assert!(allowed(format!("cat '{home}/.cache/huggingface/model'")));
        assert!(allowed("cat /etc/hosts".into()));
        assert!(!allowed(format!("echo x > '{home}/a'")));
        assert!(!allowed(format!("echo x > '{home}/.cache/huggingface/a'")));
        assert!(!allowed(format!("cat '{home}/secret'")));
        assert!(!allowed(format!("cat '{home}/.cache/huggingface/token'")));
        assert!(!allowed(format!("ls '{home}'")));
        // A link does not lead out.
        assert!(!allowed(format!(
            "ln -s '{home}/b' '{scratch}/l'; echo x > '{scratch}/l'"
        )));
    }

    #[test]
    fn a_job_launchd_refuses_leaves_nothing_behind() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        fake.lock().unwrap().refuse = Some("Bootstrap failed: 5: Input/output error");
        let error = run(&jobs, request(&jobs, "r")).unwrap_err();
        assert!(error.message.contains("Input/output error"));
        assert_eq!(status(&jobs, "r").status, "missing");
        assert!(!jobs.log("r").exists());
        fake.lock().unwrap().refuse = None;
        run(&jobs, request(&jobs, "r")).unwrap();
        let twice = run(&jobs, request(&jobs, "r")).unwrap_err();
        assert!(twice.message.contains("already on this node"));
        assert!(status(&jobs, "r").running, "the first one is untouched");
    }

    #[test]
    fn a_start_that_cannot_be_taken_back_keeps_its_record() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        fake.lock().unwrap().silent = true;
        let error = run(&jobs, request(&jobs, "r")).unwrap_err();
        assert!(
            error.message.contains("may be running"),
            "{}",
            error.message
        );
        fake.lock().unwrap().silent = false;
        fake.lock().unwrap().loaded = true;
        assert_eq!(list(&jobs, &BTreeMap::new()).unwrap().len(), 1);
        assert!(stop(&jobs, "r"));
        assert!(list(&jobs, &BTreeMap::new()).unwrap().is_empty());
    }

    #[test]
    fn a_run_being_started_has_not_ended() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        run(&jobs, request(&jobs, "r")).unwrap();
        fake.lock().unwrap().loaded = false;
        let start = Start::claim(&jobs.runs.join("r")).unwrap();
        assert_eq!(status(&jobs, "r").status, "created");
        assert!(run(&jobs, request(&jobs, "r")).is_err());
        drop(start);
        assert_eq!(status(&jobs, "r").status, "exited");
    }

    #[test]
    fn one_unreadable_record_does_not_hide_the_others() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        for name in ["a", "b"] {
            run(&jobs, request(&jobs, name)).unwrap();
        }
        fs::write(jobs.runs.join("a/labels.json"), "").unwrap();
        // Something may be running under it: said, not left out.
        assert!(list(&jobs, &BTreeMap::new()).is_err());
        fake.lock().unwrap().loaded = false;
        let found = list(&jobs, &BTreeMap::new()).unwrap();
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].name, "b");
    }

    #[test]
    fn a_long_log_starts_at_a_whole_line() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, _) = node(home.path());
        run(&jobs, request(&jobs, "r")).unwrap();
        let line = format!("{}\n", "x".repeat(99));
        fs::write(jobs.log("r"), line.repeat(12_000)).unwrap();
        let text = logs(&jobs, "r", Some(-1)).unwrap();
        assert!(text.len() as u64 <= LOG_WINDOW && text.len() > 1_000_000);
        assert!(text.split_inclusive('\n').all(|found| found == line));
    }

    #[test]
    fn a_launchd_that_does_not_answer_is_unknown() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        run(&jobs, request(&jobs, "r")).unwrap();
        fake.lock().unwrap().silent = true;
        let read = status(&jobs, "r");
        assert_eq!(read.status, "unknown");
        assert!(read.error.is_some());
    }

    /// Over the machine's own launchd, which the fake only imitates.
    #[cfg(target_os = "macos")]
    #[test]
    fn launchd_itself_runs_reports_and_stops_a_job() {
        use std::os::unix::fs::PermissionsExt;
        let home = tempfile::tempdir().unwrap();
        // SAFETY: `getuid` has no preconditions and cannot fail.
        let uid = unsafe { libc::getuid() };
        let jobs = Jobs::at(home.path(), uid, Box::new(launchctl));
        let start = |name: &str, script: &str| {
            fs::create_dir_all(&jobs.engines).unwrap();
            let program = jobs.engines.join(name);
            fs::write(&program, format!("#!/bin/sh\n{script}\n")).unwrap();
            fs::set_permissions(&program, fs::Permissions::from_mode(0o755)).unwrap();
            let mut asked = request(&jobs, name);
            asked.argv = vec![program.display().to_string(), "a b".into()];
            run(&jobs, asked).unwrap();
        };
        let until = |name: &str, wanted: &str| {
            let deadline = Instant::now() + Duration::from_secs(20);
            loop {
                let read = status(&jobs, name);
                if read.status == wanted {
                    return read;
                }
                assert!(Instant::now() < deadline, "{name}: {read:?}");
                std::thread::sleep(Duration::from_millis(100));
            }
        };
        let (serves, fails) = (
            format!("test-{}-serves", std::process::id()),
            format!("test-{}-fails", std::process::id()),
        );
        start(&serves, "echo \"got $1\"; exec sleep 60");
        start(&fails, "exit 3");
        let ended = until(&fails, "exited");
        until(&serves, "running");
        let said = logs(&jobs, &serves, None);
        // Both are taken away before anything is asserted.
        let stopped = (stop(&jobs, &serves), stop(&jobs, &fails));
        assert_eq!(stopped, (true, true));
        assert!(ended.state_json.contains("\"ExitCode\":3"), "{ended:?}");
        assert_eq!(said.unwrap(), "got a b\n");
        assert_eq!(status(&jobs, &serves).status, "missing");
        assert_eq!(jobs.print(&serves).code, Some(NOT_LOADED));
    }

    #[test]
    fn how_a_job_ended_is_read_from_its_own_lines() {
        let of = |text: &str| state_of(&said(0, text, ""));
        let failed = of("x = {\n\tstate = not running\n\tlast exit code = 1\n}\n");
        assert_eq!((failed.status, failed.exit_code), ("exited", Some(1)));
        let killed = of("x = {\n\tstate = not running\n\tlast terminating signal = Killed: 9\n}\n");
        assert_eq!((killed.status, killed.signal), ("exited", Some(9)));
        assert!(killed.to_json().contains("\"ExitCode\":137"));
        let fresh = of("x = {\n\tstate = not running\n\tlast exit code = (never exited)\n}\n");
        assert_eq!(fresh.status, "created");
        // A nested block's `state` is not the job's.
        assert_eq!(
            of("x = {\n\tendpoints = {\n\t\tstate = running\n\t}\n}\n").status,
            "unknown"
        );
        // A Mac that restarted has the record and no job.
        assert_eq!(state_of(&said(NOT_LOADED, "", "")).status, "exited");
    }
}
