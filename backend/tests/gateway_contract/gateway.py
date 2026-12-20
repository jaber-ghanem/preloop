"""Start the gateway under test for the contract suite.

``--contract-gateway`` picks it:

* ``python`` (the default): the Python gateway, ``python -m preloop.server``
  with ``PRELOOP_SERVICE_ROLE=gateway``, against the test database.
* ``rust-front``: the Rust gateway (``PRELOOP_RUST_GATEWAY_BIN``) in front of
  that Python gateway, as deployed by Helm and Compose.
* any ``http://`` URL: a gateway that is already running, against the same
  database as the tests.

Each started process logs to a file in the session's temporary directory;
a failed start prints its tail.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import httpx

BACKEND = Path(__file__).resolve().parents[2]

#: The settings both gateways read, on top of the test process environment.
#: ``TESTING`` keeps the Python gateway from connecting to NATS and starting
#: plugin background work, as in the rest of the test suite.
GATEWAY_ENV = {
    "PRELOOP_SERVICE_ROLE": "gateway",
    "PRELOOP_DISABLE_TELEMETRY": "true",
    "TESTING": "true",
    "LOG_LEVEL": "WARNING",
    "MODEL_ENDPOINT_ALLOWED_CIDRS": "127.0.0.0/8",
}


#: The route groups the Rust gateway serves itself in ``rust-front`` runs:
#: ``PRELOOP_CONTRACT_NATIVE_ROUTES`` when set (empty for none), else every
#: group ported so far.
NATIVE_ROUTES = os.environ.get("PRELOOP_CONTRACT_NATIVE_ROUTES", "models")

#: The header the Rust test build sets on each answer: ``rust`` when it
#: served the request itself, ``python`` when it forwarded it.
SERVED_BY = "x-preloop-test-served-by"

#: The ``served_by`` fixture: ``check(response, "rust" | "python", group=...)``.
ServedBy = Callable[..., None]


def free_port() -> int:
    """A free local port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Process:
    def __init__(
        self, name: str, command: List[str], env: Dict[str, str], logdir: Path
    ) -> None:
        self.name = name
        self.log_path = logdir / f"{name}.log"
        self._log = self.log_path.open("wb")
        self.process = subprocess.Popen(  # noqa: S603 - the gateway under test
            command,
            env=env,
            cwd=BACKEND,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def tail(self, lines: int = 40) -> str:
        text = self.log_path.read_text(errors="replace").splitlines()
        return "\n".join(text[-lines:])

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self._log.close()


def _wait_ready(url: str, process: Optional[_Process], timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if process is not None and process.process.poll() is not None:
            raise RuntimeError(f"{process.name} exited during start:\n{process.tail()}")
        try:
            if httpx.get(url + "/api/v1/ping", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            tail = process.tail() if process is not None else ""
            raise RuntimeError(f"gateway at {url} did not start:\n{tail}")
        time.sleep(0.2)


class GatewayUnderTest:
    """The gateway the suite sends requests to.

    Attributes:
        kind: ``python``, ``rust-front`` or ``url``.
        url: Its base URL.
    """

    def __init__(self, choice: str, secret_key: str, logdir: Path) -> None:
        self.processes: List[_Process] = []
        #: The route groups Rust answers itself (``rust-front`` only).
        self.native_routes: frozenset[str] = frozenset()
        if choice.startswith(("http://", "https://")):
            self.kind = "url"
            self.url = choice.rstrip("/")
            _wait_ready(self.url, None)
            return
        if choice not in {"python", "rust-front"}:
            raise ValueError(f"--contract-gateway: unknown gateway {choice!r}")
        self.kind = choice
        if choice == "rust-front":
            self.native_routes = frozenset(
                g.strip() for g in NATIVE_ROUTES.split(",") if g.strip()
            )
        env = {**os.environ, **GATEWAY_ENV, "SECRET_KEY": secret_key}
        python_port = free_port()
        python = _Process(
            "python-gateway",
            [sys.executable, "-m", "preloop.server"],
            {**env, "HOST": "127.0.0.1", "PORT": str(python_port)},
            logdir,
        )
        self.processes.append(python)
        python_url = f"http://127.0.0.1:{python_port}"
        try:
            _wait_ready(python_url, python)
            if choice == "python":
                self.url = python_url
                return
            binary = os.environ.get("PRELOOP_RUST_GATEWAY_BIN")
            if not binary:
                raise RuntimeError(
                    "--contract-gateway=rust-front needs PRELOOP_RUST_GATEWAY_BIN"
                )
            rust_port = free_port()
            rust = _Process(
                "rust-gateway",
                [binary],
                {
                    **env,
                    "HOST": "127.0.0.1",
                    "PORT": str(rust_port),
                    "PRELOOP_GATEWAY_BACKEND_URL": python_url,
                    "PRELOOP_GATEWAY_NATIVE_ROUTES": NATIVE_ROUTES,
                },
                logdir,
            )
            self.processes.append(rust)
            self.url = f"http://127.0.0.1:{rust_port}"
            _wait_ready(self.url, rust)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        """Stop the processes this object started, last started first."""
        for process in reversed(self.processes):
            process.stop()
        self.processes.clear()
