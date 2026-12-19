"""Replay the gateway HTTP corpus (T2.3).

Every group is evaluated again against the real Python helpers and compared
with its stored fixture under ``tests/fixtures/gateway_http/``. A difference
means the Python gateway now renders an error, header or CORS answer
differently, and the Rust gateway's target moved with it: re-record only after
deciding that is intended, with ``PRELOOP_RECORD_GATEWAY_HTTP=1``.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from importlib import metadata

import pytest

from . import cases, harness
from .recorder import (
    BACKEND_ROOT,
    GROUPS,
    HTTP_CORPUS_DIR,
    contract_view,
    dump_document,
    fixture_path,
    record_group,
)

RECORD = os.environ.get("PRELOOP_RECORD_GATEWAY_HTTP") == "1"

#: Groups whose answers come from a third-party package rather than Preloop's
#: own code. They record and compare only under the version the production
#: image pins, since another version answers differently (Starlette 1.11
#: added QUERY to the preflight methods and widened its Vary header).
PINNED_PACKAGES = {"cors": "starlette"}


def _pinned(package: str) -> str:
    lock = (BACKEND_ROOT.parent / "requirements" / "runtime.txt").read_text(
        encoding="utf-8"
    )
    found = re.search(rf"^{package}==(\S+)", lock, re.MULTILINE)
    assert found, f"{package} is not pinned in requirements/runtime.txt"
    return found.group(1)


def _diff(expected: dict, actual: dict) -> str:
    left = json.dumps(contract_view(expected), indent=2, sort_keys=True).splitlines()
    right = json.dumps(contract_view(actual), indent=2, sort_keys=True).splitlines()
    return "\n".join(
        difflib.unified_diff(left, right, "fixture", "now", lineterm="", n=2)
    )[:6000]


@pytest.mark.parametrize("group", sorted(GROUPS))
def test_http_fixture_matches_current_behavior(group: str) -> None:
    """The stored fixture still describes what the Python gateway does."""
    package = PINNED_PACKAGES.get(group)
    if package and metadata.version(package) != _pinned(package):
        pytest.skip(
            f"{group} depends on {package} {_pinned(package)} (production); "
            f"running {metadata.version(package)}"
        )
    document = record_group(group)
    if RECORD:
        dump_document(document)
        return
    path = fixture_path(group)
    assert path.exists(), (
        f"No fixture for {group}. Run with PRELOOP_RECORD_GATEWAY_HTTP=1 to create {path}."
    )
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert contract_view(stored) == contract_view(document), (
        f"{group} no longer matches its fixture. If the change is intended, re-record "
        "with PRELOOP_RECORD_GATEWAY_HTTP=1 and review the diff.\n"
        + _diff(stored, document)
    )


def test_every_http_fixture_has_a_group() -> None:
    """A fixture whose group was deleted would stop being checked silently."""
    orphans = sorted(
        p.stem for p in HTTP_CORPUS_DIR.glob("*.json") if p.stem not in GROUPS
    )
    assert not orphans, f"HTTP fixtures without a group in recorder.GROUPS: {orphans}"


def test_error_cases_cover_every_provider_and_status() -> None:
    """The default error type has one branch per status for each provider."""
    seen = {
        (d["provider"], d["status_code"])
        for _name, d in cases.ERROR_CASES
        if "error_type" not in d
    }
    missing = [
        (p, s) for p in cases.PROVIDERS for s in cases.STATUSES if (p, s) not in seen
    ]
    assert not missing, f"No error case for {missing}"
    for status in (400, 401, 403, 404, 429, 500, 529):
        assert status in cases.STATUSES


def test_origin_cases_cover_every_labelled_status() -> None:
    from preloop.services.model_gateway_errors import (
        ORIGIN_LABELLED_UPSTREAM_STATUSES,
    )

    assert ORIGIN_LABELLED_UPSTREAM_STATUSES <= set(cases.ORIGIN_STATUSES)


def test_denial_cases_cover_every_code() -> None:
    from preloop.services.model_gateway_denials import BUDGET_DENIAL_CODES

    reasons = {c["reason"] for c in cases.DENIAL_CASES}
    assert BUDGET_DENIAL_CODES <= reasons
    assert {c.get("code") for c in (e["error"] for e in cases.RERAISE_CASES)} >= set(
        BUDGET_DENIAL_CODES
    )


def test_denial_markers_are_exercised() -> None:
    from preloop.services.model_gateway_denials import _BUDGET_MESSAGE_MARKERS

    text = " ".join(e["error"]["message"].lower() for e in cases.RERAISE_CASES)
    missing = [m for m in _BUDGET_MESSAGE_MARKERS if m not in text]
    assert not missing, f"Budget markers with no case: {missing}"


def test_cors_settings_match_the_app() -> None:
    """The harness builds the middleware the way ``create_app`` does."""
    source = (BACKEND_ROOT / "preloop" / "api" / "app.py").read_text(encoding="utf-8")
    block = source[source.index("dev_mode = os.getenv") :]
    block = block[: block.index("service_role = ")]
    assert '"http://localhost:5173"' in block
    assert '"http://127.0.0.1:5173"' in block
    assert harness.CORS_DEFAULT_ORIGINS == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    for needle in (
        "allow_credentials=True",
        'allow_methods=["*"]',
        'allow_headers=["*"]',
        'expose_headers=["X-Preloop-Runtime-Session-Id"]',
        'cors_origins = ["*"]',
    ):
        assert needle in block, needle
    assert re.search(r"DEV_MODE", block) and re.search(r"ALLOW_ALL_ORIGINS", block)
