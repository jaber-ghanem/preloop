//! Shared types for the Preloop Rust gateway.
//!
//! The gateway is a drop-in replacement for the Python model gateway; see
//! `docs/architecture/gateway-migration/index.md`. This crate holds what every
//! other crate in the workspace needs and what no single one owns.
//!
//! Today that is build provenance. The Python gateway reports its version
//! through the API service's health and version surfaces, and T2.1 requires
//! the Rust binary to answer `--version` with the same three facts: what it
//! is, which release it was cut from, and which commit it was built at.

pub mod config;
pub mod errors;
#[rustfmt::skip]
mod pyclasses;
mod pyjson;
pub mod pylog;
mod pynum;
pub mod pyre;
mod pystr;
pub mod scrub;

use std::fmt;

/// Stand-in recorded when a build does not pass its commit through.
///
/// A build outside a git checkout — a release tarball, a `docker build` with
/// no build argument — has no commit to report. It records this rather than
/// an empty string, so a version line always has three readable fields and
/// "provenance was not supplied" never reads as "provenance is blank".
pub const UNKNOWN_GIT_SHA: &str = "unknown";

/// Environment variable a build sets to stamp the commit into the binary.
pub const GIT_SHA_ENV: &str = "PRELOOP_GATEWAY_GIT_SHA";

/// What the binary reports about its own build.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BuildInfo {
    /// Binary name, as it appears in a version line.
    pub name: &'static str,
    /// Crate version from the manifest.
    pub version: &'static str,
    /// Commit the binary was built at, or [`UNKNOWN_GIT_SHA`].
    pub git_sha: &'static str,
}

impl BuildInfo {
    /// Build provenance from explicit fields.
    ///
    /// An empty `git_sha` becomes [`UNKNOWN_GIT_SHA`]: an unset build
    /// argument reaches the compiler as an empty string, and a version line
    /// reading `preloop-gateway 0.0.0 ()` tells an operator nothing.
    #[must_use]
    pub const fn new(name: &'static str, version: &'static str, git_sha: &'static str) -> Self {
        Self {
            name,
            version,
            git_sha: if git_sha.is_empty() {
                UNKNOWN_GIT_SHA
            } else {
                git_sha
            },
        }
    }
}

impl fmt::Display for BuildInfo {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {} ({})", self.name, self.version, self.git_sha)
    }
}

/// Provenance of this build, resolved at compile time.
///
/// `option_env!` keeps the commit optional, so the workspace builds in a
/// checkout, in CI and in a container without a build script and without a
/// dependency.
#[must_use]
pub const fn build_info() -> BuildInfo {
    BuildInfo::new(
        "preloop-gateway",
        env!("CARGO_PKG_VERSION"),
        match option_env!("PRELOOP_GATEWAY_GIT_SHA") {
            Some(sha) => sha,
            None => UNKNOWN_GIT_SHA,
        },
    )
}

#[cfg(test)]
mod tests {
    use super::{BuildInfo, UNKNOWN_GIT_SHA, build_info};

    #[test]
    fn version_line_names_all_three_facts() {
        let info = BuildInfo::new("preloop-gateway", "1.2.3", "abc1234");
        assert_eq!(info.to_string(), "preloop-gateway 1.2.3 (abc1234)");
    }

    #[test]
    fn missing_commit_reads_as_unknown() {
        let info = BuildInfo::new("preloop-gateway", "1.2.3", "");
        assert_eq!(info.git_sha, UNKNOWN_GIT_SHA);
        assert_eq!(info.to_string(), "preloop-gateway 1.2.3 (unknown)");
    }

    #[test]
    fn this_build_reports_its_own_version() {
        let info = build_info();
        assert_eq!(info.name, "preloop-gateway");
        assert_eq!(info.version, env!("CARGO_PKG_VERSION"));
        assert_ne!(info.git_sha, "");
    }
}
