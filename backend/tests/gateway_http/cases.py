"""Input tables for the HTTP corpus. All data is synthetic (example.com)."""

from __future__ import annotations

import json
from itertools import product
from typing import Any

from .json_cases import DETAIL_JSON

PROVIDERS = ("openai", "anthropic", "gemini")
STATUSES = (400, 401, 402, 403, 404, 418, 429, 500, 503, 529)
EXAMPLE_KEY = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1"  # synthetic, shaped like a key


def _blob(message: str, **extra: Any) -> str:
    return json.dumps({"error": {"message": message, **extra}})


DETAIL_MESSAGES: list[str] = [
    "",
    "   ",
    "plain text failure",
    "  padded  ",
    "litellm.NotFoundError: model not found",
    "litellm.NotFoundError: litellm.NotFoundError: doubled prefix",
    "litellm.APIError: litellm.RateLimitError: litellm.BadRequestError: tripled",
    "litellm.Timeout: not a matching prefix",
    "litellm.APIConnectionError: OpenAIException - connection reset",
    "OpenAIException - invalid request",
    "OpenrouterException - " + _blob("No endpoints found", code=404),
    "OpenAIException-no space",
    # Python's ``\s`` and ``\w`` are wider than the ASCII sets, and differ
    # from Rust's in a few places (U+001C..U+001F, ``²``, combining marks).
    "litellm.FooError:\x1cbar",
    "litellm.FooError:\x85bar",
    "litellm.\u00b2Error: superscript is a word character",
    "litellm.Foo\u0301Error: a combining mark is not",
    "litellm.Foo\u200dError: a joiner is not",
    "litellm.Foo\u203fError: an undertie is not",
    "litellm.\u0663Error: an Arabic digit is",
    "OpenAIException\x1c-\x1cinvalid request",
    "OpenAI\u0131Exception - dotless i",
    "litellm.Foo\u0345Error: a Greek ypogegrammeni is alphabetic to Unicode only",
    "litellm.Foo\u05b0Error: a Hebrew point is too",
    "litellm.Foo\u0903Error: a Devanagari sign is too",
    "litellm.Foo\u24b6Error: a circled letter is too",
    "Exception - bare marker word",
    "litellm.BadRequestError: AzureException - " + _blob("bad deployment", type="x"),
    _blob("Quota exceeded", type="insufficient_quota", code="insufficient_quota"),
    _blob("Status instead of type", status="RESOURCE_EXHAUSTED", code="429"),
    _blob("Type wins over status", type="a_type", status="a_status"),
    _blob("Numeric code", code=429),
    _blob("Null code", code=None, type=None),
    _blob("  "),
    _blob(""),
    json.dumps({"error": "string error"}),
    json.dumps({"error": "  "}),
    json.dumps({"error": ["not", "a", "dict"]}),
    json.dumps({"message": "top-level message"}),
    json.dumps({"message": 12}),
    json.dumps({"detail": "unrecognised shape"}),
    json.dumps({"error": {"message": 5}}),
    "prefix text before the body " + _blob("lifted from after prefix"),
    "[1, 2] and then " + _blob("array before object"),
    '[{"error": {"message": "inside array"}}]',
    "{not json at all",
    "{}",
    '{"error": {}}',
    "ends with a brace {",
    "OpenrouterException - "
    + json.dumps(
        {
            "error": {
                "message": "Provider returned error",
                "metadata": {"requested_providers": ["a", "b", "c", "d"]},
            }
        }
    ),
    "OpenrouterException - "
    + json.dumps(
        {"error": {"message": "m", "metadata": {"requested_providers": ["only"]}}}
    ),
    "OpenrouterException - "
    + json.dumps({"error": {"message": "m", "metadata": {"requested_providers": []}}}),
    "OpenrouterException - "
    + json.dumps(
        {"error": {"message": "m", "metadata": {"requested_providers": "nope"}}}
    ),
    "OpenrouterException - "
    + json.dumps({"error": {"message": "m", "metadata": ["not a dict"]}}),
    "OpenrouterException - "
    + json.dumps(
        {"error": {"message": "m", "metadata": {"requested_providers": [1, 2]}}}
    ),
    "A" * 399,
    "A" * 400,
    "A" * 401,
    "B" * 400 + "tail",
    "é" * 401,
    "😀" * 399 + "😀😀",
    "😀" * 401,
    _blob("C" * 500),
    _blob("typed", type="T" * 100, code="K" * 100),
    _blob("typed", type="T" * 80, code="K" * 81),
    "L" * 200 + "Exception - body",
    "Z" * 170 + "Exception - " + _blob("long provider name"),
    f"OpenAIException - bad key {EXAMPLE_KEY} supplied",
    _blob(f"key {EXAMPLE_KEY} rejected", type="auth"),
    "GeminiException - https://example.com/v1?key=abc123def456 failed",
    "OpenAIException - " + _blob("see https://user:hunter2@example.com/x"),
    _blob("multi\nline\nmessage"),
    _blob("unicode — “quotes” and 日本語"),
    "line one\nline two",
    "\x1cfile separators\x1f",
    "\u00a0nbsp padded\u3000",
    "OpenrouterException - "
    + json.dumps(
        {
            "error": {
                "message": "m",
                "metadata": {"requested_providers": [1.5, 2.0, True, None, "it's"]},
            }
        }
    ),
    "OpenrouterException - "
    + json.dumps(
        {
            "error": {
                "message": "m",
                "metadata": {"requested_providers": [["x", 1], {"b": 2, "a": "q"}]},
            }
        }
    ),
    "OpenrouterException - "
    + json.dumps(
        {
            "error": {
                "message": "m",
                "metadata": {"requested_providers": ["a\nb\\c\u0085"]},
            }
        }
    ),
    '{"error": {"message": "raw\nnewline"}}',
    '{"error": {"message": "trailing data"}} and more {"x": 1}',
    '{"error": {"message": "dup", "message": "last wins"}}',
    '{"error": {"message": "big", "code": 123456789012345678901234567890}}',
]
DETAIL_MESSAGES += DETAIL_JSON

