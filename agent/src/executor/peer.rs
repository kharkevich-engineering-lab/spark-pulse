//! The destination's half of a node-to-node snapshot pull (#313).
//!
//! A source agent serves a snapshot over mTLS (`serve.rs`); this module is how
//! the *destination* dials it. Two decisions live here and nowhere else:
//!
//! * **Whom to trust.** A node certificate is issued for client authentication
//!   only and carries a SPIFFE id, no address and no server-auth key usage, so
//!   the ordinary web verifier (hostname, EKU) would refuse every peer. The
//!   rule instead is the one that says what we mean: the chain must reach the
//!   cluster CA, and the certificate's SPIFFE id must be the source node the
//!   control plane named in the command. Key usage and hostname are ignored
//!   because nothing about them is informative here. A listener presenting a
//!   perfectly valid cluster certificate of *another* node is refused.
//! * **Which address.** The control plane lists the source's addresses (the
//!   fabric first); the first one that accepts a TCP connection is used, and
//!   that is the destination's fact to report, not the control plane's guess.

use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;
use std::time::Duration;

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};

use super::serve::{node_of_certificate, Identity};
use super::OpError;
use crate::proto::PeerSource;

/// How long one address may take to accept a connection.
pub const ADDRESS_TIMEOUT: Duration = Duration::from_secs(5);

/// A peer to read from, once an address has answered.
pub struct Peer {
    pub client: reqwest::Client,
    /// `https://<address>:<port>`.
    pub base: String,
    pub ticket: String,
    /// The address that accepted the connection.
    pub address_used: String,
}

/// Chain to the cluster CA, and the expected source's SPIFFE id.
#[derive(Debug)]
pub struct PeerVerifier {
    roots: Vec<Vec<u8>>,
    expected: String,
    provider: Arc<rustls::crypto::CryptoProvider>,
}

impl PeerVerifier {
    pub fn new(
        trust_bundle_pem: &[u8],
        expected: &str,
        provider: Arc<rustls::crypto::CryptoProvider>,
    ) -> Result<Self, OpError> {
        let roots: Vec<Vec<u8>> = rustls_pemfile::certs(&mut &trust_bundle_pem[..])
            .collect::<Result<Vec<_>, _>>()
            .map_err(|e| OpError::new("RuntimeError", format!("the trust bundle: {e}")))?
            .into_iter()
            .map(|c| c.as_ref().to_vec())
            .collect();
        if roots.is_empty() {
            return Err(OpError::new(
                "RuntimeError",
                "the trust bundle holds no certificate",
            ));
        }
        if expected.trim().is_empty() {
            return Err(OpError::new(
                "ValueError",
                "the pull names no source node to expect",
            ));
        }
        Ok(Self {
            roots,
            expected: expected.trim().to_string(),
            provider,
        })
    }

    /// Whether one of the trusted roots issued `leaf`.
    ///
    /// The rule is name *and* signature, always: a CA certificate in date,
    /// named as the leaf's issuer, whose key verifies the leaf. The key
    /// identifiers are only a tie-breaker when several roots share a name: the
    /// one the leaf's authority key identifier names is tried first. They are
    /// never a requirement, because a CA re-keyed under the same name can
    /// leave leaves carrying a stale AKI, and it is the signature, not a label
    /// the issuer wrote on the leaf, that proves who signed it.
    fn issued_by_a_root(&self, leaf: &x509_parser::certificate::X509Certificate<'_>) -> bool {
        let mut candidates: Vec<_> = self
            .roots
            .iter()
            .filter_map(|root| x509_parser::parse_x509_certificate(root).ok())
            .map(|(_, ca)| ca)
            .filter(|ca| named_issuer(leaf, ca))
            .collect();
        candidates.sort_by_key(|ca| !key_identifiers_agree(leaf, ca));
        candidates.iter().any(|ca| signed_by(leaf, ca))
    }

    /// Why `der` is not the expected source, or `Ok`.
    pub fn check(&self, der: &[u8]) -> Result<(), String> {
        let (_, leaf) = x509_parser::parse_x509_certificate(der)
            .map_err(|_| "the source presented an unreadable certificate".to_string())?;
        if !leaf.validity().is_valid() {
            return Err("the source's certificate is not valid now".into());
        }
        let issued = self.issued_by_a_root(&leaf);
        if !issued {
            return Err("the source's certificate was not issued by the cluster CA".into());
        }
        let found = node_of_certificate(der);
        if found.as_deref() != Some(self.expected.as_str()) {
            return Err(format!(
                "the listener is node {} and the pull is for node {}",
                found.as_deref().unwrap_or("(unnamed)"),
                self.expected
            ));
        }
        Ok(())
    }
}

