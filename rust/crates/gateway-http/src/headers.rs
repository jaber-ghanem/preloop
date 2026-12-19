//! Header-value hygiene (T2.3).

/// Longest header value the gateway emits for client-controlled text.
pub const WARNING_HEADER_MAX_LEN: usize = 256;

/// Make an arbitrary string safe to emit as one HTTP header value.
///
/// Ported from `_sanitize_header_value` in
/// `backend/preloop/api/endpoints/openai_gateway.py`. The text can embed
/// client-controlled input (a model spelling) and model names that contain
/// anything, so three hazards are neutralised: CR and LF would split the
/// header, a non-latin-1 character would fail encoding and turn a success
/// into a 500, and an unbounded value could pass a proxy's limit. CR and LF
/// become a space each, every non-ASCII character becomes one `?`, and a
/// value longer than `max_len` is cut to `max_len - 3` plus `...`.
#[must_use]
pub fn sanitize_header_value(value: &str, max_len: usize) -> String {
    let cleaned: String = value
        .chars()
        .map(|c| match c {
            '\r' | '\n' => ' ',
            c if c.is_ascii() => c,
            _ => '?',
        })
        .collect();
    if cleaned.len() > max_len {
        // Python slices `cleaned[: max_len - 3]`. A cap under three makes that
        // index negative, which drops that many characters from the end
        // instead of keeping none; no caller passes one, but the port agrees.
        let keep = match max_len.checked_sub(3) {
            Some(keep) => keep,
            None => cleaned.len().saturating_sub(3 - max_len),
        };
        format!("{}...", &cleaned[..keep])
    } else {
        cleaned
    }
}

#[cfg(test)]
mod tests {
    use super::{WARNING_HEADER_MAX_LEN, sanitize_header_value};

    #[test]
    fn line_breaks_become_spaces() {
        assert_eq!(sanitize_header_value("a\r\nb", 256), "a  b");
    }

    #[test]
    fn long_values_are_cut_with_an_ellipsis() {
        let out = sanitize_header_value(&"a".repeat(300), WARNING_HEADER_MAX_LEN);
        assert_eq!(out.len(), WARNING_HEADER_MAX_LEN);
        assert!(out.ends_with("..."));
    }
}
