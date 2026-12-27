//! `UpdateHelper`: the root-owned helper replaces itself from a staged bundle
//! (#302). The agent runs as the operator, so nothing it can write may reach
//! root without passing the trust chain of #299 against roots the operator's
//! account cannot change.
//!
//! Until release signing lands (#297, #300) no root is compiled in, and a root
//! switch, `allow_unsigned_updates` in `/etc/spark-pulse/helper.toml` (#356),
//! lets a helper with no roots install an unsigned bundle: everything that
//! needs no key is still checked (see [`UpdateMode`]). With roots compiled in
//! the signed path is the only one, whatever the switch says.
//!
//! The action takes **no path**. The agent stages four files under fixed names
//! in [`UpdateEnv::stage_dir`]; this reads them with `openat(O_NOFOLLOW)` into
//! memory, and verifies and installs **only those bytes**: nothing is written
//! anywhere to be run, the version check executes a sealed `memfd` of the
//! verified bytes, so swapping a staged file (or anything else) after the read
//! changes nothing (there are tests that do exactly that). Every refusal has a name
//! and leaves the running helper, the link and `min_serial` untouched.

use crate::proto::{Failure, FailureKind};
use crate::trust::{self, Reason};
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::io::FromRawFd;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

/// One update at a time in this process: two would share the work directory.
static APPLY_LOCK: Mutex<()> = Mutex::new(());

/// What an update says when no root is compiled in and root has not allowed
/// unsigned updates (#356): both halves of why.
pub const UNAVAILABLE_REASON: &str = "no trust roots compiled in and allow_unsigned_updates is off";

pub const BINARY_NAME: &str = "spark-pulse-helper";
pub const SIG_NAME: &str = "spark-pulse-helper.sig";
pub const CERT_NAME: &str = "spark-pulse-helper.cert";
pub const META_NAME: &str = "spark-pulse-helper.meta";

const MAX_BINARY: u64 = 256 * 1024 * 1024;
const MAX_SMALL: u64 = 64 * 1024;

/// Where the update reads and writes. Tests point it at a scratch directory.
#[derive(Debug, Clone)]
pub struct UpdateEnv {
    pub stage_dir: PathBuf,
    pub min_serial_path: PathBuf,
    pub install_dir: PathBuf,
    /// The symlink the units' `ExecStart=` names.
    pub link: PathBuf,
    pub version_file: PathBuf,
    pub roots: Vec<trust::Key>,
    pub target: String,
    pub protocol: u32,
    pub running_version: String,
    /// Restart both units after installing. Off in tests.
    pub restart: bool,
    /// Called once the staged files are copied, before anything is verified.
    pub after_copy: Option<fn(&Path)>,
    /// The digests of the binaries the helper's units are running now.
    /// `None` is a unit whose binary could not be read: it is not known to
    /// be on the installed build, so it counts as needing a restart.
    pub running_digests: fn() -> Vec<Option<[u8; 32]>>,
    /// The uid that must own the directory holding `min_serial_path`.
    pub state_uid: u32,
    /// `allow_unsigned_updates` from the root-owned `helper.toml`: with no
    /// roots compiled in, install a bundle that carries no signature.
    pub allow_unsigned: bool,
}

/// How this helper would accept an update, reported in `Hello` (#356).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UpdateMode {
    /// Roots are compiled in: a bundle must verify against them.
    Signed,
    /// No roots, and root's switch is on: the bundle's digest is checked
    /// against its metadata, nothing is signed.
    Unsigned,
    /// No roots and the switch is off: no update is accepted.
    Unavailable,
}

impl UpdateMode {
    pub fn name(self) -> &'static str {
        match self {
            UpdateMode::Signed => "signed",
            UpdateMode::Unsigned => "unsigned",
            UpdateMode::Unavailable => "unavailable",
        }
    }
}

impl UpdateEnv {
    pub fn mode(&self) -> UpdateMode {
        if !self.roots.is_empty() {
            UpdateMode::Signed
        } else if self.allow_unsigned {
            UpdateMode::Unsigned
        } else {
            UpdateMode::Unavailable
        }
    }
}

impl Default for UpdateEnv {
    fn default() -> Self {
        UpdateEnv {
            stage_dir: PathBuf::from("/var/lib/spark-pulse/helper-stage"),
            // Under /etc, root-owned, not under the agent-writable /var/lib tree.
            min_serial_path: PathBuf::from("/etc/spark-pulse/helper-min-serial"),
            install_dir: PathBuf::from("/usr/local/lib/spark-pulse"),
            link: PathBuf::from(crate::INSTALLED_BINARY),
            version_file: PathBuf::from("/etc/spark-pulse/helper.version"),
            roots: trust::compiled_roots(),
            target: env!("SPARK_PULSE_TARGET").to_string(),
            protocol: crate::PROTOCOL_VERSION,
            running_version: crate::VERSION.to_string(),
            restart: true,
            after_copy: None,
            running_digests: real_running_digests,
            state_uid: 0,
            allow_unsigned: false,
        }
    }
}

