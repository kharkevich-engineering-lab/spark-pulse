//! Model snapshots on this node's disk.
//!
//! Deliberately only two operations, and neither of them decides anything:
//! list what is there, and delete it. Whether a listing *means* the model is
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

use crate::proto::{ListSnapshot, RemoveSnapshot, SnapshotFile, SnapshotListing, SnapshotRemoval};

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
        });
    };

    if !dir.is_dir() {
        return Ok(SnapshotListing {
            revision,
            present: false,
            files: Vec::new(),
            bytes_present: 0,
            marker_json: String::new(),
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
    })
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
}