ORIGIN_PROVIDERS = (None, "", "openrouter", "azure")
ORIGIN_STATUSES = (400, 401, 402, 403, 404, 500)
ORIGIN_MESSAGES = (
    "Invalid key",
    "Already a sentence.",
    "Question?",
    "Exclaimed!",
    "",
    "   ",
    "  spaced  ",
    "multi\nline",
)

LABEL_TEXTS: list[Any] = [
    None,
    "",
    "plain text",
    "Upstream provider x rejected the provider credential configured for this model "
    "(HTTP 401). Provider message: Bad. This is not a rejection of your Preloop "
    "credentials.",
    "The upstream provider returned HTTP 500 for this request. Provider message: "
    "line one\nline two. This error came from the upstream provider, not from Preloop.",
    "  The upstream provider returned HTTP 404 for this request. Provider message: "
    "Gone. This error came from the upstream provider, not from Preloop.  ",
    "The upstream provider returned HTTP 99 for this request. Provider message: x.",
    "Upstream provider two words returned HTTP 500 for this request. Provider message:"
    " x. This error came from the upstream provider, not from Preloop.",
    "Upstream provider p returned HTTP 500 for this request. Provider message: "
    "a. This error came from the upstream provider, not from Preloop. extra",
    "Upstream provider p\x1cq returned HTTP 500 for this request. Provider message:"
    " x. This error came from the upstream provider, not from Preloop.",
    "Upstream provider p\x85q returned HTTP 500 for this request. Provider message:"
    " x. This error came from the upstream provider, not from Preloop.",
    "Upstream provider p\u00a0q returned HTTP 500 for this request. Provider message:"
    " x. This error came from the upstream provider, not from Preloop.",
    "The upstream provider returned HTTP 4\u0660\u0661 for this request. Provider "
    "message: x. This error came from the upstream provider, not from Preloop.",
    "The upstream provider returned HTTP \uff14\uff10\uff11 for this request. "
    "Provider message: x. This error came from the upstream provider, not from "
    "Preloop.",
    "The upstream provider returned HTTP \U00010d40\U00010d41\U00010d42 for this "
    "request. Provider message: x. This error came from the upstream provider, not "
    "from Preloop.",
]

