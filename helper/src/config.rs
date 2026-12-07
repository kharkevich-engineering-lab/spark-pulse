//! `/etc/spark-pulse/helper.toml`: the one fact the helper trusts about who may
//! call it. Written by the installer (#250), root-owned.

use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

pub const DEFAULT_PATH: &str = "/etc/spark-pulse/helper.toml";
/// The unit files never set this; it exists so the integration tests can point
/// at a scratch file. The file's ownership is still checked.
pub const PATH_ENV: &str = "SPARK_PULSE_HELPER_CONFIG";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    /// The only uid whose connections are answered.
    pub agent_uid: u32,
}

pub fn config_path() -> PathBuf {
    match std::env::var_os(PATH_ENV) {
        Some(p) if !p.is_empty() => PathBuf::from(p),
        _ => PathBuf::from(DEFAULT_PATH),
    }
}

/// Parse `agent_uid = <n>`; comments and blank lines are skipped and any other
/// key is an error, so a typo cannot silently leave the helper unconfigured.
pub fn parse(text: &str) -> Result<Config, String> {
    let mut agent_uid = None;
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
            other => return Err(format!("unknown key {other:?}")),
        }
    }
    agent_uid
        .map(|agent_uid| Config { agent_uid })
        .ok_or_else(|| "agent_uid is not set".to_string())
}

/// Load the file, refusing one that anybody but root (or the process's own
/// user, which is how the tests run) could have written.
pub fn load(path: &Path) -> Result<Config, String> {
    let meta =
        std::fs::metadata(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let me = unsafe { libc::geteuid() };
    if meta.uid() != 0 && meta.uid() != me {
        return Err(format!(
            "{} is owned by uid {}, not root",
            path.display(),
            meta.uid()
        ));
    }
    if meta.mode() & 0o022 != 0 {
        return Err(format!(
            "{} is writable by group or others (mode {:o})",
            path.display(),
            meta.mode() & 0o7777
        ));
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
    fn refuses_anything_else() {
        assert!(parse("").is_err());
        assert!(parse("agent_uid = -1").is_err());
        assert!(parse("agent_uid = root").is_err());
        assert!(parse("agent_uid = 1\nagent_gid = 2").is_err());
        assert!(parse("garbage").is_err());
    }
}
