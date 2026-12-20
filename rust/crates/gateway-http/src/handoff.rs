//! The native upstream call Python hands to Rust, and the report back.
//!
//! When Python answers a forwarded `POST /openai/v1/responses` with a
//! handoff (`x-preloop-gateway-handoff: 1`), its body names the upstream
//! request to make (`upstream: {method, url, headers, body, stream,
//! custom_tls}`), a sealed `state` and, for a stream, the
//! `response_headers` the client gets. Rust makes the call and tells
//! `POST /internal/gateway/record` what the upstream did, one answer at a
//! time; Python decides everything from there. Its answer, named by
//! `x-preloop-gateway-record`, is:
//!
//! - `retry`: wait `delay_s`, then call the upstream again with the new
//!   `state`;
//! - `respond`: the body is the client's whole response (an error, the JSON
//!   result, or the chat-transcode stream when the upstream has no
//!   `/responses`);
//! - `append`: SSE to write to the client stream already open, then close;
//! - `done`: close.
//!
//! A stream counts as open once the upstream answered below 400 and sent a
//! first non-empty chunk, as Python's passthrough checks before it commits
//! to a 200. Frames are relayed whole, and the relay stops after the frame
//! that carries the terminal event (`response.completed`,
//! `response.incomplete`, `response.failed`), as Python's does.

use std::convert::Infallible;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::body::Body;
use axum::http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header};
use axum::response::Response;
use bytes::Bytes;
use gateway_core::config::Env;
use gateway_core::errors::{GatewayError, Provider};
use http_body::Frame;
use serde_json::{Map, Value, json};
use tokio::sync::mpsc;

use crate::backend::{Backend, BackendError, INTERNAL_AUTH_HEADER, error_response, relay};

/// Marks Python's answer as a handoff.
pub const HANDOFF_HEADER: &str = "x-preloop-gateway-handoff";

/// Names what `record` wants done next.
pub const RECORD_HEADER: &str = "x-preloop-gateway-record";

/// Where the report goes.
pub const RECORD_PATH: &str = "/internal/gateway/record";

/// The passthrough client's timeout in Python
/// (`_OPENAI_PASSTHROUGH_TIMEOUT_SECONDS`), applied to connect and to each
/// read as httpx applies it.
const UPSTREAM_TIMEOUT: Duration = Duration::from_secs(600);

/// Chunks buffered between the upstream and a slow client.
const CLIENT_BUFFER: usize = 16;

/// The events that end a Responses stream.
const TERMINAL_EVENTS: [&str; 3] = [
    "response.completed",
    "response.incomplete",
    "response.failed",
];

/// The events `record` reads from a relayed stream; other frames are not
/// sent back.
const RECORDED_EVENTS: [&str; 5] = [
    "response.output_text.delta",
    "response.completed",
    "response.incomplete",
    "response.failed",
    "response.created",
];

/// `PRELOOP_SSL_VERIFY` values that turn verification off (`tls_verify.py`).
const SKIP_VERIFY: [&str; 4] = ["0", "false", "no", "off"];

/// CA bundle variables, in the order `ssl_verify_setting` reads them.
const CA_BUNDLE_VARS: [&str; 3] = ["SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"];

/// A client builder on rustls with redirects off, as httpx sends.
pub fn client_builder() -> reqwest::ClientBuilder {
    reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .tls_backend_rustls()
}

/// The upstream clients: one with the default trust store, one with the
/// operator's TLS override, which Python applies to custom endpoints only.
#[derive(Debug, Clone)]
pub struct Upstreams {
    default: reqwest::Client,
    custom: reqwest::Client,
    /// Test builds only: send every upstream call to this URL instead (see
    /// [`TEST_UPSTREAM_ENV`]).
    #[cfg(feature = "test-routes")]
    test_upstream: Option<String>,
}

