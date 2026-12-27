//! Updating this node's own agent, over the stream — no SSH.
//!
//! The control plane ships the same bundle the SSH installer would (a
//! `.tar.gz` of `bin/spark-pulse-agent` and a manifest). The agent unpacks it
//! beside the one it is running, verifies the new binary answers `--version`,
//! atomically repoints `current`, replies, and then restarts its own unit
//! onto the new binary. SSH is left for the *first* bootstrap only.
//!
//! **The restart is deferred until after the reply.** Restarting the unit ends
//! this process, so the result would never reach the control plane if it were
//! restarted inline. Instead the agent stages everything, returns
//! `restarting: true`, and a detached helper restarts the unit a moment later;
//! the control plane sees a brief disconnect and a reconnect at the new
//! version, which is how it confirms the update took.
//!
//! **Only a unit-managed install can self-update.** The control node runs its
//! agent as a child of the control-plane process, not from a `current`
//! symlink, so it has nothing to restart — it updates when its package does.
//! That case is refused here by name rather than half-done.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use sha2::{Digest, Sha256};

use super::bounded;
use super::OpError;
use crate::proto::{BundleInstalled, InstallBundle};

const UNIT: &str = "spark-pulse-agent.service";

/// The symlink the unit runs through.
const CURRENT: &str = "current";

/// How long the new binary's `--version` may take. It prints one line; one that
/// does not is wedged (a wrong dynamic loader, a missing library on a network
/// mount), and an unbounded wait would hold the update and its worker.
const VERSION_TIMEOUT: Duration = Duration::from_secs(15);

/// How long a `systemctl cat` probe (used to find the unit's scope) may run.
const PROBE_TIMEOUT: Duration = Duration::from_secs(5);

fn err(message: impl Into<String>) -> OpError {
    OpError::new("NativeRuntimeError", message)
}

/// The install root: the directory holding the `current` symlink the unit runs.
///
/// The running exe is `<root>/<version>/bin/spark-pulse-agent`, reached through
/// `<root>/current`. Resolving the exe and walking up three parents is the
/// root; it is only an install if `<root>/current` is actually a symlink.
fn install_root() -> Result<PathBuf, OpError> {
    let exe = std::env::current_exe().map_err(|e| err(format!("cannot find own path: {e}")))?;
    let exe = exe
        .canonicalize()
        .map_err(|e| err(format!("cannot resolve own path: {e}")))?;
    let root = exe
        .parent()
        .and_then(Path::parent)
        .and_then(Path::parent)
        .ok_or_else(|| err("the agent is not laid out under an install root"))?
        .to_path_buf();
    let current = root.join("current");
    if !current
        .symlink_metadata()
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err(err(
            "this agent is not a unit-managed install (no 'current' symlink); it \
             updates when its package does, not over the stream",
        ));
    }
    Ok(root)
}

/// Atomically make `<root>/current` name `dir`, and flush the link. Once the
/// rename is done `current` has moved, so a directory that then will not flush
/// is a warning, not a failure to switch: reporting it as one would leave the
/// caller believing the old version is still the one.
fn repoint_current(root: &Path, dir: &str) -> std::io::Result<()> {
    let link_tmp = root.join(".current.new");
    let _ = std::fs::remove_file(&link_tmp);
    std::os::unix::fs::symlink(dir, &link_tmp)?;
    std::fs::rename(&link_tmp, root.join(CURRENT))?;
    if let Err(error) = sync_path(root) {
        tracing::warn!(%error, "`current` was repointed, and the directory could not be flushed");
    }
    Ok(())
}

fn sync_path(path: &Path) -> std::io::Result<()> {
    std::fs::File::open(path)?.sync_all()
}

/// Flush every file and directory under `dir`.
fn sync_tree(dir: &Path) -> std::io::Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let kind = entry.file_type()?;
        if kind.is_dir() {
            sync_tree(&entry.path())?;
        } else if kind.is_file() {
            sync_path(&entry.path())?;
        }
    }
    sync_path(dir)
}

// ── A new version is on trial until it is welcomed ──────────────────────────

/// Where an unconfirmed update is recorded, beside `current`.
const PENDING: &str = ".update-pending";

/// How many starts an unconfirmed version gets. The unit restarts a crashing
/// agent every few seconds, so a version that cannot run reaches the limit in
/// under a minute. A start is counted when it begins and given back when it
/// gets as far as a failed dial (the control plane is unreachable, which says
/// nothing of this version) or ends on a clean stop, so reboots and restarts
/// while the control plane is down never roll a healthy version back; what
/// stays counted is a start that died before dialling, or after a dial that
/// succeeded and before the first `Welcome`.
pub const MAX_UNCONFIRMED_STARTS: u32 = 3;

/// Where the build this agent rolled back from is recorded, beside `current`.
const FAILED: &str = ".update-failed";

/// A build that did not come up: its directory name and the digest of its
/// binary (what the control plane compares).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failed {
    pub version: String,
    pub sha256: String,
}

fn record_failed(root: &Path, failed: &Failed) {
    use std::io::Write;
    let text = format!("version={}\nsha256={}\n", failed.version, failed.sha256);
    let tmp = root.join(".update-failed.new");
    let written = std::fs::File::create(&tmp)
        .and_then(|mut file| {
            file.write_all(text.as_bytes())
                .and_then(|()| file.sync_all())
        })
        .and_then(|()| std::fs::rename(&tmp, root.join(FAILED)));
    if let Err(error) = written {
        tracing::warn!(%error, "could not record the build that was rolled back");
    }
}

fn read_failed(root: &Path) -> Option<Failed> {
    let text = std::fs::read_to_string(root.join(FAILED)).ok()?;
    let field = |key: &str| {
        text.lines()
            .find_map(|l| l.strip_prefix(key).and_then(|v| v.strip_prefix('=')))
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
    };
    Some(Failed {
        version: field("version")?,
        sha256: field("sha256")?,
    })
}

/// The build this agent rolled back from, for its facts.
pub fn rolled_back() -> Option<Failed> {
    let (root, running) = running_version()?;
    let failed = read_failed(&root)?;
    // A marker that names the binary now running is stale: that build was
    // installed on purpose and came up.
    if failed.version == running || failed.sha256 == crate::facts::binary_sha256() {
        let _ = std::fs::remove_file(root.join(FAILED));
        return None;
    }
    Some(failed)
}

/// The words of the refusal, and the `CommandFailure.type` that carries them.
/// The control plane reads the type (`UpdateRolledBack`).
pub const ROLLED_BACK: &str = "UpdateRolledBack";

/// Refuse a build this agent already rolled back from, unless asked to try it
/// again. Pure: the marker, the digest of what was unpacked, the request's flag.
fn refuse_failed(failed: Option<&Failed>, digest: &str, retry: bool) -> Result<(), OpError> {
    match failed {
        Some(f) if f.sha256 == digest && !retry => Err(OpError::new(
            ROLLED_BACK,
            format!(
                "this build ({}) did not come up cleanly on this node and was rolled back; \
                 it is not installed again unless asked to (an explicit update)",
                f.version
            ),
        )),
        _ => Ok(()),
    }
}

/// The update that has not been confirmed: what was installed, what it
/// replaced, and how many times the new one has started.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Pending {
    new: String,
    previous: String,
    starts: u32,
}

impl Pending {
    fn render(&self) -> String {
        format!(
            "new={}\nprevious={}\nstarts={}\n",
            self.new, self.previous, self.starts
        )
    }

    fn parse(text: &str) -> Option<Pending> {
        let field = |key: &str| {
            text.lines()
                .find_map(|l| l.strip_prefix(key).and_then(|v| v.strip_prefix('=')))
                .map(|v| v.trim().to_string())
        };
        let safe = |name: &String| {
            !name.is_empty() && !name.contains('/') && !name.starts_with('.') && name != CURRENT
        };
        let new = field("new").filter(safe)?;
        let previous = field("previous").filter(safe)?;
        Some(Pending {
            new,
            previous,
            starts: field("starts")?.parse().ok()?,
        })
    }
}

/// The record for an install of `new` over `previous`. A reinstall under the
/// version's own name has nothing to return to: a record left by an earlier
/// install of that name is dropped (its count belongs to bytes that are gone),
/// or, when that version is still on trial, started again with its own
/// `previous`.
fn begin_trial(root: &Path, new: &str, previous: Option<&str>) -> std::io::Result<()> {
    match previous.filter(|p| *p != new) {
        Some(previous) => record_pending(root, new, previous),
        None => match read_pending(root) {
            Some(held) if held.new == new => write_pending(root, &Pending { starts: 0, ..held }),
            Some(_) => remove_pending(root),
            None => Ok(()),
        },
    }
}

