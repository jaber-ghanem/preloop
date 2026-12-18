//! The provider's own message, lifted out of a litellm error blob (T2.3).
//!
//! Ported from `backend/preloop/services/model_gateway_errors.py`.

use std::sync::LazyLock;

use regex::Regex;
use serde_json::Value;

use crate::pystr::{is_truthy, py_splitlines, py_str, py_strip, take_chars};
use crate::scrub::scrub_secrets;

const MAX_SURFACED_MESSAGE_CHARS: usize = 400;
const MAX_PROVIDER_DETAIL_CHARS: usize = 160;
const MAX_ERROR_TAG_CHARS: usize = 80;
/// Longest line of an upstream body an operator alert quotes.
pub const MAX_ALERT_UPSTREAM_BODY_CHARS: usize = 300;

/// Provider-reported statuses whose sentence is labelled as the provider's.
pub const ORIGIN_LABELLED_UPSTREAM_STATUSES: [i64; 4] = [401, 402, 403, 404];

static LITELLM_PREFIX: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(?:litellm\.\w+(?:Error|Exception):\s*)+").expect("regex"));
static PROVIDER_MARKER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?P<name>[A-Za-z][A-Za-z0-9_]*)Exception\s*-\s*").expect("regex")
});
static ORIGIN_LABEL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?s)^(?:Upstream provider \S+|The upstream provider) ",
        r"(?:rejected the provider credential configured for this model \(HTTP \d{3}\)",
        r"|returned HTTP \d{3} for this request)\. Provider message: (?P<message>.*?) ",
        r"(?:This is not a rejection of your Preloop credentials",
        r"|This error came from the upstream provider, not from Preloop)\.$"
    ))
    .expect("regex")
});

/// The upstream provider's own message, scrubbed and capped.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpstreamErrorDetail {
    /// The human-readable sentence the provider produced.
    pub message: String,
    /// A short hint (provider name plus a compact context fragment).
    pub provider_detail: Option<String>,
    /// The lowercased name from litellm's `<Provider>Exception` marker.
    pub provider_name: Option<String>,
    /// The provider's error class, when its body supplied one.
    pub error_type: Option<String>,
    /// The provider's error code, when its body supplied one.
    pub code: Option<String>,
}

/// Python's `json.JSONDecoder().raw_decode` of the first `{`, as a dict.
fn parse_embedded_json(text: &str) -> Option<serde_json::Map<String, Value>> {
    let start = text.find('{')?;
    let mut stream = serde_json::Deserializer::from_str(&text[start..]).into_iter::<Value>();
    match stream.next()? {
        Ok(Value::Object(map)) => Some(map),
        _ => None,
    }
}

fn compact_hint(
    provider_name: Option<&str>,
    body: Option<&serde_json::Map<String, Value>>,
) -> Option<String> {
    let mut fragments: Vec<String> = Vec::new();
    if let Some(name) = provider_name.filter(|n| !n.is_empty()) {
        fragments.push(name.to_owned());
    }
    if let Some(requested) = body
        .and_then(|b| b.get("error"))
        .and_then(Value::as_object)
        .and_then(|e| e.get("metadata"))
        .and_then(Value::as_object)
        .and_then(|m| m.get("requested_providers"))
        .and_then(Value::as_array)
        .filter(|list| !list.is_empty())
    {
        let names: Vec<String> = requested.iter().take(3).map(py_str).collect();
        fragments.push(format!("(requested_providers: {})", names.join(", ")));
    }
    if fragments.is_empty() {
        return None;
    }
    let hint = fragments.join(" ");
    Some(scrub_secrets(take_chars(&hint, MAX_PROVIDER_DETAIL_CHARS)))
}

