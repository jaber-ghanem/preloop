//! The gateway application as Python's ASGI stack runs it for one request,
//! from the outside in:
//!
//! 1. `ServerVersionMiddleware` sets `Preloop-Server-Version` on every reply
//!    whose decoded path is `/api/v1` or under it;
//! 2. `HSTSMiddleware` appends the policy when the request arrived over
//!    HTTPS (the scheme, else the first `X-Forwarded-Proto` header);
//! 3. `RestrictedCiAuthMiddleware` (not here yet: it reads the database);
//! 4. `CORSMiddleware` answers preflights and decorates other replies;
//! 5. `CliCheckinReleaseMiddleware` (not here: it only rewrites a 200 from
//!    `POST /api/v1/cli/version-check`, which is not routed yet);
//! 6. Starlette's router (see [`crate::starlette`]).
//!
//! Each middleware writes its headers after the ones inside it, so the
//! reply's header order is the same as Python's.

use std::sync::Arc;

use axum::Router;
use axum::body::Body;
use axum::extract::Request;
use axum::http::{HeaderName, HeaderValue, StatusCode, Uri};
use axum::response::Response;
use tower::ServiceExt as _;

use crate::backend::{self, Backend};
use crate::cors::CorsDecision;
use crate::middleware::GatewayMiddleware;
use crate::native::{self, Native};
use crate::scope::Scope;
use crate::starlette::{self, Resolved, Route};

/// The routes and the middleware settings of the gateway role.
#[derive(Clone)]
pub struct Gateway {
    router: Router,
    routes: Arc<Vec<Route>>,
    middleware: Arc<GatewayMiddleware>,
    backend: Option<Arc<Backend>>,
    native: Option<Arc<Native>>,
}

/// A header value from latin-1 text, as Starlette encodes it.
fn latin1_value(text: &str) -> Option<HeaderValue> {
    let bytes: Option<Vec<u8>> = text
        .chars()
        .map(|c| u8::try_from(u32::from(c)).ok())
        .collect();
    HeaderValue::from_bytes(&bytes?).ok()
}

/// `MutableHeaders.__setitem__`: replace the first header of that name in
/// place (dropping any others), else append.
fn set(response: &mut Response, name: &str, value: &str) {
    if let (Ok(name), Some(value)) = (
        HeaderName::from_bytes(name.to_ascii_lowercase().as_bytes()),
        latin1_value(value),
    ) {
        response.headers_mut().insert(name, value);
    }
}

impl Gateway {
    /// The gateway with `handlers` serving `table` and the given settings.
    #[must_use]
    pub fn new(handlers: Router, table: Vec<Route>, middleware: GatewayMiddleware) -> Self {
        Self {
            router: handlers,
            routes: Arc::new(table),
            middleware: Arc::new(middleware),
            backend: None,
            native: None,
        }
    }

    /// Answer the requests [`Native`] serves here instead of forwarding them.
    #[must_use]
    pub fn with_native(mut self, native: Option<Native>) -> Self {
        self.native = native.map(Arc::new);
        self
    }

    /// Forward what this process does not serve to the Python gateway.
    #[must_use]
    pub fn with_backend(mut self, backend: Option<Arc<Backend>>) -> Self {
        self.backend = backend;
        self
    }

    /// Whether this process answers a request itself: a route it serves,
    /// or anything at all when there is no backend. The Python gateway
    /// answers the rest, middleware included.
    fn serves_locally(&self, scope: &Scope) -> bool {
        self.backend.is_none()
            || !backend::is_forwarded(&scope.path)
            || matches!(
                starlette::resolve(&self.routes, &scope.method, &scope.path),
                Resolved::Route(_) | Resolved::MethodNotAllowed(_)
            )
    }

