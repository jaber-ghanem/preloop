"""T0.3b slice 11: the ChatGPT Codex backend over HTTP and WebSocket.

The ids the T0.2 inventory routed to T3.8 and T3.9, plus the account-level
WebSocket override (F9) that shares T3.9's precedence rule. Every case runs
as a managed Codex agent whose key is bound to a subscription-OAuth
``openai-codex`` model, because that credential is principal-bound: no other
caller may use it. ``codex_hosts: loopback`` points the backend's fixed
URLs (HTTP Responses, the Responses WebSocket, the model catalog) at the
loopback upstreams.

What a port has to keep, recorded here:

* The gateway always calls the backend with ``stream: true`` and
  ``store: false``, aggregates the event stream, and only then answers the
  client. A streaming client gets a stream synthesized from the aggregate.
* Unsupported top-level parameters are dropped, not translated, except
  ``reasoning_effort``; chat requests are rebuilt as Responses payloads and
  the answer mapped back.
* The routing headers (``session-id``, ``thread-id``, ``x-codex-*``…) are
  relayed from an allowlist, and the backend's ``x-codex-turn-state`` comes
  back to the client.
* Over the WebSocket, the second turn of a session sends only the new items
  after ``previous_response_id`` when the input grew by exactly the last
  output; a refused upgrade sends that request over HTTP and keeps the
  session on HTTP.
"""

from __future__ import annotations

import json
from typing import Any

from ..recorder import BEARER_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript, WsScript

_CHAT_PATH = "/openai/v1/chat/completions"
_RESPONSES_PATH = "/openai/v1/responses"
_MODELS_PATH = "/openai/v1/models?client_version=0.99.0"

#: The subscription template: a ChatGPT Codex model bound to agent ``a``.
_ALIAS = "openai/gpt-golden"
_IDENTIFIER = "gpt-golden"

#: A Codex-family id the account has not registered.
_UNREGISTERED = "gpt-golden-mini"

_SESSION = "golden-codex-session"

_HEADERS = {
    "authorization": BEARER_PLACEHOLDER,
    "content-type": "application/json",
}

#: Codex CLI headers on a session's request.
_SESSION_HEADERS = {**_HEADERS, "session-id": _SESSION}


def _seed(**overrides: Any) -> SeedSpec:
    """A Codex agent ``a`` keyed to a bound ChatGPT subscription model."""
    base: dict[str, Any] = {
        "alias": _ALIAS,
        "provider_name": "openai-codex",
        "model_identifier": _IDENTIFIER,
        "credential": "codex_oauth",
        "point_at_upstream": False,
        "agents": [{"name": "a", "agent_kind": "codex"}],
        "bindings": [{"agent": "a", "alias": _ALIAS}],
        "key": {"agent": "a"},
        "codex_hosts": "loopback",
    }
    base.update(overrides)
    return SeedSpec(**base)


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def _message(item_id: str, text: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text}],
    }


def _usage(input_tokens: int = 21, output_tokens: int = 7) -> dict[str, Any]:
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": input_tokens + output_tokens,
    }


def _events(response_id: str, *items: dict[str, Any]) -> list[dict[str, Any]]:
    """The backend's events for one turn whose items arrive whole."""
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": {"id": response_id}},
    ]
    for index, item in enumerate(items):
        events.append(
            {"type": "response.output_item.added", "output_index": index, "item": item}
        )
        events.append(
            {"type": "response.output_item.done", "output_index": index, "item": item}
        )
    events.append(
        {
            "type": "response.completed",
            "response": {"id": response_id, "usage": _usage()},
        }
    )
    return events


def _sse(events: list[dict[str, Any]]) -> str:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )


def _http_reply(
    events: list[dict[str, Any]], headers: dict[str, str] | None = None
) -> UpstreamReply:
    return UpstreamReply(status=200, sse=_sse(events), headers=dict(headers or {}))


def _script_http(*replies: UpstreamReply) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push("/responses", *replies)

    return script


_HELLO = _events("resp_golden_1", _message("msg_golden_1", "Hello there."))


def _responses_body(*items: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "model": _ALIAS,
        "instructions": "You are a coding agent.",
        "input": list(items) or [_user("Say hello.")],
        **extra,
    }


def _chat_body(**extra: Any) -> dict[str, Any]:
    return {
        "model": _ALIAS,
        "messages": [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": "Say hello."},
        ],
        **extra,
    }


