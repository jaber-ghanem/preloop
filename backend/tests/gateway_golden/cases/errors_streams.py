"""The eighth recorded slice: errors, the HTTP surface and the stream lifecycle.

Matrix rows P13 (retry and prefetch), P14 (error classification and
alerting), R14 (the app-wide error envelopes, pool timeout and CORS) and B12
(end of stream, client abort and abandonment). These are the first contracts
the Rust gateway implements (T2.3-T2.5), so they are pinned before anything
built on them.

Two kinds of failure cannot come from the loopback upstream: an exhausted
database pool and a local translation crash. The seed's ``fault`` injects
them and the fixture says so. Client disconnects are driven by
``disconnect_after_frames``: the recorder reads that many SSE frames and
hangs up.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..recorder import FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import ANTHROPIC_HEADERS, chat_chunk, chat_finish, messages_body
from .anthropic import _OPENAI_ALIAS, _WEATHER_TOOL, _tool_stream_body
from .anthropic import _post as _anthropic_post
from .anthropic import _script as _anthropic_script
from .gemini import _TRANSCODE as _GEMINI_TRANSCODE
from .gemini import _generate
from .openai import _CHAT_BODY, _JSON_HEADERS, _script_chat_stream
from .responses import _TRANSCODE as _RESPONSES_TRANSCODE
from .responses import _body as _responses_body
from .responses import _chat_text_stream
from .responses import _request as _responses_request
from .responses import _script as _responses_script
from .responses import _sse as _responses_sse

_CHAT_PATH = "/openai/v1/chat/completions"

#: The alert projection: what the gateway handed its admin-alert writer.
_ALERTS = SeedSpec(observe=["gateway_alerts"])


def _chat(*, stream: bool = False, disconnect: int | None = None) -> RequestSpec:
    body: dict[str, Any] = dict(_CHAT_BODY)
    if stream:
        body["stream"] = True
    return RequestSpec(
        method="POST",
        path=_CHAT_PATH,
        headers=dict(_JSON_HEADERS),
        body=body,
        stream=stream,
        disconnect_after_frames=disconnect,
    )


def _error(
    status: int,
    message: str,
    error_type: str,
    *,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Every attempt gets the same error (the script repeats its last reply)."""
    error: dict[str, Any] = {"message": message, "type": error_type}
    if code is not None:
        error["code"] = code

    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/chat/completions",
            UpstreamReply(
                status=status, body={"error": error}, headers=dict(headers or {})
            ),
        )

    return script


def _chat_stream_body() -> str:
    return (
        chat_chunk({"role": "assistant", "content": ""})
        + chat_chunk({"content": "Hello there."})
        + chat_finish("stop")
    )


def _prefetch_retry(upstream: UpstreamScript) -> None:
    upstream.push(
        "/chat/completions",
        # 200 and then the connection drops before the first record.
        UpstreamReply(sse="", truncate=True),
        UpstreamReply(sse=_chat_stream_body()),
    )


#: A provider quota error the client must not retry, with a provider retry
#: hint the gateway has to override.
_QUOTA = _error(
    429,
    "You exceeded your current quota, please check your plan and billing details.",
    "insufficient_quota",
    code="insufficient_quota",
    headers={"retry-after": "3600", "x-should-retry": "true"},
)


