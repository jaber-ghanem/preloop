//! The model inventory a plain API key sees, and the three listing shapes.
//!
//! Ports, for a plain key (see [`crate::keys`]):
//! - `crud_ai_model.get_all_for_account`: the account's rows and the system
//!   rows, retired system rows left out, in the order the query gives
//!   (account rows first, then oldest first, then by id);
//! - `_principal_authorized_model_ids`: an API key without a managed agent
//!   never sees a subscription-bound (`is_principal_bound_oauth`) model;
//! - `resolve_ai_model_runtime`: the gateway block's `enabled` flag and the
//!   alias, which falls back to `provider/model_identifier`;
//! - `collect_subject_model_allowlists` and `allowlist_permits_model`: the
//!   key's own `allowed_models`, matched by alias spelling, id or name;
//! - `list_models`, `list_anthropic_models` and the Gemini list and lookup.

use gateway_core::py::strip;
use serde_json::{Map, Value, json};

/// Credential types bound to one managed agent
/// (`PRINCIPAL_BOUND_OAUTH_CREDENTIAL_TYPES`).
const PRINCIPAL_BOUND_CREDENTIAL_TYPES: [&str; 2] =
    ["oauth_openai_codex", "oauth_anthropic_claude_code"];

/// One `ai_model` row with the credential facts the inventory needs.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct ModelRow {
    /// `ai_model.id`.
    pub id: String,
    /// Whether `account_id` is null: a system (deployment-owned) model.
    pub system: bool,
    /// `ai_model.name`.
    pub name: Option<String>,
    /// `ai_model.provider_name`.
    pub provider_name: Option<String>,
    /// `ai_model.model_identifier`.
    pub model_identifier: Option<String>,
    /// `ai_model.meta_data`, parsed.
    pub meta_data: Value,
    /// `created_at` in microseconds since the epoch, read as UTC.
    pub created_us: Option<i64>,
    /// The credential's `secret_reference.secret_kind`, when it exists.
    pub secret_kind: Option<String>,
    /// The credential's `secret_reference.meta_data`, parsed.
    pub secret_meta: Value,
}

/// Python's truth value of a JSON value.
fn truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// A rough `str.casefold()`: lower case, with the sharp s folded.
fn casefold(text: &str) -> String {
    text.to_lowercase().replace('ß', "ss")
}

impl ModelRow {
    /// `meta_data` as a dict, else empty.
    fn meta(&self) -> Option<&Map<String, Value>> {
        self.meta_data.as_object()
    }

    /// `_get_gateway_config`: the `gateway` block when it is a dict.
    fn gateway(&self) -> Option<&Map<String, Value>> {
        self.meta()?.get("gateway")?.as_object()
    }

    /// `bool(gateway_config.get("enabled"))`.
    #[must_use]
    pub fn gateway_enabled(&self) -> bool {
        truthy(self.gateway().and_then(|g| g.get("enabled")))
    }

    /// `is_retired_system_model`.
    #[must_use]
    pub fn retired(&self) -> bool {
        self.system
            && (self.meta().and_then(|m| m.get("retired")) == Some(&Value::Bool(true))
                || self.gateway().and_then(|g| g.get("enabled")) == Some(&Value::Bool(false)))
    }

    /// `is_principal_bound_oauth`: a subscription credential only its
    /// managed agent may use.
    #[must_use]
    pub fn principal_bound(&self) -> bool {
        let Some(kind) = self.secret_kind.as_deref() else {
            return false;
        };
        if strip(kind).to_lowercase() != "ai_model_credentials" {
            return false;
        }
        self.secret_meta
            .get("credential_type")
            .and_then(Value::as_str)
            .map(strip)
            .is_some_and(|t| PRINCIPAL_BOUND_CREDENTIAL_TYPES.contains(&t))
    }

    /// The configured `model_alias`, stripped, when it is non-blank text.
    fn configured_alias(&self) -> Option<&str> {
        self.gateway()
            .and_then(|g| g.get("model_alias"))
            .and_then(Value::as_str)
            .map(strip)
            .filter(|a| !a.is_empty())
    }

    /// `_build_default_gateway_alias`: `provider/model_identifier`.
    #[must_use]
    pub fn default_alias(&self) -> String {
        let provider = match self.provider_name.as_deref() {
            Some(p) if !p.is_empty() => strip(p).to_lowercase(),
            _ => "openai".to_owned(),
        };
        let identifier = strip(self.model_identifier.as_deref().unwrap_or(""));
        if identifier.is_empty() {
            provider
        } else {
            format!("{provider}/{identifier}")
        }
    }

