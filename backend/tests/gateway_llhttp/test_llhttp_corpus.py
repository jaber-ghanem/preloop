"""Record, or check, the llhttp corpus against the installed httptools.

Run with ``PRELOOP_RECORD_GATEWAY_LLHTTP=1`` to (re)write the fixtures. The
recording depends on the exact httptools (and the llhttp it bundles), so it
runs only when the installed version is the one ``requirements/runtime.txt``
pins; the Rust crate replays the fixtures regardless.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

import pytest

from . import cases, recorder

RECORD_ENV_VAR = "PRELOOP_RECORD_GATEWAY_LLHTTP"

GROUPS: dict[str, Callable[[], list[cases.ParserCase]]] = {
    "handmade": cases.handmade_cases,
    "wire": cases.wire_cases,
    "bytes": cases.byte_cases,
    "mutants": cases.mutant_cases,
}

production = pytest.mark.skipif(
    not recorder.matches_production(),
    reason="the corpus is recorded with the httptools production pins",
)


def _documents() -> dict[str, dict[str, Any]]:
    documents = {
        group: recorder.record_cases(group, build()) for group, build in GROUPS.items()
    }
    documents["urls"] = recorder.record_urls(cases.url_inputs())
    return documents


@production
def test_llhttp_corpus_matches_httptools() -> None:
    documents = _documents()
    if os.environ.get(RECORD_ENV_VAR) == "1":
        recorder.LLHTTP_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
        for group, document in documents.items():
            recorder.dump(recorder.LLHTTP_CORPUS_DIR / f"{group}.json", document)
        return
    for group, document in documents.items():
        path = recorder.LLHTTP_CORPUS_DIR / f"{group}.json"
        assert path.exists(), f"Re-run with {RECORD_ENV_VAR}=1 to create {path}"
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored == json.loads(json.dumps(document)), (
            f"httptools no longer matches {path.name}; re-record with "
            f"{RECORD_ENV_VAR}=1 and review the diff"
        )


def test_fixtures_cover_every_group_and_case() -> None:
    expected = {*GROUPS, "urls"}
    on_disk = {path.stem for path in recorder.LLHTTP_CORPUS_DIR.glob("*.json")}
    assert on_disk == expected
    for group, build in GROUPS.items():
        stored = json.loads(
            (recorder.LLHTTP_CORPUS_DIR / f"{group}.json").read_text(encoding="utf-8")
        )
        assert [case["id"] for case in stored["cases"]] == [
            case.id for case in build()
        ], f"{group}.json is stale; re-record"
        for case in stored["cases"]:
            for index, run in enumerate(case["runs"]):
                assert ("events" in run) != ("same_as" in run)
                if "same_as" in run:
                    assert run["same_as"] < index
                assert run["feeds"], f"{case['id']} run {index} fed nothing"


def test_inputs_are_deterministic() -> None:
    assert cases.mutant_cases() == cases.mutant_cases()
    ids = [case.id for build in GROUPS.values() for case in build()]
    assert len(ids) == len(set(ids))
