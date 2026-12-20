//! Forwarding to the Python gateway, which keeps every decision.
//!
//! Every request the Rust process does not serve itself goes to the Python
//! gateway as it came, its body streamed, and Python's answer comes back as
//! it went, its body streamed too. One request differs:
//! `POST /openai/v1/responses` carries the internal key, so that Python may
//! answer with a *handoff* (the native upstream call for Rust to make; see
//! [`crate::handoff`]) instead of the client's response.
//!
//! A client can never present the key: any copy it sends is removed before
//! the request goes on, and the internal routes (`/internal/...`) are never
//! forwarded.

use std::fmt::Write as _;
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::extract::Request;
use axum::http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header};
use axum::response::Response;
use gateway_core::config::Env;
use gateway_core::errors::{GatewayError, Provider};
use hmac::{Hmac, KeyInit, Mac};
use sha2::Sha256;

use crate::handoff;
use crate::scope::Scope;

/// Where the Python gateway listens, e.g. `http://gateway-python:8000`.
pub const BACKEND_URL_ENV: &str = "PRELOOP_GATEWAY_BACKEND_URL";

/// The header that carries the internal key (`gateway_internal.py`).
pub const INTERNAL_AUTH_HEADER: &str = "x-preloop-gateway-internal";

/// The label the internal key is derived under.
const AUTH_LABEL: &[u8] = b"preloop/gateway-internal/call-auth/v1";

/// Python's signing key when `SECRET_KEY` is unset (development only; the
/// production settings refuse to start without one).
const DEV_SECRET_KEY: &str = "development_secret_key_do_not_use_in_production";

/// How long a connection to the Python gateway may take to open.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// The only route whose call carries the internal key.
pub const HANDOFF_ROUTE: &str = "/openai/v1/responses";

/// Headers that describe one connection, not the message (RFC 9110 7.6.1),
/// plus the ones the proxy sets itself.
const NOT_FORWARDED: [&str; 11] = [
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "x-forwarded-for",
    "x-forwarded-proto",
];

/// `hex(HMAC-SHA256(secret_key, label))`, as `internal_auth_value` computes it.
#[must_use]
pub fn internal_key(secret_key: &str) -> String {
    let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(secret_key.as_bytes())
        .unwrap_or_else(|_| unreachable!("HMAC takes a key of any length"));
    mac.update(AUTH_LABEL);
    let digest = mac.finalize().into_bytes();
    let mut hex = String::with_capacity(digest.len() * 2);
    for byte in digest {
        let _ = write!(hex, "{byte:02x}");
    }
    hex
}

/// The signing key Python uses: `SECRET_KEY`, else the development default.
#[must_use]
pub fn secret_key(env: &Env) -> String {
    env.get("SECRET_KEY")
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| DEV_SECRET_KEY.to_owned())
}

/// Whether a request for `path` (decoded) is served by the Python gateway.
/// The internal routes are not reachable from outside.
#[must_use]
pub fn is_forwarded(path: &str) -> bool {
    !(path == "/internal" || path.starts_with("/internal/"))
}

/// Whether a request is offered a handoff: the internal key goes with it.
#[must_use]
pub fn wants_handoff(method: &str, path: &str) -> bool {
    method == "POST" && path == HANDOFF_ROUTE
}

/// The Python gateway and the clients Rust uses.
#[derive(Debug)]
pub struct Backend {
    base: String,
    key: HeaderValue,
    python: reqwest::Client,
    upstream: handoff::Upstreams,
}

/// Why a backend could not be built from the environment.
#[derive(Debug)]
pub struct BackendError(pub String);

impl Backend {
    /// Build the backend from the environment, if one is configured.
    ///
    /// # Errors
    /// When the URL or the TLS settings cannot be used.
    pub fn from_env(env: &Env) -> Result<Option<Arc<Self>>, BackendError> {
        let Some(base) = env.get(BACKEND_URL_ENV).filter(|v| !v.trim().is_empty()) else {
            return Ok(None);
        };
        let upstream = handoff::Upstreams::from_env(env)?;
        Self::new(base.trim(), &secret_key(env), upstream).map(Some)
    }

