//! Startup validation and the listener address.
//!
//! Python reads every setting while `create_app` builds the application, so
//! an invalid value stops the process before it listens. [`validate`] reads
//! every ported reader once and reports each one that fails, so a deployment
//! sees all of its mistakes at once; [`ServerConfig`] is the host and port
//! `start_server` computes from its arguments, `HOST` and `PORT`.

use std::fmt;

use super::{ConfigError, Env, FIELDS, SERVICE_READERS};
use crate::pynum::py_int;
use crate::pystr::py_repr_str;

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

/// A warning a reader logs, and which reader logged it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Warning {
    /// The corpus reader key, which names the Python module that logs it.
    pub reader: &'static str,
    /// The message.
    pub message: String,
}

/// Everything startup learned from the environment.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Validated {
    /// Warnings Python logs while loading configuration, in reader order.
    pub warnings: Vec<Warning>,
}

/// Read every ported setting once.
///
/// # Errors
/// Every reader whose value Python refuses, in table order. Python stops at
/// the first; reporting all of them costs nothing and saves a restart per
/// mistake.
pub fn validate(lookup: &Env) -> Result<Validated, Vec<StartupError>> {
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
            Ok(outcome) => warnings.extend(outcome.warnings.into_iter().map(|message| Warning {
                reader: reader.key,
                message,
            })),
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

/// A port as Python's `int()` reads it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Port {
    /// A port a socket can bind; 0 asks for any free port.
    Number(u16),
    /// An integer outside `0..=65535`: uvicorn starts, then `bind()` raises
    /// `OverflowError`.
    OutOfRange,
}

impl Port {
    /// `int(text)`, or `None` where Python's `int()` raises `ValueError`.
    #[must_use]
    pub fn parse(text: &str) -> Option<Self> {
        let number = py_int(text)?;
        Some(
            number
                .to_i64()
                .and_then(|n| u16::try_from(n).ok())
                .map_or(Self::OutOfRange, Self::Number),
        )
    }
}

/// Where the gateway listens (`preloop.server:start_server`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServerConfig {
    /// `host or os.getenv("HOST", "0.0.0.0")`.
    pub host: String,
    /// `port or int(os.getenv("PORT", "8000"))`.
    pub port: Port,
}

impl ServerConfig {
    /// The host and port from the `--host` and `--port` arguments, falling
    /// back to `HOST` and `PORT` when an argument is absent or falsy (an
    /// empty host, port 0). Both variables are read by their exact name.
    ///
    /// # Errors
    /// The exception line Python ends with when `PORT` is not an integer.
    pub fn resolve(env: &Env, host: Option<&str>, port: Option<Port>) -> Result<Self, String> {
        let host = match host {
            Some(host) if !host.is_empty() => host.to_owned(),
            _ => env.get("HOST").unwrap_or_else(|| "0.0.0.0".to_owned()),
        };
        let port = match port {
            Some(port) if port != Port::Number(0) => port,
            _ => {
                let raw = env.get("PORT").unwrap_or_else(|| "8000".to_owned());
                Port::parse(&raw).ok_or_else(|| {
                    format!(
                        "ValueError: invalid literal for int() with base 10: {}",
                        py_repr_str(&raw)
                    )
                })?
            }
        };
        Ok(Self { host, port })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(env: &[(&str, &str)]) -> Result<ServerConfig, String> {
        ServerConfig::resolve(&Env::from_pairs(env.iter().copied()), None, None)
    }

    #[test]
    fn defaults_match_start_server() {
        let c = config(&[]).unwrap();
        assert_eq!((c.host.as_str(), c.port), ("0.0.0.0", Port::Number(8000)));
    }

    #[test]
    fn port_is_a_python_int() {
        assert_eq!(
            config(&[("PORT", " 9_001 ")]).unwrap().port,
            Port::Number(9001)
        );
        for big in ["-1", "70000", "99999999999999999999999"] {
            assert_eq!(
                config(&[("PORT", big)]).unwrap().port,
                Port::OutOfRange,
                "{big:?}"
            );
        }
        assert_eq!(
            config(&[("PORT", "eighty")]),
            Err("ValueError: invalid literal for int() with base 10: 'eighty'".to_owned())
        );
        assert!(config(&[("PORT", "")]).unwrap_err().ends_with(": ''"));
    }

    #[test]
    fn falsy_arguments_fall_back_to_the_environment() {
        let env = Env::from_pairs([("HOST", "::1"), ("PORT", "9")]);
        let c = ServerConfig::resolve(&env, Some(""), Some(Port::Number(0))).unwrap();
        assert_eq!((c.host.as_str(), c.port), ("::1", Port::Number(9)));
        let c = ServerConfig::resolve(&env, Some("h"), Some(Port::OutOfRange)).unwrap();
        assert_eq!((c.host.as_str(), c.port), ("h", Port::OutOfRange));
        let empty = Env::from_pairs([("HOST", "")]);
        assert_eq!(ServerConfig::resolve(&empty, None, None).unwrap().host, "");
    }
}
