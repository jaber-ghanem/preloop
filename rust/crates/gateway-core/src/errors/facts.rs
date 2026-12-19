//! The facts the classifier reads from a failure.
//!
//! Python decides from a live exception object. A port cannot hold one, so
//! the facts it reads are named here and filled in by whoever calls: the
//! provider adapters, or the corpus replay (see
//! `docs/architecture/gateway-migration/error-corpus.md`).

use crate::pynum::py_int;
use crate::pystr::py_strip;

/// An attribute value as Python's `getattr` could return it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Attr {
    /// An integer (a status).
    Int(i64),
    /// A string.
    Str(String),
}

impl Attr {
    /// Python truthiness: zero and the empty string are false.
    #[must_use]
    pub fn truthy(&self) -> bool {
        match self {
            Self::Int(n) => *n != 0,
            Self::Str(s) => !s.is_empty(),
        }
    }

    /// `str(value)`.
    #[must_use]
    pub fn render(&self) -> String {
        match self {
            Self::Int(n) => n.to_string(),
            Self::Str(s) => s.clone(),
        }
    }

    fn as_status(&self) -> Option<u16> {
        let n = match self {
            Self::Int(n) => *n,
            Self::Str(s) => py_int(s)?.to_i64()?,
        };
        u16::try_from(n).ok().filter(|n| (100..=599).contains(n))
    }
}

/// The builtin or library class an exception derives from.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Base {
    /// `Exception`.
    #[default]
    Exception,
    /// `TypeError`.
    TypeError,
    /// `ValueError`.
    ValueError,
    /// `ConnectionError`.
    ConnectionError,
    /// `TimeoutError`.
    TimeoutError,
    /// `urllib.error.URLError`.
    UrlError,
    /// `httpx.TransportError`.
    HttpxTransport,
}

/// Everything the classifier reads from one failure.
#[derive(Debug, Clone, Default)]
pub struct ErrorFacts {
    /// Derived class names, most derived first; the first is the type name.
    pub mro: Vec<String>,
    /// Module of the derived classes.
    pub module: String,
    /// The builtin or library base.
    pub base: Base,
    /// `str(exc)`.
    pub rendered: String,
    /// `status_code`.
    pub status_code: Option<Attr>,
    /// `status`.
    pub status: Option<Attr>,
    /// `code`.
    pub code: Option<Attr>,
    /// `message`.
    pub message: Option<Attr>,
    /// `type`.
    pub type_: Option<Attr>,
    /// `error_type`.
    pub error_type: Option<Attr>,
    /// `body`.
    pub body: Option<Attr>,
    /// `litellm_debug_info`.
    pub litellm_debug_info: Option<Attr>,
    /// `error_class`, when the exception was already mapped.
    pub error_class: Option<String>,
    /// `terminal`.
    pub terminal: bool,
    /// `retry_after_seconds`, when the exception carries one.
    pub retry_after_seconds_attr: Option<i64>,
    /// The `Retry-After` response header.
    pub retry_after_header: Option<String>,
    /// Function names the exception was raised through, outermost first.
    pub frames: Vec<String>,
    /// `__cause__`.
    pub cause: Option<Box<ErrorFacts>>,
    /// `__context__`.
    pub context: Option<Box<ErrorFacts>>,
}

impl ErrorFacts {
    /// `_exception_text`: type name, `str(exc)` and the descriptive
    /// attributes, joined and lower-cased.
    #[must_use]
    pub fn text(&self) -> String {
        let mut parts = vec![
            self.mro.first().cloned().unwrap_or_default(),
            self.rendered.clone(),
        ];
        for attr in [
            &self.message,
            &self.type_,
            &self.error_type,
            &self.code,
            &self.body,
            &self.litellm_debug_info,
        ] {
            if let Some(value) = attr.as_ref().filter(|v| v.truthy()) {
                parts.push(value.render());
            }
        }
        parts.join(" ").to_lowercase()
    }

    /// `_status_code`: an HTTP status in 100..=599, from `status_code`,
    /// then `status`, then `code`.
    #[must_use]
    pub fn status(&self) -> Option<u16> {
        let raw = match &self.status_code {
            Some(a) if a.truthy() => Some(a),
            _ => self.status.as_ref(),
        };
        raw.or(self.code.as_ref()).and_then(Attr::as_status)
    }

    /// `_retry_after_seconds`: the header as whole non-negative seconds.
    #[must_use]
    pub fn retry_after_seconds(&self) -> Option<i64> {
        // `int(str(raw).strip())`: `str.strip`, then `int()`, which accepts
        // underscores and other scripts' digits and has no size limit. A value
        // above `i64` is held at the maximum.
        let seconds = py_int(py_strip(self.retry_after_header.as_ref()?))?;
        (!seconds.is_negative()).then(|| seconds.saturating_i64())
    }

    /// `_mro_contains`: any derived class name contains `fragment`.
    #[must_use]
    pub fn mro_contains(&self, fragment: &str) -> bool {
        self.mro.iter().any(|name| name.contains(fragment))
    }

    /// `_is_connection_exception`: a transport failure with no HTTP response.
    #[must_use]
    pub fn is_connection_exception(&self) -> bool {
        matches!(
            self.base,
            Base::ConnectionError | Base::TimeoutError | Base::UrlError | Base::HttpxTransport
        ) || self
            .mro
            .iter()
            .any(|n| n.contains("APIConnectionError") || n.contains("APITimeoutError"))
    }
}
