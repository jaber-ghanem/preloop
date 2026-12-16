"""The recorded slice: OpenAI-family cases and the upstream they are told.

Each entry claims a ``gf.*`` id reserved by the T0.2 matrix and names the
matrix rows it proves, so ``test_corpus_coverage`` can hold the corpus and
the inventory to each other.
"""

from __future__ import annotations

import json
from typing import Any

from .recorder import BEARER_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec
from .upstream import UpstreamReply, UpstreamScript

_JSON_HEADERS = {
    "authorization": BEARER_PLACEHOLDER,
    "content-type": "application/json",
}

_CHAT_BODY: dict[str, Any] = {
    "model": "golden/openai-chat",
    "messages": [{"role": "user", "content": "Say hello."}],
}

_CHAT_REPLY = {
    "id": "chatcmpl-golden-1",
    "object": "chat.completion",
    "created": 1710000000,
    "model": "gpt-4o-mini",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello there."},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20},
}

_TOOL_REPLY = {
    "id": "chatcmpl-golden-tools",
    "object": "chat.completion",
    "created": 1710000000,
    "model": "gpt-4o-mini",
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_golden_1",
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"city": "Lisbon"}',
                        },
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ],
    "usage": {"prompt_tokens": 18, "completion_tokens": 12, "total_tokens": 30},
}

_WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Look up the weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


def _chunk(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _chat_stream_body(*, include_usage: bool) -> str:
    base = {"id": "chatcmpl-golden-s1", "object": "chat.completion.chunk"}
    frames = [
        _chunk(
            {
                **base,
                "created": 1710000000,
                "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": "Hello"}}
                ],
            }
        ),
        _chunk(
            {
                **base,
                "created": 1710000000,
                "choices": [{"index": 0, "delta": {"content": " there."}}],
            }
        ),
        _chunk(
            {
                **base,
                "created": 1710000000,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        ),
    ]
    if include_usage:
        frames.append(
            _chunk(
                {
                    **base,
                    "created": 1710000000,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 9,
                        "total_tokens": 20,
                    },
                }
            )
        )
    frames.append("data: [DONE]\n\n")
    return "".join(frames)


def _script_chat(reply: dict[str, Any]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push("/chat/completions", UpstreamReply(status=200, body=reply))

    return script


def _script_chat_stream(*, include_usage: bool) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/chat/completions",
            UpstreamReply(sse=_chat_stream_body(include_usage=include_usage)),
        )

    return script


def _script_embeddings() -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/embeddings",
            UpstreamReply(
                status=200,
                body={
                    "object": "list",
                    "model": "text-embedding-3-small",
                    "data": [
                        {
                            "object": "embedding",
                            "index": 0,
                            "embedding": [0.5, -0.5, 0.25, -0.25],
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "total_tokens": 4},
                },
            ),
        )

    return script


def _script_status(endpoint: str, status: int, message: str) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            endpoint,
            UpstreamReply(
                status=status, body={"error": {"message": message, "type": "error"}}
            ),
        )

    return script


def _script_retry_then_success() -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/chat/completions",
            UpstreamReply(status=502, body={"error": {"message": "bad gateway"}}),
            UpstreamReply(status=200, body=_CHAT_REPLY),
        )

    return script


