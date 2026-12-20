//! The gateway's own connection to the Preloop database.
//!
//! Alembic owns the schema; these queries only read it, except for
//! `api_key.last_used_at`, which every authenticated request moves, as
//! Python's `_authenticate_with_api_key` does. Every query names its
//! columns and casts JSON, UUID and time values in SQL, so a migration that
//! changes a column the gateway reads fails the store's database tests.

use std::time::Duration;

use gateway_core::config::Env;
use serde_json::Value;
use sqlx::postgres::{PgConnectOptions, PgPool, PgPoolOptions};
use sqlx::{ConnectOptions, Row};

use crate::keys::{KeyRow, key_hash, key_prefix};
use crate::models::ModelRow;

/// The development URL Python falls back to when `DATABASE_URL` is unset.
const DEFAULT_DATABASE_URL: &str = "postgresql+psycopg://postgres:postgres@localhost/preloop";

/// Why the store could not be set up or a query failed.
#[derive(Debug)]
pub struct StoreError(pub String);

impl std::fmt::Display for StoreError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl From<sqlx::Error> for StoreError {
    fn from(error: sqlx::Error) -> Self {
        Self(error.to_string())
    }
}

/// A `SQLAlchemy` URL (`postgresql+psycopg://...`) as libpq spells it.
#[must_use]
pub fn libpq_url(url: &str) -> String {
    let Some((scheme, rest)) = url.split_once("://") else {
        return url.to_owned();
    };
    let base = scheme.split('+').next().unwrap_or(scheme);
    format!("{base}://{rest}")
}

/// `int(os.getenv(name, default))`, falling back on unreadable values (the
/// settings check at startup reports those).
fn env_int(env: &Env, name: &str, default: u64) -> u64 {
    env.get(name)
        .and_then(|raw| raw.trim().parse().ok())
        .unwrap_or(default)
}

/// The pool's shape, from the variables `_database_pool_kwargs` reads:
/// `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW` connections at most,
/// `DATABASE_POOL_TIMEOUT` seconds to wait for one, `DATABASE_POOL_RECYCLE`
/// seconds before one is replaced. Connections are checked before use, as
/// `pool_pre_ping` does.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PoolShape {
    /// Connections at most.
    pub max_connections: u32,
    /// How long a request waits for a connection.
    pub acquire_timeout: Duration,
    /// How long a connection lives.
    pub max_lifetime: Duration,
}

impl PoolShape {
    /// The shape the environment asks for.
    #[must_use]
    pub fn from_env(env: &Env) -> Self {
        let size = env_int(env, "DATABASE_POOL_SIZE", 10);
        let overflow = env_int(env, "DATABASE_MAX_OVERFLOW", 20);
        Self {
            max_connections: u32::try_from(size + overflow).unwrap_or(u32::MAX).max(1),
            acquire_timeout: Duration::from_secs(env_int(env, "DATABASE_POOL_TIMEOUT", 5)),
            max_lifetime: Duration::from_secs(env_int(env, "DATABASE_POOL_RECYCLE", 1800)),
        }
    }
}

/// The connection pool and the gateway's queries.
#[derive(Debug, Clone)]
pub struct Store {
    pool: PgPool,
}

/// JSON text, parsed; anything unreadable reads as `null`.
fn parse(text: Option<String>) -> Value {
    text.and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Null)
}

/// Where the store connects and how its pool is shaped, read at startup.
/// [`StoreConfig::open`] builds the pool, inside the async runtime.
#[derive(Debug, Clone)]
pub struct StoreConfig {
    options: PgConnectOptions,
    shape: PoolShape,
}

impl StoreConfig {
    /// `DATABASE_URL` (Python's development default when unset) and the
    /// pool variables.
    ///
    /// # Errors
    /// When the URL cannot be read.
    pub fn from_env(env: &Env) -> Result<Self, StoreError> {
        let url = env
            .get("DATABASE_URL")
            .filter(|u| !u.is_empty())
            .unwrap_or_else(|| DEFAULT_DATABASE_URL.to_owned());
        Self::new(&libpq_url(&url), PoolShape::from_env(env))
    }

    /// A libpq URL and a pool shape.
    ///
    /// # Errors
    /// When the URL cannot be read.
    pub fn new(url: &str, shape: PoolShape) -> Result<Self, StoreError> {
        let options = url
            .parse::<PgConnectOptions>()
            .map_err(|e| StoreError(format!("DATABASE_URL: {e}")))?
            .application_name("preloop-gateway")
            .disable_statement_logging();
        Ok(Self { options, shape })
    }

    /// The pool. Connections open on first use, so a database that is down
    /// does not stop the gateway from starting. Call it inside the Tokio
    /// runtime: the pool starts its upkeep task there.
    #[must_use]
    pub fn open(&self) -> Store {
        let pool = PgPoolOptions::new()
            .max_connections(self.shape.max_connections)
            .min_connections(0)
            .acquire_timeout(self.shape.acquire_timeout)
            .max_lifetime(self.shape.max_lifetime)
            .test_before_acquire(true)
            .connect_lazy_with(self.options.clone());
        Store { pool }
    }
}

