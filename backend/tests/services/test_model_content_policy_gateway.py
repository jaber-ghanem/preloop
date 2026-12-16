"""Gateway integration tests for model I/O content policies."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from anyio import to_thread

from preloop.services.model_gateway_auth import ModelGatewayAuthContext
from preloop.services.model_gateway_errors import ModelGatewayAPIError
from preloop.services.openai_gateway import OpenAIGatewayService
from preloop.services.policy.schema import ModelIORule, SensitiveDataConfig


def _service(account_id="account-1"):
    auth_context = ModelGatewayAuthContext(
        token="token",
        user=SimpleNamespace(id="user-1", account_id=account_id),
    )
    return OpenAIGatewayService(MagicMock(), auth_context)


def _ai_model():
    return SimpleNamespace(
        id="model-1",
        provider_name="openai",
        model_identifier="gpt-5",
        api_endpoint=None,
    )


def _deny_pii_rule():
    return ModelIORule.model_validate(
        {
            "id": "deny-pii",
            "target": "model.request",
            "detectors": {"pii": {"types": ["email"]}},
            "conditions": [
                {"expression": "pii.found == true", "action": "deny"},
            ],
        }
    )


def _deny_response_rule():
    return ModelIORule.model_validate(
        {
            "id": "deny-out",
            "target": "model.response",
            "detectors": {"pii": True},
            "conditions": [
                {"expression": "pii.found == true", "action": "deny"},
            ],
        }
    )


def test_request_deny_short_circuits_before_provider():
    service = _service()
    mock_call = MagicMock()
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(service, "_record_gateway_request"),
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_call_litellm", mock_call),
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            return_value=([_deny_pii_rule()], SensitiveDataConfig()),
        ),
    ):
        with pytest.raises(ModelGatewayAPIError) as exc_info:
            service.create_chat_completion(
                {
                    "model": "gpt-5",
                    "messages": [
                        {
                            "role": "user",
                            "content": "Write to alice@example.com",
                        }
                    ],
                }
            )
    mock_call.assert_not_called()
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "content_policy_denied"
    assert "deny-pii" in exc_info.value.message


@pytest.mark.parametrize("text_field", ["content", "reasoning_content", "reasoning"])
def test_response_deny_after_provider_returns(text_field: str) -> None:
    service = _service()
    upstream = {
        "id": "chatcmpl_1",
        "created": 1,
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "VALID",
                    text_field: "Email bob@example.com",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    mock_call = MagicMock(return_value=upstream)
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(service, "_record_gateway_request"),
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_call_litellm", mock_call),
        patch.object(service, "_is_openai_codex_model", return_value=False),
        patch.object(service, "_response_to_dict", return_value=upstream),
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            return_value=([_deny_response_rule()], SensitiveDataConfig()),
        ),
    ):
        with pytest.raises(ModelGatewayAPIError) as exc_info:
            service.create_chat_completion(
                {
                    "model": "gpt-5",
                    "messages": [{"role": "user", "content": "Hi"}],
                }
            )
    mock_call.assert_called_once()
    assert exc_info.value.code == "content_policy_denied"
    assert "deny-out" in exc_info.value.message


@pytest.mark.asyncio
async def test_require_approval_rejected_does_not_call_provider() -> None:
    service = _service()
    rule = ModelIORule.model_validate(
        {
            "id": "hold-req",
            "target": "model.request",
            "approval_workflow": "high-risk",
            "detectors": {"moderation": {"backend": "local"}},
            "conditions": [
                {"expression": "true", "action": "require_approval"},
            ],
        }
    )
    mock_call = MagicMock()
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(service, "_record_gateway_request"),
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_call_litellm", mock_call),
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            return_value=([rule], SensitiveDataConfig()),
        ),
        patch(
            "preloop.services.model_content_policy.hold_for_model_io_approval",
            return_value=False,
        ) as hold,
    ):
        with pytest.raises(ModelGatewayAPIError):
            await to_thread.run_sync(
                service.create_chat_completion,
                {
                    "model": "gpt-5",
                    "messages": [{"role": "user", "content": "Hi"}],
                },
            )
    hold.assert_called_once()
    mock_call.assert_not_called()


@pytest.mark.asyncio
async def test_require_approval_approved_continues_to_provider() -> None:
    service = _service()
    rule = ModelIORule.model_validate(
        {
            "id": "hold-out",
            "target": "model.response",
            "approval_workflow": "high-risk",
            "detectors": {"moderation": {"backend": "local"}},
            "conditions": [
                {"expression": "true", "action": "require_approval"},
            ],
        }
    )
    upstream = {
        "id": "chatcmpl_1",
        "created": 1,
        "choices": [
            {
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(service, "_record_gateway_request"),
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_call_litellm", return_value=upstream),
        patch.object(service, "_is_openai_codex_model", return_value=False),
        patch.object(service, "_response_to_dict", return_value=upstream),
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            return_value=([rule], SensitiveDataConfig()),
        ),
        patch(
            "preloop.services.model_content_policy.hold_for_model_io_approval",
            return_value=True,
        ),
    ):
        result = await to_thread.run_sync(
            service.create_chat_completion,
            {
                "model": "gpt-5",
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
    assert result["choices"][0]["message"]["content"] == "ok"


def test_streaming_request_deny_does_not_open_upstream():
    service = _service()
    mock_open = MagicMock()
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(service, "_record_gateway_request"),
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_open_upstream_stream", mock_open),
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            return_value=([_deny_pii_rule()], SensitiveDataConfig()),
        ),
    ):
        with pytest.raises(ModelGatewayAPIError):
            service.stream_chat_completion(
                {
                    "model": "gpt-5",
                    "messages": [{"role": "user", "content": "alice@example.com"}],
                }
            )
    mock_open.assert_not_called()


def test_streaming_policy_load_failure_stops_before_provider() -> None:
    """A failed policy preflight returns a clean failure without bypassing it."""
    from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

    service = _service()
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(service, "_record_gateway_request") as record,
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_open_upstream_stream") as upstream,
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            side_effect=SQLAlchemyTimeoutError("synthetic unavailable database"),
        ),
        pytest.raises(ModelGatewayAPIError) as error,
    ):
        service.stream_chat_completion(
            {"model": "gpt-5", "messages": [{"role": "user", "content": "Hi"}]}
        )
    assert error.value.status_code == 503
    assert error.value.code == "content_policy_unavailable"
    upstream.assert_not_called()
    record.assert_called_once()
    assert record.call_args.kwargs["status_code"] == 503


_BILLED_USAGE = {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}

_LEAKY_UPSTREAM = {
    "id": "chatcmpl_leak",
    "created": 1,
    "choices": [
        {
            "message": {"role": "assistant", "content": "Email bob@example.com"},
            "finish_reason": "stop",
        }
    ],
    "usage": _BILLED_USAGE,
}


def _refusal_row(route: str) -> dict:
    """Run one non-stream request whose answer the response policy refuses."""
    service = _service()
    rows: list[dict] = []
    with (
        patch.object(service, "_resolve_requested_model", return_value=_ai_model()),
        patch.object(service, "_check_budget", return_value=None),
        patch.object(
            service, "_record_gateway_request", side_effect=lambda **kw: rows.append(kw)
        ),
        patch.object(service, "_emit_gateway_request_started"),
        patch.object(service, "_deliver_operator_notes"),
        patch.object(service, "_call_litellm", MagicMock(return_value=_LEAKY_UPSTREAM)),
        patch.object(service, "_is_openai_codex_model", return_value=False),
        patch.object(service, "_anthropic_oauth_passthrough_token", return_value=None),
        patch.object(service, "_response_to_dict", return_value=_LEAKY_UPSTREAM),
        patch(
            "preloop.services.openai_gateway.should_use_responses_passthrough",
            return_value=False,
        ),
        patch(
            "preloop.services.model_content_policy.load_gateway_policy_blocks",
            return_value=([_deny_response_rule()], SensitiveDataConfig()),
        ),
    ):
        with pytest.raises(ModelGatewayAPIError) as exc_info:
            if route == "chat":
                service.create_chat_completion(
                    {"model": "gpt-5", "messages": [{"role": "user", "content": "Hi"}]}
                )
            elif route == "responses":
                service.create_response({"model": "gpt-5", "input": "Hi"})
            else:
                service.create_message(
                    {
                        "model": "gpt-5",
                        "max_tokens": 16,
                        "messages": [{"role": "user", "content": "Hi"}],
                    }
                )
    assert exc_info.value.code == "content_policy_denied"
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("route", ["chat", "responses", "anthropic"])
def test_response_deny_bills_the_upstream_tokens_without_the_answer(route: str):
    """The answer is withheld; the tokens it cost upstream are still billed."""
    row = _refusal_row(route)
    assert row["status_code"] == 403
    assert row["response_payload"] is None
    assert row["upstream_response"] == {"usage": _BILLED_USAGE}
    assert "bob@example.com" not in repr(row)


def test_other_route_errors_record_no_upstream_usage():
    from preloop.services.openai_gateway import _denied_usage_response

    error = ModelGatewayAPIError(
        status_code=502, error_type="api_error", message="boom", provider="openai"
    )
    assert _denied_usage_response(error) is None
