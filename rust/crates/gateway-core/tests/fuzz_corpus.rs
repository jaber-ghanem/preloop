//! T6.1 differential fuzz corpus: seeded random inputs (`backend/tests/
//! gateway_fuzz/`) and what the real Python helper answered, replayed against
//! the Rust ports. Case shapes match the hand-written corpora.

use std::fs;
use std::path::PathBuf;

use gateway_core::errors::{
    RetryPolicy, classify_recorded_error, extract_upstream_error_detail,
    is_transient_recorded_error,
};
use gateway_core::scrub::{scrub_secrets, scrub_with_rule_counts};
use serde_json::{Value, json};

fn load(target: &str) -> Vec<Value> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_fuzz")
        .join(format!("{target}.json"));
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    doc["cases"].as_array().unwrap().clone()
}

/// Replay `target` through `evaluate`; report the first differences.
fn replay(target: &str, evaluate: impl Fn(&Value) -> Value) {
    let cases = load(target);
    assert!(cases.len() >= 1000, "{target}: only {} cases", cases.len());
    let mut failures = Vec::new();
    let mut differing = 0;
    for (index, case) in cases.iter().enumerate() {
        let got = evaluate(case);
        if got != case["expect"] {
            differing += 1;
            if failures.len() < 6 {
                let input: String = case.to_string().chars().take(260).collect();
                failures.push(format!(
                    "{target}[{index}] {input}\n  expected {}\n  got      {got}",
                    case["expect"]
                ));
            }
        }
    }
    assert!(
        differing == 0,
        "{differing} of {} {target} cases differ:\n{}",
        cases.len(),
        failures.join("\n")
    );
}

#[test]
fn scrubbing_matches_python() {
    replay("scrub", |case| {
        let text = case["text"].as_str().unwrap();
        let (scrubbed, counts) = scrub_with_rule_counts(text);
        json!({ "text": scrubbed, "counts": counts })
    });
}

#[test]
fn detail_extraction_matches_python() {
    replay("detail_extraction", |case| {
        let d = extract_upstream_error_detail(case["raw"].as_str().unwrap());
        json!({
            "message": d.message,
            "provider_detail": d.provider_detail,
            "provider_name": d.provider_name,
            "error_type": d.error_type,
            "code": d.code,
        })
    });
}

#[test]
fn recorded_rows_classify_like_python() {
    replay("recorded", |case| {
        let status = u16::try_from(case["status_code"].as_i64().unwrap()).unwrap_or(0);
        let detail = case["detail"].as_str();
        json!({
            "error_class": classify_recorded_error(status, detail),
            "transient": is_transient_recorded_error(status, detail),
        })
    });
}

#[test]
fn retry_delays_match_python() {
    replay("retry_delay", |case| {
        let input = &case["input"];
        let base = input["base"].as_f64().unwrap();
        let policy = RetryPolicy::new(3, base, input["cap"].as_f64().unwrap());
        let attempt = u32::try_from(input["attempt"].as_u64().unwrap()).unwrap();
        let hint = input["retry_after"].as_i64();
        json!({
            "min": policy.delay_seconds(attempt, hint, 0.0),
            "max": policy.delay_seconds(attempt, hint, base),
        })
    });
}

// --- invariants that hold whatever Python does -----------------------------

/// A small xorshift generator: no dependency, deterministic.
struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        usize::try_from(self.next() % n as u64).unwrap()
    }
}

#[test]
fn scrubbing_is_idempotent_on_the_corpus_inputs() {
    for case in load("scrub") {
        let once = scrub_secrets(case["text"].as_str().unwrap());
        assert_eq!(scrub_secrets(&once), once, "{case}");
    }
}

#[test]
fn a_runaway_attempt_number_cannot_panic_a_sleep() {
    let policy = RetryPolicy::new(3, 2.5, 60.0);
    for attempt in [1_023, 1_024, 5_000, u32::MAX] {
        let _ = policy.delay(attempt, Some(0), 0.0);
    }
}

#[test]
fn retry_delays_stay_within_their_bounds() {
    let mut rng = Rng(0x5eed_1234_abcd_9876);
    for _ in 0..20_000 {
        let base = [0.0, 0.01, 0.2, 1.0, 2.5, 10.0][rng.below(6)];
        let cap = [0.0, 0.5, 1.0, 8.0, 60.0][rng.below(5)];
        let policy = RetryPolicy::new(3, base, cap);
        let attempt = u32::try_from(rng.below(1000)).unwrap();
        let hint = [None, Some(-5), Some(0), Some(7), Some(100_000)][rng.below(5)];
        for jitter in [0.0, base / 2.0, base] {
            let d = policy.delay_seconds(attempt, hint, jitter);
            assert!(
                d.is_finite() && d >= 0.0,
                "{attempt} {hint:?} {base} {cap} -> {d}"
            );
        }
    }
}
