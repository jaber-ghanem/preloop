//! Python's `ipaddress.ip_address` and `ip_network`, for the values the
//! gateway reads: `MODEL_ENDPOINT_ALLOWED_CIDRS` and uvicorn's
//! `FORWARDED_ALLOW_IPS`.
//!
//! The address grammar is the standard library's, which agrees with
//! Python's on the forms that matter here (four decimal octets without
//! leading zeros, IPv6 with one `::` and an embedded IPv4 tail). Python
//! 3.9+ also takes an IPv6 scope id (`fe80::1%eth0`), which is kept beside
//! the address and compared with it, as `IPv6Address.__eq__` does.

use std::fmt;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

/// An address as `ip_address` parses it.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Address {
    /// The address.
    pub ip: IpAddr,
    /// An IPv6 scope id, without the `%`.
    pub scope: Option<String>,
}

/// `ipaddress.ip_address(text)`, or `None` where Python raises `ValueError`.
#[must_use]
pub fn ip_address(text: &str) -> Option<Address> {
    if let Ok(ip) = text.parse::<Ipv4Addr>() {
        return Some(Address {
            ip: IpAddr::V4(ip),
            scope: None,
        });
    }
    let (addr, scope) = split_scope(text)?;
    Some(Address {
        ip: IpAddr::V6(addr.parse::<Ipv6Addr>().ok()?),
        scope: scope.map(str::to_owned),
    })
}

/// `fe80::1%eth0` into the address and a non-empty scope id.
fn split_scope(text: &str) -> Option<(&str, Option<&str>)> {
    match text.split_once('%') {
        Some((_, scope)) if scope.is_empty() || scope.contains('%') => None,
        Some((addr, scope)) => Some((addr, Some(scope))),
        None => Some((text, None)),
    }
}

/// A network as `ip_network` builds it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Network {
    v6: bool,
    bits: u128,
    prefix: u32,
    scope: Option<String>,
}

impl Network {
    /// `address in network`: same family and the same leading bits. The
    /// scope id plays no part, as in `_BaseNetwork.__contains__`.
    #[must_use]
    pub fn contains(&self, address: &Address) -> bool {
        let (v6, bits) = match address.ip {
            IpAddr::V4(ip) => (false, u128::from(u32::from(ip))),
            IpAddr::V6(ip) => (true, u128::from(ip)),
        };
        v6 == self.v6 && bits & mask(self.width(), self.prefix) == self.bits
    }

    const fn width(&self) -> u32 {
        if self.v6 { 128 } else { 32 }
    }
}

impl fmt::Display for Network {
    /// `str(network)`.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.v6 {
            write!(f, "{}", Ipv6Addr::from(self.bits))?;
            if let Some(scope) = &self.scope {
                write!(f, "%{scope}")?;
            }
        } else {
            // Truncation is impossible: an IPv4 network keeps 32 bits.
            #[allow(clippy::cast_possible_truncation)]
            write!(f, "{}", Ipv4Addr::from(self.bits as u32))?;
        }
        write!(f, "/{}", self.prefix)
    }
}

fn mask(width: u32, prefix: u32) -> u128 {
    if prefix == 0 {
        0
    } else {
        (u128::MAX >> (128 - width)) & !((1_u128 << (width - prefix)) - 1)
    }
}

/// `_prefix_from_prefix_string`: ASCII digits only, no sign, at most `max`.
fn prefix_length(text: &str, max: u32) -> Option<u32> {
    if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let digits = text.trim_start_matches('0');
    if digits.len() > 3 {
        return None;
    }
    let n = if digits.is_empty() {
        0
    } else {
        digits.parse().ok()?
    };
    (n <= max).then_some(n)
}

/// `_prefix_from_ip_int`: the length of a mask that is ones then zeros.
fn mask_length(mask: u32) -> Option<u32> {
    let length = 32 - mask.trailing_zeros().min(32);
    let ones = if length == 0 {
        0
    } else {
        u32::MAX << (32 - length)
    };
    (mask == ones).then_some(length)
}

/// An IPv4 mask: a prefix length, else a netmask (`255.255.0.0`), else a
/// hostmask (`0.0.255.255`), as `IPv4Network._make_netmask` tries them.
fn ipv4_prefix(text: &str) -> Option<u32> {
    if let Some(n) = prefix_length(text, 32) {
        return Some(n);
    }
    if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
        return None;
    }
    let mask = u32::from(text.parse::<Ipv4Addr>().ok()?);
    mask_length(mask).or_else(|| mask_length(!mask))
}

