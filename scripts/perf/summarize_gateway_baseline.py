#!/usr/bin/env python3
"""Summarize gateway baseline artifact directories into one checked-in JSON.

Artifact directories are created by ``scripts/capacity/lab.sh gateway-run``.
The summary is deterministic and payload-free: configs, latency percentiles,
error counts, paired direct-vs-gateway deltas, and Docker CPU/RSS samples for
the run windows. It never reads request/response bodies or credentials.
"""

from __future__ import annotations

import argparse
import json
import re
from statistics import median
from pathlib import Path
from typing import Any


def _numeric(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _mem_mib(value: str) -> float | None:
    match = re.match(r"([0-9.]+)([KMG]i?B)", value or "")
    if not match:
        return None
    amount = float(match.group(1))
    unit = match.group(2)
    factors = {
        "B": 1 / (1024 * 1024),
        "KiB": 1 / 1024,
        "MiB": 1,
        "GiB": 1024,
    }
    return round(amount * factors.get(unit, 0), 2)


def _cpu_percent(value: str) -> float | None:
    match = re.match(r"([0-9.]+)%", value or "")
    return float(match.group(1)) if match else None


# The gateway "pod": the gateway container plus, in the Rust topology, the
# Python gateway behind it. Summed so both topologies compare as one unit.
POD = "gateway-pod"
POD_CONTAINERS = ("preloop-capacity-gateway-1", "preloop-capacity-gateway-backend-1")


def _pod_total(by_container: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    members = [by_container[name] for name in POD_CONTAINERS if name in by_container]
    if not members:
        return None
    total: dict[str, Any] = {"containers": len(members)}
    for key in members[0]:
        if key == "samples":
            total[key] = members[0][key]
            continue
        values = [member.get(key) for member in members]
        if all(isinstance(value, (int, float)) for value in values):
            total[key] = round(sum(values), 2)
        else:
            total[key] = None
    return total


def _median(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return round(median(present), 3) if present else None


def _stage_windows(requests_path: Path) -> dict[int, tuple[float, float]]:
    windows: dict[int, list[float]] = {}
    for line in requests_path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("phase") != "load" or row.get("stage", -1) < 0:
            continue
        stage = int(row["stage"])
        timestamp = float(row["timestamp"])
        windows.setdefault(stage, []).append(timestamp)
    return {stage: (min(times), max(times)) for stage, times in windows.items()}


def _resource_samples(
    resources_path: Path, windows: dict[int, tuple[float, float]]
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    for line in resources_path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if "containers" in row:
            rows.append(row)
    idle: dict[str, Any] = {}
    if rows:
        baseline = {}
        for container in rows[0]["containers"]:
            baseline[container["Name"]] = {
                "cpu_percent": _cpu_percent(container.get("CPUPerc")),
                "memory_mib": _mem_mib(container.get("MemUsage", "")),
                "pids": int(container.get("PIDs", 0) or 0),
            }
        idle = baseline
        pod = _pod_total(baseline)
        if pod is not None:
            idle[POD] = pod
    per_stage: dict[int, dict[str, Any]] = {}
    for stage, (start, end) in windows.items():
        stage_rows = [row for row in rows if start <= row["timestamp"] <= end]
        by_container: dict[str, dict[str, Any]] = {}
        names = {
            container["Name"]
            for row in stage_rows
            for container in row.get("containers", [])
        }
        for name in sorted(names):
            cpu = []
            mem = []
            pids = []
            for row in stage_rows:
                for container in row.get("containers", []):
                    if container.get("Name") != name:
                        continue
                    cpu_value = _cpu_percent(container.get("CPUPerc"))
                    mem_value = _mem_mib(container.get("MemUsage", ""))
                    if cpu_value is not None:
                        cpu.append(cpu_value)
                    if mem_value is not None:
                        mem.append(mem_value)
                    if container.get("PIDs"):
                        pids.append(int(container["PIDs"]))
            by_container[name] = {
                "samples": len(stage_rows),
                "cpu_percent_mean": round(sum(cpu) / len(cpu), 2) if cpu else None,
                "cpu_percent_max": round(max(cpu), 2) if cpu else None,
                "memory_mib_mean": round(sum(mem) / len(mem), 2) if mem else None,
                "memory_mib_max": round(max(mem), 2) if mem else None,
                "pids_max": max(pids) if pids else None,
            }
        pod = _pod_total(by_container)
        if pod is not None:
            by_container[POD] = pod
        per_stage[stage] = by_container
    return idle, per_stage


def _telemetry_summary(telemetry_path: Path) -> dict[str, Any]:
    if not telemetry_path.exists():
        return {}
    samples = []
    for line in telemetry_path.read_text().splitlines():
        try:
            samples.append(json.loads(line))
        except ValueError:
            continue
    gateway_saturated = 0
    max_queued = 0
    gateway_health_ms = []
    for sample in samples:
        health = sample.get("gateway_health")
        if isinstance(health, dict):
            pool = health.get("db_pool")
            if isinstance(pool, dict) and pool.get("saturated"):
                gateway_saturated += 1
            queue = health.get("api_usage_queue")
            if isinstance(queue, dict):
                max_queued = max(max_queued, int(queue.get("queued") or 0))
        ms = _numeric(sample.get("gateway_health_ms"))
        if ms is not None:
            gateway_health_ms.append(ms)
    return {
        "samples": len(samples),
        "gateway_db_pool_saturated_samples": gateway_saturated,
        "gateway_usage_queue_max_queued": max_queued,
        "gateway_health_ms_median": _median(gateway_health_ms),
        "gateway_health_ms_max": max(gateway_health_ms) if gateway_health_ms else None,
    }


def _image_id(artifact: Path) -> str | None:
    path = artifact / "images.json"
    if not path.exists():
        return None
    try:
        images = json.loads(path.read_text())
    except ValueError:
        return None
    for image in images:
        if image.get("Repository") == "preloop-capacity":
            return image.get("ID")
    return None


def summarize_run(artifact: Path) -> dict[str, Any]:
    config = json.loads((artifact / "run" / "config.json").read_text())
    summary = json.loads((artifact / "run" / "summary.json").read_text())
    windows = _stage_windows(artifact / "run" / "requests.jsonl")
    idle, per_stage = _resource_samples(artifact / "resources.jsonl", windows)
    stage_concurrency = {
        stage["stage"]: str(stage["concurrency"])
        for stage in (summary.get("load") or {}).get("stages", [])
    }
    per_stage = {
        stage_concurrency.get(stage, str(stage)): values
        for stage, values in per_stage.items()
    }
    return {
        "artifact": artifact.name,
        "image_id": _image_id(artifact),
        "revision": config.get("revision"),
        "fixture": config.get("fixture"),
        "mode": config.get("mode"),
        "levels": config.get("levels"),
        "seconds": config.get("seconds"),
        "paired_n": config.get("paired_n"),
        "paired": summary.get("paired"),
        "load": summary.get("load"),
        "idle_resources": idle,
        "stage_resources": per_stage,
        "telemetry": _telemetry_summary(artifact / "run" / "telemetry.jsonl"),
        "status": summary.get("status"),
    }


PAIRED_KEYS = (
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


def aggregate_label(runs: list[dict[str, Any]]) -> dict[str, Any]:
    paired: dict[str, Any] = {}
    for run in runs:
        for operation, data in (run.get("paired") or {}).items():
            if not isinstance(data, dict) or "gateway" not in data:
                continue
            entry = paired.setdefault(
                operation,
                {"gateway": {}, "direct": {}, "delta": {}},
            )
            for side in ("gateway", "direct", "delta"):
                for key in PAIRED_KEYS:
                    value = data.get(side, {}).get(key)
                    entry[side].setdefault(key, []).append(value)
    paired_out: dict[str, Any] = {}
    for operation, entry in paired.items():
        paired_out[operation] = {
            side: {key: _median(values) for key, values in metrics.items()}
            for side, metrics in entry.items()
        }

    stages: dict[str, dict[str, Any]] = {}
    for run in runs:
        for stage in (run.get("load") or {}).get("stages", []):
            concurrency = str(stage["concurrency"])
            target = stages.setdefault(concurrency, {"operations": {}, "runs": []})
            target["runs"].append(
                {
                    "stage": stage.get("stage"),
                    "elapsed_seconds": stage.get("elapsed_seconds"),
                    "attempts": sum(
                        op.get("attempts", 0)
                        for op in stage.get("operations", {}).values()
                    ),
                    "errors": sum(
                        op.get("errors", 0)
                        for op in stage.get("operations", {}).values()
                    ),
                    "threshold_breaches": stage.get("threshold_breaches"),
                }
            )
            for operation, stats in stage.get("operations", {}).items():
                op_target = target["operations"].setdefault(operation, {})
                for key, value in stats.items():
                    if key in {"errors_by_kind", "attempts", "successes", "errors"}:
                        op_target.setdefault(key, []).append(value)
                    elif isinstance(value, (int, float)) or value is None:
                        op_target.setdefault(key, []).append(value)
    stages_out: dict[str, Any] = {}
    for concurrency, data in stages.items():
        operations_out = {}
        for operation, metrics in data["operations"].items():
            operations_out[operation] = {
                key: (
                    _median(values)
                    if key not in {"attempts", "successes", "errors"}
                    else sum(values)
                )
                for key, values in metrics.items()
                if key != "errors_by_kind"
            }
            errors_by_kind: dict[str, int] = {}
            for count_map in metrics.get("errors_by_kind", []):
                for kind, count in (count_map or {}).items():
                    errors_by_kind[kind] = errors_by_kind.get(kind, 0) + int(count)
            operations_out[operation]["errors_by_kind"] = errors_by_kind
        stages_out[concurrency] = {
            "runs": data["runs"],
            "operations": operations_out,
        }

    resources: dict[str, dict[str, list[Any]]] = {}
    for run in runs:
        for stage, containers in (run.get("stage_resources") or {}).items():
            target = resources.setdefault(str(stage), {})
            for name, stats in containers.items():
                entry = target.setdefault(name, {})
                for key, value in stats.items():
                    if isinstance(value, (int, float)):
                        entry.setdefault(key, []).append(value)
    resources_out = {
        stage: {
            name: {key: _median(values) for key, values in metrics.items()}
            for name, metrics in containers.items()
        }
        for stage, containers in resources.items()
    }
    idle_values: dict[str, dict[str, list[Any]]] = {}
    for run in runs:
        for name, stats in (run.get("idle_resources") or {}).items():
            entry = idle_values.setdefault(name, {})
            for key, value in stats.items():
                if isinstance(value, (int, float)):
                    entry.setdefault(key, []).append(value)
    idle_out = {
        name: {key: _median(values) for key, values in metrics.items()}
        for name, metrics in idle_values.items()
    }
    telemetry_keys: dict[str, list[Any]] = {}
    for run in runs:
        for key, value in (run.get("telemetry") or {}).items():
            if isinstance(value, (int, float)):
                telemetry_keys.setdefault(key, []).append(value)
    return {
        "fixture": runs[0].get("fixture") if runs else None,
        "run_count": len(runs),
        "runs": [
            {
                "artifact": run["artifact"],
                "image_id": run.get("image_id"),
                "revision": run["revision"],
                "fixture": run["fixture"],
                "status": run["status"],
            }
            for run in runs
        ],
        "paired_median": paired_out,
        "stages": stages_out,
        "stage_resources_median": resources_out,
        "idle_resources_median": idle_out,
        "telemetry_median": {
            key: _median(values) for key, values in telemetry_keys.items()
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--label",
        action="append",
        required=True,
        help="label=path1,path2,... artifact directories from lab.sh gateway-run",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output: dict[str, Any] = {
        "note": "Deterministic local fake upstream baseline; paired direct hits fake:9000, gateway hits gateway:8000.",
        "labels": {},
    }
    for item in args.label:
        label, _, paths = item.partition("=")
        if not paths:
            parser.error(f"invalid --label: {item}")
        runs = [summarize_run(Path(path)) for path in paths.split(",") if path.strip()]
        output["labels"][label] = aggregate_label(runs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2) + "\n")
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
