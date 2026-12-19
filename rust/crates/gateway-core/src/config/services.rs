//! Readers that services run on their own (T2.2, second slice).
//!
//! The settings table covers `Settings.from_env()`. These are the other
//! places the gateway role reads the environment: helper functions such as
//! `_env_float`, module constants read at import, and small predicates. Each
//! entry is keyed like the corpus names it (`call:<module>:<function>` plus the
//! first argument when the same helper is called for several variables, or
//! `const:<module>:<NAME>`) and is replayed against the recorded cases by
//! `tests/config_corpus.rs`, warnings included.

use std::net::{Ipv4Addr, Ipv6Addr};

use super::{ConfigError, Env, Outcome, Value};
use crate::pyjson::{PyJson, loads};
use crate::pynum::{py_float, py_int};
use crate::pystr::{py_repr_str, py_strip};

/// How a boolean predicate reads its variable. All three are Python
/// `os.getenv(...)` followed by the stated comparison.
#[derive(Debug, Clone, Copy)]
pub enum FlagMode {
    /// `value.strip().lower() in spellings`; unset is false.
    In(&'static [&'static str]),
    /// `value.strip().lower() not in spellings`; unset is true.
    NotIn(&'static [&'static str]),
    /// `value.lower() == "true"`, without stripping; unset is false.
    ExactTrue,
}

/// How a float reader decides between its value and its default.
#[derive(Debug, Clone, Copy)]
pub enum FloatRule {
    /// Unparsable or not above zero (NaN included) gives the default.
    PositiveElseDefault,
    /// Unparsable gives the default; a negative value becomes zero.
    NonNegative,
    /// Unparsable, infinite, NaN or not above zero gives the default.
    FinitePositive,
}

/// Case handling of a string constant.
#[derive(Debug, Clone, Copy)]
pub enum Norm {
    /// Verbatim.
    Keep,
    /// `.upper()`.
    Upper,
    /// `.strip().lower()`.
    LowerStrip,
}

/// How one service reads its variable(s).
#[derive(Debug, Clone, Copy)]
pub enum Service {
    /// A boolean predicate.
    Flag {
        /// The variable.
        env: &'static str,
        /// The comparison.
        mode: FlagMode,
    },
    /// `is_telemetry_disabled`: two variables, either one truthy.
    Telemetry,
    /// `is_ci_environment`.
    Ci,
    /// A float that warns and falls back on text that is not a number.
    FloatWarn {
        /// The variable.
        env: &'static str,
        /// Value when unset or invalid.
        default: f64,
        /// How Python prints the default in the warning.
        text: &'static str,
    },
    /// An integer that warns and falls back unless it is positive.
    PositiveIntWarn {
        /// The variable.
        env: &'static str,
        /// Value when unset or invalid.
        default: i64,
    },
    /// A float with one of the silent rules.
    Float {
        /// The variable.
        env: &'static str,
        /// Value when unset or invalid.
        default: f64,
        /// The rule.
        rule: FloatRule,
    },
    /// `int(os.getenv(NAME, default))` at import: bad text is a `ValueError`.
    Int {
        /// The variable.
        env: &'static str,
        /// Value when unset.
        default: i64,
    },
    /// A string constant.
    Text {
        /// The variable.
        env: &'static str,
        /// Value when unset.
        default: &'static str,
        /// Case handling.
        norm: Norm,
    },
    /// `current_service_role`.
    Role,
    /// `_env_default(kind)` of the flow execution limits.
    ExecutionDefault {
        /// The variable.
        env: &'static str,
        /// Whether the ceiling is a dollar amount (float) or a count (int).
        usd: bool,
    },
    /// `_allowed_endpoint_networks`.
    Cidrs,
    /// `_profiles_sample_rate`.
    SentryRate,
    /// `ssl_verify_setting`.
    SslVerify,
    /// `_installer_timestamps`.
    InstallerStamps,
    /// An integer that falls back on bad text and is then clamped.
    IntClamp {
        /// The variable.
        env: &'static str,
        /// Value when unset or invalid.
        default: i64,
        /// Smallest result.
        min: i64,
        /// Largest result.
        max: i64,
    },
    /// A secret the settings keep out of the corpus: only whether it is set.
    Presence {
        /// The variable.
        env: &'static str,
        /// Marker when the variable is set and not empty.
        set: &'static str,
        /// Marker otherwise.
        empty: &'static str,
    },
    /// `API_KEY_SCOPE_ENFORCEMENT`: `enforce`, `audit` or `off`.
    ScopeEnforcement,
    /// `ALLOWED_ORIGINS`: split on commas, never read by the gateway path.
    AllowedOrigins,
    /// `MODEL_PRICE_REFRESH_ALLOWED_MODELS`: a JSON list.
    PriceModels,
    /// The `otlp` settings block.
    Otlp,
    /// `DATABASE_URL`, with the development fallback and its warnings.
    DatabaseUrl,
    /// `SECRET_KEY` and the production rule.
    SecretKey,
    /// `_request_pool_kwargs`.
    RequestPool {
        /// The driver kind, `SYNC` or `ASYNC`.
        kind: &'static str,
    },
    /// The credential and health engines `models.db.session` builds.
    SideEngines,
    /// The Vault KV v2 settings block (token redacted).
    VaultSettings,
    /// `_permission_pool_kwargs`.
    PermissionPool {
        /// The driver kind, `SYNC` or `ASYNC`.
        kind: &'static str,
    },
    /// The levels `configure_logging` gives the `preloop` and root loggers.
    LoggingConfig,
}

/// One ported service reader.
#[derive(Debug, Clone, Copy)]
pub struct ServiceReader {
    /// The corpus key: the reader name, plus `|` and the first argument when
    /// the helper is called with one.
    pub key: &'static str,
    /// How it reads.
    pub service: Service,
}

