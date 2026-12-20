"""The capacity lab's Rust topology: Rust in front, Python beside it."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.capacity import collect, gateway_run

ROOT = Path(__file__).resolve().parents[3]
OVERRIDE = ROOT / "scripts" / "capacity" / "compose.rust.yaml"


def _docker_calls(tmp_path: Path, *arguments: str, **extra: str) -> list[list[str]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    docker = tmp_path / "docker"
    log = tmp_path / "docker-calls.jsonl"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['CAPACITY_TEST_CALLS'], 'a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:3] == ['context', 'inspect']:\n"
        "    print(json.dumps([{'Endpoints': {'docker': {'Host': 'unix:///test'}}}]))\n"
    )
    docker.chmod(0o755)
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        CAPACITY_TEST_CALLS=str(log),
        CAPACITY_REVISION="synthetic",
        CAPACITY_IMAGE="preloop-capacity:synthetic",
        **extra,
    )
    env.pop("DOCKER_HOST", None)
    subprocess.run(
        ["bash", "scripts/capacity/lab.sh", *arguments], env=env, check=True, cwd=ROOT
    )
    return [json.loads(line) for line in log.read_text().splitlines()]


def _compose_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[:1] == ["compose"]]


def test_lab_adds_the_rust_override_only_when_asked(tmp_path: Path) -> None:
    python = _compose_calls(_docker_calls(tmp_path / "a", "up"))
    assert all("scripts/capacity/compose.rust.yaml" not in call for call in python)
    assert python[-1][-5:] == ["-d", "--wait", "api", "gateway", "fake"]

    rust = _compose_calls(_docker_calls(tmp_path / "b", "up", CAPACITY_RUST="1"))
    assert all(
        call[:5]
        == [
            "compose",
            "-f",
            "scripts/capacity/compose.yaml",
            "-f",
            "scripts/capacity/compose.rust.yaml",
        ]
        for call in rust
    )
    assert "gateway-backend" in rust[-1]


def test_override_puts_rust_in_front_with_python_caps_kept() -> None:
    services = yaml.safe_load(OVERRIDE.read_text())["services"]
    gateway = services["gateway"]
    backend = services["gateway-backend"]
    assert gateway["command"] == "preloop-gateway"
    assert (
        gateway["environment"]["PRELOOP_GATEWAY_BACKEND_URL"]
        == "http://gateway-backend:8000"
    )
    assert gateway["cpus"] == "${CAPACITY_RUST_CPUS:-0.5}"
    assert gateway["mem_limit"] == "${CAPACITY_RUST_MEMORY:-256m}"
    assert gateway["depends_on"]["gateway-backend"]["condition"] == "service_healthy"
    # Python keeps the baseline's gateway caps, role and pool.
    assert backend["command"] == "python -m preloop.server"
    assert backend["cpus"] == "${CAPACITY_GATEWAY_CPUS:-1.0}"
    assert backend["mem_limit"] == "${CAPACITY_GATEWAY_MEMORY:-1024m}"
    environment = backend["environment"]
    assert environment["PRELOOP_SERVICE_ROLE"] == "gateway"
    assert environment["DATABASE_POOL_SIZE"] == "${CAPACITY_POOL_SIZE:-4}"
    assert environment["PRELOOP_DISABLE_TELEMETRY"] == "true"
    assert "ports" not in backend


def test_collector_samples_the_rust_topology(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAPACITY_RUST", raising=False)
    assert "compose.rust.yaml" not in " ".join(collect.compose_command())
    monkeypatch.setenv("CAPACITY_RUST", "1")
    assert collect.compose_command()[-2:] == ["-f", str(OVERRIDE)]


def test_routes_limit_the_workload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["gateway_run", "--routes", "openai_responses_stream,openai_responses"],
    )
    parsed = gateway_run.arguments()
    assert parsed.routes == ["openai_responses_stream", "openai_responses"]
    monkeypatch.setattr(sys, "argv", ["gateway_run"])
    assert gateway_run.arguments().routes == list(gateway_run.OPERATION_NAMES)
    monkeypatch.setattr(sys, "argv", ["gateway_run", "--routes", "nope"])
    with pytest.raises(SystemExit):
        gateway_run.arguments()


def _container(name: str, cpu: str, memory: str) -> dict[str, Any]:
    return {"Name": name, "CPUPerc": cpu, "MemUsage": memory + " / 1GiB", "PIDs": "3"}


def test_summary_adds_a_gateway_pod_total(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT / "scripts" / "perf"))
    import summarize_gateway_baseline as summarize

    requests = tmp_path / "requests.jsonl"
    requests.write_text(
        "\n".join(
            json.dumps({"phase": "load", "stage": 0, "timestamp": t})
            for t in (10.0, 20.0)
        )
    )
    resources = tmp_path / "resources.jsonl"
    rows = [
        {
            "timestamp": t,
            "containers": [
                _container("preloop-capacity-gateway-1", "10.0%", "20MiB"),
                _container("preloop-capacity-gateway-backend-1", "80.0%", "500MiB"),
                _container("preloop-capacity-api-1", "5.0%", "400MiB"),
            ],
        }
        for t in (1.0, 15.0)
    ]
    resources.write_text("\n".join(json.dumps(row) for row in rows))
    idle, per_stage = summarize._resource_samples(
        resources, summarize._stage_windows(requests)
    )
    pod = per_stage[0][summarize.POD]
    assert pod["cpu_percent_mean"] == 90.0
    assert pod["memory_mib_mean"] == 520.0
    assert idle[summarize.POD]["memory_mib"] == 520.0


def test_summary_pod_is_the_gateway_alone_for_python(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT / "scripts" / "perf"))
    import summarize_gateway_baseline as summarize

    requests = tmp_path / "requests.jsonl"
    requests.write_text(json.dumps({"phase": "load", "stage": 0, "timestamp": 5.0}))
    resources = tmp_path / "resources.jsonl"
    resources.write_text(
        json.dumps(
            {
                "timestamp": 5.0,
                "containers": [
                    _container("preloop-capacity-gateway-1", "99.0%", "550MiB")
                ],
            }
        )
    )
    _, per_stage = summarize._resource_samples(
        resources, summarize._stage_windows(requests)
    )
    assert per_stage[0][summarize.POD]["cpu_percent_mean"] == 99.0
