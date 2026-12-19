//! The middleware the gateway role mounts (`create_app`, role `gateway`).
//!
//! Python adds four middlewares to a dedicated gateway, outermost first:
//! HSTS, restricted CI auth, CORS and the CLI check-in release (the
//! server-version header sits outside all four). This module builds the two
//! configured from the environment (HSTS and CORS) from the same variables
//! Python reads. Restricted CI auth reads the database and waits for T1.x;
//! the check-in release only rewrites a 200 from `POST
//! /api/v1/cli/version-check`, a route the gateway does not serve yet.
//! [`crate::layer`] runs them.

use gateway_core::config::{ConfigError, Env, HstsSettings};

use crate::cors::CorsPolicy;

/// The middleware classes a dedicated gateway mounts, outermost first.
pub const GATEWAY_MIDDLEWARE: [&str; 4] = [
    "HSTSMiddleware",
    "RestrictedCiAuthMiddleware",
    "CORSMiddleware",
    "CliCheckinReleaseMiddleware",
];

/// The environment-driven middleware settings of the gateway role.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GatewayMiddleware {
    /// The HSTS policy.
    pub hsts: HstsSettings,
    /// The CORS policy.
    pub cors: CorsPolicy,
}

/// `os.getenv(name, "false").lower() == "true"`, as `create_app` reads
/// `DEV_MODE` and `ALLOW_ALL_ORIGINS` (no strip).
fn is_true(lookup: &Env, name: &str) -> bool {
    lookup.get(name).is_some_and(|v| v.to_lowercase() == "true")
}

impl GatewayMiddleware {
    /// Read the settings. `ALLOWED_ORIGINS` is not consulted: in Python it
    /// never reaches CORS, only `DEV_MODE` and `ALLOW_ALL_ORIGINS` do.
    ///
    /// # Errors
    /// The HSTS validation error, which stops startup in Python too.
    pub fn from_env(lookup: &Env) -> Result<Self, ConfigError> {
        Ok(Self {
            hsts: HstsSettings::from_env(lookup)?,
            cors: CorsPolicy::from_flags(
                is_true(lookup, "DEV_MODE"),
                is_true(lookup, "ALLOW_ALL_ORIGINS"),
            ),
        })
    }
}
