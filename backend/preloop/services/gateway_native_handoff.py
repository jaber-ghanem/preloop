"""Let the Rust gateway make native Responses calls that Python decided on.

The Rust gateway sends ``POST /openai/v1/responses`` to the Python gateway
route with the internal key. Python runs the request exactly as it always
has: authentication, model resolution, kill switch, budget, request policy,
operator notes. When it reaches the native Responses passthrough, the point
where it would call the upstream, it hands back the upstream request
instead (:class:`NativeHandoff`). Every other branch is served by Python
as before, in that same call.

Rust then makes the upstream call, relays the answer to the client, and
reports what happened to ``POST /internal/gateway/record``. ``record``
rebuilds the request's service from the sealed state and runs the same code
that follows the upstream call in process: retry decisions, error mapping,
the missing-endpoint fallback, response policy and usage recording.

A request is handed off only when nothing between the upstream bytes and
the client needs Python: no hosted-spend metering wrapped around the call,
no ``model.response`` rule that reads the output, and every piece of state
fits in the sealed token. Otherwise Python serves it in process.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Mapping, Optional

import httpx

from preloop.services.gateway_internal import (
    StateEncodingError,
    open_state,
    seal_state,
)

if TYPE_CHECKING:
    from preloop.services.model_gateway_errors import ModelGatewayAPIError
    from preloop.services.model_gateway_budget import BudgetCheckResult
    from preloop.services.gateway_execution import GatewayModel
    from preloop.services.openai_gateway import OpenAIGatewayService

logger = logging.getLogger(__name__)

#: Marks Python's answer as a handoff rather than the client's response.
HANDOFF_HEADER = "x-preloop-gateway-handoff"
#: Names what ``record`` wants Rust to do next.
RECORD_ACTION_HEADER = "x-preloop-gateway-record"

#: Rust retries the upstream call after ``delay_s`` with the new state.
ACTION_RETRY = "retry"
#: The answer is the client's whole response; relay it as is.
ACTION_RESPOND = "respond"
#: The answer is bytes to append to the client stream already open.
ACTION_APPEND = "append"
#: Nothing more to send.
ACTION_DONE = "done"

# Service attributes that are process resources, not request state. They are
# rebuilt for the record call rather than carried.
_NOT_CARRIED = frozenset(
    {
        "_db",
        "_db_bind",
        "upstream_backend",
        "budget_enforcer",
        "_execution_credential_masker",
        "_deferred_stream_record",
        "_request_perf_start",
    }
)

_TRANSPORT_ERRORS: Dict[str, type[httpx.HTTPError]] = {
    "connect": httpx.ConnectError,
    "connect_timeout": httpx.ConnectTimeout,
    "read_timeout": httpx.ReadTimeout,
    "write_timeout": httpx.WriteTimeout,
    "pool_timeout": httpx.PoolTimeout,
    "protocol": httpx.RemoteProtocolError,
    "read": httpx.ReadError,
    "write": httpx.WriteError,
}


@dataclass(frozen=True)
class NativeHandoff:
    """An upstream request for the Rust gateway to make on Python's behalf."""

    url: str
    headers: Dict[str, str]
    body: Dict[str, Any]
    stream: bool
    state: str
    #: The upstream is a custom endpoint, so the operator's TLS override
    #: (``PRELOOP_SSL_VERIFY`` or a CA bundle) applies to it, as it does to
    #: the in-process passthrough client.
    custom_tls: bool = False

    def to_payload(self) -> Dict[str, Any]:
        """Return the JSON body Rust reads."""
        return {
            "upstream": {
                "method": "POST",
                "url": self.url,
                "headers": self.headers,
                "body": self.body,
                "stream": self.stream,
                "custom_tls": self.custom_tls,
            },
            "state": self.state,
        }


class NativeHandoffReady(Exception):  # noqa: N818 - control flow, not a failure
    """Raised through the service when a request is handed to Rust.

    An exception rather than a return value: the service methods keep their
    return types, and none of their ``except ModelGatewayAPIError`` blocks
    mistake a handoff for a failure.
    """

    def __init__(self, handoff: NativeHandoff) -> None:
        super().__init__("native upstream call handed to the Rust gateway")
        self.handoff = handoff


