"""A scriptable fake model provider for the gateway contract suite.

The gateway under test runs in its own process and calls this server as a
model provider. A test can script the next answers for a path (status,
JSON, SSE frames, delay) and read back every request the server received,
so it checks what the gateway sent upstream as well as what it returned.
Paths with no script get a default answer in the provider's shape.

Only the OpenAI wire is served for now (``/v1/models``, ``/v1/embeddings``,
``/v1/chat/completions``, ``/v1/responses``); other providers' formats are
added with their routes (plan task 8).
"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Deque, Dict, List, Optional


@dataclass
class Answer:
    """One scripted answer.

    Attributes:
        status: The HTTP status.
        json: A JSON body, for a non-streamed answer.
        sse: SSE ``data:`` payloads (dicts are JSON-encoded, strings sent
            as they are), for a streamed answer.
        headers: Extra response headers.
        delay: Seconds to wait before answering.
    """

    status: int = 200
    json: Any = None
    sse: Optional[List[Any]] = None
    headers: Dict[str, str] = field(default_factory=dict)
    delay: float = 0.0


@dataclass
class Received:
    """One request the fake received."""

    method: str
    path: str
    headers: Dict[str, str]
    json: Any


def default_answer(path: str, body: Any) -> Answer:
    """The provider's normal answer for a path, in OpenAI's shapes."""
    model = body.get("model", "fixture-model") if isinstance(body, dict) else None
    if path.endswith("/models"):
        return Answer(
            json={
                "object": "list",
                "data": [{"id": "fixture-model", "object": "model", "owned_by": "x"}],
            }
        )
    if path.endswith("/embeddings"):
        inputs = body.get("input") if isinstance(body, dict) else None
        count = len(inputs) if isinstance(inputs, list) else 1
        return Answer(
            json={
                "object": "list",
                "data": [
                    {"object": "embedding", "index": i, "embedding": [0.1, 0.2, 0.3]}
                    for i in range(count)
                ],
                "model": model,
                "usage": {"prompt_tokens": 8, "total_tokens": 8},
            }
        )
    if path.endswith("/chat/completions"):
        return Answer(
            json={
                "id": "chatcmpl-fixture",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "fixture reply"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 8,
                    "completion_tokens": 2,
                    "total_tokens": 10,
                },
            }
        )
    return Answer(status=404, json={"error": {"message": f"no fake for {path}"}})


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "_Server"

    def log_message(self, *args: Any) -> None:
        pass

    def _handle(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        path = self.path.split("?", 1)[0]
        fake = self.server.fake
        fake._record(
            Received(
                method=self.command,
                path=path,
                headers={k.lower(): v for k, v in self.headers.items()},
                json=body,
            )
        )
        answer = fake._next(path) or default_answer(path, body)
        if answer.delay:
            time.sleep(answer.delay)
        if answer.sse is not None:
            self._stream(answer)
            return
        payload = json.dumps(answer.json if answer.json is not None else {}).encode()
        self.send_response(answer.status)
        self.send_header("content-type", "application/json")
        for name, value in answer.headers.items():
            self.send_header(name, value)
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _stream(self, answer: Answer) -> None:
        self.send_response(answer.status)
        self.send_header("content-type", "text/event-stream")
        for name, value in answer.headers.items():
            self.send_header(name, value)
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        for item in answer.sse or []:
            data = item if isinstance(item, str) else json.dumps(item)
            frame = f"data: {data}\n\n".encode()
            self.wfile.write(f"{len(frame):x}\r\n".encode() + frame + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")

    do_GET = _handle  # noqa: N815 - http.server's names
    do_POST = _handle  # noqa: N815


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    fake: "FakeUpstream"


class FakeUpstream:
    """The fake provider, one per test session; ``reset()`` between tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scripts: Dict[str, Deque[Answer]] = defaultdict(deque)
        self.received: List[Received] = []
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.fake = self
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def script(self, path: str, *answers: Answer) -> None:
        """Queue answers for the next requests to ``path``."""
        with self._lock:
            self._scripts[path].extend(answers)

    def requests_to(self, path: str) -> List[Received]:
        """The requests received for ``path``, oldest first."""
        with self._lock:
            return [r for r in self.received if r.path == path]

    def reset(self) -> None:
        """Forget scripts and received requests."""
        with self._lock:
            self._scripts.clear()
            self.received.clear()

    def close(self) -> None:
        """Stop the server."""
        self._server.shutdown()
        self._server.server_close()

    def _record(self, request: Received) -> None:
        with self._lock:
            self.received.append(request)

    def _next(self, path: str) -> Optional[Answer]:
        with self._lock:
            queue = self._scripts.get(path)
            return queue.popleft() if queue else None
