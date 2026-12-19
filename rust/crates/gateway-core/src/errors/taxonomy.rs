//! The stable error taxonomy stored in `ApiUsage.error_class`.
//!
//! Values and sets are those of `backend/preloop/services/upstream_errors.py`.

/// `network`: the connection failed before or during the exchange.
pub const NETWORK: &str = "network";
/// `upstream_overloaded`.
pub const UPSTREAM_OVERLOADED: &str = "upstream_overloaded";
/// `upstream_rate_limited`.
pub const UPSTREAM_RATE_LIMITED: &str = "upstream_rate_limited";
/// `upstream_quota_exhausted`.
pub const UPSTREAM_QUOTA_EXHAUSTED: &str = "upstream_quota_exhausted";
/// `upstream_auth`.
pub const UPSTREAM_AUTH: &str = "upstream_auth";
/// `upstream_policy_refusal`.
pub const UPSTREAM_POLICY_REFUSAL: &str = "upstream_policy_refusal";
/// `upstream_protocol`.
pub const UPSTREAM_PROTOCOL: &str = "upstream_protocol";
/// `upstream_error`: the opaque provider-side bucket.
pub const UPSTREAM_ERROR: &str = "upstream_error";
/// `budget_exceeded`: the gateway's own budget refusal.
pub const BUDGET_EXCEEDED: &str = "budget_exceeded";
/// `hosted_credit_reserved`.
pub const HOSTED_CREDIT_RESERVED: &str = "hosted_credit_reserved";
/// `upstream_disconnect`.
pub const UPSTREAM_DISCONNECT: &str = "upstream_disconnect";
/// `client_cancelled`.
pub const CLIENT_CANCELLED: &str = "client_cancelled";
/// `hosted_tariff_unconfigured`.
pub const HOSTED_TARIFF_UNCONFIGURED: &str = "hosted_tariff_unconfigured";
/// `stream_abandoned`.
pub const STREAM_ABANDONED: &str = "stream_abandoned";
/// `gateway_translation_error`.
pub const GATEWAY_TRANSLATION: &str = "gateway_translation_error";

/// Known-transient classes. `upstream_error` is deliberately absent: it is
/// the presentation bucket for opaque failures.
pub(crate) const RETRYABLE_CLASSES: &[&str] = &[
    NETWORK,
    UPSTREAM_DISCONNECT,
    UPSTREAM_OVERLOADED,
    UPSTREAM_RATE_LIMITED,
    HOSTED_CREDIT_RESERVED,
];

pub(crate) const NON_RETRYABLE_CLASSES: &[&str] = &[
    UPSTREAM_POLICY_REFUSAL,
    UPSTREAM_AUTH,
    UPSTREAM_PROTOCOL,
    UPSTREAM_QUOTA_EXHAUSTED,
    CLIENT_CANCELLED,
    STREAM_ABANDONED,
    HOSTED_TARIFF_UNCONFIGURED,
    GATEWAY_TRANSLATION,
    BUDGET_EXCEEDED,
];

pub(crate) const RETRYABLE_STATUS_CODES: &[u16] =
    &[408, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529];

/// Explicit upstream rejections the Anthropic passthrough may replay.
pub(crate) const PASSTHROUGH_RETRYABLE_STATUS_CODES: &[u16] = &[502, 503, 504, 529];

/// Whether a recorded `error_class` means "do not try this again".
#[must_use]
pub fn is_terminal_error_class(error_class: Option<&str>) -> bool {
    error_class.is_some_and(|c| NON_RETRYABLE_CLASSES.contains(&c))
}

/// How the gateway classified an upstream failure.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpstreamErrorClass {
    /// Stable taxonomy value.
    pub error_class: &'static str,
    /// HTTP status the gateway answers the client with.
    pub status_code: u16,
    /// Provider-supplied Retry-After, in seconds.
    pub retry_after_seconds: Option<i64>,
    /// Retrying is hopeless.
    pub terminal: bool,
}
