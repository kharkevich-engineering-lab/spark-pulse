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
//! one element of the job's `ProgramArguments`: no shell reads any of it.
//!
//! Every function takes a [`Jobs`], which says where things are and how
//! `launchctl` is run, so the logic is tested on Linux too.

use std::collections::BTreeMap;
use std::fs;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant};

use super::{bounded, labels, DockerResult, OpError};
use crate::proto::{ContainerInfo, ContainerStatus, RunNative};
use crate::render::plist_text;

const LABEL_PREFIX: &str = "com.sparkpulse.run.";
/// `launchctl print`'s answer for a job that is not loaded.
const NOT_LOADED: i32 = 113;
const ASK_TIMEOUT: Duration = Duration::from_secs(10);
/// What launchd gives a job between `SIGTERM` and `SIGKILL`.
const EXIT_TIMEOUT_SECONDS: u64 = 30;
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
    /// `user/<uid>`, the domain that exists with nobody logged in.
    domain: String,
    launchctl: Launchctl,
    pause: Duration,
}

impl Jobs {
    pub fn of_this_user() -> DockerResult<Self> {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .filter(|home| home.is_absolute())
            .ok_or_else(|| failed("this agent has no HOME to keep runs in"))?;
        // SAFETY: `getuid` has no preconditions and cannot fail.
        let uid = unsafe { libc::getuid() };
        Ok(Self::at(&home, uid, Box::new(launchctl)))
    }

    fn at(home: &Path, uid: u32, launchctl: Launchctl) -> Self {
        Self {
            runs: home.join("Library/Application Support/spark-pulse/runs"),
            logs: home.join("Library/Logs/spark-pulse/runs"),
            engines: home.join("Library/Caches/spark-pulse/engines"),
            home: home.to_path_buf(),
            domain: format!("user/{uid}"),
            launchctl,
            pause: Duration::from_millis(250),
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

/// The program, resolved, when it is a file under the engines directory. A link
/// that leads out of it is refused.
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
    if !path.is_absolute() {
        return Err(refused("it is not an absolute path"));
    }
    let real = fs::canonicalize(path).map_err(|_| refused("there is no such file"))?;
    if !real.starts_with(&engines) || !real.is_file() {
        return Err(refused("it is not an installed engine"));
    }
    Ok(real)
}

/// Start a rank: write its job and load it.
pub fn run(jobs: &Jobs, request: RunNative) -> DockerResult<ContainerInfo> {
    let name = checked_name(&request.name)?.to_string();
    let (program, arguments) = request
        .argv
        .split_first()
        .ok_or_else(|| OpError::new("ValueError", "a run needs a program"))?;
    let program = checked_program(jobs, program)?;
    let mut env: BTreeMap<String, String> = request.env_vars.into_iter().collect();
    if let Some(key) = env
        .keys()
        .find(|key| key.is_empty() || key.contains('=') || key.starts_with("DYLD_"))
    {
        return Err(OpError::new(
            "ValueError",
            format!("will not set {key:?} for an engine"),
        ));
    }
    env.entry("HOME".into())
        .or_insert_with(|| jobs.home.display().to_string());

    let mut metadata = request.metadata.unwrap_or_default();
    let image = metadata.image.clone();
    let labels = labels::prepare(&mut metadata, &name, &image);

    let plist = plist(jobs, &name, &program, arguments, &env)
        .map_err(|error| OpError::new("ValueError", error.to_string()))?;

    make_private(&jobs.runs)?;
    make_private(&jobs.logs)?;
    let directory = jobs.runs.join(&name);
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&directory)
        .map_err(|error| match error.kind() {
            std::io::ErrorKind::AlreadyExists => {
                failed(format!("a run named {name} is already on this node"))
            }
            _ => failed(format!("creating {}: {error}", directory.display())),
        })?;

    let started = (|| {
        let labels = serde_json::to_vec(&labels).map_err(|e| failed(e.to_string()))?;
        write_private(&directory.join("labels.json"), &labels)?;
        let path = directory.join("job.plist");
        write_private(&path, plist.as_bytes())?;
        // An earlier run of this name left no log; the engine appends to this one.
        write_private(&jobs.log(&name), b"")?;
        let said = (jobs.launchctl)(
            &["bootstrap", &jobs.domain, &path.display().to_string()],
            ASK_TIMEOUT,
        );
        match said.code {
            Some(0) => Ok(()),
            // Loaded or not is unknown: nothing of it may be left behind.
            _ => {
                let _ = (jobs.launchctl)(&["bootout", &jobs.target(&name)], ASK_TIMEOUT);
                Err(failed(format!(
                    "launchd did not start {name}: {}",
                    match said.stderr.trim() {
                        "" => "it did not answer in time",
                        reason => reason,
                    }
                )))
            }
        }
    })();
    if let Err(error) = started {
        forget(jobs, &name);
        return Err(error);
    }
    Ok(info(jobs, &name, labels))
}

/// Stop a rank and remove it, as `stop_container` does: `true` once it is gone,
/// `false` for one that was not there or would not go. Never an error.
pub fn stop(jobs: &Jobs, name: &str, timeout: Option<i32>) -> bool {
    let Ok(name) = checked_name(name) else {
        return false;
    };
    if !jobs.runs.join(name).is_dir() && jobs.print(name).code == Some(NOT_LOADED) {
        return false;
    }
    let grace = Duration::from_secs(
        timeout
            .and_then(|seconds| u64::try_from(seconds).ok())
            .unwrap_or(EXIT_TIMEOUT_SECONDS)
            .max(EXIT_TIMEOUT_SECONDS)
            + 5,
    );
    let deadline = Instant::now() + grace;
    let _ = (jobs.launchctl)(&["bootout", &jobs.target(name)], grace);
    loop {
        // Only launchd saying "not loaded" is gone. No answer is not.
        if jobs.print(name).code == Some(NOT_LOADED) {
            forget(jobs, name);
            return true;
        }
        if Instant::now() >= deadline {
            tracing::error!(%name, "launchd still holds the job");
            return false;
        }
        std::thread::sleep(jobs.pause);
    }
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
    let state = state_of(&jobs.print(name));
    ContainerStatus {
        running: state.status == "running",
        status: state.status.into(),
        id: Some(format!("{LABEL_PREFIX}{name}")),
        error: state.error.clone(),
        state_json: state.to_json(),
    }
}

/// The end of a rank's output. A run that is not there is a string, as for a
/// container.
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
        let length = file.metadata()?.len();
        file.seek(SeekFrom::Start(length.saturating_sub(LOG_WINDOW)))?;
        let mut bytes = Vec::new();
        // Bounded: the engine may be writing while this reads.
        Read::take(&mut file, LOG_WINDOW).read_to_end(&mut bytes)?;
        Ok(bytes)
    };
    let bytes = read().map_err(|error| failed(format!("reading the log: {error}")))?;
    let text = String::from_utf8_lossy(&bytes);
    let wanted = usize::try_from(tail.unwrap_or(200)).unwrap_or(0);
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
        let labels: BTreeMap<String, String> = match fs::read(entry.path().join("labels.json")) {
            Ok(bytes) => serde_json::from_slice(&bytes)
                .map_err(|error| failed(format!("the labels of {name}: {error}")))?,
            // Being created or removed right now.
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => return Err(failed(format!("the labels of {name}: {error}"))),
        };
        if labels::labels_match(&labels, wanted) {
            found.push(info(jobs, &name, labels));
        }
    }
    found.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(found)
}

