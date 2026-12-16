"""The third recorded slice: the OpenAI Responses route (T3.2, T3.4).

``POST /openai/v1/responses`` takes one of three branches. A model on an
OpenAI-shaped upstream (``openai``, ``openai-compatible``, ``custom``) is
forwarded natively to ``{api_endpoint}/responses`` unless pinned to
``responses_api: transcode``; everything else, and any upstream remembered
as lacking a Responses endpoint, is transcoded to chat completions. Codex is
its own slice (T3.8). DeepSeek, which is chat-only, carries its reasoning
across turns in an encrypted reasoning item (matrix P7).
"""

from __future__ import annotations

import json
from typing import Any

from ..recorder import REASONING_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import (
    OPENAI_HEADERS,
    RESPONSES_PATH,
    chat_chunk,
    chat_finish,
    responses_event,
    responses_reply,
)

_ALIAS = "golden/openai-chat"
_COMPAT_ALIAS = "golden/compat"
_DEEPSEEK_ALIAS = "golden/deepseek"
_DEEPSEEK_MODEL = "deepseek-v4-flash"

#: The default ``openai`` model, routed by self-detection (auto).
_NATIVE_AUTO = SeedSpec()
#: The same model pinned to the chat-completions transcode.
_TRANSCODE = SeedSpec(gateway_meta={"responses_api": "transcode"})
#: An operator-configured OpenAI-compatible endpoint, pinned native.
_COMPAT_NATIVE = SeedSpec(
    alias=_COMPAT_ALIAS,
    provider_name="openai-compatible",
    model_identifier="zen-spark",
    gateway_meta={"responses_api": "native"},
)
_DEEPSEEK = SeedSpec(
    alias=_DEEPSEEK_ALIAS, provider_name="deepseek", model_identifier=_DEEPSEEK_MODEL
)

_READ_FILE_TOOL = {
    "type": "function",
    "name": "read_file",
    "description": "Read a file from the workspace",
    "parameters": {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    },
}

_APPLY_PATCH_TOOL = {
    "type": "custom",
    "name": "apply_patch",
    "description": "Apply a patch to the workspace",
    "format": {"type": "text"},
}


def _body(model: str = _ALIAS, **extra: Any) -> dict[str, Any]:
    return {"model": model, "input": "Say hello.", **extra}


def _request(body: dict[str, Any], *, stream: bool = False) -> RequestSpec:
    if stream:
        body = {**body, "stream": True}
    return RequestSpec(
        method="POST",
        path=RESPONSES_PATH,
        headers=dict(OPENAI_HEADERS),
        body=body,
        stream=stream,
    )


# ---------------------------------------------------------------------------
# Upstream replies
# ---------------------------------------------------------------------------


def _chat_reply(message: dict[str, Any], finish: str = "stop") -> dict[str, Any]:
    return {
        "id": "chatcmpl-golden-1",
        "object": "chat.completion",
        "created": 1710000000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20},
    }


_TEXT_MESSAGE = {"role": "assistant", "content": "Hello there."}

_TOOL_MESSAGE = {
    "role": "assistant",
    "content": None,
    "tool_calls": [
        {
            "id": "call_golden_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "README.md"}'},
        }
    ],
}

_REASONING_MESSAGE = {
    "role": "assistant",
    "content": "Hello there.",
    "reasoning_content": "The user wants a greeting.",
}


def _chat_text_stream(*, complete: bool = True) -> str:
    records = [
        chat_chunk({"role": "assistant", "content": ""}),
        chat_chunk({"content": "Hello"}),
    ]
    if not complete:
        return "".join(records)
    records.append(chat_chunk({"content": " there."}))
    return "".join(records) + chat_finish("stop")


