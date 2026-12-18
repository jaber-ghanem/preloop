//! HTTP ingress for the Preloop Rust gateway.
//!
//! T2.1 ships the skeleton: a router with `/health` and an echo route, enough
//! to prove the crate graph, the container and the CI lane. The three
//! provider prefixes (`/openai/v1`, `/anthropic/v1`, `/gemini/v1beta`) are
//! added by T2.3 and the provider tasks; until then they are not mounted, so
//! nothing here can be mistaken for a served route.

pub mod cors;
pub mod headers;
pub mod middleware;

use axum::{
    Router,
    routing::{get, post},
};
use gateway_core::build_info;

/// Router for the gateway process.
pub fn router() -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/echo", post(echo))
}

async fn health() -> String {
    // Placeholder body: the real `/health` fields (gf.deploy.health.gateway)
    // are matched in T2.3/T4.8.
    format!("ok {}", build_info())
}

async fn echo(body: String) -> String {
    body
}

/// Serve `router()` on `addr` until SIGTERM/ctrl-c, draining in-flight requests.
///
/// # Errors
/// Returns the I/O error if the listener cannot bind or serving fails.
pub async fn serve(addr: std::net::SocketAddr) -> std::io::Result<()> {
    let listener = tokio::net::TcpListener::bind(addr).await?;
    axum::serve(listener, router())
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await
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
