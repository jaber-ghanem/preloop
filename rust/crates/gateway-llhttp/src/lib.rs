//! The HTTP/1 request parser uvicorn uses, in safe Rust: llhttp 9.4.1 (the
//! release httptools 0.8.0 vendors) behind httptools 0.8.0's
//! `HttpRequestParser` and `parse_url`.
//!
//! - `generated.rs` is llhttp 9.4.1's state machine, generated from its
//!   unmodified grammar by `generator/generate.cjs` (from Meta's
//!   `ferroxygen_http1`, MIT, re-pinned to 9.4.1). llhttp's own build of that
//!   revision produces C byte-identical to the `llhttp.c` httptools ships.
//! - `runtime.rs` is llhttp's hand-written C (`http.c`, `api.c` and the
//!   execute wrapper), [`httptools`] the Cython wrapper and [`url`] the
//!   http-parser URL parser behind `parse_url`.
//!
//! The recorded corpus in `backend/tests/fixtures/gateway_llhttp/`, made
//! by driving httptools itself, is replayed against this crate by
//! `tests/llhttp_corpus.rs`.
//!
//! To regenerate `generated.rs` (Node 20 or later):
//!
//! ```text
//! git clone https://github.com/nodejs/llhttp.git /tmp/llhttp
//! git -C /tmp/llhttp checkout --detach 96b15fb3bc00117d2db3df8e87fa6d3e9bcff328  # v9.4.1
//! npm --prefix /tmp/llhttp ci --ignore-scripts
//! node rust/crates/gateway-llhttp/generator/generate.cjs \
//!     --upstream /tmp/llhttp --output rust/crates/gateway-llhttp/src
//! rustfmt --edition 2024 rust/crates/gateway-llhttp/src/generated.rs
//! ```
//!
//! The generator checks the llhttp version, the llparse versions and the
//! SHA-256 of the grammar and of the two C helper files; a different upstream
//! fails generation. A new llhttp release means re-reading `runtime.rs`
//! against its C, re-recording the corpus with the httptools that ships it,
//! and moving the pins together.

#[allow(
    clippy::all,
    clippy::pedantic,
    unreachable_pub,
    missing_docs,
    reason = "generated from the llhttp grammar; kept as the generator writes it"
)]
mod generated;
pub mod httptools;
mod runtime;
pub mod url;

pub use httptools::{
    ErrorKind, FeedError, HttpRequestParser, Leniency, Outcome, Protocol, Raised, View,
};
pub use url::{InvalidUrl, MAX_URL_LENGTH, Url, parse_url};

use runtime::{Callbacks, Parser};
