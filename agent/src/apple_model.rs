//! The language model macOS ships, served as a run (#562).
//!
//! `/usr/bin/fm serve` speaks Chat Completions, with gaps a client would trip
//! over: it ignores `max_tokens`, ignores tools and makes an answer up, streams
//! when nobody asked it to, and calls a prompt that is too long a server error.
//! `spark-pulse-agent apple-model` is the program of the run. It starts `fm` on
//! a socket in the run's own folder, where nobody else can reach it, and stands
//! in front of it on the run's port. Measured on macOS 27.0.1.
//!
//! Apple's terms are accepted by the operator, by hand (`sudo fm license`).
//! Nothing here accepts them.

use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use http_body_util::{combinators::BoxBody, BodyExt, Full, Limited};
use hyper::body::{Body, Bytes};
use hyper::service::service_fn;
use hyper::{Method, Request, Response, StatusCode};
use hyper_util::rt::TokioIo;
use serde_json::{json, Map, Value};
use tokio::net::{TcpListener, UnixStream};
use tokio::signal::unix::{signal, SignalKind};

use crate::executor::bounded;

/// What a run names as its program, and this binary's subcommand.
pub const NAME: &str = "apple-model";
const FM: &str = "/usr/bin/fm";
/// The one model `fm` lists.
const MODEL: &str = "system";
/// Relative to the run's folder: a socket's path may be 104 bytes long, and a
/// run's folder comes close to that by itself.
const SOCKET: &str = "fm.sock";
/// Far more text than the model's 8,192 tokens.
const LARGEST_REQUEST: usize = 4 << 20;
const ASK_TIMEOUT: Duration = Duration::from_secs(10);

#[derive(clap::Args, Debug)]
pub struct ServeArgs {
    #[arg(long, default_value = "127.0.0.1")]
    host: String,
    #[arg(long)]
    port: u16,
}

type Answer = Response<BoxBody<Bytes, hyper::Error>>;

/// Why this Mac cannot serve the model, or nothing when it can.
pub fn unavailable() -> Option<String> {
    if !Path::new(FM).exists() {
        return Some("Apple's model is served by macOS 27 and later".into());
    }
    let said = |arguments: &[&str]| {
        let mut command = Command::new(FM);
        command.args(arguments);
        match bounded::run(command, ASK_TIMEOUT) {
            Ok(output) => (
                output.status.is_some_and(|status| status.success()),
                format!(
                    "{}{}",
                    String::from_utf8_lossy(&output.stdout),
                    String::from_utf8_lossy(&output.stderr)
                ),
            ),
            Err(error) => (false, error.to_string()),
        }
    };
    verdict(&said(&["license", "--status"]), || said(&["available"]))
}

/// The two answers of `fm`, each as (it exited with 0, what it said).
fn verdict(license: &(bool, String), available: impl Fn() -> (bool, String)) -> Option<String> {
    if !license.0 || !license.1.contains("Agreed to license") {
        return Some(
            "Apple's terms for its model are not accepted on this Mac: read them \
             with `fm license --show` and accept them with `sudo fm license`"
                .into(),
        );
    }
    let (ready, words) = available();
    if ready {
        return None;
    }
    Some(match words.trim() {
        "" => "macOS did not say whether its model is available".into(),
        words => format!("macOS says of its model: {words}"),
    })
}

/// What `fm` is asked in place of `body`, or why it is not asked.
fn request_for_fm(body: &[u8]) -> Result<Vec<u8>, &'static str> {
    let mut asked: Map<String, Value> =
        serde_json::from_slice(body).map_err(|_| "the request is not a JSON object")?;
    let given = |key: &str| match asked.get(key) {
        None | Some(Value::Null) => false,
        Some(Value::Array(items)) => !items.is_empty(),
        Some(_) => true,
    };
    if given("tools") || given("functions") {
        return Err("Apple's model cannot call tools: it ignores them and makes an answer up");
    }
    if let Some(limit) = asked.remove("max_tokens") {
        if !given_limit(&asked) && !limit.is_null() {
            asked.insert("max_completion_tokens".into(), limit);
        }
    }
    // Absent is "no" everywhere but in `fm`.
    if !asked.get("stream").is_some_and(Value::is_boolean) {
        asked.insert("stream".into(), false.into());
    }
    // There is one model here, whatever the client calls it.
    asked.insert("model".into(), MODEL.into());
    serde_json::to_vec(&asked).map_err(|_| "the request cannot be passed on")
}

