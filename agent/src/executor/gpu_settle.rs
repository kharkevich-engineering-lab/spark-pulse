//! Letting the GPU go idle after a container that used it was stopped (#545).
//!
//! Stopping a rank kills its engine. A CUDA client killed in the middle of work
//! left a GB10 at 96 % and full clock with nothing running in most of the tries,
//! with or without Spark Pulse. Asking the engine to exit is no way out: SGLang
//! first finishes every request it has, however long that takes. A CUDA context
//! opened and closed afterwards puts the GPU right, so that is what is done.
//!
//! This binary is static musl and cannot load the driver's library, so the
//! helper beside it does (`spark-pulse-helper gpu-settle`), as this same user.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use bollard::query_parameters::TopOptions;
use bollard::Docker;

use super::{bounded, gpu_sensor};

/// It takes about 0.4 s, and ends itself after 5.
const LONGEST: Duration = Duration::from_secs(6);

/// The host's pids in a `top` answer. Pure.
fn pids(titles: &[String], rows: &[Vec<String>]) -> Vec<u32> {
    let Some(column) = titles.iter().position(|t| t.eq_ignore_ascii_case("PID")) else {
        return Vec::new();
    };
    rows.iter()
        .filter_map(|row| row.get(column)?.trim().parse().ok())
        .collect()
}

/// Whether `pid` has an NVIDIA device open. One that may not be read (another
/// user's) counts as if it had: settling for nothing costs 0.4 s, and not
/// settling leaves the GPU at full clock.
pub(crate) fn holds_gpu(proc_root: &Path, pid: u32) -> bool {
    match std::fs::read_dir(proc_root.join(pid.to_string()).join("fd")) {
        Ok(entries) => entries.flatten().any(|entry| {
            std::fs::read_link(entry.path())
                .is_ok_and(|to| to.to_string_lossy().starts_with("/dev/nvidia"))
        }),
        Err(error) => error.kind() != std::io::ErrorKind::NotFound,
    }
}

/// Whether anything in the container has the GPU open. Asked before a stop.
pub async fn uses_gpu(docker: &Docker, name: &str) -> bool {
    let Ok(top) = docker.top_processes(name, None::<TopOptions>).await else {
        return false; // not running
    };
    pids(
        top.titles.as_deref().unwrap_or_default(),
        top.processes.as_deref().unwrap_or_default(),
    )
    .into_iter()
    .any(|pid| holds_gpu(Path::new("/proc"), pid))
}

fn run(helper: &Path) -> Result<(), String> {
    let mut command = Command::new(helper);
    command.arg("gpu-settle");
    let output = bounded::run(command, LONGEST).map_err(|e| e.to_string())?;
    match output.status {
        Some(status) if status.success() => Ok(()),
        Some(_) => Err(String::from_utf8_lossy(&output.stderr).trim().to_string()),
        None => Err("the driver did not answer".to_string()),
    }
}

/// Settle this node's GPUs, from a thread that is not async (the memory
/// guard's writer, after a SIGKILL). Best effort.
pub fn settle_blocking() {
    let helper: Option<PathBuf> = std::env::current_exe().ok().and_then(|exe| {
        gpu_sensor::sibling_candidates(&exe)
            .into_iter()
            .find(|path| path.is_file())
    });
    let Some(helper) = helper else {
        tracing::warn!("no spark-pulse-helper beside the agent; the GPU may stay at full clock");
        return;
    };
    match run(&helper) {
        Ok(()) => tracing::debug!("the GPU was settled"),
        Err(error) => tracing::warn!(%error, "could not settle the GPU"),
    }
}

/// Settle this node's GPUs. Best effort: the stop itself is already done.
pub async fn settle() {
    if let Err(error) = tokio::task::spawn_blocking(settle_blocking).await {
        tracing::warn!(%error, "could not settle the GPU");
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn pids_come_from_their_own_column() {
        let titles = ["UID", "PID", "PPID", "CMD"].map(String::from);
        let rows = [["1000", "7", "3", "vllm serve"].map(String::from).to_vec()];
        assert_eq!(pids(&titles, &rows), [7]);
        assert!(pids(&titles[2..], &rows).is_empty());
    }

    #[test]
    fn a_process_with_an_nvidia_device_open_holds_the_gpu() {
        let proc_root = tempfile::tempdir().unwrap();
        for (pid, target) in [("7", "/dev/nvidia-uvm"), ("8", "/dev/null")] {
            let fds = proc_root.path().join(pid).join("fd");
            std::fs::create_dir_all(&fds).unwrap();
            symlink(target, fds.join("3")).unwrap();
        }
        assert!(holds_gpu(proc_root.path(), 7));
        assert!(!holds_gpu(proc_root.path(), 8));
        assert!(!holds_gpu(proc_root.path(), 9), "it is gone");
    }

    #[test]
    fn a_process_that_may_not_be_read_counts_as_holding_it() {
        let proc_root = tempfile::tempdir().unwrap();
        std::fs::create_dir(proc_root.path().join("7")).unwrap();
        // Not a directory: an error that is not "gone", whoever runs the test.
        std::fs::write(proc_root.path().join("7/fd"), "").unwrap();
        assert!(holds_gpu(proc_root.path(), 7));
    }

    #[test]
    fn a_helper_that_fails_says_why() {
        assert_eq!(run(Path::new("/bin/echo")), Ok(()));
        // `ls gpu-settle`: no such file, said on stderr.
        assert!(run(Path::new("/bin/ls"))
            .unwrap_err()
            .contains("gpu-settle"));
    }
}
