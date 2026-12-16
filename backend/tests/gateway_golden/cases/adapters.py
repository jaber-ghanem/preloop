"""The fourth recorded slice: chat-completions provider adapters (T3.3).

The remaining OpenAI chat branches, and every provider the LiteLLM adapter
reaches through ``/openai/v1/chat/completions`` that the first slice did not:
OpenAI-compatible and custom endpoints (P1/P2), Azure OpenAI and Entra ID
(P3), Bedrock (P4), OpenRouter (P5) and Alibaba Model Studio / Qwen (P6).

Each provider is reached at the loopback upstream through its own wire
shape: Azure's deployment path and ``api-key`` header, Bedrock's per-model
``/converse`` and ``/invoke`` calls, OpenRouter's attribution headers.
Where a provider is recognised by a fixed host or a process-wide credential,
the seed says so (``qwen_hosts``, ``azure_entra``, ``bedrock_ambient``,
``opencode_zen``), so the fixture states the condition the Rust gateway has
to make configurable.
"""

from __future__ import annotations

from typing import Any

from ..recorder import FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import OPENAI_HEADERS, RESPONSES_PATH, chat_chunk, chat_finish

CHAT_PATH = "/openai/v1/chat/completions"
EMBEDDINGS_PATH = "/openai/v1/embeddings"

_ALIAS = "golden/openai-chat"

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

_TIME_TOOL = {
    "type": "function",
    "function": {
        "name": "get_time",
        "description": "Look up the local time in a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}

_USAGE = {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20}


def _chat_body(model: str = _ALIAS, **extra: Any) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "Say hello."}],
        **extra,
    }


def _chat_reply(
    message: dict[str, Any],
    *,
    finish_reason: str = "stop",
    model: str = "gpt-4o-mini",
    usage: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-golden-1",
        "object": "chat.completion",
        "created": 1710000000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", **message},
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage or dict(_USAGE),
        **extra,
    }


_TEXT_REPLY = _chat_reply({"content": "Hello there."})


def _tool_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _push(endpoint: str, *replies: UpstreamReply) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(endpoint, *replies)

    return script


def _chat(reply: dict[str, Any], status: int = 200) -> Any:
    return _push("/chat/completions", UpstreamReply(status=status, body=reply))


def _chat_sse(sse: str, *, truncate: bool = False) -> Any:
    return _push("/chat/completions", UpstreamReply(sse=sse, truncate=truncate))


def _post(
    body: dict[str, Any],
    *,
    path: str = CHAT_PATH,
    headers: dict[str, str] | None = None,
) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=path,
        headers=dict(headers or OPENAI_HEADERS),
        body=body,
        stream=bool(body.get("stream")),
    )


# ---------------------------------------------------------------------------
# R2/B1/B2: the remaining OpenAI chat branches
# ---------------------------------------------------------------------------

#: The warning names the requested alias, the serving row's id and then its
#: name. This length puts the 256-character cut inside that name, after the
#: whole row id (which the normalizer folds) and before the shadowed ids.
#: The stored secret name ("AI Model Credential: ..." + alias) caps aliases
#: well below the cap, so the cut cannot land in the alias itself.
_LONG_SUFFIX = "é-long-alias-segment-" * 6 + "shared-chat"
_LONG_A = "vendor-a/" + _LONG_SUFFIX
_LONG_B = "vendor-b/" + _LONG_SUFFIX

