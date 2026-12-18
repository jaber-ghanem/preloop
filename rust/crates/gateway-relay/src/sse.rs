//! Incremental `text/event-stream` parser and encoder.
//!
//! Semantics follow `backend/tests/gateway_golden/sse.py::parse_sse`, the
//! parser the wire corpus is recorded with:
//!
//! - records are separated by a blank line; lines end at `\n` and a trailing
//!   `\r` is dropped (a lone `\r` is not a separator);
//! - lines starting with `:` (keepalives), and `id:`/`retry:` fields, carry no
//!   gateway contract and are dropped;
//! - one leading space after the colon is removed from a value;
//! - several `data:` lines join with `\n`; the last `event:` wins;
//! - a record with no `data:` line yields no frame;
//! - a stream that ends without a final blank line still delivers its last
//!   record ([`SseParser::finish`]).
//!
//! The parser never holds more than `max_frame_bytes` of one record, so a
//! hostile or broken upstream cannot grow it without bound.

use std::fmt;

/// The data of the `OpenAI` Chat and Responses terminal frame (`"[DONE]"`).
pub const DONE: &str = "[DONE]";

/// The event name that ends an Anthropic stream.
pub const MESSAGE_STOP: &str = "message_stop";

/// Default bound on one record, in bytes (an upstream tool-call frame can be
/// large, but nothing legitimate approaches this).
pub const DEFAULT_MAX_FRAME_BYTES: usize = 4 * 1024 * 1024;

/// One blank-line delimited record that carried data.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SseFrame {
    /// The `event:` field, or `None` for an anonymous frame.
    pub event: Option<String>,
    /// The `data:` lines joined with `\n`, verbatim (JSON is the caller's).
    pub data: String,
}

impl SseFrame {
    /// Whether this is the OpenAI-style `[DONE]` terminal frame.
    #[must_use]
    pub fn is_done(&self) -> bool {
        self.data == DONE
    }

    /// Encode as it appears on the wire, as `SseFrame.encode` does.
    #[must_use]
    pub fn encode(&self) -> String {
        let mut out = String::new();
        if let Some(event) = self.event.as_deref().filter(|e| !e.is_empty()) {
            out.push_str("event: ");
            out.push_str(event);
            out.push('\n');
        }
        for line in self.data.split('\n') {
            out.push_str("data: ");
            out.push_str(line);
            out.push('\n');
        }
        out.push('\n');
        out
    }
}

/// Why parsing stopped.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SseError {
    /// One record exceeded the parser's bound.
    FrameTooLarge {
        /// The configured bound.
        limit: usize,
    },
    /// A line was not UTF-8.
    InvalidUtf8,
}

impl fmt::Display for SseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::FrameTooLarge { limit } => write!(f, "SSE record exceeds {limit} bytes"),
            Self::InvalidUtf8 => f.write_str("SSE line is not valid UTF-8"),
        }
    }
}

impl std::error::Error for SseError {}

/// Incremental parser: feed it chunks split anywhere.
#[derive(Debug)]
pub struct SseParser {
    max_frame_bytes: usize,
    /// Bytes of the line in progress (no `\n` seen yet).
    line: Vec<u8>,
    event: Option<String>,
    data: Vec<String>,
    saw_data: bool,
    /// Bytes held for the current record, lines included.
    record_bytes: usize,
}

impl Default for SseParser {
    fn default() -> Self {
        Self::new(DEFAULT_MAX_FRAME_BYTES)
    }
}

impl SseParser {
    /// A parser that refuses records larger than `max_frame_bytes`.
    #[must_use]
    pub fn new(max_frame_bytes: usize) -> Self {
        Self {
            max_frame_bytes,
            line: Vec::new(),
            event: None,
            data: Vec::new(),
            saw_data: false,
            record_bytes: 0,
        }
    }

    /// Feed a chunk; returns the frames it completed, in order.
    ///
    /// # Errors
    /// [`SseError`] on an oversized record or a non-UTF-8 line. The parser is
    /// reset, so the caller decides whether to abort the stream.
    pub fn push(&mut self, chunk: &[u8]) -> Result<Vec<SseFrame>, SseError> {
        let mut frames = Vec::new();
        let mut rest = chunk;
        while let Some(at) = rest.iter().position(|&b| b == b'\n') {
            let (head, tail) = rest.split_at(at);
            rest = &tail[1..];
            self.extend_line(head)?;
            let line = std::mem::take(&mut self.line);
            if let Some(frame) = self.finish_line(&line)? {
                frames.push(frame);
            }
        }
        self.extend_line(rest)?;
        Ok(frames)
    }

    /// End of stream: process an unterminated last line and flush the record.
    ///
    /// # Errors
    /// [`SseError::InvalidUtf8`] if that last line is not UTF-8.
    pub fn finish(&mut self) -> Result<Option<SseFrame>, SseError> {
        let line = std::mem::take(&mut self.line);
        if !line.is_empty()
            && let Some(frame) = self.finish_line(&line)?
        {
            return Ok(Some(frame));
        }
        Ok(self.flush())
    }

