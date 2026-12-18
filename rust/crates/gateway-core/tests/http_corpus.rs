//! T2.3: the Rust error envelopes, detail extraction and secret scrubber
//! against the Python HTTP corpus (`backend/tests/fixtures/gateway_http/`).
//!
//! The `sanitize_header` and `cors` groups are replayed by `gateway-http`.
//! `KNOWN_DIFFERENCES` names cases the port deliberately answers differently;
//! it may only shrink, and each entry must still differ.

use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use gateway_core::errors::{
    ErrorOrigin, GatewayError, MAX_ALERT_UPSTREAM_BODY_CHARS, Provider, budget_denial_error,
    extract_upstream_error_detail, is_budget_denial, provider_message_from_label,
    reraise_as_budget_denial, summarize_upstream_body_for_alert, upstream_origin_message,
};
use gateway_core::scrub::scrub_with_rule_counts;
use serde_json::{Map, Value, json};

const ALL_GROUPS: &[&str] = &[
    "alert_summary",
    "cors",
    "denials",
    "detail_extraction",
    "errors",
    "origin_message",
    "sanitize_header",
    "scrub",
];
const REPLAYED_HERE: &[&str] = &[
    "alert_summary",
    "denials",
    "detail_extraction",
    "errors",
    "origin_message",
    "scrub",
];
const REPLAYED_BY_HTTP: &[&str] = &["cors", "sanitize_header"];

/// `(group, index)` pairs the port answers differently on purpose.
const KNOWN_DIFFERENCES: &[(&str, usize)] = &[];

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures/gateway_http")
}

fn load(group: &str) -> Vec<Value> {
    let path = corpus_dir().join(format!("{group}.json"));
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    doc["cases"].as_array().unwrap().clone()
}

fn headers_map(list: &[(String, String)]) -> Value {
    let map: BTreeMap<&str, &str> = list.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
    json!(map)
}

fn string_pairs(value: &Value) -> Option<Vec<(String, String)>> {
    value.as_object().map(|o| {
        o.iter()
            .map(|(k, v)| (k.clone(), v.as_str().unwrap().to_owned()))
            .collect()
    })
}

fn build_error(d: &Value) -> GatewayError {
    let provider = Provider::parse(d["provider"].as_str().unwrap()).unwrap();
    let mut e = GatewayError::new(
        provider,
        d["status_code"].as_i64().unwrap(),
        d["message"].as_str().unwrap(),
    );
    let s = |key: &str| d.get(key).and_then(Value::as_str).map(str::to_owned);
    e.error_type = s("error_type");
    e.param = s("param");
    e.code = s("code");
    e.error_class = s("error_class");
    e.retry_after_seconds = d.get("retry_after_seconds").and_then(Value::as_i64);
    e.terminal = d.get("terminal").and_then(Value::as_bool).unwrap_or(false);
    e.provider_detail = s("provider_detail");
    e.origin = d
        .get("origin")
        .and_then(Value::as_str)
        .and_then(ErrorOrigin::parse);
    e.upstream_provider = s("upstream_provider");
    e.upstream_status = d.get("upstream_status").and_then(Value::as_i64);
    e.request_id = s("request_id");
    e.cause = d.get("cause").and_then(Value::as_object).cloned();
    e.extra_response_headers = d.get("extra_response_headers").and_then(string_pairs);
    e
}

fn detail_json(raw: &str) -> Value {
    let d = extract_upstream_error_detail(raw);
    json!({
        "message": d.message,
        "provider_detail": d.provider_detail,
        "provider_name": d.provider_name,
        "error_type": d.error_type,
        "code": d.code,
    })
}