class RecordRequestError(ValueError):
    """The record call is not shaped as the contract says."""


def _secret_key() -> str:
    from preloop.config import settings

    return settings.security.secret_key


def _has_response_rules(service: OpenAIGatewayService, ai_model: GatewayModel) -> bool:
    from preloop.services.model_content_policy import _load_gateway_policy_rules

    rules = _load_gateway_policy_rules(service, ai_model=ai_model, provider="openai")
    return any(rule.enabled and str(rule.target) == "model.response" for rule in rules)


def _has_hosted_metering() -> bool:
    from preloop.plugins import get_plugin_manager

    return get_plugin_manager().get_service("hosted_spend") is not None


def offer_responses_handoff(
    service: OpenAIGatewayService,
    ai_model: GatewayModel,
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    *,
    budget_result: Optional[BudgetCheckResult],
    started_at: float,
    stream: bool,
) -> Optional[NativeHandoff]:
    """Build the handoff for a native Responses call, when one is allowed.

    Called where the service would otherwise open the upstream call.

    Args:
        service: The request's gateway service.
        ai_model: The resolved model.
        payload: The request payload, after preflight.
        messages: The normalized messages (for the transcode fallback).
        budget_result: The budget preflight result.
        started_at: ``time.perf_counter()`` when the request began.
        stream: Whether the client asked for a stream.

    Returns:
        The handoff, or ``None`` when Python must make the call itself.

    Raises:
        ModelGatewayAPIError: When the upstream request cannot be built (for
            example missing credentials); the caller records it as before.
    """
    if not getattr(service, "_native_handoff_requested", False):
        return None
    if _has_hosted_metering() or _has_response_rules(service, ai_model):
        return None
    url, headers, body = service._prepare_openai_responses_passthrough(
        ai_model, payload, stream=stream
    )
    now = time.perf_counter()
    state = {
        "service": {
            name: value
            for name, value in vars(service).items()
            if name not in _NOT_CARRIED
        },
        "model": ai_model,
        "payload": payload,
        "messages": messages,
        "budget_result": budget_result,
        "stream": stream,
        "attempt": 0,
        "elapsed_s": now - started_at,
        "request_elapsed_s": now - getattr(service, "_request_perf_start", started_at),
    }
    try:
        token = seal_state(state, _secret_key())
    except StateEncodingError as exc:
        # Fail safe: serving in process is always correct, only slower.
        logger.warning(
            "Native Responses handoff skipped; request state not carried: %s", exc
        )
        return None
    return NativeHandoff(
        url=url,
        headers=headers,
        body=body,
        stream=stream,
        state=token,
        custom_tls=bool(getattr(ai_model, "api_endpoint", None)),
    )


@dataclass
class RestoredRequest:
    """A gateway request rebuilt from a sealed state for ``record``."""

    service: OpenAIGatewayService
    ai_model: GatewayModel
    payload: Dict[str, Any]
    messages: List[Dict[str, Any]]
    budget_result: Optional[BudgetCheckResult]
    stream: bool
    attempt: int
    started_at: float
    raw_state: Dict[str, Any]


def restore_request(
    token: str,
    *,
    db: Any,
    budget_enforcer: Any,
    elapsed_since_handoff_s: float,
) -> RestoredRequest:
    """Rebuild a handed-off request's service on this replica.

    Args:
        token: The sealed state from the handoff (or a retry).
        db: The request's database session (only its bind is kept).
        budget_enforcer: The budget enforcer dependency.
        elapsed_since_handoff_s: Seconds Rust spent since it got the handoff.

    Returns:
        The rebuilt request.

    Raises:
        InvalidStateTokenError: When the token cannot be opened.
    """
    from preloop.services.openai_gateway import (
        OpenAIGatewayService,
        get_model_gateway_backend,
    )

    state = open_state(token, _secret_key())
    service = OpenAIGatewayService.__new__(OpenAIGatewayService)
    service.__dict__.update(state["service"])
    service._owns_db_session = True
    service._db_bind = db.get_bind()
    service._db = None
    service.upstream_backend = get_model_gateway_backend()
    service.budget_enforcer = budget_enforcer
    service._deferred_stream_record = None
    now = time.perf_counter()
    service._request_perf_start = now - (
        float(state["request_elapsed_s"]) + elapsed_since_handoff_s
    )
    return RestoredRequest(
        service=service,
        ai_model=state["model"],
        payload=state["payload"],
        messages=state["messages"],
        budget_result=state["budget_result"],
        stream=bool(state["stream"]),
        attempt=int(state["attempt"]),
        started_at=now - (float(state["elapsed_s"]) + elapsed_since_handoff_s),
        raw_state=state,
    )


