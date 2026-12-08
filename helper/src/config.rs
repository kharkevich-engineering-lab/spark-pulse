//! `/etc/spark-pulse/helper.toml`: the one fact the helper trusts about who may
//! call it. Written by the installer (#250), root-owned.

use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

pub const DEFAULT_PATH: &str = "/etc/spark-pulse/helper.toml";
/// Honoured only in a build with the `dev-overrides` feature, and then never
/// by a process running as root.
pub const PATH_ENV: &str = "SPARK_PULSE_HELPER_CONFIG";

/// Whether the environment may override the config and runtime paths.
pub fn overrides_allowed() -> bool {
    cfg!(feature = "dev-overrides") && unsafe { libc::geteuid() } != 0
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    /// The only uid whose connections are answered.
    pub agent_uid: u32,
    /// `allow_unsigned_updates = true`: until release signing lands a helper
    /// has no trust roots, and root may let it install an unsigned bundle
    /// anyway (#356). Absent means off; only root can write this file.
    pub allow_unsigned_updates: bool,
}

pub fn config_path() -> PathBuf {
    match std::env::var_os(PATH_ENV) {
        Some(p) if !p.is_empty() && overrides_allowed() => PathBuf::from(p),
        _ => PathBuf::from(DEFAULT_PATH),
    }
}

const KNOWN_KEYS: [&str; 2] = ["agent_uid", "allow_unsigned_updates"];

/// Levenshtein distance, for catching a typo of a known key.
fn edit_distance(a: &str, b: &str) -> usize {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let mut row: Vec<usize> = (0..=b.len()).collect();
    for (i, ca) in a.iter().enumerate() {
        let mut prev = row[0];
        row[0] = i + 1;
        for (j, cb) in b.iter().enumerate() {
            let next = (row[j + 1] + 1)
                .min(row[j] + 1)
                .min(prev + usize::from(ca != cb));
            prev = row[j + 1];
            row[j + 1] = next;
        }
    }
    row[b.len()]
}

/// Parse `agent_uid = <n>` and `allow_unsigned_updates = true|false`; comments
/// and blank lines are skipped. An unknown key is logged and ignored (a typo
/// still leaves `agent_uid` unset, which is an error).
pub fn parse(text: &str) -> Result<Config, String> {
    let mut agent_uid = None;
    let mut allow_unsigned_updates = false;
    for raw in text.lines() {
        let line = raw.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        let (key, value) = line
            .split_once('=')
            .ok_or_else(|| format!("not a key = value line: {line:?}"))?;
        match key.trim() {
            "agent_uid" => {
                let n: u32 = value
                    .trim()
                    .parse()
                    .map_err(|_| format!("agent_uid is not a uid: {:?}", value.trim()))?;
                agent_uid = Some(n);
            }
            "allow_unsigned_updates" => {
                allow_unsigned_updates = match value.trim() {
                    "true" => true,
                    "false" => false,
                    other => {
                        return Err(format!(
                            "allow_unsigned_updates is not true or false: {other:?}"
                        ))
                    }
                };
            }
            // A key this helper does not know is logged and ignored, so a newer
            // installer's key cannot stop an older helper from starting (#356
            // made `allow_unsigned_updates` one that did). One within edit
            // distance 2 of a known key is a typo, and an error: a mistyped
            // switch must not pass silently.
            other => {
                if let Some(known) = KNOWN_KEYS.iter().find(|k| edit_distance(other, k) <= 2) {
                    return Err(format!("unknown key {other:?}: did you mean {known:?}?"));
                }
                eprintln!(
                    "spark-pulse-helper: warning: ignoring unknown key {other:?} in helper.toml"
                );
            }
        }
    }
    agent_uid
        .map(|agent_uid| Config {
            agent_uid,
            allow_unsigned_updates,
        })
        .ok_or_else(|| "agent_uid is not set".to_string())
}

