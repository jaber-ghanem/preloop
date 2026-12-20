"""The Rust gateway in front of the Python gateway, end to end.

Runs the Rust binary named by ``PRELOOP_RUST_GATEWAY_BIN`` in front of this
test's app (served by uvicorn on a local port) and a local fake upstream,
then sends the same native Responses request two ways:

- to the Python gateway directly, as clients reach it today;
- to the Rust gateway, which forwards it, gets the handoff, calls the
  upstream itself and reports to ``/internal/gateway/record``.

The client must get the same answer and the same usage row must be written.
Skipped when the binary is not given (build it with
``cargo build --bin preloop-gateway`` in ``rust/``).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple
from unittest.mock import MagicMock, patch

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from preloop.api.endpoints.openai_gateway import get_model_gateway_auth_context
from preloop.config import settings
from preloop.models.crud import crud_ai_model
from preloop.models.models.user import User
from preloop.services.model_gateway_auth import ModelGatewayAuthContext
from preloop.services.openai_responses_passthrough import reset_capability_cache
from tests.endpoints.test_gateway_native_handoff import (
    ALIAS,
    MODEL_ID,
    UPSTREAM_KEY,
    _assert_same_row,
    _last_row,
)

_BINARY = os.environ.get("PRELOOP_RUST_GATEWAY_BIN", "")

pytestmark = pytest.mark.skipif(
    not (_BINARY and Path(_BINARY).is_file()),
    reason="PRELOOP_RUST_GATEWAY_BIN does not name a built Rust gateway",
)

RESPONSE_OBJECT = {
    "id": "resp_e2e",
    "object": "response",
    "status": "completed",
    "model": MODEL_ID,
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hello"}],
        }
    ],
    "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
}

SSE_FRAMES = [
    'event: response.created\ndata: {"type":"response.created",'
    '"response":{"id":"resp_e2e","status":"in_progress"}}\n\n',
    'event: response.output_text.delta\ndata: {"type":'
    '"response.output_text.delta","delta":"Hello"}\n\n',
    "event: response.completed\ndata: "
    + json.dumps({"type": "response.completed", "response": RESPONSE_OBJECT})
    + "\n\n",
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Upstream:
    """A local Responses upstream that records what it was sent."""

    def __init__(self) -> None:
        self.requests: List[Tuple[Dict[str, str], Dict[str, Any]]] = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802 - http.server's name
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                upstream.requests.append(
                    ({k.lower(): v for k, v in self.headers.items()}, body)
                )
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    for frame in SSE_FRAMES:
                        self.wfile.write(frame.encode())
                        self.wfile.flush()
                    return
                raw = json.dumps(RESPONSE_OBJECT).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def upstream() -> Iterator[_Upstream]:
    server = _Upstream()
    yield server
    server.close()


@pytest.fixture
def e2e_model(
    app: FastAPI,
    db_session: Session,
    test_user: User,
    upstream: _Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    reset_capability_cache()
    # The fake upstream is on loopback, which an operator must opt in to.
    monkeypatch.setattr(
        settings, "model_endpoint_allowed_cidrs", "127.0.0.1/32", raising=False
    )
    crud_ai_model.create_with_account(
        db=db_session,
        obj_in={
            "name": "Example native",
            "provider_name": "openai-compatible",
            "model_identifier": MODEL_ID,
            "api_endpoint": upstream.url,
            "api_key": UPSTREAM_KEY,
            "meta_data": {
                "gateway": {
                    "enabled": True,
                    "model_alias": ALIAS,
                    "provider_adapter": "preloop",
                },
                "pricing": {"input_price_per_1k": 0.01, "output_price_per_1k": 0.02},
            },
            "is_default": True,
        },
        account_id=str(test_user.account_id),
    )
    app.dependency_overrides[get_model_gateway_auth_context] = lambda: (
        ModelGatewayAuthContext(token="gateway-token", user=test_user)
    )
    with patch("preloop.services.openai_gateway.get_secret_service") as secrets:
        secrets.return_value.resolve_ai_model_credentials.return_value = MagicMock(
            credential_type="api_key", value=UPSTREAM_KEY
        )
        yield
    reset_capability_cache()


@pytest.fixture
def python_gateway(app: FastAPI, client: TestClient) -> Iterator[str]:
    """This test's app on a real port; ``client`` has run its startup."""
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def rust_gateway(python_gateway: str, tmp_path: Path) -> Iterator[str]:
    port = _free_port()
    env = {
        **os.environ,
        "PRELOOP_SERVICE_ROLE": "gateway",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "SECRET_KEY": settings.security.secret_key,
        "PRELOOP_GATEWAY_BACKEND_URL": python_gateway,
        "PRELOOP_DISABLE_TELEMETRY": "true",
        "LOG_LEVEL": "WARNING",
    }
    # Its own directory, so no .env is read.
    process = subprocess.Popen(  # noqa: S603 - a binary this test was given
        [_BINARY], env=env, cwd=tmp_path
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while True:
        assert process.poll() is None, "the Rust gateway exited"
        try:
            if httpx.get(f"{url}/api/v1/ping").status_code == 200:
                break
        except httpx.TransportError:
            pass
        assert time.monotonic() < deadline, "the Rust gateway did not start"
        time.sleep(0.05)
    yield url
    process.terminate()
    process.wait(timeout=10)


HEADERS = {"Authorization": "Bearer ignored"}


def _by_rust(upstream: _Upstream, index: int) -> bool:
    """Whether the upstream call at ``index`` came from the Rust gateway.

    The request headers are the ones Python built either way; only httpx
    adds ``accept-encoding`` of its own.
    """
    return "accept-encoding" not in upstream.requests[index][0]


def test_json_response_through_rust_matches_python(
    client: TestClient,
    db_session: Session,
    e2e_model: None,
    upstream: _Upstream,
    rust_gateway: str,
) -> None:
    payload = {"model": ALIAS, "input": "Say hello"}
    direct = client.post("/openai/v1/responses", headers=HEADERS, json=payload)
    direct_row = _last_row(db_session)

    via_rust = httpx.post(
        f"{rust_gateway}/openai/v1/responses", headers=HEADERS, json=payload, timeout=30
    )
    rust_row = _last_row(db_session)

    assert via_rust.status_code == direct.status_code == 200
    assert via_rust.json() == direct.json()
    assert not _by_rust(upstream, 0) and _by_rust(upstream, 1)
    assert upstream.requests[1][1] == upstream.requests[0][1]
    assert upstream.requests[1][0]["authorization"] == f"Bearer {UPSTREAM_KEY}"
    _assert_same_row(direct_row, rust_row)


def test_stream_through_rust_matches_python(
    client: TestClient,
    db_session: Session,
    e2e_model: None,
    upstream: _Upstream,
    rust_gateway: str,
) -> None:
    payload = {"model": ALIAS, "input": "Say hello", "stream": True}
    direct = client.post("/openai/v1/responses", headers=HEADERS, json=payload)
    direct_row = _last_row(db_session)

    with httpx.stream(
        "POST",
        f"{rust_gateway}/openai/v1/responses",
        headers=HEADERS,
        json=payload,
        timeout=30,
    ) as via_rust:
        wire = via_rust.read().decode()
        status = via_rust.status_code
        content_type = via_rust.headers["content-type"]
    # The usage row is written once the stream is reported, just after the
    # client has the last byte.
    deadline = time.monotonic() + 10
    while (rust_row := _last_row(db_session)).id == direct_row.id:
        assert time.monotonic() < deadline, "no usage row for the Rust stream"
        time.sleep(0.05)

    assert status == direct.status_code == 200
    assert content_type == direct.headers["content-type"]
    assert wire == direct.text == "".join(SSE_FRAMES)
    assert not _by_rust(upstream, 0) and _by_rust(upstream, 1)
    _assert_same_row(direct_row, rust_row)


def test_other_routes_are_python_answers(
    client: TestClient, e2e_model: None, rust_gateway: str
) -> None:
    direct = client.get("/openai/v1/models", headers=HEADERS)
    via_rust = httpx.get(f"{rust_gateway}/openai/v1/models", headers=HEADERS)
    assert via_rust.status_code == direct.status_code
    assert via_rust.json() == direct.json()