fn remove_pending(root: &Path) -> std::io::Result<()> {
    match std::fs::remove_file(root.join(PENDING)) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
        _ => Ok(()),
    }
}

fn record_pending(root: &Path, new: &str, previous: &str) -> std::io::Result<()> {
    write_pending(
        root,
        &Pending {
            new: new.to_string(),
            previous: previous.to_string(),
            starts: 0,
        },
    )
}

fn write_pending(root: &Path, pending: &Pending) -> std::io::Result<()> {
    use std::io::Write;
    let tmp = root.join(".update-pending.new");
    let mut file = std::fs::File::create(&tmp)?;
    file.write_all(pending.render().as_bytes())?;
    file.sync_all()?;
    std::fs::rename(&tmp, root.join(PENDING))?;
    sync_path(root)
}

fn read_pending(root: &Path) -> Option<Pending> {
    Pending::parse(&std::fs::read_to_string(root.join(PENDING)).ok()?)
}

/// What a start of an agent that finds an update on trial does about it.
#[derive(Debug, PartialEq, Eq)]
enum Verdict {
    /// Nothing is on trial, or it is not this process's to judge.
    Nothing,
    /// The record is stale (`current` names something else): remove it.
    Forget,
    /// Another start of the version on trial: count it.
    Count(Pending),
    /// It has had its starts: return to the version it replaced.
    RollBack(Pending),
}

/// Pure: the decision from the record, the version directory this process runs
/// from and the one `current` names.
fn judge(pending: Option<Pending>, running: &str, current: Option<&str>) -> Verdict {
    let Some(pending) = pending else {
        return Verdict::Nothing;
    };
    if current != Some(pending.new.as_str()) {
        return Verdict::Forget;
    }
    if running != pending.new {
        return Verdict::Nothing;
    }
    if pending.starts >= MAX_UNCONFIRMED_STARTS {
        Verdict::RollBack(pending)
    } else {
        Verdict::Count(Pending {
            starts: pending.starts + 1,
            ..pending
        })
    }
}

/// The version directory this process runs from, and the install root.
fn running_version() -> Option<(PathBuf, String)> {
    let exe = std::env::current_exe().ok()?.canonicalize().ok()?;
    let dir = exe.parent()?.parent()?;
    let name = dir.file_name()?.to_string_lossy().into_owned();
    Some((dir.parent()?.to_path_buf(), name))
}

fn current_target(root: &Path) -> Option<String> {
    std::fs::read_link(root.join(CURRENT))
        .ok()?
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
}

/// Called first thing at a start of the agent proper. `true` means this
/// version has run out of starts and `current` now names the one before it:
/// the caller must exit with a failure so the unit starts that one.
pub fn rollback_if_unconfirmed() -> bool {
    let Some((root, running)) = running_version() else {
        return false;
    };
    rollback_in(&root, &running)
}

fn rollback_in(root: &Path, running: &str) -> bool {
    rollback_in_with(root, running, &START)
}

fn rollback_in_with(root: &Path, running: &str, start: &Start) -> bool {
    let current = current_target(root);
    match judge(read_pending(root), running, current.as_deref()) {
        Verdict::Nothing => false,
        Verdict::Forget => {
            let _ = std::fs::remove_file(root.join(PENDING));
            false
        }
        Verdict::Count(pending) => {
            match write_pending(root, &pending) {
                Ok(()) => start
                    .counted
                    .store(true, std::sync::atomic::Ordering::SeqCst),
                Err(error) => {
                    tracing::warn!(%error, "could not count this start of an unconfirmed update");
                }
            }
            false
        }
        Verdict::RollBack(pending) => rollback(root, &pending),
    }
}

/// What this process did about the trial count, and what it has since seen.
#[derive(Default)]
struct Start {
    /// This start was counted.
    counted: std::sync::atomic::AtomicBool,
    /// A dial of this process succeeded: it reached the control plane, so a
    /// failure from here on is the build's and never the network's.
    dialed: std::sync::atomic::AtomicBool,
}

static START: Start = Start {
    counted: std::sync::atomic::AtomicBool::new(false),
    dialed: std::sync::atomic::AtomicBool::new(false),
};

impl Start {
    fn forgive(&self, root: &Path, running: &str) {
        // Once per process.
        if self
            .counted
            .swap(false, std::sync::atomic::Ordering::SeqCst)
        {
            forgive_in(root, running);
        }
    }

    /// A dial failed. Given back only if no dial of this process ever
    /// succeeded: a build that connects and then dies before `Welcome` is the
    /// build's failure, however its later dials go.
    fn failed_dial(&self, root: &Path, running: &str) {
        if !self.dialed.load(std::sync::atomic::Ordering::SeqCst) {
            self.forgive(root, running);
        }
    }
}

/// A dial succeeded: from here this process's start always counts.
pub fn dialed() {
    START
        .dialed
        .store(true, std::sync::atomic::Ordering::SeqCst);
}

/// A dial failed, which says nothing of this version: its start is given back
/// (unless an earlier dial of this process succeeded).
pub fn forgive_failed_dial() {
    if let Some((root, running)) = running_version() {
        START.failed_dial(&root, &running);
    }
}

/// The agent was stopped by a shutdown signal (`SIGTERM`, an interrupt): that
/// is the unit being stopped, not this build failing. Only that; a process that
/// is ending any other way is not forgiven.
pub fn forgive_shutdown() {
    if let Some((root, running)) = running_version() {
        START.forgive(&root, &running);
    }
}

fn forgive_in(root: &Path, running: &str) {
    let Some(pending) = read_pending(root) else {
        return;
    };
    if pending.new != running || pending.starts == 0 {
        return;
    }
    let lighter = Pending {
        starts: pending.starts - 1,
        ..pending
    };
    if let Err(error) = write_pending(root, &lighter) {
        tracing::warn!(%error, "could not give back a start of an unconfirmed update");
    }
}

fn rollback(root: &Path, pending: &Pending) -> bool {
    let binary = root.join(&pending.previous).join("bin/spark-pulse-agent");
    if !binary.is_file() {
        tracing::error!(
            version = %pending.new,
            previous = %pending.previous,
            "the update never started cleanly and the version before it is gone; staying on it"
        );
        let _ = std::fs::remove_file(root.join(PENDING));
        return false;
    }
    // What failed is remembered by the binary's digest, so the same build is
    // not installed again by the next sweep; written before `current` moves.
    if let Ok(sha256) = digest_of(&root.join(&pending.new).join("bin/spark-pulse-agent")) {
        record_failed(
            root,
            &Failed {
                version: pending.new.clone(),
                sha256,
            },
        );
    }
    match repoint_current(root, &pending.previous) {
        Ok(()) => {
            let _ = std::fs::remove_file(root.join(PENDING));
            tracing::error!(
                version = %pending.new,
                previous = %pending.previous,
                "the new agent version did not come up cleanly {MAX_UNCONFIRMED_STARTS} times; \
                 `current` is back on the version it replaced"
            );
            true
        }
        Err(error) => {
            tracing::error!(%error, "could not return to the previous agent version");
            false
        }
    }
}

/// This process is on trial and cannot start for want of a configuration the
/// version before it accepted (a refusal that systemd would not restart): go
/// back now rather than stay down. Same contract as [`rollback_if_unconfirmed`].
pub fn rollback_now_if_unconfirmed() -> bool {
    let Some((root, running)) = running_version() else {
        return false;
    };
    let Some(pending) = read_pending(&root) else {
        return false;
    };
    if pending.new != running || current_target(&root).as_deref() != Some(running.as_str()) {
        return false;
    }
    rollback(&root, &pending)
}

/// The first `Welcome` of this version: the update is confirmed.
pub fn confirm() {
    if let Some((root, running)) = running_version() {
        confirm_in(&root, &running);
    }
}

fn confirm_in(root: &Path, running: &str) {
    let (root, running) = (root.to_path_buf(), running.to_string());
    if read_pending(&root).is_some_and(|p| p.new == running) {
        // This version is what is meant to run: a failure recorded for it is
        // over, and must not mark the node as rolled back for ever.
        if read_failed(&root).is_some_and(|f| f.version == running) {
            let _ = std::fs::remove_file(root.join(FAILED));
        }
        let _ = std::fs::remove_file(root.join(PENDING));
        tracing::info!(version = %running, "the update is confirmed: the control plane welcomed it");
    }
}

