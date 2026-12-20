//! The Rust gateway in front of a fake Python gateway and a fake upstream:
//! forwarding, the internal key, and every way a handed-off call can go.

use std::collections::VecDeque;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::Request;
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use gateway_core::config::Env;
use gateway_core::pylog::{Levels, Logger};
use gateway_http::backend::{Backend, INTERNAL_AUTH_HEADER, internal_key};
use gateway_http::handoff::Upstreams;
use gateway_http::layer::Gateway;
use gateway_http::middleware::GatewayMiddleware;
use gateway_http::proxy::TrustedHosts;
use gateway_http::serve::{Signal, Signals, bind, serve};
use http_body_util::channel::Channel;
use serde_json::{Value, json};
use tokio::sync::mpsc;

const SECRET: &str = "test-secret-placeholder";

const SILENT: Logger = Logger::new(Levels {
    level: 60,
    root: 60,
});

/// One scripted upstream answer.
#[derive(Clone)]
enum Upstream {
    /// A whole JSON answer.
    Json(u16, Value),
    /// SSE chunks, then the end; or, with `fail`, an aborted body; or, with
    /// `hang`, a body that stays open.
    Sse {
        chunks: Vec<&'static str>,
        fail: bool,
        hang: bool,
    },
}

/// One scripted record answer: action, status, content type, body.
type RecordAnswer = (&'static str, u16, &'static str, String);

#[derive(Default)]
struct Seen {
    /// (method, path, headers) of every request the fake Python got.
    python: Vec<(String, String, HeaderMap)>,
    /// Bodies of every report.
    reports: Vec<Value>,
    /// Headers and bodies the upstream got.
    upstream: Vec<(HeaderMap, Value)>,
}

#[derive(Default)]
struct Script {
    upstream: VecDeque<Upstream>,
    record: VecDeque<RecordAnswer>,
    upstream_url: String,
}

#[derive(Clone, Default)]
struct World {
    seen: Arc<Mutex<Seen>>,
    script: Arc<Mutex<Script>>,
    reported: Arc<tokio::sync::Notify>,
}

async fn listen(router: Router) -> SocketAddr {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    addr
}

fn json_response(status: u16, body: &Value, extra: &[(&str, &str)]) -> Response {
    let mut builder = Response::builder()
        .status(status)
        .header("content-type", "application/json");
    for (name, value) in extra {
        builder = builder.header(*name, *value);
    }
    builder.body(Body::from(body.to_string())).unwrap()
}

/// The fake Python gateway.
async fn fake_python(world: World) -> SocketAddr {
    let router = Router::new().fallback(move |request: Request| {
        let world = world.clone();
        async move {
            let (parts, body) = request.into_parts();
            let path = parts.uri.path().to_owned();
            let body = axum::body::to_bytes(body, usize::MAX).await.unwrap();
            world.seen.lock().unwrap().python.push((
                parts.method.to_string(),
                parts.uri.to_string(),
                parts.headers.clone(),
            ));
            let keyed = parts
                .headers
                .get(INTERNAL_AUTH_HEADER)
                .is_some_and(|v| v.as_bytes() == internal_key(SECRET).as_bytes());
            match path.as_str() {
                "/internal/gateway/record" => {
                    assert!(keyed, "record without the key");
                    let report: Value = serde_json::from_slice(&body).unwrap();
                    world.seen.lock().unwrap().reports.push(report);
                    world.reported.notify_one();
                    let (action, status, content_type, text) = world
                        .script
                        .lock()
                        .unwrap()
                        .record
                        .pop_front()
                        .unwrap_or(("done", 204, "text/plain", String::new()));
                    Response::builder()
                        .status(status)
                        .header("content-type", content_type)
                        .header("x-preloop-gateway-record", action)
                        .body(Body::from(text))
                        .unwrap()
                }
                "/openai/v1/responses" if keyed => {
                    let request: Value = serde_json::from_slice(&body).unwrap();
                    let url = world.script.lock().unwrap().upstream_url.clone();
                    json_response(
                        200,
                        &json!({
                            "upstream": {
                                "method": "POST",
                                "url": url,
                                "headers": {"Authorization": "Bearer upstream-key-placeholder"},
                                "body": {"model": "upstream-model", "input": request["input"]},
                                "stream": request["stream"] == json!(true),
                                "custom_tls": true,
                            },
                            "state": "state-1",
                            "response_headers": {"X-Preloop-Warning": "note"},
                        }),
                        &[("x-preloop-gateway-handoff", "1")],
                    )
                }
                _ => json_response(
                    201,
                    &json!({"served": "python", "path": path, "keyed": keyed}),
                    &[("x-python", "yes"), ("server", "uvicorn")],
                ),
            }
        }
    });
    listen(router).await
}

