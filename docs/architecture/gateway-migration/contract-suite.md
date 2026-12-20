# Gateway contract suite

Plan: [Gateway Rust migration](index.md), task 6. Code: `backend/tests/gateway_contract/`.

The contract suite is the specification the Rust gateway is held to. It
sends real HTTP to a running gateway process and checks four things:

- the response: the status, the JSON fields a client reads, and the
  headers a client reads;
- what the gateway sent to the provider;
- the rows it wrote;
- the gateway events it recorded.

It never patches Python internals, so the same tests run against the
Python gateway and the Rust gateway. A test counts as part of the
specification only once it passes against Python.

## Running it

From `backend/`, with `DATABASE_URL` pointing at a migrated test database:

```bash
export PRELOOP_DISABLE_TELEMETRY=true
python -m pytest tests/gateway_contract --contract-gateway=python
PRELOOP_RUST_GATEWAY_BIN=../rust/target/debug/preloop-gateway \
  python -m pytest tests/gateway_contract --contract-gateway=rust-front
python -m pytest tests/gateway_contract --contract-gateway=http://127.0.0.1:8000
```

- `python` starts `python -m preloop.server` with
  `PRELOOP_SERVICE_ROLE=gateway` and `TESTING=true` (no NATS, no plugin
  background work).
- `rust-front` starts the Rust binary in front of that Python process, as
  Helm and Compose deploy it, with every ported route group native
  (`PRELOOP_GATEWAY_NATIVE_ROUTES`). Set `PRELOOP_CONTRACT_NATIVE_ROUTES`
  to choose the groups (empty for none). Build the binary with
  `--features gateway-http/test-routes`: the test build marks each answer
  with `x-preloop-test-served-by: rust|python`, and the `served_by` fixture
  checks that Rust answered a native route and Python the rest.
- A URL uses a gateway that is already running against the same database.

Without `--contract-gateway`, the suite is skipped, so ordinary backend runs
don't start gateway processes. Each process logs to a file in pytest's
temporary directory. If a process fails to start, the error shows the end
of its log.

CI runs it against `python` and `rust-front` in the advisory
`rust-acceptance` job.

## How a test is built

- **Data.** The gateway is another process, so it only sees committed rows.
  Each test gets a fresh account from the `tenant` fixture, built through
  `preloop.models.crud`. `make_tenant` adds more accounts. The rows stay in
  the database after the test; the fresh account keeps tests apart.
- **The provider.** `upstream` is a fake provider on `127.0.0.1`. Models
  point at it by default.
  - `upstream.script(path, Answer(...))` queues answers: status, JSON, SSE
    frames, or a delay.
  - `upstream.requests_to(path)` returns what the gateway sent.
  - It serves the OpenAI wire today. Each route in task 8 adds its
    provider's wire format.
- **Background writes.** Usage rows are written off the request path, so
  tests read them with `eventually(...)`. It polls for up to 10 seconds.
- **Allowed delays.** The suite allows the delays Python already has:
  - a gateway kill switch may take up to its 5-second cache lifetime to
    apply;
  - a revoked key may stay valid for a few seconds.

  This lets the Rust gateway cache auth briefly, which the plan relies on.
- **Not byte-equivalent.** Assertions check the fields a client or the
  database reads, not whole bodies. Error messages are matched exactly only
  where a client depends on them, such as the auth errors.

## Coverage

Each test names the [inventory](matrix.md) rows it covers with
`@pytest.mark.covers("R4", ...)`. To list covered and uncovered rows:

```bash
python -m tests.gateway_contract.coverage
```

`test_coverage_report.py` runs in every backend run and fails if a test
names a row that doesn't exist.

Status (2026-12-21): 15 of 115 rows. Routes: R1, R4, R7, R8, R9 and R12.
Auth: A1, A7 and A11. Models: M1, M2, M3, M5, M6 and M9. Error envelopes:
R14 for those routes. 38 tests, passing against `python` and against
`rust-front` with the model listings native and forwarded.

## Adding a route's tests

Each route in task 8 starts here:

1. Write its tests from the route's existing tests and its inventory rows.
2. Run them against `python` until they pass.
3. Break the behaviour in Python on purpose, and check that a test fails.
4. Restore it.

The route is done in Rust when its tests pass against `rust-front` with
Rust serving the route itself.

When this suite was first written, five deliberate breakages in Python
were each caught:

- a changed status for `stream=true` on embeddings;
- a disabled kill switch;
- ignored key expiry;
- a renamed usage-id header;
- Gemini model names without the provider stripped.

When Rust began serving the model listings, eight deliberate breakages in
Rust were each caught: the key's allowlist ignored, subscription-bound
models listed, `last_used_at` not written, an inactive owner served, no
alias fallback, no display-name match in allowlists, a Codex
`client_version` served natively, and a key bound to a runtime context
served natively.
