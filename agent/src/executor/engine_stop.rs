//! Asking an engine to leave the GPU before its container is stopped (#545).
//!
//! `docker stop` signals PID 1 alone. A rank's PID 1 is a keepalive and its
//! engine an exec beside it, so the engine was only ever killed. A CUDA client
//! killed in the middle of work leaves a GB10 at full clock and 96 % with
//! nothing running, most of the times it was tried; one that exits by itself
//! never did. So the engine is sent a SIGTERM and given time to let the GPU go.
//!
//! No command is run: the pids are the host's, from the daemon's process table,
//! and the engine runs as the operator, as this agent does.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::time::{Duration, Instant};

use bollard::query_parameters::{InspectContainerOptions, TopOptions};
use bollard::Docker;

/// How long an engine may take. SGLang on two nodes took 17 to 19 s to finish
/// what it was generating.
const GRACE: Duration = Duration::from_secs(30);
const POLL: Duration = Duration::from_millis(250);

#[derive(Debug, Clone, PartialEq, Eq)]
struct Process {
    pid: i32,
    parent: i32,
    command: String,
}

/// The rows of a `top` answer. Empty when a column this needs is missing. Pure.
fn processes(titles: &[String], rows: &[Vec<String>]) -> Vec<Process> {
    let column = |names: &[&str]| {
        titles
            .iter()
            .position(|t| names.contains(&t.to_ascii_uppercase().as_str()))
    };
    let (Some(pid), Some(parent), Some(command)) = (
        column(&["PID"]),
        column(&["PPID"]),
        column(&["CMD", "COMMAND", "ARGS"]),
    ) else {
        return Vec::new();
    };
    rows.iter()
        .filter_map(|row| {
            Some(Process {
                pid: row.get(pid)?.trim().parse().ok().filter(|p| *p > 1)?,
                parent: row.get(parent)?.trim().parse().ok()?,
                command: row.get(command)?.clone(),
            })
        })
        .collect()
}

fn is_shell(command: &str) -> bool {
    let program = command.split_whitespace().next().unwrap_or_default();
    matches!(
        // A login shell's name starts with a dash.
        program
            .rsplit('/')
            .next()
            .unwrap_or_default()
            .trim_start_matches('-'),
        "sh" | "bash" | "dash"
    )
}

/// Every engine started beside PID 1, with the processes under it. Pure.
///
/// An engine is its first process, not its workers: a worker that dies under
/// its parent is the crash this is here to avoid. Nor is it a shell of the
/// launch script: one that dies of the signal leaves the engine running.
fn engines_of(table: &[Process], init: i32) -> BTreeMap<i32, BTreeSet<i32>> {
    let known: BTreeSet<i32> = table.iter().map(|p| p.pid).collect();
    let mut children: BTreeMap<i32, Vec<&Process>> = BTreeMap::new();
    for process in table {
        children.entry(process.parent).or_default().push(process);
    }
    let mut engines: BTreeMap<i32, BTreeSet<i32>> = BTreeMap::new();
    let mut seen = BTreeSet::new();
    // (process, the engine it is under)
    let mut open: Vec<(&Process, Option<i32>)> = table
        .iter()
        .filter(|p| p.pid != init && !known.contains(&p.parent))
        .map(|p| (p, None))
        .collect();
    while let Some((process, above)) = open.pop() {
        if !seen.insert(process.pid) {
            continue;
        }
        let engine = above.or_else(|| (!is_shell(&process.command)).then_some(process.pid));
        if let Some(engine) = engine {
            engines.entry(engine).or_default().insert(process.pid);
        }
        for child in children.get(&process.pid).into_iter().flatten() {
            open.push((child, engine));
        }
    }
    engines
}

/// Whether `pid` has an NVIDIA device open. One that is gone has not, and one
/// this agent may not read is not waited for: it could not be signalled either.
fn holds_gpu(proc_root: &Path, pid: i32) -> bool {
    std::fs::read_dir(proc_root.join(pid.to_string()).join("fd")).is_ok_and(|entries| {
        entries.flatten().any(|entry| {
            std::fs::read_link(entry.path())
                .is_ok_and(|to| to.to_string_lossy().starts_with("/dev/nvidia"))
        })
    })
}

/// Look every `poll` until `held` says no: `true`, or `false` after `grace`.
async fn let_go(held: impl Fn() -> bool, grace: Duration, poll: Duration) -> bool {
    let started = Instant::now();
    while started.elapsed() < grace {
        tokio::time::sleep(poll).await;
        if !held() {
            return true;
        }
    }
    false
}

