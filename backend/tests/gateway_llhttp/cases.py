"""Inputs for the llhttp corpus: what httptools is fed, and how.

uvicorn parses requests with httptools 0.8.0, which wraps llhttp 9.4.1. The
Rust gateway parses with a port of the same two layers
(``rust/crates/gateway-llhttp``). Each input below is fed to a real
``httptools.HttpRequestParser`` and every callback and ``feed_data`` outcome
is recorded; the Rust crate replays the same feeds and must produce the
same record.

Groups:

- ``wire``: the bytes of every wire-corpus case, one input per connection;
- ``handmade``: framing, versions, methods, line endings and the headers
  llhttp treats specially;
- ``bytes``: every byte value at each position class of a request;
- ``mutants``: seeded random edits of the handmade inputs;
- ``urls``: inputs for ``httptools.parse_url``.

Each parser input is fed whole, then split at every position (sampled for
long inputs), then one byte at a time, so state carried between
``feed_data`` calls is covered. Some runs make a callback raise, which is
how uvicorn turns a bad URL into a 400.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass

from ..gateway_wire.cases import CASES as WIRE_CASES
from ..gateway_wire.cases import Repeat

#: The callbacks uvicorn defines, in the order a request calls them.
CALLBACKS = (
    "message_begin",
    "url",
    "header",
    "headers_complete",
    "body",
    "message_complete",
)


@dataclass(frozen=True)
class Run:
    """One way of feeding an input.

    Attributes:
        cuts: Offsets to split the input at; ``None`` feeds one byte at a
            time.
        lenient: Whether ``lenient_data_after_close`` is on, as uvicorn sets.
        raise_on: A callback name and the occurrence (from 1) to raise at.
    """

    cuts: tuple[int, ...] | None = ()
    lenient: bool = True
    raise_on: tuple[str, int] | None = None


def _req(head: str, body: str = "") -> str:
    return head + "\r\n\r\n" + body


HANDMADE: dict[str, str] = {
    "get": _req("GET /api/v1/ping HTTP/1.1\r\nHost: g"),
    "get_query_fragment": _req("GET /a/b?c=d&e#frag HTTP/1.1\r\nHost: g"),
    "absolute_form": _req("GET http://u:p@example.com:8080/x?y HTTP/1.1"),
    "absolute_https": _req("GET https://example.com/api/v1/ping/ HTTP/1.1"),
    "asterisk": _req("OPTIONS * HTTP/1.1"),
    "authority_connect": _req("CONNECT example.com:443 HTTP/1.1\r\nHost: g"),
    "origin_connect": _req("CONNECT /api/v1/ping HTTP/1.1\r\nHost: g"),
    "http10": _req("GET / HTTP/1.0"),
    "http10_keep_alive": _req("GET / HTTP/1.0\r\nConnection: keep-alive"),
    "http09": "GET /\r\n\r\n",
    "http09_lf": "GET /\n",
    "http2_line": _req("GET / HTTP/2.0"),
    "http12": _req("GET / HTTP/1.2"),
    "http_major_9": _req("GET / HTTP/9.9"),
    "preface": "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
    "rtsp_version": _req("GET / RTSP/1.0"),
    "rtsp_method": _req("DESCRIBE / RTSP/1.0"),
    "ice": _req("SOURCE / ICE/1.0"),
    "lowercase_method": _req("get / HTTP/1.1"),
    "unknown_method": _req("FOO / HTTP/1.1"),
    "query_method": _req("QUERY / HTTP/1.1\r\nContent-Length: 2", "{}"),
    "msearch": _req("M-SEARCH * HTTP/1.1"),
    "content_length": _req("POST /p HTTP/1.1\r\nContent-Length: 5", "hello"),
    "content_length_zero": _req("POST /p HTTP/1.1\r\nContent-Length: 0"),
    "content_length_twice_same": _req(
        "POST /p HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 1", "x"
    ),
    "content_length_twice": _req(
        "POST /p HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2", "xx"
    ),
    "content_length_list": _req("POST /p HTTP/1.1\r\nContent-Length: 1, 1", "x"),
    "content_length_bad": _req("POST /p HTTP/1.1\r\nContent-Length: x"),
    "content_length_space": _req("POST /p HTTP/1.1\r\nContent-Length: 1 2"),
    "content_length_huge": _req(
        "POST /p HTTP/1.1\r\nContent-Length: 99999999999999999999"
    ),
    "content_length_max": _req(
        "POST /p HTTP/1.1\r\nContent-Length: 18446744073709551615"
    ),
    "content_length_negative": _req("POST /p HTTP/1.1\r\nContent-Length: -1"),
    "content_length_empty": _req("POST /p HTTP/1.1\r\nContent-Length:"),
    "content_length_padded": _req("POST /p HTTP/1.1\r\nContent-Length:  3  ", "abc"),
    "chunked": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked", "5\r\nhello\r\n0\r\n\r\n"
    ),
    "chunked_multi": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked",
        "3\r\nabc\r\nA\r\n0123456789\r\n0\r\n\r\n",
    ),
    "chunked_extensions": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked",
        '3;a=b;c="d;e"\r\nabc\r\n0;x\r\n\r\n',
    ),
    "chunked_trailers": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked",
        "3\r\nabc\r\n0\r\nX-Trailer: t\r\n\r\n",
    ),
    "chunked_size_overflow": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked",
        "FFFFFFFFFFFFFFFFF\r\n",
    ),
    "chunked_bad_size": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked", "g\r\nx\r\n0\r\n\r\n"
    ),
    "chunked_space_after_size": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked", "3 \r\nabc\r\n0\r\n\r\n"
    ),
    "chunked_missing_crlf": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked", "3\r\nabcX0\r\n\r\n"
    ),
    "chunked_uppercase": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: CHUNKED", "0\r\n\r\n"
    ),
    "chunked_and_length": _req(
        "POST /p HTTP/1.1\r\nContent-Length: 3\r\nTransfer-Encoding: chunked",
        "0\r\n\r\n",
    ),
    "length_and_chunked": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked\r\nContent-Length: 3",
        "0\r\n\r\n",
    ),
    "te_gzip": _req("POST /p HTTP/1.1\r\nTransfer-Encoding: gzip", "abc"),
    "te_gzip_chunked": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: gzip, chunked", "0\r\n\r\n"
    ),
    "te_chunked_gzip": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: chunked, gzip", "0\r\n\r\n"
    ),
    "te_twice": _req(
        "POST /p HTTP/1.1\r\nTransfer-Encoding: gzip\r\nTransfer-Encoding: chunked",
        "0\r\n\r\n",
    ),
    "te_empty": _req("POST /p HTTP/1.1\r\nTransfer-Encoding:"),
    "te_http10": _req("POST /p HTTP/1.0\r\nTransfer-Encoding: chunked", "0\r\n\r\n"),
    "connection_close": _req("GET / HTTP/1.1\r\nConnection: close"),
    "connection_close_caps": _req("GET / HTTP/1.1\r\nConnection: Close"),
    "connection_list": _req("GET / HTTP/1.1\r\nConnection: keep-alive, close"),
    "connection_tab": _req("GET / HTTP/1.1\r\nConnection: keep-alive,\tclose"),
    "connection_upgrade": _req(
        "GET / HTTP/1.1\r\nConnection: Upgrade\r\nUpgrade: websocket"
    ),
    "upgrade_with_body": _req(
        "POST / HTTP/1.1\r\nConnection: upgrade\r\nUpgrade: h2c\r\nContent-Length: 3",
        "abc",
    ),
    "upgrade_then_data": _req(
        "GET / HTTP/1.1\r\nConnection: upgrade\r\nUpgrade: websocket", "\x81\x00"
    ),
    "upgrade_without_connection": _req("GET / HTTP/1.1\r\nUpgrade: h2c"),
    "expect": _req(
        "POST /p HTTP/1.1\r\nExpect: 100-continue\r\nContent-Length: 3", "abc"
    ),
    "obs_fold": _req("GET / HTTP/1.1\r\nX-A: one\r\n two"),
    "header_no_colon": _req("GET / HTTP/1.1\r\nX-A"),
    "header_space_before_colon": _req("GET / HTTP/1.1\r\nX-A : b"),
    "header_empty_name": _req("GET / HTTP/1.1\r\n: b"),
    "header_empty_value": _req("GET / HTTP/1.1\r\nX-A:"),
    "header_tabs": _req("GET / HTTP/1.1\r\nX-A:\tb\tc\t"),
    "header_obs_text": _req("GET / HTTP/1.1\r\nX-A: caf\xe9"),
    "header_del": _req("GET / HTTP/1.1\r\nX-A: a\x7fb"),
    "header_nul": _req("GET / HTTP/1.1\r\nX-A: a\x00b"),
    "header_many": _req(
        "GET / HTTP/1.1" + "".join(f"\r\nX-{i}: {i}" for i in range(40))
    ),
    "lf_only": "GET / HTTP/1.1\nHost: g\n\n",
    "cr_only": "GET / HTTP/1.1\rHost: g\r\r",
    "cr_in_value": _req("GET / HTTP/1.1\r\nX-A: a\rb"),
    "lf_in_value": "GET / HTTP/1.1\r\nX-A: a\nb\r\n\r\n",
    "space_in_target": _req("GET /a b HTTP/1.1"),
    "two_spaces": _req("GET  / HTTP/1.1"),
    "tab_separator": _req("GET\t/ HTTP/1.1"),
    "non_ascii_target": _req("GET /p\xe9ng HTTP/1.1"),
    "control_in_target": _req("GET /a\x01b HTTP/1.1"),
    "pipelined": _req("GET /a HTTP/1.1") + _req("GET /b HTTP/1.1"),
    "pipelined_bodies": _req("POST /a HTTP/1.1\r\nContent-Length: 1", "x")
    + _req("POST /b HTTP/1.1\r\nTransfer-Encoding: chunked", "1\r\ny\r\n0\r\n\r\n")
    + _req("GET /c HTTP/1.1"),
    "close_then_more": _req("GET /a HTTP/1.1\r\nConnection: close")
    + _req("GET /b HTTP/1.1"),
    "http10_then_more": _req("GET /a HTTP/1.0") + _req("GET /b HTTP/1.1"),
    "leading_crlf": "\r\n" + _req("GET / HTTP/1.1"),
    "incomplete_head": "GET / HTTP/1.1\r\nHost: g",
    "incomplete_body": _req("POST /p HTTP/1.1\r\nContent-Length: 10", "abc"),
    "garbage": "GARBAGE\r\n\r\n",
    "empty_line": "\r\n\r\n",
    "binary": "\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03",
}

#: Requests with one byte varied over 0-255 (``{}`` marks the byte).
BYTE_TEMPLATES: dict[str, str] = {
    "method": _req("{}ET / HTTP/1.1"),
    "method_end": _req("GE{} / HTTP/1.1"),
    "target_start": _req("GET {} HTTP/1.1"),
    "path": _req("GET /a{}b HTTP/1.1"),
    "query": _req("GET /a?b{}c HTTP/1.1"),
    "fragment": _req("GET /a#b{}c HTTP/1.1"),
    "protocol": _req("GET / {}TTP/1.1"),
    "version": _req("GET / HTTP/1.{}"),
    "line_end": "GET / HTTP/1.1{}\n\r\n",
    "header_name": _req("GET / HTTP/1.1\r\nX{}A: b"),
    "header_value": _req("GET / HTTP/1.1\r\nX-A: b{}c"),
    "header_value_start": _req("GET / HTTP/1.1\r\nX-A:{}b"),
    "content_length": _req("POST / HTTP/1.1\r\nContent-Length: 1{}", "xx"),
    "chunk_size": _req(
        "POST / HTTP/1.1\r\nTransfer-Encoding: chunked", "1{}\r\nz\r\n0\r\n\r\n"
    ),
    "chunk_extension": _req(
        "POST / HTTP/1.1\r\nTransfer-Encoding: chunked", "1;a{}b=c\r\nz\r\n0\r\n\r\n"
    ),
    "after_message": _req("GET / HTTP/1.1") + "{}",
}

#: Bytes the mutants draw from: framing characters and a few others.
MUTATION_BYTES = b"\r\n \t:;,=/?#%-.0123456789aAzZ\x00\x7f\x80\xff"

URLS: tuple[str, ...] = (
    "/",
    "*",
    "/api/v1/ping",
    "/a/b?c=d#e",
    "/a?b?c#d#e",
    "/a#b?c",
    "//a//b",
    "/%2F%ff",
    "http://example.com",
    "http://example.com/",
    "http://example.com:8080/x?y#z",
    "https://u:p@example.com/x",
    "http://u@p@example.com/",
    "http://@example.com/",
    "http://[::1]:80/x",
    "http://[fe80::1%25eth0]/x",
    "http://[::1",
    "http://example.com:65535/",
    "http://example.com:65536/",
    "http://example.com:/",
    "http://exa_mple.com/",
    "http:///x",
    "http:/x",
    "example.com:443",
    "a",
    "?x",
    "#x",
    "",
    " /",
    "/a b",
    "/a\tb",
    "HTTP://EXAMPLE.COM/X",
)

#: URL templates with one byte varied over 0-255.
URL_TEMPLATES: dict[str, str] = {
    "first": "{}a",
    "path": "/a{}b",
    "query": "/a?b{}c",
    "fragment": "/a#b{}c",
    "schema": "h{}tp://e.com/",
    "host": "http://e{}x.com/",
    "port": "http://e.com:8{}/",
    "userinfo": "http://u{}v@e.com/",
    "ipv6": "http://[::{}1]/",
}


@dataclass(frozen=True)
class ParserCase:
    """An input and the ways it is fed."""

    id: str
    data: bytes
    runs: tuple[Run, ...]


def _bytes(text: str) -> bytes:
    return text.encode("latin-1")


def _split_runs(data: bytes) -> tuple[Run, ...]:
    """Whole, every split point (sampled past 600 bytes), byte by byte."""
    if len(data) <= 600:
        points = range(1, len(data))
    else:
        step = max(1, len(data) // 64)
        points = range(1, len(data), step)
    runs = [Run(), *(Run(cuts=(point,)) for point in points)]
    if len(data) <= 4096:
        runs.append(Run(cuts=None))
    return tuple(runs)


def _wire_inputs() -> Iterator[tuple[str, bytes]]:
    for case in WIRE_CASES:
        connection = 0
        data = bytearray()
        for step in case.steps:
            if step[0] == "send":
                for part in step[1:]:
                    if isinstance(part, Repeat):
                        data += part.text.encode("latin-1") * part.times
                    else:
                        assert isinstance(part, str)
                        data += part.encode("latin-1")
            elif step[0] == "connect":
                if data:
                    yield f"{case.id}.{connection}", bytes(data)
                connection += 1
                data = bytearray()
        if data:
            yield f"{case.id}.{connection}", bytes(data)


def wire_cases() -> list[ParserCase]:
    """Every connection of every wire case."""
    return [ParserCase(name, data, _split_runs(data)) for name, data in _wire_inputs()]


def handmade_cases() -> list[ParserCase]:
    """The handmade inputs: split runs, raising callbacks and strict mode."""
    cases = []
    for name, text in HANDMADE.items():
        data = _bytes(text)
        runs = list(_split_runs(data))
        runs += [Run(raise_on=(callback, 1)) for callback in CALLBACKS]
        runs += [Run(raise_on=("header", 2)), Run(raise_on=("url", 1), cuts=(6,))]
        runs.append(Run(lenient=False))
        cases.append(ParserCase(name, data, tuple(runs)))
    return cases


def byte_cases() -> list[ParserCase]:
    """Each template with each byte value, fed whole."""
    return [
        ParserCase(
            f"{name}.{value:02x}",
            _bytes(template).replace(b"{}", bytes([value])),
            (Run(),),
        )
        for name, template in BYTE_TEMPLATES.items()
        for value in range(256)
    ]


def mutant_cases(count: int = 3000, seed: int = 20261220) -> list[ParserCase]:
    """Seeded insertions, deletions and replacements in the handmade inputs."""
    rng = random.Random(seed)
    bases = [_bytes(text) for text in HANDMADE.values()]
    cases = []
    for index in range(count):
        data = bytearray(rng.choice(bases))
        for _ in range(rng.randint(1, 4)):
            position = rng.randrange(len(data) + 1)
            action = rng.randrange(3)
            byte = rng.choice(MUTATION_BYTES)
            if action == 0 or not data:
                data.insert(position, byte)
            elif action == 1 and position < len(data):
                del data[position]
            elif position < len(data):
                data[position] = byte
        runs = [Run(), Run(cuts=(rng.randrange(1, len(data) + 1),))]
        if index % 6 == 0:
            runs.append(Run(cuts=None))
        cases.append(ParserCase(f"m{index:04d}", bytes(data), tuple(runs)))
    return cases


def url_inputs() -> list[tuple[str, bytes]]:
    """``parse_url`` inputs: the list, each template with each byte, and
    the length limit."""
    inputs = [(f"u{index:02d}", _bytes(url)) for index, url in enumerate(URLS)]
    for name, template in URL_TEMPLATES.items():
        for value in range(256):
            inputs.append(
                (f"{name}.{value:02x}", _bytes(template).replace(b"{}", bytes([value])))
            )
    inputs.append(("max_length", b"/" + b"a" * 65534))
    inputs.append(("over_length", b"/" + b"a" * 65535))
    return inputs