pub fn install(request: &InstallBundle) -> Result<BundleInstalled, OpError> {
    // `current` is the link itself: a directory of that name would be created
    // under it and the "switch" would then replace the link with itself.
    if request.dir_name.is_empty()
        || request.dir_name.contains('/')
        || request.dir_name.starts_with('.')
        || request.dir_name == CURRENT
    {
        return Err(err(format!(
            "unsafe bundle dir name {:?}",
            request.dir_name
        )));
    }
    let root = install_root()?;
    let target = root.join(&request.dir_name);
    std::fs::create_dir_all(&target)
        .map_err(|e| err(format!("could not create {}: {e}", target.display())))?;

    // Extract the tarball via the system `tar`, exactly as the SSH installer
    // does on the node, so the on-disk result is identical.
    let staged = root.join(format!(".{}.tar.gz", request.dir_name));
    std::fs::write(&staged, &request.tarball)
        .map_err(|e| err(format!("could not stage the bundle: {e}")))?;

    // The bundle is only as trustworthy as the mTLS channel it arrived on, but
    // a misrouted or malicious archive should not be able to write outside
    // `target` regardless — so every member is checked before anything is
    // unpacked. That listing check is the whole guard: extraction below uses
    // only `-xzf`, which every tar the agent meets (GNU on DGX OS, bsdtar on a
    // developer Mac) accepts. GNU tar also strips a leading `/` by default.
    // An earlier revision added `--no-absolute-names` here as a belt-and-braces
    // flag; it is not a GNU tar option, and on the node it made every
    // self-update fail with "unrecognized option" — a portable flag set matters
    // more than a redundant one.
    if let Err(e) = validate_tar_members(&staged) {
        let _ = std::fs::remove_file(&staged);
        return Err(e);
    }

    let extracted = extract_bundle(&staged, &target);
    let _ = std::fs::remove_file(&staged);
    extracted?;

    // A build this agent already rolled back from is not installed again
    // unless the operator asks: the next sweep would otherwise push it, and
    // restart onto it, for ever.
    if let Ok(digest) = digest_of(&target.join("bin/spark-pulse-agent")) {
        if let Err(refusal) =
            refuse_failed(read_failed(&root).as_ref(), &digest, request.retry_failed)
        {
            if current_target(&root).as_deref() != Some(request.dir_name.as_str()) {
                let _ = std::fs::remove_dir_all(&target);
            }
            return Err(refusal);
        }
    }

    // The new binary must actually run before we point `current` at it: a
    // bundle for the wrong architecture would otherwise brick the node on the
    // next restart, with no agent left to fix it.
    let binary = target.join("bin/spark-pulse-agent");
    let mut version = Command::new(&binary);
    version.arg("--version");
    let versioned = bounded::run(version, VERSION_TIMEOUT)
        .map_err(|e| err(format!("the new binary does not run: {e}")))?;
    if versioned.timed_out() {
        return Err(err(format!(
            "the new binary did not answer --version within {}s; not switching to it",
            VERSION_TIMEOUT.as_secs()
        )));
    }
    if !versioned.status.is_some_and(|s| s.success()) {
        return Err(err(
            "the new binary did not answer --version; not switching to it",
        ));
    }

    // The helper that came with the bundle, if any, is checked the same way but
    // **advisory**, and off this path: a detached thread runs it with
    // `--version` and logs, so a slow or wedged helper never delays the reply
    // or fails the update. What it reports is read from the facts after the
    // restart (`helper_staged_runs`). Nothing here starts or installs it.
    let helper = target.join("bin").join(crate::facts::HELPER_NAME);
    if helper.is_file() {
        std::thread::spawn(move || {
            if !crate::facts::helper_runs(&helper) {
                tracing::warn!(
                    path = %helper.display(),
                    "the staged helper did not answer --version; the update is \
                     unaffected, and it is reported as not running",
                );
            }
        });
    }

    // The helper in the bundle is staged for the helper's own update
    // action (#302). Advisory like the check above: a missing or unwritable
    // stage never fails the agent's update; the control plane reads what the
    // stage holds from the agent's facts and says why when it is not ready.
    match stage_helper(&target, Path::new(HELPER_STAGE_DIR)) {
        Ok(()) => {}
        Err(StageError::NoHelper(why)) => {
            tracing::info!(reason = %why, "this bundle carries no helper; nothing staged");
        }
        Err(StageError::Io(e)) => {
            tracing::warn!(error = %e, "the bundle's helper could not be staged");
        }
    }

    // The version this install replaces, read before we repoint — kept
    // through the prune so a manual rollback still has a binary to point at.
    let previous = std::fs::read_link(root.join("current"))
        .ok()
        .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()));

    // What the switch points at must be on disk before it is the thing the
    // next boot runs: a power cut between a renamed link and unwritten data
    // would leave `current` naming a binary that is not there.
    sync_tree(&target).map_err(|e| err(format!("could not flush the new version to disk: {e}")))?;

    // The new version is on trial until it has been welcomed: written before
    // the switch, so a version that never gets as far as saying so is found
    // out by its own next start and returned to `previous`.
    if let Err(error) = begin_trial(&root, &request.dir_name, previous.as_deref()) {
        tracing::warn!(%error, "could not record the update as unconfirmed; it has no rollback");
    }

    // Repoint `current` atomically: write a new symlink to a temp name and
    // rename it over the old one, so a crash never leaves `current` dangling.
    repoint_current(&root, &request.dir_name)
        .map_err(|e| err(format!("could not repoint current: {e}")))?;

    // Old version directories otherwise accumulate forever, one per update.
    // Keep the one just installed and the one it replaced; delete the rest.
    prune_old_versions(&root, &request.dir_name, previous.as_deref());

    // Restart onto it — after this reply is sent, because restarting inline
    // ends this process before the CommandResult can flush. We can therefore
    // not observe the deferred restart's result; what we *can* do is refuse to
    // claim `restarting: true` unless a systemctl scope actually knows this
    // unit, and say so plainly when neither does.
    let restarting = match detect_restart_scope() {
        Some(scope) => {
            schedule_restart(scope);
            tracing::info!(
                unit = UNIT,
                scope = if scope.is_empty() { "system" } else { scope },
                "scheduled a self-restart onto the new bundle",
            );
            true
        }
        None => {
            tracing::warn!(
                unit = UNIT,
                path = %target.display(),
                "the new bundle is staged and 'current' repointed, but neither \
                 'systemctl --user' nor 'systemctl' knows this unit; it will \
                 take effect on the next restart, which must be triggered by \
                 hand — reporting restarting=false",
            );
            false
        }
    };

    Ok(BundleInstalled {
        version: request.version.clone(),
        path: target.to_string_lossy().into_owned(),
        restarting,
    })
}

/// Where the helper's `UpdateHelper` action reads from (#250 creates it, owned
/// by the agent user, mode 0700). The agent writes here and nothing it writes
/// is ever executed by root without the helper's own signature check (#299).
pub use crate::facts::HELPER_STAGE_DIR;

/// Why a bundle's helper was not staged: the expected case (a helper-less
/// bundle) apart from a real failure.
#[derive(Debug)]
pub enum StageError {
    NoHelper(String),
    Io(String),
}

impl std::fmt::Display for StageError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StageError::NoHelper(s) | StageError::Io(s) => f.write_str(s),
        }
    }
}

/// The fixed names `UpdateHelper` opens (`helper/src/update.rs`).
const STAGE_FILES: [(&str, &str); 3] = [
    ("bin/spark-pulse-helper", "spark-pulse-helper"),
    ("bin/spark-pulse-helper.sig", "spark-pulse-helper.sig"),
    ("bin/spark-pulse-helper.cert", "spark-pulse-helper.cert"),
];

/// The files of `bundle` that go to the stage: the helper with its `.sig` and
/// `.cert` when it is signed, the helper alone otherwise (#356: a helper with
/// no roots installs it unsigned when root's switch allows; with roots it
/// refuses it for want of a signature, so staging it is harmless). `None` when
/// the bundle carries no helper.
fn stage_set(bundle: &Path) -> Option<&'static [(&'static str, &'static str)]> {
    let has = |from: &str| bundle.join(from).is_file();
    if !has(STAGE_FILES[0].0) {
        None
    } else if has(STAGE_FILES[1].0) && has(STAGE_FILES[2].0) {
        Some(&STAGE_FILES)
    } else {
        Some(&STAGE_FILES[..1])
    }
}

