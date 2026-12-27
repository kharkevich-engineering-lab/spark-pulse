//! The peer listener (#294), end to end over real mTLS.
//!
//! A cluster CA is generated, the source agent serves a snapshot as a node
//! certified by it, and a client dials with a node certificate of its own,
//! applying the rule the destination's verifier applies (#313): the chain to
//! the cluster CA plus the expected source SPIFFE id, ignoring key usage and
//! hostname, because a node certificate is issued for client authentication
//! only and carries no address.

use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use http_body_util::{BodyExt, Empty};
use hyper::body::Bytes;
use hyper_util::rt::TokioIo;
use rcgen::{
    BasicConstraints, CertificateParams, DnType, ExtendedKeyUsagePurpose, IsCa, Issuer, KeyPair,
    KeyUsagePurpose, SanType,
};
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use spark_pulse_agent::executor::serve::{
    node_of_certificate,
    ticket::{self, Claims},
    Identity, Limits, Serves,
};
use spark_pulse_agent::proto::ServeSnapshot;

const KEY: &[u8] = b"a-per-serve-random-key-0123456789";
const REPO_PATH: &str = "~/.cache/huggingface/hub/models--o--n";
const REV: &str = "rev0";

struct Pki {
    cert_pem: String,
    der: Vec<u8>,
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
            der: cert.der().to_vec(),
            params,
            key,
        }
    }

    /// A node certificate: client auth only, a SPIFFE URI and no address.
    fn node(&self, id: &str) -> (String, String) {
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
        (cert.pem(), key.serialize_pem())
    }
}

fn identity(pki: &Pki, id: &str) -> Identity {
    let (certificate_pem, key_pem) = pki.node(id);
    Identity {
        node_id: id.into(),
        certificate_pem: certificate_pem.into_bytes(),
        key_pem: key_pem.into_bytes(),
        trust_bundle_pem: pki.cert_pem.clone().into_bytes(),
    }
}

/// `<hub>/models--o--n/snapshots/rev0/{a.json, sub/w.bin}` as links into the
/// repository's own blobs, as a download leaves them.
fn snapshot(root: &Path) -> (PathBuf, Vec<u8>, Vec<u8>) {
    let repo = root.join("hub/models--o--n");
    let dir = repo.join("snapshots").join(REV);
    std::fs::create_dir_all(dir.join("sub")).unwrap();
    std::fs::create_dir_all(repo.join("blobs")).unwrap();
    let a = b"{\"config\":true}".to_vec();
    let w: Vec<u8> = (0..3_000_000_u32).map(|i| (i % 253) as u8).collect();
    std::fs::write(repo.join("blobs/aaaa"), &a).unwrap();
    std::fs::write(repo.join("blobs/wwww"), &w).unwrap();
    symlink("../../blobs/aaaa", dir.join("a.json")).unwrap();
    symlink("../../../blobs/wwww", dir.join("sub/w.bin")).unwrap();
    (repo, a, w)
}

fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64
}

fn claims(dest: &str, files: &[&str]) -> Claims {
    let files: Vec<String> = files.iter().map(|f| f.to_string()).collect();
    Claims {
        dest: dest.into(),
        src: "src".into(),
        repo_path: REPO_PATH.into(),
        revision: REV.into(),
        files_sha256: ticket::files_hash(&files),
        files,
        expires: now() + 600,
        nonce: "nonce-1".into(),
    }
}

/// The destination's rule: chain to the cluster CA and the expected source id.
#[derive(Debug)]
struct PeerVerifier {
    ca: Vec<u8>,
    expected: String,
    provider: Arc<rustls::crypto::CryptoProvider>,
}

impl ServerCertVerifier for PeerVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _name: &ServerName<'_>,
        _ocsp: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        let (_, leaf) = x509_parser::parse_x509_certificate(end_entity.as_ref())
            .map_err(|_| rustls::Error::General("unparseable certificate".into()))?;
        let (_, ca) = x509_parser::parse_x509_certificate(&self.ca).unwrap();
        leaf.verify_signature(Some(ca.public_key()))
            .map_err(|_| rustls::Error::General("not issued by the cluster CA".into()))?;
        if node_of_certificate(end_entity.as_ref()).as_deref() != Some(self.expected.as_str()) {
            return Err(rustls::Error::General("not the expected source".into()));
        }
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}

