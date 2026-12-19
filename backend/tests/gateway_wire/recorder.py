"""Run one wire case against the real gateway and keep the raw replies.

A fresh server per case keeps each case's log records to itself. The server
starts the way the process corpus starts it (``serve_child`` with the NATS
stub), with that corpus's base environment.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ..gateway_process.recorder import (
    BACKEND_ROOT,
    BASE_ENV,
    _free_port,
    _lines,
    _wait_ready,
    runtime_versions,
)
from .cases import Repeat, WireCase

WIRE_CORPUS_DIR = BACKEND_ROOT / "tests" / "fixtures" / "gateway_wire"
_EXIT_SECONDS = 30.0


def encode_parts(parts: tuple[object, ...]) -> bytes:
    """The bytes a ``send`` step writes."""
    out = bytearray()
    for part in parts:
        if isinstance(part, Repeat):
            out += part.text.encode("latin-1") * part.times
        else:
            assert isinstance(part, str)
            out += part.encode("latin-1")
    return bytes(out)


def _json_parts(parts: tuple[object, ...]) -> list[Any]:
    return [
        {"repeat": part.text, "times": part.times} if isinstance(part, Repeat) else part
        for part in parts
    ]


def mask_reply(raw: bytes, port: int) -> str:
    """Reply bytes as latin-1 text with the values that change masked."""
    text = raw.decode("latin-1")
    # uvicorn writes ``date``; the websockets handshake refusal writes ``Date``.
    text = re.sub(r"(?m)^(date|Date): [^\r\n]*", r"\1: <date>", text)
    text = re.sub(
        r"(?m)^preloop-server-version: [^\r\n]*",
        "preloop-server-version: <version>",
        text,
    )
    text = re.sub(
        r'"timestamp":"\d{4}-\d\d-\d\dT[\d:.]+\+00:00"', '"timestamp":"<time>"', text
    )
    return re.sub(rf"(?<![\d.]){port}\b", "<port>", text)


def _read(sock: socket.socket, seconds: float) -> tuple[bytes, bool, float]:
    """Bytes until the peer closes or ``seconds`` pass."""
    deadline = time.monotonic() + seconds
    started = time.monotonic()
    out = bytearray()
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return bytes(out), False, seconds
        sock.settimeout(left)
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            return bytes(out), False, seconds
        except ConnectionResetError:
            return bytes(out), True, time.monotonic() - started
        if not chunk:
            return bytes(out), True, time.monotonic() - started
        out += chunk


def _connect(port: int) -> socket.socket:
    return socket.create_connection(("127.0.0.1", port), timeout=10)


def run_steps(steps: tuple[tuple[object, ...], ...], port: int) -> list[dict[str, Any]]:
    """Run the steps against a server on ``port``."""
    events: list[dict[str, Any]] = []
    sock = _connect(port)
    try:
        for step in steps:
            kind = step[0]
            if kind == "send":
                parts = step[1:]
                try:
                    sock.sendall(encode_parts(parts))
                except OSError:
                    pass
                events.append({"send": _json_parts(parts)})
            elif kind == "read":
                seconds = float(step[1])  # type: ignore[arg-type]
                raw, closed, after = _read(sock, seconds)
                event: dict[str, Any] = {
                    "read": seconds,
                    "reply": mask_reply(raw, port),
                    "closed": closed,
                }
                if closed:
                    event["closed_after"] = int(after)
                events.append(event)
            elif kind == "connect":
                sock.close()
                sock = _connect(port)
                events.append({"connect": True})
            else:
                raise ValueError(f"unknown step {kind!r}")
    finally:
        sock.close()
    return events


def _kept(record: dict[str, Any]) -> bool:
    """uvicorn's access records and its warnings."""
    name = record.get("name")
    return name == "uvicorn.access" or (
        name == "uvicorn.error" and record.get("levelname") != "INFO"
    )


def run_case(case: WireCase) -> dict[str, Any]:
    """Run ``case`` against a fresh server and return its fixture document."""
    port = _free_port()
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        (
            str(BACKEND_ROOT),
            str(BACKEND_ROOT / "tests" / "gateway_process" / "site"),
        )
    )
    env.update(BASE_ENV)
    env.update(case.env)
    env = {key: value.replace("<port>", str(port)) for key, value in env.items()}
    with tempfile.TemporaryDirectory() as workdir:
        err_path = Path(workdir) / "stderr.log"
        run = Path(workdir) / "cwd"
        run.mkdir()
        with err_path.open("wb") as err:
            process = subprocess.Popen(
                [sys.executable, "-m", "tests.gateway_process.serve_child"],
                cwd=run,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err,
            )
        try:
            host = _wait_ready(process, port)
            assert host == "127.0.0.1", f"{case.id}: the server did not start"
            events = run_steps(case.steps, port)
            # Let the last access record reach the log before stopping.
            time.sleep(0.3)
            process.send_signal(signal.SIGTERM)
            process.wait(timeout=_EXIT_SECONDS)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        stderr = err_path.read_bytes()
    records = [
        line["record"]
        for line in _lines(stderr, port, process.pid, str(run), "uvicorn")
        if "record" in line and _kept(line["record"])
    ]
    return {
        "id": case.id,
        "kind": "wire",
        "description": case.description,
        "recorded_with": runtime_versions(),
        "env": dict(case.env),
        "events": events,
        "logs": records,
    }


def fixture_path(case_id: str) -> Path:
    return WIRE_CORPUS_DIR / f"{case_id}.json"


def dump_document(document: dict[str, Any]) -> Path:
    WIRE_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    path = fixture_path(document["id"])
    path.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return path
