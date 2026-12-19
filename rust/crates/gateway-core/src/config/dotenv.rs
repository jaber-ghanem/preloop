//! A `.env` reader that follows python-dotenv 1.2.3, the version
//! `pydantic-settings` uses to read `Settings`' `env_file`.
//!
//! [`parse`] is `dotenv.parser.parse_stream` and [`values`] is
//! `dotenv_values(path)`: bindings in file order, with `${NAME}` and
//! `${NAME:-default}` expanded from earlier bindings first, then from the
//! environment. Whitespace is Python's `\s` (`str.isspace`), not ASCII.
//!
//! A line python-dotenv cannot parse is skipped up to its end, as Python does
//! (it also logs a warning there, through the `dotenv.main` logger, which is
//! not reproduced).

use crate::pystr::is_py_space;

/// One `KEY=value` line: the value is `None` for a bare `KEY`.
pub(crate) type Binding = (String, Option<String>);

struct Reader {
    chars: Vec<char>,
    at: usize,
}

/// The regex failed to match where the reader stands.
struct NoMatch;

impl Reader {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.at).copied()
    }

    fn peek_at(&self, offset: usize) -> Option<char> {
        self.chars.get(self.at + offset).copied()
    }

    fn has_next(&self) -> bool {
        self.at < self.chars.len()
    }

    /// Skip characters while `keep` holds; return what was skipped.
    fn take_while(&mut self, keep: impl Fn(char) -> bool) -> String {
        let start = self.at;
        while self.peek().is_some_and(&keep) {
            self.at += 1;
        }
        self.chars[start..self.at].iter().collect()
    }

    /// `[^\S\r\n]*`: whitespace that does not end the line.
    fn skip_inline_space(&mut self) -> usize {
        self.take_while(is_inline_space).chars().count()
    }

    /// `(?:export[^\S\r\n]+)?`
    fn skip_export(&mut self) {
        let word: Vec<char> = "export".chars().collect();
        if self.chars[self.at..].starts_with(&word)
            && self.peek_at(word.len()).is_some_and(is_inline_space)
        {
            self.at += word.len();
            self.skip_inline_space();
        }
    }

    /// `parse_key`: `None` for a comment line.
    fn key(&mut self) -> Result<Option<String>, NoMatch> {
        match self.peek() {
            Some('#') => Ok(None),
            Some('\'') => {
                // '([^']+)'
                let close = self.chars[self.at + 1..]
                    .iter()
                    .position(|&c| c == '\'')
                    .ok_or(NoMatch)?;
                if close == 0 {
                    return Err(NoMatch);
                }
                let key = self.chars[self.at + 1..=self.at + close].iter().collect();
                self.at += close + 2;
                Ok(Some(key))
            }
            _ => {
                // ([^=\#\s]+)
                let key = self.take_while(|c| c != '=' && c != '#' && !is_py_space(c));
                if key.is_empty() {
                    Err(NoMatch)
                } else {
                    Ok(Some(key))
                }
            }
        }
    }

    /// The body of a quoted value, `((?:\\.|[^q\\])*)q`, with the reader on
    /// the opening quote. Returns the raw body.
    fn quoted(&mut self, quote: char) -> Result<String, NoMatch> {
        let mut i = self.at + 1;
        loop {
            match self.chars.get(i) {
                None => return Err(NoMatch),
                Some('\\') => {
                    if i + 1 >= self.chars.len() {
                        return Err(NoMatch);
                    }
                    i += 2;
                }
                Some(&c) if c == quote => break,
                Some(_) => i += 1,
            }
        }
        let body = self.chars[self.at + 1..i].iter().collect();
        self.at = i + 1;
        Ok(body)
    }

    /// `parse_value`.
    fn value(&mut self) -> Result<String, NoMatch> {
        match self.peek() {
            Some('\'') => Ok(unescape(&self.quoted('\'')?, |c| matches!(c, '\\' | '\''))),
            Some('"') => Ok(unescape(&self.quoted('"')?, |c| {
                matches!(
                    c,
                    '\\' | '\'' | '"' | 'a' | 'b' | 'f' | 'n' | 'r' | 't' | 'v'
                )
            })),
            None | Some('\n' | '\r') => Ok(String::new()),
            Some(_) => {
                let part = self.take_while(|c| c != '\r' && c != '\n');
                Ok(rstrip(&cut_comment(&part)).to_owned())
            }
        }
    }

    /// `(?:[^\S\r\n]*#[^\r\n]*)?`: an inline comment, or nothing.
    fn skip_comment(&mut self) {
        let start = self.at;
        self.skip_inline_space();
        if self.peek() == Some('#') {
            self.take_while(|c| c != '\r' && c != '\n');
        } else {
            self.at = start;
        }
    }

    /// `[^\S\r\n]*(?:\r\n|\n|\r|$)`
    fn end_of_line(&mut self) -> Result<(), NoMatch> {
        self.skip_inline_space();
        match self.peek() {
            None => Ok(()),
            Some('\r') => {
                self.at += 1;
                if self.peek() == Some('\n') {
                    self.at += 1;
                }
                Ok(())
            }
            Some('\n') => {
                self.at += 1;
                Ok(())
            }
            Some(_) => Err(NoMatch),
        }
    }

    /// `[^\r\n]*(?:\r|\n|\r\n)?`: the rest of a line that did not parse.
    /// The `\r` alternative comes first, so `\r\n` leaves the `\n`.
    fn skip_rest_of_line(&mut self) {
        self.take_while(|c| c != '\r' && c != '\n');
        if matches!(self.peek(), Some('\r' | '\n')) {
            self.at += 1;
        }
    }

    fn binding(&mut self) -> Result<Option<Binding>, NoMatch> {
        // \s* (newlines included)
        self.take_while(is_py_space);
        if !self.has_next() {
            return Ok(None);
        }
        self.skip_export();
        let key = self.key()?;
        self.skip_inline_space();
        let value = if self.peek() == Some('=') {
            self.at += 1;
            self.skip_inline_space();
            Some(self.value()?)
        } else {
            None
        };
        self.skip_comment();
        self.end_of_line()?;
        Ok(key.map(|key| (key, value)))
    }
}

