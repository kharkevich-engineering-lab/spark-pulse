//! `spark-pulse-agent install-helper` (#361): installing the privileged
//! helper's root services.
//!
//! The helper runs as root, so it is installed the way the agent is not: the
//! agent is the operator's and unpacks into a tree that operator owns, while a
//! root service must never execute a binary the operator's account can
//! replace. Everything this module puts down is therefore root-owned, and the
//! one thing it hands to the agent user is the staging directory the signed
//! update will use.
//!
//! **One input, one decision, one executor.** The input is the agent bundle
//! (`--bundle FILE`, held to `--bundle-sha256`): the helper binary, its unit
//! and config templates and the version the build recorded. The file is read
//! once, into memory, and hashed there, so nothing the operator can write is
//! read twice. [`plan`] is pure: from the bundle and the account it renders
//! every file and its digest. [`assess`] is pure too: from the plan and the
//! [`Facts`] read off the machine it decides `unchanged` or `install` (and why),
//! refuses a downgrade unless `--force`, and runs the safety check. The
//! executor ([`Installer`]) runs as root and writes through the standard
//! library: from a login user the command re-runs itself under `sudo` first, so
//! a peer over SSH, the control node and a join all reach the same code.
//!
//! **Check before enabling.** The units are written, then [`unsafe_paths`] is
//! asked whether anything the helper executes or reads, or any directory above
//! it, could be replaced by the agent user, and only then are the sockets
//! enabled. A failed check puts back what the previous helper had (config,
//! units, the version record, then the link) and leaves the helper disabled.
//! **Parents are checked before anything is written**: a replaceable
//! directory means nothing is written and a running helper is left as it was.
//!
//! **Restarting goes through the sockets** (#367, #374). After the files
//! change, the sockets and services are stopped in one command, each service is
//! waited on until it is no longer active (a socket started while its service
//! is still stopping is refused), only the sockets are started, and then each
//! unit is asked a `Hello` as the agent user, because the helper answers no one
//! else. A service restarted beside its socket starts with no inherited
//! descriptor and cannot bind. Every helper unit restarts, not only the ones
//! whose file changed.
//!
//! **On a Mac** (#532) the helper is one LaunchDaemon, [`MAC_JOB`]: launchd
//! opens its socket for the agent's uid alone, so there is no unit beside it.
//! The bundle's systemd templates are not used there. The files, the checks and
//! the rollback are the same; only the service manager's words differ.
//!
//! It never installs by itself: a stopped or absent helper is a finding, and
//! the signed update is a separate path.

use std::collections::{BTreeMap, BTreeSet};
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use clap::Args;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::install::{
    argv, check_sudo, hex, parse_bundle_info, passwd_by_name, sudo_prefix, Account, Outcome,
    Runner, SystemRunner,
};
use crate::render::{plist_text, valid_username, Platform};

/// The shipped binary's path: the units' `ExecStart=`, a symlink to the
/// versioned file beside it.
pub const BINARY: &str = spark_pulse_helper::INSTALLED_BINARY;
pub const CONFIG_PATH: &str = "/etc/spark-pulse/helper.toml";
/// The shipped version, written by the install (root, 0644) from the file the
/// build left beside the helper: the downgrade check compares two *files*, and
/// no helper binary is ever executed to learn a version.
pub const VERSION_PATH: &str = "/etc/spark-pulse/helper.version";
pub const UNIT_DIR: &str = "/etc/systemd/system";
/// The Mac's one helper job, and its plist's name without `.plist`.
pub const MAC_JOB: &str = "com.sparkpulse.helper.actions";
pub const MAC_PLIST: &str = "com.sparkpulse.helper.actions.plist";
pub const MAC_UNIT_DIR: &str = "/Library/LaunchDaemons";
/// Where the agent looks for the `actions` unit on a Mac.
pub const MAC_SOCKET: &str = "/var/run/spark-pulse-actions/actions.sock";
/// Owned by the agent user, mode 0700: where a candidate helper is staged.
pub const STAGE_DIR: &str = "/var/lib/spark-pulse/helper-stage";
pub const STATE_DIR: &str = "/var/lib/spark-pulse";

/// Said by every install that writes the switch `true` (#356).
pub const UNSIGNED_NOTICE: &str = "helper updates are unsigned until release signing lands; set allow_unsigned_updates = false in /etc/spark-pulse/helper.toml to require a reinstall instead";

const SENTINEL_UID: &str = "4294967294";
const SENTINEL_GROUP: &str = "SPARKPULSE_AGENT_GROUP";
const SENTINEL_HOME: &str = "/SPARKPULSE_AGENT_HOME";

/// The largest bundle read into memory.
const MAX_BUNDLE: u64 = 512 * 1024 * 1024;

// ── Arguments ───────────────────────────────────────────────────────────────

#[derive(Debug, Args, Clone, Default)]
pub struct InstallHelperArgs {
    /// The account the agent runs as (default: the invoking user, or
    /// `$SUDO_USER` when run as root). The helper answers exactly one uid.
    #[arg(long, value_name = "NAME")]
    pub agent_user: Option<String>,

    /// Reinstall regardless: replaces a newer helper and an identical one, with
    /// no check of the old one. The compromise-recovery path.
    #[arg(long)]
    pub force: bool,

    /// The agent bundle (`.tar.gz`) carrying the helper and its templates.
    #[arg(long, value_name = "FILE")]
    pub bundle: Option<PathBuf>,

    /// SHA-256 of the bundle: the control plane computed it, and the file is
    /// held to it after it is read.
    #[arg(long, value_name = "HEX")]
    pub bundle_sha256: Option<String>,

    /// Read the sudo password from the first line of stdin and feed it to
    /// `sudo -S`, for a node whose sudo asks for one.
    #[arg(long)]
    pub sudo_password_stdin: bool,

    /// Say what would change and write nothing.
    #[arg(long)]
    pub dry_run: bool,

    /// Print the report as JSON on stdout.
    #[arg(long)]
    pub json: bool,

    /// Ask each helper unit a `Hello` as this user and print the answers as
    /// JSON. What the installer runs as the agent user to check the units.
    #[arg(long, hide = true)]
    pub answer_check: bool,
}

// ── The report ──────────────────────────────────────────────────────────────

/// What one `install-helper` run says. `status` is `installed` · `unchanged` ·
/// `skipped` · `failed`, or `dry_run` when nothing was to be written.
#[derive(Debug, Default, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct HelperReport {
    pub ok: bool,
    pub status: String,
    pub reason: String,
    pub dry_run: bool,
    /// For a dry run: `unchanged` or `install`.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub action: String,
    /// Why an install is needed (a dry run, and the log of a real one).
    #[serde(default)]
    pub reasons: Vec<String>,
    pub version: String,
    pub sha256: String,
    #[serde(default)]
    pub steps: Vec<String>,
    /// A concession the install made (a downgrade check it had to skip).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
    /// What the operator should read (updates are unsigned).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub notices: Vec<String>,
    /// `downgrade` · `invalid_switch` · `unsafe` · `stage_mismatch`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refused: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub answers: Vec<UnitAnswer>,
}

/// Whether one helper unit answered a `Hello` after the restart.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct UnitAnswer {
    pub unit: String,
    pub answered: bool,
    pub detail: String,
}

/// A refusal with a name a caller can act on.
#[derive(Debug)]
pub struct Refused {
    pub kind: &'static str,
    pub message: String,
    /// Nothing was written (`skipped`), or something was (`failed`).
    pub skipped: bool,
}

impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for Refused {}

fn refused(kind: &'static str, skipped: bool, message: String) -> anyhow::Error {
    anyhow::Error::new(Refused {
        kind,
        message,
        skipped,
    })
}

// ── Versions ────────────────────────────────────────────────────────────────

/// `(numbers, phase)`; a release is phase `(4, 0)`, above every pre-release.
pub type Version = (Vec<u64>, (u8, u64));

const PHASES: [(&str, u8); 9] = [
    ("preview", 3),
    ("alpha", 1),
    ("beta", 2),
    ("pre", 3),
    ("dev", 0),
    ("rc", 3),
    ("a", 1),
    ("b", 2),
    ("c", 3),
];

/// `(numbers, phase)` of the first whitespace-separated field of `text` that is
/// a whole version (`spark-pulse-helper 2.9.1` reads `2.9.1`), semver or PEP
/// 440, or `None` when no field is. `2.6.0.dev3`, `2.6.0rc1` and `2.6.0-rc.1`
/// are pre-releases below `2.6.0`.
pub fn parse_version(text: &str) -> Option<Version> {
    text.split_whitespace().find_map(parse_token)
}

