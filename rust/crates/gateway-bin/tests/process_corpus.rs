//! Replays the process corpus (`backend/tests/fixtures/gateway_process/`)
//! against the built binary: the same arguments and environment, the same
//! requests and signals, and the same normalised output and exit.
//!
//! The Python recorder is `backend/tests/gateway_process/recorder.py`; this
//! file mirrors it. What Python prints that this binary does not reproduce
//! is removed from the Python side by the named rules in
//! [`python_only`], each with its reason; cases the binary handles
//! differently by decision are listed in [`DIFFERENT`].

use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::{Shutdown, SocketAddr, TcpListener, TcpStream};
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use regex::Regex;
use serde_json::{Map, Value, json};

const BIN: &str = env!("CARGO_BIN_EXE_preloop-gateway");

/// The environment every recorded case starts from (`recorder.BASE_ENV`).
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

const READY: Duration = Duration::from_secs(30);
const AFTER_SIGNAL: Duration = Duration::from_secs(3);
const EXIT: Duration = Duration::from_secs(30);

/// The request Python holds open is `POST /openai/v1/chat/completions`,
/// which reads its body. This binary has no chat route yet (T3.x), so it
/// holds `POST /__test/echo` (the `test-routes` feature), which also reads
/// its body. The two paths and their
/// final statuses (Python fails on the unreachable database) are masked.
const PYTHON_HELD: &str = "/openai/v1/chat/completions";
const RUST_HELD: &str = "/__test/echo";
const HELD_BODY: &[u8] = br#"{"model": "m", "messages": []}"#;

/// Cases this binary handles differently by decision.
const DIFFERENT: &[(&str, &str)] = &[(
    "gp.role.unknown",
    "An unknown PRELOOP_SERVICE_ROLE makes Python serve an application \
         without the gateway routes, logging in plain text. This binary serves \
         only the gateway role and refuses any other at startup, as it does \
         for api and all.",
)];

/// Cases compared on their events and exit only.
const EVENTS_ONLY: &[(&str, &str)] = &[(
    "gp.args.debug",
    "--debug runs uvicorn's reloader, which logs plain-text reloader lines \
     and serves from a worker. This binary has no reloader: it serves as \
     without --debug and, like the reloader, exits 0 on a signal.",
)];

/// Requests whose status is not compared, and why.
const UNPORTED_STATUS: &[(&str, &str, &str)] = &[
    (
        "GET",
        "/openai/v1/models",
        "the model routes are not ported yet (T3.x); Python answers 500 on \
         the unreachable database",
    ),
    (
        "HEAD",
        "/api/v1/ping",
        "Python's GET routes answer HEAD with 405; axum routes it to GET. \
         The HTTP-surface slice ports 405 and HEAD",
    ),
];

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_process")
}

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn http_status(host: &str, port: u16, method: &str, path: &str) -> Option<u16> {
    let addr: SocketAddr = format!(
        "{}:{port}",
        if host.contains(':') {
            format!("[{host}]")
        } else {
            host.to_owned()
        }
    )
    .parse()
    .ok()?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_secs(1)).ok()?;
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .ok()?;
    write!(
        stream,
        "{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
    )
    .ok()?;
    let mut head = [0_u8; 32];
    let n = stream.read(&mut head).ok()?;
    let text = String::from_utf8_lossy(&head[..n]).into_owned();
    let mut rest = Vec::new();
    let _ = stream.read_to_end(&mut rest);
    text.split_whitespace().nth(1)?.parse().ok()
}

fn accepts(host: &str, port: u16) -> bool {
    let addr: SocketAddr = if host.contains(':') {
        format!("[{host}]:{port}")
    } else {
        format!("{host}:{port}")
    }
    .parse()
    .unwrap();
    TcpStream::connect_timeout(&addr, Duration::from_secs(1)).is_ok()
}

