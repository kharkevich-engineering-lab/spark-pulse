//! Cgroup attribution: which container a pid or a cgroup id belongs to.
//!
//! Two directions, because the two kinds of probe need both. A victim is a
//! **pid**, named by the tracepoint and resolved through `/proc/<pid>/cgroup`
//! (the victim lingers briefly, and the helper drains within a fraction of a
//! second). A **cgroup id** is what `bpf_get_current_cgroup_id()` returns and
//! equals the cgroup directory's inode, so resolving one walks the cgroup
//! filesystem once and keeps inode to path, refreshing on a miss at most once a
//! second (a container that started after the walk is found by the next one).
//!
//! The container id comes from the scope's name: `docker-<id>.scope` and
//! `libpod-<id>.scope` (Podman). `agent/src/executor/stats.rs` maps a pid to a
//! container the other way round, by the `docker-` marker alone.

use std::collections::HashMap;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

/// The refresh a miss may trigger, at most this often.
pub const REFRESH_EVERY: Duration = Duration::from_secs(1);
/// A cgroup tree deeper or wider than this is not walked further: the walk
/// runs on the drain thread and must stay cheap.
const MAX_DEPTH: usize = 16;
const MAX_DIRS: usize = 50_000;
/// Ids kept across walks: a cgroup that was just removed still resolves (a
/// victim's scope may be gone by the time its event is decoded). The least
/// recently seen are dropped past this.
pub const KEEP: usize = 4096;

/// A container's id from a cgroup path. Recognised, whatever the cgroup driver:
/// `docker-<id>.scope` and `libpod-<id>.scope` (systemd driver, also under
/// `machine.slice` or a user slice), `libpod-<id>` with no `.scope`, and the
/// cgroupfs driver's `/docker/<id>`. `None` for any path not inside one.
pub fn container_id_of_path(path: &str) -> Option<String> {
    let hex = |s: &str| s.len() >= 12 && s.bytes().all(|b| b.is_ascii_hexdigit());
    let mut previous = "";
    for part in path.split('/') {
        let named = part.strip_suffix(".scope").unwrap_or(part);
        let id = named
            .strip_prefix("docker-")
            .or_else(|| named.strip_prefix("libpod-"));
        if let Some(id) = id.filter(|id| hex(id)) {
            return Some(id.to_string());
        }
        if previous == "docker" && hex(part) {
            return Some(part.to_string());
        }
        previous = part;
    }
    None
}

/// The cgroup v2 path in `/proc/<pid>/cgroup` text (`0::<path>`), if any.
pub fn unified_path(text: &str) -> Option<String> {
    text.lines()
        .find_map(|line| line.strip_prefix("0::"))
        .map(|p| p.trim().to_string())
}

/// What a lookup found, and why not when it did not.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Attribution {
    /// The cgroup directory's inode: the id a BPF program sees.
    pub cgroup_id: Option<u64>,
    pub container_id: Option<String>,
    /// Set when `container_id` is empty: what the lookup could not do.
    pub reason: Option<String>,
}

/// Resolves pids and cgroup ids against a cgroup filesystem and a procfs, both
/// injectable so a test points them at a scratch tree.
pub struct Resolver {
    cgroup_root: PathBuf,
    proc_root: PathBuf,
    /// Cgroup id to path and the walk that last saw it.
    by_id: HashMap<u64, (String, u64)>,
    walks: u64,
    refreshed: Option<Instant>,
}

impl Resolver {
    pub fn new(cgroup_root: impl Into<PathBuf>, proc_root: impl Into<PathBuf>) -> Resolver {
        Resolver {
            cgroup_root: cgroup_root.into(),
            proc_root: proc_root.into(),
            by_id: HashMap::new(),
            walks: 0,
            refreshed: None,
        }
    }

    /// The real host.
    pub fn host() -> Resolver {
        Resolver::new("/sys/fs/cgroup", "/proc")
    }

    /// The container a **pid** is in, by its own `/proc/<pid>/cgroup`.
    pub fn of_pid(&self, pid: u32) -> Attribution {
        let file = self.proc_root.join(pid.to_string()).join("cgroup");
        let text = match std::fs::read_to_string(&file) {
            Ok(t) => t,
            Err(e) => {
                return Attribution {
                    cgroup_id: None,
                    container_id: None,
                    reason: Some(format!("cannot read /proc/{pid}/cgroup: {e}")),
                }
            }
        };
        let Some(path) = unified_path(&text) else {
            return Attribution {
                cgroup_id: None,
                container_id: None,
                reason: Some("no cgroup v2 entry for the process".to_string()),
            };
        };
        let cgroup_id = self.inode_of(&path);
        match container_id_of_path(&path) {
            Some(id) => Attribution {
                cgroup_id,
                container_id: Some(id),
                reason: None,
            },
            None => Attribution {
                cgroup_id,
                container_id: None,
                reason: Some(format!("not in a container scope ({path})")),
            },
        }
    }