def reseal_for_retry(restored: RestoredRequest, elapsed_since_handoff_s: float) -> str:
    """Seal the state again for the next upstream attempt."""
    state = dict(restored.raw_state)
    state["attempt"] = restored.attempt + 1
    state["elapsed_s"] = float(state["elapsed_s"]) + elapsed_since_handoff_s
    state["request_elapsed_s"] = (
        float(state["request_elapsed_s"]) + elapsed_since_handoff_s
    )
    return seal_state(state, _secret_key())


def observe_first_byte(service: OpenAIGatewayService, first_byte_unix: Any) -> None:
    """Note when the upstream's first body byte arrived, as Rust saw it."""
    if service._first_model_response_at is not None:
        return
    if isinstance(first_byte_unix, (int, float)) and not isinstance(
        first_byte_unix, bool
    ):
        service._first_model_response_at = datetime.fromtimestamp(
            float(first_byte_unix), timezone.utc
        ).isoformat()


def upstream_failure(
    service: OpenAIGatewayService, outcome: Mapping[str, Any]
) -> Optional[Exception]:
    """Turn a reported upstream answer into the exception Python would see.

    Args:
        service: The rebuilt service.
        outcome: ``{"transport_error": kind}`` or ``{"status", "headers",
            "body"}`` for an upstream that answered with an error status.

    Returns:
        The exception, or ``None`` when the upstream answered successfully.

    Raises:
        RecordRequestError: When the outcome names an unknown error kind.
    """
    kind = outcome.get("transport_error")
    if kind is not None:
        if kind == "closed_before_body":
            return httpx.RemoteProtocolError(
                "Upstream closed Responses stream before any body data"
            )
        error_type = _TRANSPORT_ERRORS.get(str(kind))
        if error_type is None:
            raise RecordRequestError(f"unknown transport error kind: {kind}")
        return error_type(str(outcome.get("message") or kind))
    status = int(outcome.get("status") or 0)
    if status < 400:
        return None
    return service._openai_passthrough_raw_error(
        status,
        str(outcome.get("body") or ""),
        httpx.Headers(_header_items(outcome.get("headers"))),
    )


def _header_items(raw: Any) -> List[tuple[str, str]]:
    if isinstance(raw, Mapping):
        return [(str(k), str(v)) for k, v in raw.items()]
    if isinstance(raw, list):
        return [(str(k), str(v)) for k, v in raw]
    return []


def upstream_headers(outcome: Mapping[str, Any]) -> httpx.Headers:
    """The upstream response headers Rust reported."""
    return httpx.Headers(_header_items(outcome.get("headers")))


def parse_native_body(body: Any) -> Dict[str, Any]:
    """Parse a successful native Responses body as the in-process call does.

    Raises:
        ModelGatewayAPIError: On invalid JSON or an unexpected shape.
    """
    from preloop.services.model_gateway_errors import ModelGatewayAPIError

    try:
        parsed = json.loads(body if isinstance(body, str) else "")
    except ValueError as exc:
        raise ModelGatewayAPIError(
            provider="openai",
            status_code=502,
            message="Gateway upstream error: invalid JSON from upstream",
        ) from exc
    if not isinstance(parsed, dict):
        raise ModelGatewayAPIError(
            provider="openai",
            status_code=502,
            message="Gateway upstream error: unexpected upstream response shape",
        )
    return parsed


