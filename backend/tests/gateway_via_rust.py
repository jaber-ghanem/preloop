"""Run the pre-migration gateway tests through the Rust gateway.

``pytest --gateway-via-rust`` (with ``PRELOOP_RUST_GATEWAY_BIN`` naming a
gateway built with ``--features gateway-http/test-routes``) sends every
request a gateway test makes through a ``TestClient`` to the Rust process
instead of into the app directly:

    test ── TestClient ──► Rust gateway ──► uvicorn serving the test's app
                                  └── handed-off upstream calls ──► bridge

The tests keep their requests, assertions, mocks and database fixtures.
Python still runs in this process, so every patch a test installs applies.
The one call Python no longer makes itself, the native upstream call Rust
makes after a handoff, goes to a local bridge that makes it on the test's
own passthrough client (``_openai_passthrough_http_client``), mocked or
not, and writes the answer back over HTTP.

A ``TestClient`` returns once the app call has finished; so does this
harness: closing a response waits until the server has no request in
flight. Tests listed in ``gateway_via_rust_exclusions`` run in process, each
with the reason it cannot run over HTTP.
"""

from __future__ import annotations

import fnmatch
import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from starlette import testclient as _starlette_testclient
from starlette.testclient import TestClient

from tests.gateway_via_rust_exclusions import EXCLUDED

OPTION = "--gateway-via-rust"

_BACKEND = Path(__file__).resolve().parent.parent

#: The acceptance suite: the gateway tests that existed before the
#: migration (the "Existing tests" of the route inventory for R1-R10).
ACCEPTANCE = (
    "tests/endpoints/test_*gateway*.py",
    "tests/integration/test_gateway_e2e.py",
)

#: Written for the migration itself: they play the Rust gateway (the
#: handoff contract) or run it (end to end), so they are not part of it.
POST_MIGRATION = (
    "tests/endpoints/test_gateway_native_handoff.py",
    "tests/endpoints/test_gateway_rust_e2e.py",
)

