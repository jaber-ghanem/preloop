//! `httptools.HttpRequestParser` (httptools 0.8.0, `parser/parser.pyx`) over
//! the llhttp port: which callbacks it registers, how it joins header
//! fragments into `on_header(name, value)`, and which exception
//! `feed_data` raises for each llhttp error.

use std::ops::Range;

use crate::generated::{Error, Event, ParserType, flags, lenient_flags};
use crate::runtime::{Callbacks, Parser};

/// A callback of the protocol raised. httptools keeps the exception as
/// context; only the parser error it causes is visible.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Raised;

/// What a protocol callback returns: `Err` where the Python method raises.
pub type Outcome = Result<(), Raised>;

/// The protocol methods uvicorn's `HttpToolsProtocol` defines, which are
/// the ones httptools calls. httptools registers `on_chunk_header` and
/// `on_chunk_complete` itself; uvicorn defines neither.
///
/// # Errors
///
/// Each method returns [`Raised`] where the Python method would raise;
/// `feed_data` then fails as httptools does.
#[allow(
    clippy::missing_errors_doc,
    reason = "the trait documents its errors once, above"
)]
pub trait Protocol {
    /// `on_message_begin()`.
    fn on_message_begin(&mut self, parser: &View<'_>) -> Outcome;
    /// `on_url(url)`, once per fragment.
    fn on_url(&mut self, parser: &View<'_>, url: &[u8]) -> Outcome;
    /// `on_header(name, value)`, each header once, fragments joined.
    fn on_header(&mut self, parser: &View<'_>, name: Vec<u8>, value: Vec<u8>) -> Outcome;
    /// `on_headers_complete()`.
    fn on_headers_complete(&mut self, parser: &View<'_>) -> Outcome;
    /// `on_body(body)`.
    fn on_body(&mut self, parser: &View<'_>, body: &[u8]) -> Outcome;
    /// `on_message_complete()`.
    fn on_message_complete(&mut self, parser: &View<'_>) -> Outcome;
}

/// What a callback can ask of the parser, as uvicorn does through
/// `self.parser`.
pub struct View<'a>(&'a Parser);

impl View<'_> {
    /// `get_http_version()`: `"{major}.{minor}"`.
    #[must_use]
    pub fn get_http_version(&self) -> String {
        format!("{}.{}", self.0.http_major, self.0.http_minor)
    }

    /// `get_method()`: llhttp's method name.
    #[must_use]
    pub fn get_method(&self) -> &'static str {
        self.0.method_name()
    }

    /// `should_upgrade()`.
    #[must_use]
    pub const fn should_upgrade(&self) -> bool {
        self.0.upgrade != 0
    }

    /// `should_keep_alive()`.
    #[must_use]
    pub const fn should_keep_alive(&self) -> bool {
        self.0.should_keep_alive()
    }
}

/// The exception classes in `httptools.parser.errors`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ErrorKind {
    /// `HttpParserError`.
    Parser,
    /// `HttpParserCallbackError`.
    Callback,
    /// `HttpParserInvalidStatusError`.
    InvalidStatus,
    /// `HttpParserInvalidMethodError`.
    InvalidMethod,
    /// `HttpParserInvalidURLError`.
    InvalidUrl,
}

impl ErrorKind {
    /// The class name.
    #[must_use]
    pub const fn name(self) -> &'static str {
        match self {
            Self::Parser => "HttpParserError",
            Self::Callback => "HttpParserCallbackError",
            Self::InvalidStatus => "HttpParserInvalidStatusError",
            Self::InvalidMethod => "HttpParserInvalidMethodError",
            Self::InvalidUrl => "HttpParserInvalidURLError",
        }
    }
}

/// What `feed_data` raises.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FeedError {
    /// `HttpParserUpgrade(offset)`: the bytes from `offset` on belong to the
    /// upgraded protocol.
    Upgrade(usize),
    /// An `HttpParserError` (or subclass) with llhttp's reason.
    Error(ErrorKind, String),
}