/// Whether systemd says `service` is running: `Some(false)` is idle (a
/// socket-activated unit with no connection, which starts from the installed
/// binary), `None` is "could not tell". Direct exec, no shell.
fn service_is_active(service: &str) -> Option<bool> {
    let systemctl = if Path::new("/usr/bin/systemctl").exists() {
        "/usr/bin/systemctl"
    } else {
        "systemctl"
    };
    let out = crate::tunings::run_captured(
        Path::new(systemctl),
        &["is-active", &format!("{service}.service")],
        Duration::from_secs(10),
        &[],
    )
    .ok()?;
    if out.truncated {
        return None;
    }
    match out.stdout.trim() {
        "active" => Some(true),
        // Only `inactive` is idle. `failed`, `activating` and `deactivating`
        // are not: they are restarted.
        "inactive" => Some(false),
        _ => None,
    }
}

/// The digest a unit published, if the file says one.
fn read_digest(dir: &Path, file: &str) -> Option<[u8; 32]> {
    let text = std::fs::read_to_string(dir.join(file)).ok()?;
    let hex = text.split_whitespace().next()?;
    <[u8; 32]>::try_from(trust::from_hex(hex).ok()?.as_slice()).ok()
}

/// What each unit in [`crate::units::UNITS`] runs, by systemd's word for
/// whether it is running at all. An idle unit is left out: it starts from the
/// installed binary. A running unit is its digest: this process's own
/// executable for the unit running the update, the digest file for the rest
/// (this unit cannot read another process's `/proc/<pid>/exe`). A running unit
/// with no readable digest (an older build never published one) or one that
/// cannot be confirmed is `None`: restart it.
pub fn running_digests_with(
    is_active: &dyn Fn(&str) -> Option<bool>,
    runtime_dir: &dyn Fn(crate::proto::Unit) -> PathBuf,
    own: Option<[u8; 32]>,
) -> Vec<Option<[u8; 32]>> {
    crate::units::on_host()
        .iter()
        .filter_map(|def| {
            if def.unit == crate::units::UPDATER {
                return Some(own);
            }
            if is_active(def.service) == Some(false) {
                return None;
            }
            Some(read_digest(&runtime_dir(def.unit), def.digest_file))
        })
        .collect()
}

fn real_running_digests() -> Vec<Option<[u8; 32]>> {
    // What this process started from: a Mac has no `/proc` to read it back.
    let own = trust::from_hex(crate::server::executable_sha256())
        .ok()
        .and_then(|digest| <[u8; 32]>::try_from(digest.as_slice()).ok());
    running_digests_with(&service_is_active, &crate::server::default_runtime_dir, own)
}

