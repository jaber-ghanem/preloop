//! T2.2 config diff: the Rust readers against the Python config corpus
//! (`backend/tests/fixtures/gateway_config/`).
//!
//! Every `settings:`, `call:` and `const:` reader in the corpus is either
//! ported (and every recorded case, warnings included, must match) or named in
//! `not_ported.json` with the reason. The list may only shrink: a reader that
//! is both ported and listed, or listed and gone, fails. A `call:` helper that
//! the corpus runs with an argument is keyed `reader|first argument`.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::PathBuf;

use gateway_core::config::{ConfigError, Outcome, Value, field, service_reader};
use serde_json::Value as Json;

/// The variables every recorded case starts from (`probe_child._CASE_DEFAULTS`);
/// a case removes one with a `null` value.
const CASE_DEFAULTS: &[(&str, &str)] = &[
    (
        "DATABASE_URL",
        "postgresql+psycopg://golden:golden@127.0.0.1:9/golden",
    ),
    ("SECRET_KEY", "config-corpus-signing-key-0123456789abcdef"),
];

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
        (Json::Array(a), Value::List(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(x, y)| same(x, y))
        }
        (Json::Object(a), Value::Map(b)) => {
            a.len() == b.len() && b.iter().all(|(k, v)| a.get(k).is_some_and(|x| same(x, v)))
        }
        _ => false,
    }
}

fn reader_key(reader: &Json) -> String {
    let name = reader["reader"].as_str().unwrap();
    match reader
        .get("args")
        .and_then(|a| a.get(0))
        .and_then(Json::as_str)
    {
        Some(arg) => format!("{name}|{arg}"),
        None => name.to_owned(),
    }
}

/// The Rust port of one reader, if there is one.
fn read(
    key: &str,
    name: &str,
    lookup: &dyn Fn(&str) -> Option<String>,
) -> Option<Result<Outcome, ConfigError>> {
    if name.starts_with("settings:")
        && let Some(f) = field(name)
    {
        return Some(f.parse(lookup).map(Outcome::quiet));
    }
    service_reader(key).map(|r| r.read(lookup))
}

#[test]
fn ported_readers_match_the_python_corpus() {
    let not_ported: BTreeMap<String, String> = serde_json::from_str(
        &fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/not_ported.json"),
        )
        .unwrap(),
    )
    .unwrap();
    for (key, reason) in &not_ported {
        assert!(reason.len() > 10, "{key} needs a reason");
    }

    let mut seen = BTreeSet::new();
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
            if !["settings:", "call:", "const:"]
                .iter()
                .any(|p| name.starts_with(p))
            {
                continue;
            }
            let key = reader_key(reader);
            seen.insert(key.clone());
            let probe = |_: &str| None;
            if read(&key, name, &probe).is_none() {
                assert!(
                    not_ported.contains_key(&key),
                    "{id}: {key} is neither ported nor listed in not_ported.json"
                );
                continue;
            }
            assert!(
                !not_ported.contains_key(&key),
                "{key} is ported; remove it from not_ported.json"
            );
            for case in reader["cases"].as_array().unwrap() {
                let env = case["env"].as_object().unwrap();
                let lookup = |name: &str| match env.get(name) {
                    Some(value) => value.as_str().map(str::to_owned),
                    None => CASE_DEFAULTS
                        .iter()
                        .find(|(k, _)| *k == name)
                        .map(|(_, v)| (*v).to_owned()),
                };
                let got = read(&key, name, &lookup).unwrap();
                checked += 1;
                let expected_warnings: Vec<&str> = case
                    .get("warnings")
                    .and_then(Json::as_array)
                    .map_or_else(Vec::new, |w| w.iter().filter_map(Json::as_str).collect());
                let ok = match (case.get("error").and_then(Json::as_str), &got) {
                    (Some(class), Err(e)) => class == e.python_class(),
                    (None, Ok(o)) => {
                        same(&case["result"], &o.value)
                            && o.warnings
                                .iter()
                                .map(String::as_str)
                                .eq(expected_warnings.iter().copied())
                    }
                    _ => false,
                };
                if !ok {
                    failures.push(format!(
                        "{id} {key} env={env:?}: expected {case}, got {got:?}"
                    ));
                }
            }
        }
    }
    for stale in not_ported.keys().filter(|k| !seen.contains(*k)) {
        failures.push(format!(
            "not_ported.json names {stale}, which the corpus no longer has"
        ));
    }
    assert!(
        checked > 600,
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