fn parse_token(word: &str) -> Option<Version> {
    let word = word.strip_prefix(['v', 'V']).unwrap_or(word);
    let bytes = word.as_bytes();
    let mut index = 0;
    let mut numbers = Vec::new();
    loop {
        let start = index;
        while index < bytes.len() && bytes[index].is_ascii_digit() {
            index += 1;
        }
        if start == index {
            return None;
        }
        numbers.push(word[start..index].parse::<u64>().ok()?);
        if index + 1 < bytes.len() && bytes[index] == b'.' && bytes[index + 1].is_ascii_digit() {
            index += 1;
        } else {
            break;
        }
    }
    let rest = &word[index..];
    // The build metadata after a `+` is ignored, but must be well formed.
    let (rest, build) = match rest.split_once('+') {
        Some((before, after)) => (before, Some(after)),
        None => (rest, None),
    };
    if let Some(build) = build {
        if build.is_empty()
            || !build
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-')
        {
            return None;
        }
    }
    if rest.is_empty() {
        return Some((numbers, (4, 0)));
    }
    let lowered = rest.to_ascii_lowercase();
    let tail = lowered.strip_prefix(['.', '-']).unwrap_or(&lowered);
    for (name, rank) in PHASES {
        let Some(after) = tail.strip_prefix(name) else {
            continue;
        };
        let after = after.strip_prefix(['.', '-']).unwrap_or(after);
        if after.is_empty() {
            return Some((numbers, (rank, 0)));
        }
        if after.bytes().all(|b| b.is_ascii_digit()) {
            return Some((numbers, (rank, after.parse().ok()?)));
        }
    }
    None
}

/// Whether replacing `installed` (its recorded version) with `shipped` would go
/// backwards. Numbers are padded to one length, so `2.9` and `2.9.0` are the
/// same version, and a pre-release is below its release. Unknown either side is
/// never a refusal.
pub fn refuses_downgrade(installed: &str, shipped: &str) -> bool {
    let (Some(have), Some(want)) = (parse_version(installed), parse_version(shipped)) else {
        return false;
    };
    let width = have.0.len().max(want.0.len());
    let padded = |v: &Version| {
        let mut numbers = v.0.clone();
        numbers.resize(width, 0);
        (numbers, v.1)
    };
    padded(&have) > padded(&want)
}

// ── The bundle ──────────────────────────────────────────────────────────────

/// What the helper install reads out of a bundle.
#[derive(Debug)]
pub struct Parts {
    pub helper: Vec<u8>,
    pub helper_sha256: String,
    pub helper_version: String,
    /// Template name (`spark-pulse-helper.socket`, `helper.toml`) to its text.
    pub templates: BTreeMap<String, String>,
}

/// Read the helper, its templates and the manifest out of the bundle's bytes,
/// without unpacking anything.
pub fn read_parts(data: &[u8]) -> Result<Parts> {
    let mut archive = tar::Archive::new(flate2::read::GzDecoder::new(data));
    let mut helper = None;
    let mut manifest = None;
    let mut templates = BTreeMap::new();
    for entry in archive
        .entries()
        .context("the agent bundle did not unpack")?
    {
        let entry = entry.context("the agent bundle did not unpack")?;
        let path = entry.path()?.display().to_string();
        let name = path.trim_start_matches("./");
        let read = |mut entry: tar::Entry<'_, _>| -> Result<Vec<u8>> {
            let mut bytes = Vec::new();
            entry.by_ref().take(MAX_BUNDLE).read_to_end(&mut bytes)?;
            Ok(bytes)
        };
        if name == "bin/spark-pulse-helper" {
            helper = Some(read(entry)?);
        } else if name == "BUNDLE.json" {
            manifest = Some(String::from_utf8(read(entry)?).context("BUNDLE.json is not text")?);
        } else if let Some(template) = name
            .strip_prefix("helper/")
            .and_then(|n| n.strip_suffix(".in"))
        {
            if !template.contains('/') {
                templates.insert(
                    template.to_string(),
                    String::from_utf8(read(entry)?).context("a helper template is not text")?,
                );
            }
        }
    }
    let Some(helper) = helper else {
        bail!("the agent bundle carries no helper for this platform");
    };
    let manifest = manifest.ok_or_else(|| anyhow!("the agent bundle is missing BUNDLE.json"))?;
    let info = parse_bundle_info(&manifest)?;
    if info.helper_sha256.is_empty() {
        bail!("the agent bundle names no helper digest");
    }
    if hex(&Sha256::digest(&helper)) != info.helper_sha256 {
        bail!("the helper does not match the digest the bundle names");
    }
    if !templates.contains_key("helper.toml") {
        bail!("the agent bundle is missing helper/helper.toml.in");
    }
    Ok(Parts {
        helper,
        helper_sha256: info.helper_sha256,
        helper_version: info.helper_version,
        templates,
    })
}

// ── The plan ────────────────────────────────────────────────────────────────

/// Everything an install writes, rendered for one agent account.
#[derive(Debug, Clone)]
pub struct Plan {
    pub platform: Platform,
    pub user: String,
    pub group: String,
    pub uid: u32,
    pub gid: u32,
    pub version: String,
    pub sha256: String,
    pub helper: Vec<u8>,
    /// `helper.toml`, with root's switch kept as the node has it.
    pub config: String,
    /// Unit name to text.
    pub units: BTreeMap<String, String>,
}

fn word_safe(value: &str) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

/// Render the plan for `account` from the bundle's `parts` (pure).
pub fn plan(parts: &Parts, account: &Account, gid: u32) -> Result<Plan> {
    if !valid_username(&account.user) {
        bail!("{:?} is not an account name a unit can carry", account.user);
    }
    if !word_safe(&account.group) {
        bail!("{:?} is not a group a socket unit can name", account.group);
    }
    if !crate::install::helper_home_safe(&account.home) || !account.home.starts_with('/') {
        bail!(
            "the home directory {:?} cannot be written into the helper's units (no whitespace, ':', '%', '$' or quotes)",
            account.home
        );
    }
    let fill = |text: &str| {
        text.replace(SENTINEL_UID, &account.uid.to_string())
            .replace(SENTINEL_GROUP, &account.group)
            .replace(SENTINEL_HOME, &account.home)
    };
    let mut units = BTreeMap::new();
    if account.platform == Platform::Mac {
        units.insert(MAC_PLIST.to_string(), mac_plist(account.uid)?);
    } else {
        for (name, text) in &parts.templates {
            if name.ends_with(".socket") || name.ends_with(".service") {
                units.insert(name.clone(), fill(text));
            }
        }
        if !units.keys().any(|n| n.ends_with(".socket")) {
            bail!("the agent bundle carries no helper units");
        }
        if !units.keys().any(|n| n.ends_with(".service")) {
            bail!("the agent bundle carries no helper services");
        }
    }
    let config = fill(&parts.templates["helper.toml"]);
    Ok(Plan {
        platform: account.platform,
        user: account.user.clone(),
        group: account.group.clone(),
        uid: account.uid,
        gid,
        version: parts.helper_version.trim().to_string(),
        sha256: parts.helper_sha256.clone(),
        helper: parts.helper.clone(),
        config,
        units,
    })
}

/// The Mac's LaunchDaemon. launchd opens the socket, mode 0600 and the agent's,
/// and `RunAtLoad` starts the helper at boot, where it applies the recorded GPU
/// limit again.
fn mac_plist(uid: u32) -> Result<String> {
    Ok(format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>{MAC_JOB}</string>
	<key>ProgramArguments</key>
	<array>
		<string>{binary}</string>
		<string>actions</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>Sockets</key>
	<dict>
		<key>Listener</key>
		<dict>
			<key>SockPathName</key>
			<string>{socket}</string>
			<key>SockPathOwner</key>
			<integer>{uid}</integer>
			<key>SockPathGroup</key>
			<integer>0</integer>
			<key>SockPathMode</key>
			<integer>384</integer>
		</dict>
	</dict>
</dict>
</plist>
"#,
        binary = plist_text("the helper's path", BINARY)?,
        socket = MAC_SOCKET,
    ))
}