fn is_inline_space(c: char) -> bool {
    c != '\r' && c != '\n' && is_py_space(c)
}

/// `re.sub(r"\s+#.*", "", part)`: cut at the first run of whitespace that
/// is followed by `#`.
fn cut_comment(part: &str) -> String {
    let chars: Vec<char> = part.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        if is_py_space(chars[i]) {
            let mut end = i;
            while end < chars.len() && is_py_space(chars[end]) {
                end += 1;
            }
            if chars.get(end) == Some(&'#') {
                return chars[..i].iter().collect();
            }
            i = end;
        } else {
            i += 1;
        }
    }
    part.to_owned()
}

/// `str.rstrip()`.
fn rstrip(text: &str) -> &str {
    text.trim_end_matches(is_py_space)
}

/// `decode_escapes`: a backslash followed by one of the `escapable`
/// characters becomes what `unicode-escape` makes of the pair; any other
/// backslash stays as written.
fn unescape(body: &str, escapable: impl Fn(char) -> bool) -> String {
    let mut out = String::with_capacity(body.len());
    let mut chars = body.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\\'
            && let Some(&next) = chars.peek()
            && escapable(next)
        {
            chars.next();
            out.push(match next {
                'a' => '\x07',
                'b' => '\x08',
                'f' => '\x0c',
                'n' => '\n',
                'r' => '\r',
                't' => '\t',
                'v' => '\x0b',
                other => other,
            });
        } else {
            out.push(c);
        }
    }
    out
}

/// `parse_stream`: every binding with a key, in file order. A leading byte
/// order mark is dropped.
pub(crate) fn parse(text: &str) -> Vec<Binding> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let mut reader = Reader {
        chars: text.chars().collect(),
        at: 0,
    };
    let mut bindings = Vec::new();
    while reader.has_next() {
        match reader.binding() {
            Ok(Some(binding)) => bindings.push(binding),
            Ok(None) => {}
            Err(NoMatch) => reader.skip_rest_of_line(),
        }
    }
    bindings
}

