//! T2.2 config diff: the Rust readers against the Python config corpus
//! (`backend/tests/fixtures/gateway_config/`).
//!
//! Every `settings:`, `call:`, `const:` and `probe:` reader in the corpus is either
//! ported (and every recorded case, warnings included, must match) or named in
//! `not_ported.json` with the reason. The list may only shrink: a reader that
//! is both ported and listed, or listed and gone, fails. A `call:` helper that
//! the corpus runs with an argument is keyed `reader|first argument`.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::PathBuf;

use gateway_core::config::{ConfigError, Env, Outcome, RoleFacts, Value, field, service_reader};
use serde_json::Value as Json;

/// The variables every recorded case starts from (`probe_child._CASE_DEFAULTS`);
/// a case removes one with a `null` value.
const CASE_DEFAULTS: &[(&str, &str)] = &[
    (
        "DATABASE_URL",
        "postgresql+psycopg://golden:golden@127.0.0.1:9/golden",
    ),
    ("SECRET_KEY", "config-corpus-signing-key-0123456789abcdef"),
];

/// Readers ported in another crate, where their types live, and replayed there.
const REPLAYED_ELSEWHERE: &[(&str, &str)] = &[(
    "probe:app_middleware",
    "gateway-http/tests/app_middleware.rs",
)];

/// The case key holding the text of the working directory's `.env`
/// (`probe_child.DOTENV_KEY`).
const DOTENV_KEY: &str = "<.env>";

/// The environment `probe_child` gives one case: the defaults, then the
/// reader's common variables, then the case's own, each assignment keeping a
/// name's first place (`os.environ.update`), a `null` removing it. Names that
/// differ only in case come in `env_order`, because pydantic keeps the later.
fn case_env(reader: &Json, case: &Json) -> Env {
    let mut env = Env::from_pairs(CASE_DEFAULTS.iter().copied());
    let own = case["env"].as_object().unwrap();
    let order: Vec<&str> = match case.get("env_order").and_then(Json::as_array) {
        Some(names) => names.iter().map(|n| n.as_str().unwrap()).collect(),
        None => own.keys().map(String::as_str).collect(),
    };
    assert_eq!(order.len(), own.len(), "env_order names every variable");
    let common = reader.get("common_env").and_then(Json::as_object);
    let mut merged: Vec<(&str, &Json)> = common
        .into_iter()
        .flatten()
        .map(|(k, v)| (k.as_str(), v))
        .collect();
    for name in order {
        let value = &own[name];
        match merged.iter_mut().find(|(k, _)| *k == name) {
            Some(slot) => slot.1 = value,
            None => merged.push((name, value)),
        }
    }
    let mut dotenv = None;
    for (name, value) in merged {
        if name == DOTENV_KEY {
            dotenv = value.as_str();
        } else {
            env.set(name.to_owned(), value.as_str().map(str::to_owned));
        }
    }
    match dotenv {
        Some(text) => env.with_dotenv(text),
        None => env,
    }
}

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures/gateway_config")
}

fn same(expected: &Json, got: &Value) -> bool {
    match (expected, got) {
        (Json::Null, Value::Null) => true,
        (Json::Bool(a), Value::Bool(b)) => a == b,
        (Json::String(a), Value::Str(b)) => a == b,
        (Json::Number(a), Value::Int(b)) => a.as_i64() == Some(*b),
        (Json::Number(a), Value::Float(b)) => a.as_f64().is_some_and(|a| (a - b).abs() < 1e-9),
        (Json::Object(a), Value::Float(b)) if a.len() == 1 && a.contains_key("$float") => {
            match a["$float"].as_str() {
                Some("nan") => b.is_nan(),
                Some("inf") => *b == f64::INFINITY,
                Some("-inf") => *b == f64::NEG_INFINITY,
                _ => false,
            }
        }
        (Json::Object(a), Value::Int(b)) if a.len() == 1 && a.contains_key("$int") => {
            a["$int"].as_str() == Some(b.to_string().as_str())
        }
        (Json::Object(a), Value::Big(b)) if a.len() == 1 && a.contains_key("$int") => {
            a["$int"].as_str() == Some(b.as_str())
        }
        (Json::Array(a), Value::List(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(x, y)| same(x, y))
        }
        (Json::Object(a), Value::Map(b)) => {
            a.len() == b.len() && b.iter().all(|(k, v)| a.get(k).is_some_and(|x| same(x, v)))
        }
        _ => false,
    }
}

