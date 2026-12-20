# Gateway Rust migration

Status: in progress. Rewritten 2026-12-21 for a full migration. Two earlier
plans came before this one:

- The first plan aimed at byte-level parity with Python across every
  branch. It was dropped.
- The second plan put Rust in front of Python and handed it only the
  upstream call (tasks 1–5 below). The cost check showed that this saves
  nothing.

## Goal

Replace the whole dedicated model gateway (`PRELOOP_SERVICE_ROLE=gateway`)
with Rust, to cut what it costs to run. By the end, no Python runs in the
gateway pod.

- **Why the full migration:** the [baseline](../../operations/gateway-migration-baseline.md)
  shows the Python gateway at 455 MiB idle and saturating a CPU at 8
  concurrent streams. The [cost check](../../operations/gateway-migration-rust-results.md)
  (task 5) found where that cost comes from. It isn't the upstream call or
  the streaming, which Rust already does for a few percent of a CPU. It is
  Python's own work on every request: auth, model resolution, policy,
  budgets, usage rows and events. A saving needs all of that in Rust.
- **Drop-in replacement, not byte-equivalent.** The Rust gateway must do
  the same things for clients, the database and billing:
  - the same routes, status codes and response shapes;
  - the same headers clients read;
  - the same streaming events;
  - the same rows written and the same events published.

  It doesn't have to reproduce Python's bytes. The wording of internal
  error messages, header order, JSON key order and whitespace may differ
  wherever no client or test reads them.
- **Done when:**
  1. the contract suite (task 6) passes against Rust, as it does against
     Python;
  2. the A/B cost run shows lower pod CPU and memory than Python at the
     same load;
  3. Helm and Compose run Rust alone in the `gateway` slot.

## Approach

The migration goes route by route, with Python as the fallback until the
end.

- **Rust in front of Python carries the migration.** The topology from task 4
  stays in place while the work happens:
  - a route that Rust serves fully stops being forwarded;
  - every other route still goes to the Python gateway behind it.

  So each route can be built, tested and released on its own, and the
  Helm switch from task 4 rolls the whole thing back.
- **The handoff and `record` path (tasks 1–2) is temporary.** It goes away
  when Rust serves Responses natively (task 8).
- **The contract suite comes first.** Most existing gateway tests replace
  Python functions with mocks mid-test: 20 of the 25 gateway test files,
  218 patch sites. They can't test a process that isn't Python. Task 6
  writes black-box tests from them. Those tests must pass against Python
  before they count as the specification.
- **One schema owner.** Alembic stays the only place the schema changes.
  Rust reads and writes the gateway's tables directly. CI checks Rust's
  queries against a database migrated to alembic head, so a migration that
  breaks a Rust query fails CI (task 7).
- **Fewer database round trips, not just the same ones.** In the baseline,
  Python's database pool ran out before its CPU did at 32 concurrent
  requests. Rust keeps short-lived caches for auth and model lookups,
  invalidated the way Python's halt and model caches are. It writes usage
  off the request path, as Python's usage queue does.

## Tasks

### Done (second plan)

1. **Python handoff and `record`** for the Responses passthrough
   (`services/gateway_native_handoff.py`, `api/endpoints/gateway_internal.py`).
2. **Rust data plane** (`rust/crates/gateway-http`):
   - serves `/api/v1/ping` and forwards everything else to Python;
   - makes the handed-off upstream calls and relays JSON and SSE;
   - never forwards `/internal/*`.
3. **Acceptance harness** (`backend/tests/gateway_via_rust.py`, CI job
   `rust-acceptance`, advisory). Every pre-migration gateway test that
   passes in process also passes with its requests sent through Rust (2026-12-20).
4. **Deployment** ([rust-gateway.md](../../operations/rust-gateway.md)). The
   release image ships `/usr/local/bin/preloop-gateway`.
   - Helm: `gateway.rust.enabled` puts Rust in the gateway pod with Python
     as a native sidecar.
   - Compose: `gateway` runs Rust in front of `gateway-backend`.
   - Production values and the release Compose stay on Python.
5. **Cost check** ([results](../../operations/gateway-migration-rust-results.md)).
   An A/B run found no saving: Python still saturates its CPU, even when
   Rust makes every upstream call.

### To do (full migration)

6. **Contract suite.**
   - Black-box HTTP tests against a gateway URL, with a real PostgreSQL,
     NATS and fake upstreams. The fake upstreams extend
     `scripts/capacity/fake.py` to each provider wire format the gateway
     speaks.
   - The tests don't mock Python internals. They set up state through
     `preloop.models.crud` (accounts, keys, models, budgets, policies), then
     check:
     - the response;
     - what the fake upstream received;
     - the rows written;
     - the NATS events.
   - They are written from the existing gateway tests and the
     [inventory](matrix.md), one section at a time. Each test names the
     matrix rows it covers.
   - They run against Python first. A test that fails against Python is
     wrong, not Python. Then the same suite runs against Rust, route by
     route.
   - The existing tests stay in place and keep testing Python until
     cutover.
