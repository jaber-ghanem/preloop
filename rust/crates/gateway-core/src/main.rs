//! Entry point for the Preloop Rust gateway.
//!
//! T0.5 ships the version surface and nothing else: enough for the CI lane
//! and the container build to be real, and no more than the migration plan
//! has decided. Serving arrives with T2.1.

use std::process::ExitCode;

fn main() -> ExitCode {
    let info = gateway_core::build_info();
    match std::env::args().nth(1).as_deref() {
        Some("--version" | "-V") | None => {
            println!("{info}");
            ExitCode::SUCCESS
        }
        Some(other) => {
            eprintln!("{info}: unknown argument {other:?}; this build serves no traffic yet");
            ExitCode::FAILURE
        }
    }
}