    /// `model_gateway_model_alias` of `resolve_ai_model_runtime`: the alias
    /// when the gateway is enabled for the model.
    #[must_use]
    pub fn gateway_alias(&self) -> Option<String> {
        if !self.gateway_enabled() {
            return None;
        }
        Some(
            self.configured_alias()
                .map_or_else(|| self.default_alias(), str::to_owned),
        )
        .filter(|alias| !alias.is_empty())
    }

    /// `gateway_model_alias_candidates`: every spelling that names the model.
    #[must_use]
    pub fn alias_candidates(&self) -> Vec<String> {
        let mut candidates: Vec<String> = Vec::new();
        let mut add = |c: String| {
            if !c.is_empty() && !candidates.contains(&c) {
                candidates.push(c);
            }
        };
        if let Some(alias) = self.gateway_alias() {
            add(strip(&alias).to_owned());
        }
        if let Some(alias) = self.configured_alias() {
            add(alias.to_owned());
        }
        let identifier = strip(self.model_identifier.as_deref().unwrap_or(""));
        if !identifier.is_empty() {
            add(identifier.to_owned());
            add(self.default_alias());
        }
        let mut tails = Vec::new();
        for alias in &candidates {
            if let Some((_, tail)) = alias.split_once('/') {
                let tail = strip(tail);
                if !tail.is_empty() {
                    tails.push(tail.to_owned());
                }
            }
        }
        for tail in tails {
            if !candidates.contains(&tail) {
                candidates.push(tail);
            }
        }
        candidates
    }

    /// `allowlist_entry_matches_model`.
    fn named_by(&self, entry: &str, candidates: &[String]) -> bool {
        let text = strip(entry);
        if text.is_empty() {
            return false;
        }
        let folded = casefold(text);
        if folded == casefold(&self.id) {
            return true;
        }
        let name = strip(self.name.as_deref().unwrap_or(""));
        if !name.is_empty() && folded == casefold(name) {
            return true;
        }
        candidates.iter().any(|c| c == text)
    }

    /// `allowlist_permits_model` with the model's own spellings as the
    /// requested ones, as `_allowlists_permit` calls it.
    fn permitted_by(&self, allowlist: &[String]) -> bool {
        if allowlist.is_empty() {
            return true;
        }
        let candidates = self.alias_candidates();
        candidates
            .iter()
            .any(|c| allowlist.iter().any(|e| e == strip(c)))
            || allowlist.iter().any(|e| self.named_by(e, &candidates))
    }
}

/// `normalize_allowed_models`: trimmed non-blank strings, first occurrence
/// kept. Anything but a list is no allowlist.
#[must_use]
pub fn normalize_allowed_models(raw: Option<&Value>) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    if let Some(Value::Array(items)) = raw {
        for item in items {
            if let Some(text) = item.as_str().map(strip)
                && !text.is_empty()
                && !out.iter().any(|seen| seen == text)
            {
                out.push(text.to_owned());
            }
        }
    }
    out
}

/// The key's own `allowed_models` from the account's `meta_data`
/// (`subject_governance.api_keys.<key id>`), the only governance scope a
/// plain key has.
#[must_use]
pub fn key_allowlist(account_meta: &Value, key_id: &str) -> Vec<String> {
    let config = account_meta
        .get("subject_governance")
        .and_then(Value::as_object)
        .and_then(|store| store.get("api_keys"))
        .and_then(Value::as_object)
        .and_then(|bucket| bucket.get(key_id))
        .and_then(Value::as_object);
    normalize_allowed_models(config.and_then(|c| c.get("allowed_models")))
}

/// The models a plain key may list, with their aliases, in inventory
/// order. `rows` come in the order of `get_all_for_account`.
#[must_use]
pub fn inventory(rows: &[ModelRow], allowlist: &[String]) -> Vec<(ModelRow, String)> {
    rows.iter()
        .filter(|row| !row.retired() && !row.principal_bound())
        .filter_map(|row| row.gateway_alias().map(|alias| (row, alias)))
        .filter(|(row, _)| row.permitted_by(allowlist))
        .map(|(row, alias)| (row.clone(), alias))
        .collect()
}

/// `GET /openai/v1/models`.
#[must_use]
pub fn openai_list(models: &[(ModelRow, String)]) -> Value {
    let data: Vec<Value> = models
        .iter()
        .map(|(row, alias)| {
            json!({
                "id": alias,
                "object": "model",
                "created": row.created_us.map_or(0, |us| us / 1_000_000),
                "owned_by": "preloop",
            })
        })
        .collect();
    json!({"object": "list", "data": data, "models": data})
}