/// One request as `client` (a node certificate), returning status, the named
/// reason and the body.
async fn get(
    port: u32,
    ca: &Pki,
    client: &(String, String),
    ticket: &str,
    path: &str,
    range: Option<&str>,
) -> Result<(u16, String, Vec<u8>), String> {
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let chain: Vec<CertificateDer<'static>> = CertificateDer::pem_slice_iter(client.0.as_bytes())
        .collect::<Result<_, _>>()
        .unwrap();
    let key = PrivateKeyDer::from_pem_slice(client.1.as_bytes()).unwrap();
    let config = rustls::ClientConfig::builder_with_provider(Arc::clone(&provider))
        .with_safe_default_protocol_versions()
        .unwrap()
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(PeerVerifier {
            ca: ca.der.clone(),
            expected: "src".into(),
            provider,
        }))
        .with_client_auth_cert(chain, key)
        .unwrap();
    let tcp = tokio::net::TcpStream::connect(("127.0.0.1", port as u16))
        .await
        .map_err(|e| format!("connect: {e}"))?;
    let tls = tokio_rustls::TlsConnector::from(Arc::new(config))
        .connect(ServerName::try_from("localhost").unwrap(), tcp)
        .await
        .map_err(|e| format!("tls: {e}"))?;
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(tls))
        .await
        .map_err(|e| format!("http: {e}"))?;
    tokio::spawn(connection);
    let mut request = hyper::Request::builder()
        .uri(format!("/v1/read/{path}"))
        .header("host", "peer")
        .header("x-snapshot-ticket", ticket);
    if let Some(range) = range {
        request = request.header("range", range);
    }
    let response = sender
        .send_request(request.body(Empty::<Bytes>::new()).unwrap())
        .await
        .map_err(|e| format!("request: {e}"))?;
    let status = response.status().as_u16();
    let reason = response
        .headers()
        .get("x-refusal")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    let body = response
        .into_body()
        .collect()
        .await
        .map_err(|e| format!("body: {e}"))?
        .to_bytes()
        .to_vec();
    Ok((status, reason, body))
}

struct Fixture {
    _dir: tempfile::TempDir,
    pki: Pki,
    serves: Serves,
    served: spark_pulse_agent::proto::SnapshotServed,
    a: Vec<u8>,
    w: Vec<u8>,
}

async fn fixture(files_in_ticket: &[&str], ttl: u32) -> (Fixture, String) {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let dir = tempfile::tempdir().unwrap();
    let (repo, a, w) = snapshot(dir.path());
    let pki = Pki::new("cluster-ca");
    let serves = Serves::default();
    // The repo is named by its absolute path here; the ticket carries the same
    // string the serve was started with.
    let repo_path = repo.to_string_lossy().to_string();
    let served = serves
        .start_with(
            &ServeSnapshot {
                repo_path: repo_path.clone(),
                revision: REV.into(),
                bind_addresses: vec!["127.0.0.1".into()],
                ticket_verifier: KEY.to_vec(),
                ttl_seconds: ttl,
            },
            identity(&pki, "src"),
            now,
            Duration::from_millis(200),
        )
        .await
        .unwrap();
    let mut c = claims("dest", files_in_ticket);
    c.repo_path = repo_path;
    let ticket = ticket::encode(KEY, &c);
    (
        Fixture {
            _dir: dir,
            pki,
            serves,
            served,
            a,
            w,
        },
        ticket,
    )
}