    /// The cgroup path (`/system.slice/docker-<id>.scope`) of a **cgroup id**,
    /// from the cache, walking the filesystem again on a miss once the last
    /// walk is at least [`REFRESH_EVERY`] old.
    pub fn path_of_id(&mut self, id: u64, now: Instant) -> Option<&str> {
        if !self.by_id.contains_key(&id) {
            let due = self
                .refreshed
                .map(|at| now.saturating_duration_since(at) >= REFRESH_EVERY)
                .unwrap_or(true);
            if due {
                self.refresh(now);
            }
        }
        self.by_id.get(&id).map(|(path, _)| path.as_str())
    }

    /// The container a **cgroup id** is in.
    pub fn of_cgroup_id(&mut self, id: u64, now: Instant) -> Option<String> {
        self.path_of_id(id, now).and_then(container_id_of_path)
    }

    fn inode_of(&self, cgroup_path: &str) -> Option<u64> {
        std::fs::metadata(self.cgroup_root.join(cgroup_path.trim_start_matches('/')))
            .ok()
            .map(|m| m.ino())
    }

    /// Walk the filesystem now, so the first lookup is not the first walk.
    pub fn warm(&mut self, now: Instant) {
        self.refresh(now);
    }

    /// Merge a walk into the map rather than replacing it, so what vanished
    /// since the last walk still resolves until it is the least recently seen.
    fn refresh(&mut self, now: Instant) {
        self.refreshed = Some(now);
        self.walks += 1;
        let mut found = HashMap::new();
        let mut budget = MAX_DIRS;
        walk(&self.cgroup_root, "", 0, &mut budget, &mut found);
        for (id, path) in found {
            self.by_id.insert(id, (path, self.walks));
        }
        if self.by_id.len() > KEEP {
            let mut stamps: Vec<u64> = self.by_id.values().map(|(_, w)| *w).collect();
            stamps.sort_unstable();
            let cutoff = stamps[self.by_id.len() - KEEP];
            self.by_id.retain(|_, (_, w)| *w >= cutoff);
        }
    }
}

