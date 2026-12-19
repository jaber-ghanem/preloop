# Gateway Rust migration baseline

Status: Recorded 2026-12-14 for revision `c0c1226e6bbc6672943135735f6b7aaaa2e8d04c` (T0.1).
Machine-readable summary: `scripts/perf/results/gateway-baseline-2026-12-14.json`
Harness: `scripts/capacity/gateway_run.py`

This is the frozen reference for comparing the Rust gateway against the Python gateway. It covers the **dedicated gateway process only** (`PRELOOP_SERVICE_ROLE=gateway`), the replacement scope confirmed in [the migration plan](../architecture/gateway-migration/index.md). Control-plane/API roles and single-process `all` mode are not part of the Rust replacement target and are not baselined here.

## Method

- **No provider keys / no paid traffic.** The upstream is the deterministic local fixture (`scripts/capacity/fake.py`) inside the disposable Compose lab (`scripts/capacity/compose.yaml`, isolated internal network). The fixture implements OpenAI Chat Completions, Responses, Embeddings, Anthropic Messages/count_tokens and the OpenAI-chat upstream used by Gemini translation.
- **Topology / caps:** gateway container limited to `1 CPU` / `1 GiB`; API `1 CPU` / `1 GiB`; fake `384 MiB`; PostgreSQL `512 MiB`; NATS `128 MiB`; load driver `512 MiB`. Host: Linux, 16 logical CPUs, 29 GiB RAM, Docker 28.3.3.
- **Telemetry disabled:** `PRELOOP_DISABLE_TELEMETRY=true` in the process env, request header and Compose environment.
- **Tiny-payload profile (primary):** upstream model delay 100 ms, token delay 5 ms/token, 16 output tokens (`FAKE_CONTENT_CHARS=0`). Config matches the existing capacity lab defaults.
- **Large-payload profile:** 1 MiB response content (`FAKE_CONTENT_CHARS=1048576`), 64 chunks, zero model/token delay, 64 output tokens. Probes response-memory scaling and near-limit behavior.
- **Database pools:** primary runs use the Helm gateway pool defaults `DATABASE_POOL_SIZE=5`, `DATABASE_MAX_OVERFLOW=15`; a separate comparison run uses the capacity lab default `4`/`4` (ceiling 8). `DATABASE_POOL_TIMEOUT=2`.
- **Paired latency:** sequential direct-to-fake (`fake:9000`) vs through-gateway (`gateway:8000`), same request shape where the protocol maps to an upstream; 2 warmups + 20 measured per operation, 3 repeated runs for tiny profile. Direct Gemini uses the translated OpenAI-chat upstream shape, so its delta includes gateway translation work.
- **Concurrent load:** closed-loop actors per concurrency level `1, 8, 32, 64`, each cycling a fixed mixed workload over all routes (OpenAI chat/responses streaming and non-streaming, embeddings, Anthropic messages streaming/non-streaming + count_tokens, Gemini generate/stream, model listing). 20 s per level for tiny (3 repeats), 15 s per level for large (1 run); all levels run even after a threshold breach (`--continue-after-failure`) so the first-breach bracket is recorded.
- **Resources:** `scripts/capacity/collect.py` samples Docker CPU/memory/PIDs every 5 s; `gateway_run.py` samples gateway/API health (DB pool, usage queue) every 2 s. Per-stage resource values are mapped from stage request timestamps.
- **Artifacts:** raw artifact directories live under `scripts/capacity/artifacts/` (gitignored). The checked-in JSON contains the aggregated payload-free summary; named artifact IDs are listed in `runs` inside each label.

## Headline results (tiny profile, 3-run medians, production-like 5+15 pool)

### Idle and container sizing

| Metric (gateway container) | Value |
|---|---:|
| Idle RSS | **455.6 MiB** (range ~455.6–455.7) |
| Idle CPU (between stages) | ~14.8% |
| Idle process count | 22 PIDs |
| Max RSS during tiny load | 582.4 MiB (concurrency 64) |
| Max RSS during 1 MiB payload load | **1011.0 MiB** (concurrency 64; 1 GiB limit) |
| CPU at concurrency 8 | **~100% of 1 vCPU** (saturated) |

### Paired overhead vs direct-to-fake (median of 3 runs, ms)

