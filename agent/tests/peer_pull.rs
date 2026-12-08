//! A node pulls a snapshot from another node (#313), end to end: a real
//! listener (`ServeSnapshot`) on one side, `DownloadSnapshot` carrying a
//! `peer` on the other, over mTLS under a generated cluster CA.

use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::time::Duration;

use rcgen::{
    BasicConstraints, CertificateParams, DnType, ExtendedKeyUsagePurpose, IsCa, Issuer, KeyPair,
    KeyUsagePurpose, SanType,
};
use sha1::Sha1;
use sha2::{Digest, Sha256};
use spark_pulse_agent::executor::download;
use spark_pulse_agent::executor::serve::{
    ticket::{self, Claims},
    Identity, Serves,
};
use spark_pulse_agent::proto::{DownloadSnapshot, PeerSource, ServeSnapshot, SnapshotEntry};

const KEY: &[u8] = b"a-per-serve-random-key-0123456789";
const REV: &str = "0123456789abcdef0123456789abcdef01234567";

struct Pki {
    cert_pem: String,
    params: CertificateParams,
    key: KeyPair,
}

impl Pki {
    fn new(name: &str) -> Self {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
        params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        params.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
        params.distinguished_name.push(DnType::CommonName, name);
        let cert = params.self_signed(&key).unwrap();
        Self {
            cert_pem: cert.pem(),
            params,
            key,
        }
    }

    /// A node certificate: client auth only, a SPIFFE URI and no address.
    fn identity(&self, id: &str) -> Identity {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
        params.subject_alt_names.push(SanType::URI(
            format!("spiffe://spark-pulse/node/{id}")
                .try_into()
                .unwrap(),
        ));
        params.extended_key_usages = vec![ExtendedKeyUsagePurpose::ClientAuth];
        params
            .distinguished_name
            .push(DnType::CommonName, "spark-pulse-node");
        let issuer = Issuer::from_params(&self.params, &self.key);
        let cert = params.signed_by(&key, &issuer).unwrap();
        Identity {
            node_id: id.into(),
            certificate_pem: cert.pem().into_bytes(),
            key_pem: key.serialize_pem().into_bytes(),
            trust_bundle_pem: self.cert_pem.clone().into_bytes(),
        }
    }
}

fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64
}

fn sha256_hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn git_hex(bytes: &[u8]) -> String {
    let mut h = Sha1::new();
    h.update(format!("blob {}\0", bytes.len()).as_bytes());
    h.update(bytes);
    format!("{:x}", h.finalize())
}

struct Source {
    _dir: tempfile::TempDir,
    pki: Pki,
    serves: Serves,
    port: u32,
    repo_path: String,
    config: Vec<u8>,
    weights: Vec<u8>,
}

/// A source node serving `config.json` and `sub/model.bin` as `src`.
async fn source() -> Source {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let dir = tempfile::tempdir().unwrap();
    let repo = dir.path().join("hub/models--o--n");
    let snap = repo.join("snapshots").join(REV);
    std::fs::create_dir_all(snap.join("sub")).unwrap();
    std::fs::create_dir_all(repo.join("blobs")).unwrap();
    let config = b"{\"config\":true}".to_vec();
    let weights: Vec<u8> = (0..3_000_000_u32).map(|i| (i % 253) as u8).collect();
    let (cb, wb) = (git_hex(&config), sha256_hex(&weights));
    std::fs::write(repo.join("blobs").join(&cb), &config).unwrap();
    std::fs::write(repo.join("blobs").join(&wb), &weights).unwrap();
    symlink(format!("../../blobs/{cb}"), snap.join("config.json")).unwrap();
    symlink(format!("../../../blobs/{wb}"), snap.join("sub/model.bin")).unwrap();

    let pki = Pki::new("cluster-ca");
    let serves = Serves::default();
    let repo_path = repo.to_string_lossy().to_string();
    let served = serves
        .start_with(
            &ServeSnapshot {
                repo_path: repo_path.clone(),
                revision: REV.into(),
                bind_addresses: vec!["127.0.0.1".into()],
                ticket_verifier: KEY.to_vec(),
                ttl_seconds: 60,
            },
            pki.identity("src"),
            now,
            Duration::from_millis(200),
        )
        .await
        .unwrap();
    Source {
        _dir: dir,
        pki,
        serves,
        port: served.port,
        repo_path,
        config,
        weights,
    }
}

