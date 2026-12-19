# Streaming relay semantics (T2.4)

Status: library delivered 2026-12-18; no route uses it until T3.x.
Code: `rust/crates/gateway-relay/` (`sse.rs`, `relay.rs`). Plan: [index](index.md) T2.4 and §6.1.

Each row ties a behavior of the Python gateway to the Rust test that holds it.

| Python behavior | Source | Rust test |
|---|---|---|
| Records end at a blank line; `\r\n` accepted; comments, `id:` and `retry:` dropped; one leading space stripped; multi-line `data:` joined; a record with no data yields nothing; an unterminated last record is delivered | `backend/tests/gateway_golden/sse.py::parse_sse` | `sse::tests::*` |
| Every recorded client stream parses to the same frames however the bytes are chunked | the 41 streams in `gateway_golden` | `tests/sse_corpus.rs` (every byte offset, one byte at a time) |
| Bytes reach the client unchanged, keepalives included | passthrough fidelity, matrix `S*` | `relay::tests::bytes_are_forwarded_verbatim_and_frames_observed` |
| Bookkeeping runs after the final body frame | `GatewayStreamingResponse` | `relay::tests::bookkeeping_runs_after_the_client_channel_closes` |
| A client that hangs up stops the read and is reported once | `close_and_record` | `relay::tests::client_disconnect_stops_reading_and_reports_once` |
| An upstream fault after output is not replayed; the caller writes the error event | corpus slice 8 | `relay::tests::upstream_failure_hands_the_channel_back_open` |
| Memory per stream is bounded | T2.4 exit | `relay::tests::memory_is_bounded_by_channel_depth` (no more than channel depth + 2 chunks ahead of a slow client) |
| ttfb, ttlb and the eos gap | `scripts/capacity/gateway_run.py` | `relay::tests::timings_follow_the_clock` (paused clock) |

## Decisions

- The relay forwards the bytes it was given and parses a copy for the observer. A parse failure (an oversized record, bad UTF-8) stops observation, sets `Metrics::observation_failed` and never changes the client's stream. The default record bound is 4 MiB.
- Terminal detection is `[DONE]` or an event named `message_stop`. Dialect-specific terminals (`response.completed` on a native Responses stream) are the observer's to act on.
- `eos_gap` is the time from the terminal frame being accepted by the client side to bookkeeping starting. It measures the gateway's own delay; whether uvicorn flushes the last frame promptly is the lab's measurement.

## Load and soak

`gateway-relay/tests/load.rs` runs the relay against scripted sources and clients. Memory is accounted rather than sampled (a counting allocator needs `unsafe`, which the workspace forbids): a gauge adds the bytes a source hands over and subtracts the bytes the client takes, so its peak is the most the relay and its channel held. The bound is `(channel depth + 2) * chunk size`: the queued chunks, the one being sent and the one just read.

| Scenario | What it shows |
| --- | --- |
| 1,000,000 frames to a fast client | peak within the bound; every frame observed; all bytes delivered |
| 100, 1,000, 10,000 chunks | peak does not grow with stream length |
| Client sleeps 10 ms per chunk | the upstream is paced to the client; peak within the bound |
| Client holds the channel and never reads, for two virtual hours | the source made no more than depth + 2 chunks and was not polled again; dropping the client then reports one disconnect and drops the source |
| Client leaves at 60 random points | one disconnect, no completion, source dropped, no more than the point + depth + 2 chunks made |
| Upstream silent for six virtual hours | nothing held; the stream resumes and completes |
| Client leaves during a silent upstream | acted on when the outstanding pull returns, as Python does (see below) |
| 16 MiB unterminated record, 1 MiB limit | observation stops, all bytes still forwarded, peak within one chunk's bound; a neighbouring stream is unaffected |
| 1,000 mixed streams (fast, slow, leaving) | all finish; peak within the summed bound; counts exact |

The ten-million-frame soak is `#[ignore]` (about 1.5 s in release): `cargo test -p gateway-relay --release --test load -- --ignored`.

Matching Python, not improving on it: `GatewayStreamingResponse` pulls its sync body iterator on a worker thread and drains the in-flight pull before cleanup, so a client that leaves while the upstream is silent is acted on only when that pull returns. The relay does the same (it reports the disconnect at its next send), and the scenario pins it. A relay that raced the client's departure against the upstream would release the provider connection sooner than Python does; that is a deliberate non-goal for a drop-in. For the same reason there is no idle timeout.

## Not covered here

- The corpus holds client-facing frames, not raw upstream bytes, so this proves the parser reads what the gateway writes. Provider-to-client translation is T3.x.
- No idle or total timeout yet: those belong with the provider transports (T2.5, T3.x). The load scenarios pin the current behaviour (a silent upstream is waited on indefinitely) so adding one is a visible change.
- The parser's own buffer is bounded by the record limit and checked through the oversize scenarios, not measured byte by byte.
