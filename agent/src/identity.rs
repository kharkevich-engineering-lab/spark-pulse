//! What a node keeps on disk, and the two computations that must agree with
//! the control plane exactly.
//!
//! Four files under one directory, and **the directory is the identity** —
//! field for field what `spark_pulse/agent/store.py` writes, because an agent
//! written in a different language must be able to adopt an identity the
//! Python agent created and vice versa. Uninstall-keeping-identity leaves this
//! directory; *Remove* deletes it. Those are two named actions, never one
//! boolean.
//!
//! Two things here are interop surface rather than implementation detail:
//!
//! * [`spki_pin`] must produce byte-for-byte what
//!   `spark_pulse.agent.identity.spki_pin` produces. It is what stops a node
//!   accepting a trust bundle from something that is not this control plane,
//!   so a pin that merely *looks* right is a security hole rather than a bug.
//!   `tests/pin_interop.rs` checks it against a fixture the Python side
//!   generated.
//! * The CSR must be one the Python CA will sign: P-256, SHA-256, a common
//!   name and nothing else. The CA reads only the subject and the public key,
//!   and deliberately ignores anything a node claims about its own identity —
//!   identity is minted server-side — so this asks for nothing.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use base64::{engine::general_purpose::STANDARD as B64, Engine as _};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// The subject a node asks to have certified. A label for `openssl x509
/// -text`; nothing reads it and nothing may depend on it.
pub const CSR_COMMON_NAME: &str = "spark-pulse-node";

/// A private key that stays on the node, and the CSR built from it.
pub struct NodeKeyPair {
    pub key_pem: String,
    pub csr_pem: String,
}

/// Generate a P-256 key and a certificate signing request for it.
///
/// The key never leaves this machine; only the CSR does. That asymmetry is the
/// whole reason enrolment is a CSR exchange rather than the control plane
/// handing out key material — NVIDIA's own `discover-sparks` copies one shared
/// *private* key to every node, and this design exists not to.
pub fn build_csr(common_name: &str) -> Result<NodeKeyPair> {
    let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256)
        .context("generating a P-256 key")?;
    let mut params = rcgen::CertificateParams::default();
    params.distinguished_name = rcgen::DistinguishedName::new();
    params
        .distinguished_name
        .push(rcgen::DnType::CommonName, common_name);
    let csr = params
        .serialize_request(&key)
        .context("building the certificate signing request")?;
    Ok(NodeKeyPair {
        key_pem: key.serialize_pem(),
        csr_pem: csr.pem().context("encoding the CSR")?,
    })
}

/// base64(sha256) over the sorted DER SubjectPublicKeyInfo of every
/// certificate in a bundle.
///
/// Sorted, so the pin does not depend on the order the certificates were
/// concatenated in. Over the public *keys* rather than the certificates, so
/// re-issuing a CA certificate for the same key — a renewal — does not
/// invalidate every enrolment token in flight. Adding a CA does invalidate it,
/// which is the point.
pub fn spki_pin(bundle_pem: &[u8]) -> Result<String> {
    let mut spkis: Vec<Vec<u8>> = Vec::new();
    for der in certificates_in(bundle_pem)? {
        let (_, cert) = x509_parser::parse_x509_certificate(&der)
            .map_err(|e| anyhow::anyhow!("parsing a certificate in the trust bundle: {e}"))?;
        // `raw` is the complete SubjectPublicKeyInfo DER — the AlgorithmIdentifier
        // and the BIT STRING together — which is what Python's
        // `public_bytes(DER, SubjectPublicKeyInfo)` returns. Hashing only the key
        // bits would agree with nothing.
        spkis.push(cert.tbs_certificate.subject_pki.raw.to_vec());
    }
    if spkis.is_empty() {
        bail!("trust bundle contains no certificates");
    }
    spkis.sort();
    let mut digest = Sha256::new();
    for spki in &spkis {
        digest.update(spki);
    }
    Ok(B64.encode(digest.finalize()))
}

