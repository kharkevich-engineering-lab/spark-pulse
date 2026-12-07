//! `fetch_trust_bundle`: the bundle is held to the pin before anything is sent.
//!
//! A one-rpc enrolment listener with a self-signed certificate the agent has no
//! reason to trust; it serves the fixture bundle and counts `Enroll` calls, so
//! "a wrong pin aborts before the token is sent" is asserted, not assumed.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use spark_pulse_agent::enroll::fetch_trust_bundle;
use spark_pulse_agent::identity::spki_pin;
use spark_pulse_agent::proto::enrollment_server::{Enrollment, EnrollmentServer};
use spark_pulse_agent::proto::{
    EnrollRequest, Identity, RenewRequest, TrustBundle, TrustBundleRequest,
};
use tonic::{Request, Response, Status};

struct Listener {
    bundle: Vec<u8>,
    enrolls: Arc<AtomicUsize>,
}

#[tonic::async_trait]
impl Enrollment for Listener {
    async fn enroll(&self, _: Request<EnrollRequest>) -> Result<Response<Identity>, Status> {
        self.enrolls.fetch_add(1, Ordering::SeqCst);
        Err(Status::unimplemented("not under test"))
    }
    async fn renew(&self, _: Request<RenewRequest>) -> Result<Response<Identity>, Status> {
        Err(Status::unimplemented("not under test"))
    }
    async fn get_trust_bundle(
        &self,
        _: Request<TrustBundleRequest>,
    ) -> Result<Response<TrustBundle>, Status> {
        Ok(Response::new(TrustBundle {
            trust_bundle_pem: self.bundle.clone(),
        }))
    }
}

fn bundle() -> Vec<u8> {
    std::fs::read(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/bundle.pem"))
        .expect("fixture bundle")
}

async fn serve(enrolls: Arc<AtomicUsize>) -> String {
    serve_bundle(bundle(), enrolls).await
}

async fn serve_bundle(offered: Vec<u8>, enrolls: Arc<AtomicUsize>) -> String {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let cert = rcgen::generate_simple_self_signed(vec!["127.0.0.1".to_string()]).unwrap();
    let identity =
        tonic::transport::Identity::from_pem(cert.cert.pem(), cert.signing_key.serialize_pem());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let incoming = tokio_stream::wrappers::TcpListenerStream::new(listener);
    let service = EnrollmentServer::new(Listener {
        bundle: offered,
        enrolls,
    });
    tokio::spawn(async move {
        tonic::transport::Server::builder()
            .tls_config(tonic::transport::ServerTlsConfig::new().identity(identity))
            .unwrap()
            .add_service(service)
            .serve_with_incoming(incoming)
            .await
            .ok();
    });
    address.to_string()
}

#[tokio::test]
async fn the_matching_bundle_is_returned() {
    let enrolls = Arc::new(AtomicUsize::new(0));
    let target = serve(enrolls.clone()).await;
    let pin = spki_pin(&bundle()).unwrap();
    let got = fetch_trust_bundle(&target, &pin).await.expect("bundle");
    assert_eq!(got, bundle());
    assert_eq!(enrolls.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn a_wrong_pin_aborts_before_any_enroll_call() {
    let enrolls = Arc::new(AtomicUsize::new(0));
    let target = serve(enrolls.clone()).await;
    let error = fetch_trust_bundle(&target, "not-the-pin")
        .await
        .expect_err("a wrong pin must abort");
    assert!(
        format!("{error:#}").contains("no token was sent"),
        "{error:#}"
    );
    assert_eq!(enrolls.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn an_unreachable_target_is_skipped_for_the_next() {
    let enrolls = Arc::new(AtomicUsize::new(0));
    let live = serve(enrolls).await;
    let pin = spki_pin(&bundle()).unwrap();
    // Port 1 on loopback refuses the connection.
    let got = fetch_trust_bundle(&format!("127.0.0.1:1,{live}"), &pin)
        .await
        .expect("the second target answers");
    assert_eq!(got, bundle());
}

#[tokio::test]
async fn nothing_reachable_is_an_error() {
    let error = fetch_trust_bundle("127.0.0.1:1", "pin").await.unwrap_err();
    assert!(
        format!("{error:#}").contains("enrolment listener"),
        "{error:#}"
    );
}

#[tokio::test]
async fn a_target_offering_another_bundle_is_skipped_for_the_next() {
    let enrolls = Arc::new(AtomicUsize::new(0));
    let other = rcgen::generate_simple_self_signed(vec!["x".to_string()])
        .unwrap()
        .cert
        .pem()
        .into_bytes();
    let wrong = serve_bundle(other, enrolls.clone()).await;
    let right = serve(enrolls.clone()).await;
    let pin = spki_pin(&bundle()).unwrap();
    let got = fetch_trust_bundle(&format!("{wrong},{right}"), &pin)
        .await
        .expect("the second target is the right control plane");
    assert_eq!(got, bundle());
    assert_eq!(enrolls.load(Ordering::SeqCst), 0);
}
