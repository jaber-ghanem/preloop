//! Redaction of credentials from text the gateway shows or stores (T2.3).
//!
//! Ported from `backend/preloop/utils/secret_scrubbing.py` and held to it by
//! the recorded [HTTP corpus](../../../../docs/architecture/gateway-migration/http-corpus.md).
//! Every upstream message the gateway surfaces passes through here first.
//!
//! Python spells two URL rules with a lookahead (`(?=@host)`), which the
//! `regex` crate does not have. They are matched with the `@host` tail
//! included and scanning resumes where Python's match would have ended, so
//! both implementations find the same matches.

use std::collections::BTreeMap;
use std::sync::LazyLock;

use regex::{Captures, Regex};

use crate::pyre;

const REDACTED: &str = "[REDACTED]";

/// Per-rule match counts, keyed by the same rule names as Python.
pub type RuleCounts = BTreeMap<String, usize>;

fn rx(pattern: &str) -> Regex {
    pyre::compile(pattern)
}

/// A token format. Python writes `\b` in front of most of them (and behind
/// one); the crate's `\b` disagrees with Python's about non-ASCII word
/// characters, so the boundary is checked by hand (see [`pyre::finditer`]).
struct TokenRule {
    rule: &'static str,
    pattern: Regex,
    replacement: String,
    start_boundary: bool,
    end_boundary: bool,
}

static TOKEN_RULES: LazyLock<Vec<TokenRule>> = LazyLock::new(|| {
    let rule = |rule: &'static str, pattern: &str, replacement: String| TokenRule {
        rule,
        start_boundary: pattern.starts_with(r"\b"),
        end_boundary: pattern.ends_with(r"\b"),
        pattern: rx(pattern.trim_start_matches(r"\b").trim_end_matches(r"\b")),
        replacement,
    };
    vec![
        rule(
            "github_fine_grained_pat",
            r"github_pat_[A-Za-z0-9_]{20,}",
            format!("github_pat_{REDACTED}"),
        ),
        rule(
            "github_token",
            r"\bgh[pousr]_[A-Za-z0-9]{20,}",
            format!("ghp_{REDACTED}"),
        ),
        rule(
            "gitlab_pat",
            r"\bglpat-[A-Za-z0-9_\-]{16,}",
            format!("glpat-{REDACTED}"),
        ),
        rule(
            "gitlab_token",
            r"\bgl(?:ptt|rt|soat|ft|imt|agent)-[A-Za-z0-9_\-]{16,}",
            format!("gl-token-{REDACTED}"),
        ),
        rule(
            "google_api_key",
            r"\bAIza[0-9A-Za-z_\-]{35}\b",
            format!("AIza{REDACTED}"),
        ),
        rule(
            "sk_key",
            r"\bsk-ant-[A-Za-z0-9_\-]{16,}",
            format!("sk-ant-{REDACTED}"),
        ),
        rule(
            "sk_key",
            r"\bsk-[A-Za-z0-9_\-]{20,}",
            format!("sk-{REDACTED}"),
        ),
        rule(
            "preloop_key",
            r"\bpreloop_[A-Za-z0-9_\-]{16,}",
            format!("preloop_{REDACTED}"),
        ),
    ]
});

// The `tail` group stands in for Python's lookahead.
static URL_WITH_PASSWORD: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]{0,63}://)(?P<user>[^⟦s⟧:/@]{1,256}):(?P<password>[^⟦s⟧/@]{1,4096})(?P<tail>@[^⟦s⟧/@]+)",
    )
});
static URL_TOKEN_ONLY: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]{0,63}://)(?P<user>[^⟦s⟧:/@]{1,4096})(?P<tail>@[^⟦s⟧/@]+)",
    )
});
static QUERY_SECRET: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r#"(?P<prefix>[?&])(?P<param>⟦i:key⟧|⟦i:api_key⟧|⟦i:access_token⟧)(?P<eq>=)(?P<value>[^⟦s⟧&"'<>]{1,4096})"#,
    )
});
static AUTH_HEADERS: LazyLock<Vec<(&'static str, Regex)>> = LazyLock::new(|| {
    vec![
        (
            "authorization_header",
            rx(
                r#"(?P<prefix>[Aa]uthorization:[⟦s⟧]*(?:[Bb]earer|[Tt]oken|[Bb]asic)[⟦s⟧]+)(?P<secret>[^⟦s⟧"']+)"#,
            ),
        ),
        (
            "private_token_header",
            rx(r#"(?P<prefix>PRIVATE-TOKEN:[⟦s⟧]*)(?P<secret>[^⟦s⟧"']+)"#),
        ),
        (
            "private_token_header",
            rx(r#"(?P<prefix>[Xx]-[Gg]itlab-[Tt]oken:[⟦s⟧]*)(?P<secret>[^⟦s⟧"']+)"#),
        ),
    ]
});
static PLACEHOLDER: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r"^(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\{\{[ \t]*[A-Za-z_][A-Za-z0-9_]*[ \t]*\}\}|\{[ \t]*[A-Za-z_][A-Za-z0-9_]*[ \t]*\}|%\([A-Za-z_][A-Za-z0-9_]*\)s|%s|<[A-Za-z_][A-Za-z0-9_]*>)$",
    )
});