/// The fake upstream.
async fn fake_upstream(world: World) -> SocketAddr {
    let router = Router::new().fallback(move |request: Request| {
        let world = world.clone();
        async move {
            let (parts, body) = request.into_parts();
            let body = axum::body::to_bytes(body, usize::MAX).await.unwrap();
            world
                .seen
                .lock()
                .unwrap()
                .upstream
                .push((parts.headers, serde_json::from_slice(&body).unwrap()));
            let next = world.script.lock().unwrap().upstream.pop_front();
            match next.expect("an unscripted upstream call") {
                Upstream::Json(status, body) => json_response(status, &body, &[]),
                Upstream::Sse { chunks, fail, hang } => {
                    let (mut tx, body) = Channel::<Bytes, std::io::Error>::new(4);
                    tokio::spawn(async move {
                        for chunk in chunks {
                            if tx
                                .send_data(Bytes::from_static(chunk.as_bytes()))
                                .await
                                .is_err()
                            {
                                return;
                            }
                        }
                        if fail {
                            // After the chunks reach the client side, so
                            // the stream has opened before it fails.
                            tokio::time::sleep(Duration::from_millis(100)).await;
                            tx.abort(std::io::Error::other("upstream reset"));
                        } else if hang {
                            tokio::time::sleep(Duration::from_secs(60)).await;
                            drop(tx);
                        }
                    });
                    Response::builder()
                        .header("content-type", "text/event-stream")
                        .header("x-ratelimit-remaining-requests", "9")
                        .body(Body::new(body))
                        .unwrap()
                }
            }
        }
    });
    listen(router).await
}

struct Harness {
    world: World,
    gateway: SocketAddr,
    http: reqwest::Client,
    /// Kept so the server never sees its signal channel close.
    _signals: mpsc::UnboundedSender<Signal>,
}

async fn harness(upstream_reachable: bool) -> Harness {
    let world = World::default();
    let python = fake_python(world.clone()).await;
    let upstream = fake_upstream(world.clone()).await;
    world.script.lock().unwrap().upstream_url = if upstream_reachable {
        format!("http://{upstream}/v1/responses")
    } else {
        // A port nothing listens on.
        let closed = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = closed.local_addr().unwrap().port();
        drop(closed);
        format!("http://127.0.0.1:{port}/v1/responses")
    };
    let backend = Backend::new(
        &format!("http://{python}/"),
        SECRET,
        Upstreams::from_env(&Env::default()).unwrap(),
    )
    .unwrap();
    let settings = GatewayMiddleware::from_env(&Env::default()).unwrap();
    let app = gateway_http::app();
    let gateway = Gateway::new(app.router, app.routes, settings).with_backend(Some(backend));
    let bound = bind("127.0.0.1", 0).await.unwrap();
    let addr = bound.addresses()[0];
    let (signals, signal_rx) = mpsc::unbounded_channel();
    tokio::spawn(serve(
        bound,
        gateway,
        // The test client is not a trusted proxy.
        TrustedHosts::parse("192.0.2.1"),
        Signals::from_channel(signal_rx),
        SILENT,
        None,
    ));
    Harness {
        world,
        gateway: addr,
        http: reqwest::Client::new(),
        _signals: signals,
    }
}

