//! Downloading a model snapshot onto this node, from the Hub (#287).
//!
//! **The control plane is the plan.** It holds the manifest, narrows it by
//! `allow_patterns` and sends the files it wants; this module fetches exactly
//! those, one `resolve/` GET each, and decides nothing about what a snapshot
//! *means*. What it does guarantee is the part only the node can: a file lands
//! only if the bytes it streamed hash to the manifest's.
//!
//! * **Resumable.** A file in flight is `blobs/<name>.incomplete`, renamed on
//!   success. A killed download leaves it, and the next one primes its hash
//!   from those bytes and asks for the rest with `Range`. A server that
//!   answers 200 to a ranged request starts the file over.
//! * **Refuses a wrong hash.** sha256 (the Hub's LFS/Xet digest) or the VCS
//!   blob sha1 (small files), computed while streaming. A mismatch deletes the
//!   `.incomplete` and fails the file; nothing is renamed and no link is made.
//! * **Cancellable.** The flag is read before each file and between chunks. A
//!   cancel leaves `.incomplete` where it is: it is what the next job resumes.
//! * **Confined.** A manifest path with `..`, an absolute path or an empty
//!   component is refused, a blob name is hex only, and the link a snapshot
//!   entry gets is always `../…/blobs/<name>` inside the repository directory
//!   (#296): this module never writes a symlink that resolves outside it.
//! * **The token is for the request line and nothing else.** It is sent as a
//!   bearer header to the Hub (reqwest drops it when a redirect leaves the
//!   host), is never put in a log line, a progress frame or an error, and any
//!   message that would carry it is scrubbed first.
//!
//! After the files, and only then, the layout the control plane's verifier
//! expects is completed from bytes the control plane provides: `refs/<ref>`,
//! `trees/<revision>.json` and the completion marker, so `marker_patterns`
//! keeps its meaning.

use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use sha1::Digest;
use sha1::Sha1;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use crate::proto::{DownloadSnapshot, SnapshotEntry, SnapshotProgress, SnapshotTransfer};

use super::{cache, OpError};

/// The Hub, when the request names no endpoint.
pub const DEFAULT_ENDPOINT: &str = "https://huggingface.co";

/// Most files in flight at once, whatever the request asks for.
pub(crate) const MAX_PARALLEL: usize = 8;

/// How long a connection may take to open.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(30);

/// How long a body may stay silent before the file fails (and can be resumed).
const CHUNK_TIMEOUT: Duration = Duration::from_secs(120);

/// How long the Hub may take to answer a request for a file.
const SEND_TIMEOUT: Duration = Duration::from_secs(60);

/// Progress is offered at most this often per download.
const PROGRESS_EVERY: Duration = Duration::from_millis(500);

/// Where progress goes. `None` is a caller that did not ask for it.
pub type ProgressFn = Arc<dyn Fn(SnapshotProgress) + Send + Sync>;

/// Run one `DownloadSnapshot`.
pub async fn run(
    request: DownloadSnapshot,
    cancel: Arc<AtomicBool>,
    progress: Option<ProgressFn>,
    identity: Option<super::serve::Identity>,
) -> Result<SnapshotTransfer, OpError> {
    let token = request.token.clone();
    let result = run_inner(request, cancel, progress, identity).await;
    // Whatever failed, the message is scrubbed on the way out: a library error
    // that echoed a header would otherwise carry the token to the control plane.
    result.map_err(|error| OpError {
        kind: error.kind,
        message: scrub(&error.message, &token),
    })
}

async fn run_inner(
    request: DownloadSnapshot,
    cancel: Arc<AtomicBool>,
    progress: Option<ProgressFn>,
    identity: Option<super::serve::Identity>,
) -> Result<SnapshotTransfer, OpError> {
    let plan = Plan::from_request(&request)?;
    if cancel.load(Ordering::SeqCst) {
        return Err(cancelled());
    }
    // One pull of one revision to one node at a time: two would share the
    // staging directory and tread on each other's `.incomplete` files.
    let _staging_lock = match plan.publish_to {
        Some(_) => Some(StagingLock::take(&plan.repo)?),
        None => None,
    };
    let staged = plan.publish_to.is_some().then(|| plan.repo.clone());
    let outcome = transfer(plan, request, cancel, progress, identity).await;
    settle(&outcome, staged.as_deref());
    outcome
}

/// What a failed pull leaves behind. A failure no later attempt can cure
/// discards the staged copy; one a retry may cure (a dropped listener, a
/// cancel, a transient I/O error) keeps what landed so the retry resumes. A
/// failed *swap* keeps it too: the staging then holds the only whole copy.
fn settle<T>(outcome: &Result<T, OpError>, staging: Option<&Path>) {
    if let (Err(error), Some(staging)) = (outcome, staging) {
        if is_final(&error.kind) {
            remove_staging(staging);
        }
    }
}

/// Error kinds a second attempt cannot cure: the staged copy is discarded.
/// Only a failure that names its cause is final; a generic `OSError` (EIO,
/// ENOENT, EINTR) is not.
fn is_final(kind: &str) -> bool {
    matches!(
        kind,
        "HashMismatch"
            | "DiskFull"
            | "PermissionError"
            | "ReadOnlyFilesystem"
            | "StagedCheckFailed"
    )
}

/// Serialises changes to the staging tree's directory structure: creating a
/// revision's directories, clearing old-layout entries, and removing a per-repo
/// directory that has just become empty, which would otherwise race another
/// revision's `create_dir_all` under it.
fn structure_lock() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    LOCK.lock().unwrap_or_else(|e| e.into_inner())
}

/// Remove a staging directory and its per-repo parent when that is now empty.
fn remove_staging(staging: &Path) {
    let _structure = structure_lock();
    let _ = std::fs::remove_dir_all(staging);
    if let Some(parent) = staging.parent() {
        let _ = std::fs::remove_dir(parent);
    }
}

/// Entries an earlier layout left directly under the per-repo staging
/// directory (the staging used to be that directory itself, not a revision's
/// directory in it): nothing resumes from them, so they are removed.
fn clear_old_layout(staging: &Path) {
    let Some(per_repo) = staging.parent() else {
        return;
    };
    for name in RESERVED_NAMES {
        let _ = std::fs::remove_dir_all(per_repo.join(name));
    }
}

/// Names of the repository layout, which a revision may never take: they are
/// what an old staging directory held directly under the per-repo one.
const RESERVED_NAMES: [&str; 5] = ["blobs", "snapshots", "refs", "trees", ".spark-pulse"];

/// The staging directories being written by this process.
fn staging_in_use() -> &'static std::sync::Mutex<std::collections::HashSet<PathBuf>> {
    static HELD: std::sync::OnceLock<std::sync::Mutex<std::collections::HashSet<PathBuf>>> =
        std::sync::OnceLock::new();
    HELD.get_or_init(Default::default)
}

/// Held for as long as a pull writes into its staging directory.
struct StagingLock(PathBuf);

impl StagingLock {
    fn take(staging: &Path) -> Result<Self, OpError> {
        let mut held = staging_in_use().lock().unwrap_or_else(|e| e.into_inner());
        if !held.insert(staging.to_path_buf()) {
            return Err(OpError::new(
                "RuntimeError",
                "another pull of this revision to this node is already running",
            ));
        }
        Ok(Self(staging.to_path_buf()))
    }
}

impl Drop for StagingLock {
    fn drop(&mut self) {
        staging_in_use()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&self.0);
    }
}

