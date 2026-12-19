//! What uvicorn's httptools protocol does around the application, recorded
//! in the wire corpus (`backend/tests/fixtures/gateway_wire/`, see
//! `docs/architecture/gateway-migration/wire-corpus.md`).
//!
//! hyper parses requests here; llhttp parses them in Python. Where hyper
//! accepts what llhttp refuses, [`invalid`] refuses it as uvicorn does.
//! Where hyper refuses on its own, the connection wrapper ([`Wire`])
//! replaces hyper's bare error reply with uvicorn's. The rest:
//!
//! - every reply starts with `date` and `server: uvicorn`, and gets
//!   `connection: close` when the request sent exactly `connection: close`;
//! - an idle connection closes 5 seconds after its last reply, and a new
//!   request restarts the wait; a connection that has not yet sent a whole
//!   request head is never timed out;
//! - a reply to HTTP/1.0 still says `HTTP/1.1`;
//! - the HTTP/2 preface gets the invalid-request reply.

use std::future::Future as _;
use std::io;
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll, Waker};
use std::time::{Duration, Instant, SystemTime};

use axum::body::Body;
use axum::http::{HeaderMap, HeaderName, HeaderValue, Request, header};
use axum::response::Response;
use bytes::Bytes;
use gateway_core::pylog::{Logger, WARNING};
use http_body::{Body as HttpBody, Frame};
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::time::Sleep;

/// uvicorn's `timeout_keep_alive`.
pub const KEEP_ALIVE: Duration = Duration::from_secs(5);

/// uvicorn's warning when llhttp reports an upgrade it does not handle; a
/// `CONNECT` is one, and is then served as an ordinary request.
pub const UNSUPPORTED_UPGRADE: &str = "Unsupported upgrade request.";

/// The body and warning of uvicorn's `send_400_response`.
pub const INVALID: &str = "Invalid HTTP request received.";

/// The methods llhttp 9 knows. Any other token, in any case, is invalid.
pub const METHODS: [&str; 35] = [
    "DELETE",
    "GET",
    "HEAD",
    "POST",
    "PUT",
    "CONNECT",
    "OPTIONS",
    "TRACE",
    "COPY",
    "LOCK",
    "MKCOL",
    "MOVE",
    "PROPFIND",
    "PROPPATCH",
    "SEARCH",
    "UNLOCK",
    "BIND",
    "REBIND",
    "UNBIND",
    "ACL",
    "REPORT",
    "MKACTIVITY",
    "CHECKOUT",
    "MERGE",
    "M-SEARCH",
    "NOTIFY",
    "SUBSCRIBE",
    "UNSUBSCRIBE",
    "PATCH",
    "PURGE",
    "MKCALENDAR",
    "LINK",
    "UNLINK",
    "SOURCE",
    "QUERY",
];

/// Whether llhttp, or uvicorn reading what llhttp parsed, refuses a request
/// that hyper accepted. (llhttp takes a target of up to 65535 bytes; `http`
/// refuses one byte sooner, so there is nothing to check for length.)
#[must_use]
pub fn invalid<B>(request: &Request<B>) -> bool {
    let method = request.method().as_str();
    let uri = request.uri();
    !METHODS.contains(&method)
        // An authority-form target (`CONNECT host:443`) has no path to route.
        || (uri.scheme().is_none() && uri.authority().is_some())
        // uvicorn decodes the raw path as ASCII.
        || !uri.path().is_ascii()
        || (request.headers().contains_key(header::CONTENT_LENGTH)
            && request.headers().contains_key(header::TRANSFER_ENCODING))
}

/// uvicorn's `send_400_response`, as a reply the service returns.
#[must_use]
pub fn invalid_reply() -> Response {
    let mut response = Response::new(Body::from(INVALID));
    *response.status_mut() = axum::http::StatusCode::BAD_REQUEST;
    let headers = response.headers_mut();
    headers.append(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/plain; charset=utf-8"),
    );
    headers.append(header::CONTENT_LENGTH, HeaderValue::from(INVALID.len()));
    headers.append(header::CONNECTION, HeaderValue::from_static("close"));
    finish(&mut response, false);
    response
}

