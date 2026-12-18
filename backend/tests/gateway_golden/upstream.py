"""A loopback upstream that answers from a script and records what it was sent.

``tests/integration/test_gateway_e2e.py`` already proved the shape: stand up a
real HTTP server, point ``AIModel.api_endpoint`` at it, and let litellm make a
genuine round trip. That server only counts requests and only speaks
non-streaming chat completions.

A golden corpus needs two more things from it. It must **capture** the request
the gateway forwarded — the rewritten body, the translated auth, the headers
chosen per provider are all drop-in contract, and nothing else in the suite
records them. And it must be **scriptable**, because the retry, error and
fallback fixtures are defined by what the upstream does on the second call.
"""

from __future__ import annotations

import json
import ssl
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import Any, Iterator


@dataclass(frozen=True)
class CapturedRequest:
    """One request the gateway sent to the upstream."""

    method: str
    path: str
    headers: dict[str, str]
    body: Any
    raw_body: str


@dataclass
class UpstreamReply:
    """A scripted upstream answer.

    Attributes:
        status: HTTP status to return.
        body: A JSON-serializable body, for non-streaming replies.
        sse: Raw SSE text, for streaming replies. Mutually exclusive with
            ``body``.
        headers: Extra response headers (rate-limit telemetry, ``retry-after``).
        truncate: For SSE replies, drop the connection after the last record
            without the terminating zero-length chunk. The client sees a real
            transport fault (``httpx.RemoteProtocolError``) mid-stream; a
            clean close without the provider's terminal event would not be
            one.
        gate: For SSE replies, an event the handler waits on after sending
            ``gate_after`` records, so a test can act while the stream is
            open (the SIGTERM drain sends its signal there).
        gate_after: How many records go out before the handler waits.
    """

    status: int = 200
    body: Any = None
    sse: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    truncate: bool = False
    gate: threading.Event | None = None
    gate_after: int = 1


class UpstreamScript:
    """Per-endpoint queues of replies, consumed in order.

    The last reply for an endpoint repeats once the queue is drained, so a
    fixture that only cares about a steady-state answer declares it once.
    """

    def __init__(self) -> None:
        """Initialize an empty script."""
        self._queues: dict[str, list[UpstreamReply]] = {}
        self._last: dict[str, UpstreamReply] = {}
        self._lock = threading.Lock()

    def push(self, endpoint: str, *replies: UpstreamReply) -> UpstreamScript:
        """Queue ``replies`` for ``endpoint`` and return self for chaining."""
        with self._lock:
            self._queues.setdefault(endpoint, []).extend(replies)
        return self

    def next_reply(self, endpoint: str) -> UpstreamReply:
        """Pop the next reply for ``endpoint``, repeating the last one."""
        with self._lock:
            queue = self._queues.get(endpoint) or []
            if queue:
                reply = queue.pop(0)
                self._last[endpoint] = reply
                return reply
            if endpoint in self._last:
                return self._last[endpoint]
        return UpstreamReply(
            status=404,
            body={"error": {"message": f"no scripted reply for {endpoint}"}},
        )


#: Path suffix -> endpoint key. Matched longest-first so
#: ``/v1/messages/count_tokens`` never resolves to ``/v1/messages``.
#: ``/api/oauth/profile`` and ``/oauth/token`` are Anthropic's OAuth profile
#: (Claude seat auth) and token (Claude Code credential refresh) endpoints,
#: which the gateway reaches at the root. ``/converse`` and ``/invoke`` are
#: Bedrock's per-model runtime calls (``/model/<id>/converse``, ``/invoke``).
#: Azure's ``/openai/deployments/<dep>/chat/completions?api-version=`` needs
#: no key of its own: the query string is stripped before matching.
_ENDPOINTS = (
    "/messages/count_tokens",
    "/chat/completions",
    "/responses",
    "/embeddings",
    "/messages",
    "/models",
    "/api/oauth/profile",
    "/oauth/token",
    "/converse",
    "/invoke",
)

#: Endpoint key for ``GET /v1/models/<id>``, the Claude-family verification
#: probe. Kept apart from ``/models`` so a listing script never answers it.
MODEL_BY_ID = "/models/{id}"


def endpoint_for(path: str) -> str | None:
    """Return the endpoint key a request path maps to, if any."""
    clean = path.split("?", 1)[0].rstrip("/")
    for suffix in _ENDPOINTS:
        if clean.endswith(suffix):
            return suffix
    head, _, tail = clean.rpartition("/models/")
    if head.endswith("/v1") and tail and "/" not in tail:
        return MODEL_BY_ID
    return None


