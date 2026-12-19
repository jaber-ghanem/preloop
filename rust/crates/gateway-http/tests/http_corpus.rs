//! T2.3: header sanitation and CORS against the Python HTTP corpus
//! (`backend/tests/fixtures/gateway_http/`). The other groups are replayed by
//! `gateway-core`.

use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use gateway_http::cors::{CorsDecision, CorsPolicy};
use gateway_http::headers::{WARNING_HEADER_MAX_LEN, sanitize_header_value};
use serde_json::{Value, json};

fn load(group: &str) -> Vec<Value> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_http")
        .join(format!("{group}.json"));
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    doc["cases"].as_array().unwrap().clone()
}

#[test]
fn sanitized_headers_match_python() {
    let cases = load("sanitize_header");
    assert!(cases.len() > 10);
    for case in &cases {
        let max_len = case["max_len"]
            .as_u64()
            .map_or(WARNING_HEADER_MAX_LEN, |m| usize::try_from(m).unwrap());
        let got = sanitize_header_value(case["value"].as_str().unwrap(), max_len);
        assert_eq!(got, case["expect"]["value"].as_str().unwrap(), "{case}");
    }
}

/// What the harness's downstream route sends before the middleware runs.
fn downstream() -> BTreeMap<String, String> {
    BTreeMap::from([
        ("x-preloop-runtime-session-id".to_owned(), "s".to_owned()),
        ("content-type".to_owned(), "application/json".to_owned()),
    ])
}

fn answer(case: &Value) -> Value {
    let input = &case["input"];
    let policy = CorsPolicy::from_flags(false, input["mode"] == "all");
    let request: BTreeMap<String, String> = input["headers"]
        .as_object()
        .unwrap()
        .iter()
        .map(|(k, v)| (k.to_lowercase(), v.as_str().unwrap().to_owned()))
        .collect();
    let lookup = |name: &str| request.get(name).cloned();
    match policy.decide(input["method"].as_str().unwrap(), &lookup) {
        CorsDecision::Preflight {
            status,
            headers,
            body,
        } => {
            let mut map: BTreeMap<String, String> = headers
                .into_iter()
                .map(|(k, v)| (k.to_lowercase(), v))
                .collect();
            // `PlainTextResponse` adds its media type.
            map.insert(
                "content-type".to_owned(),
                "text/plain; charset=utf-8".to_owned(),
            );
            json!({ "status": status, "headers": map, "body": body })
        }
        CorsDecision::Simple { set, origin } => {
            let mut headers = downstream();
            for (name, value) in set {
                headers.insert(name.to_lowercase(), value);
            }
            if let Some(origin) = origin {
                headers.insert("access-control-allow-origin".to_owned(), origin);
                let vary = match headers.get("vary") {
                    Some(existing) => format!("{existing}, Origin"),
                    None => "Origin".to_owned(),
                };
                headers.insert("vary".to_owned(), vary);
            }
            json!({ "status": 200, "headers": headers, "body": "{\"ok\":true}" })
        }
    }
}

#[test]
fn cors_answers_match_python() {
    let cases = load("cors");
    assert!(cases.len() > 40);
    let mut failures = Vec::new();
    for (index, case) in cases.iter().enumerate() {
        let got = answer(case);
        if got != case["expect"] {
            failures.push(format!(
                "cors[{index}] {}\n  expected {}\n  got      {got}",
                case["input"], case["expect"]
            ));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}
