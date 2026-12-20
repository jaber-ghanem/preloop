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
client ──► Rust gateway ──same request + internal key──► Python gateway route
              │                                            (runs as today)
              │   ◄── the client's response (every branch but one), or
              │   ◄── a handoff: the native upstream request + sealed state
              ├──── upstream HTTP / SSE relay (handed-off requests only)
              └──record──► Python: retries, errors, fallback, usage rows
```

- **Handoff, in place of a separate `prepare` call.** Rust sends each
  `POST /openai/v1/responses` to the normal Python route with an internal
  key. Python runs the request exactly as it does today: auth, model
  resolution, kill switch, budget, request policy, operator notes. At the
  point where it would call a native Responses upstream, it answers with
  that upstream request instead (URL, headers, body) plus a sealed state
  token (`x-preloop-gateway-handoff: 1`). Every other branch is served by
  Python in that same call, so "forward" costs no extra hop and no
  pre-call step runs twice.
- **`record`** (`POST /internal/gateway/record`): Rust reports what the
  upstream did, one upstream answer at a time. Python rebuilds the request
  from the state and runs the code that follows the upstream call in
  process. Its answer is `retry` (with a delay), `respond` (the client's
  response, including the chat-transcode fallback when the upstream has no
  `/responses`), `append` (an SSE error tail for a stream that failed
  mid-way) or `done`. Usage rows are written through `preloop.models.crud`
  as before.
- **Sealed state:** AES-GCM with a key derived from `SECRET_KEY`. It carries
  the per-request service state, so any Python replica can record. If any
  piece of state cannot be carried, Python serves the request itself.
- **Native in Rust:** the OpenAI Responses passthrough today, streaming and
  not; the Anthropic Messages passthrough next. These are the branches
  Python already sends to the upstream without LiteLLM, and they carry the
  long-lived streams that dominate memory. Chat completions always go
  through LiteLLM, so they stay in Python.
- **Served by Python, on purpose and permanently:** LiteLLM transcoding,
  Gemini translation, Codex ChatGPT-OAuth and its WebSocket, runner-bound
  local models, embeddings, model listing, and any request with
  hosted-spend metering or a `model.response` rule that reads the output.
  A branch moves to Rust only if load numbers show it is worth it.
- **Plugins, policy, budgets, sessions:** stay in Python. Nothing is ported.
- **Security:** the internal key is derived from `SECRET_KEY`. Rust strips
  any copy a client sends. The record route sits outside the three client
  prefixes, so no client request can be forwarded to it.

## Tasks

1. **Python handoff and `record`** for the Responses passthrough (done:
   `services/gateway_native_handoff.py`, `api/endpoints/gateway_internal.py`,
   tested in `tests/endpoints/test_gateway_native_handoff.py` against the
   in-process path). The Anthropic passthrough follows the same pattern.
2. **Rust data plane** (done: `rust/crates/gateway-http/src/backend.rs`
   and `handoff.rs`, tested in `rust/crates/gateway-http/tests/handoff.rs`
   against a fake Python and upstream, and end to end in
   `backend/tests/endpoints/test_gateway_rust_e2e.py` against this app).
   Rust serves `/api/v1/ping` and forwards every other request to the
   Python gateway named by `PRELOOP_GATEWAY_BACKEND_URL`, bodies streamed
   both ways and upgrades (the Codex WebSocket) tunnelled; `/internal/*` is
   never forwarded. Only `POST /openai/v1/responses` carries the internal
   key, and any copy a client sends is dropped. On a handoff it calls the
   upstream (rustls; `PRELOOP_SSL_VERIFY` and the CA bundle variables apply
   to custom endpoints, as in Python; 600 s connect and read timeouts),
   relays JSON or whole SSE frames with backpressure, stops after the
   terminal event, and reports each upstream answer to `record`, following
   its `retry`, `respond`, `append` or `done`. A stream reports only the
   frames `record` reads (created, text deltas, terminal events).
3. **Acceptance harness** (done: `backend/tests/gateway_via_rust.py`,
   CI job `rust-acceptance`, advisory for now). `pytest --gateway-via-rust`
   runs the pre-migration gateway tests (`backend/tests/endpoints/test_*gateway*`,
   `backend/tests/integration/test_gateway_e2e.py`) with every `TestClient`
   request sent through the Rust binary, in front of the test's own app on
   uvicorn and the test database. No test is edited; the mocks still apply
   because Python runs in the test process, and a handed-off upstream call
   goes to a bridge that makes it on the test's own passthrough client.
   Exclusions, each with its reason, go in
   `backend/tests/gateway_via_rust_exclusions.py`; there are none. Result
   (2026-12-20): every test that passes in process passes through Rust (277
   tests sent requests through it; 60 call services or the ASGI app directly
   and run in process). These tests pin `responses_api: transcode`, so none
   reaches the native Responses passthrough over HTTP: that path is held by
   `test_gateway_native_handoff.py`, `test_gateway_rust_e2e.py` and the Rust
   tests, not by this suite.
4. **Deployment.** Done ([rust-gateway.md](../../operations/rust-gateway.md)).
   The release image builds `preloop-gateway` in a `rust-gateway` stage. The
   stage cross-compiles on the build platform, so the arm64 image doesn't
   compile Rust under emulation. The binary ships at
   `/usr/local/bin/preloop-gateway`.
   - Helm: `gateway.rust.enabled` (off by default, on in `values-ci.yaml`)
     makes Rust the gateway pod's main container. Python becomes a native
     sidecar on `127.0.0.1:8001`, so it starts first and stops last. Both
     containers render from one env list. With the switch off, the chart
     renders the same manifests as before for every values profile.
   - Compose: `gateway` runs Rust in front of a new `gateway-backend`
     service (Python, no published port). `PRELOOP_GATEWAY_RUST=false`
     falls back.
   - The release Compose file and the production values stay on Python
     (task 5 found no saving).
5. **Cost check.** Done
   ([results](../../operations/gateway-migration-rust-results.md)). An A/B
   run on one host, Python alone against Rust in front of Python, found **no
   saving**. The pod handles the same requests per second for the same CPU
   and memory. That holds even on a workload of native Responses calls only,
   where Rust makes every upstream call: Python still saturates its CPU at
   concurrency 8. Python's per-request work (auth, policy, budgets, usage
   recording, and the handoff and record round trips) is the cost, not the
   upstream call or the streaming. So handing more routes to Rust the same
   way won't save anything either. A saving needs those per-request steps
   to run in Rust, which this plan leaves out of scope. The production
   values and the release Compose stay on Python.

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