#: Headers that describe the bridge call, not the upstream request.
_BRIDGE_HEADERS = {
    "host",
    "content-length",
    "connection",
    "transfer-encoding",
    "x-preloop-test-upstream-url",
    "x-preloop-test-stream",
}


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the switch."""
    parser.addoption(
        OPTION,
        action="store_true",
        default=False,
        help="send the gateway tests' requests through the Rust gateway "
        "(PRELOOP_RUST_GATEWAY_BIN names the binary)",
    )


def _relative(item: pytest.Item) -> str:
    try:
        return Path(str(item.path)).resolve().relative_to(_BACKEND).as_posix()
    except ValueError:
        return str(item.path)


def pytest_collection_modifyitems(
    config: pytest.Config, items: List[pytest.Item]
) -> None:
    """With the switch, run only the acceptance suite."""
    if not config.getoption(OPTION):
        return
    kept = [item for item in items if in_scope(item)]
    deselected = [item for item in items if not in_scope(item)]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = kept


def in_scope(item: pytest.Item) -> bool:
    """Whether a test belongs to the acceptance suite."""
    path = _relative(item)
    return any(fnmatch.fnmatch(path, p) for p in ACCEPTANCE) and path not in (
        POST_MIGRATION
    )


def exclusion(item: pytest.Item) -> Optional[str]:
    """The reason a test runs in process, if it is excluded."""
    node = item.nodeid
    for prefix, reason in EXCLUDED.items():
        if (
            node == prefix
            or node.startswith(prefix + "[")
            or node.startswith(prefix + "::")
        ):
            return reason
    return None


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# --- the bridge ------------------------------------------------------------


def _transport_kind(exc: BaseException) -> str:
    from preloop.services.gateway_native_handoff import _TRANSPORT_ERRORS

    for kind, error_type in _TRANSPORT_ERRORS.items():
        if type(exc) is error_type:
            return kind
    for kind, error_type in _TRANSPORT_ERRORS.items():
        if isinstance(exc, error_type):
            return kind
    return "read"


class _BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def _answer(self, status: int, headers: List[tuple], body: bytes) -> None:
        self.send_response(status)
        for name, value in headers:
            if name.lower() not in {
                "content-length",
                "transfer-encoding",
                "connection",
            }:
                self.send_header(name, value)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _transport_error(self, exc: BaseException) -> None:
        self._answer(
            200,
            [("x-preloop-test-transport-error", _transport_kind(exc))],
            str(exc).encode(),
        )

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        from preloop.services import openai_gateway

        _STATS["bridged"].append(self.headers.get("x-preloop-test-upstream-url", ""))
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        url = self.headers["x-preloop-test-upstream-url"]
        stream = self.headers.get("x-preloop-test-stream") == "1"
        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() not in _BRIDGE_HEADERS
        }
        client = openai_gateway._openai_passthrough_http_client(None)
        if not stream:
            try:
                response = client.post(url, headers=headers, json=body)
            except Exception as exc:  # noqa: BLE001 - reported to Rust
                self._transport_error(exc)
                return
            try:
                self._answer(
                    int(response.status_code),
                    list(httpx.Headers(response.headers).multi_items()),
                    str(response.text).encode(),
                )
            finally:
                response.close()
            return
        try:
            request = client.build_request("POST", url, headers=headers, json=body)
            response = client.send(request, stream=True)
        except Exception as exc:  # noqa: BLE001 - reported to Rust
            self._transport_error(exc)
            return
        try:
            status = int(response.status_code)
            upstream_headers = list(httpx.Headers(response.headers).multi_items())
            if status >= 400:
                try:
                    raw = response.read()
                except Exception:  # noqa: BLE001 - Python reads it best-effort
                    raw = b""
                self._answer(status, upstream_headers, bytes(raw))
                return
            text = response.iter_text()
            try:
                first = next(chunk for chunk in text if chunk)
            except StopIteration:
                self._answer(status, upstream_headers, b"")
                return
            except Exception as exc:  # noqa: BLE001 - reported to Rust
                self._transport_error(exc)
                return
            self.send_response(status)
            for name, value in upstream_headers:
                if name.lower() not in {"content-length", "transfer-encoding"}:
                    self.send_header(name, value)
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            self._chunk(first.encode())
            try:
                for chunk in text:
                    if chunk:
                        self._chunk(chunk.encode())
            except Exception:  # noqa: BLE001 - surfaces as a cut stream
                # End the body without its last chunk, as a reset would.
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.wfile.write(b"0\r\n\r\n")
        finally:
            response.close()


class _Bridge:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _BridgeHandler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# --- one gateway per TestClient --------------------------------------------


class _InFlight:
    """Counts app calls, so a response can wait for the app to finish."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.count = 0
        self.lock = threading.Condition()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with self.lock:
            self.count += 1
        try:
            await self.app(scope, receive, send)
        finally:
            with self.lock:
                self.count -= 1
                self.lock.notify_all()

    def wait_idle(self, timeout: float = 30.0) -> None:
        with self.lock:
            self.lock.wait_for(lambda: self.count == 0, timeout=timeout)