fn ticket_for(source: &Source, dest: &str, files: &[&str]) -> String {
    let files: Vec<String> = files.iter().map(|f| f.to_string()).collect();
    ticket::encode(
        KEY,
        &Claims {
            dest: dest.into(),
            src: "src".into(),
            repo_path: source.repo_path.clone(),
            revision: REV.into(),
            files_sha256: ticket::files_hash(&files),
            files,
            expires: now() + 600,
            nonce: "nonce-1".into(),
        },
    )
}

fn request(source: &Source, repo: &Path, expect: &str, addresses: &[&str]) -> DownloadSnapshot {
    DownloadSnapshot {
        repo_path: repo.to_string_lossy().to_string(),
        model_id: "o/n".into(),
        revision: REV.into(),
        r#ref: "main".into(),
        endpoint: String::new(),
        token: String::new(),
        files: vec![
            SnapshotEntry {
                path: "config.json".into(),
                size_bytes: source.config.len() as u64,
                sha256: String::new(),
                git_sha1: git_hex(&source.config),
            },
            SnapshotEntry {
                path: "sub/model.bin".into(),
                size_bytes: source.weights.len() as u64,
                sha256: sha256_hex(&source.weights),
                git_sha1: String::new(),
            },
        ],
        trees_json: "{\"format_version\":1,\"files\":{}}".into(),
        marker_json: "{\"allow_patterns\":[\"*.json\",\"sub/*\"]}".into(),
        parallel_files: 2,
        want_progress: false,
        force: false,
        peer: Some(PeerSource {
            source_node_id: expect.into(),
            addresses: addresses.iter().map(|a| a.to_string()).collect(),
            port: source.port,
            ticket: ticket_for(source, "dest", &["config.json", "sub/model.bin"]),
        }),
    }
}

fn dest_repo(dir: &Path) -> PathBuf {
    dir.join("hub/models--o--n")
}

fn not_cancelled() -> Arc<AtomicBool> {
    Arc::new(AtomicBool::new(false))
}

#[tokio::test]
async fn a_pull_lands_the_layout_and_reports_the_address_it_used() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    // The first address is not an address of the source at all: the second is
    // the one that connects, and the answer says which.
    let req = request(&source, &repo, "src", &["not-an-address", "127.0.0.1"]);
    let done = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert_eq!(done.files_done, 2);
    assert_eq!(done.address_used, "127.0.0.1");
    let snap = repo.join("snapshots").join(REV);
    assert_eq!(
        std::fs::read(snap.join("config.json")).unwrap(),
        source.config
    );
    assert_eq!(
        std::fs::read(snap.join("sub/model.bin")).unwrap(),
        source.weights
    );
    assert_eq!(
        std::fs::read_to_string(repo.join("refs/main")).unwrap(),
        REV
    );
    assert!(repo.join(format!("trees/{REV}.json")).is_file());
    // The filter travels with the copy, exactly as a filtered download writes it.
    let marker = std::fs::read_to_string(repo.join(".spark-pulse/replica.json")).unwrap();
    assert!(marker.contains("\"allow_patterns\""), "{marker}");
    assert!(source.serves.count() <= 1);
}

#[tokio::test]
async fn a_leftover_incomplete_is_resumed_with_a_ranged_read() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    // A pull is staged beside the hub, and a failed one leaves what landed there.
    let staging = dest
        .path()
        .join("hub/.spark-pulse-staging/models--o--n")
        .join(REV);
    std::fs::create_dir_all(staging.join("blobs")).unwrap();
    let blob = sha256_hex(&source.weights);
    std::fs::write(
        staging.join("blobs").join(format!("{blob}.incomplete")),
        &source.weights[..1_000_000],
    )
    .unwrap();
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert_eq!(
        std::fs::read(repo.join("blobs").join(&blob)).unwrap(),
        source.weights
    );
}

#[tokio::test]
async fn bytes_that_do_not_hash_to_the_manifest_are_refused() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    // The manifest vouches for other bytes than the source holds: a corrupt
    // chunk in transit would look exactly like this to the destination.
    req.files[1].sha256 = sha256_hex(b"something else");
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    assert_eq!(error.kind, "HashMismatch", "{}", error.message);
    assert!(!repo
        .join("snapshots")
        .join(REV)
        .join("sub/model.bin")
        .exists());
    assert!(!repo.join(".spark-pulse/replica.json").exists());
    // A final failure leaves no partial copy behind.
    assert!(!dest
        .path()
        .join("hub/.spark-pulse-staging")
        .join("models--o--n")
        .exists());
}