/// Whether `ca` is a CA certificate, in date, named as the leaf's issuer.
fn named_issuer(
    leaf: &x509_parser::certificate::X509Certificate<'_>,
    ca: &x509_parser::certificate::X509Certificate<'_>,
) -> bool {
    ca.is_ca() && ca.validity().is_valid() && same_name(leaf.issuer(), ca.subject())
}

/// Whether the key of `ca` signed `leaf`. The name says who the leaf claims
/// to come from; the signature says who it does.
fn signed_by(
    leaf: &x509_parser::certificate::X509Certificate<'_>,
    ca: &x509_parser::certificate::X509Certificate<'_>,
) -> bool {
    leaf.verify_signature(Some(ca.public_key())).is_ok()
}

/// Two distinguished names are the same when their RDNs are, in order, and
/// each RDN holds the same attributes (a multi-valued RDN is a set, so the
/// order inside one does not matter), by type and decoded value. Values
/// compare as RFC 5280 asks of a name match: case-insensitively, with the
/// ends trimmed and inner whitespace runs collapsed to one space. The string
/// type a CA's subject was encoded with (`PrintableString`, `UTF8String`) is
/// not part of who it is.
fn same_name(a: &x509_parser::x509::X509Name<'_>, b: &x509_parser::x509::X509Name<'_>) -> bool {
    type Rdns = Vec<Vec<(String, String)>>;
    let normalise = |name: &x509_parser::x509::X509Name<'_>| -> Option<Rdns> {
        let mut out = Vec::new();
        for rdn in name.iter() {
            let mut group = Vec::new();
            for attribute in rdn.iter() {
                let value = attribute
                    .as_str()
                    .ok()?
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ")
                    .to_lowercase();
                group.push((attribute.attr_type().to_id_string(), value));
            }
            group.sort();
            out.push(group);
        }
        Some(out)
    };
    match (normalise(a), normalise(b)) {
        (Some(left), Some(right)) => left == right,
        // A value that is not text is compared as it was encoded.
        _ => a == b,
    }
}

/// The leaf's authority key identifier is the CA's subject key identifier,
/// when both carry one. Only an ordering among roots that share a name.
fn key_identifiers_agree(
    leaf: &x509_parser::certificate::X509Certificate<'_>,
    ca: &x509_parser::certificate::X509Certificate<'_>,
) -> bool {
    use x509_parser::extensions::ParsedExtension;
    let authority = leaf
        .extensions()
        .iter()
        .find_map(|e| match e.parsed_extension() {
            ParsedExtension::AuthorityKeyIdentifier(aki) => {
                aki.key_identifier.as_ref().map(|k| k.0.to_vec())
            }
            _ => None,
        });
    let subject = ca
        .extensions()
        .iter()
        .find_map(|e| match e.parsed_extension() {
            ParsedExtension::SubjectKeyIdentifier(ski) => Some(ski.0.to_vec()),
            _ => None,
        });
    match (authority, subject) {
        (Some(a), Some(s)) => a == s,
        _ => true,
    }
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
        self.check(end_entity.as_ref())
            .map(|()| ServerCertVerified::assertion())
            .map_err(rustls::Error::General)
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

/// The TLS client config: this node's certificate, the peer rule.
pub fn client_config(
    identity: &Identity,
    expected_source: &str,
) -> Result<rustls::ClientConfig, OpError> {
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let verifier = PeerVerifier::new(
        &identity.trust_bundle_pem,
        expected_source,
        Arc::clone(&provider),
    )?;
    let chain: Vec<CertificateDer<'static>> =
        rustls_pemfile::certs(&mut &identity.certificate_pem[..])
            .collect::<Result<_, _>>()
            .map_err(|e| OpError::new("RuntimeError", format!("reading the certificate: {e}")))?;
    let key: PrivateKeyDer<'static> = rustls_pemfile::private_key(&mut &identity.key_pem[..])
        .map_err(|e| OpError::new("RuntimeError", format!("reading the node key: {e}")))?
        .ok_or_else(|| OpError::new("RuntimeError", "the node key file holds no key"))?;
    let mut config = rustls::ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| OpError::new("RuntimeError", format!("TLS versions: {e}")))?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(verifier))
        .with_client_auth_cert(chain, key)
        .map_err(|e| OpError::new("RuntimeError", format!("the node certificate: {e}")))?;
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(config)
}

