//! `httptools.parse_url`: http-parser 2.9's `http_parser_parse_url` (from the
//! copy httptools 0.8.0 vendors in `vendor/http-parser`, built with its
//! default `HTTP_PARSER_STRICT=1`) and the wrapper in `url_parser.pyx`.
//!
//! Derived from http-parser, Copyright Joyent, Inc. and other Node
//! contributors, MIT licensed (see LICENSE-HTTP-PARSER).

/// The longest URL `parse_url` takes: http-parser keeps offsets in 16 bits.
pub const MAX_URL_LENGTH: usize = (1 << 16) - 1;

use std::fmt::Write as _;

/// `httptools.parser.url_parser.URL`: each part the URL had, as bytes.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Url {
    /// `schema`.
    pub schema: Option<Vec<u8>>,
    /// `host`.
    pub host: Option<Vec<u8>>,
    /// `port`.
    pub port: Option<u16>,
    /// `path`.
    pub path: Option<Vec<u8>>,
    /// `query`.
    pub query: Option<Vec<u8>>,
    /// `fragment`.
    pub fragment: Option<Vec<u8>>,
    /// `userinfo`.
    pub userinfo: Option<Vec<u8>>,
}

/// `HttpParserInvalidURLError` and its message.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InvalidUrl(pub String);

#[derive(Clone, Copy, PartialEq, Eq)]
enum State {
    Dead,
    SpacesBeforeUrl,
    Schema,
    SchemaSlash,
    SchemaSlashSlash,
    ServerStart,
    Server,
    ServerWithAt,
    Path,
    QueryStringStart,
    QueryString,
    FragmentStart,
    Fragment,
}

#[derive(Clone, Copy, PartialEq, Eq)]
#[allow(
    clippy::enum_variant_names,
    reason = "named after http-parser's s_http_* host states"
)]
enum Host {
    Dead,
    UserinfoStart,
    Userinfo,
    HostStart,
    HostV6Start,
    Host,
    HostV6,
    HostV6End,
    HostV6ZoneStart,
    HostV6Zone,
    PortStart,
    Port,
}

const SCHEMA: usize = 0;
const HOST: usize = 1;
const PORT: usize = 2;
const PATH: usize = 3;
const QUERY: usize = 4;
const FRAGMENT: usize = 5;
const USERINFO: usize = 6;
const MAX: usize = 7;

/// `normal_url_char` in strict mode: printable ASCII except space, `#`
/// and `?`.
const fn is_url_char(c: u8) -> bool {
    matches!(c, 0x21..=0x7e) && c != b'#' && c != b'?'
}

const fn lower(c: u8) -> u8 {
    c | 0x20
}

const fn is_alpha(c: u8) -> bool {
    lower(c).is_ascii_lowercase()
}

const fn is_num(c: u8) -> bool {
    c.is_ascii_digit()
}

const fn is_alphanum(c: u8) -> bool {
    is_alpha(c) || is_num(c)
}

const fn is_hex(c: u8) -> bool {
    is_num(c) || matches!(lower(c), b'a'..=b'f')
}

const fn is_mark(c: u8) -> bool {
    matches!(
        c,
        b'-' | b'_' | b'.' | b'!' | b'~' | b'*' | b'\'' | b'(' | b')'
    )
}

const fn is_userinfo_char(c: u8) -> bool {
    is_alphanum(c)
        || is_mark(c)
        || matches!(c, b'%' | b';' | b':' | b'&' | b'=' | b'+' | b'$' | b',')
}

/// Strict `IS_HOST_CHAR`: no `_`.
const fn is_host_char(c: u8) -> bool {
    is_alphanum(c) || c == b'.' || c == b'-'
}

