//! Whether this node can reach the Hugging Face Hub and its image registries
//! (#295).
//!
//! A check is one `HEAD` of a small public `resolve/` URL on each Hub endpoint
//! and one `GET /v2/` per registry the control plane names. No token and no
//! credential of any kind is sent, no body is read, and a short timeout bounds
//! every request. The client is `reqwest`, which owns proxies, IPv6 and status
//! parsing; what this module decides is what the outcome *means*:
//!
//! * any HTTP status, a 401 or 403 included, is `reachable`;
//! * a connect, DNS or timeout failure is `unreachable`;
//! * a TLS certificate that does not verify is `reachable` with the detail
//!   `certificate not trusted` — the host answered, and a private CA is an
//!   operator's business, not a missing route;
//! * a target that is not a URL is `unknown`, never `unreachable`: nothing was
//!   tried.
//!
//! The agent makes **no request unless it is told to**: the control plane's
//! `Welcome` says whether anything reads the fact, and `ProbeOutbound` runs one
//! check now and, when `periodic`, repeats it every ten minutes until the
//! session ends. A node that was never asked reports nothing, which the
//! control plane reads as `unknown`, never as unreachable.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use reqwest::Url;

use crate::proto::{OutboundReach, RegistryReach};

/// The public Hub; what an empty endpoint list means.
pub const DEFAULT_HF_ENDPOINT: &str = "https://huggingface.co";
/// A small file in a public repository, the same one every time.
pub const HF_PROBE_PATH: &str = "/openai-community/gpt2/resolve/main/config.json";
/// How long one request may take, connect through the response head.
pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(5);
/// How long a one-off (manual) reading is reported before it is dropped.
pub const MANUAL_TTL: Duration = Duration::from_secs(900);
/// How often a periodic check repeats.
pub const PERIOD: Duration = Duration::from_secs(600);

pub const REACHABLE: &str = "reachable";
pub const UNREACHABLE: &str = "unreachable";
pub const UNKNOWN: &str = "unknown";
pub const CERT_DETAIL: &str = "certificate not trusted";

/// A target as a URL: `https://h/p`, `http://h:5000`, or a bare `h[:port]`
/// (https). `None` when it is not one.
fn normalize(raw: &str) -> Option<Url> {
    let raw = raw.trim();
    let full = if raw.contains("://") {
        raw.to_string()
    } else {
        format!("https://{raw}")
    };
    let url = Url::parse(&full).ok()?;
    let usable =
        matches!(url.scheme(), "http" | "https") && url.host_str().is_some_and(|h| !h.is_empty());
    usable.then_some(url)
}

/// `base` with `path` below it.
fn joined(base: &Url, path: &str) -> Url {
    let mut url = base.clone();
    let prefix = base.path().trim_end_matches('/').to_string();
    url.set_path(&format!("{prefix}{path}"));
    url.set_query(None);
    url.set_fragment(None);
    let _ = url.set_username("");
    let _ = url.set_password(None);
    url
}

/// The proxies the agent's own environment names.
///
/// `HTTPS_PROXY` serves https targets, `HTTP_PROXY` http ones, `NO_PROXY`
/// exempts hosts, and either spelling's case works. A proxy URL may carry
/// credentials and may itself be https; the client handles both. Loopback is
/// never proxied, so a check of something on this machine means what it says
/// whatever the environment holds.
#[derive(Clone, Debug, Default)]
pub struct ProxyEnv {
    https: Option<Url>,
    http: Option<Url>,
    no_proxy: Vec<NoProxy>,
}

/// One `NO_PROXY` entry.
#[derive(Clone, Debug, PartialEq, Eq)]
enum NoProxy {
    /// `*`: nothing is proxied.
    All,
    /// A name (and its subdomains), optionally for one port only.
    Host { name: String, port: Option<u16> },
    /// A literal address.
    Ip(std::net::IpAddr),
    /// `10.0.0.0/8`, `fd00::/8`.
    Cidr(std::net::IpAddr, u8),
}