ALERT_BODIES: list[Any] = [
    None,
    "",
    "   \n  ",
    "one short line",
    "\n\n  first real line  \nsecond line",
    "x" * 300,
    "x" * 301,
    "x" * 299 + "\nnext",
    'Traceback (most recent call last):\n  File "a.py", line 1\nValueError: boom',
    f"auth failed with {EXAMPLE_KEY}\nmore",
    "é" * 301,
    "😀" * 301,
]
ALERT_LIMITS: tuple[Any, ...] = (None, 10, 0)

#: Error descriptors. The first block is every provider by every status with no
#: origin; the rest exercise one rule each.
ERROR_CASES: list[tuple[str, dict[str, Any]]] = [
    (
        f"plain.{provider}.{status}",
        {"provider": provider, "status_code": status, "message": "m"},
    )
    for provider, status in product(PROVIDERS, STATUSES)
]
ERROR_CASES += [
    (
        "error_type.explicit",
        {
            "provider": "openai",
            "status_code": 400,
            "message": "m",
            "error_type": "custom",
        },
    ),
    (
        "error_type.empty_is_default",
        {"provider": "openai", "status_code": 429, "message": "m", "error_type": ""},
    ),
    (
        "openai.param_code",
        {
            "provider": "openai",
            "status_code": 400,
            "message": "m",
            "param": "model",
            "code": "model_not_found",
        },
    ),
    (
        "openai.provider_detail",
        {
            "provider": "openai",
            "status_code": 502,
            "message": "m",
            "provider_detail": "openrouter (requested_providers: a, b)",
        },
    ),
    (
        "openai.empty_provider_detail",
        {
            "provider": "openai",
            "status_code": 502,
            "message": "m",
            "provider_detail": "",
        },
    ),
    (
        "anthropic.ignores_param_code",
        {
            "provider": "anthropic",
            "status_code": 400,
            "message": "m",
            "param": "p",
            "code": "c",
            "provider_detail": "d",
        },
    ),
    (
        "gemini.ignores_param",
        {
            "provider": "gemini",
            "status_code": 400,
            "message": "m",
            "param": "p",
            "provider_detail": "d",
        },
    ),
]
_ORIGIN_UPSTREAM: dict[str, Any] = {
    "status_code": 429,
    "message": "Upstream provider openai returned HTTP 429.",
    "origin": "upstream",
    "upstream_provider": "openai",
    "error_class": "upstream_quota_exhausted",
    "upstream_status": 429,
    "request_id": "req-1",
}
for _provider in PROVIDERS:
    ERROR_CASES.append(
        (f"origin.upstream.{_provider}", {"provider": _provider, **_ORIGIN_UPSTREAM})
    )
    ERROR_CASES.append(
        (
            f"origin.gateway_minimal.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "origin": "gateway",
            },
        )
    )
    ERROR_CASES.append(
        (
            f"origin.gateway_code.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "origin": "gateway",
                "code": "some_code",
            },
        )
    )
    ERROR_CASES.append(
        (
            f"origin.empty_strings.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "origin": "upstream",
                "upstream_provider": "",
                "error_class": "",
                "request_id": "",
            },
        )
    )
    ERROR_CASES.append(
        (
            f"origin.status_zero.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "origin": "upstream",
                "upstream_status": 0,
            },
        )
    )
    ERROR_CASES.append(
        (
            f"origin.cause.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "origin": "gateway",
                "cause": {
                    "status": 503,
                    "message": "résumé 日本 😀",
                    "nested": {"b": 1, "a": [1, "x", None, True]},
                    "flag": False,
                    "none": None,
                },
            },
        )
    )
    ERROR_CASES.append(
        (
            f"origin.empty_cause.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "origin": "gateway",
                "cause": {},
            },
        )
    )
    ERROR_CASES.append(
        (
            f"no_origin_ignores_fields.{_provider}",
            {
                "provider": _provider,
                "status_code": 500,
                "message": "m",
                "upstream_provider": "openai",
                "request_id": "r",
                "upstream_status": 500,
            },
        )
    )