/// `datetime.isoformat()` of a UTC time, with `Z` for `+00:00`.
#[must_use]
pub fn iso_utc(us: i64) -> String {
    let secs = us.div_euclid(1_000_000);
    let micros = us.rem_euclid(1_000_000);
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let time = format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    );
    if micros == 0 {
        format!("{time}Z")
    } else {
        format!("{time}.{micros:06}Z")
    }
}

/// Days since 1970-01-01 to a proleptic Gregorian date (Howard Hinnant's
/// `civil_from_days`).
fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

/// `GET /anthropic/v1/models`.
#[must_use]
pub fn anthropic_list(models: &[(ModelRow, String)]) -> Value {
    let data: Vec<Value> = models
        .iter()
        .map(|(row, alias)| {
            let display = row
                .name
                .as_deref()
                .filter(|n| !n.is_empty())
                .unwrap_or(alias);
            json!({
                "type": "model",
                "id": alias,
                "display_name": display,
                "created_at": row
                    .created_us
                    .map_or_else(|| "1970-01-01T00:00:00Z".to_owned(), iso_utc),
            })
        })
        .collect();
    let first = data.first().map_or(Value::Null, |d| d["id"].clone());
    let last = data.last().map_or(Value::Null, |d| d["id"].clone());
    json!({"data": data, "has_more": false, "first_id": first, "last_id": last})
}

/// `GeminiGatewayService._public_model_name`.
#[must_use]
pub fn gemini_public_name(alias: &str) -> &str {
    let name = strip(alias.strip_prefix("models/").unwrap_or(alias));
    name.split_once('/').map_or(name, |(_, rest)| rest)
}

/// `_to_gemini_model_metadata`.
#[must_use]
pub fn gemini_model(alias: &str) -> Value {
    let public = gemini_public_name(alias);
    json!({
        "name": format!("models/{public}"),
        "displayName": public,
        "description": "Preloop Gemini-compatible gateway model alias",
        "supportedGenerationMethods": ["generateContent", "streamGenerateContent"],
    })
}

/// `GET /gemini/v1beta/models`: the `OpenAI` listing, renamed.
#[must_use]
pub fn gemini_list(models: &[(ModelRow, String)]) -> Value {
    let list: Vec<Value> = models
        .iter()
        .map(|(_, alias)| gemini_model(alias))
        .collect();
    json!({"models": list})
}

