"""Record what a gateway does with a stream in flight when it receives SIGTERM.

Kubernetes replaces a gateway pod by sending SIGTERM and waiting out the
grace period; Compose does the same on ``docker compose up`` after a
rebuild. A drop-in gateway has to stop accepting connections at once, finish
every stream it has already started, write each one's usage row once, and
only then exit. ``tests/services/test_gateway_rollout_drain.py`` proves that
for a synthetic route; this module records it for the real gateway app:

* the parent seeds an account, a model and a runtime key with the golden
  harness (``gf.openai.chat.stream.text``'s seed, request and upstream
  script) and **commits** them, because the server runs in another process;
* a spawned child runs ``preloop.server.start_server`` as a dedicated
  gateway on a socket the parent bound, with NATS stubbed out and nothing
  else changed;
* the loopback upstream holds the stream open after its first record; the
  parent sends SIGTERM there, checks that new connections are refused, then
  lets the upstream finish;
* once the child has exited the parent reads the usage rows and purges the
  account.

Both fixtures come from the one run: ``process`` holds what the operator
sees (listener, exit), ``wire`` what the client and the ledger see. Timing
is recorded as ordering and booleans, never as durations.
"""

from __future__ import annotations

import dataclasses
import json
import multiprocessing
import os
import signal
import socket
import threading
import time
import uuid
from functools import lru_cache
from http.client import HTTPConnection
from typing import Any
from unittest.mock import AsyncMock, patch

#: The golden case whose seed, request and upstream script the drain reuses.
BASE_CASE_ID = "gf.openai.chat.stream.text"

#: Variables the child sets on top of the parent's environment. Everything
#: here keeps the run hermetic (no NATS, no price-map download, no telemetry)
#: or matches the parent's own test configuration (RBAC off), so the key the
#: parent minted authenticates the same way in both processes.
_CHILD_ENV = {
    "PRELOOP_SERVICE_ROLE": "gateway",
    "DB_MONITORING_ENABLED": "false",
    "MODEL_PRICE_LIVE_LOOKUP_ENABLED": "false",
    "MODEL_PRICE_REFRESH_URL": "",
    "PRELOOP_DISABLE_TELEMETRY": "true",
    "DISABLE_PROPRIETARY_PLUGINS": "true",
    "DISABLE_RBAC": "true",
    # The loopback upstream is a private address; the golden harness admits
    # it the same way (gateway_golden/conftest.py), as an operator would for
    # a model server on the host.
    "MODEL_ENDPOINT_ALLOWED_CIDRS": "127.0.0.0/8,::1/128",
}


def _serve(listener: socket.socket, overrides: dict[str, str]) -> None:
    """Child process: run the production entry point on ``listener``."""
    os.environ.pop("TESTING", None)
    os.environ.update(overrides)
    import uvicorn

    from preloop import server

    def run(app: str, **kwargs: Any) -> None:
        # Keep every production setting start_server chose; only hand uvicorn
        # the socket the parent already bound instead of a host and port.
        kwargs.pop("host", None)
        kwargs.pop("port", None)
        uvicorn.Server(uvicorn.Config(app, **kwargs)).run(sockets=[listener])

    with (
        patch.object(server.uvicorn, "run", run),
        patch("preloop.api.app.connect_nats", AsyncMock()),
        patch("preloop.api.app.close_nats", AsyncMock()),
    ):
        server.start_server(debug=False, init_test_data=False)


def _refused(address: tuple[str, int]) -> bool:
    try:
        with socket.create_connection(address, timeout=1):
            return False
    except (ConnectionRefusedError, OSError):
        return True


def _wait_until_listening(address: tuple[str, int], process: Any) -> None:
    """Wait for the app to finish startup: ``/api/v1/ping`` answers."""
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        assert process.is_alive(), "gateway child exited during startup"
        try:
            connection = HTTPConnection(*address, timeout=2)
            connection.request("GET", "/api/v1/ping")
            if connection.getresponse().status == 200:
                connection.close()
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise AssertionError("gateway child never answered /api/v1/ping")


def _gated_script(script: Any, gate: threading.Event) -> Any:
    """Build the case's upstream script with each streamed reply held after
    its first record."""
    from tests.gateway_golden.upstream import UpstreamScript

    scripted = UpstreamScript()
    script(scripted)
    gated = UpstreamScript()
    for endpoint, replies in scripted._queues.items():
        gated.push(
            endpoint,
            *(
                dataclasses.replace(reply, gate=gate, gate_after=1)
                if reply.sse
                else reply
                for reply in replies
            ),
        )
    return gated


