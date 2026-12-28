//! `spark-pulse-agent install` and `render` (#359).
//!
//! The join path used to be a POSIX script the control plane served; the binary
//! now installs itself. The printed command fetches the binary, checks it
//! against the SHA-256 the command carries and runs `install --join`, which
//! does everything the script did, in one code path beside the update code:
//! fetch the bundle and hold it to its hash, settle what to do about an
//! identity the node already holds, enrol, lay the release out, write the user
//! unit, install the sudoers drop-ins (each checked with `visudo -cf` before it
//! is moved in), the helper, and start the unit.
//!
//! Security properties, all inherited from the script this replaces:
//!
//! * the token comes from `SPARK_PULSE_JOIN_TOKEN` or a 0600 file, never from
//!   an argument (`--token` is refused by name), and is spent only on the
//!   enrolment listener, over TLS, after the CA is checked against `--pin`;
//! * the bundle is trusted only by the hash in the command, and a platform the
//!   command carries no hash for is refused before anything is fetched;
//! * every value that reaches a unit or a sudoers rule is checked first.
//!
//! `--dry-run` plans without touching anything; `--json` reports every step.

use std::io::{BufRead, IsTerminal};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use clap::{Args, Subcommand};
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::render::{self, Platform, UserLayout};
use crate::{enroll, executor, identity, session};

/// The environment variable the join command passes the token through.
pub const TOKEN_ENV: &str = "SPARK_PULSE_JOIN_TOKEN";

/// Where sudo reads its drop-ins.
const SUDOERS_DIR: &str = "/etc/sudoers.d";

// ── Arguments ───────────────────────────────────────────────────────────────

#[derive(Debug, Args)]
pub struct InstallArgs {
    /// Install scope. Only the user scope is written by this installer.
    #[arg(long, default_value = "user", value_parser = ["user"])]
    pub scope: String,

    /// Sudoers drop-ins to install, comma separated: nmcli, memory, tuning.
    #[arg(long, value_delimiter = ',', value_name = "KIND,...")]
    pub sudoers: Vec<String>,

    /// Only write the --sudoers drop-ins (the doctor's repair): no release, no
    /// unit, no enrolment, nothing started. Needs sudo; --control is not asked.
    #[arg(long)]
    pub sudoers_only: bool,

    /// On a Mac, start the agent at boot with nobody logged in (needs sudo).
    /// Linux does it without being asked, by lingering.
    #[arg(long)]
    pub boot: bool,

    /// Only do what `--boot` does (the doctor's repair): no release, no
    /// enrolment, nothing restarted. --control is not asked.
    #[arg(long)]
    pub boot_only: bool,

    /// Install the privileged helper too (needs sudo and a bundle).
    #[arg(long)]
    pub helper: bool,

    /// The control plane's web address (http://HOST:PORT): fetch the bundle
    /// from it and enrol with the token in SPARK_PULSE_JOIN_TOKEN.
    #[arg(long, value_name = "URL")]
    pub join: Option<String>,

    /// Where the agent dials once running (HOST:PORT, comma separated).
    #[arg(long, value_name = "HOST:PORT")]
    pub control: Option<String>,

    /// The enrolment listener (HOST:PORT, comma separated). With --join, or
    /// alone to enrol and lay out this binary (the SSH install's way).
    #[arg(long, value_name = "HOST:PORT", default_value = "")]
    pub enroll_target: String,

    /// SPKI pin of the cluster CA. When enrolling: there is no way to skip it.
    #[arg(long, default_value = "")]
    pub pin: String,

    /// `TARGET=SHA256,...`: the only bundles this command trusts.
    #[arg(long, default_value = "")]
    pub bundle_sha256: String,

    /// Read the token from this 0600 file instead of the environment.
    #[arg(long, value_name = "PATH")]
    pub token_file: Option<PathBuf>,

    /// Read the sudo password from the first line of stdin and feed it to every
    /// `sudo` the installer runs (`sudo -S`), for a node whose sudo asks for
    /// one. Never an argument, and not with `--token-stdin`.
    #[arg(long)]
    pub sudo_password_stdin: bool,

    /// The node's name, written into the unit's description.
    #[arg(long, default_value = "")]
    pub name: String,

    /// Read the token from stdin: asked for at a prompt, with no echo, when
    /// stdin is a terminal; the first line when it is piped. What the printed
    /// join command uses, so the token is never on a command line.
    #[arg(long)]
    pub token_stdin: bool,

    /// Refused: an argument is visible in ps(1).
    #[arg(long, hide = true)]
    pub token: Option<String>,

    /// Report what would be written and run, and do none of it.
    #[arg(long)]
    pub dry_run: bool,

    /// Print the report as JSON on stdout (progress goes to stderr).
    #[arg(long)]
    pub json: bool,
}

#[derive(Debug, Subcommand)]
pub enum RenderWhat {
    /// The user unit, for a control target.
    Unit {
        #[arg(long, default_value = "")]
        user: String,
        #[arg(long, default_value = "")]
        home: String,
        #[arg(long, value_name = "HOST:PORT")]
        control: String,
        #[arg(long, default_value = "")]
        name: String,
    },
    /// A sudoers drop-in: nmcli, memory or tuning.
    Sudoers {
        kind: String,
        #[arg(long)]
        user: String,
        /// The first line of `sudo -V` on the machine the drop-in is for. Without
        /// it the drop-in is written for this machine's own sudo; a render for
        /// another machine must say that machine's (empty: it could not be read).
        #[arg(long, value_name = "LINE")]
        sudo_version: Option<String>,
    },
}

// ── What it does, behind seams a test can replace ───────────────────────────

/// The account the agent runs as, from the passwd database and nothing else.
#[derive(Debug, Clone)]
pub struct Account {
    pub user: String,
    pub group: String,
    pub uid: u32,
    pub home: String,
    pub platform: Platform,
}

impl Account {
    /// The account called `name`, for an installer that runs as root on behalf
    /// of somebody else. The home directory is the account's own.
    pub fn named(name: &str) -> Result<Self> {
        let (uid, gid, home) =
            passwd_by_name(name).ok_or_else(|| anyhow!("there is no account named {name:?}"))?;
        let group = match group_entry(gid) {
            Some(group) => group,
            None => getent("group", gid)
                .and_then(|line| parse_group_line(&line))
                .ok_or_else(|| anyhow!("{name:?} has gid {gid}, which names no group"))?,
        };
        Ok(Self {
            user: name.to_string(),
            group,
            uid,
            home,
            platform: Platform::current(),
        })
    }

    /// The invoking user: the home directory is the account's, never `$HOME`,
    /// because a unit written for another home would run as nobody.
    pub fn current() -> Result<Self> {
        // SAFETY: getuid/getgid never fail.
        let (uid, gid) = unsafe { (libc::getuid(), libc::getgid()) };
        let (user, home) = match passwd_entry(uid) {
            Some(found) => found,
            // A static musl binary has no NSS: an account that lives in LDAP or
            // sssd is invisible to getpwuid, and `getent` is the tool that asks.
            None => getent("passwd", uid)
                .and_then(|line| parse_passwd_line(&line))
                .ok_or_else(|| anyhow!("no passwd entry for uid {uid}"))?,
        };
        let group = match group_entry(gid) {
            Some(name) => name,
            None => getent("group", gid)
                .and_then(|line| parse_group_line(&line))
                .ok_or_else(|| anyhow!("no group entry for gid {gid}"))?,
        };
        Ok(Self {
            user,
            group,
            uid,
            home,
            platform: Platform::current(),
        })
    }
}

/// The account called `name`: uid, primary group and home, from the passwd
/// database (and `getent`, for a static binary that has no NSS).
pub(crate) fn passwd_by_name(name: &str) -> Option<(u32, u32, String)> {
    let cname = std::ffi::CString::new(name).ok()?;
    // SAFETY: the entry is copied out before anything else can overwrite it.
    let found = unsafe {
        let entry = libc::getpwnam(cname.as_ptr());
        if entry.is_null() {
            None
        } else {
            Some((
                (*entry).pw_uid,
                (*entry).pw_gid,
                std::ffi::CStr::from_ptr((*entry).pw_dir)
                    .to_string_lossy()
                    .into_owned(),
            ))
        }
    };
    found.or_else(|| {
        let line = getent("passwd", name)?;
        let fields: Vec<&str> = line.trim().split(':').collect();
        match fields.as_slice() {
            [_, _, uid, gid, _, home, ..] => {
                Some((uid.parse().ok()?, gid.parse().ok()?, home.to_string()))
            }
            _ => None,
        }
    })
}

fn passwd_entry(uid: u32) -> Option<(String, String)> {
    // SAFETY: the entry is copied out before anything else can overwrite it.
    unsafe {
        let entry = libc::getpwuid(uid);
        if entry.is_null() {
            return None;
        }
        Some((
            std::ffi::CStr::from_ptr((*entry).pw_name)
                .to_string_lossy()
                .into_owned(),
            std::ffi::CStr::from_ptr((*entry).pw_dir)
                .to_string_lossy()
                .into_owned(),
        ))
    }
}

fn group_entry(gid: u32) -> Option<String> {
    // SAFETY: as above.
    unsafe {
        let entry = libc::getgrgid(gid);
        if entry.is_null() {
            return None;
        }
        Some(
            std::ffi::CStr::from_ptr((*entry).gr_name)
                .to_string_lossy()
                .into_owned(),
        )
    }
}

/// `getent <database> <id>`, run directly (no shell); its first line.
fn getent(database: &str, key: impl ToString) -> Option<String> {
    let output = Command::new("getent")
        .arg(database)
        .arg(key.to_string())
        .stdin(std::process::Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .next()
        .map(str::to_string)
}

/// `name:x:uid:gid:gecos:home:shell` to `(name, home)`.
pub fn parse_passwd_line(line: &str) -> Option<(String, String)> {
    let fields: Vec<&str> = line.trim().split(':').collect();
    match fields.as_slice() {
        [name, _, _, _, _, home, ..] if !name.is_empty() && !home.is_empty() => {
            Some((name.to_string(), home.to_string()))
        }
        _ => None,
    }
}

/// `name:x:gid:members` to `name`.
pub fn parse_group_line(line: &str) -> Option<String> {
    let fields: Vec<&str> = line.trim().split(':').collect();
    match fields.as_slice() {
        [name, _, _, ..] if !name.is_empty() => Some(name.to_string()),
        _ => None,
    }
}

/// The result of one command.
#[derive(Debug, Clone, Default)]
pub struct Outcome {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

impl Outcome {
    pub fn ok(&self) -> bool {
        self.code == 0
    }
}

/// Runs the commands the installer needs (`sudo`, `visudo`, `systemctl`). A
/// seam so a test can say which one fails.
pub trait Runner {
    fn run(&self, argv: &[String]) -> Result<Outcome>;
    /// A command that may ask the operator something (`sudo -v`).
    fn interactive(&self, argv: &[String]) -> Result<bool>;
    /// A command fed `input` on stdin (a sudo password for `sudo -S`).
    fn run_with_input(&self, argv: &[String], _input: &str) -> Result<Outcome> {
        self.run(argv)
    }
    /// Whether `path` exists, as far as this account can tell: a directory it
    /// may not search (`/etc/sudoers.d` is root's) answers `Unknown`.
    fn presence(&self, _path: &Path) -> Presence {
        Presence::Unknown
    }
}

/// What looking for one file could say.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Presence {
    Present,
    Absent,
    Unknown,
}

pub struct SystemRunner;

impl Runner for SystemRunner {
    fn run(&self, argv: &[String]) -> Result<Outcome> {
        let (program, rest) = argv.split_first().context("an empty command")?;
        let output = Command::new(program)
            .args(rest)
            .stdin(std::process::Stdio::null())
            .output()
            .with_context(|| format!("running {program}"))?;
        Ok(Outcome {
            code: output.status.code().unwrap_or(-1),
            stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        })
    }

    fn interactive(&self, argv: &[String]) -> Result<bool> {
        let (program, rest) = argv.split_first().context("an empty command")?;
        Ok(Command::new(program).args(rest).status()?.success())
    }

    fn presence(&self, path: &Path) -> Presence {
        match std::fs::symlink_metadata(path) {
            Ok(_) => Presence::Present,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Presence::Absent,
            Err(_) => Presence::Unknown,
        }
    }

    fn run_with_input(&self, argv: &[String], input: &str) -> Result<Outcome> {
        use std::io::Write;
        let (program, rest) = argv.split_first().context("an empty command")?;
        let mut child = Command::new(program)
            .args(rest)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .with_context(|| format!("running {program}"))?;
        if let Some(mut stdin) = child.stdin.take() {
            // A command that never reads (sudo with a warm cache) closes the
            // pipe first: that is not a failure.
            let _ = stdin.write_all(input.as_bytes());
        }
        let output = child.wait_with_output()?;
        Ok(Outcome {
            code: output.status.code().unwrap_or(-1),
            stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        })
    }
}

/// Whether `home` can be written into the helper's unit files: no whitespace,
/// `:`, `%`, `$`, quotes or backslash (the same refusal as the control plane's
/// `_unit_value`, and wider).
pub(crate) fn helper_home_safe(home: &str) -> bool {
    home.bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"._/-@+,=~".contains(&b))
}

/// `sudo -n`, or `sudo -S -p ''` when the password arrives on stdin.
pub(crate) fn sudo_prefix(with_password: bool) -> Vec<String> {
    if with_password {
        argv(&["sudo", "-S", "-p", ""])
    } else {
        argv(&["sudo", "-n"])
    }
}

pub(crate) fn argv(parts: &[&str]) -> Vec<String> {
    parts.iter().map(|part| part.to_string()).collect()
}

// ── The report ──────────────────────────────────────────────────────────────

#[derive(Debug, Clone, Serialize)]
pub struct Step {
    /// `mkdir`, `write`, `symlink`, `run`, `fetch`, `enrol`.
    pub action: String,
    pub target: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub owner: Option<String>,
    /// For a `write`: the SHA-256 of what is written.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
    /// For a `run`: the command's exit status, once it has run.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<i32>,
}

/// Something that did not stop the run but cost something. `capability` names
/// what was given up (`sudoers`, `linger`) so the control plane never has to
/// read the sentence.
#[derive(Debug, Clone, Serialize)]
pub struct Warning {
    pub capability: String,
    pub message: String,
    /// For a sudoers warning about one drop-in: its kind (`nmcli`, `memory`,
    /// `tuning`), so the control plane can say what that one costs.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dropin: Option<String>,
}

#[derive(Debug, Default, Serialize)]
pub struct Report {
    pub ok: bool,
    pub dry_run: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub node_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    pub steps: Vec<Step>,
    /// Things that did not stop the run but cost something: sudo not usable
    /// (the drop-ins skipped), lingering not enabled.
    pub warnings: Vec<Warning>,
    /// For `uninstall`: whether an installation was found at all.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub found: Option<bool>,
    /// For `uninstall`: whether the identity directory was actually removed.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub removed_identity: Option<bool>,
    /// For `uninstall`: `present`, `absent` or `unknown` (not readable by this
    /// account) for the sudoers drop-ins.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dropins: Option<String>,
    /// For `uninstall`: something needing root was left because sudo could not
    /// be used; `--privileged-only` with the password finishes it.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sudo_pending: Option<bool>,
    /// An existing identity this installer will not replace (exit status 2).
    #[serde(skip)]
    pub identity_refused: bool,
}

/// A held identity the installer refuses to replace: another control plane's,
/// or one it could not ask about. Its own type so the exit status can say so.
#[derive(Debug)]
struct IdentityRefused(String);

impl std::fmt::Display for IdentityRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for IdentityRefused {}

/// Records every step and, unless this is a dry run, performs it.
struct Doer<'a> {
    dry_run: bool,
    json: bool,
    runner: &'a dyn Runner,
    steps: Vec<Step>,
    warnings: Vec<Warning>,
    /// The sudo password read from stdin, when the node's sudo asks for one.
    sudo_password: Option<String>,
    /// Running as root (an uninstall of a system unit): commands run directly.
    is_root: bool,
}

impl Doer<'_> {
    fn warn(&mut self, capability: &str, message: &str) {
        self.say(&format!("warning: {message}"));
        self.warnings.push(Warning {
            capability: capability.into(),
            message: message.to_string(),
            dropin: None,
        });
    }

    fn warn_dropin(&mut self, kind: &str, message: &str) {
        self.warn("sudoers", message);
        if let Some(last) = self.warnings.last_mut() {
            last.dropin = Some(kind.to_string());
        }
    }

    /// A drop-in this machine's sudo cannot take: a warning under its own
    /// capability, which the doctor's repair does not count as a failure.
    fn warn_dropin_unsupported(&mut self, kind: &str, message: &str) {
        self.warn("sudoers-unsupported", message);
        if let Some(last) = self.warnings.last_mut() {
            last.dropin = Some(kind.to_string());
        }
    }

    fn say(&self, message: &str) {
        if self.json {
            eprintln!("spark-pulse install: {message}");
        } else {
            println!("spark-pulse install: {message}");
        }
    }

    fn record(&mut self, action: &str, target: &str) -> &mut Step {
        self.steps.push(Step {
            action: action.into(),
            target: target.into(),
            mode: None,
            owner: None,
            sha256: None,
            status: None,
        });
        self.steps.last_mut().expect("just pushed")
    }

    /// Create `path` with `mode`. An existing directory keeps its mode (never
    /// loosen `~/.config/systemd/user`) unless `exact` says this one must be
    /// `mode` (the release and the identity directory, which this installer owns).
    fn mkdir(&mut self, path: &Path, mode: u32, exact: bool) -> Result<()> {
        self.record("mkdir", &path.display().to_string()).mode = Some(format!("{mode:04o}"));
        if self.dry_run {
            return Ok(());
        }
        let existed = path.is_dir();
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(mode)
            .create(path)
            .with_context(|| format!("creating {}", path.display()))?;
        if exact || !existed {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))?;
        }
        Ok(())
    }

    /// Write `content` to `path` through a temporary name, then rename it in.
    fn write(&mut self, path: &Path, content: &[u8], mode: u32) -> Result<()> {
        let step = self.record("write", &path.display().to_string());
        step.mode = Some(format!("{mode:04o}"));
        step.sha256 = Some(hex(&Sha256::digest(content)));
        if self.dry_run {
            return Ok(());
        }
        let staged = path.with_extension("new");
        {
            use std::io::Write;
            let mut file = std::fs::OpenOptions::new()
                .write(true)
                .create(true)
                .truncate(true)
                .mode(mode)
                .open(&staged)
                .with_context(|| format!("writing {}", staged.display()))?;
            file.write_all(content)?;
        }
        std::fs::set_permissions(&staged, std::fs::Permissions::from_mode(mode))?;
        std::fs::rename(&staged, path).with_context(|| format!("replacing {}", path.display()))?;
        Ok(())
    }

    /// Point `link` at `target`, replacing what is there in one rename.
    fn symlink(&mut self, link: &Path, target: &str) -> Result<()> {
        self.record("symlink", &format!("{} -> {target}", link.display()));
        if self.dry_run {
            return Ok(());
        }
        let staged = link.with_extension("new");
        let _ = std::fs::remove_file(&staged);
        std::os::unix::fs::symlink(target, &staged)?;
        std::fs::rename(&staged, link)?;
        Ok(())
    }

    /// `argv` as root: unchanged when the installer already is root, otherwise
    /// behind `sudo -n`, or `sudo -S -p ''` when the sudo password was handed in
    /// (it is then written to the command's stdin by `run`).
    fn privileged(&self, parts: &[&str]) -> Vec<String> {
        if self.is_root {
            return argv(parts);
        }
        let mut command = sudo_prefix(self.sudo_password.is_some());
        command.extend(argv(parts));
        command
    }

    fn run(&mut self, command: Vec<String>) -> Result<Outcome> {
        self.record("run", &command.join(" "));
        if self.dry_run {
            return Ok(Outcome::default());
        }
        let outcome = match (&self.sudo_password, command.first().map(String::as_str)) {
            (Some(password), Some("sudo")) => self
                .runner
                .run_with_input(&command, &format!("{password}\n")),
            _ => self.runner.run(&command),
        };
        if let (Ok(done), Some(step)) = (&outcome, self.steps.last_mut()) {
            step.status = Some(done.code);
        }
        outcome
    }

    fn run_ok(&mut self, command: Vec<String>, what: &str) -> Result<Outcome> {
        let outcome = self.run(command)?;
        if !outcome.ok() {
            bail!("{what}: {}", outcome.stderr.trim());
        }
        Ok(outcome)
    }
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