/// Run the verified bytes with `--version` and return what they print.
///
/// On Linux the bytes go into a sealed `memfd` and are executed from a
/// read-only descriptor of it (what `fexecve` does): no path names a file that
/// anything else could replace between the signature check and the exec. macOS
/// has nothing like it: there the bytes go to a new file in `dir`, the install
/// directory, which only root can write.
#[cfg(target_os = "linux")]
fn run_version(binary: &[u8], _dir: &Path) -> Result<String, Failure> {
    const MFD_EXEC: libc::c_uint = 0x0010;
    let name = std::ffi::CString::new(BINARY_NAME).expect("no NUL");
    let seals = libc::F_SEAL_SEAL | libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_WRITE;
    // SAFETY: plain syscalls on descriptors created and closed here.
    unsafe {
        let mut fd = libc::memfd_create(
            name.as_ptr(),
            libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING | MFD_EXEC,
        );
        if fd < 0 {
            // A kernel older than 6.3 does not know MFD_EXEC.
            fd = libc::memfd_create(name.as_ptr(), libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING);
        }
        if fd < 0 {
            return Err(refused(
                "staged helper does not run",
                format!("memfd_create: {}", std::io::Error::last_os_error()),
            ));
        }
        let mut file = std::fs::File::from_raw_fd(fd);
        if let Err(e) = file.write_all(binary) {
            return Err(refused("staged helper does not run", e));
        }
        if libc::fcntl(fd, libc::F_ADD_SEALS, seals) < 0 {
            return Err(refused(
                "staged helper does not run",
                format!("sealing: {}", std::io::Error::last_os_error()),
            ));
        }
        // A file open for writing cannot be executed (ETXTBSY): run it from a
        // fresh read-only descriptor and close the writer first.
        let path = std::ffi::CString::new(format!("/proc/self/fd/{fd}")).expect("no NUL");
        let ro = libc::open(path.as_ptr(), libc::O_RDONLY | libc::O_CLOEXEC);
        drop(file);
        if ro < 0 {
            return Err(refused(
                "staged helper does not run",
                format!("reopening: {}", std::io::Error::last_os_error()),
            ));
        }
        // Close-on-exec here, so no other thread's child inherits it; the
        // one child that runs it clears the flag between fork and exec.
        let mut command = std::process::Command::new(format!("/proc/self/fd/{ro}"));
        command.arg("--version");
        std::os::unix::process::CommandExt::pre_exec(&mut command, move || {
            if libc::fcntl(ro, libc::F_SETFD, 0) < 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
        let out =
            crate::tunings::spawn_within(command, VERSION_LIMIT, "the staged helper --version");
        libc::close(ro);
        let out = out.map_err(|e| refused("staged helper does not run", e))?;
        if !out.success {
            return Err(refused(
                "staged helper does not run",
                format!("`--version` failed ({}): {}", out.ended, out.stderr_note()),
            ));
        }
        Ok(out.stdout)
    }
}

#[cfg(not(target_os = "linux"))]
fn run_version(binary: &[u8], dir: &Path) -> Result<String, Failure> {
    // `prune` takes a `.new` that a crash left behind.
    let candidate = dir.join(format!("{BINARY_NAME}-check.new"));
    let _ = std::fs::remove_file(&candidate);
    write_private(&candidate, binary, 0o700)?;
    let mut command = std::process::Command::new(&candidate);
    command.arg("--version");
    let out = crate::tunings::spawn_within(command, VERSION_LIMIT, "the staged helper --version");
    let _ = std::fs::remove_file(&candidate);
    let out = out.map_err(|e| refused("staged helper does not run", e))?;
    if !out.success {
        return Err(refused(
            "staged helper does not run",
            format!("`--version` failed ({}): {}", out.ended, out.stderr_note()),
        ));
    }
    Ok(out.stdout)
}

/// How long a staged helper's `--version` may take: it only prints one line.
const VERSION_LIMIT: Duration = Duration::from_secs(10);

fn refused(name: &str, detail: impl std::fmt::Display) -> Failure {
    let text = if detail.to_string().is_empty() {
        name.to_string()
    } else {
        format!("{name}: {detail}")
    };
    Failure::new(FailureKind::Refused, text)
}

fn failed(detail: impl Into<String>) -> Failure {
    Failure::new(FailureKind::Failed, detail)
}

/// The named refusal for a trust-chain refusal; a signature failure also says
/// which half of the pair did not verify.
fn named(refusal: trust::Refusal) -> Failure {
    let reason = refusal.reason;
    let detail = refusal.to_string();
    match reason {
        Reason::NoRoots => refused("no trust roots compiled in", ""),
        Reason::UntrustedRoot => refused("wrong root", detail),
        Reason::Revoked => refused("revoked serial", detail),
        Reason::BadSignature => refused("bad signature", detail),
        other => refused(other.name().replace('_', " ").as_str(), detail),
    }
}

/// Read `name` in the directory open as `dir`, refusing a symlink, a
/// non-regular file and anything over `cap`.
fn read_staged(dir: i32, name: &str, cap: u64) -> Result<Vec<u8>, Failure> {
    let c = std::ffi::CString::new(name).expect("fixed names have no NUL");
    // SAFETY: `c` is a valid C string and `dir` an open directory descriptor.
    let fd = unsafe {
        libc::openat(
            dir,
            c.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK,
        )
    };
    if fd < 0 {
        let e = std::io::Error::last_os_error();
        return Err(if e.kind() == std::io::ErrorKind::NotFound {
            refused("nothing staged", format!("{name} is missing"))
        } else {
            refused("staged file unreadable", format!("{name}: {e}"))
        });
    }
    // SAFETY: `fd` was just opened and is owned by nothing else.
    let file = unsafe { std::fs::File::from_raw_fd(fd) };
    let meta = file
        .metadata()
        .map_err(|e| failed(format!("cannot stat {name}: {e}")))?;
    if !meta.is_file() {
        return Err(refused(
            "staged file unreadable",
            format!("{name} is not a regular file"),
        ));
    }
    let mut bytes = Vec::new();
    file.take(cap + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| failed(format!("cannot read {name}: {e}")))?;
    if bytes.len() as u64 > cap {
        return Err(refused("staged file too large", name));
    }
    Ok(bytes)
}

fn open_stage_dir(path: &Path) -> Result<i32, Failure> {
    let c = std::ffi::CString::new(path.as_os_str().as_encoded_bytes())
        .map_err(|_| failed("the stage directory name has a NUL"))?;
    // SAFETY: `c` is a valid C string.
    let fd = unsafe {
        libc::open(
            c.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        let e = std::io::Error::last_os_error();
        return Err(if e.kind() == std::io::ErrorKind::NotFound {
            refused(
                "nothing staged",
                format!("{} does not exist", path.display()),
            )
        } else {
            refused("staged file unreadable", format!("{}: {e}", path.display()))
        });
    }
    Ok(fd)
}

fn write_private(path: &Path, bytes: &[u8], mode: u32) -> Result<(), Failure> {
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
        .map_err(|e| failed(format!("cannot create {}: {e}", path.display())))?;
    // The unit runs under UMask=0077, which `create` applies to `mode`: set
    // the mode explicitly on the descriptor.
    file.set_permissions(std::fs::Permissions::from_mode(mode))
        .map_err(|e| failed(format!("cannot set the mode of {}: {e}", path.display())))?;
    file.write_all(bytes)
        .and_then(|_| file.sync_all())
        .map_err(|e| failed(format!("cannot write {}: {e}", path.display())))
}

/// Write `bytes` to `path` through a temporary name and a rename.
fn replace_file(path: &Path, bytes: &[u8], mode: u32) -> Result<(), Failure> {
    let tmp = PathBuf::from(format!("{}.new", path.display()));
    let _ = std::fs::remove_file(&tmp);
    write_private(&tmp, bytes, mode)?;
    std::fs::rename(&tmp, path)
        .map_err(|e| failed(format!("cannot replace {}: {e}", path.display())))
}

/// A semver pre-release identifier. Derived ordering is semver's: numeric
/// identifiers rank below alphanumeric ones, and compare as numbers.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
enum Ident {
    Num(u64),
    Alpha(String),
}

/// The identifier a phase name stands for, chosen so that semver's own rule
/// (compared as ASCII text) gives PEP 440's order: dev, a, b, rc. `dev`
/// becomes `0dev`, which sorts before every letter. The short and alternative
/// spellings (`a`, `b`, `c`, `pre`, `preview`) are PEP 440's alone: in a
/// semver tag they are ordinary identifiers.
fn phase_ident(name: &str, pep: bool) -> Option<&'static str> {
    match (pep, name.to_ascii_lowercase().as_str()) {
        (_, "dev") => Some("0dev"),
        (_, "alpha") | (true, "a") => Some("alpha"),
        (_, "beta") | (true, "b") => Some("beta"),
        (_, "rc") | (true, "c" | "pre" | "preview") => Some("rc"),
        _ => None,
    }
}

/// One dot-separated field of a semver tag as identifiers: a phase name with
/// its number glued on (`rc1`, `dev3`) is the phase and the number, a phase
/// name alone is the phase, a number is numeric and anything else is itself.
fn field_idents(field: &str) -> Vec<Ident> {
    let letters = field
        .find(|c: char| !c.is_ascii_alphabetic())
        .unwrap_or(field.len());
    let (word, digits) = field.split_at(letters);
    if let Some(phase) = phase_ident(word, false) {
        if digits.is_empty() {
            return vec![Ident::Alpha(phase.to_string())];
        }
        if digits.bytes().all(|b| b.is_ascii_digit()) {
            if let Ok(n) = digits.parse() {
                return vec![Ident::Alpha(phase.to_string()), Ident::Num(n)];
            }
        }
    }
    vec![match field.parse::<u64>() {
        Ok(n) => Ident::Num(n),
        Err(_) => Ident::Alpha(field.to_string()),
    }]
}

/// The pre-release identifiers of the text after the release numbers: semver
/// (`-rc.1`, `-alpha.beta`, `-0.3.7`) or PEP 440 (`rc1`, `.dev3`, `a1`), which
/// is a phase and an optional number (zero when absent). `None` is text that
/// is neither.
fn pre_idents(rest: &str) -> Option<Vec<Ident>> {
    if let Some(text) = rest.strip_prefix('-') {
        if text.is_empty() || text.split('.').any(str::is_empty) {
            return None;
        }
        let mut fields = text.split('.');
        let mut idents = field_idents(fields.next()?);
        // A phase named alone is phase zero, as in PEP 440 (`2.6.0a` and
        // `2.6.0-alpha` are the same release); one with fields after it
        // (`rc.1`, `alpha.beta`) is left to them.
        if text.split('.').count() == 1 && idents.len() == 1 && phase_ident_of(&idents[0]) {
            idents.push(Ident::Num(0));
        }
        // `rc.1`: a phase named alone, then its number as the next field.
        idents.extend(fields.flat_map(|f| match f.parse::<u64>() {
            Ok(n) => vec![Ident::Num(n)],
            Err(_) => vec![Ident::Alpha(f.to_string())],
        }));
        return Some(idents);
    }
    let text = rest.strip_prefix('.').unwrap_or(rest);
    let letters = text
        .find(|c: char| !c.is_ascii_alphabetic())
        .unwrap_or(text.len());
    let phase = phase_ident(&text[..letters], true)?;
    let tail = text[letters..].trim_start_matches(['.', '-']);
    let n = if tail.is_empty() {
        0
    } else if tail.bytes().all(|b| b.is_ascii_digit()) {
        tail.parse().ok()?
    } else {
        return None;
    };
    Some(vec![Ident::Alpha(phase.to_string()), Ident::Num(n)])
}

/// Whether `ident` is one a phase name was turned into.
fn phase_ident_of(ident: &Ident) -> bool {
    matches!(ident, Ident::Alpha(n) if ["0dev", "alpha", "beta", "rc"].contains(&n.as_str()))
}

/// `(numbers, pre-release identifiers)` of a version: semver (`1.2.3-rc.1`)
/// or PEP 440 (`1.2.3rc1`, `1.2.3.dev4`, `1.2.3a1`, `1.2.3b2`), which name the
/// same release the same way. Build metadata after `+` is ignored.
fn version_key(v: &str) -> Option<(Vec<u64>, Option<Vec<Ident>>)> {
    let v = v.trim().trim_start_matches('v');
    let v = v.split('+').next().unwrap_or(v);
    let split = v
        .find(|c: char| !c.is_ascii_digit() && c != '.')
        .unwrap_or(v.len());
    let (core, rest) = v.split_at(split);
    // `2.6.0.dev3`: the dot belongs to the suffix.
    let core = if rest.is_empty() {
        core
    } else {
        core.strip_suffix('.').unwrap_or(core)
    };
    let nums: Vec<u64> = core
        .split('.')
        .map(|p| p.parse().ok())
        .collect::<Option<_>>()?;
    if nums.is_empty() {
        return None;
    }
    let pre = if rest.is_empty() {
        None
    } else {
        Some(pre_idents(rest)?)
    };
    Some((nums, pre))
}

/// Whether `candidate` is at least `installed`: a release is above its own
/// pre-releases, which order by semver's identifier rules (numeric below
/// alphanumeric, field by field, a shorter prefix lower). PEP 440's phases are
/// identifiers too, `dev`, `a`, `b`, `rc` in that order, so the same release
/// written either way compares equal. Unparsable versions are not.
pub fn version_at_least(candidate: &str, installed: &str) -> bool {
    use std::cmp::Ordering;
    let (Some((mut a, ap)), Some((mut b, bp))) = (version_key(candidate), version_key(installed))
    else {
        return false;
    };
    let len = a.len().max(b.len());
    a.resize(len, 0);
    b.resize(len, 0);
    let order = a.cmp(&b).then_with(|| match (&ap, &bp) {
        (None, None) => Ordering::Equal,
        (None, Some(_)) => Ordering::Greater,
        (Some(_), None) => Ordering::Less,
        (Some(x), Some(y)) => x.cmp(y),
    });
    order != Ordering::Less
}

/// Whether two version strings name the same version once normalised (a `v`
/// prefix, build metadata and trailing zero components do not matter;
/// pre-releases do). An unparsable one is never the same.
pub fn same_version(a: &str, b: &str) -> bool {
    version_at_least(a, b) && version_at_least(b, a)
}

/// What `.meta` says: the version, protocol and target, and (unsigned bundles
/// only) the digest of the binary the agent recorded from the bundle manifest.
struct Meta {
    version: String,
    protocol: u32,
    target: String,
    sha256: Option<[u8; 32]>,
}

fn parse_meta(text: &str) -> Result<Meta, Failure> {
    let (mut version, mut protocol, mut target, mut sha256) = (None, None, None, None);
    for line in text.lines().filter(|l| !l.trim().is_empty()) {
        let (k, v) = line
            .split_once('=')
            .ok_or_else(|| refused("malformed stage metadata", line))?;
        match k.trim() {
            "version" => version = Some(v.trim().to_string()),
            "protocol" => protocol = v.trim().parse().ok(),
            "target" => target = Some(v.trim().to_string()),
            "sha256" => {
                sha256 = Some(
                    trust::from_hex(v.trim())
                        .ok()
                        .and_then(|b| <[u8; 32]>::try_from(b.as_slice()).ok())
                        .ok_or_else(|| {
                            refused("malformed stage metadata", "sha256 is not a SHA-256 digest")
                        })?,
                );
            }
            // Only what the signature covers is read; anything else is noise.
            _ => {}
        }
    }
    match (version, protocol, target) {
        (Some(version), Some(protocol), Some(target)) if !version.is_empty() => Ok(Meta {
            version,
            protocol,
            target,
            sha256,
        }),
        _ => Err(refused(
            "malformed stage metadata",
            "version, protocol and target are all required",
        )),
    }
}

/// The ratchet is only as good as the directory it sits in: refuse to trust it
/// (or to update at all) unless that directory is owned by `state_uid` and
/// writable by nobody else.
fn check_state_dir(env: &UpdateEnv) -> Result<(), Failure> {
    let Some(dir) = env.min_serial_path.parent() else {
        return Ok(());
    };
    let meta = match std::fs::metadata(dir) {
        Ok(meta) => meta,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(failed(format!("cannot inspect {}: {e}", dir.display()))),
    };
    if meta.uid() != env.state_uid || meta.mode() & 0o022 != 0 {
        return Err(refused(
            "untrusted state directory",
            format!(
                "{} must be owned by uid {} and not group- or world-writable",
                dir.display(),
                env.state_uid
            ),
        ));
    }
    Ok(())
}

fn read_min_serial(path: &Path) -> Result<u64, Failure> {
    match std::fs::read_to_string(path) {
        Ok(text) => text
            .trim()
            .parse()
            .map_err(|_| failed(format!("{} does not hold a serial", path.display()))),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(0),
        Err(e) => Err(failed(format!("cannot read {}: {e}", path.display()))),
    }
}

fn is_versioned(name: &str) -> bool {
    name.strip_prefix("spark-pulse-helper-")
        .is_some_and(|h| h.len() == 12 && h.bytes().all(|b| b.is_ascii_hexdigit()))
}

pub struct Installed {
    pub version: String,
    pub serial: u64,
    pub min_serial: u64,
    /// False when the staged binary is the one already installed: nothing was
    /// written.
    pub changed: bool,
    /// A unit still runs something other than the installed binary, so the
    /// units restart even though nothing changed on disk.
    pub restart_needed: bool,
}

/// Everything but the restart. A refusal changes nothing on disk.
pub fn apply(env: &UpdateEnv) -> Result<Installed, Failure> {
    let _one_at_a_time = APPLY_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mode = env.mode();
    if mode == UpdateMode::Unavailable {
        return Err(refused(UNAVAILABLE_REASON, ""));
    }
    check_state_dir(env)?;
    let dir = open_stage_dir(&env.stage_dir)?;
    let read = (|| {
        let binary = read_staged(dir, BINARY_NAME, MAX_BINARY)?;
        // An unsigned update never looks at a signature, so a stale one left
        // in the stage cannot matter.
        let (sig, cert) = if mode == UpdateMode::Signed {
            (
                read_staged(dir, SIG_NAME, MAX_SMALL)?,
                read_staged(dir, CERT_NAME, MAX_SMALL)?,
            )
        } else {
            (Vec::new(), Vec::new())
        };
        let meta = read_staged(dir, META_NAME, MAX_SMALL)?;
        Ok::<_, Failure>((binary, sig, cert, meta))
    })();
    // SAFETY: `dir` is ours and not used again.
    unsafe { libc::close(dir) };
    let (binary, sig, cert, meta) = read?;

    // Already the installed binary: success, and nothing to restart. (Reading
    // the link follows it to the versioned file the units run.)
    if std::fs::read(&env.link).is_ok_and(|installed| installed == binary) {
        let installed = trust::sha256(&binary);
        return Ok(Installed {
            version: env.running_version.clone(),
            serial: 0,
            min_serial: read_min_serial(&env.min_serial_path)?,
            changed: false,
            // A unit left on an older build (a restart that did not happen)
            // is brought along; nothing is written for it.
            restart_needed: (env.running_digests)()
                .iter()
                .any(|d| *d != Some(installed)),
        });
    }

    // From here on only the bytes read above are used: nothing is written to
    // disk to be run, and the staged files are not read again.
    verify_and_install(env, mode, &binary, &sig, &cert, &meta)
}

fn verify_and_install(
    env: &UpdateEnv,
    mode: UpdateMode,
    binary: &[u8],
    sig: &[u8],
    cert: &[u8],
    meta: &[u8],
) -> Result<Installed, Failure> {
    if let Some(hook) = env.after_copy {
        hook(&env.stage_dir);
    }

    let meta = String::from_utf8(meta.to_vec())
        .map_err(|_| refused("malformed stage metadata", "not UTF-8"))?;
    let Meta {
        version,
        protocol,
        target,
        sha256: recorded,
    } = parse_meta(&meta)?;
    if target != env.target {
        return Err(refused(
            "wrong target",
            format!(
                "the staged helper is for {target}, this node is {}",
                env.target
            ),
        ));
    }
    if protocol != env.protocol {
        return Err(refused(
            "protocol mismatch",
            format!(
                "the staged helper speaks protocol {protocol}, this one {}",
                env.protocol
            ),
        ));
    }
    let min_serial = read_min_serial(&env.min_serial_path)?;
    let verified = match mode {
        UpdateMode::Signed => trust::verify_bundle(
            &env.roots,
            min_serial,
            &env.target,
            env.protocol,
            &trust::sha256(binary),
            &version,
            sig,
            cert,
        )
        .map_err(named)?,
        // No key to check against: the digest the agent recorded must be the
        // one of the bytes read, and `min_serial` is left alone (nothing here
        // can raise a ratchet a signature never set).
        _ => {
            let Some(recorded) = recorded else {
                return Err(refused(
                    "malformed stage metadata",
                    "an unsigned update needs the binary's sha256",
                ));
            };
            if recorded != trust::sha256(binary) {
                return Err(refused(
                    "digest mismatch",
                    "the staged helper is not the one its metadata describes",
                ));
            }
            trust::Verified {
                serial: 0,
                min_serial_ratchet: 0,
            }
        }
    };
    // Nothing is executed for a version that is not above the running one.
    if !version_at_least(&version, &env.running_version) {
        return Err(refused(
            "lower version",
            format!("{version} is below the running {}", env.running_version),
        ));
    }

    // The verified bytes must run, and say what the signature (or, unsigned,
    // the metadata) said: a disagreement is refused by name.
    let said = run_version(binary, &env.install_dir)?;
    let reported = said
        .trim()
        .strip_prefix(BINARY_NAME)
        .map(str::trim)
        .unwrap_or("");
    if !same_version(reported, &version) {
        return Err(refused(
            "version mismatch",
            format!("the staged metadata says {version}, the binary reports {reported:?}"),
        ));
    }

    let digest: String = trust::sha256(binary)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let name = format!("{BINARY_NAME}-{}", &digest[..12]);
    let mut previous = std::fs::read_link(&env.link)
        .ok()
        .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()));
    if previous.is_none() {
        // A plain file where the link belongs (an install from before links):
        // keep it under a versioned name so rollback and prune have a binary.
        if let Ok(old) = std::fs::read(&env.link) {
            let sum: String = trust::sha256(&old)
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            let kept = format!("{BINARY_NAME}-{}", &sum[..12]);
            replace_file(&env.install_dir.join(&kept), &old, 0o755)?;
            previous = Some(kept);
        }
    }
    // Order: the ratchet first (a failure after it can only make the next
    // update stricter), then the binary, then the link, then the version file;
    // a failure once the link has moved puts the link back.
    let raised = min_serial.max(verified.min_serial_ratchet);
    if raised != min_serial {
        replace_file(
            &env.min_serial_path,
            format!("{raised}\n").as_bytes(),
            0o644,
        )?;
    }
    replace_file(&env.install_dir.join(&name), binary, 0o755)?;
    point_link(&env.link, &name)?;
    if let Err(failure) = replace_file(&env.version_file, format!("{version}\n").as_bytes(), 0o644)
    {
        let rolled_back = match previous.as_deref() {
            Some(old) => point_link(&env.link, old).is_ok(),
            None => false,
        };
        if rolled_back && previous.as_deref() != Some(name.as_str()) {
            // The new binary is not referenced by anything now.
            let _ = std::fs::remove_file(env.install_dir.join(&name));
        }
        return Err(failed(format!(
            "{}; the link was {}",
            failure.detail,
            if rolled_back {
                "rolled back"
            } else {
                "left on the new helper"
            }
        )));
    }
    prune(&env.install_dir, &name, previous.as_deref());
    Ok(Installed {
        version,
        serial: verified.serial,
        min_serial: raised,
        changed: true,
        restart_needed: false,
    })
}

