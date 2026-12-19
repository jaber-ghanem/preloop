"""Run one process case against the real gateway and describe what happened.

The recording keeps what an operator can see and drops what changes from run
to run: timestamps, process ids, ports and object addresses are masked, and
traceback frames are reduced to their header and final line.

Log records are kept when they come from uvicorn's loggers or are warnings
and worse from any logger. The application's own INFO records (plugin
loading, background workers skipped for the gateway role, the price catalog)
describe Python subsystems one by one and are not part of this contract,
and neither is LiteLLM's own output (its provider-list banner on stdout and
its cost-map registration warnings), which appears when the first model
request imports it.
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
from http.client import HTTPConnection
from importlib import metadata
from pathlib import Path
from typing import Any

from .cases import ProcessCase

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROCESS_CORPUS_DIR = BACKEND_ROOT / "tests" / "fixtures" / "gateway_process"

#: The environment every case starts from. The database address only has to
#: parse: the gateway role opens no connection before its first request.
BASE_ENV = {
    "PRELOOP_SERVICE_ROLE": "gateway",
    "PRELOOP_DISABLE_TELEMETRY": "true",
    "DATABASE_URL": "postgresql+psycopg://golden:golden@127.0.0.1:9/golden",
    "SECRET_KEY": "config-corpus-signing-key-0123456789abcdef",
    "PORT": "<port>",
}

_READY_SECONDS = 90.0
_AFTER_SIGNAL_SECONDS = 3.0
_EXIT_SECONDS = 30.0
_KEPT_LEVELS = {"WARNING", "ERROR", "CRITICAL"}
_HELD_PATH = "/openai/v1/chat/completions"
_HELD_BODY = b'{"model": "m", "messages": []}'


def runtime_versions() -> dict[str, str]:
    """The interpreter and server versions this recording depends on."""
    return {
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "uvicorn": metadata.version("uvicorn"),
    }


def pinned_versions() -> dict[str, str]:
    """What the production image runs: its Python and the locked uvicorn."""
    dockerfile = (BACKEND_ROOT.parent / "Dockerfile").read_text(encoding="utf-8")
    python = re.search(r"FROM python:(\d+\.\d+)", dockerfile)
    lock = (BACKEND_ROOT.parent / "requirements" / "runtime.txt").read_text(
        encoding="utf-8"
    )
    uvicorn = re.search(r"^uvicorn==(\S+)", lock, re.MULTILINE)
    assert python and uvicorn, "cannot find the pinned Python or uvicorn"
    return {"python": python.group(1), "uvicorn": uvicorn.group(1)}


def matches_production() -> bool:
    """Whether this interpreter can record or check the corpus."""
    running, pinned = runtime_versions(), pinned_versions()
    return running["uvicorn"] == pinned["uvicorn"] and running["python"].startswith(
        pinned["python"] + "."
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _accepts(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        try:
            sock.connect((host, port))
        except OSError:
            return False
        return True


def _status(host: str, port: int, method: str, path: str) -> int | None:
    try:
        connection = HTTPConnection(host, port, timeout=10)
        connection.request(method, path)
        status = connection.getresponse().status
        connection.close()
        return status
    except OSError:
        return None


def _wait_ready(process: subprocess.Popen[bytes], port: int) -> str | None:
    """The loopback address that answers ``/api/v1/ping``, once one does."""
    deadline = time.monotonic() + _READY_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        for host in ("127.0.0.1", "::1"):
            if _status(host, port, "GET", "/api/v1/ping") == 200:
                return host
        time.sleep(0.2)
    return None


def _exited_within(process: subprocess.Popen[bytes], seconds: float) -> bool:
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def _collapse(text: str) -> str:
    """A traceback inside a log field: its header and its final line."""
    if "Traceback (most recent call last):" not in text:
        return text
    lines = [line for line in text.splitlines() if line.strip()]
    head = text.split("Traceback (most recent call last):", 1)[0]
    return f"{head}Traceback (most recent call last):\n...\n{lines[-1]}"


def _mask(text: str, port: int, pid: int, workdir: str) -> str:
    text = _collapse(text)
    text = text.replace(str(Path(workdir).resolve()), "<cwd>").replace(workdir, "<cwd>")
    # loguru's own stderr format: "2026-01-01 00:00:00.000 | LEVEL | where:line - "
    text = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ \|", "<time> |", text)
    text = re.sub(r"(\| [\w.]+:\w+):\d+ - ", r"\1:<line> - ", text)
    text = text.replace(str(BACKEND_ROOT.parent), "<repo>")
    text = text.replace(sys.prefix, "<python>")
    text = re.sub(rf"\b{pid}\b", "<pid>", text)
    # --debug serves from a worker process with its own pid.
    text = re.sub(r"(process \[(?:\x1b\[36m)?)\d+", r"\1<pid>", text)
    text = re.sub(rf"(?<![\d.]){port}\b", "<port>", text)
    text = re.sub(
        r"(\d+\.\d+\.\d+\.\d+|\[[0-9a-f:]+\]|[0-9a-f]*:[0-9a-f:]+):\d+ - \"",
        r'\1:<client-port> - "',
        text,
    )
    text = re.sub(
        r"<object object at 0x[0-9a-f]+>", "<object object at <address>>", text
    )
    return text


#: The models package logs through loguru, which writes its own text format.
_LOGURU = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ \| ")


def _litellm(line: str) -> bool:
    return "LiteLLM" in line or "Provider List: https://docs.litellm.ai" in line


def _lines(raw: bytes, port: int, pid: int, workdir: str, scope: str) -> list[Any]:
    """Log records and text lines from one stream, masked and filtered."""
    kept: list[Any] = []
    in_traceback = False
    lines = raw.decode("utf-8", "replace").splitlines()
    # LiteLLM prints its banner between blank lines; drop those with it.
    noise = {i for i, line in enumerate(lines) if _litellm(line)}
    noise |= {
        j
        for i in list(noise)
        for j in (i - 1, i + 1)
        if 0 <= j < len(lines) and not lines[j].strip()
    }
    for index, line in enumerate(lines):
        if index in noise:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            in_traceback = False
            name = str(record.get("name", ""))
            if name.startswith("uvicorn") or (
                scope == "contract" and record.get("levelname") in _KEPT_LEVELS
            ):
                masked = {
                    key: (
                        _mask(value, port, pid, workdir)
                        if isinstance(value, str)
                        else value
                    )
                    for key, value in record.items()
                }
                masked["asctime"] = "<time>"
                kept.append({"record": masked})
            continue
        if scope != "contract" and _LOGURU.match(line):
            continue
        if line.startswith("Traceback (most recent call last):"):
            in_traceback = True
            kept.append({"text": line})
            continue
        if in_traceback and (line.startswith(" ") or line.startswith("\t") or not line):
            continue
        in_traceback = False
        kept.append({"text": _mask(line, port, pid, workdir)})
    return kept


def _exit(returncode: int | None) -> dict[str, Any]:
    if returncode is None:
        return {"still_running": True}
    if returncode < 0:
        return {"signal": signal.Signals(-returncode).name}
    return {"code": returncode}


def _with_port(value: str, port: int) -> str:
    return value.replace("<port>", str(port))


def run_case(case: ProcessCase) -> dict[str, Any]:
    """Run ``case`` and return its fixture document."""
    port = _free_port()
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        (str(BACKEND_ROOT), str(Path(__file__).with_name("site")))
    )
    env.update(BASE_ENV)
    for key, value in case.env.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    env = {key: _with_port(value, port) for key, value in env.items()}
    argv = [_with_port(arg, port) for arg in case.argv]
    events: list[dict[str, Any]] = []
    held: socket.socket | None = None
    occupied: socket.socket | None = None
    if case.occupy:
        occupied = socket.socket()
        occupied.bind(("127.0.0.1", port))
        occupied.listen()
    with tempfile.TemporaryDirectory() as workdir:
        out_path = Path(workdir) / "stdout.log"
        err_path = Path(workdir) / "stderr.log"
        run = Path(workdir) / "cwd"
        run.mkdir()
        with out_path.open("wb") as out, err_path.open("wb") as err:
            process = subprocess.Popen(
                [sys.executable, "-m", "tests.gateway_process.serve_child", *argv],
                cwd=run,
                env=env,
                stdout=out,
                stderr=err,
            )
        host: str | None = None
        try:
            host = _wait_ready(process, port) if case.actions else None
            if not case.actions:
                _exited_within(process, _EXIT_SECONDS)
            for action in case.actions:
                event: dict[str, Any] = {"action": list(action)}
                kind = action[0]
                if kind == "request":
                    event["status"] = _status(host or "127.0.0.1", port, *action[1:])
                elif kind == "binds":
                    event["accepts"] = {
                        address: _accepts(address, port)
                        for address in ("127.0.0.1", "::1")
                    }
                elif kind == "hold":
                    held = socket.create_connection((host or "127.0.0.1", port))
                    held.sendall(
                        f"POST {_HELD_PATH} HTTP/1.1\r\nHost: gateway\r\n"
                        "Content-Type: application/json\r\n"
                        f"Content-Length: {len(_HELD_BODY)}\r\n\r\n".encode()
                        + _HELD_BODY[:5]
                    )
                    time.sleep(0.5)
                elif kind == "release":
                    assert held is not None, "release without hold"
                    held.settimeout(10)
                    try:
                        held.sendall(_HELD_BODY[5:])
                        head = held.recv(64).decode("latin-1")
                        event["status"] = int(head.split()[1]) if head else None
                    except OSError:
                        event["status"] = None
                elif kind == "signal":
                    process.send_signal(signal.Signals[action[1]])
                    event["exited"] = _exited_within(process, _AFTER_SIGNAL_SECONDS)
                    if not event["exited"]:
                        event["accepts"] = _accepts(host or "127.0.0.1", port)
                else:
                    raise ValueError(f"unknown action {kind!r}")
                events.append(event)
            if not _exited_within(process, _EXIT_SECONDS):
                process.kill()
                process.wait()
                exit_status: dict[str, Any] = {"killed_after_timeout": True}
            else:
                exit_status = _exit(process.returncode)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if held is not None:
                held.close()
            if occupied is not None:
                occupied.close()
        stdout = out_path.read_bytes()
        stderr = err_path.read_bytes()
    return {
        "id": case.id,
        "kind": "process",
        "description": case.description,
        "recorded_with": runtime_versions(),
        "argv": list(case.argv),
        "env": dict(case.env),
        "ready": host is not None,
        "events": events,
        "exit": exit_status,
        "logs": case.logs,
        "stdout": _lines(stdout, port, process.pid, str(run), case.logs),
        "stderr": _lines(stderr, port, process.pid, str(run), case.logs),
    }


def fixture_path(case_id: str) -> Path:
    return PROCESS_CORPUS_DIR / f"{case_id}.json"


def dump_document(document: dict[str, Any]) -> Path:
    PROCESS_CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    path = fixture_path(document["id"])
    path.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return path
