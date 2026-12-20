"""Liveness and health on the gateway (inventory row R12)."""

from __future__ import annotations

import httpx
import pytest


@pytest.mark.covers("R12")
def test_ping_needs_no_auth(gateway: httpx.Client) -> None:
    """``/api/v1/ping`` answers pong without credentials."""
    response = gateway.get("/api/v1/ping")
    assert response.status_code == 200
    assert response.json()["status"] == "pong"
    assert isinstance(response.json()["timestamp"], str)


@pytest.mark.covers("R12")
def test_health_reports_the_database_and_the_gateways_pools(
    gateway: httpx.Client,
) -> None:
    """``/api/v1/health``: what the probes and the capacity lab read."""
    response = gateway.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["database"] == "connected"
    assert body["mcp_server"] == "not_applicable"
    assert isinstance(body["db_pool"]["saturated"], bool)
    for key in ("queued", "capacity", "written", "dropped", "failed"):
        assert isinstance(body["api_usage_queue"][key], int)
