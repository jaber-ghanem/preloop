# Gateway Rust Migration

Status: Draft (exploration complete, implementation pending)
Scope: Replace Preloop's Python model gateway data plane with a Rust implementation that is a **drop-in replacement** — same routes, wire behavior, accounting, governance, plugins, configuration, observability, and deployment surfaces — to cut per-request CPU/RAM and reduce serving cost.

**Hard requirement:** the Rust gateway must maintain *everything that already exists*. No feature may be silently dropped, permanently flag-gated off, or simplified. During migration an internal Python forward path may be used as a temporary safety net for a not-yet-ported branch, but the final release must remove that dependency for all gateway routes and pass a full compatibility contract (Section 4) before Python gateway serving is retired.

---

## 1. What "the gateway" is today

The gateway is Preloop's OpenAI-, Anthropic-, and Gemini-compatible LLM proxy. All managed-runtime model traffic enters here for auth, governance, model resolution, provider translation, streaming relay, and usage/cost accounting.

### 1.1 Ingress routes (mounted in `backend/preloop/api/app.py::_register_gateway_routes`, ~line 995)

| Prefix | Endpoint module | Routes |
|---|---|---|
| `/openai/v1` | `api/endpoints/openai_gateway.py` | `GET /models`, `POST /chat/completions`, `POST /responses`, `POST /embeddings` |
| `/anthropic/v1` | `api/endpoints/anthropic_gateway.py` | `POST /messages`, `POST /messages/count_tokens`, `GET /models` |
| `/gemini/v1beta` | `api/endpoints/gemini_gateway.py` | `GET /models`, `GET /models/{name}`, `POST /models/{name}:generateContent`, `POST /models/{name}:streamGenerateContent` |

`OPENAPI` schema excluded (`include_in_schema=False`) for gateway routers.

### 1.2 Service layer sizes (approximate, Python lines)

| File | Lines | Role |
|---|---:|---|
| `services/openai_gateway.py` | 13,951 | Monolithic core: auth context enrichment, model resolution/aliasing/autoregistration, policy hooks, budgets, provider dispatch (LiteLLM + passthroughs), streaming translation, usage recording, session summaries, error normalization |
| `services/model_gateway_events.py` | 1,290 | Event emission + secret redaction |
| `services/model_gateway_usage.py` | 899 | Usage query/reporting service |
| `services/gemini_gateway.py` | 696 | Gemini translation/adapter |
| `services/model_gateway_auth.py` | 656 | Bearer/runtime-principal auth, model allowlists |
| `services/model_gateway_budget_enforcer.py` | 651 | Budget/plan enforcement wrapper |
| `services/model_gateway_budget.py` | 629 | Budget policies and checks |
| `services/model_gateway_errors.py` | 472 | Error taxonomy + upstream error classification |
| `api/endpoints/anthropic_gateway.py` | 402 | Anthropic ingress + seat/IdP/trusted-upstream auth |
| `services/gateway_streaming.py` | 147 | ASGI streaming response finishing bookkeeping after last body frame |
| `services/gateway_execution.py` | 144 | Immutable snapshots passed across DB phases |
| `api/gateway_auth_dependency.py` | 136 | Shared bearer auth dependency |
| `services/model_gateway_stream_observer.py` | 135 | Stream observation/usage extraction |
| `services/model_gateway_denials.py` | 180 | Denial classification/messages |
| **Supporting** | | `gateway_accounting_check.py`, `gateway_activity_body.py`, `gateway_activity_maintenance.py`, `gateway_claude_seat_auth.py`, `gateway_error_alerts.py`, `gateway_event_history.py`, `gateway_idp_auth.py`, `gateway_tool_activity.py`, `gateway_upstream_identity.py`, `gateway_usage_export.py`, `gateway_usage_index_queue.py`, `gateway_usage_search.py`, `host_exec_gateway.py` |

### 1.3 Runtime role / deployment

- Dedicated process role via `PRELOOP_SERVICE_ROLE=gateway` (also `all`, `chat`); see `api/app.py:327-330`, `services/service_roles.py`.
- Gateway-only processes skip control-plane routes, API background workers, sweepers, MCP, flow orchestration (`api/app.py::_register_control_plane_routes` is API-only). They DO load gateway plugin lifecycle hooks (`on_gateway_startup` / `on_gateway_shutdown`; required hook failure blocks traffic).
- Docker Compose: `gateway` service in `docker-compose.yml` (~line 127), host port 8001 → container 8000, same image, `command: python -m preloop.server ...`.
- Helm: `helm/preloop/templates/gateway-deployment.yaml`, `gateway-hpa.yaml`, `configmap-nginx.yaml`, `control-plane-networkpolicy.yaml`.
- `api`/`all` roles still own background passes; a split deploy needs at least one of them.

### 1.4 Request hot path (per model call)

1. **HTTP ingress** (FastAPI/Starlette) — parse body, extract headers.
2. **Auth** (`gateway_auth_dependency.py`, `model_gateway_auth.py`): bearer token hash lookup, runtime-session revocation/ended checks, tenant/account checks, runtime principal, model allowlists, flow-execution marker (`host_exec_gateway`). Anthropic adds IdP bearer, Claude seat bearer, trusted-upstream identity.
3. **Model resolution** (`OpenAIGatewayService._resolve_requested_model*`): account-scoped aliases, gateway alias collisions, flow-bound model, Claude/Codex subscription-OAuth family autoregistration + upstream verification.
4. **Preflight governance**: gateway halt/kill switch, per-execution ceilings (`max_total_tokens`, `max_usd`, `max_turns`), repeated identical upstream failure breaker, budget policies (`model_gateway_budget*`), context-window checks, model allowlists.
5. **Request policy & optimization**: `enforce_request_policy` / response policy (`model_content_policy`), governance tool stripping, context optimization (`context_optimization.py`), hosted-spend plugin meter hooks, operator notes.
6. **Session identity**: resolve/create `RuntimeSession` from `X-Preloop-Session-Id`, vendor headers (Claude/Codex/OpenCode), `prompt_cache_key`, idle closer, parent lineage.
7. **Credential resolution**: secret service / vault, OAuth refresh with per-account serialized lock, API-key/ambient (Bedrock/Azure) credentials.
8. **Provider dispatch**:
   - LiteLLM SDK (`litellm.completion` / `litellm.embedding`, pinned `>=1.103.9,<1.114`) as the default transcode adapter.
   - Native passthroughs with direct `httpx`: Anthropic subscription-OAuth verbatim (`/v1/messages`), OpenAI-shaped `/responses` native passthrough, OpenRouter adapter, DeepSeek reasoning continuation, Codex ChatGPT-OAuth (`/backend-api/codex/responses`, optional WebSocket transport with warm sockets/session-affinity).
   - Gemini translation adapter.
   - Runner-bound local models over bounded runner transport.
9. **Retry ownership**: gateway-owned bounded retries (nested LiteLLM/SDK retries disabled), Retry-After handling, terminal vs retryable classification.
10. **Streaming relay**: sync generator → thread offload (`run_db_off_loop`) → ASGI `GatewayStreamingResponse`; SSE translation/normalization for OpenAI Chat/Responses/Anthropic/Gemini, tool-call deltas, usage chunks, `[DONE]`/`message_stop`; headers (`X-Preloop-Warning`, `X-Preloop-Usage-Id`, `X-Preloop-Runtime-Session-Id`, `x-codex-turn-state`).
11. **Accounting/observability** (post-stream via deferred record): `ApiUsage` row, budget rollups, usage search indexing (queued worker), `ModelGatewayEventEmitter` redacted request/response events, tool activity, runtime session summary cadence (1/10/20…), OTLP GenAI spans, error alerts via NATS JetStream KV throttle.
12. **DB ownership model**: no SQLAlchemy session spans provider I/O. Each phase opens/closes its own worker session ("Gateway database ownership" in `docs/architecture/gateway.md`). OAuth refresh is the explicit exception (holds serialized lock across bounded HTTP refresh).

### 1.5 Hot-path dependencies

- **Python-only / hard to port**: LiteLLM provider adapter breadth (price map, param support, OpenRouter/Anthropic/Azure/Bedrock quirks), Python in-process plugin system (`preloop.plugins`, `on_gateway_startup`, request/response policy hooks, service registry), content policy engine, context optimization, tokenizer-based preflight estimation (chars/4 fallback), OAuth refresh + Fernet encryption, account/session CRUD semantics via `preloop.models.crud`, SQLAlchemy/Alembic models, Pydantic schemas.
- **External infra**: PostgreSQL (SQLAlchemy sync + async), NATS JetStream (alerts/KV, events, usage index queue), secrets/vault, price catalog (`services/data/model_prices.json` + runtime refresher), OTLP.
- **Existing observability/perf harnesses**: `scripts/measure_gateway_overhead.py` (TTFB/TTLB/EOS gap, paired direct-upstream comparison), `scripts/perf/benchmark_gateway_usage.py`, `scripts/measure_gateway_index_memory.py`, `scripts/capacity/`, `docs/operations/gateway-memory.md`, `docs/operations/gateway-activity-storage.md`.

### 1.6 Tests today

- `backend/tests/endpoints/test_*gateway*.py` (~22 files) + `backend/tests/services/test_*gateway*.py`, prompt-cache/streaming/usage parity suites (see `.github/pytest-split-durations.json` for the full list).
- Known contract tests: `test_gateway_worker_ownership.py`, `test_gateway_streaming_accuracy.py`, `test_gateway_pool_lifetime.py`, `test_gateway_usage_total_consistency.py`, `test_gateway_json_mode_translation.py`, `test_gateway_late_usage_rollup.py`, `test_openai_gateway_retry.py`, `test_gateway_error_origin.py`, Anthropic/IdP/trusted-upstream suites, Gemini suite.

---

## 2. Why Rust, and what to expect

Cost driver is not raw request throughput alone — it is **replica count and memory per concurrent stream**:

- Python process holds request + response bodies (parsed multiple times), LiteLLM objects, and thread-offloaded sync generators per in-flight stream; doc notes per-request memory sizing and OOMKill incidents (#670).
- Each in-flight stream occupies Python CPU for SSE parsing/translation and GIL-bound JSON work; concurrency scales with workers/threads and RAM.

Rust wins where:
- HTTP/1.1+HTTP/2 framing, header handling, connection pooling, keep-alive (hyper/reqwest/tower).
- Zero-copy/streaming SSE parsing and byte relay with small, bounded per-connection memory.
- High concurrency of I/O-bound streams with no GIL, async tasks cheap (~KB per task).
- Lower baseline RSS → denser pods / fewer replicas, lower TTFB overhead, less CPU per streamed token.
- Predictable memory bounds and graceful cancellation/drop semantics.

Rust does **not** automatically eliminate cost from:
- Database queries/writes per request (auth, budget/usage rows, session lookup) — still Postgres round-trips unless cached/batched.
- Provider adapter complexity (LiteLLM is large and changes).
- Python plugin/governance logic if left in-process or called synchronously.

**Key implication:** the biggest win comes from moving the **HTTP/SSE data plane** and keeping stateful/complex governance on a stable boundary (Python control plane or async event pipeline), while still guaranteeing a 100% drop-in behavior contract.

---

## 3. Migration approach

### 3.0 Replacement scope (confirmed with the author)

Rust replaces **only the dedicated gateway service/process**, not the entire backend. Concretely:

- The Rust binary/container takes the place of the `PRELOOP_SERVICE_ROLE=gateway` deployment (docker-compose `gateway`, Helm `gateway-deployment`). It serves only `/openai/v1`, `/anthropic/v1` and `/gemini/v1beta`, with no control-plane/API routes and no background passes.
- The Python API/control plane, CRUD layer, auth/budget/policy services, plugin system, accounting workers, scheduler and `chat-worker` remain as they are (Option A below). In the drop-in contract, "same persistent side effects" means Rust produces the same DB/accounting/event effects through those existing Python services/components or approved direct writes, not that Rust reimplements the whole backend.
- Single-process `all`-role installs (native/single-node) currently mount gateway routes in the Python process as well. That is outside the Rust replacement target: those installs keep using the Python gateway path unless/until an internal proxy from the Python `all` process to the Rust gateway is added. Clients and deployments that use the dedicated gateway role see no difference.

### 3.1 Non-negotiable: drop-in replacement

Within the scope above, the Rust service must be deployable in the exact same slot as the Python gateway process:

- Same image entry contract: serves the three gateway route prefixes on the configured port, honours `PRELOOP_SERVICE_ROLE=gateway` (plus `all`/`chat` if the Rust process is ever embedded), starts only gateway work (no API routes, no background passes), exposes the same `/health` fields.
- Same environment variables, defaults, validation, feature flags, per-account `meta_data` overrides, per-model `meta_data` overrides, and per-deployment settings as the Python gateway today.
- Same request/response wire contract for every route, provider, streaming and non-streaming variant, including status codes, error bodies/classes/origins, headers, SSE event sequences, and timing semantics.
- Same persistent side effects: `ApiUsage` rows, budget rollups, runtime-session creation/closure/lineage, usage search documents, gateway events, tool activity, admin alerts, OTLP spans, plugin lifecycle hooks.
- Same security and locking behavior: auth rejection rules, secret handling, log redaction, OAuth refresh locking, trusted-upstream/IdP/seat authentication.

### 3.2 Architecture: Rust data plane + Python control plane (or full port), behind one drop-in service

Two implementation shapes can satisfy the drop-in requirement:

- **Option A (recommended): Rust gateway service + Python control plane behind an internal contract.**
  The Rust binary replaces the Python `gateway` role as the externally visible service. For complex/stateful operations (auth/model resolution, policies, budgets, credential resolution/OAuth refresh, plugins, autoregistration, accounting writes) it calls a Python control-plane service over an internal versioned RPC (or consumes/publishes events). This keeps plugin/EE behavior intact while moving HTTP parsing, SSE translation/relay, provider HTTP calls, connections, retries, and metering emission into Rust. The internal hop must be fast (cached, batched, or async where contract allows) and health-checked; it is an implementation detail invisible to clients.
- **Option B: Full Rust port including control plane and DB.** All logic and persistence move to Rust (`sqlx`/`tokio-postgres`), including ported adapters, policy engine, plugins (WASM or sidecar), pricing, and usage queries. Higher effort and higher parity risk for plugin/EE surfaces, but single binary.

In both cases, the external contract is identical and drop-in. During migration only, a **compatibility fallback** may forward unported internal branches to the existing Python gateway implementation so early traffic can shift safely; every fallback branch must have a removal ticket and the final gate is zero fallback usage (Section 4, G4).

### 3.3 Recommended rollout shape

1. Build contract fixtures and parity harness first from the current implementation.
2. Implement Rust ingress + passthrough providers + accounting contract, parity-tested route by route.
3. Port each remaining feature/provider branch until the compatibility fallback has no reachable route.
4. Run shadow/dual-run comparisons, then canary cutover per route/provider, then swap the `gateway` deployment.
5. Retire Python gateway serving only after the full drop-in compatibility contract passes on production-equivalent fixtures and a steady-state dual-run window.

### 3.4 Target Rust service topology

```
Clients (Claude Code, Codex, OpenCode, agents)
        │  HTTP/1.1, HTTP/2, SSE, WebSocket (Codex)
        ▼
┌──────────────────────────── Rust `preloop-gateway` ────────────────────────────┐
│ ingress (axum/hyper/tower)                                                     │
│  ├─ body limit / decompress / request-id / OTLP trace extraction               │
│  ├─ route group: openai | anthropic | gemini                                   │
│  ├─ auth + model resolution + preflight (cached control-plane client)          │
│  ├─ request/response policy, tool stripping, context optimization hooks        │
│  ├─ provider adapter layer:                                                    │
│  │    passthrough (raw stream copy) | transcode (JSON rewrite + SSE mapping)   │
│  │    OpenAI chat/responses, Anthropic messages, Gemini, embeddings,           │
│  │    Codex HTTP + WebSocket, runner-local transport                           │
│  ├─ retry/error classifier (shared taxonomy contract)                          │
│  ├─ streaming relay: backpressure, cancellation, client-disconnect handling    │
│  ├─ runtime session resolution/headers + idle closer                           │
│  └─ metering emitter (bounded channel → durable queue → accounting)            │
└───────────────┬──────────────────────────────┬─────────────────────────────────┘
                │ control-plane RPC            │ usage/events (async, durable)
                ▼                              ▼
   Python control plane (existing services)   Python accounting/workers
   - auth/model resolution, allowlists        - ApiUsage write, budget rollups
   - budget/policy/plugin/custom hooks         - search index queue, summaries
   - credential resolution/OAuth refresh       - events, alerts, OTLP export
   - autoregistration, session lookup/create
```

Design points:
- **Control-plane RPC contract**: versioned internal API (gRPC via tonic or JSON/HTTP over mTLS) returning immutable snapshots (mirror `gateway_execution.py` dataclasses). Must define timeouts, fail-closed vs fail-open per check (match today: budget eval fail-open on unpriced, auth fail-closed).
- **Caching**: price/budget cache and the two short-TTL caches that exist today (kill-switch halted scopes, account governance metadata) with revocation pub/sub (NATS) for invalidation. Never cache secrets longer than needed; OAuth refresh stays in Python lock. **Authentication is not cached**: `model_gateway_auth.py` states as a deliberate rule that credentials and their current bindings are checked on every call, and authentication also writes `last_used_at` per request. [ADR 0002](../decisions/0002-gateway-rust-boundary.md) declines the auth cache this section originally proposed; reinstating it needs its own record and its own G3 argument.
- **Metering path**: emit a versioned usage event (request id, account/key/model, tokens, cost inputs, timings, error class, redacted payload refs) synchronously to a bounded in-memory queue; flush after response body completion semantics match current deferred recording; backpressure policy must be explicit (drop vs block) and preserve exactly-once row semantics via idempotency key (request id).
- **Streaming semantics**: port `GatewayStreamingResponse` behavior — finish terminal SSE frame before bookkeeping, cancellation/drop drains pull, late usage rollup on incomplete streams, header emission before body generator resolution where currently true (streaming ignores some headers).
- **Provider transports**: reqwest/hyper for HTTP/1.1+2; `tokio-tungstenite` for Codex WS; connection pool per upstream/credential; proxy support; TLS/CA; HTTP/2 keepalive.
- **Config parity**: env vars, feature flags (`model_gateway_*`, `CODEX_UPSTREAM_WEBSOCKET*`, `MODEL_GATEWAY_*`, `GATEWAY_ERROR_ALERT_INTERVAL_SECONDS`, HSTS, OTLP etc.), per-account `meta_data`, per-model overrides.
- **Plugin boundary**: Python plugin hooks (`request_dependency`, policy, hosted_spend, session title service registry) exposed via control-plane RPC or local Unix socket; define hook ordering and failure behavior identical to today. Keep gateway startup hook handshake so dedicated Rust process fails closed if required plugin hook fails.
- **Observability**: OTLP GenAI spans matching `gen_ai.conversation.id`; structured logs with redaction parity; `/health` fields (model price map, etc.); error alert throttle via NATS KV.

---

## 4. Drop-in compatibility contract (release gate)

The Rust gateway is only accepted as a drop-in replacement when **all** of the following pass against the production-equivalent fixture corpus and dual-run comparison. Any single failure blocks cutover.

### G1. Route and protocol parity
- Every route in Section 1.1 exists with identical method/path/prefix, status codes, and `include_in_schema` behavior.
- OpenAI Chat Completions, Responses (native passthrough + transcode fallback + Codex payload), Embeddings; Anthropic Messages + count_tokens + models; Gemini generate/stream/models; model listing.
- Streaming and non-streaming variants for every supported branch.
- Provider coverage matches today: LiteLLM-routed providers, OpenRouter, DeepSeek reasoning continuity, Anthropic subscription-OAuth passthrough, OpenAI native Responses passthrough, Azure/Bedrock ambient credentials, Codex ChatGPT-OAuth HTTP + opt-in WebSocket, runner-bound local models.

### G2. Wire-fidelity parity
- Byte/event-level SSE parity: event names, JSON field shapes, order, terminal events (`[DONE]`, `message_stop`), tool-call deltas, usage chunks, keepalives, error events after stream open.
- Headers: `X-Preloop-Warning` (order, 256-char truncation), `X-Preloop-Usage-Id` (non-streaming `/openai/v1` only when row written), `X-Preloop-Runtime-Session-Id` (all three prefixes incl. streaming), `x-codex-turn-state` relay, Anthropic header relay rules, CORS exposure, Codex routing headers, OpenCode identity allowlist, no credential relaying.
- Error parity: status, body shape, `origin`, error class/status taxonomy, terminal vs retryable behavior, `Retry-After`, `upstream_protocol` 400, `hosted_tariff_unconfigured` 503, `gateway_translation_error` 500, `repeated_upstream_failure` 424, `execution_budget_exceeded`, budget/protocol denials.
- Request/response transformations: max token alias precedence, reasoning effort, JSON mode/schema translation, tool normalization/stripping, context optimization, response output item construction, Anthropic blocks/cache_control/beta merge, DeepSeek encrypted reasoning items (scope binding, 4 MiB limit, invalid_reasoning_content).
- Timing/ordering: no bookkeeping before final body frame; late usage rollup; stream disconnect abort; no replay after stream output.

### G3. Auth and governance parity
- All credential types: plain API key, runtime-principal bearer, flow-execution marker, read-only review, ended-session rejection, Anthropic seat bearer, IdP bearer, trusted-upstream identity (only when credential flagged), host-exec marker.
- Model resolution: account aliases, alias collisions/warnings, flow-bound model, Claude/Codex family autoregistration (flags, verification, cache TTLs), subject allowlists.
- Kill switch/halt, per-execution ceilings (env defaults + flow overrides + messages), repeated-failure breaker (fingerprint logic, default N, terminal classes), budget policy evaluation (account/flow/agent/key/user/alias), unpriced fail-open + warning header + admin alert, pricing overrides/prepaid/fx, subscription $0 spend + API-equivalent metadata.
- Content policy request/response hooks, governance tool stripping, hosted-spend metering plugin, context optimization, operator notes, session summary/title service boundaries.
- Gateway startup/shutdown plugin handshake; required startup hook failure blocks serving; dedicated gateway runs zero background passes.

### G4. Persistence and accounting parity
- `ApiUsage` rows: account/key/model/alias/provider, tokens incl. cache breakdown and warnings, cost source (`unpriced`/override/subscription), rate-limit telemetry columns/snapshot, provider identity, tool meta/fingerprint, error class/status/timings, transport/ws fields, purposes/summary tagging.
- Budget rollup and spend semantics; execution metrics/failure categories; runtime-session creation, parent lineage, idle closer, summaries, titles; usage search documents/queue; gateway events + redactions; tool activity; admin alert KV throttle semantics.
- DB ownership rule: no long-lived DB transaction/session across provider I/O; OAuth refresh serialization preserved; repeated-cancellation worker drain semantics preserved. Per [ADR 0002](../decisions/0002-gateway-rust-boundary.md) the ledger is written by a Python consumer through `preloop.models.crud`, so no exception to the DB-access rule is claimed; the consumer keeps the usage row and its budget rollups in one transaction.
- **G4 fallback-zero gate:** the compatibility forward-to-Python path is disabled and verified unreachable/zero-hit in production metrics; deleting it is part of the final release.

### G5. Config, observability, deployment parity
- All gateway env vars/flags and defaults/validation match; config diff test passes.
- `/health` payload fields match (including model price map state); OTLP GenAI spans/attributes; structured log fields/redaction; Sentry boundary behavior; error alert metrics.
- `PRELOOP_SERVICE_ROLE` behavior, `docker-compose.yml` gateway service, Helm `gateway-deployment.yaml`/HPA/nginx/network policy, ports, graceful shutdown/drain, resource limits re-sized from measured use.

---

## 5. Task breakdown

Tasks are ordered by dependency. Each has an ID, deliverable, and exit criteria. Estimates are rough t-shirt sizes for orientation. Every task must preserve the drop-in contract; tasks that cannot guarantee parity must use a temporary compatibility fallback tracked with a removal ticket.

### Phase 0 — Baseline, inventory, and decision gates

- [x] **T0.1 Capture current cost/latency baseline** (M)
  - Canonical target: dedicated `PRELOOP_SERVICE_ROLE=gateway` process only (1 CPU / 1 GiB caps from `scripts/capacity/compose.yaml`), deterministic local fake upstream (no provider keys), concurrency levels 1, 8, 32, 64.
  - Cover OpenAI Chat Completions, Responses, Embeddings, Anthropic Messages, Gemini generate/stream and model listing (streaming and non-streaming where supported), tiny and large payloads; measure paired direct-to-fake vs through-gateway latency plus per-stage client latency, errors, throughput, gateway RSS/CPU, DB pool and usage-queue health.
  - Store checked-in summary in `scripts/perf/results/gateway-baseline-<date>.json` and method/tables in `docs/operations/gateway-migration-baseline.md`; keep the rerun command as the Phase 5 comparison protocol.
  - Results recorded 2026-12-14: [baseline doc](../../operations/gateway-migration-baseline.md), checked-in JSON `scripts/perf/results/gateway-baseline-2026-12-14.json`, harness `scripts/capacity/gateway_run.py` + `scripts/perf/summarize_gateway_baseline.py`.
  - Optional deferred check (needs real provider keys): `scripts/measure_gateway_overhead.py` paired real-upstream series.
- [x] **T0.2 Feature/route inventory complete** (S)
  - Walk every code path in `openai_gateway.py` and endpoints; produce feature matrix: route/provider/streaming/auth type/feature flags (`meta_data.gateway.*`, account flags)/DB tables touched/plugin hooks invoked.
  - Mark which features are OSS core vs EE plugin-provided (hosted_spend, billing entitlement hooks, session title/summary service registry).
  - Tag each row with the golden fixture IDs that prove parity (feeds G1–G5).
  - Results recorded 2026-12-14: [gateway migration matrix](matrix.md), covering routes, auth, model resolution, providers/transports, protocol/streaming behavior, governance, accounting side effects, plugin/EE hooks, flags/deployment, and explicit out-of-scope surfaces.
  - Exit: reviewed matrix in `docs/architecture/gateway-migration/matrix.md`, every row mapped to tests and reserved golden fixture IDs.
- [x] **T0.3a Golden wire corpus — harness, format and first slice** (M)
  - Deterministic fixture format, in-process recorder, replay suite, structural diff and a coverage gate tying the corpus to the T0.2 inventory.
  - Delivered 2026-12-15: [corpus format and burn-down](corpus.md); harness in `backend/tests/gateway_golden/`, fixtures in `backend/tests/fixtures/gateway_golden/`.
  - Recording runs in-process against the real app, real auth and a scriptable capturing loopback upstream: `PRELOOP_RECORD_GATEWAY_GOLDEN=1 pytest backend/tests/gateway_golden/`. Without the flag the same suite replays and asserts. The capacity lab is payload-free by policy and is deliberately not used as a recorder.
  - First slice recorded: the OpenAI family — chat stream/non-stream, tool calls, embeddings, model listing, auth failures, upstream 4xx, retry success/terminal, explicit session header. Each fixture captures the forwarded upstream request, the client-facing response or SSE frame sequence, and the `ApiUsage`/`RuntimeSession` rows it wrote.
  - Exit: ✅ recorder proven end to end — two consecutive recordings are byte-identical, a tampered fixture fails replay with a readable diff, and the coverage gate accounts for every reserved id.
- [x] **T0.3b Record the remaining fixture families** (L)
  - **All 357 reserved `gf.*` ids are recorded**: 329 in the wire corpus and the last 28 in T2.2's [config corpus](config-corpus.md). `pending.toml` is empty; `test_corpus_coverage.py` counts both corpora and fails if any reserved id is unaccounted for, if the pending list grows, or if an id is recorded twice.
  - Slice 1 recorded 2026-12-16: model resolution, allowlists, principal authorization, Claude autoregistration and credential validation (39 fixtures, every id that was routed to T4.1). Two matrix wildcards were enumerated into concrete ids (345 → 352 reserved). Five ids were moved to T3.3/T3.5/T3.10 because they need upstreams the loopback cannot play; the [corpus doc](corpus.md#coverage-and-the-burn-down) lists them. The harness now seeds declaratively ([seeding](corpus.md#seeding)), and every replay asserts that no minted credential reaches the response or the logs.
  - Recorded behavior that differs from the matrix prose: an unknown alias is a 404 with no error code, not `model_not_authorized`. The Anthropic allowlist denial is a 400 on the wire but 403 in the usage row.
  - Slice 2 recorded 2026-12-16: the Anthropic family (35 fixtures, every id that was routed to T3.5 or T3.1). It covers Messages (litellm route, transcode and subscription passthrough, stream and non-stream), a mid-stream transport fault, `count_tokens`, the listing, and the whole ingress auth chain: `x-api-key`, bearer, trusted upstream, Claude seats and customer IdP.
    - The three ids slice 1 parked behind fixed Anthropic URLs are among them. Those URLs are module constants read at call time. The seed key `anthropic_hosts: loopback` declares them pointed at the fake, which makes these hosts a configuration requirement for the Rust gateway (T2.2).
    - IdP discovery and JWKS come from the suite's in-process stub.
  - Recorded in slice 2 and worth knowing for the port:
    - On an Anthropic **API-key** model (litellm route), the client gets litellm's `chatcmpl-<uuid>` id and the gateway alias as `model`, not the upstream's `msg_` id and model. Only the subscription passthrough relays the upstream message unchanged.
    - Trusted-upstream and IdP requests trigger a second upstream call: the gateway's session summarizer, recorded as a `session-summary` usage row on the same model. Seat requests do not trigger it. Whoever owns summaries after the cut (T4.7) has to reproduce or relocate that call.
    - A mid-stream upstream disconnect reaches the client as HTTP 200 followed by `event: error`, and is recorded as a 502 `upstream_disconnect` usage row.
    - Two gateway error bodies have no `origin`: `Missing anthropic-version header` (400), and the trusted-upstream 429 contract, which is deliberately limited to `type` and `message`.
    - An upstream `retry-after` on a passthrough 429 is not relayed to the client. Only the `anthropic-ratelimit-unified-*` headers and `x-should-retry` are.
    - The `count_tokens` allowlist denial names "this agent's allowed models" even when the allowlist is the API key's.
  - Slice 3 recorded 2026-12-16: the Responses route and DeepSeek reasoning (23 fixtures, every id that was routed to T3.2 or T3.4). It covers native passthrough (JSON, stream, abort), the chat transcode (text, tools, freeform, reasoning, mid-stream fault), both 404 fallbacks, the absence cache, and DeepSeek's encrypted reasoning round trip, `reasoning_effort` and `json_schema` downgrade.
    - The pending reason "passthrough client seam" was wrong. The native passthrough posts to `{api_endpoint}/responses`, so a model seeded at the loopback is enough.
    - DeepSeek's `reasoning_effort` and JSON-mode gates check module-constant hosts. The seed key `deepseek_hosts: loopback` declares them pointed at the fake, so the Rust gateway must make them configurable (T3.4).
  - Recorded in slice 3 and worth knowing for the port:
    - Auto mode is the default. An `openai` model with an endpoint goes native to `/responses`, not to chat, unless the model is pinned to `transcode`.
    - A successful native stream ends at the upstream's `response.completed`, with no `[DONE]`. The transcode and both error paths append `[DONE]`.
    - The native branch relays the upstream's `model` and `id`. The transcode answers with the gateway alias as `model`, and its non-stream message item reuses the response id.
    - A mid-stream fault on the native path records a 502 usage row with estimated tokens (`usage_estimated: true`). The same fault on the transcode records a 502 with zero tokens.
    - The error event injected after a native fault has no `event:` line, although every relayed upstream frame has one.
    - DeepSeek `reasoning.effort: medium` goes upstream as `reasoning_effort: high`. A chat `json_schema` for a DeepSeek model becomes `json_object` plus the schema as a system message.
  - Slice 4 recorded 2026-12-16: the chat-completions provider adapters (27 fixtures, every id that was routed to T3.3). It covers the remaining OpenAI chat branches (JSON mode, parallel tools, stream normalization, streamed tool deltas, mid-stream fault, response headers), OpenAI-compatible and custom endpoints (off-registry routing, embeddings, a foreign error body, the private-endpoint refusal, a private-CA HTTPS upstream, OpenCode identity relay), Azure (key, stream, Entra ID success and failure), Bedrock (imported key, ambient key, mixed credential, Titan embeddings), OpenRouter (usage flag and attribution, routing policy, streamed cost) and Qwen (reasoning, finish-reason fix, thinking controls, explicit caching).
    - Bedrock embeddings were broken and are fixed in this slice's first commit. The gateway sent embeddings with the chat model string `bedrock/converse/<id>`; LiteLLM refused Titan models before any request and posted Cohere models to a mangled path. Embeddings now route as `bedrock/<id>` and reach `/model/<id>/invoke`.
    - The loopback upstream gained an HTTPS listener with a throwaway CA, and Bedrock's `/converse` and `/invoke` routes. Azure needs no route of its own.
    - New seed keys declare the conditions the Rust gateway must make configurable: `qwen_hosts` (the `*.aliyuncs.com` rule for `qwen` rows) and `opencode_zen` (the one endpoint that receives client identity headers). `azure_entra` and `bedrock_ambient` stand in for a pod's workload identity and environment.
  - Recorded in slice 4 and worth knowing for the port:
    - Azure with a dated `api_version` posts to `{endpoint}/openai/deployments/<deployment>/chat/completions?api-version=…` with the key in `api-key`. Entra ID sends `Authorization: Bearer` instead and records `upstream_credential_type: ambient`. A token failure is a 401 `azure_entra_token_error` and records `error_class: upstream_auth`.
    - Bedrock chat becomes a Converse call to `/model/<url-quoted id>/converse`. An imported credential with an API key uses it alone as a bearer: IAM keys in the same secret are never sent. The client gets a LiteLLM-generated `chatcmpl-<uuid>` id.
    - OpenRouter always gets `usage: {include: true}`; LiteLLM adds it even when `OPENROUTER_USAGE_ACCOUNTING` is off. A saved routing policy replaces the client's `provider` field whole. The client response keeps OpenRouter's `gen-` id, which is also the usage row's `upstream_request_id`.
    - The matrix's `alibaba` provider name is not recognised. Model Studio controls belong to `qwen` and `dashscope` rows, and `reasoning_content` and the stop→`tool_calls` fix to `qwen` only. Explicit cache mode is recorded in `usage_details` as `_preloop_cache_mode`.
    - Chat stream normalization drops empty keep-alive deltas and fields such as `system_fingerprint`, and requests `include_usage` upstream even when the client did not.
    - A custom upstream's non-OpenAI error body is not relayed: the client gets the upstream status with the message `Error code: 422`.
    - The `X-Preloop-Warning` cut at 256 characters can land inside a row id. A fixture or client that parses it must not assume whole ids.
    - OpenCode identity headers are relayed only on the native `/responses` passthrough to the exact Zen endpoint, never on chat.
  - Slice 5 recorded 2026-12-16: the Gemini routes and the rest of embeddings (23 fixtures, every id that was routed to T3.6 or T3.7). It covers Gemini auth (header, query key, invalid), listing and lookup (prefix stripping, disabled models, public-name resolution), generateContent on the transcode and native paths (text, generation config, tools, multi-turn function calls, an upstream error), streamGenerateContent (transcode text, native tools and text, a native `response.failed`, pre-stream validation), and embeddings (forwarded options, token-array input, partial usage, the stream check, the vector-free recording payload).
    - Three bugs were fixed in the slice's first commit. On a model forwarded natively to `/responses`, streamGenerateContent dropped every frame, because the relayed frames start with `event:` and the translator only read frames starting with `data: `; clients got an empty STOP, and a `response.failed` also became STOP. The native body carried `max_tokens` and `stop`, which the Responses API does not take; it now sends `max_output_tokens` and drops `stop` (the transcode still forwards both). And the access-log filter never scrubbed httpx request lines, because httpx logs the URL as an object; it now does, covers `httpx2`, and redacts a Gemini `?key=` there and in Sentry URLs.
    - The harness substitutes placeholders in the request path, for `?key=`, and gained `observe: recorded_payload` for the payload usage recording, events and indexing receive.
  - Recorded in slice 5 and worth knowing for the port:
    - Gemini routes run on the Responses path, so their usage rows say `endpoint: /openai/v1/responses`, and nothing on the row marks the request as Gemini. They send no `X-Preloop-Usage-Id` or `X-Preloop-Warning`; `X-Preloop-Runtime-Session-Id` is returned when a session is attributed, and a new session triggers the summarizer, as on the other routes.
    - Only budget, 403 and 429 errors are converted to the Gemini envelope. An upstream 400 reaches a Gemini client in the OpenAI envelope. Auth errors carry an ErrorInfo detail with `origin: gateway`; model-not-found and validation errors carry no details.
    - `finishReason` is always `STOP`, including for tool calls and for a `response.incomplete` (max tokens) upstream. `modelVersion` is the gateway alias on the transcode and the upstream's model on the native path.
    - A native `response.failed` reaches the client as a 502 Gemini error frame on an HTTP 200 stream, but the usage row records the request as a 200 with no error class.
    - `alt=sse` is accepted and ignored: the stream is always SSE.
    - Every case pins `responses_api`. Auto mode probes the upstream and remembers a missing `/responses` for 15 minutes per base URL, process-wide.
    - Embeddings check `stream` before resolving the model, so `stream: true` on an unknown model is a 400, not a 404. Input is not inspected beyond emptiness. When the upstream reports only `prompt_tokens`, the client sees `total_tokens: 0` while the usage row stores the completed total.
  - Slice 6 recorded 2026-12-16: core governance (23 fixtures, every id that was routed to T4.2 or T4.3, plus the content-policy ids of T4.4 that core can record). It covers the account kill switch (OpenAI, Anthropic and the H6 ancestor halt), flow-execution ceilings and the failure breaker, the context-window preflight and truncation detection, tool-result dedupe, budgets (account, an agent owner's user budget, allowlists, the unpriced warning, the hosted trial cap) and content policy (allow, deny, require-approval, response deny, the buffered-stream deny, redaction, notify, fail-closed, and the same deny from `sensitive_data`).
    - One bug was fixed in the slice's first commit. When a response policy that can block refused a *streamed* answer, the client got the 403 frame but the gateway still flushed the 200 usage row it had stashed before the policy decided, which held the full output the policy had just refused. The row is now a 403 with no payload.
    - A follow-up commit makes every response refusal bill the upstream's tokens. Non-stream chat, Responses and Anthropic refusals had always recorded zero tokens, so a refused answer cost nothing and never counted toward spend, budgets or execution ceilings, although the upstream call was made and paid for. The 403 row now carries the upstream usage and cost, and still no answer.
    - The harness gained seed keys for halts, budget policies, prior usage, subscriptions, hosted mode, a public endpoint and account metadata, three observations (`flow_execution`, `governance_meta`, `policy_effects`), and a per-case reset of the process-wide governance caches (see [Seeding](corpus.md#seeding)).
  - Recorded in slice 6 and worth knowing for the port:
    - **Which refusals write a usage row.** The kill switch, preflight denials (allowlists, the hosted trial cap), the context preflight and every content-policy denial do. The budget enforcer's hard-limit denial, the execution ceiling and the failure breaker deliberately do not, so a refused request is not itself a turn.
    - Ceilings read `flow.agent_config.limits` (`max_total_tokens`, `max_turns`, `max_usd`; the matrix's `max_cost` is wrong) and compare only usage already spent: the request that crosses a ceiling is allowed, the next one is refused and the execution is failed. The breaker needs three identical failures (two for a terminal error class).
    - Truncation detection fails the execution while the client still gets its 200, and the gateway's follow-up session summary for that execution is then refused and recorded as a second, 400 row.
    - A managed agent's traffic counts against its owner's user budget, not that of the user who created the key; the fixture seeds the two as different users.
    - A refusal with no period to wait out (an `all_time` budget, an execution ceiling, the hosted caps, trusted-upstream policy denials) sends the fixed `retry-after: 3600`; the corpus pins it exactly, and folds only real countdowns.
    - Core has no flow spend scope: the budget API rejects one and the matrix's `flow_*` budget fields are always empty. `gf.gov.budget.flow` pins the per-flow model allowlist instead.
    - A hard limit on an unpriced model never blocks. The request runs, `X-Preloop-Warning` says so (OpenAI route only, truncated at 256 characters) and an unpriced-model alert row is written. A private or loopback endpoint is local inference and priced at $0, so the Rust gateway must keep that rule (the case declares `public_endpoint`).
    - The ancestor halt works only through the H6 extension; core never reads the account hierarchy. The spend-owner path needs the EE sharing layer and is not reachable in core.
    - `require_approval` with no matching workflow is an immediate 403 deny, the one deterministic path. A configured workflow blocks the request and polls for a decision, which is not recorded.
    - Content-policy denials carry no `error_class` on their usage row. A request-side policy-load failure (503 `content_policy_unavailable`) is recorded as `network`, because its message matches the transport markers; only the stream wrapper records the policy class. Both are recorded as-is and are candidates for cleanup before the port.
    - Audit rows, policy hits and notices are written from background workers with their own sessions (notices then reach email, push and webhooks). The corpus pins what each writer is *handed*, not rows.
  - Slice 7 recorded 2026-12-17: accounting and runtime sessions (21 fixtures, every id that was routed to T4.5 or T4.6). It covers the usage ledger (a priced non-stream row with cache and reasoning tokens, an upstream error, a streamed row written after the body, the budget rollup), cost sources (an account price override, provider-reported cost, subscription zero-dollar billing with the API-equivalent cost, an unpriced model), the retry fingerprint and the internal summary row, a total below its components, rate-limit telemetry on a 200 and a 429, credential health (a rejected key and its clearing), subscription quota windows (a stored login and a Claude seat), and four session-identity branches (a vendor header, a body id, subagent lineage, an idle generation).
    - One bug was fixed in the slice. An idle runtime session's next generation is named `<principal id>:idle-<epoch>`, and the epoch was taken with `.timestamp()` on a naive UTC datetime, which Python reads in the host's zone: on any host that is not UTC the id was off by the zone offset. The model listing's `created` field had the same fault. Both now read naive times as UTC.
    - A second bug was fixed in the slice. On a chat or Responses stream, LiteLLM writes its own catalog estimate into the streamed `usage.cost`, and the gateway read any `usage.cost` as a provider-reported charge (the path meant for OpenRouter). A plain OpenAI stream with no configured price was therefore recorded as `cost_source: provider` at LiteLLM's estimate, while the same request unstreamed is priced from the catalog. The gateway now takes the upstream's own figure from LiteLLM's `upstream_usage_cost` and drops LiteLLM's. A model LiteLLM cannot price was never affected: it stays unpriced. The same fix changes the wire in one place: the Responses transcode used to relay LiteLLM's estimate to the client as `usage.cost` in `response.completed`, a field OpenAI does not send. It no longer does; a cost the upstream itself reports (OpenRouter) is still relayed.
    - The harness gained `prelude_requests` (a case can send requests before the recorded one; a retry needs two), the seed keys `price_override`, `credential_rejected` and `principal_sessions`, and six observations (`accounting_meta`, `budget_spend`, `quota_readings`, `credential_effects`, `unpriced_alert`, `session_events`; see [Seeding](corpus.md#seeding)).
  - Recorded in slice 7 and worth knowing for the port:
    - **Cost sources.** An account override wins over the model's own price (`cost_source: override`, `pricing_override_id` in meta). With no configured price, the cost the provider reports is authoritative (`provider`). A subscription (OAuth) row bills `estimated_cost` 0, keeps the real figure as `meta_data.api_equivalent_cost`, and says `billing_path: subscription` instead of `your_key`. An unpriced row stores `estimated_cost` null, not 0. The catalog tier is deliberately not pinned: the corpus prices models itself, so a catalog refresh cannot move it.
    - **Unpriced alert.** A row with tokens and no price schedules a live price lookup, then alerts every admin once per cooldown (an `unpriced_model_alert` audit row is the dedupe record). If no lookup is scheduled the alert is sent in the request's own bookkeeping.
    - **The budget rollup.** The spend is written with the usage row, in one commit, and only when the cost is above zero. A request is rolled into every period (hourly through yearly and `all_time`) for each subject, twice: once for the model alias bucket and once for the whole-subject one.
    - **Retries and summaries.** The second identical request in a session has the same `request_fingerprint`, `gateway_attempt: 2`, `is_retry`, and `retry_of_api_usage_id` pointing at the first row. The gateway's own session summary is a separate priced row (`endpoint: session-summary`, `purpose: session_summary`) with its own fingerprint; it is budgeted like any row.
    - **A total below its components** is stored as the sum, the provider's own figure is kept in `usage_details`, and the row carries `usage_warnings: [total_tokens_below_components]`. The client still sees the upstream's figure. A chat stream cannot reach this: LiteLLM rebuilds the streamed usage before the gateway sees it, so an upstream that reports a total of 5 for 11 + 9 tokens arrives as 20 (with `text_tokens` added), and nothing is flagged.
    - **Rate limits.** The headers are kept on the row's `rate_limit` meta, with durations parsed to milliseconds. A 429 adds a `subtype` and its `subtype_source`. The gateway retries a 429 from an OpenAI-compatible upstream twice before it gives up (three upstream calls, `upstream_retries: 2`) even when `retry-after` is set; the row's `error_class` is `upstream_rate_limited`.
    - **Credential health.** An upstream 401 on a stored key marks the secret rejected, writes an `ai_model.credential_rejected` audit row and hands the owner notice off, once. The next success on that key clears the mark and sends nothing. Only 401 and 402 count; 403 does not.
    - **Quota windows** are stored off the request, on an engine of their own, and only for an OAuth credential. The reading names the provider, each window (`used_percent` is the utilization times 100, the reset becomes a timestamp) and either the stored secret and its version or, for a seat, the organization and account.
    - **Session keys.** A vendor header, a body id and a Claude Code header all key the session `<principal id>:<client id>`, and the row's `runtime_principal_id` holds that whole key, not the principal's own id. A subagent's first turn creates its parent's row too. An idle signal-less principal's session is closed at its last activity, the next one is `<principal id>:idle-<epoch of that time>`, and a `session.ended` event with reason `idle` is emitted. The epoch is that instant in UTC (fixed in this slice); the Rust gateway must compute it from UTC too, never the host zone.
  - Slice 8 recorded 2026-12-17: errors, the HTTP surface and the stream lifecycle (17 fixtures, every id that was routed to T2.3, T2.4 or T2.5 except the SIGTERM drain, which moved to T2.2). It covers an upstream 5xx and its admin alert, the alert quiet window, a policy refusal, a translation error, retry exhaustion, first-chunk prefetch, the error header contract on the OpenAI, Anthropic and Gemini routes, pool timeout, a CORS preflight, end of stream on three protocols, a client abort, a hang-up after the headers, and the response-policy wrapper. `gf.stream.eos.*` was enumerated into three ids (352 → 354 reserved).
    - Two bugs were fixed in the slice. **Translation errors were unrecognisable in production.** A `TypeError` from LiteLLM's parameter mapping (the Ollama incident `is_gateway_translation_error` was written for) is re-raised by `litellm.completion` as `litellm.APIConnectionError`, and the detector rejected anything from LiteLLM, so the crash was recorded as a 503 `network`, retried twice and blamed on the provider in an admin alert. The detector now looks through that wrapper to the exception it carries, and the retry predicate never retries a translation error. The existing unit test called the mapping directly and so never met the wrapper; the new ones go through a real `litellm.completion`.
    - **A terminal error could still tell clients to retry.** The Anthropic route relays the upstream's `x-should-retry`, so an exhausted quota went out with `X-Preloop-Retry-Terminal: true` and `x-should-retry: true`, and SDKs that honour the hint kept retrying. Only policy refusals overrode it. Every terminal error now answers `x-should-retry: false`, on all three protocols. That changed seven existing fixtures, each by that one header (403 denials, execution-marker rejections, the context preflight, the failure breaker, a 401 upstream and a rejected credential).
    - The harness gained `disconnect_after_frames` (a streaming client hangs up after N frames, or right after the headers), the seed key `fault` (`db_pool_timeout`, `translation_error`, `response_policy_timeout`), the `gateway_alerts` observation, and the `access-control-*` response headers. Replay now also compares `seed` and `client_request`, which a non-Python replayer drives from. The gateway 5xx alert quiet windows are reset between cases.
  - Recorded in slice 8 and worth knowing for the port:
    - **Retries.** A 500 and a 502 are both retried (three upstream calls, `upstream_retries: 2`) and answered as 502 `upstream_error`. A stream whose first attempt drops before the first record is retried before the client sees a byte: one clean 200 stream, `upstream_retries: 1`.
    - **Alerts.** Only the final failure alerts. The throttle key for a public upstream is the outage key (provider, upstream status, error class, endpoint, account and model), not the per-incident key; the fixtures record its inputs, because gateways that share the throttle over NATS have to derive the same key. A second failure inside the quiet window enqueues nothing.
    - **Error headers.** A terminal error carries `X-Preloop-Error-Class`, `X-Preloop-Retry-Terminal: true` and `x-should-retry: false`; a provider `retry-after` is relayed as `Retry-After`. The Gemini route answers an upstream 429 in the Google envelope (`RESOURCE_EXHAUSTED`), unlike the upstream 400 in `gf.gemini.generate.errors`, which keeps the OpenAI envelope.
    - **Pool timeout** is a 503 `{detail}` with `Retry-After: 1` from the app's handler, not a gateway envelope.
    - **CORS** allows only the local console origins by default; `ALLOWED_ORIGINS` is never read (`DEV_MODE` and `ALLOW_ALL_ORIGINS` are the real knobs). T2.2 should carry those.
    - **End of stream.** A client that hangs up right after the terminal frame (`[DONE]`, `response.completed`, `message_stop`) still gets a 200 row with full usage. One that hangs up after the first frame gets a 499 `client_cancelled` row, and so does one that hangs up right after the headers: by then the prefetched first frame is already sent. `stream_abandoned` needs a body that is never iterated, which an HTTP client cannot cause in process; the unit tests keep it.
    - **The response-policy wrapper.** If the response-side rules cannot load as the stream opens, the client gets HTTP 200, the protocol's error event and `[DONE]`, no model output, and a 503 `content_policy_unavailable` row. A failure on the request side is a plain 503 before the stream starts (`gf.gov.policy.unavailable`).
  - Slice 9 recorded 2026-12-17: what a request leaves behind (21 fixtures, every id that was routed to T4.7 or T4.8 except `gf.side.summary.oss_core`, which moved to T4.9 with the title-scheduler rows it is reserved beside). It covers the gateway audit row on success, a governance refusal and an upstream failure; session activity; the execution log row and tool evidence; credential redaction across activity and search; the request-started, completion, budget-health and execution realtime events; the queued search document, the session chunks, and both with content capture off; session summary generation, empty output, a budget refusal and a failed refresh; and OTLP spans for a call and for model listing, and an export failure.
    - Two bugs were fixed in the slice, both in the search text the gateway builds for the gateway search document and the session search corpus. **A credential pasted into a prompt was indexed in clear.** The sanitiser masked values only by key name (`api_key`, `authorization`, `token`), and the session corpus skipped its free-text redaction for gateway text on the assumption that the sanitiser had done it. The activity payload masked the same token. Every flattened value now goes through the same free-text redaction the other session-search sources use (labelled pairs, provider key shapes, PEM blocks); `redact_free_text` moved to `gateway_usage_search` so both writers share it. **Token counts were masked as secrets.** Any key containing `token` was redacted, so `prompt_tokens`, `completion_tokens`, `total_tokens` and `max_tokens` read `[redacted]` in every document, and every gateway chunk was marked `redaction_state: redacted` with nothing secret in it. `*_tokens` keys are counts again, as the activity sanitiser already held.
    - The harness gained eight observations (`gateway_audit`, `session_activity`, `execution_logs`, `realtime_events`, `index_documents`, `search_chunks`, `session_summary`, `otlp_spans`), the seed key `prompt_secrets`, a last-good `summary` on the seeded runtime session, and the fault `otlp_export_failure`. The audit service is re-enabled and OTLP shut down between cases.
  - Recorded in slice 9 and worth knowing for the port:
    - **Order inside recording.** After the usage row: the audit row, the OTLP span, then (not for internal calls such as the summary) activity and tool evidence with their realtime events, the search document, the session chunks, the session touch, and the summary. Everything but the request-started event finishes before a non-streamed response returns, or inside the stream's close for a streamed one.
    - **The summary is an inline, blocking second upstream call** on a session's first and every tenth successful call, through the account's default server-side model. It gets its own audit row and OTLP span, but no activity, events or indexing. Its failures (`empty_output`, `budget_denied`, `provider_error:<class>`) never touch the client's response, and a failed refresh keeps the last good summary. A flow execution's calls have a runtime session too, so they summarise as well.
    - **Two outcome vocabularies.** Audit says `success`, `failed` and `budget_denied` (any governance refusal, a model-allowlist 403 included); activity and search say `success` and `error`. The account-limit enforcer's 429 writes no usage row, so no audit row either.
    - **Events.** Every recorded call publishes `budget_health_updated`, whether or not a budget applies, and the snapshot's account and flow limit fields are always null in core. A summary call publishes a second `audit` event. Execution calls also publish on `flow-updates.<execution>` with `persisted: true`.
    - **Capture off still indexes.** With `MODEL_GATEWAY_CAPTURE_CONTENT=false` the search document is still queued, carrying headers and metadata only, the session chunks are `metadata_only`, and the activity payload's content keys read `***REDACTED***`.
  - Slice 10 recorded 2026-12-18: the plugin extension boundary (32 fixtures: every T4.9 id, `gf.side.summary.oss_core`, and T4.4's four hosted-metering ids). Each case installs a stub plugin built from the fixture's `seed.plugin` block and records every call the gateway makes into it (`plugin_calls`). It covers hosted metering (`prepare`/`invoke` per LiteLLM attempt, `prepare_native` with `observe`/`finish` on a stream, the passthrough guard, `selectable`), the entitlement decision (enforce, waive, raise), the account hooks H4 to H7, the session title scheduler and the analysis-model authorizer, a plugin that registers nothing (asserted equal to `gf.openai.chat.nonstream.text`), and, on a gateway-role app, the `get_budget_enforcer` override, a request-guard middleware and the plugin lifecycle including a failed startup.
    - One bug was fixed. **A metering plugin's refusal reached Anthropic clients in the OpenAI error envelope.** Core hands the plugin only the model (`guard_unmetered`) or the LiteLLM kwargs (`prepare`), so the plugin cannot know which route it is answering, and `hosted_tariff_unconfigured_error` builds the OpenAI shape by default. Core now renders the refusal in the route's dialect (`hosted_spend_guard.in_gateway_dialect`), keeping code, class, retry hints and the terminal flag. `gf.gov.hosted.reserve_litellm` records it on the Anthropic route.
    - One gap is noted, not fixed: when a gateway-role plugin fails to start, the lifespan raises before its `try/finally`, so the NATS connection, the DB pool monitor and (with the outbox on) the audit relay are never stopped. The process exits on a failed lifespan, so nothing serves; a Rust gateway should still unwind them.
    - The harness gained `seed.plugin` (`gateway_golden/plugins.py`), the observations `plugin_calls` and `session_titles`, an `opening_prompt` on the seeded runtime session, the `<model:primary>` and `<runtime_session:pinned>` path and body placeholders, and a `startup_error` in place of a response when the gateway refuses to start. The governance reset now clears every account hook and the analysis authorizer, and `seed.hosted` installs an empty plugin manager rather than patching the lookup, so the two compose.
  - Recorded in slice 10 and worth knowing for the port:
    - **Core meters every call and decides nothing about "hosted".** `prepare` runs on every LiteLLM attempt (twice for a 502-then-200), with the kwargs keys `api_base`, `api_key`, `drop_params`, `extra_headers`, `max_tokens`, `messages`, `model`, `timeout`, whether or not the deployment is hosted. A native Responses stream gets `prepare_native(body, url)`, `observe(stream)` on `response.created`, `observe(terminal)` on the terminal event and `finish`; it never calls `invoke`. A tariff refusal is a terminal 503 with a usage row of class `hosted_tariff_unconfigured`; a 402 is passed through and not retried.
    - **The passthrough guard runs once, before the retry loop.** A 529 and a retry produce one `guard_unmetered` call and two upstream requests.
    - **`selectable` is API-only.** The gateway's model list neither asks it nor hides the model.
    - **Entitlements.** The service is asked with the account id only when a hosted cap could apply; an exception falls back to `BILLING_ENFORCE_ENTITLEMENTS`.
    - **H4 denial reads as "not configured".** A denied model is a 400 `model_not_authorized` naming no available models, with no usage row. **H5**: an extra policy is enforced as the account's own (the message rounds a $0.001 limit to `$0.00`), with no usage row; an overriding enforcer's legacy 403 "budget exceeded" becomes the core 429. **H6**: an ancestor's halt is the account's own `preloop_account_halted` 403 with a `kill_switch` row. **H7**: the resolver decides whose subscription applies, so a trialing account billed to one with none hits the free cap ($1) instead of the trial's ($2).
    - **Titles need a harness prompt.** Gateway traffic carries no opening prompt; only a transcript `user` message makes a session eligible. With a scheduler, listing reserves it (`title_request_count` 0) and hands the plugin the session id; without one, nothing is reserved and the summary stands.
    - **Lifecycle.** Plugins start in registration order before the first request and stop in reverse after the last. A startup failure stops every plugin it started, the failing one included, in reverse; later plugins never start, and no request is served. A middleware deny answers before authentication and writes nothing.
  - Slice 11 recorded 2026-12-18: the ChatGPT Codex backend (20 fixtures: every T3.8 and T3.9 id, and `gf.flag.account.codex_ws` from T2.2's flag matrix). Every case is a managed Codex agent bound to a ChatGPT subscription model (`seed.credential: codex_oauth`), with the backend's fixed URLs on the loopback (`seed.codex_hosts`). It covers the HTTP transport, the chat and Responses bridge in both streaming modes, tool translation, the routing headers and turn state, the upstream WebSocket (incremental turn, full resend after `previous_response_not_found`, HTTP fallback after a refused upgrade), the three switches that choose the transport, the Codex model catalog and its binding recheck, and family autoregistration.
    - One bug was fixed. **The ChatGPT subscription token reached the log on the WebSocket path.** The `websockets` library logs every handshake header and every frame at DEBUG on `websockets.client`, so any deployment running at DEBUG wrote the subscription's bearer token, `chatgpt-account-id` and prompt text to its logs. The socket now logs through `preloop.services.codex_upstream_ws.protocol`, whose filter drops every line below INFO whatever the logging config says. The corpus's leak check caught it on the first WebSocket recording; `test_default_connect_never_logs_the_bearer_or_frames` pins it.
    - One behaviour-neutral change: the Codex HTTP URL, an inline literal, is now the module constant `openai_gateway.CODEX_RESPONSES_URL`, like the Anthropic passthrough base, so the harness can point it at the loopback.
    - The harness gained a loopback WebSocket upstream (`GoldenWsUpstream`, scripted per case through `FixtureCase.ws_script`, captured as `upstream_exchange.websocket`), the `codex_oauth` credential, `codex_hosts`, the `codex_binding_revoked` fault and the Codex request headers in the upstream allowlist. The warm-socket registry is cleared on either side of every case.
  - Recorded in slice 11 and worth knowing for the port:
    - **Codex always aggregates, then answers.** The backend is called with `stream: true` and `store: false` whatever the client asked, and the gateway reads the whole event stream before it answers. A streaming client gets a stream synthesized from the aggregate: chat chunks with one content delta, a usage chunk and `[DONE]`; or a Responses sequence with one `output_text.delta` per message and whole function calls.
    - **Parameters are dropped, not translated.** Only `_CODEX_SUPPORTED_PARAMS` survive (`max_output_tokens`, `temperature`, `max_tokens` go); `reasoning_effort` becomes `reasoning.effort`. A chat request's system message becomes `instructions` and its messages become `input` items; chat tools and `tool_choice` are flattened to the Responses shape, and a `function_call` comes back as a `tool_call` with `finish_reason: tool_calls`. Responses tools, custom (freeform) ones included, reach the backend unchanged.
    - **Routing headers.** `session-id`, `thread-id`, `x-client-request-id`, `x-codex-turn-state`, `x-codex-window-id`, `x-codex-turn-metadata`, `x-codex-parent-thread-id` and `x-openai-subagent` are relayed when printable and bounded; nothing else is. Without a client `session-id`, the body's `prompt_cache_key` becomes one (and the runtime session is named from it). The backend's `x-codex-turn-state` is returned to the client.
    - **The WebSocket.** The upgrade carries the bearer, `chatgpt-account-id`, `OpenAI-Beta: responses_websockets=2026-02-06`, `originator` and the routing headers; each call is one `response.create` frame. When a session's new input is exactly the last input plus the last output (compared without ids, status or empty fields) and nothing else changed, the frame carries `previous_response_id` and only the new items. An error on that frame drops the socket and resends in full on a new one, once. A refused upgrade (any status) sends that request over HTTP and keeps the session on HTTP for `CODEX_UPSTREAM_WEBSOCKET_HTTP_ONLY_SECONDS`, with no further upgrade attempt.
    - **Switches.** The model's `meta_data.codex_upstream_websocket` (openai-codex models only) beats the account's, which beats `CODEX_UPSTREAM_WEBSOCKET`. Every Codex usage row records `transport`, `ws_override_source` and, on the WebSocket, `ws_mode`.
    - **Catalog.** `GET /models?client_version=X.Y.Z` from a bound managed agent fetches the backend's catalog as `codex_cli_rs`, keeps the bound slug and unregistered Codex-family slugs autoregistration could serve, drops other slugs, and returns them as `models` beside the gateway's own `data`. The bindings are read again after the fetch; if the subscription is gone, the answer is 403 `codex_catalog_binding_changed`.
    - **Autoregistration makes no verification call.** An unknown Codex-family id from a bound agent creates an `openai-codex` sibling (`openai/<id>`, same secret, binding `gateway.autoregister.<id>`) and is served at once. A key without an agent, or the setting off, gets a 404 and nothing is created.
  - Slice 12 recorded 2026-12-18: operator notes, tool stripping and runner-bound models (15 fixtures: every remaining T4.4 and T3.10 id, plus `gf.provider.runner.gemini_translate`, added to matrix row `P12`, 354 → 355 reserved). It covers note delivery on chat, native Responses and Anthropic messages (after a trailing `tool_result`), no pending note, a note store that cannot be read, governance tool stripping with the `tool_choice` rewrite, tool attribution before and after stripping, and a runner-bound model streaming chat, answering a translated Responses request and a Gemini request, refusing Anthropic messages, failing with its runner deleted, and resolving through its derived `openai/<identifier>` alias.
    - No gateway code changed. Matrix row `P12` was wrong: it listed Gemini as refused for runner models, and Gemini is served through the chat translation. The row was corrected rather than the gateway, since the runner only ever receives an OpenAI chat body.
    - The harness gained a fake NATS hop to runner-bound models (`GoldenRunner`, scripted per case through `FixtureCase.runner_script`, captured as `upstream_exchange.runner`), `seed.runner`, `seed.notes`, `key.tool_enabled_overrides`, the `note_store_failure` fault and the `operator_notes` and `runner_timings` observations.
  - Recorded in slice 12 and worth knowing for the port:
    - **Notes ride the request once, before anything is sent.** Pending notes for the key's agent (or its session) are claimed after request policy, rendered as one `<operator-notes>` block and appended in the protocol's own shape: a trailing user message (chat), a user item with one `input_text` part (Responses, a string `input` becoming a list), or a text block on the trailing user turn (Anthropic, which refuses two user turns in a row). The claim binds the note to the session and writes the `agent.note_delivered` audit row, the `agent_control_message` timeline row and the `operator_note` search chunk in the request's transaction, and a second `runtime_session_updated` event goes out.
    - **Delivery fails open.** A store that cannot be read is rolled back and logged at WARNING; the request goes upstream unchanged and the note stays pending, unbound, for the next turn.
    - **Stripping needs a boolean override.** Only a `tool_enabled_overrides` entry that is `false` for a scope of the calling key strips a tool. A `tool_choice` naming a stripped tool becomes `auto`; `context_optimization.stripped_tools` names what went. `tools_meta` is taken before stripping, so it lists every tool the client sent, each with `schema_tokens_estimate` and `stripped`.
    - **Runner frames.** The gateway sends `start` (request id, model id, the local `base_url`, the OpenAI chat body with `stream_options.include_usage` on a stream, and the idle, silent and remaining total deadlines), pulls with `next` (`batch: true`) until a frame says `done` or carries `[DONE]`, and publishes `cancel` when it closes, even after a complete answer. No HTTP request is made to the model's endpoint. Responses and Gemini requests are translated to chat; Anthropic messages are refused 400 in the Anthropic envelope before any frame.
    - **A deleted runner is 503 `runner_offline`** ("Runner is offline or was deleted"), before any frame, with `error_class: upstream_overloaded` on the usage row. The row's `runner_timings` records each hop measured (`gateway_dispatch_ms`, `nats_connected_ms`, `first_reply_ms`, `transport_total_ms`, `round_trips`, `frames`).
  - Slice 13 recorded 2026-12-18: the feature-flag matrix and the probe routes (21 fixtures: every `gf.flag.*` id left in T2.2, the four probe ids `gf.deploy.ping`, `gf.deploy.health.gateway`, `gf.deploy.health.plugins` and `gf.deploy.version`, and the two `F2` ids written out in full, 355 → 357 reserved). Each flag case records the contrast the switch makes rather than its obvious setting: the default alias in the inventory, a `gateway.url` with no data-plane effect, the flat and unknown `responses_api` spellings and a nested `transcode` overriding a flat `native`, the free hosted-model cap a `hosted` flag brings, a meter refusing an incomplete `hosted_metering` tariff, the Bedrock region taken from the imported secret, `managed_by` outranking inventory order, allowlists intersecting across scopes, `context_optimization` resolving per field, tool overrides settled by the most specific scope that decides, a trusted secret ignored on a key without the trusted scope, a key's runtime principal and pinned session, a per-subject budget with headroom, a malformed policy rule skipped, and `sensitive_data` alone compiling into a redaction.
    - No gateway code changed. The coverage gate only counts complete ids, so matrix row `F2`'s shorthand (`gf.flag.model.responses_api.native`, `.transcode`, `.auto`) had left two ids unreserved; the row now writes them out.
    - The harness gained `seed.governance` (subject governance at any scope), `seed.role` (a gateway-role app with no plugin), `seed.probe` (the fleet status bucket, the CLI release catalog and the version route's deploy environment), `trusted_upstream.scope`, the `tariff_from_meta` meter mode, the `client_version_log` observation, and masks for a SigV4 signature's date and signature, the server version and the readiness probe's pool counters.
  - Recorded in slice 13 and worth knowing for the port:
    - **Governance scopes.** The chain is gateway subject, API key, flow, managed agent, most specific first. An allowlist must admit the model at every scope that sets one; a tool override and each `context_optimization` field are settled by the first scope that sets them, so one scope can turn dedupe off while another's result cap still applies. Account defaults hold only approval settings.
    - **Model metadata.** `gateway.responses_api` wins over the flat `responses_api`; an unknown value is `auto`. `gateway.url` is for agents only. `meta_data.hosted` alone puts an account model under the core trial and free hosted caps on a hosted instance. A Bedrock model with no `provider_runtime.region` signs for the imported secret's region. `managed_by` ranks a row below a user-created one, above inventory order.
    - **Key flags.** The `model_gateway:trusted_upstream` scope, not a stored secret, makes a key trusted: without it the secret and identity headers are ignored, no gateway subject is created, and the secret is not forwarded upstream. A per-subject budget is a transient policy over the gateway subject's own spend buckets, which every priced call of that subject fills, the session summary included.
    - **Probes.** `/api/v1/ping` needs nothing. `/api/v1/health` reports the database through its own engine, the pool, the usage queue and the price map, and on the gateway role `mcp_server: not_applicable`. `/api/v1/health/plugins` answers 401 without the operator bearer and reads the fleet status bucket with it. `/api/v1/version` writes one `client_version_logs` row per check-in (attributed when the bearer authenticates), answers the newest stable CLI release within the client bounds, and builds its download link and native-app contracts from the environment at request time.
  - Recorded 2026-12-18 with T2.2's Python half: the last 28 ids (26 config and deployment contracts and the SIGTERM drain pair) in the [config corpus](config-corpus.md).
  - Known fidelity limits recorded in [the corpus doc](corpus.md): `TestClient` only exercises the pre-2.4 `GatewayStreamingResponse` branch, a client disconnect is a task cancellation rather than `http.disconnect`, six faults are injected, plugins are data-built stubs (most on the all-role test app, seven on a gateway-role app), the Codex WebSocket is a plain `ws://` fake, the runner hop is faked at the gateway's NATS client, the probes answer in process with the fleet status bucket and the release lookup faked, side effects that leave the request (events, the search queue, OTLP) are captured at the hand-off, EOS-gap ordering must be asserted lab-side, and the loopback upstream is priced as local inference, so cost-source contracts stay with T4.6.
  - Exit: ✅ deterministic fixture corpus usable by Rust and Python contract tests; covers 100% of T0.2 rows and `pending.toml` is empty.
- [ ] **T0.4 Decide boundary for control plane & accounting** (S)
  - Choose gRPC vs HTTP/JSON RPC; choose synchronous preflight set vs async-only checks; define fail-open/closed semantics; choose usage write path (Rust direct Postgres vs event → Python).
  - Confirm the choice preserves the drop-in contract and `preloop.models.crud` DB-access rule (or document an approved exception).
  - Record drafted 2026-12-15: [ADR 0002: control-plane and accounting boundary](../decisions/0002-gateway-rust-boundary.md), status **Proposed**. Each of the four points carries a recommendation and the evidence for it; the appendix cites the tree at `c0c1226e6`.
  - Recommendations: HTTP/JSON transport on the API service; at most two blocking control-plane round trips per request (batched preflight + credentials) with authentication *not* cached; fail-open/closed recorded as a per-check inventory rather than a new policy; usage written by a Python consumer from a durable event, with the row id minted by the gateway as both idempotency key and `X-Preloop-Usage-Id`.
  - Exit: ADR **Accepted** (founder sign-off). T1.1–T1.5 encode its decisions and are blocked until then.
- [x] **T0.5 CI plan for Rust crate** (S)
  - Add Rust unit/integration test job, clippy/fmt/audit, cargo cache, build reproducibility (pinned toolchain), image build changes.
  - Delivered 2026-12-15: [Rust CI lane](rust-ci.md); workspace in `rust/`, job `rust-fast` in `.github/workflows/ci.yml`, guard test `backend/tests/test_rust_ci_workflow.py`.
  - One crate (`gateway-core`), an exact-pinned toolchain, `--locked` everywhere, lint policy in `[workspace.lints]`, `cargo deny` over advisories/bans/licences/sources, and a digest-pinned two-stage container build that CI builds and does not publish. The lane is path-filtered on `rust/**` and gates `fast`.
  - The 31 `gf.deploy.*` fixture ids previously deferred to T0.5 are config, deployment and health contracts, not CI work; they move to **T2.2**, whose exit is the config diff against the Python settings inventory. The [corpus burn-down](corpus.md#coverage-and-the-burn-down) records the new grouping.
  - Deferred with reasons in the doc: picker routing for Rust jobs, release-image wiring (including `scripts/release.py --check-versions`), musl/cross builds, and splitting the lane into a fast/full pair.
  - Exit: ✅ the lane runs green on the workspace, and the guarantees it rests on — exact toolchain, committed lockfile, `-D warnings`, verified cargo-deny download — are asserted by a test rather than by convention.

### Phase 1 — Contracts and control-plane extraction (Python side prep)

- [ ] **T1.1 Define immutable gateway snapshot/RPC schemas** (M)
  - Extract current phase boundaries (`gateway_execution.py` snapshots) into versioned wire contracts: auth context, model snapshot, budget decision, policy decision, credential handle, session id, usage record inputs.
  - Generate shared types (protobuf/JSON schema) with compatibility tests.
- [ ] **T1.2 Build internal control-plane endpoints** (L)
  - Wrap existing Python service functions behind authenticated internal RPC:
    - `POST /internal/gateway/auth-context` (bearer/seat/IdP/trusted-upstream)
    - `POST /internal/gateway/resolve-model` (aliases, flow binding, autoregistration hooks)
    - `POST /internal/gateway/preflight` (allowlists, halt, per-execution ceilings, repeated-failure breaker, budget, context-window)
    - `POST /internal/gateway/request-policy` + response-policy hook (stream-aware wrapper contract)
    - `POST /internal/gateway/credentials` (resolve/refresh, returns short-lived handle/material per current security rules)
    - `POST /internal/gateway/session` (resolve/create/idle/parent)
    - `POST /internal/gateway/plugins/hooks` (startup handshake, operator notes, titles/summaries opt-in)
    - `POST /internal/gateway/model-list` (inventory, unpriced filtering, Codex catalog filter)
  - Reuse gateway service code (avoid duplicated logic). Respect DB ownership rules (short worker sessions).
  - Exit: Python endpoints covered by tests; latency measured; timeout/circuit-breaker behavior defined; responses proven identical to in-process results via fixtures.
- [ ] **T1.3 Usage/event ingestion API + idempotency** (M)
  - Define versioned usage event schema matching `_record_gateway_request_inner` inputs and post-stream semantics.
  - Decide transport (NATS JetStream durable subject vs authenticated HTTP batch); implement Python consumer that writes via existing CRUD with dedupe on `request_id` and preserves budget rollup/summary/index triggers.
  - Handle partial/aborted streams and late usage rollups.
- [ ] **T1.4 Revocation/cache invalidation channel** (M)
  - Publish key/model/session revocation & config changes over NATS; define TTL cache semantics and fail-closed auth.
- [ ] **T1.5 Policy/plugin contract for streaming** (M)
  - Specify how Rust calls Python request/response policy on complete SSE events/frames with bounded buffering; define behavior when control plane is slow/unavailable; define hosted_spend meter hook call points (currently in passthrough streams).
  - Include token-count estimation contract (`services/token_counter`/chars/4 fallback) and context optimization opt-in.
- [ ] **T1.6 Parity harness scaffolding** (M)
  - Python test server + Rust gateway harness sharing golden corpus; diff tool comparing status, headers (allowlist), normalized JSON, SSE event sequence, usage rows, session/event side effects.
  - Harness must enforce G1–G5 as executable checks.
- [ ] **T1.7 Temporary compatibility fallback mechanism** (S)
  - Internal-only per-route/provider forward from Rust to existing Python gateway implementation, disabled by default, with metrics per fallback branch and a single feature flag; every fallback branch recorded in a tracking table with removal task IDs.
  - Exit: fallback can route any unported branch; tests prove transparent wire behavior; G4 gate measures zero hits at release.

### Phase 2 — Rust gateway skeleton (data plane core)

- [x] **T2.1 Workspace and service skeleton** (S)
  - Crates: `gateway-core` (types/config/shared error), `gateway-http` (axum/tower ingress), `gateway-providers` (reqwest/adapters), `gateway-relay` (SSE/streaming), `gateway-accounting` (event emitter), `gateway-control-client`.
  - Add `Dockerfile` target/multi-stage build; binary `preloop-gateway`; versioning (`--version`, build info).
  - T0.5 already landed the workspace, the `gateway-core` crate, the `preloop-gateway` binary with its `--version` contract, `rust/Dockerfile` and the CI lane — see [Rust CI lane](rust-ci.md). T2.1 adds the remaining crates to `members` and moves the binary target out of `gateway-core`; the lane needs no change to cover them.
  - Exit: `/health` + echo route compiling in CI; image builds.
  - Delivered 2026-12-18: the five named crates plus `gateway-bin` (the `preloop-gateway` binary, moved out of `gateway-core`) are workspace members. `gateway-http` serves `/health` and `/echo` on axum 0.8 (graceful shutdown on ctrl-c; T2.2 made it a SIGTERM drain with the HSTS and CORS layer), with `tower` oneshot tests; the provider prefixes are deliberately not mounted yet. `cargo deny` stays green with `multiple-versions = deny`. The other four crates are documented placeholders for T2.4, T2.6, T3.x and T1.3.
- [x] **T2.2 Config/env parity layer** (M)
  - Parse all gateway-relevant env vars/flags with same defaults/validation; startup validation; secret loading; log sanitization.
  - Owns the 31 `gf.deploy.*` contracts reassigned from T0.5 (47 pending ids in total, 28 after slice 13 recorded the flag matrix and the four probe routes) — config, env, role, health, OTLP, drain and deployment surfaces. ADR 0002 notes there is no existing base to diff against: `config.py` is 2,451 lines whose `from_env` reads ~500 explicit `os.getenv` calls, so the inventory is part of this task.
  - Exit: config diff test against Python settings inventory.
  - **Python half delivered 2026-12-18:** [config contract corpus and settings inventory](config-corpus.md).
    - 28 fixtures in `backend/tests/fixtures/gateway_config/`: each variable's real reader evaluated case by case in a clean interpreter (defaults, accepted spellings, invalid values, clamps), the gateway role's routes, middleware and predicates against the API role, allowlisted Helm, nginx and Compose facts, and a SIGTERM drain on a real uvicorn with a stream in flight.
    - `test_settings_inventory.py` fails if any variable a dedicated gateway can read (about 350, from an AST scan of the loaded modules, a runtime trace and pydantic's implicit fields) is neither claimed by a fixture nor excluded with a reason in `not_gateway.toml`, or if a computed read is unacknowledged.
    - Worth knowing for the port: `ALLOWED_ORIGINS` never reaches CORS; pydantic reads about half of `Settings` implicitly, case-insensitively, and an empty bool or int there stops startup; `VERSION` overrides the server version; an invalid integer passed by `from_env` stops startup while the services' own helpers fall back; a missing IdP CA bundle raises rather than falling back.
    - **Rust half, first slice delivered 2026-12-18:** `gateway-core::config` ports 82 of the 94 `settings:` readers (booleans in both the loader's and pydantic's spellings, ints and floats with their error class, fallback or clamp, plain strings), and `rust/crates/gateway-core/tests/config_corpus.rs` replays every recorded case against them. Readers not yet ported are named in `tests/not_ported.json`, which may only shrink; the test also fails if a reader is both ported and listed, or listed and gone from the corpus.
    - **Rust half, second slice delivered 2026-12-18:** all 94 `settings:` readers are ported (the 12 left over: scope enforcement, the Codex WebSocket flag, the price-refresh model list, the embedding batch size, timeout and key, the DB URL default and its warnings, the OTLP block, the plugin-status token, the encryption and secret keys with the production rule, `ALLOWED_ORIGINS`), and so are 43 of the 47 `call:` and `const:` readers (`gateway-core::config::services`): the helpers' own `_env_int`/`_env_float` fallbacks with their recorded warnings, the boolean predicates, the DB pool partition, the CIDR allowlist, the execution-limit defaults, the TLS-verify override, the service role, the import-time constants. The replay now compares warnings too. `tests/not_ported.json` is a map of reader to reason; it holds the four readers that need a database, a file or a test-only gate.
    - Two Python corpus additions came with it (host-bit and IPv6 CIDRs, mixed-case `ENVIRONMENT` and placeholder-key spellings), because a mutation of the port survived the old cases.
    - **Rust half, third slice delivered 2026-12-18:** three of the 7 `probe:` readers are ported (`side_engines` and `vault_settings` in `config::services`; `app_middleware` as `gateway_http::middleware::GatewayMiddleware` with `config::HstsSettings`, replayed in `gateway-http/tests/app_middleware.rs`), the `role` predicates are ported as `config::RoleFacts`, and the `static` section is enforced: every variable it names must be read by a recorded reader or carry a reason in `tests/inert_env.json`. The other four probes are in `not_ported.json` with reasons (LiteLLM process-environment switches and a SQLAlchemy hook). The gateway route table is not ported (T3.x); the replay pins its size (22 routes, 11 gateway-only) so a change forces a decision. HSTS boundary and flag-spelling cases were added to the Python corpus because a mutation survived.
    - **Rust half, fourth slice delivered 2026-12-19:** startup and the drain. `config::validate` reads every ported reader and reports all failures with the Python exception class; `ServerConfig` is `HOST`/`PORT` as `start_server` reads them; `gateway-http::layer` wires HSTS and CORS around the router (HSTS outermost, so a preflight still gets it); `gateway-http::serve::serve_until` stops accepting on SIGTERM, lets open streams finish, and optionally cuts the drain at `GATEWAY_DRAIN_CAP_SECONDS`; `gateway-bin` validates before it binds and exits 143 (SIGTERM) or 130 (ctrl-c). The `drain` section is replayed in `gateway-http/tests/drain.rs` (listener refuses new connections, process stays up while a stream is open, stream completes, then exit) and the binary's exit status in `gateway-bin/tests/startup.rs`. The `manifests` section stays a Python-side gate; Rust cross-checks it: every variable the chart and Compose set must be read by a reader, in `inert_env.json` or in `manifest_only.json`, the container port must be the default bind port, and the grace period must exceed `RUNNER_MODEL_TOTAL_SECONDS`.
    - **Process slice delivered 2026-12-19:** the [process corpus](process-corpus.md) records the Python server's arguments, binding, signals, exit status and log output, and `gateway-bin/tests/process_corpus.rs` replays it against the binary, which now parses Python's arguments, binds as asyncio does, logs uvicorn's JSON records and ends by the signal as uvicorn does. Rulings and remaining gaps are in the [parity audit](parity-audit.md#status).
    - **HTTP surface slice delivered 2026-12-20:** the [wire corpus](wire-corpus.md) records raw requests and replies from the real server (uvicorn and httptools, Starlette routing, CORS, HSTS, proxy headers, keep-alive, invalid requests), and `gateway-bin/tests/wire_corpus.rs` replays it against the binary, which now serves through a uvicorn-shaped layer over hyper. The CI-auth step and the database routes wait for T1.x; LiteLLM's access-log redaction is the next slice; the cases only a hand-written HTTP/1 parser would match are listed in the [parity audit](parity-audit.md#status).
    - Gaps accepted at the tick: CIDR entries in netmask form (`10.0.0.0/255.0.0.0`) are treated as invalid; an error loses the warnings Python logged before raising.; Python's underscore-in-number parsing (`1_000`) is not reproduced; the exit status is `128+signal` rather than a re-raised signal (`unsafe` is forbidden); there is no drain cap by default, like uvicorn.
- [ ] **T2.3 HTTP ingress + limits + errors** (M)
  - Body size limits, decompression, timeouts, request IDs, CORS, header sanitation (`_sanitize_header_value` parity), ASGI-equivalent status codes, OpenAI/Anthropic/Gemini error body shapes.
  - Python half delivered 2026-12-18: [gateway HTTP corpus](http-corpus.md), 8 groups under `backend/tests/fixtures/gateway_http/` (about 730 cases) recorded from the real error builders, budget denials, header sanitizer, secret scrubber and CORS middleware.
  - Rust half delivered 2026-12-18: `gateway-core::errors` ports detail extraction, the origin label, the alert summary, the three provider envelopes with their headers and the budget denials; `gateway-core::scrub` ports the secret scrubber; `gateway-http` ports `sanitize_header_value` and the CORS decision. Both crates replay every group in `tests/http_corpus.rs`. Body limits and decompression are not ported: the Python gateway sets none of its own, so adding one is a decision, not a port. Request ids are `uuid4().hex` and wait for the routes (T3.x). T2.3 stays unticked until the routes are wired.
  - Golden replay harness delivered 2026-12-19: [Replaying in Rust](corpus.md#replaying-in-rust). `GET /api/v1/ping` is the first recorded route; the router answers `gf.deploy.ping` and `gf.http.cors` and the other 327 fixtures are classified by blocker.
- [ ] **T2.4 Streaming relay core** (L)
  - SSE parser/encoder with bounded buffers, backpressure, cancellation/client disconnect, terminal-frame-before-bookkeeping ordering, drop-drain semantics, keepalive handling, metrics (TTFB/TTLB/EOS gap).
  - Exit: parity against Python streaming accuracy tests/fixtures; load test memory bound per stream.
  - Parser slice delivered 2026-12-18: `gateway-relay::sse` (incremental `SseParser`, `SseFrame::encode`, a per-record byte bound) with the semantics of the corpus's own reference parser. `tests/sse_corpus.rs` re-encodes every recorded stream (41 fixtures, 213 frames), cuts it at every byte offset and one byte at a time, and requires identical frames.
  - Relay slice delivered 2026-12-18: `gateway-relay::relay` forwards bytes verbatim through a bounded channel, shows frames to an `Observer`, closes the client channel before `on_complete`, reports a disconnect once, hands the channel back on an upstream error, and measures ttfb, ttlb and the eos gap. See [relay semantics](relay.md). Wiring it to routes waits for T3.x; real-uvicorn EOS timing stays with the capacity lab.
  - Load slice delivered 2026-12-19: [Load and soak](relay.md#load-and-soak). Memory per stream is shown bounded at (channel depth + 2) chunks under long, slow, stopped, leaving and oversize clients and 1,000 mixed streams; a client leaving during an upstream stall is acted on when the outstanding pull returns, which is what `GatewayStreamingResponse` does. Unticked: the exit also wants parity against the Python streaming accuracy fixtures. There is deliberately no idle timeout: Python has none.
- [ ] **T2.5 Retry/timeout/error taxonomy** (M)
  - Port retry ownership rules, nested-retry disable semantics (no double retry), status/error classification (`upstream_protocol`, `hosted_tariff_unconfigured`, `gateway_translation_error`, etc.), Retry-After, 'stream already emitted ⇒ no replay'.
  - Python half delivered 2026-12-18: [upstream error corpus](error-corpus.md), 7 groups under `backend/tests/fixtures/gateway_errors/` (about 600 exception and recorded-row cases, the retry delay's bounds and the attempt budget) recorded from the real classifier.
  - Rust half delivered 2026-12-18: `gateway-core::errors` ports the taxonomy, `classify_upstream_error`, the three retry predicates, the translation rule, recorded-row classification and `RetryPolicy` (budget, backoff with injected jitter, Retry-After cap, no replay after output). `rust/crates/gateway-core/tests/error_corpus.rs` replays every case of all seven groups; a marker, the cause-before-context rule and the Retry-After cap were each mutated to confirm the diff fails. The retry *loops* belong to the provider adapters (T3.x); `RetryPolicy::allows_another` is the hook they will call.
- [ ] **T2.6 Control-plane client** (M)
  - Typed client with deadlines, connection pooling, retries only where safe, circuit breaker, tracing propagation; fail-closed/fail-open policy per call.

### Phase 3 — Provider adapters (incremental, route by route)

Order chosen by traffic share and adapter simplicity. Each task includes golden-corpus parity tests; any branch not yet ported must be routed through T1.7 fallback (never rejected or altered).

- [ ] **T3.1 Anthropic subscription-OAuth passthrough** (M)
  - Verbatim `/v1/messages` forward with beta header merge, system block/cache_control preservation, bounded headers, usage side-parser, tool stripping/governance hooks still applied, errors.
- [ ] **T3.2 OpenAI native Responses passthrough (API-key / openai-shaped)** (M)
  - Forward `/responses` verbatim (stream + non-stream), side-parser for response id/usage/text, 404/405/501 capability memory TTL 15m, `meta_data.gateway.responses_api` auto/native/transcode, OpenCode identity header allowlist.
- [ ] **T3.3 OpenAI Chat Completions via provider adapter** (L)
  - Replace LiteLLM call path for major providers (openai, anthropic API-key, openrouter, deepseek, bedrock/azure ambient if in scope) — request translation, supported-param filtering, max_tokens aliases, reasoning_effort, JSON mode/schema translation, response normalization, SSE chunk normalization, usage extraction.
  - Start with OpenAI-compatible direct providers (`openai`, `openai-compatible` custom endpoints) to limit scope; unported providers go through compatibility fallback until their adapter parity passes.
- [ ] **T3.4 OpenAI Responses transcode fallback** (L)
  - Responses→chat translation parity when upstream lacks `/responses`; instructions/reasoning/include/store/prompt_cache_key preservation; Codex tool restoration; DeepSeek reasoning item encryption/continuity (needs shared Fernet key or control-plane crypto endpoint).
- [ ] **T3.5 Anthropic Messages + count_tokens** (L)
  - Client translation/forwarding, seat auth, IdP auth, trusted-upstream identity, tool normalization, streaming events (`message_start`, content blocks, deltas, `message_stop`), token counting fallback/upstream.
- [ ] **T3.6 Gemini generateContent / streamGenerateContent** (M)
  - Nested translation layer parity, model listing, SSE mapping.
- [ ] **T3.7 Embeddings** (S/M)
  - OpenAI embeddings body validation, retry/accounting parity (no streaming/tool handling), vector storage policy (count/width only).
- [ ] **T3.8 Codex ChatGPT-OAuth HTTP path** (L)
  - Payload build/sanitize from chat/responses, tool choice translation, routing headers, `x-codex-turn-state`, response→chat normalization, usage accounting, model autoregistration hooks via control plane.
- [ ] **T3.9 Codex upstream WebSocket (opt-in)** (L)
  - Warm socket pool per (account, `session-id`), incremental vs full resend diff rule, age/idle/max-socket limits, fallback-to-HTTP window, per-model/account/global override precedence, usage `transport`/`ws_mode`/`ws_override_source`.
- [ ] **T3.10 Runner-bound local models** (M/L)
  - Bounded runner transport parity (required for drop-in; may be scheduled after main providers using fallback in the interim).
- [ ] **T3.11 Model listing endpoints** (S)
  - `/models` parity including unpriced hosted model filtering plugin hook, Codex catalog filter, Anthropic model shape.
- [ ] **T3.12 Remove all compatibility fallback branches** (M)
  - After T3.1–T3.11 pass parity, remove Rust→Python gateway forwarding code and flags; assert zero reachable fallback routes in tests; record in G4 evidence.

### Phase 4 — Governance, sessions, accounting parity

- [ ] **T4.1 Auth + model allowlists integration** (M)
  - Runtime principals, ended-session reject, host-exec marker, flow-bound model, plain-key session opt-in semantics; caching + revocation.
- [ ] **T4.2 Budget preflight + warnings** (M)
  - Account/flow/agent/key policy evaluation via control plane; unpriced-model warning header + admin alert path; `X-Preloop-Warning` ordering/truncation.
- [ ] **T4.3 Kill switch / execution ceilings / repeated-failure breaker** (M)
  - Gateway halt, per-execution token/USD/turn ceilings, default limits env, fingerprint failure breaker (HTTP 424 `repeated_upstream_failure`, terminal classes).
- [ ] **T4.4 Content policy hooks + tool stripping + context optimization** (L)
  - Request/response policy via control-plane RPC; stream wrapper parity; governance tool stripping (passthrough and transcode); context optimization opt-in; hosted_spend meter.
- [ ] **T4.5 Runtime session resolution + response headers** (M)
  - Full precedence chain, parent lineage, idle closer (writes via control plane), `X-Preloop-Runtime-Session-Id`, `/runtime-sessions/resolve`.
- [ ] **T4.6 Usage recording parity** (L)
  - All fields: tokens/cache breakdown, cost source/pricing override, `api_equivalent_cost` subscription zero-dollar, rate-limit telemetry snapshot, provider identity, tool meta/fingerprint, error class/status, timings, transport fields.
  - Verify totals consistency tests.
- [ ] **T4.7 Events/redaction + search indexing hooks** (M)
  - Redacted payload capture limits (`MODEL_GATEWAY_MAX_PREVIEW_CHARS`, capture-content flag), search corpus writes via queue, session summaries/titles ownership boundaries.
- [ ] **T4.8 Alerts/OTLP/health parity** (M)
  - Error alert throttle (NATS JetStream KV semantics, local budget, 4MiB cap), OTLP GenAI spans, `/health` price map fields, Sentry filtering boundary.
- [ ] **T4.9 Plugin lifecycle + startup hook fail-closed** (S/M)
  - Gateway-only process handshake with Python plugin manager; required hook failure prevents serving.

### Phase 5 — Shadow mode, cutover, decommission

- [ ] **T5.1 Shadow/dual-run mode** (M)
  - Mirror production requests to Rust gateway (no upstream side effects: replay against mock/stubbed upstream or compare pre-dispatch decisions + response transforms from recorded upstream), diff decisions/headers/usage events/SSE sequences against Python.
  - Define shadow sampling, SLO, diff triage; run G1–G5 suite continuously.
- [ ] **T5.2 Route-by-route canary cutover** (M)
  - Feature flag at proxy/ingress (nginx/helm) to send % traffic per route/provider to Rust; automated rollback; per-account overrides.
  - Order: `/models` → embeddings → non-streaming chat/responses → Anthropic passthrough → streaming chat/responses → Anthropic messages → Gemini → Codex HTTP → Codex WS → runner-local.
  - Exit: every route/provider canary at 100% for the agreed soak window with zero parity defects and G1–G5 green.
- [ ] **T5.3 Dedicated gateway deployment swap** (M)
  - Helm `gateway-deployment.yaml` runs Rust image; readiness/liveness, graceful shutdown (drain in-flight streams), resource requests/limits re-sized from measured RSS; HPA metrics; network policy; compose profile update; keep Python control-plane deployment available where Option A applies.
  - Same service/port/env contract so existing deployments need no client-side change (drop-in).
- [ ] **T5.4 Remove Python gateway data-plane code** (L)
  - After dual-run period with zero parity defects and G4 fallback-zero proof: delete/deprecate route mounting in `api/app.py`, split/remove data-plane parts of `openai_gateway.py` (retain control-plane modules required by Option A), migrate/retain tests as Rust contract/integration + Python control-plane tests; update docs (`docs/architecture/gateway.md`, `docs/guide/concepts/model-gateway.md`, operations docs, README/ARCHITECTURE, AGENTS if commands/build change).
- [ ] **T5.5 Post-cutover cost/perf verification** (S)
  - Re-run T0.1 benchmark; report RSS/CPU/replica count/cost delta; set capacity docs.

### Phase 6 — Hardening & ongoing parity

> **Parity audit, 2026-12-19:** [parity-audit.md](parity-audit.md) lists every difference found between the Rust ports and Python, with a verdict each (observable, invisible, unknown) and a proposed fix order. Several earlier "delivered" ticks above hold only for the inputs the corpora recorded.

- [ ] **T6.1 Fuzz/property tests** for SSE parsing/translation, header sanitization, error normalization, retry classification.
  - Differential slice delivered 2026-12-19: `backend/tests/gateway_fuzz/` draws seeded random inputs (about 9,200 across six targets: header sanitizer, secret scrubber, upstream error detail, recorded-row classification, retry delay, SSE wire bodies), records what the real Python helpers answer in `backend/tests/fixtures/gateway_fuzz/`, and re-records byte-identically from the seed. The Rust crates replay every case (`tests/fuzz_corpus.rs` in `gateway-core`, `gateway-http` and `gateway-relay`); the SSE bodies are also cut at every split point of their first 64 bytes and one byte at a time. Rust-only invariants ride along: scrubbing is idempotent, a sanitized header is ASCII without line breaks and within its cap, an oversize SSE record errors under any chunking, retry delays are finite and never below the capped hint, and no attempt number can panic a sleep.
  - Findings: the header sanitizer disagreed with Python for a cap under three (Python's negative slice keeps all but the last characters; the port kept none), now matched; a huge attempt number made the retry delay infinite, which `Duration` cannot hold (Python raises there), now saturated; `serde_json` parsed a large recorded float one ulp off, so the Rust test crate enables `float_roundtrip`. Ten deliberate mutations of the port: six passed the older corpora and fail this one (scrubber length thresholds and word boundaries, SSE leading-space stripping).
  - Not covered: provider-to-client translation (waits for T3.x) and exception-descriptor classification (the older error corpus pins it by hand), so T6.1 stays unticked. Generated tokens are written with their first character as a JSON escape, because the random strings match real credential formats and secret scanning would otherwise reject the push.
- [ ] **T6.2 Security review**: secret handling in Rust/control-plane RPC, OAuth lock ownership, header injection, SSRF via custom `api_endpoint`, log redaction.
- [ ] **T6.3 Load/soak tests** with long SSE streams, disconnects, slow clients, upstream stalls.
  - Relay half delivered 2026-12-19 (`gateway-relay/tests/load.rs`, see [relay.md](relay.md#load-and-soak)); the HTTP server, the real clock under real sockets and provider stalls wait for routes.
- [ ] **T6.4 Runbook + alerts** for Rust gateway (crash loops, control-plane degradation, queue overflow/usage loss alerting).
- [ ] **T6.5 Provider adapter contribution guide** (how to add a provider without LiteLLM, or decide to keep LiteLLM fallback service).

---

## 6. Critical parity constraints (must not regress)

1. **Streaming finish ordering**: usage recording/deferred callback occurs after final SSE body frame (`GatewayStreamingResponse` docstring). Client stop-at-`[DONE]` timing counts must match.
2. **No SQLAlchemy session across provider I/O**; repeated cancellation drains workers; OAuth refresh lock spans refresh only. Rust control-plane RPC must preserve equivalent ownership/locking (refresh only in Python lock).
3. **DB access rule** (from `AGENTS.md`): backend code must use `preloop.models.crud`. Settled by [ADR 0002](../decisions/0002-gateway-rust-boundary.md): all gateway DB writes flow through a Python consumer, so no exception is claimed. The consumer additionally needs a DB-level idempotency constraint that does not exist today (gateway usage rows have none), following the partial-unique-index precedent already used for imported usage.
4. **Observability/accounting fields**: `X-Preloop-Warning` order/truncation (256 chars), `X-Preloop-Usage-Id` only non-streaming `/openai/v1` when row written, `X-Preloop-Runtime-Session-Id` on all three prefixes incl. streaming, `x-codex-turn-state`.
5. **Retry ownership**: gateway owns retries; no nested retries; terminal errors single-attempt (`hosted_tariff_unconfigured`, `gateway_translation_error`, protocol errors); no replay after stream output.
6. **Budget fail-open on unpriced**: hard limit warns and serves when pricing unavailable, with header + admin alert; subscription OAuth $0 spend with API-equivalent metadata.
7. **Auth fail-closed**; ended runtime session rejects inference; trusted-upstream identity headers ignored unless credential flagged; IdP/seat auth semantics.
8. **Header/body fidelity** on passthrough branches: Anthropic system block array + cache_control + beta merge; Codex routing headers; OpenRouter app attribution; DeepSeek encrypted reasoning items bound to account/model/tool IDs (4 MiB ASCII envelope).
9. **Plugin/gateway startup**: required gateway startup hook failure prevents serving traffic; dedicated gateway runs no background passes (`service_roles.background_passes_allowed`).
10. **Unpriced hosted model filtering** on model listing when hosted metering plugin loaded, admin `unpriced:true` variant.

---

## 7. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| LiteLLM behavior gap (param support, provider quirks, streaming usage) | Wrong request/Rate errors per provider | Hybrid fallback (T1.7) for unported branches; golden corpus per provider; only remove fallback after parity passes |
| Policy/plugin hooks too slow over RPC | Added latency eats cost win | Cache policy decisions by (account, key, model, request fingerprint) with invalidation; evaluate only changed/needed hooks; local WASM option later |
| Usage event loss/duplication on crash/disconnect | Billing/analytics inaccuracy | Durable queue (NATS JetStream or outbox), idempotency key, reconciliation job comparing request ids, alert on consumer lag |
| Control plane outage takes gateway down | Model traffic outage | Separate failure domains; fail-closed auth/budget per spec; circuit breaker with explicit error codes; keep Python gateway as rollback path |
| OAuth refresh concurrency/corruption | Credential invalidation | Keep refresh in single Python lock owner; Rust requests only resolved short-lived access credentials |
| SSE semantic drift (tool-call deltas, DeepSeek reasoning, Codex WS) | Client breakage | Golden transcript corpus + byte/event-level parity tests in CI before cutover |
| Security regression (secret leakage/log redaction, SSRF) | Critical | Reuse redaction rules/tests; security review task T6.2; fuzz headers/URLs |
| Scope creep from full rewrite | Schedule blowup | Enforce compatibility contract + incremental fallback; do not port EE plugin internals initially if Option A retained |
| Rust team unfamiliar with LiteLLM/provider matrices | Velocity/quality | Adapter interface + per-provider independent crates; Python reference implementation stays runnable |
| Drop-in contract drift (silently dropping a feature/flag) | Existing customers break | T0.2 matrix keys every feature to fixture IDs; G1–G5 executable gates; no feature removed or permanently disabled |

---

## 8. Open questions for the author / team

1. Which providers/routes dominate cost/traffic today (to prioritize adapter order — OpenAI chat vs Responses vs Anthropic vs Codex)?
2. ~~Is direct Rust→PostgreSQL access acceptable, or should all writes flow through Python consumers?~~ Answered by [ADR 0002](../decisions/0002-gateway-rust-boundary.md) point 4: writes flow through a Python consumer from a durable event. Direct access was rejected mainly because the recording path is not one write but a 24-step pipeline including pricing and a session-summary model call, so Rust would inherit the migration's largest parity surface for no gain. Pending founder sign-off.
3. Performance target: desired % reduction in replicas/RSS/CPU or target p95 overhead/TTFB?
4. Can we run dual-run/shadow traffic against production upstreams safely with sampling and zero-side-effect stubs, or only in staging?
5. What is the required dual-run soak duration and defect threshold before retiring the Python gateway data plane?
6. For single-process `all`-role installs, should they keep the Python gateway indefinitely or eventually route gateway prefixes internally to the Rust process? (Dedicated gateway service replacement is confirmed in scope; `all` mode is currently out of scope.)
