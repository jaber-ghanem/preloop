//! Database access, API-key authentication and the model inventory of the
//! Preloop Rust gateway.
//!
//! The gateway reads the tables Python's gateway reads through its own
//! connection ([`db`]); alembic stays the only owner of the schema. What
//! is ported so far is the path of a plain API key ([`keys`]) and the model
//! listings ([`models`]). Anything else goes to the Python gateway.

pub mod db;
pub mod keys;
pub mod models;

pub use db::{PoolShape, Store, StoreConfig, StoreError};
pub use keys::{KeyRow, Principal};
pub use models::ModelRow;

/// The principal of a plain key, after recording its use; `None` when the
/// token names no key or a key Rust does not serve.
///
/// # Errors
/// When the database cannot be reached.
pub async fn authenticate(store: &Store, token: &str) -> Result<Option<Principal>, StoreError> {
    if !keys::may_be_api_key(token) {
        return Ok(None);
    }
    let Some(principal) = store.key(token).await?.as_ref().and_then(KeyRow::plain) else {
        return Ok(None);
    };
    store.touch_key(&principal.key_id).await?;
    Ok(Some(principal))
}

/// The models a principal may list, with their aliases, filtered by the
/// key's `allowed_models` when `governed`.
///
/// # Errors
/// When the database cannot be reached.
pub async fn listable_models(
    store: &Store,
    principal: &Principal,
    governed: bool,
) -> Result<Vec<(ModelRow, String)>, StoreError> {
    let rows = store.models(&principal.account_id).await?;
    let allowlist = if governed {
        models::key_allowlist(
            &store.account_meta(&principal.account_id).await?,
            &principal.key_id,
        )
    } else {
        Vec::new()
    };
    Ok(models::inventory(&rows, &allowlist))
}
