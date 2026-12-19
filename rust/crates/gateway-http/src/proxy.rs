//! uvicorn's `ProxyHeadersMiddleware` (on by default), which runs before the
//! application sees a request.
//!
//! uvicorn trusts the peers in `FORWARDED_ALLOW_IPS` (default `127.0.0.1`).
//! From a trusted peer, the last `X-Forwarded-Proto` header sets the scheme
//! when it is exactly `http`, `https`, `ws` or `wss` after stripping, and
//! the `X-Forwarded-For` headers, joined, set the client: the last untrusted
//! entry, or the first when every entry is trusted. The scheme feeds HSTS
//! and redirect locations; the client feeds the access log.

use std::collections::HashSet;
use std::net::SocketAddr;

use gateway_core::pyip::{Address, Network, ip_address, ip_network};

use gateway_core::py::{int_text, strip as py_strip};

/// The peers whose forwarding headers are believed.
#[derive(Debug, Clone)]
pub struct TrustedHosts {
    always: bool,
    hosts: HashSet<Address>,
    networks: Vec<Network>,
    literals: HashSet<String>,
}

impl Default for TrustedHosts {
    /// uvicorn's default, `127.0.0.1`.
    fn default() -> Self {
        Self::parse("127.0.0.1")
    }
}

impl TrustedHosts {
    /// `_TrustedHosts(value)`: `*` alone trusts everyone; otherwise each
    /// comma-separated entry is a strict network if it has a `/`, else an
    /// address, else a literal compared as text.
    #[must_use]
    pub fn parse(value: &str) -> Self {
        let mut trusted = Self {
            always: value == "*",
            hosts: HashSet::new(),
            networks: Vec::new(),
            literals: HashSet::new(),
        };
        if trusted.always {
            return trusted;
        }
        for host in value.split(',').map(py_strip) {
            if host.contains('/') {
                match ip_network(host, true) {
                    Some(network) => trusted.networks.push(network),
                    None => {
                        trusted.literals.insert(host.to_owned());
                    }
                }
            } else {
                match ip_address(host) {
                    Some(address) => {
                        trusted.hosts.insert(address);
                    }
                    None => {
                        trusted.literals.insert(host.to_owned());
                    }
                }
            }
        }
        trusted
    }

    /// `host in trusted_hosts`.
    #[must_use]
    pub fn contains(&self, host: &str) -> bool {
        if self.always {
            return true;
        }
        if host.is_empty() {
            return false;
        }
        match ip_address(host) {
            Some(address) => {
                self.hosts.contains(&address) || self.networks.iter().any(|n| n.contains(&address))
            }
            None => self.literals.contains(host),
        }
    }

    /// `get_trusted_client_address`.
    fn client(&self, forwarded_for: &str) -> (String, String) {
        let hosts: Vec<&str> = forwarded_for.split(',').map(py_strip).collect();
        if self.always {
            return host_port(hosts[0]);
        }
        for entry in hosts.iter().rev() {
            let (host, port) = host_port(entry);
            if !self.contains(&host) {
                return (host, port);
            }
        }
        host_port(hosts[0])
    }
}

/// `_parse_host_port`: a bare host, `host:port`, or `[v6]:port`. Anything
/// else is kept whole with port 0. The port is `int()` of the text, kept as
/// Python prints it.
fn host_port(value: &str) -> (String, String) {
    let zero = || "0".to_owned();
    if let Some(rest) = value.strip_prefix('[') {
        let Some(end) = rest.find(']') else {
            return (value.to_owned(), zero());
        };
        let host = &rest[..end];
        let remainder = &rest[end + 1..];
        if remainder.is_empty() {
            return (host.to_owned(), zero());
        }
        let Some(port) = remainder.strip_prefix(':') else {
            return (value.to_owned(), zero());
        };
        return (host.to_owned(), int_text(port).unwrap_or_else(zero));
    }
    if value.matches(':').count() == 1 {
        let (host, port) = value.rsplit_once(':').unwrap_or((value, ""));
        return match int_text(port) {
            Some(port) => (host.to_owned(), port),
            None => (value.to_owned(), zero()),
        };
    }
    (value.to_owned(), zero())
}

/// The scheme and client a request is seen with.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Forwarded {
    /// `scope["scheme"]`.
    pub scheme: String,
    /// `scope["client"]`: the host, and the port as Python prints it.
    pub client: (String, String),
}