7. **Rust foundations** (everything a route needs before it can be served
   without Python):
   - database access with sqlx on the existing schema, for the gateway's
     tables only, plus a CI check against alembic head;
   - authentication:
     - bearer and API keys, user JWTs, managed-agent keys and OAuth MCP tokens;
     - identity-provider tokens and Claude seat auth;
     - trusted upstream identity;
     - runtime session pinning and the restricted-CI check;
   - model resolution and authorization: aliases, bindings, subject
     allowlists and auto-registration;
   - kill switch, budgets and the budget enforcer;
   - execution limits, and request and response policy;
   - usage rows, usage cost from the same model price map, NATS events,
     activity bodies and the search-index queue;
   - error alerts and OTLP spans;
   - provider error classification and the gateway's retry rules (partly
     there already in `gateway-core`).
8. **Routes**, cheapest first. Each route is cut over in Rust's router once
   its contract tests pass against Rust:
   1. model listings (OpenAI, Anthropic, Gemini);
   2. embeddings;
   3. the native Responses passthrough (this retires the handoff);
   4. the Anthropic subscription-OAuth passthrough and `count_tokens`;
   5. chat completions;
   6. Responses transcoded to chat;
   7. Gemini translation;
   8. the Codex ChatGPT-OAuth bridge and its upstream WebSocket;
   9. runner-bound local models.
9. **Provider adapters replacing LiteLLM.** Today the gateway routes these
   provider names, by upstream wire format:
   - OpenAI-compatible chat and Responses: `openai`, `openai-compatible`,
     `custom`, `openrouter`, `qwen`, `deepseek`, `mistral`, `moonshot`,
     `zai`, with their provider-specific options (matrix rows P5–P7);
   - Azure OpenAI, including Entra ID tokens;
   - Anthropic Messages;
   - Google Gemini (`google`, `gemini`) and Vertex AI (`vertex`,
     `vertex_ai`);
   - AWS Bedrock (`bedrock`, `amazon-bedrock`, `aws`), with SigV4 and the
     ambient credential chain;
   - OpenAI Codex (`openai-codex`).

   Each adapter is checked against its fake upstream in the contract
   suite. Then, with your approval, it gets a short check against the real
   provider, on your keys, which costs money.
10. **Cutover and cost check.**
    - Helm and Compose run Rust alone; the Python sidecar and
      `gateway-backend` are removed from the gateway slot.
    - Re-run the task 5 A/B against Python alone.
    - Make the existing tests for the gateway role point at the contract
      suite, and retire the acceptance harness from task 3.

Estimate: 3–6 weeks, with Claude Code writing the code. The limits are
review of the auth, budget and billing code, real-provider checks, and a
staged production rollout.

## Open decisions

These need an answer before the task that depends on them starts.

- **Database access from Rust (task 7).** `AGENTS.md` says backend code
  reaches the database only through `preloop.models.crud`. Rust can't use
  it. Proposal: a Rust data layer limited to the gateway's tables (matrix
  section 7), its queries checked in CI against alembic head, and a note in
  `AGENTS.md` that names it as the one exception.
- **Enterprise plugins (task 7).** Plugin hooks are Python: authorizer,
  budget extension, halt ancestry, billing account, entitlement
  enforcement, hosted-spend metering (matrix section 8). Proposal: Rust
  calls a small Python plugin host over HTTP for these hooks. The host
  runs only where proprietary plugins are installed. Without plugins, Rust
  makes no calls to it.
- **Providers outside the list in task 9.** Today any provider LiteLLM
  knows is accepted. Proposal: Rust supports the listed set. A model
  configured with another provider is rejected with a clear error, and the
  release notes name the set.
- **The `all` and `chat` roles.** Proposal: they keep the Python gateway in
  process, as today. Only the dedicated gateway is replaced.

## What exists

- The Rust workspace and its CI lane ([rust-ci.md](rust-ci.md)):
  - an HTTP server with uvicorn-style startup, drain and access logging;
  - settings readers;
  - an SSE parser and relay;
  - error envelopes and the upstream error classifier;
  - the forwarder, the handoff client and the deployment from tasks 2–4.
- The route and feature inventory ([matrix.md](matrix.md)), which is the
  checklist of what Rust must cover.
- The capacity lab with its Python-only and Rust topologies
  (`scripts/capacity/`, `CAPACITY_RUST=1`), the baseline and the task 5
  results.

## Not in scope

- Byte-level wire parity, recorded corpora of Python's wire output, and
  ports of httptools, websockets or LiteLLM internals.
- Shadow dual-running. The contract suite and the A/B load run are the gate.
- The API control plane, the MCP server and the workers. They stay in
  Python and share the database with the Rust gateway.
