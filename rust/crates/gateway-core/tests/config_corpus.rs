//! T2.2 config diff: the Rust settings parsers against the Python config
//! corpus (`backend/tests/fixtures/gateway_config/`).
//!
//! Every `settings:` reader in the corpus is either ported (and every recorded
//! case must match) or named in `not_ported.json`. The list may only shrink:
//! a reader that is both ported and listed, or listed and gone, fails.

use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;

use gateway_core::config::{ConfigError, Value, field};
use serde_json::Value as Json;

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures/gateway_config")
}

fn same(expected: &Json, got: &Value) -> bool {
    match (expected, got) {
        (Json::Null, Value::Null) => true,
        (Json::Bool(a), Value::Bool(b)) => a == b,
        (Json::String(a), Value::Str(b)) => a == b,
        (Json::Number(a), Value::Int(b)) => a.as_i64() == Some(*b),
        (Json::Number(a), Value::Float(b)) => a.as_f64().is_some_and(|a| (a - b).abs() < 1e-9),
        _ => false,
    }
}

#[test]
fn ported_settings_match_the_python_corpus() {
    let not_ported: BTreeSet<String> = serde_json::from_str::<Vec<String>>(
        &fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/not_ported.json"),
        )
        .unwrap(),
    )
    .unwrap()
    .into_iter()
    .collect();

    let mut seen_readers = BTreeSet::new();
    let mut failures = Vec::new();
    let mut checked = 0_usize;
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Json = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        let id = doc["id"].as_str().unwrap().to_owned();
        for reader in doc["readers"].as_array().into_iter().flatten() {
            let name = reader["reader"].as_str().unwrap();
            if !name.starts_with("settings:") {
                continue;
            }
            seen_readers.insert(name.to_owned());
            let Some(f) = field(name) else {
                assert!(
                    not_ported.contains(name),
                    "{id}: {name} is neither ported nor listed in not_ported.json"
                );
                continue;
            };
            assert!(
                !not_ported.contains(name),
                "{name} is ported; remove it from not_ported.json"
            );
            for case in reader["cases"].as_array().unwrap() {
                let env = case["env"].as_object().unwrap();
                let lookup = |key: &str| env.get(key).and_then(Json::as_str).map(str::to_owned);
                let got = f.parse(&lookup);
                checked += 1;
                let ok = match (case.get("error").and_then(Json::as_str), &got) {
                    (Some(class), Err(e)) => class == e.python_class(),
                    (None, Ok(v)) => same(&case["result"], v),
                    _ => false,
                };
                if !ok {
                    failures.push(format!(
                        "{id} {name} env={env:?}: expected {case}, got {got:?}"
                    ));
                }
            }
        }
    }
    for stale in not_ported.difference(&seen_readers) {
        failures.push(format!(
            "not_ported.json names {stale}, which the corpus no longer has"
        ));
    }
    assert!(
        checked > 300,
        "only {checked} cases ran; is the corpus path right?"
    );
    assert!(
        failures.is_empty(),
        "{} differences:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn error_classes_name_the_python_exceptions() {
    assert_eq!(ConfigError::Value.python_class(), "ValueError");
    assert_eq!(ConfigError::Validation.python_class(), "ValidationError");
}