/// The same reply as bytes, for when hyper refused the request itself.
fn invalid_bytes() -> Vec<u8> {
    format!(
        "HTTP/1.1 400 Bad Request\r\ndate: {}\r\nserver: uvicorn\r\n\
         content-type: text/plain; charset=utf-8\r\ncontent-length: {}\r\n\
         connection: close\r\n\r\n{INVALID}",
        httpdate::fmt_http_date(SystemTime::now()),
        INVALID.len()
    )
    .into_bytes()
}

/// Whether the request sent exactly `connection: close` (uvicorn compares
/// the raw header pair, so `Close` or `keep-alive, close` do not count).
#[must_use]
pub fn asked_to_close(headers: &HeaderMap) -> bool {
    headers
        .get_all(header::CONNECTION)
        .iter()
        .any(|value| value.as_bytes() == b"close")
}

/// Put uvicorn's default headers first (`date`, then `server`), and append
/// `connection: close` when the request asked for it in exactly those words
/// and the reply does not already say so.
pub fn finish(response: &mut Response, request_close: bool) {
    let old = std::mem::take(response.headers_mut());
    let headers = response.headers_mut();
    if let Ok(date) = HeaderValue::from_str(&httpdate::fmt_http_date(SystemTime::now())) {
        headers.append(header::DATE, date);
    }
    headers.append(header::SERVER, HeaderValue::from_static("uvicorn"));
    let mut close = false;
    let mut name: Option<HeaderName> = None;
    for (key, value) in old {
        if let Some(key) = key {
            name = Some(key);
        }
        if let Some(name) = &name {
            close |= name == header::CONNECTION && value.as_bytes() == b"close";
            headers.append(name.clone(), value);
        }
    }
    if request_close && !close {
        headers.append(header::CONNECTION, HeaderValue::from_static("close"));
    }
}

/// Where a connection is between requests.
#[derive(Debug)]
struct Idle {
    /// When the last reply finished, while no request is open.
    since: Option<Instant>,
    /// The reader to wake when the keep-alive clock starts.
    waker: Option<Waker>,
}

/// One connection's state, shared by its reader and its requests.
#[derive(Debug)]
pub struct Conn {
    open: AtomicUsize,
    idle: Mutex<Idle>,
    /// The reply being written answers HTTP/1.0: rewrite its status line.
    http10: Mutex<Option<usize>>,
    logger: Logger,
}

impl Conn {
    /// A new connection, logging through `logger`.
    #[must_use]
    pub fn new(logger: Logger) -> Arc<Self> {
        Arc::new(Self {
            open: AtomicUsize::new(0),
            idle: Mutex::new(Idle {
                since: None,
                waker: None,
            }),
            http10: Mutex::new(None),
            logger,
        })
    }

    fn idle(&self) -> std::sync::MutexGuard<'_, Idle> {
        self.idle
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    /// A request head arrived: the keep-alive clock stops.
    pub fn started(&self) {
        self.open.fetch_add(1, Ordering::SeqCst);
        self.idle().since = None;
    }

    /// A reply finished; with nothing else open the keep-alive clock starts.
    fn finished(&self) {
        if self.open.fetch_sub(1, Ordering::SeqCst) == 1 {
            let mut idle = self.idle();
            idle.since = Some(Instant::now());
            if let Some(waker) = idle.waker.take() {
                waker.wake();
            }
        }
    }

    /// The next reply written answers an HTTP/1.0 request.
    pub fn answering_http10(&self) {
        *self
            .http10
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(7);
    }

    /// Log uvicorn's warning for an invalid request.
    pub fn warn_invalid(&self) {
        self.logger.uvicorn(WARNING, INVALID, None);
    }

    /// Log uvicorn's warning for an upgrade it does not handle.
    pub fn warn_unsupported_upgrade(&self) {
        self.logger.uvicorn(WARNING, UNSUPPORTED_UPGRADE, None);
    }

    /// Wrap `body` so the connection learns when the reply is done.
    pub fn track(self: &Arc<Self>, body: Body) -> Body {
        Body::new(Tracked {
            body,
            _done: Done(Arc::clone(self)),
        })
    }
}

struct Done(Arc<Conn>);