/// Copy the helper (with its `.sig` and `.cert` when the bundle has them) and a
/// `.meta` naming version, protocol, target and the binary's digest, from an
/// unpacked bundle into `stage`. Each file is written under a temporary name
/// and renamed, and the `.meta` goes first (removed) and last (written), so a
/// half-staged set is never complete. The helper decides what it accepts: an
/// unsigned set only when it has no roots and root allows it.
pub fn stage_helper(bundle: &Path, stage: &Path) -> Result<(), StageError> {
    use StageError::{Io, NoHelper};
    let Some(files) = stage_set(bundle) else {
        // An older set must not stay valid beside a bundle that has none.
        let _ = std::fs::remove_file(stage.join("spark-pulse-helper.meta"));
        return Err(NoHelper(format!(
            "the bundle carries no {}",
            STAGE_FILES[0].0
        )));
    };
    stage_files(bundle, stage, files).map_err(Io)
}

/// At startup: stage the helper of the bundle this agent was unpacked from, when
/// the stage is empty or holds something else. An agent that was updated by one
/// too old to stage (N-1) never staged it, and the control plane has no other
/// way to know. The control node's agent runs from the wheel, not a bundle, and
/// stages the helper beside it there ([`stage_wheel_helper`]). Anything else (a
/// source build) is left alone.
pub fn stage_own_bundle(exe: &Path, stage: &Path) {
    if let Some(target) = crate::facts::wheel_helper_target(exe) {
        match stage_wheel_helper(exe, &target, stage) {
            Ok(true) => tracing::info!("staged the helper this agent's package ships"),
            Ok(false) => {}
            Err(e) => {
                tracing::warn!(error = %e, "the package's helper could not be staged");
            }
        }
        return;
    }
    let Some(bundle) = exe.parent().and_then(|bin| bin.parent()) else {
        return;
    };
    if !bundle.join("BUNDLE.json").is_file() || !bundle.join("bin/spark-pulse-helper").is_file() {
        return;
    }
    let Some(files) = stage_set(bundle) else {
        return;
    };
    let same = |from: &str, name: &str| match (
        std::fs::read(bundle.join(from)),
        std::fs::read(stage.join(name)),
    ) {
        (Ok(a), Ok(b)) => a == b,
        _ => false,
    };
    // The whole `.meta` must be the one this agent would write now (version,
    // protocol, target and sha256): an older format or another release's is
    // rewritten.
    let meta_current = expected_meta(bundle).ok().is_some_and(|want| {
        std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).is_ok_and(|got| got == want)
    });
    // A stale `.sig` beside an unsigned set is not current either.
    let sig_state = |name: &str| stage.join(name).exists();
    let current = meta_current
        && files.iter().all(|(from, name)| same(from, name))
        && (files.len() == STAGE_FILES.len()
            || !(sig_state("spark-pulse-helper.sig") || sig_state("spark-pulse-helper.cert")));
    if current {
        return;
    }
    match stage_helper(bundle, stage) {
        Ok(()) => tracing::info!("staged the helper of this agent's own bundle"),
        Err(StageError::NoHelper(why)) => {
            tracing::info!(reason = %why, "this agent's bundle carries no helper");
        }
        Err(StageError::Io(e)) => {
            tracing::warn!(error = %e, "this agent's own helper could not be staged");
        }
    }
}

/// Stage the helper the wheel ships beside `exe` (#619): no bundle is ever sent
/// to the control node, whose agent restarts with the package, so this is how
/// its stage follows a release. `Ok(false)` when there is nothing to do: no
/// stage directory (no helper was ever installed here), no helper in the
/// package, or a stage that already holds it.
fn stage_wheel_helper(exe: &Path, target: &str, stage: &Path) -> Result<bool, String> {
    let Some(dir) = exe.parent() else {
        return Ok(false);
    };
    let helper = dir.join(format!("{}-{target}", crate::facts::HELPER_NAME));
    if !stage.is_dir() || !helper.is_file() {
        return Ok(false);
    }
    let beside = |ext: &str| PathBuf::from(format!("{}{ext}", helper.display()));
    // Written by `scripts/build-helper.sh`: the version is its last word.
    let recorded = std::fs::read_to_string(beside(".version"))
        .map_err(|e| format!("cannot read the helper's version: {e}"))?;
    let version = recorded
        .split_whitespace()
        .last()
        .ok_or("the helper's version file is empty")?;
    let digest = digest_of(&helper).map_err(|e| format!("cannot read the helper: {e}"))?;
    // The agent and the helper come from one release, so its protocol is ours.
    let meta = format!(
        "version={version}\nprotocol={}\ntarget={target}\nsha256={digest}\n",
        spark_pulse_helper::PROTOCOL_VERSION
    );
    let mut files = vec![(helper.clone(), STAGE_FILES[0].1)];
    if beside(".sig").is_file() && beside(".cert").is_file() {
        files.push((beside(".sig"), STAGE_FILES[1].1));
        files.push((beside(".cert"), STAGE_FILES[2].1));
    }
    let same = |from: &Path, name: &str| match (digest_of(from), digest_of(&stage.join(name))) {
        (Ok(a), Ok(b)) => a == b,
        _ => false,
    };
    let stale_signature = files.len() == 1
        && STAGE_FILES[1..]
            .iter()
            .any(|(_, name)| stage.join(name).exists());
    if !stale_signature
        && std::fs::read_to_string(stage.join("spark-pulse-helper.meta"))
            .is_ok_and(|got| got == meta)
        && files.iter().all(|(from, name)| same(from, name))
    {
        return Ok(false);
    }
    write_stage(stage, &files, &meta)?;
    Ok(true)
}

fn digest_of(path: &Path) -> std::io::Result<String> {
    Ok(crate::facts::hex(Sha256::digest(std::fs::read(path)?)))
}

/// The `.meta` the bundle's helper is staged with: version, protocol, target,
/// and the digest `BUNDLE.json` records (always present for an unsigned set).
fn expected_meta(bundle: &Path) -> Result<String, String> {
    let manifest: serde_json::Value = std::fs::read(bundle.join("BUNDLE.json"))
        .map_err(|e| format!("no BUNDLE.json: {e}"))
        .and_then(|b| serde_json::from_slice(&b).map_err(|e| format!("BUNDLE.json: {e}")))?;
    let text = |key: &str| manifest.get(key).and_then(|v| v.as_str()).unwrap_or("");
    let protocol = manifest
        .get("helper_protocol")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    if text("helper_version").is_empty() || text("helper_target").is_empty() || protocol == 0 {
        return Err("BUNDLE.json does not name the helper's version, target and protocol".into());
    }
    let mut meta = format!(
        "version={}\nprotocol={protocol}\ntarget={}\n",
        text("helper_version"),
        text("helper_target")
    );
    // Always the digest of the helper that is staged: the manifest's when it
    // records one, else computed from the bytes (a signed set too, #356).
    let digest = match text("helper_sha256") {
        "" => crate::facts::hex(Sha256::digest(
            std::fs::read(bundle.join(STAGE_FILES[0].0))
                .map_err(|e| format!("cannot read the helper: {e}"))?,
        )),
        recorded => recorded.to_string(),
    };
    meta.push_str(&format!("sha256={digest}\n"));
    Ok(meta)
}

fn stage_files(bundle: &Path, stage: &Path, files: &[(&str, &str)]) -> Result<(), String> {
    let meta = expected_meta(bundle)?;
    // A digest the bundle records must be the bytes it describes.
    let recorded = std::fs::read(bundle.join("BUNDLE.json"))
        .ok()
        .and_then(|b| serde_json::from_slice::<serde_json::Value>(&b).ok())
        .and_then(|m| {
            m.get("helper_sha256")
                .and_then(|v| v.as_str())
                .map(String::from)
        })
        .unwrap_or_default();
    if !recorded.is_empty() {
        let bytes = std::fs::read(bundle.join(files[0].0))
            .map_err(|e| format!("cannot read the helper: {e}"))?;
        if crate::facts::hex(Sha256::digest(&bytes)) != recorded {
            return Err("the bundle's helper is not the one BUNDLE.json describes".into());
        }
    }
    let files: Vec<(PathBuf, &str)> = files
        .iter()
        .map(|(from, name)| (bundle.join(from), *name))
        .collect();
    write_stage(stage, &files, &meta)
}

