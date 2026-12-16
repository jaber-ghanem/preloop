# ADR 0002: Control-plane and accounting boundary for the Rust gateway

Editions: Preloop (open source). Contributor documentation for this repository.

| | |
|---|---|
| Status | Proposed |
| Date | 2026-12-15 |
| Accepted | — |
| Decider | project founder |
| Plan | [Gateway Rust migration, T0.4](../gateway-migration/index.md) |
| Inventory | [Gateway migration matrix, row `X5`](../gateway-migration/matrix.md) |

This record settles the internal boundary between the Rust gateway data plane
and the Python control plane: how they talk, which checks block a request,
what each check does when it cannot be evaluated, and who writes the usage
ledger. The inventory in the appendix is evidence from the tree at
`c0c1226e6`; every claim cites the file and line that produced it.

## Context

The Rust gateway replaces the dedicated `PRELOOP_SERVICE_ROLE=gateway` process
as a **drop-in**: same routes, wire behavior, accounting, governance, plugins,
configuration and deployment surfaces. Section 3.2 of the migration plan
selects "Rust data plane + Python control plane behind an internal contract"
as the shape, and row `X5` of the feature matrix defers the contract itself to
this record. Phase 1 is blocked on it — T1.1 (snapshot/RPC schemas), T1.2
(control-plane endpoints), T1.3 (usage ingestion), T1.4 (revocation channel)
and T1.5 (streaming policy) all encode decisions made here.

Four facts frame every option below.

- **The request path is database-bound, not CPU-bound.** A single
  `POST /openai/v1/chat/completions` makes roughly 25–27 database round trips
  before provider dispatch [A1], and the recorded baseline shows the connection
  pool, not the CPU, as the first thing to fail under concurrency [A5]. A
  boundary that relocates those round trips without reducing them rebuilds the
  bottleneck the migration exists to remove.