async fn transfer(
    plan: Plan,
    request: DownloadSnapshot,
    cancel: Arc<AtomicBool>,
    progress: Option<ProgressFn>,
    identity: Option<super::serve::Identity>,
) -> Result<SnapshotTransfer, OpError> {
    {
        let _structure = structure_lock();
        if plan.publish_to.is_some() {
            clear_old_layout(&plan.repo);
        }
        for sub in ["blobs", "snapshots", "refs", "trees"] {
            make_dir(&plan.repo.join(sub))?;
        }
        make_dir(&plan.snapshot)?;
    }

    // From the Hub, or from one peer's listener (#313). Either way the plan,
    // the hashes and the layout are the same; only where the bytes come from
    // and whom the connection is trusted to be differ.
    let (client, peer) = match &request.peer {
        Some(source) => {
            let identity = identity.ok_or_else(|| {
                OpError::new(
                    "RuntimeError",
                    "this node has no identity to dial a peer with",
                )
            })?;
            let dialled = super::peer::connect(source, &identity, CONNECT_TIMEOUT).await?;
            (dialled.client.clone(), Some(dialled))
        }
        None => (
            super::outbound::download_client(CONNECT_TIMEOUT)
                .ok_or_else(|| OpError::new("RuntimeError", "could not build an HTTP client"))?,
            None,
        ),
    };
    let address_used = peer
        .as_ref()
        .map(|p| p.address_used.clone())
        .unwrap_or_default();

    let shared = Arc::new(Shared {
        client,
        token: request.token.clone(),
        peer,
        cancel,
        // Unique bytes: a blob two paths share is fetched, and counted, once.
        total_bytes: plan.groups.iter().map(|g| plan.entries[g[0]].size).sum(),
        total_files: plan.entries.len() as u32,
        bytes_done: AtomicU64::new(0),
        files_done: AtomicUsize::new(0),
        last_report: std::sync::Mutex::new(Instant::now() - PROGRESS_EVERY),
        progress,
    });

    let parallel = (request.parallel_files as usize).clamp(1, MAX_PARALLEL);
    let plan = Arc::new(plan);
    let mut queue = (0..plan.groups.len()).collect::<Vec<_>>().into_iter();
    let mut running = tokio::task::JoinSet::new();
    let mut failed: Option<(String, OpError)> = None;
    loop {
        while running.len() < parallel {
            let Some(index) = queue.next() else { break };
            let (shared, plan) = (Arc::clone(&shared), Arc::clone(&plan));
            running.spawn(async move { fetch_file(&shared, &plan, &plan.groups[index]).await });
        }
        let Some(joined) = running.join_next().await else {
            break;
        };
        match joined {
            Ok(Ok(())) => {}
            Ok(Err(failure)) => {
                // The first failure ends the job; files already in flight are
                // dropped and leave their `.incomplete` behind.
                failed = Some(failure);
                break;
            }
            Err(error) => {
                failed = Some((
                    String::new(),
                    OpError::new("RuntimeError", format!("a download task failed: {error}")),
                ));
                break;
            }
        }
    }
    running.shutdown().await;
    if let Some((path, error)) = failed {
        let message = if path.is_empty() {
            error.message
        } else {
            format!("{path}: {}", error.message)
        };
        return Err(OpError {
            kind: error.kind,
            message,
        });
    }
    if shared.cancel.load(Ordering::SeqCst) {
        return Err(cancelled());
    }

    // The layout the verifier reads, completed from what the control plane
    // sent, and only now: a ref or a marker for a snapshot that is not there
    // would be a claim nothing backs.
    finish_layout(&plan, &request)?;
    // Every file hashed to the manifest's and the layout is complete: swap the
    // staged copy in. A failure before this leaves the old copy untouched.
    //
    // The control plane's `ListSnapshot` verdict cannot run against a staging
    // directory (it reads a repository by its published path), so *this* is the
    // gate: each file was hashed to the manifest as it landed (a reused blob is
    // re-hashed), and here the staged snapshot is checked once more to hold
    // every listed file at its size. The control plane's verdict after the swap
    // is the confirmation, not the gate.
    let (repo_path, snapshot_path) = match &plan.publish_to {
        Some(published) => {
            check_staged(&plan)?;
            // A rename that fails is `SwapFailed` (the staging then holds the
            // new copy and is kept); any other failure keeps its own kind, so a
            // full disk stays final.
            publish(&plan.repo, published, &plan.revision)?;
            (
                published.clone(),
                published.join("snapshots").join(&plan.revision),
            )
        }
        None => (plan.repo.clone(), plan.snapshot.clone()),
    };
    shared.report(true, "");

    Ok(SnapshotTransfer {
        files_done: shared.files_done.load(Ordering::SeqCst) as u32,
        bytes_done: shared.bytes_done.load(Ordering::SeqCst),
        repo_path: repo_path.to_string_lossy().to_string(),
        snapshot_path: snapshot_path.to_string_lossy().to_string(),
        failed_paths: Vec::new(),
        address_used,
    })
}

/// `<hub>/.spark-pulse-staging/<repo name>/<revision>`: beside the repository, on
/// the same filesystem, so the swap is a rename. Stable, so a failed pull
/// resumes, and keyed by revision so two revisions never share one.
fn staging_of(repo: &Path, revision: &str) -> Result<PathBuf, OpError> {
    let (Some(hub), Some(name)) = (repo.parent(), repo.file_name()) else {
        return Err(value_error("repo_path has no hub directory to stage in"));
    };
    Ok(hub.join(".spark-pulse-staging").join(name).join(revision))
}

/// Merge a staged pull into the published repository.
///
/// Only what this pull fetched is touched: its blobs are moved in beside the
/// ones already there, its revision's snapshot directory replaces that one
/// revision's (the old one is kept until the new one is whole and swapped), and
/// its manifest, refs and marker are written. Other revisions' snapshots and
/// blobs, and files outside a filter, stay where they are. A reader sees the
/// previous snapshot of this revision or the new one, never half of each.
fn publish(staging: &Path, published: &Path, revision: &str) -> Result<(), OpError> {
    for sub in ["blobs", "snapshots", "refs", "trees"] {
        make_dir(&published.join(sub))?;
    }
    // Blobs first: the snapshot's links must never point at a blob not there.
    move_tree(&staging.join("blobs"), &published.join("blobs"))?;

    let fresh = staging.join("snapshots").join(revision);
    let current = published.join("snapshots").join(revision);
    let aside = published
        .join("snapshots")
        .join(format!("{revision}.sp-replaced"));
    let _ = std::fs::remove_dir_all(&aside);
    let had_previous = std::fs::symlink_metadata(&current).is_ok();
    if had_previous {
        std::fs::rename(&current, &aside).map_err(|e| swap_failed(&current, published, &e))?;
    }
    if let Err(error) = std::fs::rename(&fresh, &current) {
        let mut failure = swap_failed(&current, published, &error);
        if had_previous {
            if let Err(rollback) = std::fs::rename(&aside, &current) {
                failure.message = format!(
                    "{}; putting the previous copy back failed too ({rollback}); it is at {}",
                    failure.message,
                    aside.display()
                );
            }
            if std::fs::symlink_metadata(&current).is_err() {
                failure.message.push_str(&format!(
                    "; {} has no published snapshot now",
                    current.display()
                ));
            }
        }
        return Err(failure);
    }
    let _ = std::fs::remove_dir_all(&aside);

    // The swap is done: the staging no longer holds anything a retry needs, so
    // whatever fails from here on removes it.
    let finished = finish_publish(staging, published);
    remove_staging(staging);
    finished
}

/// The `SwapFailed` of a rename, with the io error's own words.
fn swap_failed(path: &Path, published: &Path, error: &std::io::Error) -> OpError {
    OpError::new("SwapFailed", io_error(path, published, error).message)
}

/// What follows the swap: the manifest, the refs and the marker.
fn finish_publish(staging: &Path, published: &Path) -> Result<(), OpError> {
    move_tree(&staging.join("trees"), &published.join("trees"))?;
    move_tree(&staging.join("refs"), &published.join("refs"))?;

    let marker = published.join(".spark-pulse").join("replica.json");
    let staged_marker = staging.join(".spark-pulse").join("replica.json");
    if staged_marker.is_file() {
        if let Some(parent) = marker.parent() {
            make_dir(parent)?;
        }
        std::fs::rename(&staged_marker, &marker).map_err(|e| io_error(&marker, published, &e))?;
    } else {
        // An unfiltered pull: a filter an earlier one recorded no longer holds.
        match std::fs::remove_file(&marker) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(io_error(&marker, published, &error)),
        }
    }
    Ok(())
}

/// The staged snapshot holds every listed file, at its listed size.
fn check_staged(plan: &Plan) -> Result<(), OpError> {
    for entry in &plan.entries {
        let path = plan.snapshot.join(&entry.path);
        match std::fs::metadata(&path) {
            Ok(meta) if meta.is_file() && meta.len() == entry.size => {}
            Ok(_) => {
                return Err(OpError::new(
                    "StagedCheckFailed",
                    format!(
                        "{}: the staged file is not {} bytes",
                        entry.path, entry.size
                    ),
                ))
            }
            Err(error) => {
                return Err(OpError::new(
                    "StagedCheckFailed",
                    format!("{}: the staged file is not readable: {error}", entry.path),
                ))
            }
        }
    }
    Ok(())
}

/// Move every file under `from` to the same place under `to`, replacing a file
/// of the same name; leftovers of an interrupted fetch stay behind.
fn move_tree(from: &Path, to: &Path) -> Result<(), OpError> {
    let Ok(entries) = std::fs::read_dir(from) else {
        return Ok(());
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let source = entry.path();
        let target = to.join(&name);
        let kind = entry.file_type().map_err(|e| io_error(&source, from, &e))?;
        if kind.is_dir() {
            make_dir(&target)?;
            move_tree(&source, &target)?;
        } else if !name.to_string_lossy().ends_with(".incomplete") {
            std::fs::rename(&source, &target).map_err(|e| io_error(&target, to, &e))?;
        }
    }
    Ok(())
}

/// Reuse a blob the published copy already holds, by hard link, when it is the
/// right size, nothing is to be distrusted *and it hashes to the manifest's*:
/// the published copy is not taken on trust, because a pull that reuses a
/// corrupt blob would publish it again under a verified-looking name.
async fn seed_from_published(plan: &Plan, entry: &Entry, blob: &Path) -> Result<(), OpError> {
    let Some(published) = &plan.publish_to else {
        return Ok(());
    };
    if plan.force || tokio::fs::metadata(blob).await.is_ok() {
        return Ok(());
    }
    let old = published.join("blobs").join(&entry.blob);
    if let Ok(meta) = tokio::fs::metadata(&old).await {
        if meta.is_file()
            && meta.len() == entry.size
            && tokio::fs::hard_link(&old, blob).await.is_ok()
        {
            // A link that does not hash is removed (only the staged name) and
            // the file is fetched.
            rehash_matches(blob, entry).await?;
        }
    }
    Ok(())
}

/// Whether a blob that is there hashes to the manifest's; one that does not is
/// removed so the file is fetched again.
async fn rehash_matches(blob: &Path, entry: &Entry) -> Result<bool, OpError> {
    let mut hasher = Hasher::new(&entry.check, entry.size);
    let read = resume_point(blob, entry.size, &mut hasher).await?;
    if read == entry.size && hasher.finish() == entry.expected() {
        return Ok(true);
    }
    let _ = tokio::fs::remove_file(blob).await;
    Ok(false)
}

fn cancelled() -> OpError {
    OpError::new("DownloadCancelled", "the download was cancelled")
}