fn given_limit(asked: &Map<String, Value>) -> bool {
    asked
        .get("max_completion_tokens")
        .is_some_and(|limit| !limit.is_null())
}

/// `fm` answers 500 for what the client did. The status and code to use instead.
fn whose_fault(status: StatusCode, body: &[u8]) -> Option<(StatusCode, &'static str)> {
    if status != StatusCode::INTERNAL_SERVER_ERROR {
        return None;
    }
    let said = String::from_utf8_lossy(body).to_lowercase();
    if said.contains("context size") {
        Some((StatusCode::BAD_REQUEST, "context_length_exceeded"))
    } else if said.contains("guardrail") {
        Some((StatusCode::BAD_REQUEST, "content_filter"))
    } else if said.contains("rate limit") {
        Some((StatusCode::TOO_MANY_REQUESTS, "rate_limit_exceeded"))
    } else {
        None
    }
}

fn whole(status: StatusCode, body: Vec<u8>) -> Answer {
    let mut answer = Response::new(
        Full::new(Bytes::from(body))
            .map_err(|never| match never {})
            .boxed(),
    );
    *answer.status_mut() = status;
    answer.headers_mut().insert(
        hyper::header::CONTENT_TYPE,
        hyper::header::HeaderValue::from_static("application/json"),
    );
    answer
}

fn refusal(status: StatusCode, code: &str, message: &str) -> Answer {
    let kind = if status.is_server_error() {
        "server_error"
    } else {
        "invalid_request_error"
    };
    let error = json!({"error": {"message": message, "type": kind, "code": code}});
    whole(status, error.to_string().into_bytes())
}

/// Answer one request. A stream is passed on as it comes.
async fn answer<B>(socket: Arc<PathBuf>, request: Request<B>) -> Answer
where
    B: Body + Send + 'static,
    B::Data: Send,
    B::Error: Into<Box<dyn std::error::Error + Send + Sync>>,
{
    let path = request.uri().path().to_string();
    let body = match (request.method(), path.as_str()) {
        (&Method::GET, "/health" | "/v1/models") => Vec::new(),
        (&Method::POST, "/v1/chat/completions") => {
            let Ok(body) = Limited::new(request.into_body(), LARGEST_REQUEST)
                .collect()
                .await
            else {
                return refusal(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "request_too_large",
                    "the request is too large, or was cut short",
                );
            };
            match request_for_fm(&body.to_bytes()) {
                Ok(body) => body,
                Err(why) => return refusal(StatusCode::BAD_REQUEST, "unsupported", why),
            }
        }
        _ => {
            return refusal(
                StatusCode::NOT_FOUND,
                "not_found",
                "Apple's model answers /v1/chat/completions, /v1/models and /health",
            )
        }
    };
    match pass_on(&socket, &path, body).await {
        Ok(answer) => answer,
        Err(error) => refusal(
            StatusCode::SERVICE_UNAVAILABLE,
            "not_ready",
            &format!("Apple's model server does not answer: {error}"),
        ),
    }
}

async fn pass_on(socket: &Path, path: &str, body: Vec<u8>) -> anyhow::Result<Answer> {
    let stream = UnixStream::connect(socket).await?;
    let (mut sender, connection) =
        hyper::client::conn::http1::handshake(TokioIo::new(stream)).await?;
    // Ends by itself once the answer is read, or dropped by a client that left.
    tokio::spawn(async move {
        let _ = connection.await;
    });
    let method = if body.is_empty() {
        Method::GET
    } else {
        Method::POST
    };
    let request = Request::builder()
        .method(method)
        .uri(path)
        .header("host", "localhost")
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from(body)))?;
    let (head, body) = sender.send_request(request).await?.into_parts();
    if !head.status.is_success() {
        let body = body.collect().await?.to_bytes().to_vec();
        return Ok(match whose_fault(head.status, &body) {
            Some((status, code)) => refusal(status, code, &message_in(&body)),
            None => whole(head.status, body),
        });
    }
    let mut answer = Response::new(body.boxed());
    for name in [hyper::header::CONTENT_TYPE, hyper::header::CACHE_CONTROL] {
        if let Some(value) = head.headers.get(&name) {
            answer.headers_mut().insert(name, value.clone());
        }
    }
    Ok(answer)
}