/// Test builds only: the URL of a bridge that answers every handed-off
/// call on the test's behalf. The original URL goes with the call in
/// `x-preloop-test-upstream-url`; the bridge names a transport failure in
/// `x-preloop-test-transport-error`. Release builds do not read it.
#[cfg(feature = "test-routes")]
pub const TEST_UPSTREAM_ENV: &str = "PRELOOP_GATEWAY_TEST_UPSTREAM";

impl Upstreams {
    /// Build both clients; `PRELOOP_SSL_VERIFY` and the CA bundle variables
    /// shape the custom one, as `ssl_verify_setting` does.
    ///
    /// # Errors
    /// When a CA bundle cannot be read or parsed.
    pub fn from_env(env: &Env) -> Result<Self, BackendError> {
        let base = || {
            client_builder()
                .connect_timeout(UPSTREAM_TIMEOUT)
                .read_timeout(UPSTREAM_TIMEOUT)
        };
        let build = |builder: reqwest::ClientBuilder| {
            builder
                .build()
                .map_err(|e| BackendError(format!("upstream client: {e}")))
        };
        let skip = env
            .get("PRELOOP_SSL_VERIFY")
            .is_some_and(|v| SKIP_VERIFY.contains(&v.trim().to_lowercase().as_str()));
        let custom = if skip {
            base().tls_danger_accept_invalid_certs(true)
        } else if let Some(path) = CA_BUNDLE_VARS
            .iter()
            .filter_map(|name| env.get(name))
            .map(|v| v.trim().to_owned())
            .find(|v| !v.is_empty())
        {
            let pem =
                std::fs::read(&path).map_err(|e| BackendError(format!("CA bundle {path}: {e}")))?;
            let certs = reqwest::Certificate::from_pem_bundle(&pem)
                .map_err(|e| BackendError(format!("CA bundle {path}: {e}")))?;
            base().tls_certs_only(certs)
        } else {
            base()
        };
        Ok(Self {
            default: build(base())?,
            custom: build(custom)?,
            #[cfg(feature = "test-routes")]
            test_upstream: env.get(TEST_UPSTREAM_ENV).filter(|v| !v.is_empty()),
        })
    }

    fn pick(&self, custom_tls: bool) -> &reqwest::Client {
        if custom_tls {
            &self.custom
        } else {
            &self.default
        }
    }
}

/// The upstream request Python handed over.
#[derive(Debug, Clone)]
struct Handoff {
    url: String,
    headers: HeaderMap,
    body: Bytes,
    stream: bool,
    custom_tls: bool,
    state: String,
    response_headers: HeaderMap,
}

fn header_map(value: Option<&Value>) -> HeaderMap {
    let mut headers = HeaderMap::new();
    let pairs: Vec<(String, String)> = match value {
        Some(Value::Object(map)) => map
            .iter()
            .filter_map(|(k, v)| v.as_str().map(|v| (k.clone(), v.to_owned())))
            .collect(),
        _ => Vec::new(),
    };
    for (name, value) in pairs {
        if let (Ok(name), Ok(value)) = (
            HeaderName::from_bytes(name.as_bytes()),
            HeaderValue::from_str(&value),
        ) {
            headers.append(name, value);
        }
    }
    headers
}

impl Handoff {
    fn parse(raw: &[u8]) -> Result<Self, String> {
        let value: Value = serde_json::from_slice(raw).map_err(|e| e.to_string())?;
        let upstream = value
            .get("upstream")
            .and_then(Value::as_object)
            .ok_or("no upstream")?;
        let url = upstream
            .get("url")
            .and_then(Value::as_str)
            .ok_or("no upstream url")?
            .to_owned();
        let body = upstream.get("body").ok_or("no upstream body")?;
        let state = value
            .get("state")
            .and_then(Value::as_str)
            .ok_or("no state")?
            .to_owned();
        let mut headers = header_map(upstream.get("headers"));
        if !headers.contains_key(header::CONTENT_TYPE) {
            headers.insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/json"),
            );
        }
        Ok(Self {
            url,
            headers,
            body: Bytes::from(serde_json::to_vec(body).map_err(|e| e.to_string())?),
            stream: upstream.get("stream").and_then(Value::as_bool) == Some(true),
            custom_tls: upstream.get("custom_tls").and_then(Value::as_bool) == Some(true),
            state,
            response_headers: header_map(value.get("response_headers")),
        })
    }
}

