"""The fifth recorded slice, part one: the Gemini-compatible routes (T3.6).

``/gemini/v1beta`` is a translation layer over the OpenAI Responses route:
``generateContent`` and ``streamGenerateContent`` become a Responses request
on the shared path, and the result is translated back into Gemini
candidates. Which upstream call that makes depends on the model, so every
case pins ``responses_api``: ``transcode`` goes out as chat completions,
``native`` as the upstream's own ``/responses``. (``auto`` probes the
upstream and caches a missing endpoint for the whole process, which would
make the recording depend on case order.)

Gemini auth reads ``x-goog-api-key``, then the ``key`` query parameter, then
``api-key``, then ``Authorization``, and goes straight to the bearer tables
(matrix A11). Model listing and lookup reuse the OpenAI listing and map each
alias to a Gemini descriptor (matrix R8, R9, M3).
"""

from __future__ import annotations

from typing import Any

from ..recorder import TOKEN_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import chat_chunk, chat_finish, responses_event, responses_reply

_BASE = "/gemini/v1beta/models"
_ALIAS = "gemini-golden"
_PREFIXED_ALIAS = "google/gemini-pro-golden"

_GEMINI_HEADERS = {
    "x-goog-api-key": TOKEN_PLACEHOLDER,
    "content-type": "application/json",
}

#: The primary model on the chat-completions transcode.
_TRANSCODE = SeedSpec(alias=_ALIAS, gateway_meta={"responses_api": "transcode"})
#: The primary model forwarded to the upstream's own ``/responses``.
_NATIVE = SeedSpec(alias=_ALIAS, gateway_meta={"responses_api": "native"})

#: A second, provider-prefixed alias: its public name is ``gemini-pro-golden``.
_PREFIXED_MODEL = {
    "alias": _PREFIXED_ALIAS,
    "model_identifier": "gpt-4o",
    "gateway_meta": {"responses_api": "transcode"},
}
#: A model the account owns but has not enabled on the gateway.
_DISABLED_MODEL = {
    "alias": "gemini-disabled-golden",
    "model_identifier": "gpt-4.1-mini",
    "gateway_meta": {"enabled": False},
}

_HELLO = [{"role": "user", "parts": [{"text": "Say hello."}]}]