class GoldenUpstream:
    """A running loopback upstream. Use as a context manager.

    It listens twice, on plain HTTP (``base_url``) and on HTTPS
    (``tls_base_url``), and both listeners share one script and one capture
    list. The HTTPS certificate is issued for ``127.0.0.1`` by a throwaway CA
    generated on entry, whose PEM is at ``ca_path``: a case that trusts that
    file reaches the upstream, one that uses the default trust store does
    not. That is the whole TLS contract a fixture can observe (matrix P2).
    """

    def __init__(self) -> None:
        """Start nothing yet; ``__enter__`` binds the sockets."""
        self.script = UpstreamScript()
        self.requests: list[CapturedRequest] = []
        self._servers: list[ThreadingHTTPServer] = []
        self._base_url = ""
        self._tls_base_url = ""
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._ca_path = ""

    @property
    def base_url(self) -> str:
        """Return the ``/v1`` base URL to seed into ``AIModel.api_endpoint``."""
        return self._base_url

    @property
    def tls_base_url(self) -> str:
        """Return the HTTPS ``/v1`` base URL of the same upstream."""
        return self._tls_base_url

    @property
    def ca_path(self) -> str:
        """Return the path of the PEM CA that issued the HTTPS certificate."""
        return self._ca_path

    def reset(self) -> None:
        """Forget captured requests and scripted replies."""
        self.requests.clear()
        self.script = UpstreamScript()

    def requests_for(self, endpoint: str) -> list[CapturedRequest]:
        """Return captured requests whose path maps to ``endpoint``."""
        return [r for r in self.requests if endpoint_for(r.path) == endpoint]

    def __enter__(self) -> GoldenUpstream:
        """Bind two ephemeral ports and serve each in a daemon thread."""
        self._tmp = tempfile.TemporaryDirectory(prefix="golden-upstream-")
        ca_path, cert_path, key_path = _issue_loopback_certificate(Path(self._tmp.name))
        self._ca_path = str(ca_path)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        self._base_url = self._serve("http", None)
        self._tls_base_url = self._serve("https", context)
        return self

    def _serve(self, scheme: str, context: ssl.SSLContext | None) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        if context is not None:
            server.socket = context.wrap_socket(server.socket, server_side=True)
        host, port = server.server_address[0], server.server_address[1]
        # ``server_address`` is typed as ``str | bytes`` for AF_UNIX sockets;
        # this is an AF_INET bind, so the host is always text.
        hostname = host.decode() if isinstance(host, bytes) else str(host)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._servers.append(server)
        return f"{scheme}://{hostname}:{port}/v1"

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop serving and release the ports."""
        for server in self._servers:
            server.shutdown()
            server.server_close()
        self._servers.clear()
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


def _issue_loopback_certificate(directory: Path) -> tuple[Path, Path, Path]:
    """Write a throwaway CA and a ``127.0.0.1`` leaf it signed.

    Returns:
        The CA certificate, leaf certificate and leaf key paths.
    """
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)
    validity = (now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1))

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Golden upstream CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(validity[0])
        .not_valid_after(validity[1])
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(validity[0])
        .not_valid_after(validity[1])
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = directory / "ca.pem"
    cert_path = directory / "leaf.pem"
    key_path = directory / "leaf.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


def _make_handler(upstream: GoldenUpstream) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            self._handle("POST")

        def _handle(self, method: str) -> None:
            raw = self._read_body()
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                parsed = None
            upstream.requests.append(
                CapturedRequest(
                    method=method,
                    path=self.path,
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body=parsed,
                    raw_body=raw,
                )
            )
            endpoint = endpoint_for(self.path)
            if endpoint is None:
                self._send_json(404, {"error": {"message": "not found"}}, {})
                return
            reply = upstream.script.next_reply(endpoint)
            if reply.sse is not None:
                self._send_sse(reply)
            else:
                self._send_json(reply.status, reply.body, reply.headers)

        def _read_body(self) -> str:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return ""
            return self.rfile.read(length).decode("utf-8", "replace")

        def _send_json(self, status: int, body: Any, headers: dict[str, str]) -> None:
            raw = json.dumps(body if body is not None else {}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(raw)

        def _send_sse(self, reply: UpstreamReply) -> None:
            self.send_response(reply.status)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.end_headers()
            for index, chunk in enumerate(_sse_chunks(reply.sse or "")):
                if reply.gate is not None and index == reply.gate_after:
                    reply.gate.wait(timeout=60)
                payload = chunk.encode("utf-8")
                self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
                self.wfile.write(payload)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            if reply.truncate:
                # No terminating chunk: the socket closes mid-body.
                self.close_connection = True
                return
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

        def log_message(self, *_args: Any) -> None:
            """Stay quiet; pytest output is not a web server log."""
            return

    return _Handler


def _sse_chunks(body: str) -> Iterator[str]:
    """Yield one chunk per SSE record so the client sees real frame arrival."""
    for record in body.split("\n\n"):
        if record.strip():
            yield f"{record}\n\n"


class WsScript:
    """What the loopback WebSocket upstream does, in order.

    ``handshakes`` decides each upgrade: ``None`` accepts it, a status
    refuses it with that HTTP status. ``frames`` answers each received frame
    with a list of events. Both queues repeat their last entry once drained;
    an empty handshake queue accepts and an empty frame queue answers with
    nothing.
    """

    def __init__(self) -> None:
        """Initialize an empty script."""
        self._handshakes: list[int | None] = []
        self._frames: list[list[dict[str, Any]]] = []
        self._last_handshake: int | None = None
        self._last_frame: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def refuse(self, *statuses: int | None) -> WsScript:
        """Queue handshake outcomes and return self for chaining."""
        with self._lock:
            self._handshakes.extend(statuses)
        return self

    def answer(self, *replies: list[dict[str, Any]]) -> WsScript:
        """Queue one event list per expected frame and return self."""
        with self._lock:
            self._frames.extend(replies)
        return self

    def next_handshake(self) -> int | None:
        """Return the next handshake outcome, repeating the last one."""
        with self._lock:
            if self._handshakes:
                self._last_handshake = self._handshakes.pop(0)
            return self._last_handshake

    def next_frame(self) -> list[dict[str, Any]]:
        """Return the events answering the next frame, repeating the last."""
        with self._lock:
            if self._frames:
                self._last_frame = self._frames.pop(0)
            return list(self._last_frame)


@dataclass
class CapturedSocket:
    """One upgrade the gateway attempted, and every frame it sent on it."""

    path: str
    headers: dict[str, str]
    status: int
    frames: list[Any] = field(default_factory=list)


class GoldenWsUpstream:
    """A loopback WebSocket upstream (the Codex Responses socket).

    A synchronous ``websockets`` server in a daemon thread, plain ``ws://``
    on an ephemeral port. Connections stay open until the client closes
    them, so a gateway's warm socket carries a second request the way the
    real upstream's does. Captures are in arrival order: every upgrade is
    recorded before it is answered and every frame before its events are
    sent, and the gateway waits for both, so the order is deterministic.
    """

    def __init__(self) -> None:
        """Start nothing yet; ``__enter__`` binds the socket."""
        self.script = WsScript()
        self.sockets: list[CapturedSocket] = []
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._url = ""
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        """Return the ``ws://`` root of the listener."""
        return self._url

    def reset(self) -> None:
        """Forget captured sockets and the script."""
        with self._lock:
            self.sockets = []
        self.script = WsScript()

    def __enter__(self) -> GoldenWsUpstream:
        """Bind an ephemeral port and serve it in a daemon thread."""
        import logging

        from websockets.sync.server import serve

        # The fake's own protocol log would print the gateway's bearer from
        # the upgrade headers; the leak check reads every log line.
        quiet = logging.getLogger("gateway_golden.ws_upstream")
        quiet.disabled = True
        self._server = serve(
            self._handle,
            "127.0.0.1",
            0,
            process_request=self._process_request,
            compression=None,
            ping_interval=None,
            max_size=None,
            logger=quiet,
        )
        port = self._server.socket.getsockname()[1]
        self._url = f"ws://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def _process_request(self, connection: Any, request: Any) -> Any:
        status = self.script.next_handshake()
        captured = CapturedSocket(
            path=request.path,
            headers={k.lower(): v for k, v in request.headers.raw_items()},
            status=status if status is not None else 101,
        )
        with self._lock:
            self.sockets.append(captured)
        connection.golden_capture = captured
        if status is not None:
            return connection.respond(status, "upgrade refused by the script\n")
        return None

    def _handle(self, connection: Any) -> None:
        captured: CapturedSocket = connection.golden_capture
        try:
            for message in connection:
                try:
                    frame: Any = json.loads(message)
                except (TypeError, ValueError):
                    frame = message
                captured.frames.append(frame)
                for event in self.script.next_frame():
                    connection.send(json.dumps(event))
        except Exception:  # noqa: BLE001 - a client hang-up ends the handler
            return

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop serving and release the port."""
        if self._server is not None:
            self._server.shutdown()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
