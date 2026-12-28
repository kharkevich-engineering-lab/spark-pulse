//! Model snapshots on this node's disk.
//!
//! Deliberately few operations, and none of them decides anything: list what
//! is there, delete it, and cut one revision down to the files it is told to
//! keep. Whether a listing *means* the model is
//! verified, partial or absent is the control plane's question — it holds the
//! manifest, it knows the revision that was asked for, and `hub_cache` already
//! answers it from exactly this input.
//!
//! That split is the whole point. The previous arrangement shipped
//! `hub_cache.py` to each node over SSH and ran it there, which is a second
//! copy of the verifier on a machine that may not have the interpreter to run
//! it. Re-implementing the verifier here in Rust would be a *third*. A
//! directory listing cannot disagree with itself.

use std::fs;
use std::path::{Path, PathBuf};

use crate::proto::{
    ListSnapshot, PruneSnapshot, RemoveSnapshot, SnapshotFile, SnapshotListing, SnapshotPruning,
    SnapshotRemoval,
};

use super::OpError;

/// Resolve the snapshot directory a request names.
///
/// A hub repository holds `snapshots/<revision>/`, and `refs/main` names the
/// revision when the caller did not. A request naming no revision and a
/// repository with no ref is not an error: it is a repository with nothing
/// checked out, which the listing reports as absent.
fn snapshot_dir(repo_path: &str, revision: &str) -> Option<(PathBuf, String)> {
    let repo = &repo_dir(repo_path);
    let revision = if revision.is_empty() {
        fs::read_to_string(repo.join("refs").join("main"))
            .ok()?
            .trim()
            .to_string()
    } else {
        revision.to_string()
    };
    if revision.is_empty() {
        return None;
    }
    Some((repo.join("snapshots").join(&revision), revision))
}

/// The repository directory a request names. `~/...` is this node's own home:
/// the control plane cannot know a peer's, and a model download is told where
/// to put the bytes in that form, so the same form must find them again.
fn repo_dir(raw: &str) -> PathBuf {
    super::cache::expand(raw, super::cache::home_dir().as_deref())
        .unwrap_or_else(|_| PathBuf::from(raw))
}

/// The repository directory a destructive request may name: absolute once
/// expanded, no `..`, a final component `models--*` whose parent is `hub`, and
/// nothing that leads somewhere else.
fn confined_repo(raw: &str) -> Result<PathBuf, OpError> {
    let repo = super::cache::expand(raw, super::cache::home_dir().as_deref())
        .map_err(|message| OpError::new("ValueError", message))?;
    confine(&repo, raw)
}

/// Whether `repo` is a `models--*` entry directly inside a `hub` directory.
///
/// The entry itself may be a symlink (an operator moves a large model to
/// another disk and links it back), provided the link sits directly in the hub
/// and its target is a real directory rather than another link: the hub must
/// be real, and what the link names must be the directory itself.
/// Anything else that resolves elsewhere is refused. The path returned is the
/// one named, never the target: removing it removes the link, not the data.
/// A path that does not exist yet is fine (a download makes it).
pub(super) fn confine(repo: &Path, raw: &str) -> Result<PathBuf, OpError> {
    confine_resolved(repo, raw).map(|(named, _)| named)
}

/// `confine`, and beside the named path the directory it was resolved to
/// (`None` when nothing exists there yet). A caller that goes on to read the
/// repository uses that one answer rather than resolving the link a second
/// time, when the link may already point somewhere else. The target is not
/// asked to look like a hub entry here: an empty or half-downloaded one
/// (only `blobs/*.incomplete`) must still be removable and resumable. What is
/// *read* is held to that shape by the caller (serve).
pub(super) fn confine_resolved(
    repo: &Path,
    raw: &str,
) -> Result<(PathBuf, Option<PathBuf>), OpError> {
    let refuse = |why: &str| OpError::new("ValueError", format!("repo_path {raw:?}: {why}"));
    if !repo.is_absolute()
        || repo
            .components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
    {
        return Err(refuse("must be an absolute path with no .."));
    }
    let name = repo
        .file_name()
        .and_then(|n| n.to_str())
        .filter(|n| n.starts_with("models--") && n.len() > "models--".len())
        .ok_or_else(|| refuse("must name a models--* directory"))?
        .to_string();
    let parent = repo
        .parent()
        .filter(|p| p.file_name().is_some_and(|n| n == "hub"))
        .ok_or_else(|| refuse("must sit directly inside a hub directory"))?;
    let Ok(meta) = fs::symlink_metadata(repo) else {
        return Ok((repo.to_path_buf(), None));
    };
    let hub = fs::canonicalize(parent).map_err(|_| refuse("its hub cannot be read"))?;
    if !meta.file_type().is_symlink() {
        return match fs::canonicalize(repo) {
            Ok(real) if real == hub.join(&name) => Ok((repo.to_path_buf(), Some(real))),
            _ => Err(refuse("resolves outside its hub")),
        };
    }
    let target = fs::read_link(repo).map_err(|_| refuse("its link cannot be read"))?;
    let target = if target.is_absolute() {
        target
    } else {
        hub.join(target)
    };
    if target
        .components()
        .any(|c| matches!(c, std::path::Component::ParentDir))
    {
        return Err(refuse("is a link that climbs with .."));
    }
    // The target's own final component must be the directory itself, not
    // another link; a link higher up (a symlinked `/home`) is the machine's
    // layout and is looked through.
    let direct = target
        .parent()
        .zip(target.file_name())
        .and_then(|(dir, leaf)| fs::canonicalize(dir).ok().map(|dir| dir.join(leaf)));
    match (fs::canonicalize(&target), direct) {
        (Ok(real), Some(direct)) if real == direct && real.is_dir() => {
            Ok((repo.to_path_buf(), Some(real)))
        }
        // A dangling link names nothing to remove or serve; the rest is a
        // chain of links, which is what could lead out.
        (Ok(_), _) => Err(refuse("is a link whose target is itself a link")),
        (Err(_), _) => Err(refuse("is a link to a place that cannot be read")),
    }
}

pub fn list(request: &ListSnapshot) -> Result<SnapshotListing, OpError> {
    let Some((dir, revision)) = snapshot_dir(&request.repo_path, &request.revision) else {
        return Ok(SnapshotListing {
            revision: String::new(),
            present: false,
            files: Vec::new(),
            bytes_present: 0,
            marker_json: String::new(),
            incomplete_bytes: Some(in_flight_bytes(&request.repo_path)),
        });
    };

    if !dir.is_dir() {
        return Ok(SnapshotListing {
            revision,
            present: false,
            files: Vec::new(),
            bytes_present: 0,
            marker_json: String::new(),
            incomplete_bytes: Some(in_flight_bytes(&request.repo_path)),
        });
    }

    let mut files = Vec::new();
    let mut bytes = 0_u64;
    walk(&dir, &dir, request.deep, &mut files, &mut bytes);
    files.sort_by(|a, b| a.path.cmp(&b.path));

    Ok(SnapshotListing {
        revision,
        present: true,
        files,
        bytes_present: bytes,
        marker_json: read_marker(&request.repo_path),
        incomplete_bytes: Some(in_flight_bytes(&request.repo_path)),
    })
}

