//! uvicorn's access log and its 500 for a cancelled request.
//!
//! uvicorn logs one `uvicorn.access` record per response, when the status
//! line goes out: `client - "METHOD path HTTP/version" status`, the client
//! as `host:port` (an IPv6 host unbracketed) and the path re-quoted from
//! its percent-decoded form, with the raw query string after `?`.

use std::fmt::Write as _;
use std::net::SocketAddr;

use axum::Router;
use axum::body::Body;
use axum::extract::{ConnectInfo, Request, State};
use axum::http::{HeaderValue, StatusCode, Uri, Version, header};
use axum::middleware::{Next, from_fn_with_state};
use axum::response::Response;
use gateway_core::pylog::{INFO, Logger};
use tokio::sync::watch;

use crate::serve::Client;

#[derive(Clone)]
struct AccessState {
    logger: Logger,
    cancel: watch::Receiver<bool>,
}

/// Wrap `app` so every response is logged, and requests still waiting for
/// a response when `cancel` is raised get uvicorn's 500.
pub fn with_access_log(app: Router, logger: Logger, cancel: watch::Receiver<bool>) -> Router {
    app.layer(from_fn_with_state(AccessState { logger, cancel }, access))
}

async fn access(State(state): State<AccessState>, request: Request, next: Next) -> Response {
    let client = request
        .extensions()
        .get::<ConnectInfo<Client>>()
        .map(|info| info.0.0);
    let method = request.method().as_str().to_owned();
    let path = access_path(request.uri());
    let version = http_version(request.version());
    let mut cancel = state.cancel.clone();
    let response = tokio::select! {
        response = next.run(request) => response,
        () = async {
            if cancel.wait_for(|set| *set).await.is_err() {
                std::future::pending::<()>().await;
            }
        } => internal_server_error(),
    };
    if state.logger.enabled(INFO) {
        state.logger.access(&access_message(
            client,
            &method,
            &path,
            version,
            response.status().as_u16(),
        ));
    }
    response
}

/// uvicorn's `send_500_response`.
fn internal_server_error() -> Response {
    let mut response = Response::new(Body::from("Internal Server Error"));
    *response.status_mut() = StatusCode::INTERNAL_SERVER_ERROR;
    let headers = response.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/plain; charset=utf-8"),
    );
    headers.insert(header::CONTENT_LENGTH, HeaderValue::from_static("21"));
    headers.insert(header::CONNECTION, HeaderValue::from_static("close"));
    response
}

const fn http_version(version: Version) -> &'static str {
    match version {
        Version::HTTP_09 => "0.9",
        Version::HTTP_10 => "1.0",
        Version::HTTP_2 => "2",
        Version::HTTP_3 => "3",
        _ => "1.1",
    }
}

/// The access line's message.
#[must_use]
pub fn access_message(
    client: Option<SocketAddr>,
    method: &str,
    path: &str,
    version: &str,
    status: u16,
) -> String {
    let client = client.map_or_else(String::new, |addr| format!("{}:{}", addr.ip(), addr.port()));
    format!("{client} - \"{method} {path} HTTP/{version}\" {status}")
}

/// `get_path_with_query_string`: `quote(unquote(path))`, then `?query`
/// when the query is not empty.
#[must_use]
pub fn access_path(uri: &Uri) -> String {
    let mut out = quote(&unquote(uri.path()));
    if let Some(query) = uri.query().filter(|q| !q.is_empty()) {
        out.push('?');
        out.push_str(query);
    }
    out
}

/// `urllib.parse.unquote`: `%XX` runs decoded as UTF-8, invalid bytes
/// replaced.
fn unquote(path: &str) -> String {
    if !path.contains('%') {
        return path.to_owned();
    }
    let bytes = path.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'%'
            && let Some(byte) = bytes
                .get(index + 1..index + 3)
                .and_then(|hex| std::str::from_utf8(hex).ok())
                .and_then(|hex| u8::from_str_radix(hex, 16).ok())
        {
            out.push(byte);
            index += 3;
        } else {
            out.push(bytes[index]);
            index += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `urllib.parse.quote(text)`: UTF-8, everything but letters, digits,
/// `_.-~` and `/` as `%XX`.
fn quote(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        if byte.is_ascii_alphanumeric() || b"_.-~/".contains(&byte) {
            out.push(char::from(byte));
        } else {
            let _ = write!(out, "%{byte:02X}");
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn path(target: &str) -> String {
        access_path(&target.parse().unwrap())
    }

    #[test]
    fn paths_are_requoted_like_uvicorn() {
        assert_eq!(path("/api/v1/ping"), "/api/v1/ping");
        assert_eq!(path("/a%20b?x=%20&y"), "/a%20b?x=%20&y");
        assert_eq!(path("/a%2fb"), "/a/b");
        assert_eq!(path("/%7euser/%e2%82%ac"), "/~user/%E2%82%AC");
        assert_eq!(path("/bad%ff%zz"), "/bad%EF%BF%BD%25zz");
        assert_eq!(path("/p?"), "/p");
        assert_eq!(path("/x:y@z!"), "/x%3Ay%40z%21");
    }

    #[test]
    fn the_client_is_host_colon_port() {
        let v6: SocketAddr = "[::1]:5000".parse().unwrap();
        assert_eq!(
            access_message(Some(v6), "GET", "/", "1.1", 200),
            "::1:5000 - \"GET / HTTP/1.1\" 200"
        );
        assert_eq!(
            access_message(None, "HEAD", "/", "1.0", 405),
            " - \"HEAD / HTTP/1.0\" 405"
        );
    }
}
