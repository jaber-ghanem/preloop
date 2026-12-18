//! Entry point for the Preloop Rust gateway.
//!
//! `--version` answers with build provenance. With no argument the process
//! serves the skeleton router on `0.0.0.0:8000` (the Python gateway's
//! container port); configuration parity arrives with T2.2.

use std::process::ExitCode;

#[tokio::main]
async fn main() -> ExitCode {
    let info = gateway_core::build_info();
    match std::env::args().nth(1).as_deref() {
        Some("--version" | "-V") => {
            println!("{info}");
            ExitCode::SUCCESS
        }
        None => match gateway_http::serve(([0, 0, 0, 0], 8000).into()).await {
            Ok(()) => ExitCode::SUCCESS,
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
