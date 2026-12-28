//! An engine that is an archive rather than an image (#525): fetched, checked
//! and unpacked once per digest, for the runs of [`super::native`].
//!
//! **The digest is the identity.** An artifact lives at
//! `engines/<name>/<sha256>/`, so two versions sit side by side and one that is
//! there was checked when it landed. The archive is read only after all of it
//! hashed to the digest the control plane sent, and it is unpacked outside the
//! engines directory and moved in whole: what is in there can be run.
//!
//! Nothing is signed or stripped here. A file this agent writes carries no
//! quarantine attribute, and Apple's linker signs every arm64 binary ad hoc.

use std::collections::BTreeSet;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tokio::io::AsyncWriteExt;

use super::download::{resolves_inside, ProgressFn};
use super::{DockerResult, OpError};
use crate::proto::{ArtifactRef, FetchArtifact, SnapshotProgress};

const CONNECT_TIMEOUT: Duration = Duration::from_secs(30);
/// How long the server may stay silent, before the answer and inside it.
const SILENCE: Duration = Duration::from_secs(120);
const PROGRESS_EVERY: Duration = Duration::from_millis(500);

/// The archives being fetched: two fetches of one would share its files, so the
/// second waits and finds what the first brought.
static FETCHING: Mutex<BTreeSet<PathBuf>> = Mutex::new(BTreeSet::new());

/// Where this user's engines are.
#[derive(Clone)]
pub struct Store {
    engines: PathBuf,
    /// Beside the engines, not in them: nothing half-made can be run.
    downloads: PathBuf,
    /// Only a test serves an artifact over plain http.
    plain_http: bool,
}

impl Store {
    pub fn of_this_user() -> DockerResult<Self> {
        std::env::var_os("HOME")
            .map(PathBuf::from)
            .filter(|home| home.is_absolute())
            .map(|home| Self::at(&home))
            .ok_or_else(|| failed("this agent has no HOME to keep engines in"))
    }

    fn at(home: &Path) -> Self {
        let caches = home.join("Library/Caches/spark-pulse");
        Self {
            engines: caches.join("engines"),
            downloads: caches.join("downloads"),
            plain_http: false,
        }
    }
}

/// One artifact, its names checked.
struct Wanted {
    directory: PathBuf,
    sha256: String,
    entry: PathBuf,
}

impl Wanted {
    fn new(store: &Store, name: &str, sha256: &str, entry: &str) -> DockerResult<Self> {
        let plain = |c: char| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.');
        if name.is_empty() || name.starts_with('.') || !name.chars().all(plain) {
            return Err(refused(format!("{name:?} is not an engine's name")));
        }
        let hex = |c: char| c.is_ascii_digit() || ('a'..='f').contains(&c);
        if sha256.len() != 64 || !sha256.chars().all(hex) {
            return Err(refused("the digest is not a sha256"));
        }
        let entry = PathBuf::from(entry);
        let inside = |part: Component| matches!(part, Component::Normal(_));
        if entry.as_os_str().is_empty() || !entry.components().all(inside) {
            return Err(refused("the entry is not a path inside the archive"));
        }
        Ok(Self {
            directory: store.engines.join(name).join(sha256),
            sha256: sha256.to_string(),
            entry,
        })
    }

    fn read(&self) -> ArtifactRef {
        let program = self.directory.join(&self.entry);
        if !is_program(&program) {
            return ArtifactRef::default();
        }
        ArtifactRef {
            reason: String::new(),
            present: true,
            path: program.display().to_string(),
        }
    }
}

struct Claim(PathBuf);

impl Claim {
    fn take(directory: &Path) -> Option<Self> {
        fetching()
            .insert(directory.to_path_buf())
            .then(|| Self(directory.to_path_buf()))
    }
}

impl Drop for Claim {
    fn drop(&mut self) {
        fetching().remove(&self.0);
    }
}

fn fetching() -> std::sync::MutexGuard<'static, BTreeSet<PathBuf>> {
    FETCHING.lock().unwrap_or_else(|e| e.into_inner())
}

/// Whether an artifact is here, and its program's path when it is.
pub fn get(store: &Store, name: &str, sha256: &str, entry: &str) -> DockerResult<ArtifactRef> {
    Ok(Wanted::new(store, name, sha256, entry)?.read())
}

