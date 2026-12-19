//! T2.2: the `probe:app_middleware` reader of the config corpus, replayed
//! against [`GatewayMiddleware`]. The class list is the gateway role's; the
//! HSTS and CORS options are rendered the way the corpus records them.

use std::fs;
use std::path::PathBuf;

use gateway_core::config::Env;
use gateway_http::cors::{EXPOSED_HEADER, Origins};
use gateway_http::middleware::{GATEWAY_MIDDLEWARE, GatewayMiddleware};
use serde_json::{Value, json};

fn render(m: &GatewayMiddleware) -> Value {
    let origins = match m.cors.origins() {
        Origins::All => json!(["*"]),
        Origins::Listed(list) => json!(list),
    };
    let options = |class: &str| match class {
        "HSTSMiddleware" => Some(json!({
            "enabled": m.hsts.enabled,
            "include_subdomains": m.hsts.include_subdomains,
            "max_age": m.hsts.max_age_digits.as_ref().map_or_else(|| json!(m.hsts.max_age), |digits| json!({"$int": digits})),
            "preload": m.hsts.preload,
        })),
        "CORSMiddleware" => Some(json!({
            "allow_credentials": true,
            "allow_headers": ["*"],
            "allow_methods": ["*"],
            "allow_origins": origins,
            "expose_headers": [EXPOSED_HEADER],
        })),
        _ => None,
    };
    Value::Array(
        GATEWAY_MIDDLEWARE
            .iter()
            .map(|class| match options(class) {
                Some(options) => json!({"class": class, "options": options}),
                None => json!({"class": class}),
            })
            .collect(),
    )
}

#[test]
fn app_middleware_matches_the_python_corpus() {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_config/gf.deploy.http_runtime.json");
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    let reader = doc["readers"]
        .as_array()
        .unwrap()
        .iter()
        .find(|r| r["reader"] == "probe:app_middleware")
        .expect("the corpus has the app_middleware probe");
    let mut checked = 0;
    for case in reader["cases"].as_array().unwrap() {
        let env = case["env"].as_object().unwrap();
        let lookup = Env::from_pairs(
            env.iter()
                .filter_map(|(k, v)| v.as_str().map(|v| (k.clone(), v.to_owned()))),
        );
        let got = GatewayMiddleware::from_env(&lookup);
        match (case.get("error").and_then(Value::as_str), got) {
            (Some(class), Err(e)) => assert_eq!(class, e.python_class(), "{env:?}"),
            (None, Ok(m)) => assert_eq!(case["result"], render(&m), "{env:?}"),
            (want, got) => panic!("{env:?}: expected {want:?}, got {got:?}"),
        }
        checked += 1;
    }
    assert!(checked >= 10, "only {checked} cases ran");
}