/// Atomically make `link` point at `name`.
fn point_link(link: &Path, name: &str) -> Result<(), Failure> {
    let tmp = PathBuf::from(format!("{}.new", link.display()));
    let _ = std::fs::remove_file(&tmp);
    std::os::unix::fs::symlink(name, &tmp)
        .map_err(|e| failed(format!("cannot stage the link: {e}")))?;
    std::fs::rename(&tmp, link).map_err(|e| failed(format!("cannot repoint the link: {e}")))
}

/// Remove versioned binaries but the new one and the one just replaced.
fn prune(dir: &Path, keep: &str, previous: Option<&str>) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        // A temporary a crashed update left behind.
        let leftover = name.starts_with(BINARY_NAME) && name.ends_with(".new");
        if leftover || (is_versioned(&name) && name != keep && Some(name.as_str()) != previous) {
            let _ = std::fs::remove_file(entry.path());
        }
    }
}

/// Restart every unit through systemd, then exit cleanly. The units are
/// `Restart=on-failure` with socket activation, so systemd does not restart a
/// clean exit; the explicit restarts are what put each on the new binary. The
/// order is every service but the one running the update, then that one last
/// (its own restart is queued, `--no-block`, before this process exits).
/// Detached, after the reply. A Mac has the one unit, and launchd starts it from
/// the new binary at the next connection, so leaving is the whole restart.
///
/// `in_flight` is this process's running actions: the restart waits for every
/// other one to end (up to the longest action timeout) before it begins.
///
/// From the moment this is called no new action is admitted (`draining`): the
/// caller is told the helper is restarting and may ask again, so the wait is
/// for a fixed set of actions and ends.
pub fn schedule_restart(
    in_flight: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    draining: std::sync::Arc<std::sync::atomic::AtomicBool>,
) {
    crate::server::begin_drain(
        &draining,
        crate::server::idle_cap() + crate::server::DRAIN_SLACK,
    );
    crate::vital(move || {
        std::thread::sleep(Duration::from_millis(1000));
        // The update's own action still holds a slot until its thread ends.
        if !crate::server::wait_idle(&in_flight, 0, crate::server::idle_cap()) {
            eprintln!("spark-pulse-helper: restarting with actions still running after the cap");
        }
        if cfg!(target_os = "macos") {
            std::process::exit(0);
        }
        let systemctl = if Path::new("/usr/bin/systemctl").exists() {
            "/usr/bin/systemctl"
        } else {
            "systemctl"
        };
        // Only the services are restarted, never their sockets: with the
        // socket unit left active systemd hands the new process the descriptor
        // it holds. (Restarting a service together with its socket is what
        // starts it with none, and the sandbox then refuses its own bind.)
        // Logged, not fatal: the control plane reads every unit's digest to
        // see whether each followed.
        let own = crate::units::def(crate::units::UPDATER).service;
        let mut own_queued = false;
        // `try-restart` for every unit but the updater: a unit that is not
        // running is not started by an update. The updater is restarted last.
        for service in crate::units::restart_order(crate::units::UPDATER) {
            let unit = format!("{service}.service");
            let verb = if service == own {
                "restart"
            } else {
                "try-restart"
            };
            match crate::tunings::run_captured(
                Path::new(systemctl),
                &[verb, "--no-block", &unit],
                Duration::from_secs(20),
                &[],
            )
            .map(|out| out.success)
            {
                Ok(true) => {
                    own_queued |= service == own;
                    eprintln!("spark-pulse-helper: {verb} of {unit} queued");
                }
                Ok(false) => {
                    eprintln!("spark-pulse-helper: `systemctl {verb} {unit}` failed")
                }
                Err(e) => eprintln!("spark-pulse-helper: cannot run systemctl: {e}"),
            }
        }
        if !own_queued {
            eprintln!(
                "spark-pulse-helper: ERROR: the restart of {own}.service was not queued; \
                 this unit still runs the previous build until it is restarted by hand"
            );
        }
        std::thread::sleep(Duration::from_millis(300));
        // Always a clean exit: a non-zero one would count against the unit's
        // start limit for no gain.
        std::process::exit(0);
    });
}