    fn extend_line(&mut self, bytes: &[u8]) -> Result<(), SseError> {
        self.record_bytes += bytes.len();
        if self.record_bytes > self.max_frame_bytes {
            let limit = self.max_frame_bytes;
            self.reset();
            return Err(SseError::FrameTooLarge { limit });
        }
        self.line.extend_from_slice(bytes);
        Ok(())
    }

    fn reset(&mut self) {
        self.line.clear();
        self.event = None;
        self.data.clear();
        self.saw_data = false;
        self.record_bytes = 0;
    }

    fn flush(&mut self) -> Option<SseFrame> {
        let frame = self.saw_data.then(|| SseFrame {
            event: self.event.take(),
            data: self.data.join("\n"),
        });
        self.reset();
        frame
    }

    fn finish_line(&mut self, raw: &[u8]) -> Result<Option<SseFrame>, SseError> {
        let raw = raw.strip_suffix(b"\r").unwrap_or(raw);
        let Ok(line) = std::str::from_utf8(raw) else {
            self.reset();
            return Err(SseError::InvalidUtf8);
        };
        if line.is_empty() {
            return Ok(self.flush());
        }
        if line.starts_with(':') {
            return Ok(None);
        }
        let (field, value) = line.split_once(':').unwrap_or((line, ""));
        let value = value.strip_prefix(' ').unwrap_or(value);
        match field {
            "data" => {
                self.data.push(value.to_owned());
                self.saw_data = true;
            }
            "event" => self.event = Some(value.to_owned()),
            _ => {}
        }
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::{SseError, SseFrame, SseParser};

    fn parse_all(chunks: &[&[u8]]) -> Vec<SseFrame> {
        let mut parser = SseParser::default();
        let mut frames = Vec::new();
        for chunk in chunks {
            frames.extend(parser.push(chunk).unwrap());
        }
        frames.extend(parser.finish().unwrap());
        frames
    }

    fn frame(event: Option<&str>, data: &str) -> SseFrame {
        SseFrame {
            event: event.map(str::to_owned),
            data: data.to_owned(),
        }
    }

    #[test]
    fn named_and_anonymous_frames() {
        let got = parse_all(&[b"event: a\ndata: {\"x\":1}\n\ndata: [DONE]\n\n"]);
        assert_eq!(got, [frame(Some("a"), "{\"x\":1}"), frame(None, "[DONE]")]);
        assert!(got[1].is_done());
    }

    #[test]
    fn keepalives_id_and_retry_are_dropped() {
        let got = parse_all(&[b": ping\n\nid: 7\nretry: 5\ndata: x\n\n"]);
        assert_eq!(got, [frame(None, "x")]);
    }

    #[test]
    fn record_without_data_yields_nothing() {
        assert_eq!(parse_all(&[b"event: only\n\n"]).len(), 0);
    }

    #[test]
    fn multiline_data_joins_with_newline() {
        assert_eq!(
            parse_all(&[b"data: a\ndata: b\ndata\n\n"]),
            [frame(None, "a\nb\n")]
        );
    }

    #[test]
    fn crlf_is_accepted_and_lone_cr_is_not_a_separator() {
        assert_eq!(
            parse_all(&[b"data: a\r\n\r\ndata: b\rc\n\n"]),
            [frame(None, "a"), frame(None, "b\rc")]
        );
    }

    #[test]
    fn only_one_leading_space_is_stripped() {
        assert_eq!(parse_all(&[b"data:  two\n\n"]), [frame(None, " two")]);
    }

    #[test]
    fn last_record_without_blank_line_is_delivered() {
        assert_eq!(parse_all(&[b"data: tail"]), [frame(None, "tail")]);
    }

    #[test]
    fn every_split_point_gives_the_same_frames() {
        let body = "event: m\ndata: h\u{e9}llo \u{1f600}\n\r\n: k\ndata: b\n\n".as_bytes();
        let whole = parse_all(&[body]);
        for cut in 0..=body.len() {
            assert_eq!(
                parse_all(&[&body[..cut], &body[cut..]]),
                whole,
                "cut at {cut}"
            );
        }
        let bytes: Vec<&[u8]> = body.chunks(1).collect();
        assert_eq!(parse_all(&bytes), whole);
    }

    #[test]
    fn oversized_record_is_refused_not_buffered() {
        let mut parser = SseParser::new(16);
        let err = parser.push(&[b'a'; 17]).unwrap_err();
        assert_eq!(err, SseError::FrameTooLarge { limit: 16 });
        // reset: the parser is usable again
        assert_eq!(parser.push(b"data: ok\n\n").unwrap(), [frame(None, "ok")]);
    }

    #[test]
    fn invalid_utf8_line_is_an_error() {
        let mut parser = SseParser::default();
        assert_eq!(
            parser.push(b"data: \xff\n").unwrap_err(),
            SseError::InvalidUtf8
        );
    }

    #[test]
    fn encode_matches_the_reference() {
        assert_eq!(
            frame(Some("e"), "a\nb").encode(),
            "event: e\ndata: a\ndata: b\n\n"
        );
        assert_eq!(frame(None, "[DONE]").encode(), "data: [DONE]\n\n");
    }
}