    /// Answer one request the way the Python stack does.
    pub async fn call(&self, scope: &Scope, request: Request) -> Response {
        if let Some(backend) = &self.backend
            && !self.serves_locally(scope)
        {
            if let Some(native) = &self.native
                && let Some(answer) = native.serve(scope).await
            {
                return self.decorate(scope, async { answer }).await;
            }
            return native::served_by_python(backend.forward(scope, request).await);
        }
        let router = self.router.clone();
        let table = Arc::clone(&self.routes);
        self.decorate(scope, async move {
            route(&router, &table, scope, request).await
        })
        .await
    }

    /// The middleware Python wraps around its router: CORS, HSTS and the
    /// server version, around `inner`.
    async fn decorate(&self, scope: &Scope, inner: impl Future<Output = Response>) -> Response {
        let mut response = self.cors(scope, inner).await;
        let hsts = &self.middleware.hsts;
        if hsts.enabled
            && arrived_over_https(scope)
            && !response.headers().contains_key("strict-transport-security")
        {
            let value = hsts.header_value();
            if let Ok(value) = HeaderValue::from_str(&value) {
                response
                    .headers_mut()
                    .append(HeaderName::from_static("strict-transport-security"), value);
            }
        }
        if scope.path == "/api/v1" || scope.path.starts_with("/api/v1/") {
            set(
                &mut response,
                "preloop-server-version",
                gateway_core::release_version(),
            );
        }
        response
    }

    async fn cors(&self, scope: &Scope, inner: impl Future<Output = Response>) -> Response {
        let header = |name: &str| scope.header(name).map(str::to_owned);
        match self.middleware.cors.decide(&scope.method, &header) {
            CorsDecision::Preflight {
                status,
                headers,
                body,
            } => {
                let mut response = Response::new(Body::from(body.clone()));
                *response.status_mut() =
                    StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_REQUEST);
                for (name, value) in &headers {
                    set(&mut response, name, value);
                }
                set(&mut response, "content-length", &body.len().to_string());
                set(&mut response, "content-type", "text/plain; charset=utf-8");
                response
            }
            CorsDecision::Simple {
                set: headers,
                origin,
            } => {
                let mut response = inner.await;
                for (name, value) in &headers {
                    set(&mut response, name, value);
                }
                if let Some(origin) = origin {
                    set(&mut response, "access-control-allow-origin", &origin);
                    let vary = match response.headers().get("vary") {
                        Some(existing) => {
                            format!("{}, Origin", crate::scope::latin1(existing.as_bytes()))
                        }
                        None => "Origin".to_owned(),
                    };
                    set(&mut response, "vary", &vary);
                }
                response
            }
        }
    }
}

/// Starlette's router: the handler for the route, or its error answer.
async fn route(router: &Router, table: &[Route], scope: &Scope, mut request: Request) -> Response {
    match starlette::resolve(table, &scope.method, &scope.path) {
        Resolved::Route(route) => {
            // The handler sees the route's own path, however it was spelled.
            let target = if scope.query.is_empty() {
                route.path.to_owned()
            } else {
                format!("{}?{}", route.path, scope.query)
            };
            if let Ok(uri) = target.parse::<Uri>() {
                *request.uri_mut() = uri;
            }
            match router.clone().oneshot(request).await {
                Ok(response) => response,
                Err(never) => match never {},
            }
        }
        Resolved::MethodNotAllowed(route) => starlette::method_not_allowed(route),
        Resolved::Redirect(path) => starlette::redirect(scope, &path),
        Resolved::NotFound => starlette::not_found(),
    }
}

/// `_arrived_over_https`: the scheme, else the first `X-Forwarded-Proto`
/// header's first value, stripped of ASCII whitespace, in any case.
fn arrived_over_https(scope: &Scope) -> bool {
    if scope.scheme == "https" {
        return true;
    }
    scope.header("x-forwarded-proto").is_some_and(|value| {
        value
            .split(',')
            .next()
            .unwrap_or("")
            .trim_matches([' ', '\t', '\n', '\r', '\x0b', '\x0c'])
            .eq_ignore_ascii_case("https")
    })
}
