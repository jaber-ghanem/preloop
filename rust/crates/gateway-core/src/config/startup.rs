//! Startup validation and the listener address.
//!
//! Python reads every setting while `create_app` builds the application, so
//! an invalid value stops the process before it listens. [`validate`] reads
//! every ported reader once and reports each one that fails, so a deployment
//! sees all of its mistakes at once; [`ServerConfig`] is the bind address
//! `start_server` computes from `HOST` and `PORT`.

use std::fmt;

use super::{ConfigError, FIELDS, Lookup, SERVICE_READERS};
use crate::pynum::py_int;

/// A reader that failed at startup.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StartupError {
    /// The corpus reader that failed.
    pub reader: &'static str,
    /// The Python exception class it raises.
    pub error: ConfigError,
}

impl fmt::Display for StartupError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.reader, self.error.python_class())
    }
}

/// Everything startup learned from the environment.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Validated {
    /// Warnings Python logs while loading configuration, in reader order.
    pub warnings: Vec<String>,
}

/// Read every ported setting once.
///
/// # Errors
/// Every reader whose value Python refuses, in table order. Python stops at
/// the first; reporting all of them costs nothing and saves a restart per
/// mistake.
pub fn validate(lookup: &Lookup<'_>) -> Result<Validated, Vec<StartupError>> {
    let mut errors = Vec::new();
    let mut warnings = Vec::new();
    for field in FIELDS {
        if let Err(error) = field.parse(lookup) {
            errors.push(StartupError {
                reader: field.reader,
                error,
            });
        }
    }
    for reader in SERVICE_READERS {
        match reader.read(lookup) {
            Ok(outcome) => warnings.extend(outcome.warnings),
            Err(error) => errors.push(StartupError {
                reader: reader.key,
                error,
            }),
        }
    }
    if errors.is_empty() {
        Ok(Validated { warnings })
    } else {
        Err(errors)
    }
}

/// Where the gateway listens (`preloop.server:start_server`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServerConfig {
    /// `HOST`, default `0.0.0.0`.
    pub host: String,
    /// `int(PORT)`, default 8000.
    pub port: u16,
}

impl ServerConfig {
    /// Read `HOST` and `PORT`.
    ///
    /// # Errors
    /// [`ConfigError::Value`] when `PORT` is not an integer in `0..=65535`
    /// (Python's `int()` raises, or uvicorn cannot bind).
    pub fn from_env(lookup: &Lookup<'_>) -> Result<Self, ConfigError> {
        let port = match lookup("PORT") {
            Some(raw) => py_int(&raw)
                .and_then(|n| u16::try_from(n.to_i64()?).ok())
                .ok_or(ConfigError::Value)?,
            None => 8000,
        };
        Ok(Self {
            host: lookup("HOST").unwrap_or_else(|| "0.0.0.0".to_owned()),
            port,
        })
    }

    /// The `host:port` string to bind.
    #[must_use]
    pub fn bind_address(&self) -> String {
        if self.host.contains(':') && !self.host.starts_with('[') {
            format!("[{}]:{}", self.host, self.port)
        } else {
            format!("{}:{}", self.host, self.port)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(env: &[(&str, &str)]) -> Result<ServerConfig, ConfigError> {
        ServerConfig::from_env(&|name| {
            env.iter()
                .find(|(k, _)| *k == name)
                .map(|(_, v)| (*v).to_owned())
        })
    }

    #[test]
    fn defaults_match_start_server() {
        let c = config(&[]).unwrap();
        assert_eq!((c.host.as_str(), c.port), ("0.0.0.0", 8000));
        assert_eq!(c.bind_address(), "0.0.0.0:8000");
    }

    #[test]
    fn port_is_a_python_int_in_range() {
        assert_eq!(config(&[("PORT", " 9001 ")]).unwrap().port, 9001);
        for bad in ["", "eighty", "-1", "70000", "80.5"] {
            assert_eq!(config(&[("PORT", bad)]), Err(ConfigError::Value), "{bad:?}");
        }
    }

    #[test]
    fn an_ipv6_host_is_bracketed() {
        let c = config(&[("HOST", "::1"), ("PORT", "9")]).unwrap();
        assert_eq!(c.bind_address(), "[::1]:9");
    }
}
