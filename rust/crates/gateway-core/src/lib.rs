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
pub mod pyip;
mod pyjson;
pub mod pylog;
mod pynum;
pub mod pyre;
mod pystr;

/// Python's text rules, for the crates that read request headers.
pub mod py {
    /// `str.strip()`, with Python's whitespace.
    #[must_use]
    pub fn strip(text: &str) -> &str {
        crate::pystr::py_strip(text)
    }

    /// `str(int(text))`, or `None` where `int()` raises.
    #[must_use]
    pub fn int_text(text: &str) -> Option<String> {
        crate::pynum::py_int(text).map(|n| n.to_string())
    }
}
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

/// The release Python reports as `SERVER_VERSION` and sends in
/// `Preloop-Server-Version`: the `VERSION` file the image was built from,
/// stamped in as `PRELOOP_RELEASE_VERSION`, or Python's own fallback
/// `0.8.0` when the build had none.
#[must_use]
pub fn release_version() -> &'static str {
    static VERSION: std::sync::LazyLock<String> = std::sync::LazyLock::new(|| {
        option_env!("PRELOOP_RELEASE_VERSION")
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map_or_else(|| "0.8.0".to_owned(), normalized_release)
    });
    &VERSION
}

/// What Python reads back from the installed package: the `VERSION` text
/// as packaging normalizes it (`1.1.0-rc.13` is `1.1.0rc13`), then
/// `normalize_release_version`, which restores the `SemVer` prerelease
/// spelling (`1.1.0-rc.13`). Text packaging would refuse is kept as is.
#[must_use]
pub fn normalized_release(raw: &str) -> String {
    static PEP440: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(
            r"(?ix)^v?
            (?P<release>[0-9]+(?:\.[0-9]+)*)
            (?:[-_.]?(?P<pre>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]*))?
            (?:-(?P<post_bare>[0-9]+)|[-_.]?(?:post|rev|r)[-_.]?(?P<post_n>[0-9]*))?
            (?:[-_.]?dev[-_.]?(?P<dev_n>[0-9]*))?
            (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?$",
        )
        .expect("valid pattern")
    });
    let number = |text: &str| text.trim_start_matches('0').parse::<u128>().unwrap_or(0);
    let Some(parts) = PEP440.captures(raw) else {
        return raw.to_owned();
    };
    let release: Vec<String> = parts["release"]
        .split('.')
        .map(|n| number(n).to_string())
        .collect();
    let mut out = release.join(".");
    let mut prerelease = None;
    if let Some(pre) = parts.name("pre") {
        let label = match pre.as_str().to_ascii_lowercase().as_str() {
            "alpha" | "a" => "a",
            "beta" | "b" => "b",
            _ => "rc",
        };
        let n = number(parts.name("pre_n").map_or("", |m| m.as_str()));
        prerelease = Some((label, n));
        out.push_str(label);
        out.push_str(&n.to_string());
    }
    if let Some(post) = parts.name("post_bare").or_else(|| parts.name("post_n")) {
        out.push_str(".post");
        out.push_str(&number(post.as_str()).to_string());
    }
    if let Some(dev) = parts.name("dev_n") {
        out.push_str(".dev");
        out.push_str(&number(dev.as_str()).to_string());
    }
    if let Some(local) = parts.name("local") {
        let local = local.as_str().to_ascii_lowercase().replace(['-', '_'], ".");
        out.push('+');
        out.push_str(&local);
    }
    // normalize_release_version: `X.Y.Z{a,b,rc}N[+local]` back to SemVer.
    let simple = release.len() == 3 && !out.contains(".post") && !out.contains(".dev");
    match prerelease {
        Some((label, n)) if simple => {
            let label = match label {
                "a" => "alpha",
                "b" => "beta",
                _ => "rc",
            };
            let local = parts.name("local").map_or_else(String::new, |l| {
                format!(
                    "+{}",
                    l.as_str().to_ascii_lowercase().replace(['-', '_'], ".")
                )
            });
            format!("{}-{label}.{n}{local}", release.join("."))
        }
        _ => out,
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn release_versions_read_back_as_python_reads_them() {
        // Each pair from packaging 2x Version() then normalize_release_version.
        for (raw, python) in [
            ("1.1.0-rc.13", "1.1.0-rc.13"),
            ("1.1.0", "1.1.0"),
            ("1.1.0-beta.2", "1.1.0-beta.2"),
            ("1.1.0-alpha.1", "1.1.0-alpha.1"),
            ("1.1.0rc1", "1.1.0-rc.1"),
            ("1.1.0.RC.3", "1.1.0-rc.3"),
            ("v1.2.3", "1.2.3"),
            ("01.2.3", "1.2.3"),
            ("1.1.0-pre4", "1.1.0-rc.4"),
            ("1.1.0-c5", "1.1.0-rc.5"),
            ("1.1.0rc", "1.1.0-rc.0"),
            ("1.2", "1.2"),
            ("1.2.3.4", "1.2.3.4"),
            ("1.1.0-rc.1+abc", "1.1.0-rc.1+abc"),
            ("1.1.0.post1", "1.1.0.post1"),
            ("1.1.0-dev3", "1.1.0.dev3"),
            ("1.1.0-preview2", "1.1.0-rc.2"),
            ("1.1.0.post", "1.1.0.post0"),
            ("1.1.0-1", "1.1.0.post1"),
        ] {
            assert_eq!(super::normalized_release(raw), python, "{raw}");
        }
    }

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
