//! `HSTSSettings.from_env` (`preloop.api.middleware.hsts`).

use super::{ConfigError, Lookup};
use crate::pynum::py_int;
use crate::pystr::py_strip;

/// Seconds in a year: the default `max-age` and the minimum a preload policy
/// may carry.
pub const ONE_YEAR_SECONDS: i64 = 31_536_000;

/// The Strict-Transport-Security policy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HstsSettings {
    /// Master switch (`HSTS_ENABLED`, default true).
    pub enabled: bool,
    /// Policy lifetime in seconds (`HSTS_MAX_AGE`), saturated at the 64-bit
    /// limit for comparisons.
    pub max_age: i64,
    /// The exact digits when the value does not fit 64 bits: Python's
    /// integers have no limit and the header prints them in full.
    pub max_age_digits: Option<String>,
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
        let mut max_age_digits = None;
        let max_age = if py_strip(&raw).is_empty() {
            ONE_YEAR_SECONDS
        } else {
            let n = py_int(py_strip(&raw)).ok_or(ConfigError::Value)?;
            if n.is_negative() {
                return Err(ConfigError::Value);
            }
            if n.to_i64().is_none() {
                max_age_digits = Some(n.to_string());
            }
            n.saturating_i64()
        };
        let settings = Self {
            enabled: flag(lookup, "HSTS_ENABLED", true),
            max_age,
            max_age_digits,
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
        let mut value = match &self.max_age_digits {
            Some(digits) => format!("max-age={digits}"),
            None => format!("max-age={}", self.max_age),
        };
        if self.include_subdomains {
            value.push_str("; includeSubDomains");
        }
        if self.preload {
            value.push_str("; preload");
        }
        value
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_huge_max_age_is_printed_in_full() {
        let lookup =
            |name: &str| (name == "HSTS_MAX_AGE").then(|| "99999999999999999999".to_owned());
        let settings = HstsSettings::from_env(&lookup).unwrap();
        assert_eq!(settings.header_value(), "max-age=99999999999999999999");
    }
}