/// The report's name for a transport failure, as `record` maps it back to
/// the httpx exception Python would have seen.
fn transport_kind(error: &reqwest::Error) -> &'static str {
    if error.is_connect() {
        if error.is_timeout() {
            "connect_timeout"
        } else {
            "connect"
        }
    } else if error.is_timeout() {
        "read_timeout"
    } else if error.is_body() || error.is_decode() {
        "read"
    } else {
        "protocol"
    }
}

/// The error and its causes on one line.
fn describe(error: &reqwest::Error) -> String {
    let mut text = error.to_string();
    let mut source = std::error::Error::source(error);
    while let Some(cause) = source {
        text.push_str(": ");
        text.push_str(&cause.to_string());
        source = cause.source();
    }
    text
}

fn transport_error(error: &reqwest::Error) -> Map<String, Value> {
    let mut fields = Map::new();
    fields.insert("transport_error".into(), json!(transport_kind(error)));
    fields.insert("message".into(), json!(describe(error)));
    fields
}

fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

fn header_pairs(headers: &HeaderMap) -> Value {
    Value::Array(
        headers
            .iter()
            .map(|(name, value)| json!([name.as_str(), String::from_utf8_lossy(value.as_bytes())]))
            .collect(),
    )
}

/// What one upstream attempt came to.
enum Attempt {
    /// Something for `record` to judge: an answer, or a failure.
    Report(Map<String, Value>),
    /// A stream that opened, with its first chunk.
    Opened {
        response: reqwest::Response,
        first: Bytes,
        first_byte_unix: f64,
    },
}

async fn attempt(upstreams: &Upstreams, handoff: &Handoff) -> Attempt {
    let client = upstreams.pick(handoff.custom_tls);
    #[allow(unused_mut)]
    let mut call = client.post(&handoff.url);
    #[cfg(feature = "test-routes")]
    if let Some(bridge) = &upstreams.test_upstream {
        call = client
            .post(bridge)
            .header("x-preloop-test-upstream-url", &handoff.url)
            .header(
                "x-preloop-test-stream",
                if handoff.stream { "1" } else { "0" },
            );
    }
    let sent = call
        .headers(handoff.headers.clone())
        .body(handoff.body.clone())
        .send()
        .await;
    let mut response = match sent {
        Ok(response) => response,
        Err(error) => return Attempt::Report(transport_error(&error)),
    };
    #[cfg(feature = "test-routes")]
    if let Some(kind) = response.headers().get("x-preloop-test-transport-error") {
        let kind = String::from_utf8_lossy(kind.as_bytes()).into_owned();
        let message = response.text().await.unwrap_or_default();
        let mut fields = Map::new();
        fields.insert("transport_error".into(), json!(kind));
        fields.insert("message".into(), json!(message));
        return Attempt::Report(fields);
    }
    let status = response.status().as_u16();
    if handoff.stream && status < 400 {
        loop {
            match response.chunk().await {
                Ok(Some(chunk)) if chunk.is_empty() => {}
                Ok(Some(first)) => {
                    return Attempt::Opened {
                        response,
                        first,
                        first_byte_unix: unix_now(),
                    };
                }
                Ok(None) => {
                    let mut fields = Map::new();
                    fields.insert("transport_error".into(), json!("closed_before_body"));
                    return Attempt::Report(fields);
                }
                Err(error) => return Attempt::Report(transport_error(&error)),
            }
        }
    }
    let headers = header_pairs(response.headers());
    let body = match response.bytes().await {
        Ok(body) => body,
        Err(error) if status >= 400 => {
            // Python reads an error body best-effort and judges the status.
            let _ = error;
            Bytes::new()
        }
        Err(error) => return Attempt::Report(transport_error(&error)),
    };
    let mut fields = Map::new();
    fields.insert(
        "upstream".into(),
        json!({
            "status": status,
            "headers": headers,
            "body": String::from_utf8_lossy(&body),
        }),
    );
    Attempt::Report(fields)
}