ERROR_CASES += [
    (
        "gemini.reason_from_code",
        {
            "provider": "gemini",
            "status_code": 400,
            "message": "m",
            "origin": "gateway",
            "code": "my_code",
        },
    ),
    (
        "gemini.reason_from_error_type",
        {
            "provider": "gemini",
            "status_code": 400,
            "message": "m",
            "origin": "gateway",
            "error_type": "WEIRD",
        },
    ),
    (
        "gemini.reason_category_wins",
        {
            "provider": "gemini",
            "status_code": 400,
            "message": "m",
            "origin": "gateway",
            "code": "my_code",
            "error_class": "cat",
        },
    ),
    (
        "headers.retry_after",
        {
            "provider": "openai",
            "status_code": 429,
            "message": "m",
            "retry_after_seconds": 30,
        },
    ),
    (
        "headers.retry_after_zero",
        {
            "provider": "openai",
            "status_code": 429,
            "message": "m",
            "retry_after_seconds": 0,
        },
    ),
    (
        "headers.error_class",
        {
            "provider": "openai",
            "status_code": 500,
            "message": "m",
            "error_class": "upstream_overloaded",
        },
    ),
    (
        "headers.terminal",
        {
            "provider": "openai",
            "status_code": 429,
            "message": "m",
            "terminal": True,
            "error_class": "upstream_quota_exhausted",
            "retry_after_seconds": 3600,
        },
    ),
    (
        "headers.terminal_no_class",
        {"provider": "anthropic", "status_code": 402, "message": "m", "terminal": True},
    ),
    (
        "headers.policy_refusal",
        {
            "provider": "openai",
            "status_code": 400,
            "message": "m",
            "error_class": "upstream_policy_refusal",
        },
    ),
    (
        "headers.reconnect",
        {
            "provider": "anthropic",
            "status_code": 401,
            "message": "m",
            "error_class": "claude_subscription_reconnect_required",
        },
    ),
    (
        "headers.extra_merge",
        {
            "provider": "openai",
            "status_code": 401,
            "message": "m",
            "extra_response_headers": {
                "WWW-Authenticate": "Bearer",
                "Retry-After": "5",
            },
            "retry_after_seconds": 30,
        },
    ),
    (
        "headers.extra_should_retry_kept",
        {
            "provider": "openai",
            "status_code": 500,
            "message": "m",
            "extra_response_headers": {"x-should-retry": "true"},
        },
    ),
    (
        "headers.extra_should_retry_replaced_when_terminal",
        {
            "provider": "openai",
            "status_code": 429,
            "message": "m",
            "terminal": True,
            "extra_response_headers": {"X-Should-Retry": "true", "x-other": "1"},
        },
    ),
    (
        "headers.extra_should_retry_policy",
        {
            "provider": "anthropic",
            "status_code": 400,
            "message": "m",
            "error_class": "upstream_policy_refusal",
            "extra_response_headers": {"x-should-retry": "true"},
        },
    ),
    (
        "headers.missing_refresh_token",
        {
            "provider": "anthropic",
            "status_code": 503,
            "message": "m",
            "code": "missing_refresh_token",
            "extra_response_headers": {"x-should-retry": "true"},
        },
    ),
    (
        "headers.missing_refresh_token_terminal",
        {
            "provider": "anthropic",
            "status_code": 503,
            "message": "m",
            "code": "missing_refresh_token",
            "terminal": True,
            "extra_response_headers": {"x-should-retry": "true"},
        },
    ),
    (
        "headers.missing_refresh_token_openai",
        {
            "provider": "openai",
            "status_code": 503,
            "message": "m",
            "code": "missing_refresh_token",
            "extra_response_headers": {"x-should-retry": "true"},
        },
    ),
    (
        "headers.missing_refresh_token_wrong_status",
        {
            "provider": "anthropic",
            "status_code": 502,
            "message": "m",
            "code": "missing_refresh_token",
            "extra_response_headers": {"x-should-retry": "true"},
        },
    ),
    (
        "headers.empty_extra",
        {
            "provider": "openai",
            "status_code": 500,
            "message": "m",
            "extra_response_headers": {},
        },
    ),
]

