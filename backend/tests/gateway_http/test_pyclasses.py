"""The Rust gateway's copy of Python's ``\\s``, ``\\w`` and ``\\d`` is current."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import pytest

from . import pyclasses

REPO_ROOT = Path(__file__).resolve().parents[3]
TABLE = REPO_ROOT / "rust" / "crates" / "gateway-core" / "src" / "pyclasses.rs"
DOCKERFILE = REPO_ROOT / "Dockerfile"


def _committed_version() -> str:
    found = re.search(r'UNICODE_VERSION: &str = "([^"]+)"', TABLE.read_text())
    assert found, "pyclasses.rs lost its UNICODE_VERSION"
    return found.group(1)


def test_the_table_matches_this_interpreter() -> None:
    if unicodedata.unidata_version != _committed_version():
        pytest.skip(
            f"table is Unicode {_committed_version()}, "
            f"this Python has {unicodedata.unidata_version}"
        )
    assert TABLE.read_text() == pyclasses.render(), (
        "regenerate with: python -m tests.gateway_http.pyclasses "
        "> ../rust/crates/gateway-core/src/pyclasses.rs"
    )


def test_the_table_is_for_the_python_the_image_runs() -> None:
    """The gateway image pins a Python; its Unicode data is what the table needs."""
    image = re.search(r"^FROM python:(\d+\.\d+)", DOCKERFILE.read_text(), re.M)
    assert image, "Dockerfile no longer starts from a python image"
    expected = {"3.11": "14.0.0", "3.12": "15.0.0", "3.13": "15.1.0"}
    assert _committed_version() == expected[image.group(1)], (
        f"the image runs Python {image.group(1)}: regenerate pyclasses.rs "
        "with that interpreter and update this map"
    )
