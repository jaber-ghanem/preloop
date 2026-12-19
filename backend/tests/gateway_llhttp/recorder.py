"""Drive httptools and record what it reports.

A run feeds an input to a fresh ``httptools.HttpRequestParser`` whose
protocol object has exactly the methods uvicorn's ``HttpToolsProtocol``
defines, and records each callback and each ``feed_data`` outcome:

- ``["message_begin"]``, ``["url", text]``, ``["header", name, value]``,
  ``["body", text]``;
- ``["headers_complete", version, method, should_upgrade, should_keep_alive]``;
- ``["message_complete", should_keep_alive]``;
- ``["raised", callback]`` where the run makes a callback raise.

Each ``feed_data`` outcome is kept apart, with the number of events
recorded before it returned: ``[n, "ok"]``, ``[n, "upgrade", offset]`` or
``[n, "error", class, message]``. Runs of one input whose events are equal
store them once (``same_as``); their outcomes are always stored.

Bytes are written as latin-1 text; a string over 256 characters is written
as its length and SHA-256 instead, so the large wire inputs stay small. A
wire input is stored the same way (the replay rebuilds it from the wire
fixtures and checks the digest); other inputs are stored whole.
"""

from __future__ import annotations

import hashlib
import json
import re
from importlib import metadata
from pathlib import Path
from typing import Any

import httptools

from .cases import ParserCase, Run

BACKEND_ROOT = Path(__file__).resolve().parents[2]
LLHTTP_CORPUS_DIR = BACKEND_ROOT / "tests" / "fixtures" / "gateway_llhttp"

#: Strings longer than this are recorded by length and digest.
LONG = 256