impl Store {
    /// The key a token names (`crud_api_key.get_by_key`), with its owner.
    ///
    /// # Errors
    /// When the database cannot be reached.
    pub async fn key(&self, token: &str) -> Result<Option<KeyRow>, StoreError> {
        let row = sqlx::query(
            r#"SELECT k.id::text AS id, k.account_id::text AS account_id,
                      k.is_active,
                      (k.expires_at IS NOT NULL
                       AND k.expires_at < (now() AT TIME ZONE 'UTC')) AS expired,
                      k.scopes::text AS scopes, k.context_data::text AS context_data,
                      k.credential_type, k.credential_version IS NOT NULL AS has_version,
                      k.ci_principal_id IS NOT NULL AS has_ci_principal,
                      k.ci_actions::text AS ci_actions,
                      k.tool_set_id IS NOT NULL AS has_tool_set,
                      u.account_id::text AS user_account_id, u.is_active AS user_active
                 FROM api_key k LEFT JOIN "user" u ON u.id = k.user_id
                WHERE k.key_prefix = $1 AND k.key_hash = $2
                LIMIT 1"#,
        )
        .bind(key_prefix(token))
        .bind(key_hash(token))
        .fetch_optional(&self.pool)
        .await?;
        row.map(|r| {
            Ok(KeyRow {
                id: r.try_get("id")?,
                account_id: r.try_get("account_id")?,
                is_active: r.try_get::<Option<bool>, _>("is_active")?.unwrap_or(false),
                expired: r.try_get::<Option<bool>, _>("expired")?.unwrap_or(false),
                scopes: r.try_get("scopes")?,
                context_data: r.try_get("context_data")?,
                credential_type: r.try_get("credential_type")?,
                has_credential_version: r.try_get("has_version")?,
                has_ci_principal: r.try_get("has_ci_principal")?,
                ci_actions: r.try_get("ci_actions")?,
                has_tool_set: r.try_get("has_tool_set")?,
                user_account_id: r.try_get("user_account_id")?,
                user_active: r.try_get("user_active")?,
            })
        })
        .transpose()
        .map_err(|e: sqlx::Error| e.into())
    }

    /// Record a use of the key, as `_authenticate_with_api_key` does:
    /// `last_used_at = datetime.now(UTC)`, stored in a column without a time
    /// zone, which Postgres converts in the session's time zone.
    ///
    /// # Errors
    /// When the database cannot be reached.
    pub async fn touch_key(&self, key_id: &str) -> Result<(), StoreError> {
        sqlx::query("UPDATE api_key SET last_used_at = now()::timestamp WHERE id = $1::uuid")
            .bind(key_id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// The account's `meta_data` (governance lives there).
    ///
    /// # Errors
    /// When the database cannot be reached.
    pub async fn account_meta(&self, account_id: &str) -> Result<Value, StoreError> {
        let text: Option<Option<String>> =
            sqlx::query_scalar("SELECT meta_data::text FROM account WHERE id = $1::uuid")
                .bind(account_id)
                .fetch_optional(&self.pool)
                .await?;
        Ok(parse(text.flatten()))
    }

    /// `crud_ai_model.get_all_for_account` without the retirement filter
    /// (applied by [`crate::models::inventory`]), with each model's
    /// credential facts.
    ///
    /// # Errors
    /// When the database cannot be reached.
    pub async fn models(&self, account_id: &str) -> Result<Vec<ModelRow>, StoreError> {
        let rows = sqlx::query(
            r"SELECT m.id::text AS id, m.account_id IS NULL AS system, m.name,
                     m.provider_name, m.model_identifier, m.meta_data::text AS meta_data,
                     (extract(epoch FROM m.created_at) * 1000000)::bigint AS created_us,
                     s.secret_kind, s.meta_data::text AS secret_meta
                FROM ai_model m
                LEFT JOIN secret_reference s ON s.id = m.credentials_secret_id
               WHERE m.account_id = $1::uuid OR m.account_id IS NULL
               ORDER BY (m.account_id IS NULL) ASC, m.created_at ASC, m.id ASC",
        )
        .bind(account_id)
        .fetch_all(&self.pool)
        .await?;
        rows.into_iter()
            .map(|r| {
                Ok(ModelRow {
                    id: r.try_get("id")?,
                    system: r.try_get("system")?,
                    name: r.try_get("name")?,
                    provider_name: r.try_get("provider_name")?,
                    model_identifier: r.try_get("model_identifier")?,
                    meta_data: parse(r.try_get("meta_data")?),
                    created_us: r.try_get("created_us")?,
                    secret_kind: r.try_get("secret_kind")?,
                    secret_meta: parse(r.try_get("secret_meta")?),
                })
            })
            .collect::<Result<Vec<_>, sqlx::Error>>()
            .map_err(Into::into)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sqlalchemy_urls_become_libpq_urls() {
        assert_eq!(
            libpq_url("postgresql+psycopg://u:p@h:5432/db?sslmode=require"),
            "postgresql://u:p@h:5432/db?sslmode=require"
        );
        assert_eq!(libpq_url("postgres://h/db"), "postgres://h/db");
    }
}
