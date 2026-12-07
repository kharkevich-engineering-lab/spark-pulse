//! Exchange a single-use token for a certificate, once.
//!
//! The three things an installer must deliver to a node are the token, the
//! trust bundle and the bundle's pin. Everything here is about those three and
//! the order they are checked in:
//!
//! 1. **The pin is checked before the bundle is used as a root of trust.** A
//!    substituted bundle is then caught by the node rather than trusted by it.
//!    Checking afterwards would mean the TLS handshake had already succeeded
//!    against an authority we had no reason to believe in.
//! 2. **The pin is checked again against what the server returns.** A control
//!    plane that answers with a different bundle than the one it was reached
//!    over is refused — which is the case a pin exists for.
//!
//! The private key is generated here and stays here; only the CSR is sent.
//! That is the opposite of NVIDIA's `discover-sparks`, which copies one shared
//! private key to every node and thereby makes any single Spark a key to all
//! of them.

use std::time::Duration;

use anyhow::{bail, Context, Result};
use tonic::transport::{Certificate, Channel, ClientTlsConfig};

use crate::facts;
use crate::identity::{self, AgentIdentity, IdentityMeta};
use crate::proto::enrollment_client::EnrollmentClient;
use crate::proto::{EnrollRequest, TrustBundleRequest};
use std::sync::Arc;

/// How long to wait for the control plane to answer the dial.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// And how long for the enrolment itself, which is one CSR signature.
const REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Everything the installer hands over, in one value so none of it can be
/// forgotten at a call site.
pub struct Enrolment<'a> {
    pub target: &'a str,
    pub token: &'a str,
    pub trust_bundle_pem: &'a [u8],
    pub trust_bundle_pin: &'a str,
    pub directory: &'a std::path::Path,
    pub requested_name: &'a str,
    pub docker_version: String,
}

/// Why one enrolment target did not issue.
enum Attempt {
    /// Try the next target: unreachable, or a standby control plane.
    Skip(anyhow::Error),
    /// The control plane failed after redeeming the token and refunded it
    /// (`UNAVAILABLE` from a call that connected): ask this target again once,
    /// then move on, the token being usable at the next one too.
    Refunded(anyhow::Error),
    /// The call may have reached the control plane and been acted on (a
    /// deadline, a cancellation, an unknown error): the same target is asked
    /// once more, and then the transport error is the answer.
    Uncertain(anyhow::Error),
    /// The control plane answered and said no. Final.
    Refused(anyhow::Error),
}

/// A retry was refused after a first attempt failed at the transport: the
/// first error is the one that explains it ("already used" is the retry's own
/// doing), so it leads and the refusal follows.
fn after_retry_refusal(first: anyhow::Error, refusal: anyhow::Error) -> anyhow::Error {
    anyhow::anyhow!("{first:#}; a retry was then refused: {refusal:#}")
}

/// The control plane marked this `UNAVAILABLE` as one where it gave the token
/// back (`x-spark-pulse-refunded`). An unmarked one, after the request went
/// out, may have been acted on.
fn is_refunded(status: &tonic::Status) -> bool {
    status
        .metadata()
        .get("x-spark-pulse-refunded")
        .is_some_and(|value| value == "1")
}

/// What a failed enrolment call means for the next step.
#[derive(Debug, PartialEq, Eq)]
enum Verdict {
    /// Not the leader: the next target may take the token.
    NextTarget,
    /// The server failed and refunded the token: again here once, then on.
    Refunded,
    /// It may have been redeemed and issued (including an unmarked
    /// `UNAVAILABLE`): ask this target again, once, and never another.
    SameTarget,
    /// The control plane said no.
    Final,
}

fn classify(status: &tonic::Status) -> Verdict {
    use tonic::Code::{Cancelled, DeadlineExceeded, Unavailable, Unknown};
    if is_not_leader(status) {
        Verdict::NextTarget
    } else if status.code() == Unavailable && is_refunded(status) {
        Verdict::Refunded
    } else if matches!(
        status.code(),
        DeadlineExceeded | Cancelled | Unknown | Unavailable
    ) {
        Verdict::SameTarget
    } else {
        Verdict::Final
    }
}

