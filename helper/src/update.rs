//! `UpdateHelper`: the root-owned helper replaces itself from a signed bundle
//! (#302). The agent runs as the operator, so nothing it can write may reach
//! root without passing the trust chain of #299 against roots the operator's
//! account cannot change.
//!
//! The action takes **no path**. The agent stages four files under fixed names
//! in [`UpdateEnv::stage_dir`]; this reads them with `openat(O_NOFOLLOW)` into
//! memory, writes them to a root-private directory, and verifies and installs
//! **only those bytes**, so swapping a staged file after the copy changes
//! nothing (there is a test that does exactly that). Every refusal has a name
//! and leaves the running helper, the link and `min_serial` untouched.

use crate::proto::{Failure, FailureKind};
use crate::trust::{self, Reason};
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::io::FromRawFd;
use std::path::{Path, PathBuf};
use std::time::Duration;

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
    pub work_dir: PathBuf,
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
}

impl Default for UpdateEnv {
    fn default() -> Self {
        UpdateEnv {
            stage_dir: PathBuf::from("/var/lib/spark-pulse/helper-stage"),
            work_dir: PathBuf::from("/var/lib/spark-pulse/helper-work"),
            min_serial_path: PathBuf::from("/var/lib/spark-pulse/helper-min-serial"),
            install_dir: PathBuf::from("/usr/local/lib/spark-pulse"),
            link: PathBuf::from(crate::INSTALLED_BINARY),
            version_file: PathBuf::from("/etc/spark-pulse/helper.version"),
            roots: trust::compiled_roots(),
            target: env!("SPARK_PULSE_TARGET").to_string(),
            protocol: crate::PROTOCOL_VERSION,
            running_version: crate::VERSION.to_string(),
            restart: true,
            after_copy: None,
        }
    }
}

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