/// The bytes of the files being downloaded into a repository: what
/// `blobs/*.incomplete` hold now. A download of one large file finishes none
/// for hours, and this is what shows it moving. Anything unreadable counts 0.
fn in_flight_bytes(repo_path: &str) -> u64 {
    let Ok(entries) = fs::read_dir(Path::new(repo_path).join("blobs")) else {
        return 0;
    };
    entries
        .flatten()
        .filter(|e| e.file_name().to_string_lossy().ends_with(".incomplete"))
        .filter_map(|e| e.metadata().ok())
        .filter(|m| m.is_file())
        .map(|m| m.len())
        .sum()
}

/// The most of a completion marker that is read: it holds a handful of fields
/// and a filter, and a file that large is not one of ours.
const MARKER_LIMIT: u64 = 64 * 1024;

/// The completion marker beside the repository's snapshots, as written, or
/// empty when there is none. Interpreting it is the control plane's job.
fn read_marker(repo_path: &str) -> String {
    let path = repo_dir(repo_path)
        .join(".spark-pulse")
        .join("replica.json");
    match fs::metadata(&path) {
        Ok(meta) if meta.is_file() && meta.len() <= MARKER_LIMIT => {
            fs::read_to_string(&path).unwrap_or_default()
        }
        _ => String::new(),
    }
}

/// Walk a snapshot, recording each file's relative path and size.
///
/// Sizes come from the *resolved* file, because a hub snapshot is symlinks
/// into `blobs/` and the size of a symlink is the length of its target's name.
/// Whether the entry was a symlink is reported separately: a copy that lost
/// them is a different thing on disk, and the control plane wants to know.
fn walk(root: &Path, dir: &Path, deep: bool, files: &mut Vec<SnapshotFile>, bytes: &mut u64) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let is_symlink = fs::symlink_metadata(&path)
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(false);

        if path.is_dir() {
            walk(root, &path, deep, files, bytes);
            continue;
        }

        // `exists` follows the link. A snapshot copied without its blobs is
        // a directory of links that lead nowhere, and reporting those as
        // zero-byte files would hand the control plane a size mismatch to
        // explain instead of the actual fault.
        let resolved = path.exists();
        let size = if resolved {
            fs::metadata(&path).map(|m| m.len()).unwrap_or(0)
        } else {
            0
        };
        *bytes += size;
        files.push(SnapshotFile {
            path: path
                .strip_prefix(root)
                .unwrap_or(&path)
                .to_string_lossy()
                .to_string(),
            size_bytes: size,
            sha256: if deep && resolved {
                sha256(&path)
            } else {
                String::new()
            },
            is_symlink,
            resolved,
        });
    }
}

fn sha256(path: &Path) -> String {
    let Ok(mut file) = fs::File::open(path) else {
        return String::new();
    };
    let mut hasher = ring::digest::Context::new(&ring::digest::SHA256);
    let mut buffer = vec![0u8; 1 << 20];
    loop {
        match std::io::Read::read(&mut file, &mut buffer) {
            Ok(0) => break,
            Ok(n) => hasher.update(&buffer[..n]),
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => return String::new(),
        }
    }
    super::download::hex_lower(hasher.finish().as_ref())
}

/// Delete one snapshot, or the whole repository when no revision is named.
///
/// Removing a revision leaves the blobs behind on purpose: they are shared
/// between revisions, and a delete that took them would silently break the
/// other snapshot in the same repository. Reclaiming everything is what
/// naming no revision does.
pub fn remove(request: &RemoveSnapshot) -> Result<SnapshotRemoval, OpError> {
    if request.repo_path.trim().is_empty() {
        return Err(OpError::new("ValueError", "repo_path is required"));
    }
    // What this deletes is a whole directory tree, so the path is held to what
    // the serve listener holds its own to: a real `models--*` directory of a
    // `hub`, and a revision that is one plain name. `~`, `~/` and `~/../x`
    // expand to places that are not one, and are refused.
    let repo = confined_repo(&request.repo_path)?;
    if !request.revision.is_empty() && !super::serve::revision_ok(&request.revision) {
        return Err(OpError::new(
            "ValueError",
            "revision must be one plain name, not a path",
        ));
    }

    let target = if request.revision.is_empty() {
        repo.clone()
    } else {
        repo.join("snapshots").join(&request.revision)
    };

    if !target.exists() {
        return Ok(SnapshotRemoval {
            removed: false,
            freed_bytes: 0,
            paths: Vec::new(),
            left_behind: String::new(),
        });
    }

    // A link in the hub is only unlinked: the data it names may be another
    // disk's, and is the operator's to keep, so nothing is freed and the
    // reply names what was left.
    let link = fs::symlink_metadata(&target)
        .ok()
        .filter(|m| m.file_type().is_symlink())
        .and_then(|_| fs::read_link(&target).ok());
    let (freed, left_behind) = match &link {
        Some(to) => (0, to.to_string_lossy().to_string()),
        None => (size_on_disk(&target), String::new()),
    };
    let removal = if link.is_some() {
        fs::remove_file(&target)
    } else {
        fs::remove_dir_all(&target)
    };
    removal.map_err(|error| {
        OpError::new(
            "RuntimeError",
            format!("could not remove {}: {error}", target.display()),
        )
    })?;

    Ok(SnapshotRemoval {
        removed: true,
        freed_bytes: freed,
        paths: vec![target.to_string_lossy().to_string()],
        left_behind,
    })
}

/// Bytes a directory tree occupies, following symlinks to the blobs they name.
fn size_on_disk(path: &Path) -> u64 {
    if path.is_file() {
        return fs::metadata(path).map(|m| m.len()).unwrap_or(0);
    }
    let Ok(entries) = fs::read_dir(path) else {
        return 0;
    };
    entries
        .flatten()
        .map(|entry| size_on_disk(&entry.path()))
        .sum()
}

// ── Pruning one revision to the files a run still reads ─────────────────────