/// Replace every occurrence of the token in a message.
pub fn scrub(message: &str, token: &str) -> String {
    let token = token.trim();
    if token.len() < 4 {
        return message.to_string();
    }
    message.replace(token, "[REDACTED]")
}

// ── The plan ─────────────────────────────────────────────────────────────────

/// What a request means once its paths are expanded and checked.
struct Plan {
    /// Where the bytes are written. For a pull from a peer this is a staging
    /// directory beside the hub, not the published repository.
    repo: PathBuf,
    /// The published repository a staged copy is swapped into once it is
    /// whole; `None` for a Hub download, which writes in place.
    publish_to: Option<PathBuf>,
    force: bool,
    snapshot: PathBuf,
    model_id: String,
    revision: String,
    endpoint: String,
    entries: Vec<Entry>,
    /// Entry indices that share one blob, the first being the one fetched: a
    /// blob is downloaded once and every path that names it is linked.
    groups: Vec<Vec<usize>>,
}

struct Entry {
    path: String,
    size: u64,
    /// The blob's file name: the sha256, else the VCS sha1.
    blob: String,
    /// How the bytes are checked, and what they must come to.
    check: Check,
}

#[derive(Clone, Debug)]
enum Check {
    Sha256(String),
    GitSha1(String),
}

impl Plan {
    fn from_request(request: &DownloadSnapshot) -> Result<Self, OpError> {
        let model_id = request.model_id.trim().to_string();
        if model_id.is_empty() || model_id.split('/').any(|part| !safe_component(part)) {
            return Err(value_error("model_id is required and must be org/name"));
        }
        let revision = request.revision.trim().to_string();
        // A pull's revision becomes a directory name in the staging tree, so
        // it gets the strict charset; a Hub download writes in place and keeps
        // the rule it always had (a revision with `+` or `@` still works).
        let revision_ok = if request.peer.is_some() {
            safe_revision(&revision)
        } else {
            safe_component(&revision)
        };
        if !revision_ok {
            return Err(value_error(
                "revision must name a commit (letters, digits, '-', '_', '.')",
            ));
        }
        if request.files.is_empty() {
            return Err(value_error("there are no files to download"));
        }
        let repo = cache::expand(&request.repo_path, cache::home_dir().as_deref())
            .map_err(|message| value_error(&message))?;
        if !repo.is_absolute() {
            return Err(value_error("repo_path must be absolute or start with ~/"));
        }
        // What this writes under, and may replace, is held to what delete and
        // serve hold theirs to: a `models--*` entry directly inside a hub.
        let repo = super::snapshots::confine(&repo, &request.repo_path)?;
        // Staging and the swap would work on the link, not the disk it leads
        // to; a download into a linked model is refused rather than half done.
        if std::fs::symlink_metadata(&repo).is_ok_and(|m| m.file_type().is_symlink()) {
            return Err(value_error(&format!(
                "{} is a link to another directory: downloads into a linked model \
                are not supported; remove the link or download elsewhere",
                repo.display()
            )));
        }
        let mut entries = Vec::with_capacity(request.files.len());
        for file in &request.files {
            entries.push(Entry::from_proto(file)?);
        }
        let endpoint = match request.endpoint.trim() {
            "" => DEFAULT_ENDPOINT.to_string(),
            other => other.trim_end_matches('/').to_string(),
        };
        // A pull is staged: the previous verified copy stays where it is,
        // readable, until every file has landed and hashed, and one swap then
        // puts the new one in its place (the rsync route does the same).
        let (repo, publish_to) = if request.peer.is_some() {
            (staging_of(&repo, &revision)?, Some(repo))
        } else {
            (repo, None)
        };
        let snapshot = repo.join("snapshots").join(&revision);
        let mut groups: Vec<Vec<usize>> = Vec::new();
        let mut by_blob: std::collections::HashMap<String, usize> =
            std::collections::HashMap::new();
        for (index, entry) in entries.iter().enumerate() {
            match by_blob.get(&entry.blob) {
                Some(&group) => {
                    let first = &entries[groups[group][0]];
                    if first.size != entry.size {
                        return Err(value_error(&format!(
                            "{} and {} name one blob with two sizes",
                            first.path, entry.path
                        )));
                    }
                    groups[group].push(index);
                }
                None => {
                    by_blob.insert(entry.blob.clone(), groups.len());
                    groups.push(vec![index]);
                }
            }
        }
        Ok(Self {
            repo,
            publish_to,
            force: request.force,
            snapshot,
            model_id,
            revision,
            endpoint,
            entries,
            groups,
        })
    }

    fn url(&self, entry: &Entry) -> String {
        let mut url = format!("{}/", self.endpoint);
        let segments = self
            .model_id
            .split('/')
            .chain(["resolve", self.revision.as_str()])
            .chain(entry.path.split('/'))
            .map(encode_segment)
            .collect::<Vec<_>>();
        url.push_str(&segments.join("/"));
        url
    }

    /// A file on a peer's listener: `/v1/read/<snapshot-relative path>`.
    fn peer_url(&self, base: &str, entry: &Entry) -> String {
        let path = entry
            .path
            .split('/')
            .map(encode_segment)
            .collect::<Vec<_>>()
            .join("/");
        format!("{base}/v1/read/{path}")
    }

    fn blob(&self, entry: &Entry) -> PathBuf {
        self.repo.join("blobs").join(&entry.blob)
    }

    fn incomplete(&self, entry: &Entry) -> PathBuf {
        self.repo
            .join("blobs")
            .join(format!("{}.incomplete", entry.blob))
    }
}

impl Entry {
    fn from_proto(file: &SnapshotEntry) -> Result<Self, OpError> {
        let path = file.path.trim().to_string();
        if path.is_empty() || path.split('/').any(|part| !safe_component(part)) {
            return Err(value_error(&format!(
                "{path:?} is not a path inside the repository"
            )));
        }
        let sha256 = file.sha256.trim().to_lowercase();
        let git = file.git_sha1.trim().to_lowercase();
        let (blob, check) = if !sha256.is_empty() {
            (sha256.clone(), Check::Sha256(sha256))
        } else if !git.is_empty() {
            (git.clone(), Check::GitSha1(git))
        } else {
            return Err(value_error(&format!(
                "{path} carries no hash, so nothing could vouch for its bytes"
            )));
        };
        if blob.len() > 64 || !blob.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(value_error(&format!(
                "the hash of {path} is not a hex digest"
            )));
        }
        Ok(Self {
            path,
            size: file.size_bytes,
            blob,
            check,
        })
    }
}

/// One path component that stays where it is put: not empty, not `.` or `..`,
/// no separator, no NUL.
fn safe_component(part: &str) -> bool {
    !part.is_empty() && part != "." && part != ".." && !part.contains(['/', '\\', '\0'])
}

/// A revision becomes a directory name: letters, digits, `-`, `_` and `.`
/// only, not starting with a dot, and not one of the layout's own names.
fn safe_revision(revision: &str) -> bool {
    safe_component(revision)
        && !revision.starts_with('.')
        && revision
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        && !RESERVED_NAMES.contains(&revision)
}

fn value_error(message: &str) -> OpError {
    OpError::new("ValueError", message)
}

/// Percent-encode one URL path segment (everything but RFC 3986 unreserved).
fn encode_segment(segment: &str) -> String {
    let mut out = String::with_capacity(segment.len());
    for byte in segment.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_' | b'~') {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

// ── One file ─────────────────────────────────────────────────────────────────

struct Shared {
    client: reqwest::Client,
    token: String,
    /// Set when the bytes come from another node rather than the Hub.
    peer: Option<super::peer::Peer>,
    cancel: Arc<AtomicBool>,
    total_bytes: u64,
    total_files: u32,
    bytes_done: AtomicU64,
    files_done: AtomicUsize,
    last_report: std::sync::Mutex<Instant>,
    progress: Option<ProgressFn>,
}

impl Shared {
    /// Who is being asked, for the words of an error.
    fn origin(&self) -> &'static str {
        if self.peer.is_some() {
            "the source node"
        } else {
            "the Hub"
        }
    }

    /// What a transfer that stops short is called. From a peer it is
    /// `TransferInterrupted`, which the control plane resumes when the serve
    /// had run its whole lifetime; from the Hub it is an ordinary failure.
    fn interrupted_kind(&self) -> &'static str {
        if self.peer.is_some() {
            "TransferInterrupted"
        } else {
            "RuntimeError"
        }
    }

    fn report(&self, force: bool, current: &str) {
        let Some(sink) = &self.progress else {
            return;
        };
        {
            let mut last = self.last_report.lock().unwrap_or_else(|e| e.into_inner());
            if !force && last.elapsed() < PROGRESS_EVERY {
                return;
            }
            *last = Instant::now();
        }
        sink(SnapshotProgress {
            current_file: current.to_string(),
            files_done: self.files_done.load(Ordering::SeqCst) as u32,
            files_total: self.total_files,
            // Never more than the plan's own size: a resume counts what was
            // already there, and a server that said more is an error elsewhere.
            bytes_done: self
                .bytes_done
                .load(Ordering::SeqCst)
                .min(self.total_bytes.max(1)),
            bytes_total: self.total_bytes,
        });
    }
}

type FileResult = Result<(), (String, OpError)>;

async fn fetch_file(shared: &Shared, plan: &Plan, group: &[usize]) -> FileResult {
    let entry = &plan.entries[group[0]];
    fetch(shared, plan, group)
        .await
        .map_err(|error| (entry.path.clone(), error))
}