_CHAT_CASES = [
    FixtureCase(
        id="gf.openai.chat.json",
        matrix_rows=["R2", "B1"],
        description=(
            "Synthetic. response_format json_object is forwarded to an OpenAI "
            "upstream as sent, and the JSON content is relayed unchanged."
        ),
        seed=SeedSpec(),
        request=_post(_chat_body(response_format={"type": "json_object"})),
        script=_chat(_chat_reply({"content": '{"greeting": "hello"}'})),
    ),
    FixtureCase(
        id="gf.openai.chat.tools",
        matrix_rows=["R2", "B1", "G7"],
        description=(
            "Synthetic. Two tools, tool_choice 'required' and two parallel "
            "tool calls in one non-streaming answer: both calls reach the "
            "client in order, with the tool_calls finish reason."
        ),
        seed=SeedSpec(),
        request=_post(
            _chat_body(tools=[_WEATHER_TOOL, _TIME_TOOL], tool_choice="required")
        ),
        script=_chat(
            _chat_reply(
                {
                    "content": None,
                    "tool_calls": [
                        _tool_call(
                            "call_golden_1", "get_weather", '{"city": "Lisbon"}'
                        ),
                        _tool_call("call_golden_2", "get_time", '{"city": "Lisbon"}'),
                    ],
                },
                finish_reason="tool_calls",
            )
        ),
    ),
    FixtureCase(
        id="gf.openai.chat.stream",
        matrix_rows=["R2", "B2"],
        description=(
            "Synthetic. A streaming answer whose upstream chunks carry an "
            "extra field (system_fingerprint) and an empty keep-alive delta. "
            "Chunks are re-emitted as chat.completion.chunk under the alias: "
            "system_fingerprint is not relayed, the empty delta is dropped, "
            "and the usage chunk is withheld because the client did not ask "
            "for it (include_usage is still requested upstream)."
        ),
        seed=SeedSpec(),
        request=_post(_chat_body(stream=True)),
        script=_chat_sse(
            chat_chunk(
                {"role": "assistant", "content": ""}, system_fingerprint="fp_golden"
            )
            + chat_chunk({"content": "Hello"}, system_fingerprint="fp_golden")
            + chat_chunk({}, system_fingerprint="fp_golden")
            + chat_chunk({"content": " there."}, system_fingerprint="fp_golden")
            + chat_finish("stop")
        ),
    ),
    FixtureCase(
        id="gf.openai.chat.stream.tools",
        matrix_rows=["R2", "B2", "G7"],
        description=(
            "Synthetic. Two tool calls streamed as split argument deltas, "
            "interleaved by index: the client receives each delta as sent, "
            "and the usage row's tools_meta lists both tool definitions."
        ),
        seed=SeedSpec(),
        request=_post(_chat_body(stream=True, tools=[_WEATHER_TOOL, _TIME_TOOL])),
        script=_chat_sse(
            chat_chunk(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_golden_1",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": ""},
                        }
                    ],
                }
            )
            + chat_chunk(
                {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": '}}]}
            )
            + chat_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 1,
                            "id": "call_golden_2",
                            "type": "function",
                            "function": {"name": "get_time", "arguments": ""},
                        }
                    ]
                }
            )
            + chat_chunk(
                {"tool_calls": [{"index": 0, "function": {"arguments": '"Lisbon"}'}}]}
            )
            + chat_chunk(
                {
                    "tool_calls": [
                        {"index": 1, "function": {"arguments": '{"city": "Lisbon"}'}}
                    ]
                }
            )
            + chat_finish("tool_calls")
        ),
    ),
    FixtureCase(
        id="gf.openai.chat.stream.error",
        matrix_rows=["R2", "B2", "S1"],
        description=(
            "Synthetic. The upstream drops the connection after the first "
            "chunk. The client keeps HTTP 200 and receives the relayed chunk, "
            "an OpenAI error event and [DONE]; the usage row records the "
            "failure."
        ),
        seed=SeedSpec(),
        request=_post(_chat_body(stream=True)),
        script=_chat_sse(
            chat_chunk({"role": "assistant", "content": "Hello"}), truncate=True
        ),
    ),
    FixtureCase(
        id="gf.openai.chat.headers",
        matrix_rows=["R2", "M4"],
        description=(
            "Synthetic. Non-streaming response headers: X-Preloop-Usage-Id, "
            "and an X-Preloop-Warning (alias collision between two long "
            "aliases with non-ASCII characters) sanitized to printable ASCII "
            "and truncated to 256 characters."
        ),
        seed=SeedSpec(
            alias=_LONG_A,
            models=[
                {
                    "alias": _LONG_B,
                    "provider_name": "openai",
                    "model_identifier": "gpt-4o",
                    "extra_meta": {"managed_by": "preloop agents onboard"},
                }
            ],
        ),
        request=_post(_chat_body(_LONG_SUFFIX)),
        script=_chat(_TEXT_REPLY),
    ),
]