impl Harness {
    fn url(&self, path: &str) -> String {
        format!("http://{}{path}", self.gateway)
    }

    fn upstream(&self, answers: Vec<Upstream>) {
        self.world.script.lock().unwrap().upstream.extend(answers);
    }

    fn record(&self, answers: Vec<RecordAnswer>) {
        self.world.script.lock().unwrap().record.extend(answers);
    }

    async fn responses(&self, stream: bool) -> reqwest::Response {
        self.http
            .post(self.url("/openai/v1/responses"))
            .header("authorization", "Bearer client-key-placeholder")
            .header("content-type", "application/json")
            .body(json!({"model": "alias", "input": "hi", "stream": stream}).to_string())
            .send()
            .await
            .unwrap()
    }

    fn reports(&self) -> Vec<Value> {
        self.world.seen.lock().unwrap().reports.clone()
    }

    /// Wait until `n` reports arrived (a stream reports after the client
    /// has its last byte).
    async fn wait_reports(&self, n: usize) -> Vec<Value> {
        for _ in 0..200 {
            if self.reports().len() >= n {
                return self.reports();
            }
            let _ = tokio::time::timeout(Duration::from_millis(25), self.world.reported.notified())
                .await;
        }
        panic!("only {} reports arrived", self.reports().len());
    }
}