/// Send a report and return Python's answer and the action it names.
async fn record(
    backend: &Backend,
    state: &str,
    since: Instant,
    phase: &str,
    mut fields: Map<String, Value>,
) -> Result<(String, reqwest::Response), String> {
    fields.insert("state".into(), json!(state));
    fields.insert("phase".into(), json!(phase));
    fields.insert(
        "elapsed_ms".into(),
        json!(since.elapsed().as_secs_f64() * 1000.0),
    );
    let body = serde_json::to_vec(&Value::Object(fields)).map_err(|e| e.to_string())?;
    let answer = backend
        .python()
        .post(backend.url(RECORD_PATH))
        .header(INTERNAL_AUTH_HEADER, backend.key().clone())
        .header(header::CONTENT_TYPE, "application/json")
        .body(body)
        .send()
        .await
        .map_err(|e| describe(&e))?;
    if let Some(action) = answer.headers().get(RECORD_HEADER) {
        return Ok((
            String::from_utf8_lossy(action.as_bytes()).into_owned(),
            answer,
        ));
    }
    let status = answer.status();
    let text = answer.text().await.unwrap_or_default();
    Err(format!(
        "record answered {status} without an action: {text}"
    ))
}

fn record_failed(message: &str) -> Response {
    eprintln!("gateway record failed: {message}");
    error_response(&GatewayError::new(
        Provider::OpenAi,
        502,
        "Gateway upstream error: the gateway backend is unavailable",
    ))
}

/// Make the call Python handed over and answer the client.
pub(crate) async fn run(backend: Arc<Backend>, answer: reqwest::Response) -> Response {
    let raw = match answer.bytes().await {
        Ok(raw) => raw,
        Err(error) => return record_failed(&describe(&error)),
    };
    let mut handoff = match Handoff::parse(&raw) {
        Ok(handoff) => handoff,
        Err(error) => return record_failed(&format!("bad handoff: {error}")),
    };
    loop {
        let since = Instant::now();
        match attempt(backend.upstream(), &handoff).await {
            Attempt::Opened {
                response,
                first,
                first_byte_unix,
            } => return open_stream(backend, handoff, since, response, first, first_byte_unix),
            Attempt::Report(fields) => {
                let (action, answer) =
                    match record(&backend, &handoff.state, since, "response", fields).await {
                        Ok(pair) => pair,
                        Err(message) => return record_failed(&message),
                    };
                match action.as_str() {
                    "retry" => match retry_instruction(answer).await {
                        Ok((delay, state)) => {
                            tokio::time::sleep(delay).await;
                            handoff.state = state;
                        }
                        Err(message) => return record_failed(&message),
                    },
                    "respond" => return respond(answer),
                    other => return record_failed(&format!("unexpected action {other:?}")),
                }
            }
        }
    }
}

async fn retry_instruction(answer: reqwest::Response) -> Result<(Duration, String), String> {
    let body: Value = serde_json::from_slice(&answer.bytes().await.map_err(|e| describe(&e))?)
        .map_err(|e| e.to_string())?;
    let delay = body
        .get("delay_s")
        .and_then(Value::as_f64)
        .filter(|d| d.is_finite() && *d >= 0.0)
        .ok_or("retry without delay_s")?;
    let state = body
        .get("state")
        .and_then(Value::as_str)
        .ok_or("retry without state")?;
    Ok((Duration::from_secs_f64(delay), state.to_owned()))
}

