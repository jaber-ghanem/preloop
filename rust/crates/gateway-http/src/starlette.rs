//! Starlette's router and the replies it makes without a route: the JSON
//! 404 and 405 `FastAPI`'s exception handler writes, and the trailing-slash
//! redirect.
//!
//! - Routes match the decoded path with `re.match("^path$")`, whose `$`
//!   also matches before one trailing newline: `/api/v1/ping%0A` is the
//!   probe.
//! - A path that matches with another method is a 405 with `allow`; GET
//!   routes do not answer HEAD.
//! - With no match, a path other than `/` has its trailing slashes removed
//!   (or one added) and, if that matches any route with any method, the
//!   reply is a 307 to it.
//! - Starlette's `Response` writes `content-length` then `content-type`
//!   after the headers it was given; `RedirectResponse` adds `location`
//!   after them.

use axum::body::Body;
use axum::http::{HeaderName, HeaderValue, StatusCode};
use axum::response::Response;

use crate::scope::{Scope, quote};

/// A route: its path and the methods it answers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Route {
    /// The path, matched exactly.
    pub path: &'static str,
    /// The methods, as `FastAPI` lists them in `allow`.
    pub methods: &'static [&'static str],
}

/// What the router does with a request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Resolved {
    /// Call this route.
    Route(Route),
    /// A route has this path but not this method.
    MethodNotAllowed(Route),
    /// Redirect to the same URL with this path.
    Redirect(String),
    /// Nothing matches.
    NotFound,
}

fn matches(route: &Route, path: &str) -> bool {
    path == route.path || path.strip_suffix('\n') == Some(route.path)
}

/// Route `method` and the decoded `path` as `Router.app` does.
#[must_use]
pub fn resolve(routes: &[Route], method: &str, path: &str) -> Resolved {
    let mut partial = None;
    for route in routes {
        if matches(route, path) {
            if route.methods.contains(&method) {
                return Resolved::Route(*route);
            }
            partial.get_or_insert(*route);
        }
    }
    if let Some(route) = partial {
        return Resolved::MethodNotAllowed(route);
    }
    if path != "/" {
        let toggled = if path.ends_with('/') {
            path.trim_end_matches('/').to_owned()
        } else {
            format!("{path}/")
        };
        if routes.iter().any(|route| matches(route, &toggled)) {
            return Resolved::Redirect(toggled);
        }
    }
    Resolved::NotFound
}

fn header(response: &mut Response, name: &'static str, value: &str) {
    if let Ok(value) = HeaderValue::from_str(value) {
        response
            .headers_mut()
            .append(HeaderName::from_static(name), value);
    }
}

