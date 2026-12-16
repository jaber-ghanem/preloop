"""T0.3b slice 2: the Anthropic protocol family and its ingress auth chain.

Every id the T0.2 inventory routed to T3.5 (Anthropic Messages, streaming,
``count_tokens``, the model listing, the ``x-api-key``/bearer/IdP/seat/
trusted-upstream auth chain) and to T3.1 (the subscription-OAuth
passthrough). Three of them were parked by slice 1 as "hard-coded upstream":
the passthrough base, the Claude-family probe, the OAuth token and profile
endpoints are module constants read at call time, so ``anthropic_hosts:
loopback`` points them all at the loopback upstream and they record like any
other case.

Three upstream shapes are in play, and a fixture says which one it hit:

* an Anthropic model with an API key goes through litellm's Anthropic route
  (upstream ``/v1/messages`` with ``x-api-key``);
* an OpenAI model asked for through ``/anthropic/v1/messages`` is transcoded
  (upstream ``/v1/chat/completions``, reply rebuilt as an Anthropic message);
* a Claude subscription (OAuth credential or seat token) is passed through
  verbatim (upstream ``/v1/messages`` with a bearer and the OAuth beta flag).

Setups follow the suites each matrix row cites; behavior that differs from
the matrix prose is recorded as the code does it and called out in the case
description.
"""

from __future__ import annotations

from typing import Any

from ..recorder import (
    BEARER_PLACEHOLDER,
    CLAUDE_ORG_PLACEHOLDER,
    TOKEN_PLACEHOLDER,
    UPSTREAM_SECRET_PLACEHOLDER,
    FixtureCase,
    RequestSpec,
    SeedSpec,
)
from ..seeding import (
    MODEL_OAUTH_REFRESHED_ACCESS,
    MODEL_OAUTH_ROTATED_REFRESH,
)
from ..upstream import MODEL_BY_ID, UpstreamReply, UpstreamScript
from ._shared import (
    ANTHROPIC_HEADERS,
    ANTHROPIC_VERSION,
    MESSAGES_PATH,
    anthropic_reply,
    anthropic_stream_body,
    messages_body,
    script_messages,
)
from .models_auth import _AUTOREG_SEED, _CLAUDE_ALIAS, _CLAUDE_MODEL
from .openai import _TOOL_REPLY, _chunk

_COUNT_PATH = "/anthropic/v1/messages/count_tokens"
_MODELS_PATH = "/anthropic/v1/models"

_BEARER_HEADERS = {
    "authorization": BEARER_PLACEHOLDER,
    "anthropic-version": ANTHROPIC_VERSION,
    "content-type": "application/json",
}

#: An Anthropic model with a stored API key: litellm's Anthropic route.
_API_ALIAS = "golden/claude-api"
_API_IDENTIFIER = "claude-sonnet-4-5"
_API_SEED: dict[str, Any] = {
    "alias": _API_ALIAS,
    "provider_name": "anthropic",
    "model_identifier": _API_IDENTIFIER,
}

#: The OpenAI model, asked for through the Anthropic route: transcode.
_OPENAI_ALIAS = "golden/openai-chat"

#: A Claude subscription bound to agent ``a``, whose key the request uses.
_SUB_IDENTIFIER = _CLAUDE_MODEL["model_identifier"]
_SUB_SEED: dict[str, Any] = {
    **_CLAUDE_MODEL,
    "agents": [{"name": "a", "agent_kind": "claude_code"}],
    "bindings": [{"agent": "a", "alias": _CLAUDE_ALIAS}],
    "key": {"agent": "a"},
}