/// Python's answer, without the record header.
fn respond(answer: reqwest::Response) -> Response {
    let mut response = relay(answer);
    response.headers_mut().remove(RECORD_HEADER);
    response
}

/// A response body fed from a channel.
struct ChannelBody(mpsc::Receiver<Bytes>);

impl http_body::Body for ChannelBody {
    type Data = Bytes;
    type Error = Infallible;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Infallible>>> {
        self.get_mut()
            .0
            .poll_recv(cx)
            .map(|chunk| chunk.map(|bytes| Ok(Frame::data(bytes))))
    }
}

fn open_stream(
    backend: Arc<Backend>,
    handoff: Handoff,
    since: Instant,
    upstream: reqwest::Response,
    first: Bytes,
    first_byte_unix: f64,
) -> Response {
    let (tx, rx) = mpsc::channel(CLIENT_BUFFER);
    let mut response = Response::new(Body::new(ChannelBody(rx)));
    *response.status_mut() = StatusCode::OK;
    let headers = response.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream; charset=utf-8"),
    );
    for (name, value) in &handoff.response_headers {
        headers.append(name.clone(), value.clone());
    }
    tokio::spawn(async move {
        let upstream_headers = header_pairs(upstream.headers());
        let status = upstream.status().as_u16();
        let relayed = relay_frames(upstream, first, &tx).await;
        let mut fields = Map::new();
        fields.insert("first_byte_unix".into(), json!(first_byte_unix));
        fields.insert(
            "upstream".into(),
            json!({"status": status, "headers": upstream_headers}),
        );
        fields.insert("frames".into(), json!(relayed.frames));
        fields.insert("terminal_sent".into(), json!(relayed.terminal_sent));
        fields.insert("ended".into(), json!(relayed.ended.name()));
        if let Ended::UpstreamError(error) = relayed.ended {
            fields.insert("error".into(), Value::Object(error));
        }
        match record(&backend, &handoff.state, since, "stream", fields).await {
            Ok((action, answer)) if action == "append" => {
                if let Ok(tail) = answer.bytes().await {
                    let _ = tx.send(tail).await;
                }
            }
            Ok(_) => {}
            Err(message) => eprintln!("gateway record failed: {message}"),
        }
    });
    response
}

/// How a relayed stream ended.
#[derive(Debug, PartialEq)]
enum Ended {
    Complete,
    UpstreamError(Map<String, Value>),
    ClientGone,
}

impl Ended {
    const fn name(&self) -> &'static str {
        match self {
            Self::Complete => "complete",
            Self::UpstreamError(_) => "upstream_error",
            Self::ClientGone => "client_gone",
        }
    }
}

/// What a relay saw.
#[derive(Debug)]
struct Relayed {
    frames: Vec<String>,
    terminal_sent: bool,
    ended: Ended,
}

/// Where the first frame in `buffer` ends: after the earliest
/// `\r?\n\r?\n`, the separator Python's relay splits on.
fn frame_end(buffer: &[u8]) -> Option<usize> {
    let mut i = 0;
    while i < buffer.len() {
        if buffer[i] == b'\n' {
            match buffer.get(i + 1) {
                Some(b'\n') => return Some(i + 2),
                Some(b'\r') if buffer.get(i + 2) == Some(&b'\n') => return Some(i + 3),
                _ => {}
            }
        }
        i += 1;
    }
    None
}

/// The `type` of each `data:` event in a frame, as
/// `_observe_responses_relay_frame` reads them.
fn event_types(frame: &str) -> Vec<String> {
    frame
        .lines()
        .map(str::trim)
        .filter_map(|line| line.strip_prefix("data:"))
        .map(str::trim)
        .filter(|raw| !raw.is_empty() && *raw != "[DONE]")
        .filter_map(|raw| serde_json::from_str::<Value>(raw).ok())
        .filter_map(|event| event.get("type").and_then(Value::as_str).map(str::to_owned))
        .collect()
}

