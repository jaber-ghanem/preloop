//! The Python gateway's log output, line for line.
//!
//! `preloop.logging.configure_logging` sends every record through one
//! `StreamHandler` on stderr with `pythonjsonlogger`'s `JsonFormatter`: one
//! JSON object per line, keys `asctime`, `name`, `levelname` and `message`,
//! then the record's extra attributes, encoded by `json.dumps` (ASCII only,
//! `", "` and `": "` separators). uvicorn adds `color_message` to its
//! lifecycle lines, and `LiteLLM`'s redaction filter marks every
//! `uvicorn.error` record with a `litellm_redacted` sentinel object. The
//! recorded lines are in `backend/tests/fixtures/gateway_process/`.
//!
//! `asctime` is `time.localtime` in `%Y-%m-%d %H:%M:%S,mmm` form. The
//! production image sets no time zone, so local time is UTC; this writer
//! always writes UTC.

use std::io::Write;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::config::Env;
use crate::config::services::LOG_LEVELS;
use crate::pystr::{dump_string, py_repr_str};

/// `logging.DEBUG`.
pub const DEBUG: u8 = 10;
/// `logging.INFO`.
pub const INFO: u8 = 20;
/// `logging.WARNING`.
pub const WARNING: u8 = 30;
/// `logging.ERROR`.
pub const ERROR: u8 = 40;
/// `logging.CRITICAL`.
pub const CRITICAL: u8 = 50;

/// What Python's `repr()` of the sentinel object looks like. The address
/// differs per process in Python; nothing reads it.
const REDACTED_SENTINEL: &str = "<object object at 0x7f3a5c2e1d40>";

/// The levels `configure_logging` sets: `LOG_LEVEL` for the console handler
/// and the `preloop` and `uvicorn` loggers, `ROOT_LOG_LEVEL` for the root.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Levels {
    /// `LOG_LEVEL`, default `INFO`.
    pub level: u8,
    /// `ROOT_LOG_LEVEL`, default `WARNING`.
    pub root: u8,
}

fn level_number(env: &Env, name: &str, default: &str) -> Result<u8, String> {
    let upper = env
        .get(name)
        .unwrap_or_else(|| default.to_owned())
        .to_uppercase();
    LOG_LEVELS
        .iter()
        .find(|(known, _)| *known == upper)
        .and_then(|(_, number)| u8::try_from(*number).ok())
        .ok_or(upper)
}

/// Read `LOG_LEVEL` and `ROOT_LOG_LEVEL` as `configure_logging` does.
///
/// # Errors
/// The lines Python's `dictConfig` failure ends with, frames left out: the
/// console handler is configured first, so a bad `LOG_LEVEL` is reported
/// before a bad `ROOT_LOG_LEVEL`.
pub fn levels(env: &Env) -> Result<Levels, Vec<String>> {
    let failure = |unknown: &str, what: &str| {
        vec![
            format!("ValueError: Unknown level: {}", py_repr_str(unknown)),
            String::new(),
            "The above exception was the direct cause of the following exception:".to_owned(),
            String::new(),
            format!("ValueError: Unable to configure {what}"),
        ]
    };
    let level = level_number(env, "LOG_LEVEL", "INFO")
        .map_err(|unknown| failure(&unknown, "handler 'console'"))?;
    let root = level_number(env, "ROOT_LOG_LEVEL", "WARNING")
        .map_err(|unknown| failure(&unknown, "root logger"))?;
    Ok(Levels { level, root })
}

/// Python's `repr()` of a string.
#[must_use]
pub fn repr(text: &str) -> String {
    py_repr_str(text)
}

/// `logging.getLevelName` for the levels the gateway logs at.
#[must_use]
pub const fn level_name(level: u8) -> &'static str {
    match level {
        DEBUG => "DEBUG",
        INFO => "INFO",
        WARNING => "WARNING",
        ERROR => "ERROR",
        CRITICAL => "CRITICAL",
        _ => "NOTSET",
    }
}

/// `%Y-%m-%d %H:%M:%S,mmm` in UTC.
#[must_use]
pub fn asctime(now: SystemTime) -> String {
    let since = now.duration_since(UNIX_EPOCH).unwrap_or_default();
    let seconds = since.as_secs();
    let days = i64::try_from(seconds / 86_400).unwrap_or(0);
    let of_day = seconds % 86_400;
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02} {:02}:{:02}:{:02},{:03}",
        of_day / 3600,
        of_day % 3600 / 60,
        of_day % 60,
        since.subsec_millis()
    )
}