/// The leniencies `set_dangerous_leniencies` can turn on.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Leniency {
    /// `lenient_headers`.
    Headers,
    /// `lenient_chunked_length`.
    ChunkedLength,
    /// `lenient_keep_alive`.
    KeepAlive,
    /// `lenient_transfer_encoding`.
    TransferEncoding,
    /// `lenient_version`.
    Version,
    /// `lenient_data_after_close`.
    DataAfterClose,
    /// `lenient_optional_lf_after_cr`.
    OptionalLfAfterCr,
    /// `lenient_optional_cr_before_lf`.
    OptionalCrBeforeLf,
    /// `lenient_optional_crlf_after_chunk`.
    OptionalCrlfAfterChunk,
    /// `lenient_spaces_after_chunk_size`.
    SpacesAfterChunkSize,
}

impl Leniency {
    const fn flag(self) -> u16 {
        match self {
            Self::Headers => lenient_flags::HEADERS,
            Self::ChunkedLength => lenient_flags::CHUNKED_LENGTH,
            Self::KeepAlive => lenient_flags::KEEP_ALIVE,
            Self::TransferEncoding => lenient_flags::TRANSFER_ENCODING,
            Self::Version => lenient_flags::VERSION,
            Self::DataAfterClose => lenient_flags::DATA_AFTER_CLOSE,
            Self::OptionalLfAfterCr => lenient_flags::OPTIONAL_LF_AFTER_CR,
            Self::OptionalCrBeforeLf => lenient_flags::OPTIONAL_CR_BEFORE_LF,
            Self::OptionalCrlfAfterChunk => lenient_flags::OPTIONAL_CRLF_AFTER_CHUNK,
            Self::SpacesAfterChunkSize => lenient_flags::SPACES_AFTER_CHUNK_SIZE,
        }
    }
}

/// `httptools.HttpRequestParser`.
#[derive(Debug)]
pub struct HttpRequestParser {
    parser: Parser,
    current_header_name: Option<Vec<u8>>,
    current_header_value: Option<Vec<u8>>,
}

impl Default for HttpRequestParser {
    fn default() -> Self {
        Self::new()
    }
}

impl HttpRequestParser {
    /// A parser for requests (`HTTP_REQUEST`).
    #[must_use]
    pub const fn new() -> Self {
        Self {
            parser: Parser::new(ParserType::Request),
            current_header_name: None,
            current_header_value: None,
        }
    }

    /// `set_dangerous_leniencies(**{leniency: enabled})`.
    pub const fn set_dangerous_leniency(&mut self, leniency: Leniency, enabled: bool) {
        self.parser.set_lenient(leniency.flag(), enabled);
    }

    /// The parser's state, as callbacks see it.
    #[must_use]
    pub const fn view(&self) -> View<'_> {
        View(&self.parser)
    }

    /// `feed_data(data)`.
    ///
    /// # Errors
    ///
    /// What `feed_data` raises: [`FeedError::Upgrade`] when llhttp paused for
    /// an upgrade (the parser is resumed, as httptools does), otherwise the
    /// parser error for llhttp's error number, with its reason.
    pub fn feed_data<P: Protocol + ?Sized>(
        &mut self,
        data: &[u8],
        protocol: &mut P,
    ) -> Result<(), FeedError> {
        let mut bridge = Bridge {
            input: data,
            protocol,
            name: &mut self.current_header_name,
            value: &mut self.current_header_value,
        };
        let err = self.parser.execute(data, &mut bridge);
        if self.parser.upgrade == 1 && err == Error::PAUSED_UPGRADE {
            let offset = self.parser.error_pos;
            self.parser.resume_after_upgrade();
            return Err(FeedError::Upgrade(offset));
        }
        if err == Error::OK {
            return Ok(());
        }
        // `parser_error_from_errno(parser, parser.error)`.
        let errno = self.parser.error;
        let kind = if [
            Error::CB_MESSAGE_BEGIN,
            Error::CB_HEADERS_COMPLETE,
            Error::CB_MESSAGE_COMPLETE,
            Error::CB_CHUNK_HEADER,
            Error::CB_CHUNK_COMPLETE,
            Error::USER,
        ]
        .contains(&errno)
        {
            ErrorKind::Callback
        } else if errno == Error::INVALID_STATUS {
            ErrorKind::InvalidStatus
        } else if errno == Error::INVALID_METHOD {
            ErrorKind::InvalidMethod
        } else if errno == Error::INVALID_URL {
            ErrorKind::InvalidUrl
        } else {
            ErrorKind::Parser
        };
        Err(FeedError::Error(kind, self.parser.reason.to_owned()))
    }

    /// llhttp's error number after a failed `feed_data`, for tests.
    #[must_use]
    pub fn errno_name(&self) -> &'static str {
        self.parser.error.name()
    }

    /// Whether the connection asked for an upgrade (`F_UPGRADE`), for tests.
    #[must_use]
    pub const fn upgrade_flag(&self) -> bool {
        self.parser.flags & flags::UPGRADE != 0
    }
}

