//! A kernel command-line snippet as a helper repair (#267), hosted by `actions`.
//!
//! `SetKernelCmdlineSnippet {id, enabled}` names one snippet from a closed enum
//! (`kho-off` today) and nothing else: the file name, its text and the one
//! program it runs (`update-grub`, no arguments) are constants here. It writes
//! or removes the GRUB drop-in, runs `update-grub`, and **never reboots**: the
//! node keeps its old command line until a person restarts it. If `update-grub`
//! fails the drop-in is put back as it was, so a failed change is not a
//! half-made one. Every step is bounded by one deadline.

use crate::catalogue::{Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure, KernelSnippetId};
use crate::services::failed;
use crate::tunings::run_bounded_env;
use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const NO_UPDATE_GRUB: &str = "update-grub is missing: ";
const NO_GRUB_DIR: &str = "this host has no GRUB drop-in directory: ";
const NO_BOOT_GRUB: &str = "this host has no GRUB boot directory: ";

/// `update-grub` scans disks and writes `/boot/grub/grub.cfg`; give it time,
/// but never longer than what is left of the action's budget.
const UPDATE_GRUB_TIMEOUT: Duration = Duration::from_secs(120);
const BUDGET: Duration = Duration::from_secs(140);

/// What `update-grub` (a script) needs to find its tools. Nothing else is
/// passed.
const GRUB_ENV: [(&str, &str); 2] = [
    (
        "PATH",
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ),
    ("LC_ALL", "C"),
];

/// The one snippet there is: its file under the drop-in directory and its text.
pub struct Snippet {
    pub file: &'static str,
    pub text: &'static str,
}

/// The text the doctor's `kho-off` row describes, byte for byte.
pub const KHO_OFF: Snippet = Snippet {
    file: "99-zz-kho-off.cfg",
    text: "# Written by Spark Pulse (SetKernelCmdlineSnippet kho-off).\n\
           # Remove this file and run update-grub to undo it.\n\
           GRUB_CMDLINE_LINUX_DEFAULT=\"$GRUB_CMDLINE_LINUX_DEFAULT kho=off\"\n",
};

/// The snippet a request names, or why it names none.
pub fn snippet_of(id: i32) -> Result<&'static Snippet, String> {
    match KernelSnippetId::try_from(id) {
        Ok(KernelSnippetId::KhoOff) => Ok(&KHO_OFF),
        Ok(KernelSnippetId::Unspecified) => Err("no snippet was named".to_string()),
        Err(_) => Err(format!("{id} is not a snippet this helper knows")),
    }
}

pub struct SetKernelCmdlineSnippet;

fn need_update_grub(env: &Env) -> Result<(), String> {
    if !env.update_grub.exists() {
        return Err(format!("{NO_UPDATE_GRUB}{}", env.update_grub.display()));
    }
    if !env.grub_dir.is_dir() {
        return Err(format!("{NO_GRUB_DIR}{}", env.grub_dir.display()));
    }
    // `update-grub` writes `grub.cfg` here: a host without it has no GRUB to
    // regenerate, which is "not for this machine", not a failed dry run.
    if !env.boot_grub.is_dir() {
        return Err(format!("{NO_BOOT_GRUB}{}", env.boot_grub.display()));
    }
    Ok(())
}

fn remaining(deadline: Instant) -> Result<Duration, String> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        Err("the change ran out of its time budget".to_string())
    } else {
        Ok(left)
    }
}

/// Put `text` at `path` (or take the file away for `None`) without ever
/// leaving a half-written file where GRUB reads: a sibling temp file, then a
/// rename.
fn put(path: &Path, text: Option<&[u8]>) -> Result<(), String> {
    match text {
        None => match fs::remove_file(path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(format!("cannot remove {}: {e}", path.display())),
        },
        Some(bytes) => {
            let mut temp = PathBuf::from(path);
            temp.set_extension("cfg.tmp");
            let write = || -> std::io::Result<()> {
                let mut file = fs::File::create(&temp)?;
                file.write_all(bytes)?;
                file.sync_all()?;
                fs::set_permissions(&temp, fs::Permissions::from_mode(0o644))?;
                fs::rename(&temp, path)
            };
            write().map_err(|e| {
                let _ = fs::remove_file(&temp);
                format!("cannot write {}: {e}", path.display())
            })
        }
    }
}

