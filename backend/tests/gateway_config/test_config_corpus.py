"""Replay the gateway config contract corpus (T2.2).

Every case in ``cases.py`` is evaluated again and compared with its stored
fixture under ``tests/fixtures/gateway_config/``. A difference means the
Python gateway now parses a variable differently, renders a different
manifest, or drains differently, and the Rust gateway's target moved with
it: re-record only after deciding that is intended.

Run with ``PRELOOP_RECORD_GATEWAY_CONFIG=1`` to (re)write fixtures. The
manifest cases need the ``helm`` binary and skip without it, like the chart
guard tests; CI's helm lane runs them. The drain case needs the database.
"""

from __future__ import annotations

import difflib
import json
import os
import shutil
from typing import Any

import pytest

from .cases import CASES, ConfigCase
from .manifests import NEEDS_HELM
from .recorder import (
    CONFIG_CORPUS_DIR,
    contract_view,
    dump_document,
    fixture_path,
    git_revision,
    load_document,
    record_case,
)

RECORD = os.environ.get("PRELOOP_RECORD_GATEWAY_CONFIG") == "1"


def _diff(expected: dict[str, Any], actual: dict[str, Any]) -> str:
    left = json.dumps(contract_view(expected), indent=2, sort_keys=True).splitlines()
    right = json.dumps(contract_view(actual), indent=2, sort_keys=True).splitlines()
    return "\n".join(
        difflib.unified_diff(left, right, "fixture", "now", lineterm="", n=2)
    )


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_config_fixture_matches_current_behavior(case: ConfigCase) -> None:
    """The stored fixture still describes what the Python gateway does."""
    if set(case.manifests) & NEEDS_HELM and shutil.which("helm") is None:
        pytest.skip("helm binary not available")
    document = record_case(case, revision=git_revision())
    path = fixture_path(case.id)
    if RECORD:
        dump_document(document)
        return
    assert path.exists(), (
        f"No fixture for {case.id}. Run with PRELOOP_RECORD_GATEWAY_CONFIG=1 "
        f"to create {path}."
    )
    stored = load_document(path)
    assert contract_view(stored) == contract_view(document), (
        f"{case.id} no longer matches its fixture. If the change is intended, "
        "re-record with PRELOOP_RECORD_GATEWAY_CONFIG=1 and review the diff.\n"
        + _diff(stored, document)
    )


def test_every_config_fixture_has_a_case() -> None:
    """A fixture whose case was deleted would stop being checked silently."""
    ids = {case.id for case in CASES}
    orphans = sorted(
        path.stem for path in CONFIG_CORPUS_DIR.glob("*.json") if path.stem not in ids
    )
    assert not orphans, f"Config fixtures without a case in cases.py: {orphans}"


def test_config_fixtures_match_their_schema() -> None:
    """Every stored document satisfies the schema the Rust reader targets."""
    import jsonschema  # type: ignore[import-untyped]

    schema = json.loads(
        (
            CONFIG_CORPUS_DIR.parent.parent / "gateway_config" / "fixture_schema.json"
        ).read_text(encoding="utf-8")
    )
    validator = jsonschema.Draft202012Validator(schema)
    failures: list[str] = []
    for path in sorted(CONFIG_CORPUS_DIR.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("id") != path.stem:
            failures.append(f"{path.name}: declares id {document.get('id')!r}")
        for error in validator.iter_errors(document):
            location = "/".join(str(part) for part in error.absolute_path)
            failures.append(f"{path.name}: {location or '<root>'}: {error.message}")
    assert not failures, "Config fixtures violate their schema:\n" + "\n".join(
        failures[:20]
    )
