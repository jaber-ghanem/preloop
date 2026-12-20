"""A/B of the model listing: Python alone vs the Rust gateway serving it.

Starts each gateway with the contract suite's harness, creates an account
with eight models and a plain API key, and times GET /openai/v1/models.
Results: scripts/perf/results/gateway-native-models-2026-12-21.json.

Run from backend/ against a migrated test database::

    PRELOOP_DISABLE_TELEMETRY=true DATABASE_URL=... \
    PRELOOP_RUST_GATEWAY_BIN=../rust/target/release/preloop-gateway \
    python ../scripts/perf/gateway_listing_ab.py

AB_REQUESTS and AB_CONCURRENCY change the load (600 and 8).
"""

import os
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.getcwd())
from preloop.config import settings  # noqa: E402
from tests.gateway_contract.fake_upstream import FakeUpstream  # noqa: E402
from tests.gateway_contract.gateway import GATEWAY_ENV, GatewayUnderTest  # noqa: E402
from tests.gateway_contract.tenant import Tenant  # noqa: E402

REQUESTS = int(os.environ.get("AB_REQUESTS", "600"))
CONCURRENCY = int(os.environ.get("AB_CONCURRENCY", "8"))


def cpu_seconds(pid: int) -> float:
    """CPU time a process has used, from ps."""
    out = subprocess.run(
        ["ps", "-o", "cputime=", "-p", str(pid)],  # noqa: S607 - a local tool
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    total = 0.0
    for part in out.replace("-", ":").split(":"):
        total = total * 60 + float(part)
    return total


def run(choice: str, token: str) -> Dict[str, Any]:
    """Time the listing on one gateway."""
    with tempfile.TemporaryDirectory() as logdir:
        gw = GatewayUnderTest(choice, "example-secret-key-for-ab", Path(logdir))  # noqa: S106
        try:
            pids = {p.name: p.process.pid for p in gw.processes}
            headers = {"Authorization": f"Bearer {token}"}
            with httpx.Client(base_url=gw.url, timeout=30) as warm:
                for _ in range(20):
                    warm.get("/openai/v1/models", headers=headers).raise_for_status()
            before = {n: cpu_seconds(p) for n, p in pids.items()}

            def one(_: int) -> float:
                with httpx.Client(base_url=gw.url, timeout=30) as c:
                    t = time.perf_counter()
                    c.get("/openai/v1/models", headers=headers).raise_for_status()
                    return time.perf_counter() - t

            start = time.perf_counter()
            with ThreadPoolExecutor(CONCURRENCY) as pool:
                lat = sorted(pool.map(one, range(REQUESTS)))
            wall = time.perf_counter() - start
            after = {n: cpu_seconds(p) for n, p in pids.items()}
            return {
                "rps": REQUESTS / wall,
                "p50_ms": statistics.median(lat) * 1000,
                "p95_ms": lat[int(len(lat) * 0.95)] * 1000,
                "cpu_s_per_1k": {
                    n: (after[n] - before[n]) / REQUESTS * 1000 for n in pids
                },
            }
        finally:
            gw.stop()


def main() -> None:
    """Run each gateway twice, alternating."""
    settings.model_endpoint_allowed_cidrs = GATEWAY_ENV["MODEL_ENDPOINT_ALLOWED_CIDRS"]
    upstream = FakeUpstream()
    engine = create_engine(os.environ["DATABASE_URL"])
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = Tenant(sessions, upstream.url)
    for i in range(8):
        tenant.model(alias=f"openai/ab-model-{i}", identifier=f"ab-model-{i}")
    token = tenant.key()
    for choice in ("python", "rust-front", "python", "rust-front"):
        print(choice, run(choice, token), flush=True)
    upstream.close()


if __name__ == "__main__":
    main()