/// The cluster's id: the first 16 bytes of the SHA-256 over the SPKI DER of
/// the **first** certificate in the bundle (the CA the control plane signs
/// with), formatted as a UUID; the rest of a bundle does not change it. **Must equal
/// `spark_pulse.agent.identity.cluster_id_of`**; a test holds both to the same
/// fixture.
pub fn cluster_id_of(bundle_pem: &[u8]) -> Result<String> {
    let certs = certificates_in(bundle_pem)?;
    let Some(der) = certs.first() else {
        bail!("trust bundle contains no certificates");
    };
    let (_, cert) = x509_parser::parse_x509_certificate(der)
        .map_err(|e| anyhow::anyhow!("parsing a certificate in the trust bundle: {e}"))?;
    let bytes = Sha256::digest(cert.tbs_certificate.subject_pki.raw);
    let hex: String = bytes[..16].iter().map(|b| format!("{b:02x}")).collect();
    Ok(format!(
        "{}-{}-{}-{}-{}",
        &hex[0..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..32]
    ))
}

/// Every certificate in a PEM bundle, as DER, in file order.
fn certificates_in(bundle_pem: &[u8]) -> Result<Vec<Vec<u8>>> {
    use rustls::pki_types::{pem::PemObject, CertificateDer};
    let mut out = Vec::new();
    for item in CertificateDer::pem_slice_iter(bundle_pem) {
        out.push(item.context("reading the trust bundle")?.to_vec());
    }
    Ok(out)
}

/// When the first certificate in `cert_pem` ends, as unix seconds. Read from
/// the certificate itself, not from what was recorded about it.
pub fn certificate_not_after(cert_pem: &[u8]) -> Result<i64> {
    let certs = certificates_in(cert_pem)?;
    let Some(der) = certs.first() else {
        bail!("no certificate to read");
    };
    let (_, cert) = x509_parser::parse_x509_certificate(der)
        .map_err(|e| anyhow::anyhow!("parsing the node certificate: {e}"))?;
    Ok(cert.validity().not_after.timestamp())
}

/// The SPIFFE URI SAN a certificate carries, if it has one.
///
/// The control plane refuses a stream whose peer certificate does not name the
/// node id it claims; reading our own back is how the agent notices it has been
/// handed a certificate for somebody else before it tries to use it.
pub fn spiffe_uri(cert_pem: &[u8]) -> Result<Option<String>> {
    let der = certificates_in(cert_pem)?
        .into_iter()
        .next()
        .context("no certificate in the PEM")?;
    let (_, cert) = x509_parser::parse_x509_certificate(&der)
        .map_err(|e| anyhow::anyhow!("parsing the node certificate: {e}"))?;
    for ext in cert.extensions() {
        if let x509_parser::extensions::ParsedExtension::SubjectAlternativeName(san) =
            ext.parsed_extension()
        {
            for name in &san.general_names {
                if let x509_parser::extensions::GeneralName::URI(uri) = name {
                    return Ok(Some((*uri).to_string()));
                }
            }
        }
    }
    Ok(None)
}

// ── The identity directory ──────────────────────────────────────────────────

/// `identity.json`, exactly as `store.py` writes it.
///
/// Field names and types are interop surface: a node enrolled by one agent
/// must be readable by the other. Unknown keys are ignored rather than
/// rejected so a newer control plane can add one without stranding a node
/// that has not been upgraded yet.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct IdentityMeta {
    pub node_id: String,
    #[serde(default)]
    pub trust_bundle_pin: String,
    #[serde(default)]
    pub cluster_id: String,
    /// Whether `cluster_id` was learned from a `Welcome` (or an enrolment
    /// that came after the control plane persisted its cluster id) rather
    /// than invented per start by an older control plane. Only a confirmed id
    /// is held against a later `Welcome`; an unconfirmed one is replaced by
    /// the first, once.
    #[serde(default)]
    pub cluster_confirmed: bool,
    #[serde(default)]
    pub spiffe_id: String,
    #[serde(default)]
    pub epoch: u64,
    #[serde(default)]
    pub not_before: f64,
    #[serde(default)]
    pub not_after: f64,
    /// Every control-plane agent address (`host:port`) this node may dial,
    /// migrated from the single `--control` target and grown only from an
    /// mTLS-verified `Welcome` (#281). Empty in an identity written before
    /// the field.
    #[serde(default)]
    pub control_endpoints: Vec<String>,
}