| Operation | Gateway p50 | Gateway TTFB p50 | Gateway stream tail p50 | Gateway EOS gap p50 | Added p50 vs direct | Added TTFB p50 | Added tail p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `openai_chat_stream` | 203.5 | 124.1 | 79.2 | 4.6 | **+20.2** | +17.5 | +2.6 |
| `openai_chat` | 131.3 | — | — | — | **+30.1** | — | — |
| `openai_responses_stream` | 197.6 | 117.5 | 80.0 | 0.1 | **+14.6** | +15.7 | −1.2 |
| `openai_responses` | 129.3 | — | — | — | **+28.1** | — | — |
| `embeddings` | 129.8 | — | — | — | **+28.6** | — | — |
| `anthropic_stream` | 208.3 | 125.3 | 83.0 | 8.4 | **+24.1** | +23.5 | +0.9 |
| `anthropic` | 136.7 | — | — | — | **+35.5** | — | — |
| `anthropic_count_tokens` | 6.8 | — | — | — | **+6.3** | — | — |
| `gemini_generate` | 132.7 | — | — | — | **+31.4** | — | — |
| `gemini_stream` | 203.1 | 124.3 | 78.3 | 4.1 | **+19.4** | +17.8 | +1.7 |

Reading: gateway-added latency at concurrency 1 is roughly 15–35 ms per call, with streaming tail ~1–3 ms and EOS-gap ~4 ms (Anthropic ~8 ms) once the upstream content ends. The tiny upstream itself contributes ~100 ms model delay + ~80 ms token pacing, so gateway overhead is measured as the paired delta.

### Concurrent load (tiny profile, 3-run medians/aggregates)

| Concurrency | Total attempts (3 runs) | Total errors | Aggregate rate | Gateway CPU mean/max | Gateway RSS mean/max | openai_chat_stream p50/p95 | openai_responses_stream p50/p95 | anthropic_stream p50/p95 | gemini_stream p50/p95 | embeddings p50/p95 | non-stream chat p50/p95 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 396 | 0 | 6.5/s | 23.3% / 40.8% | 552 / 553 MiB | 205.5 / 215.4 | 194.7 / 200.4 | 206.3 / 208.1 | 199.9 / 201.6 | 141.6 / 273.0 | 157.6 / 278.1 |
| 8 | 1796 | 0 | 29.6/s | **99.6% / 101.3%** | 564 / 567 MiB | 307.0 / 368.0 | 244.9 / 309.4 | 284.6 / 355.0 | 262.3 / 344.5 | 288.9 / 510.2 | 333.2 / 572.7 |
| 32 | 1761 | 13 | 28.8/s | 101.1% / 101.6% | 576 / 578 MiB | 930.3 / 1715.0 | 855.8 / 1514.9 | 959.9 / 1682.1 | 870.3 / 1733.0 | 1199.4 / 2278.8 | 1293.4 / 2369.0 |
| 64 | 1832 | 1 | 27.5/s | 101.3% / 101.5% | 581 / 582 MiB | 3129.6 / 4437.1 | 3013.0 / 3930.2 | 3391.9 / 4246.7 | 2999.3 / 3829.1 | 1703.4 / 2962.3 | 1826.3 / 3185.0 |

Observed first-breach behavior (tiny, 5+15 pool):
- 1 vCPU saturates at **concurrency 8** (`~100%` CPU); throughput plateaus (~28–30 ops/s aggregate across 11 operations) while tail latency grows with concurrency.
- Errors are sparse at 32/64 (13 at 32 across 3 runs; 1 `upstream_stream_error` at 64). Gateway health telemetry shows the gateway **DB pool saturated in 17/41 samples**; server logs show `Database pool exhausted: error_type=TimeoutError` and 503 responses from DB-bound phases (usage recording/events/queries). This is a DB-pool effect, not an upstream failure.
- `openai_models` p50 rises from ~10 ms (conc 1) to ~67 ms (8), ~420 ms (32), ~804 ms (64); `anthropic_count_tokens` from ~8 ms to ~862 ms at 64 — both illustrate CPU/DB queueing, not provider latency.
- `eos_gap` stays ~4 ms at conc 1 and grows to ~90–290 ms at 64 (Anthropic ~289 ms), with stream tail ~1.5–2.0 s at 64 as the Python process queues SSE work.

### Large-payload profile (1 MiB response content, 1 run)

| Concurrency | Attempts | Errors | Gateway CPU mean/max | Gateway RSS mean/max | Notes |
|---:|---:|---:|---:|---:|---|
| 1 | 70 | 0 | 70.0% / 99.0% | 542 / 590 MiB | single request near CPU burst; non-stream p50 ~343–416 ms |
| 8 | 79 | 0 | 99.7% / 101.1% | 644 / 669 MiB | RSS +~190 MiB over idle |
| 32 | 120 | 25 | 101.0% / 101.5% | **889 / 956 MiB** | 503s/timeouts appear; history ~5.9 ops/s aggregate |
| 64 | 144 | 11 | 100.5% / 101.1% | **946 / 1011 MiB** | approaches 1 GiB limit; stream p50 11–20 s |

