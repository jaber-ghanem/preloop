//! The golden corpus's normalizer (`backend/tests/gateway_golden/normalize.py`),
//! so a live answer can be compared with a recorded one.
//!
//! Run-varying values become stable ordinal placeholders (`<uuid:1>`), never
//! dropped, because the relationships between them are contract. The two
//! per-run seed rules (the loopback upstream's URL and minted literals) are
//! not ported: no fixture replayed here has an upstream.

use std::collections::HashMap;
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{Map, Value};

const TIMESTAMP_KEYS: &[&str] = &[
    "created",
    "created_at",
    "createdat",
    "timestamp",
    "updated_at",
    "started_at",
    "ended_at",
    "expires_at",
    "recorded_at",
    "summary_updated_at",
    "last_activity_at",
];
const DURATION_KEYS: &[&str] = &[
    "duration",
    "duration_ms",
    "latency_ms",
    "elapsed_ms",
    "response_time_ms",
    "upstream_duration_ms",
    "dispatch_ms",
];
const POOL_COUNTER_KEYS: &[&str] = &["checked_out", "ceiling", "overflow_in_use"];
const OPAQUE_ID_KEYS: &[&str] = &[
    "request_id",
    "x-request-id",
    "gateway_request_id",
    "correlation_id",
    "response_id",
];
const RETRY_AFTER_COUNTDOWN_SECONDS: u64 = 60;
const FIXED_RETRY_AFTER: &str = "3600";

fn re(pattern: &str) -> Regex {
    Regex::new(pattern).unwrap()
}

static UUID: LazyLock<Regex> = LazyLock::new(|| {
    re(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
});
static ISO: LazyLock<Regex> = LazyLock::new(|| {
    re(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
});
static SUBJECT_DAY: LazyLock<Regex> = LazyLock::new(|| re(r#"(:gw:[^:\s"]+:)\d{4}-\d{2}-\d{2}\b"#));
static SIGV4_DATE: LazyLock<Regex> = LazyLock::new(|| re(r"(Credential=[^/\s]+/)\d{8}(/)"));
static SIGV4_SIGNATURE: LazyLock<Regex> = LazyLock::new(|| re(r"\bSignature=[0-9a-f]{64}\b"));
static GENERATED_ID: LazyLock<Regex> = LazyLock::new(|| {
    re(r"\b(?:chatcmpl[-_]|resp_|msg_|fc_|rs_|call_|ws_|req_|gw_)[A-Za-z0-9_-]+\b")
});
static FERNET: LazyLock<Regex> = LazyLock::new(|| re(r"\bgAAAAA[A-Za-z0-9_-]+=*"));

/// Normalizes one document. Reusing it across documents would leak ordinals.
#[derive(Default)]
pub(crate) struct Normalizer {
    tables: HashMap<&'static str, Vec<String>>,
}

impl Normalizer {
    fn placeholder(&mut self, kind: &'static str, value: &str) -> String {
        let table = self.tables.entry(kind).or_default();
        let ordinal = if let Some(i) = table.iter().position(|v| v == value) {
            i + 1
        } else {
            table.push(value.to_owned());
            table.len()
        };
        format!("<{kind}:{ordinal}>")
    }

    /// `value` with every run-varying component replaced. `key` is the map
    /// key it was found under; timestamp and duration detection is key-driven
    /// so token counts survive.
    pub(crate) fn normalize(&mut self, value: &Value, key: Option<&str>) -> Value {
        let lowered = key.map(str::to_lowercase);
        let lowered = lowered.as_deref();
        if let Some(k) = lowered {
            if DURATION_KEYS.contains(&k) && value.is_number() {
                return Value::String("<ms>".into());
            }
            if TIMESTAMP_KEYS.contains(&k) && !value.is_null() {
                return Value::String("<ts>".into());
            }
            if POOL_COUNTER_KEYS.contains(&k) && (value.is_i64() || value.is_u64()) {
                return Value::String("<pool-count>".into());
            }
            if k == "retry-after"
                && let Some(text) = value.as_str()
                && !text.is_empty()
                && text.bytes().all(|b| b.is_ascii_digit())
                && text
                    .parse::<u64>()
                    .is_ok_and(|n| n > RETRY_AFTER_COUNTDOWN_SECONDS)
                && text != FIXED_RETRY_AFTER
            {
                return Value::String("<seconds-until-period-reset>".into());
            }
            if OPAQUE_ID_KEYS.contains(&k)
                && let Some(text) = value.as_str()
                && !text.is_empty()
            {
                return Value::String(self.placeholder("request", text));
            }
        }
        match value {
            Value::Object(map) => {
                let mut out = Map::new();
                for (k, v) in map {
                    out.insert(k.clone(), self.normalize(v, Some(k)));
                }
                Value::Object(out)
            }
            Value::Array(items) => {
                Value::Array(items.iter().map(|v| self.normalize(v, None)).collect())
            }
            Value::String(text) => Value::String(self.text(text)),
            other => other.clone(),
        }
    }

    fn text(&mut self, text: &str) -> String {
        let text = FERNET.replace_all(text, |c: &regex::Captures<'_>| {
            self.placeholder("fernet", &c[0])
        });
        let text = SUBJECT_DAY
            .replace_all(&text, "${1}<utc-date>")
            .into_owned();
        let text = SIGV4_DATE
            .replace_all(&text, "${1}<utc-date>${2}")
            .into_owned();
        let text = SIGV4_SIGNATURE
            .replace_all(&text, "Signature=<sigv4>")
            .into_owned();
        let text = ISO.replace_all(&text, "<ts>").into_owned();
        let text = UUID
            .replace_all(&text, |c: &regex::Captures<'_>| {
                self.placeholder("uuid", &c[0])
            })
            .into_owned();
        GENERATED_ID
            .replace_all(&text, |c: &regex::Captures<'_>| {
                self.placeholder("id", &c[0])
            })
            .into_owned()
    }
}