impl Drop for Done {
    fn drop(&mut self) {
        self.0.finished();
    }
}

struct Tracked {
    body: Body,
    _done: Done,
}

impl HttpBody for Tracked {
    type Data = Bytes;
    type Error = axum::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Self::Data>, Self::Error>>> {
        Pin::new(&mut self.get_mut().body).poll_frame(cx)
    }

    // No `is_end_stream` or `size_hint`: with a known size hyper writes its
    // own `content-length` (at the end, for an empty body) where uvicorn
    // writes the one the reply carries, in place. Replies without one are
    // chunked, as uvicorn chunks them.
}

/// The start of the HTTP/2 connection preface.
const PREFACE: &[u8] = b"PRI * HTTP/2.0\r\n";

/// Whether `bytes` is a reply hyper wrote on its own after failing to parse
/// a request: a status line, then exactly `connection: close`,
/// `content-length: 0` and `date`. Every reply the service makes starts with
/// `date`, so none looks like this.
fn hyper_error_reply(bytes: &[u8]) -> bool {
    let Ok(text) = std::str::from_utf8(bytes) else {
        return false;
    };
    let Some(rest) = text
        .strip_prefix("HTTP/1.1 ")
        .or_else(|| text.strip_prefix("HTTP/1.0 "))
    else {
        return false;
    };
    let Some((status, rest)) = rest.split_once("\r\n") else {
        return false;
    };
    let Some(date) = rest.strip_prefix("connection: close\r\ncontent-length: 0\r\ndate: ") else {
        return false;
    };
    matches!(
        &status[..3.min(status.len())],
        "400" | "414" | "431" | "501" | "505"
    ) && date.len() == 33
        && date.ends_with(" GMT\r\n\r\n")
}

/// A connection's I/O as uvicorn handles it.
pub struct Wire<T> {
    io: T,
    conn: Arc<Conn>,
    timer: Option<Pin<Box<Sleep>>>,
    timer_for: Option<Instant>,
    first_read: bool,
    /// Bytes to write before anything else, then whether to end the read
    /// side.
    out: Vec<u8>,
    closing: bool,
}

impl<T> Wire<T> {
    /// Wrap `io` for `conn`.
    pub const fn new(io: T, conn: Arc<Conn>) -> Self {
        Self {
            io,
            conn,
            timer: None,
            timer_for: None,
            first_read: true,
            out: Vec::new(),
            closing: false,
        }
    }

    /// The wrapped I/O.
    pub const fn get_ref(&self) -> &T {
        &self.io
    }
}

impl<T: AsyncWrite + Unpin> Wire<T> {
    /// Write out what is queued; ready once nothing is left.
    fn drain(&mut self, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        while !self.out.is_empty() {
            match Pin::new(&mut self.io).poll_write(cx, &self.out) {
                Poll::Ready(Ok(0)) => return Poll::Ready(Err(io::ErrorKind::WriteZero.into())),
                Poll::Ready(Ok(n)) => {
                    self.out.drain(..n);
                }
                Poll::Ready(Err(e)) => return Poll::Ready(Err(e)),
                Poll::Pending => return Poll::Pending,
            }
        }
        Poll::Ready(Ok(()))
    }
}

impl<T: AsyncRead + AsyncWrite + Unpin> AsyncRead for Wire<T> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        if this.closing {
            // The preface reply goes out before the read side ends.
            return this.drain(cx);
        }
        let since = {
            let mut idle = this.conn.idle();
            idle.waker = Some(cx.waker().clone());
            idle.since
        };
        if let Some(since) = since {
            if this.timer_for != Some(since) {
                this.timer = Some(Box::pin(tokio::time::sleep_until(
                    (since + KEEP_ALIVE).into(),
                )));
                this.timer_for = Some(since);
            }
            if let Some(timer) = this.timer.as_mut()
                && timer.as_mut().poll(cx).is_ready()
            {
                // uvicorn's keep-alive timeout: close the connection.
                this.closing = true;
                return Poll::Ready(Ok(()));
            }
        } else {
            this.timer = None;
            this.timer_for = None;
        }
        let before = buf.filled().len();
        let read = Pin::new(&mut this.io).poll_read(cx, buf);
        let got = &buf.filled()[before..];
        if matches!(read, Poll::Ready(Ok(()))) && !got.is_empty() {
            this.conn.idle().since = None;
            if std::mem::take(&mut this.first_read) && got.starts_with(PREFACE) {
                buf.set_filled(before);
                this.conn.warn_invalid();
                this.out = invalid_bytes();
                this.closing = true;
                return this.drain(cx);
            }
        }
        read
    }
}