/// Cut one revision down to `keep_paths`, and remove the blobs nothing links.
///
/// The steps, in the order that makes an interruption harmless:
///
/// 1. **Refuse, changing nothing**, unless the repository is a `models--*`
///    entry of a hub, the revision's snapshot is a real directory, the marker
///    is there to write, and every kept path is an entry of the snapshot that
///    leads to bytes. The control plane resolved the paths from its manifest;
///    nothing is matched or guessed here.
/// 2. **Write the marker.** From this point the copy says it holds only the
///    kept files, so stopping anywhere below leaves a filtered copy with
///    files left over, which the next run finishes — never a partial one.
/// 3. **Unlink** every other entry of that revision's snapshot. Another
///    revision's snapshot is read, never written.
/// 4. **Remove the blobs no snapshot entry of any revision links.** All of
///    them, not only this run's: that is what finishes a run cut short
///    between 3 and 4. A download in flight (`*.incomplete`) and its lock are
///    left, and a blob that is itself a link is unlinked, never followed.
///
/// A repository that is a link in the hub (a model moved to another disk) is
/// pruned where it really is — the blobs live there — and the reply names
/// that directory. Every path removed is built from the resolved repository
/// and a name read out of it, so nothing outside it can be named.
pub fn prune(request: &PruneSnapshot) -> Result<SnapshotPruning, OpError> {
    prune_with(request, || Ok(()))
}

/// [`prune`], with a call made after the marker is written and before the
/// first file goes. An error from it stops the run there, which is how the
/// tests stand in for a process that died at that point.
fn prune_with(
    request: &PruneSnapshot,
    before_removing: impl FnOnce() -> Result<(), OpError>,
) -> Result<SnapshotPruning, OpError> {
    let refuse = |why: String| OpError::new("ValueError", why);
    if request.repo_path.trim().is_empty() {
        return Err(refuse("repo_path is required".into()));
    }
    if !super::serve::revision_ok(&request.revision) {
        return Err(refuse(
            "revision is required, and must be one plain name, not a path".into(),
        ));
    }
    if request.keep_paths.is_empty() {
        return Err(refuse(
            "keep_paths is empty: that would delete the whole revision".into(),
        ));
    }
    if request.marker_json.trim().is_empty() {
        return Err(refuse(
            "marker_json is required: a pruned copy without its marker is a partial one".into(),
        ));
    }
    if request.marker_json.len() as u64 > MARKER_LIMIT {
        return Err(refuse(format!(
            "marker_json is over {MARKER_LIMIT} bytes, more than a marker is read back at"
        )));
    }
    let mut keep = std::collections::BTreeSet::new();
    for raw in &request.keep_paths {
        let path = Path::new(raw);
        let plain = !raw.is_empty()
            && path
                .components()
                .all(|c| matches!(c, std::path::Component::Normal(_)));
        if !plain {
            return Err(refuse(format!(
                "keep path {raw:?} is not a plain path inside the snapshot"
            )));
        }
        keep.insert(path.to_path_buf());
    }

    let named = super::cache::expand(&request.repo_path, super::cache::home_dir().as_deref())
        .map_err(|message| OpError::new("ValueError", message))?;
    let (named, resolved) = confine_resolved(&named, &request.repo_path)?;
    let Some(repo) = resolved else {
        return Err(refuse(format!(
            "there is no repository at {}",
            named.display()
        )));
    };
    let entry_is_link = fs::symlink_metadata(&named)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false);
    let snapshot = repo.join("snapshots").join(&request.revision);
    let is_real_dir = fs::symlink_metadata(&snapshot)
        .map(|m| m.is_dir() && !m.file_type().is_symlink())
        .unwrap_or(false);
    if !is_real_dir {
        return Err(refuse(format!(
            "there is no snapshot of revision {} at {}",
            request.revision,
            repo.display()
        )));
    }

    let mut entries = Vec::new();
    snapshot_entries(&snapshot, &snapshot, &mut entries).map_err(|error| {
        OpError::new(
            "RuntimeError",
            format!("could not read {}: {error}", snapshot.display()),
        )
    })?;
    let present: std::collections::BTreeSet<&Path> = entries.iter().map(PathBuf::as_path).collect();
    for path in &keep {
        if !present.contains(path.as_path()) {
            return Err(refuse(format!(
                "{} is to be kept and is not in the snapshot; nothing was removed",
                path.display()
            )));
        }
        // `exists` follows the link: an entry whose blob is gone is not a
        // file this copy has, and pruning around it would bless a broken copy.
        if !snapshot.join(path).exists() {
            return Err(refuse(format!(
                "{} is to be kept and its link leads nowhere; nothing was removed",
                path.display()
            )));
        }
    }

    // What every other entry of every revision leads to, read before anything
    // goes: a revision that cannot be read protects nothing, so the prune is
    // refused with nothing changed rather than taking its blobs with it.
    let blobs = repo.join("blobs");
    let going: std::collections::BTreeSet<PathBuf> = entries
        .iter()
        .filter(|e| !keep.contains(e.as_path()))
        .map(|e| snapshot.join(e))
        .collect();
    let linked = linked_blobs(&repo, &blobs, &going)
        .map_err(|message| refuse(format!("{message}; nothing was removed")))?;

    // 2. The marker, before anything goes. Left alone when it already says
    // exactly this, so a second run writes nothing at all.
    let marker = repo.join(".spark-pulse").join("replica.json");
    if fs::read_to_string(&marker).ok().as_deref() != Some(request.marker_json.as_str()) {
        write_marker(&marker, &request.marker_json)?;
    }
    before_removing()?;

    // 3. The revision's other entries.
    let io = |path: &Path, error: std::io::Error| {
        OpError::new(
            "RuntimeError",
            format!("could not remove {}: {error}", path.display()),
        )
    };
    let mut freed = 0_u64;
    let mut files_removed = 0_u32;
    for relative in entries.iter().filter(|e| !keep.contains(e.as_path())) {
        let path = snapshot.join(relative);
        let meta = fs::symlink_metadata(&path).map_err(|e| io(&path, e))?;
        fs::remove_file(&path).map_err(|e| io(&path, e))?;
        if !meta.file_type().is_symlink() {
            // A plain file in the snapshot (a copy that lost its links).
            freed += meta.len();
        }
        files_removed += 1;
    }
    remove_empty_dirs(&snapshot, &snapshot);

    // 4. The blobs nothing links any more.
    let mut blobs_removed = 0_u32;
    if let Ok(found) = fs::read_dir(&blobs) {
        for entry in found.flatten() {
            let path = entry.path();
            let name = entry.file_name();
            let name = name.to_string_lossy();
            if name.ends_with(".incomplete") || name.ends_with(".lock") {
                continue;
            }
            let Ok(meta) = fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.is_dir() || linked.protects(&path) {
                continue;
            }
            fs::remove_file(&path).map_err(|e| io(&path, e))?;
            if !meta.file_type().is_symlink() {
                freed += meta.len();
            }
            blobs_removed += 1;
        }
    }

    Ok(SnapshotPruning {
        files_removed,
        blobs_removed,
        freed_bytes: freed,
        files_kept: keep.len() as u32,
        resolved_path: if entry_is_link {
            repo.to_string_lossy().to_string()
        } else {
            String::new()
        },
    })
}