fn reader_key(reader: &Json) -> String {
    let name = reader["reader"].as_str().unwrap();
    match reader
        .get("args")
        .and_then(|a| a.get(0))
        .and_then(Json::as_str)
    {
        Some(arg) => format!("{name}|{arg}"),
        None => name.to_owned(),
    }
}

/// The Rust port of one reader, if there is one.
fn read(key: &str, name: &str, lookup: &Env) -> Option<Result<Outcome, ConfigError>> {
    if name.starts_with("settings:")
        && let Some(f) = field(name)
    {
        return Some(f.parse(lookup).map(Outcome::quiet));
    }
    service_reader(key).map(|r| r.read(lookup))
}

#[test]
fn ported_readers_match_the_python_corpus() {
    let not_ported: BTreeMap<String, String> = serde_json::from_str(
        &fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/not_ported.json"),
        )
        .unwrap(),
    )
    .unwrap();
    for (key, reason) in &not_ported {
        assert!(reason.len() > 10, "{key} needs a reason");
    }

    let mut seen = BTreeSet::new();
    let mut failures = Vec::new();
    let mut checked = 0_usize;
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Json = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        let id = doc["id"].as_str().unwrap().to_owned();
        for reader in doc["readers"].as_array().into_iter().flatten() {
            let name = reader["reader"].as_str().unwrap();
            if !["settings:", "call:", "const:", "probe:"]
                .iter()
                .any(|p| name.starts_with(p))
            {
                continue;
            }
            let key = reader_key(reader);
            seen.insert(key.clone());
            if REPLAYED_ELSEWHERE.iter().any(|(k, _)| *k == key) {
                assert!(
                    !not_ported.contains_key(&key),
                    "{key} is replayed elsewhere; remove it from not_ported.json"
                );
                continue;
            }
            if read(&key, name, &Env::default()).is_none() {
                assert!(
                    not_ported.contains_key(&key),
                    "{id}: {key} is neither ported nor listed in not_ported.json"
                );
                continue;
            }
            assert!(
                !not_ported.contains_key(&key),
                "{key} is ported; remove it from not_ported.json"
            );
            for case in reader["cases"].as_array().unwrap() {
                let env = &case["env"];
                let lookup = case_env(reader, case);
                let got = read(&key, name, &lookup).unwrap();
                checked += 1;
                let expected_warnings: Vec<&str> = case
                    .get("warnings")
                    .and_then(Json::as_array)
                    .map_or_else(Vec::new, |w| w.iter().filter_map(Json::as_str).collect());
                let ok = match (case.get("error").and_then(Json::as_str), &got) {
                    (Some(class), Err(e)) => class == e.python_class(),
                    (None, Ok(o)) => {
                        same(&case["result"], &o.value)
                            && o.warnings
                                .iter()
                                .map(String::as_str)
                                .eq(expected_warnings.iter().copied())
                    }
                    _ => false,
                };
                if !ok {
                    failures.push(format!(
                        "{id} {key} env={env:?}: expected {case}, got {got:?}"
                    ));
                }
            }
        }
    }
    for stale in not_ported.keys().filter(|k| !seen.contains(*k)) {
        failures.push(format!(
            "not_ported.json names {stale}, which the corpus no longer has"
        ));
    }
    assert!(
        checked > 600,
        "only {checked} cases ran; is the corpus path right?"
    );
    assert!(
        failures.is_empty(),
        "{} differences:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn error_classes_name_the_python_exceptions() {
    assert_eq!(ConfigError::Value.python_class(), "ValueError");
    assert_eq!(ConfigError::Validation.python_class(), "ValidationError");
}