fn info(jobs: &Jobs, name: &str, labels: BTreeMap<String, String>) -> ContainerInfo {
    let metadata = labels::from_labels(&labels);
    ContainerInfo {
        id: format!("{LABEL_PREFIX}{name}"),
        name: name.to_string(),
        status: state_of(&jobs.print(name)).status.to_string(),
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

/// The job. `KeepAlive` is off because the reconciler decides on restarts, and
/// `Interactive` is what the measurements of #523 were made with: launchd
/// throttles the I/O and the CPU of anything less.
fn plist(
    jobs: &Jobs,
    name: &str,
    program: &Path,
    arguments: &[String],
    env: &BTreeMap<String, String>,
) -> anyhow::Result<String> {
    let mut argv = String::new();
    for argument in std::iter::once(&program.display().to_string()).chain(arguments) {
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
        jobs.pause = Duration::from_millis(1);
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

        assert!(stop(&jobs, "sp-d1-g2-r0", None));
        assert_eq!(status(&jobs, "sp-d1-g2-r0").status, "missing");
        assert!(!directory.exists() && !jobs.log("sp-d1-g2-r0").exists());
        assert!(!stop(&jobs, "sp-d1-g2-r0", None));
    }

    #[test]
    fn only_an_installed_engine_is_run() {
        let home = tempfile::tempdir().unwrap();
        let (jobs, fake) = node(home.path());
        std::os::unix::fs::symlink("/bin/sh", jobs.engines.join("sh")).unwrap();
        let link = jobs.engines.join("sh").display().to_string();
        let climb = jobs
            .engines
            .join("../../../../bin/sh")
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
        let mut injected = request(&jobs, "r");
        injected
            .env_vars
            .insert("DYLD_INSERT_LIBRARIES".into(), "/tmp/x".into());
        assert_eq!(run(&jobs, injected).unwrap_err().kind, "ValueError");
        for name in ["", "..", "../x", "a/b", ".x", "a b"] {
            assert!(run(&jobs, request(&jobs, name)).is_err(), "{name}");
        }
        assert!(fake.lock().unwrap().calls.is_empty());
        assert!(!jobs.runs.exists());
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
        let stopped = (stop(&jobs, &serves, None), stop(&jobs, &fails, None));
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