    /// A backend at `base` that signs with `secret_key`.
    ///
    /// # Errors
    /// When `base` is not an `http` or `https` URL.
    pub fn new(
        base: &str,
        secret_key: &str,
        upstream: handoff::Upstreams,
    ) -> Result<Arc<Self>, BackendError> {
        let parsed = reqwest::Url::parse(base)
            .map_err(|e| BackendError(format!("{BACKEND_URL_ENV}: {e}")))?;
        if !matches!(parsed.scheme(), "http" | "https") {
            return Err(BackendError(format!(
                "{BACKEND_URL_ENV}: the scheme must be http or https"
            )));
        }
        let python = handoff::client_builder()
            .connect_timeout(CONNECT_TIMEOUT)
            .build()
            .map_err(|e| BackendError(format!("{BACKEND_URL_ENV}: {e}")))?;
        let key = HeaderValue::from_str(&internal_key(secret_key))
            .unwrap_or_else(|_| unreachable!("hex is a valid header value"));
        Ok(Arc::new(Self {
            base: base.trim_end_matches('/').to_owned(),
            key,
            python,
            upstream,
        }))
    }

    /// The URL of `path_and_query` on the Python gateway.
    pub(crate) fn url(&self, path_and_query: &str) -> String {
        format!("{}{path_and_query}", self.base)
    }

    /// The client for calls to the Python gateway.
    pub(crate) fn python(&self) -> &reqwest::Client {
        &self.python
    }

    /// The internal key, as a header value.
    pub(crate) fn key(&self) -> &HeaderValue {
        &self.key
    }

    /// The clients for upstream calls.
    pub(crate) fn upstream(&self) -> &handoff::Upstreams {
        &self.upstream
    }

    /// Send `request` to the Python gateway and answer with what it says,
    /// or, on a handoff, with what the upstream says.
    pub async fn forward(self: &Arc<Self>, scope: &Scope, mut request: Request) -> Response {
        let upgrade = is_upgrade(request.headers());
        let client_upgrade = upgrade.then(|| hyper::upgrade::on(&mut request));
        let handoff = wants_handoff(&scope.method, &scope.path);
        let target = request
            .uri()
            .path_and_query()
            .map_or_else(|| request.uri().path().to_owned(), ToString::to_string);
        let (parts, body) = request.into_parts();
        let mut headers = forward_headers(&parts.headers, upgrade);
        if let Ok(client) = HeaderValue::from_str(&scope.client.0) {
            headers.insert(HeaderName::from_static("x-forwarded-for"), client);
        }
        if let Ok(scheme) = HeaderValue::from_str(&scope.scheme) {
            headers.insert(HeaderName::from_static("x-forwarded-proto"), scheme);
        }
        if handoff {
            headers.insert(
                HeaderName::from_static(INTERNAL_AUTH_HEADER),
                self.key.clone(),
            );
        }
        let mut call = self
            .python
            .request(parts.method.clone(), self.url(&target))
            .headers(headers);
        // A request without a body goes on without one (not as an empty
        // chunked body); `content-length`, when sent, travels with the rest.
        if !http_body::Body::is_end_stream(&body) {
            call = call.body(reqwest::Body::wrap_stream(body.into_data_stream()));
        }
        let answer = match call.send().await {
            Ok(answer) => answer,
            Err(error) => return backend_unavailable(&scope.path, &error),
        };
        if let Some(client_upgrade) = client_upgrade
            && answer.status() == StatusCode::SWITCHING_PROTOCOLS
        {
            return tunnel(client_upgrade, answer);
        }
        if handoff
            && answer
                .headers()
                .get(handoff::HANDOFF_HEADER)
                .is_some_and(|v| v.as_bytes() == b"1")
        {
            return handoff::run(Arc::clone(self), answer).await;
        }
        relay(answer)
    }
}

fn is_upgrade(headers: &HeaderMap) -> bool {
    headers.contains_key(header::UPGRADE)
        && headers
            .get_all(header::CONNECTION)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .flat_map(|v| v.split(','))
            .any(|token| token.trim().eq_ignore_ascii_case("upgrade"))
}

/// The client's headers as Python should see them: without the connection
/// headers (but keeping an upgrade's), and never with the internal key.
fn forward_headers(incoming: &HeaderMap, upgrade: bool) -> HeaderMap {
    let mut headers = HeaderMap::with_capacity(incoming.len());
    for (name, value) in incoming {
        let lower = name.as_str();
        if lower == INTERNAL_AUTH_HEADER {
            continue;
        }
        if NOT_FORWARDED.contains(&lower) && !(upgrade && lower == "upgrade") {
            continue;
        }
        headers.append(name.clone(), value.clone());
    }
    if upgrade {
        headers.insert(header::CONNECTION, HeaderValue::from_static("upgrade"));
    }
    headers
}