# ---------------------------------------------------------------------------
# P8, B6: HTTP transport and the chat/Responses bridge
# ---------------------------------------------------------------------------

_SPLIT_TEXT_EVENTS: list[dict[str, Any]] = [
    {"type": "response.created", "response": {"id": "resp_golden_agg"}},
    {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {
            "id": "msg_golden_agg",
            "type": "message",
            "role": "assistant",
            "content": [],
        },
    },
    {
        "type": "response.output_text.delta",
        "item_id": "msg_golden_agg",
        "output_index": 0,
        "content_index": 0,
        "delta": "Checking ",
    },
    {
        "type": "response.output_text.delta",
        "item_id": "msg_golden_agg",
        "output_index": 0,
        "content_index": 0,
        "delta": "the weather.",
    },
    {
        "type": "response.output_item.done",
        "output_index": 0,
        "item": {
            "id": "msg_golden_agg",
            "type": "message",
            "role": "assistant",
            "content": [],
        },
    },
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {
            "id": "fc_golden_agg",
            "type": "function_call",
            "call_id": "call_golden_agg",
            "name": "get_weather",
            "arguments": "",
        },
    },
    {
        "type": "response.function_call_arguments.delta",
        "item_id": "fc_golden_agg",
        "output_index": 1,
        "delta": '{"city":',
    },
    {
        "type": "response.function_call_arguments.delta",
        "item_id": "fc_golden_agg",
        "output_index": 1,
        "delta": '"Paris"}',
    },
    {
        "type": "response.output_item.done",
        "output_index": 1,
        "item": {
            "id": "fc_golden_agg",
            "type": "function_call",
            "status": "completed",
            "call_id": "call_golden_agg",
            "name": "get_weather",
            "arguments": '{"city":"Paris"}',
        },
    },
    {
        "type": "response.completed",
        "response": {"id": "resp_golden_agg", "usage": _usage(30, 12)},
    },
]

_WEATHER_TOOL_CHAT = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}

_WEATHER_TOOL_RESPONSES = {
    "type": "function",
    "name": "get_weather",
    "description": "Current weather for a city.",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}

#: A freeform (custom) tool, as Codex sends ``apply_patch``.
_PATCH_TOOL = {
    "type": "custom",
    "name": "apply_patch",
    "description": "Apply a patch to the workspace.",
}

_TOOL_CALL_EVENTS = _events(
    "resp_golden_tool",
    {
        "id": "fc_golden_tool",
        "type": "function_call",
        "status": "completed",
        "call_id": "call_golden_tool",
        "name": "get_weather",
        "arguments": '{"city":"Paris"}',
    },
)