fn writable(dir: &Path) -> Result<(), String> {
    let c =
        std::ffi::CString::new(dir.as_os_str().as_encoded_bytes()).map_err(|e| e.to_string())?;
    // SAFETY: `access` reads a NUL-terminated path and nothing else.
    if unsafe { libc::access(c.as_ptr(), libc::W_OK) } != 0 {
        return Err(format!(
            "{} is not writable by this unit: {}",
            dir.display(),
            std::io::Error::last_os_error()
        ));
    }
    Ok(())
}

impl Action for SetKernelCmdlineSnippet {
    type Req = proto::SetKernelCmdlineSnippet;
    type Rep = proto::KernelCmdlineSnippetSet;
    const NAME: &'static str = "SetKernelCmdlineSnippet";
    const TIMEOUT: Duration = Duration::from_secs(160);

    fn available(env: &Env) -> Result<(), String> {
        need_update_grub(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_UPDATE_GRUB)
            || reason.starts_with(NO_GRUB_DIR)
            || reason.starts_with(NO_BOOT_GRUB)
    }

    fn validate(req: &Self::Req) -> Result<(), String> {
        snippet_of(req.id).map(|_| ())
    }

    /// The file first, then `update-grub`. A failing `update-grub` restores the
    /// file; a restore that fails too is a `partial:` failure naming what ran,
    /// so nothing repeats a change over a node in an unknown state.
    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let snippet = snippet_of(req.id).map_err(failed)?;
        let path = env.grub_dir.join(snippet.file);
        let deadline = Instant::now() + BUDGET;
        let before = fs::read(&path).ok();
        let wanted: Option<&[u8]> = req.enabled.then_some(snippet.text.as_bytes());
        let changed = before.as_deref() != wanted;
        if changed {
            put(&path, wanted).map_err(failed)?;
        }
        let ran = remaining(deadline)
            .map(|left| left.min(UPDATE_GRUB_TIMEOUT))
            .and_then(|left| run_bounded_env(&env.update_grub, &[], left, &GRUB_ENV));
        if let Err(why) = ran {
            if !changed {
                return Err(failed(format!("update-grub: {why}")));
            }
            return match put(&path, before.as_deref()) {
                Ok(()) => Err(failed(format!(
                    "update-grub failed: {why}; {} was put back as it was",
                    path.display()
                ))),
                Err(restore) => Err(failed(format!(
                    "partial: update-grub failed: {why}; putting {} back failed: \
                     {restore}; ran: [{} {}]",
                    path.display(),
                    if req.enabled { "wrote" } else { "removed" },
                    path.display()
                ))),
            };
        }
        Ok(proto::KernelCmdlineSnippetSet {
            id: req.id,
            enabled: req.enabled,
            changed,
            path: path.display().to_string(),
        })
    }

    fn sample() -> Self::Req {
        proto::SetKernelCmdlineSnippet {
            id: KernelSnippetId::KhoOff as i32,
            enabled: true,
        }
    }

    /// Everything but the write: the program is there and runnable, the
    /// drop-in directory is one this unit may write (an `access` check, which
    /// a read-only mount answers), and the current file reads.
    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        need_update_grub(env)?;
        let snippet = snippet_of(req.id)?;
        let runnable = fs::metadata(&env.update_grub)
            .map(|m| m.permissions().mode() & 0o111 != 0)
            .unwrap_or(false);
        if !runnable {
            return Err(format!("{} is not executable", env.update_grub.display()));
        }
        // The drop-in directory, and where `update-grub` writes `grub.cfg`:
        // both are `access` checks, which a read-only mount answers.
        for dir in [&env.grub_dir, &env.boot_grub] {
            writable(dir)?;
        }
        match fs::read(env.grub_dir.join(snippet.file)) {
            Ok(_) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(format!("cannot read the current drop-in: {e}")),
        }
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::SetKernelCmdlineSnippet(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::KernelCmdlineSnippetSet(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::catalogue::registered;
    use crate::proto::FailureKind;
    use tempfile::TempDir;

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

    fn env_in(dir: &TempDir, grub_body: &str) -> Env {
        let grub_dir = dir.path().join("grub.d");
        fs::create_dir_all(&grub_dir).unwrap();
        let boot_grub = dir.path().join("boot-grub");
        fs::create_dir_all(&boot_grub).unwrap();
        Env {
            grub_dir,
            boot_grub,
            update_grub: recorder(dir.path(), "update-grub", grub_body),
            ..Env::default()
        }
    }

    fn ask(enabled: bool) -> proto::SetKernelCmdlineSnippet {
        proto::SetKernelCmdlineSnippet {
            id: KernelSnippetId::KhoOff as i32,
            enabled,
        }
    }

    #[test]
    fn only_a_named_snippet_is_accepted() {
        assert!(SetKernelCmdlineSnippet::validate(&ask(true)).is_ok());
        let none = proto::SetKernelCmdlineSnippet {
            id: KernelSnippetId::Unspecified as i32,
            enabled: true,
        };
        assert!(SetKernelCmdlineSnippet::validate(&none).is_err());
        let odd = proto::SetKernelCmdlineSnippet {
            id: 99,
            enabled: true,
        };
        assert!(SetKernelCmdlineSnippet::validate(&odd)
            .unwrap_err()
            .contains("99"));
    }

    #[test]
    fn the_snippet_is_fixed_text_for_a_fixed_file() {
        assert_eq!(KHO_OFF.file, "99-zz-kho-off.cfg");
        assert!(KHO_OFF
            .text
            .ends_with("GRUB_CMDLINE_LINUX_DEFAULT=\"$GRUB_CMDLINE_LINUX_DEFAULT kho=off\"\n"));
        assert_eq!(KHO_OFF.text.matches("kho=off").count(), 1);
    }

    #[test]
    fn enabling_writes_the_file_then_runs_update_grub_with_no_arguments() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        let done = SetKernelCmdlineSnippet::run(&ask(true), &env).unwrap();
        assert!(done.enabled && done.changed);
        let written = fs::read_to_string(env.grub_dir.join("99-zz-kho-off.cfg")).unwrap();
        assert_eq!(written, KHO_OFF.text);
        assert_eq!(log(dir.path(), "update-grub"), "\n");
        // No temp file is left behind.
        assert_eq!(fs::read_dir(&env.grub_dir).unwrap().count(), 1);
    }

    #[test]
    fn disabling_removes_the_file_and_runs_update_grub() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetKernelCmdlineSnippet::run(&ask(true), &env).unwrap();
        let done = SetKernelCmdlineSnippet::run(&ask(false), &env).unwrap();
        assert!(!done.enabled && done.changed);
        assert!(!env.grub_dir.join("99-zz-kho-off.cfg").exists());
        assert_eq!(log(dir.path(), "update-grub").lines().count(), 2);
    }

    #[test]
    fn asking_for_what_is_already_so_changes_no_file_but_still_runs_update_grub() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        SetKernelCmdlineSnippet::run(&ask(true), &env).unwrap();
        let again = SetKernelCmdlineSnippet::run(&ask(true), &env).unwrap();
        assert!(!again.changed);
        // A retry after a failed update-grub must still regenerate the config.
        assert_eq!(log(dir.path(), "update-grub").lines().count(), 2);
        SetKernelCmdlineSnippet::run(&ask(false), &env).unwrap();
        let again = SetKernelCmdlineSnippet::run(&ask(false), &env).unwrap();
        assert!(!again.changed);
    }

    #[test]
    fn a_failing_update_grub_puts_the_file_back_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "echo no space >&2; exit 1");
        let failure = SetKernelCmdlineSnippet::run(&ask(true), &env).unwrap_err();
        assert_eq!(failure.kind, FailureKind::Failed as i32);
        assert!(
            !failure.detail.starts_with("partial:"),
            "{}",
            failure.detail
        );
        assert!(failure.detail.contains("no space"), "{}", failure.detail);
        assert!(failure.detail.contains("put back"), "{}", failure.detail);
        assert!(!env.grub_dir.join("99-zz-kho-off.cfg").exists());
        // And a file that was there is restored, not removed.
        fs::write(env.grub_dir.join("99-zz-kho-off.cfg"), "old\n").unwrap();
        let failure = SetKernelCmdlineSnippet::run(&ask(false), &env).unwrap_err();
        assert!(failure.detail.contains("put back"), "{}", failure.detail);
        assert_eq!(
            fs::read_to_string(env.grub_dir.join("99-zz-kho-off.cfg")).unwrap(),
            "old\n"
        );
    }

    #[test]
    fn a_failure_that_cannot_be_undone_is_partial() {
        let dir = tempfile::tempdir().unwrap();
        // update-grub makes the directory unwritable, then fails.
        let grub_dir = dir.path().join("grub.d");
        fs::create_dir_all(&grub_dir).unwrap();
        let env = Env {
            grub_dir: grub_dir.clone(),
            update_grub: recorder(
                dir.path(),
                "update-grub",
                &format!("rm -rf {0} && touch {0}; exit 1", grub_dir.display()),
            ),
            ..Env::default()
        };
        let failure = SetKernelCmdlineSnippet::run(&ask(true), &env).unwrap_err();
        assert!(failure.detail.starts_with("partial:"), "{}", failure.detail);
    }

    #[test]
    fn a_host_without_update_grub_is_unavailable_and_lacks_the_hardware() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(&dir, "exit 0");
        env.update_grub = dir.path().join("no-update-grub");
        let why = SetKernelCmdlineSnippet::available(&env).unwrap_err();
        assert!(SetKernelCmdlineSnippet::lacks_hardware(&why), "{why}");
        let mut env = env_in(&dir, "exit 0");
        env.grub_dir = dir.path().join("no-such-dir");
        let why = SetKernelCmdlineSnippet::available(&env).unwrap_err();
        assert!(SetKernelCmdlineSnippet::lacks_hardware(&why), "{why}");
        // No /boot/grub: the same "not for this machine", not a dry-run failure.
        let mut env = env_in(&dir, "exit 0");
        env.boot_grub = dir.path().join("no-boot-grub");
        let why = SetKernelCmdlineSnippet::available(&env).unwrap_err();
        assert!(SetKernelCmdlineSnippet::lacks_hardware(&why), "{why}");
        assert!(why.contains("no-boot-grub"), "{why}");
        assert!(
            (registered::<SetKernelCmdlineSnippet>().dry_run_sample)(&env)
                .unwrap_err()
                .starts_with(crate::catalogue::UNAVAILABLE_HERE)
        );
    }

    #[test]
    fn the_dry_run_changes_nothing_and_runs_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        assert!(SetKernelCmdlineSnippet::dry_run(&ask(true), &env).is_ok());
        assert!(SetKernelCmdlineSnippet::dry_run(&ask(false), &env).is_ok());
        assert_eq!(fs::read_dir(&env.grub_dir).unwrap().count(), 0);
        assert_eq!(log(dir.path(), "update-grub"), "");
        assert!((registered::<SetKernelCmdlineSnippet>().dry_run_sample)(&env).is_ok());
    }

    #[test]
    fn the_dry_run_fails_for_a_program_that_cannot_run() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(&dir, "exit 0");
        fs::set_permissions(&env.update_grub, fs::Permissions::from_mode(0o644)).unwrap();
        let why = SetKernelCmdlineSnippet::dry_run(&ask(true), &env).unwrap_err();
        assert!(why.contains("not executable"), "{why}");
    }
}
