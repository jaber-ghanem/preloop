# Gateway golden wire corpus (T0.3)

Status: T0.3a complete (harness + OpenAI slice, 2026-12-15); T0.3b complete (2026-12-18: every reserved id recorded, the last 28 in the [config corpus](config-corpus.md)).
Scope authority: [Gateway Rust Migration §4](index.md#4-drop-in-compatibility-contract-release-gate).
Inventory: [gateway migration matrix](matrix.md).

The corpus is the executable form of the drop-in contract. Each file records
one complete gateway interaction taken from the current Python implementation:
what the client sent, what the gateway forwarded upstream, what the upstream
answered, what the client received, and what the database held afterwards.
G1 (route and protocol parity), G2 (wire fidelity) and the persistence half of
G4 are defined as checks over these files, and T1.6's parity harness consumes
them. Until the Rust data plane exists, replaying them holds the Python
gateway to its own recorded behavior.

## Where things live

| Path | Role |
|---|---|
| `backend/tests/fixtures/gateway_golden/*.json` | The corpus. One file per `gf.*` id, named by the id. |
| `backend/tests/gateway_golden/` | Recorder, replay suite and coverage gate. |
| `backend/tests/gateway_golden/fixture_schema.json` | The published document schema. |
| `backend/tests/gateway_golden/pending.toml` | Reserved ids not yet recorded, with reasons. |
| `backend/tests/fixtures/gateway_config/*.json` | The config and deployment contracts (T2.2), counted with this corpus; see [the config corpus](config-corpus.md). |

## Recording and replaying

The suite has one code path. Without the opt-in it replays every stored
fixture and asserts; with it, the same run rewrites them.

```bash
# replay (what CI does)
pytest backend/tests/gateway_golden/

# re-record after an intended behavior change
PRELOOP_RECORD_GATEWAY_GOLDEN=1 pytest backend/tests/gateway_golden/
```

Sharing the path is deliberate: a fixture can never describe an interaction
the recorder is unable to reproduce, which is the usual way a golden corpus
rots into a set of hand-maintained expectations.

A replay failure prints leaf-path differences rather than two large documents:

```
Gateway behavior drifted from fixture gf.openai.chat.stream.text:
  + gateway_response.sse_frames[3].data: unexpected ('[DONE]')
```

## Replaying in Rust

`rust/crates/gateway-http/tests/golden_replay/` drives the Rust router in-process
(`tower::oneshot`) from each fixture's `client_request`, keeps the response headers on
`corpus.HEADER_ALLOWLIST`, normalizes the answer with a port of `normalize.py`
(`normalize.rs`) and compares it with `gateway_response`. A fixture is either in `REPLAYED`
and must match, or in `tests/golden_unported.json`, which may only shrink; the test fails for
a fixture that is neither, both, or gone.

Two fixtures replay today: `gf.deploy.ping` (the first recorded route, `GET /api/v1/ping`,
with an injected clock) and `gf.http.cors` (the preflight, answered by the HSTS and CORS layer
before routing). The other 327 are classified by what blocks them, in the order a fixture
needs them: 223 an upstream exchange (provider adapters, T3.x), 100 only the Python seed
(an alias, model and credential the control plane must serve, T1.x), 3 earlier requests in
the same case, and 1 an SSE stream. A fixture's blocker is computed from its content, so the
counts move when fixtures do. The normalizer's two per-run seed rules (the upstream's URL and
minted literals) are not ported; they arrive with the first fixture that has an upstream.
Timestamps are normalized away, so the format of `/api/v1/ping`'s timestamp is pinned by a
unit test of `utc_isoformat`, not by the corpus.

## Document format

See `fixture_schema.json` for the normative version; every stored file is
validated against it.

```jsonc
{
  "id": "gf.openai.chat.nonstream.text",
  "matrix_rows": ["R2", "B1", "S1"],     // rows from matrix.md this proves
  "description": "Synthetic. ...",
  "recorded_at_revision": "<git sha>",
  "asgi_spec_version": "2.0",
  "seed":              { ... },          // account/model setup replay rebuilds
  "client_request":    { ... },          // method, path, headers, body,
                                         //   optional disconnect_after_frames
  "prelude_requests":  [ ... ],          // optional: requests sent first
  "upstream_exchange": { "requests": [ ... ] },   // what the gateway forwarded
  "gateway_response":  { "status": 200, "headers": { ... },
                         "body": { ... } },       // or "sse_frames"
  "db_effects":        { "api_usage": [ ... ], "runtime_session": [ ... ] }
}
```

`prelude_requests` is written only when a case sends requests before the
recorded one (a client retry, a second turn): each entry is
`{"request": ..., "status": N}`, in order, with the same credentials. Their
upstream calls and rows are part of the recording, and a replayer must send
them first.

`client_request.disconnect_after_frames`, written only when set, makes the
client hang up early: `0` right after the response headers, `N` after the
Nth complete SSE frame. `sse_frames` then holds only what the client read.

Replay asserts on `seed`, `client_request`, `upstream_exchange`,
`gateway_response`, `db_effects` and `prelude_requests`. The seed and the
request are compared because a replayer in another language drives from the
fixture, not from the Python case: the fixture has to say exactly what Python
sent.
`recorded_at_revision` and `description` describe the recording rather than
the contract, so re-recording at a later revision does not read as a behavior
change.

### Allowlists, not everything

Headers and database columns are captured through explicit allowlists in
`corpus.py`. A corpus that snapshots every response header and every column
churns on changes that are not contract — a new column, a `date` header — and
that churn trains reviewers to approve fixture diffs without reading them. The
allowlists are §4 of the migration plan written out: the `X-Preloop-*` header
contract, the `ApiUsage` accounting fields, the `RuntimeSession` identity
fields.

