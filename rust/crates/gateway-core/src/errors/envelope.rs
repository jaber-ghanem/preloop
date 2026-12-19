//! Provider-native error bodies and their headers (T2.3).
//!
//! Ported from `ModelGatewayAPIError` in
//! `backend/preloop/services/model_gateway_errors.py` and the budget denials
//! of `model_gateway_denials.py`. Nothing here touches HTTP types: a body is a
//! JSON value and headers are name/value pairs, so the corpus can replay it
//! and any server can send it.

use serde_json::{Map, Value, json};

use crate::pystr::{py_json_dumps_sorted, py_str};

/// The reconnect error class the subscription routes raise.
pub const CLAUDE_SUBSCRIPTION_RECONNECT_ERROR: &str = "claude_subscription_reconnect_required";
/// Status of every budget denial.
pub const BUDGET_DENIAL_STATUS_CODE: i64 = 429;
/// `Retry-After` when the budget window's reset is unknown.
pub const DEFAULT_BUDGET_RETRY_AFTER_SECONDS: i64 = 3600;
/// Machine code of an account or key budget denial.
pub const BUDGET_LIMIT_EXCEEDED_CODE: &str = "budget_limit_exceeded";
/// Machine code of a flow execution budget denial.
pub const EXECUTION_BUDGET_EXCEEDED_CODE: &str = "execution_budget_exceeded";

/// Message fragments of every budget denial the gateway has produced, kept so
/// older enforcers' plain `403` is still recognised.
const BUDGET_MESSAGE_MARKERS: [&str; 5] = [
    "budget exceeded",
    "budget hard limit exceeded",
    "limit for hosted model reached",
    "limit for hosted models reached",
    "budget enforcement requires pricing information",
];

/// The router format an error is rendered in.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Provider {
    /// `OpenAI` chat, responses and embeddings routes (and every provider
    /// served on them).
    OpenAi,
    /// The Anthropic messages route.
    Anthropic,
    /// The Gemini routes.
    Gemini,
}

impl Provider {
    /// The wire name used in fixtures and logs.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::OpenAi => "openai",
            Self::Anthropic => "anthropic",
            Self::Gemini => "gemini",
        }
    }

    /// Parse a router format name.
    #[must_use]
    pub fn parse(name: &str) -> Option<Self> {
        match name {
            "openai" => Some(Self::OpenAi),
            "anthropic" => Some(Self::Anthropic),
            "gemini" => Some(Self::Gemini),
            _ => None,
        }
    }
}

/// Who decided the failure.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorOrigin {
    /// The model provider produced it.
    Upstream,
    /// Preloop produced it.
    Gateway,
}

impl ErrorOrigin {
    /// The wire name.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Upstream => "upstream",
            Self::Gateway => "gateway",
        }
    }

    /// Parse the wire name.
    #[must_use]
    pub fn parse(name: &str) -> Option<Self> {
        match name {
            "upstream" => Some(Self::Upstream),
            "gateway" => Some(Self::Gateway),
            _ => None,
        }
    }
}

/// Header name/value pairs, in the order and spelling the builder wrote them.
pub type HeaderList = Vec<(String, String)>;

fn set_header(headers: &mut HeaderList, name: &str, value: &str) {
    match headers.iter_mut().find(|(k, _)| k == name) {
        Some(slot) => value.clone_into(&mut slot.1),
        None => headers.push((name.to_owned(), value.to_owned())),
    }
}

fn default_error_type(provider: Provider, status_code: i64) -> &'static str {
    match provider {
        Provider::Gemini => match status_code {
            400 => "INVALID_ARGUMENT",
            401 => "UNAUTHENTICATED",
            403 => "PERMISSION_DENIED",
            404 => "NOT_FOUND",
            429 => "RESOURCE_EXHAUSTED",
            s if s >= 500 => "INTERNAL",
            _ => "UNKNOWN",
        },
        Provider::Anthropic => match status_code {
            400 => "invalid_request_error",
            401 => "authentication_error",
            403 => "permission_error",
            404 => "not_found_error",
            429 => "rate_limit_error",
            529 => "overloaded_error",
            _ => "api_error",
        },
        Provider::OpenAi => match status_code {
            400 => "invalid_request_error",
            401 => "authentication_error",
            403 => "permission_error",
            404 => "not_found_error",
            429 => "rate_limit_error",
            _ => "api_error",
        },
    }
}

