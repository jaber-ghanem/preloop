/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE-META file in the root directory of this crate.
 *
 * Derived from llhttp, Copyright (c) 2018 Fedor Indutny, licensed under the
 * MIT license found in LICENSE-LLHTTP in the root directory of this crate.
 */

//! llhttp 9.4.1's hand-written C: `src/native/http.c` (the decisions the
//! grammar calls out to) and the lifecycle in `src/native/api.c` plus the
//! `llhttp__internal_execute` wrapper llparse generates. Taken from
//! `ferroxygen_http1` 0.1.0 (`src/llhttp/runtime.rs`, written against 9.4.4,
//! whose two C files are byte-identical to 9.4.1's: SHA-256 `a1f2b231…` and
//! `0f859020…`, pinned in the generator), checked line by line against the
//! 9.4.1 sources. Changed for Preloop: the `llhttp_set_lenient_*` setters and
//! `llhttp_get_error_pos` are added.

use std::ops::Range;

use super::generated::{
    Error, Event, ParserType, ROOT_STATE, State, finish, flags, lenient_flags, methods,
};

/// Receives parser events. Each returns an llhttp callback code; a span
/// callback (URL, header field or value, body...) returning -1 becomes
/// `HPE_USER` with llhttp's "Span callback error in ..." reason, as
/// `SPAN_CALLBACK_MAYBE` does. An event without a handler returns 0, as a
/// null entry in `llhttp_settings_t` does.
pub(crate) trait Callbacks {
    fn on_event(&mut self, parser: &mut Parser, event: Event, range: Range<usize>) -> i32;
}

/// `llhttp_t`.
#[derive(Debug)]
#[allow(
    clippy::struct_field_names,
    reason = "llhttp's field names, kept for the line-by-line port"
)]
pub(crate) struct Parser {
    pub(crate) content_length: u64,
    pub(crate) parser_type: u8,
    pub(crate) method: u8,
    pub(crate) http_major: u8,
    pub(crate) http_minor: u8,
    pub(super) header_state: u8,
    pub(crate) lenient_flags: u16,
    pub(crate) upgrade: u8,
    pub(super) finish_state: u8,
    pub(crate) flags: u16,
    pub(crate) status_code: u16,
    pub(super) initial_message_completed: u8,
    pub(crate) error: Error,
    pub(crate) reason: &'static str,
    /// `error_pos`, as an offset into the input of the `execute` that set it.
    pub(crate) error_pos: usize,
    pub(super) state: State,
    pub(super) sequence_index: usize,
    pub(super) span_start: usize,
    pub(super) span_callback: Option<Event>,
}

impl Parser {
    /// `llhttp_init`: `llhttp__internal_init` zeroes everything, then the type
    /// is set.
    pub(crate) const fn new(parser_type: ParserType) -> Self {
        Self {
            content_length: 0,
            parser_type: parser_type as u8,
            method: 0,
            http_major: 0,
            http_minor: 0,
            header_state: 0,
            lenient_flags: 0,
            upgrade: 0,
            finish_state: finish::SAFE,
            flags: 0,
            status_code: 0,
            initial_message_completed: 0,
            error: Error::OK,
            reason: "",
            error_pos: 0,
            state: ROOT_STATE,
            sequence_index: 0,
            span_start: 0,
            span_callback: None,
        }
    }

    /// `llhttp_execute`, which is `llhttp__internal_execute`: lingering
    /// errors return at once; an open span restarts at the new input and is
    /// flushed at its end.
    pub(crate) fn execute<C: Callbacks + ?Sized>(
        &mut self,
        input: &[u8],
        callbacks: &mut C,
    ) -> Error {
        if self.error != Error::OK {
            return self.error;
        }
        if self.span_callback.is_some() {
            self.span_start = 0;
        }
        if !self.consume_without_transition(input.len())
            && let Err(consumed) = self.run(input, callbacks)
        {
            self.error_pos = consumed;
            return self.error;
        }
        if let Some(event) = self.span_callback {
            let error = self.span(callbacks, event, self.span_start..input.len());
            if error != 0 {
                self.error = Error(error);
                self.error_pos = input.len();
                return self.error;
            }
        }
        Error::OK
    }