fn exited_within(child: &mut Child, wait: Duration) -> bool {
    let deadline = Instant::now() + wait;
    loop {
        if child.try_wait().unwrap().is_some() {
            return true;
        }
        if Instant::now() > deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// Signal the child unless it has exited, as `Popen.send_signal` does.
fn send_signal(child: &mut Child, name: &str) {
    let flag = match name {
        "SIGTERM" => "-TERM",
        "SIGINT" => "-INT",
        other => panic!("signal {other}"),
    };
    if child.try_wait().unwrap().is_none() {
        let _ = Command::new("kill")
            .args([flag, &child.id().to_string()])
            .stderr(Stdio::null())
            .status();
    }
}

/// A unique empty working directory, like the recorder's temporary one.
fn workdir(case: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "preloop-process-corpus-{}-{case}",
        std::process::id()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("cwd")).unwrap();
    dir
}

struct Run {
    ready: bool,
    events: Vec<Value>,
    exit: Value,
    stdout: String,
    stderr: String,
    port: u16,
    pid: u32,
    cwd: PathBuf,
}

/// The loopback address that answers `/api/v1/ping`, once one does.
fn wait_ready(child: &mut Child, port: u16) -> Option<&'static str> {
    let deadline = Instant::now() + READY;
    while Instant::now() < deadline && child.try_wait().unwrap().is_none() {
        for candidate in ["127.0.0.1", "::1"] {
            if http_status(candidate, port, "GET", "/api/v1/ping") == Some(200) {
                return Some(candidate);
            }
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    None
}

/// One recorded action, and what it saw.
fn perform(
    action: &[String],
    child: &mut Child,
    target: &str,
    port: u16,
    held: &mut Option<TcpStream>,
    event: &mut Map<String, Value>,
) {
    match action[0].as_str() {
        "request" => {
            event.insert(
                "status".into(),
                json!(http_status(target, port, &action[1], &action[2])),
            );
        }
        "binds" => {
            event.insert(
                "accepts".into(),
                json!({"127.0.0.1": accepts("127.0.0.1", port), "::1": accepts("::1", port)}),
            );
        }
        "hold" => {
            let mut stream = TcpStream::connect((target, port)).unwrap();
            write!(
                stream,
                "POST {RUST_HELD} HTTP/1.1\r\nHost: gateway\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                HELD_BODY.len()
            )
            .unwrap();
            stream.write_all(&HELD_BODY[..5]).unwrap();
            std::thread::sleep(Duration::from_millis(500));
            *held = Some(stream);
        }
        "release" => {
            let stream = held.as_mut().expect("release without hold");
            stream
                .set_read_timeout(Some(Duration::from_secs(10)))
                .unwrap();
            let status = stream.write_all(&HELD_BODY[5..]).ok().and_then(|()| {
                let mut reply = [0_u8; 64];
                let n = stream.read(&mut reply).ok()?;
                String::from_utf8_lossy(&reply[..n])
                    .split_whitespace()
                    .nth(1)?
                    .parse::<u16>()
                    .ok()
            });
            event.insert("status".into(), json!(status));
        }
        "signal" => {
            send_signal(child, &action[1]);
            let exited = exited_within(child, AFTER_SIGNAL);
            event.insert("exited".into(), json!(exited));
            if !exited {
                event.insert("accepts".into(), json!(accepts(target, port)));
            }
        }
        other => panic!("unknown action {other}"),
    }
}

/// Run one case the way `recorder.run_case` does.
fn run_case(case: &Value) -> Run {
    let id = case["id"].as_str().unwrap();
    let port = free_port();
    let with_port = |s: &str| s.replace("<port>", &port.to_string());
    let mut env: BTreeMap<String, String> = BASE_ENV
        .iter()
        .map(|(k, v)| ((*k).to_owned(), with_port(v)))
        .collect();
    for (key, value) in case["env"].as_object().unwrap() {
        match value.as_str() {
            Some(value) => env.insert(key.clone(), with_port(value)),
            None => env.remove(key),
        };
    }
    let argv: Vec<String> = case["argv"]
        .as_array()
        .unwrap()
        .iter()
        .map(|a| with_port(a.as_str().unwrap()))
        .collect();
    let actions: Vec<Vec<String>> = case["events"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| {
            e["action"]
                .as_array()
                .unwrap()
                .iter()
                .map(|a| a.as_str().unwrap().to_owned())
                .collect()
        })
        .collect();
    let dir = workdir(id);
    let cwd = dir.join("cwd");
    let occupied =
        (id == "gp.bind.in_use").then(|| TcpListener::bind(("127.0.0.1", port)).unwrap());
    let mut command = Command::new(BIN);
    command
        .args(&argv)
        .current_dir(&cwd)
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .envs(&env)
        .stdin(Stdio::null())
        .stdout(std::fs::File::create(dir.join("stdout.log")).unwrap())
        .stderr(std::fs::File::create(dir.join("stderr.log")).unwrap());
    let mut child = command.spawn().unwrap();
    let pid = child.id();
    let host = if actions.is_empty() {
        exited_within(&mut child, EXIT);
        None
    } else {
        wait_ready(&mut child, port)
    };
    let target = host.unwrap_or("127.0.0.1");
    let mut held: Option<TcpStream> = None;
    let mut events = Vec::new();
    for action in &actions {
        let mut event = Map::new();
        event.insert("action".into(), json!(action));
        perform(action, &mut child, target, port, &mut held, &mut event);
        events.push(Value::Object(event));
    }
    let exit = if exited_within(&mut child, EXIT) {
        let status = child.wait().unwrap();
        match (status.code(), status.signal()) {
            (Some(code), _) => json!({"code": code}),
            (None, Some(15)) => json!({"signal": "SIGTERM"}),
            (None, Some(2)) => json!({"signal": "SIGINT"}),
            (None, Some(other)) => json!({"signal": format!("signal {other}")}),
            (None, None) => json!({"still_running": true}),
        }
    } else {
        child.kill().unwrap();
        child.wait().unwrap();
        json!({"killed_after_timeout": true})
    };
    if let Some(stream) = held {
        let _ = stream.shutdown(Shutdown::Both);
    }
    drop(occupied);
    let stdout = std::fs::read_to_string(dir.join("stdout.log")).unwrap();
    let stderr = std::fs::read_to_string(dir.join("stderr.log")).unwrap();
    let _ = std::fs::remove_dir_all(&dir);
    Run {
        ready: host.is_some(),
        events,
        exit,
        stdout,
        stderr,
        port,
        pid,
        cwd,
    }
}

struct Masks {
    pid: Regex,
    port: Regex,
    client: Regex,
    color_pid: Regex,
    errno: Regex,
    held: Regex,
    unported: Vec<Regex>,
}

impl Masks {
    fn new(port: u16, pid: u32) -> Self {
        Self {
            pid: Regex::new(&format!(r"\b{pid}\b")).unwrap(),
            port: Regex::new(&format!(r"(^|[^\d.]){port}\b")).unwrap(),
            client: Regex::new(
                r#"(\d+\.\d+\.\d+\.\d+|\[[0-9a-f:]+\]|[0-9a-f]*:[0-9a-f:]+):\d+ - ""#,
            )
            .unwrap(),
            color_pid: Regex::new(r"(process \[(?:\x1b\[36m)?)\d+").unwrap(),
            errno: Regex::new(r"\[Errno -?\d+\]").unwrap(),
            held: Regex::new(&format!(
                r#""POST ({}|{}) HTTP/1\.1" \d+"#,
                regex::escape(PYTHON_HELD),
                regex::escape(RUST_HELD)
            ))
            .unwrap(),
            unported: UNPORTED_STATUS
                .iter()
                .map(|(method, path, _)| {
                    Regex::new(&format!(
                        r#""{method} {} HTTP/1\.1" \d+"#,
                        regex::escape(path)
                    ))
                    .unwrap()
                })
                .collect(),
        }
    }

    /// The recorder's masks, applied to this binary's output.
    fn rust(&self, text: &str, cwd: &Path) -> String {
        let text = text.replace(&cwd.display().to_string(), "<cwd>");
        let text = self.pid.replace_all(&text, "<pid>");
        let text = self.port.replace_all(&text, "${1}<port>");
        let text = self
            .client
            .replace_all(&text, "${1}:<client-port> - \"")
            .into_owned();
        let text = self.color_pid.replace_all(&text, "${1}<pid>");
        Regex::new(r"<object object at 0x[0-9a-f]+>")
            .unwrap()
            .replace_all(&text, "<object object at <address>>")
            .into_owned()
    }

    /// Masks both sides get: platform error numbers and texts, the held
    /// request, and statuses of requests this binary does not serve yet.
    fn common(&self, text: &str) -> String {
        let mut text = self.errno.replace_all(text, "[Errno <n>]").into_owned();
        for gai in [
            "nodename nor servname provided, or not known",
            "Name or service not known",
        ] {
            text = text.replace(gai, "<unknown host>");
        }
        let mut text = self
            .held
            .replace_all(&text, "\"POST <held> HTTP/1.1\" <status>")
            .into_owned();
        for (pattern, (method, path, _)) in self.unported.iter().zip(UNPORTED_STATUS) {
            text = pattern
                .replace_all(&text, format!("\"{method} {path} HTTP/1.1\" <status>"))
                .into_owned();
        }
        text
    }
}

/// Lines and records the way the recorder stores them.
fn rust_stream(raw: &str, masks: &Masks, cwd: &Path, scope: &str) -> Vec<Value> {
    let mut out = Vec::new();
    for line in raw.lines() {
        match serde_json::from_str::<Value>(line) {
            Ok(Value::Object(mut record)) => {
                let name = record["name"].as_str().unwrap_or_default().to_owned();
                let level = record["levelname"].as_str().unwrap_or_default().to_owned();
                let kept = name.starts_with("uvicorn")
                    || (scope == "contract"
                        && ["WARNING", "ERROR", "CRITICAL"].contains(&level.as_str()));
                if !kept {
                    continue;
                }
                for value in record.values_mut() {
                    if let Value::String(text) = value {
                        *text = masks.rust(text, cwd);
                    }
                }
                record.insert("asctime".into(), json!("<time>"));
                out.push(json!({"record": record}));
            }
            _ => out.push(json!({"text": masks.rust(line, cwd)})),
        }
    }
    out
}

/// Remove what Python prints and this binary does not, by rule.
fn python_only(stream: &[Value]) -> Vec<Value> {
    let loguru = Regex::new(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ \|").unwrap();
    let mut out = Vec::new();
    let mut in_validation = false;
    for item in stream {
        if let Some(text) = item.get("text").and_then(Value::as_str) {
            // Rule: Python's tracebacks. This binary prints the exception
            // lines a traceback ends with, without the frames' header.
            if text == "Traceback (most recent call last):" {
                continue;
            }
            // Rule: pydantic's per-field detail lines. This binary names
            // the failing readers instead.
            if in_validation {
                continue;
            }
            in_validation = text.starts_with("pydantic_core._pydantic_core.ValidationError:");
            // Rule: loguru's text lines come from database helpers the
            // gateway role does not run yet.
            if loguru.is_match(text) || text.starts_with("<time> | ") {
                continue;
            }
            out.push(item.clone());
            continue;
        }
        let record = &item["record"];
        let name = record["name"].as_str().unwrap_or_default();
        let message = record["message"].as_str().unwrap_or_default();
        // Rule: records from Python's application code other than the
        // settings module come from routes and workers this binary does
        // not have (they fail on the unreachable database).
        if !name.starts_with("uvicorn") && name != "preloop.config" {
            continue;
        }
        // Rule: Python exceptions uvicorn logs with their traceback
        // (cancelled tasks, database errors) have no Rust counterpart.
        if record.get("exc_info").is_some()
            || message.starts_with("Traceback (most recent call last):")
        {
            continue;
        }
        out.push(item.clone());
    }
    out
}

/// Remove this binary's own explanations that stand where Python logs a
/// traceback: the role refusal.
fn rust_only(stream: Vec<Value>) -> Vec<Value> {
    let mut out = Vec::new();
    let mut in_validation = false;
    for item in stream {
        if let Some(text) = item.get("text").and_then(Value::as_str) {
            if in_validation {
                continue;
            }
            in_validation = text.starts_with("pydantic_core._pydantic_core.ValidationError:");
        }
        if item["record"]["message"]
            .as_str()
            .is_some_and(|m| m.starts_with("PRELOOP_SERVICE_ROLE="))
        {
            continue;
        }
        out.push(item);
    }
    out
}

fn common_stream(stream: Vec<Value>, masks: &Masks) -> Vec<Value> {
    stream
        .into_iter()
        .map(|mut item| {
            if let Some(Value::String(text)) = item.get_mut("text") {
                *text = masks.common(text);
            }
            if let Some(Value::Object(record)) = item.get_mut("record") {
                for value in record.values_mut() {
                    if let Value::String(text) = value {
                        *text = masks.common(text);
                    }
                }
            }
            item
        })
        .collect()
}

fn common_events(events: &[Value]) -> Vec<Value> {
    events
        .iter()
        .map(|event| {
            let mut event = event.clone();
            let action: Vec<&str> = event["action"]
                .as_array()
                .unwrap()
                .iter()
                .map(|a| a.as_str().unwrap())
                .collect();
            let unported = action.len() == 3
                && UNPORTED_STATUS
                    .iter()
                    .any(|(m, p, _)| action[1] == *m && action[2] == *p);
            if action[0] == "release" || unported {
                event["status"] = json!("<status>");
            }
            event
        })
        .collect()
}

fn diff(case: &str, label: &str, expected: &Value, actual: &Value) -> Option<String> {
    (expected != actual).then(|| {
        format!(
            "{case}: {label} differs\n  python: {}\n  rust:   {}",
            serde_json::to_string_pretty(expected).unwrap(),
            serde_json::to_string_pretty(actual).unwrap()
        )
    })
}

fn check(case: &Value) -> Vec<String> {
    let id = case["id"].as_str().unwrap();
    let run = run_case(case);
    let masks = Masks::new(run.port, run.pid);
    let scope = case["logs"].as_str().unwrap();
    let mut problems = Vec::new();
    problems.extend(diff(id, "ready", &case["ready"], &json!(run.ready)));
    problems.extend(diff(
        id,
        "events",
        &json!(common_events(case["events"].as_array().unwrap())),
        &json!(common_events(&run.events)),
    ));
    problems.extend(diff(id, "exit", &case["exit"], &run.exit));
    if EVENTS_ONLY.iter().any(|(skip, _)| *skip == id) {
        return problems;
    }
    for stream in ["stdout", "stderr"] {
        let raw = if stream == "stdout" {
            &run.stdout
        } else {
            &run.stderr
        };
        let expected = common_stream(python_only(case[stream].as_array().unwrap()), &masks);
        let actual = common_stream(rust_only(rust_stream(raw, &masks, &run.cwd, scope)), &masks);
        problems.extend(diff(id, stream, &json!(expected), &json!(actual)));
    }
    problems
}

#[test]
fn the_binary_replays_the_process_corpus() {
    let mut cases = Vec::new();
    for entry in std::fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_some_and(|e| e == "json") {
            let case: Value =
                serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
            cases.push(case);
        }
    }
    assert!(cases.len() > 40, "only {} process cases", cases.len());
    for (id, reason) in DIFFERENT.iter().chain(EVENTS_ONLY) {
        assert!(reason.len() > 40, "{id} needs a reason");
        assert!(
            cases.iter().any(|c| c["id"] == *id),
            "{id} is listed but has no fixture"
        );
    }
    let problems: Vec<String> = std::thread::scope(|scope| {
        let handles: Vec<_> = cases
            .iter()
            .filter(|case| !DIFFERENT.iter().any(|(id, _)| case["id"] == *id))
            .map(|case| scope.spawn(move || check(case)))
            .collect();
        handles
            .into_iter()
            .flat_map(|handle| handle.join().unwrap())
            .collect()
    });
    assert!(problems.is_empty(), "{}", problems.join("\n\n"));
}
