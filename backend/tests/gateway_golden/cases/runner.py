"""T0.3b slice 12: runner-bound local models (T3.10).

A runner-bound model (``endpoint_type: runner``) is a local inference server
reachable only through a runner process. The gateway never dials its
endpoint: it sends the call as NATS request/reply frames on
``preloop.runner_models.<account>.<runner>``, and the API pod holding the
runner's socket relays them. Every case here is served through the fake in
``gateway_golden.runner``, which stands in for that hop and records each
frame; ``upstream_exchange.runner`` is what the gateway put on the subject.

The model's ``api_endpoint`` is the loopback upstream's, so a request the
gateway sent there itself would be captured as an HTTP request. None is.
"""

from __future__ import annotations

import json
from typing import Any

from ..recorder import TOKEN_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec
from ..runner import RunnerScript
from ._shared import ANTHROPIC_HEADERS, MESSAGES_PATH, OPENAI_HEADERS, RESPONSES_PATH

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/local"
#: Gemini paths carry the model in the URL, so this alias has no slash.
_GEMINI_ALIAS = "golden-local"
_JSON = {"content-type": "application/json"}
_IDENTIFIER = "golden-local-model"

_COMPLETION = {
    "id": "chatcmpl-golden-runner",
    "object": "chat.completion",
    "created": 1710000000,
    "model": _IDENTIFIER,
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello there."},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
}


def _chunk(delta: dict[str, Any], **extra: Any) -> str:
    payload = {
        "id": "chatcmpl-golden-runner",
        "object": "chat.completion.chunk",
        "created": 1710000000,
        "model": _IDENTIFIER,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        **extra,
    }
    return f"data: {json.dumps(payload)}"


_STREAM_FRAMES = [
    {"status": 200, "data": _chunk({"role": "assistant", "content": ""})},
    {"status": 200, "data": _chunk({"content": "Hello"})},
    {"status": 200, "data": _chunk({"content": " there."})},
    {
        "status": 200,
        "data": "data: "
        + json.dumps(
            {
                "id": "chatcmpl-golden-runner",
                "object": "chat.completion.chunk",
                "created": 1710000000,
                "model": _IDENTIFIER,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        ),
    },
    {
        "status": 200,
        "data": "data: "
        + json.dumps(
            {
                "id": "chatcmpl-golden-runner",
                "object": "chat.completion.chunk",
                "created": 1710000000,
                "model": _IDENTIFIER,
                "choices": [],
                "usage": _COMPLETION["usage"],
            }
        ),
    },
    {"status": 200, "data": "data: [DONE]", "done": True},
]


def _seed(**overrides: Any) -> SeedSpec:
    base: dict[str, Any] = {
        "alias": _ALIAS,
        "model_identifier": _IDENTIFIER,
        "runner": {"state": "online"},
        "observe": ["runner_timings"],
    }
    base.update(overrides)
    return SeedSpec(**base)


def _reply_once(reply: dict[str, Any]) -> Any:
    def script(runner: RunnerScript) -> None:
        runner.reply(reply)

    return script


def _stream_in_two_batches(runner: RunnerScript) -> None:
    runner.reply({"frames": _STREAM_FRAMES[:2]}, {"frames": _STREAM_FRAMES[2:]})


def _chat_body(model: str = _ALIAS, **extra: Any) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "Say hello."}],
        **extra,
    }


def _chat(body: dict[str, Any], *, stream: bool = False) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=_CHAT_PATH,
        headers=dict(OPENAI_HEADERS),
        body=body,
        stream=stream,
    )


_NONSTREAM_REPLY = {"status": 200, "data": json.dumps(_COMPLETION), "done": True}

RUNNER_CASES = [
    FixtureCase(
        id="gf.provider.runner.chat",
        matrix_rows=["P12"],
        description=(
            "Synthetic. A streaming chat completion on a runner-bound model: "
            "the gateway sends a start frame on the account's runner subject "
            "carrying the OpenAI chat body (stream_options.include_usage "
            "forced on), the local endpoint and the idle, silent and total "
            "deadlines, then pulls the rest with a batched next frame; the relay "
            "answers each with a batch of SSE lines. The client gets the "
            "chunks and [DONE], and the gateway publishes a cancel on close. "
            "No HTTP request is made, the usage row costs nothing (a local "
            "model has no price), and its runner_timings names each hop "
            "measured."
        ),
        seed=_seed(),
        request=_chat(_chat_body(stream=True), stream=True),
        runner_script=_stream_in_two_batches,
    ),
    FixtureCase(
        id="gf.provider.runner.responses_translate",
        matrix_rows=["P12"],
        description=(
            "Synthetic. A non-streaming /responses request on a runner-bound "
            "model is never sent as Responses: the runner gets a chat "
            "completion body built from the input, and the client gets a "
            "Responses object with the usage mapped to input and output "
            "tokens."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=RESPONSES_PATH,
            headers=dict(OPENAI_HEADERS),
            body={"model": _ALIAS, "input": "Say hello.", "instructions": "Be brief."},
        ),
        runner_script=_reply_once(_NONSTREAM_REPLY),
    ),
    FixtureCase(
        id="gf.provider.runner.offline",
        matrix_rows=["P12"],
        description=(
            "Synthetic. The model's runner was deleted, which clears its "
            "runner_id: the request is refused 503 runner_offline before any "
            "frame is sent."
        ),
        seed=_seed(runner={"state": "deleted"}),
        request=_chat(_chat_body()),
    ),
    FixtureCase(
        id="gf.provider.runner.refused_protocol",
        matrix_rows=["P12"],
        description=(
            "Synthetic. Runner models speak OpenAI chat completions only: an "
            "Anthropic messages request for one is refused 400 in the "
            "Anthropic envelope, and no frame is sent."
        ),
        seed=_seed(),
        request=RequestSpec(
            method="POST",
            path=MESSAGES_PATH,
            headers=dict(ANTHROPIC_HEADERS),
            body={
                "model": _ALIAS,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Say hello."}],
            },
        ),
    ),
    FixtureCase(
        id="gf.provider.runner.gemini_translate",
        matrix_rows=["P12"],
        description=(
            "Synthetic. A Gemini generateContent request for a runner-bound "
            "model is served, not refused: the Gemini contents are translated "
            "to the same chat body any runner call carries, and the runner's "
            "chat completion comes back as Gemini candidates with "
            "usageMetadata. Only Anthropic messages and embeddings are "
            "refused."
        ),
        seed=_seed(alias=_GEMINI_ALIAS),
        request=RequestSpec(
            method="POST",
            path=f"/gemini/v1beta/models/{_GEMINI_ALIAS}:generateContent",
            headers={"x-goog-api-key": TOKEN_PLACEHOLDER, **_JSON},
            body={"contents": [{"role": "user", "parts": [{"text": "Say hello."}]}]},
        ),
        runner_script=_reply_once(_NONSTREAM_REPLY),
    ),
    FixtureCase(
        id="gf.models.runtime.runner",
        matrix_rows=["M9", "P12"],
        description=(
            "Synthetic. A runner-bound model with no alias resolves through "
            "the derived openai/<identifier> alias, like any gateway model, "
            "and the call goes to its runner, not to its endpoint."
        ),
        seed=_seed(alias=""),
        request=_chat(_chat_body(model=f"openai/{_IDENTIFIER}")),
        runner_script=_reply_once(_NONSTREAM_REPLY),
    ),
]