### Normalization

Identifiers, timestamps and durations vary per run. Normalization replaces
them with stable ordinal placeholders rather than dropping them, because the
*relationships* are contract: a response id echoed into the usage row, a
session id that must match the response header.

| Placeholder | Source |
|---|---|
| `<uuid:N>` | Row and session UUIDs, in first-seen order |
| `<id:N>` | Provider-minted ids (`chatcmpl-`, `resp_`, `msg_`, `call_`, …) |
| `<request:N>` | Opaque per-request ids (`error.request_id`) |
| `<ts>` | Any value under a timestamp key |
| `<ms>` | Any value under a duration key |
| `<upstream>` | The loopback upstream's base URL, whose port is per-run |
| `<upstream-root>` | The same URL without `/v1`, where Anthropic-shaped upstreams are seeded |
| `<upstream-tls>`, `<upstream-tls-root>` | The upstream's HTTPS listener, for `upstream_tls` cases |
| `<credential:…>` | Credential material the gateway forwarded upstream |
| `<utc-date>` | The calendar day in a gateway subject's fallback session id (`…:gw:<subject>:<day>`), and in a SigV4 credential scope (`Credential=<key>/<day>/<region>/bedrock/aws4_request`), whose region stays exact |
| `Signature=<sigv4>` | The SigV4 signature itself, a hash over the request and the clock |
| `<server-version>` | The server's package version in a probe case's answer, which changes with every release |
| `<pool-count>` | A connection-pool counter in the readiness probe's `db_pool` report (`checked_out`, `ceiling`, `overflow_in_use`). Pools are process singletons, sized by whatever configuration first built them in the process, so the values follow test order, not the request; pool sizing is a configuration contract (`gf.deploy.db_pool`) |
| `<fernet:N>` | Fernet ciphertext (`gAAAAA…`), such as a DeepSeek reasoning item's `encrypted_content`: a random IV and a timestamp make every encryption distinct |
| `<seconds-until-period-reset>` | A `retry-after` over 60 seconds: a budget-period countdown from the wall clock. Shorter values are provider or back-off hints and stay exact. So does `3600`, the gateway's fixed value for a refusal with no period to wait out (an `all_time` budget, an execution ceiling, the hosted caps); a real countdown matches it only in the one second an hourly period is exactly an hour from its end, and no fixture records an hourly policy |

Timestamp and duration detection is key-driven, not value-driven, so token
counts and other meaningful integers survive untouched.

Two consecutive recordings must produce byte-identical files. If they do not,
normalization is incomplete — that is the check that first caught
`error.request_id`, which the gateway writes as dashless 32-hex text that no
UUID-shaped rule matches.

### Seeding

A fixture's `seed` block is complete data. `seeding.seed_case` rebuilds the
account state from it through `preloop.models.crud`, and a reader in another
language can do the same without the Python harness.

The first six keys are always present: `alias`, `provider_name`,
`model_identifier`, `gateway_meta`, `principal` and `point_at_upstream`.
Together they describe one API-key model and one runtime key. Every other key
is written only when a case sets it, so adding a key never rewrites a fixture
that doesn't use it:

| Key | Builds |
|---|---|
| `models`, `extra_meta`, `credential` | Further models, and `claude_oauth` subscription models (principal-bound). `claude_oauth_expired` is the same with an expired access token and a gateway-owned refresh token. `codex_oauth` is a ChatGPT subscription for an `openai-codex` model, principal-bound too, with the subscription's ChatGPT account id (forwarded as `chatgpt-account-id`, written as `<credential:codex_account_id>`). `json_secret` stores `credential_json` as the key, as an imported AWS credential is; `none` stores no secret (ambient and Entra ID credentials). Every `anthropic` model, subscription or API key, points at the upstream root, because both the passthrough and litellm's Anthropic route append `/v1/messages` |
| `credential_json` | The JSON credential `json_secret` stores. A value written `<secret:NAME>` names a synthetic secret in `seeding.SYNTHETIC_SECRETS`, so the fixture never carries the value; it is masked as `<credential:NAME>` wherever it is forwarded |
| `model_parameters` | The primary model's `model_parameters` column: a saved OpenRouter routing policy, output caps |
| `agents`, `bindings` | Managed agents (by seed-local name) and their model bindings. An agent is `owned` by the fixture user, or has `owner: other_user`, a second user who did not create the key |
| `flow_execution`, `owner_flow_use` | One flow and execution (`limits` becomes the flow's `agent_config.limits`); owner opt-in of a subscription into flows |
| `runtime_session` | One runtime session, open or ended, optionally with a last-good `summary` and an `opening_prompt`: the harness transcript's first user message, written as a `transcript_message` activity. Gateway traffic carries no opening prompt of its own, so without one a session is never offered for a title. A request path or body may name the session as `<runtime_session:pinned>` and the primary model as `<model:primary>`; the recorder sends the seeded ids and writes the placeholders back |
| `key` | The request key's state: scopes, context, bound agent / flow / session, expiry, deactivation, cross-account rebinding, api-key `allowed_models`, the flow's `flow_allowed_models`, api-key `context_optimization`, api-key `tool_enabled_overrides` (`{tool: false}` disables a tool for the key), and `trusted_upstream` (the trusted scope, which `scope: false` leaves off, an optional stored secret sent as `<secret:upstream>`, a per-subject budget) |
| `bearer`, `oauth_mcp`, `paired_chat` | What the bearer carries: the runtime key, an OAuth MCP token, a route-scoped paired-chat token, a Claude `seat` token or an `idp` JWT |
| `claude_org` | A connected Claude organization and its binding key; the signed connection header is sent as `<header:claude_org>` |
| `idp` | A customer IdP bound to the request key, and which JWT to present (`valid`, `wrong_audience`, `foreign_key`), optionally with the issuer unreachable. Discovery and JWKS come from the suite's in-process stub |
| `anthropic_hosts` | `loopback` points every fixed Anthropic URL at the upstream root (see below) |
| `deepseek_hosts` | `loopback` adds the loopback host to the hosts treated as DeepSeek's own API, which gate `reasoning_effort` forwarding and the JSON-mode-only `response_format` downgrade |
| `responses_absent` | Before the request, remember that the primary model's base URL has no `/responses` endpoint, as an earlier 404/405/501 would have (the 15-minute absence cache) |
| `deepseek_reasoning` | An encrypted reasoning item minted for the primary DeepSeek model, as the gateway returned it on an earlier turn. It is bound to the account and model row, so it is minted at seed time and sent as `<reasoning:deepseek>` inside the request body |
| `azure_entra` | `ok` swaps the Azure identity chain (`azure_entra.credential_factory`) for one that issues a fixed Entra ID token; `fail` for one that cannot issue any |
| `bedrock_ambient` | `bearer` puts a Bedrock API key in the process environment (`AWS_BEARER_TOKEN_BEDROCK`), the ambient credential a pod would carry |
| `qwen_hosts` | `loopback` admits the loopback host where `qwen` model rows must otherwise use `*.aliyuncs.com` (seeding only; the gateway does not re-check the host per request) |
| `endpoint_cidrs` | Replaces `MODEL_ENDPOINT_ALLOWED_CIDRS` after seeding, so a model saved under the test allowance is dispatched under this one |
| `upstream_tls` | `custom_ca` points the models at the upstream's HTTPS listener and trusts its throwaway CA through `SSL_CERT_FILE` |
| `opencode_zen` | `loopback` makes the upstream base the OpenCode Zen endpoint, the only one the gateway relays client identity headers to |
| `codex_hosts` | `loopback` points the fixed ChatGPT Codex URLs at the loopback upstreams: the HTTP Responses backend and the catalog under `<upstream-root>/backend-api/codex/`, the Responses WebSocket under `<ws-upstream>/backend-api/codex/`, and the subscription token endpoint (see below) |
| `runner` | Makes the primary model runner-bound (`endpoint_type: runner`, no credential, the loopback URL as its local endpoint) and serves it through the fake NATS hop (see below). `{"state": "deleted"}` deletes the runner after seeding, which clears the model's `runner_id` |
| `notes` | Pending operator notes, each `{note_id, body, author, target}` with `target` `agent:NAME` or `session`, created as the notes API creates them. Every note is written at the same fixed time, because the delivered block carries it and the request fingerprint hashes the block |
| `halt`, `halt_ancestry` | The account's active `gateway` halt with its reason; or scopes a registered H6 `HaltAncestry` reports for an account with no halt of its own (core reads no hierarchy) |
| `budget_policies` | `BudgetPolicy` rows (`account`, `user`, `api_key`, or `agent_owner:NAME` for a `user` policy on that agent's owner; period, hard limit) and the spend already booked in their bucket. `all_time` has no period end, so `retry-after` is the fixed 3600 |
| `prior_usage` | Usage rows the flow execution already has (status, error class, tokens, fingerprint): the input of the ceilings and the failure breaker. The side-effect projection leaves them out, because they are inputs |
| `subscription`, `hosted` | A trialing subscription; and a hosted instance (`PRELOOP_HOSTED`), with no plugin registered unless the case declares `plugin`, so the core trial and free hosted-model caps apply |
| `plugin` | A stub extension plugin built from data (`gateway_golden/plugins.py`): `services` (`hosted_spend` per entry point, `entitlement_enforcement`, `session_title_scheduler`, `analysis_model_authorizer`), `hosted_spend`'s `tariff_from_meta` refuses unless the model's `hosted_metering` names every price, read with the reader core ships for reservation recovery; `hooks` (H4 `authorizer`, H5 `budget_extension`, H6 `halt_ancestry`, H7 `billing_account`), a `get_budget_enforcer` override in `dependencies`, a request-guard `middleware`, extra lifecycle-only `plugins` and the one that should `fail_startup`. The block names behaviours, never code, so a replayer builds the same stub. `role: gateway` runs the case on a gateway-role app, whose own lifespan starts and stops the plugins; otherwise the harness runs the gateway startup that registers the hooks around the case on the shared app |
| `public_endpoint` | Prices the loopback upstream as a public provider endpoint. A private or loopback `api_endpoint` is local inference and priced at $0, so without this no model could be unpriced |
| `price_override` | One account price override (`model_price_overrides`) on the primary model: `input_price_per_1k`, `output_price_per_1k` and optionally the cache prices. It wins over the model's own price |
| `credential_rejected` | `auth` marks the primary model's stored key as already rejected by its provider: the verdict the next success clears |
| `principal_sessions` | Runtime sessions the key's principal already has, each with a fixed `last_activity_at`. A session idle past `runtime_session_idle_timeout_minutes` is closed by the next signal-less request; the new generation is named from the closed row's last activity, so the timestamp must be fixed |
| `account_meta` | Keys merged into `Account.meta_data`: `model_io_rules` and `sensitive_data`, the only inputs content policy reads |
| `governance` | Subject-governance blocks at any scope, each `{scope, config}` with `scope` `key`, `flow` or `agent:NAME` and the per-subject keys (`allowed_models`, `context_optimization`, `tool_enabled_overrides`), stored after `account_meta`. `key.allowed_models` and its siblings stay as the shortcut for the key's own scope. Account defaults carry approval settings only, so no model or tool flag has an account-wide scope to seed |
| `role` | `gateway` runs the case on a gateway-role app (`PRELOOP_SERVICE_ROLE=gateway`, its lifespan started, NATS and the DB monitor off) with no plugin; a `plugin` with `role: gateway` does the same |
| `probe` | State only the probe routes read: `plugin_status` (the operator credential `/health/plugins` requires, and the process records in an in-memory stand-in for the fleet status bucket, each written fresh so none is stale), `cli_releases` (the published CLI releases `/version` picks the newest from, in place of the GitHub lookup) and `env` (the deploy-time variables `/version` reads: `PRELOOP_URL` and the native-app update contracts; the others are cleared) and `warm_engines` (the request and auth database engines created first, so the readiness probe reports the same engines whatever ran before). The server's own version is written `<server-version>` |
| `policy_unavailable` | Loading the account's policy rules times out, as a database fault does |
| `fault` | A failure the loopback upstream cannot cause, injected by name: `db_pool_timeout`, `translation_error`, `response_policy_timeout`, `otlp_export_failure`, `codex_binding_revoked` (the managed agents' model bindings are revoked after the Codex catalog fetch returns and before the gateway re-reads them) or `note_store_failure` (reading pending notes raises SQLAlchemy's `OperationalError`); see [Known fidelity limits](#known-fidelity-limits) |
| `prompt_secrets` | Names of synthetic secrets sent inside the request body as `<secret:NAME>`. The live value is masked back to the placeholder wherever it is recorded, so a fixture shows it in clear exactly where the gateway did not redact it, and the corpus never holds the credential-shaped text |
| `marker` | A `valid` or `forged` `X-Preloop-Execution` marker, sent as `<marker:execution>` |
| `settings` | `settings` overrides for the one case |
| `observe` | Extra projections: `ai_model`, `model_binding`, `gateway_subject`, `audit_log` (action, status, error type), `model_secret` (version, status, rotation; never the value), `usage_details` (adds the usage row's `usage_details` and `upstream_provider` meta keys: provider-reported cost, Model Studio cache mode, serving provider) and `upstream_user_agent` (keeps the forwarded `user-agent` header). Every usage row carries `usage_details` and every upstream request a `user-agent`, so neither is global contract. `flow_execution` adds the execution's status, failure category, truncation evidence and milestone names; `governance_meta` adds the usage row's `budget`, `context_truncated_suspected` and `usage_warnings` meta keys; `policy_effects` adds what content policy handed to its audit, policy-hit and notice writers (those run on worker threads with sessions of their own, so a database projection cannot see them; the harness captures what each is *handed*, which is the contract, and nothing runs for real). `recorded_payload` adds `db_effects.recorded_payload`: the response payload the gateway hands to usage recording, events and indexing, which is not stored on the `ApiUsage` row (for embeddings, the summary that replaces the vectors). The Python seam is `OpenAIGatewayService._record_gateway_request`; the Rust gateway must hand its recording pipeline the same payload. `accounting_meta` adds the usage row's `purpose`, `request_fingerprint`, `retry_of_api_usage_id`, `pricing_override_id`, `pricing_snapshot`, `billing_path`, `subscription_use`, `usage_warnings` and `usage_details` meta keys (global contract would rewrite every fixture); `budget_spend` adds the spend buckets the usage write rolled the cost into. Five more capture what a background writer is *handed*, because they run off the request on their own sessions or engines: `quota_readings` (the subscription quota reading: provider, windows, and the seat or stored credential it belongs to), `credential_effects` (the first-rejection notice, plus `credential_verdict`, the secret's standing rejection read back), `unpriced_alert` (the price lookup scheduled and the admin alert sent) `session_events` (the `session.ended` the idle closer emits) and `gateway_alerts` (the admin alert a gateway 5xx enqueues: subject, message and incident key; the quiet-window reservation stays real, so a suppressed repeat is the absence of a second entry). The side-effect slice adds eight. Four read back what commits inside the request: `gateway_audit` (the `model_gateway_request` audit rows with their full details; `audit_log` keeps its narrow projection), `session_activity` (the session's `model_gateway_call` activity rows), `execution_logs` (the execution's `model_gateway_call` log rows, then its tool evidence, parsed from its chunks, with whether the stored hash is the chunks' hash) and `search_chunks` / `session_summary` (session search chunks per usage row; each session's summary, failure reason and `session_summary` chunk). Three capture a hand-off: `realtime_events` (everything handed to `RealtimePublisher.submit`, the one call every account and execution event goes through, after waiting for the request-started worker), `index_documents` (each document handed to the gateway search queue) and `otlp_spans` (spans from an in-memory exporter installed for the case: name, kind, status, attributes, link count). The plugin slice adds two: `plugin_calls` (every call the gateway made into the stub plugin, in order, with the arguments that make up the contract, such as the model's alias or the keys of the LiteLLM kwargs, and the stub's answer) and `session_titles` (each session's `title` and `title_request_count`, read back after title admission commits). Slice 12 adds two: `operator_notes` (each note's state, delivery channel, turn index and whether a session was bound, plus what delivery wrote: the `agent_control_message` timeline rows, the `agent.note*` audit rows and the `operator_note` search chunks; the existing `session_activity` and `search_chunks` keep their narrower filters so older fixtures do not change) and `runner_timings` (the keys of each usage row's `runner_timings`; the values are per-run durations). Slice 13 adds `client_version_log`: the `/version` check-in rows, with client version, organization, project, address and whether the bearer attributed the row to the account |

Placeholders are substituted in the request path as well as the headers and
body, so a Gemini case can send its key as `?key=<token:api_key>` and the
fixture still carries only the placeholder.

Seeded models are created one second apart, in declaration order. The
inventory sorts by `(created_at, id)`, and rows created inside one test
transaction would otherwise share a timestamp and fall back to random UUID
order. The second recording in the burn-down's determinism check caught
exactly this.

The gateway calls four Anthropic URLs that no model row configures: the
subscription passthrough base (`openai_gateway.ANTHROPIC_OAUTH_PASSTHROUGH_BASE_URL`,
which the Claude-family probe and all seat traffic build on), the Claude Code
token endpoint (`secret_service.ANTHROPIC_CLAUDE_CODE_TOKEN_URL`) and the OAuth
profile endpoint (`claude_profile.PROFILE_URL`). `anthropic_hosts: loopback` is
the fixture's statement that those hosts are the fake. A Rust reader must
honor it by pointing its own configuration at the upstream root, so these
hosts have to be configurable in the Rust gateway (T2.2). Python reads them
as module constants at call time, so its harness monkeypatches them.
`deepseek_hosts` is the same statement for DeepSeek's host gates
(`openai_gateway._DEEPSEEK_EFFORT_HOSTS`, `_JSON_OBJECT_ONLY_HOSTS`), which
must be configurable too (T3.4). `qwen_hosts` (the `*.aliyuncs.com` rule for
`qwen` rows) and `opencode_zen` (`model_api_protocol.OPENCODE_ZEN_ENDPOINT`)
are the same kind of statement for T3.3. `codex_hosts` is the same for T3.8
and T3.9: `openai_gateway.CODEX_RESPONSES_URL`, `codex_upstream_ws.CODEX_WS_URL`,
`codex_discovery._CODEX_MODELS_URL` and `secret_service.OPENAI_CODEX_TOKEN_URL`.
The seeded token never nears expiry, so no case refreshes it; the token URL
is pointed at the loopback only so that an unexpected refresh is an
unscripted loopback request rather than a call to the real host.

Ambient provider credentials and trust-store overrides (`AWS_*`, `AZURE_*`,
`SSL_CERT_FILE` and its siblings, `PRELOOP_SSL_VERIFY`,
`OPENROUTER_USAGE_ACCOUNTING`) are cleared before every case, and the Entra
ID token cache is reset, so a developer shell cannot change a recording; a
case sets only what its seed names.

The loopback listens twice, on HTTP and on HTTPS, with one script and one
capture list. The HTTPS certificate is issued for `127.0.0.1` by a throwaway
CA generated when the upstream starts. A case that trusts that CA reaches it;
the default trust store does not.

Every case shares one loopback base URL, so the Responses absence cache is
reset before and after each case. Without that, a fallback case would send
the next case's native request straight to the transcode.

The loopback serves the endpoints these hosts expose (`/api/oauth/profile`,
`/v1/oauth/token`, `/v1/models/{id}`) next to the provider ones, including
Bedrock's per-model `/model/<id>/converse` and `/invoke` and Azure's
`/openai/deployments/<deployment>/chat/completions?api-version=…`. A scripted
SSE reply can set `truncate`: the connection then closes without the
terminating chunk, which is the only way to produce a real mid-stream
transport fault. A clean close without `message_stop` is recorded as a
success.

The ChatGPT Codex WebSocket has its own loopback, `GoldenWsUpstream`: a
synchronous `websockets` server in a daemon thread, plain `ws://` on an
ephemeral port. A case scripts it like the HTTP one, in Python
(`FixtureCase.ws_script`): each upgrade is accepted or refused with a status,
and each frame received is answered with a list of events. Connections stay
open between requests, so a session's warm socket carries a prelude request
and the recorded one, as the real backend's does. When the gateway attempted
an upgrade, `upstream_exchange.websocket` records each attempt in order: its
path, allowlisted handshake headers, the status the fake answered (`101`
accepted) and every frame sent on it. The registry of warm sockets is
process-wide, so it is cleared on either side of every case.

A runner-bound model has no HTTP upstream at all. The gateway sends its call
as NATS request/reply frames on `preloop.runner_models.<account>.<runner>`,
and the API pod holding the runner's WebSocket relays them. The fake,
`GoldenRunner` (`gateway_golden/runner.py`), replaces the `nats` module that
`runner_model_proxy` imported, and nothing else, so every frame the gateway
builds and every reply it parses is real. A case scripts the relay's replies
in Python (`FixtureCase.runner_script`): one frame or a `frames` batch per
request, the last repeating. `upstream_exchange.runner` records every frame
in order, each a `request` (start, next) or a `publish` (the cancel on
close). The start frame's `timeouts.total_seconds` is what remains of the
deadline when the frame is built, a fraction under the setting and different
every run, so it is recorded as `<remaining-seconds>`.

Header allowlist entries ending in `*` are prefixes. The response list keeps
`anthropic-ratelimit-unified-*`. The upstream request list keeps every
`anthropic-*` header, because forwarding unknown client `anthropic-*` headers
verbatim is contract (matrix `A2`, `P10`). `accept` is not kept: litellm
sends it on every chat call, so adding it would rewrite every older fixture
for a header the native passthrough sets from `stream` alone. `api-key`
(Azure), `http-referer` and `x-title` (OpenRouter attribution) and
`x-opencode-*` are kept: only the providers that use them send them. So are
the ChatGPT Codex backend's `chatgpt-account-id`, `openai-beta`,
`originator`, `x-codex-*` and `x-openai-subagent`, which only the Codex path
sends.

Governance cases depend on process-wide state, so the suite resets it on
either side of every case (`conftest._reset_governance_state`): the kill
switch's five-second halt cache, the H6 halt ancestry, the account governance
cache (thirty seconds), the sensitive-data rule cache and the unpriced-model
alert cooldown. The flow-ceiling defaults (`PRELOOP_DEFAULT_MAX_*`) are
unset. Any service that caches these in the Rust gateway needs the same reset
hooks to be testable.

### No credential material, ever

The recorder masks credentials at capture time, and
`test_no_fixture_contains_credential_material` asserts the result rather than
trusting it. Which credential the gateway chose stays visible as a
placeholder, because that is contract (matrix `A9` records it as
`upstream_credential_type`); the material does not. Sample data follows the
repository convention in `AGENTS.md`: synthetic ids, `example.com`,
placeholder names.

On top of the corpus check, every replay asserts that no credential the case
minted appears in the client response or in anything logged while serving
it. That covers the bearer (runtime key, seat token or IdP JWT), the model's
upstream key or OAuth access token, refreshed and rotated tokens, the
trusted-upstream secret, the Claude org header, any execution marker, the
Entra ID token, the ambient Bedrock key and every `<secret:NAME>` value. `gf.auth.errors.no_secret_leak` pins the rejection
path where leaking a credential is most tempting, but the rule applies to
every fixture.

A DeepSeek reasoning item's plaintext is not on that list. The gateway
restores it into the upstream request, so litellm's DEBUG request dump logs
it like any prompt. The client only ever sees `<fernet:N>`.

## Coverage and the burn-down

The matrix reserves **357** `gf.*` ids. **329** are recorded: the OpenAI
vertical slice from T0.3a (12), and thirteen T0.3b slices. Slice 1 is model
resolution, authorization and credentials (39). Slice 2 is the Anthropic
family and its auth chain (35). Slice 3 is the Responses route and DeepSeek
reasoning (23). Slice 4 is the chat-completions provider adapters: the
remaining OpenAI chat branches, OpenAI-compatible endpoints, Azure, Bedrock,
OpenRouter and Qwen (27). Slice 5 is the Gemini routes and the rest of
embeddings (23). Slice 6 is core governance: the kill switch, flow ceilings, the
failure breaker, the context window, budgets and content policy (23). Slice 7
is accounting and runtime sessions: the usage ledger, pricing and cost source,
rate-limit telemetry, credential health, subscription quota windows and
session identity (21). Slice 8 is errors, the HTTP surface and the stream
lifecycle: upstream 5xx and admin alerts, policy refusals, translation
errors, retry exhaustion and first-chunk prefetch, the error header contract
on all three protocols, pool timeout, CORS, end of stream, client abort and
the response-policy wrapper (17). Slice 9 is what a request leaves behind:
audit rows, session activity and execution logs with tool evidence, realtime
events, search documents and session chunks, session summaries and OTLP spans
(21). Slice 10 is the plugin extension boundary, recorded against a stub
plugin: hosted metering, entitlement decisions, the account hooks H4 to H7,
the title scheduler and analysis authorizer, dependency overrides,
request guards and the gateway plugin lifecycle (32). Slice 11 is the ChatGPT
Codex backend: the HTTP transport, the chat and Responses bridge, tools and
turn state, the upstream WebSocket with its incremental resend, fallback and
the three switches that choose it, the Codex model catalog and family
autoregistration (20). Slice 12 is operator-note delivery on all three
protocols and its fail-open, governance tool stripping and tool attribution,
and runner-bound local models over the NATS hop (15). Slice 13 is the
feature-flag matrix: the metadata, governance, key and policy switches,
each recorded as the contrast it makes, and the probe routes every role
mounts (21). The last 28 are config and deployment contracts and the
SIGTERM drain, recorded by T2.2 in the [config corpus](config-corpus.md)
(`backend/tests/fixtures/gateway_config/`), which the coverage gate counts
with this one. Nothing is pending.

The reserved count went from 345 to 352 because slice 1 replaced two
wildcard reservations with the concrete ids they stood for:
`gf.auth.key_rejected.*` became eight ids, one per rejection reason in
matrix row `A7`, and `gf.auth.oauth_mcp.*` became `gf.auth.oauth_mcp.expired`.
Slice 8 took it to 354 the same way: `gf.stream.eos.*` became
`gf.stream.eos.chat`, `.responses` and `.anthropic`. Slice 12 added
`gf.provider.runner.gemini_translate` to row `P12` (355): the row said Gemini
was refused for runner models, and recording showed it is served through the
chat translation (see below). Slice 13 took it to 357: row `F2` wrote its
ids as `gf.flag.model.responses_api.native`, `.transcode`, `.auto`, and the
coverage gate only counts complete ids, so the last two had never been
reserved. They are now written out and recorded.

`test_corpus_coverage.py` enforces the accounting:

1. No fixture claims an id the matrix never reserved.
2. Every reserved id is recorded **or** listed in `pending.toml` with a reason
   and the follow-up task that will record it.
3. Recording an id removes it from `pending.toml`; the list may not grow.

Rule 3 is the point. Without it "357 reserved, 329 recorded" decays into a
number nobody tracks. With it, every new matrix row must arrive with its
recording, and the backlog only moves one way. `pending.toml` is now empty;
the gate also fails if one id is recorded in both corpora.

T0.3b's first slice moved five T4.1 ids to other tasks instead of recording
them. Three called fixed Anthropic URLs: `oauth_refresh`, `seat_filtered` and
`claude_autoreg.rejected`. Slice 2 recorded them through `anthropic_hosts` (see
[Seeding](#seeding)). The fixture states that those hosts are the fake, which
is what the Rust gateway needs. The remaining two,
`gf.auth.credentials.azure_entra` and `gf.auth.credentials.bedrock`, needed
provider-shaped upstreams; slice 4 recorded them with the Azure and Bedrock
adapters.

Slice 2 left three Anthropic-route ids with their own tasks, because the
behavior they pin belongs there: `gf.gov.kill_switch.anthropic` (T4.3),
`gf.gov.notes.anthropic` (T4.4) and `gf.http.errors.anthropic` (T2.3). Slice 6
recorded the first, slice 8 the third and slice 12 the second.

Slice 8 moved `gf.stream.shutdown_drain` from T2.4 to T2.2. A planned
shutdown with a stream open is a property of the server process (SIGTERM,
listener close, drain), and `test_gateway_rollout_drain.py` proves it on a
real uvicorn. The in-process corpus cannot send a signal, so it sits with
`gf.deploy.sigterm_drain`.

Slice 9 moved `gf.side.summary.oss_core` from T4.7 to T4.9. The matrix
reserves it on row `E8`, the plugin `session_title_scheduler` service: what
core does when no plugin provides titles. That is proved with
`gf.plugin.title_scheduler.absent` and `.admit` under the stub-plugin harness.
The session summary itself has no plugin seam and is recorded under
`gf.side.summary.*`. Slice 10 recorded all three.

Slice 11 recorded `gf.flag.account.codex_ws`, which the inventory had left
with T2.2's flag matrix. It is matrix row `F9`, the account-level switch for
the Codex WebSocket, and the precedence it takes part in (`F4`) was being
recorded in the same slice.

Slice 12 corrected matrix row `P12`. It listed Gemini with Anthropic and
embeddings as refused for runner-bound models; a Gemini `generateContent`
request is in fact translated to the same chat body every runner call
carries and served, which is harmless because the runner only ever sees
OpenAI chat. The row now says so, and `gf.provider.runner.gemini_translate`
records it beside `refused_protocol` (Anthropic messages, 400).

Slice 13 recorded every T2.2 id the wire can carry: the fifteen remaining
`gf.flag.*` ids and the four probe routes (`gf.deploy.ping`,
`gf.deploy.health.gateway`, `gf.deploy.health.plugins`,
`gf.deploy.version`), plus the two `F2` ids it wrote out. Earlier slices
had already recorded most switches with their obvious setting, so each
flag case records the contrast a port is likely to miss: the flat
`responses_api` key a missing nested one falls back to, an unknown mode,
an allowlist on two scopes, a `context_optimization` field one scope sets
and another inherits, a tool override the key settles before the agent,
a stored trusted secret on a key without the trusted scope, a malformed
rule beside a valid one. What remained in T2.2 was the settings inventory
and its diff, which no request can prove; the [config
corpus](config-corpus.md) recorded it.

## Known fidelity limits

These are properties the in-process recorder cannot establish. They are
recorded here rather than left implicit, because a green corpus is not the
same as a proven cutover.

- **One ASGI branch only.** `GatewayStreamingResponse.__call__`
  (`backend/preloop/services/gateway_streaming.py:92`) branches on
  `scope["asgi"]["spec_version"]`: at `>= 2.4` it streams directly, below that
  it runs a collapsing task group with an explicit
  `anyio.lowlevel.checkpoint()`. `TestClient` sets no `asgi` scope key at all,
  so the gateway reads the `"2.0"` default and every recording exercises the
  pre-2.4 path. Each fixture stores the observed value in
  `asgi_spec_version` so this stays visible.
- **EOS-gap ordering is not proven here.** §6.1 of the migration plan requires
  the terminal SSE frame to reach the wire before bookkeeping runs. In-process
  replay cannot resolve that ordering at real-uvicorn timing. The lab already
  isolates exactly this interval as `eos_gap_ms`
  (`scripts/capacity/gateway_run.py`); asserting it there is follow-up work.
- **The loopback is priced as local inference unless a case says otherwise.**
  `uses_local_inference`
  (`backend/preloop/services/local_model_pricing.py`) treats an allowed
  loopback or private IP literal as a local model server, and that check runs
  before provider-reported cost and the catalog. Left alone, every usage row
  would have `estimated_cost` 0 and `cost_source: model_config`. A case that
  needs a real cost source declares `public_endpoint`, and pins its prices on
  the model (`extra_meta.pricing`) or through `price_override`, so the
  vendored catalog snapshot never decides a fixture: a catalog refresh must not
  move the corpus. The catalog tier itself (`cost_source: catalog`) is
  therefore not recorded; it is a lookup table, and the Rust gateway's copy is
  checked against the snapshot rather than against a wire fixture.
- **A client disconnect is a cancellation here.** With
  `disconnect_after_frames`, the recorder leaves `TestClient`'s stream
  context early, and Starlette's test transport cancels the app's task. A
  real server tells the app through `http.disconnect` (below 2.4) or a failed
  `send` (2.4). The gateway's shielded `close_and_record` runs either way,
  which is what the fixtures pin, but the signal path differs. One
  consequence: `stream_abandoned` cannot be recorded. It needs a response
  body that is never iterated, and an HTTP client can only hang up after the
  headers, by which time the prefetched first frame has been sent.
  `gf.stream.abandoned` therefore records a `client_cancelled` row, and
  `stream_abandoned` stays with the unit tests
  (`test_gateway_stream_abandonment.py`).
- **Some faults are injected.** An exhausted database pool, a local
  translation crash and a response-side policy timeout cannot come from the
  loopback upstream. The seed's `fault` key names the injection, and a
  replayer injects the same one: `db_pool_timeout` fails the gateway's
  authentication read with SQLAlchemy's pool `TimeoutError`;
  `translation_error` raises `TypeError` from LiteLLM's
  `get_optional_params` inside `litellm.completion`, as the Ollama mapping
  did in production; `response_policy_timeout` lets the request-side rules
  load and times out every later load (the response gate);
  `otlp_export_failure` makes mapping a usage row onto span attributes
  raise inside the OTLP exporter; `note_store_failure` makes the read of
  pending operator notes raise SQLAlchemy's `OperationalError`, the failure
  delivery must swallow.
- **Side effects are captured where they leave the request.** No NATS broker
  runs, so realtime events are captured at `RealtimePublisher.submit`, before
  the publisher would drop them for want of a connection. The gateway search
  queue's worker never starts under `TESTING`, and its drain writes through
  the global engine outside the test transaction, so documents are captured at
  the queue's `submit`. OTLP spans go to an in-memory exporter through
  `otel_export.configure_for_tests`, not over OTLP. What each fixture pins is
  what the hand-off receives. Execution events are stamped with a sequence by
  `stamp_execution_event`, which opens its own database session; that session
  cannot see the test transaction's execution row, so `flow-updates` events
  are recorded unsequenced (`resync_required: true`), and their sequence is
  not contract here.
- **The audit service and OTLP state are process-wide.** An app lifespan's
  shutdown disables the audit service, which then drops the gateway's audit
  row without an error, and an OTLP provider outlives the case that installed
  it. The suite re-enables audit and shuts OTLP down on either side of every
  case.
- **Plugins are stubs, run in two kinds of process.** The proprietary
  package is never loaded; each case builds a stub from its seed, and what a
  fixture pins is the seam: what core passes in, in what order, and what it
  does with the answer. Most cases run on the shared all-role test app, whose
  lifespan starts no plugins under `TESTING`, so the harness runs
  `startup_gateway` and `shutdown_gateway` around the case. The seven
  `role: gateway` cases build a gateway-role app whose lifespan does it
  itself: `TESTING` is off only while that lifespan starts (the indexing
  queues and the live price lookup read it per call and must not start
  real workers), NATS is faked and DB pool monitoring is off. A startup
  failure is recorded as `gateway_response.startup_error` with a null
  status; no request is sent.
- **Title admission commits on its own session.** The session list reserves
  title generation through `get_session_factory()`, outside the request's
  session. The `session_titles` observation binds that factory to the test
  connection with a savepoint per session, so the reservation lands inside
  the test transaction and is rolled back with it.
- **Some CORS configuration is not read.** `settings.allowed_origins`
  (`ALLOWED_ORIGINS`) is never read; the middleware allows
  `http://localhost:5173` and `http://127.0.0.1:5173` unless `DEV_MODE` or
  `ALLOW_ALL_ORIGINS` widens it to `*`. `gf.http.cors` records that default.
  T2.2 should carry the effective knobs, not the dead setting.
- **The Codex WebSocket is plain `ws://` against a synchronous fake.** The
  fake upstream speaks no TLS and negotiates no compression, as the gateway
  asks for none. It answers each frame with whole scripted events, so a
  socket that dies mid-turn, a backend that stalls, and the age and idle
  limits on warm sockets are left to `test_codex_upstream_ws.py`.
- **The Codex binding change is injected at the fetch.** No wire event can
  revoke a binding mid-request; `codex_binding_revoked` revokes it after the
  catalog fetch returns and before the gateway re-reads it, which is the
  window the check exists for.
- **The Codex token is never refreshed.** The seeded subscription token
  never nears expiry, so the refresh path (a network POST through
  `urllib`) is covered by the unit suites, not the corpus.
- **The runner hop stops at the gateway's NATS client.** The fake replaces
  the `nats` module `runner_model_proxy` uses and answers from a script, so
  the relay pod (`RunnerModelRelay`), the runner's WebSocket and the runner
  process itself are not exercised, nor is a broker. A request that fails on
  a live subject, a relay timeout and client-close cancellation mid-stream
  are left to `test_runner_model_proxy.py` and
  `test_openai_gateway_runner_responses.py`.
- **The probes answer in process, not to a kubelet.** `/ping` and
  `/health` are recorded on a gateway-role app through `TestClient`, so their
  shape and the role's `mcp_server: not_applicable` are proved, but probe
  timing, a saturated pool and a database outage are not. The case creates
  the request and auth engines first (`probe.warm_engines`), as a pod that
  has served a request has them, and the pool counters are masked. The fleet status
  bucket behind `/health/plugins` is an in-memory stand-in for JetStream, and
  the GitHub releases lookup behind `/version` is replaced by the seeded
  catalog.
- **The capacity lab is not a recorder.** It is payload-free by policy, with a
  test enforcing that artifacts carry no headers or bodies. Recording bytes
  there would reverse a deliberate design invariant, which is why this corpus
  is recorded in-process instead.

## Adding a fixture

1. Reserve the id in [the matrix](matrix.md) if it is not already there.
2. Add a `FixtureCase` to the slice's module under
   `backend/tests/gateway_golden/cases/`, naming the
   matrix rows it proves and scripting the upstream's replies.
3. Record with `PRELOOP_RECORD_GATEWAY_GOLDEN=1`, then **read the generated
   file** — it is the artifact under review, not the case definition.
4. Remove the id from `pending.toml`.
5. Re-record a second time and confirm the file is unchanged.
