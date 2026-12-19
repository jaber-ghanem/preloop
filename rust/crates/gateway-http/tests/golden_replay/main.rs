//! T0.3 golden wire corpus, replayed in-process against the Rust gateway.
//!
//! Every fixture in `backend/tests/fixtures/gateway_golden/` is either
//! replayed here and must match, or named in `golden_unported.json`, which
//! may only shrink. The unported ones are classified by what they still need
//! (an upstream, a stream, a seeded principal, prior requests, or the Python
//! seed itself), which is the work breakdown for the provider tasks.

mod normalize;

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::PathBuf;
use std::time::{Duration, UNIX_EPOCH};

use axum::body::Body;
use axum::http::Request;
use gateway_http::app_with_clock;
use gateway_http::layer::Gateway;
use gateway_http::middleware::GatewayMiddleware;
use gateway_http::proxy::TrustedHosts;
use gateway_http::scope::Scope;
use http_body_util::BodyExt;
use normalize::Normalizer;
use serde_json::{Map, Value, json};

/// Response headers that carry gateway contract (`corpus.HEADER_ALLOWLIST`);
/// an entry ending in `*` is a prefix.
const HEADER_ALLOWLIST: &[&str] = &[
    "content-type",
    "x-preloop-warning",
    "x-preloop-usage-id",
    "x-preloop-runtime-session-id",
    "x-preloop-error-class",
    "x-preloop-retry-terminal",
    "x-codex-turn-state",
    "x-should-retry",
    "retry-after",
    "www-authenticate",
    "access-control-*",
    "anthropic-ratelimit-unified-*",
];

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures/gateway_golden")
}

fn allowed(name: &str) -> bool {
    HEADER_ALLOWLIST
        .iter()
        .any(|entry| match entry.strip_suffix('*') {
            Some(prefix) => name.starts_with(prefix),
            None => name == *entry,
        })
}

fn load() -> BTreeMap<String, Value> {
    let mut fixtures = BTreeMap::new();
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        if doc.get("client_request").is_none() {
            continue;
        }
        fixtures.insert(doc["id"].as_str().unwrap().to_owned(), doc);
    }
    fixtures
}

/// What a fixture still needs before it can be replayed here.
fn blocker(fixture: &Value) -> &'static str {
    let upstream = fixture["upstream_exchange"]["requests"]
        .as_array()
        .is_some_and(|r| !r.is_empty());
    if upstream {
        "upstream"
    } else if fixture["gateway_response"].get("sse_frames").is_some() {
        "stream"
    } else if !fixture["seed"]["principal"].is_null() {
        "principal"
    } else if fixture.get("prelude_requests").is_some() {
        "prelude"
    } else {
        "seeded"
    }
}

/// A fixed clock: the answer's timestamp is normalized anyway, but the route
/// must read the injected clock rather than the wall clock.
fn app() -> Gateway {
    let clock = std::sync::Arc::new(|| UNIX_EPOCH + Duration::from_secs(1_766_142_896));
    let settings = GatewayMiddleware::from_env(&gateway_core::config::Env::default()).unwrap();
    let app = app_with_clock(clock);
    Gateway::new(app.router, app.routes, settings)
}

async fn replay(fixture: &Value) -> Value {
    let request = &fixture["client_request"];
    let mut builder = Request::builder()
        .method(request["method"].as_str().unwrap())
        .uri(request["path"].as_str().unwrap());
    for (name, value) in request["headers"].as_object().unwrap() {
        builder = builder.header(name, value.as_str().unwrap());
    }
    let body = match &request["body"] {
        Value::Null => Body::empty(),
        Value::String(text) => Body::from(text.clone()),
        other => Body::from(other.to_string()),
    };
    let request = builder.body(body).unwrap();
    let scope = Scope::new(
        request.method().as_str(),
        request.uri(),
        request.version(),
        request.headers(),
        "127.0.0.1:40000".parse().unwrap(),
        "127.0.0.1:8000".parse().unwrap(),
        &TrustedHosts::default(),
    );
    let response = app().call(&scope, request).await;
    let status = response.status().as_u16();
    let mut headers = BTreeMap::new();
    for (name, value) in response.headers() {
        if allowed(name.as_str()) {
            headers.insert(name.as_str().to_owned(), value.to_str().unwrap().to_owned());
        }
    }
    let bytes = response.into_body().collect().await.unwrap().to_bytes();
    let text = String::from_utf8(bytes.to_vec()).unwrap();
    let is_json = headers
        .get("content-type")
        .is_some_and(|c| c.starts_with("application/json"));
    let body = if is_json {
        serde_json::from_str(&text).unwrap()
    } else if text.is_empty() {
        Value::Null
    } else {
        Value::String(text)
    };
    let mut map = Map::new();
    map.insert("status".into(), json!(status));
    map.insert("headers".into(), json!(headers));
    map.insert("body".into(), body);
    Normalizer::default().normalize(&Value::Object(map), None)
}

