# Gateway Rust migration: cost check

Status: recorded 2026-12-20 (task 5 of the [migration plan](../architecture/gateway-migration/index.md)).
Machine-readable summary: `scripts/perf/results/gateway-rust-2026-12-20.json`.
Harness: `scripts/capacity/gateway_run.py`, with `CAPACITY_RUST=1` for the Rust topology.

## Result

**Putting Rust in front of Python saves nothing.** Each pod handles the same
number of requests for the same total CPU and memory. This holds even when
every request is a native Responses call, the one route where Rust makes the
upstream call itself.

- The Python gateway saturates its CPU at concurrency 8 in both topologies.
  Throughput stays the same: about 10.6 requests/s on the mixed workload.
- The Rust process is cheap: 2–7% of a CPU and 3–55 MiB under load, and
  2.4 MiB when idle. But it adds to Python's cost rather than replacing any
  of it.
- On the Responses-only workload, Rust made every upstream call (checked:
  116 requests gave 116 upstream Responses calls, and Rust held the upstream
  sockets). Python still used a full CPU at concurrency 8. So the upstream
  call and the streaming are not where Python spends its CPU. The cost is
  Python's own work on every request: auth, policy, budgets, usage
  recording and events, plus the handoff and record round trips.
- Paired latency on the mixed workload is within about 6 ms of Python's on
  every route. In the single Responses-only run, the streamed Responses call
  had 10 ms more added latency through Rust (32 ms against 22 ms).

So the saving needs Python out of the request path: auth, policy, budgets
and usage recording have to run in Rust (a full migration). Taking over
more routes the way Responses was taken over will not save anything,
because Python would still do the same work on each of them.

## Method

An A/B run on one machine, both topologies from one image built at
`a6209f3b5` (application) with harness `1f42ee3db`:

- A: Python only. `gateway` is the Python gateway, capped at 1 CPU / 1 GiB.
- B: Rust in front. `gateway` is `preloop-gateway` (0.5 CPU / 256 MiB), and
  `gateway-backend` is the Python gateway with A's caps, role and pool.
- Everything else as in the [T0.1 baseline](gateway-migration-baseline.md):
  the fake upstream, the tiny and 1 MiB profiles, pool 5+15 with a 2 s
  timeout, levels 1/8/32/64, `--continue-after-failure`, telemetry off.
- Runs: tiny profile, 3 runs per topology (alternating A and B; 20 s per
  level, paired n=20). The 1 MiB profile once per topology (15 s per level).
  A Responses-only workload (`--routes openai_responses_stream,openai_responses`)
  once per topology.
- "Pod" means the sum of the gateway containers: the gateway alone in A,
  `gateway` plus `gateway-backend` in B.

Host: Docker Desktop on macOS (arm64), 8 CPUs and 7.7 GiB for the Docker
VM. This is a different host from the baseline, so compare A with B here,
not with the baseline's absolute numbers.

## Numbers

Tiny profile, mixed workload (3 runs; totals and medians):

| Concurrency | A requests/s | B requests/s | A errors | B errors | A pod CPU | B pod CPU (Rust + Python) | A pod RSS | B pod RSS |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| idle | | | | | 0.1% | 0.1% (0.0 + 0.1) | 450 MiB | 452 MiB (2 + 450) |
| 1 | 5.3 | 5.2 | 0 | 0 | 38% | 40% (3 + 35) | 544 MiB | 548 MiB |
| 8 | 10.6 | 10.7 | 0 | 0 | 96% | 103% (2 + 100) | 551 MiB | 555 MiB |
| 32 | 11.1 | 10.8 | 23 | 40 | 97% | 102% (3 + 100) | 563 MiB | 571 MiB |
| 64 | 10.0 | 10.0 | 55 | 65 | 100% | 97% (2 + 95) | 569 MiB | 579 MiB |

The errors at 32 and 64 are 503s from the Python gateway's database pool in
both topologies, as in the baseline.

Responses-only workload (1 run each):

| Concurrency | A requests/s | B requests/s | A errors | B errors | A pod CPU | B pod CPU (Rust + Python) | A pod RSS | B pod RSS |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 4.2 | 4.1 | 0 | 0 | 33% | 42% (3 + 39) | 500 MiB | 507 MiB |
| 8 | 10.2 | 11.2 | 0 | 0 | 97% | 101% (1 + 99) | 510 MiB | 516 MiB |
| 32 | 11.1 | 12.0 | 18 | 7 | 78% | 102% (4 + 98) | 522 MiB | 526 MiB |
| 64 | 9.7 | 10.8 | 18 | 20 | 100% | 92% (7 + 85) | 528 MiB | 539 MiB |

B does about 10% more requests per second here. With one run each and
5-second resource samples, that is within run-to-run noise, and Python is
CPU-bound in both topologies.

1 MiB profile, mixed workload (1 run each): the same picture. Python is
CPU-bound from concurrency 1, and pod RSS reaches 858 MiB in A and 947 MiB
in B at 64 (Rust 55 MiB of that).

Paired added latency, p50, Python-only and Rust-in-front (tiny, 3-run
medians, ms): chat stream 45 / 41, chat 56 / 55, Responses stream 34 / 32,
Responses 55 / 53, embeddings 56 / 50, Anthropic stream 58 / 56,
Anthropic 67 / 63, count_tokens 11 / 11, Gemini 60 / 60,
Gemini stream 44 / 49.

## Caveats

- Docker Desktop samples CPU and memory about every 5 s, so a 20 s stage has
  about 4 samples. Treat per-stage means as directional.
- The 1 MiB and Responses-only profiles were run once per topology.
- During a Responses-only run, the fake upstream also received about one chat
  completions call per nine Responses calls from the Python gateway. These
  are side calls the workload doesn't send. They were seen in topology B and
  not investigated further.

## Reproduce

```bash
export PRELOOP_DISABLE_TELEMETRY=true CAPACITY_POOL_SIZE=5 CAPACITY_MAX_OVERFLOW=15
scripts/capacity/lab.sh up          # A; add CAPACITY_RUST=1 for B
scripts/capacity/lab.sh gateway-run --levels 1,8,32,64 --seconds 20 \
  --paired-n 20 --paired-warmup 2 --continue-after-failure
scripts/capacity/lab.sh down
```

Pass `CAPACITY_RUST=1` to every `lab.sh` call of a B run. The 1 MiB profile
and the summarizer command are the same as in the
[baseline](gateway-migration-baseline.md).
