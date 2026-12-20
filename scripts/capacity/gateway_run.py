#!/usr/bin/env python3
"""Gateway-only baseline workloads for the disposable capacity stack.

Runs a deterministic, provider-free baseline against the dedicated gateway
process (`PRELOOP_SERVICE_ROLE=gateway`). Two measurements share one harness:

* ``paired`` — sequential direct-to-fake vs through-gateway series for each
  route, isolating the gateway's added latency (TTFB, stream tail, EOS gap).
* ``load`` — closed-loop concurrent stages (for example 1, 8, 32, 64) over a
  mixed route workload, recording per-operation latency/errors plus sampled
  health and Docker resource evidence via ``collect.py``.

The fixture is local-only; the driver rejects non-stack URLs and never
contacts a paid provider.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import time
from collections import Counter
from pathlib import Path
from typing import Any, TextIO

os.environ["PRELOOP_DISABLE_TELEMETRY"] = "true"

import httpx

from scripts.capacity import run as capacity_run

WorkloadError = capacity_run.WorkloadError

OPENAI_MODEL = "openai/capacity-model"
ANTHROPIC_MODEL = "anthropic/capacity-claude"
GEMINI_MODEL = "google/gemini-capacity"
GEMINI_MODEL_PATH = "google%2Fgemini-capacity"


class Recorder:
    """Keep bounded per-stage samples and write payload-free request rows."""

    def __init__(
        self, output: TextIO, stage: int, maximum: int, phase: str = "load"
    ) -> None:
        self.output = output
        self.stage = stage
        self.phase = phase
        self.maximum = maximum
        self.started = 0
        self.samples: list[dict[str, Any]] = []

    def reserve(self) -> bool:
        if self.started >= self.maximum:
            return False
        self.started += 1
        return True

    def record(
        self, operation: str, started: float, error: str | None = None, **extra: Any
    ) -> None:
        sample = {
            "stage": self.stage,
            "phase": self.phase,
            "timestamp": time.time(),
            "operation": operation,
            "ms": round((time.perf_counter() - started) * 1000, 3),
            "ok": error is None,
            "error": error,
            **extra,
        }
        self.samples.append(sample)
        self.output.write(json.dumps(sample) + "\n")


def percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(quantile * len(ordered)) - 1)], 3)


def summarize_operation(samples: list[dict[str, Any]]) -> dict[str, Any]:
    success = [s for s in samples if s["ok"]]
    errors = [s for s in samples if not s["ok"]]
    latency = [s["ms"] for s in success]

    def series(key: str) -> list[float]:
        return [s[key] for s in success if isinstance(s.get(key), (int, float))]

    tail = [
        s["ttlb_ms"] - s["ttfb_ms"]
        for s in success
        if isinstance(s.get("ttlb_ms"), (int, float))
        and isinstance(s.get("ttfb_ms"), (int, float))
    ]
    return {
        "attempts": len(samples),
        "successes": len(success),
        "errors": len(errors),
        "errors_by_kind": dict(Counter(s["error"] for s in errors)),
        "error_rate": (len(errors) / len(samples)) if samples else 0.0,
        "p50_ms": percentile(latency, 0.50),
        "p95_ms": percentile(latency, 0.95),
        "p99_ms": percentile(latency, 0.99),
        "ttfb_p50_ms": percentile(series("ttfb_ms"), 0.50),
        "ttfb_p95_ms": percentile(series("ttfb_ms"), 0.95),
        "ttlb_p50_ms": percentile(series("ttlb_ms"), 0.50),
        "ttlb_p95_ms": percentile(series("ttlb_ms"), 0.95),
        "eos_gap_p50_ms": percentile(series("eos_gap_ms"), 0.50),
        "eos_gap_p95_ms": percentile(series("eos_gap_ms"), 0.95),
        "stream_tail_p50_ms": percentile(tail, 0.50),
        "stream_tail_p95_ms": percentile(tail, 0.95),
        "mean_bytes": (
            round(sum(s.get("bytes", 0) for s in success) / len(success), 1)
            if success
            else None
        ),
    }


def summarize_stage(
    samples: list[dict[str, Any]], elapsed: float, concurrency: int
) -> dict[str, Any]:
    operations = {
        name: summarize_operation(
            [sample for sample in samples if sample["operation"] == name]
        )
        for name in sorted({sample["operation"] for sample in samples})
    }
    for stats in operations.values():
        stats["attempts_per_second"] = round(stats["attempts"] / elapsed, 3)
        stats["successes_per_second"] = round(stats["successes"] / elapsed, 3)
    return {
        "concurrency": concurrency,
        "elapsed_seconds": round(elapsed, 3),
        "operations": operations,
    }


def breaches(
    summary: dict[str, Any], max_error_rate: float, max_p95_ms: float
) -> list[str]:
    failures = []
    for name, stats in summary["operations"].items():
        if stats["attempts"] and stats["error_rate"] > max_error_rate:
            failures.append(f"{name}:error_rate")
        if stats["p95_ms"] is not None and stats["p95_ms"] > max_p95_ms:
            failures.append(f"{name}:p95")
    return failures


async def checked(
    client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
) -> Any:
    response = await client.request(method, url, **kwargs)
    response.raise_for_status()
    return response.json()


async def seed_extra_models(
    client: httpx.AsyncClient, api: str, fake: str, login: dict[str, str]
) -> None:
    auth = await checked(client, "POST", api + "/api/v1/auth/token/json", json=login)
    headers = {"Authorization": "Bearer " + auth["access_token"]}
    await checked(
        client,
        "POST",
        api + "/api/v1/ai-models",
        headers=headers,
        json={
            "name": "Capacity Anthropic fixture",
            "provider_name": "anthropic",
            "model_identifier": "claude-capacity",
            "api_endpoint": fake,
            "api_key": "example-key-capacity-anthropic",
            "is_default": False,
            "meta_data": {
                "gateway": {
                    "enabled": True,
                    "model_alias": ANTHROPIC_MODEL,
                }
            },
        },
    )
    await checked(
        client,
        "POST",
        api + "/api/v1/ai-models",
        headers=headers,
        json={
            "name": "Capacity Gemini fixture",
            "provider_name": "openai",
            "model_identifier": "capacity-model",
            "api_endpoint": fake + "/v1",
            "api_key": "example-key-capacity-gemini",
            "is_default": False,
            "meta_data": {
                "gateway": {
                    "enabled": True,
                    "model_alias": GEMINI_MODEL,
                    "responses_api": "transcode",
                }
            },
        },
    )


OPERATION_NAMES = (
    "openai_chat_stream",
    "openai_chat",
    "openai_responses_stream",
    "openai_responses",
    "embeddings",
    "anthropic_stream",
    "anthropic",
    "anthropic_count_tokens",
    "gemini_generate",
    "gemini_stream",
    "openai_models",
)


def request_for(
    operation: str, *, gateway: bool
) -> tuple[str, str, dict[str, Any], dict[str, str]]:
    """Return (method, path, json-body, extra-headers) for one operation."""
    if operation == "openai_chat_stream":
        return (
            "POST",
            "/openai/v1/chat/completions",
            {
                "model": OPENAI_MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": "Return the deterministic fixture reply.",
                    }
                ],
                "stream": True,
                "stream_options": {"include_usage": True},
                "max_tokens": 64,
            },
            {},
        )
    if operation == "openai_chat":
        return (
            "POST",
            "/openai/v1/chat/completions",
            {
                "model": OPENAI_MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": "Return the deterministic fixture reply.",
                    }
                ],
                "max_tokens": 64,
            },
            {},
        )
    if operation == "openai_responses_stream":
        return (
            "POST",
            "/openai/v1/responses",
            {
                "model": OPENAI_MODEL,
                "input": "Return the deterministic fixture reply.",
                "stream": True,
            },
            {},
        )
    if operation == "openai_responses":
        return (
            "POST",
            "/openai/v1/responses",
            {
                "model": OPENAI_MODEL,
                "input": "Return the deterministic fixture reply.",
            },
            {},
        )
    if operation == "embeddings":
        return (
            "POST",
            "/openai/v1/embeddings",
            {"model": OPENAI_MODEL, "input": "deterministic fixture input"},
            {},
        )
    if operation in {"anthropic_stream", "anthropic"}:
        return (
            "POST",
            "/anthropic/v1/messages",
            {
                "model": ANTHROPIC_MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": "Return the deterministic fixture reply.",
                    }
                ],
                "max_tokens": 64,
                "stream": operation.endswith("_stream"),
            },
            {"anthropic-version": "2023-06-01"},
        )
    if operation == "anthropic_count_tokens":
        return (
            "POST",
            "/anthropic/v1/messages/count_tokens",
            {
                "model": ANTHROPIC_MODEL,
                "messages": [
                    {"role": "user", "content": "deterministic fixture input"}
                ],
            },
            {"anthropic-version": "2023-06-01"},
        )
    if operation in {"gemini_generate", "gemini_stream"}:
        suffix = (
            "streamGenerateContent?alt=sse"
            if operation == "gemini_stream"
            else "generateContent"
        )
        return (
            "POST",
            f"/gemini/v1beta/models/{GEMINI_MODEL_PATH}:{suffix}",
            {
                "contents": [
                    {"parts": [{"text": "Return the deterministic fixture reply."}]}
                ]
            },
            {"x-goog-api-key": "gateway-key"},
        )
    if operation == "openai_models":
        return ("GET", "/openai/v1/models", {}, {})
    raise ValueError(f"unknown operation: {operation}")


def direct_request_for(
    operation: str,
) -> tuple[str, str, dict[str, Any], dict[str, str]]:
    """Map a gateway operation to the same request against the fake upstream."""
    if operation in {"gemini_generate", "gemini_stream"}:
        return (
            "POST",
            "/v1/chat/completions",
            {
                "model": "capacity-model",
                "messages": [
                    {
                        "role": "user",
                        "content": "Return the deterministic fixture reply.",
                    }
                ],
                "stream": operation == "gemini_stream",
                "max_tokens": 64,
            },
            {},
        )
    mapping = {
        "openai_chat_stream": "/v1/chat/completions",
        "openai_chat": "/v1/chat/completions",
        "openai_responses_stream": "/v1/responses",
        "openai_responses": "/v1/responses",
        "embeddings": "/v1/embeddings",
        "anthropic_stream": "/v1/messages",
        "anthropic": "/v1/messages",
        "anthropic_count_tokens": "/v1/messages/count_tokens",
    }
    method, _, body, headers = request_for(operation, gateway=False)
    path = mapping.get(operation)
    if path is None:
        raise ValueError("openai_models has no direct upstream equivalent")
    payload = json.loads(json.dumps(body))
    payload["model"] = (
        "claude-capacity" if operation.startswith("anthropic") else "capacity-model"
    )
    if operation in {"openai_chat_stream", "openai_chat"}:
        payload.pop("stream_options", None)
    return method, path, payload, headers


async def call_stream(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    operation: str,
) -> dict[str, Any]:
    started = time.perf_counter()
    ttfb = None
    first_content = None
    last_content = None
    eos = None
    events = 0
    total_bytes = 0
    content_chars = 0
    saw_content = False
    terminal_types = {"response.completed", "response.incomplete", "response.failed"}
    async with client.stream("POST", url, headers=headers, json=body) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            total_bytes += len(line.encode("utf-8")) + 1
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            now = time.perf_counter()
            if ttfb is None:
                ttfb = now - started
            events += 1
            if data == "[DONE]":
                eos = now - started
                break
            try:
                parsed = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            if "error" in parsed and operation != "openai_responses_stream":
                raise WorkloadError("upstream_stream_error")
            text = ""
            done = False
            if operation.startswith("anthropic"):
                if parsed.get("type") == "message_stop":
                    done = True
                delta = parsed.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("text"), str):
                    text = delta["text"]
            elif operation.startswith("openai_responses"):
                event_type = parsed.get("type")
                if event_type in terminal_types:
                    done = True
                delta = parsed.get("delta")
                if event_type == "response.output_text.delta" and isinstance(
                    delta, str
                ):
                    text = delta
            elif operation == "gemini_stream":
                candidates = parsed.get("candidates") or []
                if candidates and isinstance(candidates[0], dict):
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    text = "".join(
                        part.get("text", "") for part in parts if isinstance(part, dict)
                    )
                    if candidates[0].get("finishReason"):
                        done = True
            else:
                choices = parsed.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        text = delta["content"]
            if text:
                content_chars += len(text)
                saw_content = True
                if first_content is None:
                    first_content = now - started
                last_content = now - started
            if done:
                eos = now - started
                break
    if operation == "gemini_stream" and eos is None and saw_content:
        eos = time.perf_counter() - started
    if eos is None or not saw_content:
        raise WorkloadError("incomplete_stream")
    gap_from = last_content if last_content is not None else ttfb
    return {
        "ttfb_ms": round(ttfb * 1000, 3) if ttfb is not None else None,
        "first_content_ms": round(first_content * 1000, 3)
        if first_content is not None
        else None,
        "last_content_ms": round(last_content * 1000, 3)
        if last_content is not None
        else None,
        "ttlb_ms": round(eos * 1000, 3),
        "eos_gap_ms": round((eos - gap_from) * 1000, 3)
        if gap_from is not None
        else None,
        "events": events,
        "bytes": total_bytes,
        "content_chars": content_chars,
    }


async def call_non_stream(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    operation: str,
) -> dict[str, Any]:
    started = time.perf_counter()
    response = await client.request("POST", url, headers=headers, json=body)
    response.raise_for_status()
    payload = response.json()
    elapsed = time.perf_counter() - started
    if "error" in payload:
        raise WorkloadError("upstream_error_body")
    if operation == "openai_chat":
        choices = payload.get("choices") or []
        if not choices:
            raise WorkloadError("missing_chat_choices")
    elif operation == "openai_responses":
        if not isinstance(payload.get("output"), list):
            raise WorkloadError("missing_response_output")
    elif operation == "embeddings":
        if not isinstance(payload.get("data"), list):
            raise WorkloadError("missing_embedding_data")
    elif operation == "anthropic":
        if not isinstance(payload.get("content"), list):
            raise WorkloadError("missing_anthropic_content")
    elif operation == "anthropic_count_tokens":
        if not isinstance(payload.get("input_tokens"), int):
            raise WorkloadError("missing_input_tokens")
    elif operation == "gemini_generate":
        if not isinstance(payload.get("candidates"), list):
            raise WorkloadError("missing_gemini_candidates")
    return {
        "bytes": len(response.content),
        "events": 0,
        "content_chars": len(response.content),
    } | {"_elapsed": elapsed}


async def invoke(
    client: httpx.AsyncClient,
    gateway_base: str,
    api_key: str,
    operation: str,
    *,
    direct: bool = False,
) -> dict[str, Any]:
    if direct:
        method, path, body, extra_headers = direct_request_for(operation)
        base = gateway_base  # caller passes the fake origin in direct mode
    else:
        method, path, body, extra_headers = request_for(operation, gateway=True)
        base = gateway_base
    headers = {
        "Content-Type": "application/json",
        "PRELOOP_DISABLE_TELEMETRY": "true",
        "Authorization": f"Bearer {api_key}",
        **extra_headers,
    }
    if operation.startswith("gemini"):
        headers["x-goog-api-key"] = api_key
        headers.pop("Authorization", None)
    url = base.rstrip("/") + "/" + path.lstrip("/")
    if method == "GET":
        started = time.perf_counter()
        response = await client.request("GET", url, headers=headers)
        response.raise_for_status()
        response.json()
        return {"bytes": len(response.content), "events": 0, "content_chars": 0}
    streaming = operation.endswith("_stream")
    parse_operation = operation
    if direct and operation.startswith("gemini"):
        parse_operation = "openai_chat_stream" if streaming else "openai_chat"
    if streaming:
        return await call_stream(client, url, headers, body, parse_operation)
    result = await call_non_stream(client, url, headers, body, parse_operation)
    elapsed = result.pop("_elapsed")
    result["ms_override"] = round(elapsed * 1000, 3)
    return result


async def exercise(
    client: httpx.AsyncClient,
    base: str,
    api_key: str,
    operation: str,
    *,
    direct: bool = False,
) -> dict[str, Any]:
    return await invoke(client, base, api_key, operation, direct=direct)


def _paired_delta(
    gateway_stats: dict[str, Any],
    direct_stats: dict[str, Any],
    key: str,
) -> float | None:
    left = gateway_stats.get(key)
    right = direct_stats.get(key)
    if left is None or right is None:
        return None
    return round(left - right, 3)


async def paired_series(
    client: httpx.AsyncClient,
    args: argparse.Namespace,
    token: str,
    output: TextIO,
) -> dict[str, Any]:
    operations = [op for op in args.routes if op != "openai_models"]
    # Direct Gemini comparison uses the translated OpenAI-chat upstream shape;
    # the delta includes the gateway's translation work.
    report: dict[str, Any] = {"n": args.paired_n, "warmup": args.paired_warmup}
    for operation in operations:
        gateway_samples: list[dict[str, Any]] = []
        direct_samples: list[dict[str, Any]] = []
        for _ in range(args.paired_warmup):
            for base, flag in (
                (args.gateway, False),
                (args.fake, True),
            ):
                try:
                    await exercise(client, base, token, operation, direct=flag)
                except Exception:
                    pass
        for _ in range(args.paired_n):
            for base, flag, destination in (
                (args.gateway, False, gateway_samples),
                (args.fake, True, direct_samples),
            ):
                started = time.perf_counter()
                error = None
                extra: dict[str, Any] = {}
                try:
                    async with asyncio.timeout(args.timeout):
                        extra = await exercise(
                            client, base, token, operation, direct=flag
                        )
                except Exception as exc:
                    error = capacity_run.error_kind(exc)
                extra.pop("ms_override", None)
                elapsed = round((time.perf_counter() - started) * 1000, 3)
                sample = {
                    "stage": -1,
                    "phase": "paired",
                    "timestamp": time.time(),
                    "operation": operation,
                    "side": "direct" if flag else "gateway",
                    "ms": extra.pop("ms_override", elapsed),
                    "ok": error is None,
                    "error": error,
                    **extra,
                }
                destination.append(sample)
                output.write(json.dumps(sample) + "\n")

        def stats(samples: list[dict[str, Any]]) -> dict[str, Any]:
            return summarize_operation(samples)

        gateway_stats = stats(gateway_samples)
        direct_stats = stats(direct_samples)

        report[operation] = {
            "gateway": gateway_stats,
            "direct": direct_stats,
            "delta": {
                key: _paired_delta(gateway_stats, direct_stats, key)
                for key in (
                    "p50_ms",
                    "p95_ms",
                    "ttfb_p50_ms",
                    "ttfb_p95_ms",
                    "ttlb_p50_ms",
                    "ttlb_p95_ms",
                    "eos_gap_p50_ms",
                    "eos_gap_p95_ms",
                    "stream_tail_p50_ms",
                    "stream_tail_p95_ms",
                )
            },
        }
        print(
            f"paired {operation}: gateway p50={gateway_stats['p50_ms']} "
            f"direct p50={direct_stats['p50_ms']} "
            f"delta ttfb={report[operation]['delta']['ttfb_p50_ms']} "
            f"tail={report[operation]['delta']['stream_tail_p50_ms']}",
            flush=True,
        )
    return report


async def observe(
    args: argparse.Namespace,
    recorder: Recorder,
    stop: asyncio.Event,
    output: TextIO,
) -> None:
    async with httpx.AsyncClient(timeout=args.timeout, trust_env=False) as client:
        while not stop.is_set() and recorder.started < recorder.maximum:
            timestamp = time.time()
            snapshot: dict[str, Any] = {
                "stage": recorder.stage,
                "phase": recorder.phase,
                "timestamp": timestamp,
            }
            for name, url in (("gateway", args.gateway), ("api", args.api)):
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(args.timeout):
                        await client.get(url + "/api/v1/health")
                    snapshot[name + "_health_ms"] = round(
                        (time.perf_counter() - started) * 1000, 3
                    )
                except Exception as exc:
                    snapshot[name + "_health_ms"] = None
                    snapshot[name + "_health_error"] = type(exc).__name__
                try:
                    async with asyncio.timeout(args.timeout):
                        health = await checked(client, "GET", url + "/api/v1/health")
                        snapshot[name + "_health"] = health
                except Exception as exc:
                    snapshot[name + "_health"] = {"error": type(exc).__name__}
            try:
                snapshot["nats"] = await checked(client, "GET", args.nats + "/varz")
            except Exception as exc:
                snapshot["nats"] = {"error": type(exc).__name__}
            output.write(json.dumps(snapshot) + "\n")
            output.flush()
            try:
                await asyncio.wait_for(stop.wait(), args.sample_seconds)
            except asyncio.TimeoutError:
                pass


async def actor(
    index: int,
    args: argparse.Namespace,
    token: str,
    recorder: Recorder,
    stop: float,
) -> None:
    headers = {
        "Authorization": "Bearer " + token,
        "X-Preloop-Session-Id": f"baseline-{recorder.stage}-{index}",
    }
    async with httpx.AsyncClient(
        timeout=args.timeout, trust_env=False, headers=headers
    ) as client:
        routes = args.routes
        cursor = index % len(routes)
        sent = 0
        while time.monotonic() < stop and recorder.reserve():
            operation = routes[cursor % len(routes)]
            cursor += 1
            started = time.perf_counter()
            error = None
            extra: dict[str, Any] = {}
            try:
                async with asyncio.timeout(args.timeout):
                    extra = await invoke(
                        client, args.gateway, token, operation, direct=False
                    )
            except Exception as exc:
                error = capacity_run.error_kind(exc)
            ms = extra.pop("ms_override", None)
            sample_extra = {**extra}
            if ms is not None:
                sample_extra["ms_override"] = ms
            sample = {
                "stage": recorder.stage,
                "phase": recorder.phase,
                "timestamp": time.time(),
                "operation": operation,
                "ms": round(
                    ms if ms is not None else (time.perf_counter() - started) * 1000,
                    3,
                ),
                "ok": error is None,
                "error": error,
                **sample_extra,
            }
            recorder.samples.append(sample)
            recorder.output.write(json.dumps(sample) + "\n")
            sent += 1


async def run_load(
    client: httpx.AsyncClient,
    args: argparse.Namespace,
    token: str,
    requests: TextIO,
    telemetry: TextIO,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stages: list[dict[str, Any]] = []
    first_failure = None
    for stage_index, concurrency in enumerate(args.levels):
        recorder = Recorder(requests, stage_index, args.max_requests)
        stop_event = asyncio.Event()
        monitor = asyncio.create_task(observe(args, recorder, stop_event, telemetry))
        started = time.monotonic()
        deadline = started + args.seconds
        try:
            await asyncio.gather(
                *(actor(i, args, token, recorder, deadline) for i in range(concurrency))
            )
        finally:
            stop_event.set()
            await monitor
        summary = {
            "stage": stage_index,
            "concurrency": concurrency,
            **summarize_stage(
                recorder.samples, time.monotonic() - started, concurrency
            ),
        }
        failures = breaches(summary, args.max_error_rate, args.max_p95_ms)
        summary["threshold_breaches"] = failures
        summary["classification"] = "slo_breach" if failures else "within_thresholds"
        summary["request_cap_reached"] = recorder.started >= args.max_requests
        stages.append(summary)
        print(json.dumps(summary), flush=True)
        requests.flush()
        if failures and first_failure is None:
            first_failure = concurrency
        if failures and not args.continue_after_failure:
            break
    return stages, {
        "first_failure_concurrency": first_failure,
        "status": "threshold_exceeded" if first_failure else "completed",
    }


async def run(args: argparse.Namespace) -> int:
    args.output.mkdir(parents=True, exist_ok=False)
    metadata: dict[str, Any] = {
        **vars(args),
        "output": str(args.output),
        "revision": os.getenv("CAPACITY_REVISION", "unknown"),
        "platform": platform.platform(),
        "telemetry_disabled": True,
        "workload": "gateway-only baseline (paired latency + concurrent mixed routes)",
    }
    (args.output / "config.json").write_text(json.dumps(metadata, indent=2) + "\n")
    report: dict[str, Any] = {"status": "starting"}
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            token, login, account_id = await capacity_run.bootstrap(
                client, args.api, args.fake
            )
            await seed_extra_models(client, args.api, args.fake, login)
            metadata["account_id"] = account_id
            metadata["fixture"] = await checked(
                client, "GET", args.fake + "/capacity/identity"
            )
            (args.output / "config.json").write_text(
                json.dumps(metadata, indent=2) + "\n"
            )
            with (args.output / "requests.jsonl").open("w") as requests:
                if args.mode in {"paired", "both"}:
                    report["paired"] = await paired_series(
                        client, args, token, requests
                    )
                    requests.flush()
                if args.mode in {"load", "both"}:
                    with (args.output / "telemetry.jsonl").open("w") as telemetry:
                        stages, status = await run_load(
                            client, args, token, requests, telemetry
                        )
                    report["load"] = {"stages": stages, **status}
        report["status"] = "completed"
    except Exception as exc:
        report["status"] = "harness_error"
        report["error_type"] = type(exc).__name__
        raise
    finally:
        (args.output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--levels", default="1,8,32,64")
    parser.add_argument("--seconds", type=float, default=15)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--sample-seconds", type=float, default=2)
    parser.add_argument("--max-requests", type=int, default=100_000)
    parser.add_argument("--max-error-rate", type=float, default=0.01)
    parser.add_argument("--max-p95-ms", type=float, default=5000)
    parser.add_argument("--continue-after-failure", action="store_true")
    parser.add_argument("--mode", choices=("paired", "load", "both"), default="both")
    parser.add_argument("--paired-n", type=int, default=20)
    parser.add_argument("--paired-warmup", type=int, default=2)
    parser.add_argument(
        "--routes",
        default=",".join(OPERATION_NAMES),
        help="comma-separated subset of the operations to run (default: all)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("/artifacts") / time.strftime("%Y%m%d-%H%M%S"),
    )
    for name, default in (
        ("api", "http://api:8000"),
        ("gateway", "http://gateway:8000"),
        ("fake", "http://fake:9000"),
        ("nats", "http://nats:8222"),
    ):
        parser.add_argument("--" + name, type=capacity_run.local_url, default=default)
    parsed = parser.parse_args()
    parsed.levels = [int(level) for level in parsed.levels.split(",")]
    parsed.routes = [route for route in parsed.routes.split(",") if route]
    if not parsed.routes or not set(parsed.routes) <= set(OPERATION_NAMES):
        parser.error("--routes takes operation names: " + ", ".join(OPERATION_NAMES))
    if (
        not parsed.levels
        or len(parsed.levels) > 32
        or not all(1 <= n <= 512 for n in parsed.levels)
    ):
        parser.error("Use at most 32 concurrency levels, each between 1 and 512")
    if (
        not 0 < parsed.seconds <= 3600
        or not 0 < parsed.timeout <= 120
        or not 0 <= parsed.max_error_rate <= 1
        or not 0 < parsed.max_p95_ms
    ):
        parser.error("Invalid duration, timeout or threshold")
    if (
        not 1 <= parsed.max_requests <= 1_000_000
        or parsed.sample_seconds < 0.1
        or not 1 <= parsed.paired_n <= 10_000
        or not 0 <= parsed.paired_warmup <= 1_000
    ):
        parser.error("Invalid workload bound")
    return parsed


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(arguments())))