/// What an agent does with the cluster id a `Welcome` carries.
#[derive(Debug, PartialEq, Eq)]
pub enum ClusterDecision {
    /// Nothing to compare, or it matches and is already confirmed.
    Accept,
    /// Record this id as the cluster's, and mark it confirmed.
    Adopt(String),
    /// This identity belongs to another cluster: refuse the session.
    Refuse,
}

/// Compare a `Welcome`'s cluster id with the one this identity holds.
///
/// `ca_cluster` is the id this identity's own pinned trust bundle derives
/// (`cluster_id_of`). Only an id equal to it is ever confirmed: an older
/// control plane's per-start uuid is accepted for the session and never
/// pinned. A confirmed id is a promise: a control plane answering with another
/// one is a different cluster (a restored or forked database) and is refused.
pub fn decide_cluster(
    meta: &IdentityMeta,
    welcome_cluster: &str,
    ca_cluster: &str,
) -> ClusterDecision {
    if welcome_cluster.is_empty() {
        return ClusterDecision::Accept;
    }
    if !meta.cluster_confirmed {
        return if welcome_cluster == ca_cluster {
            ClusterDecision::Adopt(welcome_cluster.to_string())
        } else {
            ClusterDecision::Accept
        };
    }
    if meta.cluster_id == welcome_cluster {
        ClusterDecision::Accept
    } else {
        ClusterDecision::Refuse
    }
}

/// The four files, and the operations on them.
#[derive(Debug, Clone)]
pub struct AgentIdentity {
    pub directory: PathBuf,
    pub meta: IdentityMeta,
    pub key_pem: Vec<u8>,
    pub certificate_pem: Vec<u8>,
    pub trust_bundle_pem: Vec<u8>,
}

/// The default identity directory, overridable the same way Python overrides
/// it — systemd units and tests both set `SPARK_PULSE_AGENT_DIR`.
pub fn default_identity_dir() -> PathBuf {
    if let Ok(dir) = std::env::var("SPARK_PULSE_AGENT_DIR") {
        if !dir.is_empty() {
            return PathBuf::from(dir);
        }
    }
    let home = std::env::var("HOME").unwrap_or_else(|_| ".".into());
    PathBuf::from(home)
        .join(".config")
        .join("spark-pulse")
        .join("agent")
}

const EPOCH_FILE: &str = "epoch";
const EPOCH_LOCK: &str = "epoch.lock";
/// Written by `--reset-epoch`: the explicit permission for a running agent to
/// lower its in-memory mark. Without it a vanished epoch file is damage, not a
/// reset, and the agent puts its mark back.
const EPOCH_RESET: &str = "epoch.reset";

/// The epoch file exists and does not hold a number. A configuration error an
/// operator has to fix by hand, unlike an I/O error, which may pass.
#[derive(Debug)]
pub struct EpochFileCorrupt(pub String);

impl std::fmt::Display for EpochFileCorrupt {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for EpochFileCorrupt {}

/// The highest controller epoch this node has seen: 0 when there is no file,
/// an error when there is one that cannot be read or parsed. Failing closed
/// matters: treating a damaged file as 0 would quietly re-admit a stale
/// controller, which is exactly what the file exists to prevent.
pub fn load_epoch(directory: &Path) -> Result<u64> {
    let path = directory.join(EPOCH_FILE);
    let text = match fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(0),
        Err(e) => {
            return Err(e).with_context(|| {
                format!(
                    "reading {}; fix its permissions, or run `spark-pulse-agent --reset-epoch` \
                     (or delete it) to accept that this node has seen no epoch",
                    path.display()
                )
            })
        }
    };
    text.trim().parse().map_err(|_| {
        anyhow::Error::new(EpochFileCorrupt(format!(
            "{} does not hold an epoch number; run `spark-pulse-agent --reset-epoch` \
             (or delete it) to accept that this node has seen no epoch",
            path.display()
        )))
    })
}

