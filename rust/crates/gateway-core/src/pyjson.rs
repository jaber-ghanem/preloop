//! JSON as Python's `json` module reads it, and the text `str()` makes of it.
//!
//! The provider's error body is read with `json.JSONDecoder().raw_decode`. It
//! accepts what `serde_json` does not (`NaN`, `Infinity`, numbers that
//! overflow a float, integers of any size, nesting as deep as the interpreter
//! allows) and a lone `\ud800` escape, and it rejects the same malformed
//! documents. Whether a body parses decides which message a client sees, so
//! the grammar is reproduced here instead of approximated.
//!
//! Two deliberate gaps, both for input that only crashes Python or cannot be
//! held in a Rust `String`:
//! - nesting beyond [`MAX_DEPTH`] reads as "not JSON" (Python 3.11 raises a
//!   `RecursionError` from about 1000 levels, less the depth of its own call
//!   stack, which no caller can reproduce);
//! - a lone surrogate escape becomes U+FFFD (Python keeps the surrogate, which
//!   then cannot be encoded for the client).

use crate::pynum::PyInt;
use crate::pystr::{py_float_repr, py_repr_str};

/// Nesting deeper than this is treated as not JSON.
pub(crate) const MAX_DEPTH: usize = 900;
/// `sys.get_int_max_str_digits()` of Python 3.11 and later.
const MAX_INT_DIGITS: usize = 4300;

/// A decoded value.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum PyJson {
    Null,
    Bool(bool),
    Int(PyInt),
    Float(f64),
    Str(String),
    List(Vec<PyJson>),
    Dict(PyDict),
}

/// A `dict`: keys in first-insertion order, a repeated key keeps its slot and
/// takes the last value.
#[derive(Debug, Clone, PartialEq, Default)]
pub(crate) struct PyDict(Vec<(String, PyJson)>);

impl PyDict {
    pub(crate) fn get(&self, key: &str) -> Option<&PyJson> {
        self.0.iter().find(|(k, _)| k == key).map(|(_, v)| v)
    }

    fn insert(&mut self, key: String, value: PyJson) {
        match self.0.iter_mut().find(|(k, _)| *k == key) {
            Some(slot) => slot.1 = value,
            None => self.0.push((key, value)),
        }
    }

    fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
}

impl PyJson {
    pub(crate) fn as_dict(&self) -> Option<&PyDict> {
        match self {
            Self::Dict(map) => Some(map),
            _ => None,
        }
    }

    pub(crate) fn as_list(&self) -> Option<&[PyJson]> {
        match self {
            Self::List(items) => Some(items),
            _ => None,
        }
    }

    /// Python truthiness.
    pub(crate) fn is_truthy(&self) -> bool {
        match self {
            Self::Null => false,
            Self::Bool(b) => *b,
            Self::Int(n) => n.to_string() != "0",
            Self::Float(f) => *f != 0.0,
            Self::Str(s) => !s.is_empty(),
            Self::List(items) => !items.is_empty(),
            Self::Dict(map) => !map.is_empty(),
        }
    }

    /// Python's `str(value)`.
    pub(crate) fn py_str(&self) -> String {
        match self {
            Self::Str(s) => s.clone(),
            other => other.py_repr(),
        }
    }

    /// Python's `repr(value)`.
    pub(crate) fn py_repr(&self) -> String {
        match self {
            Self::Null => "None".to_owned(),
            Self::Bool(true) => "True".to_owned(),
            Self::Bool(false) => "False".to_owned(),
            Self::Int(n) => n.to_string(),
            Self::Float(f) => py_float_repr(*f),
            Self::Str(s) => py_repr_str(s),
            Self::List(items) => {
                let inner: Vec<String> = items.iter().map(Self::py_repr).collect();
                format!("[{}]", inner.join(", "))
            }
            Self::Dict(map) => {
                let inner: Vec<String> = map
                    .0
                    .iter()
                    .map(|(k, v)| format!("{}: {}", py_repr_str(k), v.py_repr()))
                    .collect();
                format!("{{{}}}", inner.join(", "))
            }
        }
    }
}

/// `json.JSONDecoder().raw_decode(text)` of text that starts at a `{`: the
/// object, or `None` when Python would raise or the value is not an object.
pub(crate) fn raw_decode_object(text: &str) -> Option<PyDict> {
    let mut reader = Reader {
        bytes: text.as_bytes(),
        text,
        at: 0,
    };
    match reader.value(0)? {
        PyJson::Dict(map) => Some(map),
        _ => None,
    }
}

