//! Environment parsing parity with the Python gateway (T2.2, Rust half).
//!
//! Each [`Field`] states how one `Settings` attribute turns an environment
//! variable into a value: its default, the spellings it accepts, how an
//! invalid value fails (or falls back) and any clamp. The statements are the
//! behavior recorded in `backend/tests/fixtures/gateway_config/`, and
//! `tests/config_corpus.rs` diffs every one of them against those fixtures,
//! case by case. The table is therefore a port of observed behavior, not a
//! second source of truth: when the corpus is re-recorded the diff test says
//! what moved.
//!
//! Numbers are read with `crate::pynum`, which follows Python's `int()`,
//! `float()` and pydantic's lax numbers (underscores, other scripts' digits,
//! integers of any size).

use crate::pynum::{PyInt, py_float, py_int, pydantic_float, pydantic_int};

mod hsts;
mod roles;
mod services;
mod startup;

pub use hsts::{HstsSettings, ONE_YEAR_SECONDS};
pub use roles::RoleFacts;
pub use services::{
    FlagMode, FloatRule, Lookup, Norm, SERVICE_READERS, Service, ServiceReader, service_reader,
};
pub use startup::{ServerConfig, StartupError, Validated, validate};

/// How a value that fails to parse is reported. The names are the Python
/// exception classes the corpus records, because the class says *where* the
/// failure happens: `Value` is an explicit `int()`/`float()` in `from_env`,
/// `Validation` is pydantic filling an implicit field. Either stops startup.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConfigError {
    /// `ValueError`: a conversion in the settings loader failed.
    Value,
    /// `ValidationError`: pydantic rejected the value.
    Validation,
    /// `SettingsError`: pydantic-settings could not decode a complex value.
    Settings,
}

impl ConfigError {
    /// The Python exception class name recorded in the corpus.
    #[must_use]
    pub const fn python_class(self) -> &'static str {
        match self {
            Self::Value => "ValueError",
            Self::Validation => "ValidationError",
            Self::Settings => "SettingsError",
        }
    }
}

/// A parsed setting.
#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    /// An optional string that is unset.
    Null,
    /// A boolean.
    Bool(bool),
    /// An integer.
    Int(i64),
    /// An integer beyond 64 bits, as normalized decimal text (Python's ints
    /// have no limit).
    Big(String),
    /// A float.
    Float(f64),
    /// A string, verbatim.
    Str(String),
    /// A list, in order.
    List(Vec<Value>),
    /// A mapping; key order is not significant.
    Map(Vec<(String, Value)>),
}

/// What reading a setting produced: its value and the warnings Python logged
/// while doing it, in order.
#[derive(Debug, Clone, PartialEq)]
pub struct Outcome {
    /// The parsed value.
    pub value: Value,
    /// Warning messages the Python reader logs for this input.
    pub warnings: Vec<String>,
}

impl Outcome {
    /// A value with no warnings.
    #[must_use]
    pub const fn quiet(value: Value) -> Self {
        Self {
            value,
            warnings: Vec::new(),
        }
    }
}

/// What happens to text that is not a number.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Bad {
    /// Fail with [`ConfigError::Value`].
    Value,
    /// Fail with [`ConfigError::Validation`].
    Validation,
    /// Use the default, as the services' own helpers do.
    Fallback,
}

/// A bound on a parsed number.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Limit {
    /// Any number.
    None,
    /// Reject values at or below the bound.
    GreaterThan(f64),
    /// Reject values below the bound.
    AtLeast(f64),
    /// Raise values below the bound to it.
    Clamp(f64),
    /// Reject values outside `min..=max`.
    Between(f64, f64),
    /// Reject values at or below the bound, and infinities and NaN
    /// (pydantic's `allow_inf_nan=False`).
    FiniteGreaterThan(f64),
    /// Reject values below the bound, and infinities and NaN.
    FiniteAtLeast(f64),
}

/// How a setting's text becomes a value.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Kind {
    /// Booleans the loader spells as `value.lower() in (…)`: anything else,
    /// the empty string included, is false.
    Truthy {
        /// Value when unset.
        default: bool,
        /// Lower-cased spellings that mean true.
        spellings: &'static [&'static str],
    },
    /// Booleans pydantic parses: `true/1/yes/on/t/y` and `false/0/no/off/f/n`
    /// in any case, anything else is a validation error.
    Pydantic {
        /// Value when unset.
        default: bool,
    },
    /// An integer.
    Int {
        /// Value when unset.
        default: i64,
        /// Handling of non-numeric text.
        bad: Bad,
        /// Bound.
        limit: Limit,
    },
    /// A float.
    Float {
        /// Value when unset.
        default: f64,
        /// Handling of non-numeric text.
        bad: Bad,
        /// Bound.
        limit: Limit,
    },
    /// A string taken verbatim, the empty string included.
    Str {
        /// Value when unset; `None` reads as [`Value::Null`].
        default: Option<&'static str>,
    },
}

