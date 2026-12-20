//! HTTP ingress for the Preloop Rust gateway.
//!
//! The process answers as uvicorn and Starlette answer for the gateway
//! role ([`access`], [`uvicorn`], [`layer`], [`starlette`]). It serves the
//! liveness probe `/api/v1/ping` itself and forwards every other request
//! to the Python gateway ([`backend`]), making the native upstream calls
//! Python hands back ([`handoff`]). The route groups named in
//! `PRELOOP_GATEWAY_NATIVE_ROUTES` it answers itself, from the database,
//! when the request is one it has ported ([`native`]).
//!
//! With the `test-routes` feature, which only test builds turn on,
//! `POST /__test/echo` returns its body: the process tests hold it open to
//! watch a drain, and every answer says which process gave it
//! (`x-preloop-test-served-by`).

pub mod access;
pub mod backend;
pub mod cors;
pub mod handoff;
pub mod headers;
pub mod layer;
pub mod middleware;
pub mod native;
pub mod ping;
pub mod proxy;
pub mod scope;
pub mod serve;
pub mod starlette;
pub mod uvicorn;

use axum::Router;

use crate::starlette::Route;

/// The test route's path, outside anything Python serves.
#[cfg(feature = "test-routes")]
pub const TEST_ECHO: &str = "/__test/echo";

/// The routes and the router that serves them.
pub struct App {
    /// The handlers.
    pub router: Router,
    /// What the router matches, as Starlette lists it.
    pub routes: Vec<Route>,
}

/// The gateway's routes, on the wall clock.
#[must_use]
pub fn app() -> App {
    app_with_clock(ping::system_clock())
}

/// The routes with an injected clock, for tests that fix the time.
#[must_use]
pub fn app_with_clock(clock: ping::Clock) -> App {
    #[allow(unused_mut)]
    let mut app = App {
        router: ping::routes(clock),
        routes: vec![ping::ROUTE],
    };
    #[cfg(feature = "test-routes")]
    {
        app.router = app.router.route(
            TEST_ECHO,
            axum::routing::post(|body: String| async { body }),
        );
        app.routes.push(Route {
            path: TEST_ECHO,
            methods: &["POST"],
        });
    }
    app
}