/// Link every path of a group to its blob, counting each as a file done.
fn link_group(shared: &Shared, plan: &Plan, group: &[usize]) -> Result<(), OpError> {
    for &index in group {
        link(plan, &plan.entries[index])?;
        shared.files_done.fetch_add(1, Ordering::SeqCst);
    }
    Ok(())
}

async fn fetch(shared: &Shared, plan: &Plan, group: &[usize]) -> Result<(), OpError> {
    let entry = &plan.entries[group[0]];
    if shared.cancel.load(Ordering::SeqCst) {
        return Err(cancelled());
    }
    let blob = plan.blob(entry);
    seed_from_published(plan, entry, &blob).await?;
    match tokio::fs::metadata(&blob).await {
        // A blob under its hash's name that is the right size already passed
        // this check when it landed, unless the caller said to trust nothing.
        Ok(meta) if meta.is_file() && meta.len() == entry.size && !plan.force => {
            shared.bytes_done.fetch_add(entry.size, Ordering::SeqCst);
            link_group(shared, plan, group)?;
            shared.report(true, &entry.path);
            return Ok(());
        }
        Ok(meta)
            if meta.is_file()
                && meta.len() == entry.size
                && rehash_matches(&blob, entry).await? =>
        {
            shared.bytes_done.fetch_add(entry.size, Ordering::SeqCst);
            link_group(shared, plan, group)?;
            shared.report(true, &entry.path);
            return Ok(());
        }
        Ok(_) => {
            let _ = tokio::fs::remove_file(&blob).await;
        }
        Err(_) => {}
    }

    let incomplete = plan.incomplete(entry);
    let mut hasher = Hasher::new(&entry.check, entry.size);
    let mut have = resume_point(&incomplete, entry.size, &mut hasher).await?;

    if have < entry.size || entry.size == 0 {
        have = download_into(shared, plan, entry, &incomplete, &mut hasher, have).await?;
    } else {
        // The leftover is the whole file: what it holds counts as done.
        shared.bytes_done.fetch_add(have, Ordering::SeqCst);
    }
    if have != entry.size {
        // A clean EOF short of the size: from a peer, a listener that closed.
        return Err(OpError::new(
            shared.interrupted_kind(),
            format!("got {have} bytes, the manifest says {}", entry.size),
        ));
    }

    let got = std::mem::replace(&mut hasher, Hasher::new(&entry.check, entry.size)).finish();
    if got != entry.expected() {
        // Not renamed, not linked, and not kept: these bytes are not the
        // manifest's, so resuming them would only resume the wrong file.
        let _ = tokio::fs::remove_file(&incomplete).await;
        return Err(OpError::new(
            "HashMismatch",
            format!(
                "the bytes hash to {got}, the manifest says {}; the file was refused",
                entry.expected()
            ),
        ));
    }
    tokio::fs::rename(&incomplete, &blob)
        .await
        .map_err(|e| io_error(&blob, &plan.repo, &e))?;
    link_group(shared, plan, group)?;
    shared.report(true, &entry.path);
    Ok(())
}

impl Entry {
    fn expected(&self) -> &str {
        match &self.check {
            Check::Sha256(hex) | Check::GitSha1(hex) => hex,
        }
    }
}

/// How much of `incomplete` is usable, with `hasher` primed from it.
///
/// A leftover longer than the file is not a prefix of it: it is removed.
async fn resume_point(incomplete: &Path, size: u64, hasher: &mut Hasher) -> Result<u64, OpError> {
    let Ok(meta) = tokio::fs::metadata(incomplete).await else {
        return Ok(0);
    };
    if !meta.is_file() || meta.len() > size {
        let _ = tokio::fs::remove_file(incomplete).await;
        return Ok(0);
    }
    let mut file = tokio::fs::File::open(incomplete)
        .await
        .map_err(|e| io_error(incomplete, incomplete, &e))?;
    let mut buffer = vec![0_u8; 1 << 20];
    let mut read = 0_u64;
    loop {
        let n = match file.read(&mut buffer).await {
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(io_error(incomplete, incomplete, &e)),
        };
        if n == 0 {
            break;
        }
        hasher.update(&buffer[..n]);
        read += n as u64;
    }
    Ok(read)
}

/// Fetch the rest of one file into `incomplete`, from `have` bytes in.
async fn download_into(
    shared: &Shared,
    plan: &Plan,
    entry: &Entry,
    incomplete: &Path,
    hasher: &mut Hasher,
    have: u64,
) -> Result<u64, OpError> {
    let mut request = match &shared.peer {
        Some(peer) => shared
            .client
            .get(plan.peer_url(&peer.base, entry))
            .header("X-Snapshot-Ticket", &peer.ticket),
        None => {
            let request = shared.client.get(plan.url(entry));
            if shared.token.is_empty() {
                request
            } else {
                request.bearer_auth(&shared.token)
            }
        }
    };
    if have > 0 {
        request = request.header("Range", format!("bytes={have}-"));
    }
    let mut response = send_cancellable(&shared.cancel, request)
        .await?
        .map_err(|error| {
            // From a peer, a refused or reset connection is a listener that
            // has gone: the same thing as one cut mid-stream.
            OpError::new(
                shared.interrupted_kind(),
                format!("requesting the file: {}", describe(&error)),
            )
        })?;
    let status = response.status();
    let mut have = have;
    match status.as_u16() {
        206 => {}
        200 => {
            if have > 0 {
                // The server ignored the range: start the file over.
                *hasher = Hasher::new(&entry.check, entry.size);
                have = 0;
                let _ = tokio::fs::remove_file(incomplete).await;
            }
        }
        _ if shared.peer.is_some() => {
            let why = response
                .headers()
                .get("x-refusal")
                .and_then(|v| v.to_str().ok())
                .unwrap_or("");
            // The listener's own time limit is the one refusal a fresh serve
            // cures; the control plane keys its retry on this kind.
            let kind = if why == super::serve::ticket::EXPIRED_REASON {
                "TicketExpired"
            } else {
                "RuntimeError"
            };
            return Err(OpError::new(
                kind,
                format!(
                    "the source node answered HTTP {}{}{why}",
                    status.as_u16(),
                    if why.is_empty() { "" } else { ": " },
                ),
            ));
        }
        401 | 403 => {
            return Err(OpError::new(
                "RuntimeError",
                format!(
                    "the Hub refused the request (HTTP {}): the repository is gated or \
                     the token is missing or has no access",
                    status.as_u16()
                ),
            ))
        }
        404 => {
            return Err(OpError::new(
                "RuntimeError",
                "the Hub has no such file at this revision (HTTP 404)",
            ))
        }
        other => {
            return Err(OpError::new(
                "RuntimeError",
                format!("the Hub answered HTTP {other}"),
            ))
        }
    }

    let mut file = tokio::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(incomplete)
        .await
        .map_err(|e| io_error(incomplete, &plan.repo, &e))?;
    shared.bytes_done.fetch_add(have, Ordering::SeqCst);

    loop {
        if shared.cancel.load(Ordering::SeqCst) {
            let _ = file.flush().await;
            return Err(cancelled());
        }
        // Woken by a cancel as well as by a chunk: a source that has gone
        // quiet must not hold a cancelled job for the whole chunk timeout.
        let next = match super::waiting::until(
            &shared.cancel,
            Some(CHUNK_TIMEOUT),
            response.chunk(),
        )
        .await
        {
            super::waiting::Waited::Done(next) => next,
            super::waiting::Waited::Cancelled => {
                let _ = file.flush().await;
                return Err(cancelled());
            }
            super::waiting::Waited::TimedOut => {
                return Err(OpError::new(
                    shared.interrupted_kind(),
                    format!("{} stopped sending (timed out)", shared.origin()),
                ))
            }
        };
        let next = next.map_err(|error| {
            OpError::new(
                shared.interrupted_kind(),
                format!("reading the file: {}", describe(&error)),
            )
        })?;
        let Some(chunk) = next else { break };
        if have + chunk.len() as u64 > entry.size {
            return Err(OpError::new(
                "RuntimeError",
                format!(
                    "{} sent more than the {} bytes the manifest lists",
                    shared.origin(),
                    entry.size
                ),
            ));
        }
        hasher.update(&chunk);
        file.write_all(&chunk)
            .await
            .map_err(|e| io_error(incomplete, &plan.repo, &e))?;
        have += chunk.len() as u64;
        shared
            .bytes_done
            .fetch_add(chunk.len() as u64, Ordering::SeqCst);
        shared.report(false, &entry.path);
    }
    file.flush()
        .await
        .map_err(|e| io_error(incomplete, &plan.repo, &e))?;
    file.sync_all()
        .await
        .map_err(|e| io_error(incomplete, &plan.repo, &e))?;
    Ok(have)
}

/// Send a request, giving up after [`SEND_TIMEOUT`] and the moment the job is
/// cancelled: a Hub that accepts the connection and says nothing must not hold
/// a cancel hostage until the connect and read timeouts run out.
async fn send_cancellable(
    cancel: &AtomicBool,
    request: reqwest::RequestBuilder,
) -> Result<Result<reqwest::Response, reqwest::Error>, OpError> {
    let send = request.send();
    tokio::pin!(send);
    let deadline = tokio::time::sleep(SEND_TIMEOUT);
    tokio::pin!(deadline);
    loop {
        tokio::select! {
            result = &mut send => return Ok(result),
            _ = &mut deadline => {
                return Err(OpError::new(
                    "RuntimeError",
                    "the Hub did not answer in time (timed out)",
                ))
            }
            _ = tokio::time::sleep(Duration::from_millis(100)) => {
                if cancel.load(Ordering::SeqCst) {
                    return Err(cancelled());
                }
            }
        }
    }
}