/// Whether the directories the update writes can be written, without writing
/// anything that stays. A directory that does not exist yet is skipped: the
/// unit grants its path with `ReadWritePaths=-`.
pub fn dry_run(env: &UpdateEnv) -> Result<(), String> {
    let dirs = [
        Some(env.install_dir.as_path()),
        env.version_file.parent(),
        env.min_serial_path.parent(),
    ];
    for dir in dirs.into_iter().flatten() {
        if !dir.is_dir() {
            continue;
        }
        let probe = dir.join(".spark-pulse-dry-run");
        std::fs::write(&probe, b"")
            .map_err(|e| format!("{} is not writable: {e}", dir.display()))?;
        let _ = std::fs::remove_file(&probe);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_compare_numerically_and_prereleases_sort_below() {
        assert!(version_at_least("1.10.0", "1.9.9"));
        assert!(version_at_least("1.2.3", "1.2.3"));
        assert!(!version_at_least("1.2.2", "1.2.3"));
        assert!(!version_at_least("1.2.3-rc.1", "1.2.3"));
        assert!(version_at_least("1.2.3", "1.2.3-rc.1"));
        assert!(!version_at_least("junk", "1.0.0"));
    }

    #[test]
    fn a_restart_waits_for_actions_in_flight() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        let busy = std::sync::Arc::new(AtomicUsize::new(1));
        assert!(!crate::server::wait_idle(
            &busy,
            0,
            Duration::from_millis(250)
        ));
        let done = busy.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            done.store(0, Ordering::SeqCst);
        });
        assert!(crate::server::wait_idle(&busy, 0, Duration::from_secs(5)));
    }
}