/// Lift the upstream provider's own message out of a litellm error blob.
///
/// Strips the repeated `litellm.<Class>Error:` prefixes and the
/// `<Provider>Exception - ` marker, parses the embedded JSON body when there
/// is one, and returns the inner sentence scrubbed and capped at 400
/// characters.
#[must_use]
pub fn extract_upstream_error_detail(raw_message: &str) -> UpstreamErrorDetail {
    let mut text = py_strip(raw_message);
    if let Some(m) = LITELLM_PREFIX.find(text) {
        text = &text[m.end()..];
    }
    let mut provider_name = None;
    if let Some(caps) = PROVIDER_MARKER.captures(text) {
        provider_name = Some(caps["name"].to_lowercase());
        text = &text[caps[0].len()..];
    }

    let body = parse_embedded_json(text);
    let mut message = text.to_owned();
    let mut error_type: Option<Value> = None;
    let mut code: Option<Value> = None;
    if let Some(body) = &body {
        let error_obj = body
            .get("error")
            .cloned()
            .unwrap_or_else(|| Value::Object(body.clone()));
        let mut inner: Option<Value> = None;
        match &error_obj {
            Value::Object(obj) => {
                inner = obj.get("message").cloned();
                let tag = obj.get("type").filter(|v| is_truthy(v));
                error_type = tag.or_else(|| obj.get("status")).cloned();
                code = obj.get("code").cloned();
            }
            Value::String(_) => inner = Some(error_obj.clone()),
            _ => {
                if let Some(m @ Value::String(_)) = body.get("message") {
                    inner = Some(m.clone());
                }
            }
        }
        if let Some(Value::String(s)) = inner
            && !py_strip(&s).is_empty()
        {
            py_strip(&s).clone_into(&mut message);
        }
    }

    let scrubbed = scrub_secrets(&message);
    let surfaced = if scrubbed.is_empty() {
        "Gateway upstream error"
    } else {
        &scrubbed
    };
    let tag = |value: Option<Value>| match value {
        Some(Value::String(s)) => {
            Some(take_chars(&scrub_secrets(&s), MAX_ERROR_TAG_CHARS).to_owned())
        }
        _ => None,
    };
    UpstreamErrorDetail {
        message: take_chars(surfaced, MAX_SURFACED_MESSAGE_CHARS).to_owned(),
        provider_detail: compact_hint(provider_name.as_deref(), body.as_ref()),
        provider_name,
        error_type: tag(error_type),
        code: tag(code),
    }
}

fn as_sentence(text: &str) -> String {
    let stripped = py_strip(text);
    match stripped.chars().last() {
        None => String::new(),
        Some('.' | '!' | '?') => stripped.to_owned(),
        Some(_) => format!("{stripped}."),
    }
}

/// Say that a provider, not Preloop, produced this client-visible error.
#[must_use]
pub fn upstream_origin_message(
    provider_name: Option<&str>,
    status_code: i64,
    provider_message: &str,
) -> String {
    let who = match provider_name.filter(|n| !n.is_empty()) {
        Some(name) => format!("Upstream provider {name}"),
        None => "The upstream provider".to_owned(),
    };
    let sentence = as_sentence(provider_message);
    let quoted = if sentence.is_empty() {
        "(none)"
    } else {
        &sentence
    };
    if status_code == 401 {
        format!(
            "{who} rejected the provider credential configured for this model \
             (HTTP {status_code}). Provider message: {quoted} This is not a \
             rejection of your Preloop credentials."
        )
    } else {
        format!(
            "{who} returned HTTP {status_code} for this request. Provider \
             message: {quoted} This error came from the upstream provider, not \
             from Preloop."
        )
    }
}

/// The provider's own sentence from an origin-labelled message; text without
/// the label is returned unchanged.
#[must_use]
pub fn provider_message_from_label(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    match ORIGIN_LABEL.captures(py_strip(text)) {
        Some(caps) => caps["message"].to_owned(),
        None => text.to_owned(),
    }
}

/// One short line of an upstream error body for an operator alert.
#[must_use]
pub fn summarize_upstream_body_for_alert(raw_body: &str, limit: usize) -> String {
    let scrubbed = scrub_secrets(raw_body);
    let full = py_strip(&scrubbed);
    if full.is_empty() {
        return "(empty)".to_owned();
    }
    let first_line = py_splitlines(full)
        .into_iter()
        .map(py_strip)
        .find(|line| !line.is_empty())
        .unwrap_or("");
    let summary = take_chars(first_line, limit);
    if summary == full {
        summary.to_owned()
    } else {
        format!(
            "{summary} (upstream body truncated, {} chars)",
            full.chars().count()
        )
    }
}