/// Every entry of a snapshot, relative to it. A link is an entry whatever it
/// names (a directory included) and is never descended into.
fn snapshot_entries(root: &Path, dir: &Path, found: &mut Vec<PathBuf>) -> std::io::Result<()> {
    for entry in fs::read_dir(dir)? {
        let path = entry?.path();
        let meta = fs::symlink_metadata(&path)?;
        if meta.is_dir() && !meta.file_type().is_symlink() {
            snapshot_entries(root, &path, found)?;
        } else {
            found.push(path.strip_prefix(root).unwrap_or(&path).to_path_buf());
        }
    }
    Ok(())
}

/// Directories of a snapshot that pruning left with nothing in them.
fn remove_empty_dirs(root: &Path, dir: &Path) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let real_dir = fs::symlink_metadata(&path)
            .map(|m| m.is_dir() && !m.file_type().is_symlink())
            .unwrap_or(false);
        if real_dir {
            remove_empty_dirs(root, &path);
        }
    }
    if dir != root {
        // Fails, harmlessly, on a directory that still holds something.
        let _ = fs::remove_dir(dir);
    }
}

/// What the snapshot entries of *any* revision of a repository lead to.
struct LinkedBlobs {
    /// One hop, read lexically: an entry is `../../blobs/<name>`, and only
    /// names directly inside `blobs` are kept here.
    lexical: std::collections::BTreeSet<PathBuf>,
    /// Every entry followed to the file it finally names. A link spelled any
    /// other way (an absolute path through a home that is itself a link, a
    /// chain of links) still reaches the same file, so a blob is kept when
    /// it resolves to one of these, whatever the lexical reading made of it.
    resolved: std::collections::BTreeSet<PathBuf>,
}

impl LinkedBlobs {
    /// Whether the blob at `path` is still led to by some entry.
    fn protects(&self, path: &Path) -> bool {
        self.lexical.contains(path)
            || fs::canonicalize(path).is_ok_and(|real| self.resolved.contains(&real))
    }
}

/// The blobs of `repo` some snapshot entry of *any* revision links, bar the
/// entries in `skip` (the ones this prune removes).
///
/// Fails closed: any revision that cannot be read is an error, never a
/// revision that links nothing. Only a revision that is not a real directory
/// (a stray file, a link) or that vanished while it was read is passed over.
fn linked_blobs(
    repo: &Path,
    blobs: &Path,
    skip: &std::collections::BTreeSet<PathBuf>,
) -> Result<LinkedBlobs, String> {
    let mut linked = LinkedBlobs {
        lexical: std::collections::BTreeSet::new(),
        resolved: std::collections::BTreeSet::new(),
    };
    let snapshots = repo.join("snapshots");
    let unreadable =
        |path: &Path, error: std::io::Error| format!("could not read {}: {error}", path.display());
    let revisions = fs::read_dir(&snapshots).map_err(|e| unreadable(&snapshots, e))?;
    for revision in revisions {
        let root = revision.map_err(|e| unreadable(&snapshots, e))?.path();
        let meta = match fs::symlink_metadata(&root) {
            Ok(meta) => meta,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => return Err(unreadable(&root, error)),
        };
        if !meta.is_dir() || meta.file_type().is_symlink() {
            continue;
        }
        let mut entries = Vec::new();
        match snapshot_entries(&root, &root, &mut entries) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound && !root.exists() => {
                continue;
            }
            Err(error) => return Err(unreadable(&root, error)),
        }
        for relative in entries {
            let entry = root.join(&relative);
            if skip.contains(&entry) {
                continue;
            }
            let Ok(target) = fs::read_link(&entry) else {
                continue;
            };
            if let Ok(real) = fs::canonicalize(&entry) {
                linked.resolved.insert(real);
            }
            let base = entry.parent().unwrap_or(&root);
            let target = normalize(&base.join(target));
            if target.parent() == Some(blobs) {
                linked.lexical.insert(target);
            }
        }
    }
    Ok(linked)
}