fn evaluate_denial(case: &Value) -> Value {
    let input = &case["input"];
    if case["kind"] == "build" {
        let mut e = budget_denial_error(
            input["provider"].as_str().unwrap(),
            input["reason"].as_str(),
            input["message"].as_str().unwrap(),
            input["reset_seconds"].as_f64(),
        );
        if let Some(extra) = input.get("extra_response_headers").and_then(string_pairs) {
            e.extra_response_headers = Some(extra);
        }
        return json!({
            "provider": e.provider.as_str(),
            "preloop_code": e.preloop_code(),
            "budget_reset_seconds": e.budget_reset_seconds,
            "is_budget_denial": is_budget_denial(&e),
            "payload": e.to_payload(),
            "headers": headers_map(&e.response_headers()),
        });
    }
    let mut e = build_error(&input["error"]);
    e.budget_reset_seconds = input.get("budget_reset_seconds").and_then(Value::as_i64);
    let was = is_budget_denial(&e);
    let out = reraise_as_budget_denial(e, input["provider"].as_str().unwrap());
    json!({
        "is_budget_denial": was,
        "rewritten": was,
        "provider": out.provider.as_str(),
        "status_code": out.status_code,
        "payload": out.to_payload(),
        "headers": headers_map(&out.response_headers()),
    })
}

fn evaluate(group: &str, case: &Value) -> Value {
    match group {
        "detail_extraction" => detail_json(case["raw"].as_str().unwrap()),
        "origin_message" => {
            if let Some(text) = case.get("label_text") {
                json!({ "message": text.as_str().map(provider_message_from_label) })
            } else {
                let message = upstream_origin_message(
                    case["provider_name"].as_str(),
                    case["status_code"].as_i64().unwrap(),
                    case["message"].as_str().unwrap(),
                );
                let inverse = provider_message_from_label(&message);
                json!({ "message": message, "inverse": inverse })
            }
        }
        "alert_summary" => {
            let limit = case["limit"]
                .as_u64()
                .map_or(MAX_ALERT_UPSTREAM_BODY_CHARS, |l| {
                    usize::try_from(l).unwrap()
                });
            let body = case["body"].as_str().unwrap_or("");
            json!({ "summary": summarize_upstream_body_for_alert(body, limit) })
        }
        "errors" => {
            let e = build_error(&case["descriptor"]);
            json!({
                "error_type": e.effective_error_type(),
                "origin_fields": Value::Object(e.origin_fields()),
                "payload": e.to_payload(),
                "headers": headers_map(&e.response_headers()),
            })
        }
        "denials" => evaluate_denial(case),
        "scrub" => match case["text"].as_str() {
            None => json!({ "text": Value::Null, "counts": Map::new() }),
            Some(text) => {
                let (scrubbed, counts) = scrub_with_rule_counts(text);
                json!({ "text": scrubbed, "counts": counts })
            }
        },
        other => panic!("no evaluator for {other}"),
    }
}

fn replay(group: &str) {
    let mut failures = Vec::new();
    let mut differing = 0;
    for (index, case) in load(group).iter().enumerate() {
        let got = evaluate(group, case);
        let known = KNOWN_DIFFERENCES.contains(&(group, index));
        if got == case["expect"] {
            assert!(
                !known,
                "{group}[{index}] is listed as different but now matches"
            );
        } else if !known {
            differing += 1;
            if failures.len() < 5 {
                let shown: String = case.to_string().chars().take(300).collect();
                failures.push(format!(
                    "{group}[{index}] input {shown}\n  expected {}\n  got      {got}",
                    case["expect"]
                ));
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{differing} {group} cases differ:\n{}",
        failures.join("\n")
    );
}

#[test]
fn detail_extraction_matches_python() {
    replay("detail_extraction");
}

#[test]
fn origin_messages_match_python() {
    replay("origin_message");
}

#[test]
fn alert_summaries_match_python() {
    replay("alert_summary");
}

#[test]
fn error_envelopes_match_python() {
    replay("errors");
}

#[test]
fn budget_denials_match_python() {
    replay("denials");
}

#[test]
fn scrubbing_matches_python() {
    replay("scrub");
}

#[test]
fn every_group_is_replayed() {
    let mut replayed: Vec<&str> = REPLAYED_HERE
        .iter()
        .chain(REPLAYED_BY_HTTP)
        .copied()
        .collect();
    replayed.sort_unstable();
    assert_eq!(replayed, ALL_GROUPS);
    let mut on_disk: Vec<String> = fs::read_dir(corpus_dir())
        .unwrap()
        .map(|e| {
            e.unwrap()
                .path()
                .file_stem()
                .unwrap()
                .to_string_lossy()
                .into_owned()
        })
        .collect();
    on_disk.sort();
    assert_eq!(on_disk, ALL_GROUPS);
}