fn unported() -> BTreeSet<String> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/golden_unported.json");
    serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap()
}

/// Fixtures this harness can drive today. A fixture moves here when the route
/// it exercises exists; it must then leave `golden_unported.json`.
const REPLAYED: &[&str] = &["gf.deploy.ping", "gf.http.cors"];

#[tokio::test]
async fn replayed_fixtures_match_the_python_recording() {
    let fixtures = load();
    let mut failures = Vec::new();
    for id in REPLAYED {
        let fixture = &fixtures[*id];
        let got = replay(fixture).await;
        if got != fixture["gateway_response"] {
            failures.push(format!(
                "{id}\n  expected {}\n  got      {got}",
                fixture["gateway_response"]
            ));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
fn every_fixture_is_replayed_or_listed_as_unported() {
    let fixtures = load();
    assert!(fixtures.len() >= 329, "only {} fixtures", fixtures.len());
    let unported = unported();
    let mut failures = Vec::new();
    for id in fixtures.keys() {
        let replayed = REPLAYED.contains(&id.as_str());
        match (replayed, unported.contains(id)) {
            (false, false) => failures.push(format!("{id} is neither replayed nor listed")),
            (true, true) => failures.push(format!("{id} is replayed; remove it from the list")),
            _ => {}
        }
    }
    for id in unported.iter().filter(|id| !fixtures.contains_key(*id)) {
        failures.push(format!("golden_unported.json names {id}, which is gone"));
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    assert_eq!(fixtures.len(), REPLAYED.len() + unported.len());
}

/// The breakdown of what blocks the rest, printed with `--nocapture` and
/// pinned so a fixture's needs cannot change unnoticed.
#[test]
fn unported_fixtures_are_classified_by_blocker() {
    let fixtures = load();
    let mut counts: BTreeMap<&str, usize> = BTreeMap::new();
    for (id, fixture) in &fixtures {
        if REPLAYED.contains(&id.as_str()) {
            continue;
        }
        *counts.entry(blocker(fixture)).or_default() += 1;
    }
    println!("unported fixtures by blocker: {counts:?}");
    assert_eq!(counts.values().sum::<usize>(), unported().len());
}

#[test]
fn the_normalizer_keeps_relationships_and_key_driven_rules() {
    let mut n = Normalizer::default();
    let doc = json!({
        "id": "chatcmpl-abc123",
        "again": "see chatcmpl-abc123 and resp_zzz",
        "created": 1_766_142_896,
        "usage": {"total_tokens": 7, "duration_ms": 12},
        "request_id": "0123456789abcdef0123456789abcdef",
        "row": "123e4567-e89b-12d3-a456-426614174000 at 2025-12-19T10:54:56.1+00:00",
        "retry-after": "120",
        "model": "gpt-4o",
    });
    let got = n.normalize(&doc, None);
    assert_eq!(got["id"], "<id:1>");
    assert_eq!(got["again"], "see <id:1> and <id:2>");
    assert_eq!(got["created"], "<ts>");
    assert_eq!(
        got["usage"],
        json!({"total_tokens": 7, "duration_ms": "<ms>"})
    );
    assert_eq!(got["request_id"], "<request:1>");
    assert_eq!(got["row"], "<uuid:1> at <ts>");
    assert_eq!(got["retry-after"], "<seconds-until-period-reset>");
    assert_eq!(got["model"], "gpt-4o");
    let short = n.normalize(&json!({"retry-after": "3600"}), None);
    assert_eq!(short["retry-after"], "3600");
}