// ── Pure decisions ──────────────────────────────────────────────────────────

/// The bundle target for this machine's architecture.
pub fn target_for_arch(arch: &str) -> Option<&'static str> {
    match arch {
        "aarch64" | "arm64" => Some("aarch64-unknown-linux-musl"),
        "x86_64" | "amd64" => Some("x86_64-unknown-linux-musl"),
        _ => None,
    }
}

/// The bundle target for this machine: a Mac's agent is built for Apple silicon.
pub fn target_for(platform: Platform, arch: &str) -> Option<&'static str> {
    match (platform, arch) {
        (Platform::Linux, _) => target_for_arch(arch),
        (Platform::Mac, "aarch64" | "arm64") => Some("aarch64-apple-darwin"),
        (Platform::Mac, _) => None,
    }
}

/// The SHA-256 the command carries for `target`: no hash, no install.
pub fn expected_hash(pairs: &str, target: &str) -> Result<String> {
    let found = pairs
        .split(',')
        .filter_map(|pair| pair.split_once('='))
        .find(|(name, _)| *name == target)
        .map(|(_, digest)| digest.to_string())
        .unwrap_or_default();
    if found.is_empty() {
        bail!(
            "the command carries no bundle hash for {target}; refusing to install an unpinned bundle"
        );
    }
    if found.len() != 64
        || !found
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    {
        bail!("the bundle hash for {target} is not a sha256");
    }
    Ok(found)
}

/// Everything that reaches a unit, a path or a URL is checked against a narrow
/// set first, so a value cannot become a second directive.
pub fn validate_inputs(control: &str, enroll_target: &str, pin: &str, web: &str) -> Result<()> {
    let hostport = |value: &str| {
        value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:,[]-".contains(&b))
    };
    if control.is_empty() || !hostport(control) || !hostport(enroll_target) {
        bail!("--control and --enroll-target take host:port addresses, comma separated");
    }
    if !web.is_empty() {
        if !(web.starts_with("http://") || web.starts_with("https://")) {
            bail!("--join is a http:// or https:// URL");
        }
        if !web
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:/[]-".contains(&b))
        {
            bail!("--join holds characters a control plane address does not");
        }
    }
    if pin.is_empty() {
        bail!("--pin is required: there is no way to skip verifying the cluster");
    }
    if !pin
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"+/=".contains(&b))
    {
        bail!("--pin is a base64 value");
    }
    Ok(())
}

/// A user, group or home that may be written into a unit.
pub fn validate_account(account: &Account) -> Result<()> {
    if account.platform == Platform::Mac {
        // The job names neither the user nor the group, and its paths are
        // escaped, so only what XML cannot hold is refused.
        if !account.home.starts_with('/') {
            bail!("HOME is not an absolute path");
        }
        return render::plist_text("the home directory", &account.home).map(drop);
    }
    let name_ok = |value: &str| {
        !value.is_empty()
            && value
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.$-".contains(&b))
    };
    if !name_ok(&account.user) {
        bail!(
            "user name {} holds characters this installer will not write into a unit",
            account.user
        );
    }
    if !name_ok(&account.group) {
        bail!(
            "group name {} holds characters this installer will not write into a unit",
            account.group
        );
    }
    if !account.home.starts_with('/') {
        bail!("HOME is not an absolute path");
    }
    if !render::unit_path_safe(&account.home) {
        bail!("HOME holds characters this installer will not write into a unit");
    }
    Ok(())
}

/// The token: the environment first, else a 0600 file. Never an argument.
/// (`--token-stdin` is read before this and handed in as the environment's.)
pub fn read_token(environment: Option<String>, file: Option<&Path>) -> Result<String> {
    if let Some(token) = environment
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
    {
        return Ok(token);
    }
    let Some(path) = file else {
        bail!("no join token: set {TOKEN_ENV}, pass --token-file, or --token-stdin (the token is never read from an argument)");
    };
    let metadata = std::fs::metadata(path)
        .with_context(|| format!("reading the token file {}", path.display()))?;
    if metadata.permissions().mode() & 0o077 != 0 {
        bail!(
            "the token file {} is readable by others; it must be mode 0600",
            path.display()
        );
    }
    Ok(std::fs::read_to_string(path)?.trim().to_string())
}

/// The first line of `reader`, trimmed, as a token.
pub fn read_token_line(reader: &mut impl std::io::BufRead) -> Result<String> {
    let mut line = String::new();
    reader.read_line(&mut line).context("reading the token")?;
    let token = line.trim().to_string();
    if token.is_empty() {
        bail!("no join token was given on stdin");
    }
    Ok(token)
}

static ECHO_SAVED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
static mut ECHO_ORIGINAL: std::mem::MaybeUninit<libc::termios> = std::mem::MaybeUninit::uninit();

extern "C" fn restore_echo_and_die(signal: libc::c_int) {
    // Only async-signal-safe calls: tcsetattr, signal, raise.
    if ECHO_SAVED.load(std::sync::atomic::Ordering::SeqCst) {
        // SAFETY: ECHO_ORIGINAL was written before ECHO_SAVED was set.
        unsafe {
            libc::tcsetattr(
                0,
                libc::TCSANOW,
                std::ptr::addr_of!(ECHO_ORIGINAL).cast::<libc::termios>(),
            );
        }
    }
    // SAFETY: restores the default action and re-raises, so the exit status is
    // the signal's own.
    unsafe {
        libc::signal(signal, libc::SIG_DFL);
        libc::raise(signal);
    }
}

/// Turns the terminal's echo off for as long as it lives. Dropped, it puts the
/// attributes back; a SIGINT or SIGTERM meanwhile does the same before the
/// process dies, so Ctrl-C never leaves a terminal that does not echo.
struct NoEcho {
    previous: Option<(libc::sighandler_t, libc::sighandler_t)>,
}

impl NoEcho {
    fn on() -> Self {
        // SAFETY: tcgetattr fills the zeroed struct, its result is checked, and
        // the statics are written before the handler can read them.
        unsafe {
            let mut current: libc::termios = std::mem::zeroed();
            if libc::tcgetattr(0, &mut current) != 0 {
                return Self { previous: None };
            }
            std::ptr::addr_of_mut!(ECHO_ORIGINAL)
                .cast::<libc::termios>()
                .write(current);
            ECHO_SAVED.store(true, std::sync::atomic::Ordering::SeqCst);
            let handler = restore_echo_and_die as extern "C" fn(libc::c_int) as libc::sighandler_t;
            let previous = (
                libc::signal(libc::SIGINT, handler),
                libc::signal(libc::SIGTERM, handler),
            );
            let mut quiet = current;
            quiet.c_lflag &= !libc::ECHO;
            libc::tcsetattr(0, libc::TCSANOW, &quiet);
            Self {
                previous: Some(previous),
            }
        }
    }
}

impl Drop for NoEcho {
    fn drop(&mut self) {
        if let Some((int, term)) = self.previous.take() {
            // SAFETY: puts back what `on` saved and the handlers it replaced.
            unsafe {
                libc::tcsetattr(
                    0,
                    libc::TCSANOW,
                    std::ptr::addr_of!(ECHO_ORIGINAL).cast::<libc::termios>(),
                );
                ECHO_SAVED.store(false, std::sync::atomic::Ordering::SeqCst);
                libc::signal(libc::SIGINT, int);
                libc::signal(libc::SIGTERM, term);
            }
        }
    }
}

/// The token from stdin: a prompt with echo off on a terminal (termios, no
/// shell), the first line otherwise.
pub fn prompt_token() -> Result<String> {
    let stdin = std::io::stdin();
    let tty = stdin.is_terminal();
    let guard = if tty {
        eprint!("Join token: ");
        let _ = std::io::Write::flush(&mut std::io::stderr());
        Some(NoEcho::on())
    } else {
        None
    };
    let read = read_token_line(&mut stdin.lock());
    drop(guard);
    if tty {
        eprintln!();
    }
    read
}

/// `[helper] allow_unsigned_updates` of an existing config, carried into a
/// freshly rendered one: an explicit `false` survives a reinstall, a value
/// that is neither true nor false is a stop.
pub fn keep_helper_switch(existing: &str, rendered: &str, path: &str) -> Result<String> {
    let key = "allow_unsigned_updates";
    let line = existing
        .lines()
        .rfind(|line| line.trim_start().starts_with(key) && line.contains('='));
    let Some(line) = line else {
        return Ok(rendered.to_string());
    };
    let value = line
        .split_once('=')
        .map(|(_, value)| value.split('#').next().unwrap_or("").trim())
        .unwrap_or("");
    match value {
        "false" => Ok(rendered
            .lines()
            .map(|row| {
                let is_key = row.trim_start().starts_with(key) && row.contains('=');
                let is_true = row
                    .split_once('=')
                    .map(|(_, v)| v.split('#').next().unwrap_or("").trim() == "true")
                    .unwrap_or(false);
                if is_key && is_true {
                    let prefix = row.split_once('=').map(|(p, _)| p).unwrap_or("");
                    format!("{prefix}= false")
                } else {
                    row.to_string()
                }
            })
            .collect::<Vec<_>>()
            .join("\n")
            + if rendered.ends_with('\n') { "\n" } else { "" }),
        "true" => Ok(rendered.to_string()),
        _ => bail!(
            "{path} has an allow_unsigned_updates line that is neither true nor false: fix it, then run this again"
        ),
    }
}

/// The text of `BUNDLE.json` fields the installer reads.
#[derive(Debug, Default)]
pub struct BundleInfo {
    pub version: String,
    pub helper_sha256: String,
    pub helper_version: String,
}

pub fn read_bundle_info(unpacked: &Path) -> Result<BundleInfo> {
    let raw = std::fs::read_to_string(unpacked.join("BUNDLE.json"))
        .context("the agent bundle is missing BUNDLE.json")?;
    parse_bundle_info(&raw)
}

pub fn parse_bundle_info(raw: &str) -> Result<BundleInfo> {
    let value: serde_json::Value = serde_json::from_str(raw).context("BUNDLE.json")?;
    let field = |name: &str| value[name].as_str().unwrap_or("").to_string();
    let info = BundleInfo {
        version: field("version"),
        helper_sha256: field("helper_sha256"),
        helper_version: field("helper_version"),
    };
    let safe = |text: &str| {
        text.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._+-".contains(&b))
    };
    if info.version.is_empty() || !safe(&info.version) {
        bail!("the agent bundle names no usable version");
    }
    Ok(info)
}

/// Unpack a bundle (`.tar.gz`) under `destination`, refusing any member that
/// would land outside it.
pub fn extract_bundle(data: &[u8], destination: &Path) -> Result<()> {
    std::fs::create_dir_all(destination)?;
    let mut archive = tar::Archive::new(flate2::read::GzDecoder::new(data));
    archive.set_preserve_permissions(true);
    for entry in archive
        .entries()
        .context("the agent bundle did not unpack")?
    {
        let mut entry = entry.context("the agent bundle did not unpack")?;
        let name = entry.path()?.display().to_string();
        if !entry.unpack_in(destination)? {
            bail!("refusing path traversal in bundle: {name}");
        }
    }
    Ok(())
}

// ── The fetch ───────────────────────────────────────────────────────────────

/// Download the bundle for `target` from the control plane's web port, waiting
/// out a busy control plane's `429 Retry-After` up to three times.
pub async fn fetch_bundle(web: &str, target: &str) -> Result<Vec<u8>> {
    let client = reqwest::Client::builder()
        .use_preconfigured_tls(crate::executor::outbound::tls_config())
        .timeout(Duration::from_secs(300))
        .user_agent("spark-pulse-agent")
        .build()?;
    let url = format!(
        "{}/agent/bundle?platform={target}",
        web.trim_end_matches('/')
    );
    let mut tries = 0;
    loop {
        let response = client
            .get(&url)
            .send()
            .await
            .with_context(|| format!("could not download the agent bundle from {web}"))?;
        let status = response.status();
        if status.is_success() {
            return Ok(response.bytes().await?.to_vec());
        }
        if status.as_u16() == 429 {
            tries += 1;
            if tries > 3 {
                bail!("the control plane is rationing bundle downloads; try again in a minute");
            }
            let wait = response
                .headers()
                .get("retry-after")
                .and_then(|value| value.to_str().ok())
                .and_then(|value| value.trim().parse::<u64>().ok())
                .unwrap_or(5)
                .min(60);
            tokio::time::sleep(Duration::from_secs(wait)).await;
            continue;
        }
        bail!(
            "could not download the agent bundle from {web} (HTTP {})",
            status.as_u16()
        );
    }
}

/// Where the identity on disk stands, asked of the control plane: one of
/// `accepted`, `awaiting`, `unknown`, `denied`, `expired`, `unreachable` or
/// `none`, with the reason when there is one.
pub async fn check_standing(control: &str, directory: &Path) -> Result<(String, String)> {
    let Some(held) = identity::AgentIdentity::load(directory)? else {
        return Ok(("none".into(), String::new()));
    };
    let mut targets = crate::endpoints::parse_list(control);
    for known in &held.meta.control_endpoints {
        if !targets.contains(known) {
            targets.push(known.clone());
        }
    }
    let executor = Arc::new(
        executor::Executor::connect()
            .await
            .with_epoch_dir(directory)?,
    );
    let agent = session::Agent::new(held, control.to_string(), executor);
    let standing = agent.standing(&targets).await;
    let reason = match &standing {
        session::Standing::Denied(reason)
        | session::Standing::Expired(reason)
        | session::Standing::Unreachable(reason) => reason.clone(),
        _ => String::new(),
    };
    Ok((standing.word().to_string(), reason))
}

// ── Install ─────────────────────────────────────────────────────────────────

/// A boxed future, so the control plane can be replaced in a test.
pub type Fut<'a, T> = std::pin::Pin<Box<dyn std::future::Future<Output = Result<T>> + 'a>>;

/// What the installer asks of the control plane: where the held identity
/// stands, and to enrol. The real one speaks gRPC; a test says what it likes.
pub trait Control {
    fn standing<'a>(&'a self, control: &'a str, directory: &'a Path) -> Fut<'a, (String, String)>;
    fn enrol<'a>(
        &'a self,
        args: &'a InstallArgs,
        token: &'a str,
        directory: &'a Path,
    ) -> Fut<'a, String>;
}

pub struct RealControl;

impl Control for RealControl {
    fn standing<'a>(&'a self, control: &'a str, directory: &'a Path) -> Fut<'a, (String, String)> {
        Box::pin(check_standing(control, directory))
    }
    fn enrol<'a>(
        &'a self,
        args: &'a InstallArgs,
        token: &'a str,
        directory: &'a Path,
    ) -> Fut<'a, String> {
        Box::pin(enrol(args, token, directory))
    }
}

/// What `install` was handed, resolved: the pieces a test can build directly.
pub struct Checked {
    pub control: String,
    pub web: String,
    pub expected: String,
    pub target: String,
}

/// Every argument, the account, the pin and the hash, checked with nothing
/// touched: the token is asked for only after this passes.
pub fn validate_install(args: &InstallArgs, account: &Account) -> Result<Checked> {
    if args.token.is_some() {
        bail!("the token is read from {TOKEN_ENV}, never from an argument (an argument is visible in ps)");
    }
    if account.uid == 0 {
        bail!("run this as the user the agent should run as, not as root (sudo -u <user> ...)");
    }
    validate_account(account)?;
    if args.helper && !helper_home_safe(&account.home) {
        bail!(
            "--helper writes the home directory into the helper's units, which cannot hold whitespace, ':', '%', '$' or quotes: {}",
            account.home
        );
    }
    for kind in &args.sudoers {
        if render::dropin_file(kind).is_none() {
            bail!("no sudoers drop-in named {kind:?}; one of nmcli, memory, tuning");
        }
    }
    if account.platform == Platform::Mac && args.sudoers_only {
        bail!("a Mac's agent needs no sudoers drop-ins; there is nothing to write");
    }
    let joining = args.join.is_some();
    // Enrolling is what --join does, and what an SSH install asks for by naming
    // the enrolment listener without a join: it lays out the binary it was
    // uploaded as and enrols, with no bundle to fetch.
    let enrolling = joining || !args.enroll_target.is_empty();
    if args.helper && !joining {
        bail!("--helper installs from the bundle a --join fetches");
    }
    if args.sudo_password_stdin && args.token_stdin {
        bail!("--sudo-password-stdin and --token-stdin cannot both read stdin");
    }
    if !args.name.is_empty() && args.name.contains(['\r', '\n', '\0']) {
        bail!("--name may not contain a newline or a null byte");
    }
    if args.sudoers_only && (args.sudoers.is_empty() || args.helper || args.join.is_some()) {
        bail!("--sudoers-only writes the drop-ins named by --sudoers and nothing else");
    }
    if (args.boot || args.boot_only) && account.platform != Platform::Mac {
        bail!(
            "--boot and --boot-only are for a Mac; on Linux the agent starts at boot by lingering"
        );
    }
    if args.boot_only && (args.helper || args.sudoers_only || args.join.is_some()) {
        bail!("--boot-only makes the installed agent start at boot and nothing else");
    }
    let control = match (&args.control, args.sudoers_only || args.boot_only) {
        (Some(control), _) => control.clone(),
        (None, true) => String::new(),
        (None, false) => bail!("--control is required"),
    };
    let web = args.join.clone().unwrap_or_default();
    let mut expected = String::new();
    let mut target = "";
    if enrolling {
        validate_inputs(&control, &args.enroll_target, &args.pin, &web)?;
        if args.enroll_target.is_empty() {
            bail!("--enroll-target is required with --join");
        }
    }
    if joining {
        if web.is_empty() {
            bail!("--join is a http:// or https:// URL");
        }
        if args.bundle_sha256.is_empty() {
            bail!("--bundle-sha256 is required: the bundle is trusted only by its hash");
        }
        target = target_for(account.platform, std::env::consts::ARCH)
            .ok_or_else(|| anyhow!("no agent is shipped for {}", std::env::consts::ARCH))?;
        expected = expected_hash(&args.bundle_sha256, target)?;
    } else if !enrolling
        && control
            .bytes()
            .any(|b| !(b.is_ascii_alphanumeric() || b"._:,[]-".contains(&b)))
    {
        bail!("--control takes host:port addresses, comma separated");
    }
    Ok(Checked {
        control,
        web,
        expected,
        target: target.to_string(),
    })
}

pub struct Install<'a> {
    pub args: &'a InstallArgs,
    pub account: Account,
    pub runner: &'a dyn Runner,
    /// The agent binary to lay out when there is no bundle (no `--join`).
    pub own_binary: PathBuf,
    pub token: Option<String>,
    /// The sudo password, when the node's sudo asks for one.
    pub sudo_password: Option<String>,
    pub control: &'a dyn Control,
}

