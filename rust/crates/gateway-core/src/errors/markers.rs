//! Marker lists, generated from `backend/preloop/services/upstream_errors.py`.
//!
//! The corpus test (`tests/error_corpus.rs`) diffs every one of them: a marker
//! added or changed in Python fails there until it is mirrored here.

pub(crate) const QUOTA: &[&str] = &[
    "insufficient_quota",
    "exceeded your current quota",
    "rate_limit_reached",
    "tokens per day",
    "requests per day",
    "tpd",
    "rpd",
    "daily limit",
    "monthly limit",
    "credit balance",
    "billing",
    "quota",
];

pub(crate) const BUDGET_DENIAL: &[&str] = &[
    "model gateway budget exceeded",
    "model gateway budget enforcement requires pricing",
    "execution budget exceeded",
    "preloop budget exceeded",
    "budget_limit_exceeded",
    "execution_budget_exceeded",
    "limit for hosted model reached",
    "limit for hosted models reached",
];

pub(crate) const OVERLOAD: &[&str] = &[
    "overloaded",
    "engine_overloaded",
    "at capacity",
    "server is busy",
];

pub(crate) const HOSTED_TARIFF_UNCONFIGURED: &[&str] =
    &["hosted_tariff_unconfigured", "no operator tariff"];

pub(crate) const GATEWAY_TRANSLATION: &[&str] = &[
    "gateway_translation_error",
    "could not translate this request",
];

pub(crate) const PROTOCOL_MISMATCH: &[&str] = &[
    "unsupported protocol",
    "unsupported_protocol",
    "unsupported endpoint",
    "does not support chat completions",
    "does not support chat/completions",
    "only supports the responses api",
    "only supported in the responses api",
];

pub(crate) const PROVIDER_POLICY_REFUSAL: &[&str] = &[
    "contentpolicyviolationerror",
    "content_policy_violation",
    "content_filter_policy",
    "cyber_policy",
    "responsibleaipolicyviolation",
    "blocked by our safety systems",
    "request was rejected as a result of the safety system",
    "violating our usage policy",
    "content filtering policy",
    "the response was blocked.",
    "the response was filtered due to the prompt triggering azure openai's content management",
    "your task failed as a result of our safety system",
    "your request was rejected as a result of our safety system",
];

pub(crate) const NETWORK: &[&str] = &[
    "connection refused",
    "connection reset",
    "connection error",
    "connect error",
    "timed out",
    "timeout",
    "temporarily unavailable",
    "name or service not known",
    "getaddrinfo",
    "remote protocol error",
    "peer closed connection",
];

pub(crate) const BILLING: &[&str] = &[
    "payment required",
    "requires more credits",
    "insufficient credits",
    "out of credits",
    "insufficient balance",
    "insufficient_quota",
    "credit balance is too low",
];

pub(crate) const DISCONNECT_DETAIL: &[&str] = &[
    "disconnected mid-stream",
    "midstream",
    "mid-stream",
    "incomplete chunked read",
    "peer closed connection",
];

pub(crate) const RETRYABLE: &[&str] = &[
    "provider_unavailable",
    "upstream_disconnect",
    "disconnected mid-stream",
    "json error injected into sse stream",
    "midstreamfallbackerror",
];

pub(crate) const NON_RETRYABLE: &[&str] = &[
    "hosted_tariff_unconfigured",
    "no operator tariff",
    "does not support parameters",
    "unsupported parameter",
    "unsupported_parameter",
    "parallel_tool_calls",
    "invalid_request",
    "invalid api key",
    "incorrect api key",
    "authentication",
];

pub(crate) const PARAM_MAPPING_FRAMES: &[&str] = &[
    "_build_completion_kwargs",
    "get_optional_params",
    "map_openai_params",
    "pre_process_non_default_params",
    "pre_process_optional_params",
];
