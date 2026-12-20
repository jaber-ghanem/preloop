"""Guards for the development Compose gateway: Rust in front, Python behind."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"


def _services() -> Dict[str, Any]:
    services: Dict[str, Any] = yaml.safe_load(COMPOSE_FILE.read_text())["services"]
    return services


def test_gateway_runs_rust_in_front_of_the_backend() -> None:
    services = _services()
    gateway = services["gateway"]
    env = gateway["environment"]
    assert env["PRELOOP_GATEWAY_BACKEND_URL"] == "http://gateway-backend:8000"
    assert env["PRELOOP_GATEWAY_RUST"] == "${PRELOOP_GATEWAY_RUST:-true}"
    # Rust answers no route itself unless the developer names a group.
    assert env["PRELOOP_GATEWAY_NATIVE_ROUTES"] == "${PRELOOP_GATEWAY_NATIVE_ROUTES:-}"
    script = gateway["command"][-1]
    assert "exec preloop-gateway" in script
    # The fallback is today's Python gateway command.
    assert "exec python -m preloop.server --debug --init-test-data" in script
    assert gateway["ports"] == ["8001:8000"]
    depends = gateway["depends_on"]["gateway-backend"]
    assert depends["condition"] == "service_healthy"


def test_backend_is_the_python_gateway_on_the_compose_network_only() -> None:
    backend = _services()["gateway-backend"]
    assert "ports" not in backend
    assert backend["image"] == "preloop:dev"
    assert backend["command"] == "python -m preloop.server --debug --init-test-data"
    assert backend["environment"]["PORT"] == 8000
    assert "api/v1/ping" in " ".join(backend["healthcheck"]["test"])
    depends = backend["depends_on"]
    assert depends["migrate"]["condition"] == "service_completed_successfully"
    assert depends["postgres"]["condition"] == "service_healthy"


def test_both_sides_read_the_same_settings() -> None:
    """The internal key is an HMAC of SECRET_KEY: both sides must read one value."""
    services = _services()
    gateway = dict(services["gateway"]["environment"])
    backend = dict(services["gateway-backend"]["environment"])
    for only in (
        "PRELOOP_GATEWAY_BACKEND_URL",
        "PRELOOP_GATEWAY_RUST",
        "PRELOOP_GATEWAY_NATIVE_ROUTES",
    ):
        gateway.pop(only)
    backend.pop("FORWARDED_ALLOW_IPS")
    assert gateway == backend
    assert backend["PRELOOP_SERVICE_ROLE"] == "gateway"
    assert "SECRET_KEY" in backend
