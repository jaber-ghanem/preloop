//! The upstream error taxonomy, classifier and retry rules (T2.5).
//!
//! Ported from `backend/preloop/services/upstream_errors.py` and the retry
//! helpers in `openai_gateway.py`, and held to them by the recorded
//! [error corpus](../../../../docs/architecture/gateway-migration/error-corpus.md).

mod classify;
mod detail;
mod envelope;
mod facts;
mod markers;
mod retry;
mod taxonomy;

pub use classify::{
    classify_recorded_error, classify_upstream_error, is_gateway_translation_error,
    is_preloop_budget_denial_detail, is_retryable_passthrough_rejection,
    is_retryable_upstream_failure, is_transient_recorded_error,
};
pub use detail::{
    MAX_ALERT_UPSTREAM_BODY_CHARS, ORIGIN_LABELLED_UPSTREAM_STATUSES, UpstreamErrorDetail,
    extract_upstream_error_detail, provider_message_from_label, summarize_upstream_body_for_alert,
    upstream_origin_message,
};
pub use envelope::{
    BUDGET_DENIAL_STATUS_CODE, BUDGET_LIMIT_EXCEEDED_CODE, CLAUDE_SUBSCRIPTION_RECONNECT_ERROR,
    DEFAULT_BUDGET_RETRY_AFTER_SECONDS, EXECUTION_BUDGET_EXCEEDED_CODE, ErrorOrigin, GatewayError,
    HeaderList, Provider, budget_denial_error, gemini_origin_details, is_budget_denial,
    reraise_as_budget_denial,
};
pub use facts::{Attr, Base, ErrorFacts};
pub use retry::RetryPolicy;
pub use taxonomy::{
    BUDGET_EXCEEDED, CLIENT_CANCELLED, GATEWAY_TRANSLATION, HOSTED_CREDIT_RESERVED,
    HOSTED_TARIFF_UNCONFIGURED, NETWORK, STREAM_ABANDONED, UPSTREAM_AUTH, UPSTREAM_DISCONNECT,
    UPSTREAM_ERROR, UPSTREAM_OVERLOADED, UPSTREAM_POLICY_REFUSAL, UPSTREAM_PROTOCOL,
    UPSTREAM_QUOTA_EXHAUSTED, UPSTREAM_RATE_LIMITED, UpstreamErrorClass, is_terminal_error_class,
};