/// `parse_url_char`, for the URL states it is called with here.
const fn url_char(s: State, ch: u8) -> State {
    if matches!(ch, b' ' | b'\r' | b'\n' | b'\t' | 0x0c) {
        return State::Dead;
    }
    match s {
        State::SpacesBeforeUrl => {
            if ch == b'/' || ch == b'*' {
                return State::Path;
            }
            if is_alpha(ch) {
                return State::Schema;
            }
        }
        State::Schema => {
            if is_alpha(ch) {
                return s;
            }
            if ch == b':' {
                return State::SchemaSlash;
            }
        }
        State::SchemaSlash => {
            if ch == b'/' {
                return State::SchemaSlashSlash;
            }
        }
        State::SchemaSlashSlash => {
            if ch == b'/' {
                return State::ServerStart;
            }
        }
        State::ServerWithAt | State::ServerStart | State::Server => {
            if matches!(s, State::ServerWithAt) && ch == b'@' {
                return State::Dead;
            }
            if ch == b'/' {
                return State::Path;
            }
            if ch == b'?' {
                return State::QueryStringStart;
            }
            if ch == b'@' {
                return State::ServerWithAt;
            }
            if is_userinfo_char(ch) || ch == b'[' || ch == b']' {
                return State::Server;
            }
        }
        State::Path => {
            if is_url_char(ch) {
                return s;
            }
            match ch {
                b'?' => return State::QueryStringStart,
                b'#' => return State::FragmentStart,
                _ => {}
            }
        }
        State::QueryStringStart | State::QueryString => {
            if is_url_char(ch) || ch == b'?' {
                return State::QueryString;
            }
            if ch == b'#' {
                return State::FragmentStart;
            }
        }
        State::FragmentStart => {
            if is_url_char(ch) || ch == b'?' {
                return State::Fragment;
            }
            if ch == b'#' {
                return s;
            }
        }
        State::Fragment => {
            if is_url_char(ch) || ch == b'?' || ch == b'#' {
                return s;
            }
        }
        State::Dead => {}
    }
    State::Dead
}

/// `http_parse_host_char`.
const fn host_char(s: Host, ch: u8) -> Host {
    match s {
        Host::Userinfo | Host::UserinfoStart => {
            if ch == b'@' {
                return Host::HostStart;
            }
            if is_userinfo_char(ch) {
                return Host::Userinfo;
            }
        }
        Host::HostStart => {
            if ch == b'[' {
                return Host::HostV6Start;
            }
            if is_host_char(ch) {
                return Host::Host;
            }
        }
        Host::Host | Host::HostV6End => {
            if matches!(s, Host::Host) && is_host_char(ch) {
                return Host::Host;
            }
            if ch == b':' {
                return Host::PortStart;
            }
        }
        Host::HostV6 | Host::HostV6Start => {
            if matches!(s, Host::HostV6) && ch == b']' {
                return Host::HostV6End;
            }
            if is_hex(ch) || ch == b':' || ch == b'.' {
                return Host::HostV6;
            }
            if matches!(s, Host::HostV6) && ch == b'%' {
                return Host::HostV6ZoneStart;
            }
        }
        Host::HostV6Zone | Host::HostV6ZoneStart => {
            if matches!(s, Host::HostV6Zone) && ch == b']' {
                return Host::HostV6End;
            }
            if is_alphanum(ch) || matches!(ch, b'%' | b'.' | b'-' | b'_' | b'~') {
                return Host::HostV6Zone;
            }
        }
        Host::Port | Host::PortStart => {
            if is_num(ch) {
                return Host::Port;
            }
        }
        Host::Dead => {}
    }
    Host::Dead
}

#[derive(Clone, Copy, Default)]
struct Field {
    off: usize,
    len: usize,
}

struct Parsed {
    set: u8,
    fields: [Field; MAX],
}

/// `http_parse_host`: `false` where C returns 1.
fn parse_host(buf: &[u8], u: &mut Parsed, found_at: bool) -> bool {
    let end = u.fields[HOST].off + u.fields[HOST].len;
    u.fields[HOST].len = 0;
    let mut s = if found_at {
        Host::UserinfoStart
    } else {
        Host::HostStart
    };
    for (p, &ch) in buf.iter().enumerate().take(end).skip(u.fields[HOST].off) {
        let new = host_char(s, ch);
        match new {
            Host::Dead => return false,
            Host::Host | Host::HostV6 => {
                if s != new {
                    u.fields[HOST].off = p;
                }
                u.fields[HOST].len += 1;
            }
            Host::HostV6ZoneStart | Host::HostV6Zone => u.fields[HOST].len += 1,
            Host::Port => {
                if s != Host::Port {
                    u.fields[PORT] = Field { off: p, len: 0 };
                    u.set |= 1 << PORT;
                }
                u.fields[PORT].len += 1;
            }
            Host::Userinfo => {
                if s != Host::Userinfo {
                    u.fields[USERINFO] = Field { off: p, len: 0 };
                    u.set |= 1 << USERINFO;
                }
                u.fields[USERINFO].len += 1;
            }
            _ => {}
        }
        s = new;
    }
    !matches!(
        s,
        Host::HostStart
            | Host::HostV6Start
            | Host::HostV6
            | Host::HostV6ZoneStart
            | Host::HostV6Zone
            | Host::PortStart
            | Host::Userinfo
            | Host::UserinfoStart
    )
}

