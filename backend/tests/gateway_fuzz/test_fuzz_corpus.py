"""Replay the fuzz corpus (T6.1) against the real Python helpers.

Each target is regenerated from its seed and compared with the stored fixture.
A difference means either the generator changed (re-record, and review) or the
Python helper now answers differently, which moves the Rust port's target too.
Record with ``PRELOOP_RECORD_GATEWAY_FUZZ=1``.
"""

from __future__ import annotations

import os

import pytest

from . import generators as gen
from .recorder import (
    FUZZ_CORPUS_DIR,
    dump_document,
    fixture_path,
    record_group,
)

RECORD = os.environ.get("PRELOOP_RECORD_GATEWAY_FUZZ") == "1"


@pytest.mark.parametrize("target", sorted(gen.SIZES))
def test_fuzz_fixture_matches_current_behavior(target: str) -> None:
    """Regenerating the target reproduces the stored fixture byte for byte."""
    text = dump_document(record_group(target))
    path = fixture_path(target)
    if RECORD:
        FUZZ_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    assert path.exists(), (
        f"No fixture for {target}. Run with PRELOOP_RECORD_GATEWAY_FUZZ=1 to create {path}."
    )
    stored = path.read_text(encoding="utf-8")
    assert stored == text, (
        f"{target} no longer matches its fixture. If the change is intended, "
        "re-record with PRELOOP_RECORD_GATEWAY_FUZZ=1 and review the diff."
    )


def test_every_fuzz_fixture_has_a_target() -> None:
    """No fixture is left behind when a target is removed."""
    on_disk = {p.stem for p in FUZZ_CORPUS_DIR.glob("*.json")}
    assert on_disk == set(gen.SIZES) or RECORD


def test_recording_is_deterministic() -> None:
    """Two recordings of one seed are identical."""
    assert dump_document(record_group("sanitize_header")) == dump_document(
        record_group("sanitize_header")
    )