/// A gateway error rendered in the target client's format.
#[derive(Debug, Clone)]
pub struct GatewayError {
    /// Router format.
    pub provider: Provider,
    /// HTTP status of the response.
    pub status_code: i64,
    /// Client-facing message.
    pub message: String,
    /// Provider-native error type; empty or `None` takes the default for the
    /// provider and status.
    pub error_type: Option<String>,
    /// `OpenAI` `param`.
    pub param: Option<String>,
    /// `OpenAI` `code`, also the Preloop machine code of a denial.
    pub code: Option<String>,
    /// Shared upstream failure class (`X-Preloop-Error-Class`).
    pub error_class: Option<String>,
    /// `Retry-After` seconds.
    pub retry_after_seconds: Option<i64>,
    /// Whether retrying cannot help.
    pub terminal: bool,
    /// `OpenAI` `provider_detail` hint.
    pub provider_detail: Option<String>,
    /// Who decided the failure; `None` leaves the body unchanged.
    pub origin: Option<ErrorOrigin>,
    /// The upstream provider that produced the failure.
    pub upstream_provider: Option<String>,
    /// The status the upstream provider reported.
    pub upstream_status: Option<i64>,
    /// The gateway's request id.
    pub request_id: Option<String>,
    /// The first failure of a run the gateway stopped.
    pub cause: Option<Map<String, Value>>,
    /// Headers a route adds (`WWW-Authenticate`, a relayed `x-should-retry`).
    pub extra_response_headers: Option<HeaderList>,
    /// Set on budget denials, which render and carry headers differently.
    pub budget_reset_seconds: Option<i64>,
    denial: bool,
}

impl GatewayError {
    /// An error with every optional field unset.
    #[must_use]
    pub fn new(provider: Provider, status_code: i64, message: impl Into<String>) -> Self {
        Self {
            provider,
            status_code,
            message: message.into(),
            error_type: None,
            param: None,
            code: None,
            error_class: None,
            retry_after_seconds: None,
            terminal: false,
            provider_detail: None,
            origin: None,
            upstream_provider: None,
            upstream_status: None,
            request_id: None,
            cause: None,
            extra_response_headers: None,
            budget_reset_seconds: None,
            denial: false,
        }
    }

    /// The error type, defaulted for the provider and status when unset.
    #[must_use]
    pub fn effective_error_type(&self) -> String {
        match self.error_type.as_deref() {
            Some(t) if !t.is_empty() => t.to_owned(),
            _ => default_error_type(self.provider, self.status_code).to_owned(),
        }
    }

    /// Whether this error is a budget denial built by [`budget_denial_error`].
    #[must_use]
    pub const fn is_denial_type(&self) -> bool {
        self.denial
    }

    /// Machine-readable origin fields, empty unless `origin` is set.
    #[must_use]
    pub fn origin_fields(&self) -> Map<String, Value> {
        let mut fields = Map::new();
        let Some(origin) = self.origin else {
            return fields;
        };
        fields.insert("origin".into(), json!(origin.as_str()));
        if let Some(p) = self.upstream_provider.as_deref().filter(|p| !p.is_empty()) {
            fields.insert("provider".into(), json!(p));
        }
        if let Some(c) = self.error_class.as_deref().filter(|c| !c.is_empty()) {
            fields.insert("category".into(), json!(c));
        }
        if let Some(s) = self.upstream_status {
            fields.insert("upstream_status".into(), json!(s));
        }
        if let Some(r) = self.request_id.as_deref().filter(|r| !r.is_empty()) {
            fields.insert("request_id".into(), json!(r));
        }
        if let Some(cause) = self.cause.as_ref().filter(|c| !c.is_empty()) {
            fields.insert("cause".into(), Value::Object(cause.clone()));
        }
        fields
    }