impl Plan {
    pub fn unit_dir(&self) -> &'static str {
        match self.platform {
            Platform::Linux => UNIT_DIR,
            Platform::Mac => MAC_UNIT_DIR,
        }
    }

    pub fn sha12(&self) -> &str {
        &self.sha256[..12]
    }

    pub fn versioned_name(&self) -> String {
        format!("spark-pulse-helper-{}", self.sha12())
    }

    pub fn versioned_path(&self) -> String {
        format!("{BINARY}-{}", self.sha12())
    }

    /// What listens. A Mac's one job is both its socket and its service.
    pub fn sockets(&self) -> Vec<String> {
        self.units
            .keys()
            .filter(|n| n.ends_with(".socket") || *n == MAC_PLIST)
            .cloned()
            .collect()
    }

    pub fn services(&self) -> Vec<String> {
        self.units
            .keys()
            .filter(|n| n.ends_with(".service") || *n == MAC_PLIST)
            .cloned()
            .collect()
    }

    /// The files an install replaces whose previous content is kept.
    pub fn tracked(&self) -> Vec<String> {
        let mut paths = vec![CONFIG_PATH.to_string(), VERSION_PATH.to_string()];
        paths.extend(
            self.units
                .keys()
                .map(|n| format!("{}/{n}", self.unit_dir())),
        );
        paths
    }

    fn binary_dir() -> &'static str {
        Path::new(BINARY)
            .parent()
            .and_then(|p| p.to_str())
            .unwrap_or("/")
    }

    fn config_dir() -> &'static str {
        Path::new(CONFIG_PATH)
            .parent()
            .and_then(|p| p.to_str())
            .unwrap_or("/")
    }

    /// Every path whose replacement by the agent user would give it root: the
    /// files, the directories they are in, and every parent up to `/`.
    pub fn checked_paths(&self) -> Vec<String> {
        let mut files = vec![
            BINARY.to_string(),
            self.versioned_path(),
            CONFIG_PATH.to_string(),
        ];
        if !self.version.is_empty() {
            files.push(VERSION_PATH.to_string());
        }
        files.extend(
            self.units
                .keys()
                .map(|n| format!("{}/{n}", self.unit_dir())),
        );
        let mut found: Vec<String> = Vec::new();
        let mut add = |path: String| {
            if !found.contains(&path) {
                found.push(path);
            }
        };
        for file in files {
            add(file);
        }
        for start in [
            Self::binary_dir(),
            Self::config_dir(),
            self.unit_dir(),
            STATE_DIR,
        ] {
            for ancestor in Path::new(start).ancestors() {
                add(ancestor.display().to_string());
            }
        }
        found
    }

    pub fn stat_targets(&self) -> Vec<String> {
        let mut paths = self.checked_paths();
        paths.push(STAGE_DIR.to_string());
        paths
    }

    /// The directories the install writes into that it does *not* itself
    /// create or repair as root, and every ancestor of the ones it does.
    pub fn preflight_paths(&self) -> Vec<String> {
        let mut found: Vec<String> = Vec::new();
        let mut add = |path: &Path| {
            let text = path.display().to_string();
            if !found.contains(&text) {
                found.push(text);
            }
        };
        for own in [Self::binary_dir(), Self::config_dir(), STATE_DIR] {
            for parent in Path::new(own).ancestors().skip(1) {
                add(parent);
            }
        }
        for dir in Path::new(self.unit_dir()).ancestors() {
            add(dir);
        }
        found
    }

    /// Versioned helper binaries to remove after a successful install: every
    /// `spark-pulse-helper-<sha12>` but the current one and the one the link
    /// pointed at before (the last known-good). Pure.
    pub fn stale_binaries(&self, names: &[String], previous_link: &str) -> Vec<String> {
        let current = self.versioned_name();
        let mut stale: Vec<String> = names
            .iter()
            .filter(|n| is_versioned(n) && **n != current && n.as_str() != previous_link)
            .map(|n| format!("{}/{n}", Self::binary_dir()))
            .collect();
        stale.sort();
        stale
    }
}

/// `spark-pulse-helper-` and twelve lowercase hex digits, and nothing else.
fn is_versioned(name: &str) -> bool {
    name.strip_prefix("spark-pulse-helper-")
        .is_some_and(|tail| {
            tail.len() == 12 && tail.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        })
}

// ── The switch ──────────────────────────────────────────────────────────────

/// `plan` with root's switch kept as the node has it: a node whose
/// `helper.toml` says `allow_unsigned_updates = false` keeps it `false` through
/// a reinstall, because only root turns it back on (#356). Any other state
/// installs the default. A line that is neither `true` nor `false` is refused,
/// never replaced.
pub fn with_existing_switch(mut plan: Plan, existing: Option<&str>) -> Result<Plan> {
    if let Some(existing) = existing {
        plan.config = crate::install::keep_helper_switch(existing, &plan.config, CONFIG_PATH)
            .map_err(|error| refused("invalid_switch", true, format!("{error:#}")))?;
    }
    Ok(plan)
}

/// Whether the config text installs the switch as `true`.
fn switch_on(config: &str) -> bool {
    config.lines().any(|line| {
        let line = line.split('#').next().unwrap_or("");
        line.split_once('=')
            .is_some_and(|(k, v)| k.trim() == "allow_unsigned_updates" && v.trim() == "true")
    })
}

// ── What is on a machine, and what to do about it ───────────────────────────

/// `path -> (mode, uid, gid)`; `None` for a path that could not be read.
pub type Stats = BTreeMap<String, Option<(u32, u32, u32)>>;

#[derive(Debug, Default)]
pub struct Facts {
    pub link: String,
    pub config: Option<String>,
    pub units: BTreeMap<String, Option<String>>,
    /// The text of `helper.version`; empty when unrecorded.
    pub recorded_version: String,
    /// Socket name to (enabled, active).
    pub sockets: BTreeMap<String, (bool, bool)>,
    pub stats: Stats,
    pub agent_gids: BTreeSet<u32>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Decision {
    /// `unchanged` or `install`.
    pub action: &'static str,
    pub reasons: Vec<String>,
    pub notes: Vec<String>,
}

/// Reasons the install is unsafe, from `path -> (mode, uid, gid)`. Pure.
///
/// Every checked path must be root's (`root_uid`). Other-writable is always
/// unsafe; group-writable only if the agent user is in that group, so the usual
/// `root:staff` 0775 directory is not a false alarm. A path that could not be
/// read is a failure naming it. The staging directory must be the agent's own
/// at 0700.
pub fn unsafe_paths(
    plan: &Plan,
    stats: &Stats,
    gids: &BTreeSet<u32>,
    root_uid: u32,
) -> Vec<String> {
    let mut problems = Vec::new();
    for path in plan.checked_paths() {
        match stats.get(&path).copied().flatten() {
            None => problems.push(format!("{path} is missing or could not be inspected")),
            Some(found) => {
                if let Some(problem) = replaceable(plan, &path, found, gids, root_uid) {
                    problems.push(problem);
                }
            }
        }
    }
    match stats.get(STAGE_DIR).copied().flatten() {
        Some((mode, uid, _)) if mode == 0o700 && uid == plan.uid => {}
        _ => problems.push(format!("{STAGE_DIR} is not the agent's own at mode 0700")),
    }
    problems
}

fn replaceable(
    plan: &Plan,
    path: &str,
    (mode, uid, gid): (u32, u32, u32),
    gids: &BTreeSet<u32>,
    root_uid: u32,
) -> Option<String> {
    if uid != root_uid {
        Some(format!("{path} is owned by uid {uid}, not root"))
    } else if mode & 0o002 != 0 {
        Some(format!("{path} is other-writable (mode {mode:o})"))
    } else if mode & 0o020 != 0 && gids.contains(&gid) {
        Some(format!(
            "{path} is writable by group {gid}, which {} is in (mode {mode:o})",
            plan.user
        ))
    } else {
        None
    }
}

/// Reasons to write *nothing*: a directory the install writes into, or one of
/// their ancestors, that the agent user could replace. A path that does not
/// exist yet is skipped (the install creates it as root).
pub fn unsafe_before_writing(
    plan: &Plan,
    stats: &Stats,
    gids: &BTreeSet<u32>,
    root_uid: u32,
) -> Vec<String> {
    plan.preflight_paths()
        .iter()
        .filter_map(|path| {
            let found = stats.get(path).copied().flatten()?;
            replaceable(plan, path, found, gids, root_uid)
        })
        .collect()
}

/// The one decision. Refuses a downgrade unless `force`. Otherwise `unchanged`
/// only when the helper is installed, current *and* healthy: the versioned
/// binary present, the sockets enabled and active, the staging directory right
/// and the safety check passing. Anything less is an `install`, which repairs
/// it.
pub fn assess(plan: &Plan, facts: &Facts, force: bool, root_uid: u32) -> Result<Decision> {
    let recorded = facts.recorded_version.trim();
    if !force && !facts.link.is_empty() && refuses_downgrade(recorded, &plan.version) {
        return Err(refused(
            "downgrade",
            true,
            format!(
                "the installed helper ({recorded}) is newer than {}; `--force` replaces it",
                plan.version
            ),
        ));
    }
    if !force && !facts.link.is_empty() && plan.version.is_empty() && !recorded.is_empty() {
        // The record is never wiped because a bundle lacks a version: what it
        // says is the only evidence of what is installed.
        return Err(refused(
            "unversioned",
            true,
            format!(
                "this bundle names no helper version and the node records {recorded}; the record is kept. `--force` replaces the helper regardless"
            ),
        ));
    }
    let mut notes = Vec::new();
    if !force && !facts.link.is_empty() {
        if recorded.is_empty() {
            notes.push("downgrade check skipped: no recorded version on the node".to_string());
        } else if parse_version(recorded).is_none() {
            notes.push(format!(
                "downgrade check skipped: the recorded version {recorded:?} is not a version"
            ));
        } else if plan.version.is_empty() {
            notes.push("downgrade check skipped: shipped version unknown".to_string());
        } else if parse_version(&plan.version).is_none() {
            notes.push(format!(
                "downgrade check skipped: the shipped version {:?} is not a version",
                plan.version
            ));
        }
    }
    if force {
        return Ok(Decision {
            action: "install",
            reasons: vec!["--force: reinstalling with no checks of the old one".to_string()],
            notes,
        });
    }
    if facts.link.is_empty() {
        return Ok(Decision {
            action: "install",
            reasons: vec!["the helper is not installed".to_string()],
            notes,
        });
    }
    let mut reasons = Vec::new();
    if !plan.version.is_empty() && recorded != plan.version {
        reasons.push(format!("{VERSION_PATH} does not record {}", plan.version));
    }
    if facts.link != plan.versioned_name() {
        reasons.push(format!("the installed binary is not {}", plan.sha12()));
    }
    if facts.config.as_deref() != Some(plan.config.as_str()) {
        reasons.push("helper.toml differs (a different agent uid?)".to_string());
    }
    for (name, text) in &plan.units {
        if facts.units.get(name).and_then(|t| t.as_deref()) != Some(text.as_str()) {
            reasons.push(format!("{name} differs"));
        }
    }
    for name in plan.sockets() {
        if facts.sockets.get(&name) != Some(&(true, true)) {
            reasons.push(format!("{name} is not enabled and active"));
        }
    }
    reasons.extend(unsafe_paths(
        plan,
        &facts.stats,
        &facts.agent_gids,
        root_uid,
    ));
    Ok(Decision {
        action: if reasons.is_empty() {
            "unchanged"
        } else {
            "install"
        },
        reasons,
        notes,
    })
}

// ── Where things are ────────────────────────────────────────────────────────

/// Maps the absolute paths above onto a machine: `/` on a real one, a scratch
/// directory in a test, with the uid and gid that stand for root there.
#[derive(Debug, Clone)]
pub struct Layout {
    root: PathBuf,
    pub root_uid: u32,
    pub root_gid: u32,
}

impl Layout {
    pub fn system() -> Self {
        Self {
            root: PathBuf::from("/"),
            root_uid: 0,
            root_gid: 0,
        }
    }

