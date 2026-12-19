//! The ASGI scope uvicorn builds for a request, which every Python
//! middleware and the router read instead of the raw request.
//!
//! - `path` is the request target's path, percent-decoded when it holds a
//!   `%` (`urllib.parse.unquote`: UTF-8, invalid bytes replaced). Nothing
//!   else is normalized: `//` and dot segments stay.
//! - `query` is the raw query string, without the `?`.
//! - `headers` keep the request's order with lower-case names; values are
//!   bytes, read here as latin-1 text as Starlette's `Headers` reads them.
//! - `scheme` and `client` are what the proxy-headers middleware left.

use std::fmt::Write as _;
use std::net::SocketAddr;

use axum::http::{HeaderMap, Uri, Version};

use crate::proxy::{Forwarded, TrustedHosts, forwarded};

/// One request as the Python application sees it.
#[derive(Debug, Clone)]
pub struct Scope {
    /// The method, as sent.
    pub method: String,
    /// `1.0` or `1.1`.
    pub http_version: &'static str,
    /// `http`, or what a trusted `X-Forwarded-Proto` said.
    pub scheme: String,
    /// The peer, or what a trusted `X-Forwarded-For` said: host and port as
    /// Python prints them.
    pub client: (String, String),
    /// The local address the connection arrived on.
    pub server: SocketAddr,
    /// The decoded path.
    pub path: String,
    /// The raw query string.
    pub query: String,
    /// Request headers in order: lower-case name, latin-1 value.
    pub headers: Vec<(String, String)>,
}

impl Scope {
    /// Build the scope for a request that arrived from `peer` on `server`.
    #[must_use]
    pub fn new(
        method: &str,
        uri: &Uri,
        version: Version,
        headers: &HeaderMap,
        peer: SocketAddr,
        server: SocketAddr,
        trusted: &TrustedHosts,
    ) -> Self {
        let headers: Vec<(String, String)> = headers
            .iter()
            .map(|(name, value)| (name.as_str().to_owned(), latin1(value.as_bytes())))
            .collect();
        let Forwarded { scheme, client } = forwarded(trusted, peer, &headers);
        let raw_path = uri.path();
        Self {
            method: method.to_owned(),
            http_version: if version == Version::HTTP_10 {
                "1.0"
            } else {
                "1.1"
            },
            scheme,
            client,
            server,
            path: if raw_path.contains('%') {
                unquote(raw_path)
            } else {
                raw_path.to_owned()
            },
            query: uri.query().unwrap_or_default().to_owned(),
            headers,
        }
    }

    /// The first value of a header, as `Headers.get` returns it.
    #[must_use]
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(n, _)| n == name)
            .map(|(_, v)| v.as_str())
    }

    /// `get_path_with_query_string`: `quote(unquote(path))`, then `?query`
    /// when the query is not empty, as uvicorn's access line shows it.
    #[must_use]
    pub fn path_with_query(&self) -> String {
        let mut out = quote(&self.path, b"/");
        if !self.query.is_empty() {
            out.push('?');
            out.push_str(&self.query);
        }
        out
    }
}

/// Bytes as latin-1 text.
#[must_use]
pub fn latin1(bytes: &[u8]) -> String {
    bytes.iter().map(|&b| char::from(b)).collect()
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

/// `urllib.parse.unquote`: each `%XX` with two hex digits is a byte, runs of
/// bytes are UTF-8 with invalid sequences replaced; anything else is kept.
#[must_use]
pub fn unquote(text: &str) -> String {
    if !text.contains('%') {
        return text.to_owned();
    }
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'%'
            && let (Some(high), Some(low)) = (
                bytes.get(index + 1).copied().and_then(hex_value),
                bytes.get(index + 2).copied().and_then(hex_value),
            )
        {
            out.push(high * 16 + low);
            index += 3;
        } else {
            out.push(bytes[index]);
            index += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `urllib.parse.quote(text, safe)`: UTF-8, every byte but letters, digits,
/// `_.-~` and those in `safe` as `%XX`.
#[must_use]
pub fn quote(text: &str, safe: &[u8]) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        if byte.is_ascii_alphanumeric() || b"_.-~".contains(&byte) || safe.contains(&byte) {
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

    #[test]
    fn unquote_decodes_only_whole_escapes() {
        assert_eq!(unquote("/a%2fb"), "/a/b");
        assert_eq!(unquote("/%7euser/%e2%82%ac"), "/~user/\u{20ac}");
        assert_eq!(unquote("/bad%ff%zz"), "/bad\u{fffd}%zz");
        // `int("+f", 16)` would read this; `unquote` does not.
        assert_eq!(unquote("/x%+f%-1"), "/x%+f%-1");
        assert_eq!(unquote("/end%4"), "/end%4");
    }

    #[test]
    fn quote_keeps_the_safe_set() {
        assert_eq!(quote("/~user/\u{20ac}", b"/"), "/~user/%E2%82%AC");
        assert_eq!(quote("/x:y@z!", b"/"), "/x%3Ay%40z%21");
        assert_eq!(quote("*", b"/"), "%2A");
    }
}