#[tokio::test]
async fn a_valid_cluster_certificate_of_the_wrong_node_is_refused() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    // The listener is `src`; the pull was told to expect `someone-else`.
    let req = request(&source, &repo, "someone-else", &["127.0.0.1"]);
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    assert!(!repo
        .join("snapshots")
        .join(REV)
        .join("config.json")
        .exists());
    assert!(
        error.message.contains("someone-else") || error.message.contains("source node"),
        "{}",
        error.message
    );
}

#[tokio::test]
async fn a_listener_from_another_ca_is_refused() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    // The destination's cluster is a different one: nothing chains.
    let stranger = Pki::new("another-cluster");
    let error = download::run(req, not_cancelled(), None, Some(stranger.identity("dest")))
        .await
        .unwrap_err();
    assert!(!repo
        .join("snapshots")
        .join(REV)
        .join("config.json")
        .exists());
    assert!(!error.message.is_empty());
}

#[tokio::test]
async fn a_pull_with_no_listening_address_fails_naming_them() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    req.peer.as_mut().unwrap().port = 1;
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    assert!(
        error.message.contains("no address of the source node"),
        "{}",
        error.message
    );
}

#[tokio::test]
async fn an_expired_ticket_is_the_listeners_own_refusal() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    let files: Vec<String> = vec!["config.json".into(), "sub/model.bin".into()];
    req.peer.as_mut().unwrap().ticket = ticket::encode(
        KEY,
        &Claims {
            dest: "dest".into(),
            src: "src".into(),
            repo_path: source.repo_path.clone(),
            revision: REV.into(),
            files_sha256: ticket::files_hash(&files),
            files,
            expires: now() - 10,
            nonce: "nonce-expired".into(),
        },
    );
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    // The kind the control plane keys its retry on, read off the real refusal.
    assert_eq!(error.kind, "TicketExpired", "{}", error.message);
    assert!(
        error.message.contains(ticket::EXPIRED_REASON),
        "{}",
        error.message
    );
}

#[tokio::test]
async fn a_short_read_from_the_listener_is_an_interrupted_transfer() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    // The manifest expects more bytes than the listener holds: the stream ends
    // cleanly short, which is what a listener that closed at its deadline looks
    // like from here.
    req.files[1].size_bytes += 10;
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    assert_eq!(error.kind, "TransferInterrupted", "{}", error.message);
    // Resumable: what landed stays staged.
    assert!(dest
        .path()
        .join("hub/.spark-pulse-staging/models--o--n")
        .join(REV)
        .is_dir());
}

#[tokio::test]
async fn a_failed_swap_keeps_the_staged_copy() {
    use std::os::unix::fs::PermissionsExt;
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let snapshots = repo.join("snapshots");
    std::fs::create_dir_all(snapshots.join(REV)).unwrap();
    std::fs::create_dir_all(repo.join("blobs")).unwrap();
    // A published copy whose snapshots directory cannot be renamed within.
    std::fs::set_permissions(&snapshots, std::fs::Permissions::from_mode(0o555)).unwrap();
    if std::fs::create_dir(snapshots.join("probe")).is_ok() {
        // Running as a user the mode does not bind (root): nothing to prove.
        std::fs::set_permissions(&snapshots, std::fs::Permissions::from_mode(0o755)).unwrap();
        return;
    }
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    std::fs::set_permissions(&snapshots, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(error.kind, "SwapFailed", "{}", error.message);
    // The new snapshot is still staged (its links now point at blobs the swap
    // had already moved into the published repository, so a retry reuses them).
    let staging = dest
        .path()
        .join("hub/.spark-pulse-staging/models--o--n")
        .join(REV);
    assert!(
        std::fs::symlink_metadata(staging.join("snapshots").join(REV).join("config.json")).is_ok()
    );
    assert!(repo.join("blobs").read_dir().unwrap().count() >= 2);
}

#[tokio::test]
async fn a_ticket_for_other_files_is_refused_by_the_source() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    // The ticket opens one file and the pull asks for the other.
    req.files.truncate(1);
    req.peer.as_mut().unwrap().ticket = ticket_for(&source, "dest", &["sub/model.bin"]);
    let error = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    assert!(
        error.message.contains("source node answered HTTP 403"),
        "{}",
        error.message
    );
}