    pub fn scratch(root: &Path, root_uid: u32, root_gid: u32) -> Self {
        Self {
            root: root.to_path_buf(),
            root_uid,
            root_gid,
        }
    }

    pub fn at(&self, absolute: &str) -> PathBuf {
        if self.root == Path::new("/") {
            PathBuf::from(absolute)
        } else {
            self.root.join(absolute.trim_start_matches('/'))
        }
    }
}

fn stat_of(path: &Path) -> Option<(u32, u32, u32)> {
    let meta = std::fs::metadata(path).ok()?;
    Some((meta.mode() & 0o7777, meta.uid(), meta.gid()))
}

fn read_text(path: &Path) -> Option<String> {
    std::fs::read_to_string(path).ok()
}

/// The groups `user` belongs to, its primary one included.
fn groups_of(user: &str, gid: u32) -> BTreeSet<u32> {
    let Ok(name) = std::ffi::CString::new(user) else {
        return BTreeSet::from([gid]);
    };
    let mut count: libc::c_int = 32;
    loop {
        let mut buffer = vec![0 as libc::gid_t; count as usize];
        let mut size = count;
        // SAFETY: the buffer holds `size` entries.
        let got = unsafe {
            libc::getgrouplist(
                name.as_ptr(),
                gid as _,
                buffer.as_mut_ptr() as *mut _,
                &mut size,
            )
        };
        if got >= 0 {
            buffer.truncate(size as usize);
            let mut found: BTreeSet<u32> = buffer.into_iter().collect();
            found.insert(gid);
            return found;
        }
        if size <= count {
            return BTreeSet::from([gid]);
        }
        count = size;
    }
}

/// Read this machine's helper facts, unprivileged.
pub fn gather(layout: &Layout, plan: &Plan, runner: &dyn Runner) -> Facts {
    let mut facts = Facts {
        link: std::fs::read_link(layout.at(BINARY))
            .ok()
            .map(|t| t.display().to_string())
            .unwrap_or_default(),
        config: read_text(&layout.at(CONFIG_PATH)),
        recorded_version: read_text(&layout.at(VERSION_PATH))
            .map(|t| t.trim().to_string())
            .unwrap_or_default(),
        agent_gids: groups_of(&plan.user, plan.gid),
        ..Default::default()
    };
    for name in plan.units.keys() {
        facts.units.insert(
            name.clone(),
            read_text(&layout.at(&format!("{}/{name}", plan.unit_dir()))),
        );
    }
    if plan.platform == Platform::Mac {
        facts.sockets.insert(
            MAC_PLIST.to_string(),
            (mac_enabled(runner), mac_loaded(runner)),
        );
        facts.stats = stats_of(layout, &plan.stat_targets());
        return facts;
    }
    for name in plan.sockets() {
        let ask = |verb: &str| {
            runner
                .run(&argv(&["systemctl", verb, &name]))
                .map(|o| o.stdout.trim().to_string())
                .unwrap_or_default()
        };
        facts.sockets.insert(
            name.clone(),
            (ask("is-enabled") == "enabled", ask("is-active") == "active"),
        );
    }
    facts.stats = stats_of(layout, &plan.stat_targets());
    facts
}

fn mac_job() -> String {
    format!("system/{MAC_JOB}")
}

fn mac_loaded(runner: &dyn Runner) -> bool {
    runner
        .run(&argv(&["launchctl", "print", &mac_job()]))
        .is_ok_and(|o| o.ok())
}

/// A job is enabled unless launchd's list of overrides disables it; a list that
/// cannot be read is not taken for a yes.
fn mac_enabled(runner: &dyn Runner) -> bool {
    runner
        .run(&argv(&["launchctl", "print-disabled", "system"]))
        .is_ok_and(|o| o.ok() && !lists_disabled(&o.stdout))
}

/// Whether `launchctl print-disabled` says the job is off: `"label" => disabled`
/// (`=> true` before macOS 13). Pure.
fn lists_disabled(listing: &str) -> bool {
    let label = format!("\"{MAC_JOB}\"");
    listing.lines().any(|line| {
        line.split_once("=>").is_some_and(|(name, state)| {
            name.trim() == label && matches!(state.trim(), "disabled" | "true")
        })
    })
}

fn stats_of(layout: &Layout, paths: &[String]) -> Stats {
    paths
        .iter()
        .map(|p| (p.clone(), stat_of(&layout.at(p))))
        .collect()
}

// ── Asking the units ────────────────────────────────────────────────────────

/// Asks each helper unit a `Hello`, as the agent user. A seam so a test can say
/// which unit answers.
pub trait Answers {
    /// Unit name (`SERVE`, `ACTIONS`, `CACHES`) to whether it answered and why
    /// not.
    fn ask(&self, plan: &Plan) -> Result<BTreeMap<String, (bool, String)>>;