/// Whether something at `uid`/`mode` may be trusted by a process running as
/// `euid`. As root, it must be root's, not a symlink, and not writable by group
/// or others; otherwise root or the process's own user (how the tests run).
pub fn judge(what: &str, uid: u32, mode: u32, is_symlink: bool, euid: u32) -> Result<(), String> {
    if euid == 0 && is_symlink {
        return Err(format!("{what} is a symlink"));
    }
    if uid != 0 && !(euid != 0 && uid == euid) {
        return Err(format!("{what} is owned by uid {uid}, not root"));
    }
    if mode & 0o022 != 0 {
        return Err(format!(
            "{what} is writable by group or others (mode {:o})",
            mode & 0o7777
        ));
    }
    Ok(())
}

/// Load the file. Run as root, the file and its directory must both be root's
/// and not symlinks, so nobody else can choose who the agent is.
pub fn load(path: &Path) -> Result<Config, String> {
    let euid = unsafe { libc::geteuid() };
    let link = std::fs::symlink_metadata(path)
        .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let meta =
        std::fs::metadata(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    judge(
        &path.display().to_string(),
        meta.uid(),
        meta.mode(),
        link.file_type().is_symlink(),
        euid,
    )?;
    if euid == 0 {
        let dir = path.parent().unwrap_or(Path::new("/"));
        let dir_link = std::fs::symlink_metadata(dir)
            .map_err(|e| format!("cannot read {}: {e}", dir.display()))?;
        judge(
            &dir.display().to_string(),
            dir_link.uid(),
            dir_link.mode(),
            dir_link.file_type().is_symlink(),
            euid,
        )?;
    }
    let text = std::fs::read_to_string(path)
        .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    parse(&text)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_the_uid() {
        assert_eq!(parse("agent_uid = 1000\n").unwrap().agent_uid, 1000);
        assert_eq!(
            parse("# installed\n\nagent_uid=1001 # the agent\n")
                .unwrap()
                .agent_uid,
            1001
        );
    }

    #[test]
    fn the_unsigned_update_switch_is_off_unless_root_turns_it_on() {
        assert!(!parse("agent_uid = 1\n").unwrap().allow_unsigned_updates);
        assert!(
            parse("agent_uid = 1\nallow_unsigned_updates = true # for now\n")
                .unwrap()
                .allow_unsigned_updates
        );
        assert!(
            !parse("agent_uid = 1\nallow_unsigned_updates = false\n")
                .unwrap()
                .allow_unsigned_updates
        );
        assert!(parse("agent_uid = 1\nallow_unsigned_updates = yes").is_err());
    }

    #[test]
    fn root_trusts_only_root_owned_unwritable_non_symlinks() {
        assert!(judge("f", 0, 0o100644, false, 0).is_ok());
        assert!(judge("f", 1000, 0o100644, false, 0).is_err(), "not root's");
        assert!(judge("f", 0, 0o100644, true, 0).is_err(), "a symlink");
        assert!(judge("f", 0, 0o100664, false, 0).is_err(), "group-writable");
        assert!(judge("d", 0, 0o040777, false, 0).is_err(), "world-writable");
        // A non-root process (the tests) also trusts its own files.
        assert!(judge("f", 1000, 0o100644, false, 1000).is_ok());
        assert!(judge("f", 1001, 0o100644, false, 1000).is_err());
    }

    #[test]
    fn the_environment_cannot_move_the_config_without_the_feature() {
        if !cfg!(feature = "dev-overrides") {
            std::env::set_var(PATH_ENV, "/tmp/evil.toml");
            assert_eq!(config_path(), PathBuf::from(DEFAULT_PATH));
            std::env::remove_var(PATH_ENV);
        }
    }

    #[test]
    fn refuses_anything_else() {
        assert!(parse("").is_err());
        assert!(parse("agent_uid = -1").is_err());
        assert!(parse("agent_uid = root").is_err());
        // A key unlike any known one is ignored (logged), not fatal; one close
        // to a known key is a typo and refused.
        assert_eq!(parse("agent_uid = 1\nfuture_key = 2").unwrap().agent_uid, 1);
        assert!(parse("agent_uid = 1\nallow_unsigned_update = false").is_err());
        assert!(parse("agent_uid = 1\nallow_unsigned_updtes = false").is_err());
        assert!(parse("agent_uid = 1\nagent_gid = 2").is_err());
        assert!(parse("garbage").is_err());
    }
}
