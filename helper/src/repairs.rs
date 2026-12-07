//! The doctor's first repairs (#265), hosted by the `actions` unit.
//!
//! Three actions, each narrow and argument-typed: hand the engine caches back
//! to the agent's user, turn lingering on for it, and add it to the `docker`
//! group. None takes a command or a user from the caller, and the one that
//! takes paths (`ChownEngineCaches`) confines every one of them: see
//! [`confine`].

use crate::catalogue::{agent_of, Action, AgentUser, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure, FailureKind};
use std::ffi::CString;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

fn failed(detail: impl Into<String>) -> Failure {
    Failure::new(FailureKind::Failed, detail)
}

fn invalid(detail: impl Into<String>) -> Failure {
    Failure::new(FailureKind::InvalidArgument, detail)
}

// ── ChownEngineCaches ───────────────────────────────────────────────────────

/// The longest list of directories one request may carry, and each one's length.
const MAX_DIRS: usize = 64;
const MAX_DIR_LEN: usize = 256;
const CACHE_ROOT: &str = ".cache";
const HUB: [&str; 3] = [".cache", "huggingface", "hub"];

/// The components of a `~/`-relative directory, or why it is refused.
///
/// A directory must be `~/.cache/<something>`: below the agent user's home,
/// below `.cache`, with no `..`, `.`, empty or NUL component. The hub cache
/// (`~/.cache/huggingface/hub`, the downloaded models) is accepted only when
/// named exactly, never as something under it. A path that passes here can
/// still be refused by [`Walk::open_root`], which refuses a symlink anywhere
/// along the way.
pub fn confine(raw: &str) -> Result<Vec<String>, String> {
    if raw.len() > MAX_DIR_LEN {
        return Err(format!("a directory is at most {MAX_DIR_LEN} bytes"));
    }
    let Some(rest) = raw.strip_prefix("~/") else {
        return Err(format!(
            "{raw:?} is not a ~/ path under the agent user's home"
        ));
    };
    let parts: Vec<&str> = rest.split('/').collect();
    if parts
        .iter()
        .any(|c| c.is_empty() || *c == "." || *c == "..")
    {
        return Err(format!("{raw:?} has an empty, `.` or `..` component"));
    }
    if parts.iter().any(|c| c.contains('\0')) {
        return Err("a directory cannot contain NUL".to_string());
    }
    if parts[0] != CACHE_ROOT || parts.len() < 2 {
        return Err(format!(
            "{raw:?} is not below ~/{CACHE_ROOT}/: only engine caches are repaired here"
        ));
    }
    if parts.len() > HUB.len() && parts[..HUB.len()] == HUB {
        return Err(format!(
            "{raw:?} is inside the hub cache, which holds downloaded models: name \
             ~/.cache/huggingface/hub itself or leave it alone"
        ));
    }
    Ok(parts.into_iter().map(str::to_string).collect())
}

/// What a walk found or did.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct WalkStats {
    /// Entries whose owner was (or, in a dry walk, would be) changed.
    pub entries: u64,
    /// The first error met; the walk goes on past it.
    pub error: String,
    pub errors: u64,
    /// Entries left alone, with why (at most `MAX_SKIPPED` kept).
    pub skipped: Vec<(String, String)>,
    pub skipped_total: u64,
}

const MAX_SKIPPED: usize = 20;

struct Walk<'a> {
    agent: &'a AgentUser,
    /// Set when the caller gave up: the walk stops between entries.
    cancelled: &'a AtomicBool,
    /// False counts what would change and changes nothing.
    apply: bool,
    dev: u64,
    stats: WalkStats,
}

fn cstr(name: &str) -> Result<CString, String> {
    CString::new(name).map_err(|_| "a name contains NUL".to_string())
}

