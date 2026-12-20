//! Requests the Rust gateway answers itself instead of forwarding them.
//!
//! `PRELOOP_GATEWAY_NATIVE_ROUTES` names the route groups Rust serves; it is
//! empty by default, so every request goes to Python as before. The one
//! group so far is `models`: the model listings
//! (`GET /openai/v1/models`, `/anthropic/v1/models`, `/gemini/v1beta/models`
//! and `/gemini/v1beta/models/{name}`).
//!
//! Rust answers only when every part of the request is ported: a plain API
//! key ([`gateway_store::keys`]) presented the way Python reads it on that
//! protocol, and nothing that brings in behaviour Rust lacks (a Codex
//! `client_version`, an execution marker, a Claude seat, OTLP export of the
//! listing). Everything else, rejections included, goes to Python, so a
//! client sees the same answer whichever process gives it.
//!
//! Enterprise plugins can add models to an account or narrow what a key may
//! use. Do not turn `models` on where such plugins are installed.

use axum::http::StatusCode;
use axum::response::Response;
use gateway_core::config::Env;
use gateway_store::{Principal, Store, StoreConfig, models};
use serde_json::Value;

use crate::scope::{Scope, unquote};
use crate::starlette;

/// The variable that lists the route groups Rust serves.
pub const NATIVE_ROUTES_ENV: &str = "PRELOOP_GATEWAY_NATIVE_ROUTES";

/// The route groups that can be named.
pub const GROUPS: [&str; 1] = ["models"];

/// The header a test build sets on every answer: `rust` when this process
/// answered, `python` when Python did.
#[cfg(feature = "test-routes")]
pub const SERVED_BY: &str = "x-preloop-test-served-by";

/// The anthropic header that carries a Claude organization connection.
const SEAT_CONNECTION_HEADER: &str = "x-preloop-claude-org";
/// The prefix of a Claude seat's subscription token.
const SEAT_TOKEN_PREFIX: &str = "sk-ant-oat";
/// The host-execution marker header (`OpenAI` and Anthropic).
const EXECUTION_MARKER_HEADER: &str = "x-preloop-execution";

/// The listing routes.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Listing {
    OpenAi,
    Anthropic,
    GeminiList,
    GeminiGet(String),
}

impl Listing {
    fn of(path: &str) -> Option<Self> {
        match path {
            "/openai/v1/models" => Some(Self::OpenAi),
            "/anthropic/v1/models" => Some(Self::Anthropic),
            "/gemini/v1beta/models" => Some(Self::GeminiList),
            _ => path
                .strip_prefix("/gemini/v1beta/models/")
                .filter(|name| !name.is_empty())
                .map(|name| Self::GeminiGet(name.to_owned())),
        }
    }
}

/// Why the native routes could not be configured.
#[derive(Debug)]
pub struct NativeError(pub String);

/// The route groups the environment turns on, read at startup.
#[derive(Debug, Clone)]
pub struct NativeConfig {
    store: StoreConfig,
    models: bool,
}

impl NativeConfig {
    /// The native routes the environment asks for; `None` when it asks for
    /// none.
    ///
    /// # Errors
    /// When a group is unknown or the database URL cannot be read.
    pub fn from_env(env: &Env) -> Result<Option<Self>, NativeError> {
        let raw = env.get(NATIVE_ROUTES_ENV).unwrap_or_default();
        let groups: Vec<&str> = raw
            .split(',')
            .map(str::trim)
            .filter(|g| !g.is_empty())
            .collect();
        if groups.is_empty() {
            return Ok(None);
        }
        if let Some(unknown) = groups.iter().find(|g| !GROUPS.contains(g)) {
            return Err(NativeError(format!(
                "{NATIVE_ROUTES_ENV}: unknown route group {unknown:?} (known: {})",
                GROUPS.join(", ")
            )));
        }
        let store = StoreConfig::from_env(env).map_err(|e| NativeError(e.0))?;
        Ok(Some(Self {
            store,
            // The OpenAI listing exports a span when OTLP is on; Rust does
            // not export yet.
            models: groups.contains(&"models") && !otlp_export(env),
        }))
    }