- **The phase boundaries already exist.** Gateway database ownership is already
  defined as six phases, each opening its own worker Session, closing it, and
  returning frozen scalar values ([Gateway database ownership](../gateway.md#gateway-database-ownership)).
  The wire types for those boundaries exist too, as frozen JSON-serializable
  snapshots [A2].
- **The control plane is mandatory, not an optimization.** Plugins register
  gateway hooks that are consulted in-process during requests, and a required
  startup hook failure must block serving [A3]. Rust cannot run Python plugin
  hooks, so gate G3 is unsatisfiable by a Rust process alone.
- **Cost computation is not portable.** Pricing is a vendored catalog plus a
  background refresher that registers prices into litellm [A4]. Porting it to
  Rust creates a second pricing surface with no upside.

## Decision points

Each point records the selected option and the alternatives considered.
Bracketed references point to the appendix.

### 1. Transport for the control-plane RPC

Options:

- **A. HTTP/JSON** over the existing FastAPI stack, on the API service.
- **B. NATS request/reply**, following the transport the repository already
  uses for the runner model proxy.
- **C. gRPC/protobuf**, with generated types shared by both languages.

Decision: **A**.

1. The decision that matters for latency is *how many* calls a request makes,
   not how they are framed. Each call wraps database work costing milliseconds
   [A1, A5]; framing differences are far below that. Point 2 settles the
   variable that actually moves the number.
2. (B) is the incumbent pattern and deserved the closest look: the runner model
   proxy is already a synchronous gateway→control-plane RPC in exactly this
   direction, and it already solves bounded frames, deadline propagation inside
   the frame, server-side deadline re-checks, and failure mapped to gateway
   status codes [A6]. It is rejected on **authentication**: the NATS hop
   carries no authentication at all, deriving trust entirely from a subject
   built out of database UUIDs [A6]. That is sound for the runner proxy, whose
   trust is anchored in the runner's authenticated socket, but the
   control-plane RPC returns authorization verdicts and credential material,
   and it needs a hop that can be authenticated on its own terms. HTTP has
   three in-repo templates for exactly that [A7]; the NATS hop has none.
3. (A) also inherits the operational tooling the other two would re-implement:
   timeouts, connection pooling, circuit breaking, and a request that can be
   reproduced with `curl` during an incident. The network path is already
   wired — Helm sets the API service address on the gateway deployment today
   (for an unrelated purpose), and the control-plane network policy already
   admits a pod labelled `component: gateway` to the API pod [A8].
4. (C) adds a code-generation toolchain, a build step and lock churn. `grpcio`
   and `protobuf` are present only transitively, pulled in by the OTLP gRPC
   exporter [A9]; adopting gRPC promotes them to a load-bearing dependency of
   the request path.

Revisit condition: if a measured per-request call budget ever shows framing
rather than call count is the cost, (C) becomes worth re-opening. Nothing in
the current baseline suggests it.

### 2. Which checks block the request

Options:

- **A. One RPC per phase boundary** — six calls, mirroring the documented
  database phases.
- **B. One batched preflight call plus a separate credentials call.**
- **C. Rust reads Postgres directly and caches aggressively**, calling the
  control plane only for plugin-dependent checks.

Decision: **B**, with a budget of **at most two blocking round trips** on the
happy path.

1. (A) is the naive translation of the existing structure and the worst
   outcome: it turns six in-process phases into six network calls while leaving
   the ~25–27 database round trips untouched behind them.
2. (B) exploits the fact that much of the current cost is duplicated work.
   Within a single request the account row is read three times, the managed
   agent id is resolved three or four times with no memo, the API key is looked
   up twice inside authentication alone, the pricing override is resolved
   twice, and the model row is read twice [A1]. A single control-plane entry
   point that resolves authentication, model resolution, governance and session
   identity in one pass can serve all of them from one read each. **The
   boundary is an opportunity to reduce database round trips, not merely to
   relocate them**, and the ADR treats that reduction as a requirement of T1.2
   rather than a later optimization.
3. Credentials stay a **separate second call**. They are secret-bearing —
   Codex credentials carry live access-token material [A2] — so they need
   distinct audit, caching and retention rules, and they are resolved at a
   different point in the request than the governance verdict.
4. (C) is rejected: it duplicates authorization logic in Rust, breaks the
   plugin hook contract [A3], and is the same DB-access question as point 4,
   answered worse.

**Caching authentication is a contract change, not a free optimization.**
Section 3.3 of the migration plan proposes an API-key auth cache keyed by token
hash with revocation pub/sub. The current code states the opposite as a
deliberate rule: *"Credentials and their current bindings are checked on every
call; this is not an auth cache"* [A10]. Authentication also **writes** on
every request, stamping `last_used_at` [A10]. This record therefore does **not**
adopt an auth cache. T1.4's revocation channel is still built, because the two
existing in-process caches need invalidation [A11], but any proposal to cache
authentication itself must come back as its own record with its own G3
argument, and must say what happens to `last_used_at`. Until then, the batched
preflight call is authenticated-fresh per request, and its cost is bounded by
point 1's transport choice plus the deduplication in (2).

Phase disposition, to be encoded by T1.2:

| Phase | Disposition |
|---|---|
| Bearer authentication, runtime-principal resolution | Blocking, uncached, per request [A10] |
| Model resolution, allowlists, authorization hooks | Blocking, same batched call |
| Kill switch, execution ceilings, failure breaker, budget | Blocking, same batched call; existing short-TTL caches retained [A11] |
| Runtime session resolution | Blocking, same batched call |
| Credential resolution and OAuth refresh | Second blocking call, secret-bearing |
| Request/response content policy | Blocking, T1.5 streaming contract |
| Operator note delivery | Blocking, fail-open [A12] |
| Context optimization | Blocking, fail-open [A12] |
| Usage recording and all post-response bookkeeping | Asynchronous; point 4 |

### 3. Fail-open and fail-closed semantics

Options:

- **A. Define a uniform policy** — for example, fail closed on every
  governance check.
- **B. Record the existing per-check behavior as the contract.**

Decision: **B**. This point is an inventory, not a choice: the drop-in contract
says the Rust gateway must behave as the Python gateway behaves, so the only
legitimate answer is what the code does today. Two findings make this more than
a formality.

**The unpriced-model ruling is deliberately split.** The budget *enforcer*
fails **open** when the price catalog has no entry: *"A budget that cannot be
evaluated is not a budget that was exceeded… the request is allowed, its spend
counts as zero"*, and the accepted risk — that a hard limit does not brake an
unpriced model — is written down beside it [A13]. The core budget *service*
fails **closed** over the same condition for hosted trial and free-cap models,
denying with `pricing_required_for_budget_enforcement` [A14]. Both are current
behavior, both must survive, and a Rust implementation that "simplifies" either
one breaks a customer-visible outcome. A uniform policy under option (A) would
have silently chosen one.

**Authentication masks database failures as rejections.** Every exception other
than a pool timeout is swallowed and becomes a 401 [A15]. A transient database
error is therefore indistinguishable from a bad credential. This is current
behavior and the Rust path must reproduce it, including the pool-timeout
exception that escapes as a retryable overload rather than a credential
failure.

| Check | Behavior today | Evidence | Fixture |
|---|---|---|---|
| Bearer authentication | Fail closed; DB errors become 401, pool timeout escapes as overload | [A15] | `gf.auth.openai.invalid`, `gf.auth.errors.401` |
| Ended or revoked runtime session | Fail closed | [A15] | `gf.auth.session_pinned_ended`, `gf.auth.api_key.revoked` |
| Anthropic IdP, matched issuer | Fail closed; never falls back to key auth | [A15] | `gf.auth.anthropic.idp_fail_closed` |
| Model allowlist, account present | Fail closed, including the no-model-named case | [A16] | `gf.models.allowlist.deny_403` |
| Model allowlist, account row missing | **Fail open** — the subject-allowlist loop is skipped | [A16] | `gf.models.authz.denied` |
| Kill switch / halt lookup | Fail closed; errors propagate by design | [A17] | `gf.gov.kill_switch.openai`, `gf.plugin.h6.ancestor_halt` |
| Budget hard limit, model unpriced | **Fail open** + `X-Preloop-Warning` + admin alert | [A13] | `gf.gov.budget.unpriced` |
| Budget, hosted trial / free cap, model unpriced | **Fail closed**, 429 | [A14] | `gf.gov.budget.hosted_trial` |
| Per-execution ceilings, failure breaker | Fail open on read failure | [A12] | `gf.gov.execution.ceiling_denied`, `gf.gov.execution.failure_breaker` |
| Content policy, database unavailable | Fail closed, 503 `content_policy_unavailable` | [A12] | `gf.gov.policy.unavailable` |
| Content policy decision `deny` or unknown | Fail closed | [A12] | `gf.gov.policy.request_deny` |
| Runtime session resolution | Fail open; request proceeds with no session id | [A18] | `gf.side.session.idle_generation` |
| Operator note delivery | Fail open; note stays pending | [A12] | `gf.gov.notes.store_failure` |
| Context optimization | Fail open; request forwarded unchanged | [A12] | `gf.gov.context_optimize.dedupe` |
| Credential resolution / OAuth refresh | Fail closed, 401/502/400/404 | [A19] | `gf.auth.credentials.oauth_refresh` |
| Plugin hooks H3, H4, H5, hosted-spend meter | **Unguarded** — exceptions propagate as 500 | [A20] | `gf.plugin.h5.extra_policy_deny`, `gf.gov.hosted.no_plugin` |
| Plugin hook H6 (halt ancestry) | Unguarded, deliberately | [A17] | `gf.plugin.h6.ancestor_halt` |
| Required gateway startup hook | Fail closed; traffic is never served | [A3] | `gf.gov.plugin_startup_failure` |
| Unpriced-model alerting | Fail open; alerting never fails a request | [A13] | `gf.side.pricing.unpriced_lookup` |

T1.2 and T1.6 inherit this table as executable checks. Where the table says
"fail open", the control-plane RPC must distinguish *"evaluated, allowed"* from
*"could not evaluate, allowed anyway"* on the wire, because the second carries a
warning header and an alert and the first does not.

### 4. Usage write path

Options:

- **A. Rust writes `api_usage` and budget rollups directly** via a Rust SQL
  client, under a documented exception to the CRUD rule.
- **B. Rust emits a durable usage event; a Python consumer writes it through
  `preloop.models.crud`.**
- **C. Rust calls a synchronous Python accounting endpoint** at the end of each
  request.

Decision: **B**.

1. **"The usage write" is not one write.** The recording path is a 24-step
   synchronous pipeline: beyond the ledger row it resolves and may create,
   close or reopen a runtime session, reads prior same-fingerprint rows to
   compute retry attribution, prices the row, upserts every budget bucket,
   writes an audit row, exports a span, emits events, queues a search document,
   writes the session search corpus inline, touches session and managed-agent
   activity — and on a 1/10/20… cadence **makes another model call** to refresh
   the session summary [A21]. Option (A) does not mean "Rust writes a row"; it
   means Rust reimplements all of that, including pricing [A4] and the summary
   model call. That is the largest parity surface in the migration and the one
   with the least to gain.
2. **(B) preserves the DB-access rule with no exception.** `AGENTS.md` forbids
   direct database access outside `preloop.models.crud`, and no non-Python
   database writer exists anywhere in the tree [A22]. Option (A) would create
   the first one, and it would be the writer of the billing ledger.
3. **(B) removes the write that the baseline shows failing first.** Recording
   is synchronous today, with a bounded retry loop against pool exhaustion
   [A23], and the recorded baseline attributes high-concurrency 503s to pool
   saturation in the database-bound phases [A5].
4. **(C) keeps the synchronous write and adds a network hop to it.** It is
   strictly worse than both alternatives on the dimension that motivated the
   migration.

The cost of (B) is that several properties currently guaranteed by one
transaction must be re-established explicitly. Each is settled here.

#### 4a. Idempotency

There is **no** idempotency on gateway usage rows today: the primary key is a
client-generated UUID, the insert is a plain add/flush/commit with no conflict
clause, and the only double-write guard is an in-process comparison of the last
written row id across the retry loop [A23]. An at-least-once event transport
makes that insufficient.

The precedent to follow is one level over, in the same table: imported usage is
deduped by a **partial unique index** on the account plus a fingerprint, scoped
by `action_type`, whose comment records that application-level existence checks
race under READ COMMITTED [A24].

Decision: **the Rust gateway mints the usage row id** and sends it in the
event; the consumer uses it as the primary key, and a redelivery conflicts
rather than double-billing. The `Nats-Msg-Id` mechanism already used for flow
tasks [A25] is a useful first line but is explicitly **not** the guarantee: its
duplicate window is minutes, and billing correctness cannot depend on a
redelivery arriving inside it.

#### 4b. Durability and drop policy

The repository already distinguishes droppable telemetry from billing: the
bounded background usage writer states that usage telemetry *"is the least
important write in the system… the first thing that should be shed"*, and it is
wired only to control-plane traffic, never to the gateway ledger [A26]. The
gateway's own search-index queue is likewise an in-process queue with an
explicit drop-on-full policy [A27].

Decision: the usage event path **does not adopt those semantics**. It uses the
durable JetStream work queue [A25], and a full or unavailable queue is a
back-pressure and alerting condition, never a silent drop. T1.3 owns the
behavior when the broker is unreachable; the one outcome this record forbids is
discarding a billable event.

#### 4c. Event time, not write time

Budget rollups are commutative within a bucket — the upsert is a pure increment
over a NULLS-NOT-DISTINCT key — but the *bucket* is derived from the row's
timestamp, which is stamped at write time today [A28]. An event written later
than it happened would land in the wrong hourly or daily bucket.

Decision: the event carries the gateway's own request timestamp, and the
consumer uses it for both the ledger row and every rollup `period_start`.

#### 4d. One transaction, still

The single commit on the recording path covers the ledger row and every budget
rollup bucket together [A28]. Decision: the consumer preserves that — one
transaction per event, covering the row and its rollups, or neither.

#### 4e. Deferred, aborted and abandoned streams

Recording for a streaming response is deferred until after the final body frame
and runs shielded from cancellation [A29]; client disconnect records a 499 with
partial usage, and an unconsumed response records an abandoned-stream outcome
[A29]. Decision: the Rust relay owns *when* the event is emitted, preserving
terminal-frame-before-bookkeeping ordering, and the event carries the outcome
classification. The consumer does not infer it.

#### 4f. `X-Preloop-Usage-Id`

Non-streaming `/openai/v1` responses carry the id of the row written for the
request, read from the service after recording completes [A30]. An asynchronous
write cannot produce an id that has already been persisted — a genuine conflict
between option (B) and gate G2.

Decision: resolved by 4a. Because the gateway mints the row id before emitting
the event, it can emit the header immediately, and the id it names is the id
the consumer will write.

The residual difference must be stated rather than glossed. Today the header is
emitted *after* a successful write, so a recording failure means no header —
and also, because the failure path rolls back and returns silently [A23], no
row. Under this decision the header is emitted before the row is durable, so a
client could in principle hold an id for a row that has not landed yet.

That is accepted, because it trades a silent loss for a visible delay. Today's
behavior is not "header implies row" plus safety; it is "header implies row,
and when there is no header the usage was dropped without anyone being told".
Under 4b the event is durable and a consumer that cannot keep up is a
backlog and an alert, not a discard. The window in which the header leads the
row is bounded by consumer lag; the case where the row never lands at all gets
strictly better. Clients that poll the id (`preloop models smoke`) must tolerate
a not-yet-visible row, which T1.3 owns.

The corpus pins the observable either way: `gf.side.api_usage.success` records
the header and the row together, and T0.3b should add the lag case.

#### 4g. Bookkeeping that is not the ledger

A dedicated gateway process runs **no background passes**, by design, because a
sweeper's working set competes with in-flight request bodies [A31]. But the
runtime-session idle closer and the summary cadence are not covered by that
rule and run inline on gateway requests today [A21, A32].

Decision: both move to the consumer side. The idle closer is a session-lifecycle
write that the event already carries enough context to perform, and the summary
refresh makes a model call, which has no place in a data-plane process whose
purpose is bounded per-stream memory. T1.3 owns both.

## Decision

1. The control-plane RPC is **HTTP/JSON** on the existing API service,
   authenticated with a short-lived signed capability following the existing
   in-repo templates [A7].
2. At most **two blocking control-plane round trips** per request: one batched
   preflight covering authentication, model resolution, governance and session
   identity; one for credentials. The batched call must also remove today's
   duplicated reads. Authentication is **not** cached.
3. Fail-open and fail-closed semantics are **the table in point 3** — current
   behavior, per check, with fixtures. The RPC distinguishes "allowed" from
   "could not evaluate, allowed anyway".
4. Usage is written by a **Python consumer** from a **durable event**, with the
   row id minted by the gateway as both idempotency key and
   `X-Preloop-Usage-Id`, event-time bucketing, one transaction per event, and
   no drop-on-full. The idle closer and session-summary cadence move off the
   data plane.

## Consequences

- **T1.1** generates its schemas from the existing snapshot dataclasses [A2]
  rather than designing new ones, and must version the batched preflight
  response as one bundle.
- **T1.2** inherits a dual mandate: expose the batched call *and* reduce the
  duplicated reads behind it. Its exit criterion should measure round trips,
  not only latency.
- **T1.3** inherits 4a–4g as a specification, and must add the partial unique
  index that does not exist today [A24]. That is a schema migration on
  `api_usage`, owned by this task, not by the Rust work.
- **T1.4** is still required for the two short-TTL caches [A11], but no longer
  for an auth cache.
- **T0.3b** gains a priority ordering: the fixtures named in point 3 prove the
  fail-open/closed contract and should be recorded before the Phase 1 endpoints
  that must satisfy it.
- **Distributed tracing becomes a requirement.** Nothing in the tree propagates
  trace context today: there is no `traceparent`, no W3C propagator and no
  instrumentation package, and the only correlation is a per-process,
  session-keyed map that cannot survive a process hop [A33]. Introducing a
  boundary creates this need. T4.8 owns it; it is new scope, not a port.
- **Config parity has no existing base.** The settings singleton bypasses
  pydantic's environment handling, reading roughly 500 explicit `os.getenv`
  calls with hand-rolled coercion [A34], and no general settings inventory test
  exists. T2.2's config diff test must first build the inventory it diffs.
- **One concurrency ceiling disappears.** Anthropic subscription-OAuth
  completions are serialized process-wide by a lock held across the entire
  upstream call, because the credential is passed through the process
  environment [A35]. A Rust implementation has no reason to reproduce this, and
  removing it is a parity-improving divergence — recorded here so it is not
  mistaken for a defect during shadow comparison. Fixture:
  `gf.deploy.anthropic_oauth_env`.
- **The OAuth refresh lock stays in Python.** It is a row lock held across a
  bounded provider HTTP call, serializing every replica that shares the secret
  row [A36]; the credentials call returns resolved short-lived material and
  never the refresh path.

Not decided here: shadow-mode comparison design (T5.1), canary ordering
(T5.2), and whether single-process `all`-role installs ever route to the Rust
gateway (out of scope per section 3.0 of the plan).

## Appendix: inventory

Evidence from the tree at `c0c1226e6`.

### A1. Pre-dispatch database round trips

Counted by walking the call graph from `api/endpoints/openai_gateway.py:134`
to `services/openai_gateway.py:9713`: approximately 25–27 round trips, two
writes and three commits for a plain account key against a bring-your-own-key
model, with roughly ten more for a flow-execution credential.

Duplicated reads on that path: the account row at
`services/model_gateway_auth.py:531`, `services/model_gateway_budget.py:130`
and `services/model_content_policy.py:2126`; the managed agent id at
`services/model_gateway_auth.py:441`, `services/openai_gateway.py:13355`,
`:2210` and `:2189`; `crud_api_key.get_by_key` at `api/auth/jwt.py:1185` and
`services/model_gateway_auth.py:265`; the pricing override at
`services/pricing_overrides.py:110` and `services/model_gateway_budget.py:146`;
the model row at `services/openai_gateway.py:4790` and `:12196`.

### A2. Snapshot dataclasses

`services/gateway_execution.py` — `GatewayUserSnapshot` (`:20-27`),
`GatewayApiKeySnapshot` (`:30-44`), `GatewayOAuthSnapshot` (`:47-51`),
`GatewayCodexCredentials` (`:54-64`), `GatewayModelSnapshot` (`:67-141`), and
the union `GatewayModel` (`:144`). All frozen; JSON held as text and decoded on
access. The module docstring (`:1-7`) states that a model snapshot never holds a
secret row, encrypted credential, refresh token or legacy API key.
`GatewayCodexCredentials.value` (`:58`) is the exception that proves the rule: it
carries live access-token material, which is why credentials are a separate
call in point 2.

### A3. Gateway plugin handshake

`plugins/base.py:159-170` declares `on_gateway_startup` / `on_gateway_shutdown`,
documented as the registration point for hooks a gateway-only process consults.
`plugins/base.py:386-400` (`startup_gateway`) cleans up and re-raises, so a
required hook failure propagates before traffic is served.

### A4. Price catalog

`services/model_price_catalog.py` (1,193 lines) loads a vendored snapshot at
`services/data/model_prices.json` (approximately 560 KB) and refreshes the
upstream map in the background, merging and registering prices into litellm
(`:1-35`).

### A5. Recorded baseline

[Gateway Rust migration baseline](../../operations/gateway-migration-baseline.md),
recorded 2026-12-14. Gateway-added latency is +15–35 ms p50 per call against a
direct-to-fixture upstream; auth-and-database-only routes cost roughly 7–10 ms
at concurrency 1. Under load the recorded first failure is connection-pool
saturation in the database-bound phases, not CPU: the baseline records pool
timeouts and 503 responses from usage recording, events and queries while CPU
is well short of saturation.

### A6. The incumbent cross-process RPC

`services/runner_model_proxy.py` — module docstring `:1`; subject built from
trusted database UUIDs at `:184-187`; bounds `MAX_REQUEST_BYTES`,
`MAX_FRAME_BYTES`, `MAX_RESPONSE_BYTES`, `MAX_ACTIVE_REQUESTS`,
`MODEL_WINDOW_FRAMES` at `:27-34`; gateway-side client `_rpc` at `:646-660`
with the remaining deadline computed into the request timeout; server side at
`:190-280`, re-checking the deadline at `:270-280`; failures mapped to gateway
status codes at `:258-275`. The NATS hop itself carries no authentication.

### A7. In-repo templates for authenticating an internal hop

- `services/host_exec_gateway.py:95-118` — `mint_execution_marker`, an HS256
  audience-scoped short-TTL marker minted by the control plane and verified by
  the gateway. The same trust direction, inverted.
- `api/endpoints/result_validation.py:21-50` — `POST /api/v1/internal/result-validation`,
  `include_in_schema=False`, authenticated by an HS256 capability in
  `X-Preloop-Result-Capability` requiring `exp`, `schema_digest`, `aud` and
  `jti`, rate-limited per `jti`. The only existing internal route.
- `api/endpoints/health.py:189-213` — operator bearer token compared with
  `secrets.compare_digest`.

### A8. Network path

`helm/preloop/templates/gateway-deployment.yaml` sets
`PRELOOP_API_SERVICE_HTTP_ENDPOINT` on the gateway deployment; it is consumed
only by `services/model_runtime_resolver.py:190-205` to derive the gateway's own
public URL for agents, never to call the API.
`helm/preloop/templates/control-plane-networkpolicy.yaml` declares
`policyTypes: [Ingress]` only and admits any pod not labelled
`app: agent-execution`, so a pod labelled `component: gateway` is already
admitted. Today the gateway's only cross-process dependencies are PostgreSQL and
NATS (`docker-compose.yml`, gateway service).

### A9. Dependency inventory

`pyproject.toml` declares no `grpcio`, `protobuf`, `msgpack` or Cap'n Proto.
`requirements/runtime.txt` contains `grpcio` and `protobuf` transitively, via
`opentelemetry-exporter-otlp-proto-grpc`. No production Rust exists in the tree;
the only `Cargo.toml` files are test fixtures. Go is already an in-tree language
(`cli/go.mod`).

### A10. Authentication is not cached, and writes

`services/model_gateway_auth.py:168-172`: *"Credentials and their current
bindings are checked on every call; this is not an auth cache."*
`api/auth/jwt.py:397-399` stamps `api_key.last_used_at` and commits on every
authenticated request.

### A11. In-process caches on the request path

Kill-switch halted scopes, keyed by account, 5-second TTL with
generation-counter invalidation (`services/kill_switch.py:62`, `:73-76`,
`:131-171`). Account governance metadata, keyed by account, 30-second TTL,
write-invalidated (`services/account_governance_cache.py:21-24`). Anthropic
ingress adds seat-profile and JWKS caches
(`services/gateway_claude_seat_auth.py:64-66`, `services/gateway_idp_auth.py:63-65`).

### A12. Fail-open checks

Per-execution limits and the failure-streak check
(`services/flow_execution_limits.py:710-716`, `:1132-1134`: *"a limits read
never breaks a request"*). Operator notes (`services/operator_notes.py:745-752`,
returns an empty list on any error). Context optimization
(`services/openai_gateway.py:10364-10367`). Content policy is the counterpart:
`services/model_content_policy.py:2189-2196` raises 503
`content_policy_unavailable` on `SQLAlchemyError`, and `:2111-2113` fails closed
on a `deny` or unknown decision.

### A13. Budget enforcer fails open on unpriced models

`services/model_gateway_budget_enforcer.py:6-15` — *"A budget that cannot be
evaluated is not a budget that was exceeded… the request is allowed, its spend
counts as zero, the usage row keeps `pricing_available=false`, the caller gets
an `X-Preloop-Warning`, and an admin is paged."* The accepted risk is recorded
at `:17-23`. Code at `:467-469` and `:500-510`. Alerting never fails a request
(`:632-637`).

### A14. Budget service fails closed on unpriced hosted models

`services/model_gateway_budget.py:233-235` and `:270-272` —
`hard_limit_exceeded = True`, `enforcement_reason =
"pricing_required_for_budget_enforcement"` when `pricing_available` is false, in
the hosted trial and free-cap branches. Denial raised at `:370-372`; the gateway
schedules a price lookup so the denial is not permanent
(`services/openai_gateway.py:13548-13557`).

### A15. Authentication failure handling

`api/auth/jwt.py:1238-1254` — pool timeout re-raised as retryable overload;
every other exception swallowed, yielding `None` and a 401 at
`api/gateway_auth_dependency.py:65-71`. Fail-closed branches in
`services/model_gateway_auth.py:271-313`. Anthropic IdP fails closed on a
matched issuer (`services/gateway_idp_auth.py:880-887`: *"a matched issuer never
falls through to key auth"*).

### A16. Model allowlist

`services/model_gateway_budget.py:176-183` — *"Fail closed: an allowlist that
names neither the resolved model nor any of its spellings denies the request,
including the degenerate case where the request names no model at all."* The
guard at `:184` is `if account is not None`, so a missing account row skips the
subject-allowlist loop entirely.

### A17. Halt lookup

`services/kill_switch.py:136-139` — *"Lookup errors propagate so unavailable
halt state cannot silently permit traffic."* Hook H6 at `:155-159` is unguarded
for the same reason.

### A18. Session resolution fails open

`services/openai_gateway.py:1986-1995` catches `SQLAlchemyError` and bare
`Exception`, logs, and proceeds with no session id. The idle closer degrades the
same way (`:1783-1788`).

### A19. Credential resolution fails closed

`services/openai_gateway.py:9082-9091` maps `CredentialRefreshError` to 401, or
502 when the provider returned 5xx. `:9093-9103` raises 400 when no credential
of any accepted kind is configured; `:12196-12203` raises 404 when the model row
disappears between resolution and credential re-read.

### A20. Unguarded plugin hooks

H3 `extra_visible_ids` (`plugins/account_hooks.py:282-292`, called from
`models/crud/ai_model.py:924-926`), H4 authorizer
(`plugins/account_hooks.py:374-380`, called from
`services/model_gateway_auth.py:470-491`), H5 `extra_policies`
(`services/model_gateway_budget_enforcer.py:364-375`), and the `hosted_spend`
meter (`services/openai_gateway.py:9718-9731`) have no exception guard; a
raising hook surfaces as a 500. The entitlement hook is the exception, falling
back to the environment setting (`services/billing_enforcement.py:20-26`).

### A21. The recording pipeline

`services/openai_gateway.py:12243-12940`, roughly 30 call sites, reached through
the retry wrapper at `:12064-12166`. Ordered steps include runtime-session
resolution (`:12365`), retry attribution from prior same-fingerprint rows
(`:12402-12407`), pricing (`:12414-12430`), the ledger row and budget rollups
under one commit (`:12489-12645`), audit (`:12727-12790`), span export
(`:12792-12797`), events (`:12802-12818`), the queued search document
(`:12819-12835`), the inline session search corpus (`:12836-12852`), activity
touches (`:12853-12866`, `:12905-12913`), and the session summary refresh at
`:12867-12875`, implemented at `:12944-13044`, which issues a model call on a
1/10/20… cadence.

### A22. Database access rule

`AGENTS.md:3-4` — *"Only use the DB models defined in the preloop.models
package… Do not access the DB directly in backend code. Always use the CRUD
layer at `preloop.models.crud`."* No non-Python database writer exists in the
tree.

### A23. No idempotency today

`models/models/api_usage.py:67-69` — primary key defaults to a client-generated
`uuid.uuid4`. `models/crud/api_usage.py:604-605` and `:686` — plain
`add`/`flush`/`commit`, no conflict clause. The only double-write guard is the
in-process comparison of the last written row id across the pool-timeout retry
loop (`services/openai_gateway.py:12101`, `:12134-12146`).

A recording failure is also silent: the wrapper rolls back activity recording
and returns (`services/openai_gateway.py:12156-12159`), leaving the usage row
unwritten and `last_usage_id` unset — so the request succeeds, no
`X-Preloop-Usage-Id` header is emitted, and nothing else marks the loss.

### A24. The dedupe precedent in the same table

`models/models/api_usage.py:510-517` — a partial unique index on `account_id`
plus `meta_data->>'import_fingerprint'`, `postgresql_where` scoped to
`action_type = 'imported_usage'`, with a comment recording that concurrent
imports race past an application-level existence check under READ COMMITTED.
The gateway correlation indexes on the same table are non-unique.

### A25. The durable queue

`sync/services/event_bus.py:71-100` — JetStream stream `tasks`, subjects
`preloop.sync.tasks.*`, `retention="workqueue"`, 24-hour max age; the code
refuses to proceed if an existing stream has the wrong retention (`:81-88`).
Publisher `publish_task` at `:124-172`; `Nats-Msg-Id` dedupe at `:151-162` is
applied only to flow tasks, with a duplicate window of minutes. Consumed by
durable pull consumers in `sync/services/nats_worker.py:329-348`, running in the
separate `worker` service (`docker-compose.yml`, `command: preloop-sync worker`).

### A26. Droppable telemetry is a different path

`services/api_usage_recorder.py:1-23` — *"Usage telemetry is the least important
write in the system. It is the first thing that should be shed when the database
is under pressure."* Bounded queue, drop-and-count on full. Wired only at
`api/app.py:294-307`, inside the control-plane middleware and only for
JWT-identified traffic; the gateway ledger does not use it.

### A27. The gateway's own in-process queue

`services/gateway_usage_index_queue.py` — a process-local `queue.Queue` with a
single daemon writer thread, `put_nowait` with drop-and-count on full
(`:79-94`). Not NATS. The docstring records dropping as the correct failure for
an opt-in search corpus.

### A28. Budget rollups

`models/crud/budget.py:159-174` — `on_conflict_do_update` with
`spend_usd = spend_usd + excluded.spend_usd` over a six-column key;
`models/models/budget.py:105-117` declares it `postgresql_nulls_not_distinct`.
`models/crud/budget.py:579` derives `period_start` with `get_period_start(timestamp, p)`
where the timestamp is stamped at insert (`models/crud/api_usage.py:601`). The
commit at `models/crud/api_usage.py:686` covers the ledger row and every rollup
bucket together; `models/crud/budget.py:463-464` states the caller commits both
or rolls back both.

### A29. Deferred and aborted stream recording

`services/gateway_streaming.py:109-147` runs the deferred callback after the
final body frame, under a shielded cancel scope on a worker thread; module
docstring `:1-12` explains why post-yield code would hold the terminal frame on
the wire. Wired from the three gateway endpoints as
`on_complete=service.flush_deferred_stream_record`. Client disconnect records a
499 with partial usage (`services/openai_gateway.py:11797-11878`); an unconsumed
response records an abandoned-stream outcome (`:11980-12033`).

### A30. The usage-id header

`api/endpoints/openai_gateway.py:76-86` — *"The id of the usage row written for
the request is returned as `X-Preloop-Usage-Id` so a caller can name the exact
row the Cost page counts"*; the value is read from the service after recording
and emitted only when present.

### A31. A dedicated gateway runs no background passes

`services/service_roles.py:49-53` (`background_passes_allowed`) excludes
dedicated gateway processes; the module docstring records the reason as two
competing working sets ending in an OOMKill.

### A32. Inline session lifecycle work

The idle closer at `services/openai_gateway.py:1758-1788`, invoked at
`:1934-1943`, and the summary cadence at `:12867-12875` are not covered by A31
and run on gateway request threads today.

### A33. No trace-context propagation

No `traceparent`, W3C propagator or `opentelemetry-instrumentation-*` package
exists in the tree. Spans are emitted after the fact from the recorded usage row
(`services/otel_export.py:169-198`), and the only correlation is a per-process
session-keyed map (`:87`, `:193-194`) cleared on shutdown.

### A34. Settings plumbing

`config.py` declares `Settings(BaseSettings)` at `:375`, but the singleton is
built by `from_env()` (`:1966`), which reads roughly 500 explicit `os.getenv`
calls with hand-rolled coercion. No general settings inventory or diff test
exists; the closest precedent is the narrow field-reflection check in
`backend/tests/test_artifacts_guide_drift.py:43-50`.

### A35. The Anthropic OAuth environment lock

`services/openai_gateway.py:962` declares a process-level lock held by
`_anthropic_oauth_environment` (`:965-981`) across the entire upstream
completion call (`:993-996`), because the credential is passed through the
process environment. Every Anthropic subscription-OAuth completion in a process
is therefore serialized.

### A36. The OAuth refresh lock

`models/crud/secret_reference.py:151-162` — `SELECT … FOR UPDATE` inside a
savepoint, released by rollback when no refresh is needed and otherwise held.
`services/secret_service.py:1029-1035` records why: provider refresh tokens are
single-use, and concurrent refreshes can invalidate the whole grant. The lock is
held across the bounded provider refresh call (`:1095`, `:1215`).