CASES: list[FixtureCase] = [
    FixtureCase(
        id="gf.openai.chat.nonstream.text",
        matrix_rows=["R2", "B1", "S1"],
        description=(
            "Synthetic. Non-streaming chat completion over the LiteLLM "
            "transcode path, with the resulting ApiUsage row."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body=dict(_CHAT_BODY),
        ),
        script=_script_chat(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.openai.chat.nonstream.tools",
        matrix_rows=["R2", "B1", "G7"],
        description=(
            "Synthetic. Tool-calling chat completion: tool definitions are "
            "forwarded upstream and the tool_calls finish reason is preserved."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body={**_CHAT_BODY, "tools": [_WEATHER_TOOL]},
        ),
        script=_script_chat(_TOOL_REPLY),
    ),
    FixtureCase(
        id="gf.side.session.explicit_header",
        matrix_rows=["R2", "S3"],
        description=(
            "Synthetic. X-Preloop-Session-Id opts the key into a named "
            "runtime session; the id is echoed back on the response."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers={**_JSON_HEADERS, "x-preloop-session-id": "golden-session-1"},
            body=dict(_CHAT_BODY),
        ),
        script=_script_chat(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.openai.chat.stream.text",
        matrix_rows=["R2", "B2", "B12"],
        description=(
            "Synthetic. Streaming chat completion. Without "
            "stream_options.include_usage the synthetic usage chunk is "
            "withheld from the client and [DONE] terminates the stream."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body={**_CHAT_BODY, "stream": True},
            stream=True,
        ),
        script=_script_chat_stream(include_usage=False),
    ),
    FixtureCase(
        id="gf.openai.chat.stream.usage_optin",
        matrix_rows=["R2", "B2", "S11"],
        description=(
            "Synthetic. Streaming chat completion with "
            "stream_options.include_usage, so the usage chunk reaches "
            "the client."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body={
                **_CHAT_BODY,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            stream=True,
        ),
        script=_script_chat_stream(include_usage=True),
    ),
    FixtureCase(
        id="gf.openai.embeddings.basic",
        matrix_rows=["R4", "B10"],
        description=(
            "Synthetic. Embeddings request; the recorded usage keeps count "
            "and width, never the vectors."
        ),
        seed=SeedSpec(
            alias="golden/openai-embed", model_identifier="text-embedding-3-small"
        ),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/embeddings",
            headers=dict(_JSON_HEADERS),
            body={"model": "golden/openai-embed", "input": "hello"},
        ),
        script=_script_embeddings(),
    ),
    FixtureCase(
        id="gf.openai.models.list",
        matrix_rows=["R1", "M1"],
        description=(
            "Synthetic. Model listing returns the account's gateway-enabled "
            "aliases in OpenAI list shape and writes no usage row."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="GET",
            path="/openai/v1/models",
            headers={"authorization": BEARER_PLACEHOLDER},
        ),
    ),
    FixtureCase(
        id="gf.auth.openai.missing",
        matrix_rows=["A1", "R14"],
        description=(
            "Synthetic. No bearer token: the gateway fails closed with an "
            "OpenAI-shaped 401 before any upstream dispatch."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers={"content-type": "application/json"},
            body=dict(_CHAT_BODY),
        ),
    ),
    FixtureCase(
        id="gf.auth.openai.invalid",
        matrix_rows=["A1", "A10"],
        description=(
            "Synthetic. Unknown bearer token is rejected with 401 and no "
            "upstream dispatch."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers={
                "authorization": "Bearer not-a-real-token",
                "content-type": "application/json",
            },
            body=dict(_CHAT_BODY),
        ),
    ),
    FixtureCase(
        id="gf.errors.upstream.4xx",
        matrix_rows=["P14", "R14", "S1"],
        description=(
            "Synthetic. Upstream 400 is classified, origin-labelled and "
            "returned in the OpenAI error envelope without retry."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body=dict(_CHAT_BODY),
        ),
        script=_script_status("/chat/completions", 400, "invalid request"),
    ),
    FixtureCase(
        id="gf.retry.transient_success",
        matrix_rows=["P13", "S11"],
        description=(
            "Synthetic. A 502 is retried by the gateway and the second "
            "attempt succeeds; the retry is counted in the usage row."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body=dict(_CHAT_BODY),
        ),
        script=_script_retry_then_success(),
    ),
    FixtureCase(
        id="gf.retry.non_retryable",
        matrix_rows=["P13", "P14"],
        description=(
            "Synthetic. A 401 from the upstream is terminal: one attempt, "
            "no retry, origin-labelled error."
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(_JSON_HEADERS),
            body=dict(_CHAT_BODY),
        ),
        script=_script_status("/chat/completions", 401, "invalid api key"),
    ),
]

CASES_BY_ID = {case.id: case for case in CASES}