DENIAL_CASES: list[dict[str, Any]] = [
    {
        "provider": provider,
        "reason": reason,
        "message": "Model gateway budget exceeded: x",
        "reset_seconds": reset,
    }
    for provider, reason, reset in product(
        ("openai", "anthropic", "gemini", "qwen", "openrouter", ""),
        (None, "budget_limit_exceeded", "execution_budget_exceeded", "other_code"),
        (None, 0, -5, 1, 30, 7200),
    )
]
DENIAL_CASES += [
    {
        "provider": "openai",
        "reason": None,
        "message": "m",
        "reset_seconds": 10,
        "extra_response_headers": {"X-Hosted": "1", "x-should-retry": "true"},
    },
    {
        "provider": "gemini",
        "reason": "execution_budget_exceeded",
        "message": "m",
        "reset_seconds": 10,
        "extra_response_headers": {"retry-after": "1"},
    },
    {"provider": "anthropic", "reason": "", "message": "m", "reset_seconds": 12.7},
]

RERAISE_CASES: list[dict[str, Any]] = []
for _status, _code, _message in [
    (403, None, "Model gateway budget exceeded: user"),
    (403, None, "BUDGET HARD LIMIT EXCEEDED for key"),
    (403, None, "Limit for hosted model reached"),
    (403, None, "Limit for hosted models reached today"),
    (403, None, "Budget enforcement requires pricing information"),
    (403, None, "permission denied"),
    (403, "budget_limit_exceeded", "x"),
    (403, "execution_budget_exceeded", "x"),
    (403, "other", "budget exceeded"),
    (429, None, "budget exceeded"),
    (429, "budget_limit_exceeded", "x"),
    (429, "execution_budget_exceeded", "x"),
    (429, "other", "x"),
    (500, "budget_limit_exceeded", "x"),
    (401, None, "budget exceeded"),
]:
    for _provider in ("openai", "anthropic", "gemini", "qwen"):
        error: dict[str, Any] = {
            "provider": _provider if _provider != "qwen" else "openai",
            "status_code": _status,
            "message": _message,
        }
        if _code:
            error["code"] = _code
        RERAISE_CASES.append({"provider": _provider, "error": error})
RERAISE_CASES += [
    {
        "provider": "openai",
        "error": {
            "provider": "anthropic",
            "status_code": 403,
            "message": "budget exceeded",
            "retry_after_seconds": 90,
        },
    },
    {
        "provider": "gemini",
        "error": {
            "provider": "openai",
            "status_code": 403,
            "message": "budget exceeded",
            "retry_after_seconds": 90,
        },
        "budget_reset_seconds": 45,
    },
    {
        "provider": "gemini",
        "error": {
            "provider": "openai",
            "status_code": 403,
            "message": "budget exceeded",
        },
        "budget_reset_seconds": 0,
    },
    {
        "provider": "openai",
        "error": {
            "provider": "openai",
            "status_code": 403,
            "message": "",
            "code": "budget_limit_exceeded",
        },
    },
]

