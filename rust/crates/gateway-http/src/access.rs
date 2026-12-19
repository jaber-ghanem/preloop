//! One request through uvicorn's protocol layer: the checks llhttp makes,
//! the scope, the application, the access line, the 500 for a request
//! cancelled at shutdown, and uvicorn's default headers.
//!
//! uvicorn logs one `uvicorn.access` record per reply, when its status line
//! goes out: `client - "METHOD path HTTP/version" status`, the client as
//! `host:port` after the proxy headers (an IPv6 host unbracketed) and the
//! path re-quoted from its percent-decoded form, with the raw query string
//! after `?`. Invalid requests get no access line.

use std::net::SocketAddr;
use std::sync::Arc;

use axum::body::Body;
use axum::http::{HeaderValue, Request, StatusCode, Version, header};
use axum::response::Response;
use gateway_core::pylog::{INFO, Logger};
use tokio::sync::watch;

use crate::layer::Gateway;
use crate::proxy::TrustedHosts;
use crate::scope::Scope;
use crate::uvicorn::{self, Conn};

/// What every request on every connection shares.
#[derive(Clone)]
pub struct Service {
    gateway: Gateway,
    trusted: Arc<TrustedHosts>,
    logger: Logger,
    cancel: watch::Receiver<bool>,
}

impl Service {
    /// The service for `gateway`; requests still waiting for a reply when
    /// `cancel` is raised get uvicorn's 500.
    #[must_use]
    pub fn new(
        gateway: Gateway,
        trusted: TrustedHosts,
        logger: Logger,
        cancel: watch::Receiver<bool>,
    ) -> Self {
        Self {
            gateway,
            trusted: Arc::new(trusted),
            logger,
            cancel,
        }
    }

    /// Answer one request from `peer` that arrived on `server`.
    pub async fn handle<B>(
        &self,
        conn: &Arc<Conn>,
        peer: SocketAddr,
        server: SocketAddr,
        request: Request<B>,
    ) -> Response
    where
        B: http_body::Body<Data = bytes::Bytes> + Send + 'static,
        B::Error: Into<axum::BoxError>,
    {
        conn.started();
        if uvicorn::invalid(&request) {
            conn.warn_invalid();
            let mut response = uvicorn::invalid_reply();
            track(conn, &mut response);
            return response;
        }
        if request.method() == axum::http::Method::CONNECT {
            conn.warn_unsupported_upgrade();
        }
        let close = uvicorn::asked_to_close(request.headers());
        let http10 = request.version() == Version::HTTP_10;
        let scope = Scope::new(
            request.method().as_str(),
            request.uri(),
            request.version(),
            request.headers(),
            peer,
            server,
            &self.trusted,
        );
        let request = request.map(Body::new);
        let mut cancel = self.cancel.clone();
        let mut response = tokio::select! {
            response = self.gateway.call(&scope, request) => response,
            () = async {
                if cancel.wait_for(|set| *set).await.is_err() {
                    std::future::pending::<()>().await;
                }
            } => internal_server_error(),
        };
        if self.logger.enabled(INFO) {
            self.logger.access(&access_message(
                &scope.client,
                &scope.method,
                &scope.path_with_query(),
                scope.http_version,
                response.status().as_u16(),
            ));
        }
        uvicorn::finish(&mut response, close);
        if http10 {
            conn.answering_http10();
        }
        track(conn, &mut response);
        response
    }
}

fn track(conn: &Arc<Conn>, response: &mut Response) {
    let body = std::mem::take(response.body_mut());
    *response.body_mut() = conn.track(body);
}

/// uvicorn's `send_500_response`.
fn internal_server_error() -> Response {
    let mut response = Response::new(Body::from("Internal Server Error"));
    *response.status_mut() = StatusCode::INTERNAL_SERVER_ERROR;
    let headers = response.headers_mut();
    headers.append(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/plain; charset=utf-8"),
    );
    headers.append(header::CONTENT_LENGTH, HeaderValue::from_static("21"));
    headers.append(header::CONNECTION, HeaderValue::from_static("close"));
    response
}

/// The access line's message: `"%s:%d" % client`, then the request line
/// and status.
#[must_use]
pub fn access_message(
    client: &(String, String),
    method: &str,
    path: &str,
    version: &str,
    status: u16,
) -> String {
    format!(
        "{}:{} - \"{method} {path} HTTP/{version}\" {status}",
        client.0, client.1
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_client_is_host_colon_port() {
        let client = ("::1".to_owned(), "5000".to_owned());
        assert_eq!(
            access_message(&client, "GET", "/", "1.1", 200),
            "::1:5000 - \"GET / HTTP/1.1\" 200"
        );
    }
}
