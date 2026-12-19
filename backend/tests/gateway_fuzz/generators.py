"""Seeded generators that bias random input toward the cases that break ports.

Every generator draws from ``random.Random`` seeded by the target's name, so
re-recording produces the same inputs and a re-run of the recorder gives
byte-identical fixtures. Inputs are chosen to stress what a port reimplements:
Python's string semantics (``strip`` and ``splitlines`` character classes,
negative slice indexes, code-point lengths), regex lookaheads and ``\\b`` on
non-ASCII text, and SSE line handling.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Optional

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SIZES = {
    "sanitize_header": 1500,
    "scrub": 1500,
    "detail_extraction": 1500,
    "recorded": 1500,
    "retry_delay": 1000,
    "sse_wire": 1200,
}


def rng(target: str) -> random.Random:
    """The generator for one target; the name is the seed."""
    return random.Random(f"gateway-fuzz:{target}")


# --- header sanitizer -------------------------------------------------------

_HEADER_PIECES = [
    "a", "Model", "gpt-4o", " ", "-", "_", ":", "\n", "\r", "\r\n", "\t", "\x00",
    "\x07", "\x1b", "\x1c", "\x1d", "\x1e", "\x1f", "\x7f", "\x80", "\x85", "\xa0",
    "é", "ñ", "ß", "\u0301", "\u200b", "\u2028", "\u2029", "\u202e", "\ufeff",
    "日本語", "😀", "\U0001f1fa\U0001f1f8", "İ", "ǅ",
]  # fmt: skip
_MAX_LENS = [0, 1, 2, 3, 4, 5, 6, 10, 16, 64, 256]


def sanitize_header(r: random.Random) -> dict[str, Any]:
    """One string and an optional cap for ``_sanitize_header_value``."""
    pieces = [r.choice(_HEADER_PIECES) for _ in range(r.randint(0, 24))]
    if r.random() < 0.04:
        pieces.append(r.choice(_HEADER_PIECES) * r.randint(120, 300))
    r.shuffle(pieces)
    max_len: Optional[int] = None if r.random() < 0.55 else r.choice(_MAX_LENS)
    return {"value": "".join(pieces), "max_len": max_len}


# --- scrubber ---------------------------------------------------------------

_ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
#: Characters where Python's ``re`` and the Rust ``regex`` crate disagree:
#: whitespace only Python counts, word characters only one side counts.
_EXOTIC = [
    "\x1c", "\x1f", "\x85", "\u2003", "\u3000",
    "\u00b2", "\u00bd", "\u0663", "\u0301", "\u0345", "\u200d", "\u203f",
    "\u24b6", "\u05b0",
]  # fmt: skip
_TOKCH = _ALNUM + "_-"


def _run(r: random.Random, alphabet: str, lo: int, hi: int) -> str:
    return "".join(r.choice(alphabet) for _ in range(r.randint(lo, hi)))


def _token(r: random.Random) -> str:
    token = _plain_token(r)
    roll = r.random()
    if roll < 0.12:
        return r.choice(_EXOTIC) + token
    if roll < 0.2:
        return token + r.choice(_EXOTIC)
    return token


def _plain_token(r: random.Random) -> str:
    kind = r.randrange(9)
    if kind == 0:
        return "github_pat_" + _run(r, _ALNUM + "_", 18, 23)
    if kind == 1:
        return "gh" + r.choice("pousrx") + "_" + _run(r, _ALNUM, 18, 23)
    if kind == 2:
        return "glpat-" + _run(r, _TOKCH, 14, 19)
    if kind == 3:
        return (
            "gl"
            + r.choice(["ptt", "rt", "soat", "ft", "imt", "agent", "xx"])
            + "-"
            + _run(r, _TOKCH, 14, 19)
        )
    if kind == 4:
        return "AIza" + _run(r, _TOKCH, 33, 37)
    if kind == 5:
        return "sk-ant-" + _run(r, _TOKCH, 14, 19)
    if kind == 6:
        return "sk-" + _run(r, _TOKCH, 18, 23)
    if kind == 7:
        return "preloop_" + _run(r, _TOKCH, 14, 19)
    return r.choice(["sk-", "ghp_", "AIza", "glpat-", "preloop_"]) + _run(
        r, _TOKCH, 0, 12
    )


_PLACEHOLDERS = [
    "$TOKEN", "${API_KEY}", "{{ secret }}", "{token}", "%(password)s", "%s",
    "<password>", "[REDACTED]", "***REDACTED***", "$1x", "${bad", "{{}}",
]  # fmt: skip
_USERS = [
    "git", "oauth2", "GitLab-CI-Token", "x-access-token", "token", "user", "Username",
    "alice", "bob_1", "x-oauth-basic",
]  # fmt: skip
_HOSTS = ["example.com", "host:8080", "h", "a.b.c/path?x=1", "[::1]/x", "ex.com@y"]


def _url(r: random.Random) -> str:
    scheme = r.choice(
        [
            "https://",
            "http://",
            "postgres+psycopg://",
            "s3://",
            "a1+b.c-d://",
            "1http://",
        ]
    )
    user = r.choice(_USERS + [_token(r), _run(r, _ALNUM, 1, 20), "é日"])
    if r.random() < 0.6:
        password = r.choice(
            _PLACEHOLDERS + [_run(r, _ALNUM + "!#$%^&*()", 1, 30), _token(r)]
        )
        return f"{scheme}{user}:{password}@{r.choice(_HOSTS)}"
    return f"{scheme}{user}@{r.choice(_HOSTS)}"


def _query(r: random.Random) -> str:
    param = r.choice(
        [
            "key",
            "KEY",
            "Api_Key",
            "api_key",
            "access_token",
            "ACCESS_TOKEN",
            "keys",
            "monkey",
            "token",
            "ap\u0131_key",
            "AP\u0130_KEY",
            "\u212aey",
            "acce\u017f\u017f_token",
        ]
    )
    value = r.choice(
        [_token(r), _run(r, _ALNUM, 1, 30), "[REDACTED]", "a'b", 'q"r', "<x>", "é"]
    )
    sep = r.choice("?&")
    tail = r.choice(["", "&z=1", " tail", '"', "\\n"])
    return f"{sep}{param}={value}{tail}"


def _header(r: random.Random) -> str:
    kind = r.randrange(5)
    secret = r.choice(
        [
            _token(r),
            _run(r, _ALNUM, 1, 25),
            "[REDACTED]",
            "***REDACTED***",
            '"quoted"',
            "é",
        ]
    )
    gap = r.choice(["", " ", "  ", "\t", " \u00a0", "\x1c", "\x85", " \u2003"])
    if kind == 0:
        scheme = r.choice(
            ["Bearer", "bearer", "Token", "token", "Basic", "BASIC", "Digest", "bEARER"]
        )
        name = r.choice(
            ["Authorization", "authorization", "AUTHORIZATION", "Proxy-Authorization"]
        )
        return f"{name}:{gap}{scheme} {secret}"
    if kind == 1:
        return f"PRIVATE-TOKEN:{gap}{secret}"
    if kind == 2:
        return f"{r.choice(['X-Gitlab-Token', 'x-gitlab-token', 'X-GITLAB-TOKEN'])}:{gap}{secret}"
    if kind == 3:
        return f"{r.choice(['Private-Token', 'private-token'])}:{gap}{secret}"
    return f"Authorization:{gap}{secret}"


_GLUE = [
    " ",
    "",
    "\n",
    ", ",
    "=",
    '"',
    "'",
    "/",
    "-",
    "_",
    " token ",
    "\t",
    "é",
    "日本",
    "\u00a0",
    "\u2028",
    "\x1c",
    "\x85",
    "\u00b2",
    "\u0301",
    "(",
    ")",
    ".",
    ":",
]
_WORDS = ["curl", "export", "echo", "error:", "failed", "git clone", "-H", "$ ", "> "]


def scrub(r: random.Random) -> dict[str, Any]:
    """One text for ``scrub_secrets``."""
    parts: list[str] = []
    for _ in range(r.randint(1, 6)):
        parts.append(
            r.choice(
                [
                    _token,
                    _token,
                    _url,
                    _query,
                    _header,
                    lambda q: q.choice(_WORDS),
                    lambda q: _run(q, _ALNUM + _GLUE_STR, 0, 40),
                ]
            )(r)
        )
    text = ""
    for part in parts:
        text += part + r.choice(_GLUE)
    if r.random() < 0.05:
        text = ""
    return {"text": text}


_GLUE_STR = "-_é日 \n"


# --- error detail ----------------------------------------------------------

_PREFIXES = [
    "",
    "",
    "litellm.BadRequestError: ",
    "litellm.RateLimitError: ",
    "litellm.exceptions.APIError: ",
    "litellm.Foo\u0301Error: ",
    "litellm.\u00b2Error: ",
    "litellm.Foo\x1cError: ",
    "litellm.FooError:\x1c",
    "Error code: 400 - ",
]
_MARKERS = [
    "", "OpenAIException - ", "AzureException - ", "OpenrouterException-", "Exception - ",
    "VertexAIException - ", "AnthropicException -", "DeepseekException - ", "BedrockException - ",
    "OpenAIException-", "openaiexception - ", "XException -  ",
    "OpenAIException\x1c-\x1c", "OpenAIException\x85- ", "Open\u00b2Exception - ",
]  # fmt: skip
_TEXTS = [
    "Quota exceeded",
    "bad deployment",
    "No endpoints found",
    "",
    " ",
    "x" * 40,
    "é日本😀",
    "z" * 450,
    "multi\nline",
    "a" * 200,
    "null",
    "None",
]


def _json_leaf(r: random.Random) -> Any:
    return r.choice(
        [
            None,
            True,
            0,
            429,
            1.5,
            float("inf"),
            float("-inf"),
            float("nan"),
            1e16,
            1e-5,
            -0.0,
            5e-324,
            10**25,
            "\u00a0\u200b\x7f",
            "429",
            "insufficient_quota",
            [],
            ["x"],
            {},
            {"k": "v"},
            "é",
            "",
            "  ",
            "t" * 100,
            "e" * 79,
        ]
    )


def _body(r: random.Random) -> str:
    kind = r.randrange(9)
    msg = r.choice(_TEXTS)
    if kind == 0:
        err = {"message": msg}
        for key in ("type", "code", "status", "param"):
            if r.random() < 0.5:
                err[key] = _json_leaf(r)
        doc: Any = {"error": err}
    elif kind == 1:
        doc = {"message": msg, "type": _json_leaf(r), "code": _json_leaf(r)}
    elif kind == 2:
        doc = {"error": msg}
    elif kind == 3:
        doc = {"error": {"error": {"message": msg}}}
    elif kind == 4:
        doc = [{"error": {"message": msg}}]
    elif kind == 5:
        return msg
    elif kind == 6:
        doc = {
            "detail": msg,
            "error": {"message": r.choice(_TEXTS), "metadata": {"raw": _json_leaf(r)}},
        }
    elif kind == 7:
        doc = {"error": {"message": msg, "type": "x"}}
        text = json.dumps(doc)
        return text[: r.randint(1, len(text))]
    else:
        names = [
            r.choice(
                [
                    "openai", "azure", "p" * 70, "é" * 30, 3, None, ["n"], {"a": 1}, "",
                    1e16, 1e-5, 0.1, -0.0, 10**25, float("inf"), float("nan"),
                    ["\u00a0"], {"\u2028": 1.0}, "it's", 'say "hi"',
                ]
            )
            for _ in range(r.randint(0, 5))
        ]
        doc = {"error": {"message": msg, "metadata": {"requested_providers": names}}}
    return json.dumps(doc, ensure_ascii=r.random() < 0.5)


def detail_extraction(r: random.Random) -> dict[str, Any]:
    """One raw exception message for ``extract_upstream_error_detail``."""
    pad = r.choice(
        [
            "",
            "",
            " ",
            "\n",
            "\t ",
            "\x1c",
            "\x1f ",
            "\x85",
            "\xa0",
            "\u2003",
            "\ufeff",
            "\u200b",
        ]
    )
    raw = pad + r.choice(_PREFIXES) + r.choice(_MARKERS) + _body(r) + pad
    return {"raw": raw}


# --- recorded rows ----------------------------------------------------------


def _fragments() -> list[str]:
    seen: list[str] = []
    for name in ("recorded", "terminal_classes", "budget_denial"):
        path = FIXTURES / "gateway_errors" / f"{name}.json"
        if not path.exists():
            continue
        for case in json.loads(path.read_text(encoding="utf-8"))["cases"]:
            detail = case.get("detail") if isinstance(case, dict) else None
            if isinstance(detail, str) and detail and detail not in seen:
                seen.append(detail)
    return seen


def recorded(r: random.Random, fragments: list[str]) -> dict[str, Any]:
    """One ``(status, detail)`` row for ``classify_recorded_error``."""
    status = r.choice(
        [
            200,
            400,
            401,
            403,
            404,
            408,
            409,
            422,
            429,
            500,
            501,
            502,
            503,
            504,
            529,
            599,
            0,
            -1,
            r.randint(100, 599),
        ]
    )
    kind = r.randrange(5)
    if kind == 0:
        detail: Optional[str] = None
    elif kind == 1:
        detail = r.choice(fragments)
    elif kind == 2:
        detail = " ".join(r.choice(fragments) for _ in range(r.randint(2, 3)))
    elif kind == 3:
        detail = r.choice(fragments)
        detail = r.choice(
            [
                detail.upper(),
                detail.lower(),
                detail.title(),
                f"  {detail}  ",
                f"x{detail}y",
                detail.replace(" ", r.choice(["\x1c", "\x85", "\u2003"])),
                detail + r.choice(["\u00b2", "\u0301", "\u0663", "\u200d"]),
                detail.replace(": ", ":" + r.choice(["\x1c", "\x85"])),
            ]
        )
    else:
        detail = r.choice(fragments)[: r.randint(0, 60)]
    return {"status_code": status, "detail": detail}


# --- retry delay -------------------------------------------------------------


def retry_delay(r: random.Random) -> dict[str, Any]:
    """Inputs for the retry delay's two extremes."""
    return {
        "attempt": r.choice([0, 0, 1, 2, 3, 5, 8, 12, 30, 60, r.randint(0, 200)]),
        "retry_after": r.choice(
            [None, None, -5, 0, 1, 2, 7, 8, 9, 60, 100000, r.randint(0, 40)]
        ),
        "base": r.choice([0.0, 0.01, 0.2, 0.5, 1.0, 2.5, 10.0]),
        "cap": r.choice([0.0, 0.5, 1.0, 8.0, 60.0]),
    }


