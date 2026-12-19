//! The HSTS and CORS layer over a router, checked against the behavior
//! `create_app` gives Python: HSTS only on HTTPS requests and never twice,
//! HSTS also on a CORS preflight (it sits outside CORS), and the CORS
//! decision applied to the route's own response.

use axum::{
    Router,
    body::Body,
    http::{Request, StatusCode},
    response::Response,
    routing::get,
};
use gateway_http::layer::with_gateway_middleware;
use gateway_http::middleware::GatewayMiddleware;
use tower::ServiceExt;

fn app(env: &'static [(&'static str, &'static str)]) -> Router {
    let lookup = |name: &str| {
        env.iter()
            .find(|(k, _)| *k == name)
            .map(|(_, v)| (*v).to_owned())
    };
    let settings = GatewayMiddleware::from_env(&lookup).unwrap();
    let router = Router::new().route("/ok", get(|| async { "ok" })).route(
        "/own-hsts",
        get(|| async {
            Response::builder()
                .header("strict-transport-security", "max-age=1")
                .header("vary", "Accept")
                .body(Body::from("x"))
                .unwrap()
        }),
    );
    with_gateway_middleware(router, settings)
}

async fn send(app: Router, req: Request<Body>) -> (StatusCode, axum::http::HeaderMap) {
    let resp = app.oneshot(req).await.unwrap();
    (resp.status(), resp.headers().clone())
}

#[tokio::test]
async fn hsts_is_added_only_to_https_requests() {
    let plain = Request::get("/ok").body(Body::empty()).unwrap();
    let (_, headers) = send(app(&[]), plain).await;
    assert!(headers.get("strict-transport-security").is_none());

    let forwarded = Request::get("/ok")
        .header("x-forwarded-proto", "HTTPS, http")
        .body(Body::empty())
        .unwrap();
    let (_, headers) = send(app(&[]), forwarded).await;
    assert_eq!(headers["strict-transport-security"], "max-age=31536000");

    let behind_http = Request::get("/ok")
        .header("x-forwarded-proto", "http, https")
        .body(Body::empty())
        .unwrap();
    let (_, headers) = send(app(&[]), behind_http).await;
    assert!(headers.get("strict-transport-security").is_none());
}

#[tokio::test]
async fn hsts_respects_the_switch_and_an_existing_header() {
    let req = || {
        Request::get("/own-hsts")
            .header("x-forwarded-proto", "https")
            .body(Body::empty())
            .unwrap()
    };
    let (_, headers) = send(app(&[]), req()).await;
    assert_eq!(headers["strict-transport-security"], "max-age=1");
    let off = Request::get("/ok")
        .header("x-forwarded-proto", "https")
        .body(Body::empty())
        .unwrap();
    let (_, headers) = send(app(&[("HSTS_ENABLED", "false")]), off).await;
    assert!(headers.get("strict-transport-security").is_none());
    let long = Request::get("/ok")
        .header("x-forwarded-proto", "https")
        .body(Body::empty())
        .unwrap();
    let (_, headers) = send(
        app(&[
            ("HSTS_MAX_AGE", "31536000"),
            ("HSTS_INCLUDE_SUBDOMAINS", "true"),
            ("HSTS_PRELOAD", "true"),
        ]),
        long,
    )
    .await;
    assert_eq!(
        headers["strict-transport-security"],
        "max-age=31536000; includeSubDomains; preload"
    );
}

#[tokio::test]
async fn a_preflight_is_answered_by_cors_and_still_gets_hsts() {
    let req = Request::options("/ok")
        .header("origin", "http://localhost:5173")
        .header("access-control-request-method", "POST")
        .header("x-forwarded-proto", "https")
        .body(Body::empty())
        .unwrap();
    let (status, headers) = send(app(&[]), req).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers["access-control-allow-origin"],
        "http://localhost:5173"
    );
    assert_eq!(headers["access-control-max-age"], "600");
    assert!(headers.get("strict-transport-security").is_some());

    let refused = Request::options("/ok")
        .header("origin", "https://elsewhere.example.com")
        .header("access-control-request-method", "POST")
        .body(Body::empty())
        .unwrap();
    let (status, _) = send(app(&[]), refused).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn a_simple_request_gets_cors_headers_and_a_vary_origin() {
    let req = Request::get("/own-hsts")
        .header("origin", "http://127.0.0.1:5173")
        .body(Body::empty())
        .unwrap();
    let (_, headers) = send(app(&[]), req).await;
    assert_eq!(
        headers["access-control-allow-origin"],
        "http://127.0.0.1:5173"
    );
    assert_eq!(headers["access-control-allow-credentials"], "true");
    assert_eq!(headers["vary"], "Accept, Origin");

    let anonymous = Request::get("/ok").body(Body::empty()).unwrap();
    let (_, headers) = send(app(&[]), anonymous).await;
    assert_eq!(headers["vary"], "Origin");
    assert!(headers.get("access-control-allow-origin").is_none());
}