impl NoProxy {
    fn parse(raw: &str) -> Option<Self> {
        let raw = raw.trim().to_lowercase();
        if raw.is_empty() {
            return None;
        }
        if raw == "*" {
            return Some(Self::All);
        }
        if let Some((addr, bits)) = raw.split_once('/') {
            let addr: std::net::IpAddr = addr.trim_matches(['[', ']']).parse().ok()?;
            let bits: u8 = bits.parse().ok()?;
            let max = if addr.is_ipv4() { 32 } else { 128 };
            return (bits <= max).then_some(Self::Cidr(addr, bits));
        }
        if let Ok(ip) = raw.trim_matches(['[', ']']).parse::<std::net::IpAddr>() {
            return Some(Self::Ip(ip));
        }
        let name = raw.trim_start_matches("*.").trim_start_matches('.');
        // `host:port`; a bracketed IPv6 with a port is `[::1]:8080`.
        if let Some((host, port)) = name.rsplit_once(':') {
            if let Ok(port) = port.parse::<u16>() {
                let host = host.trim_matches(['[', ']']);
                return (!host.is_empty()).then(|| Self::Host {
                    name: host.to_string(),
                    port: Some(port),
                });
            }
        }
        Some(Self::Host {
            name: name.to_string(),
            port: None,
        })
    }

    fn matches(&self, host: &str, port: Option<u16>) -> bool {
        match self {
            Self::All => true,
            Self::Host { name, port: want } => {
                (host == name || host.ends_with(&format!(".{name}")))
                    && want.is_none_or(|w| Some(w) == port)
            }
            Self::Ip(ip) => host.parse::<std::net::IpAddr>().is_ok_and(|h| h == *ip),
            Self::Cidr(net, bits) => host
                .parse::<std::net::IpAddr>()
                .is_ok_and(|h| in_cidr(h, *net, *bits)),
        }
    }
}

fn in_cidr(ip: std::net::IpAddr, net: std::net::IpAddr, bits: u8) -> bool {
    use std::net::IpAddr::{V4, V6};
    match (ip, net) {
        (V4(a), V4(b)) => {
            let mask = if bits == 0 {
                0
            } else {
                u32::MAX << (32 - u32::from(bits))
            };
            u32::from(a) & mask == u32::from(b) & mask
        }
        (V6(a), V6(b)) => {
            let mask = if bits == 0 {
                0
            } else {
                u128::MAX << (128 - u32::from(bits))
            };
            u128::from(a) & mask == u128::from(b) & mask
        }
        _ => false,
    }
}

impl ProxyEnv {
    pub fn from_env() -> Self {
        Self::from_lookup(|name| std::env::var(name).ok())
    }

    fn from_lookup(get: impl Fn(&str) -> Option<String>) -> Self {
        let pick = |upper: &str, lower: &str| {
            get(upper)
                .or_else(|| get(lower))
                .filter(|v| !v.trim().is_empty())
                .and_then(|v| normalize_proxy(&v))
        };
        let no_proxy = get("NO_PROXY")
            .or_else(|| get("no_proxy"))
            .unwrap_or_default()
            .split(',')
            .filter_map(NoProxy::parse)
            .collect();
        Self {
            https: pick("HTTPS_PROXY", "https_proxy"),
            http: pick("HTTP_PROXY", "http_proxy"),
            no_proxy,
        }
    }

    fn for_target(&self, target: &Url) -> Option<Url> {
        let host = target.host_str()?.trim_matches(['[', ']']).to_lowercase();
        let loopback = is_loopback(&host);
        let port = target.port_or_known_default();
        let exempt = self.no_proxy.iter().any(|e| e.matches(&host, port));
        if loopback || exempt {
            return None;
        }
        if target.scheme() == "https" {
            self.https.clone()
        } else {
            self.http.clone()
        }
    }
}

/// Loopback is `localhost` or an address that is: `127.0.0.0/8`, `::1`, and the
/// IPv4-mapped form of either. A *name* that merely starts like one
/// (`127.mirror.corp`) is not.
fn is_loopback(host: &str) -> bool {
    if host == "localhost" || host == "localhost." {
        return true;
    }
    match host.parse::<std::net::IpAddr>() {
        Ok(std::net::IpAddr::V4(ip)) => ip.is_loopback(),
        Ok(std::net::IpAddr::V6(ip)) => {
            ip.is_loopback() || ip.to_ipv4_mapped().is_some_and(|v4| v4.is_loopback())
        }
        Err(_) => false,
    }
}

/// A proxy setting is a URL, or a bare `host:port` meaning http.
fn normalize_proxy(raw: &str) -> Option<Url> {
    let raw = raw.trim();
    let full = if raw.contains("://") {
        raw.to_string()
    } else {
        format!("http://{raw}")
    };
    Url::parse(&full).ok().filter(|u| u.host_str().is_some())
}

/// The TLS config, built once: loading the native roots reads the disk.
pub(crate) fn tls_config() -> rustls::ClientConfig {
    static CONFIG: std::sync::OnceLock<rustls::ClientConfig> = std::sync::OnceLock::new();
    CONFIG.get_or_init(build_tls_config).clone()
}