SANITIZE_CASES: list[tuple[str, Any]] = [
    ("", None),
    ("plain", None),
    ("a\r\nb", None),
    ("a\nb\rc", None),
    ("日本語", None),
    ("emoji 😀 end", None),
    ("café", None),
    ("tab\tkept", None),
    ("\x00\x7f\x80", None),
    ("a" * 255, None),
    ("a" * 256, None),
    ("a" * 257, None),
    ("é" * 300, None),
    ("😀" * 300, None),
    ("line\n" * 100, None),
    ("abcdefghijklmnop", 10),
    ("abcdefghij", 10),
    ("abcdefghijk", 10),
    ("abcdef", 3),
    ("abc", 3),
    ("abcd", 4),
    ("abcde", 4),
]

SCRUB_TEXTS: list[Any] = [
    None,
    "",
    "nothing to hide",
    "github_pat_" + "A1b2C3d4E5f6G7h8I9j0K1",
    "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "gho_" + "A1b2C3d4E5f6G7h8I9j0K1l2 and ghs_" + "Z9y8X7w6V5u4T3s2R1q0P9o8",
    "ghp_short",
    "glpat-" + "abcdefgh12345678xyz",
    "glrt-" + "abcdefgh12345678xyz",
    "glagent-" + "abcdefgh12345678xyz",
    "glpat-short",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p",
    "xAIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p",
    "sk-ant-" + "api03-abcdefgh12345678",
    EXAMPLE_KEY,
    "sk-short",
    "preloop_" + "abcdefgh12345678xyz",
    "preloop_short",
    "https://user:hunter2@example.com/path",
    "https://user:hunter2@example.com",
    "https://tok_1234567890@example.com/path",
    "https://git@example.com/repo.git",
    "https://x-access-token:abc123@example.com/r",
    "https://x-access-token:${TOKEN}@example.com/r",
    "https://user:{token}@example.com/r",
    "https://user:%s@example.com/r",
    "https://${TOKEN}@example.com/r",
    "https://oauth2:[REDACTED]@example.com/r",
    "https://[REDACTED]@example.com/r",
    "https://user:pw@",
    "mail me at jane@example.com about it",
    "ssh+git://deploy:s3cret@example.com:2222/x and http://a:b@h",
    "ftp://u:p1@h1/x https://u2:p2@h2/y",
    "https://a:b@c@example.com/x",
    "https://example.com/api?key=AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p",
    "https://example.com/api?foo=1&api_key=abc123&bar=2",
    "https://example.com/api?ACCESS_TOKEN=abc123",
    "https://example.com/api?sort_key=abc",
    "https://example.com/api?key=${KEY}",
    "https://example.com/api?key=[REDACTED]",
    "https://example.com/api?key=",
    "https://example.com/api?key=a&key=b",
    "Authorization: Bearer abc.def.ghi",
    "authorization: token abc123",
    "Authorization: Basic dXNlcjpwYXNz",
    "Authorization:   Bearer\tspaced",
    "Authorization: Bearer [REDACTED]",
    "Authorization: Bearer ***REDACTED***",
    "PRIVATE-TOKEN: glpat-notreally",
    "PRIVATE-TOKEN:abc",
    "X-Gitlab-Token: abc123",
    "x-gitlab-token: abc123",
    'curl -H "Authorization: Bearer abc123" https://example.com',
    "header Authorization: Bearer sk-" + "abcdefghijklmnopqrstuv",
    "two: " + EXAMPLE_KEY + " and sk-ant-" + "abcdefghijklmnop12",
    "multi\nline\nAuthorization: Bearer xyz\nend",
    "unicode ключ " + EXAMPLE_KEY + " 日本語",
    "(" + EXAMPLE_KEY + ")",
    "_" + EXAMPLE_KEY,
    "sk-" + "a" * 5000,
    "a" * 70 + "://u:p@h",
    "a" * 64 + "://u:p@h",
    "1http://u:p@h",
    "h+t.t-p://u:p@h",
    # Whitespace and word characters as Python's ``re`` sees them.
    "Authorization:\x1cBearer\x1cabc123",
    "Authorization:\x85Bearer\x85abc123",
    "Authorization:\u2003Bearer\u3000abc123",
    "Authorization: Bearer abc\x1cdef",
    "Authorization: Bearer abc\x85def",
    "PRIVATE-TOKEN:\x1cabc123",
    "x-gitlab-token:\u00a0abc123",
    "https://user:pw\x1cmore@example.com/x",
    "https://us\x1cer:pw@example.com/x",
    "https://user:pw@exam\x1cple.com/x",
    "https://user:pw@\x1cexample.com/x",
    "https://tok\u00a0en@example.com/x",
    "https://example.com/api?key=abc\x1cdef",
    "https://example.com/api?key=abc\u0301def",
    "https://example.com/api?api_k\u0065y=abc123",
    "https://example.com/api?\u212ay=abc123",
    "https://example.com/api?ap\u0131_key=abc123",
    "https://example.com/api?ap\u0130_key=abc123",
    "https://example.com/api?acce\u017f\u017f_token=abc123",
    "https://example.com/api?ACCESS_TOKEN=abc123",
    "\u00b2" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u0301" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u200d" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u203f" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u0663" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u00bd" + "glpat-" + "abcdefgh12345678xyz",
    "\u0301" + "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p" + "\u00b2",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p" + "\u0301",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5-" + "\u0301",
    "\u00b2sk-" + "abcdefghijklmnopqrstuvwx" + "-sk-" + "abcdefghijklmnopqrstuv",
    "\u00b2sk-ant-" + "api03-abcdefgh12345678",
    "\u00b2preloop_" + "abcdefgh12345678xyz",
    "\u00b2github_pat_" + "A1b2C3d4E5f6G7h8I9j0K1",
    "\u0345" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u05b0" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u0903" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "\u24b6" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p" + "\u0345",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p" + "\u24b6",
]