/// `ipaddress.ip_network(text, strict=strict)`, or `None` where Python
/// raises `ValueError`. With `strict`, an address with host bits set is an
/// error; without it they are cleared, and an IPv6 scope id survives only
/// when nothing was cleared, because Python then builds a fresh address.
#[must_use]
pub fn ip_network(text: &str, strict: bool) -> Option<Network> {
    let (addr, prefix) = match text.split_once('/') {
        Some((_, rest)) if rest.contains('/') => return None,
        Some((a, m)) => (a, Some(m)),
        None => (text, None),
    };
    let (v6, bits, prefix, scope) = if let Ok(ip) = addr.parse::<Ipv4Addr>() {
        let prefix = prefix.map_or(Some(32), ipv4_prefix)?;
        (false, u128::from(u32::from(ip)), prefix, None)
    } else {
        let (addr, scope) = split_scope(addr)?;
        let ip = addr.parse::<Ipv6Addr>().ok()?;
        let prefix = prefix.map_or(Some(128), |m| prefix_length(m, 128))?;
        (true, u128::from(ip), prefix, scope)
    };
    let width = if v6 { 128 } else { 32 };
    let network = bits & mask(width, prefix);
    if network != bits && strict {
        return None;
    }
    Some(Network {
        v6,
        bits: network,
        prefix,
        scope: scope.filter(|_| network == bits).map(str::to_owned),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn net(text: &str, strict: bool) -> Option<String> {
        ip_network(text, strict).map(|n| n.to_string())
    }

    #[test]
    fn networks_print_as_python_prints_them() {
        assert_eq!(net("10.1.2.3/8", false).as_deref(), Some("10.0.0.0/8"));
        assert_eq!(net("10.1.2.3/8", true), None);
        assert_eq!(
            net("10.0.0.0/255.0.0.0", true).as_deref(),
            Some("10.0.0.0/8")
        );
        assert_eq!(
            net("10.0.0.0/0.255.255.255", true).as_deref(),
            Some("10.0.0.0/8")
        );
        assert_eq!(net("10.0.0.0/008", true).as_deref(), Some("10.0.0.0/8"));
        assert_eq!(net("127.0.0.1", true).as_deref(), Some("127.0.0.1/32"));
        assert_eq!(net("0.0.0.0/0", true).as_deref(), Some("0.0.0.0/0"));
        assert_eq!(net("fe80::1%eth0/64", false).as_deref(), Some("fe80::/64"));
        assert_eq!(
            net("fe80::%eth0/64", true).as_deref(),
            Some("fe80::%eth0/64")
        );
        assert_eq!(net("::/0", true).as_deref(), Some("::/0"));
        for bad in [
            "10.0.0.0/33",
            "10.0.0.0/+8",
            "010.0.0.0/8",
            "a/b/c",
            "x",
            "fe80::%/64",
        ] {
            assert_eq!(net(bad, false), None, "{bad}");
        }
    }

    #[test]
    fn membership_follows_family_and_prefix() {
        let ten = ip_network("10.0.0.0/8", true).unwrap();
        assert!(ten.contains(&ip_address("10.200.0.1").unwrap()));
        assert!(!ten.contains(&ip_address("11.0.0.1").unwrap()));
        assert!(!ten.contains(&ip_address("::ffff:10.0.0.1").unwrap()));
        let all6 = ip_network("::/0", true).unwrap();
        assert!(all6.contains(&ip_address("fe80::1%eth0").unwrap()));
        assert!(!all6.contains(&ip_address("10.0.0.1").unwrap()));
    }

    #[test]
    fn addresses_keep_their_scope() {
        assert_eq!(
            ip_address("fe80::1%eth0").unwrap().scope.as_deref(),
            Some("eth0")
        );
        assert_ne!(ip_address("fe80::1%eth0"), ip_address("fe80::1"));
        for bad in ["01.2.3.4", "1.2.3", "1.2.3.4.5", "fe80::1%", "host", ""] {
            assert_eq!(ip_address(bad), None, "{bad}");
        }
    }
}