    /// Open the database pool; call it inside the Tokio runtime.
    #[must_use]
    pub fn open(&self) -> Native {
        Native {
            store: self.store.open(),
            models: self.models,
        }
    }
}

/// The route groups Rust serves and the database it reads.
#[derive(Debug, Clone)]
pub struct Native {
    store: Store,
    models: bool,
}

/// Python's reading of a truthy setting (`"true"`, `"1"`, `"t"`, `"yes"`).
fn truthy(value: Option<String>) -> bool {
    value.is_some_and(|v| matches!(v.to_lowercase().as_str(), "true" | "1" | "t" | "yes"))
}

/// Whether Python exports a span for each `OpenAI` listing (`emit_list_models`).
fn otlp_export(env: &Env) -> bool {
    let endpoint = env
        .get("OTLP_ENDPOINT")
        .filter(|v| !v.is_empty())
        .or_else(|| env.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
        .unwrap_or_default();
    truthy(env.get("OTLP_ENABLED")) && !endpoint.trim().is_empty()
}

/// `parse_qsl`: the decoded `(name, value)` pairs of a query string.
fn query_pairs(query: &str) -> Vec<(String, String)> {
    query
        .split('&')
        .filter(|part| !part.is_empty())
        .map(|part| {
            let (name, value) = part.split_once('=').unwrap_or((part, ""));
            (
                unquote(&name.replace('+', " ")),
                unquote(&value.replace('+', " ")),
            )
        })
        .collect()
}

/// A token Rust can look up: printable ASCII, as API keys are.
fn usable(token: &str) -> Option<String> {
    (!token.is_empty() && token.bytes().all(|b| (0x21..0x7f).contains(&b)))
        .then(|| token.to_owned())
}

impl Native {
    /// Native routes over an open store, every group on.
    #[must_use]
    pub fn with_store(store: Store) -> Self {
        Self {
            store,
            models: true,
        }
    }

    /// The token, when the request is one Rust serves on this route.
    fn token(listing: &Listing, scope: &Scope) -> Option<String> {
        let bearer = |value: &str| {
            value
                .get(..7)
                .filter(|p| p.eq_ignore_ascii_case("bearer "))
                .map(|_| value[7..].to_owned())
        };
        match listing {
            Listing::OpenAi => {
                let pairs = query_pairs(&scope.query);
                if pairs.iter().any(|(name, _)| name == "client_version")
                    || scope.header(EXECUTION_MARKER_HEADER).is_some()
                {
                    return None;
                }
                usable(&bearer(scope.header("authorization")?)?)
            }
            Listing::Anthropic => {
                if scope.header("anthropic-version").is_none_or(str::is_empty)
                    || scope.header(EXECUTION_MARKER_HEADER).is_some()
                    || scope.header(SEAT_CONNECTION_HEADER).is_some()
                {
                    return None;
                }
                let token = match scope.header("x-api-key").filter(|v| !v.is_empty()) {
                    Some(key) => key.to_owned(),
                    None => bearer(scope.header("authorization")?)?,
                };
                if token.starts_with(SEAT_TOKEN_PREFIX) {
                    return None;
                }
                usable(&token)
            }
            Listing::GeminiList | Listing::GeminiGet(_) => {
                let pairs = query_pairs(&scope.query);
                let keys: Vec<&String> = pairs
                    .iter()
                    .filter(|(name, _)| name == "key")
                    .map(|(_, value)| value)
                    .collect();
                if keys.len() > 1 {
                    return None;
                }
                let token = scope
                    .header("x-goog-api-key")
                    .filter(|v| !v.is_empty())
                    .map(str::to_owned)
                    .or_else(|| keys.first().filter(|v| !v.is_empty()).map(|v| (*v).clone()))
                    .or_else(|| {
                        scope
                            .header("api-key")
                            .filter(|v| !v.is_empty())
                            .map(str::to_owned)
                    })
                    .or_else(|| {
                        let auth = scope.header("authorization").filter(|v| !v.is_empty())?;
                        Some(bearer(auth).unwrap_or_else(|| auth.to_owned()))
                    })?;
                usable(&token)
            }
        }
    }

    /// Answer the request, or `None` to send it to Python.
    pub async fn serve(&self, scope: &Scope) -> Option<Response> {
        if !self.models || scope.method != "GET" {
            return None;
        }
        let listing = Listing::of(&scope.path)?;
        let token = Self::token(&listing, scope)?;
        let principal = gateway_store::authenticate(&self.store, &token)
            .await
            .ok()
            .flatten()?;
        let body = self.listing(&listing, &principal).await?;
        let text = serde_json::to_string(&body).ok()?;
        Some(served_by_rust(starlette::response(
            StatusCode::OK,
            &[],
            &text,
            Some("application/json"),
        )))
    }

    async fn listing(&self, listing: &Listing, principal: &Principal) -> Option<Value> {
        // The Gemini lookup applies no allowlist (`_resolve_gemini_model_alias`).
        let governed = !matches!(listing, Listing::GeminiGet(_));
        let inventory = gateway_store::listable_models(&self.store, principal, governed)
            .await
            .ok()?;
        Some(match listing {
            Listing::OpenAi => models::openai_list(&inventory),
            Listing::Anthropic => models::anthropic_list(&inventory),
            Listing::GeminiList => models::gemini_list(&inventory),
            Listing::GeminiGet(name) => {
                models::gemini_model(&models::gemini_lookup(&inventory, name)?)
            }
        })
    }
}

/// Mark an answer as this process's, in test builds.
#[must_use]
pub fn served_by_rust(response: Response) -> Response {
    mark(response, "rust")
}

/// Mark an answer as Python's, in test builds.
#[must_use]
pub fn served_by_python(response: Response) -> Response {
    mark(response, "python")
}

#[cfg(feature = "test-routes")]
fn mark(mut response: Response, by: &'static str) -> Response {
    response.headers_mut().insert(
        axum::http::HeaderName::from_static(SERVED_BY),
        axum::http::HeaderValue::from_static(by),
    );
    response
}

#[cfg(not(feature = "test-routes"))]
fn mark(response: Response, _by: &'static str) -> Response {
    response
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::SocketAddr;

    use axum::http::{HeaderMap, HeaderValue, Uri, Version};

    use crate::proxy::TrustedHosts;

    fn scope(target: &str, headers: &[(&'static str, &str)]) -> Scope {
        let mut map = HeaderMap::new();
        for (name, value) in headers {
            map.append(
                *name,
                HeaderValue::from_str(value).unwrap_or_else(|_| unreachable!()),
            );
        }
        let addr: SocketAddr = "127.0.0.1:1".parse().unwrap_or_else(|_| unreachable!());
        Scope::new(
            "GET",
            &target.parse::<Uri>().unwrap_or_else(|_| unreachable!()),
            Version::HTTP_11,
            &map,
            addr,
            addr,
            &TrustedHosts::parse("127.0.0.1"),
        )
    }

    fn token(target: &str, headers: &[(&'static str, &str)]) -> Option<String> {
        let s = scope(target, headers);
        Native::token(&Listing::of(&s.path)?, &s)
    }

    #[test]
    fn the_routes() {
        assert_eq!(Listing::of("/openai/v1/models"), Some(Listing::OpenAi));
        assert_eq!(
            Listing::of("/gemini/v1beta/models/openai/x"),
            Some(Listing::GeminiGet("openai/x".into()))
        );
        assert_eq!(Listing::of("/gemini/v1beta/models/"), None);
        assert_eq!(Listing::of("/openai/v1/models/"), None);
    }

    #[test]
    fn openai_reads_a_bearer_and_defers_on_codex_or_a_marker() {
        let auth = [("authorization", "BEARER key1")];
        assert_eq!(token("/openai/v1/models", &auth).as_deref(), Some("key1"));
        assert_eq!(token("/openai/v1/models?client_version=1.2.3", &auth), None);
        assert_eq!(token("/openai/v1/models?%63lient_version=1", &auth), None);
        assert_eq!(
            token(
                "/openai/v1/models",
                &[("authorization", "Bearer k"), ("x-preloop-execution", "m")]
            ),
            None
        );
        assert_eq!(
            token("/openai/v1/models", &[("authorization", "Basic k")]),
            None
        );
        assert_eq!(token("/openai/v1/models", &[]), None);
    }

    #[test]
    fn anthropic_prefers_x_api_key_and_defers_on_seats() {
        let v = ("anthropic-version", "2023-06-01");
        assert_eq!(
            token(
                "/anthropic/v1/models",
                &[v, ("x-api-key", "k1"), ("authorization", "Bearer k2")]
            )
            .as_deref(),
            Some("k1")
        );
        assert_eq!(
            token("/anthropic/v1/models", &[v, ("authorization", "Bearer k2")]).as_deref(),
            Some("k2")
        );
        assert_eq!(token("/anthropic/v1/models", &[("x-api-key", "k1")]), None);
        assert_eq!(
            token(
                "/anthropic/v1/models",
                &[v, ("authorization", "Bearer sk-ant-oat-x")]
            ),
            None
        );
        assert_eq!(
            token(
                "/anthropic/v1/models",
                &[v, ("x-api-key", "k"), ("x-preloop-claude-org", "c")]
            ),
            None
        );
    }

    #[test]
    fn gemini_reads_its_four_places_in_order() {
        let p = "/gemini/v1beta/models";
        assert_eq!(
            token(
                &format!("{p}?key=q"),
                &[("x-goog-api-key", "g"), ("api-key", "a")]
            )
            .as_deref(),
            Some("g")
        );
        assert_eq!(
            token(&format!("{p}?key=q"), &[("api-key", "a")]).as_deref(),
            Some("q")
        );
        assert_eq!(token(p, &[("api-key", "a")]).as_deref(), Some("a"));
        assert_eq!(
            token(p, &[("authorization", "Bearer b")]).as_deref(),
            Some("b")
        );
        assert_eq!(
            token(p, &[("authorization", "raw")]).as_deref(),
            Some("raw")
        );
        assert_eq!(token(&format!("{p}?key=a&key=b"), &[]), None);
        assert_eq!(token(&format!("{p}?key=a%20b"), &[]), None);
    }

    #[test]
    fn the_groups_are_read_from_the_environment() {
        assert!(matches!(
            NativeConfig::from_env(&Env::from_pairs([("X", "1")])),
            Ok(None)
        ));
        assert!(matches!(
            NativeConfig::from_env(&Env::from_pairs([(NATIVE_ROUTES_ENV, " ")])),
            Ok(None)
        ));
        assert!(NativeConfig::from_env(&Env::from_pairs([(NATIVE_ROUTES_ENV, "chat")])).is_err());
        let on = NativeConfig::from_env(&Env::from_pairs([(NATIVE_ROUTES_ENV, "models")]));
        assert!(matches!(on, Ok(Some(NativeConfig { models: true, .. }))));
        let otlp = NativeConfig::from_env(&Env::from_pairs([
            (NATIVE_ROUTES_ENV, "models"),
            ("OTLP_ENABLED", "true"),
            ("OTLP_ENDPOINT", "http://collector.example.com"),
        ]));
        assert!(matches!(otlp, Ok(Some(NativeConfig { models: false, .. }))));
    }
}
