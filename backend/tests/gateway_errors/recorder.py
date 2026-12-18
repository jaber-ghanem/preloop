"""Record the upstream error corpus and the on-disk format it uses.

One JSON document per group under ``tests/fixtures/gateway_errors/``:
``{id, description, recorded_at_revision, cases: [...]}``. Each case carries
its inputs and what the real Python functions answered, so the Rust gateway
can be held to the same table without running any Python.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import cases, harness

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parent
ERROR_CORPUS_DIR = BACKEND_ROOT / "tests" / "fixtures" / "gateway_errors"


def _exceptions() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "descriptor": descriptor,
            "expect": harness.evaluate_exception(descriptor),
        }
        for name, descriptor in cases.exception_cases()
    ]


def _translation() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "descriptor": descriptor,
            "expect": harness.evaluate_exception(descriptor),
        }
        for name, descriptor in cases.translation_cases()
    ]


def _recorded() -> list[dict[str, Any]]:
    return [
        {
            "status_code": status,
            "detail": detail,
            "expect": harness.evaluate_recorded(status, detail),
        }
        for status, detail in cases.recorded_cases()
    ]


def _budget() -> list[dict[str, Any]]:
    return [
        {"detail": detail, "expect": harness.evaluate_budget_detail(detail)}
        for detail in cases.BUDGET_DETAILS
    ]


def _classes() -> list[dict[str, Any]]:
    return [
        {"error_class": value, "expect": harness.evaluate_terminal_class(value)}
        for value in cases.ERROR_CLASSES
    ]


def _delay() -> list[dict[str, Any]]:
    return [
        {"input": case, "expect": harness.evaluate_delay(**case)}
        for case in cases.DELAY_CASES
    ]


def _attempts() -> list[dict[str, Any]]:
    return [
        {"configured": value, "expect": harness.evaluate_attempts(value)}
        for value in cases.ATTEMPT_SETTINGS
    ]


GROUPS: dict[str, tuple[str, Callable[[], list[dict[str, Any]]]]] = {
    "exceptions": (
        "Classification, retryability and passthrough retry of one exception, by descriptor.",
        _exceptions,
    ),
    "translation": (
        "The gateway-translation rule: base class, module, traceback frames and the litellm connection wrapper.",
        _translation,
    ),
    "recorded": (
        "Classification of a usage row from its status and detail text alone.",
        _recorded,
    ),
    "budget_denial": (
        "Whether an error text is the gateway's own budget denial.",
        _budget,
    ),
    "terminal_classes": (
        "Whether a recorded error_class means do not retry.",
        _classes,
    ),
    "retry_delay": (
        "Backoff plus jitter raised to a capped Retry-After; min is jitter 0, max is jitter base.",
        _delay,
    ),
    "retry_attempts": (
        "The attempt budget for one upstream call, never below one.",
        _attempts,
    ),
}


def fixture_path(group: str) -> Path:
    """Where a group's document is stored."""
    return ERROR_CORPUS_DIR / f"{group}.json"


def git_revision() -> str:
    """Return the source revision to stamp onto recordings."""
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def record_group(group: str) -> dict[str, Any]:
    """Evaluate a group against the real functions."""
    description, build = GROUPS[group]
    return {
        "id": group,
        "description": description,
        "recorded_at_revision": git_revision(),
        "cases": build(),
    }


def contract_view(document: dict[str, Any]) -> dict[str, Any]:
    """The part of a document that is contract (not the recording revision)."""
    return {
        key: value for key, value in document.items() if key != "recorded_at_revision"
    }


def dump_document(document: dict[str, Any]) -> None:
    """Write a document in the stable on-disk form."""
    ERROR_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    fixture_path(document["id"]).write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