CORS_CASES: list[dict[str, Any]] = []
_P = "/openai/v1/chat/completions"
for _mode, _origin in (
    ("default", "http://localhost:5173"),
    ("default", "http://127.0.0.1:5173"),
    ("default", "https://example.com"),
    ("default", "HTTP://LOCALHOST:5173"),
    ("default", "http://localhost:5173/"),
    ("default", "null"),
    ("all", "https://example.com"),
    ("all", "null"),
):
    CORS_CASES += [
        {
            "mode": _mode,
            "method": "OPTIONS",
            "path": _P,
            "headers": {
                "origin": _origin,
                "access-control-request-method": "POST",
                "access-control-request-headers": "authorization,content-type",
            },
        },
        {
            "mode": _mode,
            "method": "OPTIONS",
            "path": _P,
            "headers": {"origin": _origin, "access-control-request-method": "POST"},
        },
        {
            "mode": _mode,
            "method": "OPTIONS",
            "path": _P,
            "headers": {
                "origin": _origin,
                "access-control-request-method": "DELETE",
                "access-control-request-headers": "Authorization, X-Foo ,x-bar",
            },
        },
        {
            "mode": _mode,
            "method": "GET",
            "path": "/openai/v1/models",
            "headers": {"origin": _origin},
        },
        {
            "mode": _mode,
            "method": "POST",
            "path": _P,
            "headers": {"origin": _origin, "cookie": "session=1"},
        },
        {
            "mode": _mode,
            "method": "POST",
            "path": _P,
            "headers": {"origin": _origin, "authorization": "Bearer x"},
        },
    ]
CORS_CASES += (
    [
        {"mode": mode, "method": "GET", "path": "/openai/v1/models", "headers": {}}
        for mode in ("default", "all")
    ]
    + [
        {
            "mode": mode,
            "method": "OPTIONS",
            "path": _P,
            "headers": {"origin": "http://localhost:5173"},
        }
        for mode in ("default", "all")
    ]
    + [
        {
            "mode": "default",
            "method": "OPTIONS",
            "path": _P,
            "headers": {"access-control-request-method": "POST"},
        },
        {
            "mode": "default",
            "method": "OPTIONS",
            "path": _P,
            "headers": {
                "origin": "http://localhost:5173",
                "access-control-request-method": "POST",
                "access-control-request-headers": "bad header!",
            },
        },
    ]
)