/// Run the install and return its report. Never prints the report itself.
pub async fn install(request: Install<'_>) -> Report {
    let args = request.args;
    let mut doer = Doer {
        dry_run: args.dry_run,
        json: args.json,
        runner: request.runner,
        steps: Vec::new(),
        warnings: Vec::new(),
        sudo_password: request.sudo_password.clone(),
        is_root: false,
    };
    let mut node_id = None;
    let outcome = install_steps(&request, &mut doer, &mut node_id).await;
    let identity_refused =
        matches!(&outcome, Err(error) if error.downcast_ref::<IdentityRefused>().is_some());
    Report {
        ok: outcome.is_ok(),
        dry_run: args.dry_run,
        node_id,
        error: outcome.err().map(|error| format!("{error:#}")),
        steps: doer.steps,
        warnings: doer.warnings,
        identity_refused,
        ..Default::default()
    }
}

async fn install_steps(
    request: &Install<'_>,
    doer: &mut Doer<'_>,
    node_id: &mut Option<String>,
) -> Result<()> {
    let args = request.args;
    let account = &request.account;
    let checked = validate_install(args, account)?;
    let layout = UserLayout::on(account.platform, &account.home);
    let joining = args.join.is_some();
    let enrolling = joining || !args.enroll_target.is_empty();
    let Checked {
        control,
        web,
        expected,
        target,
    } = checked;
    let target = target.as_str();
    // The token is checked before anything is fetched, never after.
    let token = if enrolling && !args.dry_run {
        Some(read_token(
            request.token.clone(),
            args.token_file.as_deref(),
        )?)
    } else {
        None
    };

    if args.boot_only {
        if request.runner.presence(Path::new(&layout.unit_path())) == Presence::Absent {
            bail!(
                "no agent is installed for {}; there is nothing to start at boot",
                account.user
            );
        }
        if !args.dry_run {
            check_sudo(request.runner, doer.sudo_password.as_deref())
                .map_err(|why| anyhow!("starting at boot needs sudo ({why})"))?;
            // The daemon runs the installed agent, which may be older than this
            // one and not know the command: it would fail at every boot.
            let known = [&layout.launcher(), "load-job", "--help"].map(str::to_string);
            if !request.runner.run(&known)?.ok() {
                bail!("the installed agent is too old to be started at boot; update it first");
            }
        }
        return place_boot_job(doer, &Work::create(args.dry_run)?, &layout, account);
    }

    // --sudoers and --helper write under /etc through sudo: find out it works
    // before the token is spent, not after.
    let mut sudoers = args.sudoers.clone();
    let mut helper = args.helper;
    if account.platform == Platform::Mac && !sudoers.is_empty() {
        // One command is printed for every node, so a Mac may be handed flags
        // that mean something on Linux only.
        doer.say("the sudoers drop-ins are for Linux nodes; not installing them on this Mac");
        sudoers.clear();
    }
    if (!sudoers.is_empty() || helper) && !args.dry_run {
        if let Err(why) = check_sudo(request.runner, doer.sudo_password.as_deref()) {
            if helper && account.platform == Platform::Mac {
                // Sudo asks for a password on most Macs, and a Mac serves models
                // without the helper: it joins, and says what it did not do.
                doer.warn(
                    "helper",
                    &format!("the helper needs sudo ({why}); joining without it"),
                );
                helper = false;
            } else if helper {
                bail!(
                    "--helper needs sudo ({why}); drop the flag or fix sudo (nothing was enrolled)"
                );
            }
            if !sudoers.is_empty() {
                doer.warn(
                "sudoers",
                &format!(
                    "{why}; skipping the sudoers drop-ins (the doctor's repairs will not work until they are installed)"
                ),
            );
                sudoers.clear();
            }
        }
    }

    if args.sudoers_only && sudoers.is_empty() {
        bail!("the sudoers drop-ins were not written: sudo cannot be used here");
    }
    let work = Work::create(args.dry_run)?;
    if args.sudoers_only {
        place_dropins(doer, &work, &sudoers, account, true)?;
        return Ok(());
    }
    let unpacked = work.path.join("unpacked");
    let mut bundle: Option<Vec<u8>> = None;
    let mut info = BundleInfo::default();
    let identity_dir = PathBuf::from(layout.identity_dir());

    if joining {
        doer.say(&format!("fetching the {target} agent bundle"));
        doer.record("fetch", &format!("{web}/agent/bundle?platform={target}"));
        if !args.dry_run {
            let data = fetch_bundle(&web, target).await?;
            let actual = hex(&Sha256::digest(&data));
            if actual != expected {
                bail!(
                    "the agent bundle does not match the hash in your command (got {actual}); nothing was unpacked or run"
                );
            }
            extract_bundle(&data, &unpacked)?;
            if !unpacked.join("bin/spark-pulse-agent").is_file() {
                bail!("the agent bundle is missing bin/spark-pulse-agent");
            }
            info = read_bundle_info(&unpacked)?;
            if helper {
                // The bundle half of the helper install, read-only, while the
                // token is still unspent: a bundle with no helper, a digest
                // that does not match, or no units fails here and enrols
                // nothing.
                match check_helper_bundle(&data, account) {
                    // A release may have been built without the Mac's helper.
                    Err(why) if account.platform == Platform::Mac => {
                        doer.warn("helper", &format!("joining without the helper: {why:#}"));
                        helper = false;
                    }
                    checked => checked.map_err(|why| {
                        anyhow!("--helper: {why:#}; nothing was enrolled and the token is unspent")
                    })?,
                }
            }
            bundle = Some(data);
        }
        // The drop-ins are staged, checked and installed *now*, before the token
        // is spent. What follows the enrolment is the user's own, and the helper.
        place_dropins(doer, &work, &sudoers, account, false)?;
        if helper {
            doer.record(
                "helper",
                "the privileged helper (the agent's install-helper, after enrolment)",
            );
        }
        // Enrol before anything is installed or started.
        *node_id = settle_identity(
            doer,
            args,
            &control,
            token.as_deref().unwrap_or(""),
            &identity_dir,
            request.control,
        )
        .await?;
    } else {
        place_dropins(doer, &work, &sudoers, account, false)?;
        // Enrol before anything is installed or started, and after every
        // privileged step: the token is spent last.
        if enrolling {
            *node_id = settle_identity(
                doer,
                args,
                &control,
                token.as_deref().unwrap_or(""),
                &identity_dir,
                request.control,
            )
            .await?;
        }
    }

    // The release, laid out as the SSH installer lays it out and made current.
    let root = PathBuf::from(layout.install_root());
    let mut release = if joining {
        format!("{}-{}", info.version, &expected[..12])
    } else {
        let own = std::fs::read(&request.own_binary)
            .with_context(|| format!("reading {}", request.own_binary.display()))?;
        format!(
            "{}-{}",
            crate::facts::AGENT_VERSION,
            &hex(&Sha256::digest(&own))[..12]
        )
    };
    let release_dir = root.join(&release);
    let mut fresh_release: Option<PathBuf> = None;
    doer.mkdir(&PathBuf::from(layout.unit_dir()), 0o755, false)?;
    if let Some(logs) = layout.log_dir() {
        doer.mkdir(&PathBuf::from(logs), 0o755, false)?;
    }
    match &bundle {
        Some(data) => {
            doer.mkdir(&root, 0o755, false)?;
            doer.record("extract", &release_dir.display().to_string());
            let placed = place_release(data, &unpacked, &root, &release)?;
            if !placed.fresh {
                doer.say("this release is already in place; not unpacking it again");
            } else {
                fresh_release = Some(root.join(&placed.name));
            }
            release = placed.name;
        }
        None if !args.dry_run => {
            doer.mkdir(&release_dir, 0o755, true)?;
            let bin = release_dir.join("bin");
            doer.mkdir(&bin, 0o755, true)?;
            let own = std::fs::read(&request.own_binary)?;
            doer.write(&bin.join("spark-pulse-agent"), &own, 0o755)?;
        }
        None => {
            doer.mkdir(&release_dir, 0o755, true)?;
            doer.record("extract", &release_dir.display().to_string());
        }
    }
    let placed_and_pointed = (|| -> Result<()> {
        doer.symlink(&root.join("current"), &release)?;
        let unit = render::service(&layout, &control, &args.name)?;
        doer.write(Path::new(&layout.unit_path()), unit.as_bytes(), 0o644)
    })();
    if let Err(error) = placed_and_pointed {
        // `current` moves in one rename, so it still names the old release;
        // the directory this run put down is taken away again.
        if let Some(fresh) = fresh_release {
            let _ = std::fs::remove_dir_all(fresh);
        }
        return Err(error);
    }

    if let (true, Some(data)) = (helper && !args.dry_run, &bundle) {
        // Whatever sudo cached when the token was spent may be gone: ask again
        // immediately before the last privileged step.
        if let Err(why) = check_sudo(request.runner, doer.sudo_password.as_deref()) {
            bail!(
                "the helper's install needs sudo ({why}); this node is enrolled, so run the same command again"
            );
        }
        // The bundle goes where only this user can write and root reads it
        // once, held to the digest the command pinned.
        let file = work.path.join("bundle.tar.gz");
        std::fs::write(&file, data)?;
        run_helper(doer, &request.own_binary, &file, &expected, account)?;
    }

    match account.platform {
        Platform::Linux => start_unit(doer, account)?,
        Platform::Mac => {
            start_job(doer, account, &layout)?;
            if args.boot {
                // The agent is up already: what is lost is only the next boot.
                let placed = if args.dry_run {
                    Ok(())
                } else {
                    check_sudo(request.runner, doer.sudo_password.as_deref())
                        .map_err(|why| anyhow!(why))
                }
                .and_then(|()| place_boot_job(doer, &work, &layout, account));
                if let Err(why) = placed {
                    doer.warn(
                        "boot",
                        &format!(
                            "{why:#}; the agent starts only once {} logs in",
                            account.user
                        ),
                    );
                }
            }
        }
    }
    let service = account.platform.service_name();
    if let Some(id) = node_id.as_deref() {
        doer.say(&format!("enrolled as {id} and started {service}"));
        doer.say("the node connects once admitted (immediately if the command was preapproved)");
    } else {
        doer.say(&format!("installed and started {service}"));
    }
    Ok(())
}

/// Whether `release_dir` already holds exactly the bundle unpacked at
/// `unpacked`: the same manifest and the same agent bytes.
fn same_release(unpacked: &Path, release_dir: &Path) -> bool {
    let same = |relative: &str| match (
        std::fs::read(unpacked.join(relative)),
        std::fs::read(release_dir.join(relative)),
    ) {
        (Ok(new), Ok(held)) => new == held,
        _ => false,
    };
    same("BUNDLE.json") && same("bin/spark-pulse-agent")
}

/// Where a bundle was put: under which name, and whether this run put it down.
#[derive(Debug)]
pub struct Placed {
    pub name: String,
    pub fresh: bool,
}

/// Every directory under `path` (itself included) to 0755, whatever the umask
/// and whatever the archive's own modes said.
pub fn open_directories(path: &Path) -> Result<()> {
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755))?;
    for entry in std::fs::read_dir(path)? {
        let entry = entry?;
        if entry.file_type()?.is_dir() {
            open_directories(&entry.path())?;
        }
    }
    Ok(())
}

/// Put the bundle under `<root>`. A release that is already there with the same
/// content is left alone, so the same join again never writes into an agent
/// that is running (ETXTBSY). The live directory is **never moved**: the bundle
/// is unpacked beside it and renamed to its name, or, when that name is held by
/// something different, to a fresh one (`<release>.r<pid>`); the caller repoints
/// `current` at the name returned and removes it again if that fails.
pub fn place_release(data: &[u8], unpacked: &Path, root: &Path, release: &str) -> Result<Placed> {
    let release_dir = root.join(release);
    if same_release(unpacked, &release_dir) {
        return Ok(Placed {
            name: release.to_string(),
            fresh: false,
        });
    }
    let pid = std::process::id();
    let staging = root.join(format!(".{release}.{pid}.new"));
    let _ = std::fs::remove_dir_all(&staging);
    let name = if release_dir.exists() {
        format!("{release}.r{pid}")
    } else {
        release.to_string()
    };
    let result = (|| -> Result<()> {
        extract_bundle(data, &staging)?;
        open_directories(&staging)?;
        let target = root.join(&name);
        let _ = std::fs::remove_dir_all(&target);
        std::fs::rename(&staging, &target)?;
        Ok(())
    })();
    if let Err(error) = result {
        let _ = std::fs::remove_dir_all(&staging);
        return Err(error);
    }
    Ok(Placed { name, fresh: true })
}

/// `sudo -n true`, falling back to one `sudo -v` when there is a terminal.
pub(crate) fn check_sudo(
    runner: &dyn Runner,
    password: Option<&str>,
) -> std::result::Result<(), String> {
    let probe = match password {
        Some(password) => {
            let mut command = sudo_prefix(true);
            command.push("true".to_string());
            runner.run_with_input(&command, &format!("{password}\n"))
        }
        None => runner.run(&argv(&["sudo", "-n", "true"])),
    };
    match probe {
        Ok(outcome) if outcome.ok() => return Ok(()),
        Err(_) => return Err("sudo is not installed".into()),
        // A password was given and sudo still said no: it is the password (or
        // the account's sudo rights), not a missing terminal.
        // sudo says which; with `-p ''` its stderr never holds the password.
        Ok(outcome) if password.is_some() => {
            let said = outcome
                .stderr
                .lines()
                .map(str::trim)
                .find(|line| !line.is_empty())
                .unwrap_or_default();
            return Err(match said {
                "" => "sudo refused with the password given on stdin".into(),
                said => format!("sudo refused with the password given on stdin: {said}"),
            });
        }
        Ok(_) => {}
    }
    if std::io::stdin().is_terminal() && runner.interactive(&argv(&["sudo", "-v"])).unwrap_or(false)
    {
        return Ok(());
    }
    Err("sudo needs a password and there is no terminal to ask on".into())
}

/// A scratch directory (0700) removed when dropped. Nothing is made in a dry run.
struct Work {
    path: PathBuf,
    made: bool,
}

impl Work {
    fn create(dry_run: bool) -> Result<Self> {
        Self::create_in(&std::env::temp_dir(), dry_run)
    }

    fn create_in(base: &Path, dry_run: bool) -> Result<Self> {
        // The process id and a clock say who made it; the counter says which
        // of this process's installs. The clock alone is not enough: some
        // clocks tick in microseconds, and two installs in one process (the
        // tests run many at once) then asked for the same name and the loser
        // failed with "File exists".
        static MADE: AtomicU64 = AtomicU64::new(0);
        let path = base.join(format!(
            "spark-pulse-install.{}.{}.{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0),
            MADE.fetch_add(1, Ordering::Relaxed)
        ));
        if !dry_run {
            std::fs::DirBuilder::new().mode(0o700).create(&path)?;
        }
        Ok(Self {
            path,
            made: !dry_run,
        })
    }
}

impl Drop for Work {
    fn drop(&mut self) {
        if self.made {
            let _ = std::fs::remove_dir_all(&self.path);
        }
    }
}

/// Render one sudoers drop-in, stage it 0600 and check it with `visudo -cf`.
/// Run for every drop-in before the token is spent, so one that does not parse
/// costs nothing.
fn stage_dropin(doer: &mut Doer<'_>, work: &Work, kind: &str, user: &str) -> Result<()> {
    // The sudo is asked the way the doctor asks it (`render::detect_sudo`), through
    // the runner, so what is written is what the doctor will expect.
    let support = if kind != "nmcli" {
        render::SudoSupport::Regex
    } else {
        render::detect_sudo(&|program, args| {
            let mut argv = vec![program.to_string()];
            argv.extend(args.iter().map(|a| a.to_string()));
            doer.runner
                .run(&argv)
                .ok()
                .filter(|out| out.ok())
                .map(|out| out.stdout)
        })
    };
    let text = render::sudoers_for(kind, user, support)?;
    let staged = work.path.join(format!("sudoers-{kind}"));
    if doer.dry_run {
        doer.record("write", &staged.display().to_string()).sha256 =
            Some(hex(&Sha256::digest(&text)));
    } else {
        std::fs::write(&staged, &text)?;
        std::fs::set_permissions(&staged, std::fs::Permissions::from_mode(0o600))?;
    }
    let staged_text = staged.display().to_string();
    let check = doer.privileged(&["visudo", "-cf", &staged_text]);
    let checked = doer.run(check)?;
    if !checked.ok() {
        bail!(
            "the {kind} sudoers drop-in did not parse ({}); nothing was installed",
            checked.stderr.trim()
        );
    }
    Ok(())
}

/// Stage, check and install each drop-in, then record which are now there in
/// the agent's own state: `/etc/sudoers.d` is root's, so the removal that comes
/// later can only know what was written from this.
fn place_dropins(
    doer: &mut Doer<'_>,
    work: &Work,
    kinds: &[String],
    account: &Account,
    strict: bool,
) -> Result<()> {
    let mut written: Vec<String> = Vec::new();
    let mut failures: Vec<(String, String)> = Vec::new();
    // Drop-ins this machine cannot take (its sudo cannot read the rule): said
    // once, and never a failure, strict or not.
    let mut not_written: Vec<(String, String)> = Vec::new();
    for kind in kinds {
        let placed = stage_dropin(doer, work, kind, &account.user)
            .and_then(|()| install_dropin(doer, work, kind));
        match placed {
            Ok(()) => written.push(kind.clone()),
            Err(error) if error.downcast_ref::<render::NotWritable>().is_some() => {
                not_written.push((kind.clone(), format!("{error:#}")))
            }
            Err(error) => failures.push((kind.clone(), format!("{error:#}"))),
        }
    }
    if !written.is_empty() {
        let layout = UserLayout::new(&account.home);
        let state = PathBuf::from(layout.dropins_state_path());
        let mut held = read_dropins_state(&state);
        for kind in &written {
            if !held.contains(kind) {
                held.push(kind.clone());
            }
        }
        if let Some(parent) = state.parent() {
            doer.mkdir(parent, 0o700, false)?;
        }
        doer.write(&state, format!("{}\n", held.join("\n")).as_bytes(), 0o600)?;
    }
    // A drop-in that would not install costs the operator that drop-in, not the
    // agent: the install goes on, and says so. The doctor's repair, whose whole
    // job is the drop-ins, fails instead.
    if strict && !failures.is_empty() {
        let texts: Vec<&str> = failures.iter().map(|(_, text)| text.as_str()).collect();
        bail!("{}", texts.join("; "));
    }
    for (kind, why) in not_written {
        doer.warn_dropin_unsupported(&kind, &why);
    }
    for (kind, failure) in failures {
        doer.warn_dropin(
            &kind,
            &format!("{failure}; carrying on without that sudoers drop-in"),
        );
    }
    Ok(())
}