@dataclass
class RecordAnswer:
    """What ``record`` tells the Rust gateway to do next.

    Exactly one body is set: ``json_body`` (a retry instruction, the client's
    JSON response, or its error), ``stream`` (the client's streamed response
    from the transcode fallback) or ``append`` (frames to add to the client
    stream already open).
    """

    action: str
    status_code: int = 200
    headers: Dict[str, str] = field(default_factory=dict)
    json_body: Optional[Any] = None
    stream: Optional[Iterator[str]] = None
    append: Optional[List[str]] = None
    served: bool = False


def _error_answer(exc: ModelGatewayAPIError) -> RecordAnswer:
    return RecordAnswer(
        action=ACTION_RESPOND,
        status_code=exc.status_code,
        headers=dict(exc.response_headers()),
        json_body=exc.to_payload(),
    )


def run_record(
    restored: RestoredRequest,
    report: Mapping[str, Any],
    *,
    elapsed_since_handoff_s: float,
) -> RecordAnswer:
    """Run what follows the upstream call, for a call the Rust gateway made.

    Args:
        restored: The rebuilt request.
        report: What Rust observed (see ``/internal/gateway/record``).
        elapsed_since_handoff_s: Seconds since Rust got the handoff.

    Returns:
        What Rust does next.

    Raises:
        RecordRequestError: When the report does not fit the request.
    """
    from preloop.services.model_gateway_errors import ModelGatewayAPIError
    from preloop.services.openai_gateway import _upstream_retry_max_attempts
    from preloop.services.openai_responses_passthrough import (
        RESPONSES_API_ABSENT_STATUS_CODES,
    )

    service = restored.service
    model = restored.ai_model
    payload = restored.payload
    endpoint_kind = "responses_stream" if restored.stream else "responses"
    observe_first_byte(service, report.get("first_byte_unix"))
    phase = report.get("phase")
    if phase == "stream":
        if not restored.stream:
            raise RecordRequestError("phase=stream for a request that did not stream")
        return _record_stream_end(restored, report)
    if phase != "response":
        raise RecordRequestError(f"unknown phase: {phase!r}")

    upstream = report.get("upstream")
    upstream = upstream if isinstance(upstream, Mapping) else {}
    transport_error = report.get("transport_error")
    if upstream:
        service._capture_rate_limit_headers(upstream_headers(upstream))
    status = int(upstream.get("status") or 0)
    if transport_error is None and status in RESPONSES_API_ABSENT_STATUS_CODES:
        service._note_responses_api_absent(model, status)
        service._last_upstream_retry_count += restored.attempt
        return _fallback_to_transcode(restored)

    try:
        failure = upstream_failure(
            service,
            report if transport_error is not None else upstream,
        )
        native_payload: Optional[Dict[str, Any]] = None
        if failure is None:
            if restored.stream:
                raise RecordRequestError(
                    "an opened stream reports phase=stream, not phase=response"
                )
            try:
                native_payload = parse_native_body(upstream.get("body"))
            except ModelGatewayAPIError as exc:
                failure = exc
        if failure is not None:
            delay = service._upstream_retry_delay(
                failure,
                attempt=restored.attempt,
                max_attempts=_upstream_retry_max_attempts(),
            )
            if delay is not None:
                return RecordAnswer(
                    action=ACTION_RETRY,
                    json_body={
                        "delay_s": delay,
                        "state": reseal_for_retry(restored, elapsed_since_handoff_s),
                    },
                )
            service._last_upstream_retry_count += restored.attempt
            raise service._final_upstream_error("openai", failure, ai_model=model)
        service._last_upstream_retry_count += restored.attempt
        service._observe_first_model_response()
        result = service._finish_response(
            model,
            payload,
            restored.messages,
            budget_result=restored.budget_result,
            started_at=restored.started_at,
            native_payload=native_payload,
            response_dict=None,
        )
        return RecordAnswer(action=ACTION_RESPOND, json_body=result, served=True)
    except ModelGatewayAPIError as exc:
        _record_error(restored, exc, endpoint_kind=endpoint_kind)
        return _error_answer(exc)