/// Write a set into `stage`: the helper, alone or with its signature pair, and
/// the `.meta` last.
fn write_stage(stage: &Path, files: &[(PathBuf, &str)], meta: &str) -> Result<(), String> {
    let unsigned = files.len() == 1;
    // Invalidate the previous set first: no file of an old release may pair
    // with the new ones.
    let _ = std::fs::remove_file(stage.join("spark-pulse-helper.meta"));
    if unsigned {
        // A signature of an older release must not stay beside new bytes.
        for (_, name) in &STAGE_FILES[1..] {
            let _ = std::fs::remove_file(stage.join(name));
        }
    }
    for (from, name) in files {
        let tmp = stage.join(format!(".{name}.new"));
        std::fs::copy(from, &tmp).map_err(|e| format!("cannot stage {name}: {e}"))?;
        std::fs::rename(&tmp, stage.join(name)).map_err(|e| format!("cannot stage {name}: {e}"))?;
    }
    let tmp = stage.join(".spark-pulse-helper.meta.new");
    std::fs::write(&tmp, meta).map_err(|e| format!("cannot stage the metadata: {e}"))?;
    std::fs::rename(&tmp, stage.join("spark-pulse-helper.meta"))
        .map_err(|e| format!("cannot stage the metadata: {e}"))
}

/// Unpack the staged archive into `target` with `tar -xzf`.
///
/// Factored out so a test can run the real command: the flag set here must
/// be one every tar the agent meets accepts, and the only way to know is to
/// execute it — CI does, on GNU tar. (`--no-absolute-names` once lived here;
/// GNU tar has no such option and every self-update on a node failed.)
fn extract_bundle(staged: &Path, target: &Path) -> Result<(), OpError> {
    let extract = Command::new("tar")
        .args(["-xzf"])
        .arg(staged)
        .arg("-C")
        .arg(target)
        .output()
        .map_err(|e| OpError::new("NativeRuntimeError", format!("could not run tar: {e}")))?;
    if !extract.status.success() {
        return Err(OpError::new(
            "NativeRuntimeError",
            format!(
                "unpacking the bundle failed: {}",
                String::from_utf8_lossy(&extract.stderr).trim()
            ),
        ));
    }
    Ok(())
}

/// Reject a tar member whose path would land outside the extraction root: an
/// absolute path, or any `..` component. `tar -xzf` alone would follow either
/// straight through `-C target`.
fn is_unsafe_member(name: &str) -> bool {
    let path = Path::new(name);
    path.is_absolute()
        || path
            .components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
}

/// List the staged archive's members and refuse it if any is unsafe, before
/// `tar` is asked to extract a single byte.
fn validate_tar_members(archive: &Path) -> Result<(), OpError> {
    let listing = Command::new("tar")
        .arg("-tzf")
        .arg(archive)
        .output()
        .map_err(|e| err(format!("could not inspect the bundle: {e}")))?;
    if !listing.status.success() {
        return Err(err(format!(
            "could not list the bundle's contents: {}",
            String::from_utf8_lossy(&listing.stderr).trim()
        )));
    }
    let names = String::from_utf8_lossy(&listing.stdout);
    for name in names.lines() {
        if is_unsafe_member(name) {
            return Err(err(format!(
                "the bundle contains an unsafe member path: {name:?}"
            )));
        }
    }
    Ok(())
}

/// Which systemctl scope manages this agent's unit: `Some("--user")`,
/// `Some("")` (system), or `None` when neither knows it.
///
/// `systemctl cat` succeeds only for a unit the scope can see, so it is a cheap
/// way to learn where a restart should be sent — and whether one can be sent at
/// all — without waiting for the deferred restart to fail.
fn detect_restart_scope() -> Option<&'static str> {
    if cfg!(target_os = "macos") {
        let mut command = Command::new("launchctl");
        command.args(["print", &launchd_job()]);
        let output = bounded::run(command, PROBE_TIMEOUT).ok()?;
        return output
            .status
            .is_some_and(|s| s.success())
            .then_some("launchd");
    }
    for scope in ["--user", ""] {
        let mut command = Command::new("systemctl");
        if !scope.is_empty() {
            command.arg(scope);
        }
        command.arg("cat").arg(UNIT);
        if let Ok(output) = bounded::run(command, PROBE_TIMEOUT) {
            if output.status.map(|s| s.success()).unwrap_or(false) {
                return Some(scope);
            }
        }
    }
    None
}

/// This agent's launchd job, in the domain its installer loads it into.
fn launchd_job() -> String {
    // SAFETY: getuid never fails.
    let uid = unsafe { libc::getuid() };
    format!("user/{uid}/{}", crate::render::LAUNCHD_LABEL)
}

/// Restart this agent's unit, detached, after a short delay.
///
/// `scope` is what `detect_restart_scope` found (`"--user"` or `""` for the
/// system manager); the delay lets the reply reach the control plane before
/// the process is replaced. Detached with `setsid` so it outlives this process
/// being torn down. The restart's own outcome is recorded by systemd in the
/// unit's journal — this process is gone before it completes.
fn schedule_restart(scope: &str) {
    if scope == "launchd" {
        // launchd does the restart itself, so the request only has to be made:
        // a thread is enough, and a Mac has no `setsid` command.
        std::thread::spawn(|| {
            std::thread::sleep(Duration::from_secs(1));
            // Asked and granted, this process is about to be stopped.
            match Command::new("launchctl")
                .args(["kickstart", "-k", &launchd_job()])
                .status()
            {
                Ok(status) if status.success() => {}
                Ok(status) => tracing::warn!(%status, "launchd refused to restart the agent"),
                Err(error) => tracing::warn!(%error, "could not ask launchd for a restart"),
            }
        });
        return;
    }
    let restart = if scope.is_empty() {
        format!("systemctl restart {UNIT}")
    } else {
        format!("systemctl {scope} restart {UNIT}")
    };
    let _ = Command::new("setsid")
        .args(["sh", "-c", &format!("sleep 1; {restart}")])
        .spawn();
}

