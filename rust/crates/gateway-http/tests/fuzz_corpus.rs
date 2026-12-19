//! T6.1 differential fuzz corpus for the header sanitizer.

use std::fs;
use std::path::PathBuf;

use gateway_http::headers::{WARNING_HEADER_MAX_LEN, sanitize_header_value};
use serde_json::Value;

fn load(target: &str) -> Vec<Value> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_fuzz")
        .join(format!("{target}.json"));
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    doc["cases"].as_array().unwrap().clone()
}

fn sanitize(case: &Value) -> String {
    let max_len = case["max_len"]
        .as_u64()
        .map_or(WARNING_HEADER_MAX_LEN, |m| usize::try_from(m).unwrap());
    sanitize_header_value(case["value"].as_str().unwrap(), max_len)
}

#[test]
fn sanitized_headers_match_python() {
    let cases = load("sanitize_header");
    assert!(cases.len() >= 1000);
    let (mut differing, mut shown) = (0, Vec::new());
    for (index, case) in cases.iter().enumerate() {
        let got = sanitize(case);
        if got != case["expect"]["value"].as_str().unwrap() {
            differing += 1;
            if shown.len() < 6 {
                let input: String = case.to_string().chars().take(200).collect();
                shown.push(format!("[{index}] {input}\n  got {got:?}"));
            }
        }
    }
    assert!(
        differing == 0,
        "{differing} of {} cases differ:\n{}",
        cases.len(),
        shown.join("\n")
    );
}

#[test]
fn sanitized_output_is_ascii_without_line_breaks_and_within_its_cap() {
    for case in load("sanitize_header") {
        let out = sanitize(&case);
        assert!(out.is_ascii(), "{out:?} from {case}");
        assert!(!out.contains(['\r', '\n']), "{out:?}");
        // Under three the cap cannot hold the ellipsis; Python's negative
        // slice then keeps the whole value but its last characters.
        if let Some(max) = case["max_len"].as_u64().filter(|m| *m >= 3) {
            assert!(out.len() <= usize::try_from(max).unwrap(), "{out:?}");
        }
    }
}