# ---------------------------------------------------------------------------
# P6: Alibaba Model Studio / Qwen
# ---------------------------------------------------------------------------

_QWEN = SeedSpec(
    alias="golden/qwen",
    provider_name="qwen",
    model_identifier="qwen-plus",
    qwen_hosts="loopback",
)

_QWEN_CASES = [
    FixtureCase(
        id="gf.openai.chat.nonstream.qwen",
        matrix_rows=["R2", "B1", "P6"],
        description=(
            "Synthetic. A qwen model answers with reasoning_content and a "
            "tool call but finish_reason 'stop': the reasoning is kept on the "
            "client message and the finish reason becomes tool_calls."
        ),
        seed=_QWEN,
        request=_post(_chat_body("golden/qwen", tools=[_WEATHER_TOOL])),
        script=_chat(
            _chat_reply(
                {
                    "content": None,
                    "reasoning_content": "The user wants the weather.",
                    "tool_calls": [
                        _tool_call("call_golden_1", "get_weather", '{"city": "Lisbon"}')
                    ],
                },
                model="qwen-plus",
            )
        ),
    ),
    FixtureCase(
        id="gf.provider.qwen.reasoning",
        matrix_rows=["P6", "B2"],
        description=(
            "Synthetic. A qwen stream with reasoning_content deltas, then a "
            "tool call, then finish_reason 'stop': the reasoning deltas reach "
            "the client and the finish chunk says tool_calls."
        ),
        seed=_QWEN,
        request=_post(_chat_body("golden/qwen", stream=True, tools=[_WEATHER_TOOL])),
        script=_chat_sse(
            chat_chunk({"role": "assistant", "reasoning_content": "The user "})
            + chat_chunk({"reasoning_content": "wants the weather."})
            + chat_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_golden_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city": "Lisbon"}',
                            },
                        }
                    ]
                }
            )
            + chat_finish("stop")
        ),
    ),
    FixtureCase(
        id="gf.provider.alibaba.thinking",
        matrix_rows=["P6"],
        description=(
            "Synthetic. Model Studio thinking controls: enable_thinking and "
            "thinking_budget from the client are validated and sent as "
            "top-level body fields. The matrix's 'alibaba' provider name is "
            "not recognised by the gateway; the controls belong to qwen and "
            "dashscope models, so this records a qwen model."
        ),
        seed=_QWEN,
        request=_post(
            _chat_body("golden/qwen", enable_thinking=True, thinking_budget=512)
        ),
        script=_chat(_chat_reply({"content": "Hello there."}, model="qwen-plus")),
    ),
    FixtureCase(
        id="gf.provider.alibaba.cache_control",
        matrix_rows=["P6", "S1"],
        description=(
            "Synthetic. Explicit Model Studio caching: an ephemeral "
            "cache_control marker on a system text block survives to the "
            "wire, and the usage row's details record the explicit cache "
            "mode and the cached prompt tokens."
        ),
        seed=SeedSpec(
            alias="golden/qwen",
            provider_name="qwen",
            model_identifier="qwen-plus",
            qwen_hosts="loopback",
            observe=["usage_details"],
        ),
        request=_post(
            {
                "model": "golden/qwen",
                "messages": [
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "text",
                                "text": "You are a terse assistant.",
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                    },
                    {"role": "user", "content": "Say hello."},
                ],
            }
        ),
        script=_chat(
            _chat_reply(
                {"content": "Hello there."},
                model="qwen-plus",
                usage={
                    **_USAGE,
                    "prompt_tokens_details": {"cached_tokens": 8},
                },
            )
        ),
    ),
]

# ---------------------------------------------------------------------------
# P1/P2: the LiteLLM adapter and OpenAI-compatible endpoints
# ---------------------------------------------------------------------------

_CUSTOM = SeedSpec(
    alias="golden/local",
    provider_name="custom",
    model_identifier="golden-local-llm",
)

