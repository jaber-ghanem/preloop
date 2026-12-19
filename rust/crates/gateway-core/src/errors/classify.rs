//! Classification and retry decisions for upstream failures.
//!
//! A port of `classify_upstream_error`, `is_retryable_upstream_failure`,
//! `is_retryable_passthrough_rejection`, `is_gateway_translation_error`,
//! `classify_recorded_error` and `is_transient_recorded_error` from
//! `backend/preloop/services/upstream_errors.py`. Every branch is held to the
//! recorded corpus by `tests/error_corpus.rs`.

use std::sync::LazyLock;

use regex::Regex;

use crate::pyre;

use super::facts::{Base, ErrorFacts};
use super::markers;
use super::taxonomy::{self as t, UpstreamErrorClass};

fn contains(text: &str, markers: &[&str]) -> bool {
    markers.iter().any(|m| text.contains(m))
}

/// A provider status written inside a wrapped error body, such as
/// `{"error": {"code": 402}}` relayed by litellm with no HTTP status.
static EMBEDDED_TERMINAL_STATUS: LazyLock<Regex> = LazyLock::new(|| {
    // Python ends this with `\b`; it is checked in `terminal_provider_status`.
    pyre::compile(r#"["']?(?:code|status|status_code)["']?[⟦s⟧]*[:=][⟦s⟧]*["']?(40[123])"#)
});

static CONTENT_FILTER_CODE: LazyLock<Regex> =
    LazyLock::new(|| pyre::compile(r#"["']code["'][⟦s⟧]*:[⟦s⟧]*["']content_filter["']"#));

fn terminal_provider_status(text: &str, status: Option<u16>) -> Option<u16> {
    if matches!(status, Some(401..=403)) {
        return status;
    }
    if status.is_some_and(|s| s < 500) {
        return None;
    }
    if let Some(found) = pyre::finditer(&EMBEDDED_TERMINAL_STATUS, text, false, true).first() {
        return found[1].parse().ok();
    }
    contains(text, markers::BILLING).then_some(402)
}

fn class(
    error_class: &'static str,
    status_code: u16,
    retry_after_seconds: Option<i64>,
    terminal: bool,
) -> UpstreamErrorClass {
    UpstreamErrorClass {
        error_class,
        status_code,
        retry_after_seconds,
        terminal,
    }
}

/// Classify a failure raised while calling an upstream provider, or `None`
/// for a client-shaped error that keeps its passthrough handling.
#[must_use]
pub fn classify_upstream_error(facts: &ErrorFacts) -> Option<UpstreamErrorClass> {
    let text = facts.text();
    let status = facts.status();
    let retry_after = facts.retry_after_seconds();

    if facts.error_class.as_deref() == Some(t::HOSTED_CREDIT_RESERVED) {
        let hinted = facts.retry_after_seconds_attr.filter(|n| *n != 0);
        return Some(class(
            t::HOSTED_CREDIT_RESERVED,
            429,
            hinted.or(retry_after),
            false,
        ));
    }
    if contains(&text, markers::HOSTED_TARIFF_UNCONFIGURED) {
        let code = if matches!(status, Some(502 | 503)) {
            status.unwrap_or(503)
        } else {
            503
        };
        return Some(class(t::HOSTED_TARIFF_UNCONFIGURED, code, None, true));
    }
    let code_is_content_filter = facts
        .code
        .as_ref()
        .is_some_and(|c| c.render() == "content_filter" && matches!(c, super::facts::Attr::Str(_)));
    if contains(&text, markers::PROVIDER_POLICY_REFUSAL)
        || code_is_content_filter
        || CONTENT_FILTER_CODE.is_match(&text)
    {
        let code = if matches!(status, Some(400 | 403 | 422)) {
            status.unwrap_or(400)
        } else {
            400
        };
        return Some(class(t::UPSTREAM_POLICY_REFUSAL, code, None, true));
    }
    if contains(&text, markers::PROTOCOL_MISMATCH) {
        return Some(class(t::UPSTREAM_PROTOCOL, 400, None, true));
    }

    // Billing and credential refusals are terminal whatever wraps them.
    match terminal_provider_status(&text, status) {
        Some(402) => return Some(class(t::UPSTREAM_QUOTA_EXHAUSTED, 402, None, true)),
        Some(code @ (401 | 403)) => return Some(class(t::UPSTREAM_AUTH, code, None, true)),
        _ => {}
    }

    if facts.mro_contains("MidStreamFallbackError") {
        return Some(class(t::UPSTREAM_DISCONNECT, 502, retry_after, false));
    }
    if facts.is_connection_exception() {
        return Some(class(t::NETWORK, 503, retry_after, false));
    }
    if status == Some(429)
        || facts.mro_contains("RateLimitError")
        || facts.mro_contains("ResourceExhausted")
        || facts.mro_contains("TooManyRequests")
    {
        if contains(&text, markers::QUOTA) {
            return Some(class(t::UPSTREAM_QUOTA_EXHAUSTED, 429, retry_after, true));
        }
        return Some(class(t::UPSTREAM_RATE_LIMITED, 429, retry_after, false));
    }
    if status == Some(401) {
        return Some(class(t::UPSTREAM_AUTH, 401, None, true));
    }
    let overloaded_text = contains(&text, markers::OVERLOAD);
    if matches!(status, Some(502 | 503 | 529))
        || (matches!(status, None | Some(500)) && overloaded_text)
    {
        if matches!(status, Some(503 | 529)) || overloaded_text {
            let code = status
                .filter(|s| matches!(s, 502 | 503 | 529))
                .unwrap_or(502);
            return Some(class(t::UPSTREAM_OVERLOADED, code, retry_after, false));
        }
        return Some(class(t::UPSTREAM_ERROR, 502, retry_after, false));
    }
    if status.is_some_and(|s| (400..500).contains(&s)) {
        return None;
    }
    if status.is_none() && contains(&text, markers::NETWORK) {
        return Some(class(t::NETWORK, 503, retry_after, false));
    }
    Some(class(t::UPSTREAM_ERROR, 502, retry_after, false))
}

fn is_local_translation_error(facts: &ErrorFacts) -> bool {
    if !matches!(facts.base, Base::TypeError | Base::ValueError) {
        return false;
    }
    let root = |module: &str| module.split('.').next().unwrap_or("").to_owned();
    let provider_roots = ["litellm", "openai", "httpx", "json"];
    if !facts.mro.is_empty() && provider_roots.contains(&root(&facts.module).as_str()) {
        return false;
    }
    if facts.base == Base::TypeError {
        return true;
    }
    facts
        .frames
        .iter()
        .any(|f| markers::PARAM_MAPPING_FRAMES.contains(&f.as_str()))
}

/// Whether the failure is a local request-translation bug rather than an
/// upstream fault. litellm's `APIConnectionError` wrapper is looked through
/// once, `__cause__` before `__context__`.
#[must_use]
pub fn is_gateway_translation_error(facts: &ErrorFacts) -> bool {
    let wrapper = facts.mro.iter().any(|n| n == "APIConnectionError")
        && facts.module.split('.').next() == Some("litellm");
    if wrapper {
        let inner = facts.cause.as_deref().or(facts.context.as_deref());
        return inner.is_some_and(is_local_translation_error);
    }
    is_local_translation_error(facts)
}

/// Whether the gateway should retry this failure with another bounded attempt.
#[must_use]
pub fn is_retryable_upstream_failure(facts: &ErrorFacts) -> bool {
    if is_gateway_translation_error(facts) {
        return false;
    }
    let text = facts.text();
    if contains(&text, markers::NON_RETRYABLE) || facts.terminal {
        return false;
    }
    let error_class = facts.error_class.as_deref();
    if error_class.is_some_and(|c| t::NON_RETRYABLE_CLASSES.contains(&c)) {
        return false;
    }
    if let Some(classified) = classify_upstream_error(facts) {
        if classified.terminal || t::NON_RETRYABLE_CLASSES.contains(&classified.error_class) {
            return false;
        }
        if t::RETRYABLE_CLASSES.contains(&classified.error_class) {
            return true;
        }
    }
    if error_class.is_some_and(|c| t::RETRYABLE_CLASSES.contains(&c)) {
        return true;
    }
    let status = facts.status();
    if error_class.is_none() && status.is_some_and(|s| t::RETRYABLE_STATUS_CODES.contains(&s)) {
        return true;
    }
    if status.is_some_and(|s| (400..500).contains(&s)) {
        return false;
    }
    contains(&text, markers::RETRYABLE)
}

/// Whether an explicit upstream rejection of the Anthropic passthrough may
/// be replayed. `x_should_retry` is the upstream's `x-should-retry` header.
#[must_use]
pub fn is_retryable_passthrough_rejection(
    facts: &ErrorFacts,
    x_should_retry: Option<&str>,
) -> bool {
    if !facts
        .status()
        .is_some_and(|s| t::PASSTHROUGH_RETRYABLE_STATUS_CODES.contains(&s))
    {
        return false;
    }
    if x_should_retry.is_some_and(|v| v.trim().to_lowercase() == "false") {
        return false;
    }
    if classify_upstream_error(facts).is_some_and(|c| c.terminal) {
        return false;
    }
    is_retryable_upstream_failure(facts)
}

/// Best-effort `error_class` for a usage row recorded from a status and a
/// detail string alone.
#[must_use]
pub fn classify_recorded_error(status_code: u16, detail: Option<&str>) -> Option<&'static str> {
    if status_code < 400 {
        return None;
    }
    let text = detail.unwrap_or("").to_lowercase();
    if contains(&text, markers::HOSTED_TARIFF_UNCONFIGURED) {
        return Some(t::HOSTED_TARIFF_UNCONFIGURED);
    }
    if contains(&text, markers::GATEWAY_TRANSLATION) {
        return Some(t::GATEWAY_TRANSLATION);
    }
    if status_code == 499 {
        return Some(t::CLIENT_CANCELLED);
    }
    if contains(&text, markers::BUDGET_DENIAL) {
        return Some(t::BUDGET_EXCEEDED);
    }
    if contains(&text, markers::PROVIDER_POLICY_REFUSAL) || CONTENT_FILTER_CODE.is_match(&text) {
        return Some(t::UPSTREAM_POLICY_REFUSAL);
    }
    match status_code {
        429 => Some(if contains(&text, markers::QUOTA) {
            t::UPSTREAM_QUOTA_EXHAUSTED
        } else {
            t::UPSTREAM_RATE_LIMITED
        }),
        401 => Some(t::UPSTREAM_AUTH),
        502 | 503 | 529 => Some(if contains(&text, markers::DISCONNECT_DETAIL) {
            t::UPSTREAM_DISCONNECT
        } else if contains(&text, markers::NETWORK) {
            t::NETWORK
        } else if matches!(status_code, 503 | 529) || contains(&text, markers::OVERLOAD) {
            t::UPSTREAM_OVERLOADED
        } else {
            t::UPSTREAM_ERROR
        }),
        s if s >= 500 => Some(t::UPSTREAM_ERROR),
        _ => None,
    }
}

/// Whether a recorded failure is one that passes without anyone acting.
#[must_use]
pub fn is_transient_recorded_error(status_code: u16, detail: Option<&str>) -> bool {
    classify_recorded_error(status_code, detail).is_some_and(|c| t::RETRYABLE_CLASSES.contains(&c))
}

/// Whether an error text is the gateway's own budget denial.
#[must_use]
pub fn is_preloop_budget_denial_detail(detail: Option<&str>) -> bool {
    contains(&detail.unwrap_or("").to_lowercase(), markers::BUDGET_DENIAL)
}