    /// Called once the polling is over: whatever `ask` set up is removed.
    fn finish(&self) {}
}

/// Probes the real sockets. The helper answers one uid, so root runs the probe
/// as a child with the agent's uid and groups; the agent user itself asks
/// directly.
pub struct AsAgent {
    /// A root-owned 0755 directory the agent user can search: the probe runs
    /// from a copy of this binary placed there, never from wherever the
    /// installer was uploaded (an operator-private path the agent uid may not
    /// be able to execute, and one root must not re-exec after the digest
    /// check).
    pub dir: PathBuf,
    /// The probe's copy, placed on the first `ask` and reused by the polls
    /// after it (up to forty), removed by `finish`.
    pub placed: std::cell::RefCell<Option<PathBuf>>,
}

impl AsAgent {
    pub fn new(dir: PathBuf) -> Self {
        Self {
            dir,
            placed: std::cell::RefCell::new(None),
        }
    }
}

impl AsAgent {
    /// The probe's copy: placed once, then the same file for every poll.
    pub fn probe_path(&self) -> Result<PathBuf> {
        let mut placed = self.placed.borrow_mut();
        if let Some(path) = placed.as_ref() {
            return Ok(path.clone());
        }
        let exe = std::env::current_exe().context("finding this binary")?;
        let path = place_probe(&self.dir, &exe)?;
        *placed = Some(path.clone());
        Ok(path)
    }
}

impl Drop for AsAgent {
    fn drop(&mut self) {
        self.finish();
    }
}

/// Run `exe args...` as `name` (`uid:gid`): supplementary groups first, then
/// the gid, then the uid. The order matters: once the uid is dropped the
/// process may no longer change its groups. `Command::uid()` alone would
/// leave root's supplementary groups on the child.
pub fn spawn_as(
    exe: &Path,
    args: &[&str],
    name: &str,
    uid: u32,
    gid: u32,
) -> Result<std::process::Output> {
    let user = std::ffi::CString::new(name)?;
    let mut command = Command::new(exe);
    command.args(args).stdin(std::process::Stdio::null());
    // SAFETY: only libc calls between fork and exec, on data made before it.
    unsafe {
        command.pre_exec(move || {
            if libc::initgroups(user.as_ptr(), gid as _) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            if libc::setgid(gid as libc::gid_t) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            if libc::setuid(uid as libc::uid_t) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    command
        .output()
        .with_context(|| format!("running {}", exe.display()))
}

/// Copy this binary to `dir/.answer-check-<pid>` as a root-owned 0755 file.
fn place_probe(dir: &Path, exe: &Path) -> Result<PathBuf> {
    let target = dir.join(format!(".answer-check-{}", std::process::id()));
    let _ = std::fs::remove_file(&target);
    let mut source = std::fs::File::open(exe).context("opening this binary")?;
    let mut copy = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .custom_flags(libc::O_NOFOLLOW)
        .mode(0o700)
        .open(&target)
        .with_context(|| format!("writing {}", target.display()))?;
    std::io::copy(&mut source, &mut copy)?;
    // SAFETY: geteuid/getegid never fail.
    fchown(&copy, unsafe { libc::geteuid() }, unsafe {
        libc::getegid()
    })?;
    copy.set_permissions(std::fs::Permissions::from_mode(0o755))?;
    copy.sync_all()?;
    Ok(target)
}

/// Every unit's `Hello`, in this process.
pub fn probe_all() -> BTreeMap<String, (bool, String)> {
    use crate::executor::helper::{probe, Paths};
    use crate::proto::unit_status::State;
    let paths = Paths::default();
    spark_pulse_helper::units::on_host()
        .iter()
        .map(|def| {
            let unit = def.unit;
            let status = probe(&paths, unit);
            let answered = status.state == State::Running as i32;
            (unit.as_str_name().to_string(), (answered, status.detail))
        })
        .collect()
}

impl Answers for AsAgent {
    fn ask(&self, plan: &Plan) -> Result<BTreeMap<String, (bool, String)>> {
        // SAFETY: geteuid never fails.
        if unsafe { libc::geteuid() } != 0 || plan.uid == 0 {
            return Ok(probe_all());
        }
        let probe = self.probe_path()?;
        let output = spawn_as(
            &probe,
            &["install-helper", "--answer-check"],
            &plan.user,
            plan.uid,
            plan.gid,
        );
        let output = output.context("asking the helper as the agent user")?;
        serde_json::from_slice(&output.stdout).with_context(|| {
            format!(
                "the helper probe printed no answers: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            )
        })
    }

    fn finish(&self) {
        if let Some(path) = self.placed.borrow_mut().take() {
            let _ = std::fs::remove_file(path);
        }
    }
}

/// `spark-pulse-helper.socket` to `SERVE`.
fn unit_of(name: &str) -> Option<&'static str> {
    if name == MAC_PLIST {
        return Some("ACTIONS");
    }
    match name.strip_prefix("spark-pulse-")?.split('.').next()? {
        "helper" => Some("SERVE"),
        "actions" => Some("ACTIONS"),
        "caches" => Some("CACHES"),
        _ => None,
    }
}

// ── The executor ────────────────────────────────────────────────────────────

/// Does the install as root: native file operations beneath `layout`, and
/// `systemctl` (a Mac's `launchctl`) through `runner`.
pub struct Installer<'a> {
    pub layout: Layout,
    pub runner: &'a dyn Runner,
    pub answers: &'a dyn Answers,
    /// How long to wait between polls of a unit, and how many polls.
    pub pace: Duration,
    pub polls: u32,
    pub steps: Vec<String>,
    /// Runs between the writes and the safety check: how a test stands in for
    /// something changing a path in that gap.
    pub tamper: Option<&'a dyn Fn(&Layout)>,
}

/// What an install put in place that a failed safety check must put back.
struct Previous {
    files: BTreeMap<String, Option<Vec<u8>>>,
    link: String,
}

impl<'a> Installer<'a> {
    pub fn new(layout: Layout, runner: &'a dyn Runner, answers: &'a dyn Answers) -> Self {
        Self {
            layout,
            runner,
            answers,
            pace: Duration::from_millis(250),
            polls: 120,
            steps: Vec::new(),
            tamper: None,
        }
    }

    fn systemctl(&mut self, why: &str, args: &[&str]) -> Result<Outcome> {
        let mut command = vec!["systemctl"];
        command.extend(args);
        let outcome = self.runner.run(&argv(&command))?;
        if !outcome.ok() {
            bail!("{why}: {}", outcome.stderr.trim());
        }
        self.steps.push(why.to_string());
        Ok(outcome)
    }

    /// Load the Mac's job onto what changed. launchd reads a plist when it loads
    /// one, so the old job is taken out first and waited for.
    fn mac_activate(&mut self, plan: &Plan) -> Result<()> {
        let _ = self
            .runner
            .run(&argv(&["launchctl", "bootout", &mac_job()]));
        self.wait_stopped(plan)?;
        let plist = format!("{MAC_UNIT_DIR}/{MAC_PLIST}");
        for (why, command) in [
            (
                "enable the helper's job",
                ["launchctl", "enable", &mac_job()].as_slice(),
            ),
            (
                "load the helper's job",
                ["launchctl", "bootstrap", "system", &plist].as_slice(),
            ),
        ] {
            let outcome = self.runner.run(&argv(command))?;
            if !outcome.ok() {
                bail!("{why}: {}", outcome.stderr.trim());
            }
            self.steps.push(why.to_string());
        }
        Ok(())
    }

    fn systemctl_best_effort(&mut self, args: &[&str]) {
        let mut command = vec!["systemctl"];
        command.extend(args);
        let _ = self.runner.run(&argv(&command));
    }

    /// Create `path` and any missing parent as root:root, and make `path`
    /// itself exactly `mode` owned by `uid:gid` (`install -d`).
    ///
    /// Nothing here follows a link: a directory is made with `mkdir` (which
    /// fails on an existing name, a link included), then opened with
    /// `O_NOFOLLOW|O_DIRECTORY` and changed through the descriptor, so a
    /// planted symlink where a directory belongs is refused rather than
    /// chowned through to wherever it points.
    fn directory(&mut self, path: &str, mode: u32, uid: u32, gid: u32) -> Result<()> {
        let target = self.layout.at(path);
        let mut missing = Vec::new();
        let mut cursor = Some(target.as_path());
        while let Some(dir) = cursor {
            if std::fs::symlink_metadata(dir).is_ok() || dir == self.layout.at("/") {
                break;
            }
            missing.push(dir.to_path_buf());
            cursor = dir.parent();
        }
        for dir in missing.iter().rev() {
            std::fs::create_dir(dir).with_context(|| format!("creating {}", dir.display()))?;
            let fd = open_directory(dir)?;
            fchmod_dir(&fd, 0o755)?;
            fchown(&fd, self.layout.root_uid, self.layout.root_gid)?;
        }
        let fd = open_directory(&target)?;
        fchmod_dir(&fd, mode)?;
        fchown(&fd, uid, gid)?;
        Ok(())
    }

    fn root_directory(&mut self, why: &str, path: &str) -> Result<()> {
        let (uid, gid) = (self.layout.root_uid, self.layout.root_gid);
        self.directory(path, 0o755, uid, gid)
            .with_context(|| why.to_string())?;
        self.steps.push(why.to_string());
        Ok(())
    }

    /// Write `data` to `path` as a root-owned file of `mode`: a fresh file under
    /// a temporary name (never through a planted link), owner and mode set on
    /// the descriptor, then renamed in.
    fn put(&mut self, why: &str, path: &str, data: &[u8], mode: u32) -> Result<()> {
        let target = self.layout.at(path);
        let staged = sibling(&target, ".new");
        let _ = std::fs::remove_file(&staged);
        let result = (|| -> Result<()> {
            use std::io::Write;
            let mut file = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .custom_flags(libc::O_NOFOLLOW)
                .mode(0o600)
                .open(&staged)
                .with_context(|| format!("writing {}", staged.display()))?;
            file.write_all(data)?;
            fchown(&file, self.layout.root_uid, self.layout.root_gid)?;
            file.set_permissions(std::fs::Permissions::from_mode(mode))?;
            file.sync_all()?;
            std::fs::rename(&staged, &target)
                .with_context(|| format!("replacing {}", target.display()))?;
            Ok(())
        })();
        if result.is_err() {
            let _ = std::fs::remove_file(&staged);
        }
        result.with_context(|| why.to_string())?;
        self.steps.push(why.to_string());
        Ok(())
    }

    /// Point `BINARY` at `name` in one rename: the path never names nothing and
    /// never a half-written link.
    fn point_link(&mut self, why: &str, name: &str) -> Result<()> {
        let link = self.layout.at(BINARY);
        let staged = sibling(&link, ".new");
        let _ = std::fs::remove_file(&staged);
        std::os::unix::fs::symlink(name, &staged)
            .and_then(|_| std::fs::rename(&staged, &link))
            .with_context(|| why.to_string())?;
        self.steps.push(why.to_string());
        Ok(())
    }

    fn snapshot(&self, plan: &Plan, link: &str) -> Previous {
        Previous {
            files: plan
                .tracked()
                .into_iter()
                .map(|p| {
                    let bytes = std::fs::read(self.layout.at(&p)).ok();
                    (p, bytes)
                })
                .collect(),
            link: link.to_string(),
        }
    }

    /// Put the previous config, units, version record and link back. A file
    /// that will not go back does not stop the rest: every error is collected,
    /// and `daemon-reload` and the link always follow.
    fn restore(&mut self, previous: &Previous) -> Result<()> {
        let mut errors: Vec<String> = Vec::new();
        for (path, bytes) in &previous.files {
            match bytes {
                Some(bytes) => {
                    if let Err(error) =
                        self.put(&format!("restore the previous {path}"), path, bytes, 0o644)
                    {
                        errors.push(format!("{error:#}"));
                    }
                }
                None => {
                    let target = self.layout.at(path);
                    if let Err(error) = std::fs::remove_file(&target) {
                        if error.kind() != std::io::ErrorKind::NotFound {
                            errors.push(format!("removing {}: {error}", target.display()));
                        }
                    }
                }
            }
        }
        if !previous
            .files
            .contains_key(&format!("{MAC_UNIT_DIR}/{MAC_PLIST}"))
        {
            self.systemctl_best_effort(&["daemon-reload"]);
        }
        if let Err(error) = self.point_link(
            "point the helper path back at the previous binary",
            &previous.link,
        ) {
            errors.push(format!("{error:#}"));
        }
        if errors.is_empty() {
            Ok(())
        } else {
            Err(anyhow!("{}", errors.join("; ")))
        }
    }

    /// After a failed activation: with a previous helper, put its files and link
    /// back and start its sockets onto them; with none, leave the new files and
    /// disable the helper. Says what happened, for the failure's message.
    fn roll_back(&mut self, plan: &Plan, previous: &Previous) -> String {
        // Nothing of the new helper may keep running while its files go back.
        self.deactivate(plan);
        if previous.link.is_empty() {
            return "the files were left in place, with the helper disabled".to_string();
        }
        let restored = self.restore(previous);
        match restored {
            Ok(()) => {
                // The failed version's binary goes, unless it is the one that
                // was already installed (a forced reinstall of the same file).
                // The link may be a bare name or, from an older installer or by
                // hand, an absolute path: compare the file it names.
                let kept = Path::new(&previous.link)
                    .file_name()
                    .is_some_and(|name| name == plan.versioned_name().as_str());
                if !kept {
                    let _ = std::fs::remove_file(self.layout.at(&plan.versioned_path()));
                }
                // Only the units the previous helper had are started, and each
                // is asked a hello, so the message says what was seen.
                let mut before = plan.clone();
                before.units.retain(|name, _| {
                    previous
                        .files
                        .get(&format!("{}/{name}", plan.unit_dir()))
                        .is_some_and(|text| text.is_some())
                });
                let mut seen = HelperReport::default();
                match self.activate(&before, &mut seen) {
                    Ok(()) => format!(
                        "the previous files and link ({}) were restored and its units answered a hello again",
                        previous.link
                    ),
                    Err(error) => {
                        self.deactivate(&before);
                        format!(
                            "the previous files and link ({}) were restored, but the previous helper did not come back up ({error:#}); it is left disabled",
                            previous.link
                        )
                    }
                }
            }
            Err(error) => format!(
                "restoring the previous files and link ({}) FAILED ({error:#}), so what is on the node is a mix of old and new, with the helper left disabled",
                previous.link
            ),
        }
    }

    /// Stop the sockets and the services they activated, so a helper that was
    /// already running does not carry on over unsafe files.
    fn deactivate(&mut self, plan: &Plan) {
        if plan.platform == Platform::Mac {
            // Disabled too: launchd loads every plist in the directory at boot.
            for verb in ["disable", "bootout"] {
                let _ = self.runner.run(&argv(&["launchctl", verb, &mac_job()]));
            }
            return;
        }
        let mut disable = vec!["disable", "--now"];
        let sockets = plan.sockets();
        disable.extend(sockets.iter().map(String::as_str));
        self.systemctl_best_effort(&disable);
        let services = plan.services();
        let mut stop = vec!["stop"];
        stop.extend(services.iter().map(String::as_str));
        self.systemctl_best_effort(&stop);
    }

    /// Wait until every service is no longer running: a socket started while
    /// its service is still stopping is refused ("already active").
    fn wait_stopped(&mut self, plan: &Plan) -> Result<()> {
        if plan.platform == Platform::Mac {
            for poll in 0..self.polls {
                if !mac_loaded(self.runner) {
                    self.steps.push("wait for the helper to stop".to_string());
                    return Ok(());
                }
                if poll + 1 < self.polls {
                    std::thread::sleep(self.pace);
                }
            }
            bail!("{MAC_JOB} did not stop; it was not loaded again");
        }
        for service in plan.services() {
            let mut state = String::new();
            for poll in 0..self.polls {
                state = self
                    .runner
                    .run(&argv(&["systemctl", "is-active", &service]))?
                    .stdout
                    .trim()
                    .to_string();
                if !matches!(
                    state.as_str(),
                    "active" | "activating" | "deactivating" | "reloading"
                ) {
                    break;
                }
                if poll + 1 < self.polls {
                    std::thread::sleep(self.pace);
                }
            }
            if matches!(
                state.as_str(),
                "active" | "activating" | "deactivating" | "reloading"
            ) {
                bail!("{service} did not stop (it is still {state}); its socket was not restarted");
            }
        }
        self.steps
            .push("wait for the helper services to stop".to_string());
        Ok(())
    }

    /// Enable the sockets, then put every unit onto what changed: sockets and
    /// services stopped in one command, each service waited on, only the
    /// sockets started, and each unit asked a `Hello`.
    fn activate(&mut self, plan: &Plan, report: &mut HelperReport) -> Result<()> {
        if plan.platform == Platform::Mac {
            self.mac_activate(plan)?;
            return self.check_answers(plan, report);
        }
        let sockets = plan.sockets();
        let services = plan.services();
        let mut enable = vec!["enable", "--now"];
        enable.extend(sockets.iter().map(String::as_str));
        self.systemctl("enable and start the helper sockets", &enable)?;
        let mut stop = vec!["stop"];
        stop.extend(sockets.iter().map(String::as_str));
        stop.extend(services.iter().map(String::as_str));
        self.systemctl(
            "stop the helper sockets and services so activation restarts them",
            &stop,
        )?;
        self.wait_stopped(plan)?;
        let mut start = vec!["start"];
        start.extend(sockets.iter().map(String::as_str));
        self.systemctl("start the helper sockets onto what changed", &start)?;
        self.check_answers(plan, report)
    }

    /// Ask each unit a `Hello`, retrying while a socket settles, and fail
    /// naming the units that never answered.
    fn check_answers(&mut self, plan: &Plan, report: &mut HelperReport) -> Result<()> {
        let services = plan.services();
        let unmapped: Vec<&str> = services
            .iter()
            .filter(|s| unit_of(s).is_none())
            .map(String::as_str)
            .collect();
        if !unmapped.is_empty() {
            bail!(
                "cannot check that {} answers: this installer does not know which helper unit it is",
                unmapped.join(", ")
            );
        }
        let wanted: Vec<(String, &'static str)> = services
            .into_iter()
            .filter_map(|s| unit_of(&s).map(|u| (s, u)))
            .collect();
        if wanted.is_empty() {
            bail!("there is no helper service to ask a hello of");
        }
        let mut last = BTreeMap::new();
        for poll in 0..self.polls.min(40) {
            // A probe that could not even run is one failed poll, with its
            // reason on every unit, and is tried again like a silent unit.
            last = match self.answers.ask(plan) {
                Ok(found) => found,
                Err(error) => wanted
                    .iter()
                    .map(|(_, unit)| {
                        (
                            unit.to_string(),
                            (false, format!("could not ask: {error:#}")),
                        )
                    })
                    .collect(),
            };
            if wanted
                .iter()
                .all(|(_, unit)| last.get(*unit).is_some_and(|(ok, _)| *ok))
            {
                break;
            }
            if poll + 1 < self.polls.min(40) {
                std::thread::sleep(self.pace);
            }
        }
        self.answers.finish();
        report.answers = wanted
            .iter()
            .map(|(service, unit)| {
                let (answered, detail) = last
                    .get(*unit)
                    .cloned()
                    .unwrap_or((false, "no answer".to_string()));
                UnitAnswer {
                    unit: service.clone(),
                    answered,
                    detail,
                }
            })
            .collect();
        let silent: Vec<String> = report
            .answers
            .iter()
            .filter(|a| !a.answered)
            .map(|a| format!("{} ({})", a.unit, a.detail))
            .collect();
        if !silent.is_empty() {
            bail!(
                "the files are in place and the sockets are up, but these units did not answer a hello: {}",
                silent.join("; ")
            );
        }
        self.steps
            .push("check that each helper unit answers".to_string());
        Ok(())
    }

    fn prune(&mut self, plan: &Plan, previous_link: &str) {
        let Ok(listing) = std::fs::read_dir(self.layout.at(Plan::binary_dir())) else {
            return;
        };
        let names: Vec<String> = listing
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        for stale in plan.stale_binaries(&names, previous_link) {
            let _ = std::fs::remove_file(self.layout.at(&stale));
        }
    }

    /// The whole install, from facts to restart. Never returns a report; the
    /// caller turns the error into one.
    pub fn run(
        &mut self,
        plan: Plan,
        force: bool,
        dry_run: bool,
        report: &mut HelperReport,
    ) -> Result<()> {
        let facts = gather(&self.layout, &plan, self.runner);
        let plan = with_existing_switch(plan, facts.config.as_deref())?;
        let root_uid = self.layout.root_uid;
        let decision = assess(&plan, &facts, force, root_uid)?;
        report.reasons = decision.reasons.clone();
        report.action = decision.action.to_string();
        if !decision.notes.is_empty() {
            report.note = Some(decision.notes.join("; "));
        }
        // A Mac's helper is replaced by an install, never by an update.
        if decision.action == "install"
            && plan.platform == Platform::Linux
            && switch_on(&plan.config)
        {
            report.notices.push(UNSIGNED_NOTICE.to_string());
        }
        if dry_run {
            report.ok = true;
            report.status = "dry_run".to_string();
            return Ok(());
        }
        if decision.action == "unchanged" {
            report.ok = true;
            report.status = "unchanged".to_string();
            report.reason = "already installed and healthy".to_string();
            return Ok(());
        }

        let before = unsafe_before_writing(
            &plan,
            &stats_of(&self.layout, &plan.preflight_paths()),
            &facts.agent_gids,
            root_uid,
        );
        if !before.is_empty() {
            return Err(refused(
                "unsafe",
                false,
                format!(
                    "nothing was written, and a running helper was left as it was: {}",
                    before
                        .iter()
                        .take(3)
                        .cloned()
                        .collect::<Vec<_>>()
                        .join("; ")
                ),
            ));
        }

        let previous = self.snapshot(&plan, &facts.link);
        self.root_directory(
            "create the root-owned helper directories",
            Plan::binary_dir(),
        )?;
        self.root_directory("create the root-owned config directory", Plan::config_dir())?;
        self.put(
            "install the helper binary",
            &plan.versioned_path(),
            &plan.helper,
            0o755,
        )?;
        // Hashed where only root can write it: what is on disk is what was
        // checked, not what was in some other directory a moment ago.
        let landed = std::fs::read(self.layout.at(&plan.versioned_path()))?;
        if hex(&Sha256::digest(&landed)) != plan.sha256 {
            let _ = std::fs::remove_file(self.layout.at(&plan.versioned_path()));
            return Err(refused(
                "stage_mismatch",
                false,
                "the helper changed between the check and the install; nothing was put in place"
                    .to_string(),
            ));
        }
        self.point_link("point the helper path at it", &plan.versioned_name())?;
        self.put(
            "write helper.toml",
            CONFIG_PATH,
            plan.config.as_bytes(),
            0o644,
        )?;
        if plan.version.is_empty() {
            // An unknown shipped version must not leave a stale one behind.
            let _ = std::fs::remove_file(self.layout.at(VERSION_PATH));
            self.steps.push("forget a recorded version".to_string());
        } else {
            self.put(
                "record the helper version",
                VERSION_PATH,
                format!("{}\n", plan.version).as_bytes(),
                0o644,
            )?;
        }
        for (name, text) in &plan.units {
            self.put(
                &format!("write {name}"),
                &format!("{}/{name}", plan.unit_dir()),
                text.as_bytes(),
                0o644,
            )?;
        }
        self.root_directory("create the root-owned state directory", STATE_DIR)?;
        self.directory(STAGE_DIR, 0o700, plan.uid, plan.gid)
            .context("creating the agent's staging directory")?;
        self.steps
            .push("create the agent's staging directory".to_string());
        if plan.platform == Platform::Linux {
            self.systemctl("reload systemd", &["daemon-reload"])?;
        }
        if let Some(tamper) = self.tamper {
            tamper(&self.layout);
        }

        let problems = unsafe_paths(
            &plan,
            &stats_of(&self.layout, &plan.stat_targets()),
            &facts.agent_gids,
            root_uid,
        );
        if !problems.is_empty() {
            let said = problems
                .iter()
                .take(3)
                .cloned()
                .collect::<Vec<_>>()
                .join("; ");
            let message = if facts.link.is_empty() {
                format!("{said}; the files were left in place, with the helper disabled")
            } else {
                // Everything the previous helper had goes back before anything
                // stops: never leave the new, unchecked one reachable.
                match self.restore(&previous) {
                    Ok(()) => format!(
                        "{said}; the previous files and link ({}) were restored and the helper left disabled",
                        facts.link
                    ),
                    Err(error) => format!(
                        "{said}; restoring the previous files and link ({}) FAILED ({error:#}), so what is on the node is a mix of old and new, with the helper left disabled",
                        facts.link
                    ),
                }
            };
            self.deactivate(&plan);
            return Err(refused("unsafe", false, message));
        }
        if let Err(error) = self.activate(&plan, report) {
            let said = format!("{error:#}");
            let outcome = self.roll_back(&plan, &previous);
            return Err(refused(
                "activation_failed",
                false,
                format!("{said}; {outcome}"),
            ));
        }
        self.prune(&plan, &facts.link);
        report.ok = true;
        report.status = "installed".to_string();
        report.reason.clear();
        Ok(())
    }
}

fn sibling(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.file_name().unwrap_or_default().to_os_string();
    name.push(suffix);
    path.with_file_name(name)
}

/// Open a directory without following a link at its last component.
fn open_directory(path: &Path) -> Result<std::fs::File> {
    std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
        .open(path)
        .map_err(|error| {
            let linked = std::fs::symlink_metadata(path)
                .map(|m| m.file_type().is_symlink())
                .unwrap_or(false);
            if linked {
                refused(
                    "unsafe",
                    false,
                    format!(
                        "{} is a symbolic link where a directory belongs; nothing was changed through it",
                        path.display()
                    ),
                )
            } else {
                anyhow::Error::new(error)
                    .context(format!("opening the directory {}", path.display()))
            }
        })
}

fn fchmod_dir(dir: &std::fs::File, mode: u32) -> Result<()> {
    dir.set_permissions(std::fs::Permissions::from_mode(mode))
        .context("setting the mode of a directory")
}

fn fchown(file: &std::fs::File, uid: u32, gid: u32) -> Result<()> {
    use std::os::unix::io::AsRawFd;
    // SAFETY: the descriptor is open for the call.
    if unsafe { libc::fchown(file.as_raw_fd(), uid as _, gid as _) } != 0 {
        return Err(std::io::Error::last_os_error()).context("setting the owner of a new file");
    }
    Ok(())
}

// ── Entry points ────────────────────────────────────────────────────────────

fn finish(report: &mut HelperReport, error: anyhow::Error) {
    report.ok = false;
    report.reason = format!("{error:#}");
    match error.downcast_ref::<Refused>() {
        Some(r) => {
            report.refused = Some(r.kind.to_string());
            report.status = if r.skipped { "skipped" } else { "failed" }.to_string();
        }
        None => report.status = "failed".to_string(),
    }
}

/// Read the bundle named by the arguments and hold it to its digest.
fn load_bundle(args: &InstallHelperArgs) -> Result<Vec<u8>> {
    let path = args
        .bundle
        .as_deref()
        .ok_or_else(|| anyhow!("--bundle names the agent bundle to install the helper from"))?;
    let expected = args
        .bundle_sha256
        .as_deref()
        .ok_or_else(|| anyhow!("--bundle needs --bundle-sha256, the digest it is held to"))?;
    let mut data = Vec::new();
    std::fs::File::open(path)
        .with_context(|| format!("opening {}", path.display()))?
        .take(MAX_BUNDLE)
        .read_to_end(&mut data)
        .with_context(|| format!("reading {}", path.display()))?;
    let actual = hex(&Sha256::digest(&data));
    if !actual.eq_ignore_ascii_case(expected) {
        bail!("the bundle does not match the digest it was sent with (got {actual}); nothing was installed");
    }
    Ok(data)
}

/// Which account the helper serves: the one named, else `$SUDO_USER` under
/// sudo, else the invoking user. Root is refused unless it was named.
fn agent_account(args: &InstallHelperArgs, euid: u32) -> Result<(Account, u32)> {
    let name = match (&args.agent_user, euid) {
        (Some(name), _) => name.clone(),
        (None, 0) => std::env::var("SUDO_USER")
            .ok()
            .filter(|n| !n.is_empty() && n != "root")
            .ok_or_else(|| {
                anyhow!("run as root, this needs --agent-user: the account the agent runs as")
            })?,
        (None, _) => Account::current()?.user,
    };
    let account = Account::named(&name)?;
    if account.uid == 0 && args.agent_user.as_deref() != Some("root") {
        bail!(
            "the agent would be root, and the helper trusts exactly one agent uid; pass --agent-user <name> (root only if that is really so)"
        );
    }
    let (_, gid, _) = passwd_by_name(&name).ok_or_else(|| anyhow!("no account named {name:?}"))?;
    Ok((account, gid))
}

/// The install as this process, which is root (or a dry run).
pub fn run_here(
    args: &InstallHelperArgs,
    layout: Layout,
    runner: &dyn Runner,
    answers: &dyn Answers,
) -> HelperReport {
    let mut report = HelperReport {
        dry_run: args.dry_run,
        ..Default::default()
    };
    // SAFETY: geteuid never fails.
    let euid = unsafe { libc::geteuid() };
    let planned = (|| -> Result<Plan> {
        let (account, gid) = agent_account(args, euid)?;
        let data = load_bundle(args)?;
        let parts = read_parts(&data)?;
        plan(&parts, &account, gid)
    })();
    let planned = match planned {
        Ok(planned) => planned,
        Err(error) => {
            finish(&mut report, error);
            report.status = "failed".to_string();
            return report;
        }
    };
    report.version = planned.version.clone();
    report.sha256 = planned.sha256.clone();
    let mut installer = Installer::new(layout, runner, answers);
    let outcome = installer.run(planned, args.force, args.dry_run, &mut report);
    report.steps = std::mem::take(&mut installer.steps);
    if let Err(error) = outcome {
        finish(&mut report, error);
    }
    report
}

/// Where root keeps the copy of the installer it runs (`mktemp -d` appends the
/// suffix): a directory only root can write, under `/var/lib`.
pub const ROOT_COPY_DIR: &str = "/var/lib/spark-pulse-installer";
/// A Mac has no `/var/lib`; root's home is closed to everyone else.
pub const MAC_ROOT_COPY_DIR: &str = "/var/root/spark-pulse-installer";

/// What `run_from_root_copy` came back with: the command's outcome, and, when
/// the root copy could not be removed afterwards, what is left and why. A
/// leftover is a concession the caller reports, never a silent one.
#[derive(Debug)]
pub(crate) struct RootCopy {
    pub outcome: Outcome,
    pub left: Option<String>,
}

/// Run an `install-helper` command from a root-owned copy of `exe`, the way the
/// SSH path does: the file the login user holds stays theirs to replace until
/// it is executed, so root never execs it. `sudo` runs one command's parts as
/// root. The copy's digest is checked against the one read here, and the
/// directory is removed again whatever happens. `build` makes the command's
/// parts from the copy's path.
pub(crate) fn run_from_root_copy(
    platform: Platform,
    exe: &Path,
    sudo: &mut dyn FnMut(&[&str]) -> Result<Outcome>,
    build: &dyn Fn(&str) -> Vec<String>,
) -> Result<RootCopy> {
    let mut bytes = Vec::new();
    std::fs::File::open(exe)
        .and_then(|file| file.take(MAX_BUNDLE).read_to_end(&mut bytes))
        .with_context(|| format!("reading {}", exe.display()))?;
    let digest = hex(&Sha256::digest(&bytes));
    drop(bytes);
    // A Mac's root group is `wheel`, and it ships `shasum`.
    let (base, group, sum): (&str, &str, &[&str]) = match platform {
        Platform::Linux => (ROOT_COPY_DIR, "root", &["sha256sum"]),
        Platform::Mac => (MAC_ROOT_COPY_DIR, "wheel", &["shasum", "-a", "256"]),
    };
    let template = format!("{base}.XXXXXX");
    let made = sudo(&["mktemp", "-d", &template])?;
    // The path is the last line `mktemp` printed, and it must be exactly what
    // the template makes: one name directly beside it.
    let dir = made
        .stdout
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("")
        .to_string();
    let made_here = dir
        .strip_prefix(&format!("{base}."))
        .is_some_and(|tail| !tail.is_empty() && tail.bytes().all(|b| b.is_ascii_alphanumeric()));
    if !made.ok() || !made_here {
        // Whatever was created is removed, but only a name we can vouch for.
        if made_here {
            let _ = sudo(&["rm", "-rf", &dir]);
        }
        bail!(
            "could not make a root-owned directory for the installer ({}): {}",
            if dir.is_empty() {
                "no path printed"
            } else {
                &dir
            },
            made.stderr.trim()
        );
    }
    let result = (|| -> Result<Outcome> {
        let copy = format!("{dir}/spark-pulse-agent");
        let source = exe.display().to_string();
        let put = sudo(&[
            "install", "-m", "0755", "-o", "root", "-g", group, &source, &copy,
        ])?;
        if !put.ok() {
            bail!("could not copy the installer: {}", put.stderr.trim());
        }
        let summed = sudo(&[sum, &[copy.as_str()]].concat())?;
        let held = summed.stdout.split_whitespace().next().unwrap_or("");
        if !summed.ok() || !held.eq_ignore_ascii_case(&digest) {
            bail!(
                "the installer changed between the check and the root copy; nothing was installed"
            );
        }
        let command = build(&copy);
        let parts: Vec<&str> = command.iter().map(String::as_str).collect();
        sudo(&parts)
    })();
    let left = match sudo(&["rm", "-rf", &dir]) {
        Ok(gone) if gone.ok() => None,
        Ok(gone) => Some(format!(
            "a root-owned directory was left on the node: {dir} ({}); remove it by hand: sudo rm -rf {dir}",
            gone.stderr.trim()
        )),
        Err(error) => Some(format!(
            "a root-owned directory was left on the node: {dir} ({error:#}); remove it by hand: sudo rm -rf {dir}"
        )),
    };
    match result {
        Ok(outcome) => Ok(RootCopy { outcome, left }),
        // The leftover is as much the operator's to know on a failure.
        Err(error) => match left {
            Some(left) => Err(anyhow!("{error:#}; {left}")),
            None => Err(error),
        },
    }
}

/// The `install-helper` command's arguments after the executable. The account
/// is the one the caller named, so a plan (`--dry-run`) and its apply name the
/// same agent; the invoking account is only the default.
fn install_parts(args: &InstallHelperArgs, exe: &str, invoking_user: &str) -> Vec<String> {
    let user = args.agent_user.as_deref().unwrap_or(invoking_user);
    let mut command = vec![exe.to_string()];
    command.extend(argv(&["install-helper", "--json", "--agent-user", user]));
    if let Some(bundle) = &args.bundle {
        command.extend(["--bundle".to_string(), bundle.display().to_string()]);
    }
    if let Some(digest) = &args.bundle_sha256 {
        command.extend(["--bundle-sha256".to_string(), digest.clone()]);
    }
    if args.force {
        command.push("--force".to_string());
    }
    command
}

/// Runs one command's parts as root through `sudo`: `sudo -n`, or `sudo -S`
/// with the password on its stdin.
fn as_root<'a>(
    runner: &'a dyn Runner,
    password: Option<&'a str>,
) -> impl FnMut(&[&str]) -> Result<Outcome> + 'a {
    move |parts| {
        let mut command = sudo_prefix(password.is_some());
        command.extend(parts.iter().map(|p| p.to_string()));
        match password {
            Some(password) => runner.run_with_input(&command, &format!("{password}\n")),
            None => runner.run(&command),
        }
    }
}

/// The report the root run printed, with a leftover root copy attached to it:
/// as a notice when there is a report, and to the error when there is not.
fn report_of(outcome: Outcome, left: Option<String>) -> Result<HelperReport> {
    match serde_json::from_str::<HelperReport>(&outcome.stdout) {
        Ok(mut read) => {
            if let Some(left) = left {
                read.notices.push(left);
            }
            Ok(read)
        }
        Err(_) => {
            let mut why = format!(
                "the helper installer printed no report (exit {}): {}",
                outcome.code,
                outcome.stderr.trim()
            );
            if let Some(left) = left {
                why = format!("{why}; {left}");
            }
            bail!(why)
        }
    }
}

/// The same command re-run under `sudo` from a login user, its report read back.
fn via_sudo(args: &InstallHelperArgs, password: Option<String>) -> HelperReport {
    let mut report = HelperReport::default();
    let runner = SystemRunner;
    if let Err(why) = check_sudo(&runner, password.as_deref()) {
        report.status = "skipped".to_string();
        report.reason = format!("the helper needs root, and {why}");
        return report;
    }
    let result = (|| -> Result<HelperReport> {
        let exe = std::env::current_exe().context("finding this binary")?;
        let account = Account::current()?;
        let RootCopy { outcome, left } = run_from_root_copy(
            account.platform,
            &exe,
            &mut as_root(&runner, password.as_deref()),
            &|copy| install_parts(args, copy, &account.user),
        )?;
        report_of(outcome, left)
    })();
    match result {
        Ok(read) => read,
        Err(error) => {
            finish(&mut report, error);
            report
        }
    }
}

fn read_password(asked: bool) -> Result<Option<String>> {
    if !asked {
        return Ok(None);
    }
    let mut line = String::new();
    std::io::stdin()
        .read_line(&mut line)
        .context("reading the sudo password")?;
    let password = line.trim_end_matches(['\r', '\n']).to_string();
    if password.is_empty() {
        bail!("no sudo password was given on stdin");
    }
    Ok(Some(password))
}

/// `spark-pulse-agent install-helper`. Returns the process exit code.
pub fn run_install_helper(args: InstallHelperArgs) -> i32 {
    if args.answer_check {
        println!(
            "{}",
            serde_json::to_string(&probe_all()).unwrap_or_else(|_| "{}".into())
        );
        return 0;
    }
    // SAFETY: geteuid never fails.
    let euid = unsafe { libc::geteuid() };
    let report = if euid == 0 || args.dry_run {
        {
            let layout = Layout::system();
            let answers = AsAgent::new(layout.at(Plan::binary_dir()));
            run_here(&args, layout, &SystemRunner, &answers)
        }
    } else {
        match read_password(args.sudo_password_stdin) {
            Ok(password) => via_sudo(&args, password),
            Err(error) => {
                let mut report = HelperReport::default();
                finish(&mut report, error);
                report
            }
        }
    };
    if args.json {
        println!(
            "{}",
            serde_json::to_string_pretty(&report).unwrap_or_default()
        );
    } else {
        print_human(&report);
    }
    if report.ok {
        0
    } else {
        1
    }
}

fn print_human(report: &HelperReport) {
    match report.status.as_str() {
        "unchanged" => println!("The helper is installed, current and healthy. Nothing to do."),
        "installed" => println!(
            "Installed the helper ({}) and started its sockets.",
            report.sha256.get(..12).unwrap_or("")
        ),
        "dry_run" if report.action == "unchanged" => {
            println!("The helper is installed, current and healthy. Nothing to do.")
        }
        "dry_run" => {
            println!(
                "Would install the helper {} ({}):",
                if report.version.is_empty() {
                    "(version unknown)"
                } else {
                    &report.version
                },
                report.sha256.get(..12).unwrap_or("")
            );
            for reason in report.reasons.iter().take(8) {
                println!("  - {reason}");
            }
        }
        _ => eprintln!("Error: {}", report.reason),
    }
    if let Some(note) = &report.note {
        println!("Note: {note}");
    }
    for notice in &report.notices {
        println!("Note: {notice}");
    }
}

#[cfg(test)]
mod tests;