#: A Claude organization, and the seat model the seat cases ask for.
_ORG = "11111111-2222-4333-8444-555555555555"
_OTHER_ORG = "99999999-2222-4333-8444-555555555555"
_SEAT_ALIAS = "anthropic/claude-sonnet-4-5"
_SEAT_SEED: dict[str, Any] = {
    "alias": _SEAT_ALIAS,
    "provider_name": "anthropic",
    "model_identifier": "claude-sonnet-4-5",
    "claude_org": {"organization_uuid": _ORG},
    "bearer": "seat",
    "anthropic_hosts": "loopback",
    "observe": ["gateway_subject"],
}
_SEAT_HEADERS = {**_BEARER_HEADERS, "x-preloop-claude-org": CLAUDE_ORG_PLACEHOLDER}

#: Identity a trusted upstream (Claude apps gateway, LiteLLM) asserts.
_IDENTITY = {
    "x-claude-gateway-user-id": "golden-sub-1",
    "x-claude-gateway-user-email": "dev@corp.example",
}

_WEATHER_TOOL = {
    "name": "get_weather",
    "description": "Look up the weather for a city",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


# ---------------------------------------------------------------------------
# Small builders
# ---------------------------------------------------------------------------


def _post(
    body: dict[str, Any],
    headers: dict[str, str] | None = None,
    *,
    path: str = MESSAGES_PATH,
    stream: bool = False,
) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=path,
        headers=dict(headers if headers is not None else ANTHROPIC_HEADERS),
        body=body,
        stream=stream,
    )


def _list(headers: dict[str, str] | None = None) -> RequestSpec:
    sent = dict(headers if headers is not None else ANTHROPIC_HEADERS)
    sent.pop("content-type", None)
    return RequestSpec(method="GET", path=_MODELS_PATH, headers=sent)


def _script(*pushes: tuple[str, UpstreamReply]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        for endpoint, reply in pushes:
            upstream.push(endpoint, reply)

    return script


def _sse(model: str, **kwargs: Any) -> UpstreamReply:
    return UpstreamReply(sse=anthropic_stream_body(model, **kwargs))


def _profile(organization: str) -> UpstreamReply:
    """What Anthropic's OAuth profile endpoint says about the seat token."""
    return UpstreamReply(
        status=200,
        body={
            "account": {"uuid": "golden-seat-account", "email": "seat@corp.example"},
            "organization": {"uuid": organization},
        },
    )


def _tool_stream_body() -> str:
    """An OpenAI chat stream that calls ``get_weather``, for the transcode."""
    base = {
        "id": "chatcmpl-golden-t1",
        "object": "chat.completion.chunk",
        "created": 1710000000,
        "model": "gpt-4o-mini",
    }
    call = {"index": 0, "id": "call_golden_1", "type": "function"}
    deltas = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {**call, "function": {"name": "get_weather", "arguments": ""}}
            ],
        },
        {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": '}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '"Lisbon"}'}}]},
    ]
    frames = [
        _chunk({**base, "choices": [{"index": 0, "delta": delta}]}) for delta in deltas
    ]
    frames.append(
        _chunk(
            {
                **base,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            }
        )
    )
    frames.append(
        _chunk(
            {
                **base,
                "choices": [],
                "usage": {
                    "prompt_tokens": 18,
                    "completion_tokens": 12,
                    "total_tokens": 30,
                },
            }
        )
    )
    frames.append("data: [DONE]\n\n")
    return "".join(frames)


# ---------------------------------------------------------------------------
# R5/B7/P10: Messages, non-streaming
# ---------------------------------------------------------------------------