/// A reqwest error without the chain's URL query or any header.
fn describe(error: &reqwest::Error) -> String {
    let mut message = error.to_string();
    let mut source = std::error::Error::source(error);
    while let Some(inner) = source {
        message.push_str(": ");
        message.push_str(&inner.to_string());
        source = inner.source();
    }
    message
}

/// A filesystem failure, with the remedy when the cache is not ours.
///
/// A hub cache an engine container wrote as root is what `EACCES` means here,
/// and "permission denied" alone sends an operator looking for a bug.
fn io_error(path: &Path, repo: &Path, error: &std::io::Error) -> OpError {
    let message = format!("{}: {error}", path.display());
    if error.kind() == std::io::ErrorKind::PermissionDenied {
        let hub = repo.parent().unwrap_or(repo);
        return OpError::new(
            "PermissionError",
            format!(
                "{message} — the Hugging Face cache at {} is not writable by the user \
                 running the agent, which is what an engine container that ran as root \
                 leaves behind; run: sudo chown -R $USER '{}'",
                hub.display(),
                hub.display()
            ),
        );
    }
    // Only a failure that names its cause is final: no retry makes room
    // (ENOSPC, EDQUOT) or makes a read-only filesystem writable (EROFS).
    // Anything else (EIO, ENOENT, EINTR) may be transient and stays a
    // generic `OSError`, which keeps the staging.
    match error.raw_os_error() {
        Some(28 | 122) => OpError::new("DiskFull", format!("{message} — the disk is full")),
        Some(30) => OpError::new(
            "ReadOnlyFilesystem",
            format!("{message} — the filesystem is read-only"),
        ),
        _ => OpError::new("OSError", message),
    }
}

fn make_dir(path: &Path) -> Result<(), OpError> {
    std::fs::create_dir_all(path).map_err(|e| io_error(path, path, &e))
}

// ── The snapshot's links and the layout around them ──────────────────────────

/// `snapshots/<revision>/<path>` -> `../…/blobs/<name>`, relative, inside the repo.
fn link(plan: &Plan, entry: &Entry) -> Result<(), OpError> {
    let at = plan.snapshot.join(&entry.path);
    let depth = entry.path.split('/').count();
    let target = format!("{}blobs/{}", "../".repeat(depth + 1), entry.blob);
    if let Some(parent) = at.parent() {
        make_dir(parent)?;
    }
    match std::fs::symlink_metadata(&at) {
        Ok(meta) if meta.is_dir() => {
            return Err(OpError::new(
                "OSError",
                format!("{} is a directory, not a file", at.display()),
            ))
        }
        Ok(_) => {
            std::fs::remove_file(&at).map_err(|e| io_error(&at, &plan.repo, &e))?;
        }
        Err(_) => {}
    }
    std::os::unix::fs::symlink(&target, &at).map_err(|e| io_error(&at, &plan.repo, &e))?;
    // Belt and braces for #296: the link just made must resolve to a blob of
    // this repository, whatever the manifest said.
    debug_assert!(resolves_inside(&at, &plan.repo.join("blobs")));
    Ok(())
}

/// Whether `link` resolves to somewhere under `root`: by the filesystem when
/// the blob is there, and by the path it names when it is not yet.
pub fn resolves_inside(link: &Path, root: &Path) -> bool {
    if let (Ok(resolved), Ok(root)) = (std::fs::canonicalize(link), std::fs::canonicalize(root)) {
        return resolved.starts_with(root);
    }
    let Ok(target) = std::fs::read_link(link) else {
        return false;
    };
    if target.is_absolute() {
        return false;
    }
    let mut at = link.parent().map(Path::to_path_buf).unwrap_or_default();
    for component in target.components() {
        match component {
            Component::ParentDir => {
                at.pop();
            }
            Component::Normal(part) => at.push(part),
            Component::CurDir => {}
            _ => return false,
        }
    }
    at.starts_with(root)
}

fn finish_layout(plan: &Plan, request: &DownloadSnapshot) -> Result<(), OpError> {
    let reference = request.r#ref.trim();
    if !reference.is_empty() {
        if reference.split('/').any(|part| !safe_component(part)) {
            return Err(value_error("ref is not a name inside refs/"));
        }
        write_atomic(
            &plan.repo.join("refs").join(reference),
            &plan.revision,
            &plan.repo,
        )?;
    }
    if !request.trees_json.trim().is_empty() {
        write_atomic(
            &plan
                .repo
                .join("trees")
                .join(format!("{}.json", plan.revision)),
            &request.trees_json,
            &plan.repo,
        )?;
    }
    let marker = plan.repo.join(".spark-pulse").join("replica.json");
    if !request.marker_json.trim().is_empty() {
        write_atomic(&marker, &request.marker_json, &plan.repo)?;
    } else {
        // A full download has no filter. A marker an earlier filtered one left
        // would keep telling the verifier to expect only a subset, so it goes.
        match std::fs::remove_file(&marker) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(io_error(&marker, &plan.repo, &error)),
        }
    }
    Ok(())
}

/// Write beside the target and rename over it: a reader sees the old file or
/// the new one, never half of either.
fn write_atomic(path: &Path, content: &str, repo: &Path) -> Result<(), OpError> {
    let parent = path.parent().unwrap_or(repo);
    make_dir(parent)?;
    let tmp = parent.join(format!(
        ".{}.tmp",
        path.file_name().and_then(|n| n.to_str()).unwrap_or("write")
    ));
    std::fs::write(&tmp, content).map_err(|e| io_error(&tmp, repo, &e))?;
    std::fs::rename(&tmp, path).map_err(|e| io_error(path, repo, &e))
}

// ── Hashing ──────────────────────────────────────────────────────────────────

pub(crate) fn hex_lower(bytes: &[u8]) -> String {
    use std::fmt::Write;
    bytes
        .iter()
        .fold(String::with_capacity(bytes.len() * 2), |mut out, b| {
            let _ = write!(out, "{b:02x}");
            out
        })
}

enum Hasher {
    Sha256(ring::digest::Context),
    Git(Sha1),
}

impl Hasher {
    /// `size` matters for the VCS blob hash, which is over `blob <size>\0` + bytes.
    fn new(check: &Check, size: u64) -> Self {
        match check {
            Check::Sha256(_) => Self::Sha256(ring::digest::Context::new(&ring::digest::SHA256)),
            Check::GitSha1(_) => {
                let mut sha1 = Sha1::new();
                sha1.update(format!("blob {size}\0").as_bytes());
                Self::Git(sha1)
            }
        }
    }

    fn update(&mut self, bytes: &[u8]) {
        match self {
            Self::Sha256(h) => h.update(bytes),
            Self::Git(h) => h.update(bytes),
        }
    }