/// One enrolment attempt against one target.
async fn enroll_at(
    target: &str,
    request: &Enrolment<'_>,
    csr_pem: &str,
) -> Result<crate::proto::Identity, Attempt> {
    tracing::debug!(target = %target, "dialling the enrolment listener");
    let tls =
        ClientTlsConfig::new().ca_certificate(Certificate::from_pem(request.trust_bundle_pem));
    let channel = Channel::from_shared(format!("https://{target}"))
        .with_context(|| format!("{target} is not a usable target"))
        .and_then(|endpoint| {
            endpoint
                .tls_config(tls)
                .context("configuring TLS for enrolment")
        })
        .map_err(Attempt::Skip)?
        // A deadline, because the alternative is an install that appears to
        // work and never returns. The installer is watching this process; a
        // named failure after ten seconds is worth far more than a hang.
        .connect_timeout(CONNECT_TIMEOUT)
        .timeout(REQUEST_TIMEOUT)
        .connect()
        .await
        .with_context(|| format!("connecting to the enrolment listener at {target}"))
        .map_err(Attempt::Skip)?;
    tracing::debug!("connected; sending the enrolment request");

    EnrollmentClient::new(channel)
        .max_decoding_message_size(crate::session::MAX_MESSAGE_BYTES)
        .max_encoding_message_size(crate::session::MAX_MESSAGE_BYTES)
        .enroll(EnrollRequest {
            token: request.token.to_string(),
            csr_pem: csr_pem.as_bytes().to_vec(),
            requested_name: request.requested_name.to_string(),
            facts: Some(facts::collect(
                request.docker_version.clone(),
                facts::ContainerRuntime::default(),
            )),
        })
        .await
        .map(|response| response.into_inner())
        .map_err(|status| {
            match classify(&status) {
                Verdict::NextTarget => {
                    return Attempt::Skip(anyhow::anyhow!(
                        "{target} did not enrol this node ({}: {}); trying the \
                         next enrolment target",
                        status.code(),
                        status.message()
                    ));
                }
                Verdict::Refunded => {
                    return Attempt::Refunded(anyhow::anyhow!(
                        "{target} could not issue the certificate and refunded the \
                         token ({}: {})",
                        status.code(),
                        status.message()
                    ));
                }
                Verdict::SameTarget => {
                    return Attempt::Uncertain(anyhow::anyhow!(
                        "enrolment at {target} ended without an answer ({}: {})",
                        status.code(),
                        status.message()
                    ));
                }
                Verdict::Final => {}
            }
            // A refused token is the common case and its message is written for
            // an operator ("already used", "expired 42s ago"), so it is carried
            // through rather than replaced with a transport-shaped one.
            Attempt::Refused(anyhow::anyhow!(
                "enrolment was refused: {}",
                status.message()
            ))
        })
}

/// A standby control plane's refusal (`FAILED_PRECONDITION`, "not the leader").
fn is_not_leader(status: &tonic::Status) -> bool {
    status.code() == tonic::Code::FailedPrecondition && status.message() == "not the leader"
}

/// The prefix of a join token: `sp-join-v1.<pin>.<secret>`.
const JOIN_TOKEN_PREFIX: &str = "sp-join-v1.";

/// Split a join token into the CA pin it embeds and its secret. A token that
/// is not in that shape (the SSH installer's) is `None`. Pure.
pub fn split_join_token(token: &str) -> Option<(&str, &str)> {
    let rest = token.trim().strip_prefix(JOIN_TOKEN_PREFIX)?;
    let (pin, secret) = rest.split_once('.')?;
    if pin.is_empty() || secret.is_empty() {
        return None;
    }
    Some((pin, secret))
}

/// The pin to hold a bundle to: `--pin`, or the one a join token embeds. When
/// both exist they must agree. `Ok(None)` when neither was given. Pure.
pub fn resolve_pin(flag: &str, token: &str) -> Result<Option<String>, String> {
    let embedded = split_join_token(token).map(|(pin, _)| pin);
    match (flag.is_empty(), embedded) {
        (false, Some(pin)) if pin != flag => Err(
            "--pin differs from the pin embedded in the join token; refusing to \
             choose between them"
                .to_string(),
        ),
        (false, _) => Ok(Some(flag.to_string())),
        (true, Some(pin)) => Ok(Some(pin.to_string())),
        (true, None) => Ok(None),
    }
}

/// Accepts any server certificate. Used for exactly one call, `GetTrustBundle`,
/// which carries no secret and whose answer is checked against the operator's
/// pin before anything is trusted or sent.
#[derive(Debug)]
struct AcceptAnyServer(Arc<rustls::crypto::CryptoProvider>);