/// A Starlette response: `given` headers, then `content-length`, then
/// `content-type` when there is a media type.
#[must_use]
pub fn response(
    status: StatusCode,
    given: &[(&'static str, &str)],
    body: &str,
    media_type: Option<&str>,
) -> Response {
    let mut response = Response::new(Body::from(body.to_owned()));
    *response.status_mut() = status;
    for (name, value) in given {
        header(&mut response, name, value);
    }
    header(&mut response, "content-length", &body.len().to_string());
    if let Some(media_type) = media_type {
        let value = if media_type.starts_with("text/") {
            format!("{media_type}; charset=utf-8")
        } else {
            media_type.to_owned()
        };
        header(&mut response, "content-type", &value);
    }
    response
}

/// `{"detail": "Not Found"}`.
#[must_use]
pub fn not_found() -> Response {
    response(
        StatusCode::NOT_FOUND,
        &[],
        r#"{"detail":"Not Found"}"#,
        Some("application/json"),
    )
}

/// `{"detail": "Method Not Allowed"}` with the route's methods in `allow`.
#[must_use]
pub fn method_not_allowed(route: Route) -> Response {
    response(
        StatusCode::METHOD_NOT_ALLOWED,
        &[("allow", &route.methods.join(", "))],
        r#"{"detail":"Method Not Allowed"}"#,
        Some("application/json"),
    )
}

/// `RedirectResponse(URL(scope=redirect_scope))`: the request's URL with
/// `path`, quoted with Starlette's safe characters.
#[must_use]
pub fn redirect(scope: &Scope, path: &str) -> Response {
    let mut response = response(StatusCode::TEMPORARY_REDIRECT, &[], "", None);
    let location = quote(&url(scope, path), b":/%#?=@[]!$&'()*+,;");
    header(&mut response, "location", &location);
    response
}

/// `_HOST_RE`: a host name or bracketed IPv6 address, with an optional
/// port, letters in any case.
fn is_host(host: &str) -> bool {
    let (name, port) = if let Some(rest) = host.strip_prefix('[') {
        let Some(end) = rest.find(']') else {
            return false;
        };
        let inside = &rest[..end];
        let Some((before, after)) = inside.split_once(':') else {
            return false;
        };
        let hex = |s: &str| s.bytes().all(|b| b.is_ascii_hexdigit());
        if !hex(before)
            || after.is_empty()
            || !after
                .bytes()
                .all(|b| b.is_ascii_hexdigit() || b == b'.' || b == b':')
        {
            return false;
        }
        (None, &rest[end + 1..])
    } else {
        let end = host
            .find(|c: char| !(c.is_ascii_alphanumeric() || c == '.' || c == '-'))
            .unwrap_or(host.len());
        if end == 0 {
            return false;
        }
        (Some(&host[..end]), &host[end..])
    };
    let _ = name;
    port.is_empty()
        || port
            .strip_prefix(':')
            .is_some_and(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()))
}

/// `URL(scope=...)` for the request with `path`: scheme, then the `Host`
/// header when it looks like a host, else the bound address (IPv6 without
/// brackets, the port left out when it is the scheme's default), then the
/// path and the query string, as `urlunsplit` joins them.
fn url(scope: &Scope, path: &str) -> String {
    let netloc = match scope.header("host") {
        Some(host) if is_host(host) => host.to_owned(),
        _ => {
            let default = match scope.scheme.as_str() {
                "https" | "wss" => 443,
                _ => 80,
            };
            let ip = scope.server.ip().to_string();
            if scope.server.port() == default {
                ip
            } else {
                format!("{ip}:{}", scope.server.port())
            }
        }
    };
    let mut out = format!("{}://{netloc}", scope.scheme);
    if !path.is_empty() && !path.starts_with('/') {
        out.push('/');
    }
    out.push_str(path);
    if !scope.query.is_empty() {
        out.push('?');
        out.push_str(&scope.query);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const PING: Route = Route {
        path: "/api/v1/ping",
        methods: &["GET"],
    };

    #[test]
    fn routing_follows_starlette() {
        let routes = [PING];
        assert_eq!(
            resolve(&routes, "GET", "/api/v1/ping"),
            Resolved::Route(PING)
        );
        assert_eq!(
            resolve(&routes, "GET", "/api/v1/ping\n"),
            Resolved::Route(PING)
        );
        assert_eq!(
            resolve(&routes, "GET", "/api/v1/ping\n\n"),
            Resolved::NotFound
        );
        assert_eq!(
            resolve(&routes, "HEAD", "/api/v1/ping"),
            Resolved::MethodNotAllowed(PING)
        );
        assert_eq!(
            resolve(&routes, "POST", "/api/v1/ping///"),
            Resolved::Redirect("/api/v1/ping".to_owned())
        );
        assert_eq!(
            resolve(&routes, "GET", "/api/v1/ping/\n"),
            Resolved::NotFound
        );
        assert_eq!(resolve(&routes, "GET", "/"), Resolved::NotFound);
    }

    #[test]
    fn host_headers_are_checked_like_host_re() {
        for good in [
            "gateway",
            "g:99",
            "EXAMPLE.com",
            "[::1]",
            "[::1]:8000",
            "[fe80::1.2.3.4]",
        ] {
            assert!(is_host(good), "{good}");
        }
        for bad in [
            "", "g\u{e9}", "g x:99", "g:", "g:x", "[::1", "[]", "[1]", "a_b", ":80",
        ] {
            assert!(!is_host(bad), "{bad}");
        }
    }
}