_HTTP_CASES = [
    FixtureCase(
        id="gf.provider.codex.http_responses",
        matrix_rows=["P8", "B6"],
        description=(
            "Synthetic. A non-streaming /responses request on a ChatGPT "
            "subscription model goes to the Codex backend as stream:true, "
            "store:false, with only the parameters the backend accepts "
            "(max_output_tokens and temperature are dropped), model set to the "
            "upstream identifier, the subscription's bearer and "
            "chatgpt-account-id, OpenAI-Beta responses=experimental and "
            "originator preloop. prompt_cache_key becomes the session-id header "
            "when the client sends none. The SSE answer is aggregated into one "
            "Responses object; the usage row records transport http and the "
            "global override source."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_RESPONSES_PATH,
            headers=dict(_HEADERS),
            body=_responses_body(
                max_output_tokens=256,
                temperature=0.2,
                prompt_cache_key="golden-cache-key",
            ),
        ),
        script=_script_http(_http_reply(_HELLO)),
    ),
    FixtureCase(
        id="gf.provider.codex.http_chat_bridge",
        matrix_rows=["P8", "B6"],
        description=(
            "Synthetic. A non-streaming chat completion on a Codex model is "
            "rebuilt as a Codex Responses payload: the system message becomes "
            "instructions, the messages become input items, reasoning_effort "
            "becomes reasoning.effort, and max_tokens is dropped. The "
            "aggregated answer is mapped back to a chat.completion with usage."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(_HEADERS),
            body=_chat_body(reasoning_effort="low", max_tokens=64),
        ),
        script=_script_http(_http_reply(_HELLO)),
    ),
    FixtureCase(
        id="gf.provider.codex.chat_stream_bridge",
        matrix_rows=["B6"],
        description=(
            "Synthetic. A streaming chat completion on a Codex model makes one "
            "upstream call that is aggregated in full first; the client then "
            "gets chat.completion.chunk frames synthesized from the aggregate, "
            "a usage chunk and [DONE]."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(_HEADERS),
            body=_chat_body(stream=True, stream_options={"include_usage": True}),
            stream=True,
        ),
        script=_script_http(_http_reply(_HELLO)),
    ),
    FixtureCase(
        id="gf.provider.codex.responses_aggregate",
        matrix_rows=["B6", "P8"],
        description=(
            "Synthetic. A streaming /responses request on a Codex model: the "
            "upstream's text arrives as two deltas and a function call's "
            "arguments as two more. The gateway aggregates them (text joined, "
            "arguments joined) and streams a synthesized Responses event "
            "sequence. A custom (freeform) tool in the request reaches the "
            "backend unchanged: the Codex path does not rewrite tools."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_RESPONSES_PATH,
            headers=dict(_HEADERS),
            body=_responses_body(
                stream=True,
                tools=[_WEATHER_TOOL_RESPONSES, _PATCH_TOOL],
            ),
            stream=True,
        ),
        script=_script_http(_http_reply(_SPLIT_TEXT_EVENTS)),
    ),
    FixtureCase(
        id="gf.provider.codex.tools",
        matrix_rows=["P8", "B6"],
        description=(
            "Synthetic. Chat tools and tool_choice are flattened into the "
            "Responses shape the Codex backend takes ({type, name, "
            "description, parameters} and {type: function, name}); the "
            "backend's function_call item comes back as a chat tool_call with "
            "finish_reason tool_calls."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(_HEADERS),
            body=_chat_body(
                tools=[_WEATHER_TOOL_CHAT],
                tool_choice={"type": "function", "function": {"name": "get_weather"}},
            ),
        ),
        script=_script_http(_http_reply(_TOOL_CALL_EVENTS)),
    ),
    FixtureCase(
        id="gf.provider.codex.turn_state",
        matrix_rows=["P8", "B6"],
        description=(
            "Synthetic. The backend's x-codex-turn-state response header is "
            "relayed to the client, so Codex can replay it on the next request "
            "of the turn."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_RESPONSES_PATH,
            headers=dict(_SESSION_HEADERS),
            body=_responses_body(),
        ),
        script=_script_http(
            _http_reply(_HELLO, {"x-codex-turn-state": "golden-turn-state-1"})
        ),
    ),
    FixtureCase(
        id="gf.provider.codex.turn_state_header",
        matrix_rows=["P8", "B6"],
        description=(
            "Synthetic. The client's Codex routing headers (session-id, "
            "thread-id, x-client-request-id, x-codex-turn-state, "
            "x-codex-window-id, x-openai-subagent) are relayed to the backend "
            "verbatim; a header outside that allowlist (x-codex-unknown) is "
            "not."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=_RESPONSES_PATH,
            headers={
                **_SESSION_HEADERS,
                "thread-id": "golden-codex-thread",
                "x-client-request-id": "golden-request-1",
                "x-codex-turn-state": "golden-turn-state-0",
                "x-codex-window-id": "golden-window",
                "x-codex-unknown": "dropped",
                "x-openai-subagent": "review",
            },
            body=_responses_body(),
        ),
        script=_script_http(_http_reply(_HELLO)),
    ),
]


# ---------------------------------------------------------------------------
# P9, F4, F9: the upstream WebSocket and its switches
# ---------------------------------------------------------------------------

_WS_ON = {"codex_upstream_websocket": True}

_FIRST_TURN = [_user("Say hello.")]
_FIRST_OUTPUT = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "Hello there."}],
}
_SECOND_TURN = [*_FIRST_TURN, _FIRST_OUTPUT, _user("And goodbye.")]

_GOODBYE = _events("resp_golden_2", _message("msg_golden_2", "Goodbye."))

_PREVIOUS_RESPONSE_NOT_FOUND = [
    {
        "type": "error",
        "status": 400,
        "error": {
            "code": "previous_response_not_found",
            "message": "Previous response with id 'resp_golden_1' not found.",
        },
    }
]


def _ws_request(*items: dict[str, Any]) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=_RESPONSES_PATH,
        headers=dict(_SESSION_HEADERS),
        body=_responses_body(*items),
    )