ERRORS_STREAMS_CASES: list[FixtureCase] = [
    # -- P13 / P14: classification, alerting, retry -------------------------
    FixtureCase(
        id="gf.errors.upstream.5xx",
        matrix_rows=["P14", "P13", "S1"],
        description=(
            "Synthetic. The upstream answers 500 on every attempt. The fixture "
            "pins the client status and envelope, how many attempts the "
            "gateway made, the failure row, and the one admin alert the final "
            "failure enqueues."
        ),
        seed=_ALERTS,
        request=_chat(),
        script=_error(500, "The server had an error.", "server_error"),
    ),
    FixtureCase(
        id="gf.errors.alert",
        matrix_rows=["P14"],
        description=(
            "Synthetic. Two identical upstream 5xx failures on the same model, "
            "one after the other. The first enqueues an admin alert and opens "
            "the quiet window; the second, inside the window, enqueues "
            "nothing. Exactly one alert is captured."
        ),
        seed=_ALERTS,
        prelude=[_chat()],
        request=_chat(),
        script=_error(500, "The server had an error.", "server_error"),
    ),
    FixtureCase(
        id="gf.errors.policy_refusal",
        matrix_rows=["P14", "R14"],
        description=(
            "Synthetic. The upstream refuses on content policy (a 400 whose "
            "message carries a provider refusal marker) and says "
            "`x-should-retry: true`. The gateway classifies it "
            "`upstream_policy_refusal`, marks it terminal and answers "
            "`x-should-retry: false`: a refusal never succeeds on retry."
        ),
        seed=_ALERTS,
        request=_chat(),
        script=_error(
            400,
            "Your request was rejected as a result of our safety system.",
            "invalid_request_error",
            code="content_policy_violation",
            headers={"x-should-retry": "true"},
        ),
    ),
    FixtureCase(
        id="gf.errors.translation",
        matrix_rows=["P14"],
        description=(
            "Synthetic, injected fault. LiteLLM's parameter mapping raises a "
            "local `TypeError` before any network I/O, the class of bug "
            "`is_gateway_translation_error` exists for. The gateway answers "
            "500 `gateway_translation_error`, terminal, makes no upstream "
            "request, retries nothing and alerts no admin about the provider."
        ),
        seed=SeedSpec(fault="translation_error", observe=["gateway_alerts"]),
        request=_chat(),
        script=lambda _upstream: None,
    ),
    FixtureCase(
        id="gf.retry.exhausted",
        matrix_rows=["P13", "P14", "S11"],
        description=(
            "Synthetic. A 502 on every attempt. The gateway spends its retry "
            "budget, then answers with the final failure; the usage row "
            "counts the retries and one admin alert is enqueued."
        ),
        seed=_ALERTS,
        request=_chat(),
        script=_error(502, "Bad gateway", "server_error"),
    ),
    FixtureCase(
        id="gf.retry.first_chunk_prefetch",
        matrix_rows=["P13", "B12"],
        description=(
            "Synthetic. A streamed chat whose first attempt answers 200 and "
            "drops the connection before the first record. The gateway "
            "prefetches the first chunk before it answers the client, so the "
            "failure is retried unseen: the client gets one clean 200 stream "
            "and the row counts one retry."
        ),
        seed=SeedSpec(observe=["usage_details"]),
        request=_chat(stream=True),
        script=_prefetch_retry,
    ),
    # -- R14: the app-wide HTTP surface ----------------------------------------
    FixtureCase(
        id="gf.http.errors.openai",
        matrix_rows=["R14", "P14"],
        description=(
            "Synthetic. An upstream quota error (429 `insufficient_quota`, "
            "`retry-after`, `x-should-retry: true`) on chat completions. Pins "
            "the error header contract in the OpenAI envelope: `Retry-After`, "
            "`X-Preloop-Error-Class`, `X-Preloop-Retry-Terminal` and the "
            "provider's retry hint replaced by `x-should-retry: false`."
        ),
        seed=SeedSpec(),
        request=_chat(),
        script=_QUOTA,
    ),
    FixtureCase(
        id="gf.http.errors.anthropic",
        matrix_rows=["R14", "P14", "R5"],
        description=(
            "Synthetic. The same upstream quota error on the Anthropic "
            "messages route (an OpenAI model behind the transcode). The "
            "header contract is the same; the body is Anthropic's envelope."
        ),
        seed=SeedSpec(),
        request=_anthropic_post(messages_body(_OPENAI_ALIAS), ANTHROPIC_HEADERS),
        script=_QUOTA,
    ),
    FixtureCase(
        id="gf.http.errors.gemini",
        matrix_rows=["R14", "P14", "R10"],
        description=(
            "Synthetic. The same upstream quota error on Gemini "
            "generateContent. The header contract is the same; the body is "
            "the Google error envelope."
        ),
        seed=_GEMINI_TRANSCODE,
        request=_generate(),
        script=_QUOTA,
    ),
    FixtureCase(
        id="gf.http.pool_timeout",
        matrix_rows=["R14"],
        description=(
            "Synthetic, injected fault. The database pool is exhausted when "
            "the gateway authenticates the request. The app answers 503 with "
            "`Retry-After: 1` so clients and load balancers back off, and "
            "makes no upstream request."
        ),
        seed=SeedSpec(fault="db_pool_timeout"),
        request=_chat(),
        script=lambda _upstream: None,
    ),
    FixtureCase(
        id="gf.http.cors",
        matrix_rows=["R14"],
        description=(
            "Synthetic. A browser preflight for chat completions from the "
            "local console origin, which the default CORS list allows "
            "(`DEV_MODE` and `ALLOW_ALL_ORIGINS` unset). The origin is echoed "
            "with credentials allowed, every method and the requested headers "
            "are allowed, and the answer may be cached for 600 seconds. "
            "(`expose-headers` rides on actual responses, not preflights.)"
        ),
        seed=SeedSpec(),
        request=RequestSpec(
            method="OPTIONS",
            path=_CHAT_PATH,
            headers={
                "origin": "http://localhost:5173",
                "access-control-request-method": "POST",
                "access-control-request-headers": "authorization,content-type",
            },
        ),
        script=lambda _upstream: None,
    ),
    # -- B12: the stream lifecycle --------------------------------------------
    FixtureCase(
        id="gf.stream.eos.chat",
        matrix_rows=["B12", "S1"],
        description=(
            "Synthetic. The client reads a chat stream through `[DONE]` and "
            "hangs up before the response closes. The terminal frame was "
            "delivered, so the row is a 200 with full usage, not a 499."
        ),
        seed=SeedSpec(),
        request=_chat(stream=True, disconnect=4),
        script=_script_chat_stream(include_usage=False),
    ),
    FixtureCase(
        id="gf.stream.eos.responses",
        matrix_rows=["B12", "B4", "S1"],
        description=(
            "Synthetic. The client reads a transcoded Responses stream through "
            "`response.completed` and hangs up before `[DONE]`. The row is a "
            "200 with full usage."
        ),
        seed=_RESPONSES_TRANSCODE,
        request=replace(
            _responses_request(_responses_body(), stream=True),
            disconnect_after_frames=9,
        ),
        script=_responses_script(
            ("/chat/completions", _responses_sse(_chat_text_stream()))
        ),
    ),
    FixtureCase(
        id="gf.stream.eos.anthropic",
        matrix_rows=["B12", "B8", "S1"],
        description=(
            "Synthetic. The client reads a transcoded Anthropic stream through "
            "`message_stop` and hangs up before the response closes. The row "
            "is a 200 with full usage."
        ),
        seed=SeedSpec(),
        request=replace(
            _anthropic_post(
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
            disconnect_after_frames=7,
        ),
        script=_anthropic_script(
            ("/chat/completions", UpstreamReply(sse=_tool_stream_body()))
        ),
    ),
    FixtureCase(
        id="gf.stream.abort.partial",
        matrix_rows=["B12", "S1"],
        description=(
            "Synthetic. The client reads the first chat frame and hangs up. "
            "The row is a 499 `client_cancelled` with whatever usage the "
            "gateway had seen."
        ),
        seed=SeedSpec(),
        request=_chat(stream=True, disconnect=1),
        script=_script_chat_stream(include_usage=False),
    ),
    FixtureCase(
        id="gf.stream.abandoned",
        matrix_rows=["B12", "S1"],
        description=(
            "Synthetic. The client hangs up as soon as the response headers "
            "arrive, before reading any frame. The gateway prefetched the "
            "first chunk before answering and has already sent it, so the "
            "row is a 499 `client_cancelled`, not `stream_abandoned`. "
            "`stream_abandoned` needs a body that is never iterated (a "
            "disconnect before the headers), which an HTTP client cannot "
            "cause here; the unit tests cover it."
        ),
        seed=SeedSpec(),
        request=_chat(stream=True, disconnect=0),
        script=_script_chat_stream(include_usage=False),
    ),
    FixtureCase(
        id="gf.stream.policy_buffer",
        matrix_rows=["B12", "G4"],
        description=(
            "Synthetic, injected fault. A streamed chat whose request-side "
            "content-policy rules load, but whose fresh response-side gate "
            "times out as the stream opens. The headers are already sent, so "
            "the client gets HTTP 200 with the protocol's error event and no "
            "model output, and the row is a 503 `content_policy_unavailable`."
        ),
        seed=SeedSpec(fault="response_policy_timeout"),
        request=_chat(stream=True),
        script=_script_chat_stream(include_usage=False),
    ),
]
