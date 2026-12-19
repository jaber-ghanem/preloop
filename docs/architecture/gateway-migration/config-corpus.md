# Gateway config contract corpus and settings inventory (T2.2, Python half)

Status: recorded 2026-12-18. The Rust half of T2.2 has ported every `settings:` reader and 43 of
the 47 `call:` and `const:` readers: `gateway-core::config` (the settings table) and
`gateway-core::config::services` (helpers, predicates and constants) are replayed, warnings
included, by `rust/crates/gateway-core/tests/config_corpus.rs`. `tests/not_ported.json` maps the
four service readers and four `probe:` readers left out to the reason. The `role` predicates and
the `static` section are checked too (`tests/inert_env.json` names the static variables the port
does not read). `drain` is replayed against a real listener in `gateway-http/tests/drain.rs`, and
`manifests` is cross-checked (variables, port, grace period) in `config_corpus.rs`. T2.2 is done.
Scope authority: [Gateway Rust Migration §4](index.md#4-drop-in-compatibility-contract-release-gate).
Companion to: [the golden wire corpus](corpus.md).

The wire corpus proves what the gateway does with a request. This corpus
proves what it does with its **environment**:
- which variables it reads;
- how each value is parsed, including the defaults, the spellings it accepts and what an invalid value does;
- what the gateway role mounts;
- how the shipped manifests deploy it;
- what happens to a stream in flight when the process is told to stop.

No request can prove any of that, so these 28 ids were the last ones pending
in T0.3b.

## Where things live

| Path | Role |
|---|---|
| `backend/tests/fixtures/gateway_config/*.json` | The corpus: one file per id, named by the id. |
| `backend/tests/gateway_config/cases.py` | The declarative cases: id → readers, static entries, role, manifests and drain. |
| `backend/tests/gateway_config/probe_child.py` | Evaluates readers in a clean interpreter. |
| `backend/tests/gateway_config/manifests.py` | Allowlisted extracts of `helm template`, the nginx locations and the Compose service. |
| `backend/tests/gateway_config/drain.py` | The SIGTERM drain on a real uvicorn. |
| `backend/tests/gateway_config/inventory.py` | The settings inventory. |
| `backend/tests/gateway_config/not_gateway.toml` | Variables the gateway can read that are not part of its contract, each with a reason, plus the acknowledged computed reads. |
| `backend/tests/gateway_config/fixture_schema.json` | The document schema. |

```bash
# replay (what CI does; the Helm cases skip without the helm binary)
pytest backend/tests/gateway_config/

# re-record after an intended change, then review the diff
PRELOOP_RECORD_GATEWAY_CONFIG=1 pytest backend/tests/gateway_config/test_config_corpus.py
```

The Helm cases run in CI's `helm-lint` lane, which has the pinned binary.
The drain case needs the database, and the backend shards provide one.

## The settings inventory

`test_settings_inventory.py` is T2.2's "config diff" on the Python side.
- It builds the list of every variable a **dedicated gateway process** can read.
- It fails unless each one is either claimed by a fixture case or excluded in `not_gateway.toml` with a reason.

It also fails in three more situations:
- a computed read (`os.getenv(f"…{x}")`, a helper taking the name as an argument) is not acknowledged with the names it can resolve to;
- an exclusion names a variable that is no longer read;
- a variable is both claimed and excluded.

A new gateway variable therefore cannot land without either a recorded contract or a stated reason the port may ignore it.

The inventory unions five sources, and each one catches what the others miss:
1. **Literal reads.** An AST scan of every module a gateway-role process loads finds `os.getenv`, `os.environ.get`, `os.environ[…]` and `in os.environ`. That module set is everything loaded after `create_app()` plus startup in a clean child (`PRELOOP_SERVICE_ROLE=gateway`), widened by the lazily imported hot-path modules.
2. **Helper calls.** Functions that read a variable named by their argument (`_env_int("API_USAGE_WORKERS", …)`) are found from the dynamic sites, and their literal call sites are added.
3. **A runtime trace.** `os.environ` is replaced in the child with a subclass that records every lookup made from `preloop` code during startup and a few probe requests.
4. **Pydantic's implicit fields.** `Settings` is a `BaseSettings`, and `from_env` passes only about half of its fields explicitly. Pydantic fills the rest from the environment by field name, case-insensitively, and from a `.env` file in the working directory. That is how `CODEX_UPSTREAM_WEBSOCKET*`, `MODEL_ENDPOINT_ALLOWED_CIDRS`, `GATEWAY_IDP_*` and `VERSION` are read.
5. **Computed reads.** These are keyed by `module:qualname` and acknowledged by hand.

At the recorded revision the inventory holds about 350 names and 31 computed
sites, across about 680 modules.

**Exclusions.** The exclusions are grouped by why they don't apply:
- agent execution;
- flow orchestration;
- runtime-session artifact uploads;
- background passes, which `background_passes_allowed` is false for on the gateway role;
- sign-up and integration routes;
- request rate limits, which apply to routes the gateway does not mount;
- the sync scanner and the migration runner;
- one pass-through.

One rule covers all of them. Pydantic parses every `Settings` field at startup on every role, so in Python a malformed value for an excluded field still stops the gateway. The Rust gateway will not read those fields, and that difference is accepted.

## Document format

```json
{
  "id": "gf.deploy.db_monitor",
  "kind": "config",
  "matrix_rows": ["C8"],
  "description": "…",
  "recorded_at_revision": "<git sha, ignored by replay>",
  "readers": [
    {
      "env": ["DB_MONITORING_ENABLED"],
      "reader": "call:preloop.services.db_pool_monitor:db_monitoring_enabled",
      "cases": [
        {"env": {}, "result": true},
        {"env": {"DB_MONITORING_ENABLED": "on"}, "result": true},
        {"env": {"DB_MONITORING_ENABLED": "maybe"}, "result": false}
      ]
    }
  ]
}
```

A document has at least one of five sections.

**`readers`**
- Each entry names the real code path that reads the variables:
  - `settings:<attr path>` is `Settings.from_env()` and then the attribute;
  - `call:<module>:<function>` calls a service that reads the environment itself;
  - `const:<module>:<NAME>` reloads a module-level constant;
  - `probe:<name>` reads an object the app builds, such as the CORS middleware.
- Every case runs in a fresh interpreter whose environment holds only `PATH`, `HOME`, a dummy database URL, a synthetic signing key and the case's variables. Values from the developer's shell cannot leak in.
- A case records `result` or the exception class as `error`, plus any `preloop` log warnings (standard logging and loguru, in the order they were logged).
- A `null` value in a case's `env` means unset.
- The `env` key `<.env>` is the text of a `.env` file in the working directory, which `Settings` reads for the fields pydantic fills.
- `env_order` lists a case's names in environment order when two differ only in case: pydantic matches names case-insensitively and keeps the later one.
- A reader with `"redacted": true` stores only `<set>` or `<empty>`.

**`static`**
- These are variables read outside anything callable: the `start_server` entry point, the lifespan's test gates, and libraries that read by pattern (`AWS_*`).
- Each is documented with its source and semantics.

**`role`**
- `role_gateway` records the gateway role's routes, middleware and `service_roles` predicates.
- `role_api_diff` records how the gateway differs from the API role.

**`manifests`**
- Allowlisted facts from `helm template` of the default values, with one override per extract where a resource is off by default (the HPA, the ingress).
- Also the nginx `location` blocks for the three provider prefixes, in the chart's configmap and in the Compose console template, and the Compose `gateway` service.
- Credential-named values become `<secret>`, and secret references keep only their name and key.

**`drain`**
- Described below.

## The drain

`gf.deploy.sigterm_drain` and `gf.stream.shutdown_drain` come from one run of
`drain.py`:

1. The parent seeds an account, a model and a runtime key with the golden harness, using `gf.openai.chat.stream.text`'s seed. It **commits** them, because the server runs in another process. The test transaction other suites roll back would be invisible to that process.
2. A spawned child runs `preloop.server.start_server` as a dedicated gateway on a socket the parent bound. NATS is stubbed and nothing else changes.
3. The loopback upstream holds the stream open after its first record. When that record reaches the client, the parent sends **SIGTERM** and waits until new connections are refused. It then releases the upstream and reads the rest of the stream.
4. After the child exits, the parent reads the account's usage rows and purges the account.

`sigterm_drain` records the operator's view:
- the listener refused new connections;
- the process was still alive while the stream was open;
- the stream completed after the signal;
- the process exited after the stream;
- uvicorn re-raised SIGTERM, which is how a graceful uvicorn exit looks to a supervisor.

`shutdown_drain` records the client's and the ledger's view:
- the normalized SSE frames through `[DONE]`;
- exactly one upstream request;
- exactly one `ApiUsage` row with status 200 and the provider's token counts.

Timing is recorded only as ordering and booleans.

**Fidelity:** this runs on one host. Kubernetes `preStop` hooks, the
termination grace period and endpoint removal are recorded as manifest facts
in `gf.deploy.helm_manifest`, not exercised.

## Recorded behavior worth knowing for the port

**CORS and roles**
- `ALLOWED_ORIGINS` is parsed into `Settings` but read by nothing on the gateway path, so it never reaches CORS.
  - Only `DEV_MODE` and `ALLOW_ALL_ORIGINS` change the policy.
  - The default allows the local console origins (`localhost:5173`, `127.0.0.1:5173`) and exposes `X-Preloop-Runtime-Session-Id`.
- `PRELOOP_SERVICE_ROLE` is stripped and lower-cased, and empty means `all`. An unknown role (`worker`) is returned as given and matches no `service_roles` predicate.
- Test mode is the exact string `true` in `TESTING`, and nothing else counts.

**Parsing and startup failures**
- Pydantic's implicit fields:
  - are read case-insensitively;
  - raise on an empty string for a bool or int, which stops startup;
  - need JSON for list fields, so a comma-separated `MODEL_PRICE_REFRESH_ALLOWED_MODELS` stops startup.
- `VERSION` overrides the packaged server version.
- An invalid integer passed explicitly by `from_env` (`DATABASE_POOL_SIZE=x`) raises at import, so the process does not start. The services' own helpers (`_env_int`, `_env_float`) log and fall back to the default instead. Both behaviors are recorded case by case.
- A `GATEWAY_IDP_CA_BUNDLE` path that does not exist raises when the JWKS client is built, rather than falling back to the system store.
- `GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS=0` is a validation error, not "off"; a non-number stops startup.

**Unused and computed values**
- The permission pools' sizes are a computed name, `DATABASE_PERMISSION_<SYNC|ASYNC>_POOL_SIZE`, and an invalid value falls back to the default.
