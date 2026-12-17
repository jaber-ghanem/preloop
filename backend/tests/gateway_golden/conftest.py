"""Fixtures for recording and replaying the golden wire corpus."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Iterator

import fastapi
import pytest
from fastapi.testclient import TestClient

from .upstream import GoldenUpstream

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def golden_upstream() -> Iterator[GoldenUpstream]:
    """Run one loopback upstream for the module."""
    with GoldenUpstream() as upstream:
        yield upstream


@pytest.fixture(autouse=True)
def _reset_golden_upstream(request: pytest.FixtureRequest) -> None:
    """Clear captured requests and scripted replies between cases."""
    if "golden_upstream" in request.fixturenames:
        request.getfixturevalue("golden_upstream").reset()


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
    governance for thirty, both keyed by account id; the H6 halt ancestry,
    the sensitive-data rule cache, the unpriced-model alert cooldown and the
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
        account_hooks.register_halt_ancestry(None)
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
    app: fastapi.FastAPI, asgi_spec_version: dict[str, Any]
) -> Iterator[TestClient]:
    """A client that reports which ASGI spec version the gateway served under."""
    with TestClient(_SpecVersionProbe(app, asgi_spec_version)) as client:
        yield client