/// Constructors that keep the table readable.
pub(crate) struct Bool;
impl Bool {
    pub(crate) const fn truthy(default: bool, spellings: &'static [&'static str]) -> Kind {
        Kind::Truthy { default, spellings }
    }
    pub(crate) const fn pydantic(default: bool) -> Kind {
        Kind::Pydantic { default }
    }
}
pub(crate) struct Num;
impl Num {
    pub(crate) const fn int(default: i64, bad: Bad, limit: Limit) -> Kind {
        Kind::Int {
            default,
            bad,
            limit,
        }
    }
    pub(crate) const fn float(default: f64, bad: Bad, limit: Limit) -> Kind {
        Kind::Float {
            default,
            bad,
            limit,
        }
    }
}
pub(crate) struct Str;
impl Str {
    pub(crate) const fn default(default: Option<&'static str>) -> Kind {
        Kind::Str { default }
    }
}

/// One setting: the corpus reader it ports, its variable and its parser.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Field {
    /// The corpus reader name, `settings:<attribute path>`.
    pub reader: &'static str,
    /// The environment variable.
    pub env: &'static str,
    /// The parser.
    pub kind: Kind,
}

impl Value {
    /// An integer, as `Int` when it fits and `Big` when it does not.
    pub(crate) fn from_py_int(n: &PyInt) -> Self {
        n.to_i64()
            .map_or_else(|| Self::Big(n.to_string()), Self::Int)
    }
}

impl Field {
    /// Parse this setting from `lookup`, which returns a variable's value.
    ///
    /// # Errors
    /// [`ConfigError`] when the value is invalid and the field does not fall
    /// back to its default.
    pub fn parse(&self, lookup: &dyn Fn(&str) -> Option<String>) -> Result<Value, ConfigError> {
        // Pydantic matches implicit fields case-insensitively, so a
        // lower-case spelling of the variable is honoured too.
        let raw = lookup(self.env).or_else(|| {
            matches!(self.kind, Kind::Pydantic { .. })
                .then(|| lookup(&self.env.to_lowercase()))
                .flatten()
        });
        match self.kind {
            Kind::Truthy { default, spellings } => Ok(Value::Bool(match raw {
                None => default,
                Some(text) => spellings.contains(&text.to_lowercase().as_str()),
            })),
            Kind::Pydantic { default } => match raw {
                None => Ok(Value::Bool(default)),
                Some(text) => match text.to_lowercase().as_str() {
                    "1" | "on" | "t" | "true" | "y" | "yes" => Ok(Value::Bool(true)),
                    "0" | "off" | "f" | "false" | "n" | "no" => Ok(Value::Bool(false)),
                    _ => Err(ConfigError::Validation),
                },
            },
            Kind::Int {
                default,
                bad,
                limit,
            } => {
                let Some(text) = raw else {
                    return Ok(Value::Int(default));
                };
                let parsed = if bad == Bad::Validation {
                    pydantic_int(&text)
                } else {
                    py_int(&text)
                };
                let Some(n) = parsed else {
                    return fall_back(bad, Value::Int(default));
                };
                let as_float = n.to_f64();
                let limited = apply_limit(as_float, limit)?;
                #[allow(clippy::float_cmp)] // clamping returns the bound itself
                if limited == as_float {
                    Ok(Value::from_py_int(&n))
                } else {
                    #[allow(clippy::cast_possible_truncation)]
                    Ok(Value::Int(limited as i64))
                }
            }
            Kind::Float {
                default,
                bad,
                limit,
            } => {
                let Some(text) = raw else {
                    return Ok(Value::Float(default));
                };
                let parsed = if bad == Bad::Validation {
                    pydantic_float(&text)
                } else {
                    py_float(&text)
                };
                match parsed {
                    Some(n) => Ok(Value::Float(apply_limit(n, limit)?)),
                    None => fall_back(bad, Value::Float(default)),
                }
            }
            Kind::Str { default } => Ok(match raw {
                Some(text) => Value::Str(text),
                None => default.map_or(Value::Null, |d| Value::Str(d.to_owned())),
            }),
        }
    }
}

fn fall_back(bad: Bad, default: Value) -> Result<Value, ConfigError> {
    match bad {
        Bad::Value => Err(ConfigError::Value),
        Bad::Validation => Err(ConfigError::Validation),
        Bad::Fallback => Ok(default),
    }
}

fn apply_limit(n: f64, limit: Limit) -> Result<f64, ConfigError> {
    match limit {
        Limit::None => Ok(n),
        Limit::GreaterThan(min) if n > min => Ok(n),
        Limit::AtLeast(min) if n >= min => Ok(n),
        Limit::GreaterThan(_) | Limit::AtLeast(_) => Err(ConfigError::Validation),
        Limit::Clamp(min) => Ok(n.max(min)),
        Limit::Between(min, max) if n >= min && n <= max => Ok(n),
        Limit::FiniteGreaterThan(min) if n.is_finite() && n > min => Ok(n),
        Limit::FiniteAtLeast(min) if n.is_finite() && n >= min => Ok(n),
        Limit::Between(..) | Limit::FiniteGreaterThan(_) | Limit::FiniteAtLeast(_) => {
            Err(ConfigError::Validation)
        }
    }
}

/// Every setting ported so far, sorted by corpus reader name.
#[allow(clippy::unreadable_literal)] // generated from corpus values
pub const FIELDS: &[Field] = include!("table.rs");

/// The port of one corpus reader, if it has been ported.
#[must_use]
pub fn field(reader: &str) -> Option<&'static Field> {
    FIELDS.iter().find(|f| f.reader == reader)
}
