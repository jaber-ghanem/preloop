//! Python's number parsing: `int(str)`, `float(str)` and pydantic's lax
//! `int` and `float` from a string.
//!
//! The spellings differ from Rust's `parse`: underscores between digits,
//! any Unicode decimal digit (for the builtins), integers of any size,
//! `inf`/`nan` in any case, and (pydantic only) `5.0` as an int.

/// First code point of each Unicode decimal-digit block (Python 3.12's
/// Unicode 15.0 table; every block is ten consecutive digits 0 to 9).
const DIGIT_ZEROS: &[u32] = &[
    0x30, 0x660, 0x6F0, 0x7C0, 0x966, 0x9E6, 0xA66, 0xAE6, 0xB66, 0xBE6, 0xC66, 0xCE6, 0xD66,
    0xDE6, 0xE50, 0xED0, 0xF20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0, 0x1A80, 0x1A90,
    0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0, 0xFF10,
    0x104A0, 0x10D30, 0x11066, 0x110F0, 0x11136, 0x111D0, 0x112F0, 0x11450, 0x114D0, 0x11650,
    0x116C0, 0x11730, 0x118E0, 0x11950, 0x11C50, 0x11D50, 0x11DA0, 0x11F50, 0x16A60, 0x16AC0,
    0x16B50, 0x1D7CE, 0x1D7D8, 0x1D7E2, 0x1D7EC, 0x1D7F6, 0x1E140, 0x1E2F0, 0x1E4F0, 0x1E950,
    0x1FBF0,
];

/// The value of a decimal digit, ASCII or (if `unicode`) any script.
fn digit_value(c: char, unicode: bool) -> Option<u32> {
    if c.is_ascii_digit() {
        return c.to_digit(10);
    }
    if !unicode {
        return None;
    }
    let cp = u32::from(c);
    DIGIT_ZEROS
        .iter()
        .find(|zero| (**zero..**zero + 10).contains(&cp))
        .map(|zero| cp - zero)
}

/// An integer of any size: a sign and normalized decimal digits.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct PyInt {
    negative: bool,
    /// No leading zeros; `"0"` for zero.
    digits: String,
}

impl PyInt {
    /// An optionally signed run of ASCII digits, normalized.
    pub(crate) fn from_decimal(text: &str) -> Option<Self> {
        let (negative, digits) = match text.strip_prefix('-') {
            Some(rest) => (true, rest),
            None => (false, text),
        };
        if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let trimmed = digits.trim_start_matches('0');
        let digits = if trimmed.is_empty() { "0" } else { trimmed };
        Some(Self {
            negative: negative && digits != "0",
            digits: digits.to_owned(),
        })
    }

    /// Whether the value is negative (zero is not).
    pub(crate) fn is_negative(&self) -> bool {
        self.negative
    }

    /// The value, if it fits.
    pub(crate) fn to_i64(&self) -> Option<i64> {
        self.to_string().parse().ok()
    }

    /// The value, saturating at the 64-bit limits.
    pub(crate) fn saturating_i64(&self) -> i64 {
        self.to_i64()
            .unwrap_or(if self.negative { i64::MIN } else { i64::MAX })
    }

    /// The nearest float, as Python's `float(int)`.
    pub(crate) fn to_f64(&self) -> f64 {
        self.to_string().parse().unwrap_or(f64::NAN)
    }
}

impl std::fmt::Display for PyInt {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.negative {
            f.write_str("-")?;
        }
        f.write_str(&self.digits)
    }
}

/// Digits with single underscores between digits, as ASCII; `None` if any
/// character is not a digit or an underscore is misplaced.
fn digit_run(text: &str, unicode: bool) -> Option<String> {
    let mut out = String::new();
    let mut previous_digit = false;
    for c in text.chars() {
        if c == '_' {
            if !previous_digit {
                return None;
            }
            previous_digit = false;
        } else {
            let d = digit_value(c, unicode)?;
            out.push(char::from_digit(d, 10)?);
            previous_digit = true;
        }
    }
    (previous_digit || text.is_empty()).then_some(out)
}

fn split_sign(text: &str) -> (bool, &str) {
    match text.as_bytes().first() {
        Some(b'-') => (true, &text[1..]),
        Some(b'+') => (false, &text[1..]),
        _ => (false, text),
    }
}

fn normalize(negative: bool, digits: &str) -> PyInt {
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        PyInt {
            negative: false,
            digits: "0".to_owned(),
        }
    } else {
        PyInt {
            negative,
            digits: trimmed.to_owned(),
        }
    }
}

fn int_core(text: &str, unicode: bool) -> Option<PyInt> {
    let (negative, body) = split_sign(text);
    if body.is_empty() {
        return None;
    }
    Some(normalize(negative, &digit_run(body, unicode)?))
}

