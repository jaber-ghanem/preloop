"""Replay the upstream error corpus (T2.5).

Every group is evaluated again against the real Python functions and compared
with its stored fixture under ``tests/fixtures/gateway_errors/``. A difference
means the Python gateway now classifies or retries a failure differently, and
the Rust gateway's target moved with it: re-record only after deciding that is
intended, with ``PRELOOP_RECORD_GATEWAY_ERRORS=1``.
"""

from __future__ import annotations

import difflib
import json
import os

import pytest

from .recorder import (
    ERROR_CORPUS_DIR,
    GROUPS,
    contract_view,
    dump_document,
    fixture_path,
    record_group,
)

RECORD = os.environ.get("PRELOOP_RECORD_GATEWAY_ERRORS") == "1"


def _diff(expected: dict, actual: dict) -> str:
    left = json.dumps(contract_view(expected), indent=2, sort_keys=True).splitlines()
    right = json.dumps(contract_view(actual), indent=2, sort_keys=True).splitlines()
    return "\n".join(
        difflib.unified_diff(left, right, "fixture", "now", lineterm="", n=2)
    )[:6000]


@pytest.mark.parametrize("group", sorted(GROUPS))
def test_error_fixture_matches_current_behavior(group: str) -> None:
    """The stored fixture still describes what the Python gateway does."""
    document = record_group(group)
    if RECORD:
        dump_document(document)
        return
    path = fixture_path(group)
    assert path.exists(), (
        f"No fixture for {group}. Run with PRELOOP_RECORD_GATEWAY_ERRORS=1 to create {path}."
    )
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert contract_view(stored) == contract_view(document), (
        f"{group} no longer matches its fixture. If the change is intended, re-record "
        "with PRELOOP_RECORD_GATEWAY_ERRORS=1 and review the diff.\n"
        + _diff(stored, document)
    )


def test_every_error_fixture_has_a_group() -> None:
    """A fixture whose group was deleted would stop being checked silently."""
    orphans = sorted(
        p.stem for p in ERROR_CORPUS_DIR.glob("*.json") if p.stem not in GROUPS
    )
    assert not orphans, f"Error fixtures without a group in recorder.GROUPS: {orphans}"


def test_every_marker_is_exercised() -> None:
    """A marker no case mentions could be dropped from a port unnoticed."""
    from preloop.services import upstream_errors as ue

    corpus = " ".join(
        p.read_text(encoding="utf-8").lower() for p in ERROR_CORPUS_DIR.glob("*.json")
    )
    tuples = [
        ue._QUOTA_MARKERS,
        ue._OVERLOAD_MARKERS,
        ue._NETWORK_MARKERS,
        ue._PROTOCOL_MISMATCH_MARKERS,
        ue.PROVIDER_POLICY_REFUSAL_MARKERS,
        ue._BILLING_MARKERS,
        ue._RETRYABLE_MARKERS,
        ue._NON_RETRYABLE_MARKERS,
        ue.PRELOOP_BUDGET_DENIAL_MARKERS,
        ue._GATEWAY_TRANSLATION_MARKERS,
        ue.HOSTED_TARIFF_UNCONFIGURED_MARKERS,
        ue._DISCONNECT_DETAIL_MARKERS,
    ]
    missing = [
        m
        for group in tuples
        for m in group
        if json.dumps(m)[1:-1].lower() not in corpus
    ]
    assert not missing, f"Markers with no corpus case: {missing}"