fn walk(dir: &Path, rel: &str, depth: usize, budget: &mut usize, out: &mut HashMap<u64, String>) {
    if depth > MAX_DEPTH {
        return;
    }
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        // `file_type` does not follow symlinks: a link is never walked.
        let Ok(kind) = entry.file_type() else {
            continue;
        };
        if !kind.is_dir() || *budget == 0 {
            continue;
        }
        *budget -= 1;
        let Ok(meta) = entry.metadata() else { continue };
        let name = entry.file_name();
        let child = format!("{rel}/{}", name.to_string_lossy());
        out.insert(meta.ino(), child.clone());
        walk(&entry.path(), &child, depth + 1, budget, out);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    #[test]
    fn docker_and_podman_scopes_name_a_container() {
        assert_eq!(
            container_id_of_path(&format!("/system.slice/docker-{ID}.scope")).as_deref(),
            Some(ID)
        );
        assert_eq!(
            container_id_of_path(&format!(
                "/user.slice/user-1000.slice/user@1000.service/user.slice/libpod-{ID}.scope/container"
            ))
            .as_deref(),
            Some(ID)
        );
    }

    #[test]
    fn other_scopes_and_non_hex_ids_name_nothing() {
        assert_eq!(container_id_of_path("/system.slice/ssh.service"), None);
        assert_eq!(container_id_of_path("/user.slice/session-3.scope"), None);
        assert_eq!(container_id_of_path("/x/docker-nothex!!!!!!!.scope"), None);
        assert_eq!(container_id_of_path("/x/docker-ab.scope"), None);
        assert_eq!(container_id_of_path("/x/libpod-conmon-1.scope"), None);
        assert_eq!(container_id_of_path("/docker/not-an-id"), None);
        assert_eq!(container_id_of_path("/docker"), None);
    }

    #[test]
    fn the_cgroupfs_driver_and_machine_slice_layouts_name_a_container() {
        assert_eq!(
            container_id_of_path(&format!("/docker/{ID}")).as_deref(),
            Some(ID)
        );
        assert_eq!(
            container_id_of_path(&format!("/docker/{ID}/init")).as_deref(),
            Some(ID)
        );
        assert_eq!(
            container_id_of_path(&format!("/libpod-{ID}")).as_deref(),
            Some(ID)
        );
        assert_eq!(
            container_id_of_path(&format!("/machine.slice/libpod-{ID}.scope/container")).as_deref(),
            Some(ID)
        );
        assert_eq!(
            container_id_of_path(&format!("/libpod_parent/libpod-{ID}")).as_deref(),
            Some(ID)
        );
    }

    #[test]
    fn the_unified_line_is_the_one_read() {
        let text = "12:cpu:/old\n0::/system.slice/x.scope\n";
        assert_eq!(unified_path(text).as_deref(), Some("/system.slice/x.scope"));
        assert_eq!(unified_path("1:name=systemd:/a\n"), None);
    }

    /// A scratch cgroupfs and procfs: one Docker scope, one Podman scope.
    fn tree() -> (tempfile::TempDir, Resolver) {
        let dir = tempfile::tempdir().unwrap();
        let cg = dir.path().join("cgroup");
        let proc = dir.path().join("proc");
        let podman = "f".repeat(64);
        std::fs::create_dir_all(cg.join(format!("system.slice/docker-{ID}.scope"))).unwrap();
        std::fs::create_dir_all(cg.join(format!("user.slice/libpod-{podman}.scope"))).unwrap();
        for (pid, path) in [
            (100, format!("/system.slice/docker-{ID}.scope")),
            (200, format!("/user.slice/libpod-{podman}.scope")),
            (300, "/system.slice".to_string()),
        ] {
            let p = proc.join(pid.to_string());
            std::fs::create_dir_all(&p).unwrap();
            std::fs::write(p.join("cgroup"), format!("0::{path}\n")).unwrap();
        }
        let resolver = Resolver::new(&cg, &proc);
        (dir, resolver)
    }

    #[test]
    fn a_pid_resolves_through_its_proc_cgroup_for_docker_and_podman() {
        let (_dir, r) = tree();
        let docker = r.of_pid(100);
        assert_eq!(docker.container_id.as_deref(), Some(ID));
        assert!(docker.cgroup_id.is_some() && docker.reason.is_none());
        assert_eq!(r.of_pid(200).container_id, Some("f".repeat(64)));
    }

    #[test]
    fn a_pid_outside_a_scope_or_gone_keeps_a_reason() {
        let (_dir, r) = tree();
        let host = r.of_pid(300);
        assert!(host.container_id.is_none());
        assert!(host.reason.unwrap().contains("not in a container scope"));
        let gone = r.of_pid(999);
        assert!(gone.reason.unwrap().contains("/proc/999/cgroup"));
    }

    #[test]
    fn a_cgroup_id_resolves_through_the_walk_and_a_miss_refreshes_once_a_second() {
        let (dir, mut r) = tree();
        let t0 = Instant::now();
        let id = r.of_pid(100).cgroup_id.unwrap();
        assert_eq!(r.of_cgroup_id(id, t0).as_deref(), Some(ID));
        // A scope that appears after the walk.
        let late = "a".repeat(64);
        let late_dir = dir
            .path()
            .join(format!("cgroup/system.slice/docker-{late}.scope"));
        std::fs::create_dir_all(&late_dir).unwrap();
        let late_id = std::fs::metadata(&late_dir).unwrap().ino();
        // Under a second after the last walk: no new walk, still a miss.
        assert_eq!(
            r.of_cgroup_id(late_id, t0 + Duration::from_millis(500)),
            None
        );
        // Past it: found.
        assert_eq!(
            r.of_cgroup_id(late_id, t0 + Duration::from_millis(1500))
                .as_deref(),
            Some(late.as_str())
        );
    }

    #[test]
    fn a_cgroup_removed_since_the_walk_still_resolves_and_the_map_stays_bounded() {
        let (dir, mut r) = tree();
        let t0 = Instant::now();
        r.warm(t0);
        let id = r.of_pid(100).cgroup_id.unwrap();
        std::fs::remove_dir_all(
            dir.path()
                .join(format!("cgroup/system.slice/docker-{ID}.scope")),
        )
        .unwrap();
        // A later walk no longer sees it, and it is still known.
        r.refresh(t0 + Duration::from_secs(5));
        assert_eq!(
            r.of_cgroup_id(id, t0 + Duration::from_secs(5)).as_deref(),
            Some(ID)
        );
        // Many walks of many directories cannot grow the map without bound.
        for n in 0..(KEEP + 50) {
            std::fs::create_dir_all(dir.path().join(format!("cgroup/bulk/d{n}"))).unwrap();
        }
        r.refresh(t0 + Duration::from_secs(10));
        assert!(r.by_id.len() <= KEEP + 60);
        r.refresh(t0 + Duration::from_secs(20));
        assert!(r.by_id.len() <= KEEP + 60);
    }
}