impl rustls::client::danger::ServerCertVerifier for AcceptAnyServer {
    fn verify_server_cert(
        &self,
        _end_entity: &rustls::pki_types::CertificateDer<'_>,
        _intermediates: &[rustls::pki_types::CertificateDer<'_>],
        _server_name: &rustls::pki_types::ServerName<'_>,
        _ocsp: &[u8],
        _now: rustls::pki_types::UnixTime,
    ) -> Result<rustls::client::danger::ServerCertVerified, rustls::Error> {
        Ok(rustls::client::danger::ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &rustls::pki_types::CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(
            message,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &rustls::pki_types::CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(
            message,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        self.0.signature_verification_algorithms.supported_schemes()
    }
}

/// A connector that dials TCP and speaks TLS without verifying the server.
#[derive(Clone)]
struct UnverifiedConnector {
    config: Arc<rustls::ClientConfig>,
}

impl UnverifiedConnector {
    fn new() -> Result<Self> {
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let mut config = rustls::ClientConfig::builder_with_provider(provider.clone())
            .with_safe_default_protocol_versions()
            .context("selecting TLS versions")?
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(AcceptAnyServer(provider)))
            .with_no_client_auth();
        config.alpn_protocols = vec![b"h2".to_vec()];
        Ok(Self {
            config: Arc::new(config),
        })
    }
}

type TlsIo = hyper_util::rt::TokioIo<tokio_rustls::client::TlsStream<tokio::net::TcpStream>>;

impl tower_service::Service<http::Uri> for UnverifiedConnector {
    type Response = TlsIo;
    type Error = std::io::Error;
    type Future =
        std::pin::Pin<Box<dyn std::future::Future<Output = std::io::Result<TlsIo>> + Send>>;

    fn poll_ready(
        &mut self,
        _: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::result::Result<(), Self::Error>> {
        std::task::Poll::Ready(Ok(()))
    }

    fn call(&mut self, uri: http::Uri) -> Self::Future {
        let config = self.config.clone();
        Box::pin(async move {
            let host = uri
                .host()
                .unwrap_or("localhost")
                .trim_matches(['[', ']'])
                .to_string();
            let port = uri.port_u16().unwrap_or(443);
            let tcp = tokio::net::TcpStream::connect((host.as_str(), port)).await?;
            let name = rustls::pki_types::ServerName::try_from(host).unwrap_or_else(|_| {
                rustls::pki_types::ServerName::try_from("localhost").expect("a valid name")
            });
            let tls = tokio_rustls::TlsConnector::from(config)
                .connect(name, tcp)
                .await?;
            Ok(hyper_util::rt::TokioIo::new(tls))
        })
    }
}

/// Fetch the public trust bundle from the enrolment listener and check it
/// against `pin` before returning it.
///
/// The connection verifies nothing and sends no token: whoever answers is not
/// yet trusted. Only a bundle whose SPKI pin equals `pin` is handed back, and
/// the enrolment connection is then verified against it, so a wrong or
/// substituted bundle aborts here, before the token leaves the node.
pub async fn fetch_trust_bundle(targets: &str, pin: &str) -> Result<Vec<u8>> {
    let list = crate::endpoints::parse_list(targets);
    if list.is_empty() {
        bail!("no enrolment target was given");
    }
    let mut last: Option<anyhow::Error> = None;
    for target in &list {
        let attempt = async {
            // `http://` because the TLS is the connector's: tonic refuses an
            // `https` URI it was not itself configured to encrypt.
            let endpoint = tonic::transport::Endpoint::from_shared(format!("http://{target}"))
                .with_context(|| format!("{target} is not a usable target"))?
                .connect_timeout(CONNECT_TIMEOUT)
                .timeout(REQUEST_TIMEOUT);
            let channel = endpoint
                .connect_with_connector(UnverifiedConnector::new()?)
                .await
                .with_context(|| format!("connecting to the enrolment listener at {target}"))?;
            let reply = EnrollmentClient::new(channel)
                .get_trust_bundle(TrustBundleRequest {})
                .await
                .map_err(|status| {
                    anyhow::anyhow!(
                        "{target} did not offer its trust bundle ({}: {})",
                        status.code(),
                        status.message()
                    )
                })?;
            Ok::<_, anyhow::Error>(reply.into_inner().trust_bundle_pem)
        }
        .await;
        // A bundle that does not match the pin is this target's failure, like
        // an unreachable one: the next target may be the right control plane.
        let attempt = attempt.and_then(|bundle| {
            let computed = identity::spki_pin(&bundle)
                .context("computing the pin of the trust bundle the control plane offered")?;
            if computed != pin {
                bail!(
                    "the trust bundle {target} offered does not match --pin; \
                     no token was sent"
                );
            }
            Ok(bundle)
        });
        match attempt {
            Ok(bundle) => return Ok(bundle),
            Err(error) => {
                tracing::warn!(target = %target, "{error:#}");
                last = Some(error);
            }
        }
    }
    Err(last.unwrap_or_else(|| anyhow::anyhow!("no enrolment target answered")))
}

/// Enrol, write the identity out, and return it.
pub async fn enroll(request: Enrolment<'_>) -> Result<AgentIdentity> {
    if !request.trust_bundle_pin.is_empty() {
        let computed = identity::spki_pin(request.trust_bundle_pem)
            .context("computing the pin of the trust bundle we were given")?;
        if computed != request.trust_bundle_pin {
            bail!(
                "the trust bundle does not match the pin it came with; refusing \
                 to enroll against it"
            );
        }
    }

    // A new identity is a new history: no epoch seen yet. Cleared before the
    // token is spent, so a failure here cannot cost an enrolment.
    identity::clear_epoch(request.directory).context("clearing the old epoch")?;

    let pair = identity::build_csr(identity::CSR_COMMON_NAME)?;
    let targets = crate::endpoints::parse_list(request.target);
    let targets = if targets.is_empty() {
        vec![request.target.to_string()]
    } else {
        targets
    };
    let mut last: Option<anyhow::Error> = None;
    let mut issued = None;
    'targets: for target in &targets {
        // The first transport-level failure on this target, kept: a retry that
        // then answers "already used" must not hide what actually went wrong.
        let mut first: Option<anyhow::Error> = None;
        loop {
            match enroll_at(target, &request, &pair.csr_pem).await {
                Ok(identity) => {
                    issued = Some(identity);
                    break 'targets;
                }
                // A standby: the token is unspent, so the next endpoint may
                // take it.
                Err(Attempt::Skip(error)) => {
                    tracing::warn!(target = %target, "{error:#}");
                    last = Some(error);
                    break;
                }
                // Refunded: once more here, then the next target.
                Err(Attempt::Refunded(error)) => {
                    if first.is_some() {
                        tracing::warn!(target = %target, "{error:#}");
                        last = first.take();
                        break;
                    }
                    tracing::warn!(target = %target, "{error:#}; asking once more");
                    first = Some(error);
                }
                // May have been acted on: once more, then stop with the first
                // error named.
                Err(Attempt::Uncertain(error)) => {
                    if let Some(first) = first {
                        return Err(first);
                    }
                    tracing::warn!(target = %target, "{error:#}; asking once more");
                    first = Some(error);
                }
                Err(Attempt::Refused(error)) => {
                    return Err(match first {
                        Some(first) => after_retry_refusal(first, error),
                        None => error,
                    });
                }
            }
        }
    }
    let Some(issued) = issued else {
        return Err(last.unwrap_or_else(|| anyhow::anyhow!("no enrolment target was given")));
    };

    // Recomputed from the bundle we were handed, never taken from the field
    // beside it. `trust_bundle_spki` is the server's *claim* about its own
    // bundle, so comparing that to the installer's pin checks a string against
    // a string and tells us nothing about the bytes we are about to write to
    // disk and trust for the next ninety days. Hashing what arrived is what
    // makes the pin a pin.
    let returned_pin = identity::spki_pin(&issued.trust_bundle_pem)
        .context("computing the pin of the trust bundle the control plane returned")?;
    if !request.trust_bundle_pin.is_empty() && returned_pin != request.trust_bundle_pin {
        bail!(
            "the control plane returned a trust bundle that does not match the \
             pin the installer supplied"
        );
    }
    if issued.trust_bundle_spki != returned_pin {
        // Not fatal to security — we just computed the truth — but it means
        // the two sides disagree about what a pin is, and a node enrolled now
        // would record a pin that fails on its first renewal.
        bail!(
            "the control plane's stated trust-bundle pin does not describe the \
             bundle it sent; refusing to enroll against a mismatched pair"
        );
    }
    if issued.node_id.is_empty() {
        bail!("the control plane issued no node id");
    }

    let cluster_confirmed = crate::identity::cluster_id_of(&issued.trust_bundle_pem)
        .map(|id| id == issued.cluster_id)
        .unwrap_or(false);
    let identity = AgentIdentity {
        directory: request.directory.to_path_buf(),
        meta: IdentityMeta {
            node_id: issued.node_id,
            trust_bundle_pin: returned_pin,
            cluster_id: issued.cluster_id.clone(),
            // Confirmed only when the id is the digest of the CA this pin
            // checked: an older control plane's per-start uuid never is.
            cluster_confirmed,
            spiffe_id: issued.spiffe_id,
            epoch: issued.epoch,
            not_before: issued.not_before_unix as f64,
            not_after: issued.not_after_unix as f64,
            control_endpoints: Vec::new(),
        },
        key_pem: pair.key_pem.into_bytes(),
        certificate_pem: issued.certificate_pem,
        trust_bundle_pem: issued.trust_bundle_pem,
    };
    identity.save().context("writing the identity out")?;
    Ok(identity)
}

#[cfg(test)]
mod tests {
    use super::*;
    use tonic::Status;

    #[test]
    fn a_join_token_splits_into_its_pin_and_secret() {
        assert_eq!(
            split_join_token("sp-join-v1.abc+/=.sec_ret-1"),
            Some(("abc+/=", "sec_ret-1"))
        );
        for bad in [
            "plain-token",
            "sp-join-v1.",
            "sp-join-v1.pin.",
            "sp-join-v1..s",
        ] {
            assert_eq!(split_join_token(bad), None, "{bad}");
        }
    }

    #[test]
    fn the_pin_comes_from_the_flag_or_the_token_and_they_must_agree() {
        let token = "sp-join-v1.PIN.secret";
        assert_eq!(resolve_pin("", token), Ok(Some("PIN".into())));
        assert_eq!(resolve_pin("PIN", token), Ok(Some("PIN".into())));
        assert_eq!(resolve_pin("X", "plain"), Ok(Some("X".into())));
        assert_eq!(resolve_pin("", "plain"), Ok(None));
        assert!(resolve_pin("OTHER", token).is_err());
    }

    #[test]
    fn only_a_standby_moves_straight_to_the_next_target() {
        let status = Status::failed_precondition("not the leader");
        assert_eq!(classify(&status), Verdict::NextTarget);
    }

    #[test]
    fn a_refunded_failure_is_a_marked_unavailable_and_asked_again_here_first() {
        let mut marked = Status::unavailable("retry");
        marked
            .metadata_mut()
            .insert("x-spark-pulse-refunded", "1".parse().unwrap());
        assert_eq!(classify(&marked), Verdict::Refunded);
        // Unmarked, after the request went out: maybe acted on. Same target
        // once, never another.
        assert_eq!(classify(&Status::unavailable("?")), Verdict::SameTarget);
        // INTERNAL is not a refund: it is final.
        assert_eq!(classify(&Status::internal("x")), Verdict::Final);
    }

    #[test]
    fn the_first_error_leads_when_a_retry_is_refused() {
        let error = after_retry_refusal(
            anyhow::anyhow!("deadline exceeded at a:1"),
            anyhow::anyhow!("enrolment was refused: token was already used"),
        );
        let text = format!("{error:#}");
        assert!(text.starts_with("deadline exceeded at a:1"), "{text}");
        assert!(text.contains("already used"), "{text}");
    }

    #[test]
    fn an_answer_that_may_have_been_acted_on_is_asked_again_on_the_same_target() {
        for status in [
            Status::deadline_exceeded("slow"),
            Status::cancelled("gone"),
            Status::unknown("?"),
        ] {
            assert_eq!(classify(&status), Verdict::SameTarget, "{status:?}");
        }
    }

    #[test]
    fn a_control_plane_that_says_no_is_final() {
        for status in [
            Status::permission_denied("token already used"),
            Status::invalid_argument("bad CSR"),
            Status::failed_precondition("this connection is already enrolled"),
            Status::internal("could not issue"),
        ] {
            assert_eq!(classify(&status), Verdict::Final, "{status:?}");
        }
    }
}