impl<T: AsyncWrite + Unpin> AsyncWrite for Wire<T> {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        if this.drain(cx)?.is_pending() {
            return Poll::Pending;
        }
        if this.conn.open.load(Ordering::SeqCst) == 0 && hyper_error_reply(buf) {
            this.conn.warn_invalid();
            this.out = invalid_bytes();
            // Report hyper's reply written; uvicorn's goes out in its place.
            let _ = this.drain(cx)?;
            return Poll::Ready(Ok(buf.len()));
        }
        // The status line of a reply to HTTP/1.0: `HTTP/1.0` becomes
        // `HTTP/1.1`. `at` counts down to the version's last digit.
        let mut fix = this
            .conn
            .http10
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let Some(at) = *fix else {
            drop(fix);
            return Pin::new(&mut this.io).poll_write(cx, buf);
        };
        let written = if at < buf.len() {
            let mut copy = buf.to_vec();
            if copy[at] == b'0' {
                copy[at] = b'1';
            }
            Pin::new(&mut this.io).poll_write(cx, &copy)
        } else {
            Pin::new(&mut this.io).poll_write(cx, buf)
        };
        if let Poll::Ready(Ok(n)) = written {
            *fix = at.checked_sub(n);
        }
        written
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        if this.drain(cx)?.is_pending() {
            return Poll::Pending;
        }
        Pin::new(&mut this.io).poll_flush(cx)
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        if this.drain(cx)?.is_pending() {
            return Poll::Pending;
        }
        Pin::new(&mut this.io).poll_shutdown(cx)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::Method;

    #[test]
    fn hyper_error_replies_are_recognised_exactly() {
        let date = httpdate::fmt_http_date(SystemTime::now());
        let reply = |status: &str| {
            format!(
                "HTTP/1.1 {status}\r\nconnection: close\r\ncontent-length: 0\r\ndate: {date}\r\n\r\n"
            )
        };
        assert!(hyper_error_reply(reply("400 Bad Request").as_bytes()));
        assert!(hyper_error_reply(
            reply("431 Request Header Fields Too Large").as_bytes()
        ));
        assert!(!hyper_error_reply(reply("200 OK").as_bytes()));
        let ours = format!(
            "HTTP/1.1 400 Bad Request\r\ndate: {date}\r\nserver: uvicorn\r\nconnection: close\r\ncontent-length: 0\r\n\r\n"
        );
        assert!(!hyper_error_reply(ours.as_bytes()));
        assert!(!hyper_error_reply(
            format!("{}body", reply("400 Bad Request")).as_bytes()
        ));
    }

    #[test]
    fn llhttp_refusals() {
        let request = |method: &str, target: &str| {
            Request::builder()
                .method(Method::from_bytes(method.as_bytes()).unwrap())
                .uri(target)
                .body(())
                .unwrap()
        };
        assert!(!invalid(&request("GET", "/api/v1/ping")));
        assert!(!invalid(&request("M-SEARCH", "/x")));
        assert!(invalid(&request("get", "/x")));
        assert!(invalid(&request("FOO", "/x")));
        assert!(invalid(&request("CONNECT", "example.com:443")));
        assert!(!invalid(&request("CONNECT", "/x")));
        assert!(!invalid(&request("QUERY", "/x")));
    }

    #[test]
    fn default_headers_come_first() {
        let mut response = Response::new(Body::empty());
        response
            .headers_mut()
            .append(header::CONTENT_LENGTH, HeaderValue::from_static("0"));
        finish(&mut response, true);
        let names: Vec<&str> = response.headers().keys().map(HeaderName::as_str).collect();
        assert_eq!(names, ["date", "server", "content-length", "connection"]);
    }
}