class _Gateway:
    """uvicorn serving one app, with the Rust gateway in front."""

    def __init__(self, app: Any, binary: str, bridge: _Bridge, workdir: Path) -> None:
        from preloop.config import settings

        self.in_flight = _InFlight(app)
        python_port = _free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.in_flight,
                host="127.0.0.1",
                port=python_port,
                lifespan="off",
                log_level="warning",
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        port = _free_port()
        env = {
            **os.environ,
            "PRELOOP_SERVICE_ROLE": "gateway",
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "SECRET_KEY": settings.security.secret_key,
            "PRELOOP_GATEWAY_BACKEND_URL": f"http://127.0.0.1:{python_port}",
            "PRELOOP_GATEWAY_TEST_UPSTREAM": bridge.url,
            "PRELOOP_DISABLE_TELEMETRY": "true",
            "LOG_LEVEL": "WARNING",
        }
        # Its own directory, so no .env is read.
        self.process = subprocess.Popen(  # noqa: S603 - the binary under test
            [binary], env=env, cwd=workdir
        )
        self.port = port
        self.requests = 0
        deadline = time.monotonic() + 15
        while not self.server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        while True:
            assert self.process.poll() is None, "the Rust gateway exited"
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                assert time.monotonic() < deadline, "the Rust gateway did not start"
                time.sleep(0.02)

    def close(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.server.should_exit = True
        self.thread.join(timeout=10)


#: The HTTP library TestClient is built on (``httpx2`` where installed).
_client_http: Any = _starlette_testclient.httpx


class _WaitOnClose(_client_http.SyncByteStream):  # type: ignore[misc]
    def __init__(self, inner: Any, in_flight: _InFlight) -> None:
        self.inner = inner
        self.in_flight = in_flight

    def __iter__(self) -> Iterator[bytes]:
        yield from self.inner

    def close(self) -> None:
        try:
            self.inner.close()
        finally:
            self.in_flight.wait_idle()


class _ViaRust(_client_http.BaseTransport):  # type: ignore[misc]
    """Send a TestClient's requests to its Rust gateway."""

    def __init__(self, gateway: _Gateway) -> None:
        self.gateway = gateway
        self.inner = _client_http.HTTPTransport()

    def handle_request(self, request: Any) -> Any:
        # The Host header still names the TestClient's host.
        request.url = request.url.copy_with(
            scheme="http", host="127.0.0.1", port=self.gateway.port
        )
        self.gateway.requests += 1
        # TestClient builds bodies the ASGI transport reads; the HTTP
        # transport needs a sync stream.
        request.stream = _client_http.ByteStream(request.read())
        response = self.inner.handle_request(request)
        response.stream = _WaitOnClose(response.stream, self.gateway.in_flight)
        return response

    def close(self) -> None:
        self.inner.close()


class _Run:
    """The gateways one test started."""

    def __init__(self, binary: str, bridge: _Bridge, workdir: Path) -> None:
        self.binary = binary
        self.bridge = bridge
        self.workdir = workdir
        self.gateways: List[_Gateway] = []

    def wrap(self, original: Callable[..., None]) -> Callable[..., None]:
        run = self

        def init(client: TestClient, app: Any, *args: Any, **kwargs: Any) -> None:
            original(client, app, *args, **kwargs)
            gateway = _Gateway(app, run.binary, run.bridge, run.workdir)
            run.gateways.append(gateway)
            client._transport = _ViaRust(gateway)

        return init

    @property
    def requests(self) -> int:
        return sum(g.requests for g in self.gateways)

    def close(self) -> None:
        for gateway in self.gateways:
            gateway.close()


_STATS: Dict[str, List[str]] = {
    "via_rust": [],
    "no_requests": [],
    "excluded": [],
    "bridged": [],
}
_BRIDGE: List[_Bridge] = []


@pytest.fixture(autouse=True)
def _gateway_via_rust(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Route this test's TestClients through the Rust gateway, when asked."""
    item = request.node
    if not request.config.getoption(OPTION) or not in_scope(item):
        yield
        return
    if exclusion(item) is not None:
        _STATS["excluded"].append(item.nodeid)
        yield
        return
    binary = os.environ.get("PRELOOP_RUST_GATEWAY_BIN", "")
    if not (binary and Path(binary).is_file()):
        raise pytest.UsageError(
            f"{OPTION} needs PRELOOP_RUST_GATEWAY_BIN naming a gateway built "
            "with --features gateway-http/test-routes"
        )
    if not _BRIDGE:
        _BRIDGE.append(_Bridge())
    run = _Run(binary, _BRIDGE[0], tmp_path_factory.mktemp("rust-gateway"))
    with patch.object(TestClient, "__init__", run.wrap(TestClient.__init__)):
        try:
            yield
        finally:
            (_STATS["via_rust"] if run.requests else _STATS["no_requests"]).append(
                item.nodeid
            )
            run.close()


def pytest_terminal_summary(
    terminalreporter: Any, exitstatus: int, config: pytest.Config
) -> None:
    """Say how much of the suite actually went through Rust."""
    if not config.getoption(OPTION):
        return
    write = terminalreporter.write_line
    terminalreporter.section("gateway via Rust")
    write(f"tests that sent requests through Rust: {len(_STATS['via_rust'])}")
    write(
        "tests in scope that made no TestClient request (they call services "
        f"or the ASGI app directly): {len(_STATS['no_requests'])}"
    )
    write(
        "handed-off upstream calls Rust made (answered by the bridge): "
        f"{len(_STATS['bridged'])}"
    )
    write(f"tests excluded (run in process): {len(_STATS['excluded'])}")
    for node in _STATS["excluded"]:
        write(f"  {node}")
