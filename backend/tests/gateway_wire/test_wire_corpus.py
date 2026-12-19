"""The gateway wire corpus: raw replies to odd requests, as recorded.

Each case in ``cases.py`` runs the real server once. Run with
``PRELOOP_RECORD_GATEWAY_WIRE=1`` to (re)write the fixtures. Replies depend on
uvicorn, httptools and Starlette, so the cases record and compare only under
the versions the production image pins; elsewhere they skip.
"""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path

import pytest

from ..gateway_process.recorder import (
    matches_production,
    pinned_versions,
    runtime_versions,
)
from .cases import CASES, WireCase
from .recorder import WIRE_CORPUS_DIR, dump_document, fixture_path, run_case

RECORD = os.environ.get("PRELOOP_RECORD_GATEWAY_WIRE") == "1"


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_wire_fixture_matches_current_behavior(case: WireCase) -> None:
    if not matches_production():
        pytest.skip(
            f"running {runtime_versions()}, production pins {pinned_versions()}"
        )
    document = run_case(case)
    if RECORD:
        dump_document(document)
        return
    path = fixture_path(case.id)
    assert path.exists(), f"No fixture for {case.id}; record it."
    stored = json.loads(path.read_text(encoding="utf-8"))
    if stored != document:
        left = json.dumps(stored, indent=2, sort_keys=True).splitlines()
        right = json.dumps(document, indent=2, sort_keys=True).splitlines()
        diff = "\n".join(difflib.unified_diff(left, right, lineterm="", n=2))
        pytest.fail(f"{case.id} no longer matches its fixture:\n{diff}")


def test_case_ids_are_unique() -> None:
    ids = [case.id for case in CASES]
    assert len(ids) == len(set(ids))


def test_every_wire_fixture_has_a_case() -> None:
    ids = {case.id for case in CASES}
    orphans = sorted(
        path.stem for path in WIRE_CORPUS_DIR.glob("*.json") if path.stem not in ids
    )
    assert not orphans, orphans


def test_wire_fixtures_match_their_schema() -> None:
    """Every stored document satisfies the schema the Rust test reads."""
    import jsonschema  # type: ignore[import-untyped]

    schema = json.loads(
        (Path(__file__).with_name("fixture_schema.json")).read_text(encoding="utf-8")
    )
    validator = jsonschema.Draft202012Validator(schema)
    failures: list[str] = []
    for path in sorted(WIRE_CORPUS_DIR.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("id") != path.stem:
            failures.append(f"{path.name}: declares id {document.get('id')!r}")
        for error in validator.iter_errors(document):
            location = "/".join(str(part) for part in error.absolute_path)
            failures.append(f"{path.name}: {location or '<root>'}: {error.message}")
    assert not failures, "\n".join(failures[:20])
