"""Request and reply shapes shared by more than one slice's cases."""

from __future__ import annotations

import json
from typing import Any

from ..recorder import BEARER_PLACEHOLDER, TOKEN_PLACEHOLDER
from ..upstream import UpstreamReply, UpstreamScript

MESSAGES_PATH = "/anthropic/v1/messages"

ANTHROPIC_VERSION = "2023-06-01"

#: An Anthropic client authenticating with ``x-api-key``.
ANTHROPIC_HEADERS = {
    "x-api-key": TOKEN_PLACEHOLDER,
    "anthropic-version": ANTHROPIC_VERSION,
    "content-type": "application/json",
}


def messages_body(model: str, **extra: Any) -> dict[str, Any]:
    """A minimal Anthropic Messages request."""
    return {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "Say hello."}],
        **extra,
    }


def anthropic_reply(model: str, **extra: Any) -> dict[str, Any]:
    """A non-streaming Anthropic message, as the upstream returns it."""
    return {
        "id": "msg_golden_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "Hello there."}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 9},
        **extra,
    }


def script_messages(model: str, **reply: Any) -> Any:
    """Script one successful upstream ``/v1/messages`` answer."""

    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/messages", UpstreamReply(status=200, body=anthropic_reply(model, **reply))
        )

    return script


def sse_event(event: str, data: dict[str, Any]) -> str:
    """One Anthropic SSE record."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def anthropic_stream_body(
    model: str, *, usage: dict[str, Any] | None = None, complete: bool = True
) -> str:
    """An Anthropic SSE text stream, as the upstream emits it.

    Args:
        model: Model named in ``message_start``.
        usage: ``message_start`` usage; defaults to plain input/output.
        complete: False stops after the first text delta, for a stream the
            upstream drops mid-message.
    """
    start_usage = usage or {"input_tokens": 11, "output_tokens": 1}
    records = [
        sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_golden_s1",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": start_usage,
                },
            },
        ),
        sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hello"},
            },
        ),
    ]
    if not complete:
        return "".join(records)
    records += [
        sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": " there."},
            },
        ),
        sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 9},
            },
        ),
        sse_event("message_stop", {"type": "message_stop"}),
    ]
    return "".join(records)


RESPONSES_PATH = "/openai/v1/responses"

#: An OpenAI client authenticating with a bearer key.
OPENAI_HEADERS = {
    "authorization": BEARER_PLACEHOLDER,
    "content-type": "application/json",
}


def responses_reply(model: str, **extra: Any) -> dict[str, Any]:
    """A non-streaming Responses object, as a native upstream returns it."""
    return {
        "id": "resp_golden_1",
        "object": "response",
        "created_at": 1710000000,
        "status": "completed",
        "model": model,
        "output": [
            {
                "id": "msg_golden_1",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "Hello there.", "annotations": []}
                ],
            }
        ],
        "usage": {
            "input_tokens": 11,
            "output_tokens": 9,
            "total_tokens": 20,
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        **extra,
    }


def responses_event(data: dict[str, Any]) -> str:
    """One native Responses SSE record (``event:`` name plus JSON data)."""
    return f"event: {data['type']}\ndata: {json.dumps(data)}\n\n"


def chat_chunk(delta: dict[str, Any], **extra: Any) -> str:
    """One chat-completions stream chunk, as an OpenAI-shaped upstream emits."""
    payload = {
        "id": "chatcmpl-golden-s1",
        "object": "chat.completion.chunk",
        "created": 1710000000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        **extra,
    }
    return f"data: {json.dumps(payload)}\n\n"


def chat_finish(reason: str, usage: dict[str, Any] | None = None) -> str:
    """The finishing chunk, usage chunk and ``[DONE]`` of a chat stream."""
    finish = {
        "id": "chatcmpl-golden-s1",
        "object": "chat.completion.chunk",
        "created": 1710000000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
    }
    records = [f"data: {json.dumps(finish)}\n\n"]
    usage_chunk = {
        "id": "chatcmpl-golden-s1",
        "object": "chat.completion.chunk",
        "created": 1710000000,
        "model": "gpt-4o-mini",
        "choices": [],
        "usage": usage
        or {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20},
    }
    records.append(f"data: {json.dumps(usage_chunk)}\n\n")
    records.append("data: [DONE]\n\n")
    return "".join(records)
