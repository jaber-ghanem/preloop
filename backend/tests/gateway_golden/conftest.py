"""Fixtures for recording and replaying the golden wire corpus."""

from __future__ import annotations

import asyncio
import subprocess
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import AsyncMock

import fastapi
import pytest
from fastapi.testclient import TestClient

from .runner import GoldenRunner
from .upstream import GoldenUpstream, GoldenWsUpstream

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def golden_upstream() -> Iterator[GoldenUpstream]:
    """Run one loopback upstream for the module."""
    with GoldenUpstream() as upstream:
        yield upstream


@pytest.fixture(scope="module")
def golden_ws_upstream() -> Iterator[GoldenWsUpstream]:
    """Run one loopback WebSocket upstream (Codex) for the module."""
    with GoldenWsUpstream() as upstream:
        yield upstream


@pytest.fixture(scope="module")
def golden_runner() -> GoldenRunner:
    """The fake NATS hop to runner-bound models, for the module."""
    return GoldenRunner()


@pytest.fixture(autouse=True)
def _reset_golden_upstream(request: pytest.FixtureRequest) -> None:
    """Clear captured requests and scripted replies between cases."""
    if "golden_upstream" in request.fixturenames:
        request.getfixturevalue("golden_upstream").reset()
    if "golden_ws_upstream" in request.fixturenames:
        request.getfixturevalue("golden_ws_upstream").reset()
    if "golden_runner" in request.fixturenames:
        request.getfixturevalue("golden_runner").reset()


@pytest.fixture(autouse=True)
def _reset_codex_sockets() -> Iterator[None]:
    """Close warm Codex upstream sockets and forget HTTP-only marks.

    The registry is process-wide and keyed by account and session id; a
    case must open its own socket, never inherit one.
    """
    from preloop.services import codex_upstream_ws

    codex_upstream_ws.REGISTRY.clear()
    codex_upstream_ws.reset_metrics()
    yield
    codex_upstream_ws.REGISTRY.clear()
    codex_upstream_ws.reset_metrics()


@pytest.fixture(autouse=True)
def _allow_loopback_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Permit the loopback endpoint; production leaves the allowlist empty."""
    from preloop.config import settings

    monkeypatch.setattr(settings, "model_endpoint_allowed_cidrs", "127.0.0.0/8,::1/128")


#: Ambient provider credentials and trust-store overrides litellm and the
#: gateway read from the process environment. A developer shell or CI runner
#: may carry any of them; a fixture must see only what its seed sets.
_AMBIENT_ENV = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_PROFILE",
    "AWS_REGION",
    "AWS_REGION_NAME",
    "AWS_DEFAULT_REGION",
    "AWS_BEDROCK_RUNTIME_ENDPOINT",
    "AZURE_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "AZURE_AD_TOKEN",
    "AZURE_API_VERSION",
    "AZURE_API_BASE",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "PRELOOP_SSL_VERIFY",
    "OPENROUTER_USAGE_ACCOUNTING",
)


@pytest.fixture(autouse=True)
def _isolate_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clear ambient credentials and forget cached Entra ID tokens."""
    from preloop.services import azure_entra

    for name in _AMBIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    azure_entra.reset_token_cache()
    yield
    azure_entra.reset_token_cache()


@pytest.fixture(autouse=True)
def _reset_responses_capability_cache() -> Iterator[None]:
    """Forget remembered "no /responses here" probes on either side of a case.

    Every case shares one loopback base URL, so a fallback case would
    otherwise route the next case's native request straight to transcode.
    """
    from preloop.services.openai_responses_passthrough import reset_capability_cache

    reset_capability_cache()
    yield
    reset_capability_cache()


@pytest.fixture(autouse=True)
def _reset_governance_state() -> Iterator[None]:
    """Forget process-wide governance state on either side of a case.

    The kill switch caches halted scopes for five seconds and account
    governance for thirty, both keyed by account id; the account hooks
    (H4-H7), the analysis-model authorizer, the sensitive-data rule cache, the unpriced-model alert cooldown and the
    gateway 5xx alert quiet windows are module state too. A case seeds its
    own and must not see another's.

    Two process singletons are reset as well. The audit service is disabled
    by any earlier app lifespan's shutdown, and a disabled service drops the
    gateway's audit row silently. An OTLP provider a case installed must not
    export the next case's spans.
    """
    from preloop.plugins import account_hooks
    from preloop.services import (
        gateway_error_alerts,
        kill_switch,
        optimization_gating,
        subscription_quota,
        unpriced_model_alert,
    )
    from preloop.services.account_governance_cache import (
        clear_account_governance_cache,
    )
    from preloop.services import otel_export
    from preloop.services.audit.service import get_audit_service
    from preloop.services.sensitive_data import storage

    def reset() -> None:
        kill_switch.invalidate_kill_switch_cache()
        account_hooks.reset_account_hooks()
        optimization_gating.register_analysis_model_authorizer(None)
        clear_account_governance_cache()
        storage.invalidate_cache()
        unpriced_model_alert.reset_alert_state_for_tests()
        subscription_quota.reset_write_cache()
        gateway_error_alerts.reset_alert_state_for_tests()
        otel_export.shutdown_otel()
        get_audit_service().enabled = True

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _golden_plugins(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _reset_governance_state: None,
) -> Iterator[None]:
    """Install the case's stub plugin before the app is built.

    ``create_app`` applies plugin dependency overrides and middleware when it
    runs, and Starlette refuses middleware once an app has started, so the
    manager must be in place before the ``app`` fixture. Autouse fixtures are
    set up before the ones a test asks for, and the case is already known
    from the parametrization.

    On the shared all-role app no lifespan starts plugins (``TESTING``), so
    the harness runs ``startup_gateway`` and ``shutdown_gateway`` around the
    case. A gateway-role case leaves both to the app's own lifespan.
    """
    seed = getattr(_case_of(request), "seed", None)
    spec = getattr(seed, "plugin", None)
    if spec is None:
        if getattr(seed, "role", None) == "gateway":
            _run_as_gateway_role(monkeypatch)
        yield
        return
    from . import plugins

    installation = plugins.install(spec, monkeypatch)
    if installation.gateway_role:
        _run_as_gateway_role(monkeypatch)
    else:
        asyncio.run(installation.manager.startup_gateway())
    try:
        yield
    finally:
        if not installation.gateway_role:
            asyncio.run(installation.manager.shutdown_gateway())
        plugins.uninstall()