Large-payload streaming p50 at concurrency 64: `openai_chat_stream` 20.5 s (tail 16.2 s), `anthropic_stream` 18.8 s (tail 15.9 s), `gemini_stream` 17.8 s (tail 14.8 s). Non-stream p50 ~5–7.4 s. This profile is memory-heavy mainly because Python parses/holds 1 MiB request/response bodies and multiple derived payload copies per call; it is the clearest Rust opportunity alongside per-stream CPU.

### Lab-default DB pool comparison (4+4, 1 run)

With the capacity lab default pool (ceiling 8 connections vs Helm-like 20), behavior degrades much earlier:
- Concurrency 1/8: 0 errors; conc 8 saturates CPU at ~100.7% mean, ~30.7 ops/s.
- Concurrency 32: **208/376 errors** (all `http_503` / interrupted streams), gateway CPU drops to ~25.9% mean as requests fail fast on DB pool timeout; health samples saturated 34/58 times.
- Concurrency 64: **265/402 errors**, ~19% CPU mean; p50 streaming 9–12 s and tail 6.6–7.0 s for completed requests.

This shows the current Python gateway's capacity at high concurrency is gated by DB connection acquisition/pool timeout even when CPU is not saturated. Rust comparison runs should keep both pool configs explicit: primary comparison uses Helm gateway pool 5+15; preserving the lab default 4+4 reproduces this baseline.

## Caveats and interpretation

- This is a local synthetic workload; absolute model latencies are not provider latencies. Compare **paired deltas** and **relative resource/latency curves** for Python vs Rust under the same fixture/caps.
- The fake fixture itself runs in Python with its own memory/CPU caps; at high concurrency (especially 32/64 and large payloads) verify the `preloop-capacity-fake-1` and `preloop-capacity-load-*` rows in the JSON to distinguish injector limits from gateway limits. For the primary tiny runs the fake stayed below ~100% of its 384 MiB / host CPU.
- Per-stage Docker samples are every ~5 s; a 20 s stage has ~4 samples. Treat CPU/RSS means as directional and use the JSON's `stage_resources_median` + raw artifacts on the measurement host for tighter bounds.
- Image IDs rebuild per run (Docker image metadata changes even at the same source revision); each run's ID is recorded in its artifact `images.json` and checked-in JSON `runs`. Application source revision for all runs is `c0c1226e6bbc6672943135735f6b7aaaa2e8d04c`; harness changes in this PR are test-only.
- Gateway logs during high concurrency include expected pool-saturation warnings and occasional `Skipped gateway usage recording after TimeoutError`; those are captured in `services.log` in each artifact directory and are part of the observed Python baseline behavior.

## Reproduce

Tiny profile (primary comparison protocol):

```bash
export PRELOOP_DISABLE_TELEMETRY=true
scripts/capacity/lab.sh down
CAPACITY_POOL_SIZE=5 CAPACITY_MAX_OVERFLOW=15 scripts/capacity/lab.sh up
CAPACITY_POOL_SIZE=5 CAPACITY_MAX_OVERFLOW=15 \
  scripts/capacity/lab.sh gateway-run \
    --levels 1,8,32,64 --seconds 20 --paired-n 20 --paired-warmup 2 \
    --continue-after-failure
```

Large-payload profile:

```bash
CAPACITY_POOL_SIZE=5 CAPACITY_MAX_OVERFLOW=15 \
FAKE_CONTENT_CHARS=1048576 FAKE_TOKEN_DELAY_MS=0 FAKE_MODEL_DELAY_MS=0 FAKE_OUTPUT_TOKENS=64 \
  scripts/capacity/lab.sh up
CAPACITY_POOL_SIZE=5 CAPACITY_MAX_OVERFLOW=15 \
  scripts/capacity/lab.sh gateway-run \
    --mode load --levels 1,8,32,64 --seconds 15 --continue-after-failure
```

Lab-default pool comparison: run `scripts/capacity/lab.sh up` and `gateway-run` without the `CAPACITY_POOL_SIZE` / `CAPACITY_MAX_OVERFLOW` exports.

Summarize artifacts into the checked-in JSON:

```bash
python3 scripts/perf/summarize_gateway_baseline.py \
  --label tiny-prod-pool=<artifact1>,<artifact2>,<artifact3> \
  --label tiny-lab-default-pool=<artifact> \
  --label large-payload-prod-pool=<artifact> \
  --output scripts/perf/results/gateway-baseline-2026-12-14.json
```

For the Rust comparison (Phase 5), keep the same container caps, fake fixture, pool settings, stage durations and workload list, then compare paired deltas, per-stage CPU/RSS, max error-free concurrency, and the 1 MiB RSS curve against this baseline. Task-specific acceptance thresholds are set by the migration team; this file fixes the reference numbers.
