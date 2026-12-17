"""A metering plugin's refusal reaches the client in the client's protocol.

The plugin cannot know which gateway route it is answering: the guard is
handed only the model, and ``prepare`` only the LiteLLM kwargs. Its error is
built for the OpenAI route by default, so on the Anthropic route the client
got an OpenAI ``{"error": {...}}`` body instead of Anthropic's
``{"type": "error", "error": {...}}``. Core knows the route, so it renders
the refusal there, keeping the plugin's code, class and retry hints.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from preloop.services import hosted_spend_guard
from preloop.services.hosted_spend_guard import (
    HOSTED_TARIFF_UNCONFIGURED_CODE,
    guard_unmetered_hosted_call,
    hosted_tariff_unconfigured_error,
    in_gateway_dialect,
)
from preloop.services.model_gateway_errors import ModelGatewayAPIError
from preloop.services.upstream_errors import ERROR_CLASS_HOSTED_TARIFF_UNCONFIGURED


def _model() -> Any:
    model = MagicMock()
    model.meta_data = {"gateway": {"model_alias": "example/hosted"}}
    return model


def _refusing_meter(error: ModelGatewayAPIError) -> Any:
    meter = MagicMock()
    meter.guard_unmetered.side_effect = error
    manager = MagicMock()
    manager.get_service.return_value = meter
    return manager


def test_guard_refusal_is_rendered_for_the_anthropic_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_error = hosted_tariff_unconfigured_error(_model())
    monkeypatch.setattr(
        hosted_spend_guard, "get_plugin_manager", lambda: _refusing_meter(plugin_error)
    )
    monkeypatch.setattr(
        "preloop.services.billing_enforcement.entitlements_enforced", lambda _a: True
    )

    with pytest.raises(ModelGatewayAPIError) as raised:
        guard_unmetered_hosted_call(_model(), account_id="acct", provider="anthropic")

    error = raised.value
    assert error.provider == "anthropic"
    assert error.error_type == "api_error"
    assert error.code == HOSTED_TARIFF_UNCONFIGURED_CODE
    assert error.error_class == ERROR_CLASS_HOSTED_TARIFF_UNCONFIGURED
    assert error.terminal is True
    assert error.status_code == 503


def test_the_openai_route_keeps_the_plugin_error_as_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_error = hosted_tariff_unconfigured_error(_model())
    monkeypatch.setattr(
        hosted_spend_guard, "get_plugin_manager", lambda: _refusing_meter(plugin_error)
    )
    monkeypatch.setattr(
        "preloop.services.billing_enforcement.entitlements_enforced", lambda _a: True
    )

    with pytest.raises(ModelGatewayAPIError) as raised:
        guard_unmetered_hosted_call(_model(), account_id="acct")

    assert raised.value is plugin_error


def test_a_default_error_type_follows_the_dialect() -> None:
    error = ModelGatewayAPIError(provider="openai", status_code=402, message="Pay.")

    rendered = in_gateway_dialect(error, "anthropic")

    assert rendered.provider == "anthropic"
    assert (
        rendered.error_type
        == ModelGatewayAPIError(
            provider="anthropic", status_code=402, message="Pay."
        ).error_type
    )


def test_a_deliberate_error_type_is_kept() -> None:
    error = ModelGatewayAPIError(
        provider="openai",
        status_code=429,
        message="Reserved.",
        error_type="billing_error",
        code="hosted_credit_reserved",
        retry_after_seconds=2,
    )

    rendered = in_gateway_dialect(error, "gemini")

    assert rendered.provider == "gemini"
    assert rendered.error_type == "billing_error"
    assert rendered.code == "hosted_credit_reserved"
    assert rendered.retry_after_seconds == 2