const NON_SECRET_USERINFO: &[&str] = &[
    "git",
    "oauth2",
    "gitlab-ci-token",
    "x-access-token",
    "x-oauth-basic",
    "token",
    "user",
    "username",
];

fn is_existing_marker(value: &str) -> bool {
    value == REDACTED || value == "***REDACTED***"
}

fn count(counts: &mut RuleCounts, rule: &str, by: usize) {
    if by > 0 {
        *counts.entry(rule.to_owned()).or_insert(0) += by;
    }
}

/// `Regex.sub` for a pattern whose Python form ends in a lookahead.
///
/// `end` names the group where Python's match stops; `replace` returns the
/// text for `[match start, end)` or `None` to leave it unchanged.
fn sub_with_lookahead(
    regex: &Regex,
    text: &str,
    mut replace: impl FnMut(&Captures<'_>) -> Option<String>,
) -> String {
    let mut out = String::with_capacity(text.len());
    let mut last = 0;
    let mut position = 0;
    while position <= text.len() {
        let Some(caps) = regex.captures_at(text, position) else {
            break;
        };
        let whole = caps.get(0).expect("group 0");
        let end = caps.name("tail").expect("tail group").start();
        out.push_str(&text[last..whole.start()]);
        match replace(&caps) {
            Some(replacement) => out.push_str(&replacement),
            None => out.push_str(&text[whole.start()..end]),
        }
        last = end;
        position = end;
    }
    out.push_str(&text[last..]);
    out
}

fn redact_url_credentials(text: &str, counts: &mut RuleCounts) -> String {
    let mut hits = 0;
    let text = sub_with_lookahead(&URL_WITH_PASSWORD, text, |caps| {
        let password = &caps["password"];
        if PLACEHOLDER.is_match(password) || is_existing_marker(password) {
            return None;
        }
        hits += 1;
        Some(format!("{}{}:{REDACTED}", &caps["scheme"], &caps["user"]))
    });
    let text = sub_with_lookahead(&URL_TOKEN_ONLY, &text, |caps| {
        let user = &caps["user"];
        if is_existing_marker(user)
            || NON_SECRET_USERINFO.contains(&user.to_lowercase().as_str())
            || PLACEHOLDER.is_match(user)
        {
            return None;
        }
        hits += 1;
        Some(format!("{}{REDACTED}", &caps["scheme"]))
    });
    count(counts, "url_userinfo", hits);
    text
}

fn redact_query_params(text: &str, counts: &mut RuleCounts) -> String {
    let mut hits = 0;
    let out = QUERY_SECRET.replace_all(text, |caps: &Captures<'_>| {
        let value = &caps["value"];
        if PLACEHOLDER.is_match(value) || is_existing_marker(value) {
            return caps[0].to_owned();
        }
        hits += 1;
        format!(
            "{}{}{}{REDACTED}",
            &caps["prefix"], &caps["param"], &caps["eq"]
        )
    });
    let out = out.into_owned();
    count(counts, "url_query_secret", hits);
    out
}

/// Scrub `text` and name every masking, like Python's `scrub_with_rule_counts`.
#[must_use]
pub fn scrub_with_rule_counts(text: &str) -> (String, RuleCounts) {
    let mut counts = RuleCounts::new();
    if text.is_empty() {
        return (String::new(), counts);
    }
    let scrubbed = redact_url_credentials(text, &mut counts);
    let mut scrubbed = redact_query_params(&scrubbed, &mut counts);

    for (rule, pattern) in AUTH_HEADERS.iter() {
        let mut hits = 0;
        scrubbed = pattern
            .replace_all(&scrubbed, |caps: &Captures<'_>| {
                if is_existing_marker(&caps["secret"]) {
                    return caps[0].to_owned();
                }
                hits += 1;
                format!("{}{REDACTED}", &caps["prefix"])
            })
            .into_owned();
        count(&mut counts, rule, hits);
    }

    for token in TOKEN_RULES.iter() {
        let found = pyre::finditer(
            &token.pattern,
            &scrubbed,
            token.start_boundary,
            token.end_boundary,
        );
        if found.is_empty() {
            continue;
        }
        let mut out = String::with_capacity(scrubbed.len());
        let mut last = 0;
        for caps in &found {
            let Some(whole) = caps.get(0) else { continue };
            out.push_str(&scrubbed[last..whole.start()]);
            out.push_str(&token.replacement);
            last = whole.end();
        }
        out.push_str(&scrubbed[last..]);
        count(&mut counts, token.rule, found.len());
        scrubbed = out;
    }
    (scrubbed, counts)
}

/// Return `text` with known credential formats replaced by placeholders.
#[must_use]
pub fn scrub_secrets(text: &str) -> String {
    scrub_with_rule_counts(text).0
}

#[cfg(test)]
mod tests {
    use super::scrub_secrets;

    #[test]
    fn a_bearer_header_keeps_its_prefix() {
        assert_eq!(
            scrub_secrets("Authorization: Bearer abc.def"),
            "Authorization: Bearer [REDACTED]"
        );
    }

    #[test]
    fn empty_text_is_unchanged() {
        assert_eq!(scrub_secrets(""), "");
    }
}
