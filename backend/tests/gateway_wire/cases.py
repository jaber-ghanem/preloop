"""What a client sees on the wire from the gateway process, before route logic.

Each case starts the real ``python -m preloop.server`` in the gateway role,
opens a TCP connection to it and runs its steps:

- ``("send", part, ...)`` writes the parts, encoded as latin-1. A part is a
  string or a :class:`Repeat`, so a large request stays small in the fixture.
- ``("read", seconds)`` reads until the server closes the connection or
  ``seconds`` pass, and keeps the bytes, whether the connection closed and
  after how many whole seconds.
- ``("connect",)`` closes the connection and opens a new one.

The replies are kept byte for byte (``date``, the release version, the ping
timestamp and the port are masked), so status lines, header names, values,
their order, bodies and framing are all contract. uvicorn's access records
and its warnings are kept too.

Requests that need the database are not here: credentialed requests pass the
restricted CI check, which reads it (an ``Authorization`` or ``x-api-key``
header, or a ``token``, ``access_token`` or ``api_key`` query parameter), and
``/api/v1/health`` and ``/api/v1/version`` answer from it. Routes the Rust
gateway does not serve yet are not here either; the golden corpus covers them.

uvicorn's access records pass LiteLLM's redaction filter, which rewrites
credentials in the request target; the ``gw.logs`` cases record it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Union


@dataclass(frozen=True)
class Repeat:
    """``text`` written ``times`` times."""

    text: str
    times: int


Part = Union[str, Repeat]
Step = tuple[object, ...]


@dataclass(frozen=True)
class WireCase:
    """One connection's worth of raw exchanges with a fresh server."""

    id: str
    description: str
    steps: tuple[Step, ...]
    env: dict[str, str] = field(default_factory=dict)


def get(path: str, *headers: str, method: str = "GET", version: str = "1.1") -> str:
    """A request head with ``Host: gateway`` and ``headers``."""
    lines = [f"{method} {path} HTTP/{version}", "Host: gateway", *headers]
    return "\r\n".join(lines) + "\r\n\r\n"


def exchange(request: str, seconds: float = 1.0) -> tuple[Step, Step]:
    """Send ``request`` and read what comes back within ``seconds``."""
    return ("send", request), ("read", seconds)


PING = "/api/v1/ping"
CONSOLE = "http://localhost:5173"
UNTRUSTED = {"FORWARDED_ALLOW_IPS": "192.0.2.1"}
ALL_ORIGINS = {"ALLOW_ALL_ORIGINS": "true"}

#: Methods llhttp accepts and rejects; each gets its own connection because a
#: rejected request closes it.
METHODS = (
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "TRACE",
    "PROPFIND",
    "PURGE",
    "SEARCH",
    "QUERY",
    "LINK",
    "M-SEARCH",
    "SOURCE",
    "CONNECT",
    "DESCRIBE",
    "PRI",
    "GE",
    "FOO",
    "get",
    "Get",
)


def _methods() -> tuple[Step, ...]:
    steps: list[Step] = []
    for method in METHODS:
        if steps:
            steps.append(("connect",))
        steps.extend(exchange(get(PING, method=method)))
    return tuple(steps)


