//! T2.5: the Rust error classifier against the Python error corpus
//! (`backend/tests/fixtures/gateway_errors/`).
//!
//! Each group is replayed case by case. A group in `ALL_GROUPS` that is not
//! replayed here would fail `every_group_is_replayed`, so the corpus cannot
//! grow a group the port ignores.

use std::fs;
use std::path::PathBuf;

use gateway_core::errors::{
    Attr, Base, ErrorFacts, RetryPolicy, classify_recorded_error, classify_upstream_error,
    is_gateway_translation_error, is_preloop_budget_denial_detail,
    is_retryable_passthrough_rejection, is_retryable_upstream_failure, is_terminal_error_class,
    is_transient_recorded_error,
};
use serde_json::Value;

const ALL_GROUPS: &[&str] = &[
    "budget_denial",
    "exceptions",
    "recorded",
    "retry_attempts",
    "retry_delay",
    "terminal_classes",
    "translation",
];

fn load(group: &str) -> Vec<Value> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_errors")
        .join(format!("{group}.json"));
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    doc["cases"].as_array().unwrap().clone()
}

fn attr(value: &Value) -> Option<Attr> {
    match value {
        Value::Number(n) => n.as_i64().map(Attr::Int),
        Value::String(s) => Some(Attr::Str(s.clone())),
        _ => None,
    }
}

fn facts(descriptor: &Value) -> ErrorFacts {
    let attrs = &descriptor["attrs"];
    let base = match descriptor["base"].as_str().unwrap_or("exception") {
        "type_error" => Base::TypeError,
        "value_error" => Base::ValueError,
        "connection_error" => Base::ConnectionError,
        "timeout_error" => Base::TimeoutError,
        "url_error" => Base::UrlError,
        "httpx_transport" => Base::HttpxTransport,
        "exception" => Base::Exception,
        other => panic!("unknown base {other}"),
    };
    let nested = |key: &str| descriptor.get(key).map(|d| Box::new(facts(d)));
    ErrorFacts {
        mro: descriptor["mro"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_owned())
            .collect(),
        module: descriptor["module"].as_str().unwrap_or("tests").to_owned(),
        base,
        rendered: descriptor["str"].as_str().unwrap_or("").to_owned(),
        status_code: attr(&attrs["status_code"]),
        status: attr(&attrs["status"]),
        code: attr(&attrs["code"]),
        message: attr(&attrs["message"]),
        type_: attr(&attrs["type"]),
        error_type: attr(&attrs["error_type"]),
        body: attr(&attrs["body"]),
        litellm_debug_info: attr(&attrs["litellm_debug_info"]),
        error_class: attrs["error_class"].as_str().map(str::to_owned),
        terminal: attrs["terminal"].as_bool().unwrap_or(false),
        retry_after_seconds_attr: attrs["retry_after_seconds"].as_i64(),
        retry_after_header: descriptor["retry_after"].as_str().map(str::to_owned),
        frames: descriptor["frames"].as_array().map_or_else(Vec::new, |f| {
            f.iter().map(|v| v.as_str().unwrap().to_owned()).collect()
        }),
        cause: nested("cause"),
        context: nested("context"),
    }
}

fn check_exceptions(group: &str) {
    let mut failures = Vec::new();
    for case in load(group) {
        let name = case["name"].as_str().unwrap();
        let f = facts(&case["descriptor"]);
        let expect = &case["expect"];

        let got = classify_upstream_error(&f).map_or(Value::Null, |c| {
            serde_json::json!({
                "error_class": c.error_class,
                "status_code": c.status_code,
                "retry_after_seconds": c.retry_after_seconds,
                "terminal": c.terminal,
            })
        });
        let pass = serde_json::json!({
            "no_headers": is_retryable_passthrough_rejection(&f, None),
            "should_retry_false": is_retryable_passthrough_rejection(&f, Some("false")),
            "should_retry_true": is_retryable_passthrough_rejection(&f, Some("true")),
            "should_retry_false_padded": is_retryable_passthrough_rejection(&f, Some(" False ")),
        });
        let checks = [
            ("classify", got),
            ("retryable", Value::Bool(is_retryable_upstream_failure(&f))),
            (
                "translation_error",
                Value::Bool(is_gateway_translation_error(&f)),
            ),
            ("passthrough_retryable", pass),
        ];
        for (key, got) in checks {
            if expect[key] != got {
                failures.push(format!(
                    "{group}: {name}: {key}: expected {}, got {got}",
                    expect[key]
                ));
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{} differences:\n{}",
        failures.len(),
        failures[..failures.len().min(25)].join("\n")
    );
}

#[test]
fn exceptions_match_the_python_classifier() {
    check_exceptions("exceptions");
}

#[test]
fn translation_rule_matches() {
    check_exceptions("translation");
}

#[test]
fn recorded_rows_classify_the_same() {
    let mut failures = Vec::new();
    for case in load("recorded") {
        let status = u16::try_from(case["status_code"].as_u64().unwrap()).unwrap();
        let detail = case["detail"].as_str();
        let got = serde_json::json!({
            "error_class": classify_recorded_error(status, detail),
            "transient": is_transient_recorded_error(status, detail),
        });
        if case["expect"] != got {
            failures.push(format!(
                "{status} {detail:?}: expected {}, got {got}",
                case["expect"]
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} differences:\n{}",
        failures.len(),
        failures[..failures.len().min(25)].join("\n")
    );
}

#[test]
fn budget_denials_and_terminal_classes_match() {
    for case in load("budget_denial") {
        let detail = case["detail"].as_str();
        assert_eq!(
            case["expect"].as_bool().unwrap(),
            is_preloop_budget_denial_detail(detail),
            "{detail:?}"
        );
    }
    for case in load("terminal_classes") {
        let class = case["error_class"].as_str();
        assert_eq!(
            case["expect"].as_bool().unwrap(),
            is_terminal_error_class(class),
            "{class:?}"
        );
    }
}

#[test]
fn retry_delay_and_attempts_match() {
    for case in load("retry_delay") {
        let input = &case["input"];
        let base = input["base"].as_f64().unwrap();
        let policy = RetryPolicy::new(3, base, input["cap"].as_f64().unwrap());
        let attempt = u32::try_from(input["attempt"].as_u64().unwrap()).unwrap();
        let hint = input["retry_after"].as_i64();
        for (label, jitter) in [("min", 0.0), ("max", base)] {
            let want = case["expect"][label].as_f64().unwrap();
            let got = policy.delay_seconds(attempt, hint, jitter);
            assert!(
                (want - got).abs() < 1e-9,
                "{input} {label}: expected {want}, got {got}"
            );
        }
    }
    for case in load("retry_attempts") {
        let configured = &case["configured"];
        // int() of a string or float, as the Python helper does
        let n = match configured {
            Value::String(s) => s.trim().parse::<i64>().unwrap(),
            #[allow(clippy::cast_possible_truncation)]
            other => other.as_f64().unwrap().trunc() as i64,
        };
        let want = u32::try_from(case["expect"].as_u64().unwrap()).unwrap();
        assert_eq!(
            RetryPolicy::new(n, 0.2, 8.0).max_attempts(),
            want,
            "{configured}"
        );
    }
}

#[test]
fn every_group_is_replayed() {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_errors");
    let mut on_disk: Vec<String> = fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|e| e == "json"))
        .map(|p| p.file_stem().unwrap().to_string_lossy().into_owned())
        .collect();
    on_disk.sort();
    assert_eq!(
        on_disk, ALL_GROUPS,
        "the corpus has a group this test does not replay"
    );
}
