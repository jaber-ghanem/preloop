"""A stand-in for the NATS hop between the gateway and a runner-bound model.

A runner-bound model is served by a runner process that holds a WebSocket to
some API pod. The gateway never sees that socket: it sends each call as NATS
request/reply frames on ``preloop.runner_models.<account>.<runner>``, and the
pod holding the socket relays them (``runner_model_proxy.RunnerModelStream``).

The fake replaces the ``nats`` module the proxy imported, and nothing else,
so every frame the gateway builds and every reply it parses is real. It
answers from a script and records what was sent, in order. The relay pod and
the runner's own socket are not exercised; that is the fidelity limit.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any


class RunnerScript:
    """Replies to the gateway's ``request`` calls, in order.

    The last reply repeats once the queue is drained. A reply is either one
    frame (``{"status", "data", "done"}``) or a batch (``{"frames": [...]}``),
    exactly as the relay answers.
    """

    def __init__(self) -> None:
        """Initialize an empty script."""
        self._replies: list[dict[str, Any]] = []
        self._last: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def reply(self, *replies: dict[str, Any]) -> RunnerScript:
        """Queue replies and return self for chaining."""
        with self._lock:
            self._replies.extend(replies)
        return self

    def next_reply(self) -> dict[str, Any]:
        """Pop the next reply, repeating the last one."""
        with self._lock:
            if self._replies:
                self._last = self._replies.pop(0)
            if self._last is None:
                return {"status": 502, "error": "runner_proxy_error", "done": True}
            copy: dict[str, Any] = json.loads(json.dumps(self._last))
            return copy


@dataclass
class RunnerFrame:
    """One frame the gateway put on the runner subject."""

    subject: str
    op: str
    frame: Any


@dataclass
class GoldenRunner:
    """The fake ``nats`` module and what it captured."""

    script: RunnerScript = field(default_factory=RunnerScript)
    frames: list[RunnerFrame] = field(default_factory=list)
    connections: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def reset(self) -> None:
        """Forget captures and the script."""
        with self._lock:
            self.frames = []
            self.connections = 0
        self.script = RunnerScript()

    def module(self) -> Any:
        """Return an object shaped like the ``nats`` module's ``connect``."""
        runner = self

        class _Connection:
            async def request(
                self, subject: str, payload: bytes, timeout: float = 0
            ) -> Any:
                runner._capture(subject, "request", payload)
                reply = runner.script.next_reply()
                return SimpleNamespace(data=json.dumps(reply).encode())

            async def publish(self, subject: str, payload: bytes) -> None:
                runner._capture(subject, "publish", payload)

            async def flush(self, timeout: float = 0) -> None:
                return None

            async def close(self) -> None:
                return None

        async def connect(*_args: Any, **_kwargs: Any) -> Any:
            with runner._lock:
                runner.connections += 1
            return _Connection()

        return SimpleNamespace(connect=connect)

    def _capture(self, subject: str, op: str, payload: bytes) -> None:
        try:
            frame: Any = json.loads(payload)
        except (TypeError, ValueError):
            frame = payload.decode("utf-8", "replace")
        if isinstance(frame, dict) and isinstance(frame.get("timeouts"), dict):
            # The first frame's total deadline is what is left of it when
            # the frame is built: a fraction of a second under the setting,
            # different every run.
            timeouts = dict(frame["timeouts"])
            if isinstance(timeouts.get("total_seconds"), (int, float)):
                timeouts["total_seconds"] = "<remaining-seconds>"
            frame = {**frame, "timeouts": timeouts}
        with self._lock:
            self.frames.append(RunnerFrame(subject=subject, op=op, frame=frame))