/// `--reset-epoch`: leave the marker that lets a running agent lower its mark,
/// then remove the epoch file. Under the lock, marker first, so there is no
/// moment at which the file is gone and the marker is not.
pub fn reset_epoch(directory: &Path) -> Result<()> {
    fs::create_dir_all(directory)?;
    let lock = open_lock(directory).context("opening the epoch lock")?;
    lock_exclusive(&lock)?;
    write_private(&directory.join(EPOCH_RESET), b"")?;
    remove_epoch_files(directory)?;
    sync_dir(directory)
}

/// Consume the reset marker, saying whether there was one. Callers hold the
/// executor's write lock; the marker is only ever removed here.
pub fn take_reset_marker(directory: &Path) -> bool {
    fs::remove_file(directory.join(EPOCH_RESET)).is_ok()
}

/// Record the high-water mark: staged 0600, made durable, renamed into place.
///
/// Held under an exclusive lock on `epoch.lock` across read-check-rename, and
/// a value that is not above the stored one is never written, so overlapping
/// processes (a self-update restarting the unit) cannot lower each other's
/// mark. The only sanctioned way a mark goes down is `--reset-epoch`.
pub fn store_epoch(directory: &Path, epoch: u64) -> Result<()> {
    fs::create_dir_all(directory)?;
    let lock = open_lock(directory).context("opening the epoch lock")?;
    lock_exclusive(&lock)?;
    if epoch <= load_epoch(directory)? {
        return Ok(());
    }
    // A name of its own as well, so a crashed writer's staging file is never
    // mistaken for this one.
    let staging = directory.join(format!(
        "{EPOCH_FILE}.tmp.{}.{:08x}",
        std::process::id(),
        rand::random::<u32>()
    ));
    let written = write_private(&staging, epoch.to_string().as_bytes()).and_then(|()| {
        fs::rename(&staging, directory.join(EPOCH_FILE)).context("replacing the epoch file")
    });
    if written.is_err() {
        let _ = fs::remove_file(&staging);
    }
    written?;
    sync_dir(directory)
    // The lock is released when `lock` is dropped.
}

/// `epoch.lock`, created 0600.
fn open_lock(directory: &Path) -> std::io::Result<fs::File> {
    let mut options = fs::OpenOptions::new();
    options.create(true).truncate(false).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(directory.join(EPOCH_LOCK))
}

#[cfg(unix)]
fn lock_exclusive(file: &fs::File) -> Result<()> {
    use std::os::unix::io::AsRawFd;
    // SAFETY: `flock` on a descriptor we own; it touches no memory.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX) } != 0 {
        return Err(std::io::Error::last_os_error()).context("locking the epoch file");
    }
    Ok(())
}

#[cfg(not(unix))]
fn lock_exclusive(_file: &fs::File) -> Result<()> {
    Ok(())
}

/// Forget the high-water mark: a new identity starts it again.
pub fn clear_epoch(directory: &Path) -> Result<()> {
    // Under the lock, so it cannot land between a writer's check and rename;
    // a directory that does not exist has nothing to clear. The empty lock
    // file is left where it is: unlinking a lock others may hold gives two
    // processes two different locks.
    let lock = match open_lock(directory) {
        Ok(lock) => lock,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e).context("opening the epoch lock"),
    };
    lock_exclusive(&lock)?;
    remove_epoch_files(directory)?;
    match fs::remove_file(directory.join(EPOCH_RESET)) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e).context("removing the reset marker"),
    }
}

/// The epoch file and any staging file a writer left behind.
fn remove_epoch_files(directory: &Path) -> Result<()> {
    let mut names = vec![EPOCH_FILE.to_string()];
    if let Ok(entries) = fs::read_dir(directory) {
        let prefix = format!("{EPOCH_FILE}.tmp.");
        names.extend(
            entries
                .flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .filter(|name| name.starts_with(&prefix)),
        );
    }
    for name in names {
        match fs::remove_file(directory.join(&name)) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(e).with_context(|| format!("removing {name}")),
        }
    }
    Ok(())
}

