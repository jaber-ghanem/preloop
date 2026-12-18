//! `HSTSSettings.from_env` (`preloop.api.middleware.hsts`).

use super::{ConfigError, Lookup};
use crate::pystr::py_strip;

/// Seconds in a year: the default `max-age` and the minimum a preload policy
/// may carry.
pub const ONE_YEAR_SECONDS: i64 = 31_536_000;

/// The Strict-Transport-Security policy.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HstsSettings {
    /// Master switch (`HSTS_ENABLED`, default true).
    pub enabled: bool,
    /// Policy lifetime in seconds (`HSTS_MAX_AGE`).
    pub max_age: i64,
    /// Whether to add `includeSubDomains`.
    pub include_subdomains: bool,
    /// Whether to add `preload`.
    pub preload: bool,
}

/// `_flag`: unset or blank gives the default, else one of `1 true yes on`.
fn flag(lookup: &Lookup<'_>, name: &str, default: bool) -> bool {
    match lookup(name) {
        Some(raw) if !py_strip(&raw).is_empty() => {
            ["1", "true", "yes", "on"].contains(&py_strip(&raw).to_lowercase().as_str())
        }
        _ => default,
    }
}

impl HstsSettings {
    /// Read and validate the policy.
    ///
    /// # Errors
    /// [`ConfigError::Value`] when `HSTS_MAX_AGE` is not a non-negative whole
    /// number, or `preload` is set without `include_subdomains` and a
    /// `max_age` of at least a year.
    pub fn from_env(lookup: &Lookup<'_>) -> Result<Self, ConfigError> {
        let raw = lookup("HSTS_MAX_AGE").unwrap_or_default();
        let raw = py_strip(&raw);
        let max_age = if raw.is_empty() {
            ONE_YEAR_SECONDS
        } else {
            raw.parse::<i64>().map_err(|_| ConfigError::Value)?
        };
        if max_age < 0 {
            return Err(ConfigError::Value);
        }
        let settings = Self {
            enabled: flag(lookup, "HSTS_ENABLED", true),
            max_age,
            include_subdomains: flag(lookup, "HSTS_INCLUDE_SUBDOMAINS", false),
            preload: flag(lookup, "HSTS_PRELOAD", false),
        };
        if settings.preload && (!settings.include_subdomains || settings.max_age < ONE_YEAR_SECONDS)
        {
            return Err(ConfigError::Value);
        }
        Ok(settings)
    }

    /// The `Strict-Transport-Security` header value.
    #[must_use]
    pub fn header_value(&self) -> String {
        let mut value = format!("max-age={}", self.max_age);
        if self.include_subdomains {
            value.push_str("; includeSubDomains");
        }
        if self.preload {
            value.push_str("; preload");
        }
        value
    }
}