async fn closed(port: u32) -> bool {
    for _ in 0..50 {
        if tokio::net::TcpStream::connect(("127.0.0.1", port as u16))
            .await
            .is_err()
        {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    false
}

#[tokio::test]
async fn a_peer_with_a_valid_ticket_reads_exactly_the_listed_files() {
    let (f, ticket) = fixture(&["a.json", "sub/w.bin"], 60).await;
    let dest = f.pki.node("dest");
    let port = f.served.port;

    let (status, _, body) = get(port, &f.pki, &dest, &ticket, "a.json", None)
        .await
        .unwrap();
    assert_eq!((status, body), (200, f.a.clone()));

    // A ranged read of the big file, in two parts, as a resuming peer would.
    let split = 1_000_000;
    let (status, _, tail) = get(
        port,
        &f.pki,
        &dest,
        &ticket,
        "sub%2Fw.bin".replace("%2F", "/").as_str(),
        Some(&format!("bytes={split}-")),
    )
    .await
    .unwrap();
    assert_eq!(status, 206);
    assert_eq!(tail, f.w[split..]);
    let (status, _, head) = get(
        port,
        &f.pki,
        &dest,
        &ticket,
        "sub/w.bin",
        Some(&format!("bytes=0-{}", split - 1)),
    )
    .await
    .unwrap();
    assert_eq!(status, 206);
    assert_eq!(head, f.w[..split]);

    // Every listed file has been read: the port closes, and the serve is gone.
    assert!(
        closed(port).await,
        "the port must close once the set is read"
    );
    // The response in flight drains, then the serve is forgotten.
    for _ in 0..50 {
        if f.serves.count() == 0 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    assert_eq!(f.serves.count(), 0);
}

#[tokio::test]
async fn any_other_path_is_refused_with_its_reason() {
    let (f, ticket) = fixture(&["a.json"], 60).await;
    let dest = f.pki.node("dest");
    for path in [
        "sub/w.bin",
        "../../etc/passwd",
        "a.json/../sub/w.bin",
        "nothing",
    ] {
        let (status, reason, body) = get(f.served.port, &f.pki, &dest, &ticket, path, None)
            .await
            .unwrap();
        assert_eq!(status, 403, "{path}");
        assert_eq!(reason, "path is not in the ticket's file list", "{path}");
        assert!(body.len() < 100);
    }
    f.serves.stop(&f.served.serve_id).await;
}

#[tokio::test]
async fn an_expired_a_tampered_and_a_foreign_ticket_are_each_named() {
    let (f, _) = fixture(&["a.json"], 60).await;
    let dest = f.pki.node("dest");
    let port = f.served.port;
    let repo_path = f
        ._dir
        .path()
        .join("hub/models--o--n")
        .to_string_lossy()
        .to_string();
    let mk = |edit: &dyn Fn(&mut Claims)| {
        let mut c = claims("dest", &["a.json"]);
        c.repo_path = repo_path.clone();
        edit(&mut c);
        ticket::encode(KEY, &c)
    };

    let expired = mk(&|c| c.expires = now() - 5);
    let (status, reason, _) = get(port, &f.pki, &dest, &expired, "a.json", None)
        .await
        .unwrap();
    assert_eq!((status, reason.as_str()), (401, "ticket expired"));

    let other_source = mk(&|c| c.src = "elsewhere".into());
    let (status, reason, _) = get(port, &f.pki, &dest, &other_source, "a.json", None)
        .await
        .unwrap();
    assert_eq!(
        (status, reason.as_str()),
        (403, "ticket is for another source node")
    );

    // Signed with some other key: the signature does not match.
    let mut c = claims("dest", &["a.json"]);
    c.repo_path = repo_path.clone();
    let forged = ticket::encode(b"a-different-key-entirely-0123456", &c);
    let (status, reason, _) = get(port, &f.pki, &dest, &forged, "a.json", None)
        .await
        .unwrap();
    assert_eq!(
        (status, reason.as_str()),
        (401, "ticket signature does not match")
    );

    // A list edited after signing: the claims no longer match their MAC.
    let valid = mk(&|_| {});
    let (head, rest) = valid.split_once('.').unwrap();
    let (body, tag) = rest.split_once('.').unwrap();
    use base64::Engine as _;
    let engine = base64::engine::general_purpose::URL_SAFE_NO_PAD;
    let mut decoded: serde_json::Value =
        serde_json::from_slice(&engine.decode(body).unwrap()).unwrap();
    decoded["files"] = serde_json::json!(["a.json", "sub/w.bin"]);
    let tampered = format!(
        "{head}.{}.{tag}",
        engine.encode(serde_json::to_vec(&decoded).unwrap())
    );
    let (status, reason, _) = get(port, &f.pki, &dest, &tampered, "sub/w.bin", None)
        .await
        .unwrap();
    assert_eq!(
        (status, reason.as_str()),
        (401, "ticket signature does not match")
    );

    let (status, reason, _) = get(port, &f.pki, &dest, "garbage", "a.json", None)
        .await
        .unwrap();
    assert_eq!(status, 401);
    assert!(reason.starts_with("malformed ticket"), "{reason}");
    f.serves.stop(&f.served.serve_id).await;
}

#[tokio::test]
async fn a_replayed_ticket_is_refused_by_name() {
    // A two-file set so the listener is still up after the first is read.
    let (f, ticket) = fixture(&["a.json", "sub/w.bin"], 60).await;
    let dest = f.pki.node("dest");
    let (status, _, _) = get(f.served.port, &f.pki, &dest, &ticket, "a.json", None)
        .await
        .unwrap();
    assert_eq!(status, 200);
    let (status, reason, _) = get(f.served.port, &f.pki, &dest, &ticket, "a.json", None)
        .await
        .unwrap();
    assert_eq!(
        (status, reason.as_str()),
        (410, "ticket already used: its file set has been read")
    );
    f.serves.stop(&f.served.serve_id).await;
}

#[tokio::test]
async fn a_certificate_for_another_node_is_refused_by_name() {
    let (f, ticket) = fixture(&["a.json"], 60).await;
    let impostor = f.pki.node("someone-else");
    let (status, reason, _) = get(f.served.port, &f.pki, &impostor, &ticket, "a.json", None)
        .await
        .unwrap();
    assert_eq!(
        (status, reason.as_str()),
        (
            403,
            "client certificate is not the ticket's destination node"
        )
    );
    f.serves.stop(&f.served.serve_id).await;
}

#[tokio::test]
async fn a_certificate_from_another_ca_never_completes_the_handshake() {
    let (f, ticket) = fixture(&["a.json"], 60).await;
    let other_ca = Pki::new("some-other-cluster");
    let foreign = other_ca.node("dest");
    let outcome = get(f.served.port, &f.pki, &foreign, &ticket, "a.json", None).await;
    assert!(outcome.is_err(), "{outcome:?}");
    f.serves.stop(&f.served.serve_id).await;
}

#[tokio::test]
async fn the_port_closes_on_stop_and_on_expiry() {
    let (f, _) = fixture(&["a.json"], 60).await;
    let port = f.served.port;
    assert!(tokio::net::TcpStream::connect(("127.0.0.1", port as u16))
        .await
        .is_ok());
    assert!(f.serves.stop(&f.served.serve_id).await);
    assert!(closed(port).await);
    assert!(
        !f.serves.stop(&f.served.serve_id).await,
        "stopping twice is not an error"
    );

    let (g, _) = fixture(&["a.json"], 1).await;
    assert!(
        closed(g.served.port).await,
        "a one-second serve is gone in a few"
    );
    assert_eq!(g.serves.count(), 0);
}

#[tokio::test]
async fn nothing_listens_on_every_interface_and_a_snapshot_must_exist() {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let dir = tempfile::tempdir().unwrap();
    let (repo, _, _) = snapshot(dir.path());
    let pki = Pki::new("ca");
    let serves = Serves::default();
    let request = |addresses: Vec<&str>, repo: &Path, revision: &str| ServeSnapshot {
        repo_path: repo.to_string_lossy().to_string(),
        revision: revision.into(),
        bind_addresses: addresses.into_iter().map(String::from).collect(),
        ticket_verifier: KEY.to_vec(),
        ttl_seconds: 60,
    };
    for bad in [
        vec![],
        vec!["0.0.0.0"],
        vec!["::"],
        vec!["127.0.0.1", "0.0.0.0"],
    ] {
        let error = serves
            .start(&request(bad.clone(), &repo, REV), identity(&pki, "src"))
            .await
            .unwrap_err();
        assert_eq!(error.kind, "ValueError", "{bad:?}");
    }
    let error = serves
        .start(
            &request(vec!["127.0.0.1"], &repo, "no-such-revision"),
            identity(&pki, "src"),
        )
        .await
        .unwrap_err();
    assert_eq!(error.kind, "FileNotFoundError");
    let mut long = request(vec!["127.0.0.1"], &repo, REV);
    long.ttl_seconds = 901;
    assert!(serves.start(&long, identity(&pki, "src")).await.is_err());
    assert_eq!(serves.count(), 0, "a refused serve leaves nothing open");
}

/// A reader that stops after `take` bytes of a body, as a dropped connection does.
async fn get_partial(
    port: u32,
    ca: &Pki,
    client: &(String, String),
    ticket: &str,
    path: &str,
    take: usize,
) {
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let chain: Vec<CertificateDer<'static>> = CertificateDer::pem_slice_iter(client.0.as_bytes())
        .collect::<Result<_, _>>()
        .unwrap();
    let key = PrivateKeyDer::from_pem_slice(client.1.as_bytes()).unwrap();
    let config = rustls::ClientConfig::builder_with_provider(Arc::clone(&provider))
        .with_safe_default_protocol_versions()
        .unwrap()
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(PeerVerifier {
            ca: ca.der.clone(),
            expected: "src".into(),
            provider,
        }))
        .with_client_auth_cert(chain, key)
        .unwrap();
    let tcp = tokio::net::TcpStream::connect(("127.0.0.1", port as u16))
        .await
        .unwrap();
    let tls = tokio_rustls::TlsConnector::from(Arc::new(config))
        .connect(ServerName::try_from("localhost").unwrap(), tcp)
        .await
        .unwrap();
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(tls))
        .await
        .unwrap();
    tokio::spawn(connection);
    let request = hyper::Request::builder()
        .uri(format!("/v1/read/{path}"))
        .header("host", "peer")
        .header("x-snapshot-ticket", ticket)
        .body(Empty::<Bytes>::new())
        .unwrap();
    let response = sender.send_request(request).await.unwrap();
    let mut body = response.into_body();
    let mut got = 0;
    while got < take {
        match body.frame().await {
            Some(Ok(frame)) => got += frame.data_ref().map_or(0, |d| d.len()),
            _ => break,
        }
    }
    // Dropping `body` and `sender` here closes the connection mid-response.
}

#[tokio::test]
async fn a_file_cut_off_mid_body_can_be_read_again_from_where_it_stopped() {
    let (mut f, ticket) = fixture(&["sub/w.bin"], 60).await;
    // Larger than any socket buffer, so the cut is felt by the sender.
    let big: Vec<u8> = (0..96_000_000_u32).map(|i| (i % 251) as u8).collect();
    std::fs::write(f._dir.path().join("hub/models--o--n/blobs/wwww"), &big).unwrap();
    f.w = big;
    let dest = f.pki.node("dest");
    let port = f.served.port;
    get_partial(port, &f.pki, &dest, &ticket, "sub/w.bin", 100_000).await;
    tokio::time::sleep(Duration::from_millis(300)).await;
    // Not spent: the peer reconnects and asks for the rest.
    let at = 100_000;
    let (status, reason, tail) = get(
        port,
        &f.pki,
        &dest,
        &ticket,
        "sub/w.bin",
        Some(&format!("bytes={at}-")),
    )
    .await
    .unwrap();
    assert_eq!((status, reason.as_str()), (206, ""), "{reason}");
    assert_eq!(tail, f.w[at..]);
    f.serves.stop(&f.served.serve_id).await;
}

#[tokio::test]
async fn an_empty_file_is_done_once_it_is_served() {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let dir = tempfile::tempdir().unwrap();
    let (repo, _, _) = snapshot(dir.path());
    std::fs::write(repo.join("blobs/empty"), b"").unwrap();
    symlink(
        "../../blobs/empty",
        repo.join("snapshots").join(REV).join("empty.txt"),
    )
    .unwrap();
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
            identity(&pki, "src"),
            now,
            Duration::from_millis(200),
        )
        .await
        .unwrap();
    let mut c = claims("dest", &["empty.txt"]);
    c.repo_path = repo_path;
    let ticket = ticket::encode(KEY, &c);
    let dest = pki.node("dest");
    let (status, _, body) = get(served.port, &pki, &dest, &ticket, "empty.txt", None)
        .await
        .unwrap();
    assert_eq!((status, body.len()), (200, 0));
    assert!(closed(served.port).await, "the only file was delivered");
}