/// The drop-in kinds the agent recorded as written; empty when it recorded none.
fn read_dropins_state(path: &Path) -> Vec<String> {
    std::fs::read_to_string(path)
        .map(|text| {
            text.lines()
                .map(str::trim)
                .filter(|line| render::dropin_file(line).is_some())
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

/// Put a drop-in in place. The bytes are copied to a root-owned temporary name
/// beside the real one (a name sudo ignores: it has a dot), checked there with
/// `visudo -cf` (the file the operator's account could still write is not what
/// is checked), and only then moved into place.
fn install_dropin(doer: &mut Doer<'_>, work: &Work, kind: &str) -> Result<()> {
    let file = render::dropin_file(kind).ok_or_else(|| anyhow!("no drop-in {kind}"))?;
    let staged = work.path.join(format!("sudoers-{kind}"));
    let destination = format!("{SUDOERS_DIR}/{file}");
    let temporary = format!("{SUDOERS_DIR}/.{file}.new");
    let staged_text = staged.display().to_string();
    let place = doer.privileged(&[
        "install",
        "-m",
        "0440",
        "-o",
        "root",
        "-g",
        "root",
        &staged_text,
        &temporary,
    ]);
    doer.run_ok(place, &format!("could not install {destination}"))?;
    let check = doer.privileged(&["visudo", "-cf", &temporary]);
    let checked = doer.run(check)?;
    if !checked.ok() {
        let _ = doer.run(doer.privileged(&["rm", "-f", &temporary]));
        bail!(
            "the {kind} sudoers drop-in did not parse where it was installed ({}); it was removed",
            checked.stderr.trim()
        );
    }
    doer.run_ok(
        doer.privileged(&["mv", "-T", &temporary, &destination]),
        &format!("could not move {destination} into place"),
    )?;
    doer.say(&format!("installed {destination}"));
    Ok(())
}

/// Decide what to do about an identity the node already holds, then enrol.
/// Returns the node id; `None` in a dry run.
async fn settle_identity(
    doer: &mut Doer<'_>,
    args: &InstallArgs,
    control: &str,
    token: &str,
    directory: &Path,
    ctl: &dyn Control,
) -> Result<Option<String>> {
    if args.dry_run {
        doer.record(
            "enrol",
            &format!("{} (token from {TOKEN_ENV})", args.enroll_target),
        );
        return Ok(None);
    }
    let held = ["identity.json", "node.crt", "node.key", "ca.pem"]
        .iter()
        .all(|name| directory.join(name).is_file());
    let mut backup: Option<PathBuf> = None;
    if held {
        if let Some(existing) = identity::AgentIdentity::load(directory)? {
            let held_pin = &existing.meta.trust_bundle_pin;
            if !held_pin.is_empty() && held_pin != &args.pin {
                return Err(IdentityRefused(format!(
                    "this node is enrolled to another control plane; remove {} to join this one",
                    directory.display()
                ))
                .into());
            }
            let (standing, reason) = ctl.standing(control, directory).await?;
            match standing.as_str() {
                "accepted" | "awaiting" => {
                    doer.say(&format!(
                        "this node is already enrolled here ({standing}); finishing the install. The new token was not used and is still live until it expires: revoke it from Join a node if you do not need it."
                    ));
                    return Ok(Some(existing.meta.node_id.clone()));
                }
                "unknown" | "denied" | "expired" | "none" => {
                    let stamp = std::time::SystemTime::now()
                        .duration_since(std::time::UNIX_EPOCH)
                        .map(|d| d.as_secs())
                        .unwrap_or(0);
                    let moved = PathBuf::from(format!("{}.{stamp}.bak", directory.display()));
                    std::fs::rename(directory, &moved)
                        .context("could not move the old identity aside")?;
                    doer.say(&format!(
                        "the control plane no longer accepts this node's identity ({standing}); moved it to {} and enrolling again",
                        moved.display()
                    ));
                    backup = Some(moved);
                }
                other => {
                    return Err(IdentityRefused(format!(
                        "could not ask the control plane whether this node's identity is still good ({other} {}); run the same command again once it is reachable",
                        reason.replace('\n', " ")
                    ))
                    .into())
                }
            }
        }
    }
    let enrolled: Result<String> = async {
        doer.mkdir(directory, 0o700, true)?;
        doer.say(&format!("enrolling with {}", args.enroll_target));
        doer.record("enrol", &args.enroll_target);
        ctl.enrol(args, token, directory).await
    }
    .await;
    match enrolled {
        Ok(id) => Ok(Some(id)),
        Err(error) => {
            if let Some(moved) = backup {
                // Nothing is lost on a failure: the identity moved aside goes back,
                // whether the directory could not be made or the token was refused.
                let _ = std::fs::remove_dir_all(directory);
                if std::fs::rename(&moved, directory).is_ok() {
                    doer.say(&format!(
                        "restored the previous identity from {}",
                        moved.display()
                    ));
                }
            }
            Err(error.context("the agent could not enrol; nothing was started"))
        }
    }
}

async fn enrol(args: &InstallArgs, token: &str, directory: &Path) -> Result<String> {
    let pin = enroll::resolve_pin(&args.pin, token).map_err(|message| anyhow!(message))?;
    let Some(pin) = pin else {
        bail!("--pin is required to enrol");
    };
    let bundle = enroll::fetch_trust_bundle(&args.enroll_target, &pin).await?;
    let enrolled = enroll::enroll(enroll::Enrolment {
        target: &args.enroll_target,
        token,
        trust_bundle_pem: &bundle,
        trust_bundle_pin: &pin,
        directory,
        requested_name: "",
        docker_version: String::new(),
    })
    .await?;
    Ok(enrolled.meta.node_id.clone())
}

/// Lingering, the user's bus, then enable and restart the unit.
fn start_unit(doer: &mut Doer<'_>, account: &Account) -> Result<()> {
    let runtime = std::env::var("XDG_RUNTIME_DIR")
        .ok()
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| format!("/run/user/{}", account.uid));
    if !doer.dry_run {
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
    }
    let linger = doer.run(argv(&["loginctl", "enable-linger", &account.user]));
    if !doer.dry_run && !matches!(&linger, Ok(outcome) if outcome.ok()) {
        doer.warn(
            "linger",
            "could not enable lingering; the agent will stop when you log out",
        );
    }
    if !doer.dry_run {
        // Lingering starts the user's systemd instance; give its bus a moment.
        let limit: u64 = std::env::var("SPARK_PULSE_JOIN_BUS_WAIT")
            .ok()
            .and_then(|value| value.parse().ok())
            .unwrap_or(30);
        let bus = Path::new(&runtime).join("bus");
        let mut waited = 0;
        while !bus.exists() && waited < limit {
            std::thread::sleep(Duration::from_secs(1));
            waited += 1;
        }
        if !bus.exists() {
            bail!(
                "your user systemd session is not up yet ({}); this node is enrolled, so run the same command again to finish the install",
                bus.display()
            );
        }
    }
    doer.run_ok(
        argv(&["systemctl", "--user", "daemon-reload"]),
        "daemon-reload",
    )?;
    doer.run_ok(
        argv(&["systemctl", "--user", "enable", render::UNIT_NAME]),
        &format!("could not enable {}", render::UNIT_NAME),
    )?;
    doer.run_ok(
        argv(&["systemctl", "--user", "restart", render::UNIT_NAME]),
        &format!("could not start {}", render::UNIT_NAME),
    )?;
    Ok(())
}

/// The launchd domain of a user, there with or without anybody logged in.
fn launchd_domain(account: &Account) -> String {
    format!("user/{}", account.uid)
}

/// Load a Mac's job, which also starts it. A job that is already loaded is
/// taken out first: `bootstrap` refuses it, and `kickstart` alone would keep
/// the definition launchd read before.
fn start_job(doer: &mut Doer<'_>, account: &Account, layout: &UserLayout) -> Result<()> {
    let domain = launchd_domain(account);
    let job = format!("{domain}/{}", render::LAUNCHD_LABEL);
    // Not loaded is the state wanted, so a refusal here is not a failure.
    let _ = doer.run(argv(&["launchctl", "bootout", &job]));
    // An agent told to stop is given time to, and `bootstrap` fails until the
    // old job is gone.
    let mut attempt = 0;
    loop {
        let loaded = doer.run(argv(&[
            "launchctl",
            "bootstrap",
            &domain,
            &layout.unit_path(),
        ]))?;
        if loaded.ok() || doer.dry_run {
            return Ok(());
        }
        attempt += 1;
        if attempt >= BOOTSTRAP_ATTEMPTS {
            bail!(
                "could not start {}: {}",
                render::LAUNCHD_LABEL,
                loaded.stderr.trim()
            );
        }
        std::thread::sleep(BOOTSTRAP_PAUSE);
    }
}

/// Make launchd load the user's job at boot. The daemon is root's file but runs
/// as the user, and all it does is what a login would have done, so the agent
/// stays the user's one job whichever way it was started.
fn place_boot_job(
    doer: &mut Doer<'_>,
    work: &Work,
    layout: &UserLayout,
    account: &Account,
) -> Result<()> {
    let staged = work.path.join("boot.plist");
    let text = render::boot_plist(layout, &account.user)?;
    doer.write(&staged, text.as_bytes(), 0o644)?;
    let place = doer.privileged(&[
        "install",
        "-m",
        "0644",
        "-o",
        "root",
        "-g",
        "wheel",
        &staged.display().to_string(),
        render::BOOT_JOB,
    ]);
    doer.run_ok(place, &format!("could not write {}", render::BOOT_JOB))?;
    doer.say(&format!(
        "{} starts the agent at boot, with nobody logged in",
        render::BOOT_JOB
    ));
    Ok(())
}

/// `spark-pulse-agent load-job`: what the boot daemon runs, as the user.
/// Loaded already, by a login that came first, is the state wanted.
pub fn run_load_job() -> i32 {
    let loaded = Account::current().and_then(|account| {
        let layout = UserLayout::on(Platform::Mac, &account.home);
        load_job(&SystemRunner, &account, &layout)
    });
    match loaded {
        Ok(()) => 0,
        Err(error) => {
            eprintln!("spark-pulse-agent: {error:#}");
            1
        }
    }
}

fn load_job(runner: &dyn Runner, account: &Account, layout: &UserLayout) -> Result<()> {
    let domain = launchd_domain(account);
    let job = format!("{domain}/{}", render::LAUNCHD_LABEL);
    let mut said = String::new();
    for attempt in 0..BOOTSTRAP_ATTEMPTS {
        if attempt > 0 {
            std::thread::sleep(BOOTSTRAP_PAUSE);
        }
        if runner.run(&argv(&["launchctl", "print", &job]))?.ok() {
            return Ok(());
        }
        let loaded = runner.run(&argv(&[
            "launchctl",
            "bootstrap",
            &domain,
            &layout.unit_path(),
        ]))?;
        if loaded.ok() {
            return Ok(());
        }
        said = loaded.stderr.trim().to_string();
    }
    bail!("could not start {}: {said}", render::LAUNCHD_LABEL)
}

const BOOTSTRAP_ATTEMPTS: u32 = 35;
#[cfg(not(test))]
const BOOTSTRAP_PAUSE: Duration = Duration::from_secs(1);
#[cfg(test)]
const BOOTSTRAP_PAUSE: Duration = Duration::from_millis(1);

/// What `install-helper` would refuse about the bundle itself, without writing
/// anything: the helper present and matching the digest the manifest names, the
/// templates and units there, and the account one a unit can carry.
fn check_helper_bundle(data: &[u8], account: &Account) -> Result<()> {
    let parts = crate::helper_install::read_parts(data)?;
    // Only the plan's content depends on the gid; this is a read-only check.
    let gid = passwd_by_name(&account.user).map_or(account.uid, |(_, gid, _)| gid);
    crate::helper_install::plan(&parts, account, gid).map(|_| ())
}

/// The privileged helper, through the agent's own helper installer (#361): the
/// bundle this run fetched, held to the digest the command pinned, is handed to
/// `install-helper` under sudo, which reads it once and does everything as root.
fn run_helper(
    doer: &mut Doer<'_>,
    exe: &Path,
    bundle_file: &Path,
    digest: &str,
    account: &Account,
) -> Result<()> {
    let bundle = bundle_file.display().to_string();
    // Root runs a copy of the agent it owns, after checking the copy's digest:
    // the binary this user holds stays theirs to replace until it is executed.
    let crate::helper_install::RootCopy { outcome, left } =
        crate::helper_install::run_from_root_copy(
            account.platform,
            exe,
            &mut |parts| {
                let command = doer.privileged(parts);
                doer.run(command)
            },
            &|copy| {
                argv(&[
                    copy,
                    "install-helper",
                    "--json",
                    "--agent-user",
                    &account.user,
                    "--bundle",
                    &bundle,
                    "--bundle-sha256",
                    digest,
                ])
            },
        )?;
    if let Some(left) = left {
        doer.warn("helper", &left);
    }
    let report: crate::helper_install::HelperReport = serde_json::from_str(&outcome.stdout)
        .map_err(|_| {
            anyhow!(
                "the helper installer printed no report (exit {}): {}",
                outcome.code,
                outcome.stderr.trim()
            )
        })?;
    for notice in &report.notices {
        doer.say(notice);
    }
    match report.status.as_str() {
        "installed" | "unchanged" => {
            doer.say("installed the privileged helper");
            Ok(())
        }
        "skipped" => {
            doer.warn(
                "helper",
                &format!("the helper was not installed: {}", report.reason),
            );
            Ok(())
        }
        _ => bail!(
            "the helper was not installed: {}; this node is enrolled, so run the same command again",
            report.reason
        ),
    }
}

// ── Entry points ────────────────────────────────────────────────────────────

/// The sudo password, from the first line of stdin, when asked for. Never from
/// an argument or the environment.
fn read_sudo_password(asked: bool) -> Result<Option<String>> {
    if !asked {
        return Ok(None);
    }
    let mut line = String::new();
    std::io::stdin()
        .lock()
        .read_line(&mut line)
        .context("reading the sudo password")?;
    let password = line.trim_end_matches(['\r', '\n']).to_string();
    if password.is_empty() {
        bail!("no sudo password was given on stdin");
    }
    Ok(Some(password))
}

/// `spark-pulse-agent install`. Returns the process exit code.
pub async fn run_install(args: InstallArgs) -> i32 {
    let account = match Account::current() {
        Ok(account) => account,
        Err(error) => {
            eprintln!("spark-pulse-agent: {error:#}");
            return 1;
        }
    };
    let own_binary = std::env::current_exe().unwrap_or_default();
    // Arguments, account, pin and hash are checked before the token is asked for.
    if let Err(error) = validate_install(&args, &account) {
        if args.json {
            let report = Report {
                ok: false,
                dry_run: args.dry_run,
                node_id: None,
                error: Some(format!("{error:#}")),
                ..Default::default()
            };
            println!(
                "{}",
                serde_json::to_string_pretty(&report).unwrap_or_default()
            );
        } else {
            eprintln!("spark-pulse install: {error:#}");
        }
        return 1;
    }
    let mut token = std::env::var(TOKEN_ENV)
        .ok()
        .filter(|v| !v.trim().is_empty());
    if token.is_none() && args.token_file.is_none() && args.token_stdin && !args.dry_run {
        match prompt_token() {
            Ok(read) => token = Some(read),
            Err(error) => {
                eprintln!("spark-pulse-agent: {error:#}");
                return 1;
            }
        }
    }
    // The token is read once and leaves the environment: nothing the installer
    // starts afterwards inherits it.
    std::env::remove_var(TOKEN_ENV);
    let sudo_password = match read_sudo_password(args.sudo_password_stdin) {
        Ok(password) => password,
        Err(error) => {
            eprintln!("spark-pulse-agent: {error:#}");
            return 1;
        }
    };
    let runner = SystemRunner;
    let json = args.json;
    let report = install(Install {
        args: &args,
        account,
        runner: &runner,
        own_binary,
        token,
        sudo_password,
        control: &RealControl,
    })
    .await;
    if json {
        println!(
            "{}",
            serde_json::to_string_pretty(&report).unwrap_or_default()
        );
    } else if let Some(error) = &report.error {
        eprintln!("spark-pulse install: {error}");
    }
    if report.ok {
        0
    } else if report.identity_refused {
        2
    } else {
        1
    }
}

// ── Uninstall ───────────────────────────────────────────────────────────────

#[derive(Debug, Args)]
pub struct UninstallArgs {
    /// Also remove the node's identity: the node must enrol again to rejoin.
    /// Without it the identity is kept and installing again rejoins as the
    /// same node.
    #[arg(long)]
    pub remove_identity: bool,

    /// Read the sudo password from the first line of stdin (`sudo -S`).
    #[arg(long)]
    pub sudo_password_stdin: bool,

    /// Only what needs root: the sudoers drop-ins and a system unit an older
    /// control plane installed. The second pass after a first one found sudo
    /// wanted a password.
    #[arg(long)]
    pub privileged_only: bool,

    /// Report what would be removed and remove none of it.
    #[arg(long)]
    pub dry_run: bool,

    /// Print the report as JSON on stdout.
    #[arg(long)]
    pub json: bool,
}

/// What an uninstall found and did, beside the steps.
#[derive(Default)]
struct Findings {
    node_id: Option<String>,
    found: bool,
    removed_identity: bool,
    dropins: String,
    sudo_pending: bool,
}

/// The system-scope layout an older control plane wrote (a root unit).
const SYSTEM_UNIT: &str = "/etc/systemd/system/spark-pulse-agent.service";
const SYSTEM_ROOT: &str = "/opt/spark-pulse/agent";
const SYSTEM_IDENTITY: &str = "/var/lib/spark-pulse/agent";

impl Doer<'_> {
    /// Remove a file or a directory tree. Absent is not an error.
    fn remove(&mut self, path: &Path) -> Result<()> {
        self.record("remove", &path.display().to_string());
        if self.dry_run {
            return Ok(());
        }
        // A symlink (`current`) is unlinked, never followed.
        match std::fs::symlink_metadata(path) {
            Ok(meta) if meta.is_dir() => std::fs::remove_dir_all(path)
                .with_context(|| format!("removing {}", path.display())),
            Ok(_) => {
                std::fs::remove_file(path).with_context(|| format!("removing {}", path.display()))
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(error).with_context(|| format!("removing {}", path.display())),
        }
    }
}

/// Stop and remove the agent this user installed: the unit, the release tree,
/// the sudoers drop-ins, and, only when asked, the identity.
pub fn uninstall(
    args: &UninstallArgs,
    account: &Account,
    runner: &dyn Runner,
    sudo_password: Option<String>,
) -> Report {
    let mut doer = Doer {
        dry_run: args.dry_run,
        json: args.json,
        runner,
        steps: Vec::new(),
        warnings: Vec::new(),
        sudo_password,
        is_root: account.uid == 0,
    };
    let mut findings = Findings::default();
    let outcome = uninstall_steps(args, account, &mut doer, &mut findings);
    Report {
        ok: outcome.is_ok(),
        dry_run: args.dry_run,
        node_id: findings.node_id,
        error: outcome.err().map(|error| format!("{error:#}")),
        steps: doer.steps,
        warnings: doer.warnings,
        found: Some(findings.found),
        removed_identity: Some(findings.removed_identity),
        dropins: (!findings.dropins.is_empty()).then_some(findings.dropins),
        sudo_pending: Some(findings.sudo_pending),
        ..Default::default()
    }
}

fn uninstall_steps(
    args: &UninstallArgs,
    account: &Account,
    doer: &mut Doer<'_>,
    findings: &mut Findings,
) -> Result<()> {
    // A root login removes what root installed (a system unit an older control
    // plane wrote); it has no user-scope install of its own to look for.
    let is_root = account.uid == 0;
    if !is_root {
        validate_account(account)?;
    }
    let layout = UserLayout::on(account.platform, &account.home);
    let unit_path = PathBuf::from(layout.unit_path());
    let root = PathBuf::from(layout.install_root());
    let identity_dir = PathBuf::from(layout.identity_dir());
    let mac = account.platform == Platform::Mac;
    let system = !mac
        && (doer.runner.presence(Path::new(SYSTEM_UNIT)) == Presence::Present
            || doer.runner.presence(Path::new(SYSTEM_ROOT)) == Presence::Present);
    // One boot job for the Mac: another account's is not this one's to remove.
    let boot = mac
        && doer.runner.presence(Path::new(render::BOOT_JOB)) == Presence::Present
        && boot_job_is_for(Path::new(render::BOOT_JOB), &layout);
    let user_install = !is_root && (unit_path.exists() || root.exists());
    findings.found = user_install || system || boot;
    if !is_root {
        if let Ok(Some(held)) = identity::AgentIdentity::load(&identity_dir) {
            findings.node_id = Some(held.meta.node_id.clone());
        }
    }
    let identity_held = !is_root && identity_dir.exists();
    // A state record that names drop-ins is a reason to go on to the privileged
    // section even with no unit left: a unit removed by hand or by an earlier
    // run must not strand the NOPASSWD rules it was installed with.
    let state_path = PathBuf::from(layout.dropins_state_path());
    let recorded = read_dropins_state(&state_path);
    let owed = findings.found || !recorded.is_empty();

    if !args.privileged_only {
        if !owed && !(args.remove_identity && identity_held) {
            doer.say("no spark-pulse agent unit found on this node");
            return Ok(());
        }
        if user_install {
            if mac {
                let job = format!("{}/{}", launchd_domain(account), render::LAUNCHD_LABEL);
                // A job that is not loaded fails `bootout`: that is the state wanted.
                let _ = doer.run(argv(&["launchctl", "bootout", &job]));
                doer.remove(&unit_path)?;
                if let Some(logs) = layout.log_dir() {
                    doer.remove(Path::new(&logs))?;
                }
            } else {
                let runtime = std::env::var("XDG_RUNTIME_DIR")
                    .ok()
                    .filter(|value| !value.is_empty())
                    .unwrap_or_else(|| format!("/run/user/{}", account.uid));
                if !doer.dry_run {
                    std::env::set_var("XDG_RUNTIME_DIR", &runtime);
                }
                // A unit that is not loaded fails `disable`: that is the state wanted.
                let _ = doer.run(argv(&[
                    "systemctl",
                    "--user",
                    "disable",
                    "--now",
                    render::UNIT_NAME,
                ]));
                doer.remove(&unit_path)?;
                let _ = doer.run(argv(&["systemctl", "--user", "daemon-reload"]));
            }
            doer.remove(&root)?;
            doer.say(&format!(
                "removed {} and {}",
                root.display(),
                unit_path.display()
            ));
        }
        if args.remove_identity && identity_held {
            doer.remove(&identity_dir)?;
            findings.removed_identity = !doer.dry_run;
            doer.say(&format!(
                "wiped {}; this node must be enrolled again to rejoin",
                identity_dir.display()
            ));
        } else if identity_held {
            doer.say(&format!(
                "kept {}; installing again rejoins as the same node",
                identity_dir.display()
            ));
        }
    }
    if mac {
        // The one thing of the agent's own that root holds on a Mac.
        if boot {
            if let Err(why) = check_boot_removal(doer, is_root) {
                findings.sudo_pending = true;
                doer.warn(
                    "boot",
                    &format!("{why}; {} was left in place", render::BOOT_JOB),
                );
            }
        }
        return Ok(());
    }
    if !(owed || args.privileged_only) {
        return Ok(());
    }

    // What needs root lives where only root can look: the sudoers drop-ins and,
    // from an older control plane, a system unit. Whether the drop-ins exist is
    // the agent's own record (written when it installed them) or, where the
    // directory happens to be readable, what is there; `unknown` is neither, and
    // is tried only with a passwordless sudo, never asked about.
    let probed: Vec<(String, Presence)> = render::DROPINS
        .iter()
        .map(|(kind, file)| {
            let path = format!("{SUDOERS_DIR}/{file}");
            let presence = doer.runner.presence(Path::new(&path));
            let ours = recorded.iter().any(|r| r == kind) || presence == Presence::Present;
            (path, if ours { Presence::Present } else { presence })
        })
        .collect();
    // Only the drop-ins this agent recorded (or can see) are its to remove:
    // `unknown` removes none, and says so.
    let ours: Vec<String> = probed
        .iter()
        .filter(|(_, presence)| *presence == Presence::Present)
        .map(|(path, _)| path.clone())
        .collect();
    let unknown = probed.iter().any(|(_, p)| *p == Presence::Unknown);
    findings.dropins = if !ours.is_empty() {
        "present"
    } else if unknown {
        "unknown"
    } else {
        "absent"
    }
    .to_string();
    if ours.is_empty() && !system {
        if unknown {
            doer.say(
                "no sudoers drop-in is recorded for this agent; /etc/sudoers.d is left as it is",
            );
        }
        return Ok(());
    }

    if !doer.dry_run && !is_root {
        if let Err(why) = check_sudo(doer.runner, doer.sudo_password.as_deref()) {
            findings.sudo_pending = true;
            doer.warn(
                "sudoers",
                &format!(
                    "{why}; {}{} were left in place",
                    if ours.is_empty() {
                        String::new()
                    } else {
                        format!("the sudoers drop-ins under {SUDOERS_DIR}")
                    },
                    if system {
                        if ours.is_empty() {
                            "the system unit"
                        } else {
                            " and the system unit"
                        }
                    } else {
                        ""
                    }
                ),
            );
            return Ok(());
        }
    }
    if !ours.is_empty() {
        let mut command = doer.privileged(&["rm", "-f"]);
        command.extend(ours);
        match doer.run(command) {
            Ok(done) if done.ok() || doer.dry_run => {
                doer.say("removed the sudoers drop-ins");
                if !doer.dry_run {
                    let _ = std::fs::remove_file(&state_path);
                }
            }
            Ok(done) => doer.warn(
                "sudoers",
                &format!(
                    "could not remove the sudoers drop-ins: {}",
                    done.stderr.trim()
                ),
            ),
            Err(error) => doer.warn(
                "sudoers",
                &format!("could not remove the sudoers drop-ins: {error:#}"),
            ),
        }
    }
    if system {
        // One-time migration: the unit an older control plane installed as root.
        // Its node id is read first (the directory is root's, so through sudo
        // when this account cannot read it), because the control plane forgets
        // that node only if it is told which one went.
        if findings.node_id.is_none() {
            findings.node_id = system_node_id(doer);
        }
        let _ = doer.run(doer.privileged(&["systemctl", "disable", "--now", render::UNIT_NAME]));
        for path in [SYSTEM_UNIT, SYSTEM_ROOT] {
            doer.run_ok(
                doer.privileged(&["rm", "-rf", path]),
                &format!("could not remove {path}"),
            )?;
        }
        let _ = doer.run(doer.privileged(&["systemctl", "daemon-reload"]));
        doer.say(&format!("removed the system unit {SYSTEM_UNIT}"));
        if args.remove_identity
            && doer.runner.presence(Path::new(SYSTEM_IDENTITY)) != Presence::Absent
        {
            doer.run_ok(
                doer.privileged(&["rm", "-rf", SYSTEM_IDENTITY]),
                &format!("could not remove {SYSTEM_IDENTITY}"),
            )?;
            findings.removed_identity = !doer.dry_run;
            doer.say(&format!("wiped {SYSTEM_IDENTITY}"));
        }
    }
    Ok(())
}

/// Whether the boot job at `path` starts this layout's agent. One that cannot
/// be read is taken for this user's: launchd's files are readable by all.
fn boot_job_is_for(path: &Path, layout: &UserLayout) -> bool {
    match (
        std::fs::read_to_string(path),
        render::plist_text("a launcher path", &layout.launcher()),
    ) {
        (Ok(text), Ok(launcher)) => text.contains(&launcher),
        _ => true,
    }
}

fn check_boot_removal(doer: &mut Doer<'_>, is_root: bool) -> std::result::Result<(), String> {
    if !doer.dry_run && !is_root {
        check_sudo(doer.runner, doer.sudo_password.as_deref())?;
    }
    let remove = doer.privileged(&["rm", "-f", render::BOOT_JOB]);
    doer.run_ok(remove, "could not remove the boot job")
        .map_err(|error| format!("{error:#}"))?;
    doer.say(&format!("removed {}", render::BOOT_JOB));
    Ok(())
}

/// The node id a system-scope install holds, from its identity directory.
fn system_node_id(doer: &mut Doer<'_>) -> Option<String> {
    if let Ok(Some(held)) = identity::AgentIdentity::load(Path::new(SYSTEM_IDENTITY)) {
        return Some(held.meta.node_id.clone());
    }
    if doer.dry_run {
        return None;
    }
    let file = format!("{SYSTEM_IDENTITY}/identity.json");
    let read = doer.run(doer.privileged(&["cat", &file])).ok()?;
    if !read.ok() {
        return None;
    }
    serde_json::from_str::<serde_json::Value>(&read.stdout)
        .ok()?
        .get("node_id")?
        .as_str()
        .map(str::to_string)
}

/// `spark-pulse-agent uninstall`. Returns the process exit code.
pub fn run_uninstall(args: UninstallArgs) -> i32 {
    let account = match Account::current() {
        Ok(account) => account,
        Err(error) => {
            eprintln!("spark-pulse-agent: {error:#}");
            return 1;
        }
    };
    let sudo_password = match read_sudo_password(args.sudo_password_stdin) {
        Ok(password) => password,
        Err(error) => {
            eprintln!("spark-pulse-agent: {error:#}");
            return 1;
        }
    };
    let report = uninstall(&args, &account, &SystemRunner, sudo_password);
    if args.json {
        println!(
            "{}",
            serde_json::to_string_pretty(&report).unwrap_or_default()
        );
    } else if let Some(error) = &report.error {
        eprintln!("spark-pulse uninstall: {error}");
    }
    if report.ok {
        0
    } else {
        1
    }
}

/// The exit status of `render sudoers` for a drop-in the target's sudo cannot take.
pub const RENDER_NOT_WRITABLE: i32 = 3;

/// `spark-pulse-agent render`. Prints the expected text.
pub fn run_render(what: RenderWhat) -> i32 {
    let rendered = match what {
        RenderWhat::Sudoers {
            kind,
            user,
            sudo_version,
        } => match sudo_version {
            Some(line) => render::sudoers_for(&kind, &user, render::sudo_support(&line)),
            None => render::sudoers(&kind, &user),
        },
        RenderWhat::Unit {
            user,
            home,
            control,
            name,
        } => {
            let home = if home.is_empty() {
                format!("/home/{user}")
            } else {
                home
            };
            render::unit(&UserLayout::new(&home), &control, &name)
        }
    };
    match rendered {
        Ok(text) => {
            print!("{text}");
            0
        }
        Err(error) => {
            eprintln!("spark-pulse-agent: {error:#}");
            // A drop-in that machine's sudo cannot take is not a broken render:
            // its own status, so a caller can warn and write the others.
            if error.downcast_ref::<render::NotWritable>().is_some() {
                RENDER_NOT_WRITABLE
            } else {
                1
            }
        }
    }
}

#[cfg(test)]
#[allow(clippy::await_holding_lock)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    /// The tests that point XDG_RUNTIME_DIR at their own directory take turns.
    static ENV: Mutex<()> = Mutex::new(());

    /// Records every command; fails those a test names.
    struct Fake {
        calls: Mutex<Vec<String>>,
        failing: Vec<&'static str>,
        says: Mutex<Vec<(String, String)>>,
    }

    impl Fake {
        /// What a command containing `key` prints.
        fn saying(self, key: &str, output: &str) -> Self {
            self.says
                .lock()
                .unwrap()
                .push((key.to_string(), output.to_string()));
            self
        }
        fn new(failing: &[&'static str]) -> Self {
            Self {
                calls: Mutex::new(Vec::new()),
                failing: failing.to_vec(),
                says: Mutex::new(Vec::new()),
            }
        }
        fn calls(&self) -> Vec<String> {
            self.calls.lock().unwrap().clone()
        }
    }

    impl Runner for Fake {
        fn run(&self, command: &[String]) -> Result<Outcome> {
            let text = command.join(" ");
            self.calls.lock().unwrap().push(text.clone());
            let code = if self.failing.iter().any(|f| text.contains(f)) {
                1
            } else {
                0
            };
            let stdout = self
                .says
                .lock()
                .unwrap()
                .iter()
                .find(|(key, _)| text.contains(key.as_str()))
                .map(|(_, out)| out.clone())
                .unwrap_or_else(|| {
                    // A current sudo, unless a test says otherwise.
                    if text.ends_with("sudo -V") {
                        "Sudo version 1.9.15p5\n".to_string()
                    } else {
                        String::new()
                    }
                });
            Ok(Outcome {
                code,
                stdout,
                stderr: if code == 0 {
                    String::new()
                } else {
                    "no good".into()
                },
            })
        }
        fn interactive(&self, _command: &[String]) -> Result<bool> {
            Ok(false)
        }
    }

    #[test]
    fn a_refused_password_is_said_to_be_refused_not_a_missing_terminal() {
        let sudo = Fake::new(&["sudo"]);
        let why = check_sudo(&sudo, Some("wrong")).unwrap_err();
        assert_eq!(
            why,
            "sudo refused with the password given on stdin: no good"
        );
        assert_eq!(sudo.calls(), vec!["sudo -S -p  true".to_string()]);
    }

    #[test]
    fn no_password_and_no_terminal_says_so() {
        let sudo = Fake::new(&["sudo"]);
        let why = check_sudo(&sudo, None).unwrap_err();
        assert_eq!(
            why,
            "sudo needs a password and there is no terminal to ask on"
        );
    }

    #[test]
    fn a_password_sudo_accepts_passes() {
        assert!(check_sudo(&Fake::new(&[]), Some("right")).is_ok());
    }

    /// A control plane no test of the file layout may reach.
    struct NoControl;
    impl Control for NoControl {
        fn standing<'a>(&'a self, _: &'a str, _: &'a Path) -> Fut<'a, (String, String)> {
            Box::pin(async { bail!("no control plane in this test") })
        }
        fn enrol<'a>(&'a self, _: &'a InstallArgs, _: &'a str, _: &'a Path) -> Fut<'a, String> {
            Box::pin(async { bail!("no control plane in this test") })
        }
    }

    /// Says what the standing is and whether enrolment succeeds.
    struct Says {
        standing: &'static str,
        enrols: bool,
        enrolled: Mutex<u32>,
    }
    impl Says {
        fn new(standing: &'static str, enrols: bool) -> Self {
            Self {
                standing,
                enrols,
                enrolled: Mutex::new(0),
            }
        }
    }
    impl Control for Says {
        fn standing<'a>(&'a self, _: &'a str, _: &'a Path) -> Fut<'a, (String, String)> {
            let word = self.standing.to_string();
            Box::pin(async move { Ok((word, "why".to_string())) })
        }
        fn enrol<'a>(&'a self, _: &'a InstallArgs, _: &'a str, _: &'a Path) -> Fut<'a, String> {
            *self.enrolled.lock().unwrap() += 1;
            let ok = self.enrols;
            Box::pin(async move {
                if ok {
                    Ok("new-node".to_string())
                } else {
                    bail!("the control plane refused the token")
                }
            })
        }
    }

    /// An identity directory as an earlier run left it.
    fn held_identity(directory: &Path, node_id: &str, pin: &str) {
        std::fs::create_dir_all(directory).unwrap();
        let meta = identity::IdentityMeta {
            node_id: node_id.into(),
            trust_bundle_pin: pin.into(),
            ..Default::default()
        };
        std::fs::write(
            directory.join("identity.json"),
            serde_json::to_vec(&meta).unwrap(),
        )
        .unwrap();
        for name in ["node.crt", "node.key", "ca.pem"] {
            std::fs::write(directory.join(name), b"x").unwrap();
        }
    }

    /// Answers each connection with the next canned response.
    fn serve(responses: Vec<Vec<u8>>) -> String {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        std::thread::spawn(move || {
            use std::io::Write;
            for body in responses {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut buffer = [0u8; 2048];
                let _ = std::io::Read::read(&mut stream, &mut buffer);
                let _ = stream.write_all(&body);
            }
        });
        url
    }

    fn http(status: &str, headers: &str, body: &[u8]) -> Vec<u8> {
        let mut out = format!(
            "HTTP/1.1 {status}\r\n{headers}Content-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        )
        .into_bytes();
        out.extend_from_slice(body);
        out
    }

    fn args(extra: &[&str]) -> InstallArgs {
        use clap::Parser;
        #[derive(Parser)]
        struct Wrap {
            #[command(flatten)]
            install: InstallArgs,
        }
        let mut full = vec!["install"];
        full.extend(extra);
        Wrap::try_parse_from(full).expect("args").install
    }

    fn account(home: &Path) -> Account {
        Account {
            user: "spark".into(),
            group: "spark".into(),
            uid: 1000,
            home: home.display().to_string(),
            platform: Platform::Linux,
        }
    }

    fn quiet(args: &mut InstallArgs) {
        args.json = true;
    }

    async fn run(args: &InstallArgs, home: &Path, runner: &Fake, token: Option<&str>) -> Report {
        let binary = home.join("agent-bin");
        std::fs::write(&binary, b"binary").unwrap();
        install(Install {
            args,
            account: account(home),
            runner,
            own_binary: binary,
            token: token.map(String::from),
            sudo_password: None,
            control: &NoControl,
        })
        .await
    }

    fn mac(home: &Path) -> Account {
        Account {
            platform: Platform::Mac,
            ..account(home)
        }
    }

    async fn run_on_mac(args: &InstallArgs, home: &Path, runner: &Fake) -> Report {
        let binary = home.join("agent-bin");
        std::fs::write(&binary, b"binary").unwrap();
        install(Install {
            args,
            account: mac(home),
            runner,
            own_binary: binary,
            token: None,
            sudo_password: None,
            control: &NoControl,
        })
        .await
    }

    // On a Mac only: elsewhere the test host's architecture may have no Mac build.
    #[cfg(target_os = "macos")]
    #[test]
    fn a_mac_may_be_handed_the_helper_flag_of_the_command_printed_for_every_node() {
        let home = tempfile::tempdir().unwrap();
        let a = args(&[
            "--control",
            "10.0.0.1:8110",
            "--join",
            "https://cp",
            "--enroll-target",
            "10.0.0.1:8111",
            "--pin",
            &"a".repeat(64),
            "--bundle-sha256",
            &format!("{}-apple-darwin={}", std::env::consts::ARCH, "b".repeat(64)),
            "--helper",
        ]);
        // Accepted here; `install` goes on without the helper if it must.
        if let Err(e) = validate_install(&a, &mac(home.path())) {
            panic!("a Mac could not join: {e}");
        }
    }

    #[tokio::test]
    async fn a_mac_gets_a_launchd_job_and_nothing_that_needs_root() {
        let home = tempfile::tempdir().unwrap();
        // The flags of the one command printed for every node.
        let mut a = args(&["--control", "10.0.0.1:8110", "--sudoers", "nmcli,memory"]);
        quiet(&mut a);
        let fake = Fake::new(&["bootout"]);
        let report = run_on_mac(&a, home.path(), &fake).await;
        assert!(report.ok, "{:?}", report.error);
        let plist = home
            .path()
            .join("Library/LaunchAgents/com.sparkpulse.agent.plist");
        assert_eq!(
            fake.calls(),
            vec![
                "launchctl bootout user/1000/com.sparkpulse.agent".to_string(),
                format!("launchctl bootstrap user/1000 {}", plist.display()),
            ]
        );
        assert!(plist.is_file());
        assert!(home.path().join("Library/Logs/spark-pulse").is_dir());
        assert!(home
            .path()
            .join("Library/Application Support/spark-pulse/agent/current/bin/spark-pulse-agent")
            .is_file());
        assert!(!home.path().join(".config").exists());
    }

    #[tokio::test]
    async fn a_mac_that_starts_at_boot_has_one_root_file_that_runs_as_the_user() {
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110", "--boot"]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        let report = run_on_mac(&a, home.path(), &fake).await;
        assert!(report.ok && report.warnings.is_empty(), "{report:?}");
        let calls = fake.calls();
        let last = calls.last().unwrap();
        assert!(last.starts_with("sudo -n install -m 0644 -o root -g wheel "));
        assert!(last.ends_with(render::BOOT_JOB));
        // Without sudo the agent still runs, and what is lost is said.
        let fake = Fake::new(&["sudo"]);
        let report = run_on_mac(&a, home.path(), &fake).await;
        assert!(report.ok, "{:?}", report.error);
        assert!(report.warnings[0].message.contains("starts only once"));
    }

    #[tokio::test]
    async fn boot_only_touches_nothing_else_and_fails_without_sudo() {
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--boot-only"]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        assert!(run_on_mac(&a, home.path(), &fake).await.ok);
        assert_eq!(fake.calls().len(), 3, "{:?}", fake.calls());
        assert!(!home.path().join("Library").exists());
        let old = Fake::new(&["load-job"]);
        let refused = run_on_mac(&a, home.path(), &old).await;
        assert!(refused.error.unwrap().contains("too old"));
        assert!(!old
            .calls()
            .iter()
            .any(|call| call.contains("sudo -n install")));
        let refused = run_on_mac(&a, home.path(), &Fake::new(&["sudo"])).await;
        assert!(refused
            .error
            .unwrap()
            .contains("starting at boot needs sudo"));
        assert!(validate_install(&a, &account(home.path())).is_err());
    }

    #[test]
    fn the_boot_job_loads_the_users_job_and_a_login_that_came_first_is_fine() {
        let who = mac(Path::new("/Users/sp"));
        let layout = UserLayout::on(Platform::Mac, &who.home);
        let loaded = Fake::new(&[]);
        load_job(&loaded, &who, &layout).unwrap();
        assert_eq!(
            loaded.calls(),
            ["launchctl print user/1000/com.sparkpulse.agent"]
        );
        let fresh = Fake::new(&["print"]);
        load_job(&fresh, &who, &layout).unwrap();
        assert!(fresh.calls()[1].starts_with("launchctl bootstrap user/1000 /Users/sp/"));
        let never = Fake::new(&["print", "bootstrap"]);
        assert!(load_job(&never, &who, &layout).is_err());
        assert_eq!(never.calls().len(), 2 * BOOTSTRAP_ATTEMPTS as usize);
    }

    #[test]
    fn a_boot_job_is_removed_only_by_the_user_it_starts() {
        let home = tempfile::tempdir().unwrap();
        let mine = UserLayout::on(Platform::Mac, "/Users/a & b");
        let file = home.path().join("boot.plist");
        std::fs::write(&file, render::boot_plist(&mine, "sp").unwrap()).unwrap();
        assert!(boot_job_is_for(&file, &mine));
        assert!(!boot_job_is_for(
            &file,
            &UserLayout::on(Platform::Mac, "/Users/other")
        ));
        struct Booted(Fake);
        impl Runner for Booted {
            fn run(&self, command: &[String]) -> Result<Outcome> {
                self.0.run(command)
            }
            fn interactive(&self, _command: &[String]) -> Result<bool> {
                Ok(false)
            }
            fn presence(&self, path: &Path) -> Presence {
                if path == Path::new(render::BOOT_JOB) {
                    Presence::Present
                } else {
                    Presence::Absent
                }
            }
        }
        // Whether this machine has the file is not this test's to know.
        if Path::new(render::BOOT_JOB).exists() {
            return;
        }
        let runner = Booted(Fake::new(&[]));
        let asked = quiet_uninstall(false, false);
        let report = uninstall(&asked, &mac(home.path()), &runner, None);
        assert!(report.ok, "{:?}", report.error);
        let rm = format!("sudo -n rm -f {}", render::BOOT_JOB);
        assert_eq!(runner.0.calls().last(), Some(&rm));
        let refused = Booted(Fake::new(&["sudo"]));
        let report = uninstall(&asked, &mac(home.path()), &refused, None);
        assert_eq!(report.sudo_pending, Some(true));
        assert!(report.ok);
    }

    #[tokio::test]
    async fn a_job_launchd_never_loads_fails_the_install_with_its_reason() {
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110"]);
        quiet(&mut a);
        let report = run_on_mac(&a, home.path(), &Fake::new(&["bootstrap"])).await;
        assert!(!report.ok);
        assert_eq!(
            report.error.as_deref(),
            Some("could not start com.sparkpulse.agent: no good")
        );
    }

    #[tokio::test]
    async fn uninstall_on_a_mac_takes_the_job_out_and_keeps_the_identity() {
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110"]);
        quiet(&mut a);
        run_on_mac(&a, home.path(), &Fake::new(&[])).await;
        let layout = UserLayout::on(Platform::Mac, &home.path().display().to_string());
        std::fs::create_dir_all(layout.identity_dir()).unwrap();
        let fake = Fake::new(&[]);
        let asked = UninstallArgs {
            remove_identity: false,
            sudo_password_stdin: false,
            privileged_only: false,
            dry_run: false,
            json: true,
        };
        let report = uninstall(&asked, &mac(home.path()), &fake, None);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.found, Some(true));
        assert_eq!(report.sudo_pending, Some(false));
        assert_eq!(
            fake.calls(),
            vec!["launchctl bootout user/1000/com.sparkpulse.agent".to_string()]
        );
        assert!(!Path::new(&layout.unit_path()).exists());
        assert!(!Path::new(&layout.install_root()).exists());
        assert!(Path::new(&layout.identity_dir()).is_dir());
    }

    #[test]
    fn scratch_directories_made_at_the_same_moment_never_share_a_name() {
        // Two installs in one process asked for one name when the clock did
        // not tick between them: the second failed with "File exists". The
        // directory is passed in: TMPDIR belongs to the whole process, and
        // other tests lost their files while this one had it changed.
        let tmp = tempfile::tempdir().unwrap();
        let handles: Vec<_> = (0..16)
            .map(|_| {
                let base = tmp.path().to_path_buf();
                std::thread::spawn(move || {
                    (0..40)
                        .map(|_| Work::create_in(&base, false).expect("a scratch directory"))
                        .collect::<Vec<_>>()
                })
            })
            .collect();
        let made: Vec<_> = handles
            .into_iter()
            .flat_map(|h| h.join().unwrap())
            .collect();
        let names: std::collections::HashSet<_> = made.iter().map(|w| w.path.clone()).collect();
        assert_eq!(names.len(), made.len());
        assert!(names.iter().all(|p| p.parent() == Some(tmp.path())));
        // Dropping them removes every directory they made, and only those.
        drop(made);
        for name in &names {
            assert!(!name.exists(), "{} was left", name.display());
        }
        let left: Vec<_> = std::fs::read_dir(tmp.path()).unwrap().collect();
        assert!(left.is_empty(), "unexpected entries remain: {left:?}");
    }

    #[tokio::test]
    async fn a_dry_run_plans_every_step_and_writes_nothing() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&[
            "--control",
            "10.0.0.1:8110",
            "--sudoers",
            "nmcli,memory,tuning",
            "--dry-run",
        ]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        let report = run(&a, home.path(), &fake, None).await;
        assert!(report.ok, "{:?}", report.error);
        // Nothing is changed. The one thing it asks is the sudo's version, a
        // read, because what the nmcli drop-in says depends on it.
        assert!(
            fake.calls().iter().all(|c| c.ends_with("sudo -V")),
            "a dry run runs nothing: {:?}",
            fake.calls()
        );
        assert!(!home.path().join(".local").exists(), "and writes nothing");
        let targets: Vec<&str> = report.steps.iter().map(|s| s.target.as_str()).collect();
        assert!(targets
            .iter()
            .any(|t| t.ends_with("/.config/systemd/user/spark-pulse-agent.service")));
        assert!(targets.iter().any(|t| t.contains("visudo -cf")));
        assert!(targets
            .iter()
            .any(|t| t.contains("/etc/sudoers.d/spark-pulse-agent-tuning")));
        let unit = report
            .steps
            .iter()
            .find(|s| s.action == "write" && s.target.ends_with(".service"))
            .unwrap();
        assert_eq!(unit.mode.as_deref(), Some("0644"));
        assert_eq!(unit.sha256.as_deref().map(str::len), Some(64));
    }

    #[tokio::test]
    async fn a_local_install_writes_the_release_the_unit_and_the_drop_ins() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110", "--sudoers", "nmcli"]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let fake = Fake::new(&[]);
        let report = run(&a, home.path(), &fake, None).await;
        assert!(report.ok, "{:?}", report.error);
        let layout = UserLayout::new(&home.path().display().to_string());
        let unit = std::fs::read_to_string(layout.unit_path()).unwrap();
        assert!(unit.contains("ExecStart="));
        assert!(unit.contains("--control 10.0.0.1:8110"));
        assert_eq!(
            std::fs::metadata(layout.unit_path())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o644
        );
        let current = std::fs::read_link(format!("{}/current", layout.install_root())).unwrap();
        assert!(home
            .path()
            .join(".local/share/spark-pulse/agent")
            .join(current)
            .join("bin/spark-pulse-agent")
            .is_file());
        let calls = fake.calls().join("\n");
        assert!(calls.contains("sudo -n true"));
        assert!(calls.contains("sudo -n visudo -cf"));
        assert!(calls.contains("sudo -n install -m 0440 -o root -g root"));
        assert!(calls.contains("/etc/sudoers.d/spark-pulse-agent-nmcli"));
        assert!(calls.contains("systemctl --user restart spark-pulse-agent.service"));
    }

    #[tokio::test]
    async fn a_drop_in_visudo_refuses_is_never_installed() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110", "--sudoers", "memory"]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let fake = Fake::new(&["visudo"]);
        let report = run(&a, home.path(), &fake, None).await;
        // The agent installs; what it could not have is a warning under the
        // capability it costs.
        assert!(report.ok, "{:?}", report.error);
        assert!(report
            .warnings
            .iter()
            .any(|w| w.capability == "sudoers" && w.message.contains("did not parse")));
        assert!(
            !fake.calls().iter().any(|c| c.contains("install -m 0440")),
            "{:?}",
            fake.calls()
        );
        assert!(!Path::new(
            &UserLayout::new(&home.path().display().to_string()).dropins_state_path()
        )
        .exists());
    }

    #[tokio::test]
    async fn a_drop_in_that_will_not_move_into_place_is_a_warning_and_the_install_goes_on() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110", "--sudoers", "nmcli,memory"]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let fake = Fake::new(&["mv -T /etc/sudoers.d/.spark-pulse-agent-nmcli.new"]);
        let report = run(&a, home.path(), &fake, None).await;
        assert!(report.ok, "{:?}", report.error);
        assert!(report.warnings.iter().any(|w| w.capability == "sudoers"
            && w.message.contains("nmcli")
            && w.dropin.as_deref() == Some("nmcli")));
        // The other drop-in was placed, and recorded; the failed one was not.
        let layout = UserLayout::new(&home.path().display().to_string());
        assert_eq!(
            std::fs::read_to_string(layout.dropins_state_path()).unwrap(),
            "memory\n"
        );
        assert!(fake
            .calls()
            .iter()
            .any(|c| c.contains("systemctl --user restart")));
    }

    #[tokio::test]
    async fn a_home_a_helper_unit_cannot_hold_is_refused_before_anything_is_written() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let outer = tempfile::tempdir().unwrap();
        let home = outer.path().join("alice smith");
        std::fs::create_dir_all(&home).unwrap();
        let pair = "a".repeat(64);
        let hashes = format!("aarch64-unknown-linux-musl={pair},x86_64-unknown-linux-musl={pair}");
        let mut a = args(&[
            "--join",
            "http://127.0.0.1:9",
            "--control",
            "a:1",
            "--enroll-target",
            "a:2",
            "--pin",
            "cGlu",
            "--bundle-sha256",
            &hashes,
            "--helper",
        ]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        let report = run(&a, &home, &fake, None).await;
        assert!(!report.ok);
        assert!(report.error.unwrap().contains("--helper writes the home"));
        assert!(fake.calls().is_empty());
        assert!(report.steps.is_empty());
        // Only the harness's own binary is there.
        assert_eq!(std::fs::read_dir(&home).unwrap().count(), 1);
        assert!(!home.join(".local").exists() && !home.join(".config").exists());
    }

    #[test]
    fn a_root_login_removes_a_system_unit_directly_and_touches_no_user_install() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        struct System(Fake);
        impl Runner for System {
            fn run(&self, argv: &[String]) -> Result<Outcome> {
                self.0.run(argv)
            }
            fn interactive(&self, argv: &[String]) -> Result<bool> {
                self.0.interactive(argv)
            }
            fn presence(&self, path: &Path) -> Presence {
                if path == Path::new(SYSTEM_UNIT) {
                    Presence::Present
                } else {
                    Presence::Absent
                }
            }
        }
        let home = tempfile::tempdir().unwrap();
        let mut root = account(home.path());
        root.uid = 0;
        root.user = "root".into();
        let runner = System(Fake::new(&[]));
        let report = uninstall(&quiet_uninstall(false, false), &root, &runner, None);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.found, Some(true));
        let calls = runner.0.calls();
        assert!(calls
            .iter()
            .any(|c| c == "systemctl disable --now spark-pulse-agent.service"));
        assert!(calls
            .iter()
            .any(|c| c == "rm -rf /etc/systemd/system/spark-pulse-agent.service"));
        assert!(!calls.iter().any(|c| c.contains("sudo")), "{calls:?}");
    }

    #[tokio::test]
    async fn a_token_on_the_argument_line_is_refused_by_name() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "a:1", "--token", "sp-join-v1.x.y", "--dry-run"]);
        quiet(&mut a);
        let report = run(&a, home.path(), &Fake::new(&[]), None).await;
        assert!(!report.ok);
        assert!(report.error.unwrap().contains(TOKEN_ENV));
    }

    #[test]
    fn the_token_comes_from_the_environment_or_a_private_file_only() {
        assert!(read_token(None, None).is_err());
        assert!(read_token(Some("  ".into()), None).is_err());
        assert_eq!(read_token(Some(" tok\n".into()), None).unwrap(), "tok");
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("token");
        std::fs::write(&file, "from-file\n").unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(read_token(None, Some(&file))
            .unwrap_err()
            .to_string()
            .contains("0600"));
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(read_token(None, Some(&file)).unwrap(), "from-file");
        // The environment comes first, as documented.
        assert_eq!(read_token(Some("env".into()), Some(&file)).unwrap(), "env");
    }

    #[test]
    fn a_platform_without_a_hash_is_refused() {
        let good = "a".repeat(64);
        let pairs = format!("aarch64-unknown-linux-musl={good}");
        assert_eq!(
            expected_hash(&pairs, "aarch64-unknown-linux-musl").unwrap(),
            good
        );
        assert!(expected_hash(&pairs, "x86_64-unknown-linux-musl").is_err());
        assert!(expected_hash(
            "aarch64-unknown-linux-musl=XYZ",
            "aarch64-unknown-linux-musl"
        )
        .is_err());
        assert_eq!(target_for_arch("riscv64"), None);
        assert_eq!(
            target_for(Platform::Mac, "aarch64"),
            Some("aarch64-apple-darwin")
        );
        assert_eq!(target_for(Platform::Mac, "x86_64"), None, "no Intel build");
        assert_eq!(target_for_arch("arm64"), Some("aarch64-unknown-linux-musl"));
    }

    #[test]
    fn inputs_that_could_become_a_second_directive_are_refused() {
        assert!(validate_inputs("a:1", "a:2", "cGlu", "http://h:8100").is_ok());
        assert!(validate_inputs("a:1\nx", "a:2", "cGlu", "http://h").is_err());
        assert!(validate_inputs("a:1", "a:2", "", "http://h").is_err());
        assert!(validate_inputs("a:1", "a:2", "p;q", "http://h").is_err());
        assert!(validate_inputs("a:1", "a:2", "cGlu", "ftp://h").is_err());
        assert!(validate_inputs("a:1", "a:2", "cGlu", "http://h/$(x)").is_err());
    }

    #[test]
    fn root_s_explicit_false_survives_a_reinstall() {
        let fresh = "[helper]\nallow_unsigned_updates = true\n";
        assert_eq!(
            keep_helper_switch("allow_unsigned_updates = false # mine\n", fresh, "c").unwrap(),
            "[helper]\nallow_unsigned_updates = false\n"
        );
        assert_eq!(keep_helper_switch("", fresh, "c").unwrap(), fresh);
        assert_eq!(
            keep_helper_switch("allow_unsigned_updates = true\n", fresh, "c").unwrap(),
            fresh
        );
        assert!(keep_helper_switch("allow_unsigned_updates = maybe\n", fresh, "c").is_err());
    }

    #[test]
    fn a_bundle_cannot_write_outside_where_it_is_unpacked() {
        let build = |name: &[u8]| {
            let mut data = Vec::new();
            {
                let gz = flate2::write::GzEncoder::new(&mut data, flate2::Compression::fast());
                let mut builder = tar::Builder::new(gz);
                let mut header = tar::Header::new_gnu();
                header.set_size(2);
                header.set_mode(0o644);
                header.as_gnu_mut().unwrap().name[..name.len()].copy_from_slice(name);
                header.set_cksum();
                builder.append(&header, &b"ok"[..]).unwrap();
                builder.into_inner().unwrap().finish().unwrap();
            }
            data
        };
        let dir = tempfile::tempdir().unwrap();
        let inner = dir.path().join("inner");
        let error = extract_bundle(&build(b"../escape"), &inner).unwrap_err();
        assert!(error.to_string().contains("path traversal"), "{error}");
        assert!(!dir.path().join("escape").exists(), "nothing outside");
        extract_bundle(&build(b"bin/ok"), &inner).unwrap();
        assert!(inner.join("bin/ok").is_file());
    }

    #[test]
    fn privileged_commands_always_go_through_sudo() {
        let fake = Fake::new(&[]);
        let doer = Doer {
            dry_run: false,
            json: true,
            runner: &fake,
            steps: vec![],
            warnings: vec![],
            sudo_password: None,
            is_root: false,
        };
        assert_eq!(
            doer.privileged(&["visudo", "-c"]),
            argv(&["sudo", "-n", "visudo", "-c"])
        );
    }

    #[tokio::test]
    async fn a_busy_control_plane_is_waited_for_then_the_bundle_arrives() {
        let url = serve(vec![
            http("429 Too Many Requests", "Retry-After: 0\r\n", b""),
            http("200 OK", "", b"the-bundle"),
        ]);
        assert_eq!(fetch_bundle(&url, "t").await.unwrap(), b"the-bundle");
    }

    #[tokio::test]
    async fn a_control_plane_that_keeps_rationing_is_given_up_on() {
        let busy = || http("429 Too Many Requests", "Retry-After: 0\r\n", b"");
        let url = serve(vec![busy(), busy(), busy(), busy()]);
        let error = fetch_bundle(&url, "t").await.unwrap_err();
        assert!(error.to_string().contains("rationing"), "{error}");
        let url = serve(vec![http("404 Not Found", "", b"")]);
        assert!(fetch_bundle(&url, "t")
            .await
            .unwrap_err()
            .to_string()
            .contains("404"));
    }

    #[tokio::test]
    async fn a_bundle_that_does_not_match_the_commands_hash_is_never_unpacked() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let url = serve(vec![http("200 OK", "", b"not the bundle you pinned")]);
        let target = target_for_arch(std::env::consts::ARCH).expect("a supported test host");
        let pinned = format!("{target}={}", "a".repeat(64));
        let mut a = args(&[
            "--control",
            "127.0.0.1:1",
            "--enroll-target",
            "127.0.0.1:2",
            "--pin",
            "cGlu",
            "--join",
            &url,
            "--bundle-sha256",
            &pinned,
        ]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        let report = run(&a, home.path(), &fake, Some("sp-join-v1.cGlu.s")).await;
        assert!(!report.ok);
        assert!(report.error.unwrap().contains("does not match the hash"));
        assert!(fake.calls().is_empty());
        assert!(!home.path().join(".local").exists(), "nothing was unpacked");
    }

    /// Notes in the runner's own call list when it enrols, so order can be read.
    struct Marks<'m>(&'m Fake);
    impl Control for Marks<'_> {
        fn standing<'a>(&'a self, _: &'a str, _: &'a Path) -> Fut<'a, (String, String)> {
            Box::pin(async { Ok(("none".to_string(), String::new())) })
        }
        fn enrol<'a>(&'a self, _: &'a InstallArgs, _: &'a str, _: &'a Path) -> Fut<'a, String> {
            self.0.calls.lock().unwrap().push("ENROL".into());
            Box::pin(async { Ok("new-node".to_string()) })
        }
    }

    #[tokio::test]
    async fn every_sudo_step_runs_before_the_token_is_spent_and_the_last_ones_check_again() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let helper = b"helper-bytes";
        let digest = hex(&Sha256::digest(helper));
        let mut data = Vec::new();
        {
            let gz = flate2::write::GzEncoder::new(&mut data, flate2::Compression::fast());
            let mut builder = tar::Builder::new(gz);
            let manifest = format!("{{\"version\": \"1.0.0\", \"helper_sha256\": \"{digest}\"}}");
            for (name, body) in [
                ("BUNDLE.json", manifest.as_bytes()),
                ("bin/spark-pulse-agent", &b"agent"[..]),
                ("bin/spark-pulse-helper", &helper[..]),
                (
                    "helper/helper.toml.in",
                    &b"allow_unsigned_updates = true\n"[..],
                ),
                ("helper/h.socket.in", &b"[Socket]\n"[..]),
                ("helper/h.service.in", &b"[Service]\n"[..]),
            ] {
                let mut header = tar::Header::new_gnu();
                header.set_size(body.len() as u64);
                header.set_mode(0o755);
                header.set_cksum();
                builder.append_data(&mut header, name, body).unwrap();
            }
            builder.into_inner().unwrap().finish().unwrap();
        }
        let home = tempfile::tempdir().unwrap();
        let url = serve(vec![http("200 OK", "", &data)]);
        let target = target_for_arch(std::env::consts::ARCH).expect("a supported test host");
        let pinned = format!("{target}={}", hex(&Sha256::digest(&data)));
        let mut a = args(&[
            "--control",
            "127.0.0.1:1",
            "--enroll-target",
            "127.0.0.1:2",
            "--pin",
            "cGlu",
            "--join",
            &url,
            "--bundle-sha256",
            &pinned,
            "--sudoers",
            "nmcli,memory",
            "--helper",
        ]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let fake = Fake::new(&[])
            .saying("mktemp", "/var/lib/spark-pulse-installer.abc123\n")
            .saying(
                "sha256sum",
                &format!("{}  copy\n", hex(&Sha256::digest(b"binary"))),
            )
            .saying(
                "install-helper",
                "{\"ok\": true, \"status\": \"installed\"}",
            );
        let binary = home.path().join("agent-bin");
        std::fs::write(&binary, b"binary").unwrap();
        let report = install(Install {
            args: &a,
            account: account(home.path()),
            runner: &fake,
            own_binary: binary,
            token: Some("sp-join-v1.cGlu.s".into()),
            sudo_password: None,
            control: &Marks(&fake),
        })
        .await;
        assert!(report.ok, "{:?}", report.error);
        let calls = fake.calls();
        let enrol = calls.iter().position(|c| c == "ENROL").unwrap();
        let before = &calls[..enrol];
        // The drop-ins are in place before the token is spent.
        assert!(before
            .iter()
            .any(|c| c.contains("mv -T /etc/sudoers.d/.spark-pulse-agent-memory.new")));
        assert!(!before.iter().any(|c| c.contains("install-helper")));
        // Nothing after the enrolment writes a drop-in.
        let after = &calls[enrol..];
        assert!(!after.iter().any(|c| c.contains("sudoers.d")));
        // The helper is installed by the agent's own installer, from the
        // bundle the command pinned, after a fresh check of sudo.
        let helper = after
            .iter()
            .position(|c| c.starts_with("sudo -n ") && c.contains("install-helper"))
            .unwrap();
        // Root runs a copy of the agent it made and checked, never the file the
        // user holds, and removes the copy again.
        assert!(
            after[helper].starts_with(
                "sudo -n /var/lib/spark-pulse-installer.abc123/spark-pulse-agent install-helper"
            ),
            "{calls:#?}"
        );
        let step = |needle: &str| after.iter().position(|c| c.contains(needle)).unwrap();
        assert!(step("mktemp -d") < step("install -m 0755 -o root -g root"));
        assert!(step("install -m 0755 -o root -g root") < step("sha256sum"));
        assert!(step("sha256sum") < helper);
        assert!(helper < step("rm -rf /var/lib/spark-pulse-installer.abc123"));
        assert!(after[helper].contains("--bundle-sha256"), "{calls:#?}");
        assert!(after[helper].contains("--agent-user spark"));
        assert!(
            after[..helper].iter().any(|c| c == "sudo -n true"),
            "{calls:#?}"
        );
        // And it is the last privileged step: the unit starts after it.
        assert!(after[helper..]
            .iter()
            .any(|c| c.contains("systemctl --user")));
    }

    #[tokio::test]
    async fn a_helperless_bundle_fails_a_helper_join_before_the_token_is_spent() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let mut data = Vec::new();
        {
            let gz = flate2::write::GzEncoder::new(&mut data, flate2::Compression::fast());
            let mut builder = tar::Builder::new(gz);
            for (name, body) in [
                ("BUNDLE.json", &b"{\"version\": \"1.0.0\"}"[..]),
                ("bin/spark-pulse-agent", &b"agent"[..]),
            ] {
                let mut header = tar::Header::new_gnu();
                header.set_size(body.len() as u64);
                header.set_mode(0o755);
                header.set_cksum();
                builder.append_data(&mut header, name, body).unwrap();
            }
            builder.into_inner().unwrap().finish().unwrap();
        }
        let home = tempfile::tempdir().unwrap();
        let url = serve(vec![http("200 OK", "", &data)]);
        let target = target_for_arch(std::env::consts::ARCH).expect("a supported test host");
        let pinned = format!("{target}={}", hex(&Sha256::digest(&data)));
        let mut a = args(&[
            "--control",
            "127.0.0.1:1",
            "--enroll-target",
            "127.0.0.1:2",
            "--pin",
            "cGlu",
            "--join",
            &url,
            "--bundle-sha256",
            &pinned,
            "--helper",
        ]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        let binary = home.path().join("agent-bin");
        std::fs::write(&binary, b"binary").unwrap();
        let report = install(Install {
            args: &a,
            account: account(home.path()),
            runner: &fake,
            own_binary: binary,
            token: Some("sp-join-v1.cGlu.s".into()),
            sudo_password: None,
            control: &Marks(&fake),
        })
        .await;
        assert!(!report.ok);
        let error = report.error.unwrap();
        assert!(error.contains("token is unspent"), "{error}");
        let calls = fake.calls();
        assert!(!calls.iter().any(|c| c == "ENROL"), "{calls:#?}");
        assert!(
            !calls.iter().any(|c| c.contains("install-helper")),
            "{calls:#?}"
        );
        assert!(!calls.iter().any(|c| c.contains("sudoers.d")), "{calls:#?}");
    }

    fn settle_args(pin: &str) -> InstallArgs {
        let mut a = args(&[
            "--control",
            "c:1",
            "--enroll-target",
            "c:2",
            "--pin",
            pin,
            "--join",
            "http://c:3",
        ]);
        quiet(&mut a);
        a
    }

    async fn settle(
        ctl: &Says,
        directory: &Path,
        pin: &str,
    ) -> (Result<Option<String>>, Vec<String>) {
        let a = settle_args(pin);
        let fake = Fake::new(&[]);
        let mut doer = Doer {
            dry_run: false,
            json: true,
            runner: &fake,
            steps: vec![],
            warnings: vec![],
            sudo_password: None,
            is_root: false,
        };
        let result = settle_identity(&mut doer, &a, "c:1", "tok", directory, ctl).await;
        (
            result,
            doer.steps.iter().map(|s| s.action.clone()).collect(),
        )
    }

    #[tokio::test]
    async fn an_accepted_identity_is_kept_and_the_token_is_not_spent() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().unwrap();
        let identity_dir = dir.path().join("id");
        held_identity(&identity_dir, "old-node", "PIN");
        let ctl = Says::new("accepted", true);
        let (result, _) = settle(&ctl, &identity_dir, "PIN").await;
        assert_eq!(result.unwrap().as_deref(), Some("old-node"));
        assert_eq!(*ctl.enrolled.lock().unwrap(), 0);
        assert!(identity_dir.join("identity.json").is_file());
    }

    #[tokio::test]
    async fn a_denied_identity_is_moved_aside_and_the_node_enrols_again() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().unwrap();
        let identity_dir = dir.path().join("id");
        held_identity(&identity_dir, "old-node", "PIN");
        let ctl = Says::new("denied", true);
        let (result, _) = settle(&ctl, &identity_dir, "PIN").await;
        assert_eq!(result.unwrap().as_deref(), Some("new-node"));
        assert_eq!(*ctl.enrolled.lock().unwrap(), 1);
        let moved: Vec<_> = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().ends_with(".bak"))
            .collect();
        assert_eq!(moved.len(), 1, "the old identity is kept as a .bak");
    }

    #[tokio::test]
    async fn a_refused_enrolment_puts_the_old_identity_back() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().unwrap();
        let identity_dir = dir.path().join("id");
        held_identity(&identity_dir, "old-node", "PIN");
        let ctl = Says::new("expired", false);
        let (result, _) = settle(&ctl, &identity_dir, "PIN").await;
        assert!(result.unwrap_err().to_string().contains("could not enrol"));
        let restored = identity::AgentIdentity::load(&identity_dir)
            .unwrap()
            .unwrap();
        assert_eq!(restored.meta.node_id, "old-node");
    }

    #[tokio::test]
    async fn another_control_planes_identity_and_an_unaskable_one_are_refused() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().unwrap();
        let identity_dir = dir.path().join("id");
        held_identity(&identity_dir, "old-node", "OTHER");
        let (result, _) = settle(&Says::new("accepted", true), &identity_dir, "PIN").await;
        let error = result.unwrap_err();
        assert!(error.to_string().contains("another control plane"));
        assert!(error.downcast_ref::<IdentityRefused>().is_some());
        let (result, _) = settle(&Says::new("unreachable", true), &identity_dir, "OTHER").await;
        let error = result.unwrap_err();
        assert!(error.to_string().contains("could not ask"));
        assert!(error.downcast_ref::<IdentityRefused>().is_some());
        assert!(
            identity_dir.join("identity.json").is_file(),
            "left as it was"
        );
    }

    #[test]
    fn an_existing_directory_is_not_loosened() {
        let dir = tempfile::tempdir().unwrap();
        let existing = dir.path().join("systemd-user");
        std::fs::create_dir(&existing).unwrap();
        std::fs::set_permissions(&existing, std::fs::Permissions::from_mode(0o700)).unwrap();
        let fake = Fake::new(&[]);
        let mut doer = Doer {
            dry_run: false,
            json: true,
            runner: &fake,
            steps: vec![],
            warnings: vec![],
            sudo_password: None,
            is_root: false,
        };
        doer.mkdir(&existing, 0o755, false).unwrap();
        assert_eq!(
            std::fs::metadata(&existing).unwrap().permissions().mode() & 0o777,
            0o700
        );
        let made = dir.path().join("new");
        doer.mkdir(&made, 0o755, false).unwrap();
        assert_eq!(
            std::fs::metadata(&made).unwrap().permissions().mode() & 0o777,
            0o755
        );
        doer.mkdir(&existing, 0o755, true).unwrap();
        assert_eq!(
            std::fs::metadata(&existing).unwrap().permissions().mode() & 0o777,
            0o755
        );
    }

    #[test]
    fn getent_lines_become_an_account() {
        assert_eq!(
            parse_passwd_line("spark:x:1000:1000:Spark,,,:/home/spark:/bin/bash\n"),
            Some(("spark".into(), "/home/spark".into()))
        );
        assert_eq!(parse_passwd_line("broken:x:1"), None);
        assert_eq!(parse_passwd_line(":x:1:1::/h:/bin/sh"), None);
        assert_eq!(parse_group_line("spark:x:1000:a,b"), Some("spark".into()));
        assert_eq!(parse_group_line("spark"), None);
    }

    /// A bundle with a manifest and an agent, as a `.tar.gz`.
    fn bundle_of(agent: &[u8]) -> Vec<u8> {
        let mut data = Vec::new();
        {
            let gz = flate2::write::GzEncoder::new(&mut data, flate2::Compression::fast());
            let mut builder = tar::Builder::new(gz);
            for (name, body, mode) in [
                ("BUNDLE.json", &b"{\"version\": \"1.0.0\"}"[..], 0o644),
                ("bin/spark-pulse-agent", agent, 0o755),
            ] {
                let mut header = tar::Header::new_gnu();
                header.set_size(body.len() as u64);
                header.set_mode(mode);
                header.set_cksum();
                builder.append_data(&mut header, name, body).unwrap();
            }
            builder.into_inner().unwrap().finish().unwrap();
        }
        data
    }

    #[test]
    fn the_same_join_again_never_writes_into_a_release_that_is_running() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("agent");
        let unpacked = dir.path().join("unpacked");
        let data = bundle_of(b"agent-bytes");
        extract_bundle(&data, &unpacked).unwrap();
        assert!(
            place_release(&data, &unpacked, &root, "1.0.0-abc")
                .unwrap()
                .fresh
        );
        let release = root.join("1.0.0-abc");
        // A marker only this directory has: it survives when nothing is replaced.
        std::fs::write(release.join("marker"), b"here").unwrap();
        let again = place_release(&data, &unpacked, &root, "1.0.0-abc").unwrap();
        assert!(!again.fresh && again.name == "1.0.0-abc");
        assert!(release.join("marker").is_file(), "left untouched");
        let names: Vec<String> = std::fs::read_dir(&root)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(names, vec!["1.0.0-abc".to_string()]);
    }

    #[test]
    fn a_different_bundle_goes_under_a_fresh_name_and_the_live_one_is_never_moved() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("agent");
        let old = bundle_of(b"old-agent");
        let new = bundle_of(b"new-agent");
        let unpacked_old = dir.path().join("u-old");
        let unpacked_new = dir.path().join("u-new");
        extract_bundle(&old, &unpacked_old).unwrap();
        extract_bundle(&new, &unpacked_new).unwrap();
        place_release(&old, &unpacked_old, &root, "r").unwrap();
        std::fs::write(root.join("r/marker"), b"old").unwrap();
        let placed = place_release(&new, &unpacked_new, &root, "r").unwrap();
        assert!(placed.fresh && placed.name != "r");
        // The live release is exactly as it was.
        assert!(root.join("r/marker").is_file());
        assert_eq!(
            std::fs::read(root.join("r/bin/spark-pulse-agent")).unwrap(),
            b"old-agent"
        );
        let fresh = root.join(&placed.name);
        assert_eq!(
            std::fs::read(fresh.join("bin/spark-pulse-agent")).unwrap(),
            b"new-agent"
        );
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&fresh.join("bin/spark-pulse-agent")), 0o755);
        assert_eq!(mode(&fresh), 0o755);
        assert_eq!(mode(&fresh.join("bin")), 0o755);
        assert_eq!(std::fs::read_dir(&root).unwrap().count(), 2, "no leftovers");
    }

    #[test]
    fn release_directories_are_opened_whatever_the_umask() {
        let dir = tempfile::tempdir().unwrap();
        let deep = dir.path().join("a/b");
        std::fs::create_dir_all(&deep).unwrap();
        std::fs::set_permissions(dir.path().join("a"), std::fs::Permissions::from_mode(0o700))
            .unwrap();
        std::fs::set_permissions(&deep, std::fs::Permissions::from_mode(0o700)).unwrap();
        open_directories(dir.path()).unwrap();
        for p in [dir.path().join("a"), deep] {
            assert_eq!(
                std::fs::metadata(p).unwrap().permissions().mode() & 0o777,
                0o755
            );
        }
    }

    #[test]
    fn a_piped_token_is_the_first_line_and_an_empty_one_is_refused() {
        let mut input = std::io::Cursor::new(b"sp-join-v1.p.s\nignored\n".to_vec());
        assert_eq!(read_token_line(&mut input).unwrap(), "sp-join-v1.p.s");
        let mut empty = std::io::Cursor::new(b"\n".to_vec());
        assert!(read_token_line(&mut empty).is_err());
        let mut none = std::io::Cursor::new(Vec::new());
        assert!(read_token_line(&mut none).is_err());
    }

    #[test]
    fn a_drop_in_is_checked_where_root_put_it_and_removed_when_it_fails() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().unwrap();
        let work = Work {
            path: dir.path().to_path_buf(),
            made: false,
        };
        let fake = Fake::new(&["visudo -cf /etc/sudoers.d/.spark-pulse-agent-memory.new"]);
        let mut doer = Doer {
            dry_run: false,
            json: true,
            runner: &fake,
            steps: vec![],
            warnings: vec![],
            sudo_password: None,
            is_root: false,
        };
        let error = install_dropin(&mut doer, &work, "memory").unwrap_err();
        assert!(error
            .to_string()
            .contains("did not parse where it was installed"));
        let calls = fake.calls();
        assert!(calls[0].contains("install -m 0440 -o root -g root") && calls[0].ends_with(".new"));
        assert!(calls
            .iter()
            .any(|c| c.contains("rm -f /etc/sudoers.d/.spark-pulse-agent-memory.new")));
        assert!(!calls.iter().any(|c| c.contains("mv -T")));
        let fake = Fake::new(&[]);
        let mut doer = Doer {
            dry_run: false,
            json: true,
            runner: &fake,
            steps: vec![],
            warnings: vec![],
            sudo_password: None,
            is_root: false,
        };
        install_dropin(&mut doer, &work, "memory").unwrap();
        let calls = fake.calls();
        assert!(calls[1].starts_with("sudo -n visudo -cf") && calls[2].contains("mv -T"));
        assert!(calls[2].ends_with("/etc/sudoers.d/spark-pulse-agent-memory"));
    }

    /// Records the argv and what was fed on stdin, apart.
    struct Typed {
        argv: Mutex<Vec<String>>,
        input: Mutex<Vec<String>>,
    }
    impl Runner for Typed {
        fn run(&self, command: &[String]) -> Result<Outcome> {
            self.argv.lock().unwrap().push(command.join(" "));
            Ok(Outcome::default())
        }
        fn interactive(&self, _: &[String]) -> Result<bool> {
            Ok(false)
        }
        fn run_with_input(&self, command: &[String], input: &str) -> Result<Outcome> {
            self.argv.lock().unwrap().push(command.join(" "));
            self.input.lock().unwrap().push(input.to_string());
            Ok(Outcome::default())
        }
    }

    #[tokio::test]
    async fn an_ssh_install_takes_every_sudo_step_before_the_token_and_names_the_unit() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&[
            "--control",
            "10.0.0.1:8110",
            "--enroll-target",
            "10.0.0.1:8111",
            "--pin",
            "cGlu",
            "--sudoers",
            "nmcli,memory",
            "--name",
            "spark-02",
        ]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let fake = Fake::new(&[]);
        let binary = home.path().join("agent-bin");
        std::fs::write(&binary, b"binary").unwrap();
        let report = install(Install {
            args: &a,
            account: account(home.path()),
            runner: &fake,
            own_binary: binary,
            token: Some("sp-join-v1.cGlu.s".into()),
            sudo_password: None,
            control: &Marks(&fake),
        })
        .await;
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.node_id.as_deref(), Some("new-node"));
        let calls = fake.calls();
        let enrol = calls.iter().position(|c| c == "ENROL").unwrap();
        assert!(calls[..enrol]
            .iter()
            .any(|c| c.contains("mv -T /etc/sudoers.d/.spark-pulse-agent-nmcli.new")));
        assert!(!calls[enrol..].iter().any(|c| c.contains("sudoers.d")));
        let unit = std::fs::read_to_string(
            home.path()
                .join(".config/systemd/user/spark-pulse-agent.service"),
        )
        .unwrap();
        assert!(unit.contains("(spark-02)") && unit.contains("--control 10.0.0.1:8110"));
        assert!(home
            .path()
            .join(".local/share/spark-pulse/agent/current/bin/spark-pulse-agent")
            .exists());
    }

    #[tokio::test]
    async fn the_sudo_password_travels_on_stdin_and_never_in_an_argument() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&[
            "--control",
            "10.0.0.1:8110",
            "--sudoers",
            "nmcli",
            "--sudo-password-stdin",
        ]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let typed = Typed {
            argv: Mutex::new(Vec::new()),
            input: Mutex::new(Vec::new()),
        };
        let binary = home.path().join("agent-bin");
        std::fs::write(&binary, b"binary").unwrap();
        let report = install(Install {
            args: &a,
            account: account(home.path()),
            runner: &typed,
            own_binary: binary,
            token: None,
            sudo_password: Some("hunter2".into()),
            control: &NoControl,
        })
        .await;
        assert!(report.ok, "{:?}", report.error);
        let argv = typed.argv.lock().unwrap().clone();
        assert!(argv.iter().all(|c| !c.contains("hunter2")), "{argv:#?}");
        assert!(report.steps.iter().all(|s| !s.target.contains("hunter2")));
        let sudo: Vec<&String> = argv.iter().filter(|c| c.starts_with("sudo")).collect();
        assert!(!sudo.is_empty());
        assert!(
            sudo.iter().all(|c| c.starts_with("sudo -S -p ")),
            "{sudo:?}"
        );
        let fed = typed.input.lock().unwrap().clone();
        assert_eq!(fed.len(), sudo.len());
        assert!(fed.iter().all(|line| line == "hunter2\n"));
    }

    #[tokio::test]
    async fn sudoers_only_writes_the_drop_ins_and_nothing_else() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--sudoers-only", "--sudoers", "nmcli,memory"]);
        quiet(&mut a);
        let fake = Fake::new(&[]);
        let report = run(&a, home.path(), &fake, None).await;
        assert!(report.ok, "{:?}", report.error);
        assert!(!home.path().join(".config").exists());
        // The only thing written is the agent's own record of the drop-ins.
        let layout = UserLayout::new(&home.path().display().to_string());
        assert_eq!(
            std::fs::read_to_string(layout.dropins_state_path()).unwrap(),
            "nmcli\nmemory\n"
        );
        assert!(!Path::new(&layout.install_root()).exists());
        let calls = fake.calls();
        assert!(calls
            .iter()
            .any(|c| c.contains("mv -T /etc/sudoers.d/.spark-pulse-agent-memory.new")));
        assert!(!calls.iter().any(|c| c.contains("systemctl")));
        // Without sudo there is nothing else to do, so it is a failure.
        let broken = Fake::new(&["sudo -n true"]);
        let report = run(&a, home.path(), &broken, None).await;
        assert!(!report.ok);
        // And it takes nothing but drop-ins.
        let mut none = args(&["--sudoers-only"]);
        quiet(&mut none);
        assert!(!run(&none, home.path(), &fake, None).await.ok);
    }

    #[test]
    fn a_render_for_another_machine_uses_that_machines_sudo_not_this_ones() {
        let render_for = |version: Option<&str>| {
            run_render(RenderWhat::Sudoers {
                kind: "nmcli".into(),
                user: "spark".into(),
                sudo_version: version.map(str::to_string),
            })
        };
        // Whatever this machine's sudo is, the answer follows the one named.
        assert_eq!(render_for(Some("Sudo version 1.9.15p5")), 0);
        for refused in [
            "Sudo version 1.9.9",
            "sudo-rs 0.2.13-0ubuntu1.3",
            "",
            "not a version",
        ] {
            assert_eq!(
                render_for(Some(refused)),
                RENDER_NOT_WRITABLE,
                "{refused:?}"
            );
        }
        // Every other drop-in needs no regular expressions, wherever it goes.
        let other = |version: &str| {
            run_render(RenderWhat::Sudoers {
                kind: "memory".into(),
                user: "spark".into(),
                sudo_version: Some(version.into()),
            })
        };
        assert_eq!(other("sudo-rs 0.2.13"), 0);
        // A broken request is a failure, not a refusal.
        let broken = run_render(RenderWhat::Sudoers {
            kind: "shell".into(),
            user: "spark".into(),
            sudo_version: Some("Sudo version 1.9.15".into()),
        });
        assert_eq!(broken, 1);
    }

    #[tokio::test]
    async fn a_dry_run_plans_the_drop_ins_for_the_sudo_it_is_told_not_this_machines() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        for (version, planned) in [
            ("Sudo version 1.9.15p5\n", true),
            ("sudo-rs 0.2.8\n", false),
        ] {
            let home = tempfile::tempdir().unwrap();
            let mut a = args(&[
                "--control",
                "10.0.0.1:8110",
                "--sudoers",
                "nmcli,memory",
                "--dry-run",
            ]);
            quiet(&mut a);
            let fake = Fake::new(&[]).saying("sudo -V", version);
            let report = run(&a, home.path(), &fake, None).await;
            assert!(report.ok, "{:?}", report.error);
            let text = format!("{:?}", report.steps);
            assert_eq!(text.contains("sudoers-nmcli"), planned, "{version:?}");
            assert!(text.contains("sudoers-memory"));
        }
    }

    #[tokio::test]
    async fn a_sudo_that_cannot_take_the_nmcli_rule_costs_only_that_drop_in() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        for (name, version) in [
            ("old", "Sudo version 1.9.9\n"),
            ("rs", "sudo-rs 0.2.8\n"),
            ("unreadable", ""),
        ] {
            let home = tempfile::tempdir().unwrap();
            // The doctor's repair is strict: it still succeeds, writes what it
            // can, and says the rest as a warning of its own kind.
            let mut a = args(&["--sudoers-only", "--sudoers", "nmcli,memory,tuning"]);
            quiet(&mut a);
            let fake = Fake::new(&[]).saying("sudo -V", version);
            let report = run(&a, home.path(), &fake, None).await;
            assert!(report.ok, "{name}: {:?}", report.error);
            let layout = UserLayout::new(&home.path().display().to_string());
            assert_eq!(
                std::fs::read_to_string(layout.dropins_state_path()).unwrap(),
                "memory\ntuning\n",
                "{name}"
            );
            let calls = fake.calls();
            assert!(calls
                .iter()
                .any(|c| c.contains("mv -T /etc/sudoers.d/.spark-pulse-agent-memory.new")));
            assert!(!calls.iter().any(|c| c.contains("spark-pulse-agent-nmcli")));
            let warned: Vec<_> = report
                .warnings
                .iter()
                .filter(|w| w.dropin.as_deref() == Some("nmcli"))
                .collect();
            assert_eq!(warned.len(), 1, "{name}");
            assert_eq!(warned[0].capability, "sudoers-unsupported");
        }
    }

    #[tokio::test]
    async fn a_node_whose_sudo_is_unusable_installs_without_drop_ins_and_says_so() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let mut a = args(&["--control", "10.0.0.1:8110", "--sudoers", "nmcli"]);
        quiet(&mut a);
        std::env::set_var("SPARK_PULSE_JOIN_BUS_WAIT", "0");
        let runtime = home.path().join("run");
        std::fs::create_dir_all(&runtime).unwrap();
        std::fs::write(runtime.join("bus"), b"").unwrap();
        std::env::set_var("XDG_RUNTIME_DIR", &runtime);
        let fake = Fake::new(&["sudo -n true"]);
        let report = run(&a, home.path(), &fake, None).await;
        assert!(report.ok, "{:?}", report.error);
        assert!(report
            .warnings
            .iter()
            .any(|w| w.message.contains("skipping the sudoers drop-ins")));
        assert!(!fake.calls().iter().any(|c| c.contains("sudoers.d")));
    }

    #[test]
    fn uninstall_removes_the_unit_the_tree_and_the_drop_ins_and_keeps_the_identity() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        std::fs::write(format!("{}/marker", layout.install_root()), b"x").unwrap();
        std::fs::create_dir_all(layout.unit_dir()).unwrap();
        std::fs::write(layout.unit_path(), b"unit").unwrap();
        held_identity(Path::new(&layout.identity_dir()), "node-7", "cGlu");
        record_dropins(&layout); // nmcli and memory, not tuning
        let u = UninstallArgs {
            remove_identity: false,
            sudo_password_stdin: false,
            privileged_only: false,
            dry_run: false,
            json: true,
        };
        let fake = Fake::new(&[]);
        let report = uninstall(&u, &account(home.path()), &fake, None);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.found, Some(true));
        assert_eq!(report.node_id.as_deref(), Some("node-7"));
        assert!(!Path::new(&layout.unit_path()).exists());
        assert!(!Path::new(&layout.install_root()).exists());
        assert!(Path::new(&layout.identity_dir())
            .join("identity.json")
            .exists());
        let calls = fake.calls();
        assert!(calls
            .iter()
            .any(|c| c.contains("systemctl --user disable --now spark-pulse-agent.service")));
        // Only what the agent recorded: tuning was never written by it.
        assert!(calls.iter().any(|c| c.starts_with("sudo -n rm -f")
            && c.contains("/etc/sudoers.d/spark-pulse-agent-nmcli")
            && c.contains("/etc/sudoers.d/spark-pulse-agent-memory")
            && !c.contains("/etc/sudoers.d/spark-pulse-agent-tuning")));
        // And again with the identity wiped.
        std::fs::create_dir_all(layout.install_root()).unwrap();
        let wipe = UninstallArgs {
            remove_identity: true,
            ..u
        };
        let report = uninstall(&wipe, &account(home.path()), &Fake::new(&[]), None);
        assert!(report.ok, "{:?}", report.error);
        assert!(!Path::new(&layout.identity_dir()).exists());
    }

    #[test]
    fn uninstall_on_a_node_with_no_agent_says_so_and_touches_nothing() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let u = UninstallArgs {
            remove_identity: true,
            sudo_password_stdin: false,
            privileged_only: false,
            dry_run: false,
            json: true,
        };
        let fake = Fake::new(&[]);
        let report = uninstall(&u, &account(home.path()), &fake, None);
        assert!(report.ok);
        assert_eq!(report.found, Some(false));
        assert!(fake.calls().is_empty());
    }

    #[test]
    fn uninstall_leaves_the_drop_ins_and_warns_when_sudo_cannot_be_used() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        record_dropins(&layout);
        let u = UninstallArgs {
            remove_identity: false,
            sudo_password_stdin: false,
            privileged_only: false,
            dry_run: false,
            json: true,
        };
        let fake = Fake::new(&["sudo -n true"]);
        let report = uninstall(&u, &account(home.path()), &fake, None);
        assert!(report.ok, "{:?}", report.error);
        assert!(report
            .warnings
            .iter()
            .any(|w| w.message.contains("left in place")));
        assert!(!fake.calls().iter().any(|c| c.contains("rm -f")));
    }

    #[test]
    fn uninstall_with_only_a_state_record_still_removes_the_recorded_drop_ins() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        // The unit and the tree are gone; the NOPASSWD rules are not.
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        record_dropins(&layout);
        let fake = Fake::new(&[]);
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &fake,
            None,
        );
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.found, Some(false));
        assert!(fake.calls().iter().any(|c| c.starts_with("sudo -n rm -f")
            && c.contains("/etc/sudoers.d/spark-pulse-agent-nmcli")));
        assert!(!Path::new(&layout.dropins_state_path()).exists());
    }

    fn quiet_uninstall(remove_identity: bool, privileged_only: bool) -> UninstallArgs {
        UninstallArgs {
            remove_identity,
            sudo_password_stdin: false,
            privileged_only,
            dry_run: false,
            json: true,
        }
    }

    #[test]
    fn a_half_removed_node_still_has_its_identity_wiped_and_says_it_did() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        held_identity(Path::new(&layout.identity_dir()), "node-9", "cGlu");
        let fake = Fake::new(&[]);
        let report = uninstall(
            &quiet_uninstall(true, false),
            &account(home.path()),
            &fake,
            None,
        );
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.found, Some(false));
        assert_eq!(report.removed_identity, Some(true));
        assert!(!Path::new(&layout.identity_dir()).exists());
        assert!(
            fake.calls().is_empty(),
            "no unit, no drop-ins: nothing to ask sudo"
        );
    }

    #[test]
    fn nothing_found_and_nothing_wiped_reports_no_identity_removed() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let report = uninstall(
            &quiet_uninstall(true, false),
            &account(home.path()),
            &Fake::new(&[]),
            None,
        );
        assert_eq!(report.removed_identity, Some(false));
    }

    #[test]
    fn a_kept_identity_is_reported_as_not_removed() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        held_identity(Path::new(&layout.identity_dir()), "node-9", "cGlu");
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &Fake::new(&[]),
            None,
        );
        assert_eq!(report.removed_identity, Some(false));
        assert!(Path::new(&layout.identity_dir()).exists());
    }

    #[test]
    fn a_sudo_that_wants_a_password_is_pending_and_a_second_pass_finishes_it() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        record_dropins(&layout);
        let first = Fake::new(&["sudo -n true"]);
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &first,
            None,
        );
        assert!(report.ok);
        assert_eq!(report.sudo_pending, Some(true));
        assert_eq!(report.dropins.as_deref(), Some("present"));
        assert!(report.warnings.iter().any(|w| w.capability == "sudoers"));
        // The tree is gone; the second pass is the privileged part alone.
        let second = Fake::new(&[]);
        let report = uninstall(
            &quiet_uninstall(false, true),
            &account(home.path()),
            &second,
            Some("pw".into()),
        );
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.sudo_pending, Some(false));
        let calls = second.calls();
        assert!(!calls.iter().any(|c| c.contains("systemctl --user")));
        assert!(calls.iter().any(|c| c.contains("sudo -S -p  rm -f")));
    }

    #[test]
    fn a_system_unit_from_an_older_control_plane_is_removed_through_sudo() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        struct System(Fake);
        impl Runner for System {
            fn run(&self, argv: &[String]) -> Result<Outcome> {
                self.0.run(argv)
            }
            fn interactive(&self, argv: &[String]) -> Result<bool> {
                self.0.interactive(argv)
            }
            fn presence(&self, path: &Path) -> Presence {
                if path == Path::new(SYSTEM_UNIT) || path == Path::new(SYSTEM_ROOT) {
                    Presence::Present
                } else {
                    Presence::Absent
                }
            }
        }
        let home = tempfile::tempdir().unwrap();
        let runner = System(Fake::new(&[]));
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &runner,
            None,
        );
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.found, Some(true));
        let calls = runner.0.calls();
        for expected in [
            "sudo -n systemctl disable --now spark-pulse-agent.service",
            "sudo -n rm -rf /etc/systemd/system/spark-pulse-agent.service",
            "sudo -n rm -rf /opt/spark-pulse/agent",
        ] {
            assert!(calls.iter().any(|c| c == expected), "{expected}: {calls:?}");
        }
        // Drop-ins are known absent, so nothing else is removed.
        assert!(!calls.iter().any(|c| c.contains("rm -f")));
    }

    #[test]
    fn a_run_step_carries_its_exit_status() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &Fake::new(&[]),
            None,
        );
        assert!(report
            .steps
            .iter()
            .any(|s| s.action == "run" && s.status == Some(0)));
    }

    fn record_dropins(layout: &UserLayout) {
        let state = PathBuf::from(layout.dropins_state_path());
        std::fs::create_dir_all(state.parent().unwrap()).unwrap();
        std::fs::write(&state, "nmcli\nmemory\n").unwrap();
    }

    #[test]
    fn drop_ins_nobody_recorded_are_never_worth_a_password() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &Fake::new(&["sudo -n true"]),
            None,
        );
        assert!(report.ok);
        assert_eq!(report.dropins.as_deref(), Some("unknown"));
        assert_eq!(report.sudo_pending, Some(false));
        assert!(report.warnings.is_empty());
    }

    #[test]
    fn unknown_drop_ins_are_not_removed_even_with_a_working_sudo() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        let fake = Fake::new(&[]);
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &fake,
            None,
        );
        assert!(report.ok);
        assert_eq!(report.dropins.as_deref(), Some("unknown"));
        assert!(
            !fake.calls().iter().any(|c| c.contains("sudoers.d")),
            "{:?}",
            fake.calls()
        );
    }

    #[test]
    fn removing_the_drop_ins_removes_the_record_of_them() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let home = tempfile::tempdir().unwrap();
        let layout = UserLayout::new(&home.path().display().to_string());
        std::fs::create_dir_all(layout.install_root()).unwrap();
        record_dropins(&layout);
        let report = uninstall(
            &quiet_uninstall(false, false),
            &account(home.path()),
            &Fake::new(&[]),
            None,
        );
        assert!(report.ok, "{:?}", report.error);
        assert!(!Path::new(&layout.dropins_state_path()).exists());
    }

    #[test]
    fn a_system_install_names_its_node_so_the_ledger_can_forget_it() {
        let _env = ENV.lock().unwrap_or_else(|e| e.into_inner());
        struct System(Fake);
        impl Runner for System {
            fn run(&self, argv: &[String]) -> Result<Outcome> {
                self.0.run(argv)
            }
            fn interactive(&self, argv: &[String]) -> Result<bool> {
                self.0.interactive(argv)
            }
            fn presence(&self, path: &Path) -> Presence {
                if path == Path::new(SYSTEM_UNIT) || path == Path::new(SYSTEM_IDENTITY) {
                    Presence::Present
                } else {
                    Presence::Absent
                }
            }
        }
        let home = tempfile::tempdir().unwrap();
        let runner = System(Fake::new(&[]).saying("cat", "{\"node_id\": \"sys-node-3\"}"));
        let report = uninstall(
            &quiet_uninstall(true, false),
            &account(home.path()),
            &runner,
            None,
        );
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.node_id.as_deref(), Some("sys-node-3"));
        assert_eq!(report.removed_identity, Some(true));
        assert!(runner
            .0
            .calls()
            .iter()
            .any(|c| c == "sudo -n rm -rf /var/lib/spark-pulse/agent"));
    }
}