fn fixture(id: &str) -> Json {
    let path = corpus_dir().join(format!("{id}.json"));
    serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap()
}

fn facts_json(role: &str) -> Json {
    let f = RoleFacts::of(role);
    serde_json::json!({
        "background_passes_allowed": f.background_passes_allowed,
        "is_dedicated_gateway": f.is_dedicated_gateway,
        "serves_api_traffic": f.serves_api_traffic,
        "serves_gateway_traffic": f.serves_gateway_traffic,
    })
}

/// The `role` section: the predicates are ported; the routes are not (they
/// belong to T3.x), so their counts are a tripwire that forces a decision.
#[test]
fn role_predicates_match_the_python_corpus() {
    let gateway = fixture("gf.deploy.role_gateway");
    assert_eq!(gateway["role"]["role"], "gateway");
    assert_eq!(facts_json("gateway"), gateway["role"]["predicates"]);
    assert_eq!(
        gateway["role"]["routes"].as_array().unwrap().len(),
        22,
        "the gateway route table changed: decide which routes the port owes (T3.x)"
    );

    let diff = fixture("gf.deploy.role_api_diff");
    for role in ["gateway", "api", "all"] {
        assert_eq!(
            facts_json(role),
            diff["role"]["predicates"][role],
            "predicates for {role}"
        );
    }
    assert_eq!(diff["role"]["gateway_only"].as_array().unwrap().len(), 11);
    // A role that is none of the three matches no traffic predicate.
    let other = RoleFacts::of("worker");
    assert!(!other.serves_api_traffic && !other.serves_gateway_traffic);
    assert!(!other.background_passes_allowed);
}

