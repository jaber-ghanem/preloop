"""The Rust gateway's native Responses handoff gives the same result as Python.

Each test runs one request two ways against the same fake upstream:

- in process, as every client gets it today;
- through the handoff: the Rust gateway's internal call gets the upstream
  request back, makes it (simulated here), and reports what came back to
  ``/internal/gateway/record``.

Both must make the same upstream request, give the client the same answer
and write the same usage row.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import MagicMock, patch

import httpx
import pytest

from preloop.api.endpoints.openai_gateway import get_model_gateway_auth_context
from preloop.config import settings
from preloop.models.crud import crud_ai_model
from preloop.models.models.api_usage import ApiUsage
from preloop.services.gateway_internal import (
    INTERNAL_AUTH_HEADER,
    StateEncodingError,
    internal_auth_value,
)
from preloop.services.gateway_native_handoff import (
    HANDOFF_HEADER,
    RECORD_ACTION_HEADER,
)
from preloop.services.model_gateway_auth import ModelGatewayAuthContext
from preloop.services.openai_responses_passthrough import reset_capability_cache

UPSTREAM_KEY = "upstream-key-placeholder"
BASE_URL = "https://llm.example.com/v1"
MODEL_ID = "example-model-1"
ALIAS = "example-native"

# Columns that differ between any two requests, however they were served.
_VOLATILE_COLUMNS = {"id", "timestamp", "duration"}
_VOLATILE_META = {
    "gateway_request_id",
    "request_id",
    "first_model_response_at",
    "first_response_at",
    "latency_ms",
    "duration_ms",
    "ttft_ms",
}


@pytest.fixture(autouse=True)
def _clean_capability_cache() -> Iterator[None]:
    reset_capability_cache()
    yield
    reset_capability_cache()


@pytest.fixture(autouse=True)
def _no_retry_sleep() -> Iterator[None]:
    with patch("preloop.services.openai_gateway._sleep_before_upstream_retry"):
        yield


@pytest.fixture
def native_model(app, db_session, test_user):
    crud_ai_model.create_with_account(
        db=db_session,
        obj_in={
            "name": "Example native",
            "provider_name": "openai-compatible",
            "model_identifier": MODEL_ID,
            "api_endpoint": BASE_URL,
            "api_key": UPSTREAM_KEY,
            "meta_data": {
                "gateway": {
                    "enabled": True,
                    "model_alias": ALIAS,
                    "provider_adapter": "preloop",
                },
                "pricing": {"input_price_per_1k": 0.01, "output_price_per_1k": 0.02},
            },
            "is_default": True,
        },
        account_id=test_user.account_id,
    )
    app.dependency_overrides[get_model_gateway_auth_context] = lambda: (
        ModelGatewayAuthContext(token="gateway-token", user=test_user)
    )
    with patch("preloop.services.openai_gateway.get_secret_service") as secrets:
        secrets.return_value.resolve_ai_model_credentials.return_value = MagicMock(
            credential_type="api_key", value=UPSTREAM_KEY
        )
        yield


def _internal_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    return {
        **_client_headers(extra),
        INTERNAL_AUTH_HEADER: internal_auth_value(settings.security.secret_key),
    }


def _client_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    return {"Authorization": "Bearer ignored", **(extra or {})}


# With and without an explicit runtime session, which adds session state.
SESSION_VARIANTS = pytest.mark.parametrize(
    "extra_headers",
    [None, {"X-Preloop-Session-Id": "handoff-session-1"}],
    ids=["no-session", "session"],
)


# --- fake upstream ---------------------------------------------------------


def _json_upstream(status: int, payload: Any) -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.headers = httpx.Headers({"x-request-id": "req-1"})
    text = json.dumps(payload) if not isinstance(payload, str) else payload
    response.text = text
    if isinstance(payload, str):
        response.json.side_effect = ValueError("not json")
    else:
        response.json.return_value = payload
    response.read.return_value = text.encode()
    return response


def _stream_upstream(status: int, chunks: List[str], fail: Optional[Exception] = None):
    response = MagicMock()
    response.status_code = status
    response.headers = httpx.Headers({})

    def iter_text() -> Iterator[str]:
        yield from chunks
        if fail is not None:
            raise fail

    response.iter_text.side_effect = iter_text
    response.read.return_value = "".join(chunks).encode()
    return response


def _upstream_client(*responses: MagicMock) -> MagicMock:
    client = MagicMock()
    client.post.side_effect = list(responses)
    client.send.side_effect = list(responses)
    return client


def _patch_upstream(client: MagicMock):
    return patch(
        "preloop.services.openai_gateway._openai_passthrough_http_client",
        return_value=client,
    )


RESPONSE_OBJECT = {
    "id": "resp_1",
    "object": "response",
    "status": "completed",
    "model": MODEL_ID,
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hello"}],
        }
    ],
    "usage": {"input_tokens": 11, "output_tokens": 5, "total_tokens": 16},
}

STREAM_FRAMES = [
    'event: response.created\ndata: {"type":"response.created","response":'
    '{"id":"resp_s","status":"in_progress"}}\n\n',
    'event: response.output_text.delta\ndata: {"type":'
    '"response.output_text.delta","delta":"Hel"}\n\n',
    'event: response.output_text.delta\ndata: {"type":'
    '"response.output_text.delta","delta":"lo"}\n\n',
    'event: response.completed\ndata: {"type":"response.completed","response":'
    '{"id":"resp_s","status":"completed","usage":{"input_tokens":9,'
    '"output_tokens":4,"total_tokens":13}}}\n\n',
]


# --- simulated Rust gateway ------------------------------------------------


def _record(client, report: Dict[str, Any], *, headers=None):
    return client.post(
        "/internal/gateway/record",
        headers=headers if headers is not None else _internal_headers(),
        json={"elapsed_ms": 5, **report},
    )


def _handoff(
    client, payload: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    response = client.post(
        "/openai/v1/responses", headers=_internal_headers(extra_headers), json=payload
    )
    assert response.status_code == 200, response.text
    assert response.headers.get(HANDOFF_HEADER) == "1", response.text
    return response.json()


def _report_response(state: str, upstream: MagicMock) -> Dict[str, Any]:
    return {
        "state": state,
        "phase": "response",
        "upstream": {
            "status": upstream.status_code,
            "headers": list(upstream.headers.items()),
            "body": upstream.text,
        },
    }


# --- comparison --------------------------------------------------------------


def _last_row(db_session) -> ApiUsage:
    db_session.expire_all()
    row = (
        db_session.query(ApiUsage)
        .filter(ApiUsage.endpoint == "/openai/v1/responses")
        .order_by(ApiUsage.timestamp.desc())
        .first()
    )
    assert row is not None
    return row


def _row_facts(row: ApiUsage) -> Dict[str, Any]:
    facts = {
        column.name: getattr(row, column.name)
        for column in ApiUsage.__table__.columns
        if column.name not in _VOLATILE_COLUMNS
    }
    meta = dict(facts.pop("meta_data") or {})
    facts["meta_data"] = {
        key: value for key, value in meta.items() if key not in _VOLATILE_META
    }
    return facts


def _assert_same_row(direct: ApiUsage, handed_off: ApiUsage) -> None:
    assert direct.id != handed_off.id
    expected, actual = _row_facts(direct), _row_facts(handed_off)
    meta_expected = expected.pop("meta_data")
    meta_actual = actual.pop("meta_data")
    assert actual == expected
    assert meta_actual == meta_expected


# Every request gets its own gateway request id, and errors carry it.
_REQUEST_ID = re.compile(r'"request_id": ?"[0-9a-f]{32}"')


def _without_request_id(text: str) -> str:
    return _REQUEST_ID.sub('"request_id":"<id>"', text)


def _client_view(response) -> Dict[str, Any]:
    headers = {
        key.lower(): value
        for key, value in response.headers.items()
        if key.lower().startswith("x-preloop-")
        and key.lower() not in {"x-preloop-usage-id", RECORD_ACTION_HEADER}
    }
    return {
        "status": response.status_code,
        "body": _without_request_id(response.text),
        "headers": headers,
    }


# --- tests -------------------------------------------------------------------


@SESSION_VARIANTS
def test_non_streamed_success(client, db_session, native_model, extra_headers):
    payload = {"model": ALIAS, "input": "Say hello"}
    upstream = _upstream_client(_json_upstream(200, RESPONSE_OBJECT))
    with _patch_upstream(upstream):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(extra_headers), json=payload
        )
    direct_row = _last_row(db_session)
    sent = upstream.post.call_args.kwargs

    handoff = _handoff(client, payload, extra_headers)
    request = handoff["upstream"]
    assert request["url"] == upstream.post.call_args.args[0]
    assert request["headers"] == sent["headers"]
    assert request["body"] == sent["json"]
    assert request["stream"] is False
    # A custom endpoint: the operator's TLS override applies, as in process.
    assert request["custom_tls"] is True
    answer = _record(
        client, _report_response(handoff["state"], _json_upstream(200, RESPONSE_OBJECT))
    )

    assert answer.headers[RECORD_ACTION_HEADER] == "respond"
    assert _client_view(answer) == _client_view(direct)
    assert answer.headers["x-preloop-usage-id"] == str(_last_row(db_session).id)
    _assert_same_row(direct_row, _last_row(db_session))


@SESSION_VARIANTS
def test_streamed_success(client, db_session, native_model, extra_headers):
    payload = {"model": ALIAS, "input": "Say hello", "stream": True}
    upstream = _upstream_client(_stream_upstream(200, STREAM_FRAMES))
    with _patch_upstream(upstream):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(extra_headers), json=payload
        )
    assert direct.text == "".join(STREAM_FRAMES)
    direct_row = _last_row(db_session)

    handoff = _handoff(client, payload, extra_headers)
    request = handoff["upstream"]
    assert request["stream"] is True
    assert request["body"] == upstream.build_request.call_args.kwargs["json"]
    assert request["headers"] == upstream.build_request.call_args.kwargs["headers"]
    # Rust relays the frames verbatim, then reports them.
    answer = _record(
        client,
        {
            "state": handoff["state"],
            "phase": "stream",
            "frames": STREAM_FRAMES,
            "terminal_sent": True,
            "ended": "complete",
            "first_byte_unix": 1_800_000_000.5,
        },
    )
    assert answer.status_code == 204
    assert answer.headers[RECORD_ACTION_HEADER] == "done"
    assert handoff["response_headers"] == {
        k: v for k, v in direct.headers.items() if k.lower().startswith("x-preloop-")
    }
    _assert_same_row(direct_row, _last_row(db_session))


def test_terminal_upstream_error(client, db_session, native_model):
    payload = {"model": ALIAS, "input": "Say hello"}
    error_body = {"error": {"message": "bad key", "type": "invalid_request_error"}}
    with _patch_upstream(_upstream_client(_json_upstream(401, error_body))):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(), json=payload
        )
    assert direct.status_code == 401
    direct_row = _last_row(db_session)

    handoff = _handoff(client, payload)
    answer = _record(
        client, _report_response(handoff["state"], _json_upstream(401, error_body))
    )
    assert answer.headers[RECORD_ACTION_HEADER] == "respond"
    assert _client_view(answer) == _client_view(direct)
    _assert_same_row(direct_row, _last_row(db_session))


def test_transient_error_is_retried(client, db_session, native_model):
    payload = {"model": ALIAS, "input": "Say hello"}
    busy = {"error": {"message": "overloaded", "type": "server_error"}}
    with _patch_upstream(
        _upstream_client(
            _json_upstream(502, busy), _json_upstream(200, RESPONSE_OBJECT)
        )
    ):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(), json=payload
        )
    assert direct.status_code == 200
    direct_row = _last_row(db_session)

    handoff = _handoff(client, payload)
    retry = _record(
        client, _report_response(handoff["state"], _json_upstream(502, busy))
    )
    assert retry.headers[RECORD_ACTION_HEADER] == "retry"
    instruction = retry.json()
    assert instruction["delay_s"] >= 0
    assert instruction["state"] != handoff["state"]
    answer = _record(
        client,
        _report_response(instruction["state"], _json_upstream(200, RESPONSE_OBJECT)),
    )
    assert _client_view(answer) == _client_view(direct)
    _assert_same_row(direct_row, _last_row(db_session))


def test_transport_error_is_retried_then_final(client, db_session, native_model):
    payload = {"model": ALIAS, "input": "Say hello"}
    failing = MagicMock()
    failing.post.side_effect = httpx.ConnectError("connection refused")
    with _patch_upstream(failing):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(), json=payload
        )
    direct_row = _last_row(db_session)
    attempts = failing.post.call_count
    assert attempts > 1

    state = _handoff(client, payload)["state"]
    for _ in range(attempts - 1):
        retry = _record(
            client,
            {
                "state": state,
                "phase": "response",
                "transport_error": "connect",
                "message": "connection refused",
            },
        )
        assert retry.headers[RECORD_ACTION_HEADER] == "retry"
        state = retry.json()["state"]
    answer = _record(
        client,
        {
            "state": state,
            "phase": "response",
            "transport_error": "connect",
            "message": "connection refused",
        },
    )
    assert answer.headers[RECORD_ACTION_HEADER] == "respond"
    assert _client_view(answer) == _client_view(direct)
    _assert_same_row(direct_row, _last_row(db_session))


def test_missing_responses_endpoint_falls_back_to_transcode(
    client, db_session, native_model
):
    payload = {"model": ALIAS, "input": "Say hello"}
    completion = {
        "id": "chatcmpl_1",
        "created": 1710000000,
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    with (
        _patch_upstream(_upstream_client(_json_upstream(404, "not found"))),
        patch(
            "preloop.services.openai_gateway.litellm.completion",
            return_value=completion,
        ),
    ):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(), json=payload
        )
    assert direct.status_code == 200
    direct_row = _last_row(db_session)
    reset_capability_cache()

    handoff = _handoff(client, payload)
    with patch(
        "preloop.services.openai_gateway.litellm.completion", return_value=completion
    ):
        answer = _record(
            client, _report_response(handoff["state"], _json_upstream(404, "not found"))
        )
    assert answer.headers[RECORD_ACTION_HEADER] == "respond"
    direct_body, handed_body = direct.json(), answer.json()
    # The transcode mints its own response id and creation time.
    for body in (direct_body, handed_body):
        body.pop("id", None)
        body.pop("created_at", None)
    assert handed_body == direct_body
    _assert_same_row(direct_row, _last_row(db_session))
    # The next request goes straight to the transcode, in Python.
    with patch(
        "preloop.services.openai_gateway.litellm.completion", return_value=completion
    ):
        again = client.post(
            "/openai/v1/responses", headers=_internal_headers(), json=payload
        )
    assert HANDOFF_HEADER not in again.headers


def test_stream_failing_mid_way(client, db_session, native_model):
    payload = {"model": ALIAS, "input": "Say hello", "stream": True}
    partial = STREAM_FRAMES[:2]
    with _patch_upstream(
        _upstream_client(_stream_upstream(200, partial, fail=httpx.ReadError("reset")))
    ):
        direct = client.post(
            "/openai/v1/responses", headers=_client_headers(), json=payload
        )
    direct_row = _last_row(db_session)

    handoff = _handoff(client, payload)
    answer = _record(
        client,
        {
            "state": handoff["state"],
            "phase": "stream",
            "frames": partial,
            "terminal_sent": False,
            "ended": "upstream_error",
            "error": {"transport_error": "read", "message": "reset"},
        },
    )
    assert answer.headers[RECORD_ACTION_HEADER] == "append"
    assert _without_request_id("".join(partial) + answer.text) == _without_request_id(
        direct.text
    )
    _assert_same_row(direct_row, _last_row(db_session))


def test_client_gone_mid_stream_is_billed_as_cancelled(
    client, db_session, native_model
):
    handoff = _handoff(client, {"model": ALIAS, "input": "Say hello", "stream": True})
    answer = _record(
        client,
        {
            "state": handoff["state"],
            "phase": "stream",
            "frames": STREAM_FRAMES[:2],
            "terminal_sent": False,
            "ended": "client_gone",
        },
    )
    assert answer.status_code == 204
    row = _last_row(db_session)
    assert row.status_code == 499
    assert row.error_class == "client_cancelled"


def test_client_gone_after_the_terminal_event_is_a_success(
    client, db_session, native_model
):
    handoff = _handoff(client, {"model": ALIAS, "input": "Say hello", "stream": True})
    _record(
        client,
        {
            "state": handoff["state"],
            "phase": "stream",
            "frames": STREAM_FRAMES,
            "terminal_sent": True,
            "ended": "client_gone",
        },
    )
    row = _last_row(db_session)
    assert row.status_code == 200
    assert (row.prompt_tokens, row.completion_tokens) == (9, 4)


@pytest.mark.parametrize(
    "blocker",
    [
        "preloop.services.gateway_native_handoff._has_response_rules",
        "preloop.services.gateway_native_handoff._has_hosted_metering",
    ],
)
def test_python_serves_when_something_must_see_the_output(
    client, db_session, native_model, blocker
):
    payload = {"model": ALIAS, "input": "Say hello"}
    with (
        patch(blocker, return_value=True),
        _patch_upstream(_upstream_client(_json_upstream(200, RESPONSE_OBJECT))),
    ):
        response = client.post(
            "/openai/v1/responses", headers=_internal_headers(), json=payload
        )
    assert HANDOFF_HEADER not in response.headers
    assert response.json()["id"] == "resp_1"


def test_python_serves_when_state_cannot_be_carried(client, db_session, native_model):
    payload = {"model": ALIAS, "input": "Say hello"}
    with (
        patch(
            "preloop.services.gateway_native_handoff.seal_state",
            side_effect=StateEncodingError("cannot carry"),
        ),
        _patch_upstream(_upstream_client(_json_upstream(200, RESPONSE_OBJECT))),
    ):
        response = client.post(
            "/openai/v1/responses", headers=_internal_headers(), json=payload
        )
    assert HANDOFF_HEADER not in response.headers
    assert response.json()["id"] == "resp_1"


@pytest.mark.parametrize("key", [None, "", "0" * 64])
def test_only_the_internal_key_gets_a_handoff(client, db_session, native_model, key):
    headers = _client_headers()
    if key is not None:
        headers[INTERNAL_AUTH_HEADER] = key
    with _patch_upstream(_upstream_client(_json_upstream(200, RESPONSE_OBJECT))):
        response = client.post(
            "/openai/v1/responses",
            headers=headers,
            json={"model": ALIAS, "input": "hi"},
        )
    assert HANDOFF_HEADER not in response.headers
    assert response.json()["id"] == "resp_1"


def test_handoff_does_not_leak_the_internal_key_or_put_secrets_in_state(
    client, db_session, native_model
):
    handoff = _handoff(client, {"model": ALIAS, "input": "Say hello"})
    key = internal_auth_value(settings.security.secret_key)
    upstream_headers = {k.lower(): v for k, v in handoff["upstream"]["headers"].items()}
    assert INTERNAL_AUTH_HEADER not in upstream_headers
    assert key not in json.dumps(handoff["upstream"])
    assert UPSTREAM_KEY not in handoff["state"]
    assert upstream_headers["authorization"] == f"Bearer {UPSTREAM_KEY}"


def test_record_requires_the_internal_key(client, db_session, native_model):
    handoff = _handoff(client, {"model": ALIAS, "input": "Say hello"})
    report = _report_response(handoff["state"], _json_upstream(200, RESPONSE_OBJECT))
    assert _record(client, report, headers={}).status_code == 404
    assert (
        _record(client, report, headers={INTERNAL_AUTH_HEADER: "0" * 64}).status_code
        == 404
    )


@pytest.mark.parametrize(
    "report",
    [
        {"state": "not-a-token", "phase": "response"},
        {"phase": "response"},
    ],
)
def test_record_refuses_a_bad_state(client, db_session, native_model, report):
    assert _record(client, report).status_code == 400


def test_record_refuses_a_report_that_does_not_fit(client, db_session, native_model):
    handoff = _handoff(client, {"model": ALIAS, "input": "Say hello"})
    response = _record(
        client,
        {
            "state": handoff["state"],
            "phase": "stream",
            "frames": [],
            "ended": "complete",
        },
    )
    assert response.status_code == 400


def test_transcode_models_are_served_in_python(client, db_session, test_user, app):
    crud_ai_model.create_with_account(
        db=db_session,
        obj_in={
            "name": "Transcoded",
            "provider_name": "openai",
            "model_identifier": "gpt-5",
            "api_key": "provider-secret",
            "meta_data": {
                "gateway": {
                    "enabled": True,
                    "model_alias": "openai/gpt-5",
                    "provider_adapter": "preloop",
                    "responses_api": "transcode",
                }
            },
            "is_default": True,
        },
        account_id=test_user.account_id,
    )
    app.dependency_overrides[get_model_gateway_auth_context] = lambda: (
        ModelGatewayAuthContext(token="gateway-token", user=test_user)
    )
    with patch(
        "preloop.services.openai_gateway.litellm.completion",
        return_value={
            "id": "chatcmpl_1",
            "created": 1710000000,
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    ):
        response = client.post(
            "/openai/v1/responses",
            headers=_internal_headers(),
            json={"model": "openai/gpt-5", "input": "hi"},
        )
    assert HANDOFF_HEADER not in response.headers
    assert response.json()["output_text"] == "ok"