def _chat_tool_stream(name: str, arguments: list[str]) -> str:
    records = [
        chat_chunk(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_golden_1",
                        "type": "function",
                        "function": {"name": name, "arguments": ""},
                    }
                ],
            }
        )
    ]
    records += [
        chat_chunk({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
        for part in arguments
    ]
    return "".join(records) + chat_finish("tool_calls")


def _chat_reasoning_stream() -> str:
    records = [
        chat_chunk({"role": "assistant", "content": "", "reasoning_content": ""}),
        chat_chunk({"reasoning_content": "The user wants "}),
        chat_chunk({"reasoning_content": "a greeting."}),
        chat_chunk({"content": "Hello there."}),
    ]
    return "".join(records) + chat_finish("stop")


def _native_stream(model: str, *, complete: bool = True, rich: bool = False) -> str:
    """A native Responses SSE stream, as an OpenAI-shaped upstream emits it.

    ``rich`` adds a reasoning summary and a typed function-call item, the
    output the transcode used to lose. ``complete=False`` stops after the
    first text delta.
    """
    response = {
        "id": "resp_golden_s1",
        "object": "response",
        "created_at": 1710000000,
        "status": "in_progress",
        "model": model,
        "output": [],
    }
    events: list[dict[str, Any]] = [
        {"type": "response.created", "sequence_number": 0, "response": response},
    ]
    if rich:
        events += [
            {
                "type": "response.output_item.added",
                "sequence_number": 1,
                "output_index": 0,
                "item": {"id": "rs_golden_s1", "type": "reasoning", "summary": []},
            },
            {
                "type": "response.reasoning_summary_text.delta",
                "sequence_number": 2,
                "item_id": "rs_golden_s1",
                "output_index": 0,
                "summary_index": 0,
                "delta": "Look up the file first.",
            },
            {
                "type": "response.output_item.done",
                "sequence_number": 3,
                "output_index": 0,
                "item": {
                    "id": "rs_golden_s1",
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": "Look up the file first."}
                    ],
                },
            },
            {
                "type": "response.output_item.done",
                "sequence_number": 4,
                "output_index": 1,
                "item": {
                    "id": "fc_golden_s1",
                    "type": "function_call",
                    "status": "completed",
                    "call_id": "call_golden_1",
                    "name": "read_file",
                    "arguments": '{"path": "README.md"}',
                },
            },
        ]
    events.append(
        {
            "type": "response.output_text.delta",
            "sequence_number": len(events),
            "item_id": "msg_golden_s1",
            "output_index": len(events),
            "content_index": 0,
            "delta": "Hello",
        }
    )
    if complete:
        events += [
            {
                "type": "response.output_text.delta",
                "sequence_number": len(events),
                "item_id": "msg_golden_s1",
                "output_index": len(events) - 1,
                "content_index": 0,
                "delta": " there.",
            },
            {
                "type": "response.completed",
                "sequence_number": len(events) + 1,
                "response": {
                    **response,
                    "status": "completed",
                    "usage": {
                        "input_tokens": 11,
                        "output_tokens": 9,
                        "total_tokens": 20,
                    },
                },
            },
        ]
    return "".join(responses_event(event) for event in events)


def _script(*pairs: tuple[str, UpstreamReply]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        for endpoint, reply in pairs:
            upstream.push(endpoint, reply)

    return script


def _json(body: Any, status: int = 200) -> UpstreamReply:
    return UpstreamReply(status=status, body=body)


def _sse(body: str, *, truncate: bool = False) -> UpstreamReply:
    return UpstreamReply(status=200, sse=body, truncate=truncate)


_NO_RESPONSES = UpstreamReply(
    status=404, body={"error": {"message": "Not Found", "type": "invalid_request"}}
)


RESPONSES_CASES: list[FixtureCase] = [
    # -- R3: the route ------------------------------------------------------
    FixtureCase(
        id="gf.openai.responses.json",
        matrix_rows=["R3", "P11"],
        description=(
            "Synthetic. Default routing: an `openai` model with an endpoint "
            "self-detects the native branch, so the request goes to "
            "`/responses` (not chat) and the upstream object is relayed."
        ),
        seed=_NATIVE_AUTO,
        request=_request(_body()),
        script=_script(("/responses", _json(responses_reply("gpt-4o-mini")))),
    ),
    FixtureCase(
        id="gf.openai.responses.stream",
        matrix_rows=["R3", "B5"],
        description=(
            "Synthetic. The default route streamed: native SSE frames relayed "
            "as the upstream sent them, ending at `response.completed`. The "
            "native relay appends no `[DONE]`; the transcode does."
        ),
        seed=_NATIVE_AUTO,
        request=_request(_body(), stream=True),
        script=_script(("/responses", _sse(_native_stream("gpt-4o-mini")))),
    ),
    FixtureCase(
        id="gf.openai.responses.tools",
        matrix_rows=["R3", "B3"],
        description=(
            "Synthetic. Transcode-pinned tool call: the Responses function "
            "tool becomes a chat `tools` entry upstream, and the chat "
            "tool_call comes back as a `function_call` output item."
        ),
        seed=_TRANSCODE,
        request=_request(_body(input="Read the README.", tools=[_READ_FILE_TOOL])),
        script=_script(
            ("/chat/completions", _json(_chat_reply(_TOOL_MESSAGE, "tool_calls")))
        ),
    ),
    FixtureCase(
        id="gf.openai.responses.native",
        matrix_rows=["R3", "P11"],
        description=(
            "Synthetic. An operator-configured `openai-compatible` endpoint "
            "pinned to `responses_api: native`: the body is forwarded as sent "
            "with only `model` rewritten to the upstream identifier."
        ),
        seed=_COMPAT_NATIVE,
        request=_request(
            _body(_COMPAT_ALIAS, instructions="Be brief.", max_output_tokens=64)
        ),
        script=_script(("/responses", _json(responses_reply("zen-spark")))),
    ),
    # -- B3: non-streaming --------------------------------------------------
    FixtureCase(
        id="gf.openai.responses.nonstream.text",
        matrix_rows=["B3"],
        description=(
            "Synthetic. Transcode-pinned text turn: the chat reply is rebuilt "
            "as a Responses object with `output_text` and input/output/total "
            "usage. `model` is the gateway alias, and the message item reuses "
            "the response id."
        ),
        seed=_TRANSCODE,
        request=_request(_body(instructions="Be brief.")),
        script=_script(("/chat/completions", _json(_chat_reply(_TEXT_MESSAGE)))),
    ),
    FixtureCase(
        id="gf.openai.responses.nonstream.tools",
        matrix_rows=["B3"],
        description=(
            "Synthetic. Transcode-pinned second tool turn: the history's "
            "`function_call` and `function_call_output` items are rebuilt as "
            "an assistant tool_calls message and a tool message upstream."
        ),
        seed=_TRANSCODE,
        request=_request(
            _body(
                input=[
                    {"role": "user", "content": "Read the README."},
                    {
                        "type": "function_call",
                        "call_id": "call_golden_1",
                        "name": "read_file",
                        "arguments": '{"path": "README.md"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_golden_1",
                        "output": "Hello from the README.",
                    },
                ],
                tools=[_READ_FILE_TOOL],
            )
        ),
        script=_script(("/chat/completions", _json(_chat_reply(_TEXT_MESSAGE)))),
    ),
    FixtureCase(
        id="gf.openai.responses.nonstream.reasoning",
        matrix_rows=["B3", "P7"],
        description=(
            "Synthetic. DeepSeek (chat-only, always transcoded) returns "
            "`reasoning_content`; the client gets an opaque encrypted "
            "`reasoning` item ahead of the message, never the plaintext."
        ),
        seed=_DEEPSEEK,
        request=_request(_body(_DEEPSEEK_ALIAS)),
        script=_script(("/chat/completions", _json(_chat_reply(_REASONING_MESSAGE)))),
    ),
    FixtureCase(
        id="gf.openai.responses.nonstream.native",
        matrix_rows=["B3", "P11"],
        description=(
            "Synthetic. Native non-stream with model pricing: the upstream "
            "object is returned unchanged while usage and cost are recorded "
            "from a side parse of it."
        ),
        seed=SeedSpec(
            gateway_meta={"responses_api": "native"},
            extra_meta={
                "pricing": {"input_price_per_1k": 0.01, "output_price_per_1k": 0.02}
            },
        ),
        request=_request(_body()),
        script=_script(("/responses", _json(responses_reply("gpt-4o-mini")))),
    ),
    # -- B4: transcode streaming --------------------------------------------
    FixtureCase(
        id="gf.openai.responses.stream.text",
        matrix_rows=["B4"],
        description=(
            "Synthetic. Transcode-pinned stream: chat deltas become the "
            "Responses event sequence (created, item and part added, text "
            "deltas, done events, completed) and `[DONE]`."
        ),
        seed=_TRANSCODE,
        request=_request(_body(), stream=True),
        script=_script(("/chat/completions", _sse(_chat_text_stream()))),
    ),
    FixtureCase(
        id="gf.openai.responses.stream.tools",
        matrix_rows=["B4"],
        description=(
            "Synthetic. Streamed chat tool-call argument fragments become a "
            "`function_call` item with arguments delta/done events."
        ),
        seed=_TRANSCODE,
        request=_request(
            _body(input="Read the README.", tools=[_READ_FILE_TOOL]), stream=True
        ),
        script=_script(
            (
                "/chat/completions",
                _sse(_chat_tool_stream("read_file", ['{"path": ', '"README.md"}'])),
            )
        ),
    ),
    FixtureCase(
        id="gf.openai.responses.stream.freeform",
        matrix_rows=["B4"],
        description=(
            "Synthetic. A `custom` (freeform) tool is sent upstream as a "
            "function taking `input`; its call comes back as a "
            "`custom_tool_call` item carrying the raw text."
        ),
        seed=_TRANSCODE,
        request=_request(
            _body(input="Patch the README.", tools=[_APPLY_PATCH_TOOL]), stream=True
        ),
        script=_script(
            (
                "/chat/completions",
                _sse(
                    _chat_tool_stream(
                        "apply_patch",
                        ['{"input": "*** Begin Patch', '\\n*** End Patch"}'],
                    )
                ),
            )
        ),
    ),
    FixtureCase(
        id="gf.openai.responses.stream.reasoning",
        matrix_rows=["B4", "P7"],
        description=(
            "Synthetic. DeepSeek `reasoning_content` deltas are withheld and "
            "emitted as one encrypted reasoning output item."
        ),
        seed=_DEEPSEEK,
        request=_request(_body(_DEEPSEEK_ALIAS), stream=True),
        script=_script(("/chat/completions", _sse(_chat_reasoning_stream()))),
    ),
    FixtureCase(
        id="gf.openai.responses.stream.error",
        matrix_rows=["B4", "B12"],
        description=(
            "Synthetic. The chat upstream drops the connection after the "
            "first delta: the frames already sent stand, then a Responses "
            "error event and `[DONE]`. Unlike the native abort, the 502 "
            "usage row carries no token estimate."
        ),
        seed=_TRANSCODE,
        request=_request(_body(), stream=True),
        script=_script(
            (
                "/chat/completions",
                _sse(_chat_text_stream(complete=False), truncate=True),
            )
        ),
    ),
    # -- B5: native streaming -----------------------------------------------
    FixtureCase(
        id="gf.openai.responses.passthrough.stream",
        matrix_rows=["B5", "P11"],
        description=(
            "Synthetic. Native stream with a reasoning summary and a typed "
            "function-call item: relayed unchanged, nothing synthesized, "
            "usage recorded from the terminal frame."
        ),
        seed=_NATIVE_AUTO,
        request=_request(_body(tools=[_READ_FILE_TOOL]), stream=True),
        script=_script(("/responses", _sse(_native_stream("gpt-4o-mini", rich=True)))),
    ),
    FixtureCase(
        id="gf.openai.responses.passthrough.abort",
        matrix_rows=["B5", "B12"],
        description=(
            "Synthetic. The native upstream drops mid-stream: relayed frames "
            "stand, then the gateway's error event and `[DONE]`. The usage "
            "row is a 502 with estimated tokens."
        ),
        seed=_NATIVE_AUTO,
        request=_request(_body(), stream=True),
        script=_script(
            (
                "/responses",
                _sse(_native_stream("gpt-4o-mini", complete=False), truncate=True),
            )
        ),
    ),
    FixtureCase(
        id="gf.openai.responses.passthrough.fallback",
        matrix_rows=["B5", "P11"],
        description=(
            "Synthetic. Streaming on auto: the upstream answers `/responses` "
            "with 404, so the same request is retried as a chat-completions "
            "transcode within the one client call."
        ),
        seed=_NATIVE_AUTO,
        request=_request(_body(), stream=True),
        script=_script(
            ("/responses", _NO_RESPONSES),
            ("/chat/completions", _sse(_chat_text_stream())),
        ),
    ),
    # -- P11: the native adapter --------------------------------------------
    FixtureCase(
        id="gf.provider.responses.native_json",
        matrix_rows=["P11"],
        description=(
            "Synthetic. BYOK `openai` pinned native: the stored key as the "
            "bearer and the client's body (including `metadata`) forwarded "
            "to `/responses` with only `model` rewritten."
        ),
        seed=SeedSpec(gateway_meta={"responses_api": "native"}),
        request=_request(
            _body(
                input=[{"role": "user", "content": "Say hello."}],
                metadata={"ticket": "golden"},
            )
        ),
        script=_script(("/responses", _json(responses_reply("gpt-4o-mini")))),
    ),
    FixtureCase(
        id="gf.provider.responses.native_stream",
        matrix_rows=["P11", "B5"],
        description=(
            "Synthetic. `openai-compatible` native stream: `stream: true` "
            "forwarded, frames relayed after the first-read prefetch."
        ),
        seed=_COMPAT_NATIVE,
        request=_request(_body(_COMPAT_ALIAS), stream=True),
        script=_script(("/responses", _sse(_native_stream("zen-spark")))),
    ),
    FixtureCase(
        id="gf.provider.responses.transcode_fallback",
        matrix_rows=["P11", "B3"],
        description=(
            "Synthetic. Non-streaming on auto: `/responses` answers 404, the "
            "gateway remembers the absence and answers through the chat "
            "transcode."
        ),
        seed=_NATIVE_AUTO,
        request=_request(_body()),
        script=_script(
            ("/responses", _NO_RESPONSES),
            ("/chat/completions", _json(_chat_reply(_TEXT_MESSAGE))),
        ),
    ),
    FixtureCase(
        id="gf.provider.responses.absent_cache",
        matrix_rows=["P11"],
        description=(
            "Synthetic. The base URL is already remembered as lacking "
            "`/responses` (an earlier 404 within 15 minutes), so the gateway "
            "goes straight to chat completions without probing."
        ),
        seed=SeedSpec(responses_absent=True),
        request=_request(_body()),
        script=_script(("/chat/completions", _json(_chat_reply(_TEXT_MESSAGE)))),
    ),
    # -- P7: DeepSeek ---------------------------------------------------------
    FixtureCase(
        id="gf.provider.deepseek.reasoning_effort",
        matrix_rows=["P7"],
        description=(
            "Synthetic. On DeepSeek's own host, Responses "
            "`reasoning.effort: medium` is sent upstream as top-level "
            "`reasoning_effort: high` (DeepSeek runs medium as high). The "
            "host gate is a module constant, pointed at the loopback."
        ),
        seed=SeedSpec(
            alias=_DEEPSEEK_ALIAS,
            provider_name="deepseek",
            model_identifier=_DEEPSEEK_MODEL,
            deepseek_hosts="loopback",
        ),
        request=_request(_body(_DEEPSEEK_ALIAS, reasoning={"effort": "medium"})),
        script=_script(("/chat/completions", _json(_chat_reply(_REASONING_MESSAGE)))),
    ),
    FixtureCase(
        id="gf.provider.deepseek.json_schema",
        matrix_rows=["P7"],
        description=(
            "Synthetic. A chat `json_schema` response_format for a DeepSeek "
            "model becomes `json_object` upstream, with the schema moved "
            "into a system instruction."
        ),
        seed=_DEEPSEEK,
        request=RequestSpec(
            method="POST",
            path="/openai/v1/chat/completions",
            headers=dict(OPENAI_HEADERS),
            body={
                "model": _DEEPSEEK_ALIAS,
                "messages": [{"role": "user", "content": "Name a colour."}],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "colour",
                        "schema": {
                            "type": "object",
                            "properties": {"colour": {"type": "string"}},
                            "required": ["colour"],
                        },
                    },
                },
            },
        ),
        script=_script(
            (
                "/chat/completions",
                _json(
                    _chat_reply(
                        {"role": "assistant", "content": json.dumps({"colour": "teal"})}
                    )
                ),
            )
        ),
    ),
    FixtureCase(
        id="gf.provider.deepseek.responses_replay",
        matrix_rows=["P7", "B3"],
        description=(
            "Synthetic. Second tool turn: the encrypted reasoning item the "
            "gateway issued on turn one comes back in `input`, and the "
            "upstream assistant tool_calls message gets its "
            "`reasoning_content` restored."
        ),
        seed=SeedSpec(
            alias=_DEEPSEEK_ALIAS,
            provider_name="deepseek",
            model_identifier=_DEEPSEEK_MODEL,
            deepseek_reasoning={
                "item_id": "rs_golden_replay",
                "reasoning_content": "Read the README before answering.",
                "call_ids": ["call_golden_1"],
                "assistant_text": "",
            },
        ),
        request=_request(
            _body(
                _DEEPSEEK_ALIAS,
                input=[
                    {"role": "user", "content": "Read the README."},
                    {
                        "type": "reasoning",
                        "id": "rs_golden_replay",
                        "summary": [],
                        "encrypted_content": REASONING_PLACEHOLDER,
                    },
                    {
                        "type": "function_call",
                        "call_id": "call_golden_1",
                        "name": "read_file",
                        "arguments": '{"path": "README.md"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_golden_1",
                        "output": "Hello from the README.",
                    },
                ],
                tools=[_READ_FILE_TOOL],
            )
        ),
        script=_script(("/chat/completions", _json(_chat_reply(_REASONING_MESSAGE)))),
    ),
]
