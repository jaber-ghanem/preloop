# Gateway golden wire corpus (T0.3)

Status: T0.3a complete (harness + OpenAI slice, 2026-12-15); T0.3b open (remaining families).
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
  "client_request":    { ... },          // method, path, headers, body
  "upstream_exchange": { "requests": [ ... ] },   // what the gateway forwarded
  "gateway_response":  { "status": 200, "headers": { ... },
                         "body": { ... } },       // or "sse_frames"
  "db_effects":        { "api_usage": [ ... ], "runtime_session": [ ... ] }
}
```

Replay asserts on `upstream_exchange`, `gateway_response` and `db_effects`.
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
| `<credential:…>` | Credential material the gateway forwarded upstream |

Timestamp and duration detection is key-driven, not value-driven, so token
counts and other meaningful integers survive untouched.

Two consecutive recordings must produce byte-identical files. If they do not,
normalization is incomplete — that is the check that first caught
`error.request_id`, which the gateway writes as dashless 32-hex text that no
UUID-shaped rule matches.

### No credential material, ever

The recorder masks credentials at capture time, and
`test_no_fixture_contains_credential_material` asserts the result rather than
trusting it. Which credential the gateway chose stays visible as a
placeholder, because that is contract (matrix `A9` records it as
`upstream_credential_type`); the material does not. Sample data follows the
repository convention in `AGENTS.md`: synthetic ids, `example.com`,
placeholder names.

## Coverage and the burn-down

The matrix reserves **345** `gf.*` ids. T0.3 records **12** — the OpenAI
vertical slice — and defers the rest.

`test_corpus_coverage.py` enforces the accounting:

1. No fixture claims an id the matrix never reserved.
2. Every reserved id is recorded **or** listed in `pending.toml` with a reason
   and the follow-up task that will record it.
3. Recording an id removes it from `pending.toml`; the list may not grow.

Rule 3 is the point. Without it "345 reserved, 12 recorded" decays into a
number nobody tracks. With it, every new matrix row must arrive with its
recording, and the backlog only moves one way. The deferrals group as:

| Follow-up | Deferred ids | Blocker |
|---|---:|---|
| T2.2 | 47 | Config, deployment and health contracts, proved by the config diff rather than the wire corpus |
| T4.1 | 38 | Model resolution, authorization and credential-variant fixtures |
| T3.5 | 29 | Anthropic family, plus seat / IdP / trusted-upstream credentials |
| T4.9 | 27 | Requires the proprietary plugin package or a stub plugin harness |
| T3.3 | 25 | Remaining provider adapters (OpenRouter, Bedrock, Azure, Alibaba) |
| T4.4 | 22 | Content policy, tool stripping, context optimization, operator notes |
| T3.2 | 20 | Responses transcode and native passthrough branches |
| T4.7 | 19 | Search indexing, events, audit and activity side effects |
| T3.6 | 18 | Gemini translation family |
| T4.6 | 17 | Remaining accounting and pricing variants |
| T3.8 / T3.9 | 19 | Codex ChatGPT OAuth, and a WebSocket upstream fake |
| others | 52 | See `pending.toml` |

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
- **The capacity lab is not a recorder.** It is payload-free by policy, with a
  test enforcing that artifacts carry no headers or bodies. Recording bytes
  there would reverse a deliberate design invariant, which is why this corpus
  is recorded in-process instead.

## Adding a fixture

1. Reserve the id in [the matrix](matrix.md) if it is not already there.
2. Add a `FixtureCase` to `backend/tests/gateway_golden/cases.py` naming the
   matrix rows it proves and scripting the upstream's replies.
3. Record with `PRELOOP_RECORD_GATEWAY_GOLDEN=1`, then **read the generated
   file** — it is the artifact under review, not the case definition.
4. Remove the id from `pending.toml`.
5. Re-record a second time and confirm the file is unchanged.
