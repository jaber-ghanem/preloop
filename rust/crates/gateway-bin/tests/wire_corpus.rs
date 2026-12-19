//! Replays the wire corpus (`backend/tests/fixtures/gateway_wire/`) against
//! this binary: the same raw bytes, the same reads, the same masks as the
//! Python recorder (`backend/tests/gateway_wire/recorder.py`), and the same
//! uvicorn log records.
//!
//! [`KNOWN_GAPS`] lists the cases this binary still answers differently, each
//! with the reason. A listed case must still differ, so fixing one forces
//! taking it off the list.

use std::io::{ErrorKind, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use regex::Regex;
use serde_json::{Value, json};

const BIN: &str = env!("CARGO_BIN_EXE_preloop-gateway");

/// `recorder.BASE_ENV`.
const BASE_ENV: &[(&str, &str)] = &[
    ("PRELOOP_SERVICE_ROLE", "gateway"),
    ("PRELOOP_DISABLE_TELEMETRY", "true"),
    (
        "DATABASE_URL",
        "postgresql+psycopg://golden:golden@127.0.0.1:9/golden",
    ),
    ("SECRET_KEY", "config-corpus-signing-key-0123456789abcdef"),
    ("PORT", "<port>"),
];

/// Cases this binary answers differently, and why.
const KNOWN_GAPS: &[(&str, &str)] = &[
    (
        "gw.logs.access_redaction",
        "LiteLLM's access-log filter redacts credentials in the request line; \
         the Rust access log does not run it yet",
    ),
    (
        "gw.logs.access_long_target",
        "LiteLLM's access-log filter truncates request lines over 512 characters",
    ),
    (
        "gw.logs.access_disabled_paths",
        "LiteLLM's LITELLM_DISABLE_ACCESS_LOG_PATHS drops access records by path",
    ),
    (
        "gw.invalid.no_version",
        "llhttp serves a request line without a version as HTTP/0.9; hyper refuses it",
    ),
    (
        "gw.invalid.versions",
        "llhttp serves HTTP/2.0 request lines as HTTP/1.1 requests; hyper refuses them",
    ),
    (
        "gw.invalid.upgrade",
        "uvicorn hands a websocket upgrade to the websockets library, which \
         answers 403 in its own format",
    ),
    (
        "gw.headers.connection_close",
        "uvicorn keeps the connection open for `Connection: Close` (any other \
         spelling than `close`); hyper closes it",
    ),
    (
        "gw.headers.http10",
        "uvicorn honours `Connection: keep-alive` on HTTP/1.0 only to close \
         anyway; hyper keeps the connection open",
    ),
    (
        "gw.headers.many",
        "llhttp sets no header count limit; hyper's is bounded (10000 headers \
         get the invalid-request reply)",
    ),
    (
        "gw.path.long_target",
        "llhttp takes a request target of 65535 bytes; the http crate refuses \
         one over 65534 (and LiteLLM's filter truncates the access line)",
    ),
    (
        "gw.headers.expect_continue",
        "uvicorn keeps a connection whose request body the app never read and \
         discards the body; hyper closes it (draining would send 100 Continue)",
    ),
    (
        "gw.invalid.framing",
        "uvicorn runs the app for `Transfer-Encoding: gzip` before refusing; \
         hyper refuses the head",
    ),
];

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures/gateway_wire")
}

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

/// `encode_parts`: each part as latin-1 bytes, repeats expanded.
fn encode(parts: &[Value]) -> Vec<u8> {
    let mut out = Vec::new();
    for part in parts {
        let (text, times) = match part {
            Value::String(text) => (text.as_str(), 1),
            Value::Object(repeat) => (
                repeat["repeat"].as_str().unwrap(),
                usize::try_from(repeat["times"].as_u64().unwrap()).unwrap(),
            ),
            other => panic!("part {other}"),
        };
        let bytes: Vec<u8> = text
            .chars()
            .map(|c| u8::try_from(u32::from(c)).unwrap())
            .collect();
        for _ in 0..times {
            out.extend_from_slice(&bytes);
        }
    }
    out
}

/// `_read`: bytes until the peer closes or `seconds` pass.
fn read(stream: &mut TcpStream, seconds: f64) -> (Vec<u8>, bool, f64) {
    let started = Instant::now();
    let deadline = started + Duration::from_secs_f64(seconds);
    let mut out = Vec::new();
    let mut chunk = vec![0_u8; 65536];
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return (out, false, seconds);
        }
        stream.set_read_timeout(Some(left)).unwrap();
        match stream.read(&mut chunk) {
            Ok(0) => return (out, true, started.elapsed().as_secs_f64()),
            Ok(n) => out.extend_from_slice(&chunk[..n]),
            Err(e) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
                return (out, false, seconds);
            }
            Err(_) => return (out, true, started.elapsed().as_secs_f64()),
        }
    }
}