_EMBED_REPLY = {
    "object": "list",
    "model": "golden-embed",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.5, -0.5, 0.25]}],
    "usage": {"prompt_tokens": 3, "total_tokens": 3},
}

_COMPAT_CASES = [
    FixtureCase(
        id="gf.provider.litellm.chat",
        matrix_rows=["P1", "P2"],
        description=(
            "Synthetic. A custom provider with a model outside LiteLLM's "
            "registry routes as openai/<id> to {api_endpoint}/chat/completions "
            "with the bare model id. A client parameter the route does not "
            "support (top_k) is dropped rather than failing the call; "
            "max_tokens is forwarded."
        ),
        seed=_CUSTOM,
        request=_post(_chat_body("golden/local", top_k=40, max_tokens=32)),
        script=_chat(
            _chat_reply({"content": "Hello there."}, model="golden-local-llm")
        ),
    ),
    FixtureCase(
        id="gf.provider.litellm.embed",
        matrix_rows=["P1", "R4"],
        description=(
            "Synthetic. An openai-compatible embedding model through the "
            "LiteLLM adapter: forwarded to {api_endpoint}/embeddings, "
            "recorded with count and width only."
        ),
        seed=SeedSpec(
            alias="golden/local-embed",
            provider_name="openai-compatible",
            model_identifier="golden-embed",
        ),
        request=_post(
            {"model": "golden/local-embed", "input": "hello"}, path=EMBEDDINGS_PATH
        ),
        script=_push("/embeddings", UpstreamReply(body=_EMBED_REPLY)),
    ),
    FixtureCase(
        id="gf.provider.litellm.errors",
        matrix_rows=["P1", "P14", "S1"],
        description=(
            "Synthetic. A custom upstream rejects the request with a "
            "non-OpenAI error body (422, FastAPI-style detail). The client "
            "gets the upstream status in the gateway's OpenAI error shape; "
            "the foreign body is not relayed (the message is 'Error code: "
            "422'). The usage row records the 422 and the 4xx is not retried."
        ),
        seed=_CUSTOM,
        request=_post(_chat_body("golden/local")),
        script=_push(
            "/chat/completions",
            UpstreamReply(
                status=422,
                body={"detail": [{"loc": ["body", "messages"], "msg": "too long"}]},
            ),
        ),
    ),
    FixtureCase(
        id="gf.provider.openai_compatible.private_endpoint",
        matrix_rows=["P2", "A9"],
        description=(
            "Synthetic. The model's endpoint is the loopback, saved while "
            "MODEL_ENDPOINT_ALLOWED_CIDRS admitted it; with the allowlist now "
            "empty the gateway refuses to dispatch (400, the Preloop process "
            "is not the model server) and the upstream sees nothing."
        ),
        seed=SeedSpec(
            alias="golden/local",
            provider_name="custom",
            model_identifier="golden-local-llm",
            endpoint_cidrs="",
        ),
        request=_post(_chat_body("golden/local")),
        script=_chat(_TEXT_REPLY),
    ),
    FixtureCase(
        id="gf.provider.openai_compatible.tls",
        matrix_rows=["P2"],
        description=(
            "Synthetic. A custom upstream served over HTTPS with a private "
            "CA, trusted through SSL_CERT_FILE: the gateway passes the bundle "
            "to the adapter and the call succeeds. Without the bundle the "
            "same call fails certificate verification (unit-tested in "
            "test_tls_verify.py and test_openai_gateway_drop_params.py)."
        ),
        seed=SeedSpec(
            alias="golden/local",
            provider_name="custom",
            model_identifier="golden-local-llm",
            upstream_tls="custom_ca",
        ),
        request=_post(_chat_body("golden/local")),
        script=_chat(
            _chat_reply({"content": "Hello there."}, model="golden-local-llm")
        ),
    ),
    FixtureCase(
        id="gf.provider.opencode_identity",
        matrix_rows=["P2", "R3"],
        description=(
            "Synthetic. A native Responses call to the OpenCode Zen endpoint "
            "relays the caller's bounded identity headers (User-Agent and the "
            "four x-opencode-* fields) and nothing else the client sent. Only "
            "the /responses passthrough does this, and only for that exact "
            "endpoint."
        ),
        seed=SeedSpec(
            alias="golden/zen",
            provider_name="openai-compatible",
            model_identifier="gpt-5-nano",
            opencode_zen="loopback",
            observe=["upstream_user_agent"],
        ),
        request=_post(
            {"model": "golden/zen", "input": "Say hello."},
            path=RESPONSES_PATH,
            headers={
                **OPENAI_HEADERS,
                "user-agent": "opencode/1.0.0",
                "x-opencode-client": "cli",
                "x-opencode-request": "golden-request-1",
                "x-opencode-session": "ses_golden_1",
                "x-opencode-project": "golden-project",
                "x-opencode-unlisted": "dropped",
            },
        ),
        script=_push(
            "/responses",
            UpstreamReply(
                body={
                    "id": "resp_golden_1",
                    "object": "response",
                    "created_at": 1710000000,
                    "status": "completed",
                    "model": "gpt-5-nano",
                    "output": [
                        {
                            "id": "msg_golden_1",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Hello there.",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {
                        "input_tokens": 11,
                        "output_tokens": 9,
                        "total_tokens": 20,
                    },
                }
            ),
        ),
    ),
]

# ---------------------------------------------------------------------------
# P5: OpenRouter
# ---------------------------------------------------------------------------

_OPENROUTER = SeedSpec(
    alias="golden/openrouter",
    provider_name="openrouter",
    model_identifier="openai/gpt-4o-mini",
)

_OPENROUTER_CASES = [
    FixtureCase(
        id="gf.provider.openrouter.usage_flag",
        matrix_rows=["P5"],
        description=(
            "Synthetic. An OpenRouter request carries usage.include on the "
            "wire and the app attribution headers (HTTP-Referer, X-Title). "
            "The serving provider and the gen- id are captured on the usage "
            "row."
        ),
        seed=SeedSpec(
            alias="golden/openrouter",
            provider_name="openrouter",
            model_identifier="openai/gpt-4o-mini",
            observe=["usage_details"],
        ),
        request=_post(_chat_body("golden/openrouter")),
        script=_chat(
            _chat_reply(
                {"content": "Hello there."},
                model="openai/gpt-4o-mini",
                id="gen-golden-1",
                provider="OpenAI",
            )
        ),
    ),
    FixtureCase(
        id="gf.provider.openrouter.routing",
        matrix_rows=["P5"],
        description=(
            "Synthetic. The model's saved provider routing policy replaces "
            "the client's own provider preferences as a whole (a client "
            "cannot weaken it), and is forwarded as the top-level provider "
            "field. reasoning effort and the saved output cap ride along."
        ),
        seed=SeedSpec(
            alias="golden/openrouter",
            provider_name="openrouter",
            model_identifier="openai/gpt-4o-mini",
            model_parameters={
                "provider": {"order": ["openai"], "allow_fallbacks": False},
                "max_tokens": 256,
            },
        ),
        request=_post(
            _chat_body(
                "golden/openrouter",
                provider={"order": ["anthropic"], "allow_fallbacks": True},
                reasoning_effort="low",
            )
        ),
        script=_chat(
            _chat_reply(
                {"content": "Hello there."},
                model="openai/gpt-4o-mini",
                id="gen-golden-1",
                provider="OpenAI",
            )
        ),
    ),
    FixtureCase(
        id="gf.provider.openrouter.stream_cost",
        matrix_rows=["P5", "S1"],
        description=(
            "Synthetic. A streamed OpenRouter answer whose final usage chunk "
            "reports cost and cost_details: the gateway reads them from the "
            "raw chunks before LiteLLM strips them, and records them with the "
            "serving provider and gen- id. The loopback is priced as local "
            "inference, so estimated_cost stays 0 (see corpus.md)."
        ),
        seed=SeedSpec(
            alias="golden/openrouter",
            provider_name="openrouter",
            model_identifier="openai/gpt-4o-mini",
            observe=["usage_details"],
        ),
        request=_post(_chat_body("golden/openrouter", stream=True)),
        script=_chat_sse(
            chat_chunk(
                {"role": "assistant", "content": "Hello"},
                id="gen-golden-s1",
                provider="OpenAI",
                model="openai/gpt-4o-mini",
            )
            + chat_chunk(
                {"content": " there."},
                id="gen-golden-s1",
                provider="OpenAI",
                model="openai/gpt-4o-mini",
            )
            + chat_chunk(
                {},
                id="gen-golden-s1",
                provider="OpenAI",
                model="openai/gpt-4o-mini",
            ).replace('"finish_reason": null', '"finish_reason": "stop"')
            + "data: "
            + (
                '{"id": "gen-golden-s1", "object": "chat.completion.chunk", '
                '"created": 1710000000, "model": "openai/gpt-4o-mini", '
                '"provider": "OpenAI", "choices": [], "usage": '
                '{"prompt_tokens": 11, "completion_tokens": 9, '
                '"total_tokens": 20, "cost": 0.00042, "is_byok": false, '
                '"cost_details": {"upstream_inference_cost": 0.0004}}}'
            )
            + "\n\ndata: [DONE]\n\n"
        ),
    ),
]

# ---------------------------------------------------------------------------
# P3/A9: Azure OpenAI and Entra ID
# ---------------------------------------------------------------------------

_AZURE_RUNTIME = {"api_version": "2024-10-21"}


def _azure(**overrides: Any) -> SeedSpec:
    spec: dict[str, Any] = {
        "alias": "golden/azure",
        "provider_name": "azure",
        "model_identifier": "golden-deployment",
        "extra_meta": {"provider_runtime": dict(_AZURE_RUNTIME)},
    }
    spec.update(overrides)
    return SeedSpec(**spec)


_ENTRA_META = {"provider_runtime": {**_AZURE_RUNTIME, "azure_auth": "entra"}}

_AZURE_CASES = [
    FixtureCase(
        id="gf.provider.azure.kwargs",
        matrix_rows=["P3"],
        description=(
            "Synthetic. A key-authenticated Azure deployment with a dated "
            "api_version: the call goes to /openai/deployments/<deployment>/"
            "chat/completions?api-version=... under the endpoint, with the "
            "key in the api-key header."
        ),
        seed=_azure(),
        request=_post(_chat_body("golden/azure")),
        script=_chat(_TEXT_REPLY),
    ),
    FixtureCase(
        id="gf.provider.azure.stream",
        matrix_rows=["P3", "B2"],
        description=(
            "Synthetic. The same Azure deployment streamed: include_usage is "
            "requested upstream, the chat SSE is relayed, and usage is "
            "recorded from the final chunk."
        ),
        seed=_azure(),
        request=_post(_chat_body("golden/azure", stream=True)),
        script=_chat_sse(
            chat_chunk({"role": "assistant", "content": "Hello"})
            + chat_chunk({"content": " there."})
            + chat_finish("stop")
        ),
    ),
    FixtureCase(
        id="gf.provider.azure.entra",
        matrix_rows=["P3", "A9"],
        description=(
            "Synthetic. An Entra ID Azure model with no stored key: the token "
            "from the identity chain is sent as a bearer (not api-key), and "
            "the usage row records the ambient credential type."
        ),
        seed=_azure(extra_meta=_ENTRA_META, credential="none", azure_entra="ok"),
        request=_post(_chat_body("golden/azure")),
        script=_chat(_TEXT_REPLY),
    ),
    FixtureCase(
        id="gf.auth.credentials.azure_entra",
        matrix_rows=["A9", "P3"],
        description=(
            "Synthetic. The identity chain cannot issue an Entra ID token: "
            "the client gets 401 azure_entra_token_error with the role hint "
            "and no exception text, and nothing reaches the upstream."
        ),
        seed=_azure(extra_meta=_ENTRA_META, credential="none", azure_entra="fail"),
        request=_post(_chat_body("golden/azure")),
        script=_chat(_TEXT_REPLY),
    ),
]

# ---------------------------------------------------------------------------
# P4/A9: Bedrock
# ---------------------------------------------------------------------------

_CONVERSE_REPLY = {
    "output": {"message": {"role": "assistant", "content": [{"text": "Hello there."}]}},
    "stopReason": "end_turn",
    "usage": {"inputTokens": 11, "outputTokens": 9, "totalTokens": 20},
    "metrics": {"latencyMs": 12},
}

_BEDROCK_SECRET = {
    "aws_bearer_token_bedrock": "<secret:bedrock_api_key>",
    "aws_region_name": "us-east-1",
}


def _bedrock(**overrides: Any) -> SeedSpec:
    spec: dict[str, Any] = {
        "alias": "golden/bedrock",
        "provider_name": "bedrock",
        "model_identifier": "amazon.nova-pro-v1:0",
        "credential": "json_secret",
        "credential_json": dict(_BEDROCK_SECRET),
    }
    spec.update(overrides)
    return SeedSpec(**spec)


_BEDROCK_CASES = [
    FixtureCase(
        id="gf.provider.bedrock.imported_secret",
        matrix_rows=["P4", "A9"],
        description=(
            "Synthetic. An imported Bedrock credential with an API key: the "
            "chat request becomes a Converse call to /model/<id>/converse "
            "(id URL-quoted) with the key as a bearer, and the Converse "
            "answer is mapped back to a chat completion under a generated "
            "chatcmpl- id, with LiteLLM's expanded usage details."
        ),
        seed=_bedrock(),
        request=_post(_chat_body("golden/bedrock")),
        script=_push("/converse", UpstreamReply(body=_CONVERSE_REPLY)),
    ),
    FixtureCase(
        id="gf.provider.bedrock.ambient",
        matrix_rows=["P4", "A9"],
        description=(
            "Synthetic. A Bedrock model with no stored credential uses the "
            "process's ambient chain (here AWS_BEARER_TOKEN_BEDROCK); the "
            "usage row records the ambient credential type."
        ),
        seed=_bedrock(
            credential="none",
            credential_json=None,
            bedrock_ambient="bearer",
            extra_meta={"provider_runtime": {"region": "us-west-2"}},
        ),
        request=_post(_chat_body("golden/bedrock")),
        script=_push("/converse", UpstreamReply(body=_CONVERSE_REPLY)),
    ),
    FixtureCase(
        id="gf.auth.credentials.bedrock",
        matrix_rows=["A9", "P4"],
        description=(
            "Synthetic. An imported credential carrying both an API key and "
            "IAM keys, on a model whose metadata names another region: the "
            "API key is used alone (bearer, no SigV4 signature, IAM keys never "
            "sent). The region choice does not show on a custom endpoint; "
            "unit tests pin it."
        ),
        seed=_bedrock(
            credential_json={
                **_BEDROCK_SECRET,
                "aws_access_key_id": "<secret:aws_access_key_id>",
                "aws_secret_access_key": "<secret:aws_secret_access_key>",
            },
            extra_meta={"provider_runtime": {"region": "eu-west-1"}},
        ),
        request=_post(_chat_body("golden/bedrock")),
        script=_push("/converse", UpstreamReply(body=_CONVERSE_REPLY)),
    ),
    FixtureCase(
        id="gf.provider.bedrock.embedding",
        matrix_rows=["P4", "R4"],
        description=(
            "Synthetic. A Titan embedding model on Bedrock: one /model/<id>/"
            "invoke call with inputText, recorded with count and width only."
        ),
        seed=_bedrock(
            alias="golden/bedrock-embed",
            model_identifier="amazon.titan-embed-text-v2:0",
        ),
        request=_post(
            {"model": "golden/bedrock-embed", "input": "hello"}, path=EMBEDDINGS_PATH
        ),
        script=_push(
            "/invoke",
            UpstreamReply(
                body={"embedding": [0.5, -0.5, 0.25], "inputTextTokenCount": 3}
            ),
        ),
    ),
]

ADAPTER_CASES: list[FixtureCase] = [
    *_CHAT_CASES,
    *_QWEN_CASES,
    *_COMPAT_CASES,
    *_OPENROUTER_CASES,
    *_AZURE_CASES,
    *_BEDROCK_CASES,
]