/// Python's `int(text)`.
pub(crate) fn py_int(text: &str) -> Option<PyInt> {
    // Unicode White_Space only: unlike `str.strip`, `int()` and `float()` do
    // not skip the ASCII separators U+001C to U+001F.
    int_core(text.trim(), true)
}

/// Pydantic's lax `int` from a string: ASCII digits, underscores, and a
/// whole-number fraction (`5.0`, `5.00`).
pub(crate) fn pydantic_int(text: &str) -> Option<PyInt> {
    let text = text.trim();
    if let Some((whole, fraction)) = text.split_once('.') {
        if fraction.is_empty() || !fraction.bytes().all(|b| b == b'0') {
            return None;
        }
        return int_core(whole, false);
    }
    int_core(text, false)
}

fn float_core(text: &str, unicode: bool) -> Option<f64> {
    let (negative, body) = split_sign(text);
    let lower = body.to_ascii_lowercase();
    let magnitude = match lower.as_str() {
        "inf" | "infinity" => f64::INFINITY,
        "nan" => f64::NAN,
        _ => {
            let (mantissa, exponent) = match lower.find('e') {
                Some(at) => (&body[..at], Some(&body[at + 1..])),
                None => (body, None),
            };
            let (whole, fraction) = match mantissa.split_once('.') {
                Some((w, f)) => (w, Some(f)),
                None => (mantissa, None),
            };
            if whole.is_empty() && fraction.is_none_or(str::is_empty) {
                return None;
            }
            let mut ascii = digit_run(whole, unicode)?;
            if ascii.is_empty() {
                ascii.push('0');
            }
            if let Some(fraction) = fraction {
                ascii.push('.');
                let digits = digit_run(fraction, unicode)?;
                ascii.push_str(if digits.is_empty() { "0" } else { &digits });
            }
            if let Some(exponent) = exponent {
                let (exp_negative, exp_body) = split_sign(exponent);
                if exp_body.is_empty() {
                    return None;
                }
                ascii.push('e');
                if exp_negative {
                    ascii.push('-');
                }
                ascii.push_str(&digit_run(exp_body, unicode)?);
            }
            ascii.parse::<f64>().ok()?
        }
    };
    Some(if negative { -magnitude } else { magnitude })
}

/// Python's `float(text)`.
pub(crate) fn py_float(text: &str) -> Option<f64> {
    float_core(text.trim(), true)
}

/// Pydantic's lax `float` from a string: like `float` but ASCII digits only,
/// and the surrounding whitespace is Unicode whitespace.
pub(crate) fn pydantic_float(text: &str) -> Option<f64> {
    float_core(text.trim(), false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ints_follow_python() {
        assert_eq!(py_int(" 1_000 ").unwrap().to_i64(), Some(1000));
        assert_eq!(py_int("\u{ff11}\u{ff12}").unwrap().to_i64(), Some(12));
        assert_eq!(py_int("\u{663}").unwrap().to_i64(), Some(3));
        assert_eq!(py_int("-0").unwrap().to_string(), "0");
        assert_eq!(
            py_int("99999999999999999999").unwrap().to_string(),
            "99999999999999999999"
        );
        for bad in [
            "", " ", "1__0", "_1", "1_", "5.0", "1e3", "0x10", "+-1", "5\u{1f}x",
        ] {
            assert!(py_int(bad).is_none(), "{bad:?}");
        }
    }

    #[test]
    fn pydantic_ints_take_whole_fractions_and_ascii_only() {
        assert_eq!(pydantic_int("5.00").unwrap().to_i64(), Some(5));
        assert_eq!(pydantic_int("1_0.0").unwrap().to_i64(), Some(10));
        for bad in [
            "5.5", "5.", "5.0_0", "1e3", "\u{ff11}", "\u{663}", "5\u{1f}",
        ] {
            assert!(pydantic_int(bad).is_none(), "{bad:?}");
        }
        assert_eq!(pydantic_int("\u{2003}5\u{2003}").unwrap().to_i64(), Some(5));
    }

    #[test]
    fn floats_follow_python() {
        assert_eq!(py_float("1_5.5"), Some(15.5));
        assert_eq!(py_float("5."), Some(5.0));
        assert_eq!(py_float(".5"), Some(0.5));
        assert_eq!(py_float("1.0e1_0"), Some(1e10));
        assert_eq!(py_float("\u{ff11}"), Some(1.0));
        assert_eq!(py_float("-Infinity"), Some(f64::NEG_INFINITY));
        assert!(py_float("NaN").unwrap().is_nan());
        assert_eq!(py_float("1e400"), Some(f64::INFINITY));
        assert!(py_float("-0").unwrap().is_sign_negative());
        for bad in ["", ".", "e5", "1e", "1__0", "0x10", "5\u{1f}"] {
            assert!(py_float(bad).is_none(), "{bad:?}");
        }
        assert!(pydantic_float("\u{ff11}").is_none());
    }
}