# --- SSE wire ----------------------------------------------------------------

_SSE_DATA = [
    '{"a":1}',
    '{"choices":[{"delta":{"content":"hi"}}]}',
    "[DONE]",
    "plain text",
    "",
    " lead",
    "é日😀",
    '"str"',
    "{broken",
    "tab\there",
    "a:b",
    ":x",
]
_SSE_EVENTS = [
    "message_start",
    "ping",
    "error",
    "content_block_delta",
    "",
    " spaced",
    "é",
]


def sse_wire(r: random.Random) -> dict[str, Any]:
    """One SSE body, written with a mix of line endings and field spellings."""
    nl = r.choice(["\n", "\n", "\r\n", "mixed"])

    def eol() -> str:
        return r.choice(["\n", "\r\n"]) if nl == "mixed" else nl

    out = "\ufeff" if r.random() < 0.05 else ""
    for _ in range(r.randint(0, 6)):
        for _ in range(r.randint(0, 2)):
            if r.random() < 0.3:
                out += (
                    r.choice([": keepalive", ":", ":no space", "  : indented"]) + eol()
                )
        if r.random() < 0.6:
            out += (
                r.choice(["event: ", "event:", "event:  ", "Event: ", "event : "])
                + r.choice(_SSE_EVENTS)
                + eol()
            )
        for _ in range(r.choice([0, 1, 1, 1, 2, 3])):
            out += (
                r.choice(["data: ", "data:", "data:  ", "DATA: ", "data : ", "data"])
                + r.choice(_SSE_DATA)
                + eol()
            )
        if r.random() < 0.2:
            out += (
                r.choice(["id: 7", "retry: 1000", "retry: x", "unknown: 1", "id"])
                + eol()
            )
        if r.random() < 0.05:
            out += "lone\rcarriage" + eol()
        out += eol() * r.choice([1, 1, 1, 2])
    if r.random() < 0.3 and out:
        out = out.rstrip("\r\n")
    return {"wire": out}