/// A published copy of the revision whose big blob has the right size and the
/// wrong bytes: what a size check accepts and a hash does not.
fn corrupt_published(source: &Source, repo: &Path) -> PathBuf {
    let blobs = repo.join("blobs");
    std::fs::create_dir_all(&blobs).unwrap();
    let blob = blobs.join(sha256_hex(&source.weights));
    let mut bad = source.weights.clone();
    bad[10] ^= 0xff;
    std::fs::write(&blob, bad).unwrap();
    blob
}

#[tokio::test]
async fn a_forced_pull_replaces_a_same_size_corrupt_blob() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    corrupt_published(&source, &repo);
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    req.force = true;
    download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert_eq!(
        std::fs::read(repo.join("blobs").join(sha256_hex(&source.weights))).unwrap(),
        source.weights
    );
}

#[tokio::test]
async fn an_unforced_pull_does_not_reuse_a_published_blob_that_does_not_hash() {
    // Seeding from the published copy hashes what it reuses: a same-size corrupt
    // blob there is fetched again, and the result has the good bytes.
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let blob = corrupt_published(&source, &repo);
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert_eq!(std::fs::read(blob).unwrap(), source.weights);
}

#[tokio::test]
async fn an_unforced_pull_reuses_a_published_blob_that_hashes() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    std::fs::create_dir_all(repo.join("blobs")).unwrap();
    let blob = repo.join("blobs").join(sha256_hex(&source.weights));
    std::fs::write(&blob, &source.weights).unwrap();
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert_eq!(std::fs::read(blob).unwrap(), source.weights);
}

#[tokio::test]
async fn a_failed_pull_leaves_the_previous_copy_in_place() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    std::fs::create_dir_all(repo.join("snapshots/old")).unwrap();
    std::fs::write(repo.join("marker-of-old-copy"), b"x").unwrap();
    let mut req = request(&source, &repo, "src", &["127.0.0.1"]);
    req.files[1].sha256 = sha256_hex(b"something else");
    download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap_err();
    assert!(repo.join("marker-of-old-copy").exists());
    assert!(!repo.join("snapshots").join(REV).exists());
}

#[tokio::test]
async fn a_good_pull_merges_and_keeps_what_it_did_not_fetch() {
    // The node holds revision `old` in full; a pull of another revision with a
    // filter must leave `old`, its blobs and everything outside the filter alone.
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    std::fs::create_dir_all(repo.join("blobs")).unwrap();
    std::fs::create_dir_all(repo.join("snapshots/old")).unwrap();
    std::fs::write(repo.join("blobs/oldblob"), b"old bytes").unwrap();
    symlink("../../blobs/oldblob", repo.join("snapshots/old/other.txt")).unwrap();
    std::fs::write(repo.join("refs-note"), b"x").unwrap();
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    let done = download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert_eq!(
        std::fs::read(repo.join("snapshots/old/other.txt")).unwrap(),
        b"old bytes"
    );
    assert!(repo.join("refs-note").exists());
    assert!(repo
        .join("snapshots")
        .join(REV)
        .join("config.json")
        .exists());
    assert!(repo.join("refs/main").is_file());
    assert!(!dest
        .path()
        .join("hub/.spark-pulse-staging/models--o--n")
        .join(REV)
        .exists());
    assert!(done.snapshot_path.ends_with(&format!("snapshots/{REV}")));
}

#[tokio::test]
async fn a_pull_of_a_revision_already_there_replaces_only_that_snapshot() {
    let source = source().await;
    let dest = tempfile::tempdir().unwrap();
    let repo = dest_repo(dest.path());
    let stale = repo.join("snapshots").join(REV);
    std::fs::create_dir_all(&stale).unwrap();
    std::fs::write(stale.join("leftover.txt"), b"from an older pull").unwrap();
    let req = request(&source, &repo, "src", &["127.0.0.1"]);
    download::run(
        req,
        not_cancelled(),
        None,
        Some(source.pki.identity("dest")),
    )
    .await
    .unwrap();
    assert!(!stale.join("leftover.txt").exists());
    assert!(stale.join("sub/model.bin").exists());
}