/// One `${...}` reference: `\$\{(?P<name>[^\}:]*)(?::-(?P<default>[^\}]*))?\}`.
/// Returns the name, the default and the index just past the match.
fn reference(chars: &[char], at: usize) -> Option<(String, Option<String>, usize)> {
    if chars.get(at) != Some(&'$') || chars.get(at + 1) != Some(&'{') {
        return None;
    }
    let mut i = at + 2;
    while chars.get(i).is_some_and(|&c| c != '}' && c != ':') {
        i += 1;
    }
    let name = chars[at + 2..i].iter().collect();
    match chars.get(i) {
        Some('}') => Some((name, None, i + 1)),
        Some(':') if chars.get(i + 1) == Some(&'-') => {
            let start = i + 2;
            let mut end = start;
            while chars.get(end).is_some_and(|&c| c != '}') {
                end += 1;
            }
            (chars.get(end) == Some(&'}'))
                .then(|| (name, Some(chars[start..end].iter().collect()), end + 1))
        }
        _ => None,
    }
}

/// `resolve_variables(..., override=True)`: expand each value against the
/// bindings before it, then `environ`.
pub(crate) fn values(text: &str, environ: impl Fn(&str) -> Option<String>) -> Vec<Binding> {
    let mut resolved: Vec<Binding> = Vec::new();
    for (name, value) in parse(text) {
        let value = value.map(|value| {
            let chars: Vec<char> = value.chars().collect();
            let mut out = String::new();
            let mut i = 0;
            while i < chars.len() {
                if let Some((var, default, end)) = reference(&chars, i) {
                    let found = match resolved.iter().rev().find(|(k, _)| *k == var) {
                        Some((_, earlier)) => Some(earlier.clone().unwrap_or_default()),
                        None => environ(&var),
                    };
                    out.push_str(&found.unwrap_or_else(|| default.unwrap_or_default()));
                    i = end;
                } else {
                    out.push(chars[i]);
                    i += 1;
                }
            }
            out
        });
        match resolved.iter_mut().find(|(k, _)| *k == name) {
            Some(slot) => slot.1 = value,
            None => resolved.push((name, value)),
        }
    }
    resolved
}

#[cfg(test)]
mod tests {
    use super::*;

    fn one(text: &str) -> Vec<(String, Option<String>)> {
        values(text, |_| None)
    }

    fn pair(k: &str, v: &str) -> (String, Option<String>) {
        (k.to_owned(), Some(v.to_owned()))
    }

    #[test]
    fn version_1_2_3_keeps_a_comment_after_spaced_equals() {
        // python-dotenv 1.2.4 reads this as empty; 1.2.3, which production
        // pins, takes the `#` as the start of an unquoted value.
        assert_eq!(one("A= # note\n"), vec![pair("A", "# note")]);
        assert_eq!(one("A=#x\n"), vec![pair("A", "#x")]);
    }

    #[test]
    fn a_bad_line_is_skipped_to_its_end() {
        assert_eq!(
            one("A=\"x\" y\nB=1\n=c\nD='open\nE=2"),
            vec![pair("B", "1"), pair("E", "2")]
        );
        // `\r\n` after a bad line: only the `\r` goes with it.
        assert_eq!(one("=x\r\nB=1"), vec![pair("B", "1")]);
    }

    #[test]
    fn a_bare_key_is_none_and_hides_an_earlier_value() {
        assert_eq!(
            one("A=1\nA\nB=${A}x"),
            vec![("A".to_owned(), None), pair("B", "x")]
        );
    }

    #[test]
    fn a_trailing_backslash_does_not_close_a_quote() {
        assert_eq!(one("A=\"x\\\""), vec![]);
        assert_eq!(one("A='x\\\\'"), vec![pair("A", "x\\")]);
    }

    #[test]
    fn references_prefer_earlier_lines_then_the_environment() {
        let env = |name: &str| (name == "H").then(|| "env".to_owned());
        assert_eq!(values("H=file\nA=${H}", env)[1], pair("A", "file"));
        assert_eq!(values("A=${H}\nH=file", env)[0], pair("A", "env"));
        assert_eq!(values("A=${H:x}", env)[0], pair("A", "${H:x}"));
        assert_eq!(values("A=${:-d}${}", env)[0], pair("A", "d"));
    }
}