/// `json.loads(text)`: one value between optional JSON whitespace, or
/// `None` where Python raises `JSONDecodeError`.
pub(crate) fn loads(text: &str) -> Option<PyJson> {
    let mut reader = Reader {
        bytes: text.as_bytes(),
        text,
        at: 0,
    };
    reader.skip_whitespace();
    let value = reader.value(0)?;
    reader.skip_whitespace();
    (reader.at == text.len()).then_some(value)
}

struct Reader<'a> {
    bytes: &'a [u8],
    text: &'a str,
    at: usize,
}

impl Reader<'_> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.at).copied()
    }

    fn skip_whitespace(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.at += 1;
        }
    }

    fn eat(&mut self, literal: &str) -> bool {
        if self.bytes[self.at..].starts_with(literal.as_bytes()) {
            self.at += literal.len();
            true
        } else {
            false
        }
    }

    fn value(&mut self, depth: usize) -> Option<PyJson> {
        match self.peek()? {
            b'"' => self.string().map(PyJson::Str),
            b'{' => self.object(depth + 1),
            b'[' => self.array(depth + 1),
            b'n' => self.eat("null").then_some(PyJson::Null),
            b't' => self.eat("true").then_some(PyJson::Bool(true)),
            b'f' => self.eat("false").then_some(PyJson::Bool(false)),
            b'N' => self.eat("NaN").then_some(PyJson::Float(f64::NAN)),
            b'I' => self.eat("Infinity").then_some(PyJson::Float(f64::INFINITY)),
            b'-' if self.bytes[self.at..].starts_with(b"-Infinity") => {
                self.at += "-Infinity".len();
                Some(PyJson::Float(f64::NEG_INFINITY))
            }
            b'-' | b'0'..=b'9' => self.number(),
            _ => None,
        }
    }

    fn object(&mut self, depth: usize) -> Option<PyJson> {
        if depth > MAX_DEPTH {
            return None;
        }
        self.at += 1;
        let mut map = PyDict::default();
        self.skip_whitespace();
        if self.peek()? == b'}' {
            self.at += 1;
            return Some(PyJson::Dict(map));
        }
        loop {
            if self.peek()? != b'"' {
                return None;
            }
            let key = self.string()?;
            self.skip_whitespace();
            if self.peek()? != b':' {
                return None;
            }
            self.at += 1;
            self.skip_whitespace();
            let value = self.value(depth)?;
            map.insert(key, value);
            self.skip_whitespace();
            match self.peek()? {
                b'}' => {
                    self.at += 1;
                    return Some(PyJson::Dict(map));
                }
                b',' => {
                    self.at += 1;
                    self.skip_whitespace();
                }
                _ => return None,
            }
        }
    }

    fn array(&mut self, depth: usize) -> Option<PyJson> {
        if depth > MAX_DEPTH {
            return None;
        }
        self.at += 1;
        let mut items = Vec::new();
        self.skip_whitespace();
        if self.peek()? == b']' {
            self.at += 1;
            return Some(PyJson::List(items));
        }
        loop {
            items.push(self.value(depth)?);
            self.skip_whitespace();
            match self.peek()? {
                b']' => {
                    self.at += 1;
                    return Some(PyJson::List(items));
                }
                b',' => {
                    self.at += 1;
                    self.skip_whitespace();
                }
                _ => return None,
            }
        }
    }

    /// `-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][-+]?[0-9]+)?`, as an `int` unless a
    /// fraction or an exponent follows.
    fn number(&mut self) -> Option<PyJson> {
        let start = self.at;
        if self.peek() == Some(b'-') {
            self.at += 1;
        }
        match self.peek()? {
            b'0' => self.at += 1,
            b'1'..=b'9' => self.digits(),
            _ => return None,
        }
        let integer_end = self.at;
        let mut is_float = false;
        if self.peek() == Some(b'.') && self.bytes.get(self.at + 1).is_some_and(u8::is_ascii_digit)
        {
            self.at += 1;
            self.digits();
            is_float = true;
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            let mut look = self.at + 1;
            if matches!(self.bytes.get(look), Some(b'+' | b'-')) {
                look += 1;
            }
            if self.bytes.get(look).is_some_and(u8::is_ascii_digit) {
                self.at = look;
                self.digits();
                is_float = true;
            }
        }
        let literal = &self.text[start..self.at];
        if is_float {
            return literal.parse::<f64>().ok().map(PyJson::Float);
        }
        let digits = &self.text[start..integer_end];
        if digits.trim_start_matches('-').len() > MAX_INT_DIGITS {
            return None;
        }
        PyInt::from_decimal(digits).map(PyJson::Int)
    }

    fn digits(&mut self) {
        while self.peek().is_some_and(|b| b.is_ascii_digit()) {
            self.at += 1;
        }
    }

    fn hex4(&mut self) -> Option<u32> {
        let slice = self.text.get(self.at..self.at + 4)?;
        if !slice.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        self.at += 4;
        u32::from_str_radix(slice, 16).ok()
    }

    /// A string with Python's strict rules: no raw control characters, the
    /// standard escapes, and surrogate pairs joined.
    fn string(&mut self) -> Option<String> {
        self.at += 1;
        let mut out = String::new();
        loop {
            let rest = &self.text[self.at..];
            let c = rest.chars().next()?;
            self.at += c.len_utf8();
            match c {
                '"' => return Some(out),
                '\\' => {
                    let escape = self.peek()?;
                    self.at += 1;
                    match escape {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{8}'),
                        b'f' => out.push('\u{c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let first = self.hex4()?;
                            let mut code = first;
                            if (0xD800..=0xDBFF).contains(&first)
                                && self.bytes[self.at..].starts_with(b"\\u")
                            {
                                self.at += 2;
                                let second = self.hex4()?;
                                if (0xDC00..=0xDFFF).contains(&second) {
                                    code = 0x1_0000 + ((first - 0xD800) << 10) + (second - 0xDC00);
                                } else {
                                    // Not a pair: the high half stands alone and the
                                    // second escape is read on its own.
                                    out.push(char::REPLACEMENT_CHARACTER);
                                    code = second;
                                }
                            }
                            out.push(char::from_u32(code).unwrap_or(char::REPLACEMENT_CHARACTER));
                        }
                        _ => return None,
                    }
                }
                c if (c as u32) < 0x20 => return None,
                c => out.push(c),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn decode(text: &str) -> Option<PyDict> {
        raw_decode_object(text)
    }

    fn only(text: &str) -> String {
        let map = decode(text).expect("parses");
        map.0[0].1.py_str()
    }

    #[test]
    fn python_only_constants_parse() {
        assert_eq!(only(r#"{"n": NaN}"#), "nan");
        assert_eq!(only(r#"{"n": -Infinity}"#), "-inf");
        assert_eq!(only(r#"{"n": 1e400}"#), "inf");
    }

    #[test]
    fn integers_have_no_size_limit_until_python_stops_them() {
        assert_eq!(
            only(r#"{"n": 123456789012345678901234567890}"#),
            "123456789012345678901234567890"
        );
        assert_eq!(only(r#"{"n": -0}"#), "0");
        let huge = format!("{{\"n\": {}}}", "9".repeat(4301));
        assert!(decode(&huge).is_none());
    }

    #[test]
    fn floats_print_like_repr() {
        for (text, shown) in [
            ("1e-5", "1e-05"),
            ("1e16", "1e+16"),
            ("1E5", "100000.0"),
            ("0.0001", "0.0001"),
            ("-0.0", "-0.0"),
            ("5e-324", "5e-324"),
            ("123456789.123456789", "123456789.12345679"),
            ("1.7976931348623157e308", "1.7976931348623157e+308"),
            ("100000000000000000.0", "1e+17"),
        ] {
            assert_eq!(only(&format!("{{\"n\": {text}}}")), shown, "{text}");
        }
    }

    #[test]
    fn the_grammar_stays_strict() {
        for bad in [
            r#"{"n": 01}"#,
            r#"{"n": 1.}"#,
            r#"{"n": .5}"#,
            r#"{"n": +1}"#,
            r#"{"n": 1e}"#,
            r#"{"n": nan}"#,
            r#"{"n": 1,}"#,
            r#"{"n": "\x41"}"#,
            "{\"n\": \"a\tb\"}",
            "{\u{a0}\"n\": 1}",
            r#"{"n": 1 "m": 2}"#,
        ] {
            assert!(decode(bad).is_none(), "{bad}");
        }
        assert!(decode("{\"n\":\n\t\r 1} trailing").is_some());
    }

    #[test]
    fn repeated_keys_keep_their_place_and_take_the_last_value() {
        let map = decode(r#"{"a": 1, "b": 2, "a": 3}"#).expect("parses");
        assert_eq!(map.0[0].0, "a");
        assert_eq!(map.0[0].1.py_str(), "3");
    }

    #[test]
    fn surrogates_pair_up_or_stand_alone() {
        assert_eq!(only(r#"{"n": "\ud83d\ude00"}"#), "😀");
        assert_eq!(only(r#"{"n": "\ud800"}"#), "\u{fffd}");
    }

    #[test]
    fn nesting_has_a_ceiling() {
        let deep = |n: usize| format!("{}1{}", "{\"a\":".repeat(n), "}".repeat(n));
        assert!(decode(&deep(MAX_DEPTH)).is_some());
        assert!(decode(&deep(MAX_DEPTH + 1)).is_none());
    }
}
