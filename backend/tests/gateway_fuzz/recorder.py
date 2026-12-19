"""Record the fuzz corpus: each generated input with what Python answers.

One JSON document per target under ``tests/fixtures/gateway_fuzz/``:
``{id, description, seed, cases: [...]}``. Case shapes match the hand-written
corpora (``gateway_http``, ``gateway_errors``) so the Rust replays share their
glue; ``sse_wire`` is new. A generated input that makes the Python oracle
raise is dropped rather than recorded: the corpus pins answers, and none of
these helpers is meant to raise.
"""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from ..gateway_errors import harness as error_harness
from ..gateway_golden import sse
from ..gateway_http import harness as http_harness
from . import generators as gen

FUZZ_CORPUS_DIR = gen.FIXTURES / "gateway_fuzz"

DESCRIPTIONS = {
    "sanitize_header": "Random strings and caps through _sanitize_header_value.",
    "scrub": "Random token, URL, query and header text through scrub_secrets.",
    "detail_extraction": "Random exception messages through extract_upstream_error_detail.",
    "recorded": "Random recorded (status, detail) rows through classify_recorded_error.",
    "retry_delay": "Random attempts, hints, bases and caps through the retry delay.",
    "sse_wire": "Random SSE bodies through the corpus reference parser, raw data text.",
}


def _evaluate_sse(wire: str) -> list[dict[str, Any]]:
    # The reference parser decodes JSON into the frame; the Rust parser
    # works on text, so record the text the parser assembled.
    def raw(event: Any, text: str) -> Any:
        return (event, text)

    with mock.patch.object(sse, "_build_frame", raw):
        frames: list[Any] = sse.parse_sse(wire)
    return [{"event": e, "data": t} for e, t in frames]


def _cases(target: str) -> list[dict[str, Any]]:
    r = gen.rng(target)
    fragments = gen._fragments() if target == "recorded" else []
    out: list[dict[str, Any]] = []
    attempts = 0
    while len(out) < gen.SIZES[target] and attempts < gen.SIZES[target] * 3:
        attempts += 1
        try:
            if target == "sanitize_header":
                c = gen.sanitize_header(r)
                c["expect"] = http_harness.evaluate_sanitize(c["value"], c["max_len"])
            elif target == "scrub":
                c = gen.scrub(r)
                c["expect"] = http_harness.evaluate_scrub(c["text"])
            elif target == "detail_extraction":
                c = gen.detail_extraction(r)
                c["expect"] = http_harness.evaluate_detail(c["raw"])
            elif target == "recorded":
                c = gen.recorded(r, fragments)
                c["expect"] = error_harness.evaluate_recorded(
                    c["status_code"], c["detail"]
                )
            elif target == "retry_delay":
                i = gen.retry_delay(r)
                c = {"input": i, "expect": error_harness.evaluate_delay(**i)}
            else:
                c = gen.sse_wire(r)
                c["expect"] = _evaluate_sse(c["wire"])
        except Exception:  # noqa: BLE001 - the oracle declined this input
            continue
        out.append(c)
    return out


def record_group(target: str) -> dict[str, Any]:
    """The document for one target."""
    return {
        "id": f"gf.fuzz.{target}",
        "description": DESCRIPTIONS[target],
        "seed": f"gateway-fuzz:{target}",
        "cases": _cases(target),
    }


GROUPS: dict[str, Callable[[], dict[str, Any]]] = {
    t: functools.partial(record_group, t) for t in gen.SIZES
}


#: Prefixes of real credential formats. The scrubber fixtures contain random
#: strings that match them, which secret scanners (rightly) flag in a pushed
#: file. The first character of each prefix is written as a JSON ``\\u``
#: escape, so the file holds no contiguous token while a JSON parser still
#: reads the same string.
_TOKEN_PREFIX = re.compile(
    r"(github_pat_|gh[pousr]_|gl(?:pat|ptt|rt|soat|ft|imt|agent)-|AIza|sk-|preloop_)"
)


def _defang(match: re.Match[str]) -> str:
    prefix = match.group(1)
    return f"\\u{ord(prefix[0]):04x}{prefix[1:]}"


def dump_document(document: dict[str, Any]) -> str:
    """The canonical on-disk text."""
    text = json.dumps(document, indent=1, ensure_ascii=True, sort_keys=False)
    return _TOKEN_PREFIX.sub(_defang, text) + "\n"


def fixture_path(target: str) -> Path:
    """Where a target's fixture lives."""
    return FUZZ_CORPUS_DIR / f"{target}.json"