/// The named refusal for a trust-chain reason.
fn named(reason: Reason) -> Failure {
    match reason {
        Reason::NoRoots => refused("no trust roots compiled in", ""),
        Reason::UntrustedRoot => refused("wrong root", reason.message()),
        Reason::Revoked => refused("revoked serial", reason.message()),
        Reason::BadSignature => refused("bad signature", reason.message()),
        other => refused(other.name().replace('_', " ").as_str(), other.message()),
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

/// `(numbers, is_release)`: a dotted version with an optional `-pre` suffix.
fn version_key(v: &str) -> Option<(Vec<u64>, bool)> {
    let v = v.trim().trim_start_matches('v');
    let v = v.split('+').next().unwrap_or(v);
    let (core, pre) = match v.split_once('-') {
        Some((core, _)) => (core, true),
        None => (v, false),
    };
    let nums: Option<Vec<u64>> = core.split('.').map(|p| p.parse().ok()).collect();
    nums.filter(|n| !n.is_empty()).map(|n| (n, !pre))
}

/// Whether `candidate` is at least `installed`. Unparsable versions are not.
pub fn version_at_least(candidate: &str, installed: &str) -> bool {
    match (version_key(candidate), version_key(installed)) {
        (Some(mut a), Some(mut b)) => {
            let len = a.0.len().max(b.0.len());
            a.0.resize(len, 0);
            b.0.resize(len, 0);
            a >= b
        }
        _ => false,
    }
}

fn parse_meta(text: &str) -> Result<(String, u32, String), Failure> {
    let (mut version, mut protocol, mut target) = (None, None, None);
    for line in text.lines().filter(|l| !l.trim().is_empty()) {
        let (k, v) = line
            .split_once('=')
            .ok_or_else(|| refused("malformed stage metadata", line))?;
        match k.trim() {
            "version" => version = Some(v.trim().to_string()),
            "protocol" => protocol = v.trim().parse().ok(),
            "target" => target = Some(v.trim().to_string()),
            other => {
                return Err(refused(
                    "malformed stage metadata",
                    format!("unknown key {other}"),
                ))
            }
        }
    }
    match (version, protocol, target) {
        (Some(v), Some(p), Some(t)) if !v.is_empty() => Ok((v, p, t)),
        _ => Err(refused(
            "malformed stage metadata",
            "version, protocol and target are all required",
        )),
    }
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
    /// written and nothing needs a restart.
    pub changed: bool,
}

/// Everything but the restart. Refusals change nothing outside `work_dir`.
pub fn apply(env: &UpdateEnv) -> Result<Installed, Failure> {
    if env.roots.is_empty() {
        return Err(named(Reason::NoRoots));
    }
    let dir = open_stage_dir(&env.stage_dir)?;
    let read = (|| {
        Ok::<_, Failure>((
            read_staged(dir, BINARY_NAME, MAX_BINARY)?,
            read_staged(dir, SIG_NAME, MAX_SMALL)?,
            read_staged(dir, CERT_NAME, MAX_SMALL)?,
            read_staged(dir, META_NAME, MAX_SMALL)?,
        ))
    })();
    // SAFETY: `dir` is ours and not used again.
    unsafe { libc::close(dir) };
    let (binary, sig, cert, meta) = read?;

    // Already the installed binary: success, and nothing to restart. (Reading
    // the link follows it to the versioned file the units run.)
    if std::fs::read(&env.link).is_ok_and(|installed| installed == binary) {
        return Ok(Installed {
            version: env.running_version.clone(),
            serial: 0,
            min_serial: read_min_serial(&env.min_serial_path)?,
            changed: false,
        });
    }

    // The root-private copy: from here on the staged files are not read again.
    let _ = std::fs::remove_dir_all(&env.work_dir);
    std::fs::DirBuilder::new()
        .mode(0o700)
        .create(&env.work_dir)
        .map_err(|e| failed(format!("cannot create {}: {e}", env.work_dir.display())))?;
    let result = verify_and_install(env, &binary, &sig, &cert, &meta);
    let _ = std::fs::remove_dir_all(&env.work_dir);
    result
}

fn verify_and_install(
    env: &UpdateEnv,
    binary: &[u8],
    sig: &[u8],
    cert: &[u8],
    meta: &[u8],
) -> Result<Installed, Failure> {
    let copy = env.work_dir.join(BINARY_NAME);
    write_private(&copy, binary, 0o700)?;
    write_private(&env.work_dir.join(SIG_NAME), sig, 0o600)?;
    write_private(&env.work_dir.join(CERT_NAME), cert, 0o600)?;
    write_private(&env.work_dir.join(META_NAME), meta, 0o600)?;
    if let Some(hook) = env.after_copy {
        hook(&env.stage_dir);
    }

    let meta = String::from_utf8(meta.to_vec())
        .map_err(|_| refused("malformed stage metadata", "not UTF-8"))?;
    let (version, protocol, target) = parse_meta(&meta)?;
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
    let verified = trust::verify_bundle(
        &env.roots,
        min_serial,
        &env.target,
        env.protocol,
        &trust::sha256(binary),
        &version,
        sig,
        cert,
    )
    .map_err(|r| named(r.reason))?;
    if !version_at_least(&version, &env.running_version) {
        return Err(refused(
            "lower version",
            format!("{version} is below the running {}", env.running_version),
        ));
    }

    // The root-private copy must run, and say what the signature said.
    let out = std::process::Command::new(&copy)
        .arg("--version")
        .output()
        .map_err(|e| refused("staged helper does not run", e))?;
    let said = String::from_utf8_lossy(&out.stdout);
    if !out.status.success() || said.trim() != format!("{BINARY_NAME} {version}") {
        return Err(refused(
            "staged helper does not run",
            format!("`--version` answered {:?}", said.trim()),
        ));
    }

    let digest: String = trust::sha256(binary)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let name = format!("{BINARY_NAME}-{}", &digest[..12]);
    let previous = std::fs::read_link(&env.link)
        .ok()
        .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()));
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
        if is_versioned(&name) && name != keep && Some(name.as_str()) != previous {
            let _ = std::fs::remove_file(entry.path());
        }
    }
}

/// Restart `serve` through systemd, then exit so `actions` (which runs
/// `Restart=always`) comes back on the new binary. Detached, after the reply.
pub fn schedule_restart() {
    std::thread::spawn(|| {
        std::thread::sleep(Duration::from_millis(1000));
        let systemctl = if Path::new("/usr/bin/systemctl").exists() {
            "/usr/bin/systemctl"
        } else {
            "systemctl"
        };
        // Logged, not fatal: whatever `serve` does, exiting is what brings
        // `actions` back on the new binary, and the control plane reads both
        // units' digests to see whether `serve` followed.
        match std::process::Command::new(systemctl)
            .args(["restart", "--no-block", "spark-pulse-helper.service"])
            .status()
        {
            Ok(status) if status.success() => {
                eprintln!("spark-pulse-helper: restart of spark-pulse-helper.service queued");
            }
            Ok(status) => eprintln!(
                "spark-pulse-helper: `systemctl restart spark-pulse-helper.service` failed: {status}"
            ),
            Err(e) => eprintln!("spark-pulse-helper: cannot run systemctl: {e}"),
        }
        std::thread::sleep(Duration::from_millis(300));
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
}