/// `http_parser_parse_url(buf, len, is_connect=0, u)`: `None` where C
/// returns nonzero.
fn parse(buf: &[u8]) -> Option<(Parsed, u16)> {
    if buf.is_empty() {
        return None;
    }
    let mut u = Parsed {
        set: 0,
        fields: [Field::default(); MAX],
    };
    let mut s = State::SpacesBeforeUrl;
    let mut old = MAX;
    let mut found_at = false;
    for (p, &ch) in buf.iter().enumerate() {
        s = url_char(s, ch);
        let field = match s {
            State::Dead | State::SpacesBeforeUrl => return None,
            State::SchemaSlash
            | State::SchemaSlashSlash
            | State::ServerStart
            | State::QueryStringStart
            | State::FragmentStart => continue,
            State::Schema => SCHEMA,
            State::ServerWithAt => {
                found_at = true;
                HOST
            }
            State::Server => HOST,
            State::Path => PATH,
            State::QueryString => QUERY,
            State::Fragment => FRAGMENT,
        };
        if field == old {
            u.fields[field].len += 1;
            continue;
        }
        u.fields[field] = Field { off: p, len: 1 };
        u.set |= 1 << field;
        old = field;
    }
    if u.set & (1 << SCHEMA) != 0 && u.set & (1 << HOST) == 0 {
        return None;
    }
    if u.set & (1 << HOST) != 0 && !parse_host(buf, &mut u, found_at) {
        return None;
    }
    let mut port = 0_u32;
    if u.set & (1 << PORT) != 0 {
        let Field { off, len } = u.fields[PORT];
        for &digit in &buf[off..off + len] {
            port = port * 10 + u32::from(digit - b'0');
            if port > 0xffff {
                return None;
            }
        }
    }
    Some((u, u16::try_from(port).unwrap_or_default()))
}

/// Python's `repr` of a `bytes` object.
fn bytes_repr(bytes: &[u8]) -> String {
    let quote = if bytes.contains(&b'\'') && !bytes.contains(&b'"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from("b");
    out.push(quote);
    for &b in bytes {
        match b {
            b'\\' => out.push_str("\\\\"),
            b'\t' => out.push_str("\\t"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            0x20..=0x7e => {
                if char::from(b) == quote {
                    out.push('\\');
                }
                out.push(char::from(b));
            }
            _ => {
                let _ = write!(out, "\\x{b:02x}");
            }
        }
    }
    out.push(quote);
    out
}

/// `httptools.parse_url(url)`.
///
/// # Errors
///
/// `HttpParserInvalidURLError`, with its message, for a URL over
/// [`MAX_URL_LENGTH`] bytes or one http-parser refuses.
pub fn parse_url(url: &[u8]) -> Result<Url, InvalidUrl> {
    if url.len() > MAX_URL_LENGTH {
        return Err(InvalidUrl(format!(
            "url is too long: url length of {} bytes exceeds the maximum of {MAX_URL_LENGTH} bytes",
            url.len()
        )));
    }
    let Some((u, port)) = parse(url) else {
        return Err(InvalidUrl(format!("invalid url {}", bytes_repr(url))));
    };
    let field_bytes = |field: usize| {
        (u.set & (1 << field) != 0).then(|| {
            let Field { off, len } = u.fields[field];
            url[off..off + len].to_vec()
        })
    };
    Ok(Url {
        schema: field_bytes(SCHEMA),
        host: field_bytes(HOST),
        port: (u.set & (1 << PORT) != 0).then_some(port),
        path: field_bytes(PATH),
        query: field_bytes(QUERY),
        fragment: field_bytes(FRAGMENT),
        userinfo: field_bytes(USERINFO),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origin_and_absolute_forms() {
        let url = parse_url(b"/api/v1/ping?a=1#f").unwrap();
        assert_eq!(url.path.as_deref(), Some(&b"/api/v1/ping"[..]));
        assert_eq!(url.query.as_deref(), Some(&b"a=1"[..]));
        assert_eq!(url.fragment.as_deref(), Some(&b"f"[..]));
        let url = parse_url(b"https://u:p@example.com:8080/x").unwrap();
        assert_eq!(url.schema.as_deref(), Some(&b"https"[..]));
        assert_eq!(url.host.as_deref(), Some(&b"example.com"[..]));
        assert_eq!(url.port, Some(8080));
        assert_eq!(url.userinfo.as_deref(), Some(&b"u:p"[..]));
        assert_eq!(
            parse_url(b"http:///x"),
            Err(InvalidUrl("invalid url b'http:///x'".to_owned()))
        );
        assert!(parse_url(&vec![b'/'; MAX_URL_LENGTH + 1]).is_err());
    }
}
