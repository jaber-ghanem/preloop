//! API-key authentication for the requests the Rust gateway serves itself.
//!
//! The Python gateway authenticates a bearer in `get_user_from_token_if_valid_sync`
//! (`api/auth/jwt.py`) and `_resolve_bearer_context`
//! (`services/model_gateway_auth.py`). Rust ports the path of a *plain* key:
//! an account API key whose owner is an active user of the same account, with
//! no runtime session, managed agent, flow, tool set, machine authorization,
//! review or single-purpose scope attached. For such a key every one of
//! Python's checks reduces to the ones in [`KeyRow::plain`].
//!
//! Any other key, an unknown token, and every rejection go to Python, which
//! answers with its own error body. Rust never answers a 401 itself, so a
//! client sees exactly the errors it saw before.

use serde_json::Value;
use sha2::{Digest, Sha256};

/// How many leading characters of a token `key_prefix` stores
/// (`crud_api_key.build_key_prefix`).
pub const KEY_PREFIX_CHARS: usize = 12;

/// Scopes that change what a key may do on the gateway: approval decision
/// keys, device discovery and telemetry keys (single-purpose, refused), and
/// trusted upstream keys (their identity headers are read). A key holding
/// any of them goes to Python.
const SPECIAL_SCOPES: [&str; 4] = [
    "decide_approvals",
    "report_discovery",
    "telemetry:ingest",
    "model_gateway:trusted_upstream",
];

/// `context_data` keys the gateway never reads. A console MCP-client key
/// carries `interactive_member_id`; any other key means the key is bound to
/// something (a session, an agent, a flow, a review) that Python checks.
const INERT_CONTEXT_KEYS: [&str; 1] = ["interactive_member_id"];

/// What `api_key` and its owner's `user` row say about a presented key.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[allow(
    clippy::struct_excessive_bools,
    reason = "one field per column the checks read"
)]
pub struct KeyRow {
    /// `api_key.id`.
    pub id: String,
    /// `api_key.account_id`, if set.
    pub account_id: Option<String>,
    /// `api_key.is_active`.
    pub is_active: bool,
    /// Whether `expires_at` is set and before the current UTC time.
    pub expired: bool,
    /// `api_key.scopes`, as JSON text.
    pub scopes: Option<String>,
    /// `api_key.context_data`, as JSON text.
    pub context_data: Option<String>,
    /// `api_key.credential_type`.
    pub credential_type: Option<String>,
    /// Whether `credential_version` is set.
    pub has_credential_version: bool,
    /// Whether `ci_principal_id` is set.
    pub has_ci_principal: bool,
    /// `api_key.ci_actions`, as JSON text.
    pub ci_actions: Option<String>,
    /// Whether `tool_set_id` is set.
    pub has_tool_set: bool,
    /// The owner's `user.account_id`, when the user exists.
    pub user_account_id: Option<String>,
    /// The owner's `user.is_active`, when the user exists.
    pub user_active: Option<bool>,
}

/// A key the Rust gateway may serve: its id and account.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Principal {
    /// `api_key.id`, the key's governance subject.
    pub key_id: String,
    /// The account whose models the key sees.
    pub account_id: String,
}

/// JSON text that is absent or `null`.
fn json_none(text: Option<&str>) -> bool {
    text.is_none_or(|t| matches!(serde_json::from_str::<Value>(t), Ok(Value::Null)))
}

impl KeyRow {
    /// `requires_machine_authorization`: a CI or restricted credential, which
    /// the gateway's key lookup does not return.
    #[must_use]
    pub fn requires_machine_authorization(&self) -> bool {
        !matches!(self.credential_type.as_deref(), None | Some("legacy"))
            || self.has_credential_version
            || self.has_ci_principal
            || !json_none(self.ci_actions.as_deref())
    }

    /// Whether `scopes` holds a scope that changes gateway behaviour.
    fn has_special_scope(&self) -> bool {
        let Some(text) = self.scopes.as_deref() else {
            return false;
        };
        match serde_json::from_str::<Value>(text) {
            Ok(Value::Array(items)) => items
                .iter()
                .any(|item| item.as_str().is_some_and(|s| SPECIAL_SCOPES.contains(&s))),
            Ok(Value::Null) => false,
            // Not a list: Python's checks may read it some other way.
            _ => true,
        }
    }

    /// Whether `context_data` binds the key to anything.
    fn has_bound_context(&self) -> bool {
        let Some(text) = self.context_data.as_deref() else {
            return false;
        };
        match serde_json::from_str::<Value>(text) {
            Ok(Value::Null) => false,
            Ok(Value::Object(map)) => map
                .keys()
                .any(|key| !INERT_CONTEXT_KEYS.contains(&key.as_str())),
            // Python reads a non-dict as `{}`, but such a row is unexpected:
            // let Python decide.
            _ => true,
        }
    }