CASES: tuple[WireCase, ...] = (
    # --- Not found and wrong method ----------------------------------------
    WireCase(
        "gw.fallback.not_found",
        "An unknown path: Starlette's JSON 404, without the version header.",
        exchange(get("/nope")),
    ),
    WireCase(
        "gw.fallback.not_found_under_api",
        "An unknown path under /api/v1 carries the release version header.",
        exchange(get("/api/v1/nope")),
    ),
    WireCase(
        "gw.fallback.not_found_prefix_only",
        "The prefix itself, and a look-alike, outside and inside the header rule.",
        (
            *exchange(get("/api/v1")),
            *exchange(get("/api/v10")),
            *exchange(get("/")),
        ),
    ),
    WireCase(
        "gw.fallback.head_not_found",
        "HEAD on an unknown path: the 404 headers with no body.",
        exchange(get("/nope", method="HEAD")),
    ),
    WireCase(
        "gw.fallback.method_not_allowed",
        "POST to the GET-only probe: JSON 405 with allow: GET.",
        exchange(get(PING, "Content-Length: 0", method="POST")),
    ),
    WireCase(
        "gw.fallback.head_on_get",
        "HEAD is not added to GET routes: a 405 with no body.",
        exchange(get(PING, method="HEAD")),
    ),
    WireCase(
        "gw.fallback.options_without_cors",
        "OPTIONS without an Origin is a plain request: a 405.",
        exchange(get(PING, method="OPTIONS")),
    ),
    WireCase(
        "gw.fallback.rust_only_routes",
        "The Rust skeleton's /health and POST /echo do not exist in Python.",
        (
            *exchange(get("/health")),
            *exchange(get("/echo", "Content-Length: 2", method="POST") + "hi"),
        ),
    ),
    WireCase(
        "gw.fallback.methods",
        "Each method llhttp knows reaches routing; others are invalid requests.",
        _methods(),
    ),
    # --- Paths ---------------------------------------------------------------
    WireCase(
        "gw.path.trailing_slash",
        "A trailing slash redirects to the route, keeping the query string.",
        exchange(get(PING + "/?a=1&b=%20")),
    ),
    WireCase(
        "gw.path.trailing_slash_post",
        "The redirect does not depend on the method.",
        exchange(get(PING + "/", "Content-Length: 0", method="POST")),
    ),
    WireCase(
        "gw.path.trailing_slash_without_host",
        "Without a Host header the location is built from the bound address.",
        (("send", f"GET {PING}/ HTTP/1.1\r\n\r\n"), ("read", 1.0)),
    ),
    WireCase(
        "gw.path.trailing_slash_odd_host",
        "The Host header goes into the location as received, then quoted.",
        (
            ("send", f"GET {PING}/ HTTP/1.1\r\nHost: g\xe9 x:99\r\n\r\n"),
            ("read", 1.0),
        ),
    ),
    WireCase(
        "gw.path.percent_encoded",
        "Paths are percent-decoded before routing.",
        (
            *exchange(get("/api/v1/%70ing")),
            *exchange(get("/api/v1/ping%2F")),
            *exchange(get("/api/v1/ping%ff")),
            *exchange(get("/api%2Fv1%2Fping")),
        ),
    ),
    WireCase(
        "gw.path.trailing_slashes",
        "Every trailing slash goes, decoded ones too; the route is not retried.",
        (
            *exchange(get(PING + "//")),
            *exchange(get(PING + "%2F%2F")),
            *exchange(get("/api/v1/ping/%2F/", method="POST")),
        ),
    ),
    WireCase(
        "gw.path.newline",
        "Starlette's route pattern ends in `$`, which also matches before a "
        "final newline; nothing else after the path matches.",
        (
            *exchange(get(PING + "%0A")),
            *exchange(get(PING + "%0A%0A")),
            *exchange(get(PING + "/%0A")),
            *exchange(get(PING + "%0D")),
            *exchange(get(PING + "%0A", method="POST")),
        ),
    ),
    WireCase(
        "gw.path.unnormalized",
        "Double slashes and dot segments are not normalized.",
        (
            *exchange(get("//api/v1/ping")),
            *exchange(get("/api/v1/../v1/ping")),
            *exchange(get("/api/v1/./ping")),
        ),
    ),
    WireCase(
        "gw.path.query_and_fragment",
        "A query string and a fragment do not change the route.",
        (
            *exchange(get(PING + "?x=%ZZ&y")),
            *exchange(get(PING + "#frag")),
            *exchange(get(PING + "?")),
        ),
    ),
    WireCase(
        "gw.path.absolute_form",
        "An absolute-form target routes on its path; Host still builds URLs.",
        (
            *exchange(get("https://other.example/api/v1/ping")),
            *exchange(get("https://other.example/api/v1/ping/")),
        ),
    ),
    WireCase(
        "gw.path.non_ascii_byte",
        "A raw non-ASCII byte in the path is an invalid request.",
        exchange(get("/api/v1/p\xe9ng")),
    ),
    WireCase(
        "gw.path.long_target",
        "llhttp keeps request targets up to 65535 bytes; one more is refused.",
        (
            (
                "send",
                f"GET {PING}?",
                Repeat("a", 65522),
                " HTTP/1.1\r\nHost: g\r\n\r\n",
            ),
            ("read", 2.0),
            ("connect",),
            (
                "send",
                f"GET {PING}?",
                Repeat("a", 65523),
                " HTTP/1.1\r\nHost: g\r\n\r\n",
            ),
            ("read", 2.0),
        ),
    ),
    # --- Headers and framing ---------------------------------------------------
    WireCase(
        "gw.headers.ping",
        "A plain 200: date, server, then the route's headers and the version.",
        exchange(get(PING)),
    ),
    WireCase(
        "gw.headers.connection_close",
        "Connection: close is echoed and closes; other spellings are not echoed.",
        (
            *exchange(get(PING, "Connection: close")),
            ("connect",),
            *exchange(get(PING, "Connection: Close")),
            ("connect",),
            *exchange(get(PING, "Connection: keep-alive, close")),
        ),
    ),
    WireCase(
        "gw.headers.http10",
        "HTTP/1.0 is answered and closed, with or without keep-alive.",
        (
            *exchange(get(PING, version="1.0")),
            ("connect",),
            *exchange(get(PING, "Connection: keep-alive", version="1.0")),
        ),
    ),
    WireCase(
        "gw.headers.pipelined",
        "Two requests in one write are answered in order.",
        exchange(get("/nope") + get(PING, "Connection: close")),
    ),
    WireCase(
        "gw.headers.many",
        "150 headers, then 10000: llhttp sets no count limit.",
        (
            (
                "send",
                f"GET {PING} HTTP/1.1\r\nHost: g\r\n",
                Repeat("X-A: v\r\n", 150),
                "\r\n",
            ),
            ("read", 2.0),
            (
                "send",
                f"GET {PING} HTTP/1.1\r\nHost: g\r\n",
                Repeat("X-A: v\r\n", 10000),
                "\r\n",
            ),
            ("read", 3.0),
        ),
    ),
    WireCase(
        "gw.headers.large",
        "A 1 MiB header value passes: llhttp sets no size limit.",
        (
            (
                "send",
                f"GET {PING} HTTP/1.1\r\nHost: g\r\nX-Big: ",
                Repeat("a", 1 << 20),
                "\r\n\r\n",
            ),
            ("read", 3.0),
        ),
    ),
    WireCase(
        "gw.headers.chunked_request",
        "A chunked request body is read; the 404 does not depend on it.",
        exchange(
            "POST /nope HTTP/1.1\r\nHost: g\r\nTransfer-Encoding: chunked\r\n\r\n"
            "3\r\nabc\r\n0\r\n\r\n"
        ),
    ),
    WireCase(
        "gw.headers.expect_continue",
        "Expect: 100-continue to a route that reads no body: no interim reply.",
        exchange(
            get("/nope", "Expect: 100-continue", "Content-Length: 3", method="POST")
        ),
    ),
    # --- Invalid requests ------------------------------------------------------
    WireCase(
        "gw.invalid.garbage",
        "Bytes that are not HTTP: uvicorn's 400 text and a close.",
        (("send", "GARBAGE\r\n\r\n"), ("read", 1.0)),
    ),
    WireCase(
        "gw.invalid.no_version",
        "A request line without a version is read as HTTP/0.9.",
        (("send", f"GET {PING}\r\n\r\n"), ("read", 1.0)),
    ),
    WireCase(
        "gw.invalid.versions",
        "HTTP/2.0 and HTTP/1.2 on a request line, and the HTTP/2 preface.",
        (
            *exchange(get(PING, version="2.0")),
            ("connect",),
            *exchange(get(PING, version="1.2")),
            ("connect",),
            ("send", "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"),
            ("read", 1.0),
        ),
    ),
    WireCase(
        "gw.invalid.framing",
        "Content-Length with Transfer-Encoding, two lengths, a bad length.",
        (
            *exchange(
                "POST /nope HTTP/1.1\r\nHost: g\r\nContent-Length: 3\r\n"
                "Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
            ),
            ("connect",),
            *exchange(
                "POST /nope HTTP/1.1\r\nHost: g\r\nContent-Length: 1\r\n"
                "Content-Length: 2\r\n\r\nab"
            ),
            ("connect",),
            *exchange("POST /nope HTTP/1.1\r\nHost: g\r\nContent-Length: x\r\n\r\n"),
            ("connect",),
            *exchange(
                "POST /nope HTTP/1.1\r\nHost: g\r\nTransfer-Encoding: gzip\r\n\r\n"
            ),
        ),
    ),
    WireCase(
        "gw.invalid.head_syntax",
        "A space in the path, a space in a header name, a header without a colon.",
        (
            *exchange("GET /api/v1/p ing HTTP/1.1\r\nHost: g\r\n\r\n"),
            ("connect",),
            *exchange(get(PING, "Bad Name: x")),
            ("connect",),
            *exchange(get(PING, "NoColon")),
        ),
    ),
    WireCase(
        "gw.invalid.targets",
        "Authority-form and asterisk-form targets, and an empty Host.",
        (
            *exchange(
                "CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"
            ),
            ("connect",),
            *exchange("OPTIONS * HTTP/1.1\r\nHost: g\r\n\r\n"),
            ("connect",),
            *exchange(f"GET {PING}/ HTTP/1.1\r\nHost: \r\n\r\n"),
        ),
    ),
    WireCase(
        "gw.invalid.upgrade",
        "An Upgrade request the server does not support is served as plain HTTP.",
        (
            *exchange(get(PING, "Connection: Upgrade", "Upgrade: h2c")),
            ("connect",),
            *exchange(
                get(
                    PING,
                    "Connection: Upgrade",
                    "Upgrade: websocket",
                    "Sec-WebSocket-Version: 13",
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
                )
            ),
        ),
    ),
    # --- Keep-alive ------------------------------------------------------------
    WireCase(
        "gw.keepalive.idle_after_response",
        "An idle keep-alive connection is closed 5 seconds after a response.",
        exchange(get(PING), 8.0),
    ),
    WireCase(
        "gw.keepalive.idle_before_request",
        "A connection that never sends a request is not timed out.",
        (("read", 8.0), *exchange(get(PING))),
    ),
    WireCase(
        "gw.keepalive.partial_head",
        "A request head left unfinished is not timed out either.",
        (
            ("send", f"GET {PING} HTTP/1.1\r\n"),
            ("read", 8.0),
            *exchange("Host: g\r\n\r\n"),
        ),
    ),
    WireCase(
        "gw.keepalive.reset_by_request",
        "A second request inside the window restarts the 5 seconds.",
        (*exchange(get(PING), 3.0), *exchange(get(PING), 8.0)),
    ),
    # --- CORS ------------------------------------------------------------------
    WireCase(
        "gw.cors.preflight_allowed",
        "A preflight from a console origin.",
        exchange(
            get(
                PING,
                f"Origin: {CONSOLE}",
                "Access-Control-Request-Method: POST",
                "Access-Control-Request-Headers: authorization,content-type",
                method="OPTIONS",
            )
        ),
    ),
    WireCase(
        "gw.cors.preflight_refused",
        "A preflight from another origin, to a path that does not exist.",
        exchange(
            get(
                "/nope",
                "Origin: http://elsewhere.example",
                "Access-Control-Request-Method: PUT",
                "Access-Control-Request-Headers: X-A",
                method="OPTIONS",
            )
        ),
    ),
    WireCase(
        "gw.cors.preflight_method_and_network",
        "QUERY is not among Starlette 1.6's methods; private network is refused.",
        exchange(
            get(
                PING,
                f"Origin: {CONSOLE}",
                "Access-Control-Request-Method: QUERY",
                "Access-Control-Request-Private-Network: true",
                method="OPTIONS",
            )
        ),
    ),
    WireCase(
        "gw.cors.preflight_non_ascii",
        "Non-ASCII request headers are read as latin-1 and echoed back.",
        exchange(
            get(
                PING,
                f"Origin: {CONSOLE}",
                "Access-Control-Request-Method: GET",
                "Access-Control-Request-Headers: x-\xe9",
                method="OPTIONS",
            )
        ),
    ),
    WireCase(
        "gw.cors.simple",
        "Simple requests from an allowed origin, another origin and a non-ASCII one.",
        (
            *exchange(get(PING, f"Origin: {CONSOLE}")),
            *exchange(get("/nope", f"Origin: {CONSOLE}")),
            *exchange(get(PING, "Origin: http://elsewhere.example")),
            *exchange(get(PING, "Origin: http://\xe9.example")),
        ),
    ),
    WireCase(
        "gw.cors.duplicate_origin",
        "With two Origin headers the first one decides.",
        (
            *exchange(
                get(PING, f"Origin: {CONSOLE}", "Origin: http://elsewhere.example")
            ),
            *exchange(
                get(PING, "Origin: http://elsewhere.example", f"Origin: {CONSOLE}")
            ),
        ),
    ),
    WireCase(
        "gw.cors.all_origins",
        "ALLOW_ALL_ORIGINS: a preflight and simple requests echo the origin.",
        (
            *exchange(
                get(
                    PING,
                    "Origin: http://elsewhere.example",
                    "Access-Control-Request-Method: GET",
                    method="OPTIONS",
                )
            ),
            *exchange(get(PING, "Origin: http://elsewhere.example")),
            *exchange(get("/nope", "Origin: http://\xe9.example")),
        ),
        env=ALL_ORIGINS,
    ),
    # --- Access log ------------------------------------------------------------
    WireCase(
        "gw.logs.access_redaction",
        "LiteLLM's filter on uvicorn.access redacts credentials in the target.",
        (
            *exchange(get("/nope?apikey=placeholder-value&page=2")),
            *exchange(get("/nope?key=placeholder-value")),
            *exchange(get("/nope?k%65y=placeholder-value")),
            *exchange(get("/nope?refresh_token=placeholder&ok=1")),
            *exchange(get("/nope/password=placeholder-value")),
            *exchange(get("/nope?sig=placeholder%2Bvalue")),
            *exchange(get("/nope?page=1&key=short")),
        ),
    ),
    WireCase(
        "gw.logs.access_long_target",
        "A long target is cut back to a whole query parameter before scanning.",
        (
            (
                "send",
                "GET /nope?a=",
                Repeat("b", 600),
                "&api-key=placeholder-value HTTP/1.1\r\nHost: g\r\n\r\n",
            ),
            ("read", 1.0),
            (
                "send",
                "GET /nope?a=",
                Repeat("b", 300),
                "&api-key=placeholder-value&c=",
                Repeat("d", 300),
                " HTTP/1.1\r\nHost: g\r\n\r\n",
            ),
            ("read", 1.0),
            ("send", "GET /", Repeat("p", 700), " HTTP/1.1\r\nHost: g\r\n\r\n"),
            ("read", 1.0),
        ),
    ),
    WireCase(
        "gw.logs.access_disabled_paths",
        "LITELLM_DISABLE_ACCESS_LOG_PATHS drops access records by path.",
        (
            *exchange(get("/nope?x=1")),
            *exchange(get("/nope/")),
            *exchange(get("/other")),
        ),
        env={"LITELLM_DISABLE_ACCESS_LOG_PATHS": " /nope , /missing"},
    ),
    WireCase(
        "gw.logs.access_redaction_off",
        "LITELLM_DISABLE_REDACT_SECRETS=true logs the target as received.",
        exchange(get("/nope?apikey=placeholder-value")),
        env={"LITELLM_DISABLE_REDACT_SECRETS": "true"},
    ),
    # --- Proxy headers and HSTS ------------------------------------------------
    WireCase(
        "gw.proxy.trusted_proto",
        "From the trusted loopback peer X-Forwarded-Proto sets the scheme.",
        (
            *exchange(get(PING + "/", "X-Forwarded-Proto: https")),
            *exchange(get(PING + "/", "X-Forwarded-Proto: HTTPS")),
            *exchange(get(PING + "/", "X-Forwarded-Proto: https, http")),
            *exchange(get(PING + "/", "X-Forwarded-Proto:  https ")),
            *exchange(get(PING + "/", "X-Forwarded-Proto: wss")),
        ),
    ),
    WireCase(
        "gw.proxy.repeated_proto",
        "Two X-Forwarded-Proto headers: the proxy takes the last, HSTS the first.",
        (
            *exchange(
                get(PING + "/", "X-Forwarded-Proto: http", "X-Forwarded-Proto: https")
            ),
            *exchange(
                get(PING + "/", "X-Forwarded-Proto: https", "X-Forwarded-Proto: http")
            ),
        ),
    ),
    WireCase(
        "gw.proxy.forwarded_for",
        "X-Forwarded-For from the trusted peer becomes the logged client.",
        (
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7")),
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7, 127.0.0.1")),
            *exchange(get(PING, "X-Forwarded-For: 198.51.100.2:4000")),
            *exchange(get(PING, "X-Forwarded-For: [2001:db8::1]:4000")),
            *exchange(
                get(
                    PING,
                    "X-Forwarded-For: 203.0.113.7",
                    "X-Forwarded-For: 198.51.100.9",
                )
            ),
            *exchange(get(PING, "X-Forwarded-For: not-an-ip")),
        ),
    ),
    WireCase(
        "gw.proxy.untrusted_peer",
        "When the peer is not trusted the headers change nothing but HSTS.",
        (
            *exchange(get(PING + "/", "X-Forwarded-Proto: https")),
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7")),
        ),
        env=UNTRUSTED,
    ),
    WireCase(
        "gw.proxy.trust_everyone",
        "FORWARDED_ALLOW_IPS=*: the first X-Forwarded-For entry is the client.",
        (
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7, 198.51.100.2")),
            *exchange(get(PING + "/", "X-Forwarded-Proto: https")),
        ),
        env={"FORWARDED_ALLOW_IPS": "*"},
    ),
    WireCase(
        "gw.proxy.trusted_networks",
        "Networks, strict network parsing, and literals in FORWARDED_ALLOW_IPS.",
        (
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7, 10.1.2.3")),
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7, 172.16.0.1")),
            *exchange(get(PING, "X-Forwarded-For: 203.0.113.7, proxy.internal")),
            *exchange(get(PING + "/", "X-Forwarded-Proto: https")),
        ),
        env={
            "FORWARDED_ALLOW_IPS": "127.0.0.0/8, 10.0.0.0/8, 172.16.0.1/12, proxy.internal"
        },
    ),
    WireCase(
        "gw.hsts.disabled",
        "With HSTS off no request gets the header.",
        exchange(get(PING, "X-Forwarded-Proto: https")),
        env={"HSTS_ENABLED": "false"},
    ),
    WireCase(
        "gw.hsts.options",
        "HSTS options shape the header value on a preflight and a 404.",
        (
            *exchange(
                get(
                    PING,
                    "X-Forwarded-Proto: https",
                    f"Origin: {CONSOLE}",
                    "Access-Control-Request-Method: GET",
                    method="OPTIONS",
                )
            ),
            *exchange(get("/nope", "X-Forwarded-Proto: https")),
        ),
        env={
            "HSTS_MAX_AGE": "63072000",
            "HSTS_INCLUDE_SUBDOMAINS": "true",
            "HSTS_PRELOAD": "true",
        },
    ),
)