#[tokio::test]
async fn many_idle_connections_are_capped_and_then_time_out() {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let dir = tempfile::tempdir().unwrap();
    let (repo, _, _) = snapshot(dir.path());
    let pki = Pki::new("cluster-ca");
    let serves = Serves::with_limits(Limits {
        max_connections: 4,
        max_handshakes: 4,
        handshake: Duration::from_millis(600),
        header: Duration::from_millis(600),
        idle: Duration::from_millis(600),
    });
    let served = serves
        .start_with(
            &ServeSnapshot {
                repo_path: repo.to_string_lossy().to_string(),
                revision: REV.into(),
                bind_addresses: vec!["127.0.0.1".into()],
                ticket_verifier: KEY.to_vec(),
                ttl_seconds: 60,
            },
            identity(&pki, "src"),
            now,
            Duration::from_millis(200),
        )
        .await
        .unwrap();
    // Sixty connects that never say anything.
    let mut idle = Vec::new();
    for _ in 0..60 {
        idle.push(
            tokio::net::TcpStream::connect(("127.0.0.1", served.port as u16))
                .await
                .unwrap(),
        );
    }
    // Everything past the cap was dropped at accept: the peer sees EOF at once.
    let mut dropped = 0;
    for stream in idle.iter_mut() {
        let mut byte = [0_u8; 1];
        if let Ok(Ok(0)) = tokio::time::timeout(
            Duration::from_millis(100),
            tokio::io::AsyncReadExt::read(stream, &mut byte),
        )
        .await
        {
            dropped += 1;
        }
    }
    assert!(
        dropped >= 50,
        "{dropped} connections were dropped at accept"
    );
    // The held ones are cut off by the handshake timeout, freeing the slots.
    tokio::time::sleep(Duration::from_millis(900)).await;
    let mut gone = 0;
    for stream in idle.iter_mut() {
        let mut byte = [0_u8; 1];
        if let Ok(Ok(0)) = tokio::time::timeout(
            Duration::from_millis(200),
            tokio::io::AsyncReadExt::read(stream, &mut byte),
        )
        .await
        {
            gone += 1;
        }
    }
    assert_eq!(gone, 60);
    serves.stop(&served.serve_id).await;
}

#[tokio::test]
async fn a_repository_outside_a_models_directory_is_refused() {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let dir = tempfile::tempdir().unwrap();
    let (repo, _, _) = snapshot(dir.path());
    let pki = Pki::new("cluster-ca");
    let serves = Serves::default();
    let renamed = repo.parent().unwrap().join("anything");
    std::fs::rename(&repo, &renamed).unwrap();
    let request = |path: &Path, revision: &str| ServeSnapshot {
        repo_path: path.to_string_lossy().to_string(),
        revision: revision.into(),
        bind_addresses: vec!["127.0.0.1".into()],
        ticket_verifier: KEY.to_vec(),
        ttl_seconds: 60,
    };
    assert!(serves
        .start(&request(&renamed, REV), identity(&pki, "src"))
        .await
        .is_err());
    for bad in ["..", ".", "a/b", ""] {
        assert!(serves
            .start(&request(&repo, bad), identity(&pki, "src"))
            .await
            .is_err());
    }
}