struct Masks {
    date: Regex,
    version: Regex,
    timestamp: Regex,
    port: Regex,
    client: Regex,
    object: Regex,
    pid: Regex,
}

impl Masks {
    fn new(port: u16, pid: u32) -> Self {
        Self {
            date: Regex::new(r"(?m)^(date|Date): [^\r\n]*").unwrap(),
            version: Regex::new(r"(?m)^preloop-server-version: [^\r\n]*").unwrap(),
            timestamp: Regex::new(r#""timestamp":"\d{4}-\d\d-\d\dT[\d:.]+\+00:00""#).unwrap(),
            port: Regex::new(&format!(r"(^|[^\d.]){port}\b")).unwrap(),
            client: Regex::new(
                r#"(\d+\.\d+\.\d+\.\d+|\[[0-9a-f:]+\]|[0-9a-f]*:[0-9a-f:]+):\d+ - ""#,
            )
            .unwrap(),
            object: Regex::new(r"<object object at 0x[0-9a-f]+>").unwrap(),
            pid: Regex::new(&format!(r"\b{pid}\b")).unwrap(),
        }
    }

    /// `mask_reply`.
    fn reply(&self, raw: &[u8]) -> String {
        let text: String = raw.iter().map(|&b| char::from(b)).collect();
        let text = self.date.replace_all(&text, "$1: <date>");
        let text = self
            .version
            .replace_all(&text, "preloop-server-version: <version>");
        let text = self.timestamp.replace_all(&text, r#""timestamp":"<time>""#);
        self.port.replace_all(&text, "${1}<port>").into_owned()
    }

    /// The recorder's `_mask` for log text.
    fn log(&self, text: &str) -> String {
        let text = self.pid.replace_all(text, "<pid>");
        let text = self.port.replace_all(&text, "${1}<port>");
        let text = self.client.replace_all(&text, r#"$1:<client-port> - ""#);
        self.object
            .replace_all(&text, "<object object at <address>>")
            .into_owned()
    }
}

fn ping_ok(port: u16) -> bool {
    let addr: SocketAddr = format!("127.0.0.1:{port}").parse().unwrap();
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_secs(1)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    if write!(
        stream,
        "GET /api/v1/ping HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
    )
    .is_err()
    {
        return false;
    }
    let mut reply = Vec::new();
    let _ = stream.read_to_end(&mut reply);
    reply.starts_with(b"HTTP/1.1 200 ")
}

/// Kills the binary if the case panics before stopping it.
struct Guard(Child);

impl Drop for Guard {
    fn drop(&mut self) {
        if self.0.try_wait().ok().flatten().is_none() {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

fn stop(child: &mut Child) {
    let _ = Command::new("kill")
        .args(["-TERM", &child.id().to_string()])
        .stderr(Stdio::null())
        .status();
    let deadline = Instant::now() + Duration::from_secs(30);
    while child.try_wait().unwrap().is_none() {
        if Instant::now() > deadline {
            let _ = child.kill();
            let _ = child.wait();
            return;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// Run `case` against a fresh binary and return its events and logs, as the
/// fixture records them.
fn run(case: &Value) -> (Value, Value) {
    let id = case["id"].as_str().unwrap();
    let port = free_port();
    let dir = std::env::temp_dir().join(format!("preloop-wire-corpus-{}-{id}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("cwd")).unwrap();
    let err_path = dir.join("stderr.log");
    let mut command = Command::new(BIN);
    command
        .current_dir(dir.join("cwd"))
        .env_clear()
        .stdout(Stdio::null())
        .stderr(std::fs::File::create(&err_path).unwrap());
    if let Ok(path) = std::env::var("PATH") {
        command.env("PATH", path);
    }
    let env = case["env"].as_object().unwrap();
    for (key, value) in BASE_ENV
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .chain(
            env.iter()
                .map(|(k, v)| (k.clone(), v.as_str().unwrap().to_owned())),
        )
    {
        command.env(key, value.replace("<port>", &port.to_string()));
    }
    let mut guard = Guard(command.spawn().unwrap());
    let child = &mut guard.0;
    let deadline = Instant::now() + Duration::from_secs(30);
    while !ping_ok(port) {
        assert!(
            Instant::now() < deadline && child.try_wait().unwrap().is_none(),
            "{id}: the binary did not start"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    let masks = Masks::new(port, child.id());
    let connect = || TcpStream::connect(("127.0.0.1", port)).unwrap();
    let mut stream = connect();
    let mut events = Vec::new();
    for event in case["events"].as_array().unwrap() {
        if let Some(parts) = event.get("send") {
            let _ = stream.write_all(&encode(parts.as_array().unwrap()));
            events.push(json!({ "send": parts }));
        } else if let Some(seconds) = event.get("read") {
            let seconds = seconds.as_f64().unwrap();
            let (raw, closed, after) = read(&mut stream, seconds);
            let mut seen = json!({
                "read": seconds,
                "reply": masks.reply(&raw),
                "closed": closed,
            });
            if closed {
                // `int(after)`: whole seconds, rounded down.
                #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
                let whole = after as u64;
                seen["closed_after"] = json!(whole);
            }
            events.push(seen);
        } else if event.get("connect").is_some() {
            stream = connect();
            events.push(json!({ "connect": true }));
        } else {
            panic!("{id}: event {event}");
        }
    }
    drop(stream);
    std::thread::sleep(Duration::from_millis(300));
    stop(child);
    let stderr = std::fs::read_to_string(&err_path).unwrap_or_default();
    let _ = std::fs::remove_dir_all(&dir);
    let mut logs = Vec::new();
    for line in stderr.lines() {
        let Ok(Value::Object(mut record)) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        let name = record["name"].as_str().unwrap_or_default().to_owned();
        let level = record["levelname"].as_str().unwrap_or_default().to_owned();
        if !(name == "uvicorn.access" || (name == "uvicorn.error" && level != "INFO")) {
            continue;
        }
        for value in record.values_mut() {
            if let Value::String(text) = value {
                *text = masks.log(text);
            }
        }
        record.insert("asctime".into(), json!("<time>"));
        logs.push(Value::Object(record));
    }
    (Value::Array(events), Value::Array(logs))
}

/// What differs between the fixture and this binary, if anything.
fn check(case: &Value) -> Option<String> {
    let (events, logs) = run(case);
    let mut out = Vec::new();
    for (label, expected, actual) in [
        ("events", &case["events"], &events),
        ("logs", &case["logs"], &logs),
    ] {
        if expected != actual {
            out.push(format!(
                "  {label}\n    expected {}\n    got      {}",
                serde_json::to_string_pretty(expected).unwrap(),
                serde_json::to_string_pretty(actual).unwrap()
            ));
        }
    }
    (!out.is_empty()).then(|| out.join("\n"))
}

#[test]
fn the_binary_replays_the_wire_corpus() {
    let mut cases: Vec<Value> = std::fs::read_dir(corpus_dir())
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|e| e == "json"))
        .map(|path| serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap())
        .collect();
    cases.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
    assert!(cases.len() >= 57, "{} cases", cases.len());
    let only = std::env::var("WIRE_CASE").ok();
    let queue = Mutex::new(
        cases
            .iter()
            .filter(|case| {
                only.as_deref()
                    .is_none_or(|only| case["id"].as_str().unwrap().contains(only))
            })
            .collect::<Vec<_>>(),
    );
    let results = Mutex::new(Vec::new());
    std::thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                loop {
                    let Some(case) = queue.lock().unwrap().pop() else {
                        break;
                    };
                    let diff = check(case);
                    results
                        .lock()
                        .unwrap()
                        .push((case["id"].as_str().unwrap().to_owned(), diff));
                }
            });
        }
    });
    let mut failures = Vec::new();
    let mut results = results.into_inner().unwrap();
    results.sort();
    for (id, diff) in results {
        let gap = KNOWN_GAPS.iter().find(|(gap, _)| *gap == id);
        match (gap, diff) {
            (None, Some(diff)) => failures.push(format!("{id} differs:\n{diff}")),
            (Some((_, reason)), None) => failures.push(format!(
                "{id} now matches; take it off KNOWN_GAPS ({reason})"
            )),
            _ => {}
        }
    }
    for (gap, _) in KNOWN_GAPS {
        assert!(
            cases.iter().any(|case| case["id"] == *gap),
            "KNOWN_GAPS names {gap}, which is not in the corpus"
        );
    }
    assert!(failures.is_empty(), "{}", failures.join("\n\n"));
}