def _ws_answers(*replies: list[dict[str, Any]]) -> Any:
    def script(upstream: WsScript) -> None:
        upstream.answer(*replies)

    return script


def _refuse_upgrade(upstream: WsScript) -> None:
    upstream.refuse(426)


def _flag_case(
    fixture_id: str, rows: list[str], description: str, seed: SeedSpec
) -> FixtureCase:
    """One request; the transport the switches chose is the observable."""
    return FixtureCase(
        id=fixture_id,
        matrix_rows=rows,
        description=description,
        seed=seed,
        request=_ws_request(*_FIRST_TURN),
        script=_script_http(_http_reply(_HELLO)),
        ws_script=_ws_answers(_HELLO),
    )


_WS_CASES = [
    FixtureCase(
        id="gf.provider.codex.ws_incremental",
        matrix_rows=["P9"],
        description=(
            "Synthetic. With the WebSocket on, a session's first request opens "
            "one socket (the subscription bearer, chatgpt-account-id, "
            "OpenAI-Beta responses_websockets and the session-id on the "
            "upgrade) and sends a full response.create frame. The second "
            "request's input is the first input, the first output and one new "
            "message, so the same socket carries only the new message after "
            "previous_response_id. Both usage rows record transport ws; "
            "ws_mode is full, then incremental. No HTTP request is made."
        ),
        seed=_seed(settings=_WS_ON),
        prelude=[_ws_request(*_FIRST_TURN)],
        request=_ws_request(*_SECOND_TURN),
        ws_script=_ws_answers(_HELLO, _GOODBYE),
    ),
    FixtureCase(
        id="gf.provider.codex.ws_full_resend",
        matrix_rows=["P9"],
        description=(
            "Synthetic. As ws_incremental, but the backend answers the "
            "incremental frame with previous_response_not_found. The gateway "
            "drops that socket, opens a second one and resends the whole input "
            "once; the client gets the second answer with status 200 and the "
            "usage row records ws_mode full."
        ),
        seed=_seed(settings=_WS_ON),
        prelude=[_ws_request(*_FIRST_TURN)],
        request=_ws_request(*_SECOND_TURN),
        ws_script=_ws_answers(_HELLO, _PREVIOUS_RESPONSE_NOT_FOUND, _GOODBYE),
    ),
    FixtureCase(
        id="gf.provider.codex.ws_http_fallback",
        matrix_rows=["P9"],
        description=(
            "Synthetic. The backend refuses the upgrade with 426. That request "
            "goes over HTTP instead, and the session is marked HTTP-only, so "
            "the next request of the same session makes no upgrade attempt at "
            "all. Both usage rows record transport http."
        ),
        seed=_seed(settings=_WS_ON),
        prelude=[_ws_request(*_FIRST_TURN)],
        request=_ws_request(*_SECOND_TURN),
        script=_script_http(_http_reply(_HELLO), _http_reply(_GOODBYE)),
        ws_script=_refuse_upgrade,
    ),
    _flag_case(
        "gf.flag.codex_ws.global",
        ["F4", "P9"],
        "Synthetic. CODEX_UPSTREAM_WEBSOCKET on, no account or model "
        "override: the call goes over the WebSocket and the usage row "
        "records ws_override_source global.",
        _seed(settings=_WS_ON),
    ),
    _flag_case(
        "gf.flag.codex_ws.account",
        ["F4", "F9"],
        "Synthetic. CODEX_UPSTREAM_WEBSOCKET on, but the account's "
        "meta_data.codex_upstream_websocket is false: the account wins, the "
        "call goes over HTTP and the usage row records ws_override_source "
        "account.",
        _seed(settings=_WS_ON, account_meta={"codex_upstream_websocket": False}),
    ),
    _flag_case(
        "gf.flag.account.codex_ws",
        ["F9", "F4"],
        "Synthetic. CODEX_UPSTREAM_WEBSOCKET off (the default), the account's "
        "meta_data.codex_upstream_websocket true: the account opts in, the "
        "call goes over the WebSocket and the usage row records "
        "ws_override_source account.",
        _seed(account_meta={"codex_upstream_websocket": True}),
    ),
    _flag_case(
        "gf.flag.codex_ws.model",
        ["F4"],
        "Synthetic. The account turns the WebSocket off, the openai-codex "
        "model's own meta_data.codex_upstream_websocket turns it on: the "
        "model wins, the call goes over the WebSocket and the usage row "
        "records ws_override_source model.",
        _seed(
            account_meta={"codex_upstream_websocket": False},
            extra_meta={"codex_upstream_websocket": True},
        ),
    ),
]