fn build_tls_config() -> rustls::ClientConfig {
    let mut roots = rustls::RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    // A private CA the node already trusts is one the operator meant.
    for cert in rustls_native_certs::load_native_certs().certs {
        let _ = roots.add(cert);
    }
    let mut config = rustls::ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .expect("ring supports the default protocol versions")
    .with_root_certificates(roots)
    .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    config
}

/// One check's client, and whether any request went through a proxy.
fn client(proxies: &ProxyEnv, via: &Arc<AtomicBool>) -> Option<reqwest::Client> {
    let proxies = proxies.clone();
    let seen = Arc::clone(via);
    let proxy = reqwest::Proxy::custom(move |url| {
        let chosen = proxies.for_target(url);
        if chosen.is_some() {
            seen.store(true, Ordering::SeqCst);
        }
        chosen
    });
    reqwest::Client::builder()
        .use_preconfigured_tls(tls_config())
        // Only `ProxyEnv` decides: nothing from the environment sneaks past it.
        .no_proxy()
        .proxy(proxy)
        .redirect(reqwest::redirect::Policy::none())
        .timeout(REQUEST_TIMEOUT)
        .user_agent("spark-pulse-agent")
        .build()
        .ok()
}

/// A client for the Hub downloads (#287): the same TLS roots and the same
/// proxy decision the reachability check made, so a node that reported the Hub
/// reachable reaches it the same way here. Redirects are followed (the Hub
/// answers `resolve/` with a redirect to its storage hosts) and reqwest drops
/// the `Authorization` header when one leaves the host.
pub fn download_client(connect_timeout: std::time::Duration) -> Option<reqwest::Client> {
    transfer_client(connect_timeout, false)
}

/// The same client, refusing any hop that is not https, redirects included.
pub fn https_client(connect_timeout: std::time::Duration) -> Option<reqwest::Client> {
    transfer_client(connect_timeout, true)
}

fn transfer_client(
    connect_timeout: std::time::Duration,
    https_only: bool,
) -> Option<reqwest::Client> {
    let proxies = ProxyEnv::from_env();
    let proxy = reqwest::Proxy::custom(move |url| proxies.for_target(url));
    reqwest::Client::builder()
        .use_preconfigured_tls(tls_config())
        .no_proxy()
        .proxy(proxy)
        .redirect(reqwest::redirect::Policy::limited(10))
        .https_only(https_only)
        .connect_timeout(connect_timeout)
        .user_agent("spark-pulse-agent")
        .build()
        .ok()
}