fn sse(chunks: &[&'static str]) -> Upstream {
    Upstream::Sse {
        chunks: chunks.to_vec(),
        fail: false,
        hang: false,
    }
}

const CREATED: &str = "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\"}}\n\n";
const DELTA: &str = "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"Hello\"}\n\n";
const COMPLETED: &str = "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"usage\":{\"input_tokens\":1}}}\n\n";

#[tokio::test]
async fn other_routes_are_relayed_as_python_answers_them_and_never_carry_the_key() {
    let h = harness(true).await;
    let answer = h
        .http
        .post(h.url("/openai/v1/chat/completions?x=1"))
        .header(INTERNAL_AUTH_HEADER, internal_key(SECRET))
        .header("x-forwarded-for", "203.0.113.9")
        .body(json!({"model": "m"}).to_string())
        .send()
        .await
        .unwrap();
    assert_eq!(answer.status(), StatusCode::CREATED);
    assert_eq!(answer.headers()["x-python"], "yes");
    // One `server` header: the gateway's own, not a second copy of Python's.
    assert_eq!(answer.headers().get_all("server").iter().count(), 1);
    let body: Value = serde_json::from_str(&answer.text().await.unwrap()).unwrap();
    assert_eq!(body["keyed"], json!(false));
    let seen = h.world.seen.lock().unwrap();
    let (method, target, headers) = &seen.python[0];
    assert_eq!(
        (method.as_str(), target.as_str()),
        ("POST", "/openai/v1/chat/completions?x=1")
    );
    assert!(headers.get(INTERNAL_AUTH_HEADER).is_none());
    // The forwarding headers name the peer, not what an untrusted client said.
    assert_eq!(headers["x-forwarded-for"], "127.0.0.1");
    assert_eq!(headers["x-forwarded-proto"], "http");
}

#[tokio::test]
async fn internal_routes_are_not_reachable_and_the_ping_is_served_here() {
    let h = harness(true).await;
    let internal = h
        .http
        .post(h.url("/internal/gateway/record"))
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(internal.status(), StatusCode::NOT_FOUND);
    let ping = h.http.get(h.url("/api/v1/ping")).send().await.unwrap();
    assert_eq!(ping.status(), StatusCode::OK);
    assert_eq!(h.world.seen.lock().unwrap().python.len(), 0);
}

#[tokio::test]
async fn a_json_handoff_reports_the_upstream_answer_and_relays_the_verdict() {
    let h = harness(true).await;
    h.upstream(vec![Upstream::Json(
        200,
        json!({"id": "resp_1", "object": "response"}),
    )]);
    h.record(vec![(
        "respond",
        200,
        "application/json",
        json!({"id": "resp_1", "served": "record"}).to_string(),
    )]);
    let answer = h.responses(false).await;
    assert_eq!(answer.status(), StatusCode::OK);
    assert!(answer.headers().get("x-preloop-gateway-record").is_none());
    let body: Value = serde_json::from_str(&answer.text().await.unwrap()).unwrap();
    assert_eq!(body["served"], "record");

    let (headers, sent) = h.world.seen.lock().unwrap().upstream[0].clone();
    assert_eq!(headers["authorization"], "Bearer upstream-key-placeholder");
    assert_eq!(headers["content-type"], "application/json");
    assert_eq!(sent, json!({"model": "upstream-model", "input": "hi"}));

    let report = &h.reports()[0];
    assert_eq!(report["state"], "state-1");
    assert_eq!(report["phase"], "response");
    assert_eq!(report["upstream"]["status"], 200);
    let upstream_body: Value =
        serde_json::from_str(report["upstream"]["body"].as_str().unwrap()).unwrap();
    assert_eq!(upstream_body["id"], "resp_1");
    assert!(report["elapsed_ms"].as_f64().unwrap() >= 0.0);
}

#[tokio::test]
async fn a_retry_calls_the_upstream_again_with_the_new_state() {
    let h = harness(true).await;
    h.upstream(vec![
        Upstream::Json(502, json!({"error": {"message": "busy"}})),
        Upstream::Json(200, json!({"id": "resp_2"})),
    ]);
    h.record(vec![
        (
            "retry",
            200,
            "application/json",
            json!({"delay_s": 0.01, "state": "state-2"}).to_string(),
        ),
        (
            "respond",
            200,
            "application/json",
            json!({"ok": true}).to_string(),
        ),
    ]);
    let answer = h.responses(false).await;
    assert_eq!(answer.status(), StatusCode::OK);
    let reports = h.reports();
    assert_eq!(reports.len(), 2);
    assert_eq!(reports[0]["upstream"]["status"], 502);
    assert_eq!(reports[1]["state"], "state-2");
    assert_eq!(h.world.seen.lock().unwrap().upstream.len(), 2);
}

#[tokio::test]
async fn an_error_verdict_keeps_its_status_and_headers() {
    let h = harness(true).await;
    h.upstream(vec![Upstream::Json(401, json!({"error": "no"}))]);
    h.record(vec![(
        "respond",
        401,
        "application/json",
        json!({"error": {"message": "Upstream rejected the key"}}).to_string(),
    )]);
    let answer = h.responses(false).await;
    assert_eq!(answer.status(), StatusCode::UNAUTHORIZED);
    assert_eq!(h.reports()[0]["upstream"]["status"], 401);
}

#[tokio::test]
async fn an_unreachable_upstream_is_reported_as_a_connect_failure() {
    let h = harness(false).await;
    h.record(vec![(
        "respond",
        502,
        "application/json",
        json!({"error": {"message": "Gateway upstream error"}}).to_string(),
    )]);
    let answer = h.responses(false).await;
    assert_eq!(answer.status(), StatusCode::BAD_GATEWAY);
    let report = &h.reports()[0];
    assert_eq!(report["transport_error"], "connect");
    assert!(report.get("upstream").is_none());
}

#[tokio::test]
async fn a_stream_is_relayed_until_the_terminal_event_and_then_reported() {
    let h = harness(true).await;
    h.upstream(vec![sse(&[
        CREATED,
        ": keepalive\n\n",
        DELTA,
        COMPLETED,
        "data: {\"type\":\"after.terminal\"}\n\n",
    ])]);
    let answer = h.responses(true).await;
    assert_eq!(answer.status(), StatusCode::OK);
    assert_eq!(
        answer.headers()["content-type"],
        "text/event-stream; charset=utf-8"
    );
    assert_eq!(answer.headers()["x-preloop-warning"], "note");
    let wire = answer.text().await.unwrap();
    assert_eq!(wire, format!("{CREATED}: keepalive\n\n{DELTA}{COMPLETED}"));

    let report = &h.wait_reports(1).await[0];
    assert_eq!(report["phase"], "stream");
    assert_eq!(report["ended"], "complete");
    assert_eq!(report["terminal_sent"], true);
    assert_eq!(report["frames"], json!([CREATED, DELTA, COMPLETED]));
    assert!(report["first_byte_unix"].as_f64().unwrap() > 0.0);
    let headers = report["upstream"]["headers"].as_array().unwrap();
    assert!(headers.contains(&json!(["x-ratelimit-remaining-requests", "9"])));
}

#[tokio::test]
async fn a_stream_that_fails_midway_gets_the_tail_record_sends() {
    let h = harness(true).await;
    h.upstream(vec![Upstream::Sse {
        chunks: vec![CREATED, DELTA],
        fail: true,
        hang: false,
    }]);
    let tail = "event: error\ndata: {\"type\":\"error\"}\n\ndata: [DONE]\n\n";
    h.record(vec![("append", 200, "text/event-stream", tail.to_owned())]);
    let wire = h.responses(true).await.text().await.unwrap();
    assert_eq!(wire, format!("{CREATED}{DELTA}{tail}"));
    let report = &h.wait_reports(1).await[0];
    assert_eq!(report["ended"], "upstream_error");
    assert_eq!(report["terminal_sent"], false);
    assert!(report["error"]["transport_error"].is_string());
}

#[tokio::test]
async fn a_client_that_leaves_is_reported_as_gone() {
    let h = harness(true).await;
    h.upstream(vec![Upstream::Sse {
        chunks: vec![CREATED],
        fail: false,
        hang: true,
    }]);
    let mut answer = h.responses(true).await;
    let first = answer.chunk().await.unwrap().unwrap();
    assert_eq!(first, Bytes::from_static(CREATED.as_bytes()));
    drop(answer);
    let report = &h.wait_reports(1).await[0];
    assert_eq!(report["ended"], "client_gone");
    assert_eq!(report["terminal_sent"], false);
}

#[tokio::test]
async fn a_stream_that_closes_before_any_body_is_an_opening_failure() {
    let h = harness(true).await;
    h.upstream(vec![sse(&[])]);
    h.record(vec![(
        "respond",
        502,
        "application/json",
        json!({"error": {"message": "closed"}}).to_string(),
    )]);
    let answer = h.responses(true).await;
    assert_eq!(answer.status(), StatusCode::BAD_GATEWAY);
    let report = &h.reports()[0];
    assert_eq!(report["phase"], "response");
    assert_eq!(report["transport_error"], "closed_before_body");
}

#[tokio::test]
async fn a_missing_responses_endpoint_relays_the_transcoded_stream() {
    let h = harness(true).await;
    h.upstream(vec![Upstream::Json(404, json!({"error": "not found"}))]);
    let transcoded = format!("{CREATED}{COMPLETED}");
    h.record(vec![(
        "respond",
        200,
        "text/event-stream; charset=utf-8",
        transcoded.clone(),
    )]);
    let answer = h.responses(true).await;
    assert_eq!(answer.status(), StatusCode::OK);
    assert_eq!(answer.text().await.unwrap(), transcoded);
    assert_eq!(h.reports()[0]["upstream"]["status"], 404);
}

#[tokio::test]
async fn a_record_that_cannot_be_reached_is_a_gateway_error() {
    let h = harness(true).await;
    h.upstream(vec![Upstream::Json(200, json!({}))]);
    // A record answer without an action, as a 500 from Python would be.
    h.record(vec![("", 500, "text/plain", "boom".to_owned())]);
    let answer = h.responses(false).await;
    assert_eq!(answer.status(), StatusCode::BAD_GATEWAY);
    let body: Value = serde_json::from_str(&answer.text().await.unwrap()).unwrap();
    assert!(
        body["error"]["message"]
            .as_str()
            .unwrap()
            .contains("unavailable")
    );
}

#[tokio::test]
async fn an_upgrade_is_tunnelled_to_python_both_ways() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    // A Python stand-in that accepts the upgrade and echoes what it gets.
    let python = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let python_addr = python.local_addr().unwrap();
    let head_seen = Arc::new(Mutex::new(String::new()));
    let seen = Arc::clone(&head_seen);
    tokio::spawn(async move {
        let (mut socket, _) = python.accept().await.unwrap();
        let mut head = Vec::new();
        let mut byte = [0_u8; 1];
        while !head.ends_with(b"\r\n\r\n") {
            socket.read_exact(&mut byte).await.unwrap();
            head.push(byte[0]);
        }
        *seen.lock().unwrap() = String::from_utf8_lossy(&head).to_lowercase();
        socket
            .write_all(b"HTTP/1.1 101 Switching Protocols\r\nconnection: upgrade\r\nupgrade: websocket\r\n\r\n")
            .await
            .unwrap();
        let mut buf = [0_u8; 64];
        let n = socket.read(&mut buf).await.unwrap();
        socket.write_all(&buf[..n]).await.unwrap();
    });

    let backend = Backend::new(
        &format!("http://{python_addr}"),
        SECRET,
        Upstreams::from_env(&Env::default()).unwrap(),
    )
    .unwrap();
    let app = gateway_http::app();
    let gateway = Gateway::new(
        app.router,
        app.routes,
        GatewayMiddleware::from_env(&Env::default()).unwrap(),
    )
    .with_backend(Some(backend));
    let bound = bind("127.0.0.1", 0).await.unwrap();
    let addr = bound.addresses()[0];
    let (_signals, signal_rx) = mpsc::unbounded_channel::<Signal>();
    tokio::spawn(serve(
        bound,
        gateway,
        TrustedHosts::default(),
        Signals::from_channel(signal_rx),
        SILENT,
        None,
    ));

    let mut client = tokio::net::TcpStream::connect(addr).await.unwrap();
    client
        .write_all(
            b"GET /openai/v1/responses HTTP/1.1\r\nhost: x\r\nconnection: Upgrade\r\nupgrade: websocket\r\nsec-websocket-key: dGVzdC1rZXktMDAwMDAwMA==\r\nsec-websocket-version: 13\r\n\r\n",
        )
        .await
        .unwrap();
    let mut head = Vec::new();
    let mut byte = [0_u8; 1];
    while !head.ends_with(b"\r\n\r\n") {
        tokio::time::timeout(Duration::from_secs(5), client.read_exact(&mut byte))
            .await
            .expect("no 101")
            .unwrap();
        head.push(byte[0]);
    }
    let head = String::from_utf8_lossy(&head).to_lowercase();
    assert!(head.starts_with("http/1.1 101"), "{head}");
    assert!(head.contains("upgrade: websocket"), "{head}");
    client.write_all(b"frame-bytes").await.unwrap();
    let mut echo = [0_u8; 11];
    tokio::time::timeout(Duration::from_secs(5), client.read_exact(&mut echo))
        .await
        .expect("no echo")
        .unwrap();
    assert_eq!(&echo, b"frame-bytes");
    let seen = head_seen.lock().unwrap().clone();
    assert!(seen.contains("upgrade: websocket"), "{seen}");
    assert!(
        seen.contains("sec-websocket-key: dgvzdc1rzxktmdawmdawma=="),
        "{seen}"
    );
    assert!(!seen.contains(INTERNAL_AUTH_HEADER), "{seen}");
}