struct Paths {
    key: PathBuf,
    cert: PathBuf,
    bundle: PathBuf,
    meta: PathBuf,
}

fn paths(directory: &Path) -> Paths {
    Paths {
        key: directory.join("node.key"),
        cert: directory.join("node.crt"),
        bundle: directory.join("ca.pem"),
        meta: directory.join("identity.json"),
    }
}

/// The four files' names, in the order a commit renames them into place.
const FILES: [&str; 4] = ["ca.pem", "node.crt", "node.key", "identity.json"];

/// What a file is staged as before a commit renames it into place.
const STAGED: &str = ".next";

/// Present from the moment every staged file is durable until every one has
/// been renamed into place. It is what tells a finished staging from a torn
/// one after a crash: with it, the commit is rolled forward; without it, the
/// staged files never became the identity and are discarded.
pub const COMMIT_MARKER: &str = "identity.commit";

fn staged(directory: &Path, name: &str) -> PathBuf {
    directory.join(format!("{name}{STAGED}"))
}

/// Make the directory's entries durable: a rename is not on disk until the
/// directory that holds it is.
fn sync_dir(directory: &Path) -> Result<()> {
    fs::File::open(directory)
        .and_then(|d| d.sync_all())
        .with_context(|| format!("syncing {}", directory.display()))
}

/// Finish or discard a commit a crash interrupted. Idempotent.
///
/// The identity is four files that must agree — a certificate for this key,
/// signed by this bundle, described by this metadata — and a renewal replaces
/// all four. Written in place, a crash between two of them left a node with a
/// new certificate and the old key, or a truncated `identity.json`, which reads
/// as "half an identity" and costs a re-enrolment. So [`AgentIdentity::save`]
/// stages all four, marks the staging complete, and only then renames; this is
/// the other half, run before every load and every save.
pub fn recover(directory: &Path) -> Result<()> {
    let marker = directory.join(COMMIT_MARKER);
    if marker.exists() {
        for name in FILES {
            let from = staged(directory, name);
            if from.exists() {
                fs::rename(&from, directory.join(name))
                    .with_context(|| format!("finishing the commit of {name}"))?;
            }
        }
        sync_dir(directory)?;
        fs::remove_file(&marker).with_context(|| format!("removing {}", marker.display()))?;
        sync_dir(directory)?;
        return Ok(());
    }
    for name in FILES {
        match fs::remove_file(staged(directory, name)) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(e).with_context(|| format!("discarding a staged {name}")),
        }
    }
    Ok(())
}

impl AgentIdentity {
    /// The identity in `directory`, or `None` if the node has never enrolled.
    ///
    /// A *partial* directory raises rather than answering `None`. Half an
    /// identity is a failed install, and reporting "never enrolled" for it
    /// would let an installer enrol the machine a second time and orphan the
    /// first uuid — after which the cluster holds two records for one machine
    /// and nobody can tell which is live.
    pub fn load(directory: &Path) -> Result<Option<Self>> {
        if directory.is_dir() {
            recover(directory)?;
        }
        let p = paths(directory);
        let all = [
            ("node.key", &p.key),
            ("node.crt", &p.cert),
            ("ca.pem", &p.bundle),
            ("identity.json", &p.meta),
        ];
        let present: Vec<&str> = all
            .iter()
            .filter(|(_, path)| path.exists())
            .map(|(name, _)| *name)
            .collect();
        if present.is_empty() {
            return Ok(None);
        }
        if present.len() != all.len() {
            let missing: Vec<&str> = all
                .iter()
                .map(|(name, _)| *name)
                .filter(|name| !present.contains(name))
                .collect();
            bail!(
                "{} holds a partial agent identity; missing {:?}. Remove the \
                 directory to re-enroll, or restore the missing files.",
                directory.display(),
                missing
            );
        }
        let meta: IdentityMeta = serde_json::from_slice(&fs::read(&p.meta)?)
            .with_context(|| format!("reading {}", p.meta.display()))?;
        Ok(Some(Self {
            directory: directory.to_path_buf(),
            meta,
            key_pem: fs::read(&p.key)?,
            certificate_pem: fs::read(&p.cert)?,
            trust_bundle_pem: fs::read(&p.bundle)?,
        }))
    }