    fn finish(self) -> String {
        match self {
            Self::Sha256(h) => hex_lower(h.finish().as_ref()),
            Self::Git(h) => format!("{:x}", h.finalize()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::sync::Mutex;

    use http_body_util::Full;
    use hyper::body::Bytes;
    use hyper::service::service_fn;
    use hyper_util::rt::TokioIo;

    /// What a request to the test Hub looked like.
    #[derive(Clone, Debug, Default)]
    struct Seen {
        path: String,
        range: Option<String>,
        authorization: Option<String>,
    }

    struct Hub {
        base: String,
        seen: Arc<Mutex<Vec<Seen>>>,
    }

    /// A Hub that serves `files` (path -> bytes) under `/org/name/resolve/<rev>/`,
    /// honouring `Range`, optionally flipping one byte of what it sends.
    async fn hub(files: HashMap<String, Vec<u8>>, corrupt: bool, honour_range: bool) -> Hub {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let log = Arc::clone(&seen);
        let files = Arc::new(files);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let files = Arc::clone(&files);
                let log = Arc::clone(&log);
                tokio::spawn(async move {
                    let service = service_fn(move |req: hyper::Request<hyper::body::Incoming>| {
                        let files = Arc::clone(&files);
                        let log = Arc::clone(&log);
                        async move {
                            let path = req.uri().path().to_string();
                            let range = req
                                .headers()
                                .get("range")
                                .and_then(|v| v.to_str().ok())
                                .map(str::to_string);
                            log.lock().unwrap().push(Seen {
                                path: path.clone(),
                                range: range.clone(),
                                authorization: req
                                    .headers()
                                    .get("authorization")
                                    .and_then(|v| v.to_str().ok())
                                    .map(str::to_string),
                            });
                            let name = path
                                .split("/resolve/")
                                .nth(1)
                                .and_then(|r| r.split_once('/'));
                            let Some(body) = name.and_then(|(_, file)| files.get(file)) else {
                                return Ok::<_, std::convert::Infallible>(
                                    hyper::Response::builder()
                                        .status(404)
                                        .body(Full::new(Bytes::new()))
                                        .unwrap(),
                                );
                            };
                            let mut body = body.clone();
                            let mut status = 200;
                            if let (Some(range), true) = (range, honour_range) {
                                if let Some(start) = range
                                    .strip_prefix("bytes=")
                                    .and_then(|r| r.strip_suffix('-'))
                                    .and_then(|n| n.parse::<usize>().ok())
                                {
                                    body = body[start.min(body.len())..].to_vec();
                                    status = 206;
                                }
                            }
                            if corrupt && !body.is_empty() {
                                body[0] ^= 0xff;
                            }
                            Ok(hyper::Response::builder()
                                .status(status)
                                .body(Full::new(Bytes::from(body)))
                                .unwrap())
                        }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(stream), service)
                        .await;
                });
            }
        });
        Hub { base, seen }
    }

    fn sha256_hex(bytes: &[u8]) -> String {
        hex_lower(ring::digest::digest(&ring::digest::SHA256, bytes).as_ref())
    }

    fn git_hex(bytes: &[u8]) -> String {
        let mut h = Sha1::new();
        h.update(format!("blob {}\0", bytes.len()).as_bytes());
        h.update(bytes);
        format!("{:x}", h.finalize())
    }

    fn big() -> Vec<u8> {
        (0..300_000_u32).map(|i| (i % 251) as u8).collect()
    }

    const REV: &str = "0123456789abcdef0123456789abcdef01234567";

    fn request(hub: &Hub, repo: &Path, files: &[(&str, &[u8], bool)]) -> DownloadSnapshot {
        DownloadSnapshot {
            repo_path: repo.to_string_lossy().to_string(),
            model_id: "org/name".into(),
            revision: REV.into(),
            r#ref: "main".into(),
            endpoint: hub.base.clone(),
            token: String::new(),
            files: files
                .iter()
                .map(|(path, bytes, lfs)| SnapshotEntry {
                    path: path.to_string(),
                    size_bytes: bytes.len() as u64,
                    sha256: if *lfs {
                        sha256_hex(bytes)
                    } else {
                        String::new()
                    },
                    git_sha1: if *lfs { String::new() } else { git_hex(bytes) },
                })
                .collect(),
            trees_json: "{\"format_version\":1,\"files\":{}}".into(),
            marker_json: "{\"allow_patterns\":[\"*.json\"]}".into(),
            parallel_files: 2,
            want_progress: false,
            peer: None,
            force: false,
        }
    }

    fn files(entries: &[(&str, &[u8])]) -> HashMap<String, Vec<u8>> {
        entries
            .iter()
            .map(|(p, b)| (p.to_string(), b.to_vec()))
            .collect()
    }

    fn not_cancelled() -> Arc<AtomicBool> {
        Arc::new(AtomicBool::new(false))
    }

    #[tokio::test]
    async fn a_download_lands_the_layout_the_verifier_reads() {
        let weights = big();
        let config = b"{\"a\":1}".to_vec();
        let hub = hub(
            files(&[
                ("model.safetensors", &weights),
                ("sub/config.json", &config),
            ]),
            false,
            true,
        )
        .await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--org--name");
        let req = request(
            &hub,
            &repo,
            &[
                ("model.safetensors", &weights, true),
                ("sub/config.json", &config, false),
            ],
        );
        let done = run(req, not_cancelled(), None, None).await.unwrap();
        assert_eq!(done.files_done, 2);
        assert_eq!(done.bytes_done, (weights.len() + config.len()) as u64);

        let snapshot = repo.join("snapshots").join(REV);
        assert_eq!(
            std::fs::read(snapshot.join("model.safetensors")).unwrap(),
            weights
        );
        assert_eq!(
            std::fs::read(snapshot.join("sub/config.json")).unwrap(),
            config
        );
        // Relative links, into this repository's own blobs.
        let link = std::fs::read_link(snapshot.join("sub/config.json")).unwrap();
        assert!(link.starts_with("../../../blobs/"), "{link:?}");
        for entry in ["model.safetensors", "sub/config.json"] {
            assert!(resolves_inside(&snapshot.join(entry), &repo.join("blobs")));
        }
        assert_eq!(
            std::fs::read_to_string(repo.join("refs/main")).unwrap(),
            REV
        );
        assert!(repo.join("trees").join(format!("{REV}.json")).is_file());
        assert!(repo.join(".spark-pulse/replica.json").is_file());
        assert!(!repo.join("blobs").read_dir().unwrap().any(|e| e
            .unwrap()
            .file_name()
            .to_string_lossy()
            .ends_with(".incomplete")));
    }

    #[tokio::test]
    async fn only_the_listed_files_are_requested() {
        let a = b"aaaa".to_vec();
        let b = b"bbbb".to_vec();
        let hub = hub(files(&[("a.json", &a), ("b.bin", &b)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let req = request(
            &hub,
            &dir.path().join("hub/models--t--r"),
            &[("a.json", &a, false)],
        );
        run(req, not_cancelled(), None, None).await.unwrap();
        let seen = hub.seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert!(seen[0].path.ends_with("/a.json"));
    }

    #[tokio::test]
    async fn a_killed_download_resumes_from_its_incomplete() {
        let weights = big();
        let hub = hub(files(&[("w.bin", &weights)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--t--r");
        let req = request(&hub, &repo, &[("w.bin", &weights, true)]);
        // What a kill -9 left behind.
        std::fs::create_dir_all(repo.join("blobs")).unwrap();
        let blob = sha256_hex(&weights);
        std::fs::write(
            repo.join("blobs").join(format!("{blob}.incomplete")),
            &weights[..100_000],
        )
        .unwrap();

        run(req, not_cancelled(), None, None).await.unwrap();

        let seen = hub.seen.lock().unwrap();
        assert_eq!(seen[0].range.as_deref(), Some("bytes=100000-"));
        let landed = std::fs::read(repo.join("snapshots").join(REV).join("w.bin")).unwrap();
        assert_eq!(landed, weights);
    }

    #[tokio::test]
    async fn a_server_that_ignores_range_starts_the_file_over() {
        let weights = big();
        let hub = hub(files(&[("w.bin", &weights)]), false, false).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--t--r");
        let req = request(&hub, &repo, &[("w.bin", &weights, true)]);
        std::fs::create_dir_all(repo.join("blobs")).unwrap();
        std::fs::write(
            repo.join("blobs")
                .join(format!("{}.incomplete", sha256_hex(&weights))),
            &weights[..1000],
        )
        .unwrap();
        run(req, not_cancelled(), None, None).await.unwrap();
        let landed = std::fs::read(repo.join("snapshots").join(REV).join("w.bin")).unwrap();
        assert_eq!(landed, weights);
    }

    #[tokio::test]
    async fn a_file_whose_hash_differs_is_refused_and_never_lands() {
        let weights = big();
        let hub = hub(files(&[("w.bin", &weights)]), true, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--t--r");
        let req = request(&hub, &repo, &[("w.bin", &weights, true)]);
        let error = run(req, not_cancelled(), None, None).await.unwrap_err();
        assert_eq!(error.kind, "HashMismatch");
        assert!(error.message.contains("w.bin"), "{}", error.message);
        let blob = sha256_hex(&weights);
        assert!(!repo.join("blobs").join(&blob).exists());
        assert!(!repo
            .join("blobs")
            .join(format!("{blob}.incomplete"))
            .exists());
        assert!(std::fs::symlink_metadata(repo.join("snapshots").join(REV).join("w.bin")).is_err());
        // And no claim was made about a snapshot that is not there.
        assert!(!repo.join("refs/main").exists());
        assert!(!repo.join(".spark-pulse").exists());
    }

    #[tokio::test]
    async fn a_git_hashed_file_is_checked_too() {
        let config = b"{\"hidden\":true}".to_vec();
        let hub = hub(files(&[("config.json", &config)]), true, true).await;
        let dir = tempfile::tempdir().unwrap();
        let req = request(
            &hub,
            &dir.path().join("hub/models--t--r"),
            &[("config.json", &config, false)],
        );
        let error = run(req, not_cancelled(), None, None).await.unwrap_err();
        assert_eq!(error.kind, "HashMismatch");
    }

    #[tokio::test]
    async fn a_cancel_stops_before_the_next_file_and_keeps_what_landed() {
        let a = b"first file".to_vec();
        let b = b"second file".to_vec();
        let hub = hub(files(&[("a.json", &a), ("b.json", &b)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--t--r");
        let mut req = request(&hub, &repo, &[("a.json", &a, false), ("b.json", &b, false)]);
        req.parallel_files = 1;
        let cancel = not_cancelled();
        // Cancel as soon as the first file has been reported done.
        let flag = Arc::clone(&cancel);
        let progress: ProgressFn = Arc::new(move |p| {
            if p.files_done >= 1 {
                flag.store(true, Ordering::SeqCst);
            }
        });
        let error = run(req, cancel, Some(progress), None).await.unwrap_err();
        assert_eq!(error.kind, "DownloadCancelled");
        assert!(repo.join("snapshots").join(REV).join("a.json").exists());
        assert!(
            std::fs::symlink_metadata(repo.join("snapshots").join(REV).join("b.json")).is_err()
        );
        assert_eq!(hub.seen.lock().unwrap().len(), 1);
        assert!(
            !repo.join("refs/main").exists(),
            "a cancelled job records no ref"
        );
    }

    #[tokio::test]
    async fn the_token_is_sent_to_the_hub_and_appears_nowhere_else() {
        let a = b"private".to_vec();
        let hub = hub(files(&[("a.json", &a)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let mut req = request(
            &hub,
            &dir.path().join("hub/models--t--r"),
            &[("a.json", &a, false)],
        );
        req.token = "hf_supersecrettoken123".into();
        let frames = Arc::new(Mutex::new(Vec::<String>::new()));
        let sink = Arc::clone(&frames);
        let progress: ProgressFn = Arc::new(move |p| sink.lock().unwrap().push(format!("{p:?}")));
        let done = run(req.clone(), not_cancelled(), Some(progress), None)
            .await
            .unwrap();

        assert_eq!(
            hub.seen.lock().unwrap()[0].authorization.as_deref(),
            Some("Bearer hf_supersecrettoken123")
        );
        assert!(!format!("{done:?}").contains("supersecret"));
        assert!(frames
            .lock()
            .unwrap()
            .iter()
            .all(|f| !f.contains("supersecret")));

        // A failure that would echo it is scrubbed.
        assert_eq!(
            scrub(
                "Bearer hf_supersecrettoken123 refused",
                "hf_supersecrettoken123"
            ),
            "Bearer [REDACTED] refused"
        );
        req.endpoint = "http://127.0.0.1:1/hf_supersecrettoken123".into();
        req.repo_path = dir
            .path()
            .join("hub/models--t--elsewhere")
            .to_string_lossy()
            .to_string();
        let error = run(req, not_cancelled(), None, None).await.unwrap_err();
        assert!(!error.message.contains("supersecret"), "{}", error.message);
    }

    /// The Hub answers `resolve/` with a 302 to a CDN host. The bearer token is
    /// for the Hub: a redirect to another origin (here, another port) must not
    /// carry it, because the client's redirect policy strips `Authorization`
    /// whenever host, port or scheme change.
    #[tokio::test]
    async fn the_token_does_not_follow_a_redirect_to_another_origin() {
        let a = b"gated".to_vec();
        let (corrupt, honour_range) = (false, true);
        let cdn = hub(files(&[("a.json", &a)]), corrupt, honour_range).await;

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let front = format!("http://{}", listener.local_addr().unwrap());
        let front_seen = Arc::new(Mutex::new(Vec::<Option<String>>::new()));
        let (log, target) = (Arc::clone(&front_seen), cdn.base.clone());
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let (log, target) = (Arc::clone(&log), target.clone());
                tokio::spawn(async move {
                    let service = service_fn(move |req: hyper::Request<hyper::body::Incoming>| {
                        let (log, target) = (Arc::clone(&log), target.clone());
                        async move {
                            log.lock().unwrap().push(
                                req.headers()
                                    .get("authorization")
                                    .and_then(|v| v.to_str().ok())
                                    .map(str::to_string),
                            );
                            Ok::<_, std::convert::Infallible>(
                                hyper::Response::builder()
                                    .status(302)
                                    .header("location", format!("{target}{}", req.uri().path()))
                                    .body(Full::new(Bytes::new()))
                                    .unwrap(),
                            )
                        }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(stream), service)
                        .await;
                });
            }
        });

        let dir = tempfile::tempdir().unwrap();
        let mut req = request(
            &cdn,
            &dir.path().join("hub/models--t--r"),
            &[("a.json", &a, false)],
        );
        req.endpoint = front;
        req.token = "hf_supersecrettoken123".into();
        run(req, not_cancelled(), None, None).await.unwrap();

        // One small file is one `GET` at the front: no HEAD, no range retry.
        // Every request to the front carries the token.
        let front_seen = front_seen.lock().unwrap();
        assert_eq!(front_seen.len(), 1);
        assert!(front_seen
            .iter()
            .all(|auth| auth.as_deref() == Some("Bearer hf_supersecrettoken123")));
        let cdn_seen = cdn.seen.lock().unwrap();
        assert!(!cdn_seen.is_empty());
        assert!(cdn_seen.iter().all(|s| s.authorization.is_none()));
    }

    #[test]
    fn a_pull_is_confined_to_a_models_entry_of_a_hub() {
        let dir = tempfile::tempdir().unwrap();
        let base = |path: &Path| DownloadSnapshot {
            repo_path: path.to_string_lossy().to_string(),
            model_id: "org/name".into(),
            revision: REV.into(),
            files: vec![SnapshotEntry {
                path: "a".into(),
                size_bytes: 1,
                sha256: String::new(),
                git_sha1: "0".repeat(40),
            }],
            ..Default::default()
        };
        for bad in [
            dir.path().join("elsewhere"),
            dir.path().join("models--o--n"),
            dir.path().join("hub/other"),
            dir.path().join("hub/models--o--n/../models--x--y"),
        ] {
            let error = Plan::from_request(&base(&bad)).err().expect("refused");
            assert_eq!(error.kind, "ValueError", "{bad:?}");
        }
        Plan::from_request(&base(&dir.path().join("hub/models--o--n"))).unwrap();
        // A link in the hub is a model on another disk: not downloaded into.
        let moved = dir.path().join("disk2/models--o--m");
        std::fs::create_dir_all(&moved).unwrap();
        std::fs::create_dir_all(dir.path().join("hub")).unwrap();
        std::os::unix::fs::symlink(&moved, dir.path().join("hub/models--o--m")).unwrap();
        let error = Plan::from_request(&base(&dir.path().join("hub/models--o--m")))
            .err()
            .expect("refused");
        assert!(error.message.contains("is a link"), "{}", error.message);
    }

    #[tokio::test]
    async fn a_path_that_would_leave_the_repository_is_refused() {
        let a = b"x".to_vec();
        let hub = hub(files(&[("a", &a)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        for bad in ["../escape", "/abs", "a/../../b", "a//b", ""] {
            let mut req = request(
                &hub,
                &dir.path().join("hub/models--t--r"),
                &[("a", &a, false)],
            );
            req.files[0].path = bad.into();
            let error = run(req, not_cancelled(), None, None).await.unwrap_err();
            assert_eq!(error.kind, "ValueError", "{bad}");
        }
        // A hash that is not hex cannot name a blob outside blobs/.
        let mut req = request(
            &hub,
            &dir.path().join("hub/models--t--r"),
            &[("a", &a, true)],
        );
        req.files[0].sha256 = "../../etc/passwd".into();
        assert_eq!(
            run(req, not_cancelled(), None, None)
                .await
                .unwrap_err()
                .kind,
            "ValueError"
        );
        assert!(hub.seen.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_blob_already_there_is_not_fetched_again() {
        let a = b"cached bytes".to_vec();
        let hub = hub(files(&[("a.json", &a)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--t--r");
        let req = request(&hub, &repo, &[("a.json", &a, false)]);
        run(req.clone(), not_cancelled(), None, None).await.unwrap();
        run(req, not_cancelled(), None, None).await.unwrap();
        assert_eq!(hub.seen.lock().unwrap().len(), 1);
    }

    #[tokio::test]
    async fn a_gated_repository_is_named_as_such() {
        let hub = hub(HashMap::new(), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let a = b"x".to_vec();
        let req = request(
            &hub,
            &dir.path().join("hub/models--t--r"),
            &[("a.json", &a, false)],
        );
        let error = run(req, not_cancelled(), None, None).await.unwrap_err();
        assert!(error.message.contains("404"), "{}", error.message);
    }

    #[test]
    fn urls_encode_each_segment() {
        let plan = Plan {
            publish_to: None,
            force: false,
            repo: PathBuf::from("/r"),
            snapshot: PathBuf::from("/r/s"),
            model_id: "org/name".into(),
            revision: "abc".into(),
            endpoint: "https://hub".into(),
            entries: Vec::new(),
            groups: Vec::new(),
        };
        let entry = Entry {
            path: "dir/a b+c.gguf".into(),
            size: 1,
            blob: "ab".into(),
            check: Check::Sha256("ab".into()),
        };
        assert_eq!(
            plan.url(&entry),
            "https://hub/org/name/resolve/abc/dir/a%20b%2Bc.gguf"
        );
    }

    #[tokio::test]
    async fn two_paths_naming_one_blob_download_it_once_and_both_link() {
        let same = big();
        let hub = hub(
            files(&[("a/one.bin", &same), ("b/two.bin", &same)]),
            false,
            true,
        )
        .await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--org--name");
        let mut req = request(
            &hub,
            &repo,
            &[("a/one.bin", &same, true), ("b/two.bin", &same, true)],
        );
        req.parallel_files = 2;
        let done = run(req, not_cancelled(), None, None).await.unwrap();
        assert_eq!(hub.seen.lock().unwrap().len(), 1, "one GET for one blob");
        assert_eq!(done.files_done, 2);
        assert_eq!(done.bytes_done, same.len() as u64);
        for path in ["a/one.bin", "b/two.bin"] {
            let at = repo.join("snapshots").join(REV).join(path);
            assert_eq!(std::fs::read(&at).unwrap(), same);
            assert!(resolves_inside(&at, &repo.join("blobs")));
        }
    }

    #[tokio::test]
    async fn two_empty_files_are_one_blob_with_two_links() {
        let hub = hub(files(&[("a.txt", b""), ("b.txt", b"")]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--org--name");
        let mut req = request(&hub, &repo, &[("a.txt", b"", false), ("b.txt", b"", false)]);
        req.parallel_files = 2;
        let done = run(req, not_cancelled(), None, None).await.unwrap();
        assert_eq!(done.files_done, 2);
        for path in ["a.txt", "b.txt"] {
            let at = repo.join("snapshots").join(REV).join(path);
            assert_eq!(std::fs::read(&at).unwrap(), b"");
        }
        assert!(hub.seen.lock().unwrap().len() <= 1);
    }

    #[tokio::test]
    async fn one_blob_with_two_sizes_is_refused() {
        let hub = hub(HashMap::new(), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let mut req = request(
            &hub,
            &dir.path().join("hub/models--t--r"),
            &[("a", b"xx", true)],
        );
        let mut other = req.files[0].clone();
        other.path = "b".into();
        other.size_bytes = 3;
        req.files.push(other);
        let error = run(req, not_cancelled(), None, None).await.unwrap_err();
        assert!(error.message.contains("two sizes"), "{}", error.message);
    }

    #[tokio::test]
    async fn a_full_download_removes_the_marker_a_filtered_one_left() {
        let a = b"{\"a\":1}".to_vec();
        let hub = hub(files(&[("a.json", &a)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--org--name");
        let mut req = request(&hub, &repo, &[("a.json", &a, false)]);
        run(req.clone(), not_cancelled(), None, None).await.unwrap();
        let marker = repo.join(".spark-pulse/replica.json");
        assert!(marker.is_file(), "the filtered download wrote its filter");
        req.marker_json = String::new();
        run(req, not_cancelled(), None, None).await.unwrap();
        assert!(!marker.exists(), "an unfiltered download has no filter");
    }

    #[tokio::test]
    async fn a_leftover_that_is_the_whole_file_counts_as_done() {
        let weights = big();
        let hub = hub(files(&[("m.bin", &weights)]), false, true).await;
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("hub/models--org--name");
        let req = request(&hub, &repo, &[("m.bin", &weights, true)]);
        std::fs::create_dir_all(repo.join("blobs")).unwrap();
        std::fs::write(
            repo.join("blobs")
                .join(format!("{}.incomplete", sha256_hex(&weights))),
            &weights,
        )
        .unwrap();
        let done = run(req, not_cancelled(), None, None).await.unwrap();
        assert_eq!(done.bytes_done, weights.len() as u64);
        assert!(hub.seen.lock().unwrap().is_empty());
    }

    #[test]
    fn a_failed_swap_puts_the_previous_snapshot_back() {
        let dir = tempfile::tempdir().unwrap();
        let (staging, published) = (
            dir.path().join("stage"),
            dir.path().join("hub/models--t--repo"),
        );
        std::fs::create_dir_all(published.join("snapshots").join(REV)).unwrap();
        std::fs::write(published.join("snapshots").join(REV).join("old"), b"old").unwrap();
        // The staged snapshot is missing, so the second rename fails.
        std::fs::create_dir_all(staging.join("snapshots")).unwrap();
        let error = publish(&staging, &published, REV).unwrap_err();
        assert!(
            !error.message.contains("has no published snapshot"),
            "{}",
            error.message
        );
        assert_eq!(
            std::fs::read(published.join("snapshots").join(REV).join("old")).unwrap(),
            b"old"
        );
        assert!(!published
            .join("snapshots")
            .join(format!("{REV}.sp-replaced"))
            .exists());
    }

    #[test]
    fn staging_is_keyed_by_revision_and_locked_per_pull() {
        let repo = Path::new("/hub/models--o--n");
        let a = staging_of(repo, "aaa").unwrap();
        assert_ne!(a, staging_of(repo, "bbb").unwrap());
        assert!(a.ends_with(".spark-pulse-staging/models--o--n/aaa"));
        let held = StagingLock::take(&a).unwrap();
        assert!(StagingLock::take(&a).is_err());
        drop(held);
        assert!(StagingLock::take(&a).is_ok());
    }

    #[test]
    fn a_staged_snapshot_missing_a_file_is_not_published() {
        let dir = tempfile::tempdir().unwrap();
        let request = DownloadSnapshot {
            repo_path: dir
                .path()
                .join("hub/models--org--name")
                .to_string_lossy()
                .into(),
            model_id: "org/name".into(),
            revision: REV.into(),
            files: vec![SnapshotEntry {
                path: "a.json".into(),
                size_bytes: 3,
                git_sha1: git_hex(b"abc"),
                ..Default::default()
            }],
            peer: Some(Default::default()),
            ..Default::default()
        };
        let plan = Plan::from_request(&request).unwrap();
        std::fs::create_dir_all(&plan.snapshot).unwrap();
        assert_eq!(check_staged(&plan).unwrap_err().kind, "StagedCheckFailed");
        std::fs::write(plan.snapshot.join("a.json"), b"abc").unwrap();
        check_staged(&plan).unwrap();
        std::fs::write(plan.snapshot.join("a.json"), b"abcd").unwrap();
        assert_eq!(check_staged(&plan).unwrap_err().kind, "StagedCheckFailed");
    }

    #[test]
    fn only_a_failure_that_names_its_cause_is_final() {
        let repo = Path::new("/hub/models--o--n");
        let kind = |code: i32| io_error(repo, repo, &std::io::Error::from_raw_os_error(code)).kind;
        assert_eq!(kind(28), "DiskFull");
        assert_eq!(kind(13), "PermissionError");
        assert_eq!(kind(30), "ReadOnlyFilesystem");
        for transient in [5, 2, 4] {
            let k = kind(transient);
            assert_eq!(k, "OSError");
            assert!(!is_final(&k), "{k}");
        }
        for k in [
            "DiskFull",
            "PermissionError",
            "ReadOnlyFilesystem",
            "HashMismatch",
        ] {
            assert!(is_final(k), "{k}");
        }
        assert!(!is_final("SwapFailed") && !is_final("TransferInterrupted"));
    }

    #[test]
    fn a_transient_failure_keeps_the_staging_and_a_final_one_removes_it() {
        let dir = tempfile::tempdir().unwrap();
        let staging = dir
            .path()
            .join(".spark-pulse-staging/models--o--n")
            .join(REV);
        std::fs::create_dir_all(staging.join("blobs")).unwrap();
        let eio = Err::<(), _>(io_error(
            &staging,
            &staging,
            &std::io::Error::from_raw_os_error(5),
        ));
        settle(&eio, Some(&staging));
        assert!(staging.join("blobs").is_dir());
        settle(
            &Err::<(), _>(OpError::new("SwapFailed", "x")),
            Some(&staging),
        );
        assert!(staging.join("blobs").is_dir());
        settle(&Err::<(), _>(OpError::new("DiskFull", "x")), Some(&staging));
        assert!(!staging.exists());
        assert!(!dir
            .path()
            .join(".spark-pulse-staging/models--o--n")
            .exists());
    }

    #[test]
    fn a_revision_is_a_safe_directory_name() {
        assert!(safe_revision(REV));
        assert!(safe_revision("v1.0-rc_2"));
        for bad in [
            "",
            ".",
            "..",
            ".hidden",
            "a/b",
            "a\\b",
            "a b",
            "blobs",
            "snapshots",
        ] {
            assert!(!safe_revision(bad), "{bad:?}");
        }
    }

    #[test]
    fn old_layout_entries_under_the_per_repo_staging_are_cleared() {
        let dir = tempfile::tempdir().unwrap();
        let per_repo = dir.path().join(".spark-pulse-staging/models--o--n");
        std::fs::create_dir_all(per_repo.join("blobs")).unwrap();
        std::fs::create_dir_all(per_repo.join("snapshots")).unwrap();
        std::fs::create_dir_all(per_repo.join(REV).join("blobs")).unwrap();
        clear_old_layout(&per_repo.join(REV));
        assert!(!per_repo.join("blobs").exists());
        assert!(!per_repo.join("snapshots").exists());
        assert!(per_repo.join(REV).join("blobs").is_dir());
    }

    #[test]
    fn a_publish_that_fails_for_want_of_a_writable_hub_keeps_its_own_kind() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let locked = dir.path().join("locked");
        std::fs::create_dir_all(&locked).unwrap();
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o555)).unwrap();
        let probe = std::fs::create_dir(locked.join("probe")).is_ok();
        let outcome = publish(
            &dir.path().join("stage"),
            &locked.join("hub/models--t--repo"),
            REV,
        );
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o755)).unwrap();
        if probe {
            return; // running as a user the mode does not bind
        }
        let error = outcome.unwrap_err();
        assert_eq!(error.kind, "PermissionError", "{}", error.message);
        assert!(is_final(&error.kind));
    }

    #[test]
    fn a_full_disk_during_publish_is_final_and_a_rename_failure_is_not() {
        let repo = Path::new("/hub/models--o--n");
        let full = io_error(repo, repo, &std::io::Error::from_raw_os_error(28));
        assert_eq!(full.kind, "DiskFull");
        assert!(is_final(&full.kind));
        let swap = swap_failed(repo, repo, &std::io::Error::from_raw_os_error(28));
        assert_eq!(swap.kind, "SwapFailed");
        assert!(!is_final(&swap.kind));
    }

    #[test]
    fn a_failure_after_the_swap_removes_the_staging() {
        let dir = tempfile::tempdir().unwrap();
        let (staging, published) = (
            dir.path().join("stage/rev"),
            dir.path().join("hub/models--t--repo"),
        );
        std::fs::create_dir_all(staging.join("snapshots").join(REV)).unwrap();
        // A file where the marker's directory must go: the marker step fails.
        std::fs::create_dir_all(staging.join(".spark-pulse")).unwrap();
        std::fs::write(staging.join(".spark-pulse/replica.json"), b"{}").unwrap();
        std::fs::create_dir_all(&published).unwrap();
        std::fs::write(published.join(".spark-pulse"), b"in the way").unwrap();
        let error = publish(&staging, &published, REV).unwrap_err();
        assert_ne!(error.kind, "SwapFailed");
        assert!(!staging.exists());
    }

    #[test]
    fn a_hub_download_keeps_the_looser_revision_rule() {
        let dir = tempfile::tempdir().unwrap();
        let mut request = DownloadSnapshot {
            repo_path: dir.path().join("hub/models--o--n").to_string_lossy().into(),
            model_id: "o/n".into(),
            revision: "refs+pr@7".into(),
            files: vec![SnapshotEntry {
                path: "a.json".into(),
                size_bytes: 3,
                git_sha1: git_hex(b"abc"),
                ..Default::default()
            }],
            ..Default::default()
        };
        assert!(Plan::from_request(&request).is_ok());
        request.peer = Some(Default::default());
        assert_eq!(
            Plan::from_request(&request).err().unwrap().kind,
            "ValueError"
        );
    }
}
