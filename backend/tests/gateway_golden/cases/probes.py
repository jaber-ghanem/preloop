"""T0.3b slice 13: the probe routes every role mounts (T2.2).

Matrix rows ``R12`` and ``R13``: the liveness and readiness probes, the
operator's fleet plugin status and the version check-in. A dedicated gateway
pod serves them beside the model routes, so a Rust gateway must answer them
in the same shape. They run here on a gateway-role app (``seed.role``), the
role a deployed gateway runs as, except ``/ping``, which is role-blind.
"""

from __future__ import annotations

from typing import Any

from ..recorder import BEARER_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec

_GATEWAY_ROLE: dict[str, Any] = {"role": "gateway", "point_at_upstream": False}

#: The operator credential ``/health/plugins`` requires. Synthetic: it guards
#: only the fake status bucket the case seeds.
_OPERATOR_TOKEN = "golden-operator-token"

_WORKER = {
    "worker_id": "gateway-golden-1",
    "role": "gateway",
    "proprietary_enabled": False,
    "plugins": {"golden-plugin": True},
    "skipped_tasks": {},
    "last_runs": {},
    "subjects": [],
    "jobs": {},
}


def _get(path: str, headers: dict[str, str] | None = None) -> RequestSpec:
    return RequestSpec(method="GET", path=path, headers=dict(headers or {}))


PROBE_CASES: list[FixtureCase] = [
    FixtureCase(
        id="gf.deploy.ping",
        matrix_rows=["R12", "C10"],
        description=(
            "Synthetic. The liveness probe: no credential, no database, "
            "{status: pong} and a timestamp."
        ),
        seed=SeedSpec(**_GATEWAY_ROLE),
        request=_get("/api/v1/ping"),
    ),
    FixtureCase(
        id="gf.deploy.health.gateway",
        matrix_rows=["R12", "C1"],
        description=(
            "Synthetic. The readiness probe on a gateway-role app: no "
            "credential, the database reached through the dedicated health "
            "engine, the request and auth pools' use and ceilings (the "
            "configured pool size plus overflow) and whether either is "
            "saturated, the usage-writer queue "
            "and the price map reported beside it, and mcp_server "
            "not_applicable because a gateway pod runs no MCP server."
        ),
        seed=SeedSpec(**_GATEWAY_ROLE, probe={"warm_engines": True}),
        request=_get("/api/v1/health"),
    ),
    FixtureCase(
        id="gf.deploy.health.plugins",
        matrix_rows=["R12"],
        description=(
            "Synthetic. Fleet plugin status for the operator: the preludes "
            "show no credential and a wrong one both refused 401; the "
            "operator bearer reads the fresh process records from the fleet "
            "status bucket. With no operator credential configured at all "
            "the route answers 503 (unit tests pin it)."
        ),
        seed=SeedSpec(
            **_GATEWAY_ROLE,
            probe={"plugin_status": {"token": _OPERATOR_TOKEN, "workers": [_WORKER]}},
        ),
        prelude=[
            _get("/api/v1/health/plugins"),
            _get(
                "/api/v1/health/plugins",
                {"authorization": "Bearer not-the-operator-token"},
            ),
        ],
        request=_get(
            "/api/v1/health/plugins", {"authorization": f"Bearer {_OPERATOR_TOKEN}"}
        ),
    ),
    FixtureCase(
        id="gf.deploy.version",
        matrix_rows=["R13"],
        description=(
            "Synthetic. The version check-in on a gateway-role app, with a "
            "runtime key as the optional bearer and the client's version "
            "headers. The answer names the server version, the client version "
            "bounds, the newest stable CLI release (a beta is skipped without "
            "?pre=true), a download link on PRELOOP_URL and the native-app "
            "contracts from the deploy environment. One check-in row names "
            "the client version and whether the bearer attributed it to the "
            "account."
        ),
        seed=SeedSpec(
            **_GATEWAY_ROLE,
            probe={
                "cli_releases": [["1.3.0-beta.1", False], ["1.2.0", True]],
                "env": {
                    "PRELOOP_URL": "https://preloop.example.com",
                    "IOS_LATEST_VERSION": "2.3.0",
                    "IOS_MIN_VERSION": "2.0.0",
                    "IOS_APP_STORE_URL": "https://apps.apple.com/app/example/id1000000000",
                },
            },
            observe=["client_version_log"],
        ),
        request=_get(
            "/api/v1/version",
            {
                "authorization": BEARER_PLACEHOLDER,
                "x-client-version": "1.1.0",
                "x-client-organization": "golden-org",
                "x-client-project": "golden-project",
            },
        ),
    ),
]
