# Gateway Rust migration

Status: in progress. This page replaces the earlier 604-line plan, which aimed at
byte-level parity with the Python gateway across every branch. That scope was
dropped in favour of the plan below.

## Goal

Cut what the model gateway costs to run, without changing what its users see.

- **Why:** the [baseline](../../operations/gateway-migration-baseline.md) (T0.1,
  dedicated gateway process, 1 vCPU / 1 GiB) shows the Python gateway at
  455 MiB idle, saturating its CPU at 8 concurrent streams, and reaching 1 GiB
  with 1 MiB responses at 64 concurrent streams. Replica count, and so cost,
  follows memory and CPU per in-flight stream.
- **Done when:**
  1. the gateway tests that existed before the migration pass with the Rust
     process in front;
  2. the T0.1 load profile, re-run, shows lower memory and CPU at the same
     load;
  3. Compose and Helm run the Rust image in the `gateway` slot.

Behaviour is held to what those tests check. Behaviour they don't check (the exact bytes
of an error the HTTP library writes, the order of headers no client reads)
may differ.

## Shape

The Rust process takes the `gateway` deployment slot: same port, same three
route prefixes (`/openai/v1`, `/anthropic/v1`, `/gemini/v1beta`), same health
probe. Python keeps every decision and every database write; Rust does the
HTTP work that costs memory and CPU per stream.

```
client ──► Rust gateway ──prepare──► Python gateway services (internal)
              │                       auth, model resolution, kill switch,
              │                       budgets, credentials, request policy
              ├──── upstream HTTP / SSE relay (native branches)
              ├──record──► Python accounting (ApiUsage, rollups, events)
              └──forward──► Python gateway (all other branches, unchanged)
```

- **`prepare`** (one internal call before the upstream call): Python runs the
  same service code the endpoint runs today and returns either a ready
  upstream request (URL, headers, body, credentials, what to meter) or a
  finished response (a denial, an error) for Rust to send as is.
- **`record`** (one internal call after the response): Rust hands back what
  it observed (status, usage, timings, the response for redacted events);
  Python writes it through `preloop.models.crud` as it does today.
- **Native in Rust:** OpenAI-shaped passthrough (chat completions and
  Responses to OpenAI-compatible upstreams) and Anthropic Messages
  passthrough, streaming and not. These carry the long-lived streams that
  dominate memory.
- **Forwarded to Python, on purpose and permanently:** LiteLLM transcoding,
  Gemini translation, Codex ChatGPT-OAuth and its WebSocket, runner-bound
  local models, embeddings, model listing, and anything `prepare` marks as
  not passthrough. Rust forwards the request to an internal Python gateway
  deployment untouched. A branch moves to Rust only if load numbers show it
  is worth it.
- **Plugins, policy, budgets, sessions:** stay in Python, reached through
  `prepare` and `record`. Nothing is ported.

## Tasks

1. **Python internal endpoints.** `prepare` and `record` on the internal
   gateway deployment, wrapping the existing service calls (no logic moves).
   Not exposed outside the cluster.
2. **Rust data plane.** Route the three prefixes; call `prepare`; send the
   upstream request; relay JSON or SSE with backpressure and client
   disconnects; extract usage; call `record`; forward everything else to
   Python.
3. **Acceptance harness.** Run the pre-migration gateway endpoint tests
   (rows of the [inventory](matrix.md); `backend/tests/endpoints/test_*gateway*`,
   `backend/tests/integration/test_gateway_e2e.py`) against the Rust process,
   with Python behind it, a real test database, and a fake upstream where a
   test mocked `litellm` or an HTTP client. Each test keeps its requests and
   assertions; only how the upstream is faked may change, and each such change
   is listed in the harness.
4. **Deployment.** Rust image in the `gateway` slot in Compose and Helm;
   the Python gateway runs as an internal service for `prepare`, `record` and
   forwarding.
5. **Cost check.** Re-run the T0.1 profile against the new topology and
   record the result next to the baseline.

## What exists

- The Rust workspace and its CI lane ([rust-ci.md](rust-ci.md)):
  - an HTTP server with uvicorn-style startup, drain and access logging;
  - settings readers;
  - an SSE parser and relay;
  - error envelopes and the upstream error classifier.
- The route and feature inventory ([matrix.md](matrix.md)), whose `Existing
  tests` column lists the acceptance suite by route.
- The T0.1 harness (`scripts/capacity/gateway_run.py`) and baseline.

## Not in scope

- Byte-level wire parity, recorded corpora of Python's wire output, and ports
  of httptools, websockets or LiteLLM internals.
- A Rust port of auth, policy, budgets, plugins, accounting or database
  access.
- Shadow dual-running. The acceptance tests and the load re-run are the gate.
- The `all` and `chat` roles, which keep serving the Python gateway in
  process.