/// One JSON log line, without its newline.
#[must_use]
pub fn record_line(
    asctime: &str,
    name: &str,
    level: u8,
    message: &str,
    extras: &[(&str, &str)],
) -> String {
    let mut out = String::from("{");
    let fields = [
        ("asctime", asctime),
        ("name", name),
        ("levelname", level_name(level)),
        ("message", message),
    ];
    for (index, (key, value)) in fields.iter().chain(extras).enumerate() {
        if index > 0 {
            out.push_str(", ");
        }
        dump_string(key, &mut out);
        out.push_str(": ");
        dump_string(value, &mut out);
    }
    out.push('}');
    out
}

/// Writes records the way the configured Python process does.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Logger {
    levels: Levels,
}

impl Logger {
    /// A logger with `configure_logging`'s levels.
    #[must_use]
    pub const fn new(levels: Levels) -> Self {
        Self { levels }
    }

    /// Whether a record at `level` from a `preloop` or `uvicorn` logger
    /// reaches stderr. A logger at `NOTSET` defers to the root logger; the
    /// handler then filters at `LOG_LEVEL`.
    #[must_use]
    pub const fn enabled(&self, level: u8) -> bool {
        let effective = if self.levels.level == 0 {
            self.levels.root
        } else {
            self.levels.level
        };
        level >= effective && level >= self.levels.level
    }

    /// Write one record from logger `name`.
    pub fn log(&self, name: &str, level: u8, message: &str, extras: &[(&str, &str)]) {
        if !self.enabled(level) {
            return;
        }
        let mut line = record_line(&asctime(SystemTime::now()), name, level, message, extras);
        line.push('\n');
        // A closed stderr loses the line, as Python's handler would.
        let _ = std::io::stderr().lock().write_all(line.as_bytes());
    }

    /// A `uvicorn.error` record, with uvicorn's colored variant when it
    /// sends one.
    pub fn uvicorn(&self, level: u8, message: &str, color_message: Option<&str>) {
        match color_message {
            Some(color) => self.log(
                "uvicorn.error",
                level,
                message,
                &[
                    ("color_message", color),
                    ("litellm_redacted", REDACTED_SENTINEL),
                ],
            ),
            None => self.log(
                "uvicorn.error",
                level,
                message,
                &[("litellm_redacted", REDACTED_SENTINEL)],
            ),
        }
    }

    /// A `uvicorn.access` record.
    pub fn access(&self, message: &str) {
        self.log("uvicorn.access", INFO, message, &[]);
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    fn env(pairs: &[(&str, &str)]) -> Env {
        Env::from_pairs(pairs.iter().copied())
    }

    #[test]
    fn defaults_are_info_and_warning() {
        assert_eq!(
            levels(&env(&[])),
            Ok(Levels {
                level: INFO,
                root: WARNING
            })
        );
        assert_eq!(levels(&env(&[("LOG_LEVEL", "warn")])).unwrap().level, 30);
    }

    #[test]
    fn a_bad_level_fails_like_dict_config() {
        let lines = levels(&env(&[("LOG_LEVEL", "verbose"), ("ROOT_LOG_LEVEL", "x")])).unwrap_err();
        assert_eq!(lines[0], "ValueError: Unknown level: 'VERBOSE'");
        assert_eq!(
            lines[4],
            "ValueError: Unable to configure handler 'console'"
        );
        let root = levels(&env(&[("ROOT_LOG_LEVEL", "nope")])).unwrap_err();
        assert_eq!(root[4], "ValueError: Unable to configure root logger");
    }

    #[test]
    fn notset_defers_to_the_root_level() {
        let logger = Logger::new(Levels {
            level: 0,
            root: WARNING,
        });
        assert!(!logger.enabled(INFO));
        assert!(logger.enabled(WARNING));
        let quiet = Logger::new(Levels {
            level: WARNING,
            root: 0,
        });
        assert!(!quiet.enabled(INFO));
    }

    #[test]
    fn asctime_is_utc_with_milliseconds() {
        let t = UNIX_EPOCH + Duration::from_millis(1_766_175_547_485);
        assert_eq!(asctime(t), "2025-12-19 20:19:07,485");
        assert_eq!(asctime(UNIX_EPOCH), "1970-01-01 00:00:00,000");
        let leap = UNIX_EPOCH + Duration::from_hours(264_384);
        assert_eq!(asctime(leap), "2000-02-29 00:00:00,000");
    }

    #[test]
    fn records_are_python_json() {
        assert_eq!(
            record_line("t", "uvicorn.error", INFO, "é \u{1b}\"", &[("k", "v")]),
            r#"{"asctime": "t", "name": "uvicorn.error", "levelname": "INFO", "message": "\u00e9 \u001b\"", "k": "v"}"#
        );
    }
}