/// Tracks frames for one relay.
#[derive(Default)]
struct Observed {
    frames: Vec<String>,
    terminal: bool,
}

impl Observed {
    /// Look at one whole frame; returns whether it carried a terminal event.
    fn frame(&mut self, raw: &[u8]) -> bool {
        let text = String::from_utf8_lossy(raw);
        if !RECORDED_EVENTS.iter().any(|name| text.contains(name)) {
            return false;
        }
        let types = event_types(&text);
        if types.iter().any(|t| RECORDED_EVENTS.contains(&t.as_str())) {
            self.frames.push(text.into_owned());
        }
        let terminal = types.iter().any(|t| TERMINAL_EVENTS.contains(&t.as_str()));
        self.terminal |= terminal;
        terminal
    }
}

/// A source of upstream chunks (the upstream response, or a test double).
trait Chunks {
    async fn next(&mut self) -> Result<Option<Bytes>, Map<String, Value>>;
}

impl Chunks for reqwest::Response {
    async fn next(&mut self) -> Result<Option<Bytes>, Map<String, Value>> {
        self.chunk().await.map_err(|e| transport_error(&e))
    }
}

/// Relay whole frames from `upstream` to `tx`, starting with `first`,
/// until the terminal event, the end, a failure or the client leaving.
async fn relay_frames<C: Chunks>(
    mut upstream: C,
    first: Bytes,
    tx: &mpsc::Sender<Bytes>,
) -> Relayed {
    let mut buffer: Vec<u8> = Vec::new();
    let mut seen = Observed::default();
    let mut next = Some(first);
    let ended = 'relay: loop {
        let chunk = if let Some(chunk) = next.take() {
            chunk
        } else {
            let read = tokio::select! {
                read = upstream.next() => read,
                () = tx.closed() => break 'relay Ended::ClientGone,
            };
            match read {
                Ok(Some(chunk)) => chunk,
                Ok(None) => break 'relay Ended::Complete,
                Err(error) => break 'relay Ended::UpstreamError(error),
            }
        };
        buffer.extend_from_slice(&chunk);
        while let Some(end) = frame_end(&buffer) {
            let frame: Vec<u8> = buffer.drain(..end).collect();
            let terminal = seen.frame(&frame);
            if tx.send(Bytes::from(frame)).await.is_err() {
                break 'relay Ended::ClientGone;
            }
            if terminal {
                buffer.clear();
                break 'relay Ended::Complete;
            }
        }
    };
    // A last frame without its separator goes out as Python's relay sends
    // it, once the upstream has ended cleanly.
    if ended == Ended::Complete && !buffer.is_empty() {
        seen.frame(&buffer);
        if tx.send(Bytes::from(buffer)).await.is_err() {
            return Relayed {
                frames: seen.frames,
                terminal_sent: seen.terminal,
                ended: Ended::ClientGone,
            };
        }
    }
    Relayed {
        frames: seen.frames,
        terminal_sent: seen.terminal,
        ended,
    }
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;

    use super::*;

    struct Script(VecDeque<Result<Option<Bytes>, Map<String, Value>>>);

    impl Chunks for Script {
        async fn next(&mut self) -> Result<Option<Bytes>, Map<String, Value>> {
            tokio::task::yield_now().await;
            self.0.pop_front().unwrap_or(Ok(None))
        }
    }

    fn script(chunks: &[&'static str]) -> Script {
        Script(
            chunks
                .iter()
                .map(|c| Ok(Some(Bytes::from_static(c.as_bytes()))))
                .collect(),
        )
    }

    async fn drain(mut rx: mpsc::Receiver<Bytes>) -> Vec<u8> {
        let mut out = Vec::new();
        while let Some(chunk) = rx.recv().await {
            out.extend_from_slice(&chunk);
        }
        out
    }

    #[test]
    fn frames_split_where_python_splits_them() {
        assert_eq!(frame_end(b"data: a\n\nrest"), Some(9));
        assert_eq!(frame_end(b"data: a\r\n\r\nrest"), Some(11));
        assert_eq!(frame_end(b"data: a\n\r\n"), Some(10));
        assert_eq!(frame_end(b"data: a\r\n\n"), Some(10));
        assert_eq!(frame_end(b"data: a\n\r"), None);
        assert_eq!(frame_end(b"data: a\n"), None);
    }

    #[tokio::test]
    async fn the_relay_stops_after_the_terminal_event() {
        let (tx, rx) = mpsc::channel(8);
        let upstream = script(&[
            "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\n",
            "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"r\"}}\n\ndata: {\"type\":\"after\"}\n\n",
            "data: {\"type\":\"never\"}\n\n",
        ]);
        let first = Bytes::from_static(b"data: {\"type\":\"response.created\"}\n\n: ping\n\n");
        let relayed = relay_frames(upstream, first, &tx).await;
        drop(tx);
        let wire = String::from_utf8(drain(rx).await).unwrap();
        assert!(wire.ends_with("\"id\":\"r\"}}\n\n"), "{wire}");
        assert!(wire.contains(": ping\n\n"));
        assert!(!wire.contains("after"));
        assert_eq!(relayed.ended, Ended::Complete);
        assert!(relayed.terminal_sent);
        // The keepalive is relayed but not reported.
        assert_eq!(relayed.frames.len(), 3);
    }

    #[tokio::test]
    async fn a_stream_without_a_terminal_event_ends_complete_and_unterminated() {
        let (tx, rx) = mpsc::channel(8);
        let relayed = relay_frames(
            script(&["data: {\"type\":\"x\"}\n\ndata: tail"]),
            Bytes::from_static(b": a\n\n"),
            &tx,
        )
        .await;
        drop(tx);
        assert_eq!(
            drain(rx).await,
            b": a\n\ndata: {\"type\":\"x\"}\n\ndata: tail"
        );
        assert_eq!(relayed.ended, Ended::Complete);
        assert!(!relayed.terminal_sent);
    }

    #[tokio::test]
    async fn an_upstream_failure_is_reported_with_its_kind() {
        let (tx, rx) = mpsc::channel(8);
        let mut error = Map::new();
        error.insert("transport_error".into(), json!("read"));
        let upstream = Script(VecDeque::from([Err(error.clone())]));
        let relayed = relay_frames(upstream, Bytes::from_static(b"data: {}\n\n"), &tx).await;
        drop(tx);
        assert_eq!(drain(rx).await, b"data: {}\n\n");
        assert_eq!(relayed.ended, Ended::UpstreamError(error));
    }

    #[tokio::test]
    async fn a_client_that_left_ends_the_relay() {
        let (tx, rx) = mpsc::channel(1);
        drop(rx);
        let relayed = relay_frames(
            script(&["data: b\n\n"]),
            Bytes::from_static(b"data: a\n\n"),
            &tx,
        )
        .await;
        assert_eq!(relayed.ended, Ended::ClientGone);
    }

    #[test]
    fn a_handoff_parses_and_defaults_the_content_type() {
        let raw = br#"{"upstream":{"method":"POST","url":"https://llm.example.com/v1/responses","headers":{"Authorization":"Bearer upstream-key-placeholder"},"body":{"model":"m","stream":true},"stream":true},"state":"s","response_headers":{"X-Preloop-Warning":"w"}}"#;
        let handoff = Handoff::parse(raw).unwrap();
        assert!(handoff.stream);
        assert!(!handoff.custom_tls);
        assert_eq!(handoff.body.as_ref(), br#"{"model":"m","stream":true}"#);
        assert_eq!(handoff.headers["content-type"], "application/json");
        assert_eq!(handoff.response_headers["x-preloop-warning"], "w");
    }
}