    /// `SPAN_CALLBACK_MAYBE`.
    pub(super) fn span<F: Callbacks + ?Sized>(
        &mut self,
        callback: &mut F,
        event: Event,
        range: Range<usize>,
    ) -> i32 {
        let result = callback.on_event(self, event, range);
        if result == -1 {
            self.reason = event.span_error_reason();
            Error::USER.0
        } else {
            result
        }
    }

    /// `llhttp_resume_after_upgrade`.
    pub(crate) fn resume_after_upgrade(&mut self) {
        if self.error == Error::PAUSED_UPGRADE {
            self.error = Error::OK;
        }
    }

    /// `llhttp_set_lenient_*`.
    pub(crate) const fn set_lenient(&mut self, flag: u16, enabled: bool) {
        if enabled {
            self.lenient_flags |= flag;
        } else {
            self.lenient_flags &= !flag;
        }
    }

    /// `llhttp_message_needs_eof`.
    pub(crate) const fn message_needs_eof(&self) -> bool {
        if self.parser_type == ParserType::Request as u8 {
            return false;
        }
        if self.status_code / 100 == 1
            || self.status_code == 204
            || self.status_code == 304
            || self.flags & flags::SKIPBODY != 0
        {
            return false;
        }
        if self.flags & flags::TRANSFER_ENCODING != 0 && self.flags & flags::CHUNKED == 0 {
            return true;
        }
        self.flags & (flags::CHUNKED | flags::CONTENT_LENGTH) == 0
    }

    /// `llhttp_should_keep_alive`.
    pub(crate) const fn should_keep_alive(&self) -> bool {
        if self.http_major > 0 && self.http_minor > 0 {
            if self.flags & flags::CONNECTION_CLOSE != 0 {
                return false;
            }
        } else if self.flags & flags::CONNECTION_KEEP_ALIVE == 0 {
            return false;
        }
        !self.message_needs_eof()
    }

    /// `llhttp__before_headers_complete`.
    pub(super) fn before_headers_complete(&mut self) -> i32 {
        self.upgrade = u8::from(
            if self.flags & flags::UPGRADE != 0 && self.flags & flags::CONNECTION_UPGRADE != 0 {
                self.parser_type == ParserType::Request as u8 || self.status_code == 101
            } else {
                self.method == methods::CONNECT
            },
        );
        0
    }

    /// `llhttp__after_headers_complete`.
    pub(super) const fn after_headers_complete(&self) -> i32 {
        let has_body = self.flags & flags::CHUNKED != 0 || self.content_length > 0;
        let is_response = self.parser_type == ParserType::Response as u8;
        if (self.upgrade != 0
            && (self.method == methods::CONNECT || self.flags & flags::SKIPBODY != 0 || !has_body))
            || (is_response && self.status_code == 101)
        {
            return 1;
        }
        if is_response && self.status_code == 100 {
            return 0;
        }
        if self.flags & flags::SKIPBODY != 0
            || (is_response && matches!(self.status_code, 102 | 103 | 204 | 304))
        {
            0
        } else if self.flags & flags::CHUNKED != 0 {
            2
        } else if self.flags & flags::TRANSFER_ENCODING != 0 {
            if self.parser_type == ParserType::Request as u8
                && self.lenient_flags & lenient_flags::CHUNKED_LENGTH == 0
                && self.lenient_flags & lenient_flags::TRANSFER_ENCODING == 0
            {
                5
            } else {
                4
            }
        } else if self.flags & flags::CONTENT_LENGTH == 0 {
            if self.message_needs_eof() { 4 } else { 0 }
        } else if self.content_length == 0 {
            0
        } else {
            3
        }
    }

    /// `llhttp__after_message_complete`.
    pub(super) fn after_message_complete(&mut self) -> i32 {
        let keep_alive = self.should_keep_alive();
        self.finish_state = finish::SAFE;
        self.flags = 0;
        i32::from(keep_alive)
    }
}
