//! HTTP ingress for the Preloop Rust gateway.
//!
//! T2.1 ships the skeleton: a router with `/health` and an echo route (plus the
//! liveness probe `/api/v1/ping`, the first recorded route), enough
//! to prove the crate graph, the container and the CI lane. The three
//! provider prefixes (`/openai/v1`, `/anthropic/v1`, `/gemini/v1beta`) are
//! added by T2.3 and the provider tasks; until then they are not mounted, so
//! nothing here can be mistaken for a served route.

pub mod access;
pub mod cors;
pub mod headers;
pub mod layer;
pub mod middleware;
pub mod ping;
pub mod serve;

use axum::{
    Router,
    routing::{get, post},
};
use gateway_core::build_info;

/// Router for the gateway process, on the wall clock.
pub fn router() -> Router {
    router_with_clock(ping::system_clock())
}

/// The router with an injected clock, for tests that fix the time.
pub fn router_with_clock(clock: ping::Clock) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/echo", post(echo))
        .merge(ping::routes(clock))
}

async fn health() -> String {
    // Placeholder body: the real `/health` fields (gf.deploy.health.gateway)
    // are matched in T2.3/T4.8.
    format!("ok {}", build_info())
}

async fn echo(body: String) -> String {
    body
}

#[cfg(test)]
mod tests {
    use super::router;
    use axum::{
        body::Body,
        http::{Request, StatusCode},
    };
    use http_body_util::BodyExt;
    use tower::ServiceExt;

    async fn call(req: Request<Body>) -> (StatusCode, String) {
        let resp = router().oneshot(req).await.unwrap();
        let status = resp.status();
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        (status, String::from_utf8(bytes.to_vec()).unwrap())
    }

    #[tokio::test]
    async fn health_reports_build_info() {
        let (status, body) = call(Request::get("/health").body(Body::empty()).unwrap()).await;
        assert_eq!(status, StatusCode::OK);
        assert!(body.starts_with("ok preloop-gateway "));
    }

    #[tokio::test]
    async fn ping_reads_the_injected_clock() {
        use std::time::{Duration, UNIX_EPOCH};
        let clock = std::sync::Arc::new(|| UNIX_EPOCH + Duration::new(86_400, 250_000_000));
        let resp = super::router_with_clock(clock)
            .oneshot(Request::get("/api/v1/ping").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(resp.headers()["content-type"], "application/json");
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(
            String::from_utf8(bytes.to_vec()).unwrap(),
            r#"{"status":"pong","timestamp":"1970-01-02T00:00:00.250000+00:00"}"#
        );
    }

    #[tokio::test]
    async fn echo_returns_body() {
        let (status, body) = call(Request::post("/echo").body(Body::from("hi")).unwrap()).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, "hi");
    }

    #[tokio::test]
    async fn provider_prefixes_are_not_mounted_yet() {
        let (status, _) = call(
            Request::get("/openai/v1/models")
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND);
    }
}
