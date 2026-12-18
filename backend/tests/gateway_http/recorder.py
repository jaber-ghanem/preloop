"""Record the HTTP corpus and the on-disk format it uses.

One JSON document per group under ``tests/fixtures/gateway_http/``:
``{id, description, recorded_at_revision, cases: [...]}``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import cases, harness

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parent
HTTP_CORPUS_DIR = BACKEND_ROOT / "tests" / "fixtures" / "gateway_http"


def _detail() -> list[dict[str, Any]]:
    return [
        {"raw": raw, "expect": harness.evaluate_detail(raw)}
        for raw in cases.DETAIL_MESSAGES
    ]


def _origin() -> list[dict[str, Any]]:
    out = []
    for provider, status, message in (
        (p, s, m)
        for p in cases.ORIGIN_PROVIDERS
        for s in cases.ORIGIN_STATUSES
        for m in cases.ORIGIN_MESSAGES
    ):
        out.append(
            {
                "provider_name": provider,
                "status_code": status,
                "message": message,
                "expect": harness.evaluate_origin_message(provider, status, message),
            }
        )
    out += [
        {"label_text": text, "expect": harness.evaluate_label(text)}
        for text in cases.LABEL_TEXTS
    ]
    return out


def _alert() -> list[dict[str, Any]]:
    return [
        {
            "body": body,
            "limit": limit,
            "expect": harness.evaluate_alert_summary(body, limit),
        }
        for body in cases.ALERT_BODIES
        for limit in cases.ALERT_LIMITS
    ]


def _errors() -> list[dict[str, Any]]:
    return [
        {"name": name, "descriptor": d, "expect": harness.evaluate_error(d)}
        for name, d in cases.ERROR_CASES
    ]


def _denials() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {"kind": "build", "input": c, "expect": harness.evaluate_denial(c)}
        for c in cases.DENIAL_CASES
    ]
    out += [
        {"kind": "reraise", "input": c, "expect": harness.evaluate_reraise(c)}
        for c in cases.RERAISE_CASES
    ]
    return out


def _sanitize() -> list[dict[str, Any]]:
    return [
        {"value": v, "max_len": m, "expect": harness.evaluate_sanitize(v, m)}
        for v, m in cases.SANITIZE_CASES
    ]


def _scrub() -> list[dict[str, Any]]:
    return [{"text": t, "expect": harness.evaluate_scrub(t)} for t in cases.SCRUB_TEXTS]


def _cors() -> list[dict[str, Any]]:
    return [{"input": c, "expect": harness.evaluate_cors(c)} for c in cases.CORS_CASES]


GROUPS: dict[str, tuple[str, Callable[[], list[dict[str, Any]]]]] = {
    "detail_extraction": (
        "Lifting the provider's own message out of a litellm-wrapped error text.",
        _detail,
    ),
    "origin_message": (
        "The origin-labelled client message, its inverse, and the label parser.",
        _origin,
    ),
    "alert_summary": (
        "The one-line summary of an upstream body for operator alerts.",
        _alert,
    ),
    "errors": (
        "Body, headers and origin fields of a gateway error in each provider's envelope.",
        _errors,
    ),
    "denials": (
        "Budget denials: construction, detection and re-rendering per provider.",
        _denials,
    ),
    "sanitize_header": (
        "A string made safe to emit as one header value.",
        _sanitize,
    ),
    "scrub": ("Secret redaction of free text, with the rule counts.", _scrub),
    "cors": (
        "The gateway's CORS middleware answering preflight and simple requests.",
        _cors,
    ),
}


def fixture_path(group: str) -> Path:
    """Where a group's document is stored."""
    return HTTP_CORPUS_DIR / f"{group}.json"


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
    HTTP_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    fixture_path(document["id"]).write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