/// Apply the middleware to one request from `peer`, given its headers in
/// order as latin-1 text with lower-case names.
#[must_use]
pub fn forwarded(
    trusted: &TrustedHosts,
    peer: SocketAddr,
    headers: &[(String, String)],
) -> Forwarded {
    let mut seen = Forwarded {
        scheme: "http".to_owned(),
        client: (peer.ip().to_string(), peer.port().to_string()),
    };
    if !trusted.contains(&seen.client.0) {
        return seen;
    }
    let proto = headers
        .iter()
        .rev()
        .find(|(name, _)| name == "x-forwarded-proto")
        .map(|(_, value)| py_strip(value));
    if let Some(proto) = proto
        && matches!(proto, "http" | "https" | "ws" | "wss")
    {
        proto.clone_into(&mut seen.scheme);
    }
    let forwarded_for: Vec<&str> = headers
        .iter()
        .filter(|(name, _)| name == "x-forwarded-for")
        .map(|(_, value)| value.as_str())
        .collect();
    if !forwarded_for.is_empty() {
        let (host, port) = trusted.client(&forwarded_for.join(", "));
        if !host.is_empty() {
            seen.client = (host, port);
        }
    }
    seen
}

#[cfg(test)]
mod tests {
    use super::*;

    fn seen(trusted: &str, headers: &[(&str, &str)]) -> Forwarded {
        let headers: Vec<(String, String)> = headers
            .iter()
            .map(|(n, v)| ((*n).to_owned(), (*v).to_owned()))
            .collect();
        forwarded(
            &TrustedHosts::parse(trusted),
            "127.0.0.1:5000".parse().unwrap(),
            &headers,
        )
    }

    #[test]
    fn the_last_proto_header_sets_the_scheme_when_exact() {
        let proto = |v: &[&str]| {
            let headers: Vec<(&str, &str)> = v.iter().map(|v| ("x-forwarded-proto", *v)).collect();
            seen("127.0.0.1", &headers).scheme
        };
        assert_eq!(proto(&["https"]), "https");
        assert_eq!(proto(&[" https "]), "https");
        assert_eq!(proto(&["HTTPS"]), "http");
        assert_eq!(proto(&["https, http"]), "http");
        assert_eq!(proto(&["wss"]), "wss");
        assert_eq!(proto(&["http", "https"]), "https");
        assert_eq!(proto(&["https", "http"]), "http");
    }

    #[test]
    fn forwarded_for_picks_the_last_untrusted_entry() {
        let client = |trusted: &str, v: &str| seen(trusted, &[("x-forwarded-for", v)]).client;
        let c = |h: &str, p: &str| (h.to_owned(), p.to_owned());
        assert_eq!(client("127.0.0.1", "203.0.113.7"), c("203.0.113.7", "0"));
        assert_eq!(
            client("127.0.0.1", "203.0.113.7, 127.0.0.1"),
            c("203.0.113.7", "0")
        );
        assert_eq!(
            client("127.0.0.1", "198.51.100.2:4000"),
            c("198.51.100.2", "4000")
        );
        assert_eq!(
            client("127.0.0.1", "[2001:db8::1]:4000"),
            c("2001:db8::1", "4000")
        );
        assert_eq!(client("127.0.0.1", "not-an-ip"), c("not-an-ip", "0"));
        assert_eq!(
            client("127.0.0.1", "203.0.113.7:99999"),
            c("203.0.113.7", "99999")
        );
        assert_eq!(
            client("127.0.0.1", "203.0.113.7:x"),
            c("203.0.113.7:x", "0")
        );
        assert_eq!(
            client("*", "203.0.113.7, 198.51.100.2"),
            c("203.0.113.7", "0")
        );
        assert_eq!(
            client("127.0.0.0/8, 10.0.0.0/8", "203.0.113.7, 10.1.2.3"),
            c("203.0.113.7", "0")
        );
        // Not a strict network: kept as the literal text, which never matches.
        assert_eq!(
            client("127.0.0.1, 172.16.0.1/12", "203.0.113.7, 172.16.0.1"),
            c("172.16.0.1", "0")
        );
        assert_eq!(
            client("127.0.0.1, proxy.internal", "203.0.113.7, proxy.internal"),
            c("203.0.113.7", "0")
        );
        // Everything trusted: the first entry.
        assert_eq!(
            client("127.0.0.1", "127.0.0.1, 127.0.0.1"),
            c("127.0.0.1", "0")
        );
    }

    #[test]
    fn an_untrusted_peer_changes_nothing() {
        let seen = seen(
            "192.0.2.1",
            &[
                ("x-forwarded-proto", "https"),
                ("x-forwarded-for", "203.0.113.7"),
            ],
        );
        assert_eq!(seen.scheme, "http");
        assert_eq!(seen.client, ("127.0.0.1".to_owned(), "5000".to_owned()));
    }
}
