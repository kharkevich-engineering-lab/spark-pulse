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
use crate::proto::EnrollRequest;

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