@lru_cache(maxsize=1)
def run_scenario() -> dict[str, dict[str, Any]]:
    """Run the drain once and return both fixtures' observations."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from preloop.models.crud import crud_account, crud_role, crud_user, crud_user_role
    from tests.gateway_golden.cases import CASES
    from tests.gateway_golden.corpus import filter_headers
    from tests.gateway_golden.effects import api_usage_rows, project_api_usage
    from tests.gateway_golden.normalize import Normalizer
    from tests.gateway_golden.recorder import materialize_body, materialize_headers
    from tests.gateway_golden.seeding import seed_case
    from tests.gateway_golden.sse import frames_to_json, parse_sse
    from tests.gateway_golden.upstream import GoldenUpstream

    case = next(item for item in CASES if item.id == BASE_CASE_ID)
    engine = create_engine(os.environ["DATABASE_URL"])
    gate = threading.Event()
    account_id: Any = None
    monkeypatch = _NullMonkeypatch()
    from preloop.config import settings

    monkeypatch.setattr(
        settings,
        "model_endpoint_allowed_cidrs",
        _CHILD_ENV["MODEL_ENDPOINT_ALLOWED_CIDRS"],
    )
    try:
        with GoldenUpstream() as upstream, Session(engine) as db:
            upstream.script = _gated_script(case.script, gate)
            account = crud_account.create(
                db, obj_in={"organization_name": "Drain Example", "is_active": True}
            )
            account_id = account.id
            user = crud_user.create(
                db,
                obj_in={
                    "account_id": account.id,
                    "email": f"drain-{uuid.uuid4().hex[:12]}@example.com",
                    "username": f"drain-{uuid.uuid4().hex[:12]}",
                    "full_name": "Jane Doe",
                    "is_active": True,
                    "email_verified": True,
                    "hashed_password": "not-a-real-hash",
                    "user_source": "local",
                },
            )
            owner = crud_role.get_by_name(db, name="owner")
            if owner is not None:
                crud_user_role.create(
                    db, obj_in={"user_id": user.id, "role_id": owner.id}
                )
            db.flush()
            seeded = seed_case(
                db,
                user,
                case.seed,
                upstream_base_url=upstream.base_url,
                monkeypatch=monkeypatch,
                request_specs=[case.request.to_json()],
            )
            db.commit()
            observed = _drive(case, seeded, materialize_headers, materialize_body, gate)
            normalizer = Normalizer(
                upstream_base_url=upstream.base_url, literals=seeded.literals
            )
            db.expire_all()
            rows = [project_api_usage(row) for row in api_usage_rows(db, account.id)]
            wire = {
                "status": observed["status"],
                "headers": normalizer.normalize(filter_headers(observed["headers"])),
                "sse_frames": normalizer.normalize(
                    frames_to_json(parse_sse(observed["body"]))
                ),
                "upstream_requests": len(upstream.requests_for("/chat/completions")),
                "api_usage": normalizer.normalize(rows),
            }
    finally:
        gate.set()
        monkeypatch.undo()
        if account_id is not None:
            with Session(engine) as db:
                crud_account.purge(db, account_id=str(account_id))
                db.commit()
        engine.dispose()
    return {"process": observed["process"], "wire": wire}


class _NullMonkeypatch:
    """The slice of ``pytest.MonkeyPatch`` ``seed_case`` uses, undone after.

    The drain's seed sets no settings, but ``seed_case`` takes a monkeypatch
    for the cases that do; a real one cannot be built outside a test.
    """

    def __init__(self) -> None:
        import pytest

        self._patch = pytest.MonkeyPatch()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._patch, name)

    def undo(self) -> None:
        self._patch.undo()


def _drive(
    case: Any,
    seeded: Any,
    materialize_headers: Any,
    materialize_body: Any,
    gate: threading.Event,
) -> dict[str, Any]:
    """Serve, stream, signal, release; return what the client and OS saw."""
    context = multiprocessing.get_context("spawn")
    headers = materialize_headers(case.request.headers, seeded.substitutions)
    body = materialize_body(case.request.body, seeded.substitutions)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        address = listener.getsockname()
        process = context.Process(target=_serve, args=(listener, dict(_CHILD_ENV)))
        process.start()
    connection: HTTPConnection | None = None
    try:
        _wait_until_listening(address, process)
        connection = HTTPConnection(address[0], address[1], timeout=60)
        connection.request(
            case.request.method,
            case.request.path,
            body=json.dumps(body),
            headers=headers,
        )
        response = connection.getresponse()
        first = b""
        while not first.endswith(b"\n\n"):
            line = response.readline()
            assert line, "stream ended before its first record"
            first += line
        process.terminate()  # SIGTERM, the signal kubelet and Compose send.
        deadline = time.monotonic() + 15
        while not _refused(address):
            assert time.monotonic() < deadline, "gateway still accepting connections"
            time.sleep(0.02)
        alive_while_draining = process.is_alive()
        gate.set()
        rest = response.read()
        response_headers = dict(response.getheaders())
        status = response.status
        process.join(60)
        exited = not process.is_alive()
        exitcode = process.exitcode
    finally:
        gate.set()
        if connection is not None:
            connection.close()
        if process.is_alive():
            process.kill()
        process.join(5)
    return {
        "status": status,
        "headers": response_headers,
        "body": first + rest,
        "process": {
            "signal": "SIGTERM",
            "sent_after": "first SSE record reached the client",
            "listener_refused_new_connections": True,
            "process_alive_while_stream_open": alive_while_draining,
            "stream_completed_after_signal": rest.rstrip().endswith(b"[DONE]"),
            "exited_after_stream": exited,
            "exit": (
                "SIGTERM re-raised"
                if exitcode == -signal.SIGTERM
                else f"code {exitcode}"
            ),
        },
    }


def observe(kind: str) -> dict[str, Any]:
    """Return the ``process`` or ``wire`` half of the drain recording."""
    return run_scenario()[kind]