_WEATHER_DECLARATION = {
    "name": "get_weather",
    "description": "Get the weather for a city",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def _generate(
    model: str = _ALIAS,
    *,
    stream: bool = False,
    query: str = "",
    headers: dict[str, str] | None = None,
    **body: Any,
) -> RequestSpec:
    action = "streamGenerateContent" if stream else "generateContent"
    return RequestSpec(
        method="POST",
        path=f"{_BASE}/{model}:{action}{query}",
        headers=dict(_GEMINI_HEADERS) if headers is None else headers,
        body={"contents": _HELLO, **body},
        stream=stream,
    )


def _get(path: str = "") -> RequestSpec:
    return RequestSpec(
        method="GET",
        path=f"{_BASE}{path}",
        headers={"x-goog-api-key": TOKEN_PLACEHOLDER},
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

_SUMMARY_MESSAGE = {"role": "assistant", "content": "Greeting the user."}

_TOOL_MESSAGE = {
    "role": "assistant",
    "content": None,
    "tool_calls": [
        {
            "id": "call_golden_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
        }
    ],
}


def _chat_text_stream() -> str:
    records = [
        chat_chunk({"role": "assistant", "content": ""}),
        chat_chunk({"content": "Hello"}),
        chat_chunk({"content": " there."}),
    ]
    return "".join(records) + chat_finish("stop")


_STREAM_RESPONSE = {
    "id": "resp_golden_s1",
    "object": "response",
    "created_at": 1710000000,
    "status": "in_progress",
    "model": "gpt-4o-mini",
    "output": [],
}


def _text_delta(sequence: int, delta: str) -> dict[str, Any]:
    return {
        "type": "response.output_text.delta",
        "sequence_number": sequence,
        "item_id": "msg_golden_s1",
        "output_index": 0,
        "content_index": 0,
        "delta": delta,
    }


def _completed(sequence: int) -> dict[str, Any]:
    return {
        "type": "response.completed",
        "sequence_number": sequence,
        "response": {
            **_STREAM_RESPONSE,
            "status": "completed",
            "usage": {"input_tokens": 11, "output_tokens": 9, "total_tokens": 20},
        },
    }


def _native_stream(*events: dict[str, Any]) -> str:
    """A native Responses stream: ``event:`` + ``data:`` records."""
    created = {
        "type": "response.created",
        "sequence_number": 0,
        "response": _STREAM_RESPONSE,
    }
    return "".join(responses_event(event) for event in (created, *events))


_NATIVE_TEXT_STREAM = _native_stream(
    _text_delta(1, "Hello"), _text_delta(2, " there."), _completed(3)
)

_NATIVE_TOOL_STREAM = _native_stream(
    {
        "type": "response.output_item.added",
        "sequence_number": 1,
        "output_index": 0,
        "item": {
            "id": "fc_golden_s1",
            "type": "function_call",
            "status": "in_progress",
            "call_id": "call_golden_1",
            "name": "get_weather",
            "arguments": "",
        },
    },
    {
        "type": "response.function_call_arguments.delta",
        "sequence_number": 2,
        "item_id": "fc_golden_s1",
        "output_index": 0,
        "delta": '{"city": "Paris"}',
    },
    {
        "type": "response.output_item.done",
        "sequence_number": 3,
        "output_index": 0,
        "item": {
            "id": "fc_golden_s1",
            "type": "function_call",
            "status": "completed",
            "call_id": "call_golden_1",
            "name": "get_weather",
            "arguments": '{"city": "Paris"}',
        },
    },
    _completed(4),
)

_NATIVE_FAILED_STREAM = _native_stream(
    _text_delta(1, "Hello"),
    {
        "type": "response.failed",
        "sequence_number": 2,
        "response": {
            **_STREAM_RESPONSE,
            "status": "failed",
            "error": {"code": "server_error", "message": "The model crashed."},
        },
    },
)


def _script(*pairs: tuple[str, UpstreamReply]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        for endpoint, reply in pairs:
            upstream.push(endpoint, reply)

    return script


def _json(body: Any, status: int = 200) -> UpstreamReply:
    return UpstreamReply(status=status, body=body)


def _sse(body: str) -> UpstreamReply:
    return UpstreamReply(status=200, sse=body)


_CHAT_TEXT = _script(("/chat/completions", _json(_chat_reply(_TEXT_MESSAGE))))


GEMINI_CASES: list[FixtureCase] = [
    # -- A11: auth ------------------------------------------------------------
    FixtureCase(
        id="gf.auth.gemini.header",
        matrix_rows=["A11", "R10"],
        description=(
            "Synthetic. The gateway key in `x-goog-api-key` authenticates a "
            "generateContent call; the usage row is attributed to the key."
        ),
        seed=_TRANSCODE,
        request=_generate(),
        script=_CHAT_TEXT,
    ),
    FixtureCase(
        id="gf.auth.gemini.query",
        matrix_rows=["A11", "R10"],
        description=(
            "Synthetic. The gateway key in the `key` query parameter, with no "
            "auth header at all, authenticates the same call. The replay leak "
            "check holds the app logs to never carrying it; uvicorn's access "
            "log and Sentry scrubbing are unit-tested, since TestClient "
            "bypasses both."
        ),
        seed=_TRANSCODE,
        request=_generate(
            query=f"?key={TOKEN_PLACEHOLDER}",
            headers={"content-type": "application/json"},
        ),
        script=_CHAT_TEXT,
    ),
    FixtureCase(
        id="gf.auth.gemini.invalid",
        matrix_rows=["A11"],
        description=(
            "Synthetic. An unknown key fails closed with a Gemini-shaped 401 "
            "UNAUTHENTICATED whose ErrorInfo detail names the gateway as the "
            "origin. Nothing reaches the upstream and no usage row is written."
        ),
        seed=_TRANSCODE,
        request=_generate(
            headers={
                "x-goog-api-key": "golden-unknown-gemini-key",
                "content-type": "application/json",
            }
        ),
    ),
    # -- R8/R9/M3: listing and lookup -----------------------------------------
    FixtureCase(
        id="gf.gemini.models.list",
        matrix_rows=["R8"],
        description=(
            "Synthetic. The listing is one Gemini descriptor per allowed "
            "alias, in `{models: [...]}` shape, with no usage row."
        ),
        seed=SeedSpec(alias=_ALIAS),
        request=_get(),
    ),
    FixtureCase(
        id="gf.gemini.models.get",
        matrix_rows=["R9"],
        description=(
            "Synthetic. Looking up one alias returns the same descriptor the "
            "listing carries."
        ),
        seed=SeedSpec(alias=_ALIAS),
        request=_get(f"/{_ALIAS}"),
    ),
    FixtureCase(
        id="gf.gemini.models.not_found",
        matrix_rows=["R9"],
        description=(
            "Synthetic. An unknown model is a Gemini-shaped 404 NOT_FOUND. "
            "Unlike the auth errors it carries no ErrorInfo details, because "
            "the shared resolver raises it without an origin."
        ),
        seed=SeedSpec(alias=_ALIAS),
        request=_get("/gemini-missing-golden"),
    ),
    FixtureCase(
        id="gf.models.gemini.list",
        matrix_rows=["M3", "R8"],
        description=(
            "Synthetic. The listing reuses the OpenAI one: a model the "
            "gateway has not enabled is left out, and a provider-prefixed "
            "alias (`google/gemini-pro-golden`) is listed under its public "
            "name `gemini-pro-golden`."
        ),
        seed=SeedSpec(alias=_ALIAS, models=[_PREFIXED_MODEL, _DISABLED_MODEL]),
        request=_get(),
    ),
    FixtureCase(
        id="gf.models.gemini.get",
        matrix_rows=["M3", "R9"],
        description=(
            "Synthetic. A provider-prefixed path resolves: the prefix is "
            "stripped before matching, and the descriptor names the public "
            "name."
        ),
        seed=SeedSpec(alias=_ALIAS, models=[_PREFIXED_MODEL]),
        request=_get(f"/{_PREFIXED_ALIAS}"),
    ),
    FixtureCase(
        id="gf.models.gemini.alias_resolution",
        matrix_rows=["M3", "R10"],
        description=(
            "Synthetic. generateContent on the public name "
            "`gemini-pro-golden`: no alias matches exactly, one alias has "
            "that public name, so the call routes to `google/gemini-pro-golden` "
            "(the upstream sees its identifier, `gpt-4o`)."
        ),
        seed=SeedSpec(alias=_ALIAS, models=[_PREFIXED_MODEL]),
        request=_generate("gemini-pro-golden"),
        script=_CHAT_TEXT,
    ),
    # -- R10/B11: generateContent ---------------------------------------------
    FixtureCase(
        id="gf.gemini.generate.text",
        matrix_rows=["R10", "B11"],
        description=(
            "Synthetic. Transcode: systemInstruction becomes the system "
            "message, and temperature, maxOutputTokens, topP and "
            "stopSequences reach the chat body as temperature, max_tokens, "
            "top_p and stop. The reply comes back as one STOP candidate with "
            "modelVersion (the gateway alias) and usageMetadata."
        ),
        seed=_TRANSCODE,
        request=_generate(
            systemInstruction={"parts": [{"text": "Be brief."}]},
            generationConfig={
                "temperature": 0.25,
                "maxOutputTokens": 64,
                "topP": 0.9,
                "stopSequences": ["DONE"],
            },
        ),
        script=_CHAT_TEXT,
    ),
    FixtureCase(
        id="gf.gemini.generate.tools",
        matrix_rows=["R10", "B11"],
        description=(
            "Synthetic. Transcode: functionDeclarations become function "
            "tools, and toolConfig ANY with one allowed name forces that "
            "tool. The upstream's tool call comes back as a `functionCall` "
            "part (with its call id), and finishReason is still STOP."
        ),
        seed=_TRANSCODE,
        request=_generate(
            contents=[
                {"role": "user", "parts": [{"text": "Weather in Paris?"}]},
            ],
            tools=[{"functionDeclarations": [_WEATHER_DECLARATION]}],
            toolConfig={
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["get_weather"],
                }
            },
        ),
        script=_script(
            ("/chat/completions", _json(_chat_reply(_TOOL_MESSAGE, "tool_calls")))
        ),
    ),
    FixtureCase(
        id="gf.gemini.generate.translation",
        matrix_rows=["B11", "R10"],
        description=(
            "Synthetic. Native: a multi-turn history with a functionCall and "
            "its functionResponse becomes Responses `message`, "
            "`function_call` and `function_call_output` items in the "
            "`/responses` body. maxOutputTokens is sent as "
            "`max_output_tokens`, and stopSequences is dropped because the "
            "Responses API has no stop parameter."
        ),
        seed=_NATIVE,
        request=_generate(
            contents=[
                {"role": "user", "parts": [{"text": "Weather in Paris?"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "call_golden_1",
                                "name": "get_weather",
                                "args": {"city": "Paris"},
                            }
                        }
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "id": "call_golden_1",
                                "name": "get_weather",
                                "response": {"forecast": "sunny"},
                            }
                        }
                    ],
                },
            ],
            tools=[{"functionDeclarations": [_WEATHER_DECLARATION]}],
            generationConfig={"maxOutputTokens": 64, "stopSequences": ["DONE"]},
        ),
        script=_script(("/responses", _json(responses_reply("gpt-4o-mini")))),
    ),
    FixtureCase(
        id="gf.gemini.generate.errors",
        matrix_rows=["R10", "P14", "S1"],
        description=(
            "Synthetic. An upstream 400 on generateContent. The error comes "
            "back in the OpenAI envelope, not Gemini's: only budget, 403 and "
            "429 denials are converted on the Gemini routes. A failure usage "
            "row is written."
        ),
        seed=_TRANSCODE,
        request=_generate(),
        script=_script(
            (
                "/chat/completions",
                _json(
                    {
                        "error": {
                            "message": "Invalid request: bad parameter",
                            "type": "invalid_request_error",
                            "code": "invalid_parameter",
                        }
                    },
                    status=400,
                ),
            )
        ),
    ),
    # -- R11/B11: streamGenerateContent ---------------------------------------
    FixtureCase(
        id="gf.gemini.stream.text",
        matrix_rows=["R11", "B11"],
        description=(
            "Synthetic. Transcode stream: each text delta is a candidate "
            "frame, and the stream ends with an empty STOP candidate carrying "
            "usageMetadata and the gateway's `resp_` id. Frames are bare "
            "`data:` records with no `[DONE]`. `alt=sse` is accepted and "
            "ignored."
        ),
        seed=_TRANSCODE,
        request=_generate(stream=True, query="?alt=sse"),
        script=_script(("/chat/completions", _sse(_chat_text_stream()))),
    ),
    FixtureCase(
        id="gf.gemini.stream.tools",
        matrix_rows=["R11", "B11"],
        description=(
            "Synthetic. Native stream with `event:`-prefixed frames: argument "
            "deltas are not relayed; the finished `function_call` item becomes "
            "one functionCall frame, then the STOP frame carries the "
            "upstream's response id and usage."
        ),
        seed=_NATIVE,
        request=_generate(
            stream=True,
            tools=[{"functionDeclarations": [_WEATHER_DECLARATION]}],
        ),
        script=_script(("/responses", _sse(_NATIVE_TOOL_STREAM))),
    ),
    FixtureCase(
        id="gf.gemini.stream.translation",
        matrix_rows=["B11", "R11"],
        description=(
            "Synthetic. Native stream: only text deltas and the terminal "
            "`response.completed` produce frames (`response.created` is "
            "consumed), and modelVersion is the upstream's model, where the "
            "transcode reports the gateway alias. `X-Preloop-Session-Id` "
            "opts into a runtime session, returned as "
            "`X-Preloop-Runtime-Session-Id`; Gemini routes send no "
            "`X-Preloop-Usage-Id`. The new session triggers the session "
            "summarizer: a second, chat-completions call on the same model, "
            "recorded as a `session-summary` usage row."
        ),
        seed=_NATIVE,
        request=_generate(
            stream=True,
            headers={**_GEMINI_HEADERS, "x-preloop-session-id": "golden-session-1"},
        ),
        script=_script(
            ("/responses", _sse(_NATIVE_TEXT_STREAM)),
            ("/chat/completions", _json(_chat_reply(_SUMMARY_MESSAGE))),
        ),
    ),
    FixtureCase(
        id="gf.gemini.stream.error",
        matrix_rows=["B11", "R11"],
        description=(
            "Synthetic. Native stream that fails after one delta: "
            "`response.failed` becomes a Gemini error frame (code 502, "
            "INTERNAL, no details since the event names no origin), no STOP "
            "frame follows, and the HTTP status stays 200. The usage row "
            "records the failed stream as a 200 with no error class."
        ),
        seed=_NATIVE,
        request=_generate(stream=True),
        script=_script(("/responses", _sse(_NATIVE_FAILED_STREAM))),
    ),
    FixtureCase(
        id="gf.gemini.stream.errors",
        matrix_rows=["R11", "B11"],
        description=(
            "Synthetic. A role other than user/model is rejected before the "
            "stream opens: a plain Gemini-shaped 400 INVALID_ARGUMENT, with no "
            "upstream call and no usage row."
        ),
        seed=_TRANSCODE,
        request=_generate(
            stream=True,
            contents=[{"role": "system", "parts": [{"text": "Say hello."}]}],
        ),
    ),
]