    /// The principal, when this key passes every check Python makes and has
    /// nothing attached that Rust has not ported. `None` sends the request
    /// to Python, which accepts or rejects it.
    #[must_use]
    pub fn plain(&self) -> Option<Principal> {
        let account_id = self.account_id.as_ref()?;
        let usable = self.is_active
            && !self.expired
            && !self.requires_machine_authorization()
            && !self.has_tool_set
            && !self.has_special_scope()
            && !self.has_bound_context()
            && self.user_active == Some(true)
            && self.user_account_id.as_ref() == Some(account_id);
        usable.then(|| Principal {
            key_id: self.id.clone(),
            account_id: account_id.clone(),
        })
    }
}

/// `crud_api_key.build_key_hash`: the SHA-256 of the token, in hex.
#[must_use]
pub fn key_hash(token: &str) -> String {
    let digest = Sha256::digest(token.as_bytes());
    let mut hex = String::with_capacity(64);
    for byte in digest {
        hex.push(char::from_digit(u32::from(byte >> 4), 16).unwrap_or('0'));
        hex.push(char::from_digit(u32::from(byte & 0xf), 16).unwrap_or('0'));
    }
    hex
}

/// `crud_api_key.build_key_prefix`: the first twelve code points.
#[must_use]
pub fn key_prefix(token: &str) -> &str {
    token
        .char_indices()
        .nth(KEY_PREFIX_CHARS)
        .map_or(token, |(end, _)| &token[..end])
}

/// Whether a token can be an API key at all: Python reads a token with a
/// `.` as a JWT, and an empty one as missing.
#[must_use]
pub fn may_be_api_key(token: &str) -> bool {
    !token.is_empty() && !token.contains('.')
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plain_row() -> KeyRow {
        KeyRow {
            id: "k".into(),
            account_id: Some("a".into()),
            is_active: true,
            scopes: Some("[]".into()),
            context_data: Some("{}".into()),
            credential_type: Some("legacy".into()),
            ci_actions: Some("null".into()),
            user_account_id: Some("a".into()),
            user_active: Some(true),
            ..KeyRow::default()
        }
    }

    #[test]
    fn a_plain_key_is_served() {
        assert_eq!(
            plain_row().plain(),
            Some(Principal {
                key_id: "k".into(),
                account_id: "a".into()
            })
        );
        let mut row = plain_row();
        row.context_data = Some(r#"{"interactive_member_id": "u"}"#.into());
        row.scopes = Some(r#"["mcp:read"]"#.into());
        row.credential_type = None;
        row.ci_actions = None;
        assert!(row.plain().is_some());
    }

    #[test]
    fn anything_python_checks_further_goes_to_python() {
        let cases: Vec<fn(&mut KeyRow)> = vec![
            |r| r.is_active = false,
            |r| r.expired = true,
            |r| r.credential_type = Some("ci".into()),
            |r| r.has_credential_version = true,
            |r| r.has_ci_principal = true,
            |r| r.ci_actions = Some("[]".into()),
            |r| r.has_tool_set = true,
            |r| r.scopes = Some(r#"["decide_approvals"]"#.into()),
            |r| r.scopes = Some(r#"["report_discovery"]"#.into()),
            |r| r.scopes = Some(r#"["telemetry:ingest"]"#.into()),
            |r| r.scopes = Some(r#"["model_gateway:trusted_upstream"]"#.into()),
            |r| r.scopes = Some(r#""x""#.into()),
            |r| r.context_data = Some(r#"{"runtime_session_id": "s"}"#.into()),
            |r| r.context_data = Some(r#"{"managed_agent_id": "m"}"#.into()),
            |r| r.context_data = Some(r#"{"read_only_review": true}"#.into()),
            |r| r.context_data = Some("[]".into()),
            |r| r.user_active = Some(false),
            |r| r.user_active = None,
            |r| r.user_account_id = Some("b".into()),
            |r| r.account_id = None,
        ];
        for (i, change) in cases.into_iter().enumerate() {
            let mut row = plain_row();
            change(&mut row);
            assert_eq!(row.plain(), None, "case {i}");
        }
    }

    #[test]
    fn hash_and_prefix_match_the_crud_layer() {
        assert_eq!(
            key_hash("abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(key_prefix("abcdefghijklmnop"), "abcdefghijkl");
        assert_eq!(key_prefix("short"), "short");
        assert_eq!(key_prefix("ééééééééééééé"), "éééééééééééé");
        assert!(may_be_api_key("abc"));
        assert!(!may_be_api_key("a.b"));
        assert!(!may_be_api_key(""));
    }
}
