//! Entry point for the Preloop Rust gateway.
//!
//! `--version` answers with build provenance. With no argument the process
//! validates its configuration the way the Python server does at startup,
//! binds `HOST:PORT`, serves the skeleton router behind the HSTS and CORS
//! middleware, and on SIGTERM drains open requests before exiting with the
//! signal's status.

use std::process::ExitCode;
use std::time::Duration;

use gateway_core::config::{Env, ServerConfig, Validated, validate};
use gateway_core::scrub::scrub_secrets;
use gateway_http::layer::with_gateway_middleware;
use gateway_http::middleware::GatewayMiddleware;
use gateway_http::serve::{Drain, serve_until, wait_for_signal};

/// Hard cap on the drain, in seconds, when `GATEWAY_DRAIN_CAP_SECONDS` is set.
/// Unset means no cap, like uvicorn.
const DRAIN_CAP_ENV: &str = "GATEWAY_DRAIN_CAP_SECONDS";

async fn run() -> Result<u8, String> {
    // Python's settings import reads the working directory's `.env` and
    // fails when it cannot.
    let lookup = Env::from_process().map_err(|e| format!(".env: {e}"))?;
    // Report every mistake at once: the readers, then the pieces this binary
    // builds itself.
    let mut problems = Vec::new();
    let validated = match validate(&lookup) {
        Ok(validated) => validated,
        Err(errors) => {
            problems.extend(errors.iter().map(ToString::to_string));
            Validated::default()
        }
    };
    let server = ServerConfig::from_env(&lookup)
        .map_err(|e| problems.push(format!("PORT: {}", e.python_class())))
        .ok();
    let middleware = GatewayMiddleware::from_env(&lookup)
        .map_err(|e| problems.push(format!("HSTS_*: {}", e.python_class())))
        .ok();
    let (Some(server), Some(middleware), true) = (server, middleware, problems.is_empty()) else {
        return Err(problems.join("; "));
    };
    for warning in &validated.warnings {
        eprintln!("warning: {}", scrub_secrets(warning));
    }
    let drain_cap = match lookup.get(DRAIN_CAP_ENV) {
        Some(raw) => Some(Duration::from_secs(
            raw.trim()
                .parse()
                .map_err(|_| format!("{DRAIN_CAP_ENV}: ValueError"))?,
        )),
        None => None,
    };
    let listener = tokio::net::TcpListener::bind(server.bind_address())
        .await
        .map_err(|e| format!("cannot bind {}: {e}", server.bind_address()))?;
    let app = with_gateway_middleware(gateway_http::router(), middleware);
    let stopped = serve_until(listener, app, wait_for_signal(), drain_cap)
        .await
        .map_err(|e| e.to_string())?;
    if stopped.drain == Drain::CapReached {
        eprintln!("drain cap reached; dropping open connections");
    }
    Ok(stopped.signal.exit_status())
}

#[tokio::main]
async fn main() -> ExitCode {
    let info = gateway_core::build_info();
    match std::env::args().nth(1).as_deref() {
        Some("--version" | "-V") => {
            println!("{info}");
            ExitCode::SUCCESS
        }
        None => match run().await {
            Ok(status) => ExitCode::from(status),
            Err(err) => {
                eprintln!("{info}: {err}");
                ExitCode::FAILURE
            }
        },
        Some(other) => {
            eprintln!("{info}: unknown argument {other:?}");
            ExitCode::FAILURE
        }
    }
}
