"""Record config contract fixtures, and the on-disk format they use.

One JSON document per id under ``tests/fixtures/gateway_config/``. A
document carries its inputs and the outcomes the Python gateway produced for
them, so the Rust gateway can be held to the same table without running any
Python: for each reader, the environment of every case and the value (or
the error class, and any warnings) that came out.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .cases import ConfigCase, Reader

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parent
CONFIG_CORPUS_DIR = BACKEND_ROOT / "tests" / "fixtures" / "gateway_config"

#: Error classes that mean the catalog names a reader wrongly, not that the
#: gateway rejects a value. Recording stops instead of writing them down.
_CATALOG_ERRORS = frozenset(
    {"AttributeError", "ImportError", "ModuleNotFoundError", "NameError", "KeyError"}
)

#: Fields that are provenance rather than contract; replay ignores them.
PROVENANCE_FIELDS = ("recorded_at_revision",)


def _child_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    return env


def run_probe(request: dict[str, Any]) -> Any:
    """Send one request to ``probe_child`` in a clean interpreter."""
    with tempfile.TemporaryDirectory() as workdir:
        completed = subprocess.run(
            [sys.executable, "-m", "tests.gateway_config.probe_child"],
            cwd=workdir,
            env=_child_env(),
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise AssertionError(
            f"probe_child failed for op={request.get('op')!r}\n"
            f"stderr:\n{completed.stderr[-4000:]}"
        ) from exc


def _reader_request(reader: Reader) -> dict[str, Any]:
    return {
        "reader": reader.reader,
        "args": list(reader.args),
        "env": dict(reader.common),
        "redact": reader.redact,
        "cases": [{}, *(dict(case) for case in reader.cases)],
    }


def _record_readers(case: ConfigCase) -> list[dict[str, Any]]:
    readers = list(case.readers)
    answer = run_probe(
        {"op": "settings", "entries": [_reader_request(reader) for reader in readers]}
    )
    documents: list[dict[str, Any]] = []
    for reader, outcome in zip(readers, answer, strict=True):
        declared = [{}, *(dict(env) for env in reader.cases)]
        for result, env in zip(outcome["cases"], declared, strict=True):
            if result.get("error") in _CATALOG_ERRORS:
                raise AssertionError(
                    f"{case.id}: reader {reader.reader} raised {result['error']} "
                    f"for env {result['env']}; fix the catalog entry."
                )
            if _order_matters(env):
                result["env_order"] = list(env)
        document: dict[str, Any] = {
            "env": list(reader.env),
            "reader": reader.reader,
        }
        if reader.args:
            document["args"] = list(reader.args)
        if reader.common:
            document["common_env"] = dict(reader.common)
        if reader.redact:
            document["redacted"] = True
        if reader.note:
            document["note"] = reader.note
        document["cases"] = outcome["cases"]
        documents.append(document)
    return documents


def _order_matters(env: dict[str, Any]) -> bool:
    """Whether two names in ``env`` differ only in case.

    Pydantic reads the environment case-insensitively and keeps the last of
    such names, so their order is part of the case; the probe answers with
    sorted keys, which would lose it.
    """
    folded = [name.lower() for name in env]
    return len(set(folded)) != len(folded)


def _record_role(role: str) -> dict[str, Any]:
    if role == "gateway":
        answer = run_probe({"op": "role", "role": "gateway"})
        return {"role": "gateway", **answer}
    gateway = run_probe({"op": "role", "role": "gateway"})
    api = run_probe({"op": "role", "role": "api"})
    everything = run_probe({"op": "role", "role": "all"})

    def keyed(routes: list[dict[str, str]]) -> set[tuple[str, str]]:
        return {(route["methods"], route["path"]) for route in routes}

    gateway_routes = keyed(gateway["routes"])
    api_routes = keyed(api["routes"])
    all_routes = keyed(everything["routes"])

    def listed(routes: set[tuple[str, str]]) -> list[dict[str, str]]:
        return [
            {"methods": methods, "path": path}
            for methods, path in sorted(routes, key=lambda item: (item[1], item[0]))
        ]

    return {
        "gateway_only": listed(gateway_routes - api_routes),
        "shared_with_api": listed(gateway_routes & api_routes),
        "gateway_routes_missing_from_all": listed(gateway_routes - all_routes),
        "predicates": {
            "gateway": gateway["predicates"],
            "api": api["predicates"],
            "all": everything["predicates"],
        },
        "middleware": {
            "gateway": gateway["middleware"],
            "api": api["middleware"],
        },
    }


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


_I64_MAX = 2**63 - 1


def encode_numbers(value: Any) -> Any:
    """Tag the numbers plain JSON cannot carry, so any parser reads them.

    ``NaN`` and the infinities are not JSON, and integers beyond 64 bits lose
    digits in most parsers. Both become one-key objects: ``{"$float": "inf"}``
    (``"-inf"``, ``"nan"``) and ``{"$int": "<decimal digits>"}``.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return {
            "$float": "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
        }
    if isinstance(value, int) and abs(value) > _I64_MAX:
        return {"$int": str(value)}
    if isinstance(value, dict):
        return {key: encode_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [encode_numbers(item) for item in value]
    return value


def record_case(case: ConfigCase, *, revision: str) -> dict[str, Any]:
    """Produce the fixture document for ``case``."""
    from . import drain, manifests

    document: dict[str, Any] = {
        "id": case.id,
        "kind": "config",
        "matrix_rows": list(case.matrix_rows),
        "description": case.description,
        "recorded_at_revision": revision,
    }
    if case.readers:
        document["readers"] = _record_readers(case)
    if case.static:
        document["static"] = [
            {
                "env": list(entry.env),
                "source": entry.source,
                "semantics": entry.semantics,
            }
            for entry in case.static
        ]
    if case.role:
        document["role"] = _record_role(case.role)
    if case.manifests:
        document["manifests"] = {
            name: manifests.extract(name) for name in case.manifests
        }
    if case.drain:
        document["drain"] = drain.observe(case.drain)
    encoded: dict[str, Any] = encode_numbers(document)
    return encoded


def fixture_path(fixture_id: str) -> Path:
    return CONFIG_CORPUS_DIR / f"{fixture_id}.json"


def dump_document(document: dict[str, Any]) -> Path:
    """Write ``document`` with a stable layout and a trailing newline."""
    CONFIG_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    path = fixture_path(document["id"])
    path.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return path


def load_document(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def contract_view(document: dict[str, Any]) -> dict[str, Any]:
    """``document`` without its provenance fields, for comparison."""
    return {
        key: value for key, value in document.items() if key not in PROVENANCE_FIELDS
    }