def _record_error(
    restored: RestoredRequest, exc: ModelGatewayAPIError, *, endpoint_kind: str
) -> None:
    restored.service._record_gateway_request(
        endpoint="/openai/v1/responses",
        method="POST",
        status_code=exc.status_code,
        duration=time.perf_counter() - restored.started_at,
        ai_model=restored.ai_model,
        requested_model=restored.payload.get("model"),
        response_payload=None,
        upstream_response=None,
        endpoint_kind=endpoint_kind,
        error_detail=exc.message,
        error_class=exc.error_class,
        budget_result=restored.budget_result,
        request_payload=restored.payload,
    )


def _fallback_to_transcode(restored: RestoredRequest) -> RecordAnswer:
    """The upstream has no Responses endpoint: transcode, as in process."""
    from preloop.services.model_gateway_errors import ModelGatewayAPIError

    service = restored.service
    if restored.stream:
        try:
            # Records its own open failure, as stream_response relies on.
            events = service._stream_response_transcode(
                restored.ai_model,
                restored.payload,
                restored.messages,
                budget_result=restored.budget_result,
                started_at=restored.started_at,
            )
        except ModelGatewayAPIError as exc:
            return _error_answer(exc)
        return RecordAnswer(action=ACTION_RESPOND, stream=events, served=True)
    try:
        result = service._finish_response(
            restored.ai_model,
            restored.payload,
            restored.messages,
            budget_result=restored.budget_result,
            started_at=restored.started_at,
            native_payload=None,
            response_dict=None,
        )
    except ModelGatewayAPIError as exc:
        _record_error(restored, exc, endpoint_kind="responses")
        return _error_answer(exc)
    return RecordAnswer(action=ACTION_RESPOND, json_body=result, served=True)


def _record_stream_end(
    restored: RestoredRequest, report: Mapping[str, Any]
) -> RecordAnswer:
    """Account for a native stream Rust relayed, however it ended."""
    service = restored.service
    upstream = report.get("upstream")
    if isinstance(upstream, Mapping):
        service._capture_rate_limit_headers(upstream_headers(upstream))
    service._last_upstream_retry_count += restored.attempt
    state = service._new_responses_relay_state()
    frames = report.get("frames") or []
    if not isinstance(frames, list):
        raise RecordRequestError("frames must be a list of strings")
    for frame in frames:
        service._observe_responses_relay_frame(str(frame), state)
    terminal_sent = bool(report.get("terminal_sent"))
    common: Dict[str, Any] = {
        "ai_model": restored.ai_model,
        "payload": restored.payload,
        "requested_model": restored.payload.get("model"),
        "budget_result": restored.budget_result,
        "started_at": restored.started_at,
    }
    ended = report.get("ended")
    if ended == "complete":
        service._record_responses_relay_complete(state, **common)
        service.flush_deferred_stream_record()
        return RecordAnswer(action=ACTION_DONE)
    if ended == "upstream_error":
        error = report.get("error")
        failure = upstream_failure(
            service, error if isinstance(error, Mapping) else {}
        ) or httpx.RemoteProtocolError("upstream stream failed")
        return RecordAnswer(
            action=ACTION_APPEND,
            append=service._record_responses_relay_failure(failure, state, **common),
        )
    if ended == "client_gone":
        service._finish_stream_generator(
            recorded=False,
            endpoint="/openai/v1/responses",
            endpoint_kind="responses_stream",
            started_at=restored.started_at,
            ai_model=restored.ai_model,
            payload=restored.payload,
            usage_details=state["usage"],
            budget_result=restored.budget_result,
            accumulated_output_text=service._responses_relay_text(state),
            stream_completed=terminal_sent,
        )
        return RecordAnswer(action=ACTION_DONE)
    raise RecordRequestError(f"unknown stream end: {ended!r}")


__all__ = [
    "ACTION_APPEND",
    "ACTION_DONE",
    "ACTION_RESPOND",
    "ACTION_RETRY",
    "HANDOFF_HEADER",
    "NativeHandoff",
    "NativeHandoffReady",
    "RECORD_ACTION_HEADER",
    "RecordAnswer",
    "RecordRequestError",
    "RestoredRequest",
    "observe_first_byte",
    "offer_responses_handoff",
    "parse_native_body",
    "reseal_for_retry",
    "run_record",
    "restore_request",
    "upstream_failure",
    "upstream_headers",
]