/// The error's own words, or the whole body when it is not the shape expected.
fn message_in(body: &[u8]) -> String {
    serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|body| Some(body["error"]["message"].as_str()?.to_string()))
        .unwrap_or_else(|| String::from_utf8_lossy(body).into_owned())
}

/// Serve until told to stop. The error is why the run ended by itself.
pub async fn serve(args: ServeArgs) -> anyhow::Result<()> {
    if let Some(why) = unavailable() {
        anyhow::bail!(why);
    }
    // Never the shared `/tmp`: whoever holds the socket reads the prompts.
    let folder = std::env::var_os("TMPDIR")
        .map(PathBuf::from)
        .context("TMPDIR must name this run's own folder")?;
    std::env::set_current_dir(&folder).with_context(|| format!("entering {}", folder.display()))?;
    let _ = std::fs::remove_file(SOCKET);
    let listener = TcpListener::bind((args.host.as_str(), args.port))
        .await
        .with_context(|| format!("listening on {}:{}", args.host, args.port))?;
    let mut stop = signal(SignalKind::terminate())?;
    let mut fm = Command::new(FM)
        .args(["serve", "--socket", SOCKET])
        .spawn()
        .with_context(|| format!("starting {FM}"))?;
    println!("Apple's model on {}:{}", args.host, args.port);
    let ended = tokio::select! {
        () = accept(listener, Arc::new(PathBuf::from(SOCKET))) => Ok(()),
        status = gone(&mut fm) => Err(anyhow::anyhow!("{FM} ended: {status}")),
        _ = stop.recv() => Ok(()),
    };
    let _ = fm.kill();
    let _ = fm.wait();
    ended
}

async fn gone(child: &mut Child) -> String {
    loop {
        match child.try_wait() {
            Ok(None) => tokio::time::sleep(Duration::from_millis(500)).await,
            Ok(Some(status)) => return status.to_string(),
            Err(error) => return error.to_string(),
        }
    }
}