def _case_of(request: pytest.FixtureRequest) -> Any:
    """The golden case a test is parametrized with, if any."""
    callspec = getattr(request.node, "callspec", None)
    return callspec.params.get("case") if callspec is not None else None


def _gateway_role_case(request: pytest.FixtureRequest) -> bool:
    """Whether the case runs on a gateway-role app (``seed.role`` or plugin)."""
    from . import plugins

    installation = plugins.active()
    if installation is not None:
        return installation.gateway_role
    seed = getattr(_case_of(request), "seed", None)
    return getattr(seed, "role", None) == "gateway"


def _run_as_gateway_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build the app as a dedicated gateway pod, with no NATS or DB monitor."""
    monkeypatch.setenv("PRELOOP_SERVICE_ROLE", "gateway")
    monkeypatch.setenv("DB_MONITORING_ENABLED", "false")
    monkeypatch.setattr("preloop.api.app.connect_nats", AsyncMock())
    monkeypatch.setattr("preloop.api.app.close_nats", AsyncMock())


@pytest.fixture(scope="session")
def revision() -> str:
    """Return the source revision to stamp onto recordings."""
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


class _SpecVersionProbe:
    """Transparent ASGI wrapper that records the served ``spec_version``.

    ``GatewayStreamingResponse.__call__`` branches on it
    (``services/gateway_streaming.py:92``), and ``TestClient`` sets no
    ``asgi`` scope key at all, so the gateway reads the ``"2.0"`` default and
    takes the pre-2.4 collapsing-task-group path. Recording the observed
    value keeps that limitation visible in every fixture rather than implied.
    """

    def __init__(self, app: Any, seen: dict[str, Any]) -> None:
        """Wrap ``app`` and write observations into ``seen``."""
        self._app = app
        self._seen = seen

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Observe the scope, then delegate untouched."""
        if scope.get("type") == "http":
            self._seen["spec_version"] = str(
                scope.get("asgi", {}).get("spec_version", "2.0")
            )
        await self._app(scope, receive, send)


@pytest.fixture()
def asgi_spec_version() -> dict[str, Any]:
    """Holder the probe writes the observed spec version into."""
    return {"spec_version": "2.0"}


@pytest.fixture()
def golden_client(
    app: fastapi.FastAPI,
    asgi_spec_version: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[TestClient]:
    """A client that reports which ASGI spec version the gateway served under.

    On a gateway-role case (a ``role: gateway`` plugin, or ``seed.role``)
    the lifespan runs with ``TESTING`` off, so it
    starts and stops the plugins as a deployed gateway does, and ``TESTING``
    is back on before any request: the indexing queues and the live price
    lookup read it per call and must not start real workers. The client
    carries ``golden_close_lifespan`` so the recorder can stop the app, and
    log the plugins' shutdown, before it collects the side effects. A
    startup failure is kept on ``golden_startup_error`` rather than raised:
    it is what such a case records.
    """
    client = TestClient(_SpecVersionProbe(app, asgi_spec_version))
    if not _gateway_role_case(request):
        with client:
            yield client
        return
    from preloop.config import settings

    monkeypatch.setattr(settings, "model_price_live_lookup_enabled", False)
    monkeypatch.setattr(settings, "model_price_refresh_url", "")
    stack = ExitStack()
    client.golden_startup_error = None  # type: ignore[attr-defined]
    client.golden_close_lifespan = stack.close  # type: ignore[attr-defined]
    monkeypatch.setenv("TESTING", "false")
    try:
        stack.enter_context(client)
    except Exception as exc:  # noqa: BLE001 - the failure is the recording
        client.golden_startup_error = exc  # type: ignore[attr-defined]
    finally:
        monkeypatch.setenv("TESTING", "true")
    try:
        yield client
    finally:
        stack.close()
