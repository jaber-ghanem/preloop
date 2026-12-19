//! The HSTS and CORS middleware as one axum layer.
//!
//! Python stacks `HSTSMiddleware` outside `CORSMiddleware`, so a preflight the
//! CORS policy answers still gets the HSTS header on an HTTPS request. The
//! decision logic is in [`crate::cors`] and [`gateway_core::config::HstsSettings`];
//! this is only the wiring.

use std::sync::Arc;

use axum::{
    Router,
    body::Body,
    extract::{Request, State},
    http::{HeaderName, HeaderValue, StatusCode, header},
    middleware::{self, Next},
    response::Response,
};

use crate::cors::CorsDecision;
use crate::middleware::GatewayMiddleware;

const HSTS_HEADER: HeaderName = HeaderName::from_static("strict-transport-security");

/// Wrap `router` in the gateway role's HSTS and CORS middleware.
pub fn with_gateway_middleware(router: Router, settings: GatewayMiddleware) -> Router {
    router.layer(middleware::from_fn_with_state(
        Arc::new(settings),
        apply_gateway_middleware,
    ))
}

/// `_arrived_over_https`: the scheme, else the first `X-Forwarded-Proto` value.
fn arrived_over_https(req: &Request) -> bool {
    if req.uri().scheme_str() == Some("https") {
        return true;
    }
    req.headers()
        .get("x-forwarded-proto")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| {
            v.split(',')
                .next()
                .unwrap_or("")
                .trim()
                .eq_ignore_ascii_case("https")
        })
}

fn set_header(response: &mut Response, name: &str, value: &str) {
    if let (Ok(name), Ok(value)) = (
        HeaderName::from_bytes(name.as_bytes()),
        HeaderValue::from_str(value),
    ) {
        response.headers_mut().insert(name, value);
    }
}

async fn apply_gateway_middleware(
    State(settings): State<Arc<GatewayMiddleware>>,
    req: Request,
    next: Next,
) -> Response {
    let https = arrived_over_https(&req);
    let decision = settings.cors.decide(req.method().as_str(), &|name| {
        req.headers()
            .get(name)
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned)
    });
    let mut response = match decision {
        CorsDecision::Preflight {
            status,
            headers,
            body,
        } => {
            let mut response = Response::new(Body::from(body));
            *response.status_mut() =
                StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_REQUEST);
            for (name, value) in &headers {
                set_header(&mut response, name, value);
            }
            response
        }
        CorsDecision::Simple { set } => {
            let mut response = next.run(req).await;
            for (name, value) in &set {
                set_header(&mut response, name, value);
            }
            let vary = match response
                .headers()
                .get(header::VARY)
                .and_then(|v| v.to_str().ok())
            {
                Some(existing) => format!("{existing}, Origin"),
                None => "Origin".to_owned(),
            };
            set_header(&mut response, "vary", &vary);
            response
        }
    };
    if settings.hsts.enabled && https && !response.headers().contains_key(&HSTS_HEADER) {
        set_header(
            &mut response,
            "strict-transport-security",
            &settings.hsts.header_value(),
        );
    }
    response
}