async fn accept(listener: TcpListener, socket: Arc<PathBuf>) {
    loop {
        let stream = match listener.accept().await {
            Ok((stream, _)) => stream,
            Err(error) => {
                eprintln!("accepting a connection: {error}");
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        // A stream's words go out one by one, not when a packet is full.
        let _ = stream.set_nodelay(true);
        let socket = socket.clone();
        tokio::spawn(async move {
            let service = service_fn(move |request| {
                let socket = socket.clone();
                async move { Ok::<_, std::convert::Infallible>(answer(socket, request).await) }
            });
            let _ = hyper::server::conn::http1::Builder::new()
                .timer(hyper_util::rt::TokioTimer::new())
                .serve_connection(TokioIo::new(stream), service)
                .await;
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    fn asked(body: Value) -> Value {
        serde_json::from_slice(&request_for_fm(body.to_string().as_bytes()).unwrap()).unwrap()
    }

    #[test]
    fn a_limit_is_said_the_way_it_is_heard() {
        let body = asked(json!({"model": "x", "max_tokens": 5}));
        assert_eq!(
            body,
            json!({"model": "system", "max_completion_tokens": 5, "stream": false})
        );
        let both = asked(json!({"max_tokens": 5, "max_completion_tokens": 7, "stream": true}));
        assert_eq!(both["max_completion_tokens"], 7);
        assert_eq!(both["stream"], true);
        assert!(both.get("max_tokens").is_none());
    }

    #[test]
    fn tools_are_refused_and_an_empty_list_of_them_is_not() {
        let tools = json!({"tools": [{"type": "function"}]}).to_string();
        assert!(request_for_fm(tools.as_bytes())
            .unwrap_err()
            .contains("tools"));
        assert!(request_for_fm(br#"{"functions": [{}]}"#).is_err());
        assert!(request_for_fm(br#"{"tools": [], "functions": null}"#).is_ok());
        assert!(request_for_fm(b"[]").is_err());
    }

    #[test]
    fn a_clients_mistake_is_not_a_server_error() {
        let fault = |said: &str| {
            whose_fault(StatusCode::INTERNAL_SERVER_ERROR, said.as_bytes()).map(|f| f.0.as_u16())
        };
        assert_eq!(
            fault("transcript exceeded the model's context size."),
            Some(400)
        );
        assert_eq!(fault("Safety guardrails were triggered"), Some(400));
        assert_eq!(fault("Rate limit reached"), Some(429));
        assert_eq!(fault("something else"), None);
        assert_eq!(whose_fault(StatusCode::BAD_REQUEST, b"context size"), None);
    }

    #[test]
    fn the_reason_names_what_to_do() {
        let yes = (true, "Agreed to license FM1 version 1.0".to_string());
        let ready = || (true, "System model available".to_string());
        assert_eq!(verdict(&yes, ready), None);
        let no = (true, "Not agreed".to_string());
        assert!(verdict(&no, ready).unwrap().contains("sudo fm license"));
        let off = || (false, "Apple Intelligence is off\n".to_string());
        assert!(verdict(&yes, off).unwrap().ends_with("Intelligence is off"));
    }

    /// One request through [`answer`], to a stand-in for `fm` that gives
    /// `reply`. What it was asked, and what the client got.
    async fn through(path: &str, body: &str, reply: &'static str) -> (String, u16, String) {
        let folder = tempfile::tempdir().unwrap();
        let socket = folder.path().join("s");
        let listener = tokio::net::UnixListener::bind(&socket).unwrap();
        let fm = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let mut heard = vec![0; 4096];
            let mut length = 0;
            // The head, then as much body as it announces.
            loop {
                length += stream.read(&mut heard[length..]).await.unwrap();
                let text = String::from_utf8_lossy(&heard[..length]).to_lowercase();
                let Some((head, body)) = text.split_once("\r\n\r\n") else {
                    continue;
                };
                let due = head
                    .lines()
                    .find_map(|line| line.strip_prefix("content-length: "))
                    .map_or(0, |n| n.parse().unwrap());
                if body.len() >= due {
                    break;
                }
            }
            stream.write_all(reply.as_bytes()).await.unwrap();
            String::from_utf8_lossy(&heard[..length]).into_owned()
        });
        let method = if body.is_empty() { "GET" } else { "POST" };
        let request = Request::builder()
            .method(method)
            .uri(path)
            .body(Full::new(Bytes::from(body.to_string())))
            .unwrap();
        let answer = answer(Arc::new(socket), request).await;
        let status = answer.status().as_u16();
        let got = answer.into_body().collect().await.unwrap().to_bytes();
        let got = String::from_utf8_lossy(&got).into_owned();
        (fm.await.unwrap(), status, got)
    }

    #[tokio::test]
    async fn a_request_goes_through_and_its_answer_comes_back() {
        let (asked, status, got) = through(
            "/v1/chat/completions",
            r#"{"model":"mine","max_tokens":5}"#,
            "HTTP/1.1 200 OK\r\ncontent-length: 5\r\n\r\nhello",
        )
        .await;
        assert!(asked.starts_with("POST /v1/chat/completions"));
        assert!(asked.contains(r#""max_completion_tokens":5"#));
        assert_eq!((status, got.as_str()), (200, "hello"));
    }

    #[tokio::test]
    async fn a_prompt_too_long_is_the_clients_to_shorten() {
        let (_, status, got) = through(
            "/v1/chat/completions",
            "{}",
            "HTTP/1.1 500 X\r\ncontent-length: 49\r\n\r\n\
             {\"error\":{\"message\":\"exceeded the context size\"}}",
        )
        .await;
        assert_eq!(status, 400);
        assert!(got.contains("context_length_exceeded"));
        assert!(got.contains("exceeded the context size"));
    }

    #[tokio::test]
    async fn nothing_is_ready_before_fm_is() {
        let nowhere = Arc::new(PathBuf::from("/nonexistent/s"));
        let ask = |path: &str| Request::get(path).body(Full::new(Bytes::new())).unwrap();
        let health = answer(nowhere.clone(), ask("/health")).await;
        assert_eq!(health.status(), StatusCode::SERVICE_UNAVAILABLE);
        let other = answer(nowhere, ask("/v1/embeddings")).await;
        assert_eq!(other.status(), StatusCode::NOT_FOUND);
    }
}