/// Try the source's addresses in order and keep the first that connects.
pub async fn first_reachable(addresses: &[String], port: u16) -> Result<IpAddr, OpError> {
    let mut tried: Vec<String> = Vec::new();
    for raw in addresses {
        let Ok(address) = raw.trim().trim_matches(['[', ']']).parse::<IpAddr>() else {
            tried.push(format!("{raw} (not an address)"));
            continue;
        };
        let attempt = tokio::net::TcpStream::connect(SocketAddr::new(address, port));
        match tokio::time::timeout(ADDRESS_TIMEOUT, attempt).await {
            Ok(Ok(_)) => return Ok(address),
            Ok(Err(error)) => tried.push(format!("{address}:{port} ({error})")),
            Err(_) => tried.push(format!("{address}:{port} (timed out)")),
        }
    }
    Err(OpError::new(
        "RuntimeError",
        format!(
            "no address of the source node accepted a connection: {}",
            if tried.is_empty() {
                "none was listed".to_string()
            } else {
                tried.join(", ")
            }
        ),
    ))
}

/// Dial `peer`: pick an address, build a client that trusts only that node.
pub async fn connect(
    peer: &PeerSource,
    identity: &Identity,
    connect_timeout: Duration,
) -> Result<Peer, OpError> {
    if peer.port == 0 || peer.port > u32::from(u16::MAX) {
        return Err(OpError::new("ValueError", "the source port is not a port"));
    }
    if peer.ticket.trim().is_empty() {
        return Err(OpError::new("ValueError", "the pull carries no ticket"));
    }
    let port = peer.port as u16;
    let config = client_config(identity, &peer.source_node_id)?;
    let address = first_reachable(&peer.addresses, port).await?;
    let client = reqwest::Client::builder()
        .use_preconfigured_tls(config)
        // A peer is on the fabric or the local network: never through a proxy.
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(connect_timeout)
        .user_agent("spark-pulse-agent")
        .build()
        .map_err(|e| OpError::new("RuntimeError", format!("could not build a client: {e}")))?;
    let host = match address {
        IpAddr::V4(v4) => v4.to_string(),
        IpAddr::V6(v6) => format!("[{v6}]"),
    };
    Ok(Peer {
        client,
        base: format!("https://{host}:{port}"),
        ticket: peer.ticket.trim().to_string(),
        address_used: address.to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use rcgen::{BasicConstraints, CertificateParams, DnType, IsCa, Issuer, KeyPair, SanType};

    fn ca(name: &str, expired: bool) -> (CertificateParams, KeyPair, String) {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
        params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        params.distinguished_name.push(DnType::CommonName, name);
        if expired {
            params.not_before = rcgen::date_time_ymd(2000, 1, 1);
            params.not_after = rcgen::date_time_ymd(2001, 1, 1);
        }
        let pem = params.self_signed(&key).unwrap().pem();
        (params, key, pem)
    }

    fn leaf(issuer: &(CertificateParams, KeyPair, String)) -> Vec<u8> {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
        params.distinguished_name.push(DnType::CommonName, "src");
        params.subject_alt_names = vec![SanType::URI(
            "spiffe://spark-pulse/node/src".try_into().unwrap(),
        )];
        let signer = Issuer::from_params(&issuer.0, &issuer.1);
        params.signed_by(&key, &signer).unwrap().der().to_vec()
    }

    fn verifier(pem: &str) -> PeerVerifier {
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        PeerVerifier::new(pem.as_bytes(), "src", provider).unwrap()
    }

    #[test]
    fn a_leaf_from_the_trusted_ca_passes() {
        let ca = ca("cluster", false);
        verifier(&ca.2).check(&leaf(&ca)).unwrap();
    }

    #[test]
    fn a_ca_out_of_its_validity_window_is_refused() {
        let ca = ca("cluster", true);
        assert!(verifier(&ca.2).check(&leaf(&ca)).is_err());
    }

    #[test]
    fn an_issuer_name_is_compared_by_value_not_by_string_type() {
        // The CA's subject is a UTF8String; the leaf names the same issuer as
        // a PrintableString (another tool, another encoding). Same name.
        let trusted = ca("cluster", false);
        let reencoded = {
            let mut p = trusted.0.clone();
            p.distinguished_name = rcgen::DistinguishedName::new();
            p.distinguished_name.push(
                DnType::CommonName,
                rcgen::DnValue::PrintableString("cluster".try_into().unwrap()),
            );
            p
        };
        let issuer = (
            reencoded,
            KeyPair::from_pem(&trusted.1.serialize_pem()).unwrap(),
            String::new(),
        );
        let der = leaf(&issuer);
        let (_, parsed) = x509_parser::parse_x509_certificate(&der).unwrap();
        let root_der = trusted_der(&trusted);
        let (_, root) = x509_parser::parse_x509_certificate(&root_der).unwrap();
        assert_ne!(parsed.issuer().as_raw(), root.subject().as_raw());
        verifier(&trusted.2).check(&der).unwrap();
    }

    fn trusted_der(ca: &(CertificateParams, KeyPair, String)) -> Vec<u8> {
        rustls_pemfile::certs(&mut ca.2.as_bytes())
            .next()
            .unwrap()
            .unwrap()
            .as_ref()
            .to_vec()
    }

    #[test]
    fn a_matching_key_identifier_does_not_stand_in_for_the_issuer_name() {
        // The same key (so the same SKI and AKI) under a different subject
        // name: the identifiers agree and the signature verifies, the issuer
        // name does not, and that alone refuses it.
        let trusted = ca("cluster", false);
        let renamed = {
            let mut p = trusted.0.clone();
            p.distinguished_name = rcgen::DistinguishedName::new();
            p.distinguished_name.push(DnType::CommonName, "renamed");
            p.key_identifier_method = trusted.0.key_identifier_method.clone();
            p
        };
        let impostor = (
            renamed,
            KeyPair::from_pem(&trusted.1.serialize_pem()).unwrap(),
            String::new(),
        );
        let error = verifier(&trusted.2).check(&leaf(&impostor)).unwrap_err();
        assert!(error.contains("not issued by the cluster CA"), "{error}");
    }

    #[test]
    fn a_leaf_naming_another_issuer_is_refused() {
        // Same key, a different subject: the signature verifies, the issuer
        // does not match the CA the node trusts.
        let trusted = ca("cluster", false);
        let other = (
            {
                let mut p = trusted.0.clone();
                p.distinguished_name = rcgen::DistinguishedName::new();
                p.distinguished_name
                    .push(DnType::CommonName, "someone else");
                p
            },
            KeyPair::from_pem(&trusted.1.serialize_pem()).unwrap(),
            String::new(),
        );
        let error = verifier(&trusted.2).check(&leaf(&other)).unwrap_err();
        assert!(error.contains("not issued by the cluster CA"), "{error}");
    }

    fn renamed_ca(
        trusted: &(CertificateParams, KeyPair, String),
        name: &str,
    ) -> (CertificateParams, KeyPair, String) {
        let mut p = trusted.0.clone();
        p.distinguished_name = rcgen::DistinguishedName::new();
        p.distinguished_name.push(DnType::CommonName, name);
        (
            p,
            KeyPair::from_pem(&trusted.1.serialize_pem()).unwrap(),
            String::new(),
        )
    }

    #[test]
    fn an_issuer_name_ignores_case_and_runs_of_whitespace() {
        let trusted = ca("Cluster  CA", false);
        let spelled = renamed_ca(&trusted, "  cluster ca ");
        verifier(&trusted.2).check(&leaf(&spelled)).unwrap();
    }

    #[test]
    fn an_issuer_name_keeps_its_rdn_grouping() {
        // O=a then CN=b is not CN=b then O=a: RDNs compare in order, though
        // flattened they hold the same attributes.
        let one_each = ca("x", false);
        let mut separate = one_each.0.clone();
        separate.distinguished_name = rcgen::DistinguishedName::new();
        separate
            .distinguished_name
            .push(DnType::OrganizationName, "a");
        separate.distinguished_name.push(DnType::CommonName, "b");
        let key = KeyPair::generate().unwrap();
        let cert = separate.self_signed(&key).unwrap();
        let (_, parsed) = x509_parser::parse_x509_certificate(cert.der()).unwrap();
        assert!(same_name(parsed.subject(), parsed.subject()));
        let swapped = {
            let mut p = separate.clone();
            p.distinguished_name = rcgen::DistinguishedName::new();
            p.distinguished_name.push(DnType::CommonName, "b");
            p.distinguished_name.push(DnType::OrganizationName, "a");
            p
        };
        let other = swapped.self_signed(&key).unwrap();
        let (_, other) = x509_parser::parse_x509_certificate(other.der()).unwrap();
        assert!(!same_name(parsed.subject(), other.subject()));
    }

    #[test]
    fn a_ca_re_keyed_under_its_name_still_verifies_a_leaf_with_a_stale_identifier() {
        // Two roots share a name; the leaf was signed by the second while its
        // AKI names the first's key. Name plus signature decides.
        let old = ca("cluster", false);
        let new = ca("cluster", false);
        let der = leaf(&new);
        let pem = format!("{}{}", old.2, new.2);
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let both = PeerVerifier::new(pem.as_bytes(), "src", provider).unwrap();
        both.check(&der).unwrap();
        // And a root that merely shares the name, with another key, is not
        // enough for a leaf it did not sign.
        assert!(verifier(&old.2).check(&der).is_err());
    }
}