/// Whether a failure is a certificate that did not verify: the host answered.
///
/// By type, never by message: the chain is walked and each link is tried as a
/// `rustls::Error` (or the `io::Error` the handshake wraps one in), and only
/// `InvalidCertificate` counts. A host *named* `certificates.invalid` that does
/// not resolve is an unreachable host, whatever its URL says.
fn is_certificate_failure(error: &(dyn std::error::Error + 'static)) -> bool {
    fn certificate(e: &(dyn std::error::Error + 'static)) -> bool {
        if let Some(tls) = e.downcast_ref::<rustls::Error>() {
            return matches!(tls, rustls::Error::InvalidCertificate(_));
        }
        if let Some(io) = e.downcast_ref::<std::io::Error>() {
            if let Some(inner) = io.get_ref() {
                return certificate(inner);
            }
        }
        false
    }
    let mut source: Option<&(dyn std::error::Error + 'static)> = Some(error);
    while let Some(e) = source {
        if certificate(e) {
            return true;
        }
        source = e.source();
    }
    false
}

/// One target's outcome: its state and, when the state alone would mislead,
/// why.
async fn reach(
    client: Option<&reqwest::Client>,
    raw: &str,
    method: reqwest::Method,
    path: &str,
    proxies: &ProxyEnv,
) -> (&'static str, String) {
    let (Some(client), Some(base)) = (client, normalize(raw)) else {
        return (UNKNOWN, String::new());
    };
    // Only the head of the response is read; dropping it ends the request.
    match client.request(method, joined(&base, path)).send().await {
        Ok(response) => {
            let status = response.status().as_u16();
            // A plain-http request through a proxy has no tunnel: an answer
            // that is the proxy's own refusal says nothing of the target.
            let proxied_http = base.scheme() == "http" && proxies.for_target(&base).is_some();
            if proxied_http && matches!(status, 407 | 502 | 503 | 504) {
                (UNREACHABLE, format!("proxy: {status}"))
            } else {
                (REACHABLE, String::new())
            }
        }
        Err(error) if is_certificate_failure(&error) => (REACHABLE, CERT_DETAIL.to_string()),
        Err(_) => (UNREACHABLE, String::new()),
    }
}

/// A target as it may be shown: without any `user:password@`.
fn redact(raw: &str) -> String {
    let (scheme, rest) = match raw.split_once("://") {
        Some((scheme, rest)) => (format!("{scheme}://"), rest),
        None => (String::new(), raw),
    };
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let (authority, tail) = rest.split_at(end);
    let authority = authority
        .rsplit_once('@')
        .map_or(authority, |(_, host)| host);
    format!("{scheme}{authority}{tail}")
}

fn entry(host: &str, outcome: (&'static str, String)) -> RegistryReach {
    RegistryReach {
        host: redact(host),
        state: outcome.0.to_string(),
        detail: outcome.1,
    }
}

/// Reachable only if every endpoint is; unreachable if any is not.
fn aggregate(hubs: &[RegistryReach]) -> &'static str {
    if hubs.iter().any(|h| h.state == UNREACHABLE) {
        UNREACHABLE
    } else if !hubs.is_empty() && hubs.iter().all(|h| h.state == REACHABLE) {
        REACHABLE
    } else {
        UNKNOWN
    }
}

/// One check, now, through the proxies the environment names.
pub async fn check(hf_endpoints: &[String], registries: &[String]) -> OutboundReach {
    check_with(hf_endpoints, registries, &ProxyEnv::from_env()).await
}

pub async fn check_with(
    hf_endpoints: &[String],
    registries: &[String],
    proxies: &ProxyEnv,
) -> OutboundReach {
    let default = [DEFAULT_HF_ENDPOINT.to_string()];
    let hf_endpoints = if hf_endpoints.iter().all(|e| e.trim().is_empty()) {
        &default[..]
    } else {
        hf_endpoints
    };
    let via = Arc::new(AtomicBool::new(false));
    let client = client(proxies, &via);
    let client = client.as_ref();
    let hubs = futures_util::future::join_all(hf_endpoints.iter().map(|endpoint| async move {
        entry(
            endpoint,
            reach(
                client,
                endpoint,
                reqwest::Method::HEAD,
                HF_PROBE_PATH,
                proxies,
            )
            .await,
        )
    }));
    let each = futures_util::future::join_all(registries.iter().map(|host| async move {
        entry(
            host,
            reach(client, host, reqwest::Method::GET, "/v2/", proxies).await,
        )
    }));
    let (hubs, registries) = tokio::join!(hubs, each);
    OutboundReach {
        huggingface: aggregate(&hubs).to_string(),
        hubs,
        registries,
        checked_unix: SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0),
        via_proxy: via.load(Ordering::SeqCst),
        age_seconds: 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    type Last = Arc<std::sync::Mutex<String>>;

    /// A server answering every request with `status`, counting requests and
    /// keeping the raw bytes of the last.
    async fn server(status: u16) -> (String, Arc<AtomicUsize>, Last) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let hits = Arc::new(AtomicUsize::new(0));
        let last: Last = Arc::new(std::sync::Mutex::new(String::new()));
        let (h, l) = (Arc::clone(&hits), Arc::clone(&last));
        tokio::spawn(async move {
            loop {
                let Ok((mut socket, _)) = listener.accept().await else {
                    return;
                };
                let mut buf = vec![0u8; 4096];
                let n = socket.read(&mut buf).await.unwrap_or(0);
                *l.lock().unwrap() = String::from_utf8_lossy(&buf[..n]).to_string();
                h.fetch_add(1, Ordering::SeqCst);
                let reply = format!("HTTP/1.1 {status} X\r\nContent-Length: 0\r\n\r\n");
                let _ = socket.write_all(reply.as_bytes()).await;
            }
        });
        (url, hits, last)
    }

    fn one(url: &str) -> Vec<String> {
        vec![url.to_string()]
    }

    #[tokio::test]
    async fn a_200_is_reachable_and_the_request_is_a_bare_head() {
        let (url, hits, last) = server(200).await;
        let result = check_with(&one(&url), &[], &ProxyEnv::default()).await;
        assert_eq!(result.huggingface, REACHABLE);
        assert_eq!(result.hubs.len(), 1);
        assert!(result.checked_unix > 0);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
        let request = last.lock().unwrap().to_lowercase();
        assert!(request.starts_with("head /openai-community/gpt2/resolve/main/config.json"));
        assert!(!request.contains("authorization"));
        assert!(!request.contains("cookie"));
    }

    #[tokio::test]
    async fn a_401_and_a_403_from_a_registry_count_as_reachable() {
        let (hub, _, _) = server(200).await;
        for status in [401u16, 403] {
            let (registry, _, _) = server(status).await;
            let result = check_with(
                &one(&hub),
                std::slice::from_ref(&registry),
                &ProxyEnv::default(),
            )
            .await;
            assert_eq!(result.registries[0].host, registry);
            assert_eq!(result.registries[0].state, REACHABLE, "status {status}");
        }
    }

    #[tokio::test]
    async fn a_registry_is_asked_for_v2_over_the_scheme_it_was_given() {
        let (hub, _, _) = server(200).await;
        let (registry, _, last) = server(401).await;
        let _ = check_with(&one(&hub), &[registry], &ProxyEnv::default()).await;
        assert!(last.lock().unwrap().starts_with("GET /v2/ HTTP/1.1"));
    }

    #[tokio::test]
    async fn every_hub_endpoint_is_reported_and_one_down_is_down() {
        let (up, _, _) = server(200).await;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let down = format!("http://{}", listener.local_addr().unwrap());
        drop(listener);
        let result = check_with(&[up.clone(), down.clone()], &[], &ProxyEnv::default()).await;
        assert_eq!(result.hubs[0].host, up);
        assert_eq!(result.hubs[0].state, REACHABLE);
        assert_eq!(result.hubs[1].host, down);
        assert_eq!(result.hubs[1].state, UNREACHABLE);
        assert_eq!(result.huggingface, UNREACHABLE);
    }

    #[tokio::test]
    async fn a_refused_connection_is_unreachable() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);
        let url = format!("http://127.0.0.1:{port}");
        let result = check_with(&one(&url), &[], &ProxyEnv::default()).await;
        assert_eq!(result.huggingface, UNREACHABLE);
    }

    #[tokio::test]
    async fn a_name_that_does_not_resolve_is_unreachable() {
        let result = check_with(
            &one("http://no-such-host.invalid"),
            &["no-such-host.invalid".to_string()],
            &ProxyEnv::default(),
        )
        .await;
        assert_eq!(result.huggingface, UNREACHABLE);
        assert_eq!(result.registries[0].state, UNREACHABLE);
    }

    #[tokio::test]
    async fn a_server_that_never_answers_times_out_as_unreachable() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move {
            let mut held = Vec::new();
            while let Ok((socket, _)) = listener.accept().await {
                held.push(socket); // accepted, never answered
            }
        });
        let started = std::time::Instant::now();
        let result = check_with(&one(&url), &[], &ProxyEnv::default()).await;
        assert_eq!(result.huggingface, UNREACHABLE);
        assert!(started.elapsed() < REQUEST_TIMEOUT + Duration::from_secs(3));
    }

    #[tokio::test]
    async fn a_target_that_is_not_a_url_is_unknown_never_unreachable() {
        let result = check_with(
            &one("http://"),
            &["ftp://registry.example".to_string(), "a b".to_string()],
            &ProxyEnv::default(),
        )
        .await;
        assert_eq!(result.hubs[0].state, UNKNOWN);
        assert_eq!(result.huggingface, UNKNOWN);
        assert!(result.registries.iter().all(|r| r.state == UNKNOWN));
    }

    #[tokio::test]
    async fn a_certificate_that_does_not_verify_is_reachable_with_the_detail() {
        let certified = rcgen::generate_simple_self_signed(vec!["localhost".to_string()]).unwrap();
        let key = rustls::pki_types::PrivateKeyDer::try_from(certified.signing_key.serialize_der())
            .unwrap();
        let server_config = rustls::ServerConfig::builder_with_provider(Arc::new(
            rustls::crypto::ring::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(vec![certified.cert.der().clone()], key)
        .unwrap();
        let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server_config));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!(
            "https://127.0.0.1:{}",
            listener.local_addr().unwrap().port()
        );
        tokio::spawn(async move {
            while let Ok((socket, _)) = listener.accept().await {
                let acceptor = acceptor.clone();
                tokio::spawn(async move {
                    if let Ok(mut tls) = acceptor.accept(socket).await {
                        let _ = tls
                            .write_all(b"HTTP/1.1 200 X\r\nContent-Length: 0\r\n\r\n")
                            .await;
                    }
                });
            }
        });
        let result = check_with(&one(&url), &[], &ProxyEnv::default()).await;
        assert_eq!(result.hubs[0].state, REACHABLE);
        assert_eq!(result.hubs[0].detail, CERT_DETAIL);
    }

    fn env(pairs: &[(&str, &str)]) -> ProxyEnv {
        let pairs: Vec<(String, String)> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        ProxyEnv::from_lookup(move |name| {
            pairs
                .iter()
                .find(|(k, _)| k == name)
                .map(|(_, v)| v.clone())
        })
    }

    #[tokio::test]
    async fn an_http_target_goes_through_the_proxy_with_its_credentials() {
        let (proxy, hits, last) = server(200).await;
        let with_login = proxy.replace("http://", "http://user:secret@");
        let proxies = env(&[("HTTP_PROXY", &with_login)]);
        let result = check_with(&one("http://hub.example:8080"), &[], &proxies).await;
        assert_eq!(result.huggingface, REACHABLE);
        assert!(result.via_proxy);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
        let request = last.lock().unwrap().to_string();
        assert!(request.starts_with(
            "HEAD http://hub.example:8080/openai-community/gpt2/resolve/main/config.json HTTP/1.1"
        ));
        assert!(request
            .to_lowercase()
            .contains("proxy-authorization: basic"));
    }

    #[tokio::test]
    async fn an_https_target_asks_the_proxy_for_connect() {
        let (proxy, _, last) = server(403).await;
        let proxies = env(&[("https_proxy", &proxy)]);
        let result = check_with(&one("https://hub.example"), &[], &proxies).await;
        assert!(last
            .lock()
            .unwrap()
            .starts_with("CONNECT hub.example:443 HTTP/1.1"));
        // The proxy refused the tunnel: that is no route.
        assert_eq!(result.huggingface, UNREACHABLE);
        assert!(result.via_proxy);
    }

    #[test]
    fn no_proxy_and_loopback_are_exempt() {
        let proxies = env(&[
            ("HTTPS_PROXY", "http://proxy:3128"),
            ("NO_PROXY", "internal.example, .corp"),
        ]);
        let t = |u: &str| normalize(u).unwrap();
        assert!(proxies.for_target(&t("https://hf.co")).is_some());
        assert!(proxies.for_target(&t("https://internal.example")).is_none());
        assert!(proxies
            .for_target(&t("https://a.internal.example"))
            .is_none());
        assert!(proxies.for_target(&t("https://x.corp")).is_none());
        assert!(proxies.for_target(&t("https://127.0.0.1:9")).is_none());
        assert!(proxies.for_target(&t("https://[::1]:9")).is_none());
        // http targets use HTTP_PROXY, which is unset here.
        assert!(proxies.for_target(&t("http://hf.co")).is_none());
        assert!(env(&[("NO_PROXY", "*"), ("HTTPS_PROXY", "http://p:1")])
            .for_target(&t("https://hf.co"))
            .is_none());
    }

    #[test]
    fn targets_normalise() {
        assert_eq!(normalize("ghcr.io").unwrap().as_str(), "https://ghcr.io/");
        assert_eq!(normalize("http://mirror:5000").unwrap().scheme(), "http");
        assert_eq!(normalize("127.0.0.1:5000").unwrap().port(), Some(5000));
        let v6 = normalize("http://[2001:db8::1]:8080").unwrap();
        assert_eq!(
            joined(&v6, "/v2/").as_str(),
            "http://[2001:db8::1]:8080/v2/"
        );
        let base = normalize("https://hf.example/mirror/").unwrap();
        assert_eq!(joined(&base, "/v2/").path(), "/mirror/v2/");
        assert!(normalize("").is_none());
        assert!(normalize("ftp://x").is_none());
        assert!(normalize("http://").is_none());
    }

    #[tokio::test]
    async fn nothing_is_requested_until_asked_and_stopping_forgets_the_answer() {
        let (url, hits, _) = server(200).await;
        let executor = crate::executor::Executor::connect().await;
        // Connecting, and reporting facts, make no request.
        assert!(executor.collect_facts().await.outbound.is_none());
        assert_eq!(hits.load(Ordering::SeqCst), 0);

        executor.probe_outbound(one(&url), Vec::new(), false).await;
        assert_eq!(hits.load(Ordering::SeqCst), 1);
        let facts = executor.collect_facts().await;
        assert_eq!(facts.outbound.unwrap().huggingface, REACHABLE);

        executor.stop_outbound();
        assert!(executor.collect_facts().await.outbound.is_none());
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn two_overlapping_periodic_probes_leave_exactly_one_loop() {
        let (url, _, _) = server(200).await;
        let executor = Arc::new(crate::executor::Executor::connect().await);
        let (a, b) = (Arc::clone(&executor), Arc::clone(&executor));
        let _ = tokio::join!(
            a.probe_outbound(one(&url), Vec::new(), true),
            b.probe_outbound(one(&url), Vec::new(), true)
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(executor.outbound_loops(), 1);
        executor.stop_outbound();
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(executor.outbound_loops(), 0);
    }

    #[tokio::test]
    async fn a_session_that_ends_during_the_first_check_leaves_no_loop_and_no_reading() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move {
            let mut held = Vec::new();
            while let Ok((socket, _)) = listener.accept().await {
                held.push(socket);
            }
        });
        let executor = Arc::new(crate::executor::Executor::connect().await);
        let running = Arc::clone(&executor);
        let probe =
            tokio::spawn(async move { running.probe_outbound(one(&url), Vec::new(), true).await });
        tokio::time::sleep(Duration::from_millis(200)).await;
        executor.stop_outbound(); // the session ended mid-check
        let _ = probe.await;
        assert_eq!(executor.outbound_loops(), 0);
        assert!(executor.collect_facts().await.outbound.is_none());
    }

    #[tokio::test]
    async fn loopback_goes_direct_even_with_a_proxy_in_the_environment() {
        let (proxy, proxy_hits, _) = server(200).await;
        let (target, target_hits, _) = server(200).await;
        let proxies = env(&[("HTTPS_PROXY", &proxy), ("HTTP_PROXY", &proxy)]);
        let result = check_with(&one(&target), &[], &proxies).await;
        assert_eq!(result.huggingface, REACHABLE);
        assert!(!result.via_proxy);
        assert_eq!(target_hits.load(Ordering::SeqCst), 1);
        assert_eq!(proxy_hits.load(Ordering::SeqCst), 0);
    }

    #[tokio::test]
    async fn a_host_named_certificates_invalid_that_is_dead_is_unreachable() {
        let result = check_with(
            &one("https://certificates.invalid"),
            &["certificate.invalid".to_string()],
            &ProxyEnv::default(),
        )
        .await;
        assert_eq!(result.hubs[0].state, UNREACHABLE);
        assert_eq!(result.hubs[0].detail, "");
        assert_eq!(result.registries[0].state, UNREACHABLE);
    }

    #[test]
    fn no_proxy_entries_match_ports_addresses_and_ranges() {
        let proxies = env(&[
            ("HTTPS_PROXY", "http://proxy:3128"),
            (
                "NO_PROXY",
                "registry.corp:5000, 10.0.0.0/8, 192.168.1.7, fd00::/8, [2001:db8::5]",
            ),
        ]);
        let t = |u: &str| normalize(u).unwrap();
        assert!(proxies
            .for_target(&t("https://registry.corp:5000"))
            .is_none());
        assert!(proxies
            .for_target(&t("https://a.registry.corp:5000"))
            .is_none());
        // Another port of the same host is still proxied.
        assert!(proxies
            .for_target(&t("https://registry.corp:6000"))
            .is_some());
        assert!(proxies.for_target(&t("https://registry.corp")).is_some());
        assert!(proxies.for_target(&t("https://10.20.30.40")).is_none());
        assert!(proxies.for_target(&t("https://11.0.0.1")).is_some());
        assert!(proxies.for_target(&t("https://192.168.1.7")).is_none());
        assert!(proxies.for_target(&t("https://192.168.1.8")).is_some());
        assert!(proxies.for_target(&t("https://[fd12::1]")).is_none());
        assert!(proxies.for_target(&t("https://[2001:db8::5]")).is_none());
        assert!(proxies.for_target(&t("https://[2001:db8::6]")).is_some());
    }

    #[test]
    fn no_proxy_parsing() {
        assert_eq!(NoProxy::parse("*"), Some(NoProxy::All));
        assert_eq!(NoProxy::parse(""), None);
        assert_eq!(
            NoProxy::parse("10.0.0.0/8"),
            Some(NoProxy::Cidr("10.0.0.0".parse().unwrap(), 8))
        );
        assert_eq!(NoProxy::parse("10.0.0.0/40"), None);
        assert_eq!(
            NoProxy::parse(".corp"),
            Some(NoProxy::Host {
                name: "corp".into(),
                port: None
            })
        );
    }

    #[tokio::test]
    async fn a_credentialed_endpoint_never_appears_in_the_facts_or_on_the_wire() {
        let (url, _, last) = server(200).await;
        let with_login = url.replace("http://", "http://alice:hunter2@");
        let result = check_with(
            &one(&with_login),
            std::slice::from_ref(&with_login),
            &ProxyEnv::default(),
        )
        .await;
        let shown = format!("{result:?}");
        assert!(
            !shown.contains("alice") && !shown.contains("hunter2"),
            "{shown}"
        );
        assert_eq!(result.hubs[0].host, url);
        let request = last.lock().unwrap().to_lowercase();
        assert!(!request.contains("authorization"), "{request}");
        assert_eq!(redact("user:pw@host/x?a=b"), "host/x?a=b");
    }

    #[tokio::test]
    async fn a_proxy_that_refuses_a_plain_http_request_is_unreachable_with_why() {
        for status in [407u16, 502, 503, 504] {
            let (proxy, _, _) = server(status).await;
            let proxies = env(&[("HTTP_PROXY", &proxy)]);
            let result = check_with(&one("http://hub.example"), &[], &proxies).await;
            assert_eq!(result.hubs[0].state, UNREACHABLE, "{status}");
            assert_eq!(result.hubs[0].detail, format!("proxy: {status}"));
        }
        // The target's own 503 is an answer, not the proxy's refusal.
        let (direct, _, _) = server(503).await;
        let result = check_with(&one(&direct), &[], &env(&[])).await;
        assert_eq!(result.hubs[0].state, REACHABLE);
    }

    #[test]
    fn loopback_is_an_address_not_a_prefix() {
        let proxies = env(&[("HTTPS_PROXY", "http://proxy:3128")]);
        let t = |u: &str| normalize(u).unwrap();
        for direct in [
            "https://127.5.5.5",
            "https://localhost",
            "https://[::1]",
            "https://[::ffff:127.0.0.1]",
        ] {
            assert!(proxies.for_target(&t(direct)).is_none(), "{direct}");
        }
        for proxied in [
            "https://127.mirror.corp",
            "https://127.0.0.1.example.com",
            "https://[::ffff:10.0.0.1]",
        ] {
            assert!(proxies.for_target(&t(proxied)).is_some(), "{proxied}");
        }
    }

    #[tokio::test]
    async fn a_manual_reading_expires_on_the_monotonic_clock_and_is_not_reported() {
        let (url, _, _) = server(200).await;
        let executor = crate::executor::Executor::connect()
            .await
            .with_manual_ttl(Duration::from_millis(200));
        executor.probe_outbound(one(&url), Vec::new(), false).await;
        let fresh = executor.collect_facts().await.outbound.unwrap();
        assert_eq!(fresh.age_seconds, 0);
        tokio::time::sleep(Duration::from_millis(350)).await;
        assert!(executor.collect_facts().await.outbound.is_none());
    }

    #[tokio::test]
    async fn a_periodic_reading_is_refreshed_and_outlives_the_manual_ttl() {
        let (url, hits, _) = server(200).await;
        let executor = crate::executor::Executor::connect()
            .await
            .with_manual_ttl(Duration::from_millis(200))
            .with_period(Duration::from_millis(50));
        executor.probe_outbound(one(&url), Vec::new(), true).await;
        // Well past the manual TTL: a reading marked manual would be gone.
        tokio::time::sleep(Duration::from_millis(600)).await;
        assert!(executor.collect_facts().await.outbound.is_some());
        // And it was refreshed, not merely kept.
        assert!(
            hits.load(Ordering::SeqCst) >= 4,
            "{}",
            hits.load(Ordering::SeqCst)
        );
        executor.stop_outbound();
    }

    #[tokio::test]
    async fn a_periodic_probe_queued_before_a_stop_is_discarded() {
        let (url, _, _) = server(200).await;
        let executor = crate::executor::Executor::connect().await;
        // A running probe holds the serial lock; a periodic one queues behind.
        let running = executor.probe_lock.lock().await;
        let queued = executor.probe_outbound(one(&url), Vec::new(), true);
        tokio::pin!(queued);
        assert!(
            tokio::time::timeout(Duration::from_millis(100), &mut queued)
                .await
                .is_err(),
            "it should be waiting for the lock"
        );
        executor.stop_outbound();
        drop(running);
        queued.await;
        assert_eq!(executor.outbound_loops(), 0);
        assert!(executor.collect_facts().await.outbound.is_none());
    }

    #[tokio::test]
    async fn the_age_travels_with_the_reading() {
        let (url, _, _) = server(200).await;
        let executor = crate::executor::Executor::connect().await;
        executor.probe_outbound(one(&url), Vec::new(), true).await;
        tokio::time::sleep(Duration::from_millis(1100)).await;
        let reading = executor.collect_facts().await.outbound.unwrap();
        assert!(reading.age_seconds >= 1, "{}", reading.age_seconds);
        executor.stop_outbound();
    }
}
