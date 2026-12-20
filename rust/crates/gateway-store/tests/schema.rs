//! The store's queries against a database alembic has migrated.
//!
//! Set `PRELOOP_STORE_TEST_DATABASE_URL` (a `SQLAlchemy` or libpq URL of a
//! migrated database) to run them; without it they pass without running.
//! CI runs them in the Rust acceptance job, so a migration that renames or
//! retypes a column the gateway reads fails there. The contract suite
//! (`backend/tests/gateway_contract`) checks what the answers contain.

use std::time::Duration;

use gateway_store::{PoolShape, Store, StoreConfig, db::libpq_url};

const URL_ENV: &str = "PRELOOP_STORE_TEST_DATABASE_URL";

/// A store on the test database, or `None` to skip.
fn store() -> Option<Store> {
    let url = std::env::var(URL_ENV).ok().filter(|u| !u.is_empty())?;
    let shape = PoolShape {
        max_connections: 2,
        acquire_timeout: Duration::from_secs(10),
        max_lifetime: Duration::from_secs(60),
    };
    let config =
        StoreConfig::new(&libpq_url(&url), shape).unwrap_or_else(|e| panic!("{URL_ENV}: {e}"));
    Some(config.open())
}

/// An id no row has.
const NOBODY: &str = "00000000-0000-4000-8000-00000000dead";

#[tokio::test]
async fn every_query_runs_against_the_schema() {
    let Some(store) = store() else {
        eprintln!("{URL_ENV} is not set: skipped");
        return;
    };
    let token = "example-token-that-names-no-key";
    assert_eq!(store.key(token).await.map_err(|e| e.0), Ok(None));
    assert_eq!(
        gateway_store::authenticate(&store, token)
            .await
            .map_err(|e| e.0),
        Ok(None)
    );
    store
        .touch_key(NOBODY)
        .await
        .unwrap_or_else(|e| panic!("touch_key: {e}"));
    assert_eq!(
        store.account_meta(NOBODY).await.map_err(|e| e.0),
        Ok(serde_json::Value::Null)
    );
    let rows = store
        .models(NOBODY)
        .await
        .unwrap_or_else(|e| panic!("models: {e}"));
    // An unknown account sees only system rows.
    assert!(rows.iter().all(|row| row.system), "{rows:?}");
}