const TRUTHY: &[&str] = &["true", "1", "t", "yes"];
const FALSY: &[&str] = &["0", "false", "no", "off"];
const ENABLED: &[&str] = &["1", "true", "yes", "on"];
const CI_VENDOR_VARS: &[&str] = &[
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "CIRCLECI",
    "TRAVIS",
    "TF_BUILD",
    "JENKINS_URL",
    "TEAMCITY_VERSION",
    "BITBUCKET_BUILD_NUMBER",
    "CODEBUILD_BUILD_ID",
    "DRONE",
];

const fn flag(env: &'static str, mode: FlagMode) -> Service {
    Service::Flag { env, mode }
}

const fn reader(key: &'static str, service: Service) -> ServiceReader {
    ServiceReader { key, service }
}

/// Every ported service reader, sorted by key.
pub const SERVICE_READERS: &[ServiceReader] = &[
    reader(
        "call:preloop.api.middleware.ci_auth:_env_seconds|CI_AUTH_PASS_THROUGH_STALE_TTL_SECONDS",
        Service::Float {
            env: "CI_AUTH_PASS_THROUGH_STALE_TTL_SECONDS",
            default: 600.0,
            rule: FloatRule::NonNegative,
        },
    ),
    reader(
        "call:preloop.api.middleware.ci_auth:_env_seconds|CI_AUTH_PASS_THROUGH_TTL_SECONDS",
        Service::Float {
            env: "CI_AUTH_PASS_THROUGH_TTL_SECONDS",
            default: 60.0,
            rule: FloatRule::NonNegative,
        },
    ),
    reader(
        "call:preloop.models.crud.restricted_runtime:enabled",
        flag(
            "PRELOOP_RESTRICTED_RUNTIME_CREDENTIALS",
            FlagMode::ExactTrue,
        ),
    ),
    reader(
        "call:preloop.models.db.session:_permission_pool_kwargs|SYNC",
        Service::PermissionPool { kind: "SYNC" },
    ),
    reader(
        "call:preloop.models.db.session:_request_pool_kwargs|SYNC",
        Service::RequestPool { kind: "SYNC" },
    ),
    reader(
        "call:preloop.models.sentry:_profiles_sample_rate",
        Service::SentryRate,
    ),
    reader(
        "call:preloop.plugins.base:proprietary_plugins_disabled",
        flag(
            "DISABLE_PROPRIETARY_PLUGINS",
            FlagMode::In(&["true", "1", "yes"]),
        ),
    ),
    reader(
        "call:preloop.services.ai_model_provider:_allowed_endpoint_networks",
        Service::Cidrs,
    ),
    reader(
        "call:preloop.services.api_traffic_recorder:_env_float|API_TRAFFIC_FLUSH_SECONDS",
        Service::Float {
            env: "API_TRAFFIC_FLUSH_SECONDS",
            default: 10.0,
            rule: FloatRule::PositiveElseDefault,
        },
    ),
    reader(
        "call:preloop.services.api_usage_recorder:_env_int|API_USAGE_BATCH_SIZE",
        Service::PositiveIntWarn {
            env: "API_USAGE_BATCH_SIZE",
            default: 50,
        },
    ),
    reader(
        "call:preloop.services.api_usage_recorder:_env_int|API_USAGE_QUEUE_SIZE",
        Service::PositiveIntWarn {
            env: "API_USAGE_QUEUE_SIZE",
            default: 1000,
        },
    ),
    reader(
        "call:preloop.services.api_usage_recorder:_env_int|API_USAGE_WORKERS",
        Service::PositiveIntWarn {
            env: "API_USAGE_WORKERS",
            default: 2,
        },
    ),
    reader(
        "call:preloop.services.api_usage_recorder:usage_logging_enabled",
        flag("API_USAGE_LOGGING_ENABLED", FlagMode::NotIn(FALSY)),
    ),
    reader(
        "call:preloop.services.audit.async_writer:outbox_enabled",
        flag("PRELOOP_AUDIT_OUTBOX_ENABLED", FlagMode::In(ENABLED)),
    ),
    reader(
        "call:preloop.services.classifier_detector:classifier_detector_enabled",
        flag("PRELOOP_CLASSIFIER_DETECTOR", FlagMode::In(ENABLED)),
    ),
    reader(
        "call:preloop.services.db_pool_monitor:_env_float|DB_MONITORING_INTERVAL",
        Service::FloatWarn {
            env: "DB_MONITORING_INTERVAL",
            default: 30.0,
            text: "30",
        },
    ),
    reader(
        "call:preloop.services.db_pool_monitor:_env_float|DB_POOL_WARN_RATIO",
        Service::FloatWarn {
            env: "DB_POOL_WARN_RATIO",
            default: 0.8,
            text: "0.8",
        },
    ),
    reader(
        "call:preloop.services.db_pool_monitor:db_monitoring_enabled",
        flag("DB_MONITORING_ENABLED", FlagMode::NotIn(FALSY)),
    ),
    reader(
        "call:preloop.services.flow_execution_limits:_env_default|max_total_tokens",
        Service::ExecutionDefault {
            env: "PRELOOP_DEFAULT_MAX_TOTAL_TOKENS",
            usd: false,
        },
    ),
    reader(
        "call:preloop.services.flow_execution_limits:_env_default|max_turns",
        Service::ExecutionDefault {
            env: "PRELOOP_DEFAULT_MAX_TURNS",
            usd: false,
        },
    ),
    reader(
        "call:preloop.services.flow_execution_limits:_env_default|max_usd",
        Service::ExecutionDefault {
            env: "PRELOOP_DEFAULT_MAX_USD",
            usd: true,
        },
    ),
    reader(
        "call:preloop.services.gateway_error_alerts:_alert_interval_seconds",
        Service::Float {
            env: "GATEWAY_ERROR_ALERT_INTERVAL_SECONDS",
            default: 300.0,
            rule: FloatRule::FinitePositive,
        },
    ),
    reader(
        "call:preloop.services.instance_service:_installer_timestamps",
        Service::InstallerStamps,
    ),
    reader(
        "call:preloop.services.instance_service:is_ci_environment",
        Service::Ci,
    ),
    reader(
        "call:preloop.services.instance_service:is_hosted_instance",
        flag("PRELOOP_HOSTED", FlagMode::In(TRUTHY)),
    ),
    reader(
        "call:preloop.services.instance_service:is_telemetry_disabled",
        Service::Telemetry,
    ),
    reader(
        "call:preloop.services.openai_gateway:_openrouter_usage_accounting_enabled",
        flag("OPENROUTER_USAGE_ACCOUNTING", FlagMode::NotIn(FALSY)),
    ),
    reader(
        "call:preloop.services.service_roles:current_service_role",
        Service::Role,
    ),
    reader(
        "call:preloop.services.tls_verify:ssl_verify_setting",
        Service::SslVerify,
    ),
    reader(
        "const:preloop.api.auth.jwt:ACCESS_TOKEN_EXPIRE_MINUTES",
        Service::Int {
            env: "ACCESS_TOKEN_EXPIRE_MINUTES",
            default: 1440,
        },
    ),
    reader(
        "const:preloop.api.auth.jwt:MAX_SESSION_DAYS",
        Service::Int {
            env: "MAX_SESSION_DAYS",
            default: 30,
        },
    ),
    reader(
        "const:preloop.api.auth.jwt:REFRESH_TOKEN_EXPIRE_DAYS",
        Service::Int {
            env: "REFRESH_TOKEN_EXPIRE_DAYS",
            default: 7,
        },
    ),
    reader(
        "const:preloop.logging:LOG_LEVEL",
        Service::Text {
            env: "LOG_LEVEL",
            default: "INFO",
            norm: Norm::Upper,
        },
    ),
    reader(
        "const:preloop.logging:ROOT_LOG_LEVEL",
        Service::Text {
            env: "ROOT_LOG_LEVEL",
            default: "WARNING",
            norm: Norm::Upper,
        },
    ),
    reader(
        "const:preloop.services.instance_service:VERSION_CHECK_INTERVAL",
        Service::Int {
            env: "VERSION_CHECK_INTERVAL",
            default: 86_400,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:OPENROUTER_MODELS_URL",
        Service::Text {
            env: "OPENROUTER_MODELS_URL",
            default: "https://openrouter.ai/api/v1/models",
            norm: Norm::Keep,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:REMOTE_PRICE_MAP_SHA256",
        Service::Text {
            env: "MODEL_PRICE_MAP_SHA256",
            default: "",
            norm: Norm::LowerStrip,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:REMOTE_PRICE_MAP_URL",
        Service::Text {
            env: "MODEL_PRICE_MAP_URL",
            default: "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
            norm: Norm::Keep,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:_NEGATIVE_TTL_SECONDS",
        Service::Int {
            env: "MODEL_PRICE_MAP_NEGATIVE_TTL_SECONDS",
            default: 86_400,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:_REMOTE_FAILURE_BACKOFF_SECONDS",
        Service::Int {
            env: "MODEL_PRICE_MAP_FAILURE_BACKOFF_SECONDS",
            default: 900,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:_REMOTE_FETCH_RETRIES",
        Service::Int {
            env: "MODEL_PRICE_MAP_FETCH_RETRIES",
            default: 2,
        },
    ),
    reader(
        "const:preloop.services.model_price_catalog:_REMOTE_TTL_SECONDS",
        Service::Int {
            env: "MODEL_PRICE_MAP_TTL_SECONDS",
            default: 21_600,
        },
    ),
    reader(
        "const:preloop.services.unpriced_model_alert:ALERT_COOLDOWN_HOURS",
        Service::Int {
            env: "UNPRICED_MODEL_ALERT_COOLDOWN_HOURS",
            default: 24,
        },
    ),
    reader(
        "settings:api_key_scope_enforcement",
        Service::ScopeEnforcement,
    ),
    reader("settings:database.url", Service::DatabaseUrl),
    reader(
        "settings:model_price_refresh_allowed_models",
        Service::PriceModels,
    ),
    reader("settings:otlp", Service::Otlp),
    reader(
        "settings:plugin_status_operator_token",
        Service::Presence {
            env: "PLUGIN_STATUS_OPERATOR_TOKEN",
            set: "<secret:set>",
            empty: "<secret:empty>",
        },
    ),
    reader(
        "settings:security.encryption_key",
        Service::Presence {
            env: "SECURITY__ENCRYPTION_KEY",
            set: "<set>",
            empty: "<empty>",
        },
    ),
    reader("settings:security.secret_key", Service::SecretKey),
    reader("settings:server.allowed_origins", Service::AllowedOrigins),
    reader(
        "settings:session_embedding_api_key",
        Service::Presence {
            env: "SESSION_EMBEDDING_API_KEY",
            set: "<set>",
            empty: "<empty>",
        },
    ),
    reader(
        "settings:session_embedding_batch_size",
        Service::IntClamp {
            env: "SESSION_EMBEDDING_BATCH_SIZE",
            default: 32,
            min: 1,
            max: 512,
        },
    ),
    reader(
        "settings:session_embedding_timeout_seconds",
        Service::Float {
            env: "SESSION_EMBEDDING_TIMEOUT_SECONDS",
            default: 30.0,
            rule: FloatRule::PositiveElseDefault,
        },
    ),
    reader("probe:logging_config", Service::LoggingConfig),
    reader("probe:side_engines", Service::SideEngines),
    reader("probe:vault_settings", Service::VaultSettings),
];

/// The port of one corpus reader, if it has been ported.
#[must_use]
pub fn service_reader(key: &str) -> Option<&'static ServiceReader> {
    SERVICE_READERS.iter().find(|r| r.key == key)
}

/// `os.getenv(env)`.
fn text(lookup: &Env, env: &str) -> Option<String> {
    lookup.get(env)
}

fn stripped_lower(raw: &str) -> String {
    py_strip(raw).to_lowercase()
}

fn parse_float(raw: &str) -> Option<f64> {
    py_float(raw)
}

fn parse_int(raw: &str) -> Option<i64> {
    py_int(raw).map(|n| n.saturating_i64())
}

/// Python's `str(float)` for the values the warnings print.
fn quoted(raw: &str) -> String {
    py_repr_str(raw)
}

impl ServiceReader {
    /// Read this service from `lookup`.
    ///
    /// # Errors
    /// [`ConfigError::Value`] when an import-time constant gets text that is
    /// not an integer.
    pub fn read(&self, lookup: &Env) -> Result<Outcome, ConfigError> {
        self.service.read(lookup)
    }
}

impl Service {
    #[allow(clippy::too_many_lines)] // one arm per reader shape
    fn read(self, lookup: &Env) -> Result<Outcome, ConfigError> {
        match self {
            Self::Flag { env, mode } => {
                Ok(Outcome::quiet(Value::Bool(read_flag(lookup, env, mode))))
            }
            Self::Telemetry => {
                let on = |env: &str| {
                    text(lookup, env).is_some_and(|v| TRUTHY.contains(&stripped_lower(&v).as_str()))
                };
                Ok(Outcome::quiet(Value::Bool(
                    on("PRELOOP_DISABLE_TELEMETRY") || on("DISABLE_VERSION_CHECK"),
                )))
            }
            Self::Ci => {
                let flagged = text(lookup, "CI")
                    .is_some_and(|v| TRUTHY.contains(&stripped_lower(&v).as_str()));
                let vendor = CI_VENDOR_VARS
                    .iter()
                    .any(|name| text(lookup, name).is_some_and(|v| !py_strip(&v).is_empty()));
                Ok(Outcome::quiet(Value::Bool(flagged || vendor)))
            }
            Self::FloatWarn {
                env,
                default,
                text: shown,
            } => Ok(match text(lookup, env) {
                None => Outcome::quiet(Value::Float(default)),
                Some(raw) => match parse_float(&raw) {
                    Some(n) => Outcome::quiet(Value::Float(n)),
                    None => Outcome {
                        value: Value::Float(default),
                        warnings: vec![format!(
                            "Invalid {env}={}; using default {shown}",
                            quoted(&raw)
                        )],
                    },
                },
            }),
            Self::PositiveIntWarn { env, default } => Ok(match text(lookup, env) {
                None => Outcome::quiet(Value::Int(default)),
                Some(raw) => match py_int(&raw).filter(|n| !n.is_negative() && n.to_f64() > 0.0) {
                    Some(n) => Outcome::quiet(Value::from_py_int(&n)),
                    None => Outcome {
                        value: Value::Int(default),
                        warnings: vec![format!(
                            "Invalid {env}={}; using default {default}",
                            quoted(&raw)
                        )],
                    },
                },
            }),
            Self::Float { env, default, rule } => {
                let parsed = text(lookup, env).map_or(Some(default), |raw| parse_float(&raw));
                let value = match (parsed, rule) {
                    (None, _) => default,
                    (Some(n), FloatRule::PositiveElseDefault) => {
                        if n > 0.0 {
                            n
                        } else {
                            default
                        }
                    }
                    (Some(n), FloatRule::NonNegative) => n.max(0.0),
                    (Some(n), FloatRule::FinitePositive) => {
                        if n.is_finite() && n > 0.0 {
                            n
                        } else {
                            default
                        }
                    }
                };
                Ok(Outcome::quiet(Value::Float(value)))
            }
            Self::Int { env, default } => match text(lookup, env) {
                None => Ok(Outcome::quiet(Value::Int(default))),
                Some(raw) => py_int(&raw)
                    .map(|n| Outcome::quiet(Value::from_py_int(&n)))
                    .ok_or(ConfigError::Value),
            },
            Self::Text { env, default, norm } => {
                let raw = text(lookup, env).unwrap_or_else(|| default.to_owned());
                let value = match norm {
                    Norm::Keep => raw,
                    Norm::Upper => raw.to_uppercase(),
                    Norm::LowerStrip => stripped_lower(&raw),
                };
                Ok(Outcome::quiet(Value::Str(value)))
            }
            Self::Role => {
                let role = stripped_lower(
                    &text(lookup, "PRELOOP_SERVICE_ROLE").unwrap_or_else(|| "all".to_owned()),
                );
                Ok(Outcome::quiet(Value::Str(if role.is_empty() {
                    "all".to_owned()
                } else {
                    role
                })))
            }
            Self::ExecutionDefault { env, usd } => Ok(execution_default(lookup, env, usd)),
            Self::Cidrs => Ok(cidrs(lookup)),
            Self::SentryRate => Ok(sentry_rate(lookup)),
            Self::SslVerify => Ok(Outcome::quiet(ssl_verify(lookup))),
            Self::InstallerStamps => {
                let mut stamps = Vec::new();
                for (env, key) in [
                    ("PRELOOP_INSTALL_STARTED_AT", "install_started_at"),
                    ("PRELOOP_INSTALL_COMPLETED_AT", "install_completed_at"),
                ] {
                    if let Some(v) = text(lookup, env) {
                        let v = py_strip(&v);
                        if !v.is_empty() {
                            stamps.push((key.to_owned(), Value::Str(v.to_owned())));
                        }
                    }
                }
                Ok(Outcome::quiet(Value::Map(stamps)))
            }
            Self::IntClamp {
                env,
                default,
                min,
                max,
            } => {
                let n = text(lookup, env).map_or(default, |raw| parse_int(&raw).unwrap_or(default));
                Ok(Outcome::quiet(Value::Int(n.max(min).min(max))))
            }
            Self::Presence { env, set, empty } => {
                let present = text(lookup, env).is_some_and(|v| !v.is_empty());
                Ok(Outcome::quiet(Value::Str(
                    (if present { set } else { empty }).to_owned(),
                )))
            }
            Self::ScopeEnforcement => {
                let raw = stripped_lower(
                    &text(lookup, "API_KEY_SCOPE_ENFORCEMENT")
                        .unwrap_or_else(|| "enforce".to_owned()),
                );
                let mode = if ["enforce", "audit", "off"].contains(&raw.as_str()) {
                    raw
                } else {
                    "enforce".to_owned()
                };
                Ok(Outcome::quiet(Value::Str(mode)))
            }
            Self::AllowedOrigins => {
                let raw = text(lookup, "ALLOWED_ORIGINS").unwrap_or_else(|| "*".to_owned());
                Ok(Outcome::quiet(Value::List(
                    raw.split(',').map(|o| Value::Str(o.to_owned())).collect(),
                )))
            }
            Self::PriceModels => price_models(lookup),
            Self::Otlp => Ok(Outcome::quiet(otlp(lookup))),
            Self::DatabaseUrl => Ok(database_url(lookup)),
            Self::SecretKey => secret_key(lookup),
            Self::RequestPool { kind } => Ok(request_pool(lookup, kind)),
            Self::PermissionPool { kind } => Ok(permission_pool(lookup, kind)),
            Self::SideEngines => Ok(side_engines(lookup)),
            Self::LoggingConfig => logging_config(lookup),
            Self::VaultSettings => vault_settings(lookup),
        }
    }
}

fn read_flag(lookup: &Env, env: &str, mode: FlagMode) -> bool {
    let raw = text(lookup, env);
    match mode {
        FlagMode::In(set) => raw.is_some_and(|v| set.contains(&stripped_lower(&v).as_str())),
        FlagMode::NotIn(set) => raw.is_none_or(|v| !set.contains(&stripped_lower(&v).as_str())),
        FlagMode::ExactTrue => raw.is_some_and(|v| v.to_lowercase() == "true"),
    }
}

fn execution_default(lookup: &Env, env: &str, usd: bool) -> Outcome {
    let environment = Value::Str("environment".to_owned());
    let pair = |value: Value| Value::List(vec![value, environment.clone()]);
    let ignored = |raw: &str, why: &str| Outcome {
        value: pair(Value::Null),
        warnings: vec![format!("Ignoring {env}={}: {why}", quoted(raw))],
    };
    let Some(raw) = text(lookup, env).filter(|r| !py_strip(r).is_empty()) else {
        return Outcome::quiet(pair(Value::Null));
    };
    let Some(number) = parse_float(&raw) else {
        return ignored(&raw, "not a number");
    };
    if !number.is_finite() {
        return ignored(&raw, "not a finite ceiling");
    }
    if number == 0.0 {
        return Outcome::quiet(pair(Value::Null));
    }
    let parsed = if usd {
        (number > 0.0).then_some(Value::Float(number))
    } else if number.fract() == 0.0 && number > 0.0 && number < 9.2e18 {
        #[allow(clippy::cast_possible_truncation)]
        Some(Value::Int(number as i64))
    } else {
        None
    };
    match parsed {
        Some(value) => Outcome::quiet(pair(value)),
        None => ignored(&raw, "not a positive ceiling"),
    }
}

/// `_prefix_from_prefix_string`: ASCII digits only, no sign, at most `max`.
fn prefix_length(text: &str, max: u32) -> Option<u32> {
    if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let digits = text.trim_start_matches('0');
    if digits.len() > 3 {
        return None;
    }
    let n = if digits.is_empty() {
        0
    } else {
        digits.parse().ok()?
    };
    (n <= max).then_some(n)
}

/// `_prefix_from_ip_int`: the length of a mask that is ones then zeros.
fn mask_length(mask: u32) -> Option<u32> {
    let length = 32 - mask.trailing_zeros().min(32);
    let ones = if length == 0 {
        0
    } else {
        u32::MAX << (32 - length)
    };
    (mask == ones).then_some(length)
}

/// An IPv4 mask: a prefix length, else a netmask (`255.255.0.0`), else a
/// hostmask (`0.0.255.255`), as `IPv4Network._make_netmask` tries them.
fn ipv4_prefix(text: &str) -> Option<u32> {
    if let Some(n) = prefix_length(text, 32) {
        return Some(n);
    }
    if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
        return None;
    }
    let mask = u32::from(text.parse::<Ipv4Addr>().ok()?);
    mask_length(mask).or_else(|| mask_length(!mask))
}

/// An IPv4 or IPv6 network as Python's `ip_network(token, strict=False)`
/// prints it: host bits cleared, IPv4 masks in any of their three forms,
/// IPv6 prefixes as a length only. An IPv6 scope id (`%eth0`) is kept only
/// when no host bits had to be cleared, because Python builds a fresh
/// address otherwise.
fn parse_network(token: &str) -> Option<String> {
    let (addr, mask) = match token.split_once('/') {
        Some((_, rest)) if rest.contains('/') => return None,
        Some((a, m)) => (a, Some(m)),
        None => (token, None),
    };
    if addr.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
        let ip = addr.parse::<Ipv4Addr>().ok()?;
        let len = mask.map_or(Some(32), ipv4_prefix)?;
        let bits = if len == 0 { 0 } else { u32::MAX << (32 - len) };
        return Some(format!("{}/{len}", Ipv4Addr::from(u32::from(ip) & bits)));
    }
    let (addr, scope) = match addr.split_once('%') {
        Some((_, scope)) if scope.is_empty() || scope.contains('%') => return None,
        Some((a, scope)) => (a, Some(scope)),
        None => (addr, None),
    };
    let ip = addr.parse::<Ipv6Addr>().ok()?;
    let len = mask.map_or(Some(128), |m| prefix_length(m, 128))?;
    let bits = if len == 0 {
        0
    } else {
        u128::MAX << (128 - len)
    };
    let network = u128::from(ip) & bits;
    Some(match scope {
        Some(scope) if network == u128::from(ip) => format!("{ip}%{scope}/{len}"),
        _ => format!("{}/{len}", Ipv6Addr::from(network)),
    })
}

/// `_allowed_endpoint_networks`, which reads the pydantic-filled setting.
fn cidrs(lookup: &Env) -> Outcome {
    let raw = lookup
        .setting("MODEL_ENDPOINT_ALLOWED_CIDRS")
        .unwrap_or_default();
    let mut networks = Vec::new();
    let mut warnings = Vec::new();
    for part in raw.split(',') {
        let token = py_strip(part);
        if token.is_empty() {
            continue;
        }
        match parse_network(token) {
            Some(network) => networks.push(Value::Str(network)),
            None => warnings.push(format!(
                "Ignoring invalid MODEL_ENDPOINT_ALLOWED_CIDRS entry {}",
                quoted(token)
            )),
        }
    }
    Outcome {
        value: Value::List(networks),
        warnings,
    }
}

fn sentry_rate(lookup: &Env) -> Outcome {
    let raw = text(lookup, "SENTRY_PROFILES_SAMPLE_RATE").unwrap_or_else(|| "0".to_owned());
    match parse_float(&raw).filter(|r| r.is_finite() && (0.0..=1.0).contains(r)) {
        Some(rate) => Outcome::quiet(Value::Float(rate)),
        None => Outcome {
            value: Value::Float(0.0),
            warnings: vec!["Invalid SENTRY_PROFILES_SAMPLE_RATE; profiling disabled".to_owned()],
        },
    }
}

fn ssl_verify(lookup: &Env) -> Value {
    let raw = stripped_lower(&text(lookup, "PRELOOP_SSL_VERIFY").unwrap_or_default());
    if FALSY.contains(&raw.as_str()) {
        return Value::Bool(false);
    }
    for env in ["SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"] {
        if let Some(path) = text(lookup, env) {
            let path = py_strip(&path);
            if !path.is_empty() {
                return Value::Str(path.to_owned());
            }
        }
    }
    Value::Null
}

/// `models.db.session._env_int` reads, in call order, with the warning each
/// fallback logs.
struct PoolEnv<'a> {
    lookup: &'a Env,
    warnings: Vec<String>,
}

impl<'a> PoolEnv<'a> {
    const fn new(lookup: &'a Env) -> Self {
        Self {
            lookup,
            warnings: Vec::new(),
        }
    }

    /// `int(os.getenv(name))`, or the default with a warning.
    fn int(&mut self, env: &str, default: i64) -> i64 {
        let Some(raw) = text(self.lookup, env) else {
            return default;
        };
        parse_int(&raw).unwrap_or_else(|| {
            self.warnings.push(format!(
                "Invalid {env}={}; using default {default}",
                quoted(&raw)
            ));
            default
        })
    }

    fn done(self, value: Value) -> Outcome {
        Outcome {
            value,
            warnings: self.warnings,
        }
    }
}

/// `_database_pool_kwargs`.
fn database_pool(ints: &mut PoolEnv<'_>) -> Vec<(String, Value)> {
    let size = ints.int("DATABASE_POOL_SIZE", 10);
    let overflow = ints.int("DATABASE_MAX_OVERFLOW", 20);
    let recycle = ints.int("DATABASE_POOL_RECYCLE", 1800);
    let timeout = ints.int("DATABASE_POOL_TIMEOUT", 5);
    vec![
        ("pool_size".to_owned(), Value::Int(size)),
        ("max_overflow".to_owned(), Value::Int(overflow)),
        ("pool_pre_ping".to_owned(), Value::Bool(true)),
        ("pool_recycle".to_owned(), Value::Int(recycle)),
        ("pool_timeout".to_owned(), Value::Int(timeout)),
        ("pool_use_lifo".to_owned(), Value::Bool(true)),
    ]
}

/// `_permission_pool_size`.
fn permission_pool_size(ints: &mut PoolEnv<'_>, kind: &str) -> i64 {
    ints.int(&format!("DATABASE_PERMISSION_{kind}_POOL_SIZE"), 2)
        .max(1)
}

fn set(map: &mut [(String, Value)], key: &str, value: Value) {
    if let Some(slot) = map.iter_mut().find(|(k, _)| k == key) {
        slot.1 = value;
    }
}

/// `_request_pool_kwargs`: the API and all roles give the permission pool's
/// slots up from the general pool.
fn request_pool(lookup: &Env, kind: &str) -> Outcome {
    let mut ints = PoolEnv::new(lookup);
    let mut pool = database_pool(&mut ints);
    let role = text(lookup, "PRELOOP_SERVICE_ROLE")
        .unwrap_or_else(|| "all".to_owned())
        .to_lowercase();
    if (role == "api" || role == "all")
        && let Value::Int(size) = pool[0].1
        && size > 0
    {
        let reserved = permission_pool_size(&mut ints, kind);
        set(&mut pool, "pool_size", Value::Int((size - reserved).max(1)));
    }
    ints.done(Value::Map(pool))
}

/// `_permission_pool_kwargs`.
fn permission_pool(lookup: &Env, kind: &str) -> Outcome {
    let mut ints = PoolEnv::new(lookup);
    let mut pool = database_pool(&mut ints);
    let size = permission_pool_size(&mut ints, kind);
    let timeout = ints.int("DATABASE_PERMISSION_POOL_TIMEOUT", 3);
    set(&mut pool, "pool_size", Value::Int(size));
    set(&mut pool, "max_overflow", Value::Int(0));
    set(&mut pool, "pool_timeout", Value::Int(timeout));
    ints.done(Value::Map(pool))
}

fn price_models(lookup: &Env) -> Result<Outcome, ConfigError> {
    let unset = || Ok(Outcome::quiet(Value::List(Vec::new())));
    let Some(raw) = lookup.setting("MODEL_PRICE_REFRESH_ALLOWED_MODELS") else {
        return unset();
    };
    // pydantic-settings decodes a list field with `json.loads`: text that is
    // not JSON (a comma-separated list, the empty string) stops startup, and
    // `null` counts as unset.
    let items = match loads(&raw).ok_or(ConfigError::Settings)? {
        PyJson::Null => return unset(),
        PyJson::List(items) => items,
        _ => return Err(ConfigError::Validation),
    };
    let models = items
        .into_iter()
        .map(|item| match item {
            PyJson::Str(name) => Ok(Value::Str(name)),
            _ => Err(ConfigError::Validation),
        })
        .collect::<Result<Vec<_>, _>>()?;
    Ok(Outcome::quiet(Value::List(models)))
}

fn otlp(lookup: &Env) -> Value {
    let first = |primary: &str, fallback: &str, default: &str| {
        text(lookup, primary)
            .filter(|v| !v.is_empty())
            .or_else(|| text(lookup, fallback))
            .unwrap_or_else(|| default.to_owned())
    };
    let enabled =
        text(lookup, "OTLP_ENABLED").is_some_and(|v| TRUTHY.contains(&v.to_lowercase().as_str()));
    let ratio = text(lookup, "OTLP_SAMPLER_RATIO")
        .map_or(Some(1.0), |raw| parse_float(&raw))
        .unwrap_or(1.0);
    let plain = |env: &str| text(lookup, env).unwrap_or_default();
    Value::Map(vec![
        ("enabled".to_owned(), Value::Bool(enabled)),
        (
            "endpoint".to_owned(),
            Value::Str(first("OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "")),
        ),
        (
            "protocol".to_owned(),
            Value::Str(first(
                "OTLP_PROTOCOL",
                "OTEL_EXPORTER_OTLP_PROTOCOL",
                "http/protobuf",
            )),
        ),
        (
            "headers".to_owned(),
            Value::Str(first("OTLP_HEADERS", "OTEL_EXPORTER_OTLP_HEADERS", "")),
        ),
        (
            "service_name".to_owned(),
            Value::Str(first("OTLP_SERVICE_NAME", "OTEL_SERVICE_NAME", "preloop")),
        ),
        (
            "service_namespace".to_owned(),
            Value::Str(plain("OTLP_SERVICE_NAMESPACE")),
        ),
        (
            "deployment_environment".to_owned(),
            Value::Str(plain("OTLP_DEPLOYMENT_ENVIRONMENT")),
        ),
        ("sampler_ratio".to_owned(), Value::Float(ratio)),
    ])
}

const DEFAULT_DATABASE_URL: &str = "postgresql+psycopg://postgres:postgres@localhost/preloop";

/// `urlsplit(url).username` and `.password`, for the one comparison the
/// settings make.
fn userinfo(url: &str) -> Option<(String, Option<String>)> {
    let rest = url.split_once("://")?.1;
    let netloc = rest.split(['/', '?', '#']).next()?;
    let (info, _host) = netloc.rsplit_once('@')?;
    Some(match info.split_once(':') {
        Some((user, password)) => (user.to_owned(), Some(password.to_owned())),
        None => (info.to_owned(), None),
    })
}

fn database_url(lookup: &Env) -> Outcome {
    let mut warnings = Vec::new();
    let url = if let Some(url) = text(lookup, "DATABASE_URL").filter(|u| !u.is_empty()) {
        url
    } else {
        warnings.push(
            "DATABASE_URL not set, using default: postgresql+psycopg://postgres:***@localhost/preloop"
                .to_owned(),
        );
        DEFAULT_DATABASE_URL.to_owned()
    };
    if userinfo(&url).is_some_and(|(user, password)| {
        user == "postgres" && password.as_deref() == Some("postgres")
    }) {
        warnings.push(
            "DATABASE_URL authenticates with the development default postgres credentials. \
             Set POSTGRES_PASSWORD (docker compose) or a real DATABASE_URL for any deployment \
             that leaves this machine."
                .to_owned(),
        );
    }
    Outcome {
        value: Value::Str(url),
        warnings,
    }
}

const DEV_SECRET_KEY: &str = "development_secret_key_do_not_use_in_production";
const PLACEHOLDER_SECRETS: &[&str] = &[
    "changethisinproduction",
    "developmentsecretkeydonotuseinproduction",
    "replaceme",
    "replacethis",
    "replacethisinproduction",
    "yourjwtsecret",
    "yoursecrethere",
    "changeme",
];
const PLACEHOLDER_MARKERS: &[&str] = &["changethis", "donotuseinproduction"];
const PLACEHOLDER_BANNER: &str = "============================================================\nINSECURE JWT CONFIGURATION: the configured signing key is a published placeholder. Anyone who can read the Helm chart or this repository can forge access tokens. Set a unique value with `openssl rand -hex 32` and pass it as environment.jwtSecret.\n============================================================";

fn is_placeholder_secret(secret: &str) -> bool {
    let normalized: String = py_strip(secret)
        .to_lowercase()
        .chars()
        .filter(|c| !matches!(c, '-' | '_'))
        .collect();
    !normalized.is_empty()
        && (PLACEHOLDER_SECRETS.contains(&normalized.as_str())
            || PLACEHOLDER_MARKERS.iter().any(|m| normalized.contains(m)))
}

/// The signing key is never reported, only that one resolved.
fn secret_key(lookup: &Env) -> Result<Outcome, ConfigError> {
    let environment = text(lookup, "ENVIRONMENT").unwrap_or_else(|| "development".to_owned());
    let mut warnings = Vec::new();
    let secret = if let Some(secret) = text(lookup, "SECRET_KEY").filter(|s| !s.is_empty()) {
        secret
    } else {
        if environment == "production" {
            return Err(ConfigError::Value);
        }
        warnings.push("SECRET_KEY not set, using default development key".to_owned());
        DEV_SECRET_KEY.to_owned()
    };
    if is_placeholder_secret(&secret) {
        if stripped_lower(&environment) == "production" {
            return Err(ConfigError::Value);
        }
        warnings.push(PLACEHOLDER_BANNER.to_owned());
    }
    Ok(Outcome {
        value: Value::Str("<set>".to_owned()),
        warnings,
    })
}

fn engine(size: i64, max_overflow: i64, timeout: i64, recycle: i64) -> Value {
    Value::Map(vec![
        ("size".to_owned(), Value::Int(size)),
        ("max_overflow".to_owned(), Value::Int(max_overflow)),
        ("timeout".to_owned(), Value::Int(timeout)),
        ("recycle".to_owned(), Value::Int(recycle)),
        ("pre_ping".to_owned(), Value::Bool(true)),
        ("pool".to_owned(), Value::Str("QueuePool".to_owned())),
    ])
}

/// The auth engine has its own pool; the health engine is one connection.
/// Python builds the health engine first, then the auth engine, and each
/// reads `DATABASE_POOL_RECYCLE` itself.
fn side_engines(lookup: &Env) -> Outcome {
    let mut ints = PoolEnv::new(lookup);
    let health_recycle = ints.int("DATABASE_POOL_RECYCLE", 1800);
    let health_timeout = ints.int("DATABASE_HEALTH_POOL_TIMEOUT", 3);
    let auth_size = ints.int("DATABASE_AUTH_POOL_SIZE", 2);
    let auth_overflow = ints.int("DATABASE_AUTH_MAX_OVERFLOW", 3);
    let auth_recycle = ints.int("DATABASE_POOL_RECYCLE", 1800);
    let auth_timeout = ints.int("DATABASE_AUTH_POOL_TIMEOUT", 3);
    ints.done(Value::Map(vec![
        (
            "auth".to_owned(),
            engine(auth_size, auth_overflow, auth_timeout, auth_recycle),
        ),
        (
            "health".to_owned(),
            engine(1, 0, health_timeout, health_recycle),
        ),
    ]))
}

/// `logging._nameToLevel`: the names `dictConfig` accepts, and their levels.
const LOG_LEVELS: &[(&str, i64)] = &[
    ("CRITICAL", 50),
    ("FATAL", 50),
    ("ERROR", 40),
    ("WARN", 30),
    ("WARNING", 30),
    ("INFO", 20),
    ("DEBUG", 10),
    ("NOTSET", 0),
];

/// `configure_logging`: `LOG_LEVEL` (default `INFO`) and `ROOT_LOG_LEVEL`
/// (default `WARNING`), each `str.upper()`ed and looked up by name. Any
/// other text makes `dictConfig` raise, which stops the server.
fn logging_config(lookup: &Env) -> Result<Outcome, ConfigError> {
    let level = |env: &str, default: &str| {
        let name = text(lookup, env)
            .unwrap_or_else(|| default.to_owned())
            .to_uppercase();
        LOG_LEVELS
            .iter()
            .find(|(n, _)| *n == name)
            .map(|(_, level)| Value::Int(*level))
            .ok_or(ConfigError::Value)
    };
    Ok(Outcome::quiet(Value::Map(vec![
        ("preloop".to_owned(), level("LOG_LEVEL", "INFO")?),
        ("root".to_owned(), level("ROOT_LOG_LEVEL", "WARNING")?),
    ])))
}

/// A Vault flag: `.lower() in ("true", "1", "t", "yes")`, no strip.
fn vault_flag(lookup: &Env, env: &str, default: &str) -> bool {
    let raw = text(lookup, env).unwrap_or_else(|| default.to_owned());
    ["true", "1", "t", "yes"].contains(&raw.to_lowercase().as_str())
}

fn vault_settings(lookup: &Env) -> Result<Outcome, ConfigError> {
    let string = |env: &str, default: &str| {
        Value::Str(text(lookup, env).unwrap_or_else(|| default.to_owned()))
    };
    let timeout = match text(lookup, "VAULT_KV_V2_TIMEOUT_SECONDS") {
        Some(raw) => parse_int(&raw).ok_or(ConfigError::Value)?,
        None => 5,
    };
    let token = text(lookup, "VAULT_KV_V2_TOKEN").unwrap_or_default();
    Ok(Outcome::quiet(Value::Map(vec![
        (
            "enabled".to_owned(),
            Value::Bool(vault_flag(lookup, "VAULT_KV_V2_ENABLED", "false")),
        ),
        ("url".to_owned(), string("VAULT_KV_V2_URL", "")),
        (
            "token".to_owned(),
            Value::Str(if token.is_empty() { "<empty>" } else { "<set>" }.to_owned()),
        ),
        ("namespace".to_owned(), string("VAULT_KV_V2_NAMESPACE", "")),
        ("mount".to_owned(), string("VAULT_KV_V2_MOUNT", "secret")),
        (
            "path_prefix".to_owned(),
            string("VAULT_KV_V2_PATH_PREFIX", ""),
        ),
        (
            "verify_tls".to_owned(),
            Value::Bool(vault_flag(lookup, "VAULT_KV_V2_VERIFY_TLS", "true")),
        ),
        (
            "ca_cert_path".to_owned(),
            string("VAULT_KV_V2_CA_CERT_PATH", ""),
        ),
        ("timeout_seconds".to_owned(), Value::Int(timeout)),
    ])))
}