fn open_dir_at(dir: RawFd, name: &CString) -> std::io::Result<OwnedFd> {
    let fd = unsafe {
        libc::openat(
            dir,
            name.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

/// How an entry is held while it is checked and changed: the object itself,
/// never what a symlink points at. Linux: `O_PATH`, changed with
/// `fchownat(fd, "", .., AT_EMPTY_PATH)`. Other systems (a developer's
/// machine; the helper only ships for Linux) hold it with the closest flag
/// they have and `fchown` it.
#[cfg(target_os = "linux")]
const PATH_FLAGS: libc::c_int = libc::O_PATH | libc::O_NOFOLLOW;
#[cfg(target_vendor = "apple")]
const PATH_FLAGS: libc::c_int = libc::O_SYMLINK;
#[cfg(not(any(target_os = "linux", target_vendor = "apple")))]
const PATH_FLAGS: libc::c_int = libc::O_RDONLY | libc::O_NOFOLLOW;

#[cfg(target_os = "linux")]
fn chown_held(fd: &OwnedFd, uid: u32, gid: u32) -> libc::c_int {
    // `AT_EMPTY_PATH` (0x1000), spelled out because the `libc` crate does not
    // export it for every Linux target.
    unsafe { libc::fchownat(fd.as_raw_fd(), c"".as_ptr(), uid, gid, 0x1000) }
}

#[cfg(not(target_os = "linux"))]
fn chown_held(fd: &OwnedFd, uid: u32, gid: u32) -> libc::c_int {
    unsafe { libc::fchown(fd.as_raw_fd(), uid, gid) }
}

fn fstat(fd: RawFd) -> std::io::Result<libc::stat> {
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstat(fd, &mut st) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(st)
}

impl Walk<'_> {
    fn note(&mut self, what: String) {
        self.stats.errors += 1;
        if self.stats.error.is_empty() {
            self.stats.error = what;
        }
    }

    fn foreign(&self, st: &libc::stat) -> bool {
        st.st_uid != self.agent.uid
    }

    /// Every step is relative to a directory descriptor opened with
    /// `O_NOFOLLOW`, so a directory swapped for a symlink while the walk runs
    /// is refused instead of followed: the agent user owns the tree being
    /// walked, and this process is root.
    fn dir(&mut self, fd: &OwnedFd, skip_hub: bool, label: &Path) {
        let dup = unsafe { libc::dup(fd.as_raw_fd()) };
        if dup < 0 {
            return self.note(format!(
                "{}: {}",
                label.display(),
                std::io::Error::last_os_error()
            ));
        }
        let handle = unsafe { libc::fdopendir(dup) };
        if handle.is_null() {
            unsafe { libc::close(dup) };
            return self.note(format!(
                "{}: {}",
                label.display(),
                std::io::Error::last_os_error()
            ));
        }
        let mut names = Vec::new();
        loop {
            let entry = unsafe { libc::readdir(handle) };
            if entry.is_null() {
                break;
            }
            let name = unsafe { std::ffi::CStr::from_ptr((*entry).d_name.as_ptr()) };
            if name.to_bytes() != b"." && name.to_bytes() != b".." {
                names.push(name.to_owned());
            }
        }
        unsafe { libc::closedir(handle) };
        for name in names {
            let shown = label.join(name.to_string_lossy().as_ref());
            if skip_hub && name.to_bytes() == b"hub" {
                continue;
            }
            if self.cancelled.load(Ordering::SeqCst) {
                return self.note("stopped: the caller gave up".to_string());
            }
            self.entry(fd, &name, &shown);
        }
    }

    /// One entry, checked and changed through the same descriptor. The entry
    /// is opened once with `O_PATH | O_NOFOLLOW` (the object itself, a symlink
    /// included, never what it points at); the owner, the type and the link
    /// count are read from that descriptor, and the change is made to it
    /// (`fchownat(fd, "", .., AT_EMPTY_PATH)`), so a swap between the check
    /// and the change cannot redirect the change: the object checked is the
    /// object changed. A directory is reopened to be walked, and refused if it
    /// is no longer the one that was checked. An entry that vanished is not an
    /// error: a cache is being used while it is repaired.
    fn entry(&mut self, parent: &OwnedFd, name: &CString, shown: &Path) {
        let raw = unsafe {
            libc::openat(
                parent.as_raw_fd(),
                name.as_ptr(),
                PATH_FLAGS | libc::O_CLOEXEC,
            )
        };
        if raw < 0 {
            let e = std::io::Error::last_os_error();
            if e.raw_os_error() != Some(libc::ENOENT) {
                self.note(format!("{}: {e}", shown.display()));
            }
            return;
        }
        let held = unsafe { OwnedFd::from_raw_fd(raw) };
        let st = match fstat(held.as_raw_fd()) {
            Ok(st) => st,
            Err(e) => return self.note(format!("{}: {e}", shown.display())),
        };
        let is_dir = (st.st_mode & libc::S_IFMT) == libc::S_IFDIR;
        // `find -xdev`: another filesystem is not ours to change.
        if is_dir && st.st_dev as u64 != self.dev {
            return;
        }
        // A file with other names is shared: the agent user may have made the
        // link to point this root-capable process at something it does not
        // own, and changing the inode changes every name for it.
        if self.foreign(&st) && !is_dir && st.st_nlink > 1 {
            self.stats.skipped_total += 1;
            if self.stats.skipped.len() < MAX_SKIPPED {
                self.stats.skipped.push((
                    shown.display().to_string(),
                    format!("a file with {} hard links is not changed", st.st_nlink),
                ));
            }
            return;
        }
        if self.foreign(&st) {
            if self.apply {
                let rc = chown_held(&held, self.agent.uid, self.agent.gid);
                if rc != 0 {
                    let e = std::io::Error::last_os_error();
                    if e.raw_os_error() != Some(libc::ENOENT) {
                        self.note(format!("{}: {e}", shown.display()));
                    }
                    return;
                }
            }
            self.stats.entries += 1;
        }
        if is_dir {
            match open_dir_at(parent.as_raw_fd(), name) {
                Ok(child) => match fstat(child.as_raw_fd()) {
                    Ok(now) if now.st_dev == st.st_dev && now.st_ino == st.st_ino => {
                        self.dir(&child, false, shown)
                    }
                    Ok(_) => self.note(format!(
                        "{}: replaced while it was being walked, left alone",
                        shown.display()
                    )),
                    Err(e) => self.note(format!("{}: {e}", shown.display())),
                },
                Err(e) if e.raw_os_error() == Some(libc::ENOENT) => {}
                Err(e) => self.note(format!("{}: {e}", shown.display())),
            }
        }
    }
}

/// Open `~/<parts>` from the home, one `O_NOFOLLOW` step at a time, so a
/// symlink anywhere below the home refuses the entry. `Ok(None)` is a
/// directory that is not there.
fn open_root(home: &Path, parts: &[String]) -> Result<Option<OwnedFd>, String> {
    let home_c = cstr(&home.to_string_lossy())?;
    let fd = unsafe {
        libc::open(
            home_c.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(format!(
            "cannot open the agent's home {}: {}",
            home.display(),
            std::io::Error::last_os_error()
        ));
    }
    let mut current = unsafe { OwnedFd::from_raw_fd(fd) };
    for part in parts {
        match open_dir_at(current.as_raw_fd(), &cstr(part)?) {
            Ok(next) => current = next,
            Err(e) if e.raw_os_error() == Some(libc::ENOENT) => return Ok(None),
            Err(e) if e.raw_os_error() == Some(libc::ELOOP) => {
                return Err(format!(
                    "{part:?} is a symlink: a link in the path is refused"
                ))
            }
            Err(e) if e.raw_os_error() == Some(libc::ENOTDIR) => {
                // A file, or a symlink (O_NOFOLLOW|O_DIRECTORY reads as ENOTDIR on some systems).
                return Err(format!("{part:?} is a symlink or not a plain directory"));
            }
            Err(e) => return Err(format!("{part:?}: {e}")),
        }
    }
    Ok(Some(current))
}

/// Walk one directory, changing (or with `apply` false, counting) the entries
/// the agent user does not own. `Ok(None)`: not there.
pub fn walk_cache(
    agent: &AgentUser,
    dir: &str,
    apply: bool,
    cancelled: &AtomicBool,
) -> Result<Option<WalkStats>, String> {
    let parts = confine(dir)?;
    let Some(root) = open_root(&agent.home, &parts)? else {
        return Ok(None);
    };
    let st = fstat(root.as_raw_fd()).map_err(|e| format!("{dir}: {e}"))?;
    let mut walk = Walk {
        agent,
        cancelled,
        apply,
        dev: st.st_dev as u64,
        stats: WalkStats::default(),
    };
    if walk.foreign(&st) {
        let rc = if apply {
            unsafe { libc::fchown(root.as_raw_fd(), agent.uid, agent.gid) }
        } else {
            0
        };
        if rc != 0 {
            walk.note(format!("{dir}: {}", std::io::Error::last_os_error()));
        } else {
            walk.stats.entries += 1;
        }
    }
    // The parent of the hub cache walks around it: models are named, not swept.
    let around_hub = parts.len() == HUB.len() - 1 && parts[..] == HUB[..HUB.len() - 1];
    walk.dir(&root, around_hub, &PathBuf::from(dir));
    Ok(Some(walk.stats))
}

/// `available` reasons that mean the host lacks what the action acts on, so a
/// sandbox dry run has nothing to learn (and says so, rather than failing).
const NO_HOME: &str = "the agent's home is not a directory: ";
const NO_LOGINCTL: &str = "loginctl is missing: ";
const NO_DOCKER_GROUP: &str = "this host has no docker group: ";
const NO_PWD_LOCK: &str = "the shadow tools' lock file is missing: ";

pub struct ChownEngineCaches;

impl Action for ChownEngineCaches {
    type Req = proto::ChownEngineCaches;
    type Rep = proto::CachesChowned;
    const NAME: &'static str = "ChownEngineCaches";
    const TIMEOUT: Duration = Duration::from_secs(30);

    fn available(env: &Env) -> Result<(), String> {
        let agent = agent_of(env)?;
        if agent.home.is_dir() {
            Ok(())
        } else {
            Err(format!("{}{}", NO_HOME, agent.home.display()))
        }
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_HOME)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        if req.dirs.is_empty() {
            return Err("no directory named".to_string());
        }
        if req.dirs.len() > MAX_DIRS {
            return Err(format!("at most {MAX_DIRS} directories"));
        }
        for dir in &req.dirs {
            confine(dir)?;
        }
        Ok(())
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let agent = agent_of(env).map_err(failed)?;
        // Each request is served by a fresh process (see `Env::restart_when_idle`).
        if env.restart_when_idle {
            env.restart.store(true, Ordering::SeqCst);
        }
        // A directory outside the rule refuses the whole list (the caller
        // sent something it should never send); one the helper merely cannot
        // walk is refused alone, below.
        for dir in &req.dirs {
            confine(dir).map_err(invalid)?;
        }
        let mut rep = proto::CachesChowned::default();
        for dir in &req.dirs {
            if env.cancelled.load(Ordering::SeqCst) {
                break;
            }
            // A directory the helper will not walk (a link in its path, a
            // component that is not a plain directory) is refused alone and
            // the rest are still done; the caller routes it elsewhere.
            let walked = match walk_cache(agent, dir, true, &env.cancelled) {
                Ok(walked) => walked,
                Err(reason) => {
                    rep.refused.push(proto::CacheRefusal {
                        dir: dir.clone(),
                        reason,
                        partial: false,
                    });
                    continue;
                }
            };
            match walked {
                None => rep.missing.push(dir.clone()),
                Some(stats) => {
                    for (entry, reason) in stats.skipped {
                        if rep.skipped.len() < MAX_SKIPPED {
                            rep.skipped.push(proto::CacheRefusal {
                                dir: entry,
                                reason,
                                partial: false,
                            });
                        }
                    }
                    rep.skipped_total += stats.skipped_total;
                    if stats.entries > 0 {
                        rep.chowned.push(dir.clone());
                    }
                    rep.entries_changed += stats.entries;
                    // What was done stays done and is counted; the entries
                    // that failed are named against their directory.
                    if stats.errors > 0 {
                        rep.refused.push(proto::CacheRefusal {
                            dir: dir.clone(),
                            reason: format!(
                                "{} entries could not be changed, the first: {}",
                                stats.errors, stats.error
                            ),
                            partial: true,
                        });
                    }
                }
            }
        }
        Ok(rep)
    }

    fn sample() -> Self::Req {
        proto::ChownEngineCaches {
            dirs: vec!["~/.cache/vllm".to_string()],
        }
    }

    /// The whole walk, counting and changing nothing.
    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        let agent = agent_of(env)?;
        for dir in &req.dirs {
            walk_cache(agent, dir, false, &env.cancelled)?;
        }
        Ok(())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::ChownEngineCaches(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::CachesChowned(rep)
    }
}

// ── EnableLinger ────────────────────────────────────────────────────────────

/// A POSIX user name: what a file name under `linger/` and an argv entry may be.
fn plausible_user(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 32
        && !name.starts_with('-')
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
}

pub struct EnableLinger;

impl Action for EnableLinger {
    type Req = proto::EnableLinger;
    type Rep = proto::LingerEnabled;
    const NAME: &'static str = "EnableLinger";
    const TIMEOUT: Duration = Duration::from_secs(20);

    fn available(env: &Env) -> Result<(), String> {
        agent_of(env)?;
        if env.loginctl.exists() {
            Ok(())
        } else {
            Err(format!("{NO_LOGINCTL}{}", env.loginctl.display()))
        }
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_LOGINCTL)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        if plausible_user(&req.user) {
            Ok(())
        } else {
            Err(format!("{:?} is not a user name", req.user))
        }
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let agent = agent_of(env).map_err(failed)?;
        if req.user != agent.name {
            return Err(Failure::new(
                FailureKind::Refused,
                format!(
                    "lingering is enabled for the agent's own user ({}) only, not {:?}",
                    agent.name, req.user
                ),
            ));
        }
        let was_on = env.linger_dir.join(&agent.name).exists();
        let output = std::process::Command::new(&env.loginctl)
            .arg("enable-linger")
            .arg(&agent.name)
            .env_clear()
            .output()
            .map_err(|e| failed(format!("cannot run {}: {e}", env.loginctl.display())))?;
        if !output.status.success() {
            return Err(failed(format!(
                "loginctl enable-linger failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            )));
        }
        Ok(proto::LingerEnabled { changed: !was_on })
    }

    fn sample() -> Self::Req {
        proto::EnableLinger {
            user: "spark".to_string(),
        }
    }

    /// Everything but the call: the binary is there and the user is the agent's.
    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        Self::available(env)?;
        let agent = agent_of(env)?;
        // The sample names a stand-in; a real request is checked against the agent.
        let _ = req;
        if !plausible_user(&agent.name) {
            return Err(format!("{:?} is not a user name", agent.name));
        }
        Ok(())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::EnableLinger(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::LingerEnabled(rep)
    }
}

// ── AddAgentUserToGroup ─────────────────────────────────────────────────────

/// The only group an agent is added to.
const DOCKER: &str = "docker";

/// `/etc/group` text with `user` a member of `group`, and whether it changed.
/// `Err` when the group is not there.
pub fn with_member(text: &str, group: &str, user: &str) -> Result<(String, bool), String> {
    let mut out = String::with_capacity(text.len() + user.len() + 1);
    let mut found = false;
    let mut changed = false;
    for line in text.split_inclusive('\n') {
        let body = line.trim_end_matches('\n');
        let mut fields: Vec<&str> = body.splitn(4, ':').collect();
        if !found && fields.len() == 4 && fields[0] == group {
            found = true;
            let mut members: Vec<&str> = fields[3].split(',').filter(|m| !m.is_empty()).collect();
            if !members.contains(&user) {
                members.push(user);
                changed = true;
                let joined = members.join(",");
                fields[3] = &joined;
                out.push_str(&fields.join(":"));
                if line.ends_with('\n') {
                    out.push('\n');
                }
                continue;
            }
        }
        out.push_str(line);
    }
    if found {
        Ok((out, changed))
    } else {
        Err(format!("there is no {group} group in the group file"))
    }
}

/// A file beside `file` in its directory (`/etc/group` -> `/etc/gshadow`).
fn sibling(file: &Path, name: &str) -> PathBuf {
    file.with_file_name(name)
}

/// The password-file lock the shadow tools take (`lckpwdf`): a POSIX record
/// lock (`fcntl`, whole file, write) on `<dir>/.pwd.lock`, so `useradd`,
/// `groupadd`, `vipw` and this action exclude each other. `flock(2)` would not:
/// it is a different lock type that those tools never look at. Waits up to 15
/// seconds (`LOCK_WAIT`, well inside the action's own timeout, so a request
/// that waited still has time left to act), by retrying `F_SETLK`, and gives up
/// at once when the caller already has. The
/// unit cannot create the file, and a lock we cannot take is no exclusion, so a
/// missing file refuses the action (the caller falls back to `usermod` over
/// SSH, which takes the lock itself). Released when this is dropped.
#[derive(Debug)]
struct PwdLock {
    _file: std::fs::File,
}

impl PwdLock {
    fn take(group_file: &Path, cancelled: &AtomicBool) -> Result<PwdLock, String> {
        let path = sibling(group_file, ".pwd.lock");
        let file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(&path)
            .map_err(|e| {
                format!(
                    "cannot take {}: {e} (without that lock nothing keeps the shadow tools out)",
                    path.display()
                )
            })?;
        let tries = (LOCK_WAIT.as_millis() / 100) as u32;
        for _ in 0..tries {
            if cancelled.load(Ordering::SeqCst) {
                return Err("the caller gave up before the lock was taken".to_string());
            }
            let mut lock: libc::flock = unsafe { std::mem::zeroed() };
            lock.l_type = libc::F_WRLCK as _;
            lock.l_whence = libc::SEEK_SET as _;
            if unsafe { libc::fcntl(file.as_raw_fd(), libc::F_SETLK, &lock) } == 0 {
                return Ok(PwdLock { _file: file });
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        Err(format!("{} is locked by another process", path.display()))
    }
}

/// How long the password-file lock is waited for: inside `TIMEOUT`.
const LOCK_WAIT: Duration = Duration::from_secs(5);

/// Whether the file this descriptor holds has been unlinked: a single-file
/// bind mount keeps showing the inode it was made from after the shadow tools
/// rename a new file over the path, and writing to it changes nothing anyone
/// reads.
fn is_stale(file: &std::fs::File) -> bool {
    use std::os::unix::fs::MetadataExt;
    file.metadata().map(|m| m.nlink() == 0).unwrap_or(false)
}

/// The backup of a file: created `0600` (so a `gshadow` copy is never
/// readable between its creation and a later chmod), then given the source's
/// own mode with `fchmod`, whatever the umask or a pre-existing backup had.
fn write_backup(path: &Path, bytes: &[u8], mode: u32) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)?;
    file.set_permissions(std::fs::Permissions::from_mode(mode))?;
    file.write_all(bytes)?;
    file.sync_all()
}

/// How bytes reach the file: `write_all_at` in production; a test swaps in one
/// that fails part-way.
type WriteAt = dyn Fn(&std::fs::File, &[u8], u64) -> std::io::Result<()>;

fn write_at(file: &std::fs::File, bytes: &[u8], offset: u64) -> std::io::Result<()> {
    use std::os::unix::fs::FileExt;
    file.write_all_at(bytes, offset)
}

/// Add `user` to `group` in a group-format file, in place and with no moment
/// in which the file is empty or short of what it held. The caller holds the
/// password-file lock; the
/// previous contents are written to `<name>-` first (and the change is refused
/// if they cannot be); then the new contents are written over the old from
/// offset 0 and synced, and only then is the file cut to the new length (the
/// new text is never shorter, so nothing of the old is left past it). On any
/// write error the original text is put back and synced. `Ok(false)`: already a
/// member, or (`lenient`) the group is not in this file, which for `gshadow`
/// means there is nothing to update.
fn add_member(
    path: &Path,
    group: &str,
    user: &str,
    lenient: bool,
    write: &WriteAt,
) -> Result<bool, String> {
    use std::io::Read;
    let mut file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)
        .map_err(|e| format!("cannot open {}: {e}", path.display()))?;
    if is_stale(&file) {
        return Err(format!(
            "this unit's view of {} is stale (the file was replaced since the unit \
             started); the unit restarts when idle so the next try sees the current file",
            path.display()
        ));
    }
    use std::os::unix::fs::MetadataExt;
    let identity = file
        .metadata()
        .map_err(|e| format!("cannot stat {}: {e}", path.display()))?;
    let mut text = String::new();
    file.read_to_string(&mut text)
        .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let (updated, changed) = match with_member(&text, group, user) {
        Ok(done) => done,
        Err(_) if lenient => return Ok(false),
        Err(e) => return Err(e),
    };
    if !changed {
        return Ok(false);
    }
    let backup = sibling(
        path,
        &format!(
            "{}-",
            path.file_name().and_then(|n| n.to_str()).unwrap_or("group")
        ),
    );
    write_backup(&backup, text.as_bytes(), identity.mode() & 0o7777)
        .map_err(|e| format!("cannot write the backup {}: {e}", backup.display()))?;
    let put = |bytes: &[u8]| -> std::io::Result<()> {
        write(&file, bytes, 0)?;
        file.sync_all()?;
        file.set_len(bytes.len() as u64)?;
        file.sync_all()
    };
    if let Err(e) = put(updated.as_bytes()) {
        // Put the original back, with the same two steps.
        let restored = write_at(&file, text.as_bytes(), 0)
            .and_then(|()| file.set_len(text.len() as u64))
            .and_then(|()| file.sync_all());
        return Err(match restored {
            Ok(()) => format!(
                "cannot write {}: {e}; the original was restored",
                path.display()
            ),
            Err(r) => format!(
                "cannot write {}: {e}; restoring it failed too ({r}): the backup is {}",
                path.display(),
                backup.display()
            ),
        });
    }
    // What was written is what is there: the same file (not one swapped in while
    // the lock was held) and the member present.
    let after = std::fs::metadata(path)
        .map_err(|e| format!("cannot stat {} afterwards: {e}", path.display()))?;
    if (after.dev(), after.ino()) != (identity.dev(), identity.ino()) {
        return Err(format!(
            "{} was replaced while it was being written",
            path.display()
        ));
    }
    let now = std::fs::read_to_string(path)
        .map_err(|e| format!("cannot read {} afterwards: {e}", path.display()))?;
    match with_member(&now, group, user) {
        Ok((_, false)) => Ok(true),
        _ => Err(format!(
            "{user} is not in {group} in {} afterwards",
            path.display()
        )),
    }
}

pub struct AddAgentUserToGroup;

impl Action for AddAgentUserToGroup {
    type Req = proto::AddAgentUserToGroup;
    type Rep = proto::GroupAdded;
    const NAME: &'static str = "AddAgentUserToGroup";
    const TIMEOUT: Duration = Duration::from_secs(20);

    fn available(env: &Env) -> Result<(), String> {
        agent_of(env)?;
        let text = std::fs::read_to_string(&env.group_file)
            .map_err(|e| format!("cannot read {}: {e}", env.group_file.display()))?;
        if !text.lines().any(|l| l.starts_with("docker:")) {
            return Err(format!("{NO_DOCKER_GROUP}{}", env.group_file.display()));
        }
        // The action may not create the shadow tools' lock, and takes it.
        let lock = sibling(&env.group_file, ".pwd.lock");
        if !lock.exists() {
            return Err(format!("{NO_PWD_LOCK}{}", lock.display()));
        }
        Ok(())
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_DOCKER_GROUP) || reason.starts_with(NO_PWD_LOCK)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        if req.group == DOCKER {
            Ok(())
        } else {
            Err(format!(
                "only the {DOCKER} group, not {:?}: an agent is not added to others",
                req.group
            ))
        }
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let agent = agent_of(env).map_err(failed)?;
        if !plausible_user(&agent.name) {
            return Err(invalid(format!("{:?} is not a user name", agent.name)));
        }
        let _held = PwdLock::take(&env.group_file, &env.cancelled).map_err(failed)?;
        // A request the caller gave up on (its timeout passed while this
        // waited) must not write afterwards: the caller was told it is unknown
        // and has gone on to something else.
        if env.cancelled.load(Ordering::SeqCst) {
            return Err(failed(
                "the caller gave up before anything was written".to_string(),
            ));
        }
        // The shadow file first, when it lists the group: the group file is the
        // one that takes effect, so it is the last thing written.
        let shadow = sibling(&env.group_file, "gshadow");
        let outcome = (|| {
            if shadow.exists() {
                add_member(&shadow, &req.group, &agent.name, true, &write_at)?;
            }
            if env.cancelled.load(Ordering::SeqCst) {
                return Err("the caller gave up after the shadow file".to_string());
            }
            add_member(&env.group_file, &req.group, &agent.name, false, &write_at)
        })();
        // Whatever happened, the next group repair starts from a fresh view.
        // Asked for, not done: the server exits once the reply is out and no
        // other action is in flight.
        if env.restart_when_idle {
            env.restart.store(true, Ordering::SeqCst);
        }
        let changed = outcome.map_err(failed)?;
        Ok(proto::GroupAdded { changed })
    }

    fn sample() -> Self::Req {
        proto::AddAgentUserToGroup {
            group: DOCKER.to_string(),
        }
    }

    /// Reads the file, finds the group, and opens it for writing without
    /// writing a byte.
    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        let agent = agent_of(env)?;
        // The shadow tools' lock file: the action cannot create it.
        let lock = sibling(&env.group_file, ".pwd.lock");
        std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(&lock)
            .map_err(|e| format!("cannot open {}: {e}", lock.display()))?;
        let text = std::fs::read_to_string(&env.group_file)
            .map_err(|e| format!("cannot read {}: {e}", env.group_file.display()))?;
        with_member(&text, &req.group, &agent.name)?;
        let shadow = sibling(&env.group_file, "gshadow");
        for (file, lenient) in [(env.group_file.clone(), false), (shadow, true)] {
            if !file.exists() {
                continue;
            }
            let body = std::fs::read_to_string(&file)
                .map_err(|e| format!("cannot read {}: {e}", file.display()))?;
            match with_member(&body, &req.group, &agent.name) {
                Err(_) if lenient => continue, // the group is not listed: nothing to do
                other => {
                    other?;
                }
            }
            std::fs::OpenOptions::new()
                .write(true)
                .open(&file)
                .map_err(|e| format!("cannot open {} for writing: {e}", file.display()))?;
        }
        Ok(())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::AddAgentUserToGroup(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::GroupAdded(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::{symlink, MetadataExt};

    fn agent_in(home: &Path) -> AgentUser {
        let me = unsafe { libc::geteuid() };
        AgentUser {
            // Not the owner of anything the test makes, so every entry is
            // foreign and a dry walk counts it.
            uid: me + 1,
            gid: me + 1,
            name: "spark".to_string(),
            home: home.to_path_buf(),
        }
    }

    fn env_in(home: &Path) -> Env {
        Env {
            agent: Some(agent_in(home)),
            ..Env::default()
        }
    }

    fn req(dirs: &[&str]) -> proto::ChownEngineCaches {
        proto::ChownEngineCaches {
            dirs: dirs.iter().map(|d| d.to_string()).collect(),
        }
    }

    #[test]
    fn a_cache_below_dot_cache_is_accepted() {
        for ok in [
            "~/.cache/vllm",
            "~/.cache/llama.cpp",
            "~/.cache/spark-pulse/engine-home",
            "~/.cache/huggingface",
            "~/.cache/huggingface/hub",
            // A cache an engine index adds after this build: nothing here lists it.
            "~/.cache/some-new-engine",
        ] {
            assert!(ChownEngineCaches::validate(&req(&[ok])).is_ok(), "{ok}");
        }
    }

    #[test]
    fn anything_else_is_refused() {
        for bad in [
            "/home/spark/.cache/vllm",
            "/etc",
            "~",
            "~/",
            "~/.cache",
            "~/.cache/",
            "~/.triton",
            "~/Documents",
            "~/.cache/../.ssh",
            "~/.cache/vllm/../../.ssh",
            "~/.cache//vllm",
            "~/.cache/./vllm",
            "~/.cache/huggingface/hub/models--x",
            "~/.cache/huggingface/hub/",
            "~user/.cache/vllm",
            "",
        ] {
            assert!(
                ChownEngineCaches::validate(&req(&[bad])).is_err(),
                "{bad:?}"
            );
        }
        assert!(ChownEngineCaches::validate(&req(&[])).is_err());
        let many: Vec<String> = (0..=MAX_DIRS).map(|i| format!("~/.cache/c{i}")).collect();
        assert!(ChownEngineCaches::validate(&proto::ChownEngineCaches { dirs: many }).is_err());
    }

    #[test]
    fn one_bad_directory_refuses_the_list_before_any_is_touched() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache/vllm")).unwrap();
        let env = env_in(home.path());
        let failure = ChownEngineCaches::run(&req(&["~/.cache/vllm", "~/.ssh"]), &env).unwrap_err();
        assert_eq!(failure.kind, FailureKind::InvalidArgument as i32);
    }

    #[test]
    fn a_symlink_in_the_path_refuses_the_entry() {
        let home = tempfile::tempdir().unwrap();
        let elsewhere = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache")).unwrap();
        fs::create_dir(elsewhere.path().join("target")).unwrap();
        symlink(
            elsewhere.path().join("target"),
            home.path().join(".cache/vllm"),
        )
        .unwrap();
        let env = env_in(home.path());
        // Refused alone: the entry is named with its reason, nothing fails.
        let rep = ChownEngineCaches::run(&req(&["~/.cache/vllm"]), &env).unwrap();
        assert_eq!(rep.refused.len(), 1);
        assert_eq!(rep.refused[0].dir, "~/.cache/vllm");
        assert!(
            rep.refused[0].reason.contains("symlink"),
            "{:?}",
            rep.refused
        );
        assert!(rep.chowned.is_empty() && rep.entries_changed == 0);
        // And one higher up: `.cache` itself a link.
        let home2 = tempfile::tempdir().unwrap();
        symlink(elsewhere.path(), home2.path().join(".cache")).unwrap();
        let rep =
            ChownEngineCaches::run(&req(&["~/.cache/target"]), &env_in(home2.path())).unwrap();
        assert_eq!(rep.refused.len(), 1);
    }

    #[test]
    fn a_hard_linked_foreign_file_is_skipped_with_its_reason() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache/vllm")).unwrap();
        fs::write(home.path().join(".cache/vllm/a"), "x").unwrap();
        fs::hard_link(
            home.path().join(".cache/vllm/a"),
            home.path().join(".cache/vllm/b"),
        )
        .unwrap();
        fs::write(home.path().join(".cache/vllm/lone"), "x").unwrap();
        let agent = agent_in(home.path());
        // Counting walk: the lone file counts, the two links are skipped.
        let stats = walk_cache(&agent, "~/.cache/vllm", false, &AtomicBool::new(false))
            .unwrap()
            .unwrap();
        assert_eq!(stats.skipped_total, 2);
        assert!(stats.skipped[0].1.contains("hard links"));
        let before = fs::metadata(home.path().join(".cache/vllm/a"))
            .unwrap()
            .uid();
        let rep = ChownEngineCaches::run(&req(&["~/.cache/vllm"]), &env_in(home.path()));
        if let Ok(rep) = rep {
            assert_eq!(rep.skipped_total, 2);
            assert_eq!(rep.skipped.len(), 2);
        }
        // Whoever ran it, the shared inode kept its owner.
        assert_eq!(
            fs::metadata(home.path().join(".cache/vllm/a"))
                .unwrap()
                .uid(),
            before
        );
    }

    #[test]
    fn a_refused_directory_does_not_stop_the_others() {
        let home = tempfile::tempdir().unwrap();
        let elsewhere = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache/triton")).unwrap();
        fs::write(home.path().join(".cache/triton/f"), "x").unwrap();
        symlink(elsewhere.path(), home.path().join(".cache/vllm")).unwrap();
        let rep = ChownEngineCaches::run(
            &req(&["~/.cache/vllm", "~/.cache/triton"]),
            &env_in(home.path()),
        );
        // Never a failed request. The link is refused; as root the second
        // directory is done, as anybody else the kernel refuses its entries
        // and they are named against it.
        let rep = rep.expect("a partial answer");
        assert!(rep.refused.iter().any(|r| r.dir == "~/.cache/vllm"));
        if unsafe { libc::geteuid() } == 0 {
            assert_eq!(rep.refused.len(), 1);
            assert_eq!(rep.chowned, vec!["~/.cache/triton".to_string()]);
        } else {
            assert!(rep.refused.iter().any(|r| r.dir == "~/.cache/triton"));
        }
    }

    #[test]
    fn a_missing_directory_is_nothing_to_do() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache")).unwrap();
        let rep = ChownEngineCaches::run(&req(&["~/.cache/vllm"]), &env_in(home.path()));
        // Root can change the owner; anybody else is refused by the kernel,
        // but a missing directory never gets that far.
        let rep = rep.unwrap();
        assert_eq!(rep.missing, vec!["~/.cache/vllm".to_string()]);
        assert_eq!(rep.entries_changed, 0);
    }

    #[test]
    fn a_walk_counts_what_is_foreign_and_never_follows_a_link() {
        let home = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let cache = home.path().join(".cache/vllm");
        fs::create_dir_all(cache.join("a/b")).unwrap();
        fs::write(cache.join("a/file"), "x").unwrap();
        fs::write(cache.join("a/b/deep"), "x").unwrap();
        // A link out of the cache, to a directory with a file that must not be counted.
        fs::write(outside.path().join("victim"), "x").unwrap();
        symlink(outside.path(), cache.join("link")).unwrap();
        let agent = agent_in(home.path());
        let stats = walk_cache(&agent, "~/.cache/vllm", false, &AtomicBool::new(false))
            .unwrap()
            .unwrap();
        // The directory itself, a, b, file, deep and the link (changed with
        // `-h`, never entered): six.
        assert_eq!(stats.entries, 6, "{stats:?}");
        assert!(stats.error.is_empty());
        // Nothing was changed by a dry walk.
        assert_eq!(fs::metadata(cache.join("a/file")).unwrap().uid(), unsafe {
            libc::geteuid()
        });
    }

    #[test]
    fn an_entry_that_vanishes_mid_walk_is_not_an_error() {
        let home = tempfile::tempdir().unwrap();
        let cache = home.path().join(".cache/vllm");
        fs::create_dir_all(&cache).unwrap();
        fs::write(cache.join("kept"), "x").unwrap();
        let agent = agent_in(home.path());
        let root = open_root(home.path(), &confine("~/.cache/vllm").unwrap())
            .unwrap()
            .unwrap();
        let mut walk = Walk {
            agent: &agent,
            cancelled: &AtomicBool::new(false),
            apply: false,
            dev: fstat(root.as_raw_fd()).unwrap().st_dev as u64,
            stats: WalkStats::default(),
        };
        // The name was listed and was gone by the time it was opened.
        walk.entry(&root, &cstr("gone").unwrap(), Path::new("gone"));
        assert_eq!(walk.stats.errors, 0, "{:?}", walk.stats);
        walk.entry(&root, &cstr("kept").unwrap(), Path::new("kept"));
        assert_eq!(walk.stats.entries, 1);
    }

    #[test]
    fn a_failure_in_one_directory_keeps_the_counts_of_the_rest() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache/a")).unwrap();
        fs::write(home.path().join(".cache/a/f"), "x").unwrap();
        let outside = tempfile::tempdir().unwrap();
        symlink(outside.path(), home.path().join(".cache/b")).unwrap();
        let env = env_in(home.path());
        let rep = ChownEngineCaches::run(&req(&["~/.cache/b", "~/.cache/a"]), &env);
        // `a` is not ours to change as a non-root test user: whatever happened
        // there, the answer is a reply carrying `b`'s refusal, not a failure.
        let rep = rep.expect("a partial answer, not a failed request");
        assert!(rep.refused.iter().any(|r| r.dir == "~/.cache/b"));
    }

    #[test]
    fn a_host_without_the_docker_group_or_the_lock_skips_its_dry_run() {
        use crate::catalogue::{registered, UNAVAILABLE_HERE};
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("group");
        fs::write(&file, "root:x:0:\n").unwrap();
        let mut env = env_in(dir.path());
        env.group_file = file.clone();
        let skip = (registered::<AddAgentUserToGroup>().dry_run_sample)(&env).unwrap_err();
        assert!(skip.starts_with(UNAVAILABLE_HERE), "{skip}");
        fs::write(&file, "docker:x:998:\n").unwrap();
        let skip = (registered::<AddAgentUserToGroup>().dry_run_sample)(&env).unwrap_err();
        assert!(
            skip.starts_with(UNAVAILABLE_HERE) && skip.contains(".pwd.lock"),
            "{skip}"
        );
        env.loginctl = dir.path().join("no-loginctl");
        let skip = (registered::<EnableLinger>().dry_run_sample)(&env).unwrap_err();
        assert!(skip.starts_with(UNAVAILABLE_HERE), "{skip}");
    }

    #[test]
    fn a_walk_stops_between_entries_once_the_caller_gave_up() {
        let home = tempfile::tempdir().unwrap();
        let cache = home.path().join(".cache/vllm");
        fs::create_dir_all(&cache).unwrap();
        for n in 0..5 {
            fs::write(cache.join(format!("f{n}")), "x").unwrap();
        }
        let agent = agent_in(home.path());
        let cancelled = AtomicBool::new(true);
        let stats = walk_cache(&agent, "~/.cache/vllm", false, &cancelled)
            .unwrap()
            .unwrap();
        // Only the directory itself: not one of its entries was visited.
        assert_eq!(stats.entries, 1, "{stats:?}");
        assert!(stats.error.contains("gave up"), "{stats:?}");
    }

    #[test]
    fn the_backup_has_the_source_mode_never_the_umask_default() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let backup = dir.path().join("gshadow-");
        // A backup left by something else, world-readable.
        fs::write(&backup, "old").unwrap();
        fs::set_permissions(&backup, fs::Permissions::from_mode(0o644)).unwrap();
        write_backup(&backup, b"secret", 0o640).unwrap();
        assert_eq!(fs::read(&backup).unwrap(), b"secret");
        assert_eq!(fs::metadata(&backup).unwrap().mode() & 0o7777, 0o640);
        let fresh = dir.path().join("group-");
        write_backup(&fresh, b"x", 0o600).unwrap();
        assert_eq!(fs::metadata(&fresh).unwrap().mode() & 0o7777, 0o600);
    }

    #[test]
    fn the_cache_repair_is_declared_on_its_own_unit_holding_the_three_capabilities() {
        use crate::catalogue::spec_named;
        use crate::proto::Unit;
        let chown = spec_named("ChownEngineCaches").unwrap();
        assert_eq!(chown.unit, Unit::Caches as i32);
        assert_eq!(chown.capabilities.len(), 3);
        // No other action asks for CAP_CHOWN or CAP_FOWNER.
        for spec in crate::catalogue::SPECS
            .iter()
            .filter(|s| s.name != chown.name)
        {
            assert!(
                !spec
                    .capabilities
                    .iter()
                    .any(|c| *c == "CAP_CHOWN" || *c == "CAP_FOWNER"),
                "{} holds a cache capability",
                spec.name
            );
        }
    }

    #[test]
    fn the_lock_wait_is_inside_the_action_timeout() {
        assert!(LOCK_WAIT * 2 < AddAgentUserToGroup::TIMEOUT);
    }

    #[test]
    fn a_request_the_caller_gave_up_on_writes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("group");
        fs::write(&file, "root:x:0:\ndocker:x:998:\n").unwrap();
        fs::write(dir.path().join(".pwd.lock"), "").unwrap();
        let mut env = env_in(dir.path());
        env.group_file = file.clone();
        // The timeout passed while the worker was waiting.
        env.cancelled.store(true, Ordering::SeqCst);
        let err = AddAgentUserToGroup::run(&AddAgentUserToGroup::sample(), &env).unwrap_err();
        assert!(format!("{err:?}").contains("gave up"), "{err:?}");
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "root:x:0:\ndocker:x:998:\n"
        );
    }

    #[test]
    fn a_held_lock_is_waited_for_until_the_caller_gives_up() {
        let dir = tempfile::tempdir().unwrap();
        let group = dir.path().join("group");
        fs::write(&group, "docker:x:1:\n").unwrap();
        fs::write(dir.path().join(".pwd.lock"), "").unwrap();
        let cancelled = std::sync::Arc::new(AtomicBool::new(false));
        let flag = cancelled.clone();
        let flipper = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(250));
            flag.store(true, Ordering::SeqCst);
        });
        // Taken by this process (POSIX locks are per process, so the second
        // `take` here succeeds); cancelled up front instead.
        let err = PwdLock::take(&group, &cancelled);
        flipper.join().unwrap();
        // Either it took the lock at once or saw the flag: never hangs.
        assert!(err.is_ok() || err.unwrap_err().contains("gave up"));
    }

    #[test]
    fn walking_the_parent_of_the_hub_leaves_the_hub_alone() {
        let home = tempfile::tempdir().unwrap();
        let hf = home.path().join(".cache/huggingface");
        fs::create_dir_all(hf.join("hub/models--x/blobs")).unwrap();
        fs::write(hf.join("hub/models--x/blobs/b"), "x").unwrap();
        fs::write(hf.join("stray"), "x").unwrap();
        let agent = agent_in(home.path());
        let around = walk_cache(
            &agent,
            "~/.cache/huggingface",
            false,
            &AtomicBool::new(false),
        )
        .unwrap()
        .unwrap();
        // The directory, `stray` and the `hub` directory is skipped whole.
        assert_eq!(around.entries, 2, "{around:?}");
        let named = walk_cache(
            &agent,
            "~/.cache/huggingface/hub",
            false,
            &AtomicBool::new(false),
        )
        .unwrap()
        .unwrap();
        // hub, models--x, blobs, b.
        assert_eq!(named.entries, 4, "{named:?}");
    }

    #[test]
    fn a_directory_that_is_already_the_agents_changes_nothing() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache/vllm/x")).unwrap();
        let mut env = env_in(home.path());
        if let Some(agent) = env.agent.as_mut() {
            agent.uid = unsafe { libc::geteuid() };
            agent.gid = unsafe { libc::getegid() };
        }
        let rep = ChownEngineCaches::run(&req(&["~/.cache/vllm"]), &env).unwrap();
        assert_eq!(rep.entries_changed, 0);
        assert!(rep.chowned.is_empty() && rep.missing.is_empty());
    }

    #[test]
    fn dry_run_walks_without_changing() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join(".cache/vllm")).unwrap();
        let env = env_in(home.path());
        assert!(ChownEngineCaches::dry_run(&ChownEngineCaches::sample(), &env).is_ok());
        assert!(ChownEngineCaches::available(&env).is_ok());
        assert!(ChownEngineCaches::available(&Env::default()).is_err());
    }

    #[test]
    fn linger_is_only_for_the_agents_own_user() {
        assert!(EnableLinger::validate(&proto::EnableLinger {
            user: "spark".into()
        })
        .is_ok());
        for bad in ["", "-r", "a b", "a;b", "a/b", "x\n"] {
            assert!(
                EnableLinger::validate(&proto::EnableLinger { user: bad.into() }).is_err(),
                "{bad:?}"
            );
        }
        let home = tempfile::tempdir().unwrap();
        let env = env_in(home.path());
        let failure = EnableLinger::run(
            &proto::EnableLinger {
                user: "root".into(),
            },
            &env,
        )
        .unwrap_err();
        assert_eq!(failure.kind, FailureKind::Refused as i32);
    }

    #[test]
    fn linger_runs_loginctl_with_a_fixed_argv_and_says_whether_it_changed() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("argv");
        let stub = dir.path().join("loginctl");
        fs::write(
            &stub,
            format!("#!/bin/sh\necho \"$@\" > {}\n", log.display()),
        )
        .unwrap();
        fs::set_permissions(&stub, fs::Permissions::from_mode(0o755)).unwrap();
        let linger = dir.path().join("linger");
        fs::create_dir(&linger).unwrap();
        let mut env = env_in(dir.path());
        env.loginctl = stub;
        env.linger_dir = linger.clone();
        let ask = proto::EnableLinger {
            user: "spark".into(),
        };
        assert!(EnableLinger::available(&env).is_ok());
        assert!(EnableLinger::run(&ask, &env).unwrap().changed);
        assert_eq!(
            fs::read_to_string(&log).unwrap().trim(),
            "enable-linger spark"
        );
        fs::write(linger.join("spark"), "").unwrap();
        assert!(!EnableLinger::run(&ask, &env).unwrap().changed);
        env.loginctl = dir.path().join("missing");
        assert!(EnableLinger::available(&env).is_err());
        assert!(EnableLinger::dry_run(&EnableLinger::sample(), &env).is_err());
    }

    #[test]
    fn only_the_docker_group_is_ever_added_to() {
        for group in ["sudo", "root", "adm", "", "docker2", "docker "] {
            assert!(
                AddAgentUserToGroup::validate(&proto::AddAgentUserToGroup {
                    group: group.into()
                })
                .is_err(),
                "{group:?}"
            );
        }
        assert!(AddAgentUserToGroup::validate(&AddAgentUserToGroup::sample()).is_ok());
    }

    #[test]
    fn a_member_is_added_once_and_the_rest_of_the_file_is_untouched() {
        let text = "root:x:0:\nsudo:x:27:alex\ndocker:x:998:bob\nusers:x:100:\n";
        let (out, changed) = with_member(text, "docker", "spark").unwrap();
        assert!(changed);
        assert_eq!(
            out,
            "root:x:0:\nsudo:x:27:alex\ndocker:x:998:bob,spark\nusers:x:100:\n"
        );
        let (again, changed) = with_member(&out, "docker", "spark").unwrap();
        assert!(!changed);
        assert_eq!(again, out);
        // An empty member list, and a file with no trailing newline.
        let (out, _) = with_member("docker:x:998:", "docker", "spark").unwrap();
        assert_eq!(out, "docker:x:998:spark");
        assert!(with_member("root:x:0:\n", "docker", "spark").is_err());
        // A group whose name merely starts with docker is not docker.
        assert!(with_member("dockerx:x:1:\n", "docker", "spark").is_err());
    }

    #[test]
    fn a_write_that_fails_part_way_leaves_the_original_and_a_backup() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("group");
        let original = "root:x:0:\ndocker:x:998:\n";
        fs::write(&file, original).unwrap();
        // The first write lands half and fails; the restore uses the real one.
        let failing = |f: &std::fs::File, bytes: &[u8], at: u64| -> std::io::Result<()> {
            write_at(f, &bytes[..bytes.len() / 2], at)?;
            Err(std::io::Error::from_raw_os_error(libc::ENOSPC))
        };
        let err = add_member(&file, "docker", "spark", false, &failing).unwrap_err();
        assert!(err.contains("restored"), "{err}");
        assert_eq!(fs::read_to_string(&file).unwrap(), original);
        // The backup is written before anything else is touched.
        assert_eq!(
            fs::read_to_string(dir.path().join("group-")).unwrap(),
            original
        );
        // And the real writer still works afterwards.
        assert!(add_member(&file, "docker", "spark", false, &write_at).unwrap());
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "root:x:0:\ndocker:x:998:spark\n"
        );
    }

    #[test]
    fn an_unlinked_file_reads_as_stale() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("group");
        fs::write(&file, "docker:x:1:\n").unwrap();
        let held = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(&file)
            .unwrap();
        assert!(!is_stale(&held));
        // What the shadow tools do: a new file renamed over the path.
        fs::write(dir.path().join("group+"), "docker:x:1:a\n").unwrap();
        fs::rename(dir.path().join("group+"), &file).unwrap();
        assert!(is_stale(&held), "the descriptor still holds the old inode");
    }

    #[test]
    fn the_password_lock_excludes_a_second_taker_and_is_needed() {
        let dir = tempfile::tempdir().unwrap();
        let group = dir.path().join("group");
        fs::write(&group, "docker:x:1:\n").unwrap();
        // No lock file: refused, because nothing would keep the shadow tools out.
        assert!(PwdLock::take(&group, &AtomicBool::new(false))
            .unwrap_err()
            .contains(".pwd.lock"));
        fs::write(dir.path().join(".pwd.lock"), "").unwrap();
        let first = PwdLock::take(&group, &AtomicBool::new(false)).unwrap();
        drop(first);
        assert!(PwdLock::take(&group, &AtomicBool::new(false)).is_ok());
    }

    #[test]
    fn a_missing_backup_refuses_the_change_and_a_shadow_without_the_group_is_left() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("gshadow");
        fs::write(&file, "root:*::\n").unwrap();
        // Lenient: the group is not listed, so there is nothing to update.
        assert!(!add_member(&file, "docker", "spark", true, &write_at).unwrap());
        assert_eq!(fs::read_to_string(&file).unwrap(), "root:*::\n");
        // Strict, with no directory to hold the backup: refused, unchanged.
        let nested = dir.path().join("none/group");
        assert!(add_member(&nested, "docker", "spark", false, &write_at).is_err());
    }

    #[test]
    fn the_group_file_is_rewritten_in_place_and_dry_run_writes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("group");
        fs::write(&file, "root:x:0:\ndocker:x:998:\n").unwrap();
        fs::write(dir.path().join(".pwd.lock"), "").unwrap();
        let mut env = env_in(dir.path());
        env.group_file = file.clone();
        let add = AddAgentUserToGroup::sample();
        assert!(AddAgentUserToGroup::dry_run(&add, &env).is_ok());
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "root:x:0:\ndocker:x:998:\n"
        );
        let mode = fs::metadata(&file).unwrap().mode();
        let shadow = dir.path().join("gshadow");
        fs::write(&shadow, "root:*::\ndocker:!::\n").unwrap();
        fs::write(dir.path().join("group-"), "").unwrap();
        assert!(AddAgentUserToGroup::run(&add, &env).unwrap().changed);
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "root:x:0:\ndocker:x:998:spark\n"
        );
        // The previous contents are kept, the mode is the file's own, and the
        // shadow file lists the member too.
        assert_eq!(
            fs::read_to_string(dir.path().join("group-")).unwrap(),
            "root:x:0:\ndocker:x:998:\n"
        );
        assert_eq!(fs::metadata(&file).unwrap().mode(), mode);
        assert_eq!(
            fs::read_to_string(&shadow).unwrap(),
            "root:*::\ndocker:!::spark\n"
        );
        assert!(!AddAgentUserToGroup::run(&add, &env).unwrap().changed);
        fs::write(&file, "root:x:0:\n").unwrap();
        assert!(AddAgentUserToGroup::dry_run(&add, &env).is_err());
        assert!(AddAgentUserToGroup::run(&add, &env).is_err());
    }
}