# ---------------------------------------------------------------------------
# R1, M1, M8: the Codex model catalog and family autoregistration
# ---------------------------------------------------------------------------


def _catalog_entry(slug: str) -> dict[str, Any]:
    return {
        "slug": slug,
        "display_name": slug,
        "default_reasoning_level": "medium",
        "visibility": "list",
    }


def _script_catalog(*slugs: str) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/models",
            UpstreamReply(
                status=200,
                body={"models": [_catalog_entry(slug) for slug in slugs]},
            ),
        )

    return script


def _catalog_request() -> RequestSpec:
    return RequestSpec(method="GET", path=_MODELS_PATH, headers=dict(_HEADERS))


def _autoreg_chat() -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=_CHAT_PATH,
        headers=dict(_HEADERS),
        body={
            "model": _UNREGISTERED,
            "messages": [{"role": "user", "content": "Say hello."}],
        },
    )


_CATALOG_CASES = [
    FixtureCase(
        id="gf.openai.models.codex_catalog",
        matrix_rows=["R1", "M1"],
        description=(
            "Synthetic. GET /openai/v1/models?client_version=X.Y.Z from a "
            "managed Codex agent bound to a subscription loads the backend's "
            "catalog for that version (codex_cli_rs originator and user agent, "
            "the subscription's bearer and account) and answers the OpenAI "
            "list with the Codex catalog entries as models; data stays the "
            "gateway's own list."
        ),
        seed=_seed(observe=["upstream_user_agent"]),
        request=_catalog_request(),
        script=_script_catalog(_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.models.codex.catalog",
        matrix_rows=["M1", "M8", "R1"],
        description=(
            "Synthetic. The catalog filter: the bound slug is kept, an "
            "unregistered Codex-family slug is offered because family "
            "autoregistration is on and no policy refuses it, and a slug "
            "outside the Codex families is dropped."
        ),
        seed=_seed(),
        request=_catalog_request(),
        script=_script_catalog(_IDENTIFIER, _UNREGISTERED, "codex-golden-review"),
    ),
    FixtureCase(
        id="gf.models.codex.binding_changed",
        matrix_rows=["M1", "R1"],
        description=(
            "Synthetic. The agent's bindings are revoked while the catalog "
            "loads (seed fault codex_binding_revoked: the fetch runs, then the "
            "bindings go). The gateway re-reads them after the fetch, finds "
            "no subscription, and answers 403 codex_catalog_binding_changed "
            "rather than a catalog for a credential the agent no longer holds."
        ),
        seed=_seed(fault="codex_binding_revoked"),
        request=_catalog_request(),
        script=_script_catalog(_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.models.codex_autoreg.new",
        matrix_rows=["M8"],
        description=(
            "Synthetic. A managed Codex agent asks for a Codex-family model "
            "the account has not registered. The gateway creates an "
            "openai-codex sibling on the same subscription (alias "
            "openai/<id>) with an autoregister binding, makes no verification "
            "call, and serves the request through the Codex backend."
        ),
        seed=_seed(observe=["ai_model", "model_binding"]),
        request=_autoreg_chat(),
        script=_script_http(_http_reply(_HELLO)),
    ),
    FixtureCase(
        id="gf.models.codex_autoreg.denied",
        matrix_rows=["M8"],
        description=(
            "Synthetic. The same request with a key bound to no agent: a "
            "subscription is never autoregistered for a plain user key, so "
            "the model is not found and nothing is created."
        ),
        seed=_seed(key={}, observe=["ai_model", "model_binding"]),
        request=_autoreg_chat(),
    ),
    FixtureCase(
        id="gf.models.codex.autoreg_disabled",
        matrix_rows=["M8"],
        description=(
            "Synthetic. MODEL_GATEWAY_CODEX_FAMILY_AUTOREGISTER_ENABLED off: the "
            "bound agent's request for an unregistered Codex-family model is "
            "not found and nothing is created."
        ),
        seed=_seed(
            settings={"model_gateway_codex_family_autoregister_enabled": False},
            observe=["ai_model", "model_binding"],
        ),
        request=_autoreg_chat(),
    ),
]

CODEX_CASES = [*_HTTP_CASES, *_WS_CASES, *_CATALOG_CASES]