/// Delete version directories this install has superseded.
///
/// Everything under the root that is a plain directory — not `current`, not the
/// dot-prefixed staging temps — and is neither the version just installed nor
/// the one it replaced is removed. A failure to prune is logged, never fatal:
/// a stale directory wastes disk, but refusing the update over it would be
/// worse.
fn prune_old_versions(root: &Path, keep_new: &str, keep_prev: Option<&str>) {
    let entries = match std::fs::read_dir(root) {
        Ok(entries) => entries,
        Err(error) => {
            tracing::warn!(%error, "could not read the install root to prune old versions");
            return;
        }
    };
    for entry in entries.flatten() {
        let raw = entry.file_name();
        let name = raw.to_string_lossy();
        if name == "current" || name.starts_with('.') {
            continue;
        }
        if name == keep_new || Some(name.as_ref()) == keep_prev {
            continue;
        }
        if !entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        let path = entry.path();
        match std::fs::remove_dir_all(&path) {
            Ok(()) => tracing::info!(dir = %path.display(), "pruned a superseded agent version"),
            Err(error) => {
                tracing::warn!(%error, dir = %path.display(), "could not prune an old agent version")
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::{extract_bundle, install, prune_old_versions, stage_helper, validate_tar_members};
    use crate::proto::InstallBundle;
    use sha2::{Digest, Sha256};
    use std::path::{Path, PathBuf};

    /// Build a `.tar.gz` at `path` containing one member named `member_name`,
    /// writing the name straight into the header's raw bytes so a crafted
    /// `..`/absolute path — which the crate's own `set_path` refuses to
    /// produce, because it is meant for well-behaved archives — reaches the
    /// archive exactly as an adversarial one would.
    fn write_archive_with_member(path: &std::path::Path, member_name: &str) {
        let file = std::fs::File::create(path).unwrap();
        let enc = flate2::write::GzEncoder::new(file, flate2::Compression::default());
        let mut builder = tar::Builder::new(enc);
        let data = b"x";
        let mut header = tar::Header::new_gnu();
        let name_field = &mut header.as_gnu_mut().unwrap().name;
        let bytes = member_name.as_bytes();
        name_field[..bytes.len()].copy_from_slice(bytes);
        header.set_size(data.len() as u64);
        header.set_cksum();
        builder.append(&header, &data[..]).unwrap();
        builder.into_inner().unwrap().finish().unwrap();
    }

    #[test]
    fn a_bundle_cannot_be_named_after_the_link() {
        for name in ["current", ".hidden", "a/b", ""] {
            let request = InstallBundle {
                dir_name: name.to_string(),
                ..Default::default()
            };
            let error = install(&request).unwrap_err();
            assert!(error.message.contains("unsafe bundle dir name"), "{name}");
        }
    }

    fn on_trial(starts: u32) -> Pending {
        Pending {
            new: "1.4.0".into(),
            previous: "1.3.0".into(),
            starts,
        }
    }

    #[test]
    fn an_unconfirmed_version_is_counted_and_then_judged_by_its_own_starts() {
        assert_eq!(judge(None, "1.4.0", Some("1.4.0")), Verdict::Nothing);
        // Counted on each of its first starts.
        assert_eq!(
            judge(Some(on_trial(0)), "1.4.0", Some("1.4.0")),
            Verdict::Count(on_trial(1))
        );
        assert_eq!(
            judge(Some(on_trial(2)), "1.4.0", Some("1.4.0")),
            Verdict::Count(on_trial(3))
        );
        // Out of starts: back to the one before.
        assert_eq!(
            judge(
                Some(on_trial(MAX_UNCONFIRMED_STARTS)),
                "1.4.0",
                Some("1.4.0")
            ),
            Verdict::RollBack(on_trial(MAX_UNCONFIRMED_STARTS))
        );
        // `current` names something else (a manual switch, a rollback already
        // done): the record is stale. A process that is not the version on
        // trial does not judge it.
        assert_eq!(
            judge(Some(on_trial(1)), "1.4.0", Some("1.3.0")),
            Verdict::Forget
        );
        assert_eq!(
            judge(Some(on_trial(1)), "1.3.0", Some("1.4.0")),
            Verdict::Nothing
        );
    }

    #[test]
    fn the_record_round_trips_and_refuses_unsafe_names() {
        let pending = on_trial(2);
        assert_eq!(Pending::parse(&pending.render()), Some(pending));
        assert_eq!(Pending::parse("new=../x\nprevious=1.3.0\nstarts=1\n"), None);
        assert_eq!(
            Pending::parse("new=current\nprevious=1.3.0\nstarts=1\n"),
            None
        );
        assert_eq!(
            Pending::parse("new=1.4.0\nprevious=1.3.0\nstarts=x\n"),
            None
        );
    }

    fn install_layout(root: &Path) {
        for version in ["1.3.0", "1.4.0"] {
            let bin = root.join(version).join("bin");
            std::fs::create_dir_all(&bin).unwrap();
            std::fs::write(bin.join("spark-pulse-agent"), b"#!/bin/sh\n").unwrap();
        }
        std::os::unix::fs::symlink("1.4.0", root.join("current")).unwrap();
        record_pending(root, "1.4.0", "1.3.0").unwrap();
    }

    #[test]
    fn a_version_that_never_comes_up_is_put_back_after_its_starts() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        for _ in 0..MAX_UNCONFIRMED_STARTS {
            assert!(!rollback_in(root, "1.4.0"), "still on trial");
        }
        assert_eq!(current_target(root).as_deref(), Some("1.4.0"));
        assert!(rollback_in(root, "1.4.0"), "out of starts");
        assert_eq!(current_target(root).as_deref(), Some("1.3.0"));
        assert!(!root.join(PENDING).exists(), "the trial is over");
        // The version it went back to starts as normal.
        assert!(!rollback_in(root, "1.3.0"));
    }

    #[test]
    fn starts_that_reached_a_failed_dial_or_a_clean_stop_are_given_back() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        // Five restarts with the control plane down: each counts at its start
        // and is given back when its dial fails. Never rolled back.
        for _ in 0..5 {
            assert!(!rollback_in(root, "1.4.0"));
            forgive_in(root, "1.4.0");
        }
        assert_eq!(read_pending(root).unwrap().starts, 0);
        assert_eq!(current_target(root).as_deref(), Some("1.4.0"));
        // Starts that never got as far as a dial stay counted, and roll back.
        for _ in 0..MAX_UNCONFIRMED_STARTS {
            assert!(!rollback_in(root, "1.4.0"));
        }
        assert!(rollback_in(root, "1.4.0"));
        // A version that is not on trial gives nothing back.
        forgive_in(root, "1.3.0");
    }

    #[test]
    fn a_start_that_connected_and_died_before_welcome_is_never_forgiven() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        // A crash-looping build: counted, dials fine, then fails before Welcome.
        // A later failed dial in the same process does not give the start back,
        // and nothing else does (a crash runs no shutdown path).
        for expected in 1..=MAX_UNCONFIRMED_STARTS {
            let start = Start::default();
            assert!(!rollback_in_with(root, "1.4.0", &start));
            start
                .dialed
                .store(true, std::sync::atomic::Ordering::SeqCst);
            start.failed_dial(root, "1.4.0");
            assert_eq!(read_pending(root).unwrap().starts, expected);
        }
        assert!(rollback_in(root, "1.4.0"), "rolled back after its starts");
    }

    #[test]
    fn a_start_that_never_dialled_is_given_back_once_by_a_failed_dial_or_a_signal() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        let start = Start::default();
        assert!(!rollback_in_with(root, "1.4.0", &start));
        assert_eq!(read_pending(root).unwrap().starts, 1);
        start.failed_dial(root, "1.4.0");
        assert_eq!(read_pending(root).unwrap().starts, 0);
        // Once per process: a second failed dial or the stop gives nothing more.
        start.failed_dial(root, "1.4.0");
        start.forgive(root, "1.4.0");
        assert_eq!(read_pending(root).unwrap().starts, 0);
        // A stop by signal gives it back too.
        let start = Start::default();
        assert!(!rollback_in_with(root, "1.4.0", &start));
        start.forgive(root, "1.4.0");
        assert_eq!(read_pending(root).unwrap().starts, 0);
    }

    #[test]
    fn a_failure_marker_ends_when_that_version_is_confirmed_or_is_the_one_running() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        record_failed(
            root,
            &Failed {
                version: "1.4.0".into(),
                sha256: "abc".into(),
            },
        );
        assert!(read_failed(root).is_some());
        // What `confirm` does for the version that was welcomed.
        confirm_in(root, "1.4.0");
        assert!(read_failed(root).is_none() && read_pending(root).is_none());
    }

    #[test]
    fn a_rolled_back_build_is_remembered_by_its_digest_and_refused_unless_asked_again() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        for _ in 0..=MAX_UNCONFIRMED_STARTS {
            rollback_in(root, "1.4.0");
        }
        let failed = read_failed(root).expect("the rollback records what failed");
        assert_eq!(failed.version, "1.4.0");
        assert_eq!(
            failed.sha256,
            digest_of(&root.join("1.4.0/bin/spark-pulse-agent")).unwrap()
        );
        let refusal = refuse_failed(Some(&failed), &failed.sha256, false).unwrap_err();
        assert_eq!(refusal.kind, ROLLED_BACK);
        assert!(refusal.message.contains("1.4.0"), "{}", refusal.message);
        // An operator's explicit update, or a different build, is tried.
        assert!(refuse_failed(Some(&failed), &failed.sha256, true).is_ok());
        assert!(refuse_failed(Some(&failed), "another-digest", false).is_ok());
        assert!(refuse_failed(None, &failed.sha256, false).is_ok());
    }

    #[test]
    fn a_reinstall_under_the_same_name_does_not_inherit_a_stale_count() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        write_pending(root, &on_trial(2)).unwrap();
        // The version on trial, installed again: its trial starts over.
        begin_trial(root, "1.4.0", Some("1.4.0")).unwrap();
        assert_eq!(read_pending(root).unwrap().starts, 0);
        assert_eq!(read_pending(root).unwrap().previous, "1.3.0");
        // Another name over a record for a different version: the record goes.
        begin_trial(root, "1.5.0", Some("1.5.0")).unwrap();
        assert!(read_pending(root).is_none());
        // A real update records a new trial.
        begin_trial(root, "1.5.0", Some("1.4.0")).unwrap();
        assert_eq!(read_pending(root).unwrap().new, "1.5.0");
    }

    #[test]
    fn a_directory_that_will_not_flush_after_the_rename_is_not_a_failed_switch() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        // The switch itself succeeds; the flush is only warned about.
        repoint_current(root, "1.3.0").unwrap();
        assert_eq!(current_target(root).as_deref(), Some("1.3.0"));
    }

    #[test]
    fn a_confirmed_version_is_never_rolled_back() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        assert!(!rollback_in(root, "1.4.0"));
        // What `confirm` does once welcomed.
        std::fs::remove_file(root.join(PENDING)).unwrap();
        for _ in 0..10 {
            assert!(!rollback_in(root, "1.4.0"));
        }
        assert_eq!(current_target(root).as_deref(), Some("1.4.0"));
    }

    #[test]
    fn a_rollback_with_no_binary_to_return_to_stays_put_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        install_layout(root);
        std::fs::remove_dir_all(root.join("1.3.0")).unwrap();
        assert!(!rollback(root, &on_trial(3)));
        assert_eq!(current_target(root).as_deref(), Some("1.4.0"));
    }

    #[test]
    fn pruning_keeps_the_new_and_previous_versions_and_deletes_the_rest() {
        let root = tempfile::tempdir().unwrap();
        let root = root.path();
        for version in ["1.0.0", "1.1.0", "1.2.0", "1.3.0"] {
            std::fs::create_dir(root.join(version)).unwrap();
        }
        // Things pruning must never touch: the symlink, a staging temp, a file.
        std::os::unix::fs::symlink("1.3.0", root.join("current")).unwrap();
        std::fs::create_dir(root.join(".1.3.0.tar.gz")).unwrap();
        std::fs::write(root.join("a-file"), b"x").unwrap();

        prune_old_versions(root, "1.3.0", Some("1.2.0"));

        assert!(root.join("1.3.0").is_dir(), "the new version stays");
        assert!(root.join("1.2.0").is_dir(), "the prior version stays");
        assert!(!root.join("1.1.0").exists(), "an older version is pruned");
        assert!(!root.join("1.0.0").exists(), "an older version is pruned");
        assert!(root.join("current").exists(), "the symlink is untouched");
        assert!(
            root.join(".1.3.0.tar.gz").exists(),
            "a staging temp is left"
        );
        assert!(root.join("a-file").exists(), "a non-version file is left");
    }

    #[test]
    fn pruning_with_no_previous_keeps_only_the_new_version() {
        let root = tempfile::tempdir().unwrap();
        let root = root.path();
        for version in ["1.0.0", "1.1.0"] {
            std::fs::create_dir(root.join(version)).unwrap();
        }
        prune_old_versions(root, "1.1.0", None);
        assert!(root.join("1.1.0").is_dir());
        assert!(!root.join("1.0.0").exists());
    }

    fn req(dir: &str) -> InstallBundle {
        InstallBundle {
            tarball: b"x".to_vec(),
            dir_name: dir.to_string(),
            version: "1.0.0".to_string(),
            retry_failed: false,
        }
    }

    #[test]
    fn an_unsafe_dir_name_is_refused_before_touching_anything() {
        for bad in ["", "..", "a/b", "../evil", ".hidden"] {
            let e = install(&req(bad)).unwrap_err();
            assert!(
                e.message.contains("unsafe bundle dir name"),
                "{bad:?}: {}",
                e.message
            );
        }
    }

    #[test]
    fn a_tar_member_with_a_parent_dir_component_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let archive = dir.path().join("evil.tar.gz");
        write_archive_with_member(&archive, "../evil");

        let e = validate_tar_members(&archive).unwrap_err();
        assert!(e.message.contains("unsafe member path"), "{}", e.message);
    }

    #[test]
    fn a_tar_member_with_an_absolute_path_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let archive = dir.path().join("evil.tar.gz");
        write_archive_with_member(&archive, "/etc/passwd");

        let e = validate_tar_members(&archive).unwrap_err();
        assert!(e.message.contains("unsafe member path"), "{}", e.message);
    }

    #[test]
    fn a_tar_with_only_safe_members_passes_validation() {
        let dir = tempfile::tempdir().unwrap();
        let archive = dir.path().join("fine.tar.gz");
        write_archive_with_member(&archive, "bin/spark-pulse-agent");

        validate_tar_members(&archive).unwrap();
    }

    #[test]
    fn extraction_runs_with_flags_every_tar_accepts() {
        // Executes the real `tar` command, so this fails on CI's GNU tar if a
        // flag it does not know ever creeps back in — the exact regression
        // that broke self-update on every node when `--no-absolute-names`
        // (not a GNU tar option) was added as a "redundant" guard.
        let dir = tempfile::tempdir().unwrap();
        let archive = dir.path().join("bundle.tar.gz");
        write_archive_with_member(&archive, "bin/spark-pulse-agent");
        let target = dir.path().join("out");
        std::fs::create_dir(&target).unwrap();

        extract_bundle(&archive, &target).unwrap();

        assert!(target.join("bin/spark-pulse-agent").is_file());
    }

    #[test]
    fn a_staged_helper_that_will_not_run_is_advisory() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let broken = dir.path().join("spark-pulse-helper");
        std::fs::write(&broken, b"not an executable").unwrap();
        std::fs::set_permissions(&broken, std::fs::Permissions::from_mode(0o755)).unwrap();

        // Reported as "staged, does not run", never as an error.
        let (sha, runs) = crate::facts::inspect_helper(&broken);
        assert_eq!(sha.len(), 64);
        assert!(!runs);

        let working = dir.path().join("ok");
        std::fs::write(&working, b"#!/bin/sh\nexit 0\n").unwrap();
        std::fs::set_permissions(&working, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert!(crate::facts::inspect_helper(&working).1);

        assert_eq!(
            crate::facts::inspect_helper(&dir.path().join("absent")),
            (String::new(), false)
        );
    }

    fn bundle_with_helper(dir: &Path, signed: bool) {
        bundle_with_helper_from(dir, signed, true)
    }

    fn bundle_with_helper_from(dir: &Path, signed: bool, recorded: bool) {
        std::fs::create_dir_all(dir.join("bin")).unwrap();
        std::fs::write(dir.join("bin/spark-pulse-helper"), b"helper").unwrap();
        if signed {
            std::fs::write(dir.join("bin/spark-pulse-helper.sig"), b"sig").unwrap();
            std::fs::write(dir.join("bin/spark-pulse-helper.cert"), b"cert").unwrap();
        }
        let sha = if recorded {
            format!(
                r#","helper_sha256":"{}""#,
                crate::facts::hex(Sha256::digest(b"helper"))
            )
        } else {
            String::new()
        };
        std::fs::write(
            dir.join("BUNDLE.json"),
            format!(
                r#"{{"helper_version":"1.2.3","helper_protocol":1,"helper_target":"aarch64-unknown-linux-gnu"{sha}}}"#
            ),
        )
        .unwrap();
    }

    #[test]
    fn a_signed_helper_is_staged_under_the_fixed_names() {
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        std::fs::create_dir(&stage).unwrap();
        bundle_with_helper(&bundle, true);
        stage_helper(&bundle, &stage).unwrap();
        for name in [
            "spark-pulse-helper",
            "spark-pulse-helper.sig",
            "spark-pulse-helper.cert",
        ] {
            assert!(stage.join(name).is_file(), "{name}");
        }
        assert_eq!(
            std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).unwrap(),
            format!(
                "version=1.2.3\nprotocol=1\ntarget=aarch64-unknown-linux-gnu\nsha256={}\n",
                crate::facts::hex(Sha256::digest(b"helper"))
            )
        );
    }

    #[test]
    fn an_agent_stages_its_own_bundles_helper_when_the_stage_is_empty_or_stale() {
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        std::fs::create_dir(&stage).unwrap();
        bundle_with_helper(&bundle, true);
        let exe = bundle.join("bin/spark-pulse-agent");
        super::stage_own_bundle(&exe, &stage);
        assert_eq!(
            std::fs::read(stage.join("spark-pulse-helper")).unwrap(),
            b"helper"
        );
        assert!(stage.join("spark-pulse-helper.meta").is_file());
        // Stale: another release's bytes are replaced.
        std::fs::write(stage.join("spark-pulse-helper"), b"older").unwrap();
        super::stage_own_bundle(&exe, &stage);
        assert_eq!(
            std::fs::read(stage.join("spark-pulse-helper")).unwrap(),
            b"helper"
        );
        // Not a bundle: left alone.
        let other = dir.path().join("wheel/spark-pulse-agent");
        std::fs::remove_file(stage.join("spark-pulse-helper.meta")).unwrap();
        super::stage_own_bundle(&other, &stage);
        assert!(!stage.join("spark-pulse-helper.meta").exists());
    }

    #[test]
    fn the_control_nodes_agent_stages_the_helper_its_package_ships() {
        let dir = tempfile::tempdir().unwrap();
        let (bin, stage) = (dir.path().join("bin"), dir.path().join("s"));
        std::fs::create_dir(&bin).unwrap();
        let exe = bin.join("spark-pulse-agent-aarch64-unknown-linux-musl");
        let helper = bin.join("spark-pulse-helper-aarch64-unknown-linux-gnu");
        let beside = |ext: &str| PathBuf::from(format!("{}{ext}", helper.display()));
        let staged = |name: &str| std::fs::read(stage.join(name)).unwrap();
        std::fs::write(&helper, b"helper").unwrap();
        std::fs::write(beside(".version"), "2.17.0\n").unwrap();
        let run = || {
            super::stage_wheel_helper(
                &exe,
                &crate::facts::wheel_helper_target(&exe).unwrap(),
                &stage,
            )
        };

        // No stage directory: no helper was installed here, and none is made.
        assert_eq!(run(), Ok(false));
        assert!(!stage.exists());

        // An older release's signed set is replaced whole.
        std::fs::create_dir(&stage).unwrap();
        for name in ["spark-pulse-helper", "spark-pulse-helper.sig"] {
            std::fs::write(stage.join(name), b"older").unwrap();
        }
        super::stage_own_bundle(&exe, &stage);
        assert_eq!(staged("spark-pulse-helper"), b"helper");
        assert!(!stage.join("spark-pulse-helper.sig").exists());
        assert_eq!(
            String::from_utf8(staged("spark-pulse-helper.meta")).unwrap(),
            format!(
                "version=2.17.0\nprotocol={}\ntarget=aarch64-unknown-linux-gnu\nsha256={}\n",
                spark_pulse_helper::PROTOCOL_VERSION,
                crate::facts::hex(Sha256::digest(b"helper"))
            )
        );
        // Already there: not written again.
        assert_eq!(run(), Ok(false));

        // A signed package brings its pair.
        std::fs::write(beside(".sig"), b"sig").unwrap();
        std::fs::write(beside(".cert"), b"cert").unwrap();
        assert_eq!(run(), Ok(true));
        assert_eq!(staged("spark-pulse-helper.cert"), b"cert");
        assert_eq!(run(), Ok(false));

        // No recorded version: said, and the stage is left as it was.
        std::fs::remove_file(beside(".version")).unwrap();
        assert!(run().unwrap_err().contains("version"));
        assert!(stage.join("spark-pulse-helper.meta").is_file());
    }

    #[test]
    fn the_wheels_helper_is_named_from_the_agent_beside_it() {
        let target = |name: &str| crate::facts::wheel_helper_target(&Path::new("/x").join(name));
        assert_eq!(
            target("spark-pulse-agent-x86_64-unknown-linux-musl").as_deref(),
            Some("x86_64-unknown-linux-gnu")
        );
        assert_eq!(
            target("spark-pulse-agent-aarch64-apple-darwin").as_deref(),
            Some("aarch64-apple-darwin")
        );
        // A bundle's agent and a source build are not the wheel's.
        assert_eq!(target("spark-pulse-agent"), None);
    }

    #[test]
    fn an_unsigned_helper_is_staged_with_its_digest_and_no_signature() {
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        std::fs::create_dir(&stage).unwrap();
        // A signature of an older release is removed, not left beside new bytes.
        std::fs::write(stage.join("spark-pulse-helper.sig"), b"old").unwrap();
        std::fs::write(stage.join("spark-pulse-helper.cert"), b"old").unwrap();
        bundle_with_helper(&bundle, false);
        stage_helper(&bundle, &stage).unwrap();
        assert!(stage.join("spark-pulse-helper").is_file());
        assert!(!stage.join("spark-pulse-helper.sig").exists());
        assert!(!stage.join("spark-pulse-helper.cert").exists());
        let meta = std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).unwrap();
        assert!(meta.contains("sha256="), "{meta}");
        // The agent stages its own bundle's helper the same way.
        std::fs::remove_file(stage.join("spark-pulse-helper.meta")).unwrap();
        super::stage_own_bundle(&bundle.join("bin/spark-pulse-agent"), &stage);
        assert!(stage.join("spark-pulse-helper.meta").is_file());
    }

    #[test]
    fn a_stage_with_an_old_format_meta_is_rewritten_and_reports_whether_it_is_signed() {
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        std::fs::create_dir(&stage).unwrap();
        bundle_with_helper(&bundle, false);
        let exe = bundle.join("bin/spark-pulse-agent");
        super::stage_own_bundle(&exe, &stage);
        assert!(!crate::facts::stage_signed(&stage));
        // An older agent's meta: the same bytes, no `sha256=`.
        std::fs::write(
            stage.join("spark-pulse-helper.meta"),
            "version=1.2.3\nprotocol=1\ntarget=aarch64-unknown-linux-gnu\n",
        )
        .unwrap();
        super::stage_own_bundle(&exe, &stage);
        let meta = std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).unwrap();
        assert!(meta.contains("sha256="), "{meta}");
        // Another release's meta, digest and all, is rewritten too.
        let want = meta;
        std::fs::write(
            stage.join("spark-pulse-helper.meta"),
            want.replace("version=1.2.3", "version=1.2.2"),
        )
        .unwrap();
        super::stage_own_bundle(&exe, &stage);
        assert_eq!(
            std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).unwrap(),
            want
        );
        let signed = dir.path().join("signed");
        bundle_with_helper(&signed, true);
        stage_helper(&signed, &stage).unwrap();
        assert!(crate::facts::stage_signed(&stage));
    }

    #[test]
    fn an_unsigned_helper_with_no_recorded_digest_gets_a_computed_one_and_a_wrong_one_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        std::fs::create_dir(&stage).unwrap();
        bundle_with_helper_from(&bundle, false, false);
        stage_helper(&bundle, &stage).unwrap();
        let meta = std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).unwrap();
        assert!(
            meta.contains(&format!(
                "sha256={}",
                crate::facts::hex(Sha256::digest(b"helper"))
            )),
            "{meta}"
        );
        // A signed set carries it too.
        let signed = dir.path().join("signed");
        bundle_with_helper_from(&signed, true, false);
        stage_helper(&signed, &stage).unwrap();
        let meta = std::fs::read_to_string(stage.join("spark-pulse-helper.meta")).unwrap();
        assert!(meta.contains("sha256="), "{meta}");
        // A recorded digest that is not the bytes' is refused, nothing staged.
        let stage2 = dir.path().join("s2");
        std::fs::create_dir(&stage2).unwrap();
        bundle_with_helper(&bundle, false);
        std::fs::write(bundle.join("bin/spark-pulse-helper"), b"tampered").unwrap();
        assert!(stage_helper(&bundle, &stage2).is_err());
        assert_eq!(std::fs::read_dir(&stage2).unwrap().count(), 0);
    }

    #[test]
    fn a_bundle_with_no_helper_invalidates_a_stale_stage() {
        use super::StageError;
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        std::fs::create_dir(&stage).unwrap();
        bundle_with_helper(&bundle, true);
        stage_helper(&bundle, &stage).unwrap();
        let none = dir.path().join("u");
        std::fs::create_dir_all(none.join("bin")).unwrap();
        // The expected case is not an I/O failure, and the old `.meta` goes.
        assert!(matches!(
            stage_helper(&none, &stage),
            Err(StageError::NoHelper(_))
        ));
        assert!(!stage.join("spark-pulse-helper.meta").exists());
    }

    #[test]
    fn the_stage_facts_report_the_staged_binary_only_for_a_complete_set() {
        let dir = tempfile::tempdir().unwrap();
        let (bundle, stage) = (dir.path().join("b"), dir.path().join("s"));
        let exe = bundle.join("bin/spark-pulse-agent");
        bundle_with_helper(&bundle, true);
        // No stage directory: the reason names it, the digest is empty.
        let (sha, _, why) = crate::facts::stage_state(&stage, &exe);
        assert!(sha.is_empty() && why.contains("does not exist"), "{why}");
        std::fs::create_dir(&stage).unwrap();
        let (sha, _, why) = crate::facts::stage_state(&stage, &exe);
        assert!(sha.is_empty() && why.contains("incomplete"), "{why}");
        // The binary and its `.meta` are the set; `.sig` and `.cert` are the
        // helper's business, and an unsigned release has none.
        stage_helper(&bundle, &stage).unwrap();
        let (sha, _, why) = crate::facts::stage_state(&stage, &exe);
        assert_eq!(sha.len(), 64);
        assert!(why.is_empty());
        // A bundle that carries no helper says so, not "stage broken".
        let none = dir.path().join("u");
        std::fs::create_dir_all(none.join("bin")).unwrap();
        std::fs::remove_file(stage.join("spark-pulse-helper.meta")).unwrap();
        let (_, _, why) = crate::facts::stage_state(&stage, &none.join("bin/spark-pulse-agent"));
        assert_eq!(why, "the bundle carries no helper");
    }

    #[test]
    fn a_non_unit_install_refuses_rather_than_half_updating() {
        // The test binary is not laid out under a `current` symlink, so a
        // well-formed request is refused with the reason, not half-applied.
        let e = install(&req("1.26.0-abcdef")).unwrap_err();
        assert!(
            e.message.contains("not a unit-managed install"),
            "{}",
            e.message
        );
    }
}
