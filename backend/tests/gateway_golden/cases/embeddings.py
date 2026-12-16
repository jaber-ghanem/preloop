"""The fifth recorded slice, part two: the rest of embeddings (T3.7).

``POST /openai/v1/embeddings`` (matrix R4, B10) has no stream variant. It
checks ``stream`` first, then resolves the model, then rejects empty input;
none of those failures writes a usage row. Everything else in ``input`` is
forwarded untouched, as are ``dimensions``, ``encoding_format`` and ``user``.
The vectors reach the client in full, but the payload usage recording,
events and indexing receive keeps only each vector's width.
"""

from __future__ import annotations

from typing import Any

from ..recorder import BEARER_PLACEHOLDER, FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript

_PATH = "/openai/v1/embeddings"
_ALIAS = "golden/openai-embed"
_MODEL = "text-embedding-3-small"
_HEADERS = {"authorization": BEARER_PLACEHOLDER, "content-type": "application/json"}
_SEED = SeedSpec(alias=_ALIAS, model_identifier=_MODEL)


def _request(**body: Any) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=_PATH,
        headers=dict(_HEADERS),
        body={"model": _ALIAS, **body},
    )


def _reply(
    embeddings: list[Any], usage: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "object": "list",
        "model": _MODEL,
        "data": [
            {"object": "embedding", "index": index, "embedding": vector}
            for index, vector in enumerate(embeddings)
        ],
        "usage": usage or {"prompt_tokens": 4, "total_tokens": 4},
    }


def _script(body: dict[str, Any]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push("/embeddings", UpstreamReply(status=200, body=body))

    return script


EMBEDDING_CASES: list[FixtureCase] = [
    FixtureCase(
        id="gf.openai.embeddings.json",
        matrix_rows=["R4", "B10"],
        description=(
            "Synthetic. Two inputs with `dimensions`, `encoding_format` and "
            "`user`: all three reach the upstream, both vectors come back in "
            "full, and the response carries `X-Preloop-Usage-Id`."
        ),
        seed=_SEED,
        request=_request(
            input=["hello", "world"],
            dimensions=3,
            encoding_format="float",
            user="golden-user",
        ),
        script=_script(_reply([[0.5, -0.5, 0.25], [0.125, 0.0, -0.125]])),
    ),
    FixtureCase(
        id="gf.openai.embeddings.usage",
        matrix_rows=["R4", "B10", "S1"],
        description=(
            "Synthetic. The upstream reports only `prompt_tokens`. The client "
            "gets `completion_tokens: 0` and `total_tokens: 0`, while the "
            "usage row completes the total to 7: the two disagree."
        ),
        seed=_SEED,
        request=_request(input=["alpha", "beta", "gamma"]),
        script=_script(
            _reply([[0.5, -0.5], [0.25, -0.25], [0.0, 1.0]], {"prompt_tokens": 7})
        ),
    ),
    FixtureCase(
        id="gf.openai.embeddings.errors",
        matrix_rows=["R4", "B10"],
        description=(
            "Synthetic. `stream: true` on an unknown model: the stream check "
            "runs before model resolution, so the client gets the 400 "
            "`stream=true` error rather than a 404. No upstream call, no "
            "usage row."
        ),
        seed=_SEED,
        request=RequestSpec(
            method="POST",
            path=_PATH,
            headers=dict(_HEADERS),
            body={"model": "golden/missing-embed", "input": "hello", "stream": True},
        ),
    ),
    FixtureCase(
        id="gf.openai.embeddings.multimodal_input",
        matrix_rows=["B10"],
        description=(
            "Synthetic. Non-text input (token-id arrays) is not inspected: it "
            "reaches the upstream exactly as sent. Only an empty string, an "
            "empty list or a missing input is rejected."
        ),
        seed=_SEED,
        request=_request(input=[[15339, 1917], [9906]]),
        script=_script(_reply([[0.5, -0.5], [0.25, -0.25]])),
    ),
    FixtureCase(
        id="gf.openai.embeddings.recording",
        matrix_rows=["B10", "S1"],
        description=(
            "Synthetic. `encoding_format: base64`: the client gets the base64 "
            "strings, while the payload handed to usage recording, events and "
            "indexing holds one entry per vector with no vector at all, and "
            "`dimensions: null` because a base64 string has no float width."
        ),
        seed=SeedSpec(
            alias=_ALIAS, model_identifier=_MODEL, observe=["recorded_payload"]
        ),
        request=_request(input="hello", encoding_format="base64"),
        script=_script(_reply(["AAAAPwAAAL8AAIA+"])),
    ),
]