    /// Write the identity out as one commit, the key 0600 from the moment it
    /// exists.
    ///
    /// Every file is staged and made durable, then [`COMMIT_MARKER`] says the
    /// staging is complete, then each is renamed into place. A reader sees
    /// the old file or the new one, never a truncated one; a crash leaves a
    /// staging [`recover`] can finish or discard, never a key that does not
    /// match its certificate.
    pub fn save(&self) -> Result<()> {
        let dir = &self.directory;
        fs::create_dir_all(dir)?;
        set_mode(dir, 0o700)?;
        recover(dir)?;
        let meta = format!("{}\n", serde_json::to_string_pretty(&self.meta)?);
        let contents: [(&str, &[u8]); 4] = [
            ("ca.pem", &self.trust_bundle_pem),
            ("node.crt", &self.certificate_pem),
            ("node.key", &self.key_pem),
            ("identity.json", meta.as_bytes()),
        ];
        for (name, bytes) in contents {
            let path = staged(dir, name);
            if name == "node.key" {
                write_private(&path, bytes)?;
            } else {
                write_durable(&path, bytes)?;
            }
        }
        sync_dir(dir)?;
        write_durable(&dir.join(COMMIT_MARKER), b"")?;
        sync_dir(dir)?;
        recover(dir)
    }

    /// The *Remove* action: wipe the identity. Re-enrolment is then required.
    pub fn destroy(directory: &Path) -> Result<()> {
        let p = paths(directory);
        let staging: Vec<PathBuf> = FILES
            .iter()
            .map(|name| staged(directory, name))
            .chain([directory.join(COMMIT_MARKER)])
            .collect();
        for path in [&p.key, &p.cert, &p.bundle, &p.meta]
            .into_iter()
            .chain(staging.iter())
        {
            match fs::remove_file(path) {
                Ok(()) => {}
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                Err(e) => return Err(e).with_context(|| format!("removing {}", path.display())),
            }
        }
        // The identity is gone first; the epoch is only the mark of the old
        // one, so failing to clear it is logged rather than undoing that.
        if let Err(error) = clear_epoch(directory) {
            tracing::warn!("clearing the stored epoch: {error:#}");
        }
        Ok(())
    }

    /// Whether a bundle matches the pin recorded at enrolment.
    ///
    /// An identity with no pin recorded accepts any bundle: that is an
    /// identity created before pinning existed, and refusing it would strand
    /// the node rather than protect it.
    pub fn verify_pin(&self, bundle_pem: &[u8]) -> bool {
        if self.meta.trust_bundle_pin.is_empty() {
            return true;
        }
        matches!(spki_pin(bundle_pem), Ok(pin) if pin == self.meta.trust_bundle_pin)
    }
}

#[cfg(unix)]
fn set_mode(path: &Path, mode: u32) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
    Ok(())
}

#[cfg(not(unix))]
fn set_mode(_path: &Path, _mode: u32) -> Result<()> {
    Ok(())
}

/// Write a file and make its bytes durable before it is renamed anywhere.
fn write_durable(path: &Path, bytes: &[u8]) -> Result<()> {
    let mut handle =
        fs::File::create(path).with_context(|| format!("writing {}", path.display()))?;
    handle.write_all(bytes)?;
    handle.sync_all()?;
    Ok(())
}

/// Create a file 0600 *before* anything is written to it, so the private key
/// is never briefly world-readable, and make it durable.
fn write_private(path: &Path, bytes: &[u8]) -> Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut handle = options
        .open(path)
        .with_context(|| format!("writing {}", path.display()))?;
    handle.write_all(bytes)?;
    handle.sync_all()?;
    Ok(())
}