/// The `static` section documents variables read outside the readers. Each
/// must be read by a recorded reader or named in `inert_env.json` with a reason.
#[test]
fn every_static_variable_is_read_or_declared_inert() {
    let inert: BTreeMap<String, String> = serde_json::from_str(
        &fs::read_to_string(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/inert_env.json"))
            .unwrap(),
    )
    .unwrap();
    for (name, reason) in &inert {
        assert!(reason.len() > 10, "{name} needs a reason");
    }
    let mut read_by_readers = BTreeSet::new();
    let mut statics = BTreeSet::new();
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Json = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        for reader in doc["readers"].as_array().into_iter().flatten() {
            for name in reader["env"].as_array().into_iter().flatten() {
                read_by_readers.insert(name.as_str().unwrap().to_owned());
            }
        }
        for entry in doc["static"].as_array().into_iter().flatten() {
            for name in entry["env"].as_array().unwrap() {
                statics.insert(name.as_str().unwrap().to_owned());
            }
        }
    }
    assert!(
        statics.len() >= 10,
        "only {} static variables",
        statics.len()
    );
    let mut failures = Vec::new();
    for name in &statics {
        let read = read_by_readers.contains(name);
        match (read, inert.contains_key(name)) {
            (false, false) => failures.push(format!(
                "{name} is read outside the readers: port it or add it to inert_env.json"
            )),
            (true, true) => failures.push(format!(
                "{name} is read by a reader; remove it from inert_env.json"
            )),
            _ => {}
        }
    }
    for name in inert.keys().filter(|n| !statics.contains(*n)) {
        failures.push(format!(
            "inert_env.json names {name}, which the corpus no longer has"
        ));
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// Startup validation must agree with the per-reader corpus: an environment
/// made of one recorded erroring case fails, and names that reader.
#[test]
fn startup_validation_reports_each_recorded_error() {
    use gateway_core::config::validate;
    let base = Env::from_pairs(CASE_DEFAULTS.iter().copied());
    assert!(validate(&base).is_ok(), "the baseline environment is valid");
    let mut failing_cases = 0;
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Json = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        for reader in doc["readers"].as_array().into_iter().flatten() {
            let name = reader["reader"].as_str().unwrap();
            if !name.starts_with("settings:") {
                continue;
            }
            let key = reader_key(reader);
            for case in reader["cases"].as_array().unwrap() {
                let Some(class) = case.get("error").and_then(Json::as_str) else {
                    continue;
                };
                let env = &case["env"];
                let lookup = case_env(reader, case);
                let Err(errors) = validate(&lookup) else {
                    panic!("{key} {env:?}: {class} expected, startup accepted it");
                };
                assert!(
                    errors
                        .iter()
                        .any(|e| e.reader == name && e.error.python_class() == class),
                    "{key} {env:?}: {class} not reported in {errors:?}"
                );
                failing_cases += 1;
            }
        }
    }
    assert!(
        failing_cases > 30,
        "only {failing_cases} erroring cases ran"
    );
}

/// Names the deployment manifests set. Each must be read by a recorded reader
/// or be declared inert, so a chart change cannot add a variable the port
/// ignores, and the listener the chart exposes is the one the binary binds.
#[test]
fn manifest_variables_are_read_or_declared_inert() {
    use gateway_core::config::{Port, ServerConfig};
    let inert: BTreeMap<String, String> = serde_json::from_str(
        &fs::read_to_string(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/inert_env.json"))
            .unwrap(),
    )
    .unwrap();
    let mut read_by_readers = BTreeSet::new();
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Json = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        for reader in doc["readers"].as_array().into_iter().flatten() {
            for name in reader["env"].as_array().into_iter().flatten() {
                read_by_readers.insert(name.as_str().unwrap().to_owned());
            }
        }
    }
    let helm = fixture("gf.deploy.helm_manifest");
    let deployment = &helm["manifests"]["helm_gateway"]["deployment"];
    let mut names = BTreeSet::new();
    for container in deployment["containers"].as_array().unwrap() {
        names.extend(container["env"].as_object().unwrap().keys().cloned());
    }
    names.extend(
        fixture("gf.deploy.db_pool")["manifests"]["helm_db_pool"]["gateway_env"]
            .as_object()
            .unwrap()
            .keys()
            .cloned(),
    );
    names.extend(
        fixture("gf.deploy.compose")["manifests"]["compose_gateway"]["environment"]
            .as_object()
            .unwrap()
            .keys()
            .cloned(),
    );
    assert!(names.len() > 20, "only {} manifest variables", names.len());
    let manifest_only: BTreeMap<String, String> = serde_json::from_str(
        &fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/manifest_only.json"),
        )
        .unwrap(),
    )
    .unwrap();
    for (name, reason) in &manifest_only {
        assert!(reason.len() > 10, "{name} needs a reason");
        assert!(
            names.contains(name),
            "manifest_only.json names {name}, which no manifest sets"
        );
        assert!(
            !read_by_readers.contains(name),
            "{name} is read by a reader; remove it from manifest_only.json"
        );
    }
    let unread: Vec<_> = names
        .iter()
        .filter(|n| {
            !read_by_readers.contains(*n)
                && !inert.contains_key(*n)
                && !manifest_only.contains_key(*n)
        })
        .collect();
    assert!(
        unread.is_empty(),
        "set by a manifest, read by no port reader: {unread:?}; port them or add them to manifest_only.json"
    );

    // The chart exposes the port the binary binds by default, and gives a
    // stream the whole total-seconds budget plus a margin before SIGKILL.
    let port = deployment["containers"][0]["ports"][0]["containerPort"]
        .as_i64()
        .unwrap();
    let defaults = ServerConfig::resolve(&Env::default(), None, None).unwrap();
    assert_eq!(defaults.port, Port::Number(u16::try_from(port).unwrap()));
    let env = &deployment["containers"][0]["env"];
    let total: i64 = env["RUNNER_MODEL_TOTAL_SECONDS"]
        .as_str()
        .unwrap()
        .parse()
        .unwrap();
    assert!(
        deployment["termination_grace_period_seconds"]
            .as_i64()
            .unwrap()
            > total,
        "the grace period must outlast the longest model stream"
    );
}