/// `_resolve_gemini_model_alias` where it finds a model: the alias spelled
/// exactly, else the one alias with that public name. `None` when Python
/// has more to decide (no match, or several), so the request goes there.
/// Unlike the listing, the lookup applies no allowlist.
#[must_use]
pub fn gemini_lookup(models: &[(ModelRow, String)], requested: &str) -> Option<String> {
    let requested = gemini_public_name(requested);
    let mut matches = Vec::new();
    for (_, alias) in models {
        if alias == requested {
            return Some(alias.clone());
        }
        if gemini_public_name(alias) == requested {
            matches.push(alias);
        }
    }
    match matches.as_slice() {
        [only] => Some((*only).clone()),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn model(alias: &str, identifier: &str) -> ModelRow {
        ModelRow {
            id: "1F0E6C9A-0000-4000-8000-000000000001".to_lowercase(),
            name: Some(format!("Model {identifier}")),
            provider_name: Some("OpenAI".into()),
            model_identifier: Some(identifier.into()),
            meta_data: json!({"gateway": {"enabled": true, "model_alias": alias}}),
            created_us: Some(1_766_300_400_123_456),
            secret_meta: Value::Null,
            ..ModelRow::default()
        }
    }

    #[test]
    fn the_alias_falls_back_to_provider_and_identifier() {
        assert_eq!(
            model(" acme/x ", "x").gateway_alias().as_deref(),
            Some("acme/x")
        );
        assert_eq!(
            model("  ", "x-1").gateway_alias().as_deref(),
            Some("openai/x-1")
        );
        let mut row = model("", "");
        row.provider_name = None;
        assert_eq!(row.gateway_alias().as_deref(), Some("openai"));
        row.meta_data = json!({"gateway": {"enabled": "yes"}});
        assert!(row.gateway_enabled());
        row.meta_data = json!({"gateway": {"enabled": 0}});
        assert_eq!(row.gateway_alias(), None);
        row.meta_data = json!({"gateway": []});
        assert_eq!(row.gateway_alias(), None);
    }

    #[test]
    fn retired_system_models_and_bound_models_are_left_out() {
        let mut system = model("a/b", "b");
        system.system = true;
        assert!(!system.retired());
        system.meta_data["retired"] = json!(true);
        assert!(system.retired());
        system.meta_data = json!({"gateway": {"enabled": false}});
        assert!(system.retired());
        let mut owned = model("a/b", "b");
        owned.meta_data["retired"] = json!(true);
        assert!(!owned.retired());

        let mut bound = model("a/b", "b");
        bound.secret_kind = Some(" AI_Model_Credentials ".into());
        bound.secret_meta = json!({"credential_type": " oauth_anthropic_claude_code "});
        assert!(bound.principal_bound());
        bound.secret_meta = json!({"credential_type": "api_key"});
        assert!(!bound.principal_bound());
        bound.secret_kind = Some("other".into());
        bound.secret_meta = json!({"credential_type": "oauth_openai_codex"});
        assert!(!bound.principal_bound());
    }

    #[test]
    fn the_candidates_include_the_bare_tail() {
        let row = model("acme/alpha-chat", "alpha");
        assert_eq!(
            row.alias_candidates(),
            vec!["acme/alpha-chat", "alpha", "openai/alpha", "alpha-chat"]
        );
    }

    #[test]
    fn an_allowlist_matches_alias_tail_id_or_name() {
        let row = model("acme/alpha-chat", "alpha");
        let permits = |entries: &[&str]| {
            row.permitted_by(&entries.iter().map(|s| (*s).to_owned()).collect::<Vec<_>>())
        };
        assert!(permits(&[]));
        assert!(permits(&["acme/alpha-chat"]));
        assert!(permits(&["alpha-chat"]));
        assert!(permits(&["openai/alpha"]));
        assert!(permits(&["MODEL ALPHA"]));
        assert!(permits(&["1f0e6c9a-0000-4000-8000-000000000001"]));
        assert!(!permits(&["ACME/alpha-chat"]));
        assert!(!permits(&["beta"]));
    }

    #[test]
    fn normalize_drops_non_strings_blanks_and_repeats() {
        let raw = json!([" a ", null, 3, "", "a", "b"]);
        assert_eq!(normalize_allowed_models(Some(&raw)), vec!["a", "b"]);
        assert_eq!(
            normalize_allowed_models(Some(&json!("a"))),
            Vec::<String>::new()
        );
        let meta = json!({"subject_governance": {"api_keys": {"k": {"allowed_models": ["x"]}}}});
        assert_eq!(key_allowlist(&meta, "k"), vec!["x"]);
        assert_eq!(key_allowlist(&meta, "other"), Vec::<String>::new());
        assert_eq!(
            key_allowlist(&json!({"subject_governance": []}), "k"),
            Vec::<String>::new()
        );
    }

    #[test]
    fn the_listing_shapes() {
        let rows = [model("openai/a", "a"), model("openai/b", "b")];
        let inv = inventory(&rows, &[]);
        let openai = openai_list(&inv);
        assert_eq!(openai["data"][0]["created"], json!(1_766_300_400));
        assert_eq!(openai["models"], openai["data"]);
        let anthropic = anthropic_list(&inv);
        assert_eq!(
            anthropic["data"][0]["created_at"],
            json!("2025-12-21T07:00:00.123456Z")
        );
        assert_eq!(anthropic["first_id"], json!("openai/a"));
        assert_eq!(anthropic["last_id"], json!("openai/b"));
        let empty = anthropic_list(&[]);
        assert_eq!(empty["first_id"], Value::Null);
        assert_eq!(gemini_list(&inv)["models"][1]["name"], json!("models/b"));
    }

    #[test]
    fn iso_times_drop_a_zero_fraction() {
        assert_eq!(iso_utc(0), "1970-01-01T00:00:00Z");
        assert_eq!(iso_utc(951_782_400_000_001), "2000-02-29T00:00:00.000001Z");
    }

    #[test]
    fn the_gemini_lookup_finds_one_model_or_defers() {
        let inv = inventory(
            &[
                model("openai/a", "a"),
                model("acme/b", "b"),
                model("other/b", "b"),
            ],
            &[],
        );
        assert_eq!(gemini_lookup(&inv, "a").as_deref(), Some("openai/a"));
        assert_eq!(
            gemini_lookup(&inv, "models/openai/a").as_deref(),
            Some("openai/a")
        );
        assert_eq!(gemini_lookup(&inv, "b"), None);
        assert_eq!(gemini_lookup(&inv, "c"), None);
        assert_eq!(gemini_public_name("models/acme/x/y"), "x/y");
    }
}