/// The C callbacks httptools installs, as llhttp calls them.
struct Bridge<'a, P: ?Sized> {
    input: &'a [u8],
    protocol: &'a mut P,
    name: &'a mut Option<Vec<u8>>,
    value: &'a mut Option<Vec<u8>>,
}

impl<P: Protocol + ?Sized> Bridge<'_, P> {
    /// `_maybe_call_on_header`.
    fn maybe_call_on_header(&mut self, parser: &Parser) -> Outcome {
        if let Some(value) = self.value.take() {
            let name = self.name.take().unwrap_or_default();
            self.protocol.on_header(&View(parser), name, value)?;
        }
        Ok(())
    }

    /// A span callback's failure: httptools sets the reason and returns
    /// `HPE_USER` itself.
    fn span_failed(parser: &mut Parser, reason: &'static str) -> i32 {
        parser.reason = reason;
        Error::USER.0
    }
}

impl<P: Protocol + ?Sized> Callbacks for Bridge<'_, P> {
    fn on_event(&mut self, parser: &mut Parser, event: Event, range: Range<usize>) -> i32 {
        let bytes = &self.input[range];
        match event {
            Event::MessageBegin => {
                if self.protocol.on_message_begin(&View(parser)).is_err() {
                    return -1;
                }
                0
            }
            Event::Url => {
                if self.protocol.on_url(&View(parser), bytes).is_err() {
                    return Self::span_failed(parser, "`on_url` callback error");
                }
                0
            }
            Event::HeaderField => {
                if self.maybe_call_on_header(parser).is_err() {
                    return Self::span_failed(parser, "`on_header_field` callback error");
                }
                self.name
                    .get_or_insert_with(Vec::new)
                    .extend_from_slice(bytes);
                0
            }
            Event::HeaderValue => {
                self.value
                    .get_or_insert_with(Vec::new)
                    .extend_from_slice(bytes);
                0
            }
            Event::HeadersComplete => {
                if self.maybe_call_on_header(parser).is_err()
                    || self.protocol.on_headers_complete(&View(parser)).is_err()
                {
                    return -1;
                }
                i32::from(parser.upgrade != 0)
            }
            Event::Body => {
                if self.protocol.on_body(&View(parser), bytes).is_err() {
                    return Self::span_failed(parser, "`on_body` callback error");
                }
                0
            }
            Event::MessageComplete => {
                if self.protocol.on_message_complete(&View(parser)).is_err() {
                    return -1;
                }
                0
            }
            Event::ChunkHeader => {
                // `raise HttpParserError('invalid headers state')`.
                if self.value.is_some() || self.name.is_some() {
                    return -1;
                }
                0
            }
            Event::ChunkComplete => {
                if self.maybe_call_on_header(parser).is_err() {
                    return -1;
                }
                0
            }
            // httptools leaves the other settings NULL.
            _ => 0,
        }
    }
}