_NONSTREAM_CASES = [
    FixtureCase(
        id="gf.anthropic.messages.json",
        matrix_rows=["R5", "B7"],
        description=(
            "Synthetic. An Anthropic model with a stored API key, asked for "
            "with x-api-key: litellm's Anthropic route posts /v1/messages "
            "with the model's own key, and the gateway rebuilds the Anthropic "
            "message from litellm's normalized response."
        ),
        seed=SeedSpec(**_API_SEED),
        request=_post(messages_body(_API_ALIAS)),
        script=script_messages(_API_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.anthropic.messages.nonstream.transcode",
        matrix_rows=["B7"],
        description=(
            "Synthetic. An OpenAI model behind the Anthropic route: tools and "
            "messages are translated to chat completions, and the upstream's "
            "tool call comes back as a tool_use block with stop_reason "
            "tool_use."
        ),
        seed=SeedSpec(),
        request=_post(
            messages_body(
                _OPENAI_ALIAS,
                tools=[_WEATHER_TOOL],
                messages=[
                    {"role": "user", "content": "What is the weather in Lisbon?"}
                ],
            )
        ),
        script=_script(("/chat/completions", UpstreamReply(body=_TOOL_REPLY))),
    ),
    FixtureCase(
        id="gf.anthropic.messages.nonstream.passthrough",
        matrix_rows=["B7", "P10"],
        description=(
            "Synthetic. A Claude subscription: the body goes upstream "
            "verbatim, so the system block array and its cache_control "
            "survive untranslated, and the upstream JSON (including the "
            "cache usage split) is relayed as is."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(
            messages_body(
                _CLAUDE_ALIAS,
                system=[
                    {
                        "type": "text",
                        "text": "You are terse.",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            )
        ),
        script=script_messages(
            _SUB_IDENTIFIER,
            usage={
                "input_tokens": 3,
                "cache_creation_input_tokens": 8,
                "cache_read_input_tokens": 0,
                "output_tokens": 9,
            },
        ),
    ),
    FixtureCase(
        id="gf.anthropic.messages.passthrough",
        matrix_rows=["R5", "P10"],
        description=(
            "Synthetic. The passthrough's header contract: the client's "
            "anthropic-beta flags are merged after oauth-2025-04-20, the "
            "client's anthropic-version is kept, and the model credential "
            "goes upstream as a bearer, never as x-api-key."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(
            messages_body(_CLAUDE_ALIAS),
            {
                **ANTHROPIC_HEADERS,
                "anthropic-beta": "interleaved-thinking-2025-05-14",
            },
        ),
        script=script_messages(_SUB_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.provider.anthropic.passthrough_json",
        matrix_rows=["P10"],
        description=(
            "Synthetic. A tool round on the passthrough: Anthropic tool "
            "definitions go upstream untouched and the upstream's tool_use "
            "reply is relayed verbatim."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS, tools=[_WEATHER_TOOL])),
        script=script_messages(
            _SUB_IDENTIFIER,
            content=[
                {
                    "type": "tool_use",
                    "id": "toolu_golden_1",
                    "name": "get_weather",
                    "input": {"city": "Lisbon"},
                }
            ],
            stop_reason="tool_use",
        ),
    ),
]

# ---------------------------------------------------------------------------
# R5/B8/P10: Messages, streaming
# ---------------------------------------------------------------------------

_STREAM_CASES = [
    FixtureCase(
        id="gf.anthropic.messages.stream",
        matrix_rows=["R5", "B8"],
        description=(
            "Synthetic. stream:true on an Anthropic API-key model: litellm "
            "streams from /v1/messages and the gateway re-emits Anthropic "
            "events, ending in message_stop and never an OpenAI [DONE]."
        ),
        seed=SeedSpec(**_API_SEED),
        request=_post(messages_body(_API_ALIAS, stream=True), stream=True),
        script=_script(("/messages", _sse(_API_IDENTIFIER))),
    ),
    FixtureCase(
        id="gf.anthropic.messages.stream.transcode",
        matrix_rows=["B8"],
        description=(
            "Synthetic. A streamed tool call from an OpenAI model behind the "
            "Anthropic route: the chat chunks become content_block_start "
            "(tool_use), input_json_delta fragments and a message_delta with "
            "stop_reason tool_use."
        ),
        seed=SeedSpec(),
        request=_post(
            messages_body(
                _OPENAI_ALIAS,
                stream=True,
                tools=[_WEATHER_TOOL],
                messages=[
                    {"role": "user", "content": "What is the weather in Lisbon?"}
                ],
            ),
            stream=True,
        ),
        script=_script(("/chat/completions", UpstreamReply(sse=_tool_stream_body()))),
    ),
    FixtureCase(
        id="gf.anthropic.messages.stream.passthrough",
        matrix_rows=["B8", "P10"],
        description=(
            "Synthetic. A subscription stream is relayed frame for frame; the "
            "gateway only side-parses it for usage."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS, stream=True), stream=True),
        script=_script(("/messages", _sse(_SUB_IDENTIFIER))),
    ),
    FixtureCase(
        id="gf.provider.anthropic.passthrough_stream",
        matrix_rows=["P10", "S1"],
        description=(
            "Synthetic. The side parser on a relayed stream: cache creation "
            "and cache read tokens from message_start and output tokens from "
            "message_delta land in the usage row, while the frames reach the "
            "client unchanged."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS, stream=True), stream=True),
        script=_script(
            (
                "/messages",
                _sse(
                    _SUB_IDENTIFIER,
                    usage={
                        "input_tokens": 3,
                        "cache_creation_input_tokens": 5,
                        "cache_read_input_tokens": 40,
                        "output_tokens": 1,
                    },
                ),
            )
        ),
    ),
    FixtureCase(
        id="gf.anthropic.messages.stream.error",
        matrix_rows=["B8", "P13"],
        description=(
            "Synthetic. The upstream drops the connection mid-message (no "
            "terminating chunk). Output was already emitted, so nothing is "
            "retried: the client gets an Anthropic event: error and no "
            "message_stop."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS, stream=True), stream=True),
        script=_script(
            (
                "/messages",
                UpstreamReply(
                    sse=anthropic_stream_body(_SUB_IDENTIFIER, complete=False),
                    truncate=True,
                ),
            )
        ),
    ),
]

# ---------------------------------------------------------------------------
# R5/A2/P10/G9: errors and headers
# ---------------------------------------------------------------------------

_RATE_LIMIT_HEADERS = {
    "anthropic-ratelimit-unified-status": "allowed",
    "anthropic-ratelimit-unified-5h-utilization": "0.25",
    "anthropic-ratelimit-unified-5h-reset": "1767225600",
    "x-should-retry": "true",
}

_ERROR_CASES = [
    FixtureCase(
        id="gf.anthropic.errors",
        matrix_rows=["R5", "R14"],
        description=(
            "Synthetic. An upstream 400 on the transcode path is answered in "
            "the Anthropic error envelope, not the OpenAI one."
        ),
        seed=SeedSpec(),
        request=_post(messages_body(_OPENAI_ALIAS)),
        script=_script(
            (
                "/chat/completions",
                UpstreamReply(
                    status=400,
                    body={
                        "error": {
                            "message": "max_tokens is too large",
                            "type": "invalid_request_error",
                        }
                    },
                ),
            )
        ),
    ),
    FixtureCase(
        id="gf.provider.anthropic.passthrough_error",
        matrix_rows=["P10", "G9"],
        description=(
            "Synthetic. The subscription upstream answers 429 "
            "rate_limit_error. 429 is not in the passthrough's transient "
            "set, so it is not retried; status, error type and message are "
            "kept, and the rate-limit headers are relayed on the error."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS)),
        script=_script(
            (
                "/messages",
                UpstreamReply(
                    status=429,
                    body={
                        "type": "error",
                        "error": {
                            "type": "rate_limit_error",
                            "message": "Number of requests has exceeded your limit",
                        },
                    },
                    headers={
                        "anthropic-ratelimit-unified-status": "rejected",
                        "anthropic-ratelimit-unified-5h-reset": "1767225600",
                        "x-should-retry": "false",
                        "retry-after": "30",
                    },
                ),
            )
        ),
    ),
    FixtureCase(
        id="gf.anthropic.messages.headers",
        matrix_rows=["B7", "G9"],
        description=(
            "Synthetic. Upstream anthropic-ratelimit-unified-* and "
            "x-should-retry headers are relayed to the Anthropic client on "
            "success."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS)),
        script=_script(
            (
                "/messages",
                UpstreamReply(
                    body=anthropic_reply(_SUB_IDENTIFIER),
                    headers=_RATE_LIMIT_HEADERS,
                ),
            )
        ),
    ),
    FixtureCase(
        id="gf.anthropic.headers",
        matrix_rows=["A2", "P10"],
        description=(
            "Synthetic. Client identity on the Anthropic route: unknown "
            "anthropic-* headers are forwarded upstream verbatim, the "
            "bounded x-client-request-id and the Claude Code user agent are "
            "attributed in the usage row."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post(
            messages_body(_CLAUDE_ALIAS),
            {
                **ANTHROPIC_HEADERS,
                "anthropic-dangerous-direct-browser-access": "true",
                "user-agent": "claude-cli/2.1.0 (external, cli)",
                "x-client-request-id": "golden-client-request-1",
            },
        ),
        script=script_messages(_SUB_IDENTIFIER),
    ),
]

# ---------------------------------------------------------------------------
# R7: listing
# ---------------------------------------------------------------------------

_LISTING_CASES = [
    FixtureCase(
        id="gf.anthropic.models.list",
        matrix_rows=["R7"],
        description=(
            "Synthetic. GET /anthropic/v1/models with a bearer: every alias "
            "this key may use, in Anthropic's shape (type, id, display_name, "
            "ISO created_at) with first_id/last_id and has_more false. No "
            "usage row."
        ),
        seed=SeedSpec(
            **_API_SEED,
            models=[{"alias": _OPENAI_ALIAS}],
            point_at_upstream=False,
        ),
        request=_list(_BEARER_HEADERS),
    ),
]

# ---------------------------------------------------------------------------
# R6/B9: count_tokens
# ---------------------------------------------------------------------------

_COUNT_BODY = messages_body(_API_ALIAS)
del _COUNT_BODY["max_tokens"]

_COUNT_CASES = [
    FixtureCase(
        id="gf.anthropic.count_tokens.upstream",
        matrix_rows=["R6", "P10"],
        description=(
            "Synthetic. A subscription model forwards count_tokens upstream "
            "with the same bearer and OAuth beta flag as the passthrough, and "
            "relays the count. No usage row and no budget charge."
        ),
        seed=SeedSpec(**_SUB_SEED),
        request=_post({**_COUNT_BODY, "model": _CLAUDE_ALIAS}, path=_COUNT_PATH),
        script=_script(
            ("/messages/count_tokens", UpstreamReply(body={"input_tokens": 42}))
        ),
    ),
    FixtureCase(
        id="gf.anthropic.count_tokens.forwarded",
        matrix_rows=["B9"],
        description=(
            "Synthetic. An Anthropic API-key model forwards count_tokens with "
            "the model's key as x-api-key and the model spelling mapped to "
            "the upstream identifier."
        ),
        seed=SeedSpec(**_API_SEED),
        request=_post(_COUNT_BODY, path=_COUNT_PATH),
        script=_script(
            ("/messages/count_tokens", UpstreamReply(body={"input_tokens": 42}))
        ),
    ),
    FixtureCase(
        id="gf.anthropic.count_tokens.estimate",
        matrix_rows=["R6"],
        description=(
            "Synthetic. A non-Anthropic model has nowhere to forward to: the "
            "gateway answers {input_tokens} from its local estimate and "
            "calls no upstream."
        ),
        seed=SeedSpec(),
        request=_post({**_COUNT_BODY, "model": _OPENAI_ALIAS}, path=_COUNT_PATH),
    ),
    FixtureCase(
        id="gf.anthropic.count_tokens.estimated",
        matrix_rows=["B9"],
        description=(
            "Synthetic. The estimate counts the system prompt and every turn, "
            "not only the last message."
        ),
        seed=SeedSpec(),
        request=_post(
            {
                "model": _OPENAI_ALIAS,
                "system": "You are a careful assistant who answers briefly.",
                "messages": [
                    {"role": "user", "content": "Say hello."},
                    {"role": "assistant", "content": "Hello there."},
                    {"role": "user", "content": "Now say goodbye, politely."},
                ],
            },
            path=_COUNT_PATH,
        ),
    ),
    FixtureCase(
        id="gf.anthropic.count_tokens.denied",
        matrix_rows=["R6", "M6"],
        description=(
            "Synthetic. count_tokens still enforces allowlists: the key may "
            "only use another model, so the Anthropic client gets the 400 "
            "invalid_request_error remap and nothing is forwarded."
        ),
        seed=SeedSpec(**_API_SEED, key={"allowed_models": ["golden/other"]}),
        request=_post(_COUNT_BODY, path=_COUNT_PATH),
    ),
]

# ---------------------------------------------------------------------------
# A2: ingress credential extraction
# ---------------------------------------------------------------------------

_INGRESS_CASES = [
    FixtureCase(
        id="gf.auth.anthropic.missing_version",
        matrix_rows=["A2"],
        description=(
            "Synthetic. No anthropic-version header: 400 "
            "invalid_request_error before authentication runs."
        ),
        seed=SeedSpec(**_API_SEED, point_at_upstream=False),
        request=_post(
            messages_body(_API_ALIAS),
            {"x-api-key": TOKEN_PLACEHOLDER, "content-type": "application/json"},
        ),
    ),
    FixtureCase(
        id="gf.auth.anthropic.x_api_key",
        matrix_rows=["A2"],
        description=(
            "Synthetic. x-api-key wins over a bearer: the request carries a "
            "valid key in x-api-key and garbage in Authorization, and is "
            "served."
        ),
        seed=SeedSpec(**_API_SEED),
        request=_post(
            messages_body(_API_ALIAS),
            {**ANTHROPIC_HEADERS, "authorization": "Bearer not-a-preloop-key"},
        ),
        script=script_messages(_API_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.auth.anthropic.bearer",
        matrix_rows=["A2"],
        description=(
            "Synthetic. A Preloop key as a bearer with no x-api-key: it is "
            "not a JWT (no IdP candidate) and carries no Claude org header "
            "(no seat lookup), so it falls through to normal key auth."
        ),
        seed=SeedSpec(**_API_SEED),
        request=_post(messages_body(_API_ALIAS), _BEARER_HEADERS),
        script=script_messages(_API_IDENTIFIER),
    ),
]

# ---------------------------------------------------------------------------
# A5: trusted upstream
# ---------------------------------------------------------------------------

_TRUSTED_CASES = [
    FixtureCase(
        id="gf.auth.anthropic.trusted_valid",
        matrix_rows=["A5"],
        description=(
            "Synthetic. A trusted-upstream key with a stored secret, the "
            "matching x-preloop-upstream-secret and asserted identity "
            "headers: a gateway subject is upserted on the key (unlinked, "
            "the email is not a member) and the usage row is attributed to "
            "it with gateway_source claude_apps_gateway."
        ),
        seed=SeedSpec(
            **_API_SEED,
            key={"trusted_upstream": {"secret": True}},
            observe=["gateway_subject"],
        ),
        request=_post(
            messages_body(_API_ALIAS),
            {
                **ANTHROPIC_HEADERS,
                **_IDENTITY,
                "x-preloop-upstream-secret": UPSTREAM_SECRET_PLACEHOLDER,
            },
        ),
        script=script_messages(_API_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.auth.anthropic.trusted_secret_wrong",
        matrix_rows=["A5", "A10"],
        description=(
            "Synthetic. The same key with the wrong upstream secret: 401 "
            "authentication_error, and no subject is created."
        ),
        seed=SeedSpec(
            **_API_SEED,
            point_at_upstream=False,
            key={"trusted_upstream": {"secret": True}},
            observe=["gateway_subject"],
        ),
        request=_post(
            messages_body(_API_ALIAS),
            {
                **ANTHROPIC_HEADERS,
                **_IDENTITY,
                "x-preloop-upstream-secret": "golden-wrong-secret",
            },
        ),
    ),
    FixtureCase(
        id="gf.anthropic.trusted_denial_429",
        matrix_rows=["A5", "G2"],
        description=(
            "Synthetic. A trusted upstream's subject over its per-subject "
            "budget gets the 429 contract its proxies understand: "
            "billing_error, retry-after and x-should-retry false, with no "
            "origin field."
        ),
        seed=SeedSpec(
            **_API_SEED,
            point_at_upstream=False,
            key={
                "trusted_upstream": {
                    "per_subject_budget": {
                        "period": "monthly",
                        "hard_limit_usd": 0.000001,
                    }
                }
            },
            observe=["gateway_subject"],
        ),
        request=_post(messages_body(_API_ALIAS), {**ANTHROPIC_HEADERS, **_IDENTITY}),
    ),
]

# ---------------------------------------------------------------------------
# A4/M2: Claude seats
# ---------------------------------------------------------------------------

_SEAT_CASES = [
    FixtureCase(
        id="gf.auth.anthropic.seat_valid",
        matrix_rows=["A4"],
        description=(
            "Synthetic. A seat token with a signed connection header: the "
            "profile endpoint confirms the organization, the request goes to "
            "Anthropic's base URL (never the model's endpoint) with the "
            "seat's own token, and the seat becomes subject claude:<uuid>."
        ),
        seed=SeedSpec(**_SEAT_SEED),
        request=_post(messages_body(_SEAT_ALIAS), _SEAT_HEADERS),
        script=_script(
            ("/api/oauth/profile", _profile(_ORG)),
            ("/messages", UpstreamReply(body=anthropic_reply("claude-sonnet-4-5"))),
        ),
    ),
    FixtureCase(
        id="gf.auth.anthropic.seat_rejected",
        matrix_rows=["A4", "A10"],
        description=(
            "Synthetic. The profile names a different Claude organization: "
            "401, nothing forwarded, no subject, and the refusal is audited "
            "(no usage row exists to carry it)."
        ),
        seed=SeedSpec(**{**_SEAT_SEED, "observe": ["gateway_subject", "audit_log"]}),
        request=_post(messages_body(_SEAT_ALIAS), _SEAT_HEADERS),
        script=_script(("/api/oauth/profile", _profile(_OTHER_ORG))),
    ),
    FixtureCase(
        id="gf.anthropic.seat_stream",
        matrix_rows=["A4", "B8"],
        description=(
            "Synthetic. A streaming seat request: relayed verbatim from "
            "Anthropic's base URL under the seat's token."
        ),
        seed=SeedSpec(**_SEAT_SEED),
        request=_post(
            messages_body(_SEAT_ALIAS, stream=True), _SEAT_HEADERS, stream=True
        ),
        script=_script(
            ("/api/oauth/profile", _profile(_ORG)),
            ("/messages", _sse("claude-sonnet-4-5")),
        ),
    ),
    FixtureCase(
        id="gf.models.anthropic.seat_filtered",
        matrix_rows=["M2", "A4"],
        description=(
            "Synthetic. A seat lists models: only provider-anthropic models "
            "are shown, because a seat token may only be spent at Anthropic."
        ),
        seed=SeedSpec(**{**_SEAT_SEED, "models": [{"alias": _OPENAI_ALIAS}]}),
        request=_list(_SEAT_HEADERS),
        script=_script(("/api/oauth/profile", _profile(_ORG))),
    ),
]

# ---------------------------------------------------------------------------
# A3: customer IdP
# ---------------------------------------------------------------------------


def _idp_case(fixture_id: str, description: str, idp: dict[str, Any]) -> FixtureCase:
    valid = idp.get("token", "valid") == "valid" and not idp.get("issuer_down")
    return FixtureCase(
        id=fixture_id,
        matrix_rows=["A3"] if valid else ["A3", "A10"],
        description="Synthetic. " + description,
        seed=SeedSpec(
            **_API_SEED,
            point_at_upstream=valid,
            bearer="idp",
            idp=idp,
            observe=["gateway_subject"],
        ),
        request=_post(messages_body(_API_ALIAS), _BEARER_HEADERS),
        script=script_messages(_API_IDENTIFIER) if valid else (lambda _script: None),
    )


_IDP_CASES = [
    _idp_case(
        "gf.auth.anthropic.idp_valid",
        "A JWT from a registered issuer, verified against its JWKS: the "
        "binding key supplies the account, a gateway subject is created for "
        "the token's subject, and usage records auth_method idp.",
        {"token": "valid"},
    ),
    _idp_case(
        "gf.auth.anthropic.idp_rejected",
        "A JWT naming a registered issuer but signed by another key: once a "
        "token is an issuer candidate it never falls through to other auth; "
        "401 with WWW-Authenticate.",
        {"token": "foreign_key"},
    ),
    _idp_case(
        "gf.auth.anthropic.idp_fail_closed",
        "A valid JWT while the issuer's discovery/JWKS is unreachable: the "
        "gateway fails closed with 401 rather than admitting it unverified.",
        {"token": "valid", "issuer_down": True},
    ),
]

# ---------------------------------------------------------------------------
# A9/M7: parked by slice 1 behind fixed Anthropic URLs
# ---------------------------------------------------------------------------

_PARKED_CASES = [
    FixtureCase(
        id="gf.auth.credentials.oauth_refresh",
        matrix_rows=["A9"],
        description=(
            "Synthetic. The subscription's access token has expired: the "
            "gateway refreshes it at the Claude Code token endpoint, stores "
            "the rotated credential (secret version bumped) and sends the "
            "new access token upstream."
        ),
        seed=SeedSpec(
            **{
                **_SUB_SEED,
                "credential": "claude_oauth_expired",
                "anthropic_hosts": "loopback",
                "observe": ["model_secret"],
            }
        ),
        request=_post(messages_body(_CLAUDE_ALIAS)),
        script=_script(
            (
                "/oauth/token",
                UpstreamReply(
                    body={
                        "access_token": MODEL_OAUTH_REFRESHED_ACCESS,
                        "refresh_token": MODEL_OAUTH_ROTATED_REFRESH,
                        "expires_in": 3600,
                    }
                ),
            ),
            ("/messages", UpstreamReply(body=anthropic_reply(_SUB_IDENTIFIER))),
        ),
    ),
    FixtureCase(
        id="gf.models.claude_autoreg.rejected",
        matrix_rows=["M7"],
        description=(
            "Synthetic. Autoregistration with upstream verification on: "
            "Anthropic's models endpoint answers 404 for the unknown "
            "claude-* identifier, so no sibling row or binding is created."
        ),
        seed=SeedSpec(
            **{
                **_AUTOREG_SEED,
                "settings": {
                    "model_gateway_claude_family_autoregister_verify_upstream": True
                },
                "anthropic_hosts": "loopback",
            }
        ),
        request=_post(messages_body("anthropic/claude-sonnet-4-9")),
        script=_script(
            (
                MODEL_BY_ID,
                UpstreamReply(
                    status=404,
                    body={
                        "type": "error",
                        "error": {"type": "not_found_error", "message": "model"},
                    },
                ),
            )
        ),
    ),
]

ANTHROPIC_CASES: list[FixtureCase] = [
    *_NONSTREAM_CASES,
    *_STREAM_CASES,
    *_ERROR_CASES,
    *_LISTING_CASES,
    *_COUNT_CASES,
    *_INGRESS_CASES,
    *_TRUSTED_CASES,
    *_SEAT_CASES,
    *_IDP_CASES,
    *_PARKED_CASES,
]