/// The address an engine is fetched from: https, whatever the request says
/// (a store made for a test also takes plain http, on loopback).
fn fetch_url(store: &Store, text: &str) -> DockerResult<reqwest::Url> {
    let url =
        reqwest::Url::parse(text).map_err(|_| refused("the engine's address is not a URL"))?;
    match url.scheme() {
        "https" => Ok(url),
        "http" if store.plain_http => Ok(url),
        _ => Err(refused("an engine is fetched over https")),
    }
}

/// Bring an artifact here, unless it is already.
pub async fn fetch(
    store: Store,
    request: FetchArtifact,
    cancel: Arc<AtomicBool>,
    progress: Option<ProgressFn>,
) -> DockerResult<ArtifactRef> {
    let wanted = Wanted::new(&store, &request.name, &request.sha256, &request.entry)?;
    let url = fetch_url(&store, &request.url)?;
    if request.size_bytes == 0 {
        return Err(refused("the artifact's size is not given"));
    }
    // By digest, as its files are, whatever name it is asked for under.
    let archive = store.downloads.join(format!("{}.tar.gz", wanted.sha256));
    let _claim = tokio::select! {
        claim = claimed(&archive) => claim,
        () = raised(&cancel) => return Err(cancelled()),
    };
    let there = wanted.read();
    if there.present {
        return Ok(there);
    }

    fs::create_dir_all(&store.downloads).map_err(|e| io(&store.downloads, &e))?;
    let received = tokio::select! {
        received = receive(&store, &request, url, &archive, progress) => received,
        () = raised(&cancel) => Err(cancelled()),
    };
    let unpacked = store.downloads.join(&wanted.sha256);
    let outcome = match received {
        Ok(()) => {
            let (archive, unpacked) = (archive.clone(), unpacked.clone());
            tokio::task::spawn_blocking(move || install(&archive, &unpacked, &wanted))
                .await
                .unwrap_or_else(|e| Err(failed(format!("unpacking did not complete: {e}"))))
        }
        Err(error) => Err(error),
    };
    let _ = fs::remove_file(&archive);
    let _ = fs::remove_dir_all(&unpacked);
    outcome
}