/// A path with its `.` and `..` folded away, without touching the disk.
fn normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            std::path::Component::ParentDir => {
                out.pop();
            }
            std::path::Component::CurDir => {}
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// Write beside the marker and rename over it: a reader sees the old marker
/// or the new one, never half of either.
fn write_marker(marker: &Path, content: &str) -> Result<(), OpError> {
    let io = |path: &Path, error: std::io::Error| {
        OpError::new(
            "RuntimeError",
            format!("could not write {}: {error}", path.display()),
        )
    };
    let dir = marker.parent().unwrap_or(marker);
    fs::create_dir_all(dir).map_err(|e| io(dir, e))?;
    let tmp = dir.join(".replica.json.tmp");
    fs::write(&tmp, content).map_err(|e| io(&tmp, e))?;
    fs::rename(&tmp, marker).map_err(|e| io(marker, e))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs as unix_fs;

    fn repo(root: &Path, revision: &str) -> PathBuf {
        let snapshot = root.join("snapshots").join(revision);
        fs::create_dir_all(&snapshot).unwrap();
        fs::create_dir_all(root.join("refs")).unwrap();
        fs::write(root.join("refs").join("main"), revision).unwrap();
        snapshot
    }

    fn marker_path(root: &Path) -> PathBuf {
        root.join(".spark-pulse").join("replica.json")
    }

    fn marker_of(root: &Path) -> String {
        read_marker(&root.to_string_lossy())
    }

    #[test]
    fn a_marker_is_listed_verbatim() {
        let tmp = tempfile::tempdir().unwrap();
        fs::create_dir_all(marker_path(tmp.path()).parent().unwrap()).unwrap();
        let body = "{\"allow_patterns\": [\"*.gguf\"],\n \"revision\":\"abc\"}";
        fs::write(marker_path(tmp.path()), body).unwrap();
        assert_eq!(marker_of(tmp.path()), body);
    }

    #[test]
    fn no_marker_lists_as_empty() {
        let tmp = tempfile::tempdir().unwrap();
        assert_eq!(marker_of(tmp.path()), "");
    }

    #[test]
    fn a_marker_over_the_limit_is_not_read() {
        let tmp = tempfile::tempdir().unwrap();
        fs::create_dir_all(marker_path(tmp.path()).parent().unwrap()).unwrap();
        fs::write(
            marker_path(tmp.path()),
            vec![b'x'; MARKER_LIMIT as usize + 1],
        )
        .unwrap();
        assert_eq!(marker_of(tmp.path()), "");
        fs::write(marker_path(tmp.path()), vec![b'x'; MARKER_LIMIT as usize]).unwrap();
        assert_eq!(marker_of(tmp.path()).len(), MARKER_LIMIT as usize);
    }

    #[test]
    fn a_marker_that_is_a_directory_is_not_read() {
        let tmp = tempfile::tempdir().unwrap();
        fs::create_dir_all(marker_path(tmp.path())).unwrap();
        assert_eq!(marker_of(tmp.path()), "");
    }

    #[test]
    fn a_marker_that_is_not_utf8_is_not_read() {
        let tmp = tempfile::tempdir().unwrap();
        fs::create_dir_all(marker_path(tmp.path()).parent().unwrap()).unwrap();
        fs::write(marker_path(tmp.path()), [0xff, 0xfe, 0x00]).unwrap();
        assert_eq!(marker_of(tmp.path()), "");
    }

    #[test]
    fn a_download_in_flight_is_counted_even_before_any_snapshot_exists() {
        let tmp = tempfile::tempdir().unwrap();
        let request = ListSnapshot {
            repo_path: tmp.path().to_string_lossy().to_string(),
            revision: String::new(),
            deep: false,
        };
        // No blobs directory: nothing in flight, and the agent says so (0, not
        // absent: absent is what an agent that cannot say sends).
        assert_eq!(list(&request).unwrap().incomplete_bytes, Some(0));

        fs::create_dir_all(tmp.path().join("blobs")).unwrap();
        fs::write(tmp.path().join("blobs/aa.incomplete"), vec![0u8; 40]).unwrap();
        fs::write(tmp.path().join("blobs/bb.incomplete"), vec![0u8; 2]).unwrap();
        fs::write(tmp.path().join("blobs/cc"), vec![0u8; 500]).unwrap();
        let listing = list(&request).unwrap();
        assert!(!listing.present);
        assert_eq!(listing.incomplete_bytes, Some(42));
    }

    #[test]
    fn lists_a_snapshot_by_its_revision() {
        let tmp = tempfile::tempdir().unwrap();
        let snapshot = repo(tmp.path(), "abc123");
        fs::write(snapshot.join("config.json"), "{}").unwrap();
        fs::write(snapshot.join("model.safetensors"), vec![0u8; 128]).unwrap();

        let listing = list(&ListSnapshot {
            repo_path: tmp.path().to_string_lossy().to_string(),
            revision: "abc123".into(),
            deep: false,
        })
        .unwrap();

        assert!(listing.present);
        assert_eq!(listing.revision, "abc123");
        assert_eq!(listing.files.len(), 2);
        assert_eq!(listing.bytes_present, 130);
    }

    #[test]
    fn falls_back_to_the_ref_when_no_revision_is_named() {
        let tmp = tempfile::tempdir().unwrap();
        let snapshot = repo(tmp.path(), "deadbeef");
        fs::write(snapshot.join("config.json"), "{}").unwrap();

        let listing = list(&ListSnapshot {
            repo_path: tmp.path().to_string_lossy().to_string(),
            revision: String::new(),
            deep: false,
        })
        .unwrap();

        assert_eq!(listing.revision, "deadbeef");
        assert!(listing.present);
    }

    #[test]
    fn a_symlinked_file_reports_the_size_of_what_it_points_at() {
        // A hub snapshot is symlinks into `blobs/`; the size of the link is
        // the length of a filename, which is not what anybody wants to see.
        let tmp = tempfile::tempdir().unwrap();
        let snapshot = repo(tmp.path(), "abc");
        let blobs = tmp.path().join("blobs");
        fs::create_dir_all(&blobs).unwrap();
        fs::write(blobs.join("sha256-x"), vec![7u8; 4096]).unwrap();
        unix_fs::symlink(blobs.join("sha256-x"), snapshot.join("weights.bin")).unwrap();

        let listing = list(&ListSnapshot {
            repo_path: tmp.path().to_string_lossy().to_string(),
            revision: "abc".into(),
            deep: false,
        })
        .unwrap();

        assert_eq!(listing.files[0].size_bytes, 4096);
        assert!(listing.files[0].is_symlink);
        assert!(listing.files[0].resolved);
    }

    #[test]
    fn a_symlink_whose_blob_never_arrived_is_reported_unresolved() {
        // What a copy that took `snapshots/` and left `blobs/` behind looks
        // like on disk, and the reason `resolved` exists.
        let tmp = tempfile::tempdir().unwrap();
        let snapshot = repo(tmp.path(), "abc");
        unix_fs::symlink(
            tmp.path().join("blobs").join("gone"),
            snapshot.join("w.bin"),
        )
        .unwrap();

        let listing = list(&ListSnapshot {
            repo_path: tmp.path().to_string_lossy().to_string(),
            revision: "abc".into(),
            deep: true,
        })
        .unwrap();

        let file = &listing.files[0];
        assert!(file.is_symlink);
        assert!(!file.resolved, "a dangling link must not read as present");
        assert_eq!(file.size_bytes, 0);
        assert_eq!(listing.bytes_present, 0);
    }

    #[test]
    fn a_missing_snapshot_is_absent_rather_than_an_error() {
        let tmp = tempfile::tempdir().unwrap();

        let listing = list(&ListSnapshot {
            repo_path: tmp
                .path()
                .join("nothing-here")
                .to_string_lossy()
                .to_string(),
            revision: "abc".into(),
            deep: false,
        })
        .unwrap();

        assert!(!listing.present);
        assert!(listing.files.is_empty());
    }

    #[test]
    fn a_deep_listing_hashes_every_file() {
        let tmp = tempfile::tempdir().unwrap();
        let snapshot = repo(tmp.path(), "abc");
        fs::write(snapshot.join("config.json"), "{}").unwrap();

        let listing = list(&ListSnapshot {
            repo_path: tmp.path().to_string_lossy().to_string(),
            revision: "abc".into(),
            deep: true,
        })
        .unwrap();

        // sha256 of "{}"
        assert_eq!(
            listing.files[0].sha256,
            "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
        );
    }

    #[test]
    fn removing_a_revision_leaves_the_other_one_alone() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("hub/models--o--n");
        fs::create_dir_all(&root).unwrap();
        let keep = repo(&root, "keep");
        let drop = root.join("snapshots").join("drop");
        fs::create_dir_all(&drop).unwrap();
        fs::write(keep.join("a"), "a").unwrap();
        fs::write(drop.join("b"), vec![0u8; 64]).unwrap();

        let removal = remove(&RemoveSnapshot {
            repo_path: root.to_string_lossy().to_string(),
            revision: "drop".into(),
        })
        .unwrap();

        assert!(removal.removed);
        assert_eq!(removal.freed_bytes, 64);
        assert!(keep.join("a").exists());
    }

    #[test]
    fn removing_without_a_revision_takes_the_whole_repository() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("hub/models--o--n");
        fs::create_dir_all(&root).unwrap();
        let snapshot = repo(&root, "abc");
        fs::write(snapshot.join("a"), vec![0u8; 32]).unwrap();

        let removal = remove(&RemoveSnapshot {
            repo_path: root.to_string_lossy().to_string(),
            revision: String::new(),
        })
        .unwrap();

        assert!(removal.removed);
        assert!(!root.exists());
    }

    #[test]
    fn removing_what_is_not_there_is_not_an_error() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("hub/models--o--n");
        fs::create_dir_all(&root).unwrap();

        let removal = remove(&RemoveSnapshot {
            repo_path: tmp
                .path()
                .join("hub/models--o--gone")
                .to_string_lossy()
                .to_string(),
            revision: String::new(),
        })
        .unwrap();

        assert!(!removal.removed);
        assert_eq!(removal.freed_bytes, 0);
    }

    #[test]
    fn a_removal_is_confined_to_a_models_directory_of_a_hub() {
        let tmp = tempfile::tempdir().unwrap();
        let victim = tmp.path().join("hub/models--o--n");
        fs::create_dir_all(victim.join("snapshots/rev")).unwrap();
        let outside = tmp.path().join("precious");
        fs::create_dir_all(outside.join("snapshots")).unwrap();
        fs::write(outside.join("x"), "x").unwrap();
        let ask = |path: &str, revision: &str| {
            remove(&RemoveSnapshot {
                repo_path: path.into(),
                revision: revision.into(),
            })
        };
        // The home directory and what leaves it are not a model.
        for path in ["~", "~/", "~/../x", "/", "/tmp", "relative/models--o--n"] {
            assert!(ask(path, "").is_err(), "{path:?} must be refused");
        }
        // Wrong name, wrong parent, a way out through `..`.
        let named = |p: PathBuf| p.to_string_lossy().to_string();
        assert!(ask(&named(tmp.path().join("hub/other")), "").is_err());
        assert!(ask(&named(tmp.path().join("models--o--n")), "").is_err());
        assert!(ask(
            &named(tmp.path().join("hub/models--o--n/../../precious")),
            ""
        )
        .is_err());
        // A link in the hub to a real directory (a model moved to another
        // disk) is allowed, and removing it removes the link, not the data.
        let hub = tmp.path().join("hub");
        std::os::unix::fs::symlink(&outside, hub.join("models--o--link")).unwrap();
        // A link whose target is itself reached through a link, one that
        // climbs with `..`, and one that dangles lead nowhere safe.
        std::os::unix::fs::symlink(&outside, tmp.path().join("hop")).unwrap();
        std::os::unix::fs::symlink(tmp.path().join("hop"), hub.join("models--o--chain")).unwrap();
        std::os::unix::fs::symlink("../precious", hub.join("models--o--climb")).unwrap();
        std::os::unix::fs::symlink(tmp.path().join("gone"), hub.join("models--o--dangling"))
            .unwrap();
        for bad in ["chain", "climb", "dangling"] {
            let path = named(hub.join(format!("models--o--{bad}")));
            assert!(ask(&path, "").is_err(), "{bad} must be refused");
        }
        assert!(
            ask(&named(hub.join("models--o--link")), "")
                .unwrap()
                .removed
        );
        assert!(!hub.join("models--o--link").exists());
        assert!(outside.join("x").exists());
        // A revision is one plain name.
        let repo_path = named(victim.clone());
        for revision in ["..", "../x", "a/b", "."] {
            assert!(ask(&repo_path, revision).is_err(), "{revision:?}");
        }
        assert!(victim.exists());
        assert!(ask(&repo_path, "rev").unwrap().removed);
    }

    #[test]
    fn a_link_to_a_half_downloaded_target_can_be_confined_and_removed() {
        use std::os::unix::fs::symlink;
        let tmp = tempfile::tempdir().unwrap();
        let hub = tmp.path().join("hub");
        fs::create_dir_all(&hub).unwrap();
        let moved = tmp.path().join("disk2/models--o--half");
        fs::create_dir_all(moved.join("blobs")).unwrap();
        fs::write(moved.join("blobs/x.incomplete"), "x").unwrap();
        symlink(&moved, hub.join("models--o--half")).unwrap();
        let named = hub.join("models--o--half");
        // What a download starts from: the same confinement, which accepts it
        // (the download then refuses any link on its own, separately).
        assert!(confine(&named, &named.to_string_lossy()).is_ok());
        let removal = remove(&RemoveSnapshot {
            repo_path: named.to_string_lossy().to_string(),
            revision: String::new(),
        })
        .unwrap();
        assert!(removal.removed);
        assert!(!named.exists());
        assert!(moved.join("blobs/x.incomplete").exists());
    }

    // ── prune ────────────────────────────────────────────────────────────

    const MARKER: &str = "{\"allow_patterns\": [\"*.json\"], \"revision\": \"rev\"}";

    /// A hub entry with one revision: each file a blob and a relative link.
    fn hub_entry(tmp: &Path, name: &str, revision: &str, files: &[(&str, &[u8])]) -> PathBuf {
        let root = tmp.join("hub").join(name);
        add_revision(&root, revision, files);
        root
    }

    fn add_revision(root: &Path, revision: &str, files: &[(&str, &[u8])]) {
        let blobs = root.join("blobs");
        fs::create_dir_all(&blobs).unwrap();
        for (path, data) in files {
            let blob = format!("blob-{}-{}", data.len(), data.first().copied().unwrap_or(0));
            fs::write(blobs.join(&blob), data).unwrap();
            let link = root.join("snapshots").join(revision).join(path);
            fs::create_dir_all(link.parent().unwrap()).unwrap();
            let depth = Path::new(path).components().count() + 1;
            let up = "../".repeat(depth);
            unix_fs::symlink(format!("{up}blobs/{blob}"), &link).unwrap();
        }
    }

    fn pruning(root: &Path, revision: &str, keep: &[&str]) -> PruneSnapshot {
        PruneSnapshot {
            repo_path: root.to_string_lossy().to_string(),
            revision: revision.into(),
            keep_paths: keep.iter().map(|k| k.to_string()).collect(),
            marker_json: MARKER.into(),
        }
    }

    fn names(dir: &Path) -> Vec<String> {
        let mut found: Vec<String> = fs::read_dir(dir)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().to_string())
            .collect();
        found.sort();
        found
    }

    const PACK: &[(&str, &[u8])] = &[
        ("config.json", b"{\"a\": 1}"),
        ("shard-1.safetensors", &[1u8; 4096]),
        ("shard-2.safetensors", &[2u8; 8192]),
    ];

    #[test]
    fn pruning_keeps_the_named_files_and_removes_the_rest_with_their_blobs() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);

        let done = prune(&pruning(
            &root,
            "rev",
            &["config.json", "shard-1.safetensors"],
        ))
        .unwrap();

        assert_eq!(done.files_removed, 1);
        assert_eq!(done.blobs_removed, 1);
        assert_eq!(done.freed_bytes, 8192, "the blob once, not the link too");
        assert_eq!(done.files_kept, 2);
        assert_eq!(done.resolved_path, "");
        let snapshot = root.join("snapshots/rev");
        assert_eq!(names(&snapshot), ["config.json", "shard-1.safetensors"]);
        assert_eq!(fs::read(snapshot.join("config.json")).unwrap(), PACK[0].1);
        assert_eq!(
            fs::read(snapshot.join("shard-1.safetensors")).unwrap(),
            PACK[1].1
        );
        assert_eq!(names(&root.join("blobs")).len(), 2);
        assert_eq!(marker_of(&root), MARKER);
    }

    #[test]
    fn a_kept_file_linked_through_another_spelling_of_the_path_keeps_its_blob() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        // The kept shard's link is absolute and goes through a link to the
        // hub (a home directory that is itself a link): read lexically it
        // names nothing inside this repository's blobs.
        let alias = tmp.path().join("alias");
        unix_fs::symlink(tmp.path().join("hub"), &alias).unwrap();
        let link = root.join("snapshots/rev/shard-1.safetensors");
        let blob = names(&root.join("blobs"))
            .into_iter()
            .find(|name| name.starts_with("blob-4096-"))
            .unwrap();
        fs::remove_file(&link).unwrap();
        unix_fs::symlink(alias.join("models--o--n/blobs").join(&blob), &link).unwrap();

        let done = prune(&pruning(
            &root,
            "rev",
            &["config.json", "shard-1.safetensors"],
        ))
        .unwrap();

        assert_eq!(done.blobs_removed, 1, "only the shard that was let go");
        assert!(root.join("blobs").join(&blob).exists());
        assert_eq!(fs::read(&link).unwrap(), PACK[1].1);
    }

    #[test]
    fn a_revision_that_cannot_be_read_refuses_the_prune_with_nothing_removed() {
        use std::os::unix::fs::PermissionsExt;

        // SAFETY: geteuid never fails.
        if unsafe { libc::geteuid() } == 0 {
            return; // root reads a mode-000 directory; the case cannot be made
        }
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        add_revision(&root, "older", &[PACK[2]]);
        let older = root.join("snapshots/older");
        fs::set_permissions(&older, fs::Permissions::from_mode(0o000)).unwrap();

        let refused = prune(&pruning(&root, "rev", &["config.json"]));
        fs::set_permissions(&older, fs::Permissions::from_mode(0o755)).unwrap();

        let error = refused.expect_err("an unread revision protects nothing");
        assert!(
            error.message.contains("nothing was removed"),
            "{}",
            error.message
        );
        assert_eq!(names(&root.join("blobs")).len(), 3, "no blob went");
        assert_eq!(
            names(&root.join("snapshots/rev")),
            ["config.json", "shard-1.safetensors", "shard-2.safetensors"]
        );
        assert_eq!(
            fs::read(older.join("shard-2.safetensors")).unwrap(),
            PACK[2].1
        );
    }

    #[test]
    fn a_blob_another_revision_still_links_stays() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        // The older revision has the same second shard, and a file of its own.
        add_revision(&root, "older", &[PACK[2], ("old-only.bin", &[9u8; 100])]);

        let done = prune(&pruning(&root, "rev", &["config.json"])).unwrap();

        assert_eq!(done.files_removed, 2);
        assert_eq!(done.blobs_removed, 1, "only the shard nothing else links");
        assert_eq!(done.freed_bytes, 4096);
        let older = root.join("snapshots/older");
        assert_eq!(names(&older), ["old-only.bin", "shard-2.safetensors"]);
        assert_eq!(
            fs::read(older.join("shard-2.safetensors")).unwrap(),
            PACK[2].1
        );
        assert_eq!(fs::read(older.join("old-only.bin")).unwrap(), [9u8; 100]);
    }

    #[test]
    fn pruning_twice_changes_nothing_the_second_time() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        let request = pruning(&root, "rev", &["config.json"]);
        prune(&request).unwrap();
        let marker = marker_path(&root);
        let written = fs::metadata(&marker).unwrap().modified().unwrap();
        let before = (
            names(&root.join("snapshots/rev")),
            names(&root.join("blobs")),
        );

        let again = prune(&request).unwrap();

        assert_eq!(again.files_removed, 0);
        assert_eq!(again.blobs_removed, 0);
        assert_eq!(again.freed_bytes, 0);
        assert_eq!(again.files_kept, 1);
        assert_eq!(
            (
                names(&root.join("snapshots/rev")),
                names(&root.join("blobs"))
            ),
            before
        );
        assert_eq!(fs::metadata(&marker).unwrap().modified().unwrap(), written);
    }

    #[test]
    fn a_kept_path_that_is_not_there_refuses_with_nothing_changed() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);

        let error = prune(&pruning(&root, "rev", &["config.json", "tokenizer.json"])).unwrap_err();

        assert!(
            error.message.contains("tokenizer.json"),
            "{}",
            error.message
        );
        assert_eq!(names(&root.join("snapshots/rev")).len(), 3);
        assert_eq!(names(&root.join("blobs")).len(), 3);
        assert_eq!(marker_of(&root), "", "no marker was written either");
    }

    #[test]
    fn a_kept_path_whose_blob_is_gone_refuses_with_nothing_changed() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        let blob = fs::canonicalize(root.join("snapshots/rev/config.json")).unwrap();
        fs::remove_file(blob).unwrap();

        let error = prune(&pruning(&root, "rev", &["config.json"])).unwrap_err();

        assert!(error.message.contains("leads nowhere"), "{}", error.message);
        assert_eq!(names(&root.join("snapshots/rev")).len(), 3);
        assert_eq!(marker_of(&root), "");
    }

    #[test]
    fn an_empty_keep_list_refuses_with_nothing_changed() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);

        let error = prune(&pruning(&root, "rev", &[])).unwrap_err();

        assert!(error.message.contains("keep_paths is empty"));
        assert_eq!(names(&root.join("snapshots/rev")).len(), 3);
        assert_eq!(names(&root.join("blobs")).len(), 3);
        assert_eq!(marker_of(&root), "");
    }

    #[test]
    fn what_cannot_be_a_pruning_is_refused_before_anything_is_touched() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        let good = pruning(&root, "rev", &["config.json"]);
        let refused = |request: PruneSnapshot| {
            assert!(prune(&request).is_err());
            assert_eq!(names(&root.join("snapshots/rev")).len(), 3);
            assert_eq!(marker_of(&root), "");
        };
        // No revision, a revision that is a path, one that is not there.
        for revision in ["", "..", "a/b", "gone"] {
            refused(PruneSnapshot {
                revision: revision.into(),
                ..good.clone()
            });
        }
        // A kept path that climbs, is absolute or is empty.
        for keep in ["../older/x", "/etc/passwd", "", "a/../config.json"] {
            refused(PruneSnapshot {
                keep_paths: vec![keep.into()],
                ..good.clone()
            });
        }
        // No marker, a marker too large to be read back.
        refused(PruneSnapshot {
            marker_json: "  ".into(),
            ..good.clone()
        });
        refused(PruneSnapshot {
            marker_json: "x".repeat(MARKER_LIMIT as usize + 1),
            ..good.clone()
        });
        // Not a models--* entry of a hub, and one that does not exist.
        for path in ["~", "/tmp", "relative/models--o--n"] {
            refused(PruneSnapshot {
                repo_path: path.into(),
                ..good.clone()
            });
        }
        refused(PruneSnapshot {
            repo_path: tmp
                .path()
                .join("hub/models--o--gone")
                .to_string_lossy()
                .to_string(),
            ..good.clone()
        });
    }

    #[test]
    fn the_marker_is_written_before_the_first_file_goes() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        let request = pruning(&root, "rev", &["config.json"]);

        // The process dies between the marker and the first unlink.
        let cut = prune_with(&request, || Err(OpError::new("RuntimeError", "killed")));

        assert!(cut.is_err());
        assert_eq!(marker_of(&root), MARKER);
        assert_eq!(names(&root.join("snapshots/rev")).len(), 3, "nothing went");
        assert_eq!(names(&root.join("blobs")).len(), 3);

        // And the next run finishes it.
        let done = prune(&request).unwrap();
        assert_eq!(done.files_removed, 2);
        assert_eq!(done.blobs_removed, 2);
        assert_eq!(names(&root.join("snapshots/rev")), ["config.json"]);
    }

    #[test]
    fn a_run_cut_short_after_the_links_went_has_its_blobs_removed_by_the_next() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        // What a run killed between the unlink and the blob leaves behind.
        fs::remove_file(root.join("snapshots/rev/shard-2.safetensors")).unwrap();

        let done = prune(&pruning(&root, "rev", &["config.json"])).unwrap();

        assert_eq!(done.files_removed, 1);
        assert_eq!(done.blobs_removed, 2, "the orphan too");
        assert_eq!(done.freed_bytes, 4096 + 8192);
        assert_eq!(names(&root.join("blobs")).len(), 1);
    }

    #[test]
    fn a_download_in_flight_is_not_a_blob_nothing_links() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        fs::write(root.join("blobs/abc.incomplete"), [0u8; 64]).unwrap();
        fs::write(root.join("blobs/abc.lock"), "").unwrap();

        prune(&pruning(&root, "rev", &["config.json"])).unwrap();

        assert!(root.join("blobs/abc.incomplete").exists());
        assert!(root.join("blobs/abc.lock").exists());
    }

    #[test]
    fn files_in_folders_are_pruned_and_an_emptied_folder_goes() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(
            tmp.path(),
            "models--o--n",
            "rev",
            &[
                ("config.json", b"{}"),
                ("vae/config.json", b"{\"v\": 1}"),
                ("unet/weights.safetensors", &[5u8; 512]),
            ],
        );

        let done = prune(&pruning(&root, "rev", &["config.json", "vae/config.json"])).unwrap();

        assert_eq!(done.files_removed, 1);
        assert_eq!(done.freed_bytes, 512);
        let snapshot = root.join("snapshots/rev");
        assert!(!snapshot.join("unet").exists());
        assert_eq!(
            fs::read(snapshot.join("vae/config.json")).unwrap(),
            b"{\"v\": 1}"
        );
    }

    #[test]
    fn a_link_that_leaves_the_repository_is_unlinked_and_never_followed() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        // An entry that points at somebody else's file, and a blob that is a
        // link into a shared store.
        let precious = tmp.path().join("precious.bin");
        fs::write(&precious, [7u8; 1000]).unwrap();
        unix_fs::symlink(&precious, root.join("snapshots/rev/stray.bin")).unwrap();
        let shared = tmp.path().join("shared-blob");
        fs::write(&shared, [8u8; 2000]).unwrap();
        let blob = fs::canonicalize(root.join("snapshots/rev/shard-2.safetensors")).unwrap();
        fs::remove_file(&blob).unwrap();
        unix_fs::symlink(&shared, &blob).unwrap();

        let done = prune(&pruning(
            &root,
            "rev",
            &["config.json", "shard-1.safetensors"],
        ))
        .unwrap();

        assert_eq!(done.files_removed, 2);
        assert_eq!(done.blobs_removed, 1);
        assert_eq!(done.freed_bytes, 0, "a link gives nothing back");
        assert_eq!(fs::read(&precious).unwrap(), [7u8; 1000]);
        assert_eq!(fs::read(&shared).unwrap(), [8u8; 2000]);
        assert!(fs::symlink_metadata(&blob).is_err(), "the link itself went");
    }

    #[test]
    fn a_repository_that_is_a_link_is_pruned_where_it_really_is() {
        let tmp = tempfile::tempdir().unwrap();
        // The model was moved to another disk and linked back into the hub.
        let moved = hub_entry(&tmp.path().join("disk2"), "models--o--n", "rev", PACK);
        let moved = fs::canonicalize(moved).unwrap();
        let hub = tmp.path().join("hub");
        fs::create_dir_all(&hub).unwrap();
        let named = hub.join("models--o--n");
        unix_fs::symlink(&moved, &named).unwrap();
        let beside = moved.parent().unwrap().join("models--o--other");
        fs::create_dir_all(beside.join("blobs")).unwrap();
        fs::write(beside.join("blobs/x"), "x").unwrap();

        let done = prune(&pruning(&named, "rev", &["config.json"])).unwrap();

        assert_eq!(done.files_removed, 2);
        assert_eq!(done.blobs_removed, 2);
        assert_eq!(done.freed_bytes, 4096 + 8192, "the space is really back");
        assert_eq!(done.resolved_path, moved.to_string_lossy());
        assert!(fs::symlink_metadata(&named)
            .unwrap()
            .file_type()
            .is_symlink());
        assert_eq!(names(&moved.join("snapshots/rev")), ["config.json"]);
        assert_eq!(names(&moved.join("blobs")).len(), 1);
        assert_eq!(marker_of(&named), MARKER, "read back through the link");
        assert!(
            beside.join("blobs/x").exists(),
            "its neighbour is untouched"
        );
    }

    #[test]
    fn a_repository_link_that_leads_through_another_link_is_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let moved = hub_entry(&tmp.path().join("disk2"), "models--o--n", "rev", PACK);
        let hub = tmp.path().join("hub");
        fs::create_dir_all(&hub).unwrap();
        unix_fs::symlink(&moved, tmp.path().join("hop")).unwrap();
        unix_fs::symlink(tmp.path().join("hop"), hub.join("models--o--n")).unwrap();

        let error = prune(&pruning(&hub.join("models--o--n"), "rev", &["config.json"]));

        assert!(error.is_err());
        assert_eq!(names(&moved.join("snapshots/rev")).len(), 3);
        assert_eq!(names(&moved.join("blobs")).len(), 3);
    }

    #[test]
    fn a_snapshot_directory_that_is_a_link_is_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let root = hub_entry(tmp.path(), "models--o--n", "rev", PACK);
        unix_fs::symlink(root.join("snapshots/rev"), root.join("snapshots/alias")).unwrap();

        let error = prune(&pruning(&root, "alias", &["config.json"]));

        assert!(error.is_err());
        assert_eq!(names(&root.join("snapshots/rev")).len(), 3);
    }
}