    /// The provider-native response body.
    #[must_use]
    pub fn to_payload(&self) -> Value {
        let mut payload = self.base_payload();
        if self.denial {
            match self.provider {
                Provider::OpenAi => {
                    let error = &mut payload["error"];
                    error["code"] = json!("insufficient_quota");
                    error["preloop_code"] = json!(self.preloop_code());
                }
                Provider::Gemini => {
                    payload["error"]["details"] = json!([
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": self.preloop_code().to_uppercase(),
                            "domain": "preloop.ai",
                        },
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": format!("{}s", self.denial_retry_after()),
                        },
                    ]);
                }
                Provider::Anthropic => {}
            }
        }
        payload
    }

    fn base_payload(&self) -> Value {
        let error_type = self.effective_error_type();
        let origin = self.origin_fields();
        match self.provider {
            Provider::Gemini => {
                let mut error = Map::new();
                error.insert("code".into(), json!(self.status_code));
                error.insert("message".into(), json!(self.message));
                error.insert("status".into(), json!(error_type));
                if !origin.is_empty() {
                    let fallback = self
                        .code
                        .as_deref()
                        .filter(|c| !c.is_empty())
                        .unwrap_or(&error_type);
                    error.insert(
                        "details".into(),
                        gemini_origin_details(&origin, Some(fallback)),
                    );
                }
                json!({ "error": error })
            }
            Provider::Anthropic => {
                let mut error = Map::new();
                error.insert("type".into(), json!(error_type));
                error.insert("message".into(), json!(self.message));
                error.extend(origin);
                json!({ "type": "error", "error": error })
            }
            Provider::OpenAi => {
                let mut error = Map::new();
                error.insert("message".into(), json!(self.message));
                error.insert("type".into(), json!(error_type));
                error.insert("param".into(), json!(self.param));
                error.insert("code".into(), json!(self.code));
                if let Some(detail) = self.provider_detail.as_deref().filter(|d| !d.is_empty()) {
                    error.insert("provider_detail".into(), json!(detail));
                }
                error.extend(origin);
                json!({ "error": error })
            }
        }
    }

    /// The Preloop machine code of a denial (`budget_limit_exceeded` by default).
    #[must_use]
    pub fn preloop_code(&self) -> &str {
        self.code
            .as_deref()
            .filter(|c| !c.is_empty())
            .unwrap_or(BUDGET_LIMIT_EXCEEDED_CODE)
    }

    fn denial_retry_after(&self) -> i64 {
        match self.retry_after_seconds {
            Some(s) if s != 0 => s,
            _ => DEFAULT_BUDGET_RETRY_AFTER_SECONDS,
        }
    }

    /// Retry and terminal hints for gateway clients.
    #[must_use]
    pub fn response_headers(&self) -> HeaderList {
        let mut headers = HeaderList::new();
        if self.denial {
            set_header(
                &mut headers,
                "retry-after",
                &self.denial_retry_after().to_string(),
            );
            for (name, value) in self.extra_response_headers.iter().flatten() {
                set_header(&mut headers, name, value);
            }
            set_header(&mut headers, "x-should-retry", "false");
            return headers;
        }
        if let Some(seconds) = self.retry_after_seconds {
            set_header(&mut headers, "Retry-After", &seconds.to_string());
        }
        if let Some(class) = self.error_class.as_deref().filter(|c| !c.is_empty()) {
            set_header(&mut headers, "X-Preloop-Error-Class", class);
        }
        if self.terminal {
            set_header(&mut headers, "X-Preloop-Retry-Terminal", "true");
        }
        for (name, value) in self.extra_response_headers.iter().flatten() {
            set_header(&mut headers, name, value);
        }
        if self.provider == Provider::Anthropic
            && self.status_code == 503
            && self.code.as_deref() == Some("missing_refresh_token")
        {
            headers.retain(|(k, _)| !k.eq_ignore_ascii_case("x-should-retry"));
        }
        let class = self.error_class.as_deref().unwrap_or("");
        if self.terminal
            || class == "upstream_policy_refusal"
            || class == CLAUDE_SUBSCRIPTION_RECONNECT_ERROR
        {
            headers.retain(|(k, _)| !k.eq_ignore_ascii_case("x-should-retry"));
            set_header(&mut headers, "x-should-retry", "false");
        }
        headers
    }
}