def text(data: bytes) -> Any:
    """Bytes as latin-1 text, or a digest when long."""
    if len(data) > LONG:
        return {"len": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return data.decode("latin-1")


class _RaisedError(Exception):
    """Raised by a callback the run picked."""


class _Protocol:
    """uvicorn's callback set, recording."""

    def __init__(self, events: list[Any], raise_on: tuple[str, int] | None) -> None:
        self.events = events
        self.raise_on = raise_on
        self.counts: dict[str, int] = {}
        self.parser: httptools.HttpRequestParser | None = None

    def _maybe_raise(self, callback: str) -> None:
        self.counts[callback] = self.counts.get(callback, 0) + 1
        if self.raise_on == (callback, self.counts[callback]):
            self.events.append(["raised", callback])
            raise _RaisedError(callback)

    def on_message_begin(self) -> None:
        self.events.append(["message_begin"])
        self._maybe_raise("message_begin")

    def on_url(self, url: bytes) -> None:
        self.events.append(["url", text(url)])
        self._maybe_raise("url")

    def on_header(self, name: bytes, value: bytes) -> None:
        self.events.append(["header", text(name), text(value)])
        self._maybe_raise("header")

    def on_headers_complete(self) -> None:
        assert self.parser is not None
        self.events.append(
            [
                "headers_complete",
                self.parser.get_http_version(),
                self.parser.get_method().decode("latin-1"),
                self.parser.should_upgrade(),
                self.parser.should_keep_alive(),
            ]
        )
        self._maybe_raise("headers_complete")

    def on_body(self, body: bytes) -> None:
        self.events.append(["body", text(body)])
        self._maybe_raise("body")

    def on_message_complete(self) -> None:
        assert self.parser is not None
        self.events.append(["message_complete", self.parser.should_keep_alive()])
        self._maybe_raise("message_complete")


def chunks(data: bytes, run: Run) -> list[bytes]:
    """The pieces a run feeds."""
    if run.cuts is None:
        return [data[i : i + 1] for i in range(len(data))]
    pieces, start = [], 0
    for cut in run.cuts:
        pieces.append(data[start:cut])
        start = cut
    pieces.append(data[start:])
    return pieces


def record_run(data: bytes, run: Run) -> tuple[list[Any], list[Any]]:
    """Feed ``data`` as ``run`` says; return the events and the outcomes."""
    events: list[Any] = []
    feeds: list[Any] = []
    protocol = _Protocol(events, run.raise_on)
    parser = httptools.HttpRequestParser(protocol)
    protocol.parser = parser
    if run.lenient:
        parser.set_dangerous_leniencies(lenient_data_after_close=True)
    for piece in chunks(data, run):
        try:
            parser.feed_data(piece)
        except httptools.HttpParserUpgrade as upgrade:
            feeds.append([len(events), "upgrade", upgrade.args[0]])
        except httptools.HttpParserError as error:
            feeds.append([len(events), "error", type(error).__name__, str(error)])
        else:
            feeds.append([len(events), "ok"])
    return events, feeds


def _run_json(run: Run) -> dict[str, Any]:
    out: dict[str, Any] = {"cuts": None if run.cuts is None else list(run.cuts)}
    if not run.lenient:
        out["lenient"] = False
    if run.raise_on is not None:
        out["raise_on"] = list(run.raise_on)
    return out


def record_cases(group: str, cases: list[ParserCase]) -> dict[str, Any]:
    """A fixture document for parser cases.

    A run whose events equal an earlier run's of the same input stores
    ``same_as`` (that run's index) instead of the events.
    """
    out = []
    for case in cases:
        runs: list[dict[str, Any]] = []
        seen: dict[str, int] = {}
        for run in case.runs:
            events, feeds = record_run(case.data, run)
            key = json.dumps(events)
            entry = _run_json(run)
            entry["feeds"] = feeds
            if key in seen:
                entry["same_as"] = seen[key]
            else:
                seen[key] = len(runs)
                entry["events"] = events
            runs.append(entry)
        # Wire inputs are rebuilt from the wire fixtures; the rest are kept.
        stored = text(case.data) if group == "wire" else case.data.decode("latin-1")
        out.append({"id": case.id, "input": stored, "runs": runs})
    return {"group": group, "recorded_with": runtime_versions(), "cases": out}


def record_urls(inputs: list[tuple[str, bytes]]) -> dict[str, Any]:
    """A fixture document for ``parse_url``."""
    out = []
    for name, url in inputs:
        entry: dict[str, Any] = {"id": name, "input": text(url)}
        try:
            parsed = httptools.parse_url(url)
        except httptools.HttpParserInvalidURLError as error:
            entry["error"] = str(error)
        else:
            entry["url"] = {
                field: (
                    getattr(parsed, field)
                    if field == "port"
                    else (
                        None
                        if getattr(parsed, field) is None
                        else text(getattr(parsed, field))
                    )
                )
                for field in (
                    "schema",
                    "host",
                    "port",
                    "path",
                    "query",
                    "fragment",
                    "userinfo",
                )
            }
        out.append(entry)
    return {"group": "urls", "recorded_with": runtime_versions(), "cases": out}


def runtime_versions() -> dict[str, str]:
    """The versions this recording depends on."""
    return {
        "httptools": metadata.version("httptools"),
        "uvicorn": metadata.version("uvicorn"),
    }


def pinned_httptools() -> str:
    """The httptools version the production image locks."""
    lock = (BACKEND_ROOT.parent / "requirements" / "runtime.txt").read_text(
        encoding="utf-8"
    )
    found = re.search(r"^httptools==([^\s\\]+)", lock, re.MULTILINE)
    assert found, "httptools is not pinned in requirements/runtime.txt"
    return found.group(1)


def matches_production() -> bool:
    """Whether the installed httptools is the one production runs."""
    return metadata.version("httptools") == pinned_httptools()


def dump(path: Path, document: dict[str, Any]) -> None:
    """Write a fixture, one case per line, so diffs stay readable."""
    head = {key: value for key, value in document.items() if key != "cases"}
    lines = [json.dumps(case, ensure_ascii=True) for case in document["cases"]]
    body = ",\n".join(lines)
    header = json.dumps(head, ensure_ascii=True)[:-1]
    path.write_text(f'{header}, "cases": [\n{body}\n]}}\n', encoding="utf-8")