async fn claimed(archive: &Path) -> Claim {
    loop {
        if let Some(claim) = Claim::take(archive) {
            return claim;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

async fn raised(cancel: &AtomicBool) {
    while !cancel.load(Ordering::SeqCst) {
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// The archive's bytes into `archive`, refused unless they are the ones asked
/// for.
async fn receive(
    store: &Store,
    request: &FetchArtifact,
    url: reqwest::Url,
    archive: &Path,
    progress: Option<ProgressFn>,
) -> DockerResult<()> {
    let client = if store.plain_http {
        super::outbound::download_client(CONNECT_TIMEOUT)
    } else {
        super::outbound::https_client(CONNECT_TIMEOUT)
    };
    let client = client.ok_or_else(|| failed("could not build an HTTP client"))?;
    let silent = |_| failed("the server stopped answering");
    // Without the URL, whose query may be a signature.
    let broken = |e: reqwest::Error| failed(format!("fetching the engine: {}", e.without_url()));
    let mut response = tokio::time::timeout(SILENCE, client.get(url).send())
        .await
        .map_err(silent)?
        .map_err(broken)?;
    if !response.status().is_success() {
        let status = response.status().as_u16();
        return Err(failed(format!("the server answered HTTP {status}")));
    }

    let size = request.size_bytes;
    let mut file = tokio::fs::File::create(archive)
        .await
        .map_err(|e| io(archive, &e))?;
    let mut digest = ring::digest::Context::new(&ring::digest::SHA256);
    let (mut have, mut told) = (0_u64, None::<Instant>);
    while let Some(chunk) = tokio::time::timeout(SILENCE, response.chunk())
        .await
        .map_err(silent)?
        .map_err(broken)?
    {
        have += chunk.len() as u64;
        if have > size {
            return Err(mismatch(format!("it is larger than the {size} bytes")));
        }
        digest.update(&chunk);
        file.write_all(&chunk).await.map_err(|e| io(archive, &e))?;
        let due = told.is_none_or(|at| at.elapsed() >= PROGRESS_EVERY);
        if let (Some(tell), true) = (&progress, due || have == size) {
            told = Some(Instant::now());
            tell(SnapshotProgress {
                current_file: request.name.clone(),
                files_done: u32::from(have == size),
                files_total: 1,
                bytes_done: have,
                bytes_total: size,
            });
        }
    }
    file.flush().await.map_err(|e| io(archive, &e))?;
    let got: String = digest
        .finish()
        .as_ref()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    if got != request.sha256 {
        return Err(mismatch(format!("{have} bytes hash to {got}, not the one")));
    }
    Ok(())
}

/// Unpack a checked archive and move it into the engines directory.
fn install(archive: &Path, unpacked: &Path, wanted: &Wanted) -> DockerResult<ArtifactRef> {
    let _ = fs::remove_dir_all(unpacked); // of an unpacking that was cut short
    fs::create_dir_all(unpacked).map_err(|e| io(unpacked, &e))?;
    unpack(archive, unpacked)?;
    links_stay_inside(unpacked, unpacked)?;
    if !is_program(&unpacked.join(&wanted.entry)) {
        let entry = wanted.entry.display();
        return Err(refused(format!("the archive has no program at {entry}")));
    }
    let parent = wanted.directory.parent().unwrap_or(&wanted.directory);
    fs::create_dir_all(parent).map_err(|e| io(parent, &e))?;
    // There and without its program: not one this agent finished.
    let _ = fs::remove_dir_all(&wanted.directory);
    fs::rename(unpacked, &wanted.directory).map_err(|e| io(&wanted.directory, &e))?;
    Ok(wanted.read())
}

fn unpack(archive: &Path, into: &Path) -> DockerResult<()> {
    let file = fs::File::open(archive).map_err(|e| io(archive, &e))?;
    let mut tar = tar::Archive::new(flate2::read::GzDecoder::new(file));
    let broken = |e: std::io::Error| match e.raw_os_error() {
        Some(_) => io(into, &e),
        None => refused(format!("the archive cannot be read: {e}")),
    };
    for entry in tar.entries().map_err(broken)? {
        let mut entry = entry.map_err(broken)?;
        let kind = entry.header().entry_type();
        if kind.is_pax_global_extensions() {
            continue;
        }
        if !(kind.is_file() || kind.is_dir() || kind.is_symlink()) {
            return Err(refused(
                "the archive holds something other than files, directories and symlinks",
            ));
        }
        // `false` is a path that leaves the directory.
        if !entry.unpack_in(into).map_err(broken)? {
            return Err(refused("the archive holds a path that leaves it"));
        }
    }
    Ok(())
}

fn links_stay_inside(root: &Path, directory: &Path) -> DockerResult<()> {
    for entry in fs::read_dir(directory).map_err(|e| io(directory, &e))? {
        let entry = entry.map_err(|e| io(directory, &e))?;
        let (path, kind) = (entry.path(), entry.file_type());
        let kind = kind.map_err(|e| io(&path, &e))?;
        // An absolute one would name the directory this is moved out of.
        let absolute = || fs::read_link(&path).is_ok_and(|target| target.is_absolute());
        if kind.is_symlink() && (absolute() || !resolves_inside(&path, root)) {
            return Err(refused("the archive holds a link that leaves it"));
        }
        if kind.is_dir() {
            links_stay_inside(root, &path)?;
        }
    }
    Ok(())
}

fn is_program(path: &Path) -> bool {
    fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o100 != 0)
}

fn cancelled() -> OpError {
    OpError::new("DownloadCancelled", "the download was cancelled")
}

fn failed(message: impl Into<String>) -> OpError {
    OpError::new("RuntimeError", message)
}

fn refused(message: impl Into<String>) -> OpError {
    OpError::new("ValueError", message)
}

fn mismatch(what: String) -> OpError {
    OpError::new(
        "HashMismatch",
        format!("{what} the engine index names; the archive was refused"),
    )
}

fn io(path: &Path, error: &std::io::Error) -> OpError {
    let kind = match error.raw_os_error() {
        Some(libc::ENOSPC | libc::EDQUOT) => "DiskFull",
        _ => "OSError",
    };
    OpError::new(kind, format!("{}: {error}", path.display()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    enum Item<'a> {
        File(&'a str, u32),
        Link(&'a str, &'a str),
    }

    fn archive(items: &[Item]) -> Vec<u8> {
        let gz = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        let mut tar = tar::Builder::new(gz);
        for item in items {
            let mut header = tar::Header::new_gnu();
            let name = match item {
                Item::File(name, mode) => {
                    header.set_size(4);
                    header.set_mode(*mode);
                    name
                }
                Item::Link(name, target) => {
                    header.set_entry_type(tar::EntryType::Symlink);
                    header.set_size(0);
                    header.set_link_name(target).unwrap();
                    name
                }
            };
            // Written raw: the builder itself refuses a path with `..`.
            header.as_gnu_mut().unwrap().name[..name.len()].copy_from_slice(name.as_bytes());
            header.set_cksum();
            let body: &[u8] = match item {
                Item::File(..) => b"body",
                Item::Link(..) => b"",
            };
            tar.append(&header, body).unwrap();
        }
        tar.into_inner().unwrap().finish().unwrap()
    }

    fn engine() -> Vec<u8> {
        archive(&[
            Item::File("llama/llama-server", 0o755),
            Item::File("llama/libllama.0.dylib", 0o644),
            Item::Link("llama/libllama.dylib", "libllama.0.dylib"),
        ])
    }

    fn sha(bytes: &[u8]) -> String {
        let digest = ring::digest::digest(&ring::digest::SHA256, bytes);
        digest.as_ref().iter().map(|b| format!("{b:02x}")).collect()
    }

    /// Answers one request with `body`, then is gone.
    async fn serve_once(body: Vec<u8>) -> String {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/engine.tar.gz", listener.local_addr().unwrap());
        tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let _ = stream.read(&mut [0_u8; 4096]).await;
            let head = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            );
            let _ = stream.write_all(head.as_bytes()).await;
            let _ = stream.write_all(&body).await;
        });
        url
    }

    fn store(home: &Path) -> Store {
        Store {
            plain_http: true,
            ..Store::at(home)
        }
    }

    fn asked(url: String, body: &[u8]) -> FetchArtifact {
        FetchArtifact {
            name: "llama-cpp".into(),
            url,
            sha256: sha(body),
            size_bytes: body.len() as u64,
            entry: "llama/llama-server".into(),
            want_progress: false,
        }
    }

    async fn bring(store: &Store, request: FetchArtifact) -> DockerResult<ArtifactRef> {
        fetch(store.clone(), request, Arc::default(), None).await
    }

    fn leftovers(store: &Store) -> usize {
        fs::read_dir(&store.downloads).map_or(0, |found| found.count())
    }

    #[tokio::test]
    async fn an_engine_is_fetched_once_and_then_there() {
        let home = tempfile::tempdir().unwrap();
        let store = store(home.path());
        let body = engine();
        let request = asked(serve_once(body.clone()).await, &body);
        let look = || get(&store, "llama-cpp", &sha(&body), "llama/llama-server").unwrap();
        assert!(!look().present);
        assert_eq!(look().path, "");

        let done = bring(&store, request.clone()).await.unwrap();
        assert!(done.present);
        assert!(is_program(Path::new(&done.path)));
        assert_eq!(look(), done);
        assert_eq!(leftovers(&store), 0);
        // The server answered once and is gone: this asks nobody.
        assert_eq!(bring(&store, request).await.unwrap(), done);
    }

    #[tokio::test]
    async fn a_second_fetch_waits_for_the_first() {
        let home = tempfile::tempdir().unwrap();
        let store = store(home.path());
        let body = engine();
        // The server answers once, so the second can only have waited.
        let request = asked(serve_once(body.clone()).await, &body);
        let (one, two) = tokio::join!(bring(&store, request.clone()), bring(&store, request));
        assert_eq!(one.unwrap(), two.unwrap());
        assert_eq!(leftovers(&store), 0);
    }

    #[tokio::test]
    async fn bytes_that_are_not_the_ones_named_are_refused() {
        let home = tempfile::tempdir().unwrap();
        let store = store(home.path());
        let body = engine();
        let mut other = asked(serve_once(body.clone()).await, &body);
        other.sha256 = "0".repeat(64);
        assert_eq!(bring(&store, other).await.unwrap_err().kind, "HashMismatch");
        let mut longer = asked(serve_once(body.clone()).await, &body);
        longer.size_bytes -= 1;
        let error = bring(&store, longer).await.unwrap_err();
        assert_eq!(error.kind, "HashMismatch");
        assert_eq!(leftovers(&store), 0);
        assert!(!store.engines.exists());
    }

    #[tokio::test]
    async fn an_archive_that_reaches_out_is_refused() {
        let program = || Item::File("llama/llama-server", 0o755);
        let hard = {
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(tar::EntryType::Link);
            header.set_size(0);
            header.set_path("llama/hard").unwrap();
            header.set_link_name("llama/llama-server").unwrap();
            header.set_cksum();
            let gz = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
            let mut tar = tar::Builder::new(gz);
            tar.append(&header, &b""[..]).unwrap();
            tar.into_inner().unwrap().finish().unwrap()
        };
        for (what, body) in [
            ("a path", archive(&[program(), Item::File("../out", 0o644)])),
            (
                "a link",
                archive(&[program(), Item::Link("llama/sh", "/bin/sh")]),
            ),
            (
                "no program",
                archive(&[Item::File("llama/llama-server", 0o644)]),
            ),
            ("a hard link", hard),
        ] {
            let home = tempfile::tempdir().unwrap();
            let store = store(home.path());
            let request = asked(serve_once(body.clone()).await, &body);
            let error = bring(&store, request).await.unwrap_err();
            assert_eq!(error.kind, "ValueError", "{what}: {}", error.message);
            assert!(!store.engines.exists(), "{what}");
            assert_eq!(leftovers(&store), 0, "{what}");
        }
    }

    #[tokio::test]
    async fn a_request_that_names_no_artifact_is_refused_before_asking() {
        let home = tempfile::tempdir().unwrap();
        let store = Store::at(home.path());
        let good = asked("https://example.invalid/e.tar.gz".into(), b"x");
        let change = |f: fn(&mut FetchArtifact)| {
            let mut request = good.clone();
            f(&mut request);
            request
        };
        for request in [
            change(|r| r.url = "http://example.invalid/e".into()),
            change(|r| r.name = "../x".into()),
            change(|r| r.name = "..".into()),
            change(|r| r.sha256 = "abc".into()),
            change(|r| r.entry = "../../sh".into()),
            change(|r| r.entry = "/bin/sh".into()),
            change(|r| r.size_bytes = 0),
        ] {
            assert_eq!(bring(&store, request).await.unwrap_err().kind, "ValueError");
        }
    }

    #[test]
    fn an_engine_is_fetched_from_a_parsed_https_address_only() {
        let home = tempfile::tempdir().unwrap();
        let strict = Store::at(home.path());
        assert!(fetch_url(&strict, "https://example.invalid/e.tar.gz").is_ok());
        for refused in [
            "http://example.invalid/e",
            "ftp://example.invalid/e",
            "file:///etc/passwd",
            "example.invalid/e",
            "",
        ] {
            assert!(fetch_url(&strict, refused).is_err(), "{refused:?}");
        }
        // Only a store made for a test also takes plain http (a loopback server).
        let test = store(home.path());
        assert!(fetch_url(&test, "http://127.0.0.1:1/e").is_ok());
        assert!(fetch_url(&test, "ftp://127.0.0.1/e").is_err());
    }

    #[tokio::test]
    async fn a_cancel_ends_a_fetch_nobody_answers() {
        let home = tempfile::tempdir().unwrap();
        let store = store(home.path());
        let silent = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/e", silent.local_addr().unwrap());
        let cancel = Arc::new(AtomicBool::new(true));
        let error = fetch(store.clone(), asked(url, b"x"), cancel, None)
            .await
            .unwrap_err();
        assert_eq!(error.kind, "DownloadCancelled");
        assert_eq!(leftovers(&store), 0);
    }
}