/// Render origin fields as Gemini `google.rpc` error details.
#[must_use]
pub fn gemini_origin_details(fields: &Map<String, Value>, fallback_reason: Option<&str>) -> Value {
    let reason = fields
        .get("category")
        .and_then(Value::as_str)
        .filter(|c| !c.is_empty())
        .or(fallback_reason.filter(|r| !r.is_empty()))
        .unwrap_or("gateway_error");
    let metadata: Map<String, Value> = fields
        .iter()
        .map(|(key, value)| {
            let text = if value.is_object() {
                py_json_dumps_sorted(value)
            } else {
                py_str(value)
            };
            (key.clone(), Value::String(text))
        })
        .collect();
    json!([{
        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
        "reason": reason.to_uppercase(),
        "domain": "preloop.ai",
        "metadata": metadata,
    }])
}

/// Build the `429` budget denial for `provider`.
///
/// `provider` is a router format; anything other than `openai`, `anthropic`
/// or `gemini` renders the `OpenAI` shape.
#[must_use]
pub fn budget_denial_error(
    provider: &str,
    reason: Option<&str>,
    message: &str,
    reset_seconds: Option<f64>,
) -> GatewayError {
    let provider = Provider::parse(provider).unwrap_or(Provider::OpenAi);
    let error_type = match provider {
        Provider::Anthropic => "billing_error",
        Provider::OpenAi => "insufficient_quota",
        Provider::Gemini => "RESOURCE_EXHAUSTED",
    };
    #[allow(clippy::cast_possible_truncation)]
    let retry_after = match reset_seconds {
        Some(s) if s > 0.0 => (s as i64).max(1),
        _ => DEFAULT_BUDGET_RETRY_AFTER_SECONDS,
    };
    let mut error = GatewayError::new(provider, BUDGET_DENIAL_STATUS_CODE, message);
    error.error_type = Some(error_type.to_owned());
    error.code = Some(
        reason
            .filter(|r| !r.is_empty())
            .unwrap_or(BUDGET_LIMIT_EXCEEDED_CODE)
            .to_owned(),
    );
    error.retry_after_seconds = Some(retry_after);
    error.terminal = true;
    error.budget_reset_seconds = Some(retry_after);
    error.denial = true;
    error
}

/// Whether a gateway error is a Preloop budget denial, in either the `429`
/// shape or the legacy `403` shape.
#[must_use]
pub fn is_budget_denial(error: &GatewayError) -> bool {
    if error.denial {
        return true;
    }
    if error.status_code != 403 && error.status_code != BUDGET_DENIAL_STATUS_CODE {
        return false;
    }
    let code = error.code.as_deref().unwrap_or("");
    if code == BUDGET_LIMIT_EXCEEDED_CODE || code == EXECUTION_BUDGET_EXCEEDED_CODE {
        return true;
    }
    if error.status_code != 403 {
        return false;
    }
    let message = error.message.to_lowercase();
    BUDGET_MESSAGE_MARKERS.iter().any(|m| message.contains(m))
}

/// Re-render a budget denial from any source in the `429` contract; other
/// errors are returned unchanged.
#[must_use]
pub fn reraise_as_budget_denial(error: GatewayError, provider: &str) -> GatewayError {
    if !is_budget_denial(&error) {
        return error;
    }
    let code = error
        .code
        .as_deref()
        .filter(|c| *c == BUDGET_LIMIT_EXCEEDED_CODE || *c == EXECUTION_BUDGET_EXCEEDED_CODE);
    let reset = match error.budget_reset_seconds {
        Some(s) if s != 0 => Some(s),
        _ => error.retry_after_seconds,
    };
    #[allow(clippy::cast_precision_loss)]
    budget_denial_error(provider, code, &error.message, reset.map(|s| s as f64))
}