/// Python's answer as the client's response. `date` and `server` are left
/// to the server layer, which writes them first, as uvicorn does.
pub(crate) fn relay(answer: reqwest::Response) -> Response {
    let status = answer.status();
    let headers = response_headers(answer.headers(), &[]);
    let mut response = Response::new(Body::from_stream(answer.bytes_stream()));
    *response.status_mut() = status;
    *response.headers_mut() = headers;
    response
}

/// Response headers to pass on, minus the connection headers, `date`,
/// `server` and the names in `also_drop`.
pub(crate) fn response_headers(incoming: &HeaderMap, also_drop: &[&str]) -> HeaderMap {
    let mut headers = HeaderMap::with_capacity(incoming.len());
    for (name, value) in incoming {
        let lower = name.as_str();
        if NOT_FORWARDED.contains(&lower)
            || lower == "date"
            || lower == "server"
            || also_drop.contains(&lower)
        {
            continue;
        }
        headers.append(name.clone(), value.clone());
    }
    headers
}

/// Join the client's upgraded connection to Python's.
fn tunnel(client: hyper::upgrade::OnUpgrade, answer: reqwest::Response) -> Response {
    let mut response = Response::new(Body::empty());
    *response.status_mut() = StatusCode::SWITCHING_PROTOCOLS;
    for (name, value) in answer.headers() {
        let lower = name.as_str();
        if lower == "date" || lower == "server" {
            continue;
        }
        response.headers_mut().append(name.clone(), value.clone());
    }
    tokio::spawn(async move {
        let (Ok(client), Ok(mut python)) = (client.await, answer.upgrade().await) else {
            return;
        };
        let mut client = hyper_util::rt::TokioIo::new(client);
        let _ = tokio::io::copy_bidirectional(&mut client, &mut python).await;
    });
    response
}

/// The gateway's own 502 when the Python gateway cannot be reached.
fn backend_unavailable(path: &str, error: &reqwest::Error) -> Response {
    eprintln!("gateway backend unreachable: {error}");
    let provider = if path.starts_with("/anthropic/") {
        Provider::Anthropic
    } else if path.starts_with("/gemini/") {
        Provider::Gemini
    } else {
        Provider::OpenAi
    };
    error_response(&GatewayError::new(
        provider,
        502,
        "Gateway upstream error: the gateway backend is unavailable",
    ))
}

/// A gateway error as its JSON response.
pub(crate) fn error_response(error: &GatewayError) -> Response {
    let body = error.to_payload().to_string();
    let mut response = Response::new(Body::from(body));
    *response.status_mut() = u16::try_from(error.status_code)
        .ok()
        .and_then(|s| StatusCode::from_u16(s).ok())
        .unwrap_or(StatusCode::BAD_GATEWAY);
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    for (name, value) in error.response_headers() {
        if let (Ok(name), Ok(value)) = (
            HeaderName::from_bytes(name.as_bytes()),
            HeaderValue::from_str(&value),
        ) {
            response.headers_mut().append(name, value);
        }
    }
    response
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_key_matches_pythons_derivation() {
        // hmac.new(b"test-secret", b"preloop/gateway-internal/call-auth/v1",
        //          "sha256").hexdigest()
        assert_eq!(
            internal_key("test-secret"),
            "82b56268b50d84b71a510d5de9a64fcae4358ea4414e5f694b3fd0cac7e249a0"
        );
    }

    #[test]
    fn internal_routes_are_never_forwarded() {
        assert!(!is_forwarded("/internal/gateway/record"));
        assert!(!is_forwarded("/internal"));
        assert!(is_forwarded("/internalize"));
        assert!(is_forwarded("/openai/v1/chat/completions"));
    }

    #[test]
    fn only_the_responses_post_is_offered_a_handoff() {
        assert!(wants_handoff("POST", "/openai/v1/responses"));
        assert!(!wants_handoff("GET", "/openai/v1/responses"));
        assert!(!wants_handoff("POST", "/openai/v1/chat/completions"));
        assert!(!wants_handoff("POST", "/openai/v1/responses/"));
    }

    #[test]
    fn a_client_copy_of_the_key_is_dropped() {
        let mut incoming = HeaderMap::new();
        incoming.insert(INTERNAL_AUTH_HEADER, HeaderValue::from_static("forged"));
        incoming.insert("authorization", HeaderValue::from_static("Bearer x"));
        incoming.insert("connection", HeaderValue::from_static("keep-alive"));
        let headers = forward_headers(&incoming, false);
        assert!(headers.get(INTERNAL_AUTH_HEADER).is_none());
        assert!(headers.get("connection").is_none());
        assert_eq!(headers.get("authorization").unwrap(), "Bearer x");
    }
}