/// Ask what holds the GPU in `name` to exit, and wait until it has let go. Best
/// effort: whatever is left is stopped with the container.
pub async fn release_gpu(docker: &Docker, name: &str) {
    let Ok(described) = docker
        .inspect_container(name, None::<InspectContainerOptions>)
        .await
    else {
        return;
    };
    // Without PID 1's pid it could not be told from an engine.
    let Some(init) = described
        .state
        .and_then(|s| s.pid)
        .and_then(|pid| i32::try_from(pid).ok())
        .filter(|pid| *pid > 1)
    else {
        return;
    };
    let Ok(top) = docker.top_processes(name, None::<TopOptions>).await else {
        return; // not running
    };
    let table = processes(
        top.titles.as_deref().unwrap_or_default(),
        top.processes.as_deref().unwrap_or_default(),
    );
    let holds = |pid: &i32| holds_gpu(Path::new("/proc"), *pid);
    let mut asked = BTreeSet::new();
    for (engine, members) in engines_of(&table, init) {
        if !members.iter().any(holds) {
            continue;
        }
        // SAFETY: a plain signal to one process; `processes` keeps pids above 1.
        if unsafe { libc::kill(engine, libc::SIGTERM) } == 0 {
            asked.extend(members);
        } else {
            let error = std::io::Error::last_os_error();
            tracing::warn!(%name, engine, %error, "could not ask the engine to exit");
        }
    }
    if asked.is_empty() {
        return;
    }
    let started = Instant::now();
    if let_go(|| asked.iter().any(holds), GRACE, POLL).await {
        tracing::info!(%name, seconds = started.elapsed().as_secs(), "the engine let the GPU go");
    } else {
        tracing::warn!(%name, "the engine still holds the GPU; it is killed with its container");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn table(rows: &[(i32, i32, &str)]) -> Vec<Process> {
        rows.iter()
            .map(|(pid, parent, command)| Process {
                pid: *pid,
                parent: *parent,
                command: command.to_string(),
            })
            .collect()
    }

    #[test]
    fn the_engine_is_asked_and_not_its_workers_or_the_shells_around_it() {
        // What a rank looks like: 900 is containerd's shim, on the host.
        let rank = table(&[
            (1000, 900, "sh -c sleep infinity"),
            (1057, 1000, "sleep infinity"),
            (
                1070,
                900,
                "bash -lc bash /workspace/exec-script.sh >> /proc/1/fd/1 2>&1",
            ),
            (1080, 1070, "bash /workspace/exec-script.sh"),
            (1081, 1080, "python3 -m sglang.launch_server --tp 2"),
            (1138, 1081, "sglang::scheduler_TP0_EP0"),
            (1139, 1081, "sglang::detokenizer"),
        ]);
        assert_eq!(
            engines_of(&rank, 1000),
            BTreeMap::from([(1081, BTreeSet::from([1081, 1138, 1139]))])
        );
    }

    #[test]
    fn a_container_that_is_its_own_program_is_left_to_docker() {
        let own = table(&[(1000, 900, "registry serve"), (1001, 1000, "worker")]);
        assert!(engines_of(&own, 1000).is_empty());
    }

    #[test]
    fn a_process_table_without_parents_names_nobody() {
        let titles = ["UID", "PID", "CMD"].map(String::from);
        let rows = [["1000", "7", "vllm"].map(String::from).to_vec()];
        assert!(processes(&titles, &rows).is_empty());
        let titles = ["UID", "PID", "PPID", "CMD"].map(String::from);
        let rows = [
            ["1000", "7", "3", "vllm serve"].map(String::from).to_vec(),
            ["0", "1", "0", "init"].map(String::from).to_vec(),
            ["0", "-1", "0", "all"].map(String::from).to_vec(),
        ];
        assert_eq!(processes(&titles, &rows), table(&[(7, 3, "vllm serve")]));
    }

    #[tokio::test]
    async fn the_wait_ends_when_the_gpu_is_let_go_or_the_grace_is_over() {
        let looks = std::cell::Cell::new(0);
        let held = || {
            looks.set(looks.get() + 1);
            looks.get() < 3
        };
        let tick = Duration::from_millis(1);
        assert!(let_go(held, Duration::from_secs(30), tick).await);
        assert_eq!(looks.get(), 3);
        assert!(!let_go(|| true, Duration::from_millis(5), tick).await);
    }

    #[test]
    fn a_process_with_an_nvidia_device_open_holds_the_gpu() {
        let proc_root = tempfile::tempdir().unwrap();
        for (pid, target) in [("7", "/dev/nvidia0"), ("8", "/dev/null")] {
            let fds = proc_root.path().join(pid).join("fd");
            std::fs::create_dir_all(&fds).unwrap();
            std::os::unix::fs::symlink(target, fds.join("3")).unwrap();
        }
        assert!(holds_gpu(proc_root.path(), 7));
        assert!(!holds_gpu(proc_root.path(), 8));
        assert!(!holds_gpu(proc_root.path(), 9), "it is gone");
    }
}
